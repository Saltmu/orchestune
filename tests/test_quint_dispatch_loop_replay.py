"""Bounded Quint exploration and production replay for ``dispatch --loop`` (#1993)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from orchestune.dispatch import loop as loop_module
from tests.quint_dispatch_loop_replay import (
    WITNESSES,
    Exploration,
    load_trace_file,
    replay_loop_trace,
    run_loop_model,
)
from tests.quint_replay import Step, Trace, witness_counts
from tests.verification_contract_test_support import ContractViolation

EXPLORATION = Exploration(seed="0x2f9c", max_samples=500, max_steps=25, n_traces=50)


def _synthetic_trace(steps: list[tuple[str, dict[str, Any]]]) -> Trace:
    base: dict[str, Any] = {
        "phase": "init",
        "lockHeld": False,
        "lockContended": False,
        "integrateOnly": False,
        "parentState": "valid",
        "now": 100,
        "wallNow": 1000,
        "deadline": 340,
        "cycles": 0,
        "consecutiveErrors": 0,
        "lastWait": 0,
        "waitedCount": 0,
        "activeWorktrees": 0,
        "activeAllHeld": False,
        "cooldownUntil": 0,
        "stateReadable": True,
        "interrupted": False,
        "cycleOutcome": "none",
        "timeBasedSkip": False,
        "pendingIntegration": False,
        "stopReason": "none",
        "exitCode": -1,
        "sleptPastDeadline": False,
    }
    built: list[Step] = []
    cur = dict(base)
    for idx, (action, updates) in enumerate(steps):
        cur = {**cur, **updates}
        built.append(Step(index=idx, action=action, picks={}, state=dict(cur)))
    return Trace(tuple(built))


def test_bounded_exploration_replays_on_production(tmp_path: Path) -> None:
    """Explore ``dispatch_loop.qnt`` and replay all sampled traces on ``run_dispatch_loop``."""
    out_dir = tmp_path / "traces"
    run = run_loop_model(EXPLORATION, out_dir=out_dir, witnesses=WITNESSES)
    assert run.outcome == "ok", f"quint run failed: {run.stdout}\n{run.stderr}"
    assert len(run.traces) == EXPLORATION.n_traces

    counts = witness_counts(run.stdout)
    missing = [name for name in WITNESSES if counts.get(name, 0) < 1]
    assert not missing, f"unreached witnesses: {missing} (counts={counts})"

    for idx, trace_path in enumerate(run.traces):
        trace = load_trace_file(trace_path)
        replay_loop_trace(trace, tmp_path / f"replay_{idx}")


def test_fault_control_detects_cooldown_extension_with_active_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fault injection: extending wait past interval while active_worktrees > 0 must fail."""
    trace = _synthetic_trace(
        [
            ("init", {}),
            ("acquire_lock", {"phase": "preflight", "lockHeld": True}),
            ("validate_parent", {"phase": "running"}),
            (
                "run_cycle_step",
                {
                    "cycles": 1,
                    "activeWorktrees": 1,
                    "cooldownUntil": 1150,
                    "cycleOutcome": "rate_limit",
                    "lastWait": 60,
                    "waitedCount": 1,
                    "now": 160,
                    "wallNow": 1060,
                },
            ),
            (
                "run_cycle_step",
                {
                    "phase": "stopped",
                    "lockHeld": False,
                    "cycles": 2,
                    "activeWorktrees": 0,
                    "cooldownUntil": 0,
                    "cycleOutcome": "parent_completed",
                    "lastWait": 0,
                    "stopReason": "parent_completed",
                    "exitCode": 0,
                },
            ),
        ]
    )
    replay_loop_trace(trace, tmp_path / "clean")

    real_wait = loop_module._wait

    def faulty_wait(
        session: Any, runtime: Any, outcome: Any, seconds: int, cd: Any
    ) -> None:
        real_wait(session, runtime, outcome, 150 if seconds == 60 else seconds, cd)

    monkeypatch.setattr(loop_module, "_wait", faulty_wait)
    with pytest.raises(ContractViolation, match="waits mismatch"):
        replay_loop_trace(trace, tmp_path / "faulty")


def test_fault_control_detects_human_stop_during_time_based_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fault injection: stopping for human intervention despite time-based skip must fail."""
    trace = _synthetic_trace(
        [
            ("init", {}),
            ("acquire_lock", {"phase": "preflight", "lockHeld": True}),
            ("validate_parent", {"phase": "running"}),
            (
                "run_cycle_step",
                {
                    "cycles": 1,
                    "cycleOutcome": "review_gate_blocked",
                    "timeBasedSkip": True,
                    "lastWait": 60,
                    "waitedCount": 1,
                    "now": 160,
                    "wallNow": 1060,
                },
            ),
            (
                "run_cycle_step",
                {
                    "phase": "stopped",
                    "lockHeld": False,
                    "cycles": 2,
                    "cycleOutcome": "parent_completed",
                    "timeBasedSkip": False,
                    "lastWait": 0,
                    "stopReason": "parent_completed",
                    "exitCode": 0,
                },
            ),
        ]
    )
    replay_loop_trace(trace, tmp_path / "clean")

    monkeypatch.setattr(loop_module, "_has_time_based_skips", lambda _reports: False)
    with pytest.raises(ContractViolation, match="exit_code mismatch"):
        replay_loop_trace(trace, tmp_path / "faulty")


def test_fault_control_detects_sleep_past_deadline_on_long_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fault injection: sleeping instead of stopping when cooldown exceeds deadline must fail."""
    trace = _synthetic_trace(
        [
            ("init", {}),
            ("acquire_lock", {"phase": "preflight", "lockHeld": True}),
            ("validate_parent", {"phase": "running"}),
            (
                "run_cycle_step",
                {
                    "phase": "stopped",
                    "lockHeld": False,
                    "cycles": 1,
                    "cooldownUntil": 1300,
                    "cycleOutcome": "rate_limit",
                    "lastWait": 0,
                    "waitedCount": 0,
                    "stopReason": "limit_reached",
                    "exitCode": 4,
                },
            ),
        ]
    )
    replay_loop_trace(trace, tmp_path / "clean")

    real_after = loop_module._after_cycle

    def faulty_after(
        config: Any,
        options: Any,
        runtime: Any,
        session: Any,
        outcome: Any,
        _deadline: float,
    ) -> Any:
        return real_after(config, options, runtime, session, outcome, 10_000.0)

    monkeypatch.setattr(loop_module, "_after_cycle", faulty_after)
    with pytest.raises(
        ContractViolation, match="unexpected extra cycle|waits mismatch"
    ):
        replay_loop_trace(trace, tmp_path / "faulty")
