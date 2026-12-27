"""Explicit EPIC queue orchestrator (`orchestune dispatch --parents`)."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Callable, Collection, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, TextIO

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.config.multi_epic import (
    SUPPORTED_RESERVATION_PROTOCOL_GENERATION,
    MultiEpicCapabilities,
    SharedMultiEpicState,
    check_multi_epic_activation,
    evaluate_shared_state_access,
)
from orchestune.dispatch.loop import (
    CycleExecutionOutcome,
    DispatchLoopExitCode,
    DispatchLoopOptions,
    LoopStopReason,
    _LoopRuntime,
    run_dispatch_loop,
)
from orchestune.dispatch.queue_contracts import (
    EpicQueueSelection,
    EpicSelectionStatus,
    select_next_epic,
)
from orchestune.dispatch.remote_lock import (
    DispatchLockError,
    DispatchLockSession,
    active_lock_repo_root,
    current_lock_repo_root,
    resolve_lock_repo_root,
)
from orchestune.dispatch.result import PhaseStatus
from orchestune.forge import Forge, ForgeAuthError
from orchestune.infra import git_cli
from orchestune.infra.cli_output import CliOutput, make_output
from orchestune.infra.git_cli import run_git
from orchestune.infra.process_utils import FileLock, FileLockContentionError
from orchestune.labels import EPIC_LABEL


@dataclass(frozen=True)
class QueueRuntime:
    """DI container for testing and runtime overrides in explicit EPIC queues."""

    monotonic: Callable[[], float] = time.monotonic
    stderr: TextIO = field(default_factory=lambda: sys.stderr)
    make_output: Callable[[TextIO], CliOutput] = make_output
    run_git: Callable[..., Any] = run_git
    open_queue_lock: (
        Callable[[DispatcherConfig, Path | None], DispatchLockSession] | None
    ) = None
    open_parent_lock: (
        Callable[[DispatcherConfig, int, Path | None], DispatchLockSession] | None
    ) = None
    loop_runtime: _LoopRuntime | None = None
    list_in_progress_parents: Callable[[Path], Collection[int]] | None = None
    shared_state: SharedMultiEpicState | None = None
    capabilities: MultiEpicCapabilities | None = None
    local_protocol_generation: int = SUPPORTED_RESERVATION_PROTOCOL_GENERATION
    local_config_generation: int | None = None
    can_enforce_shared_contract: bool = True
    get_shared_state: Callable[[], SharedMultiEpicState | None] | None = None
    get_capabilities: Callable[[], MultiEpicCapabilities | None] | None = None


@dataclass
class _QueueState:
    completed: list[int] = field(default_factory=list)
    total_cycles: int = 0
    remaining_cycles: int | None = None


@dataclass
class _QueueContext:
    config: DispatcherConfig
    queue_lock: DispatchLockSession | None
    run_cycle: Callable[[DispatcherConfig], CycleExecutionOutcome]
    cwd: Path | None
    rt: QueueRuntime
    output: CliOutput
    started: float


def _emit_line(output: CliOutput, text: str) -> None:
    output.emit(output.text_block(text, multiline=False))


def _format_issues(issues: Sequence[int]) -> str:
    return f"[{','.join(f'#{num}' for num in issues)}]"


def _resolve_repo_root(config: DispatcherConfig, cwd: Path | None) -> Path | None:
    if config.dispatch_remote_lock == "off":
        return None
    repo_root = current_lock_repo_root()
    return (
        repo_root
        if repo_root is not None
        else resolve_lock_repo_root(cwd or Path.cwd())
    )


def _create_queue_lock(
    config: DispatcherConfig,
    cwd: Path | None,
    rt: QueueRuntime,
    *,
    mode: str = "single",
) -> DispatchLockSession:
    if rt.open_queue_lock is not None:
        return rt.open_queue_lock(config, cwd)
    return DispatchLockSession(
        repository_root=_resolve_repo_root(config, cwd),
        parent_issue_number=None,
        mode=mode,
        policy=config.dispatch_remote_lock,
        ttl_seconds=config.dispatch_lock_ttl_seconds,
        scope="queue",
    )


def _create_parent_lock(ctx: _QueueContext, parent_issue: int) -> DispatchLockSession:
    if ctx.rt.open_parent_lock is not None:
        return ctx.rt.open_parent_lock(ctx.config, parent_issue, ctx.cwd)
    return DispatchLockSession(
        repository_root=_resolve_repo_root(ctx.config, ctx.cwd),
        parent_issue_number=parent_issue,
        mode="single",
        policy=ctx.config.dispatch_remote_lock,
        ttl_seconds=ctx.config.dispatch_lock_ttl_seconds,
        scope="parent",
    )


def _scan_explicit_parents(
    config: DispatcherConfig, output: CliOutput
) -> tuple[list[int], LoopStopReason | None, int | None]:
    active: list[int] = []
    forge = config.resolved_forge
    for parent_num in config.parent_queue.explicit_parents:
        try:
            state = forge.get_issue_state(parent_num)
        except ForgeAuthError:
            return active, LoopStopReason.AUTH_ERROR, parent_num
        except (subprocess.CalledProcessError, OSError, ValueError):
            return active, LoopStopReason.INVALID_PARENT, parent_num
        if not isinstance(state, str):
            return active, LoopStopReason.INVALID_PARENT, parent_num
        if state.upper() == "CLOSED":
            _emit_line(
                output,
                f"[orchestune:queue] skipped=#{parent_num} reason=already_closed",
            )
            continue
        active.append(parent_num)
    return active, None, None


def _sync_origin_main(ctx: _QueueContext) -> None:
    try:
        ctx.rt.run_git(["fetch", "origin", "main"], cwd=ctx.cwd)
    except (subprocess.CalledProcessError, OSError) as exc:
        detail = getattr(exc, "stderr", None) or str(exc)
        _emit_line(
            ctx.output,
            f"[orchestune:queue] Warning: git fetch origin main failed ({detail}); continuing",
        )


def _is_final_pr_ready(outcome: CycleExecutionOutcome | None) -> bool:
    if outcome is None or outcome.run_result is None:
        return False
    return any(
        phase.phase_name == "process_parent_completion"
        and phase.status == PhaseStatus.SUCCESS
        and phase.report
        and phase.report.get("status") == "final_pr_ready"
        for phase in outcome.run_result.post_cycle_results
    )


def _exit_code_to_reason(code: int) -> LoopStopReason:
    mapping = {
        int(DispatchLoopExitCode.COMPLETED): LoopStopReason.PARENT_COMPLETED,
        int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR): LoopStopReason.LOCK_CONTENDED,
        int(DispatchLoopExitCode.HUMAN_INTERVENTION_REQUIRED): (
            LoopStopReason.HUMAN_INTERVENTION_REQUIRED
        ),
        int(DispatchLoopExitCode.LIMIT_REACHED): LoopStopReason.LIMIT_REACHED,
        int(DispatchLoopExitCode.INTERRUPTED): LoopStopReason.INTERRUPTED,
    }
    return mapping.get(code, LoopStopReason.CONSECUTIVE_ERRORS)


def _emit_summary(
    output: CliOutput,
    *,
    reason: LoopStopReason,
    exit_code: int,
    completed: Sequence[int],
    active: int | None,
    cycles: int,
    elapsed: float,
    action: str,
) -> None:
    active_str = f"#{active}" if active is not None else "#-"
    line = (
        f"[orchestune:queue] {reason.value} exit_code={exit_code} "
        f"completed={_format_issues(completed)} active={active_str} "
        f"cycles={cycles} elapsed={int(elapsed)}s; {action}"
    )
    _emit_line(output, line)


def _acquire_single_parent_lock(
    ctx: _QueueContext, active_parent: int
) -> tuple[DispatchLockSession | None, int | None]:
    if not ctx.config.apply:
        return None, None
    parent_lock = _create_parent_lock(ctx, active_parent)
    try:
        parent_lock.acquire(check_queue_lock=False)
    except DispatchLockError as exc:
        _emit_summary(
            ctx.output,
            reason=LoopStopReason.LOCK_CONTENDED,
            exit_code=int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR),
            completed=(),
            active=active_parent,
            cycles=0,
            elapsed=ctx.rt.monotonic() - ctx.started,
            action=str(exc),
        )
        return None, int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)
    return parent_lock, None


def _run_single_shot_queue(ctx: _QueueContext, active_parents: Sequence[int]) -> int:
    active_parent = active_parents[0]
    if ctx.queue_lock is not None:
        ctx.queue_lock.renew_if_needed()
        ctx.queue_lock.update_active_parent(active_parent)
    _emit_line(
        ctx.output,
        f"[orchestune:queue] active=#{active_parent} (1/{len(active_parents)}) "
        f"remaining={_format_issues(active_parents[1:])}",
    )
    parent_lock, err_code = _acquire_single_parent_lock(ctx, active_parent)
    if err_code is not None:
        return err_code
    try:
        outcome = ctx.run_cycle(replace(ctx.config, parent_issue_number=active_parent))
    finally:
        if parent_lock is not None:
            parent_lock.release(warn_fn=lambda msg: _emit_line(ctx.output, msg))
    if ctx.queue_lock is not None:
        ctx.queue_lock.renew_if_needed()
    exit_code = outcome.exit_code
    if outcome.auth_error:
        reason, exit_code = LoopStopReason.AUTH_ERROR, int(DispatchLoopExitCode.ERROR)
    elif outcome.lock_contended:
        reason = LoopStopReason.LOCK_CONTENDED
        exit_code = int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)
    else:
        reason = _exit_code_to_reason(exit_code)
    _emit_summary(
        ctx.output,
        reason=reason,
        exit_code=exit_code,
        completed=(),
        active=active_parent,
        cycles=1,
        elapsed=ctx.rt.monotonic() - ctx.started,
        action=f"orchestune status -p {active_parent}",
    )
    return exit_code


def _run_one_epic_in_loop(
    ctx: _QueueContext,
    loop_options: DispatchLoopOptions,
    active_parent: int,
    remaining_duration: int,
    remaining_cycles: int | None,
) -> tuple[int, int, CycleExecutionOutcome | None]:
    epic_cycles = 0
    last_outcome: CycleExecutionOutcome | None = None

    def _counting_cycle(epic_cfg: DispatcherConfig) -> CycleExecutionOutcome:
        nonlocal epic_cycles, last_outcome
        if ctx.queue_lock is not None:
            try:
                ctx.queue_lock.renew_if_needed()
            except DispatchLockError as exc:
                last_outcome = CycleExecutionOutcome(
                    int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR),
                    error_message=str(exc),
                    lock_contended=True,
                    remote_lock_error=str(exc),
                )
                return last_outcome
        epic_cycles += 1
        effective_cfg = (
            replace(
                epic_cfg,
                stale_read_gate=ctx.config.stale_read_gate,
                window_seconds=ctx.config.window_seconds,
            )
            if (
                epic_cfg.stale_read_gate != ctx.config.stale_read_gate
                or epic_cfg.window_seconds != ctx.config.window_seconds
            )
            else epic_cfg
        )
        last_outcome = ctx.run_cycle(effective_cfg)
        return last_outcome

    epic_options = replace(
        loop_options,
        max_cycles=remaining_cycles,
        max_duration_seconds=max(1, remaining_duration),
    )
    base_rt = ctx.rt.loop_runtime or _LoopRuntime()
    prev_guard = base_rt.before_cycle_guard
    has_shared = (
        ctx.rt.get_shared_state is not None
        or ctx.rt.get_capabilities is not None
        or ctx.rt.shared_state is not None
        or ctx.config.max_active_epics >= 2
    )

    def _cycle_guard() -> LoopStopReason | None:
        if prev_guard is not None and (r := prev_guard()) is not None:
            return r
        if has_shared:
            checked_rt, eff_cfg, err = _recheck_multi_epic(
                ctx.config, ctx.rt, ctx.output, ctx.started
            )
            if err is not None or checked_rt is None or eff_cfg is None:
                return LoopStopReason.LOCK_CONTENDED
            ctx.rt = checked_rt
            ctx.config = eff_cfg
        return None

    guarded_rt = (
        replace(base_rt, before_cycle_guard=_cycle_guard)
        if has_shared
        else ctx.rt.loop_runtime
    )
    loop_exit = run_dispatch_loop(
        replace(ctx.config, parent_issue_number=active_parent),
        epic_options,
        run_cycle=_counting_cycle,
        runtime=guarded_rt,
        check_queue_lock=False,
    )
    return loop_exit, epic_cycles, last_outcome


def _handle_epic_stop_at_final_pr(
    ctx: _QueueContext,
    active_parent: int,
    has_trailing: bool,
    state: _QueueState,
) -> int:
    reason = (
        LoopStopReason.HUMAN_INTERVENTION_REQUIRED
        if has_trailing
        else LoopStopReason.PARENT_COMPLETED
    )
    exit_code = (
        int(DispatchLoopExitCode.HUMAN_INTERVENTION_REQUIRED)
        if has_trailing
        else int(DispatchLoopExitCode.COMPLETED)
    )
    _emit_summary(
        ctx.output,
        reason=reason,
        exit_code=exit_code,
        completed=state.completed,
        active=active_parent,
        cycles=state.total_cycles,
        elapsed=ctx.rt.monotonic() - ctx.started,
        action=f"Merge final PR for #{active_parent} before continuing",
    )
    return exit_code


def _record_loop_step_outcome(
    ctx: _QueueContext,
    loop_options: DispatchLoopOptions,
    active_parents: Sequence[int],
    idx: int,
    state: _QueueState,
    loop_exit: int,
    last_outcome: CycleExecutionOutcome | None,
) -> int | None:
    active_parent = active_parents[idx]
    if loop_exit != 0:
        _emit_summary(
            ctx.output,
            reason=_exit_code_to_reason(loop_exit),
            exit_code=loop_exit,
            completed=state.completed,
            active=active_parent,
            cycles=state.total_cycles,
            elapsed=ctx.rt.monotonic() - ctx.started,
            action=f"orchestune status -p {active_parent}",
        )
        return loop_exit
    if loop_options.stop_at_final_pr and _is_final_pr_ready(last_outcome):
        return _handle_epic_stop_at_final_pr(
            ctx, active_parent, idx + 1 < len(active_parents), state
        )
    state.completed.append(active_parent)
    if idx + 1 < len(active_parents):
        _emit_line(
            ctx.output,
            f"[orchestune:queue] completed=#{active_parent} -> next=#{active_parents[idx + 1]}",
        )
    return None


def _run_loop_step(
    ctx: _QueueContext,
    loop_options: DispatchLoopOptions,
    active_parents: Sequence[int],
    idx: int,
    state: _QueueState,
) -> int | None:
    active_parent = active_parents[idx]
    if idx > 0:
        _sync_origin_main(ctx)
    rem_dur = loop_options.max_duration_seconds - int(ctx.rt.monotonic() - ctx.started)
    if rem_dur <= 0 or (
        state.remaining_cycles is not None and state.remaining_cycles <= 0
    ):
        _emit_summary(
            ctx.output,
            reason=LoopStopReason.LIMIT_REACHED,
            exit_code=int(DispatchLoopExitCode.LIMIT_REACHED),
            completed=state.completed,
            active=active_parent,
            cycles=state.total_cycles,
            elapsed=ctx.rt.monotonic() - ctx.started,
            action=f"orchestune status -p {active_parent}",
        )
        return int(DispatchLoopExitCode.LIMIT_REACHED)
    if ctx.queue_lock is not None:
        ctx.queue_lock.renew_if_needed()
        ctx.queue_lock.update_active_parent(active_parent)
    rem_list = _format_issues(active_parents[idx + 1 :])
    _emit_line(
        ctx.output,
        f"[orchestune:queue] active=#{active_parent} ({idx + 1}/{len(active_parents)}) remaining={rem_list}",
    )
    loop_exit, epic_cycles, last_outcome = _run_one_epic_in_loop(
        ctx, loop_options, active_parent, rem_dur, state.remaining_cycles
    )
    if ctx.queue_lock is not None:
        ctx.queue_lock.renew_if_needed()
    state.total_cycles += epic_cycles
    if state.remaining_cycles is not None:
        state.remaining_cycles = max(0, state.remaining_cycles - epic_cycles)
    return _record_loop_step_outcome(
        ctx, loop_options, active_parents, idx, state, loop_exit, last_outcome
    )


def _run_loop_queue(
    ctx: _QueueContext,
    loop_options: DispatchLoopOptions,
    active_parents: Sequence[int],
) -> int:
    state = _QueueState(remaining_cycles=loop_options.max_cycles)
    for idx in range(len(active_parents)):
        stop_code = _run_loop_step(ctx, loop_options, active_parents, idx, state)
        if stop_code is not None:
            return stop_code
    _emit_summary(
        ctx.output,
        reason=LoopStopReason.PARENT_COMPLETED,
        exit_code=int(DispatchLoopExitCode.COMPLETED),
        completed=state.completed,
        active=None,
        cycles=state.total_cycles,
        elapsed=ctx.rt.monotonic() - ctx.started,
        action="All queued EPICs completed",
    )
    return int(DispatchLoopExitCode.COMPLETED)


def _execute_queue_under_lock(
    ctx: _QueueContext, loop_options: DispatchLoopOptions | None
) -> int:
    active_parents, scan_reason, failed_parent = _scan_explicit_parents(
        ctx.config, ctx.output
    )
    if scan_reason is not None:
        exit_code = (
            int(DispatchLoopExitCode.ERROR)
            if scan_reason == LoopStopReason.AUTH_ERROR
            else int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)
        )
        _emit_summary(
            ctx.output,
            reason=scan_reason,
            exit_code=exit_code,
            completed=(),
            active=failed_parent,
            cycles=0,
            elapsed=ctx.rt.monotonic() - ctx.started,
            action=f"Check parent issue #{failed_parent}",
        )
        return exit_code
    if not active_parents:
        _emit_summary(
            ctx.output,
            reason=LoopStopReason.PARENT_COMPLETED,
            exit_code=int(DispatchLoopExitCode.COMPLETED),
            completed=(),
            active=None,
            cycles=0,
            elapsed=ctx.rt.monotonic() - ctx.started,
            action="All queued EPICs already closed",
        )
        return int(DispatchLoopExitCode.COMPLETED)
    if loop_options is None:
        return _run_single_shot_queue(ctx, active_parents)
    return _run_loop_queue(ctx, loop_options, active_parents)


def _acquire_queue_locks(
    config: DispatcherConfig,
    queue_lock: DispatchLockSession,
    rt: QueueRuntime,
    output: CliOutput,
    started: float,
) -> tuple[FileLock | None, int | None]:
    try:
        use_remote = queue_lock.acquire()
    except DispatchLockError as exc:
        _emit_summary(
            output,
            reason=LoopStopReason.LOCK_CONTENDED,
            exit_code=int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR),
            completed=(),
            active=None,
            cycles=0,
            elapsed=rt.monotonic() - started,
            action=str(exc),
        )
        return None, int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)
    if use_remote:
        return None, None
    local_lock = FileLock(
        Path(config.run_state_path).with_suffix(".dispatch-queue.lock"), timeout=0.0
    )
    try:
        local_lock.acquire()
    except FileLockContentionError:
        _emit_summary(
            output,
            reason=LoopStopReason.LOCK_CONTENDED,
            exit_code=int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR),
            completed=(),
            active=None,
            cycles=0,
            elapsed=rt.monotonic() - started,
            action="Another orchestune dispatch --parents queue is running",
        )
        return None, int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)
    return local_lock, None


def discover_next_open_epic(
    forge: Forge,
    *,
    repo_root: Path | None = None,
    in_progress_parents: Collection[int] | None = None,
) -> EpicQueueSelection:
    """Discover OPEN EPICs via label query with body-search fallback and select next."""
    candidates = forge.list_issues_by_label(EPIC_LABEL, state="open")
    if not candidates:
        candidates = forge.find_open_epic_issues()

    blocker_cache: dict[int, str | None] = {}

    def _resolve_blocker_state(issue_number: int) -> str | None:
        if issue_number in blocker_cache:
            return blocker_cache[issue_number]
        try:
            state = forge.get_issue_state(issue_number)
        except ForgeAuthError:
            raise
        except (subprocess.CalledProcessError, OSError, ValueError):
            blocker_cache[issue_number] = None
            return None
        resolved = state if isinstance(state, str) else None
        blocker_cache[issue_number] = resolved
        return resolved

    if in_progress_parents is None:
        in_progress_parents = (
            git_cli.list_remote_parent_branch_numbers(repo_root)
            if repo_root is not None
            else ()
        )
    return select_next_epic(
        candidates,
        in_progress_parents=in_progress_parents,
        resolve_blocker_state=_resolve_blocker_state,
    )


def _discover_for_queue(
    ctx: _QueueContext, state: _QueueState
) -> tuple[EpicQueueSelection | None, int | None]:
    try:
        root = ctx.cwd or Path.cwd()
        probe = ctx.rt.list_in_progress_parents
        selection = discover_next_open_epic(
            ctx.config.resolved_forge,
            repo_root=root,
            in_progress_parents=probe(root) if probe is not None else None,
        )
    except (ForgeAuthError, git_cli.RemoteRefReadError) as exc:
        auth = isinstance(exc, ForgeAuthError)
        _emit_summary(
            ctx.output,
            reason=LoopStopReason.AUTH_ERROR
            if auth
            else LoopStopReason.CONSECUTIVE_ERRORS,
            exit_code=int(DispatchLoopExitCode.ERROR),
            completed=state.completed,
            active=None,
            cycles=state.total_cycles,
            elapsed=ctx.rt.monotonic() - ctx.started,
            action=str(exc) if auth else "Failed to read parent branches",
        )
        return None, int(DispatchLoopExitCode.ERROR)
    return _check_queue_selection(ctx, state, selection)


def _check_queue_selection(
    ctx: _QueueContext, state: _QueueState, selection: EpicQueueSelection
) -> tuple[EpicQueueSelection | None, int | None]:
    if selection.status == EpicSelectionStatus.EMPTY:
        _emit_line(ctx.output, "[orchestune:queue] auto_queue_empty exit_code=0")
        if state.completed:
            _emit_summary(
                ctx.output,
                reason=LoopStopReason.PARENT_COMPLETED,
                exit_code=int(DispatchLoopExitCode.COMPLETED),
                completed=state.completed,
                active=None,
                cycles=state.total_cycles,
                elapsed=ctx.rt.monotonic() - ctx.started,
                action="All queued EPICs completed",
            )
        return None, int(DispatchLoopExitCode.COMPLETED)
    if selection.status == EpicSelectionStatus.ALL_BLOCKED:
        for skipped in selection.skipped:
            _emit_line(
                ctx.output,
                f"[orchestune:queue] skipped=#{skipped.issue_number} reason={skipped.reason}",
            )
        _emit_summary(
            ctx.output,
            reason=LoopStopReason.HUMAN_INTERVENTION_REQUIRED,
            exit_code=int(DispatchLoopExitCode.HUMAN_INTERVENTION_REQUIRED),
            completed=state.completed,
            active=None,
            cycles=state.total_cycles,
            elapsed=ctx.rt.monotonic() - ctx.started,
            action="All open EPICs are blocked",
        )
        return None, int(DispatchLoopExitCode.HUMAN_INTERVENTION_REQUIRED)
    return selection, None


def _prepare_auto_loop_selection(
    ctx: _QueueContext,
    loop_options: DispatchLoopOptions,
    state: _QueueState,
    iteration: int,
) -> tuple[EpicQueueSelection | None, int, int | None]:
    if iteration > 0:
        _sync_origin_main(ctx)
    if ctx.queue_lock is not None:
        ctx.queue_lock.renew_if_needed()
    selection, err_code = _discover_for_queue(ctx, state)
    rem_dur = loop_options.max_duration_seconds - int(ctx.rt.monotonic() - ctx.started)
    if err_code is not None or selection is None:
        return None, rem_dur, err_code
    if rem_dur <= 0 or (
        state.remaining_cycles is not None and state.remaining_cycles <= 0
    ):
        _emit_summary(
            ctx.output,
            reason=LoopStopReason.LIMIT_REACHED,
            exit_code=int(DispatchLoopExitCode.LIMIT_REACHED),
            completed=state.completed,
            active=None,
            cycles=state.total_cycles,
            elapsed=ctx.rt.monotonic() - ctx.started,
            action="Queue limit reached",
        )
        return None, rem_dur, int(DispatchLoopExitCode.LIMIT_REACHED)
    return selection, rem_dur, None


def _announce_selection(ctx: _QueueContext, selection: EpicQueueSelection) -> list[int]:
    numbers = [ep.number for ep in selection.eligible]
    suffix = " in_progress=true" if numbers[0] in selection.in_progress_parents else ""
    _emit_line(ctx.output, f"[orchestune:queue] auto_selected=#{numbers[0]}{suffix}")
    return numbers


def _run_auto_loop_step(
    ctx: _QueueContext,
    loop_options: DispatchLoopOptions,
    state: _QueueState,
    iteration: int,
) -> int | None:
    selection, rem_dur, err_code = _prepare_auto_loop_selection(
        ctx, loop_options, state, iteration
    )
    if err_code is not None or selection is None:
        return err_code
    eligible = _announce_selection(ctx, selection)
    active_parent = eligible[0]
    if ctx.queue_lock is not None:
        ctx.queue_lock.renew_if_needed()
        ctx.queue_lock.update_active_parent(active_parent)
    _emit_line(
        ctx.output,
        f"[orchestune:queue] active=#{active_parent} (1/{len(eligible)}) "
        f"remaining={_format_issues(eligible[1:])}",
    )
    loop_exit, epic_cycles, last_outcome = _run_one_epic_in_loop(
        ctx, loop_options, active_parent, rem_dur, state.remaining_cycles
    )
    if ctx.queue_lock is not None:
        ctx.queue_lock.renew_if_needed()
    state.total_cycles += epic_cycles
    if state.remaining_cycles is not None:
        state.remaining_cycles = max(0, state.remaining_cycles - epic_cycles)
    if loop_exit != 0:
        _emit_summary(
            ctx.output,
            reason=_exit_code_to_reason(loop_exit),
            exit_code=loop_exit,
            completed=state.completed,
            active=active_parent,
            cycles=state.total_cycles,
            elapsed=ctx.rt.monotonic() - ctx.started,
            action=f"orchestune status -p {active_parent}",
        )
        return loop_exit
    if loop_options.stop_at_final_pr and _is_final_pr_ready(last_outcome):
        return _handle_epic_stop_at_final_pr(
            ctx, active_parent, len(eligible) > 1, state
        )
    state.completed.append(active_parent)
    _emit_line(
        ctx.output, f"[orchestune:queue] completed=#{active_parent} -> rediscovering"
    )
    return None


def _execute_auto_queue_under_lock(
    ctx: _QueueContext, loop_options: DispatchLoopOptions | None
) -> int:
    if loop_options is None:
        selection, err_code = _discover_for_queue(ctx, _QueueState())
        if err_code is not None or selection is None:
            return err_code or int(DispatchLoopExitCode.COMPLETED)
        eligible = _announce_selection(ctx, selection)
        return _run_single_shot_queue(ctx, eligible)
    state = _QueueState(remaining_cycles=loop_options.max_cycles)
    iteration = 0
    while True:
        stop_code = _run_auto_loop_step(ctx, loop_options, state, iteration)
        if stop_code is not None:
            return stop_code
        iteration += 1


def _emit_queue_lock_contended(
    output: CliOutput,
    queue_lock: DispatchLockSession | None,
    elapsed: float,
    exc: DispatchLockError,
) -> int:
    _emit_summary(
        output,
        reason=LoopStopReason.LOCK_CONTENDED,
        exit_code=int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR),
        completed=(),
        active=getattr(queue_lock, "parent_issue_number", None),
        cycles=0,
        elapsed=elapsed,
        action=str(exc),
    )
    return int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)


def _emit_multi_epic_block(
    output: CliOutput, rt: QueueRuntime, started: float, detail: str
) -> int:
    _emit_summary(
        output,
        reason=LoopStopReason.LOCK_CONTENDED,
        exit_code=int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR),
        completed=(),
        active=None,
        cycles=0,
        elapsed=rt.monotonic() - started,
        action=detail,
    )
    return int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)


def _activation_block_detail(
    config: DispatcherConfig, rt: QueueRuntime, fallback: str
) -> str:
    caps = (
        rt.capabilities
        if rt.capabilities is not None
        else (rt.shared_state.capabilities if rt.shared_state is not None else None)
    )
    errors = check_multi_epic_activation(
        max_active_epics=config.max_active_epics,
        stale_read_gate=config.stale_read_gate,
        semantic_review_mode=config.semantic_review_mode,
        review_enabled=os.environ.get("ORCHESTUNE_SEMANTIC_REVIEW", "1") != "0",
        capabilities=caps,
    )
    return "; ".join(errors) if errors else fallback


def _enforce_shared_config(
    config: DispatcherConfig,
    rt: QueueRuntime,
    output: CliOutput,
    started: float,
) -> tuple[DispatcherConfig | None, int | None]:
    shared = rt.shared_state
    if shared is None:
        return config, None
    caps = rt.capabilities if rt.capabilities is not None else shared.capabilities
    missing = caps.missing_requirements()
    if missing:
        return None, _emit_multi_epic_block(output, rt, started, "; ".join(missing))
    review_enabled = os.environ.get("ORCHESTUNE_SEMANTIC_REVIEW", "1") != "0"
    if config.semantic_review_mode != "required" or not review_enabled:
        detail = (
            "shared parallel state requires semantic_review_mode='required' "
            "and enabled Layer-2 semantic review to enforce stale_read_gate='required'"
        )
        return None, _emit_multi_epic_block(output, rt, started, detail)
    effective_window = (
        max(config.window_seconds, shared.window_seconds)
        if shared.max_launches_per_window is not None
        else config.window_seconds
    )
    enforced = replace(
        config,
        stale_read_gate=shared.stale_read_gate,
        window_seconds=effective_window,
    )
    return enforced, None


def _check_multi_epic_guard(
    config: DispatcherConfig,
    rt: QueueRuntime,
    output: CliOutput,
    started: float,
) -> tuple[DispatcherConfig | None, int | None]:
    if rt.shared_state is None and config.max_active_epics <= 1:
        return config, None
    decision = evaluate_shared_state_access(
        shared_state=rt.shared_state,
        local_max_active_epics=config.max_active_epics,
        local_max_concurrent=config.max_concurrent,
        local_max_launches_per_window=config.max_launches_per_window,
        local_window_seconds=config.window_seconds,
        local_stale_read_gate=config.stale_read_gate,
        local_protocol_generation=rt.local_protocol_generation,
        local_config_generation=rt.local_config_generation,
        can_enforce_shared_contract=rt.can_enforce_shared_contract,
    )
    if not decision.allowed:
        if decision.status == "requires_activation":
            detail = _activation_block_detail(config, rt, decision.reason)
        else:
            detail = (
                f"{decision.reason} ({decision.remediation})"
                if decision.remediation
                else decision.reason
            )
        return None, _emit_multi_epic_block(output, rt, started, detail)
    if decision.status == "enforce_shared":
        return _enforce_shared_config(config, rt, output, started)
    if decision.status == "allowed_parallel":
        detail = _activation_block_detail(config, rt, "")
        if detail:
            return None, _emit_multi_epic_block(output, rt, started, detail)
    return config, None


def _release_locks(
    local_lock: FileLock | None,
    queue_lock: DispatchLockSession | None,
    output: CliOutput,
) -> None:
    if local_lock is not None:
        local_lock.release()
    if queue_lock is not None:
        queue_lock.release(warn_fn=lambda msg: _emit_line(output, msg))


def _recheck_multi_epic(
    config: DispatcherConfig, rt: QueueRuntime, output: CliOutput, started: float
) -> tuple[QueueRuntime | None, DispatcherConfig | None, int | None]:
    shared, caps = rt.shared_state, rt.capabilities
    was_managed = rt.shared_state is not None or config.max_active_epics >= 2
    if rt.get_shared_state is not None:
        try:
            fetched_shared = rt.get_shared_state()
        except Exception as exc:  # noqa: BLE001 - fail closed on state fetch errors
            return (
                None,
                None,
                _emit_multi_epic_block(
                    output, rt, started, f"shared state fetch failed: {exc}"
                ),
            )
        if fetched_shared is None and was_managed:
            return (
                None,
                None,
                _emit_multi_epic_block(output, rt, started, "shared state unavailable"),
            )
        shared = fetched_shared
        if rt.get_capabilities is None and shared is not None:
            caps = shared.capabilities
    if rt.get_capabilities is not None:
        try:
            fetched_caps = rt.get_capabilities()
        except Exception as exc:  # noqa: BLE001 - fail closed on capability fetch errors
            return (
                None,
                None,
                _emit_multi_epic_block(
                    output, rt, started, f"capability fetch failed: {exc}"
                ),
            )
        if fetched_caps is None and (was_managed or rt.capabilities is not None):
            return (
                None,
                None,
                _emit_multi_epic_block(
                    output, rt, started, "capability state unavailable"
                ),
            )
        caps = fetched_caps
    pinned_gen = rt.local_config_generation
    if pinned_gen is None:
        if rt.shared_state is not None:
            pinned_gen = rt.shared_state.config_generation
        elif shared is not None:
            pinned_gen = shared.config_generation
    checked = (
        rt
        if (
            shared is rt.shared_state
            and caps is rt.capabilities
            and pinned_gen == rt.local_config_generation
        )
        else replace(
            rt,
            shared_state=shared,
            capabilities=caps,
            local_config_generation=pinned_gen,
        )
    )
    eff_cfg, guard_err = _check_multi_epic_guard(config, checked, output, started)
    if guard_err is not None or eff_cfg is None:
        return None, None, guard_err or int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)
    return checked, eff_cfg, None


def _run_with_queue_lock(
    config: DispatcherConfig,
    *,
    run_cycle: Callable[[DispatcherConfig], CycleExecutionOutcome],
    cwd: Path | None,
    runtime: QueueRuntime | None,
    executor: Callable[[_QueueContext], int],
    mode: str = "single",
) -> int:
    rt = runtime or QueueRuntime()
    started, output = rt.monotonic(), rt.make_output(rt.stderr)
    rt_chk, cfg_chk, err = _recheck_multi_epic(config, rt, output, started)
    if err is not None or rt_chk is None or cfg_chk is None:
        return err or int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)
    queue_lock = (
        _create_queue_lock(cfg_chk, cwd, rt_chk, mode=mode) if cfg_chk.apply else None
    )
    repo_root = _resolve_repo_root(cfg_chk, cwd) if cfg_chk.apply else None
    local_lock, lock_err = (
        _acquire_queue_locks(cfg_chk, queue_lock, rt_chk, output, started)
        if queue_lock
        else (None, None)
    )
    if lock_err is not None:
        return lock_err
    rt_post, post_cfg, post_err = _recheck_multi_epic(cfg_chk, rt_chk, output, started)
    if post_err is not None or rt_post is None or post_cfg is None:
        _release_locks(local_lock, queue_lock, output)
        return post_err or int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)
    ctx = _QueueContext(post_cfg, queue_lock, run_cycle, cwd, rt_post, output, started)
    try:
        hb = queue_lock.heartbeat() if queue_lock is not None else nullcontext()
        with active_lock_repo_root(repo_root) if cfg_chk.apply else nullcontext(), hb:
            return executor(ctx)
    except DispatchLockError as exc:
        return _emit_queue_lock_contended(
            output, queue_lock, rt_post.monotonic() - started, exc
        )
    finally:
        _release_locks(local_lock, queue_lock, output)


def run_explicit_epic_queue(
    config: DispatcherConfig,
    *,
    loop_options: DispatchLoopOptions | None = None,
    run_cycle: Callable[[DispatcherConfig], CycleExecutionOutcome],
    cwd: Path | None = None,
    runtime: QueueRuntime | None = None,
) -> int:
    """Execute explicit `--parents` EPICs strictly serially under a queue lock."""
    return _run_with_queue_lock(
        config,
        run_cycle=run_cycle,
        cwd=cwd,
        runtime=runtime,
        executor=lambda ctx: _execute_queue_under_lock(ctx, loop_options),
        mode="loop" if loop_options is not None else "single",
    )


def run_auto_epic_queue(
    config: DispatcherConfig,
    *,
    loop_options: DispatchLoopOptions | None = None,
    run_cycle: Callable[[DispatcherConfig], CycleExecutionOutcome],
    cwd: Path | None = None,
    runtime: QueueRuntime | None = None,
) -> int:
    """Discover and execute OPEN EPICs automatically under a queue lock."""
    return _run_with_queue_lock(
        config,
        run_cycle=run_cycle,
        cwd=cwd,
        runtime=runtime,
        executor=lambda ctx: _execute_auto_queue_under_lock(ctx, loop_options),
        mode="loop" if loop_options is not None else "single",
    )
