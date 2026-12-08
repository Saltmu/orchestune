"""`PrepareTasksStep`: どの`status:done`タスクを統合対象に選ぶか。

依存関係によるトポロジカル順序付け、CLOSED済みタスクの除外、`subtask_id`を
抽出できなかったタスクの通知、依存失敗による後続タスクのブロックを扱う。
"""

from __future__ import annotations

import pytest

from orchestune.integrator import Integrator, IntegratorConfig
from tests.conftest import IntegratorEnv, make_done_issue

pytestmark = pytest.mark.integration

_EMPTY_FOOTPRINT_BODY = "```yaml\n```\n"


class TestDoneTaskSelection:
    def test_closed_done_task_is_included_via_state_all_lookup(
        self, integrator_env: IntegratorEnv
    ):
        issue_a = make_done_issue(1, subtask_id="task-1")
        issue_b = make_done_issue(2, subtask_id="task-2", depends_on=("task-1",))

        def list_side_effect(label, state="open"):
            if label != "status:done":
                return []
            return [issue_a, issue_b] if state == "all" else [issue_b]

        integrator_env.list_issues_by_label.side_effect = list_side_effect

        res = Integrator(IntegratorConfig(parent_issue_number=100, apply=True)).run()

        assert res["status"] == "success"
        assert res["merged"] == ["task-1", "task-2"]

    def test_excludes_tasks_whose_issue_or_parent_is_closed(
        self, integrator_env: IntegratorEnv
    ):
        issue_closed = make_done_issue(1, subtask_id="task-1", state="CLOSED")
        issue_parent_closed = make_done_issue(
            2, subtask_id="task-2", parent={"number": 100, "state": "CLOSED"}
        )
        issue_active = make_done_issue(3, subtask_id="task-3")
        integrator_env.set_done_issues(issue_closed, issue_parent_closed, issue_active)
        integrator_env.create_pull_request.return_value = 888

        res = Integrator(IntegratorConfig(parent_issue_number=100, apply=True)).run()

        assert res["status"] == "success"
        assert res["merged"] == ["task-3"]
        assert res["integration_pr_number"] == 888

        merge_calls = integrator_env.calls_with("merge")
        assert len(merge_calls) == 1
        assert any("task/issue-3-task-3" in arg for arg in merge_calls[0].args[0])


class TestBlockedHumanReviewExclusion:
    """#437 compatibility for legacy Issues with coexisting done/escalation labels.

    Current lifecycle transitions keep those labels separate. These tests retain
    the direct legacy guard; cross-cycle dependencies on a separately escalated
    Issue are covered by `TestSeparateEscalationDependencyState`.
    """

    def test_excludes_task_labeled_blocked_human_review(
        self, integrator_env: IntegratorEnv
    ):
        blocked = make_done_issue(
            1,
            subtask_id="task-1",
            labels=("status:done", "status:blocked-human-review"),
        )
        active = make_done_issue(2, subtask_id="task-2")
        integrator_env.set_done_issues(blocked, active)

        res = Integrator(IntegratorConfig(parent_issue_number=100, apply=True)).run()

        assert res["status"] == "success"
        assert res["merged"] == ["task-2"]
        assert res["blocked"] == ["task-1"]

    def test_all_tasks_blocked_yields_failure_not_silently_dropped(
        self, integrator_env: IntegratorEnv
    ):
        # #437レビュー対応: 唯一の対象タスクがエスカレーション済みの場合、
        # 以前は`PrepareTasksStep`が完全に除外して`no_done_tasks`（＝何も
        # 対象が無かった）を返していたが、これは「ブロックされたタスクが
        # 存在する」ことを覆い隠してしまう。実際にはタスクは存在し統合を
        # 試みてブロックされたため、`failure`として明示的に報告する。
        blocked = make_done_issue(
            1,
            subtask_id="task-1",
            labels=("status:done", "status:blocked-human-review"),
        )
        integrator_env.set_done_issues(blocked)

        res = Integrator(IntegratorConfig(parent_issue_number=100, apply=True)).run()

        assert res["status"] == "failure"
        assert res["blocked"] == ["task-1"]

    def test_stacked_dependent_of_blocked_task_is_also_blocked(
        self, integrator_env: IntegratorEnv
    ):
        # Legacy #437 behavior: task-1 has both done and escalation labels,
        # and task-2 depends on it (its stacked branch may contain task-1's
        # 未マージコミットを既に含んだブランチを持ちうる）が独立にマージ
        # されてしまうと、ブロックしたはずのtask-1の変更が実質的に
        # parent branchへ入ってしまう。task-2も推移的にブロックされ、
        # 一切fetch/mergeを試みてはならない。
        blocked = make_done_issue(
            1,
            subtask_id="task-1",
            labels=("status:done", "status:blocked-human-review"),
        )
        dependent = make_done_issue(2, subtask_id="task-2", depends_on=("task-1",))
        integrator_env.set_done_issues(blocked, dependent, done=[dependent, blocked])

        res = Integrator(IntegratorConfig(parent_issue_number=100, apply=True)).run()

        assert res["status"] == "failure"
        assert res.get("merged", []) == []
        assert sorted(res["blocked"]) == ["task-1", "task-2"]
        assert not [
            call
            for call in integrator_env.run.call_args_list
            if any("task/issue-2-task-2" in a for a in call.args[0])
            and "merge" in call.args[0]
        ]


class TestSeparateEscalationDependencyState:
    def test_done_dependent_is_blocked_by_separately_escalated_issue(
        self, integrator_env: IntegratorEnv
    ):
        from tests.conftest import make_issue

        upstream = make_issue(
            number=1,
            subtask_id="task-1",
            labels=("status:blocked-human-review",),
            footprint=("src/task-1.py",),
        )
        dependent = make_done_issue(2, subtask_id="task-2", depends_on=("task-1",))
        integrator_env.list_issues_by_label.side_effect = (
            lambda label, *args, **kwargs: (
                [dependent]
                if label == "status:done"
                else [upstream]
                if label == "status:blocked-human-review"
                else []
            )
        )

        result = Integrator(IntegratorConfig(parent_issue_number=100, apply=True)).run()

        assert result["status"] == "failure"
        assert result["merged"] == []
        assert result["blocked"] == ["task-2"]
        assert "status:blocked-human-review" in result["blocked_reasons"]["task-2"]
        assert [
            call
            for call in integrator_env.run.call_args_list
            if any("task/issue-2-task-2" in arg for arg in call.args[0])
        ] == []


class TestUnparsableDoneTask:
    """#54: Footprint YAMLから`subtask_id`を抽出できなかった`status:done`タスクが、
    警告もなく黙って処理対象から消えていた不具合の回帰テスト。"""

    def test_flagged_not_silently_dropped(self, integrator_env: IntegratorEnv):
        issue = make_done_issue(7, body=_EMPTY_FOOTPRINT_BODY)
        integrator_env.set_done_issues(issue)

        res = Integrator(IntegratorConfig(parent_issue_number=100, apply=True)).run()

        assert res["status"] == "no_done_tasks"
        assert res["unparsable_done_issues"] == [7]
        integrator_env.add_comment.assert_called_once()
        assert integrator_env.add_comment.call_args[0][0] == 7
        # #2331: NO_DONE_TASKS でも孤立した一時統合 PR の有無だけは確認する（タスク解決や統合PR作成には進まない）。
        integrator_env.list_open_prs.assert_called_once_with(include_files=False)
        integrator_env.create_pull_request.assert_not_called()

    def test_a_timed_out_flag_comment_is_an_unknown_write_that_holds(
        self, integrator_env: IntegratorEnv, tmp_path
    ):
        # #820: the comment may have been accepted before gh timed out.
        from orchestune.infra.execution_deadline import ExecutionCommandTimeout

        integrator_env.set_done_issues(make_done_issue(7, body=_EMPTY_FOOTPRINT_BODY))
        integrator_env.add_comment.side_effect = ExecutionCommandTimeout(
            "gh issue", 60, "normal"
        )

        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()

        assert res["status"] == "execution_indeterminate"
        failure = res["execution_failures"][0]
        assert failure["stage"] == "PrepareTasksStep"
        assert failure["side_effect_state"] == "unknown"
        assert (tmp_path / "worktrees" / ".holds").exists()

    def test_the_hold_of_a_timed_out_flag_comment_uses_the_current_generation(
        self, integrator_env: IntegratorEnv, fake_forge, tmp_path
    ):
        # After an earlier successful integration the parent is in generation 2; a hold
        # stamped with generation 1 would be ignored and the comment posted again.
        import json

        from orchestune.infra.execution_deadline import ExecutionCommandTimeout
        from orchestune.integrator.timeout_retry import (
            EVENT_FINISHED,
            EVENT_RESERVED,
            ExecutionEvent,
        )

        def event(kind: str, **fields: object) -> None:
            body = ExecutionEvent(
                parent_issue_number=100,
                generation=1,
                attempt_id="old",
                event=kind,
                executed_at="2026-01-01T00:00:00Z",
                **fields,  # type: ignore[arg-type]
            ).render()
            fake_forge.create_issue_comment(100, body)

        event(EVENT_RESERVED, stage="ci")
        event(EVENT_FINISHED, outcome="success", stop_confirmed=True)
        integrator_env.set_done_issues(make_done_issue(7, body=_EMPTY_FOOTPRINT_BODY))
        integrator_env.add_comment.side_effect = ExecutionCommandTimeout(
            "gh issue", 60, "normal"
        )
        config = IntegratorConfig(
            parent_issue_number=100, apply=True, repository_root=tmp_path
        )

        Integrator(config).run()

        (hold_file,) = (tmp_path / "worktrees" / ".holds").glob("*.json")
        assert json.loads(hold_file.read_text())["generation"] == 2

    def test_flagged_alongside_valid_merged_task(self, integrator_env: IntegratorEnv):
        # subtask_idの取れるタスクが他に存在する場合は、そちらは通常通り統合しつつ、
        # 抽出できなかったタスクの存在も結果に残す。
        issue_a = make_done_issue(1, subtask_id="task-1")
        issue_unparsable = make_done_issue(7, body=_EMPTY_FOOTPRINT_BODY)
        integrator_env.set_done_issues(issue_a, issue_unparsable)
        integrator_env.create_pull_request.return_value = 42

        res = Integrator(IntegratorConfig(parent_issue_number=100, apply=True)).run()

        assert res["status"] == "success"
        assert res["merged"] == ["task-1"]
        assert res["unparsable_done_issues"] == [7]
        # issue #7宛のコメントで警告済み（issue #1は統合成功のため対象外）。
        assert any(
            call.args[0] == 7 for call in integrator_env.add_comment.call_args_list
        )


class TestDependencyFailureBlocking:
    """#50: 依存タスクの失敗後も後続タスクをmerge・CIしてしまい、無関係な後続タスクを
    誤って差し戻す不具合の回帰テスト。"""

    def test_dependent_task_is_blocked_not_merged(self, integrator_env: IntegratorEnv):
        # task-2はtask-1に依存、task-3は独立。task-1がmerge conflictで失敗した場合、
        # task-2はfetch/mergeを一切試みずblocked扱いにすべきで、task-3は影響を受けない。
        integrator_env.set_done_issues(
            make_done_issue(1, subtask_id="task-1"),
            make_done_issue(2, subtask_id="task-2", depends_on=("task-1",)),
            make_done_issue(3, subtask_id="task-3"),
        )
        integrator_env.fail_git(
            lambda args: "merge" in args
            and any("task/issue-1-task-1" in a for a in args),
            stderr=b"CONFLICT (content): Merge conflict",
        )

        res = Integrator(IntegratorConfig(parent_issue_number=100, apply=True)).run()

        assert res["status"] == "partial_success"
        assert res["failed"] == ["task-1"]
        assert res["blocked"] == ["task-2"]
        assert res["merged"] == ["task-3"]

        # task-2用のブランチに対するfetch/mergeは一切試みられない。
        assert [
            call
            for call in integrator_env.run.call_args_list
            if any("task/issue-2-task-2" in a for a in call.args[0])
        ] == []

        # 実際に失敗したtask-1（issue 1）のみラベル差し戻し・コメントが行われ、
        # blockedなだけのtask-2（issue 2）のstatus:doneラベルは維持される。
        integrator_env.remove_label.assert_any_call(1, "status:done")
        integrator_env.add_label.assert_called_once_with(1, "status:queued")
        integrator_env.add_comment.assert_called_once()
        assert integrator_env.add_comment.call_args[0][0] == 1

    def test_transitive_dependents_are_blocked(self, integrator_env: IntegratorEnv):
        # task-3 depends_on task-2 depends_on task-1。task-1がCI失敗すると、
        # task-2・task-3の両方がblockedになるべき。
        integrator_env.set_done_issues(
            make_done_issue(1, subtask_id="task-1"),
            make_done_issue(2, subtask_id="task-2", depends_on=("task-1",)),
            make_done_issue(3, subtask_id="task-3", depends_on=("task-2",)),
        )
        integrator_env.fail_git(lambda args: any("local-ci." in arg for arg in args))

        res = Integrator(IntegratorConfig(parent_issue_number=100, apply=True)).run()

        assert res["status"] == "failure"
        assert res["failed"] == ["task-1"]
        assert res["blocked"] == ["task-2", "task-3"]
        assert res["merged"] == []

        # Optimistic batch stages [task-1, task-2, task-3] once, fails CI, and
        # bisects to isolate task-1; task-2 and task-3 are blocked without extra CI.
        ci_calls = [
            call
            for call in integrator_env.run.call_args_list
            if any("local-ci." in a for a in call.args[0])
        ]
        assert len(ci_calls) == 2

        # blockedな2件についてはラベル操作が行われない。
        integrator_env.remove_label.assert_any_call(1, "status:done")
        integrator_env.add_label.assert_called_once_with(1, "status:queued")

    def test_report_distinguishes_own_failure_from_blocked(
        self, integrator_env: IntegratorEnv
    ):
        integrator_env.set_done_issues(
            make_done_issue(1, subtask_id="task-1"),
            make_done_issue(2, subtask_id="task-2", depends_on=("task-1",)),
        )
        integrator_env.fail_git(
            lambda args: "merge" in args
            and any("task/issue-1-task-1" in a for a in args),
            stderr=b"CONFLICT",
        )

        res = Integrator(IntegratorConfig(parent_issue_number=100, apply=True)).run()

        assert "task-1" in res["failed_reasons"]
        assert "task-2" not in res["failed_reasons"]
        assert "task-2" in res["blocked_reasons"]
        assert "task-1" not in res["blocked_reasons"]
        assert "task-1" in res["blocked_reasons"]["task-2"]


class TestOrphanedAttemptCleanupOnNoDoneTasks:
    """#2331: NO_DONE_TASKS 時にも取り残された一時統合 PR を安全にクリーンアップする。"""

    def test_closes_and_deletes_orphaned_fast_path_passed_attempt(
        self, integrator_env: IntegratorEnv, fake_forge, monkeypatch, tmp_path
    ):
        from orchestune.infra.git_cli import ConditionalBranchDeletionResult
        from orchestune.integrator import attempt_cleanup
        from orchestune.integrator.attempt import build_attempt_identity
        from orchestune.models import PrRecord
        from orchestune.review.semantic_gate import (
            ChildSourceRef,
            SemanticReviewPhase,
            SemanticReviewStateV1,
            format_semantic_review_state_marker,
        )

        base_sha = "a" * 40
        head_sha = "b" * 40
        source_sha = "c" * 40
        child = ChildSourceRef(1, "task-1", source_sha)
        identity = build_attempt_identity(100, base_sha, (child,))
        state = SemanticReviewStateV1(
            attempt_id=identity.attempt_id,
            parent_issue_number=100,
            base_sha=base_sha,
            head_sha=head_sha,
            ci_verified_sha=head_sha,
            phase=SemanticReviewPhase.FAST_PATH_PASSED,
            round=0,
            pr_number=2330,
            child_sources=(child,),
        )
        pr = PrRecord(
            number=2330,
            head_ref=identity.temp_branch,
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="OPEN",
            head_sha=head_sha,
            changed_files=(),
        )
        closed_pr = PrRecord(
            number=2330,
            head_ref=identity.temp_branch,
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="CLOSED",
            head_sha=head_sha,
            changed_files=(),
        )
        fake_forge.list_open_prs.return_value = [pr]
        fake_forge.list_comments.return_value = [
            {
                "body": format_semantic_review_state_marker(state),
                "user": {"login": "bot"},
            }
        ]
        fake_forge.get_pull_request.return_value = closed_pr

        deleted: list[tuple[object, str, str]] = []

        def _delete(root, branch, sha):
            deleted.append((root, branch, sha))
            return ConditionalBranchDeletionResult.DELETED

        from datetime import UTC, datetime, timedelta

        from orchestune.integrator.semantic_claim import (
            ClaimResult,
            ClaimStatus,
            PushResult,
            PushStatus,
            SemanticClaim,
        )

        claim_obj = SemanticClaim(
            100,
            "attempt-id",
            "h",
            1,
            datetime.now(UTC) + timedelta(minutes=5),
            "0" * 40,
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "acquire_semantic_claim",
            lambda *a, **kw: ClaimResult(ClaimStatus.ACQUIRED, claim_obj),
        )

        monkeypatch.setattr(
            attempt_cleanup,
            "renew_semantic_claim",
            lambda *a, **kw: PushResult(PushStatus.PUSHED, claim_obj),
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "release_semantic_claim",
            lambda *a, **kw: None,
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "delete_remote_branch_if_matches",
            _delete,
        )
        integrator_env.set_done_issues(
            make_done_issue(1, subtask_id="task-1", state="CLOSED")
        )

        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()

        assert res["status"] == "no_done_tasks"
        fake_forge.close_pull_request.assert_called_once_with(2330)
        assert deleted == [(tmp_path, identity.temp_branch, head_sha)]

    def test_skips_cleanup_when_semantic_operation_is_in_flight(
        self, integrator_env: IntegratorEnv, fake_forge, monkeypatch, tmp_path
    ):
        from orchestune.infra.git_cli import ConditionalBranchDeletionResult
        from orchestune.integrator import attempt_cleanup
        from orchestune.integrator.attempt import build_attempt_identity
        from orchestune.models import PrRecord
        from orchestune.review.semantic_gate import (
            ChildSourceRef,
            SemanticOperationStatus,
            SemanticReviewPhase,
            SemanticReviewStateV1,
            format_semantic_review_state_marker,
        )

        base_sha = "a" * 40
        head_sha = "b" * 40
        child = ChildSourceRef(1, "task-1", "c" * 40)
        identity = build_attempt_identity(100, base_sha, (child,))
        state = SemanticReviewStateV1(
            attempt_id=identity.attempt_id,
            parent_issue_number=100,
            base_sha=base_sha,
            head_sha=head_sha,
            ci_verified_sha=head_sha,
            phase=SemanticReviewPhase.FIX_IN_PROGRESS,
            round=1,
            pr_number=2330,
            child_sources=(child,),
            operation_id="op-1",
            operation_status=SemanticOperationStatus.RUNNING,
        )
        pr = PrRecord(
            number=2330,
            head_ref=identity.temp_branch,
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="OPEN",
            head_sha=head_sha,
            changed_files=(),
        )
        fake_forge.list_open_prs.return_value = [pr]
        fake_forge.list_comments.return_value = [
            {
                "body": format_semantic_review_state_marker(state),
                "user": {"login": "bot"},
            }
        ]
        deleted: list[tuple[object, str, str]] = []

        def _delete(root, branch, sha):
            deleted.append((root, branch, sha))
            return ConditionalBranchDeletionResult.DELETED

        from datetime import UTC, datetime, timedelta

        from orchestune.integrator.semantic_claim import (
            ClaimResult,
            ClaimStatus,
            PushResult,
            PushStatus,
            SemanticClaim,
        )

        claim_obj = SemanticClaim(
            100,
            "attempt-id",
            "h",
            1,
            datetime.now(UTC) + timedelta(minutes=5),
            "0" * 40,
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "acquire_semantic_claim",
            lambda *a, **kw: ClaimResult(ClaimStatus.ACQUIRED, claim_obj),
        )

        monkeypatch.setattr(
            attempt_cleanup,
            "renew_semantic_claim",
            lambda *a, **kw: PushResult(PushStatus.PUSHED, claim_obj),
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "release_semantic_claim",
            lambda *a, **kw: None,
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "delete_remote_branch_if_matches",
            _delete,
        )

        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()

        assert res["status"] == "no_done_tasks"
        fake_forge.close_pull_request.assert_not_called()
        assert deleted == []

    def test_dry_run_does_not_close_or_delete_orphaned_attempt(
        self, integrator_env: IntegratorEnv, fake_forge, monkeypatch, tmp_path
    ):
        from orchestune.integrator import attempt_cleanup
        from orchestune.models import PrRecord

        pr = PrRecord(
            number=2330,
            head_ref="integration/temp-parent-issue-100-abcdef012345",
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="OPEN",
            head_sha="b" * 40,
            changed_files=(),
        )
        fake_forge.list_open_prs.return_value = [pr]
        monkeypatch.setattr(
            attempt_cleanup,
            "delete_remote_branch_if_matches",
            lambda *a: pytest.fail("dry-run must not delete remote branch"),
        )

        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=False, repository_root=tmp_path
            )
        ).run()

        assert res["status"] == "no_done_tasks"
        fake_forge.close_pull_request.assert_not_called()

    def test_cleans_up_orphaned_remote_ci_and_unmarked_attempts_but_holds_corrupt_state(
        self, integrator_env: IntegratorEnv, fake_forge, monkeypatch, tmp_path
    ):
        from orchestune.infra.git_cli import ConditionalBranchDeletionResult
        from orchestune.integrator import attempt_cleanup
        from orchestune.integrator.attempt import (
            RemoteCiAttemptStateV1,
            build_attempt_identity,
            format_remote_ci_state_marker,
        )
        from orchestune.models import PrRecord
        from orchestune.review.semantic_gate import ChildSourceRef

        base_sha = "a" * 40
        head_sha = "b" * 40
        child = ChildSourceRef(1, "task-1", "c" * 40)
        identity_ci = build_attempt_identity(100, base_sha, (child,))
        rstate = RemoteCiAttemptStateV1(
            attempt_id=identity_ci.attempt_id,
            parent_issue_number=100,
            base_sha=base_sha,
            head_sha=head_sha,
            pr_number=2331,
            child_sources=(child,),
            started_at="2026-12-07T00:00:00Z",
        )
        pr_ci = PrRecord(
            number=2331,
            head_ref=identity_ci.temp_branch,
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="OPEN",
            head_sha=head_sha,
            changed_files=(),
        )
        pr_unmarked = PrRecord(
            number=2332,
            head_ref="integration/temp-parent-issue-100-111122223333",
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="OPEN",
            head_sha=head_sha,
            changed_files=(),
        )
        pr_corrupt = PrRecord(
            number=2333,
            head_ref="integration/temp-parent-issue-100-444455556666",
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="OPEN",
            head_sha=head_sha,
            changed_files=(),
        )
        fake_forge.list_open_prs.return_value = [pr_ci, pr_unmarked, pr_corrupt]

        def _comments(pr_num: int):
            if pr_num == 2331:
                return [
                    {
                        "body": format_remote_ci_state_marker(rstate),
                        "user": {"login": "bot"},
                    }
                ]
            if pr_num == 2333:
                return [
                    {
                        "body": "<!-- orchestune:semantic-review-state:v1 {not-json -->",
                        "user": {"login": "bot"},
                    }
                ]
            return []

        fake_forge.list_comments.side_effect = _comments
        fake_forge.get_pull_request.side_effect = lambda num: PrRecord(
            number=num,
            head_ref=f"integration/temp-parent-issue-100-{num}",
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="CLOSED",
            head_sha=head_sha,
            changed_files=(),
        )
        deleted: list[str] = []

        def _delete(_root, branch, _sha):
            deleted.append(branch)
            return ConditionalBranchDeletionResult.DELETED

        from datetime import UTC, datetime, timedelta

        from orchestune.integrator.semantic_claim import (
            ClaimResult,
            ClaimStatus,
            PushResult,
            PushStatus,
            SemanticClaim,
        )

        claim_obj = SemanticClaim(
            100,
            "attempt-id",
            "h",
            1,
            datetime.now(UTC) + timedelta(minutes=5),
            "0" * 40,
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "acquire_semantic_claim",
            lambda *a, **kw: ClaimResult(ClaimStatus.ACQUIRED, claim_obj),
        )

        monkeypatch.setattr(
            attempt_cleanup,
            "renew_semantic_claim",
            lambda *a, **kw: PushResult(PushStatus.PUSHED, claim_obj),
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "release_semantic_claim",
            lambda *a, **kw: None,
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "delete_remote_branch_if_matches",
            _delete,
        )

        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()

        assert res["status"] == "no_done_tasks"
        closed_prs = [
            call.args[0] for call in fake_forge.close_pull_request.call_args_list
        ]
        assert closed_prs == [2331, 2332]
        assert deleted == [identity_ci.temp_branch, pr_unmarked.head_ref]

    def test_merged_pr_or_shared_branch_skips_branch_deletion(
        self, integrator_env: IntegratorEnv, fake_forge, monkeypatch, tmp_path
    ):
        from orchestune.integrator import attempt_cleanup
        from orchestune.models import PrRecord

        head_sha = "b" * 40
        pr_merged = PrRecord(
            number=2334,
            head_ref="integration/temp-parent-issue-100-aaaa11112222",
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="OPEN",
            head_sha=head_sha,
            changed_files=(),
        )
        pr_shared = PrRecord(
            number=2335,
            head_ref="integration/temp-parent-issue-100-bbbb11112222",
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="OPEN",
            head_sha=head_sha,
            changed_files=(),
        )
        other_open = PrRecord(
            number=9999,
            head_ref=pr_shared.head_ref,
            base_ref="main",
            is_cross_repository=False,
            state="OPEN",
            head_sha=head_sha,
            changed_files=(),
        )
        fake_forge.list_open_prs.return_value = [pr_merged, pr_shared]
        fake_forge.get_pull_request.side_effect = lambda num: PrRecord(
            number=num,
            head_ref=pr_merged.head_ref if num == 2334 else pr_shared.head_ref,
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="MERGED" if num == 2334 else "CLOSED",
            head_sha=head_sha,
            changed_files=(),
        )
        fake_forge.list_prs.side_effect = lambda **kw: (
            [other_open] if kw.get("head") == pr_shared.head_ref else []
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "delete_remote_branch_if_matches",
            lambda *a: pytest.fail("must not delete merged or shared branch"),
        )

        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()

        assert res["status"] == "no_done_tasks"

    def test_transient_cleanup_error_keeps_no_done_tasks_while_auth_error_propagates(
        self, integrator_env: IntegratorEnv, fake_forge, tmp_path
    ):
        from orchestune.forge import ForgeAuthError

        fake_forge.list_open_prs.side_effect = RuntimeError("transient API outage")
        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()
        assert res["status"] == "no_done_tasks"

        fake_forge.list_open_prs.side_effect = ForgeAuthError("bad token")
        with pytest.raises(ForgeAuthError):
            Integrator(
                IntegratorConfig(
                    parent_issue_number=100, apply=True, repository_root=tmp_path
                )
            ).run()

    def test_preserves_branches_protected_by_hold_records(
        self, integrator_env: IntegratorEnv, fake_forge, monkeypatch, tmp_path
    ):
        import json

        from orchestune.integrator import attempt_cleanup
        from orchestune.models import PrRecord

        head_sha = "b" * 40
        pr = PrRecord(
            number=2336,
            head_ref="integration/temp-parent-issue-100-cccc11112222",
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="OPEN",
            head_sha=head_sha,
            changed_files=(),
        )
        fake_forge.list_open_prs.return_value = [pr]
        monkeypatch.setattr(
            attempt_cleanup,
            "delete_remote_branch_if_matches",
            lambda *a: pytest.fail("must not delete held branch"),
        )

        holds_dir = tmp_path / "worktrees" / ".holds"
        holds_dir.mkdir(parents=True)
        hold_file = holds_dir / "hold.json"
        hold_file.write_text(json.dumps({"temp_branch": pr.head_ref}), encoding="utf-8")

        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()
        assert res["status"] == "no_done_tasks"
        fake_forge.close_pull_request.assert_not_called()

        # Corrupt hold record also fails closed.
        hold_file.write_text("{not-json", encoding="utf-8")
        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()
        assert res["status"] == "no_done_tasks"
        fake_forge.close_pull_request.assert_not_called()

    def test_rediscovers_closed_attempt_whose_branch_cleanup_was_incomplete(
        self, integrator_env: IntegratorEnv, fake_forge, monkeypatch, tmp_path
    ):
        from orchestune.infra.git_cli import ConditionalBranchDeletionResult
        from orchestune.integrator import attempt_cleanup
        from orchestune.integrator.attempt import build_attempt_identity
        from orchestune.models import PrRecord
        from orchestune.review.semantic_gate import (
            ChildSourceRef,
            SemanticReviewPhase,
            SemanticReviewStateV1,
            format_semantic_review_state_marker,
        )

        base_sha = "a" * 40
        head_sha = "b" * 40
        child = ChildSourceRef(1, "task-1", "c" * 40)
        identity = build_attempt_identity(100, base_sha, (child,))
        state = SemanticReviewStateV1(
            attempt_id=identity.attempt_id,
            parent_issue_number=100,
            base_sha=base_sha,
            head_sha=head_sha,
            ci_verified_sha=head_sha,
            phase=SemanticReviewPhase.FAST_PATH_PASSED,
            round=0,
            pr_number=2337,
            child_sources=(child,),
        )
        closed_pr = PrRecord(
            number=2337,
            head_ref=identity.temp_branch,
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="CLOSED",
            head_sha=head_sha,
            changed_files=(),
        )
        fake_forge.list_open_prs.return_value = []
        fake_forge.list_prs.side_effect = lambda **kw: (
            [closed_pr]
            if kw.get("state") == "all" and kw.get("head") == identity.temp_branch
            else []
        )
        fake_forge.list_comments.return_value = [
            {
                "body": format_semantic_review_state_marker(state),
                "user": {"login": "bot"},
            }
        ]
        monkeypatch.setattr(
            attempt_cleanup,
            "list_remote_attempt_refs",
            lambda _root, _parent: {identity.temp_branch: head_sha},
        )
        deleted: list[tuple[object, str, str]] = []

        def _delete(root, branch, sha):
            deleted.append((root, branch, sha))
            return ConditionalBranchDeletionResult.DELETED

        from datetime import UTC, datetime, timedelta

        from orchestune.integrator.semantic_claim import (
            ClaimResult,
            ClaimStatus,
            PushResult,
            PushStatus,
            SemanticClaim,
        )

        claim_obj = SemanticClaim(
            100,
            "attempt-id",
            "h",
            1,
            datetime.now(UTC) + timedelta(minutes=5),
            "0" * 40,
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "acquire_semantic_claim",
            lambda *a, **kw: ClaimResult(ClaimStatus.ACQUIRED, claim_obj),
        )

        monkeypatch.setattr(
            attempt_cleanup,
            "renew_semantic_claim",
            lambda *a, **kw: PushResult(PushStatus.PUSHED, claim_obj),
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "release_semantic_claim",
            lambda *a, **kw: None,
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "delete_remote_branch_if_matches",
            _delete,
        )

        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()

        assert res["status"] == "no_done_tasks"
        fake_forge.close_pull_request.assert_not_called()
        assert deleted == [(tmp_path, identity.temp_branch, head_sha)]

    def test_acquires_claim_and_revalidates_state_before_closing(
        self, integrator_env: IntegratorEnv, fake_forge, monkeypatch, tmp_path
    ):
        from datetime import UTC, datetime, timedelta

        from orchestune.integrator import attempt_cleanup
        from orchestune.integrator.attempt import build_attempt_identity
        from orchestune.integrator.semantic_claim import (
            ClaimResult,
            ClaimStatus,
            PushResult,
            PushStatus,
            SemanticClaim,
        )
        from orchestune.models import PrRecord
        from orchestune.review.semantic_gate import (
            ChildSourceRef,
            SemanticOperationStatus,
            SemanticReviewPhase,
            SemanticReviewStateV1,
            format_semantic_review_state_marker,
        )

        base_sha = "a" * 40
        head_sha = "b" * 40
        child = ChildSourceRef(1, "task-1", "c" * 40)
        identity = build_attempt_identity(100, base_sha, (child,))
        settled_state = SemanticReviewStateV1(
            attempt_id=identity.attempt_id,
            parent_issue_number=100,
            base_sha=base_sha,
            head_sha=head_sha,
            ci_verified_sha=head_sha,
            phase=SemanticReviewPhase.FAST_PATH_PASSED,
            round=0,
            pr_number=2338,
            child_sources=(child,),
        )
        in_flight_state = SemanticReviewStateV1(
            attempt_id=identity.attempt_id,
            parent_issue_number=100,
            base_sha=base_sha,
            head_sha=head_sha,
            ci_verified_sha=head_sha,
            phase=SemanticReviewPhase.FIX_IN_PROGRESS,
            round=1,
            pr_number=2338,
            child_sources=(child,),
            operation_id="op-2",
            operation_status=SemanticOperationStatus.RUNNING,
        )
        pr = PrRecord(
            number=2338,
            head_ref=identity.temp_branch,
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="OPEN",
            head_sha=head_sha,
            changed_files=(),
        )
        fake_forge.list_open_prs.return_value = [pr]
        fake_forge.get_pull_request.return_value = pr
        monkeypatch.setattr(
            attempt_cleanup,
            "delete_remote_branch_if_matches",
            lambda *a: pytest.fail(
                "must not delete branch when claim held or unsettled"
            ),
        )

        # 1. Claim held by another worker -> skip without closing.
        fake_forge.list_comments.return_value = [
            {
                "body": format_semantic_review_state_marker(settled_state),
                "user": {"login": "bot"},
            }
        ]
        monkeypatch.setattr(
            attempt_cleanup,
            "acquire_semantic_claim",
            lambda *a, **kw: ClaimResult(ClaimStatus.HELD_BY_OTHER, None, "held"),
        )
        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()
        assert res["status"] == "no_done_tasks"
        fake_forge.close_pull_request.assert_not_called()

        # 2. Claim acquired, but state became unsettled before revalidation -> skip and release claim.
        claim_obj = SemanticClaim(
            100,
            identity.attempt_id,
            "h",
            1,
            datetime.now(UTC) + timedelta(minutes=5),
            "0" * 40,
        )
        released: list[str] = []
        monkeypatch.setattr(
            attempt_cleanup,
            "acquire_semantic_claim",
            lambda *a, **kw: ClaimResult(ClaimStatus.ACQUIRED, claim_obj),
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "release_semantic_claim",
            lambda _root, claim, **kw: released.append(claim.attempt_id),
        )
        fake_forge.list_comments.side_effect = [
            [
                {
                    "body": format_semantic_review_state_marker(settled_state),
                    "user": {"login": "bot"},
                }
            ],
            [
                {
                    "body": format_semantic_review_state_marker(in_flight_state),
                    "user": {"login": "bot"},
                }
            ],
        ]
        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()
        assert res["status"] == "no_done_tasks"
        fake_forge.close_pull_request.assert_not_called()
        assert released == [identity.attempt_id]

        # 3. Revalidation raises -> claim is still released in finally.
        fake_forge.list_comments.side_effect = None
        fake_forge.list_comments.return_value = [
            {
                "body": format_semantic_review_state_marker(settled_state),
                "user": {"login": "bot"},
            }
        ]
        fake_forge.get_pull_request.side_effect = RuntimeError("transient read error")
        released.clear()
        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()
        assert res["status"] == "no_done_tasks"
        assert released == [identity.attempt_id]

        # 4. Claim lost on renew before close -> stops without closing.
        fake_forge.get_pull_request.side_effect = None
        fake_forge.get_pull_request.return_value = pr
        monkeypatch.setattr(
            attempt_cleanup,
            "renew_semantic_claim",
            lambda *a, **kw: PushResult(PushStatus.REJECTED, None, "lost"),
        )
        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()
        assert res["status"] == "no_done_tasks"
        fake_forge.close_pull_request.assert_not_called()

        # 5. Renewed claim is retained and released even if close_pull_request raises.
        renewed_claim = SemanticClaim(
            100,
            identity.attempt_id,
            "h",
            2,
            datetime.now(UTC) + timedelta(minutes=5),
            "1" * 40,
        )
        released_claims: list[SemanticClaim] = []
        monkeypatch.setattr(
            attempt_cleanup,
            "renew_semantic_claim",
            lambda *a, **kw: PushResult(PushStatus.PUSHED, renewed_claim),
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "release_semantic_claim",
            lambda _root, claim, **kw: released_claims.append(claim),
        )
        fake_forge.close_pull_request.side_effect = RuntimeError("close failed")
        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()
        assert res["status"] == "no_done_tasks"
        assert released_claims == [renewed_claim]
