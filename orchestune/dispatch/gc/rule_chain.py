"""Active-worktree GC rule-chain implementation."""

from __future__ import annotations

import logging
import os
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from typing import cast

from orchestune.bounded_limit import exceeds_limit
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.events import (
    AbandonmentPersistenceFailureCompletion,
    ActiveReservationHold,
    CompletionEvent,
    DirtyWorktreeEscalatedCompletion,
    WorktreeCompletionHold,
)
from orchestune.dispatch.cycle.records import CompletionReceipt
from orchestune.dispatch.external_execution import (
    is_external_execution,
    send_hold_to_human_review,
)
from orchestune.dispatch.gc.cloud_completion import _finalize_abandoned_cloud_worktree
from orchestune.dispatch.gc.completion import (
    _finalize_completed_worktree,
    _finalize_not_needed_worktree,
)
from orchestune.dispatch.gc.completion import (
    _is_worktree_complete as _is_worktree_complete,
)
from orchestune.dispatch.gc.completion_disposition import (
    PostCompletionRoute,
    completion_handling,
)
from orchestune.dispatch.gc.confirmed import collect_confirmed_completion
from orchestune.dispatch.gc.external_guard import fresh_external_hold
from orchestune.dispatch.gc.git import (
    backup_wip_commit as backup_wip_commit,
)
from orchestune.dispatch.gc.git import (
    remove_worktree as remove_worktree,
)
from orchestune.dispatch.gc.records import (
    _completed_worktree_record as _completed_worktree_record,
)
from orchestune.dispatch.gc.rule_policy import (
    CompletionResolution as CompletionResolution,
)
from orchestune.dispatch.gc.rule_policy import (
    CompletionResolutionDeps as CompletionResolutionDeps,
)
from orchestune.dispatch.gc.rule_policy import (
    _build_dirty_hold_event,
    _can_confirm_terminal_completion,
    _dirty_hold_escalation_message,
    _finalize_completed_for_rule,
    _resolve_completion_with_deps,
    _stale_backup_failure_comment,
)
from orchestune.dispatch.gc.rule_policy import (
    _completion_forge_error_hold as _completion_forge_error_hold,
)
from orchestune.dispatch.gc.rule_policy import (
    _cycle_cache_for as _cycle_cache_for,
)
from orchestune.dispatch.gc.rule_policy import (
    _find_recovery_pr as _find_recovery_pr,
)
from orchestune.dispatch.gc.rule_policy import (
    _has_not_needed_outcome as _has_not_needed_outcome,
)
from orchestune.dispatch.gc.rule_policy import (
    _notify_execution_exited as _notify_execution_exited,
)
from orchestune.dispatch.gc.rule_policy import (
    _open_recovered_pr_ready as _open_recovered_pr_ready,
)
from orchestune.dispatch.gc.rule_policy import (
    _resolve_cloud_completion as _policy_resolve_cloud_completion,
)
from orchestune.dispatch.gc.rule_policy import (
    _resolve_local_completion as _policy_resolve_local_completion,
)
from orchestune.dispatch.gc.rule_policy import (
    _resolve_recovered_completion as _policy_resolve_recovered_completion,
)
from orchestune.dispatch.gc.rule_policy import (
    _retire_completed_without_receipt as _retire_completed_without_receipt,
)
from orchestune.dispatch.gc.rule_policy import (
    _retire_retained_dirty_entry as _retire_retained_dirty_entry,
)
from orchestune.dispatch.gc.rule_policy import (
    _rule_stale_entry_hold as _rule_stale_entry_hold,
)
from orchestune.dispatch.gc.rule_policy import (
    _should_retain_dirty_external_done as _policy_should_retain_dirty_external_done,
)
from orchestune.dispatch.io_ports import GcRuntimePorts
from orchestune.dispatch.rules import ActiveWorktreeRuleOutcome, _RuleExecutionContext
from orchestune.infra.process_utils import is_process_alive as is_process_alive
from orchestune.labels import StatusLabel
from orchestune.ledger.active_lifecycle import has_completion_reservation
from orchestune.ledger.completion_reservations import (
    completion_handoff_matches_active,
    completion_mutation_blocked_fresh,
)
from orchestune.ledger.escalation import apply_human_review_escalation
from orchestune.ledger.run_state import (
    ActiveWorktree,
    RunState,
    TaskReclaimRecord,
)
from orchestune.ledger.run_state import (
    save_run_state as save_run_state,
)
from orchestune.models import PrRecord
from orchestune.task_metadata import TaskMetadata

logger = logging.getLogger(__name__)


def _resolve_ports(
    ctx: _RuleExecutionContext | None, ports: GcRuntimePorts | None
) -> GcRuntimePorts | None:
    if ports is not None:
        return ports
    if ctx is not None:
        ctx_ports = getattr(ctx, "ports", None)
        if ctx_ports is not None:
            return cast(GcRuntimePorts, ctx_ports)
    return None


def _should_retain_dirty_external_done(
    active: ActiveWorktree,
    status_labels: tuple[str, ...],
    *,
    ports: GcRuntimePorts | None = None,
) -> bool:
    return _policy_should_retain_dirty_external_done(
        active,
        status_labels,
        worktree_exists=os.path.exists(active.core.worktree_path),
        ports=ports,
    )


def _rule_not_needed(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    *,
    ports: GcRuntimePorts | None = None,
    finalize_not_needed_fn: Callable[..., CompletionEvent] | None = None,
) -> ActiveWorktreeRuleOutcome | None:
    """Handle not-needed label/Outcome before stale and PID-based rules."""
    if has_completion_reservation(active) and not completion_handoff_matches_active(
        ctx.run_state, active
    ):
        return ActiveWorktreeRuleOutcome(
            completion_event=ActiveReservationHold(
                issue_number=active.core.issue_number,
                worktree_path=active.core.worktree_path,
            ),
            terminal=True,
        )
    if has_completion_reservation(active):
        return collect_confirmed_completion(
            ctx.run_state, ctx.config, key, active, ctx.record_completion, active_task
        )
    if not _has_not_needed_outcome(
        active, active_task, ctx.config, cache=_cycle_cache_for(ctx)
    ):
        return None
    if is_external_execution(active) and (
        hold := fresh_external_hold(active, ctx.config, "completion", ctx.run_state)
    ):
        return ActiveWorktreeRuleOutcome(completion_event=hold.event(), terminal=True)
    resolved_ports = _resolve_ports(ctx, ports)
    if finalize_not_needed_fn is not None:
        completion_event = finalize_not_needed_fn(
            active, active_task, ctx.config, ctx.not_needed_review_dispatcher
        )
    else:
        completion_event = _finalize_not_needed_worktree(
            active,
            active_task,
            ctx.config,
            ctx.not_needed_review_dispatcher,
            ports=resolved_ports,
        )
    return _handle_completed_event_outcome(
        ctx, key, active, active_task, completion_event, ports=resolved_ports
    )


def _persist_run_state_best_effort(
    ctx: _RuleExecutionContext,
    what: str,
    *,
    ports: GcRuntimePorts | None = None,
) -> None:
    """run_stateをその場で永続化する（失敗はサイクル終端の保存に委ねて警告のみ）。"""
    resolved_ports = _resolve_ports(ctx, ports)
    save_fn = (
        resolved_ports.save_run_state if resolved_ports is not None else save_run_state
    )
    try:
        save_fn(
            ctx.run_state,
            ctx.config.run_state_path,
            launch_window_seconds=ctx.config.window_seconds,
            open_prs=ctx.prs,
        )
    except Exception as e:  # noqa: BLE001 - ベストエフォートの永続化
        print(f"Warning: failed to persist {what}: {e}", file=sys.stderr)


def _update_hold_record(
    ctx: _RuleExecutionContext,
    active: ActiveWorktree,
    *,
    ports: GcRuntimePorts | None = None,
) -> int:
    """dirty worktreeの保留回数を記録・永続化して返す。"""
    previous = ctx.run_state.task_reclaim_counts.get(active.core.issue_number)
    hold_count = (previous.count if previous else 0) + 1
    ctx.run_state.task_reclaim_counts[active.core.issue_number] = replace(
        previous or TaskReclaimRecord(),
        count=hold_count,
        last_reclaimed_at=time.time(),
    )
    _persist_run_state_best_effort(
        ctx,
        f"the dirty-worktree hold count for issue #{active.core.issue_number}",
        ports=ports,
    )
    return hold_count


def _escalate_held_dirty_worktree(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    hold_count: int,
    *,
    ports: GcRuntimePorts | None = None,
) -> str:
    """保留上限を超えたdirty worktreeをエスカレーションする。"""
    released = False

    def _release_entry() -> None:
        nonlocal released
        released = True
        ctx.run_state.active_worktrees.pop(key, None)
        _persist_run_state_best_effort(
            ctx,
            f"the released ledger entry for issue #{active.core.issue_number}",
            ports=ports,
        )

    status_labels = (
        active_task.status_labels
        if active_task is not None
        else (StatusLabel.IN_PROGRESS,)
    )
    try:
        apply_human_review_escalation(
            active.core.issue_number,
            status_labels,
            _dirty_hold_escalation_message(
                active, ctx.config.max_task_reclaims, hold_count
            ),
            forge=ctx.config.resolved_forge,
            on_label_applied=_release_entry,
        )
    except Exception as e:  # noqa: BLE001 - 1タスクの失敗でサイクルを止めない
        print(
            f"Warning: failed to escalate the held dirty worktree of issue "
            f"#{active.core.issue_number}: {e}",
            file=sys.stderr,
        )
        if not released:
            return "completion_skipped_dirty_worktree"
    return "escalated_reclaim_limit_exceeded"


def _apply_dirty_worktree_hold(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    *,
    ports: GcRuntimePorts | None = None,
) -> str:
    """#212のdirty worktree保留にも`max_task_reclaims`の上限を効かせる。"""
    if not ctx.config.apply:
        return "completion_skipped_dirty_worktree"
    hold_count = _update_hold_record(ctx, active, ports=ports)
    if not exceeds_limit(hold_count, ctx.config.max_task_reclaims):
        return "completion_skipped_dirty_worktree"
    return _escalate_held_dirty_worktree(
        ctx, key, active, active_task, hold_count, ports=ports
    )


def _persist_and_confirm_completion(
    ctx: _RuleExecutionContext,
    completion_active: ActiveWorktree,
    receipt: CompletionReceipt | None,
    *,
    ports: GcRuntimePorts | None = None,
) -> bool:
    """#882: save_run_stateの成功を境界に、receiptの消費(ctx.record_completion)を続ける。"""
    resolved_ports = _resolve_ports(ctx, ports)
    save_fn = (
        resolved_ports.save_run_state if resolved_ports is not None else save_run_state
    )
    try:
        save_fn(
            ctx.run_state,
            ctx.config.run_state_path,
            launch_window_seconds=ctx.config.window_seconds,
            open_prs=ctx.prs,
        )
    except Exception as e:  # noqa: BLE001 - 保存失敗はrecordを止めるだけ
        print(
            "Warning: failed to persist the completion of issue "
            f"#{completion_active.core.issue_number}: {e}",
            file=sys.stderr,
        )
        return False
    if receipt is not None:
        ctx.record_completion(receipt.issue_number)
    return True


def _record_completed_worktree(
    ctx: _RuleExecutionContext,
    key: str,
    completion_active: ActiveWorktree,
    active_task: TaskMetadata | None,
    completion_event: CompletionEvent,
    *,
    may_issue_receipt: bool,
    ports: GcRuntimePorts | None = None,
) -> ActiveWorktreeRuleOutcome:
    """完了（またはトークン上限超過）で終端したworktreeを完了履歴へ退避する。"""
    action = completion_event.action
    receipt = (
        CompletionReceipt(issue_number=completion_active.core.issue_number)
        if _can_confirm_terminal_completion(
            completion_event, active_task, may_issue_receipt=may_issue_receipt
        )
        else None
    )
    if ctx.config.apply:
        if hold := fresh_external_hold(
            completion_active, ctx.config, "completion", ctx.run_state
        ):
            if action == "not_needed":
                raise OSError(
                    "External execution changed after not-needed confirmation for "
                    f"issue #{completion_active.core.issue_number}; retrying next cycle"
                )
            return ActiveWorktreeRuleOutcome(
                completion_event=hold.event(), terminal=True
            )
        ctx.run_state.completed_worktrees.append(
            _completed_worktree_record(completion_active, active_task, completion_event)
        )
        del ctx.run_state.active_worktrees[key]
        persisted = _persist_and_confirm_completion(
            ctx, completion_active, receipt, ports=ports
        )
        if not persisted and action == "not_needed":
            ctx.run_state.completed_worktrees.pop()
            ctx.run_state.active_worktrees[key] = completion_active
            raise OSError(
                "Failed to persist not-needed completion for issue "
                f"#{completion_active.core.issue_number}; retrying next cycle"
            )

    return ActiveWorktreeRuleOutcome(
        completion_event=completion_event,
        terminal=True,
    )


def _cleanup_stale_active_worktree(
    active: ActiveWorktree,
    reason: str,
    config: DispatcherConfig,
    *,
    ports: GcRuntimePorts | None = None,
    kill_fn: Callable[[int, int], None] | None = None,
) -> bool:
    """古い帳簿エントリに対応するworktreeのWIPバックアップとクリーンアップを行う。"""
    backup_fn = ports.backup_wip_commit if ports is not None else backup_wip_commit
    alive_fn = ports.is_process_alive if ports is not None else is_process_alive
    remove_fn = ports.remove_worktree if ports is not None else remove_worktree
    worktree_exists = os.path.exists(active.core.worktree_path)
    if worktree_exists:
        backup_error = backup_fn(
            active.core.worktree_path,
            "WIP: backup by Orchestune GC (stale active entry)",
        )
        if backup_error is not None:
            config.resolved_forge.add_comment(
                active.core.issue_number,
                _stale_backup_failure_comment(reason, backup_error),
            )
            return False

    if active.launch.pid and alive_fn(active.launch.pid):
        resolved_kill: Callable[[int, int], None] = (
            kill_fn or getattr(ports, "kill_process", None) or os.kill
        )
        try:
            resolved_kill(active.launch.pid, 9)
        except Exception as error:  # noqa: BLE001 - cleanup: the process may exit between liveness check and signal
            logger.warning("swallowed broad exception: %s", error)
            pass

    if worktree_exists:
        if fresh_external_hold(active, config, "stale") is not None:
            return False
        remove_fn(active.core.worktree_path)
    return True


def _apply_stale_active_entry_discard(
    run_state: RunState,
    key: str,
    active: ActiveWorktree,
    reason: str,
    config: DispatcherConfig,
    *,
    status_labels: tuple[str, ...] = (),
    subtask_id: str = "",
    events: list[CompletionEvent] | None = None,
    ports: GcRuntimePorts | None = None,
) -> bool:
    """#382: 帳簿(run_state)を破棄する前に、物理worktree・プロセスの後始末を行う。"""
    if completion_mutation_blocked_fresh(
        run_state, active.core.issue_number, config.run_state_path
    ):
        return False
    hold = fresh_external_hold(active, config, "stale", run_state)
    if hold is not None:
        if config.apply:
            send_hold_to_human_review(hold, status_labels, config)
        if events is not None:
            events.append(hold.event(subtask_id=subtask_id))
        return False
    if not config.apply:
        return True
    if _should_retain_dirty_external_done(active, status_labels, ports=ports):
        _retire_retained_dirty_entry(run_state, key, active, config)
        return True
    if not _cleanup_stale_active_worktree(active, reason, config, ports=ports):
        return False
    if fresh_external_hold(active, config, "stale", run_state) is not None:
        return False
    del run_state.active_worktrees[key]
    record = run_state.task_reclaim_counts.get(active.core.issue_number)
    if record is not None and record.pending:
        record.pending = False
    return True


def _create_abandonment_callbacks(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    *,
    ports: GcRuntimePorts | None = None,
) -> tuple[Callable[[], None], Callable[[], None], Callable[[], bool]]:
    """放棄worktree処理時の永続化・解放コールバック群を生成する。"""
    resolved_ports = _resolve_ports(ctx, ports)
    save_fn = (
        resolved_ports.save_run_state if resolved_ports is not None else save_run_state
    )
    released = False

    def _release_entry() -> None:
        nonlocal released
        if (
            fresh_external_hold(active, ctx.config, "completion", ctx.run_state)
            is not None
        ):
            raise RuntimeError("external_execution_held")
        ctx.run_state.active_worktrees.pop(key, None)
        rec = ctx.run_state.task_reclaim_counts.get(active.core.issue_number)
        if rec is not None:
            rec.pending = False
        save_fn(
            ctx.run_state,
            ctx.config.run_state_path,
            launch_window_seconds=ctx.config.window_seconds,
            open_prs=ctx.prs,
        )
        released = True

    def _reserve_reclaim() -> None:
        save_fn(
            ctx.run_state,
            ctx.config.run_state_path,
            launch_window_seconds=ctx.config.window_seconds,
            open_prs=ctx.prs,
        )

    def _is_released() -> bool:
        return released

    return _release_entry, _reserve_reclaim, _is_released


def _abandoned_worktree_outcome(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    *,
    ports: GcRuntimePorts | None = None,
) -> ActiveWorktreeRuleOutcome:
    resolved_ports = _resolve_ports(ctx, ports)
    release_entry, reserve_reclaim, is_released = _create_abandonment_callbacks(
        ctx, key, active, ports=resolved_ports
    )
    try:
        completion_event = _finalize_abandoned_cloud_worktree(
            active,
            active_task,
            ctx.config,
            ctx.run_state,
            on_label_applied=release_entry,
            on_reclaim_reserved=reserve_reclaim,
        )
    except Exception as e:  # noqa: BLE001 - boundary: failed reclaim persistence is reported and the task remains held
        print(
            f"Warning: skipping abandonment of issue #{active.core.issue_number}: "
            f"failed to persist the reclaim count: {e}",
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

    if (
        completion_event.action
        in ("abandoned_pr_requeued", "escalated_reclaim_limit_exceeded")
        and ctx.config.apply
        and not is_released()
    ):
        ctx.run_state.active_worktrees.pop(key, None)
        _persist_run_state_best_effort(
            ctx,
            f"the released ledger entry for issue #{active.core.issue_number}",
            ports=resolved_ports,
        )
    return ActiveWorktreeRuleOutcome(completion_event=completion_event, terminal=True)


def _resolve_recovered_completion(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    *,
    ports: GcRuntimePorts | None = None,
) -> CompletionResolution:
    resolved_ports = _resolve_ports(ctx, ports)
    return _policy_resolve_recovered_completion(
        ctx,
        key,
        active,
        active_task,
        abandoned_outcome_fn=partial(_abandoned_worktree_outcome, ports=resolved_ports),
    )


def _resolve_cloud_completion(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    *,
    ports: GcRuntimePorts | None = None,
    **kwargs: object,
) -> CompletionResolution:
    resolved_ports = _resolve_ports(ctx, ports)
    return _policy_resolve_cloud_completion(
        ctx,
        key,
        active,
        active_task,
        abandoned_outcome_fn=partial(_abandoned_worktree_outcome, ports=resolved_ports),
        ledger=(ctx.run_state, ctx.prs),
        **kwargs,  # type: ignore[arg-type]
    )


def _resolve_local_completion(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    *,
    ports: GcRuntimePorts | None = None,
    is_worktree_complete_fn: Callable[..., bool] | None = None,
) -> CompletionResolution:
    resolved_ports = _resolve_ports(ctx, ports)
    complete_fn = is_worktree_complete_fn or (
        _is_worktree_complete if resolved_ports is None else None
    )
    return _policy_resolve_local_completion(
        ctx,
        key,
        active,
        active_task,
        abandoned_outcome_fn=partial(_abandoned_worktree_outcome, ports=resolved_ports),
        ledger=(ctx.run_state, ctx.prs),
        is_worktree_complete_fn=complete_fn,
        ports=resolved_ports,
        now=time.time(),
    )


def _resolve_completion(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    *,
    ports: GcRuntimePorts | None = None,
    is_worktree_complete_fn: Callable[..., bool] | None = None,
) -> CompletionResolution:
    resolved_ports = _resolve_ports(ctx, ports)
    return _resolve_completion_with_deps(
        ctx,
        key,
        active,
        active_task,
        abandoned_outcome_fn=partial(_abandoned_worktree_outcome, ports=resolved_ports),
        resolve_cloud_fn=partial(_resolve_cloud_completion, ports=resolved_ports),
        resolve_local_fn=partial(
            _resolve_local_completion,
            ports=resolved_ports,
            is_worktree_complete_fn=is_worktree_complete_fn,
        ),
    )


def _handle_completed_event_outcome(
    ctx: _RuleExecutionContext,
    key: str,
    completion_active: ActiveWorktree,
    active_task: TaskMetadata | None,
    completion_event: CompletionEvent,
    *,
    ports: GcRuntimePorts | None = None,
) -> ActiveWorktreeRuleOutcome | None:
    """完了イベントの分類(`completion_handling`)に従って後処理を行う。"""
    resolved_ports = _resolve_ports(ctx, ports)
    handling = completion_handling(completion_event)
    match handling.route:
        case PostCompletionRoute.HISTORY:
            return _record_completed_worktree(
                ctx,
                key,
                completion_active,
                active_task,
                completion_event,
                may_issue_receipt=handling.may_issue_receipt,
                ports=resolved_ports,
            )
        case PostCompletionRoute.RETIRE:
            return _retire_completed_without_receipt(
                ctx, ctx.run_state, key, completion_active, completion_event
            )
        case PostCompletionRoute.DIRTY_HOLD:
            assert isinstance(completion_event, WorktreeCompletionHold)
            completion_event = _apply_dirty_hold_to_event(
                ctx,
                key,
                completion_active,
                active_task,
                completion_event,
                ports=resolved_ports,
            )
        case PostCompletionRoute.KEEP:
            pass
    return ActiveWorktreeRuleOutcome(completion_event=completion_event, terminal=True)


def _apply_dirty_hold_to_event(
    ctx: _RuleExecutionContext,
    key: str,
    completion_active: ActiveWorktree,
    active_task: TaskMetadata | None,
    held: WorktreeCompletionHold,
    *,
    ports: GcRuntimePorts | None = None,
) -> WorktreeCompletionHold | DirtyWorktreeEscalatedCompletion:
    """dirty保留に上限を効かせ、超過時は正規のescalationイベントへ置き換える。"""
    new_action = _apply_dirty_worktree_hold(
        ctx, key, completion_active, active_task, ports=ports
    )
    return _build_dirty_hold_event(held, new_action)


def _rule_completed(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    *,
    ports: GcRuntimePorts | None = None,
    is_worktree_complete_fn: Callable[..., bool] | None = None,
    finalize_completed_fn: Callable[..., CompletionEvent] | None = None,
) -> ActiveWorktreeRuleOutcome | None:
    if has_completion_reservation(active):
        return collect_confirmed_completion(
            ctx.run_state, ctx.config, key, active, ctx.record_completion, active_task
        )
    resolved_ports = _resolve_ports(ctx, ports)
    resolution = _resolve_completion(
        ctx,
        key,
        active,
        active_task,
        ports=resolved_ports,
        is_worktree_complete_fn=is_worktree_complete_fn,
    )
    if resolution.state != "ready":
        return None if resolution.state == "pending" else resolution.rule_outcome
    completion_active = resolution.completion_active
    assert completion_active is not None
    completion_event = _finalize_completed_for_rule(
        ctx,
        key,
        active,
        completion_active,
        active_task,
        ledger=(ctx.run_state, ctx.prs),
        settle_requeue_fn=_settle_completion_requeue,
        resolved_ports=resolved_ports,
        finalize_fns=(_finalize_completed_worktree, finalize_completed_fn),
    )
    return _handle_completed_event_outcome(
        ctx, key, completion_active, active_task, completion_event, ports=resolved_ports
    )


def _settle_completion_requeue(
    state: RunState,
    config: DispatcherConfig,
    key: str,
    issue: int,
    pending_field: str,
    prs: tuple[PrRecord, ...],
    *,
    ports: GcRuntimePorts | None = None,
) -> None:
    save_fn = ports.save_run_state if ports is not None else save_run_state
    active = state.active_worktrees.get(key)
    if (
        active is not None
        and fresh_external_hold(active, config, "completion", state) is not None
    ):
        raise RuntimeError("external_execution_held")
    state.active_worktrees.pop(key, None)
    record = state.task_reclaim_counts.get(issue)
    if record is not None:
        setattr(record, pending_field, False)
    save_fn(
        state,
        config.run_state_path,
        launch_window_seconds=config.window_seconds,
        open_prs=prs,
    )
