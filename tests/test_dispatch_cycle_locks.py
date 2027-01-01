"""dispatch_cycle内の外部ロック同期（dispatch_locks.py関連）テスト。

`tests/test_dispatch_cycle.py`の肥大化解消のため、外部ロックの判定・適用と、
自己ロック回避のためのブランチ名正規化テストを分割している（#343）。
"""

from unittest.mock import patch

import pytest

import orchestune.dispatch.cycle.run as cycle_run
import orchestune.dispatch.phase.rebase as phase_rebase
from orchestune.branch_naming import build_task_branch_name
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.run import run_dispatch_cycle
from orchestune.dispatch.locks import (
    ExternalLockConflict,
    ExternalLockScanResult,
)
from orchestune.dispatch.phase.rebase import (
    _apply_external_lock_sync,
    _is_base_or_parent_branch,
    _sync_external_locks,
    ensure_parent_branch_ready,
)
from orchestune.dispatch.phase.rebase import (
    _decide_external_lock_sync as _decide_external_lock_sync_impl,
)
from orchestune.infra.process_utils import (
    assert_run_state_lock_held,
    is_run_state_lock_held,
    run_state_lock,
)
from orchestune.issue_notice import notice_marker, render_notice
from orchestune.ledger.run_state import (
    RunState,
)
from orchestune.models import PrRecord
from tests.dispatch_io_ports_support import FakeGitBranchPort
from tests.dispatch_lock_test_support import LockDependencyTestView
from tests.dispatch_test_support import (
    flat_active_worktree,
    stub_label_actor_permission,
)
from tests.dispatch_test_support import make_footprint_issue as _full_issue
from tests.dispatch_test_support import make_test_task as _task
from tests.dispatch_test_support import (
    patch_gc_process_alive as _patch_gc_process_alive,
)
from tests.dispatch_test_support import save_locked_run_state as save_run_state

pytestmark = pytest.mark.integration


def _decide_external_lock_sync(tasks_by_issue, prs, run_state, *, branch_port=None):
    return _decide_external_lock_sync_impl(
        tasks_by_issue,
        prs,
        run_state,
        view=LockDependencyTestView.from_tasks(list(tasks_by_issue.values())),
        branch_port=branch_port,
    )


@pytest.fixture(autouse=True)
def _stub_label_actor_permission_by_default(fake_forge):
    """#119のactor権限検証が実際の`gh api`を叩かないようスタブする。"""
    stub_label_actor_permission(fake_forge)


@pytest.mark.parametrize("apply", [False, True])
def test_sync_completed_dependency_unlock_uses_config_and_existing_apply(
    fake_forge, apply, tmp_path
):
    dep = _task(2, subtask_id="dep", parent_number=100, status_labels=("status:done",))
    task = _task(
        1,
        parent_number=100,
        depends_on=("dep",),
        status_labels=("status:queued", "status:external-lock"),
    )
    branch = build_task_branch_name(2, "dep")
    fake_forge.get_current_branch_tip_sha_if_merged_into.return_value = "a" * 40
    config = DispatcherConfig(
        parent_issue_number=100,
        apply=apply,
        forge=fake_forge,
        events_log_path=tmp_path / "events.jsonl",
    )
    port = FakeGitBranchPort(
        remote_branches=["origin/" + branch],
        changed_files={("origin/" + branch, "origin/main"): None},
    )
    with patch("orchestune.dispatch.phase.rebase._notify_external_locks") as notify:
        result = _sync_external_locks(
            {1: task, 2: dep},
            [],
            RunState(),
            config,
            view=LockDependencyTestView.from_tasks([dep, task]),
            branch_port=port,
        )
    assert result.to_unlock == [task]
    fake_forge.get_current_branch_tip_sha_if_merged_into.assert_called_once_with(
        branch, "parent/issue-100"
    )
    if apply:
        fake_forge.remove_label.assert_called_once_with(1, "status:external-lock")
        fake_forge.add_label.assert_called_once_with(1, "status:queued")
        notify.assert_called_once()
    else:
        fake_forge.remove_label.assert_not_called()
        fake_forge.add_label.assert_not_called()
        fake_forge.add_comment.assert_not_called()
        notify.assert_not_called()


class TestIsBaseOrParentBranch:
    """#677: 親ブランチ（parent/issue-*）・ベースブランチ除外の仕様固定。

    `_is_base_or_parent_branch`は`_decide_external_lock_sync`が外部タスク
    ブランチをスキャンする前段で、ベースブランチ自身や`--parent-issue`運用の
    親ブランチを誤って競合ブランチとして扱わないための除外判定。
    """

    @pytest.mark.parametrize(
        "branch_name",
        [
            "main",
            "master",
            "HEAD",
            "origin/main",
            "origin/HEAD",
        ],
    )
    def test_excludes_base_branches(self, branch_name):
        assert _is_base_or_parent_branch(branch_name) is True

    @pytest.mark.parametrize(
        "branch_name",
        [
            "parent/issue-181",
            "origin/parent/issue-181",
            "parent/issue-1",
        ],
    )
    def test_excludes_generic_parent_issue_branch(self, branch_name):
        assert _is_base_or_parent_branch(branch_name) is True

    def test_does_not_exclude_unrelated_branch(self):
        assert _is_base_or_parent_branch("feature/foo") is False
        assert _is_base_or_parent_branch("origin/someone-elses-branch") is False


class TestDecideExternalLockSync:
    """decide層: githubからの読み取りとscan_external_locksの純粋計算のみを行い、
    ラベルの書き込みは行わない。"""

    def test_no_bare_branches_means_no_locks(self):
        run_state = RunState(active_worktrees={})
        port = FakeGitBranchPort(remote_branches=[])
        result = _decide_external_lock_sync({}, [], run_state, branch_port=port)
        assert result.to_lock == []
        assert result.to_unlock == []

    def test_ignores_invalid_remote_branch_name(self):
        run_state = RunState(active_worktrees={})
        task = _task(issue_number=1, footprint=("src/foo.py",))
        port = FakeGitBranchPort(remote_branches=["origin/feature/foo@bar"])
        result = _decide_external_lock_sync({1: task}, [], run_state, branch_port=port)
        assert result.to_lock == []
        assert result.to_unlock == []

    def test_diff_failure_keeps_existing_lock_and_locks_queued_tasks(self):
        """#245: 差分取得不能（branch_changed_files=None）はfail closed。
        既存のexternal-lockは解除されず、footprintを持つqueued taskはlockされる。"""
        run_state = RunState(active_worktrees={})
        locked_task = _task(
            issue_number=1,
            footprint=("src/foo.py",),
            status_labels=("status:external-lock",),
        )
        queued_task = _task(
            issue_number=2,
            footprint=("src/bar.py",),
            status_labels=("status:queued",),
        )
        port = FakeGitBranchPort(
            remote_branches=["origin/main", "origin/feat/x"],
            ref_shas={"origin/main": "a" * 40, "origin/feat/x": "b" * 40},
            changed_files={("origin/feat/x", "origin/main"): None},
        )
        result = _decide_external_lock_sync(
            {1: locked_task, 2: queued_task}, [], run_state, branch_port=port
        )
        assert result.to_unlock == []
        assert [t.issue_number for t in result.to_lock] == [2]

    def test_parent_branch_diff_does_not_lock_overlapping_child_task(self):
        """#677: 先行サブタスクのマージで親ブランチ（parent/issue-*）に差分が
        生じても、footprintが重なる後続タスクをexternal-lockしない。

        `test_unrelated_external_branch_still_locks_overlapping_task`の対にな
        る陽性ケース: 同じ重なるfootprintでも、ブランチが親ブランチであれば
        ロックされないことを確認する。"""
        run_state = RunState(active_worktrees={})
        queued_task = _task(issue_number=2, footprint=("src/shared.py",))
        port = FakeGitBranchPort(remote_branches=["origin/parent/issue-181"])
        with patch.object(
            port, "branch_changed_files", wraps=port.branch_changed_files
        ) as mock_branch_files:
            result = _decide_external_lock_sync(
                {2: queued_task}, [], run_state, branch_port=port
            )
        mock_branch_files.assert_not_called()
        assert result.to_lock == []
        assert result.to_unlock == []


class TestApplyExternalLockSync:
    def test_unlocking_blocked_task_does_not_requeue_it(self, tmp_path, fake_forge):
        task = _task(status_labels=("status:blocked", "status:external-lock"))
        lock_result = ExternalLockScanResult(to_lock=[], to_unlock=[task])

        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        mock_remove_label = fake_forge.remove_label
        _apply_external_lock_sync(
            lock_result,
            DispatcherConfig(
                parent_issue_number=100,
                events_log_path=tmp_path / "events.jsonl",
                apply=True,
            ),
        )

        mock_remove_label.assert_called_once_with(1, "status:external-lock")
        mock_add_label.assert_not_called()

    def test_unlocking_in_progress_task_does_not_requeue_it(self, tmp_path, fake_forge):
        task = _task(status_labels=("status:in-progress", "status:external-lock"))
        lock_result = ExternalLockScanResult(to_lock=[], to_unlock=[task])

        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        mock_remove_label = fake_forge.remove_label
        _apply_external_lock_sync(
            lock_result,
            DispatcherConfig(
                parent_issue_number=100,
                events_log_path=tmp_path / "events.jsonl",
                apply=True,
            ),
        )

        mock_remove_label.assert_called_once_with(1, "status:external-lock")
        mock_add_label.assert_not_called()

    def test_unlocking_queued_task_requeues_it(self, tmp_path, fake_forge):
        task = _task(status_labels=("status:queued", "status:external-lock"))
        lock_result = ExternalLockScanResult(to_lock=[], to_unlock=[task])

        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        mock_remove_label = fake_forge.remove_label
        _apply_external_lock_sync(
            lock_result,
            DispatcherConfig(
                parent_issue_number=100,
                events_log_path=tmp_path / "events.jsonl",
                apply=True,
            ),
        )

        mock_remove_label.assert_called_once_with(1, "status:external-lock")
        mock_add_label.assert_called_once_with(1, "status:queued")


class TestRunDispatchCycleBranchNormalization:
    """#194: リモートブランチ名のorigin/プレフィックス正規化。"""

    def test_does_not_self_lock_own_active_branch(self, tmp_path, fake_forge):
        run_state_path = tmp_path / "run_state.json"
        save_run_state(
            RunState(
                active_worktrees={
                    "1": flat_active_worktree(
                        issue_number=1,
                        branch="claude/issue-1-task-a",
                        worktree_path=str(tmp_path / "w1"),
                        pid=4_200_111,
                        started_at=1_699_999_000.0,
                        declared_footprint=("src/shared.py",),
                    )
                },
                launch_history=[],
            ),
            run_state_path,
        )
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            max_concurrent=2,
            max_launches_per_window=2,
            window_seconds=3600,
            run_state_path=run_state_path,
            worktree_root=tmp_path / "worktrees",
            log_dir=tmp_path / "logs",
            apply=False,
        )
        queued_issue = _full_issue(2, footprint=("src/shared.py",))
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        mock_list = fake_forge.list_issues_by_label
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        port = FakeGitBranchPort(
            remote_branches=["origin/claude/issue-1-task-a"],
            changed_files={
                ("origin/claude/issue-1-task-a", "origin/main"): ["src/shared.py"]
            },
        )
        with (
            patch.object(
                phase_rebase, "list_remote_branches", port.list_remote_branches
            ),
            patch.object(
                phase_rebase, "branch_changed_files", port.branch_changed_files
            ),
            _patch_gc_process_alive(return_value=True),
            patch(
                "orchestune.dispatch.rebase.check_footprint_deviation",
                autospec=True,
                return_value=[],
            ),
        ):
            mock_list.side_effect = lambda label, **_: (
                [queued_issue] if label == "status:queued" else []
            )
            report = run_dispatch_cycle(config)

        assert report.lock_changes["to_lock"] == []

    def test_excludes_branch_with_open_pr_multisegment_headref(
        self, tmp_path, fake_forge
    ):
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            max_concurrent=2,
            max_launches_per_window=2,
            window_seconds=3600,
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            log_dir=tmp_path / "logs",
            apply=False,
        )
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        fake_forge.list_issues_by_label.return_value = []
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = [
            PrRecord(number=1, head_ref="feature/foo", changed_files=("src/x.py",))
        ]
        port = FakeGitBranchPort(remote_branches=["origin/feature/foo"])
        with (
            patch.object(
                phase_rebase, "list_remote_branches", port.list_remote_branches
            ),
            patch.object(
                phase_rebase, "branch_changed_files", wraps=port.branch_changed_files
            ) as mock_branch_files,
        ):
            run_dispatch_cycle(config)

        mock_branch_files.assert_not_called()

    def test_parent_branch_diff_does_not_block_child_task_scheduling(
        self, tmp_path, fake_forge
    ):
        """#677: `--parent-issue`運用で先行サブタスクが親ブランチにマージされ
        差分が生じても、footprintが重なる後続の子タスクが
        `status:external-lock`で永久ブロックされず、正常にスケジュール対象
        であり続けることをエンドツーエンドで検証する回帰テスト。

        親ブランチの除外は常に`parent/issue-*`プレフィックスで判定する。"""
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            max_concurrent=2,
            max_launches_per_window=2,
            window_seconds=3600,
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            log_dir=tmp_path / "logs",
            apply=False,
        )
        queued_issue = _full_issue(2, footprint=("src/shared.py",), parent_number=181)
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        mock_list = fake_forge.list_issues_by_label
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        port = FakeGitBranchPort(remote_branches=["origin/parent/issue-181"])
        with (
            patch.object(
                phase_rebase, "list_remote_branches", port.list_remote_branches
            ),
            patch.object(
                phase_rebase, "branch_changed_files", wraps=port.branch_changed_files
            ) as mock_branch_files,
        ):
            mock_list.side_effect = lambda label, **_: (
                [queued_issue] if label == "status:queued" else []
            )
            report = run_dispatch_cycle(config)

        mock_branch_files.assert_not_called()
        assert report.lock_changes["to_lock"] == []
        assert report.lock_changes["to_unlock"] == []
        assert [t.issue_number for t in report.selected] == [2]

    def test_unrelated_external_branch_still_locks_overlapping_task(
        self, tmp_path, fake_forge
    ):
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            max_concurrent=2,
            max_launches_per_window=2,
            window_seconds=3600,
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            log_dir=tmp_path / "logs",
            apply=False,
        )
        queued_issue = _full_issue(1, footprint=("src/shared.py",))
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        mock_list = fake_forge.list_issues_by_label
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        port = FakeGitBranchPort(
            remote_branches=["origin/someone-elses-branch"],
            changed_files={
                ("origin/someone-elses-branch", "origin/main"): ["src/shared.py"]
            },
        )
        with (
            patch.object(
                phase_rebase, "list_remote_branches", port.list_remote_branches
            ),
            patch.object(
                phase_rebase, "branch_changed_files", port.branch_changed_files
            ),
        ):
            mock_list.side_effect = lambda label, **_: (
                [queued_issue] if label == "status:queued" else []
            )
            report = run_dispatch_cycle(config)

        assert [t.issue_number for t in report.lock_changes["to_lock"]] == [1]


class TestExternalLockNotice:
    """#787: ロック理由（衝突相手・衝突ファイル）を対象Issueのコメントへ残す。"""

    def _config(self, tmp_path, apply=True):
        return DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            apply=apply,
        )

    def test_posts_conflict_detail_for_newly_locked_task(self, tmp_path, fake_forge):
        task = _task(status_labels=("status:queued",))
        lock_result = ExternalLockScanResult(
            to_lock=[task],
            to_unlock=[],
            conflicts={
                1: (
                    ExternalLockConflict(
                        kind="branch",
                        source="fix/issue-777-branch-naming",
                        files=("tests/conftest.py",),
                    ),
                )
            },
        )

        _apply_external_lock_sync(lock_result, self._config(tmp_path))

        body = fake_forge.add_comment.call_args.args[1]
        assert notice_marker("external-lock") in body
        assert "fix/issue-777-branch-naming" in body
        assert "tests/conftest.py" in body

    def test_posts_conflict_detail_for_task_that_stays_locked(
        self, tmp_path, fake_forge
    ):
        """継続ロック中のタスクは`to_lock`に載らないが、理由は残す必要がある。"""
        lock_result = ExternalLockScanResult(
            to_lock=[],
            to_unlock=[],
            conflicts={
                695: (
                    ExternalLockConflict(
                        kind="branch",
                        source="fix/issue-777-branch-naming",
                        files=("tests/conftest.py",),
                    ),
                )
            },
        )

        _apply_external_lock_sync(lock_result, self._config(tmp_path))

        assert fake_forge.add_comment.call_args.args[0] == 695

    def test_does_not_post_when_not_applying(self, tmp_path, fake_forge):
        task = _task(status_labels=("status:queued",))
        lock_result = ExternalLockScanResult(
            to_lock=[task],
            to_unlock=[],
            conflicts={
                1: (
                    ExternalLockConflict(
                        kind="branch", source="feat/x", files=("a.py",)
                    )
                )
            },
        )

        _apply_external_lock_sync(lock_result, self._config(tmp_path, apply=False))

        fake_forge.add_comment.assert_not_called()

    def test_does_not_repost_unchanged_reason(self, tmp_path, fake_forge):
        conflicts = {
            1: (ExternalLockConflict(kind="branch", source="feat/x", files=("a.py",)),)
        }
        lock_result = ExternalLockScanResult(
            to_lock=[_task(status_labels=("status:queued",))],
            to_unlock=[],
            conflicts=conflicts,
        )
        posted: list[str] = []
        fake_forge.add_comment.side_effect = lambda number, body: posted.append(body)
        fake_forge.list_comments.side_effect = lambda number: [
            {"body": body} for body in posted
        ]

        config = self._config(tmp_path)
        _apply_external_lock_sync(lock_result, config)
        _apply_external_lock_sync(lock_result, config)

        assert len(posted) == 1

    def test_posts_release_notice_only_when_a_reason_was_recorded(
        self, tmp_path, fake_forge
    ):
        """ロック理由を書いたIssueにだけ解除を伝える。理由を書いていない
        Issue（本機能導入前のロックや`dry run`サイクル）には触れない。"""
        unlocked = _task(status_labels=("status:queued", "status:external-lock"))
        lock_result = ExternalLockScanResult(to_lock=[], to_unlock=[unlocked])
        fake_forge.list_comments.return_value = []

        _apply_external_lock_sync(lock_result, self._config(tmp_path))
        fake_forge.add_comment.assert_not_called()

        fake_forge.list_comments.return_value = [
            {"body": render_notice("external-lock", "ロック中です")}
        ]
        _apply_external_lock_sync(lock_result, self._config(tmp_path))
        assert (
            notice_marker("external-lock") in (fake_forge.add_comment.call_args.args[1])
        )

    def test_renders_fail_closed_kinds_without_file_list(self, tmp_path, fake_forge):
        """差分を取得できないブランチは衝突ファイルを特定できないため、
        件数へ丸めて毎サイクル同じ本文になるようにする。"""
        lock_result = ExternalLockScanResult(
            to_lock=[_task(status_labels=("status:queued",))],
            to_unlock=[],
            conflicts={
                1: (
                    ExternalLockConflict(kind="branch-diff-unknown", source="feat/a"),
                    ExternalLockConflict(kind="branch-diff-unknown", source="feat/b"),
                )
            },
        )

        _apply_external_lock_sync(lock_result, self._config(tmp_path))

        body = fake_forge.add_comment.call_args.args[1]
        assert "2" in body
        assert "feat/a" not in body


class TestExternalLockReleaseNoticeRetry:
    """PR#789レビュー(Codex P2): 解除通知が一度失われても次サイクルで書き直す。

    ラベルは通知より先に外れるため、投稿に失敗したタスクは次サイクルの
    `to_unlock`には現れない。再試行キューが無いと、Issue上の最後の通知が
    「ロック中」のまま永久に取り残される。
    """

    def _config(self, tmp_path):
        return DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            apply=True,
        )

    def test_failed_release_notice_is_queued_for_retry(self, tmp_path, fake_forge):
        task = _task(status_labels=("status:queued", "status:external-lock"))
        run_state = RunState()
        fake_forge.list_comments.side_effect = RuntimeError("504 Gateway Timeout")

        _apply_external_lock_sync(
            ExternalLockScanResult(to_lock=[], to_unlock=[task]),
            self._config(tmp_path),
            run_state,
        )

        assert run_state.pending_lock_release_notices == [1]

    def test_queued_release_notice_is_retried_without_the_task_in_to_unlock(
        self, tmp_path, fake_forge
    ):
        run_state = RunState(pending_lock_release_notices=[1])
        fake_forge.list_comments.return_value = [
            {"body": render_notice("external-lock", "ロック中です")}
        ]

        _apply_external_lock_sync(
            ExternalLockScanResult(to_lock=[], to_unlock=[]),
            self._config(tmp_path),
            run_state,
        )

        assert fake_forge.add_comment.call_args.args[0] == 1
        assert run_state.pending_lock_release_notices == []

    def test_issue_without_a_prior_notice_leaves_the_queue(self, tmp_path, fake_forge):
        """通知そのものが無いIssueは書く必要がない。永久に再試行しない。"""
        run_state = RunState(pending_lock_release_notices=[1])
        fake_forge.list_comments.return_value = []

        _apply_external_lock_sync(
            ExternalLockScanResult(to_lock=[], to_unlock=[]),
            self._config(tmp_path),
            run_state,
        )

        fake_forge.add_comment.assert_not_called()
        assert run_state.pending_lock_release_notices == []

    def test_relocked_task_drops_out_of_the_queue(self, tmp_path, fake_forge):
        """再ロックされたタスクはロック理由の通知で本文が上書きされる。"""
        task = _task(status_labels=("status:queued",))
        run_state = RunState(pending_lock_release_notices=[1])
        fake_forge.list_comments.return_value = []

        _apply_external_lock_sync(
            ExternalLockScanResult(
                to_lock=[task],
                to_unlock=[],
                conflicts={
                    1: (
                        ExternalLockConflict(
                            kind="branch", source="feat/x", files=("a.py",)
                        ),
                    )
                },
            ),
            self._config(tmp_path),
            run_state,
        )

        assert run_state.pending_lock_release_notices == []
        assert "ロック中" in fake_forge.add_comment.call_args.args[1]


class TestDispatchCycleRunStateLock:
    """Issue #933: run_dispatch_cycle が run_state_lock を通じて排他制御を行うことの検証。"""

    @pytest.mark.uses_real_file_lock
    def test_run_dispatch_cycle_holds_run_state_lock_during_execution(
        self, tmp_path, fake_forge
    ):
        """サイクル実行中は run_state_lock が保持され、ネストした取得も再入可能であること。"""
        run_state_path = tmp_path / "run_state.json"
        lock_path = run_state_path.with_suffix(".lock")
        config = DispatcherConfig(
            parent_issue_number=100,
            run_state_path=run_state_path,
            events_log_path=tmp_path / "events.jsonl",
            apply=False,
            forge=fake_forge,
        )

        observed_held_inside = False
        observed_nested_held = False

        def hook_load_run_state(path):
            nonlocal observed_held_inside, observed_nested_held
            observed_held_inside = is_run_state_lock_held(lock_path)
            assert_run_state_lock_held(lock_path)

            # ネストした再入取得を検証
            with run_state_lock(lock_path):
                observed_nested_held = is_run_state_lock_held(lock_path)
                assert_run_state_lock_held(lock_path)

            return RunState()

        with patch(
            "orchestune.dispatch.cycle.run.load_run_state",
            side_effect=hook_load_run_state,
        ):
            run_dispatch_cycle(config)

        assert observed_held_inside is True
        assert observed_nested_held is True
        # サイクル完了後は解放されていること
        assert is_run_state_lock_held(lock_path) is False
        with pytest.raises(RuntimeError, match="run_state lock must be held"):
            assert_run_state_lock_held(lock_path)

    @pytest.mark.uses_real_file_lock
    def test_run_dispatch_cycle_fails_with_contention_diagnostic_when_lock_held(
        self, tmp_path, fake_forge, monkeypatch
    ):
        """外部プロセスがロック保持中の場合、即座に競合診断メッセージを伴って失敗すること。"""
        monkeypatch.setattr(cycle_run, "DISPATCH_STATE_LOCK_WAIT_SECONDS", 0.05)
        run_state_path = tmp_path / "run_state.json"
        lock_path = run_state_path.with_suffix(".lock")
        config = DispatcherConfig(
            parent_issue_number=100,
            run_state_path=run_state_path,
            events_log_path=tmp_path / "events.jsonl",
            apply=False,
            forge=fake_forge,
        )

        from orchestune.infra.process_utils import FileLock

        external_lock = FileLock(lock_path)
        external_lock.acquire()
        try:
            with pytest.raises(RuntimeError) as exc_info:
                run_dispatch_cycle(config)

            error_msg = str(exc_info.value)
            assert str(lock_path) in error_msg
            assert "run_state lock" in error_msg
            assert "another process is currently holding the lock" in error_msg
            assert "retry" in error_msg
        finally:
            external_lock.release()


class TestEscalatedExternalLockNotice:
    """#1654: エスカレーション中のタスクには「自動起動しない」旨の本文を投稿する。"""

    def _config(self, tmp_path):
        return DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            apply=True,
        )

    def _conflicts(self):
        return {
            1654: (
                ExternalLockConflict(
                    kind="branch",
                    source="fix/issue-777-branch-naming",
                    files=("tests/conftest.py",),
                ),
            )
        }

    def test_escalated_task_gets_no_auto_start_notice(self, tmp_path, fake_forge):
        lock_result = ExternalLockScanResult(
            to_lock=[],
            to_unlock=[],
            conflicts=self._conflicts(),
            escalated_issues=frozenset({1654}),
        )

        _apply_external_lock_sync(lock_result, self._config(tmp_path))

        body = fake_forge.add_comment.call_args.args[1]
        assert "自動では起動しません" in body
        assert "人の確認待ち" in body
        assert "status:blocked-human-review" not in body

    def test_non_escalated_task_keeps_existing_notice(self, tmp_path, fake_forge):
        lock_result = ExternalLockScanResult(
            to_lock=[],
            to_unlock=[],
            conflicts=self._conflicts(),
        )

        _apply_external_lock_sync(lock_result, self._config(tmp_path))

        body = fake_forge.add_comment.call_args.args[1]
        assert "人の確認待ち" not in body
        assert "自動では起動しません" not in body

    def test_escalated_release_notice_is_used_for_escalated_task(
        self, tmp_path, fake_forge
    ):
        unlocked = _task(
            status_labels=("status:blocked-human-review", "status:external-lock")
        )
        lock_result = ExternalLockScanResult(
            to_lock=[],
            to_unlock=[unlocked],
            escalated_issues=frozenset({unlocked.issue_number}),
        )
        fake_forge.list_comments.return_value = [
            {"body": render_notice("external-lock", "ロック中です")}
        ]

        _apply_external_lock_sync(lock_result, self._config(tmp_path))

        body = fake_forge.add_comment.call_args.args[1]
        assert "起動候補に戻ります" not in body
        assert "自動では起動しません" in body


class TestExecuteCycleLockSplit:
    """Issue #2235: readonly_prefetch and deferred auto-rebase run outside run_state.lock."""

    def _rebase_env(self, tmp_path, fake_forge):
        from unittest.mock import MagicMock

        from tests.dispatch_test_support import (
            make_test_active_worktree,
            make_test_task,
        )

        wt = tmp_path / "wt1"
        wt.mkdir()
        run_state_path = tmp_path / "run_state.json"
        active = make_test_active_worktree(
            issue_number=1,
            branch="task/issue-1-t1",
            worktree_path=str(wt),
            base_branch="origin/main",
            declared_footprint=("a.py",),
        )
        task = make_test_task(issue_number=1, footprint=("a.py",))
        mock_target = MagicMock()
        mock_target.launch.return_value = MagicMock(
            pid=4_200_666, external_id="ext-1", external_url="url-1"
        )
        config = DispatcherConfig(
            parent_issue_number=100,
            run_state_path=run_state_path,
            events_log_path=tmp_path / "events.jsonl",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=mock_target,
            apply=True,
            forge=fake_forge,
        )
        save_run_state(RunState(active_worktrees={"1": active}), run_state_path)
        return run_state_path, config, {"1": task}

    @pytest.mark.uses_real_file_lock
    def test_execute_cycle_runs_readonly_prefetch_before_acquiring_state_lock(
        self, tmp_path, fake_forge
    ):
        from types import SimpleNamespace

        from orchestune.dispatch.cycle import execution as cycle_execution

        run_state_path = tmp_path / "run_state.json"
        lock_path = run_state_path.with_suffix(".lock")
        config = DispatcherConfig(
            parent_issue_number=100,
            run_state_path=run_state_path,
            events_log_path=tmp_path / "events.jsonl",
            apply=False,
            forge=fake_forge,
        )
        observed: list[tuple[str, bool]] = []
        sentinel = SimpleNamespace(stage="full")

        def prefetch() -> None:
            observed.append(("prefetch", is_run_state_lock_held(lock_path)))

        def load_state(path):
            observed.append(("load_state", is_run_state_lock_held(lock_path)))
            assert_run_state_lock_held(lock_path)
            return RunState()

        deps = SimpleNamespace(
            state_lock=run_state_lock,
            load_state=load_state,
            now=lambda: 0.0,
            reuse_context=None,
        )

        def fake_locked_cycle(deps, cfg, *_args, **_kwargs):
            deps.load_state(cfg.run_state_path)
            return sentinel

        with patch.object(
            cycle_execution, "execute_locked_cycle", side_effect=fake_locked_cycle
        ):
            result = cycle_execution.execute_cycle(
                deps, config, readonly_prefetch=prefetch
            )

        assert result is sentinel
        assert observed == [("prefetch", False), ("load_state", True)]
        assert is_run_state_lock_held(lock_path) is False

    @pytest.mark.uses_real_file_lock
    def test_execute_cycle_releases_state_lock_during_deferred_auto_rebase_ci(
        self, tmp_path, fake_forge
    ):
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        from orchestune.dispatch import rebase as rebase_mod
        from orchestune.dispatch.cycle import execution as cycle_execution
        from orchestune.dispatch.rebase import RebaseContext, _apply_auto_rebase
        from orchestune.infra.process_utils import FileLock
        from orchestune.ledger.run_state import load_run_state_readonly

        run_state_path, config, tasks = self._rebase_env(tmp_path, fake_forge)
        lock_path = run_state_path.with_suffix(".lock")
        sentinel = SimpleNamespace(stage="full")
        ci_lock_observations: list[tuple[bool, bool]] = []

        def fake_ci_check(worktree_path: str, cfg: DispatcherConfig) -> None:
            held_before = is_run_state_lock_held(lock_path)
            ext = FileLock(lock_path, timeout=0.1)
            acquired = ext.acquire()
            if acquired:
                ext.release()
            ci_lock_observations.append((held_before, bool(acquired)))

        def fake_locked_cycle(deps, cfg, *_args, **_kwargs):
            state = deps.load_state(cfg.run_state_path)
            ctx = RebaseContext(
                state.active_worktrees["1"], tasks["1"], "1", state, MagicMock(), cfg
            )
            _apply_auto_rebase(
                ctx, "parent/issue-100", resolved_parent="origin/parent/issue-100"
            )
            return sentinel

        deps = SimpleNamespace(
            state_lock=run_state_lock,
            load_state=load_run_state_readonly,
            now=lambda: 0.0,
            reuse_context=None,
        )
        with (
            patch.object(
                cycle_execution, "execute_locked_cycle", side_effect=fake_locked_cycle
            ),
            patch.object(
                rebase_mod, "_prepare_wip_backup_for_rebase", return_value=True
            ),
            patch.object(
                rebase_mod,
                "run_git",
                return_value=SimpleNamespace(returncode=0, stderr=""),
            ),
            patch.object(rebase_mod, "_run_rebase_ci_check", side_effect=fake_ci_check),
        ):
            result = cycle_execution.execute_cycle(deps, config)

        assert result is sentinel
        assert ci_lock_observations == [(False, True)]
        assert is_run_state_lock_held(lock_path) is False
        final_state = load_run_state_readonly(run_state_path)
        assert final_state.active_worktrees["1"].core.base_branch == "parent/issue-100"
        assert final_state.active_worktrees["1"].launch.pid == 4_200_666
        assert final_state.active_worktrees["1"].launch.launch_phase == "launched"


def test_ensure_parent_branch_ready_uses_injected_branch_port(tmp_path, fake_forge):
    from orchestune.issue_parsing import PARENT_MARKER
    from orchestune.models import IssueRecord

    fake_forge.get_issue.return_value = IssueRecord(
        number=181,
        title="[EPIC] Parent",
        body=f"body\n{PARENT_MARKER}\n",
        labels=(),
        created_at="",
    )
    config = DispatcherConfig(
        parent_issue_number=181,
        apply=True,
        forge=fake_forge,
        events_log_path=tmp_path / "events.jsonl",
    )
    port = FakeGitBranchPort()
    ensure_parent_branch_ready(config, branch_port=port)
    assert port.ensured_parent_branches == [(181, None)]
    assert "origin/parent/issue-181" in port.remote_branches


class TestParent2542RemediationExternalLockReproduction:
    """#2691: reproduce live #2542 observations and notice dedup across cycles."""

    @pytest.mark.parametrize(
        "scenario", ["open_2673_and_semantic_fix", "closed_pr_temp_and_siblings"]
    )
    def test_2542_internal_only_unlocks_and_preserves_dependency_wait_across_cycles(
        self, tmp_path, fake_forge, scenario
    ):
        from tests.test_dispatch_locks_parent_managed import (
            PARENT_2542,
            build_2542_cycle_scenario,
        )

        tasks, open_prs, port = build_2542_cycle_scenario(fake_forge, scenario)
        config = DispatcherConfig(
            parent_issue_number=PARENT_2542,
            apply=True,
            forge=fake_forge,
            events_log_path=tmp_path / "events.jsonl",
        )
        res1 = _sync_external_locks(
            {t.issue_number: t for t in tasks},
            open_prs,
            RunState(),
            config,
            view=LockDependencyTestView.from_tasks(tasks),
            branch_port=port,
        )
        assert {t.issue_number for t in res1.to_unlock} == {
            2675,
            2676,
            2677,
            2679,
            2680,
        }
        assert res1.conflicts == {}
        assert [c.args for c in fake_forge.add_label.call_args_list] == [
            (2679, "status:queued")
        ]

        unlocked = [
            _task(
                t.issue_number,
                subtask_id=t.subtask_id,
                parent_number=t.parent_number,
                footprint=t.footprint,
                depends_on=t.depends_on,
                status_labels=tuple(
                    lbl for lbl in t.status_labels if lbl != "status:external-lock"
                ),
                issue_state=t.issue_state,
            )
            for t in tasks
        ]
        res2 = _sync_external_locks(
            {t.issue_number: t for t in unlocked},
            open_prs,
            RunState(),
            config,
            view=LockDependencyTestView.from_tasks(unlocked),
            branch_port=port,
        )
        assert (res2.to_lock, res2.to_unlock, res2.conflicts) == ([], [], {})
        assert "status:blocked" in unlocked[5].status_labels
        assert "status:blocked" in unlocked[6].status_labels

    def test_empty_cache_notice_dedup_order_invariance_transitions_and_dry_run(
        self, tmp_path, fake_forge
    ):
        posted: list[str] = []
        fake_forge.list_comments.side_effect = lambda _n: [{"body": b} for b in posted]
        fake_forge.add_comment.side_effect = lambda _n, body: posted.append(body)
        task_locked = _task(
            2675, status_labels=("status:queued", "status:external-lock")
        )
        cfg_dry = DispatcherConfig(
            parent_issue_number=2542,
            apply=False,
            forge=fake_forge,
            events_log_path=tmp_path / "events.jsonl",
        )
        cfg_apply = DispatcherConfig(
            parent_issue_number=2542,
            apply=True,
            forge=fake_forge,
            events_log_path=tmp_path / "events.jsonl",
        )
        c_a = ExternalLockConflict("branch", "feat/a", ("b.py", "a.py"))
        c_b = ExternalLockConflict("pr", "#99", ("z.py", "m.py"))
        c_c = ExternalLockConflict("branch", "feat/c", ("a.py",))

        _apply_external_lock_sync(
            ExternalLockScanResult([task_locked], [], {2675: (c_a, c_b)}), cfg_dry
        )
        assert posted == []
        fake_forge.add_label.assert_not_called()

        for conflicts, unlock, expected_count in [
            ({2675: (c_a, c_b)}, [], 1),
            (
                {
                    2675: (
                        ExternalLockConflict("pr", "#99", ("m.py", "z.py")),
                        ExternalLockConflict("branch", "feat/a", ("a.py", "b.py")),
                    )
                },
                [],
                1,
            ),
            ({2675: (c_c,)}, [], 2),
            ({2675: (c_a, c_b)}, [], 3),
            ({}, [task_locked], 4),
            ({2675: (c_a, c_b)}, [], 5),
        ]:
            phase_rebase._EXTERNAL_LOCK_NOTICE_CACHE.clear()
            _apply_external_lock_sync(
                ExternalLockScanResult([], unlock, conflicts), cfg_apply
            )
            assert len(posted) == expected_count
