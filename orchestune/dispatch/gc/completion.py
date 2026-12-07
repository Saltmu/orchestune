"""Completion and abandonment handling for dispatcher worktrees."""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from orchestune.claim.adopt_pr import orphan_marker, validate_escalation_reason
from orchestune.cycle_cache_contracts import CycleCachePort
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.events import (
    CompletionEvent,
    EarlyDeathRequeuedCompletion,
    ReviewTimeoutRequeuedCompletion,
    TaskWorktreeCompletion,
    TaskWorktreeCompletionAction,
    WorktreeCompletion,
    WorktreeCompletionAction,
    WorktreeCompletionHold,
)
from orchestune.dispatch.gc.completion_contracts import (
    CompletedWorktreeDecision as CompletedWorktreeDecision,
)
from orchestune.dispatch.gc.completion_contracts import (
    ForgeFailure as ForgeFailure,
)
from orchestune.dispatch.gc.completion_contracts import (
    _CompletionContext,
)
from orchestune.dispatch.gc.completion_contracts import (
    describe_forge_error as describe_forge_error,
)
from orchestune.dispatch.gc.completion_contracts import (
    failed_operations as failed_operations,
)
from orchestune.dispatch.gc.completion_contracts import (
    failure_descriptions as failure_descriptions,
)
from orchestune.dispatch.gc.completion_contracts import (
    is_completion_hold_event as is_completion_hold_event,
)
from orchestune.dispatch.gc.completion_contracts import (
    warn_forge_failure as warn_forge_failure,
)
from orchestune.dispatch.gc.completion_disposition import is_decision_hold_action
from orchestune.dispatch.gc.completion_status import (
    _active_dispatch_handle,
    _call_is_complete,
    _fetch_outcome_for_active,
    _prior_merge_decision,
)
from orchestune.dispatch.gc.external_guard import (
    ExternalExecutionChanged,
    fresh_external_hold,
    require_external_stop,
)
from orchestune.dispatch.gc.git import (
    remote_branch_commit_sha_if_ahead,
    remove_worktree,
    worktree_has_new_commits,
    worktree_has_uncommitted_changes,
)
from orchestune.dispatch.gc.handoff import HandoffForge, _verify_outcome
from orchestune.dispatch.gc.not_needed_close import confirm_not_needed_close
from orchestune.dispatch.gc.orphaned_pr import (
    orphan_decision,
    orphan_message,
    save_orphan_receipt,
    saved_orphan_decision,
)
from orchestune.dispatch.gc.outcome_decision import (
    RetryKind,
    _BackoffRetryReservation,
    _decide_action_from_outcome,
    _get_review_timeout_retry_state,
    _is_handoff_ready,
    _is_handoff_retained_dirty,
    _reserve_backoff_retry,
)
from orchestune.dispatch.retry_policy import (
    DEFAULT_REVIEW_TIMEOUT_MAX_ATTEMPTS,
    RetryPolicy,
    early_death_policy,
    review_timeout_policy,
)
from orchestune.dispatch.rules import NotNeededReviewDispatcher
from orchestune.dispatch.targets import (
    ClaudeCodeCloudRoutineDispatchTarget,
)
from orchestune.forge import Forge
from orchestune.infra.git_cli import run_git
from orchestune.infra.process_utils import is_process_alive
from orchestune.labels import StatusLabel
from orchestune.ledger.active_lifecycle import ActiveWorktreeLifecycle, lifecycle
from orchestune.ledger.active_records import is_managed_external_execution
from orchestune.ledger.escalation import apply_human_review_escalation
from orchestune.ledger.run_state import (
    ActiveWorktree,
    RunState,
    save_run_state,
)
from orchestune.ledger.status_labels import (
    PRIMARY_STATUS_LABELS,
    recorded_primary_status_labels,
    transition_status_label,
)
from orchestune.models import IssueRecord, PrRecord, Usage
from orchestune.outcome_record import (
    OutcomeLookupState,
    OutcomeRecord,
)
from orchestune.pr_freshness import (  # noqa: F401 - gc package re-exports the old name
    parse_github_timestamp as _parse_github_timestamp,
)
from orchestune.pr_link_notice_trust import NoticePresence, TrustContext
from orchestune.targets.completion_policy import token_limit_decision
from orchestune.task_metadata import TaskMetadata

logger = logging.getLogger(__name__)


def _is_local_execution(active: ActiveWorktree) -> bool:
    return (
        not is_managed_external_execution(active)
        and active.launch.observed_pr_number is None
        and active.launch.execution_origin != "external_unmanaged"
    )


def _detect_worktree_commits(
    active: ActiveWorktree, repository_root: str | Path | None
) -> tuple[bool | None, str | None]:
    is_local = _is_local_execution(active)
    if is_local:
        local_result = worktree_has_new_commits(
            active.core.worktree_path, active.core.base_branch
        )
        if local_result is not None:
            return local_result, None
    repo_root = repository_root or Path(active.core.worktree_path).parent
    sha = remote_branch_commit_sha_if_ahead(
        repo_root, active.core.branch, active.core.base_branch
    )
    if is_local and sha is None:
        return None, None
    return sha is not None, sha


def _resolve_active_outcome(
    active: ActiveWorktree,
    subtask_id: str,
    forge: Forge | None,
    *,
    gc_cache: CycleCachePort | None = None,
) -> tuple[OutcomeRecord | None, CompletedWorktreeDecision | None]:
    if _is_handoff_ready(active):
        outcome, error = (
            _verify_outcome(active, cast(HandoffForge, forge))
            if forge is not None
            else (None, "outcome_unknown")
        )
        if outcome is None:
            return None, CompletedWorktreeDecision(
                action="completion_skipped_forge_error",
                subtask_id=subtask_id,
                operation="completion_outcome",
                error=error or "",
            )
        return outcome, None
    if forge is not None:
        failures: list[ForgeFailure] = []
        lookup = _fetch_outcome_for_active(active, forge, failures, cache=gc_cache)
        if lookup.state is OutcomeLookupState.UNKNOWN:
            return None, CompletedWorktreeDecision(
                action="completion_skipped_forge_error",
                subtask_id=subtask_id,
                operation=failed_operations(failures),
                error=failure_descriptions(failures),
            )
        if lookup.record is not None:
            return lookup.record, None

    return None, None


def _decide_completed_worktree_outcome(
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    repository_root: str | Path | None = None,
    forge: Forge | None = None,
    run_state: RunState | None = None,
    max_review_timeout_retries: int = DEFAULT_REVIEW_TIMEOUT_MAX_ATTEMPTS,
    issue: IssueRecord | None = None,
    open_prs: Sequence[PrRecord] | None = None,
    *,
    gc_cache: CycleCachePort | None = None,
) -> CompletedWorktreeDecision:
    subtask_id = active_task.subtask_id if active_task else ""
    is_dirty = worktree_has_uncommitted_changes(active.core.worktree_path)

    outcome: OutcomeRecord | None = None
    if is_dirty:
        if not _is_handoff_ready(active):
            return CompletedWorktreeDecision(action="completion_skipped_dirty_worktree")
        outcome, err_decision = _resolve_active_outcome(
            active, subtask_id, forge, gc_cache=gc_cache
        )
        if err_decision is not None:
            return err_decision
        if not _is_handoff_retained_dirty(active, outcome):
            return CompletedWorktreeDecision(action="completion_skipped_dirty_worktree")
    else:
        if prior_merge_decision := _prior_merge_decision(
            active, active_task, forge, issue
        ):
            return prior_merge_decision

    if outcome is None:
        outcome, err_decision = _resolve_active_outcome(
            active, subtask_id, forge, gc_cache=gc_cache
        )
        if err_decision is not None:
            return err_decision

    return _decide_clean_outcome(
        active,
        subtask_id,
        repository_root,
        outcome,
        open_prs,
        run_state,
        max_review_timeout_retries,
    )


def _decide_clean_outcome(
    active: ActiveWorktree,
    subtask_id: str,
    repository_root: str | Path | None,
    outcome: OutcomeRecord | None,
    open_prs: Sequence[PrRecord] | None,
    run_state: RunState | None,
    max_review_timeout_retries: int,
) -> CompletedWorktreeDecision:
    if saved := saved_orphan_decision(active, subtask_id, open_prs, run_state):
        return saved
    if outcome is None and open_prs:
        if orphan := orphan_decision(
            active, subtask_id, open_prs, repository_root, run_git
        ):
            return orphan
    has_new_commits, commit_sha = _detect_worktree_commits(active, repository_root)
    if has_new_commits is None:
        return CompletedWorktreeDecision(
            action="completion_skipped_forge_error",
            subtask_id=subtask_id,
            operation="commit_comparison",
            error="Local comparison failed and remote progress could not be verified",
        )

    retry_count, retry_pending = _get_review_timeout_retry_state(
        run_state, active.core.issue_number
    )
    action = _decide_action_from_outcome(
        outcome,
        has_new_commits,
        review_timeout_retry_count=retry_count,
        max_review_timeout_retries=max_review_timeout_retries,
        review_timeout_retry_pending=retry_pending,
    )
    if action == "completed_no_commits" and open_prs and not _is_handoff_ready(active):
        if orphan := orphan_decision(
            active, subtask_id, open_prs, repository_root, run_git
        ):
            return orphan
    return CompletedWorktreeDecision(
        action=action,
        subtask_id=subtask_id,
        commit_sha=commit_sha if action != "completed_no_commits" else None,
        outcome=outcome,
    )


def _prepare_apply_escalation(
    active: ActiveWorktree,
    config: DispatcherConfig,
    active_task: TaskMetadata | None = None,
    outcome: OutcomeRecord | None = None,
) -> tuple[str, ...] | None:
    if not config.apply:
        return None
    if fresh_external_hold(active, config, "completion") is not None:
        return None
    if not (
        _is_handoff_retained_dirty(active, outcome)
        and worktree_has_uncommitted_changes(active.core.worktree_path)
    ):
        if fresh_external_hold(active, config, "completion") is not None:
            return None
        remove_worktree(active.core.worktree_path)
    return recorded_primary_status_labels(active_task)


def _apply_escalation(
    active: ActiveWorktree,
    config: DispatcherConfig,
    message: str,
    active_task: TaskMetadata | None = None,
    outcome: OutcomeRecord | None = None,
) -> None:
    stale_labels = _prepare_apply_escalation(
        active, config, active_task, outcome=outcome
    )
    if stale_labels is not None:
        apply_human_review_escalation(
            active.core.issue_number,
            stale_labels,
            message,
            forge=config.resolved_forge,
        )


def _apply_blocked_hold(
    active: ActiveWorktree,
    config: DispatcherConfig,
    active_task: TaskMetadata | None,
    comment: str,
    extra_label: str | None = None,
    outcome: OutcomeRecord | None = None,
) -> None:
    stale_labels = _prepare_apply_escalation(
        active, config, active_task, outcome=outcome
    )
    if stale_labels is None:
        return
    transition_status_label(
        config.resolved_forge,
        active.core.issue_number,
        StatusLabel.BLOCKED,
        stale_labels,
    )
    if extra_label:
        config.resolved_forge.add_label(active.core.issue_number, extra_label)
    config.resolved_forge.add_comment(active.core.issue_number, comment)


def _apply_blocked_base_branch_red(
    ctx: _CompletionContext, decision: CompletedWorktreeDecision
) -> None:
    attempt = decision.outcome.attempt if decision.outcome else None
    attempt_str = f"（試行回数: {attempt}/3）" if attempt is not None else ""
    _apply_blocked_hold(
        ctx.active,
        ctx.config,
        ctx.active_task,
        f"ベースブランチ（`{ctx.active.core.base_branch}`）由来のCI失敗を検知したため、"
        f"`ci:base-branch-red`マーカーを付与して`status:blocked`で保留しました{attempt_str}。"
        "ベースブランチの前進（新コミット）時に自動で再キューイングされます。",
        extra_label="ci:base-branch-red",
        outcome=decision.outcome,
    )


def _apply_escalated_base_branch_red(
    ctx: _CompletionContext, decision: CompletedWorktreeDecision
) -> None:
    attempt = (
        decision.outcome.attempt
        if decision.outcome and decision.outcome.attempt is not None
        else 3
    )
    _apply_escalation(
        ctx.active,
        ctx.config,
        f"ベースブランチ由来のCI失敗（base-branch-red）が{attempt}回連続で発生したため、"
        "自動再キューイングを停止し`status:blocked-human-review`へエスカレーションしました。"
        "ベースブランチの修正およびCI状況を確認の上、必要であれば`status:queued`へ再設定してください。",
        ctx.active_task,
        outcome=decision.outcome,
    )
    try:
        ctx.config.resolved_forge.remove_label(
            ctx.active.core.issue_number, "ci:base-branch-red"
        )
    except Exception as error:  # noqa: BLE001 - boundary: optional status-label cleanup must not undo verified completion
        logger.warning("swallowed broad exception: %s", error)
        pass


def _apply_escalated_review_timeout(
    ctx: _CompletionContext, decision: CompletedWorktreeDecision
) -> None:
    msg = (
        f"AIレビュー待機のタイムアウト（review-timeout）が上限（{ctx.config.max_review_timeout_retries}回）に達したため、"
        "自動再投入を停止し`status:blocked-human-review`へエスカレーションしました。\n\n"
        "**診断導線**: レビューワークフローがスキップまたは失敗している可能性があります。"
        "GitHub Actions の実行履歴（レビュー用ワークフロー等）を確認し、"
        "actor（ボット名義）、job conclusion（skipped等）、および認可エラーの有無をご確認ください。"
        "問題解決後、必要であれば`status:queued`へ再設定してください。"
    )
    _apply_escalation(
        ctx.active, ctx.config, msg, ctx.active_task, outcome=decision.outcome
    )


def _apply_blocked_review_timeout_hold(
    ctx: _CompletionContext, decision: CompletedWorktreeDecision
) -> None:
    _apply_blocked_hold(
        ctx.active,
        ctx.config,
        ctx.active_task,
        "AIレビュー待機のタイムアウト（review-timeout）を検知しましたが、"
        "再投入管理状態（run_state）が未設定のため自動再投入を見送り、`status:blocked`で保留しました。"
        "ログやIssueの状況を確認の上、必要であれば`status:queued`へ再設定してください。",
        outcome=decision.outcome,
    )


def _apply_blocked_unknown_reason(
    ctx: _CompletionContext, decision: CompletedWorktreeDecision
) -> None:
    reason = decision.outcome.reason if decision.outcome else None
    reason_str = f"`{reason}`" if reason else "未指定"
    _apply_blocked_hold(
        ctx.active,
        ctx.config,
        ctx.active_task,
        f"未知のブロック理由（{reason_str}）を持つOutcome Recordを検知したため、"
        "`status:blocked`で保留しました。"
        "ログやIssueの状況を確認の上、必要であれば`status:queued`へ再設定してください。",
        outcome=decision.outcome,
    )


def _apply_no_commits_escalation(ctx: _CompletionContext) -> None:
    _apply_escalation(
        ctx.active,
        ctx.config,
        f"エージェントプロセスの終了を検知しましたが、ベースブランチ(`{ctx.active.core.base_branch}`)に対する新規コミットが1件も検出できませんでした。"
        "権限拒否やエラーにより実際の作業が行われなかった可能性があるため、自動的な完了・依存タスクの昇格を見送り、"
        "`status:blocked-human-review`に変更しました。ログを確認の上、必要であれば`status:queued`へ再設定してください。",
        ctx.active_task,
    )


def _apply_orphaned_pr_escalation(
    ctx: _CompletionContext, decision: CompletedWorktreeDecision
) -> None:
    pr = decision.orphaned_pr
    assert pr is not None
    message = orphan_message(ctx.active, pr)
    print(message, file=sys.stderr)
    if ctx.config.apply:
        forge = ctx.config.resolved_forge
        comments = forge.list_comments(ctx.active.core.issue_number)
        marker = orphan_marker(ctx.active.claim.claim_id or "", pr)
        if any(marker in str(comment.get("body", "")) for comment in comments):
            trust = TrustContext(forge)
            validate_escalation_reason(
                comments,
                marker,
                lambda comment: trust.evaluate_candidate_markers([comment])[0]
                is NoticePresence.PRESENT,
            )
            stale = _prepare_apply_escalation(ctx.active, ctx.config, ctx.active_task)
            if stale is not None:
                apply_human_review_escalation(
                    ctx.active.core.issue_number,
                    stale,
                    message,
                    forge=forge,
                    post_comment=False,
                )
            return
    _apply_escalation(ctx.active, ctx.config, message, ctx.active_task)


def _publish_requeue(
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    config: DispatcherConfig,
    run_state: RunState,
    now: float,
    comment: str,
    open_prs: Sequence[PrRecord] | None = None,
    on_requeue_applied: Callable[[], None] | None = None,
) -> None:
    if fresh_external_hold(active, config, "completion", run_state) is not None:
        raise RuntimeError("external_execution_held")
    save_run_state(
        run_state,
        config.run_state_path,
        now=now,
        launch_window_seconds=config.window_seconds,
        open_prs=open_prs,
    )
    require_external_stop(active, config, run_state)
    remove_worktree(active.core.worktree_path)
    transition_status_label(
        config.resolved_forge,
        active.core.issue_number,
        StatusLabel.QUEUED,
        recorded_primary_status_labels(active_task),
        on_label_added=on_requeue_applied,
    )
    config.resolved_forge.add_comment(active.core.issue_number, comment)


def _apply_backoff_retry(
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    config: DispatcherConfig,
    run_state: RunState,
    now: float,
    spec: tuple[RetryKind, RetryPolicy, int, str, str],
    open_prs: Sequence[PrRecord] | None = None,
    on_requeue: Callable[[], None] | None = None,
) -> _BackoffRetryReservation | None:
    kind, policy, total_allowed, reason, _action = spec
    reserved = _reserve_backoff_retry(
        run_state, active.core.issue_number, now, kind, policy
    )
    if reserved is None:
        return None
    if config.apply:
        comment = (
            f"{reason}自動再投入します（{reserved.count}/{total_allowed}回目）。"
            f"次回起動は指数バックオフ後（Unix時刻 {reserved.retry_at:.0f} 以降）です。"
        )
        _publish_requeue(
            active, active_task, config, run_state, now, comment, open_prs, on_requeue
        )
    subtask_id = active_task.subtask_id if active_task else ""
    return _BackoffRetryReservation(kind, subtask_id, reserved.retry_at)


def _apply_early_death_retry(
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    config: DispatcherConfig,
    run_state: RunState,
    now: float,
    open_prs: Sequence[PrRecord] | None = None,
    on_requeue_applied: Callable[[], None] | None = None,
) -> _BackoffRetryReservation | None:
    """起動直後・コミットなし終了を指数バックオフ付きで再投入する。"""
    if (
        active.claim.owner_kind == "interactive"
        or not _is_local_execution(active)
        or active.launch.started_at is None
        or not 0 <= now - active.launch.started_at <= config.early_death_window_seconds
    ):
        return None
    spec: tuple[RetryKind, RetryPolicy, int, str, str] = (
        "early_death",
        early_death_policy(
            config.max_early_death_retries, config.early_death_backoff_seconds
        ),
        config.max_early_death_retries,
        "起動直後にコミットなしでエージェントプロセスが終了したため、一時的な通信障害として",
        "early_death_requeued",
    )
    return _apply_backoff_retry(
        active, active_task, config, run_state, now, spec, open_prs, on_requeue_applied
    )


def _apply_review_timeout_retry(
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    config: DispatcherConfig,
    run_state: RunState,
    now: float,
    open_prs: Sequence[PrRecord] | None = None,
    on_requeue_applied: Callable[[], None] | None = None,
) -> _BackoffRetryReservation | None:
    """AIレビュー待機タイムアウトを指数バックオフ付きで再投入する。"""
    if active.claim.owner_kind == "interactive":
        return None
    spec: tuple[RetryKind, RetryPolicy, int, str, str] = (
        "review_timeout",
        review_timeout_policy(
            config.max_review_timeout_retries, config.review_timeout_backoff_seconds
        ),
        config.max_review_timeout_retries,
        "AIレビュー待機のタイムアウト（review-timeout）を検知したため、",
        "blocked_review_timeout",
    )
    return _apply_backoff_retry(
        active, active_task, config, run_state, now, spec, open_prs, on_requeue_applied
    )


def _apply_without_outcome_escalation(ctx: _CompletionContext) -> None:
    _apply_escalation(
        ctx.active,
        ctx.config,
        "エージェントプロセスの終了とコミットを検知しましたが、完了宣言レコード（orchestune:outcome）が検出できませんでした。"
        "レビューサイクルが未完了または作業途中で終了した可能性があるため、自動的な完了・依存タスクの昇格を見送り、"
        "`status:blocked-human-review`に変更しました。ログを確認の上、必要であれば`status:queued`へ再設定してください。",
        ctx.active_task,
    )


def _apply_token_limit_escalation(
    active: ActiveWorktree, config: DispatcherConfig, usage: Usage
) -> None:
    model_info = f"（モデル: {usage.model}）" if usage.model else ""
    _apply_escalation(
        active,
        config,
        f"サブタスクのトークン消費量が上限（{config.max_tokens_per_task:,} tokens）を超過しました"
        f"{model_info}。\n実消費量: {usage.total_tokens:,} tokens "
        f"(Input: {usage.input_tokens:,}, Output: {usage.output_tokens:,})。\n"
        "タスクの分割粒度やモデルの適性を確認の上、必要であれば`status:queued`へ再設定してください。",
    )


def _apply_done_worktree_cleanup(ctx: _CompletionContext) -> str | None:
    commit_sha = None
    if _is_local_execution(ctx.active):
        with contextlib.suppress(Exception):
            commit_sha = run_git(
                ["rev-parse", "HEAD"], cwd=ctx.active.core.worktree_path, check=True
            ).stdout.strip()
    require_external_stop(ctx.active, ctx.config)
    remove_worktree(ctx.active.core.worktree_path)
    transition_status_label(
        ctx.config.resolved_forge,
        ctx.active.core.issue_number,
        StatusLabel.DONE,
        recorded_primary_status_labels(ctx.active_task),
    )
    return commit_sha


_BLOCKED_ACTION_HANDLERS = {
    "completed_orphaned_pr": _apply_orphaned_pr_escalation,
    "completed_without_outcome": lambda ctx, _: _apply_without_outcome_escalation(ctx),
    "blocked_base_branch_red": _apply_blocked_base_branch_red,
    "escalated_base_branch_red": _apply_escalated_base_branch_red,
    "blocked_review_timeout": _apply_blocked_review_timeout_hold,
    "escalated_review_timeout": _apply_escalated_review_timeout,
    "blocked_unknown_reason": _apply_blocked_unknown_reason,
}


def _dispatch_terminal_or_blocked_action(
    ctx: _CompletionContext, decision: CompletedWorktreeDecision
) -> bool:
    handler = _BLOCKED_ACTION_HANDLERS.get(decision.action)
    if handler is not None:
        handler(ctx, decision)
        return True
    return False


def _handle_special_retry(
    ctx: _CompletionContext, decision: CompletedWorktreeDecision
) -> _BackoffRetryReservation | None:
    action = decision.action
    if action == "completed_no_commits":
        if ctx.run_state is not None:
            retry = _apply_early_death_retry(
                ctx.active,
                ctx.active_task,
                ctx.config,
                ctx.run_state,
                ctx.now,
                ctx.open_prs,
                ctx.on_early_death_requeue,
            )
            if retry is not None:
                return retry
        _apply_no_commits_escalation(ctx)
        return None
    if action == "blocked_review_timeout" and ctx.run_state is not None:
        return _apply_review_timeout_retry(
            ctx.active,
            ctx.active_task,
            ctx.config,
            ctx.run_state,
            ctx.now,
            ctx.open_prs,
            ctx.on_review_timeout_requeue,
        )
    return None


def _apply_special_completed_action(
    ctx: _CompletionContext, decision: CompletedWorktreeDecision, usage: Usage | None
) -> CompletionEvent | None:
    retry_event = _handle_special_retry(ctx, decision)
    if retry_event is not None:
        if retry_event.kind == "early_death":
            return EarlyDeathRequeuedCompletion(
                issue_number=ctx.active.core.issue_number,
                worktree_path=ctx.active.core.worktree_path,
                early_death_retry_at=retry_event.retry_at,
                usage=usage,
                subtask_id=retry_event.subtask_id,
            )
        return ReviewTimeoutRequeuedCompletion(
            issue_number=ctx.active.core.issue_number,
            worktree_path=ctx.active.core.worktree_path,
            review_timeout_retry_at=retry_event.retry_at,
            usage=usage,
            subtask_id=retry_event.subtask_id,
        )
    if decision.action == "completed_no_commits":
        return WorktreeCompletion(
            issue_number=ctx.active.core.issue_number,
            worktree_path=ctx.active.core.worktree_path,
            action="completed_no_commits",
            usage=usage,
            subtask_id=decision.subtask_id,
            commit_sha=decision.commit_sha,
        )
    if decision.action == "not_needed":
        return _finalize_not_needed_worktree(
            ctx.active, ctx.active_task, ctx.config, ctx.dispatch_not_needed_review
        )
    if _dispatch_terminal_or_blocked_action(ctx, decision):
        return WorktreeCompletion(
            issue_number=ctx.active.core.issue_number,
            worktree_path=ctx.active.core.worktree_path,
            action=cast(WorktreeCompletionAction, decision.action),
            usage=usage,
            subtask_id=decision.subtask_id,
            commit_sha=decision.commit_sha,
        )
    return None


def _check_token_limit_exceeded(
    ctx: _CompletionContext,
    usage: Usage | None,
    decision: CompletedWorktreeDecision,
) -> WorktreeCompletion | None:
    if token_limit_decision(ctx.config.max_tokens_per_task, usage) != "exceeded":
        return None
    assert isinstance(usage, Usage)
    _apply_token_limit_escalation(ctx.active, ctx.config, usage)
    return WorktreeCompletion(
        issue_number=ctx.active.core.issue_number,
        worktree_path=ctx.active.core.worktree_path,
        action="escalated_token_limit_exceeded",
        usage=usage,
        subtask_id=decision.subtask_id,
        commit_sha=None,
    )


def _completion_hold_event(
    ctx: _CompletionContext,
    decision: CompletedWorktreeDecision,
    usage: Usage | None,
) -> WorktreeCompletionHold | None:
    """同一サイクルでの完了処理を見送る判定か。保留理由をイベントへ書き足す。"""
    action = decision.action
    if not is_decision_hold_action(action):
        return None
    return WorktreeCompletionHold(
        issue_number=ctx.active.core.issue_number,
        worktree_path=ctx.active.core.worktree_path,
        action=action,
        usage=usage,
        operation=decision.operation or None,
        error=decision.error or None,
    )


def _apply_completed_decision(
    ctx: _CompletionContext, decision: CompletedWorktreeDecision
) -> CompletionEvent:
    usage = _collect_completed_usage(ctx.active, ctx.config)
    if hold := fresh_external_hold(ctx.active, ctx.config, "completion"):
        return hold.event()
    if hold_event := _completion_hold_event(ctx, decision, usage):
        return hold_event

    special = _apply_special_completed_action(ctx, decision, usage)
    if special is not None:
        return special

    if token_event := _check_token_limit_exceeded(ctx, usage, decision):
        return token_event

    return WorktreeCompletion(
        issue_number=ctx.active.core.issue_number,
        worktree_path=ctx.active.core.worktree_path,
        action=cast(WorktreeCompletionAction, decision.action),
        usage=usage,
        subtask_id=decision.subtask_id,
        commit_sha=(
            _apply_done_worktree_cleanup(ctx) or decision.commit_sha
            if ctx.config.apply
            else decision.commit_sha
        ),
    )


@dataclass(frozen=True)
class CompletionProgress:
    """完了処理の再投入・PR照合用進行コンテキスト（#1666）。"""

    run_state: RunState | None = None
    now: float | None = None
    open_prs: Sequence[PrRecord] | None = None
    on_early_death_requeue: Callable[[], None] | None = None
    on_review_timeout_requeue: Callable[[], None] | None = None


_PROGRESS_FIELDS = frozenset(
    (
        "run_state",
        "now",
        "open_prs",
        "on_early_death_requeue",
        "on_review_timeout_requeue",
    )
)


def _resolve_completion_progress(
    progress: CompletionProgress | RunState | None,
    kwargs: dict[str, Any],
    fn_name: str,
) -> CompletionProgress:
    base = (
        CompletionProgress(run_state=progress)
        if isinstance(progress, RunState)
        else (progress or CompletionProgress())
    )
    overrides = {k: kwargs.pop(k) for k in _PROGRESS_FIELDS if k in kwargs}
    if kwargs:
        unexpected = ", ".join(sorted(kwargs))
        raise TypeError(f"{fn_name}() got unexpected keyword argument(s): {unexpected}")
    return dataclasses.replace(base, **overrides) if overrides else base


def _apply_completed_worktree_outcome(
    active: ActiveWorktree,
    decision: CompletedWorktreeDecision,
    config: DispatcherConfig,
    active_task: TaskMetadata | None = None,
    dispatch_not_needed_review: NotNeededReviewDispatcher | None = None,
    progress: CompletionProgress | RunState | None = None,
    **kwargs: Any,
) -> CompletionEvent:
    resolved = _resolve_completion_progress(
        progress, kwargs, "_apply_completed_worktree_outcome"
    )
    run_state = cast(RunState | None, vars(resolved)["run_state"])
    if hold := fresh_external_hold(active, config, "completion", run_state):
        return hold.event()
    if config.apply and decision.action == "completed_orphaned_pr":
        if run_state is None or decision.orphaned_pr is None:
            raise RuntimeError("orphaned PR escalation requires a run state and PR")
        save_orphan_receipt(
            active,
            decision.orphaned_pr,
            run_state,
            config.run_state_path,
            save_run_state,
        )
    ctx = _CompletionContext(
        active,
        active_task,
        config,
        dispatch_not_needed_review,
        run_state,
        time.time() if resolved.now is None else resolved.now,
        resolved.open_prs,
        resolved.on_early_death_requeue,
        resolved.on_review_timeout_requeue,
    )
    try:
        return _apply_completed_decision(ctx, decision)
    except ExternalExecutionChanged as error:
        return error.hold.event()


def _finalize_completed_worktree(
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    config: DispatcherConfig,
    dispatch_not_needed_review: NotNeededReviewDispatcher | None = None,
    progress: CompletionProgress | RunState | None = None,
    *,
    issue: IssueRecord | None = None,
    gc_cache: CycleCachePort | None = None,
    **kwargs: Any,
) -> CompletionEvent:
    resolved = _resolve_completion_progress(
        progress, kwargs, "_finalize_completed_worktree"
    )
    run_state = cast(RunState | None, vars(resolved)["run_state"])
    repo_root = Path(config.worktree_root).parent if config.worktree_root else None
    decision = _decide_completed_worktree_outcome(
        active,
        active_task,
        repo_root,
        forge=config.resolved_forge,
        run_state=run_state,
        max_review_timeout_retries=config.max_review_timeout_retries,
        issue=issue,
        open_prs=resolved.open_prs,
        gc_cache=gc_cache,
    )
    return _apply_completed_worktree_outcome(
        active,
        decision,
        config,
        active_task,
        dispatch_not_needed_review,
        resolved,
    )


def _collect_completed_usage(
    active: ActiveWorktree, config: DispatcherConfig
) -> Usage | None:
    target = config.dispatch_target
    usage = target.collect_usage(_active_dispatch_handle(active)) if target else None
    return usage if isinstance(usage, Usage) else None


def _decide_not_needed_dirty_worktree(active: ActiveWorktree) -> bool:
    return worktree_has_uncommitted_changes(active.core.worktree_path)


def _task_completion_event(
    active: ActiveWorktree, subtask_id: str, action: str
) -> TaskWorktreeCompletion:
    return TaskWorktreeCompletion(
        issue_number=active.core.issue_number,
        subtask_id=subtask_id,
        worktree_path=active.core.worktree_path,
        action=cast(TaskWorktreeCompletionAction, action),
    )


def _finalize_not_needed_worktree(
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    config: DispatcherConfig,
    dispatch_not_needed_review: NotNeededReviewDispatcher | None = None,
) -> CompletionEvent:
    if hold := fresh_external_hold(active, config, "completion"):
        return hold.event()
    subtask_id = active_task.subtask_id if active_task else ""
    if _decide_not_needed_dirty_worktree(active) and not _is_handoff_ready(active):
        return _task_completion_event(
            active, subtask_id, "completion_skipped_dirty_worktree"
        )
    if not config.apply:
        return _task_completion_event(active, subtask_id, "not_needed")
    if hold := fresh_external_hold(active, config, "completion"):
        return hold.event()
    if not worktree_has_uncommitted_changes(active.core.worktree_path):
        if hold := fresh_external_hold(active, config, "completion"):
            return hold.event()
        remove_worktree(active.core.worktree_path)
    if not isinstance(config.dispatch_target, ClaudeCodeCloudRoutineDispatchTarget):
        transition_status_label(
            config.resolved_forge,
            active.core.issue_number,
            StatusLabel.NOT_NEEDED,
            PRIMARY_STATUS_LABELS,
        )
        confirm_not_needed_close(config.resolved_forge, active.core.issue_number)
        return _task_completion_event(active, subtask_id, "not_needed")
    config.resolved_forge.remove_label(
        active.core.issue_number, StatusLabel.IN_PROGRESS
    )
    if dispatch_not_needed_review is None:
        raise RuntimeError("not-needed review dispatcher is not configured")
    dispatch_not_needed_review(active.core.issue_number, subtask_id, config)
    return _task_completion_event(active, subtask_id, "not_needed_review_dispatched")


def _is_worktree_complete(active: ActiveWorktree, config: DispatcherConfig) -> bool:
    if _is_handoff_ready(active):
        return True
    if (
        lifecycle(active)
        in (
            ActiveWorktreeLifecycle.COMPLETING,
            ActiveWorktreeLifecycle.HANDOFF_READY,
        )
        or active.claim.owner_kind == "interactive"
        or active.launch.launch_phase == "rebasing"
    ):
        return False
    if is_managed_external_execution(active):
        assert config.dispatch_target is not None
        handle = _active_dispatch_handle(active)
        status = config.dispatch_target.completion_status(
            handle, forge=config.resolved_forge
        )
        return (
            status == "completed"
            if isinstance(status, str)
            else _call_is_complete(config, handle)
        )
    if active.launch.started_at is None:
        return False
    return not is_process_alive(active.launch.pid)
