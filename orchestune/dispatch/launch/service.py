"""起動候補の選定・スロット予約・バッチ起動ループ・永続化の実行処理。"""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING

from orchestune.claim.contracts import (
    ClaimOutcome,
    ClaimRequest,
    OwnerKind,
)
from orchestune.dispatch.cost_model import CostModel, build_cost_model
from orchestune.dispatch.launch.attempts import (
    LaunchOutcomeUnknown,
    prepare_journaled_target,
)
from orchestune.dispatch.launch.plan import (
    ClaimFn as ClaimFn,
)
from orchestune.dispatch.launch.plan import (
    LaunchCommitted as LaunchCommitted,
)
from orchestune.dispatch.launch.plan import (
    LaunchContext as LaunchContext,
)
from orchestune.dispatch.launch.plan import (
    LaunchingSubject,
    TTask,
    _BatchEnv,
    _BatchLaunchCtx,
    _build_duplicate_skip_message,
    _idempotent_commit,
    _resolve_launch_failure_transition,
)
from orchestune.dispatch.launch.plan import (
    TaskLaunchPlan as TaskLaunchPlan,
)
from orchestune.dispatch.launch.plan import (
    _build_active_worktree_from_launch as _build_active_worktree_from_launch,
)
from orchestune.dispatch.launch.plan import (
    _decide_duplicate_candidates as _decide_duplicate_candidates,
)
from orchestune.dispatch.launch.plan import (
    _decide_invalid_footprint_tasks as _decide_invalid_footprint_tasks,
)
from orchestune.dispatch.launch.plan import (
    _decide_task_launch_plan as _decide_task_launch_plan,
)
from orchestune.dispatch.launch.plan import (
    _decide_yaml_error_tasks as _decide_yaml_error_tasks,
)
from orchestune.dispatch.launch.plan import (
    _resolve_claim_failure_launch_result as _resolve_claim_failure_launch_result,
)
from orchestune.dispatch.launch.plan import (
    _with_claim_identity as _with_claim_identity,
)
from orchestune.dispatch.launch.state import (
    DuplicateCandidateDecision as DuplicateCandidateDecision,
)
from orchestune.dispatch.launch.state import (
    _emit_batch_hold as _emit_batch_hold,
)
from orchestune.dispatch.launch.state import (
    _get_stack_eligible_tasks as _get_stack_eligible_tasks,
)
from orchestune.dispatch.launch.state import (
    _is_pr_duplicate_update as _is_pr_duplicate_update,
)
from orchestune.dispatch.launch.state import (
    _is_task_stack_eligible as _is_task_stack_eligible,
)
from orchestune.dispatch.launch.state import (
    _launch_attribution as _launch_attribution,
)
from orchestune.dispatch.launch.state import (
    _launch_context_for as _launch_context_for,
)
from orchestune.dispatch.launch.state import (
    _read_issue_for_counters as _read_issue_for_counters,
)
from orchestune.dispatch.launch.state import (
    _record_failed_launch_phase as _record_failed_launch_phase,
)
from orchestune.dispatch.launch.state import (
    _record_failure_reason as _record_failure_reason,
)
from orchestune.dispatch.launch.state import (
    _sync_claim_reservation_into_run_state as _sync_claim_reservation_into_run_state,
)
from orchestune.dispatch.launch.state import (
    _waits_for_usage_limit as _waits_for_usage_limit,
)
from orchestune.dispatch.launch.state import (
    with_launch,
    with_launch_phase,
)
from orchestune.dispatch.recovery.counters import launch_with_recovery_counters
from orchestune.dispatch.worktree import LaunchResult, _launch_on_prepared_worktree
from orchestune.issue_parsing import (
    backfill_launch_history,
    launch_history_from_body,
    launch_history_in_window,
)
from orchestune.labels import StatusLabel
from orchestune.ledger.escalation import apply_human_review_escalation
from orchestune.ledger.run_state import RunState, save_run_state
from orchestune.ledger.status_labels import transition_status_label
from orchestune.models import PrRecord
from orchestune.task_metadata import TaskMetadata

if TYPE_CHECKING:
    from orchestune.dispatch.config.model import DispatcherConfig
    from orchestune.dispatch.targets import DispatchTarget


def _apply_duplicate_skip(
    decisions: Sequence[DuplicateCandidateDecision[TTask]],
    config: DispatcherConfig,
) -> list[TTask]:
    """decide層が判定した重複候補をstatus:blocked-human-reviewへ遷移させ、
    重複でないタスクのみを起動候補として返す。"""
    valid_candidate_tasks = []
    for decision in decisions:
        task = decision.task
        if decision.is_duplicate and decision.existing_pr:
            message = _build_duplicate_skip_message(
                task.issue_number, decision.existing_pr
            )
            print(message, file=sys.stderr)
            if config.apply:
                apply_human_review_escalation(
                    task.issue_number,
                    task.status_labels,
                    message,
                    forge=config.resolved_forge,
                )
        else:
            valid_candidate_tasks.append(task)
    return valid_candidate_tasks


def _apply_yaml_error_blocking(
    yaml_error_tasks: Sequence[TaskMetadata], config: DispatcherConfig
) -> None:
    for task in yaml_error_tasks:
        transition_status_label(
            config.resolved_forge,
            task.issue_number,
            StatusLabel.BLOCKED,
            (StatusLabel.QUEUED,),
        )
        config.resolved_forge.add_comment(
            task.issue_number,
            "YAMLのパースに失敗したため、タスクをブロックしました。フォーマットを確認してください。",
        )


def _apply_invalid_footprint_blocking(
    invalid_footprint_tasks: Sequence[TaskMetadata], config: DispatcherConfig
) -> None:
    for task in invalid_footprint_tasks:
        transition_status_label(
            config.resolved_forge,
            task.issue_number,
            StatusLabel.BLOCKED_HUMAN_REVIEW,
            (StatusLabel.QUEUED,),
        )
        detail = f": {task.footprint_error}" if task.footprint_error else ""
        config.resolved_forge.add_comment(
            task.issue_number,
            f"footprint が不正なため、タスクを人間のレビュー待ちにしました{detail}。Issue 本文の footprint を修正してください。",
        )


def _persist_launch_history_batch(
    now: float, count: int, config: DispatcherConfig
) -> None:
    if count <= 0:
        return
    issue = config.resolved_forge.get_issue(config.parent_issue_number)
    if issue is None:
        return
    merged = launch_history_in_window(
        launch_history_from_body(issue.body), now, config.window_seconds
    )
    merged.extend([now] * count)
    patched_body = backfill_launch_history(issue.body, sorted(merged))
    if patched_body is not None:
        config.resolved_forge.update_issue_body(
            config.parent_issue_number, patched_body
        )


def _persist_launch_history(now: float, config: DispatcherConfig) -> None:
    """#514: 今回の起動タイムスタンプを親Issue本文へ起動前に追記する（スロット予約）。"""
    _persist_launch_history_batch(now, 1, config)


def _release_launch_reservations_batch(
    now: float, count: int, config: DispatcherConfig
) -> None:
    if count <= 0:
        return
    try:
        issue = config.resolved_forge.get_issue(config.parent_issue_number)
        if issue is None:
            return
        remaining = launch_history_from_body(issue.body)
        removed = 0
        while removed < count and now in remaining:
            remaining.remove(now)
            removed += 1
        if removed == 0:
            return
        patched_body = backfill_launch_history(issue.body, sorted(remaining))
        if patched_body is not None:
            config.resolved_forge.update_issue_body(
                config.parent_issue_number, patched_body
            )
    except Exception as e:  # noqa: BLE001 - boundary: Git/Forge and launch-state persistence failures preserve the safe launch decision
        print(
            f"Warning: failed to release the launch reservation in parent issue "
            f"#{config.parent_issue_number}: {e}",
            file=sys.stderr,
        )


def _release_launch_reservation(now: float, config: DispatcherConfig) -> None:
    """#519: _persist_launch_historyで確保した予約を1件分解放する。"""
    _release_launch_reservations_batch(now, 1, config)


@contextmanager
def _launch_reservation(
    now: float, config: DispatcherConfig, issue_number: int | None = None
) -> Iterator[Callable[[], None] | None]:
    try:
        _persist_launch_history(now, config)
    except Exception as e:  # noqa: BLE001 - boundary: Git/Forge and launch-state persistence failures preserve the safe launch decision
        target = f"issue #{issue_number}" if issue_number is not None else "task"
        print(
            f"Warning: skipping launch of {target}: failed to "
            f"reserve a launch slot in parent issue "
            f"#{config.parent_issue_number}: {e}",
            file=sys.stderr,
        )
        yield None
        return

    committed = False

    def commit() -> None:
        nonlocal committed
        committed = True

    try:
        yield commit
    finally:
        if not committed:
            _release_launch_reservation(now, config)


@contextmanager
def _batch_launch_reservations(
    now: float, count: int, config: DispatcherConfig
) -> Iterator[Callable[[], None] | None]:
    try:
        _persist_launch_history_batch(now, count, config)
    except Exception as e:  # noqa: BLE001 - boundary: Git/Forge and launch-state persistence failures preserve the safe launch decision
        print(
            f"Warning: skipping batch launch: failed to reserve {count} launch "
            f"slot(s) in parent issue #{config.parent_issue_number}: {e}",
            file=sys.stderr,
        )
        yield None
        return

    committed_count = 0

    def commit_one() -> None:
        nonlocal committed_count
        committed_count += 1

    try:
        yield commit_one
    finally:
        uncommitted = count - committed_count
        if uncommitted > 0:
            _release_launch_reservations_batch(now, uncommitted, config)


def _handle_launch_failure(
    task: TaskMetadata, launch, config: DispatcherConfig
) -> None:
    target_label, old_labels, comment = _resolve_launch_failure_transition(task, launch)
    if target_label is StatusLabel.BLOCKED_HUMAN_REVIEW:
        transition_status_label(
            config.resolved_forge,
            task.issue_number,
            StatusLabel.BLOCKED_HUMAN_REVIEW,
            old_labels,
        )
    else:
        transition_status_label(
            config.resolved_forge,
            task.issue_number,
            StatusLabel.BLOCKED,
            old_labels,
        )
    config.resolved_forge.add_comment(task.issue_number, comment)


def _record_successful_launch(
    task: TaskMetadata,
    plan: TaskLaunchPlan,
    launch,
    run_state: RunState,
    now: float,
    config: DispatcherConfig,
    open_prs: Sequence[PrRecord] | None,
    on_launch_committed: LaunchCommitted | None = None,
    *,
    cost_model: CostModel | None = None,
) -> None:
    kwargs = {"cost_model": cost_model} if cost_model is not None else {}
    active = _build_active_worktree_from_launch(
        task, plan, launch, run_state, now, config, **kwargs
    )
    run_state.active_worktrees[str(task.issue_number)] = active
    run_state.launch_history.append(now)
    reclaim_record = run_state.task_reclaim_counts.get(task.issue_number)
    if reclaim_record is not None:
        for attr in (
            "pending",
            "early_death_retry_pending",
            "usage_limit_retry_pending",
        ):
            if getattr(reclaim_record, attr):
                setattr(reclaim_record, attr, False)
    save_run_state(
        run_state, config.run_state_path, now=now,
        launch_window_seconds=config.window_seconds, open_prs=open_prs,
    )  # fmt: skip
    if on_launch_committed is not None:
        on_launch_committed(active)
    if getattr(launch, "claim_id", None) is None:
        old = (
            label
            for label in (StatusLabel.QUEUED, StatusLabel.BLOCKED)
            if label in task.status_labels
        )
        transition_status_label(
            config.resolved_forge, task.issue_number, StatusLabel.IN_PROGRESS, old
        )


def _write_launching_phase(
    subject: LaunchingSubject,
    run_state: RunState,
    config: DispatcherConfig,
    now: float | None = None,
    open_prs: Sequence[PrRecord] | None = None,
) -> LaunchResult | None:
    run_state.active_worktrees[subject.key] = with_launch_phase(
        with_launch(
            subject.active_entry,
            launch_with_recovery_counters(
                subject.active_entry.launch,
                subject.issue,
                task_forced_serial=subject.task_forced_serial,
            ),
        ),
        "launching",
    )
    try:
        save_run_state(
            run_state, config.run_state_path, now=now,
            launch_window_seconds=config.window_seconds, open_prs=open_prs,
        )  # fmt: skip
        return None
    except Exception as exc:  # noqa: BLE001 - boundary: Git/Forge and launch-state persistence failures preserve the safe launch decision
        run_state.active_worktrees[subject.key] = subject.active_entry
        print(
            f"Holding launch of issue #{subject.issue_number}: failed to persist launching phase: {exc}",
            file=sys.stderr,
        )
        return replace(
            subject.held, error_message=f"failed to persist launching phase: {exc}"
        )


def _persist_launching_phase(
    issue_number: int,
    outcome: ClaimOutcome,
    run_state: RunState,
    config: DispatcherConfig,
    now: float | None = None,
    open_prs: Sequence[PrRecord] | None = None,
    task_forced_serial: bool = False,
) -> LaunchResult | None:
    """#964: provider呼出直前にlaunch_phase="launching"を永続化する。"""
    active_entry = run_state.active_worktrees.get(str(issue_number))
    if active_entry is None:
        return None
    held = LaunchResult(
        issue_number=issue_number, branch=outcome.branch or "",
        worktree_path=str(outcome.worktree_path or ""), pid=None, launched=False, held=True,
    )  # fmt: skip
    issue, reason = _read_issue_for_counters(issue_number, config)
    if issue is None:
        print(f"Holding launch of issue #{issue_number}: {reason}", file=sys.stderr)
        return replace(held, error_message=reason)
    subject = LaunchingSubject(
        issue_number=issue_number, key=str(issue_number), active_entry=active_entry,
        held=held, issue=issue, task_forced_serial=task_forced_serial,
    )  # fmt: skip
    return _write_launching_phase(subject, run_state, config, now, open_prs)


def _commit_planned_launch(
    task: TTask,
    outcome: ClaimOutcome,
    target: DispatchTarget,
    plan: TaskLaunchPlan[TTask],
    config: DispatcherConfig,
) -> LaunchResult | None:
    assert outcome.worktree_path is not None
    assert outcome.branch is not None
    try:
        launch = _launch_on_prepared_worktree(
            task, outcome.branch, outcome.worktree_path, target, outcome.base_ref,
            execution_selection=plan.execution_selection,
            launch_context=_launch_context_for(config, task),
        )  # fmt: skip
    except LaunchOutcomeUnknown as exc:
        print(
            f"Holding launch of issue #{plan.task.issue_number}: {exc}; reconcile durable attempt on next cycle",
            file=sys.stderr,
        )
        return None

    return _with_claim_identity(launch, outcome)


def _try_planned_launch(
    plan: TaskLaunchPlan[TTask],
    target: DispatchTarget,
    config: DispatcherConfig,
    run_state: RunState,
    claim_fn: ClaimFn,
    now: float | None = None,
    open_prs: Sequence[PrRecord] | None = None,
) -> LaunchResult | None:
    """#943: worktree/所有権の取得をclaim_task（owner_kind=dispatch）経由に一本化する。"""
    task = plan.task
    request = ClaimRequest(
        issue_number=task.issue_number, owner_kind=OwnerKind.DISPATCH,
        state_path=config.run_state_path, worktree_root=config.worktree_root,
        branch_prefix=plan.branch_prefix,
    )  # fmt: skip
    outcome = claim_fn(request, plan.base_branch_for_launch or "origin/main")
    if outcome.claim_id is not None:
        _sync_claim_reservation_into_run_state(run_state, config, task.issue_number)

    if not outcome.success:
        return _resolve_claim_failure_launch_result(plan, outcome)

    assert outcome.worktree_path is not None
    assert outcome.branch is not None

    hold = _persist_launching_phase(
        task.issue_number, outcome, run_state, config, now=now, open_prs=open_prs,
        task_forced_serial=StatusLabel.FORCE_SERIAL in task.status_labels,
    )  # fmt: skip
    if hold is not None:
        return hold

    return _commit_planned_launch(task, outcome, target, plan, config)


def _record_launched_task(
    plan: TaskLaunchPlan[TTask],
    launch: LaunchResult | None,
    env: _BatchEnv,
    commit: Callable[[], None],
    emit: Callable[..., None],
) -> tuple[TTask | None, str | None]:
    assert env.config.dispatch_target is not None
    if launch is None:
        emit("unknown", reason="provider outcome unknown")
        env.ledger.launch_history.append(env.now)
        return None, "provider outcome unknown"
    if launch.held is True:
        emit("held", reason=launch.error_message)
        return None, (launch.error_message or "").strip() or "launch held"
    if not launch.launched:
        emit("failed", reason="provider launch failed; see stderr")
        _record_failed_launch_phase(
            plan.task.issue_number,
            env.ledger,
            env.config,
            now=env.now,
            open_prs=env.open_prs,
        )
        _handle_launch_failure(plan.task, launch, env.config)
        return None, (
            launch.error_message or ""
        ).strip() or "provider launch failed; see stderr"
    commit()
    _commit_task_launch(
        plan, launch, env.ledger, env.now, env.config, env.open_prs,
        env.on_launch_committed, cost_model=env.cost_model,
    )  # fmt: skip
    emit("launched", reason=f"target={env.config.dispatch_target.target_name}")
    return plan.task, None


def _run_single_launch_with_commit(
    plan: TaskLaunchPlan[TTask],
    env: _BatchEnv,
    commit: Callable[[], None],
    emit: Callable[..., None],
) -> TTask | None:
    target = prepare_journaled_target(plan, env.ledger, env.now, env.config, commit)
    if target is None:
        emit("held", reason="durable attempt recovery hold")
        _record_failure_reason(
            env.failure_reasons, plan.task.issue_number, "durable attempt recovery hold"
        )
        return None
    launch = _try_launch_with_progress(
        plan, target, env.config, env.ledger, env.claim_fn,
        now=env.now, open_prs=env.open_prs,
    )  # fmt: skip
    task, reason = _record_launched_task(plan, launch, env, commit, emit)
    if reason is not None:
        _record_failure_reason(env.failure_reasons, plan.task.issue_number, reason)
    return task


def _apply_single_task_launch(
    plan: TaskLaunchPlan[TTask],
    run_state: RunState,
    now: float,
    config: DispatcherConfig,
    claim_fn: ClaimFn,
    open_prs: Sequence[PrRecord] | None,
    on_launch_committed: LaunchCommitted | None,
    failure_reasons: dict[int, str] | None = None,
    *,
    batch_ctx: _BatchLaunchCtx | None = None,
) -> TTask | None:
    assert config.dispatch_target is not None
    emit = partial(
        config.progress.emit, "task_launch", task_issue=plan.task.issue_number
    )
    if _waits_for_usage_limit(plan, run_state, now, config):
        _emit_batch_hold(plan, config, "session usage limit wait", failure_reasons)
        return None
    emit("started")
    env = _BatchEnv(
        run_state, now, config, claim_fn, open_prs, on_launch_committed,
        failure_reasons, batch_ctx.cost_model if batch_ctx is not None else None,
    )  # fmt: skip
    if batch_ctx is not None:
        return _run_single_launch_with_commit(
            plan, env, _idempotent_commit(batch_ctx.commit), emit
        )
    with _launch_reservation(
        now, config, issue_number=plan.task.issue_number
    ) as commit:
        if commit is None:
            emit("held", reason="launch reservation failed")
            _record_failure_reason(
                failure_reasons, plan.task.issue_number, "launch reservation failed"
            )
            return None
        return _run_single_launch_with_commit(plan, env, commit, emit)


def _try_launch_with_progress(
    plan, target, config, run_state, claim_fn, *, now, open_prs
):
    try:
        return _try_planned_launch(
            plan, target, config, run_state, claim_fn, now=now, open_prs=open_prs
        )
    except Exception:
        config.progress.emit(
            "task_launch", "unknown", task_issue=plan.task.issue_number,
            reason="launch procedure failed; outcome unconfirmed",
        )  # fmt: skip
        raise


def _commit_task_launch(
    plan, launch, run_state, now, config, open_prs, on_launch_committed,
    *, cost_model: CostModel | None = None,
):  # fmt: skip
    try:
        kwargs = {"cost_model": cost_model} if cost_model is not None else {}
        _record_successful_launch(
            plan.task, plan, launch, run_state, now, config,
            open_prs, on_launch_committed, **kwargs,
        )  # fmt: skip
    except Exception:
        config.progress.emit(
            "task_launch", "unknown", task_issue=plan.task.issue_number,
            reason="launch occurred; persistence or label update failed",
        )  # fmt: skip
        raise


def _run_batch_launch_loop(
    launchable: Sequence[TaskLaunchPlan[TTask]],
    env: _BatchEnv,
    commit_one: Callable[[], None],
) -> tuple[list[TTask], bool]:
    actually_selected: list[TTask] = []
    needs_final_save = False
    batch_ctx = _BatchLaunchCtx(commit=commit_one, cost_model=env.cost_model)
    for plan in launchable:
        prev_len = len(env.ledger.launch_history)
        task = _apply_single_task_launch(
            plan, env.ledger, env.now, env.config, env.claim_fn,
            env.open_prs, env.on_launch_committed, env.failure_reasons,
            batch_ctx=batch_ctx,
        )  # fmt: skip
        if task is not None:
            actually_selected.append(task)
        elif len(env.ledger.launch_history) > prev_len:
            needs_final_save = True
    return actually_selected, needs_final_save


def _apply_task_launches(
    plans: Sequence[TaskLaunchPlan[TTask]],
    run_state: RunState,
    now: float,
    config: DispatcherConfig,
    open_prs: Sequence[PrRecord] | None = None,
    on_launch_committed: LaunchCommitted | None = None,
    *,
    claim_fn: ClaimFn,
    failure_reasons: dict[int, str] | None = None,
) -> list[TTask]:
    if not plans:
        return []
    cost_model = build_cost_model(run_state)
    launchable = [
        p for p in plans if not _waits_for_usage_limit(p, run_state, now, config)
    ]
    for plan in plans:
        if plan not in launchable:
            _emit_batch_hold(plan, config, "session usage limit wait", failure_reasons)
    if not launchable:
        return []
    env = _BatchEnv(
        run_state, now, config, claim_fn,
        open_prs, on_launch_committed, failure_reasons, cost_model,
    )  # fmt: skip
    with _batch_launch_reservations(now, len(launchable), config) as commit_one:
        if commit_one is None:
            for plan in launchable:
                _emit_batch_hold(
                    plan, config, "launch reservation failed", failure_reasons
                )
            return []
        actually_selected, needs_final_save = _run_batch_launch_loop(
            launchable, env, commit_one
        )
    if needs_final_save:
        save_run_state(
            run_state, config.run_state_path, now=now,
            launch_window_seconds=config.window_seconds, open_prs=open_prs,
        )  # fmt: skip
    return actually_selected


def _launch_selected_tasks(ctx: LaunchContext[TTask]) -> list[TTask]:
    """decide+applyの薄いラッパー（呼び出し互換のため維持）。"""
    yaml_error_tasks = _decide_yaml_error_tasks(ctx.candidate_tasks)
    _apply_yaml_error_blocking(yaml_error_tasks, ctx.config)
    invalid_footprint_tasks = _decide_invalid_footprint_tasks(ctx.candidate_tasks)
    _apply_invalid_footprint_blocking(invalid_footprint_tasks, ctx.config)

    plans = _decide_task_launch_plan(ctx.selected, ctx.task_to_base_branch, ctx.config)
    assert ctx.claim_fn is not None
    return _apply_task_launches(
        plans, ctx.run_state, ctx.now, ctx.config,
        open_prs=ctx.open_prs, on_launch_committed=ctx.on_launch_committed,
        claim_fn=ctx.claim_fn, failure_reasons=ctx.failure_reasons,
    )  # fmt: skip
