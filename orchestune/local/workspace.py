"""Git worktree and storage management for local trial (#1734, #1736)."""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import tempfile
from collections.abc import Callable
from pathlib import Path

from orchestune.infra.git_cli import GitResult, get_git_repository_paths
from orchestune.infra.git_cli import run_git as default_git_runner
from orchestune.local.contracts import (
    TrialError,
    TrialWorkspace,
    canonical_digest,
    trial_error_with_dirty,
    workspace_digest,
)
from orchestune.local.models import (
    Change,
    CommitInfo,
    DirtyWorkspace,
    GitIntent,
    GitOperation,
    RepositoryIdentity,
    TrialState,
    WorkspaceIdentity,
    WorkspaceSnapshot,
    WorktreeKind,
)

git_runner: Callable[..., GitResult] = default_git_runner
_ID_RE = re.compile(r"^[0-9a-f]{32}$")


class LocalTrialWorkspace(TrialWorkspace):
    """Git worktree, discovery, staging, and review operations for local trials."""

    def __init__(self, *, runner: Callable[..., GitResult] | None = None) -> None:
        self._runner = runner

    def _run(
        self, cmd: list[str], cwd: str | Path | None = None, check: bool = True
    ) -> GitResult:
        active_runner = self._runner or git_runner
        try:
            res = active_runner(cmd, cwd=str(cwd) if cwd else None, check=check)
        except Exception as exc:
            raise TrialError(
                "repository_invalid",
                f"git command failed: git {' '.join(cmd)}\nerror: {exc}",
            ) from exc
        return res

    def storage_roots(self, repo: str) -> tuple[str, str]:
        try:
            toplevel, common_dir = get_git_repository_paths(repo)
        except Exception as exc:
            raise TrialError(
                "repository_invalid", f"Not a valid git repository: {repo}"
            ) from exc
        worktree_res = self._run(
            ["worktree", "list", "--porcelain", "-z"], cwd=toplevel
        )
        entries = worktree_res.stdout.split("\0")
        primary_str = str(toplevel.resolve())
        for entry in entries:
            if entry.startswith("worktree "):
                primary_str = str(Path(entry.removeprefix("worktree ")).resolve())
                break
        return primary_str, str(common_dir.resolve())

    def discover(self, repo: str) -> RepositoryIdentity:
        primary_root, common_dir = self.storage_roots(repo)
        try:
            source_root_path, _ = get_git_repository_paths(repo)
        except Exception as exc:
            raise TrialError(
                "repository_invalid", f"Failed to get source paths: {repo}"
            ) from exc
        source_root = str(source_root_path.resolve())

        bare_res = self._run(["rev-parse", "--is-bare-repository"], cwd=source_root)
        if bare_res.stdout.strip() == "true":
            raise TrialError("repository_invalid", "Bare repository is not supported")

        branch_res = self._run(
            ["symbolic-ref", "-q", "HEAD"], cwd=source_root, check=False
        )
        if branch_res.returncode != 0 or not branch_res.stdout.strip():
            raise TrialError(
                "repository_invalid", "Source HEAD is detached or invalid branch"
            )
        base_ref = branch_res.stdout.strip()

        sha_res = self._run(
            ["rev-parse", "--verify", "HEAD^{commit}"], cwd=source_root, check=False
        )
        if sha_res.returncode != 0 or not sha_res.stdout.strip():
            raise TrialError(
                "repository_invalid", "Source repository has no initial commit"
            )
        base_sha = sha_res.stdout.strip().lower()

        self._check_clean_repo(source_root, "Source")
        if primary_root != source_root:
            self._check_clean_repo(primary_root, "Primary")

        return RepositoryIdentity(
            source_root=source_root,
            primary_root=primary_root,
            common_dir=common_dir,
            base_ref=base_ref,
            base_sha=base_sha,
        )

    def _check_clean_repo(self, repo_dir: str, label: str) -> None:
        status_res = self._run(
            ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
            cwd=repo_dir,
        )
        if status_res.stdout:
            kind = WorktreeKind.PRIMARY if label == "Primary" else WorktreeKind.SOURCE
            self._raise_dirty_status(
                status_res.stdout,
                code="source_dirty",
                message=f"{label} repository at {repo_dir} is dirty",
                kind=kind,
                root=repo_dir,
            )

    def paths(self, repo: RepositoryIdentity, trial_id: str) -> WorkspaceIdentity:
        if not isinstance(trial_id, str) or not _ID_RE.fullmatch(trial_id):
            raise TrialError(
                "invalid_input", f"trial_id must be 32 hex digits, got {trial_id!r}"
            )
        primary = Path(repo.primary_root).resolve()
        worktrees_dir = (primary / ".orchestune" / "local" / "worktrees").resolve()
        job_wt_dir = (worktrees_dir / trial_id).resolve()
        impl_path = (job_wt_dir / "impl").resolve()
        review_path = (job_wt_dir / "review").resolve()
        try:
            impl_path.relative_to(primary)
            review_path.relative_to(primary)
        except ValueError:
            raise TrialError(
                "invalid_input", "Workspace path escapes primary repository root"
            ) from None
        return WorkspaceIdentity(
            implementation_path=str(impl_path),
            review_path=str(review_path),
            branch=f"orchestune/local/{trial_id}",
        )

    def ensure_storage_ignored(self, repo: RepositoryIdentity) -> None:
        exclude_file = Path(repo.common_dir) / "info" / "exclude"
        exclude_file.parent.mkdir(parents=True, exist_ok=True)
        existing = (
            exclude_file.read_text(encoding="utf-8") if exclude_file.exists() else ""
        )
        lines = [line.strip() for line in existing.splitlines()]
        if "/.orchestune/" not in lines and "/.orchestune" not in lines:
            new_content = existing
            if new_content and not new_content.endswith("\n"):
                new_content += "\n"
            new_content += "/.orchestune/\n"
            try:
                with tempfile.NamedTemporaryFile(
                    dir=exclude_file.parent,
                    mode="w",
                    encoding="utf-8",
                    delete=False,
                ) as tmp:
                    tmp.write(new_content)
                    tmp_name = tmp.name
                os.replace(tmp_name, exclude_file)
            except Exception as exc:
                raise TrialError(
                    "exclude_unwritable", f"Failed to write exclude file: {exc}"
                ) from exc

        check_s = self._run(
            ["check-ignore", "-q", "--", ".orchestune/local/jobs/probe"],
            cwd=repo.source_root,
            check=False,
        )
        if check_s.returncode != 0:
            raise TrialError(
                "exclude_unwritable",
                "Source repository failed check-ignore for .orchestune",
            )
        if repo.primary_root != repo.source_root:
            check_p = self._run(
                ["check-ignore", "-q", "--", ".orchestune/local/jobs/probe"],
                cwd=repo.primary_root,
                check=False,
            )
            if check_p.returncode != 0:
                raise TrialError(
                    "exclude_unwritable",
                    "Primary repository failed check-ignore for .orchestune",
                )

    def prepare(self, repo: RepositoryIdentity, workspace: WorkspaceIdentity) -> None:
        impl_path = Path(workspace.implementation_path)
        if not impl_path.exists():
            self._create_worktree(impl_path, repo, workspace)
        else:
            self._verify_existing_worktree(impl_path, repo, workspace)

    def _create_worktree(
        self,
        impl_path: Path,
        repo: RepositoryIdentity,
        workspace: WorkspaceIdentity,
    ) -> None:
        branch_check = self._run(
            ["rev-parse", "--verify", f"refs/heads/{workspace.branch}"],
            cwd=repo.primary_root,
            check=False,
        )
        impl_path.parent.mkdir(parents=True, exist_ok=True)
        if branch_check.returncode == 0:
            cur_tip = branch_check.stdout.strip().lower()
            if cur_tip != repo.base_sha.lower():
                raise TrialError(
                    "identity_mismatch",
                    f"Branch {workspace.branch} points to {cur_tip}",
                )
            self._run(
                ["worktree", "add", str(impl_path), workspace.branch],
                cwd=repo.primary_root,
            )
        else:
            self._run(
                [
                    "worktree",
                    "add",
                    "-b",
                    workspace.branch,
                    str(impl_path),
                    repo.base_sha,
                ],
                cwd=repo.primary_root,
            )

    def _verify_existing_worktree(
        self,
        impl_path: Path,
        repo: RepositoryIdentity,
        workspace: WorkspaceIdentity,
    ) -> None:
        try:
            toplevel, common_dir = get_git_repository_paths(impl_path)
        except Exception as exc:
            raise TrialError(
                "identity_mismatch", f"Existing path is not a git worktree: {impl_path}"
            ) from exc
        if (
            toplevel.resolve() != impl_path.resolve()
            or common_dir.resolve() != Path(repo.common_dir).resolve()
        ):
            raise TrialError(
                "identity_mismatch", "Existing worktree toplevel/common_dir mismatch"
            )
        branch_res = self._run(
            ["symbolic-ref", "-q", "HEAD"], cwd=str(impl_path), check=False
        )
        if (
            branch_res.returncode != 0
            or branch_res.stdout.strip() != f"refs/heads/{workspace.branch}"
        ):
            raise TrialError(
                "identity_mismatch",
                f"Existing worktree not on branch {workspace.branch}",
            )
        st = self._run(
            ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
            cwd=str(impl_path),
        )
        if st.stdout:
            self._raise_dirty_status(
                st.stdout,
                code="worktree_dirty",
                message=f"Existing worktree {impl_path} is dirty",
                kind=WorktreeKind.IMPLEMENTATION,
                root=str(impl_path),
            )

    def inspect(
        self, repo: RepositoryIdentity, workspace: WorkspaceIdentity
    ) -> WorkspaceSnapshot:
        return self._inspect_directory(
            workspace.implementation_path, repo.base_ref, repo.base_sha
        )

    def inspect_review(self, state: TrialState) -> WorkspaceSnapshot:
        return self._inspect_directory(
            state.workspace.review_path,
            state.repository.base_ref,
            state.repository.base_sha,
        )

    def _inspect_directory(
        self, dir_path: str, base_ref: str, fallback_base_sha: str
    ) -> WorkspaceSnapshot:
        head_res = self._run(["rev-parse", "HEAD"], cwd=dir_path)
        head_sha = head_res.stdout.strip().lower()

        base_tip_res = self._run(["rev-parse", base_ref], cwd=dir_path, check=False)
        base_tip_sha = (
            base_tip_res.stdout.strip().lower()
            if base_tip_res.returncode == 0
            else fallback_base_sha.lower()
        )

        branch_res = self._run(
            ["symbolic-ref", "-q", "HEAD"], cwd=dir_path, check=False
        )
        branch = (
            branch_res.stdout.strip().removeprefix("refs/heads/")
            if branch_res.returncode == 0
            else None
        )

        ls_res = self._run(["ls-files", "--stage", "-z"], cwd=dir_path)
        index_digest = hashlib.sha256(ls_res.stdout.encode("utf-8")).hexdigest()

        status_res = self._run(
            ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
            cwd=dir_path,
        )
        changes, untracked_paths = self._parse_porcelain_changes(status_res.stdout)
        content_digest = self._compute_content_digest(dir_path, untracked_paths)

        return WorkspaceSnapshot(
            head_sha=head_sha,
            base_tip_sha=base_tip_sha,
            index_digest=index_digest,
            content_digest=content_digest,
            branch=branch,
            changes=tuple(changes),
        )

    def _parse_porcelain_changes(
        self, raw_status: str
    ) -> tuple[list[Change], list[str]]:
        changes: list[Change] = []
        untracked: list[str] = []
        tokens = raw_status.split("\0")
        i = 0
        while i < len(tokens):
            token = tokens[i]
            if not token:
                i += 1
                continue
            status_code = token[:2]
            path = token[3:]
            old_path: str | None = None
            if ("R" in status_code or "C" in status_code) and i + 1 < len(tokens):
                old_path = tokens[i + 1]
                i += 1
            norm_status = status_code.strip()
            if norm_status == "??":
                untracked.append(path)
            changes.append(Change(status=norm_status, path=path, old_path=old_path))
            i += 1
        return changes, untracked

    def _raise_dirty_status(
        self,
        raw: str,
        *,
        code: str,
        message: str,
        kind: WorktreeKind,
        root: str,
    ) -> None:
        try:
            changes, _untracked = self._parse_porcelain_changes(raw)
        except Exception as exc:  # noqa: BLE001
            raise TrialError(code, message) from exc
        raise trial_error_with_dirty(
            code,
            message,
            DirtyWorkspace(kind=kind, root=root, changes=tuple(changes)),
        )

    def _compute_content_digest(self, dir_path: str, untracked_paths: list[str]) -> str:
        diff_res = self._run(
            ["diff", "--binary", "--no-ext-diff", "--no-textconv", "HEAD", "--"],
            cwd=dir_path,
            check=False,
        )
        tracked_diff_hash = hashlib.sha256(diff_res.stdout.encode("utf-8")).hexdigest()
        untracked_records: list[dict[str, str]] = []
        for p in sorted(untracked_paths):
            target = Path(dir_path) / p
            if target.is_symlink():
                untracked_records.append(
                    {"path": p, "kind": "symlink", "target": os.readlink(target)}
                )
            elif target.is_file():
                h = hashlib.sha256(target.read_bytes()).hexdigest()
                mode = "100755" if (target.stat().st_mode & 0o111) else "100644"
                untracked_records.append(
                    {"path": p, "kind": "file", "digest": h, "mode": mode}
                )
        return canonical_digest(
            {"tracked_diff": tracked_diff_hash, "untracked": untracked_records}
        )

    def stage_commit(self, state: TrialState) -> GitIntent:
        impl = state.workspace.implementation_path
        if not state.plan or not state.plan.write_paths:
            raise TrialError("out_of_scope", "Plan write_paths must be configured")
        allowed_paths = self._validate_write_paths(state.plan.write_paths)

        self._verify_workspace_branch(impl, state)
        cur_head = self._run(["rev-parse", "HEAD"], cwd=impl).stdout.strip().lower()
        if cur_head != state.head_sha.lower():
            raise TrialError(
                "head_changed",
                f"HEAD changed: expected {state.head_sha}, got {cur_head}",
            )

        snap = self.inspect(state.repository, state.workspace)
        if not snap.changes:
            raise TrialError("no_changes", "No changes to commit")
        self._check_index_staged(impl, state, snap)
        target_paths = self._collect_commit_targets(snap, allowed_paths)
        self.verify_commit_identity(impl)

        self._stage_commit_paths(impl, target_paths)
        tree_sha = self._run(["write-tree"], cwd=impl).stdout.strip().lower()

        return GitIntent(
            operation=GitOperation.COMMIT,
            pre_head_sha=state.head_sha.lower(),
            expected_tree_sha=tree_sha,
            target_sha=tree_sha,
            allowed_paths=tuple(sorted(target_paths)),
        )

    def _verify_workspace_branch(self, impl: str, state: TrialState) -> None:
        branch_res = self._run(["symbolic-ref", "-q", "HEAD"], cwd=impl, check=False)
        cur_branch = (
            branch_res.stdout.strip().removeprefix("refs/heads/")
            if branch_res.returncode == 0
            else None
        )
        expected = state.workspace.branch.removeprefix("refs/heads/")
        if cur_branch != expected:
            raise TrialError(
                "identity_mismatch",
                f"Workspace branch {cur_branch} != expected {expected}",
            )

    def _check_index_staged(
        self, impl: str, state: TrialState, snap: WorkspaceSnapshot
    ) -> None:
        ls_res = self._run(["ls-files", "--stage", "-z"], cwd=impl)
        current_index_digest = hashlib.sha256(ls_res.stdout.encode("utf-8")).hexdigest()
        diff_cached = self._run(
            ["diff-index", "--cached", "--name-status", "HEAD", "--"], cwd=impl
        ).stdout.strip()
        if diff_cached:
            current_ws_digest = workspace_digest(snap)
            if not (
                state.approved_index_digest
                and state.approved_index_digest == current_index_digest
                and state.approved_worktree_digest
                and state.approved_worktree_digest == current_ws_digest
            ):
                raise trial_error_with_dirty(
                    "worktree_dirty",
                    "Unapproved staged changes in index",
                    DirtyWorkspace(
                        kind=WorktreeKind.IMPLEMENTATION,
                        root=impl,
                        changes=snap.changes,
                    ),
                )

    def _stage_commit_paths(self, impl: str, target_paths: set[str]) -> None:
        paths_to_add: list[str] = []
        for p in sorted(target_paths):
            target = Path(impl) / p
            if target.is_symlink() or target.exists():
                paths_to_add.append(p)
            else:
                unmatch = self._run(
                    ["ls-files", "--error-unmatch", "--", p], cwd=impl, check=False
                )
                if unmatch.returncode == 0:
                    self._run(["add", "-u", "--", p], cwd=impl)
        if paths_to_add:
            self._run(["add", "--"] + paths_to_add, cwd=impl)

    def _collect_commit_targets(
        self, snap: WorkspaceSnapshot, allowed_paths: set[str]
    ) -> set[str]:
        target_paths: set[str] = set()
        for c in snap.changes:
            if c.old_path:
                if c.old_path not in allowed_paths:
                    raise TrialError(
                        "out_of_scope",
                        f"Rename source {c.old_path} not in approved write_paths",
                    )
                target_paths.add(c.old_path)
            if c.path not in allowed_paths:
                raise TrialError(
                    "out_of_scope", f"Path {c.path} not in approved write_paths"
                )
            target_paths.add(c.path)
        return target_paths

    @staticmethod
    def _quote_repo_path_for_hint(cwd: str) -> str:
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in cwd):
            return "<repo>"
        if os.name == "nt":
            return "'" + cwd.replace("'", "''") + "'"
        return shlex.quote(cwd)

    @classmethod
    def _format_missing_identity_message(cls, cwd: str, missing: list[str]) -> str:
        repo_arg = cls._quote_repo_path_for_hint(cwd)
        examples = {
            "user.name": f"  git -C {repo_arg} config --local user.name 'Your Name'",
            "user.email": (
                f"  git -C {repo_arg} config --local user.email 'you@example.com'"
            ),
        }
        lines = [
            "git user.name and user.email must be configured.",
            f"Missing: {', '.join(missing)}.",
            "Configure the repository with your own name and email:",
            *(examples[key] for key in missing),
            "Then retry the operation.",
        ]
        return "\n".join(lines)

    def verify_commit_identity(self, cwd: str) -> None:
        missing: list[str] = []
        for key in ("user.name", "user.email"):
            res = self._run(["config", key], cwd=cwd, check=False)
            if res.returncode == 0:
                if not res.stdout.strip():
                    missing.append(key)
            elif res.returncode == 1:
                missing.append(key)
            else:
                raise TrialError(
                    "repository_invalid",
                    f"Failed to read git config {key} (exit code {res.returncode})",
                )
        if missing:
            raise TrialError(
                "commit_identity_missing",
                self._format_missing_identity_message(cwd, missing),
            )

    def _validate_write_paths(self, write_paths: tuple[str, ...]) -> set[str]:
        cleaned: set[str] = set()
        for p in write_paths:
            if not isinstance(p, str) or not p.strip():
                raise TrialError("out_of_scope", "Write path must be nonempty")
            if (
                p.startswith(("/", "\\"))
                or ".." in p
                or "*" in p
                or "?" in p
                or "[" in p
            ):
                raise TrialError("out_of_scope", f"Write path invalid or glob: {p}")
            if p == ".git" or p.startswith(
                (".git/", ".git\\", ".orchestune/", ".orchestune\\")
            ):
                raise TrialError(
                    "out_of_scope", f"Write path touches reserved directory: {p}"
                )
            cleaned.add(p)
        return cleaned

    def finish_commit(self, state: TrialState, intent: GitIntent) -> str:
        impl = state.workspace.implementation_path
        self._verify_workspace_branch(impl, state)
        cur_head = self._run(["rev-parse", "HEAD"], cwd=impl).stdout.strip().lower()
        if cur_head != intent.pre_head_sha.lower():
            raise TrialError(
                "head_changed",
                f"HEAD changed: expected {intent.pre_head_sha}, got {cur_head}",
            )
        cur_tree = self._run(["write-tree"], cwd=impl).stdout.strip().lower()
        if intent.expected_tree_sha and cur_tree != intent.expected_tree_sha.lower():
            raise TrialError(
                "head_changed",
                f"Index tree {cur_tree} != expected {intent.expected_tree_sha}",
            )

        goal = state.plan.goal if state.plan and state.plan.goal else "implement"
        commit_msg = f"trial({state.trial_id[:8]}): {goal}\n\nOrchestune-Trial: {state.trial_id}\n"
        self._run(["commit", "-m", commit_msg], cwd=impl)
        return self._run(["rev-parse", "HEAD"], cwd=impl).stdout.strip().lower()

    def reconcile_commit(self, state: TrialState, intent: GitIntent) -> str | None:
        impl = state.workspace.implementation_path
        self._verify_workspace_branch(impl, state)
        cur_head = self._run(["rev-parse", "HEAD"], cwd=impl).stdout.strip().lower()
        if cur_head == intent.pre_head_sha.lower():
            return None

        parent = (
            self._run(["rev-parse", "HEAD^1"], cwd=impl, check=False)
            .stdout.strip()
            .lower()
        )
        if parent != intent.pre_head_sha.lower():
            raise TrialError(
                "head_changed",
                f"Commit parent {parent} != pre_head {intent.pre_head_sha}",
            )

        commit_tree = (
            self._run(["rev-parse", "HEAD^{tree}"], cwd=impl).stdout.strip().lower()
        )
        if intent.expected_tree_sha and commit_tree != intent.expected_tree_sha.lower():
            raise TrialError(
                "head_changed",
                f"Commit tree {commit_tree} != expected {intent.expected_tree_sha}",
            )

        msg = self._run(["log", "-1", "--format=%B"], cwd=impl).stdout
        if f"Orchestune-Trial: {state.trial_id}" not in msg:
            raise TrialError(
                "head_changed", "Commit message missing Orchestune-Trial trailer"
            )

        diff_tree_raw = self._run(
            ["diff-tree", "-z", "--no-commit-id", "--name-only", "-r", "HEAD"],
            cwd=impl,
        ).stdout
        diff_tree = [p for p in diff_tree_raw.split("\0") if p]
        allowed = set(intent.allowed_paths)
        for p in diff_tree:
            if p and p not in allowed:
                raise TrialError(
                    "head_changed", f"Commit diff path {p} not in allowed_paths"
                )

        st = self._run(
            ["status", "--porcelain=v1", "-z", "--untracked-files=all"], cwd=impl
        ).stdout
        if st:
            raise TrialError("head_changed", "Worktree is dirty after commit")
        return cur_head

    def prepare_review(self, state: TrialState) -> None:
        review_path = Path(state.workspace.review_path)
        if not review_path.exists():
            review_path.parent.mkdir(parents=True, exist_ok=True)
            self._run(
                ["worktree", "add", "--detach", str(review_path), state.head_sha],
                cwd=state.repository.primary_root,
            )
            return

        try:
            toplevel, common_dir = get_git_repository_paths(review_path)
        except Exception as exc:
            raise TrialError(
                "identity_mismatch", "Review path is not a git worktree"
            ) from exc
        if (
            toplevel.resolve() != review_path.resolve()
            or common_dir.resolve() != Path(state.repository.common_dir).resolve()
        ):
            raise TrialError("identity_mismatch", "Review worktree identity mismatch")

        st = self._run(
            ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
            cwd=str(review_path),
        ).stdout
        if st:
            self._raise_dirty_status(
                st,
                code="worktree_dirty",
                message="Review worktree is dirty",
                kind=WorktreeKind.REVIEW,
                root=str(review_path),
            )
        self._run(["switch", "--detach", state.head_sha], cwd=str(review_path))

    def diff(self, state: TrialState) -> str:
        res = self._run(
            [
                "diff",
                "--binary",
                "--no-ext-diff",
                "--no-textconv",
                state.repository.base_sha,
                state.head_sha,
                "--",
            ],
            cwd=state.workspace.implementation_path,
        )
        return res.stdout

    def commits(self, state: TrialState) -> tuple[CommitInfo, ...]:
        if state.repository.base_sha.lower() == state.head_sha.lower():
            return ()
        res = self._run(
            [
                "log",
                "--reverse",
                "--format=%H%x00%s",
                f"{state.repository.base_sha}..{state.head_sha}",
                "--",
            ],
            cwd=state.workspace.implementation_path,
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return ()
        items: list[CommitInfo] = []
        for line in res.stdout.splitlines():
            if "\x00" not in line:
                continue
            sha, subj = line.split("\x00", 1)
            items.append(CommitInfo(sha=sha.strip(), subject=subj.strip()))
        return tuple(items)

    def working_diff(self, state: TrialState) -> str:
        impl = state.workspace.implementation_path
        diff_res = self._run(
            ["diff", "--binary", "--no-ext-diff", "--no-textconv", "HEAD", "--"],
            cwd=impl,
            check=False,
        )
        status_res = self._run(
            ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
            cwd=impl,
        )
        _, untracked = self._parse_porcelain_changes(status_res.stdout)
        lines = [diff_res.stdout]
        if untracked:
            lines.append("\n--- Untracked files ---")
            for p in sorted(untracked):
                full = Path(impl) / p
                size = full.stat().st_size if full.exists() else 0
                lines.append(f"Untracked: {p} ({size} bytes)")
        return "\n".join(lines)

    def includes_head(self, state: TrialState) -> bool:
        res = self._run(
            ["merge-base", "--is-ancestor", state.head_sha, state.repository.base_ref],
            cwd=state.repository.primary_root,
            check=False,
        )
        if res.returncode == 0:
            return True
        if res.returncode == 1:
            return False
        raise TrialError(
            "repository_invalid",
            f"merge-base check failed with returncode {res.returncode}",
        )
