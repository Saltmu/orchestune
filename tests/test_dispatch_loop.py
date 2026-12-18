import signal
from argparse import Namespace
from dataclasses import replace
from io import StringIO
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest

from orchestune.dispatch import dispatcher, loop
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.events import HandoffCollectionCompletion
from orchestune.dispatch.cycle.report import CycleReport
from orchestune.dispatch.loop import (
    CycleExecutionOutcome,
    DispatchLoopOptions,
    run_dispatch_loop,
)
from orchestune.dispatch.reporting.report_output import reserve_report
from orchestune.dispatch.reporting.summary import SkipRecord
from orchestune.dispatch.result import PhaseResult, PhaseStatus
from orchestune.execution_profiles import extract_target_name
from orchestune.forge import ForgeAuthError
from orchestune.infra.cli_output import make_output
from orchestune.infra.process_utils import FileLock
from orchestune.integrator.types import IntegrationStatus
from orchestune.issue_parsing import ChildDiscoveryResult
from orchestune.labels import StatusLabel
from orchestune.ledger.run_state import RunState
from orchestune.models import IssueRecord
from tests.dispatch_test_support import make_test_active_worktree

pytestmark = pytest.mark.integration


class ClockEvent(Event):
    def __init__(self):
        super().__init__()
        self.now = 0.0
        self.waits = []

    def wait(self, timeout=None):
        self.waits.append(timeout)
        self.now += timeout
        return self.is_set()


class TTY(StringIO):
    def isatty(self):
        return True


@pytest.fixture
def config(tmp_path):
    return DispatcherConfig(
        parent_issue_number=42,
        apply=True,
        forge=Mock(),
        ci_command="true",
        run_state_path=tmp_path / "state.json",
        events_log_path=tmp_path / "events.jsonl",
        report_dir=tmp_path / "reports",
        dispatch_remote_lock="off",
    )


@pytest.fixture
def clock():
    return ClockEvent()


@pytest.fixture
def runtime(clock):
    return loop._LoopRuntime(
        monotonic=lambda: clock.now,
        wall_clock=lambda: 100 + clock.now,
        event_factory=lambda: clock,
        stderr=StringIO(),
        load_run_state_readonly=Mock(return_value=RunState()),
        find_children_by_parent=Mock(
            return_value=ChildDiscoveryResult(
                [child(StatusLabel.QUEUED, number=101)], True
            )
        ),
    )


def outcome(*, code=0, phases=(), integration=None, **kwargs):
    result = dispatcher._DispatcherRunResult(
        report=CycleReport([], 0, {"to_lock": [], "to_unlock": []}, [], [], [], True),
        post_cycle_results=list(phases),
        integrator_run_report=integration,
        **kwargs,
    )
    return CycleExecutionOutcome(code, result)


@pytest.mark.parametrize(
    "args, message",
    [
        (["--interval", "60"], "--loop"),
        (["--max-cycles", "1"], "--loop"),
        (["--max-duration-seconds", "28800"], "--loop"),
        (["--max-consecutive-errors", "3"], "--loop"),
        (["--bell"], "--loop"),
        (["--stop-at-final-pr"], "--loop"),
        (["--loop"], "orchestune status --watch"),
        (["--interval", "0"], "--interval"),
        (["--max-duration-seconds", "0"], "--max-duration-seconds"),
    ],
)
def test_invalid_cli_combinations(config, monkeypatch, capsys, args, message):
    config.apply = False
    monkeypatch.setattr(dispatcher, "load_and_resolve_config", lambda **_: config)
    with pytest.raises(SystemExit) as error:
        dispatcher.main(["-p", "42", *args])
    assert error.value.code == 2
    assert message in capsys.readouterr().err


def test_fixed_report_rejected(config, monkeypatch, capsys):
    config.report_path = Path("fixed.json")
    monkeypatch.setattr(dispatcher, "load_and_resolve_config", lambda **_: config)
    with pytest.raises(SystemExit) as error:
        dispatcher.main(["-p", "42", "--apply", "--loop"])
    assert error.value.code == 2
    assert "ORCHESTUNE_DISPATCH_REPORT_PATH" in capsys.readouterr().err


def test_resolve_defaults():
    assert loop.resolve_loop_options(Namespace(), apply=False, report_path=None) is None
    assert (
        loop.resolve_loop_options(Namespace(loop=True), apply=True, report_path=None)
        == DispatchLoopOptions()
    )
    assert loop.resolve_loop_options(
        Namespace(loop=True, stop_at_final_pr=True), apply=True, report_path=None
    ) == DispatchLoopOptions(stop_at_final_pr=True)


def test_loop_owner_and_report_use_distinct_paths(config, runtime):
    lock = config.run_state_path.with_suffix(".dispatch-loop.lock")
    with FileLock(lock):
        run = Mock()
        assert (
            run_dispatch_loop(
                config, DispatchLoopOptions(), run_cycle=run, runtime=runtime
            )
            == 2
        )
        run.assert_not_called()
    config.report_path = lock
    with pytest.raises(ValueError, match="overlaps"):
        with reserve_report(config, "one"):
            pytest.fail("loop lock was reserved as report")


@pytest.mark.parametrize(
    "report,phase_status,code",
    [
        ({"status": "final_pr_ready", "pr_number": 99}, PhaseStatus.SUCCESS, 4),
        (
            {
                "status": "final_pr_ready",
                "pr_number": None,
                "final_acceptance_review": {
                    "status": "not_applicable",
                    "reason": "pr_unavailable",
                },
            },
            PhaseStatus.SUCCESS,
            4,
        ),
        ({"status": "already_closed"}, PhaseStatus.SUCCESS, 0),
        ({"status": "parent_closed"}, PhaseStatus.SUCCESS, 0),
        ({"status": "final_pr_ready", "pr_number": 99}, PhaseStatus.WARNING, 4),
        ({"status": "final_pr_conflict"}, PhaseStatus.WARNING, 3),
        ({"status": "unsafe_final_pr"}, PhaseStatus.SUCCESS, 3),
        (
            {"final_acceptance_review": {"reason": "no_children"}},
            PhaseStatus.SUCCESS,
            3,
        ),
    ],
)
def test_parent_phase(config, runtime, report, phase_status, code):
    run = Mock(
        return_value=outcome(
            phases=[PhaseResult("process_parent_completion", phase_status, report)]
        )
    )
    assert (
        run_dispatch_loop(
            config, DispatchLoopOptions(max_cycles=1), run_cycle=run, runtime=runtime
        )
        == code
    )


def test_auth_ends_immediately(config, runtime):
    run = Mock(return_value=CycleExecutionOutcome(1, auth_error=True))
    assert (
        run_dispatch_loop(config, DispatchLoopOptions(), run_cycle=run, runtime=runtime)
        == 1
    )
    run.assert_called_once_with(config)


@pytest.mark.parametrize("raises", [True, False])
def test_cli_auth_failure_stops_after_one_cycle(config, monkeypatch, capsys, raises):
    run = Mock()
    if raises:
        run.side_effect = ForgeAuthError("expired")
    else:
        run.return_value = outcome(auth_error=True).run_result
    monkeypatch.setattr(dispatcher, "_run_dispatcher", run)
    monkeypatch.setattr(dispatcher, "load_and_resolve_config", lambda **_: config)
    assert dispatcher.main(["-p", "42", "--apply", "--loop", "--max-cycles", "1"]) == 1
    assert "auth_error" in capsys.readouterr().err
    assert len(list(config.report_dir.rglob("result.json"))) == int(not raises)


def test_cli_allocates_independent_reports_and_sinks(
    config, runtime, clock, monkeypatch
):
    sinks = []

    def sink_for(run_id):
        sink = Mock(run_id=run_id)
        sinks.append(sink)
        return sink

    # A child can acquire the state lock between two dispatches.
    def wait(seconds):
        with FileLock(config.run_state_path.with_suffix(".lock")):
            clock.now += seconds
        return False

    clock.wait = wait
    monkeypatch.setattr(dispatcher, "select_progress_sink", sink_for)
    monkeypatch.setattr(dispatcher, "load_and_resolve_config", lambda **_: config)
    monkeypatch.setattr(
        dispatcher, "_run_dispatcher", Mock(return_value=outcome().run_result)
    )
    monkeypatch.setattr(
        dispatcher,
        "run_dispatch_loop",
        lambda *args, **kwargs: run_dispatch_loop(*args, **kwargs, runtime=runtime),
    )
    assert dispatcher.main(["-p", "42", "--apply", "--loop", "--max-cycles", "2"]) == 4
    paths = list(config.report_dir.rglob("result.json"))
    assert len(paths) == 2
    assert {p.parent.name for p in paths} == {s.run_id for s in sinks[1:]}
    for sink in sinks:
        sink.close.assert_called_once()
        assert sink.parent_issue == 42 and sink.apply is True


def test_pre_integration_completion_keeps_loop_running(config, runtime):
    runtime.find_children_by_parent.return_value = ChildDiscoveryResult(
        [child(StatusLabel.BLOCKED)], True
    )
    pre = outcome().run_result.report
    pre.completion_events.append(Mock())
    run = Mock(return_value=outcome(pre_integration_report=pre))
    assert (
        run_dispatch_loop(
            config, DispatchLoopOptions(max_cycles=1), run_cycle=run, runtime=runtime
        )
        == 4
    )
    runtime.find_children_by_parent.assert_called_once_with(config.resolved_forge, 42)


def test_lock_contention_retries_and_success_resets_counter(config, runtime, clock):
    contended = outcome(code=2, lock_contended=True)
    run = Mock(side_effect=[contended, outcome(), contended, contended])
    assert (
        run_dispatch_loop(
            config,
            DispatchLoopOptions(max_consecutive_errors=2),
            run_cycle=run,
            runtime=runtime,
        )
        == 1
    )
    assert clock.waits == [180, 180, 180]
    assert "consecutive_errors" in runtime.stderr.getvalue()


def child(label, *, state="OPEN", number=11):
    return IssueRecord(number, "", "", (label,), "", state=state)


@pytest.mark.parametrize(
    "labels,code",
    [
        (
            [
                StatusLabel.BLOCKED,
                StatusLabel.MANUAL_MERGE_REQUIRED,
                StatusLabel.BLOCKED_HUMAN_REVIEW,
            ],
            3,
        ),
        (["feature"], 3),
        ([], 4),
        (["status:future"], 4),
        *[
            ([StatusLabel.BLOCKED, status], 4)
            for status in (
                StatusLabel.QUEUED,
                StatusLabel.IN_PROGRESS,
                StatusLabel.DONE,
                StatusLabel.NOT_NEEDED,
                StatusLabel.BLOCKED_RECOMPUTE,
                StatusLabel.EXTERNAL_LOCK,
                StatusLabel.FORCE_SERIAL,
            )
        ],
    ],
)
def test_idle_children(config, runtime, labels, code):
    issues = [child(label, number=i) for i, label in enumerate(labels, 1)]
    runtime.find_children_by_parent.return_value = ChildDiscoveryResult(
        issues + [child("status:queued", state="CLOSED")], True
    )
    run = Mock(return_value=replace(outcome(), report_path=Path("latest.json")))
    assert (
        run_dispatch_loop(
            config, DispatchLoopOptions(max_cycles=1), run_cycle=run, runtime=runtime
        )
        == code
    )
    if code == 3:
        assert "orchestune status -p 42 --detail" in runtime.stderr.getvalue()
        assert (
            "orchestune status -p 42 --dispatch-report latest.json"
            in runtime.stderr.getvalue()
        )


@pytest.mark.parametrize(
    "guard",
    [
        "active",
        "forge",
        "state",
        "pending",
        "timeout",
        "composite",
        "deferred",
        "selected",
        "completion_events",
        "promotion_events",
        "forge_warnings",
    ],
)
def test_idle_detection_guards(config, runtime, guard):
    runtime.find_children_by_parent.return_value = ChildDiscoveryResult(
        [child(StatusLabel.BLOCKED)], True
    )
    pending = {"status": IntegrationStatus.SEMANTIC_REVIEW_PENDING}
    reports = {
        "pending": pending,
        "timeout": {"status": IntegrationStatus.EXECUTION_TIMED_OUT},
        "composite": {"status": "composite_success", "details": {"issue_42": pending}},
    }
    result = outcome(
        integration=reports.get(guard),
        scheduling_deferred_reason="deferred" if guard == "deferred" else None,
    )
    if guard == "active":
        runtime.load_run_state_readonly.return_value.active_worktrees["child"] = (
            make_test_active_worktree(issue_number=11)
        )
    elif guard == "forge":
        runtime.find_children_by_parent.side_effect = [
            ChildDiscoveryResult([child(StatusLabel.BLOCKED)], True),
            ForgeAuthError("offline"),
        ]
    elif guard == "state":
        runtime.load_run_state_readonly.side_effect = ValueError("unreadable")
    elif guard in {
        "selected",
        "completion_events",
        "promotion_events",
        "forge_warnings",
    }:
        getattr(result.run_result.report, guard).append(Mock())
    assert (
        run_dispatch_loop(
            config,
            DispatchLoopOptions(max_cycles=1),
            run_cycle=Mock(return_value=result),
            runtime=runtime,
        )
        == 4
    )


@pytest.mark.parametrize(
    "active,integration,duration,waits",
    [
        (False, None, 50, [11]),
        (True, None, 50, [2]),
        (False, None, 10, []),
        (False, {"status": "semantic_review_pending"}, 50, [2]),
    ],
)
def test_cooldown(config, runtime, clock, active, integration, duration, waits):
    state = runtime.load_run_state_readonly.return_value
    state.usage_limit_cooldowns[extract_target_name(config.dispatch_target)] = 110.5
    if active:
        state.active_worktrees["other"] = make_test_active_worktree(issue_number=1)
    run = Mock(return_value=outcome(integration=integration))
    options = DispatchLoopOptions(
        interval=2, max_duration_seconds=duration, max_cycles=2
    )
    assert run_dispatch_loop(config, options, run_cycle=run, runtime=runtime) == 4
    assert clock.waits == waits
    assert run.call_count == 1 + len(waits)


@pytest.mark.parametrize("when", ["cycle", "wait", "twice"])
def test_interrupt_restores_handler_and_releases_lock(config, clock, runtime, when):
    previous = signal.getsignal(signal.SIGINT)

    def cycle(_):
        if when != "wait":
            signal.raise_signal(signal.SIGINT)
        if when == "twice":
            signal.raise_signal(signal.SIGINT)
        return CycleExecutionOutcome(0)

    if when == "wait":
        clock.wait = lambda _: signal.raise_signal(signal.SIGINT) or clock.is_set()
    if when == "twice":
        with pytest.raises(KeyboardInterrupt):
            run_dispatch_loop(
                config, DispatchLoopOptions(), run_cycle=cycle, runtime=runtime
            )
    else:
        assert (
            run_dispatch_loop(
                config, DispatchLoopOptions(), run_cycle=cycle, runtime=runtime
            )
            == 130
        )
    assert signal.getsignal(signal.SIGINT) == previous
    with FileLock(config.run_state_path.with_suffix(".dispatch-loop.lock")):
        pass


@pytest.mark.parametrize(
    "tty,env,rich",
    [
        (True, {}, True),
        (False, {}, False),
        (True, {"CI": "true"}, False),
        (True, {"ORCHESTUNE_CLI_PLAIN": "1"}, False),
    ],
)
def test_display_and_bell(config, runtime, clock, tty, env, rich):
    stream = TTY() if tty else StringIO()
    runtime = replace(
        runtime,
        stderr=stream,
        make_output=lambda stream: make_output(stream, env=env, width=150),
    )
    options = DispatchLoopOptions(interval=2, max_cycles=2, bell=True)
    assert (
        run_dispatch_loop(
            config, options, run_cycle=Mock(return_value=outcome()), runtime=runtime
        )
        == 4
    )
    log = stream.getvalue()
    assert log.count("limit_reached") == 1
    assert log.endswith("\a") == rich
    assert clock.waits == ([1, 1] if rich else [2])
    if not rich:
        assert log.count("selected=0") == 1


def test_deadline_after_cycle_and_after_sleep(config, runtime, clock):
    def slow_cycle(_):
        clock.now += 4
        return CycleExecutionOutcome(0)

    run = Mock(side_effect=slow_cycle)
    assert (
        run_dispatch_loop(
            config,
            DispatchLoopOptions(interval=1, max_duration_seconds=4),
            run_cycle=run,
            runtime=runtime,
        )
        == 4
    )
    assert clock.waits == []
    clock.now = 0
    assert (
        run_dispatch_loop(
            config,
            DispatchLoopOptions(interval=1, max_duration_seconds=5),
            run_cycle=run,
            runtime=runtime,
        )
        == 4
    )
    assert clock.waits == [1]
    assert run.call_count == 2


@pytest.mark.parametrize(
    "stage,step_fn,expected_auth_error",
    [
        (
            "integration",
            lambda: PhaseResult(
                "run_semantic_integrator",
                PhaseStatus.FATAL_FAILURE,
                error_message="token expired",
            ),
            True,
        ),
        (
            "post_cycle",
            lambda: PhaseResult(
                "process_parent_completion",
                PhaseStatus.FATAL_FAILURE,
                error_message="token expired",
            ),
            True,
        ),
        (
            "post_cycle",
            lambda: (_ for _ in ()).throw(RuntimeError("unexpected callback crash")),
            False,
        ),
    ],
)
def test_phase_auth_failure_propagates_to_run_result(
    config, monkeypatch, stage, step_fn, expected_auth_error
):
    empty = outcome().run_result.report
    monkeypatch.setattr(dispatcher, "run_pre_integration_cycle", lambda _cfg: empty)
    monkeypatch.setattr(dispatcher, "run_dispatch_cycle", lambda _cfg: empty)
    monkeypatch.setattr(dispatcher, "_decide_semantic_review_enabled", lambda: False)
    int_steps = (
        [("run_semantic_integrator", step_fn, True)] if stage == "integration" else []
    )
    post_steps = (
        [("process_parent_completion", step_fn, True)] if stage == "post_cycle" else []
    )
    monkeypatch.setattr(
        dispatcher.pre_scheduling_integration,
        "_pre_scheduling_integration_steps",
        lambda *_args, **_kwargs: int_steps,
    )
    monkeypatch.setattr(
        dispatcher, "_post_cycle_steps", lambda *_args, **_kwargs: post_steps
    )
    result = dispatcher._run_dispatcher(config)
    assert result.auth_error is expected_auth_error


def test_review_gate_blocked_stalls_and_emits_summary(config, runtime):
    result = outcome(
        integration={
            "status": IntegrationStatus.REVIEW_GATE_BLOCKED,
            "child_review_gate_failures": [{"issue_number": 1947, "reason": "skipped"}],
        }
    )
    result.run_result.report.completion_events.append(
        HandoffCollectionCompletion(
            issue_number=1947,
            worktree_path="worktrees/issue-1947",
            action="completion_handoff_held",
            reason="pr_not_merged",
        )
    )
    result.run_result.report.skips.append(
        SkipRecord(1948, "sub-1948", "dependency_blocked")
    )
    runtime.load_run_state_readonly.return_value.active_worktrees["wt-1947"] = (
        make_test_active_worktree(issue_number=1947)
    )
    run = Mock(return_value=result)
    assert (
        run_dispatch_loop(
            config, DispatchLoopOptions(max_cycles=3), run_cycle=run, runtime=runtime
        )
        == 3
    )
    run.assert_called_once_with(config)
    runtime.find_children_by_parent.assert_called_once_with(config.resolved_forge, 42)
    err = runtime.stderr.getvalue()
    assert "review_gate_blocked targets=#1947(skipped)" in err
    assert "orchestune status -p 42" in err
    assert "handoff_held=#1947(pr_not_merged)" in err
    assert "skipped=#1948(dependency_blocked)" in err
    assert "human_intervention_required" in err


def test_review_gate_blocked_composite_and_handoff_ready_worktree(config, runtime):
    result = outcome(
        integration={
            "status": IntegrationStatus.COMPOSITE_PARTIAL_SUCCESS,
            "details": {
                "issue_42": {
                    "status": "review_gate_blocked",
                    "error": "stale review\nsecond line",
                }
            },
        }
    )
    wt = make_test_active_worktree(issue_number=1947)
    wt.completion = replace(
        wt.completion, completion_id="comp-1947", completion_handoff_ready=True
    )
    runtime.load_run_state_readonly.return_value.active_worktrees["wt-1947"] = wt
    run = Mock(return_value=result)
    assert (
        run_dispatch_loop(
            config, DispatchLoopOptions(max_cycles=3), run_cycle=run, runtime=runtime
        )
        == 3
    )
    run.assert_called_once_with(config)
    runtime.find_children_by_parent.assert_called_once_with(config.resolved_forge, 42)
    err = runtime.stderr.getvalue()
    assert (
        "review_gate_blocked reason=stale review; run: orchestune status -p 42" in err
    )


@pytest.mark.parametrize(
    "guard",
    [
        "active_other",
        "selected",
        "promotion_events",
        "forge_warnings",
        "other_completion",
        "deferred",
        "state_error",
        "usage_limit_cooldown",
        "early_death_backoff",
        "lookup_unknown",
    ],
)
def test_review_gate_blocked_continues_when_other_work_can_progress(
    config, runtime, clock, guard
):
    result = outcome(
        integration={
            "status": IntegrationStatus.REVIEW_GATE_BLOCKED,
            "child_review_gate_failures": [
                {"issue_number": 1947, "reason": "skipped", "verdict": "skipped"}
            ],
        },
        scheduling_deferred_reason="deferred" if guard == "deferred" else None,
    )
    result.run_result.report.completion_events.append(
        HandoffCollectionCompletion(
            issue_number=1947,
            worktree_path="worktrees/issue-1947",
            action="completion_handoff_held",
            reason="pr_not_merged",
        )
    )
    state = runtime.load_run_state_readonly.return_value
    state.active_worktrees["wt-1947"] = make_test_active_worktree(issue_number=1947)
    if guard == "active_other":
        state.active_worktrees["wt-1948"] = make_test_active_worktree(issue_number=1948)
    elif guard == "state_error":
        runtime.load_run_state_readonly.side_effect = ValueError("unreadable")
    elif guard == "other_completion":
        result.run_result.report.completion_events.append(Mock(action="merged"))
    elif guard == "usage_limit_cooldown":
        result.run_result.report.skips.append(
            SkipRecord(1948, "sub-1948", "usage-limit-cooldown")
        )
    elif guard == "early_death_backoff":
        result.run_result.report.skips.append(
            SkipRecord(1948, "sub-1948", "early-death-backoff")
        )
    elif guard == "lookup_unknown":
        result.run_result.integrator_run_report["child_review_gate_failures"] = [
            {"issue_number": 1947, "reason": "lookup_unknown"}
        ]
    elif guard in {"selected", "promotion_events", "forge_warnings"}:
        getattr(result.run_result.report, guard).append(Mock())

    run = Mock(return_value=result)
    assert (
        run_dispatch_loop(
            config,
            DispatchLoopOptions(interval=5, max_cycles=2),
            run_cycle=run,
            runtime=runtime,
        )
        == 4
    )
    assert run.call_count == 2
    assert clock.waits == [5]
    runtime.find_children_by_parent.assert_called_once_with(config.resolved_forge, 42)
    err = runtime.stderr.getvalue()
    expected_reason = "lookup_unknown" if guard == "lookup_unknown" else "skipped"
    assert (
        f"review_gate_blocked targets=#1947({expected_reason}); run: orchestune status -p 42"
        in err
    )


def test_invalid_parent_child_issue_fails_fast_with_parent_hint(config, runtime, clock):
    runtime.find_children_by_parent.return_value = ChildDiscoveryResult([], True)
    config.forge.get_issue.return_value = IssueRecord(
        number=42,
        title="child task",
        body="",
        labels=(),
        created_at="",
        parent={"number": 1900},
    )
    run = Mock()
    assert (
        run_dispatch_loop(config, DispatchLoopOptions(), run_cycle=run, runtime=runtime)
        == 2
    )
    run.assert_not_called()
    assert clock.waits == []
    err = runtime.stderr.getvalue()
    assert "invalid_parent" in err
    assert "exit_code=2" in err
    assert "orchestune dispatch -p 1900 --apply --loop" in err


def test_invalid_parent_child_issue_from_body_metadata_hint(config, runtime, clock):
    runtime.find_children_by_parent.return_value = ChildDiscoveryResult([], True)
    config.forge.get_issue.return_value = IssueRecord(
        number=42,
        title="child task",
        body="```yaml\nsubtask_id: t1\nparent_issue_number: 1850\n```\n",
        labels=(),
        created_at="",
    )
    run = Mock()
    assert (
        run_dispatch_loop(config, DispatchLoopOptions(), run_cycle=run, runtime=runtime)
        == 2
    )
    run.assert_not_called()
    assert clock.waits == []
    assert "orchestune dispatch -p 1850 --apply --loop" in runtime.stderr.getvalue()


def test_invalid_parent_standalone_issue_fails_fast(config, runtime, clock):
    runtime.find_children_by_parent.return_value = ChildDiscoveryResult([], True)
    config.forge.get_issue.return_value = IssueRecord(
        number=42,
        title="standalone",
        body="just an issue",
        labels=(),
        created_at="",
    )
    run = Mock()
    assert (
        run_dispatch_loop(config, DispatchLoopOptions(), run_cycle=run, runtime=runtime)
        == 2
    )
    run.assert_not_called()
    assert clock.waits == []
    err = runtime.stderr.getvalue()
    assert "invalid_parent" in err
    assert "orchestune provision" in err


def test_invalid_parent_missing_issue_fails_fast(config, runtime, clock):
    runtime.find_children_by_parent.return_value = ChildDiscoveryResult([], True)
    config.forge.get_issue.return_value = None
    run = Mock()
    assert (
        run_dispatch_loop(config, DispatchLoopOptions(), run_cycle=run, runtime=runtime)
        == 2
    )
    run.assert_not_called()
    assert clock.waits == []
    err = runtime.stderr.getvalue()
    assert "invalid_parent" in err
    assert "#42" in err
    assert "not found" in err


def test_preflight_auth_error_exits_with_code_1(config, runtime, clock):
    runtime.find_children_by_parent.side_effect = ForgeAuthError("token expired")
    run = Mock()
    assert (
        run_dispatch_loop(config, DispatchLoopOptions(), run_cycle=run, runtime=runtime)
        == 1
    )
    run.assert_not_called()
    assert clock.waits == []
    assert "auth_error" in runtime.stderr.getvalue()


def test_preflight_get_issue_auth_error_exits_with_code_1(config, runtime, clock):
    runtime.find_children_by_parent.return_value = ChildDiscoveryResult([], True)
    config.forge.get_issue.side_effect = ForgeAuthError("token expired")
    run = Mock()
    assert (
        run_dispatch_loop(config, DispatchLoopOptions(), run_cycle=run, runtime=runtime)
        == 1
    )
    run.assert_not_called()
    assert clock.waits == []
    assert "auth_error" in runtime.stderr.getvalue()


def test_invalid_parent_missing_issue_when_child_discovery_raises(
    config, runtime, clock
):
    runtime.find_children_by_parent.side_effect = RuntimeError(
        "GraphQL error: Could not resolve to an Issue"
    )
    config.forge.get_issue.return_value = None
    run = Mock()
    assert (
        run_dispatch_loop(config, DispatchLoopOptions(), run_cycle=run, runtime=runtime)
        == 2
    )
    run.assert_not_called()
    assert clock.waits == []
    err = runtime.stderr.getvalue()
    assert "invalid_parent" in err
    assert "#42" in err
    assert "not found" in err


def test_invalid_parent_child_issue_when_child_discovery_raises(config, runtime, clock):
    runtime.find_children_by_parent.side_effect = TypeError(
        "'NoneType' object is not subscriptable"
    )
    config.forge.get_issue.return_value = IssueRecord(
        number=42,
        title="child task",
        body="",
        labels=(),
        created_at="",
        parent={"number": 1900},
    )
    run = Mock()
    assert (
        run_dispatch_loop(config, DispatchLoopOptions(), run_cycle=run, runtime=runtime)
        == 2
    )
    run.assert_not_called()
    assert clock.waits == []
    assert "orchestune dispatch -p 1900 --apply --loop" in runtime.stderr.getvalue()


def test_transient_discovery_error_on_existing_parent_proceeds_to_cycles(
    config, runtime
):
    runtime.find_children_by_parent.side_effect = RuntimeError(
        "503 Service Unavailable"
    )
    config.forge.get_issue.return_value = IssueRecord(
        number=42,
        title="parent epic",
        body="",
        labels=(),
        created_at="",
    )
    run = Mock(return_value=outcome())
    assert (
        run_dispatch_loop(
            config, DispatchLoopOptions(max_cycles=1), run_cycle=run, runtime=runtime
        )
        == 4
    )
    run.assert_called_once_with(config)


def test_lock_contended_cycles_do_not_consume_consecutive_error_budget(
    config, runtime, clock
):
    contended = CycleExecutionOutcome(
        2,
        error_message="Could not acquire run_state lock: another process is currently holding the lock.",
        lock_contended=True,
    )
    run = Mock(
        side_effect=[
            contended,
            contended,
            contended,
            contended,
            outcome(
                phases=(
                    PhaseResult(
                        "process_parent_completion",
                        PhaseStatus.SUCCESS,
                        report={"status": "parent_closed"},
                    ),
                )
            ),
        ]
    )
    assert (
        run_dispatch_loop(
            config,
            DispatchLoopOptions(interval=10, max_consecutive_errors=2),
            run_cycle=run,
            runtime=runtime,
        )
        == 0
    )
    assert run.call_count == 5
    assert clock.waits == [10, 10, 10, 10]
    assert "state_lock_contended" in runtime.stderr.getvalue()


def test_pre_integration_lock_contention_returns_exit_2_and_lock_contended(
    config, tmp_path, monkeypatch
):
    from orchestune.dispatch.reporting.report_output import ReportOutput

    def contended(_cfg):
        raise RuntimeError(
            "Could not acquire run_state lock on 'run_state.lock': "
            "another process is currently holding the lock."
        )

    monkeypatch.setattr(dispatcher, "run_pre_integration_cycle", contended)
    output = ReportOutput(tmp_path / "result.json")
    result = dispatcher._execute_and_save_with_outcome(config, output)
    assert result.exit_code == 2
    assert result.lock_contended is True


def test_contended_cycle_with_phase_or_report_failure_still_counts_as_error(
    config, tmp_path, monkeypatch
):
    from orchestune.dispatch.reporting.report_output import ReportOutput

    empty = outcome().run_result.report
    failed_phase = PhaseResult("post_event_log_comment", PhaseStatus.FATAL_FAILURE)
    contended_with_phase_fail = dispatcher._DispatcherRunResult(
        report=empty,
        post_cycle_results=[failed_phase],
        integrator_run_report=None,
        lock_contended=True,
    )
    monkeypatch.setattr(
        dispatcher, "_run_dispatcher", lambda _cfg: contended_with_phase_fail
    )
    output = ReportOutput(tmp_path / "result.json")
    res = dispatcher._execute_and_save_with_outcome(config, output)
    assert res.exit_code == 1
    assert res.lock_contended is False

    contended_only = dispatcher._DispatcherRunResult(
        report=empty,
        post_cycle_results=[],
        integrator_run_report=None,
        lock_contended=True,
    )
    monkeypatch.setattr(dispatcher, "_run_dispatcher", lambda _cfg: contended_only)
    monkeypatch.setattr(
        dispatcher,
        "_save_cycle_report",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full")),
    )
    res2 = dispatcher._execute_and_save_with_outcome(config, output)
    assert res2.exit_code == 1
    assert res2.lock_contended is False


def test_dispatch_loop_options_default_interval_is_180():
    from orchestune.dispatch.config.loader import build_arg_parser

    assert DispatchLoopOptions().interval == 180
    resolved = loop.resolve_loop_options(
        Namespace(loop=True), apply=True, report_path=None
    )
    assert resolved is not None
    assert resolved.interval == 180
    help_text = build_arg_parser().format_help()
    assert "default: 180" in help_text


def test_dispatcher_main_with_dispatch_profile_logs_expanded_values(
    tmp_path, monkeypatch, capsys
):
    import orchestune.claim.workspace as claim_workspace
    from orchestune.dispatch.config import loader, model

    captured: dict[str, object] = {}

    def fake_run_loop(cfg, loop_options, *, run_cycle):
        captured["config"] = cfg
        captured["loop_options"] = loop_options
        return 0

    monkeypatch.setattr(
        claim_workspace, "resolve_checkout_roots", lambda _p: (tmp_path, tmp_path)
    )
    monkeypatch.setattr(model, "GitHubForge", lambda: Mock())
    monkeypatch.setattr(dispatcher, "run_dispatch_loop", fake_run_loop)
    monkeypatch.setattr(loader, "validate_toml_config", lambda d: dict(d))

    rt = dispatcher.DispatcherRuntime(
        load_config_file=lambda _root: {"ci_command": "true"},
        resolve_shared_paths=lambda _a, _c: (
            tmp_path / "run_state.json",
            tmp_path / "worktrees",
        ),
    )
    code = dispatcher.main(
        [
            "-p",
            "42",
            "--dispatch-profile",
            "integrate-loop",
            "--apply",
            "--allow-unsafe-agent-execution",
        ],
        cwd=tmp_path,
        runtime=rt,
    )
    assert code == 0
    assert captured["loop_options"] == DispatchLoopOptions(interval=180)
    assert captured["config"].integrate_only is True
    err = capsys.readouterr().err
    assert "integrate-loop" in err
    assert "integrate_only=True" in err
    assert "loop=True" in err
    assert "interval=180" in err
    assert "allow_unsafe_agent_execution" not in err
    assert "apply=" not in err


def test_dispatcher_main_without_dispatch_profile_omits_profile_log(
    tmp_path, monkeypatch, capsys
):
    import orchestune.claim.workspace as claim_workspace
    from orchestune.dispatch.config import model

    monkeypatch.setattr(
        claim_workspace, "resolve_checkout_roots", lambda _p: (tmp_path, tmp_path)
    )
    monkeypatch.setattr(model, "GitHubForge", lambda: Mock())
    monkeypatch.setattr(dispatcher, "run_dispatch_loop", lambda *_a, **_kw: 0)
    rt = dispatcher.DispatcherRuntime(
        load_config_file=lambda _root: {"ci_command": "true"},
        resolve_shared_paths=lambda _a, _c: (
            tmp_path / "run_state.json",
            tmp_path / "worktrees",
        ),
    )
    code = dispatcher.main(
        ["-p", "42", "--apply", "--loop"],
        cwd=tmp_path,
        runtime=rt,
    )
    assert code == 0
    err = capsys.readouterr().err
    assert "dispatch_profile=" not in err


def test_dispatch_profile_loop_constraints_preserved(tmp_path, monkeypatch, capsys):
    import orchestune.claim.workspace as claim_workspace
    from orchestune.dispatch.config import loader, model

    monkeypatch.setattr(
        claim_workspace, "resolve_checkout_roots", lambda _p: (tmp_path, tmp_path)
    )
    monkeypatch.setattr(model, "GitHubForge", lambda: Mock())
    monkeypatch.setattr(loader, "validate_toml_config", lambda d: dict(d))
    rt = dispatcher.DispatcherRuntime(
        load_config_file=lambda _root: {
            "ci_command": "true",
            "dispatch_profiles": {"bad-no-loop": {"interval": 90}},
        },
        resolve_shared_paths=lambda _a, _c: (
            tmp_path / "run_state.json",
            tmp_path / "worktrees",
        ),
    )

    # 1. profile loop=True without --apply -> rejected
    with pytest.raises(SystemExit) as exc_no_apply:
        dispatcher.main(
            ["-p", "42", "--dispatch-profile", "worker-loop"],
            cwd=tmp_path,
            runtime=rt,
        )
    assert exc_no_apply.value.code == 2
    assert "--loop requires --apply" in capsys.readouterr().err

    # 2. profile loop=True with ORCHESTUNE_DISPATCH_REPORT_PATH -> rejected
    monkeypatch.setenv("ORCHESTUNE_DISPATCH_REPORT_PATH", "out.json")
    with pytest.raises(SystemExit) as exc_report:
        dispatcher.main(
            ["-p", "42", "--dispatch-profile", "integrate-loop", "--apply"],
            cwd=tmp_path,
            runtime=rt,
        )
    assert exc_report.value.code == 2
    assert "ORCHESTUNE_DISPATCH_REPORT_PATH" in capsys.readouterr().err
    monkeypatch.delenv("ORCHESTUNE_DISPATCH_REPORT_PATH")

    # 3. profile interval=90 without loop=True -> rejected
    with pytest.raises(SystemExit) as exc_no_loop:
        dispatcher.main(
            ["-p", "42", "--dispatch-profile", "bad-no-loop", "--apply"],
            cwd=tmp_path,
            runtime=rt,
        )
    assert exc_no_loop.value.code == 2
    assert "Loop options require --loop" in capsys.readouterr().err
