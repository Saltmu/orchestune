"""`CycleActions` portのL3実装。

一つのdispatch cycleにつき一つのadapterが`RunState`を所有し、一つの
`CycleContext`へ一度だけ束縛される。束縛前のport利用と二度目の束縛は
`ValueError`にして、全phaseが同じ状態境界を使うことを保証する。
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from orchestune.claim.contracts import ClaimOutcome, ClaimRequest
from orchestune.claim.preflight import ClaimBaseResolutionView
from orchestune.claim.service import claim_task
from orchestune.consistency.models import RepairCommand, RepairResult, RepairStatus
from orchestune.consistency.repairs.execution import (
    COMMAND_BOOKKEEPING,
    COMMAND_RECLAIM,
    COMMAND_REQUEUE,
)
from orchestune.dag.models import SubTask
from orchestune.dependencies.assessment import DependencyAssessment
from orchestune.dependencies.policy import DependencyPolicyView
from orchestune.dispatch.actor_verification import (
    _apply_actor_verification,
    _decide_actor_verification,
    format_actor_unverified_detail,
)
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.conflicts import build_task_conflict_graph
from orchestune.dispatch.critical_path import pending_tasks
from orchestune.dispatch.cycle.action_contracts import (
    ActivePhaseResult,
    GcPhaseResult,
    LaunchTasksResult,
    StackBase,
)
from orchestune.dispatch.cycle.context import (
    _build_task_mappings,
    _dispatch_not_needed_review,
    _fetch_issues,
    _open_unlabeled_native_children,
)
from orchestune.dispatch.cycle.context_state import RecordStatus
from orchestune.dispatch.cycle.events import (
    ActiveReservationHold,
    CompletionEvent,
    DeviationEvent,
    PromotionEvent,
)
from orchestune.dispatch.cycle.records import _on_status_transition_verified
from orchestune.dispatch.escalation import _rule_changes_requested
from orchestune.dispatch.execution_repair import DispatchRepairExecutorAdapter
from orchestune.dispatch.filters import _filter_candidates_for_forced_serial
from orchestune.dispatch.gc.policies import process_completion_policies
from orchestune.dispatch.gc.rule_chain import (
    _rule_completed,
    _rule_not_needed,
    _rule_stale_entry_hold,
)
from orchestune.dispatch.gc.unclaimed import unclaimed_completion_events
from orchestune.dispatch.launch.service import (
    LaunchContext,
    _apply_duplicate_skip,
    _decide_duplicate_candidates,
    _launch_selected_tasks,
)
from orchestune.dispatch.locks import ExternalLockScanResult
from orchestune.dispatch.phase.gc import build_gc_reclaim_handler, run_gc_phase
from orchestune.dispatch.phase.rebase import _sync_external_locks
from orchestune.dispatch.rebase import (
    _rule_auto_rebase,
    _rule_footprint_deviation,
)
from orchestune.dispatch.reconciliation import (
    _handle_base_branch_red_recovery,
    _handle_blocked_recompute_recovery,
)
from orchestune.dispatch.recovery.service import (
    RecoveryBookkeepingAdapter,
    execute_bookkeeping_repair_command,
    execute_recovery_requeue_command,
)
from orchestune.dispatch.reporting.summary import (
    REASON_ACTOR_UNVERIFIED,
    REASON_DUPLICATE_PR,
    REASON_EARLY_DEATH_BACKOFF,
    REASON_FORCED_SERIAL,
    REASON_REVIEW_TIMEOUT_BACKOFF,
    REASON_USAGE_LIMIT_BACKOFF,
    REASON_USAGE_LIMIT_COOLDOWN,
)
from orchestune.dispatch.rules import (
    CycleContext,
    RuleChain,
    _ActiveWorktreeAggregates,
    _RuleExecutionContext,
)
from orchestune.dispatch.scoring import (
    SCHEDULING_MODE_CRITICAL_PATH,
    SchedulingDecision,
    SchedulingResult,
    ScoreComponents,
    select_tasks_with_decisions,
)
from orchestune.dispatch.status_repair import execute_status_repair_command
from orchestune.issue_parsing import parse_task_from_issue
from orchestune.labels import StatusLabel
from orchestune.ledger.active_lifecycle import has_completion_reservation
from orchestune.ledger.completion_reservations import (
    completion_handoff_matches_active,
    completion_mutation_blocked_fresh,
)
from orchestune.ledger.run_state import (
    ActiveWorktree,
    RunState,
    save_run_state,
    usage_limit_wait,
)
from orchestune.models import IssueRecord
from orchestune.task_metadata import TaskMetadata


@dataclass(frozen=True, slots=True)
class _IssueRecordsView:
    """`.all()`だけを要求する`reconciliation.py`のrecovery関数向けの最小shim。

    `queries.issue_records()`(初期Forge観測)をそのまま`.all()`として返す。
    `status:blocked-recompute`/`ci:base-branch-red`はForgeが直接管理する
    生ラベルであり、record反映後の実効ラベルではないため、初期観測で十分。
    """

    _records: tuple[IssueRecord, ...]

    def all(self) -> tuple[IssueRecord, ...]:
        return self._records


# active worktreeごとの判定順序。early chainはnot-neededとstale entryを先に
# 処理し、main chainは完了・レビュー差戻し・rebase・footprint逸脱を評価する。
# この順序は状態遷移の優先順位であるため変更しない。
_EARLY_ACTIVE_WORKTREE_RULES = RuleChain(
    rules=[
        _rule_not_needed,
        _rule_stale_entry_hold,
    ]
)

_MAIN_ACTIVE_WORKTREE_RULES = RuleChain(
    rules=[
        _rule_completed,
        _rule_changes_requested,
        _rule_auto_rebase,
        _rule_footprint_deviation,
    ]
)


def _run_active_worktree_rules(
    ctx: _RuleExecutionContext,
) -> tuple[list[CompletionEvent], list[DeviationEvent], bool]:
    """active worktreeを優先順位付きRuleChainで評価する。

    完了したentryは以後の判定を行わず、完了receiptはcontextのrecord/queryが
    所有する。戻り値はレポート用イベントだけであり、状態の正本ではない。
    """
    aggregates = _ActiveWorktreeAggregates()
    aggregates.completion_events.extend(
        process_completion_policies(ctx.run_state, ctx.config)
    )
    aggregates.completion_events.extend(unclaimed_completion_events(ctx.run_state))

    for key, active in list(ctx.run_state.active_worktrees.items()):
        if (
            has_completion_reservation(active)
            and not completion_handoff_matches_active(ctx.run_state, active)
        ) or completion_mutation_blocked_fresh(
            ctx.run_state, active.core.issue_number, ctx.config.run_state_path
        ):
            aggregates.completion_events.append(
                ActiveReservationHold(
                    issue_number=active.core.issue_number,
                    worktree_path=active.core.worktree_path,
                )
            )
            continue
        active_task = ctx.queries.task(active.core.issue_number)

        if _EARLY_ACTIVE_WORKTREE_RULES.run(ctx, key, active, active_task, aggregates):
            continue

        if active.launch.forced_serial:
            aggregates.any_forced_serial = True

        # _MAIN_ACTIVE_WORKTREE_RULESの末尾(_rule_footprint_deviation)は必ず
        # 非Noneかつterminalな結果を返すため、戻り値を見る必要はない。
        _MAIN_ACTIVE_WORKTREE_RULES.run(ctx, key, active, active_task, aggregates)

    return (
        aggregates.completion_events,
        aggregates.deviation_events,
        aggregates.any_forced_serial,
    )


_USAGE_LIMIT_REASONS = {
    "backoff": REASON_USAGE_LIMIT_BACKOFF,
    "cooldown": REASON_USAGE_LIMIT_COOLDOWN,
}


def _filter_retry_backoffs(
    candidates: tuple[TaskMetadata, ...],
    run_state: RunState,
    now: float,
    target_name: str | None = None,
) -> tuple[list[TaskMetadata], list[tuple[TaskMetadata, str]]]:
    eligible: list[TaskMetadata] = []
    excluded: list[tuple[TaskMetadata, str]] = []
    for task in candidates:
        record = run_state.task_reclaim_counts.get(task.issue_number)
        usage_limit = usage_limit_wait(run_state, task.issue_number, target_name, now)
        if record is not None and record.early_death_retry_at > now:
            excluded.append((task, REASON_EARLY_DEATH_BACKOFF))
        elif record is not None and record.review_timeout_retry_at > now:
            excluded.append((task, REASON_REVIEW_TIMEOUT_BACKOFF))
        elif usage_limit is not None:
            excluded.append((task, _USAGE_LIMIT_REASONS[usage_limit]))
        else:
            eligible.append(task)
    return eligible, excluded


def _filter_actor_permissions(
    candidates: list[TaskMetadata], config: DispatcherConfig
) -> tuple[list[TaskMetadata], list[tuple[TaskMetadata, str, str]]]:
    queued = [task for task in candidates if StatusLabel.QUEUED in task.status_labels]
    nonqueued = [
        task for task in candidates if StatusLabel.QUEUED not in task.status_labels
    ]
    decisions = _decide_actor_verification(queued, forge=config.resolved_forge)
    authorized = [*nonqueued, *_apply_actor_verification(decisions, config)]
    authorized_numbers = {task.issue_number for task in authorized}
    excluded = [
        (
            decision.task,
            REASON_ACTOR_UNVERIFIED,
            format_actor_unverified_detail(decision.actor, decision.permission),
        )
        for decision in decisions
        if decision.task.issue_number not in authorized_numbers
    ]
    return authorized, excluded


def _filter_duplicate_candidates(
    candidates: list[TaskMetadata],
    view: CycleContext,
    run_state: RunState,
    config: DispatcherConfig,
) -> tuple[list[TaskMetadata], list[tuple[TaskMetadata, str]]]:
    decisions = _decide_duplicate_candidates(
        candidates, view, run_state.completed_worktrees
    )
    survivors = _apply_duplicate_skip(decisions, config)
    survivor_numbers = {task.issue_number for task in survivors}
    excluded = [
        (decision.task, REASON_DUPLICATE_PR)
        for decision in decisions
        if decision.task.issue_number not in survivor_numbers
    ]
    return survivors, excluded


def _filter_forced_serial_candidates(
    candidates: list[TaskMetadata], run_state: RunState, view: CycleContext
) -> tuple[list[TaskMetadata], list[tuple[TaskMetadata, str]]]:
    survivors = _filter_candidates_for_forced_serial(candidates, run_state, view)
    survivor_numbers = {task.issue_number for task in survivors}
    excluded = [
        (task, REASON_FORCED_SERIAL)
        for task in candidates
        if task.issue_number not in survivor_numbers
    ]
    return survivors, excluded


def _preselection_decisions(
    excluded: Sequence[tuple[TaskMetadata, str] | tuple[TaskMetadata, str, str]],
) -> list[SchedulingDecision]:
    decisions: list[SchedulingDecision] = []
    for item in sorted(excluded, key=lambda entry: entry[0].issue_number):
        task, reason = item[0], item[1]
        detail = item[2] if len(item) == 3 else ""
        decisions.append(
            SchedulingDecision(
                task.issue_number,
                task.subtask_id,
                SCHEDULING_MODE_CRITICAL_PATH,
                0.0,
                ScoreComponents(),
                reason=reason,
                detail=detail,
            )
        )
    return decisions


def _scheduling_dag_inputs(
    view: CycleContext, tasks: Sequence[TaskMetadata]
) -> tuple[tuple[SubTask, ...], tuple[SubTask, ...]]:
    rank_inputs = view.dag_inputs(
        tuple(task.issue_number for task in pending_tasks(tasks))
    )
    conflict_inputs = view.dag_inputs(tuple(task.issue_number for task in tasks))
    return rank_inputs, conflict_inputs


class _DispatchClaimBaseView:
    """#943: `CycleContext`を`ClaimBaseResolutionView`へ適合させる薄いadapter。

    `CycleContext`は`assess_dependencies`/`canonical_branch`（`DependencyPolicyView`）
    は既に持つが、`parent_issue_number`/`default_base`は持たない。dispatch起動が
    claim_taskのpreflightを経由しても、既存の「stack-eligibleなstatus:blockedタスク」
    を誤って拒否しないために必要な最小限の橋渡しに留める（CycleContext自体の拡張は
    本Issueの対象外）。`parent_issue_number`は`config.parent_issue_number`という単一の
    epicルートを返す — `orchestune.dispatch.launch.service._decide_task_launch_plan`の既存
    フォールバックと同じ意味。
    """

    default_base = "origin/main"

    def __init__(
        self, ctx: DependencyPolicyView, parent_issue_number: int | None
    ) -> None:
        self._ctx = ctx
        self._parent_issue_number = parent_issue_number

    def assess_dependencies(self, issue_number: int) -> DependencyAssessment | None:
        return self._ctx.assess_dependencies(issue_number)

    def canonical_branch(self, issue_number: int) -> str | None:
        return self._ctx.canonical_branch(issue_number)

    def parent_issue_number(self, issue_number: int) -> int | None:
        return self._parent_issue_number


def _bind_dispatch_claim_fn(
    config: DispatcherConfig, view: DependencyPolicyView
) -> Callable[[ClaimRequest, str], ClaimOutcome]:
    """#943: dispatchのlaunchフローから呼ぶ`claim_task`（owner_kind=dispatch）を
    束縛する。`orchestune.claim.service`はL3、`orchestune.dispatch.launch.service`はL2
    のため、L2はこのcallableをDIで受け取るだけで`claim_task`を直接importしない
    （`tests/test_architecture.py`のレイヤー境界を参照）。
    """
    claim_view: ClaimBaseResolutionView = _DispatchClaimBaseView(
        view, config.parent_issue_number
    )

    def _claim_fn(request: ClaimRequest, default_base: str) -> ClaimOutcome:
        return claim_task(
            request,
            apply=True,
            forge=config.resolved_forge,
            view=claim_view,
            default_base=default_base,
        )

    return _claim_fn


def _skip_after_prior_merge_repair(
    ctx: CycleContext, command: RepairCommand
) -> RepairResult | None:
    """先行マージ修復が同じcycleで書き込んだIssueへのstatus commandをSKIPPEDにする（#1300）。

    cycle開始時のlistingはその書き込みより前の値で、書き込み直後の再取得も
    古い値を返しうる。逆向きの上書き（最後のstatusラベルの除去等）を避けるため、
    Intentの計画やjournal書き込みより前に除外し、次cycleの新しいlistingで判断する。
    """
    subject = str(command.subject_id or "")
    if not (subject.isdigit() and ctx.is_prior_merge_repair_attempted(int(subject))):
        return None
    return RepairResult(
        command=command,
        status=RepairStatus.SKIPPED,
        diagnostics=(
            "prior parent merge repair wrote this Issue earlier in the cycle; "
            "status repair waits for the next cycle's listing",
        ),
    )


def _excluded_candidates(
    candidates: tuple[TaskMetadata, ...],
    run_state: RunState,
    now: Any,
    config: DispatcherConfig,
    view: CycleContext,
) -> tuple[
    list[TaskMetadata], list[tuple[TaskMetadata, str] | tuple[TaskMetadata, str, str]]
]:
    eligible, raw_excluded = _filter_retry_backoffs(
        candidates,
        run_state,
        now,
        getattr(config.dispatch_target, "target_name", None),
    )
    excluded: list[tuple[TaskMetadata, str] | tuple[TaskMetadata, str, str]] = list(
        raw_excluded
    )
    authorized, actor_excluded = _filter_actor_permissions(eligible, config)
    excluded.extend(actor_excluded)
    nonduplicates, duplicate_excluded = _filter_duplicate_candidates(
        authorized, view, run_state, config
    )
    excluded.extend(duplicate_excluded)
    serial_filtered, serial_excluded = _filter_forced_serial_candidates(
        nonduplicates, run_state, view
    )
    excluded.extend(serial_excluded)
    return serial_filtered, excluded


def _active_subtask_ids(
    active_worktrees: Mapping[str, ActiveWorktree], view: CycleContext
) -> set[str]:
    return {
        active_task.subtask_id
        for active in active_worktrees.values()
        if (active_task := view.task(active.core.issue_number)) is not None
        and active_task.subtask_id
    }


def _run_state_snapshot_json(state: RunState) -> str:
    return repr(state)


class CycleActionAdapter:
    """L3 `CycleActions`の全port実装。

    `run_state`/`config`/`now`を構築時に受け取り、全portは一度束縛した
    `CycleContext`を使う。adapterが所有する`RunState`を外部へ公開しない。
    """

    def __init__(
        self, run_state: RunState, config: DispatcherConfig, now: float
    ) -> None:
        self._run_state = run_state
        self._config = config
        self._now = now
        self._view: CycleContext | None = None
        self._completion_events: list[CompletionEvent] = []
        self._known_repair_issue_ids: set[int] | None = None
        self._initial_run_state_json = _run_state_snapshot_json(run_state)

    def bind_context(self, view: CycleContext) -> None:
        """全portで共有する具体的な`CycleContext`を一度だけ束縛する。

        recoveryとrepairを含む全portが同じcontextの確認済み状態を読むため、
        部分的に弱いquery viewへ差し替えることは許可しない。
        """
        if self._view is not None:
            raise ValueError("CycleActionAdapter.bind_context called more than once")
        self._view = view

    def _bound_view(self) -> CycleContext:
        if self._view is None:
            raise ValueError("CycleActionAdapter used before bind_context")
        return self._view

    def _execution_context(self) -> _RuleExecutionContext:
        view = self._bound_view()
        return _RuleExecutionContext(
            run_state=self._run_state,
            queries=view,
            config=self._config,
            prs=view.pull_requests(),
            not_needed_review_dispatcher=_dispatch_not_needed_review,
            issue_records_by_number={
                record.number: record for record in view.issue_records()
            },
            dag_inputs=view.dag_inputs(
                tuple(task.issue_number for task in view.tasks())
            ),
        )

    def process_active_worktrees(self) -> ActivePhaseResult:
        completion_events, deviation_events, any_forced_serial = (
            _run_active_worktree_rules(self._execution_context())
        )
        return ActivePhaseResult(
            completion_events=tuple(completion_events),
            deviation_events=tuple(deviation_events),
            any_forced_serial=any_forced_serial,
        )

    def run_gc(self, events: tuple[CompletionEvent, ...]) -> GcPhaseResult:
        view = self._bound_view()
        tasks_by_issue = {task.issue_number: task for task in view.tasks()}
        issues_by_number = {record.number: record for record in view.issue_records()}
        result = run_gc_phase(
            self._run_state,
            tasks_by_issue,
            self._config,
            list(events),
            view.pull_requests(),
            now=self._now,
            issues_by_number=issues_by_number,
            cache=view.cache,
        )
        self._completion_events = list(result.completion_events)
        return result

    def scan_external_locks(self) -> ExternalLockScanResult:
        """外部lockを、束縛済みcontextの依存queryで評価する。"""
        view = self._bound_view()
        tasks_by_issue = {task.issue_number: task for task in view.tasks()}
        return _sync_external_locks(
            tasks_by_issue,
            list(view.pull_requests()),
            self._run_state,
            self._config,
            view=view,
        )

    def select_tasks(self, candidates: tuple[TaskMetadata, ...]) -> SchedulingResult:
        """候補を一度選定し、派生DAG入力だけをscoringへ渡す。

        起動後の補充・再選定は行わない。個別taskはcontext queryで取得し、
        raw dependency declarationを選定処理へ渡さない。
        """
        view = self._bound_view()
        serial_filtered, excluded = _excluded_candidates(
            candidates, self._run_state, self._now, self._config, view
        )
        all_tasks = view.tasks()
        rank_inputs, conflict_inputs = _scheduling_dag_inputs(view, all_tasks)
        active_subtask_ids = _active_subtask_ids(self._run_state.active_worktrees, view)
        result = select_tasks_with_decisions(
            serial_filtered,
            self._run_state,
            self._now,
            self._config.max_concurrent,
            self._config.max_launches_per_window,
            self._config.window_seconds,
            max_tokens_per_window=self._config.max_tokens_per_window,
            conflict_graph=build_task_conflict_graph(
                all_tasks,
                threshold=self._config.dag_similarity_threshold,
                ignore_patterns=self._config.dag_ignore_patterns,
                derived_inputs=conflict_inputs,
            ),
            active_subtask_ids=active_subtask_ids,
            known_tasks=all_tasks,
            derived_inputs=rank_inputs,
        )
        preselection = _preselection_decisions(excluded)
        return SchedulingResult(
            result.selected,
            [*result.decisions, *preselection],
            quota_slots_available=result.quota_slots_available,
        )

    def launch_tasks(
        self,
        selected: tuple[TaskMetadata, ...],
        bases: tuple[StackBase, ...],
        candidates: tuple[TaskMetadata, ...],
    ) -> tuple[TaskMetadata, ...]:
        """選定済みtaskを起動し、保存成功後だけ起動事実を記録する。

        `bases`はこのメソッド内でlaunch用mapへ変換する。入力tupleは変更せず、
        バッチ内で追加の選定・起動は行わない。
        """
        view = self._bound_view()
        if not self._config.apply:
            return LaunchTasksResult(selected)

        task_to_base_branch = {base.issue_number: base.branch for base in bases}

        def _record_launch(active: ActiveWorktree) -> None:
            result = view.record_launch(active)
            if result.status is RecordStatus.CONFLICT:
                raise RuntimeError(
                    "record_launch conflict for issue "
                    f"#{active.core.issue_number}: {result.reason}"
                )

        failure_reasons: dict[int, str] = {}
        launched = _launch_selected_tasks(
            LaunchContext(
                list(selected),
                task_to_base_branch,
                list(candidates),
                self._run_state,
                self._now,
                self._config,
                open_prs=view.pull_requests(),
                on_launch_committed=_record_launch,
                claim_fn=_bind_dispatch_claim_fn(self._config, view),
                failure_reasons=failure_reasons,
            )
        )
        if (
            not selected
            and not launched
            and not failure_reasons
            and _run_state_snapshot_json(self._run_state)
            == self._initial_run_state_json
        ):
            return LaunchTasksResult(launched, failure_reasons=failure_reasons)
        self._run_state.last_reconciled_at = self._now
        save_run_state(
            self._run_state,
            self._config.run_state_path,
            now=self._now,
            launch_window_seconds=self._config.window_seconds,
            open_prs=view.pull_requests(),
        )
        return LaunchTasksResult(launched, failure_reasons=failure_reasons)

    def reconcile_recovery(self) -> tuple[PromotionEvent, ...]:
        """通常cycleのpost-GC復帰を、束縛済みcontextの確認済み事実で処理する。"""
        ctx = self._bound_view()
        issues = _IssueRecordsView(ctx.issue_records())
        events = _handle_blocked_recompute_recovery(
            issues, self._run_state, ctx, self._config
        )
        events.extend(
            _handle_base_branch_red_recovery(issues, ctx, self._run_state, self._config)
        )
        return tuple(events)

    def _load_all_repair_tasks(self, ctx: CycleContext) -> dict[int, Any]:
        fresh_issues = _fetch_issues(self._config)
        tasks_by_issue, _, _ = _build_task_mappings(
            [*fresh_issues.all(), *_open_unlabeled_native_children(fresh_issues)]
        )
        ctx.cache.set_all_repair_tasks(tasks_by_issue)
        self._known_repair_issue_ids = set(tasks_by_issue.keys())
        return ctx.cache.get_all_repair_tasks() or dict(tasks_by_issue)

    def _repair_tasks_by_issue(self) -> dict[int, Any]:
        ctx = self._bound_view()
        cached_all = ctx.cache.get_all_repair_tasks()
        if cached_all is not None:
            return cached_all
        if self._known_repair_issue_ids is None:
            return self._load_all_repair_tasks(ctx)
        missing_ids = [
            issue_number
            for issue_number in sorted(self._known_repair_issue_ids)
            if ctx.cache.get_repair_task(issue_number) is None
        ]
        for issue_number in missing_ids:
            try:
                issue = self._config.resolved_forge.get_issue(issue_number)
            except Exception:  # noqa: BLE001 - fail-closed: discard cache on refresh failure
                ctx.cache.clear_repair_tasks()
                self._known_repair_issue_ids = None
                return self._load_all_repair_tasks(ctx)
            if issue is None:
                self._known_repair_issue_ids.discard(issue_number)
                continue
            ctx.cache.set_repair_task(issue_number, parse_task_from_issue(issue))
        reloaded = {
            issue_number: task
            for issue_number in sorted(self._known_repair_issue_ids)
            if (task := ctx.cache.get_repair_task(issue_number)) is not None
        }
        ctx.cache.set_all_repair_tasks(reloaded)
        return ctx.cache.get_all_repair_tasks() or reloaded

    def _notify_repair_write(self, ctx: CycleContext, subject_id: str | None) -> None:
        if subject_id is not None and subject_id.isdigit():
            ctx.notify_forge_write(issue_number=int(subject_id))
            return
        ctx.cache.clear_repair_tasks()
        self._known_repair_issue_ids = None

    def _execute_recovery_repair(self, command: RepairCommand) -> RepairResult:
        recovery = RecoveryBookkeepingAdapter(
            os.environ.get("GITHUB_REPOSITORY") or "orchestune-repository",
            self._run_state,
            self._config,
            now=self._now,
        )
        recovery.observe()
        if command.code == COMMAND_REQUEUE:
            return execute_recovery_requeue_command(
                command, self._run_state, recovery.snapshot, self._config
            )
        return execute_bookkeeping_repair_command(
            command, self._run_state, recovery.snapshot, self._config
        )

    def execute_repair(self, command: RepairCommand) -> RepairResult:
        """repair commandを限定されたhandlerへ委譲する。"""
        ctx = self._bound_view()
        if command.code == COMMAND_RECLAIM:
            handler = build_gc_reclaim_handler(
                self._run_state,
                self._repair_tasks_by_issue(),
                self._config,
                self._completion_events,
                ctx.pull_requests(),
                now=self._now,
            )
            result = handler(command)
            if result.status in {RepairStatus.APPLIED, RepairStatus.FAILED}:
                self._notify_repair_write(ctx, command.subject_id)
            return result
        if command.code in {COMMAND_REQUEUE, COMMAND_BOOKKEEPING}:
            return self._execute_recovery_repair(command)
        if not command.code.startswith("status."):
            return DispatchRepairExecutorAdapter({}).execute(command)
        skipped = _skip_after_prior_merge_repair(ctx, command)
        if skipped is not None:
            return skipped
        result = execute_status_repair_command(
            command,
            self._repair_tasks_by_issue(),
            completion_evidence=ctx,
            config=self._config,
            on_verified=_on_status_transition_verified(
                ctx,
                has_active_entry=lambda issue_number: any(
                    active.core.issue_number == issue_number
                    for active in self._run_state.active_worktrees.values()
                ),
            ),
        )
        if result.status in {RepairStatus.APPLIED, RepairStatus.FAILED}:
            self._notify_repair_write(ctx, command.subject_id)
        return result


__all__ = [
    "CycleActionAdapter",
    "_run_active_worktree_rules",
]
