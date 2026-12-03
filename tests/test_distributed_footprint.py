"""Tests for L2 distributed footprint occupancy and claim/dispatch integration."""

from __future__ import annotations

from datetime import UTC, datetime

from orchestune.claim.contracts import (
    ClaimConflictReason,
    ClaimFailureReason,
    ClaimRequest,
    OwnerKind,
)
from orchestune.claim.distributed_footprint import (
    OccupancySource,
    collect_distributed_occupancies,
    find_distributed_conflicts,
)
from orchestune.claim.lease_contracts import (
    LEASE_SCHEMA_VERSION,
    RemoteLeaseEntry,
    RemoteLeaseRecord,
    lease_ref_for_issue,
)
from orchestune.claim.ownership import assess_claim_conflicts, build_reservation
from orchestune.claim.preflight import evaluate_claim_preflight
from orchestune.dispatch.locks import describe_conflict, scan_external_locks
from orchestune.labels import StatusLabel
from orchestune.ledger.active_records import (
    ActiveCompletionJournal,
    ActiveWorktreeCore,
    ClaimInfo,
    LaunchInfo,
)
from orchestune.ledger.run_state import ActiveWorktree, RunState
from orchestune.models import IssueRecord, Task
from orchestune.task_metadata import CycleTask, TaskMetadata


def _task(
    issue_number: int,
    footprint: tuple[str, ...] = (),
    *,
    shared_contract: str | None = None,
    writes_shared_contract: bool = False,
    status_labels: tuple[str, ...] = (StatusLabel.QUEUED,),
) -> TaskMetadata:
    return CycleTask.from_task(
        Task(
            issue_number=issue_number,
            subtask_id=f"task-{issue_number}",
            footprint=footprint,
            symbols=(),
            depends_on=(),
            risk=False,
            priority="medium",
            progress_partial=False,
            shared_contract=shared_contract,
            writes_shared_contract=writes_shared_contract,
            status_labels=status_labels,
            created_at="2026-12-03T00:00:00Z",
        )
    )


def _lease_entry(
    issue_number: int,
    footprint: tuple[str, ...],
    *,
    claim_id: str = "remote-claim-1",
    worker_id: str = "remote-host",
    owner_kind: str = "dispatch",
    shared_contract: str | None = None,
    parse_error: str | None = None,
) -> RemoteLeaseEntry:
    ref = lease_ref_for_issue(issue_number)
    if parse_error is not None:
        return RemoteLeaseEntry(
            ref=ref, commit_sha="a" * 40, record=None, parse_error=parse_error
        )
    record = RemoteLeaseRecord(
        schema_version=LEASE_SCHEMA_VERSION,
        issue_number=issue_number,
        parent_issue_number=1952,
        owner_kind=owner_kind,
        claim_id=claim_id,
        worker_id=worker_id,
        footprint=footprint,
        shared_contract=shared_contract,
        acquired_at="2026-12-03T00:00:00Z",
        expires_at="2026-12-03T04:00:00Z",
    )
    return RemoteLeaseEntry(ref=ref, commit_sha="a" * 40, record=record)


def _local_active(
    issue_number: int,
    footprint: tuple[str, ...],
    *,
    owner_kind: str = "interactive",
    claim_id: str = "local-claim-1",
) -> ActiveWorktree:
    return ActiveWorktree.from_records(
        core=ActiveWorktreeCore(
            issue_number=issue_number,
            branch=f"claude/issue-{issue_number}",
            worktree_path=f"/tmp/wt-{issue_number}",
            declared_footprint=footprint,
        ),
        launch=LaunchInfo(),
        claim=ClaimInfo(
            owner_kind=owner_kind,
            claim_id=claim_id,
            reservation_kind="footprint" if footprint else "repository",
        ),
        completion=ActiveCompletionJournal(),
    )


class _StubConflictView:
    def __init__(self, tasks: dict[int, TaskMetadata]) -> None:
        self._tasks = tasks

    def task(self, issue_number: int) -> TaskMetadata | None:
        return self._tasks.get(issue_number)


class _StubLockView:
    def __init__(self, tasks: dict[int, TaskMetadata]) -> None:
        self._tasks = tasks

    def task(self, issue_number: int) -> TaskMetadata | None:
        return self._tasks.get(issue_number)

    def assess_dependencies(self, issue_number: int) -> None:
        return None

    def canonical_branch(self, issue_number: int) -> str | None:
        return None

    def branch_resolution(self, issue_number: int) -> None:
        return None


def test_collect_three_layer_merge_union_and_dedup() -> None:
    run_state = RunState(
        active_worktrees={
            "101": _local_active(
                101, ("a.py",), owner_kind="interactive", claim_id="c101"
            )
        }
    )
    remote_leases = (
        _lease_entry(101, ("a.py", "b.py"), claim_id="c101", owner_kind="dispatch"),
        _lease_entry(102, ("c.py",), claim_id="c102", worker_id="vm-2"),
    )
    in_progress = (
        _task(101, ("d.py",), status_labels=(StatusLabel.IN_PROGRESS,)),
        _task(103, ("e.py",), status_labels=(StatusLabel.IN_PROGRESS,)),
    )

    snapshot = collect_distributed_occupancies(
        run_state=run_state,
        remote_leases=remote_leases,
        in_progress_tasks=in_progress,
        now=datetime(2026, 12, 3, 1, 0, 0, tzinfo=UTC),
    )

    by_issue = {occ.issue_number: occ for occ in snapshot.occupancies}
    assert set(by_issue) == {101, 102, 103}

    # Issue 101: LOCAL_ACTIVE wins source/owner_kind, footprints are unioned
    assert by_issue[101].source is OccupancySource.LOCAL_ACTIVE
    assert by_issue[101].owner_kind == "interactive"
    assert set(by_issue[101].footprint) == {"a.py", "b.py", "d.py"}

    # Issue 102: REMOTE_LEASE
    assert by_issue[102].source is OccupancySource.REMOTE_LEASE
    assert by_issue[102].worker_id == "vm-2"

    # Issue 103: GITHUB_IN_PROGRESS
    assert by_issue[103].source is OccupancySource.GITHUB_IN_PROGRESS
    assert by_issue[103].footprint == ("e.py",)


def test_remote_lease_overlap_and_shared_contract_block_claim_and_dispatch() -> None:
    run_state = RunState()
    remote_leases = (
        _lease_entry(
            200,
            ("orchestune/claim/ownership.py",),
            shared_contract="lease-v1",
            owner_kind="interactive",
        ),
    )
    snapshot = collect_distributed_occupancies(
        run_state=run_state, remote_leases=remote_leases
    )

    # Footprint overlap against remote lease blocks even interactive claim
    candidate_fp = _task(201, ("orchestune/claim/ownership.py",))
    res_fp = build_reservation(
        ClaimRequest(201, OwnerKind.INTERACTIVE, "user-1", owner_token="tok-201"),
        candidate_fp,
    )
    assessment_fp = assess_claim_conflicts(
        res_fp,
        run_state,
        _StubConflictView({201: candidate_fp}),
        distributed=snapshot,
    )
    assert assessment_fp.conflict is not None
    assert assessment_fp.conflict.reason is ClaimConflictReason.FOOTPRINT_OVERLAP

    # Shared contract writer overlap blocks claim
    candidate_sc = _task(
        202,
        ("other/file.py",),
        shared_contract="lease-v1",
        writes_shared_contract=True,
    )
    res_sc = build_reservation(
        ClaimRequest(202, OwnerKind.INTERACTIVE, "user-1", owner_token="tok-202"),
        candidate_sc,
    )
    assessment_sc = assess_claim_conflicts(
        res_sc,
        run_state,
        _StubConflictView({202: candidate_sc}),
        distributed=snapshot,
    )
    assert assessment_sc.conflict is not None
    assert assessment_sc.conflict.reason is ClaimConflictReason.SHARED_CONTRACT

    # Dispatch scan_external_locks detects remote lease overlap and formats remote-lease(#N)
    lock_scan = scan_external_locks(
        [candidate_fp],
        [],
        [],
        [],
        _StubLockView({201: candidate_fp}),
        distributed_occupancies=snapshot,
    )
    assert candidate_fp in lock_scan.to_lock
    assert any(
        "remote-lease(#200)" in describe_conflict(c) for c in lock_scan.conflicts[201]
    )


def test_remote_empty_footprint_and_corrupt_lease_fail_closed() -> None:
    run_state = RunState()
    candidate = _task(301, ("src/app.py",))
    res = build_reservation(
        ClaimRequest(301, OwnerKind.DISPATCH, "dispatch", owner_token="tok-301"),
        candidate,
    )

    # Empty footprint (repository reservation) on remote lease
    repo_snap = collect_distributed_occupancies(
        run_state=run_state,
        remote_leases=(_lease_entry(300, ()),),
    )
    assessment_repo = assess_claim_conflicts(
        res, run_state, _StubConflictView({301: candidate}), distributed=repo_snap
    )
    assert assessment_repo.conflict is not None
    assert assessment_repo.conflict.reason is ClaimConflictReason.REPOSITORY_RESERVATION

    # Corrupt JSON lease -> Fail-Closed
    corrupt_snap = collect_distributed_occupancies(
        run_state=run_state,
        remote_leases=(_lease_entry(302, (), parse_error="invalid lease JSON"),),
    )
    conflicts = find_distributed_conflicts(
        candidate, corrupt_snap, candidate_owner_kind="interactive"
    )
    assert len(conflicts) == 1
    assert conflicts[0].is_unparseable_lease is True

    assessment_corrupt = assess_claim_conflicts(
        res, run_state, _StubConflictView({301: candidate}), distributed=corrupt_snap
    )
    assert assessment_corrupt.conflict is not None
    assert (
        assessment_corrupt.conflict.reason is ClaimConflictReason.REPOSITORY_RESERVATION
    )


def test_preflight_fail_closed_on_read_error_and_remote_conflict() -> None:
    issue = IssueRecord(
        number=401,
        title="Task 401",
        body="```yaml\nsubtask_id: t401\nfootprint: [src/a.py]\n```",
        state="OPEN",
        labels=(StatusLabel.QUEUED.value,),
        created_at="2026-12-03T00:00:00Z",
    )
    err_snap = collect_distributed_occupancies(
        run_state=RunState(), read_error="network timeout"
    )
    decision_err = evaluate_claim_preflight(issue, distributed=err_snap)
    assert decision_err.allowed is False
    assert decision_err.failure is not None
    assert decision_err.failure.reason is ClaimFailureReason.GIT_FETCH_FAILED
    assert "network timeout" in decision_err.failure.message

    conflict_snap = collect_distributed_occupancies(
        run_state=RunState(),
        remote_leases=(_lease_entry(400, ("src/a.py",)),),
    )
    decision_conflict = evaluate_claim_preflight(issue, distributed=conflict_snap)
    assert decision_conflict.allowed is False
    assert decision_conflict.failure is not None
    assert decision_conflict.failure.reason is ClaimFailureReason.CLAIM_CONFLICT


def test_local_interactive_overlap_remains_warning_only() -> None:
    run_state = RunState(
        active_worktrees={
            "500": _local_active(500, ("src/a.py",), owner_kind="interactive")
        }
    )
    candidate = _task(501, ("src/a.py",))
    res = build_reservation(
        ClaimRequest(501, OwnerKind.INTERACTIVE, "user-1", owner_token="tok-501"),
        candidate,
    )
    snapshot = collect_distributed_occupancies(run_state=run_state)

    assessment = assess_claim_conflicts(
        res, run_state, _StubConflictView({501: candidate}), distributed=snapshot
    )
    assert assessment.conflict is None
    assert len(assessment.warnings) == 1
    assert assessment.warnings[0].issue_number == 500


def test_find_distributed_conflicts_boundaries() -> None:
    run_state = RunState(
        active_worktrees={"600": _local_active(600, (), owner_kind="dispatch")}
    )
    in_progress = (
        _task(
            601,
            ("x.py",),
            shared_contract="sc-1",
            writes_shared_contract=True,
            status_labels=(StatusLabel.IN_PROGRESS,),
        ),
        _task(602, (), status_labels=(StatusLabel.IN_PROGRESS,)),
    )
    snap = collect_distributed_occupancies(
        run_state=run_state, in_progress_tasks=in_progress
    )

    cand_sc = _task(603, ("y.py",), shared_contract="sc-1", writes_shared_contract=True)
    conflicts = find_distributed_conflicts(
        cand_sc,
        snap,
        candidate_owner_kind="dispatch",
        ignore_issue_numbers=frozenset({600, 602}),
    )
    assert [c.issue_number for c in conflicts] == [601]

    cand_same = _task(601, ("z.py",))
    same_conflicts = find_distributed_conflicts(
        cand_same,
        snap,
        candidate_owner_kind="dispatch",
        ignore_issue_numbers=frozenset({600, 602}),
    )
    assert [c.issue_number for c in same_conflicts] == [601]

    cand_clean = _task(604, ("clean.py",))
    assert (
        find_distributed_conflicts(
            cand_clean,
            snap,
            candidate_owner_kind="dispatch",
            ignore_issue_numbers=frozenset({600, 602}),
        )
        == ()
    )


def test_merged_local_and_remote_retains_remote_additions() -> None:
    run_state = RunState(
        active_worktrees={
            "700": _local_active(700, ("local.py",), owner_kind="interactive")
        }
    )
    remote_leases = (
        _lease_entry(700, ("local.py", "remote.py"), owner_kind="interactive"),
    )
    snap = collect_distributed_occupancies(
        run_state=run_state, remote_leases=remote_leases
    )

    # Touching only local.py remains warning-only for interactive claims
    cand_local = _task(701, ("local.py",))
    res_local = build_reservation(
        ClaimRequest(701, OwnerKind.INTERACTIVE, "user-1", owner_token="tok-701"),
        cand_local,
    )
    assess_local = assess_claim_conflicts(
        res_local, run_state, _StubConflictView({701: cand_local}), distributed=snap
    )
    assert assess_local.conflict is None
    assert len(assess_local.warnings) == 1

    # Touching remote.py (added only in remote lease) MUST block in ownership, preflight, and dispatch
    cand_remote = _task(702, ("remote.py",))
    res_remote = build_reservation(
        ClaimRequest(702, OwnerKind.INTERACTIVE, "user-1", owner_token="tok-702"),
        cand_remote,
    )
    assess_remote = assess_claim_conflicts(
        res_remote, run_state, _StubConflictView({702: cand_remote}), distributed=snap
    )
    assert assess_remote.conflict is not None
    assert assess_remote.conflict.reason is ClaimConflictReason.FOOTPRINT_OVERLAP

    issue_702 = IssueRecord(
        number=702,
        title="Task 702",
        body="```yaml\nsubtask_id: t702\nfootprint: [remote.py]\n```",
        state="OPEN",
        labels=(StatusLabel.QUEUED.value,),
        created_at="2026-12-03T00:00:00Z",
    )
    preflight_remote = evaluate_claim_preflight(issue_702, distributed=snap)
    assert preflight_remote.allowed is False

    lock_scan = scan_external_locks(
        [cand_remote],
        [],
        [],
        [],
        _StubLockView({702: cand_remote}),
        distributed_occupancies=snap,
    )
    assert cand_remote in lock_scan.to_lock


def test_merged_lease_and_github_preserves_both_shared_contracts() -> None:
    run_state = RunState()
    snap = collect_distributed_occupancies(
        run_state=run_state,
        remote_leases=(_lease_entry(800, ("a.py",), shared_contract="contract-old"),),
        in_progress_tasks=(
            _task(
                800,
                ("a.py",),
                shared_contract="contract-new",
                writes_shared_contract=True,
                status_labels=(StatusLabel.IN_PROGRESS,),
            ),
        ),
    )

    for contract in ("contract-old", "contract-new"):
        cand = _task(
            801, ("disjoint.py",), shared_contract=contract, writes_shared_contract=True
        )
        assert (
            len(
                find_distributed_conflicts(
                    cand, snap, candidate_owner_kind="interactive"
                )
            )
            == 1
        )
        res = build_reservation(
            ClaimRequest(801, OwnerKind.INTERACTIVE, "user-1", owner_token="tok-801"),
            cand,
        )
        assessment = assess_claim_conflicts(
            res, run_state, _StubConflictView({801: cand}), distributed=snap
        )
        assert assessment.conflict is not None
        assert assessment.conflict.reason is ClaimConflictReason.SHARED_CONTRACT
