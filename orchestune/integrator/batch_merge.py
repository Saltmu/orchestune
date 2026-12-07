"""Optimistic batch merge and binary search fallback for Integrator (#2116)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from orchestune.infra.execution_deadline import (
    ExecutionCommandTimeout,
    ExecutionDeadlineExceeded,
)
from orchestune.infra.git_cli import is_ancestor_commit
from orchestune.integrator.ci_execution import CiStageResult
from orchestune.integrator.execution import IntegrationExecutionAbort
from orchestune.integrator.proofs import TaskIntegrationProof
from orchestune.integrator.tasks import DependencyIntegrationStates
from orchestune.integrator.timeout_retry import Target
from orchestune.models import Task
from orchestune.task_branch_resolution import TaskBranchResolution


class MergeProgressProtocol(Protocol):
    merged: list[str]
    failed: list[str]
    blocked: list[str]
    failed_reasons: dict[str, str]
    blocked_reasons: dict[str, str]
    unavailable: set[str]


class BatchMergeHost(Protocol):
    repository_root: Path
    merged_task_proofs: dict[int, TaskIntegrationProof]
    execution: Any

    def current_head_sha(self) -> str: ...
    def abort_merge(self) -> None: ...
    def rollback_to(self, sha: str) -> bool: ...
    def run_ci_stages(self) -> CiStageResult: ...
    def abort_for_stage(
        self, result: CiStageResult, pre_merge_sha: str, target: Target | None
    ) -> IntegrationExecutionAbort: ...
    def abort_for_timeout(
        self, error: BaseException, pre_merge_sha: str | None, target: Target
    ) -> IntegrationExecutionAbort: ...
    def handle_unexpected_merge_error(
        self,
        task: Task,
        error: Exception,
        pre_merge_sha: str | None,
        apply: bool,
        progress: Any,
    ) -> None: ...
    def check_task_blocking(
        self,
        task: Task,
        unavailable_ids: set[str],
        dependency_states: DependencyIntegrationStates | None,
        merged_ids: set[str],
    ) -> str | None: ...
    def resolve_and_fetch_task_branch(
        self, task: Task, base_branch: str
    ) -> tuple[TaskBranchResolution | None, bool, str | None, str]: ...
    def record_fetch_failure(
        self,
        task: Task,
        reason: str,
        apply: bool,
        failed: list[str],
        failed_reasons: dict[str, str],
        unavailable: set[str],
    ) -> None: ...
    def record_already_merged_task(
        self,
        task: Task,
        resolution: TaskBranchResolution,
        source_sha: str | None,
        apply: bool,
        merged: list[str],
        failed: list[str],
        failed_reasons: dict[str, str],
        unavailable: set[str],
    ) -> None: ...
    def record_missing_source_sha(
        self,
        task: Task,
        apply: bool,
        failed: list[str],
        failed_reasons: dict[str, str],
        unavailable: set[str],
    ) -> None: ...
    def merge_task_branch(
        self, branch_name: str, source_sha: str
    ) -> tuple[bool, str | None, str]: ...
    def record_failure(
        self,
        task: Task,
        reason: str,
        apply: bool,
        failed: list[str],
        reasons: dict[str, str],
        unavailable: set[str],
        ci_output: str | None = None,
    ) -> None: ...
    def merge_one_task(
        self,
        task: Task,
        base_branch: str,
        apply: bool,
        progress: Any = None,
        dependency_states: DependencyIntegrationStates | None = None,
        **kwargs: Any,
    ) -> None: ...
    def verify_ci_and_rollback(
        self, pre_merge_sha: str, target: Target | None = None
    ) -> tuple[bool, str, str | None]: ...


@dataclass(frozen=True, slots=True)
class StagedTask:
    task: Task
    resolution: TaskBranchResolution
    source_sha: str
    pre_merge_sha: str


@dataclass(slots=True)
class _StagingTracker:
    staged_ids: set[str]
    deferred_ids: set[str]


def _resolve_candidate_branch(
    host: BatchMergeHost,
    task: Task,
    base_branch: str,
    progress: MergeProgressProtocol,
    verified_base_sha: str,
) -> tuple[TaskBranchResolution, str] | None:
    """Resolve and fetch branch for a candidate task, handling fetch and ancestor skips."""
    resolution, already_merged, source_sha, reason = host.resolve_and_fetch_task_branch(
        task, base_branch
    )
    if resolution is None:
        host.record_fetch_failure(
            task,
            reason,
            True,
            progress.failed,
            progress.failed_reasons,
            progress.unavailable,
        )
        return None
    ref = verified_base_sha if verified_base_sha else "HEAD"
    if already_merged or (
        source_sha is not None
        and is_ancestor_commit(host.repository_root, source_sha, ref)
    ):
        host.record_already_merged_task(
            task,
            resolution,
            source_sha,
            True,
            progress.merged,
            progress.failed,
            progress.failed_reasons,
            progress.unavailable,
        )
        return None
    if source_sha is None:
        host.record_missing_source_sha(
            task, True, progress.failed, progress.failed_reasons, progress.unavailable
        )
        return None
    return resolution, source_sha


def _attempt_candidate_merge(
    host: BatchMergeHost,
    task: Task,
    resolution: TaskBranchResolution,
    source_sha: str,
    progress: MergeProgressProtocol,
    has_staged_tasks: bool,
) -> tuple[StagedTask | None, bool]:
    merged_ok, pre_merge_sha, reason = host.merge_task_branch(
        resolution.branch_name, source_sha
    )
    if not merged_ok or pre_merge_sha is None:
        if has_staged_tasks:
            return None, True
        host.record_failure(
            task,
            reason,
            True,
            progress.failed,
            progress.failed_reasons,
            progress.unavailable,
        )
        return None, False

    return (
        StagedTask(
            task=task,
            resolution=resolution,
            source_sha=source_sha,
            pre_merge_sha=pre_merge_sha,
        ),
        False,
    )


def _stage_candidate_task(
    host: BatchMergeHost,
    task: Task,
    base_branch: str,
    progress: MergeProgressProtocol,
    dependency_states: DependencyIntegrationStates | None,
    verified_base_sha: str,
    tracker: _StagingTracker,
) -> tuple[StagedTask | None, bool]:
    """Attempt to resolve, fetch, and merge one candidate task into the temp branch."""
    pre_merge_sha: str | None = None
    try:
        if any(dep in tracker.deferred_ids for dep in task.depends_on):
            return None, True
        blocked_reason = host.check_task_blocking(
            task,
            progress.unavailable,
            dependency_states,
            merged_ids=set(progress.merged) | tracker.staged_ids,
        )
        if blocked_reason:
            progress.blocked_reasons[task.subtask_id] = blocked_reason
            progress.blocked.append(task.subtask_id)
            progress.unavailable.add(task.subtask_id)
            return None, False

        resolved = _resolve_candidate_branch(
            host, task, base_branch, progress, verified_base_sha
        )
        if resolved is None:
            return None, False
        resolution, source_sha = resolved

        return _attempt_candidate_merge(
            host,
            task,
            resolution,
            source_sha,
            progress,
            has_staged_tasks=bool(tracker.staged_ids),
        )
    except (ExecutionDeadlineExceeded, ExecutionCommandTimeout) as error:
        raise host.abort_for_timeout(
            error, pre_merge_sha, Target(task.issue_number, task.subtask_id)
        ) from error
    except Exception as error:  # noqa: BLE001 - boundary: rollback and record unexpected merge failures as failed tasks
        host.handle_unexpected_merge_error(task, error, pre_merge_sha, True, progress)
        return None, False


def _commit_staged_tasks(
    host: BatchMergeHost,
    staged_tasks: list[StagedTask],
    progress: MergeProgressProtocol,
) -> None:
    """Record successful integration proofs and mark staged tasks as merged."""
    for staged in staged_tasks:
        progress.merged.append(staged.task.subtask_id)
        host.merged_task_proofs[staged.task.issue_number] = TaskIntegrationProof(
            issue_number=staged.task.issue_number,
            subtask_id=staged.task.subtask_id,
            branch_name=staged.resolution.branch_name,
            source_sha=staged.source_sha,
            source=staged.resolution.source,
            resolution=staged.resolution,
        )


def _run_single_staged_task(
    host: BatchMergeHost,
    staged: StagedTask,
    progress: MergeProgressProtocol,
    *,
    skip_local_ci: bool = False,
) -> None:
    """Verify CI for a single staged task matching existing _merge_verified_task."""
    if skip_local_ci:
        _commit_staged_tasks(host, [staged], progress)
        return
    target = Target(staged.task.issue_number, staged.task.subtask_id, staged.source_sha)
    if host.execution is not None:
        host.execution.begin_attempt(target, "dependency")
    try:
        ci_ok, reason, output = host.verify_ci_and_rollback(
            staged.pre_merge_sha, target
        )
    except Exception:
        host.abort_merge()
        host.rollback_to(staged.pre_merge_sha)
        raise
    if not ci_ok:
        host.record_failure(
            staged.task,
            reason,
            True,
            progress.failed,
            progress.failed_reasons,
            progress.unavailable,
            ci_output=output,
        )
        return
    _commit_staged_tasks(host, [staged], progress)


def _drain_deferred_conflicts(
    host: BatchMergeHost,
    deferred_conflicts: list[Task],
    base_branch: str,
    progress: MergeProgressProtocol,
    dependency_states: DependencyIntegrationStates | None,
) -> None:
    for task in deferred_conflicts:
        host.merge_one_task(
            task,
            base_branch,
            True,
            progress=progress,
            dependency_states=dependency_states,
        )


def _bisect_and_fallback(
    host: BatchMergeHost,
    tasks: list[Task],
    base_branch: str,
    progress: MergeProgressProtocol,
    dependency_states: DependencyIntegrationStates | None,
) -> None:
    """Fallback bisect on failed batch tasks to isolate the culprit and rescue healthy tasks."""
    if len(tasks) <= 1:
        _drain_deferred_conflicts(host, tasks, base_branch, progress, dependency_states)
        return

    mid = len(tasks) // 2
    left = tasks[:mid]
    right = tasks[mid:]
    _integrate_batch_or_bisect(host, left, base_branch, progress, dependency_states)
    _integrate_batch_or_bisect(host, right, base_branch, progress, dependency_states)


def _stage_batch_candidates(
    host: BatchMergeHost,
    tasks: list[Task],
    base_branch: str,
    progress: MergeProgressProtocol,
    dependency_states: DependencyIntegrationStates | None,
    pre_batch_sha: str,
) -> tuple[list[StagedTask], list[Task]]:
    staged_tasks: list[StagedTask] = []
    deferred_conflicts: list[Task] = []
    tracker = _StagingTracker(staged_ids=set(), deferred_ids=set())
    for task in tasks:
        staged, defer = _stage_candidate_task(
            host,
            task,
            base_branch,
            progress,
            dependency_states,
            pre_batch_sha,
            tracker,
        )
        if staged is not None:
            staged_tasks.append(staged)
            tracker.staged_ids.add(task.subtask_id)
        elif defer:
            deferred_conflicts.append(task)
            tracker.deferred_ids.add(task.subtask_id)
    return staged_tasks, deferred_conflicts


def _record_batch_rollback_failure(
    host: BatchMergeHost,
    staged_tasks: list[StagedTask],
    pre_batch_sha: str,
    result: CiStageResult,
    progress: MergeProgressProtocol,
) -> None:
    reason = (
        "CI verification failed. さらに、merge前のコミット"
        f"({pre_batch_sha})へのrollbackにも失敗しました。"
        "統合ブランチの状態を手動で確認してください。"
    )
    for staged in staged_tasks:
        host.record_failure(
            staged.task,
            reason,
            True,
            progress.failed,
            progress.failed_reasons,
            progress.unavailable,
            ci_output=result.message,
        )


def _evaluate_batch_ci(
    host: BatchMergeHost,
    staged_tasks: list[StagedTask],
    deferred_conflicts: list[Task],
    base_branch: str,
    progress: MergeProgressProtocol,
    dependency_states: DependencyIntegrationStates | None,
    pre_batch_sha: str,
) -> None:
    target = Target(
        staged_tasks[0].task.issue_number,
        staged_tasks[0].task.subtask_id,
        staged_tasks[0].source_sha,
    )
    if host.execution is not None:
        host.execution.begin_attempt(target, "dependency")
    result = host.run_ci_stages()
    if result.cause is not None:
        raise host.abort_for_stage(result, pre_batch_sha, target)

    if result.ok:
        _commit_staged_tasks(host, staged_tasks, progress)
        _drain_deferred_conflicts(
            host, deferred_conflicts, base_branch, progress, dependency_states
        )
        return

    host.abort_merge()
    if not host.rollback_to(pre_batch_sha):
        _record_batch_rollback_failure(
            host, staged_tasks, pre_batch_sha, result, progress
        )
        return

    staged_candidates = [s.task for s in staged_tasks]
    _bisect_and_fallback(
        host,
        staged_candidates + deferred_conflicts,
        base_branch,
        progress,
        dependency_states,
    )


def _integrate_batch_or_bisect(
    host: BatchMergeHost,
    tasks: list[Task],
    base_branch: str,
    progress: MergeProgressProtocol,
    dependency_states: DependencyIntegrationStates | None,
    *,
    skip_local_ci: bool = False,
) -> None:
    """Attempt batch merge of candidate tasks, falling back to bisect on CI failure."""
    if len(tasks) <= 1:
        _drain_deferred_conflicts(host, tasks, base_branch, progress, dependency_states)
        return

    pre_batch_sha = host.current_head_sha()
    staged_tasks, deferred = _stage_batch_candidates(
        host, tasks, base_branch, progress, dependency_states, pre_batch_sha
    )
    if not staged_tasks:
        _drain_deferred_conflicts(
            host, deferred, base_branch, progress, dependency_states
        )
        return
    if len(staged_tasks) == 1:
        _run_single_staged_task(
            host, staged_tasks[0], progress, skip_local_ci=skip_local_ci
        )
        _drain_deferred_conflicts(
            host, deferred, base_branch, progress, dependency_states
        )
        return

    if skip_local_ci:
        _commit_staged_tasks(host, staged_tasks, progress)
        _drain_deferred_conflicts(
            host, deferred, base_branch, progress, dependency_states
        )
        return
    _evaluate_batch_ci(
        host,
        staged_tasks,
        deferred,
        base_branch,
        progress,
        dependency_states,
        pre_batch_sha,
    )


def _partition_eligible_batch(
    host: BatchMergeHost,
    remaining: list[Task],
    progress: MergeProgressProtocol,
    dependency_states: DependencyIntegrationStates | None,
) -> tuple[list[Task], list[Task]]:
    """Partition remaining tasks into currently eligible batch candidates and deferred tasks."""
    batch: list[Task] = []
    deferred: list[Task] = []
    planned_merged: set[str] = set(progress.merged)
    for task in remaining:
        blocked_reason = host.check_task_blocking(
            task,
            progress.unavailable,
            dependency_states,
            merged_ids=planned_merged,
        )
        if blocked_reason:
            if any(dep in progress.unavailable for dep in task.depends_on):
                progress.blocked_reasons[task.subtask_id] = blocked_reason
                progress.blocked.append(task.subtask_id)
                progress.unavailable.add(task.subtask_id)
            else:
                deferred.append(task)
        else:
            batch.append(task)
            planned_merged.add(task.subtask_id)
    return batch, deferred


def _block_unresolved_tasks(
    host: BatchMergeHost,
    tasks: list[Task],
    progress: MergeProgressProtocol,
    dependency_states: DependencyIntegrationStates | None,
) -> None:
    """Mark tasks with permanently unresolved dependencies as blocked."""
    for task in tasks:
        blocked_reason = host.check_task_blocking(
            task,
            progress.unavailable,
            dependency_states,
            merged_ids=set(progress.merged),
        )
        progress.blocked_reasons[task.subtask_id] = (
            blocked_reason or "Unresolved dependency"
        )
        progress.blocked.append(task.subtask_id)
        progress.unavailable.add(task.subtask_id)


def batch_merge_task_list(
    host: BatchMergeHost,
    tasks: list[Task],
    base_branch: str,
    progress: MergeProgressProtocol,
    dependency_states: DependencyIntegrationStates | None = None,
    *,
    skip_local_ci: bool = False,
) -> None:
    """Optimistically merge multiple tasks with batch CI and binary search fallback."""
    if len(tasks) < 2:
        for task in tasks:
            host.merge_one_task(
                task,
                base_branch,
                True,
                progress=progress,
                dependency_states=dependency_states,
            )
        return

    remaining = list(tasks)
    while remaining:
        batch, deferred = _partition_eligible_batch(
            host, remaining, progress, dependency_states
        )
        if not batch:
            _block_unresolved_tasks(host, deferred, progress, dependency_states)
            break

        _integrate_batch_or_bisect(
            host,
            batch,
            base_branch,
            progress,
            dependency_states,
            skip_local_ci=skip_local_ci,
        )
        remaining = deferred
