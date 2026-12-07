"""Bounded Quint exploration and production replay for ``integrator`` (#2287)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from orchestune.integrator.execution import ExecutionFailure
from orchestune.integrator.task_branch_source import TaskBranchSource
from tests.quint_integrator_attempt_replay import (
    WITNESSES,
    Exploration,
    load_trace_file,
    replay_integrator_attempt_trace,
    run_integrator_attempt_model,
)
from tests.quint_replay import Step, Trace, witness_counts
from tests.verification_contract_test_support import ContractViolation

EXPLORATION = Exploration(seed="0x2f9c", max_samples=500, max_steps=20, n_traces=30)


def _synthetic_trace(steps: list[tuple[str, dict[str, Any]]]) -> Trace:
    base: dict[str, Any] = {
        "phase": "init",
        "canonicalState": "present",
        "prEvidence": "none",
        "reopened": False,
        "reachable": True,
        "canonicalReappeared": False,
        "alreadyMerged": False,
        "resolvedOk": False,
        "parentCasRejected": False,
        "staleMarkerSet": False,
        "retryCount": 0,
        "stopConfirmed": True,
        "rollbackConfirmed": True,
        "sideEffectState": "none",
        "childStatus": "done",
        "parentBlockedHuman": False,
        "resultStatus": "none",
        "mergedApplied": False,
    }
    built: list[Step] = []
    cur = dict(base)
    for idx, (action, updates) in enumerate(steps):
        cur = {**cur, **updates}
        built.append(Step(index=idx, action=action, picks={}, state=dict(cur)))
    return Trace(tuple(built))


def test_bounded_exploration_replays_on_production(tmp_path: Path) -> None:
    """Explore ``integrator_attempt.qnt`` and replay all sampled traces in memory."""
    out_dir = tmp_path / "traces"
    run = run_integrator_attempt_model(
        EXPLORATION, out_dir=out_dir, witnesses=WITNESSES
    )
    assert run.outcome == "ok", f"quint run failed: {run.stdout}\n{run.stderr}"
    assert len(run.traces) == EXPLORATION.n_traces

    counts = witness_counts(run.stdout)
    missing = [name for name in WITNESSES if counts.get(name, 0) < 1]
    assert not missing, f"unreached witnesses: {missing} (counts={counts})"

    for trace_path in run.traces:
        replay_integrator_attempt_trace(load_trace_file(trace_path))


def test_fault_control_detects_2253_absent_merged_requeue_regression(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fault injection (#2253): ignoring already-merged PR on ABSENT branch must fail."""
    trace = _synthetic_trace(
        [
            (
                "init",
                {
                    "canonicalState": "absent",
                    "prEvidence": "verified_merged",
                    "reopened": False,
                    "reachable": True,
                    "canonicalReappeared": False,
                },
            ),
            (
                "resolve_branch",
                {
                    "phase": "done",
                    "resolvedOk": True,
                    "alreadyMerged": True,
                    "childStatus": "closed",
                    "resultStatus": "success",
                },
            ),
        ]
    )
    replay_integrator_attempt_trace(trace)

    monkeypatch.setattr(
        TaskBranchSource,
        "_verified_already_merged_absent_branch",
        lambda self, task, canonical, base_branch: None,
    )
    with pytest.raises(
        ContractViolation, match="resolve_and_fetch resolvedOk mismatch"
    ):
        replay_integrator_attempt_trace(trace)


def test_fault_control_detects_unconfirmed_rollback_marked_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fault injection: treating an unconfirmed rollback as safe must fail replay."""
    trace = _synthetic_trace(
        [
            ("init", {"canonicalState": "present"}),
            ("resolve_branch", {"phase": "resolved", "resolvedOk": True}),
            (
                "run_merge_and_ci",
                {
                    "phase": "blocked_human",
                    "rollbackConfirmed": False,
                    "parentBlockedHuman": True,
                    "resultStatus": "execution_cleanup_failed",
                },
            ),
        ]
    )
    replay_integrator_attempt_trace(trace)

    monkeypatch.setattr(ExecutionFailure, "confirmed_safe", property(lambda self: True))
    with pytest.raises(
        ContractViolation, match="unconfirmed rollback/write must not be safe"
    ):
        replay_integrator_attempt_trace(trace)


def test_replay_allows_successful_retry_after_two_safe_timeouts() -> None:
    """Two safe timeouts followed by a passing run_merge_and_ci must replay cleanly."""
    trace = _synthetic_trace(
        [
            ("init", {"canonicalState": "present"}),
            ("resolve_branch", {"phase": "resolved", "resolvedOk": True}),
            (
                "run_merge_and_ci",
                {
                    "phase": "resolved",
                    "retryCount": 1,
                    "resultStatus": "execution_timed_out",
                },
            ),
            (
                "run_merge_and_ci",
                {
                    "phase": "resolved",
                    "retryCount": 2,
                    "resultStatus": "execution_timed_out",
                },
            ),
            (
                "run_merge_and_ci",
                {
                    "phase": "merged",
                    "mergedApplied": True,
                    "retryCount": 2,
                    "resultStatus": "none",
                },
            ),
        ]
    )
    replay_integrator_attempt_trace(trace)


def test_replay_verifies_stale_marker_cleared_after_consecutive_cas_escalation() -> (
    None
):
    """Second consecutive CAS rejection escalates and clears the parent stale marker."""
    trace = _synthetic_trace(
        [
            ("init", {"canonicalState": "present"}),
            ("resolve_branch", {"phase": "resolved", "resolvedOk": True}),
            ("run_merge_and_ci", {"phase": "merged", "mergedApplied": True}),
            (
                "push_parent_cas",
                {
                    "phase": "merged",
                    "parentCasRejected": True,
                    "staleMarkerSet": True,
                    "parentBlockedHuman": False,
                    "resultStatus": "parent_branch_advanced",
                },
            ),
            (
                "push_parent_cas",
                {
                    "phase": "blocked_human",
                    "parentCasRejected": True,
                    "staleMarkerSet": False,
                    "parentBlockedHuman": True,
                    "resultStatus": "parent_branch_advanced",
                },
            ),
        ]
    )
    replay_integrator_attempt_trace(trace)
