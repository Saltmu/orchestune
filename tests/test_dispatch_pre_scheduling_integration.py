"""Tests for pre-scheduling integration boundary and Dispatcher 4-stage execution (#1377)."""

from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

from orchestune.dispatch import dispatcher, pre_scheduling_integration
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.execution import CycleStage, execute_pipeline
from orchestune.dispatch.cycle.run import CycleReport
from orchestune.dispatch.result import PhaseResult, PhaseStatus
from orchestune.infra.process_utils import is_run_state_lock_held, run_state_lock
from tests.conftest import FakeForge


def _join_all(threads: list[threading.Thread]) -> None:
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)


def test_dispatcher_executes_four_stages_in_order(tmp_path, monkeypatch):
    """Dispatcher must execute: pre_integration cycle -> integration boundary -> scheduling cycle -> post-cycle."""
    config = DispatcherConfig(
        parent_issue_number=1,
        forge=FakeForge(),
        run_state_path=tmp_path / "run_state.json",
        events_log_path=tmp_path / "events.jsonl",
        apply=True,
    )

    call_order: list[str] = []

    def fake_pre_integration_cycle(cfg):
        call_order.append("pre_integration_cycle")
        return SimpleNamespace(
            skips=[],
            scheduling_decisions=[],
            forge_warnings=[],
            applied=True,
            quota_slots_available=1,
            selected=[],
            lock_changes={"to_lock": [], "to_unlock": []},
            deviation_events=[],
            completion_events=[],
            promotion_events=[],
            external_lock_conflicts={},
            execution_selections={},
            consistency=MagicMock(mode="off"),
        )

    def fake_scheduling_cycle(cfg):
        call_order.append("scheduling_cycle")
        return SimpleNamespace(
            skips=[],
            scheduling_decisions=[],
            forge_warnings=[],
            applied=True,
            quota_slots_available=1,
            selected=[],
            lock_changes={"to_lock": [], "to_unlock": []},
            deviation_events=[],
            completion_events=[],
            promotion_events=[],
            external_lock_conflicts={},
            execution_selections={},
            consistency=MagicMock(mode="off"),
        )

    def probe_integration_step(name: str) -> PhaseResult:
        call_order.append(name)
        return PhaseResult(name, PhaseStatus.SUCCESS)

    def probe_post_cycle_step(name: str) -> PhaseResult:
        call_order.append(name)
        return PhaseResult(name, PhaseStatus.SUCCESS)

    # Monkeypatch the dispatcher and integration steps
    from orchestune.dispatch.cycle import run as cycle

    monkeypatch.setattr(
        cycle, "run_pre_integration_cycle", fake_pre_integration_cycle, raising=False
    )
    monkeypatch.setattr(
        dispatcher,
        "run_pre_integration_cycle",
        fake_pre_integration_cycle,
        raising=False,
    )
    monkeypatch.setattr(dispatcher, "run_dispatch_cycle", fake_scheduling_cycle)

    monkeypatch.setattr(
        pre_scheduling_integration,
        "_pre_scheduling_integration_steps",
        lambda *a, **k: [
            (
                "poll_pending_not_needed_reviews",
                lambda: probe_integration_step("poll_pending_not_needed_reviews"),
                True,
            ),
            (
                "advance_pending_semantic_reviews",
                lambda: probe_integration_step("advance_pending_semantic_reviews"),
                True,
            ),
            (
                "run_semantic_integrator",
                lambda: probe_integration_step("run_semantic_integrator"),
                True,
            ),
        ],
        raising=False,
    )
    monkeypatch.setattr(
        dispatcher,
        "_post_cycle_steps",
        lambda *a, **k: [
            (
                "process_parent_completion",
                lambda: probe_post_cycle_step("process_parent_completion"),
                True,
            ),
            (
                "post_event_log_comment",
                lambda: probe_post_cycle_step("post_event_log_comment"),
                True,
            ),
            (
                "post_finding_notices",
                lambda: probe_post_cycle_step("post_finding_notices"),
                True,
            ),
        ],
    )

    dispatcher._run_dispatcher(config)
    assert call_order == [
        "pre_integration_cycle",
        "poll_pending_not_needed_reviews",
        "advance_pending_semantic_reviews",
        "run_semantic_integrator",
        "scheduling_cycle",
        "process_parent_completion",
        "post_event_log_comment",
        "post_finding_notices",
    ]


def test_run_state_lock_is_not_held_during_integration_boundary(tmp_path, monkeypatch):
    """The run_state lock must be released between pre_integration cycle and scheduling cycle."""
    lock = tmp_path / "run_state.lock"
    config = DispatcherConfig(
        parent_issue_number=1,
        forge=FakeForge(),
        run_state_path=tmp_path / "run_state.json",
        events_log_path=tmp_path / "events.jsonl",
        apply=True,
    )
    observed: dict[str, object] = {}

    def fake_cycle(cfg):
        with run_state_lock(lock):
            pass
        return SimpleNamespace(
            skips=[],
            scheduling_decisions=[],
            forge_warnings=[],
            applied=True,
            quota_slots_available=1,
            selected=[],
            lock_changes={"to_lock": [], "to_unlock": []},
            deviation_events=[],
            completion_events=[],
            promotion_events=[],
            external_lock_conflicts={},
            execution_selections={},
            consistency=MagicMock(mode="off"),
        )

    def probe_integration() -> PhaseResult:
        observed["held"] = is_run_state_lock_held(lock)
        outcome: list[bool] = []

        def other_thread() -> None:
            try:
                with run_state_lock(lock, timeout=0):
                    outcome.append(True)
            except RuntimeError:
                outcome.append(False)

        _join_all([threading.Thread(target=other_thread)])
        observed["other_thread_acquired"] = outcome
        return PhaseResult("run_semantic_integrator", PhaseStatus.SUCCESS)

    from orchestune.dispatch.cycle import run as cycle

    monkeypatch.setattr(cycle, "run_pre_integration_cycle", fake_cycle, raising=False)
    monkeypatch.setattr(
        dispatcher, "run_pre_integration_cycle", fake_cycle, raising=False
    )
    monkeypatch.setattr(dispatcher, "run_dispatch_cycle", fake_cycle)

    monkeypatch.setattr(
        pre_scheduling_integration,
        "_pre_scheduling_integration_steps",
        lambda *a, **k: [("run_semantic_integrator", probe_integration, True)],
        raising=False,
    )
    monkeypatch.setattr(dispatcher, "_post_cycle_steps", lambda *a, **k: [])

    dispatcher._run_dispatcher(config)
    assert observed == {"held": False, "other_thread_acquired": [True]}


def test_execute_pipeline_pre_integration_skips_scheduling():
    """`execute_pipeline` with CycleStage.PRE_INTEGRATION must not call reconcile_before_scheduling or schedule."""
    dependencies = MagicMock()
    ctx = MagicMock()
    issues = MagicMock()
    run_state = MagicMock()
    config = MagicMock()
    config.progress = MagicMock()
    repair_cycle = MagicMock()

    active_mock = MagicMock()
    active_mock.completion_events = ["comp-1"]
    active_mock.deviation_events = ["dev-1"]
    ctx.process_active_worktrees.return_value = active_mock
    dependencies.run_gc.return_value = ["comp-1", "comp-gc"]

    execute_pipeline(
        dependencies=dependencies,
        ctx=ctx,
        issues=issues,
        run_state=run_state,
        config=config,
        now=100.0,
        repair_cycle=repair_cycle,
        prior_events=(),
        stage=CycleStage.PRE_INTEGRATION,
    )

    # reconcile_before_scheduling and schedule must NOT be called
    dependencies.reconcile_before_scheduling.assert_not_called()
    dependencies.schedule.assert_not_called()
    # build_report must be called
    dependencies.build_report.assert_called_once()


def test_scheduling_cycle_lock_contended_defers_scheduling_and_exits_code_2(
    tmp_path, monkeypatch
):
    """When scheduling cycle encounters state lock contention, it defers scheduling, runs post-cycle, and exits 2."""
    config = DispatcherConfig(
        parent_issue_number=1,
        forge=FakeForge(),
        run_state_path=tmp_path / "run_state.json",
        events_log_path=tmp_path / "events.jsonl",
        report_path=tmp_path / "result.json",
        apply=True,
    )
    post_cycle_called = []

    pre_report = SimpleNamespace(
        stage="pre_integration",
        skips=[],
        scheduling_decisions=[],
        forge_warnings=[],
        applied=True,
        quota_slots_available=1,
        selected=[],
        lock_changes={"to_lock": [], "to_unlock": []},
        deviation_events=[],
        completion_events=[],
        promotion_events=[],
        external_lock_conflicts={},
        execution_selections={},
        consistency=MagicMock(mode="off"),
    )

    monkeypatch.setattr(dispatcher, "run_pre_integration_cycle", lambda cfg: pre_report)

    def lock_contended_cycle(cfg):
        raise RuntimeError("Another process is currently holding the lock")

    monkeypatch.setattr(dispatcher, "run_dispatch_cycle", lock_contended_cycle)
    monkeypatch.setattr(
        pre_scheduling_integration,
        "_pre_scheduling_integration_steps",
        lambda *a, **k: [
            (
                "run_semantic_integrator",
                lambda: PhaseResult("run_semantic_integrator", PhaseStatus.SUCCESS),
                True,
            )
        ],
    )
    monkeypatch.setattr(
        dispatcher,
        "_post_cycle_steps",
        lambda *a, **k: [
            (
                "post_event_log_comment",
                lambda: post_cycle_called.append(True)
                or PhaseResult("post_event_log_comment", PhaseStatus.SUCCESS),
                True,
            )
        ],
    )

    run_result = dispatcher._run_dispatcher(config)
    assert run_result.lock_contended is True
    assert run_result.scheduling_deferred_reason == "state_lock_contended"
    assert post_cycle_called == [True]
    code = dispatcher._post_cycle_exit_code(
        run_result.post_cycle_results, lock_contended=run_result.lock_contended
    )
    assert code == 2


def test_post_event_log_combines_pre_integration_and_scheduling_events(
    tmp_path, fake_forge
):
    """Event log comment merges completion and deviation events from pre-integration and scheduling cycles."""
    from orchestune.dispatch.cycle.events import RecomputedDeviation, WorktreeCompletion
    from orchestune.dispatch.postcycle import _post_event_log_comment

    comp1 = WorktreeCompletion(
        issue_number=1,
        subtask_id="t1",
        worktree_path="wt1",
        action="reclaimed_worktree",
    )
    comp2 = WorktreeCompletion(
        issue_number=2,
        subtask_id="t2",
        worktree_path="wt2",
        action="reclaimed_worktree",
    )
    dev1 = RecomputedDeviation(issue_number=1, deviated_files=("a.py",), conflicts=())

    pre_report = CycleReport(
        stage="pre_integration",
        selected=[],
        deviation_events=[dev1],
        completion_events=[comp1],
        promotion_events=[],
        skips=[],
        forge_warnings=[],
        scheduling_decisions=[],
        applied=True,
        quota_slots_available=1,
        lock_changes={"to_lock": [], "to_unlock": []},
    )

    sched_report = CycleReport(
        stage="scheduling",
        selected=[],
        deviation_events=[],
        completion_events=[comp2],
        promotion_events=[],
        skips=[],
        forge_warnings=[],
        scheduling_decisions=[],
        applied=True,
        quota_slots_available=1,
        lock_changes={"to_lock": [], "to_unlock": []},
    )

    config = DispatcherConfig(
        parent_issue_number=100,
        forge=fake_forge,
        events_log_path=tmp_path / "events.jsonl",
        run_state_path=tmp_path / "run_state.json",
        worktree_root=tmp_path / "worktrees",
    )

    result = _post_event_log_comment(
        config=config,
        report=sched_report,
        pre_integration_report=pre_report,
    )
    assert result.status == PhaseStatus.SUCCESS
    assert fake_forge.add_comment.call_count == 1
    comment_body = fake_forge.add_comment.call_args.args[1]
    # Check that both completions are present in the comment
    assert "#1" in comment_body
    assert "#2" in comment_body


def test_dispatch_state_lock_uses_configured_wait_timeout(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from pathlib import Path

    from orchestune.dispatch.cycle import run as cycle_run

    observed: list[tuple[Path, float]] = []

    def fake_lock(lock_path: Path, *, timeout: float = 0.0, **_kwargs):
        observed.append((lock_path, timeout))
        return nullcontext()

    monkeypatch.setattr(cycle_run, "run_state_lock", fake_lock)
    deps = cycle_run._build_execution_dependencies()
    target = tmp_path / "run_state.lock"
    with deps.state_lock(target):
        pass
    assert observed == [(target, cycle_run.DISPATCH_STATE_LOCK_WAIT_SECONDS)]
    assert cycle_run.DISPATCH_STATE_LOCK_WAIT_SECONDS > 0


class _NullTarget:
    target_name = "null"

    def dispatch(self, *_args, **_kwargs):
        return None


def _seed_epic_2542_fixture(in_memory_forge, *, parent: int = 2542) -> None:
    from orchestune.models import IssueRecord

    def _child(
        number: int,
        subtask_id: str,
        *,
        labels: tuple[str, ...] = (),
        state: str = "OPEN",
        blocked_by: tuple[int, ...] = (),
        footprint: str,
    ) -> IssueRecord:
        body = (
            "## Footprint\n```yaml\n"
            f"subtask_id: {subtask_id}\n"
            f"footprint:\n  - {footprint}\n"
            "symbols: []\n"
            "depends_on: []\n"
            "```\n"
        )
        return IssueRecord(
            number=number,
            title=f"[FEAT] {subtask_id}",
            body=body,
            labels=labels,
            created_at="2026-12-27T00:00:00Z",
            state=state,
            parent={"number": parent, "state": "OPEN"},
            blocked_by=blocked_by,
        )

    in_memory_forge.seed_issue(
        IssueRecord(
            number=parent,
            title="[EPIC] 2542",
            body="",
            labels=(),
            created_at="2026-12-01T00:00:00Z",
            state="OPEN",
        )
    )
    in_memory_forge.seed_issue(
        _child(
            2653,
            "c6a-2",
            labels=("status:done", "integration:included"),
            state="CLOSED",
            footprint="docs/c6a_2.md",
        )
    )
    in_memory_forge.seed_issue(
        _child(
            2654,
            "c6a-3",
            labels=(),
            blocked_by=(2653,),
            footprint="docs/c6a_3.md",
        )
    )
    in_memory_forge.seed_issue(
        _child(
            2621,
            "c6b",
            labels=(),
            blocked_by=(2654,),
            footprint="docs/c6b.md",
        )
    )
    in_memory_forge.seed_issue(
        _child(
            2624,
            "c8b",
            labels=(),
            blocked_by=(2621,),
            footprint="docs/c8b.md",
        )
    )
    in_memory_forge.seed_issue(
        _child(
            2626,
            "c10",
            labels=(),
            blocked_by=(2624,),
            footprint="docs/c10.md",
        )
    )


def test_epic_2542_missing_primary_status_dry_run_and_apply(
    tmp_path, in_memory_forge, monkeypatch
):
    """Issue #2662: unlabelled OPEN native sub-issues are initialized before scheduling."""
    from orchestune.consistency.supervisor import ConsistencyMode
    from orchestune.dispatch.cycle import actions as cycle_actions
    from orchestune.dispatch.cycle import run as cycle_run
    from orchestune.dispatch.cycle.report import build_event_log_entry
    from orchestune.dispatch.cycle.run import run_dispatch_cycle
    from orchestune.dispatch.phase import gc as gc_phase
    from orchestune.dispatch.phase import rebase as rebase_phase
    from orchestune.dispatch.phase import scheduling as scheduling_phase
    from orchestune.dispatch.reporting.report import _report_to_dict

    monkeypatch.setattr(gc_phase, "resolve_dispatch_repo_root", lambda _p: tmp_path)
    monkeypatch.setattr(
        scheduling_phase, "resolve_dispatch_repo_root", lambda _p: tmp_path
    )
    monkeypatch.setattr(rebase_phase, "list_remote_branches", lambda: [])
    monkeypatch.setattr(
        cycle_run,
        "ensure_parent_branch_ready",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        cycle_actions,
        "_filter_actor_permissions",
        lambda candidates, _cfg: (candidates, []),
    )
    monkeypatch.setattr(
        cycle_actions,
        "_launch_selected_tasks",
        lambda launch_ctx: list(launch_ctx.selected),
    )

    _seed_epic_2542_fixture(in_memory_forge)
    base_kwargs = {
        "parent_issue_number": 2542,
        "forge": in_memory_forge,
        "run_state_path": tmp_path / "run_state.json",
        "events_log_path": tmp_path / "events.jsonl",
        "worktree_root": tmp_path / "worktrees",
        "max_concurrent": 2,
        "consistency_mode": ConsistencyMode.OFF,
        "dispatch_target": _NullTarget(),
    }

    dry_report = run_dispatch_cycle(DispatcherConfig(**base_kwargs, apply=False))
    dry_inits = [entry.to_dict() for entry in dry_report.status_initializations]
    assert [entry["issue_number"] for entry in dry_inits] == [2621, 2624, 2626, 2654]
    by_issue = {entry["issue_number"]: entry for entry in dry_inits}
    assert by_issue[2654]["target_label"] == "status:queued"
    assert by_issue[2654]["result"] == "planned"
    assert by_issue[2621]["target_label"] == "status:blocked"
    assert by_issue[2621]["result"] == "planned"
    assert "#2654" in str(by_issue[2621]["reason"])
    assert by_issue[2624]["target_label"] == "status:blocked"
    assert by_issue[2624]["result"] == "planned"
    assert "#2621" in str(by_issue[2624]["reason"])
    assert by_issue[2626]["target_label"] == "status:blocked"
    assert by_issue[2626]["result"] == "planned"
    assert "#2624" in str(by_issue[2626]["reason"])
    assert dry_report.selected == []
    assert dry_report.promotion_events == []
    for num in (2621, 2624, 2626, 2654):
        assert in_memory_forge.get_issue_labels(num) == ()
    assert _report_to_dict(dry_report)["status_initializations"] == dry_inits
    assert build_event_log_entry(dry_report, 0.0)["status_initializations"] == dry_inits

    apply_report = run_dispatch_cycle(DispatcherConfig(**base_kwargs, apply=True))
    apply_inits = [entry.to_dict() for entry in apply_report.status_initializations]
    assert [entry["issue_number"] for entry in apply_inits] == [2621, 2624, 2626, 2654]
    assert all(entry["result"] == "applied" for entry in apply_inits)
    assert in_memory_forge.get_issue_labels(2654) == ("status:queued",)
    assert in_memory_forge.get_issue_labels(2621) == ("status:blocked",)
    assert in_memory_forge.get_issue_labels(2624) == ("status:blocked",)
    assert in_memory_forge.get_issue_labels(2626) == ("status:blocked",)
    assert [task.issue_number for task in apply_report.selected] == [2654]
    assert apply_report.promotion_events == []

    # Re-running in the same state does not add any labels again.
    second_report = run_dispatch_cycle(DispatcherConfig(**base_kwargs, apply=True))
    assert second_report.status_initializations == []

    # After #2654 is integrated, existing promotion promotes only #2621.
    in_memory_forge.seed_issue(
        type(in_memory_forge.issues[2654])(
            number=2654,
            title="[FEAT] c6a-3",
            body=in_memory_forge.issues[2654].body,
            labels=("status:done", "integration:included"),
            created_at="2026-12-27T00:00:00Z",
            state="CLOSED",
            parent={"number": 2542, "state": "OPEN"},
            blocked_by=(2653,),
        )
    )
    third_report = run_dispatch_cycle(DispatcherConfig(**base_kwargs, apply=True))
    assert third_report.status_initializations == []
    assert in_memory_forge.get_issue_labels(2621) == ("status:queued",)
    assert in_memory_forge.get_issue_labels(2624) == ("status:blocked",)
    assert in_memory_forge.get_issue_labels(2626) == ("status:blocked",)
    assert 2621 in {e.issue_number for e in third_report.promotion_events}
