"""dispatch_gcの`_rule_completed`本体のテスト。

test_dispatch_gc.py (1418行) から完了ルール関連(#479)を分割。gitプリミティブは
test_dispatch_gc_git_primitives.py、stale entryルールは
test_dispatch_gc_stale_rules.py、エンドツーエンド統合テストは
test_dispatch_gc_integration.py を参照。
"""

from unittest.mock import patch

import pytest

import orchestune.dispatch.gc.completion as completion_mod
from orchestune.dispatch.cycle.events import WorktreeCompletion, WorktreeCompletionHold
from orchestune.dispatch.gc.rule_chain import _rule_completed
from orchestune.models import PrRecord
from tests.dispatch_gc_test_support import _active, _task
from tests.dispatch_gc_test_support import _rule_ctx as _ctx
from tests.dispatch_io_ports_support import FakeGcRuntimePorts

pytestmark = pytest.mark.integration


class TestRuleCompleted:
    def test_closed_unmerged_local_pr_is_requeued_without_completing_dependency(
        self, fake_forge
    ):
        active = _active(pid=4_200_123, started_at=1_699_999_000.0)
        task = _task(status_labels=("status:in-progress",))
        prs = [
            PrRecord(
                number=210,
                head_ref=active.core.branch,
                changed_files=(),
                closes_issue_numbers=(active.core.issue_number,),
                created_at="2024-01-01T00:00:00Z",
                state="CLOSED",
            )
        ]
        ctx = _ctx(forge=fake_forge, prs=prs)
        ctx.config.apply = True
        ctx.run_state.active_worktrees["1"] = active
        fake_forge.list_prs.return_value = prs
        with (
            patch.object(
                completion_mod, "is_process_alive", autospec=True, return_value=False
            ),
            patch(
                "orchestune.dispatch.gc.cloud_completion.worktree_has_uncommitted_changes",
                autospec=True,
                return_value=False,
            ),
            patch(
                "orchestune.dispatch.gc.cloud_completion.remove_worktree", autospec=True
            ) as mock_remove,
        ):
            outcome = _rule_completed(ctx, "1", active, task)

        assert outcome is not None
        assert outcome.terminal is True
        assert outcome.completion_event.to_dict()["action"] == "abandoned_pr_requeued"
        assert "1" not in ctx.run_state.active_worktrees
        fake_forge.list_prs.assert_called_once_with(state="all")
        mock_remove.assert_called_once_with(active.core.worktree_path)
        fake_forge.remove_label.assert_called_once_with(280, "status:in-progress")
        fake_forge.add_label.assert_called_once_with(280, "status:queued")
        fake_forge.add_comment.assert_called_once()

    def test_abandoned_requeue_adds_queued_before_removing_in_progress(
        self, fake_forge
    ):
        # #381: 途中でクラッシュしてもIssueが必ずいずれかのstatus:*ラベルを
        # 持ち続けるよう、addがremoveより先に呼ばれなければならない。
        active = _active(pid=4_200_123, started_at=1_699_999_000.0)
        task = _task(status_labels=("status:in-progress",))
        prs = [
            PrRecord(
                number=210,
                head_ref=active.core.branch,
                changed_files=(),
                closes_issue_numbers=(active.core.issue_number,),
                created_at="2024-01-01T00:00:00Z",
                state="CLOSED",
            )
        ]
        ctx = _ctx(forge=fake_forge, prs=prs)
        ctx.config.apply = True
        ctx.run_state.active_worktrees["1"] = active
        fake_forge.list_prs.return_value = prs
        call_order: list[tuple[str, str]] = []
        fake_forge.remove_label.side_effect = lambda issue, label: call_order.append(
            ("remove", label)
        )
        fake_forge.add_label.side_effect = lambda issue, label: call_order.append(
            ("add", label)
        )
        with (
            patch.object(
                completion_mod, "is_process_alive", autospec=True, return_value=False
            ),
            patch.object(
                completion_mod,
                "worktree_has_uncommitted_changes",
                FakeGcRuntimePorts(
                    uncommitted_changes={"worktrees/w1": False}
                ).worktree_has_uncommitted_changes,
            ),
            patch.object(
                completion_mod, "remove_worktree", FakeGcRuntimePorts().remove_worktree
            ),
        ):
            _rule_completed(ctx, "1", active, task)

        assert call_order == [
            ("add", "status:queued"),
            ("remove", "status:in-progress"),
        ]

    def test_closed_unmerged_cloud_pr_is_requeued_without_completing_dependency(
        self, fake_forge, tmp_path
    ):
        active = _active(external_id="session-1")
        task = _task(status_labels=("status:in-progress",))
        ctx = _ctx(forge=fake_forge)
        ctx.config.apply = True
        ctx.config.run_state_path = tmp_path / "run_state.json"
        ctx.run_state.active_worktrees["1"] = active

        with (
            patch.object(
                ctx.config.dispatch_target,
                "completion_status",
                return_value="abandoned",
                create=True,
            ),
            patch.object(
                ctx.config.dispatch_target,
                "execution_status",
                return_value="stopped",
            ),
            patch(
                "orchestune.dispatch.gc.cloud_completion.worktree_has_uncommitted_changes",
                autospec=True,
                return_value=False,
            ),
            patch(
                "orchestune.dispatch.gc.cloud_completion.remove_worktree", autospec=True
            ) as mock_remove,
        ):
            outcome = _rule_completed(ctx, "1", active, task)

        assert outcome is not None
        assert outcome.terminal is True
        assert outcome.completion_event.to_dict()["action"] == "abandoned_pr_requeued"
        assert "1" not in ctx.run_state.active_worktrees
        mock_remove.assert_called_once_with(active.core.worktree_path)
        fake_forge.remove_label.assert_called_once_with(280, "status:in-progress")
        fake_forge.add_label.assert_called_once_with(280, "status:queued")
        fake_forge.add_comment.assert_called_once()

    def test_local_pr_waits_for_process_before_using_open_pr_as_completion(
        self, fake_forge
    ):
        active = _active(pid=4_200_123, started_at=1_699_999_000.0)
        task = _task(status_labels=("status:in-progress",))
        ctx = _ctx(forge=fake_forge)
        with (
            patch.object(
                completion_mod, "is_process_alive", autospec=True, return_value=True
            ),
        ):
            outcome = _rule_completed(ctx, "1", active, task)

        assert outcome is None
        fake_forge.list_prs.assert_not_called()

    def test_local_closed_pr_closed_before_launch_is_ignored_as_stale(self, fake_forge):
        active = _active(pid=4_200_123, started_at=1_800_000_000.0)
        task = _task(status_labels=("status:in-progress",))
        ctx = _ctx(forge=fake_forge)
        ctx.config.apply = True
        ctx.run_state.active_worktrees["1"] = active
        stale_pr = PrRecord(
            number=210,
            head_ref=active.core.branch,
            changed_files=(),
            closes_issue_numbers=(active.core.issue_number,),
            created_at="2026-01-01T00:00:00Z",
            closed_at="2026-01-02T00:00:00Z",
            state="CLOSED",
        )
        fake_forge.list_prs.return_value = [stale_pr]
        with (
            patch.object(
                completion_mod, "is_process_alive", autospec=True, return_value=False
            ),
            patch(
                "orchestune.dispatch.gc.rule_chain._finalize_completed_worktree",
                autospec=True,
                return_value=WorktreeCompletion(
                    issue_number=280,
                    worktree_path=active.core.worktree_path,
                    action="completed_no_commits",
                ),
            ),
        ):
            outcome = _rule_completed(ctx, "1", active, task)

        assert outcome is not None
        assert outcome.completion_event.to_dict()["action"] == "completed_no_commits"
        assert "1" not in ctx.run_state.active_worktrees

    def test_local_pr_created_before_launch_is_not_abandonment_even_if_closed_later(
        self, fake_forge
    ):
        """#1306: #222で固定した「起動前から存在したPRが起動後にCLOSEされたら
        abandonedで再投入」する契約は廃止した。そのPRは前の世代のものなので、
        現在の実行の最中に閉じられても現在の実行の放棄を意味しない。回収・回収予算の
        消費・再投入には進まず、Outcomeの無い通常経路へ進む。"""
        active = _active(pid=4_200_123, started_at=1_800_000_000.0)
        task = _task(status_labels=("status:in-progress",))
        ctx = _ctx(forge=fake_forge)
        ctx.config.apply = True
        ctx.run_state.active_worktrees["1"] = active
        closed_pr = PrRecord(
            number=210,
            head_ref=active.core.branch,
            changed_files=(),
            closes_issue_numbers=(active.core.issue_number,),
            created_at="2026-01-01T00:00:00Z",
            closed_at="2030-01-01T00:00:00Z",
            state="CLOSED",
        )
        fake_forge.list_prs.return_value = [closed_pr]
        with (
            patch.object(
                completion_mod, "is_process_alive", autospec=True, return_value=False
            ),
            patch(
                "orchestune.dispatch.gc.rule_chain._finalize_completed_worktree",
                autospec=True,
                return_value=WorktreeCompletion(
                    issue_number=280,
                    worktree_path=active.core.worktree_path,
                    action="completed_no_commits",
                ),
            ) as mock_finalize,
            patch(
                "orchestune.dispatch.gc.cloud_completion.remove_worktree", autospec=True
            ) as mock_remove,
        ):
            outcome = _rule_completed(ctx, "1", active, task)

        assert outcome is not None
        assert outcome.completion_event.to_dict()["action"] == "completed_no_commits"
        mock_finalize.assert_called_once()
        mock_remove.assert_not_called()
        fake_forge.add_label.assert_not_called()
        fake_forge.remove_label.assert_not_called()

    def test_all_state_lookup_failure_holds_local_completion_for_retry(
        self, fake_forge
    ):
        active = _active(pid=4_200_123)
        task = _task(status_labels=("status:in-progress",))
        ctx = _ctx(forge=fake_forge)
        fake_forge.list_prs.side_effect = RuntimeError("temporary GitHub failure")
        with (
            patch.object(
                completion_mod, "is_process_alive", autospec=True, return_value=False
            ),
            patch(
                "orchestune.dispatch.gc.rule_chain._finalize_completed_worktree",
                autospec=True,
                return_value=WorktreeCompletion(
                    issue_number=280,
                    worktree_path=active.core.worktree_path,
                    action="completed_no_commits",
                ),
            ) as mock_finalize,
        ):
            outcome = _rule_completed(ctx, "1", active, task)

        assert outcome is not None
        assert outcome.completion_event.to_dict() == {
            "issue_number": active.core.issue_number,
            "worktree_path": active.core.worktree_path,
            "action": "completion_skipped_forge_error",
            # #787: どのForge呼び出しがなぜ失敗して保留になったのかを残す。
            "operation": "list_prs",
            "error": "RuntimeError: temporary GitHub failure",
        }
        assert outcome.terminal is True
        mock_finalize.assert_not_called()

    def test_recovered_entry_uses_all_state_prs_and_requeues_closed_pr(
        self, fake_forge
    ):
        active = _active(pid=None, started_at=None)
        task = _task(status_labels=("status:in-progress",))
        ctx = _ctx(forge=fake_forge)
        ctx.config.apply = True
        ctx.run_state.active_worktrees["1"] = active
        closed_pr = PrRecord(
            number=210,
            head_ref=active.core.branch,
            changed_files=(),
            closes_issue_numbers=(active.core.issue_number,),
            state="CLOSED",
        )
        fake_forge.list_prs.return_value = [closed_pr]
        with (
            patch.object(
                completion_mod,
                "worktree_has_uncommitted_changes",
                FakeGcRuntimePorts(
                    uncommitted_changes={"worktrees/w1": False}
                ).worktree_has_uncommitted_changes,
            ),
            patch.object(
                completion_mod, "remove_worktree", FakeGcRuntimePorts().remove_worktree
            ),
        ):
            outcome = _rule_completed(ctx, "1", active, task)

        assert outcome is not None
        assert outcome.completion_event.to_dict()["action"] == "abandoned_pr_requeued"
        fake_forge.list_prs.assert_called_once_with(state="all")

    def test_pending_cloud_completion_status_returns_none(self):
        active = _active(external_id="session-1")
        task = _task(status_labels=("status:in-progress",))
        ctx = _ctx()
        with patch.object(
            ctx.config.dispatch_target,
            "completion_status",
            return_value="pending",
            create=True,
        ):
            outcome = _rule_completed(ctx, "1", active, task)

        assert outcome is None

    def test_dirty_worktree_is_terminal(self, fake_forge):
        active = _active()
        task = _task()
        ctx = _ctx(forge=fake_forge)
        with (
            patch(
                "orchestune.dispatch.gc.rule_chain._is_worktree_complete",
                autospec=True,
                return_value=True,
            ),
            patch(
                "orchestune.dispatch.gc.rule_chain._finalize_completed_worktree",
                autospec=True,
                return_value=WorktreeCompletionHold(
                    issue_number=280,
                    worktree_path=active.core.worktree_path,
                    action="completion_skipped_dirty_worktree",
                ),
            ),
        ):
            outcome = _rule_completed(ctx, "1", active, task)

        assert outcome is not None
        assert outcome.terminal is True
        assert (
            outcome.completion_event.to_dict()["action"]
            == "completion_skipped_dirty_worktree"
        )

    def test_completed_worktree_inherits_base_branch(self, fake_forge):
        active = _active(base_branch="parent-branch")
        task = _task(status_labels=("status:in-progress",))
        ctx = _ctx(forge=fake_forge)
        ctx.config.apply = True
        ctx.run_state.active_worktrees["1"] = active

        with (
            patch(
                "orchestune.dispatch.gc.rule_chain._is_worktree_complete",
                autospec=True,
                return_value=True,
            ),
            patch(
                "orchestune.dispatch.gc.rule_chain._finalize_completed_worktree",
                autospec=True,
                return_value=WorktreeCompletion(
                    issue_number=280,
                    worktree_path=active.core.worktree_path,
                    action="completed",
                    commit_sha="abc123d",
                ),
            ),
        ):
            outcome = _rule_completed(ctx, "1", active, task)

        assert outcome is not None
        assert len(ctx.run_state.completed_worktrees) == 1
        assert ctx.run_state.completed_worktrees[0].base_branch == "parent-branch"

    def test_completed_worktree_preserves_unknown_start_time(self, fake_forge):
        active = _active(started_at=None)
        task = _task(status_labels=("status:in-progress",))
        prs = [
            PrRecord(
                number=281,
                head_ref="agent/issue-280-task-a",
                changed_files=(),
                closes_issue_numbers=(280,),
            )
        ]
        ctx = _ctx(forge=fake_forge, prs=prs)
        ctx.config.apply = True
        ctx.run_state.active_worktrees["1"] = active
        fake_forge.list_prs.return_value = prs

        with (
            patch(
                "orchestune.dispatch.gc.rule_chain._finalize_completed_worktree",
                autospec=True,
                return_value=WorktreeCompletion(
                    issue_number=280,
                    worktree_path=active.core.worktree_path,
                    action="completed",
                    commit_sha="abc123d",
                ),
            ),
        ):
            _rule_completed(ctx, "1", active, task)

        assert ctx.run_state.completed_worktrees[0].started_at is None

    def test_recovered_completion_sets_observed_pr_number_without_recovered_pr_prefix(
        self, fake_forge
    ):
        from orchestune.dispatch.gc.rule_chain import _resolve_recovered_completion

        active = _active(pid=None, started_at=None)
        task = _task(status_labels=("status:in-progress",))
        open_pr = PrRecord(
            number=312,
            head_ref="task/issue-280-task-a",
            changed_files=(),
            closes_issue_numbers=(active.core.issue_number,),
            state="OPEN",
        )
        fake_forge.list_prs.return_value = [open_pr]
        ctx = _ctx(forge=fake_forge, prs=[open_pr])

        resolution = _resolve_recovered_completion(ctx, "1", active, task)

        assert resolution.state == "ready"
        assert resolution.completion_active is not None
        assert resolution.completion_active.launch.external_id is None
        assert resolution.completion_active.launch.external_url is None
        assert resolution.completion_active.launch.observed_pr_number == 312
        assert (
            resolution.completion_active.launch.execution_origin == "external_unmanaged"
        )

    def test_resolve_completion_routes_external_unmanaged_with_observed_pr_away_from_cloud(
        self, fake_forge
    ):
        from dataclasses import replace

        from orchestune.dispatch.gc.rule_chain import _resolve_completion
        from orchestune.ledger.active_records import ActiveWorktree

        base_active = _active(pid=None, started_at=1_000.0, external_id=None)
        active = ActiveWorktree.from_records(
            core=base_active.core,
            launch=replace(
                base_active.launch,
                execution_origin="external_unmanaged",
                observed_pr_number=315,
            ),
            claim=base_active.claim,
            completion=base_active.completion,
        )
        task = _task(status_labels=("status:in-progress",))
        merged_pr = PrRecord(
            number=315,
            head_ref=active.core.branch,
            changed_files=(),
            closes_issue_numbers=(active.core.issue_number,),
            state="MERGED",
        )
        fake_forge.list_prs.return_value = [merged_pr]
        ctx = _ctx(forge=fake_forge, prs=[merged_pr])

        from orchestune.dispatch.gc import rule_chain

        with patch.object(rule_chain, "_resolve_cloud_completion") as mock_cloud:
            resolution = _resolve_completion(ctx, "1", active, task)

        mock_cloud.assert_not_called()
        assert resolution.state == "ready"
        assert resolution.completion_active is not None
        assert resolution.completion_active.launch.observed_pr_number == 315

    def test_recovered_completion_resolves_observed_pr_with_empty_closes_issues(
        self, fake_forge
    ):
        from dataclasses import replace

        from orchestune.dispatch.gc.rule_chain import _resolve_recovered_completion
        from orchestune.ledger.active_records import ActiveWorktree

        base_active = _active(pid=None, started_at=None, external_id=None)
        active = ActiveWorktree.from_records(
            core=replace(
                base_active.core,
                branch="codex/issue-280-task-a",
                base_branch="parent/issue-200",
            ),
            launch=replace(
                base_active.launch,
                execution_origin="external_unmanaged",
                observed_pr_number=737,
            ),
            claim=base_active.claim,
            completion=base_active.completion,
        )
        task = _task(status_labels=("status:in-progress",))
        merged_pr = PrRecord(
            number=737,
            head_ref="codex/issue-280-task-a",
            base_ref="parent/issue-200",
            changed_files=(),
            closes_issue_numbers=(),
            state="MERGED",
        )
        fake_forge.list_prs.return_value = [merged_pr]
        ctx = _ctx(forge=fake_forge, prs=[])

        resolution = _resolve_recovered_completion(ctx, "1", active, task)

        assert resolution.state == "ready"
        assert resolution.completion_active is not None
        assert resolution.completion_active.launch.observed_pr_number == 737
        assert resolution.completion_active.launch.external_id is None

    def test_recovered_open_pr_without_outcome_stays_pending(self, fake_forge):
        from dataclasses import replace

        from orchestune.dispatch.gc.rule_chain import _resolve_completion
        from orchestune.ledger.active_records import ActiveWorktree

        base_active = _active(pid=None, started_at=None, external_id=None)
        active = ActiveWorktree.from_records(
            core=base_active.core,
            launch=replace(
                base_active.launch,
                execution_origin="external_unmanaged",
                observed_pr_number=316,
            ),
            claim=base_active.claim,
            completion=base_active.completion,
        )
        task = _task(status_labels=("status:in-progress",))
        open_pr = PrRecord(
            number=316,
            head_ref=active.core.branch,
            changed_files=(),
            closes_issue_numbers=(active.core.issue_number,),
            state="OPEN",
        )
        fake_forge.list_prs.return_value = [open_pr]
        fake_forge.list_comments.return_value = []
        ctx = _ctx(forge=fake_forge, prs=[open_pr])

        from orchestune.dispatch.gc import rule_chain

        with patch.object(rule_chain, "find_orphaned_pr", return_value=False):
            resolution = _resolve_completion(ctx, "1", active, task)

        assert resolution.state == "pending"

    def test_find_orphaned_pr_uses_remote_ls_remote_for_external_unmanaged(self):
        from dataclasses import replace
        from types import SimpleNamespace

        from orchestune.dispatch.gc.orphaned_pr import find_orphaned_pr
        from orchestune.ledger.active_records import ActiveWorktree

        base_active = _active(pid=None, started_at=None, external_id=None)
        active = ActiveWorktree.from_records(
            core=base_active.core,
            launch=replace(
                base_active.launch,
                execution_origin="external_unmanaged",
                observed_pr_number=317,
            ),
            claim=base_active.claim,
            completion=base_active.completion,
        )
        open_pr = PrRecord(
            number=317,
            head_ref=active.core.branch,
            head_sha="deadbeef" * 5,
            changed_files=(),
            closes_issue_numbers=(active.core.issue_number,),
            state="OPEN",
            is_cross_repository=False,
        )
        recorded_args: list[list[str]] = []

        def fake_git(args, **kwargs):
            recorded_args.append(args)
            return SimpleNamespace(
                stdout=f"{open_pr.head_sha}\trefs/heads/{active.core.branch}\n"
            )

        found = find_orphaned_pr(active, [open_pr], None, fake_git)

        assert found == open_pr
        assert recorded_args == [
            ["ls-remote", "--heads", "origin", f"refs/heads/{active.core.branch}"]
        ]


class TestGcCycleCacheAndPriorMergeReverify:
    def test_same_cycle_list_comments_coalesced_across_not_needed_and_completed(
        self, fake_forge, tmp_path
    ):
        from orchestune.dispatch.gc import completion, rule_chain
        from orchestune.dispatch.gc.rule_chain import _rule_not_needed

        active = _active(pid=4_200_123, started_at=1_699_999_000.0)
        task = _task(status_labels=("status:in-progress",))
        fake_forge.list_comments.return_value = []
        fake_forge.list_prs.return_value = [
            PrRecord(
                number=320,
                head_ref=active.core.branch,
                changed_files=(),
                closes_issue_numbers=(active.core.issue_number,),
                created_at="2024-01-01T00:00:00Z",
                state="MERGED",
            )
        ]
        ctx = _ctx(forge=fake_forge, prs=list(fake_forge.list_prs.return_value))
        ctx.run_state.active_worktrees["1"] = active

        with (
            patch.object(
                rule_chain,
                "_is_worktree_complete",
                autospec=True,
                return_value=True,
            ),
            patch.object(
                completion,
                "worktree_has_uncommitted_changes",
                return_value=False,
            ),
            patch.object(
                completion,
                "_prior_merge_decision",
                return_value=None,
            ),
            patch.object(
                completion,
                "_detect_worktree_commits",
                return_value=(True, "abc1234"),
            ),
            patch.object(
                completion,
                "_apply_completed_worktree_outcome",
                return_value=WorktreeCompletion(
                    issue_number=active.core.issue_number,
                    worktree_path=active.core.worktree_path,
                    action="completed",
                    commit_sha="abc1234",
                ),
            ),
        ):
            assert _rule_not_needed(ctx, "1", active, task) is None
            outcome = _rule_completed(ctx, "1", active, task)

        assert outcome is not None
        # 1 pre-exit lookup in _rule_not_needed + 1 post-exit lookup shared by
        # _local_pr_completion_status and _finalize_completed_worktree.
        assert fake_forge.list_comments.call_count == 2

    def test_post_exit_completion_refreshes_pre_exit_absent_outcome(self, fake_forge):
        from orchestune.dispatch.gc import completion, rule_chain
        from orchestune.dispatch.gc.rule_chain import _rule_not_needed
        from orchestune.outcome_record import OutcomeRecord

        active = _active(pid=4_200_123, started_at=1_699_999_000.0)
        task = _task(status_labels=("status:in-progress",))
        posted_comment = {
            "id": 77,
            "created_at": "2024-01-01T00:00:00Z",
            "body": OutcomeRecord(
                result="done", issue=active.core.issue_number, pr=321
            ).render(),
        }
        fake_forge.list_comments.side_effect = [[], [posted_comment]]
        ctx = _ctx(forge=fake_forge)
        ctx.run_state.active_worktrees["1"] = active

        with (
            patch.object(
                rule_chain,
                "_is_worktree_complete",
                autospec=True,
                return_value=True,
            ),
            patch.object(
                completion,
                "worktree_has_uncommitted_changes",
                return_value=False,
            ),
            patch.object(
                completion,
                "_prior_merge_decision",
                return_value=None,
            ),
            patch.object(
                completion,
                "_detect_worktree_commits",
                return_value=(True, "abc1234"),
            ),
            patch.object(
                completion,
                "_apply_completed_worktree_outcome",
                return_value=WorktreeCompletion(
                    issue_number=active.core.issue_number,
                    worktree_path=active.core.worktree_path,
                    action="completed",
                    commit_sha="abc1234",
                ),
            ) as mock_apply,
        ):
            assert _rule_not_needed(ctx, "1", active, task) is None
            outcome = _rule_completed(ctx, "1", active, task)

        assert outcome is not None
        assert fake_forge.list_comments.call_count == 2
        fake_forge.list_prs.assert_not_called()
        decision = mock_apply.call_args.args[1]
        assert decision.outcome is not None
        assert decision.outcome.result == "done"

    def test_cloud_completion_refreshes_pre_exit_absent_outcome(self, fake_forge):
        from dataclasses import replace

        from orchestune.dispatch.gc import completion, rule_chain
        from orchestune.dispatch.gc.rule_chain import _rule_not_needed
        from orchestune.ledger.active_records import ActiveWorktree
        from orchestune.outcome_record import OutcomeRecord

        base_active = _active(pid=None, started_at=1_699_999_000.0, external_id="ext-1")
        active = ActiveWorktree.from_records(
            core=base_active.core,
            launch=replace(base_active.launch, execution_origin="dispatch_external"),
            claim=base_active.claim,
            completion=base_active.completion,
        )
        task = _task(status_labels=("status:in-progress",))
        posted_comment = {
            "id": 78,
            "created_at": "2024-01-01T00:00:00Z",
            "body": OutcomeRecord(
                result="done", issue=active.core.issue_number, pr=322
            ).render(),
        }
        fake_forge.list_comments.side_effect = [[], [posted_comment]]
        ctx = _ctx(forge=fake_forge)
        ctx.run_state.active_worktrees["1"] = active

        with (
            patch.object(
                rule_chain,
                "_cloud_worktree_completion_status",
                return_value="completed",
            ),
            patch.object(
                rule_chain,
                "fresh_external_hold",
                return_value=None,
            ),
            patch.object(
                completion,
                "worktree_has_uncommitted_changes",
                return_value=False,
            ),
            patch.object(
                completion,
                "_prior_merge_decision",
                return_value=None,
            ),
            patch.object(
                completion,
                "_detect_worktree_commits",
                return_value=(True, "abc1234"),
            ),
            patch.object(
                completion,
                "_apply_completed_worktree_outcome",
                return_value=WorktreeCompletion(
                    issue_number=active.core.issue_number,
                    worktree_path=active.core.worktree_path,
                    action="completed",
                    commit_sha="abc1234",
                ),
            ) as mock_apply,
        ):
            assert _rule_not_needed(ctx, "1", active, task) is None
            outcome = _rule_completed(ctx, "1", active, task)

        assert outcome is not None
        assert fake_forge.list_comments.call_count == 2
        decision = mock_apply.call_args.args[1]
        assert decision.outcome is not None
        assert decision.outcome.result == "done"

    def test_same_cycle_list_prs_shared_across_multiple_active_worktrees(
        self, fake_forge
    ):
        from orchestune.dispatch.gc import rule_chain
        from orchestune.dispatch.gc.rule_chain import (
            _cycle_cache_for,
            _find_recovery_pr,
        )

        active_a = _active(issue_number=281, branch="task/issue-281-a", started_at=1.0)
        active_b = _active(issue_number=282, branch="task/issue-282-b", started_at=1.0)
        task_a = _task(
            issue_number=281, subtask_id="a", status_labels=("status:in-progress",)
        )
        task_b = _task(
            issue_number=282, subtask_id="b", status_labels=("status:in-progress",)
        )
        fake_forge.list_comments.return_value = []
        fake_forge.list_prs.return_value = []
        ctx = _ctx(forge=fake_forge)

        with patch.object(
            rule_chain,
            "_is_worktree_complete",
            autospec=True,
            return_value=True,
        ):
            _rule_completed(ctx, "281", active_a, task_a)
            _rule_completed(ctx, "282", active_b, task_b)
            _find_recovery_pr(active_a, ctx.config, cache=_cycle_cache_for(ctx))

        assert fake_forge.list_prs.call_count == 1

    def test_separate_cycle_contexts_do_not_share_gc_cache(self, fake_forge):
        from orchestune.dispatch.gc.rule_chain import _rule_not_needed

        active = _active(pid=4_200_123, started_at=1_699_999_000.0)
        task = _task(status_labels=("status:in-progress",))
        fake_forge.list_comments.return_value = []
        ctx1 = _ctx(forge=fake_forge)
        ctx2 = _ctx(forge=fake_forge)

        assert _rule_not_needed(ctx1, "1", active, task) is None
        assert _rule_not_needed(ctx2, "1", active, task) is None

        assert fake_forge.list_comments.call_count == 2

    def test_gc_cache_does_not_cache_list_comments_or_list_prs_failures(
        self, fake_forge
    ):
        from orchestune.dispatch.cycle.cache import CycleCache
        from orchestune.dispatch.gc.completion_status import (
            _fetch_outcome_for_active,
            _local_pr_completion_status,
        )
        from orchestune.outcome_record import OutcomeLookupState

        active = _active(started_at=1_000.0)
        cache = CycleCache()
        fake_forge.list_comments.side_effect = [RuntimeError("boom"), []]
        fake_forge.list_prs.side_effect = [RuntimeError("boom"), []]
        cfg = _ctx(forge=fake_forge).config

        first = _fetch_outcome_for_active(active, fake_forge, cache=cache)
        assert first.state is OutcomeLookupState.UNKNOWN

        assert _local_pr_completion_status(active, cfg, cache=cache) == "unknown"
        assert _local_pr_completion_status(active, cfg, cache=cache) == "pending"
        assert fake_forge.list_comments.call_count == 2
        assert fake_forge.list_prs.call_count == 2

    @pytest.mark.parametrize(
        "invalidation_mode",
        ["valid", "reopened", "reparented", "unreachable", "reachability_error"],
    )
    def test_prior_parent_merge_reverify_single_pr_and_invalidation(
        self, fake_forge, invalidation_mode
    ):
        from orchestune.dispatch.prior_parent_merge import reconcile_prior_parent_merges
        from orchestune.models import IssueRecord

        tasks = {
            281: _task(
                issue_number=281,
                subtask_id="task-281",
                status_labels=("status:queued",),
                parent_number=200,
            ),
            282: _task(
                issue_number=282,
                subtask_id="task-282",
                status_labels=("status:queued",),
                parent_number=200,
            ),
        }
        issues: dict[int, IssueRecord] = {
            281: IssueRecord(
                number=281,
                title="t1",
                body="",
                labels=("status:queued",),
                created_at="2026-01-01T00:00:00Z",
                state="OPEN",
                parent={"number": 200},
            ),
            282: IssueRecord(
                number=282,
                title="t2",
                body="",
                labels=("status:queued",),
                created_at="2026-01-01T00:00:00Z",
                state="OPEN",
                parent={"number": 200},
            ),
        }
        pr_281 = PrRecord(
            number=501,
            head_ref="task/issue-281-task-281",
            base_ref="parent/issue-200",
            changed_files=(),
            state="MERGED",
            is_cross_repository=False,
            merged_at="2026-01-02T00:00:00Z",
            merge_commit_oid="commit281",
            closes_issue_numbers=(281,),
        )
        pr_282 = PrRecord(
            number=502,
            head_ref="task/issue-282-task-282",
            base_ref="parent/issue-200",
            changed_files=(),
            state="MERGED",
            is_cross_repository=False,
            merged_at="2026-01-02T00:00:00Z",
            merge_commit_oid="commit282",
            closes_issue_numbers=(282,),
        )
        fake_forge.list_merged_prs_for_base.return_value = [pr_281, pr_282]

        def get_issue_side_effect(num: int) -> IssueRecord:
            if invalidation_mode == "reparented" and num == 281:
                return IssueRecord(
                    number=281,
                    title="t1",
                    body="",
                    labels=("status:queued",),
                    created_at="2026-01-01T00:00:00Z",
                    state="OPEN",
                    parent={"number": 999},
                )
            return issues[num]

        fake_forge.get_issue.side_effect = get_issue_side_effect
        fake_forge.get_pull_request.side_effect = lambda n: (
            pr_281 if n == 501 else pr_282
        )

        reopen_calls = 0

        def reopen_side_effect(num: int):
            nonlocal reopen_calls
            if num == 281:
                reopen_calls += 1
                if invalidation_mode == "reopened" and reopen_calls > 1:
                    return "2026-01-03T00:00:00Z"
            return None

        fake_forge.get_issue_last_reopened_at.side_effect = reopen_side_effect

        reach_calls = 0

        def reach_side_effect(oid: str, base: str):
            nonlocal reach_calls
            if oid == "commit281":
                reach_calls += 1
                if reach_calls > 1:
                    if invalidation_mode == "unreachable":
                        return False
                    if invalidation_mode == "reachability_error":
                        raise RuntimeError("git failed")
            return True

        fake_forge.is_merge_commit_reachable_from.side_effect = reach_side_effect
        fake_forge.list_comments.return_value = []

        result = reconcile_prior_parent_merges(
            fake_forge, tasks, apply=True, issues_by_number=issues
        )

        assert fake_forge.list_merged_prs_for_base.call_count == 1
        expected_prs = [502] if invalidation_mode == "reparented" else [501, 502]
        assert [
            c.args[0] for c in fake_forge.get_pull_request.call_args_list
        ] == expected_prs
        if invalidation_mode == "valid":
            assert result.completed_issue_numbers == frozenset({281, 282})
        else:
            assert 281 not in result.completed_issue_numbers
            assert any(
                e.issue_number == 281
                and e.action == "prior_merge_changed_before_repair"
                for e in result.events
            )
            assert 282 in result.completed_issue_numbers
