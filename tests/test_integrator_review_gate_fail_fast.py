"""Regression tests for #2114: child-review-gate fail-fast and cycle memoization."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from orchestune.integrator import review_gate as review_gate_mod
from orchestune.integrator import steps as steps_mod
from orchestune.integrator.steps import (
    AutoMergeChildIntegrationStep,
    MergeAndTestStep,
    _decide_child_review_gate,
)
from orchestune.integrator.task_branch_source import (
    CanonicalBranchState,
    ResolutionSource,
    TaskBranchResolution,
)
from orchestune.integrator.types import (
    IntegrationContext,
    IntegrationStatus,
    IntegratorConfig,
    TaskIntegrationProof,
)
from orchestune.models import Task
from orchestune.outcome_record import (
    OutcomeLookupResult,
    OutcomeLookupState,
    OutcomeRecord,
    ReviewSummary,
)

CHILD_SHA = "a" * 40
BASE_SHA = "b" * 40


def _make_task(issue_number: int = 101, subtask_id: str = "task-a") -> Task:
    return Task(
        issue_number=issue_number,
        subtask_id=subtask_id,
        footprint=("orchestune/foo.py",),
        symbols=(),
        depends_on=(),
        risk=False,
        priority="medium",
        progress_partial=False,
        status_labels=("status:done",),
        created_at="2026-12-04T00:00:00Z",
    )


def _make_context(
    tmp_path: Path,
    *,
    child_review_gate: str = "required",
    apply: bool = True,
) -> tuple[IntegrationContext, MagicMock]:
    forge = MagicMock()
    forge.list_comments.return_value = []
    forge.get_issue_labels.return_value = ()
    forge.list_open_prs.return_value = []
    config = IntegratorConfig(
        parent_issue_number=99,
        repository_root=tmp_path,
        forge=forge,
        apply=apply,
        child_review_gate=child_review_gate,
    )
    ctx = IntegrationContext(
        config=config,
        repository_root=tmp_path,
        original_root=tmp_path,
        base_branch="origin/parent/issue-99",
        temp_branch="integration/temp-parent-issue-99-abc",
        active_done_tasks=[_make_task()],
    )
    return ctx, forge


def _passing_outcome(head_sha: str = CHILD_SHA) -> OutcomeLookupResult:
    record = OutcomeRecord(
        result="done",
        issue=101,
        pr=201,
        claim_id="claim-1",
        completion_id="comp-1",
        head_sha=head_sha,
        review=ReviewSummary(
            bot="codex",
            rounds=1,
            verdict="pass",
            reviewed_head_sha=head_sha,
        ),
    )
    return OutcomeLookupResult(state=OutcomeLookupState.FOUND, record=record)


def _absent_outcome() -> OutcomeLookupResult:
    return OutcomeLookupResult(state=OutcomeLookupState.ABSENT, record=None)


def test_merge_step_fail_fast_blocks_before_temp_branch_and_ci(
    tmp_path: Path, monkeypatch
) -> None:
    ctx, forge = _make_context(tmp_path, child_review_gate="required")
    merger = MagicMock()
    resolution = TaskBranchResolution(
        issue_number=101,
        branch_name="task/issue-101-task-a",
        source=ResolutionSource.CANONICAL,
        canonical_branch="task/issue-101-task-a",
        canonical_state=CanonicalBranchState.PRESENT,
        pr=None,
    )
    merger._resolve_and_fetch_task_branch.return_value = (
        resolution,
        False,
        CHILD_SHA,
        "",
    )
    monkeypatch.setattr(
        MergeAndTestStep, "_new_merger", staticmethod(lambda _c: merger)
    )
    monkeypatch.setattr(
        steps_mod, "prepare_attempt_context", lambda _c, _m: (None, None)
    )
    monkeypatch.setattr(
        steps_mod,
        "run_git",
        lambda *_a, **_kw: MagicMock(stdout=BASE_SHA + "\n"),
    )
    fetch_mock = MagicMock(return_value=_absent_outcome())
    monkeypatch.setattr(review_gate_mod, "fetch_child_review_gate_outcome", fetch_mock)
    monkeypatch.setattr(steps_mod, "fetch_child_review_gate_outcome", fetch_mock)

    report = MergeAndTestStep().execute(ctx)

    assert report["status"] == IntegrationStatus.REVIEW_GATE_BLOCKED
    assert report.get("child_review_gate_failures") == [
        {"reason": "absent", "issue_number": 101, "expected_sha": CHILD_SHA}
    ]
    merger.create_temp_branch.assert_not_called()
    merger.merge_and_test_tasks.assert_not_called()
    forge.add_label.assert_called_once_with(99, "status:blocked-human-review")
    forge.add_comment.assert_called_once()


def test_merge_step_skips_preflight_when_child_review_gate_off(
    tmp_path: Path, monkeypatch
) -> None:
    ctx, _ = _make_context(tmp_path, child_review_gate="off")
    merger = MagicMock()
    merger.create_temp_branch.return_value = True
    merger.merge_and_test_tasks.return_value = (["task-a"], [], [], {}, {})
    merger.merged_task_proofs = {}
    monkeypatch.setattr(
        MergeAndTestStep, "_new_merger", staticmethod(lambda _c: merger)
    )
    monkeypatch.setattr(
        steps_mod, "prepare_attempt_context", lambda _c, _m: (None, None)
    )
    monkeypatch.setattr(
        steps_mod,
        "run_git",
        lambda *_a, **_kw: MagicMock(stdout=BASE_SHA + "\n"),
    )
    monkeypatch.setattr(steps_mod, "set_new_attempt_identity", lambda _c: None)
    fetch_mock = MagicMock(return_value=_absent_outcome())
    monkeypatch.setattr(review_gate_mod, "fetch_child_review_gate_outcome", fetch_mock)
    monkeypatch.setattr(steps_mod, "fetch_child_review_gate_outcome", fetch_mock)

    report = MergeAndTestStep().execute(ctx)

    assert report["status"] == IntegrationStatus.SUCCESS
    fetch_mock.assert_not_called()
    merger.create_temp_branch.assert_called_once()
    merger.merge_and_test_tasks.assert_called_once()


def test_child_review_gate_outcome_is_memoized_across_cycle_steps(
    tmp_path: Path, monkeypatch
) -> None:
    ctx, _ = _make_context(tmp_path, child_review_gate="required")
    ctx.merged_tasks = ["task-a"]
    ctx.merged_task_proofs = {
        101: TaskIntegrationProof(
            issue_number=101,
            subtask_id="task-a",
            branch_name="task/issue-101-task-a",
            source_sha=CHILD_SHA,
        )
    }
    fetch_mock = MagicMock(return_value=_passing_outcome(CHILD_SHA))
    monkeypatch.setattr(review_gate_mod, "fetch_child_review_gate_outcome", fetch_mock)
    monkeypatch.setattr(steps_mod, "fetch_child_review_gate_outcome", fetch_mock)

    first = _decide_child_review_gate(ctx)
    second = _decide_child_review_gate(ctx)
    third = AutoMergeChildIntegrationStep()._evaluate_child_review_gate(ctx)

    assert first.passed
    assert second.passed
    assert third is None
    assert fetch_mock.call_count == 1


def test_merge_step_preflight_excludes_dependency_blocked_child(
    tmp_path: Path, monkeypatch
) -> None:
    ctx, _ = _make_context(tmp_path, child_review_gate="required")
    eligible_task = _make_task(issue_number=101, subtask_id="task-a")
    blocked_task = _make_task(issue_number=102, subtask_id="task-b")
    ctx.active_done_tasks = [eligible_task, blocked_task]

    merger = MagicMock()
    merger._check_task_blocking.side_effect = (
        lambda task, *_a, **_kw: "blocked by unmerged dependency"
        if task.subtask_id == "task-b"
        else None
    )
    resolution = TaskBranchResolution(
        issue_number=101,
        branch_name="task/issue-101-task-a",
        source=ResolutionSource.CANONICAL,
        canonical_branch="task/issue-101-task-a",
        canonical_state=CanonicalBranchState.PRESENT,
        pr=None,
    )
    merger._resolve_and_fetch_task_branch.return_value = (
        resolution,
        False,
        CHILD_SHA,
        "",
    )
    merger.create_temp_branch.return_value = True
    merger.merge_and_test_tasks.return_value = (
        ["task-a"],
        [],
        ["task-b"],
        {},
        {"task-b": "blocked by unmerged dependency"},
    )
    merger.merged_task_proofs = {}

    monkeypatch.setattr(
        MergeAndTestStep, "_new_merger", staticmethod(lambda _c: merger)
    )
    monkeypatch.setattr(
        steps_mod, "prepare_attempt_context", lambda _c, _m: (None, None)
    )
    monkeypatch.setattr(
        steps_mod,
        "run_git",
        lambda *_a, **_kw: MagicMock(stdout=BASE_SHA + "\n"),
    )
    monkeypatch.setattr(steps_mod, "set_new_attempt_identity", lambda _c: None)

    def _fetch(_forge, issue_number: int) -> OutcomeLookupResult:
        return _passing_outcome(CHILD_SHA) if issue_number == 101 else _absent_outcome()

    fetch_mock = MagicMock(side_effect=_fetch)
    monkeypatch.setattr(review_gate_mod, "fetch_child_review_gate_outcome", fetch_mock)
    monkeypatch.setattr(steps_mod, "fetch_child_review_gate_outcome", fetch_mock)

    report = MergeAndTestStep().execute(ctx)

    assert report["status"] == IntegrationStatus.SUCCESS
    assert fetch_mock.call_count == 1
    merger.merge_and_test_tasks.assert_called_once()
