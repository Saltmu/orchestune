"""Human-authorized restart of completed blocked local claim generations."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from orchestune.claim.inspection import inspect_claim
from orchestune.claim.issue_metadata import update_issue_claim_metadata
from orchestune.claim.local_identity import (
    registered_claim_path,
    validate_claim_worktree,
)
from orchestune.claim.ownership import with_claim
from orchestune.claim.workspace import ClaimWorkspace
from orchestune.claim.worktree_reclaim import changes_outside_footprint
from orchestune.complete.journal import with_completion
from orchestune.forge import GitHubForge
from orchestune.infra.json_state import write_json_atomic
from orchestune.infra.process_utils import FileLock
from orchestune.labels import StatusLabel
from orchestune.ledger.active_codec import (
    encode_active_worktree,
)
from orchestune.ledger.active_lifecycle import has_completion_reservation
from orchestune.ledger.active_records import ActiveCompletionJournal, LaunchInfo
from orchestune.ledger.completion_reservations import completion_handoff_matches_active
from orchestune.ledger.recovery_receipts import (
    RESTART_BLOCKED_OPERATION,
    RecoveryActiveSnapshot,
    RestartBlockedReceipt,
    recovery_receipt_key,
)
from orchestune.ledger.run_state import (
    ActiveWorktree,
    RunState,
    load_run_state_readonly,
)
from orchestune.ledger.status_labels import (
    PRIMARY_STATUS_LABELS,
    TERMINAL_ESCALATION_LABELS,
)
from orchestune.recovery.contracts import RecoveryRequest, RecoveryResult
from orchestune.worktree_ops.claim_marker import (
    claim_lock_path,
    read_claim_marker,
    write_claim_marker,
)


def _receipt_key(issue_number: int, claim_id: str, workspace: ClaimWorkspace) -> str:
    return recovery_receipt_key(
        workspace.repository_identity,
        issue_number,
        claim_id,
        RESTART_BLOCKED_OPERATION,
    )


def _approved_issue(forge: Any, issue_number: int) -> Any:
    issue = forge.get_issue(issue_number)
    labels = set(forge.get_issue_labels(issue_number))
    if issue is None or forge.get_issue_state(issue_number).upper() != "OPEN":
        raise ValueError("Restart requires an open Issue")
    if labels & set(PRIMARY_STATUS_LABELS) != {StatusLabel.IN_PROGRESS} or labels & set(
        TERMINAL_ESCALATION_LABELS
    ):
        raise ValueError(
            "Human must resolve the blocker and set status:in-progress first"
        )
    return issue


def _publish_metadata(forge: Any, active: ActiveWorktree) -> None:
    issue = forge.get_issue(active.core.issue_number)
    if issue is None:
        raise ValueError("Restart Issue metadata is unavailable")
    body = update_issue_claim_metadata(
        issue.body,
        active.claim.owner_kind,
        _required_claim_id(active),
        active.claim.reservation_kind,
    )
    if body != issue.body:
        _approved_issue(forge, active.core.issue_number)
        forge.update_issue_body(issue.number, body)


def _assert_restartable_owner(active: ActiveWorktree) -> None:
    if active.launch.external_id:
        raise ValueError("Restart supports only interactive or local dispatch claims")
    if active.claim.owner_kind in {"interactive", "dispatch"}:
        return
    raise ValueError("Restart supports only interactive or local dispatch claims")


def _verify_footprint(active: ActiveWorktree, target: Path) -> None:
    if not active.core.declared_footprint:
        return
    outside = changes_outside_footprint(target, active.claim.base_sha, active)
    if outside:
        raise ValueError(
            "retained changes are outside the reservation footprint: "
            + ", ".join(outside)
        )


def _selected(
    issue_number: int,
    claim_id: str,
    state: RunState,
    workspace: ClaimWorkspace,
    cwd: Path,
) -> ActiveWorktree:
    active = state.active_worktrees.get(str(issue_number))
    if active is None or active.claim.claim_id != claim_id:
        raise ValueError(
            f"Claim generation changed or active claim is absent; for an eligible orphan PR, preview orchestune agent claim {issue_number} --adopt-pr <PR>"
        )
    _assert_restartable_owner(active)
    _, problem = inspect_claim(active, state, workspace, cwd, restore_marker=False)
    if problem:
        raise ValueError(problem)
    target = validate_claim_worktree(active, workspace.run_state_path)
    _verify_footprint(active, target)
    if (
        active.completion.completion_result != "blocked"
        or not completion_handoff_matches_active(state, active)
    ):
        raise ValueError("Restart requires a verified handed-off blocked completion")
    return active


def _find_restart_receipt(
    issue_number: int,
    claim_id: str,
    state: RunState,
    workspace: ClaimWorkspace,
) -> RestartBlockedReceipt | None:
    direct = state.recovery_receipts.get(
        _receipt_key(issue_number, claim_id, workspace)
    )
    if direct is not None:
        if not isinstance(direct, RestartBlockedReceipt):
            raise ValueError("Invalid restart receipt phase")
        return direct
    active = state.active_worktrees.get(str(issue_number))
    if active is not None and has_completion_reservation(active):
        return None
    for value in reversed(list(state.recovery_receipts.values())):
        if (
            isinstance(value, RestartBlockedReceipt)
            and value.repository_id == workspace.repository_identity
            and value.issue_number == issue_number
            and value.new_claim_id == claim_id
            and value.phase == "restarted"
        ):
            return value
    return None


def _validate_restart_receipt(
    receipt: RestartBlockedReceipt,
    issue_number: int,
    claim_id: str,
    workspace: ClaimWorkspace,
) -> None:
    if receipt.phase not in {"prepared", "restarted"}:
        raise ValueError("Invalid restart receipt phase")
    if (
        receipt.schema_version != 1
        or receipt.repository_id != workspace.repository_identity
        or receipt.issue_number != issue_number
        or (receipt.claim_id != claim_id and receipt.new_claim_id != claim_id)
        or receipt.operation != RESTART_BLOCKED_OPERATION
    ):
        raise ValueError("Invalid restart receipt identity")


def _replayed(
    request: RecoveryRequest,
    claim_id: str,
    reason: str,
    state: RunState,
    workspace: ClaimWorkspace,
    cwd: Path,
    forge: Any,
) -> RecoveryResult | None:
    issue_number = request.issue_number
    receipt = _find_restart_receipt(issue_number, claim_id, state, workspace)
    if receipt is None:
        return None
    _validate_restart_receipt(receipt, issue_number, claim_id, workspace)
    active = state.active_worktrees.get(str(issue_number))
    if receipt.phase == "prepared" and active is not None:
        return _resume_prepared(
            request, claim_id, reason, receipt, active, state, workspace, cwd, forge
        )
    if (
        receipt.reason != reason
        or active is None
        or active.claim.claim_id != receipt.new_claim_id
    ):
        raise ValueError("Restart receipt differs or claim generation changed")
    validate_claim_worktree(active, workspace.run_state_path)
    if request.apply:
        _publish_metadata(forge, active)
    return RecoveryResult(
        True,
        issue_number,
        "already_restarted_blocked",
        "Saved restart receipt",
        {"claim_id": active.claim.claim_id, "worktree": active.core.worktree_path},
    )


def _validate_prepared_resume(
    claim_id: str,
    reason: str,
    receipt: RestartBlockedReceipt,
    active: ActiveWorktree,
    state: RunState,
    workspace: ClaimWorkspace,
    cwd: Path,
) -> tuple[Path, dict[str, Any]]:
    try:
        _assert_restartable_owner(active)
    except ValueError as error:
        raise ValueError("Prepared restart source differs") from error
    if (
        receipt.reason != reason
        or active.claim.claim_id != claim_id
        or active.completion.completion_result != "blocked"
        or not completion_handoff_matches_active(state, active)
    ):
        raise ValueError("Prepared restart source differs")
    target = validate_claim_worktree(
        active, workspace.run_state_path, require_marker=False
    )
    marker = read_claim_marker(target)
    if (
        not marker
        or marker.get("claim_id") not in {claim_id, receipt.new_claim_id}
        or marker.get("branch") != active.core.branch
        or marker.get("base_sha") != active.claim.base_sha
    ):
        raise ValueError("Prepared restart marker differs")
    _, problem = inspect_claim(active, state, workspace, cwd, restore_marker=False)
    if problem not in {None, "claim marker belongs to another generation"}:
        raise ValueError(problem)
    return target, marker


def _resume_prepared(
    request: RecoveryRequest,
    claim_id: str,
    reason: str,
    receipt: RestartBlockedReceipt,
    active: ActiveWorktree,
    state: RunState,
    workspace: ClaimWorkspace,
    cwd: Path,
    forge: Any,
) -> RecoveryResult | None:
    issue_number = request.issue_number
    target, marker = _validate_prepared_resume(
        claim_id, reason, receipt, active, state, workspace, cwd
    )
    raw = json.loads(workspace.run_state_path.read_text(encoding="utf-8"))
    if raw["active_worktrees"][str(issue_number)] != receipt.active.to_json():
        raise ValueError("Prepared restart active snapshot differs")
    _planned_replacement(active, receipt)
    _approved_issue(forge, issue_number)
    if not request.apply:
        return RecoveryResult(
            True,
            issue_number,
            "would_resume_blocked_restart",
            "Prepared restart will be reconciled without losing work",
        )
    with FileLock(claim_lock_path(target), timeout=request.timeout_seconds):
        _write_marker(target, active, bool(marker.get("branch_created", False)))
    return None


def _replacement(active: ActiveWorktree) -> ActiveWorktree:
    restarted = with_claim(
        active,
        replace(
            active.claim,
            owner_kind="interactive",
            claim_id=f"claim-{uuid4().hex}",
            claimed_at=datetime.now(UTC).timestamp(),
        ),
    )
    if active.claim.owner_kind == "dispatch":
        restarted = replace(restarted, launch=LaunchInfo())
    return with_completion(
        restarted,
        ActiveCompletionJournal(
            completion_policy_config=active.completion.completion_policy_config
        ),
    )


def _write_marker(target: Path, active: ActiveWorktree, branch_created: bool) -> None:
    write_claim_marker(
        target,
        claim_id=_required_claim_id(active),
        branch=active.core.branch,
        base_sha=active.claim.base_sha,
        branch_created=branch_created,
    )


def _required_claim_id(active: ActiveWorktree) -> str:
    claim_id = active.claim.claim_id
    if not isinstance(claim_id, str) or not claim_id.strip():
        raise ValueError("Blocked restart requires a non-empty claim_id")
    return claim_id


def _persist(path: Path, raw: dict[str, Any]) -> None:
    try:
        write_json_atomic(path, raw)
    except OSError:
        if json.loads(path.read_text(encoding="utf-8")) != raw:
            raise


def _save_restart(
    issue_number: int,
    claim_id: str,
    reason: str,
    workspace: ClaimWorkspace,
    active: ActiveWorktree,
) -> ActiveWorktree:
    active_claim_id = _required_claim_id(active)
    if claim_id != active_claim_id:
        raise ValueError("Restart receipt requires a matching claim_id")
    if not reason.strip():
        raise ValueError("Restart receipt requires a reason")
    target = registered_claim_path(active, workspace.run_state_path)
    marker = read_claim_marker(target)
    assert marker is not None
    raw = json.loads(workspace.run_state_path.read_text(encoding="utf-8"))
    original = dict(raw["active_worktrees"][str(issue_number)])
    rkey = _receipt_key(issue_number, claim_id, workspace)
    pending = load_run_state_readonly(workspace.run_state_path).recovery_receipts.get(
        rkey
    )
    if pending is not None and not isinstance(pending, RestartBlockedReceipt):
        raise ValueError("Invalid prepared restart receipt")
    replacement = (
        _planned_replacement(active, pending) if pending else _replacement(active)
    )
    receipt = RestartBlockedReceipt(
        schema_version=1,
        repository_id=workspace.repository_identity,
        issue_number=issue_number,
        claim_id=claim_id,
        operation=RESTART_BLOCKED_OPERATION,
        phase="prepared",
        reason=reason,
        new_claim_id=_required_claim_id(replacement),
        recorded_at=pending.recorded_at if pending else datetime.now(UTC).isoformat(),
        worktree_action="retain",
        active=RecoveryActiveSnapshot.from_json(original),
        replacement=RecoveryActiveSnapshot.from_json(
            encode_active_worktree(replacement)
        ),
    )
    raw.setdefault("recovery_receipts", {})[rkey] = receipt.to_dict()
    _persist(workspace.run_state_path, raw)
    return _finish_restart_transition(
        issue_number, rkey, workspace, target, active, replacement, receipt, marker, raw
    )


def _finish_restart_transition(
    issue_number: int,
    rkey: str,
    workspace: ClaimWorkspace,
    target: Path,
    active: ActiveWorktree,
    replacement: ActiveWorktree,
    receipt: RestartBlockedReceipt,
    marker: dict[str, Any],
    raw: dict[str, Any],
) -> ActiveWorktree:
    _write_marker(target, replacement, bool(marker.get("branch_created", False)))
    raw["active_worktrees"][str(issue_number)].update(
        encode_active_worktree(replacement)
    )
    raw["recovery_receipts"][rkey] = replace(receipt, phase="restarted").to_dict()
    try:
        _persist(workspace.run_state_path, raw)
    except OSError:
        persisted = load_run_state_readonly(workspace.run_state_path)
        current = persisted.active_worktrees.get(str(issue_number))
        if current is None or current.claim.claim_id != replacement.claim.claim_id:
            _write_marker(target, active, bool(marker.get("branch_created", False)))
            raise
    return replacement


def _planned_replacement(
    active: ActiveWorktree, receipt: RestartBlockedReceipt
) -> ActiveWorktree:
    try:
        replacement = receipt.replacement.value
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("Invalid prepared restart replacement") from error
    restarted = with_claim(
        active,
        replace(
            active.claim,
            owner_kind="interactive",
            claim_id=replacement.claim.claim_id,
            claimed_at=replacement.claim.claimed_at,
        ),
    )
    if active.claim.owner_kind == "dispatch":
        restarted = replace(restarted, launch=LaunchInfo())
    expected = with_completion(
        restarted,
        ActiveCompletionJournal(
            completion_policy_config=active.completion.completion_policy_config
        ),
    )
    if (
        replacement != expected
        or not replacement.claim.claim_id
        or replacement.claim.claim_id == active.claim.claim_id
        or replacement.claim.claim_id != receipt.new_claim_id
    ):
        raise ValueError("Prepared restart replacement differs")
    return replacement


def _resolve_restart_claim_id(
    state: RunState, issue_number: int, claim_id: str | None
) -> str:
    if claim_id is not None:
        return claim_id
    active_entry = state.active_worktrees.get(str(issue_number))
    if active_entry is None or not active_entry.claim.claim_id:
        raise ValueError(
            f"Claim generation changed or active claim is absent; for an eligible orphan PR, preview orchestune agent claim {issue_number} --adopt-pr <PR>"
        )
    return active_entry.claim.claim_id


def _apply_restart_under_lock(
    request: RecoveryRequest,
    workspace: ClaimWorkspace,
    cwd: Path,
    forge: Any,
    active: ActiveWorktree,
    claim_id: str,
    reason: str,
    diagnostics: dict[str, Any],
) -> RecoveryResult:
    with FileLock(
        claim_lock_path(registered_claim_path(active, workspace.run_state_path)),
        timeout=request.timeout_seconds,
    ):
        state = load_run_state_readonly(workspace.run_state_path)
        fresh = _selected(request.issue_number, claim_id, state, workspace, cwd)
        _approved_issue(forge, request.issue_number)
        replacement = _save_restart(
            request.issue_number, claim_id, reason, workspace, fresh
        )
        _publish_metadata(forge, replacement)
    return RecoveryResult(
        True,
        request.issue_number,
        "restarted_blocked",
        "Old Outcome retained; continue in the same worktree with the new claim generation",
        {**diagnostics, "new_claim_id": replacement.claim.claim_id},
    )


def restart_blocked(
    request: RecoveryRequest,
    workspace: ClaimWorkspace,
    cwd: Path,
    forge: Any = None,
    *,
    claim_id: str | None = None,
    reason: str | None = None,
) -> RecoveryResult:
    forge = forge or GitHubForge(timeout_seconds=30)
    state = load_run_state_readonly(workspace.run_state_path)
    resolved_claim_id = _resolve_restart_claim_id(state, request.issue_number, claim_id)
    resolved_reason = (
        reason or request.reason or "restart handed-off blocked claim in new generation"
    ).strip()
    replay = _replayed(
        request, resolved_claim_id, resolved_reason, state, workspace, cwd, forge
    )
    if replay is not None:
        return replay
    active = _selected(request.issue_number, resolved_claim_id, state, workspace, cwd)
    _approved_issue(forge, request.issue_number)
    diagnostics = {
        "claim_id": active.claim.claim_id,
        "worktree": active.core.worktree_path,
        "completion_id": active.completion.completion_id,
    }
    if not request.apply:
        return RecoveryResult(
            True,
            request.issue_number,
            "would_restart_blocked",
            "Old Outcome and worktree retained; new claim generation will be created",
            diagnostics,
        )
    return _apply_restart_under_lock(
        request,
        workspace,
        cwd,
        forge,
        active,
        resolved_claim_id,
        resolved_reason,
        diagnostics,
    )
