"""Pure L0 guards for C7-M3 GC, consistency repair, restart reconciliation, and serial revert."""

from __future__ import annotations

from dataclasses import dataclass

from orchestune.claim.global_reservation_contracts import (
    GlobalReservationLedger,
    GlobalReservationOpStatus,
    LaunchStatus,
    ReservationIdentity,
    ReservationState,
    ReservationTransitionDecision,
)

_HOLD_MODES = frozenset({"migrating", "unknown"})
_PENDING_RESERVATION_STATES = (
    ReservationState.RESERVED,
    ReservationState.STARTING,
    ReservationState.RECONCILING,
)
_UNCONFIRMED_LAUNCH_STATUSES = (LaunchStatus.PENDING, LaunchStatus.UNKNOWN)


@dataclass(frozen=True, slots=True)
class GcProtectionEvidence:
    """Observed protection facts required before reclaiming a reservation/worktree."""

    ttl_expired: bool
    parent_in_scope: bool
    is_alive: bool
    has_pr_activity: bool
    has_completion_evidence: bool
    has_external_execution: bool
    is_dirty_worktree: bool
    owner_matches: bool
    generation_matches: bool
    release_confirmed: bool


@dataclass(frozen=True, slots=True)
class GcGuardDecision:
    """Fail-closed decision determining whether GC may reclaim a candidate."""

    allowed: bool
    blocking_reasons: tuple[str, ...] = ()


def evaluate_gc_candidate(evidence: GcProtectionEvidence) -> GcGuardDecision:
    """Never reclaim on TTL expiration alone; protect active, dirty, and cross-parent Workers."""
    checks = (
        (not evidence.ttl_expired, "ttl_not_expired"),
        (not evidence.parent_in_scope, "parent_out_of_scope"),
        (evidence.is_alive, "worker_alive"),
        (evidence.has_pr_activity, "pr_activity_present"),
        (evidence.has_completion_evidence, "completion_evidence_present"),
        (evidence.has_external_execution, "external_execution_active"),
        (evidence.is_dirty_worktree, "dirty_worktree"),
        (not evidence.owner_matches, "owner_mismatch"),
        (not evidence.generation_matches, "generation_mismatch"),
        (not evidence.release_confirmed, "release_not_confirmed"),
    )
    reasons = tuple(reason for blocked, reason in checks if blocked)
    return GcGuardDecision(allowed=not reasons, blocking_reasons=reasons)


def _deny_guard(
    status: GlobalReservationOpStatus, reason: str
) -> ReservationTransitionDecision:
    return ReservationTransitionDecision(
        ok=False, status=status, ledger=None, reservation=None, reason=reason
    )


def verify_ownership_and_generation(
    ledger: GlobalReservationLedger,
    identity: ReservationIdentity,
) -> ReservationTransitionDecision:
    """Verify owner/claim/attempt/generation before active clear, delete, complete, or release."""
    rec = next(
        (r for r in ledger.reservations if r.reservation_id == identity.reservation_id),
        None,
    )
    if rec is None:
        return _deny_guard(
            GlobalReservationOpStatus.ALREADY_ABSENT,
            f"reservation {identity.reservation_id!r} not found",
        )
    if (
        rec.owner_id != identity.owner_id
        or rec.claim_id != identity.claim_id
        or rec.attempt_id != identity.attempt_id
    ):
        return _deny_guard(
            GlobalReservationOpStatus.OWNER_MISMATCH,
            "reservation owner/claim/attempt mismatch",
        )
    if rec.reservation_generation != identity.expected_reservation_generation:
        return _deny_guard(
            GlobalReservationOpStatus.GENERATION_MISMATCH,
            (
                f"reservation generation mismatch: expected="
                f"{identity.expected_reservation_generation}, actual={rec.reservation_generation}"
            ),
        )
    if rec.state is ReservationState.RELEASED:
        return _deny_guard(
            GlobalReservationOpStatus.DENIED,
            f"reservation {identity.reservation_id!r} is already RELEASED",
        )
    return ReservationTransitionDecision(
        ok=True,
        status=GlobalReservationOpStatus.UPDATED,
        ledger=ledger,
        reservation=rec,
    )


def evaluate_consistency_repair(
    ledger: GlobalReservationLedger,
    identity: ReservationIdentity,
    *,
    action: str,
) -> ReservationTransitionDecision:
    """Apply identical ownership and generation guards to consistency repair actions."""
    result = verify_ownership_and_generation(ledger, identity)
    if not result.ok:
        return ReservationTransitionDecision(
            ok=False,
            status=result.status,
            ledger=None,
            reservation=None,
            reason=f"consistency repair {action!r} rejected: {result.reason}",
        )
    return result


@dataclass(frozen=True, slots=True)
class RestartReconciliationReport:
    """Snapshot produced on restart before admitting any new reservation."""

    stop_new_allocation: bool
    blocking_reasons: tuple[str, ...]
    pending_reservation_ids: tuple[str, ...]
    unconfirmed_launch_ids: tuple[str, ...]
    held_legacy_leases: tuple[str, ...]


def reconcile_on_restart(
    ledger: GlobalReservationLedger | None,
    *,
    unmapped_legacy_leases: tuple[str, ...] = (),
) -> RestartReconciliationReport:
    """Fail-closed restart check preserving unconfirmed reservations and unmapped legacy leases."""
    if ledger is None:
        return RestartReconciliationReport(
            stop_new_allocation=True,
            blocking_reasons=("shared_state_unavailable",),
            pending_reservation_ids=(),
            unconfirmed_launch_ids=(),
            held_legacy_leases=unmapped_legacy_leases,
        )
    reasons: list[str] = []
    if ledger.mode in _HOLD_MODES:
        reasons.append(f"ledger mode is {ledger.mode!r}")
    if unmapped_legacy_leases:
        reasons.append(f"{len(unmapped_legacy_leases)} unmapped legacy lease(s)")
    pending_ids = tuple(
        r.reservation_id
        for r in ledger.reservations
        if r.state in _PENDING_RESERVATION_STATES
    )
    unconfirmed_launches = tuple(
        e.reservation_id
        for e in ledger.launch_history
        if e.status in _UNCONFIRMED_LAUNCH_STATUSES
    )
    return RestartReconciliationReport(
        stop_new_allocation=bool(reasons),
        blocking_reasons=tuple(reasons),
        pending_reservation_ids=pending_ids,
        unconfirmed_launch_ids=unconfirmed_launches,
        held_legacy_leases=unmapped_legacy_leases,
    )


@dataclass(frozen=True, slots=True)
class LedgerSerialRevertDecision:
    """Safety decision for reverting a global reservation ledger back to serial mode."""

    allowed: bool
    stop_new_allocation: bool
    preserve_pending_state: bool
    blocking_reasons: tuple[str, ...] = ()


def evaluate_serial_revert_from_ledger(
    ledger: GlobalReservationLedger,
    *,
    pending_reflections: int = 0,
    unknown_reflection_results: int = 0,
    unconfirmed_evidence: int = 0,
    unresolved_conflicts: int = 0,
    ownership_preserved: bool = False,
) -> LedgerSerialRevertDecision:
    """Guard reverting from parallel to serial without losing pending reservations or launches."""
    reasons: list[str] = []
    active_count = len(ledger.active_reservations)
    if active_count > 0:
        reasons.append(f"{active_count} active reservation(s)")
    unconfirmed_launches = sum(
        1 for e in ledger.launch_history if e.status in _UNCONFIRMED_LAUNCH_STATUSES
    )
    if unconfirmed_launches > 0:
        reasons.append(f"{unconfirmed_launches} unconfirmed launch(es)")
    if pending_reflections > 0:
        reasons.append(f"{pending_reflections} pending reflection(s)")
    if unknown_reflection_results > 0:
        reasons.append(f"{unknown_reflection_results} unknown reflection result(s)")
    if unconfirmed_evidence > 0:
        reasons.append(f"{unconfirmed_evidence} unconfirmed evidence record(s)")
    if unresolved_conflicts > 0:
        reasons.append(f"{unresolved_conflicts} unresolved conflict(s)")
    if not ownership_preserved:
        reasons.append("ownership preservation is not confirmed")
    return LedgerSerialRevertDecision(
        allowed=not reasons,
        stop_new_allocation=True,
        preserve_pending_state=True,
        blocking_reasons=tuple(reasons),
    )
