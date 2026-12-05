import pytest

from orchestune.dependencies.resolution import TaskDependencies
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.ledger.run_state import CompletedWorktree, RunState
from orchestune.models import PrRecord, Usage
from tests.conftest import real_claim_fn
from tests.dispatch_launch_persistence_support import (
    _ctx,
    _task,
)
from tests.dispatch_test_support import make_test_active_worktree
from tests.dispatch_test_support import save_locked_run_state as save_run_state

pytestmark = pytest.mark.integration


def test_progress_never_claims_success_when_launch_persistence_fails(
    tmp_path, fake_forge
):
    from contextlib import nullcontext
    from unittest.mock import Mock, patch

    from orchestune.dispatch.launch.service import (
        TaskLaunchPlan,
        _apply_single_task_launch,
    )

    task = _task(42, forge=fake_forge)
    target, sink = Mock(target_name="local"), Mock()
    config = DispatcherConfig(
        parent_issue_number=100,
        forge=fake_forge,
        events_log_path=tmp_path / "events.jsonl",
        run_state_path=tmp_path / "state.json",
        dispatch_target=target,
        progress=sink,
    )
    plan = TaskLaunchPlan(task, "branch", "base", "base", None)
    launch = Mock(held=False, launched=True)
    with (
        patch(
            "orchestune.dispatch.launch.service._launch_reservation",
            return_value=nullcontext(Mock()),
        ),
        patch(
            "orchestune.dispatch.launch.service.prepare_journaled_target",
            return_value=target,
        ),
        patch(
            "orchestune.dispatch.launch.service._try_planned_launch",
            return_value=launch,
        ),
        patch(
            "orchestune.dispatch.launch.service._record_successful_launch",
            side_effect=OSError("label/save failed"),
        ),
        pytest.raises(OSError),
    ):
        _apply_single_task_launch(
            plan, RunState(active_worktrees={}), 10.0, config, Mock(), None, None
        )
    assert [c.args[1] for c in sink.emit.call_args_list] == ["started", "unknown"]


class TestFinalizeLaunchContextRecording:
    def test_records_each_committed_launch_through_cycle_context(
        self, tmp_path, fake_forge
    ):
        from unittest.mock import patch

        task = _task(1, subtask_id="task-a", forge=fake_forge)
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            apply=True,
            forge=fake_forge,
        )
        ctx = _ctx(
            tasks_by_issue={1: task},
            dependency_resolution={1: TaskDependencies()},
            config=config,
        )
        active = make_test_active_worktree(
            issue_number=1,
            branch="feat/issue-1-task-a",
            worktree_path=str(tmp_path / "worktrees" / "task-a"),
            pid=4_200_123,
            started_at=1.0,
            declared_footprint=(),
            launch_phase="launched",
        )

        def launch(launch_ctx):
            assert launch_ctx.on_launch_committed is not None
            launch_ctx.on_launch_committed(active)
            return [task]

        with (
            patch(
                "orchestune.dispatch.cycle.actions._launch_selected_tasks",
                autospec=True,
                side_effect=launch,
            ),
            patch("orchestune.dispatch.cycle.actions.save_run_state"),
        ):
            selected = ctx.launch_tasks((task,), (), (task,))

        assert selected == (task,)
        assert ctx.launch_fact(1) is not None
        assert ctx.queued_tasks() == ()

    def test_propagates_record_launch_conflict_without_continuing(
        self, tmp_path, fake_forge
    ):
        from unittest.mock import patch

        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            apply=True,
            forge=fake_forge,
        )
        ctx = _ctx(config=config)
        active = make_test_active_worktree(
            issue_number=999,
            branch="feat/issue-999-unknown",
            worktree_path=str(tmp_path / "worktrees" / "unknown"),
            pid=4_200_123,
            started_at=1.0,
            declared_footprint=(),
            launch_phase="launched",
        )

        def launch(launch_ctx):
            assert launch_ctx.on_launch_committed is not None
            launch_ctx.on_launch_committed(active)
            raise AssertionError("record conflict must stop the launch batch")

        with (
            patch(
                "orchestune.dispatch.cycle.actions._launch_selected_tasks",
                autospec=True,
                side_effect=launch,
            ),
            pytest.raises(
                RuntimeError,
                match="record_launch conflict for issue #999: unknown-issue",
            ),
        ):
            ctx.launch_tasks((), (), ())


class TestApplyTaskLaunchesRunStatePersistence:
    """#225レビュー対応: 起動ループ中の中間save_run_state呼び出しがconfig.window_seconds/
    open_prsを反映していないと、launch_historyの誤刈り込みやcompleted_worktreesの
    保護漏れ（重複起動誤判定）がクラッシュ時に再現してしまう。"""

    def _launch_plan(self, tmp_path, forge=None):
        from orchestune.dispatch.launch.service import TaskLaunchPlan
        from orchestune.dispatch.targets import (
            LocalProcessDispatchTarget,
            default_dry_run_command_builder,
        )

        task = _task(1, subtask_id="task-1", forge=forge)
        plans = [TaskLaunchPlan(task, "claude/issue-1-task-1", None, "origin/main")]
        dispatch_target = LocalProcessDispatchTarget(
            default_dry_run_command_builder, log_dir=tmp_path / "logs"
        )
        return plans, dispatch_target

    def test_preserves_launch_history_within_configured_window(
        self, tmp_path, fake_forge
    ):
        from unittest.mock import MagicMock, patch

        from orchestune.dispatch.launch.service import _apply_task_launches
        from orchestune.ledger.run_state import load_run_state

        plans, dispatch_target = self._launch_plan(tmp_path, forge=fake_forge)
        run_state_path = tmp_path / "run_state.json"
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=run_state_path,
            worktree_root=tmp_path / "worktrees",
            dispatch_target=dispatch_target,
            window_seconds=172800,  # 48時間
            forge=fake_forge,
        )

        now = 5_000_000.0
        launch_36h_ago = now - 129600.0  # デフォルト24時間窓の外、48時間窓の中
        save_run_state(
            RunState(launch_history=[launch_36h_ago]),
            run_state_path,
            now=now,
            launch_window_seconds=config.window_seconds,
        )
        run_state = load_run_state(run_state_path)

        with (
            patch(
                "orchestune.worktree_ops.preparation.local_or_remote_branch_exists",
                autospec=True,
                return_value=False,
            ),
            patch("orchestune.infra.git_cli.subprocess.run") as mock_run,
            patch("orchestune.dispatch.targets.subprocess.Popen") as mock_popen,
            patch.object(fake_forge, "add_label"),
            patch.object(fake_forge, "remove_label"),
        ):
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            mock_popen.return_value.pid = 4_201_234
            _apply_task_launches(
                plans, run_state, now, config, claim_fn=real_claim_fn(config)
            )

        # 起動ループ内の中間saveでも、48時間の設定ウィンドウが尊重され、
        # デフォルト24時間で誤って刈り込まれていないこと。
        persisted = load_run_state(run_state_path)
        assert launch_36h_ago in persisted.launch_history

    def test_records_history_without_launch_limit_and_applies_it_later(
        self, tmp_path, fake_forge
    ):
        """#1154: 上限未設定でも起動履歴を残し、後から上限を設定すると即座に効く。"""
        from unittest.mock import MagicMock, patch

        from orchestune.dispatch.launch.service import _apply_task_launches
        from orchestune.dispatch.scoring import quota_available
        from orchestune.ledger.run_state import load_run_state

        plans, dispatch_target = self._launch_plan(tmp_path, forge=fake_forge)
        run_state_path = tmp_path / "run_state.json"
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=run_state_path,
            worktree_root=tmp_path / "worktrees",
            dispatch_target=dispatch_target,
            forge=fake_forge,
        )
        assert config.max_launches_per_window is None
        now = 5_000_000.0

        with (
            patch(
                "orchestune.worktree_ops.preparation.local_or_remote_branch_exists",
                autospec=True,
                return_value=False,
            ),
            patch("orchestune.infra.git_cli.subprocess.run") as mock_run,
            patch("orchestune.dispatch.targets.subprocess.Popen") as mock_popen,
            patch.object(fake_forge, "add_label"),
            patch.object(fake_forge, "remove_label"),
        ):
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            mock_popen.return_value.pid = 4_201_234
            _apply_task_launches(
                plans,
                RunState(active_worktrees={}),
                now,
                config,
                claim_fn=real_claim_fn(config),
            )

        persisted = load_run_state(run_state_path)
        assert persisted.launch_history == [now]
        persisted.active_worktrees.clear()
        window = config.window_seconds
        assert quota_available(persisted, now + 1, 2, None, window) == 2
        assert quota_available(persisted, now + 1, 2, 1, window) == 0

    def test_persists_the_launch_time_token_estimate(self, tmp_path, fake_forge):
        from unittest.mock import MagicMock, patch

        from orchestune.dispatch.launch.service import _apply_task_launches
        from orchestune.ledger.run_state import load_run_state

        plans, dispatch_target = self._launch_plan(tmp_path, forge=fake_forge)
        run_state_path = tmp_path / "run_state.json"
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=run_state_path,
            worktree_root=tmp_path / "worktrees",
            dispatch_target=dispatch_target,
            forge=fake_forge,
        )
        run_state = RunState(
            completed_worktrees=[
                CompletedWorktree(
                    issue_number=99,
                    subtask_id="task-99",
                    branch="b99",
                    started_at=100.0,
                    completed_at=200.0,
                    usage=Usage(input_tokens=0, output_tokens=0, total_tokens=400),
                )
            ]
        )

        with (
            patch(
                "orchestune.worktree_ops.preparation.local_or_remote_branch_exists",
                autospec=True,
                return_value=False,
            ),
            patch("orchestune.infra.git_cli.subprocess.run") as mock_run,
            patch("orchestune.dispatch.targets.subprocess.Popen") as mock_popen,
            patch.object(fake_forge, "add_label"),
            patch.object(fake_forge, "remove_label"),
        ):
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            mock_popen.return_value.pid = 4_201_234
            _apply_task_launches(
                plans, run_state, 1000.0, config, claim_fn=real_claim_fn(config)
            )

        active = load_run_state(run_state_path).active_worktrees["1"]
        assert active.launch.estimated_tokens == 400
        assert active.launch.token_estimate_recorded is True

    def test_protects_open_pr_completed_worktree_via_open_prs(
        self, tmp_path, fake_forge
    ):
        from unittest.mock import MagicMock, patch

        from orchestune.dispatch.launch.service import _apply_task_launches
        from orchestune.ledger.run_state import load_run_state

        plans, dispatch_target = self._launch_plan(tmp_path, forge=fake_forge)
        run_state_path = tmp_path / "run_state.json"
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=run_state_path,
            worktree_root=tmp_path / "worktrees",
            dispatch_target=dispatch_target,
            forge=fake_forge,
        )

        now = 5_000_000.0  # 30日以上前のcompleted_atは通常なら刈り込まれる
        old_completed = CompletedWorktree(
            issue_number=99,
            subtask_id="old-task",
            branch="claude/issue-99-old-task",
            started_at=100.0,
            completed_at=100.0,
            commit_sha="abc123",
        )
        run_state = RunState(active_worktrees={}, completed_worktrees=[old_completed])
        open_prs = [
            PrRecord(
                number=1,
                head_ref="claude/issue-99-old-task",
                changed_files=(),
                closes_issue_numbers=(99,),
            )
        ]

        with (
            patch(
                "orchestune.worktree_ops.preparation.local_or_remote_branch_exists",
                autospec=True,
                return_value=False,
            ),
            patch("orchestune.infra.git_cli.subprocess.run") as mock_run,
            patch("orchestune.dispatch.targets.subprocess.Popen") as mock_popen,
            patch.object(fake_forge, "add_label"),
            patch.object(fake_forge, "remove_label"),
        ):
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            mock_popen.return_value.pid = 4_201_234
            _apply_task_launches(
                plans,
                run_state,
                now,
                config,
                open_prs=open_prs,
                claim_fn=real_claim_fn(config),
            )

        # open PRに紐づく重複判定用の完了履歴が、中間saveの30日retentionで
        # 消えてしまわないこと（open_prsが正しく伝播していること）。
        persisted = load_run_state(run_state_path)
        assert any(cw.issue_number == 99 for cw in persisted.completed_worktrees)


class TestApplyTaskLaunchesPersistsLaunchHistoryToParentIssue:
    """#514: run_state.json消失時に`max_launches_per_window`を復元できるよう、
    起動タイムスタンプを親Issue本文へも永続化する。

    `--parent-issue`未指定（フラットモード）は対象外（Issue #514のスコープ決定）。
    """

    def _launch_plan(self, tmp_path, forge=None):
        from orchestune.dispatch.launch.service import TaskLaunchPlan
        from orchestune.dispatch.targets import (
            LocalProcessDispatchTarget,
            default_dry_run_command_builder,
        )

        task = _task(1, subtask_id="task-1", forge=forge)
        plans = [TaskLaunchPlan(task, "claude/issue-1-task-1", None, "origin/main")]
        dispatch_target = LocalProcessDispatchTarget(
            default_dry_run_command_builder, log_dir=tmp_path / "logs"
        )
        return plans, dispatch_target

    def _run(self, tmp_path, run_state, now, *, parent_issue_number, forge):
        from unittest.mock import MagicMock, patch

        from orchestune.dispatch.launch.service import _apply_task_launches

        plans, dispatch_target = self._launch_plan(tmp_path)
        config = DispatcherConfig(
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=dispatch_target,
            parent_issue_number=parent_issue_number,
            forge=forge,
        )
        with (
            patch(
                "orchestune.worktree_ops.preparation.local_or_remote_branch_exists",
                autospec=True,
                return_value=False,
            ),
            patch("orchestune.infra.git_cli.subprocess.run") as mock_run,
            patch("orchestune.dispatch.targets.subprocess.Popen") as mock_popen,
        ):
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            mock_popen.return_value.pid = 4_201_234
            _apply_task_launches(
                plans, run_state, now, config, claim_fn=real_claim_fn(config)
            )

    def test_writes_the_launch_timestamp_into_the_parent_issue_body(self, tmp_path):
        from unittest.mock import MagicMock

        from orchestune.issue_parsing import launch_history_from_body

        forge = MagicMock()
        forge.get_issue.return_value = MagicMock(body="EPIC body")
        now = 5_000_000.0

        self._run(
            tmp_path,
            RunState(active_worktrees={}),
            now,
            parent_issue_number=100,
            forge=forge,
        )

        forge.update_issue_body.assert_called_once()
        issue_number, written_body = forge.update_issue_body.call_args.args
        assert issue_number == 100
        assert launch_history_from_body(written_body) == [now]
        assert "EPIC body" in written_body

    def test_persists_only_in_window_timestamps(self, tmp_path):
        """ウィンドウ外の古い起動は書き込まない（本文の単調肥大化を防ぐ）。"""
        from unittest.mock import MagicMock

        from orchestune.issue_parsing import launch_history_from_body

        forge = MagicMock()
        forge.get_issue.return_value = MagicMock(body="EPIC body")
        now = 5_000_000.0
        stale = now - 90_000.0  # 既定24時間ウィンドウの外

        self._run(
            tmp_path,
            RunState(active_worktrees={}, launch_history=[stale]),
            now,
            parent_issue_number=100,
            forge=forge,
        )

        _, written_body = forge.update_issue_body.call_args.args
        assert launch_history_from_body(written_body) == [now]
