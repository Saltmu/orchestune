"""Regression tests for TaskBranchSource cache, batch prefetch, and fix-branch ls-remote prefix (#2233)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from orchestune.integrator.git_ops import IntegrationMerger
from orchestune.integrator.task_branch_source import TaskBranchSource
from orchestune.models import Task
from orchestune.task_branch_resolution import TaskBranchResolver


def _task(*, issue_number: int = 1, subtask_id: str = "task-1") -> Task:
    return Task(
        issue_number=issue_number,
        subtask_id=subtask_id,
        footprint=(),
        symbols=(),
        risk=False,
        priority="medium",
        progress_partial=False,
        status_labels=("status:done",),
        created_at="2026-01-01T00:00:00Z",
    )


class TestTaskBranchSourceCacheAndPrefetch:
    def test_task_branch_source_caches_resolved_branch_across_repeated_calls(
        self, tmp_path: Path, fake_forge, monkeypatch: pytest.MonkeyPatch
    ):
        from orchestune.integrator import task_branch_source as tbs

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
        from orchestune.integrator import task_branch_source as tbs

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
        from orchestune.integrator import task_branch_source as tbs

        source = TaskBranchSource(tmp_path, fake_forge, TaskBranchResolver(()))
        branches = ["task/issue-1-a", "task/issue-2-b"]
        mock_git = MagicMock(return_value=MagicMock(returncode=0, stdout="", stderr=""))
        mock_single = MagicMock()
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
        from orchestune.integrator import batch_merge, git_ops
        from orchestune.integrator import task_branch_source as tbs
        from orchestune.integrator.ci_execution import CiStageResult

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
        mock_single = MagicMock()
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
