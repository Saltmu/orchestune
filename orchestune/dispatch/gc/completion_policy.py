"""Pure completion policy decisions, event builders, and message formatters for GC."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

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
    WorktreeCompletionHold,
)
from orchestune.dispatch.gc.completion_contracts import (
    CompletedWorktreeDecision,
    ForgeFailure,
    _CompletionContext,
    failed_operations,
    failure_descriptions,
)
from orchestune.dispatch.gc.completion_disposition import is_decision_hold_action
from orchestune.dispatch.gc.completion_status import (
    _fetch_outcome_for_active,
    _prior_merge_decision,
)
from orchestune.dispatch.gc.git import (
    remote_branch_commit_sha_if_ahead,
    worktree_has_new_commits,
    worktree_has_uncommitted_changes,
)
from orchestune.dispatch.gc.handoff import HandoffForge, _verify_outcome
from orchestune.dispatch.gc.orphaned_pr import orphan_decision, saved_orphan_decision
from orchestune.dispatch.gc.outcome_decision import (
    RetryKind,
    _BackoffRetryReservation,
    _decide_action_from_outcome,
    _get_review_timeout_retry_state,
    _is_handoff_ready,
    _is_handoff_retained_dirty,
)
from orchestune.dispatch.retry_policy import (
    DEFAULT_REVIEW_TIMEOUT_MAX_ATTEMPTS,
    RetryPolicy,
    early_death_policy,
    review_timeout_policy,
)
from orchestune.forge import Forge
from orchestune.infra.git_cli import run_git
from orchestune.ledger.active_lifecycle import ActiveWorktreeLifecycle, lifecycle
from orchestune.ledger.active_records import is_managed_external_execution
from orchestune.ledger.run_state import ActiveWorktree, RunState
from orchestune.models import IssueRecord, PrRecord, Usage
from orchestune.outcome_record import OutcomeLookupState, OutcomeRecord
from orchestune.pr_link_notice_trust import NoticePresence, TrustContext
from orchestune.targets.completion_policy import token_limit_decision
from orchestune.task_metadata import TaskMetadata

if TYPE_CHECKING:
    from orchestune.dispatch.io_ports import GcRuntimePorts


@dataclass(frozen=True)
class CompletionProgress:
    """完了処理の再投入・PR照合用進行コンテキスト（#1666）。"""

    run_state: RunState | None = None
    now: float | None = None
    open_prs: Sequence[PrRecord] | None = None
    on_early_death_requeue: Callable[[], None] | None = None
    on_review_timeout_requeue: Callable[[], None] | None = None


@dataclass(frozen=True)
class CompletionDecisionDeps:
    """Optional collaborator overrides for completion decision functions."""

    prior_merge_fn: Callable[..., CompletedWorktreeDecision | None] | None = None
    verify_outcome_fn: (
        Callable[
            [ActiveWorktree, HandoffForge], tuple[OutcomeRecord | None, str | None]
        ]
        | None
    ) = None
    remote_sha_fn: Callable[[str | Path, str, str], str | None] | None = None
    run_git_fn: Callable[..., Any] | None = None
    detect_commits_fn: Callable[..., tuple[bool | None, str | None]] | None = None
    gc_cache: CycleCachePort | None = None
    max_review_timeout_retries: int = DEFAULT_REVIEW_TIMEOUT_MAX_ATTEMPTS


_PROGRESS_FIELDS = frozenset(
    (
        "run_state",
        "now",
        "open_prs",
        "on_early_death_requeue",
        "on_review_timeout_requeue",
    )
)


def build_completion_context(
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    config: DispatcherConfig,
    dispatch_not_needed_review: Any,
    run_state: RunState | None,
    resolved: CompletionProgress,
    now: float,
) -> _CompletionContext:
    return _CompletionContext(
        active,
        active_task,
        config,
        dispatch_not_needed_review,
        run_state,
        now if resolved.now is None else resolved.now,
        resolved.open_prs,
        resolved.on_early_death_requeue,
        resolved.on_review_timeout_requeue,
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


def _is_local_execution(active: ActiveWorktree) -> bool:
    return (
        not is_managed_external_execution(active)
        and active.launch.observed_pr_number is None
        and active.launch.execution_origin != "external_unmanaged"
    )


def detect_worktree_commits(
    active: ActiveWorktree,
    repository_root: str | Path | None,
    *,
    ports: GcRuntimePorts | None = None,
    remote_sha_fn: Callable[[str | Path, str, str], str | None] | None = None,
) -> tuple[bool | None, str | None]:
    is_local = _is_local_execution(active)
    commits_fn = (
        ports.worktree_has_new_commits
        if ports is not None
        else worktree_has_new_commits
    )
    if is_local:
        local_result = commits_fn(active.core.worktree_path, active.core.base_branch)
        if local_result is not None:
            return local_result, None
    repo_root = repository_root or Path(active.core.worktree_path).parent
    sha_fn = remote_sha_fn or remote_branch_commit_sha_if_ahead
    sha = sha_fn(repo_root, active.core.branch, active.core.base_branch)
    if is_local and sha is None:
        return None, None
    return sha is not None, sha


def resolve_active_outcome(
    active: ActiveWorktree,
    subtask_id: str,
    forge: Forge | None,
    *,
    gc_cache: CycleCachePort | None = None,
    verify_outcome_fn: Callable[
        [ActiveWorktree, HandoffForge], tuple[OutcomeRecord | None, str | None]
    ]
    | None = None,
) -> tuple[OutcomeRecord | None, CompletedWorktreeDecision | None]:
    if _is_handoff_ready(active):
        verifier = verify_outcome_fn or _verify_outcome
        outcome, error = (
            verifier(active, cast(HandoffForge, forge))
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


def _resolve_dirty_worktree(
    active: ActiveWorktree,
    subtask_id: str,
    forge: Forge | None,
    gc_cache: CycleCachePort | None,
    eff_deps: CompletionDecisionDeps,
) -> tuple[OutcomeRecord | None, CompletedWorktreeDecision | None]:
    if not _is_handoff_ready(active):
        return None, CompletedWorktreeDecision(
            action="completion_skipped_dirty_worktree"
        )
    outcome, err_decision = resolve_active_outcome(
        active,
        subtask_id,
        forge,
        gc_cache=gc_cache,
        verify_outcome_fn=eff_deps.verify_outcome_fn,
    )
    if err_decision is not None:
        return None, err_decision
    if not _is_handoff_retained_dirty(active, outcome):
        return None, CompletedWorktreeDecision(
            action="completion_skipped_dirty_worktree"
        )
    return outcome, None


def decide_completed_worktree_outcome(
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    repository_root: str | Path | None = None,
    forge: Forge | None = None,
    run_state: RunState | None = None,
    issue: IssueRecord | None = None,
    open_prs: Sequence[PrRecord] | None = None,
    *,
    ports: GcRuntimePorts | None = None,
    deps: CompletionDecisionDeps | None = None,
) -> CompletedWorktreeDecision:
    eff_deps = deps or CompletionDecisionDeps()
    subtask_id = active_task.subtask_id if active_task else ""
    if decide_not_needed_dirty_worktree(active, ports=ports):
        outcome, err_decision = _resolve_dirty_worktree(
            active, subtask_id, forge, eff_deps.gc_cache, eff_deps
        )
        if err_decision is not None:
            return err_decision
    else:
        outcome = None
        merge_checker = eff_deps.prior_merge_fn or _prior_merge_decision
        if prior_merge_decision := merge_checker(active, active_task, forge, issue):
            return prior_merge_decision

    if outcome is None:
        outcome, err_decision = resolve_active_outcome(
            active,
            subtask_id,
            forge,
            gc_cache=eff_deps.gc_cache,
            verify_outcome_fn=eff_deps.verify_outcome_fn,
        )
        if err_decision is not None:
            return err_decision

    return decide_clean_outcome(
        active,
        subtask_id,
        repository_root,
        outcome,
        open_prs,
        run_state,
        eff_deps.max_review_timeout_retries,
        ports=ports,
        deps=eff_deps,
    )


def _detect_clean_commits(
    active: ActiveWorktree,
    subtask_id: str,
    repository_root: str | Path | None,
    ports: GcRuntimePorts | None,
    eff_deps: CompletionDecisionDeps,
) -> tuple[bool | None, str | None, CompletedWorktreeDecision | None]:
    if eff_deps.detect_commits_fn is not None:
        has_new_commits, commit_sha = eff_deps.detect_commits_fn(
            active, repository_root
        )
    else:
        has_new_commits, commit_sha = detect_worktree_commits(
            active, repository_root, ports=ports, remote_sha_fn=eff_deps.remote_sha_fn
        )
    if has_new_commits is None:
        return (
            None,
            None,
            CompletedWorktreeDecision(
                action="completion_skipped_forge_error",
                subtask_id=subtask_id,
                operation="commit_comparison",
                error="Local comparison failed and remote progress could not be verified",
            ),
        )
    return has_new_commits, commit_sha, None


def decide_clean_outcome(
    active: ActiveWorktree,
    subtask_id: str,
    repository_root: str | Path | None,
    outcome: OutcomeRecord | None,
    open_prs: Sequence[PrRecord] | None,
    run_state: RunState | None,
    max_review_timeout_retries: int,
    *,
    ports: GcRuntimePorts | None = None,
    deps: CompletionDecisionDeps | None = None,
) -> CompletedWorktreeDecision:
    if saved := saved_orphan_decision(active, subtask_id, open_prs, run_state):
        return saved
    eff_deps = deps or CompletionDecisionDeps()
    git_runner = eff_deps.run_git_fn or run_git
    if outcome is None and open_prs:
        if orphan := orphan_decision(
            active, subtask_id, open_prs, repository_root, git_runner
        ):
            return orphan
    has_new_commits, commit_sha, err = _detect_clean_commits(
        active, subtask_id, repository_root, ports, eff_deps
    )
    if err is not None:
        return err
    assert has_new_commits is not None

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
            active, subtask_id, open_prs, repository_root, git_runner
        ):
            return orphan
    return CompletedWorktreeDecision(
        action=action,
        subtask_id=subtask_id,
        commit_sha=commit_sha if action != "completed_no_commits" else None,
        outcome=outcome,
    )


def decide_not_needed_dirty_worktree(
    active: ActiveWorktree, *, ports: GcRuntimePorts | None = None
) -> bool:
    uncommitted_fn = (
        ports.worktree_has_uncommitted_changes
        if ports is not None
        else worktree_has_uncommitted_changes
    )
    return uncommitted_fn(active.core.worktree_path)


def completion_hold_event(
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


def task_completion_event(
    active: ActiveWorktree, subtask_id: str, action: str
) -> TaskWorktreeCompletion:
    return TaskWorktreeCompletion(
        issue_number=active.core.issue_number,
        subtask_id=subtask_id,
        worktree_path=active.core.worktree_path,
        action=cast(TaskWorktreeCompletionAction, action),
    )


def token_limit_exceeded_event(
    active: ActiveWorktree,
    max_tokens_per_task: int | None,
    usage: Usage | None,
    decision: CompletedWorktreeDecision,
) -> WorktreeCompletion | None:
    if token_limit_decision(max_tokens_per_task, usage) != "exceeded":
        return None
    assert isinstance(usage, Usage)
    return WorktreeCompletion(
        issue_number=active.core.issue_number,
        worktree_path=active.core.worktree_path,
        action="escalated_token_limit_exceeded",
        usage=usage,
        subtask_id=decision.subtask_id,
        commit_sha=None,
    )


def early_death_retry_spec(
    active: ActiveWorktree, config: DispatcherConfig, now: float
) -> tuple[RetryKind, RetryPolicy, int, str, str] | None:
    if (
        active.claim.owner_kind == "interactive"
        or not _is_local_execution(active)
        or active.launch.started_at is None
        or not 0 <= now - active.launch.started_at <= config.early_death_window_seconds
    ):
        return None
    return (
        "early_death",
        early_death_policy(
            config.max_early_death_retries, config.early_death_backoff_seconds
        ),
        config.max_early_death_retries,
        "起動直後にコミットなしでエージェントプロセスが終了したため、一時的な通信障害として",
        "early_death_requeued",
    )


def review_timeout_retry_spec(
    active: ActiveWorktree, config: DispatcherConfig
) -> tuple[RetryKind, RetryPolicy, int, str, str] | None:
    if active.claim.owner_kind == "interactive":
        return None
    return (
        "review_timeout",
        review_timeout_policy(
            config.max_review_timeout_retries, config.review_timeout_backoff_seconds
        ),
        config.max_review_timeout_retries,
        "AIレビュー待機のタイムアウト（review-timeout）を検知したため、",
        "blocked_review_timeout",
    )


def retry_completion_event(
    active: ActiveWorktree,
    retry_event: _BackoffRetryReservation,
    usage: Usage | None,
) -> CompletionEvent:
    if retry_event.kind == "early_death":
        return EarlyDeathRequeuedCompletion(
            issue_number=active.core.issue_number,
            worktree_path=active.core.worktree_path,
            early_death_retry_at=retry_event.retry_at,
            usage=usage,
            subtask_id=retry_event.subtask_id,
        )
    return ReviewTimeoutRequeuedCompletion(
        issue_number=active.core.issue_number,
        worktree_path=active.core.worktree_path,
        review_timeout_retry_at=retry_event.retry_at,
        usage=usage,
        subtask_id=retry_event.subtask_id,
    )


def base_branch_red_blocked_comment(base_branch: str, attempt: int | None) -> str:
    attempt_str = f"（試行回数: {attempt}/3）" if attempt is not None else ""
    return (
        f"ベースブランチ（`{base_branch}`）由来のCI失敗を検知したため、"
        f"`ci:base-branch-red`マーカーを付与して`status:blocked`で保留しました{attempt_str}。"
        "ベースブランチの前進（新コミット）時に自動で再キューイングされます。"
    )


def base_branch_red_escalated_comment(attempt: int) -> str:
    return (
        f"ベースブランチ由来のCI失敗（base-branch-red）が{attempt}回連続で発生したため、"
        "自動再キューイングを停止し`status:blocked-human-review`へエスカレーションしました。"
        "ベースブランチの修正およびCI状況を確認の上、必要であれば`status:queued`へ再設定してください。"
    )


def review_timeout_escalated_comment(max_retries: int) -> str:
    return (
        f"AIレビュー待機のタイムアウト（review-timeout）が上限（{max_retries}回）に達したため、"
        "自動再投入を停止し`status:blocked-human-review`へエスカレーションしました。\n\n"
        "**診断導線**: レビューワークフローがスキップまたは失敗している可能性があります。"
        "GitHub Actions の実行履歴（レビュー用ワークフロー等）を確認し、"
        "actor（ボット名義）、job conclusion（skipped等）、および認可エラーの有無をご確認ください。"
        "問題解決後、必要であれば`status:queued`へ再設定してください。"
    )


def review_timeout_hold_comment() -> str:
    return (
        "AIレビュー待機のタイムアウト（review-timeout）を検知しましたが、"
        "再投入管理状態（run_state）が未設定のため自動再投入を見送り、`status:blocked`で保留しました。"
        "ログやIssueの状況を確認の上、必要であれば`status:queued`へ再設定してください。"
    )


def unknown_reason_hold_comment(reason: str | None) -> str:
    reason_str = f"`{reason}`" if reason else "未指定"
    return (
        f"未知のブロック理由（{reason_str}）を持つOutcome Recordを検知したため、"
        "`status:blocked`で保留しました。"
        "ログやIssueの状況を確認の上、必要であれば`status:queued`へ再設定してください。"
    )


def no_commits_escalation_comment(base_branch: str) -> str:
    return (
        f"エージェントプロセスの終了を検知しましたが、ベースブランチ(`{base_branch}`)に対する新規コミットが1件も検出できませんでした。"
        "権限拒否やエラーにより実際の作業が行われなかった可能性があるため、自動的な完了・依存タスクの昇格を見送り、"
        "`status:blocked-human-review`に変更しました。ログを確認の上、必要であれば`status:queued`へ再設定してください。"
    )


def without_outcome_escalation_comment() -> str:
    return (
        "エージェントプロセスの終了とコミットを検知しましたが、完了宣言レコード（orchestune:outcome）が検出できませんでした。"
        "レビューサイクルが未完了または作業途中で終了した可能性があるため、自動的な完了・依存タスクの昇格を見送り、"
        "`status:blocked-human-review`に変更しました。ログを確認の上、必要であれば`status:queued`へ再設定してください。"
    )


def token_limit_escalation_comment(
    max_tokens_per_task: int | None, usage: Usage
) -> str:
    assert max_tokens_per_task is not None
    model_info = f"（モデル: {usage.model}）" if usage.model else ""
    return (
        f"サブタスクのトークン消費量が上限（{max_tokens_per_task:,} tokens）を超過しました"
        f"{model_info}。\n実消費量: {usage.total_tokens:,} tokens "
        f"(Input: {usage.input_tokens:,}, Output: {usage.output_tokens:,})。\n"
        "タスクの分割粒度やモデルの適性を確認の上、必要であれば`status:queued`へ再設定してください。"
    )


def backoff_retry_comment(
    reason: str, count: int, total_allowed: int, retry_at: float
) -> str:
    return (
        f"{reason}自動再投入します（{count}/{total_allowed}回目）。"
        f"次回起動は指数バックオフ後（Unix時刻 {retry_at:.0f} 以降）です。"
    )


@dataclass(frozen=True)
class BlockedActionPlan:
    """Pure plan for terminal or blocked completion handling."""

    kind: str  # "hold" | "escalation"
    comment: str
    extra_label: str | None = None


def plan_blocked_action(
    action: str,
    base_branch: str,
    max_review_timeout_retries: int,
    outcome: OutcomeRecord | None,
) -> BlockedActionPlan | None:
    if action == "completed_without_outcome":
        return BlockedActionPlan("escalation", without_outcome_escalation_comment())
    if action == "blocked_base_branch_red":
        attempt = outcome.attempt if outcome else None
        return BlockedActionPlan(
            "hold",
            base_branch_red_blocked_comment(base_branch, attempt),
            extra_label="ci:base-branch-red",
        )
    if action == "blocked_review_timeout":
        return BlockedActionPlan("hold", review_timeout_hold_comment())
    if action == "escalated_review_timeout":
        return BlockedActionPlan(
            "escalation", review_timeout_escalated_comment(max_review_timeout_retries)
        )
    if action == "blocked_unknown_reason":
        reason = outcome.reason if outcome else None
        return BlockedActionPlan("hold", unknown_reason_hold_comment(reason))
    return None


_decide_completed_worktree_outcome = decide_completed_worktree_outcome
_decide_clean_outcome = decide_clean_outcome
_detect_worktree_commits = detect_worktree_commits
_resolve_active_outcome = resolve_active_outcome
_decide_not_needed_dirty_worktree = decide_not_needed_dirty_worktree
_completion_hold_event = completion_hold_event
_task_completion_event = task_completion_event
_token_limit_exceeded_event = token_limit_exceeded_event
_early_death_retry_spec = early_death_retry_spec
_review_timeout_retry_spec = review_timeout_retry_spec
_retry_completion_event = retry_completion_event
_base_branch_red_blocked_comment = base_branch_red_blocked_comment
_base_branch_red_escalated_comment = base_branch_red_escalated_comment
_review_timeout_escalated_comment = review_timeout_escalated_comment
_review_timeout_hold_comment = review_timeout_hold_comment
_unknown_reason_hold_comment = unknown_reason_hold_comment
_no_commits_escalation_comment = no_commits_escalation_comment
_without_outcome_escalation_comment = without_outcome_escalation_comment
_token_limit_escalation_comment = token_limit_escalation_comment
_backoff_retry_comment = backoff_retry_comment
_plan_blocked_action = plan_blocked_action


def is_worktree_complete_ineligible(active: ActiveWorktree) -> bool:
    return (
        lifecycle(active)
        in (ActiveWorktreeLifecycle.COMPLETING, ActiveWorktreeLifecycle.HANDOFF_READY)
        or active.claim.owner_kind == "interactive"
        or active.launch.launch_phase == "rebasing"
    )


def find_valid_orphan_notice(
    forge: Any,
    active: ActiveWorktree,
    pr: PrRecord,
) -> bool:
    comments = forge.list_comments(active.core.issue_number)
    marker = orphan_marker(active.claim.claim_id or "", pr)
    if not any(marker in str(c.get("body", "")) for c in comments):
        return False
    trust = TrustContext(forge)
    validate_escalation_reason(
        comments,
        marker,
        lambda c: trust.evaluate_candidate_markers([c])[0] is NoticePresence.PRESENT,
    )
    return True
