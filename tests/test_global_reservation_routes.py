"""Tests for C7-M2 route-unified global reservation and shared launch history."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from orchestune.claim.global_reservation import (
    initialize_global_ledger,
    read_global_ledger,
)
from orchestune.claim.global_reservation_contracts import (
    GlobalReservationOpStatus,
    LaunchStatus,
    ReleaseConfirmation,
    ReservationIdentity,
    ReservationState,
)
from orchestune.claim.global_reservation_routes import (
    CLAIM_ROUTE_SPECS,
    ClaimRoute,
    RouteReservationRequest,
    evaluate_route_reservation,
    execute_route_reservation,
)
from orchestune.claim.global_reservation_rules import (
    advance_reservation_state,
    evaluate_and_reserve,
    release_reservation,
)
from tests.test_global_reservation import (
    NOW,
    TARGET,
    _init_bare_and_clones,
    _make_ledger,
    _make_request,
)


def test_claim_route_specs_cover_every_route() -> None:
    covered = {spec.route for spec in CLAIM_ROUTE_SPECS}
    assert covered == set(ClaimRoute)
    assert len(CLAIM_ROUTE_SPECS) == len(ClaimRoute)
    for spec in CLAIM_ROUTE_SPECS:
        assert spec.rationale.strip()


@pytest.mark.parametrize("route", list(ClaimRoute))
def test_every_route_enforces_shared_launch_limit_for_new_reservation(
    route: ClaimRoute,
) -> None:
    ledger = _make_ledger(
        max_concurrent=2, max_launches_per_window=1, window_seconds=3600
    )
    first = evaluate_route_reservation(
        ledger,
        RouteReservationRequest(
            route=route,
            request=_make_request(
                reservation_id="res-1",
                issue_number=101,
                claim_id="c-101",
                footprint=("orchestune/a.py",),
            ),
        ),
    )
    assert first.ok and first.ledger is not None
    assert first.mutated is True
    assert first.reused_existing is False
    assert len(first.ledger.launch_history) == 1
    assert first.ledger.launch_history[0].status is LaunchStatus.PENDING

    second = evaluate_route_reservation(
        first.ledger,
        RouteReservationRequest(
            route=route,
            request=_make_request(
                reservation_id="res-2",
                issue_number=102,
                claim_id="c-102",
                footprint=("orchestune/b.py",),
            ),
        ),
    )
    assert not second.ok
    assert second.status is GlobalReservationOpStatus.LAUNCH_LIMIT_EXCEEDED
    assert second.mutated is False


@pytest.mark.parametrize("route", [ClaimRoute.RESUME, ClaimRoute.ADOPT_PR])
def test_resume_and_adopt_reuse_existing_reservation_without_double_counting(
    route: ClaimRoute,
) -> None:
    base = _make_ledger(max_concurrent=2, max_launches_per_window=1)
    acq = evaluate_and_reserve(base, _make_request())
    assert acq.ok and acq.ledger is not None
    ident = ReservationIdentity(
        reservation_id="res-1",
        owner_id="disp-a",
        claim_id="claim-101",
        attempt_id="att-1",
        expected_reservation_generation=1,
    )
    reused = evaluate_route_reservation(
        acq.ledger,
        RouteReservationRequest(
            route=route,
            request=_make_request(),
            existing_identity=ident,
            spawns_new_process=False,
        ),
    )
    assert reused.ok
    assert reused.reused_existing is True
    assert reused.mutated is False
    assert reused.ledger == acq.ledger
    assert len(reused.ledger.launch_history) == 1

    # Wrong owner or stale generation is rejected.
    bad_owner = evaluate_route_reservation(
        acq.ledger,
        RouteReservationRequest(
            route=route,
            request=_make_request(),
            existing_identity=ReservationIdentity(
                reservation_id="res-1",
                owner_id="other",
                claim_id="claim-101",
                attempt_id="att-1",
                expected_reservation_generation=1,
            ),
        ),
    )
    assert not bad_owner.ok
    assert bad_owner.status is GlobalReservationOpStatus.OWNER_MISMATCH

    stale = evaluate_route_reservation(
        acq.ledger,
        RouteReservationRequest(
            route=route,
            request=_make_request(),
            existing_identity=ReservationIdentity(
                reservation_id="res-1",
                owner_id="disp-a",
                claim_id="claim-101",
                attempt_id="att-1",
                expected_reservation_generation=99,
            ),
        ),
    )
    assert not stale.ok
    assert stale.status is GlobalReservationOpStatus.GENERATION_MISMATCH

    # RECONCILING / RELEASED cannot be reused.
    held = advance_reservation_state(
        acq.ledger,
        reservation_id="res-1",
        owner_id="disp-a",
        claim_id="claim-101",
        attempt_id="att-1",
        expected_reservation_generation=1,
        new_state=ReservationState.RECONCILING,
        updated_at=NOW,
        reconcile_reason="unknown",
    )
    assert held.ok and held.ledger is not None
    reused_held = evaluate_route_reservation(
        held.ledger,
        RouteReservationRequest(
            route=route,
            request=_make_request(),
            existing_identity=ReservationIdentity(
                reservation_id="res-1",
                owner_id="disp-a",
                claim_id="claim-101",
                attempt_id="att-1",
                expected_reservation_generation=2,
            ),
        ),
    )
    assert not reused_held.ok
    assert reused_held.status is GlobalReservationOpStatus.RECONCILING_REQUIRED

    rel = release_reservation(
        acq.ledger,
        reservation_id="res-1",
        owner_id="disp-a",
        claim_id="claim-101",
        attempt_id="att-1",
        expected_reservation_generation=1,
        confirmation=ReleaseConfirmation(
            confirmed_by="disp-a",
            confirmed_at=NOW,
            reason="done",
            reservation_generation=1,
        ),
    )
    assert rel.ok and rel.ledger is not None
    reused_rel = evaluate_route_reservation(
        rel.ledger,
        RouteReservationRequest(
            route=route,
            request=_make_request(),
            existing_identity=ReservationIdentity(
                reservation_id="res-1",
                owner_id="disp-a",
                claim_id="claim-101",
                attempt_id="att-1",
                expected_reservation_generation=2,
            ),
        ),
    )
    assert not reused_rel.ok
    assert reused_rel.status is GlobalReservationOpStatus.DENIED


def test_dry_run_never_mutates_remote_ledger_or_launch_history() -> None:
    ledger = _make_ledger(max_concurrent=2, max_launches_per_window=1)
    preview = evaluate_route_reservation(
        ledger,
        RouteReservationRequest(
            route=ClaimRoute.PULL_CLAIM_NEXT_PARENT,
            request=_make_request(),
            dry_run=True,
        ),
    )
    assert preview.ok
    assert preview.dry_run is True
    assert preview.mutated is False
    assert preview.ledger == ledger
    assert len(ledger.reservations) == 0
    assert len(ledger.launch_history) == 0


@pytest.mark.integration
class TestRouteReservationGitCAS:
    def test_dry_run_does_not_write_remote_ledger(self, tmp_path: Path) -> None:
        _, clones = _init_bare_and_clones(tmp_path, count=1)
        init = initialize_global_ledger(
            clones[0], _make_ledger(max_concurrent=2, max_launches_per_window=1)
        )
        assert init.status is GlobalReservationOpStatus.ACQUIRED
        before = read_global_ledger(clones[0], TARGET)
        assert before.commit_sha is not None

        preview = execute_route_reservation(
            clones[0],
            TARGET,
            RouteReservationRequest(
                route=ClaimRoute.DISPATCH_PUSH,
                request=_make_request(),
                dry_run=True,
            ),
        )
        assert preview.ok
        assert preview.dry_run is True
        assert preview.mutated is False

        after = read_global_ledger(clones[0], TARGET)
        assert after.commit_sha == before.commit_sha
        assert after.ledger == before.ledger

    @pytest.mark.parametrize(
        ("route_a", "route_b"),
        [
            (ClaimRoute.DISPATCH_PUSH, ClaimRoute.DISPATCH_PUSH),
            (ClaimRoute.PULL_CLAIM_NEXT_PARENT, ClaimRoute.PULL_CLAIM_NEXT_ANY_PARENT),
            (ClaimRoute.DISPATCH_PUSH, ClaimRoute.PULL_CLAIM_NEXT_PARENT),
        ],
    )
    def test_concurrent_last_launch_slot_matrix_allows_one_winner(
        self,
        tmp_path: Path,
        route_a: ClaimRoute,
        route_b: ClaimRoute,
    ) -> None:
        _, clones = _init_bare_and_clones(tmp_path, count=2)
        init = initialize_global_ledger(
            clones[0], _make_ledger(max_concurrent=2, max_launches_per_window=1)
        )
        assert init.status is GlobalReservationOpStatus.ACQUIRED
        barrier = Barrier(2)
        routes = (route_a, route_b)

        def _race(idx: int) -> bool:
            barrier.wait()
            res = execute_route_reservation(
                clones[idx],
                TARGET,
                RouteReservationRequest(
                    route=routes[idx],
                    request=_make_request(
                        reservation_id=f"res-{idx}",
                        issue_number=101 + idx,
                        claim_id=f"claim-{idx}",
                        owner_id=f"disp-{idx}",
                        footprint=(f"orchestune/file-{idx}.py",),
                    ),
                ),
                max_retries=1,
            )
            return res.ok

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(_race, (0, 1)))
        assert outcomes.count(True) == 1
        final = read_global_ledger(clones[0], TARGET)
        assert final.ledger is not None
        assert len(final.ledger.launch_history) == 1

    def test_concurrent_inherited_new_process_resume_allows_one_winner(
        self, tmp_path: Path
    ) -> None:
        from datetime import timedelta

        from orchestune.claim.global_reservation_rules import (
            advance_reservation_state,
        )
        from tests.test_global_reservation import NOW_DT

        _, clones = _init_bare_and_clones(tmp_path, count=2)
        base = _make_ledger(
            max_concurrent=1, max_launches_per_window=1, window_seconds=60
        )
        acq = evaluate_and_reserve(
            base, _make_request(requested_at=NOW, local_max_concurrent=1)
        )
        assert acq.ok and acq.ledger is not None
        running = advance_reservation_state(
            acq.ledger,
            reservation_id="res-1",
            owner_id="disp-a",
            claim_id="claim-101",
            attempt_id="att-1",
            expected_reservation_generation=1,
            new_state=ReservationState.RUNNING,
            updated_at=NOW,
        )
        assert running.ok and running.ledger is not None
        init = initialize_global_ledger(clones[0], running.ledger)
        assert init.status is GlobalReservationOpStatus.ACQUIRED

        later_ts = (NOW_DT + timedelta(seconds=120)).isoformat()
        ident = ReservationIdentity(
            reservation_id="res-1",
            owner_id="disp-a",
            claim_id="claim-101",
            attempt_id="att-1",
            expected_reservation_generation=2,
        )
        barrier = Barrier(2)

        def _race(idx: int) -> bool:
            barrier.wait()
            res = execute_route_reservation(
                clones[idx],
                TARGET,
                RouteReservationRequest(
                    route=ClaimRoute.RESUME,
                    request=_make_request(
                        requested_at=later_ts, local_max_concurrent=1
                    ),
                    existing_identity=ident,
                    spawns_new_process=True,
                ),
                max_retries=1,
            )
            return res.ok

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(_race, (0, 1)))
        assert outcomes.count(True) == 1
        final = read_global_ledger(clones[0], TARGET)
        assert final.ledger is not None
        assert len(final.ledger.reservations) == 1
        assert len(final.ledger.launch_history) == 2


@pytest.mark.parametrize("route", [ClaimRoute.RESUME, ClaimRoute.ADOPT_PR])
def test_inherited_new_process_charges_launch_and_rechecks_shared_guards(
    route: ClaimRoute,
) -> None:
    from datetime import timedelta

    from orchestune.claim.global_reservation_rules import apply_config_update
    from tests.test_global_reservation import NOW_DT

    base = _make_ledger(max_concurrent=1, max_launches_per_window=1, window_seconds=60)
    acq = evaluate_and_reserve(
        base, _make_request(requested_at=NOW, local_max_concurrent=1)
    )
    assert acq.ok and acq.ledger is not None
    running = advance_reservation_state(
        acq.ledger,
        reservation_id="res-1",
        owner_id="disp-a",
        claim_id="claim-101",
        attempt_id="att-1",
        expected_reservation_generation=1,
        new_state=ReservationState.RUNNING,
        updated_at=NOW,
    )
    assert running.ok and running.ledger is not None

    later_ts = (NOW_DT + timedelta(seconds=120)).isoformat()
    ident = ReservationIdentity(
        reservation_id="res-1",
        owner_id="disp-a",
        claim_id="claim-101",
        attempt_id="att-1",
        expected_reservation_generation=2,
    )

    # First inherited new-process launch charges launch history without adding a slot.
    first = evaluate_route_reservation(
        running.ledger,
        RouteReservationRequest(
            route=route,
            request=_make_request(requested_at=later_ts, local_max_concurrent=1),
            existing_identity=ident,
            spawns_new_process=True,
        ),
    )
    assert first.ok and first.ledger is not None
    assert first.reused_existing is True
    assert first.mutated is True
    assert len(first.ledger.reservations) == 1
    assert len(first.ledger.launch_history) == 2
    assert first.ledger.launch_history[-1].status is LaunchStatus.PENDING

    # Repeated request with old identity is fenced out by the bumped generation.
    second = evaluate_route_reservation(
        first.ledger,
        RouteReservationRequest(
            route=route,
            request=_make_request(requested_at=later_ts, local_max_concurrent=1),
            existing_identity=ident,
            spawns_new_process=True,
        ),
    )
    assert not second.ok
    assert second.status is GlobalReservationOpStatus.GENERATION_MISMATCH

    # Drifted mode / participation generation blocks inherited process launch.
    drifted = apply_config_update(
        running.ledger,
        updated_at=later_ts,
        mode="migrating",
        participation_generation=2,
    )
    blocked = evaluate_route_reservation(
        drifted,
        RouteReservationRequest(
            route=route,
            request=_make_request(requested_at=later_ts, local_max_concurrent=1),
            existing_identity=ident,
            spawns_new_process=True,
        ),
    )
    assert not blocked.ok
    assert blocked.status is GlobalReservationOpStatus.RECONCILING_REQUIRED


@pytest.mark.parametrize("route", [ClaimRoute.RESUME, ClaimRoute.ADOPT_PR])
def test_inherited_process_launch_fences_duplicate_and_stale_release(
    route: ClaimRoute,
) -> None:
    from datetime import timedelta

    from tests.test_global_reservation import NOW_DT

    base = _make_ledger(max_concurrent=1, max_launches_per_window=2, window_seconds=60)
    acq = evaluate_and_reserve(
        base, _make_request(requested_at=NOW, local_max_concurrent=1)
    )
    assert acq.ok and acq.ledger is not None
    running = advance_reservation_state(
        acq.ledger,
        reservation_id="res-1",
        owner_id="disp-a",
        claim_id="claim-101",
        attempt_id="att-1",
        expected_reservation_generation=1,
        new_state=ReservationState.RUNNING,
        updated_at=NOW,
    )
    assert running.ok and running.ledger is not None

    later_ts = (NOW_DT + timedelta(seconds=120)).isoformat()
    old_ident = ReservationIdentity(
        reservation_id="res-1",
        owner_id="disp-a",
        claim_id="claim-101",
        attempt_id="att-1",
        expected_reservation_generation=2,
    )
    first = evaluate_route_reservation(
        running.ledger,
        RouteReservationRequest(
            route=route,
            request=_make_request(requested_at=later_ts, local_max_concurrent=1),
            existing_identity=old_ident,
            spawns_new_process=True,
        ),
    )
    assert first.ok and first.ledger is not None and first.reservation is not None
    assert first.reservation.reservation_generation == 3
    assert first.reservation.state is ReservationState.STARTING
    assert first.ledger.launch_history[-1].reservation_generation == 3
    assert first.ledger.launch_history[-1].status is LaunchStatus.PENDING

    # Reusing the old generation is rejected even with spare launch budget.
    dup_old = evaluate_route_reservation(
        first.ledger,
        RouteReservationRequest(
            route=route,
            request=_make_request(requested_at=later_ts, local_max_concurrent=1),
            existing_identity=old_ident,
            spawns_new_process=True,
        ),
    )
    assert not dup_old.ok
    assert dup_old.status is GlobalReservationOpStatus.GENERATION_MISMATCH

    # Reusing the new generation while the launch is still outstanding is rejected.
    new_ident = ReservationIdentity(
        reservation_id="res-1",
        owner_id="disp-a",
        claim_id="claim-101",
        attempt_id="att-1",
        expected_reservation_generation=3,
    )
    dup_new = evaluate_route_reservation(
        first.ledger,
        RouteReservationRequest(
            route=route,
            request=_make_request(requested_at=later_ts, local_max_concurrent=1),
            existing_identity=new_ident,
            spawns_new_process=True,
        ),
    )
    assert not dup_new.ok
    assert dup_new.status is GlobalReservationOpStatus.RECONCILING_REQUIRED

    # A stale release from the previous execution (gen=2) is fenced out.
    stale_rel = release_reservation(
        first.ledger,
        reservation_id="res-1",
        owner_id="disp-a",
        claim_id="claim-101",
        attempt_id="att-1",
        expected_reservation_generation=2,
        confirmation=ReleaseConfirmation(
            confirmed_by="disp-a",
            confirmed_at=later_ts,
            reason="stale release",
            reservation_generation=2,
        ),
    )
    assert not stale_rel.ok
    assert stale_rel.status is GlobalReservationOpStatus.GENERATION_MISMATCH


@pytest.mark.parametrize("route", [ClaimRoute.RESUME, ClaimRoute.ADOPT_PR])
@pytest.mark.parametrize(
    "override",
    [
        {"issue_number": 999},
        {"parent_issue_number": 999},
        {"claim_id": "claim-other"},
        {"attempt_id": "att-other"},
        {"owner_id": "disp-other"},
        {"footprint": ("orchestune/other.py",)},
    ],
)
def test_inherited_reuse_rejects_mismatched_task_binding(
    route: ClaimRoute, override: dict[str, object]
) -> None:
    base = _make_ledger(max_concurrent=2, max_launches_per_window=2)
    acq = evaluate_and_reserve(base, _make_request())
    assert acq.ok and acq.ledger is not None
    ident = ReservationIdentity(
        reservation_id="res-1",
        owner_id="disp-a",
        claim_id="claim-101",
        attempt_id="att-1",
        expected_reservation_generation=1,
    )
    bad = evaluate_route_reservation(
        acq.ledger,
        RouteReservationRequest(
            route=route,
            request=_make_request(**override),
            existing_identity=ident,
            spawns_new_process=False,
        ),
    )
    assert not bad.ok
    assert bad.status is GlobalReservationOpStatus.DENIED
