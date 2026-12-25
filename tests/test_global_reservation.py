"""Tests for C7-M1 global Worker reservation contract and Git ref CAS store."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from orchestune.claim.global_reservation_contracts import (
    GLOBAL_RESERVATION_SCHEMA_VERSION,
    SUPPORTED_RESERVATION_PROTOCOL_GENERATION,
    AcquisitionOutcome,
    GlobalReservationLedger,
    GlobalReservationOpStatus,
    GlobalReservationRecord,
    LaunchHistoryEntry,
    LaunchStatus,
    ParentParticipation,
    ReleaseConfirmation,
    ReservationRequest,
    ReservationState,
    global_ledger_ref_for_target,
)
from orchestune.claim.global_reservation_rules import (
    advance_reservation_state,
    apply_config_update,
    count_window_launches,
    evaluate_and_reserve,
    promote_pending_limit,
    reconcile_before_launch,
    release_reservation,
    reservations_match_identity,
)
from orchestune.read_dependencies.cross_epic_contracts import CrossEpicTarget

TARGET = CrossEpicTarget(repository="Saltmu/orchestune", target_ref="refs/heads/main")
NOW = "2026-12-25T02:00:00+00:00"
NOW_DT = datetime(2026, 12, 25, 2, 0, 0, tzinfo=UTC)


def _make_ledger(**overrides: object) -> GlobalReservationLedger:
    defaults: dict[str, object] = {
        "schema_version": GLOBAL_RESERVATION_SCHEMA_VERSION,
        "target": TARGET,
        "mode": "parallel",
        "reservation_protocol_generation": SUPPORTED_RESERVATION_PROTOCOL_GENERATION,
        "config_generation": 1,
        "participation_generation": 1,
        "queue_ownership_generation": 1,
        "ledger_generation": 1,
        "max_active_epics": 2,
        "max_concurrent": 2,
        "pending_max_concurrent": None,
        "max_launches_per_window": 4,
        "window_seconds": 3600,
        "eligible_parents": (
            ParentParticipation(parent_issue_number=100, claimable=True),
            ParentParticipation(
                parent_issue_number=200, claimable=True, required_owner="disp-a"
            ),
        ),
        "reservations": (),
        "launch_history": (),
        "updated_at": NOW,
    }
    defaults.update(overrides)
    return GlobalReservationLedger(**defaults)  # type: ignore[arg-type]


def _make_request(**overrides: object) -> ReservationRequest:
    defaults: dict[str, object] = {
        "reservation_id": "res-1",
        "issue_number": 101,
        "parent_issue_number": 100,
        "claim_id": "claim-101",
        "attempt_id": "att-1",
        "owner_id": "disp-a",
        "owner_kind": "dispatch",
        "worker_id": "worker-1",
        "footprint": ("orchestune/a.py",),
        "expected_protocol_generation": SUPPORTED_RESERVATION_PROTOCOL_GENERATION,
        "expected_config_generation": 1,
        "expected_participation_generation": 1,
        "expected_queue_ownership_generation": 1,
        "parent_owner": "disp-a",
        "local_max_concurrent": 2,
        "local_max_active_epics": 2,
        "requested_at": NOW,
    }
    defaults.update(overrides)
    return ReservationRequest(**defaults)  # type: ignore[arg-type]


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _init_bare_and_clones(tmp_path: Path, count: int = 2) -> tuple[Path, list[Path]]:
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare")
    clones: list[Path] = []
    for idx in range(count):
        clone = tmp_path / f"clone-{idx}"
        _git(tmp_path, "clone", str(bare), str(clone))
        _git(clone, "config", "user.name", f"worker-{idx}")
        _git(clone, "config", "user.email", f"worker-{idx}@example.test")
        clones.append(clone)
    return bare, clones


class TestGlobalReservationContract:
    def test_ledger_ref_scopes_by_target_id(self) -> None:
        ref = global_ledger_ref_for_target(TARGET)
        assert ref == f"refs/orchestune/reservations/{TARGET.target_id}/global-ledger"
        other = CrossEpicTarget(
            repository="Saltmu/orchestune", target_ref="refs/heads/release"
        )
        assert global_ledger_ref_for_target(other) != ref

    def test_reservation_state_consumes_slot_rules(self) -> None:
        assert ReservationState.RESERVED.consumes_slot is True
        assert ReservationState.STARTING.consumes_slot is True
        assert ReservationState.RUNNING.consumes_slot is True
        assert ReservationState.RECONCILING.consumes_slot is True
        assert ReservationState.RELEASED.consumes_slot is False

    def test_round_trip_canonical_json_and_strict_validation(self) -> None:
        ledger = _make_ledger()
        d1 = evaluate_and_reserve(ledger, _make_request())
        assert d1.ok and d1.ledger is not None
        text = d1.ledger.to_canonical_json()
        parsed = GlobalReservationLedger.from_json_text(text)
        assert parsed == d1.ledger
        with pytest.raises(ValueError):
            GlobalReservationLedger.from_json_text("{not-json")
        with pytest.raises(ValueError):
            GlobalReservationLedger.from_json_text('{"schema_version": 1}')

    def test_max_concurrent_2_enforces_global_cap_across_parents(self) -> None:
        ledger = _make_ledger(max_concurrent=2)
        d1 = evaluate_and_reserve(
            ledger,
            _make_request(
                reservation_id="res-1",
                issue_number=101,
                parent_issue_number=100,
                claim_id="c-101",
                footprint=("orchestune/a.py",),
            ),
        )
        assert d1.ok and d1.ledger is not None
        assert d1.ledger.available_slots == 1

        d2 = evaluate_and_reserve(
            d1.ledger,
            _make_request(
                reservation_id="res-2",
                issue_number=201,
                parent_issue_number=200,
                claim_id="c-201",
                parent_owner="disp-a",
                footprint=("orchestune/b.py",),
            ),
        )
        assert d2.ok and d2.ledger is not None
        assert d2.ledger.available_slots == 0

        d3 = evaluate_and_reserve(
            d2.ledger,
            _make_request(
                reservation_id="res-3",
                issue_number=102,
                parent_issue_number=100,
                claim_id="c-102",
                footprint=("orchestune/c.py",),
            ),
        )
        assert not d3.ok
        assert d3.status is GlobalReservationOpStatus.NO_SLOT_AVAILABLE

    def test_same_issue_double_acquisition_denied(self) -> None:
        d1 = evaluate_and_reserve(_make_ledger(), _make_request())
        assert d1.ok and d1.ledger is not None
        d2 = evaluate_and_reserve(
            d1.ledger,
            _make_request(
                reservation_id="res-2",
                claim_id="claim-other",
                owner_id="disp-b",
                footprint=("orchestune/other.py",),
            ),
        )
        assert not d2.ok
        assert d2.status is GlobalReservationOpStatus.ISSUE_ALREADY_RESERVED

    def test_footprint_conflict_and_empty_repository_reservation(self) -> None:
        d1 = evaluate_and_reserve(
            _make_ledger(),
            _make_request(footprint=("orchestune/shared.py",)),
        )
        assert d1.ok and d1.ledger is not None
        d2 = evaluate_and_reserve(
            d1.ledger,
            _make_request(
                reservation_id="res-2",
                issue_number=102,
                claim_id="claim-102",
                footprint=("orchestune/shared.py",),
            ),
        )
        assert not d2.ok
        assert d2.status is GlobalReservationOpStatus.FOOTPRINT_CONFLICT

        d_repo = evaluate_and_reserve(
            d1.ledger,
            _make_request(
                reservation_id="res-repo",
                issue_number=103,
                claim_id="claim-103",
                footprint=(),
            ),
        )
        assert not d_repo.ok
        assert d_repo.status is GlobalReservationOpStatus.FOOTPRINT_CONFLICT

    def test_participation_and_generation_guards(self) -> None:
        ledger = _make_ledger(
            eligible_parents=(
                ParentParticipation(parent_issue_number=100, claimable=True),
                ParentParticipation(
                    parent_issue_number=200, claimable=False, required_owner="disp-a"
                ),
                ParentParticipation(
                    parent_issue_number=300, claimable=True, required_owner="disp-z"
                ),
            )
        )
        assert (
            evaluate_and_reserve(ledger, _make_request(parent_issue_number=999)).status
            is GlobalReservationOpStatus.PARTICIPATION_DENIED
        )
        assert (
            evaluate_and_reserve(ledger, _make_request(parent_issue_number=200)).status
            is GlobalReservationOpStatus.PARTICIPATION_DENIED
        )
        assert (
            evaluate_and_reserve(
                ledger, _make_request(parent_issue_number=300, parent_owner="disp-a")
            ).status
            is GlobalReservationOpStatus.PARTICIPATION_DENIED
        )
        assert (
            evaluate_and_reserve(
                ledger, _make_request(expected_participation_generation=99)
            ).status
            is GlobalReservationOpStatus.GENERATION_MISMATCH
        )
        assert (
            evaluate_and_reserve(
                ledger, _make_request(expected_queue_ownership_generation=99)
            ).status
            is GlobalReservationOpStatus.GENERATION_MISMATCH
        )
        assert (
            evaluate_and_reserve(
                ledger, _make_request(expected_config_generation=99)
            ).status
            is GlobalReservationOpStatus.GENERATION_MISMATCH
        )
        assert (
            evaluate_and_reserve(
                ledger, _make_request(expected_protocol_generation=99)
            ).status
            is GlobalReservationOpStatus.GENERATION_MISMATCH
        )

    def test_local_limit_expansion_is_rejected(self) -> None:
        ledger = _make_ledger(max_concurrent=2, max_active_epics=2)
        d1 = evaluate_and_reserve(ledger, _make_request(local_max_concurrent=3))
        assert not d1.ok
        assert d1.status is GlobalReservationOpStatus.LOCAL_LIMIT_EXCEEDS_SHARED
        d2 = evaluate_and_reserve(ledger, _make_request(local_max_active_epics=3))
        assert not d2.ok
        assert d2.status is GlobalReservationOpStatus.LOCAL_LIMIT_EXCEEDS_SHARED

    def test_launch_window_limit_counts_pending_launched_unknown_and_ignores_cancelled(
        self,
    ) -> None:
        old_ts = (NOW_DT - timedelta(seconds=4000)).isoformat()
        recent_ts = (NOW_DT - timedelta(seconds=100)).isoformat()
        history = (
            LaunchHistoryEntry(
                reservation_id="old",
                issue_number=1,
                reservation_generation=1,
                recorded_at=old_ts,
                status=LaunchStatus.LAUNCHED,
                launched_at=old_ts,
            ),
            LaunchHistoryEntry(
                reservation_id="r-cancelled",
                issue_number=2,
                reservation_generation=1,
                recorded_at=recent_ts,
                status=LaunchStatus.CANCELLED_BEFORE_LAUNCH,
                cancellation_confirmed_by="disp-a",
            ),
            LaunchHistoryEntry(
                reservation_id="r-unknown",
                issue_number=3,
                reservation_generation=1,
                recorded_at=recent_ts,
                status=LaunchStatus.UNKNOWN,
            ),
        )
        ledger = _make_ledger(max_launches_per_window=1, launch_history=history)
        assert count_window_launches(ledger, now=NOW_DT) == 1
        d1 = evaluate_and_reserve(ledger, _make_request())
        assert not d1.ok
        assert (
            d1.status is GlobalReservationOpStatus.LAUNCH_LIMIT_EXCEEDS
            if False
            else d1.status is GlobalReservationOpStatus.LAUNCH_LIMIT_EXCEEDED
        )

    def test_reconcile_before_launch_holds_slot_if_conditions_drifted(self) -> None:
        d1 = evaluate_and_reserve(_make_ledger(), _make_request())
        assert d1.ok and d1.ledger is not None
        drifted = apply_config_update(
            d1.ledger,
            max_concurrent=2,
            updated_at=NOW,
            participation_generation=2,
        )
        check = reconcile_before_launch(
            drifted,
            reservation_id="res-1",
            owner_id="disp-a",
            claim_id="claim-101",
            attempt_id="att-1",
            expected_reservation_generation=1,
            parent_owner="disp-a",
            checked_at=NOW,
        )
        assert not check.ok
        assert check.status is GlobalReservationOpStatus.RECONCILING_REQUIRED
        assert check.ledger is not None
        rec = check.ledger.reservations[0]
        assert rec.state is ReservationState.RECONCILING
        assert rec.state.consumes_slot is True
        assert check.ledger.available_slots == 1

    def test_dedup_requires_exact_identity_and_known_outcome(self) -> None:
        d1 = evaluate_and_reserve(_make_ledger(), _make_request())
        assert d1.ok and d1.ledger is not None
        rec = d1.ledger.reservations[0]
        assert reservations_match_identity(
            rec,
            issue_number=101,
            claim_id="claim-101",
            owner_id="disp-a",
            attempt_id="att-1",
            reservation_generation=1,
        )
        assert not reservations_match_identity(
            rec,
            issue_number=101,
            claim_id="claim-101",
            owner_id="disp-other",
            attempt_id="att-1",
            reservation_generation=1,
        )
        assert not reservations_match_identity(
            rec,
            issue_number=101,
            claim_id="claim-101",
            owner_id="disp-a",
            attempt_id="att-1",
            reservation_generation=2,
        )
        unknown_rec = GlobalReservationRecord(
            reservation_id=rec.reservation_id,
            issue_number=rec.issue_number,
            parent_issue_number=rec.parent_issue_number,
            claim_id=rec.claim_id,
            attempt_id=rec.attempt_id,
            owner_id=rec.owner_id,
            owner_kind=rec.owner_kind,
            worker_id=rec.worker_id,
            reservation_generation=rec.reservation_generation,
            participation_generation=rec.participation_generation,
            queue_ownership_generation=rec.queue_ownership_generation,
            config_generation=rec.config_generation,
            footprint=rec.footprint,
            state=rec.state,
            acquisition_outcome=AcquisitionOutcome.UNKNOWN,
            updated_at=rec.updated_at,
        )
        assert not reservations_match_identity(
            unknown_rec,
            issue_number=101,
            claim_id="claim-101",
            owner_id="disp-a",
            attempt_id="att-1",
            reservation_generation=1,
        )

    def test_lowering_max_concurrent_blocks_new_without_stopping_active(self) -> None:
        d1 = evaluate_and_reserve(
            _make_ledger(max_concurrent=2),
            _make_request(
                reservation_id="res-1",
                issue_number=101,
                claim_id="c-101",
                footprint=("orchestune/a.py",),
            ),
        )
        assert d1.ok and d1.ledger is not None
        d2 = evaluate_and_reserve(
            d1.ledger,
            _make_request(
                reservation_id="res-2",
                issue_number=102,
                claim_id="c-102",
                footprint=("orchestune/b.py",),
            ),
        )
        assert d2.ok and d2.ledger is not None
        lowered = apply_config_update(d2.ledger, max_concurrent=1, updated_at=NOW)
        assert lowered.max_concurrent == 2
        assert lowered.pending_max_concurrent == 1
        assert lowered.effective_max_concurrent == 1
        assert lowered.config_generation == d2.ledger.config_generation + 1
        assert len(lowered.active_reservations) == 2
        assert lowered.available_slots == 0

        # Cannot promote yet while 2 are active.
        assert (
            promote_pending_limit(lowered, updated_at=NOW).pending_max_concurrent == 1
        )

        # New acquisition is blocked against the lowered effective limit.
        d3 = evaluate_and_reserve(
            lowered,
            _make_request(
                reservation_id="res-3",
                issue_number=103,
                claim_id="c-103",
                footprint=("orchestune/c.py",),
                expected_config_generation=lowered.config_generation,
            ),
        )
        assert not d3.ok
        assert d3.status is GlobalReservationOpStatus.NO_SLOT_AVAILABLE

        # Safely release one -> active drops to 1 -> pending limit promotes cleanly.
        rel = release_reservation(
            lowered,
            reservation_id="res-1",
            owner_id="disp-a",
            claim_id="c-101",
            attempt_id="att-1",
            expected_reservation_generation=1,
            confirmation=ReleaseConfirmation(
                confirmed_by="disp-a",
                confirmed_at=NOW,
                reason="completed",
                reservation_generation=1,
            ),
        )
        assert rel.ok and rel.ledger is not None
        promoted = promote_pending_limit(rel.ledger, updated_at=NOW)
        assert promoted.max_concurrent == 1
        assert promoted.pending_max_concurrent is None

    def test_state_transitions_and_release_require_matching_owner_and_generation(
        self,
    ) -> None:
        d1 = evaluate_and_reserve(_make_ledger(), _make_request())
        assert d1.ok and d1.ledger is not None
        s = advance_reservation_state(
            d1.ledger,
            reservation_id="res-1",
            owner_id="disp-a",
            claim_id="claim-101",
            attempt_id="att-1",
            expected_reservation_generation=1,
            new_state=ReservationState.STARTING,
            updated_at=NOW,
        )
        assert s.ok and s.ledger is not None
        r = advance_reservation_state(
            s.ledger,
            reservation_id="res-1",
            owner_id="disp-a",
            claim_id="claim-101",
            attempt_id="att-1",
            expected_reservation_generation=2,
            new_state=ReservationState.RUNNING,
            updated_at=NOW,
        )
        assert r.ok and r.ledger is not None
        bad_owner = release_reservation(
            r.ledger,
            reservation_id="res-1",
            owner_id="disp-other",
            claim_id="claim-101",
            attempt_id="att-1",
            expected_reservation_generation=3,
            confirmation=ReleaseConfirmation(
                confirmed_by="disp-other",
                confirmed_at=NOW,
                reason="oops",
                reservation_generation=3,
            ),
        )
        assert not bad_owner.ok
        assert bad_owner.status is GlobalReservationOpStatus.OWNER_MISMATCH
        stale_gen = release_reservation(
            r.ledger,
            reservation_id="res-1",
            owner_id="disp-a",
            claim_id="claim-101",
            attempt_id="att-1",
            expected_reservation_generation=1,
            confirmation=ReleaseConfirmation(
                confirmed_by="disp-a",
                confirmed_at=NOW,
                reason="stale",
                reservation_generation=1,
            ),
        )
        assert not stale_gen.ok
        assert stale_gen.status is GlobalReservationOpStatus.GENERATION_MISMATCH

    def test_duplicate_reservation_id_rejected_active_and_released(self) -> None:
        d1 = evaluate_and_reserve(
            _make_ledger(max_concurrent=2),
            _make_request(
                reservation_id="res-dup",
                issue_number=101,
                claim_id="claim-101",
                footprint=("orchestune/a.py",),
            ),
        )
        assert d1.ok and d1.ledger is not None

        dup_active = evaluate_and_reserve(
            d1.ledger,
            _make_request(
                reservation_id="res-dup",
                issue_number=102,
                claim_id="claim-102",
                owner_id="disp-b",
                footprint=("orchestune/b.py",),
            ),
        )
        assert not dup_active.ok
        assert dup_active.status is GlobalReservationOpStatus.DENIED

        rel = release_reservation(
            d1.ledger,
            reservation_id="res-dup",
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

        dup_released = evaluate_and_reserve(
            rel.ledger,
            _make_request(
                reservation_id="res-dup",
                issue_number=103,
                claim_id="claim-103",
                owner_id="disp-c",
                footprint=("orchestune/c.py",),
            ),
        )
        assert not dup_released.ok
        assert dup_released.status is GlobalReservationOpStatus.DENIED

    def test_ledger_rejects_duplicate_reservation_ids(self) -> None:
        d1 = evaluate_and_reserve(_make_ledger(), _make_request(reservation_id="res-1"))
        assert d1.ok and d1.ledger is not None
        rec = d1.ledger.reservations[0]
        with pytest.raises(ValueError, match="duplicate reservation_id"):
            _make_ledger(reservations=(rec, rec))

    def test_released_reservation_rejected_by_reconcile_release_and_dedup(self) -> None:
        d1 = evaluate_and_reserve(_make_ledger(), _make_request())
        assert d1.ok and d1.ledger is not None
        rel = release_reservation(
            d1.ledger,
            reservation_id="res-1",
            owner_id="disp-a",
            claim_id="claim-101",
            attempt_id="att-1",
            expected_reservation_generation=1,
            confirmation=ReleaseConfirmation(
                confirmed_by="disp-a",
                confirmed_at=NOW,
                reason="completed",
                reservation_generation=1,
            ),
        )
        assert rel.ok and rel.ledger is not None
        assert rel.reservation is not None
        released_gen = rel.reservation.reservation_generation

        # Unchanged generations: must NOT authorize prelaunch validation.
        chk_same = reconcile_before_launch(
            rel.ledger,
            reservation_id="res-1",
            owner_id="disp-a",
            claim_id="claim-101",
            attempt_id="att-1",
            expected_reservation_generation=released_gen,
            parent_owner="disp-a",
            checked_at=NOW,
        )
        assert not chk_same.ok
        assert chk_same.status is GlobalReservationOpStatus.DENIED

        # Drifted config: must NOT resurrect RELEASED back to RECONCILING.
        drifted = apply_config_update(
            rel.ledger,
            max_concurrent=2,
            updated_at=NOW,
            participation_generation=2,
        )
        chk_drift = reconcile_before_launch(
            drifted,
            reservation_id="res-1",
            owner_id="disp-a",
            claim_id="claim-101",
            attempt_id="att-1",
            expected_reservation_generation=released_gen,
            parent_owner="disp-a",
            checked_at=NOW,
        )
        assert not chk_drift.ok
        assert chk_drift.status is GlobalReservationOpStatus.DENIED
        assert chk_drift.ledger is None

        # Same-class: re-releasing an already RELEASED reservation is denied.
        re_release = release_reservation(
            rel.ledger,
            reservation_id="res-1",
            owner_id="disp-a",
            claim_id="claim-101",
            attempt_id="att-1",
            expected_reservation_generation=released_gen,
            confirmation=ReleaseConfirmation(
                confirmed_by="disp-a",
                confirmed_at=NOW,
                reason="second release",
                reservation_generation=released_gen,
            ),
        )
        assert not re_release.ok
        assert re_release.status is GlobalReservationOpStatus.DENIED

        # Same-class: deduplication must not match a RELEASED record.
        assert not reservations_match_identity(
            rel.reservation,
            issue_number=101,
            claim_id="claim-101",
            owner_id="disp-a",
            attempt_id="att-1",
            reservation_generation=released_gen,
        )

    def test_reconciling_and_unknown_outcome_blocked_at_prelaunch_gate(self) -> None:
        d1 = evaluate_and_reserve(_make_ledger(), _make_request())
        assert d1.ok and d1.ledger is not None
        held = advance_reservation_state(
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
        assert held.ok and held.ledger is not None
        assert held.reservation is not None
        gen = held.reservation.reservation_generation

        chk = reconcile_before_launch(
            held.ledger,
            reservation_id="res-1",
            owner_id="disp-a",
            claim_id="claim-101",
            attempt_id="att-1",
            expected_reservation_generation=gen,
            parent_owner="disp-a",
            checked_at=NOW,
        )
        assert not chk.ok
        assert chk.status is GlobalReservationOpStatus.RECONCILING_REQUIRED
        assert chk.ledger is None

        # Same-class: unconfirmed acquisition_outcome is also blocked at prelaunch.
        orig = d1.ledger.reservations[0]
        unknown_rec = GlobalReservationRecord(
            reservation_id=orig.reservation_id,
            issue_number=orig.issue_number,
            parent_issue_number=orig.parent_issue_number,
            claim_id=orig.claim_id,
            attempt_id=orig.attempt_id,
            owner_id=orig.owner_id,
            owner_kind=orig.owner_kind,
            worker_id=orig.worker_id,
            reservation_generation=orig.reservation_generation,
            participation_generation=orig.participation_generation,
            queue_ownership_generation=orig.queue_ownership_generation,
            config_generation=orig.config_generation,
            footprint=orig.footprint,
            state=ReservationState.RESERVED,
            acquisition_outcome=AcquisitionOutcome.UNKNOWN,
            updated_at=orig.updated_at,
        )
        unknown_ledger = _make_ledger(reservations=(unknown_rec,))
        chk_unknown = reconcile_before_launch(
            unknown_ledger,
            reservation_id="res-1",
            owner_id="disp-a",
            claim_id="claim-101",
            attempt_id="att-1",
            expected_reservation_generation=1,
            parent_owner="disp-a",
            checked_at=NOW,
        )
        assert not chk_unknown.ok
        assert chk_unknown.status is GlobalReservationOpStatus.RECONCILING_REQUIRED

    @pytest.mark.parametrize(
        "field", ["eligible_parents", "reservations", "launch_history"]
    )
    @pytest.mark.parametrize("bad_value", [{}, "", "abc", 123, None])
    def test_from_json_rejects_non_array_ledger_collections(
        self, field: str, bad_value: object
    ) -> None:
        import json

        payload = _make_ledger().to_json_dict()
        payload[field] = bad_value
        with pytest.raises(ValueError, match="JSON array"):
            GlobalReservationLedger.from_json_text(json.dumps(payload))

    def test_from_json_rejects_non_object_release_confirmation(self) -> None:
        import json

        d1 = evaluate_and_reserve(_make_ledger(), _make_request())
        assert d1.ok and d1.ledger is not None
        payload = d1.ledger.to_json_dict()
        payload["reservations"][0]["release_confirmation"] = []
        with pytest.raises(ValueError, match="release_confirmation"):
            GlobalReservationLedger.from_json_text(json.dumps(payload))

    @pytest.mark.parametrize("hold_mode", ["migrating", "unknown"])
    def test_hold_mode_blocks_acquisition_and_holds_prelaunch(
        self, hold_mode: str
    ) -> None:
        held_ledger = _make_ledger(mode=hold_mode)
        acq = evaluate_and_reserve(held_ledger, _make_request())
        assert not acq.ok
        assert acq.status is GlobalReservationOpStatus.DENIED

        # Same-class: pre-existing reservation is held if mode becomes migrating/unknown.
        d1 = evaluate_and_reserve(_make_ledger(mode="parallel"), _make_request())
        assert d1.ok and d1.ledger is not None
        switched = apply_config_update(d1.ledger, updated_at=NOW, mode=hold_mode)
        chk = reconcile_before_launch(
            switched,
            reservation_id="res-1",
            owner_id="disp-a",
            claim_id="claim-101",
            attempt_id="att-1",
            expected_reservation_generation=1,
            parent_owner="disp-a",
            checked_at=NOW,
        )
        assert not chk.ok
        assert chk.status is GlobalReservationOpStatus.RECONCILING_REQUIRED
        assert chk.reservation is not None
        assert chk.reservation.state is ReservationState.RECONCILING

    def test_active_parent_limit_enforced_while_allowing_same_parent(self) -> None:
        ledger = _make_ledger(max_active_epics=1, max_concurrent=2)
        d1 = evaluate_and_reserve(
            ledger,
            _make_request(
                reservation_id="res-p1-1",
                issue_number=101,
                parent_issue_number=100,
                claim_id="c-101",
                footprint=("orchestune/a.py",),
                local_max_active_epics=1,
            ),
        )
        assert d1.ok and d1.ledger is not None

        # Different parent must be rejected when max_active_epics=1 is reached.
        d_other = evaluate_and_reserve(
            d1.ledger,
            _make_request(
                reservation_id="res-p2-1",
                issue_number=201,
                parent_issue_number=200,
                claim_id="c-201",
                parent_owner="disp-a",
                footprint=("orchestune/b.py",),
                local_max_active_epics=1,
            ),
        )
        assert not d_other.ok
        assert d_other.status is GlobalReservationOpStatus.NO_SLOT_AVAILABLE

        # Additional Worker for the already-active parent is still allowed.
        d_same = evaluate_and_reserve(
            d1.ledger,
            _make_request(
                reservation_id="res-p1-2",
                issue_number=102,
                parent_issue_number=100,
                claim_id="c-102",
                footprint=("orchestune/c.py",),
                local_max_active_epics=1,
            ),
        )
        assert d_same.ok and d_same.ledger is not None

    def test_transition_to_running_updates_launch_history_atomically(self) -> None:
        ledger = _make_ledger(
            max_concurrent=2, max_launches_per_window=1, window_seconds=60
        )
        d1 = evaluate_and_reserve(ledger, _make_request(requested_at=NOW))
        assert d1.ok and d1.ledger is not None
        later_dt = NOW_DT + timedelta(seconds=120)
        later_ts = later_dt.isoformat()

        running = advance_reservation_state(
            d1.ledger,
            reservation_id="res-1",
            owner_id="disp-a",
            claim_id="claim-101",
            attempt_id="att-1",
            expected_reservation_generation=1,
            new_state=ReservationState.RUNNING,
            updated_at=later_ts,
        )
        assert running.ok and running.ledger is not None
        entry = running.ledger.launch_history[0]
        assert entry.status is LaunchStatus.LAUNCHED
        assert entry.launched_at == later_ts
        assert count_window_launches(running.ledger, now=later_dt) == 1

        # Releasing a RUNNING (LAUNCHED) reservation with cancel_unlaunched=True
        # must NOT refund the launch count.
        rel = release_reservation(
            running.ledger,
            reservation_id="res-1",
            owner_id="disp-a",
            claim_id="claim-101",
            attempt_id="att-1",
            expected_reservation_generation=2,
            confirmation=ReleaseConfirmation(
                confirmed_by="disp-a",
                confirmed_at=later_ts,
                reason="done",
                reservation_generation=2,
            ),
            cancel_unlaunched=True,
        )
        assert rel.ok and rel.ledger is not None
        assert rel.ledger.launch_history[0].status is LaunchStatus.LAUNCHED

        # Same-class: transitioning PENDING -> RECONCILING marks launch UNKNOWN.
        d2 = evaluate_and_reserve(
            _make_ledger(max_launches_per_window=1), _make_request()
        )
        assert d2.ok and d2.ledger is not None
        rec = advance_reservation_state(
            d2.ledger,
            reservation_id="res-1",
            owner_id="disp-a",
            claim_id="claim-101",
            attempt_id="att-1",
            expected_reservation_generation=1,
            new_state=ReservationState.RECONCILING,
            updated_at=later_ts,
            reconcile_reason="launch outcome unknown",
        )
        assert rec.ok and rec.ledger is not None
        assert rec.ledger.launch_history[0].status is LaunchStatus.UNKNOWN

    def test_pending_and_unconfirmed_launches_stay_charged_past_window(self) -> None:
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
