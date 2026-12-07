"""Pure completion resolution and stale/dirty hold policy for GC rule-chain."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal

from orchestune.cycle_cache_contracts import CycleCachePort
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.events import (
    AbandonmentPersistenceFailureCompletion,
    ActiveReservationHold,
    DirtyWorktreeEscalatedCompletion,
    ForgeFailureCompletion,
    WorktreeCompletionHold,
)
from orchestune.dispatch.external_execution import (
    is_managed_external_execution,
    notify_completed_hold,
    send_hold_to_human_review,
)
from orchestune.dispatch.gc.cloud_completion import _cloud_worktree_completion_status
from orchestune.dispatch.gc.completion import (
    ForgeFailure,
    _is_worktree_complete,
    failed_operations,
    failure_descriptions,
    warn_forge_failure,
)
from orchestune.dispatch.gc.completion_status import (
    _fetch_outcome_for_active,
    _get_cached_all_prs,
    _local_pr_completion_status,
)
from orchestune.dispatch.gc.external_guard import fresh_external_hold
from orchestune.dispatch.gc.git import worktree_has_uncommitted_changes
from orchestune.dispatch.gc.orphaned_pr import find_orphaned_pr
from orchestune.dispatch.gc.outcome_decision import _is_handoff_ready
from orchestune.dispatch.gc.usage_limit import handle_usage_limit_exit
from orchestune.dispatch.launch.state import with_launch
from orchestune.dispatch.rules import ActiveWorktreeRuleOutcome, _RuleExecutionContext
from orchestune.infra.git_cli import run_git
from orchestune.labels import StatusLabel
from orchestune.ledger.active_lifecycle import has_completion_reservation
from orchestune.ledger.completion_reservations import completion_handoff_matches_active
from orchestune.ledger.recovery_receipts import (
    RELEASE_OPERATION,
    build_recovery_receipt,
)
from orchestune.ledger.run_state import (
    ActiveWorktree,
    RunState,
    TaskReclaimRecord,
    recovery_repository_id,
)
from orchestune.models import PrRecord
from orchestune.outcome_record import RESULT_NOT_NEEDED, OutcomeLookupState
from orchestune.task_metadata import TaskMetadata

if TYPE_CHECKING:
    from orchestune.dispatch.io_ports import GcRuntimePorts

AbandonedOutcomeFn = Callable[
    [_RuleExecutionContext, str, ActiveWorktree, TaskMetadata | None],
    ActiveWorktreeRuleOutcome,
]


@dataclass(frozen=True, slots=True)
class CompletionResolution:
    """Explicit result of probing whether one active worktree can be completed."""

    state: Literal["pending", "ready", "resolved"]
    completion_active: ActiveWorktree | None = None
    rule_outcome: ActiveWorktreeRuleOutcome | None = None

    def __post_init__(self) -> None:
        valid = (
            (
                self.state == "pending"
                and self.completion_active is None
                and self.rule_outcome is None
            )
            or (
                self.state == "ready"
                and self.completion_active is not None
                and self.rule_outcome is None
            )
            or (
                self.state == "resolved"
                and self.completion_active is None
                and self.rule_outcome is not None
            )
        )
        if not valid:
            raise ValueError(f"invalid completion resolution: {self.state}")

    @classmethod
    def pending(cls) -> CompletionResolution:
        return cls(state="pending")

    @classmethod
    def ready(cls, active: ActiveWorktree) -> CompletionResolution:
        return cls(state="ready", completion_active=active)

    @classmethod
    def resolved(cls, outcome: ActiveWorktreeRuleOutcome) -> CompletionResolution:
        return cls(state="resolved", rule_outcome=outcome)


@dataclass(frozen=True, slots=True)
class CloudCompletionDeps:
    """Optional collaborator overrides for cloud completion resolution."""

    cloud_status_fn: Callable[..., str] | None = None
    fresh_external_hold_fn: Callable[..., Any] | None = None
    run_git_fn: Callable[..., Any] | None = None
    find_orphaned_pr_fn: Callable[..., Any] | None = None


@dataclass(frozen=True, slots=True)
class CompletionResolutionDeps:
    """Optional collaborator overrides for completion resolution."""

    abandoned_outcome_fn: AbandonedOutcomeFn | None = None
    is_worktree_complete_fn: Callable[..., bool] | None = None
    ports: GcRuntimePorts | None = None
    now: float | None = None


def _cycle_cache_for(ctx: _RuleExecutionContext) -> CycleCachePort | None:
    queries = getattr(ctx, "queries", None)
    if queries is not None:
        return getattr(queries, "cache", None)
    return getattr(ctx, "cache", None)


def _notify_execution_exited(ctx: _RuleExecutionContext, issue_number: int) -> None:
    queries = getattr(ctx, "queries", None)
    if queries is not None:
        fn = getattr(queries, "notify_execution_exited", None)
        if callable(fn):
            fn(issue_number)
            return
    fn = getattr(ctx, "notify_execution_exited", None)
    if callable(fn):
        fn(issue_number)
        return
    cache = _cycle_cache_for(ctx)
    if cache is not None:
        cache.notify_execution_exited(issue_number)


def _has_not_needed_outcome(
    active: ActiveWorktree,
    task: TaskMetadata | None,
    config: DispatcherConfig,
    *,
    cache: CycleCachePort | None = None,
    fetch_outcome_fn: Callable[..., Any] | None = None,
) -> bool:
    if task is not None and StatusLabel.NOT_NEEDED in task.status_labels:
        return True
    fetch_fn = fetch_outcome_fn or _fetch_outcome_for_active
    try:
        lookup = fetch_fn(active, config.resolved_forge, cache=cache)
    except TypeError:
        lookup = fetch_fn(active, config.resolved_forge)
    return (
        lookup.state is OutcomeLookupState.FOUND
        and lookup.record is not None
        and lookup.record.result == RESULT_NOT_NEEDED
    )


def _rule_stale_entry_hold(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
) -> ActiveWorktreeRuleOutcome | None:
    """Leave cached stale entries untouched until Supervisor-owned GC runs.

    The early reconciliation chain still has to stop completion/rebase rules
    from acting on an entry whose Issue is no longer in progress.  This rule is
    deliberately non-mutating: the typed ``execution.reclaim`` handler owns
    live Forge revalidation and every cleanup side effect later in the cycle.
    """
    del ctx, key, active
    if active_task is None or StatusLabel.IN_PROGRESS in active_task.status_labels:
        return None
    return ActiveWorktreeRuleOutcome(terminal=True)


def _should_retain_dirty_external_done(
    active: ActiveWorktree,
    status_labels: tuple[str, ...],
    *,
    worktree_exists: bool,
    ports: GcRuntimePorts | None = None,
) -> bool:
    if StatusLabel.DONE not in status_labels:
        return False
    if is_managed_external_execution(active):
        return False
    if (
        active.launch.execution_origin != "external_unmanaged"
        and active.launch.observed_pr_number is None
    ):
        return False
    if not worktree_exists:
        return False
    if ports is not None:
        return ports.worktree_has_uncommitted_changes(active.core.worktree_path)
    return worktree_has_uncommitted_changes(active.core.worktree_path)


def _retire_retained_dirty_entry(
    run_state: RunState,
    key: str,
    active: ActiveWorktree,
    config: DispatcherConfig,
) -> None:
    del run_state.active_worktrees[key]
    record = run_state.task_reclaim_counts.get(active.core.issue_number)
    if record is not None and record.pending:
        record.pending = False
    if active.claim.claim_id and active.claim.claim_id.strip():
        receipt_key, receipt = build_recovery_receipt(
            repository_id=recovery_repository_id(config.run_state_path),
            issue_number=active.core.issue_number,
            active=active,
            operation=RELEASE_OPERATION,
            reason="external-done:retain-dirty",
        )
        run_state.recovery_receipts[receipt_key] = receipt


def _completion_forge_error_hold(
    active: ActiveWorktree, operation: str = "", error: str = ""
) -> ActiveWorktreeRuleOutcome:
    """Build a non-mutating, same-cycle GC hold for an indeterminate completion."""
    event = ForgeFailureCompletion(
        issue_number=active.core.issue_number,
        worktree_path=active.core.worktree_path,
        operation=operation or None,
        error=error or None,
    )
    return ActiveWorktreeRuleOutcome(completion_event=event, terminal=True)


def _find_recovery_pr(
    active: ActiveWorktree,
    config: DispatcherConfig,
    *,
    cache: CycleCachePort | None = None,
) -> PrRecord | None:
    all_prs = _get_cached_all_prs(config.resolved_forge, cache)
    observed_pr_number = active.launch.observed_pr_number
    if observed_pr_number is not None:
        observed = next((pr for pr in all_prs if pr.number == observed_pr_number), None)
        if observed is not None:
            return observed
    matching_prs = [
        pr
        for pr in all_prs
        if active.core.issue_number in pr.closes_issue_numbers
        or (
            bool(active.core.branch)
            and pr.head_ref == active.core.branch
            and not pr.is_cross_repository
        )
    ]
    return next(
        (pr for pr in matching_prs if pr.state.upper() in {"OPEN", "MERGED"}),
        matching_prs[0] if matching_prs else None,
    )


def _open_recovered_pr_ready(
    ctx: _RuleExecutionContext,
    active: ActiveWorktree,
    recovery_pr: PrRecord,
) -> CompletionResolution | None:
    if recovery_pr.state.upper() != "OPEN" or (
        active.launch.observed_pr_number is None
        and active.launch.execution_origin != "external_unmanaged"
    ):
        return None
    failures: list[ForgeFailure] = []
    lookup = _fetch_outcome_for_active(
        active, ctx.config.resolved_forge, failures, cache=_cycle_cache_for(ctx)
    )
    if lookup.state is OutcomeLookupState.FOUND:
        return None
    if lookup.state is OutcomeLookupState.UNKNOWN:
        return CompletionResolution.resolved(
            _completion_forge_error_hold(
                active,
                failed_operations(failures) or "list_comments",
                failure_descriptions(failures),
            )
        )
    root = ctx.config.worktree_root.parent if ctx.config.worktree_root else None
    if find_orphaned_pr(active, (recovery_pr,), root, run_git):
        return None
    return CompletionResolution.pending()


def _resolve_recovered_completion(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    *,
    abandoned_outcome_fn: AbandonedOutcomeFn,
) -> CompletionResolution:
    """run_stateに起動時刻もexternal idも無い項目を、PRから復元して解決する。"""
    try:
        recovery_pr = _find_recovery_pr(active, ctx.config, cache=_cycle_cache_for(ctx))
    except Exception as error:  # noqa: BLE001 - 判定を保留し、事実だけ表に出す
        return CompletionResolution.resolved(
            _completion_forge_error_hold(
                active,
                "find_recovery_pr",
                warn_forge_failure("find_recovery_pr", active.core.issue_number, error),
            )
        )
    if recovery_pr is None:
        return CompletionResolution.pending()
    if recovery_pr.state.upper() == "CLOSED":
        return CompletionResolution.resolved(
            abandoned_outcome_fn(ctx, key, active, active_task)
        )
    if (open_gate := _open_recovered_pr_ready(ctx, active, recovery_pr)) is not None:
        return open_gate
    return CompletionResolution.ready(
        with_launch(
            active.with_core(replace(active.core, branch=recovery_pr.head_ref)),
            replace(
                active.launch,
                external_id=None,
                external_url=None,
                execution_origin="external_unmanaged",
                observed_pr_number=recovery_pr.number,
            ),
        )
    )


def _cloud_hold_outcome(
    ctx: _RuleExecutionContext,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    status: str,
    *,
    fresh_external_hold_fn: Callable[..., Any] | None = None,
) -> CompletionResolution | None:
    hold_fn = fresh_external_hold_fn or fresh_external_hold
    hold = hold_fn(active, ctx.config, "completion")
    if hold is None:
        return None
    if ctx.config.apply and status == "completed":
        notify_completed_hold(hold, ctx.config)
    elif ctx.config.apply and active_task is not None:
        send_hold_to_human_review(hold, tuple(active_task.status_labels), ctx.config)
    return CompletionResolution.resolved(
        ActiveWorktreeRuleOutcome(
            completion_event=hold.event(
                subtask_id=active_task.subtask_id if active_task else ""
            ),
            terminal=True,
        )
    )


def _resolve_cloud_completion(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    *,
    abandoned_outcome_fn: AbandonedOutcomeFn,
    ledger: tuple[RunState | None, tuple[PrRecord, ...]],
    deps: CloudCompletionDeps | None = None,
) -> CompletionResolution:
    run_state, prs = ledger
    resolved_deps = deps or CloudCompletionDeps()
    status_fn = resolved_deps.cloud_status_fn or _cloud_worktree_completion_status
    hold_fn = resolved_deps.fresh_external_hold_fn or fresh_external_hold
    git_fn = resolved_deps.run_git_fn or run_git
    orphan_fn = resolved_deps.find_orphaned_pr_fn or find_orphaned_pr
    failures: list[ForgeFailure] = []
    status = status_fn(active, ctx.config, failures)
    if status in ("abandoned", "completed"):
        held = _cloud_hold_outcome(
            ctx, active, active_task, status, fresh_external_hold_fn=hold_fn
        )
        if held is not None:
            return held
    if status == "abandoned":
        return CompletionResolution.resolved(
            abandoned_outcome_fn(ctx, key, active, active_task)
        )
    if status == "unknown":
        return CompletionResolution.resolved(
            _completion_forge_error_hold(
                active,
                failed_operations(failures) or "completion_status",
                failure_descriptions(failures),
            )
        )
    if status == "pending" and prs:
        root = ctx.config.worktree_root.parent if ctx.config.worktree_root else None
        if (
            orphan_fn(active, prs, root, git_fn)
            and hold_fn(active, ctx.config, "completion", run_state) is None
        ):
            _notify_execution_exited(ctx, active.core.issue_number)
            return CompletionResolution.ready(active)
    if status != "completed":
        return CompletionResolution.pending()
    _notify_execution_exited(ctx, active.core.issue_number)
    return CompletionResolution.ready(active)


def _local_usage_limit_resolution(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    *,
    ledger: tuple[RunState | None, tuple[PrRecord, ...]],
    now: float | None,
) -> CompletionResolution | None:
    run_state, prs = ledger
    if run_state is None:
        return None
    usage_limit = handle_usage_limit_exit(
        run_state,
        key,
        active,
        active_task,
        ctx.config,
        now=now if now is not None else time.time(),
        open_prs=prs,
    )
    if usage_limit is None:
        return None
    return CompletionResolution.resolved(
        ActiveWorktreeRuleOutcome(completion_event=usage_limit, terminal=True)
    )


def _resolve_local_completion(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    *,
    abandoned_outcome_fn: AbandonedOutcomeFn,
    ledger: tuple[RunState | None, tuple[PrRecord, ...]],
    is_worktree_complete_fn: Callable[..., bool] | None = None,
    ports: GcRuntimePorts | None = None,
    now: float | None = None,
) -> CompletionResolution:
    complete_fn = is_worktree_complete_fn or _is_worktree_complete
    is_complete = (
        complete_fn(active, ctx.config, ports=ports)
        if ports is not None and is_worktree_complete_fn is None
        else complete_fn(active, ctx.config)
    )
    if not is_complete:
        return CompletionResolution.pending()
    _notify_execution_exited(ctx, active.core.issue_number)
    failures: list[ForgeFailure] = []
    status = _local_pr_completion_status(
        active, ctx.config, failures, cache=_cycle_cache_for(ctx)
    )
    if status == "abandoned":
        return CompletionResolution.resolved(
            abandoned_outcome_fn(ctx, key, active, active_task)
        )
    if status == "unknown":
        hold = _completion_forge_error_hold(
            active,
            failed_operations(failures) or "list_prs",
            failure_descriptions(failures),
        )
        return CompletionResolution.resolved(hold)
    if status == "pending":
        if held := _local_usage_limit_resolution(
            ctx, key, active, active_task, ledger=ledger, now=now
        ):
            return held
    return CompletionResolution.ready(active)


def _resolve_completion_with_deps(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    *,
    abandoned_outcome_fn: AbandonedOutcomeFn,
    resolve_cloud_fn: Callable[..., CompletionResolution],
    resolve_local_fn: Callable[..., CompletionResolution],
) -> CompletionResolution:
    """完了候補・保留・早期終端を明示的な値として解決する。"""
    if ctx.completion_reserved(active.core.issue_number):
        return CompletionResolution.pending()
    is_handoff_ready = _is_handoff_ready(active) and ctx.handoff_matches(active)
    if has_completion_reservation(active) and not is_handoff_ready:
        return CompletionResolution.pending()
    if is_handoff_ready:
        return CompletionResolution.ready(active)
    if active.claim.owner_kind == "interactive":
        return CompletionResolution.pending()
    if is_managed_external_execution(active):
        return resolve_cloud_fn(ctx, key, active, active_task)
    launch = active.launch
    if (
        launch.started_at is None
        or launch.observed_pr_number is not None
        or launch.execution_origin == "external_unmanaged"
    ):
        return _resolve_recovered_completion(
            ctx, key, active, active_task, abandoned_outcome_fn=abandoned_outcome_fn
        )
    return resolve_local_fn(ctx, key, active, active_task)


def _retire_completed_without_receipt(
    ctx: _RuleExecutionContext,
    run_state: RunState,
    key: str,
    completion_active: ActiveWorktree,
    completion_event: Any,
) -> ActiveWorktreeRuleOutcome:
    if not ctx.config.apply:
        return ActiveWorktreeRuleOutcome(
            completion_event=completion_event, terminal=True
        )
    if hold := fresh_external_hold(
        completion_active, ctx.config, "completion", run_state
    ):
        return ActiveWorktreeRuleOutcome(completion_event=hold.event(), terminal=True)
    run_state.active_worktrees.pop(key, None)
    return ActiveWorktreeRuleOutcome(completion_event=completion_event, terminal=True)


def _can_confirm_terminal_completion(
    completion_event: Any,
    active_task: TaskMetadata | None,
    *,
    may_issue_receipt: bool,
) -> bool:
    return bool(
        may_issue_receipt
        and not (
            completion_event.action == "completed"
            and active_task is not None
            and active_task.parent_number is not None
        )
    )


def _dirty_hold_escalation_message(
    active: ActiveWorktree, max_task_reclaims: int, hold_count: int
) -> str:
    return (
        "エージェントプロセスの終了を検知しましたが、worktreeに未コミットの変更が"
        "残っているため、完了処理を保留しました。\n"
        f"保留・回収の累計回数が上限（max_task_reclaims="
        f"{max_task_reclaims}）を超えた（今回で{hold_count}回目）ため、"
        "自動処理を打ち切り、status:blocked-human-reviewへ遷移しました。\n"
        "未コミットの作業データを保全するため、worktreeは削除せずに残しています: "
        f"{active.core.worktree_path}"
    )


def _stale_backup_failure_comment(reason: str, backup_error: str) -> str:
    return (
        "run_stateの古い帳簿エントリを検知しました"
        f"（{reason}）。対象プロセスの後始末を試みましたが、WIP"
        "バックアップコミットの作成に失敗しました。\n"
        "未コミットの作業データ消失を防ぐため、今回の帳簿破棄処理を"
        "一時スキップしました。次サイクルで再試行します。\n"
        f"エラー詳細:\n```\n{backup_error}\n```"
    )


def _build_dirty_hold_event(
    held: WorktreeCompletionHold, new_action: str
) -> WorktreeCompletionHold | DirtyWorktreeEscalatedCompletion:
    if new_action != "escalated_reclaim_limit_exceeded":
        return held
    return DirtyWorktreeEscalatedCompletion(
        issue_number=held.issue_number,
        worktree_path=held.worktree_path,
        usage=held.usage,
        operation=held.operation,
        error=held.error,
    )


def _finalize_completed_for_rule(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    completion_active: ActiveWorktree,
    active_task: TaskMetadata | None,
    *,
    ledger: tuple[RunState, tuple[PrRecord, ...]],
    settle_requeue_fn: Callable[..., None],
    resolved_ports: GcRuntimePorts | None,
    finalize_fns: tuple[Callable[..., Any], Callable[..., Any] | None],
) -> Any:
    run_state, prs = ledger
    default_finalize_fn, finalize_completed_fn = finalize_fns

    def _requeue(field: str) -> None:
        settle_requeue_fn(
            run_state,
            ctx.config,
            key,
            active.core.issue_number,
            field,
            prs,
            ports=resolved_ports,
        )

    issue = ctx.issue_records_by_number.get(active.core.issue_number)
    cache = _cycle_cache_for(ctx)
    common = dict(
        dispatch_not_needed_review=ctx.not_needed_review_dispatcher,
        run_state=run_state,
        now=time.time(),
        open_prs=prs,
        on_early_death_requeue=lambda: _requeue("early_death_retry_pending"),
        on_review_timeout_requeue=lambda: _requeue("review_timeout_retry_pending"),
        issue=issue,
        gc_cache=cache,
    )
    if finalize_completed_fn is not None:
        return finalize_completed_fn(
            completion_active, active_task, ctx.config, **common
        )
    if resolved_ports is not None:
        return default_finalize_fn(
            completion_active, active_task, ctx.config, ports=resolved_ports, **common
        )
    return default_finalize_fn(completion_active, active_task, ctx.config, **common)


def _update_hold_record(
    ctx: _RuleExecutionContext,
    active: ActiveWorktree,
    *,
    run_state: RunState,
    persist_fn: Callable[[_RuleExecutionContext, str], None],
) -> int:
    """dirty worktreeの保留回数を記録・永続化して返す。"""
    previous = run_state.task_reclaim_counts.get(active.core.issue_number)
    hold_count = (previous.count if previous else 0) + 1
    run_state.task_reclaim_counts[active.core.issue_number] = replace(
        previous or TaskReclaimRecord(),
        count=hold_count,
        last_reclaimed_at=time.time(),
    )
    persist_fn(
        ctx, f"the dirty-worktree hold count for issue #{active.core.issue_number}"
    )
    return hold_count


def _active_reservation_outcome(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    *,
    run_state: RunState | None,
    collect_confirmed_fn: Callable[..., ActiveWorktreeRuleOutcome],
) -> ActiveWorktreeRuleOutcome | None:
    if not has_completion_reservation(active) or run_state is None:
        return None
    if not completion_handoff_matches_active(run_state, active):
        return ActiveWorktreeRuleOutcome(
            completion_event=ActiveReservationHold(
                issue_number=active.core.issue_number,
                worktree_path=active.core.worktree_path,
            ),
            terminal=True,
        )
    return collect_confirmed_fn(
        run_state, ctx.config, key, active, ctx.record_completion, active_task
    )


def _resolve_not_needed_completion_event(
    ctx: _RuleExecutionContext,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    resolved_ports: GcRuntimePorts | None,
    finalize_not_needed_fn: Callable[..., Any] | None,
    default_finalize_fn: Callable[..., Any],
) -> Any:
    if finalize_not_needed_fn is not None:
        return finalize_not_needed_fn(
            active, active_task, ctx.config, ctx.not_needed_review_dispatcher
        )
    return default_finalize_fn(
        active,
        active_task,
        ctx.config,
        ctx.not_needed_review_dispatcher,
        ports=resolved_ports,
    )


def _abandonment_persistence_failure_outcome(
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    error: Exception,
) -> ActiveWorktreeRuleOutcome:
    print(
        f"Warning: skipping abandonment of issue #{active.core.issue_number}: "
        f"failed to persist the reclaim count: {error}",
        file=sys.stderr,
    )
    return ActiveWorktreeRuleOutcome(
        completion_event=AbandonmentPersistenceFailureCompletion(
            issue_number=active.core.issue_number,
            subtask_id=active_task.subtask_id if active_task else "",
            worktree_path=active.core.worktree_path,
        ),
        terminal=True,
    )


__all__ = [
    "AbandonedOutcomeFn",
    "CompletionResolution",
    "CompletionResolutionDeps",
    "_abandonment_persistence_failure_outcome",
    "_build_dirty_hold_event",
    "_can_confirm_terminal_completion",
    "_completion_forge_error_hold",
    "_cycle_cache_for",
    "_dirty_hold_escalation_message",
    "_finalize_completed_for_rule",
    "_find_recovery_pr",
    "_has_not_needed_outcome",
    "_notify_execution_exited",
    "_open_recovered_pr_ready",
    "_resolve_cloud_completion",
    "_resolve_completion_with_deps",
    "_resolve_local_completion",
    "_resolve_recovered_completion",
    "_retire_completed_without_receipt",
    "_retire_retained_dirty_entry",
    "_rule_stale_entry_hold",
    "_should_retain_dirty_external_done",
    "_stale_backup_failure_comment",
]
