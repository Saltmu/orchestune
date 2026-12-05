"""Unified auto-diagnosing recovery service with TOCTOU protection (#2169)."""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from orchestune.claim.inspection import inspect_claim
from orchestune.claim.local_identity import registered_claim_path
from orchestune.claim.workspace import ClaimWorkspace, resolve_claim_workspace
from orchestune.forge import Forge
from orchestune.infra.git_cli import inspect_worktree_status
from orchestune.infra.json_state import write_json_atomic
from orchestune.infra.process_utils import FileLock, run_state_lock
from orchestune.labels import StatusLabel
from orchestune.ledger.active_codec import decode_active_worktree
from orchestune.ledger.recovery_receipts import (
    RELEASE_OPERATION,
    RestartBlockedReceipt,
    record_recovery_in_raw,
)
from orchestune.ledger.run_state import (
    ActiveWorktree,
    RunState,
    load_run_state_readonly,
)
from orchestune.recovery.abandoned_in_progress import release_abandoned_in_progress
from orchestune.recovery.blocked_restart import restart_blocked
from orchestune.recovery.contracts import (
    RecoveryPlan,
    RecoveryRequest,
    RecoveryResult,
)
from orchestune.recovery.diagnose import (
    RecoveryObservation,
    observe_recovery,
    plan_recovery,
)
from orchestune.recovery.external_service import recover_external
from orchestune.recovery.release_review import (
    apply_release_review_label,
    verify_release_review_target,
)
from orchestune.worktree_ops.claim_marker import claim_lock_path, write_claim_marker


def _plan_diagnostics(obs: RecoveryObservation, plan: RecoveryPlan) -> dict[str, Any]:
    diag = dict(plan.diagnostics or obs.to_diagnostics())
    diag["plan_action"] = plan.action
    diag["plan_summary"] = plan.summary
    if plan.next_command:
        diag["next_action"] = plan.next_command
    if plan.target_status:
        diag["target_status"] = plan.target_status
    return diag


def _already_released_result(
    request: RecoveryRequest,
    workspace: ClaimWorkspace,
    receipt_key: str,
) -> RecoveryResult:
    try:
        raw = json.loads(workspace.run_state_path.read_text(encoding="utf-8"))
        receipt = raw["recovery_receipts"][receipt_key]
        released_active = decode_active_worktree(receipt["active"])
        worktree = released_active.core.worktree_path
        worktree_path = (
            registered_claim_path(released_active, workspace.run_state_path)
            if worktree
            else None
        )
        diagnostics: dict[str, Any] = {
            "release_operation": RELEASE_OPERATION,
            "release_reason": receipt.get("reason"),
            "released_at": receipt.get("recorded_at"),
            "worktree": worktree,
            "worktree_action": receipt.get("worktree_action"),
            "worktree_status": (
                "absent"
                if worktree_path is None or not worktree_path.is_dir()
                else inspect_worktree_status(worktree_path).value
            ),
        }
    except (KeyError, TypeError, ValueError, OSError):
        diagnostics = {"release_reason": "unreadable"}
    return RecoveryResult(
        True,
        request.issue_number,
        "already_released",
        "saved release receipt",
        diagnostics,
    )


def _apply_clear_human_review(
    request: RecoveryRequest,
    forge: Forge | None,
    plan: RecoveryPlan,
    diagnostics: dict[str, Any],
) -> RecoveryResult:
    if forge is None:
        return RecoveryResult(
            False,
            request.issue_number,
            "held",
            "Forge is required for clear_human_review",
            diagnostics,
        )
    forge.remove_label(request.issue_number, StatusLabel.BLOCKED_HUMAN_REVIEW.value)
    return RecoveryResult(
        True,
        request.issue_number,
        "cleared_human_review",
        plan.reason,
        diagnostics,
    )


def _save_recovery(
    request: RecoveryRequest,
    workspace: ClaimWorkspace,
    key: str,
    active: ActiveWorktree,
    operation: str,
    reason: str,
) -> None:
    raw = json.loads(workspace.run_state_path.read_text(encoding="utf-8"))
    record_recovery_in_raw(
        raw,
        key,
        active,
        repository_id=workspace.repository_identity,
        issue_number=request.issue_number,
        operation=operation,
        reason=reason,
    )
    write_json_atomic(workspace.run_state_path, raw)


def _apply_active_operation(
    request: RecoveryRequest,
    workspace: ClaimWorkspace,
    cwd: Path,
    obs: RecoveryObservation,
    plan: RecoveryPlan,
    state: RunState,
    *,
    forge: Forge | None = None,
    release_to_review: bool = False,
    restore_marker: bool = False,
) -> RecoveryResult:
    assert obs.active is not None and obs.active_key is not None
    active = obs.active
    key = obs.active_key
    operation = "restore-marker" if restore_marker else "release"
    target = registered_claim_path(active, workspace.run_state_path)
    old_labels: tuple[str, ...] | None = None
    if release_to_review:
        if forge is None:
            raise ValueError("Forge is required for release_to_review")
        assert active.claim.claim_id is not None
        _issue, old_labels = verify_release_review_target(
            forge, request.issue_number, active.claim.claim_id
        )

    with (
        FileLock(claim_lock_path(target), timeout=request.timeout_seconds)
        if active.core.worktree_path and target.exists()
        else nullcontext()
    ):
        diagnostics, problem = inspect_claim(
            active,
            state,
            workspace,
            cwd,
            restore_marker=restore_marker,
            allow_repo_mismatch=request.allow_repo_mismatch,
        )
        if problem:
            return RecoveryResult(
                False, request.issue_number, "held", problem, diagnostics
            )
        if release_to_review and forge is not None and old_labels is not None:
            apply_release_review_label(forge, request.issue_number, old_labels)
        elif restore_marker:
            assert active.claim.claim_id is not None
            write_claim_marker(
                target,
                claim_id=active.claim.claim_id,
                branch=active.core.branch,
                base_sha=active.claim.base_sha,
                branch_created=False,
            )
        _save_recovery(request, workspace, key, active, operation, plan.reason)

    status = (
        "released_to_review"
        if release_to_review
        else ("marker_restored" if restore_marker else "released")
    )
    message = (
        "status transitioned to status:blocked-human-review; active claim released; worktree retained"
        if release_to_review
        else "worktree, branch and GitHub state retained"
    )
    return RecoveryResult(True, request.issue_number, status, message, diagnostics)


def _preview_result(
    request: RecoveryRequest,
    workspace: ClaimWorkspace,
    cwd: Path,
    obs: RecoveryObservation,
    plan: RecoveryPlan,
    state: RunState,
    forge: Forge | None,
) -> RecoveryResult:
    diag = _plan_diagnostics(obs, plan)
    if plan.action == "refuse_active":
        return RecoveryResult(False, request.issue_number, "held", plan.reason, diag)
    if plan.action == "recover_external":
        return recover_external(request, workspace, cwd, reason=plan.reason)
    if plan.action == "restart_blocked":
        return restart_blocked(
            request,
            workspace,
            cwd,
            forge,
            claim_id=obs.claim_id,
            reason=plan.reason,
        )
    if plan.action == "release_abandoned_in_progress":
        return release_abandoned_in_progress(request, workspace, forge)
    if plan.action == "already_released" and plan.receipt_key:
        return _already_released_result(request, workspace, plan.receipt_key)
    if plan.action == "no_action":
        return RecoveryResult(
            True, request.issue_number, "no_action", plan.reason, diag
        )
    if (
        plan.action in {"release_claim", "restore_marker", "release_to_review"}
        and obs.active is not None
        and not plan.requires_allow_repo_mismatch
    ):
        insp_diag, problem = inspect_claim(
            obs.active,
            state,
            workspace,
            cwd,
            restore_marker=(plan.action == "restore_marker"),
            allow_repo_mismatch=request.allow_repo_mismatch,
        )
        if problem:
            return RecoveryResult(
                False, request.issue_number, "held", problem, insp_diag
            )
    preview_action_map = {
        "confirm_external_stopped": "confirm_external_stopped",
        "clear_human_review": "would_clear_human_review",
        "restore_marker": "would_restore_marker",
        "release_to_review": "would_release_to_review",
        "release_claim": "would_release",
    }
    action = preview_action_map.get(plan.action, f"would_{plan.action}")
    return RecoveryResult(True, request.issue_number, action, plan.reason, diag)


def _execute_plan(
    request: RecoveryRequest,
    workspace: ClaimWorkspace,
    cwd: Path,
    obs: RecoveryObservation,
    plan: RecoveryPlan,
    state: RunState,
    forge: Forge | None,
) -> RecoveryResult:
    diag = _plan_diagnostics(obs, plan)
    if plan.action in {"refuse_active", "confirm_external_stopped"}:
        return RecoveryResult(False, request.issue_number, "held", plan.reason, diag)
    if plan.requires_allow_repo_mismatch:
        return RecoveryResult(False, request.issue_number, "held", plan.reason, diag)
    if plan.action == "recover_external":
        return recover_external(request, workspace, cwd, reason=plan.reason)
    if plan.action == "clear_human_review":
        return _apply_clear_human_review(request, forge, plan, diag)
    if plan.action == "restart_blocked":
        return restart_blocked(
            request,
            workspace,
            cwd,
            forge,
            claim_id=obs.claim_id,
            reason=plan.reason,
        )
    if plan.action == "restore_marker":
        return _apply_active_operation(
            request, workspace, cwd, obs, plan, state, restore_marker=True
        )
    if plan.action == "release_to_review":
        return _apply_active_operation(
            request,
            workspace,
            cwd,
            obs,
            plan,
            state,
            forge=forge,
            release_to_review=True,
        )
    if plan.action == "release_claim":
        return _apply_active_operation(request, workspace, cwd, obs, plan, state)
    if plan.action == "release_abandoned_in_progress":
        return release_abandoned_in_progress(request, workspace, forge)
    if plan.action == "already_released" and plan.receipt_key:
        return _already_released_result(request, workspace, plan.receipt_key)
    return RecoveryResult(True, request.issue_number, "no_action", plan.reason, diag)


def _needs_forge_for_local_state(
    state: RunState,
    workspace: ClaimWorkspace,
    issue_number: int,
    *,
    apply: bool,
    to: str,
) -> bool:
    matches = [
        active
        for active in state.active_worktrees.values()
        if active.core.issue_number == issue_number
    ]
    if len(matches) == 1:
        active = matches[0]
        if active.launch.external_id or not apply or to == "queued":
            return False
        if active.completion.completion_result == "blocked":
            return True
        if active.claim.owner_kind == "interactive" and active.launch.pid is None:
            return True
        return any(
            isinstance(value, RestartBlockedReceipt)
            and value.repository_id == workspace.repository_identity
            and value.issue_number == issue_number
            and value.new_claim_id == active.claim.claim_id
            for value in state.recovery_receipts.values()
        )
    if len(matches) > 1:
        return False
    return True


def recover_claim(
    request: RecoveryRequest,
    *,
    cwd: str | Path | None = None,
    forge: Forge | None = None,
    forge_factory: Callable[[], Forge] | None = None,
) -> RecoveryResult:
    try:
        request.validate()
        workspace = resolve_claim_workspace(cwd, explicit_state_path=request.state_path)
        current = Path(cwd or Path.cwd()).resolve()
        initial_state = load_run_state_readonly(workspace.run_state_path)
        active_forge = forge
        if (
            active_forge is None
            and forge_factory is not None
            and (
                (request.apply and request.to in {"restart", "blocked-human-review"})
                or _needs_forge_for_local_state(
                    initial_state,
                    workspace,
                    request.issue_number,
                    apply=request.apply,
                    to=request.to,
                )
            )
        ):
            active_forge = forge_factory()
        initial_obs = observe_recovery(
            request.issue_number,
            initial_state,
            workspace,
            current,
            forge=active_forge,
        )
        initial_plan = plan_recovery(initial_obs, request)
        if not request.apply:
            return _preview_result(
                request,
                workspace,
                current,
                initial_obs,
                initial_plan,
                initial_state,
                active_forge,
            )

        with run_state_lock(workspace.lock_path, timeout=request.timeout_seconds):
            fresh_state = load_run_state_readonly(workspace.run_state_path)
            if (
                active_forge is None
                and forge_factory is not None
                and (
                    request.to in {"restart", "blocked-human-review"}
                    or _needs_forge_for_local_state(
                        fresh_state,
                        workspace,
                        request.issue_number,
                        apply=True,
                        to=request.to,
                    )
                )
            ):
                active_forge = forge_factory()
            fresh_obs = observe_recovery(
                request.issue_number,
                fresh_state,
                workspace,
                current,
                forge=active_forge,
            )
            fresh_plan = plan_recovery(fresh_obs, request)
            if (
                fresh_plan.action != initial_plan.action
                or fresh_obs.claim_id != initial_obs.claim_id
                or fresh_obs.external_id != initial_obs.external_id
            ):
                return RecoveryResult(
                    False,
                    request.issue_number,
                    "held",
                    "state changed during recovery (TOCTOU); re-run preview",
                    _plan_diagnostics(fresh_obs, fresh_plan),
                )
            return _execute_plan(
                request,
                workspace,
                current,
                fresh_obs,
                fresh_plan,
                fresh_state,
                active_forge,
            )
    except (OSError, ValueError, RuntimeError) as error:
        return RecoveryResult(False, request.issue_number, "held", str(error))
