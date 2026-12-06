"""Concrete steps executed by the integration pipeline.

The orchestration primitives and shared context live in :mod:`orchestune.integrator`.
Keeping the concrete operations here makes the dependency direction explicit: steps
depend on the pipeline contract, while the integrator loads its default steps lazily.
"""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager

from orchestune.forge import REQUIRED_LABELS
from orchestune.infra.execution_deadline import (
    ExecutionCommandTimeout,
    ExecutionDeadlineExceeded,
)
from orchestune.infra.git_cli import (
    ConditionalBranchDeletionResult,
    delete_remote_branch_if_matches,
    run_git,
)
from orchestune.infra.process_utils import default_ci_command, file_lock
from orchestune.integrator.attempt import (
    PublishStatus,
    cleanup_attempt_fix_outputs,
    handle_non_required_review,
    prepare_attempt_context,
    publish_attempt_branch,
    publish_parent_under_claim,
    set_new_attempt_identity,
    start_required_review,
    validate_finalization_context,
)
from orchestune.integrator.attempt import (
    mark_tasks_included as _mark_tasks_included,
)
from orchestune.integrator.child_issue_close import RetryChildIssueCloseStep
from orchestune.integrator.finalization import (
    ensure_integration_receipt,
    resolve_merged_close_delivery,
)
from orchestune.integrator.finalization_retry import (
    handle_denied_deletion,
)
from orchestune.integrator.git_ops import IntegrationMerger
from orchestune.integrator.pr import ensure_integration_pr
from orchestune.integrator.proofs import TaskIntegrationProof
from orchestune.integrator.read_gate import (
    prepare_read_gate,
    read_gate_diagnostics,
    validate_read_finalization,
)
from orchestune.integrator.remote_ci_gate import _delete_remote_temp_branch
from orchestune.integrator.review_gate import (
    REASON_INTEGRATION_EVIDENCE_MISSING,
    ChildReviewGateDecision,
    ChildReviewGateFailure,
    ChildReviewGateInput,
    compute_review_gate_digest,
    decide_child_review_gate,
    fetch_child_review_gate_outcome,
    format_child_review_gate_escalation_comment,
    has_matching_review_gate_comment,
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
from orchestune.labels import StatusLabel
from orchestune.ledger.escalation import (
    REMOVABLE_STATUS_LABELS,
    apply_human_review_escalation,
)
from orchestune.ledger.status_labels import transition_status_label
from orchestune.models import Task
from orchestune.outcome_record import OutcomeLookupResult
from orchestune.remote_ci_checks import normalize_required_checks
from orchestune.task_branch_resolution import BranchCapability, TaskBranchResolver
from orchestune.worktree_ops.temp_branches import (
    prune_stale_integration_temp_branches,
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


class PrepareTasksStep(IntegrationComponent):
    def execute(self, ctx: IntegrationContext) -> IntegrationReport:
        (
            sorted_done_tasks,
            ctx.unparsable_done_tasks,
            ctx.dependency_states,
        ) = load_integration_tasks(
            ctx.config.parent_issue_number,
            forge=ctx.config.forge,
            ignore_patterns=ctx.config.dag_ignore_patterns,
            threshold=ctx.config.dag_similarity_threshold,
        )
        self._warn_and_flag_unparsable_done_tasks(ctx)

        # Dependency states for escalated and other non-done children are kept
        # separately, so only open done tasks remain merge candidates here.
        ctx.active_done_tasks = [
            task
            for task in sorted_done_tasks
            if task.issue_state != "CLOSED" and task.parent_state != "CLOSED"
        ]

        if not ctx.active_done_tasks:
            return {"status": IntegrationStatus.NO_DONE_TASKS}

        if ctx.config.apply:
            ctx.task_branch_resolver = TaskBranchResolver(
                ctx.forge.list_open_prs(include_files=False)
            )

        return {"status": IntegrationStatus.SUCCESS}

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
    def execute(self, ctx: IntegrationContext) -> IntegrationReport:
        if not ctx.config.apply:
            return {"status": IntegrationStatus.SUCCESS}
        try:
            self._prepare_worktree(ctx)
        except (subprocess.CalledProcessError, OSError, RuntimeError) as error:
            return {
                "status": IntegrationStatus.FAILED_TO_CREATE_TEMP_WORKTREE,
                "error": f"Failed to create temp worktree: {error}",
            }
        return {"status": IntegrationStatus.SUCCESS}

    def _prepare_worktree(self, ctx: IntegrationContext) -> None:
        manager = IntegrationWorktree(ctx.original_root, ctx.temp_branch)
        self._run_garbage_collection(manager, ctx)
        with file_lock(manager.lock_path()):
            self._fetch_parent_base_if_needed(manager, ctx)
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
            merger = self._new_merger(ctx)
            reuse, error = prepare_attempt_context(ctx, merger)
            if reuse is not None:
                report: IntegrationReport = {"status": IntegrationStatus(reuse)}
                if error is not None:
                    report["error"] = error
                return report
            if ctx.config.apply:
                ctx.attempt_base_sha = run_git(
                    ["rev-parse", "--verify", ctx.base_branch],
                    cwd=ctx.repository_root,
                ).stdout.strip()
                blocked = self._preflight_child_review_gate(ctx, merger)
                if blocked is not None:
                    return blocked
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

    @staticmethod
    def _preflight_child_review_gate(
        ctx: IntegrationContext, merger: IntegrationMerger
    ) -> IntegrationReport | None:
        if ctx.config.child_review_gate == "off" or not ctx.active_done_tasks:
            return None
        gate_inputs: list[ChildReviewGateInput] = []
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
            gate_inputs.append(
                ChildReviewGateInput(
                    issue_number=task.issue_number,
                    subtask_id=task.subtask_id,
                    expected_commit_oid=source_sha,
                    lookup_result=_get_cached_child_review_gate_outcome(
                        ctx, task.issue_number
                    ),
                )
            )
        if not gate_inputs:
            return None
        decision = decide_child_review_gate(gate_inputs)
        if decision.passed:
            return None
        AutoMergeChildIntegrationStep().handle_review_gate_block(ctx, decision)
        return project_child_review_gate_report(ctx, decision)

    @staticmethod
    def _new_merger(ctx: IntegrationContext) -> IntegrationMerger:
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
                ctx, issue_number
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


def _get_cached_child_review_gate_outcome(
    ctx: IntegrationContext, issue_number: int
) -> OutcomeLookupResult:
    cached = ctx.child_review_gate_cache.get(issue_number)
    if cached is not None:
        return cached
    result = fetch_child_review_gate_outcome(ctx.forge, issue_number)
    ctx.child_review_gate_cache[issue_number] = result
    return result


def _build_child_review_gate_inputs(
    ctx: IntegrationContext,
) -> tuple[list[ChildReviewGateInput], list[ChildReviewGateFailure]]:
    tasks_by_subtask = {
        task.subtask_id: task for task in ctx.active_done_tasks if task.subtask_id
    }
    gate_inputs: list[ChildReviewGateInput] = []
    failures: list[ChildReviewGateFailure] = []
    for subtask_id in ctx.merged_tasks:
        task = tasks_by_subtask.get(subtask_id)
        proof = None if task is None else ctx.merged_task_proofs.get(task.issue_number)
        receipt = (
            None
            if task is None
            else ctx.task_merge_receipts.get(
                task.issue_number, proof.merge_receipt if proof else None
            )
        )
        expected_sha = (
            receipt.fetched_commit_oid
            if receipt
            else (proof.source_sha if proof else "")
        )
        if task is None or not expected_sha:
            failures.append(
                ChildReviewGateFailure(
                    issue_number=None if task is None else task.issue_number,
                    subtask_id=subtask_id,
                    reason=REASON_INTEGRATION_EVIDENCE_MISSING,
                )
            )
            continue
        gate_inputs.append(
            ChildReviewGateInput(
                issue_number=task.issue_number,
                subtask_id=subtask_id,
                expected_commit_oid=expected_sha,
                lookup_result=_get_cached_child_review_gate_outcome(
                    ctx, task.issue_number
                ),
            )
        )
    return gate_inputs, failures


def _decide_child_review_gate(ctx: IntegrationContext) -> ChildReviewGateDecision:
    if ctx.config.child_review_gate == "off":
        return ChildReviewGateDecision(passed=True)
    inputs, failures = _build_child_review_gate_inputs(ctx)
    return decide_child_review_gate(inputs, precomputed_failures=failures)


#: pushが拒否されたことを示すgitの標準的な文言。認証エラーやネットワーク障害等の
#: 他のpush失敗と区別し、実際のnon-fast-forward（CAS拒否）だけを陳腐化として
#: 検知するために使う。"fetch first"は、fetchしていない状態で先に別のpushが
#: 入った場合にgitが出すバリエーション。
_CAS_REJECTION_MARKERS = ("non-fast-forward", "[rejected]", "fetch first")

#: 親Issueに付与し、直前サイクルでも親branch pushがnon-fast-forward拒否されて
#: いたことを示すマーカーラベル。#437レビュー対応: このカウントをローカルの
#: state fileへ永続化すると、GitHub Actionsのスケジュール実行ではジョブごとに
#: 新しいランナー（`actions/checkout`）を使うため、ファイルがサイクルをまたいで
#: 残らずリトライ判定が機能しない。GitHub上のラベルという、ランナーをまたいでも
#: 失われない場所に状態を置くことで、この問題自体を発生させない。
_PARENT_BRANCH_STALE_LABEL = "integration:parent-branch-stale"

#: #437レビュー対応: `orchestune bootstrap`は`ensure_labels`の唯一の呼び出し元
#: であり、`orchestune dispatch`からは自動的に再実行されない。そのため、この
#: リリース以前に一度bootstrap済みのリポジトリには`_PARENT_BRANCH_STALE_LABEL`
#: がまだ存在せず、`add_label`がリポジトリ側にラベルが無いことを理由に失敗し、
#: マーカーが一切永続化されずエスカレーション自体が機能しなくなる。初回付与の
#: 直前で`ensure_labels`により自己修復的にラベルを用意することでこれを防ぐ。
#: `forge_admin.REQUIRED_LABELS`の定義を単一の情報源として再利用する。
_PARENT_BRANCH_STALE_LABEL_SPEC = next(
    label for label in REQUIRED_LABELS if label.name == _PARENT_BRANCH_STALE_LABEL
)

#: `clear_parent_branch_stale_marker`が`remove_label`を試行する回数。
#: 一時的なAPI障害でマーカーが残置され、後の無関係なCAS拒否を誤って
#: 「2サイクル連続」と誤判定させないための少数回リトライ（#437レビュー対応）。
_CLEAR_STALE_MARKER_ATTEMPTS = 3


def _is_parent_branch_cas_rejection(error: Exception) -> bool:
    """#437レビュー対応: `error`が実際のnon-fast-forward（CAS）拒否によるpush
    失敗かどうかを判定する。認証エラー・ネットワーク障害・ブランチ保護拒否等の
    他の失敗要因まで陳腐化としてカウント・エスカレーションしてしまうと、一時
    障害が解消してもエスカレーション済みの子Issueが自己修復できなくなるため、
    ここで厳密に絞り込む。"""
    if not isinstance(error, subprocess.CalledProcessError):
        return False
    stderr = error.stderr
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    text = stderr or ""
    return any(marker in text for marker in _CAS_REJECTION_MARKERS)


def clear_parent_branch_stale_marker(ctx: IntegrationContext) -> None:
    """#437: `_PARENT_BRANCH_STALE_LABEL`マーカーを親Issueから除去する。

    #437レビュー対応: このマーカーは「サイクルが実際にCAS拒否で終わったか」
    だけを追う必要があるため、クリア自体は`IntegrationPipeline.execute`
    （`orchestune/integrator.py`）から、パイプラインがどのステップで終わった
    かに関わらず一律に呼ばれる。当初`AutoMergeChildIntegrationStep`内の
    push成功時／non-CAS失敗時にのみクリアしていたが、`SetupWorktreeStep`・
    `MergeAndTestStep`・`PushTempBranchStep`等、このステップに到達する前に
    サイクルが終わるケースを見落としており、直前のCAS拒否のマーカーが古いまま
    残ってしまっていた（レビュー指摘）。CAS拒否を確認したサイクルだけは
    `ctx.parent_branch_cas_rejected_this_cycle`を立てることで、このクリア処理
    をスキップし、マーカーの管理を`_handle_parent_branch_staleness`自身に
    委ねる。

    #437レビュー対応（既知の限度）: この除去はラベルの単純な上書きであり、
    GitHub側にCAS（compare-and-swap）機構が無いため、他ランナーが同時に
    マーカーを新規付与した直後にここが実行されると、その新しいイベントを
    消してしまう可能性が理論上ある。分散ロックを避ける#437自身の設計方針
    （footprintの事前検証により競合率が低い前提で悲観ロックより楽観的並行
    制御を選ぶ）と同じ理由で、ここでも追加のロック機構は導入しない。
    cross-runner競合そのものは、推奨される`concurrency`グループ設定
    （#436, docs/ja/setup.md#6）により実運用上は発生しない前提であり、この
    残存リスクはその設定を行わない場合にのみ顕在化する。

    #437レビュー対応: `remove_label`が一時的なAPI障害で失敗した場合、単に
    警告を出すだけで古いマーカーを残置すると、後で発生する無関係なCAS拒否が
    誤って「2サイクル連続」と判定され誤エスカレーションしうる（読み取り側の
    レース＝上記の既知の限度とは異なり、これは書き込みの単純な失敗であり、
    リトライで解消できる）。少数回・短い間隔でリトライする。
    """
    last_error: Exception | None = None
    for attempt in range(_CLEAR_STALE_MARKER_ATTEMPTS):
        try:
            ctx.forge.remove_label(
                ctx.config.parent_issue_number, _PARENT_BRANCH_STALE_LABEL
            )
            return
        except Exception as label_error:  # noqa: BLE001 - boundary: retain the last failure and report stale-marker cleanup errors
            last_error = label_error
            if attempt + 1 < _CLEAR_STALE_MARKER_ATTEMPTS:
                time.sleep(0.05 * (attempt + 1))
    print(
        "Warning: Failed to clear parent-branch-stale label on parent issue "
        f"#{ctx.config.parent_issue_number} after {_CLEAR_STALE_MARKER_ATTEMPTS} "
        f"attempts: {last_error}",
        file=sys.stderr,
    )


class AutoMergeChildIntegrationStep(IntegrationComponent):
    """non-force pushで子統合を親へ確定し、最終mainマージは人に委ねる。"""

    def execute(self, ctx: IntegrationContext) -> IntegrationReport:
        if not ctx.config.apply:
            return {"status": IntegrationStatus.SUCCESS}
        if ctx.failed_tasks or not ctx.merged_tasks:
            return {"status": ctx.status}
        gate_blocked = self._evaluate_child_review_gate(ctx)
        if gate_blocked is not None:
            return gate_blocked
        semantic_error = validate_finalization_context(ctx)
        if semantic_error is not None:
            if (
                getattr(ctx.config, "stale_read_gate", "advisory") == "required"
                and ctx.read_gate_error
                and semantic_error == ctx.read_gate_error
            ):
                return self.handle_read_gate_block(ctx, semantic_error)
            return {
                "status": IntegrationStatus.REVIEW_GATE_BLOCKED,
                "error": semantic_error,
                "auto_merged": False,
            }
        failure = self._update_parent_branch(ctx)
        if failure is not None:
            return failure
        finalized_task_ids = self._finalize_merged_child_tasks(ctx)
        cleanup_attempt_fix_outputs(ctx)
        self._delete_temp_branch(ctx)
        newly_included = _mark_tasks_included(ctx, finalized_task_ids)
        ctx.newly_included = newly_included
        return {
            "status": IntegrationStatus.SUCCESS,
            "auto_merged": ctx.integration_pr_number is not None,
            "closed_issues": self._close_merged_child_issues(ctx, finalized_task_ids),
            "newly_included": newly_included,
        }

    def _evaluate_child_review_gate(
        self, ctx: IntegrationContext
    ) -> IntegrationReport | None:
        if ctx.config.child_review_gate == "off":
            print(
                "Warning: child_review_gate is off; skipping child review evidence verification",
                file=sys.stderr,
            )
            return None

        decision = _decide_child_review_gate(ctx)
        if decision.passed:
            return None

        self.handle_review_gate_block(ctx, decision)
        return project_child_review_gate_report(ctx, decision)

    def _build_child_review_gate_inputs(
        self, ctx: IntegrationContext
    ) -> tuple[list[ChildReviewGateInput], list[ChildReviewGateFailure]]:
        return _build_child_review_gate_inputs(ctx)

    def _restore_blocked_label(
        self,
        ctx: IntegrationContext,
        parent_issue_number: int,
        current_labels: tuple[str, ...],
    ) -> None:
        if StatusLabel.BLOCKED_HUMAN_REVIEW not in current_labels:
            try:
                transition_status_label(
                    ctx.forge,
                    parent_issue_number,
                    StatusLabel.BLOCKED_HUMAN_REVIEW,
                    (
                        label
                        for label in REMOVABLE_STATUS_LABELS
                        if label in current_labels
                    ),
                )
            except Exception as error:  # noqa: BLE001 - boundary: report label restoration failure for operator recovery
                print(
                    f"Warning: Failed to restore status:blocked-human-review on parent issue #{parent_issue_number}: {error} "
                    f"(manual action: verify status:blocked-human-review label on issue #{parent_issue_number})",
                    file=sys.stderr,
                )

    def handle_review_gate_block(
        self, ctx: IntegrationContext, decision: ChildReviewGateDecision
    ) -> None:
        parent_issue_number = ctx.config.parent_issue_number
        has_matching_comment = False
        try:
            parent_comments = ctx.forge.list_comments(parent_issue_number)
            has_matching_comment = has_matching_review_gate_comment(
                parent_comments, decision.digest
            )
        except Exception as error:  # noqa: BLE001 - boundary: report review-gate side-effect failures without marking work complete
            print(
                f"Warning: Failed to list comments on parent issue #{parent_issue_number} "
                f"while checking review gate idempotency: {error}",
                file=sys.stderr,
            )

        current_labels: tuple[str, ...] = ()
        try:
            current_labels = ctx.forge.get_issue_labels(parent_issue_number)
        except Exception as error:  # noqa: BLE001 - boundary: report review-gate side-effect failures without marking work complete
            print(
                f"Warning: Failed to get labels for parent issue #{parent_issue_number}: {error}",
                file=sys.stderr,
            )

        if has_matching_comment:
            self._restore_blocked_label(ctx, parent_issue_number, current_labels)
            return

        comment = format_child_review_gate_escalation_comment(
            decision.failures, decision.digest
        )
        try:
            apply_human_review_escalation(
                parent_issue_number,
                current_status_labels=current_labels,
                comment=comment,
                forge=ctx.forge,
            )
        except Exception as error:  # noqa: BLE001 - boundary: report review-gate side-effect failures without marking work complete
            print(
                f"Warning: Failed to escalate parent issue #{parent_issue_number} "
                f"to status:blocked-human-review: {error} "
                f"(manual action: inspect parent issue #{parent_issue_number} and add status:blocked-human-review if needed)",
                file=sys.stderr,
            )

    def _update_parent_branch(
        self, ctx: IntegrationContext
    ) -> IntegrationReport | None:
        if ctx.integration_pr_number is None:
            return (
                None if self._verify_already_integrated(ctx) else {"status": ctx.status}
            )
        try:
            read_error = validate_read_finalization(ctx)
            if read_error:
                return self.handle_read_gate_block(ctx, read_error)
            claimed = publish_parent_under_claim(ctx)
            if claimed.handled:
                if claimed.pushed:
                    return None
                if (
                    getattr(ctx.config, "stale_read_gate", "advisory") == "required"
                    and ctx.read_gate_error
                    and claimed.detail == ctx.read_gate_error
                ):
                    return self.handle_read_gate_block(ctx, ctx.read_gate_error)
                return {
                    "status": IntegrationStatus.PARENT_BRANCH_ADVANCED,
                    "error": claimed.detail,
                    "auto_merged": False,
                }
            base_branch = ctx.base_branch.removeprefix("origin/")
            run_git(
                ["push", "origin", f"HEAD:refs/heads/{base_branch}"],
                cwd=ctx.repository_root,
                check=True,
            )
            return None
        except (subprocess.CalledProcessError, OSError) as error:
            print(
                f"Warning: Failed to update parent branch for integration PR #{ctx.integration_pr_number}: {error} "
                f"(will retry next cycle; if diverged, inspect PR #{ctx.integration_pr_number} and rebase)",
                file=sys.stderr,
            )
            self._comment_on_merge_failure(ctx, error)
            if _is_parent_branch_cas_rejection(error):
                ctx.parent_branch_cas_rejected_this_cycle = True
                self._handle_parent_branch_staleness(ctx, error)
            return {
                "status": IntegrationStatus.PARENT_BRANCH_ADVANCED,
                "error": str(error),
                "auto_merged": False,
            }

    def handle_read_gate_block(
        self, ctx: IntegrationContext, error: str
    ) -> IntegrationReport:
        failures = (
            ChildReviewGateFailure(
                issue_number=None, reason=f"stale_read_gate: {error}"
            ),
        )
        decision = ChildReviewGateDecision(
            False, failures, compute_review_gate_digest(failures)
        )
        self.handle_review_gate_block(ctx, decision)
        return {
            "status": IntegrationStatus.REVIEW_GATE_BLOCKED,
            "error": error,
            "auto_merged": False,
        }

    def _finalize_single_child_task(
        self, ctx: IntegrationContext, task: Task, proof: TaskIntegrationProof
    ) -> bool:
        if not ensure_integration_receipt(
            ctx.forge,
            proof,
            ctx.base_branch,
            integration_pr_number=ctx.integration_pr_number,
            notice_base_branch=ctx.base_branch.removeprefix("origin/"),
        ):
            print(
                f"Warning: Failed to persist integration receipt for #{proof.issue_number}",
                file=sys.stderr,
            )
            return False
        receipt = ctx.task_merge_receipts.get(task.issue_number, proof.merge_receipt)
        if not receipt.allows(BranchCapability.DELETE):
            return True
        result = delete_remote_branch_if_matches(
            ctx.repository_root, receipt.branch_name, receipt.fetched_commit_oid
        )
        if result in {
            ConditionalBranchDeletionResult.DELETED,
            ConditionalBranchDeletionResult.ALREADY_ABSENT,
        }:
            return True
        print(
            "Warning: Deferred child finalization for "
            f"#{proof.issue_number}; branch deletion result={result}",
            file=sys.stderr,
        )
        if result is ConditionalBranchDeletionResult.DENIED:
            handle_denied_deletion(
                ctx.forge,
                proof,
                ctx.base_branch,
                ctx.config.integration_run_id,
                ctx.config.parent_issue_number,
            )
        return False

    def _finalize_merged_child_tasks(self, ctx: IntegrationContext) -> set[str]:
        """Finalize children after persisting proof and applying deletion policy."""
        finalized: set[str] = set()
        tasks_by_subtask = {
            task.subtask_id: task for task in ctx.active_done_tasks if task.subtask_id
        }
        for subtask_id in ctx.merged_tasks:
            task = tasks_by_subtask.get(subtask_id)
            if task is None:
                continue
            proof = ctx.merged_task_proofs.get(task.issue_number)
            if proof is None:
                continue
            if self._finalize_single_child_task(ctx, task, proof):
                finalized.add(subtask_id)
        return finalized

    @staticmethod
    def _delete_temp_branch(ctx: IntegrationContext) -> None:
        _delete_remote_temp_branch(ctx)

    def _verify_already_integrated(self, ctx: IntegrationContext) -> bool:
        """`ctx.merged_tasks`の全ブランチが実際に`base_branch`へ含まれている
        ことを確認できた場合のみ`True`を返す（1件でも未検証ならfail closed）。"""
        base_branch_name = ctx.base_branch.removeprefix("origin/")
        task_by_subtask_id = {
            task.subtask_id: task for task in ctx.active_done_tasks if task.subtask_id
        }
        for subtask_id in ctx.merged_tasks:
            task = task_by_subtask_id.get(subtask_id)
            if task is None:
                return False
            receipt = ctx.task_merge_receipts.get(task.issue_number)
            if receipt is None or not receipt.allows(BranchCapability.VERIFY_MERGED):
                return False
            try:
                if not ctx.forge.is_merge_commit_reachable_from(
                    receipt.fetched_commit_oid, base_branch_name
                ):
                    return False
            except Exception as error:  # noqa: BLE001 - boundary: report verification failure instead of accepting unverified integration
                print(
                    "Warning: Failed to verify whether fetched commit "
                    f"{receipt.fetched_commit_oid} was already integrated into "
                    f"{base_branch_name}: {error}",
                    file=sys.stderr,
                )
                return False
        return True

    def _comment_on_merge_failure(
        self, ctx: IntegrationContext, error: Exception
    ) -> None:
        task_by_subtask_id = {
            task.subtask_id: task for task in ctx.active_done_tasks if task.subtask_id
        }
        for subtask_id in ctx.merged_tasks:
            task = task_by_subtask_id.get(subtask_id)
            if task is None:
                continue
            try:
                ctx.forge.add_comment(
                    task.issue_number,
                    (
                        "Integratorによる統合PR "
                        f"#{ctx.integration_pr_number} の親ブランチ更新に失敗しました"
                        f"（{error}）。次回のディスパッチサイクルで自動的に"
                        "再試行されます。ブランチ保護や権限設定に起因する場合は、"
                        "人間による確認が必要です。"
                    ),
                )
            except Exception as comment_error:  # noqa: BLE001 - boundary: report a failed diagnostic comment without masking merge failure
                print(
                    "Warning: Failed to comment on merge failure for issue "
                    f"#{task.issue_number}: {comment_error}",
                    file=sys.stderr,
                )

    def _handle_parent_branch_staleness(
        self, ctx: IntegrationContext, error: Exception
    ) -> None:
        """#437: 個々の子Issueへのコメントに加え、親Issue側にも陳腐化イベントを
        記録する。子Issueを1件ずつ追わなくても、親Issueだけを見れば衝突が発生
        した事実を事後に説明できるようにするため。実際にnon-fast-forward
        （CAS拒否）と判定できた場合のみ呼び出される。

        直前サイクルでも同じ陳腐化が起きていたか（＝2サイクル連続）を、
        `_PARENT_BRANCH_STALE_LABEL`マーカーラベルの有無で判定する。#437
        レビュー対応: ローカルのstate fileへ回数を永続化する設計だと、GitHub
        Actionsのスケジュール実行ではジョブごとに新しいランナーを使うため
        サイクルをまたいでファイルが残らず、判定が機能しない。GitHub上の
        ラベルという、ランナーをまたいでも失われない場所に状態を置くことで
        この問題を回避する。2サイクル連続で検知した場合のみ、対象の子Issueを
        `status:blocked-human-review`へエスカレーションする。"""
        self._record_parent_branch_staleness(ctx, error)

        already_stale = self._parent_is_already_stale(ctx)
        if already_stale is None:
            return

        if not already_stale:
            self._mark_parent_branch_stale(ctx)
            return

        # 2サイクル連続で陳腐化 → 設定/運用構成の異常の可能性が高いため、
        # 対象の子Issueをエスカレーションする。
        # #437レビュー対応: マーカーのクリアは、対象の子Issueすべてのエスカレー
        # ションが成功した後にのみ行う。先にクリアしてしまうと、一時的な
        # GitHub API障害等で一部のエスカレーションが失敗した場合、その子Issue
        # は統合対象に残ったままなのにマーカーだけが消え、次のCAS拒否が誤って
        # 「1回目」として扱われて再エスカレーションまでさらに2サイクル分
        # 遅延してしまう。
        task_by_subtask_id = {
            task.subtask_id: task for task in ctx.active_done_tasks if task.subtask_id
        }
        all_escalations_succeeded = True
        for subtask_id in ctx.merged_tasks:
            task = task_by_subtask_id.get(subtask_id)
            if task is None:
                continue
            try:
                apply_human_review_escalation(
                    task.issue_number,
                    task.status_labels,
                    (
                        "親ブランチの陳腐化（CAS拒否）が2サイクル連続で"
                        "発生したため、`status:blocked-human-review`へ"
                        "エスカレーションしました。設定または運用構成の異常"
                        "（例: 意図しない第三者による親ブランチへの書き込み）の"
                        "可能性があるため、人間による確認が必要です。"
                    ),
                    forge=ctx.forge,
                )
            except Exception as escalation_error:  # noqa: BLE001 - boundary: preserve the stale-parent hold if escalation cannot be confirmed
                all_escalations_succeeded = False
                print(
                    "Warning: Failed to escalate issue "
                    f"#{task.issue_number} to status:blocked-human-review: "
                    f"{escalation_error}",
                    file=sys.stderr,
                )

        if all_escalations_succeeded:
            clear_parent_branch_stale_marker(ctx)

    @staticmethod
    def _record_parent_branch_staleness(
        ctx: IntegrationContext, error: Exception
    ) -> None:
        parent_issue_number = ctx.config.parent_issue_number
        try:
            ctx.forge.add_comment(
                parent_issue_number,
                (
                    "⚠️ 親ブランチの陳腐化を検知しました（CAS拒否）\n\n"
                    f"統合PR #{ctx.integration_pr_number} による `{ctx.base_branch.removeprefix('origin/')}` への更新が、"
                    f"第三者による先行pushのためnon-fast-forwardで拒否されました（{error}）。親ブランチへの部分マージは残っていません。次回のディスパッチサイクルで自動的に再試行されます。"
                ),
            )
        except Exception as comment_error:  # noqa: BLE001 - boundary: report failed stale-parent notice delivery
            print(
                f"Warning: Failed to comment on merge failure for parent issue #{ctx.config.parent_issue_number}: {comment_error}",
                file=sys.stderr,
            )

    @staticmethod
    def _parent_is_already_stale(ctx: IntegrationContext) -> bool | None:
        parent_issue_number = ctx.config.parent_issue_number
        try:
            return _PARENT_BRANCH_STALE_LABEL in ctx.forge.get_issue_labels(
                parent_issue_number
            )
        except Exception as label_error:  # noqa: BLE001 - boundary: treat failed status lookup as unknown, not as a current branch
            print(
                f"Warning: Failed to read labels for parent issue #{ctx.config.parent_issue_number}: {label_error}",
                file=sys.stderr,
            )
            return None

    @staticmethod
    def _mark_parent_branch_stale(ctx: IntegrationContext) -> None:
        parent_issue_number = ctx.config.parent_issue_number
        try:
            ctx.forge.ensure_labels((_PARENT_BRANCH_STALE_LABEL_SPEC,))
        except Exception as error:  # noqa: BLE001 - boundary: report each status or notice write failure for recovery
            print(
                f"Warning: Failed to ensure parent-branch-stale label exists: {error}",
                file=sys.stderr,
            )
        try:
            ctx.forge.add_label(parent_issue_number, _PARENT_BRANCH_STALE_LABEL)
        except Exception as error:  # noqa: BLE001 - boundary: report each status or notice write failure for recovery
            print(
                f"Warning: Failed to mark parent issue #{ctx.config.parent_issue_number} as parent-branch-stale: {error} "
                f"(will retry next cycle; inspect parent issue #{ctx.config.parent_issue_number} on GitHub)",
                file=sys.stderr,
            )

    def _close_merged_child_issues(
        self, ctx: IntegrationContext, subtask_ids: set[str] | None = None
    ) -> list[int]:
        closed_issues: list[int] = []
        task_by_subtask_id = {
            task.subtask_id: task for task in ctx.active_done_tasks if task.subtask_id
        }
        base_branch = ctx.base_branch.removeprefix("origin/")
        for subtask_id in ctx.merged_tasks:
            if subtask_ids is not None and subtask_id not in subtask_ids:
                continue
            task = task_by_subtask_id.get(subtask_id)
            if task is None:
                continue

            delivery, comment = resolve_merged_close_delivery(
                ctx.forge, task.issue_number, ctx.integration_pr_number, base_branch
            )
            if not delivery.can_close:
                print(
                    f"Warning: Deferred closing issue #{task.issue_number}: "
                    f"notice delivery deferred ({delivery.value})",
                    file=sys.stderr,
                )
                continue

            try:
                ctx.forge.close_issue(task.issue_number, "completed", comment=comment)
                closed_issues.append(task.issue_number)
            except Exception as error:  # noqa: BLE001 - boundary: report child close failure while retaining integration evidence
                print(
                    f"Warning: Failed to close issue #{task.issue_number} after auto-merge: {error} "
                    f"(will retry next cycle or close issue #{task.issue_number} manually)",
                    file=sys.stderr,
                )
        return closed_issues


__all__ = [
    "AutoMergeChildIntegrationStep",
    "EnsureIntegrationPrStep",
    "LabelIncludedStep",
    "MergeAndTestStep",
    "PrepareTasksStep",
    "PushTempBranchStep",
    "RetryChildIssueCloseStep",
    "SemanticReviewStep",
    "SetupWorktreeStep",
]
