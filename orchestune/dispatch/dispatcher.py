from __future__ import annotations

import argparse
import inspect
import os
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

from orchestune.claim.workspace import resolve_checkout_roots, resolve_claim_workspace
from orchestune.config_contracts import ConfigError

if TYPE_CHECKING:
    from orchestune.cycle_cache_contracts import OutcomeCachePort
from orchestune.dispatch import pre_scheduling_integration
from orchestune.dispatch.config.loader import (
    build_arg_parser as build_arg_parser,
)
from orchestune.dispatch.config.loader import (
    load_and_resolve_config as load_and_resolve_config,
)
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.config.schema import validate_toml_config
from orchestune.dispatch.cycle.report import CycleReport, extract_integrator_retries
from orchestune.dispatch.cycle.run import (
    run_dispatch_cycle,
    run_pre_integration_cycle,
)
from orchestune.dispatch.loop import (
    CycleExecutionOutcome,
    DispatchLoopOptions,
    resolve_loop_options,
    run_dispatch_loop,
    select_parent_report,
)
from orchestune.dispatch.postcycle import (
    _post_event_log_comment,
    _post_finding_notices,
    _process_parent_completion,
)
from orchestune.dispatch.pre_scheduling_integration import (
    _decide_semantic_review_enabled as _decide_semantic_review_enabled,
)
from orchestune.dispatch.queue import run_auto_epic_queue, run_explicit_epic_queue
from orchestune.dispatch.queue_contracts import EpicQueueMode
from orchestune.dispatch.remote_lock import (
    DispatchLockError,
    DispatchLockSession,
    active_lock_repo_root,
    current_lock_session,
    resolve_lock_repo_root,
)
from orchestune.dispatch.reporting.progress import (
    DispatchProgressSink,
    progress_phase,
    safe_stderr,
)
from orchestune.dispatch.reporting.progress_output import select_progress_sink
from orchestune.dispatch.reporting.report import (
    _report_to_dict,
    local_cli_preview_from_target,
    render_local_cli_preview_lines,
    write_github_step_summary,
)
from orchestune.dispatch.reporting.report_output import (
    ReportOutput,
    new_run_id,
    record_failed_cycle_evidence,
    reserve_report,
)
from orchestune.dispatch.reporting.summary import (
    merge_skips,
    render_forge_warnings_text,
    render_skipped_text,
)
from orchestune.dispatch.result import PhaseResult, PhaseStatus
from orchestune.dispatch.targets import (
    build_dispatch_target as build_dispatch_target,  # compatibility patch surface
)
from orchestune.dispatch_profiles import DispatchProfile
from orchestune.execution_profiles import extract_target_name
from orchestune.forge import ForgeAuthError
from orchestune.infra.process_utils import (
    FileLockContentionError,
    platform_ci_script_relative,
)
from orchestune.infra.repository_config import find_and_load_config_file
from orchestune.integrator import IntegrationStatus
from orchestune.integrator.types import CHILD_REVIEW_REPORT_REASONS
from orchestune.status_snapshot import observe_repository_id

_build_arg_parser = build_arg_parser
load_config_file = find_and_load_config_file


def _config_error(parser: argparse.ArgumentParser, message: str) -> NoReturn:
    parser.error(f"invalid dispatcher config: {message}")


def _config_defaults(
    parser: argparse.ArgumentParser, config_data: dict[str, Any]
) -> dict[str, Any]:
    """Validate TOML values before using them."""
    try:
        validated = validate_toml_config(config_data)
        destinations = {action.dest for action in parser._actions}  # noqa: SLF001 - argparse private access
        return {k: v for k, v in validated.items() if k in destinations}
    except ConfigError as e:
        _config_error(parser, str(e))


@dataclass(frozen=True)
class _DispatcherRunResult:
    report: Any
    post_cycle_results: list[PhaseResult]
    integrator_run_report: Any
    pre_integration_report: Any | None = None
    integration_results: list[PhaseResult] = field(default_factory=list)
    scheduling_deferred_reason: str | None = None
    lock_contended: bool = False
    auth_error: bool = False


@dataclass(frozen=True)
class DispatcherRuntime:
    """DI container for L4 dispatcher entrypoints (None falls back to module defaults)."""

    load_and_resolve_config: Callable[..., DispatcherConfig] | None = None
    load_config_file: Callable[[Path], dict[str, Any]] | None = None
    build_dispatch_target: Callable[..., Any] | None = None
    resolve_shared_paths: Callable[[Any, Path | None], tuple[Path, Path]] | None = None
    run_dispatch_cycle: Callable[..., CycleReport] | None = None
    run_pre_integration_cycle: Callable[[DispatcherConfig], CycleReport] | None = None
    decide_semantic_review_enabled: Callable[[], bool] | None = None
    process_parent_completion: Callable[..., PhaseResult] | None = None
    post_event_log_comment: Callable[..., PhaseResult] | None = None
    post_finding_notices: Callable[..., PhaseResult] | None = None
    select_progress_sink: Callable[[str], DispatchProgressSink] | None = None


def _resolve_dispatch_shared_paths(
    args: Any,
    cwd: Path | None,
) -> tuple[Path, Path]:
    """Resolve claim-shared paths against the primary checkout root (#966)."""
    workspace = resolve_claim_workspace(
        cwd,
        explicit_state_path=getattr(args, "run_state_path", None),
        explicit_worktree_root=getattr(args, "worktree_root", None),
    )
    return workspace.run_state_path, workspace.worktree_root


def _post_cycle_steps(
    config: DispatcherConfig,
    report: Any,
    semantic_review_enabled: bool,
    auth_error: ForgeAuthError | None,
    pre_integration_report: Any | None = None,
    integrator_report: Any | None = None,
    *,
    prev_cycle_idle: bool = False,
    runtime: DispatcherRuntime | None = None,
) -> list[tuple[str, Callable[[], PhaseResult], bool]]:
    rt = runtime or DispatcherRuntime()
    process_parent_fn = rt.process_parent_completion or _process_parent_completion
    post_event_log_fn = rt.post_event_log_comment or _post_event_log_comment
    post_finding_fn = rt.post_finding_notices or _post_finding_notices
    return [
        (
            "process_parent_completion",
            lambda: process_parent_fn(config, auth_error=auth_error),
            True,
        ),
        (
            "post_event_log_comment",
            lambda: post_event_log_fn(
                config,
                report,
                auth_error=auth_error,
                pre_integration_report=pre_integration_report,
                integrator_report=integrator_report,
                prev_cycle_idle=prev_cycle_idle,
            ),
            True,
        ),
        (
            "post_finding_notices",
            lambda: post_finding_fn(
                config,
                report,
                auth_error=auth_error,
                pre_integration_report=pre_integration_report,
            ),
            True,
        ),
    ]


def _run_post_cycle_step(
    config: DispatcherConfig, name: str, call: Callable[[], PhaseResult]
) -> tuple[PhaseResult, bool, bool]:
    config.progress.emit(name, "started")
    fatal_exception = False
    auth_failure = False
    try:
        result = call()
        auth_failure = result.status == PhaseStatus.FATAL_FAILURE
    except Exception as exc:  # noqa: BLE001 - boundary: normalize phase, execution, and report callback failures into existing status/exit results
        result = PhaseResult(name, PhaseStatus.FATAL_FAILURE, error_message=str(exc))
        fatal_exception = True
        auth_failure = isinstance(exc, ForgeAuthError)
    event = {
        PhaseStatus.SUCCESS: "completed",
        PhaseStatus.WARNING: "warning",
        PhaseStatus.RETRYABLE_FAILURE: "failed",
        PhaseStatus.FATAL_FAILURE: "failed",
    }[result.status]
    config.progress.emit(name, event)
    if result.error_message:
        safe_stderr(f"{name}: {result.status.value}: {result.error_message}")
    return result, fatal_exception, auth_failure


def _prepare_integration_boundary(
    config: DispatcherConfig,
    decide_review_fn: Callable[[], bool],
    *,
    skip_auth_check: bool = False,
) -> tuple[bool, ForgeAuthError | None, PhaseResult | None]:
    auth_error = None
    try:
        with progress_phase(config.progress, "integration_preparation"):
            if not skip_auth_check:
                try:
                    config.resolved_forge.check_auth()
                except ForgeAuthError as exc:
                    auth_error = exc
            semantic_review_enabled = decide_review_fn()
        return semantic_review_enabled, auth_error, None
    except Exception as exc:  # noqa: BLE001 - boundary: normalize phase, execution, and report callback failures into existing status/exit results
        failure = PhaseResult(
            "integration_preparation",
            PhaseStatus.FATAL_FAILURE,
            error_message=str(exc),
            stage="integration_boundary",
        )
        safe_stderr(f"integration_preparation: {exc}")
        return False, None, failure


def _run_integration_boundary(
    config: DispatcherConfig,
    decide_review_fn: Callable[[], bool],
    *,
    skip_auth_check: bool = False,
    outcome_cache: OutcomeCachePort | None = None,
) -> tuple[list[PhaseResult], Any | None, bool, ForgeAuthError | None, bool, bool]:
    semantic_review_enabled, auth_error, prep_failure = _prepare_integration_boundary(
        config, decide_review_fn, skip_auth_check=skip_auth_check
    )
    integration_results: list[PhaseResult] = (
        [prep_failure] if prep_failure is not None else []
    )
    integrator_report = None
    stopped = prep_failure is not None
    phase_auth_error = False

    steps_fn = pre_scheduling_integration._pre_scheduling_integration_steps  # noqa: SLF001 - attribute access preserves test patch targets
    steps = (
        steps_fn(config, semantic_review_enabled, auth_error)
        if outcome_cache is None
        else steps_fn(
            config,
            semantic_review_enabled,
            auth_error,
            outcome_cache=outcome_cache,
        )
    )
    for name, call, enabled in steps:
        if stopped or not enabled:
            reason = "prior_failure" if stopped else "semantic_review_disabled"
            config.progress.emit(name, "skipped", reason=reason)
            continue
        result, fatal, step_auth_error = _run_post_cycle_step(config, name, call)
        integration_results.append(result)
        if fatal:
            stopped = True
        if step_auth_error:
            phase_auth_error = True
        if name == "run_semantic_integrator":
            integrator_report = result.report

    return (
        integration_results,
        integrator_report,
        semantic_review_enabled,
        auth_error,
        stopped,
        phase_auth_error,
    )


_NON_MUTATING_SEMANTIC_ATTEMPT_STATUSES = frozenset(
    {"no_pending_attempt", "held", "not_pending", "claimed_by_other"}
)


def _semantic_review_report_changed_state(rep: dict[str, Any]) -> bool:
    if rep.get("cleanup"):
        return True
    attempts = rep.get("attempts")
    if not attempts:
        return False
    if not isinstance(attempts, list):
        return True
    return any(
        not (
            isinstance(item, dict)
            and item.get("status") in _NON_MUTATING_SEMANTIC_ATTEMPT_STATUSES
        )
        for item in attempts
    )


def _integration_boundary_changed_state(
    integration_results: Sequence[PhaseResult],
    integrator_report: Any | None,
) -> bool:
    if integrator_report is None or not isinstance(integrator_report, dict):
        return True
    for result in integration_results:
        if result.status != PhaseStatus.SUCCESS:
            return True
        rep = result.report or {}
        if result.phase_name == "advance_pending_semantic_reviews":
            if _semantic_review_report_changed_state(rep):
                return True
        elif result.phase_name == "poll_pending_not_needed_reviews":
            if any(
                rep.get(key)
                for key in (
                    "closed",
                    "reopened",
                    "timed_out",
                    "processed",
                    "resolved",
                    "merged",
                    "updated",
                )
            ):
                return True
    if _integrator_entry_changed_state(integrator_report):
        return True
    details = integrator_report.get("details")
    if isinstance(details, dict):
        for item in details.values():
            if not isinstance(item, dict) or _integrator_entry_changed_state(item):
                return True
    return False


_INTEGRATOR_MUTATION_KEYS = (
    "retried_closed_issues",
    "retried_deleted_branches",
    "closed_issues",
    "deleted_branches",
    "merged_tasks",
    "failed_tasks",
    "newly_included",
    "escalated_issues",
)

_NON_MUTATING_INTEGRATOR_STATUSES = frozenset(
    {
        IntegrationStatus.NO_DONE_TASKS,
        IntegrationStatus.SEMANTIC_REVIEW_PENDING,
        IntegrationStatus.REVIEW_GATE_BLOCKED,
    }
)


def _integrator_entry_changed_state(entry: dict[str, Any]) -> bool:
    if entry.get("status") not in _NON_MUTATING_INTEGRATOR_STATUSES:
        return True
    if entry.get("semantic_review_dispatched"):
        return True
    return any(bool(entry.get(key)) for key in _INTEGRATOR_MUTATION_KEYS)


def _run_scheduling_cycle_stage(
    config: DispatcherConfig,
    run_dispatch_fn: Callable[[DispatcherConfig], CycleReport],
    pre_integration_report: CycleReport,
    stopped: bool,
    auth_error: ForgeAuthError | None,
    *,
    integration_results: Sequence[PhaseResult] = (),
    integrator_report: Any | None = None,
) -> tuple[CycleReport, str | None, bool]:
    if stopped or auth_error is not None:
        config.progress.emit("cycle", "skipped", reason="prior_failure")
        return pre_integration_report, "prior_failure", False
    snapshot = (
        pre_integration_report.pre_integration_snapshot
        if run_dispatch_fn is run_dispatch_cycle
        and not _integration_boundary_changed_state(
            integration_results, integrator_report
        )
        else None
    )
    try:
        params = inspect.signature(run_dispatch_fn).parameters
        retries = extract_integrator_retries(integrator_report)
        kwargs: dict[str, Any] = {}
        if snapshot is not None and "pre_integration_snapshot" in params:
            kwargs["pre_integration_snapshot"] = snapshot
        if retries and "integrator_retries" in params:
            kwargs["integrator_retries"] = retries
        return run_dispatch_fn(config, **kwargs), None, False  # type: ignore[call-arg]
    except RuntimeError as exc:
        if _is_state_lock_contention(exc):
            config.progress.emit("cycle", "skipped", reason="state_lock_contended")
            return pre_integration_report, "state_lock_contended", True
        raise


def _run_post_cycle_phases(
    config: DispatcherConfig,
    scheduling_report: Any,
    semantic_review_enabled: bool,
    auth_error: ForgeAuthError | None,
    pre_integration_report: Any,
    post_stopped: bool,
    integrator_report: Any | None = None,
    *,
    prev_cycle_idle: bool = False,
    runtime: DispatcherRuntime | None = None,
) -> tuple[list[PhaseResult], bool]:
    post_results: list[PhaseResult] = []
    phase_auth_error = False
    for name, call, enabled in _post_cycle_steps(
        config,
        scheduling_report,
        semantic_review_enabled,
        auth_error,
        pre_integration_report=pre_integration_report,
        integrator_report=integrator_report,
        prev_cycle_idle=prev_cycle_idle,
        runtime=runtime,
    ):
        if post_stopped or not enabled:
            reason = "prior_failure" if post_stopped else "disabled"
            config.progress.emit(name, "skipped", reason=reason)
            continue
        result, fatal, step_auth_error = _run_post_cycle_step(config, name, call)
        post_results.append(result)
        if fatal:
            post_stopped = True
        if step_auth_error:
            phase_auth_error = True
    return post_results, phase_auth_error


def _renew_lock(lock_session: DispatchLockSession | None) -> None:
    if lock_session is not None:
        lock_session.renew_if_needed()


def _run_dry_run_dispatcher(
    config: DispatcherConfig, *, runtime: DispatcherRuntime | None = None
) -> _DispatcherRunResult:
    rt = runtime or DispatcherRuntime()
    report = (rt.run_dispatch_cycle or run_dispatch_cycle)(config)
    preview = local_cli_preview_from_target(config.dispatch_target)
    if preview is not None:
        report.local_cli_preview = preview
    for name, _call, _enabled in _post_cycle_steps(
        config, report, False, None, runtime=rt
    ):
        config.progress.emit(name, "skipped", reason="dry_run")
    return _DispatcherRunResult(
        report=report, post_cycle_results=[], integrator_run_report=None
    )


def _run_integration_with_heartbeat(
    config: DispatcherConfig,
    lock_session: DispatchLockSession | None,
    skip_auth_check: bool,
    pre_report: Any = None,
    runtime: DispatcherRuntime | None = None,
) -> tuple[list[PhaseResult], Any | None, bool, ForgeAuthError | None, bool, bool]:
    rt = runtime or DispatcherRuntime()
    decide_fn = rt.decide_semantic_review_enabled or _decide_semantic_review_enabled
    outcome_cache = getattr(pre_report, "outcome_cache", None)
    boundary_kwargs: dict[str, Any] = {}
    if skip_auth_check:
        boundary_kwargs["skip_auth_check"] = True
    if outcome_cache is not None:
        boundary_kwargs["outcome_cache"] = outcome_cache
    with lock_session.heartbeat() if lock_session is not None else nullcontext():
        return _run_integration_boundary(config, decide_fn, **boundary_kwargs)


def _run_dispatcher(
    config: DispatcherConfig,
    *,
    lock_session: DispatchLockSession | None = None,
    skip_auth_check: bool = False,
    prev_cycle_idle: bool = False,
    runtime: DispatcherRuntime | None = None,
) -> _DispatcherRunResult:
    if not config.apply:
        return _run_dry_run_dispatcher(config, runtime=runtime)
    return _run_dispatcher_apply(
        config,
        lock_session=lock_session,
        skip_auth_check=skip_auth_check,
        prev_cycle_idle=prev_cycle_idle,
        runtime=runtime,
    )


def _run_dispatcher_apply(
    config: DispatcherConfig,
    *,
    lock_session: DispatchLockSession | None,
    skip_auth_check: bool,
    prev_cycle_idle: bool,
    runtime: DispatcherRuntime | None = None,
) -> _DispatcherRunResult:
    rt = runtime or DispatcherRuntime()
    pre_report = (rt.run_pre_integration_cycle or run_pre_integration_cycle)(config)
    _renew_lock(lock_session)
    int_res, int_rep, sem_en, auth_err, stopped, int_auth = (
        _run_integration_with_heartbeat(
            config, lock_session, skip_auth_check, pre_report, rt
        )
    )
    _renew_lock(lock_session)
    sched_rep, def_reason, contended = _run_scheduling_cycle_stage(
        config,
        rt.run_dispatch_cycle or run_dispatch_cycle,
        pre_report,
        stopped,
        auth_err,
        integration_results=int_res,
        integrator_report=int_rep,
    )
    _renew_lock(lock_session)
    post_res, post_auth = _run_post_cycle_phases(
        config,
        sched_rep,
        sem_en,
        auth_err,
        pre_report,
        stopped,
        int_rep,
        prev_cycle_idle=prev_cycle_idle,
        runtime=rt,
    )
    return _DispatcherRunResult(
        report=sched_rep,
        post_cycle_results=[*int_res, *post_res],
        integrator_run_report=int_rep,
        pre_integration_report=pre_report,
        integration_results=int_res,
        scheduling_deferred_reason=def_reason,
        lock_contended=contended,
        auth_error=auth_err is not None or int_auth or post_auth,
    )


def _emit_human_summary(report: CycleReport) -> None:
    """#787: 未選定タスクとForge障害の要約をstderrへ出す。

    stdoutの進捗と結果JSONのファイル保存とは独立したbest-effort経路。

    整形の失敗でサイクルの結果報告を落とさないよう、ベストエフォートで囲む
    （`write_github_step_summary`と同じ方針）。stderrがcp932のコンソールへ
    繋がる場合に備え、`summary`側のテキスト経路はASCIIのみで組んである。
    """
    try:
        lines: list[str] = []
        if not report.applied:
            lines.append(
                "[orchestune:preview] Dry-run mode (--apply not set): "
                "launches, completion handoff/GC, and integration are skipped. "
                "Re-run with --apply to apply changes."
            )
        if report.local_cli_preview is not None:
            lines.extend(render_local_cli_preview_lines(report.local_cli_preview))
        lines.extend(
            render_skipped_text(merge_skips(report.skips, report.scheduling_decisions))
            + render_forge_warnings_text(report.forge_warnings)
        )
        for line in lines:
            safe_stderr(line)
    except Exception as e:  # noqa: BLE001 - 要約はベストエフォート
        safe_stderr(f"Warning: Failed to render the cycle summary: {e}")


def _emit_dispatcher_report(result: _DispatcherRunResult) -> None:
    _emit_human_summary(result.report)

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        write_github_step_summary(
            cycle_report=result.report,
            integrator_report=result.integrator_run_report,
            summary_path=summary_path,
            post_cycle_results=result.post_cycle_results,
            pre_integration_report=result.pre_integration_report,
        )


def _post_cycle_exit_code(
    results: list[PhaseResult], lock_contended: bool = False
) -> int:
    exit_code = 2 if lock_contended else 0
    for result in results:
        if result.status == PhaseStatus.FATAL_FAILURE:
            return 1
        if result.status == PhaseStatus.RETRYABLE_FAILURE and exit_code != 1:
            exit_code = 2
    return exit_code


def main(
    argv: list[str] | None = None,
    cwd: Path | None = None,
    *,
    runtime: DispatcherRuntime | None = None,
) -> int:
    rt = runtime or DispatcherRuntime()
    parser = _build_arg_parser()
    parsed = parser.parse_args(argv)
    sink = (rt.select_progress_sink or select_progress_sink)(new_run_id())
    try:
        return _main_with_sink(cwd, sink, parser, parsed, runtime=runtime)
    finally:
        sink.close()


def _validate_apply_ci_command(
    cwd: Path | None, config: DispatcherConfig, parser: argparse.ArgumentParser
) -> None:
    if config.apply and config.ci_command is None:
        _, checkout = resolve_checkout_roots(cwd or Path.cwd())
        if not (checkout / platform_ci_script_relative()).is_file():
            _config_error(
                parser,
                'Set ci-command = "pytest" in orchestune.toml or [tool.orchestune] in pyproject.toml; the default CI script is missing. There is no --ci-command CLI option.',
            )


def _log_dispatch_profile_resolution(
    profile_name: str,
    config: DispatcherConfig,
    loop_options: DispatchLoopOptions | None,
) -> None:
    target_name = extract_target_name(config.dispatch_target)
    parts = [
        f"integrate_only={config.integrate_only}",
        f"dispatch_target={target_name}",
        f"loop={loop_options is not None}",
    ]
    if loop_options is not None:
        parts.extend(
            [
                f"interval={loop_options.interval}",
                f"max_cycles={loop_options.max_cycles}",
                f"max_duration_seconds={loop_options.max_duration_seconds}",
                f"max_consecutive_errors={loop_options.max_consecutive_errors}",
                f"bell={loop_options.bell}",
                f"stop_at_final_pr={loop_options.stop_at_final_pr}",
            ]
        )
    safe_stderr(f"dispatch_profile={profile_name!r} resolved: {' '.join(parts)}")


def _main_with_sink(
    cwd: Path | None,
    sink: DispatchProgressSink,
    parser: argparse.ArgumentParser,
    parsed: argparse.Namespace,
    *,
    runtime: DispatcherRuntime | None = None,
) -> int:
    rt = runtime or DispatcherRuntime()
    sink.emit("configuration", "started")
    resolved_profile_name: str | None = None
    resolved_profile: DispatchProfile | None = None
    resolved_loop_args: Any = parsed

    def _capture_dispatch_profile(
        profile_name: str | None,
        profile: DispatchProfile | None,
        effective_loop_args: Any,
    ) -> None:
        nonlocal resolved_profile_name, resolved_profile, resolved_loop_args
        resolved_profile_name = profile_name
        resolved_profile = profile
        resolved_loop_args = effective_loop_args

    try:
        config = (rt.load_and_resolve_config or load_and_resolve_config)(
            cwd=cwd,
            load_config_fn=rt.load_config_file or load_config_file,
            build_target_fn=rt.build_dispatch_target or build_dispatch_target,
            resolve_paths_fn=rt.resolve_shared_paths or _resolve_dispatch_shared_paths,
            parsed_args=parsed,
            on_dispatch_profile_resolved=_capture_dispatch_profile,
        )
    except (ConfigError, ValueError) as e:
        sink.emit("configuration", "failed")
        _config_error(parser, str(e))

    sink.parent_issue = config.parent_issue_number
    _validate_apply_ci_command(cwd, config, parser)
    try:
        loop_options = resolve_loop_options(
            resolved_loop_args, apply=config.apply, report_path=config.report_path
        )
    except ConfigError as exc:
        sink.emit("configuration", "failed")
        _config_error(parser, str(exc))
    if resolved_profile_name is not None and resolved_profile is not None:
        _log_dispatch_profile_resolution(resolved_profile_name, config, loop_options)
    sink.apply = config.apply
    sink.emit("configuration", "completed")
    config.progress = sink
    rt_kwargs: dict[str, Any] = {"runtime": runtime} if runtime is not None else {}
    try:
        return _dispatch_by_mode(cwd, config, sink, loop_options, rt_kwargs)
    except KeyboardInterrupt:
        sink.emit("execution", "failed", reason="interrupted; report not created")
        raise
    except Exception as exc:  # noqa: BLE001 - boundary: normalize phase, execution, and report callback failures into existing status/exit results
        safe_stderr(f"Error: {exc}")
        return 1


def _dispatch_by_mode(
    cwd: Path | None,
    config: DispatcherConfig,
    sink: DispatchProgressSink,
    loop_options: Any,
    rt_kwargs: dict[str, Any],
) -> int:
    if config.parent_queue.mode != EpicQueueMode.SINGLE:
        is_auto = config.parent_queue.mode == EpicQueueMode.AUTO
        return (run_auto_epic_queue if is_auto else run_explicit_epic_queue)(
            config,
            loop_options=loop_options,
            run_cycle=_make_loop_cycle_runner(**rt_kwargs),
            cwd=cwd,
        )
    if loop_options is not None:
        return _run_loop_apply(cwd, config, loop_options, **rt_kwargs)
    if not config.apply:
        with _cycle_output(config, sink) as output:
            return _execute_and_save(config, output, **rt_kwargs)
    return _run_single_apply(cwd, config, sink, **rt_kwargs)


def _run_loop_apply(
    cwd: Path | None,
    config: DispatcherConfig,
    loop_options: Any,
    *,
    runtime: DispatcherRuntime | None = None,
) -> int:
    repo_root = (
        None if config.dispatch_remote_lock == "off" else _resolve_lock_repo_root(cwd)
    )
    runner = _make_loop_cycle_runner(runtime=runtime)
    with active_lock_repo_root(repo_root):
        return run_dispatch_loop(config, loop_options, run_cycle=runner)


def _resolve_lock_repo_root(cwd: Path | None) -> Path | None:
    return resolve_lock_repo_root(cwd or Path.cwd())


def _run_single_apply(
    cwd: Path | None,
    config: DispatcherConfig,
    sink: DispatchProgressSink,
    *,
    runtime: DispatcherRuntime | None = None,
) -> int:
    lock_session = DispatchLockSession(
        repository_root=_resolve_lock_repo_root(cwd),
        parent_issue_number=config.parent_issue_number,
        mode="single",
        policy=config.dispatch_remote_lock,
        ttl_seconds=config.dispatch_lock_ttl_seconds,
    )
    try:
        lock_session.acquire()
    except DispatchLockError as exc:
        safe_stderr(f"Error: {exc}")
        return 2
    rt_kwargs: dict[str, Any] = {"runtime": runtime} if runtime is not None else {}
    try:
        with _cycle_output(config, sink) as output:
            return _execute_and_save(
                config, output, lock_session=lock_session, **rt_kwargs
            )
    finally:
        lock_session.release(warn_fn=safe_stderr)


@contextmanager
def _cycle_output(
    config: DispatcherConfig, sink: DispatchProgressSink
) -> Iterator[ReportOutput]:
    with ExitStack() as stack:
        with progress_phase(sink, "report_reservation"):
            output = stack.enter_context(reserve_report(config, sink.run_id))
        sink.emit("report", "planned", reason=f"report target: {output.path}")
        yield output


def _is_idle_cycle_outcome(outcome: CycleExecutionOutcome) -> bool:
    if outcome.exit_code != 0 or outcome.run_result is None:
        return False
    for phase in outcome.run_result.post_cycle_results:
        if phase.phase_name == "post_event_log_comment":
            return bool(
                phase.report == {"posted": False, "reason": "no events in this cycle"}
            )
    return False


def _cycle_auth_verified(outcome: CycleExecutionOutcome) -> bool:
    if outcome.auth_error or outcome.run_result is None:
        return False
    for phase in outcome.run_result.integration_results:
        if (
            phase.phase_name == "integration_preparation"
            and phase.status == PhaseStatus.FATAL_FAILURE
        ):
            return False
    return True


def _run_loop_cycle(
    config: DispatcherConfig,
    *,
    skip_auth_check: bool = False,
    prev_cycle_idle: bool = False,
    runtime: DispatcherRuntime | None = None,
) -> CycleExecutionOutcome:
    rt = runtime or DispatcherRuntime()
    sink = (rt.select_progress_sink or select_progress_sink)(new_run_id())
    rt_kwargs: dict[str, Any] = {"runtime": runtime} if runtime is not None else {}
    try:
        sink.parent_issue = config.parent_issue_number
        sink.apply = config.apply
        config.progress = sink
        with _cycle_output(config, sink) as output:
            return _execute_and_save_with_outcome(
                config,
                output,
                lock_session=current_lock_session(),
                skip_auth_check=skip_auth_check,
                prev_cycle_idle=prev_cycle_idle,
                **rt_kwargs,
            )
    except Exception as exc:  # noqa: BLE001 - report reservation failures count as cycle errors
        safe_stderr(f"Error: {exc}")
        return CycleExecutionOutcome(1, error_message=str(exc))
    finally:
        sink.close()


def _make_loop_cycle_runner(
    *, runtime: DispatcherRuntime | None = None
) -> Callable[[DispatcherConfig], CycleExecutionOutcome]:
    auth_verified = False
    prev_cycle_idle = False

    def _run_cycle(config: DispatcherConfig) -> CycleExecutionOutcome:
        nonlocal auth_verified, prev_cycle_idle
        kwargs: dict[str, Any] = {"runtime": runtime} if runtime is not None else {}
        if auth_verified:
            kwargs["skip_auth_check"] = True
        if prev_cycle_idle:
            kwargs["prev_cycle_idle"] = True
        outcome = _run_loop_cycle(config, **kwargs)
        auth_verified = False if outcome.auth_error else _cycle_auth_verified(outcome)
        prev_cycle_idle = _is_idle_cycle_outcome(outcome)
        return outcome

    return _run_cycle


_EXECUTION_FIELDS = (
    "cause",
    "stage",
    "attempt",
    "max_attempts",
    "next_retry_at",
    "stop_confirmed",
    "rollback_confirmed",
    "side_effect_state",
)
_TARGET_FIELDS = ("issue_number", "subtask_id", "source_sha")


def _utc_now() -> datetime:
    return datetime.now(UTC)


def build_parent_integration(
    *,
    repository_id: str | None,
    parent_issue: int | None,
    observed_at: str,
    apply: bool,
    integrator_report: Any,
) -> dict[str, Any]:
    """One parent observation. Missing integration is not stored as success."""
    selected, executed = select_parent_report(integrator_report, parent_issue)
    status = _integration_status(selected) if executed else None
    failures = _project_saved_failures(selected) if executed and selected else []
    return {
        "version": 1,
        "repository_id": repository_id,
        "parent_issue": parent_issue,
        "observed_at": observed_at,
        "mode": "apply" if apply else "preview",
        "executed": executed,
        "status": status,
        "failures": failures,
    }


def _integration_status(report: dict[str, Any] | None) -> str | None:
    return _status_text(report.get("status")) if report is not None else None


def _status_text(status: Any) -> str | None:
    value = getattr(status, "value", status)
    return value if isinstance(value, str) and value else None


def _project_saved_failures(report: dict[str, Any]) -> list[dict[str, Any]]:
    items = [
        _child_review_item(report, raw)
        for raw in _dict_list(report, "child_review_gate_failures")
    ]
    items.extend(
        _execution_item(raw) for raw in _dict_list(report, "execution_failures")
    )
    return [item for item in items if item]


def _dict_list(report: dict[str, Any], key: str) -> list[dict[str, Any]]:
    raw = report.get(key)
    return (
        [item for item in raw if isinstance(item, dict)]
        if isinstance(raw, list)
        else []
    )


def _child_review_item(report: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
    reason = raw.get("reason")
    if reason not in CHILD_REVIEW_REPORT_REASONS:
        return {}
    item: dict[str, Any] = {"kind": "child_review_gate", "reason": reason}
    for key, val in (
        ("issue_number", _positive_int(raw.get("issue_number"))),
        ("expected_sha", _plain_token(raw.get("expected_sha"))),
        ("integration_pr_number", _positive_int(report.get("integration_pr_number"))),
    ):
        if val is not None:
            item[key] = val
    return item


def _execution_item(raw: dict[str, Any]) -> dict[str, Any]:
    item: dict[str, Any] = {"kind": "execution"}
    for key in _EXECUTION_FIELDS:
        if key not in raw:
            continue
        value = raw[key]
        if (
            isinstance(value, bool)
            or value is None
            or _plain_token(value)
            or _whole_number(value)
        ):
            item[key] = value
    target = _execution_target(raw)
    if target:
        item["target"] = target
    return item


def _execution_target(raw: dict[str, Any]) -> dict[str, Any]:
    target: dict[str, Any] = {}
    if (number := _positive_int(raw.get("issue_number"))) is not None:
        target["issue_number"] = number
    for key in _TARGET_FIELDS[1:]:
        if (token := _plain_token(raw.get(key))) is not None:
            target[key] = token
    return target


def _positive_int(value: Any) -> int | None:
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and value > 0
        else None
    )


def _whole_number(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _plain_token(value: Any) -> str | None:
    if (
        not isinstance(value, str)
        or not value
        or "/" in value
        or "\\" in value
        or value.startswith(".")
    ):
        return None
    return value


def _execute_and_save(
    config: DispatcherConfig,
    output: ReportOutput,
    *,
    lock_session: DispatchLockSession | None = None,
    runtime: DispatcherRuntime | None = None,
) -> int:
    return _execute_and_save_with_outcome(
        config, output, lock_session=lock_session, runtime=runtime
    ).exit_code


def _save_cycle_report(
    config: DispatcherConfig, result: _DispatcherRunResult, output: ReportOutput
) -> None:
    final_dict = _report_to_dict(result.report)
    if result.pre_integration_report is not None:
        final_dict["pre_integration_cycle"] = _report_to_dict(
            result.pre_integration_report
        )
    if result.scheduling_deferred_reason is not None:
        final_dict["scheduling_deferred_reason"] = result.scheduling_deferred_reason
    final_dict["post_cycle_results"] = [
        phase.to_dict() for phase in result.post_cycle_results
    ]
    final_dict["parent_integration"] = build_parent_integration(
        repository_id=observe_repository_id(Path.cwd(), config.resolved_forge),
        parent_issue=config.parent_issue_number,
        observed_at=_utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        apply=config.apply,
        integrator_report=result.integrator_run_report,
    )
    output.save(final_dict)


def _is_state_lock_contention(exc: BaseException) -> bool:
    if isinstance(exc.__cause__, FileLockContentionError):
        return True
    err_msg = str(exc)
    return isinstance(exc, RuntimeError) and (
        "holding the lock" in err_msg or "is currently held" in err_msg
    )


def _failed_cycle(
    config: DispatcherConfig, output: ReportOutput, exc: Exception
) -> CycleExecutionOutcome:
    remote_lock_error = str(exc) if isinstance(exc, DispatchLockError) else None
    lock_contended = _is_state_lock_contention(exc) or remote_lock_error is not None
    summary = record_failed_cycle_evidence(
        config, output, exc, lock_contended=lock_contended
    )
    return CycleExecutionOutcome(
        2 if lock_contended else 1,
        auth_error=isinstance(exc, ForgeAuthError),
        error_message=summary,
        lock_contended=lock_contended,
        remote_lock_error=remote_lock_error,
    )


def _dispatcher_run_kwargs(
    lock_session: DispatchLockSession | None,
    skip_auth_check: bool,
    prev_cycle_idle: bool,
    runtime: DispatcherRuntime | None = None,
) -> dict[str, Any]:
    pairs = (
        ("lock_session", lock_session),
        ("skip_auth_check", skip_auth_check or None),
        ("prev_cycle_idle", prev_cycle_idle or None),
        ("runtime", runtime),
    )
    return {k: v for k, v in pairs if v is not None}


def _try_save_cycle_report(
    config: DispatcherConfig,
    result: _DispatcherRunResult,
    output: ReportOutput,
    code: int,
) -> tuple[Path | None, str | None, int]:
    try:
        with progress_phase(config.progress, "report_save"):
            _save_cycle_report(config, result, output)
        config.progress.emit(
            "report", "completed", reason=f"report saved: {output.path}"
        )
        return output.path, None, code
    except Exception as exc:  # noqa: BLE001 - boundary: normalize phase, execution, and report callback failures into existing status/exit results
        safe_stderr(f"report save failed: {output.path}: {exc}")
        return None, str(exc), 1


def _execute_and_save_with_outcome(
    config: DispatcherConfig,
    output: ReportOutput,
    *,
    lock_session: DispatchLockSession | None = None,
    skip_auth_check: bool = False,
    prev_cycle_idle: bool = False,
    runtime: DispatcherRuntime | None = None,
) -> CycleExecutionOutcome:
    run_kwargs = _dispatcher_run_kwargs(
        lock_session, skip_auth_check, prev_cycle_idle, runtime
    )
    try:
        result = _run_dispatcher(config, **run_kwargs)
    except Exception as exc:  # noqa: BLE001 - preserve auth errors and normalize other cycle failures
        return _failed_cycle(config, output, exc)
    code = _post_cycle_exit_code(
        result.post_cycle_results, lock_contended=result.lock_contended
    )
    saved_path, error_message, code = _try_save_cycle_report(
        config, result, output, code
    )
    try:
        _emit_dispatcher_report(result)
    except Exception as exc:  # noqa: BLE001 - boundary: normalize phase, execution, and report callback failures into existing status/exit results
        safe_stderr(f"Warning: summary unavailable: {exc}")
    config.progress.emit(
        "execution", "completed" if code == 0 else "failed", reason=f"exit_code={code}"
    )
    lock_contended_only = (
        result.lock_contended
        and error_message is None
        and _post_cycle_exit_code(result.post_cycle_results, lock_contended=False) == 0
    )
    return CycleExecutionOutcome(
        code,
        result,
        result.auth_error,
        saved_path,
        error_message,
        lock_contended=lock_contended_only,
    )


if __name__ == "__main__":
    raise SystemExit(main())
