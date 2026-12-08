"""Tests for `orchestune agent claim --next`, CAS fallback, rollback, and lease sync."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from orchestune.claim import amend as claim_amend_mod
from orchestune.claim import cli as claim_cli_mod
from orchestune.claim import next_selector as next_selector_mod
from orchestune.claim.contracts import (
    ClaimFailure,
    ClaimFailureReason,
    ClaimOutcome,
    ClaimRequest,
    ClaimStage,
    OwnerKind,
)
from orchestune.claim.distributed_footprint import collect_distributed_occupancies
from orchestune.claim.lease_contracts import (
    LEASE_SCHEMA_VERSION,
    LeaseOperationResult,
    LeaseOpStatus,
    RemoteLeaseEntry,
    RemoteLeaseRecord,
    lease_ref_for_issue,
)
from orchestune.claim.next_selector import (
    release_lease_on_complete,
    renew_lease_on_amend,
    select_next_claim_candidate,
)
from orchestune.dependencies.assessment import (
    AssessedDependency,
    DependencyAssessment,
    DependencyState,
)
from orchestune.exit_codes import TaskExitCode
from orchestune.labels import StatusLabel
from orchestune.ledger.run_state import RunState
from orchestune.models import Task
from orchestune.task_metadata import CycleTask, TaskMetadata


def _task(
    issue_number: int,
    footprint: tuple[str, ...] = ("a.py",),
    *,
    priority: str = "medium",
    parent_number: int | None = 1952,
    status_labels: tuple[str, ...] = (StatusLabel.QUEUED,),
    depends_on: tuple[str, ...] = (),
) -> TaskMetadata:
    return CycleTask.from_task(
        Task(
            issue_number=issue_number,
            subtask_id=f"task-{issue_number}",
            footprint=footprint,
            symbols=(),
            depends_on=depends_on,
            risk=False,
            priority=priority,
            progress_partial=False,
            shared_contract=None,
            writes_shared_contract=False,
            status_labels=status_labels,
            created_at="2026-12-03T00:00:00Z",
            parent_number=parent_number,
        )
    )


def _lease_entry(issue_number: int, footprint: tuple[str, ...]) -> RemoteLeaseEntry:
    ref = lease_ref_for_issue(issue_number)
    rec = RemoteLeaseRecord(
        schema_version=LEASE_SCHEMA_VERSION,
        issue_number=issue_number,
        parent_issue_number=1952,
        owner_kind="interactive",
        claim_id=f"claim-{issue_number}",
        worker_id="other-vm",
        footprint=footprint,
        shared_contract=None,
        acquired_at="2026-12-03T00:00:00Z",
        expires_at="2026-12-03T04:00:00Z",
    )
    return RemoteLeaseEntry(ref=ref, commit_sha="a" * 40, record=rec)


def test_select_next_claim_candidate_priority_and_skips() -> None:
    tasks = (
        _task(10, ("x.py",), status_labels=(StatusLabel.IN_PROGRESS,)),
        _task(11, ("y.py",), status_labels=(StatusLabel.BLOCKED,)),
        _task(12, ("conflict.py",), priority="high"),
        _task(13, ("ok1.py",), priority="low"),
        _task(14, ("ok2.py",), priority="high"),
        _task(15, ("dep.py",), priority="high"),
    )
    run_state = RunState()
    distributed = collect_distributed_occupancies(
        run_state=run_state,
        remote_leases=(_lease_entry(12, ("conflict.py",)),),
    )
    assessments = {
        15: DependencyAssessment(
            resolved=(AssessedDependency(10, DependencyState.WAITING),),
            unresolved=(),
        )
    }

    selection = select_next_claim_candidate(
        tasks=tasks,
        run_state=run_state,
        distributed=distributed,
        parent_issue_number=1952,
        dependency_assessments=assessments,
    )
    assert selection.selected is not None
    assert selection.selected.issue_number == 14
    skip_by_issue = {s.issue_number: s.reason for s in selection.skips}
    assert skip_by_issue[10] == "already_in_progress"
    assert skip_by_issue[11] == "blocked"
    assert skip_by_issue[12] == "remote_lease_held"
    assert skip_by_issue[15] == "dependency_unresolved"


def test_cli_next_preview_and_no_eligible_exit_23(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    t1 = _task(201, ("a.py",), priority="high")
    t2 = _task(202, ("b.py",), status_labels=(StatusLabel.BLOCKED,))

    def _fake_claim_next(**kwargs: Any) -> ClaimOutcome:
        if kwargs.get("parent_issue_number") == 9999:
            return ClaimOutcome(
                success=False,
                issue_number=0,
                failure=ClaimFailure(
                    reason=ClaimFailureReason.NO_ELIGIBLE_TASK,
                    message="No eligible queued task found.",
                ),
            )
        return ClaimOutcome(
            success=True,
            issue_number=t1.issue_number,
            claim_id="preview-claim",
            branch="claude/issue-201-task-201",
            base_ref="parent/issue-1952",
            owner_kind=OwnerKind.INTERACTIVE,
            selection_reason="highest_priority_eligible",
        )

    monkeypatch.setattr(claim_cli_mod, "claim_next_task", _fake_claim_next)
    monkeypatch.setattr(claim_cli_mod, "_token_directory", lambda _s: Path("/tmp/tok"))

    rc_ok = claim_cli_mod.main(["--next", "-p", "1952", "--json"])
    assert rc_ok == 0
    payload_ok = json.loads(capsys.readouterr().out)
    assert payload_ok["ok"] is True
    assert payload_ok["issue_number"] == 201
    assert payload_ok["mode"] == "preview"

    rc_empty = claim_cli_mod.main(["--next", "-p", "9999", "--json"])
    assert rc_empty == int(TaskExitCode.NO_ELIGIBLE_TASK)
    payload_empty = json.loads(capsys.readouterr().out)
    assert payload_empty["ok"] is False
    assert payload_empty["exit_code"] == 23
    assert payload_empty["failure_reason"] == "no_eligible_task"
    assert t2.issue_number == 202


def test_claim_next_cas_fallback_and_all_conflict_exit_24(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tasks = (
        _task(301, ("a.py",), priority="high"),
        _task(302, ("b.py",), priority="low"),
    )
    attempted_leases: list[int] = []
    released_leases: list[tuple[int, str]] = []

    def _fake_acquire(
        repo_root: str | Path, record: RemoteLeaseRecord, *, remote: str = "origin"
    ) -> LeaseOperationResult:
        attempted_leases.append(record.issue_number)
        if record.issue_number == 301:
            return LeaseOperationResult(
                status=LeaseOpStatus.CONFLICT,
                ref=lease_ref_for_issue(301),
                detail="race",
            )
        return LeaseOperationResult(
            status=LeaseOpStatus.ACQUIRED,
            ref=lease_ref_for_issue(record.issue_number),
            commit_sha="b" * 40,
            record=record,
        )

    def _fake_release(
        repo_root: str | Path,
        *,
        issue_number: int,
        claim_id: str,
        expected_sha: str | None = None,
        remote: str = "origin",
    ) -> LeaseOperationResult:
        released_leases.append((issue_number, claim_id))
        return LeaseOperationResult(
            status=LeaseOpStatus.RELEASED, ref=lease_ref_for_issue(issue_number)
        )

    monkeypatch.setattr(next_selector_mod, "acquire_remote_lease", _fake_acquire)
    monkeypatch.setattr(next_selector_mod, "release_remote_lease", _fake_release)

    def _fake_claim_fn(req: Any) -> ClaimOutcome:
        return ClaimOutcome(
            success=True,
            issue_number=req.issue_number,
            claim_id="claim-302",
            branch="claude/issue-302-task-302",
            worktree_path=tmp_path / "wt-302",
            base_ref="parent/issue-1952",
            owner_kind=OwnerKind.INTERACTIVE,
            stage=ClaimStage.COMPLETED,
        )

    outcome = next_selector_mod.execute_claim_next(
        repository_root=tmp_path,
        tasks=tasks,
        run_state=RunState(),
        distributed=collect_distributed_occupancies(run_state=RunState()),
        parent_issue_number=1952,
        apply=True,
        ttl_seconds=3600,
        claim_fn=_fake_claim_fn,
    )
    assert outcome.success is True
    assert outcome.issue_number == 302
    assert outcome.lease_ref == "refs/orchestune/leases/issue-302"
    assert attempted_leases == [301, 302]
    assert released_leases == []

    # All candidates conflict -> Exit 24 (REMOTE_LEASE_CONFLICT)
    monkeypatch.setattr(
        next_selector_mod,
        "acquire_remote_lease",
        lambda *_a, **_kw: LeaseOperationResult(
            status=LeaseOpStatus.CONFLICT, ref="refs/orchestune/leases/issue-301"
        ),
    )
    all_conflict = next_selector_mod.execute_claim_next(
        repository_root=tmp_path,
        tasks=tasks,
        run_state=RunState(),
        distributed=collect_distributed_occupancies(run_state=RunState()),
        parent_issue_number=1952,
        apply=True,
        ttl_seconds=3600,
        claim_fn=_fake_claim_fn,
    )
    assert all_conflict.success is False
    assert all_conflict.failure is not None
    assert all_conflict.failure.reason is ClaimFailureReason.REMOTE_LEASE_CONFLICT
    assert int(all_conflict.failure.exit_code) == 24


def test_claim_next_rollback_on_claim_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tasks = (_task(401, ("a.py",)),)
    released: list[tuple[int, str]] = []

    def _fake_release_rec(
        _r: str | Path, *, issue_number: int, claim_id: str, **_kw: Any
    ) -> LeaseOperationResult:
        released.append((issue_number, claim_id))
        return LeaseOperationResult(
            status=LeaseOpStatus.RELEASED, ref=lease_ref_for_issue(issue_number)
        )

    monkeypatch.setattr(
        next_selector_mod,
        "acquire_remote_lease",
        lambda _r, rec, **_kw: LeaseOperationResult(
            status=LeaseOpStatus.ACQUIRED,
            ref=lease_ref_for_issue(rec.issue_number),
            commit_sha="c" * 40,
            record=rec,
        ),
    )
    monkeypatch.setattr(next_selector_mod, "release_remote_lease", _fake_release_rec)

    def _failing_claim(req: Any) -> ClaimOutcome:
        return ClaimOutcome(
            success=False,
            issue_number=req.issue_number,
            failure=ClaimFailure(
                reason=ClaimFailureReason.WORKTREE_CREATION_FAILED,
                message="worktree error",
            ),
        )

    outcome = next_selector_mod.execute_claim_next(
        repository_root=tmp_path,
        tasks=tasks,
        run_state=RunState(),
        distributed=collect_distributed_occupancies(run_state=RunState()),
        parent_issue_number=1952,
        apply=True,
        ttl_seconds=3600,
        claim_fn=_failing_claim,
    )
    assert outcome.success is False
    assert len(released) == 1
    assert released[0][0] == 401


def test_amend_and_complete_lease_hooks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    renewed_calls: list[tuple[int, str, tuple[str, ...]]] = []
    released_calls: list[tuple[int, str]] = []

    def _fake_renew(
        _root: str | Path,
        *,
        issue_number: int,
        claim_id: str,
        updated_record: RemoteLeaseRecord,
        **_kw: Any,
    ) -> LeaseOperationResult:
        renewed_calls.append((issue_number, claim_id, updated_record.footprint))
        return LeaseOperationResult(
            status=LeaseOpStatus.RENEWED,
            ref=lease_ref_for_issue(issue_number),
            commit_sha="e" * 40,
            record=updated_record,
        )

    def _fake_rel(
        _root: str | Path, *, issue_number: int, claim_id: str, **_kw: Any
    ) -> LeaseOperationResult:
        released_calls.append((issue_number, claim_id))
        return LeaseOperationResult(
            status=LeaseOpStatus.RELEASED,
            ref=lease_ref_for_issue(issue_number),
        )

    monkeypatch.setattr(
        next_selector_mod,
        "has_origin_remote",
        lambda _root: True,
    )
    monkeypatch.setattr(
        next_selector_mod,
        "list_remote_refs",
        lambda _root, ref, **_kw: {ref: "d" * 40},
    )
    monkeypatch.setattr(
        next_selector_mod,
        "fetch_remote_ref_blob",
        lambda _root, _ref, _sha, _fn, **_kw: _lease_entry(
            501, ("a.py",)
        ).record.to_canonical_json(),  # type: ignore[union-attr]
    )
    monkeypatch.setattr(next_selector_mod, "renew_remote_lease", _fake_renew)
    monkeypatch.setattr(next_selector_mod, "release_remote_lease", _fake_rel)

    renew_lease_on_amend(
        tmp_path,
        issue_number=501,
        claim_id="claim-501",
        footprint=("a.py", "b.py"),
    )
    assert renewed_calls == [(501, "claim-501", ("a.py", "b.py"))]

    release_lease_on_complete(tmp_path, issue_number=501, claim_id="claim-501")
    assert released_calls == [(501, "claim-501")]
    assert claim_amend_mod is not None
    assert replace is not None


def test_workspace_shared_claim_id_deps_and_repo_wide_occupancy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from orchestune.claim.ownership import build_claim_info
    from orchestune.models import IssueRecord

    dep_parent_issue = IssueRecord(
        number=600,
        title="Dep 600",
        body="```yaml\nsubtask_id: dep-600\nfootprint: [dep.py]\nparent_issue_number: 1952\n```",
        state="OPEN",
        labels=(StatusLabel.QUEUED.value,),
        created_at="2026-12-03T00:00:00Z",
    )
    blocked_by_dep = IssueRecord(
        number=601,
        title="Blocked 601",
        body="```yaml\nsubtask_id: t-601\nfootprint: [ok.py]\ndepends_on: [dep-600]\nparent_issue_number: 1952\n```",
        state="OPEN",
        labels=(StatusLabel.QUEUED.value,),
        created_at="2026-12-03T00:00:00Z",
    )
    other_parent_conflict = IssueRecord(
        number=602,
        title="Conflict 602",
        body="```yaml\nsubtask_id: t-602\nfootprint: [shared.py]\nparent_issue_number: 1952\n```",
        state="OPEN",
        labels=(StatusLabel.QUEUED.value,),
        created_at="2026-12-03T00:00:00Z",
    )
    other_parent_in_prog = IssueRecord(
        number=700,
        title="Other parent 700",
        body="```yaml\nsubtask_id: t-700\nfootprint: [shared.py]\nparent_issue_number: 9999\n```",
        state="OPEN",
        labels=(StatusLabel.IN_PROGRESS.value,),
        created_at="2026-12-03T00:00:00Z",
    )

    class _FakeForge:
        def list_sub_issues(self, parent_issue_number: int) -> list[IssueRecord]:
            assert parent_issue_number == 1952
            return [dep_parent_issue, blocked_by_dep, other_parent_conflict]

        def list_issues_by_label(self, label: str) -> list[IssueRecord]:
            if label == StatusLabel.IN_PROGRESS:
                return [other_parent_in_prog]
            return []

    seen_requests: list[Any] = []
    acquired_claim_ids: list[str] = []

    def _fake_acq(
        _r: str | Path, rec: RemoteLeaseRecord, **_kw: Any
    ) -> LeaseOperationResult:
        acquired_claim_ids.append(rec.claim_id)
        return LeaseOperationResult(
            status=LeaseOpStatus.ACQUIRED,
            ref=lease_ref_for_issue(rec.issue_number),
            commit_sha="f" * 40,
            record=rec,
        )

    monkeypatch.setattr(next_selector_mod, "has_origin_remote", lambda _r: True)
    monkeypatch.setattr(next_selector_mod, "list_remote_leases", lambda _r: ())
    monkeypatch.setattr(next_selector_mod, "acquire_remote_lease", _fake_acq)

    def _claim_fn(req: Any) -> ClaimOutcome:
        seen_requests.append(req)
        info = build_claim_info(req, _task(req.issue_number, ("dep.py",)))
        return ClaimOutcome(
            success=True,
            issue_number=req.issue_number,
            claim_id=info.claim_id,
        )

    outcome = next_selector_mod.run_claim_next_for_workspace(
        repository_root=tmp_path,
        run_state=RunState(),
        forge=_FakeForge(),
        parent_issue_number=1952,
        apply=True,
        ttl_seconds=3600,
        claim_fn=_claim_fn,
    )
    assert outcome.success is True
    # 601 skipped (dependency_unresolved), 602 skipped (other parent's in-progress 700), 600 selected!
    assert outcome.issue_number == 600
    assert len(acquired_claim_ids) == 1
    assert seen_requests[0].claim_id == acquired_claim_ids[0]
    assert outcome.claim_id == acquired_claim_ids[0]
    skip_map = {s.issue_number: s.reason for s in outcome.skips}
    assert skip_map[601] == "dependency_unresolved"
    assert skip_map[602] == "footprint_conflict"


def test_claim_fn_exception_rolls_back_lease_and_reraises(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    released: list[tuple[int, str]] = []

    def _fake_acq(
        _r: str | Path, rec: RemoteLeaseRecord, **_kw: Any
    ) -> LeaseOperationResult:
        return LeaseOperationResult(
            status=LeaseOpStatus.ACQUIRED,
            ref=lease_ref_for_issue(rec.issue_number),
            commit_sha="a" * 40,
            record=rec,
        )

    def _fake_rel(
        _r: str | Path, *, issue_number: int, claim_id: str, **_kw: Any
    ) -> LeaseOperationResult:
        released.append((issue_number, claim_id))
        return LeaseOperationResult(
            status=LeaseOpStatus.RELEASED,
            ref=lease_ref_for_issue(issue_number),
        )

    monkeypatch.setattr(next_selector_mod, "acquire_remote_lease", _fake_acq)
    monkeypatch.setattr(next_selector_mod, "release_remote_lease", _fake_rel)

    def _raising_claim(_req: Any) -> ClaimOutcome:
        raise RuntimeError("boom during claim")

    with pytest.raises(RuntimeError, match="boom during claim"):
        next_selector_mod.execute_claim_next(
            repository_root=tmp_path,
            tasks=[_task(801, ("x.py",))],
            run_state=RunState(),
            distributed=collect_distributed_occupancies(
                run_state=RunState(), remote_leases=()
            ),
            apply=True,
            claim_fn=_raising_claim,
        )

    assert len(released) == 1
    assert released[0][0] == 801


def test_cas_conflict_refreshes_distributed_occupancy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    attempted: list[int] = []

    def _fake_acq(
        _r: str | Path, rec: RemoteLeaseRecord, **_kw: Any
    ) -> LeaseOperationResult:
        attempted.append(rec.issue_number)
        return LeaseOperationResult(
            status=LeaseOpStatus.CONFLICT,
            ref=lease_ref_for_issue(rec.issue_number),
        )

    monkeypatch.setattr(next_selector_mod, "acquire_remote_lease", _fake_acq)

    # After 901 loses CAS, another worker's lease on shared.py is now visible,
    # so 902 (which shares shared.py) must not be attempted.
    refreshed = collect_distributed_occupancies(
        run_state=RunState(),
        remote_leases=(_lease_entry(999, ("shared.py",)),),
    )
    refresh_calls = 0

    def _refresh() -> next_selector_mod.DistributedOccupancySnapshot:
        nonlocal refresh_calls
        refresh_calls += 1
        return refreshed

    outcome = next_selector_mod._execute_with_context(
        repository_root=tmp_path,
        ctx=next_selector_mod._SelectionContext(
            tasks=[_task(901, ("a.py",)), _task(902, ("shared.py",))],
            run_state=RunState(),
            distributed=collect_distributed_occupancies(
                run_state=RunState(), remote_leases=()
            ),
        ),
        apply=True,
        claim_fn=lambda req: ClaimOutcome(success=True, issue_number=req.issue_number),
        refresh_distributed=_refresh,
    )
    assert outcome.success is False
    assert outcome.failure is not None
    assert outcome.failure.reason is ClaimFailureReason.REMOTE_LEASE_CONFLICT
    assert attempted == [901]
    assert refresh_calls == 1


def test_workspace_fetches_cross_parent_native_depends_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from orchestune.models import IssueRecord

    cross_parent_done = IssueRecord(
        number=777,
        title="Done cross-parent dep",
        body="```yaml\nsubtask_id: ext-777\nfootprint: [ext.py]\nparent_issue_number: 8888\n```",
        state="CLOSED",
        labels=(StatusLabel.DONE.value,),
        created_at="2026-12-03T00:00:00Z",
    )
    candidate = IssueRecord(
        number=778,
        title="Candidate 778",
        body="```yaml\nsubtask_id: t-778\nfootprint: [cand.py]\nparent_issue_number: 1952\n```",
        state="OPEN",
        labels=(StatusLabel.QUEUED.value,),
        created_at="2026-12-03T00:00:00Z",
        blocked_by=(777,),
    )
    fetched_ids: list[int] = []

    class _FakeForge:
        def list_sub_issues(self, parent_issue_number: int) -> list[IssueRecord]:
            return [candidate] if parent_issue_number == 1952 else []

        def list_issues_by_label(self, _label: str) -> list[IssueRecord]:
            return []

        def get_issue(self, issue_number: int) -> IssueRecord:
            fetched_ids.append(issue_number)
            assert issue_number == 777
            return cross_parent_done

    monkeypatch.setattr(next_selector_mod, "has_origin_remote", lambda _r: True)
    monkeypatch.setattr(next_selector_mod, "list_remote_leases", lambda _r: ())

    outcome = next_selector_mod.run_claim_next_for_workspace(
        repository_root=tmp_path,
        run_state=RunState(),
        forge=_FakeForge(),
        parent_issue_number=1952,
        apply=False,
        ttl_seconds=3600,
        claim_fn=lambda req: ClaimOutcome(success=True, issue_number=req.issue_number),
    )
    assert outcome.success is True
    assert outcome.issue_number == 778
    assert fetched_ids == [777]


def test_post_acquisition_overlap_yields_to_lower_issue_and_falls_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    acquired: list[int] = []
    released: list[int] = []

    def _fake_acq(
        _r: str | Path, rec: RemoteLeaseRecord, **_kw: Any
    ) -> LeaseOperationResult:
        acquired.append(rec.issue_number)
        return LeaseOperationResult(
            status=LeaseOpStatus.ACQUIRED,
            ref=lease_ref_for_issue(rec.issue_number),
            commit_sha="b" * 40,
            record=rec,
        )

    def _fake_rel(
        _r: str | Path, *, issue_number: int, claim_id: str, **_kw: Any
    ) -> LeaseOperationResult:
        released.append(issue_number)
        return LeaseOperationResult(
            status=LeaseOpStatus.RELEASED,
            ref=lease_ref_for_issue(issue_number),
        )

    monkeypatch.setattr(next_selector_mod, "acquire_remote_lease", _fake_acq)
    monkeypatch.setattr(next_selector_mod, "release_remote_lease", _fake_rel)

    # Issue 100 (other parent) acquired shared.py concurrently right before post-acq check.
    post_acq_snap = collect_distributed_occupancies(
        run_state=RunState(),
        remote_leases=(_lease_entry(100, ("shared.py",)),),
    )
    claimed: list[int] = []

    def _claim(req: Any) -> ClaimOutcome:
        claimed.append(req.issue_number)
        return ClaimOutcome(success=True, issue_number=req.issue_number)

    outcome = next_selector_mod._execute_with_context(
        repository_root=tmp_path,
        ctx=next_selector_mod._SelectionContext(
            tasks=[_task(200, ("shared.py",)), _task(201, ("other.py",))],
            run_state=RunState(),
            distributed=collect_distributed_occupancies(
                run_state=RunState(), remote_leases=()
            ),
        ),
        apply=True,
        claim_fn=_claim,
        refresh_distributed=lambda: post_acq_snap,
    )
    assert outcome.success is True
    assert outcome.issue_number == 201
    assert acquired == [200, 201]
    assert released == [200]
    assert claimed == [201]


def test_fetch_remote_ref_blob_uses_no_write_fetch_head(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from orchestune.infra import git_cli

    calls: list[list[str]] = []

    class _FakeCompleted:
        def __init__(self, stdout: str = "") -> None:
            self.stdout = stdout

    def _fake_run_git(args: list[str], **_kw: Any) -> _FakeCompleted:
        calls.append(list(args))
        return _FakeCompleted(stdout="{}")

    monkeypatch.setattr(git_cli, "run_git", _fake_run_git)
    out = git_cli.fetch_remote_ref_blob(
        tmp_path,
        "refs/orchestune/leases/issue-1",
        "a" * 40,
        "lease.json",
    )
    assert out == "{}"
    assert calls[0][0] == "fetch"
    assert "--no-write-fetch-head" in calls[0]


def test_post_acquisition_refresh_exception_rolls_back_lease(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    released: list[int] = []

    def _fake_acq(
        _r: str | Path, rec: RemoteLeaseRecord, **_kw: Any
    ) -> LeaseOperationResult:
        return LeaseOperationResult(
            status=LeaseOpStatus.ACQUIRED,
            ref=lease_ref_for_issue(rec.issue_number),
            commit_sha="c" * 40,
            record=rec,
        )

    def _fake_rel(
        _r: str | Path, *, issue_number: int, claim_id: str, **_kw: Any
    ) -> LeaseOperationResult:
        released.append(issue_number)
        return LeaseOperationResult(
            status=LeaseOpStatus.RELEASED,
            ref=lease_ref_for_issue(issue_number),
        )

    monkeypatch.setattr(next_selector_mod, "acquire_remote_lease", _fake_acq)
    monkeypatch.setattr(next_selector_mod, "release_remote_lease", _fake_rel)

    def _failing_refresh() -> next_selector_mod.DistributedOccupancySnapshot:
        raise RuntimeError("github api unavailable")

    with pytest.raises(RuntimeError, match="github api unavailable"):
        next_selector_mod._execute_with_context(
            repository_root=tmp_path,
            ctx=next_selector_mod._SelectionContext(
                tasks=[_task(205, ("a.py",))],
                run_state=RunState(),
                distributed=collect_distributed_occupancies(
                    run_state=RunState(), remote_leases=()
                ),
            ),
            apply=True,
            claim_fn=lambda req: ClaimOutcome(
                success=True, issue_number=req.issue_number
            ),
            refresh_distributed=_failing_refresh,
        )

    assert released == [205]


def test_claim_next_preview_surfaces_existing_open_pr_and_rollback_context(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from orchestune.models import IssueRecord, PrRecord

    candidate = IssueRecord(
        number=780,
        title="Rolled back task 780",
        body="```yaml\nsubtask_id: t-780\nfootprint: [cand.py]\nparent_issue_number: 1952\n```",
        state="OPEN",
        labels=(StatusLabel.QUEUED.value,),
        created_at="2026-12-03T00:00:00Z",
    )
    existing_pr = PrRecord(
        number=456,
        head_ref="claude/issue-780-t-780",
        changed_files=("cand.py",),
        base_ref="parent/issue-1952",
        state="OPEN",
        is_cross_repository=False,
        head_sha="d" * 40,
    )

    class _FakeForge:
        def list_sub_issues(self, parent_issue_number: int) -> list[IssueRecord]:
            return [candidate] if parent_issue_number == 1952 else []

        def list_issues_by_label(self, _label: str) -> list[IssueRecord]:
            return []

        def list_open_prs(self) -> list[PrRecord]:
            return [existing_pr]

        def list_all_issue_comments(self, issue_number: int) -> list[dict[str, Any]]:
            assert issue_number == 780
            return [
                {
                    "body": (
                        "仮マージCIでエラーが検出されたため、マージを取り消し差し戻しました。\n"
                        "理由: pytest failed in test_claim_next.py\n"
                    )
                }
            ]

    monkeypatch.setattr(next_selector_mod, "has_origin_remote", lambda _r: True)
    monkeypatch.setattr(next_selector_mod, "list_remote_leases", lambda _r: ())

    outcome = next_selector_mod.run_claim_next_for_workspace(
        repository_root=tmp_path,
        run_state=RunState(),
        forge=_FakeForge(),
        parent_issue_number=1952,
        apply=False,
        ttl_seconds=3600,
        claim_fn=lambda req: ClaimOutcome(success=True, issue_number=req.issue_number),
    )
    assert outcome.success is True
    assert outcome.issue_number == 780
    assert outcome.branch == "claude/issue-780-t-780"
    assert outcome.existing_pr_number == 456
    assert outcome.existing_pr_branch == "claude/issue-780-t-780"
    assert outcome.existing_pr_head_sha == "d" * 40
    assert outcome.existing_pr_rollback_reason is not None
    assert "pytest failed" in outcome.existing_pr_rollback_reason


def test_claim_next_cli_json_and_text_emit_existing_pr_fields(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _fake_claim_next(**_kwargs: Any) -> ClaimOutcome:
        return ClaimOutcome(
            success=True,
            issue_number=780,
            claim_id="claim-780",
            branch="claude/issue-780-t-780",
            worktree_path=Path("/tmp/wt-780"),
            base_ref="parent/issue-1952",
            owner_kind=OwnerKind.INTERACTIVE,
            existing_pr_number=456,
            existing_pr_branch="claude/issue-780-t-780",
            existing_pr_head_sha="d" * 40,
            existing_pr_rollback_reason="理由: pytest failed",
        )

    monkeypatch.setattr(claim_cli_mod, "claim_next_task", _fake_claim_next)
    monkeypatch.setattr(claim_cli_mod, "_token_directory", lambda _s: Path("/tmp/tok"))

    rc_json = claim_cli_mod.main(["--next", "-p", "1952", "--apply", "--json"])
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["existing_pr_number"] == 456
    assert payload["existing_pr_branch"] == "claude/issue-780-t-780"
    assert payload["existing_pr_head_sha"] == "d" * 40
    assert payload["existing_pr_rollback_reason"] == "理由: pytest failed"

    rc_text = claim_cli_mod.main(["--next", "-p", "1952", "--apply"])
    assert rc_text == 0
    stdout = capsys.readouterr().out
    assert "Existing PR: #456 (branch: claude/issue-780-t-780)" in stdout
    assert "Rollback context: 理由: pytest failed" in stdout


@pytest.mark.integration
def test_claim_next_apply_adopts_existing_pr_branch_and_syncs_stale_local_branch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import subprocess

    from orchestune.claim.service import claim_task
    from orchestune.models import IssueRecord, PrRecord

    origin = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True
    )
    (repo / "README.md").write_text("init\n")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", str(origin)], check=True
    )
    subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "main"], check=True)

    # Create parent/issue-1952 and existing PR branch with a newer commit on origin.
    subprocess.run(
        ["git", "-C", str(repo), "checkout", "-b", "parent/issue-1952"], check=True
    )
    subprocess.run(
        ["git", "-C", str(repo), "push", "-u", "origin", "parent/issue-1952"],
        check=True,
    )
    pr_branch = "claude/issue-781-t-781"
    subprocess.run(["git", "-C", str(repo), "checkout", "-b", pr_branch], check=True)
    (repo / "stale.txt").write_text("v1\n")
    subprocess.run(["git", "-C", str(repo), "add", "stale.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "v1"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "push", "-u", "origin", pr_branch], check=True
    )

    # Advance origin/<pr_branch> via a temporary clone while local repo stays stale at v1.
    other = tmp_path / "other"
    subprocess.run(["git", "clone", str(origin), str(other)], check=True)
    subprocess.run(["git", "-C", str(other), "config", "user.name", "Test"], check=True)
    subprocess.run(
        ["git", "-C", str(other), "config", "user.email", "t@example.com"], check=True
    )
    subprocess.run(["git", "-C", str(other), "checkout", pr_branch], check=True)
    (other / "remote_fix.txt").write_text("v2\n")
    subprocess.run(["git", "-C", str(other), "add", "remote_fix.txt"], check=True)
    subprocess.run(["git", "-C", str(other), "commit", "-m", "v2"], check=True)
    subprocess.run(["git", "-C", str(other), "push", "origin", pr_branch], check=True)
    remote_sha = subprocess.check_output(
        ["git", "-C", str(other), "rev-parse", "HEAD"], text=True
    ).strip()

    subprocess.run(["git", "-C", str(repo), "checkout", "main"], check=True)

    candidate = IssueRecord(
        number=781,
        title="Rolled back task 781",
        body="```yaml\nsubtask_id: t-781\nfootprint: [remote_fix.txt]\nparent_issue_number: 1952\n```",
        state="OPEN",
        labels=(StatusLabel.QUEUED.value,),
        created_at="2026-12-03T00:00:00Z",
    )
    existing_pr = PrRecord(
        number=457,
        head_ref=pr_branch,
        changed_files=("remote_fix.txt",),
        base_ref="parent/issue-1952",
        state="OPEN",
        is_cross_repository=False,
        head_sha=remote_sha,
    )

    class _FakeForge:
        def list_sub_issues(self, parent_issue_number: int) -> list[IssueRecord]:
            return [candidate] if parent_issue_number == 1952 else []

        def list_issues_by_label(self, _label: str) -> list[IssueRecord]:
            return []

        def get_issue(self, issue_number: int) -> IssueRecord | None:
            return candidate if issue_number == 781 else None

        def list_open_prs(self) -> list[PrRecord]:
            return [existing_pr]

        def list_all_issue_comments(self, _issue_number: int) -> list[dict[str, Any]]:
            return [
                {
                    "body": "仮マージCIでエラーが検出されたため差し戻しました。\n理由: ruff failed"
                }
            ]

        def add_label(self, issue_number: int, label: str) -> None:
            pass

        def remove_label(self, issue_number: int, label: str) -> None:
            pass

        def add_comment(self, issue_number: int, body: str) -> None:
            pass

        def update_issue_body(self, issue_number: int, body: str) -> None:
            pass

        def get_authenticated_user(self) -> str:
            return "worker"

    monkeypatch.setattr(next_selector_mod, "list_remote_leases", lambda _r: ())
    monkeypatch.setattr(
        next_selector_mod,
        "acquire_remote_lease",
        lambda _r, rec, **_kw: LeaseOperationResult(
            status=LeaseOpStatus.ACQUIRED,
            ref=lease_ref_for_issue(rec.issue_number),
            commit_sha="e" * 40,
            record=rec,
        ),
    )

    state_path = repo / ".orchestune" / "run_state.json"
    forge = _FakeForge()
    outcome = next_selector_mod.claim_next_task(
        parent_issue_number=1952,
        apply=True,
        state_path=state_path,
        forge=cast(Any, forge),
        cwd=repo,
        claim_task_fn=claim_task,
    )
    assert outcome.success is True, outcome.failure
    assert outcome.branch == pr_branch
    assert outcome.existing_pr_number == 457
    assert outcome.existing_pr_branch == pr_branch
    assert outcome.worktree_path is not None
    wt_head = subprocess.check_output(
        ["git", "-C", str(outcome.worktree_path), "rev-parse", "HEAD"], text=True
    ).strip()
    assert wt_head == remote_sha


@pytest.mark.integration
def test_claim_next_divergent_local_branch_fails_closed_preserving_local_commits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import subprocess

    from orchestune.claim.service import claim_task
    from orchestune.models import IssueRecord, PrRecord

    origin = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True
    )
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", str(origin)], check=True
    )
    subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "main"], check=True)

    pr_branch = "claude/issue-782-t-782"
    subprocess.run(["git", "-C", str(repo), "checkout", "-b", pr_branch], check=True)
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "base.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "base"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "push", "-u", "origin", pr_branch], check=True
    )

    # Advance remote via another clone
    other = tmp_path / "other"
    subprocess.run(["git", "clone", str(origin), str(other)], check=True)
    subprocess.run(["git", "-C", str(other), "config", "user.name", "Test"], check=True)
    subprocess.run(
        ["git", "-C", str(other), "config", "user.email", "t@example.com"], check=True
    )
    subprocess.run(["git", "-C", str(other), "checkout", pr_branch], check=True)
    (other / "remote.txt").write_text("remote\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(other), "add", "remote.txt"], check=True)
    subprocess.run(["git", "-C", str(other), "commit", "-m", "remote"], check=True)
    subprocess.run(["git", "-C", str(other), "push", "origin", pr_branch], check=True)
    remote_sha = subprocess.check_output(
        ["git", "-C", str(other), "rev-parse", "HEAD"], text=True
    ).strip()

    # Create unpushed local commit on the same branch so local diverges from origin
    (repo / "local_only.txt").write_text("local\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "local_only.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "local"], check=True)
    local_sha = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    ).strip()
    subprocess.run(["git", "-C", str(repo), "checkout", "main"], check=True)

    issue = IssueRecord(
        number=782,
        title="Divergent branch task",
        body="```yaml\nsubtask_id: t-782\nfootprint: [remote.txt]\n```",
        state="OPEN",
        labels=(StatusLabel.QUEUED.value,),
        created_at="2026-12-03T00:00:00Z",
    )
    existing_pr = PrRecord(
        number=458,
        head_ref=pr_branch,
        changed_files=("remote.txt",),
        base_ref="main",
        state="OPEN",
        is_cross_repository=False,
        head_sha=remote_sha,
    )

    class _FakeForge:
        def get_issue(self, issue_number: int) -> IssueRecord | None:
            return issue if issue_number == 782 else None

        def list_open_prs(self) -> list[PrRecord]:
            return [existing_pr]

        def list_all_issue_comments(self, _issue_number: int) -> list[dict[str, Any]]:
            return []

    outcome = claim_task(
        ClaimRequest(
            issue_number=782, state_path=repo / ".orchestune" / "run_state.json"
        ),
        forge=cast(Any, _FakeForge()),
        cwd=repo,
    )
    assert outcome.success is False
    assert outcome.failure is not None
    assert outcome.failure.reason is ClaimFailureReason.CLAIM_CONFLICT
    assert outcome.failure.conflicting_branch == pr_branch
    preserved_sha = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", f"refs/heads/{pr_branch}"], text=True
    ).strip()
    assert preserved_sha == local_sha
