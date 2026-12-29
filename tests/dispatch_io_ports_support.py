"""In-memory Fake implementations for GC / Rebase I/O Ports."""

from __future__ import annotations

import copy
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from orchestune.dispatch.gc.git import WorktreeRemovalResult
from orchestune.ledger.run_state import ActiveWorktree, RunState


@dataclass
class FakeGcRuntimePorts:
    """In-memory fake for ``GcRuntimePorts``."""

    uncommitted_changes: dict[str, bool] = field(default_factory=dict)
    new_commits: dict[tuple[str, str], bool | None] = field(default_factory=dict)
    alive_pids: set[int] = field(default_factory=set)
    backup_errors: dict[str, str | None] = field(default_factory=dict)
    removal_results: dict[str, WorktreeRemovalResult] = field(default_factory=dict)
    save_run_state_error: Exception | None = None

    backup_calls: list[tuple[str, str]] = field(default_factory=list)
    removed_worktrees: list[dict[str, Any]] = field(default_factory=list)
    saved_run_states: list[tuple[RunState, Path, dict[str, Any]]] = field(
        default_factory=list
    )

    def worktree_has_uncommitted_changes(self, worktree_path: str | Path) -> bool:
        return self.uncommitted_changes.get(str(worktree_path), False)

    def worktree_has_new_commits(
        self, worktree_path: str | Path, base_branch: str
    ) -> bool | None:
        return self.new_commits.get((str(worktree_path), base_branch), False)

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
        key = str(worktree_path)
        self.removed_worktrees.append(
            {
                "worktree_path": key,
                "active": active,
                "expected_branch": expected_branch,
                "expected_claim_id": expected_claim_id,
                "repo_root": str(repo_root) if repo_root is not None else None,
                "reason": reason,
            }
        )
        if key in self.removal_results:
            return self.removal_results[key]
        return WorktreeRemovalResult(success=True, removed=True)

    def backup_wip_commit(
        self, worktree_path: str | Path, commit_message: str
    ) -> str | None:
        key = str(worktree_path)
        self.backup_calls.append((key, commit_message))
        if key in self.backup_errors:
            return self.backup_errors[key]
        if self.uncommitted_changes.get(key, False):
            self.uncommitted_changes[key] = False
        return None

    def is_process_alive(self, pid: int | None) -> bool:
        return pid is not None and pid in self.alive_pids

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
        if self.save_run_state_error is not None:
            raise self.save_run_state_error
        self.saved_run_states.append(
            (
                copy.deepcopy(state),
                Path(path),
                {
                    "now": now,
                    "launch_window_seconds": launch_window_seconds,
                    "completed_retention_seconds": completed_retention_seconds,
                    "open_prs": open_prs,
                    "max_completed_worktrees": max_completed_worktrees,
                },
            )
        )


@dataclass
class FakeGitBranchPort:
    """In-memory fake for ``GitBranchPort``."""

    remote_branches: list[str] = field(default_factory=list)
    changed_files: dict[tuple[str, str], list[str] | None] = field(default_factory=dict)
    ref_shas: dict[str, str] = field(default_factory=dict)
    ensure_parent_branch_error: Exception | None = None

    ensured_parent_branches: list[tuple[int, Path | None]] = field(default_factory=list)

    def list_remote_branches(self) -> list[str]:
        return list(self.remote_branches)

    def resolve_ref_shas(self, refs: Sequence[str]) -> dict[str, str]:
        resolved: dict[str, str] = {}
        for ref in refs:
            if ref in self.ref_shas:
                resolved[ref] = self.ref_shas[ref].lower()
            elif ref.startswith("origin/") and ref[len("origin/") :] in self.ref_shas:
                resolved[ref] = self.ref_shas[ref[len("origin/") :]].lower()
        return resolved

    def ensure_parent_branch(
        self,
        parent_issue_number: int,
        cwd: str | Path | None = None,
    ) -> None:
        if self.ensure_parent_branch_error is not None:
            raise self.ensure_parent_branch_error
        self.ensured_parent_branches.append(
            (parent_issue_number, Path(cwd) if cwd is not None else None)
        )
        remote_name = f"origin/parent/issue-{parent_issue_number}"
        if remote_name not in self.remote_branches:
            self.remote_branches.append(remote_name)

    def branch_changed_files(
        self, branch: str, base: str = "origin/main"
    ) -> list[str] | None:
        if (branch, base) in self.changed_files:
            files = self.changed_files[(branch, base)]
            return list(files) if files is not None else None
        return []
