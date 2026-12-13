from io import StringIO
from unittest.mock import Mock

import pytest

from orchestune.dispatch import dispatcher
from orchestune.dispatch import loop as _loop
from orchestune.dispatch.loop import DispatchLoopOptions, run_dispatch_loop
from orchestune.dispatch.result import PhaseResult, PhaseStatus
from orchestune.issue_parsing import ChildDiscoveryResult
from orchestune.labels import StatusLabel
from tests.test_dispatch_loop import (
    ClockEvent,
    DispatcherConfig,
    RunState,
    child,
    outcome,
)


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
def runtime():
    clock = ClockEvent()
    return _loop._LoopRuntime(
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


def test_default_loop_waits_past_final_pr_ready_until_parent_closed(config, runtime):
    run = Mock(
        side_effect=[
            outcome(
                phases=[
                    PhaseResult(
                        "process_parent_completion",
                        PhaseStatus.SUCCESS,
                        {"status": "final_pr_ready", "pr_number": 99},
                    )
                ]
            ),
            outcome(
                phases=[
                    PhaseResult(
                        "process_parent_completion",
                        PhaseStatus.SUCCESS,
                        {"status": "final_pr_ready", "pr_number": 99},
                    )
                ]
            ),
            outcome(
                phases=[
                    PhaseResult(
                        "process_parent_completion",
                        PhaseStatus.SUCCESS,
                        {"status": "parent_closed"},
                    )
                ]
            ),
        ]
    )
    assert (
        run_dispatch_loop(config, DispatchLoopOptions(), run_cycle=run, runtime=runtime)
        == 0
    )
    assert run.call_count == 3
    err = runtime.stderr.getvalue()
    assert err.count("final_pr_ready pr=#99") == 1


def test_final_pr_ready_announces_again_when_pr_number_changes(config, runtime):
    run = Mock(
        side_effect=[
            outcome(
                phases=[
                    PhaseResult(
                        "process_parent_completion",
                        PhaseStatus.SUCCESS,
                        {"status": "final_pr_ready", "pr_number": 99},
                    )
                ]
            ),
            outcome(
                phases=[
                    PhaseResult(
                        "process_parent_completion",
                        PhaseStatus.SUCCESS,
                        {"status": "final_pr_ready", "pr_number": 100},
                    )
                ]
            ),
            outcome(
                phases=[
                    PhaseResult(
                        "process_parent_completion",
                        PhaseStatus.SUCCESS,
                        {"status": "already_closed"},
                    )
                ]
            ),
        ]
    )
    assert (
        run_dispatch_loop(config, DispatchLoopOptions(), run_cycle=run, runtime=runtime)
        == 0
    )
    err = runtime.stderr.getvalue()
    assert err.count("final_pr_ready pr=#99") == 1
    assert err.count("final_pr_ready pr=#100") == 1


def test_stop_at_final_pr_exits_immediately_on_final_pr_ready(
    config, runtime, monkeypatch
):
    run = Mock(
        return_value=outcome(
            phases=[
                PhaseResult(
                    "process_parent_completion",
                    PhaseStatus.SUCCESS,
                    {"status": "final_pr_ready", "pr_number": 99},
                )
            ]
        )
    )
    assert (
        run_dispatch_loop(
            config,
            DispatchLoopOptions(stop_at_final_pr=True),
            run_cycle=run,
            runtime=runtime,
        )
        == 0
    )
    run.assert_called_once_with(config)

    monkeypatch.setattr(dispatcher, "load_and_resolve_config", lambda **_: config)
    monkeypatch.setattr(_loop, "_LoopRuntime", lambda: runtime)
    monkeypatch.setattr(dispatcher, "_run_loop_cycle", run)
    run.reset_mock()
    assert dispatcher.main(["-p", "42", "--apply", "--loop", "--stop-at-final-pr"]) == 0
    run.assert_called_once_with(config)


def test_final_pr_ready_respects_max_duration_seconds(config, runtime):
    run = Mock(
        return_value=outcome(
            phases=[
                PhaseResult(
                    "process_parent_completion",
                    PhaseStatus.SUCCESS,
                    {"status": "final_pr_ready", "pr_number": 99},
                )
            ]
        )
    )
    assert (
        run_dispatch_loop(
            config,
            DispatchLoopOptions(interval=1, max_duration_seconds=3),
            run_cycle=run,
            runtime=runtime,
        )
        == 4
    )


def test_final_pr_ready_respects_max_cycles(config, runtime):
    """#2456: final_pr_ready待機中でもmax_cycles到達でLIMIT_REACHEDになる。"""
    run = Mock(
        return_value=outcome(
            phases=[
                PhaseResult(
                    "process_parent_completion",
                    PhaseStatus.SUCCESS,
                    {"status": "final_pr_ready", "pr_number": 99},
                )
            ]
        )
    )
    assert (
        run_dispatch_loop(
            config,
            DispatchLoopOptions(interval=1, max_cycles=2),
            run_cycle=run,
            runtime=runtime,
        )
        == 4
    )
    assert run.call_count == 2
    assert "final_pr_ready pr=#99" in runtime.stderr.getvalue()
