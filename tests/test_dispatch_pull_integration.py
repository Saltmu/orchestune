"""Tests for Issue #2052: dispatch-pull-integration."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from orchestune.claim.lease_contracts import (
    LEASE_SCHEMA_VERSION,
    LeaseOperationResult,
    LeaseOpStatus,
    RemoteLeaseEntry,
    RemoteLeaseRecord,
    lease_ref_for_issue,
)
from orchestune.config_contracts import ConfigError
from orchestune.dispatch.config.loader import load_and_resolve_config
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.report import CycleReport
from orchestune.dispatch.gc.handoff import GcRequest
from orchestune.dispatch.gc_service import run_handoff_gc
from orchestune.dispatch.locks import ExternalLockScanResult
from orchestune.dispatch.loop import (
    CycleExecutionOutcome,
    DispatchLoopOptions,
    PhaseStatus,
    run_dispatch_loop,
)
from orchestune.dispatch.phase import gc as gc_phase_mod
from orchestune.dispatch.phase import scheduling as scheduling_mod
from orchestune.dispatch.scoring import SchedulingResult
from orchestune.integrator.tasks import load_integration_tasks
from orchestune.labels import StatusLabel
from orchestune.ledger.run_state import RunState
from orchestune.models import IssueRecord, PrRecord
from orchestune.task_metadata import CycleTask, TaskMetadata

pytestmark = pytest.mark.integration


def _task(issue_number: int, footprint: tuple[str, ...]) -> CycleTask:
    return CycleTask(
        issue_number=issue_number,
        subtask_id=f"t-{issue_number}",
        footprint=footprint,
        symbols=(),
        status_labels=(StatusLabel.QUEUED,),
        issue_state="OPEN",
        parent_number=1952,
        risk=False,
        priority="medium",
        progress_partial=False,
        created_at="2026-12-03T00:00:00Z",
    )


def _lease_entry(
    issue_number: int,
    footprint: tuple[str, ...],
    *,
    expired: bool = False,
    ttl_seconds: int = 3600,
    corrupt: bool = False,
) -> RemoteLeaseEntry:
    ref = lease_ref_for_issue(issue_number)
    if corrupt:
        return RemoteLeaseEntry(
            ref=ref,
            commit_sha="d" * 40,
            record=None,
            parse_error="invalid json",
        )
    now = datetime.now(UTC)
    acquired = now - timedelta(seconds=ttl_seconds + 600 if expired else 60)
    expires = acquired + timedelta(seconds=ttl_seconds)
    rec = RemoteLeaseRecord(
        schema_version=LEASE_SCHEMA_VERSION,
        issue_number=issue_number,
        parent_issue_number=1952,
        owner_kind="interactive",
        claim_id=f"claim-{issue_number}",
        worker_id="worker-a",
        footprint=footprint,
        shared_contract=None,
        acquired_at=acquired.isoformat().replace("+00:00", "Z"),
        expires_at=expires.isoformat().replace("+00:00", "Z"),
    )
    return RemoteLeaseEntry(ref=ref, commit_sha="a" * 40, record=rec)


def test_remote_lease_ttl_validation_rejects_under_60(
    tmp_path: Path, fake_forge: Any
) -> None:
    with pytest.raises(ValueError, match="remote_lease_ttl_seconds"):
        DispatcherConfig(
            parent_issue_number=1952,
            remote_lease_ttl_seconds=59,
            events_log_path=tmp_path / "events.jsonl",
            forge=fake_forge,
        )

    with pytest.raises((ConfigError, ValueError)):
        load_and_resolve_config(
            ["-p", "1952"],
            cwd=tmp_path,
            forge=fake_forge,
            load_config_fn=lambda _p: {"remote-lease-ttl-seconds": 30},
        )


def test_integrate_only_allows_apply_without_unsafe_flag_and_skips_launches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_forge: Any
) -> None:
    # Even with a local CLI target on PATH, --integrate-only --apply succeeds
    # without --allow-unsafe-agent-execution.
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    cfg = load_and_resolve_config(
        ["-p", "1952", "--apply", "--integrate-only", "--dispatch-target", "codex-cli"],
        cwd=tmp_path,
        forge=fake_forge,
        load_config_fn=lambda _p: {},
    )
    assert cfg.integrate_only is True
    assert cfg.apply is True

    # TOML integrate-only = true also works.
    cfg_toml = load_and_resolve_config(
        ["-p", "1952", "--apply", "--dispatch-target", "codex-cli"],
        cwd=tmp_path,
        forge=fake_forge,
        load_config_fn=lambda _p: {"integrate-only": True},
    )
    assert cfg_toml.integrate_only is True

    class _FakeCtx:
        config = cfg
        launched: list[int] = []

        def queued_tasks(self) -> tuple[TaskMetadata, ...]:
            return (_task(101, ("a.py",)),)

        def tasks(self) -> tuple[TaskMetadata, ...]:
            return (_task(101, ("a.py",)),)

        def launch_tasks(
            self, selected: Any, _bases: Any, _cands: Any
        ) -> tuple[Any, ...]:
            self.launched.extend(t.issue_number for t in selected)
            return ()

    fake_ctx = _FakeCtx()
    result = scheduling_mod.run_scheduling_phase(
        fake_ctx,  # type: ignore[arg-type]
        ExternalLockScanResult(to_lock=[], to_unlock=[]),
        [],
    )
    assert result.selected == []
    assert result.quota_slots_available == 0
    assert fake_ctx.launched == []
    assert any(s.reason == "integrate_only" for s in result.skips)


def test_integrate_only_loop_waits_for_pull_workers_until_parent_done(
    tmp_path: Path,
) -> None:
    queued_child = IssueRecord(
        number=101,
        title="Pull task 101",
        body="```yaml\nsubtask_id: t-101\nfootprint: [a.py]\nparent_issue_number: 1952\n```",
        state="OPEN",
        labels=(StatusLabel.QUEUED.value,),
        created_at="2026-12-03T00:00:00Z",
    )
    in_progress_child = IssueRecord(
        number=102,
        title="Pull task 102",
        body="```yaml\nsubtask_id: t-102\nfootprint: [b.py]\nparent_issue_number: 1952\n```",
        state="OPEN",
        labels=(StatusLabel.IN_PROGRESS.value,),
        created_at="2026-12-03T00:00:00Z",
    )

    class _FakeForge:
        def find_children_by_parent(self, _parent: int) -> list[IssueRecord]:
            return [queued_child, in_progress_child]

    cfg = DispatcherConfig(
        parent_issue_number=1952,
        apply=True,
        integrate_only=True,
        run_state_path=tmp_path / "run_state.json",
        events_log_path=tmp_path / "events.jsonl",
        forge=_FakeForge(),  # type: ignore[arg-type]
    )
    cycle_count = 0

    def _run_cycle(_cfg: DispatcherConfig) -> CycleExecutionOutcome:
        nonlocal cycle_count
        cycle_count += 1
        report = CycleReport(
            selected=[],
            quota_slots_available=0,
            lock_changes={},
            deviation_events=[],
            completion_events=[],
            promotion_events=[],
            applied=True,
        )
        integ = (
            {"status": "parent_completed"}
            if cycle_count >= 3
            else {"status": "no_done_tasks"}
        )
        post_cycle = (
            [
                SimpleNamespace(
                    phase_name="process_parent_completion",
                    status=PhaseStatus.SUCCESS,
                    report={"status": "parent_closed"},
                )
            ]
            if cycle_count >= 3
            else []
        )
        return CycleExecutionOutcome(
            exit_code=0,
            run_result=SimpleNamespace(
                report=report,
                pre_integration_report=None,
                integrator_run_report=integ,
                scheduling_deferred_reason=None,
                post_cycle_results=post_cycle,
            ),
        )

    stop = run_dispatch_loop(
        cfg,
        DispatchLoopOptions(interval=1, max_cycles=5, max_duration_seconds=60),
        run_cycle=_run_cycle,
    )
    assert stop == 0
    assert cycle_count == 3


class _FakeSchedulingCtx:
    def __init__(
        self, cfg: DispatcherConfig, tasks_seq: tuple[TaskMetadata, ...]
    ) -> None:
        self.config = cfg
        self._tasks_seq = tasks_seq
        self.launched_batches: list[list[int]] = []

    def tasks(self) -> tuple[TaskMetadata, ...]:
        return self._tasks_seq

    def task(self, issue_number: int) -> TaskMetadata | None:
        return {t.issue_number: t for t in self._tasks_seq}.get(issue_number)

    def queued_tasks(self) -> tuple[TaskMetadata, ...]:
        return self._tasks_seq

    def blocked_tasks(self) -> tuple[TaskMetadata, ...]:
        return ()

    def in_progress_tasks(self) -> tuple[TaskMetadata, ...]:
        return ()

    def is_prior_merge_held(self, _n: int) -> bool:
        return False

    def launch_fact(self, _n: int) -> None:
        return None

    def run_state(self) -> RunState:
        return RunState()

    def assess_dependencies(self, _n: int) -> Any:
        return SimpleNamespace(unresolved=(), resolved=())

    def is_stack_eligible(self, _t: Any) -> Any:
        return SimpleNamespace(
            eligible=True, reason="", blocking_issue_number=None, assessment=None
        )

    def dependency_view(self) -> Any:
        return self

    def select_tasks(self, cands: tuple[TaskMetadata, ...]) -> SchedulingResult:
        return SchedulingResult(
            selected=list(cands), decisions=[], quota_slots_available=2
        )

    def launch_tasks(
        self, selected: tuple[TaskMetadata, ...], _bases: Any, _cands: Any
    ) -> tuple[TaskMetadata, ...]:
        self.launched_batches.append([t.issue_number for t in selected])
        return selected


def test_push_scheduling_checks_distributed_occupancy_and_acquires_lease_with_conflict_skip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_forge: Any
) -> None:
    cfg = DispatcherConfig(
        parent_issue_number=1952,
        apply=True,
        remote_lease_ttl_seconds=1800,
        run_state_path=tmp_path / "run_state.json",
        events_log_path=tmp_path / "events.jsonl",
        forge=fake_forge,
    )
    t1 = _task(201, ("occupied.py",))
    t2 = _task(202, ("raced.py",))
    t3 = _task(203, ("free.py",))

    monkeypatch.setattr(scheduling_mod, "has_origin_remote", lambda _r: True)
    monkeypatch.setattr(
        scheduling_mod,
        "list_remote_leases",
        lambda _r: (_lease_entry(999, ("occupied.py",)),),
    )
    acquired: list[tuple[int, str, str]] = []

    def _fake_acq(
        _r: str | Path, rec: RemoteLeaseRecord, **_kw: Any
    ) -> LeaseOperationResult:
        acquired.append((rec.issue_number, rec.owner_kind, rec.expires_at))
        if rec.issue_number == 202:
            return LeaseOperationResult(
                status=LeaseOpStatus.CONFLICT,
                ref=lease_ref_for_issue(rec.issue_number),
            )
        return LeaseOperationResult(
            status=LeaseOpStatus.ACQUIRED,
            ref=lease_ref_for_issue(rec.issue_number),
            commit_sha="b" * 40,
            record=rec,
        )

    monkeypatch.setattr(scheduling_mod, "acquire_remote_lease", _fake_acq)
    fake_ctx = _FakeSchedulingCtx(cfg, (t1, t2, t3))
    result = scheduling_mod.run_scheduling_phase(
        fake_ctx,  # type: ignore[arg-type]
        ExternalLockScanResult(to_lock=[], to_unlock=[]),
        [],
    )
    # 201 skipped due to remote lease occupancy; 202 conflicted on CAS; 203 launched!
    assert [t.issue_number for t in result.selected] == [203]
    assert fake_ctx.launched_batches == [[203]]
    assert [(n, k) for n, k, _ in acquired] == [(202, "dispatch"), (203, "dispatch")]
    reasons = {s.issue_number: s.reason for s in result.skips}
    assert reasons[202] == "remote_lease_conflict"
    assert 201 in reasons


def test_load_integration_tasks_works_with_empty_local_run_state(
    tmp_path: Path,
) -> None:
    done_pull_issue = IssueRecord(
        number=301,
        title="Pull done 301",
        body="```yaml\nsubtask_id: pull-301\nfootprint: [p.py]\nparent_issue_number: 1952\n```",
        state="OPEN",
        labels=(StatusLabel.DONE.value,),
        created_at="2026-12-03T00:00:00Z",
    )

    class _FakeForge:
        def list_issues_by_label(self, label: str, **_kw: Any) -> list[IssueRecord]:
            if label == StatusLabel.DONE:
                return [done_pull_issue]
            return []

    assert not (tmp_path / "run_state.json").exists()
    sorted_done, unparsable, _states = load_integration_tasks(
        1952,
        forge=_FakeForge(),  # type: ignore[arg-type]
    )
    assert [t.issue_number for t in sorted_done] == [301]
    assert unparsable == []


def test_gc_expired_remote_leases_fail_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    now = datetime.now(UTC)
    recent_iso = (now - timedelta(seconds=60)).isoformat().replace("+00:00", "Z")
    stale_iso = (now - timedelta(hours=10)).isoformat().replace("+00:00", "Z")

    entries = (
        _lease_entry(401, ("a.py",), expired=False),
        _lease_entry(402, ("b.py",), expired=True),
        _lease_entry(403, ("c.py",), expired=True),
        _lease_entry(404, ("d.py",), expired=True),
        _lease_entry(405, ("e.py",), corrupt=True),
    )

    issues_by_num = {
        401: IssueRecord(
            number=401,
            title="Active",
            body="",
            state="OPEN",
            labels=(StatusLabel.IN_PROGRESS.value,),
            created_at=recent_iso,
        ),
        402: IssueRecord(
            number=402,
            title="Done",
            body="",
            state="CLOSED",
            labels=(StatusLabel.DONE.value,),
            created_at=stale_iso,
        ),
        403: IssueRecord(
            number=403,
            title="Active PR",
            body="",
            state="OPEN",
            labels=(StatusLabel.IN_PROGRESS.value,),
            created_at=stale_iso,
        ),
        404: IssueRecord(
            number=404,
            title="Stale PR",
            body="",
            state="OPEN",
            labels=(StatusLabel.IN_PROGRESS.value,),
            created_at=stale_iso,
        ),
    }
    prs = (
        PrRecord(
            number=1403,
            head_ref="claude/issue-403-a",
            changed_files=(),
            created_at=recent_iso,
            closes_issue_numbers=(403,),
            base_ref="parent/issue-1952",
            state="OPEN",
            title="PR 403",
        ),
        PrRecord(
            number=1404,
            head_ref="claude/issue-404-b",
            changed_files=(),
            created_at=stale_iso,
            closes_issue_numbers=(404,),
            base_ref="parent/issue-1952",
            state="OPEN",
            title="PR 404",
        ),
    )

    class _FakeForge:
        def get_issue(self, issue_number: int) -> IssueRecord:
            return issues_by_num[issue_number]

        def list_open_prs(self) -> list[PrRecord]:
            return list(prs)

    monkeypatch.setattr(gc_phase_mod, "has_origin_remote", lambda _r: True)
    monkeypatch.setattr(gc_phase_mod, "list_remote_leases", lambda _r: entries)
    released: list[tuple[int, str]] = []

    def _fake_rel(
        _r: str | Path, *, issue_number: int, claim_id: str, **_kw: Any
    ) -> LeaseOperationResult:
        released.append((issue_number, claim_id))
        return LeaseOperationResult(
            status=LeaseOpStatus.RELEASED,
            ref=lease_ref_for_issue(issue_number),
        )

    monkeypatch.setattr(gc_phase_mod, "release_remote_lease", _fake_rel)

    # Preview (apply=False) does not release anything.
    cfg_preview = DispatcherConfig(
        parent_issue_number=1952,
        apply=False,
        run_state_path=tmp_path / "run_state.json",
        events_log_path=tmp_path / "events.jsonl",
        forge=_FakeForge(),  # type: ignore[arg-type]
    )
    gc_phase_mod.run_gc_phase(RunState(), {}, cfg_preview, [], open_prs=prs)
    assert released == []

    # Apply (apply=True) releases ONLY 402 (done/closed) and 404 (in-progress + stale PR).
    cfg_apply = replace(cfg_preview, apply=True)
    res_apply = gc_phase_mod.run_gc_phase(RunState(), {}, cfg_apply, [], open_prs=prs)
    assert sorted(num for num, _ in released) == [402, 404]
    assert res_apply is not None
    assert gc_phase_mod is not None
    assert json is not None
    assert run_handoff_gc is not None
    assert GcRequest is not None


def test_gc_preserves_expired_lease_when_pr_head_sha_unreadable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stale_iso = (
        (datetime.now(UTC) - timedelta(hours=10)).isoformat().replace("+00:00", "Z")
    )
    entry = _lease_entry(406, ("f.py",), expired=True)
    issue = IssueRecord(
        number=406,
        title="Unreadable head",
        body="",
        state="OPEN",
        labels=(StatusLabel.IN_PROGRESS.value,),
        created_at=stale_iso,
    )
    pr = PrRecord(
        number=1406,
        head_ref="claude/issue-406-x",
        changed_files=(),
        created_at=stale_iso,
        closes_issue_numbers=(406,),
        base_ref="parent/issue-1952",
        state="OPEN",
        title="PR 406",
        head_sha="deadbeef" * 5,
    )

    class _FakeForge:
        def get_issue(self, _n: int) -> IssueRecord:
            return issue

    monkeypatch.setattr(gc_phase_mod, "has_origin_remote", lambda _r: True)
    monkeypatch.setattr(gc_phase_mod, "list_remote_leases", lambda _r: (entry,))
    released: list[int] = []

    def _fake_rel(
        _r: str | Path, *, issue_number: int, **_kw: Any
    ) -> LeaseOperationResult:
        released.append(issue_number)
        return LeaseOperationResult(
            status=LeaseOpStatus.RELEASED, ref=lease_ref_for_issue(issue_number)
        )

    monkeypatch.setattr(gc_phase_mod, "release_remote_lease", _fake_rel)

    res = gc_phase_mod.collect_expired_remote_leases(
        tmp_path, _FakeForge(), (pr,), apply=True
    )
    assert res == []
    assert released == []


def test_release_retired_dispatch_leases_on_requeue_or_retire(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run_state_path = tmp_path / "run_state.json"
    gc_phase_mod.record_push_leases(run_state_path, {501: "claim-501-orig"})
    monkeypatch.setattr(gc_phase_mod, "has_origin_remote", lambda _r: True)
    released: list[tuple[int, str]] = []

    def _fake_rel(
        _r: str | Path, *, issue_number: int, claim_id: str, **_kw: Any
    ) -> LeaseOperationResult:
        released.append((issue_number, claim_id))
        return LeaseOperationResult(
            status=LeaseOpStatus.RELEASED, ref=lease_ref_for_issue(issue_number)
        )

    monkeypatch.setattr(gc_phase_mod, "release_remote_lease", _fake_rel)
    # Only 501 (recorded in push_leases) is released with its exact claim_id;
    # 502 (without a recorded claim_id) is never released blindly.
    gc_phase_mod._release_retired_dispatch_leases(
        tmp_path, {501, 502}, RunState(), run_state_path
    )
    assert released == [(501, "claim-501-orig")]


def test_resolve_dispatch_repo_root_uses_claim_workspace_for_external_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    expected_repo = tmp_path / "repo"
    external_state = tmp_path / "external" / "run_state.json"

    class _Ws:
        repository_root = expected_repo

    monkeypatch.setattr(
        gc_phase_mod,
        "resolve_claim_workspace",
        lambda *, explicit_state_path: _Ws(),
    )
    assert gc_phase_mod.resolve_dispatch_repo_root(external_state) == expected_repo


@pytest.mark.parametrize(
    "relative_scratch",
    [
        ".pytest_tmp/case/run_state.json",
        ".orchestune/tmp/task-1/run_state.json",
    ],
)
def test_resolve_dispatch_repo_root_ignores_scratch_paths_inside_repo(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, relative_scratch: str
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    scratch_state = repo_root / relative_scratch
    scratch_state.parent.mkdir(parents=True)

    class _Ws:
        repository_root = repo_root
        run_state_path = scratch_state

    class _DefaultWs:
        repository_root = repo_root
        run_state_path = repo_root / "run_state.json"

    def _fake_resolve(*, explicit_state_path: Path | None = None) -> object:
        return _Ws() if explicit_state_path is not None else _DefaultWs()

    monkeypatch.setattr(gc_phase_mod, "resolve_claim_workspace", _fake_resolve)
    assert (
        gc_phase_mod.resolve_dispatch_repo_root(scratch_state) == scratch_state.parent
    )


def test_gc_retains_expired_lease_when_issue_lookup_returns_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    entry = _lease_entry(407, ("h.py",), expired=True)

    class _FakeForge:
        def get_issue(self, _n: int) -> None:
            return None

    monkeypatch.setattr(gc_phase_mod, "has_origin_remote", lambda _r: True)
    monkeypatch.setattr(gc_phase_mod, "list_remote_leases", lambda _r: (entry,))
    res = gc_phase_mod.collect_expired_remote_leases(
        tmp_path, _FakeForge(), (), apply=True
    )
    assert res == []


def test_integrate_only_guards_apply_auto_rebase(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_forge: Any
) -> None:
    from orchestune.dispatch import rebase as rebase_mod

    cfg = DispatcherConfig(
        parent_issue_number=1952,
        apply=True,
        integrate_only=True,
        run_state_path=tmp_path / "run_state.json",
        events_log_path=tmp_path / "events.jsonl",
        forge=fake_forge,
    )
    called: list[str] = []

    def _fake_prep(*_a: Any, **_kw: Any) -> bool:
        called.append("killed")
        return True

    monkeypatch.setattr(rebase_mod, "_prepare_wip_backup_for_rebase", _fake_prep)
    ctx = SimpleNamespace(
        active=SimpleNamespace(), active_task=_task(601, ("i.py",)), config=cfg
    )
    rebase_mod._apply_auto_rebase(ctx, "parent/issue-1952")  # type: ignore[arg-type]
    assert called == []


def test_retains_remote_lease_for_unknown_launch_outcome(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_forge: Any
) -> None:
    cfg = DispatcherConfig(
        parent_issue_number=1952,
        apply=True,
        run_state_path=tmp_path / "run_state.json",
        events_log_path=tmp_path / "events.jsonl",
        forge=fake_forge,
    )
    t701 = _task(701, ("u.py",))
    t702 = _task(702, ("v.py",))

    monkeypatch.setattr(scheduling_mod, "has_origin_remote", lambda _r: True)
    monkeypatch.setattr(
        scheduling_mod,
        "acquire_remote_lease",
        lambda _r, rec, **_kw: LeaseOperationResult(
            status=LeaseOpStatus.ACQUIRED,
            ref=lease_ref_for_issue(rec.issue_number),
            commit_sha="c" * 40,
            record=rec,
        ),
    )
    released: list[int] = []

    def _fake_rel(
        _r: str | Path, *, issue_number: int, **_kw: Any
    ) -> LeaseOperationResult:
        released.append(issue_number)
        return LeaseOperationResult(
            status=LeaseOpStatus.RELEASED, ref=lease_ref_for_issue(issue_number)
        )

    monkeypatch.setattr(scheduling_mod, "release_remote_lease", _fake_rel)

    # Simulate 701 having an unknown launch outcome (excluded from launch_tasks return,
    # but preserved in active_worktrees), while 702 is a confirmed non-launch.
    rs = SimpleNamespace(
        active_worktrees={
            "k-701": SimpleNamespace(core=SimpleNamespace(issue_number=701))
        }
    )
    ctx = _FakeSchedulingCtx(cfg, (t701, t702))
    ctx._completion_reservation_state = rs  # type: ignore[attr-defined]
    monkeypatch.setattr(ctx, "launch_tasks", lambda _s, _b, _c: ())

    scheduling_mod._execute_scheduling_launches(
        ctx,  # type: ignore[arg-type]
        SchedulingResult(selected=[t701, t702], decisions=[], quota_slots_available=2),
        {},
        [t701, t702],
        [],
    )
    assert released == [702]
    recorded = gc_phase_mod._load_push_leases(cfg.run_state_path)
    assert 701 in recorded
    assert 702 not in recorded


def test_retries_failed_retired_dispatch_lease_release(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run_state_path = tmp_path / "run_state.json"
    gc_phase_mod.record_push_leases(run_state_path, {801: "claim-801"})
    monkeypatch.setattr(gc_phase_mod, "has_origin_remote", lambda _r: True)

    attempts: list[tuple[int, str | None]] = []
    statuses = [LeaseOpStatus.FAILED, LeaseOpStatus.RELEASED]

    def _fake_rel(
        _r: str | Path, *, issue_number: int, claim_id: str | None = None, **_kw: Any
    ) -> LeaseOperationResult:
        attempts.append((issue_number, claim_id))
        status = statuses.pop(0)
        return LeaseOperationResult(
            status=status, ref=lease_ref_for_issue(issue_number)
        )

    monkeypatch.setattr(gc_phase_mod, "release_remote_lease", _fake_rel)
    empty_rs: Any = SimpleNamespace(active_worktrees={})

    # First cycle: release fails transiently -> claim_id remains persisted.
    gc_phase_mod._release_retired_dispatch_leases(
        tmp_path, {801}, empty_rs, run_state_path
    )
    assert attempts == [(801, "claim-801")]
    assert gc_phase_mod._load_push_leases(run_state_path) == {801: "claim-801"}

    # Second cycle: before_issues is empty, yet pending release is retried and cleared.
    gc_phase_mod._release_retired_dispatch_leases(
        tmp_path, set(), empty_rs, run_state_path
    )
    assert attempts == [(801, "claim-801"), (801, "claim-801")]
    assert gc_phase_mod._load_push_leases(run_state_path) == {}
