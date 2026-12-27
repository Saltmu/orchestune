"""Concrete steps executed by the integration pipeline.

The orchestration primitives and shared context live in :mod:`orchestune.integrator`.
Keeping the concrete operations here makes the dependency direction explicit: steps
depend on the pipeline contract, while the integrator loads its default steps lazily.
"""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from orchestune.read_dependencies.git import WriteCollectionResult

from pathlib import Path

from orchestune.forge import ForgeAuthError, ForgeError
from orchestune.infra.execution_deadline import (
    ExecutionCommandTimeout,
    ExecutionDeadlineExceeded,
    ExecutionInterrupt,
)
from orchestune.infra.git_cli import (
    run_git,
)
from orchestune.infra.process_utils import default_ci_command, file_lock
from orchestune.integrator.attempt import (
    PublishStatus,
    find_open_attempts,
    handle_non_required_review,
    prepare_attempt_context,
    publish_attempt_branch,
    set_new_attempt_identity,
    start_required_review,
)
from orchestune.integrator.attempt import (
    mark_tasks_included as _mark_tasks_included,  # noqa: F401 - compatibility re-export
)
from orchestune.integrator.attempt_cleanup import (
    cleanup_orphaned_open_attempts,
)
from orchestune.integrator.attempt_state import (
    PartialRecoveryAction,
    PartialRecoveryTaskState,
    RecoveryCheckpoint,
    RepairAttemptRecord,
    RevalidationRequestRecord,
    route_stale_classification,
)
from orchestune.integrator.automerge_step import (
    AutoMergeChildIntegrationStep,
    clear_parent_branch_stale_marker,
)
from orchestune.integrator.child_issue_close import RetryChildIssueCloseStep
from orchestune.integrator.execution import IntegrationExecutionAbort
from orchestune.integrator.failure_diagnostics import (
    extract_failure_diagnostics,
    format_failure_summary,
)
from orchestune.integrator.git_ops import IntegrationMerger
from orchestune.integrator.merge_policy import (
    CAS_REJECTION_MARKERS as _CAS_REJECTION_MARKERS,  # noqa: F401 - compatibility re-export
)
from orchestune.integrator.merge_policy import (
    PARENT_BRANCH_STALE_LABEL as _PARENT_BRANCH_STALE_LABEL,  # noqa: F401 - compatibility re-export
)
from orchestune.integrator.merge_policy import (
    is_parent_branch_cas_rejection as _is_parent_branch_cas_rejection,  # noqa: F401 - compatibility re-export
)
from orchestune.integrator.pr import ensure_integration_pr
from orchestune.integrator.proofs import TaskIntegrationProof
from orchestune.integrator.read_gate import (
    prepare_read_gate,
    read_gate_diagnostics,
    validate_read_finalization,
)
from orchestune.integrator.review_gate import (
    ChildReviewGateDecision,
    ChildReviewGateFailure,
    ChildReviewGateInput,
    decide_child_review_gate,
    fetch_child_review_gate_outcome,
)
from orchestune.integrator.step_preflight import (
    CyclePreparationState as _CyclePreparationState,
)
from orchestune.integrator.step_preflight import (
    build_child_review_gate_input as _build_child_review_gate_input,
)
from orchestune.integrator.step_preflight import (
    check_open_attempts_early_exit as _check_open_attempts_early_exit,
)
from orchestune.integrator.step_preflight import (
    decide_child_review_gate_for_ctx as _decide_child_review_gate_impl,
)
from orchestune.integrator.step_preflight import (
    get_cached_child_review_gate_outcome as _get_cached_child_review_gate_outcome,
)
from orchestune.integrator.tasks import load_integration_tasks
from orchestune.integrator.types import (
    IntegrationComponent,
    IntegrationContext,
    IntegrationReport,
    IntegrationStatus,
    project_child_review_gate_report,
)
from orchestune.integrator.worktree import IntegrationWorktree
from orchestune.read_dependencies.git import WriteDiffKind, collect_write_set
from orchestune.read_dependencies.validation import (
    CandidateEvaluationState,
    RevalidationRequestSpec,
    StaleClassificationDecision,
    VerificationEvidenceItem,
    build_revalidation_request,
    classify_cross_epic_staleness,
    verify_collected_verification_result,
)
from orchestune.remote_ci_checks import normalize_required_checks
from orchestune.task_branch_resolution import TaskBranchResolver
from orchestune.worktree_ops.temp_branches import (
    prune_stale_integration_temp_branches,
)


def collect_integration_fix_write_set(
    before_sha: str,
    after_sha: str,
    *,
    cwd: object,
) -> WriteCollectionResult:
    """Re-collect complete write set added by conflict/semantic fixes (C2)."""
    return collect_write_set(
        before_sha,
        after_sha,
        diff_kind=WriteDiffKind.INTEGRATION_FIX,
        cwd=Path(str(cwd)),
    )


def collect_main_promotion_write_set(
    main_sha: str,
    candidate_sha: str,
    *,
    cwd: object,
) -> WriteCollectionResult:
    """Collect complete write set introduced onto the target main branch (C2)."""
    return collect_write_set(
        main_sha,
        candidate_sha,
        diff_kind=WriteDiffKind.MAIN_PROMOTION,
        cwd=Path(str(cwd)),
    )


@contextmanager
def _retry_file_lock(lock_path, attempts: int = 3) -> Iterator[None]:
    """短時間の共有git操作に限り、競合ロックを少数回リトライする。"""
    lock = None
    last_error: RuntimeError | None = None
    for attempt in range(attempts):
        candidate = file_lock(lock_path)
        try:
            candidate.__enter__()
        except RuntimeError as error:
            last_error = error
            if attempt + 1 < attempts:
                time.sleep(0.05 * (attempt + 1))
            continue
        lock = candidate
        break
    if lock is None:
        assert last_error is not None
        raise last_error

    try:
        yield
    except BaseException as error:  # noqa: BLE001 - cleanup: must release the shared file lock on BaseException before reraising
        lock.__exit__(type(error), error, error.__traceback__)
        raise
    else:
        lock.__exit__(None, None, None)


_T = TypeVar("_T")


class PrepareTasksStep(IntegrationComponent):
    @staticmethod
    def _run_prepare_call(
        ctx: IntegrationContext, fn: Callable[[], _T]
    ) -> tuple[_T | None, IntegrationReport | None]:
        try:
            return fn(), None
        except ForgeAuthError:
            raise
        except (
            IntegrationExecutionAbort,
            ExecutionDeadlineExceeded,
            ExecutionCommandTimeout,
            ExecutionInterrupt,
        ):
            raise
        except (subprocess.CalledProcessError, OSError, ForgeError) as error:
            diag = extract_failure_diagnostics(error, step="PrepareTasksStep")
            failure: IntegrationReport = {
                "status": IntegrationStatus.FAILURE,
                "error": format_failure_summary(diag),
                "failure_diagnostics": diag,
            }
            return None, failure
        except Exception as error:
            ctx.failure_diagnostics = extract_failure_diagnostics(
                error, step="PrepareTasksStep"
            )
            raise

    def execute(self, ctx: IntegrationContext) -> IntegrationReport:
        loaded, failure = self._run_prepare_call(
            ctx,
            lambda: load_integration_tasks(
                ctx.config.parent_issue_number,
                forge=ctx.config.forge,
                ignore_patterns=ctx.config.dag_ignore_patterns,
                threshold=ctx.config.dag_similarity_threshold,
            ),
        )
        if failure is not None:
            return failure
        assert loaded is not None
        (
            sorted_done_tasks,
            ctx.unparsable_done_tasks,
            ctx.dependency_states,
        ) = loaded
        self._warn_and_flag_unparsable_done_tasks(ctx)

        # Dependency states for escalated and other non-done children are kept
        # separately, so only open done tasks remain merge candidates here.
        ctx.active_done_tasks = [
            task
            for task in sorted_done_tasks
            if task.issue_state != "CLOSED" and task.parent_state != "CLOSED"
        ]

        if not ctx.active_done_tasks:
            if ctx.config.apply:
                self._cleanup_orphaned_open_attempts(ctx)
            return {"status": IntegrationStatus.NO_DONE_TASKS}

        if ctx.config.apply:
            open_prs, failure = self._run_prepare_call(
                ctx, lambda: ctx.forge.list_open_prs(include_files=False)
            )
            if failure is not None:
                return failure
            assert open_prs is not None
            ctx.task_branch_resolver = TaskBranchResolver(open_prs)

        return {"status": IntegrationStatus.SUCCESS}

    @staticmethod
    def _cleanup_orphaned_open_attempts(ctx: IntegrationContext) -> None:
        try:
            cleanup_orphaned_open_attempts(
                ctx.forge, ctx.original_root, ctx.config.parent_issue_number
            )
        except (ForgeAuthError, ExecutionDeadlineExceeded, ExecutionCommandTimeout):
            raise
        except Exception as error:  # noqa: BLE001 - boundary: keep NO_DONE_TASKS non-fatal on transient cleanup errors
            print(
                "Warning: Failed to clean up orphaned integration attempts for "
                f"parent #{ctx.config.parent_issue_number}: {error}",
                file=sys.stderr,
            )

    def _warn_and_flag_unparsable_done_tasks(self, ctx: IntegrationContext) -> None:
        for task in ctx.unparsable_done_tasks:
            print(
                f"Warning: status:done issue #{task.issue_number} has no extractable "
                "subtask_id (Footprint YAML block missing or malformed); excluded "
                "from integration without being marked merged or failed.",
                file=sys.stderr,
            )
            if ctx.config.apply:
                try:
                    ctx.forge.add_comment(
                        task.issue_number,
                        "Integratorは、このIssueのFootprint YAMLブロックから"
                        "`subtask_id`を抽出できなかったため、統合対象から除外しました。\n"
                        "Issue本文のFootprintブロックを確認し、`subtask_id`を修正してください。",
                    )
                except (ExecutionDeadlineExceeded, ExecutionCommandTimeout) as error:
                    # #820: a timed-out comment write may have taken effect; hold it
                    # for reconciliation instead of reporting a safe, retryable timeout.
                    if ctx.execution is None:
                        raise
                    raise ctx.execution.timeout_abort(
                        error, "PrepareTasksStep", write_step=True, before_start=False
                    ) from error
                except Exception as error:  # noqa: BLE001 - boundary: report malformed child metadata and exclude it from merging
                    print(
                        "Warning: Failed to comment on unparsable done issue "
                        f"#{task.issue_number}: {error}",
                        file=sys.stderr,
                    )


class SetupWorktreeStep(IntegrationComponent):
    def __init__(self, *, cycle_state: _CyclePreparationState | None = None) -> None:
        self._cycle_state = cycle_state

    def execute(self, ctx: IntegrationContext) -> IntegrationReport:
        if not ctx.config.apply:
            return {"status": IntegrationStatus.SUCCESS}
        manager = IntegrationWorktree(ctx.original_root, ctx.temp_branch)
        try:
            self._fetch_parent_base_if_needed(manager, ctx)
        except (subprocess.CalledProcessError, OSError, RuntimeError) as error:
            return {
                "status": IntegrationStatus.FAILED_TO_CREATE_TEMP_WORKTREE,
                "error": f"Failed to create temp worktree: {error}",
            }
        early = self._check_early_exit(ctx)
        if early is not None:
            return early
        try:
            self._create_worktree(manager, ctx)
        except (subprocess.CalledProcessError, OSError, RuntimeError) as error:
            return {
                "status": IntegrationStatus.FAILED_TO_CREATE_TEMP_WORKTREE,
                "error": f"Failed to create temp worktree: {error}",
            }
        return {"status": IntegrationStatus.SUCCESS}

    def _check_early_exit(self, ctx: IntegrationContext) -> IntegrationReport | None:
        merger = MergeAndTestStep._new_merger(ctx, cycle_state=self._cycle_state)  # noqa: SLF001
        if self._cycle_state is not None:
            self._cycle_state.branch_source = merger._branches  # noqa: SLF001
        attempts = find_open_attempts(ctx.forge, ctx.config.parent_issue_number)
        if attempts:
            return _check_open_attempts_early_exit(ctx, merger, attempts)
        if self._cycle_state is not None:
            self._cycle_state.attempt_checked_no_reusable = True
        try:
            ctx.attempt_base_sha = run_git(
                ["rev-parse", "--verify", ctx.base_branch],
                cwd=ctx.original_root,
            ).stdout.strip()
        except (subprocess.CalledProcessError, OSError):
            return None
        blocked = MergeAndTestStep._preflight_child_review_gate(  # noqa: SLF001
            ctx, merger, cycle_state=self._cycle_state
        )
        if blocked is not None:
            return blocked
        if self._cycle_state is not None:
            self._cycle_state.preflight_checked = True
        return None

    def _create_worktree(
        self, manager: IntegrationWorktree, ctx: IntegrationContext
    ) -> None:
        self._run_garbage_collection(manager, ctx)
        with file_lock(manager.lock_path()):
            manager.reclaim(manager.temp_path())
            run_git(
                ["worktree", "add", str(manager.temp_path()), ctx.base_branch],
                cwd=ctx.original_root,
                check=True,
            )
        ctx.repository_root = manager.temp_path()
        ctx.config.repository_root = manager.temp_path()
        ctx.temp_worktree_path = manager.temp_path()

    @staticmethod
    def _run_garbage_collection(
        manager: IntegrationWorktree, ctx: IntegrationContext
    ) -> None:
        try:
            with _retry_file_lock(manager.gc_lock_path()):
                run_git(["worktree", "prune"], cwd=ctx.original_root, check=False)
                prune_stale_integration_temp_branches(
                    ctx.original_root, forge=ctx.config.forge
                )
        except RuntimeError as error:
            print(
                f"Warning: Skipping integration GC due to lock contention: {error}",
                file=sys.stderr,
            )

    @staticmethod
    def _fetch_parent_base_if_needed(
        manager: IntegrationWorktree, ctx: IntegrationContext
    ) -> None:
        base_name = ctx.base_branch.removeprefix("origin/")
        with _retry_file_lock(manager.base_ref_lock_path(ctx.base_branch)):
            run_git(
                ["fetch", "origin", f"{base_name}:refs/remotes/origin/{base_name}"],
                cwd=ctx.original_root,
                check=True,
            )


class MergeAndTestStep(IntegrationComponent):
    def __init__(self, *, cycle_state: _CyclePreparationState | None = None) -> None:
        self._cycle_state = cycle_state

    def execute(self, ctx: IntegrationContext) -> IntegrationReport:
        if (
            ctx.config.apply
            and ctx.config.ci_evidence_source == "remote"
            and not normalize_required_checks(ctx.config.required_ci_checks)
        ):
            return {
                "status": IntegrationStatus.FAILURE,
                "error": "ci_evidence_source='remote' requires non-empty required_ci_checks (fail-closed)",
            }
        try:
            merger = (
                self._new_merger(ctx)
                if self._cycle_state is None
                else self._new_merger(ctx, cycle_state=self._cycle_state)
            )
            early = self._prepare_attempt_and_preflight(ctx, merger)
            if early is not None:
                return early
            if not merger.create_temp_branch(
                ctx.temp_branch, ctx.base_branch, ctx.config.apply
            ):
                return {
                    "status": IntegrationStatus.FAILED_TO_CREATE_TEMP_BRANCH,
                    "error": "Failed to create temp branch",
                }

            results = merger.merge_and_test_tasks(
                ctx.active_done_tasks,
                ctx.base_branch,
                ctx.config.apply,
                dependency_states=ctx.dependency_states,
            )
            report = self._record_merge_results(ctx, results, merger.merged_task_proofs)
            if report["status"] == IntegrationStatus.SUCCESS and ctx.config.apply:
                set_new_attempt_identity(ctx)
            return report
        except Exception as error:  # noqa: BLE001 - boundary: turn preparation failure into a visible integration report
            return {
                "status": IntegrationStatus.FAILURE,
                "error": f"Error during merge and test: {error}",
            }

    def _prepare_attempt_and_preflight(
        self, ctx: IntegrationContext, merger: IntegrationMerger
    ) -> IntegrationReport | None:
        state = self._cycle_state
        if state is None or not state.attempt_checked_no_reusable:
            reuse, error = prepare_attempt_context(ctx, merger)
            if reuse is not None:
                report: IntegrationReport = {"status": IntegrationStatus(reuse)}
                if error is not None:
                    report["error"] = error
                return report
        if not ctx.config.apply:
            return None
        if not ctx.attempt_base_sha:
            ctx.attempt_base_sha = run_git(
                ["rev-parse", "--verify", ctx.base_branch],
                cwd=ctx.repository_root,
            ).stdout.strip()
        if state is not None and state.preflight_checked:
            return None
        return self._preflight_child_review_gate(ctx, merger, cycle_state=state)

    @staticmethod
    def _preflight_child_review_gate(
        ctx: IntegrationContext,
        merger: IntegrationMerger,
        *,
        cycle_state: _CyclePreparationState | None = None,
    ) -> IntegrationReport | None:
        if ctx.config.child_review_gate == "off" or not ctx.active_done_tasks:
            return None
        gate_inputs, gate_failures = MergeAndTestStep._collect_preflight_gate_entries(
            ctx, merger
        )
        if not gate_inputs and not gate_failures:
            return None
        decision = decide_child_review_gate(
            gate_inputs, precomputed_failures=gate_failures
        )
        if decision.passed:
            return None
        AutoMergeChildIntegrationStep(cycle_state=cycle_state).handle_review_gate_block(
            ctx, decision
        )
        return project_child_review_gate_report(ctx, decision)

    @staticmethod
    def _collect_preflight_gate_entries(
        ctx: IntegrationContext,
        merger: IntegrationMerger,
    ) -> tuple[list[ChildReviewGateInput], list[ChildReviewGateFailure]]:
        gate_inputs: list[ChildReviewGateInput] = []
        gate_failures: list[ChildReviewGateFailure] = []
        unavailable: set[str] = set()
        eligible_ids: set[str] = set()
        for task in ctx.active_done_tasks:
            blocked_reason = merger._check_task_blocking(  # noqa: SLF001
                task, unavailable, ctx.dependency_states, merged_ids=eligible_ids
            )
            if isinstance(blocked_reason, str) and blocked_reason:
                unavailable.add(task.subtask_id)
                continue
            resolved = merger._resolve_and_fetch_task_branch(  # noqa: SLF001
                task, ctx.base_branch
            )
            if not isinstance(resolved, tuple) or len(resolved) != 4:
                continue
            resolution, _already_merged, source_sha, _reason = resolved
            if resolution is None or not source_sha:
                unavailable.add(task.subtask_id)
                continue
            eligible_ids.add(task.subtask_id)
            built = _build_child_review_gate_input(
                task,
                source_sha,
                resolution,
                _get_cached_child_review_gate_outcome(
                    ctx,
                    task.issue_number,
                    fetch_outcome=fetch_child_review_gate_outcome,
                ),
            )
            if isinstance(built, ChildReviewGateFailure):
                gate_failures.append(built)
            else:
                gate_inputs.append(built)
        return gate_inputs, gate_failures

    @staticmethod
    def _new_merger(
        ctx: IntegrationContext,
        *,
        cycle_state: _CyclePreparationState | None = None,
    ) -> IntegrationMerger:
        merger = IntegrationMerger(
            ctx.repository_root,
            ctx.original_root,
            ctx.config.ci_command or default_ci_command(),
            ctx.config.forge,
            branch_resolver=ctx.task_branch_resolver,
            execution=ctx.execution,
            policy=ctx.config.execution_policy,
            process_runner=ctx.config.process_runner,
        )
        if cycle_state is not None and cycle_state.branch_source is not None:
            merger.attach_branch_source(cycle_state.branch_source)
        merger.ci_evidence_source = ctx.config.ci_evidence_source
        return merger

    @staticmethod
    def _record_merge_results(
        ctx: IntegrationContext,
        results: tuple[list[str], list[str], list[str], dict[str, str], dict[str, str]],
        proofs: dict[int, TaskIntegrationProof],
    ) -> IntegrationReport:
        merged, failed, blocked, failed_reasons, blocked_reasons = results
        ctx.merged_tasks.extend(merged)
        ctx.failed_tasks.extend(failed)
        ctx.blocked_tasks.extend(blocked)
        ctx.failed_reasons.update(failed_reasons)
        ctx.blocked_reasons.update(blocked_reasons)
        ctx.merged_task_proofs.update(proofs)
        ctx.task_merge_receipts.update(
            {
                issue_number: proof.merge_receipt
                for issue_number, proof in proofs.items()
            }
        )
        if not failed and merged:
            return {"status": IntegrationStatus.SUCCESS}
        return {
            "status": IntegrationStatus.PARTIAL_SUCCESS
            if merged
            else IntegrationStatus.FAILURE,
            "merged": ctx.merged_tasks,
            "failed": ctx.failed_tasks,
            "failed_reasons": ctx.failed_reasons,
            "blocked": ctx.blocked_tasks,
            "blocked_reasons": ctx.blocked_reasons,
        }


class PushTempBranchStep(IntegrationComponent):
    def execute(self, ctx: IntegrationContext) -> IntegrationReport:
        if not ctx.config.apply:
            return {"status": IntegrationStatus.SUCCESS}
        if ctx.failed_tasks or not ctx.merged_tasks:
            return {"status": ctx.status}
        if ctx.reuse_existing_temp_branch:
            return {"status": IntegrationStatus.SUCCESS}
        # Reject Layer 1 before publishing a PR without resumable review state.
        decision = _decide_child_review_gate(ctx)
        if not decision.passed:
            AutoMergeChildIntegrationStep().handle_review_gate_block(ctx, decision)
            return project_child_review_gate_report(ctx, decision)
        if ctx.attempt_identity is None:
            return {
                "status": IntegrationStatus.FAILED_TO_PUSH_TEMP_BRANCH,
                "error": "integration attempt identity is missing",
            }

        try:
            head = (
                run_git(["rev-parse", "HEAD"], cwd=ctx.repository_root).stdout.strip()
                or "HEAD"
            )
            result = publish_attempt_branch(
                ctx.repository_root, ctx.attempt_identity, head
            )
            if result.status in {PublishStatus.CREATED, PublishStatus.ADOPTED}:
                return {"status": IntegrationStatus.SUCCESS}
            return {
                "status": IntegrationStatus.FAILED_TO_PUSH_TEMP_BRANCH,
                "error": result.detail,
            }
        except (subprocess.CalledProcessError, OSError) as error:
            push_error = getattr(error, "stderr", None) or str(error)
            print(
                f"Failed to push temp branch: {push_error} "
                "(will retry next cycle; check git remote push permissions/network)",
                file=sys.stderr,
            )
            return {
                "status": IntegrationStatus.FAILED_TO_PUSH_TEMP_BRANCH,
                "error": push_error,
            }


class EnsureIntegrationPrStep(IntegrationComponent):
    def execute(self, ctx: IntegrationContext) -> IntegrationReport:
        if not ctx.config.apply:
            return {"status": IntegrationStatus.SUCCESS}
        if (
            ctx.status == IntegrationStatus.FAILED_TO_PUSH_TEMP_BRANCH
            or ctx.failed_tasks
            or not ctx.merged_tasks
        ):
            return {"status": ctx.status}
        if ctx.integration_pr_number is not None:
            return {
                "status": IntegrationStatus.SUCCESS,
                "integration_pr_number": ctx.integration_pr_number,
            }

        try:
            pr_number = ensure_integration_pr(
                ctx.temp_branch,
                ctx.base_branch,
                ctx.merged_tasks,
                forge=ctx.config.forge,
            )
            ctx.integration_pr_number = pr_number
            return {
                "status": IntegrationStatus.SUCCESS,
                "integration_pr_number": pr_number,
            }
        except Exception as error:  # noqa: BLE001 - boundary: turn preparation failure into a visible integration report
            print(
                f"Warning: failed to ensure integration PR: {error} "
                "(will retry next cycle; check gh auth status and PR permissions)",
                file=sys.stderr,
            )
            return {"status": IntegrationStatus.SUCCESS, "integration_pr_number": None}


class SemanticReviewStep(IntegrationComponent):
    def execute(self, ctx: IntegrationContext) -> IntegrationReport:
        if not ctx.config.apply:
            return {"status": IntegrationStatus.SUCCESS}
        if (
            ctx.failed_tasks
            or not ctx.merged_tasks
            or ctx.integration_pr_number is None
        ):
            return {"status": ctx.status}

        decision = _decide_child_review_gate(ctx)
        if not decision.passed:
            AutoMergeChildIntegrationStep().handle_review_gate_block(ctx, decision)
            return project_child_review_gate_report(ctx, decision)

        if ctx.semantic_review_state is not None:
            error = validate_read_finalization(ctx)
            if error:
                return AutoMergeChildIntegrationStep().handle_read_gate_block(
                    ctx, error
                )
            return {"status": IntegrationStatus.SUCCESS}

        if ctx.config.semantic_review_mode != "required":
            prepare_read_gate(
                ctx,
                run_git(["rev-parse", "HEAD"], cwd=ctx.repository_root).stdout.strip(),
            )
        handled, dispatched = handle_non_required_review(ctx)
        if handled:
            return {
                "status": IntegrationStatus.SUCCESS,
                "semantic_review_dispatched": dispatched,
                "read_gate": read_gate_diagnostics(ctx),
            }
        status = start_required_review(
            ctx,
            lambda _forge, issue_number: _get_cached_child_review_gate_outcome(
                ctx, issue_number, fetch_outcome=fetch_child_review_gate_outcome
            ),
        )
        return {
            "status": IntegrationStatus(status),
            "read_gate": read_gate_diagnostics(ctx),
        }


class LabelIncludedStep(IntegrationComponent):
    def execute(self, ctx: IntegrationContext) -> IntegrationReport:
        if not ctx.config.apply:
            return {"status": IntegrationStatus.SUCCESS}
        return {
            "status": IntegrationStatus.SUCCESS,
            "newly_included": ctx.newly_included,
        }


def _decide_child_review_gate(ctx: IntegrationContext) -> ChildReviewGateDecision:
    return _decide_child_review_gate_impl(
        ctx, fetch_outcome=fetch_child_review_gate_outcome
    )


def build_or_reuse_revalidation_record(
    spec: RevalidationRequestSpec,
    *,
    executor_ref: str,
    reservation_id: str | None = None,
    existing: RevalidationRequestRecord | None = None,
) -> tuple[RevalidationRequestRecord, bool]:
    """Fix an idempotent request record and reuse it instead of relaunching."""
    req = build_revalidation_request(spec)
    if existing is not None and existing.idempotency_key == req.identity_binding:
        return existing, True
    record = RevalidationRequestRecord(
        request_id=req.request_id,
        idempotency_key=req.identity_binding,
        target_subtask_id=spec.subtask_id,
        origin_artifact_id=f"{spec.issue_number}:{spec.attempt_id}",
        target_generation=spec.evidence_generation,
        required_kinds=tuple(k.value for k in req.required_kinds),
        executor_ref=executor_ref,
        status="persisted",
        resume_point=RecoveryCheckpoint.REQUEST_PERSISTED.value,
        reservation_id=reservation_id,
    )
    return record, False


def _hold_revalidation_task(
    task: PartialRecoveryTaskState,
    *,
    status: str,
    reasons: tuple[str, ...],
) -> tuple[PartialRecoveryTaskState, bool, tuple[str, ...]]:
    reason = ";".join(reasons) if reasons else status
    req = (
        replace(
            task.revalidation_request,
            status=status,
            resume_point=RecoveryCheckpoint.HELD.value,
            hold_reason=reason,
        )
        if task.revalidation_request is not None
        else None
    )
    held = replace(
        task,
        resume_point=RecoveryCheckpoint.HELD,
        revalidation_request=req,
        hold_reason=reason,
    )
    return held, False, reasons


def collect_and_reclassify_revalidation(
    task: PartialRecoveryTaskState,
    *,
    spec: RevalidationRequestSpec,
    collected_items: tuple[VerificationEvidenceItem, ...],
    expected_validation_generation: int,
    expected_evidence_digest: str,
    base_evaluation: CandidateEvaluationState,
) -> tuple[PartialRecoveryTaskState, bool, tuple[str, ...]]:
    """Verify collected results against generation binding before reclassifying."""
    if not collected_items:
        return _hold_revalidation_task(
            task, status="unknown", reasons=("collected_results_empty",)
        )
    req = build_revalidation_request(spec)
    ok, mismatches = verify_collected_verification_result(
        req,
        collected_items,
        expected_validation_generation=expected_validation_generation,
        expected_evidence_digest=expected_evidence_digest,
    )
    if not ok:
        return _hold_revalidation_task(
            task, status="stale_rejected", reasons=mismatches
        )
    merged_by_key: dict[tuple[str, str], VerificationEvidenceItem] = {
        (item.requirement_id, item.kind.value): item
        for item in base_evaluation.verifications
    }
    for item in collected_items:
        merged_by_key[(item.requirement_id, item.kind.value)] = item
    decision = classify_cross_epic_staleness(
        replace(base_evaluation, verifications=tuple(merged_by_key.values()))
    )
    action = route_stale_classification(decision)
    updated_req = (
        replace(
            task.revalidation_request,
            status="collected",
            resume_point=RecoveryCheckpoint.RESULT_COLLECTED.value,
            hold_reason=None,
        )
        if task.revalidation_request is not None
        else None
    )
    checkpoint = (
        RecoveryCheckpoint.HELD
        if action is PartialRecoveryAction.HOLD_FOR_RECOVERY_OR_REVIEW
        else RecoveryCheckpoint.RESULT_COLLECTED
    )
    next_gen = (
        decision.next_validation_generation
        if decision.advance_validation_generation
        else task.attached_validation_generation
    )
    return (
        replace(
            task,
            classification=decision.primary.value,
            action=action,
            reasons=decision.reasons,
            resume_point=checkpoint,
            revalidation_request=updated_req,
            attached_validation_generation=next_gen,
            hold_reason=decision.hold_reason,
        ),
        True,
        (),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class PartialRecoveryTaskSpec:
    """Inputs for classifying and planning recovery for a single task."""

    subtask_id: str
    issue_number: int
    origin_artifact_id: str
    origin_head_sha: str
    claim_history: tuple[str, ...]
    implementation_attempts: int
    evaluation: CandidateEvaluationState
    revalidation_spec: RevalidationRequestSpec | None = None
    executor_ref: str = "revalidation-worker"
    approval_ref: str | None = None
    footprint_approved: bool = False
    reservation_id: str | None = None
    ownership_generation: int | None = None
    lineage_id: str | None = None
    base_sha: str = ""
    attempt_number: int = 1
    validation_conditions: tuple[str, ...] = ()


def _build_repair_record(
    spec: PartialRecoveryTaskSpec,
    decision: StaleClassificationDecision,
    *,
    is_integration_fix: bool,
) -> tuple[RepairAttemptRecord | None, str | None]:
    if not spec.approval_ref or not spec.footprint_approved:
        return None, "repair_approval_or_footprint_missing"
    reval = spec.revalidation_spec
    record = RepairAttemptRecord(
        target_subtask_id=spec.subtask_id,
        is_integration_fix=is_integration_fix,
        origin_artifact_id=spec.origin_artifact_id,
        target_generation=spec.evaluation.validation_generation,
        reason=";".join(decision.reasons) or decision.primary.value,
        origin_resources=reval.origin_resources if reval is not None else (),
        propagation_paths=reval.propagation_paths if reval is not None else (),
        base_sha=spec.base_sha or (reval.base_sha if reval is not None else ""),
        start_head_sha=spec.origin_head_sha,
        approval_ref=spec.approval_ref,
        footprint_approved=spec.footprint_approved,
        validation_conditions=(
            spec.validation_conditions or decision.required_verifications
        ),
        reservation_id=spec.reservation_id,
        ownership_generation=spec.ownership_generation,
        lineage_id=spec.lineage_id or f"lineage:{spec.subtask_id}",
        attempt_number=spec.attempt_number,
        resume_point=RecoveryCheckpoint.FIX_PLANNED.value,
    )
    return record, None


def _plan_action_artifacts(
    spec: PartialRecoveryTaskSpec,
    decision: StaleClassificationDecision,
    action: PartialRecoveryAction,
) -> tuple[
    RevalidationRequestRecord | None,
    RepairAttemptRecord | None,
    RecoveryCheckpoint,
    int | None,
    str | None,
]:
    if action is PartialRecoveryAction.ATTACH_REVALIDATION:
        return (
            None,
            None,
            RecoveryCheckpoint.CLASSIFIED,
            decision.next_validation_generation,
            decision.hold_reason,
        )
    if action is PartialRecoveryAction.REVALIDATE:
        if spec.revalidation_spec is None:
            return (
                None,
                None,
                RecoveryCheckpoint.HELD,
                None,
                "revalidation_spec_missing",
            )
        reval_record, _ = build_or_reuse_revalidation_record(
            spec.revalidation_spec,
            executor_ref=spec.executor_ref,
            reservation_id=spec.reservation_id,
        )
        return reval_record, None, RecoveryCheckpoint.REQUEST_PERSISTED, None, None
    if action in {
        PartialRecoveryAction.REIMPLEMENT_TASK,
        PartialRecoveryAction.FIX_INTEGRATION_CANDIDATE,
    }:
        repair_record, hold_reason = _build_repair_record(
            spec,
            decision,
            is_integration_fix=(
                action is PartialRecoveryAction.FIX_INTEGRATION_CANDIDATE
            ),
        )
        checkpoint = (
            RecoveryCheckpoint.FIX_PLANNED
            if repair_record is not None
            else RecoveryCheckpoint.HELD
        )
        return None, repair_record, checkpoint, None, hold_reason
    if action is PartialRecoveryAction.HOLD_FOR_RECOVERY_OR_REVIEW:
        reason = (
            decision.hold_reason or ";".join(decision.reasons) or "evidence_incomplete"
        )
        return None, None, RecoveryCheckpoint.HELD, None, reason
    return None, None, RecoveryCheckpoint.CLASSIFIED, None, decision.hold_reason


def plan_partial_recovery_task(
    spec: PartialRecoveryTaskSpec,
) -> PartialRecoveryTaskState:
    """Classify one task and build only the required revalidation or repair record."""
    decision = classify_cross_epic_staleness(spec.evaluation)
    action = route_stale_classification(decision)
    reval_record, repair_record, checkpoint, attached_gen, hold_reason = (
        _plan_action_artifacts(spec, decision, action)
    )
    return PartialRecoveryTaskState(
        subtask_id=spec.subtask_id,
        issue_number=spec.issue_number,
        origin_artifact_id=spec.origin_artifact_id,
        origin_head_sha=spec.origin_head_sha,
        target_generation=spec.evaluation.validation_generation,
        classification=decision.primary.value,
        action=action,
        reasons=decision.reasons,
        claim_history=spec.claim_history,
        implementation_attempts=spec.implementation_attempts,
        resume_point=checkpoint,
        revalidation_request=reval_record,
        repair_attempt=repair_record,
        attached_validation_generation=attached_gen,
        hold_reason=hold_reason,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class IntegrationFixFollowupResult:
    """Result of re-collecting W and re-running C3/C4/C5a after an integration fix."""

    write_result: Any
    scope_expanded: bool
    new_unapproved_paths: tuple[str, ...]
    order_valid: bool
    order_reason: str | None
    staleness: StaleClassificationDecision | None
    hold_reason: str | None


def evaluate_integration_fix_followup(
    *,
    before_sha: str,
    after_sha: str,
    cwd: object,
    approved_paths: tuple[str, ...],
    reevaluate_order: Callable[[tuple[str, ...]], tuple[bool, str | None]],
    reevaluate_staleness: Callable[[tuple[str, ...]], StaleClassificationDecision],
) -> IntegrationFixFollowupResult:
    """Collect integration-fix write set and halt if unapproved paths appear."""
    write_result = collect_integration_fix_write_set(before_sha, after_sha, cwd=cwd)
    if (
        str(write_result.status) != "complete"
        or write_result.failure_reason
        or write_result.entries is None
    ):
        return IntegrationFixFollowupResult(
            write_result=write_result,
            scope_expanded=False,
            new_unapproved_paths=(),
            order_valid=False,
            order_reason="write_set_incomplete",
            staleness=None,
            hold_reason="integration_fix_write_set_incomplete",
        )
    collected: set[str] = set()
    for entry in write_result.entries:
        if entry.new_path:
            collected.add(entry.new_path)
        if entry.old_path:
            collected.add(entry.old_path)
    paths = tuple(sorted(collected))
    approved = set(approved_paths)
    unapproved = tuple(p for p in paths if p not in approved)
    if unapproved:
        return IntegrationFixFollowupResult(
            write_result=write_result,
            scope_expanded=True,
            new_unapproved_paths=unapproved,
            order_valid=False,
            order_reason="scope_expanded",
            staleness=None,
            hold_reason="integration_fix_scope_expanded",
        )
    order_valid, order_reason = reevaluate_order(paths)
    staleness = reevaluate_staleness(paths)
    hold_reason = None if order_valid else (order_reason or "order_revalidation_failed")
    return IntegrationFixFollowupResult(
        write_result=write_result,
        scope_expanded=False,
        new_unapproved_paths=(),
        order_valid=order_valid,
        order_reason=order_reason,
        staleness=staleness,
        hold_reason=hold_reason,
    )


__all__ = [
    "AutoMergeChildIntegrationStep",
    "EnsureIntegrationPrStep",
    "IntegrationFixFollowupResult",
    "LabelIncludedStep",
    "MergeAndTestStep",
    "PartialRecoveryTaskSpec",
    "PrepareTasksStep",
    "PushTempBranchStep",
    "RetryChildIssueCloseStep",
    "SemanticReviewStep",
    "SetupWorktreeStep",
    "build_or_reuse_revalidation_record",
    "clear_parent_branch_stale_marker",
    "collect_and_reclassify_revalidation",
    "evaluate_integration_fix_followup",
    "plan_partial_recovery_task",
]
