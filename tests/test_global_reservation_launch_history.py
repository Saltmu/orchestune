"""Launch-history accounting tests for C7-M1 global Worker reservations."""

from __future__ import annotations

from datetime import timedelta

from orchestune.claim.global_reservation_contracts import (
    GlobalReservationOpStatus,
    LaunchHistoryEntry,
    LaunchStatus,
    ReleaseConfirmation,
    ReservationState,
)
from orchestune.claim.global_reservation_rules import (
    advance_reservation_state,
    apply_config_update,
    count_window_launches,
    evaluate_and_reserve,
    reconcile_before_launch,
    release_reservation,
)
from tests.test_global_reservation import (
    NOW,
    NOW_DT,
    _make_ledger,
    _make_request,
)


def test_pending_and_unconfirmed_launches_stay_charged_past_window() -> None:
    ledger = _make_ledger(
        max_concurrent=2, max_launches_per_window=1, window_seconds=60
    )
    d1 = evaluate_and_reserve(ledger, _make_request(requested_at=NOW))
    assert d1.ok and d1.ledger is not None

    after_window_dt = NOW_DT + timedelta(seconds=61)
    after_window_ts = after_window_dt.isoformat()
    assert count_window_launches(d1.ledger, now=after_window_dt) == 1

    d2 = evaluate_and_reserve(
        d1.ledger,
        _make_request(
            reservation_id="res-2",
            issue_number=102,
            claim_id="claim-102",
            footprint=("orchestune/b.py",),
            requested_at=after_window_ts,
        ),
    )
    assert not d2.ok
    assert d2.status is GlobalReservationOpStatus.LAUNCH_LIMIT_EXCEEDED

    # Same-class: UNKNOWN and LAUNCHED without launched_at stay charged past window.
    old_ts = (NOW_DT - timedelta(seconds=120)).isoformat()
    for status in (LaunchStatus.UNKNOWN, LaunchStatus.LAUNCHED):
        h_ledger = _make_ledger(
            window_seconds=60,
            launch_history=(
                LaunchHistoryEntry(
                    reservation_id=f"r-{status.value}",
                    issue_number=5,
                    reservation_generation=1,
                    recorded_at=old_ts,
                    status=status,
                    launched_at=None,
                ),
            ),
        )
        assert count_window_launches(h_ledger, now=NOW_DT) == 1

    # Once launched_at is confirmed and older than window_seconds, it expires.
    expired_ledger = _make_ledger(
        window_seconds=60,
        launch_history=(
            LaunchHistoryEntry(
                reservation_id="r-expired",
                issue_number=6,
                reservation_generation=1,
                recorded_at=old_ts,
                status=LaunchStatus.LAUNCHED,
                launched_at=old_ts,
            ),
        ),
    )
    assert count_window_launches(expired_ledger, now=NOW_DT) == 0


def test_unknown_launch_history_resolves_on_running_or_cancel() -> None:
    base = _make_ledger(max_concurrent=2, max_launches_per_window=1, window_seconds=60)
    d1 = evaluate_and_reserve(base, _make_request(requested_at=NOW))
    assert d1.ok and d1.ledger is not None
    rec = advance_reservation_state(
        d1.ledger,
        reservation_id="res-1",
        owner_id="disp-a",
        claim_id="claim-101",
        attempt_id="att-1",
        expected_reservation_generation=1,
        new_state=ReservationState.RECONCILING,
        updated_at=NOW,
        reconcile_reason="launch outcome unknown",
    )
    assert rec.ok and rec.ledger is not None
    assert rec.ledger.launch_history[0].status is LaunchStatus.UNKNOWN

    # Confirming RUNNING resolves UNKNOWN -> LAUNCHED with launched_at.
    run_dt = NOW_DT + timedelta(seconds=10)
    run_ts = run_dt.isoformat()
    running = advance_reservation_state(
        rec.ledger,
        reservation_id="res-1",
        owner_id="disp-a",
        claim_id="claim-101",
        attempt_id="att-1",
        expected_reservation_generation=2,
        new_state=ReservationState.RUNNING,
        updated_at=run_ts,
    )
    assert running.ok and running.ledger is not None
    entry = running.ledger.launch_history[0]
    assert entry.status is LaunchStatus.LAUNCHED
    assert entry.launched_at == run_ts
    assert (
        count_window_launches(running.ledger, now=run_dt + timedelta(seconds=61)) == 0
    )

    # Confirming unlaunched cancellation resolves UNKNOWN -> CANCELLED_BEFORE_LAUNCH.
    rel = release_reservation(
        rec.ledger,
        reservation_id="res-1",
        owner_id="disp-a",
        claim_id="claim-101",
        attempt_id="att-1",
        expected_reservation_generation=2,
        confirmation=ReleaseConfirmation(
            confirmed_by="disp-a",
            confirmed_at=run_ts,
            reason="confirmed not launched",
            reservation_generation=2,
        ),
        cancel_unlaunched=True,
    )
    assert rel.ok and rel.ledger is not None
    cancelled = rel.ledger.launch_history[0]
    assert cancelled.status is LaunchStatus.CANCELLED_BEFORE_LAUNCH
    assert cancelled.cancellation_confirmed_by == "disp-a"
    assert count_window_launches(rel.ledger, now=run_dt) == 0

    # Same-class: reconcile_before_launch drift also marks PENDING -> UNKNOWN.
    drifted = apply_config_update(d1.ledger, updated_at=NOW, participation_generation=2)
    held = reconcile_before_launch(
        drifted,
        reservation_id="res-1",
        owner_id="disp-a",
        claim_id="claim-101",
        attempt_id="att-1",
        expected_reservation_generation=1,
        parent_owner="disp-a",
        checked_at=NOW,
    )
    assert not held.ok and held.ledger is not None
    assert held.ledger.launch_history[0].status is LaunchStatus.UNKNOWN
