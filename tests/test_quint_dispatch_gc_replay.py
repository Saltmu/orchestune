"""Bounded Quint exploration and production replay for ``dispatch/gc`` (#2288)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from orchestune.dispatch.cycle.cache import CycleCache
from orchestune.dispatch.gc import completion as gc_completion_mod
from tests import quint_dispatch_gc_replay as gc_replay_mod
from tests.quint_dispatch_gc_replay import (
    WITNESSES,
    Exploration,
    load_trace_file,
    replay_dispatch_gc_trace,
    run_dispatch_gc_model,
)
from tests.quint_replay import Step, Trace, witness_counts
from tests.verification_contract_test_support import ContractViolation

EXPLORATION = Exploration(seed="0x2f9c", max_samples=500, max_steps=20, n_traces=30)


def _synthetic_trace(steps: list[tuple[str, dict[str, Any]]]) -> Trace:
    base: dict[str, Any] = {
        "phase": "running",
        "execMode": "local",
        "issueStatus": "in_progress",
        "activePresent": True,
        "completionReserved": False,
        "handoffMatches": False,
        "priorParentMerged": False,
        "recordedCompletion": False,
        "outcomeLive": "absent",
        "cacheEpoch": 0,
        "cachedOutcome": "none",
        "cachedEpoch": 0,
        "externalHold": False,
        "dirtyWorktree": False,
        "reclaimCount": 0,
        "hasFootprintConflict": False,
        "externalLockLabel": False,
        "externalLockCommented": False,
        "unlockedExistingLock": False,
        "requeuedOnUnlock": False,
        "lockSynced": False,
        "lastActionHeld": False,
        "unknownReadOccurred": False,
    }
    built: list[Step] = []
    cur = dict(base)
    for idx, (action, updates) in enumerate(steps):
        cur = {**cur, **updates}
        built.append(Step(index=idx, action=action, picks={}, state=dict(cur)))
    return Trace(tuple(built))


def test_bounded_exploration_replays_on_production(tmp_path: Path) -> None:
    """Explore ``dispatch_gc.qnt`` and replay all sampled traces in memory."""
    out_dir = tmp_path / "traces"
    run = run_dispatch_gc_model(EXPLORATION, out_dir=out_dir, witnesses=WITNESSES)
    assert run.outcome == "ok", f"quint run failed: {run.stdout}\n{run.stderr}"
    assert len(run.traces) == EXPLORATION.n_traces

    counts = witness_counts(run.stdout)
    missing = [name for name in WITNESSES if counts.get(name, 0) < 1]
    assert not missing, f"unreached witnesses: {missing} (counts={counts})"

    for trace_path in run.traces:
        replay_dispatch_gc_trace(load_trace_file(trace_path))


def test_fault_control_detects_2254_external_lock_on_same_cycle_prior_merge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fault injection (#2254): dropping completed_issue_numbers must fail lock sync."""
    trace = _synthetic_trace(
        [
            ("init", {"hasFootprintConflict": True, "externalLockLabel": False}),
            (
                "reconcile_prior_merge",
                {"priorParentMerged": True, "issueStatus": "queued"},
            ),
            (
                "sync_external_locks",
                {
                    "lockSynced": True,
                    "externalLockLabel": False,
                    "externalLockCommented": False,
                },
            ),
        ]
    )
    replay_dispatch_gc_trace(trace)

    real_scan = gc_replay_mod.scan_external_locks

    def faulty_scan(*args: Any, **kwargs: Any) -> Any:
        kwargs["completed_issue_numbers"] = ()
        return real_scan(*args, **kwargs)

    monkeypatch.setattr(gc_replay_mod, "scan_external_locks", faulty_scan)
    with pytest.raises(ContractViolation, match="externalLockLabel mismatch"):
        replay_dispatch_gc_trace(trace)


def test_fault_control_detects_missing_cycle_cache_exit_invalidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fault injection (#2269): omitting notify_execution_exited leaves stale ABSENT."""
    trace = _synthetic_trace(
        [
            ("init", {}),
            (
                "prime_outcome_cache",
                {"outcomeLive": "absent", "cachedOutcome": "absent", "cachedEpoch": 0},
            ),
            (
                "worker_exit_and_cache",
                {
                    "phase": "exited",
                    "outcomeLive": "done",
                    "cacheEpoch": 1,
                    "cachedOutcome": "none",
                },
            ),
        ]
    )
    replay_dispatch_gc_trace(trace)

    monkeypatch.setattr(CycleCache, "notify_execution_exited", lambda self, issue: None)
    with pytest.raises(ContractViolation, match="cacheEpoch mismatch"):
        replay_dispatch_gc_trace(trace)


def test_fault_control_detects_not_needed_dirty_worktree_hold_regression(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fault injection: skipping dirty-worktree hold on not_needed must fail replay."""
    trace = _synthetic_trace(
        [
            ("init", {"dirtyWorktree": True}),
            (
                "worker_exit_and_cache",
                {
                    "phase": "exited",
                    "outcomeLive": "not_needed",
                    "cacheEpoch": 1,
                    "cachedOutcome": "none",
                },
            ),
            (
                "gc_step",
                {
                    "phase": "exited",
                    "activePresent": True,
                    "recordedCompletion": False,
                    "reclaimCount": 0,
                    "lastActionHeld": True,
                },
            ),
        ]
    )
    replay_dispatch_gc_trace(trace)

    monkeypatch.setattr(
        gc_completion_mod, "_decide_not_needed_dirty_worktree", lambda _active: False
    )
    with pytest.raises(ContractViolation, match="activePresent mismatch"):
        replay_dispatch_gc_trace(trace)
