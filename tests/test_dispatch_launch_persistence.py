import tempfile
from pathlib import Path

import pytest

from orchestune.dependencies.resolution import TaskDependencies
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.actions import CycleActionAdapter
from orchestune.dispatch.rules import CycleContext
from orchestune.dispatch.scoring import Task
from orchestune.ledger.run_state import CompletedWorktree, RunState
from orchestune.models import PrRecord, Usage
from orchestune.worktree_ops import preparation
from tests.conftest import make_issue, real_claim_fn, register_task_issue
from tests.dispatch_test_support import make_test_active_worktree
from tests.dispatch_test_support import save_locked_run_state as save_run_state

pytestmark = pytest.mark.integration

tmp_path = Path(tempfile.mkdtemp(prefix="orchestune-test-state-"))


def _configure_checkpoint_api(forge):
    comments = []
    forge.get_repository_slug.return_value = "owner/repo"
    forge.list_all_issue_comments.side_effect = lambda _n: list(comments)

    def create_comment(_n, body):
        comment = {"id": len(comments) + 1, "body": body}
        comments.append(comment)
        return comment

    forge.create_issue_comment.side_effect = create_comment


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


def _ctx(**overrides):
    defaults = dict(
        run_state=RunState(active_worktrees={}),
        tasks_by_issue={},
        dependency_resolution={},
        ci_passed_pr_issue_numbers=set(),
        changes_requested_issue_numbers=set(),
        branch_by_issue_number={},
        prs=[],
        config=DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
        ),
    )
    defaults.update(overrides)
    actions = CycleActionAdapter(defaults["run_state"], defaults["config"], now=1.0)
    ctx = CycleContext(**defaults, actions=actions)
    actions.bind_context(ctx)
    return ctx


def _task(issue_number, subtask_id=None, yaml_error=False, forge=None):
    resolved_subtask_id = subtask_id or f"task-{issue_number}"
    register_task_issue(issue_number, resolved_subtask_id, forge=forge)
    return Task(
        issue_number=issue_number,
        subtask_id=resolved_subtask_id,
        footprint=(),
        symbols=(),
        risk=False,
        priority="medium",
        progress_partial=False,
        status_labels=("status:queued",),
        created_at="2023-01-01T00:00:00+00:00",
        depends_on=(),
        yaml_error=yaml_error,
    )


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


class TestApplyTaskLaunchesLaunchHistoryCrashSafety:
    """#519レビュー指摘(P1/P2): 親Issueへのリモート書き込みが、既存の
    クラッシュ安全順序（ローカル確定 → GitHub反映）を迂回してはならない。
    また親ごとのストアへ、他の親の起動履歴を混ぜてはならない。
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

    def _run(self, tmp_path, run_state, now, forge, *, run_state_path=None):
        from unittest.mock import MagicMock, patch

        from orchestune.dispatch.launch.service import _apply_task_launches

        _configure_checkpoint_api(forge)
        plans, dispatch_target = self._launch_plan(tmp_path)
        config = DispatcherConfig(
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=run_state_path or (tmp_path / "run_state.json"),
            worktree_root=tmp_path / "worktrees",
            dispatch_target=dispatch_target,
            parent_issue_number=100,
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
            patch.object(
                preparation,
                "resolve_worktree_head_sha",
                return_value="a" * 40,
            ),
        ):
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            mock_popen.return_value.pid = 4_201_234
            _apply_task_launches(
                plans, run_state, now, config, claim_fn=real_claim_fn(config)
            )

    def test_reserves_the_slot_before_launching(self, tmp_path, fake_forge):
        """#519レビュー2巡目(P1): レート制限の永続化は「使う前に予約する」
        順序でなければならない。起動後に書いて失敗を握り潰すと、ステートレス
        ランナーでは「エージェントは起動済みだが親Issueにも消えたrun_stateにも
        記録が無い」状態になり、次サイクルが同じ窓の中でもう1件起動できる——
        この永続化がdurableにしようとしている当の上限が破れる。
        """
        from unittest.mock import MagicMock, patch

        import orchestune.dispatch.launch.service as launch_module
        from orchestune.dispatch.launch.service import _apply_task_launches

        calls: list[str] = []
        forge = MagicMock()
        _configure_checkpoint_api(forge)
        forge.get_issue.side_effect = lambda n: (
            make_issue(number=1, subtask_id="task-1")
            if int(n) == 1
            else MagicMock(body="EPIC body")
        )
        forge.update_issue_body.side_effect = lambda n, *a, **k: calls.append(
            "persist" if int(n) == 100 else "claim-metadata"
        )

        plans, dispatch_target = self._launch_plan(tmp_path, forge=fake_forge)
        config = DispatcherConfig(
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=dispatch_target,
            parent_issue_number=100,
            forge=forge,
        )
        real_launch = launch_module._launch_on_prepared_worktree

        def _record_launch(*args, **kwargs):
            calls.append("launch")
            return real_launch(*args, **kwargs)

        with (
            patch(
                "orchestune.worktree_ops.preparation.local_or_remote_branch_exists",
                autospec=True,
                return_value=False,
            ),
            patch("orchestune.infra.git_cli.subprocess.run") as mock_run,
            patch("orchestune.dispatch.targets.subprocess.Popen") as mock_popen,
            patch.object(
                preparation,
                "resolve_worktree_head_sha",
                return_value="a" * 40,
            ),
            patch(
                "orchestune.dispatch.launch.service._launch_on_prepared_worktree",
                autospec=True,
                side_effect=_record_launch,
            ),
        ):
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            mock_popen.return_value.pid = 4_201_234
            _apply_task_launches(
                plans,
                RunState(active_worktrees={}),
                5_000_000.0,
                config,
                claim_fn=real_claim_fn(config),
            )

        # #943: claim_task経由になったことで、実際のagent起動("launch")の前に
        # claim自身の所有権メタデータ公開("claim-metadata")が挟まるようになった。
        # 検証したい不変条件（起動窓の予約("persist")が実際の起動より先に行われる
        # こと）自体は変わらない。
        assert calls[0] == "persist"
        assert "launch" in calls
        assert calls.index("persist") < calls.index("launch")
        forge.create_issue_comment.assert_called_once()

    def test_fails_closed_and_does_not_launch_when_the_reservation_fails(
        self,
        tmp_path,
        fake_forge,
    ):
        """予約に失敗したら起動しない（fail-closed）。記録できない起動を
        作らないので、上限が緩む方向へは壊れない。タスクはqueuedのまま
        次サイクルで再試行される。"""
        from unittest.mock import MagicMock, patch

        from orchestune.dispatch.launch.service import _apply_task_launches

        forge = MagicMock()
        forge.get_issue.return_value = MagicMock(body="EPIC body")
        forge.update_issue_body.side_effect = RuntimeError("transient GitHub error")

        plans, dispatch_target = self._launch_plan(tmp_path, forge=fake_forge)
        config = DispatcherConfig(
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=dispatch_target,
            parent_issue_number=100,
            forge=forge,
        )
        run_state = RunState(active_worktrees={})

        def _unexpected_claim_fn(*args, **kwargs):
            raise AssertionError(
                "claim_fn must not be called when the launch-history reservation fails"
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
            selected = _apply_task_launches(
                plans,
                run_state,
                5_000_000.0,
                config,
                claim_fn=_unexpected_claim_fn,
            )

        assert selected == []
        assert run_state.active_worktrees == {}
        assert run_state.launch_history == []
        assert not any(
            call.args[1] == "status:in-progress"
            for call in forge.add_label.call_args_list
        )

    def test_releases_the_reservation_when_launch_fails_preflight(
        self, tmp_path, fake_forge
    ):
        """#519レビュー4巡目(P2): 予約が守っているのは**エージェントのクオータ**。
        起動前の決定論的な失敗（不正なブランチ名・worktree作成失敗など）は
        クオータを消費していないので、予約を解放しなければならない。
        さもないと既定(max_launches_per_window=1)では、1件の失敗が同じ親配下の
        全タスクを1時間ブロックしてしまう。
        """
        from unittest.mock import MagicMock

        from orchestune.claim.contracts import (
            ClaimFailure,
            ClaimFailureReason,
            ClaimOutcome,
        )
        from orchestune.dispatch.launch.service import _apply_task_launches
        from orchestune.issue_parsing import launch_history_from_body

        now = 5_000_000.0
        bodies = {"current": "EPIC body"}
        forge = MagicMock()
        forge.get_issue.side_effect = lambda _n: MagicMock(body=bodies["current"])

        def _capture(_n, body):
            bodies["current"] = body

        forge.update_issue_body.side_effect = _capture

        plans, dispatch_target = self._launch_plan(tmp_path, forge=fake_forge)
        config = DispatcherConfig(
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=dispatch_target,
            parent_issue_number=100,
            forge=forge,
        )

        # #943: worktree/branch決定論的失敗はclaim_task自体の失敗
        # （WORKTREE_CREATION_FAILED）として現れるようになった。
        def _failing_claim_fn(request, default_base):
            return ClaimOutcome(
                success=False,
                issue_number=request.issue_number,
                failure=ClaimFailure(
                    reason=ClaimFailureReason.WORKTREE_CREATION_FAILED,
                    message="worktree creation failed",
                ),
            )

        selected = _apply_task_launches(
            plans,
            RunState(active_worktrees={}),
            now,
            config,
            claim_fn=_failing_claim_fn,
        )

        assert selected == []
        assert launch_history_from_body(bodies["current"]) == []

    def test_held_claim_does_not_consume_run_state_launch_history_quota(
        self, tmp_path, fake_forge
    ):
        """#943レビュー対応(Codex P1): claim_task自体がACTIVE_SAVED段階で
        held（providerを一度も呼んでいない）になったケースでは、
        `run_state.launch_history`（`max_launches_per_window`が参照するquota）
        を消費してはならない。誤って消費すると、既定
        （`max_launches_per_window=1`）では他の全タスクが1時間ブロックされる。
        """
        from unittest.mock import MagicMock

        from orchestune.claim.contracts import (
            ClaimFailure,
            ClaimFailureReason,
            ClaimOutcome,
            ClaimStage,
        )
        from orchestune.dispatch.launch.service import _apply_task_launches

        now = 5_000_000.0
        forge = MagicMock()
        forge.get_issue.return_value = MagicMock(body="EPIC body")

        plans, dispatch_target = self._launch_plan(tmp_path, forge=fake_forge)
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=dispatch_target,
            forge=forge,
        )

        def _held_claim_fn(request, default_base):
            return ClaimOutcome(
                success=False,
                issue_number=request.issue_number,
                stage=ClaimStage.ACTIVE_SAVED,
                failure=ClaimFailure(
                    reason=ClaimFailureReason.LABEL_UPDATE_FAILED,
                    message="label update failed",
                ),
            )

        run_state = RunState(active_worktrees={})
        selected = _apply_task_launches(
            plans, run_state, now, config, claim_fn=_held_claim_fn
        )

        assert selected == []
        assert run_state.launch_history == []
        assert not forge.add_label.called

    def test_footprint_overlap_conflict_does_not_consume_quota_or_modify_labels(
        self,
        tmp_path,
        fake_forge,
    ):
        """#1643: footprint overlap during claim launch is held and must not consume quota,
        post failure comments, or modify status labels."""
        from unittest.mock import MagicMock

        from orchestune.claim.contracts import (
            ClaimConflictReason,
            ClaimFailure,
            ClaimFailureReason,
            ClaimOutcome,
        )
        from orchestune.dispatch.launch.service import _apply_task_launches

        now = 5_000_000.0
        forge = MagicMock()
        forge.get_issue.return_value = MagicMock(body="EPIC body")

        plans, dispatch_target = self._launch_plan(tmp_path, forge=fake_forge)
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=dispatch_target,
            forge=forge,
        )

        def _conflict_claim_fn(request, default_base):
            return ClaimOutcome(
                success=False,
                issue_number=request.issue_number,
                claim_id=None,
                failure=ClaimFailure(
                    reason=ClaimFailureReason.CLAIM_CONFLICT,
                    message="Claim conflict with issue #1629: footprint_overlap",
                    conflict_reason=ClaimConflictReason.FOOTPRINT_OVERLAP,
                ),
            )

        run_state = RunState(active_worktrees={})
        selected = _apply_task_launches(
            plans, run_state, now, config, claim_fn=_conflict_claim_fn
        )

        assert selected == []
        assert run_state.launch_history == []
        assert not forge.add_label.called
        assert not forge.add_comment.called

    def test_releases_the_reservation_before_reporting_to_the_forge(
        self, tmp_path, fake_forge
    ):
        """#519レビュー7巡目(P2): 解放をGitHubへの報告より**後**に置くと、
        `transition_status_label`/`add_comment`が一時的なforgeエラーで送出した
        場合に解放へ到達せず、起動していないエージェントの予約が漏れる。
        既定(max_launches_per_window=1)では、その1件が同じ親配下の全タスクを
        1ウィンドウぶんブロックしてしまう。
        """
        from unittest.mock import MagicMock

        from orchestune.claim.contracts import (
            ClaimFailure,
            ClaimFailureReason,
            ClaimOutcome,
        )
        from orchestune.dispatch.launch.service import _apply_task_launches
        from orchestune.issue_parsing import launch_history_from_body

        now = 5_000_000.0
        bodies = {"current": "EPIC body"}
        forge = MagicMock()
        forge.get_issue.side_effect = lambda _n: MagicMock(body=bodies["current"])
        forge.update_issue_body.side_effect = lambda _n, body: bodies.update(
            current=body
        )
        # 起動失敗の報告そのものが失敗する（forge側の一時障害）
        forge.add_label.side_effect = RuntimeError("forge is unavailable")

        plans, dispatch_target = self._launch_plan(tmp_path, forge=fake_forge)
        config = DispatcherConfig(
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=dispatch_target,
            parent_issue_number=100,
            forge=forge,
        )

        def _failing_claim_fn(request, default_base):
            return ClaimOutcome(
                success=False,
                issue_number=request.issue_number,
                failure=ClaimFailure(
                    reason=ClaimFailureReason.WORKTREE_CREATION_FAILED,
                    message="worktree creation failed",
                ),
            )

        with pytest.raises(RuntimeError):
            _apply_task_launches(
                plans,
                RunState(active_worktrees={}),
                now,
                config,
                claim_fn=_failing_claim_fn,
            )

        # 報告が失敗してもクオータは解放済み（次サイクルで再試行できる）
        assert launch_history_from_body(bodies["current"]) == []

    def test_releases_the_reservation_when_launch_raises_unexpected_exception(
        self,
        tmp_path,
        fake_forge,
    ):
        """#568: 起動処理自体（#943以降はclaim_task）が予期せぬ例外（OSErrorや
        クラッシュ等）を送出した場合でも、try/finally (コンテキストマネージャ)
        により確実に予約が解放される。
        """
        from unittest.mock import MagicMock

        from orchestune.dispatch.launch.service import _apply_task_launches
        from orchestune.issue_parsing import launch_history_from_body

        now = 5_000_000.0
        bodies = {"current": "EPIC body"}
        forge = MagicMock()
        forge.get_issue.side_effect = lambda _n: MagicMock(body=bodies["current"])
        forge.update_issue_body.side_effect = lambda _n, body: bodies.update(
            current=body
        )

        plans, dispatch_target = self._launch_plan(tmp_path, forge=fake_forge)
        config = DispatcherConfig(
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=dispatch_target,
            parent_issue_number=100,
            forge=forge,
        )

        def _crashing_claim_fn(request, default_base):
            raise RuntimeError("unexpected crash during worktree creation")

        with pytest.raises(
            RuntimeError, match="unexpected crash during worktree creation"
        ):
            _apply_task_launches(
                plans,
                RunState(active_worktrees={}),
                now,
                config,
                claim_fn=_crashing_claim_fn,
            )

        # 予期せぬ例外で脱出しても、finally でクオータは解放される
        assert launch_history_from_body(bodies["current"]) == []

    def test_keeps_the_reservation_when_launch_succeeds(self, tmp_path):
        """成功時は当然、予約を残す（解放処理が誤って消さないこと）。"""
        from unittest.mock import MagicMock

        from orchestune.issue_parsing import launch_history_from_body

        now = 5_000_000.0
        bodies = {"current": "EPIC body"}
        forge = MagicMock()
        forge.get_issue.side_effect = lambda n: (
            make_issue(number=1, subtask_id="task-1")
            if int(n) == 1
            else MagicMock(body=bodies["current"])
        )

        def _update_issue_body(n, body):
            if int(n) == 100:
                bodies["current"] = body

        forge.update_issue_body.side_effect = _update_issue_body

        self._run(tmp_path, RunState(active_worktrees={}), now, forge)

        assert launch_history_from_body(bodies["current"]) == [now]

    def test_does_not_copy_other_parents_launches_into_this_parent(self, tmp_path):
        """#519レビュー指摘(P2): run_state.launch_historyは複数の親をまたいで
        共有される。親Bのサイクルで、親Aの起動タイムスタンプを親Bの本文へ
        書き込んではならない（永続化される上限は親ごとと文書化しているため）。"""
        from unittest.mock import MagicMock

        from orchestune.issue_parsing import launch_history_from_body

        forge = MagicMock()
        forge.get_issue.side_effect = lambda n: (
            make_issue(number=1, subtask_id="task-1")
            if int(n) == 1
            else MagicMock(body="EPIC body")
        )
        now = 5_000_000.0
        other_parents_launch = now - 60.0

        self._run(
            tmp_path,
            RunState(active_worktrees={}, launch_history=[other_parents_launch]),
            now,
            forge,
        )

        # #943: claim_task経由になったことで、起動対象タスク自身(#1)にも
        # 所有権メタデータ公開のためのupdate_issue_body呼び出しが挟まる。
        # ここで検証したいのは親Issue(#100)の本文なので、その呼び出しを
        # 明示的に選び出す。
        parent_call = next(
            call
            for call in forge.update_issue_body.call_args_list
            if call.args[0] == 100
        )
        written_body = parent_call.args[1]
        assert launch_history_from_body(written_body) == [now]

    def test_appends_to_the_parents_own_persisted_history(self, tmp_path):
        """親自身の既存履歴には追記する（多重集合として重複も保つ）。"""
        from unittest.mock import MagicMock

        from orchestune.issue_parsing import launch_history_from_body

        now = 5_000_000.0
        prior = now - 30.0
        forge = MagicMock()
        forge.get_issue.side_effect = lambda n: (
            make_issue(number=1, subtask_id="task-1")
            if int(n) == 1
            else MagicMock(
                body=(
                    "EPIC\n\n<!-- orchestune:launch-history -->\n"
                    f"```yaml\nlaunch_history:\n- {prior}\n```\n"
                )
            )
        )

        self._run(tmp_path, RunState(active_worktrees={}), now, forge)

        parent_call = next(
            call
            for call in forge.update_issue_body.call_args_list
            if call.args[0] == 100
        )
        written_body = parent_call.args[1]
        assert launch_history_from_body(written_body) == [prior, now]


class TestLaunchReservationContextManager:
    """#568: _launch_reservation コンテキストマネージャ単体の構造的保証を検証する。"""

    def test_launch_reservation_preserves_slot_when_committed(
        self, tmp_path, fake_forge
    ):
        from unittest.mock import MagicMock

        from orchestune.dispatch.launch.service import _launch_reservation
        from orchestune.issue_parsing import launch_history_from_body

        now = 5_000_000.0
        bodies = {"current": "EPIC body"}
        forge = MagicMock()
        forge.get_issue.side_effect = lambda _n: MagicMock(body=bodies["current"])
        forge.update_issue_body.side_effect = lambda _n, body: bodies.update(
            current=body
        )
        config = DispatcherConfig(
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=MagicMock(),
            parent_issue_number=100,
            forge=forge,
        )

        with _launch_reservation(now, config) as commit:
            assert launch_history_from_body(bodies["current"]) == [now]
            commit()

        assert launch_history_from_body(bodies["current"]) == [now]

    def test_launch_reservation_releases_slot_when_not_committed(
        self, tmp_path, fake_forge
    ):
        from unittest.mock import MagicMock

        from orchestune.dispatch.launch.service import _launch_reservation
        from orchestune.issue_parsing import launch_history_from_body

        now = 5_000_000.0
        bodies = {"current": "EPIC body"}
        forge = MagicMock()
        forge.get_issue.side_effect = lambda _n: MagicMock(body=bodies["current"])
        forge.update_issue_body.side_effect = lambda _n, body: bodies.update(
            current=body
        )
        config = DispatcherConfig(
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=MagicMock(),
            parent_issue_number=100,
            forge=forge,
        )

        with _launch_reservation(now, config):
            assert launch_history_from_body(bodies["current"]) == [now]
            # commit is not called

        assert launch_history_from_body(bodies["current"]) == []

    def test_launch_reservation_releases_slot_on_exception(self, tmp_path, fake_forge):
        from unittest.mock import MagicMock

        from orchestune.dispatch.launch.service import _launch_reservation
        from orchestune.issue_parsing import launch_history_from_body

        now = 5_000_000.0
        bodies = {"current": "EPIC body"}
        forge = MagicMock()
        forge.get_issue.side_effect = lambda _n: MagicMock(body=bodies["current"])
        forge.update_issue_body.side_effect = lambda _n, body: bodies.update(
            current=body
        )
        config = DispatcherConfig(
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=MagicMock(),
            parent_issue_number=100,
            forge=forge,
        )

        with pytest.raises(ValueError, match="simulated failure"):
            with _launch_reservation(now, config):
                assert launch_history_from_body(bodies["current"]) == [now]
                raise ValueError("simulated failure")

        assert launch_history_from_body(bodies["current"]) == []

    def test_launch_reservation_yields_none_when_persist_fails(
        self, tmp_path, fake_forge
    ):
        from unittest.mock import MagicMock

        from orchestune.dispatch.launch.service import _launch_reservation
        from orchestune.issue_parsing import launch_history_from_body

        now = 5_000_000.0
        bodies = {"current": "EPIC body"}
        forge = MagicMock()
        forge.get_issue.return_value = MagicMock(body=bodies["current"])
        forge.update_issue_body.side_effect = RuntimeError("transient GitHub error")
        config = DispatcherConfig(
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=MagicMock(),
            parent_issue_number=100,
            forge=forge,
        )

        with _launch_reservation(now, config, issue_number=1) as commit:
            assert commit is None

        assert launch_history_from_body(bodies["current"]) == []
