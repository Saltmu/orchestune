"""Unified observation and auto-diagnosis for `orchestune recover` (#2169)."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from orchestune.branch_naming import branch_matches_task
from orchestune.claim.local_identity import registered_claim_path
from orchestune.claim.workspace import ClaimWorkspace, repository_identities_equal
from orchestune.forge import Forge, ForgeError
from orchestune.infra.git_cli import inspect_worktree_status, run_git
from orchestune.infra.process_utils import is_process_alive
from orchestune.labels import StatusLabel
from orchestune.ledger.active_lifecycle import has_completion_reservation
from orchestune.ledger.completion_records import (
    CompletionJournalRecord,
    InvalidLedgerRecord,
)
from orchestune.ledger.completion_reservations import (
    completion_handoff_matches_active,
    completion_mutation_blocked,
)
from orchestune.ledger.recovery_receipts import (
    RELEASE_OPERATION,
    ReleaseReceipt,
    RestartBlockedReceipt,
)
from orchestune.ledger.run_state import ActiveWorktree, RunState
from orchestune.ownership_contracts import CompleteStage
from orchestune.pr_link_notice import pr_matches_issue
from orchestune.recovery.contracts import RecoveryPlan, RecoveryRequest
from orchestune.worktree_ops.claim_marker import read_claim_marker

_FORGE_ERRORS = (
    ForgeError,
    RuntimeError,
    OSError,
    ValueError,
    subprocess.CalledProcessError,
)


@dataclass(frozen=True)
class RecoveryObservation:
    issue_number: int
    has_active_claim: bool
    ambiguous_active: bool
    claim_id: str | None
    owner_kind: str | None
    pid: int | None
    process_alive: bool
    external_id: str | None
    launch_attempt_id: str | None
    launch_phase: str | None
    completion_stage: str | None
    completion_id: str | None
    completion_handoff_ready: bool
    blocked_handoff_ready: bool
    completion_pending: bool
    existing_release_receipt_key: str | None
    worktree_path: str | None
    worktree_exists: bool
    repo_matches: bool
    marker_present: bool
    marker_matches_generation: bool
    worktree_status: str
    inside_target_worktree: bool
    local_task_branches: tuple[str, ...]
    remote_task_branches: tuple[str, ...]
    issue_state: str | None
    issue_labels: tuple[str, ...]
    open_prs: tuple[int, ...]
    has_passed_pr: bool
    forge_available: bool
    forge_error: str | None = None
    remote_check_error: str | None = None
    active_key: str | None = None
    has_restart_receipt: bool = False
    active: ActiveWorktree | None = field(default=None, repr=False, compare=False)

    def to_diagnostics(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "owner_kind": self.owner_kind,
            "worktree": self.worktree_path,
            "worktree_exists": self.worktree_exists,
            "worktree_status": self.worktree_status,
            "repo_matches": self.repo_matches,
            "marker": "present" if self.marker_present else "missing",
            "pid": self.pid,
            "running": self.process_alive,
            "external_id": self.external_id,
            "launch_attempt_id": self.launch_attempt_id,
            "launch_phase": self.launch_phase,
            "completion_id": self.completion_id,
            "completion_stage": self.completion_stage,
            "blocked_handoff_ready": self.blocked_handoff_ready,
            "completion_pending": self.completion_pending,
            "issue_state": self.issue_state,
            "issue_labels": list(self.issue_labels),
            "open_prs": list(self.open_prs),
            "has_passed_pr": self.has_passed_pr,
            "local_task_branches": list(self.local_task_branches),
            "remote_task_branches": list(self.remote_task_branches),
            "worktree_action": "retain",
        }


def has_pending_journal_entry(state: RunState, issue_number: int) -> bool:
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


def _find_release_receipt_key(
    state: RunState, workspace: ClaimWorkspace, issue_number: int
) -> str | None:
    prefix = f"{workspace.repository_identity}::{issue_number}::"
    suffix = f"::{RELEASE_OPERATION}"
    for key, value in reversed(list(state.recovery_receipts.items())):
        if key.startswith(prefix) and key.endswith(suffix):
            return key
        if isinstance(value, ReleaseReceipt) and (
            value.repository_id == workspace.repository_identity
            and value.issue_number == issue_number
        ):
            return key
    return None


def _list_local_task_branches(
    workspace: ClaimWorkspace, issue_number: int
) -> tuple[str, ...]:
    try:
        res = run_git(
            ["worktree", "list", "--porcelain"],
            cwd=workspace.repository_root,
            check=True,
        )
    except (subprocess.CalledProcessError, OSError):
        return ()
    matching: list[str] = []
    for line in res.stdout.splitlines():
        if line.startswith("branch refs/heads/"):
            branch = line.removeprefix("branch refs/heads/").strip()
            if branch_matches_task(branch, issue_number):
                matching.append(branch)
    return tuple(matching)


def _list_remote_task_branches(
    workspace: ClaimWorkspace, issue_number: int
) -> tuple[tuple[str, ...], str | None]:
    try:
        res = run_git(
            ["ls-remote", "--heads", "origin"],
            cwd=workspace.repository_root,
            check=True,
        )
    except (subprocess.CalledProcessError, OSError) as error:
        return (), str(error)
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
    return tuple(matching), None


def _pr_passed(pr: Any) -> bool:
    state = str(getattr(pr, "state", "") or "").upper()
    if state == "MERGED" or bool(getattr(pr, "merged_at", "")):
        return True
    if state == "OPEN":
        decision = str(getattr(pr, "review_decision", "") or "").upper()
        if decision == "APPROVED" and bool(getattr(pr, "is_ci_passing", True)):
            return True
    return False


def _observe_forge(
    forge: Forge | None, issue_number: int, has_active_claim: bool
) -> tuple[str | None, tuple[str, ...], tuple[int, ...], bool, bool, str | None]:
    if forge is None:
        return None, (), (), False, False, None
    try:
        issue_state = forge.get_issue_state(issue_number)
        issue_labels = tuple(forge.get_issue_labels(issue_number))
        open_prs: tuple[int, ...] = ()
        has_passed_pr = False
        if (
            StatusLabel.DONE.value in issue_labels
            and StatusLabel.BLOCKED_HUMAN_REVIEW.value in issue_labels
        ):
            prs = (
                forge.list_prs(state="all", include_files=False)
                if hasattr(forge, "list_prs")
                else forge.list_open_prs()
            )
            has_passed_pr = any(
                (
                    pr_matches_issue(pr, issue_number)
                    or branch_matches_task(pr.head_ref or "", issue_number)
                )
                and _pr_passed(pr)
                for pr in prs
            )
        if not has_active_claim and StatusLabel.IN_PROGRESS.value in issue_labels:
            listed_open = forge.list_open_prs()
            open_prs = tuple(
                pr.number
                for pr in listed_open
                if pr_matches_issue(pr, issue_number)
                or branch_matches_task(pr.head_ref or "", issue_number)
            )
        return issue_state, issue_labels, open_prs, has_passed_pr, True, None
    except _FORGE_ERRORS as error:
        return None, (), (), False, False, str(error)


def observe_recovery(
    issue_number: int,
    state: RunState,
    workspace: ClaimWorkspace,
    cwd: Path,
    forge: Forge | None = None,
) -> RecoveryObservation:
    matches = [
        (key, active)
        for key, active in state.active_worktrees.items()
        if active.core.issue_number == issue_number
    ]
    ambiguous_active = len(matches) > 1
    active_key, active = matches[0] if len(matches) == 1 else (None, None)

    claim_id: str | None = None
    owner_kind: str | None = None
    pid: int | None = None
    process_alive = False
    external_id: str | None = None
    launch_attempt_id: str | None = None
    launch_phase: str | None = None
    completion_stage: str | None = None
    completion_id: str | None = None
    completion_handoff_ready = False
    blocked_handoff_ready = False
    completion_pending = bool(
        completion_mutation_blocked(state, issue_number)
        or has_pending_journal_entry(state, issue_number)
    )
    existing_release_receipt_key: str | None = None
    worktree_path: str | None = None
    worktree_exists = False
    repo_matches = True
    marker_present = False
    marker_matches_generation = True
    worktree_status = "absent"
    inside_target_worktree = False

    if active is not None:
        claim_id = active.claim.claim_id
        owner_kind = active.claim.owner_kind
        pid = active.launch.pid
        process_alive = bool(pid and is_process_alive(pid))
        external_id = active.launch.external_id
        launch_attempt_id = active.launch.launch_attempt_id
        launch_phase = active.launch.launch_phase
        completion_stage = active.completion.completion_stage
        completion_id = active.completion.completion_id
        completion_handoff_ready = bool(active.completion.completion_handoff_ready)
        blocked_handoff_ready = bool(
            active.completion.completion_result == "blocked"
            and completion_handoff_matches_active(state, active)
        )
        if blocked_handoff_ready:
            completion_pending = False
        elif has_completion_reservation(active) or (
            active.completion.completion_id
            and not active.completion.completion_handoff_ready
        ):
            completion_pending = True
        worktree_path = active.core.worktree_path
        repo_matches = repository_identities_equal(
            workspace.repository_identity, active.claim.repository_id
        )
        if worktree_path:
            target = registered_claim_path(active, workspace.run_state_path)
            worktree_exists = target.exists()
            if worktree_exists:
                inside_target_worktree = target.resolve() in (cwd, *cwd.parents)
                marker = read_claim_marker(target)
                marker_present = marker is not None
                if marker is not None:
                    marker_matches_generation = (
                        marker.get("claim_id") == active.claim.claim_id
                        and marker.get("branch") == active.core.branch
                    )
                worktree_status = (
                    "unknown"
                    if not repo_matches
                    else inspect_worktree_status(target).value
                )
    else:
        existing_release_receipt_key = _find_release_receipt_key(
            state, workspace, issue_number
        )

    local_task_branches: tuple[str, ...] = ()
    remote_task_branches: tuple[str, ...] = ()
    remote_check_error: str | None = None
    if active is None and not ambiguous_active:
        local_task_branches = _list_local_task_branches(workspace, issue_number)
        remote_task_branches, remote_check_error = _list_remote_task_branches(
            workspace, issue_number
        )

    (
        issue_state,
        issue_labels,
        open_prs,
        has_passed_pr,
        forge_available,
        forge_error,
    ) = _observe_forge(forge, issue_number, active is not None)

    has_restart_receipt = bool(
        active is not None
        and claim_id is not None
        and any(
            isinstance(value, RestartBlockedReceipt)
            and value.repository_id == workspace.repository_identity
            and value.issue_number == issue_number
            and value.new_claim_id == claim_id
            and value.phase == "restarted"
            for value in state.recovery_receipts.values()
        )
    )

    return RecoveryObservation(
        issue_number=issue_number,
        has_active_claim=active is not None,
        ambiguous_active=ambiguous_active,
        claim_id=claim_id,
        owner_kind=owner_kind,
        pid=pid,
        process_alive=process_alive,
        external_id=external_id,
        launch_attempt_id=launch_attempt_id,
        launch_phase=launch_phase,
        completion_stage=completion_stage,
        completion_id=completion_id,
        completion_handoff_ready=completion_handoff_ready,
        blocked_handoff_ready=blocked_handoff_ready,
        completion_pending=completion_pending,
        existing_release_receipt_key=existing_release_receipt_key,
        worktree_path=worktree_path,
        worktree_exists=worktree_exists,
        repo_matches=repo_matches,
        marker_present=marker_present,
        marker_matches_generation=marker_matches_generation,
        worktree_status=worktree_status,
        inside_target_worktree=inside_target_worktree,
        local_task_branches=local_task_branches,
        remote_task_branches=remote_task_branches,
        issue_state=issue_state,
        issue_labels=issue_labels,
        open_prs=open_prs,
        has_passed_pr=has_passed_pr,
        forge_available=forge_available,
        forge_error=forge_error,
        remote_check_error=remote_check_error,
        active_key=active_key,
        has_restart_receipt=has_restart_receipt,
        active=active,
    )


def plan_recovery(obs: RecoveryObservation, request: RecoveryRequest) -> RecoveryPlan:
    issue = obs.issue_number
    diag = obs.to_diagnostics()

    if obs.ambiguous_active:
        return RecoveryPlan(
            action="refuse_active",
            reason="ambiguous active claims",
            summary="Multiple active claims found for this issue.",
            diagnostics=diag,
        )

    # Priority 1a: Live local process
    if obs.process_alive:
        detail = f"process {obs.pid} is still running"
        return RecoveryPlan(
            action="refuse_active",
            reason=f"active execution detected ({detail}); wait for it to finish or stop",
            summary=f"Refusing recovery: {detail}.",
            diagnostics=diag,
        )

    # Priority 2: External execution (handles completion retention internally)
    if obs.has_active_claim and obs.external_id:
        if not request.confirm_external_stopped:
            return RecoveryPlan(
                action="confirm_external_stopped",
                reason="external execution requires explicit stop confirmation",
                summary=f"External execution ({obs.external_id}) detected; cannot verify stop automatically.",
                next_command=f"orchestune recover --issue {issue} --confirm-external-stopped --apply",
                requires_confirm_external_stopped=True,
                claim_id=obs.claim_id,
                diagnostics=diag,
            )
        return RecoveryPlan(
            action="recover_external",
            reason=request.reason or "external execution confirmed stopped by operator",
            summary=f"Record external stop confirmation for {obs.external_id} and reconcile ledger.",
            next_command=f"orchestune recover --issue {issue} --confirm-external-stopped --apply",
            claim_id=obs.claim_id,
            diagnostics=diag,
        )

    # External confirmation replay when active claim is already absent
    if not obs.has_active_claim and request.confirm_external_stopped:
        return RecoveryPlan(
            action="recover_external",
            reason=request.reason or "external execution confirmed stopped by operator",
            summary="Check saved external stop confirmation.",
            diagnostics=diag,
        )

    # Allow marker restoration for stopped claims even if completion is pending
    if (
        obs.has_active_claim
        and obs.worktree_exists
        and not obs.marker_present
        and obs.repo_matches
        and request.to in {"auto", "restore-marker"}
    ):
        return RecoveryPlan(
            action="restore_marker",
            reason=request.reason
            or "restore missing ownership marker in existing worktree",
            summary="Worktree exists without ownership marker; restore marker to protect work.",
            next_command=f"orchestune recover --issue {issue} --apply",
            claim_id=obs.claim_id,
            diagnostics=diag,
        )

    if obs.has_active_claim and request.to == "restore-marker":
        return RecoveryPlan(
            action="restore_marker",
            reason=request.reason or "restore ownership marker",
            summary="Restore claim ownership marker in worktree.",
            next_command=f"orchestune recover --issue {issue} --to restore-marker --apply",
            claim_id=obs.claim_id,
            diagnostics=diag,
        )

    # Priority 1b: Pending local completion
    if obs.completion_pending:
        detail = (
            f"completion stage '{obs.completion_stage or 'pending'}' is in progress"
        )
        return RecoveryPlan(
            action="refuse_active",
            reason=f"active execution detected ({detail}); wait for it to finish or stop",
            summary=f"Refusing recovery: {detail}.",
            diagnostics=diag,
        )

    # Priority 3: status:done + status:blocked-human-review with passed/merged PR
    if (
        StatusLabel.DONE.value in obs.issue_labels
        and StatusLabel.BLOCKED_HUMAN_REVIEW.value in obs.issue_labels
        and obs.has_passed_pr
    ):
        return RecoveryPlan(
            action="clear_human_review",
            reason=request.reason
            or "issue has status:done with passed/merged PR; clearing redundant status:blocked-human-review",
            summary="Issue is already status:done with a passed/merged PR; remove redundant status:blocked-human-review.",
            next_command=f"orchestune recover --issue {issue} --apply",
            diagnostics=diag,
        )

    # Priority 4-7: Active claim recovery
    if obs.has_active_claim:
        return _plan_active_claim(obs, request, diag)

    # Priority 8-10: Inactive issue recovery
    return _plan_inactive_issue(obs, request, diag)


def _plan_blocked_handoff(
    obs: RecoveryObservation, request: RecoveryRequest, diag: dict[str, Any]
) -> RecoveryPlan:
    issue = obs.issue_number
    if request.to == "queued":
        return RecoveryPlan(
            action="release_claim",
            reason=request.reason or "release blocked claim back to queued",
            summary="Release stopped blocked claim from ledger (retaining worktree).",
            next_command=f"orchestune recover --issue {issue} --to queued --apply",
            target_status="queued",
            claim_id=obs.claim_id,
            diagnostics=diag,
        )
    if request.to == "blocked-human-review":
        return RecoveryPlan(
            action="release_to_review",
            reason=request.reason or "release blocked claim to human review",
            summary="Release stopped blocked claim and transition to status:blocked-human-review.",
            next_command=f"orchestune recover --issue {issue} --to blocked-human-review --apply",
            target_status="blocked-human-review",
            claim_id=obs.claim_id,
            diagnostics=diag,
        )
    if request.to == "restore-marker":
        return RecoveryPlan(
            action="restore_marker",
            reason=request.reason or "restore missing ownership marker",
            summary="Restore claim ownership marker in worktree.",
            next_command=f"orchestune recover --issue {issue} --to restore-marker --apply",
            claim_id=obs.claim_id,
            diagnostics=diag,
        )
    return RecoveryPlan(
        action="restart_blocked",
        reason=request.reason or "restart handed-off blocked claim in new generation",
        summary="Restart handed-off blocked claim with a new claim generation (retaining worktree).",
        next_command=f"orchestune recover --issue {issue} --apply",
        claim_id=obs.claim_id,
        diagnostics=diag,
    )


def _plan_active_claim(
    obs: RecoveryObservation, request: RecoveryRequest, diag: dict[str, Any]
) -> RecoveryPlan:
    issue = obs.issue_number
    if obs.blocked_handoff_ready:
        return _plan_blocked_handoff(obs, request, diag)

    if obs.has_restart_receipt and request.to in {"auto", "restart"}:
        return RecoveryPlan(
            action="restart_blocked",
            reason=request.reason
            or "restart handed-off blocked claim in new generation",
            summary="Reconcile existing restarted blocked claim.",
            next_command=f"orchestune recover --issue {issue} --apply",
            claim_id=obs.claim_id,
            diagnostics=diag,
        )

    # Priority 5: Stopped local claim with worktree present and missing marker
    if (
        obs.worktree_exists
        and not obs.marker_present
        and obs.repo_matches
        and request.to in {"auto", "restore-marker"}
    ):
        return RecoveryPlan(
            action="restore_marker",
            reason=request.reason
            or "restore missing ownership marker in existing worktree",
            summary="Worktree exists without ownership marker; restore marker to protect work.",
            next_command=f"orchestune recover --issue {issue} --apply",
            claim_id=obs.claim_id,
            diagnostics=diag,
        )

    if request.to == "restore-marker":
        return RecoveryPlan(
            action="restore_marker",
            reason=request.reason or "restore ownership marker",
            summary="Restore claim ownership marker in worktree.",
            next_command=f"orchestune recover --issue {issue} --to restore-marker --apply",
            claim_id=obs.claim_id,
            diagnostics=diag,
        )

    if request.to == "restart":
        return RecoveryPlan(
            action="restart_blocked",
            reason=request.reason or "restart blocked claim",
            summary="Restart blocked claim with a new claim generation.",
            next_command=f"orchestune recover --issue {issue} --to restart --apply",
            claim_id=obs.claim_id,
            diagnostics=diag,
        )

    # Priority 6: Stopped interactive claim with unknown PID (or explicit --to blocked-human-review)
    if request.to == "blocked-human-review" or (
        obs.owner_kind == "interactive" and obs.pid is None and request.to == "auto"
    ):
        return RecoveryPlan(
            action="release_to_review",
            reason=request.reason
            or "stopped interactive claim with unknown PID; release to human review",
            summary="Release local claim and transition issue to status:blocked-human-review.",
            next_command=f"orchestune recover --issue {issue} --apply",
            target_status="blocked-human-review",
            claim_id=obs.claim_id,
            diagnostics=diag,
        )

    # Priority 7: Stopped local claim (dispatch or interactive with dead PID / --to queued)
    needs_mismatch = not obs.repo_matches or not obs.worktree_exists
    if needs_mismatch and not request.allow_repo_mismatch:
        problem_detail = (
            "repository identity mismatch"
            if not obs.repo_matches
            else "worktree is absent"
        )
        return RecoveryPlan(
            action="release_claim",
            reason=f"{problem_detail}; pass --allow-repo-mismatch to allow ledger-only release",
            summary=f"Stopped claim has {problem_detail}; requires --allow-repo-mismatch.",
            next_command=f"orchestune recover --issue {issue} --allow-repo-mismatch --apply",
            requires_allow_repo_mismatch=True,
            target_status="queued" if request.to == "queued" else None,
            claim_id=obs.claim_id,
            diagnostics=diag,
        )
    return RecoveryPlan(
        action="release_claim",
        reason=request.reason or "release stopped local claim (worktree retained)",
        summary="Release stopped local claim from ledger (retaining worktree).",
        next_command=f"orchestune recover --issue {issue} --apply",
        target_status="queued" if request.to == "queued" else None,
        claim_id=obs.claim_id,
        diagnostics=diag,
    )


def _plan_inactive_issue(
    obs: RecoveryObservation, request: RecoveryRequest, diag: dict[str, Any]
) -> RecoveryPlan:
    issue = obs.issue_number
    # Priority 8: No local claim + status:in-progress + no worktree/branch/PR
    if (
        (obs.issue_state is None or obs.issue_state.upper() == "OPEN")
        and StatusLabel.IN_PROGRESS.value in obs.issue_labels
        and not obs.local_task_branches
        and not obs.open_prs
        and not obs.remote_task_branches
        and obs.remote_check_error is None
    ):
        target_status = (
            "blocked-human-review" if request.to == "blocked-human-review" else "queued"
        )
        return RecoveryPlan(
            action="release_abandoned_in_progress",
            reason=request.reason
            or f"orphaned status:in-progress issue with no claim/worktree/branch/PR; transition to status:{target_status}",
            summary=f"Orphaned status:in-progress issue detected; transition to status:{target_status}.",
            next_command=f"orchestune recover --issue {issue} --apply",
            target_status=target_status,
            diagnostics=diag,
        )

    # Priority 9: Existing release receipt (idempotent)
    if obs.existing_release_receipt_key is not None:
        return RecoveryPlan(
            action="already_released",
            reason="saved release receipt",
            summary="Claim was already released (idempotent).",
            receipt_key=obs.existing_release_receipt_key,
            diagnostics=diag,
        )

    # Priority 10: No action
    return RecoveryPlan(
        action="no_action",
        reason="no recoverable state detected",
        summary="No recoverable issue or local claim state detected.",
        next_command="orchestune status",
        diagnostics=diag,
    )
