"""Unified observation and auto-diagnosis for `orchestune recover` (#2169)."""

from __future__ import annotations

import subprocess
from dataclasses import asdict, dataclass, field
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
    done_handoff_ready: bool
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
    existing_release_receipt_external_linked: bool = False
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
            "done_handoff_ready": self.done_handoff_ready,
            "existing_release_receipt_external_linked": (
                self.existing_release_receipt_external_linked
            ),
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
            repository_identities_equal(
                workspace.repository_identity, value.repository_id
            )
            and value.issue_number == issue_number
        ):
            return key
    return None


def _release_receipt_external_linked(state: RunState, key: str | None) -> bool:
    """True when the release receipt belongs to an external-stop confirmation.

    Such receipts replay through external recovery
    (already_external_stop_confirmed_*), unlike plain local releases.
    """
    if key is None:
        return False
    value = state.recovery_receipts.get(key)
    return (
        isinstance(value, ReleaseReceipt) and value.confirmation_receipt_key is not None
    )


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


@dataclass(frozen=True)
class _ActiveSnapshot:
    claim_id: str | None = None
    owner_kind: str | None = None
    pid: int | None = None
    process_alive: bool = False
    external_id: str | None = None
    launch_attempt_id: str | None = None
    launch_phase: str | None = None
    completion_stage: str | None = None
    completion_id: str | None = None
    completion_handoff_ready: bool = False
    blocked_handoff_ready: bool = False
    done_handoff_ready: bool = False
    completion_pending: bool = False
    worktree_path: str | None = None
    worktree_exists: bool = False
    repo_matches: bool = True
    marker_present: bool = False
    marker_matches_generation: bool = True
    worktree_status: str = "absent"
    inside_target_worktree: bool = False
    has_restart_receipt: bool = False


def _observe_worktree_state(
    active: ActiveWorktree,
    workspace: ClaimWorkspace,
    cwd: Path,
    repo_matches: bool,
) -> tuple[bool, bool, bool, bool, str]:
    worktree_path = active.core.worktree_path
    if not worktree_path:
        return False, False, False, True, "absent"
    target = registered_claim_path(active, workspace.run_state_path)
    if not target.exists():
        return False, False, False, True, "absent"
    inside_target = target.resolve() in (cwd, *cwd.parents)
    marker = read_claim_marker(target)
    marker_present = marker is not None
    marker_matches = (
        True
        if marker is None
        else (
            marker.get("claim_id") == active.claim.claim_id
            and marker.get("branch") == active.core.branch
        )
    )
    status = "unknown" if not repo_matches else inspect_worktree_status(target).value
    return True, inside_target, marker_present, marker_matches, status


def _has_restart_receipt(
    state: RunState,
    workspace: ClaimWorkspace,
    issue_number: int,
    claim_id: str | None,
    active: ActiveWorktree,
) -> bool:
    return bool(
        claim_id is not None
        and not has_completion_reservation(active)
        and any(
            isinstance(value, RestartBlockedReceipt)
            and value.repository_id == workspace.repository_identity
            and value.issue_number == issue_number
            and value.new_claim_id == claim_id
            and value.phase == "restarted"
            for value in state.recovery_receipts.values()
        )
    )


def _handoff_readiness(state: RunState, active: ActiveWorktree) -> tuple[bool, bool]:
    """(blocked, done) handed-off readiness for the active completion."""
    if not completion_handoff_matches_active(state, active):
        return False, False
    result = active.completion.completion_result
    return result == "blocked", result == "done"


def _observe_active_worktree(
    active: ActiveWorktree,
    issue_number: int,
    state: RunState,
    workspace: ClaimWorkspace,
    cwd: Path,
    base_pending: bool,
) -> _ActiveSnapshot:
    claim_id, pid = active.claim.claim_id, active.launch.pid
    blocked_ready, done_ready = _handoff_readiness(state, active)
    pending = not blocked_ready and bool(
        base_pending
        or has_completion_reservation(active)
        or (
            active.completion.completion_id
            and not active.completion.completion_handoff_ready
        )
    )
    repo_matches = repository_identities_equal(
        workspace.repository_identity, active.claim.repository_id
    )
    wt_exists, inside_target, marker_present, marker_matches, wt_status = (
        _observe_worktree_state(active, workspace, cwd, repo_matches)
    )
    restart_ok = _has_restart_receipt(state, workspace, issue_number, claim_id, active)
    return _ActiveSnapshot(
        claim_id=claim_id,
        owner_kind=active.claim.owner_kind,
        pid=pid,
        process_alive=bool(pid and is_process_alive(pid)),
        external_id=active.launch.external_id,
        launch_attempt_id=active.launch.launch_attempt_id,
        launch_phase=active.launch.launch_phase,
        completion_stage=active.completion.completion_stage,
        completion_id=active.completion.completion_id,
        completion_handoff_ready=bool(active.completion.completion_handoff_ready),
        blocked_handoff_ready=blocked_ready,
        done_handoff_ready=done_ready,
        completion_pending=pending,
        worktree_path=active.core.worktree_path,
        worktree_exists=wt_exists,
        repo_matches=repo_matches,
        marker_present=marker_present,
        marker_matches_generation=marker_matches,
        worktree_status=wt_status,
        inside_target_worktree=inside_target,
        has_restart_receipt=restart_ok,
    )


def _observe_inactive_branches(
    active: ActiveWorktree | None,
    ambiguous: bool,
    workspace: ClaimWorkspace,
    issue_number: int,
) -> tuple[tuple[str, ...], tuple[str, ...], str | None]:
    if active is not None or ambiguous:
        return (), (), None
    local_br = _list_local_task_branches(workspace, issue_number)
    remote_br, remote_err = _list_remote_task_branches(workspace, issue_number)
    return local_br, remote_br, remote_err


def _observe_release_receipt(
    state: RunState,
    workspace: ClaimWorkspace,
    issue_number: int,
    active: ActiveWorktree | None,
) -> tuple[str | None, bool]:
    if active is not None:
        return None, False
    key = _find_release_receipt_key(state, workspace, issue_number)
    return key, _release_receipt_external_linked(state, key)


def _find_active_match(
    state: RunState, issue_number: int
) -> tuple[str | None, ActiveWorktree | None, bool]:
    matches = [
        (k, a)
        for k, a in state.active_worktrees.items()
        if a.core.issue_number == issue_number
    ]
    if len(matches) == 1:
        return matches[0][0], matches[0][1], False
    return None, None, len(matches) > 1


def observe_recovery(
    issue_number: int,
    state: RunState,
    workspace: ClaimWorkspace,
    cwd: Path,
    forge: Forge | None = None,
) -> RecoveryObservation:
    active_key, active, ambiguous = _find_active_match(state, issue_number)
    base_pending = completion_mutation_blocked(
        state, issue_number
    ) or has_pending_journal_entry(state, issue_number)
    snap = (
        _observe_active_worktree(
            active, issue_number, state, workspace, cwd, base_pending
        )
        if active is not None
        else _ActiveSnapshot(completion_pending=base_pending)
    )
    local_br, remote_br, remote_err = _observe_inactive_branches(
        active, ambiguous, workspace, issue_number
    )
    i_state, i_labels, open_prs, passed_pr, forge_ok, forge_err = _observe_forge(
        forge, issue_number, active is not None
    )
    release_receipt_key, receipt_external_linked = _observe_release_receipt(
        state, workspace, issue_number, active
    )
    return RecoveryObservation(
        issue_number=issue_number,
        has_active_claim=active is not None,
        ambiguous_active=ambiguous,
        existing_release_receipt_key=release_receipt_key,
        existing_release_receipt_external_linked=receipt_external_linked,
        local_task_branches=local_br,
        remote_task_branches=remote_br,
        issue_state=i_state,
        issue_labels=i_labels,
        open_prs=open_prs,
        has_passed_pr=passed_pr,
        forge_available=forge_ok,
        forge_error=forge_err,
        remote_check_error=remote_err,
        active_key=active_key,
        active=active,
        **asdict(snap),
    )


def _plan_external(
    obs: RecoveryObservation, request: RecoveryRequest, diag: dict[str, Any]
) -> RecoveryPlan | None:
    issue = obs.issue_number
    if obs.has_active_claim and obs.external_id:
        if request.to == "restore-marker":
            return RecoveryPlan(
                action="refuse_incompatible",
                reason="--to restore-marker cannot be combined with external-stop recovery",
                summary="Cannot restore local marker on an external execution.",
                next_command=f"orchestune recover --issue {issue} --confirm-external-stopped --apply",
                claim_id=obs.claim_id,
                diagnostics=diag,
            )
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
    if not obs.has_active_claim and request.confirm_external_stopped:
        return _plan_inactive_confirm(obs, request, diag)
    return None


def _plan_inactive_confirm(
    obs: RecoveryObservation, request: RecoveryRequest, diag: dict[str, Any]
) -> RecoveryPlan:
    if (
        obs.existing_release_receipt_key is not None
        and not obs.existing_release_receipt_external_linked
    ):
        # A plain local release (e.g. the handed-off done escape hatch)
        # already finished; retrying the confirming command stays
        # idempotent instead of failing external confirmation lookup.
        return RecoveryPlan(
            action="already_released",
            reason="saved release receipt",
            summary="Claim was already released (idempotent).",
            receipt_key=obs.existing_release_receipt_key,
            diagnostics=diag,
        )
    return RecoveryPlan(
        action="recover_external",
        reason=request.reason or "external execution confirmed stopped by operator",
        summary="Check saved external stop confirmation.",
        diagnostics=diag,
    )


def _plan_external_or_pending(
    obs: RecoveryObservation, request: RecoveryRequest, diag: dict[str, Any]
) -> RecoveryPlan | None:
    ext = _plan_external(obs, request, diag)
    if ext is not None:
        return ext
    issue = obs.issue_number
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
    if obs.completion_pending:
        done_handoff = _plan_done_handoff_release(obs, request, diag)
        if done_handoff is not None:
            return done_handoff
        detail = (
            f"completion stage '{obs.completion_stage or 'pending'}' is in progress"
        )
        return RecoveryPlan(
            action="refuse_active",
            reason=f"active execution detected ({detail}); wait for it to finish or stop",
            summary=f"Refusing recovery: {detail}.",
            diagnostics=diag,
        )
    return None


def _plan_done_handoff_release(
    obs: RecoveryObservation, request: RecoveryRequest, diag: dict[str, Any]
) -> RecoveryPlan | None:
    """Operator escape hatch for a handed-off done reservation GC cannot
    finalize (e.g. merge unverifiable because the work landed via another PR).

    Fail-closed: only when the completion is handed off as done, the issue is
    already terminal (CLOSED or status:done), and the worktree is absent, so
    nothing remains for GC to protect. The operator must still assert the
    stop explicitly with --confirm-external-stopped (#2381).
    """
    issue = obs.issue_number
    terminal = (obs.issue_state or "").upper() == "CLOSED" or (
        StatusLabel.DONE.value in obs.issue_labels
    )
    if not (
        obs.has_active_claim
        and obs.done_handoff_ready
        and terminal
        and not obs.worktree_exists
        and request.to == "auto"
    ):
        return None
    if not request.confirm_external_stopped:
        return RecoveryPlan(
            action="confirm_external_stopped",
            reason=(
                "handed-off done reservation cannot be finalized by GC; "
                "explicit operator confirmation required to release it"
            ),
            summary=(
                "Issue is terminal and worktree is absent, but the handed-off "
                "done reservation still blocks claims; confirm to release it."
            ),
            next_command=(
                f"orchestune recover --issue {issue} "
                "--confirm-external-stopped --apply"
            ),
            requires_confirm_external_stopped=True,
            claim_id=obs.claim_id,
            diagnostics=diag,
        )
    return RecoveryPlan(
        action="release_claim",
        reason=request.reason
        or "release handed-off done reservation GC cannot finalize (operator confirmed)",
        summary=(
            "Release handed-off done reservation from ledger; "
            "issue already terminal, worktree absent."
        ),
        next_command=(
            f"orchestune recover --issue {issue} " "--confirm-external-stopped --apply"
        ),
        claim_id=obs.claim_id,
        diagnostics=diag,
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
    if obs.process_alive:
        detail = f"process {obs.pid} is still running"
        return RecoveryPlan(
            action="refuse_active",
            reason=f"active execution detected ({detail}); wait for it to finish or stop",
            summary=f"Refusing recovery: {detail}.",
            diagnostics=diag,
        )
    early = _plan_external_or_pending(obs, request, diag)
    if early is not None:
        return early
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
    if obs.has_active_claim:
        return _plan_active_claim(obs, request, diag)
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


def _plan_mismatch_or_release(
    obs: RecoveryObservation, request: RecoveryRequest, diag: dict[str, Any]
) -> RecoveryPlan:
    issue = obs.issue_number
    needs_mismatch = not obs.repo_matches or not obs.worktree_exists
    if needs_mismatch and not request.allow_repo_mismatch:
        detail = (
            "repository identity mismatch"
            if not obs.repo_matches
            else "worktree is absent"
        )
        return RecoveryPlan(
            action="release_claim",
            reason=f"{detail}; pass --allow-repo-mismatch to allow ledger-only release",
            summary=f"Stopped claim has {detail}; requires --allow-repo-mismatch.",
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
    if request.to == "restart":
        return RecoveryPlan(
            action="restart_blocked",
            reason=request.reason or "restart blocked claim",
            summary="Restart blocked claim with a new claim generation.",
            next_command=f"orchestune recover --issue {issue} --to restart --apply",
            claim_id=obs.claim_id,
            diagnostics=diag,
        )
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
    return _plan_mismatch_or_release(obs, request, diag)


def _plan_abandoned_in_progress(
    obs: RecoveryObservation, request: RecoveryRequest, diag: dict[str, Any]
) -> RecoveryPlan:
    issue = obs.issue_number
    if request.to not in {"auto", "queued", "blocked-human-review"}:
        return RecoveryPlan(
            action="refuse_incompatible",
            reason=f"--to {request.to} is incompatible with orphaned status:in-progress issue (no active claim or worktree)",
            summary=f"Cannot perform --to {request.to}: no active claim or worktree found for orphaned status:in-progress issue.",
            next_command=f"orchestune recover --issue {issue} --to queued --apply",
            diagnostics=diag,
        )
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


def _plan_inactive_issue(
    obs: RecoveryObservation, request: RecoveryRequest, diag: dict[str, Any]
) -> RecoveryPlan:
    issue = obs.issue_number
    if (
        (obs.issue_state is None or obs.issue_state.upper() == "OPEN")
        and StatusLabel.IN_PROGRESS.value in obs.issue_labels
        and not obs.local_task_branches
        and not obs.open_prs
        and not obs.remote_task_branches
        and obs.remote_check_error is None
    ):
        return _plan_abandoned_in_progress(obs, request, diag)
    if obs.existing_release_receipt_key is not None:
        if request.to == "blocked-human-review":
            return RecoveryPlan(
                action="reconcile_release_to_review",
                reason=request.reason
                or "reconcile existing release receipt to status:blocked-human-review",
                summary="Existing release receipt found; transition issue to status:blocked-human-review.",
                next_command=f"orchestune recover --issue {issue} --to blocked-human-review --apply",
                target_status="blocked-human-review",
                receipt_key=obs.existing_release_receipt_key,
                diagnostics=diag,
            )
        return RecoveryPlan(
            action="already_released",
            reason="saved release receipt",
            summary="Claim was already released (idempotent).",
            receipt_key=obs.existing_release_receipt_key,
            diagnostics=diag,
        )
    return RecoveryPlan(
        action="no_action",
        reason="no recoverable state detected",
        summary="No recoverable issue or local claim state detected.",
        next_command="orchestune status",
        diagnostics=diag,
    )
