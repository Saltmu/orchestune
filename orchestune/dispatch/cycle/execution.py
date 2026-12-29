"""Cycle orchestration with observable phase boundaries."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from dataclasses import replace
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.events import (
    ActiveReservationHold,
    InteractiveExcludedCompletion,
)
from orchestune.dispatch.cycle.execution_contracts import (
    CycleExecutionDependencies,
    RepairCycleAccumulator,
)
from orchestune.dispatch.cycle.report import CycleReport, PreIntegrationSnapshot
from orchestune.dispatch.phase.scheduling import SchedulingPhaseResult
from orchestune.dispatch.rebase import (
    AutoRebaseOutcome,
    PendingAutoRebase,
    collect_deferred_auto_rebases,
    commit_auto_rebase_outcome,
    execute_auto_rebase_unlocked,
    stop_orphan_rebased_process,
)
from orchestune.dispatch.reporting.progress import progress_phase
from orchestune.dispatch.reporting.promotion import confirm_promotion_reports
from orchestune.dispatch.timings import (
    CycleTimingCollector,
    TimingProgress,
    timing_snapshot,
)
from orchestune.infra.command_metrics import command_observer_scope
from orchestune.lock_contracts import ExternalLockScanResult

logger = logging.getLogger(__name__)


class CycleStage(str, Enum):
    FULL = "full"
    PRE_INTEGRATION = "pre_integration"


if TYPE_CHECKING:
    from orchestune.dispatch.cycle.context import IssuesByStatus
    from orchestune.dispatch.cycle.events import PriorMergeEvidenceCompletion
    from orchestune.dispatch.rules import CycleContext
    from orchestune.ledger.run_state import RunState


RuntimeT = TypeVar("RuntimeT")
RepairT = TypeVar("RepairT", bound=RepairCycleAccumulator)


def _build_pre_integration_report(
    dependencies: CycleExecutionDependencies[RuntimeT, RepairT],
    config: DispatcherConfig,
    active_deviation_events: list[Any],
    completion_events: list[Any],
) -> CycleReport:
    lock_result = ExternalLockScanResult(to_lock=[], to_unlock=[], conflicts={})
    scheduling = SchedulingPhaseResult(
        selected=[],
        quota_slots_available=0,
        decisions=[],
        execution_selections={},
        skips=[],
    )
    report = dependencies.build_report(
        scheduling,
        lock_result,
        deviation_events=active_deviation_events,
        completion_events=completion_events,
        promotion_events=[],
        applied=config.apply,
    )
    report.stage = "pre_integration"
    report.scheduling_deferred_reason = "pre_integration_stage"
    return report


def _execute_scheduling_pipeline(
    dependencies: CycleExecutionDependencies[RuntimeT, RepairT],
    ctx: CycleContext,
    issues: IssuesByStatus,
    run_state: RunState,
    config: DispatcherConfig,
    repair_cycle: RepairT,
    active_deviation_events: list[Any],
    completion_events: list[Any],
) -> CycleReport:
    sink = config.progress
    with progress_phase(sink, "reconciliation_external_locks"):
        promotion_events, lock_result = dependencies.reconcile_before_scheduling(
            ctx=ctx,
            issues=issues,
            run_state=run_state,
            config=config,
            repair_cycle=repair_cycle,
        )
    with progress_phase(sink, "scheduling"):
        scheduling = dependencies.schedule(ctx, lock_result, active_deviation_events)
    report = dependencies.build_report(
        scheduling,
        lock_result,
        deviation_events=active_deviation_events,
        completion_events=completion_events,
        promotion_events=promotion_events,
        applied=config.apply,
    )
    report.status_initializations = list(
        getattr(repair_cycle, "status_initializations", ())
    )
    report.stage = "scheduling"
    return report


def execute_pipeline(
    dependencies: CycleExecutionDependencies[RuntimeT, RepairT],
    ctx: CycleContext,
    issues: IssuesByStatus,
    run_state: RunState,
    config: DispatcherConfig,
    now: float,
    repair_cycle: RepairT,
    prior_events: tuple[PriorMergeEvidenceCompletion, ...] = (),
    stage: CycleStage = CycleStage.FULL,
) -> CycleReport:
    sink = config.progress
    with progress_phase(sink, "active_worktrees"):
        active = ctx.process_active_worktrees()
        completion_events = [*prior_events, *active.completion_events]
        dependencies.notify_pr_links(ctx, config)
    with progress_phase(sink, "gc_reclaim"):
        completion_events = dependencies.run_gc(
            ctx, config, completion_events, repair_cycle
        )
    active_deviations = list(active.deviation_events)
    if stage == CycleStage.PRE_INTEGRATION:
        return _build_pre_integration_report(
            dependencies, config, active_deviations, completion_events
        )
    return _execute_scheduling_pipeline(
        dependencies,
        ctx,
        issues,
        run_state,
        config,
        repair_cycle,
        active_deviations,
        completion_events,
    )


def _run_state_fingerprint(
    run_state: RunState,
) -> tuple[tuple[str, int, str | None, str | None], ...]:
    return tuple(
        (
            key,
            wt.core.issue_number,
            wt.claim.claim_stage,
            wt.launch.launch_phase,
        )
        for key, wt in sorted(run_state.active_worktrees.items())
    )


def _can_reuse_pre_integration_snapshot(
    run_state: RunState,
    snapshot: PreIntegrationSnapshot | None,
    dependencies: CycleExecutionDependencies[RuntimeT, RepairT],
    stage: CycleStage,
) -> bool:
    return (
        stage == CycleStage.FULL
        and snapshot is not None
        and dependencies.reuse_context is not None
        and _run_state_fingerprint(run_state) == snapshot.active_worktree_fingerprint
    )


def _execute_reused_scheduling_cycle(
    dependencies: CycleExecutionDependencies[RuntimeT, RepairT],
    run_state: RunState,
    config: DispatcherConfig,
    now: float,
    snapshot: PreIntegrationSnapshot,
) -> tuple[CycleReport, CycleContext, RuntimeT, RepairT]:
    assert dependencies.reuse_context is not None
    sink = config.progress
    sink.emit("prepare_context", "skipped", reason="pre_integration_reused")
    issues, ctx = dependencies.reuse_context(run_state, config, now, snapshot)
    with progress_phase(sink, "consistency"):
        runtime = dependencies.start_consistency(config, run_state, issues, ctx)
    repair_cycle = dependencies.new_repair_state()
    report = _execute_scheduling_pipeline(
        dependencies,
        ctx,
        issues,
        run_state,
        config,
        repair_cycle,
        list(snapshot.active_deviation_events),
        list(snapshot.completion_events),
    )
    report.discovered_children = getattr(issues, "discovered", None) or None
    return report, ctx, runtime, repair_cycle


def _has_mutating_events(events: Sequence[object]) -> bool:
    return any(
        not isinstance(event, InteractiveExcludedCompletion | ActiveReservationHold)
        for event in events
    )


def _maybe_attach_pre_integration_snapshot(
    report: CycleReport,
    stage: CycleStage,
    issues: IssuesByStatus,
    ctx: CycleContext,
    run_state: RunState,
    prior_merges: Any,
) -> None:
    if (
        stage != CycleStage.PRE_INTEGRATION
        or _has_mutating_events(report.completion_events)
        or _has_mutating_events(prior_merges.events)
    ):
        return
    report.pre_integration_snapshot = PreIntegrationSnapshot(
        issues=issues,
        open_prs=tuple(ctx.pull_requests()),
        active_worktree_fingerprint=_run_state_fingerprint(run_state),
        active_deviation_events=tuple(report.deviation_events),
        completion_events=tuple(report.completion_events),
        held_issue_numbers=prior_merges.held_issue_numbers,
        completed_issue_numbers=prior_merges.completed_issue_numbers,
        repair_attempted_issue_numbers=prior_merges.repair_attempted_issue_numbers,
    )


def execute_locked_cycle(
    dependencies: CycleExecutionDependencies[RuntimeT, RepairT],
    config: DispatcherConfig,
    collector: CycleTimingCollector | None = None,
    stage: CycleStage = CycleStage.FULL,
    pre_integration_snapshot: PreIntegrationSnapshot | None = None,
    *,
    integrator_retries: Sequence[dict[str, object]] = (),
) -> CycleReport:
    sink = config.progress
    with progress_phase(sink, "state_load"):
        run_state = dependencies.load_state(config.run_state_path)
        now = dependencies.now()
    if _can_reuse_pre_integration_snapshot(
        run_state, pre_integration_snapshot, dependencies, stage
    ):
        assert pre_integration_snapshot is not None
        report, ctx, runtime, repair_cycle = _execute_reused_scheduling_cycle(
            dependencies, run_state, config, now, pre_integration_snapshot
        )
    else:
        issues, ctx, recovery_report, prior_merges = dependencies.prepare_context(
            run_state, config, now
        )
        with progress_phase(sink, "consistency"):
            runtime = dependencies.start_consistency(config, run_state, issues, ctx)
        repair_cycle = dependencies.new_repair_state()
        repair_cycle.add_report(recovery_report)
        report = dependencies.run_pipeline(
            ctx,
            issues,
            run_state,
            config,
            now,
            repair_cycle,
            prior_merges.events,
            stage=stage,
        )
        report.discovered_children = getattr(issues, "discovered", None) or None
        _maybe_attach_pre_integration_snapshot(
            report, stage, issues, ctx, run_state, prior_merges
        )
    with progress_phase(sink, "consistency_postprocessing"):
        dependencies.finish_consistency(runtime, report, ctx, now, config, repair_cycle)
    report.outcome_cache = getattr(ctx, "cache", None)
    report.parent_issue = config.parent_issue_number
    if integrator_retries:
        report.integrator_retries = list(integrator_retries)
    record_cycle_events(dependencies, report, now, config, collector)
    return report


def record_cycle_events(
    dependencies: CycleExecutionDependencies[RuntimeT, RepairT],
    report: CycleReport,
    now: float,
    config: DispatcherConfig,
    collector: CycleTimingCollector | None = None,
) -> None:
    """Append the cycle to the confirmed event log, then settle promotion reports.

    The unreported promotion records are consumed only after the append
    succeeded; an interrupted cycle is re-delivered (#1296).
    """
    sink = config.progress
    if not config.apply:
        sink.emit("events_record", "skipped", reason="dry_run")
        return
    with progress_phase(sink, "events_record"):
        entry = dependencies.build_event_log(report, now)
        entry["timings"] = timing_snapshot(collector)
        dependencies.append_event_log(entry, config.events_log_path)
        if report.stage != CycleStage.PRE_INTEGRATION:
            confirm_promotion_reports(config, report.promotion_events)


_REBASE_COMMIT_LOCK_RETRIES = 5
_REBASE_COMMIT_RETRY_DELAY_SECONDS = 0.2


def _commit_deferred_rebase_with_retry(
    dependencies: CycleExecutionDependencies[RuntimeT, RepairT],
    lock_path: Path,
    config: DispatcherConfig,
    pending: PendingAutoRebase,
    outcome: AutoRebaseOutcome,
) -> None:
    for attempt in range(1, _REBASE_COMMIT_LOCK_RETRIES + 1):
        try:
            with dependencies.state_lock(lock_path):
                latest_state = dependencies.load_state(config.run_state_path)
                commit_auto_rebase_outcome(latest_state, pending, outcome)
            return
        except (RuntimeError, TimeoutError, OSError) as error:
            if attempt < _REBASE_COMMIT_LOCK_RETRIES:
                logger.warning(
                    "Retrying state lock for auto-rebase commit #%s (attempt %s/%s): %s",
                    pending.issue_number,
                    attempt,
                    _REBASE_COMMIT_LOCK_RETRIES,
                    error,
                )
                time.sleep(_REBASE_COMMIT_RETRY_DELAY_SECONDS * attempt)
                continue
            logger.warning(
                "Failed to reacquire state lock for auto-rebase commit #%s after %s attempts: %s",
                pending.issue_number,
                _REBASE_COMMIT_LOCK_RETRIES,
                error,
            )
            stop_orphan_rebased_process(outcome)


def _run_deferred_auto_rebases(
    dependencies: CycleExecutionDependencies[RuntimeT, RepairT],
    lock_path: Path,
    config: DispatcherConfig,
    pending_rebases: Sequence[PendingAutoRebase],
) -> None:
    for pending in pending_rebases:
        try:
            outcome = execute_auto_rebase_unlocked(pending)
        except Exception as error:  # noqa: BLE001 - boundary: isolate per-task unlocked rebase failure from other tasks
            logger.warning(
                "Unexpected auto-rebase error for #%s: %s",
                pending.issue_number,
                error,
            )
            outcome = AutoRebaseOutcome(succeeded=False, error=error)
        _commit_deferred_rebase_with_retry(
            dependencies, lock_path, config, pending, outcome
        )


def execute_cycle(
    dependencies: CycleExecutionDependencies[RuntimeT, RepairT],
    config: DispatcherConfig,
    stage: CycleStage = CycleStage.FULL,
    *,
    pre_integration_snapshot: PreIntegrationSnapshot | None = None,
    readonly_prefetch: Callable[[], Any] | None = None,
    integrator_retries: Sequence[dict[str, object]] = (),
) -> CycleReport:
    collector = None
    try:
        candidate = CycleTimingCollector()
        config = replace(config, progress=TimingProgress(config.progress, candidate))
        collector = candidate
    except Exception as error:  # noqa: BLE001 - boundary: optional timing instrumentation must not prevent cycle execution
        logger.warning("swallowed broad exception: %s", error)
    sink = config.progress
    phase_name = (
        "pre_integration_cycle" if stage == CycleStage.PRE_INTEGRATION else "cycle"
    )
    with command_observer_scope(collector), progress_phase(sink, phase_name):
        lock_path = Path(config.run_state_path).with_suffix(".lock")
        prefetch = readonly_prefetch or getattr(dependencies, "prefetch_readonly", None)
        if pre_integration_snapshot is None and callable(prefetch):
            with progress_phase(sink, "readonly_prefetch"):
                prefetch()
        pending_rebases: list[PendingAutoRebase] = []
        try:
            with collect_deferred_auto_rebases() as collected:
                pending_rebases = collected
                with ExitStack() as stack:
                    with progress_phase(sink, "state_lock"):
                        stack.enter_context(dependencies.state_lock(lock_path))
                    report = execute_locked_cycle(
                        dependencies,
                        config,
                        collector,
                        stage=stage,
                        pre_integration_snapshot=pre_integration_snapshot,
                        integrator_retries=integrator_retries,
                    )
        finally:
            if pending_rebases:
                with progress_phase(sink, "deferred_auto_rebase"):
                    _run_deferred_auto_rebases(
                        dependencies, lock_path, config, pending_rebases
                    )
        return report
