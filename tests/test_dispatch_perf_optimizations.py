"""Regression tests for #2117: dispatch cycle short-circuit, GC N+1 reduction, and loop child reuse."""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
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
