"""Active-worktree GC rule-chain implementation."""

from __future__ import annotations

import logging
import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from typing import Literal

from orchestune.bounded_limit import exceeds_limit
from orchestune.cycle_cache_contracts import CycleCachePort
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.events import (
    AbandonmentPersistenceFailureCompletion,
    ActiveReservationHold,
    CompletionEvent,
    DirtyWorktreeEscalatedCompletion,
    ForgeFailureCompletion,
    WorktreeCompletionHold,
)
from orchestune.dispatch.cycle.records import CompletionReceipt
from orchestune.dispatch.external_execution import (
    is_external_execution,
    is_managed_external_execution,
    notify_completed_hold,
    send_hold_to_human_review,
)
from orchestune.dispatch.gc.cloud_completion import (
    _cloud_worktree_completion_status,
    _finalize_abandoned_cloud_worktree,
)
from orchestune.dispatch.gc.completion import (
    ForgeFailure,
    _finalize_completed_worktree,
    _finalize_not_needed_worktree,
    _is_worktree_complete,
    failed_operations,
    failure_descriptions,
    warn_forge_failure,
)
from orchestune.dispatch.gc.completion_disposition import (
    PostCompletionRoute,
    completion_handling,
)
from orchestune.dispatch.gc.completion_status import (
    _fetch_outcome_for_active,
    _get_cached_all_prs,
    _local_pr_completion_status,
)
from orchestune.dispatch.gc.confirmed import collect_confirmed_completion
from orchestune.dispatch.gc.external_guard import fresh_external_hold
from orchestune.dispatch.gc.git import (
    backup_wip_commit,
    remove_worktree,
    worktree_has_uncommitted_changes,
)
from orchestune.dispatch.gc.orphaned_pr import find_orphaned_pr
from orchestune.dispatch.gc.outcome_decision import _is_handoff_ready
from orchestune.dispatch.gc.records import (
    _completed_worktree_record as _completed_worktree_record,
)
from orchestune.dispatch.gc.usage_limit import handle_usage_limit_exit
from orchestune.dispatch.launch.state import with_launch
from orchestune.dispatch.rules import ActiveWorktreeRuleOutcome, _RuleExecutionContext
from orchestune.infra.git_cli import run_git
from orchestune.infra.process_utils import is_process_alive
from orchestune.labels import StatusLabel
from orchestune.ledger.active_lifecycle import has_completion_reservation
from orchestune.ledger.completion_reservations import (
    completion_handoff_matches_active,
    completion_mutation_blocked_fresh,
)
from orchestune.ledger.escalation import apply_human_review_escalation
from orchestune.ledger.recovery_receipts import (
    RELEASE_OPERATION,
    build_recovery_receipt,
)
from orchestune.ledger.run_state import (
    ActiveWorktree,
    RunState,
    TaskReclaimRecord,
    recovery_repository_id,
    save_run_state,
)
from orchestune.models import PrRecord
from orchestune.outcome_record import RESULT_NOT_NEEDED, OutcomeLookupState
from orchestune.task_metadata import TaskMetadata

logger = logging.getLogger(__name__)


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


def _rule_not_needed(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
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
    completion_event = _finalize_not_needed_worktree(
        active, active_task, ctx.config, ctx.not_needed_review_dispatcher
    )
    return _handle_completed_event_outcome(
        ctx, key, active, active_task, completion_event
    )


def _has_not_needed_outcome(
    active: ActiveWorktree,
    task: TaskMetadata | None,
    config: DispatcherConfig,
    *,
    cache: CycleCachePort | None = None,
) -> bool:
    if task is not None and StatusLabel.NOT_NEEDED in task.status_labels:
        return True
    try:
        lookup = _fetch_outcome_for_active(active, config.resolved_forge, cache=cache)
    except TypeError:
        lookup = _fetch_outcome_for_active(active, config.resolved_forge)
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


def _persist_run_state_best_effort(ctx: _RuleExecutionContext, what: str) -> None:
    """run_stateをその場で永続化する（失敗はサイクル終端の保存に委ねて警告のみ）。"""
    try:
        save_run_state(
            ctx.run_state,
            ctx.config.run_state_path,
            launch_window_seconds=ctx.config.window_seconds,
            open_prs=ctx.prs,
        )
    except Exception as e:  # noqa: BLE001 - ベストエフォートの永続化
        print(f"Warning: failed to persist {what}: {e}", file=sys.stderr)


def _update_hold_record(ctx: _RuleExecutionContext, active: ActiveWorktree) -> int:
    """dirty worktreeの保留回数を記録・永続化して返す。"""
    previous = ctx.run_state.task_reclaim_counts.get(active.core.issue_number)
    hold_count = (previous.count if previous else 0) + 1
    # #1279: 保留は回収予約（pending）も別枠の予算も新設・解除しない。保留回数だけを
    # 回収回数と通算し、それ以外は既存エントリのまま残す。
    ctx.run_state.task_reclaim_counts[active.core.issue_number] = replace(
        previous or TaskReclaimRecord(),
        count=hold_count,
        last_reclaimed_at=time.time(),
    )
    _persist_run_state_best_effort(
        ctx, f"the dirty-worktree hold count for issue #{active.core.issue_number}"
    )
    return hold_count


def _escalate_held_dirty_worktree(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    hold_count: int,
) -> str:
    """保留上限を超えたdirty worktreeをエスカレーションする。"""
    released = False

    def _release_entry() -> None:
        nonlocal released
        released = True
        ctx.run_state.active_worktrees.pop(key, None)
        _persist_run_state_best_effort(
            ctx, f"the released ledger entry for issue #{active.core.issue_number}"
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
            "エージェントプロセスの終了を検知しましたが、worktreeに未コミットの変更が"
            "残っているため、完了処理を保留しました。\n"
            f"保留・回収の累計回数が上限（max_task_reclaims="
            f"{ctx.config.max_task_reclaims}）を超えた（今回で{hold_count}回目）ため、"
            "自動処理を打ち切り、status:blocked-human-reviewへ遷移しました。\n"
            "未コミットの作業データを保全するため、worktreeは削除せずに残しています: "
            f"{active.core.worktree_path}",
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
) -> str:
    """#212のdirty worktree保留にも`max_task_reclaims`の上限を効かせる。"""
    if not ctx.config.apply:
        return "completion_skipped_dirty_worktree"
    hold_count = _update_hold_record(ctx, active)
    if not exceeds_limit(hold_count, ctx.config.max_task_reclaims):
        return "completion_skipped_dirty_worktree"
    return _escalate_held_dirty_worktree(ctx, key, active, active_task, hold_count)


def _persist_and_confirm_completion(
    ctx: _RuleExecutionContext,
    completion_active: ActiveWorktree,
    receipt: CompletionReceipt | None,
) -> bool:
    """#882: save_run_stateの成功を境界に、receiptの消費(ctx.record_completion)を
    続ける。保存前・保存例外時はContextへ一切反映しない——保存に追いつく前の
    完了をConsumerへ見せてしまうと、再起動でrun_state.jsonから消えるはずの完了が
    同一サイクル中だけ他タスクの依存解決を進めてしまう。戻り値は保存が成功した
    かどうかで、呼出側はこれに応じて`ActiveWorktreeRuleOutcome`の確認フィールド
    自体を取り消す（Codex #898レビュー対応: `ctx.record_completion`だけでなく、
    `completed_issue_numbers`へ伝搬する確認フィールドも保存失敗時は立てない）。
    """
    try:
        save_run_state(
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
        # CONFLICT here means the issue fell out of `ctx.tasks_by_issue` scope
        # (closed/reparented/filtered) by completion time — unlike
        # `record_launch`'s CONFLICT (always a genuine bug, since a launch
        # only ever targets a freshly selected in-scope task), there is no
        # in-cycle lifecycle left to update, so this is an expected no-op, not
        # an invariant violation worth raising on. NOOP (already effectively
        # done, e.g. a concurrently confirmed prior merge) is likewise a
        # harmless no-op.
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
) -> ActiveWorktreeRuleOutcome:
    """完了（またはトークン上限超過）で終端したworktreeを完了履歴へ退避する。

    `may_issue_receipt`は`completion_disposition`の分類結果で、receiptを作れる
    候補かどうかだけを示す。外部実行の停止確認と保存の成功は、ここで従来どおり
    検証してからreceiptを消費する（報告イベントは完了の証明にならない）。
    """
    action = completion_event.action
    can_confirm_terminal = may_issue_receipt and not (
        action == "completed"
        and active_task is not None
        and active_task.parent_number is not None
    )
    receipt = (
        CompletionReceipt(issue_number=completion_active.core.issue_number)
        if can_confirm_terminal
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
        persisted = _persist_and_confirm_completion(ctx, completion_active, receipt)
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
    active: ActiveWorktree, reason: str, config: DispatcherConfig
) -> bool:
    """古い帳簿エントリに対応するworktreeのWIPバックアップとクリーンアップを行う。"""
    worktree_exists = os.path.exists(active.core.worktree_path)
    if worktree_exists:
        backup_error = backup_wip_commit(
            active.core.worktree_path,
            "WIP: backup by Orchestune GC (stale active entry)",
        )
        if backup_error is not None:
            config.resolved_forge.add_comment(
                active.core.issue_number,
                "run_stateの古い帳簿エントリを検知しました"
                f"（{reason}）。対象プロセスの後始末を試みましたが、WIP"
                "バックアップコミットの作成に失敗しました。\n"
                "未コミットの作業データ消失を防ぐため、今回の帳簿破棄処理を"
                "一時スキップしました。次サイクルで再試行します。\n"
                f"エラー詳細:\n```\n{backup_error}\n```",
            )
            return False

    if active.launch.pid and is_process_alive(active.launch.pid):
        try:
            os.kill(active.launch.pid, 9)
        except Exception as error:  # noqa: BLE001 - cleanup: the process may exit between liveness check and signal
            logger.warning("swallowed broad exception: %s", error)
            pass

    if worktree_exists:
        if fresh_external_hold(active, config, "stale") is not None:
            return False
        remove_worktree(active.core.worktree_path)
    return True


def _should_retain_dirty_external_done(
    active: ActiveWorktree, status_labels: tuple[str, ...]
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
    return os.path.exists(
        active.core.worktree_path
    ) and worktree_has_uncommitted_changes(active.core.worktree_path)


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
) -> bool:
    """#382: 帳簿(run_state)を破棄する前に、対応する物理worktree・プロセスの
    状態を確認し、必要な後始末を行う。

    #1154: 外部実行の停止を確認できない場合は台帳・ハンドル・枠を保持し、
    人間確認へ送って`False`を返す（回収成功として扱わない）。
    """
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
    if _should_retain_dirty_external_done(active, status_labels):
        _retire_retained_dirty_entry(run_state, key, active, config)
        return True
    if not _cleanup_stale_active_worktree(active, reason, config):
        return False
    if fresh_external_hold(active, config, "stale", run_state) is not None:
        return False
    del run_state.active_worktrees[key]
    record = run_state.task_reclaim_counts.get(active.core.issue_number)
    if record is not None and record.pending:
        record.pending = False
    return True


def _create_abandonment_callbacks(
    ctx: _RuleExecutionContext, key: str, active: ActiveWorktree
) -> tuple[Callable[[], None], Callable[[], None], Callable[[], bool]]:
    """放棄worktree処理時の永続化・解放コールバック群を生成する。"""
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
        save_run_state(
            ctx.run_state,
            ctx.config.run_state_path,
            launch_window_seconds=ctx.config.window_seconds,
            open_prs=ctx.prs,
        )
        released = True

    def _reserve_reclaim() -> None:
        save_run_state(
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
) -> ActiveWorktreeRuleOutcome:
    release_entry, reserve_reclaim, is_released = _create_abandonment_callbacks(
        ctx, key, active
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
            ctx, f"the released ledger entry for issue #{active.core.issue_number}"
        )
    return ActiveWorktreeRuleOutcome(completion_event=completion_event, terminal=True)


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


def _completion_forge_error_hold(
    active: ActiveWorktree, operation: str = "", error: str = ""
) -> ActiveWorktreeRuleOutcome:
    """Build a non-mutating, same-cycle GC hold for an indeterminate completion.

    #787: どのForge呼び出しがなぜ失敗して保留になったのかをイベントへ載せ、
    サイクルレポートの警告セクションから辿れるようにする。
    """
    event = ForgeFailureCompletion(
        issue_number=active.core.issue_number,
        worktree_path=active.core.worktree_path,
        operation=operation or None,
        error=error or None,
    )
    return ActiveWorktreeRuleOutcome(completion_event=event, terminal=True)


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
            _abandoned_worktree_outcome(ctx, key, active, active_task)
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


def _resolve_cloud_completion(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
) -> CompletionResolution:
    failures: list[ForgeFailure] = []
    status = _cloud_worktree_completion_status(active, ctx.config, failures)
    if status in ("abandoned", "completed"):
        # #1154: PR/成果物の完了判定は外部実行の停止証拠ではない。
        # 停止未確認なら台帳・ハンドル・枠を保持する（完了予約は壊さない）。
        hold = fresh_external_hold(active, ctx.config, "completion")
        if hold is not None:
            if ctx.config.apply and status == "completed":
                notify_completed_hold(hold, ctx.config)
            elif ctx.config.apply and active_task is not None:
                send_hold_to_human_review(
                    hold, tuple(active_task.status_labels), ctx.config
                )
            return CompletionResolution.resolved(
                ActiveWorktreeRuleOutcome(
                    completion_event=hold.event(
                        subtask_id=active_task.subtask_id if active_task else ""
                    ),
                    terminal=True,
                )
            )
    if status == "abandoned":
        return CompletionResolution.resolved(
            _abandoned_worktree_outcome(ctx, key, active, active_task)
        )
    if status == "unknown":
        return CompletionResolution.resolved(
            _completion_forge_error_hold(
                active,
                failed_operations(failures) or "completion_status",
                failure_descriptions(failures),
            )
        )
    if status == "pending" and ctx.prs:
        root = ctx.config.worktree_root.parent if ctx.config.worktree_root else None
        if (
            find_orphaned_pr(active, ctx.prs, root, run_git)
            and fresh_external_hold(active, ctx.config, "completion", ctx.run_state)
            is None
        ):
            _notify_execution_exited(ctx, active.core.issue_number)
            return CompletionResolution.ready(active)
    if status != "completed":
        return CompletionResolution.pending()
    _notify_execution_exited(ctx, active.core.issue_number)
    return CompletionResolution.ready(active)


def _resolve_local_completion(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
) -> CompletionResolution:
    if not _is_worktree_complete(active, ctx.config):
        return CompletionResolution.pending()
    _notify_execution_exited(ctx, active.core.issue_number)
    cache = _cycle_cache_for(ctx)
    failures: list[ForgeFailure] = []
    status = _local_pr_completion_status(active, ctx.config, failures, cache=cache)
    if status == "abandoned":
        return CompletionResolution.resolved(
            _abandoned_worktree_outcome(ctx, key, active, active_task)
        )
    if status == "unknown":
        return CompletionResolution.resolved(
            _completion_forge_error_hold(
                active,
                # PR#789レビュー対応(Codex P2): 実際に失敗した呼び出しを名乗る。
                # オープンPRのコメント取得が失敗しても`list_prs`と報告していた。
                failed_operations(failures) or "list_prs",
                failure_descriptions(failures),
            )
        )
    if status == "pending" and (
        usage_limit := handle_usage_limit_exit(
            ctx.run_state,
            key,
            active,
            active_task,
            ctx.config,
            now=time.time(),
            open_prs=ctx.prs,
        )
    ):
        # #1270: a claude-cli session-limit exit is classified before the early-death,
        # dirty-worktree and no-outcome branches so it never spends the reclaim budget.
        return CompletionResolution.resolved(
            ActiveWorktreeRuleOutcome(completion_event=usage_limit, terminal=True)
        )
    return CompletionResolution.ready(active)


def _resolve_completion(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
) -> CompletionResolution:
    """完了候補・保留・早期終端を明示的な値として解決する。"""
    core = active.core
    claim = active.claim
    launch = active.launch
    if ctx.completion_reserved(core.issue_number):
        return CompletionResolution.pending()
    is_handoff_ready = _is_handoff_ready(active) and ctx.handoff_matches(active)
    if has_completion_reservation(active) and not is_handoff_ready:
        return CompletionResolution.pending()
    if is_handoff_ready:
        return CompletionResolution.ready(active)
    if claim.owner_kind == "interactive":
        return CompletionResolution.pending()
    if is_managed_external_execution(active):
        return _resolve_cloud_completion(ctx, key, active, active_task)
    if (
        launch.started_at is None
        or launch.observed_pr_number is not None
        or launch.execution_origin == "external_unmanaged"
    ):
        return _resolve_recovered_completion(ctx, key, active, active_task)
    return _resolve_local_completion(ctx, key, active, active_task)


def _retire_completed_without_receipt(
    ctx: _RuleExecutionContext,
    run_state: RunState,
    key: str,
    completion_active: ActiveWorktree,
    completion_event: CompletionEvent,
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


def _handle_completed_event_outcome(
    ctx: _RuleExecutionContext,
    key: str,
    completion_active: ActiveWorktree,
    active_task: TaskMetadata | None,
    completion_event: CompletionEvent,
) -> ActiveWorktreeRuleOutcome | None:
    """完了イベントの分類(`completion_handling`)に従って後処理を行う。

    未分類のvariant/actionは副作用より前に`UnclassifiedCompletionError`となる。
    """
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
            )
        case PostCompletionRoute.RETIRE:
            return _retire_completed_without_receipt(
                ctx, ctx.run_state, key, completion_active, completion_event
            )
        case PostCompletionRoute.DIRTY_HOLD:
            assert isinstance(completion_event, WorktreeCompletionHold)
            completion_event = _apply_dirty_hold_to_event(
                ctx, key, completion_active, active_task, completion_event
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
) -> WorktreeCompletionHold | DirtyWorktreeEscalatedCompletion:
    """dirty保留に上限を効かせ、超過時は正規のescalationイベントへ置き換える。"""
    new_action = _apply_dirty_worktree_hold(ctx, key, completion_active, active_task)
    if new_action != "escalated_reclaim_limit_exceeded":
        return held
    return DirtyWorktreeEscalatedCompletion(
        issue_number=held.issue_number,
        worktree_path=held.worktree_path,
        usage=held.usage,
        operation=held.operation,
        error=held.error,
    )


def _rule_completed(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
) -> ActiveWorktreeRuleOutcome | None:
    if has_completion_reservation(active):
        return collect_confirmed_completion(
            ctx.run_state, ctx.config, key, active, ctx.record_completion, active_task
        )
    resolution = _resolve_completion(ctx, key, active, active_task)
    if resolution.state == "pending":
        return None
    if resolution.state == "resolved":
        return resolution.rule_outcome
    completion_active = resolution.completion_active
    assert completion_active is not None

    completion_event = _finalize_completed_worktree(
        completion_active,
        active_task,
        ctx.config,
        dispatch_not_needed_review=ctx.not_needed_review_dispatcher,
        run_state=ctx.run_state,
        now=time.time(),
        open_prs=ctx.prs,
        on_early_death_requeue=partial(
            _settle_completion_requeue,
            ctx.run_state,
            ctx.config,
            key,
            active.core.issue_number,
            "early_death_retry_pending",
            ctx.prs,
        ),
        on_review_timeout_requeue=partial(
            _settle_completion_requeue,
            ctx.run_state,
            ctx.config,
            key,
            active.core.issue_number,
            "review_timeout_retry_pending",
            ctx.prs,
        ),
        issue=ctx.issue_records_by_number.get(active.core.issue_number),
        gc_cache=_cycle_cache_for(ctx),
    )
    return _handle_completed_event_outcome(
        ctx, key, completion_active, active_task, completion_event
    )


def _settle_completion_requeue(
    state: RunState,
    config: DispatcherConfig,
    key: str,
    issue: int,
    pending_field: str,
    prs: tuple[PrRecord, ...],
) -> None:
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
    save_run_state(
        state,
        config.run_state_path,
        launch_window_seconds=config.window_seconds,
        open_prs=prs,
    )
