"""Completion and abandonment handling for dispatcher worktrees."""

from __future__ import annotations

import contextlib
import logging
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import orchestune.dispatch.gc.completion_policy as _policy
from orchestune.cycle_cache_contracts import CycleCachePort
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.events import (
    CompletionEvent,
    WorktreeCompletion,
    WorktreeCompletionAction,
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
from orchestune.dispatch.gc.completion_policy import (
    CompletionDecisionDeps,
)
from orchestune.dispatch.gc.completion_policy import (
    CompletionProgress as CompletionProgress,
)
from orchestune.dispatch.gc.completion_policy import (
    _is_local_execution as _is_local_execution,
)
from orchestune.dispatch.gc.completion_policy import (
    _resolve_completion_progress as _resolve_completion_progress,
)
from orchestune.dispatch.gc.completion_status import (
    _active_dispatch_handle,
    _call_is_complete,
)
from orchestune.dispatch.gc.completion_status import (
    _prior_merge_decision as _prior_merge_decision,
)
from orchestune.dispatch.gc.external_guard import (
    ExternalExecutionChanged,
    fresh_external_hold,
    require_external_stop,
)
from orchestune.dispatch.gc.git import (
    remote_branch_commit_sha_if_ahead as remote_branch_commit_sha_if_ahead,
)
from orchestune.dispatch.gc.git import (
    remove_worktree,
    worktree_has_uncommitted_changes,
)
from orchestune.dispatch.gc.git import (
    worktree_has_new_commits as worktree_has_new_commits,
)
from orchestune.dispatch.gc.handoff import _verify_outcome as _verify_outcome
from orchestune.dispatch.gc.not_needed_close import confirm_not_needed_close
from orchestune.dispatch.gc.orphaned_pr import orphan_message, save_orphan_receipt
from orchestune.dispatch.gc.outcome_decision import (
    RetryKind,
    _BackoffRetryReservation,
    _is_handoff_ready,
    _is_handoff_retained_dirty,
    _reserve_backoff_retry,
)
from orchestune.dispatch.retry_policy import (
    DEFAULT_REVIEW_TIMEOUT_MAX_ATTEMPTS,
    RetryPolicy,
)
from orchestune.dispatch.rules import NotNeededReviewDispatcher
from orchestune.dispatch.targets import ClaudeCodeCloudRoutineDispatchTarget
from orchestune.infra.git_cli import run_git
from orchestune.infra.process_utils import is_process_alive
from orchestune.labels import StatusLabel
from orchestune.ledger.active_records import is_managed_external_execution
from orchestune.ledger.escalation import apply_human_review_escalation
from orchestune.ledger.run_state import ActiveWorktree, RunState, save_run_state
from orchestune.ledger.status_labels import (
    PRIMARY_STATUS_LABELS,
    recorded_primary_status_labels,
    transition_status_label,
)
from orchestune.models import IssueRecord, PrRecord, Usage
from orchestune.outcome_record import OutcomeRecord
from orchestune.pr_freshness import (
    parse_github_timestamp as _parse_github_timestamp,  # noqa: F401
)
from orchestune.targets.completion_policy import (
    token_limit_decision as token_limit_decision,
)

# noqa: F401
from orchestune.task_metadata import TaskMetadata

if TYPE_CHECKING:
    from orchestune.dispatch.io_ports import GcRuntimePorts

logger = logging.getLogger(__name__)


class _ModuleGcRuntimePorts:
    """Fallback port delegating to completion.py module symbols for legacy callers."""

    worktree_has_uncommitted_changes = staticmethod(
        lambda p: worktree_has_uncommitted_changes(p)
    )
    worktree_has_new_commits = staticmethod(lambda p, b: worktree_has_new_commits(p, b))
    remove_worktree = staticmethod(lambda p, **kw: remove_worktree(p, **kw))
    backup_wip_commit = staticmethod(lambda p, m: None)
    is_process_alive = staticmethod(lambda pid: is_process_alive(pid))
    save_run_state = staticmethod(lambda s, p, **kw: save_run_state(s, p, **kw))


def _effective_ports(ports: GcRuntimePorts | None) -> GcRuntimePorts:
    return (
        ports if ports is not None else cast("GcRuntimePorts", _ModuleGcRuntimePorts())
    )


def _resolve_active_outcome(
    active: ActiveWorktree,
    subtask_id: str,
    forge: Any,
    *,
    gc_cache: CycleCachePort | None = None,
) -> tuple[OutcomeRecord | None, CompletedWorktreeDecision | None]:
    return _policy.resolve_active_outcome(
        active, subtask_id, forge, gc_cache=gc_cache, verify_outcome_fn=_verify_outcome
    )


def _detect_worktree_commits(
    active: ActiveWorktree,
    repository_root: str | Path | None,
    *,
    ports: GcRuntimePorts | None = None,
) -> tuple[bool | None, str | None]:
    return _policy.detect_worktree_commits(
        active,
        repository_root,
        ports=_effective_ports(ports),
        remote_sha_fn=remote_branch_commit_sha_if_ahead,
    )


def _decide_completed_worktree_outcome(
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    repository_root: str | Path | None = None,
    forge: Any = None,
    run_state: RunState | None = None,
    max_review_timeout_retries: int = DEFAULT_REVIEW_TIMEOUT_MAX_ATTEMPTS,
    issue: IssueRecord | None = None,
    open_prs: Sequence[PrRecord] | None = None,
    *,
    ports: GcRuntimePorts | None = None,
) -> CompletedWorktreeDecision:
    return _policy.decide_completed_worktree_outcome(
        active,
        active_task,
        repository_root,
        forge=forge,
        run_state=run_state,
        issue=issue,
        open_prs=open_prs,
        ports=_effective_ports(ports),
        deps=CompletionDecisionDeps(
            prior_merge_fn=_prior_merge_decision,
            verify_outcome_fn=_verify_outcome,
            remote_sha_fn=remote_branch_commit_sha_if_ahead,
            run_git_fn=run_git,
            detect_commits_fn=lambda a, r: _detect_worktree_commits(a, r, ports=ports),
            max_review_timeout_retries=max_review_timeout_retries,
        ),
    )


def _decide_not_needed_dirty_worktree(
    active: ActiveWorktree, *, ports: GcRuntimePorts | None = None
) -> bool:
    return _policy.decide_not_needed_dirty_worktree(
        active, ports=_effective_ports(ports)
    )


def _prepare_apply_escalation(
    active: ActiveWorktree,
    config: DispatcherConfig,
    active_task: TaskMetadata | None = None,
    outcome: OutcomeRecord | None = None,
    *,
    ports: GcRuntimePorts | None = None,
) -> tuple[str, ...] | None:
    if (
        not config.apply
        or fresh_external_hold(active, config, "completion") is not None
    ):
        return None
    eff = _effective_ports(ports)
    if not (
        _is_handoff_retained_dirty(active, outcome)
        and eff.worktree_has_uncommitted_changes(active.core.worktree_path)
    ):
        if fresh_external_hold(active, config, "completion") is not None:
            return None
        eff.remove_worktree(active.core.worktree_path)
    return recorded_primary_status_labels(active_task)


def _apply_escalation(
    active: ActiveWorktree,
    config: DispatcherConfig,
    message: str,
    active_task: TaskMetadata | None = None,
    outcome: OutcomeRecord | None = None,
    *,
    ports: GcRuntimePorts | None = None,
) -> None:
    stale = _prepare_apply_escalation(
        active, config, active_task, outcome=outcome, ports=ports
    )
    if stale is not None:
        apply_human_review_escalation(
            active.core.issue_number, stale, message, forge=config.resolved_forge
        )


def _apply_blocked_hold(
    active: ActiveWorktree,
    config: DispatcherConfig,
    active_task: TaskMetadata | None,
    comment: str,
    extra_label: str | None = None,
    outcome: OutcomeRecord | None = None,
    *,
    ports: GcRuntimePorts | None = None,
) -> None:
    stale = _prepare_apply_escalation(
        active, config, active_task, outcome=outcome, ports=ports
    )
    if stale is None:
        return
    transition_status_label(
        config.resolved_forge, active.core.issue_number, StatusLabel.BLOCKED, stale
    )
    if extra_label:
        config.resolved_forge.add_label(active.core.issue_number, extra_label)
    config.resolved_forge.add_comment(active.core.issue_number, comment)


def _apply_escalated_base_branch_red(
    ctx: _CompletionContext,
    decision: CompletedWorktreeDecision,
    *,
    ports: GcRuntimePorts | None = None,
) -> None:
    attempt = (
        decision.outcome.attempt
        if decision.outcome and decision.outcome.attempt is not None
        else 3
    )
    _apply_escalation(
        ctx.active,
        ctx.config,
        _policy.base_branch_red_escalated_comment(attempt),
        ctx.active_task,
        outcome=decision.outcome,
        ports=ports,
    )
    try:
        ctx.config.resolved_forge.remove_label(
            ctx.active.core.issue_number, "ci:base-branch-red"
        )
    except Exception as error:  # noqa: BLE001 - boundary: optional status-label cleanup must not undo verified completion
        logger.warning("swallowed broad exception: %s", error)


def _apply_orphaned_pr_escalation(
    ctx: _CompletionContext,
    decision: CompletedWorktreeDecision,
    *,
    ports: GcRuntimePorts | None = None,
) -> None:
    pr = decision.orphaned_pr
    assert pr is not None
    message = orphan_message(ctx.active, pr)
    print(message, file=sys.stderr)
    if ctx.config.apply and _policy.find_valid_orphan_notice(
        ctx.config.resolved_forge, ctx.active, pr
    ):
        stale = _prepare_apply_escalation(
            ctx.active, ctx.config, ctx.active_task, ports=ports
        )
        if stale is not None:
            apply_human_review_escalation(
                ctx.active.core.issue_number,
                stale,
                message,
                forge=ctx.config.resolved_forge,
                post_comment=False,
            )
        return
    _apply_escalation(ctx.active, ctx.config, message, ctx.active_task, ports=ports)


def _publish_requeue(
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    config: DispatcherConfig,
    run_state: RunState,
    now: float,
    comment: str,
    open_prs: Sequence[PrRecord] | None = None,
    on_requeue_applied: Callable[[], None] | None = None,
    *,
    ports: GcRuntimePorts | None = None,
) -> None:
    if fresh_external_hold(active, config, "completion", run_state) is not None:
        raise RuntimeError("external_execution_held")
    eff = _effective_ports(ports)
    eff.save_run_state(
        run_state,
        config.run_state_path,
        now=now,
        launch_window_seconds=config.window_seconds,
        open_prs=open_prs,
    )
    require_external_stop(active, config, run_state)
    eff.remove_worktree(active.core.worktree_path)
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
    *,
    ports: GcRuntimePorts | None = None,
) -> _BackoffRetryReservation | None:
    kind, policy, total_allowed, reason, _action = spec
    reserved = _reserve_backoff_retry(
        run_state, active.core.issue_number, now, kind, policy
    )
    if reserved is None:
        return None
    if config.apply:
        comment = _policy.backoff_retry_comment(
            reason, reserved.count, total_allowed, reserved.retry_at
        )
        _publish_requeue(
            active,
            active_task,
            config,
            run_state,
            now,
            comment,
            open_prs,
            on_requeue,
            ports=ports,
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
    *,
    ports: GcRuntimePorts | None = None,
) -> _BackoffRetryReservation | None:
    """起動直後・コミットなし終了を指数バックオフ付きで再投入する。"""
    spec = _policy.early_death_retry_spec(active, config, now)
    if spec is None:
        return None
    return _apply_backoff_retry(
        active,
        active_task,
        config,
        run_state,
        now,
        spec,
        open_prs,
        on_requeue_applied,
        ports=ports,
    )


def _apply_review_timeout_retry(
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    config: DispatcherConfig,
    run_state: RunState,
    now: float,
    open_prs: Sequence[PrRecord] | None = None,
    on_requeue_applied: Callable[[], None] | None = None,
    *,
    ports: GcRuntimePorts | None = None,
) -> _BackoffRetryReservation | None:
    """AIレビュー待機タイムアウトを指数バックオフ付きで再投入する。"""
    spec = _policy.review_timeout_retry_spec(active, config)
    if spec is None:
        return None
    return _apply_backoff_retry(
        active,
        active_task,
        config,
        run_state,
        now,
        spec,
        open_prs,
        on_requeue_applied,
        ports=ports,
    )


def _apply_done_worktree_cleanup(
    ctx: _CompletionContext, *, ports: GcRuntimePorts | None = None
) -> str | None:
    commit_sha = None
    if _is_local_execution(ctx.active):
        with contextlib.suppress(Exception):
            commit_sha = run_git(
                ["rev-parse", "HEAD"], cwd=ctx.active.core.worktree_path, check=True
            ).stdout.strip()
    require_external_stop(ctx.active, ctx.config)
    _effective_ports(ports).remove_worktree(ctx.active.core.worktree_path)
    transition_status_label(
        ctx.config.resolved_forge,
        ctx.active.core.issue_number,
        StatusLabel.DONE,
        recorded_primary_status_labels(ctx.active_task),
    )
    return commit_sha


def _dispatch_terminal_or_blocked_action(
    ctx: _CompletionContext,
    decision: CompletedWorktreeDecision,
    *,
    ports: GcRuntimePorts | None = None,
) -> bool:
    if decision.action == "completed_orphaned_pr":
        _apply_orphaned_pr_escalation(ctx, decision, ports=ports)
        return True
    if decision.action == "escalated_base_branch_red":
        _apply_escalated_base_branch_red(ctx, decision, ports=ports)
        return True
    plan = _policy.plan_blocked_action(
        decision.action,
        ctx.active.core.base_branch,
        ctx.config.max_review_timeout_retries,
        decision.outcome,
    )
    if plan is None:
        return False
    if plan.kind == "hold":
        _apply_blocked_hold(
            ctx.active,
            ctx.config,
            ctx.active_task,
            plan.comment,
            extra_label=plan.extra_label,
            outcome=decision.outcome,
            ports=ports,
        )
    else:
        _apply_escalation(
            ctx.active, ctx.config, plan.comment, ctx.active_task, ports=ports
        )
    return True


def _handle_special_retry(
    ctx: _CompletionContext,
    decision: CompletedWorktreeDecision,
    *,
    ports: GcRuntimePorts | None = None,
) -> _BackoffRetryReservation | None:
    if decision.action == "completed_no_commits":
        if ctx.run_state is not None:
            retry = _apply_early_death_retry(
                ctx.active,
                ctx.active_task,
                ctx.config,
                ctx.run_state,
                ctx.now,
                ctx.open_prs,
                ctx.on_early_death_requeue,
                ports=ports,
            )
            if retry is not None:
                return retry
        _apply_escalation(
            ctx.active,
            ctx.config,
            _policy.no_commits_escalation_comment(ctx.active.core.base_branch),
            ctx.active_task,
            ports=ports,
        )
        return None
    if decision.action == "blocked_review_timeout" and ctx.run_state is not None:
        return _apply_review_timeout_retry(
            ctx.active,
            ctx.active_task,
            ctx.config,
            ctx.run_state,
            ctx.now,
            ctx.open_prs,
            ctx.on_review_timeout_requeue,
            ports=ports,
        )
    return None


def _apply_special_completed_action(
    ctx: _CompletionContext,
    decision: CompletedWorktreeDecision,
    usage: Usage | None,
    *,
    ports: GcRuntimePorts | None = None,
) -> CompletionEvent | None:
    if retry_event := _handle_special_retry(ctx, decision, ports=ports):
        return _policy.retry_completion_event(ctx.active, retry_event, usage)
    if decision.action == "not_needed":
        return _finalize_not_needed_worktree(
            ctx.active,
            ctx.active_task,
            ctx.config,
            ctx.dispatch_not_needed_review,
            ports=ports,
        )
    if (
        decision.action == "completed_no_commits"
        or _dispatch_terminal_or_blocked_action(ctx, decision, ports=ports)
    ):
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
    *,
    ports: GcRuntimePorts | None = None,
) -> WorktreeCompletion | None:
    event = _policy.token_limit_exceeded_event(
        ctx.active, ctx.config.max_tokens_per_task, usage, decision
    )
    if event is None:
        return None
    assert isinstance(usage, Usage)
    _apply_escalation(
        ctx.active,
        ctx.config,
        _policy.token_limit_escalation_comment(ctx.config.max_tokens_per_task, usage),
        ports=ports,
    )
    return event


def _apply_completed_decision(
    ctx: _CompletionContext,
    decision: CompletedWorktreeDecision,
    *,
    ports: GcRuntimePorts | None = None,
) -> CompletionEvent:
    usage = _collect_completed_usage(ctx.active, ctx.config)
    if hold := fresh_external_hold(ctx.active, ctx.config, "completion"):
        return hold.event()
    if hold_event := _policy.completion_hold_event(ctx, decision, usage):
        return hold_event
    if special := _apply_special_completed_action(ctx, decision, usage, ports=ports):
        return special
    if token_event := _check_token_limit_exceeded(ctx, usage, decision, ports=ports):
        return token_event
    return WorktreeCompletion(
        issue_number=ctx.active.core.issue_number,
        worktree_path=ctx.active.core.worktree_path,
        action=cast(WorktreeCompletionAction, decision.action),
        usage=usage,
        subtask_id=decision.subtask_id,
        commit_sha=(
            _apply_done_worktree_cleanup(ctx, ports=ports) or decision.commit_sha
            if ctx.config.apply
            else decision.commit_sha
        ),
    )


def _apply_completed_worktree_outcome(
    active: ActiveWorktree,
    decision: CompletedWorktreeDecision,
    config: DispatcherConfig,
    active_task: TaskMetadata | None = None,
    dispatch_not_needed_review: NotNeededReviewDispatcher | None = None,
    progress: CompletionProgress | RunState | None = None,
    *,
    ports: GcRuntimePorts | None = None,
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
            _effective_ports(ports).save_run_state,
        )
    ctx = _policy.build_completion_context(
        active,
        active_task,
        config,
        dispatch_not_needed_review,
        run_state,
        resolved,
        time.time(),
    )
    try:
        return _apply_completed_decision(ctx, decision, ports=ports)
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
    ports: GcRuntimePorts | None = None,
    **kwargs: Any,
) -> CompletionEvent:
    resolved = _resolve_completion_progress(
        progress, kwargs, "_finalize_completed_worktree"
    )
    run_state = cast(RunState | None, vars(resolved)["run_state"])
    repo_root = Path(config.worktree_root).parent if config.worktree_root else None
    decision = _policy.decide_completed_worktree_outcome(
        active,
        active_task,
        repo_root,
        forge=config.resolved_forge,
        run_state=run_state,
        issue=issue,
        open_prs=resolved.open_prs,
        ports=_effective_ports(ports),
        deps=CompletionDecisionDeps(
            prior_merge_fn=_prior_merge_decision,
            verify_outcome_fn=_verify_outcome,
            remote_sha_fn=remote_branch_commit_sha_if_ahead,
            run_git_fn=run_git,
            detect_commits_fn=lambda a, r: _detect_worktree_commits(a, r, ports=ports),
            gc_cache=gc_cache,
            max_review_timeout_retries=config.max_review_timeout_retries,
        ),
    )
    return _apply_completed_worktree_outcome(
        active,
        decision,
        config,
        active_task,
        dispatch_not_needed_review,
        resolved,
        ports=ports,
    )


def _collect_completed_usage(
    active: ActiveWorktree, config: DispatcherConfig
) -> Usage | None:
    target = config.dispatch_target
    usage = target.collect_usage(_active_dispatch_handle(active)) if target else None
    return usage if isinstance(usage, Usage) else None


def _finalize_not_needed_worktree(
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    config: DispatcherConfig,
    dispatch_not_needed_review: NotNeededReviewDispatcher | None = None,
    *,
    ports: GcRuntimePorts | None = None,
) -> CompletionEvent:
    if hold := fresh_external_hold(active, config, "completion"):
        return hold.event()
    subtask_id = active_task.subtask_id if active_task else ""
    is_dirty = (
        _decide_not_needed_dirty_worktree(active)
        if ports is None
        else _decide_not_needed_dirty_worktree(active, ports=ports)
    )
    if is_dirty and not _is_handoff_ready(active):
        return _policy.task_completion_event(
            active, subtask_id, "completion_skipped_dirty_worktree"
        )
    if not config.apply:
        return _policy.task_completion_event(active, subtask_id, "not_needed")
    if hold := fresh_external_hold(active, config, "completion"):
        return hold.event()
    eff = _effective_ports(ports)
    if not eff.worktree_has_uncommitted_changes(active.core.worktree_path):
        if hold := fresh_external_hold(active, config, "completion"):
            return hold.event()
        eff.remove_worktree(active.core.worktree_path)
    if not isinstance(config.dispatch_target, ClaudeCodeCloudRoutineDispatchTarget):
        transition_status_label(
            config.resolved_forge,
            active.core.issue_number,
            StatusLabel.NOT_NEEDED,
            PRIMARY_STATUS_LABELS,
        )
        confirm_not_needed_close(config.resolved_forge, active.core.issue_number)
        return _policy.task_completion_event(active, subtask_id, "not_needed")
    config.resolved_forge.remove_label(
        active.core.issue_number, StatusLabel.IN_PROGRESS
    )
    if dispatch_not_needed_review is None:
        raise RuntimeError("not-needed review dispatcher is not configured")
    dispatch_not_needed_review(active.core.issue_number, subtask_id, config)
    return _policy.task_completion_event(
        active, subtask_id, "not_needed_review_dispatched"
    )


def _is_worktree_complete(
    active: ActiveWorktree,
    config: DispatcherConfig,
    *,
    ports: GcRuntimePorts | None = None,
) -> bool:
    if _is_handoff_ready(active):
        return True
    if _policy.is_worktree_complete_ineligible(active):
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
    return not _effective_ports(ports).is_process_alive(active.launch.pid)
