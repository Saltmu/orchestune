"""#2065: 起動計画で解決したタスクブランチprefixのclaimへの伝播テスト。"""

from unittest.mock import MagicMock, patch

from orchestune.branch_naming import build_task_branch_name
from orchestune.claim.contracts import ClaimOutcome
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.launch import service as launch_service
from orchestune.dispatch.launch.service import (
    _decide_task_launch_plan,
    _try_planned_launch,
)
from orchestune.dispatch.scoring import Task
from orchestune.dispatch.worktree import LaunchResult
from orchestune.ledger.run_state import RunState
from tests.conftest import register_task_issue


def _task(issue_number, subtask_id=None):
    resolved_subtask_id = subtask_id or f"task-{issue_number}"
    register_task_issue(issue_number, resolved_subtask_id)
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
    )


class TestPlannedLaunchPrefixPropagation:
    """#2065レビュー対応(Codex P1): 起動計画で解決したprefixがclaimへ伝播し、
    実際に起動されるブランチが計画・ジャーナルと一致すること。"""

    def _run_planned_launch(self, tmp_path, config):
        task = _task(1)
        plan = _decide_task_launch_plan([task], {}, config)[0]
        captured = {}

        def fake_claim(request, base_branch):
            captured["request"] = request
            branch = build_task_branch_name(
                request.issue_number, "task-1", prefix=request.branch_prefix
            )
            return ClaimOutcome(
                success=True,
                issue_number=request.issue_number,
                branch=branch,
                worktree_path=tmp_path / "worktrees" / branch.replace("/", "-"),
                base_ref="origin/main",
            )

        def fake_launch(task_, branch, worktree_path, target, base_ref, **kwargs):
            captured["launched_branch"] = branch
            return LaunchResult(
                issue_number=task_.issue_number,
                branch=branch,
                worktree_path=str(worktree_path),
                pid=123,
                launched=True,
            )

        with patch.object(
            launch_service,
            "_launch_on_prepared_worktree",
            side_effect=fake_launch,
        ):
            result = _try_planned_launch(
                plan,
                MagicMock(),
                config,
                RunState(active_worktrees={}),
                fake_claim,
                now=1000.0,
            )
        assert result is not None
        return plan, captured

    def test_cloud_routine_prefix_reaches_claim_and_launch(self, tmp_path, fake_forge):
        from orchestune.dispatch.targets import (
            ClaudeCodeCloudRoutineDispatchTarget,
        )

        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=ClaudeCodeCloudRoutineDispatchTarget("rid", "rtok"),
            forge=fake_forge,
        )
        plan, captured = self._run_planned_launch(tmp_path, config)
        assert plan.branch_name == "claude/issue-1-task-1"
        assert captured["request"].branch_prefix == "claude"
        assert captured["launched_branch"] == "claude/issue-1-task-1"

    def test_default_prefix_reaches_claim_and_launch(self, tmp_path, fake_forge):
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            forge=fake_forge,
        )
        plan, captured = self._run_planned_launch(tmp_path, config)
        assert plan.branch_name == "task/issue-1-task-1"
        assert captured["request"].branch_prefix == "task"
        assert captured["launched_branch"] == "task/issue-1-task-1"
