"""Tests for C7 opt-in wiring helpers and existing caller integrations."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from orchestune.claim.contracts import (
    ClaimOutcome,
    NextClaimSelection,
)
from orchestune.claim.global_reservation import (
    initialize_global_ledger,
    read_global_ledger,
)
from orchestune.claim.global_reservation_contracts import (
    GLOBAL_RESERVATION_SCHEMA_VERSION,
    GlobalReservationLedger,
    GlobalReservationOpStatus,
    ParentParticipation,
    ReleaseConfirmation,
    ReservationIdentity,
)
from orchestune.claim.global_reservation_routes import ClaimRoute
from orchestune.claim.global_reservation_wiring import (
    GLOBAL_RESERVATION_TARGET_ENV,
    RouteAdmissionInput,
    admit_route_if_enabled,
    global_reservation_already_held,
    guard_gc_ownership_if_enabled,
    is_global_reservation_held,
    parse_target_env,
    release_reservation_if_enabled,
)
from orchestune.claim.lease_contracts import (
    LEASE_SCHEMA_VERSION,
    RemoteLeaseEntry,
    RemoteLeaseRecord,
)
from orchestune.claim.next_selector import _try_acquire_and_claim
from orchestune.dispatch.phase.gc import _process_lease_entry
from orchestune.dispatch.phase.scheduling import _acquire_push_leases
from orchestune.read_dependencies.cross_epic_contracts import CrossEpicTarget

_TARGET = CrossEpicTarget(repository="Saltmu/orchestune", target_ref="refs/heads/main")
_NOW = "2026-12-25T05:00:00Z"


def _make_git_repo_with_origin(tmp_path: Path) -> Path:
    bare = tmp_path / "origin.git"
    repo = tmp_path / "work"
    subprocess.run(
        ["git", "init", "--bare", str(bare)], check=True, capture_output=True
    )
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.com"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Test User"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", str(bare)],
        check=True,
        capture_output=True,
    )
    return repo


def _empty_ledger(*, max_concurrent: int = 1) -> GlobalReservationLedger:
    return GlobalReservationLedger(
        schema_version=GLOBAL_RESERVATION_SCHEMA_VERSION,
        target=_TARGET,
        mode="parallel",
        reservation_protocol_generation=1,
        config_generation=1,
        participation_generation=1,
        queue_ownership_generation=1,
        ledger_generation=1,
        max_active_epics=2,
        max_concurrent=max_concurrent,
        pending_max_concurrent=None,
        max_launches_per_window=4,
        window_seconds=3600,
        eligible_parents=(
            ParentParticipation(parent_issue_number=2542, claimable=True),
        ),
        reservations=(),
        launch_history=(),
        updated_at=_NOW,
    )


def test_parse_target_env_handles_empty_valid_and_malformed() -> None:
    assert parse_target_env(None) is None
    assert parse_target_env("") is None
    assert parse_target_env("   ") is None
    parsed = parse_target_env("Saltmu/orchestune:refs/heads/main")
    assert parsed == _TARGET
    with pytest.raises(ValueError, match=GLOBAL_RESERVATION_TARGET_ENV):
        parse_target_env("missing-colon")
    with pytest.raises(ValueError, match=GLOBAL_RESERVATION_TARGET_ENV):
        parse_target_env(":refs/heads/main")
    with pytest.raises(ValueError, match=GLOBAL_RESERVATION_TARGET_ENV):
        parse_target_env("Saltmu/orchestune:")


def test_admit_and_guard_return_none_when_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(GLOBAL_RESERVATION_TARGET_ENV, raising=False)
    admission = RouteAdmissionInput(
        route=ClaimRoute.DIRECT_ISSUE,
        issue_number=101,
        parent_issue_number=2542,
        claim_id="c1",
        attempt_id="c1",
        owner_id="w1",
        owner_kind="interactive",
        worker_id="w1",
        footprint=("src/a.py",),
    )
    assert admit_route_if_enabled(tmp_path, admission) is None
    assert guard_gc_ownership_if_enabled(tmp_path, None) is None


def test_admit_route_fails_closed_on_malformed_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(GLOBAL_RESERVATION_TARGET_ENV, "not-valid")
    admission = RouteAdmissionInput(
        route=ClaimRoute.DIRECT_ISSUE,
        issue_number=101,
        parent_issue_number=2542,
        claim_id="c1",
        attempt_id="c1",
        owner_id="w1",
        owner_kind="interactive",
        worker_id="w1",
        footprint=("src/a.py",),
    )
    res = admit_route_if_enabled(tmp_path, admission)
    assert res is not None
    assert not res.ok
    assert res.status is GlobalReservationOpStatus.FAILED


def test_global_reservation_already_held_context_scopes_and_resets() -> None:
    assert not is_global_reservation_held("claim-1")
    with global_reservation_already_held("claim-1"):
        assert is_global_reservation_held("claim-1")
        assert not is_global_reservation_held("claim-2")
    assert not is_global_reservation_held("claim-1")


@pytest.mark.integration
def test_wiring_push_pull_last_slot_and_gc_guard_git_cas(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = _make_git_repo_with_origin(tmp_path)
    init = initialize_global_ledger(repo, _empty_ledger(max_concurrent=1))
    assert init.status is GlobalReservationOpStatus.ACQUIRED or init.ledger is not None
    monkeypatch.setenv(
        GLOBAL_RESERVATION_TARGET_ENV, f"{_TARGET.repository}:{_TARGET.target_ref}"
    )

    # Dry-run does not mutate the ledger.
    dry_res = admit_route_if_enabled(
        repo,
        RouteAdmissionInput(
            route=ClaimRoute.DIRECT_ISSUE,
            issue_number=101,
            parent_issue_number=2542,
            claim_id="c-dry",
            attempt_id="c-dry",
            owner_id="w-dry",
            owner_kind="interactive",
            worker_id="w-dry",
            footprint=("src/dry.py",),
            dry_run=True,
            requested_at=_NOW,
        ),
    )
    assert (
        dry_res is not None and dry_res.ok and dry_res.dry_run and not dry_res.mutated
    )
    assert len(read_global_ledger(repo, _TARGET).ledger.reservations) == 0  # type: ignore[union-attr]

    # Push acquires the single global slot.
    (repo / ".orchestune").mkdir(parents=True, exist_ok=True)
    task1 = SimpleNamespace(
        issue_number=101,
        subtask_id="task-101",
        parent_number=2542,
        footprint=("src/a.py",),
        shared_contract=None,
    )
    task2 = SimpleNamespace(
        issue_number=102,
        subtask_id="task-102",
        parent_number=2542,
        footprint=("src/b.py",),
        shared_contract=None,
    )
    ctx = SimpleNamespace(
        config=SimpleNamespace(
            run_state_path=repo / ".orchestune" / "run_state.json",
            remote_lease_ttl_seconds=3600,
            parent_issue_number=2542,
            max_concurrent=1,
        )
    )
    skips: list[object] = []
    ready, acquired = _acquire_push_leases(
        ctx,  # type: ignore[arg-type]
        [task1, task2],  # type: ignore[list-item]
        skips,  # type: ignore[arg-type]
        origin_available=True,
    )
    assert [t.issue_number for t in ready] == [101]
    assert len(skips) == 1
    assert getattr(skips[0], "reason", None) == "global_reservation_denied"
    push_claim_id = acquired[101]

    # Pull competing for the last global slot is denied fail-closed.
    sel = NextClaimSelection(selected=task2, ranked_candidates=(), skips=())  # type: ignore[arg-type]
    cas_conflict, outcome, _ = _try_acquire_and_claim(
        repo,
        sel,
        ttl_seconds=3600,
        claim_fn=lambda _req: ClaimOutcome(success=True, issue_number=102),
    )
    assert not cas_conflict
    assert not outcome.success
    assert outcome.failure is not None
    assert "Global reservation denied" in outcome.failure.message

    # GC guard blocks expired lease release when ownership does not match.
    now_dt = datetime.now(UTC)
    expired_entry = RemoteLeaseEntry(
        ref="refs/orchestune/leases/101",
        commit_sha="deadbeef",
        record=RemoteLeaseRecord(
            schema_version=LEASE_SCHEMA_VERSION,
            issue_number=101,
            parent_issue_number=2542,
            owner_kind="dispatch",
            claim_id=push_claim_id,
            worker_id="wrong-worker",
            footprint=("src/a.py",),
            shared_contract=None,
            acquired_at=(now_dt - timedelta(hours=2))
            .isoformat()
            .replace("+00:00", "Z"),
            expires_at=(now_dt - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
        ),
    )
    forge = MagicMock()
    forge.get_issue.return_value = SimpleNamespace(
        number=101, state="CLOSED", labels=("status:done",)
    )
    gc_res = _process_lease_entry(
        expired_entry, repo, forge, (), now_dt, 3600, apply=True
    )
    assert gc_res is not None
    assert gc_res["action"] == "global_reservation_guard_blocked"

    # Release succeeds only with matching owner/claim/attempt/generation.
    ledger_after_push = read_global_ledger(repo, _TARGET).ledger
    assert ledger_after_push is not None
    rec = ledger_after_push.reservations[0]
    rel = release_reservation_if_enabled(
        repo,
        ReservationIdentity(
            reservation_id=rec.reservation_id,
            owner_id=rec.owner_id,
            claim_id=rec.claim_id,
            attempt_id=rec.attempt_id,
            expected_reservation_generation=rec.reservation_generation,
        ),
        confirmation=ReleaseConfirmation(
            confirmed_at=_NOW,
            confirmed_by=rec.owner_id,
            reason="integration_test_cleanup",
            reservation_generation=rec.reservation_generation,
        ),
    )
    assert rel is not None and rel.ok


def test_build_direct_claim_denial_skips_workspace_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduces CI failure in test_complete_unclaimed_concurrency.py."""
    from orchestune.claim.global_reservation_wiring import (
        build_direct_claim_denial_if_any,
    )

    monkeypatch.delenv(GLOBAL_RESERVATION_TARGET_ENV, raising=False)
    workspace = SimpleNamespace()  # no repository_root attribute
    issue = SimpleNamespace(number=201)
    request = SimpleNamespace(claim_id=None)
    preflight = SimpleNamespace(task=None)
    assert (
        build_direct_claim_denial_if_any(workspace, issue, request, preflight, True)
        is None
    )


def test_global_reservations_held_for_issues_allows_push_reuse() -> None:
    """Reproduces P1 5052809182: Push claim_task lacks outer claim_id."""
    from orchestune.claim.global_reservation_wiring import (
        global_reservations_held_for_issues,
    )

    assert not is_global_reservation_held(None, 301)
    with global_reservations_held_for_issues({301: "push-claim-301"}):
        assert is_global_reservation_held(None, 301)
        assert not is_global_reservation_held(None, 302)
    assert not is_global_reservation_held(None, 301)


@pytest.mark.integration
def test_pull_releases_global_reservation_when_claim_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reproduces P1 5052809193: failed downstream claim leaked global slot."""
    from orchestune.claim.contracts import ClaimFailure, ClaimFailureReason

    repo = _make_git_repo_with_origin(tmp_path)
    initialize_global_ledger(repo, _empty_ledger(max_concurrent=1))
    monkeypatch.setenv(
        GLOBAL_RESERVATION_TARGET_ENV, f"{_TARGET.repository}:{_TARGET.target_ref}"
    )
    task = SimpleNamespace(
        issue_number=401,
        subtask_id="task-401",
        parent_number=2542,
        footprint=("src/x.py",),
        shared_contract=None,
    )
    sel = NextClaimSelection(selected=task, ranked_candidates=(), skips=())  # type: ignore[arg-type]
    _, outcome, _ = _try_acquire_and_claim(
        repo,
        sel,
        ttl_seconds=3600,
        claim_fn=lambda _req: ClaimOutcome(
            success=False,
            issue_number=401,
            failure=ClaimFailure(ClaimFailureReason.ISSUE_NOT_FOUND, "boom"),
        ),
    )
    assert not outcome.success
    ledger = read_global_ledger(repo, _TARGET).ledger
    assert ledger is not None
    assert len(ledger.active_reservations) == 0


def test_next_selector_exposes_acquire_remote_lease_for_monkeypatch() -> None:
    """Reproduces CI regression across test_claim_next*.py and test_claim_parent_guard.py."""
    from orchestune.claim import next_selector

    assert hasattr(next_selector, "acquire_remote_lease")


@pytest.mark.integration
def test_release_lease_on_complete_releases_global_reservation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reproduces P1 5052885136: completion must release the global reservation slot."""
    from orchestune.claim.next_selector import release_lease_on_complete

    repo = _make_git_repo_with_origin(tmp_path)
    initialize_global_ledger(repo, _empty_ledger(max_concurrent=1))
    monkeypatch.setenv(
        GLOBAL_RESERVATION_TARGET_ENV, f"{_TARGET.repository}:{_TARGET.target_ref}"
    )
    admit = admit_route_if_enabled(
        repo,
        RouteAdmissionInput(
            route=ClaimRoute.DIRECT_ISSUE,
            issue_number=501,
            parent_issue_number=2542,
            claim_id="claim-complete-501",
            attempt_id="claim-complete-501",
            owner_id="w-501",
            owner_kind="interactive",
            worker_id="w-501",
            footprint=("src/c.py",),
            requested_at=_NOW,
        ),
    )
    assert admit is not None and admit.ok
    release_lease_on_complete(repo, issue_number=501, claim_id="claim-complete-501")
    ledger = read_global_ledger(repo, _TARGET).ledger
    assert ledger is not None
    assert len(ledger.active_reservations) == 0


@pytest.mark.integration
def test_adopt_pr_route_enforces_shared_admission_and_unique_claim_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reproduces P1 5052885139 and P2 5052885144."""
    from orchestune.claim.global_reservation_wiring import (
        build_direct_claim_denial_if_any,
        guard_direct_claim_if_enabled,
    )

    repo = _make_git_repo_with_origin(tmp_path)
    initialize_global_ledger(repo, _empty_ledger(max_concurrent=1))
    monkeypatch.setenv(
        GLOBAL_RESERVATION_TARGET_ENV, f"{_TARGET.repository}:{_TARGET.target_ref}"
    )
    # Direct claim without explicit claim_id uses a fresh generated claim_id, not direct-<issue>.
    task_meta = SimpleNamespace(parent_number=2542, footprint=("src/d.py",))
    res1 = guard_direct_claim_if_enabled(
        repo,
        601,
        None,
        task_meta,
        worker_id="w-601",
        owner_kind="interactive",
        dry_run=False,
    )
    assert res1 is not None and res1.ok and res1.reservation is not None
    assert res1.reservation.claim_id != "direct-601"
    # Orphan PR adoption route is denied when global capacity is exhausted.
    workspace = SimpleNamespace(repository_root=repo)
    issue = SimpleNamespace(number=602)
    req = SimpleNamespace(claim_id="claim-adopt-602")
    preflight = SimpleNamespace(
        task=SimpleNamespace(parent_number=2542, footprint=("src/e.py",))
    )
    denial = build_direct_claim_denial_if_any(
        workspace, issue, req, preflight, True, route=ClaimRoute.ADOPT_PR
    )
    assert denial is not None
    assert "Global reservation denied" in denial.message


def test_ensure_claim_id_propagates_held_push_claim_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduces P1 5054517607: Push held claim_id must be propagated to persisted claim."""
    from orchestune.claim.contracts import ClaimRequest
    from orchestune.claim.global_reservation_wiring import (
        ensure_claim_id_and_check_denial,
        global_reservations_held_for_issues,
    )

    monkeypatch.setenv(
        GLOBAL_RESERVATION_TARGET_ENV, f"{_TARGET.repository}:{_TARGET.target_ref}"
    )
    req = ClaimRequest(issue_number=701)
    issue = SimpleNamespace(number=701)
    workspace = SimpleNamespace()  # skipped because held
    preflight = SimpleNamespace(task=None)
    with global_reservations_held_for_issues({701: "push-held-701"}):
        updated_req, err = ensure_claim_id_and_check_denial(
            workspace, issue, req, preflight, True
        )
    assert err is None
    assert updated_req.claim_id == "push-held-701"


@pytest.mark.integration
def test_complete_resolves_pending_launch_history_to_launched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reproduces P1 5054517612: completing a reservation must resolve PENDING -> LAUNCHED."""
    from orchestune.claim.global_reservation_contracts import LaunchStatus
    from orchestune.claim.global_reservation_rules import count_window_launches
    from orchestune.claim.next_selector import release_lease_on_complete

    repo = _make_git_repo_with_origin(tmp_path)
    initialize_global_ledger(repo, _empty_ledger(max_concurrent=1))
    monkeypatch.setenv(
        GLOBAL_RESERVATION_TARGET_ENV, f"{_TARGET.repository}:{_TARGET.target_ref}"
    )
    admit = admit_route_if_enabled(
        repo,
        RouteAdmissionInput(
            route=ClaimRoute.DIRECT_ISSUE,
            issue_number=801,
            parent_issue_number=2542,
            claim_id="claim-launch-801",
            attempt_id="claim-launch-801",
            owner_id="w-801",
            owner_kind="interactive",
            worker_id="w-801",
            footprint=("src/l.py",),
            requested_at=_NOW,
        ),
    )
    assert admit is not None and admit.ok
    release_lease_on_complete(repo, issue_number=801, claim_id="claim-launch-801")
    ledger = read_global_ledger(repo, _TARGET).ledger
    assert ledger is not None
    assert len(ledger.active_reservations) == 0
    assert all(e.status is LaunchStatus.LAUNCHED for e in ledger.launch_history)
    # After window elapses, LAUNCHED entry must expire (unlike PENDING).
    far_future = datetime.now(UTC) + timedelta(hours=2)
    assert count_window_launches(ledger, now=far_future) == 0


@pytest.mark.integration
def test_rollback_direct_claim_releases_unowned_reservation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reproduces P1 5054517617: preclaim failure on direct claim must release global slot."""
    from orchestune.claim.global_reservation_wiring import (
        rollback_direct_claim_if_unowned,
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
            issue_number=901,
            parent_issue_number=2542,
            claim_id="claim-direct-901",
            attempt_id="claim-direct-901",
            owner_id="w-901",
            owner_kind="interactive",
            worker_id="w-901",
            footprint=("src/m.py",),
            requested_at=_NOW,
        ),
    )
    assert admit is not None and admit.ok
    workspace = SimpleNamespace(repository_root=repo)
    req = SimpleNamespace(claim_id="claim-direct-901")
    rollback_direct_claim_if_unowned(workspace, req, 901, reason="preclaim_failed")
    ledger = read_global_ledger(repo, _TARGET).ledger
    assert ledger is not None
    assert len(ledger.active_reservations) == 0


@pytest.mark.integration
def test_release_unlaunched_push_leases_cancels_global_reservation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reproduces P1 5054562025: unlaunched Push reservations must be cancelled."""
    from orchestune.dispatch.phase.scheduling import _release_unlaunched_leases

    repo = _make_git_repo_with_origin(tmp_path)
    initialize_global_ledger(repo, _empty_ledger(max_concurrent=1))
    monkeypatch.setenv(
        GLOBAL_RESERVATION_TARGET_ENV, f"{_TARGET.repository}:{_TARGET.target_ref}"
    )
    admit = admit_route_if_enabled(
        repo,
        RouteAdmissionInput(
            route=ClaimRoute.DISPATCH_PUSH,
            issue_number=910,
            parent_issue_number=2542,
            claim_id="claim-push-910",
            attempt_id="claim-push-910",
            owner_id="w-910",
            owner_kind="dispatch",
            worker_id="w-910",
            footprint=("src/p.py",),
            requested_at=_NOW,
        ),
    )
    assert admit is not None and admit.ok
    _release_unlaunched_leases(repo, {910: "claim-push-910"}, set())
    ledger = read_global_ledger(repo, _TARGET).ledger
    assert ledger is not None
    assert len(ledger.active_reservations) == 0


@pytest.mark.integration
def test_rollback_and_return_failure_preserves_retained_local_ownership(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reproduces P1 5054562030: preserve global reservation when local claim is retained."""
    from orchestune.claim.contracts import ClaimFailure, ClaimFailureReason
    from orchestune.claim.global_reservation_wiring import rollback_and_return_failure

    repo = _make_git_repo_with_origin(tmp_path)
    initialize_global_ledger(repo, _empty_ledger(max_concurrent=1))
    monkeypatch.setenv(
        GLOBAL_RESERVATION_TARGET_ENV, f"{_TARGET.repository}:{_TARGET.target_ref}"
    )
    admit = admit_route_if_enabled(
        repo,
        RouteAdmissionInput(
            route=ClaimRoute.DIRECT_ISSUE,
            issue_number=920,
            parent_issue_number=2542,
            claim_id="claim-retained-920",
            attempt_id="claim-retained-920",
            owner_id="w-920",
            owner_kind="interactive",
            worker_id="w-920",
            footprint=("src/r.py",),
            requested_at=_NOW,
        ),
    )
    assert admit is not None and admit.ok
    retained_outcome = ClaimOutcome(
        success=False,
        issue_number=920,
        claim_id="claim-retained-920",
        failure=ClaimFailure(ClaimFailureReason.STATE_SAVE_FAILED, "save failed"),
    )
    effects = SimpleNamespace(
        workspace=SimpleNamespace(repository_root=repo),
        run_state=SimpleNamespace(active_worktrees={}),
    )
    req = SimpleNamespace(claim_id="claim-retained-920")
    res = rollback_and_return_failure(
        effects, req, 920, retained_outcome, "direct_claim_prepare_failed"
    )
    assert res is retained_outcome
    ledger = read_global_ledger(repo, _TARGET).ledger
    assert ledger is not None
    assert len(ledger.active_reservations) == 1


@pytest.mark.integration
def test_pull_preserves_global_reservation_when_failed_claim_retains_claim_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reproduces P1 5054581178: failed Pull claim with claim_id must preserve global slot."""
    from orchestune.claim.contracts import ClaimFailure, ClaimFailureReason

    repo = _make_git_repo_with_origin(tmp_path)
    initialize_global_ledger(repo, _empty_ledger(max_concurrent=1))
    monkeypatch.setenv(
        GLOBAL_RESERVATION_TARGET_ENV, f"{_TARGET.repository}:{_TARGET.target_ref}"
    )
    task = SimpleNamespace(
        issue_number=930,
        subtask_id="task-930",
        parent_number=2542,
        footprint=("src/q.py",),
        shared_contract=None,
    )
    sel = NextClaimSelection(selected=task, ranked_candidates=(), skips=())  # type: ignore[arg-type]
    _, outcome, _ = _try_acquire_and_claim(
        repo,
        sel,
        ttl_seconds=3600,
        claim_fn=lambda req: ClaimOutcome(
            success=False,
            issue_number=930,
            claim_id=req.claim_id,
            failure=ClaimFailure(ClaimFailureReason.STATE_SAVE_FAILED, "save failed"),
        ),
    )
    assert not outcome.success and outcome.claim_id is not None
    ledger = read_global_ledger(repo, _TARGET).ledger
    assert ledger is not None
    assert len(ledger.active_reservations) == 1


@pytest.mark.integration
def test_push_prelaunch_revalidation_blocks_task_when_ledger_migrating(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reproduces P2 5054581183: Push must revalidate reservations before launch."""
    from dataclasses import replace as dc_replace

    from orchestune.claim.global_reservation import mutate_global_ledger_cas
    from orchestune.claim.global_reservation_contracts import (
        ReservationTransitionDecision,
    )
    from orchestune.claim.global_reservation_prelaunch import (
        filter_reconciled_push_tasks,
    )

    repo = _make_git_repo_with_origin(tmp_path)
    initialize_global_ledger(repo, _empty_ledger(max_concurrent=1))
    monkeypatch.setenv(
        GLOBAL_RESERVATION_TARGET_ENV, f"{_TARGET.repository}:{_TARGET.target_ref}"
    )
    admit = admit_route_if_enabled(
        repo,
        RouteAdmissionInput(
            route=ClaimRoute.DISPATCH_PUSH,
            issue_number=940,
            parent_issue_number=2542,
            claim_id="claim-push-940",
            attempt_id="claim-push-940",
            owner_id="w-940",
            owner_kind="dispatch",
            worker_id="w-940",
            footprint=("src/s.py",),
            requested_at=_NOW,
        ),
    )
    assert admit is not None and admit.ok
    # Flip ledger mode to migrating after admission.
    mutate_global_ledger_cas(
        repo,
        _TARGET,
        lambda led: ReservationTransitionDecision(
            ok=True,
            status=GlobalReservationOpStatus.UPDATED,
            ledger=dc_replace(
                led, mode="migrating", ledger_generation=led.ledger_generation + 1
            ),
            reservation=None,
        ),
    )
    task = SimpleNamespace(issue_number=940, subtask_id="task-940")
    skips: list[object] = []
    ready = filter_reconciled_push_tasks(repo, [task], {940: "claim-push-940"}, skips)
    assert ready == []
    assert len(skips) == 1


@pytest.mark.integration
def test_expired_lease_release_resolves_global_reservation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reproduces P1 5054676035: confirmed expired-lease reclaim must release global slot."""
    from orchestune.claim.global_reservation_contracts import LaunchStatus
    from orchestune.claim.lease_contracts import LeaseOperationResult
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
            issue_number=950,
            parent_issue_number=2542,
            claim_id="claim-gc-950",
            attempt_id="claim-gc-950",
            owner_id="w-950",
            owner_kind="interactive",
            worker_id="w-950",
            footprint=("src/g.py",),
            requested_at=_NOW,
        ),
    )
    assert admit is not None and admit.ok
    monkeypatch.setattr(
        gc_mod,
        "release_remote_lease",
        lambda *_a, **_kw: LeaseOperationResult(
            status=gc_mod.LeaseOpStatus.RELEASED,
            ref="refs/orchestune/leases/950",
        ),
    )
    monkeypatch.setattr(
        gc_mod, "_record_pending_lease_recovery", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        gc_mod, "_clear_pending_lease_recovery", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        gc_mod,
        "_recover_in_progress_issue_after_release",
        lambda *_a, **_kw: "requeued",
    )
    now_dt = datetime.now(UTC)
    entry = RemoteLeaseEntry(
        ref="refs/orchestune/leases/950",
        commit_sha="deadbeef",
        record=RemoteLeaseRecord(
            schema_version=LEASE_SCHEMA_VERSION,
            issue_number=950,
            parent_issue_number=2542,
            owner_kind="interactive",
            claim_id="claim-gc-950",
            worker_id="w-950",
            footprint=("src/g.py",),
            shared_contract=None,
            acquired_at=(now_dt - timedelta(hours=2))
            .isoformat()
            .replace("+00:00", "Z"),
            expires_at=(now_dt - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
        ),
    )
    issue = SimpleNamespace(number=950, state="OPEN", labels=("status:queued",))
    res = gc_mod._apply_expired_lease_release(entry, issue, repo, MagicMock(), ())  # type: ignore[arg-type]
    assert res["action"] == "released"
    ledger = read_global_ledger(repo, _TARGET).ledger
    assert ledger is not None
    assert len(ledger.active_reservations) == 0
    assert all(e.status is LaunchStatus.LAUNCHED for e in ledger.launch_history)


@pytest.mark.integration
def test_gc_resolves_bumped_reservation_generation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reproduces P2 5054692497: GC must not fail on generation > 1."""
    from orchestune.claim.global_reservation import transition_global_reservation
    from orchestune.claim.global_reservation_contracts import ReservationState
    from orchestune.claim.lease_contracts import LeaseOperationResult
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
            issue_number=960,
            parent_issue_number=2542,
            claim_id="claim-gc-960",
            attempt_id="claim-gc-960",
            owner_id="w-960",
            owner_kind="interactive",
            worker_id="w-960",
            footprint=("src/h.py",),
            requested_at=_NOW,
        ),
    )
    assert admit is not None and admit.ok and admit.reservation is not None
    rec = admit.reservation
    tr = transition_global_reservation(
        repo,
        _TARGET,
        ReservationIdentity(
            rec.reservation_id, rec.owner_id, rec.claim_id, rec.attempt_id, 1
        ),
        new_state=ReservationState.RUNNING,
        updated_at=_NOW,
    )
    assert tr.status is GlobalReservationOpStatus.UPDATED
    monkeypatch.setattr(
        gc_mod,
        "release_remote_lease",
        lambda *_a, **_kw: LeaseOperationResult(
            status=gc_mod.LeaseOpStatus.RELEASED,
            ref="refs/orchestune/leases/960",
        ),
    )
    monkeypatch.setattr(
        gc_mod, "_record_pending_lease_recovery", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        gc_mod, "_clear_pending_lease_recovery", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        gc_mod,
        "_recover_in_progress_issue_after_release",
        lambda *_a, **_kw: "requeued",
    )
    now_dt = datetime.now(UTC)
    entry = RemoteLeaseEntry(
        ref="refs/orchestune/leases/960",
        commit_sha="deadbeef",
        record=RemoteLeaseRecord(
            schema_version=LEASE_SCHEMA_VERSION,
            issue_number=960,
            parent_issue_number=2542,
            owner_kind="interactive",
            claim_id="claim-gc-960",
            worker_id="w-960",
            footprint=("src/h.py",),
            shared_contract=None,
            acquired_at=(now_dt - timedelta(hours=2))
            .isoformat()
            .replace("+00:00", "Z"),
            expires_at=(now_dt - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
        ),
    )
    forge = MagicMock()
    forge.get_issue.return_value = SimpleNamespace(
        number=960, state="CLOSED", labels=("status:done",)
    )
    res = gc_mod._process_lease_entry(entry, repo, forge, (), now_dt, 3600, apply=True)
    assert res is not None
    assert res["action"] == "released"


@pytest.mark.integration
def test_gc_retains_pending_recovery_when_global_release_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reproduces P2 5054692504: retain pending evidence if global release fails."""
    from orchestune.claim.global_reservation_contracts import (
        ReservationTransitionDecision,
    )
    from orchestune.claim.lease_contracts import LeaseOperationResult
    from orchestune.dispatch.gc.remote_leases import (
        load_pending_lease_recoveries,
        reconcile_pending_lease_recoveries,
    )
    from orchestune.dispatch.phase import gc as gc_mod

    repo = _make_git_repo_with_origin(tmp_path)
    (repo / ".orchestune").mkdir(parents=True, exist_ok=True)
    initialize_global_ledger(repo, _empty_ledger(max_concurrent=1))
    monkeypatch.setenv(
        GLOBAL_RESERVATION_TARGET_ENV, f"{_TARGET.repository}:{_TARGET.target_ref}"
    )
    admit = admit_route_if_enabled(
        repo,
        RouteAdmissionInput(
            route=ClaimRoute.DIRECT_ISSUE,
            issue_number=970,
            parent_issue_number=2542,
            claim_id="claim-gc-970",
            attempt_id="claim-gc-970",
            owner_id="w-970",
            owner_kind="interactive",
            worker_id="w-970",
            footprint=("src/k.py",),
            requested_at=_NOW,
        ),
    )
    assert admit is not None and admit.ok
    monkeypatch.setattr(
        gc_mod,
        "release_remote_lease",
        lambda *_a, **_kw: LeaseOperationResult(
            status=gc_mod.LeaseOpStatus.RELEASED,
            ref="refs/orchestune/leases/970",
        ),
    )
    monkeypatch.setattr(
        gc_mod,
        "_recover_in_progress_issue_after_release",
        lambda *_a, **_kw: "requeued",
    )
    monkeypatch.setattr(
        gc_mod,
        "release_global_reservation_for_claim_if_enabled",
        lambda *_a, **_kw: ReservationTransitionDecision(
            False, GlobalReservationOpStatus.FAILED, None, None, "cas exhausted"
        ),
    )
    now_dt = datetime.now(UTC)
    entry = RemoteLeaseEntry(
        ref="refs/orchestune/leases/970",
        commit_sha="deadbeef",
        record=RemoteLeaseRecord(
            schema_version=LEASE_SCHEMA_VERSION,
            issue_number=970,
            parent_issue_number=2542,
            owner_kind="interactive",
            claim_id="claim-gc-970",
            worker_id="w-970",
            footprint=("src/k.py",),
            shared_contract=None,
            acquired_at=(now_dt - timedelta(hours=2))
            .isoformat()
            .replace("+00:00", "Z"),
            expires_at=(now_dt - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
        ),
    )
    issue = SimpleNamespace(number=970, state="CLOSED", labels=("status:done",))
    res = gc_mod._apply_expired_lease_release(entry, issue, repo, MagicMock(), ())  # type: ignore[arg-type]
    assert res["action"] == "global_reservation_release_pending"
    pending = load_pending_lease_recoveries(repo)
    assert 970 in pending
    assert pending[970]["phase"] == "global_release"

    forge = MagicMock()
    forge.get_issue.return_value = issue
    reconciled = reconcile_pending_lease_recoveries(
        repo, forge, (), apply=True, active_issue_numbers=set()
    )
    assert any(r["action"] == "global_reservation_released" for r in reconciled)
    assert 970 not in load_pending_lease_recoveries(repo)
    ledger = read_global_ledger(repo, _TARGET).ledger
    assert ledger is not None
    assert len(ledger.active_reservations) == 0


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
