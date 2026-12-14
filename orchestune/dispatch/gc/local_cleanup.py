"""Local orphaned worktree and managed branch cleanup for standalone ``orchestune gc`` (#2249)."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

from orchestune.branch_naming import (
    CLOUD_ROUTINE_TASK_BRANCH_PREFIX,
    DEFAULT_TASK_BRANCH_PREFIX,
    parse_task_branch_name,
)
from orchestune.claim.workspace import ClaimWorkspace
from orchestune.dispatch.gc.git import (
    VerifiedWorktreeRemovalRequest,
    remove_verified_worktree,
)
from orchestune.infra.git_cli import run_git
from orchestune.infra.process_utils import FileLockContentionError, file_lock
from orchestune.ledger.completion_reservations import completion_mutation_blocked
from orchestune.ledger.run_state import (
    ActiveWorktree,
    RunState,
    load_run_state_readonly,
)
from orchestune.models import IssueRecord, PrRecord
from orchestune.worktree_ops.claim_marker import (
    claim_lock_path,
    claim_marker_path,
    read_claim_marker,
)
from orchestune.worktree_ops.temp_branches import load_holds

MANAGED_TASK_BRANCH_PREFIXES = frozenset(
    {
        DEFAULT_TASK_BRANCH_PREFIX,
        CLOUD_ROUTINE_TASK_BRANCH_PREFIX,
        "codex",
        "agy",
        "grok",
    }
)
_PARENT_BRANCH_RE = re.compile(r"^parent/issue-(\d+)$")
_TEMP_PARENT_BRANCH_RE = re.compile(r"^integration/temp-parent-issue-(\d+)-.+$")
_CLOSED_STATES = frozenset({"CLOSED", "MERGED"})


@dataclass(frozen=True)
class LocalCleanupItem:
    kind: Literal["worktree", "branch"]
    name: str
    issue_number: int | None
    action: str
    reason: str
    detail: str = ""


@dataclass(frozen=True)
class _ManagedTarget:
    kind: Literal["task", "parent", "temp_parent"]
    issue_number: int
    branch: str


@dataclass(frozen=True)
class _WorktreeEntry:
    raw_path: str
    path: Path
    resolved_path: Path
    branch: str | None
    locked: bool
    prunable: bool
    is_primary: bool


class _ForgeIndex:
    """Per-GC-run cache for Forge issue states, parent links, and PRs."""

    def __init__(
        self,
        forge: Any | None,
        forge_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._forge = forge
        self._forge_factory = forge_factory
        self._forge_attempted = forge is not None
        self._forge_error: str | None = None
        self._prs_loaded = False
        self._pr_error: str | None = None
        self._open_by_head: dict[str, list[PrRecord]] = {}
        self._merged_by_head: dict[str, list[PrRecord]] = {}
        self._issue_states: dict[int, str | None] = {}
        self._issue_parents: dict[int, int | None] = {}
        self._issue_errors: dict[int, str] = {}

    def ensure_forge(self) -> Any | None:
        if self._forge is not None:
            return self._forge
        if self._forge_attempted:
            return None
        self._forge_attempted = True
        if self._forge_factory is None:
            self._forge_error = "forge_unavailable"
            return None
        try:
            self._forge = self._forge_factory()
        except Exception as exc:  # noqa: BLE001 - fail-closed on Forge init failure
            self._forge_error = (
                f"forge_unavailable: {exc}" if str(exc) else "forge_unavailable"
            )
            return None
        if self._forge is None:
            self._forge_error = "forge_unavailable"
        return self._forge

    @property
    def unavailable_reason(self) -> str:
        return "forge_unavailable"

    def _load_prs(self) -> None:
        if self._prs_loaded:
            return
        self._prs_loaded = True
        forge = self.ensure_forge()
        if forge is None:
            return
        list_prs = getattr(forge, "list_prs", None)
        list_open = getattr(forge, "list_open_prs", None)
        try:
            cleanup_prs = getattr(forge, "list_cleanup_prs", None)
            if callable(cleanup_prs):
                all_prs = cleanup_prs()
                open_prs: list[PrRecord] = []
            else:
                open_prs = list_open() if callable(list_open) else []
                all_prs = list_prs(state="all") if callable(list_prs) else []
                if not callable(list_open) and not callable(list_prs):
                    return
            seen_open: set[int] = set()
            for pr in (*open_prs, *all_prs):
                if pr.is_cross_repository:
                    continue
                state = str(pr.state).upper()
                if state == "OPEN" and pr.number not in seen_open:
                    seen_open.add(pr.number)
                    self._open_by_head.setdefault(pr.head_ref, []).append(pr)
                elif state == "MERGED":
                    self._merged_by_head.setdefault(pr.head_ref, []).append(pr)
        except Exception as exc:  # noqa: BLE001 - fail-closed on Forge error
            self._pr_error = f"forge_error: {exc}"
            return

    def _load_issue(self, issue_number: int) -> None:
        if issue_number in self._issue_states or issue_number in self._issue_errors:
            return
        forge = self.ensure_forge()
        if forge is None:
            self._issue_errors[issue_number] = self.unavailable_reason
            return
        get_issue = getattr(forge, "get_issue", None)
        get_state = getattr(forge, "get_issue_state", None)
        try:
            if callable(get_issue):
                record = cast(IssueRecord | None, get_issue(issue_number))
                if record is not None:
                    self._issue_states[issue_number] = str(record.state).upper()
                    parent = (
                        record.parent.get("number")
                        if isinstance(record.parent, dict)
                        else None
                    )
                    self._issue_parents[issue_number] = (
                        int(parent) if parent is not None else None
                    )
                    return
            if callable(get_state):
                self._issue_states[issue_number] = str(get_state(issue_number)).upper()
                self._issue_parents[issue_number] = None
                return
            self._issue_errors[issue_number] = "forge_unavailable"
        except Exception as exc:  # noqa: BLE001 - fail-closed on Forge error
            self._issue_errors[issue_number] = f"forge_error: {exc}"

    def is_target_closed_or_merged(self, managed: _ManagedTarget) -> tuple[bool, str]:
        if self.ensure_forge() is None:
            return False, self.unavailable_reason
        self._load_prs()
        if self._pr_error is not None:
            return False, self._pr_error
        if self._open_by_head.get(managed.branch):
            return False, "open_pr"
        self._load_issue(managed.issue_number)
        if managed.issue_number in self._issue_errors:
            return False, self._issue_errors[managed.issue_number]
        issue_state = self._issue_states.get(managed.issue_number)
        if issue_state in _CLOSED_STATES:
            return True, "target_closed"
        if managed.kind in {"task", "parent"} and self._merged_by_head.get(
            managed.branch
        ):
            return True, "pr_merged"
        if managed.kind == "temp_parent":
            parent_branch = f"parent/issue-{managed.issue_number}"
            if self._merged_by_head.get(parent_branch):
                return True, "pr_merged"
        return False, "target_open"

    def merged_prs_for_head(self, branch: str) -> list[PrRecord]:
        self._load_prs()
        return list(self._merged_by_head.get(branch, ()))

    def get_parent_issue(self, issue_number: int) -> int | None:
        self._load_issue(issue_number)
        return self._issue_parents.get(issue_number)


def classify_managed_branch(branch: str) -> _ManagedTarget | None:
    """Classify Orchestune-managed branches using ``branch_naming.py``."""
    if not branch or branch.startswith("integration/semantic-fix/"):
        return None
    if m := _TEMP_PARENT_BRANCH_RE.match(branch):
        return _ManagedTarget("temp_parent", int(m.group(1)), branch)
    if m := _PARENT_BRANCH_RE.match(branch):
        return _ManagedTarget("parent", int(m.group(1)), branch)
    parsed = parse_task_branch_name(branch)
    if parsed is not None and parsed.prefix in MANAGED_TASK_BRANCH_PREFIXES:
        return _ManagedTarget("task", parsed.issue_number, branch)
    return None


def _parse_worktree_porcelain(output: str, repo_root: Path) -> list[_WorktreeEntry]:
    blocks: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped:
            if current:
                blocks.append(current)
                current = {}
            continue
        key, _, val = stripped.partition(" ")
        current[key] = val
    if current:
        blocks.append(current)
    entries: list[_WorktreeEntry] = []
    for idx, block in enumerate(blocks):
        raw = block.get("worktree", "")
        if not raw:
            continue
        path = Path(raw)
        resolved = path.resolve(strict=False)
        ref = block.get("branch", "")
        branch = (
            ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else None
        )
        entries.append(
            _WorktreeEntry(
                raw_path=raw,
                path=path,
                resolved_path=resolved,
                branch=branch,
                locked="locked" in block,
                prunable="prunable" in block or not path.exists(),
                is_primary=(idx == 0),
            )
        )
    return entries


def _is_under_or_equal(path: Path, parent: Path) -> bool:
    p = path.resolve(strict=False)
    base = parent.resolve(strict=False)
    return p == base or base in p.parents


def _workspace_repo_root(workspace: ClaimWorkspace) -> Path:
    try:
        return workspace.repository_root
    except AttributeError:
        return workspace.worktree_root.parent


def _resolve_active_path(active: ActiveWorktree, workspace: ClaimWorkspace) -> Path:
    path = Path(active.core.worktree_path)
    if not path.is_absolute():
        path = workspace.worktree_root.parent / path
    return path.resolve(strict=False)


def _load_protection_sets(
    state: RunState,
    workspace: ClaimWorkspace,
    exclude_keys: Iterable[str],
    exclude_issues: Iterable[int],
) -> tuple[set[Path], set[int], set[str]]:
    excluded_k = set(exclude_keys)
    excluded_i = set(exclude_issues)
    active_paths: set[Path] = set()
    protected_issues: set[int] = set()
    referenced_bases: set[str] = set()
    for key, active in state.active_worktrees.items():
        if key in excluded_k or active.core.issue_number in excluded_i:
            continue
        protected_issues.add(active.core.issue_number)
        if active.core.worktree_path.strip():
            active_paths.add(_resolve_active_path(active, workspace))
        for raw_base in (active.core.base_branch, active.claim.base_ref):
            if raw_base:
                norm = (
                    raw_base.removeprefix("refs/heads/")
                    .removeprefix("refs/remotes/origin/")
                    .removeprefix("origin/")
                )
                referenced_bases.add(norm)
    for key, res in state.completion_reservations.items():
        issue_num = getattr(res, "issue_number", None)
        if issue_num is None and str(key).isdigit():
            issue_num = int(key)
        if isinstance(issue_num, int) and issue_num not in excluded_i:
            if getattr(
                res, "issue_number", None
            ) is None or completion_mutation_blocked(state, issue_num):
                protected_issues.add(issue_num)
    return active_paths, protected_issues, referenced_bases


def _read_holds_sets(repo_root: Path) -> tuple[bool, set[Path], set[str]]:
    holds = load_holds(repo_root)
    if holds is None:
        return True, set(), set()
    paths: set[Path] = set()
    branches: set[str] = set()
    for record in holds:
        if isinstance(record.get("worktree_path"), str) and record["worktree_path"]:
            paths.add(Path(record["worktree_path"]).resolve(strict=False))
        for key in ("temp_branch", "branch"):
            val = record.get(key)
            if isinstance(val, str) and val:
                branches.add(val)
    return False, paths, branches


def _worktree_managed_target(
    entry: _WorktreeEntry, workspace: ClaimWorkspace
) -> tuple[_ManagedTarget | None, dict[str, Any] | None]:
    marker = read_claim_marker(entry.path) if entry.path.exists() else None
    under_root = _is_under_or_equal(entry.resolved_path, workspace.worktree_root)
    has_marker = (
        claim_marker_path(entry.path).exists()
        or claim_marker_path(entry.path).is_symlink()
    )
    managed = classify_managed_branch(entry.branch) if entry.branch else None
    if not (under_root or has_marker or managed is not None):
        return None, marker
    if (
        entry.branch is None
        and managed is None
        and marker
        and isinstance(marker.get("branch"), str)
    ):
        managed = classify_managed_branch(marker["branch"])
    return managed, marker


def _is_detached_head_safe(worktree_path: Path) -> bool:
    try:
        head = run_git(
            ["rev-parse", "--verify", "HEAD"], cwd=worktree_path, check=True
        ).stdout.strip()
        if not head:
            return False
        branches = run_git(
            ["for-each-ref", "--contains", head, "refs/heads"],
            cwd=worktree_path,
            check=True,
        ).stdout.strip()
        if branches:
            return True
        default_base = _resolve_default_base_ref(worktree_path)
        return bool(
            default_base and _is_ancestor(worktree_path, head, default_base) is True
        )
    except (subprocess.CalledProcessError, OSError):
        return False


def _check_worktree_safety(
    entry: _WorktreeEntry,
    managed: _ManagedTarget,
    marker: dict[str, Any] | None,
    ctx: _CleanupContext,
) -> tuple[bool, str]:
    if ctx.holds_unreadable:
        return False, "holds_unreadable"
    if entry.resolved_path in ctx.held_paths or (
        entry.branch and entry.branch in ctx.held_branches
    ):
        return False, "held_record"
    if _issue_is_protected(ctx, managed.issue_number):
        return False, "active_claim"
    if (
        entry.branch
        and marker
        and marker.get("branch")
        and marker.get("branch") != entry.branch
    ):
        return False, "branch_mismatch"
    if entry.path.is_symlink() or entry.resolved_path != entry.path.resolve():
        return False, "symlink_mismatch"
    if _is_under_or_equal(ctx.cwd, entry.resolved_path):
        return False, "current_worktree"
    if entry.locked:
        return False, "worktree_locked"
    closed, reason = ctx.forge_index.is_target_closed_or_merged(managed)
    if not closed:
        return False, reason
    try:
        status = run_git(["status", "--porcelain"], cwd=entry.path, check=True)
    except (subprocess.CalledProcessError, OSError):
        return False, "git_status_failed"
    if status.stdout.strip():
        return False, "dirty_worktree"
    if entry.branch is None and not _is_detached_head_safe(entry.path):
        return False, "detached_unmerged_head"
    return True, reason


def _remove_locked_worktree(
    entry: _WorktreeEntry,
    issue_number: int,
    marker: dict[str, Any] | None,
) -> LocalCleanupItem:
    try:
        status = run_git(["status", "--porcelain"], cwd=entry.path, check=True)
        if status.stdout.strip():
            return LocalCleanupItem(
                "worktree", entry.raw_path, issue_number, "held", "dirty_worktree"
            )
    except (subprocess.CalledProcessError, OSError):
        return LocalCleanupItem(
            "worktree", entry.raw_path, issue_number, "held", "git_status_failed"
        )
    res = remove_verified_worktree(
        VerifiedWorktreeRemovalRequest(
            worktree_path=entry.path,
            branch=entry.branch,
            claim_id=marker.get("claim_id") if marker else None,
            reason="gc_orphan_cleanup",
        )
    )
    if not res.success or entry.path.exists():
        return LocalCleanupItem(
            "worktree",
            entry.raw_path,
            issue_number,
            "failed",
            res.rejection_reason or "worktree_remove_failed",
            res.error or "",
        )
    return LocalCleanupItem(
        "worktree", entry.raw_path, issue_number, "removed", "orphan_worktree"
    )


def _apply_worktree_removal(
    entry: _WorktreeEntry,
    managed: _ManagedTarget,
    marker: dict[str, Any] | None,
    timeout_seconds: float,
) -> LocalCleanupItem:
    try:
        with file_lock(claim_lock_path(entry.path), timeout=timeout_seconds):
            return _remove_locked_worktree(entry, managed.issue_number, marker)
    except FileLockContentionError:
        return LocalCleanupItem(
            "worktree", entry.raw_path, managed.issue_number, "held", "lock_timeout"
        )


def _process_prunable_entry(
    entry: _WorktreeEntry,
    holds_unreadable: bool,
    held_paths: set[Path],
    prunable: list[_WorktreeEntry],
    would_removed: set[Path],
    *,
    apply: bool,
) -> LocalCleanupItem | None:
    if holds_unreadable:
        return LocalCleanupItem(
            "worktree", entry.raw_path, None, "held", "holds_unreadable"
        )
    if entry.resolved_path in held_paths:
        return LocalCleanupItem("worktree", entry.raw_path, None, "held", "held_record")
    prunable.append(entry)
    if not apply:
        would_removed.add(entry.resolved_path)
    return None


@dataclass(frozen=True)
class _CleanupContext:
    workspace: ClaimWorkspace
    state: RunState
    repo_root: Path
    forge_index: _ForgeIndex
    cwd: Path
    timeout_seconds: float
    active_paths: set[Path]
    protected_issues: set[int]
    exclude_issues: frozenset[int]
    referenced_bases: set[str]
    holds_unreadable: bool
    held_paths: set[Path]
    held_branches: set[str]
    apply: bool


def _issue_is_protected(ctx: _CleanupContext, issue_number: int) -> bool:
    if issue_number in ctx.protected_issues:
        return True
    if issue_number not in ctx.exclude_issues and completion_mutation_blocked(
        ctx.state, issue_number
    ):
        return True
    return False


def _resolve_primary_root(workspace: ClaimWorkspace, repo_root: Path) -> Path:
    try:
        wt_out = run_git(
            ["worktree", "list", "--porcelain"], cwd=repo_root, check=True
        ).stdout
        entries = _parse_worktree_porcelain(wt_out, repo_root)
        if entries:
            return entries[0].path
    except (subprocess.CalledProcessError, OSError):
        pass
    try:
        common = workspace.common_dir
        if common.name == ".git":
            return common.parent
    except AttributeError:
        pass
    return repo_root


def _build_cleanup_context(
    workspace: ClaimWorkspace,
    state: RunState,
    forge_index: _ForgeIndex,
    cwd: Path,
    timeout_seconds: float,
    *,
    apply: bool,
    exclude_keys: Iterable[str],
    exclude_issues: Iterable[int],
) -> _CleanupContext:
    repo_root = _workspace_repo_root(workspace)
    primary_root = _resolve_primary_root(workspace, repo_root)
    active_paths, protected_issues, referenced_bases = _load_protection_sets(
        state, workspace, exclude_keys, exclude_issues
    )
    holds_unreadable, held_paths, held_branches = _read_holds_sets(primary_root)
    return _CleanupContext(
        workspace=workspace,
        state=state,
        repo_root=repo_root,
        forge_index=forge_index,
        cwd=cwd,
        timeout_seconds=timeout_seconds,
        active_paths=active_paths,
        protected_issues=protected_issues,
        exclude_issues=frozenset(exclude_issues),
        referenced_bases=referenced_bases,
        holds_unreadable=holds_unreadable,
        held_paths=held_paths,
        held_branches=held_branches,
        apply=apply,
    )


def _process_orphan_entry(
    entry: _WorktreeEntry, ctx: _CleanupContext, would_removed: set[Path]
) -> tuple[LocalCleanupItem | None, bool]:
    managed, marker = _worktree_managed_target(entry, ctx.workspace)
    if managed is None:
        return None, False
    ok, reason = _check_worktree_safety(entry, managed, marker, ctx)
    if not ok:
        return LocalCleanupItem(
            "worktree", entry.raw_path, managed.issue_number, "held", reason
        ), False
    if not ctx.apply:
        would_removed.add(entry.resolved_path)
        return LocalCleanupItem(
            "worktree", entry.raw_path, managed.issue_number, "would_remove", reason
        ), False
    res_item = _apply_worktree_removal(entry, managed, marker, ctx.timeout_seconds)
    return res_item, res_item.action == "removed"


def _cleanup_orphan_worktrees(
    ctx: _CleanupContext,
) -> tuple[list[LocalCleanupItem], set[Path]]:
    try:
        wt_out = run_git(
            ["worktree", "list", "--porcelain"], cwd=ctx.repo_root, check=True
        ).stdout
    except (subprocess.CalledProcessError, OSError) as exc:
        return [
            LocalCleanupItem(
                "worktree",
                str(ctx.repo_root),
                None,
                "held",
                "git_worktree_list_failed",
                str(exc),
            )
        ], set()
    return _evaluate_orphan_worktrees(
        ctx, _parse_worktree_porcelain(wt_out, ctx.repo_root)
    )


def _evaluate_orphan_worktrees(
    ctx: _CleanupContext, entries: list[_WorktreeEntry]
) -> tuple[list[LocalCleanupItem], set[Path]]:
    items: list[LocalCleanupItem] = []
    prunable: list[_WorktreeEntry] = []
    would_removed: set[Path] = set()
    has_protected_prunable = False
    for entry in entries:
        if entry.is_primary:
            continue
        if entry.resolved_path in ctx.active_paths:
            if entry.prunable:
                has_protected_prunable = True
            continue
        if entry.prunable:
            if item := _process_prunable_entry(
                entry,
                ctx.holds_unreadable,
                ctx.held_paths,
                prunable,
                would_removed,
                apply=ctx.apply,
            ):
                items.append(item)
                has_protected_prunable = True
            continue
        item, _ = _process_orphan_entry(entry, ctx, would_removed)
        if item is not None:
            items.append(item)
    items.extend(
        _prune_worktree_metadata(
            ctx.repo_root,
            prunable,
            would_removed,
            has_protected_prunable=has_protected_prunable,
            apply=ctx.apply,
        )
    )
    return items, would_removed


def _prune_worktree_metadata(
    repo_root: Path,
    prunable: list[_WorktreeEntry],
    would_removed: set[Path],
    *,
    has_protected_prunable: bool,
    apply: bool,
) -> list[LocalCleanupItem]:
    if not prunable:
        return []
    if has_protected_prunable:
        for e in prunable:
            would_removed.discard(e.resolved_path)
        return [
            LocalCleanupItem(
                "worktree", e.raw_path, None, "held", "protected_prunable_present"
            )
            for e in prunable
        ]
    if not apply:
        return [
            LocalCleanupItem(
                "worktree", e.raw_path, None, "would_prune", "prunable_worktree"
            )
            for e in prunable
        ]
    try:
        run_git(["worktree", "prune"], cwd=repo_root, check=True)
        action, reason = "pruned", "prunable_worktree"
    except (subprocess.CalledProcessError, OSError) as exc:
        action, reason = "failed", f"worktree_prune_failed: {exc}"
    return [
        LocalCleanupItem("worktree", e.raw_path, None, action, reason) for e in prunable
    ]


def _resolve_default_base_ref(repo_root: Path) -> str | None:
    sym = run_git(
        ["symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"],
        cwd=repo_root,
        check=False,
    )
    if sym.returncode == 0 and sym.stdout.strip():
        return sym.stdout.strip().removeprefix("refs/remotes/")
    for candidate in ("origin/main", "origin/master", "main", "master"):
        res = run_git(["rev-parse", "--verify", candidate], cwd=repo_root, check=False)
        if res.returncode == 0:
            return candidate
    return None


def _is_ancestor(repo_root: Path, tip_sha: str, base_ref: str) -> bool | None:
    verify = run_git(["rev-parse", "--verify", base_ref], cwd=repo_root, check=False)
    if verify.returncode != 0:
        return None
    res = run_git(
        ["merge-base", "--is-ancestor", tip_sha, base_ref], cwd=repo_root, check=False
    )
    if res.returncode == 0:
        return True
    if res.returncode == 1:
        return False
    return None


def _check_branch_merge_status(
    repo_root: Path,
    managed: _ManagedTarget,
    tip_sha: str,
    default_base: str | None,
    forge_index: _ForgeIndex,
) -> tuple[str | None, str]:
    candidate_bases: list[str] = []
    if default_base:
        candidate_bases.append(default_base)
    if managed.kind == "task":
        parent_num = forge_index.get_parent_issue(managed.issue_number)
        if parent_num is not None:
            candidate_bases.extend(
                [f"origin/parent/issue-{parent_num}", f"parent/issue-{parent_num}"]
            )
    elif managed.kind == "temp_parent":
        candidate_bases.extend(
            [
                f"origin/parent/issue-{managed.issue_number}",
                f"parent/issue-{managed.issue_number}",
            ]
        )
    resolved_any = False
    for base in candidate_bases:
        anc = _is_ancestor(repo_root, tip_sha, base)
        if anc is True:
            flag = "-d" if _is_ancestor(repo_root, tip_sha, "HEAD") is True else "-D"
            return flag, "merged_ancestor"
        if anc is False:
            resolved_any = True
    for pr in forge_index.merged_prs_for_head(managed.branch):
        if pr.head_sha and pr.head_sha == tip_sha:
            return "-D", "squash_merged"
    if not resolved_any and not candidate_bases:
        return None, "base_branch_unresolved"
    return None, "unmerged_commits"


def _delete_branch_checked(
    repo_root: Path,
    branch: str,
    expected_sha: str,
    flag: str,
    reason: str,
    issue_number: int,
) -> LocalCleanupItem:
    verify = run_git(
        ["rev-parse", "--verify", f"refs/heads/{branch}"], cwd=repo_root, check=False
    )
    if verify.returncode != 0:
        return LocalCleanupItem(
            "branch", branch, issue_number, "held", "branch_missing"
        )
    if verify.stdout.strip() != expected_sha:
        return LocalCleanupItem("branch", branch, issue_number, "held", "tip_changed")
    try:
        run_git(["branch", flag, branch], cwd=repo_root, check=True)
        return LocalCleanupItem("branch", branch, issue_number, "deleted", reason)
    except (subprocess.CalledProcessError, OSError) as exc:
        return LocalCleanupItem(
            "branch", branch, issue_number, "failed", "branch_delete_failed", str(exc)
        )


def _evaluate_branch_item(
    repo_root: Path,
    managed: _ManagedTarget,
    tip_sha: str,
    default_base: str | None,
    forge_index: _ForgeIndex,
    *,
    apply: bool,
) -> LocalCleanupItem:
    flag, reason = _check_branch_merge_status(
        repo_root, managed, tip_sha, default_base, forge_index
    )
    if flag is None:
        return LocalCleanupItem(
            "branch", managed.branch, managed.issue_number, "held", reason
        )
    if not apply:
        return LocalCleanupItem(
            "branch", managed.branch, managed.issue_number, "would_delete", reason
        )
    return _delete_branch_checked(
        repo_root, managed.branch, tip_sha, flag, reason, managed.issue_number
    )


def _process_branch_entry(
    ctx: _CleanupContext,
    managed: _ManagedTarget,
    tip_sha: str,
    default_base: str | None,
    checked_out: set[str],
) -> LocalCleanupItem:
    hold = _branch_hold_reason(managed, ctx, checked_out)
    if hold is not None:
        return LocalCleanupItem(
            "branch", managed.branch, managed.issue_number, "held", hold
        )
    return _evaluate_branch_item(
        ctx.repo_root, managed, tip_sha, default_base, ctx.forge_index, apply=ctx.apply
    )


def _cleanup_local_branches(
    ctx: _CleanupContext, would_removed: set[Path]
) -> list[LocalCleanupItem]:
    try:
        wt_out = run_git(
            ["worktree", "list", "--porcelain"], cwd=ctx.repo_root, check=True
        ).stdout
        ref_out = run_git(
            ["for-each-ref", "--format=%(refname:short)%00%(objectname)", "refs/heads"],
            cwd=ctx.repo_root,
            check=True,
        ).stdout
    except (subprocess.CalledProcessError, OSError) as exc:
        return [
            LocalCleanupItem(
                "branch", str(ctx.repo_root), None, "held", "git_error", str(exc)
            )
        ]
    checked_out = {
        e.branch
        for e in _parse_worktree_porcelain(wt_out, ctx.repo_root)
        if e.branch and (ctx.apply or e.resolved_path not in would_removed)
    }
    default_base = _resolve_default_base_ref(ctx.repo_root)
    items: list[LocalCleanupItem] = []
    for line in ref_out.splitlines():
        branch, _, tip_sha = line.partition("\x00")
        if (managed := classify_managed_branch(branch)) is None:
            continue
        items.append(
            _process_branch_entry(ctx, managed, tip_sha, default_base, checked_out)
        )
    return items


def _branch_hold_reason(
    managed: _ManagedTarget,
    ctx: _CleanupContext,
    checked_out: set[str],
) -> str | None:
    if ctx.holds_unreadable:
        return "holds_unreadable"
    if managed.branch in ctx.held_branches:
        return "held_record"
    if _issue_is_protected(ctx, managed.issue_number):
        return "active_claim"
    if managed.kind == "parent" and managed.branch in ctx.referenced_bases:
        return "referenced_as_base"
    if managed.branch in checked_out:
        return "checked_out"
    closed, reason = ctx.forge_index.is_target_closed_or_merged(managed)
    return None if closed else reason


def run_local_cleanup(
    workspace: ClaimWorkspace,
    forge: Any | None,
    *,
    forge_factory: Callable[[], Any] | None = None,
    cwd: Path | None = None,
    timeout_seconds: float = 0.0,
    apply: bool = False,
    exclude_keys: Iterable[str] = (),
    exclude_issues: Iterable[int] = (),
) -> list[LocalCleanupItem]:
    """Run orphaned worktree cleanup followed by managed local branch cleanup."""
    if not workspace.run_state_path.exists():
        return []
    try:
        state_wt = load_run_state_readonly(workspace.run_state_path)
    except (OSError, ValueError):
        return []
    forge_index = _ForgeIndex(forge, forge_factory)
    current_cwd = (cwd or Path.cwd()).resolve(strict=False)
    ctx_wt = _build_cleanup_context(
        workspace,
        state_wt,
        forge_index,
        current_cwd,
        timeout_seconds,
        apply=apply,
        exclude_keys=exclude_keys,
        exclude_issues=exclude_issues,
    )
    wt_items, would_removed = _cleanup_orphan_worktrees(ctx_wt)
    try:
        state_br = load_run_state_readonly(workspace.run_state_path)
    except (OSError, ValueError):
        return wt_items
    ctx_br = _build_cleanup_context(
        workspace,
        state_br,
        forge_index,
        current_cwd,
        timeout_seconds,
        apply=apply,
        exclude_keys=exclude_keys,
        exclude_issues=exclude_issues,
    )
    return wt_items + _cleanup_local_branches(ctx_br, would_removed)
