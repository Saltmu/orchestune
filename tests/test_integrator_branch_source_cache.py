"""Regression tests for TaskBranchSource cache, batch prefetch, and fix-branch ls-remote prefix (#2233, #2699)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from orchestune.integrator import batch_merge, git_ops
from orchestune.integrator import steps as steps_mod
from orchestune.integrator import task_branch_source as tbs
from orchestune.integrator.ci_execution import CiStageResult
from orchestune.integrator.git_ops import IntegrationMerger
from orchestune.integrator.step_preflight import CyclePreparationState
from orchestune.integrator.steps import MergeAndTestStep
from orchestune.integrator.task_branch_source import TaskBranchSource
from orchestune.integrator.tasks import DependencyIntegrationStates
from orchestune.integrator.types import (
    IntegrationContext,
    IntegrationStatus,
    IntegratorConfig,
)
from orchestune.models import PrRecord, Task
from orchestune.outcome_record import (
    OutcomeLookupResult,
    OutcomeLookupState,
    OutcomeRecord,
    ReviewSummary,
)
from orchestune.task_branch_resolution import ResolutionSource, TaskBranchResolver


def _task(
    *,
    issue_number: int = 1,
    subtask_id: str = "task-1",
    depends_on: tuple[str, ...] = (),
) -> Task:
    return Task(
        issue_number=issue_number,
        subtask_id=subtask_id,
        footprint=(),
        symbols=(),
        depends_on=depends_on,
        risk=False,
        priority="medium",
        progress_partial=False,
        status_labels=("status:done",),
        created_at="2026-01-01T00:00:00Z",
    )


def _passing_outcome(issue_number: int, head_sha: str) -> OutcomeLookupResult:
    return OutcomeLookupResult(
        state=OutcomeLookupState.FOUND,
        record=OutcomeRecord(
            result="done",
            issue=issue_number,
            pr=issue_number + 100,
            claim_id=f"claim-{issue_number}",
            completion_id=f"comp-{issue_number}",
            head_sha=head_sha,
            review=ReviewSummary(
                bot="codex",
                rounds=1,
                verdict="pass",
                reviewed_head_sha=head_sha,
            ),
        ),
    )


def _make_preflight_ctx(
    tmp_path: Path,
    forge: MagicMock,
    tasks: list[Task],
    *,
    child_review_gate: str = "required",
    dependency_states: DependencyIntegrationStates | None = None,
    open_prs: tuple[PrRecord, ...] = (),
) -> IntegrationContext:
    config = IntegratorConfig(
        parent_issue_number=100,
        repository_root=tmp_path,
        forge=forge,
        apply=True,
        child_review_gate=child_review_gate,
    )
    return IntegrationContext(
        config=config,
        repository_root=tmp_path,
        original_root=tmp_path,
        base_branch="origin/parent/issue-100",
        temp_branch="integration/temp-parent-issue-100-abc",
        active_done_tasks=tasks,
        dependency_states=dependency_states,
        task_branch_resolver=TaskBranchResolver(open_prs),
    )


def _wire_merger_for_merge_step(
    monkeypatch: pytest.MonkeyPatch,
    merged_calls: list[tuple[str, str]],
) -> None:
    monkeypatch.setattr(batch_merge, "is_ancestor_commit", lambda *_a, **_kw: False)
    monkeypatch.setattr(git_ops, "is_ancestor_commit", lambda *_a, **_kw: False)
    monkeypatch.setattr(
        steps_mod, "prepare_attempt_context", lambda _c, _m: (None, None)
    )
    monkeypatch.setattr(
        steps_mod,
        "run_git",
        lambda *_a, **_kw: MagicMock(stdout="0" * 40 + "\n"),
    )
    monkeypatch.setattr(steps_mod, "set_new_attempt_identity", lambda _c: None)
    monkeypatch.setattr(
        IntegrationMerger, "create_temp_branch", lambda *_a, **_kw: True
    )
    monkeypatch.setattr(IntegrationMerger, "ensure_git_identity", lambda _s: None)
    monkeypatch.setattr(IntegrationMerger, "ensure_full_history", lambda _s, _b: None)
    monkeypatch.setattr(IntegrationMerger, "current_head_sha", lambda _s: "0" * 40)
    monkeypatch.setattr(IntegrationMerger, "rollback_to", lambda _s, _sha: True)

    def _record_merge(
        _self: IntegrationMerger, branch: str, sha: str
    ) -> tuple[bool, str | None, str]:
        merged_calls.append((branch, sha))
        return True, "0" * 40, ""

    monkeypatch.setattr(IntegrationMerger, "_merge_task_branch", _record_merge)
    monkeypatch.setattr(
        IntegrationMerger,
        "run_ci_stages",
        lambda _s: CiStageResult(ok=True, stage="ci", message=""),
    )


class TestTaskBranchSourceCacheAndPrefetch:
    def test_task_branch_source_caches_resolved_branch_across_repeated_calls(
        self, tmp_path: Path, fake_forge, monkeypatch: pytest.MonkeyPatch
    ):
        source = TaskBranchSource(tmp_path, fake_forge, TaskBranchResolver(()))
        task, sha = _task(issue_number=10, subtask_id="task-10"), "a" * 40
        mock_fetch = MagicMock(return_value="origin/claude/issue-10-task-10")
        monkeypatch.setattr(tbs, "fetch_remote_branch", mock_fetch)
        monkeypatch.setattr(tbs, "resolve_commit_sha", lambda _r, _ref: sha)
        first = source.resolve_and_fetch(task, "origin/parent/issue-100")
        second = source.resolve_and_fetch(task, "origin/parent/issue-100")
        assert first == second and first[0] is not None and first[2] == sha
        mock_fetch.assert_called_once()
        fake_forge.branch_exists.assert_not_called()

    def test_task_branch_source_does_not_cache_indeterminate_or_fetch_failure(
        self, tmp_path: Path, fake_forge, monkeypatch: pytest.MonkeyPatch
    ):
        source = TaskBranchSource(tmp_path, fake_forge, TaskBranchResolver(()))
        task = _task(issue_number=11, subtask_id="task-11")
        fake_forge.branch_exists.side_effect = RuntimeError("api down")
        mock_fetch = MagicMock(side_effect=subprocess.CalledProcessError(1, ["git"]))
        monkeypatch.setattr(tbs, "fetch_remote_branch", mock_fetch)
        assert source.resolve_and_fetch(task, "origin/parent/issue-100")[0] is None
        assert source.resolve_and_fetch(task, "origin/parent/issue-100")[0] is None
        assert mock_fetch.call_count == 2 and fake_forge.branch_exists.call_count == 2

    def test_task_branch_source_prefetch_batches_multiple_branches_and_falls_back_on_partial_missing(
        self, tmp_path: Path, fake_forge, monkeypatch: pytest.MonkeyPatch
    ):
        source = TaskBranchSource(tmp_path, fake_forge, TaskBranchResolver(()))
        branches = ["task/issue-1-a", "task/issue-2-b"]
        mock_git = MagicMock(return_value=MagicMock(returncode=0, stdout="", stderr=""))
        mock_single = MagicMock(side_effect=lambda _r, b: f"origin/{b}")
        monkeypatch.setattr(tbs, "run_git", mock_git)
        monkeypatch.setattr(
            tbs,
            "resolve_commit_sha",
            lambda _r, ref: "1" * 40 if ref.endswith("a") else "2" * 40,
        )
        monkeypatch.setattr(tbs, "fetch_remote_branch", mock_single)
        source.prefetch_branches(branches)
        assert source.fetch_branch_tip("task/issue-1-a") == ("1" * 40, "")
        assert source.fetch_branch_tip("task/issue-2-b") == ("2" * 40, "")
        assert mock_git.call_count == 1
        mock_single.assert_not_called()

        source.clear_cache()
        mock_fb = MagicMock(return_value="origin/task/issue-1-a")
        monkeypatch.setattr(
            tbs,
            "run_git",
            MagicMock(return_value=MagicMock(returncode=128, stdout="", stderr="")),
        )
        monkeypatch.setattr(tbs, "fetch_remote_branch", mock_fb)
        monkeypatch.setattr(tbs, "resolve_commit_sha", lambda _r, _ref: "3" * 40)
        source.prefetch_branches(branches)
        assert source.fetch_branch_tip("task/issue-1-a") == ("3" * 40, "")
        mock_fb.assert_called_once()

    def test_bisect_fallback_triggers_zero_additional_network_fetches(
        self, tmp_path: Path, fake_forge, monkeypatch: pytest.MonkeyPatch
    ):
        tasks = [
            _task(issue_number=1, subtask_id="t1"),
            _task(issue_number=2, subtask_id="t2"),
        ]
        merger = IntegrationMerger(tmp_path, tmp_path, ["pytest"], forge=fake_forge)
        ci_calls = 0

        def fake_ci():
            nonlocal ci_calls
            ci_calls += 1
            return CiStageResult(
                ok=(ci_calls == 2), stage="ci", message="" if ci_calls == 2 else "fail"
            )

        mock_batch = MagicMock(
            return_value=MagicMock(returncode=0, stdout="", stderr="")
        )
        mock_single = MagicMock(side_effect=lambda _r, b: f"origin/{b}")
        monkeypatch.setattr(tbs, "run_git", mock_batch)
        monkeypatch.setattr(batch_merge, "is_ancestor_commit", lambda *_a, **_kw: False)
        monkeypatch.setattr(git_ops, "is_ancestor_commit", lambda *_a, **_kw: False)
        monkeypatch.setattr(tbs, "fetch_remote_branch", mock_single)
        monkeypatch.setattr(
            tbs,
            "resolve_commit_sha",
            lambda _r, ref: "1" * 40 if "t1" in ref else "2" * 40,
        )
        monkeypatch.setattr(merger, "ensure_git_identity", lambda: None)
        monkeypatch.setattr(merger, "ensure_full_history", lambda _b: None)
        monkeypatch.setattr(merger, "current_head_sha", lambda: "0" * 40)
        monkeypatch.setattr(merger, "rollback_to", lambda _sha: True)
        monkeypatch.setattr(
            merger, "_merge_task_branch", lambda _b, _sha: (True, "0" * 40, "")
        )
        monkeypatch.setattr(merger, "run_ci_stages", fake_ci)
        merged, failed, *_ = merger.merge_and_test_tasks(
            tasks, "origin/parent/issue-100", apply=True
        )
        assert merged == ["t1"] and failed == ["t2"] and mock_batch.call_count == 1
        mock_single.assert_not_called()

    def test_delete_attempt_fix_branches_passes_prefix_pattern_to_ls_remote(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from orchestune.integrator import semantic_claim as sc

        attempt_id = "abcdef1234567890"
        mock_run = MagicMock(return_value=MagicMock(returncode=0, stdout="", stderr=""))
        monkeypatch.setattr(sc, "_run", mock_run)
        sc.delete_attempt_fix_branches(tmp_path, attempt_id)
        mock_run.assert_called_once_with(
            tmp_path,
            [
                "ls-remote",
                "--heads",
                "origin",
                f"refs/heads/{sc.FIX_BRANCH_PREFIX}{attempt_id[:12]}-*",
            ],
        )


class TestPreflightBatchPrefetch:
    """Regression tests for #2699: batch prefetch before preflight child review gate."""

    def test_independent_tasks_fetch_once_across_preflight_and_merge_with_same_sha(
        self, tmp_path: Path, fake_forge, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tasks = [
            _task(issue_number=1, subtask_id="t1"),
            _task(issue_number=2, subtask_id="t2"),
        ]
        sha_by_issue = {1: "1" * 40, 2: "2" * 40}
        ctx = _make_preflight_ctx(tmp_path, fake_forge, tasks)
        cycle_state = CyclePreparationState()
        merged_calls: list[tuple[str, str]] = []
        _wire_merger_for_merge_step(monkeypatch, merged_calls)

        mock_batch = MagicMock(
            return_value=MagicMock(returncode=0, stdout="", stderr="")
        )
        mock_single = MagicMock(side_effect=lambda _r, b: f"origin/{b}")
        monkeypatch.setattr(tbs, "run_git", mock_batch)
        monkeypatch.setattr(tbs, "fetch_remote_branch", mock_single)
        monkeypatch.setattr(
            tbs,
            "resolve_commit_sha",
            lambda _r, ref: sha_by_issue[1] if "t1" in ref else sha_by_issue[2],
        )
        monkeypatch.setattr(
            steps_mod,
            "fetch_child_review_gate_outcome",
            lambda _f, num: _passing_outcome(num, sha_by_issue[num]),
        )

        preflight_merger = MergeAndTestStep._new_merger(ctx, cycle_state=cycle_state)
        cycle_state.branch_source = preflight_merger._branches
        assert (
            MergeAndTestStep._preflight_child_review_gate(
                ctx, preflight_merger, cycle_state=cycle_state
            )
            is None
        )
        cycle_state.preflight_checked = True
        cycle_state.attempt_checked_no_reusable = True

        report = MergeAndTestStep(cycle_state=cycle_state).execute(ctx)

        assert report["status"] == IntegrationStatus.SUCCESS
        assert mock_batch.call_count == 1
        assert mock_single.call_count == 0
        assert merged_calls == [
            ("task/issue-1-t1", sha_by_issue[1]),
            ("task/issue-2-t2", sha_by_issue[2]),
        ]
        assert ctx.merged_task_proofs[1].source_sha == sha_by_issue[1]
        assert ctx.merged_task_proofs[2].source_sha == sha_by_issue[2]

    def test_dependency_blocked_task_excluded_from_preflight_batch_fetch(
        self, tmp_path: Path, fake_forge, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tasks = [
            _task(issue_number=1, subtask_id="t1"),
            _task(issue_number=2, subtask_id="t2"),
            _task(issue_number=3, subtask_id="t3", depends_on=("dep-open",)),
        ]
        dep_states = DependencyIntegrationStates(
            integrated=frozenset(),
            not_integrated={"dep-open": "status:in-progress"},
        )
        ctx = _make_preflight_ctx(
            tmp_path, fake_forge, tasks, dependency_states=dep_states
        )
        sha_by_issue = {1: "1" * 40, 2: "2" * 40}
        mock_batch = MagicMock(
            return_value=MagicMock(returncode=0, stdout="", stderr="")
        )
        mock_single = MagicMock(side_effect=lambda _r, b: f"origin/{b}")
        monkeypatch.setattr(tbs, "run_git", mock_batch)
        monkeypatch.setattr(tbs, "fetch_remote_branch", mock_single)
        monkeypatch.setattr(
            tbs,
            "resolve_commit_sha",
            lambda _r, ref: sha_by_issue[1] if "t1" in ref else sha_by_issue[2],
        )
        monkeypatch.setattr(
            steps_mod,
            "fetch_child_review_gate_outcome",
            lambda _f, num: _passing_outcome(num, sha_by_issue[num]),
        )

        merger = MergeAndTestStep._new_merger(ctx)
        gate_inputs, gate_failures = MergeAndTestStep._collect_preflight_gate_entries(
            ctx, merger
        )

        assert [entry.subtask_id for entry in gate_inputs] == ["t1", "t2"]
        assert gate_failures == []
        assert mock_batch.call_count == 1
        fetch_cmd = mock_batch.call_args.args[0]
        assert any("task/issue-1-t1" in arg for arg in fetch_cmd)
        assert any("task/issue-2-t2" in arg for arg in fetch_cmd)
        assert not any("task/issue-3-t3" in arg for arg in fetch_cmd)
        assert mock_single.call_count == 0

    def test_single_task_skips_batch_prefetch_and_fetches_individually_once(
        self, tmp_path: Path, fake_forge, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tasks = [_task(issue_number=1, subtask_id="t1")]
        sha1 = "1" * 40
        ctx = _make_preflight_ctx(tmp_path, fake_forge, tasks)
        merged_calls: list[tuple[str, str]] = []
        _wire_merger_for_merge_step(monkeypatch, merged_calls)

        mock_batch = MagicMock()
        mock_single = MagicMock(return_value="origin/task/issue-1-t1")
        monkeypatch.setattr(tbs, "run_git", mock_batch)
        monkeypatch.setattr(tbs, "fetch_remote_branch", mock_single)
        monkeypatch.setattr(tbs, "resolve_commit_sha", lambda _r, _ref: sha1)
        monkeypatch.setattr(
            steps_mod,
            "fetch_child_review_gate_outcome",
            lambda _f, num: _passing_outcome(num, sha1),
        )

        report = MergeAndTestStep().execute(ctx)

        assert report["status"] == IntegrationStatus.SUCCESS
        assert mock_batch.call_count == 0
        assert mock_single.call_count == 1
        assert merged_calls == [("task/issue-1-t1", sha1)]

    def test_gate_off_skips_preflight_and_batches_once_during_merge(
        self, tmp_path: Path, fake_forge, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tasks = [
            _task(issue_number=1, subtask_id="t1"),
            _task(issue_number=2, subtask_id="t2"),
        ]
        ctx = _make_preflight_ctx(tmp_path, fake_forge, tasks, child_review_gate="off")
        merged_calls: list[tuple[str, str]] = []
        _wire_merger_for_merge_step(monkeypatch, merged_calls)

        mock_batch = MagicMock(
            return_value=MagicMock(returncode=0, stdout="", stderr="")
        )
        mock_single = MagicMock(side_effect=lambda _r, b: f"origin/{b}")
        mock_outcome = MagicMock()
        monkeypatch.setattr(tbs, "run_git", mock_batch)
        monkeypatch.setattr(tbs, "fetch_remote_branch", mock_single)
        monkeypatch.setattr(
            tbs,
            "resolve_commit_sha",
            lambda _r, ref: "1" * 40 if "t1" in ref else "2" * 40,
        )
        monkeypatch.setattr(steps_mod, "fetch_child_review_gate_outcome", mock_outcome)

        merger = MergeAndTestStep._new_merger(ctx)
        assert MergeAndTestStep._preflight_child_review_gate(ctx, merger) is None
        assert mock_batch.call_count == 0
        assert mock_single.call_count == 0

        report = MergeAndTestStep().execute(ctx)

        assert report["status"] == IntegrationStatus.SUCCESS
        assert mock_outcome.call_count == 0
        assert mock_batch.call_count == 1
        assert mock_single.call_count == 0
        assert merged_calls == [
            ("task/issue-1-t1", "1" * 40),
            ("task/issue-2-t2", "2" * 40),
        ]

    def test_missing_ref_falls_back_to_individual_fetch_and_fix_branch_resolution(
        self, tmp_path: Path, fake_forge, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tasks = [
            _task(issue_number=1, subtask_id="t1"),
            _task(issue_number=2, subtask_id="t2"),
        ]
        fix_pr = PrRecord(
            number=202,
            head_ref="fix/issue-2-t2",
            base_ref="parent/issue-100",
            state="OPEN",
            title="Fix #2",
            body="Closes #2",
            changed_files=(),
            is_cross_repository=False,
        )
        ctx = _make_preflight_ctx(tmp_path, fake_forge, tasks, open_prs=(fix_pr,))
        merged_calls: list[tuple[str, str]] = []
        _wire_merger_for_merge_step(monkeypatch, merged_calls)
        fake_forge.branch_exists.side_effect = (
            lambda branch: branch != "task/issue-2-t2"
        )

        mock_batch = MagicMock(
            return_value=MagicMock(returncode=128, stdout="", stderr="missing ref")
        )
        fetched_branches: list[str] = []

        def fake_single(_root: Path, branch: str) -> str:
            fetched_branches.append(branch)
            if branch == "task/issue-2-t2":
                raise subprocess.CalledProcessError(128, ["git", "fetch"])
            return f"origin/{branch}"

        mock_single = MagicMock(side_effect=fake_single)
        sha_map = {
            "origin/task/issue-1-t1": "1" * 40,
            "origin/fix/issue-2-t2": "2" * 40,
        }
        monkeypatch.setattr(tbs, "run_git", mock_batch)
        monkeypatch.setattr(tbs, "fetch_remote_branch", mock_single)
        monkeypatch.setattr(tbs, "resolve_commit_sha", lambda _r, ref: sha_map[ref])
        monkeypatch.setattr(
            steps_mod,
            "fetch_child_review_gate_outcome",
            lambda _f, num: _passing_outcome(num, "1" * 40 if num == 1 else "2" * 40),
        )

        cycle_state = CyclePreparationState()
        preflight_merger = MergeAndTestStep._new_merger(ctx, cycle_state=cycle_state)
        cycle_state.branch_source = preflight_merger._branches
        assert (
            MergeAndTestStep._preflight_child_review_gate(
                ctx, preflight_merger, cycle_state=cycle_state
            )
            is None
        )
        assert mock_batch.call_count == 1
        assert mock_single.call_count == 3
        cycle_state.preflight_checked = True
        cycle_state.attempt_checked_no_reusable = True

        report = MergeAndTestStep(cycle_state=cycle_state).execute(ctx)

        assert report["status"] == IntegrationStatus.SUCCESS
        assert mock_batch.call_count == 1
        assert mock_single.call_count == 3
        assert fetched_branches == [
            "task/issue-1-t1",
            "task/issue-2-t2",
            "fix/issue-2-t2",
        ]
        assert merged_calls == [
            ("task/issue-1-t1", "1" * 40),
            ("fix/issue-2-t2", "2" * 40),
        ]
        assert ctx.merged_task_proofs[2].source is ResolutionSource.PR_FALLBACK
        assert ctx.merged_task_proofs[2].branch_name == "fix/issue-2-t2"
        assert ctx.merged_task_proofs[2].source_sha == "2" * 40

    def test_dependency_reducing_prefetchable_to_one_skips_batch_fetch(
        self, tmp_path: Path, fake_forge, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tasks = [
            _task(issue_number=1, subtask_id="t1"),
            _task(issue_number=2, subtask_id="t2", depends_on=("t1",)),
        ]
        sha_by_issue = {1: "1" * 40, 2: "2" * 40}
        ctx = _make_preflight_ctx(tmp_path, fake_forge, tasks)
        mock_batch = MagicMock()
        mock_single = MagicMock(side_effect=lambda _r, b: f"origin/{b}")
        monkeypatch.setattr(tbs, "run_git", mock_batch)
        monkeypatch.setattr(tbs, "fetch_remote_branch", mock_single)
        monkeypatch.setattr(
            tbs,
            "resolve_commit_sha",
            lambda _r, ref: sha_by_issue[1] if "t1" in ref else sha_by_issue[2],
        )
        monkeypatch.setattr(
            steps_mod,
            "fetch_child_review_gate_outcome",
            lambda _f, num: _passing_outcome(num, sha_by_issue[num]),
        )

        merger = MergeAndTestStep._new_merger(ctx)
        gate_inputs, gate_failures = MergeAndTestStep._collect_preflight_gate_entries(
            ctx, merger
        )

        assert [entry.subtask_id for entry in gate_inputs] == ["t1", "t2"]
        assert gate_failures == []
        assert mock_batch.call_count == 0
        assert mock_single.call_count == 2
