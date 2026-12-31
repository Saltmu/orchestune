"""Auto-merge integration step and parent-branch stale marker management."""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Collection

from orchestune.forge import REQUIRED_LABELS
from orchestune.infra.git_cli import (
    ConditionalBranchDeletionResult,
    delete_remote_branch_if_matches,
    run_git,
)
from orchestune.integrator.attempt import (
    cleanup_attempt_fix_outputs,
    publish_parent_under_claim,
    validate_finalization_context,
)
from orchestune.integrator.attempt import (
    mark_tasks_included as _mark_tasks_included,
)
from orchestune.integrator.finalization import (
    IssueCommentCache,
    ensure_integration_receipt,
    get_cycle_comment_cache,
    resolve_merged_close_delivery,
)
from orchestune.integrator.finalization_retry import handle_denied_deletion
from orchestune.integrator.merge_policy import (
    PARENT_BRANCH_STALE_LABEL as _PARENT_BRANCH_STALE_LABEL,
)
from orchestune.integrator.merge_policy import (
    AutoMergePrecheckOutcome,
    ParentBranchStalenessAction,
    decide_parent_branch_staleness_action,
    evaluate_automerge_preconditions,
    should_clear_parent_branch_stale_marker,
    should_escalate_stale_read_gate,
    should_finalize_child_from_deletion_result,
    should_notify_denied_child_deletion,
    should_skip_child_review_gate,
)
from orchestune.integrator.merge_policy import (
    is_parent_branch_cas_rejection as _is_parent_branch_cas_rejection,
)
from orchestune.integrator.proofs import TaskIntegrationProof, TaskMergeReceipt
from orchestune.integrator.read_gate import validate_read_finalization
from orchestune.integrator.remote_ci_gate import _delete_remote_temp_branch
from orchestune.integrator.review_gate import (
    ChildReviewGateDecision,
    ChildReviewGateFailure,
    ChildReviewGateInput,
    compute_review_gate_digest,
    fetch_child_review_gate_outcome,
    format_child_review_gate_escalation_comment,
    has_matching_review_gate_comment,
)
from orchestune.integrator.step_preflight import (
    CyclePreparationState as _CyclePreparationState,
)
from orchestune.integrator.step_preflight import (
    batch_delete_remote_branches_if_match as _batch_delete_remote_branches_if_match,
)
from orchestune.integrator.step_preflight import (
    build_child_review_gate_inputs as _build_child_review_gate_inputs,
)
from orchestune.integrator.step_preflight import (
    close_merged_child_issues as _close_merged_child_issues_impl,
)
from orchestune.integrator.step_preflight import (
    comment_on_merge_failure as _comment_on_merge_failure_impl,
)
from orchestune.integrator.step_preflight import (
    decide_child_review_gate_for_ctx as _decide_child_review_gate_impl,
)
from orchestune.integrator.step_preflight import (
    record_parent_branch_staleness as _record_parent_branch_staleness_impl,
)
from orchestune.integrator.step_preflight import (
    verify_already_integrated as _verify_already_integrated_impl,
)
from orchestune.integrator.types import (
    IntegrationComponent,
    IntegrationContext,
    IntegrationReport,
    IntegrationStatus,
    project_child_review_gate_report,
)
from orchestune.labels import StatusLabel
from orchestune.ledger.escalation import (
    REMOVABLE_STATUS_LABELS,
    apply_human_review_escalation,
)
from orchestune.ledger.status_labels import transition_status_label
from orchestune.models import Task
from orchestune.task_branch_resolution import BranchCapability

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


def clear_parent_branch_stale_marker(
    ctx: IntegrationContext,
    *,
    known_parent_labels: Collection[str] | None = None,
) -> None:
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
    if not should_clear_parent_branch_stale_marker(known_parent_labels):
        return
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

    def __init__(self, *, cycle_state: _CyclePreparationState | None = None) -> None:
        self._cycle_state = cycle_state

    def execute(self, ctx: IntegrationContext) -> IntegrationReport:
        precheck = evaluate_automerge_preconditions(
            apply=ctx.config.apply,
            has_failed_tasks=bool(ctx.failed_tasks),
            has_merged_tasks=bool(ctx.merged_tasks),
        )
        if precheck is AutoMergePrecheckOutcome.DRY_RUN_SUCCESS:
            return {"status": IntegrationStatus.SUCCESS}
        if precheck is AutoMergePrecheckOutcome.PRESERVE_STATUS:
            return {"status": ctx.status}
        gate_blocked = self._evaluate_child_review_gate(ctx)
        if gate_blocked is not None:
            return gate_blocked
        semantic_error = validate_finalization_context(ctx)
        if semantic_error is not None:
            if should_escalate_stale_read_gate(
                getattr(ctx.config, "stale_read_gate", "advisory"),
                ctx.read_gate_error,
                semantic_error,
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
        if should_skip_child_review_gate(ctx.config.child_review_gate):
            print(
                "Warning: child_review_gate is off; skipping child review evidence verification",
                file=sys.stderr,
            )
            return None

        decision = _decide_child_review_gate_impl(
            ctx, fetch_outcome=fetch_child_review_gate_outcome
        )
        if decision.passed:
            return None

        self.handle_review_gate_block(ctx, decision)
        return project_child_review_gate_report(ctx, decision)

    def _build_child_review_gate_inputs(
        self, ctx: IntegrationContext
    ) -> tuple[list[ChildReviewGateInput], list[ChildReviewGateFailure]]:
        return _build_child_review_gate_inputs(
            ctx, fetch_outcome=fetch_child_review_gate_outcome
        )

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
            if self._cycle_state is not None:
                self._cycle_state.observed_parent_labels = current_labels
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

    @staticmethod
    def _publish_parent_with_order_gate(ctx: IntegrationContext):
        return publish_parent_under_claim(
            ctx,
            order_plan=getattr(ctx, "order_plan", None),
            load_current_generation=getattr(ctx, "load_current_generation", None),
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
            claimed = self._publish_parent_with_order_gate(ctx)
            if claimed.handled:
                if claimed.pushed:
                    return None
                if should_escalate_stale_read_gate(
                    getattr(ctx.config, "stale_read_gate", "advisory"),
                    ctx.read_gate_error,
                    claimed.detail,
                ):
                    assert ctx.read_gate_error is not None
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

    @staticmethod
    def _handle_branch_deletion_outcome(
        ctx: IntegrationContext,
        proof: TaskIntegrationProof,
        result: ConditionalBranchDeletionResult,
    ) -> bool:
        if should_finalize_child_from_deletion_result(result):
            return True
        print(
            "Warning: Deferred child finalization for "
            f"#{proof.issue_number}; branch deletion result={result}",
            file=sys.stderr,
        )
        if should_notify_denied_child_deletion(result):
            handle_denied_deletion(
                ctx.forge,
                proof,
                ctx.base_branch,
                ctx.config.integration_run_id,
                ctx.config.parent_issue_number,
            )
        return False

    @staticmethod
    def _collect_child_deletions(
        ctx: IntegrationContext,
    ) -> tuple[set[str], list[tuple[Task, TaskIntegrationProof, TaskMergeReceipt]]]:
        finalized: set[str] = set()
        deletions: list[tuple[Task, TaskIntegrationProof, TaskMergeReceipt]] = []
        tasks_by_subtask = {
            task.subtask_id: task for task in ctx.active_done_tasks if task.subtask_id
        }
        comment_cache: IssueCommentCache | None = None
        for subtask_id in ctx.merged_tasks:
            task = tasks_by_subtask.get(subtask_id)
            proof = (
                None if task is None else ctx.merged_task_proofs.get(task.issue_number)
            )
            if task is None or proof is None:
                continue
            if comment_cache is None:
                comment_cache = get_cycle_comment_cache(ctx)
            if not ensure_integration_receipt(
                ctx.forge,
                proof,
                ctx.base_branch,
                integration_pr_number=ctx.integration_pr_number,
                notice_base_branch=ctx.base_branch.removeprefix("origin/"),
                comment_cache=comment_cache,
            ):
                print(
                    f"Warning: Failed to persist integration receipt for #{proof.issue_number}",
                    file=sys.stderr,
                )
                continue
            receipt = ctx.task_merge_receipts.get(
                task.issue_number, proof.merge_receipt
            )
            if not receipt.allows(BranchCapability.DELETE):
                finalized.add(subtask_id)
            else:
                deletions.append((task, proof, receipt))
        return finalized, deletions

    def _finalize_merged_child_tasks(self, ctx: IntegrationContext) -> set[str]:
        """Finalize children after persisting proof and applying deletion policy."""
        finalized, deletions = self._collect_child_deletions(ctx)
        if len(deletions) == 1:
            task, proof, receipt = deletions[0]
            result = delete_remote_branch_if_matches(
                ctx.repository_root, receipt.branch_name, receipt.fetched_commit_oid
            )
            if self._handle_branch_deletion_outcome(ctx, proof, result):
                finalized.add(task.subtask_id)
        elif len(deletions) >= 2:
            batch_results = _batch_delete_remote_branches_if_match(
                ctx.repository_root,
                [(r.branch_name, r.fetched_commit_oid) for _, _, r in deletions],
            )
            for task, proof, receipt in deletions:
                result = batch_results.get(
                    receipt.branch_name, ConditionalBranchDeletionResult.FAILED
                )
                if self._handle_branch_deletion_outcome(ctx, proof, result):
                    finalized.add(task.subtask_id)
        return finalized

    @staticmethod
    def _delete_temp_branch(ctx: IntegrationContext) -> None:
        _delete_remote_temp_branch(ctx)

    def _verify_already_integrated(self, ctx: IntegrationContext) -> bool:
        return _verify_already_integrated_impl(ctx)

    def _comment_on_merge_failure(
        self, ctx: IntegrationContext, error: Exception
    ) -> None:
        _comment_on_merge_failure_impl(ctx, error)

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

        already_stale = self._parent_is_already_stale(
            ctx, cycle_state=self._cycle_state
        )
        action = decide_parent_branch_staleness_action(already_stale)
        if action is ParentBranchStalenessAction.UNKNOWN:
            return

        if action is ParentBranchStalenessAction.MARK_STALE:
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
        _record_parent_branch_staleness_impl(ctx, error)

    @staticmethod
    def _parent_is_already_stale(
        ctx: IntegrationContext,
        *,
        cycle_state: _CyclePreparationState | None = None,
    ) -> bool | None:
        parent_issue_number = ctx.config.parent_issue_number
        try:
            labels = ctx.forge.get_issue_labels(parent_issue_number)
            if cycle_state is not None:
                cycle_state.observed_parent_labels = labels
            return _PARENT_BRANCH_STALE_LABEL in labels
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
        return _close_merged_child_issues_impl(
            ctx, resolve_merged_close_delivery, subtask_ids
        )


__all__ = [
    "AutoMergeChildIntegrationStep",
    "clear_parent_branch_stale_marker",
]
