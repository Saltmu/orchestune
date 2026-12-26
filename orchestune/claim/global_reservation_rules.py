"""Pure L0 transition and guard rules for C7-M1 global Worker reservations."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from orchestune.claim.global_reservation_contracts import (
    SUPPORTED_RESERVATION_PROTOCOL_GENERATION,
    AcquisitionOutcome,
    GlobalReservationLedger,
    GlobalReservationOpStatus,
    GlobalReservationRecord,
    LaunchHistoryEntry,
    LaunchStatus,
    ReleaseConfirmation,
    ReservationRequest,
    ReservationState,
    ReservationTransitionDecision,
    parse_utc_iso8601,
    require_int,
)
from orchestune.footprint_paths import parse_footprint_value

_UNSET: Any = object()


def _deny(
    status: GlobalReservationOpStatus, reason: str
) -> ReservationTransitionDecision:
    return ReservationTransitionDecision(
        ok=False, status=status, ledger=None, reservation=None, reason=reason
    )


def _check_parent_participation(
    ledger: GlobalReservationLedger,
    parent_issue_number: int,
    parent_owner: str | None,
) -> str | None:
    parent = next(
        (
            p
            for p in ledger.eligible_parents
            if p.parent_issue_number == parent_issue_number
        ),
        None,
    )
    if parent is None:
        return f"parent #{parent_issue_number} is not in eligible_parents"
    if not parent.claimable:
        return f"parent #{parent_issue_number} is not currently claimable"
    if parent.required_owner is not None and parent.required_owner != parent_owner:
        return (
            f"parent #{parent_issue_number} requires owner {parent.required_owner!r}, "
            f"got {parent_owner!r}"
        )
    return None


def _check_generations(
    ledger: GlobalReservationLedger, request: ReservationRequest
) -> str | None:
    checks = (
        (
            "reservation_protocol_generation",
            request.expected_protocol_generation,
            ledger.reservation_protocol_generation,
        ),
        (
            "config_generation",
            request.expected_config_generation,
            ledger.config_generation,
        ),
        (
            "participation_generation",
            request.expected_participation_generation,
            ledger.participation_generation,
        ),
        (
            "queue_ownership_generation",
            request.expected_queue_ownership_generation,
            ledger.queue_ownership_generation,
        ),
    )
    for name, expected, actual in checks:
        if expected != actual:
            return f"{name} mismatch: expected={expected}, ledger={actual}"
    return None


_UNCONFIRMED_LAUNCH_STATUSES = (LaunchStatus.PENDING, LaunchStatus.UNKNOWN)


def count_window_launches(ledger: GlobalReservationLedger, *, now: datetime) -> int:
    """Count shared launch entries active inside the ledger's accounting window."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    cutoff = now.astimezone(UTC) - timedelta(seconds=ledger.window_seconds)
    total = 0
    for entry in ledger.launch_history:
        if not entry.status.counts_against_window:
            continue
        if entry.status in _UNCONFIRMED_LAUNCH_STATUSES or entry.launched_at is None:
            total += 1
            continue
        if parse_utc_iso8601(entry.launched_at, "launch_timestamp") >= cutoff:
            total += 1
    return total


def _footprint_conflicts(left: tuple[str, ...], right: tuple[str, ...]) -> bool:
    if not left or not right:
        return True
    return bool(set(left) & set(right))


def _check_active_conflicts(
    ledger: GlobalReservationLedger,
    issue_number: int,
    normalized_fp: tuple[str, ...],
) -> ReservationTransitionDecision | None:
    for existing in ledger.active_reservations:
        if existing.issue_number == issue_number:
            return _deny(
                GlobalReservationOpStatus.ISSUE_ALREADY_RESERVED,
                f"issue #{issue_number} is already reserved",
            )
        if _footprint_conflicts(normalized_fp, existing.footprint):
            return _deny(
                GlobalReservationOpStatus.FOOTPRINT_CONFLICT,
                f"footprint conflicts with active reservation {existing.reservation_id}",
            )
    return None


def _check_local_limits(
    ledger: GlobalReservationLedger, request: ReservationRequest
) -> ReservationTransitionDecision | None:
    if (
        request.local_max_concurrent is not None
        and request.local_max_concurrent > ledger.max_concurrent
    ):
        return _deny(
            GlobalReservationOpStatus.LOCAL_LIMIT_EXCEEDS_SHARED,
            "local max_concurrent exceeds shared ledger limit",
        )
    if (
        request.local_max_active_epics is not None
        and request.local_max_active_epics > ledger.max_active_epics
    ):
        return _deny(
            GlobalReservationOpStatus.LOCAL_LIMIT_EXCEEDS_SHARED,
            "local max_active_epics exceeds shared ledger limit",
        )
    return None


_HOLD_MODES = frozenset({"migrating", "unknown"})


def _check_capacity_limits(
    ledger: GlobalReservationLedger,
    parent_issue_number: int,
    now_dt: datetime,
) -> ReservationTransitionDecision | None:
    active_parents = {r.parent_issue_number for r in ledger.active_reservations}
    if (
        parent_issue_number not in active_parents
        and len(active_parents) >= ledger.max_active_epics
    ):
        return _deny(
            GlobalReservationOpStatus.NO_SLOT_AVAILABLE,
            f"active parent limit ({ledger.max_active_epics}) reached",
        )
    if ledger.available_slots <= 0:
        return _deny(
            GlobalReservationOpStatus.NO_SLOT_AVAILABLE,
            "no global Worker slots available",
        )
    if (
        ledger.max_launches_per_window is not None
        and count_window_launches(ledger, now=now_dt) >= ledger.max_launches_per_window
    ):
        return _deny(
            GlobalReservationOpStatus.LAUNCH_LIMIT_EXCEEDED,
            "shared launch window limit exceeded",
        )
    return None


def _check_reserve_preconditions(
    ledger: GlobalReservationLedger,
    request: ReservationRequest,
    normalized_fp: tuple[str, ...],
    now_dt: datetime,
) -> ReservationTransitionDecision | None:
    if ledger.mode in _HOLD_MODES:
        return _deny(
            GlobalReservationOpStatus.DENIED,
            f"ledger mode {ledger.mode!r} holds new acquisitions",
        )
    gen_err = _check_generations(ledger, request)
    if gen_err is not None:
        return _deny(GlobalReservationOpStatus.GENERATION_MISMATCH, gen_err)
    limit_err = _check_local_limits(ledger, request)
    if limit_err is not None:
        return limit_err
    parent_err = _check_parent_participation(
        ledger, request.parent_issue_number, request.parent_owner
    )
    if parent_err is not None:
        return _deny(GlobalReservationOpStatus.PARTICIPATION_DENIED, parent_err)
    if any(r.reservation_id == request.reservation_id for r in ledger.reservations):
        return _deny(
            GlobalReservationOpStatus.DENIED,
            f"reservation_id {request.reservation_id!r} already exists in ledger",
        )
    conflict = _check_active_conflicts(ledger, request.issue_number, normalized_fp)
    if conflict is not None:
        return conflict
    return _check_capacity_limits(ledger, request.parent_issue_number, now_dt)


def evaluate_and_reserve(
    ledger: GlobalReservationLedger, request: ReservationRequest
) -> ReservationTransitionDecision:
    """Atomically check participation, ownership, footprint, slot, and launch limits."""
    normalized_fp = parse_footprint_value(request.footprint)
    now_dt = parse_utc_iso8601(request.requested_at, "requested_at")
    err = _check_reserve_preconditions(ledger, request, normalized_fp, now_dt)
    if err is not None:
        return err
    record = GlobalReservationRecord(
        reservation_id=request.reservation_id,
        issue_number=request.issue_number,
        parent_issue_number=request.parent_issue_number,
        claim_id=request.claim_id,
        attempt_id=request.attempt_id,
        owner_id=request.owner_id,
        owner_kind=request.owner_kind,
        worker_id=request.worker_id,
        reservation_generation=1,
        participation_generation=ledger.participation_generation,
        queue_ownership_generation=ledger.queue_ownership_generation,
        config_generation=ledger.config_generation,
        footprint=normalized_fp,
        state=ReservationState.RESERVED,
        acquisition_outcome=AcquisitionOutcome.CONFIRMED,
        updated_at=request.requested_at,
    )
    launch = LaunchHistoryEntry(
        reservation_id=request.reservation_id,
        issue_number=request.issue_number,
        reservation_generation=1,
        recorded_at=request.requested_at,
        status=LaunchStatus.PENDING,
    )
    updated = replace(
        ledger,
        ledger_generation=ledger.ledger_generation + 1,
        reservations=ledger.reservations + (record,),
        launch_history=ledger.launch_history + (launch,),
        updated_at=request.requested_at,
    )
    return ReservationTransitionDecision(
        ok=True,
        status=GlobalReservationOpStatus.ACQUIRED,
        ledger=updated,
        reservation=record,
    )


def _locate_owned_reservation(
    ledger: GlobalReservationLedger,
    *,
    reservation_id: str,
    owner_id: str,
    claim_id: str,
    attempt_id: str,
    expected_reservation_generation: int,
) -> tuple[int, GlobalReservationRecord] | ReservationTransitionDecision:
    for idx, rec in enumerate(ledger.reservations):
        if rec.reservation_id != reservation_id:
            continue
        if (
            rec.owner_id != owner_id
            or rec.claim_id != claim_id
            or rec.attempt_id != attempt_id
        ):
            return _deny(
                GlobalReservationOpStatus.OWNER_MISMATCH,
                "reservation owner/claim/attempt mismatch",
            )
        if rec.reservation_generation != expected_reservation_generation:
            return _deny(
                GlobalReservationOpStatus.GENERATION_MISMATCH,
                f"reservation generation mismatch: expected={expected_reservation_generation}, "
                f"actual={rec.reservation_generation}",
            )
        if rec.state is ReservationState.RELEASED:
            return _deny(
                GlobalReservationOpStatus.DENIED,
                f"reservation {reservation_id!r} is already RELEASED",
            )
        return (idx, rec)
    return _deny(
        GlobalReservationOpStatus.ALREADY_ABSENT,
        f"reservation {reservation_id!r} not found",
    )


def _replace_reservation(
    ledger: GlobalReservationLedger,
    idx: int,
    new_rec: GlobalReservationRecord,
    *,
    updated_at: str,
    launch_history: tuple[LaunchHistoryEntry, ...] | None = None,
) -> GlobalReservationLedger:
    items = list(ledger.reservations)
    items[idx] = new_rec
    return replace(
        ledger,
        ledger_generation=ledger.ledger_generation + 1,
        reservations=tuple(items),
        launch_history=(
            ledger.launch_history if launch_history is None else launch_history
        ),
        updated_at=updated_at,
    )


def _update_launch_history_for_state(
    history: tuple[LaunchHistoryEntry, ...],
    reservation_id: str,
    new_state: ReservationState,
    updated_at: str,
) -> tuple[LaunchHistoryEntry, ...]:
    if new_state is ReservationState.RUNNING:
        return tuple(
            replace(entry, status=LaunchStatus.LAUNCHED, launched_at=updated_at)
            if entry.reservation_id == reservation_id
            and entry.status in _UNCONFIRMED_LAUNCH_STATUSES
            else entry
            for entry in history
        )
    if new_state is ReservationState.RECONCILING:
        return tuple(
            replace(entry, status=LaunchStatus.UNKNOWN)
            if entry.reservation_id == reservation_id
            and entry.status is LaunchStatus.PENDING
            else entry
            for entry in history
        )
    return history


def advance_reservation_state(
    ledger: GlobalReservationLedger,
    *,
    reservation_id: str,
    owner_id: str,
    claim_id: str,
    attempt_id: str,
    expected_reservation_generation: int,
    new_state: ReservationState,
    updated_at: str,
    reconcile_reason: str | None = None,
) -> ReservationTransitionDecision:
    """Advance an owned reservation to a non-RELEASED state, bumping its generation."""
    if new_state is ReservationState.RELEASED:
        raise ValueError("use release_reservation for RELEASED transitions")
    located = _locate_owned_reservation(
        ledger,
        reservation_id=reservation_id,
        owner_id=owner_id,
        claim_id=claim_id,
        attempt_id=attempt_id,
        expected_reservation_generation=expected_reservation_generation,
    )
    if isinstance(located, ReservationTransitionDecision):
        return located
    idx, rec = located
    new_rec = replace(
        rec,
        state=new_state,
        reservation_generation=rec.reservation_generation + 1,
        updated_at=updated_at,
        reconcile_reason=reconcile_reason,
    )
    new_history = _update_launch_history_for_state(
        ledger.launch_history, reservation_id, new_state, updated_at
    )
    new_ledger = _replace_reservation(
        ledger, idx, new_rec, updated_at=updated_at, launch_history=new_history
    )
    return ReservationTransitionDecision(
        ok=True,
        status=GlobalReservationOpStatus.UPDATED,
        ledger=new_ledger,
        reservation=new_rec,
    )


def _collect_drift_reasons(
    ledger: GlobalReservationLedger,
    rec: GlobalReservationRecord,
    parent_owner: str | None,
    *,
    expected_protocol_generation: int = SUPPORTED_RESERVATION_PROTOCOL_GENERATION,
) -> list[str]:
    reasons: list[str] = []
    if ledger.mode in _HOLD_MODES:
        reasons.append(f"ledger mode is {ledger.mode!r}")
    if ledger.reservation_protocol_generation != expected_protocol_generation:
        reasons.append(
            f"reservation_protocol_generation mismatch: expected={expected_protocol_generation}, "
            f"ledger={ledger.reservation_protocol_generation}"
        )
    if rec.participation_generation != ledger.participation_generation:
        reasons.append("participation_generation drifted")
    if rec.queue_ownership_generation != ledger.queue_ownership_generation:
        reasons.append("queue_ownership_generation drifted")
    if rec.config_generation != ledger.config_generation:
        reasons.append("config_generation drifted")
    parent_err = _check_parent_participation(
        ledger, rec.parent_issue_number, parent_owner
    )
    if parent_err is not None:
        reasons.append(parent_err)
    return reasons


def _check_prelaunch_eligible(
    rec: GlobalReservationRecord,
) -> ReservationTransitionDecision | None:
    if rec.state is ReservationState.RECONCILING:
        return _deny(
            GlobalReservationOpStatus.RECONCILING_REQUIRED,
            f"reservation {rec.reservation_id!r} is held in RECONCILING",
        )
    if rec.acquisition_outcome is not AcquisitionOutcome.CONFIRMED:
        return _deny(
            GlobalReservationOpStatus.RECONCILING_REQUIRED,
            f"reservation {rec.reservation_id!r} has unconfirmed acquisition outcome",
        )
    return None


def _hold_for_reconciliation(
    ledger: GlobalReservationLedger,
    idx: int,
    rec: GlobalReservationRecord,
    reason: str,
    checked_at: str,
) -> ReservationTransitionDecision:
    reconciling = replace(
        rec,
        state=ReservationState.RECONCILING,
        reservation_generation=rec.reservation_generation + 1,
        updated_at=checked_at,
        reconcile_reason=reason,
    )
    new_history = _update_launch_history_for_state(
        ledger.launch_history,
        rec.reservation_id,
        ReservationState.RECONCILING,
        checked_at,
    )
    held_ledger = _replace_reservation(
        ledger, idx, reconciling, updated_at=checked_at, launch_history=new_history
    )
    return ReservationTransitionDecision(
        ok=False,
        status=GlobalReservationOpStatus.RECONCILING_REQUIRED,
        ledger=held_ledger,
        reservation=reconciling,
        reason=reason,
    )


def reconcile_before_launch(
    ledger: GlobalReservationLedger,
    *,
    reservation_id: str,
    owner_id: str,
    claim_id: str,
    attempt_id: str,
    expected_reservation_generation: int,
    parent_owner: str | None,
    checked_at: str,
    expected_protocol_generation: int = SUPPORTED_RESERVATION_PROTOCOL_GENERATION,
) -> ReservationTransitionDecision:
    """Re-verify participation/ownership/config generations right before Worker launch."""
    located = _locate_owned_reservation(
        ledger,
        reservation_id=reservation_id,
        owner_id=owner_id,
        claim_id=claim_id,
        attempt_id=attempt_id,
        expected_reservation_generation=expected_reservation_generation,
    )
    if isinstance(located, ReservationTransitionDecision):
        return located
    idx, rec = located
    ineligible = _check_prelaunch_eligible(rec)
    if ineligible is not None:
        return ineligible
    drift_reasons = _collect_drift_reasons(
        ledger,
        rec,
        parent_owner,
        expected_protocol_generation=expected_protocol_generation,
    )
    if drift_reasons:
        return _hold_for_reconciliation(
            ledger, idx, rec, "; ".join(drift_reasons), checked_at
        )
    return ReservationTransitionDecision(
        ok=True,
        status=GlobalReservationOpStatus.UPDATED,
        ledger=ledger,
        reservation=rec,
    )


def _mark_launch_cancelled(
    history: tuple[LaunchHistoryEntry, ...],
    reservation_id: str,
    confirmed_by: str,
) -> tuple[LaunchHistoryEntry, ...]:
    return tuple(
        replace(
            entry,
            status=LaunchStatus.CANCELLED_BEFORE_LAUNCH,
            cancellation_confirmed_by=confirmed_by,
        )
        if entry.reservation_id == reservation_id
        and entry.status in _UNCONFIRMED_LAUNCH_STATUSES
        else entry
        for entry in history
    )


def _apply_release(
    ledger: GlobalReservationLedger,
    idx: int,
    rec: GlobalReservationRecord,
    confirmation: ReleaseConfirmation,
    cancel_unlaunched: bool,
) -> ReservationTransitionDecision:
    new_rec = replace(
        rec,
        state=ReservationState.RELEASED,
        reservation_generation=rec.reservation_generation + 1,
        updated_at=confirmation.confirmed_at,
        release_confirmation=confirmation,
    )
    history = (
        _mark_launch_cancelled(
            ledger.launch_history, rec.reservation_id, confirmation.confirmed_by
        )
        if cancel_unlaunched
        else ledger.launch_history
    )
    new_ledger = _replace_reservation(
        ledger,
        idx,
        new_rec,
        updated_at=confirmation.confirmed_at,
        launch_history=history,
    )
    return ReservationTransitionDecision(
        ok=True,
        status=GlobalReservationOpStatus.RELEASED,
        ledger=new_ledger,
        reservation=new_rec,
    )


def release_reservation(
    ledger: GlobalReservationLedger,
    *,
    reservation_id: str,
    owner_id: str,
    claim_id: str,
    attempt_id: str,
    expected_reservation_generation: int,
    confirmation: ReleaseConfirmation,
    cancel_unlaunched: bool = False,
) -> ReservationTransitionDecision:
    """Release an owned reservation after confirming the same generation."""
    if confirmation.reservation_generation != expected_reservation_generation:
        return _deny(
            GlobalReservationOpStatus.GENERATION_MISMATCH,
            "release confirmation generation does not match expected generation",
        )
    located = _locate_owned_reservation(
        ledger,
        reservation_id=reservation_id,
        owner_id=owner_id,
        claim_id=claim_id,
        attempt_id=attempt_id,
        expected_reservation_generation=expected_reservation_generation,
    )
    if isinstance(located, ReservationTransitionDecision):
        return located
    idx, rec = located
    return _apply_release(ledger, idx, rec, confirmation, cancel_unlaunched)


def apply_config_update(
    ledger: GlobalReservationLedger,
    *,
    updated_at: str,
    max_concurrent: int | None = None,
    max_active_epics: int | None = None,
    max_launches_per_window: Any = _UNSET,
    window_seconds: int | None = None,
    participation_generation: int | None = None,
    queue_ownership_generation: int | None = None,
    mode: str | None = None,
) -> GlobalReservationLedger:
    """Update shared ledger config; lowering max_concurrent defers active cap change."""
    updates: dict[str, Any] = {
        "config_generation": ledger.config_generation + 1,
        "ledger_generation": ledger.ledger_generation + 1,
        "updated_at": updated_at,
    }
    if max_concurrent is not None:
        require_int(max_concurrent, "max_concurrent", minimum=0)
        if max_concurrent < len(ledger.active_reservations):
            updates["pending_max_concurrent"] = max_concurrent
        else:
            updates["max_concurrent"] = max_concurrent
            updates["pending_max_concurrent"] = None
    if max_active_epics is not None:
        updates["max_active_epics"] = max_active_epics
    if max_launches_per_window is not _UNSET:
        updates["max_launches_per_window"] = max_launches_per_window
    if window_seconds is not None:
        updates["window_seconds"] = window_seconds
    if participation_generation is not None:
        updates["participation_generation"] = participation_generation
    if queue_ownership_generation is not None:
        updates["queue_ownership_generation"] = queue_ownership_generation
    if mode is not None:
        updates["mode"] = mode
    return replace(ledger, **updates)


def promote_pending_limit(
    ledger: GlobalReservationLedger, *, updated_at: str
) -> GlobalReservationLedger:
    """Apply a deferred lowered max_concurrent once active reservations fit within it."""
    if ledger.pending_max_concurrent is None:
        return ledger
    if len(ledger.active_reservations) > ledger.pending_max_concurrent:
        return ledger
    return replace(
        ledger,
        max_concurrent=ledger.pending_max_concurrent,
        pending_max_concurrent=None,
        ledger_generation=ledger.ledger_generation + 1,
        updated_at=updated_at,
    )


def reservations_match_identity(
    reservation: GlobalReservationRecord,
    *,
    issue_number: int,
    claim_id: str,
    owner_id: str,
    attempt_id: str,
    reservation_generation: int,
) -> bool:
    """Deduplication succeeds only on exact identity match with known outcome."""
    if reservation.acquisition_outcome is not AcquisitionOutcome.CONFIRMED:
        return False
    if reservation.state in (ReservationState.RECONCILING, ReservationState.RELEASED):
        return False
    return (
        reservation.issue_number == issue_number
        and reservation.claim_id == claim_id
        and reservation.owner_id == owner_id
        and reservation.attempt_id == attempt_id
        and reservation.reservation_generation == reservation_generation
    )
