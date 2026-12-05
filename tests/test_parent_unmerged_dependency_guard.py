"""Regression tests for Issue #2210: unmerged parent-scoped OPEN + status:done dependencies."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from orchestune.claim.next_selector import _build_dependency_assessments
from orchestune.dependencies.assessment import DependencyState
from orchestune.dependencies.policy import decide_stack_target, has_pending_dependencies
from orchestune.dependencies.resolution import TaskDependencies
from orchestune.dispatch.cycle.task_view import CycleLedger, CycleTaskView
from orchestune.dispatch.status_dependency_policy import dependencies_completed
from orchestune.dispatch.status_repair_dependencies import evaluate_fresh_dependencies
from orchestune.labels import NOT_NEEDED_REVIEW_PENDING, StatusLabel
from orchestune.models import Task
from tests.conftest import make_issue, make_task


@dataclass(frozen=True)
class _CompletionEvidence:
    confirmed: frozenset[int] = frozenset()

    def is_completion_confirmed(self, issue_number: int) -> bool:
        return issue_number in self.confirmed


def _make_cycle_view(
    tasks_by_issue: dict[int, Task],
    dependency_resolution: dict[int, TaskDependencies],
    *,
    ci_passed: set[int] | None = None,
    branch_by_issue: dict[int, str] | None = None,
    prior_completed: set[int] | None = None,
    recorded_completions: set[int] | None = None,
) -> CycleTaskView:
    observations = {
        "tasks_by_issue": tasks_by_issue,
        "dependency_resolution": dependency_resolution,
        "ci_passed_pr_issue_numbers": ci_passed or set(),
        "changes_requested_issue_numbers": set(),
        "branch_by_issue_number": branch_by_issue or {},
        "branch_resolutions_by_issue": {},
        "prior_parent_merge_completed_issue_numbers": prior_completed or set(),
        "prior_parent_merge_hold_issue_numbers": set(),
        "prior_parent_merge_repair_attempted_issue_numbers": set(),
        "issue_records_by_number": {},
        "prs": (),
    }
    ledger = CycleLedger(
        effective_labels={},
        recorded_completions=set(recorded_completions or set()),
        launch_states={},
    )
    return CycleTaskView(observations, ledger)


class TestCycleTaskViewParentDependencyGuard:
    def test_parent_scoped_open_done_dependencies_stay_not_completed(self) -> None:
        dep_a = make_task(
            2181,
            subtask_id="dep-a",
            parent_number=2123,
            issue_state="OPEN",
            status_labels=(StatusLabel.DONE,),
        )
        dep_b = make_task(
            2182,
            subtask_id="dep-b",
            parent_number=2123,
            issue_state="OPEN",
            status_labels=(StatusLabel.DONE,),
        )
        child_c = make_task(
            2183,
            subtask_id="child-c",
            parent_number=2123,
            depends_on=("dep-a", "dep-b"),
            issue_state="OPEN",
            status_labels=(StatusLabel.BLOCKED,),
        )
        view = _make_cycle_view(
            {2181: dep_a, 2182: dep_b, 2183: child_c},
            {2183: TaskDependencies(resolved=(2181, 2182), unresolved=())},
        )
        assert view.is_effectively_done(2181) is False
        assert view.is_effectively_done(2182) is False
        assert view.is_completion_confirmed(2181) is False
        assert view.is_completion_confirmed(2182) is False
        assessment = view.assess_dependencies(2183)
        assert assessment is not None
        assert not dependencies_completed(assessment)

    def test_parent_scoped_closed_or_prior_merged_or_not_needed_completes(
        self,
    ) -> None:
        dep_closed = make_task(
            2181,
            subtask_id="dep-closed",
            parent_number=2123,
            issue_state="CLOSED",
            status_labels=(StatusLabel.DONE,),
        )
        dep_prior = make_task(
            2182,
            subtask_id="dep-prior",
            parent_number=2123,
            issue_state="OPEN",
            status_labels=(StatusLabel.DONE,),
        )
        dep_not_needed = make_task(
            2185,
            subtask_id="dep-nn",
            parent_number=2123,
            issue_state="OPEN",
            status_labels=(StatusLabel.NOT_NEEDED,),
        )
        child_c = make_task(
            2183,
            subtask_id="child-c",
            parent_number=2123,
            depends_on=("dep-closed", "dep-prior", "dep-nn"),
            issue_state="OPEN",
            status_labels=(StatusLabel.BLOCKED,),
        )
        view = _make_cycle_view(
            {2181: dep_closed, 2182: dep_prior, 2185: dep_not_needed, 2183: child_c},
            {2183: TaskDependencies(resolved=(2181, 2182, 2185), unresolved=())},
            prior_completed={2182},
        )
        assert view.is_effectively_done(2181) is True
        assert view.is_effectively_done(2182) is True
        assert view.is_effectively_done(2185) is True
        assessment = view.assess_dependencies(2183)
        assert assessment is not None
        assert dependencies_completed(assessment)

    def test_single_unmerged_open_done_with_ci_passed_stacks_on_branch(self) -> None:
        dep_a = make_task(
            2181,
            subtask_id="dep-a",
            parent_number=2123,
            issue_state="OPEN",
            status_labels=(StatusLabel.DONE,),
        )
        child_b = make_task(
            2183,
            subtask_id="child-b",
            parent_number=2123,
            depends_on=("dep-a",),
            issue_state="OPEN",
            status_labels=(StatusLabel.BLOCKED,),
        )
        view = _make_cycle_view(
            {2181: dep_a, 2183: child_b},
            {
                2181: TaskDependencies(resolved=(), unresolved=()),
                2183: TaskDependencies(resolved=(2181,), unresolved=()),
            },
            ci_passed={2181},
            branch_by_issue={2181: "task/issue-2181-dep-a"},
        )
        assessment = view.assess_dependencies(2183)
        assert assessment is not None
        assert assessment.resolved[0].state == DependencyState.CI_PASSED_UNMERGED
        decision = decide_stack_target(2183, view)
        assert decision.target is not None
        assert decision.target.branch == "task/issue-2181-dep-a"

    def test_standalone_open_done_remains_completed(self) -> None:
        dep_a = make_task(
            10,
            subtask_id="dep-a",
            parent_number=None,
            issue_state="OPEN",
            status_labels=(StatusLabel.DONE,),
        )
        child_b = make_task(
            11,
            subtask_id="child-b",
            parent_number=None,
            depends_on=("dep-a",),
            issue_state="OPEN",
            status_labels=(StatusLabel.BLOCKED,),
        )
        view = _make_cycle_view(
            {10: dep_a, 11: child_b},
            {11: TaskDependencies(resolved=(10,), unresolved=())},
        )
        assert view.is_effectively_done(10) is True
        assessment = view.assess_dependencies(11)
        assert assessment is not None
        assert dependencies_completed(assessment)


class TestFreshDependencyEvaluationParentGuard:
    def test_live_open_done_parent_dependency_blocks_promotion(
        self, in_memory_forge
    ) -> None:
        dep_a = make_task(
            2181,
            subtask_id="dep-a",
            parent_number=2123,
            issue_state="OPEN",
            status_labels=(StatusLabel.DONE,),
        )
        child_c = make_task(
            2183,
            subtask_id="child-c",
            parent_number=2123,
            depends_on=("dep-a",),
            issue_state="OPEN",
            status_labels=(StatusLabel.BLOCKED,),
        )
        in_memory_forge.seed_issue(
            make_issue(
                2181,
                subtask_id="dep-a",
                parent={"number": 2123},
                labels=(StatusLabel.DONE,),
                state="OPEN",
            )
        )
        in_memory_forge.seed_issue(
            make_issue(
                2183,
                subtask_id="child-c",
                parent={"number": 2123},
                depends_on=("dep-a",),
                labels=(StatusLabel.BLOCKED,),
                state="OPEN",
            )
        )
        evaluation = evaluate_fresh_dependencies(
            child_c,
            {2181: dep_a, 2183: child_c},
            completion_evidence=_CompletionEvidence(),
            forge=in_memory_forge,
        )
        assert evaluation is not None
        assert not dependencies_completed(evaluation.assessment)

    def test_live_closed_parent_dependency_allows_promotion(
        self, in_memory_forge
    ) -> None:
        dep_a = make_task(
            2181,
            subtask_id="dep-a",
            parent_number=2123,
            issue_state="OPEN",
            status_labels=(StatusLabel.DONE,),
        )
        child_c = make_task(
            2183,
            subtask_id="child-c",
            parent_number=2123,
            depends_on=("dep-a",),
            issue_state="OPEN",
            status_labels=(StatusLabel.BLOCKED,),
        )
        in_memory_forge.seed_issue(
            make_issue(
                2181,
                subtask_id="dep-a",
                parent={"number": 2123},
                labels=(StatusLabel.DONE,),
                state="CLOSED",
            )
        )
        in_memory_forge.seed_issue(
            make_issue(
                2183,
                subtask_id="child-c",
                parent={"number": 2123},
                depends_on=("dep-a",),
                labels=(StatusLabel.BLOCKED,),
                state="OPEN",
            )
        )
        evaluation = evaluate_fresh_dependencies(
            child_c,
            {2181: dep_a, 2183: child_c},
            completion_evidence=_CompletionEvidence(),
            forge=in_memory_forge,
        )
        assert evaluation is not None
        assert dependencies_completed(evaluation.assessment)


class TestLocalDependencyStateViewParentGuard:
    def test_claim_next_treats_unmerged_parent_open_done_as_pending(self) -> None:
        dep_a = make_task(
            2181,
            subtask_id="dep-a",
            parent_number=2123,
            issue_state="OPEN",
            status_labels=(StatusLabel.DONE,),
        )
        child_c = make_task(
            2183,
            subtask_id="child-c",
            parent_number=2123,
            depends_on=("dep-a",),
            issue_state="OPEN",
            status_labels=(StatusLabel.QUEUED,),
        )
        assessments = _build_dependency_assessments({2181: dep_a, 2183: child_c})
        assert has_pending_dependencies(assessments[2183]) is True

    def test_claim_next_accepts_closed_or_approved_not_needed_and_blocks_pending_review(
        self,
    ) -> None:
        dep_closed = make_task(
            2181,
            subtask_id="dep-closed",
            parent_number=2123,
            issue_state="CLOSED",
            status_labels=(StatusLabel.DONE,),
        )
        dep_nn = make_task(
            2182,
            subtask_id="dep-nn",
            parent_number=2123,
            issue_state="OPEN",
            status_labels=(StatusLabel.NOT_NEEDED,),
        )
        dep_nn_pending = make_task(
            2184,
            subtask_id="dep-nn-pending",
            parent_number=2123,
            issue_state="OPEN",
            status_labels=(StatusLabel.NOT_NEEDED, NOT_NEEDED_REVIEW_PENDING),
        )
        child_ok = make_task(
            2183,
            subtask_id="child-ok",
            parent_number=2123,
            depends_on=("dep-closed", "dep-nn"),
            issue_state="OPEN",
            status_labels=(StatusLabel.QUEUED,),
        )
        child_pending = make_task(
            2185,
            subtask_id="child-pending",
            parent_number=2123,
            depends_on=("dep-nn-pending",),
            issue_state="OPEN",
            status_labels=(StatusLabel.QUEUED,),
        )
        assessments = _build_dependency_assessments(
            {
                2181: dep_closed,
                2182: dep_nn,
                2184: dep_nn_pending,
                2183: child_ok,
                2185: child_pending,
            }
        )
        assert has_pending_dependencies(assessments[2183]) is False
        assert has_pending_dependencies(assessments[2185]) is True


class TestGcReceiptParentGuard:
    def test_completed_worktree_under_parent_does_not_confirm_terminal_completion(
        self, tmp_path: Path, fake_forge
    ) -> None:
        from unittest.mock import Mock

        from orchestune.dispatch.config.model import DispatcherConfig
        from orchestune.dispatch.cycle.events import WorktreeCompletion
        from orchestune.dispatch.gc.rule_chain import (
            _record_completed_worktree,
            _RuleExecutionContext,
        )
        from orchestune.infra.process_utils import run_state_lock
        from orchestune.ledger.run_state import RunState
        from orchestune.task_metadata import CycleTask
        from tests.dispatch_test_support import flat_active_worktree

        active = flat_active_worktree(
            issue_number=2181,
            branch="task/issue-2181-dep-a",
            worktree_path=str(tmp_path / "wt-2181"),
            pid=42001,
            started_at=1_700_000_000.0,
            declared_footprint=(),
        )
        recorded: list[int] = []
        queries = Mock()
        queries.record_completion.side_effect = recorded.append
        config = DispatcherConfig(
            parent_issue_number=2123,
            run_state_path=tmp_path / "run_state.json",
            events_log_path=tmp_path / "events.jsonl",
            worktree_root=tmp_path / "worktrees",
            apply=True,
            forge=fake_forge,
        )
        ctx = _RuleExecutionContext(
            run_state=RunState(active_worktrees={"2181": active}),
            queries=queries,
            config=config,
        )
        task_with_parent = CycleTask.from_task(
            make_task(2181, subtask_id="dep-a", parent_number=2123)
        )
        with run_state_lock(config.run_state_path.with_suffix(".lock")):
            _record_completed_worktree(
                ctx,
                "2181",
                active,
                task_with_parent,
                WorktreeCompletion(
                    issue_number=2181,
                    worktree_path=active.core.worktree_path,
                    action="completed",
                    subtask_id="dep-a",
                ),
                may_issue_receipt=True,
            )
            assert recorded == []

            ctx.run_state.active_worktrees["2181"] = active
            _record_completed_worktree(
                ctx,
                "2181",
                active,
                task_with_parent,
                WorktreeCompletion(
                    issue_number=2181,
                    worktree_path=active.core.worktree_path,
                    action="already_merged",
                    subtask_id="dep-a",
                ),
                may_issue_receipt=True,
            )
            assert recorded == [2181]
