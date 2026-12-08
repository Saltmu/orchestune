"""Issue #2294: orchestune.dispatch.launch.plan の純粋ロジック単体テスト。"""

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import orchestune.dispatch.launch.plan as plan_mod
import orchestune.dispatch.launch.service as service_mod
from orchestune.claim.contracts import (
    ClaimConflictReason,
    ClaimFailure,
    ClaimFailureReason,
    ClaimOutcome,
    ReservationKind,
)
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.launch.plan import (
    TaskLaunchPlan,
    _build_active_worktree_from_launch,
    _build_duplicate_skip_message,
    _decide_invalid_footprint_tasks,
    _decide_task_launch_plan,
    _decide_yaml_error_tasks,
    _idempotent_commit,
    _resolve_claim_failure_launch_result,
    _resolve_launch_failure_transition,
    _with_claim_identity,
)
from orchestune.dispatch.scoring import Task
from orchestune.dispatch.worktree import LaunchResult
from orchestune.labels import StatusLabel
from orchestune.ledger.run_state import RunState
from orchestune.models import PrRecord


def _task(
    issue_number: int,
    *,
    subtask_id: str | None = None,
    yaml_error: bool = False,
    footprint_error: str | None = None,
) -> Task:
    return Task(
        issue_number=issue_number,
        subtask_id=subtask_id or f"task-{issue_number}",
        footprint=(),
        symbols=(),
        risk=False,
        priority="medium",
        progress_partial=False,
        status_labels=("status:queued",),
        created_at="2026-01-01T00:00:00+00:00",
        depends_on=(),
        yaml_error=yaml_error,
        footprint_error=footprint_error,
    )


def _config(tmp_path: Path, forge=None) -> DispatcherConfig:
    return DispatcherConfig(
        parent_issue_number=100,
        events_log_path=tmp_path / "events.jsonl",
        run_state_path=tmp_path / "run_state.json",
        worktree_root=tmp_path / "worktrees",
        forge=forge,
    )


def test_plan_symbols_are_reexported_by_service():
    for name in (
        "TaskLaunchPlan",
        "LaunchContext",
        "_decide_duplicate_candidates",
        "_decide_yaml_error_tasks",
        "_decide_invalid_footprint_tasks",
        "_decide_task_launch_plan",
        "_build_active_worktree_from_launch",
        "_resolve_claim_failure_launch_result",
        "_with_claim_identity",
    ):
        assert getattr(service_mod, name) is getattr(plan_mod, name)


def test_service_module_is_under_800_lines():
    lines = Path(service_mod.__file__).read_text(encoding="utf-8").splitlines()
    assert len(lines) < 800


def test_decide_yaml_and_footprint_error_tasks():
    yaml_err = _task(1, yaml_error=True, footprint_error="bad")
    fp_err = _task(2, footprint_error="empty footprint")
    ok = _task(3)

    assert _decide_yaml_error_tasks([yaml_err, fp_err, ok]) == [yaml_err]
    assert _decide_invalid_footprint_tasks([yaml_err, fp_err, ok]) == [fp_err]


def test_decide_task_launch_plan_resolves_branch_and_base(tmp_path: Path, fake_forge):
    cfg = _config(tmp_path, forge=fake_forge)
    t1 = _task(1, subtask_id="alpha")
    t2 = _task(2, subtask_id="")
    t2 = replace(t2, subtask_id="")

    plans = _decide_task_launch_plan([t1, t2], {1: "task/issue-0-dep"}, cfg)

    assert len(plans) == 2
    assert plans[0].branch_name == "task/issue-1-alpha"
    assert plans[0].base_branch_for_launch == "task/issue-0-dep"
    assert plans[1].branch_name == "task/issue-2-task-2"
    assert plans[1].base_branch_for_launch == "parent/issue-100"


def test_build_duplicate_skip_message_and_failure_transition():
    pr = PrRecord(
        number=42,
        head_ref="task/issue-7-sub",
        base_ref="main",
        head_sha="abc1234",
        state="OPEN",
        title="PR",
        changed_files=[],
    )
    msg = _build_duplicate_skip_message(7, pr)
    assert "PR #42" in msg
    assert "--adopt-pr 42" in msg

    task = _task(7)
    val_target, old_labels, val_comment = _resolve_launch_failure_transition(
        task, SimpleNamespace(claim_id="c1", validation_error=True, error_message="bad")
    )
    assert val_target == StatusLabel.BLOCKED_HUMAN_REVIEW
    assert StatusLabel.IN_PROGRESS in old_labels
    assert "bad" in val_comment

    err_target, old_labels_no_claim, err_comment = _resolve_launch_failure_transition(
        task,
        SimpleNamespace(claim_id=None, validation_error=False, error_message="boom"),
    )
    assert err_target == StatusLabel.BLOCKED_HUMAN_REVIEW
    assert StatusLabel.IN_PROGRESS not in old_labels_no_claim
    assert "boom" in err_comment


def test_build_active_worktree_requires_reservation(tmp_path: Path, fake_forge):
    task = _task(9)
    plan = TaskLaunchPlan(
        task, "task/issue-9-task-9", "parent/issue-100", "parent/issue-100"
    )
    launch = SimpleNamespace(
        pid=123,
        dispatch_started_at=10.0,
        external_id=None,
        external_url=None,
        launch_attempt_id="att-1",
        branch="task/issue-9-task-9",
        worktree_path=str(tmp_path / "wt"),
        base_ref="parent/issue-100",
    )
    with pytest.raises(ValueError, match="without its claim reservation"):
        _build_active_worktree_from_launch(
            task,
            plan,
            launch,
            RunState(active_worktrees={}),
            10.0,
            _config(tmp_path, forge=fake_forge),
        )


def test_resolve_claim_failure_and_with_claim_identity(tmp_path: Path):
    task = _task(5)
    plan = TaskLaunchPlan(
        task, "task/issue-5-task-5", "parent/issue-100", "parent/issue-100"
    )

    held_outcome = ClaimOutcome(
        success=False,
        issue_number=5,
        failure=ClaimFailure(
            reason=ClaimFailureReason.CLAIM_CONFLICT,
            message="overlap",
            conflict_reason=ClaimConflictReason.FOOTPRINT_OVERLAP,
        ),
    )
    assert _resolve_claim_failure_launch_result(plan, held_outcome).held is True

    launch = LaunchResult(
        issue_number=5,
        branch="task/issue-5-task-5",
        worktree_path=str(tmp_path / "wt"),
        pid=1,
        launched=True,
    )
    outcome = ClaimOutcome(
        success=True,
        issue_number=5,
        claim_id="claim-1",
        base_ref="parent/issue-100",
        reservation_kind=ReservationKind.FOOTPRINT,
    )
    updated = _with_claim_identity(launch, outcome)
    assert updated.claim_id == "claim-1"
    assert updated.base_ref == "parent/issue-100"
    assert updated.reservation_kind == "footprint"


def test_idempotent_commit_calls_callback_once():
    calls = []
    commit = _idempotent_commit(lambda: calls.append(1))
    commit()
    commit()
    assert calls == [1]
