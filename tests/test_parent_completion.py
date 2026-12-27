from __future__ import annotations

import subprocess
from typing import cast
from unittest.mock import ANY, MagicMock, patch

import pytest

import orchestune.integrator.parent_completion as parent_completion
from orchestune.forge import Forge
from orchestune.infra.git_cli import MergeProbeResult, MergeProbeStatus
from orchestune.integrator.parent_branch_state import is_current_parent_branch_merged
from orchestune.integrator.parent_completion import process_parent_completion
from orchestune.integrator.pr import ParentFinalPrMigrationError
from orchestune.models import IssueRecord, PrRecord


@pytest.fixture(autouse=True)
def _stub_probe_merge_conflicts_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        parent_completion,
        "probe_merge_conflicts",
        lambda base, head, **kwargs: MergeProbeResult(MergeProbeStatus.clean, (), ""),
    )


def _issue(number: int, state: str) -> IssueRecord:
    return IssueRecord(
        number=number,
        title=f"Issue {number}",
        body="",
        labels=(),
        created_at="2026-07-13T00:00:00Z",
        state=state,
    )


def _expected(legacy: dict) -> dict:
    """Keep legacy lifecycle fields exact while checking the added report."""
    status = legacy["status"]
    reason = status
    review_status = "not_applicable"
    if status == "skipped":
        review_status, reason = "skipped_dry_run", "dry_run"
    elif status == "final_pr_ready":
        review_status, reason = "reviewer_unresolved", "reviewer_unresolved"
    elif status == "waiting_on_children" and not legacy["open_children"]:
        reason = "no_children"
    return {
        **legacy,
        "final_acceptance_review": {"status": review_status, "reason": reason},
    }


class TestProcessParentCompletion:
    def test_skips_when_not_apply(self):
        res = process_parent_completion(100, apply=False)
        assert res == _expected({"status": "skipped"})

    def test_closes_parent_issue_when_branch_still_exists_and_tip_verified(
        self, fake_forge: MagicMock
    ):
        """branchが削除されずに残っており、現在のtipがmainへ含まれることを
        直接検証できる場合にcloseする（通常のクリーンな最終マージ後）。"""
        fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
        fake_forge.get_merged_pr_timestamp.return_value = "2026-07-26T10:00:00Z"
        fake_forge.get_issue_last_reopened_at.return_value = None
        fake_forge.is_current_branch_tip_merged_into.return_value = True
        fake_forge.get_issue_state.return_value = "OPEN"

        res = process_parent_completion(100, apply=True, forge=fake_forge)

        fake_forge.get_merged_pr_timestamp.assert_called_once_with(
            "parent/issue-100", "main"
        )
        fake_forge.is_current_branch_tip_merged_into.assert_called_once_with(
            "parent/issue-100", "main"
        )
        fake_forge.close_issue.assert_called_once_with(100, "completed", comment=ANY)
        assert res == _expected({"status": "parent_closed", "parent_issue_number": 100})

    def test_closes_parent_issue_when_branch_deleted_after_merge(
        self, fake_forge: MagicMock
    ):
        """branchが最終マージ後にクリーンアップ（削除）された正規のケースでは、
        現在tip検証が404で失敗し、branch_existsで真に不在だと確認できた
        場合にhistorical merged PR記録を信頼してcloseする。"""
        fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
        fake_forge.get_merged_pr_timestamp.return_value = "2026-07-26T10:00:00Z"
        fake_forge.get_issue_last_reopened_at.return_value = None
        fake_forge.is_current_branch_tip_merged_into.side_effect = (
            subprocess.CalledProcessError(
                1, ["gh", "api"], stderr="gh: Branch not found (HTTP 404)"
            )
        )
        fake_forge.branch_exists.return_value = False
        fake_forge.get_issue_state.return_value = "OPEN"

        res = process_parent_completion(100, apply=True, forge=fake_forge)

        fake_forge.branch_exists.assert_called_once_with("parent/issue-100")
        fake_forge.close_issue.assert_called_once_with(100, "completed", comment=ANY)
        assert res == _expected({"status": "parent_closed", "parent_issue_number": 100})

    def test_does_not_double_close_already_closed_parent(self, fake_forge: MagicMock):
        fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
        fake_forge.get_merged_pr_timestamp.return_value = "2026-07-26T10:00:00Z"
        fake_forge.get_issue_last_reopened_at.return_value = None
        fake_forge.is_current_branch_tip_merged_into.return_value = True
        fake_forge.get_issue_state.return_value = "CLOSED"

        res = process_parent_completion(100, apply=True, forge=fake_forge)

        fake_forge.close_issue.assert_not_called()
        assert res == _expected({"status": "already_closed"})

    @patch(
        "orchestune.integrator.parent_completion.ensure_parent_final_pr", autospec=True
    )
    def test_creates_final_pr_once_all_children_are_closed(
        self, mock_ensure_pr, fake_forge: MagicMock
    ):
        fake_forge.get_merged_pr_timestamp.return_value = None
        fake_forge.list_sub_issues.return_value = [
            _issue(101, "CLOSED"),
            _issue(102, "CLOSED"),
        ]
        mock_ensure_pr.return_value = 777

        res = process_parent_completion(100, apply=True, forge=fake_forge)

        mock_ensure_pr.assert_called_once_with(
            100, forge=fake_forge, children=ANY, summaries=ANY, open_prs=ANY
        )
        assert res == _expected({"status": "final_pr_ready", "pr_number": 777})

    @patch(
        "orchestune.integrator.parent_completion.ensure_parent_final_pr", autospec=True
    )
    def test_hands_the_discovered_children_to_the_final_pr(
        self, mock_ensure_pr, fake_forge: MagicMock
    ):
        """#681: 子Issue一覧テーブルの生成のために、既に取得済みの子Issueを
        そのまま引き渡す（`find_children_by_parent`の二重呼び出しを避ける）。"""
        children = [_issue(101, "CLOSED"), _issue(102, "CLOSED")]
        fake_forge.get_merged_pr_timestamp.return_value = None
        fake_forge.list_sub_issues.return_value = children
        mock_ensure_pr.return_value = 777

        process_parent_completion(100, apply=True, forge=fake_forge)

        assert mock_ensure_pr.call_args.kwargs["children"] == children

    @patch(
        "orchestune.integrator.parent_completion.ensure_parent_final_pr", autospec=True
    )
    def test_waits_when_some_children_still_open(
        self, mock_ensure_pr, fake_forge: MagicMock
    ):
        fake_forge.get_merged_pr_timestamp.return_value = None
        fake_forge.list_sub_issues.return_value = [
            _issue(101, "CLOSED"),
            _issue(102, "OPEN"),
        ]

        res = process_parent_completion(100, apply=True, forge=fake_forge)

        mock_ensure_pr.assert_not_called()
        assert res == _expected(
            {"status": "waiting_on_children", "open_children": [102]}
        )

    @patch(
        "orchestune.integrator.parent_completion.ensure_parent_final_pr", autospec=True
    )
    @patch(
        "orchestune.integrator.parent_completion.load_and_migrate_parent_final_pr",
        autospec=True,
    )
    def test_migrates_legacy_final_pr_before_waiting_on_new_open_child(
        self, mock_migrate_legacy_pr, mock_ensure_pr, fake_forge: MagicMock
    ):
        """最終PR作成後に子Issueが追加された場合も、待機へ戻る前にlegacyの
        closing referenceを除去する。これにより次cycle前のマージ競合を残さない。"""
        fake_forge.list_sub_issues.return_value = [
            _issue(101, "CLOSED"),
            _issue(102, "OPEN"),
        ]
        mock_migrate_legacy_pr.return_value = (None, False)

        res = process_parent_completion(100, apply=True, forge=fake_forge)

        mock_migrate_legacy_pr.assert_called_once_with(100, forge=fake_forge)
        mock_ensure_pr.assert_not_called()
        assert res == _expected(
            {"status": "waiting_on_children", "open_children": [102]}
        )

    @patch(
        "orchestune.integrator.parent_completion.load_and_migrate_parent_final_pr",
        autospec=True,
    )
    def test_reports_unsafe_legacy_pr_before_waiting_on_open_child(
        self, mock_migrate_legacy_pr, fake_forge: MagicMock
    ):
        fake_forge.list_sub_issues.return_value = [_issue(101, "OPEN")]
        mock_migrate_legacy_pr.side_effect = ParentFinalPrMigrationError(
            321, RuntimeError("transient API failure")
        )

        res = process_parent_completion(100, apply=True, forge=fake_forge)

        assert res == _expected(
            {
                "status": "unsafe_final_pr",
                "pr_number": 321,
                "reason": "transient API failure",
            }
        )

    @patch(
        "orchestune.integrator.parent_completion.ensure_parent_final_pr", autospec=True
    )
    def test_waits_when_parent_has_no_children_yet(
        self, mock_ensure_pr, fake_forge: MagicMock
    ):
        fake_forge.get_merged_pr_timestamp.return_value = None
        fake_forge.list_sub_issues.return_value = []

        res = process_parent_completion(100, apply=True, forge=fake_forge)

        mock_ensure_pr.assert_not_called()
        assert res == _expected({"status": "waiting_on_children", "open_children": []})

    @patch(
        "orchestune.integrator.parent_completion.ensure_parent_final_pr", autospec=True
    )
    def test_reports_an_unsafe_legacy_final_pr_when_migration_fails(
        self, mock_ensure_pr, fake_forge: MagicMock
    ):
        """legacyのclosing referenceを外せない状態は、通常の待機として隠さず
        unsafeなPR番号と失敗理由をdispatch結果へ返す。"""
        fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
        fake_forge.get_merged_pr_timestamp.return_value = None
        mock_ensure_pr.side_effect = ParentFinalPrMigrationError(
            321, RuntimeError("transient API failure")
        )

        res = process_parent_completion(100, apply=True, forge=fake_forge)

        assert res == _expected(
            {
                "status": "unsafe_final_pr",
                "pr_number": 321,
                "reason": "transient API failure",
            }
        )

    def test_does_not_close_when_open_child_exists_despite_historical_merged_pr(
        self, fake_forge: MagicMock
    ):
        """Reproducer: 親Issueを再openし新しい子Issueを追加した場合、過去に
        同head/baseのmerged PRが存在していても即再closeしてはならない。"""
        fake_forge.list_sub_issues.return_value = [
            _issue(101, "CLOSED"),
            _issue(102, "OPEN"),
        ]
        fake_forge.get_merged_pr_timestamp.return_value = "2026-07-26T10:00:00Z"

        res = process_parent_completion(100, apply=True, forge=fake_forge)

        fake_forge.is_current_branch_tip_merged_into.assert_not_called()
        fake_forge.close_issue.assert_not_called()
        assert res == _expected(
            {"status": "waiting_on_children", "open_children": [102]}
        )

    @patch(
        "orchestune.integrator.parent_completion.ensure_parent_final_pr", autospec=True
    )
    def test_does_not_close_when_branch_has_new_unmerged_commit(
        self, mock_ensure_pr, fake_forge: MagicMock
    ):
        """Reproducer: 親Issueを再open後、子Issueを追加せずparent branchへ
        直接新commitを積んだ場合でも、過去のmerged PR記録だけでcloseせず、
        現在のtip SHA検証で未マージと判定する。"""
        fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
        fake_forge.get_merged_pr_timestamp.return_value = "2026-07-26T10:00:00Z"
        fake_forge.get_issue_last_reopened_at.return_value = None
        fake_forge.is_current_branch_tip_merged_into.return_value = False
        mock_ensure_pr.return_value = 777

        res = process_parent_completion(100, apply=True, forge=fake_forge)

        fake_forge.close_issue.assert_not_called()
        mock_ensure_pr.assert_called_once_with(
            100, forge=fake_forge, children=ANY, summaries=ANY, open_prs=ANY
        )
        assert res == _expected({"status": "final_pr_ready", "pr_number": 777})

    def test_does_not_close_when_tip_verification_fails_for_unknown_reason(
        self, fake_forge: MagicMock
    ):
        """404以外の理由でtip検証自体が失敗した場合はfail closedとし、
        マージ未確認のまま次cycleへ持ち越す。"""
        fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
        fake_forge.get_merged_pr_timestamp.return_value = "2026-07-26T10:00:00Z"
        fake_forge.get_issue_last_reopened_at.return_value = None
        fake_forge.is_current_branch_tip_merged_into.side_effect = (
            subprocess.CalledProcessError(
                1, ["gh", "api"], stderr="gh: rate limit exceeded"
            )
        )

        process_parent_completion(100, apply=True, forge=fake_forge)

        fake_forge.branch_exists.assert_not_called()
        fake_forge.close_issue.assert_not_called()

    @patch(
        "orchestune.integrator.parent_completion.ensure_parent_final_pr", autospec=True
    )
    def test_does_not_close_when_reopened_after_last_merge(
        self, mock_ensure_pr, fake_forge: MagicMock
    ):
        """#276 P1 Reproducer: 親Issueが再openされた直後、まだ新しい子Issue
        や新commitが何も追加されていない状態でも、reopen後にマージされた
        ものが何もなければ即再closeしてはならない。"""
        fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
        fake_forge.get_merged_pr_timestamp.return_value = "2026-07-26T10:00:00Z"
        fake_forge.get_issue_last_reopened_at.return_value = "2026-07-27T00:00:00Z"
        mock_ensure_pr.return_value = 777

        res = process_parent_completion(100, apply=True, forge=fake_forge)

        fake_forge.close_issue.assert_not_called()
        mock_ensure_pr.assert_called_once_with(
            100, forge=fake_forge, children=ANY, summaries=ANY, open_prs=ANY
        )
        assert res == _expected({"status": "final_pr_ready", "pr_number": 777})

    def test_closes_when_merge_happened_after_reopen(self, fake_forge: MagicMock):
        """reopen後に実際にマージされた場合は通常通りcloseする（回帰確認）。"""
        fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
        fake_forge.get_issue_last_reopened_at.return_value = "2026-07-26T00:00:00Z"
        fake_forge.get_merged_pr_timestamp.return_value = "2026-07-27T00:00:00Z"
        fake_forge.is_current_branch_tip_merged_into.return_value = True
        fake_forge.get_issue_state.return_value = "OPEN"

        res = process_parent_completion(100, apply=True, forge=fake_forge)

        fake_forge.close_issue.assert_called_once_with(100, "completed", comment=ANY)
        assert res == _expected({"status": "parent_closed", "parent_issue_number": 100})

    @patch(
        "orchestune.integrator.parent_completion.ensure_parent_final_pr", autospec=True
    )
    def test_does_not_close_when_merged_at_equals_reopened_at(
        self, mock_ensure_pr, fake_forge: MagicMock
    ):
        """#276 P1 Reproducer(境界): GitHubのタイムスタンプは秒精度のため、
        最終マージによるcloseとその直後のreopenが同一秒に記録されうる。
        同値は「reopen後にマージされた」証拠にならないため、fail closed
        でcloseを見送らなければならない。"""
        fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
        fake_forge.get_merged_pr_timestamp.return_value = "2026-07-27T00:00:00Z"
        fake_forge.get_issue_last_reopened_at.return_value = "2026-07-27T00:00:00Z"
        mock_ensure_pr.return_value = 777

        res = process_parent_completion(100, apply=True, forge=fake_forge)

        fake_forge.is_current_branch_tip_merged_into.assert_not_called()
        fake_forge.close_issue.assert_not_called()
        mock_ensure_pr.assert_called_once_with(
            100, forge=fake_forge, children=ANY, summaries=ANY, open_prs=ANY
        )
        assert res == _expected({"status": "final_pr_ready", "pr_number": 777})

    @patch(
        "orchestune.integrator.parent_completion.ensure_parent_final_pr", autospec=True
    )
    def test_does_not_close_when_branch_still_exists_despite_tip_check_404(
        self, mock_ensure_pr, fake_forge: MagicMock
    ):
        """#276 P2 Reproducer: is_current_branch_tip_merged_intoが404で失敗
        しても、branch_existsで真に存在すると確認できた場合（compare呼び出し
        側の404など）はhistorical記録を信頼せず、closeしない。"""
        fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
        fake_forge.get_merged_pr_timestamp.return_value = "2026-07-26T10:00:00Z"
        fake_forge.get_issue_last_reopened_at.return_value = None
        fake_forge.is_current_branch_tip_merged_into.side_effect = (
            subprocess.CalledProcessError(
                1, ["gh", "api"], stderr="gh: Not Found (HTTP 404)"
            )
        )
        fake_forge.branch_exists.return_value = True
        mock_ensure_pr.return_value = 777

        res = process_parent_completion(100, apply=True, forge=fake_forge)

        fake_forge.branch_exists.assert_called_once_with("parent/issue-100")
        fake_forge.close_issue.assert_not_called()
        mock_ensure_pr.assert_called_once_with(
            100, forge=fake_forge, children=ANY, summaries=ANY, open_prs=ANY
        )
        assert res == _expected({"status": "final_pr_ready", "pr_number": 777})

    @patch(
        "orchestune.integrator.parent_completion.ensure_parent_final_pr", autospec=True
    )
    def test_does_not_close_when_branch_existence_check_itself_fails(
        self, mock_ensure_pr, fake_forge: MagicMock
    ):
        """branch存在確認自体が例外で失敗した場合もfail closedとする。"""
        fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
        fake_forge.get_merged_pr_timestamp.return_value = "2026-07-26T10:00:00Z"
        fake_forge.get_issue_last_reopened_at.return_value = None
        fake_forge.is_current_branch_tip_merged_into.side_effect = (
            subprocess.CalledProcessError(
                1, ["gh", "api"], stderr="gh: Not Found (HTTP 404)"
            )
        )
        fake_forge.branch_exists.side_effect = RuntimeError("boom")
        mock_ensure_pr.return_value = 777

        res = process_parent_completion(100, apply=True, forge=fake_forge)

        fake_forge.close_issue.assert_not_called()
        mock_ensure_pr.assert_called_once_with(
            100, forge=fake_forge, children=ANY, summaries=ANY, open_prs=ANY
        )
        assert res == _expected({"status": "final_pr_ready", "pr_number": 777})


class TestProcessParentCompletionWithFakeForge:
    """#291: `mock.patch`によるグローバルなクラスメソッド差し替えではなく、
    `forge`引数への注入だけでテストが書けることを示す。"""

    def test_waits_on_open_children_using_injected_fake_forge(
        self, fake_forge: MagicMock
    ):
        fake_forge.list_sub_issues.return_value = [_issue(101, "OPEN")]

        res = process_parent_completion(100, apply=True, forge=fake_forge)

        assert res == _expected(
            {"status": "waiting_on_children", "open_children": [101]}
        )
        fake_forge.list_sub_issues.assert_called_once_with(100)
        fake_forge.get_merged_pr_timestamp.assert_not_called()
        fake_forge.close_issue.assert_not_called()

    def test_sees_metadata_only_children_not_natively_linked(
        self, fake_forge: MagicMock
    ):
        """#485 review (P1): a child created without a native sub-issue
        link (relationship writes were unavailable) must still block
        completion, or the parent could be closed/final-PR'd while that
        child is still open."""
        fake_forge.list_sub_issues.return_value = []
        fake_forge.find_issues_by_parent_metadata.return_value = [
            IssueRecord(
                number=101,
                title="Issue 101",
                body="```yaml\nparent_issue_number: 100\n```\n",
                labels=(),
                created_at="2026-07-13T00:00:00Z",
                state="OPEN",
            )
        ]

        res = process_parent_completion(100, apply=True, forge=fake_forge)

        assert res == _expected(
            {"status": "waiting_on_children", "open_children": [101]}
        )

    @patch(
        "orchestune.integrator.parent_completion.ensure_parent_final_pr", autospec=True
    )
    def test_creates_final_pr_even_if_parent_issue_itself_in_children(
        self, mock_ensure_pr, fake_forge: MagicMock
    ):
        """万一childrenに親Issue自身が混入した場合でも、open_childrenとして
        判定されず最終PRが作成されること（多重防御）。"""
        fake_forge.get_merged_pr_timestamp.return_value = None
        fake_forge.list_sub_issues.return_value = [
            _issue(101, "CLOSED"),
            _issue(100, "OPEN"),
        ]
        mock_ensure_pr.return_value = 777

        res = process_parent_completion(100, apply=True, forge=fake_forge)

        mock_ensure_pr.assert_called_once()
        passed_children = mock_ensure_pr.call_args[1]["children"]
        assert [c.number for c in passed_children] == [101]
        assert res == _expected({"status": "final_pr_ready", "pr_number": 777})


def _final_pr(body: str = "Parent issue: #100\n") -> PrRecord:
    return PrRecord(
        number=321,
        head_ref="parent/issue-100",
        changed_files=(),
        base_ref="main",
        is_cross_repository=False,
        title="Integrate parent issue #100 into main",
        body=body,
    )


class TestPendingFinalPr:
    """#814: 最終PR作成後に子Issueが追加された場合の保留表示と復帰。"""

    def test_waiting_path_marks_the_open_final_pr_pending(self, fake_forge: MagicMock):
        fake_forge.list_sub_issues.return_value = [
            _issue(101, "CLOSED"),
            _issue(102, "OPEN"),
        ]
        fake_forge.list_open_prs.return_value = [_final_pr()]

        res = process_parent_completion(100, apply=True, forge=fake_forge)

        assert res == _expected(
            {"status": "waiting_on_children", "open_children": [102]}
        )
        fake_forge.create_pull_request.assert_not_called()
        body = fake_forge.update_pull_request.call_args.kwargs["body"]
        assert "⚠️ 未完了の子Issue #102 があります。" in body

    @patch(
        "orchestune.integrator.parent_completion.mark_parent_final_pr_pending",
        autospec=True,
    )
    @patch(
        "orchestune.integrator.parent_completion.load_and_migrate_parent_final_pr",
        autospec=True,
    )
    def test_unsafe_legacy_pr_is_not_marked_pending(
        self, mock_migrate_legacy_pr, mock_mark_pending, fake_forge: MagicMock
    ):
        """legacy参照を安全化できないPRは、保留表示より先にunsafeとして報告する。"""
        fake_forge.list_sub_issues.return_value = [_issue(101, "OPEN")]
        mock_migrate_legacy_pr.side_effect = ParentFinalPrMigrationError(
            321, RuntimeError("transient API failure")
        )

        res = process_parent_completion(100, apply=True, forge=fake_forge)

        assert res["status"] == "unsafe_final_pr"
        mock_mark_pending.assert_not_called()

    def test_human_merge_while_pending_leads_to_a_new_final_pr(
        self, fake_forge: MagicMock
    ):
        """保留中に人間が最終PRをマージしても親は閉じず、補修が親ブランチへ
        統合された後（tipがmain未到達）に新しい最終PRが作られる。"""
        fake_forge.get_merged_pr_timestamp.return_value = "2026-10-17T10:00:00Z"
        fake_forge.get_issue_last_reopened_at.return_value = None
        fake_forge.list_open_prs.return_value = []
        fake_forge.list_sub_issues.return_value = [
            _issue(101, "CLOSED"),
            _issue(102, "OPEN"),
        ]

        first = process_parent_completion(100, apply=True, forge=fake_forge)

        assert first == _expected(
            {"status": "waiting_on_children", "open_children": [102]}
        )
        fake_forge.close_issue.assert_not_called()

        fake_forge.list_sub_issues.return_value = [
            _issue(101, "CLOSED"),
            _issue(102, "CLOSED"),
        ]
        fake_forge.is_current_branch_tip_merged_into.return_value = False
        fake_forge.create_pull_request.return_value = 777

        second = process_parent_completion(100, apply=True, forge=fake_forge)

        assert second == _expected({"status": "final_pr_ready", "pr_number": 777})
        fake_forge.close_issue.assert_not_called()
        assert (
            fake_forge.create_pull_request.call_args.kwargs["head"]
            == "parent/issue-100"
        )


class TestParentBranchState:
    """#814: 親ブランチのマージ判定はL2の`parent_branch_state`が持つ。"""

    def test_unmerged_without_a_merged_pr_record(self, fake_forge: MagicMock):
        fake_forge.get_merged_pr_timestamp.return_value = None

        assert (
            is_current_parent_branch_merged("parent/issue-100", 100, fake_forge)
            is False
        )

    @patch(
        "orchestune.integrator.parent_completion.is_current_parent_branch_merged",
        autospec=True,
        return_value=False,
    )
    def test_parent_completion_uses_the_shared_check(
        self, mock_merged, fake_forge: MagicMock
    ):
        fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
        fake_forge.create_pull_request.return_value = 777

        process_parent_completion(100, apply=True, forge=fake_forge)

        mock_merged.assert_called_once_with("parent/issue-100", 100, fake_forge)


def test_acceptance_dry_run_has_no_forge_reads():
    forge = MagicMock()
    result = process_parent_completion(100, False, forge)
    assert result["final_acceptance_review"]["status"] == "skipped_dry_run"
    assert forge.mock_calls == []


def test_acceptance_shares_one_summary_snapshot(fake_forge):
    from orchestune.integrator.final_pr_body import ChildSummary

    children = [_issue(102, "CLOSED"), _issue(101, "CLOSED"), _issue(100, "CLOSED")]
    summaries = [ChildSummary(101, "Task"), ChildSummary(102, "Task")]
    fake_forge.list_sub_issues.return_value = children
    fake_forge.get_merged_pr_timestamp.return_value = None
    with (
        patch(
            "orchestune.integrator.parent_completion.collect_child_summaries",
            return_value=summaries,
        ) as collect,
        patch(
            "orchestune.integrator.parent_completion.ensure_parent_final_pr",
            return_value=777,
        ) as ensure,
        patch(
            "orchestune.integrator.parent_completion.request_final_acceptance_review",
            return_value={"status": "posted"},
        ) as request,
    ):
        result = process_parent_completion(
            100, True, fake_forge, final_acceptance_reviewer="claude"
        )
    assert [child.number for child in collect.call_args.args[2]] == [101, 102]
    assert ensure.call_args.kwargs["summaries"] is summaries
    assert request.call_args.kwargs["summaries"] is summaries
    assert result["status"] == "final_pr_ready"
    assert result["final_acceptance_review"]["status"] == "posted"


@pytest.mark.parametrize(
    ("mode", "reviewer", "status"),
    [
        ("off", "claude", "skipped_off"),
        ("advisory", None, "reviewer_unresolved"),
    ],
)
def test_acceptance_skips_without_request_reads(fake_forge, mode, reviewer, status):
    fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
    fake_forge.get_merged_pr_timestamp.return_value = None
    with (
        patch(
            "orchestune.integrator.parent_completion.ensure_parent_final_pr",
            return_value=777,
        ),
        patch(
            "orchestune.integrator.parent_completion.request_final_acceptance_review"
        ) as request,
    ):
        result = process_parent_completion(
            100,
            True,
            fake_forge,
            final_acceptance_review=mode,
            final_acceptance_reviewer=reviewer,
        )
    request.assert_not_called()
    assert result["final_acceptance_review"]["status"] == status


def test_acceptance_failure_keeps_ready_pr(fake_forge):
    fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
    fake_forge.get_merged_pr_timestamp.return_value = None
    with (
        patch(
            "orchestune.integrator.parent_completion.ensure_parent_final_pr",
            return_value=777,
        ),
        patch(
            "orchestune.integrator.parent_completion.request_final_acceptance_review",
            side_effect=RuntimeError("boom"),
        ),
    ):
        result = process_parent_completion(
            100, True, fake_forge, final_acceptance_reviewer="claude"
        )
    assert result["status"] == "final_pr_ready" and result["pr_number"] == 777
    assert result["final_acceptance_review"]["status"] == "failed"


def test_prepare_final_pr_stops_on_merge_conflict_and_notifies_issue(
    fake_forge, monkeypatch: pytest.MonkeyPatch
):
    fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
    fake_forge.get_merged_pr_timestamp.return_value = None
    fake_forge.list_comments.return_value = []

    ensure_pr = MagicMock()
    request_review = MagicMock()
    monkeypatch.setattr(
        parent_completion,
        "probe_merge_conflicts",
        lambda base, head, **kwargs: MergeProbeResult(
            MergeProbeStatus.conflict, ("conftest.py",), "conflict"
        ),
    )
    monkeypatch.setattr(parent_completion, "ensure_parent_final_pr", ensure_pr)
    monkeypatch.setattr(
        parent_completion, "request_final_acceptance_review", request_review
    )

    result = process_parent_completion(
        100, True, fake_forge, final_acceptance_reviewer="claude"
    )

    ensure_pr.assert_not_called()
    request_review.assert_not_called()
    assert result["status"] == "final_pr_conflict"
    assert result["conflicting_files"] == ["conftest.py"]
    assert result["final_acceptance_review"] == {
        "status": "not_applicable",
        "reason": "final_pr_conflict",
    }
    fake_forge.add_comment.assert_called_once()
    comment_args = fake_forge.add_comment.call_args[0]
    assert comment_args[0] == 100
    assert "<!-- orchestune:notice:final-pr-base-conflict -->" in comment_args[1]
    assert "conftest.py" in comment_args[1]


def test_prepare_final_pr_conflict_notice_dedup(
    fake_forge, monkeypatch: pytest.MonkeyPatch
):
    fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
    fake_forge.get_merged_pr_timestamp.return_value = None

    # First call posts the comment
    fake_forge.list_comments.return_value = []
    monkeypatch.setattr(
        parent_completion,
        "probe_merge_conflicts",
        lambda base, head, **kwargs: MergeProbeResult(
            MergeProbeStatus.conflict, ("conftest.py",), "conflict"
        ),
    )
    monkeypatch.setattr(parent_completion, "ensure_parent_final_pr", MagicMock())

    res1 = process_parent_completion(100, True, fake_forge)
    assert res1["status"] == "final_pr_conflict"
    assert fake_forge.add_comment.call_count == 1
    posted_body = fake_forge.add_comment.call_args[0][1]

    # Second call with the same notice already in comments
    fake_forge.list_comments.return_value = [{"body": posted_body}]
    fake_forge.add_comment.reset_mock()

    res2 = process_parent_completion(100, True, fake_forge)
    assert res2["status"] == "final_pr_conflict"
    fake_forge.add_comment.assert_not_called()


def test_prepare_final_pr_conflict_does_not_update_existing_pr(
    fake_forge, monkeypatch: pytest.MonkeyPatch
):
    fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
    fake_forge.get_merged_pr_timestamp.return_value = None
    fake_forge.list_open_prs.return_value = [
        PrRecord(
            number=777,
            head_ref="parent/issue-100",
            changed_files=(),
            title="Final PR",
            body="Existing body",
            state="OPEN",
            head_sha="sha1",
            base_ref="main",
        )
    ]

    ensure_pr = MagicMock()
    monkeypatch.setattr(
        parent_completion,
        "probe_merge_conflicts",
        lambda base, head, **kwargs: MergeProbeResult(
            MergeProbeStatus.conflict, ("foo.py",), "conflict"
        ),
    )
    monkeypatch.setattr(parent_completion, "ensure_parent_final_pr", ensure_pr)

    result = process_parent_completion(100, True, fake_forge)

    assert result["status"] == "final_pr_conflict"
    ensure_pr.assert_not_called()
    fake_forge.update_pull_request.assert_not_called()


def test_prepare_final_pr_conflict_then_clean_resolves_notice(
    fake_forge, monkeypatch: pytest.MonkeyPatch
):
    fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
    fake_forge.get_merged_pr_timestamp.return_value = None
    # Prior conflict notice in comments
    fake_forge.list_comments.return_value = [
        {"body": "<!-- orchestune:notice:final-pr-base-conflict -->\nPrior conflict"}
    ]

    monkeypatch.setattr(
        parent_completion,
        "probe_merge_conflicts",
        lambda base, head, **kwargs: MergeProbeResult(MergeProbeStatus.clean, (), ""),
    )
    monkeypatch.setattr(
        parent_completion,
        "ensure_parent_final_pr",
        MagicMock(return_value=777),
    )

    result = process_parent_completion(100, True, fake_forge)

    assert result["status"] == "final_pr_ready"
    assert result["pr_number"] == 777
    # Resolution notice posted
    fake_forge.add_comment.assert_called_once()
    comment_args = fake_forge.add_comment.call_args[0]
    assert comment_args[0] == 100
    assert "<!-- orchestune:notice:final-pr-base-conflict -->" in comment_args[1]
    assert "解消" in comment_args[1]


def test_prepare_final_pr_unknown_warns_and_proceeds(
    fake_forge, capsys, monkeypatch: pytest.MonkeyPatch
):
    fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
    fake_forge.get_merged_pr_timestamp.return_value = None

    monkeypatch.setattr(
        parent_completion,
        "probe_merge_conflicts",
        lambda base, head, **kwargs: MergeProbeResult(
            MergeProbeStatus.unknown, (), "simulated fetch failure"
        ),
    )
    monkeypatch.setattr(
        parent_completion,
        "ensure_parent_final_pr",
        MagicMock(return_value=777),
    )

    result = process_parent_completion(100, True, fake_forge)

    assert result["status"] == "final_pr_ready"
    assert result["pr_number"] == 777
    assert result["base_merge_probe"] == "unknown"
    captured = capsys.readouterr()
    assert "Warning" in captured.err
    assert "unknown" in captured.err


class _ParentPrForge:
    def __init__(self, pr: PrRecord | None, children: list[IssueRecord]) -> None:
        self.prs = [] if pr is None else [pr]
        self.children = children
        self.events: list[str] = []
        self.updates: list[str] = []

    def list_open_prs(self, **kwargs: object) -> list[PrRecord]:
        self.events.append(f"list:{kwargs.get('include_files')}")
        return list(self.prs)

    def update_pull_request(self, number: int, title: str, body: str) -> None:
        self.events.append("update")
        self.updates.append(body)
        self.prs = [
            PrRecord(
                number=pr.number,
                head_ref=pr.head_ref,
                changed_files=pr.changed_files,
                base_ref=pr.base_ref,
                is_cross_repository=pr.is_cross_repository,
                title=title,
                body=body,
            )
            if pr.number == number
            else pr
            for pr in self.prs
        ]

    def list_sub_issues(self, _parent: int) -> list[IssueRecord]:
        self.events.append("children")
        return list(self.children)

    def find_issues_by_parent_metadata(self, _parent: int) -> list[IssueRecord]:
        self.events.append("metadata")
        return []

    def list_prs(self, **_kwargs: object) -> list[PrRecord]:
        self.events.append("summaries")
        raise RuntimeError("summary down")


def test_open_child_without_migration_lists_open_prs_once() -> None:
    forge = _ParentPrForge(_final_pr(), [_issue(101, "OPEN")])

    res = process_parent_completion(100, apply=True, forge=cast(Forge, forge))

    assert res["status"] == "waiting_on_children"
    assert forge.events == ["list:False", "children", "metadata", "summaries"]
    assert forge.updates == []


def test_missing_final_pr_does_not_list_again_or_write() -> None:
    forge = _ParentPrForge(None, [_issue(101, "OPEN")])

    res = process_parent_completion(100, apply=True, forge=cast(Forge, forge))

    assert res["status"] == "waiting_on_children"
    assert forge.events == ["list:False", "children", "metadata"]
    assert forge.updates == []


def test_migration_precedes_children_and_rereads_before_pending() -> None:
    forge = _ParentPrForge(_final_pr("Closes #100\nkept\n"), [_issue(101, "OPEN")])

    res = process_parent_completion(100, apply=True, forge=cast(Forge, forge))

    assert res["status"] == "waiting_on_children"
    assert forge.events == [
        "list:False",
        "update",
        "children",
        "metadata",
        "list:False",
        "summaries",
    ]
    assert forge.updates == ["Parent issue: #100\nkept\n"]
    assert forge.prs[0].body == "Parent issue: #100\nkept\n"


def test_migration_failure_skips_child_discovery_and_pending() -> None:
    forge = _ParentPrForge(_final_pr("Closes #100\n"), [_issue(101, "OPEN")])

    def _fail(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("transient API failure")

    forge.update_pull_request = _fail  # type: ignore[method-assign]

    res = process_parent_completion(100, apply=True, forge=cast(Forge, forge))

    assert res["status"] == "unsafe_final_pr"
    assert forge.events == ["list:False"]


class TestC6bGuardedFinalPrMerge:
    """Issue #2621 (C6b): fail-closed final PR conditional merge state machine."""

    @staticmethod
    def _generation(
        *,
        main_sha: str = "1" * 40,
        pr_head_sha: str = "2" * 40,
        evidence_digest: str = "a" * 64,
        expected_set_digest: str = "b" * 64,
        publication_generation: int = 1,
    ) -> parent_completion.FinalPrValidationGeneration:
        return parent_completion.FinalPrValidationGeneration(
            repo="Saltmu/orchestune",
            target_ref="refs/heads/main",
            main_sha=main_sha,
            pr_head_sha=pr_head_sha,
            candidate_id=f"cand-{main_sha[:8]}-{pr_head_sha[:8]}",
            evidence_digest=evidence_digest,
            expected_set_digest=expected_set_digest,
            publication_generation=publication_generation,
            mechanism="ruleset-strict+match-head+evidence-gate",
        )

    def test_merged_pr_without_verified_evidence_never_closes_parent(
        self, fake_forge: MagicMock
    ) -> None:
        from orchestune.integrator.parent_branch_state import VerifiedMergeState

        fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
        fake_forge.get_merged_pr_timestamp.return_value = "2026-12-27T10:00:00Z"
        fake_forge.get_issue_last_reopened_at.return_value = None
        fake_forge.is_current_branch_tip_merged_into.return_value = True
        fake_forge.get_issue_state.return_value = "OPEN"

        gen = self._generation()
        unverified = VerifiedMergeState(
            state="MERGED_EVIDENCE_PENDING",
            generation=gen.fingerprint(),
            evidence_verified=False,
        )

        res = process_parent_completion(
            100,
            apply=True,
            forge=fake_forge,
            expected_generation=gen.fingerprint(),
            verified_merge=unverified,
        )

        fake_forge.close_issue.assert_not_called()
        assert res["status"] == "merge_unverified"

    def test_merged_pr_with_generation_mismatch_never_closes_parent(
        self, fake_forge: MagicMock
    ) -> None:
        from orchestune.integrator.parent_branch_state import VerifiedMergeState

        fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
        fake_forge.get_merged_pr_timestamp.return_value = "2026-12-27T10:00:00Z"
        fake_forge.get_issue_last_reopened_at.return_value = None
        fake_forge.is_current_branch_tip_merged_into.return_value = True
        fake_forge.get_issue_state.return_value = "OPEN"

        gen_old = self._generation(evidence_digest="a" * 64)
        gen_new = self._generation(evidence_digest="c" * 64)
        mismatched = VerifiedMergeState(
            state="MERGED_VERIFIED",
            generation=gen_old.fingerprint(),
            evidence_verified=True,
        )

        res = process_parent_completion(
            100,
            apply=True,
            forge=fake_forge,
            expected_generation=gen_new.fingerprint(),
            verified_merge=mismatched,
        )

        fake_forge.close_issue.assert_not_called()
        assert res["status"] == "merge_unverified"

    def test_merged_pr_with_verified_evidence_and_matching_generation_closes_once(
        self, fake_forge: MagicMock
    ) -> None:
        from orchestune.integrator.parent_branch_state import VerifiedMergeState

        fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
        fake_forge.get_merged_pr_timestamp.return_value = "2026-12-27T10:00:00Z"
        fake_forge.get_issue_last_reopened_at.return_value = None
        fake_forge.is_current_branch_tip_merged_into.return_value = True
        fake_forge.get_issue_state.return_value = "OPEN"

        gen = self._generation()
        verified = VerifiedMergeState(
            state="MERGED_VERIFIED",
            generation=gen.fingerprint(),
            evidence_verified=True,
        )

        res = process_parent_completion(
            100,
            apply=True,
            forge=fake_forge,
            expected_generation=gen.fingerprint(),
            verified_merge=verified,
        )

        fake_forge.close_issue.assert_called_once_with(100, "completed", comment=ANY)
        assert res["status"] == "parent_closed"

    @pytest.mark.parametrize(
        ("override", "expected_reason"),
        [
            ({"target_supported": False}, "target_environment_not_supported"),
            ({"capabilities_ok": False}, "merge_capabilities_unavailable"),
            ({"queue_lock_held": False}, "queue_lock_lost"),
            ({"required_checks_passed": False}, "required_checks_not_passed"),
        ],
    )
    def test_fail_closed_gates_block_merge(
        self, fake_forge: MagicMock, override: dict, expected_reason: str
    ) -> None:
        gen = self._generation()
        record = parent_completion.FinalPrMergeRecord(
            pr_number=55,
            base_branch="main",
            state=parent_completion.FinalPrMergeState.VALIDATED,
            generation=gen,
        )
        ctx_kwargs: dict = {
            "target_supported": True,
            "current_generation": gen,
            "expected_generation_fingerprint": gen.fingerprint(),
            "operation_id": "op-55-1",
            "capabilities_ok": True,
            "required_checks_passed": True,
            "queue_lock_held": True,
        }
        ctx_kwargs.update(override)
        ctx = parent_completion.GuardedMergeContext(**ctx_kwargs)

        updated = parent_completion.advance_final_pr_merge_state(
            record, ctx, fake_forge
        )

        fake_forge.merge_pull_request.assert_not_called()
        assert updated.state == parent_completion.FinalPrMergeState.HELD
        assert updated.hold_reason == expected_reason

    @pytest.mark.parametrize(
        "change",
        [
            {"main_sha": "9" * 40},
            {"pr_head_sha": "8" * 40},
            {"evidence_digest": "f" * 64},
            {"publication_generation": 2},
        ],
    )
    def test_generation_change_invalidates_and_consumes_budget(
        self, fake_forge: MagicMock, change: dict
    ) -> None:
        gen1 = self._generation()
        gen2 = self._generation(**change)
        record = parent_completion.FinalPrMergeRecord(
            pr_number=55,
            base_branch="main",
            state=parent_completion.FinalPrMergeState.VALIDATED,
            generation=gen1,
            invalidation_budget=parent_completion.InvalidationBudget(
                lineage_key="pr-55-main", count=0, limit=2
            ),
        )
        ctx = parent_completion.GuardedMergeContext(
            target_supported=True,
            current_generation=gen2,
            expected_generation_fingerprint=gen1.fingerprint(),
            operation_id="op-55-1",
            capabilities_ok=True,
            required_checks_passed=True,
            queue_lock_held=True,
        )

        updated = parent_completion.advance_final_pr_merge_state(
            record, ctx, fake_forge
        )

        fake_forge.merge_pull_request.assert_not_called()
        assert updated.state == parent_completion.FinalPrMergeState.INVALIDATED
        assert updated.invalidation_budget is not None
        assert updated.invalidation_budget.count == 1
        assert updated.invalidation_budget.previous_generation == gen1.fingerprint()
        assert updated.invalidation_budget.current_generation == gen2.fingerprint()

    def test_invalidation_budget_exhaustion_holds_without_reset(
        self, fake_forge: MagicMock
    ) -> None:
        gen1 = self._generation()
        gen2 = self._generation(main_sha="9" * 40)
        record = parent_completion.FinalPrMergeRecord(
            pr_number=55,
            base_branch="main",
            state=parent_completion.FinalPrMergeState.VALIDATED,
            generation=gen1,
            invalidation_budget=parent_completion.InvalidationBudget(
                lineage_key="pr-55-main", count=1, limit=2
            ),
        )
        ctx = parent_completion.GuardedMergeContext(
            target_supported=True,
            current_generation=gen2,
            expected_generation_fingerprint=gen1.fingerprint(),
            operation_id="op-55-2",
            capabilities_ok=True,
            required_checks_passed=True,
            queue_lock_held=True,
        )

        updated = parent_completion.advance_final_pr_merge_state(
            record, ctx, fake_forge
        )

        fake_forge.merge_pull_request.assert_not_called()
        assert updated.state == parent_completion.FinalPrMergeState.HELD
        assert updated.hold_reason == "invalidation_budget_exhausted"
        assert updated.invalidation_budget is not None
        assert updated.invalidation_budget.count == 2

    def test_validated_merge_persists_checkpoints_before_calling_merge_with_match_head(
        self, fake_forge: MagicMock
    ) -> None:
        persisted: list[parent_completion.FinalPrMergeState] = []

        def _store(rec: parent_completion.FinalPrMergeRecord) -> None:
            persisted.append(rec.state)

        gen = self._generation()
        record = parent_completion.FinalPrMergeRecord(
            pr_number=55,
            base_branch="main",
            state=parent_completion.FinalPrMergeState.VALIDATED,
            generation=gen,
        )
        ctx = parent_completion.GuardedMergeContext(
            target_supported=True,
            current_generation=gen,
            expected_generation_fingerprint=gen.fingerprint(),
            operation_id="op-55-ok",
            capabilities_ok=True,
            required_checks_passed=True,
            queue_lock_held=True,
            record_store=_store,
        )

        updated = parent_completion.advance_final_pr_merge_state(
            record, ctx, fake_forge
        )

        fake_forge.merge_pull_request.assert_called_once_with(
            55, match_head_commit=gen.pr_head_sha
        )
        assert persisted == [
            parent_completion.FinalPrMergeState.MERGE_AUTHORIZED,
            parent_completion.FinalPrMergeState.MERGE_PENDING,
            parent_completion.FinalPrMergeState.MERGED_EVIDENCE_PENDING,
        ]
        assert (
            updated.state == parent_completion.FinalPrMergeState.MERGED_EVIDENCE_PENDING
        )
        assert updated.operation_id == "op-55-ok"

    def test_merge_timeout_transitions_to_merge_unknown_without_retry(
        self, fake_forge: MagicMock
    ) -> None:
        fake_forge.merge_pull_request.side_effect = TimeoutError("lost response")
        gen = self._generation()
        record = parent_completion.FinalPrMergeRecord(
            pr_number=55,
            base_branch="main",
            state=parent_completion.FinalPrMergeState.VALIDATED,
            generation=gen,
        )
        ctx = parent_completion.GuardedMergeContext(
            target_supported=True,
            current_generation=gen,
            expected_generation_fingerprint=gen.fingerprint(),
            operation_id="op-55-timeout",
            capabilities_ok=True,
            required_checks_passed=True,
            queue_lock_held=True,
        )

        updated = parent_completion.advance_final_pr_merge_state(
            record, ctx, fake_forge
        )

        assert fake_forge.merge_pull_request.call_count == 1
        assert updated.state == parent_completion.FinalPrMergeState.MERGE_UNKNOWN
        assert updated.operation_id == "op-55-timeout"

    @pytest.mark.parametrize(
        ("outcome", "expected_state", "expected_verified"),
        [
            (
                "merged_evidence_pending",
                parent_completion.FinalPrMergeState.MERGED_EVIDENCE_PENDING,
                False,
            ),
            (
                "merged_verified",
                parent_completion.FinalPrMergeState.MERGED_VERIFIED,
                True,
            ),
            (
                "unmerged_invalidated",
                parent_completion.FinalPrMergeState.INVALIDATED,
                False,
            ),
            (
                "unknown",
                parent_completion.FinalPrMergeState.MERGE_UNKNOWN,
                False,
            ),
            (
                "mismatch",
                parent_completion.FinalPrMergeState.HELD,
                False,
            ),
        ],
    )
    def test_merge_unknown_reconciles_without_remerging(
        self,
        fake_forge: MagicMock,
        outcome: str,
        expected_state: parent_completion.FinalPrMergeState,
        expected_verified: bool,
    ) -> None:
        gen = self._generation()
        record = parent_completion.FinalPrMergeRecord(
            pr_number=55,
            base_branch="main",
            state=parent_completion.FinalPrMergeState.MERGE_UNKNOWN,
            generation=gen,
            operation_id="op-55-timeout",
        )
        ctx = parent_completion.GuardedMergeContext(
            target_supported=True,
            current_generation=gen,
            expected_generation_fingerprint=gen.fingerprint(),
            operation_id="op-55-timeout",
            capabilities_ok=True,
            required_checks_passed=True,
            queue_lock_held=True,
            reconcile_outcome=outcome,
        )

        updated = parent_completion.advance_final_pr_merge_state(
            record, ctx, fake_forge
        )

        fake_forge.merge_pull_request.assert_not_called()
        assert updated.state == expected_state
        assert updated.evidence_verified is expected_verified

    def test_merged_evidence_pending_promotes_to_verified_without_remerge(
        self, fake_forge: MagicMock
    ) -> None:
        gen = self._generation()
        record = parent_completion.FinalPrMergeRecord(
            pr_number=55,
            base_branch="main",
            state=parent_completion.FinalPrMergeState.MERGED_EVIDENCE_PENDING,
            generation=gen,
            operation_id="op-55-ok",
        )
        ctx = parent_completion.GuardedMergeContext(
            target_supported=True,
            current_generation=gen,
            expected_generation_fingerprint=gen.fingerprint(),
            operation_id="op-55-ok",
            capabilities_ok=True,
            required_checks_passed=True,
            queue_lock_held=True,
            evidence_complete=True,
        )

        updated = parent_completion.advance_final_pr_merge_state(
            record, ctx, fake_forge
        )

        fake_forge.merge_pull_request.assert_not_called()
        assert updated.state == parent_completion.FinalPrMergeState.MERGED_VERIFIED
        assert updated.evidence_verified is True
