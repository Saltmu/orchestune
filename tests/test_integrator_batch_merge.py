"""Tests for optimistic batch merge and binary search fallback in Integrator (#2116)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from orchestune.integrator import batch_merge, git_ops
from orchestune.integrator.ci_execution import CiStageResult
from orchestune.integrator.execution import IntegrationExecutionAbort
from orchestune.integrator.git_ops import IntegrationMerger, MergeProgress
from orchestune.integrator.tasks import DependencyIntegrationStates
from orchestune.models import Task
from orchestune.task_branch_resolution import (
    CanonicalBranchState,
    ResolutionSource,
    TaskBranchResolution,
)

pytestmark = pytest.mark.integration


def _make_task(
    issue_number: int,
    subtask_id: str,
    depends_on: tuple[str, ...] = (),
) -> Task:
    return Task(
        issue_number=issue_number,
        subtask_id=subtask_id,
        footprint=(),
        symbols=(),
        risk=False,
        priority="medium",
        progress_partial=False,
        status_labels=(),
        created_at="",
        depends_on=depends_on,
    )


def _make_resolution(issue_number: int, branch_name: str) -> TaskBranchResolution:
    return TaskBranchResolution(
        issue_number=issue_number,
        canonical_branch=branch_name,
        branch_name=branch_name,
        source=ResolutionSource.CANONICAL,
        canonical_state=CanonicalBranchState.PRESENT,
        pr=None,
    )


class TestIntegratorBatchMerge:
    def test_batch_merge_three_tasks_single_ci(
        self, tmp_path: Path, fake_forge: MagicMock
    ):
        """When 3 tasks are ready and CI passes, CI runs exactly ONCE and all 3 merge."""
        merger = IntegrationMerger(
            Path(tmp_path), Path(tmp_path), ["true"], forge=fake_forge
        )
        t1 = _make_task(1, "t1")
        t2 = _make_task(2, "t2")
        t3 = _make_task(3, "t3")

        resolutions = {
            1: (_make_resolution(1, "task/issue-1-t1"), False, "1" * 40, ""),
            2: (_make_resolution(2, "task/issue-2-t2"), False, "2" * 40, ""),
            3: (_make_resolution(3, "task/issue-3-t3"), False, "3" * 40, ""),
        }

        with (
            patch.object(
                merger,
                "_resolve_and_fetch_task_branch",
                side_effect=lambda task, base: resolutions[task.issue_number],
            ),
            patch.object(
                merger,
                "_merge_task_branch",
                side_effect=[
                    (True, "head0", ""),
                    (True, "head1", ""),
                    (True, "head2", ""),
                ],
            ),
            patch.object(
                merger,
                "run_ci_stages",
                return_value=CiStageResult(
                    ok=True, stage="ci_command", message="all pass"
                ),
            ) as mock_ci,
            patch.object(merger, "current_head_sha", return_value="head0"),
            patch.object(
                batch_merge,
                "is_ancestor_commit",
                return_value=False,
            ),
        ):
            progress = MergeProgress()
            merger._merge_task_list([t1, t2, t3], "main", apply=True, progress=progress)

        assert mock_ci.call_count == 1
        assert progress.merged == ["t1", "t2", "t3"]
        assert progress.failed == []
        assert progress.blocked == []
        assert set(merger.merged_task_proofs.keys()) == {1, 2, 3}

    def test_batch_merge_ci_failure_fallback_isolates_culprit(
        self, tmp_path: Path, fake_forge: MagicMock
    ):
        """When batch CI fails, it rolls back and falls back to isolate the failing task."""
        merger = IntegrationMerger(
            Path(tmp_path), Path(tmp_path), ["true"], forge=fake_forge
        )
        t1 = _make_task(1, "t1")
        t2 = _make_task(2, "t2")
        t3 = _make_task(3, "t3")

        resolutions = {
            1: (_make_resolution(1, "task/issue-1-t1"), False, "1" * 40, ""),
            2: (_make_resolution(2, "task/issue-2-t2"), False, "2" * 40, ""),
            3: (_make_resolution(3, "task/issue-3-t3"), False, "3" * 40, ""),
        }

        # Track CI calls:
        # First call: batch [t1, t2, t3] -> FAILS
        # Fallback bisect:
        #   left [t1] -> PASSES
        #   right [t2, t3] batch or individual:
        #     if bisect right: [t2] -> FAILS, [t3] -> PASSES
        ci_results = [
            CiStageResult(
                ok=False, stage="ci_command", message="batch failure"
            ),  # batch [1,2,3]
            CiStageResult(ok=True, stage="ci_command", message="t1 pass"),  # t1
            CiStageResult(
                ok=False, stage="ci_command", message="t2 failure"
            ),  # t2 (or [t2, t3])
            CiStageResult(
                ok=False, stage="ci_command", message="t2 failure"
            ),  # t2 alone if [t2,t3] ran
            CiStageResult(ok=True, stage="ci_command", message="t3 pass"),  # t3
        ]

        def ci_side_effect():
            if ci_results:
                return ci_results.pop(0)
            return CiStageResult(ok=True, stage="ci_command", message="pass")

        rollbacks = []

        def mock_rollback(sha):
            rollbacks.append(sha)
            return True

        with (
            patch.object(
                merger,
                "_resolve_and_fetch_task_branch",
                side_effect=lambda task, base: resolutions[task.issue_number],
            ),
            patch.object(
                merger,
                "_merge_task_branch",
                return_value=(True, "head_merged", ""),
            ),
            patch.object(
                merger,
                "run_ci_stages",
                side_effect=ci_side_effect,
            ),
            patch.object(merger, "current_head_sha", return_value="head0"),
            patch.object(merger, "rollback_to", side_effect=mock_rollback),
            patch.object(
                batch_merge,
                "is_ancestor_commit",
                return_value=False,
            ),
            patch.object(merger, "_failure_write", return_value=MagicMock()),
            patch.object(
                git_ops,
                "handle_merge_failure",
                return_value=None,
            ),
        ):
            progress = MergeProgress()
            merger._merge_task_list([t1, t2, t3], "main", apply=True, progress=progress)

        assert progress.merged == ["t1", "t3"]
        assert progress.failed == ["t2"]
        assert "t2" in progress.failed_reasons
        assert "head0" in rollbacks

    def test_batch_merge_conflict_isolation(
        self, tmp_path: Path, fake_forge: MagicMock
    ):
        """When one task conflicts during batch staging, it is isolated and the remaining batch merges."""
        merger = IntegrationMerger(
            Path(tmp_path), Path(tmp_path), ["true"], forge=fake_forge
        )
        t1 = _make_task(1, "t1")
        t2 = _make_task(2, "t2")
        t3 = _make_task(3, "t3")

        resolutions = {
            1: (_make_resolution(1, "task/issue-1-t1"), False, "1" * 40, ""),
            2: (_make_resolution(2, "task/issue-2-t2"), False, "2" * 40, ""),
            3: (_make_resolution(3, "task/issue-3-t3"), False, "3" * 40, ""),
        }

        def merge_branch_side_effect(branch_name, source_sha):
            if "t2" in branch_name:
                return False, "head1", "Merge conflict"
            return True, "head_ok", ""

        aborts = []

        with (
            patch.object(
                merger,
                "_resolve_and_fetch_task_branch",
                side_effect=lambda task, base: resolutions[task.issue_number],
            ),
            patch.object(
                merger,
                "_merge_task_branch",
                side_effect=merge_branch_side_effect,
            ),
            patch.object(
                merger,
                "run_ci_stages",
                return_value=CiStageResult(
                    ok=True, stage="ci_command", message="t1 and t3 pass"
                ),
            ) as mock_ci,
            patch.object(merger, "current_head_sha", return_value="head0"),
            patch.object(merger, "abort_merge", side_effect=lambda: aborts.append(1)),
            patch.object(
                batch_merge,
                "is_ancestor_commit",
                return_value=False,
            ),
            patch.object(merger, "_failure_write", return_value=MagicMock()),
            patch.object(
                git_ops,
                "handle_merge_failure",
                return_value=None,
            ),
        ):
            progress = MergeProgress()
            merger._merge_task_list([t1, t2, t3], "main", apply=True, progress=progress)

        # CI runs once for the remaining clean batch (t1 + t3)
        assert mock_ci.call_count == 1
        assert progress.merged == ["t1", "t3"]
        assert progress.failed == ["t2"]
        assert "Merge conflict" in progress.failed_reasons["t2"]

    def test_batch_merge_single_task_compatibility(
        self, tmp_path: Path, fake_forge: MagicMock
    ):
        """A single task list preserves the exact single-task behavior."""
        merger = IntegrationMerger(
            Path(tmp_path), Path(tmp_path), ["true"], forge=fake_forge
        )
        t1 = _make_task(1, "t1")

        with patch.object(merger, "_merge_one_task") as mock_single:
            progress = MergeProgress()
            merger._merge_task_list([t1], "main", apply=True, progress=progress)
            assert mock_single.call_count == 1

    def test_batch_merge_timeout_abort_preserves_abort_contract(
        self, tmp_path: Path, fake_forge: MagicMock
    ):
        """When batch CI times out, IntegrationExecutionAbort is raised and state rolled back."""
        merger = IntegrationMerger(
            Path(tmp_path), Path(tmp_path), ["true"], forge=fake_forge
        )
        t1 = _make_task(1, "t1")
        t2 = _make_task(2, "t2")

        resolutions = {
            1: (_make_resolution(1, "task/issue-1-t1"), False, "1" * 40, ""),
            2: (_make_resolution(2, "task/issue-2-t2"), False, "2" * 40, ""),
        }

        timeout_result = CiStageResult(
            ok=False,
            stage="ci_command",
            message="timed out",
            deadline_exceeded=True,
        )

        with (
            patch.object(
                merger,
                "_resolve_and_fetch_task_branch",
                side_effect=lambda task, base: resolutions[task.issue_number],
            ),
            patch.object(
                merger,
                "_merge_task_branch",
                return_value=(True, "head_merged", ""),
            ),
            patch.object(
                merger,
                "run_ci_stages",
                return_value=timeout_result,
            ),
            patch.object(merger, "current_head_sha", return_value="head0"),
            patch.object(merger, "rollback_to", return_value=True),
            patch.object(merger, "_rollback_and_confirm", return_value=(True, "")),
            patch.object(
                batch_merge,
                "is_ancestor_commit",
                return_value=False,
            ),
        ):
            progress = MergeProgress()
            with pytest.raises(IntegrationExecutionAbort):
                merger._merge_task_list([t1, t2], "main", apply=True, progress=progress)

    def test_batch_merge_dependent_task_blocked_when_dependency_fails(
        self, tmp_path: Path, fake_forge: MagicMock
    ):
        """When upstream dependency fails in fallback, downstream task is marked blocked."""
        merger = IntegrationMerger(
            Path(tmp_path), Path(tmp_path), ["true"], forge=fake_forge
        )
        t1 = _make_task(1, "t1")
        t2 = _make_task(2, "t2", depends_on=("t1",))

        resolutions = {
            1: (_make_resolution(1, "task/issue-1-t1"), False, "1" * 40, ""),
            2: (_make_resolution(2, "task/issue-2-t2"), False, "2" * 40, ""),
        }

        # Batch fails CI -> fallback:
        # t1 fails CI -> t1 failed -> t2 has blocked dependency t1 -> t2 blocked!
        ci_results = [
            CiStageResult(ok=False, stage="ci_command", message="batch fail"),
            CiStageResult(ok=False, stage="ci_command", message="t1 fail"),
        ]

        with (
            patch.object(
                merger,
                "_resolve_and_fetch_task_branch",
                side_effect=lambda task, base: resolutions[task.issue_number],
            ),
            patch.object(
                merger,
                "_merge_task_branch",
                return_value=(True, "head_merged", ""),
            ),
            patch.object(
                merger,
                "run_ci_stages",
                side_effect=lambda: ci_results.pop(0)
                if ci_results
                else CiStageResult(ok=True, stage="ci_command", message="ok"),
            ),
            patch.object(merger, "current_head_sha", return_value="head0"),
            patch.object(merger, "rollback_to", return_value=True),
            patch.object(
                batch_merge,
                "is_ancestor_commit",
                return_value=False,
            ),
            patch.object(merger, "_failure_write", return_value=MagicMock()),
            patch.object(
                git_ops,
                "handle_merge_failure",
                return_value=None,
            ),
        ):
            progress = MergeProgress()
            states = DependencyIntegrationStates(
                integrated=frozenset(),
                not_integrated={"t1": "status:in-progress"},
            )
            merger._merge_task_list(
                [t1, t2],
                "main",
                apply=True,
                progress=progress,
                dependency_states=states,
            )

        assert progress.failed == ["t1"]
        assert progress.blocked == ["t2"]
        assert progress.merged == []

    def test_batch_merge_dependency_chain_runs_single_ci(
        self, tmp_path: Path, fake_forge: MagicMock
    ):
        """A -> B -> C dependency chain in the same cycle merges in 1 batch with 1 CI run."""
        merger = IntegrationMerger(
            Path(tmp_path), Path(tmp_path), ["true"], forge=fake_forge
        )
        t1 = _make_task(1, "t1")
        t2 = _make_task(2, "t2", depends_on=("t1",))
        t3 = _make_task(3, "t3", depends_on=("t2",))

        resolutions = {
            1: (_make_resolution(1, "task/issue-1-t1"), False, "1" * 40, ""),
            2: (_make_resolution(2, "task/issue-2-t2"), False, "2" * 40, ""),
            3: (_make_resolution(3, "task/issue-3-t3"), False, "3" * 40, ""),
        }

        with (
            patch.object(
                merger,
                "_resolve_and_fetch_task_branch",
                side_effect=lambda task, base: resolutions[task.issue_number],
            ),
            patch.object(
                merger,
                "_merge_task_branch",
                side_effect=[
                    (True, "head0", ""),
                    (True, "head1", ""),
                    (True, "head2", ""),
                ],
            ),
            patch.object(
                merger,
                "run_ci_stages",
                return_value=CiStageResult(
                    ok=True, stage="ci_command", message="chain pass"
                ),
            ) as mock_ci,
            patch.object(merger, "current_head_sha", return_value="head0"),
            patch.object(batch_merge, "is_ancestor_commit", return_value=False),
        ):
            progress = MergeProgress()
            states = DependencyIntegrationStates(
                integrated=frozenset(),
                not_integrated={"t1": "status:done", "t2": "status:done"},
            )
            merger._merge_task_list(
                [t1, t2, t3],
                "main",
                apply=True,
                progress=progress,
                dependency_states=states,
            )

        assert mock_ci.call_count == 1
        assert progress.merged == ["t1", "t2", "t3"]
        assert progress.failed == []
        assert progress.blocked == []

    def test_batch_merge_dependency_chain_ci_failure_falls_back_safely(
        self, tmp_path: Path, fake_forge: MagicMock
    ):
        """When batch CI fails on t1 -> t2 -> t3, bisect isolates t2, merges t1, and blocks t3."""
        merger = IntegrationMerger(
            Path(tmp_path), Path(tmp_path), ["true"], forge=fake_forge
        )
        t1 = _make_task(1, "t1")
        t2 = _make_task(2, "t2", depends_on=("t1",))
        t3 = _make_task(3, "t3", depends_on=("t2",))

        resolutions = {
            1: (_make_resolution(1, "task/issue-1-t1"), False, "1" * 40, ""),
            2: (_make_resolution(2, "task/issue-2-t2"), False, "2" * 40, ""),
            3: (_make_resolution(3, "task/issue-3-t3"), False, "3" * 40, ""),
        }
        # Batch [t1, t2, t3] fails -> bisect left=[t1] passes, right=[t2, t3] fails ->
        # bisect left=[t2] fails -> right=[t3] blocked without CI.
        ci_results = [
            CiStageResult(ok=False, stage="ci_command", message="batch fail"),
            CiStageResult(ok=True, stage="ci_command", message="t1 pass"),
            CiStageResult(ok=False, stage="ci_command", message="right fail"),
            CiStageResult(ok=False, stage="ci_command", message="t2 fail"),
        ]
        rollbacks: list[str] = []

        def record_rollback(sha: str) -> bool:
            rollbacks.append(sha)
            return True

        with (
            patch.object(
                merger,
                "_resolve_and_fetch_task_branch",
                side_effect=lambda task, base: resolutions[task.issue_number],
            ),
            patch.object(
                merger,
                "_merge_task_branch",
                return_value=(True, "head_merged", ""),
            ),
            patch.object(
                merger,
                "run_ci_stages",
                side_effect=lambda: ci_results.pop(0),
            ),
            patch.object(merger, "current_head_sha", return_value="head0"),
            patch.object(
                merger,
                "rollback_to",
                side_effect=record_rollback,
            ),
            patch.object(batch_merge, "is_ancestor_commit", return_value=False),
            patch.object(merger, "_failure_write", return_value=MagicMock()),
            patch.object(git_ops, "handle_merge_failure", return_value=None),
        ):
            progress = MergeProgress()
            states = DependencyIntegrationStates(
                integrated=frozenset(),
                not_integrated={"t1": "status:done", "t2": "status:done"},
            )
            merger._merge_task_list(
                [t1, t2, t3],
                "main",
                apply=True,
                progress=progress,
                dependency_states=states,
            )

        assert progress.merged == ["t1"]
        assert progress.failed == ["t2"]
        assert progress.blocked == ["t3"]
        assert "head0" in rollbacks

    def test_batch_merge_dependency_conflict_defers_downstream_instead_of_blocking(
        self, tmp_path: Path, fake_forge: MagicMock
    ):
        """When upstream t1 conflicts with t0, downstream t2 is deferred with t1 rather than blocked."""
        merger = IntegrationMerger(
            Path(tmp_path), Path(tmp_path), ["true"], forge=fake_forge
        )
        t0 = _make_task(10, "t0")
        t1 = _make_task(1, "t1")
        t2 = _make_task(2, "t2", depends_on=("t1",))

        resolutions = {
            10: (_make_resolution(10, "task/issue-10-t0"), False, "a" * 40, ""),
            1: (_make_resolution(1, "task/issue-1-t1"), False, "1" * 40, ""),
            2: (_make_resolution(2, "task/issue-2-t2"), False, "2" * 40, ""),
        }
        t1_attempts = 0

        def merge_branch(branch_name: str, source_sha: str):
            nonlocal t1_attempts
            if "t1" in branch_name:
                t1_attempts += 1
                if t1_attempts == 1:
                    return False, "head1", "Merge conflict with t0"
            return True, "head_ok", ""

        with (
            patch.object(
                merger,
                "_resolve_and_fetch_task_branch",
                side_effect=lambda task, base: resolutions[task.issue_number],
            ),
            patch.object(merger, "_merge_task_branch", side_effect=merge_branch),
            patch.object(
                merger,
                "run_ci_stages",
                return_value=CiStageResult(ok=True, stage="ci_command", message="pass"),
            ),
            patch.object(merger, "current_head_sha", return_value="head0"),
            patch.object(batch_merge, "is_ancestor_commit", return_value=False),
        ):
            progress = MergeProgress()
            states = DependencyIntegrationStates(
                integrated=frozenset(),
                not_integrated={"t1": "status:done"},
            )
            merger._merge_task_list(
                [t0, t1, t2],
                "main",
                apply=True,
                progress=progress,
                dependency_states=states,
            )

        assert progress.merged == ["t0", "t1", "t2"]
        assert progress.blocked == []
        assert progress.failed == []

    def test_batch_merge_all_already_merged_skips_begin_attempt(
        self, tmp_path: Path, fake_forge: MagicMock
    ):
        """When all tasks are already_merged (no-op), begin_attempt is never called."""
        merger = IntegrationMerger(
            Path(tmp_path), Path(tmp_path), ["true"], forge=fake_forge
        )
        merger.execution = MagicMock()
        t1 = _make_task(1, "t1")
        t2 = _make_task(2, "t2")
        resolutions = {
            1: (_make_resolution(1, "task/issue-1-t1"), True, "1" * 40, ""),
            2: (_make_resolution(2, "task/issue-2-t2"), True, "2" * 40, ""),
        }

        with (
            patch.object(
                merger,
                "_resolve_and_fetch_task_branch",
                side_effect=lambda task, base: resolutions[task.issue_number],
            ),
            patch.object(merger, "current_head_sha", return_value="head0"),
        ):
            progress = MergeProgress()
            merger._merge_task_list([t1, t2], "main", apply=True, progress=progress)

        assert progress.merged == ["t1", "t2"]
        merger.execution.begin_attempt.assert_not_called()

    def test_batch_merge_single_staged_task_calls_begin_attempt_once(
        self, tmp_path: Path, fake_forge: MagicMock
    ):
        """When only 1 of 2 tasks needs merging, begin_attempt is called exactly once."""
        merger = IntegrationMerger(
            Path(tmp_path), Path(tmp_path), ["true"], forge=fake_forge
        )
        merger.execution = MagicMock()
        t1 = _make_task(1, "t1")
        t2 = _make_task(2, "t2")
        resolutions = {
            1: (_make_resolution(1, "task/issue-1-t1"), True, "1" * 40, ""),
            2: (_make_resolution(2, "task/issue-2-t2"), False, "2" * 40, ""),
        }

        with (
            patch.object(
                merger,
                "_resolve_and_fetch_task_branch",
                side_effect=lambda task, base: resolutions[task.issue_number],
            ),
            patch.object(
                merger, "_merge_task_branch", return_value=(True, "head0", "")
            ),
            patch.object(
                merger,
                "run_ci_stages",
                return_value=CiStageResult(ok=True, stage="ci_command", message="ok"),
            ),
            patch.object(merger, "current_head_sha", return_value="head0"),
            patch.object(batch_merge, "is_ancestor_commit", return_value=False),
        ):
            progress = MergeProgress()
            merger._merge_task_list([t1, t2], "main", apply=True, progress=progress)

        assert progress.merged == ["t1", "t2"]
        assert merger.execution.begin_attempt.call_count == 1
