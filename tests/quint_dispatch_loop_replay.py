"""Quint dispatch-loop traces replayed on the production ``run_dispatch_loop`` (#1993).

``specs/quint/dispatch_loop.qnt`` models bounded executions of
``orchestune/dispatch/loop.py`` (lock contention, parent preflight, rate-limit
cooldowns, ``_TIME_BASED_SKIP_REASONS``, ``integrate_only``, deadline cutoffs,
and interrupts).  This module runs the pinned Quint simulator, strictly decodes
ITF traces, replays each trace on the real ``run_dispatch_loop`` via
``_LoopRuntime``, and verifies observed waits, cycles, stop reason, exit code,
and lock release against the model state.
"""

from __future__ import annotations

import io
import json
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.loop import (
    CycleExecutionOutcome,
    DispatchLoopOptions,
    _LoopRuntime,
    run_dispatch_loop,
)
from orchestune.dispatch.reporting.summary import REASON_USAGE_LIMIT_COOLDOWN
from orchestune.dispatch.result import PhaseStatus
from orchestune.forge import ForgeAuthError
from orchestune.infra.process_utils import FileLock
from orchestune.integrator.review_gate import REASON_LOOKUP_UNKNOWN
from orchestune.integrator.types import IntegrationStatus
from orchestune.issue_parsing import ChildDiscoveryResult
from orchestune.labels import StatusLabel
from orchestune.ledger.active_records import (
    ActiveCompletionJournal,
    ActiveWorktree,
    ActiveWorktreeCore,
)
from orchestune.ledger.run_state import RunState
from orchestune.models import IssueRecord
from tests.quint_replay import (
    BACKEND,
    TRACE_NAME,
    Exploration,
    ModelRun,
    ReplayFormatError,
    Step,
    ToolError,
    Trace,
    _run_bounded,
    classify_run,
    decode,
    quint_executable,
)
from tests.verification_contract_test_support import require

ROOT = Path(__file__).resolve().parent.parent
MODEL = ROOT / "specs" / "quint" / "dispatch_loop.qnt"

INVARIANTS: tuple[str, ...] = (
    "noHumanStopDuringTimeBasedSkip",
    "activeWorktreesKeepInterval",
    "cooldownExceedingDeadlineStopsWithoutSleep",
    "preflightFailuresRunZeroCycles",
    "lockAlwaysReleasedOnStop",
    "exitCodeMatchesStopReason",
)

WITNESSES: tuple[str, ...] = (
    "reachedCooldownExtendedWait",
    "reachedActiveWorktreeIntervalPreserved",
    "reachedCooldownDeadlineCutoff",
    "reachedTimeBasedSkipPreventsHumanStop",
    "reachedIntegrateOnlySkipsCooldownWait",
    "reachedPreflightLockContended",
    "reachedInterruptedAfterCycle",
)

REQUIRED_VARS: frozenset[str] = frozenset(
    {
        "phase",
        "lockHeld",
        "lockContended",
        "integrateOnly",
        "parentState",
        "now",
        "wallNow",
        "deadline",
        "cycles",
        "consecutiveErrors",
        "lastWait",
        "waitedCount",
        "activeWorktrees",
        "activeAllHeld",
        "cooldownUntil",
        "stateReadable",
        "interrupted",
        "cycleOutcome",
        "timeBasedSkip",
        "pendingIntegration",
        "stopReason",
        "exitCode",
        "sleptPastDeadline",
        "mbt::actionTaken",
        "mbt::nondetPicks",
    }
)

KNOWN_ACTIONS: frozenset[str] = frozenset(
    {"init", "acquire_lock", "validate_parent", "run_cycle_step", "stutter_stopped"}
)

PARENT_ISSUE = 900
CHILD_ISSUE = 901


def command_line(
    bounds: Exploration,
    *,
    out_dir: Path | None,
    model: str,
    executable: str,
    witnesses: Iterable[str] = (),
) -> list[str]:
    command = [
        executable,
        "run",
        model,
        f"--backend={BACKEND}",
        f"--seed={bounds.seed}",
        f"--max-samples={bounds.max_samples}",
        f"--max-steps={bounds.max_steps}",
        "--verbosity=1",
    ]
    if out_dir is not None:
        command += [
            "--mbt",
            f"--out-itf={(out_dir / TRACE_NAME).as_posix()}",
            f"--n-traces={bounds.n_traces}",
        ]
    command += ["--invariants", *INVARIANTS]
    if witness_tuple := tuple(witnesses):
        command += ["--witnesses", *witness_tuple]
    return command


def run_loop_model(
    bounds: Exploration,
    *,
    out_dir: Path | None = None,
    model: Path = MODEL,
    witnesses: Iterable[str] = (),
) -> ModelRun:
    command = command_line(
        bounds,
        out_dir=out_dir,
        model=str(model),
        executable=str(quint_executable()),
        witnesses=witnesses,
    )
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    done = _run_bounded(command, timeout=bounds.timeout)
    seconds = time.monotonic() - started
    outcome, violated = classify_run(done.returncode, done.stdout)
    traces = tuple(sorted(out_dir.glob("trace_*.itf.json"))) if out_dir else ()
    return ModelRun(
        outcome,
        done.returncode,
        violated,
        tuple(command),
        seconds,
        done.stdout,
        done.stderr,
        traces,
    )


def parse_loop_trace(raw: object) -> Trace:
    if not isinstance(raw, dict) or "states" not in raw or "vars" not in raw:
        raise ReplayFormatError("not an ITF trace (no 'states' / 'vars')")
    meta = raw.get("#meta")
    if not isinstance(meta, dict) or meta.get("format") != "ITF":
        raise ReplayFormatError("'#meta.format' is not ITF")
    if meta.get("status") != "ok":
        raise ReplayFormatError(f"trace status is {meta.get('status')!r}, not 'ok'")
    missing = REQUIRED_VARS - set(raw["vars"])
    if missing:
        raise ReplayFormatError(f"trace lacks variables {sorted(missing)}")
    steps = [_decode_step(idx, enc) for idx, enc in enumerate(raw["states"])]
    if not steps:
        raise ReplayFormatError("trace has no state")
    return Trace(tuple(steps))


def _decode_step(index: int, encoded: dict[str, Any]) -> Step:
    recorded = encoded.get("#meta", {}).get("index")
    if recorded != index:
        raise ReplayFormatError(f"state {index} has recorded index {recorded!r}")
    state = decode({k: v for k, v in encoded.items() if k != "#meta"})
    action = state.get("mbt::actionTaken")
    if not isinstance(action, str) or action not in KNOWN_ACTIONS:
        raise ReplayFormatError(f"state {index}: unsupported action {action!r}")
    picks = state.get("mbt::nondetPicks")
    if not isinstance(picks, dict):
        raise ReplayFormatError(f"state {index}: missing mbt::nondetPicks")
    chosen = {
        name: opt["value"]
        for name, opt in picks.items()
        if isinstance(opt, dict) and opt.get("tag") == "Some"
    }
    return Step(index=index, action=action, picks=chosen, state=state)


@dataclass(frozen=True, slots=True)
class CycleSchedule:
    outcome: str
    time_based_skip: bool
    pending_integration: bool
    active_worktrees: int
    active_all_held: bool
    cooldown_until: int
    state_readable: bool
    interrupt_during_cycle: bool
    interrupt_during_wait: bool
    expected_wait: int | None


@dataclass(slots=True)
class ReplayClock:
    mono: float
    wall: float

    def advance(self, seconds: float) -> None:
        self.mono += seconds
        self.wall += seconds


@dataclass(slots=True)
class ReplayEvent:
    clock: ReplayClock
    waits: list[int] = field(default_factory=list)
    _is_set: bool = False
    interrupt_next_wait: bool = False

    def is_set(self) -> bool:
        return self._is_set

    def set(self) -> None:
        self._is_set = True

    def wait(self, timeout: float | None = None) -> bool:
        seconds = int(timeout or 0)
        self.waits.append(seconds)
        if self.interrupt_next_wait:
            self.interrupt_next_wait = False
            self._is_set = True
            self.clock.advance(1.0)
            return True
        self.clock.advance(float(seconds))
        return False


class _LoopFakeForge:
    def __init__(self, parent_state: str) -> None:
        self._parent_state = parent_state

    def get_issue(self, issue_number: int) -> IssueRecord | None:
        if self._parent_state == "auth_error":
            raise ForgeAuthError("simulated auth failure")
        if self._parent_state == "missing":
            return None
        if self._parent_state == "child":
            return IssueRecord(
                number=issue_number,
                title="child issue",
                body="## Footprint\n```yaml\nparent_issue_number: 800\n```\n",
                labels=(str(StatusLabel.QUEUED),),
                state="OPEN",
                created_at="2026-01-01T00:00:00Z",
            )
        return IssueRecord(
            number=issue_number,
            title="parent issue",
            body="",
            labels=(),
            state="OPEN",
            created_at="2026-01-01T00:00:00Z",
        )


def _extract_schedules(trace: Trace) -> tuple[list[CycleSchedule], list[int]]:
    schedules: list[CycleSchedule] = []
    expected_waits: list[int] = []
    for prev, curr in zip(trace.steps, trace.steps[1:], strict=False):
        if curr.action != "run_cycle_step":
            continue
        if curr.state["cycles"] <= prev.state["cycles"]:
            continue
        waited = curr.state["waitedCount"] > prev.state["waitedCount"]
        wait_val = int(curr.state["lastWait"]) if waited else None
        if wait_val is not None:
            expected_waits.append(wait_val)
        stopped_intr = curr.state["stopReason"] == "interrupted"
        schedules.append(
            CycleSchedule(
                outcome=str(curr.state["cycleOutcome"]),
                time_based_skip=bool(curr.state["timeBasedSkip"]),
                pending_integration=bool(curr.state["pendingIntegration"]),
                active_worktrees=int(curr.state["activeWorktrees"]),
                active_all_held=bool(curr.state["activeAllHeld"]),
                cooldown_until=int(curr.state["cooldownUntil"]),
                state_readable=bool(curr.state["stateReadable"]),
                interrupt_during_cycle=stopped_intr and not waited,
                interrupt_during_wait=stopped_intr and waited,
                expected_wait=wait_val,
            )
        )
    return schedules, expected_waits


def _build_outcome(schedule: CycleSchedule) -> CycleExecutionOutcome:
    if schedule.outcome == "auth_error":
        return CycleExecutionOutcome(exit_code=1, auth_error=True)
    if schedule.outcome == "transient_error":
        return CycleExecutionOutcome(exit_code=1, error_message="transient")
    skips = (
        (SimpleNamespace(issue_number=CHILD_ISSUE, reason=REASON_USAGE_LIMIT_COOLDOWN),)
        if schedule.time_based_skip
        else ()
    )
    integrator_report = _integrator_report_for(schedule)
    post_cycle = _post_cycle_for(schedule.outcome)
    run_result = SimpleNamespace(
        integrator_run_report=integrator_report,
        post_cycle_results=post_cycle,
        report=SimpleNamespace(
            selected=(),
            completion_events=(),
            promotion_events=(),
            forge_warnings=(),
            skips=skips,
        ),
        pre_integration_report=None,
        scheduling_deferred_reason=None,
    )
    return CycleExecutionOutcome(exit_code=0, run_result=run_result)


def _integrator_report_for(schedule: CycleSchedule) -> dict[str, Any] | None:
    if schedule.outcome == "review_gate_blocked":
        return {
            "status": IntegrationStatus.REVIEW_GATE_BLOCKED,
            "child_review_gate_failures": [
                {"issue_number": CHILD_ISSUE, "reason": "review_missing"}
            ],
        }
    if schedule.outcome == "review_gate_transient":
        return {
            "status": IntegrationStatus.REVIEW_GATE_BLOCKED,
            "child_review_gate_failures": [
                {"issue_number": CHILD_ISSUE, "reason": REASON_LOOKUP_UNKNOWN}
            ],
        }
    if schedule.pending_integration:
        return {"status": IntegrationStatus.SEMANTIC_REVIEW_PENDING}
    return None


def _post_cycle_for(outcome: str) -> list[Any]:
    if outcome == "parent_completed":
        return [
            SimpleNamespace(
                phase_name="process_parent_completion",
                status=PhaseStatus.SUCCESS,
                report={"status": "parent_closed"},
            )
        ]
    if outcome == "parent_human_stop":
        return [
            SimpleNamespace(
                phase_name="process_parent_completion",
                status=PhaseStatus.SUCCESS,
                report={"status": "final_pr_conflict"},
            )
        ]
    return []


def _build_run_state(schedule: CycleSchedule) -> RunState:
    worktrees: dict[str, ActiveWorktree] = {}
    for idx in range(schedule.active_worktrees):
        issue_num = CHILD_ISSUE + idx
        wt = ActiveWorktree(
            core=ActiveWorktreeCore(
                issue_number=issue_num,
                branch=f"claude/issue-{issue_num}-task",
                worktree_path=f"/tmp/wt-{issue_num}",
                declared_footprint=(),
            ),
            completion=ActiveCompletionJournal(
                completion_handoff_ready=schedule.active_all_held
            ),
        )
        worktrees[str(issue_num)] = wt
    cooldowns = (
        {"claude-cli": float(schedule.cooldown_until)}
        if schedule.cooldown_until > 0
        else {}
    )
    return RunState(active_worktrees=worktrees, usage_limit_cooldowns=cooldowns)


def _child_record(label: str) -> IssueRecord:
    return IssueRecord(
        number=CHILD_ISSUE,
        title="child",
        body="",
        labels=(label,),
        state="OPEN",
        created_at="2026-01-01T00:00:00Z",
    )


def _make_runtime(
    parent_state: str,
    clock: ReplayClock,
    event: ReplayEvent,
    stderr: io.StringIO,
    current_box: list[CycleSchedule | None],
) -> _LoopRuntime:
    def load_state(_path: Path) -> RunState:
        current = current_box[0]
        if current is None:
            return RunState()
        if not current.state_readable:
            raise OSError("simulated unreadable run_state.json")
        return _build_run_state(current)

    def find_children(_forge: Any, _parent: int) -> ChildDiscoveryResult:
        current = current_box[0]
        if current is None:
            return _preflight_children(parent_state)
        label = (
            StatusLabel.BLOCKED_HUMAN_REVIEW
            if current.outcome == "all_children_blocked"
            else StatusLabel.QUEUED
        )
        return ChildDiscoveryResult(
            issues=[_child_record(label)], metadata_search_supported=True
        )

    return _LoopRuntime(
        monotonic=lambda: clock.mono,
        wall_clock=lambda: clock.wall,
        event_factory=lambda: event,  # type: ignore[arg-type,return-value]
        stderr=stderr,
        load_run_state_readonly=load_state,
        find_children_by_parent=find_children,
    )


def _preflight_children(parent_state: str) -> ChildDiscoveryResult:
    if parent_state == "auth_error":
        raise ForgeAuthError("simulated preflight auth error")
    if parent_state == "transient_error":
        raise RuntimeError("simulated transient discovery failure")
    if parent_state in ("empty", "child", "missing"):
        return ChildDiscoveryResult(issues=[], metadata_search_supported=True)
    return ChildDiscoveryResult(
        issues=[_child_record(StatusLabel.QUEUED)], metadata_search_supported=True
    )


def _assert_lock_released(lock_path: Path) -> None:
    probe = FileLock(lock_path, timeout=0.0)
    probe.acquire()
    probe.release()


def replay_loop_trace(
    trace: Trace,
    tmp_path: Path,
    *,
    loop_runner: Callable[..., int] = run_dispatch_loop,
) -> dict[str, Any]:
    """Replay one decoded Quint ITF trace on ``run_dispatch_loop`` and verify."""
    initial = trace.steps[0].state
    final = trace.steps[-1].state
    require(
        "quint-dispatch-loop",
        final["phase"] == "stopped",
        f"trace did not reach terminal stopped state (ended in {final['phase']!r})",
    )
    schedules, expected_waits = _extract_schedules(trace)
    clock = ReplayClock(mono=float(initial["now"]), wall=float(initial["wallNow"]))
    event = ReplayEvent(clock=clock)
    stderr = io.StringIO()
    current_box: list[CycleSchedule | None] = [None]
    cursor = [0]

    def run_cycle(_cfg: DispatcherConfig) -> CycleExecutionOutcome:
        idx = cursor[0]
        require(
            "quint-dispatch-loop",
            idx < len(schedules),
            f"unexpected extra cycle #{idx + 1}",
        )
        schedule = schedules[idx]
        cursor[0] += 1
        current_box[0] = schedule
        if schedule.interrupt_during_cycle:
            event.set()
        if schedule.interrupt_during_wait:
            event.interrupt_next_wait = True
        return _build_outcome(schedule)

    tmp_path.mkdir(parents=True, exist_ok=True)
    state_path = tmp_path / "run_state.json"
    lock_path = state_path.with_suffix(".dispatch-loop.lock")
    config = DispatcherConfig(
        parent_issue_number=PARENT_ISSUE,
        dispatch_target=SimpleNamespace(target_name="claude-cli"),  # type: ignore[arg-type]
        run_state_path=state_path,
        events_log_path=tmp_path / "events.jsonl",
        forge=_LoopFakeForge(str(initial["parentState"])),  # type: ignore[arg-type]
        integrate_only=bool(initial["integrateOnly"]),
    )
    options = DispatchLoopOptions(
        interval=60, max_cycles=4, max_duration_seconds=240, max_consecutive_errors=3
    )
    runtime = _make_runtime(
        str(initial["parentState"]), clock, event, stderr, current_box
    )

    holder = FileLock(lock_path, timeout=0.0) if initial["lockContended"] else None
    if holder is not None:
        holder.acquire()
    try:
        exit_code = loop_runner(config, options, run_cycle=run_cycle, runtime=runtime)
    finally:
        if holder is not None:
            holder.release()

    _verify_replay_outcome(
        final=final,
        exit_code=exit_code,
        observed_cycles=cursor[0],
        observed_waits=event.waits,
        expected_waits=expected_waits,
        stderr_text=stderr.getvalue(),
        lock_path=lock_path,
    )
    return {
        "exit_code": exit_code,
        "stop_reason": final["stopReason"],
        "cycles": cursor[0],
        "waits": list(event.waits),
    }


def _verify_replay_outcome(
    *,
    final: Mapping[str, Any],
    exit_code: int,
    observed_cycles: int,
    observed_waits: list[int],
    expected_waits: list[int],
    stderr_text: str,
    lock_path: Path,
) -> None:
    expected_code = int(final["exitCode"])
    expected_reason = str(final["stopReason"])
    expected_cycles = int(final["cycles"])
    require(
        "quint-dispatch-loop",
        exit_code == expected_code,
        f"exit_code mismatch: got {exit_code}, expected {expected_code} ({expected_reason})",
    )
    require(
        "quint-dispatch-loop",
        observed_cycles == expected_cycles,
        f"cycles mismatch: got {observed_cycles}, expected {expected_cycles}",
    )
    require(
        "quint-dispatch-loop",
        observed_waits == expected_waits,
        f"waits mismatch: got {observed_waits}, expected {expected_waits}",
    )
    expected_marker = (
        f"[orchestune:loop] {expected_reason} exit_code={expected_code} "
        f"cycles={expected_cycles} "
    )
    require(
        "quint-dispatch-loop",
        expected_marker in stderr_text,
        f"summary line missing {expected_marker!r}; stderr was:\n{stderr_text}",
    )
    _assert_lock_released(lock_path)


def load_trace_file(path: Path) -> Trace:
    return parse_loop_trace(json.loads(path.read_text(encoding="utf-8")))


__all__ = [
    "Exploration",
    "INVARIANTS",
    "MODEL",
    "ReplayFormatError",
    "ToolError",
    "WITNESSES",
    "load_trace_file",
    "parse_loop_trace",
    "replay_loop_trace",
    "run_loop_model",
]
