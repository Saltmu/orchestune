"""Unit tests for orchestune.dispatch.io_ports and Fake test helpers."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from dispatch_io_ports_support import FakeGcRuntimePorts, FakeGitBranchPort

from orchestune.dispatch import io_ports
from orchestune.dispatch.gc.git import WorktreeRemovalResult
from orchestune.dispatch.io_ports import (
    DefaultGcRuntimePorts,
    DefaultGitBranchPort,
    GcRuntimePorts,
    GitBranchPort,
)
from orchestune.ledger.run_state import RunState


def test_default_and_fake_ports_satisfy_protocols() -> None:
    assert isinstance(DefaultGcRuntimePorts(), GcRuntimePorts)
    assert isinstance(FakeGcRuntimePorts(), GcRuntimePorts)
    assert isinstance(DefaultGitBranchPort(), GitBranchPort)
    assert isinstance(FakeGitBranchPort(), GitBranchPort)


def test_default_gc_runtime_ports_delegates_with_exact_arguments() -> None:
    ports = DefaultGcRuntimePorts()
    state = RunState()
    removal_result = WorktreeRemovalResult(success=True, removed=True)

    with (
        patch.object(
            io_ports,
            "worktree_has_uncommitted_changes",
            return_value=True,
        ) as mock_uncommitted,
        patch.object(
            io_ports,
            "worktree_has_new_commits",
            return_value=None,
        ) as mock_new_commits,
        patch.object(
            io_ports,
            "remove_worktree",
            return_value=removal_result,
        ) as mock_remove,
        patch.object(
            io_ports,
            "backup_wip_commit",
            return_value="dirty error",
        ) as mock_backup,
        patch.object(
            io_ports,
            "is_process_alive",
            return_value=True,
        ) as mock_alive,
        patch.object(
            io_ports,
            "save_run_state",
        ) as mock_save,
    ):
        assert ports.worktree_has_uncommitted_changes("wt/1") is True
        mock_uncommitted.assert_called_once_with("wt/1")

        assert ports.worktree_has_new_commits("wt/1", "main") is None
        mock_new_commits.assert_called_once_with("wt/1", "main")

        res = ports.remove_worktree(
            "wt/1",
            active=None,
            expected_branch="task/issue-1",
            expected_claim_id="claim-1",
            repo_root="/repo",
            reason="done",
        )
        assert res is removal_result
        mock_remove.assert_called_once_with(
            "wt/1",
            active=None,
            expected_branch="task/issue-1",
            expected_claim_id="claim-1",
            repo_root="/repo",
            reason="done",
        )

        assert ports.backup_wip_commit("wt/1", "WIP: save") == "dirty error"
        mock_backup.assert_called_once_with("wt/1", "WIP: save")

        assert ports.is_process_alive(1234) is True
        mock_alive.assert_called_once_with(1234)

        ports.save_run_state(
            state,
            Path("state.json"),
            now=100.0,
            launch_window_seconds=10.0,
            completed_retention_seconds=20.0,
            open_prs=(),
            max_completed_worktrees=5,
        )
        mock_save.assert_called_once_with(
            state,
            Path("state.json"),
            now=100.0,
            launch_window_seconds=10.0,
            completed_retention_seconds=20.0,
            open_prs=(),
            max_completed_worktrees=5,
        )


def test_default_git_branch_port_delegates_with_exact_arguments() -> None:
    port = DefaultGitBranchPort()

    with (
        patch.object(
            io_ports,
            "list_remote_branches",
            return_value=["origin/main", "origin/feat"],
        ) as mock_list,
        patch.object(
            io_ports,
            "ensure_parent_branch",
        ) as mock_ensure,
        patch.object(
            io_ports,
            "branch_changed_files",
            return_value=["a.py"],
        ) as mock_changed,
    ):
        assert port.list_remote_branches() == ["origin/main", "origin/feat"]
        mock_list.assert_called_once_with()

        port.ensure_parent_branch(2267, cwd="/repo")
        mock_ensure.assert_called_once_with(2267, cwd="/repo")

        assert port.branch_changed_files("origin/feat", base="origin/main") == ["a.py"]
        mock_changed.assert_called_once_with("origin/feat", base="origin/main")


def test_fake_gc_runtime_ports_behavior() -> None:
    fake = FakeGcRuntimePorts(
        uncommitted_changes={"wt/1": True},
        new_commits={("wt/1", "main"): True, ("wt/2", "main"): None},
        alive_pids={42},
        backup_errors={"wt/err": "commit failed"},
        removal_results={
            "wt/rejected": WorktreeRemovalResult(
                success=False, removed=False, rejection_reason="branch_mismatch"
            )
        },
    )

    assert fake.worktree_has_uncommitted_changes("wt/1") is True
    assert fake.worktree_has_uncommitted_changes("wt/clean") is False
    assert fake.worktree_has_new_commits("wt/1", "main") is True
    assert fake.worktree_has_new_commits("wt/2", "main") is None
    assert fake.worktree_has_new_commits("wt/other", "main") is False

    assert fake.is_process_alive(42) is True
    assert fake.is_process_alive(99) is False
    assert fake.is_process_alive(None) is False

    assert fake.backup_wip_commit("wt/1", "WIP") is None
    assert fake.worktree_has_uncommitted_changes("wt/1") is False
    assert fake.backup_wip_commit("wt/err", "WIP") == "commit failed"
    assert fake.backup_calls == [("wt/1", "WIP"), ("wt/err", "WIP")]

    ok_res = fake.remove_worktree("wt/1", expected_branch="b1", reason="gc")
    assert ok_res == WorktreeRemovalResult(success=True, removed=True)
    rejected_res = fake.remove_worktree("wt/rejected")
    assert rejected_res.removed is False
    assert rejected_res.rejection_reason == "branch_mismatch"
    assert len(fake.removed_worktrees) == 2

    state = RunState(last_reconciled_at=123.0)
    fake.save_run_state(state, "run_state.json")
    assert len(fake.saved_run_states) == 1
    saved_state, saved_path, _ = fake.saved_run_states[0]
    assert saved_path == Path("run_state.json")
    assert saved_state.last_reconciled_at == 123.0

    fake.save_run_state_error = RuntimeError("disk full")
    with pytest.raises(RuntimeError, match="disk full"):
        fake.save_run_state(state, "run_state.json")


def test_fake_git_branch_port_behavior() -> None:
    fake = FakeGitBranchPort(
        remote_branches=["origin/main"],
        changed_files={
            ("origin/feat", "origin/main"): ["orchestune/a.py"],
            ("origin/broken", "origin/main"): None,
        },
    )

    assert fake.list_remote_branches() == ["origin/main"]
    assert fake.branch_changed_files("origin/feat") == ["orchestune/a.py"]
    assert fake.branch_changed_files("origin/broken") is None
    assert fake.branch_changed_files("origin/unknown") == []

    fake.ensure_parent_branch(2267, cwd="/repo")
    assert fake.ensured_parent_branches == [(2267, Path("/repo"))]
    assert "origin/parent/issue-2267" in fake.list_remote_branches()
    fake.ensure_parent_branch(2267)
    assert fake.list_remote_branches().count("origin/parent/issue-2267") == 1

    fake.ensure_parent_branch_error = RuntimeError("fetch failed")
    with pytest.raises(RuntimeError, match="fetch failed"):
        fake.ensure_parent_branch(9999)
