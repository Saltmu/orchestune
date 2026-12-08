"""dispatch_cycleのタスク完了・not-needed処理テスト。

`tests/test_dispatch_cycle.py`の肥大化解消のため、プロセス終了検知→worktree
削除→クオータ解放→status:doneラベル遷移（#193）と、status:not-needed
ラベル検知による完全自動クローズ（#280）を分割している（#343）。
"""

import json
import subprocess
import time
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import ANY, MagicMock, patch

import pytest

import orchestune.dispatch.gc.completion as completion_mod
import orchestune.dispatch.phase.rebase as phase_rebase
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.run import (
    run_dispatch_cycle,
)
from orchestune.ledger.run_state import (
    RunState,
    TaskReclaimRecord,
    load_run_state,
)
from orchestune.outcome_record import OutcomeRecord, ReviewSummary
from tests.dispatch_io_ports_support import FakeGcRuntimePorts, FakeGitBranchPort
from tests.dispatch_test_support import (
    UNUSED_PID,
    flat_active_worktree,
    stub_label_actor_permission,
)
from tests.dispatch_test_support import make_footprint_issue as _full_issue
from tests.dispatch_test_support import make_test_active_worktree as _active
from tests.dispatch_test_support import (
    patch_gc_process_alive as _patch_gc_process_alive,
)
from tests.dispatch_test_support import save_locked_run_state as save_run_state

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _stub_label_actor_permission_by_default(fake_forge):
    """#119のactor権限検証が実際の`gh api`を叩かないようスタブする。"""
    stub_label_actor_permission(fake_forge)


class TestRunDispatchCycleCompletion:
    """#193: プロセス終了検知→worktree削除→クオータ解放→status:doneラベル遷移。"""

    def _config(self, tmp_path, run_state_path, **overrides):
        defaults = dict(
            max_concurrent=1,
            max_launches_per_window=2,
            window_seconds=3600,
            run_state_path=run_state_path,
            worktree_root=tmp_path / "worktrees",
            log_dir=tmp_path / "logs",
            events_log_path=tmp_path / "events.jsonl",
            apply=True,
        )
        defaults.update(overrides)
        return DispatcherConfig(parent_issue_number=100, **defaults)

    def _seed_active(self, tmp_path, run_state_path, **overrides):
        defaults = dict(
            issue_number=1,
            branch="claude/issue-1-task-a",
            worktree_path=str(tmp_path / "w1"),
            pid=UNUSED_PID,
            started_at=1_699_999_000.0,
            declared_footprint=("src/foo.py",),
        )
        defaults.update(overrides)
        save_run_state(
            RunState(
                active_worktrees={"1": flat_active_worktree(**defaults)},
                launch_history=[],
            ),
            run_state_path,
        )

    @pytest.mark.integration
    def test_completed_clean_worktree_is_removed_and_labeled_done(
        self, tmp_path, fake_forge
    ):
        run_state_path = tmp_path / "run_state.json"
        self._seed_active(tmp_path, run_state_path)
        config = self._config(tmp_path, run_state_path)
        in_progress_issue = _full_issue(
            1, labels=("status:in-progress",), subtask_id="task-a"
        )
        outcome = OutcomeRecord(result="done", issue=1)
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        mock_list = fake_forge.list_issues_by_label
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.list_prs.reset_mock(side_effect=True)
        fake_forge.list_prs.return_value = []
        fake_forge.list_comments.reset_mock(side_effect=True)
        fake_forge.list_comments.return_value = [
            {"body": outcome.render(), "created_at": "2026-01-01T00:00:00Z"}
        ]
        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        mock_remove_label = fake_forge.remove_label
        with (
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
            _patch_gc_process_alive(return_value=False),
            patch.object(
                completion_mod,
                "worktree_has_uncommitted_changes",
                FakeGcRuntimePorts(
                    uncommitted_changes={str(tmp_path / "w1"): False}
                ).worktree_has_uncommitted_changes,
            ),
            patch.object(
                completion_mod,
                "worktree_has_new_commits",
                FakeGcRuntimePorts(
                    new_commits={(str(tmp_path / "w1"), "origin/main"): True}
                ).worktree_has_new_commits,
            ),
            patch.object(
                completion_mod, "remove_worktree", autospec=True
            ) as mock_remove_worktree,
        ):
            mock_list.side_effect = lambda label, **_: (
                [in_progress_issue] if label == "status:in-progress" else []
            )
            report = run_dispatch_cycle(config)

        mock_remove_worktree.assert_called_once_with(str(tmp_path / "w1"))
        mock_remove_label.assert_any_call(1, "status:in-progress")
        mock_add_label.assert_any_call(1, "status:done")
        assert [event.to_dict() for event in report.completion_events] == [
            {
                "issue_number": 1,
                "worktree_path": str(tmp_path / "w1"),
                "action": "completed",
                "subtask_id": "task-a",
                "commit_sha": None,
            }
        ]

        persisted = json.loads(run_state_path.read_text())
        assert persisted["active_worktrees"] == {}
        assert len(persisted["completed_worktrees"]) == 1
        completed = persisted["completed_worktrees"][0]
        assert completed["issue_number"] == 1
        assert completed["subtask_id"] == "task-a"
        assert completed["branch"] == "claude/issue-1-task-a"
        assert completed["started_at"] == 1_699_999_000.0
        assert completed["completed_at"] >= completed["started_at"]

        events_lines = config.events_log_path.read_text(encoding="utf-8").splitlines()
        assert len(events_lines) == 1
        logged_entry = json.loads(events_lines[0])
        assert logged_entry["completion_events"] == [
            event.to_dict() for event in report.completion_events
        ]

    def test_cloud_completion_uses_remote_branch_commits(self, tmp_path, fake_forge):
        """#177: クラウド実行の結果は、起動時のローカルworktreeではなく
        fetch済みのリモートブランチで検証する。"""
        run_state_path = tmp_path / "run_state.json"
        self._seed_active(tmp_path, run_state_path, external_id="session-1")
        dispatch_target = MagicMock()
        dispatch_target.completion_status.return_value = "completed"
        dispatch_target.execution_status.return_value = "stopped"
        config = self._config(tmp_path, run_state_path, dispatch_target=dispatch_target)
        in_progress_issue = _full_issue(
            1, labels=("status:in-progress",), subtask_id="task-a"
        )
        outcome = OutcomeRecord(result="done", issue=1)
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        mock_list = fake_forge.list_issues_by_label
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.list_prs.reset_mock(side_effect=True)
        fake_forge.list_prs.return_value = []
        fake_forge.list_comments.reset_mock(side_effect=True)
        fake_forge.list_comments.return_value = [
            {"body": outcome.render(), "created_at": "2026-01-01T00:00:00Z"}
        ]
        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        with (
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
            patch.object(
                completion_mod,
                "worktree_has_uncommitted_changes",
                FakeGcRuntimePorts(
                    uncommitted_changes={str(tmp_path / "w1"): False}
                ).worktree_has_uncommitted_changes,
            ),
            patch.object(
                completion_mod,
                "worktree_has_new_commits",
                wraps=FakeGcRuntimePorts(
                    new_commits={(str(tmp_path / "w1"), "origin/main"): False}
                ).worktree_has_new_commits,
            ) as mock_local_commits,
            patch.object(
                completion_mod,
                "remote_branch_commit_sha_if_ahead",
                autospec=True,
                return_value="remote-commit",
            ) as mock_remote_commits,
            patch.object(completion_mod, "remove_worktree", autospec=True),
        ):
            mock_list.side_effect = lambda label, **_: (
                [in_progress_issue] if label == "status:in-progress" else []
            )
            report = run_dispatch_cycle(config)

        assert report.completion_events[0].to_dict()["action"] == "completed"
        assert report.completion_events[0].to_dict()["commit_sha"] == "remote-commit"
        mock_local_commits.assert_not_called()
        mock_remote_commits.assert_called_once_with(
            config.worktree_root.parent,
            "claude/issue-1-task-a",
            "origin/main",
        )
        mock_add_label.assert_any_call(1, "status:done")

    def test_cloud_completion_without_verified_sha_is_not_marked_done(
        self, tmp_path, fake_forge
    ):
        """#177: SHAを取得できなければ、完了ラベルへ遷移しない。"""
        run_state_path = tmp_path / "run_state.json"
        self._seed_active(tmp_path, run_state_path, external_id="session-1")
        dispatch_target = MagicMock()
        dispatch_target.completion_status.return_value = "completed"
        dispatch_target.execution_status.return_value = "stopped"
        config = self._config(tmp_path, run_state_path, dispatch_target=dispatch_target)
        in_progress_issue = _full_issue(
            1, labels=("status:in-progress",), subtask_id="task-a"
        )
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        mock_list = fake_forge.list_issues_by_label
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        with (
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
            patch.object(
                completion_mod,
                "worktree_has_uncommitted_changes",
                FakeGcRuntimePorts(
                    uncommitted_changes={str(tmp_path / "w1"): False}
                ).worktree_has_uncommitted_changes,
            ),
            patch.object(
                completion_mod,
                "remote_branch_commit_sha_if_ahead",
                autospec=True,
                return_value=None,
            ),
            patch.object(
                completion_mod, "apply_human_review_escalation", autospec=True
            ) as mock_escalate,
            patch.object(completion_mod, "remove_worktree", autospec=True),
        ):
            mock_list.side_effect = lambda label, **_: (
                [in_progress_issue] if label == "status:in-progress" else []
            )
            report = run_dispatch_cycle(config)

        assert report.completion_events[0].to_dict()["action"] == "completed_no_commits"
        mock_escalate.assert_called_once()
        assert all(
            call.args != (1, "status:done") for call in mock_add_label.call_args_list
        ), mock_add_label.call_args_list

    def test_early_no_commit_exit_is_requeued_with_persisted_backoff(
        self, tmp_path, fake_forge
    ):
        """#675: 起動直後の通信断相当の終了は即時エスカレーションしない。"""
        run_state_path = tmp_path / "run_state.json"
        self._seed_active(tmp_path, run_state_path, started_at=time.time() - 10)
        config = self._config(
            tmp_path,
            run_state_path,
            early_death_window_seconds=120,
            max_early_death_retries=2,
            early_death_backoff_seconds=60,
        )
        in_progress_issue = _full_issue(
            1, labels=("status:in-progress",), subtask_id="task-a"
        )
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        fake_forge.list_issues_by_label.side_effect = lambda label, **_: (
            [in_progress_issue] if label == "status:in-progress" else []
        )
        fake_forge.list_open_prs.return_value = []
        fake_forge.list_prs.return_value = []

        with (
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
            _patch_gc_process_alive(return_value=False),
            patch.object(
                completion_mod,
                "worktree_has_uncommitted_changes",
                FakeGcRuntimePorts(
                    uncommitted_changes={str(tmp_path / "w1"): False}
                ).worktree_has_uncommitted_changes,
            ),
            patch.object(
                completion_mod,
                "worktree_has_new_commits",
                FakeGcRuntimePorts(
                    new_commits={(str(tmp_path / "w1"), "origin/main"): False}
                ).worktree_has_new_commits,
            ),
            patch.object(completion_mod, "remove_worktree", autospec=True),
            patch.object(
                completion_mod, "apply_human_review_escalation", autospec=True
            ) as mock_escalate,
        ):
            report = run_dispatch_cycle(config)

        assert report.completion_events[0].to_dict()["action"] == "early_death_requeued"
        assert "1" not in json.loads(run_state_path.read_text())["active_worktrees"]
        record = load_run_state(run_state_path).task_reclaim_counts[1]
        assert record.early_death_retry_count == 1
        assert record.early_death_retry_at > time.time()
        assert record.early_death_retry_pending is False
        mock_escalate.assert_not_called()
        fake_forge.add_label.assert_any_call(1, "status:queued")

    def test_early_no_commit_exit_escalates_after_retry_limit(
        self, tmp_path, fake_forge
    ):
        """#675: 回数を使い切った後は従来どおり人間確認へ安全に移行する。"""
        run_state_path = tmp_path / "run_state.json"
        self._seed_active(tmp_path, run_state_path, started_at=time.time() - 10)
        state = RunState(task_reclaim_counts={})
        state.active_worktrees = {
            "1": _active(
                worktree_path=str(tmp_path / "w1"), started_at=time.time() - 10
            )
        }
        state.task_reclaim_counts[1] = TaskReclaimRecord(early_death_retry_count=2)
        save_run_state(state, run_state_path)
        config = self._config(tmp_path, run_state_path, max_early_death_retries=2)
        in_progress_issue = _full_issue(1, labels=("status:in-progress",))
        fake_forge.list_issues_by_label.side_effect = lambda label, **_: (
            [in_progress_issue] if label == "status:in-progress" else []
        )
        fake_forge.list_open_prs.return_value = []
        fake_forge.list_prs.return_value = []

        with (
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
            _patch_gc_process_alive(return_value=False),
            patch.object(
                completion_mod,
                "worktree_has_uncommitted_changes",
                FakeGcRuntimePorts(
                    uncommitted_changes={str(tmp_path / "w1"): False}
                ).worktree_has_uncommitted_changes,
            ),
            patch.object(
                completion_mod,
                "worktree_has_new_commits",
                FakeGcRuntimePorts(
                    new_commits={(str(tmp_path / "w1"), "origin/main"): False}
                ).worktree_has_new_commits,
            ),
            patch.object(completion_mod, "remove_worktree", autospec=True),
            patch.object(
                completion_mod, "apply_human_review_escalation", autospec=True
            ) as mock_escalate,
        ):
            report = run_dispatch_cycle(config)

        assert report.completion_events[0].to_dict()["action"] == "completed_no_commits"
        mock_escalate.assert_called_once()

    def test_review_timeout_is_requeued_with_persisted_backoff(
        self, tmp_path, fake_forge
    ):
        """#795: review-timeoutの初回はqueuedへ再投入され、バックオフが永続化される。"""
        run_state_path = tmp_path / "run_state.json"
        self._seed_active(tmp_path, run_state_path, started_at=time.time() - 100)
        config = self._config(
            tmp_path,
            run_state_path,
            max_review_timeout_retries=2,
            review_timeout_backoff_seconds=60,
        )
        in_progress_issue = _full_issue(
            1, labels=("status:in-progress",), subtask_id="task-a"
        )
        outcome = OutcomeRecord(
            result="blocked",
            issue=1,
            pr=456,
            reason="review-timeout",
            review=ReviewSummary(bot="claude", rounds=1, verdict="timeout"),
            attempt=1,
        )
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        fake_forge.list_issues_by_label.side_effect = lambda label, **_: (
            [in_progress_issue] if label == "status:in-progress" else []
        )
        fake_forge.list_open_prs.return_value = []
        fake_forge.list_prs.return_value = []
        fake_forge.list_comments.return_value = [
            {
                "body": outcome.render(),
                "created_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        ]
        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        mock_remove_label = fake_forge.remove_label

        with (
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
            _patch_gc_process_alive(return_value=False),
            patch.object(
                completion_mod,
                "worktree_has_uncommitted_changes",
                FakeGcRuntimePorts(
                    uncommitted_changes={str(tmp_path / "w1"): False}
                ).worktree_has_uncommitted_changes,
            ),
            patch.object(
                completion_mod,
                "worktree_has_new_commits",
                FakeGcRuntimePorts(
                    new_commits={(str(tmp_path / "w1"), "origin/main"): False}
                ).worktree_has_new_commits,
            ),
            patch.object(completion_mod, "remove_worktree", autospec=True),
        ):
            report = run_dispatch_cycle(config)

        assert (
            report.completion_events[0].to_dict()["action"] == "blocked_review_timeout"
        )
        mock_add_label.assert_any_call(1, "status:queued")
        mock_remove_label.assert_called_once_with(1, "status:in-progress")

        persisted = json.loads(run_state_path.read_text())
        assert persisted["active_worktrees"] == {}
        record = persisted["task_reclaim_counts"]["1"]
        assert record["review_timeout_retry_count"] == 1
        assert record["review_timeout_retry_at"] > 0
        assert record["review_timeout_retry_pending"] is False

    def test_review_timeout_escalates_after_retry_limit(self, tmp_path, fake_forge):
        """#795: 2回目のreview-timeoutでstatus:blocked-human-reviewへエスカレーションする。"""
        run_state_path = tmp_path / "run_state.json"
        state = RunState(task_reclaim_counts={})
        state.active_worktrees = {
            "1": _active(
                worktree_path=str(tmp_path / "w1"), started_at=time.time() - 100
            )
        }
        state.task_reclaim_counts[1] = TaskReclaimRecord(
            review_timeout_retry_count=1,
            review_timeout_retry_at=100.0,
            review_timeout_retry_pending=False,
        )
        save_run_state(state, run_state_path)
        config = self._config(tmp_path, run_state_path, max_review_timeout_retries=2)
        in_progress_issue = _full_issue(1, labels=("status:in-progress",))
        outcome = OutcomeRecord(
            result="blocked",
            issue=1,
            pr=456,
            reason="review-timeout",
            review=ReviewSummary(bot="claude", rounds=1, verdict="timeout"),
            attempt=2,
        )
        fake_forge.list_issues_by_label.side_effect = lambda label, **_: (
            [in_progress_issue] if label == "status:in-progress" else []
        )
        fake_forge.list_open_prs.return_value = []
        fake_forge.list_prs.return_value = []
        fake_forge.list_comments.return_value = [
            {
                "body": outcome.render(),
                "created_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        ]
        fake_forge.add_label.reset_mock(side_effect=True)

        with (
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
            _patch_gc_process_alive(return_value=False),
            patch.object(
                completion_mod,
                "worktree_has_uncommitted_changes",
                FakeGcRuntimePorts(
                    uncommitted_changes={str(tmp_path / "w1"): False}
                ).worktree_has_uncommitted_changes,
            ),
            patch.object(
                completion_mod,
                "worktree_has_new_commits",
                FakeGcRuntimePorts(
                    new_commits={(str(tmp_path / "w1"), "origin/main"): False}
                ).worktree_has_new_commits,
            ),
            patch.object(completion_mod, "remove_worktree", autospec=True),
            patch.object(
                completion_mod, "apply_human_review_escalation", autospec=True
            ) as mock_escalate,
        ):
            report = run_dispatch_cycle(config)

        assert (
            report.completion_events[0].to_dict()["action"]
            == "escalated_review_timeout"
        )
        mock_escalate.assert_called_once()

    def test_dirty_worktree_completion_is_skipped(self, tmp_path, fake_forge):
        run_state_path = tmp_path / "run_state.json"
        self._seed_active(tmp_path, run_state_path)
        config = self._config(tmp_path, run_state_path)
        in_progress_issue = _full_issue(
            1, labels=("status:in-progress",), subtask_id="task-a"
        )
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        mock_list = fake_forge.list_issues_by_label
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.list_prs.reset_mock(side_effect=True)
        fake_forge.list_prs.return_value = []
        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        mock_remove_label = fake_forge.remove_label
        with (
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
            _patch_gc_process_alive(return_value=False),
            patch.object(
                completion_mod,
                "worktree_has_uncommitted_changes",
                FakeGcRuntimePorts(
                    uncommitted_changes={str(tmp_path / "w1"): True}
                ).worktree_has_uncommitted_changes,
            ),
            patch.object(
                completion_mod, "remove_worktree", autospec=True
            ) as mock_remove_worktree,
            patch(
                "orchestune.dispatch.rebase.check_footprint_deviation",
                autospec=True,
                return_value=[],
            ),
        ):
            mock_list.side_effect = lambda label, **_: (
                [in_progress_issue] if label == "status:in-progress" else []
            )
            report = run_dispatch_cycle(config)

        mock_remove_worktree.assert_not_called()
        mock_add_label.assert_not_called()
        mock_remove_label.assert_not_called()
        assert (
            report.completion_events[0].to_dict()["action"]
            == "completion_skipped_dirty_worktree"
        )

        persisted = json.loads(run_state_path.read_text())
        assert "1" in persisted["active_worktrees"]

    def test_dry_run_completion_does_not_mutate_or_call_github(
        self, tmp_path, fake_forge
    ):
        run_state_path = tmp_path / "run_state.json"
        self._seed_active(tmp_path, run_state_path)
        config = self._config(tmp_path, run_state_path, apply=False)
        in_progress_issue = _full_issue(
            1, labels=("status:in-progress",), subtask_id="task-a"
        )
        outcome = OutcomeRecord(result="done", issue=1)
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        mock_list = fake_forge.list_issues_by_label
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.list_prs.reset_mock(side_effect=True)
        fake_forge.list_prs.return_value = []
        fake_forge.list_comments.reset_mock(side_effect=True)
        fake_forge.list_comments.return_value = [
            {"body": outcome.render(), "created_at": "2026-01-01T00:00:00Z"}
        ]
        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        mock_remove_label = fake_forge.remove_label
        with (
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
            _patch_gc_process_alive(return_value=False),
            patch.object(
                completion_mod,
                "worktree_has_uncommitted_changes",
                FakeGcRuntimePorts(
                    uncommitted_changes={str(tmp_path / "w1"): False}
                ).worktree_has_uncommitted_changes,
            ),
            patch.object(
                completion_mod,
                "worktree_has_new_commits",
                FakeGcRuntimePorts(
                    new_commits={(str(tmp_path / "w1"), "origin/main"): True}
                ).worktree_has_new_commits,
            ),
            patch.object(
                completion_mod, "remove_worktree", autospec=True
            ) as mock_remove_worktree,
        ):
            mock_list.side_effect = lambda label, **_: (
                [in_progress_issue] if label == "status:in-progress" else []
            )
            report = run_dispatch_cycle(config)

        mock_remove_worktree.assert_not_called()
        mock_add_label.assert_not_called()
        mock_remove_label.assert_not_called()
        assert report.completion_events[0].to_dict()["action"] == "completed"
        assert not config.events_log_path.exists()

        persisted = json.loads(run_state_path.read_text())
        assert "1" in persisted["active_worktrees"]

    def test_no_commits_completion_frees_quota_without_promoting_dependents(
        self, tmp_path, fake_forge
    ):
        """#74: 空コミット完了はcompleted_subtask_idsに含めず依存先を昇格させないが、
        run_state側のクオータは解放する(worktree・ラベルはdispatch_gc側で片付け済みのため)。"""
        run_state_path = tmp_path / "run_state.json"
        self._seed_active(tmp_path, run_state_path)
        config = self._config(tmp_path, run_state_path)
        in_progress_issue = _full_issue(
            1, labels=("status:in-progress",), subtask_id="task-a"
        )
        blocked_issue = _full_issue(
            2,
            labels=("status:blocked",),
            subtask_id="task-b",
            depends_on=("task-a",),
        )
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        mock_list = fake_forge.list_issues_by_label
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.list_prs.reset_mock(side_effect=True)
        fake_forge.list_prs.return_value = []
        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        mock_remove_label = fake_forge.remove_label
        fake_forge.add_comment.reset_mock(side_effect=True)
        mock_add_comment = fake_forge.add_comment
        with (
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
            _patch_gc_process_alive(return_value=False),
            patch.object(
                completion_mod,
                "worktree_has_uncommitted_changes",
                FakeGcRuntimePorts(
                    uncommitted_changes={str(tmp_path / "w1"): False}
                ).worktree_has_uncommitted_changes,
            ),
            patch.object(
                completion_mod,
                "worktree_has_new_commits",
                FakeGcRuntimePorts(
                    new_commits={(str(tmp_path / "w1"), "origin/main"): False}
                ).worktree_has_new_commits,
            ),
            patch.object(
                completion_mod, "remove_worktree", autospec=True
            ) as mock_remove_worktree,
        ):
            mock_list.side_effect = lambda label, **_: (
                [in_progress_issue]
                if label == "status:in-progress"
                else ([blocked_issue] if label == "status:blocked" else [])
            )
            report = run_dispatch_cycle(config)

        assert report.completion_events[0].to_dict()["action"] == "completed_no_commits"
        mock_remove_worktree.assert_called_once_with(str(tmp_path / "w1"))
        mock_remove_label.assert_any_call(1, "status:in-progress")
        mock_add_label.assert_any_call(1, "status:blocked-human-review")
        mock_add_comment.assert_called_once()
        assert [event.to_dict() for event in report.promotion_events] == []
        assert all(
            call.args != (2, "status:queued") for call in mock_add_label.call_args_list
        )

        persisted = json.loads(run_state_path.read_text())
        assert "1" not in persisted["active_worktrees"]
        assert persisted["completed_worktrees"] == []

    def test_freed_quota_allows_new_task_to_launch_same_cycle(
        self, tmp_path, fake_forge
    ):
        """#193の核心: 完了検知でクオータが解放され、同一サイクル内で
        新規タスクが選出・起動されることを検証する（恒久停止バグの回帰テスト）。"""
        run_state_path = tmp_path / "run_state.json"
        self._seed_active(tmp_path, run_state_path)
        config = self._config(tmp_path, run_state_path)
        in_progress_issue = _full_issue(
            1, labels=("status:in-progress",), subtask_id="task-a"
        )
        queued_issue = _full_issue(2, footprint=("src/bar.py",), subtask_id="task-b")
        outcome = OutcomeRecord(result="done", issue=1)
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        mock_list = fake_forge.list_issues_by_label
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.list_prs.reset_mock(side_effect=True)
        fake_forge.list_prs.return_value = []
        fake_forge.list_comments.reset_mock(side_effect=True)
        fake_forge.list_comments.return_value = [
            {"body": outcome.render(), "created_at": "2026-01-01T00:00:00Z"}
        ]
        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        with (
            patch(
                "orchestune.worktree_ops.preparation.local_or_remote_branch_exists",
                autospec=True,
                return_value=False,
            ),
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
            _patch_gc_process_alive(return_value=False),
            patch.object(
                completion_mod,
                "worktree_has_uncommitted_changes",
                FakeGcRuntimePorts(
                    uncommitted_changes={str(tmp_path / "w1"): False}
                ).worktree_has_uncommitted_changes,
            ),
            patch.object(
                completion_mod,
                "worktree_has_new_commits",
                FakeGcRuntimePorts(
                    new_commits={(str(tmp_path / "w1"), "origin/main"): True}
                ).worktree_has_new_commits,
            ),
            patch.object(completion_mod, "remove_worktree", autospec=True),
            patch("orchestune.infra.git_cli.subprocess.run") as mock_subproc_run,
            patch("orchestune.dispatch.targets.subprocess.Popen") as mock_popen,
        ):

            def _list(label, **_):
                if label == "status:in-progress":
                    return [in_progress_issue]
                if label == "status:queued":
                    return [queued_issue]
                return []

            mock_list.side_effect = _list
            # #943: dispatchのlaunchはclaim_task経由になり、起動対象issue(#2)を
            # `forge.get_issue`で再取得・再検証する。
            fake_forge.get_issue.reset_mock(side_effect=True)
            fake_forge.get_issue.side_effect = lambda n: (
                queued_issue if int(n) == 2 else in_progress_issue
            )
            mock_subproc_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout="", stderr=""
            )
            mock_popen.return_value.pid = 4_200_999
            report = run_dispatch_cycle(config)

        assert [t.issue_number for t in report.selected] == [2]
        mock_add_label.assert_any_call(2, "status:in-progress")

        persisted = json.loads(run_state_path.read_text())
        assert "1" not in persisted["active_worktrees"]
        assert "2" in persisted["active_worktrees"]


class TestRunDispatchCycleNotNeeded:
    """#280: status:not-neededラベル検知による完全自動クローズ・依存解決。"""

    def _config(self, tmp_path, run_state_path, **overrides):
        defaults = dict(
            max_concurrent=1,
            max_launches_per_window=2,
            window_seconds=3600,
            run_state_path=run_state_path,
            worktree_root=tmp_path / "worktrees",
            log_dir=tmp_path / "logs",
            events_log_path=tmp_path / "events.jsonl",
            apply=True,
        )
        defaults.update(overrides)
        return DispatcherConfig(parent_issue_number=100, **defaults)

    def _seed_active(self, tmp_path, run_state_path, **overrides):
        defaults = dict(
            issue_number=1,
            branch="claude/issue-1-task-a",
            worktree_path=str(tmp_path / "w1"),
            pid=UNUSED_PID,
            started_at=1_699_999_000.0,
            declared_footprint=("src/foo.py",),
        )
        defaults.update(overrides)
        save_run_state(
            RunState(
                active_worktrees={"1": flat_active_worktree(**defaults)},
                launch_history=[],
            ),
            run_state_path,
        )

    def test_not_needed_label_closes_issue_regardless_of_pr_or_process_state(
        self, tmp_path, fake_forge
    ):
        """セッションがコミット・PRを一切作らない対応不要ケースでも、
        PID/PR存在に依存せずラベル検知だけで完了・クローズできることを検証する
        （#250で観測された、永遠にstatus:in-progressのままスタックする問題の回帰テスト）。"""
        run_state_path = tmp_path / "run_state.json"
        self._seed_active(tmp_path, run_state_path)
        config = self._config(tmp_path, run_state_path)
        not_needed_issue = _full_issue(
            1, labels=("status:not-needed",), subtask_id="task-a"
        )
        fake_forge.get_issue.return_value = replace(not_needed_issue, state="CLOSED")
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        mock_list = fake_forge.list_issues_by_label
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.remove_label.reset_mock(side_effect=True)
        mock_remove_label = fake_forge.remove_label
        fake_forge.close_issue.reset_mock(side_effect=True)
        mock_close_issue = fake_forge.close_issue
        with (
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
            # プロセスは生きたまま・PRも存在しない、という「対応不要」の典型状態
            _patch_gc_process_alive(return_value=True),
            patch.object(
                completion_mod,
                "worktree_has_uncommitted_changes",
                FakeGcRuntimePorts(
                    uncommitted_changes={str(tmp_path / "w1"): False}
                ).worktree_has_uncommitted_changes,
            ),
            patch.object(
                completion_mod, "remove_worktree", autospec=True
            ) as mock_remove_worktree,
        ):
            mock_list.side_effect = lambda label, **_: (
                [not_needed_issue] if label == "status:not-needed" else []
            )
            report = run_dispatch_cycle(config)

        mock_remove_worktree.assert_called_once_with(str(tmp_path / "w1"))
        fake_forge.add_label.assert_any_call(1, "status:not-needed")
        mock_remove_label.assert_any_call(1, "status:in-progress")
        mock_close_issue.assert_called_once()
        assert mock_close_issue.call_args.args[0] == 1
        assert mock_close_issue.call_args.args[1] == "not planned"
        assert [event.to_dict() for event in report.completion_events] == [
            {
                "issue_number": 1,
                "worktree_path": str(tmp_path / "w1"),
                "action": "not_needed",
                "subtask_id": "task-a",
            }
        ]

        persisted = json.loads(run_state_path.read_text())
        assert persisted["active_worktrees"] == {}

    def test_dry_run_not_needed_does_not_call_github_or_mutate(
        self, tmp_path, fake_forge
    ):
        run_state_path = tmp_path / "run_state.json"
        self._seed_active(tmp_path, run_state_path)
        config = self._config(tmp_path, run_state_path, apply=False)
        not_needed_issue = _full_issue(
            1, labels=("status:not-needed",), subtask_id="task-a"
        )
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        mock_list = fake_forge.list_issues_by_label
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.remove_label.reset_mock(side_effect=True)
        mock_remove_label = fake_forge.remove_label
        fake_forge.close_issue.reset_mock(side_effect=True)
        mock_close_issue = fake_forge.close_issue
        with (
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
            _patch_gc_process_alive(return_value=True),
            patch.object(
                completion_mod,
                "worktree_has_uncommitted_changes",
                FakeGcRuntimePorts(
                    uncommitted_changes={str(tmp_path / "w1"): False}
                ).worktree_has_uncommitted_changes,
            ),
            patch.object(
                completion_mod, "remove_worktree", autospec=True
            ) as mock_remove_worktree,
        ):
            mock_list.side_effect = lambda label, **_: (
                [not_needed_issue] if label == "status:not-needed" else []
            )
            report = run_dispatch_cycle(config)

        mock_remove_worktree.assert_not_called()
        mock_remove_label.assert_not_called()
        mock_close_issue.assert_not_called()
        assert report.completion_events[0].to_dict()["action"] == "not_needed"

        persisted = json.loads(run_state_path.read_text())
        assert "1" in persisted["active_worktrees"]

    def test_blocked_task_promotes_when_dependency_is_not_needed(
        self, tmp_path, fake_forge
    ):
        """対応不要と判定された依存先も、status:done同様に依存解決済みとして
        扱われ、後続のstatus:blockedタスクがstatus:queuedへ昇格すること。"""
        run_state_path = tmp_path / "run_state.json"
        config = self._config(tmp_path, run_state_path, max_concurrent=2)
        not_needed_issue = _full_issue(
            1, labels=("status:not-needed",), subtask_id="task-a"
        )
        blocked_issue = _full_issue(
            2,
            labels=("status:blocked",),
            subtask_id="task-b",
            depends_on=("task-a",),
        )
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        mock_list = fake_forge.list_issues_by_label
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        mock_remove_label = fake_forge.remove_label
        fake_forge.get_issue.return_value = blocked_issue
        fake_forge.get_issue_labels.side_effect = (
            ("status:not-needed",),
            ("status:queued",),
        )
        fake_forge.get_issue_state_and_labels.return_value = (
            "OPEN",
            ("status:queued",),
        )
        with (
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
        ):

            def _list(label, **_):
                if label == "status:not-needed":
                    return [not_needed_issue]
                if label == "status:blocked":
                    return [blocked_issue]
                return []

            mock_list.side_effect = _list
            report = run_dispatch_cycle(config)

        mock_remove_label.assert_any_call(2, "status:blocked")
        mock_add_label.assert_any_call(2, "status:queued")
        assert [event.to_dict() for event in report.promotion_events] == [
            {"issue_number": 2, "subtask_id": "task-b", "intent_id": ANY}
        ]
