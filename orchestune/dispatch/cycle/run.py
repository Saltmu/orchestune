"""1サイクル分のディスパッチオーケストレーション本体。

各フェーズの実処理は対応するフェーズコーディネーターモジュール
(`dispatch_cycle_context`/`dispatch_phase_reconciliation`/`dispatch_phase_gc`/
`dispatch_phase_scheduling`/`dispatch_phase_rebase`)に委譲し、
`run_dispatch_cycle`自体はそれらを決まった順序で呼び出すパイプライン制御に
特化する（#477）。
"""

from __future__ import annotations

import dataclasses
import sys
import time as time
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from orchestune.consistency.invariants.status import (
    BLOCKED_WITH_RESOLVED_DEPENDENCIES,
    PRIMARY_STATUS_CONFLICT,
    primary_status_labels,
)
from orchestune.consistency.supervisor import ConsistencyCycleReport
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.actions import CycleActionAdapter
from orchestune.dispatch.cycle.consistency_adapters import (
    _ConsistencyRuntime,
    _finish_consistency_runtime,
    _recovery_requeued,
    _RepairCycleState,
    _run_recovery_bookkeeping_boundary,
    _run_status_initialization_boundary,
    _run_status_repair_boundary,
)
from orchestune.dispatch.cycle.consistency_adapters import (
    _ContextRepairExecutor as _ContextRepairExecutor,
)
from orchestune.dispatch.cycle.consistency_adapters import (
    _DispatchConsistencyAdapter as _DispatchConsistencyAdapter,
)
from orchestune.dispatch.cycle.consistency_adapters import (
    _DispatchRepairExecutor as _DispatchRepairExecutor,
)
from orchestune.dispatch.cycle.consistency_adapters import (
    _merge_consistency_reports as _merge_consistency_reports,
)
from orchestune.dispatch.cycle.consistency_adapters import (
    _repository_id as _repository_id,
)
from orchestune.dispatch.cycle.consistency_adapters import (
    _SharedObservationAdapter as _SharedObservationAdapter,
)
from orchestune.dispatch.cycle.consistency_adapters import (
    _start_consistency_runtime as _start_consistency_runtime_impl,
)
from orchestune.dispatch.cycle.consistency_adapters import (
    _status_repair_commands as _status_repair_commands,
)
from orchestune.dispatch.cycle.context import (
    _build_cycle_context,
    _build_task_mappings,
    _fetch_issues,
    discard_reclaim_counts_for_closed_issues,
)
from orchestune.dispatch.cycle.events import (
    CompletionEvent,
    DeviationEvent,
    ForgeFailureCompletion,
    PriorMergeEvidenceCompletion,
    PromotionEvent,
    WorktreeCompletionHold,
)
from orchestune.dispatch.cycle.execution import (
    CycleStage,
    execute_cycle,
    execute_pipeline,
)
from orchestune.dispatch.cycle.execution_contracts import CycleExecutionDependencies
from orchestune.dispatch.cycle.report import (
    CycleReport,
    PreIntegrationSnapshot,
)
from orchestune.dispatch.cycle.report import (
    append_event_log as append_event_log,
)
from orchestune.dispatch.cycle.report import (
    build_event_log_entry as build_event_log_entry,
)
from orchestune.dispatch.cycle.state_changes import (
    _event_changes as _event_changes,
)
from orchestune.dispatch.cycle.state_changes import (
    _lock_state_changes as _lock_state_changes,
)
from orchestune.dispatch.cycle.state_changes import (
    _pipeline_state_changes as _pipeline_state_changes,
)
from orchestune.dispatch.cycle.state_changes import (
    _scheduling_state_changes as _scheduling_state_changes,
)
from orchestune.dispatch.phase.rebase import (
    ensure_parent_branch_ready,
)
from orchestune.dispatch.phase.scheduling import (
    run_scheduling_phase as run_scheduling_phase,
)
from orchestune.dispatch.prior_parent_merge import reconcile_prior_parent_merges
from orchestune.dispatch.reporting.progress import progress_phase
from orchestune.dispatch.reporting.promotion import deliver_cycle_promotion_reports
from orchestune.dispatch.rules import CycleContext
from orchestune.dispatch.status_repair import reconcile_status_repair_intents
from orchestune.infra.process_utils import run_state_lock as run_state_lock
from orchestune.ledger.completion_reservations import (
    completion_mutation_blocked as completion_mutation_blocked,
)
from orchestune.ledger.run_state import load_run_state as load_run_state
from orchestune.pr_link_notice import (
    notice_expected_bases,
    notify_open_pr_links,
)

if TYPE_CHECKING:
    from orchestune.dispatch.cycle.context import IssuesByStatus
    from orchestune.dispatch.phase.scheduling import SchedulingPhaseResult
    from orchestune.dispatch.prior_parent_merge import PriorParentMergeReconciliation
    from orchestune.ledger.run_state import RunState
    from orchestune.lock_contracts import ExternalLockScanResult

__all__ = ["CycleReport", "run_dispatch_cycle", "run_pre_integration_cycle"]


def _start_consistency_runtime(
    config: DispatcherConfig,
    run_state: RunState,
    issues: IssuesByStatus,
    ctx: CycleContext,
) -> _ConsistencyRuntime | None:
    return _start_consistency_runtime_impl(
        config,
        run_state,
        issues,
        ctx,
        fetch_issues=_fetch_issues,
    )


def _prepare_cycle_issues(
    run_state: RunState, config: DispatcherConfig, _now: float
) -> IssuesByStatus:
    with progress_phase(config.progress, "parent_branch"):
        ensure_parent_branch_ready(config)
    with progress_phase(config.progress, "issues_fetch"):
        issues = _fetch_issues(config)
    # #512: 完了・クローズ済みIssueの回収回数を台帳から落とす。親Issueでの
    # 絞り込み前の一覧で判定し、他の親配下のIssueも取り漏らさないようにする。
    discard_reclaim_counts_for_closed_issues(run_state, issues, config)
    return issues


def _notify_pr_links(ctx: CycleContext, config: DispatcherConfig) -> None:
    """#676: 親ブランチ宛てPRを、対象Issue側へコメントで相互リンクする。

    GitHubは既定ブランチ以外を対象とするPRをIssueの「Development」欄へ
    自動リンクしないため、ディスパッチャーが検知した時点で補完する。
    通知はベストエフォートで、失敗してもサイクルを止めない。
    """
    if not config.apply:
        return
    events = notify_open_pr_links(
        config.resolved_forge,
        ctx.pull_requests(),
        notice_expected_bases(ctx.tasks()),
    )
    for event in events:
        print(
            f"Linked PR #{event['pr_number']} to issue #{event['issue_number']} "
            "with a notice comment.",
            file=sys.stderr,
        )


def _run_pre_scheduling_reconciliation(
    *,
    ctx: CycleContext,
    issues: IssuesByStatus,
    run_state: RunState,
    config: DispatcherConfig,
    repair_cycle: _RepairCycleState,
) -> tuple[list[PromotionEvent], ExternalLockScanResult]:
    boundary_events = _run_status_repair_boundary(
        "status-blocked-promotion",
        BLOCKED_WITH_RESOLVED_DEPENDENCIES,
        issues=issues,
        run_state=run_state,
        ctx=ctx,
        config=config,
        cycle_state=repair_cycle,
        fetch_issues=_fetch_issues,
    )
    promotion_events = deliver_cycle_promotion_reports(ctx, config)
    reported = {event.issue_number for event in promotion_events}
    promotion_events.extend(
        e for e in boundary_events if e.issue_number not in reported
    )
    promotion_events.extend(ctx.reconcile_recovery())
    lock_result = ctx.scan_external_locks()
    conflicting_issue_numbers = frozenset(
        issue.number
        for issue in (*issues.all(), *getattr(issues, "discovered", ()))
        if len(primary_status_labels(issue.labels)) > 1
    )
    _run_status_repair_boundary(
        "status-primary-reconciliation",
        PRIMARY_STATUS_CONFLICT,
        issues=issues,
        run_state=run_state,
        ctx=ctx,
        config=config,
        cycle_state=repair_cycle,
        fetch_issues=_fetch_issues,
    )
    repair_cycle.status_initializations = _run_status_initialization_boundary(
        issues=issues,
        run_state=run_state,
        ctx=ctx,
        config=config,
        cycle_state=repair_cycle,
        conflicting_issue_numbers=conflicting_issue_numbers,
        fetch_issues=_fetch_issues,
    )
    return promotion_events, lock_result


def _pipeline_report(
    scheduling: SchedulingPhaseResult,
    lock_result: ExternalLockScanResult,
    *,
    deviation_events: list[DeviationEvent],
    completion_events: list[CompletionEvent],
    promotion_events: list[PromotionEvent],
    applied: bool,
) -> CycleReport:
    return CycleReport(
        selected=scheduling.selected,
        quota_slots_available=scheduling.quota_slots_available,
        lock_changes={
            "to_lock": lock_result.to_lock,
            "to_unlock": lock_result.to_unlock,
        },
        deviation_events=deviation_events,
        completion_events=completion_events,
        promotion_events=promotion_events,
        applied=applied,
        scheduling_decisions=scheduling.decisions,
        execution_selections=scheduling.execution_selections,
        skips=scheduling.skips,
        external_lock_conflicts={
            issue_number: [dataclasses.asdict(c) for c in conflicts]
            for issue_number, conflicts in lock_result.conflicts.items()
        },
        forge_warnings=[
            event
            for event in completion_events
            if isinstance(event, ForgeFailureCompletion | WorktreeCompletionHold)
            and event.action == "completion_skipped_forge_error"
        ],
    )


def _run_gc_reclaim_phase(
    ctx: CycleContext,
    config: DispatcherConfig,
    completion_events: list[CompletionEvent],
    repair_cycle: _RepairCycleState,
) -> list[CompletionEvent]:
    gc_result = ctx.run_gc(tuple(completion_events))
    repair_cycle.add_report(gc_result.consistency)
    return list(gc_result.completion_events)


def _execute_cycle_pipeline(
    ctx: CycleContext,
    issues: IssuesByStatus,
    run_state: RunState,
    config: DispatcherConfig,
    now: float,
    repair_cycle: _RepairCycleState,
    prior_parent_merge_events: tuple[PriorMergeEvidenceCompletion, ...] = (),
    stage: CycleStage = CycleStage.FULL,
) -> CycleReport:
    return execute_pipeline(
        _build_execution_dependencies(),
        ctx,
        issues,
        run_state,
        config,
        now,
        repair_cycle,
        prior_parent_merge_events,
        stage=stage,
    )


def _prepare_cycle_context(
    run_state: RunState, config: DispatcherConfig, now: float
) -> tuple[
    IssuesByStatus, CycleContext, ConsistencyCycleReport, PriorParentMergeReconciliation
]:
    """Issue取得・status intent整合・recovery・先行マージ整合を経てContextを構築する。"""
    issues = _prepare_cycle_issues(run_state, config, now)
    with progress_phase(config.progress, "status_intents"):
        reconcile_status_repair_intents(config, now=datetime.fromtimestamp(now, UTC))
    with progress_phase(config.progress, "recovery"):
        recovery_report = _run_recovery_bookkeeping_boundary(run_state, config, now=now)
    if _recovery_requeued(recovery_report):
        issues = _fetch_issues(config)
    tasks_by_issue, _, _ = _build_task_mappings(issues.all())
    with progress_phase(config.progress, "prior_parent_merges"):
        prior_merges = reconcile_prior_parent_merges(
            config.resolved_forge,
            tasks_by_issue,
            apply=config.apply,
            issues_by_number={issue.number: issue for issue in issues.all()},
            active_issue_numbers=frozenset(
                active.core.issue_number
                for active in run_state.active_worktrees.values()
            ),
        )
    open_prs = config.resolved_forge.list_open_prs(paginate_files=True)
    with progress_phase(config.progress, "context_build"):
        actions = CycleActionAdapter(run_state, config, now)
        ctx = _build_cycle_context(
            issues,
            run_state,
            config,
            prior_parent_merge_hold_issue_numbers=prior_merges.held_issue_numbers,
            prior_parent_merge_completed_issue_numbers=prior_merges.completed_issue_numbers,
            prior_parent_merge_repair_attempted_issue_numbers=(
                prior_merges.repair_attempted_issue_numbers
            ),
            actions=actions,
            preloaded_prs=open_prs,
        )
        actions.bind_context(ctx)
    return issues, ctx, recovery_report, prior_merges


DISPATCH_STATE_LOCK_WAIT_SECONDS = 5.0


def _acquire_dispatch_state_lock(lock_path: Path) -> AbstractContextManager[None]:
    return run_state_lock(lock_path, timeout=DISPATCH_STATE_LOCK_WAIT_SECONDS)


def _build_execution_dependencies() -> (
    CycleExecutionDependencies[_ConsistencyRuntime | None, _RepairCycleState]
):
    """Bind cycle callbacks at invocation time so test patches remain effective."""
    return CycleExecutionDependencies(
        load_state=load_run_state,
        now=time.time,
        state_lock=_acquire_dispatch_state_lock,
        prepare_context=_prepare_cycle_context,
        start_consistency=_start_consistency_runtime,
        new_repair_state=_RepairCycleState,
        run_pipeline=_execute_cycle_pipeline,
        finish_consistency=_finish_consistency_runtime,
        notify_pr_links=_notify_pr_links,
        run_gc=_run_gc_reclaim_phase,
        reconcile_before_scheduling=_run_pre_scheduling_reconciliation,
        schedule=run_scheduling_phase,
        build_report=_pipeline_report,
        build_event_log=build_event_log_entry,
        append_event_log=append_event_log,
        reuse_context=_reuse_cycle_context,
    )


def _reuse_cycle_context(
    run_state: RunState,
    config: DispatcherConfig,
    now: float,
    snapshot: PreIntegrationSnapshot,
) -> tuple[IssuesByStatus, CycleContext]:
    actions = CycleActionAdapter(run_state, config, now)
    ctx = _build_cycle_context(
        snapshot.issues,
        run_state,
        config,
        prior_parent_merge_hold_issue_numbers=snapshot.held_issue_numbers,
        prior_parent_merge_completed_issue_numbers=snapshot.completed_issue_numbers,
        prior_parent_merge_repair_attempted_issue_numbers=snapshot.repair_attempted_issue_numbers,
        actions=actions,
        preloaded_prs=snapshot.open_prs,
    )
    actions.bind_context(ctx)
    return snapshot.issues, ctx


def run_dispatch_cycle(
    config: DispatcherConfig,
    *,
    pre_integration_snapshot: PreIntegrationSnapshot | None = None,
    integrator_retries: list[dict[str, object]] | tuple[dict[str, object], ...] = (),
) -> CycleReport:
    return execute_cycle(
        _build_execution_dependencies(),
        config,
        stage=CycleStage.FULL,
        pre_integration_snapshot=pre_integration_snapshot,
        integrator_retries=integrator_retries,
    )


def run_pre_integration_cycle(config: DispatcherConfig) -> CycleReport:
    return execute_cycle(
        _build_execution_dependencies(), config, stage=CycleStage.PRE_INTEGRATION
    )
