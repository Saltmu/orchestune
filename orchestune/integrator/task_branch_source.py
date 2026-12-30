from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from orchestune.branch_naming import (
    CLOUD_ROUTINE_TASK_BRANCH_PREFIX,
    build_task_branch_name,
)
from orchestune.forge import Forge
from orchestune.infra.git_cli import fetch_remote_branch, resolve_commit_sha, run_git
from orchestune.issue_parsing import effective_parent_number
from orchestune.merge_evidence import identity_status, is_after_reopen
from orchestune.models import PrRecord, Task
from orchestune.task_branch_resolution import (
    BranchCapability,
    CanonicalBranchState,
    ResolutionSource,
    TaskBranchResolution,
    TaskBranchResolver,
    is_commit_oid,
    probe_canonical_state,
)
from orchestune.validation import validate_ref_name


class MergedPrRecoveryLookupError(Exception):
    """Merged-PR recovery re-query could not be completed (lookup unknown)."""


class TaskBranchSource:
    """Fetches task branches and resolves canonical branch states for integration."""

    def __init__(
        self,
        repository_root: Path,
        forge: Forge,
        branch_resolver: TaskBranchResolver,
    ) -> None:
        self.repository_root = repository_root
        self.forge = forge
        self.branch_resolver = branch_resolver
        self._resolve_cache: dict[
            tuple[int, str, str],
            tuple[TaskBranchResolution, bool, str | None, str],
        ] = {}
        self._fetched_tips: dict[str, str] = {}

    def clear_cache(self) -> None:
        """Reset cycle-scoped branch resolution and fetched-tip caches."""
        self._resolve_cache.clear()
        self._fetched_tips.clear()

    def prefetch_branches(self, branches: Sequence[str]) -> None:
        """未取得の候補ブランチを単一の `git fetch` でまとめて取得し `_fetched_tips` を温める。"""
        unique: list[str] = []
        seen: set[str] = set()
        for branch in branches:
            if not branch or branch in seen or branch in self._fetched_tips:
                continue
            try:
                validate_ref_name(branch)
            except ValueError:
                continue
            seen.add(branch)
            unique.append(branch)
        if not unique:
            return
        refspecs = [
            f"+refs/heads/{branch}:refs/remotes/origin/{branch}" for branch in unique
        ]
        try:
            result = run_git(
                ["fetch", "--no-tags", "origin", *refspecs],
                cwd=self.repository_root,
                check=False,
            )
        except OSError:
            return
        if result.returncode != 0:
            return
        for branch in unique:
            try:
                sha = resolve_commit_sha(self.repository_root, f"origin/{branch}")
            except (subprocess.CalledProcessError, ValueError, OSError):
                continue
            if sha:
                self._fetched_tips[branch] = sha

    def prefetch_tasks(
        self, tasks: Sequence[Task], *, base_branch: str | None = None
    ) -> None:
        branches = [
            branch
            for task in tasks
            if (
                base_branch is None
                or (task.issue_number, task.subtask_id, base_branch)
                not in self._resolve_cache
            )
            and (branch := build_task_branch_name(task.issue_number, task.subtask_id))
            not in self._fetched_tips
        ]
        if len(branches) >= 2:
            self.prefetch_branches(branches)

    def fetch_task_branch(
        self, branch_name: str, base_branch: str
    ) -> tuple[bool, bool, str | None, str]:
        """Fetch remote task branch into remote-tracking ref.

        Returns `(success, already_merged, source_sha, error_message)`.
        """
        # actions/checkout のデフォルト（単一ブランチの浅いclone）では
        # `origin/{branch_name}` のremote-trackingブランチが存在しないため、
        # refspecを明示してfetchしないと後続のmergeが常に
        # 「not something we can merge」で失敗する（内容衝突ではない）。
        try:
            remote_ref = fetch_remote_branch(self.repository_root, branch_name)
            return True, False, resolve_commit_sha(self.repository_root, remote_ref), ""
        except (subprocess.CalledProcessError, ValueError, OSError) as e:
            # GitHub上の現在のbranch tip SHAがbaseに含まれると証明できた
            # 場合だけ統合済みとして扱う。同名branchの過去PRだけでは、
            # branch再利用後の新commitを見落とすため根拠にしない。
            # branch削除/API障害を含む不確実なケースはfail closedにする。
            base_branch_name = base_branch.removeprefix("origin/")
            try:
                source_sha = self.forge.get_current_branch_tip_sha_if_merged_into(
                    branch_name, base_branch_name
                )
            except Exception as lookup_error:  # noqa: BLE001 - boundary: report unverifiable branch source and refuse to treat it as merged
                source_sha = None
                print(
                    "Warning: Failed to verify whether "
                    f"{branch_name} was merged into {base_branch_name}: "
                    f"{lookup_error}",
                    file=sys.stderr,
                )

            if source_sha is not None:
                print(
                    f"[Integrator] Branch {branch_name} could not be "
                    "fetched, but its current remote tip is contained "
                    f"in {base_branch_name}. "
                    "Skipping integration merge."
                )
                return True, True, source_sha, ""

            fetch_error = getattr(e, "stderr", None) or str(e)
            return False, False, None, f"Failed to fetch branch: {fetch_error}"

    def fetch_branch_tip(self, branch_name: str) -> tuple[str | None, str]:
        cached = self._fetched_tips.get(branch_name)
        if cached is not None:
            return cached, ""
        try:
            remote_ref = fetch_remote_branch(self.repository_root, branch_name)
            sha = resolve_commit_sha(self.repository_root, remote_ref)
        except (subprocess.CalledProcessError, ValueError, OSError) as error:
            detail = getattr(error, "stderr", None) or str(error)
            return None, f"Failed to fetch branch: {detail}"
        if sha is not None:
            self._fetched_tips[branch_name] = sha
        return sha, ""

    def canonical_state(self, canonical_branch: str) -> CanonicalBranchState:
        state = probe_canonical_state(canonical_branch, self.forge.branch_exists)
        if state is CanonicalBranchState.INDETERMINATE:
            print(
                "Warning: canonical branch state is indeterminate for "
                f"{canonical_branch}",
                file=sys.stderr,
            )
        return state

    def already_merged_canonical(
        self, resolution: TaskBranchResolution, base_branch: str
    ) -> str | None:
        try:
            return self.forge.get_current_branch_tip_sha_if_merged_into(
                resolution.canonical_branch, base_branch.removeprefix("origin/")
            )
        except Exception as error:  # noqa: BLE001 - boundary: report canonical branch lookup failure and return unknown
            print(
                "Warning: failed to verify canonical branch containment for "
                f"{resolution.canonical_branch}: {error}",
                file=sys.stderr,
            )
            return None

    def resolve_and_fetch(
        self, task: Task, base_branch: str
    ) -> tuple[TaskBranchResolution | None, bool, str | None, str]:
        key = (task.issue_number, task.subtask_id, base_branch)
        cached = self._resolve_cache.get(key)
        if cached is not None:
            return cached
        resolution, already_merged, source_sha, error = (
            self._resolve_and_fetch_uncached(task, base_branch)
        )
        if resolution is not None and source_sha is not None:
            self._resolve_cache[key] = (
                resolution,
                already_merged,
                source_sha,
                error,
            )
        return resolution, already_merged, source_sha, error

    def _resolve_and_fetch_uncached(
        self, task: Task, base_branch: str
    ) -> tuple[TaskBranchResolution | None, bool, str | None, str]:
        canonical = build_task_branch_name(task.issue_number, task.subtask_id)
        source_sha, fetch_error = self.fetch_branch_tip(canonical)
        if source_sha is not None:
            resolution = self.branch_resolver.resolve(
                task.issue_number, task.subtask_id, CanonicalBranchState.PRESENT
            )
            return resolution, False, source_sha, ""

        state = self.canonical_state(canonical)
        if state is CanonicalBranchState.INDETERMINATE:
            return (
                None,
                False,
                None,
                f"Canonical branch state indeterminate: {fetch_error}",
            )
        resolution = self.branch_resolver.resolve(
            task.issue_number, task.subtask_id, state
        )
        if state is CanonicalBranchState.PRESENT:
            merged_sha = self.already_merged_canonical(resolution, base_branch)
            if merged_sha is not None:
                return resolution, True, merged_sha, ""
            return None, False, None, fetch_error
        if not resolution.allows(BranchCapability.FETCH_MERGE):
            legacy = self._fetch_legacy_branch(task, canonical)
            if legacy is not None:
                return legacy
            if not self.branch_resolver.has_verified_candidate(
                task.issue_number, task.subtask_id
            ):
                merged = self._verified_already_merged_absent_branch(
                    task, canonical, base_branch
                )
                if merged is not None:
                    return merged
            return None, False, None, f"No unique verified fallback PR: {fetch_error}"

        rechecked = self.canonical_state(canonical)
        if rechecked is CanonicalBranchState.PRESENT:
            return None, False, None, "Canonical branch appeared before fallback fetch"
        if rechecked is CanonicalBranchState.INDETERMINATE:
            return None, False, None, "Canonical branch recheck is indeterminate"
        fallback_sha, fallback_error = self.fetch_branch_tip(resolution.branch_name)
        if fallback_sha is None:
            return None, False, None, fallback_error
        return resolution, False, fallback_sha, ""

    def _verified_parent_base(self, task: Task, base_branch: str) -> str | None:
        base_name = base_branch.removeprefix("origin/")
        try:
            issue = self.forge.get_issue(task.issue_number)
        except Exception as error:  # noqa: BLE001 - boundary: fail closed on issue lookup failure
            print(
                f"Warning: failed to load issue #{task.issue_number} for merged PR check: {error}",
                file=sys.stderr,
            )
            return None
        if issue is None:
            return None
        actual_parent = effective_parent_number(issue)
        if actual_parent is None or base_name != f"parent/issue-{actual_parent}":
            return None
        return base_name

    def _validate_merged_pr_candidate(
        self,
        pr: PrRecord,
        *,
        task: Task,
        base_name: str,
        get_reopened_at: Callable[[], tuple[str | None, bool]],
    ) -> tuple[PrRecord | None, bool]:
        if pr.state.upper() != "MERGED" or pr.base_ref != base_name:
            return None, False
        identity = identity_status(pr, task.issue_number, task.subtask_id)
        if identity == "none":
            return None, False
        if identity in ("conflict", "unknown"):
            return None, True
        if pr.is_cross_repository is None:
            return None, True
        if pr.is_cross_repository is not False:
            return None, False
        if not pr.merged_at or not is_commit_oid(pr.merge_commit_oid):
            return None, True
        reopened_at, reopen_ok = get_reopened_at()
        if not reopen_ok:
            return None, True
        after_reopen = is_after_reopen(pr.merged_at, reopened_at)
        if after_reopen is None or is_after_reopen(pr.merged_at, pr.merged_at) is None:
            return None, True
        if not after_reopen:
            return None, False
        try:
            reachable = self.forge.is_merge_commit_reachable_from(
                pr.merge_commit_oid, base_name
            )
        except Exception:  # noqa: BLE001 - boundary: fail closed on reachability lookup error
            return None, True
        return (pr, False) if reachable else (None, False)

    def _legacy_branch_absent(self, task: Task, canonical: str) -> bool:
        legacy = build_task_branch_name(
            task.issue_number,
            task.subtask_id,
            prefix=CLOUD_ROUTINE_TASK_BRANCH_PREFIX,
        )
        return (
            legacy == canonical
            or self.canonical_state(legacy) is CanonicalBranchState.ABSENT
        )

    def _pr_head_branch_absent(self, task: Task, canonical: str, head_ref: str) -> bool:
        legacy = build_task_branch_name(
            task.issue_number,
            task.subtask_id,
            prefix=CLOUD_ROUTINE_TASK_BRANCH_PREFIX,
        )
        return (
            head_ref in (canonical, legacy)
            or self.canonical_state(head_ref) is CanonicalBranchState.ABSENT
        )

    def _reopened_at_provider(
        self, issue_number: int
    ) -> Callable[[], tuple[str | None, bool]]:
        cache: list[tuple[str | None, bool]] = []

        def get_reopened_at() -> tuple[str | None, bool]:
            if not cache:
                try:
                    cache.append(
                        (self.forge.get_issue_last_reopened_at(issue_number), True)
                    )
                except Exception:  # noqa: BLE001 - boundary: fail closed on reopen lookup failure
                    cache.append((None, False))
            return cache[0]

        return get_reopened_at

    def _verified_already_merged_absent_branch(
        self, task: Task, canonical: str, base_branch: str
    ) -> tuple[TaskBranchResolution, bool, str | None, str] | None:
        if not self._legacy_branch_absent(task, canonical):
            return None
        base_name = self._verified_parent_base(task, base_branch)
        if base_name is None:
            return None
        try:
            prs = self.forge.list_merged_prs_for_base(base_name)
        except Exception as error:  # noqa: BLE001 - boundary: fail closed on merged PR listing failure
            print(
                f"Warning: failed to list merged PRs for {base_name}: {error}",
                file=sys.stderr,
            )
            return None

        get_reopened_at = self._reopened_at_provider(task.issue_number)

        verified: list[PrRecord] = []
        for pr in prs:
            candidate, uncertain = self._validate_merged_pr_candidate(
                pr,
                task=task,
                base_name=base_name,
                get_reopened_at=get_reopened_at,
            )
            if uncertain:
                return None
            if candidate is not None:
                verified.append(candidate)

        if not verified:
            return None
        best_pr = max(verified, key=lambda pr: (pr.merged_at, pr.number))
        if self.canonical_state(canonical) is not CanonicalBranchState.ABSENT:
            return None
        if not self._pr_head_branch_absent(task, canonical, best_pr.head_ref):
            return None
        resolution = TaskBranchResolution(
            issue_number=task.issue_number,
            canonical_branch=canonical,
            branch_name=best_pr.head_ref,
            source=ResolutionSource.PR_FALLBACK,
            canonical_state=CanonicalBranchState.ABSENT,
            pr=best_pr,
        )
        return resolution, True, best_pr.merge_commit_oid, ""

    def recover_merged_child_pr(
        self,
        task: Task,
        base_branch: str,
        *,
        branch_name: str,
        merge_commit_oid: str,
    ) -> PrRecord | None:
        """#2435: 再起動でresolutionが欠けた復旧証明の元PRを一意に復元する。

        保存済みブランチ名とマージOIDの両方に一致する検証済みMERGED PRが
        ちょうど1件のときだけ返す。欠落・曖昧はNone（fail closed）、
        照会自体ができない場合は MergedPrRecoveryLookupError。
        """
        base_name = self._verified_parent_base(task, base_branch)
        if base_name is None:
            return None
        try:
            prs = self.forge.list_merged_prs_for_base(base_name)
        except Exception as error:  # noqa: BLE001 - boundary: surface lookup failure as unknown, never as absence
            raise MergedPrRecoveryLookupError(
                f"failed to list merged PRs for {base_name}: {error}"
            ) from error
        get_reopened_at = self._reopened_at_provider(task.issue_number)
        matches: list[PrRecord] = []
        for pr in prs:
            if pr.head_ref != branch_name or pr.merge_commit_oid != merge_commit_oid:
                continue
            candidate, uncertain = self._validate_merged_pr_candidate(
                pr,
                task=task,
                base_name=base_name,
                get_reopened_at=get_reopened_at,
            )
            if uncertain:
                return None
            if candidate is not None:
                matches.append(candidate)
        return matches[0] if len(matches) == 1 else None

    def _fetch_legacy_branch(
        self, task: Task, canonical: str
    ) -> tuple[TaskBranchResolution, bool, str | None, str] | None:
        """#2065: 旧prefixのブランチがoriginに残っている場合の直接fetch。

        PRが閉じている/無い `status:done` タスクではresolverに候補が
        入らないため、canonical不在が確定した後に限り旧名を試す。
        """
        legacy = build_task_branch_name(
            task.issue_number,
            task.subtask_id,
            prefix=CLOUD_ROUTINE_TASK_BRANCH_PREFIX,
        )
        if legacy == canonical:
            return None
        legacy_sha, _error = self.fetch_branch_tip(legacy)
        if legacy_sha is None:
            return None
        if self.canonical_state(canonical) is not CanonicalBranchState.ABSENT:
            return None
        resolution = TaskBranchResolution(
            issue_number=task.issue_number,
            canonical_branch=canonical,
            branch_name=legacy,
            source=ResolutionSource.LEGACY_FALLBACK,
            canonical_state=CanonicalBranchState.ABSENT,
            pr=None,
        )
        return resolution, False, legacy_sha, ""
