"""footprint逸脱によるConflict Graph再計算通知と、自動リベース処理。"""

from __future__ import annotations

import logging
import os
import subprocess
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal, Protocol

from orchestune.bounded_limit import exceeds_limit
from orchestune.dag.graph import FootprintConflictChecker
from orchestune.dag.models import FootprintConflict, SubTask
from orchestune.dependencies.policy import (
    DependencyPolicyView,
    decide_stack_target,
)
from orchestune.dispatch import gc as dispatch_gc
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.events import (
    AlreadyForcedSerialDeviation,
    DeviationConflict,
    DeviationEvent,
    ForcedSerialDeviation,
    RecomputedDeviation,
    UnknownSubtaskDeviation,
)
from orchestune.dispatch.execution_profiles import ExecutionSelection
from orchestune.dispatch.launch.state import update_launch, with_launch
from orchestune.dispatch.locks import check_footprint_deviation
from orchestune.dispatch.recovery.counters import merged_recovery_counters
from orchestune.dispatch.rules import ActiveWorktreeRuleOutcome, _RuleExecutionContext
from orchestune.dispatch.worktree import _provision_and_launch
from orchestune.forge import Forge, GitHubForge
from orchestune.infra.git_cli import resolve_local_or_remote_branch, run_git
from orchestune.infra.process_utils import (
    default_ci_command,
    file_lock,
    is_process_alive,
)
from orchestune.integrator.ci_execution import run_ci_stages
from orchestune.issue_parsing import backfill_recovery_counters
from orchestune.labels import StatusLabel
from orchestune.ledger.completion_reservations import completion_reservation_status
from orchestune.ledger.run_state import ActiveWorktree, RunState, save_run_state
from orchestune.ledger.status_labels import transition_status_label
from orchestune.task_metadata import TaskMetadata

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RebaseContext:
    """State shared by automatic rebase decision and application steps."""

    active: ActiveWorktree
    active_task: TaskMetadata | None
    key: str
    run_state: RunState
    dependencies: DependencyPolicyView
    config: DispatcherConfig


@dataclass(frozen=True)
class PendingAutoRebase:
    """Auto-rebase task prepared inside run_state.lock for unlocked execution."""

    key: str
    issue_number: int
    worktree_path: str
    branch: str
    parent_branch: str
    resolved_parent: str
    active_snapshot: ActiveWorktree
    active_task: TaskMetadata
    config: DispatcherConfig


@dataclass(frozen=True)
class AutoRebaseOutcome:
    """Result of an unlocked auto-rebase + CI + relaunch execution."""

    succeeded: bool
    rebased: ActiveWorktree | None = None
    error: Exception | None = None


_DEFERRED_REBASES: ContextVar[list[PendingAutoRebase] | None] = ContextVar(
    "_deferred_auto_rebases", default=None
)
_LAST_RESOLVED_REBASE_PARENT: ContextVar[tuple[str, str, str] | None] = ContextVar(
    "_last_resolved_rebase_parent", default=None
)


@contextmanager
def collect_deferred_auto_rebases() -> Iterator[list[PendingAutoRebase]]:
    """Collect auto-rebases during a locked cycle so CI runs after lock release."""
    pending: list[PendingAutoRebase] = []
    token = _DEFERRED_REBASES.set(pending)
    try:
        yield pending
    finally:
        _DEFERRED_REBASES.reset(token)


def notify_recompute(
    conflict: FootprintConflict,
    work_summary: str,
    parent_issue_number: int,
    apply: bool,
    issue_number_by_subtask_id: dict[str, int],
    forge: Forge | None = None,
) -> list[str]:
    detail = (
        "footprint逸脱によるConflict Graph再計算が発生しました。\n\n"
        f"- 発覚したサブタスク: {conflict.subtask_id}\n"
        f"- 競合相手のサブタスク: {conflict.other_subtask_id}\n"
        f"- 競合理由: {conflict.reason}\n"
        f"- 対象resource: {', '.join(conflict.resources) or '(不明)'}\n"
        f"- 結合度スコア: {conflict.similarity:.3f}\n"
        f"- ブロックされるサブタスク: {conflict.blocked_subtask_id}\n"
        f"- 発覚時点までの作業内容: {work_summary}\n"
    )
    bodies = [detail, detail]

    subtask_issue = issue_number_by_subtask_id.get(conflict.subtask_id)
    other_issue = issue_number_by_subtask_id.get(conflict.other_subtask_id)
    blocked_issue = issue_number_by_subtask_id.get(conflict.blocked_subtask_id)

    bodies.append(
        f"[自動記録] サブタスク {conflict.subtask_id} と {conflict.other_subtask_id} の"
        f"間でfootprint逸脱によるConflict Graph再計算が発生しました。\n\n{detail}"
    )

    if apply:
        forge = forge or GitHubForge()
        if subtask_issue is not None:
            forge.add_comment(subtask_issue, detail)
        if other_issue is not None:
            forge.add_comment(other_issue, detail)
        forge.add_comment(parent_issue_number, bodies[-1])
        if blocked_issue is not None:
            transition_status_label(
                forge, blocked_issue, StatusLabel.BLOCKED, (StatusLabel.QUEUED,)
            )
            forge.add_label(blocked_issue, StatusLabel.BLOCKED_RECOMPUTE)

    return bodies


def notify_force_serial(
    subtask_id: str,
    issue_number: int,
    parent_issue_number: int,
    retry_count: int,
    apply: bool,
    forge: Forge | None = None,
) -> str:
    """#200: Conflict Graph再計算の上限超過と強制直列化を通知する。"""
    body = (
        "footprint逸脱によるConflict Graph再計算のリトライ上限に達しました。\n\n"
        f"- サブタスク: {subtask_id}\n"
        f"- 対象Issue: #{issue_number}\n"
        f"- 再計算試行回数: {retry_count}\n\n"
        "ライブロック（チャーン）を防ぐため、このサブタスクを単独で直列実行する"
        "フォールバックに切り替えます。新規タスクのdispatchは、このサブタスクが"
        "完了するまで一時停止します。\n"
    )
    if apply:
        forge = forge or GitHubForge()
        forge.add_comment(parent_issue_number, body)
    return body


def _build_subtasks_for_recompute(
    derived_inputs: tuple[SubTask, ...],
) -> dict[str, SubTask]:
    return {subtask.id: subtask for subtask in derived_inputs if subtask.id}


@dataclass
class FootprintDeviationDecision:
    action: Literal[
        "already_forced_serial",
        "skipped_unknown_subtask",
        "forced_serial",
        "recomputed",
    ]
    subtask_id: str = ""
    recompute_count: int = 0
    conflicts: list[FootprintConflict] = field(default_factory=list)


def _persist_recovery_counters(
    active: ActiveWorktree, config: DispatcherConfig
) -> None:
    """#513: recompute_count/forced_serialをIssue本文のFootprintフェンスへ
    書き戻す。`run_state.json`消失時、自己修復（`dispatch_recovery.py`の
    `recovery_counters_from_body`）がここから復元する。

    逸脱イベント発生時（Conflict Graph再計算・forced_serial遷移）にのみ呼ばれるため、
    毎ディスパッチサイクルではなく、頻度としては`notify_recompute`/
    `notify_force_serial`のコメント投稿と同程度——追加のAPI呼び出しは
    このイベントに比例する。

    #1280: 取得済みの現在本文のcounterと実行側のcounterをmax / ORで合わせて
    書き戻し、既知の永続値を小さくしない（古い実行側の値で上書きしない）。
    """
    issue = config.resolved_forge.get_issue(active.core.issue_number)
    if issue is None:
        return
    recompute_count, forced_serial = merged_recovery_counters(issue, active.launch)
    patched_body = backfill_recovery_counters(
        issue.body, recompute_count, forced_serial
    )
    if patched_body is not None:
        config.resolved_forge.update_issue_body(active.core.issue_number, patched_body)


def _decide_footprint_deviation_outcome(
    active: ActiveWorktree,
    deviated: list[str],
    tasks_by_issue: Mapping[int, TaskMetadata],
    config: DispatcherConfig,
    derived_inputs: tuple[SubTask, ...],
) -> FootprintDeviationDecision:
    """#192/#200: footprint逸脱への対応方針を判定する（githubへの通知・
    active/run_stateの変更は行わない）。Conflict Graph再計算自体は純粋な計算のためここに含む。

    既に強制直列化済みなら何もしない（チャーン防止）。リトライ上限超過なら
    強制直列化にフォールバックし、それ以外はConflict Graph再計算を行う。
    """
    if active.launch.forced_serial:
        return FootprintDeviationDecision(action="already_forced_serial")

    active_task = tasks_by_issue.get(active.core.issue_number)
    if active_task is None or not active_task.subtask_id:
        return FootprintDeviationDecision(action="skipped_unknown_subtask")

    # The next recomputation would exceed the allowed retry count.
    if exceeds_limit(active.launch.recompute_count + 1, config.max_recompute_retries):
        return FootprintDeviationDecision(
            action="forced_serial",
            subtask_id=active_task.subtask_id,
            recompute_count=active.launch.recompute_count,
        )

    merged_footprint = tuple(
        dict.fromkeys([*active.core.declared_footprint, *deviated])
    )
    checker = FootprintConflictChecker(
        _build_subtasks_for_recompute(derived_inputs),
        threshold=config.dag_similarity_threshold,
        ignore_patterns=config.dag_ignore_patterns,
    )
    conflicts = checker.check(
        active_task.subtask_id,
        updated_footprint=merged_footprint,
    )
    return FootprintDeviationDecision(
        action="recomputed",
        subtask_id=active_task.subtask_id,
        conflicts=list(conflicts),
    )


def _apply_forced_serial_event(
    active: ActiveWorktree,
    decision: FootprintDeviationDecision,
    config: DispatcherConfig,
) -> int:
    notify_force_serial(
        decision.subtask_id,
        active.core.issue_number,
        config.parent_issue_number,
        decision.recompute_count,
        apply=config.apply,
        forge=config.resolved_forge,
    )
    if config.apply:
        updated = with_launch(active, replace(active.launch, forced_serial=True))
        _persist_recovery_counters(updated, config)
        config.resolved_forge.add_label(
            active.core.issue_number, StatusLabel.FORCE_SERIAL
        )
        update_launch(
            active, replace(active.launch, forced_serial=updated.launch.forced_serial)
        )
    return decision.recompute_count


def _apply_recomputed_event(
    active: ActiveWorktree,
    deviated: list[str],
    decision: FootprintDeviationDecision,
    issue_number_by_subtask_id: dict[str, int],
    config: DispatcherConfig,
) -> tuple[DeviationConflict, ...]:
    for conflict in decision.conflicts:
        notify_recompute(
            conflict,
            work_summary=f"{', '.join(deviated)} への逸脱を検知",
            parent_issue_number=config.parent_issue_number,
            apply=config.apply,
            issue_number_by_subtask_id=issue_number_by_subtask_id,
            forge=config.resolved_forge,
        )
    if config.apply:
        updated = with_launch(
            active,
            replace(active.launch, recompute_count=active.launch.recompute_count + 1),
        )
        _persist_recovery_counters(updated, config)
        update_launch(
            active,
            replace(active.launch, recompute_count=updated.launch.recompute_count),
        )
    return tuple(DeviationConflict.from_conflict(c) for c in decision.conflicts)


def _apply_footprint_deviation_outcome(
    active: ActiveWorktree,
    deviated: list[str],
    decision: FootprintDeviationDecision,
    issue_number_by_subtask_id: dict[str, int],
    config: DispatcherConfig,
) -> DeviationEvent:
    common_issue_number = active.core.issue_number
    common_deviated_files = tuple(deviated)
    if decision.action == "already_forced_serial":
        return AlreadyForcedSerialDeviation(
            issue_number=common_issue_number, deviated_files=common_deviated_files
        )
    if decision.action == "skipped_unknown_subtask":
        return UnknownSubtaskDeviation(
            issue_number=common_issue_number, deviated_files=common_deviated_files
        )

    if decision.action == "forced_serial":
        recompute_count = _apply_forced_serial_event(active, decision, config)
        return ForcedSerialDeviation(
            issue_number=common_issue_number,
            deviated_files=common_deviated_files,
            recompute_count=recompute_count,
        )

    conflicts = _apply_recomputed_event(
        active, deviated, decision, issue_number_by_subtask_id, config
    )
    return RecomputedDeviation(
        issue_number=common_issue_number,
        deviated_files=common_deviated_files,
        conflicts=conflicts,
    )


def _handle_footprint_deviation(
    active: ActiveWorktree,
    deviated: list[str],
    tasks_by_issue: Mapping[int, TaskMetadata],
    issue_number_by_subtask_id: dict[str, int],
    config: DispatcherConfig,
    derived_inputs: tuple[SubTask, ...],
) -> DeviationEvent:
    """decide+applyの薄いラッパー（呼び出し互換のため維持）。"""
    decision = _decide_footprint_deviation_outcome(
        active, deviated, tasks_by_issue, config, derived_inputs
    )
    return _apply_footprint_deviation_outcome(
        active, deviated, decision, issue_number_by_subtask_id, config
    )


def _wait_for_process_terminate(pid: int, timeout: float = 5.0) -> None:
    """指定されたPIDのプロセスが終了するまで待機する。"""
    start = time.time()
    while time.time() - start < timeout:
        if not is_process_alive(pid):
            return
        time.sleep(0.1)


def _decide_rebase_target(
    active_task: TaskMetadata | None,
    view: DependencyPolicyView,
) -> str | None:
    """共通policyが安全と判定した依存ブランチだけを返す。"""
    if active_task is None:
        return None
    decision = decide_stack_target(active_task.issue_number, view)
    return decision.target.branch if decision.target is not None else None


def _resolve_rebase_parent(
    parent_branch: str, child_branch: str, worktree_path: str | Path
) -> str | None:
    """Resolve `parent_branch` and return it only when rebase is needed."""
    try:
        resolved_parent = resolve_local_or_remote_branch(
            worktree_path,
            parent_branch,
            prefer_remote=parent_branch.startswith("parent/"),
        )
    except Exception as e:  # noqa: BLE001 - boundary: preserve safe rebase outcome when Git resolution or cleanup fails
        logger.warning(
            f"Failed to resolve branch '{parent_branch}' in {worktree_path}: {e}"
        )
        return None

    try:
        res = run_git(
            ["merge-base", "--is-ancestor", resolved_parent, child_branch],
            cwd=worktree_path,
            check=False,
        )
        if res.returncode == 0:
            return None
        if res.returncode == 1:
            return resolved_parent
        logger.warning(
            f"git merge-base failed with returncode {res.returncode}: {res.stderr.strip()}"
        )
        return None
    except OSError as e:
        logger.warning(f"git merge-base failed with OSError: {e}")
        return None


def _decide_rebase_needed(
    parent_branch: str, child_branch: str, worktree_path: str | Path
) -> bool:
    """`parent_branch`が`child_branch`の祖先でない（＝リベースが必要）かを、
    読み取り専用の`git merge-base --is-ancestor`で判定する。"""
    resolved = _resolve_rebase_parent(parent_branch, child_branch, worktree_path)
    if resolved is not None:
        _LAST_RESOLVED_REBASE_PARENT.set((parent_branch, str(worktree_path), resolved))
        return True
    return False


def _prepare_wip_backup_for_rebase(
    active: ActiveWorktree, config: DispatcherConfig, ctx: RebaseContext
) -> bool:
    if active.launch.pid:
        try:
            os.kill(active.launch.pid, 9)
            _wait_for_process_terminate(active.launch.pid)
        except Exception as error:  # noqa: BLE001 - cleanup: a process may exit between the liveness check and SIGKILL
            logger.warning("swallowed broad exception: %s", error)
            pass

    backup_error = dispatch_gc.backup_wip_commit(
        active.core.worktree_path, "WIP: backup by Orchestune auto-rebase"
    )
    if backup_error is not None:
        transition_status_label(
            config.resolved_forge,
            active.core.issue_number,
            StatusLabel.MANUAL_MERGE_REQUIRED,
            (StatusLabel.IN_PROGRESS,),
        )
        config.resolved_forge.add_comment(
            active.core.issue_number,
            "自動リベース前のWIPバックアップコミットの作成に失敗しました。\n"
            f"未コミットの作業データが worktree（{active.core.worktree_path}）に残っている"
            "可能性があるため、削除・再作成される前に手動で確認してください。\n"
            f"エラー詳細:\n```\n{backup_error}\n```",
        )
        del ctx.run_state.active_worktrees[ctx.key]
        return False
    return True


class _RebaseStateHandle(Protocol):
    @property
    def run_state(self) -> RunState: ...
    @property
    def key(self) -> str: ...


@dataclass(frozen=True)
class _RebaseFailureHandle:
    run_state: RunState
    key: str


def _handle_rebase_failure(
    active: ActiveWorktree,
    parent_branch: str,
    e: Exception,
    config: DispatcherConfig,
    ctx: _RebaseStateHandle,
) -> None:
    try:
        run_git(["rebase", "--abort"], cwd=active.core.worktree_path, check=False)
    except Exception as abort_error:  # noqa: BLE001 - cleanup: best-effort abort must not hide the original rebase failure
        logger.warning("swallowed broad exception: %s", abort_error)

    transition_status_label(
        config.resolved_forge,
        active.core.issue_number,
        StatusLabel.MANUAL_MERGE_REQUIRED,
        (StatusLabel.IN_PROGRESS,),
    )
    cmd_args = getattr(e, "cmd", [])
    if isinstance(e, RebaseCiCheckError):
        msg = "自動リベース後のローカルCI実行に失敗しました。手動で修正を行ってください。\n"
    elif cmd_args and "push" in cmd_args:
        msg = (
            "自動リベース後のブランチpushに失敗しました"
            "（rebase自体はコンフリクトなく成功しています）。"
            "手動でpushと後続の対応を行ってください。\n"
        )
    else:
        msg = "自動リベース中にコンフリクトが発生しました。手動でマージを行ってください。\n"

    config.resolved_forge.add_comment(
        active.core.issue_number,
        f"{msg}対象の依存元ブランチ: {parent_branch}",
    )
    del ctx.run_state.active_worktrees[ctx.key]


class RebaseCiCheckError(subprocess.CalledProcessError):
    """Raised when post-rebase CI check fails."""


def _run_rebase_ci_check(worktree_path: str, config: DispatcherConfig) -> None:
    command = config.ci_command or default_ci_command()
    original_root = Path(config.worktree_root).resolve().parent
    result = run_ci_stages(
        command,
        Path(worktree_path),
        original_root,
        policy=config.integration_execution_policy,
    )
    if not result.ok:
        logger.warning("Post-rebase CI failed: %s", result.message)
        process = result.process
        returncode = (
            process.returncode
            if process is not None and process.returncode is not None
            else 1
        )
        output = process.stdout_tail if process is not None else ""
        stderr = process.stderr_tail if process is not None else ""
        raise RebaseCiCheckError(
            returncode,
            command,
            output=output,
            stderr=stderr,
        )


def _relaunch_rebased_worktree(
    active: ActiveWorktree,
    active_task: TaskMetadata,
    config: DispatcherConfig,
    parent_branch: str,
) -> ActiveWorktree:
    assert config.dispatch_target is not None
    selection = (
        ExecutionSelection(
            profile=active.launch.profile,
            model=active.launch.model,
            reasoning_effort=active.launch.reasoning_effort,
            reason=active.launch.selection_reason or "",
        )
        if active.launch.profile is not None
        else None
    )
    handle, started_at = _provision_and_launch(
        config.dispatch_target,
        active_task,
        active.core.branch,
        Path(active.core.worktree_path),
        force_push=True,
        execution_selection=selection,
        base_branch=parent_branch,
    )
    rebased_launch = replace(
        active.launch,
        pid=handle.pid,
        external_id=handle.external_id,
        external_url=handle.external_url,
        started_at=started_at,
    )
    return with_launch(active, rebased_launch).with_core(
        replace(active.core, base_branch=parent_branch)
    )


def _has_completion_reservation(run_state: RunState, issue_number: int) -> bool:
    reservations = getattr(run_state, "completion_reservations", {})
    if issue_number in reservations or str(issue_number) in reservations:
        return True
    return completion_reservation_status(run_state, issue_number) != "legacy"


def stop_orphan_rebased_process(outcome: AutoRebaseOutcome) -> None:
    if outcome.rebased is None or not outcome.rebased.launch.pid:
        return
    try:
        os.kill(outcome.rebased.launch.pid, 9)
    except OSError as error:
        logger.warning("Failed to stop orphan rebased process: %s", error)


def execute_auto_rebase_unlocked(pending: PendingAutoRebase) -> AutoRebaseOutcome:
    """Execute git rebase, local CI, and relaunch outside run_state.lock."""
    lock_path = Path(pending.worktree_path).with_suffix(".rebase.lock")
    with file_lock(lock_path):
        try:
            run_git(
                ["rebase", pending.resolved_parent],
                cwd=pending.worktree_path,
                check=True,
            )
            _run_rebase_ci_check(pending.worktree_path, pending.config)
            rebased = _relaunch_rebased_worktree(
                pending.active_snapshot,
                pending.active_task,
                pending.config,
                pending.parent_branch,
            )
            return AutoRebaseOutcome(succeeded=True, rebased=rebased)
        except (subprocess.CalledProcessError, OSError) as error:
            try:
                run_git(["rebase", "--abort"], cwd=pending.worktree_path, check=False)
            except Exception as abort_error:  # noqa: BLE001 - cleanup: best-effort abort must not mask rebase error
                logger.warning("swallowed broad exception: %s", abort_error)
            return AutoRebaseOutcome(succeeded=False, error=error)


def _matches_pending_rebase_target(
    current: ActiveWorktree, pending: PendingAutoRebase
) -> bool:
    expected = pending.active_snapshot
    return (
        current.core.issue_number == pending.issue_number
        and current.core.branch == pending.branch
        and current.core.worktree_path == pending.worktree_path
        and current.launch.launch_phase == "rebasing"
        and current.claim.claim_id == expected.claim.claim_id
        and current.claim.owner_token_digest == expected.claim.owner_token_digest
        and current.claim.claimed_at == expected.claim.claimed_at
        and current.launch.launch_attempt_id == expected.launch.launch_attempt_id
        and current.launch.pid == expected.launch.pid
    )


def commit_auto_rebase_outcome(
    run_state: RunState,
    pending: PendingAutoRebase,
    outcome: AutoRebaseOutcome,
) -> None:
    """Re-validate fresh run_state under lock and commit or fail-closed."""
    current = run_state.active_worktrees.get(pending.key)
    if (
        current is None
        or not _matches_pending_rebase_target(current, pending)
        or _has_completion_reservation(run_state, pending.issue_number)
    ):
        logger.warning(
            "Skipping auto-rebase commit for issue #%s (%s): state changed or completion reserved",
            pending.issue_number,
            pending.key,
        )
        stop_orphan_rebased_process(outcome)
        return

    if outcome.succeeded and outcome.rebased is not None:
        update_launch(
            current,
            replace(
                current.launch,
                pid=outcome.rebased.launch.pid,
                external_id=outcome.rebased.launch.external_id,
                external_url=outcome.rebased.launch.external_url,
                started_at=outcome.rebased.launch.started_at,
                launch_phase="launched",
            ),
        )
        current.update_core(
            replace(current.core, base_branch=outcome.rebased.core.base_branch)
        )
    else:
        _handle_rebase_failure(
            current,
            pending.parent_branch,
            outcome.error or RuntimeError("rebase failed"),
            pending.config,
            _RebaseFailureHandle(run_state=run_state, key=pending.key),
        )
    save_run_state(run_state, pending.config.run_state_path)


def _run_auto_rebase_inline(
    ctx: RebaseContext,
    parent_branch: str,
    resolved: str,
) -> None:
    active = ctx.active
    active_task = ctx.active_task
    assert active_task is not None
    config = ctx.config
    try:
        run_git(["rebase", resolved], cwd=active.core.worktree_path, check=True)
        _run_rebase_ci_check(active.core.worktree_path, config)
        rebased = _relaunch_rebased_worktree(active, active_task, config, parent_branch)
        update_launch(
            active,
            replace(
                active.launch,
                pid=rebased.launch.pid,
                external_id=rebased.launch.external_id,
                external_url=rebased.launch.external_url,
                started_at=rebased.launch.started_at,
            ),
        )
        active.update_core(replace(active.core, base_branch=rebased.core.base_branch))
    except (subprocess.CalledProcessError, OSError) as e:
        _handle_rebase_failure(active, parent_branch, e, config, ctx)


def _apply_auto_rebase(
    ctx: RebaseContext,
    parent_branch: str,
    *,
    resolved_parent: str | None = None,
) -> None:
    active = ctx.active
    active_task = ctx.active_task
    assert active_task is not None
    config = ctx.config
    if not config.apply or config.integrate_only:
        return

    if not _prepare_wip_backup_for_rebase(active, config, ctx):
        return

    resolved = (
        resolved_parent
        if resolved_parent is not None
        else resolve_local_or_remote_branch(
            active.core.worktree_path,
            parent_branch,
            prefer_remote=parent_branch.startswith("parent/"),
        )
    )
    collector = _DEFERRED_REBASES.get()
    if collector is not None:
        update_launch(active, replace(active.launch, launch_phase="rebasing"))
        save_run_state(ctx.run_state, config.run_state_path)
        collector.append(
            PendingAutoRebase(
                key=ctx.key,
                issue_number=active.core.issue_number,
                worktree_path=active.core.worktree_path,
                branch=active.core.branch,
                parent_branch=parent_branch,
                resolved_parent=resolved,
                active_snapshot=active,
                active_task=active_task,
                config=config,
            )
        )
        return

    _run_auto_rebase_inline(ctx, parent_branch, resolved)


def _try_auto_rebase(ctx: RebaseContext) -> bool:
    """decide+applyの薄いラッパー。自動リベースを試行し、実際にリベースを
    実行した場合は True を返す。リベースが不要、あるいは対象がない場合は
    False を返す（呼び出し元が footprint 逸脱チェック等の後続処理へ
    フォールスルーできるようにするため）。"""
    parent_branch = _decide_rebase_target(ctx.active_task, ctx.dependencies)
    if parent_branch is None:
        return False

    token = _LAST_RESOLVED_REBASE_PARENT.set(None)
    try:
        if not _decide_rebase_needed(
            parent_branch, ctx.active.core.branch, ctx.active.core.worktree_path
        ):
            return False
        cached = _LAST_RESOLVED_REBASE_PARENT.get()
    finally:
        _LAST_RESOLVED_REBASE_PARENT.reset(token)

    if (
        cached is not None
        and cached[0] == parent_branch
        and cached[1] == str(ctx.active.core.worktree_path)
    ):
        _apply_auto_rebase(ctx, parent_branch, resolved_parent=cached[2])
    else:
        _apply_auto_rebase(ctx, parent_branch)
    return True


def _rule_auto_rebase(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
) -> ActiveWorktreeRuleOutcome | None:
    """#201: 自動リベース判定＆実行。"""
    if active.launch.launch_phase == "rebasing":
        return ActiveWorktreeRuleOutcome(terminal=True)
    if not dispatch_gc.is_process_alive(active.launch.pid):
        return None
    rebase_ctx = RebaseContext(
        active=active,
        active_task=active_task,
        key=key,
        run_state=ctx.run_state,
        dependencies=ctx.queries,
        config=ctx.config,
    )
    if not _try_auto_rebase(rebase_ctx):
        return None
    return ActiveWorktreeRuleOutcome(terminal=True)


def collect_task_write_set(
    worktree_path: str | Path,
    base_sha: str,
    head_sha: str,
):
    """Collect a task's complete write set from its pinned claim ``base_sha``.

    Never infers ``base_sha`` from a moving parent branch (EPIC #2542 C2).
    """
    from orchestune.read_dependencies.git import WriteDiffKind, collect_write_set

    return collect_write_set(
        base_sha,
        head_sha,
        diff_kind=WriteDiffKind.IMPLEMENTATION,
        cwd=worktree_path,
    )


def _rule_footprint_deviation(
    ctx: _RuleExecutionContext,
    key: str,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
) -> ActiveWorktreeRuleOutcome:
    """フォールバックルール: 他のどのルールにも該当しなかったactive worktreeに
    ついて、footprint逸脱の有無を判定する。ルールチェーンの末尾として、常に
    非Noneの結果を返し必ずこのactive worktreeの処理を終える。
    """
    deviated = check_footprint_deviation(
        active.core.worktree_path,
        active.core.declared_footprint,
        base=active.core.base_branch,
        min_changed_lines=ctx.config.deviation_buffer_lines,
    )
    if deviated is None:
        logger.warning(
            "Footprint deviation diff unavailable for issue #%s (base=%s); "
            "not treating as a confirmed empty write set.",
            active.core.issue_number,
            active.core.base_branch,
        )
        deviated = []
    if not deviated:
        return ActiveWorktreeRuleOutcome(terminal=True)

    tasks = ctx.queries.tasks()
    tasks_by_issue = {task.issue_number: task for task in tasks}
    # footprint逸脱時に対象Issueを遷移させるための逆引き。表示用ではない。
    issue_number_by_subtask_id = {
        task.subtask_id: task.issue_number for task in tasks if task.subtask_id
    }
    event = _handle_footprint_deviation(
        active,
        deviated,
        tasks_by_issue,
        issue_number_by_subtask_id,
        ctx.config,
        ctx.dag_inputs,
    )
    forced_serial = isinstance(
        event, ForcedSerialDeviation | AlreadyForcedSerialDeviation
    )
    return ActiveWorktreeRuleOutcome(
        deviation_event=event, forced_serial=forced_serial, terminal=True
    )
