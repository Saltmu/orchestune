"""子統合の確定: `LabelIncludedStep` / `AutoMergeChildIntegrationStep` /
`RetryChildIssueCloseStep`。

#170: `parent_issue_number`指定時のみ、統合PRを自動マージし対象の子Issueを
自動クローズする。最終マージ（親ブランチ→main）は引き続き人間が行うため、
`parent_issue_number`未指定（base_branch=main）時は一切自動マージ・クローズを
行わない。
"""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import ANY, patch

import pytest

from orchestune.infra.git_cli import ConditionalBranchDeletionResult
from orchestune.integrator import (
    AutoMergeChildIntegrationStep,
    IntegrationContext,
    IntegrationStatus,
    Integrator,
    IntegratorConfig,
)
from orchestune.integrator.steps import (
    _is_parent_branch_cas_rejection,
    clear_parent_branch_stale_marker,
)
from orchestune.models import Task
from orchestune.pr_link_notice import (
    KIND_MERGED,
    notice_marker,
    render_merged_notice,
)
from tests.conftest import IntegratorEnv, make_done_issue

pytestmark = pytest.mark.integration

_CLOSE_CHILD_ISSUES = (
    "orchestune.integrator.AutoMergeChildIntegrationStep._close_merged_child_issues"
)


class _SimulatedProcessCrash(Exception):
    """#209: プロセス強制終了を模すための、他の例外型と衝突しない専用の例外。"""


def _child_config(**overrides: Any) -> IntegratorConfig:
    values: dict[str, Any] = {
        "apply": True,
        "parent_issue_number": 100,
        "integration_run_id": "test-run",
        "child_review_gate": "off",
        "semantic_review_mode": "off",
    }
    values.update(overrides)
    return IntegratorConfig(**values)


class TestIsParentBranchCasRejection:
    """#437レビュー対応: non-fast-forward拒否と、認証・ネットワーク等の
    他のpush失敗要因とを区別する判定ロジック。"""

    def test_true_for_non_fast_forward_stderr(self):
        error = subprocess.CalledProcessError(
            1, ["git", "push"], stderr="! [rejected] (non-fast-forward)"
        )
        assert _is_parent_branch_cas_rejection(error) is True

    def test_true_for_fetch_first_stderr(self):
        error = subprocess.CalledProcessError(
            1, ["git", "push"], stderr="! [rejected] (fetch first)"
        )
        assert _is_parent_branch_cas_rejection(error) is True

    def test_false_for_authentication_failure(self):
        error = subprocess.CalledProcessError(
            1, ["git", "push"], stderr="fatal: Authentication failed"
        )
        assert _is_parent_branch_cas_rejection(error) is False

    def test_false_for_os_error(self):
        assert _is_parent_branch_cas_rejection(OSError("network unreachable")) is False

    def test_false_for_missing_stderr(self):
        error = subprocess.CalledProcessError(1, ["git", "push"], stderr=None)
        assert _is_parent_branch_cas_rejection(error) is False

    def test_true_for_bytes_stderr(self):
        error = subprocess.CalledProcessError(
            1, ["git", "push"], stderr=b"! [rejected] (non-fast-forward)"
        )
        assert _is_parent_branch_cas_rejection(error) is True


class TestClearParentBranchStaleMarkerRetries:
    """#437レビュー対応: `remove_label`が一時的なAPI障害で失敗した場合、
    古いマーカーを残置すると、後で発生する無関係なCAS拒否を誤って
    「2サイクル連続」と誤判定させてしまう。少数回リトライして解消する。"""

    def _ctx(self, forge) -> IntegrationContext:
        config = IntegratorConfig(apply=True, parent_issue_number=100, forge=forge)
        return IntegrationContext(
            config=config,
            repository_root=Path("."),
            original_root=Path("."),
            base_branch="origin/parent/issue-100",
            temp_branch="temp-branch",
        )

    def test_succeeds_after_transient_failures(self, fake_forge):
        fake_forge.remove_label.side_effect = [
            RuntimeError("API rate limited"),
            RuntimeError("API rate limited"),
            None,
        ]

        clear_parent_branch_stale_marker(self._ctx(fake_forge))

        assert fake_forge.remove_label.call_count == 3

    def test_gives_up_after_exhausting_attempts(self, fake_forge):
        fake_forge.remove_label.side_effect = RuntimeError("API rate limited")

        clear_parent_branch_stale_marker(self._ctx(fake_forge))

        assert fake_forge.remove_label.call_count == 3


class TestLabelIncludedStep:
    def test_marks_merged_issues_as_integration_included(
        self, integrator_env: IntegratorEnv
    ):
        # #139: 統合ブランチへのpush・統合PR確保が成功した時点で、対象Issueに
        # `integration:included`を記帳する。`status:done`自体は変更しない
        # （依存解決・外部ロック等の他サブシステムが引き続き参照するため）。
        issue_a = make_done_issue(1, subtask_id="task-1")
        issue_b = make_done_issue(2, subtask_id="task-2", depends_on=("task-1",))
        integrator_env.set_done_issues(issue_a, issue_b, done=[issue_b, issue_a])

        res = Integrator(_child_config()).run()

        assert res["status"] == "success"
        assert res["newly_included"] == ["task-1", "task-2"]
        integrator_env.add_label.assert_any_call(1, "integration:included")
        integrator_env.add_label.assert_any_call(2, "integration:included")
        assert integrator_env.add_label.call_count == 2

    def test_label_is_added_before_close_is_attempted(
        self, integrator_env: IntegratorEnv
    ):
        # #209: `integration:included`の付与がクローズ試行より前に完了して
        # いることを、実際の呼び出し順序で直接検証する。
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))

        call_order: list[str] = []
        integrator_env.add_label.side_effect = lambda *a, **k: call_order.append(
            "add_label"
        )
        integrator_env.close_issue.side_effect = lambda *a, **k: call_order.append(
            "close_issue"
        )

        res = Integrator(_child_config()).run()

        assert res["status"] == "success"
        assert call_order == ["add_label", "close_issue"]

    def test_label_granted_even_if_close_step_crashes(
        self, integrator_env: IntegratorEnv
    ):
        # #209: マージ成功直後にクローズ処理全体が未捕捉例外で中断しても
        # （プロセス強制終了を模す）、integration:includedのラベル付与だけは
        # 既に完了していなければならない。そうでなければ、子ブランチは既に
        # base_branchへ取り込み済みなのに信頼できる回復シグナルが無いまま
        # 次サイクルの統合PR作成が差分無しで失敗し、当該子Issueが永久に
        # クローズされないライブロックに陥る。
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))

        # `except RuntimeError`（統合ブランチのロック競合用）と衝突しない
        # 独自の例外型で、それ以外のあらゆる箇所で捕捉されないことを保証する。
        with patch(_CLOSE_CHILD_ISSUES, side_effect=_SimulatedProcessCrash("crash")):
            with pytest.raises(_SimulatedProcessCrash, match="crash"):
                Integrator(_child_config()).run()

        integrator_env.add_label.assert_called_once_with(1, "integration:included")


class TestAutoMergeChildIntegration:
    def test_no_auto_merge_when_pr_creation_failed(self, integrator_env: IntegratorEnv):
        # immutableなreceipt OIDの到達性はデフォルトでFalse（integrator_env
        # フィクスチャ側の既定値）なので、実際にはまだ統合済みでないケース。
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        integrator_env.create_pull_request.side_effect = RuntimeError("no commits")

        res = Integrator(_child_config()).run()

        assert res["status"] == "success"
        assert res["integration_pr_number"] is None
        integrator_env.merge_pull_request.assert_not_called()
        integrator_env.close_issue.assert_not_called()
        integrator_env.add_label.assert_not_called()
        assert res.get("auto_merged") is None

    def test_recovers_label_and_close_when_pr_creation_failed_but_already_merged(
        self, integrator_env: IntegratorEnv
    ):
        # #373: 前サイクルで`merge_pull_request`自体は成功していたが、その直後
        # （ラベル付与前）にプロセスがクラッシュしたケースを模す。今サイクルの
        # 一時ブランチは既にbase_branchへ統合済みのため差分無しでPR作成に失敗
        # する（`integration_pr_number is None`）が、対象ブランチの先端が
        # 実際にはbase_branchへ既に含まれていることをreceiptのimmutable OIDで
        # 確認できる場合は、`merge_pull_request`を再度呼ばずに
        # ラベル付与・クローズだけを再試行できなければならない。
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        integrator_env.create_pull_request.side_effect = RuntimeError("no commits")
        integrator_env.is_merge_commit_reachable_from.return_value = True

        res = Integrator(_child_config()).run()

        assert res["status"] == "success"
        assert res["integration_pr_number"] is None
        integrator_env.merge_pull_request.assert_not_called()
        integrator_env.is_merge_commit_reachable_from.assert_called_once_with(
            "a" * 40, "parent/issue-100"
        )
        integrator_env.add_label.assert_called_once_with(1, "integration:included")
        integrator_env.close_issue.assert_called_once_with(1, "completed", comment=ANY)
        assert res["auto_merged"] is False
        assert res["closed_issues"] == [1]
        assert res["newly_included"] == ["task-1"]

    def test_verification_exception_fails_closed_when_pr_creation_failed(
        self, integrator_env: IntegratorEnv
    ):
        # #373: 統合済みかどうかの確認自体がAPI障害等で失敗した場合は、
        # 誤ってラベル付与・クローズしてしまわないようfail closedで何もしない。
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        integrator_env.create_pull_request.side_effect = RuntimeError("no commits")
        integrator_env.is_merge_commit_reachable_from.side_effect = RuntimeError(
            "API unavailable"
        )

        res = Integrator(_child_config()).run()

        assert res["status"] == "success"
        integrator_env.merge_pull_request.assert_not_called()
        integrator_env.add_label.assert_not_called()
        integrator_env.close_issue.assert_not_called()
        assert res.get("auto_merged") is None

    def test_parent_branch_push_rejection_skips_closing(
        self, integrator_env: IntegratorEnv
    ):
        # #435: 親ブランチが別ランにより先へ進んでいれば、通常pushは
        # non-fast-forwardで拒否される。親を上書きせず、完了ラベルやIssueの
        # クローズも行わない。
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        integrator_env.fail_git(
            lambda args: (
                args[:2] == ["git", "push"]
                and "HEAD:refs/heads/parent/issue-100" in args
            ),
            stderr="non-fast-forward",
        )

        res = Integrator(_child_config()).run()

        assert res["status"] == IntegrationStatus.PARENT_BRANCH_ADVANCED
        assert res["integration_pr_number"] == 999
        integrator_env.merge_pull_request.assert_not_called()
        integrator_env.close_issue.assert_not_called()
        # #437: 1回目の陳腐化では、まだ子Issueへの完了ラベルは付与しない。
        # 親Issueへは（2回連続の判定に使う）マーカーラベルのみ付与する。
        integrator_env.add_label.assert_called_once_with(
            100, "integration:parent-branch-stale"
        )
        integrator_env.add_comment.assert_any_call(1, ANY)

    def test_staleness_is_also_recorded_on_the_parent_issue(
        self, integrator_env: IntegratorEnv
    ):
        # #437: 子Issueへのコメントだけでなく、親Issue側にも陳腐化イベントを
        # 記録することで、親Issueだけを見ても衝突が起きた事実を説明できる。
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        integrator_env.fail_git(
            lambda args: (
                args[:2] == ["git", "push"]
                and "HEAD:refs/heads/parent/issue-100" in args
            ),
            stderr="non-fast-forward",
        )

        Integrator(_child_config()).run()

        integrator_env.add_comment.assert_any_call(100, ANY)

    def test_parent_update_uses_non_force_git_push(self, integrator_env: IntegratorEnv):
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))

        res = Integrator(_child_config()).run()

        assert res["status"] == "success"
        parent_pushes = [
            call
            for call in integrator_env.calls_with("push")
            if "HEAD:refs/heads/parent/issue-100" in call.args[0]
        ]
        assert len(parent_pushes) == 1
        assert "--force" not in parent_pushes[0].args[0]
        integrator_env.merge_pull_request.assert_not_called()

    def test_close_failure_for_one_task_does_not_block_others(
        self, integrator_env: IntegratorEnv
    ):
        issue_a = make_done_issue(1, subtask_id="task-1")
        issue_b = make_done_issue(2, subtask_id="task-2", depends_on=("task-1",))
        integrator_env.set_done_issues(issue_a, issue_b, done=[issue_b, issue_a])
        integrator_env.close_issue.side_effect = [
            subprocess.CalledProcessError(1, ["gh", "issue", "close"]),
            None,
        ]

        res = Integrator(_child_config()).run()

        assert res["status"] == "success"
        assert integrator_env.close_issue.call_count == 2
        assert res["closed_issues"] == [2]

    def test_deletes_remote_branches_after_successful_merge(
        self, integrator_env: IntegratorEnv
    ):
        issue = make_done_issue(1, subtask_id="task-1")
        integrator_env.set_done_issues(issue)

        with patch(
            "orchestune.integrator.automerge_step.delete_remote_branch_if_matches",
            autospec=True,
            return_value=ConditionalBranchDeletionResult.DELETED,
        ) as conditional_delete:
            res = Integrator(_child_config()).run()

        assert res["status"] == "success"
        conditional_delete.assert_called_once()
        assert "task/issue-1-task-1" in conditional_delete.call_args.args[1]
        assert conditional_delete.call_args.args[2] == "a" * 40
        # 一時ブランチだけは従来のForge削除経路を使う。
        deleted_temp = integrator_env.delete_branch.call_args.args[0]
        assert deleted_temp.startswith("integration/temp-parent-issue-100-")
        assert not deleted_temp.endswith("test-run")
        assert integrator_env.delete_branch.call_count == 1

    def test_defers_completion_when_verified_child_deletion_fails(
        self, integrator_env: IntegratorEnv
    ):
        issue = make_done_issue(1, subtask_id="task-1")
        integrator_env.set_done_issues(issue)
        with patch(
            "orchestune.integrator.automerge_step.delete_remote_branch_if_matches",
            autospec=True,
            return_value=ConditionalBranchDeletionResult.FAILED,
        ):
            res = Integrator(_child_config()).run()

        # 一時的な削除失敗は全体を止めないが、Issue完了を確定してはならない。
        assert res["status"] == "success"
        assert res["closed_issues"] == []
        integrator_env.add_label.assert_not_called()
        integrator_env.close_issue.assert_not_called()


class TestParentBranchStaleRetryEscalation:
    """#437: 親branch更新の連続陳腐化を2サイクル連続で検知した場合、対象の
    子Issueをstatus:blocked-human-reviewへエスカレーションする。#437レビュー
    対応: 連続回数はローカルのstate fileではなく親Issueのマーカーラベル
    （`integration:parent-branch-stale`）で判定する。GitHub Actionsの
    スケジュール実行のようにサイクルごとに別のランナーが使われる構成でも
    判定が失われないようにするため。"""

    def _fail_parent_push(self, integrator_env: IntegratorEnv) -> None:
        integrator_env.fail_git(
            lambda args: (
                args[:2] == ["git", "push"]
                and "HEAD:refs/heads/parent/issue-100" in args
            ),
            stderr="non-fast-forward",
        )

    def test_first_occurrence_marks_parent_issue_without_escalating(
        self, integrator_env: IntegratorEnv
    ):
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        self._fail_parent_push(integrator_env)

        Integrator(_child_config()).run()

        integrator_env.add_label.assert_called_once_with(
            100, "integration:parent-branch-stale"
        )

    def test_first_occurrence_ensures_the_marker_label_exists(
        self, integrator_env: IntegratorEnv
    ):
        # #437レビュー対応: `orchestune bootstrap`は`ensure_labels`の唯一の
        # 呼び出し元で、`orchestune dispatch`からは自動で再実行されない。
        # このリリース以前にbootstrap済みの既存リポジトリには
        # `integration:parent-branch-stale`ラベル自体がまだ存在せず、
        # 何もしなければ`add_label`が「そんなラベルは無い」と失敗して
        # マーカーが一切永続化されない（＝エスカレーション機能が丸ごと
        # 沈黙して働かなくなる）。初回付与の直前に自己修復的にラベルを
        # 用意しなければならない。
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        self._fail_parent_push(integrator_env)
        call_order: list[str] = []
        integrator_env.ensure_labels.side_effect = lambda *a, **k: call_order.append(
            "ensure_labels"
        )
        integrator_env.add_label.side_effect = lambda *a, **k: call_order.append(
            "add_label"
        )

        Integrator(_child_config()).run()

        integrator_env.ensure_labels.assert_called_once()
        (ensured_labels,) = integrator_env.ensure_labels.call_args.args
        assert [label.name for label in ensured_labels] == [
            "integration:parent-branch-stale"
        ]
        # 存在確認/作成がラベル付与より前に行われる。
        assert call_order == ["ensure_labels", "add_label"]

    def test_escalates_on_second_consecutive_occurrence(
        self, integrator_env: IntegratorEnv
    ):
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        self._fail_parent_push(integrator_env)
        # 1回目の呼び出しで親Issueにマーカーラベルが付いた状態を模す。
        integrator_env.get_issue_labels.return_value = (
            "integration:parent-branch-stale",
        )

        Integrator(_child_config()).run()

        integrator_env.add_label.assert_any_call(1, "status:blocked-human-review")
        assert any(
            call.args[0] == 1 and "blocked-human-review" in call.args[1]
            for call in integrator_env.add_comment.call_args_list
        )
        # 人間の確認が必要になったため、マーカーラベル自体は除去する。
        integrator_env.remove_label.assert_any_call(
            100, "integration:parent-branch-stale"
        )

    def test_marker_is_retained_when_escalation_fails(
        self, integrator_env: IntegratorEnv
    ):
        # #437レビュー対応: エスカレーション（子Issueへのstatus:blocked-human
        # -review付与）が一時的なAPI障害等で失敗した場合、その子Issueは統合
        # 対象から除外されないまま残る。この状態でマーカーを消してしまうと、
        # 次のCAS拒否が誤って「1回目」として扱われ、再エスカレーションまで
        # さらに2サイクル分遅延してしまう。エスカレーションが全て成功した
        # 場合のみマーカーをクリアしなければならない。
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        self._fail_parent_push(integrator_env)
        integrator_env.get_issue_labels.return_value = (
            "integration:parent-branch-stale",
        )

        def fail_child_escalation(issue_number, label):
            if (issue_number, label) == (1, "status:blocked-human-review"):
                raise RuntimeError("API rate limited")

        integrator_env.add_label.side_effect = fail_child_escalation

        Integrator(_child_config()).run()

        assert not any(
            call.args == (100, "integration:parent-branch-stale")
            for call in integrator_env.remove_label.call_args_list
        )

    def test_successful_push_clears_the_marker_label(
        self, integrator_env: IntegratorEnv
    ):
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))

        Integrator(_child_config()).run()

        integrator_env.remove_label.assert_any_call(
            100, "integration:parent-branch-stale"
        )

    def test_non_cas_push_failure_is_not_counted_as_staleness(
        self, integrator_env: IntegratorEnv
    ):
        # #437レビュー対応: 認証エラー・ネットワーク障害・ブランチ保護拒否等の
        # non-fast-forward以外のpush失敗は、一時的な障害である可能性があり、
        # 陳腐化としてカウント・エスカレーションしてはならない（さもないと
        # 障害復旧後も手動でのラベル除去なしに自己修復できなくなる）。
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        integrator_env.fail_git(
            lambda args: (
                args[:2] == ["git", "push"]
                and "HEAD:refs/heads/parent/issue-100" in args
            ),
            stderr="fatal: Authentication failed for 'https://github.com/...'",
        )

        res = Integrator(_child_config()).run()

        assert res["status"] == IntegrationStatus.PARENT_BRANCH_ADVANCED
        integrator_env.add_label.assert_not_called()
        integrator_env.get_issue_labels.assert_not_called()
        assert not any(
            call.args[0] == 100 and "陳腐化" in call.args[1]
            for call in integrator_env.add_comment.call_args_list
        )
        # 既存の子Issueへの失敗通知は引き続き行われる。
        integrator_env.add_comment.assert_any_call(1, ANY)

    def test_non_cas_failure_clears_marker_so_streak_does_not_span_it(
        self, integrator_env: IntegratorEnv
    ):
        # #437レビュー対応: CAS拒否 → non-CAS失敗（認証エラー等） → CAS拒否、
        # という順序で発生した場合、間にnon-CAS失敗を挟んでいるため「2サイクル
        # 連続」ではない。non-CAS失敗の時点でマーカーをクリアしないと、1回目と
        # 3回目のCAS拒否が誤って連続と判定されエスカレーションしてしまう。
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))

        # 1回目: CASによる拒否 → マーカー付与。
        self._fail_parent_push(integrator_env)
        Integrator(_child_config()).run()
        integrator_env.add_label.assert_called_once_with(
            100, "integration:parent-branch-stale"
        )

        # 2回目: non-CAS理由（認証エラー）での失敗 → マーカーをクリアする。
        integrator_env.get_issue_labels.return_value = (
            "integration:parent-branch-stale",
        )
        integrator_env.fail_git(
            lambda args: (
                args[:2] == ["git", "push"]
                and "HEAD:refs/heads/parent/issue-100" in args
            ),
            stderr="fatal: Authentication failed for 'https://github.com/...'",
        )
        Integrator(_child_config()).run()
        integrator_env.remove_label.assert_any_call(
            100, "integration:parent-branch-stale"
        )

        # 3回目: 再びCASによる拒否 → 直前がnon-CAS失敗だったため「1回目」
        # として扱われ、エスカレーションはしない。
        integrator_env.get_issue_labels.return_value = ()
        integrator_env.add_label.reset_mock()
        self._fail_parent_push(integrator_env)
        Integrator(_child_config()).run()

        integrator_env.add_label.assert_called_once_with(
            100, "integration:parent-branch-stale"
        )
        assert not any(
            call.args == (1, "status:blocked-human-review")
            for call in integrator_env.add_label.call_args_list
        )

    def test_marker_is_cleared_even_when_cycle_ends_before_reaching_automerge(
        self, integrator_env: IntegratorEnv
    ):
        # #437レビュー対応: 直前サイクルのCAS拒否でマーカーが付与された後、
        # 次のサイクルがAutoMergeChildIntegrationStepへ到達する前（例:
        # MergeAndTestStepでのCI/mergeそのものの失敗）で終わった場合、旧来は
        # マーカーが一切クリアされずに残っていた。これを残したまま次のCAS拒否
        # を検知すると、間に無関係なmerge失敗のサイクルを挟んでいるにも
        # 関わらず誤って「2サイクル連続」と判定してしまう。
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        # 直前サイクルでマーカーが既に付与されている状態を模す。
        integrator_env.get_issue_labels.return_value = (
            "integration:parent-branch-stale",
        )
        # 今サイクルはmergeそのものが失敗し、AutoMergeChildIntegrationStepへは
        # 到達しない（パイプラインがMergeAndTestStepの時点で止まる）。
        integrator_env.fail_git(
            lambda args: "merge" in args
            and any("task/issue-1-task-1" in a for a in args),
            stderr=b"CONFLICT (content): Merge conflict",
        )

        res = Integrator(_child_config()).run()

        assert res["status"] != "success"
        integrator_env.merge_pull_request.assert_not_called()
        integrator_env.remove_label.assert_any_call(
            100, "integration:parent-branch-stale"
        )
        assert not any(
            call.args == (100, "integration:parent-branch-stale")
            for call in integrator_env.add_label.call_args_list
        )


@pytest.mark.integration
def test_parent_push_rejects_stale_base_without_updating_remote(fake_forge):
    """#435: 実gitでも競合ランが進めた親branchを上書きしない。"""

    def git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args], cwd=repo, check=True, capture_output=True, text=True
        )

    with tempfile.TemporaryDirectory() as tmp:
        workspace = Path(tmp)
        origin = workspace / "origin.git"
        subprocess.run(["git", "init", "--bare", str(origin)], check=True)
        worker = workspace / "worker"
        subprocess.run(["git", "clone", str(origin), str(worker)], check=True)
        git(worker, "config", "user.name", "test-bot")
        git(worker, "config", "user.email", "test-bot@example.com")
        git(worker, "checkout", "-b", "main")
        (worker / "base.txt").write_text("base\n", encoding="utf-8")
        git(worker, "add", "base.txt")
        git(worker, "commit", "-m", "base")
        git(worker, "push", "-u", "origin", "main")
        git(worker, "checkout", "-b", "parent/issue-100")
        git(worker, "push", "-u", "origin", "parent/issue-100")

        temp_branch = "integration/temp-parent-issue-100-test-run"
        git(worker, "checkout", "-b", temp_branch, "origin/parent/issue-100")
        (worker / "integration.txt").write_text("integrated\n", encoding="utf-8")
        git(worker, "add", "integration.txt")
        git(worker, "commit", "-m", "integration result")

        racer = workspace / "racer"
        subprocess.run(["git", "clone", str(origin), str(racer)], check=True)
        git(racer, "config", "user.name", "racer")
        git(racer, "config", "user.email", "racer@example.com")
        git(racer, "checkout", "parent/issue-100")
        (racer / "racer.txt").write_text("advanced\n", encoding="utf-8")
        git(racer, "add", "racer.txt")
        git(racer, "commit", "-m", "advance parent")
        git(racer, "push", "origin", "parent/issue-100")
        advanced_sha = git(racer, "rev-parse", "HEAD").stdout.strip()

        config = IntegratorConfig(
            repository_root=worker,
            parent_issue_number=100,
            integration_run_id="test-run",
            apply=True,
            forge=fake_forge,
            child_review_gate="off",
            semantic_review_mode="off",
        )
        ctx = IntegrationContext(
            config=config,
            repository_root=worker,
            original_root=worker,
            base_branch="origin/parent/issue-100",
            temp_branch=temp_branch,
            merged_tasks=["task-1"],
            active_done_tasks=[
                Task(
                    issue_number=1,
                    subtask_id="task-1",
                    footprint=(),
                    symbols=(),
                    risk=False,
                    priority="medium",
                    progress_partial=False,
                    status_labels=("status:done",),
                    created_at="2026-01-01T00:00:00+00:00",
                )
            ],
            integration_pr_number=123,
        )

        result = AutoMergeChildIntegrationStep().execute(ctx)

        assert result["status"] == IntegrationStatus.PARENT_BRANCH_ADVANCED
        remote_parent = subprocess.run(
            ["git", "--git-dir", str(origin), "rev-parse", "parent/issue-100"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert remote_parent == advanced_sha
        # #437: 1回目の陳腐化では、まだ子Issueへの完了ラベルは付与しない。
        # 親Issueへは（2回連続の判定に使う）マーカーラベルのみ付与する。
        fake_forge.add_label.assert_called_once_with(
            100, "integration:parent-branch-stale"
        )
        fake_forge.close_issue.assert_not_called()


class TestRetryChildIssueCloseStep:
    """#170レビュー対応: マージ成功が確定した信頼できるシグナルである
    `integration:included`ラベルを再利用し、マージ済み・クローズ未了の
    子Issueを独立に再試行してクローズする。
    """

    def _included(self, number: int, subtask_id: str):
        return make_done_issue(
            number,
            subtask_id=subtask_id,
            labels=("status:done", "integration:included"),
        )

    def test_retries_closing_issue_already_marked_included(
        self, integrator_env: IntegratorEnv
    ):
        integrator_env.set_done_issues(self._included(1, "task-1"))

        res = Integrator(_child_config()).run()

        assert res["status"] == "no_done_tasks"
        integrator_env.close_issue.assert_called_once_with(1, "completed", comment=ANY)
        assert res["retried_closed_issues"] == [1]

    def test_included_task_is_recovered_via_retry_not_remerged(
        self, integrator_env: IntegratorEnv
    ):
        # #170レビュー対応: integration:includedは、マージ成功が確定した場合
        # にのみ付与されるようになったため（`AutoMergeChildIntegrationStep`が
        # `LabelIncludedStep`より前段で実行される）、既にこのラベルを持つ
        # タスクは「base_branchへ既に安全に取り込まれ済み」であることの
        # 信頼できるシグナルになる。`RetryChildIssueCloseStep`がこれを検知して
        # クローズを独立に再試行し、統合ブランチへの再マージ対象からは除外する
        # （既にbase_branchに含まれているため、再マージする必要がない）。
        issue_a = self._included(1, "task-1")
        issue_b = make_done_issue(2, subtask_id="task-2", depends_on=("task-1",))
        integrator_env.set_done_issues(issue_a, issue_b, done=[issue_b, issue_a])

        res = Integrator(_child_config()).run()

        assert res["status"] == "success"
        assert res["merged"] == ["task-2"]
        assert res["retried_closed_issues"] == [1]
        assert res["newly_included"] == ["task-2"]
        integrator_env.close_issue.assert_any_call(1, "completed", comment=ANY)
        integrator_env.close_issue.assert_any_call(2, "completed", comment=ANY)
        assert integrator_env.close_issue.call_count == 2
        integrator_env.add_label.assert_called_once_with(2, "integration:included")

        # task-1は既にbase_branchに含まれている前提のため再マージされない。
        # `git merge`のみを数える（#170: parent_issue_number指定時は、この後
        # `gh pr merge`による自動マージ呼び出しも同じsubprocess.runモックを
        # 経由するため、それらと混同しないようgitコマンドに限定する）。
        merge_calls = [
            call
            for call in integrator_env.calls_with("merge")
            if call.args[0][0] == "git"
        ]
        assert len(merge_calls) == 1
        assert any("task/issue-2-task-2" in arg for arg in merge_calls[0].args[0])

    def test_does_not_block_normal_processing_of_other_tasks(
        self, integrator_env: IntegratorEnv
    ):
        integrator_env.set_done_issues(
            self._included(1, "task-1"), make_done_issue(2, subtask_id="task-2")
        )

        res = Integrator(_child_config()).run()

        assert res["status"] == "success"
        assert res["merged"] == ["task-2"]
        assert res["retried_closed_issues"] == [1]
        integrator_env.close_issue.assert_any_call(1, "completed", comment=ANY)
        integrator_env.close_issue.assert_any_call(2, "completed", comment=ANY)
        assert integrator_env.close_issue.call_count == 2
        integrator_env.merge_pull_request.assert_not_called()

    def test_retry_close_failure_does_not_reprocess_an_included_task(
        self, integrator_env: IntegratorEnv
    ):
        integrator_env.set_done_issues(self._included(1, "task-1"))
        integrator_env.close_issue.side_effect = subprocess.CalledProcessError(
            1, ["gh", "issue", "close"]
        )

        res = Integrator(_child_config()).run()

        assert res["status"] == "no_done_tasks"
        assert res["retried_closed_issues"] == []
        assert not res.get("merged")
        assert not res.get("closed_issues")
        integrator_env.close_issue.assert_called_once()

    def test_next_cycle_retries_close_after_label_persisted_from_crash(
        self, integrator_env: IntegratorEnv
    ):
        # #209: 1サイクル目でマージ成功後にクローズ処理全体がプロセス強制終了
        # 相当の未捕捉例外で中断しても、ラベルは既に付与済み（実際にGitHub側へ
        # 反映済み）である。2サイクル目はこのラベルを信頼できるシグナルとして
        # `RetryChildIssueCloseStep`がクローズを独立に再試行できることを確認する。
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        config = _child_config()

        with patch(_CLOSE_CHILD_ISSUES, side_effect=_SimulatedProcessCrash("crash")):
            with pytest.raises(_SimulatedProcessCrash):
                Integrator(config).run()
        integrator_env.add_label.assert_called_once_with(1, "integration:included")

        # サイクル1でラベルが実際に永続化されたことを、2サイクル目の
        # `active_done_tasks`取得結果に反映する。
        integrator_env.set_done_issues(self._included(1, "task-1"))

        res = Integrator(config).run()

        assert res["status"] == "no_done_tasks"
        assert res["retried_closed_issues"] == [1]
        integrator_env.close_issue.assert_called_once_with(1, "completed", comment=ANY)


class TestChildIssueCloseNotice:
    """#676: 親ブランチへのマージ完了を、子Issue側へPRリンク付きで通知する。

    GitHubは既定ブランチ以外を対象とするPRをIssueの「Development」欄へ
    自動リンクしないため、クローズコメント自体を相互リンクの通知として使う。
    """

    def test_notice_is_posted_before_the_issue_is_closed(
        self, integrator_env: IntegratorEnv, fake_forge
    ):
        # PR#684レビュー対応(Codex P2): クローズコメントに通知を同梱すると、
        # クローズが失敗した場合に`RetryChildIssueCloseStep`が汎用コメントで
        # クローズし直し、PRリンクが恒久的に失われる。クローズより前に独立した
        # コメントとして通知を残す。
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))

        call_order: list[str] = []
        integrator_env.add_comment.side_effect = lambda issue, *a, **k: (
            call_order.append("add_comment") if issue == 1 else None
        )
        orig_create = integrator_env.create_issue_comment.side_effect

        def tracked_create(issue, *a, **k):
            if issue == 1:
                call_order.append("create_issue_comment")
            return orig_create(issue, *a, **k)

        integrator_env.create_issue_comment.side_effect = tracked_create
        integrator_env.close_issue.side_effect = lambda issue, *a, **k: (
            call_order.append("close_issue") if issue == 1 else None
        )

        res = Integrator(_child_config()).run()

        assert res["closed_issues"] == [1]
        assert call_order == ["add_comment", "create_issue_comment", "close_issue"]
        child_calls = [
            c
            for c in integrator_env.create_issue_comment.call_args_list
            if c.args[0] == 1
        ]
        assert len(child_calls) == 1
        body = child_calls[0].args[1]
        assert notice_marker(KIND_MERGED, 999) in body
        assert "#999" in body
        assert "parent/issue-100" in body
        integrator_env.close_issue.assert_called_once_with(1, "completed", comment=None)

    def test_does_not_repost_the_notice_when_already_present(
        self, integrator_env: IntegratorEnv, fake_forge
    ):
        # 前サイクルで通知済み（クローズだけが失敗した）場合に、同じ通知を
        # 二重投稿しない。クローズ自体は再試行する。
        fake_forge.create_issue_comment(
            1, render_merged_notice(999, "parent/issue-100"), author="bot"
        )
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))

        res = Integrator(_child_config()).run()

        assert res["closed_issues"] == [1]
        # 事前作成の1件のみで、子Issueへの新規通知投稿は行われない
        child_calls = [
            c
            for c in integrator_env.create_issue_comment.call_args_list
            if c.args[0] == 1
        ]
        assert len(child_calls) == 1
        assert integrator_env.add_comment.call_count == 1
        assert "task-integration-proof" in integrator_env.add_comment.call_args.args[1]
        integrator_env.close_issue.assert_called_once_with(1, "completed", comment=None)

    def test_defers_close_when_the_notice_cannot_be_posted(
        self, integrator_env: IntegratorEnv
    ):
        # #686: 独立コメントの投稿に失敗した場合、クローズコメントへの同梱
        # fallbackは行わず、Issueクローズ自体を保留する。
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        orig_create = integrator_env.create_issue_comment.side_effect

        def fail_child_notice(issue, *a, **k):
            if issue == 1:
                raise RuntimeError("API unavailable")
            return orig_create(issue, *a, **k)

        integrator_env.create_issue_comment.side_effect = fail_child_notice

        res = Integrator(_child_config()).run()

        assert res["closed_issues"] == []
        integrator_env.close_issue.assert_not_called()

    def test_falls_back_to_plain_comment_without_an_integration_pr(
        self, integrator_env: IntegratorEnv
    ):
        # #373の回復経路: 統合PRを作れなかった（差分無し）が、既に親へ
        # 取り込み済みと確認できたケース。リンクすべきPR番号が無いため、
        # 従来どおりの文面でクローズする。
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        integrator_env.create_pull_request.side_effect = RuntimeError("no commits")
        integrator_env.is_merge_commit_reachable_from.return_value = True

        res = Integrator(_child_config()).run()

        assert res["closed_issues"] == [1]
        comment = integrator_env.close_issue.call_args.kwargs["comment"]
        assert "自動的にクローズしました" in comment
        assert "orchestune:pr-link" not in comment


class TestChildReviewGateStep:
    """#1031: AutoMergeChildIntegrationStep における子レビューゲートの検証。"""

    def test_review_gate_passes_when_all_children_have_valid_review_evidence(
        self, integrator_env: IntegratorEnv, fake_forge
    ):
        from orchestune.outcome_record import OutcomeRecord, ReviewSummary

        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        record = OutcomeRecord(
            issue=1,
            head_sha="a" * 40,
            result="done",
            review=ReviewSummary(
                verdict="pass",
                bot="claude",
                reviewed_head_sha="a" * 40,
            ),
        )
        fake_forge.list_comments.side_effect = lambda issue_no: (
            [{"body": record.render(), "created_at": "2026-01-01T00:00:00Z"}]
            if issue_no == 1
            else []
        )

        res = Integrator(_child_config(child_review_gate="required")).run()

        assert res["status"] == "success"
        assert res["closed_issues"] == [1]
        integrator_env.close_issue.assert_called_once()

    def test_review_gate_blocks_and_escalates_when_child_lacks_review_evidence(
        self, integrator_env: IntegratorEnv, fake_forge
    ):
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        fake_forge.list_comments.return_value = []

        res = Integrator(_child_config(child_review_gate="required")).run()

        assert res["status"] == IntegrationStatus.REVIEW_GATE_BLOCKED
        assert "closed_issues" not in res
        integrator_env.close_issue.assert_not_called()
        integrator_env.delete_branch.assert_not_called()
        integrator_env.add_label.assert_called_once_with(
            100, "status:blocked-human-review"
        )
        integrator_env.add_comment.assert_called_once()
        comment_arg = integrator_env.add_comment.call_args
        assert comment_arg.args[0] == 100
        assert "<!-- orchestune:child-review-gate digest=" in comment_arg.args[1]
        assert "#1" in comment_arg.args[1]
        assert "`absent`" in comment_arg.args[1]

    @pytest.mark.parametrize(
        (
            "verdict",
            "result",
            "reason",
            "head_sha",
            "reviewed_head_sha",
            "expected_reason",
        ),
        [
            (None, "done", None, "a" * 40, None, "legacy"),
            ("skipped", "done", None, "a" * 40, "a" * 40, "skipped"),
            ("fail", "done", None, "a" * 40, "a" * 40, "not_pass"),
            ("pass", "blocked", "some-reason", "a" * 40, "a" * 40, "not_pass"),
            ("pass", "done", None, "b" * 40, "a" * 40, "sha_mismatch"),
            ("pass", "done", None, "a" * 40, "b" * 40, "sha_mismatch"),
        ],
    )
    def test_review_gate_classifies_failure_reasons(
        self,
        integrator_env: IntegratorEnv,
        fake_forge,
        verdict,
        result,
        reason,
        head_sha,
        reviewed_head_sha,
        expected_reason,
    ):
        from orchestune.outcome_record import OutcomeRecord, ReviewSummary

        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        record = OutcomeRecord(
            issue=1,
            head_sha=head_sha,
            result=result,
            reason=reason,
            review=ReviewSummary(
                verdict=verdict,
                bot="claude",
                reviewed_head_sha=reviewed_head_sha,
            ),
        )
        fake_forge.list_comments.side_effect = lambda issue_no: (
            [{"body": record.render(), "created_at": "2026-01-01T00:00:00Z"}]
            if issue_no == 1
            else []
        )

        res = Integrator(_child_config(child_review_gate="required")).run()

        assert res["status"] == IntegrationStatus.REVIEW_GATE_BLOCKED
        comment_body = integrator_env.add_comment.call_args.args[1]
        assert f"`{expected_reason}`" in comment_body

    def test_review_gate_idempotent_on_repeated_runs(
        self, integrator_env: IntegratorEnv, fake_forge
    ):
        from orchestune.integrator.review_gate import (
            ChildReviewGateFailure,
            compute_review_gate_digest,
            format_child_review_gate_escalation_comment,
        )

        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        failure = ChildReviewGateFailure(
            issue_number=1,
            reason="absent",
            subtask_id="task-1",
            expected_sha="a" * 40,
        )
        digest = compute_review_gate_digest([failure])
        existing_comment = format_child_review_gate_escalation_comment(
            [failure], digest
        )

        # Forge returns existing escalation comment on parent issue 100
        fake_forge.list_comments.side_effect = lambda issue_no: (
            [{"body": existing_comment, "created_at": "2026-01-01T00:00:00Z"}]
            if issue_no == 100
            else []
        )
        fake_forge.get_issue_labels.return_value = ("status:blocked-human-review",)

        res = Integrator(_child_config(child_review_gate="required")).run()

        assert res["status"] == IntegrationStatus.REVIEW_GATE_BLOCKED
        integrator_env.add_comment.assert_not_called()
        integrator_env.add_label.assert_not_called()

    def test_review_gate_off_logs_warning_and_proceeds(
        self, integrator_env: IntegratorEnv, fake_forge, capsys
    ):
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        fake_forge.list_comments.return_value = []

        res = Integrator(_child_config(child_review_gate="off")).run()

        assert res["status"] == "success"
        assert res["closed_issues"] == [1]
        captured = capsys.readouterr()
        assert "Warning: child_review_gate is off" in captured.err

    def test_review_gate_restores_label_when_matching_comment_exists_but_label_missing(
        self, integrator_env: IntegratorEnv, fake_forge
    ):
        from orchestune.integrator.review_gate import (
            ChildReviewGateFailure,
            compute_review_gate_digest,
            format_child_review_gate_escalation_comment,
        )

        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        failure = ChildReviewGateFailure(
            issue_number=1,
            reason="absent",
            subtask_id="task-1",
            expected_sha="a" * 40,
        )
        digest = compute_review_gate_digest([failure])
        existing_comment = format_child_review_gate_escalation_comment(
            [failure], digest
        )

        fake_forge.list_comments.side_effect = lambda issue_no: (
            [{"body": existing_comment, "created_at": "2026-01-01T00:00:00Z"}]
            if issue_no == 100
            else []
        )
        # Parent issue does NOT have status:blocked-human-review currently (e.g. human cleared it or queued)
        fake_forge.get_issue_labels.return_value = ("status:in-progress",)

        res = Integrator(_child_config(child_review_gate="required")).run()

        assert res["status"] == IntegrationStatus.REVIEW_GATE_BLOCKED
        # Comment is NOT reposted (idempotent)
        integrator_env.add_comment.assert_not_called()
        # But status label is restored!
        integrator_env.add_label.assert_called_once_with(
            100, "status:blocked-human-review"
        )

    def test_review_gate_fails_closed_when_task_unmatched(
        self, integrator_env: IntegratorEnv, fake_forge, tmp_path: Path
    ):
        # Done issues only contain task-1, but merged_tasks contains task-1 and task-orphan
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))

        # We need a context where merged_tasks contains an unmatched subtask_id
        from orchestune.integrator.steps import AutoMergeChildIntegrationStep
        from orchestune.integrator.types import IntegrationContext, IntegratorConfig

        config = IntegratorConfig(
            parent_issue_number=100,
            apply=True,
            forge=fake_forge,
            child_review_gate="required",
        )
        ctx = IntegrationContext(
            config=config,
            repository_root=tmp_path,
            original_root=tmp_path,
            base_branch="origin/parent/issue-100",
            temp_branch="integration/temp",
            merged_tasks=["task-orphan"],
        )
        fake_forge.list_comments.return_value = []
        fake_forge.get_issue_labels.return_value = ()

        step = AutoMergeChildIntegrationStep()
        report = step.execute(ctx)

        assert report["status"] == IntegrationStatus.REVIEW_GATE_BLOCKED
        integrator_env.add_comment.assert_called_once()
        comment_arg = integrator_env.add_comment.call_args.args[1]
        assert "integration_evidence_missing" in comment_arg
        assert "`task-orphan`" in comment_arg


class TestMergePolicy:
    def test_evaluate_automerge_preconditions(self):
        from orchestune.integrator.merge_policy import (
            AutoMergePrecheckOutcome,
            evaluate_automerge_preconditions,
        )

        assert (
            evaluate_automerge_preconditions(
                apply=False, has_failed_tasks=False, has_merged_tasks=True
            )
            is AutoMergePrecheckOutcome.DRY_RUN_SUCCESS
        )
        assert (
            evaluate_automerge_preconditions(
                apply=True, has_failed_tasks=True, has_merged_tasks=True
            )
            is AutoMergePrecheckOutcome.PRESERVE_STATUS
        )
        assert (
            evaluate_automerge_preconditions(
                apply=True, has_failed_tasks=False, has_merged_tasks=False
            )
            is AutoMergePrecheckOutcome.PRESERVE_STATUS
        )
        assert (
            evaluate_automerge_preconditions(
                apply=True, has_failed_tasks=False, has_merged_tasks=True
            )
            is AutoMergePrecheckOutcome.PROCEED
        )

    def test_should_escalate_stale_read_gate(self):
        from orchestune.integrator.merge_policy import should_escalate_stale_read_gate

        assert should_escalate_stale_read_gate("required", "stale", "stale") is True
        assert should_escalate_stale_read_gate("advisory", "stale", "stale") is False
        assert should_escalate_stale_read_gate("required", None, None) is False
        assert should_escalate_stale_read_gate("required", "stale", "other") is False

    def test_decide_parent_branch_staleness_action(self):
        from orchestune.integrator.merge_policy import (
            ParentBranchStalenessAction,
            decide_parent_branch_staleness_action,
        )

        assert (
            decide_parent_branch_staleness_action(None)
            is ParentBranchStalenessAction.UNKNOWN
        )
        assert (
            decide_parent_branch_staleness_action(False)
            is ParentBranchStalenessAction.MARK_STALE
        )
        assert (
            decide_parent_branch_staleness_action(True)
            is ParentBranchStalenessAction.ESCALATE_CONSECUTIVE
        )

    def test_should_clear_parent_branch_stale_marker(self):
        from orchestune.integrator.merge_policy import (
            PARENT_BRANCH_STALE_LABEL,
            should_clear_parent_branch_stale_marker,
        )

        assert should_clear_parent_branch_stale_marker(None) is True
        assert should_clear_parent_branch_stale_marker(()) is False
        assert (
            should_clear_parent_branch_stale_marker((PARENT_BRANCH_STALE_LABEL,))
            is True
        )

    def test_branch_deletion_and_close_policy(self):
        from orchestune.integrator.merge_policy import (
            should_finalize_child_from_deletion_result,
            should_notify_denied_child_deletion,
            should_send_pr_merged_notice,
            should_skip_child_review_gate,
        )

        assert (
            should_finalize_child_from_deletion_result(
                ConditionalBranchDeletionResult.DELETED
            )
            is True
        )
        assert (
            should_finalize_child_from_deletion_result(
                ConditionalBranchDeletionResult.ALREADY_ABSENT
            )
            is True
        )
        assert (
            should_finalize_child_from_deletion_result(
                ConditionalBranchDeletionResult.DENIED
            )
            is False
        )
        assert (
            should_notify_denied_child_deletion(ConditionalBranchDeletionResult.DENIED)
            is True
        )
        assert (
            should_notify_denied_child_deletion(ConditionalBranchDeletionResult.FAILED)
            is False
        )
        assert should_skip_child_review_gate("off") is True
        assert should_skip_child_review_gate("required") is False
        assert should_send_pr_merged_notice(123) is True
        assert should_send_pr_merged_notice(None) is False
