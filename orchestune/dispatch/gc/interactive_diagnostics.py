"""Diagnostic inspection of OPEN unattended interactive claims (#1643).

This module inspects active interactive claims that are not undergoing completion
and whose target issues remain OPEN. It diagnoses process state without mutating
ledger, labels, worktree, or receipts, producing typed inspection events that
guide operators to explicit recovery.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Literal

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.events import InteractiveClaimInspectionRequired
from orchestune.forge import Forge
from orchestune.infra import process_utils
from orchestune.labels import StatusLabel
from orchestune.ledger.active_lifecycle import (
    ActiveWorktreeLifecycle,
    has_completion_reservation,
    lifecycle,
)
from orchestune.ledger.run_state import ActiveWorktree, RunState
from orchestune.models import IssueRecord, PrRecord
from orchestune.ownership_contracts import OwnerKind

_CLOSED_STATES = frozenset({"CLOSED", "MERGED"})


def _check_issue_state(
    forge: Forge | None, issue_number: int
) -> tuple[str | None, str | None]:
    """Return (state, error_message). state is None on error."""
    if forge is None:
        return None, "Forge is not configured"
    try:
        state = forge.get_issue_state(issue_number)
        return str(state).upper(), None
    except Exception as exc:  # noqa: BLE001 - boundary: diagnostic Forge reads return the error as diagnostic data
        return None, str(exc)


def _check_issue_labels(
    forge: Forge | None, issue_number: int
) -> tuple[frozenset[str] | None, str | None]:
    """Return (labels, error_message). labels is None on error."""
    if forge is None:
        return None, "Forge is not configured"
    try:
        raw_labels = forge.get_issue_labels(issue_number)
    except Exception as exc:  # noqa: BLE001 - boundary: diagnostic Forge reads return the error as diagnostic data
        return None, str(exc)
    if isinstance(raw_labels, str | bytes) or not isinstance(raw_labels, Iterable):
        return frozenset(), None
    return frozenset(str(label) for label in raw_labels), None


def _status_inspection_command(parent_issue_number: int | None) -> str:
    if parent_issue_number is not None:
        return f"orchestune status -p {parent_issue_number}"
    return "orchestune status"


def _release_to_review_command(issue_number: int, claim_id: str) -> str:
    return (
        f"orchestune recover --issue {issue_number} "
        f"--claim-id {claim_id} --release-to-review "
        f'--reason "worker stopped" --apply'
    )


def _observe_process_state(
    pid: int | None,
) -> tuple[Literal["alive", "dead", "unknown"], str]:
    if pid is None:
        return (
            "unknown",
            "PID not recorded; process state unknown; manual inspection required",
        )
    if process_utils.is_process_alive(pid):
        return "alive", f"Worker process {pid} is running; claim retained"
    return "dead", f"Worker process {pid} is not running; inspect and release if safe"


def _resolve_issue_state_and_labels(
    forge: Forge | None,
    issue_number: int,
    cached_issue: IssueRecord | None,
) -> tuple[str | None, frozenset[str] | None, str | None]:
    if cached_issue is not None:
        return (
            str(cached_issue.state).upper(),
            frozenset(str(label) for label in cached_issue.labels),
            None,
        )
    state, forge_error = _check_issue_state(forge, issue_number)
    if state in _CLOSED_STATES:
        return state, None, forge_error
    labels: frozenset[str] | None = None
    if forge_error is None:
        labels, label_error = _check_issue_labels(forge, issue_number)
        if label_error is not None:
            forge_error = label_error
    return state, labels, forge_error


def _diagnose_single_interactive_claim(
    active: ActiveWorktree,
    forge: Forge | None,
    *,
    parent_issue_number: int | None = None,
    cached_issue: IssueRecord | None = None,
) -> InteractiveClaimInspectionRequired | None:
    issue_number = active.core.issue_number
    claim_id = active.claim.claim_id or ""

    state, labels, forge_error = _resolve_issue_state_and_labels(
        forge, issue_number, cached_issue
    )
    if state in _CLOSED_STATES:
        # Handled by closed_target GC
        return None

    pid = active.launch.pid if active.launch is not None else None
    process_state: Literal["alive", "dead", "unknown"]
    if forge_error is not None:
        process_state = "unknown"
        reason = f"Forge check failed ({forge_error}); claim retained"
        recovery_command = _status_inspection_command(parent_issue_number)
    elif labels is not None and StatusLabel.DONE.value in labels:
        process_state, _ = _observe_process_state(pid)
        reason = (
            "Issue is status:done (awaiting integration); "
            "claim will be auto-released by closed_target GC after integration PR merges"
        )
        recovery_command = _status_inspection_command(parent_issue_number)
    else:
        process_state, reason = _observe_process_state(pid)
        recovery_command = _release_to_review_command(issue_number, claim_id)

    return InteractiveClaimInspectionRequired(
        issue_number=issue_number,
        claim_id=claim_id,
        branch=active.core.branch or "",
        worktree=active.core.worktree_path or "",
        pid=pid,
        process_state=process_state,
        reason=reason,
        recovery_command=recovery_command,
    )


def diagnose_unattended_interactive_claims(
    run_state: RunState,
    config: DispatcherConfig,
    open_prs: Sequence[PrRecord] | None = None,
    *,
    forge: Forge | None = None,
    issues_by_number: Mapping[int, IssueRecord] | None = None,
) -> list[InteractiveClaimInspectionRequired]:
    """Diagnose OPEN interactive claims requiring operator inspection."""
    active_forge = forge if forge is not None else config.forge
    events: list[InteractiveClaimInspectionRequired] = []

    for active in sorted(
        run_state.active_worktrees.values(), key=lambda a: a.core.issue_number
    ):
        if active.claim.owner_kind != OwnerKind.INTERACTIVE:
            continue
        if has_completion_reservation(active) or lifecycle(active) in {
            ActiveWorktreeLifecycle.COMPLETING,
            ActiveWorktreeLifecycle.HANDOFF_READY,
        }:
            continue

        diag = _diagnose_single_interactive_claim(
            active,
            active_forge,
            parent_issue_number=config.parent_issue_number,
            cached_issue=(
                issues_by_number.get(active.core.issue_number)
                if issues_by_number is not None
                else None
            ),
        )
        if diag is not None:
            events.append(diag)

    return events


__all__ = ["diagnose_unattended_interactive_claims"]
