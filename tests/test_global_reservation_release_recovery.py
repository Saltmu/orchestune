"""Regression tests for global reservation release recovery (#2674)."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from orchestune.claim.global_reservation import (
    initialize_global_ledger,
    read_global_ledger,
)
from orchestune.claim.global_reservation_contracts import (
    GlobalReservationOpStatus,
)
from orchestune.claim.global_reservation_routes import ClaimRoute
from orchestune.claim.global_reservation_wiring import (
    GLOBAL_RESERVATION_TARGET_ENV,
    RouteAdmissionInput,
    admit_route_if_enabled,
)
from orchestune.claim.lease_contracts import (
    LEASE_SCHEMA_VERSION,
    RemoteLeaseEntry,
    RemoteLeaseRecord,
)
from tests.test_global_reservation_wiring import (
    _NOW,
    _TARGET,
    _empty_ledger,
    _make_git_repo_with_origin,
)


def _make_expired_in_progress_entry(
    issue_number: int, claim_id: str, worker_id: str
) -> RemoteLeaseEntry:
    now_dt = datetime.now(UTC)
    return RemoteLeaseEntry(
        ref=f"refs/orchestune/leases/{issue_number}",
        commit_sha="deadbeef",
        record=RemoteLeaseRecord(
            schema_version=LEASE_SCHEMA_VERSION,
            issue_number=issue_number,
            parent_issue_number=2542,
            owner_kind="interactive",
            claim_id=claim_id,
            worker_id=worker_id,
            footprint=(f"src/file_{issue_number}.py",),
            shared_contract=None,
            acquired_at=(now_dt - timedelta(hours=2))
            .isoformat()
            .replace("+00:00", "Z"),
            expires_at=(now_dt - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
        ),
    )


@pytest.mark.integration
def test_complete_persists_pending_global_release_on_cas_failure_before_lease_delete(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """PR #2673 finding 1: persist global release obligation before deleting remote lease."""
    from orchestune.claim import global_reservation_wiring as wiring_mod
    from orchestune.claim import next_selector
    from orchestune.claim.lease_contracts import LeaseOperationResult
    from orchestune.dispatch.gc.remote_leases import (
        load_pending_lease_recoveries,
        reconcile_pending_lease_recoveries,
    )

    repo = _make_git_repo_with_origin(tmp_path)
    initialize_global_ledger(repo, _empty_ledger(max_concurrent=1))
    monkeypatch.setenv(
        GLOBAL_RESERVATION_TARGET_ENV, f"{_TARGET.repository}:{_TARGET.target_ref}"
    )
    admit = admit_route_if_enabled(
        repo,
        RouteAdmissionInput(
            route=ClaimRoute.DIRECT_ISSUE,
            issue_number=980,
            parent_issue_number=2542,
            claim_id="claim-complete-980",
            attempt_id="claim-complete-980",
            owner_id="w-980",
            owner_kind="interactive",
            worker_id="w-980",
            footprint=("src/980.py",),
            requested_at=_NOW,
        ),
    )
    assert admit is not None and admit.ok

    events: list[str] = []

    def _fail_cas(*_args: object, **_kwargs: object) -> object:
        from orchestune.claim.global_reservation import GlobalLedgerOperationResult

        events.append("global_release_attempt")
        return GlobalLedgerOperationResult(
            status=GlobalReservationOpStatus.CONFLICT,
            ref=_TARGET.target_ref,
            ledger=None,
            reservation=None,
            detail="cas conflict",
        )

    def _delete_remote_lease(*_args: object, **_kwargs: object) -> LeaseOperationResult:
        pending_now = load_pending_lease_recoveries(repo)
        assert (
            980 in pending_now
        ), "obligation must be persisted before remote lease delete"
        events.append("remote_lease_deleted")
        return LeaseOperationResult(
            status=next_selector.LeaseOpStatus.RELEASED,
            ref="refs/orchestune/leases/980",
        )

    monkeypatch.setattr(wiring_mod, "release_global_reservation", _fail_cas)
    monkeypatch.setattr(next_selector, "release_remote_lease", _delete_remote_lease)

    next_selector.release_lease_on_complete(
        repo, issue_number=980, claim_id="claim-complete-980"
    )
    assert events == ["global_release_attempt", "remote_lease_deleted"]

    pending = load_pending_lease_recoveries(repo)
    assert 980 in pending
    assert pending[980]["phase"] == "global_release"
    identity = pending[980].get("reservation_identity")
    assert isinstance(identity, dict)
    assert identity["claim_id"] == "claim-complete-980"
    assert identity["owner_id"] == "w-980"
    assert identity["reservation_id"] == admit.reservation.reservation_id  # type: ignore[union-attr]
    assert (
        identity["expected_reservation_generation"]
        >= admit.reservation.reservation_generation  # type: ignore[union-attr]
    )

    monkeypatch.undo()
    monkeypatch.setenv(
        GLOBAL_RESERVATION_TARGET_ENV, f"{_TARGET.repository}:{_TARGET.target_ref}"
    )
    reconciled = reconcile_pending_lease_recoveries(
        repo, MagicMock(), (), apply=True, active_issue_numbers=set()
    )
    assert any(r["action"] == "global_reservation_released" for r in reconciled)
    assert 980 not in load_pending_lease_recoveries(repo)
    ledger = read_global_ledger(repo, _TARGET).ledger
    assert ledger is not None
    assert len(ledger.active_reservations) == 0


@pytest.mark.integration
def test_complete_persists_pending_global_release_on_read_failure_and_recovers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """PR #2673 finding 1: ledger read failure during complete must persist retry obligation."""
    from orchestune.claim import global_reservation_wiring as wiring_mod
    from orchestune.claim import next_selector
    from orchestune.claim.global_reservation import GlobalLedgerOperationResult
    from orchestune.dispatch.gc.remote_leases import (
        load_pending_lease_recoveries,
        reconcile_pending_lease_recoveries,
    )

    repo = _make_git_repo_with_origin(tmp_path)
    initialize_global_ledger(repo, _empty_ledger(max_concurrent=1))
    monkeypatch.setenv(
        GLOBAL_RESERVATION_TARGET_ENV, f"{_TARGET.repository}:{_TARGET.target_ref}"
    )
    admit = admit_route_if_enabled(
        repo,
        RouteAdmissionInput(
            route=ClaimRoute.DIRECT_ISSUE,
            issue_number=981,
            parent_issue_number=2542,
            claim_id="claim-complete-981",
            attempt_id="claim-complete-981",
            owner_id="w-981",
            owner_kind="interactive",
            worker_id="w-981",
            footprint=("src/981.py",),
            requested_at=_NOW,
        ),
    )
    assert admit is not None and admit.ok

    orig_read = wiring_mod.read_global_ledger
    monkeypatch.setattr(
        wiring_mod,
        "read_global_ledger",
        lambda *_a, **_kw: GlobalLedgerOperationResult(
            status=GlobalReservationOpStatus.FAILED,
            ref=_TARGET.target_ref,
            ledger=None,
            reservation=None,
            detail="transient read failure",
        ),
    )
    next_selector.release_lease_on_complete(
        repo, issue_number=981, claim_id="claim-complete-981"
    )
    pending = load_pending_lease_recoveries(repo)
    assert 981 in pending
    assert pending[981]["phase"] == "global_release"

    monkeypatch.setattr(wiring_mod, "read_global_ledger", orig_read)
    reconciled = reconcile_pending_lease_recoveries(
        repo, MagicMock(), (), apply=True, active_issue_numbers=set()
    )
    assert any(r["action"] == "global_reservation_released" for r in reconciled)
    assert 981 not in load_pending_lease_recoveries(repo)
    ledger = read_global_ledger(repo, _TARGET).ledger
    assert ledger is not None
    assert len(ledger.active_reservations) == 0


@pytest.mark.integration
def test_pending_global_release_preserves_reacquired_different_generation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Old release obligation must never release a re-acquired newer generation."""
    from orchestune.claim.global_reservation import transition_global_reservation
    from orchestune.claim.global_reservation_contracts import (
        ReservationIdentity,
        ReservationState,
    )
    from orchestune.dispatch.gc.remote_leases import (
        load_pending_lease_recoveries,
        reconcile_pending_lease_recoveries,
        record_pending_global_release_obligation,
    )

    repo = _make_git_repo_with_origin(tmp_path)
    initialize_global_ledger(repo, _empty_ledger(max_concurrent=1))
    monkeypatch.setenv(
        GLOBAL_RESERVATION_TARGET_ENV, f"{_TARGET.repository}:{_TARGET.target_ref}"
    )
    admit = admit_route_if_enabled(
        repo,
        RouteAdmissionInput(
            route=ClaimRoute.DIRECT_ISSUE,
            issue_number=982,
            parent_issue_number=2542,
            claim_id="claim-gen-982",
            attempt_id="claim-gen-982",
            owner_id="w-982",
            owner_kind="interactive",
            worker_id="w-982",
            footprint=("src/982.py",),
            requested_at=_NOW,
        ),
    )
    assert admit is not None and admit.ok and admit.reservation is not None
    old_rec = admit.reservation
    old_identity = {
        "reservation_id": old_rec.reservation_id,
        "owner_id": old_rec.owner_id,
        "claim_id": old_rec.claim_id,
        "attempt_id": old_rec.attempt_id,
        "expected_reservation_generation": old_rec.reservation_generation,
    }
    record_pending_global_release_obligation(
        repo,
        issue_number=982,
        claim_id="claim-gen-982",
        reservation_identity=old_identity,
    )
    # Advance the reservation to a newer generation (simulating re-acquire).
    tr = transition_global_reservation(
        repo,
        _TARGET,
        ReservationIdentity(
            reservation_id=old_rec.reservation_id,
            owner_id=old_rec.owner_id,
            claim_id=old_rec.claim_id,
            attempt_id=old_rec.attempt_id,
            expected_reservation_generation=old_rec.reservation_generation,
        ),
        new_state=ReservationState.RUNNING,
        updated_at=_NOW,
    )
    assert tr.status is GlobalReservationOpStatus.UPDATED and tr.reservation is not None
    assert tr.reservation.reservation_generation > old_rec.reservation_generation

    reconcile_pending_lease_recoveries(
        repo, MagicMock(), (), apply=True, active_issue_numbers=set()
    )
    assert 982 not in load_pending_lease_recoveries(repo)
    ledger = read_global_ledger(repo, _TARGET).ledger
    assert ledger is not None
    assert len(ledger.active_reservations) == 1
    assert (
        ledger.active_reservations[0].reservation_generation
        == tr.reservation.reservation_generation
    )


@pytest.mark.integration
def test_gc_label_failure_then_restart_releases_global_reservation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """PR #2673 finding 2: after label retry succeeds, GC must release global reservation."""
    from orchestune.claim.lease_contracts import LeaseOperationResult
    from orchestune.dispatch.gc.remote_leases import (
        load_pending_lease_recoveries,
        reconcile_pending_lease_recoveries,
    )
    from orchestune.dispatch.phase import gc as gc_mod

    repo = _make_git_repo_with_origin(tmp_path)
    initialize_global_ledger(repo, _empty_ledger(max_concurrent=1))
    monkeypatch.setenv(
        GLOBAL_RESERVATION_TARGET_ENV, f"{_TARGET.repository}:{_TARGET.target_ref}"
    )
    admit = admit_route_if_enabled(
        repo,
        RouteAdmissionInput(
            route=ClaimRoute.DIRECT_ISSUE,
            issue_number=983,
            parent_issue_number=2542,
            claim_id="claim-gc-983",
            attempt_id="claim-gc-983",
            owner_id="w-983",
            owner_kind="interactive",
            worker_id="w-983",
            footprint=("src/983.py",),
            requested_at=_NOW,
        ),
    )
    assert admit is not None and admit.ok
    monkeypatch.setattr(
        gc_mod,
        "release_remote_lease",
        lambda *_a, **_kw: LeaseOperationResult(
            status=gc_mod.LeaseOpStatus.RELEASED,
            ref="refs/orchestune/leases/983",
        ),
    )
    issue = SimpleNamespace(number=983, state="OPEN", labels=("status:in-progress",))
    failing_forge = MagicMock()
    failing_forge.get_issue.return_value = issue
    failing_forge.add_label.side_effect = RuntimeError("transient label failure")

    entry = _make_expired_in_progress_entry(983, "claim-gc-983", "w-983")
    res = gc_mod._process_lease_entry(
        entry, repo, failing_forge, (), datetime.now(UTC), 3600, apply=True
    )
    assert res is not None and res["requeue_action"] == "requeue_failed"
    pending = load_pending_lease_recoveries(repo)
    assert 983 in pending
    assert pending[983]["phase"] == "labels"
    assert isinstance(pending[983].get("reservation_identity"), dict)

    # Simulate restart with working forge.
    working_forge = MagicMock()
    working_forge.get_issue.return_value = issue
    reconcile_pending_lease_recoveries(
        repo, working_forge, (), apply=True, active_issue_numbers=set()
    )
    assert 983 not in load_pending_lease_recoveries(repo)
    ledger = read_global_ledger(repo, _TARGET).ledger
    assert ledger is not None
    assert len(ledger.active_reservations) == 0


@pytest.mark.integration
def test_gc_comment_failure_then_restart_releases_global_reservation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """PR #2673 finding 2: after comment retry succeeds, GC must release global reservation."""
    from orchestune.claim.lease_contracts import LeaseOperationResult
    from orchestune.dispatch.gc.remote_leases import (
        load_pending_lease_recoveries,
        reconcile_pending_lease_recoveries,
    )
    from orchestune.dispatch.phase import gc as gc_mod

    repo = _make_git_repo_with_origin(tmp_path)
    initialize_global_ledger(repo, _empty_ledger(max_concurrent=1))
    monkeypatch.setenv(
        GLOBAL_RESERVATION_TARGET_ENV, f"{_TARGET.repository}:{_TARGET.target_ref}"
    )
    admit = admit_route_if_enabled(
        repo,
        RouteAdmissionInput(
            route=ClaimRoute.DIRECT_ISSUE,
            issue_number=984,
            parent_issue_number=2542,
            claim_id="claim-gc-984",
            attempt_id="claim-gc-984",
            owner_id="w-984",
            owner_kind="interactive",
            worker_id="w-984",
            footprint=("src/984.py",),
            requested_at=_NOW,
        ),
    )
    assert admit is not None and admit.ok
    monkeypatch.setattr(
        gc_mod,
        "release_remote_lease",
        lambda *_a, **_kw: LeaseOperationResult(
            status=gc_mod.LeaseOpStatus.RELEASED,
            ref="refs/orchestune/leases/984",
        ),
    )
    issue = SimpleNamespace(number=984, state="OPEN", labels=("status:in-progress",))
    failing_forge = MagicMock()
    failing_forge.get_issue.return_value = issue
    failing_forge.add_comment.side_effect = RuntimeError("transient comment failure")

    entry = _make_expired_in_progress_entry(984, "claim-gc-984", "w-984")
    res = gc_mod._process_lease_entry(
        entry, repo, failing_forge, (), datetime.now(UTC), 3600, apply=True
    )
    assert res is not None and res["requeue_action"] == "requeue_failed"
    pending = load_pending_lease_recoveries(repo)
    assert 984 in pending
    assert pending[984]["phase"] == "comment"
    assert isinstance(pending[984].get("reservation_identity"), dict)

    working_forge = MagicMock()
    working_forge.get_issue.return_value = issue
    reconcile_pending_lease_recoveries(
        repo, working_forge, (), apply=True, active_issue_numbers=set()
    )
    assert 984 not in load_pending_lease_recoveries(repo)
    ledger = read_global_ledger(repo, _TARGET).ledger
    assert ledger is not None
    assert len(ledger.active_reservations) == 0


def test_pending_lease_recoveries_path_resolves_linked_worktree(tmp_path: Path) -> None:
    """Worktree and primary repo must share the same pending_lease_recoveries.json."""
    from orchestune.dispatch.gc.remote_leases import pending_lease_recoveries_path

    repo = _make_git_repo_with_origin(tmp_path)
    subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "init"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    wt = tmp_path / "linked-wt"
    subprocess.run(
        ["git", "worktree", "add", "-b", "wt-branch", str(wt)],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    assert (
        pending_lease_recoveries_path(wt).resolve()
        == pending_lease_recoveries_path(repo).resolve()
    )


@pytest.mark.integration
def test_pending_global_release_persists_promoted_generation_on_retry_cas_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """PR #2682 Codex P1: persist promoted RUNNING generation if retry release fails."""
    from orchestune.claim import global_reservation_wiring as wiring_mod
    from orchestune.claim.global_reservation import GlobalLedgerOperationResult
    from orchestune.dispatch.gc.remote_leases import (
        load_pending_lease_recoveries,
        reconcile_pending_lease_recoveries,
        record_pending_global_release_obligation,
    )

    repo = _make_git_repo_with_origin(tmp_path)
    initialize_global_ledger(repo, _empty_ledger(max_concurrent=1))
    monkeypatch.setenv(
        GLOBAL_RESERVATION_TARGET_ENV, f"{_TARGET.repository}:{_TARGET.target_ref}"
    )
    admit = admit_route_if_enabled(
        repo,
        RouteAdmissionInput(
            route=ClaimRoute.DIRECT_ISSUE,
            issue_number=985,
            parent_issue_number=2542,
            claim_id="claim-promo-985",
            attempt_id="claim-promo-985",
            owner_id="w-985",
            owner_kind="interactive",
            worker_id="w-985",
            footprint=("src/985.py",),
            requested_at=_NOW,
        ),
    )
    assert admit is not None and admit.ok and admit.reservation is not None
    rec = admit.reservation
    record_pending_global_release_obligation(
        repo,
        issue_number=985,
        claim_id="claim-promo-985",
        reservation_identity={
            "reservation_id": rec.reservation_id,
            "owner_id": rec.owner_id,
            "claim_id": rec.claim_id,
            "attempt_id": rec.attempt_id,
            "expected_reservation_generation": rec.reservation_generation,
        },
    )

    orig_release = wiring_mod.release_global_reservation
    monkeypatch.setattr(
        wiring_mod,
        "release_global_reservation",
        lambda *_a, **_kw: GlobalLedgerOperationResult(
            status=GlobalReservationOpStatus.CONFLICT,
            ref=_TARGET.target_ref,
            ledger=None,
            reservation=None,
            detail="cas conflict after promotion",
        ),
    )
    first = reconcile_pending_lease_recoveries(
        repo, MagicMock(), (), apply=True, active_issue_numbers=set()
    )
    assert any(r["action"] == "global_reservation_release_pending" for r in first)
    pending = load_pending_lease_recoveries(repo)
    assert 985 in pending
    updated_id = pending[985]["reservation_identity"]
    assert (
        updated_id["expected_reservation_generation"] == rec.reservation_generation + 1
    )

    monkeypatch.setattr(wiring_mod, "release_global_reservation", orig_release)
    second = reconcile_pending_lease_recoveries(
        repo, MagicMock(), (), apply=True, active_issue_numbers=set()
    )
    assert any(r["action"] == "global_reservation_released" for r in second)
    assert 985 not in load_pending_lease_recoveries(repo)
    ledger = read_global_ledger(repo, _TARGET).ledger
    assert ledger is not None
    assert len(ledger.active_reservations) == 0


@pytest.mark.integration
def test_identityless_completion_obligation_preserves_reservation_updated_after_recorded_at(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """PR #2682 Codex P2: identity-less obligation must not release newer reservation updates."""
    from orchestune.dispatch.gc.remote_leases import (
        load_pending_lease_recoveries,
        reconcile_pending_lease_recoveries,
        record_pending_global_release_obligation,
    )

    repo = _make_git_repo_with_origin(tmp_path)
    initialize_global_ledger(repo, _empty_ledger(max_concurrent=1))
    monkeypatch.setenv(
        GLOBAL_RESERVATION_TARGET_ENV, f"{_TARGET.repository}:{_TARGET.target_ref}"
    )
    admit = admit_route_if_enabled(
        repo,
        RouteAdmissionInput(
            route=ClaimRoute.DIRECT_ISSUE,
            issue_number=986,
            parent_issue_number=2542,
            claim_id="claim-fence-986",
            attempt_id="claim-fence-986",
            owner_id="w-986",
            owner_kind="interactive",
            worker_id="w-986",
            footprint=("src/986.py",),
            requested_at=_NOW,
        ),
    )
    assert admit is not None and admit.ok and admit.reservation is not None
    record_pending_global_release_obligation(
        repo,
        issue_number=986,
        claim_id="claim-fence-986",
        reservation_identity=None,
        recorded_at="2000-01-01T00:00:00Z",
    )

    results = reconcile_pending_lease_recoveries(
        repo, MagicMock(), (), apply=True, active_issue_numbers=set()
    )
    assert any(r["action"] == "global_reservation_already_settled" for r in results)
    assert 986 not in load_pending_lease_recoveries(repo)
    ledger = read_global_ledger(repo, _TARGET).ledger
    assert ledger is not None
    assert len(ledger.active_reservations) == 1


@pytest.mark.integration
def test_reconcile_pending_preview_does_not_mutate_phase(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """PR #2682 Codex P2: apply=False must not rewrite labels/comment pending phase."""
    from orchestune.dispatch.gc.remote_leases import (
        load_pending_lease_recoveries,
        reconcile_pending_lease_recoveries,
        record_pending_comment_retry,
    )

    repo = _make_git_repo_with_origin(tmp_path)
    monkeypatch.setenv(
        GLOBAL_RESERVATION_TARGET_ENV, f"{_TARGET.repository}:{_TARGET.target_ref}"
    )
    entry = _make_expired_in_progress_entry(987, "claim-preview-987", "w-987")
    record_pending_comment_retry(
        repo,
        entry,
        requeue_action="requeued",
        comment_body="recovery comment",
    )
    before = load_pending_lease_recoveries(repo)
    assert before[987]["phase"] == "comment"

    forge = MagicMock()
    forge.get_issue.return_value = SimpleNamespace(
        number=987, state="CLOSED", labels=("status:done",)
    )
    results = reconcile_pending_lease_recoveries(
        repo, forge, (), apply=False, active_issue_numbers=set()
    )
    assert results == [
        {
            "issue_number": 987,
            "ref": entry.ref,
            "action": "preview_pending_recovery",
        }
    ]
    after = load_pending_lease_recoveries(repo)
    assert after == before


@pytest.mark.integration
def test_pending_recovery_journal_preserves_concurrent_obligations(
    tmp_path: Path,
) -> None:
    """PR #2682 Codex P1: serialized journal updates must never lose concurrent entries."""
    from concurrent.futures import ThreadPoolExecutor

    from orchestune.dispatch.gc.remote_leases import (
        load_pending_lease_recoveries,
        reconcile_pending_lease_recoveries,
        record_pending_global_release_obligation,
    )

    repo = _make_git_repo_with_origin(tmp_path)
    subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "init"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    wt_a = tmp_path / "wt-a"
    wt_b = tmp_path / "wt-b"
    subprocess.run(
        ["git", "worktree", "add", "-b", "branch-a", str(wt_a)],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "worktree", "add", "-b", "branch-b", str(wt_b)],
        cwd=repo,
        check=True,
        capture_output=True,
    )

    def _record(args: tuple[Path, int, str]) -> None:
        wt_path, issue_num, claim_id = args
        record_pending_global_release_obligation(
            wt_path,
            issue_number=issue_num,
            claim_id=claim_id,
            reservation_identity=None,
        )

    tasks = [
        (wt_a if idx % 2 == 0 else wt_b, 1000 + idx, f"claim-{1000 + idx}")
        for idx in range(12)
    ]
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(_record, tasks))

    pending = load_pending_lease_recoveries(repo)
    assert set(pending.keys()) == {1000 + idx for idx in range(12)}

    # Also ensure an obligation added during reconcile_pending_lease_recoveries survives.
    forge = MagicMock()

    def _get_issue_and_add_concurrent(issue_num: int) -> SimpleNamespace:
        record_pending_global_release_obligation(
            wt_b,
            issue_number=1999,
            claim_id="claim-concurrent-1999",
            reservation_identity=None,
        )
        return SimpleNamespace(
            number=issue_num, state="CLOSED", labels=("status:done",)
        )

    forge.get_issue.side_effect = _get_issue_and_add_concurrent
    from orchestune.dispatch.gc.remote_leases import record_pending_lease_recovery

    record_pending_lease_recovery(
        wt_a, _make_expired_in_progress_entry(1500, "claim-1500", "w-1500")
    )
    reconcile_pending_lease_recoveries(
        repo, forge, (), apply=True, active_issue_numbers=set()
    )
    after = load_pending_lease_recoveries(repo)
    assert 1500 not in after
    assert 1999 in after


@pytest.mark.integration
def test_legacy_worktree_recovery_journal_is_merged_and_migrated(
    tmp_path: Path,
) -> None:
    """PR #2682 Codex P2: legacy <worktree>/.orchestune journal must migrate into shared journal."""
    import json

    from orchestune.dispatch.gc.remote_leases import (
        load_pending_lease_recoveries,
        pending_lease_recoveries_path,
        record_pending_global_release_obligation,
    )

    repo = _make_git_repo_with_origin(tmp_path)
    subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "init"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    wt = tmp_path / "wt-legacy"
    subprocess.run(
        ["git", "worktree", "add", "-b", "branch-legacy", str(wt)],
        cwd=repo,
        check=True,
        capture_output=True,
    )

    legacy_entry = _make_expired_in_progress_entry(
        2001, "claim-legacy-2001", "w-legacy"
    )
    legacy_path = wt / ".orchestune" / "pending_lease_recoveries.json"
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text(
        json.dumps(
            {
                "2001": {
                    "phase": "global_release",
                    "reason": "task_completed",
                    "ref": legacy_entry.ref,
                    "commit_sha": legacy_entry.commit_sha,
                    "record": legacy_entry.record.to_json_dict(),  # type: ignore[union-attr]
                }
            }
        ),
        encoding="utf-8",
    )

    # Read-only load sees the legacy entry without deleting the file.
    seen = load_pending_lease_recoveries(wt)
    assert 2001 in seen
    assert legacy_path.is_file()

    # Writing from the worktree merges legacy into shared journal and removes legacy file.
    record_pending_global_release_obligation(
        wt,
        issue_number=2002,
        claim_id="claim-new-2002",
        reservation_identity=None,
    )
    assert not legacy_path.is_file()
    shared = json.loads(pending_lease_recoveries_path(repo).read_text(encoding="utf-8"))
    assert {"2001", "2002"}.issubset(shared.keys())


def test_clear_pending_lease_recovery_only_deletes_matching_snapshot(
    tmp_path: Path,
) -> None:
    """PR #2690 Codex P2: compare-and-delete must preserve a newer journal entry."""
    from orchestune.claim.pending_lease_recoveries import (
        clear_pending_lease_recovery,
        load_pending_lease_recoveries,
        record_pending_global_release_obligation,
    )

    repo = _make_git_repo_with_origin(tmp_path)
    base_id = {
        "reservation_id": "res-991",
        "owner_id": "w-991",
        "claim_id": "claim-991",
        "attempt_id": "claim-991",
        "expected_reservation_generation": 1,
    }
    record_pending_global_release_obligation(
        repo, issue_number=991, claim_id="claim-991", reservation_identity=base_id
    )
    stale_snapshot = load_pending_lease_recoveries(repo)[991]

    newer_id = {**base_id, "expected_reservation_generation": 2}
    record_pending_global_release_obligation(
        repo, issue_number=991, claim_id="claim-991", reservation_identity=newer_id
    )
    newer_snapshot = load_pending_lease_recoveries(repo)[991]

    clear_pending_lease_recovery(repo, 991, expected_entry=stale_snapshot)
    assert load_pending_lease_recoveries(repo)[991] == newer_snapshot

    clear_pending_lease_recovery(repo, 991, expected_entry=newer_snapshot)
    assert 991 not in load_pending_lease_recoveries(repo)


@pytest.mark.integration
def test_reconcile_preserves_promoted_generation_from_concurrent_worktree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """PR #2690 Codex P2: stale gen-1 reconciliation must not erase gen-2 obligation."""
    from orchestune.claim import global_reservation_wiring as wiring_mod
    from orchestune.claim.global_reservation import GlobalLedgerOperationResult
    from orchestune.dispatch.gc import remote_leases as rl_mod

    repo = _make_git_repo_with_origin(tmp_path)
    subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "init"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    wt_a, wt_b = tmp_path / "wt-race-a", tmp_path / "wt-race-b"
    for branch, wt in (("branch-race-a", wt_a), ("branch-race-b", wt_b)):
        subprocess.run(
            ["git", "worktree", "add", "-b", branch, str(wt)],
            cwd=repo,
            check=True,
            capture_output=True,
        )
    initialize_global_ledger(repo, _empty_ledger(max_concurrent=1))
    monkeypatch.setenv(
        GLOBAL_RESERVATION_TARGET_ENV, f"{_TARGET.repository}:{_TARGET.target_ref}"
    )
    admit = admit_route_if_enabled(
        repo,
        RouteAdmissionInput(
            route=ClaimRoute.DIRECT_ISSUE,
            issue_number=990,
            parent_issue_number=2542,
            claim_id="claim-race-990",
            attempt_id="claim-race-990",
            owner_id="w-990",
            owner_kind="interactive",
            worker_id="w-990",
            footprint=("src/990.py",),
            requested_at=_NOW,
        ),
    )
    assert admit is not None and admit.ok and admit.reservation is not None
    rec = admit.reservation
    rl_mod.record_pending_global_release_obligation(
        wt_a,
        issue_number=990,
        claim_id="claim-race-990",
        reservation_identity={
            "reservation_id": rec.reservation_id,
            "owner_id": rec.owner_id,
            "claim_id": rec.claim_id,
            "attempt_id": rec.attempt_id,
            "expected_reservation_generation": rec.reservation_generation,
        },
    )

    orig_release = wiring_mod.release_global_reservation
    orig_by_id = rl_mod.release_global_reservation_by_identity_if_enabled
    interleaved = {"done": False}

    def _interleaved_by_id(
        r_root: Path, identity: object, *, reason: str = "task_completed"
    ) -> object:
        if not interleaved["done"]:
            interleaved["done"] = True
            monkeypatch.setattr(
                wiring_mod,
                "release_global_reservation",
                lambda *_a, **_kw: GlobalLedgerOperationResult(
                    status=GlobalReservationOpStatus.CONFLICT,
                    ref=_TARGET.target_ref,
                    ledger=None,
                    reservation=None,
                    detail="cas conflict after promotion",
                ),
            )
            rl_mod.reconcile_pending_lease_recoveries(
                wt_a, MagicMock(), (), apply=True, active_issue_numbers=set()
            )
            monkeypatch.setattr(wiring_mod, "release_global_reservation", orig_release)
        return orig_by_id(r_root, identity, reason=reason)  # type: ignore[arg-type]

    monkeypatch.setattr(
        rl_mod, "release_global_reservation_by_identity_if_enabled", _interleaved_by_id
    )
    res_b = rl_mod.reconcile_pending_lease_recoveries(
        wt_b, MagicMock(), (), apply=True, active_issue_numbers=set()
    )
    assert any(r["action"] == "global_reservation_already_settled" for r in res_b)

    pending = rl_mod.load_pending_lease_recoveries(repo)
    assert 990 in pending
    assert (
        pending[990]["reservation_identity"]["expected_reservation_generation"]
        == rec.reservation_generation + 1
    )

    monkeypatch.setattr(
        rl_mod, "release_global_reservation_by_identity_if_enabled", orig_by_id
    )
    res_retry = rl_mod.reconcile_pending_lease_recoveries(
        wt_a, MagicMock(), (), apply=True, active_issue_numbers=set()
    )
    assert any(r["action"] == "global_reservation_released" for r in res_retry)
    assert 990 not in rl_mod.load_pending_lease_recoveries(repo)
    ledger = read_global_ledger(repo, _TARGET).ledger
    assert ledger is not None and len(ledger.active_reservations) == 0


def test_record_pending_global_release_fenced_by_expected_snapshot(
    tmp_path: Path,
) -> None:
    """PR #2690 Codex P2 r2: phase-transition write must not discard a newer entry."""
    from orchestune.claim.lease_contracts import (
        LEASE_SCHEMA_VERSION,
        RemoteLeaseEntry,
        RemoteLeaseRecord,
    )
    from orchestune.claim.pending_lease_recoveries import (
        load_pending_lease_recoveries,
        record_pending_global_release,
        record_pending_global_release_obligation,
    )

    repo = _make_git_repo_with_origin(tmp_path)
    base_id = {
        "reservation_id": "res-992",
        "owner_id": "w-992",
        "claim_id": "claim-992",
        "attempt_id": "claim-992",
        "expected_reservation_generation": 1,
    }
    record_pending_global_release_obligation(
        repo, issue_number=992, claim_id="claim-992", reservation_identity=base_id
    )
    stale_snapshot = load_pending_lease_recoveries(repo)[992]

    newer_id = {**base_id, "expected_reservation_generation": 2}
    record_pending_global_release_obligation(
        repo, issue_number=992, claim_id="claim-992", reservation_identity=newer_id
    )
    newer_snapshot = load_pending_lease_recoveries(repo)[992]

    entry = RemoteLeaseEntry(
        ref="refs/orchestune/leases/992",
        commit_sha="",
        record=RemoteLeaseRecord(
            schema_version=LEASE_SCHEMA_VERSION,
            issue_number=992,
            parent_issue_number=992,
            owner_kind="interactive",
            claim_id="claim-992",
            worker_id="w-992",
            footprint=(),
            shared_contract=None,
            acquired_at="1970-01-01T00:00:00Z",
            expires_at="1970-01-01T00:00:01Z",
        ),
    )
    # Stale reconciler tries to rewrite its generation-1 identity.
    record_pending_global_release(
        repo,
        entry,
        reservation_identity=base_id,
        expected_entry=stale_snapshot,
    )
    assert load_pending_lease_recoveries(repo)[992] == newer_snapshot

    # Matching snapshot still transitions the phase.
    record_pending_global_release(
        repo,
        entry,
        reservation_identity=newer_id,
        expected_entry=newer_snapshot,
    )
    assert load_pending_lease_recoveries(repo)[992]["phase"] == "global_release"
