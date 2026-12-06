"""Regression tests for #2117: dispatch cycle short-circuit, GC N+1 reduction, and loop child reuse."""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock

import pytest

from orchestune.consistency.supervisor import ConsistencyCycleReport, ConsistencyMode
from orchestune.dispatch import dispatcher as dispatcher_mod
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.context import _group_by_status
from orchestune.dispatch.cycle.events import (
    CompletionEvent,
    DeviationEvent,
    PromotionEvent,
)
from orchestune.dispatch.cycle.execution import (
    CycleStage,
    execute_locked_cycle,
)
from orchestune.dispatch.cycle.execution_contracts import CycleExecutionDependencies
from orchestune.dispatch.cycle.report import CycleReport, PreIntegrationSnapshot
from orchestune.dispatch.gc.closed_target import release_closed_target_claims
from orchestune.dispatch.gc.interactive_diagnostics import (
    diagnose_unattended_interactive_claims,
)
from orchestune.dispatch.loop import (
    CycleExecutionOutcome,
    DispatchLoopOptions,
    _LoopRuntime,
    run_dispatch_loop,
)
from orchestune.dispatch.phase.scheduling import SchedulingPhaseResult
from orchestune.dispatch.prior_parent_merge import PriorParentMergeReconciliation
from orchestune.dispatch.result import PhaseResult, PhaseStatus
from orchestune.integrator import IntegrationStatus
from orchestune.ledger.active_records import (
    ActiveWorktree,
    ActiveWorktreeCore,
    ClaimInfo,
)
from orchestune.ledger.run_state import RunState
from orchestune.lock_contracts import ExternalLockScanResult
from orchestune.models import IssueRecord

pytestmark = pytest.mark.integration


def _make_issue(
    number: int,
    *,
    state: str = "OPEN",
    labels: tuple[str, ...] = ("status:in-progress",),
) -> IssueRecord:
    return IssueRecord(
        number=number,
        title=f"[FEAT] task-{number}",
        body="",
        labels=labels,
        state=state,
        created_at="2026-12-04T00:00:00Z",
    )


def _make_interactive_active(issue_number: int) -> ActiveWorktree:
    return ActiveWorktree(
        core=ActiveWorktreeCore(
            issue_number=issue_number,
            branch=f"task/issue-{issue_number}",
            worktree_path=f"/tmp/wt-{issue_number}",
            declared_footprint=("orchestune/foo.py",),
        ),
        claim=ClaimInfo(
            owner_kind="interactive",
            claim_id=f"claim-{issue_number}",
            claim_stage="completed",
        ),
    )


def _build_test_report(
    scheduling: SchedulingPhaseResult,
    lock_result: ExternalLockScanResult,
    *,
    deviation_events: list[DeviationEvent],
    completion_events: list[CompletionEvent],
    promotion_events: list[PromotionEvent],
    applied: bool,
) -> CycleReport:
    return CycleReport(
        selected=scheduling.selected,
        quota_slots_available=scheduling.quota_slots_available,
        lock_changes={
            "to_lock": lock_result.to_lock,
            "to_unlock": lock_result.to_unlock,
        },
        deviation_events=deviation_events,
        completion_events=completion_events,
        promotion_events=promotion_events,
        applied=applied,
    )


def test_integration_boundary_changed_state_detects_no_change_vs_mutations() -> None:
    no_change_results = [
        PhaseResult(
            phase_name="poll_pending_not_needed_reviews",
            status=PhaseStatus.SUCCESS,
            report={"processed": 0},
        ),
        PhaseResult(
            phase_name="advance_pending_semantic_reviews",
            status=PhaseStatus.SUCCESS,
            report={"attempts": [], "cleanup": []},
        ),
        PhaseResult(
            phase_name="run_semantic_integrator",
            status=PhaseStatus.SUCCESS,
            report={"status": IntegrationStatus.NO_DONE_TASKS},
        ),
    ]
    assert not dispatcher_mod._integration_boundary_changed_state(
        no_change_results, {"status": IntegrationStatus.NO_DONE_TASKS}
    )
    assert dispatcher_mod._integration_boundary_changed_state(
        no_change_results, {"status": IntegrationStatus.SUCCESS}
    )
    assert dispatcher_mod._integration_boundary_changed_state(
        no_change_results,
        {
            "status": IntegrationStatus.NO_DONE_TASKS,
            "retried_closed_issues": [101],
        },
    )
    with_attempts = [
        PhaseResult(
            phase_name="advance_pending_semantic_reviews",
            status=PhaseStatus.SUCCESS,
            report={"attempts": [{"pr": 1, "status": "pending"}], "cleanup": []},
        )
    ]
    assert dispatcher_mod._integration_boundary_changed_state(
        with_attempts, {"status": IntegrationStatus.NO_DONE_TASKS}
    )
    for key in ("reopened", "timed_out", "closed"):
        mutated = [
            PhaseResult(
                phase_name="poll_pending_not_needed_reviews",
                status=PhaseStatus.SUCCESS,
                report={"closed": [], "reopened": [], "timed_out": [], key: [101]},
            ),
            PhaseResult(
                phase_name="run_semantic_integrator",
                status=PhaseStatus.SUCCESS,
                report={"status": IntegrationStatus.NO_DONE_TASKS},
            ),
        ]
        assert dispatcher_mod._integration_boundary_changed_state(
            mutated, {"status": IntegrationStatus.NO_DONE_TASKS}
        )


def test_execute_locked_cycle_reuses_snapshot_and_falls_back_on_state_change(
    tmp_path: Path,
) -> None:
    issue = _make_issue(101, labels=("status:queued",))
    issues = _group_by_status([issue])
    state = RunState()
    config = DispatcherConfig(
        parent_issue_number=99,
        apply=True,
        forge=MagicMock(),
        run_state_path=tmp_path / "run_state.json",
        events_log_path=tmp_path / "events.jsonl",
    )
    fake_ctx = MagicMock()
    fake_ctx.pull_requests.return_value = ()
    fake_ctx.process_active_worktrees.return_value = MagicMock(
        completion_events=(), deviation_events=()
    )

    prepare_mock = MagicMock(
        return_value=(
            issues,
            fake_ctx,
            ConsistencyCycleReport(mode=ConsistencyMode.OFF),
            PriorParentMergeReconciliation(
                events=(),
                held_issue_numbers=frozenset(),
                completed_issue_numbers=frozenset(),
                repair_attempted_issue_numbers=frozenset(),
                evidence_by_issue={},
            ),
        )
    )
    reuse_mock = MagicMock(return_value=(issues, fake_ctx))
    run_pipeline_mock = MagicMock(
        return_value=CycleReport(
            selected=[],
            quota_slots_available=1,
            lock_changes={"to_lock": [], "to_unlock": []},
            deviation_events=[],
            completion_events=[],
            promotion_events=[],
            applied=True,
            stage="pre_integration",
        )
    )
    schedule_mock = MagicMock(
        return_value=SchedulingPhaseResult(
            selected=[],
            quota_slots_available=1,
            decisions=[],
            execution_selections={},
            skips=[],
        )
    )

    deps: CycleExecutionDependencies[None, MagicMock] = CycleExecutionDependencies(
        load_state=lambda _p: state,
        now=lambda: 1000.0,
        state_lock=lambda _p: nullcontext(),
        prepare_context=prepare_mock,
        start_consistency=lambda *_a: None,
        new_repair_state=MagicMock,
        run_pipeline=run_pipeline_mock,
        finish_consistency=lambda *_a: None,
        notify_pr_links=lambda *_a: None,
        run_gc=lambda _c, _cfg, ev, _r: ev,
        reconcile_before_scheduling=lambda **_kw: (
            [],
            ExternalLockScanResult(to_lock=[], to_unlock=[], conflicts={}),
        ),
        schedule=schedule_mock,
        build_report=_build_test_report,
        build_event_log=lambda _r, _n: {},
        append_event_log=lambda *_a: None,
        reuse_context=reuse_mock,
    )

    pre_report = execute_locked_cycle(deps, config, stage=CycleStage.PRE_INTEGRATION)
    assert isinstance(pre_report.pre_integration_snapshot, PreIntegrationSnapshot)
    assert pre_report.discovered_children == (issue,)
    assert prepare_mock.call_count == 1

    # Reused scheduling cycle skips prepare_context and run_pipeline (active_worktrees + gc)
    sched_report = execute_locked_cycle(
        deps,
        config,
        stage=CycleStage.FULL,
        pre_integration_snapshot=pre_report.pre_integration_snapshot,
    )
    assert prepare_mock.call_count == 1
    assert reuse_mock.call_count == 1
    assert schedule_mock.call_count == 1
    assert sched_report.discovered_children == (issue,)

    # Concurrent state change forces Fail-Closed fallback to full prepare_context
    state.active_worktrees["101"] = _make_interactive_active(101)
    execute_locked_cycle(
        deps,
        config,
        stage=CycleStage.FULL,
        pre_integration_snapshot=pre_report.pre_integration_snapshot,
    )
    assert prepare_mock.call_count == 2
    assert reuse_mock.call_count == 1


def test_gc_diagnostics_and_closed_target_reuse_issue_snapshot_without_n_plus_1(
    tmp_path: Path,
) -> None:
    forge = MagicMock()
    forge.get_issue_state.return_value = "OPEN"
    forge.get_issue_labels.return_value = ("status:in-progress",)
    config = DispatcherConfig(
        parent_issue_number=99,
        apply=False,
        forge=forge,
        run_state_path=tmp_path / "run_state.json",
        events_log_path=tmp_path / "events.jsonl",
    )
    state = RunState()
    state.active_worktrees["101"] = _make_interactive_active(101)
    state.active_worktrees["102"] = _make_interactive_active(102)
    snapshot = {
        101: _make_issue(101, state="OPEN", labels=("status:done",)),
        102: _make_issue(102, state="OPEN", labels=("status:in-progress",)),
    }

    closed_events = release_closed_target_claims(
        state, config, issues_by_number=snapshot
    )
    diag_events = diagnose_unattended_interactive_claims(
        state, config, issues_by_number=snapshot
    )

    assert [e.reason for e in closed_events] == ["done_evidence_missing"]
    assert len(diag_events) == 2
    assert "status:done" in diag_events[0].reason
    forge.get_issue_state.assert_not_called()
    forge.get_issue_labels.assert_not_called()


def test_dispatch_loop_reuses_discovered_children_from_cycle_report(
    tmp_path: Path,
) -> None:
    blocked_child = _make_issue(
        201, state="OPEN", labels=("status:blocked-human-review",)
    )
    report = CycleReport(
        selected=[],
        quota_slots_available=1,
        lock_changes={"to_lock": [], "to_unlock": []},
        deviation_events=[],
        completion_events=[],
        promotion_events=[],
        applied=True,
        discovered_children=(blocked_child,),
    )
    run_result = MagicMock(
        report=report,
        pre_integration_report=None,
        post_cycle_results=[],
        integrator_run_report=None,
        integration_results=[],
        scheduling_deferred_reason=None,
        lock_contended=False,
        auth_error=False,
    )
    config = DispatcherConfig(
        parent_issue_number=99,
        apply=True,
        forge=MagicMock(),
        run_state_path=tmp_path / "run_state.json",
        events_log_path=tmp_path / "events.jsonl",
    )
    find_children_mock = MagicMock(return_value=MagicMock(issues=[blocked_child]))
    runtime = _LoopRuntime(
        find_children_by_parent=find_children_mock,
        load_run_state_readonly=lambda _p: RunState(),
    )
    options = DispatchLoopOptions(interval=1, max_cycles=2)

    exit_code = run_dispatch_loop(
        config,
        options,
        run_cycle=lambda _c: CycleExecutionOutcome(exit_code=0, run_result=run_result),
        runtime=runtime,
    )

    # Startup validation calls find_children_by_parent once; idle-stop check reuses
    # report.discovered_children instead of calling find_children_by_parent again.
    assert exit_code == 3
    assert find_children_mock.call_count == 1


def test_group_by_status_preserves_blocked_human_review_in_discovered() -> None:
    human_only = _make_issue(301, state="OPEN", labels=("status:blocked-human-review",))
    grouped = _group_by_status([human_only])
    assert grouped.all() == []
    assert grouped.discovered == (human_only,)


class _ClockEvent(Event):
    def __init__(self) -> None:
        super().__init__()
        self.now = 0.0
        self.waits: list[float] = []

    def wait(self, timeout: float | None = None) -> bool:
        if timeout is not None:
            self.waits.append(timeout)
            self.now += timeout
        return self.is_set()


class TestIssue2227SnapshotAndIdleOptimizations:
    def test_integration_boundary_changed_state_non_mutating_attempts(self) -> None:
        integrator_ok = {"status": IntegrationStatus.NO_DONE_TASKS}
        for status in ("no_pending_attempt", "held", "not_pending", "claimed_by_other"):
            res = PhaseResult(
                "advance_pending_semantic_reviews",
                PhaseStatus.SUCCESS,
                report={"attempts": [{"status": status}], "cleanup": []},
            )
            assert not dispatcher_mod._integration_boundary_changed_state(
                [res], integrator_ok
            )

        for bad_attempt in ({"status": "advanced"}, {"status": "error"}, "not-a-dict"):
            res = PhaseResult(
                "advance_pending_semantic_reviews",
                PhaseStatus.SUCCESS,
                report={"attempts": [bad_attempt], "cleanup": []},
            )
            assert dispatcher_mod._integration_boundary_changed_state(
                [res], integrator_ok
            )

        res_cleanup = PhaseResult(
            "advance_pending_semantic_reviews",
            PhaseStatus.SUCCESS,
            report={
                "attempts": [{"status": "no_pending_attempt"}],
                "cleanup": [{"id": 1}],
            },
        )
        assert dispatcher_mod._integration_boundary_changed_state(
            [res_cleanup], integrator_ok
        )

    def test_integrator_entry_changed_state_pending_and_gate_blocked(self) -> None:
        for status in (
            IntegrationStatus.SEMANTIC_REVIEW_PENDING,
            IntegrationStatus.REVIEW_GATE_BLOCKED,
        ):
            assert not dispatcher_mod._integrator_entry_changed_state(
                {"status": status}
            )
            assert dispatcher_mod._integrator_entry_changed_state(
                {"status": status, "semantic_review_dispatched": True}
            )
            assert dispatcher_mod._integrator_entry_changed_state(
                {"status": status, "closed_issues": [1]}
            )

        assert dispatcher_mod._integrator_entry_changed_state(
            {"status": IntegrationStatus.SUCCESS}
        )
        assert dispatcher_mod._integrator_entry_changed_state(
            {"status": IntegrationStatus.FAILURE}
        )

    def test_maybe_attach_pre_integration_snapshot_keeps_non_mutating_completions(
        self, tmp_path: Path
    ) -> None:
        from orchestune.dispatch.cycle.events import (
            ActiveReservationHold,
            HandoffCollectionCompletion,
            InteractiveExcludedCompletion,
        )
        from orchestune.dispatch.cycle.execution import (
            _maybe_attach_pre_integration_snapshot,
        )
        from tests.dispatch_test_support import make_test_cycle_context

        class _PriorMerges:
            def __init__(self, events: tuple[object, ...] = ()) -> None:
                self.events = list(events)
                self.held_issue_numbers: frozenset[int] = frozenset()
                self.completed_issue_numbers: frozenset[int] = frozenset()
                self.repair_attempted_issue_numbers: frozenset[int] = frozenset()

        ctx = make_test_cycle_context(
            state_root=tmp_path, resolve_dependencies=True, action_now=2.0
        )
        issues = _group_by_status([])
        run_state = RunState()

        non_mutating_events: list[CompletionEvent] = [
            InteractiveExcludedCompletion(
                issue_number=1,
                subtask_id="t1",
                reason="interactive",
                owner_kind="interactive",
            ),
            ActiveReservationHold(
                issue_number=2, worktree_path=str(tmp_path / "w2"), reason="held"
            ),
        ]
        report = CycleReport(
            [],
            0,
            {"to_lock": [], "to_unlock": []},
            [],
            list(non_mutating_events),
            [],
            True,
        )
        _maybe_attach_pre_integration_snapshot(
            report,
            CycleStage.PRE_INTEGRATION,
            issues,
            ctx,
            run_state,
            _PriorMerges(),
        )
        assert report.pre_integration_snapshot is not None
        assert report.pre_integration_snapshot.completion_events == tuple(
            non_mutating_events
        )

        mutating_report = CycleReport(
            [],
            0,
            {"to_lock": [], "to_unlock": []},
            [],
            [
                HandoffCollectionCompletion(
                    issue_number=3,
                    worktree_path=str(tmp_path / "w3"),
                    action="completion_handoff_released",
                    reason="handoff",
                )
            ],
            [],
            True,
        )
        _maybe_attach_pre_integration_snapshot(
            mutating_report,
            CycleStage.PRE_INTEGRATION,
            issues,
            ctx,
            run_state,
            _PriorMerges(),
        )
        assert mutating_report.pre_integration_snapshot is None

    def test_post_event_log_comment_work_skips_list_comments_when_prev_cycle_idle(
        self, tmp_path: Path
    ) -> None:
        from orchestune.dispatch.postcycle import _post_event_log_comment_work
        from tests.dispatch_test_factories import make_dispatcher_config

        forge = MagicMock()
        forge.list_comments.return_value = [
            {
                "id": 1,
                "body": (
                    "## 🤖 Orchestune Dispatch Cycle Report\n"
                    "### 🔄 進行中タスク（In-Progress）\n- #1\n"
                ),
            }
        ]
        config = make_dispatcher_config(
            tmp_path,
            apply=True,
            forge=forge,
            run_state_path=tmp_path / "state.json",
        )
        empty_report = CycleReport(
            [], 0, {"to_lock": [], "to_unlock": []}, [], [], [], True
        )

        res_idle = _post_event_log_comment_work(
            config, empty_report, None, None, prev_cycle_idle=True
        )
        assert res_idle == {"posted": False, "reason": "no events in this cycle"}
        forge.list_comments.assert_not_called()

        res_transition = _post_event_log_comment_work(
            config, empty_report, None, None, prev_cycle_idle=False
        )
        assert res_transition["posted"] is True
        forge.list_comments.assert_called_once_with(config.parent_issue_number)

    def test_loop_runner_checks_auth_once_and_suppresses_idle_list_comments(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from orchestune.dispatch.cycle.events import HandoffCollectionCompletion

        forge = MagicMock()
        forge.check_auth = MagicMock()
        forge.list_comments.return_value = [
            {"id": 1, "body": "## 🤖 Orchestune Dispatch Cycle Report\n"}
        ]
        cfg = DispatcherConfig(
            parent_issue_number=42,
            apply=True,
            forge=forge,
            ci_command=["true"],
            run_state_path=tmp_path / "state.json",
            events_log_path=tmp_path / "events.jsonl",
            report_dir=tmp_path / "reports",
            dispatch_remote_lock="off",
        )
        empty_report = CycleReport(
            [], 0, {"to_lock": [], "to_unlock": []}, [], [], [], True
        )
        active_report = CycleReport(
            [],
            0,
            {"to_lock": [], "to_unlock": []},
            [],
            [
                HandoffCollectionCompletion(
                    issue_number=101,
                    worktree_path=str(tmp_path / "w101"),
                    action="completion_handoff_released",
                    reason="handoff",
                )
            ],
            [],
            True,
        )
        reports = iter([empty_report, empty_report, active_report, empty_report])
        monkeypatch.setattr(
            dispatcher_mod, "run_pre_integration_cycle", lambda _c: empty_report
        )
        monkeypatch.setattr(
            dispatcher_mod, "run_dispatch_cycle", lambda _c, **_kw: next(reports)
        )
        monkeypatch.setattr(
            dispatcher_mod, "_decide_semantic_review_enabled", lambda: False
        )
        monkeypatch.setattr(
            dispatcher_mod.pre_scheduling_integration,
            "_pre_scheduling_integration_steps",
            lambda *_a, **_kw: [],
        )
        monkeypatch.setattr(
            dispatcher_mod,
            "_process_parent_completion",
            lambda _c, **_kw: PhaseResult(
                "process_parent_completion", PhaseStatus.SUCCESS
            ),
        )
        monkeypatch.setattr(
            dispatcher_mod,
            "_post_finding_notices",
            lambda _c, *_a, **_kw: PhaseResult(
                "post_finding_notices", PhaseStatus.SUCCESS
            ),
        )
        runner = dispatcher_mod._make_loop_cycle_runner()

        assert runner(cfg).exit_code == 0
        assert forge.check_auth.call_count == 1
        assert forge.list_comments.call_count == 1

        assert runner(cfg).exit_code == 0
        assert forge.check_auth.call_count == 1
        assert forge.list_comments.call_count == 1

        assert runner(cfg).exit_code == 0
        assert forge.check_auth.call_count == 1
        assert forge.list_comments.call_count == 2

        assert runner(cfg).exit_code == 0
        assert forge.check_auth.call_count == 1
        assert forge.list_comments.call_count == 3

    def test_loop_runner_stops_on_first_cycle_auth_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from orchestune.forge import ForgeAuthError

        forge = MagicMock()
        forge.check_auth.side_effect = ForgeAuthError("token expired")
        cfg = DispatcherConfig(
            parent_issue_number=42,
            apply=True,
            forge=forge,
            ci_command=["true"],
            run_state_path=tmp_path / "state.json",
            events_log_path=tmp_path / "events.jsonl",
            report_dir=tmp_path / "reports",
            dispatch_remote_lock="off",
        )
        empty_report = CycleReport(
            [], 0, {"to_lock": [], "to_unlock": []}, [], [], [], True
        )
        monkeypatch.setattr(
            dispatcher_mod, "run_pre_integration_cycle", lambda _c: empty_report
        )
        monkeypatch.setattr(
            dispatcher_mod, "run_dispatch_cycle", lambda _c, **_kw: empty_report
        )
        monkeypatch.setattr(
            dispatcher_mod, "_decide_semantic_review_enabled", lambda: False
        )
        monkeypatch.setattr(
            dispatcher_mod.pre_scheduling_integration,
            "_pre_scheduling_integration_steps",
            lambda *_a, **_kw: [],
        )
        runner = dispatcher_mod._make_loop_cycle_runner()
        out = runner(cfg)
        assert out.auth_error is True
        assert forge.check_auth.call_count == 1

    def test_after_cycle_extends_wait_to_earliest_backoff_retry_at(
        self, tmp_path: Path
    ) -> None:
        from io import StringIO

        from orchestune.dispatch import loop
        from orchestune.infra.cli_output import make_output
        from orchestune.issue_parsing import ChildDiscoveryResult
        from orchestune.ledger.run_state import TaskReclaimRecord

        cfg = DispatcherConfig(
            parent_issue_number=42,
            apply=True,
            forge=MagicMock(),
            ci_command=["true"],
            dispatch_target=MagicMock(target_name="claude-cli"),
            run_state_path=tmp_path / "state.json",
            events_log_path=tmp_path / "events.jsonl",
            report_dir=tmp_path / "reports",
            dispatch_remote_lock="off",
        )
        children = [
            _make_issue(101, state="OPEN", labels=("status:queued",)),
            _make_issue(102, state="OPEN", labels=("status:queued",)),
        ]
        state_all_blocked = RunState(
            task_reclaim_counts={
                101: TaskReclaimRecord(early_death_retry_at=145.2),
                102: TaskReclaimRecord(usage_limit_retry_at=180.0),
            }
        )
        out = CycleExecutionOutcome(
            0,
            dispatcher_mod._DispatcherRunResult(
                report=CycleReport(
                    [], 0, {"to_lock": [], "to_unlock": []}, [], [], [], True
                ),
                post_cycle_results=[],
                integrator_run_report=None,
            ),
        )

        clock1 = _ClockEvent()
        rt1 = _LoopRuntime(
            monotonic=lambda: clock1.now,
            wall_clock=lambda: 100.0 + clock1.now,
            event_factory=lambda: clock1,
            stderr=StringIO(),
            load_run_state_readonly=lambda _p: state_all_blocked,
            find_children_by_parent=lambda *_a, **_kw: ChildDiscoveryResult(
                children, True
            ),
        )
        assert (
            loop._after_cycle(
                cfg,
                DispatchLoopOptions(interval=10, max_duration_seconds=500),
                rt1,
                loop._LoopSession(
                    started=0.0, interrupt=clock1, output=make_output(StringIO())
                ),
                out,
                deadline=500.0,
            )
            is None
        )
        assert clock1.waits == [46]

        clock2 = _ClockEvent()
        state_one_ready = RunState(
            task_reclaim_counts={
                101: TaskReclaimRecord(early_death_retry_at=145.2),
                102: TaskReclaimRecord(review_timeout_retry_at=90.0),
            }
        )
        rt2 = _LoopRuntime(
            monotonic=lambda: clock2.now,
            wall_clock=lambda: 100.0 + clock2.now,
            event_factory=lambda: clock2,
            stderr=StringIO(),
            load_run_state_readonly=lambda _p: state_one_ready,
            find_children_by_parent=lambda *_a, **_kw: ChildDiscoveryResult(
                children, True
            ),
        )
        assert (
            loop._after_cycle(
                cfg,
                DispatchLoopOptions(interval=10, max_duration_seconds=500),
                rt2,
                loop._LoopSession(
                    started=0.0, interrupt=clock2, output=make_output(StringIO())
                ),
                out,
                deadline=500.0,
            )
            is None
        )
        assert clock2.waits == [10]

        clock3 = _ClockEvent()
        rt3 = _LoopRuntime(
            monotonic=lambda: clock3.now,
            wall_clock=lambda: 100.0 + clock3.now,
            event_factory=lambda: clock3,
            stderr=StringIO(),
            load_run_state_readonly=lambda _p: state_all_blocked,
            find_children_by_parent=lambda *_a, **_kw: ChildDiscoveryResult(
                children, True
            ),
        )
        assert (
            loop._after_cycle(
                cfg,
                DispatchLoopOptions(interval=10, max_duration_seconds=30),
                rt3,
                loop._LoopSession(
                    started=0.0, interrupt=clock3, output=make_output(StringIO())
                ),
                out,
                deadline=30.0,
            )
            == loop.LoopStopReason.LIMIT_REACHED
        )
        assert clock3.waits == []

        # Non-Claude target ignores stale usage_limit_retry_at (10000.0)
        clock4 = _ClockEvent()
        cfg_codex = DispatcherConfig(
            parent_issue_number=42,
            apply=True,
            forge=MagicMock(),
            ci_command=["true"],
            dispatch_target=MagicMock(target_name="codex-cli"),
            run_state_path=tmp_path / "state.json",
            events_log_path=tmp_path / "events.jsonl",
            report_dir=tmp_path / "reports",
            dispatch_remote_lock="off",
        )
        state_switched = RunState(
            task_reclaim_counts={
                101: TaskReclaimRecord(
                    early_death_retry_at=160.0, usage_limit_retry_at=10000.0
                ),
                102: TaskReclaimRecord(early_death_retry_at=180.0),
            }
        )
        rt4 = _LoopRuntime(
            monotonic=lambda: clock4.now,
            wall_clock=lambda: 100.0 + clock4.now,
            event_factory=lambda: clock4,
            stderr=StringIO(),
            load_run_state_readonly=lambda _p: state_switched,
            find_children_by_parent=lambda *_a, **_kw: ChildDiscoveryResult(
                children, True
            ),
        )
        assert (
            loop._after_cycle(
                cfg_codex,
                DispatchLoopOptions(interval=10, max_duration_seconds=500),
                rt4,
                loop._LoopSession(
                    started=0.0, interrupt=clock4, output=make_output(StringIO())
                ),
                out,
                deadline=500.0,
            )
            is None
        )
        assert clock4.waits == [60]

    def test_run_cycles_holds_lock_heartbeat_during_after_cycle_wait(
        self, tmp_path: Path
    ) -> None:
        from io import StringIO

        from orchestune.dispatch import loop
        from orchestune.infra.cli_output import make_output
        from orchestune.issue_parsing import ChildDiscoveryResult

        cfg = DispatcherConfig(
            parent_issue_number=42,
            apply=True,
            forge=MagicMock(),
            ci_command=["true"],
            run_state_path=tmp_path / "state.json",
            events_log_path=tmp_path / "events.jsonl",
            report_dir=tmp_path / "reports",
            dispatch_remote_lock="off",
        )
        clock = _ClockEvent()
        events: list[str] = []
        lock_session = MagicMock()
        lock_session.renew_if_needed.side_effect = lambda: events.append("renew")

        class _HbCtx:
            def __enter__(self) -> None:
                events.append("hb_enter")

            def __exit__(self, *_a: object) -> None:
                events.append("hb_exit")

        lock_session.heartbeat.side_effect = lambda: _HbCtx()
        rt = _LoopRuntime(
            monotonic=lambda: clock.now,
            wall_clock=lambda: 100.0 + clock.now,
            event_factory=lambda: clock,
            stderr=StringIO(),
            load_run_state_readonly=lambda _p: RunState(),
            find_children_by_parent=lambda *_a, **_kw: ChildDiscoveryResult(
                [_make_issue(101, state="OPEN", labels=("status:queued",))], True
            ),
        )
        out = CycleExecutionOutcome(
            0,
            dispatcher_mod._DispatcherRunResult(
                report=CycleReport(
                    [], 0, {"to_lock": [], "to_unlock": []}, [], [], [], True
                ),
                post_cycle_results=[],
                integrator_run_report=None,
            ),
        )
        session = loop._LoopSession(
            started=0.0, interrupt=clock, output=make_output(StringIO())
        )
        reason = loop._run_cycles(
            cfg,
            DispatchLoopOptions(interval=10, max_cycles=2, max_duration_seconds=100),
            lambda _c: out,
            rt,
            session,
            lock_session=lock_session,
        )
        assert reason == loop.LoopStopReason.LIMIT_REACHED
        assert "hb_enter" in events and "hb_exit" in events
        assert events.index("hb_enter") < events.index("hb_exit")

    def test_run_cycles_handles_heartbeat_dispatch_lock_error(
        self, tmp_path: Path
    ) -> None:
        from io import StringIO

        from orchestune.dispatch import loop
        from orchestune.dispatch.remote_lock import (
            DispatchLockError,
            DispatchLockStatus,
        )
        from orchestune.infra.cli_output import make_output
        from orchestune.issue_parsing import ChildDiscoveryResult

        cfg = DispatcherConfig(
            parent_issue_number=42,
            apply=True,
            forge=MagicMock(),
            ci_command=["true"],
            run_state_path=tmp_path / "state.json",
            events_log_path=tmp_path / "events.jsonl",
            report_dir=tmp_path / "reports",
            dispatch_remote_lock="off",
        )
        clock = _ClockEvent()
        lock_session = MagicMock()

        class _FailingHbCtx:
            def __enter__(self) -> None:
                return None

            def __exit__(self, *_a: object) -> None:
                raise DispatchLockError(
                    DispatchLockStatus.CONFLICT, "lease expired during wait"
                )

        lock_session.heartbeat.side_effect = lambda: _FailingHbCtx()
        rt = _LoopRuntime(
            monotonic=lambda: clock.now,
            wall_clock=lambda: 100.0 + clock.now,
            event_factory=lambda: clock,
            stderr=StringIO(),
            load_run_state_readonly=lambda _p: RunState(),
            find_children_by_parent=lambda *_a, **_kw: ChildDiscoveryResult(
                [_make_issue(101, state="OPEN", labels=("status:queued",))], True
            ),
        )
        out = CycleExecutionOutcome(
            0,
            dispatcher_mod._DispatcherRunResult(
                report=CycleReport(
                    [], 0, {"to_lock": [], "to_unlock": []}, [], [], [], True
                ),
                post_cycle_results=[],
                integrator_run_report=None,
            ),
        )
        session = loop._LoopSession(
            started=0.0, interrupt=clock, output=make_output(StringIO())
        )
        reason = loop._run_cycles(
            cfg,
            DispatchLoopOptions(interval=10, max_cycles=2, max_duration_seconds=100),
            lambda _c: out,
            rt,
            session,
            lock_session=lock_session,
        )
        assert reason == loop.LoopStopReason.LOCK_CONTENDED
        assert session.lock_error_detail is not None
        assert "lease expired during wait" in session.lock_error_detail

    def test_deterministic_backoff_jitter_in_retry_policy_and_usage_limit(self) -> None:
        from orchestune.dispatch.retry_policy import (
            DEFAULT_BACKOFF_JITTER_RATIO,
            RetryPolicy,
            RetryState,
            plan_retry,
        )
        from orchestune.dispatch.usage_limit import (
            ResetResolution,
            plan_usage_limit_retry,
        )

        policy = RetryPolicy(max_requeues=3, backoff_seconds=100.0)
        assert (
            plan_retry(
                policy, RetryState(), now=1000.0, issue_number=None
            ).state.retry_at
            == 1100.0
        )

        p1 = plan_retry(policy, RetryState(), now=1000.0, issue_number=101)
        p1_repeat = plan_retry(policy, RetryState(), now=1000.0, issue_number=101)
        p2 = plan_retry(policy, RetryState(), now=1000.0, issue_number=102)
        assert p1.state.retry_at == p1_repeat.state.retry_at
        assert (
            1100.0 <= p1.state.retry_at < 1100.0 + 100.0 * DEFAULT_BACKOFF_JITTER_RATIO
        )
        assert p1.state.retry_at != p2.state.retry_at

        reset = ResetResolution(reset_at=2000.0, timezone=None, reason="parsed")
        ul_none = plan_usage_limit_retry(
            policy,
            RetryState(),
            reset,
            grace_seconds=30.0,
            now=1000.0,
            issue_number=None,
        )
        assert ul_none.state.retry_at == 2030.0

        ul_101 = plan_usage_limit_retry(
            policy,
            RetryState(),
            reset,
            grace_seconds=30.0,
            now=1000.0,
            issue_number=101,
        )
        ul_102 = plan_usage_limit_retry(
            policy,
            RetryState(),
            reset,
            grace_seconds=30.0,
            now=1000.0,
            issue_number=102,
        )
        assert (
            2030.0
            <= ul_101.state.retry_at
            < 2030.0 + 30.0 * DEFAULT_BACKOFF_JITTER_RATIO
        )
        assert ul_101.state.retry_at != ul_102.state.retry_at
