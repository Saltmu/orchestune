"""Tests for C7-M3 GC guards, generation checks, restart reconciliation, and migration."""

from __future__ import annotations

import pytest

from orchestune.claim.global_reservation_contracts import (
    GlobalReservationOpStatus,
    LaunchStatus,
    ReleaseConfirmation,
    ReservationIdentity,
    ReservationState,
)
from orchestune.claim.global_reservation_gc import (
    GcProtectionEvidence,
    evaluate_consistency_repair,
    evaluate_gc_candidate,
    evaluate_serial_revert_from_ledger,
    reconcile_on_restart,
    verify_ownership_and_generation,
)
from orchestune.claim.global_reservation_rules import (
    advance_reservation_state,
    evaluate_and_reserve,
    release_reservation,
)
from tests.test_global_reservation import NOW, _make_ledger, _make_request


def _safe_gc_evidence() -> GcProtectionEvidence:
    return GcProtectionEvidence(
        ttl_expired=True,
        parent_in_scope=True,
        is_alive=False,
        has_pr_activity=False,
        has_completion_evidence=False,
        has_external_execution=False,
        is_dirty_worktree=False,
        owner_matches=True,
        generation_matches=True,
        release_confirmed=True,
    )


def test_gc_allows_only_when_all_protection_guards_clear() -> None:
    decision = evaluate_gc_candidate(_safe_gc_evidence())
    assert decision.allowed is True
    assert decision.blocking_reasons == ()


@pytest.mark.parametrize(
    "field,value",
    [
        ("parent_in_scope", False),
        ("is_alive", True),
        ("has_pr_activity", True),
        ("has_completion_evidence", True),
        ("has_external_execution", True),
        ("is_dirty_worktree", True),
        ("owner_matches", False),
        ("generation_matches", False),
        ("release_confirmed", False),
        ("ttl_expired", False),
    ],
)
def test_gc_protects_worker_when_any_guard_blocks(field: str, value: bool) -> None:
    base = _safe_gc_evidence()
    kwargs = {
        "ttl_expired": base.ttl_expired,
        "parent_in_scope": base.parent_in_scope,
        "is_alive": base.is_alive,
        "has_pr_activity": base.has_pr_activity,
        "has_completion_evidence": base.has_completion_evidence,
        "has_external_execution": base.has_external_execution,
        "is_dirty_worktree": base.is_dirty_worktree,
        "owner_matches": base.owner_matches,
        "generation_matches": base.generation_matches,
        "release_confirmed": base.release_confirmed,
    }
    kwargs[field] = value
    decision = evaluate_gc_candidate(GcProtectionEvidence(**kwargs))
    assert decision.allowed is False
    assert len(decision.blocking_reasons) >= 1


def test_ownership_generation_and_consistency_repair_reject_stale_and_released() -> (
    None
):
    acq = evaluate_and_reserve(_make_ledger(), _make_request())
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

    # Current owner + generation allowed.
    current = ReservationIdentity(
        reservation_id="res-1",
        owner_id="disp-a",
        claim_id="claim-101",
        attempt_id="att-1",
        expected_reservation_generation=2,
    )
    assert verify_ownership_and_generation(running.ledger, current).ok
    assert evaluate_consistency_repair(
        running.ledger, current, action="clear_active"
    ).ok

    # Stale generation rejected.
    stale = ReservationIdentity(
        reservation_id="res-1",
        owner_id="disp-a",
        claim_id="claim-101",
        attempt_id="att-1",
        expected_reservation_generation=1,
    )
    assert (
        verify_ownership_and_generation(running.ledger, stale).status
        is GlobalReservationOpStatus.GENERATION_MISMATCH
    )
    assert (
        evaluate_consistency_repair(
            running.ledger, stale, action="remove_worktree"
        ).status
        is GlobalReservationOpStatus.GENERATION_MISMATCH
    )

    # Wrong owner rejected.
    wrong_owner = ReservationIdentity(
        reservation_id="res-1",
        owner_id="disp-other",
        claim_id="claim-101",
        attempt_id="att-1",
        expected_reservation_generation=2,
    )
    assert (
        verify_ownership_and_generation(running.ledger, wrong_owner).status
        is GlobalReservationOpStatus.OWNER_MISMATCH
    )

    # Released reservation rejected for repair.
    rel = release_reservation(
        running.ledger,
        reservation_id="res-1",
        owner_id="disp-a",
        claim_id="claim-101",
        attempt_id="att-1",
        expected_reservation_generation=2,
        confirmation=ReleaseConfirmation(
            confirmed_by="disp-a",
            confirmed_at=NOW,
            reason="done",
            reservation_generation=2,
        ),
    )
    assert rel.ok and rel.ledger is not None
    released_id = ReservationIdentity(
        reservation_id="res-1",
        owner_id="disp-a",
        claim_id="claim-101",
        attempt_id="att-1",
        expected_reservation_generation=3,
    )
    assert (
        evaluate_consistency_repair(
            rel.ledger, released_id, action="release_lease"
        ).status
        is GlobalReservationOpStatus.DENIED
    )


def test_reconcile_on_restart_fails_closed_on_missing_hold_or_unmapped_legacy() -> None:
    missing = reconcile_on_restart(None)
    assert missing.stop_new_allocation is True
    assert "shared_state_unavailable" in missing.blocking_reasons

    migrating = reconcile_on_restart(_make_ledger(mode="migrating"))
    assert migrating.stop_new_allocation is True
    assert any("mode" in r for r in migrating.blocking_reasons)

    unmapped = reconcile_on_restart(
        _make_ledger(mode="parallel"),
        unmapped_legacy_leases=("refs/orchestune/leases/issue-999",),
    )
    assert unmapped.stop_new_allocation is True
    assert unmapped.held_legacy_leases == ("refs/orchestune/leases/issue-999",)

    acq = evaluate_and_reserve(_make_ledger(mode="parallel"), _make_request())
    assert acq.ok and acq.ledger is not None
    restarted = reconcile_on_restart(acq.ledger)
    assert restarted.stop_new_allocation is False
    assert restarted.pending_reservation_ids == ("res-1",)
    assert restarted.unconfirmed_launch_ids == ("res-1",)


def test_serial_revert_from_ledger_holds_when_pending_state_remains() -> None:
    acq = evaluate_and_reserve(_make_ledger(mode="parallel"), _make_request())
    assert acq.ok and acq.ledger is not None
    held = evaluate_serial_revert_from_ledger(acq.ledger, ownership_preserved=True)
    assert held.allowed is False
    assert held.stop_new_allocation is True
    assert held.preserve_pending_state is True
    assert len(held.blocking_reasons) >= 1

    # Release safely and ensure launch is resolved -> revert allowed when all else is clean.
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
            reason="cancelled before launch",
            reservation_generation=1,
        ),
        cancel_unlaunched=True,
    )
    assert rel.ok and rel.ledger is not None
    assert rel.ledger.launch_history[0].status is LaunchStatus.CANCELLED_BEFORE_LAUNCH
    reverted = evaluate_serial_revert_from_ledger(rel.ledger, ownership_preserved=True)
    assert reverted.allowed is True
    assert reverted.blocking_reasons == ()
