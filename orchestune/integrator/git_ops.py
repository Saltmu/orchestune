from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from orchestune.forge import Forge, GitHubForge
from orchestune.infra.execution_deadline import (
    ExecutionCommandTimeout,
    ExecutionDeadlineExceeded,
    ExecutionScope,
)
from orchestune.infra.git_cli import (
    is_ancestor_commit,
    run_git,
)
from orchestune.infra.managed_process import ProcessRunner
from orchestune.infra.process_utils import default_ci_command
from orchestune.integrator.batch_merge import batch_merge_task_list
from orchestune.integrator.ci_execution import (
    CiStageResult,
    DependencySyncState,
    prepare_environment,
    run_ci_command,
    run_ci_stages,
)
from orchestune.integrator.execution import (
    ExecutionState,
    IntegrationExecutionAbort,
    make_failure,
)
from orchestune.integrator.merge_workspace import MergeWorkspace
from orchestune.integrator.pr import handle_merge_failure
from orchestune.integrator.proofs import TaskIntegrationProof
from orchestune.integrator.task_branch_source import TaskBranchSource
from orchestune.integrator.tasks import DependencyIntegrationStates
from orchestune.integrator.timeout_policy import (
    SIDE_EFFECT_UNKNOWN,
    STATUS_EXECUTION_INDETERMINATE,
    ExecutionFailureCause,
    IntegrationExecutionPolicy,
)
from orchestune.integrator.timeout_retry import Target
from orchestune.ledger.status_labels import TERMINAL_ESCALATION_LABELS
from orchestune.models import Task
from orchestune.read_dependencies.git import collect_write_set
from orchestune.task_branch_resolution import (
    TaskBranchResolution,
    TaskBranchResolver,
)

if TYPE_CHECKING:
    from orchestune.task_branch_resolution import CanonicalBranchState


@dataclass
class MergeProgress:
    """Mutable container for task merge and test outcomes."""

    merged: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    failed_reasons: dict[str, str] = field(default_factory=dict)
    blocked_reasons: dict[str, str] = field(default_factory=dict)
    unavailable: set[str] = field(default_factory=set)

    @property
    def merged_tasks(self) -> list[str]:
        return self.merged

    @property
    def failed_tasks(self) -> list[str]:
        return self.failed

    @property
    def blocked_tasks(self) -> list[str]:
        return self.blocked

    @property
    def unavailable_ids(self) -> set[str]:
        return self.unavailable


def _resolve_merge_progress(
    progress: MergeProgress | None, kwargs: dict[str, Any], fn_name: str
) -> MergeProgress:
    if progress is not None:
        return progress
    progress = MergeProgress(
        merged=kwargs.pop("merged", []),
        failed=kwargs.pop("failed", []),
        blocked=kwargs.pop("blocked", []),
        failed_reasons=kwargs.pop("failed_reasons", {}),
        blocked_reasons=kwargs.pop("blocked_reasons", {}),
        unavailable=kwargs.pop("unavailable", set()),
    )
    if kwargs:
        unexpected = ", ".join(sorted(kwargs.keys()))
        raise TypeError(f"{fn_name}() got unexpected keyword argument(s): {unexpected}")
    return progress


class IntegrationMerger:
    """統合ブランチ上での git 操作（配管処理とマージループ）を担う。"""

    def __init__(
        self,
        repository_root: Path,
        original_root: Path,
        ci_command: list[str],
        forge: Forge | None = None,
        *,
        branch_resolver: TaskBranchResolver | None = None,
        execution: ExecutionState | None = None,
        policy: IntegrationExecutionPolicy | None = None,
        process_runner: ProcessRunner | None = None,
    ):
        self.repository_root = repository_root
        self.original_root = original_root
        self.ci_command = ci_command
        self.forge = forge or GitHubForge()
        self.branch_resolver = branch_resolver or TaskBranchResolver(())
        self.merged_task_proofs: dict[int, TaskIntegrationProof] = {}
        # #820: the per-parent execution state (deadline scope, attempt budget). Absent
        # for a standalone merger, which still bounds each stage by its own limit.
        self.execution = execution
        self.policy = (
            policy
            or (None if execution is None else execution.policy)
            or IntegrationExecutionPolicy()
        )
        self.process_runner = process_runner
        self.ci_evidence_source = "local"
        self._dependency_sync = DependencySyncState()
        # The HEAD saved just before the current task's merge, kept on the merger so a
        # merge that times out (and never returns) can still be rolled back to it.
        self._pre_merge_sha: str | None = None
        self._workspace = MergeWorkspace(repository_root)
        self._branches = TaskBranchSource(
            repository_root, self.forge, self.branch_resolver
        )

    def attach_branch_source(self, branch_source: TaskBranchSource) -> None:
        """Reuse an existing cycle-scoped TaskBranchSource synced to this worktree."""
        self._branches = branch_source
        self._branches.repository_root = self.repository_root

    def create_temp_branch(
        self, temp_branch: str, base_branch: str, apply: bool
    ) -> bool:
        return self._workspace.create_temp_branch(temp_branch, base_branch, apply)

    def ensure_git_identity(self) -> None:
        self._workspace.ensure_git_identity()

    def ensure_full_history(self, base_branch: str) -> None:
        self._workspace.ensure_full_history(base_branch)

    def current_head_sha(self) -> str:
        return self._workspace.current_head_sha()

    def rollback_to(self, sha: str) -> bool:
        return self._workspace.rollback_to(sha)

    def abort_merge(self) -> None:
        self._workspace.abort_merge()

    def abort_merge_quietly(self) -> None:
        self._workspace.abort_merge_quietly()

    def collect_candidate_write_set(
        self,
        base_sha: str,
        head_sha: str,
        *,
        diff_kind: Any,
    ) -> Any:
        """Collect complete committed-tree diff for an integration candidate (C2)."""
        return collect_write_set(
            base_sha,
            head_sha,
            diff_kind=diff_kind,
            cwd=self.repository_root,
        )

    @property
    def scope(self) -> ExecutionScope | None:
        return None if self.execution is None else self.execution.scope

    def _cleanup_phase(self) -> AbstractContextManager[object]:
        scope = self.scope
        return nullcontext() if scope is None else scope.cleanup_phase()

    def _prepare_ci_environment(self) -> tuple[dict[str, str], str | None]:
        """Compatibility form of :func:`prepare_environment`: ``(env, error text)``."""
        env, failure = prepare_environment(
            self.repository_root,
            self.original_root,
            policy=self.policy,
            scope=self.scope,
            runner=self.process_runner,
            dependency_sync=self._dependency_sync,
        )
        return env, None if failure is None else failure.message

    def _execute_ci_command(self, env: dict[str, str]) -> tuple[bool, str]:
        """Compatibility form of :func:`run_ci_command`: ``(ok, output text)``."""
        return self._run_ci_command(env).legacy()

    def _run_ci_command(self, env: dict[str, str]) -> CiStageResult:
        return run_ci_command(
            self.ci_command or default_ci_command(),
            self.repository_root,
            env,
            policy=self.policy,
            scope=self.scope,
            runner=self.process_runner,
        )

    def run_ci_stages(self) -> CiStageResult:
        """Prepare the worktree CI environment and run the command, each at most once."""
        return run_ci_stages(
            self.ci_command or default_ci_command(),
            self.repository_root,
            self.original_root,
            policy=self.policy,
            scope=self.scope,
            runner=self.process_runner,
            dependency_sync=self._dependency_sync,
        )

    def run_ci_in_worktree(self) -> tuple[bool, str]:
        """Prepare the worktree CI environment and run the configured command.

        Dependency installation and virtualenv resolution complete before the
        CI command runs. The integration gate deliberately does not retry the
        command; the caller rolls back when it fails (#208). Compatibility wrapper
        returning ``(ok, output)``; control flow uses :meth:`run_ci_stages`.
        """
        return self.run_ci_stages().legacy()

    def _check_task_blocking(
        self,
        task: Task,
        unavailable_ids: set[str],
        dependency_states: DependencyIntegrationStates | None = None,
        merged_ids: set[str] | None = None,
    ) -> str | None:
        # Keep the direct guard for legacy Issues that still carry both done and
        # escalation labels. Current lifecycle transitions keep those labels apart.
        escalated_labels = sorted(
            label for label in TERMINAL_ESCALATION_LABELS if label in task.status_labels
        )
        if escalated_labels:
            return (
                f"{', '.join(escalated_labels)}へエスカレーション済みのため、"
                "人間の確認が完了するまで統合を実行せずスキップしました。"
            )

        blocking_deps = sorted(dep for dep in task.depends_on if dep in unavailable_ids)
        if blocking_deps:
            return (
                "依存タスク "
                f"{', '.join(blocking_deps)} が失敗または依存失敗のため、"
                "統合を実行せずスキップしました。"
            )
        if dependency_states is None:
            return None

        merged = merged_ids or set()
        for dependency in sorted(task.depends_on):
            if dependency in merged or dependency in dependency_states.integrated:
                continue
            if dependency in dependency_states.not_integrated:
                label = dependency_states.not_integrated[dependency]
                return (
                    f"依存タスク {dependency} が未統合（{label}）のため、"
                    "統合を実行せずスキップしました。"
                )
            return (
                f"依存タスク {dependency} の統合状態を確認できないため、"
                "統合を実行せずスキップしました。"
            )
        return None

    def _fetch_task_branch(
        self, branch_name: str, base_branch: str
    ) -> tuple[bool, bool, str | None, str]:
        return self._branches.fetch_task_branch(branch_name, base_branch)

    def _fetch_branch_tip(self, branch_name: str) -> tuple[str | None, str]:
        return self._branches.fetch_branch_tip(branch_name)

    def _canonical_state(self, canonical_branch: str) -> CanonicalBranchState:
        return self._branches.canonical_state(canonical_branch)

    def _already_merged_canonical(
        self, resolution: TaskBranchResolution, base_branch: str
    ) -> str | None:
        return self._branches.already_merged_canonical(resolution, base_branch)

    def _resolve_and_fetch_task_branch(
        self, task: Task, base_branch: str
    ) -> tuple[TaskBranchResolution | None, bool, str | None, str]:
        return self._branches.resolve_and_fetch(task, base_branch)

    def _merge_task_branch(
        self, branch_name: str, source_sha: str
    ) -> tuple[bool, str | None, str]:
        """Merge the fetched, immutable ``source_sha`` into the temporary branch.

        Returns `(success, pre_merge_sha, error_message)`.
        """
        # #53: mergeが新規コミットを作った（=1コミット戻せばよい）という
        # 仮定に依存すると、対象ブランチの先端が既にHEADへ含まれている場合の
        # `git merge --no-ff`が新規コミットを作らず"Already up to date"に
        # なるケースで、CI失敗時のrollbackが直前の無関係なコミットを
        # 巻き添えで削除してしまう。merge試行前のHEAD SHAを保存しておき、
        # CI失敗時はそのSHAへ確実に戻す。
        try:
            pre_merge_sha: str | None = self.current_head_sha()
        except (subprocess.CalledProcessError, OSError) as e:
            head_error = getattr(e, "stderr", None) or str(e)
            return False, None, f"Failed to capture pre-merge HEAD: {head_error}"
        self._pre_merge_sha = pre_merge_sha

        try:
            run_git(
                [
                    "merge",
                    "--no-ff",
                    "-m",
                    f"Temp merge {branch_name}",
                    source_sha,
                ],
                cwd=self.repository_root,
                check=True,
            )
            return True, pre_merge_sha, ""
        except (subprocess.CalledProcessError, OSError) as e:
            self.abort_merge()
            merge_error = getattr(e, "stderr", None) or str(e)
            return False, pre_merge_sha, f"Merge conflict: {merge_error}"

    def _verify_ci_and_rollback(
        self, pre_merge_sha: str, target: Target | None = None
    ) -> tuple[bool, str, str | None]:
        """Run CI and roll back to `pre_merge_sha` if CI verification fails.

        Returns `(success, failure_reason, ci_output)`. A timeout, an expired cycle
        deadline or an unconfirmed stop is *not* a CI failure: it raises
        ``IntegrationExecutionAbort`` after stopping, rolling back and confirming, so
        the worker is never re-queued for a hang.
        """
        result = self.run_ci_stages()
        if result.ok:
            return True, "", None
        if result.cause is not None:
            raise self._abort_for_stage(result, pre_merge_sha, target)

        reason = "CI verification failed"
        if not self.rollback_to(pre_merge_sha):
            reason += (
                ". さらに、merge前のコミット"
                f"({pre_merge_sha})へのrollbackにも失敗しました。"
                "統合ブランチの状態を手動で確認してください。"
            )
        return False, reason, result.message

    def _rollback_and_confirm(self, sha: str) -> tuple[bool, str]:
        """Reset to ``sha`` and verify HEAD equals it, within the cleanup budget."""
        try:
            run_git(["reset", "--hard", sha], cwd=self.repository_root, check=True)
            head = self.current_head_sha()
        except (ExecutionDeadlineExceeded, ExecutionCommandTimeout):
            return False, "the cleanup budget was exhausted during rollback"
        except (subprocess.SubprocessError, OSError) as error:
            return False, f"rollback to {sha} failed: {error}"
        if head != sha:
            return False, f"HEAD {head} does not match the pre-merge SHA {sha}"
        return True, ""

    def _abort_for_stage(
        self, result: CiStageResult, pre_merge_sha: str, target: Target | None
    ) -> IntegrationExecutionAbort:
        cause = result.cause
        assert cause is not None
        process = result.process
        common = {
            "configured_limit_seconds": result.configured_limit_seconds,
            "effective_limit_seconds": result.effective_limit_seconds,
            "output_tail": (
                "" if process is None else process.stdout_tail + process.stderr_tail
            )[-4000:],
        }
        rolled_back = False
        if result.stop_unconfirmed:
            # Never roll back (or start anything) under a process that may still run.
            stop_confirmed = False
            detail = "the owned process group could not be confirmed stopped"
        else:
            stop_confirmed = True
            with self._cleanup_phase():
                rolled_back, detail = self._rollback_and_confirm(pre_merge_sha)
            if rolled_back:
                detail = result.message.splitlines()[0] if result.message else ""
        failure = make_failure(
            self.execution,
            cause if rolled_back else ExecutionFailureCause.CLEANUP_FAILED,
            result.stage,
            target=target,
            stop_confirmed=stop_confirmed,
            rollback_confirmed=rolled_back,
            detail=detail,
            **common,
        )
        return IntegrationExecutionAbort(failure, hold=not rolled_back)

    def _abort_for_timeout(
        self, error: BaseException, pre_merge_sha: str | None, target: Target
    ) -> IntegrationExecutionAbort:
        """A git call timed out or the deadline passed mid-task: stop, roll back, confirm."""
        rolled_back, detail = True, ""
        # A merge that timed out never returned its saved SHA, so use the one captured
        # before it started: a merge that completed has no state left to ``--abort``.
        saved_sha = pre_merge_sha or self._pre_merge_sha
        with self._cleanup_phase():
            self.abort_merge_quietly()
            if saved_sha is not None:
                rolled_back, detail = self._rollback_and_confirm(saved_sha)
        scope = self.scope
        fields = {
            "configured_limit_seconds": float(
                self.policy.integration_cycle_timeout_seconds
            ),
            "effective_limit_seconds": None if scope is None else scope.cycle_seconds,
        }
        if rolled_back:
            return IntegrationExecutionAbort(
                make_failure(
                    self.execution,
                    ExecutionFailureCause.CYCLE_DEADLINE_EXCEEDED,
                    "merge",
                    target=target,
                    stop_confirmed=True,
                    rollback_confirmed=True,
                    detail=f"{type(error).__name__}: {error}",
                    **fields,
                )
            )
        return IntegrationExecutionAbort(
            make_failure(
                self.execution,
                ExecutionFailureCause.CLEANUP_FAILED,
                "merge",
                target=target,
                stop_confirmed=True,
                rollback_confirmed=False,
                detail=detail,
                **fields,
            ),
            hold=True,
        )

    @contextmanager
    def _failure_write(self, task: Task) -> Iterator[None]:
        """Guard the GitHub writes that *report* a task failure (label swap, comment).

        A deadline or timeout there leaves the write's result unknown (a label may or
        may not have changed), so it is indeterminate and held, never a counted,
        safely rolled-back timeout.
        """
        try:
            yield
        except (ExecutionDeadlineExceeded, ExecutionCommandTimeout) as error:
            raise IntegrationExecutionAbort(
                make_failure(
                    self.execution,
                    ExecutionFailureCause.SIDE_EFFECT_INDETERMINATE,
                    "record-task-failure",
                    target=Target(task.issue_number, task.subtask_id),
                    side_effect_state=SIDE_EFFECT_UNKNOWN,
                    detail=(
                        f"{type(error).__name__} while recording the failure of "
                        f"{task.subtask_id}; whether the label/comment write took "
                        f"effect is unknown: {error}"
                    ),
                ),
                hold=True,
                status=STATUS_EXECUTION_INDETERMINATE,
            ) from error

    def _recover_from_unexpected_task_error(
        self,
        task: Task,
        error: Exception,
        captured_pre_merge_sha: str | None,
        handle_failure: Callable[[Task, str], None],
    ) -> None:
        """#374: 1タスクの処理中に発生した想定外の例外（subprocess.
        CalledProcessError以外）の後始末をまとめて行う。呼び出し元の
        `merge_and_test_tasks`本体の分岐を増やさないよう、abort・rollback・
        失敗記録（それ自体が失敗する場合を含む）をここへ切り出す。"""
        print(
            f"[Integrator] Unexpected error while processing {task.subtask_id}: "
            f"{error}",
            file=sys.stderr,
        )
        # 進行中の未完了マージが残っていれば後続タスクを巻き添えにしないよう
        # 先に中断する（マージ未着手の場合はabort_merge自体がcheck=Falseで
        # 静かに失敗するだけなので無条件に呼んでよい）。
        self.abort_merge()
        if captured_pre_merge_sha is not None:
            self.rollback_to(captured_pre_merge_sha)
        try:
            handle_failure(task, f"Unexpected error during merge/test: {error}")
        except Exception as handle_error:  # noqa: BLE001 - boundary: report failure to record the original task failure
            print(
                f"Warning: Failed to record failure for {task.subtask_id}: "
                f"{handle_error}",
                file=sys.stderr,
            )

    def _prefetchable_tasks(
        self,
        tasks: list[Task],
        dependency_states: DependencyIntegrationStates | None,
    ) -> list[Task]:
        pending_ids = {task.subtask_id for task in tasks if task.subtask_id}
        return [
            task
            for task in tasks
            if not any(dep in pending_ids for dep in task.depends_on)
            and not self._check_task_blocking(task, set(), dependency_states)
        ]

    def prefetch_task_branches(
        self,
        tasks: list[Task],
        dependency_states: DependencyIntegrationStates | None = None,
        base_branch: str | None = None,
    ) -> None:
        if len(tasks) < 2:
            return
        prefetchable = self._prefetchable_tasks(tasks, dependency_states)
        if len(prefetchable) >= 2:
            self._branches.prefetch_tasks(prefetchable, base_branch=base_branch)

    def merge_and_test_tasks(
        self,
        sorted_done_tasks: list[Task],
        base_branch: str,
        apply: bool,
        *,
        dependency_states: DependencyIntegrationStates | None = None,
    ) -> tuple[list[str], list[str], list[str], dict[str, str], dict[str, str]]:
        self.merged_task_proofs = {}
        self._dependency_sync.fingerprint = None
        progress = MergeProgress()
        if apply:
            self.ensure_git_identity()
            self.ensure_full_history(base_branch)
            self.prefetch_task_branches(
                sorted_done_tasks, dependency_states, base_branch
            )
        self._merge_task_list(
            sorted_done_tasks,
            base_branch,
            apply,
            progress=progress,
            dependency_states=dependency_states,
        )
        return (
            progress.merged,
            progress.failed,
            progress.blocked,
            progress.failed_reasons,
            progress.blocked_reasons,
        )

    def _merge_task_list(
        self,
        tasks: list[Task],
        base_branch: str,
        apply: bool,
        progress: MergeProgress | None = None,
        dependency_states: DependencyIntegrationStates | None = None,
        **kwargs: Any,
    ) -> None:
        progress = _resolve_merge_progress(progress, kwargs, "_merge_task_list")
        if not apply or len(tasks) < 2:
            for task in tasks:
                self._merge_one_task(
                    task,
                    base_branch,
                    apply,
                    progress=progress,
                    dependency_states=dependency_states,
                )
            return
        batch_merge_task_list(
            self,
            tasks,
            base_branch,
            progress=progress,
            dependency_states=dependency_states,
            skip_local_ci=(self.ci_evidence_source == "remote"),
        )

    def _merge_one_task(
        self,
        task: Task,
        base_branch: str,
        apply: bool,
        progress: MergeProgress | None = None,
        dependency_states: DependencyIntegrationStates | None = None,
        **kwargs: Any,
    ) -> None:
        progress = _resolve_merge_progress(progress, kwargs, "_merge_one_task")
        pre_merge_sha: str | None = None
        self._pre_merge_sha = None
        try:
            blocked_reason = self._check_task_blocking(
                task,
                progress.unavailable,
                dependency_states,
                merged_ids=set(progress.merged),
            )
            if blocked_reason:
                print(
                    f"[Integrator] Skipping {task.subtask_id}: {blocked_reason}",
                    file=sys.stderr,
                )
                progress.blocked_reasons[task.subtask_id] = blocked_reason
                progress.blocked.append(task.subtask_id)
                progress.unavailable.add(task.subtask_id)
                return
            pre_merge_sha = self._merge_task_if_needed(
                task,
                base_branch,
                apply,
                progress.merged,
                progress.failed,
                progress.failed_reasons,
                progress.unavailable,
            )
        except (ExecutionDeadlineExceeded, ExecutionCommandTimeout) as error:
            raise self._abort_for_timeout(
                error, pre_merge_sha, Target(task.issue_number, task.subtask_id)
            ) from error
        except Exception as error:  # noqa: BLE001 - boundary: rollback and record unexpected merge failures as failed tasks
            self._handle_unexpected_merge_error(
                task, error, pre_merge_sha, apply, progress
            )

    def _handle_unexpected_merge_error(
        self,
        task: Task,
        error: Exception,
        pre_merge_sha: str | None,
        apply: bool,
        progress: MergeProgress,
    ) -> None:
        def handle_failure(failed_task: Task, reason: str) -> None:
            progress.failed_reasons[failed_task.subtask_id] = reason
            with self._failure_write(failed_task):
                handle_merge_failure(failed_task, reason, apply, forge=self.forge)

        self._recover_from_unexpected_task_error(
            task, error, pre_merge_sha, handle_failure
        )
        progress.failed.append(task.subtask_id)
        progress.unavailable.add(task.subtask_id)

    def _merge_task_if_needed(
        self,
        task: Task,
        base_branch: str,
        apply: bool,
        merged: list[str],
        failed: list[str],
        failed_reasons: dict[str, str],
        unavailable: set[str],
    ) -> str | None:
        if not apply:
            merged.append(task.subtask_id)
            return None
        resolution, already_merged, source_sha, reason = (
            self._resolve_and_fetch_task_branch(task, base_branch)
        )
        if resolution is None:
            self._record_fetch_failure(
                task, reason, apply, failed, failed_reasons, unavailable
            )
            return None
        if already_merged:
            self._record_already_merged_task(
                task,
                resolution,
                source_sha,
                apply,
                merged,
                failed,
                failed_reasons,
                unavailable,
            )
            return None
        return self._merge_fetched_task(
            task,
            resolution,
            source_sha,
            apply,
            merged,
            failed,
            failed_reasons,
            unavailable,
        )

    def _merge_fetched_task(
        self,
        task: Task,
        resolution: TaskBranchResolution,
        source_sha: str | None,
        apply: bool,
        merged: list[str],
        failed: list[str],
        failed_reasons: dict[str, str],
        unavailable: set[str],
    ) -> str | None:
        """Merge a fetched branch, skipping a no-op merge+CI re-run when its
        tip already reached the current integration HEAD (#827): e.g. the
        branch survived a prior cycle whose finalization deletion was
        blocked. `git merge --no-ff` there would be an "Already up to date"
        no-op, so re-verifying CI would only repeat a check that already
        passed as part of the cycle that put this commit on HEAD.
        """
        if source_sha is None:
            self._record_missing_source_sha(
                task, apply, failed, failed_reasons, unavailable
            )
            return None
        if is_ancestor_commit(self.repository_root, source_sha):
            self._record_already_merged_task(
                task,
                resolution,
                source_sha,
                apply,
                merged,
                failed,
                failed_reasons,
                unavailable,
            )
            return None
        return self._merge_verified_task(
            task,
            resolution,
            source_sha,
            apply,
            merged,
            failed,
            failed_reasons,
            unavailable,
        )

    def _record_fetch_failure(
        self,
        task: Task,
        reason: str,
        apply: bool,
        failed: list[str],
        failed_reasons: dict[str, str],
        unavailable: set[str],
    ) -> None:
        self._record_failure(task, reason, apply, failed, failed_reasons, unavailable)

    def _record_missing_source_sha(
        self,
        task: Task,
        apply: bool,
        failed: list[str],
        failed_reasons: dict[str, str],
        unavailable: set[str],
    ) -> None:
        self._record_failure(
            task,
            "Fetched branch has no immutable source SHA",
            apply,
            failed,
            failed_reasons,
            unavailable,
        )

    def _record_already_merged_task(
        self,
        task: Task,
        resolution: TaskBranchResolution,
        source_sha: str | None,
        apply: bool,
        merged: list[str],
        failed: list[str],
        failed_reasons: dict[str, str],
        unavailable: set[str],
    ) -> None:
        if source_sha is None:
            self._record_failure(
                task,
                "Already-merged branch has no immutable source SHA",
                apply,
                failed,
                failed_reasons,
                unavailable,
            )
            return
        merged.append(task.subtask_id)
        self.merged_task_proofs[task.issue_number] = TaskIntegrationProof(
            issue_number=task.issue_number,
            subtask_id=task.subtask_id,
            branch_name=resolution.branch_name,
            source_sha=source_sha,
            source=resolution.source,
            resolution=resolution,
        )

    def _merge_verified_task(
        self,
        task: Task,
        resolution: TaskBranchResolution,
        source_sha: str,
        apply: bool,
        merged: list[str],
        failed: list[str],
        failed_reasons: dict[str, str],
        unavailable: set[str],
    ) -> str | None:
        target = Target(task.issue_number, task.subtask_id, source_sha)
        if self.execution is not None:
            # #820: reserve the attempt (and read the retry history) before anything
            # is merged or prepared; a blocked history starts nothing.
            self.execution.begin_attempt(target, "dependency")
        merged_ok, pre_merge_sha, reason = self._merge_task_branch(
            resolution.branch_name, source_sha
        )
        if not merged_ok or pre_merge_sha is None:
            self._record_failure(
                task, reason, apply, failed, failed_reasons, unavailable
            )
            return pre_merge_sha
        if self.ci_evidence_source != "remote":
            try:
                ci_ok, reason, output = self._verify_ci_and_rollback(
                    pre_merge_sha, target
                )
            except Exception:  # noqa: BLE001 - cleanup: abort merge and restore the pre-merge tree before reraising
                self.abort_merge()
                self.rollback_to(pre_merge_sha)
                raise
            if not ci_ok:
                self._record_failure(
                    task, reason, apply, failed, failed_reasons, unavailable, output
                )
                return pre_merge_sha
        merged.append(task.subtask_id)
        self.merged_task_proofs[task.issue_number] = TaskIntegrationProof(
            issue_number=task.issue_number,
            subtask_id=task.subtask_id,
            branch_name=resolution.branch_name,
            source_sha=source_sha,
            source=resolution.source,
            resolution=resolution,
        )
        return pre_merge_sha

    def _record_failure(
        self,
        task: Task,
        reason: str,
        apply: bool,
        failed: list[str],
        reasons: dict[str, str],
        unavailable: set[str],
        ci_output: str | None = None,
    ) -> None:
        reasons[task.subtask_id] = reason
        with self._failure_write(task):
            handle_merge_failure(task, reason, apply, ci_output, forge=self.forge)
        failed.append(task.subtask_id)
        unavailable.add(task.subtask_id)

    # Aliases supporting BatchMergeHost protocol without private member access
    def resolve_and_fetch_task_branch(
        self, task: Task, base_branch: str
    ) -> tuple[TaskBranchResolution | None, bool, str | None, str]:
        return self._resolve_and_fetch_task_branch(task, base_branch)

    def record_fetch_failure(
        self,
        task: Task,
        reason: str,
        apply: bool,
        failed: list[str],
        failed_reasons: dict[str, str],
        unavailable: set[str],
    ) -> None:
        self._record_fetch_failure(
            task, reason, apply, failed, failed_reasons, unavailable
        )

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
    ) -> None:
        self._record_already_merged_task(
            task,
            resolution,
            source_sha,
            apply,
            merged,
            failed,
            failed_reasons,
            unavailable,
        )

    def record_missing_source_sha(
        self,
        task: Task,
        apply: bool,
        failed: list[str],
        failed_reasons: dict[str, str],
        unavailable: set[str],
    ) -> None:
        self._record_missing_source_sha(
            task, apply, failed, failed_reasons, unavailable
        )

    def check_task_blocking(
        self,
        task: Task,
        unavailable_ids: set[str],
        dependency_states: DependencyIntegrationStates | None,
        merged_ids: set[str],
    ) -> str | None:
        return self._check_task_blocking(
            task, unavailable_ids, dependency_states, merged_ids=merged_ids
        )

    def merge_task_branch(
        self, branch_name: str, source_sha: str
    ) -> tuple[bool, str | None, str]:
        return self._merge_task_branch(branch_name, source_sha)

    def record_failure(
        self,
        task: Task,
        reason: str,
        apply: bool,
        failed: list[str],
        reasons: dict[str, str],
        unavailable: set[str],
        ci_output: str | None = None,
    ) -> None:
        self._record_failure(
            task, reason, apply, failed, reasons, unavailable, ci_output
        )

    def abort_for_timeout(
        self, error: BaseException, pre_merge_sha: str | None, target: Target
    ) -> IntegrationExecutionAbort:
        return self._abort_for_timeout(error, pre_merge_sha, target)

    def handle_unexpected_merge_error(
        self,
        task: Task,
        error: Exception,
        pre_merge_sha: str | None,
        apply: bool,
        progress: Any,
    ) -> None:
        self._handle_unexpected_merge_error(task, error, pre_merge_sha, apply, progress)

    def verify_ci_and_rollback(
        self, pre_merge_sha: str, target: Target | None = None
    ) -> tuple[bool, str, str | None]:
        return self._verify_ci_and_rollback(pre_merge_sha, target)

    def merge_one_task(
        self,
        task: Task,
        base_branch: str,
        apply: bool,
        progress: Any = None,
        dependency_states: DependencyIntegrationStates | None = None,
        **kwargs: Any,
    ) -> None:
        self._merge_one_task(
            task,
            base_branch,
            apply,
            progress=progress,
            dependency_states=dependency_states,
            **kwargs,
        )

    def abort_for_stage(
        self, result: CiStageResult, pre_merge_sha: str, target: Target | None
    ) -> IntegrationExecutionAbort:
        return self._abort_for_stage(result, pre_merge_sha, target)
