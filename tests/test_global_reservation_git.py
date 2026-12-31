"""Real-Git integration tests for C7-M1 global Worker reservation CAS store."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from orchestune.claim.global_reservation import (
    acquire_global_reservation,
    initialize_global_ledger,
    read_global_ledger,
    reconcile_global_reservation_before_launch,
    release_global_reservation,
    transition_global_reservation,
)
from orchestune.claim.global_reservation_contracts import (
    GLOBAL_LEDGER_BLOB_FILENAME,
    GlobalReservationLedger,
    GlobalReservationOpStatus,
    ReleaseConfirmation,
    ReservationIdentity,
    ReservationState,
    global_ledger_ref_for_target,
)
from orchestune.infra.git_cli import create_orphan_blob_commit, push_remote_ref_cas
from tests.test_global_reservation import (
    NOW,
    TARGET,
    _init_bare_and_clones,
    _make_ledger,
    _make_request,
)


@pytest.mark.integration
class TestGlobalReservationGitCAS:
    def test_initialize_acquire_transition_release_round_trip(
        self, tmp_path: Path
    ) -> None:
        _, clones = _init_bare_and_clones(tmp_path, count=2)
        c1, c2 = clones
        init = initialize_global_ledger(c1, _make_ledger(max_concurrent=2))
        assert init.status is GlobalReservationOpStatus.ACQUIRED

        dup_init = initialize_global_ledger(c2, _make_ledger(max_concurrent=3))
        assert dup_init.status is GlobalReservationOpStatus.CONFLICT

        acq = acquire_global_reservation(c1, TARGET, _make_request())
        assert acq.status is GlobalReservationOpStatus.ACQUIRED
        assert acq.reservation is not None

        ident = ReservationIdentity(
            reservation_id="res-1",
            owner_id="disp-a",
            claim_id="claim-101",
            attempt_id="att-1",
            expected_reservation_generation=1,
        )
        chk = reconcile_global_reservation_before_launch(
            c2,
            TARGET,
            ident,
            parent_owner="disp-a",
            checked_at=NOW,
        )
        assert chk.status is GlobalReservationOpStatus.UPDATED

        started = transition_global_reservation(
            c1,
            TARGET,
            ident,
            new_state=ReservationState.RUNNING,
            updated_at=NOW,
        )
        assert started.status is GlobalReservationOpStatus.UPDATED
        assert started.reservation is not None
        gen = started.reservation.reservation_generation

        rel = release_global_reservation(
            c1,
            TARGET,
            ReservationIdentity(
                reservation_id="res-1",
                owner_id="disp-a",
                claim_id="claim-101",
                attempt_id="att-1",
                expected_reservation_generation=gen,
            ),
            confirmation=ReleaseConfirmation(
                confirmed_by="disp-a",
                confirmed_at=NOW,
                reason="done",
                reservation_generation=gen,
            ),
        )
        assert rel.status is GlobalReservationOpStatus.RELEASED
        final = read_global_ledger(c2, TARGET)
        assert final.ledger is not None
        assert final.ledger.available_slots == 2

    def test_concurrent_last_slot_allows_exactly_one_winner(
        self, tmp_path: Path
    ) -> None:
        _, clones = _init_bare_and_clones(tmp_path, count=2)
        init = initialize_global_ledger(clones[0], _make_ledger(max_concurrent=1))
        assert init.status is GlobalReservationOpStatus.ACQUIRED
        barrier = Barrier(2)

        def _race(idx: int) -> GlobalReservationOpStatus:
            barrier.wait()
            res = acquire_global_reservation(
                clones[idx],
                TARGET,
                _make_request(
                    reservation_id=f"res-{idx}",
                    issue_number=101 + idx,
                    claim_id=f"claim-{idx}",
                    owner_id=f"disp-{idx}",
                    footprint=(f"orchestune/file-{idx}.py",),
                    local_max_concurrent=1,
                ),
                max_retries=1,
            )
            return res.status

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(_race, (0, 1)))
        assert statuses.count(GlobalReservationOpStatus.ACQUIRED) == 1
        final = read_global_ledger(clones[0], TARGET)
        assert final.ledger is not None
        assert len(final.ledger.active_reservations) == 1

    def test_concurrent_same_issue_allows_exactly_one_winner(
        self, tmp_path: Path
    ) -> None:
        _, clones = _init_bare_and_clones(tmp_path, count=2)
        init = initialize_global_ledger(clones[0], _make_ledger(max_concurrent=2))
        assert init.status is GlobalReservationOpStatus.ACQUIRED
        barrier = Barrier(2)

        def _race(idx: int) -> GlobalReservationOpStatus:
            barrier.wait()
            res = acquire_global_reservation(
                clones[idx],
                TARGET,
                _make_request(
                    reservation_id=f"res-{idx}",
                    issue_number=101,
                    claim_id=f"claim-{idx}",
                    owner_id=f"disp-{idx}",
                    footprint=(f"orchestune/file-{idx}.py",),
                ),
                max_retries=1,
            )
            return res.status

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(_race, (0, 1)))
        assert statuses.count(GlobalReservationOpStatus.ACQUIRED) == 1
        final = read_global_ledger(clones[0], TARGET)
        assert final.ledger is not None
        assert len(final.ledger.active_reservations) == 1

    def test_missing_or_corrupt_ledger_fails_closed(self, tmp_path: Path) -> None:
        _, clones = _init_bare_and_clones(tmp_path, count=1)
        absent = read_global_ledger(clones[0], TARGET)
        assert absent.status is GlobalReservationOpStatus.ALREADY_ABSENT
        assert absent.ledger is None
        acq = acquire_global_reservation(clones[0], TARGET, _make_request())
        assert acq.status is GlobalReservationOpStatus.ALREADY_ABSENT

        ref = global_ledger_ref_for_target(TARGET)
        bad_sha = create_orphan_blob_commit(
            clones[0],
            filename=GLOBAL_LEDGER_BLOB_FILENAME,
            content="{corrupt-json",
            message="corrupt ledger",
        )
        push_status, _ = push_remote_ref_cas(
            clones[0], ref=ref, commit_sha=bad_sha, expected_sha=None
        )
        assert push_status == "ok"
        corrupt = read_global_ledger(clones[0], TARGET)
        assert corrupt.status is GlobalReservationOpStatus.FAILED
        assert corrupt.ledger is None
        acq_corrupt = acquire_global_reservation(clones[0], TARGET, _make_request())
        assert acq_corrupt.status is GlobalReservationOpStatus.FAILED

        import json

        nested_payload = _make_ledger().to_json_dict()
        nested_payload["eligible_parents"] = [{}]
        nested_sha = create_orphan_blob_commit(
            clones[0],
            filename=GLOBAL_LEDGER_BLOB_FILENAME,
            content=json.dumps(nested_payload),
            message="malformed nested parent",
        )
        push_nested, _ = push_remote_ref_cas(
            clones[0], ref=ref, commit_sha=nested_sha, expected_sha=bad_sha
        )
        assert push_nested == "ok"
        nested_read = read_global_ledger(clones[0], TARGET)
        assert nested_read.status is GlobalReservationOpStatus.FAILED
        assert nested_read.ledger is None
        nested_acq = acquire_global_reservation(clones[0], TARGET, _make_request())
        assert nested_acq.status is GlobalReservationOpStatus.FAILED

    @pytest.mark.parametrize(
        "field", ["eligible_parents", "reservations", "launch_history"]
    )
    def test_from_json_normalizes_missing_nested_keys_to_value_error(
        self, field: str
    ) -> None:
        payload = _make_ledger().to_json_dict()
        payload[field] = [{}]
        with pytest.raises(ValueError, match="invalid global ledger payload"):
            GlobalReservationLedger.from_json_text(json.dumps(payload))
