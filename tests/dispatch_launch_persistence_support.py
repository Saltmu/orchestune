"""Shared helpers for dispatch launch persistence tests."""

import tempfile
from pathlib import Path

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.actions import CycleActionAdapter
from orchestune.dispatch.rules import CycleContext
from orchestune.dispatch.scoring import Task
from orchestune.ledger.run_state import RunState
from tests.conftest import register_task_issue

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
