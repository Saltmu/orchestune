"""dispatch起動フローの依存関係スタッキング（stack-eligibleなstatus:blocked
タスクの起動・base_branch決定）のエンドツーエンド統合テスト。

`test_dispatch_rebase.py`から分離（#943: 同ファイルのbloat検知回避と、
claim_task経由の起動フローに関するテストとしての一体性のため）。
"""

import subprocess
from dataclasses import replace
from unittest.mock import ANY, MagicMock, patch

import pytest

import orchestune.dispatch.phase.rebase as phase_rebase
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.events import WorktreeCompletion
from orchestune.dispatch.cycle.run import run_dispatch_cycle
from orchestune.dispatch.targets import DispatchHandle
from orchestune.ledger.run_state import RunState, load_run_state
from orchestune.models import PrRecord
from tests.dispatch_io_ports_support import FakeGitBranchPort
from tests.dispatch_test_support import (
    make_footprint_issue as _issue,
)
from tests.dispatch_test_support import (
    make_test_active_worktree,
)
from tests.dispatch_test_support import (
    patch_gc_process_alive as _patch_gc_process_alive,
)
from tests.dispatch_test_support import (
    save_locked_run_state as save_run_state,
)

pytestmark = pytest.mark.integration


class TestBranchStacking:
    def test_stacking_blocked_task_when_dependency_pr_ci_passes(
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
            apply=True,
            dispatch_target=MagicMock(target_name="claude-cli"),
            forge=fake_forge,
        )
        blocked_issue = _issue(
            2,
            labels=("status:blocked",),
            subtask_id="task-2",
            depends_on=("task-1",),
            footprint=("src/b.py",),
        )
        parent_issue = _issue(
            1,
            labels=("status:in-progress",),
            subtask_id="task-1",
            footprint=("src/a.py",),
        )

        # #943: dispatchのlaunchはclaim_task経由になり、起動対象issue(#2)への
        # get_issue/update_issue_bodyがlaunch-attempt journal（同一bodyへの
        # 書き込み→読み戻し検証）を伴うようになった。issue #2はstatefulに
        # bodyを追跡し、issue #1は静的なままでよい。
        issue2_body = {"current": blocked_issue.body}

        def _get_issue(n):
            if int(n) == 2:
                return replace(blocked_issue, body=issue2_body["current"])
            return parent_issue

        def _update_issue2_body(n, body):
            if int(n) == 2:
                issue2_body["current"] = body

        with (
            patch.object(fake_forge, "list_issues_by_label") as mock_list,
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort(
                    remote_branches=["origin/task/issue-1-task-1"]
                ).list_remote_branches,
            ),
            patch.object(
                fake_forge,
                "list_open_prs",
                return_value=[
                    PrRecord(
                        number=10,
                        head_ref="task/issue-1-task-1",
                        changed_files=("src/a.py",),
                        review_decision="APPROVED",
                        is_ci_passing=True,
                        is_cross_repository=False,
                    )
                ],
            ),
            patch.object(
                fake_forge,
                "get_issue",
                side_effect=_get_issue,
            ),
            patch.object(
                fake_forge,
                "update_issue_body",
                side_effect=_update_issue2_body,
            ),
            patch.object(fake_forge, "add_label") as mock_add_label,
            patch.object(fake_forge, "remove_label") as mock_remove_label,
            _patch_gc_process_alive(return_value=True),
            # #943: claim_task自身のworktree準備（`prepare_task_worktree`、
            # `allow_force=False`の安全経路）が実際に`git worktree add`等を
            # 実行しようとするため、実gitリポジトリを持たないこのテストでも
            # 通過できるよう既存の他ファイルと同じ境界でmockする。
            patch(
                "orchestune.worktree_ops.preparation.local_or_remote_branch_exists",
                autospec=True,
                return_value=False,
            ),
            patch("orchestune.infra.git_cli.subprocess.run") as mock_subproc_run,
            patch(
                "orchestune.worktree_ops.preparation.resolve_worktree_head_sha",
                autospec=True,
                return_value="deadbeefcafe",
            ),
            # #943: dispatchのworktree準備・所有権確認はclaim_task経由になり、
            # `create_worktree_and_launch`はもはや呼ばれない。実際のagent起動は
            # worktree.pyの既存`_launch_on_prepared_worktree`をそのまま再利用する
            # ため、そこをmockして起動時のbase_branchを検証する。
            patch(
                "orchestune.dispatch.launch.service._launch_on_prepared_worktree",
                autospec=True,
            ) as mock_launch,
        ):
            mock_subproc_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout="", stderr=""
            )
            mock_list.side_effect = lambda label, **_: (
                [blocked_issue]
                if label == "status:blocked"
                else [parent_issue]
                if label == "status:in-progress"
                else []
            )
            mock_launch.return_value = MagicMock(
                launch_attempt_id=None,
                launched=True,
                pid=4_200_123,
                branch="task/issue-2-task-2",
                worktree_path="worktrees/claude-issue-2-task-2",
                error_message=None,
                external_id=None,
                external_url=None,
                dispatch_started_at=1_700_000_000.0,
            )

            report = run_dispatch_cycle(config)

        mock_launch.assert_called_once_with(
            ANY,
            "task/issue-2-task-2",
            ANY,
            ANY,
            "task/issue-1-task-1",
            execution_selection=ANY,
            launch_context=ANY,
        )
        mock_remove_label.assert_any_call(2, "status:blocked")

        mock_add_label.assert_any_call(2, "status:in-progress")
        assert len(report.selected) == 1

    def test_stacking_depth_limit_of_one(self, tmp_path, fake_forge):
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            max_concurrent=3,
            max_launches_per_window=3,
            window_seconds=3600,
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            log_dir=tmp_path / "logs",
            apply=True,
            dispatch_target=MagicMock(target_name="claude-cli"),
            forge=fake_forge,
        )
        issue_a = _issue(
            1,
            labels=("status:in-progress",),
            subtask_id="task-1",
            footprint=("src/a.py",),
        )
        issue_b = _issue(
            2,
            labels=("status:blocked",),
            subtask_id="task-2",
            depends_on=("task-1",),
            footprint=("src/b.py",),
        )
        issue_c = _issue(
            3,
            labels=("status:blocked",),
            subtask_id="task-3",
            depends_on=("task-2",),
            footprint=("src/c.py",),
        )

        # #943: dispatchのlaunchはclaim_task経由になり、起動対象issue(#2)への
        # get_issue/update_issue_bodyがlaunch-attempt journalの書き込み→
        # 読み戻し検証を伴うようになった。issue #2はstatefulにbodyを追跡する。
        issue2_body = {"current": issue_b.body}

        def _get_issue(n):
            if int(n) == 2:
                return replace(issue_b, body=issue2_body["current"])
            if int(n) == 3:
                return issue_c
            return issue_a

        def _update_issue2_body(n, body):
            if int(n) == 2:
                issue2_body["current"] = body

        with (
            patch.object(fake_forge, "list_issues_by_label") as mock_list,
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort(
                    remote_branches=["origin/task/issue-1-task-1"]
                ).list_remote_branches,
            ),
            patch.object(
                fake_forge,
                "list_open_prs",
                return_value=[
                    PrRecord(
                        number=10,
                        head_ref="task/issue-1-task-1",
                        changed_files=("src/a.py",),
                        review_decision="APPROVED",
                        is_ci_passing=True,
                        is_cross_repository=False,
                    )
                ],
            ),
            patch.object(
                fake_forge,
                "get_issue",
                side_effect=_get_issue,
            ),
            patch.object(
                fake_forge,
                "update_issue_body",
                side_effect=_update_issue2_body,
            ),
            patch.object(fake_forge, "add_label"),
            patch.object(fake_forge, "remove_label"),
            _patch_gc_process_alive(return_value=True),
            # #943: claim_task自身のworktree準備が実際に`git worktree add`等を
            # 実行しようとするため、実gitリポジトリを持たないこのテストでも
            # 通過できるよう既存の他ファイルと同じ境界でmockする。
            patch(
                "orchestune.worktree_ops.preparation.local_or_remote_branch_exists",
                autospec=True,
                return_value=False,
            ),
            patch("orchestune.infra.git_cli.subprocess.run") as mock_subproc_run,
            patch(
                "orchestune.worktree_ops.preparation.resolve_worktree_head_sha",
                autospec=True,
                return_value="deadbeefcafe",
            ),
            patch(
                "orchestune.dispatch.launch.service._launch_on_prepared_worktree",
                autospec=True,
            ) as mock_launch,
        ):
            mock_subproc_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout="", stderr=""
            )
            mock_list.side_effect = lambda label, **_: (
                [issue_b, issue_c]
                if label == "status:blocked"
                else [issue_a]
                if label == "status:in-progress"
                else []
            )
            mock_launch.return_value = MagicMock(
                launch_attempt_id=None,
                launched=True,
                pid=4_200_123,
                branch="task/issue-2-task-2",
                worktree_path="worktrees/claude-issue-2-task-2",
                error_message=None,
                external_id=None,
                external_url=None,
                dispatch_started_at=1_700_000_000.0,
            )

            run_dispatch_cycle(config)

        mock_launch.assert_called_once_with(
            ANY,
            "task/issue-2-task-2",
            ANY,
            ANY,
            "task/issue-1-task-1",
            execution_selection=ANY,
            launch_context=ANY,
        )

    def test_auto_rebase_success(self, tmp_path, fake_forge):
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            log_dir=tmp_path / "logs",
            apply=True,
            forge=fake_forge,
        )
        # BはAに依存。AはPR状態、Bは実行中（active_worktrees）
        issue_a = _issue(1, labels=("status:in-progress",), subtask_id="task-1")
        issue_b = _issue(
            2,
            labels=("status:in-progress",),
            subtask_id="task-2",
            depends_on=("task-1",),
        )

        run_state = RunState(
            active_worktrees={
                "2": make_test_active_worktree(
                    issue_number=2,
                    branch="task/issue-2-task-2",
                    worktree_path=str(tmp_path / "worktrees/claude-issue-2-task-2"),
                    pid=4_212_345,
                    started_at=1700000000.0,
                    declared_footprint=(),
                )
            }
        )
        save_run_state(run_state, config.run_state_path)

        with (
            patch.object(fake_forge, "list_issues_by_label") as mock_list,
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort(
                    remote_branches=["origin/task/issue-1-task-1"]
                ).list_remote_branches,
            ),
            patch.object(
                fake_forge,
                "list_open_prs",
                return_value=[
                    PrRecord(
                        number=10,
                        head_ref="task/issue-1-task-1",
                        changed_files=(),
                        review_decision="APPROVED",
                        is_ci_passing=True,
                        is_cross_repository=False,
                    )
                ],
            ),
            _patch_gc_process_alive(return_value=True),
            patch(
                "orchestune.dispatch.rebase.check_footprint_deviation",
                autospec=True,
                return_value=[],
            ),
            patch.object(fake_forge, "add_label"),
            patch.object(fake_forge, "remove_label"),
            # os.kill と Popen のモック（リブートプロセスのため）
            patch("orchestune.dispatch.rebase.os.kill") as mock_kill,
            patch("orchestune.dispatch.worktree.subprocess.Popen") as mock_popen,
            # git コマンド実行のモック
            patch("orchestune.infra.git_cli.subprocess.run") as mock_run,
            patch(
                "orchestune.dispatch.rebase.resolve_local_or_remote_branch",
                autospec=True,
                return_value="task/issue-1-task-1",
            ),
        ):

            def list_issues_by_label_mock(label, **_):
                if label == "status:in-progress":
                    return [issue_a, issue_b]
                return []

            mock_list.side_effect = list_issues_by_label_mock

            def kill_mock(pid, sig):
                if sig == 0:
                    raise ProcessLookupError()
                return None

            mock_kill.side_effect = kill_mock

            # subprocess.runのモック動作
            def run_mock(args, **kwargs):
                if "merge-base" in args:
                    return subprocess.CompletedProcess(
                        args=args, returncode=1, stdout="", stderr=""
                    )
                return subprocess.CompletedProcess(
                    args=args, returncode=0, stdout="", stderr=""
                )

            mock_run.side_effect = run_mock
            mock_popen.return_value.pid = 4_299_999

            run_dispatch_cycle(config)

        # プロセスがkillされ、rebaseされ、再起動されたことを確認
        mock_kill.assert_any_call(4_212_345, 9)  # SIGKILL (or SIGTERM)
        # rebase実行の引数チェック（#213: rebase前にWIP退避チェックのgit statusが
        # 挟まるため、"rebase"を含む呼び出しを探して検証する）
        rebase_call = next(c for c in mock_run.call_args_list if "rebase" in c.args[0])
        assert "task/issue-1-task-1" in rebase_call.args[0]

        # 新しいPIDで状態が保存されていることを確認
        loaded = load_run_state(config.run_state_path)
        assert loaded.active_worktrees["2"].launch.pid == 4_299_999

    def test_auto_rebase_passes_base_branch_and_execution_selection_to_dispatch_target(
        self, tmp_path, fake_forge
    ):
        target = MagicMock()
        target.launch.return_value = DispatchHandle(
            pid=4_208_888, branch_name="task/issue-2-task-2"
        )
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            log_dir=tmp_path / "logs",
            apply=True,
            dispatch_target=target,
            forge=fake_forge,
        )
        issue_a = _issue(1, labels=("status:in-progress",), subtask_id="task-1")
        issue_b = _issue(
            2,
            labels=("status:in-progress",),
            subtask_id="task-2",
            depends_on=("task-1",),
        )
        run_state = RunState(
            active_worktrees={
                "2": make_test_active_worktree(
                    issue_number=2,
                    branch="task/issue-2-task-2",
                    worktree_path=str(tmp_path / "worktrees/claude-issue-2-task-2"),
                    pid=4_212_345,
                    started_at=1700000000.0,
                    declared_footprint=(),
                    profile="deep",
                    model="claude-3-7-sonnet",
                    reasoning_effort="high",
                    selection_reason="test profile",
                )
            }
        )
        save_run_state(run_state, config.run_state_path)

        with (
            patch.object(fake_forge, "list_issues_by_label") as mock_list,
            patch("orchestune.dispatch.rebase.is_process_alive", return_value=False),
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort(
                    remote_branches=["origin/task/issue-1-task-1"]
                ).list_remote_branches,
            ),
            patch.object(
                fake_forge,
                "list_open_prs",
                return_value=[
                    PrRecord(
                        number=10,
                        head_ref="task/issue-1-task-1",
                        changed_files=(),
                        review_decision="APPROVED",
                        is_ci_passing=True,
                        is_cross_repository=False,
                    )
                ],
            ),
            _patch_gc_process_alive(return_value=True),
            patch(
                "orchestune.dispatch.rebase.check_footprint_deviation",
                autospec=True,
                return_value=[],
            ),
            patch.object(fake_forge, "add_label"),
            patch.object(fake_forge, "remove_label"),
            patch("orchestune.dispatch.rebase.os.kill", return_value=None),
            patch("orchestune.infra.git_cli.subprocess.run") as mock_run,
            patch(
                "orchestune.dispatch.rebase.resolve_local_or_remote_branch",
                autospec=True,
                return_value="task/issue-1-task-1",
            ),
        ):
            mock_list.side_effect = lambda label, **_: (
                [issue_a, issue_b] if label == "status:in-progress" else []
            )

            def run_mock(args, **kwargs):
                if "merge-base" in args:
                    return subprocess.CompletedProcess(
                        args=args, returncode=1, stdout="", stderr=""
                    )
                return subprocess.CompletedProcess(
                    args=args, returncode=0, stdout="", stderr=""
                )

            mock_run.side_effect = run_mock
            run_dispatch_cycle(config)

        target.launch.assert_called_once()
        _, kwargs = target.launch.call_args
        assert kwargs["base_branch"] == "task/issue-1-task-1"
        assert kwargs["force_push"] is True
        assert kwargs["execution_selection"] is not None
        assert kwargs["execution_selection"].profile == "deep"
        assert kwargs["execution_selection"].model == "claude-3-7-sonnet"
        assert kwargs["execution_selection"].reasoning_effort == "high"

    def test_stacking_blocked_when_multiple_dependencies_unmerged(
        self, tmp_path, fake_forge
    ):
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            max_concurrent=3,
            max_launches_per_window=3,
            window_seconds=3600,
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            log_dir=tmp_path / "logs",
            apply=True,
            forge=fake_forge,
        )
        issue_a = _issue(1, labels=("status:in-progress",), subtask_id="task-1")
        issue_b = _issue(2, labels=("status:in-progress",), subtask_id="task-2")
        issue_c = _issue(
            3,
            labels=("status:blocked",),
            subtask_id="task-3",
            depends_on=("task-1", "task-2"),
        )

        with (
            patch.object(fake_forge, "list_issues_by_label") as mock_list,
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort(
                    remote_branches=[
                        "origin/task/issue-1-task-1",
                        "origin/task/issue-2-task-2",
                    ]
                ).list_remote_branches,
            ),
            patch.object(
                fake_forge,
                "list_open_prs",
                return_value=[
                    PrRecord(
                        number=10,
                        head_ref="task/issue-1-task-1",
                        changed_files=("src/a.py",),
                        review_decision="APPROVED",
                        is_ci_passing=True,
                        is_cross_repository=False,
                    ),
                    PrRecord(
                        number=11,
                        head_ref="task/issue-2-task-2",
                        changed_files=("src/b.py",),
                        review_decision="APPROVED",
                        is_ci_passing=True,
                        is_cross_repository=False,
                    ),
                ],
            ),
            patch.object(fake_forge, "add_label"),
            patch.object(fake_forge, "remove_label"),
            _patch_gc_process_alive(return_value=True),
            patch(
                "orchestune.dispatch.launch.service._launch_on_prepared_worktree",
                autospec=True,
            ) as mock_launch,
        ):
            mock_list.side_effect = lambda label, **_: (
                [issue_c]
                if label == "status:blocked"
                else [issue_a, issue_b]
                if label == "status:in-progress"
                else []
            )

            run_dispatch_cycle(config)

        mock_launch.assert_not_called()

    def test_stacking_blocked_task_when_dependency_completes_in_same_cycle(
        self, tmp_path, fake_forge
    ):
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            max_concurrent=3,
            max_launches_per_window=3,
            window_seconds=3600,
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            log_dir=tmp_path / "logs",
            apply=True,
            dispatch_target=MagicMock(target_name="claude-cli"),
            forge=fake_forge,
        )
        # タスクC(3) は タスクB(2) に依存、タスクB(2) は タスクA(1) に依存
        issue_a = _issue(1, labels=("status:in-progress",), subtask_id="task-1")
        issue_b = _issue(
            2, labels=("status:blocked",), subtask_id="task-2", depends_on=("task-1",)
        )
        issue_c = _issue(
            3, labels=("status:blocked",), subtask_id="task-3", depends_on=("task-2",)
        )

        # #943: dispatchのlaunchはclaim_task経由になり、起動対象issue(#3)への
        # get_issue/update_issue_bodyがlaunch-attempt journalの書き込み→
        # 読み戻し検証を伴うようになった。issue #3はstatefulにbodyを追跡する。
        issue3_body = {"current": issue_c.body}

        def _get_issue(n):
            if int(n) == 3:
                return replace(issue_c, body=issue3_body["current"])
            if int(n) == 2:
                return issue_b
            return issue_a

        def _update_issue3_body(n, body):
            if int(n) == 3:
                issue3_body["current"] = body

        # タスクA（issue 1）は active_worktrees に登録されており、このサイクルで完了する
        run_state = RunState(
            active_worktrees={
                "1": make_test_active_worktree(
                    issue_number=1,
                    branch="task/issue-1-task-1",
                    worktree_path=str(tmp_path / "worktrees/claude-issue-1-task-1"),
                    pid=4_200_123,
                    started_at=1700000000.0,
                    declared_footprint=(),
                    base_branch="origin/main",
                )
            }
        )
        save_run_state(run_state, config.run_state_path)

        with (
            patch.object(fake_forge, "list_issues_by_label") as mock_list,
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort(
                    remote_branches=[
                        "origin/task/issue-1-task-1",
                        "origin/task/issue-2-task-2",
                    ]
                ).list_remote_branches,
            ),
            patch.object(
                fake_forge,
                "list_open_prs",
                return_value=[
                    PrRecord(
                        number=11,
                        head_ref="task/issue-2-task-2",
                        changed_files=("src/b.py",),
                        review_decision="APPROVED",
                        is_ci_passing=True,  # 依存先BのPRはCI通過済み
                        is_cross_repository=False,
                    )
                ],
            ),
            # #292: このシナリオのラベル遷移はdispatch_cycleの
            # Supervisor-owned blocked promotion（Forge注入経由）が行うため、
            # dispatch_rebase.github経由ではなくGitHubForge側をパッチする。
            patch.object(fake_forge, "add_label") as mock_add_label,
            patch.object(fake_forge, "remove_label") as mock_remove_label,
            patch.object(
                fake_forge,
                "get_issue",
                side_effect=_get_issue,
            ),
            patch.object(
                fake_forge,
                "update_issue_body",
                side_effect=_update_issue3_body,
            ),
            # #943: claim_task自身のworktree準備が実際に`git worktree add`等を
            # 実行しようとするため、実gitリポジトリを持たないこのテストでも
            # 通過できるよう既存の他ファイルと同じ境界でmockする。
            patch(
                "orchestune.worktree_ops.preparation.local_or_remote_branch_exists",
                autospec=True,
                return_value=False,
            ),
            patch("orchestune.infra.git_cli.subprocess.run") as mock_subproc_run,
            patch(
                "orchestune.worktree_ops.preparation.resolve_worktree_head_sha",
                autospec=True,
                return_value="deadbeefcafe",
            ),
            patch(
                "orchestune.dispatch.launch.service._launch_on_prepared_worktree",
                autospec=True,
            ) as mock_launch,
            # タスクAの完了判定とGC処理のためのモック
            patch(
                "orchestune.dispatch.gc.rule_chain._is_worktree_complete",
                autospec=True,
                return_value=True,
            ),
            # Completion now also consults the all-state PR list to rule out
            # an abandoned (closed-unmerged) PR before finalizing.
            patch.object(fake_forge, "list_prs", return_value=[]),
            patch(
                "orchestune.dispatch.gc.rule_chain._finalize_completed_worktree",
                autospec=True,
                return_value=WorktreeCompletion(
                    issue_number=1,
                    worktree_path="worktrees/claude-issue-1-task-1",
                    action="already_merged",
                    subtask_id="task-1",
                    commit_sha="abc1234",
                ),
            ),
        ):
            mock_subproc_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout="", stderr=""
            )
            mock_list.side_effect = lambda label, **_: (
                [issue_b, issue_c]
                if label == "status:blocked"
                else [issue_a]
                if label == "status:in-progress"
                else []
            )
            mock_launch.return_value = MagicMock(
                launch_attempt_id=None,
                launched=True,
                pid=4_200_456,
                branch="task/issue-3-task-3",
                worktree_path="worktrees/claude-issue-3-task-3",
                error_message=None,
                external_id=None,
                external_url=None,
                dispatch_started_at=1_700_000_000.0,
            )

            report = run_dispatch_cycle(config)

        # 同一サイクル内で依存先Aが完了し、かつBのPRがCI通過済みのため、
        # タスクC（issue 3）がタスクBのブランチをベースにスタッキング起動される
        mock_launch.assert_called_once_with(
            ANY,
            "task/issue-3-task-3",
            ANY,
            ANY,
            "task/issue-2-task-2",
            execution_selection=ANY,
            launch_context=ANY,
        )

        mock_remove_label.assert_any_call(3, "status:blocked")
        mock_add_label.assert_any_call(3, "status:in-progress")
        assert len(report.selected) == 1

    def test_auto_rebase_conflict(self, tmp_path, fake_forge):
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            log_dir=tmp_path / "logs",
            apply=True,
            forge=fake_forge,
        )
        issue_a = _issue(1, labels=("status:in-progress",), subtask_id="task-1")
        issue_b = _issue(
            2,
            labels=("status:in-progress",),
            subtask_id="task-2",
            depends_on=("task-1",),
        )

        run_state = RunState(
            active_worktrees={
                "2": make_test_active_worktree(
                    issue_number=2,
                    branch="task/issue-2-task-2",
                    worktree_path=str(tmp_path / "worktrees/claude-issue-2-task-2"),
                    pid=4_212_345,
                    started_at=1700000000.0,
                    declared_footprint=(),
                )
            }
        )
        save_run_state(run_state, config.run_state_path)

        with (
            patch.object(
                fake_forge,
                "list_issues_by_label",
                side_effect=lambda label, **_: (
                    [issue_a, issue_b] if label == "status:in-progress" else []
                ),
            ),
            patch("orchestune.dispatch.rebase.is_process_alive", return_value=False),
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort(
                    remote_branches=["origin/task/issue-1-task-1"]
                ).list_remote_branches,
            ),
            patch.object(
                fake_forge,
                "list_open_prs",
                return_value=[
                    PrRecord(
                        number=10,
                        head_ref="task/issue-1-task-1",
                        changed_files=(),
                        review_decision="APPROVED",
                        is_ci_passing=True,
                        is_cross_repository=False,
                    )
                ],
            ),
            patch.object(
                fake_forge,
                "list_prs",
                return_value=[
                    PrRecord(
                        number=10,
                        head_ref="task/issue-1-task-1",
                        changed_files=(),
                        review_decision="APPROVED",
                        is_ci_passing=True,
                        is_cross_repository=False,
                    )
                ],
            ),
            patch.object(fake_forge, "list_comments", return_value=[]),
            _patch_gc_process_alive(return_value=True),
            patch(
                "orchestune.dispatch.rebase.check_footprint_deviation",
                autospec=True,
                return_value=[],
            ),
            patch.object(fake_forge, "add_label") as mock_add_label,
            patch.object(fake_forge, "remove_label") as mock_remove_label,
            patch.object(fake_forge, "add_comment") as mock_add_comment,
            patch("orchestune.dispatch.rebase.os.kill") as mock_kill,
            patch("orchestune.infra.git_cli.subprocess.run") as mock_run,
            patch(
                "orchestune.dispatch.rebase.resolve_local_or_remote_branch",
                autospec=True,
                return_value="task/issue-1-task-1",
            ),
        ):
            mock_kill.side_effect = lambda pid, sig: (
                ProcessLookupError() if sig == 0 else None
            )
            # 1. git merge-base -> 戻り値 1
            # 2. git status --porcelain (#213: rebase前のWIP退避チェック) -> clean
            # 3. git rebase -> 戻り値 128 (競合発生で失敗)
            # 4. git rebase --abort -> 戻り値 0
            mock_run.side_effect = [
                subprocess.CompletedProcess(
                    args=[], returncode=1, stdout="", stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout="", stderr=""
                ),
                subprocess.CalledProcessError(returncode=128, cmd="git rebase"),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout="", stderr=""
                ),
            ]

            run_dispatch_cycle(config)

        # rebase abort が呼ばれたこと
        abort_call = mock_run.call_args_list[3]
        assert "--abort" in abort_call.args[0]

        # 安全停止（ラベル遷移）が行われたこと
        mock_remove_label.assert_any_call(2, "status:in-progress")
        mock_add_label.assert_any_call(2, "status:manual-merge-required")
        mock_add_comment.assert_called_once()

        # active_worktrees から除外されたこと（worktree削除はしない）
        loaded = load_run_state(config.run_state_path)
        assert "2" not in loaded.active_worktrees

    def test_changes_requested_escalation(self, tmp_path, fake_forge):
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            log_dir=tmp_path / "logs",
            apply=True,
            forge=fake_forge,
        )
        # BはAに依存。AはPR状態(CHANGES_REQUESTED)、Bは実行中（active_worktrees）
        issue_a = _issue(1, labels=("status:in-progress",), subtask_id="task-1")
        issue_b = _issue(
            2,
            labels=("status:in-progress",),
            subtask_id="task-2",
            depends_on=("task-1",),
        )

        run_state = RunState(
            active_worktrees={
                "2": make_test_active_worktree(
                    issue_number=2,
                    branch="task/issue-2-task-2",
                    worktree_path=str(tmp_path / "worktrees/claude-issue-2-task-2"),
                    pid=4_212_345,
                    started_at=1700000000.0,
                    declared_footprint=(),
                )
            }
        )
        save_run_state(run_state, config.run_state_path)

        with (
            patch.object(
                fake_forge,
                "list_issues_by_label",
                side_effect=lambda label, **_: (
                    [issue_a, issue_b] if label == "status:in-progress" else []
                ),
            ),
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort(
                    remote_branches=["origin/task/issue-1-task-1"]
                ).list_remote_branches,
            ),
            patch.object(
                fake_forge,
                "list_open_prs",
                return_value=[
                    PrRecord(
                        number=10,
                        head_ref="task/issue-1-task-1",
                        changed_files=(),
                        review_decision="CHANGES_REQUESTED",  # ここがポイント
                        is_ci_passing=True,
                        is_cross_repository=False,
                    )
                ],
            ),
            _patch_gc_process_alive(return_value=True),
            patch(
                "orchestune.dispatch.rebase.check_footprint_deviation",
                autospec=True,
                return_value=[],
            ),
            # #292: CHANGES_REQUESTEDエスカレーションはdispatch_escalationの
            # apply_human_review_escalationがForge注入経由で呼ぶため、
            # dispatch_rebase.github経由ではなくGitHubForge側をパッチする。
            patch.object(fake_forge, "add_label") as mock_add_label,
            patch.object(fake_forge, "remove_label") as mock_remove_label,
            patch.object(fake_forge, "add_comment") as mock_add_comment,
            patch("orchestune.dispatch.rebase.os.kill") as mock_kill,
            patch("orchestune.infra.git_cli.subprocess.run"),
        ):
            run_dispatch_cycle(config)

        # プロセスがkillされたこと
        mock_kill.assert_called_with(4_212_345, 9)

        # エスカレーションラベル付与
        mock_remove_label.assert_any_call(2, "status:in-progress")
        mock_add_label.assert_any_call(2, "status:blocked-human-review")
        mock_add_comment.assert_called_once()
        assert "一時停止" in mock_add_comment.call_args[0][1]

        # active_worktrees から除外されたこと
        loaded = load_run_state(config.run_state_path)
        assert "2" not in loaded.active_worktrees
