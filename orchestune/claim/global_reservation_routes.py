"""L2 route-unified global reservation and shared launch-history admission (C7-M2)."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path

from orchestune.claim.global_reservation import (
    mutate_global_ledger_cas,
    read_global_ledger,
)
from orchestune.claim.global_reservation_contracts import (
    AcquisitionOutcome,
    GlobalReservationLedger,
    GlobalReservationOpStatus,
    GlobalReservationRecord,
    LaunchHistoryEntry,
    LaunchStatus,
    ReservationIdentity,
    ReservationRequest,
    ReservationState,
    ReservationTransitionDecision,
)
from orchestune.claim.global_reservation_rules import (
    count_window_launches,
    evaluate_and_reserve,
    parse_utc_iso8601,
    reconcile_before_launch,
)
from orchestune.footprint_paths import parse_footprint_value
from orchestune.read_dependencies.cross_epic_contracts import CrossEpicTarget


class ClaimRoute(StrEnum):
    """All claim and launch entrypoints covered by C7-M2 shared reservation."""

    DISPATCH_PUSH = "dispatch_push"
    PULL_CLAIM_NEXT_PARENT = "pull_claim_next_parent"
    PULL_CLAIM_NEXT_ANY_PARENT = "pull_claim_next_any_parent"
    DIRECT_ISSUE = "direct_issue"
    MANUAL_CLAIM = "manual_claim"
    RESUME = "resume"
    RECLAIM = "reclaim"
    ADOPT_PR = "adopt_pr"
    FIX_ATTEMPT = "fix_attempt"
    VERIFICATION_WORKER = "verification_worker"
    RECOVERY_RESTART = "recovery_restart"

    @property
    def inherits_existing_reservation(self) -> bool:
        """Routes that may inherit an existing owned reservation without double counting."""
        return self in (ClaimRoute.RESUME, ClaimRoute.ADOPT_PR)


@dataclass(frozen=True, slots=True)
class ClaimRouteSpec:
    """Audit metadata describing how a claim route applies the shared C7 contract."""

    route: ClaimRoute
    inherits_existing: bool
    checks_launch_window: bool
    rationale: str


CLAIM_ROUTE_SPECS: tuple[ClaimRouteSpec, ...] = (
    ClaimRouteSpec(
        route=ClaimRoute.DISPATCH_PUSH,
        inherits_existing=False,
        checks_launch_window=True,
        rationale="Dispatcher Push reserves slot, footprint, ownership, and launch window atomically.",
    ),
    ClaimRouteSpec(
        route=ClaimRoute.PULL_CLAIM_NEXT_PARENT,
        inherits_existing=False,
        checks_launch_window=True,
        rationale="Parent-scoped Pull claim next shares global slot and launch limits with Push.",
    ),
    ClaimRouteSpec(
        route=ClaimRoute.PULL_CLAIM_NEXT_ANY_PARENT,
        inherits_existing=False,
        checks_launch_window=True,
        rationale="Cross-parent Pull claim next checks participation, active-parent cap, and launch limit.",
    ),
    ClaimRouteSpec(
        route=ClaimRoute.DIRECT_ISSUE,
        inherits_existing=False,
        checks_launch_window=True,
        rationale="Direct Issue claims cannot bypass global capacity or launch-window limits.",
    ),
    ClaimRouteSpec(
        route=ClaimRoute.MANUAL_CLAIM,
        inherits_existing=False,
        checks_launch_window=True,
        rationale="Manual claims go through the same CAS reservation and shared launch ledger.",
    ),
    ClaimRouteSpec(
        route=ClaimRoute.RESUME,
        inherits_existing=True,
        checks_launch_window=True,
        rationale="Resume verifies owner/generation and avoids double-counting the inherited reservation.",
    ),
    ClaimRouteSpec(
        route=ClaimRoute.RECLAIM,
        inherits_existing=False,
        checks_launch_window=True,
        rationale="Re-claim creates a fresh reservation and counts against the shared launch window.",
    ),
    ClaimRouteSpec(
        route=ClaimRoute.ADOPT_PR,
        inherits_existing=True,
        checks_launch_window=True,
        rationale="Adopt PR verifies owner/generation and avoids double-counting the inherited execution.",
    ),
    ClaimRouteSpec(
        route=ClaimRoute.FIX_ATTEMPT,
        inherits_existing=False,
        checks_launch_window=True,
        rationale="Conflict-fix retries acquire a shared reservation and launch budget before starting.",
    ),
    ClaimRouteSpec(
        route=ClaimRoute.VERIFICATION_WORKER,
        inherits_existing=False,
        checks_launch_window=True,
        rationale="Managed verification Workers share the same global Worker and launch caps.",
    ),
    ClaimRouteSpec(
        route=ClaimRoute.RECOVERY_RESTART,
        inherits_existing=False,
        checks_launch_window=True,
        rationale="Recovery restarts and launch retries must pass global slot and launch-window checks.",
    ),
)


@dataclass(frozen=True, slots=True)
class RouteReservationRequest:
    """Unified admission input for any C7-M2 claim or launch route."""

    route: ClaimRoute
    request: ReservationRequest
    existing_identity: ReservationIdentity | None = None
    dry_run: bool = False
    spawns_new_process: bool = True


@dataclass(frozen=True, slots=True)
class RouteReservationDecision:
    """Outcome of evaluating or executing a route-unified global reservation."""

    ok: bool
    route: ClaimRoute
    status: GlobalReservationOpStatus
    dry_run: bool
    reused_existing: bool
    mutated: bool
    ledger: GlobalReservationLedger | None
    reservation: GlobalReservationRecord | None
    reason: str = ""


def _deny_route(
    route_req: RouteReservationRequest,
    status: GlobalReservationOpStatus,
    reason: str,
    ledger: GlobalReservationLedger | None = None,
) -> RouteReservationDecision:
    return RouteReservationDecision(
        ok=False,
        route=route_req.route,
        status=status,
        dry_run=route_req.dry_run,
        reused_existing=False,
        mutated=False,
        ledger=ledger,
        reservation=None,
        reason=reason,
    )


def _validate_inherited_state(
    ledger: GlobalReservationLedger,
    route_req: RouteReservationRequest,
    identity: ReservationIdentity,
    rec: GlobalReservationRecord | None,
) -> RouteReservationDecision | None:
    if rec is None:
        return _deny_route(
            route_req,
            GlobalReservationOpStatus.ALREADY_ABSENT,
            f"reservation {identity.reservation_id!r} not found",
            ledger,
        )
    if (
        rec.owner_id != identity.owner_id
        or rec.claim_id != identity.claim_id
        or rec.attempt_id != identity.attempt_id
    ):
        return _deny_route(
            route_req,
            GlobalReservationOpStatus.OWNER_MISMATCH,
            "inherited reservation owner/claim/attempt mismatch",
            ledger,
        )
    if rec.reservation_generation != identity.expected_reservation_generation:
        return _deny_route(
            route_req,
            GlobalReservationOpStatus.GENERATION_MISMATCH,
            "inherited reservation generation mismatch",
            ledger,
        )
    if rec.state is ReservationState.RELEASED:
        return _deny_route(
            route_req,
            GlobalReservationOpStatus.DENIED,
            f"reservation {identity.reservation_id!r} is already RELEASED",
            ledger,
        )
    if (
        rec.state is ReservationState.RECONCILING
        or rec.acquisition_outcome is not AcquisitionOutcome.CONFIRMED
    ):
        return _deny_route(
            route_req,
            GlobalReservationOpStatus.RECONCILING_REQUIRED,
            f"reservation {identity.reservation_id!r} requires reconciliation before reuse",
            ledger,
        )
    return None


def _recheck_inherited_prelaunch(
    ledger: GlobalReservationLedger,
    route_req: RouteReservationRequest,
    identity: ReservationIdentity,
) -> RouteReservationDecision | None:
    if (
        route_req.request.expected_protocol_generation
        != ledger.reservation_protocol_generation
    ):
        return _deny_route(
            route_req,
            GlobalReservationOpStatus.GENERATION_MISMATCH,
            "reservation_protocol_generation mismatch",
            ledger,
        )
    reconciled = reconcile_before_launch(
        ledger,
        reservation_id=identity.reservation_id,
        owner_id=identity.owner_id,
        claim_id=identity.claim_id,
        attempt_id=identity.attempt_id,
        expected_reservation_generation=identity.expected_reservation_generation,
        parent_owner=route_req.request.parent_owner,
        checked_at=route_req.request.requested_at,
    )
    if reconciled.ok:
        return None
    held = (
        not route_req.dry_run
        and reconciled.ledger is not None
        and reconciled.ledger != ledger
    )
    return RouteReservationDecision(
        ok=False,
        route=route_req.route,
        status=reconciled.status,
        dry_run=route_req.dry_run,
        reused_existing=False,
        mutated=held,
        ledger=(ledger if route_req.dry_run else reconciled.ledger),
        reservation=reconciled.reservation,
        reason=reconciled.reason,
    )


def _reused_decision(
    route_req: RouteReservationRequest,
    ledger: GlobalReservationLedger,
    rec: GlobalReservationRecord,
    *,
    mutated: bool,
) -> RouteReservationDecision:
    return RouteReservationDecision(
        ok=True,
        route=route_req.route,
        status=GlobalReservationOpStatus.UPDATED,
        dry_run=route_req.dry_run,
        reused_existing=True,
        mutated=mutated,
        ledger=ledger,
        reservation=rec,
    )


def _has_outstanding_launch(
    ledger: GlobalReservationLedger,
    rec: GlobalReservationRecord,
) -> bool:
    if rec.state in (ReservationState.RESERVED, ReservationState.STARTING):
        return True
    return any(
        e.reservation_id == rec.reservation_id
        and e.status in (LaunchStatus.PENDING, LaunchStatus.UNKNOWN)
        for e in ledger.launch_history
    )


def _apply_inherited_launch(
    ledger: GlobalReservationLedger,
    route_req: RouteReservationRequest,
    rec: GlobalReservationRecord,
) -> RouteReservationDecision:
    new_rec = replace(
        rec,
        state=ReservationState.STARTING,
        reservation_generation=rec.reservation_generation + 1,
        updated_at=route_req.request.requested_at,
    )
    reservations = tuple(
        new_rec if r.reservation_id == rec.reservation_id else r
        for r in ledger.reservations
    )
    entry = LaunchHistoryEntry(
        reservation_id=new_rec.reservation_id,
        issue_number=new_rec.issue_number,
        reservation_generation=new_rec.reservation_generation,
        recorded_at=route_req.request.requested_at,
        status=LaunchStatus.PENDING,
    )
    updated_ledger = replace(
        ledger,
        ledger_generation=ledger.ledger_generation + 1,
        reservations=reservations,
        launch_history=ledger.launch_history + (entry,),
        updated_at=route_req.request.requested_at,
    )
    return _reused_decision(route_req, updated_ledger, new_rec, mutated=True)


def _charge_inherited_process_launch(
    ledger: GlobalReservationLedger,
    route_req: RouteReservationRequest,
    identity: ReservationIdentity,
    rec: GlobalReservationRecord,
) -> RouteReservationDecision:
    guard_err = _recheck_inherited_prelaunch(ledger, route_req, identity)
    if guard_err is not None:
        return guard_err
    if _has_outstanding_launch(ledger, rec):
        return _deny_route(
            route_req,
            GlobalReservationOpStatus.RECONCILING_REQUIRED,
            f"reservation {rec.reservation_id!r} already has an outstanding launch",
            ledger,
        )
    if ledger.max_launches_per_window is not None:
        now_dt = parse_utc_iso8601(route_req.request.requested_at, "requested_at")
        if count_window_launches(ledger, now=now_dt) >= ledger.max_launches_per_window:
            return _deny_route(
                route_req,
                GlobalReservationOpStatus.LAUNCH_LIMIT_EXCEEDED,
                "shared launch window limit exceeded for new Worker process",
                ledger,
            )
    if route_req.dry_run:
        return _reused_decision(route_req, ledger, rec, mutated=False)
    return _apply_inherited_launch(ledger, route_req, rec)


def _validate_inherited_task_binding(
    ledger: GlobalReservationLedger,
    route_req: RouteReservationRequest,
    rec: GlobalReservationRecord,
) -> RouteReservationDecision | None:
    req = route_req.request
    mismatches: list[str] = []
    if req.issue_number != rec.issue_number:
        mismatches.append("issue_number")
    if req.parent_issue_number != rec.parent_issue_number:
        mismatches.append("parent_issue_number")
    if req.claim_id != rec.claim_id:
        mismatches.append("claim_id")
    if req.attempt_id != rec.attempt_id:
        mismatches.append("attempt_id")
    if req.owner_id != rec.owner_id:
        mismatches.append("owner_id")
    if parse_footprint_value(req.footprint) != rec.footprint:
        mismatches.append("footprint")
    if mismatches:
        return _deny_route(
            route_req,
            GlobalReservationOpStatus.DENIED,
            f"inherited reservation task binding mismatch: {', '.join(mismatches)}",
            ledger,
        )
    return None


def _check_inherited_reservation(
    ledger: GlobalReservationLedger,
    route_req: RouteReservationRequest,
    identity: ReservationIdentity,
) -> RouteReservationDecision:
    rec = next(
        (r for r in ledger.reservations if r.reservation_id == identity.reservation_id),
        None,
    )
    err = _validate_inherited_state(ledger, route_req, identity, rec)
    if err is not None:
        return err
    assert rec is not None
    binding_err = _validate_inherited_task_binding(ledger, route_req, rec)
    if binding_err is not None:
        return binding_err
    if route_req.spawns_new_process:
        return _charge_inherited_process_launch(ledger, route_req, identity, rec)
    return _reused_decision(route_req, ledger, rec, mutated=False)


def evaluate_route_reservation(
    ledger: GlobalReservationLedger,
    route_req: RouteReservationRequest,
) -> RouteReservationDecision:
    """Evaluate a route reservation request without side effects."""
    if (
        route_req.route.inherits_existing_reservation
        and route_req.existing_identity is not None
    ):
        return _check_inherited_reservation(
            ledger, route_req, route_req.existing_identity
        )
    decision: ReservationTransitionDecision = evaluate_and_reserve(
        ledger, route_req.request
    )
    if not decision.ok:
        return _deny_route(route_req, decision.status, decision.reason, ledger)
    if route_req.dry_run:
        return RouteReservationDecision(
            ok=True,
            route=route_req.route,
            status=decision.status,
            dry_run=True,
            reused_existing=False,
            mutated=False,
            ledger=ledger,
            reservation=decision.reservation,
        )
    return RouteReservationDecision(
        ok=True,
        route=route_req.route,
        status=decision.status,
        dry_run=False,
        reused_existing=False,
        mutated=True,
        ledger=decision.ledger,
        reservation=decision.reservation,
    )


def _run_route_cas(
    repository_root: str | Path,
    target: CrossEpicTarget,
    route_req: RouteReservationRequest,
    *,
    remote: str,
    max_retries: int,
) -> RouteReservationDecision:
    is_inherited = (
        route_req.route.inherits_existing_reservation
        and route_req.existing_identity is not None
    )
    outcome: dict[str, RouteReservationDecision] = {}

    def _mutate(ledger: GlobalReservationLedger) -> ReservationTransitionDecision:
        d = evaluate_route_reservation(ledger, route_req)
        outcome["decision"] = d
        return ReservationTransitionDecision(
            ok=d.ok,
            status=d.status,
            ledger=d.ledger,
            reservation=d.reservation,
            reason=d.reason,
        )

    cas_res = mutate_global_ledger_cas(
        repository_root,
        target,
        _mutate,
        remote=remote,
        max_retries=max_retries,
        message=f"route {route_req.route.value} {route_req.request.reservation_id}",
    )
    last = outcome.get("decision")
    ok = last is not None and last.ok and cas_res.status is last.status
    return RouteReservationDecision(
        ok=ok,
        route=route_req.route,
        status=cas_res.status,
        dry_run=False,
        reused_existing=(is_inherited and ok),
        mutated=bool(last.mutated and ok) if last is not None else False,
        ledger=cas_res.ledger,
        reservation=cas_res.reservation,
        reason=cas_res.detail,
    )


def execute_route_reservation(
    repository_root: str | Path,
    target: CrossEpicTarget,
    route_req: RouteReservationRequest,
    *,
    remote: str = "origin",
    max_retries: int = 0,
) -> RouteReservationDecision:
    """Execute a C7-M2 reservation route against the target's CAS ledger ref."""
    inherits_no_spawn = (
        route_req.route.inherits_existing_reservation
        and route_req.existing_identity is not None
        and not route_req.spawns_new_process
    )
    if route_req.dry_run or inherits_no_spawn:
        read_res = read_global_ledger(repository_root, target, remote=remote)
        if read_res.ledger is None:
            return _deny_route(route_req, read_res.status, read_res.detail, None)
        return evaluate_route_reservation(read_res.ledger, route_req)
    return _run_route_cas(
        repository_root,
        target,
        route_req,
        remote=remote,
        max_retries=max_retries,
    )
