"""Run bounded, sequential apply cycles while holding a repository-wide loop lock."""

from __future__ import annotations

import math
import shlex
import signal
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import IntEnum, StrEnum
from pathlib import Path
from threading import Event
from types import FrameType
from typing import Any, TextIO

from orchestune.config_contracts import ConfigError
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.remote_lock import (
    DispatchLockError,
    DispatchLockSession,
    active_lock_session,
    current_lock_repo_root,
    resolve_lock_repo_root,
)
from orchestune.dispatch.reporting.summary import (
    REASON_EARLY_DEATH_BACKOFF,
    REASON_REVIEW_TIMEOUT_BACKOFF,
    REASON_USAGE_LIMIT_BACKOFF,
    REASON_USAGE_LIMIT_COOLDOWN,
)
from orchestune.dispatch.result import PhaseStatus
from orchestune.execution_profiles import extract_target_name
from orchestune.forge import Forge, ForgeAuthError
from orchestune.infra.cli_output import CliOutput, make_output
from orchestune.infra.cli_progress import progress
from orchestune.infra.process_utils import FileLock, FileLockContentionError
from orchestune.integrator.review_gate import REASON_LOOKUP_UNKNOWN
from orchestune.integrator.types import IntegrationStatus
from orchestune.issue_parsing import (
    ChildDiscoveryResult,
    effective_parent_number,
    find_children_by_parent,
)
from orchestune.labels import STATUS_LABEL_PREFIX, StatusLabel
from orchestune.ledger.active_lifecycle import ActiveWorktreeLifecycle, lifecycle
from orchestune.ledger.active_records import ActiveWorktree
from orchestune.ledger.run_state import (
    USAGE_LIMIT_TARGET,
    RunState,
    load_run_state_readonly,
)
from orchestune.models import IssueRecord
from orchestune.operator_guidance import (
    format_integrator_warning_guidance,
    format_layer2_review_gate_guidance,
    format_semantic_review_warning_guidance,
)


class DispatchLoopExitCode(IntEnum):
    COMPLETED = 0
    ERROR = 1
    CONFIG_OR_LOCK_ERROR = 2
    HUMAN_INTERVENTION_REQUIRED = 3
    LIMIT_REACHED = 4
    INTERRUPTED = 130


class LoopStopReason(StrEnum):
    PARENT_COMPLETED = "parent_completed"
    AUTH_ERROR = "auth_error"
    CONSECUTIVE_ERRORS = "consecutive_errors"
    INVALID_PARENT = "invalid_parent"
    LOCK_CONTENDED = "lock_contended"
    HUMAN_INTERVENTION_REQUIRED = "human_intervention_required"
    LIMIT_REACHED = "limit_reached"
    INTERRUPTED = "interrupted"


_EXIT_CODES = {
    LoopStopReason.PARENT_COMPLETED: DispatchLoopExitCode.COMPLETED,
    LoopStopReason.AUTH_ERROR: DispatchLoopExitCode.ERROR,
    LoopStopReason.CONSECUTIVE_ERRORS: DispatchLoopExitCode.ERROR,
    LoopStopReason.INVALID_PARENT: DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR,
    LoopStopReason.LOCK_CONTENDED: DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR,
    LoopStopReason.HUMAN_INTERVENTION_REQUIRED: DispatchLoopExitCode.HUMAN_INTERVENTION_REQUIRED,
    LoopStopReason.LIMIT_REACHED: DispatchLoopExitCode.LIMIT_REACHED,
    LoopStopReason.INTERRUPTED: DispatchLoopExitCode.INTERRUPTED,
}


@dataclass(frozen=True)
class DispatchLoopOptions:
    interval: int = 180
    max_cycles: int | None = None
    max_duration_seconds: int = 28800
    max_consecutive_errors: int = 3
    bell: bool = False
    stop_at_final_pr: bool = False


@dataclass(frozen=True)
class CycleExecutionOutcome:
    exit_code: int
    run_result: Any | None = None
    auth_error: bool = False
    report_path: Path | None = None
    error_message: str | None = None
    lock_contended: bool = False
    remote_lock_error: str | None = None


@dataclass(frozen=True)
class _LoopRuntime:
    monotonic: Callable[[], float] = time.monotonic
    wall_clock: Callable[[], float] = time.time
    event_factory: Callable[[], Event] = Event
    stderr: TextIO = field(default_factory=lambda: sys.stderr)
    make_output: Callable[[TextIO], CliOutput] = make_output
    load_run_state_readonly: Callable[[Path], RunState] = load_run_state_readonly
    find_children_by_parent: Callable[[Forge, int], ChildDiscoveryResult] = (
        find_children_by_parent
    )
    open_lock: Callable[[DispatcherConfig], DispatchLockSession | None] | None = None
    before_cycle_guard: Callable[[], LoopStopReason | None] | None = None


def resolve_loop_options(
    parsed: Any,
    *,
    apply: bool,
    report_path: Path | None,
) -> DispatchLoopOptions | None:
    values = {
        name: value
        for name in (
            "interval",
            "max_cycles",
            "max_duration_seconds",
            "max_consecutive_errors",
        )
        if (value := getattr(parsed, name, None)) is not None
    }
    bell = bool(getattr(parsed, "bell", False))
    stop_at_final_pr = bool(getattr(parsed, "stop_at_final_pr", False))
    if not getattr(parsed, "loop", False):
        if values or bell or stop_at_final_pr:
            raise ConfigError("Loop options require --loop")
        return None
    if not apply:
        raise ConfigError(
            "--loop requires --apply. For read-only monitoring use orchestune status --watch or orchestune status -p <N> --dispatch-report <path>."
        )
    if report_path is not None:
        raise ConfigError("ORCHESTUNE_DISPATCH_REPORT_PATH cannot be used with --loop")
    return DispatchLoopOptions(**values, bell=bell, stop_at_final_pr=stop_at_final_pr)


@contextmanager
def _interrupt_handlers(event: Event, stderr: TextIO) -> Iterator[None]:
    def interrupt(signum: int, frame: FrameType | None) -> None:
        if event.is_set():
            handlers.close()
            raise KeyboardInterrupt
        event.set()
        print(
            "[orchestune:loop] Interrupt received; stopping safely after current cycle (press Ctrl+C again to force stop)",
            file=stderr,
            flush=True,
        )

    with ExitStack() as handlers:
        for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            signum = getattr(signal, name, None)
            if signum is not None:
                previous = signal.signal(signum, interrupt)
                handlers.callback(signal.signal, signum, previous)
        yield


def select_parent_report(
    report: Any, parent_issue: int | None
) -> tuple[dict[str, Any] | None, bool]:
    """Select the current parent's integration report, including composite runs."""
    if not isinstance(report, dict):
        return None, False
    status = report.get("status")
    if getattr(status, "value", status) not in (
        IntegrationStatus.COMPOSITE_SUCCESS,
        IntegrationStatus.COMPOSITE_PARTIAL_SUCCESS,
        IntegrationStatus.COMPOSITE_FAILURE,
    ):
        return report, True
    details = report.get("details")
    if (
        not isinstance(parent_issue, int)
        or isinstance(parent_issue, bool)
        or not isinstance(details, dict)
    ):
        return None, False
    chosen = details.get(f"issue_{parent_issue}")
    return (chosen, True) if isinstance(chosen, dict) else (None, False)


def _integration_pending(result: Any, parent: int) -> bool:
    if result is None:
        return False
    report, _ = select_parent_report(result.integrator_run_report, parent)
    return report is not None and report.get("status") in (
        IntegrationStatus.SEMANTIC_REVIEW_PENDING,
        IntegrationStatus.REMOTE_CI_PENDING,
        IntegrationStatus.EXECUTION_TIMED_OUT,
    )


def _review_gate_report(result: Any, parent: int) -> dict[str, Any] | None:
    if result is None:
        return None
    report, _ = select_parent_report(result.integrator_run_report, parent)
    if report is None:
        return None
    status = report.get("status")
    if getattr(status, "value", status) == IntegrationStatus.REVIEW_GATE_BLOCKED.value:
        return report
    return None


def _format_gate_failure(raw: dict[str, Any]) -> str:
    issue = raw.get("issue_number")
    reason = raw.get("reason")
    verdict = raw.get("verdict")
    target = (
        f"#{issue}" if isinstance(issue, int) and not isinstance(issue, bool) else ""
    )
    details: list[str] = []
    if isinstance(reason, str) and reason:
        details.append(reason)
    if isinstance(verdict, str) and verdict and verdict != reason:
        details.append(f"verdict={verdict}")
    if target and details:
        return f"{target}({', '.join(details)})"
    return target or ", ".join(details)


def _format_limited(items: list[str], *, limit: int = 3) -> str:
    shown = ", ".join(items[:limit])
    return f"{shown} (+{len(items) - limit})" if len(items) > limit else shown


def _review_gate_line(report: dict[str, Any], parent: int) -> str:
    raw_failures = report.get("child_review_gate_failures")
    failures = (
        [
            text
            for item in raw_failures
            if isinstance(item, dict) and (text := _format_gate_failure(item))
        ]
        if isinstance(raw_failures, list)
        else []
    )
    if failures:
        detail = f"targets={_format_limited(failures)}"
        return (
            f"[orchestune:loop] review_gate_blocked {detail}; "
            f"run: orchestune status -p {parent}"
        )
    layer2 = format_layer2_review_gate_guidance(report)
    if layer2 is not None:
        return f"[orchestune:loop] review_gate_blocked {layer2}"
    error = report.get("error")
    first_line = (
        error.strip().splitlines()[0]
        if isinstance(error, str) and error.strip()
        else "unknown"
    )
    return (
        f"[orchestune:loop] review_gate_blocked reason={first_line}; "
        f"run: orchestune status -p {parent}"
    )


def _held_completions(result: Any) -> tuple[list[tuple[int, str]], bool]:
    held: list[tuple[int, str]] = []
    seen: set[tuple[int, str]] = set()
    has_other = False
    for report in (result.pre_integration_report, result.report):
        if report is None:
            continue
        for event in report.completion_events:
            if getattr(event, "action", None) != "completion_handoff_held":
                has_other = True
                continue
            num = getattr(event, "issue_number", None)
            if isinstance(num, int) and not isinstance(num, bool):
                reason = getattr(event, "reason", None)
                key = (num, reason if isinstance(reason, str) else "")
                if key not in seen:
                    seen.add(key)
                    held.append(key)
    return held, has_other


def _phase_warning_lines(result: Any, parent: int) -> list[str]:
    lines: list[str] = []
    seen: set[int] = set()
    for attr in ("post_cycle_results", "integration_results"):
        for phase in getattr(result, attr, ()) or ():
            phase_id = id(phase)
            if phase_id in seen:
                continue
            seen.add(phase_id)
            report = getattr(phase, "report", None)
            if not isinstance(report, dict):
                continue
            exec_hint = format_integrator_warning_guidance(report, parent=parent)
            if exec_hint is not None:
                status = str(report.get("status") or "warning")
                lines.append(f"[orchestune:loop] {status} {exec_hint}")
            for sem_line in format_semantic_review_warning_guidance(report):
                lines.append(f"[orchestune:loop] semantic_review {sem_line}")
    return lines


def _cycle_status_lines(outcome: CycleExecutionOutcome, parent: int) -> list[str]:
    result = outcome.run_result
    if result is None:
        return []
    lines: list[str] = []
    if gate_report := _review_gate_report(result, parent):
        lines.append(_review_gate_line(gate_report, parent))
    lines.extend(_phase_warning_lines(result, parent))
    held, _ = _held_completions(result)
    if held:
        held_items = [
            f"#{num}({reason})" if reason else f"#{num}" for num, reason in held
        ]
        first_issue = held[0][0]
        lines.append(
            f"[orchestune:loop] handoff_held={_format_limited(held_items)}; "
            f"run: orchestune status -p {parent} --detail "
            f"(or orchestune recover --issue {first_issue})"
        )
    skips = getattr(result.report, "skips", ()) or ()
    skip_items = [
        f"#{skip.issue_number}({skip.reason})"
        for skip in skips
        if isinstance(getattr(skip, "issue_number", None), int)
        and not isinstance(getattr(skip, "issue_number", None), bool)
        and isinstance(getattr(skip, "reason", None), str)
        and skip.reason
    ]
    if skip_items:
        lines.append(
            f"[orchestune:loop] skipped={_format_limited(skip_items)}; "
            f"run: orchestune status -p {parent} --detail"
        )
    return lines


def _final_pr_ready_number(result: Any) -> int | None:
    if result is None:
        return None
    for phase in result.post_cycle_results:
        if phase.phase_name != "process_parent_completion" or not phase.report:
            continue
        if phase.status != PhaseStatus.SUCCESS:
            continue
        if phase.report.get("status") != "final_pr_ready":
            continue
        pr_number = phase.report.get("pr_number")
        if (
            isinstance(pr_number, int)
            and not isinstance(pr_number, bool)
            and pr_number > 0
        ):
            return pr_number
    return None


def _emit_cycle_notes(
    session: _LoopSession, outcome: CycleExecutionOutcome, parent: int
) -> None:
    pr_number = _final_pr_ready_number(outcome.run_result)
    if pr_number is not None and pr_number != session.announced_final_pr:
        session.announced_final_pr = pr_number
        session.output.emit(
            session.output.text_block(
                f"[orchestune:loop] final_pr_ready pr=#{pr_number}; "
                f"waiting for merge and parent #{parent} close",
                multiline=False,
            )
        )
    for line in _cycle_status_lines(outcome, parent):
        session.output.emit(session.output.text_block(line, multiline=False))


def _is_held_worktree(wt: ActiveWorktree, held_issues: set[int]) -> bool:
    return (
        lifecycle(wt) == ActiveWorktreeLifecycle.HANDOFF_READY
        or wt.core.issue_number in held_issues
    )


_TIME_BASED_SKIP_REASONS = frozenset(
    {
        REASON_EARLY_DEATH_BACKOFF,
        REASON_REVIEW_TIMEOUT_BACKOFF,
        REASON_USAGE_LIMIT_BACKOFF,
        REASON_USAGE_LIMIT_COOLDOWN,
    }
)


def _has_transient_review_gate_failure(report: dict[str, Any]) -> bool:
    raw_failures = report.get("child_review_gate_failures")
    if not isinstance(raw_failures, list):
        return False
    return any(
        isinstance(item, dict) and item.get("reason") == REASON_LOOKUP_UNKNOWN
        for item in raw_failures
    )


def _has_time_based_skips(reports: list[Any]) -> bool:
    return any(
        getattr(skip, "reason", None) in _TIME_BASED_SKIP_REASONS
        for report in reports
        for skip in (getattr(report, "skips", ()) or ())
    )


def _review_gate_stalled(
    outcome: CycleExecutionOutcome,
    state: RunState | None,
    gate_report: dict[str, Any],
) -> bool:
    result = outcome.run_result
    if (
        state is None
        or outcome.exit_code
        or result is None
        or result.scheduling_deferred_reason is not None
        or _has_transient_review_gate_failure(gate_report)
    ):
        return False
    reports = [
        report
        for report in (result.report, result.pre_integration_report)
        if report is not None
    ]
    if any(
        report.selected or report.promotion_events or report.forge_warnings
        for report in reports
    ) or _has_time_based_skips(reports):
        return False
    held, has_other_completions = _held_completions(result)
    if has_other_completions:
        return False
    held_issues = {num for num, _ in held}
    return all(
        _is_held_worktree(wt, held_issues) for wt in state.active_worktrees.values()
    )


def _parent_stop(
    result: Any, *, stop_at_final_pr: bool = False
) -> LoopStopReason | None:
    if result is None:
        return None
    for phase in result.post_cycle_results:
        if phase.phase_name != "process_parent_completion" or not phase.report:
            continue
        status = phase.report.get("status")
        pr_number = phase.report.get("pr_number")
        final_pr_confirmed = (
            stop_at_final_pr
            and status == "final_pr_ready"
            and isinstance(pr_number, int)
            and not isinstance(pr_number, bool)
            and pr_number > 0
        )
        if phase.status == PhaseStatus.SUCCESS and (
            status in ("parent_closed", "already_closed") or final_pr_confirmed
        ):
            return LoopStopReason.PARENT_COMPLETED
        review = phase.report.get("final_acceptance_review") or {}
        if (
            status in ("final_pr_conflict", "unsafe_final_pr")
            or review.get("reason") == "no_children"
        ):
            return LoopStopReason.HUMAN_INTERVENTION_REQUIRED
    return None


def _discover_children(
    config: DispatcherConfig, runtime: _LoopRuntime
) -> list[IssueRecord]:
    try:
        return runtime.find_children_by_parent(
            config.resolved_forge, config.parent_issue_number
        ).issues
    except Exception:  # noqa: BLE001 - incomplete discovery cannot establish a human-only stop
        return []


def _all_children_blocked(children: list[IssueRecord], state: RunState) -> bool:
    numbers = {issue.number for issue in children}
    if any(wt.core.issue_number in numbers for wt in state.active_worktrees.values()):
        return False
    open_children = [issue for issue in children if issue.state.upper() == "OPEN"]
    human = {
        StatusLabel.BLOCKED,
        StatusLabel.BLOCKED_HUMAN_REVIEW,
        StatusLabel.MANUAL_MERGE_REQUIRED,
    }
    return bool(open_children) and all(
        label in human
        for issue in open_children
        for label in issue.labels
        if label.startswith(STATUS_LABEL_PREFIX)
    )


def _idle_cycle(outcome: CycleExecutionOutcome) -> bool:
    result = outcome.run_result
    if (
        outcome.exit_code
        or result is None
        or result.scheduling_deferred_reason is not None
    ):
        return False
    # Completion and recovery can make progress in the pre-integration stage.
    return not any(
        report.selected
        or report.completion_events
        or report.promotion_events
        or report.forge_warnings
        for report in (result.report, result.pre_integration_report)
        if report is not None
    )


@dataclass
class _LoopSession:
    started: float
    interrupt: Event
    output: CliOutput
    cycles: int = 0
    errors: int = 0
    latest_report: Path | None = None
    invalid_parent_detail: str | None = None
    announced_final_pr: int | None = None
    lock_error_detail: str | None = None

    def record(self, outcome: CycleExecutionOutcome) -> None:
        self.cycles += 1
        if not outcome.lock_contended:
            self.errors = self.errors + 1 if outcome.exit_code else 0
        if outcome.report_path is not None:
            self.latest_report = outcome.report_path


def _wait(
    session: _LoopSession,
    runtime: _LoopRuntime,
    outcome: CycleExecutionOutcome,
    seconds: int,
    cooldown: float | None,
) -> None:
    result = outcome.run_result
    counts = (
        "state_lock_contended"
        if outcome.lock_contended and result is None
        else "selected=? completed=? promoted=?"
    )
    if result is not None:
        report = result.report
        counts = (
            f"selected={len(report.selected)} completed={len(report.completion_events)} "
            f"promoted={len(report.promotion_events)}"
        )
        if getattr(report, "status_initializations", None):
            counts += f" initialized={len(report.status_initializations)}"
    prefix = f"[orchestune:loop] cycle={session.cycles} {counts}"
    if cooldown is not None:
        prefix += f" cooldown_until={datetime.fromtimestamp(cooldown, UTC).isoformat()}"
    if not session.output.policy.rich:
        session.output.emit(session.output.text_block(f"{prefix} wait={seconds}s"))
        session.interrupt.wait(seconds)
        return
    end = runtime.monotonic() + seconds
    with progress(session.output) as display:
        while (remaining := end - runtime.monotonic()) > 0:
            display.update(f"{prefix} wait={math.ceil(remaining)}s")
            if session.interrupt.wait(min(1, remaining)):
                break


def _load_state(config: DispatcherConfig, runtime: _LoopRuntime) -> RunState | None:
    try:
        return runtime.load_run_state_readonly(config.run_state_path)
    except Exception:  # noqa: BLE001 - unavailable ledger cannot justify a stop or extended wait
        return None


def _resolve_idle_children(
    config: DispatcherConfig,
    runtime: _LoopRuntime,
    outcome: CycleExecutionOutcome,
    pending: bool,
    gate_report: dict | None,
) -> list[IssueRecord]:
    if pending or gate_report is not None or not _idle_cycle(outcome):
        return []
    run_result = outcome.run_result
    cached = (
        getattr(run_result.report, "discovered_children", None)
        if run_result is not None
        else None
    )
    if cached is not None:
        return list(cached)
    return _discover_children(config, runtime)


def _earliest_backoff_retry_at(
    children: Sequence[IssueRecord],
    state: RunState,
    now: float,
    *,
    target_name: str | None = None,
) -> float | None:
    candidates = [
        child
        for child in children
        if child.state == "OPEN" and StatusLabel.QUEUED.value in child.labels
    ]
    if not candidates:
        return None
    next_ready_times: list[float] = []
    for child in candidates:
        record = state.task_reclaim_counts.get(child.number)
        if record is None:
            return None
        retry_fields = [record.early_death_retry_at, record.review_timeout_retry_at]
        if target_name == USAGE_LIMIT_TARGET:
            retry_fields.append(record.usage_limit_retry_at)
        future_times = [ts for ts in retry_fields if ts > now]
        if not future_times:
            return None
        next_ready_times.append(max(future_times))
    return min(next_ready_times)


def _compute_cycle_wait(
    config: DispatcherConfig,
    options: DispatchLoopOptions,
    runtime: _LoopRuntime,
    state: RunState | None,
    children: Sequence[IssueRecord],
    pending: bool,
    outcome: CycleExecutionOutcome,
) -> tuple[int, float | None]:
    wait = options.interval
    cooldown = None
    if (
        not config.integrate_only
        and state is not None
        and not state.active_worktrees
        and not pending
        and not outcome.exit_code
    ):
        now = runtime.wall_clock()
        target_name = extract_target_name(config.dispatch_target)
        until = state.usage_limit_cooldowns.get(target_name, 0)
        if until > now:
            remaining = math.ceil(until - now)
            if remaining > wait:
                wait, cooldown = remaining, until
        earliest_retry = _earliest_backoff_retry_at(
            children, state, now, target_name=target_name
        )
        if earliest_retry is not None:
            retry_remaining = math.ceil(earliest_retry - now)
            if retry_remaining > wait:
                wait = retry_remaining
    return wait, cooldown


def _after_cycle(
    config: DispatcherConfig,
    options: DispatchLoopOptions,
    runtime: _LoopRuntime,
    session: _LoopSession,
    outcome: CycleExecutionOutcome,
    deadline: float,
) -> LoopStopReason | None:
    if outcome.auth_error:
        return LoopStopReason.AUTH_ERROR
    if session.errors >= options.max_consecutive_errors:
        return LoopStopReason.CONSECUTIVE_ERRORS
    if reason := _parent_stop(
        outcome.run_result, stop_at_final_pr=options.stop_at_final_pr
    ):
        return reason
    _emit_cycle_notes(session, outcome, config.parent_issue_number)
    pending = _integration_pending(outcome.run_result, config.parent_issue_number)
    gate_report = _review_gate_report(outcome.run_result, config.parent_issue_number)
    children = _resolve_idle_children(config, runtime, outcome, pending, gate_report)
    # A child can claim or complete while its Forge records are being fetched.
    state = _load_state(config, runtime)
    if gate_report is not None and _review_gate_stalled(outcome, state, gate_report):
        return LoopStopReason.HUMAN_INTERVENTION_REQUIRED
    if children and state is not None and _all_children_blocked(children, state):
        return LoopStopReason.HUMAN_INTERVENTION_REQUIRED
    if options.max_cycles is not None and session.cycles >= options.max_cycles:
        return LoopStopReason.LIMIT_REACHED
    wait, cooldown = _compute_cycle_wait(
        config, options, runtime, state, children, pending, outcome
    )
    if runtime.monotonic() + wait > deadline:
        return LoopStopReason.LIMIT_REACHED
    _wait(session, runtime, outcome, wait, cooldown)
    return None


def _run_cycles(
    config: DispatcherConfig,
    options: DispatchLoopOptions,
    run_cycle: Callable[[DispatcherConfig], CycleExecutionOutcome],
    runtime: _LoopRuntime,
    session: _LoopSession,
    *,
    lock_session: DispatchLockSession | None = None,
) -> LoopStopReason:
    deadline = session.started + options.max_duration_seconds
    while not session.interrupt.is_set():
        if runtime.monotonic() >= deadline:
            return LoopStopReason.LIMIT_REACHED
        if runtime.before_cycle_guard is not None:
            if (guard_reason := runtime.before_cycle_guard()) is not None:
                return guard_reason
        if lock_session is not None:
            try:
                lock_session.renew_if_needed()
            except DispatchLockError as exc:
                session.lock_error_detail = str(exc)
                return LoopStopReason.LOCK_CONTENDED
        with active_lock_session(lock_session):
            outcome = run_cycle(config)
        session.record(outcome)
        if outcome.remote_lock_error is not None:
            session.lock_error_detail = outcome.remote_lock_error
            return LoopStopReason.LOCK_CONTENDED
        if session.interrupt.is_set():
            break
        try:
            with (
                lock_session.heartbeat() if lock_session is not None else nullcontext()
            ):
                reason = _after_cycle(
                    config, options, runtime, session, outcome, deadline
                )
        except DispatchLockError as exc:
            session.lock_error_detail = str(exc)
            return LoopStopReason.LOCK_CONTENDED
        if reason and not session.interrupt.is_set():
            return reason
    return LoopStopReason.INTERRUPTED


def _summary(
    config: DispatcherConfig,
    reason: LoopStopReason,
    session: _LoopSession,
    elapsed: float,
) -> None:
    parent = config.parent_issue_number
    action = f"orchestune status -p {parent}"
    if reason == LoopStopReason.HUMAN_INTERVENTION_REQUIRED:
        if session.latest_report:
            action += f" --dispatch-report {shlex.quote(str(session.latest_report))}"
        action += f"; orchestune status -p {parent} --detail"
    elif reason == LoopStopReason.INVALID_PARENT:
        action = (
            session.invalid_parent_detail
            or f"Issue #{parent} has no child issues; specify a parent Issue with -p <N>"
        )
    elif reason == LoopStopReason.LOCK_CONTENDED:
        lock_detail = getattr(session, "lock_error_detail", None)
        if lock_detail:
            action = lock_detail
        else:
            lock_file = Path(config.run_state_path).with_suffix(".dispatch-loop.lock")
            action = (
                "Another orchestune dispatch --loop is running in this repository "
                f"(lock: {lock_file}; wait for the active process or verify it exited)"
            )
    elif reason == LoopStopReason.AUTH_ERROR:
        action = "Check forge credentials before restarting (run: gh auth status)"
    line = (
        f"[orchestune:loop] {reason.value} exit_code={int(_EXIT_CODES[reason])} cycles={session.cycles} "
        f"elapsed={int(elapsed)}s latest_report={session.latest_report or '-'}; {action}"
    )
    session.output.emit(session.output.text_block(line, multiline=False))


def _describe_invalid_parent(
    config: DispatcherConfig,
) -> tuple[LoopStopReason, str]:
    parent = config.parent_issue_number
    try:
        issue = config.resolved_forge.get_issue(parent)
    except ForgeAuthError:
        return LoopStopReason.AUTH_ERROR, ""
    except Exception:  # noqa: BLE001 - diagnostic lookup failure still reports invalid parent
        return (
            LoopStopReason.INVALID_PARENT,
            f"Issue #{parent} has no child issues; run 'orchestune provision' or specify a parent Issue with -p <N>",
        )
    if issue is None:
        return LoopStopReason.INVALID_PARENT, f"Issue #{parent} was not found"
    real_parent = (
        effective_parent_number(issue) if isinstance(issue, IssueRecord) else None
    )
    if real_parent is not None:
        return (
            LoopStopReason.INVALID_PARENT,
            f"Issue #{parent} is a child of parent Issue #{real_parent}; "
            f"run: orchestune dispatch -p {real_parent} --apply --loop",
        )
    return (
        LoopStopReason.INVALID_PARENT,
        f"Issue #{parent} has no child issues; run 'orchestune provision' or specify a parent Issue with -p <N>",
    )


def _check_parent_on_discovery_error(
    config: DispatcherConfig, session: _LoopSession
) -> LoopStopReason | None:
    parent = config.parent_issue_number
    try:
        issue = config.resolved_forge.get_issue(parent)
    except ForgeAuthError:
        return LoopStopReason.AUTH_ERROR
    except Exception:  # noqa: BLE001 - transient lookup failure falls through to normal cycle retries
        return None
    if issue is None:
        session.invalid_parent_detail = f"Issue #{parent} was not found"
        return LoopStopReason.INVALID_PARENT
    if not isinstance(issue, IssueRecord):
        return None
    real_parent = effective_parent_number(issue)
    if real_parent is not None:
        session.invalid_parent_detail = (
            f"Issue #{parent} is a child of parent Issue #{real_parent}; "
            f"run: orchestune dispatch -p {real_parent} --apply --loop"
        )
        return LoopStopReason.INVALID_PARENT
    return None


def _validate_parent_issue(
    config: DispatcherConfig, runtime: _LoopRuntime, session: _LoopSession
) -> LoopStopReason | None:
    try:
        discovery = runtime.find_children_by_parent(
            config.resolved_forge, config.parent_issue_number
        )
    except ForgeAuthError:
        return LoopStopReason.AUTH_ERROR
    except Exception:  # noqa: BLE001 - verify existence before treating discovery failure as transient
        return _check_parent_on_discovery_error(config, session)
    if discovery.issues:
        return None
    reason, detail = _describe_invalid_parent(config)
    if reason == LoopStopReason.INVALID_PARENT:
        session.invalid_parent_detail = detail
    return reason


def _resolve_loop_lock_session(
    config: DispatcherConfig, runtime: _LoopRuntime
) -> DispatchLockSession:
    if runtime.open_lock is not None:
        provided = runtime.open_lock(config)
        if provided is not None:
            return provided
    repo_root = current_lock_repo_root()
    if repo_root is None:
        repo_root = resolve_lock_repo_root(Path(config.run_state_path).parent)
    policy = getattr(config, "dispatch_remote_lock", "auto")
    ttl_seconds = getattr(config, "dispatch_lock_ttl_seconds", 900)
    return DispatchLockSession(
        repository_root=repo_root,
        parent_issue_number=config.parent_issue_number,
        mode="loop",
        policy=policy if isinstance(policy, str) else "auto",
        ttl_seconds=ttl_seconds if isinstance(ttl_seconds, int) else 900,
    )


def _execute_loop_body(
    config: DispatcherConfig,
    options: DispatchLoopOptions,
    run_cycle: Callable[[DispatcherConfig], CycleExecutionOutcome],
    runtime: _LoopRuntime,
    session: _LoopSession,
    *,
    lock_session: DispatchLockSession | None,
) -> LoopStopReason:
    with _interrupt_handlers(session.interrupt, runtime.stderr):
        preflight = _validate_parent_issue(config, runtime, session)
        if preflight is not None:
            return preflight
        return _run_cycles(
            config,
            options,
            run_cycle,
            runtime,
            session,
            lock_session=lock_session,
        )


def _run_with_local_lock(
    config: DispatcherConfig,
    options: DispatchLoopOptions,
    run_cycle: Callable[[DispatcherConfig], CycleExecutionOutcome],
    runtime: _LoopRuntime,
    session: _LoopSession,
) -> LoopStopReason:
    lock = FileLock(
        Path(config.run_state_path).with_suffix(".dispatch-loop.lock"), timeout=0.0
    )
    try:
        lock.acquire()
    except FileLockContentionError:
        return LoopStopReason.LOCK_CONTENDED
    try:
        return _execute_loop_body(
            config, options, run_cycle, runtime, session, lock_session=None
        )
    finally:
        lock.release()


def run_dispatch_loop(
    config: DispatcherConfig,
    options: DispatchLoopOptions,
    *,
    run_cycle: Callable[[DispatcherConfig], CycleExecutionOutcome],
    runtime: _LoopRuntime | None = None,
    check_queue_lock: bool = True,
) -> int:
    runtime = runtime or _LoopRuntime()
    session = _LoopSession(
        runtime.monotonic(),
        runtime.event_factory(),
        runtime.make_output(runtime.stderr),
    )
    lock_session = _resolve_loop_lock_session(config, runtime)
    try:
        use_remote = (
            lock_session.acquire()
            if check_queue_lock
            else lock_session.acquire(check_queue_lock=False)
        )
    except DispatchLockError as exc:
        session.lock_error_detail = str(exc)
        reason = LoopStopReason.LOCK_CONTENDED
    else:
        if use_remote:
            try:
                reason = _execute_loop_body(
                    config,
                    options,
                    run_cycle,
                    runtime,
                    session,
                    lock_session=lock_session,
                )
            finally:
                lock_session.release(
                    warn_fn=lambda msg: print(msg, file=runtime.stderr, flush=True)
                )
        else:
            reason = _run_with_local_lock(config, options, run_cycle, runtime, session)
    _summary(config, reason, session, runtime.monotonic() - session.started)
    if options.bell and session.output.policy.rich and runtime.stderr.isatty():
        print("\a", file=runtime.stderr, end="", flush=True)
    return int(_EXIT_CODES[reason])
