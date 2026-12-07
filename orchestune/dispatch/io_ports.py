"""GC / Rebase 共通 I/O Port Protocol 定義およびデフォルト実装。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from orchestune.dispatch.gc.git import (
    WorktreeRemovalResult,
    backup_wip_commit,
    remove_worktree,
    worktree_has_new_commits,
    worktree_has_uncommitted_changes,
)
from orchestune.infra.git_cli import (
    branch_changed_files,
    ensure_parent_branch,
    list_remote_branches,
)
from orchestune.infra.process_utils import is_process_alive
from orchestune.ledger.run_state import ActiveWorktree, RunState, save_run_state


@runtime_checkable
class GcRuntimePorts(Protocol):
    """GC フェーズで用いる worktree / git / process / state I/O Port。"""

    def worktree_has_uncommitted_changes(self, worktree_path: str | Path) -> bool: ...

    def worktree_has_new_commits(
        self, worktree_path: str | Path, base_branch: str
    ) -> bool | None: ...

    def remove_worktree(
        self,
        worktree_path: str | Path,
        *,
        active: ActiveWorktree | None = None,
        expected_branch: str | None = None,
        expected_claim_id: str | None = None,
        repo_root: str | Path | None = None,
        reason: str | None = None,
    ) -> WorktreeRemovalResult: ...

    def backup_wip_commit(
        self, worktree_path: str | Path, commit_message: str
    ) -> str | None: ...

    def is_process_alive(self, pid: int | None) -> bool: ...

    def save_run_state(
        self,
        state: RunState,
        path: str | Path,
        now: float | None = None,
        launch_window_seconds: float = 86400.0,
        completed_retention_seconds: float = 30 * 86400.0,
        open_prs: Sequence[Any] | None = None,
        max_completed_worktrees: int = 500,
    ) -> None: ...


@dataclass(frozen=True)
class DefaultGcRuntimePorts:
    """現行の git / worktree / process / state 関数へ委譲するデフォルト実装。"""

    def worktree_has_uncommitted_changes(self, worktree_path: str | Path) -> bool:
        return worktree_has_uncommitted_changes(worktree_path)

    def worktree_has_new_commits(
        self, worktree_path: str | Path, base_branch: str
    ) -> bool | None:
        return worktree_has_new_commits(worktree_path, base_branch)

    def remove_worktree(
        self,
        worktree_path: str | Path,
        *,
        active: ActiveWorktree | None = None,
        expected_branch: str | None = None,
        expected_claim_id: str | None = None,
        repo_root: str | Path | None = None,
        reason: str | None = None,
    ) -> WorktreeRemovalResult:
        return remove_worktree(
            worktree_path,
            active=active,
            expected_branch=expected_branch,
            expected_claim_id=expected_claim_id,
            repo_root=repo_root,
            reason=reason,
        )

    def backup_wip_commit(
        self, worktree_path: str | Path, commit_message: str
    ) -> str | None:
        return backup_wip_commit(worktree_path, commit_message)

    def is_process_alive(self, pid: int | None) -> bool:
        return is_process_alive(pid)

    def save_run_state(
        self,
        state: RunState,
        path: str | Path,
        now: float | None = None,
        launch_window_seconds: float = 86400.0,
        completed_retention_seconds: float = 30 * 86400.0,
        open_prs: Sequence[Any] | None = None,
        max_completed_worktrees: int = 500,
    ) -> None:
        save_run_state(
            state,
            path,
            now=now,
            launch_window_seconds=launch_window_seconds,
            completed_retention_seconds=completed_retention_seconds,
            open_prs=open_prs,
            max_completed_worktrees=max_completed_worktrees,
        )


@runtime_checkable
class GitBranchPort(Protocol):
    """Rebase / 外部ロック同期で用いる Git ブランチ参照 I/O Port。"""

    def list_remote_branches(self) -> list[str]: ...

    def ensure_parent_branch(
        self,
        parent_issue_number: int,
        cwd: str | Path | None = None,
    ) -> None: ...

    def branch_changed_files(
        self, branch: str, base: str = "origin/main"
    ) -> list[str] | None: ...


@dataclass(frozen=True)
class DefaultGitBranchPort:
    """現行の ``infra.git_cli`` 関数へ委譲するデフォルト実装。"""

    def list_remote_branches(self) -> list[str]:
        return list_remote_branches()

    def ensure_parent_branch(
        self,
        parent_issue_number: int,
        cwd: str | Path | None = None,
    ) -> None:
        ensure_parent_branch(parent_issue_number, cwd=cwd)

    def branch_changed_files(
        self, branch: str, base: str = "origin/main"
    ) -> list[str] | None:
        return branch_changed_files(branch, base=base)
