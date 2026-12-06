"""External operator recovery with fresh checks and one atomic ledger write."""

from __future__ import annotations

import json
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import orchestune.claim.workspace as claim_workspace
from orchestune.claim.inspection import inspect_claim
from orchestune.claim.local_identity import registered_claim_path
from orchestune.claim.workspace import ClaimWorkspace, repository_identities_equal
from orchestune.infra.json_state import write_json_atomic
from orchestune.infra.process_utils import FileLock
from orchestune.ledger.external_stop_receipts import (
    confirmation_key,
    confirmation_record,
    execution_identity,
    matching_confirmation,
    valid_confirmation,
)
from orchestune.ledger.recovery_receipts import (
    ExternalStopConfirmation,
    RecoveryReceiptValue,
    ReleaseReceipt,
)
from orchestune.ledger.run_state import (
    ActiveWorktree,
    RunState,
    load_run_state_readonly,
)
from orchestune.recovery import external_execution
from orchestune.recovery.contracts import RecoveryRequest, RecoveryResult
from orchestune.recovery.external_completion import completion_retention
from orchestune.worktree_ops.claim_marker import claim_lock_path


def _matches_expected_identity(
    identity: Any,
    workspace: ClaimWorkspace,
    expected_claim_id: str | None,
    expected_external_id: str | None,
    expected_launch_attempt_id: str | None,
) -> bool:
    return (
        repository_identities_equal(
            workspace.repository_identity, identity.repository_id
        )
        and (expected_claim_id is None or identity.claim_id == expected_claim_id)
        and (
            expected_external_id is None or identity.external_id == expected_external_id
        )
        and (
            expected_launch_attempt_id is None
            or identity.launch_attempt_id == expected_launch_attempt_id
        )
    )


def _select(
    issue_number: int,
    state: RunState,
    workspace: ClaimWorkspace,
    *,
    expected_claim_id: str | None = None,
    expected_external_id: str | None = None,
    expected_launch_attempt_id: str | None = None,
) -> tuple[str, ActiveWorktree] | None:
    matches = [
        (k, a)
        for k, a in state.active_worktrees.items()
        if a.core.issue_number == issue_number
    ]
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError("ambiguous active claims")
    key, active = matches[0]
    identity = execution_identity(active)
    if not _matches_expected_identity(
        identity,
        workspace,
        expected_claim_id,
        expected_external_id,
        expected_launch_attempt_id,
    ):
        raise ValueError("external execution generation changed")
    receipts = _requested_confirmations(
        issue_number,
        state,
        workspace,
        claim_id=identity.claim_id,
        external_id=identity.external_id,
        launch_attempt_id=identity.launch_attempt_id,
    )
    if receipts and (
        len(receipts) != 1
        or receipts[0][0] != confirmation_key(active)
        or receipts[0][1].execution_identity != identity
    ):
        raise ValueError("external execution generation changed")
    return key, active


def _absent(
    issue_number: int, state: RunState, workspace: ClaimWorkspace
) -> RecoveryResult:
    matches = _requested_confirmations(issue_number, state, workspace)
    if len(matches) != 1 or not valid_confirmation(*matches[0]):
        raise ValueError("no unique valid external confirmation")
    key, confirmation = matches[0]
    release: RecoveryReceiptValue | None = state.recovery_receipts.get(
        f"{workspace.repository_identity}::{issue_number}::{confirmation.claim_id}::release",
        None,
    )
    released = (
        isinstance(release, ReleaseReceipt)
        and release.confirmation_receipt_key == key
        and repository_identities_equal(
            workspace.repository_identity, release.repository_id
        )
        and release.issue_number == issue_number
        and release.claim_id == confirmation.claim_id
        and release.execution_identity == confirmation.execution_identity
    )
    if (
        isinstance(release, ReleaseReceipt)
        and release.confirmation_receipt_key == key
        and not _valid_linked_release(key, release)
    ):
        raise ValueError("external_release_receipt_invalid")
    action = "already_external_stop_confirmed_" + (
        "released" if released else "active_absent"
    )
    return RecoveryResult(
        True, issue_number, action, "saved operator confirmation; active absent"
    )


def _requested_confirmations(
    issue_number: int,
    state: RunState,
    workspace: ClaimWorkspace,
    *,
    claim_id: str | None = None,
    external_id: str | None = None,
    launch_attempt_id: str | None = None,
) -> list[tuple[str, ExternalStopConfirmation]]:
    matches = [
        (k, r)
        for k, r in state.recovery_receipts.items()
        if isinstance(r, ExternalStopConfirmation)
        and repository_identities_equal(workspace.repository_identity, r.repository_id)
        and r.issue_number == issue_number
        and (claim_id is None or r.claim_id == claim_id)
        and (external_id is None or r.external_id == external_id)
        and (launch_attempt_id is None or r.launch_attempt_id == launch_attempt_id)
    ]
    return matches


def _valid_linked_release(key: str, release: RecoveryReceiptValue | None) -> bool:
    return (
        isinstance(release, ReleaseReceipt)
        and release.confirmation_receipt_key == key
        and release.execution_identity is not None
        and release.active.value.claim.claim_id == release.claim_id
    )


def _inspect(
    request: RecoveryRequest,
    active: ActiveWorktree,
    state: RunState,
    workspace: ClaimWorkspace,
    cwd: Path,
) -> tuple[dict[str, Any], str | None, bool]:
    diagnostics, problem = inspect_claim(
        active, state, workspace, cwd, restore_marker=False, external=True
    )
    if problem:
        return diagnostics, problem, True
    retain, completion_reason = completion_retention(active, state)
    key = confirmation_key(active)
    if key in state.recovery_receipts and not matching_confirmation(
        state, active, workspace.repository_identity
    ):
        return diagnostics, "external_confirmation_invalid", retain
    runtime, reason = external_execution.read_runtime(active, workspace)
    diagnostics.update(
        runtime_state=runtime,
        stop_evidence_source="provider"
        if runtime == "stopped"
        else "operator"
        if runtime == "unknown"
        else None,
        provider_observation_reason=reason,
        completion_decision=completion_reason,
    )
    return (
        diagnostics,
        "external_execution_running" if runtime == "running" else None,
        retain,
    )


def recover_external(
    request: RecoveryRequest,
    workspace: ClaimWorkspace,
    cwd: Path,
    *,
    reason: str | None = None,
) -> RecoveryResult:
    primary, checkout = claim_workspace.resolve_checkout_roots(cwd)
    if primary != checkout:
        raise ValueError("run recovery from the primary checkout")
    state = load_run_state_readonly(workspace.run_state_path)
    selected = _select(request.issue_number, state, workspace)
    if selected is None:
        return _absent(request.issue_number, state, workspace)
    _key, active = selected
    diagnostics, problem, retain = _inspect(request, active, state, workspace, cwd)
    if problem:
        return RecoveryResult(False, request.issue_number, "held", problem, diagnostics)
    if not request.apply:
        action = "would_external_stop_confirm_" + (
            "active_retained" if retain else "release"
        )
        return RecoveryResult(
            True,
            request.issue_number,
            action,
            "verified external generation; work retained",
            diagnostics,
        )
    effective_reason = (
        reason or request.reason or "external execution confirmed stopped by operator"
    ).strip()
    return _apply_external(request, workspace, cwd, active, effective_reason)


def _apply_external(
    request: RecoveryRequest,
    workspace: ClaimWorkspace,
    cwd: Path,
    active: ActiveWorktree,
    effective_reason: str,
) -> RecoveryResult:
    target = registered_claim_path(active, workspace.run_state_path)
    expected_identity = execution_identity(active)
    with (
        FileLock(claim_lock_path(target), timeout=request.timeout_seconds)
        if active.core.worktree_path
        else nullcontext()
    ):
        fresh = load_run_state_readonly(workspace.run_state_path)
        selected = _select(
            request.issue_number,
            fresh,
            workspace,
            expected_claim_id=expected_identity.claim_id,
            expected_external_id=expected_identity.external_id,
            expected_launch_attempt_id=expected_identity.launch_attempt_id,
        )
        if selected is None or execution_identity(selected[1]) != expected_identity:
            raise ValueError("external execution generation changed")
        diagnostics, problem, retain = _inspect(
            request, selected[1], fresh, workspace, cwd
        )
        if problem:
            return RecoveryResult(
                False, request.issue_number, "held", problem, diagnostics
            )
        return _save(
            request,
            workspace,
            selected[0],
            selected[1],
            fresh,
            retain,
            diagnostics,
            cwd,
            effective_reason,
        )


def _save(
    request: RecoveryRequest,
    workspace: ClaimWorkspace,
    key: str,
    active: ActiveWorktree,
    state: RunState,
    retain: bool,
    diagnostics: dict[str, Any],
    cwd: Path,
    effective_reason: str,
) -> RecoveryResult:
    state, active, retain = _refresh_after_observation(
        request, workspace, active, cwd, diagnostics
    )
    confirmation = confirmation_key(active)
    existed = confirmation in state.recovery_receipts
    if retain and existed:
        return RecoveryResult(
            True,
            request.issue_number,
            "already_external_stop_confirmed_active_retained",
            "first confirmation retained",
            diagnostics,
        )
    raw = json.loads(workspace.run_state_path.read_text(encoding="utf-8"))
    receipts = raw.setdefault("recovery_receipts", {})
    confirmation_value = confirmation_record(active, effective_reason)
    receipts.setdefault(confirmation, confirmation_value.to_dict())
    if not retain:
        release_key = f"{workspace.repository_identity}::{request.issue_number}::{active.claim.claim_id}::release"
        if release_key in receipts and not _valid_linked_release(
            confirmation, state.recovery_receipts.get(release_key)
        ):
            raise ValueError("external_release_receipt_invalid")
        release = _linked_release_record(confirmation_value, confirmation)
        receipts.setdefault(release_key, release.to_dict())
        del raw["active_worktrees"][key]
    write_json_atomic(workspace.run_state_path, raw)
    action = "external_stop_confirmed_" + ("active_retained" if retain else "released")
    return RecoveryResult(
        True,
        request.issue_number,
        action,
        "worktree, branch, marker and GitHub retained",
        diagnostics,
    )


def _linked_release_record(
    confirmation_value: ExternalStopConfirmation, confirmation: str
) -> ReleaseReceipt:
    return ReleaseReceipt(
        schema_version=1,
        repository_id=confirmation_value.repository_id,
        issue_number=confirmation_value.issue_number,
        claim_id=confirmation_value.claim_id,
        operation="release",
        reason=confirmation_value.reason,
        recorded_at=confirmation_value.recorded_at,
        worktree_action=confirmation_value.worktree_action,
        active=confirmation_value.active,
        confirmation_receipt_key=confirmation,
        source=confirmation_value.source,
        confirmed_external_stopped=confirmation_value.confirmed_external_stopped,
        launch_attempt_id=confirmation_value.launch_attempt_id,
        external_id=confirmation_value.external_id,
        execution_identity=confirmation_value.execution_identity,
    )


def _refresh_after_observation(
    request: RecoveryRequest,
    workspace: ClaimWorkspace,
    active: ActiveWorktree,
    cwd: Path,
    diagnostics: dict[str, Any],
) -> tuple[RunState, ActiveWorktree, bool]:
    state = load_run_state_readonly(workspace.run_state_path)
    expected_identity = execution_identity(active)
    selected = _select(
        request.issue_number,
        state,
        workspace,
        expected_claim_id=expected_identity.claim_id,
        expected_external_id=expected_identity.external_id,
        expected_launch_attempt_id=expected_identity.launch_attempt_id,
    )
    if selected is None or execution_identity(selected[1]) != expected_identity:
        raise ValueError("external execution generation changed")
    current = selected[1]
    _, problem = inspect_claim(
        current, state, workspace, cwd, restore_marker=False, external=True
    )
    if problem:
        raise ValueError(problem)
    retain, completion_reason = completion_retention(current, state)
    diagnostics["completion_decision"] = completion_reason
    active = current
    confirmation = confirmation_key(active)
    if confirmation in state.recovery_receipts and not matching_confirmation(
        state, active, workspace.repository_identity
    ):
        raise ValueError("external_confirmation_invalid")
    return state, active, retain
