"""Real-Git E2E tests for G38 participation-generation vs Pull/Push reservation races (#2679)."""

from __future__ import annotations

import io
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Event

import pytest

from orchestune.claim.global_reservation import (
    initialize_global_ledger,
    mutate_global_ledger_cas,
    read_global_ledger,
    reconcile_global_reservation_before_launch,
)
from orchestune.claim.global_reservation_contracts import (
    SUPPORTED_RESERVATION_PROTOCOL_GENERATION,
    GlobalReservationLedger,
    GlobalReservationOpStatus,
    GlobalReservationRecord,
    ParentParticipation,
    ReservationIdentity,
    ReservationRequest,
    ReservationState,
    ReservationTransitionDecision,
)
from orchestune.claim.global_reservation_gc import (
    GcProtectionEvidence,
    evaluate_consistency_repair,
    evaluate_gc_candidate,
    evaluate_serial_revert_from_ledger,
    reconcile_on_restart,
)
from orchestune.claim.global_reservation_routes import (
    ClaimRoute,
    RouteReservationDecision,
    RouteReservationRequest,
    execute_route_reservation,
)
from orchestune.claim.global_reservation_rules import apply_config_update
from orchestune.dispatch.loop import CycleExecutionOutcome
from orchestune.dispatch.queue import QueueRuntime, run_explicit_epic_queue
from orchestune.dispatch.queue_contracts import (
    MultiEpicSchedulerState,
    SharedBudgetSnapshot,
    select_next_epic_for_allocation,
)
from orchestune.models import IssueRecord
from tests.test_epic_queue import _base_config
from tests.test_global_reservation import (
    NOW,
    TARGET,
    _git,
    _init_bare_and_clones,
    _make_ledger,
)

pytestmark = pytest.mark.integration

_UPDATED_AT = "2026-12-25T02:05:00+00:00"
_PARENT_BODY = "<!-- orchestune:decomposition-plan-parent -->\n"


def _make_multi_parent_ledger(
    *,
    max_active_epics: int = 2,
    max_concurrent: int = 2,
    participation_generation: int = 1,
    max_launches_per_window: int = 10,
) -> GlobalReservationLedger:
    return _make_ledger(
        max_active_epics=max_active_epics,
        max_concurrent=max_concurrent,
        participation_generation=participation_generation,
        max_launches_per_window=max_launches_per_window,
        eligible_parents=(
            ParentParticipation(parent_issue_number=100, claimable=True),
            ParentParticipation(parent_issue_number=200, claimable=True),
            ParentParticipation(parent_issue_number=300, claimable=True),
        ),
    )


def _route_req(
    *,
    route: ClaimRoute,
    reservation_id: str,
    issue_number: int,
    parent_issue_number: int,
    owner_id: str,
    owner_kind: str,
    footprint: tuple[str, ...],
    expected_config_generation: int = 1,
    expected_participation_generation: int = 1,
) -> RouteReservationRequest:
    req = ReservationRequest(
        reservation_id=reservation_id,
        issue_number=issue_number,
        parent_issue_number=parent_issue_number,
        claim_id=f"claim-{reservation_id}",
        attempt_id=f"att-{reservation_id}",
        owner_id=owner_id,
        owner_kind=owner_kind,
        worker_id=f"worker-{owner_id}",
        footprint=footprint,
        expected_protocol_generation=SUPPORTED_RESERVATION_PROTOCOL_GENERATION,
        expected_config_generation=expected_config_generation,
        expected_participation_generation=expected_participation_generation,
        expected_queue_ownership_generation=1,
        parent_owner=owner_id,
        local_max_concurrent=2,
        local_max_active_epics=2,
        requested_at=NOW,
    )
    return RouteReservationRequest(route=route, request=req)


def _bump_participation_generation(
    repo: Path, *, new_generation: int, updated_at: str = _UPDATED_AT
) -> GlobalReservationLedger:
    def _mutator(ledger: GlobalReservationLedger) -> ReservationTransitionDecision:
        updated = apply_config_update(
            ledger,
            updated_at=updated_at,
            participation_generation=new_generation,
        )
        return ReservationTransitionDecision(
            ok=True,
            status=GlobalReservationOpStatus.UPDATED,
            ledger=updated,
            reservation=None,
        )

    res = mutate_global_ledger_cas(
        repo,
        TARGET,
        _mutator,
        max_retries=3,
        message=f"bump participation gen -> {new_generation}",
    )
    assert res.status is GlobalReservationOpStatus.UPDATED
    assert res.ledger is not None
    assert res.ledger.participation_generation == new_generation
    return res.ledger


def _fresh_clone(bare: Path, tmp_path: Path, name: str) -> Path:
    clone = tmp_path / name
    _git(tmp_path, "clone", str(bare), str(clone))
    _git(clone, "config", "user.name", name)
    _git(clone, "config", "user.email", f"{name}@example.test")
    return clone


def _identity(rec: GlobalReservationRecord) -> ReservationIdentity:
    return ReservationIdentity(
        reservation_id=rec.reservation_id,
        owner_id=rec.owner_id,
        claim_id=rec.claim_id,
        attempt_id=rec.attempt_id,
        expected_reservation_generation=rec.reservation_generation,
    )


def _epic(number: int) -> IssueRecord:
    return IssueRecord(
        number=number,
        title=f"[EPIC] Parent {number}",
        body=_PARENT_BODY,
        state="OPEN",
        labels=("priority:medium",),
        blocked_by=(),
        created_at="2026-12-27T00:00:00Z",
    )


def _assert_single_winner_and_cap(
    results: list[RouteReservationDecision],
    ledger: GlobalReservationLedger,
    *,
    expected_active: int,
    expected_max: int,
) -> None:
    statuses = [r.status for r in results]
    assert statuses.count(GlobalReservationOpStatus.ACQUIRED) == 1
    assert len(ledger.active_reservations) == expected_active
    assert len(ledger.active_reservations) <= expected_max
    issue_ids = [r.issue_number for r in ledger.active_reservations]
    assert len(issue_ids) == len(set(issue_ids))


def test_g38_confirmed_pull_reservation_preserved_across_gen_bump_restart_and_gc(
    tmp_path: Path,
) -> None:
    """Order A: Pull confirms before participation_generation bump; preserved on restart & GC."""
    bare, clones = _init_bare_and_clones(tmp_path, count=2)
    pull_clone, updater_clone = clones
    init = initialize_global_ledger(pull_clone, _make_multi_parent_ledger())
    assert init.status is GlobalReservationOpStatus.ACQUIRED

    reserved_ev = Event()
    bumped_ev = Event()

    def _pull_worker() -> RouteReservationDecision:
        decision = execute_route_reservation(
            pull_clone,
            TARGET,
            _route_req(
                route=ClaimRoute.PULL_CLAIM_NEXT_PARENT,
                reservation_id="pull-gen1",
                issue_number=101,
                parent_issue_number=100,
                owner_id="pull-worker",
                owner_kind="interactive",
                footprint=("orchestune/pull_a.py",),
                expected_participation_generation=1,
            ),
            max_retries=2,
        )
        reserved_ev.set()
        assert bumped_ev.wait(timeout=10)
        return decision

    def _gen_updater() -> GlobalReservationLedger:
        assert reserved_ev.wait(timeout=10)
        updated = _bump_participation_generation(updater_clone, new_generation=2)
        bumped_ev.set()
        return updated

    with ThreadPoolExecutor(max_workers=2) as pool:
        pull_fut = pool.submit(_pull_worker)
        upd_fut = pool.submit(_gen_updater)
        pull_res = pull_fut.result()
        upd_ledger = upd_fut.result()

    assert pull_res.ok
    assert pull_res.status is GlobalReservationOpStatus.ACQUIRED
    assert pull_res.reservation is not None
    assert upd_ledger.participation_generation == 2

    # Fresh clone simulates process restart.
    restart_clone = _fresh_clone(bare, tmp_path, "restart-clone")
    reloaded = read_global_ledger(restart_clone, TARGET)
    assert reloaded.ledger is not None
    assert len(reloaded.ledger.active_reservations) == 1
    assert reloaded.ledger.available_slots == 1

    rec = reloaded.ledger.active_reservations[0]
    assert rec.reservation_id == "pull-gen1"
    assert rec.participation_generation == 1

    report = reconcile_on_restart(reloaded.ledger)
    assert "pull-gen1" in report.pending_reservation_ids
    assert "pull-gen1" in report.unconfirmed_launch_ids

    revert = evaluate_serial_revert_from_ledger(
        reloaded.ledger, ownership_preserved=True
    )
    assert not revert.allowed
    assert revert.preserve_pending_state

    # Pre-launch check detects drift and holds the slot in RECONCILING.
    reconciled = reconcile_global_reservation_before_launch(
        restart_clone,
        TARGET,
        _identity(rec),
        parent_owner="pull-worker",
        checked_at="2026-12-25T02:10:00+00:00",
    )
    assert reconciled.status is GlobalReservationOpStatus.RECONCILING_REQUIRED
    assert reconciled.reservation is not None
    assert reconciled.reservation.state is ReservationState.RECONCILING
    assert reconciled.ledger is not None
    assert len(reconciled.ledger.active_reservations) == 1

    # GC and destructive consistency repair refuse to reclaim the held reservation.
    gc_decision = evaluate_gc_candidate(
        GcProtectionEvidence(
            ttl_expired=True,
            parent_in_scope=True,
            is_alive=False,
            has_pr_activity=False,
            has_completion_evidence=False,
            has_external_execution=False,
            is_dirty_worktree=False,
            owner_matches=True,
            generation_matches=False,
            release_confirmed=False,
        )
    )
    assert not gc_decision.allowed
    assert "generation_mismatch" in gc_decision.blocking_reasons
    assert "release_not_confirmed" in gc_decision.blocking_reasons

    repair = evaluate_consistency_repair(
        reconciled.ledger,
        _identity(rec),  # stale generation before RECONCILING bump
        action="gc_reclaim",
    )
    assert not repair.ok
    assert repair.status is GlobalReservationOpStatus.GENERATION_MISMATCH


def test_g38_stale_pull_request_after_participation_gen_bump_is_rejected(
    tmp_path: Path,
) -> None:
    """Order B: Pull reads gen 1, waits for bump to gen 2, then stale request is rejected."""
    _, clones = _init_bare_and_clones(tmp_path, count=2)
    pull_clone, updater_clone = clones
    init = initialize_global_ledger(pull_clone, _make_multi_parent_ledger())
    assert init.status is GlobalReservationOpStatus.ACQUIRED

    read_done = Event()
    bumped_ev = Event()

    def _stale_pull() -> RouteReservationDecision:
        snap = read_global_ledger(pull_clone, TARGET)
        assert snap.ledger is not None
        observed_gen = snap.ledger.participation_generation
        assert observed_gen == 1
        read_done.set()
        assert bumped_ev.wait(timeout=10)
        return execute_route_reservation(
            pull_clone,
            TARGET,
            _route_req(
                route=ClaimRoute.PULL_CLAIM_NEXT_PARENT,
                reservation_id="pull-stale",
                issue_number=102,
                parent_issue_number=100,
                owner_id="pull-worker",
                owner_kind="interactive",
                footprint=("orchestune/pull_b.py",),
                expected_config_generation=2,
                expected_participation_generation=observed_gen,
            ),
            max_retries=2,
        )

    def _gen_updater() -> GlobalReservationLedger:
        assert read_done.wait(timeout=10)
        updated = _bump_participation_generation(updater_clone, new_generation=2)
        bumped_ev.set()
        return updated

    with ThreadPoolExecutor(max_workers=2) as pool:
        pull_fut = pool.submit(_stale_pull)
        upd_fut = pool.submit(_gen_updater)
        stale_res = pull_fut.result()
        upd_ledger = upd_fut.result()

    assert not stale_res.ok
    assert stale_res.status is GlobalReservationOpStatus.GENERATION_MISMATCH
    assert "participation_generation" in stale_res.reason

    after_reject = read_global_ledger(pull_clone, TARGET)
    assert after_reject.ledger is not None
    assert after_reject.ledger.active_reservations == ()
    assert after_reject.ledger.launch_history == ()

    # Fresh Pull with updated config & participation generations succeeds.
    fresh = execute_route_reservation(
        pull_clone,
        TARGET,
        _route_req(
            route=ClaimRoute.PULL_CLAIM_NEXT_PARENT,
            reservation_id="pull-gen2",
            issue_number=102,
            parent_issue_number=100,
            owner_id="pull-worker",
            owner_kind="interactive",
            footprint=("orchestune/pull_b.py",),
            expected_config_generation=upd_ledger.config_generation,
            expected_participation_generation=upd_ledger.participation_generation,
        ),
        max_retries=2,
    )
    assert fresh.ok
    assert fresh.status is GlobalReservationOpStatus.ACQUIRED


def test_push_and_pull_share_pool_cap_two_for_independent_parents(
    tmp_path: Path,
) -> None:
    """With caps=2, concurrent Push (parent 100) and Pull (parent 200) both succeed; 3rd denied."""
    _, clones = _init_bare_and_clones(tmp_path, count=2)
    push_clone, pull_clone = clones
    init = initialize_global_ledger(
        push_clone, _make_multi_parent_ledger(max_active_epics=2, max_concurrent=2)
    )
    assert init.status is GlobalReservationOpStatus.ACQUIRED
    barrier = Barrier(2)

    def _push() -> RouteReservationDecision:
        barrier.wait()
        return execute_route_reservation(
            push_clone,
            TARGET,
            _route_req(
                route=ClaimRoute.DISPATCH_PUSH,
                reservation_id="push-100",
                issue_number=101,
                parent_issue_number=100,
                owner_id="disp-a",
                owner_kind="dispatch",
                footprint=("orchestune/p100.py",),
            ),
            max_retries=3,
        )

    def _pull() -> RouteReservationDecision:
        barrier.wait()
        return execute_route_reservation(
            pull_clone,
            TARGET,
            _route_req(
                route=ClaimRoute.PULL_CLAIM_NEXT_PARENT,
                reservation_id="pull-200",
                issue_number=201,
                parent_issue_number=200,
                owner_id="pull-b",
                owner_kind="interactive",
                footprint=("orchestune/p200.py",),
            ),
            max_retries=3,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        push_res, pull_res = list(pool.map(lambda fn: fn(), (_push, _pull)))

    assert push_res.ok and pull_res.ok
    assert push_res.status is GlobalReservationOpStatus.ACQUIRED
    assert pull_res.status is GlobalReservationOpStatus.ACQUIRED

    final = read_global_ledger(push_clone, TARGET)
    assert final.ledger is not None
    assert len(final.ledger.active_reservations) == 2
    assert final.ledger.available_slots == 0
    assert {r.parent_issue_number for r in final.ledger.active_reservations} == {
        100,
        200,
    }

    # Third independent parent cannot exceed cap.
    third = execute_route_reservation(
        pull_clone,
        TARGET,
        _route_req(
            route=ClaimRoute.PULL_CLAIM_NEXT_ANY_PARENT,
            reservation_id="pull-300",
            issue_number=301,
            parent_issue_number=300,
            owner_id="pull-c",
            owner_kind="interactive",
            footprint=("orchestune/p300.py",),
        ),
        max_retries=2,
    )
    assert not third.ok
    assert third.status is GlobalReservationOpStatus.NO_SLOT_AVAILABLE


def test_push_and_pull_race_same_issue_and_last_slot_single_winner(
    tmp_path: Path,
) -> None:
    """Push and Pull racing on same issue or last slot yield exactly one winner."""
    _, clones = _init_bare_and_clones(tmp_path, count=2)
    push_clone, pull_clone = clones
    init = initialize_global_ledger(
        push_clone, _make_multi_parent_ledger(max_active_epics=2, max_concurrent=2)
    )
    assert init.status is GlobalReservationOpStatus.ACQUIRED

    # Sub-case 1: same issue behind Barrier(2).
    barrier_same = Barrier(2)

    def _same_issue(idx: int) -> RouteReservationDecision:
        route = (
            ClaimRoute.DISPATCH_PUSH if idx == 0 else ClaimRoute.PULL_CLAIM_NEXT_PARENT
        )
        owner_kind = "dispatch" if idx == 0 else "interactive"
        barrier_same.wait()
        return execute_route_reservation(
            clones[idx],
            TARGET,
            _route_req(
                route=route,
                reservation_id=f"same-{idx}",
                issue_number=101,
                parent_issue_number=100,
                owner_id=f"owner-{idx}",
                owner_kind=owner_kind,
                footprint=(f"orchestune/same_{idx}.py",),
            ),
            max_retries=3,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        same_results = list(pool.map(_same_issue, (0, 1)))
    after_same = read_global_ledger(push_clone, TARGET)
    assert after_same.ledger is not None
    _assert_single_winner_and_cap(
        same_results, after_same.ledger, expected_active=1, expected_max=2
    )

    # Sub-case 2: 1 slot remains (1 already held), Push and Pull compete for the last slot.
    barrier_last = Barrier(2)

    def _last_slot(idx: int) -> RouteReservationDecision:
        route = (
            ClaimRoute.DISPATCH_PUSH if idx == 0 else ClaimRoute.PULL_CLAIM_NEXT_PARENT
        )
        owner_kind = "dispatch" if idx == 0 else "interactive"
        barrier_last.wait()
        return execute_route_reservation(
            clones[idx],
            TARGET,
            _route_req(
                route=route,
                reservation_id=f"last-{idx}",
                issue_number=201 + idx,
                parent_issue_number=200,
                owner_id=f"owner-{idx}",
                owner_kind=owner_kind,
                footprint=(f"orchestune/last_{idx}.py",),
            ),
            max_retries=3,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        last_results = list(pool.map(_last_slot, (0, 1)))
    after_last = read_global_ledger(pull_clone, TARGET)
    assert after_last.ledger is not None
    _assert_single_winner_and_cap(
        last_results, after_last.ledger, expected_active=2, expected_max=2
    )


def test_serial_compatibility_unset_vs_explicit_one(tmp_path: Path) -> None:
    """Unset max_active_epics and explicit 1 keep identical serial ordering."""
    candidates = [_epic(101), _epic(102)]
    state = MultiEpicSchedulerState()
    choice_unset = select_next_epic_for_allocation(
        candidates,
        resolve_blocker_state=lambda _n: "CLOSED",
        state=state,
        free_slots=1,
        budget=None,
    )
    choice_one = select_next_epic_for_allocation(
        candidates,
        resolve_blocker_state=lambda _n: "CLOSED",
        state=state,
        free_slots=1,
        budget=SharedBudgetSnapshot(max_active_epics=1, max_concurrent=1),
    )
    assert choice_unset.selected_parent == choice_one.selected_parent == 101

    orders: list[list[int]] = []
    for explicit in (False, True):
        base_cfg = _base_config(
            tmp_path,
            (101, 102),
            {101: "OPEN", 102: "OPEN"},
            dispatch_remote_lock="off",
        )
        cfg = replace(base_cfg, max_active_epics=1) if explicit else base_cfg
        assert cfg.max_active_epics == 1
        seen: list[int] = []

        def _fake_cycle(epic_cfg, _seen=seen) -> CycleExecutionOutcome:
            _seen.append(epic_cfg.parent_issue_number)
            return CycleExecutionOutcome(0)

        code = run_explicit_epic_queue(
            cfg,
            loop_options=None,
            run_cycle=_fake_cycle,
            cwd=tmp_path,
            runtime=QueueRuntime(stderr=io.StringIO()),
        )
        assert code == 0
        orders.append(seen)

    assert orders == [[101], [101]]
