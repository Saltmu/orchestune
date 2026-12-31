"""L2 opt-in wiring helpers connecting existing claim/dispatch/GC callers to C7."""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchestune.claim.contracts import (
    ClaimFailure,
    ClaimFailureReason,
    ClaimOutcome,
)
from orchestune.claim.global_reservation import (
    read_global_ledger,
    release_global_reservation,
    transition_global_reservation,
)
from orchestune.claim.global_reservation_contracts import (
    SUPPORTED_RESERVATION_PROTOCOL_GENERATION,
    GlobalReservationLedger,
    GlobalReservationOpStatus,
    ReleaseConfirmation,
    ReservationIdentity,
    ReservationRequest,
    ReservationState,
    ReservationTransitionDecision,
)
from orchestune.claim.global_reservation_gc import (
    verify_ownership_and_generation,
)
from orchestune.claim.global_reservation_prelaunch import (
    _HELD_CLAIM_IDS as _HELD_CLAIM_IDS,
)
from orchestune.claim.global_reservation_prelaunch import (
    _HELD_ISSUE_CLAIMS as _HELD_ISSUE_CLAIMS,
)
from orchestune.claim.global_reservation_prelaunch import (
    GLOBAL_RESERVATION_TARGET_ENV as GLOBAL_RESERVATION_TARGET_ENV,
)
from orchestune.claim.global_reservation_prelaunch import (
    global_reservation_already_held as global_reservation_already_held,
)
from orchestune.claim.global_reservation_prelaunch import (
    global_reservations_held_for_issues as global_reservations_held_for_issues,
)
from orchestune.claim.global_reservation_prelaunch import (
    guard_gc_candidate as guard_gc_candidate,
)
from orchestune.claim.global_reservation_prelaunch import (
    guard_gc_ownership_if_enabled as guard_gc_ownership_if_enabled,
)
from orchestune.claim.global_reservation_prelaunch import (
    held_claim_id_for_issue as held_claim_id_for_issue,
)
from orchestune.claim.global_reservation_prelaunch import (
    is_global_reservation_held as is_global_reservation_held,
)
from orchestune.claim.global_reservation_prelaunch import (
    is_release_obligation_settled as is_release_obligation_settled,
)
from orchestune.claim.global_reservation_prelaunch import (
    parse_target_env as parse_target_env,
)
from orchestune.claim.global_reservation_prelaunch import (
    reservation_identity_from_dict as reservation_identity_from_dict,
)
from orchestune.claim.global_reservation_prelaunch import (
    reservation_identity_from_record as reservation_identity_from_record,
)
from orchestune.claim.global_reservation_prelaunch import (
    reservation_identity_to_dict as reservation_identity_to_dict,
)
from orchestune.claim.global_reservation_prelaunch import (
    resolve_and_guard_gc_ownership_if_enabled as resolve_and_guard_gc_ownership_if_enabled,
)
from orchestune.claim.global_reservation_prelaunch import (
    resolve_global_reservation_target as resolve_global_reservation_target,
)
from orchestune.claim.global_reservation_routes import (
    ClaimRoute,
    RouteReservationDecision,
    RouteReservationRequest,
    execute_route_reservation,
)
from orchestune.claim.lease_contracts import LeaseOpStatus
from orchestune.claim.ownership import new_claim_id
from orchestune.claim.pending_lease_recoveries import (
    record_pending_global_release_obligation,
)
from orchestune.claim.remote_lease import (
    acquire_remote_lease,
    default_worker_id,
    release_remote_lease,
)
from orchestune.read_dependencies.cross_epic_contracts import CrossEpicTarget


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class RouteAdmissionInput:
    """Minimal caller-supplied parameters for route-unified global admission."""

    route: ClaimRoute
    issue_number: int
    parent_issue_number: int
    claim_id: str
    attempt_id: str
    owner_id: str
    owner_kind: str
    worker_id: str
    footprint: tuple[str, ...]
    reservation_id: str | None = None
    dry_run: bool = False
    spawns_new_process: bool = True
    existing_identity: ReservationIdentity | None = None
    parent_owner: str | None = None
    local_max_concurrent: int | None = None
    local_max_active_epics: int | None = None
    requested_at: str | None = None
    expected_protocol_generation: int | None = None
    expected_config_generation: int | None = None
    expected_participation_generation: int | None = None
    expected_queue_ownership_generation: int | None = None


def _deny_admission(
    admission: RouteAdmissionInput,
    status: GlobalReservationOpStatus,
    reason: str,
) -> RouteReservationDecision:
    return RouteReservationDecision(
        ok=False,
        route=admission.route,
        status=status,
        dry_run=admission.dry_run,
        reused_existing=False,
        mutated=False,
        ledger=None,
        reservation=None,
        reason=reason,
    )


def _build_reservation_request(
    admission: RouteAdmissionInput,
    ledger: GlobalReservationLedger,
) -> ReservationRequest:
    def _pick(explicit: int | None, current: int) -> int:
        return current if explicit is None else explicit

    return ReservationRequest(
        reservation_id=admission.reservation_id or f"res-{admission.claim_id}",
        issue_number=admission.issue_number,
        parent_issue_number=admission.parent_issue_number,
        claim_id=admission.claim_id,
        attempt_id=admission.attempt_id,
        owner_id=admission.owner_id,
        owner_kind=admission.owner_kind,
        worker_id=admission.worker_id,
        footprint=admission.footprint,
        expected_protocol_generation=_pick(
            admission.expected_protocol_generation,
            SUPPORTED_RESERVATION_PROTOCOL_GENERATION,
        ),
        expected_config_generation=_pick(
            admission.expected_config_generation, ledger.config_generation
        ),
        expected_participation_generation=_pick(
            admission.expected_participation_generation,
            ledger.participation_generation,
        ),
        expected_queue_ownership_generation=_pick(
            admission.expected_queue_ownership_generation,
            ledger.queue_ownership_generation,
        ),
        requested_at=admission.requested_at or _utc_now_iso(),
        parent_owner=admission.parent_owner,
        local_max_concurrent=admission.local_max_concurrent,
        local_max_active_epics=admission.local_max_active_epics,
    )


def admit_route_if_enabled(
    repository_root: str | Path,
    admission: RouteAdmissionInput,
    *,
    target: CrossEpicTarget | None = None,
    remote: str = "origin",
    max_retries: int = 3,
) -> RouteReservationDecision | None:
    """Execute C7 route admission when a global target is configured; fail closed."""
    try:
        resolved = resolve_global_reservation_target(target)
    except ValueError as exc:
        return _deny_admission(admission, GlobalReservationOpStatus.FAILED, str(exc))
    if resolved is None:
        return None
    read_res = read_global_ledger(repository_root, resolved, remote=remote)
    if read_res.ledger is None:
        return _deny_admission(admission, read_res.status, read_res.detail)
    route_req = RouteReservationRequest(
        route=admission.route,
        request=_build_reservation_request(admission, read_res.ledger),
        existing_identity=admission.existing_identity,
        dry_run=admission.dry_run,
        spawns_new_process=admission.spawns_new_process,
    )
    return execute_route_reservation(
        repository_root, resolved, route_req, remote=remote, max_retries=max_retries
    )


def _admit_route_compact(
    repository_root: str | Path,
    admission: RouteAdmissionInput,
) -> RouteReservationDecision | None:
    if is_global_reservation_held(admission.claim_id):
        return None
    return admit_route_if_enabled(repository_root, admission)


def admit_push_lease_if_enabled(
    repository_root: str | Path,
    task: Any,
    parent_issue_number: int,
    claim_id: str,
    worker_id: str,
    local_max_concurrent: int | None,
) -> RouteReservationDecision | None:
    """Compact C7 admission hook for Dispatcher Push."""
    return _admit_route_compact(
        repository_root,
        RouteAdmissionInput(
            route=ClaimRoute.DISPATCH_PUSH,
            issue_number=task.issue_number,
            parent_issue_number=parent_issue_number,
            claim_id=claim_id,
            attempt_id=claim_id,
            owner_id=worker_id,
            owner_kind="dispatch",
            worker_id=worker_id,
            footprint=tuple(task.footprint),
            local_max_concurrent=local_max_concurrent,
        ),
    )


def admit_pull_claim_if_enabled(
    repository_root: str | Path,
    task: Any,
    parent_issue_number: int,
    claim_id: str,
    worker_id: str,
) -> RouteReservationDecision | None:
    """Compact C7 admission hook for Pull claim next."""
    return _admit_route_compact(
        repository_root,
        RouteAdmissionInput(
            route=ClaimRoute.PULL_CLAIM_NEXT_PARENT,
            issue_number=task.issue_number,
            parent_issue_number=parent_issue_number,
            claim_id=claim_id,
            attempt_id=claim_id,
            owner_id=worker_id,
            owner_kind="interactive",
            worker_id=worker_id,
            footprint=tuple(task.footprint),
        ),
    )


def rollback_reservation_if_enabled(
    repository_root: str | Path,
    decision: RouteReservationDecision | None,
    *,
    reason: str,
) -> ReservationTransitionDecision | None:
    """Release an unlaunched reservation when downstream acquisition fails."""
    if decision is None or not decision.ok or decision.reservation is None:
        return None
    rec = decision.reservation
    identity = ReservationIdentity(
        reservation_id=rec.reservation_id,
        owner_id=rec.owner_id,
        claim_id=rec.claim_id,
        attempt_id=rec.attempt_id,
        expected_reservation_generation=rec.reservation_generation,
    )
    confirmation = ReleaseConfirmation(
        confirmed_by=rec.owner_id,
        confirmed_at=_utc_now_iso(),
        reason=reason,
        reservation_generation=rec.reservation_generation,
    )
    return release_reservation_if_enabled(
        repository_root,
        identity,
        confirmation,
        cancel_unlaunched=True,
    )


def rollback_remote_and_global(
    repository_root: str | Path,
    issue_number: int,
    claim_id: str,
    decision: RouteReservationDecision | None,
    *,
    reason: str,
    release_fn: Any = None,
    preserve_global: bool = False,
) -> None:
    """Release remote lease and cancel global reservation unless local ownership retained."""
    (release_fn or release_remote_lease)(
        repository_root, issue_number=issue_number, claim_id=claim_id
    )
    if not preserve_global:
        rollback_reservation_if_enabled(repository_root, decision, reason=reason)


def make_pull_rollback(
    repository_root: str | Path,
    issue_number: int,
    claim_id: str,
    decision: RouteReservationDecision | None,
    release_fn: Any,
) -> Any:
    """Return a compact rollback callable for Pull claim error paths."""

    def _rb(reason: str, preserve_global: bool = False) -> None:
        rollback_remote_and_global(
            repository_root,
            issue_number,
            claim_id,
            decision,
            reason=reason,
            release_fn=release_fn,
            preserve_global=preserve_global,
        )

    return _rb


def acquire_pull_lease_with_global_guard(
    repository_root: str | Path,
    selection: Any,
    lease_rec: Any,
    *,
    acquire_fn: Any = None,
) -> tuple[
    tuple[bool, ClaimOutcome, Any] | None,
    Any | None,
    RouteReservationDecision | None,
]:
    """Acquire Pull global reservation and remote lease with automatic rollback."""
    task = selection.selected
    denial, gres = admit_pull_claim_with_record(repository_root, selection, lease_rec)
    if denial is not None:
        return (False, denial, None), None, None
    lease_res = (acquire_fn or acquire_remote_lease)(repository_root, lease_rec)
    if lease_res.status is LeaseOpStatus.CONFLICT:
        rollback_reservation_if_enabled(
            repository_root, gres, reason="pull_remote_lease_conflict"
        )
        return (
            (True, ClaimOutcome(success=False, issue_number=task.issue_number), None),
            None,
            None,
        )
    if lease_res.status is not LeaseOpStatus.ACQUIRED:
        rollback_reservation_if_enabled(
            repository_root, gres, reason="pull_remote_lease_error"
        )
        failure = ClaimFailure(
            ClaimFailureReason.GIT_FETCH_FAILED,
            f"Failed to acquire remote lease: {lease_res.detail}",
        )
        return (
            (
                False,
                ClaimOutcome(
                    success=False,
                    issue_number=task.issue_number,
                    skips=selection.skips,
                    failure=failure,
                ),
                None,
            ),
            None,
            None,
        )
    return None, lease_res, gres


def admit_pull_claim_with_record(
    repository_root: str | Path,
    selection: Any,
    lease_rec: Any,
) -> tuple[Any | None, RouteReservationDecision | None]:
    """Return ``(failing_outcome_or_None, admission_decision_or_None)`` for Pull."""
    task = selection.selected
    gres = admit_pull_claim_if_enabled(
        repository_root,
        task,
        lease_rec.parent_issue_number or 0,
        lease_rec.claim_id,
        lease_rec.worker_id,
    )
    if gres is None:
        return None, None
    if gres.ok:
        return None, gres
    failure = ClaimFailure(
        ClaimFailureReason.GIT_FETCH_FAILED,
        f"Global reservation denied: {gres.reason}",
    )
    return (
        ClaimOutcome(
            success=False,
            issue_number=task.issue_number,
            skips=selection.skips,
            failure=failure,
        ),
        None,
    )


def _mark_running_before_release(
    repository_root: str | Path,
    resolved: CrossEpicTarget,
    rec: Any,
    now_iso: str,
) -> tuple[Any | None, ReservationTransitionDecision | None]:
    init_id = ReservationIdentity(
        reservation_id=rec.reservation_id,
        owner_id=rec.owner_id,
        claim_id=rec.claim_id,
        attempt_id=rec.attempt_id,
        expected_reservation_generation=rec.reservation_generation,
    )
    tr = transition_global_reservation(
        repository_root,
        resolved,
        init_id,
        new_state=ReservationState.RUNNING,
        updated_at=now_iso,
        max_retries=3,
    )
    if tr.status is not GlobalReservationOpStatus.UPDATED or tr.reservation is None:
        return None, ReservationTransitionDecision(
            False, tr.status, tr.ledger, tr.reservation, tr.detail
        )
    return tr.reservation, None


def _release_record(
    repository_root: str | Path,
    resolved: CrossEpicTarget,
    rec: Any,
    *,
    reason: str,
    cancel_unlaunched: bool = False,
) -> ReservationTransitionDecision | None:
    now_iso = _utc_now_iso()
    if (
        not cancel_unlaunched
        and reason == "task_completed"
        and rec.state in (ReservationState.RESERVED, ReservationState.STARTING)
    ):
        rec, err = _mark_running_before_release(repository_root, resolved, rec, now_iso)
        if err is not None:
            return err
    identity = ReservationIdentity(
        reservation_id=rec.reservation_id,
        owner_id=rec.owner_id,
        claim_id=rec.claim_id,
        attempt_id=rec.attempt_id,
        expected_reservation_generation=rec.reservation_generation,
    )
    confirmation = ReleaseConfirmation(
        confirmed_by=rec.owner_id,
        confirmed_at=now_iso,
        reason=reason,
        reservation_generation=rec.reservation_generation,
    )
    decision = release_reservation_if_enabled(
        repository_root,
        identity,
        confirmation,
        target=resolved,
        cancel_unlaunched=cancel_unlaunched,
    )
    if decision is not None and not decision.ok and decision.reservation is None:
        return ReservationTransitionDecision(
            decision.ok,
            decision.status,
            decision.ledger,
            rec,
            decision.reason,
        )
    return decision


def release_global_reservation_by_identity_if_enabled(
    repository_root: str | Path,
    identity: ReservationIdentity,
    *,
    reason: str = "task_completed",
    cancel_unlaunched: bool = False,
) -> ReservationTransitionDecision | None:
    """Release strictly the reservation matching ``identity`` (idempotent on mismatch/absence)."""
    try:
        resolved = resolve_global_reservation_target()
    except ValueError as exc:
        return ReservationTransitionDecision(
            False, GlobalReservationOpStatus.FAILED, None, None, str(exc)
        )
    if resolved is None:
        return None
    read_res = read_global_ledger(repository_root, resolved)
    if read_res.ledger is None:
        return ReservationTransitionDecision(
            False, read_res.status, None, None, read_res.detail
        )
    check = verify_ownership_and_generation(read_res.ledger, identity)
    if not check.ok or check.reservation is None:
        return check
    return _release_record(
        repository_root,
        resolved,
        check.reservation,
        reason=reason,
        cancel_unlaunched=cancel_unlaunched,
    )


def _lookup_active_reservation_identity(
    repository_root: str | Path,
    issue_number: int,
    claim_id: str,
) -> ReservationIdentity | None:
    try:
        resolved = resolve_global_reservation_target()
        if resolved is None:
            return None
        read_res = read_global_ledger(repository_root, resolved)
    except Exception:  # noqa: BLE001 best-effort pre-release identity snapshot
        return None
    if read_res.ledger is None:
        return None
    rec = next(
        (
            r
            for r in read_res.ledger.reservations
            if r.issue_number == issue_number
            and r.claim_id == claim_id
            and r.state is not ReservationState.RELEASED
        ),
        None,
    )
    return reservation_identity_from_record(rec)


def _persist_failed_complete_release(
    repository_root: str | Path,
    issue_number: int,
    claim_id: str,
    identity: ReservationIdentity | None,
    warn_logger: Any,
) -> None:
    try:
        record_pending_global_release_obligation(
            Path(repository_root),
            issue_number=issue_number,
            claim_id=claim_id,
            reservation_identity=(
                reservation_identity_to_dict(identity) if identity is not None else None
            ),
            reason="task_completed",
        )
    except Exception as persist_exc:  # noqa: BLE001 best-effort persistence warning
        warn_logger.warning(
            "Failed to persist pending global reservation release for #%s: %s",
            issue_number,
            persist_exc,
        )


def release_global_reservation_for_claim_if_enabled(
    repository_root: str | Path,
    issue_number: int,
    claim_id: str,
    *,
    reason: str = "task_completed",
    cancel_unlaunched: bool = False,
) -> ReservationTransitionDecision | None:
    """Release the active global reservation matching ``(issue_number, claim_id)``."""
    if not claim_id:
        return None
    try:
        resolved = resolve_global_reservation_target()
    except ValueError as exc:
        return ReservationTransitionDecision(
            False, GlobalReservationOpStatus.FAILED, None, None, str(exc)
        )
    if resolved is None:
        return None
    read_res = read_global_ledger(repository_root, resolved)
    if read_res.ledger is None:
        return ReservationTransitionDecision(
            False, read_res.status, None, None, read_res.detail
        )
    rec = next(
        (
            r
            for r in read_res.ledger.reservations
            if r.issue_number == issue_number
            and r.claim_id == claim_id
            and r.state is not ReservationState.RELEASED
        ),
        None,
    )
    if rec is None:
        return None
    return _release_record(
        repository_root,
        resolved,
        rec,
        reason=reason,
        cancel_unlaunched=cancel_unlaunched,
    )


def try_release_global_on_complete(
    repository_root: str | Path,
    issue_number: int,
    claim_id: str,
    warn_logger: Any,
) -> None:
    """Release a global reservation on task completion, persisting failures for retry."""
    identity = _lookup_active_reservation_identity(
        repository_root, issue_number, claim_id
    )
    try:
        res = release_global_reservation_for_claim_if_enabled(
            repository_root, issue_number, claim_id, reason="task_completed"
        )
    except Exception as exc:  # noqa: BLE001 persist release obligation for retry
        warn_logger.warning(
            "Global reservation release after complete failed for #%s: %s",
            issue_number,
            exc,
        )
        _persist_failed_complete_release(
            repository_root, issue_number, claim_id, identity, warn_logger
        )
        return
    if res is None or is_release_obligation_settled(res):
        return
    if res.reservation is not None:
        identity = reservation_identity_from_record(res.reservation) or identity
    warn_logger.warning(
        "Global reservation release after complete returned %s for #%s: %s",
        res.status.value,
        issue_number,
        res.reason,
    )
    _persist_failed_complete_release(
        repository_root, issue_number, claim_id, identity, warn_logger
    )


def build_direct_claim_denial_if_any(
    workspace: Any,
    issue: Any,
    request: Any,
    preflight: Any,
    apply: bool,
    *,
    route: ClaimRoute = ClaimRoute.DIRECT_ISSUE,
) -> Any | None:
    """Return a ClaimFailure if C7 denies direct-claim admission, else None."""
    if is_global_reservation_held(request.claim_id, issue.number):
        return None
    try:
        resolved = resolve_global_reservation_target()
    except ValueError as exc:
        return ClaimFailure(
            ClaimFailureReason.GIT_FETCH_FAILED,
            f"Global reservation denied: {exc}",
        )
    if resolved is None:
        return None
    gres = guard_direct_claim_if_enabled(
        workspace.repository_root,
        issue.number,
        request.claim_id,
        preflight.task,
        worker_id=default_worker_id(),
        owner_kind="interactive",
        dry_run=not apply,
        route=route,
    )
    if gres is None or gres.ok:
        return None
    return ClaimFailure(
        ClaimFailureReason.GIT_FETCH_FAILED,
        f"Global reservation denied: {gres.reason}",
    )


def ensure_claim_id_and_check_denial(
    workspace: Any,
    issue: Any,
    request: Any,
    preflight: Any,
    apply: bool,
    *,
    adopt_pr: bool = False,
) -> tuple[Any, Any | None]:
    """Ensure ``request.claim_id`` reuses any held Push ID or generates one, then check C7."""
    if not request.claim_id:
        held_id = held_claim_id_for_issue(issue.number)
        request = dataclasses.replace(request, claim_id=held_id or new_claim_id())
    route = ClaimRoute.ADOPT_PR if adopt_pr else ClaimRoute.DIRECT_ISSUE
    return request, build_direct_claim_denial_if_any(
        workspace, issue, request, preflight, apply, route=route
    )


def rollback_direct_claim_if_unowned(
    workspace: Any,
    request: Any,
    issue_number: int,
    *,
    reason: str = "direct_claim_prepare_failed",
) -> None:
    """Cancel a freshly acquired direct/adopt reservation if preclaim failed."""
    claim_id = getattr(request, "claim_id", None)
    if not claim_id or is_global_reservation_held(claim_id, issue_number):
        return
    try:
        resolved = resolve_global_reservation_target()
    except ValueError:
        return
    if resolved is None:
        return
    release_global_reservation_for_claim_if_enabled(
        workspace.repository_root,
        issue_number,
        claim_id,
        reason=reason,
        cancel_unlaunched=True,
    )


def _local_ownership_retained(
    workspace: Any,
    request: Any,
    issue_number: int,
    failure_or_outcome: Any,
) -> bool:
    if (
        isinstance(failure_or_outcome, ClaimOutcome)
        and failure_or_outcome.claim_id is not None
    ):
        return True
    claim_id = getattr(request, "claim_id", None)
    run_state = getattr(workspace, "run_state", None)
    active_map = getattr(run_state, "active_worktrees", None)
    if claim_id and isinstance(active_map, dict):
        active = active_map.get(str(issue_number))
        active_claim = getattr(getattr(active, "claim", None), "claim_id", None)
        if active_claim == claim_id:
            return True
    return False


def rollback_and_return_failure(
    workspace: Any,
    request: Any,
    issue_number: int,
    failure_or_outcome: Any,
    reason: str,
) -> ClaimOutcome:
    """Roll back an unowned direct/adopt reservation only if local ownership is absent."""
    if not _local_ownership_retained(
        workspace, request, issue_number, failure_or_outcome
    ):
        ws = getattr(workspace, "workspace", workspace)
        rollback_direct_claim_if_unowned(ws, request, issue_number, reason=reason)
    if isinstance(failure_or_outcome, ClaimOutcome):
        return failure_or_outcome
    return ClaimOutcome(
        success=False, issue_number=issue_number, failure=failure_or_outcome
    )


def release_reservation_if_enabled(
    repository_root: str | Path,
    identity: ReservationIdentity,
    confirmation: ReleaseConfirmation,
    *,
    target: CrossEpicTarget | None = None,
    remote: str = "origin",
    max_retries: int = 3,
    cancel_unlaunched: bool = False,
) -> ReservationTransitionDecision | None:
    """Release a global reservation when a global target is configured."""
    try:
        resolved = resolve_global_reservation_target(target)
    except ValueError as exc:
        return ReservationTransitionDecision(
            ok=False,
            status=GlobalReservationOpStatus.FAILED,
            ledger=None,
            reservation=None,
            reason=str(exc),
        )
    if resolved is None:
        return None
    cas_res = release_global_reservation(
        repository_root,
        resolved,
        identity,
        confirmation=confirmation,
        cancel_unlaunched=cancel_unlaunched,
        remote=remote,
        max_retries=max_retries,
    )
    return ReservationTransitionDecision(
        ok=cas_res.status is GlobalReservationOpStatus.RELEASED,
        status=cas_res.status,
        ledger=cas_res.ledger,
        reservation=cas_res.reservation,
        reason=cas_res.detail,
    )


def guard_direct_claim_if_enabled(
    repository_root: str | Path,
    issue_number: int,
    claim_id: str | None,
    task_meta: Any,
    *,
    worker_id: str,
    owner_kind: str,
    dry_run: bool,
    route: ClaimRoute = ClaimRoute.DIRECT_ISSUE,
) -> RouteReservationDecision | None:
    """Compact hook for direct claims and orphan PR adoptions in service.py."""
    parent_num = (
        getattr(task_meta, "parent_number", 0) or 0 if task_meta is not None else 0
    )
    footprint = tuple(task_meta.footprint) if task_meta is not None else ()
    claim_id_val = claim_id or new_claim_id()
    return _admit_route_compact(
        repository_root,
        RouteAdmissionInput(
            route=route,
            issue_number=issue_number,
            parent_issue_number=parent_num,
            claim_id=claim_id_val,
            attempt_id=claim_id_val,
            owner_id=worker_id,
            owner_kind=owner_kind,
            worker_id=worker_id,
            footprint=footprint,
            dry_run=dry_run,
        ),
    )
