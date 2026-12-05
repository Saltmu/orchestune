"""Fail-closed recovery for orphaned status:in-progress issues (#2025)."""

from __future__ import annotations

import subprocess
from typing import Any

from orchestune.branch_naming import branch_matches_task
from orchestune.claim.workspace import ClaimWorkspace
from orchestune.forge import Forge, ForgeError
from orchestune.infra.git_cli import run_git
from orchestune.labels import StatusLabel
from orchestune.ledger.completion_records import (
    CompletionJournalRecord,
    InvalidLedgerRecord,
)
from orchestune.ledger.completion_reservations import completion_mutation_blocked
from orchestune.ledger.run_state import RunState, load_run_state_readonly
from orchestune.ownership_contracts import CompleteStage
from orchestune.pr_link_notice import pr_matches_issue
from orchestune.recovery.contracts import RecoveryRequest, RecoveryResult
from orchestune.recovery.release_review import (
    apply_abandoned_in_progress_label,
    verify_abandoned_in_progress_target,
)

AUDIT_COMMENT_MARKER = "<!-- orchestune:abandoned-in-progress-recovery -->"

_TARGET_LABELS: dict[str, StatusLabel] = {
    "queued": StatusLabel.QUEUED,
    "blocked-human-review": StatusLabel.BLOCKED_HUMAN_REVIEW,
}

_FORGE_ERRORS = (
    ForgeError,
    RuntimeError,
    OSError,
    ValueError,
    subprocess.CalledProcessError,
)


def _held(
    issue_number: int,
    reason: str,
    diagnostics: dict[str, Any] | None = None,
) -> RecoveryResult:
    return RecoveryResult(
        success=False,
        issue_number=issue_number,
        action="held",
        reason=reason,
        diagnostics=diagnostics or {},
    )


def _has_pending_journal_entry(state: RunState, issue_number: int) -> bool:
    for value in state.completion_journal.values():
        if isinstance(value, InvalidLedgerRecord):
            raw_issue = value.raw_json.get("issue_number")
            if raw_issue is None or raw_issue == issue_number:
                return True
        elif (
            isinstance(value, CompletionJournalRecord)
            and value.issue_number == issue_number
            and value.stage is not CompleteStage.HANDED_OFF
        ):
            return True
    return False


def _check_local_run_state(
    workspace: ClaimWorkspace, issue_number: int
) -> RecoveryResult | None:
    try:
        state = load_run_state_readonly(workspace.run_state_path)
    except (OSError, ValueError) as error:
        return _held(issue_number, f"failed to read local run_state.json: {error}")

    active = state.active_worktrees.get(str(issue_number)) or next(
        (
            item
            for item in state.active_worktrees.values()
            if item.core.issue_number == issue_number
        ),
        None,
    )
    if active is not None:
        claim_id = active.claim.claim_id or "<claim_id>"
        next_action = (
            f"orchestune recover --issue {issue_number} "
            f"--to blocked-human-review --apply"
        )
        return _held(
            issue_number,
            f"local active claim exists ({claim_id})",
            {"local_active_claim": claim_id, "next_action": next_action},
        )

    if completion_mutation_blocked(state, issue_number) or _has_pending_journal_entry(
        state, issue_number
    ):
        return _held(
            issue_number,
            "local completion reservation or journal entry is still pending",
            {"local_completion_pending": True},
        )
    return None


def _check_local_worktrees(
    workspace: ClaimWorkspace, issue_number: int
) -> RecoveryResult | None:
    try:
        res = run_git(
            ["worktree", "list", "--porcelain"],
            cwd=workspace.repository_root,
            check=True,
        )
    except (subprocess.CalledProcessError, OSError) as error:
        return _held(issue_number, f"failed to inspect local git worktrees: {error}")

    matching: list[str] = []
    for line in res.stdout.splitlines():
        if line.startswith("branch refs/heads/"):
            branch = line.removeprefix("branch refs/heads/").strip()
            if branch_matches_task(branch, issue_number):
                matching.append(branch)

    if matching:
        return _held(
            issue_number,
            f"local git worktree exists for task branch: {', '.join(matching)}",
            {"local_worktrees": matching},
        )
    return None


def _check_open_prs(forge: Forge, issue_number: int) -> RecoveryResult | None:
    try:
        open_prs = forge.list_open_prs()
    except _FORGE_ERRORS as error:
        return _held(issue_number, f"failed to list open PRs: {error}")

    matching_numbers = [
        pr.number
        for pr in open_prs
        if pr_matches_issue(pr, issue_number)
        or branch_matches_task(pr.head_ref or "", issue_number)
    ]
    if matching_numbers:
        return _held(
            issue_number,
            f"open PR(s) exist for issue #{issue_number}: {matching_numbers}",
            {
                "open_prs": matching_numbers,
                "next_action": (
                    f"orchestune claim {issue_number} "
                    f"--adopt-pr {matching_numbers[0]} --apply"
                ),
            },
        )
    return None


def _check_remote_task_branches(
    workspace: ClaimWorkspace, issue_number: int
) -> RecoveryResult | None:
    try:
        res = run_git(
            ["ls-remote", "--heads", "origin"],
            cwd=workspace.repository_root,
            check=True,
        )
    except (subprocess.CalledProcessError, OSError) as error:
        return _held(issue_number, f"failed to list remote origin branches: {error}")

    matching: list[str] = []
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        ref = parts[1]
        if ref.startswith("refs/heads/"):
            branch = ref.removeprefix("refs/heads/")
            if branch_matches_task(branch, issue_number):
                matching.append(branch)

    if matching:
        return _held(
            issue_number,
            f"remote task branch(es) exist on origin: {', '.join(matching)}",
            {"remote_task_branches": matching},
        )
    return None


def _build_audit_comment(request: RecoveryRequest, target_label: StatusLabel) -> str:
    reason = (request.reason or "").strip()
    return "\n".join(
        [
            AUDIT_COMMENT_MARKER,
            "### Abandoned In-Progress Recovery",
            "",
            f"- Transition: `status:in-progress` -> `{target_label.value}`",
            f"- Reason: {reason}",
            "- Verified preconditions:",
            "  - `local_active_claim`: `none`",
            "  - `local_worktrees`: `0`",
            "  - `open_prs`: `0`",
            "  - `remote_task_branches`: `0`",
        ]
    )


def _apply_release(
    request: RecoveryRequest,
    forge: Forge,
    target_label: StatusLabel,
    old_labels: tuple[str, ...],
    diagnostics: dict[str, Any],
) -> RecoveryResult:
    issue_number = request.issue_number
    try:
        apply_abandoned_in_progress_label(forge, issue_number, target_label, old_labels)
    except _FORGE_ERRORS as error:
        return _held(issue_number, f"failed to transition label: {error}", diagnostics)

    try:
        forge.add_comment(issue_number, _build_audit_comment(request, target_label))
    except _FORGE_ERRORS as error:
        return _held(
            issue_number,
            f"label transitioned to {target_label.value} but failed to post audit comment: {error}",
            diagnostics,
        )

    return RecoveryResult(
        success=True,
        issue_number=issue_number,
        action="released_abandoned_in_progress",
        reason=f"status transitioned to {target_label.value}; audit comment posted",
        diagnostics=diagnostics,
    )


def release_abandoned_in_progress(
    request: RecoveryRequest,
    workspace: ClaimWorkspace,
    forge: Forge | None,
) -> RecoveryResult:
    """Safely release an orphaned status:in-progress issue after fail-closed checks."""
    issue_number = request.issue_number
    target_key = (
        "blocked-human-review" if request.to == "blocked-human-review" else "queued"
    )
    target_label = _TARGET_LABELS[target_key]

    held = _check_local_run_state(workspace, issue_number) or _check_local_worktrees(
        workspace, issue_number
    )
    if held is not None:
        return held
    if forge is None:
        return _held(
            issue_number, "Forge is required for release-abandoned-in-progress"
        )

    try:
        _issue, old_labels = verify_abandoned_in_progress_target(forge, issue_number)
    except _FORGE_ERRORS as error:
        return _held(issue_number, str(error))

    held = _check_open_prs(forge, issue_number) or _check_remote_task_branches(
        workspace, issue_number
    )
    if held is not None:
        return held

    diagnostics: dict[str, Any] = {
        "target_label": target_label.value,
        "old_labels": list(old_labels),
        "checks": {
            "local_active_claim": "none",
            "local_worktrees": 0,
            "open_prs": 0,
            "remote_task_branches": 0,
        },
    }
    if not request.apply:
        return RecoveryResult(
            success=True,
            issue_number=issue_number,
            action="preview_release_abandoned_in_progress",
            reason=f"verified all preconditions; label will transition to {target_label.value}",
            diagnostics=diagnostics,
        )
    return _apply_release(request, forge, target_label, old_labels, diagnostics)
