"""Rebase/Sync Phase コーディネーター。

外部ブランチ・PRとのfootprint衝突検知によるロック同期、および
`--parent-issue`指定時の親ブランチ検証・作成を担う。
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.locks import (
    NOTICE_KIND_EXTERNAL_LOCK,
    ExternalLockScanResult,
    LockDependencyView,
    _completed_dependency_candidates,
    _is_ineligible_for_external_lock,
    _strip_remote_prefix,
    render_external_lock_notice,
    render_external_lock_release_notice,
    scan_external_locks,
)
from orchestune.dispatch.parent_lock_evidence import (
    collect_parent_managed_lock_evidence,
)
from orchestune.forge import Forge
from orchestune.infra.git_cli import (
    branch_changed_files,
    ensure_parent_branch,
    list_remote_branches,
    run_git,
)
from orchestune.issue_notice import post_notice_if_changed
from orchestune.issue_parsing import is_epic_issue
from orchestune.labels import StatusLabel
from orchestune.ledger.run_state import MAX_PENDING_LOCK_RELEASE_NOTICES, RunState
from orchestune.lock_contracts import (
    MANAGED_REF_KIND_PARENT_FINAL,
    CompletedDependencyBranchEvidence,
    ParentManagedRefDiagnostic,
    is_valid_commit_sha,
)
from orchestune.models import PrRecord
from orchestune.task_metadata import TaskMetadata

if TYPE_CHECKING:
    from orchestune.dispatch.io_ports import GitBranchPort

logger = logging.getLogger(__name__)

_MAX_BRANCH_DIFF_CACHE_ENTRIES = 256
_BRANCH_CHANGED_FILES_CACHE: OrderedDict[tuple[str, str, str], tuple[str, ...]] = (
    OrderedDict()
)
_EXTERNAL_LOCK_NOTICE_TTL_SECONDS = 300.0
_EXTERNAL_LOCK_NOTICE_CACHE: dict[int, tuple[str, float]] = {}


def _clear_branch_diff_cache() -> None:
    _BRANCH_CHANGED_FILES_CACHE.clear()


def _resolve_ref_shas(refs: Sequence[str]) -> dict[str, str]:
    if not refs:
        return {}
    try:
        res = run_git(["rev-parse", *refs], cwd=None, check=False)
    except Exception:  # noqa: BLE001 - cache bypass on git failure
        return {}
    if res.returncode != 0:
        return {}
    lines = [line.strip().lower() for line in res.stdout.splitlines() if line.strip()]
    if len(lines) != len(refs):
        return {}
    return dict(zip(refs, lines, strict=True))


def _cached_branch_changed_files(
    branch: str,
    origin_main_sha: str | None,
    branch_sha: str | None,
    *,
    branch_port: GitBranchPort | None = None,
) -> tuple[str, ...] | None:
    if origin_main_sha and branch_sha:
        key = (branch, origin_main_sha, branch_sha)
        if key in _BRANCH_CHANGED_FILES_CACHE:
            _BRANCH_CHANGED_FILES_CACHE.move_to_end(key)
            return _BRANCH_CHANGED_FILES_CACHE[key]
    changed_files_fn = (
        branch_port.branch_changed_files
        if branch_port is not None
        else branch_changed_files
    )
    changed_files = changed_files_fn(branch)
    if changed_files is None:
        return None
    result = tuple(changed_files)
    if origin_main_sha and branch_sha:
        key = (branch, origin_main_sha, branch_sha)
        _BRANCH_CHANGED_FILES_CACHE[key] = result
        _BRANCH_CHANGED_FILES_CACHE.move_to_end(key)
        if len(_BRANCH_CHANGED_FILES_CACHE) > _MAX_BRANCH_DIFF_CACHE_ENTRIES:
            _BRANCH_CHANGED_FILES_CACHE.popitem(last=False)
    return result


def _is_base_or_parent_branch(branch_name: str) -> bool:
    name = _strip_remote_prefix(branch_name)
    if name in {"main", "master", "HEAD"} or name.endswith("/HEAD"):
        return True
    if name.startswith("parent/issue-"):
        return True
    return False


def _collect_completed_dependency_evidence(
    tasks: list[TaskMetadata],
    view: LockDependencyView,
    observed_branches: set[str],
    forge: Forge | None,
    parent_issue_number: int | None,
    *,
    merged_tip_cache: dict[tuple[str, str], str | None] | None = None,
) -> dict[tuple[int, int], CompletedDependencyBranchEvidence]:
    """Read current-tip containment once per observed (head, base) in this scan."""
    if forge is None or parent_issue_number is None:
        return {}
    base = f"parent/issue-{parent_issue_number}"
    tip_cache = {} if merged_tip_cache is None else merged_tip_cache
    evidence = {}
    for task in tasks:
        candidates = _completed_dependency_candidates(task, view, parent_issue_number)
        for dep_issue, branch in candidates.items():
            if branch not in observed_branches:
                continue
            key = (branch, base)
            if key not in tip_cache:
                tip_cache[key] = None
                try:
                    sha = forge.get_current_branch_tip_sha_if_merged_into(branch, base)
                except Exception as error:  # noqa: BLE001 - boundary: preserve safe rebase outcome when Git resolution or cleanup fails
                    logger.warning("swallowed broad exception: %s", error)
                    continue
                if isinstance(sha, str) and re.fullmatch(r"[0-9a-fA-F]{40}", sha):
                    tip_cache[key] = sha
            if (sha := tip_cache[key]) is not None:
                evidence[(task.issue_number, dep_issue)] = (
                    CompletedDependencyBranchEvidence(branch, base, sha)
                )
    return evidence


def _confirmed_completed_issue_numbers(
    tasks: Iterable[TaskMetadata],
    view: LockDependencyView,
) -> frozenset[int]:
    checker = getattr(view, "is_completion_confirmed", None)
    if not callable(checker):
        return frozenset()
    return frozenset(task.issue_number for task in tasks if checker(task.issue_number))


def _collect_remote_branch_footprints(
    bare_branches: Sequence[str],
    observed_ref_shas: Mapping[str, str],
    *,
    branch_port: GitBranchPort | None = None,
) -> list[tuple[str, tuple[str, ...] | None]]:
    # #245: 差分取得不能(None)はtupleへ潰さずそのまま渡し、
    # scan_external_locks側でfail closed（lock維持・新規lock）に判定させる。
    if not bare_branches:
        return []
    ref_shas: dict[str, str] = {}
    missing = []
    for ref in dict.fromkeys(["origin/main", *bare_branches]):
        sha = observed_ref_shas.get(_strip_remote_prefix(ref))
        if sha and is_valid_commit_sha(sha):
            ref_shas[ref] = sha
        else:
            missing.append(ref)
    if missing:
        ref_shas.update(
            (ref, sha)
            for ref, sha in _resolve_ref_shas(missing).items()
            if is_valid_commit_sha(sha)
        )
    origin_main_sha = ref_shas.get("origin/main")
    return [
        (
            _strip_remote_prefix(branch),
            _cached_branch_changed_files(
                branch,
                origin_main_sha,
                ref_shas.get(branch),
                branch_port=branch_port,
            ),
        )
        for branch in bare_branches
    ]


def _resolve_observed_ref_shas(
    refs: Sequence[str], *, branch_port: GitBranchPort | None = None
) -> dict[str, str]:
    """Resolve current commit SHAs for remote refs without failing on one bad ref."""
    if not refs:
        return {}
    resolver = (
        getattr(branch_port, "resolve_ref_shas", None)
        if branch_port is not None
        else None
    )
    if callable(resolver):
        raw = resolver(refs)
        return {
            ref: sha.lower()
            for ref, sha in raw.items()
            if isinstance(ref, str) and is_valid_commit_sha(sha)
        }
    try:
        res = run_git(
            [
                "for-each-ref",
                "--format=%(refname:short)\t%(objectname)",
                "refs/remotes/origin",
            ],
            cwd=None,
            check=False,
        )
    except Exception:  # noqa: BLE001 - boundary: fail closed when git ref lookup fails
        return {}
    if res.returncode != 0:
        return {}
    by_ref: dict[str, str] = {}
    for line in res.stdout.splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2 and is_valid_commit_sha(parts[1].strip()):
            by_ref[parts[0].strip()] = parts[1].strip().lower()
    return {ref: by_ref[ref] for ref in refs if ref in by_ref}


def _pr_covered_head_refs(
    prs: Sequence[PrRecord], observed_ref_shas: Mapping[str, str]
) -> set[str]:
    """PR heads that accurately represent an upstream remote branch.

    Cross-repository (fork) PRs and open PRs whose recorded head SHA lags behind
    an observed remote ref tip do not suppress scanning the remote branch itself.
    """
    covered: set[str] = set()
    for pr in prs:
        if pr.is_cross_repository is True:
            continue
        obs = observed_ref_shas.get(pr.head_ref)
        if (
            obs
            and is_valid_commit_sha(pr.head_sha)
            and obs.lower() != pr.head_sha.lower()
        ):
            continue
        covered.add(pr.head_ref)
    return covered


def _log_parent_lock_diagnostics(diagnostics: Sequence[object]) -> None:
    for diag in diagnostics:
        logger.info(
            "external-lock kept parent=%s target=%s kind=%s reason=%s detail=%s",
            getattr(diag, "parent_issue_number", None),
            getattr(diag, "target", None),
            getattr(diag, "kind", None),
            getattr(diag, "reason", None),
            getattr(diag, "detail", ""),
        )


def _bare_remote_branches(
    remote_branch_names: Sequence[str],
    prs: Sequence[PrRecord],
    observed_ref_shas: Mapping[str, str],
    active_branches: Collection[str],
) -> list[str]:
    pr_head_refs = _pr_covered_head_refs(prs, observed_ref_shas)
    return [
        b
        for b in remote_branch_names
        if _strip_remote_prefix(b) not in pr_head_refs
        and _strip_remote_prefix(b) not in active_branches
        and not _is_base_or_parent_branch(b)
    ]


def _collect_lock_evidences(
    all_tasks: list[TaskMetadata],
    completed_issues: frozenset[int],
    prs: list[PrRecord],
    observed_branches: set[str],
    observed_ref_shas: Mapping[str, str],
    active_branches: Sequence[str],
    *,
    view: LockDependencyView,
    forge: Forge | None,
    parent_issue_number: int | None,
):
    merged_tip_cache: dict[tuple[str, str], str | None] = {}
    dep_evidence = _collect_completed_dependency_evidence(
        [t for t in all_tasks if t.issue_number not in completed_issues],
        view,
        observed_branches | {pr.head_ref for pr in prs},
        forge,
        parent_issue_number,
        merged_tip_cache=merged_tip_cache,
    )
    parent_managed = collect_parent_managed_lock_evidence(
        all_tasks,
        prs,
        observed_branches,
        observed_ref_shas,
        forge,
        parent_issue_number=parent_issue_number,
        completed_issue_numbers=completed_issues,
        active_branches=active_branches,
        merged_tip_cache=merged_tip_cache,
    )
    _log_parent_lock_diagnostics(parent_managed.diagnostics)
    return dep_evidence, parent_managed


def _observed_remote_ref_shas(
    remote_branch_names: Sequence[str],
    has_eligible: bool,
    branch_port: GitBranchPort | None,
) -> dict[str, str]:
    if not has_eligible or not remote_branch_names:
        return {}
    return {
        _strip_remote_prefix(ref): sha
        for ref, sha in _resolve_observed_ref_shas(
            remote_branch_names, branch_port=branch_port
        ).items()
    }


def _parent_final_head_sha_mismatches(
    diagnostics: Sequence[ParentManagedRefDiagnostic],
) -> tuple[ParentManagedRefDiagnostic, ...]:
    return tuple(
        diag
        for diag in diagnostics
        if diag.kind == MANAGED_REF_KIND_PARENT_FINAL
        and diag.reason == "head_sha_mismatch"
    )


def _format_mismatch_summary(
    mismatches: Sequence[ParentManagedRefDiagnostic],
) -> str:
    return "; ".join(
        f"parent={d.parent_issue_number} target={d.target} {d.detail}".strip()
        for d in mismatches
    )


def _scan_external_locks_once(
    tasks_by_issue: Mapping[int, TaskMetadata],
    prs: list[PrRecord],
    run_state: RunState,
    *,
    view: LockDependencyView,
    forge: Forge | None = None,
    parent_issue_number: int | None = None,
    branch_port: GitBranchPort | None = None,
) -> tuple[ExternalLockScanResult, dict[str, str]]:
    remote_branches = (
        branch_port.list_remote_branches() if branch_port else list_remote_branches()
    )
    active_branches = [aw.core.branch for aw in run_state.active_worktrees.values()]
    all_tasks = list(tasks_by_issue.values())
    completed = _confirmed_completed_issue_numbers(all_tasks, view)
    has_eligible = any(
        not _is_ineligible_for_external_lock(t, completed) for t in all_tasks
    )
    ref_shas = _observed_remote_ref_shas(remote_branches, has_eligible, branch_port)
    bare = _bare_remote_branches(remote_branches, prs, ref_shas, active_branches)
    ev, parent_ev = (
        _collect_lock_evidences(
            all_tasks,
            completed,
            prs,
            {_strip_remote_prefix(b) for b in remote_branches},
            ref_shas,
            active_branches,
            view=view,
            forge=forge,
            parent_issue_number=parent_issue_number,
        )
        if has_eligible
        else ({}, None)
    )
    result = scan_external_locks(
        all_tasks,
        _collect_remote_branch_footprints(bare, ref_shas, branch_port=branch_port),
        prs,
        active_branches,
        view,
        completed_dependency_evidence=ev,
        completed_issue_numbers=completed,
        parent_managed_evidence=parent_ev,
    )
    return result, ref_shas


def _missing_parent_ref_shas(
    mismatches: Sequence[ParentManagedRefDiagnostic],
    observed_ref_shas: Mapping[str, str],
) -> list[str]:
    missing: list[str] = []
    for diag in mismatches:
        parent_branch = f"parent/issue-{diag.parent_issue_number}"
        if not is_valid_commit_sha(observed_ref_shas.get(parent_branch)):
            missing.append(parent_branch)
    return sorted(dict.fromkeys(missing))


def _finalize_parent_final_retry(
    initial_result: ExternalLockScanResult,
    retried: ExternalLockScanResult,
    refreshed_shas: Mapping[str, str],
    mismatches: Sequence[ParentManagedRefDiagnostic],
    initial_summary: str,
) -> ExternalLockScanResult:
    missing_refs = _missing_parent_ref_shas(mismatches, refreshed_shas)
    if missing_refs:
        logger.warning(
            "external-lock retry=refetch_failed phase=ref_shas missing=%s "
            "initial_mismatches=[%s]",
            missing_refs,
            initial_summary,
        )
        return initial_result
    remaining = _parent_final_head_sha_mismatches(retried.diagnostics)
    outcome = "mismatch_persisted" if remaining else "resolved"
    logger.info(
        "external-lock retry=%s initial_mismatches=[%s] remaining_mismatches=[%s]",
        outcome,
        initial_summary,
        _format_mismatch_summary(remaining),
    )
    return retried


def _refetch_on_parent_final_mismatch(
    initial_result: ExternalLockScanResult,
    mismatches: Sequence[ParentManagedRefDiagnostic],
    tasks_by_issue: Mapping[int, TaskMetadata],
    run_state: RunState,
    *,
    view: LockDependencyView,
    forge: Forge,
    parent_issue_number: int | None,
    branch_port: GitBranchPort | None,
) -> ExternalLockScanResult:
    initial_summary = _format_mismatch_summary(mismatches)
    try:
        refreshed_prs = list(forge.list_open_prs(paginate_files=True))
    except Exception as error:  # noqa: BLE001 - boundary: fail closed on PR refetch failure
        logger.warning(
            "external-lock retry=refetch_failed phase=prs initial_mismatches=[%s]: %s",
            initial_summary,
            error,
        )
        return initial_result
    try:
        retried, refreshed_shas = _scan_external_locks_once(
            tasks_by_issue,
            refreshed_prs,
            run_state,
            view=view,
            forge=forge,
            parent_issue_number=parent_issue_number,
            branch_port=branch_port,
        )
    except Exception as error:  # noqa: BLE001 - boundary: fail closed on ref refetch failure
        logger.warning(
            "external-lock retry=refetch_failed phase=refs initial_mismatches=[%s]: %s",
            initial_summary,
            error,
        )
        return initial_result
    return _finalize_parent_final_retry(
        initial_result, retried, refreshed_shas, mismatches, initial_summary
    )


def _decide_external_lock_sync(
    tasks_by_issue: Mapping[int, TaskMetadata],
    prs: list[PrRecord],
    run_state: RunState,
    *,
    view: LockDependencyView,
    forge: Forge | None = None,
    parent_issue_number: int | None = None,
    branch_port: GitBranchPort | None = None,
) -> ExternalLockScanResult:
    """githubからの読み取り(list_remote_branches/branch_changed_files)と
    scan_external_locksの純粋計算のみを行い、ラベルの書き込みは行わない。

    初回スキャンで親の最終PRに`head_sha_mismatch`が出た場合に限り、
    1サイクル最大1回だけPR一覧（変更ファイル込み）とrefsを再取得して
    同一入力一式から再計算する（#2712）。
    """
    initial, _ = _scan_external_locks_once(
        tasks_by_issue,
        prs,
        run_state,
        view=view,
        forge=forge,
        parent_issue_number=parent_issue_number,
        branch_port=branch_port,
    )
    mismatches = _parent_final_head_sha_mismatches(initial.diagnostics)
    if not mismatches or forge is None:
        return initial
    return _refetch_on_parent_final_mismatch(
        initial,
        mismatches,
        tasks_by_issue,
        run_state,
        view=view,
        forge=forge,
        parent_issue_number=parent_issue_number,
        branch_port=branch_port,
    )


def _release_notice_targets(
    lock_result: ExternalLockScanResult, run_state: RunState
) -> list[int]:
    """解除を伝えるべきIssue番号。今サイクルの解除と、前回書けなかった分。

    PR#789レビュー対応(Codex P2): ラベルは通知より先に外れるため、投稿に失敗
    したタスクは次サイクルの`to_unlock`には現れない。再試行キューを持たないと、
    Issue上の最後の通知が「ロック中」のまま永久に取り残される。
    再ロックされたタスクはロック理由の通知で本文が上書きされるので対象外。
    """
    targets = {task.issue_number for task in lock_result.to_unlock}
    targets |= set(run_state.pending_lock_release_notices)
    return sorted(targets - set(lock_result.conflicts))


def _should_skip_external_lock_notice(
    issue_number: int,
    digest: str,
    newly_locked: set[int],
    now_mono: float,
) -> bool:
    if issue_number in newly_locked:
        return False
    cached = _EXTERNAL_LOCK_NOTICE_CACHE.get(issue_number)
    return (
        cached is not None
        and cached[0] == digest
        and (now_mono - cached[1]) < _EXTERNAL_LOCK_NOTICE_TTL_SECONDS
    )


def _notify_external_locks(
    lock_result: ExternalLockScanResult,
    config: DispatcherConfig,
    run_state: RunState | None = None,
) -> None:
    """#787: ロック理由と解除をIssueコメントへ残す。"""
    forge = config.resolved_forge
    pending = list(run_state.pending_lock_release_notices) if run_state else []
    newly_locked = {task.issue_number for task in lock_result.to_lock}
    now_mono = time.monotonic()
    for issue_number, conflicts in sorted(lock_result.conflicts.items()):
        body = render_external_lock_notice(
            conflicts, escalated=issue_number in lock_result.escalated_issues
        )
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        if not _should_skip_external_lock_notice(
            issue_number, digest, newly_locked, now_mono
        ):
            outcome = post_notice_if_changed(
                forge, issue_number, NOTICE_KIND_EXTERNAL_LOCK, body
            )
            if outcome.settled:
                _EXTERNAL_LOCK_NOTICE_CACHE[issue_number] = (digest, now_mono)
        if issue_number in pending:
            pending.remove(issue_number)

    for issue_number in _release_notice_targets(lock_result, run_state or RunState()):
        _EXTERNAL_LOCK_NOTICE_CACHE.pop(issue_number, None)
        outcome = post_notice_if_changed(
            forge,
            issue_number,
            NOTICE_KIND_EXTERNAL_LOCK,
            render_external_lock_release_notice(
                escalated=issue_number in lock_result.escalated_issues
            ),
            update_only=True,
        )
        if outcome.settled:
            if issue_number in pending:
                pending.remove(issue_number)
        elif issue_number not in pending:
            pending.append(issue_number)

    if run_state is not None:
        run_state.pending_lock_release_notices = pending[
            -MAX_PENDING_LOCK_RELEASE_NOTICES:
        ]


def _apply_external_lock_sync(
    lock_result: ExternalLockScanResult,
    config: DispatcherConfig,
    run_state: RunState | None = None,
    *,
    completed_issue_numbers: Collection[int] = (),
) -> None:
    if not config.apply:
        return
    completed_set = frozenset(completed_issue_numbers)
    for task in lock_result.to_lock:
        config.resolved_forge.add_label(task.issue_number, StatusLabel.EXTERNAL_LOCK)
    for task in lock_result.to_unlock:
        config.resolved_forge.remove_label(task.issue_number, StatusLabel.EXTERNAL_LOCK)
        # #197 / #214: ロック解除時、Taskの現在のラベル状態に基づき status:queued を冪等に再付与・同期する。
        # 既に Task オブジェクトが status:queued を持つ場合でも、GitHub上の実ラベル状態を確実に同期するための明示的処理。
        # #2254: 同一サイクル内で完了確定済みの Issue には status:queued を再付与しない。
        # #2319: 着手済み（status:in-progress）タスクにも status:queued を再付与しない。
        if (
            StatusLabel.QUEUED in task.status_labels
            and StatusLabel.DONE not in task.status_labels
            and StatusLabel.IN_PROGRESS not in task.status_labels
            and task.issue_number not in completed_set
        ):
            config.resolved_forge.add_label(task.issue_number, StatusLabel.QUEUED)
    _notify_external_locks(lock_result, config, run_state)


def _sync_external_locks(
    tasks_by_issue: Mapping[int, TaskMetadata],
    prs: list[PrRecord],
    run_state: RunState,
    config: DispatcherConfig,
    *,
    view: LockDependencyView,
    branch_port: GitBranchPort | None = None,
) -> ExternalLockScanResult:
    """decide+applyの薄いラッパー（呼び出し互換のため維持）。"""
    completed_issue_numbers = _confirmed_completed_issue_numbers(
        tasks_by_issue.values(), view
    )
    lock_result = _decide_external_lock_sync(
        tasks_by_issue,
        prs,
        run_state,
        view=view,
        forge=config.resolved_forge,
        parent_issue_number=config.parent_issue_number,
        branch_port=branch_port,
    )
    _apply_external_lock_sync(
        lock_result,
        config,
        run_state,
        completed_issue_numbers=completed_issue_numbers,
    )
    return lock_result


def ensure_parent_branch_ready(
    config: DispatcherConfig,
    *,
    branch_port: GitBranchPort | None = None,
) -> None:
    """対象IssueがEPICとして正しい構造を持つことを
    検証した上で、対応する`parent/issue-<N>`ブランチが存在することを保証する。

    `config.apply`がFalseの場合は何もしない。
    """
    if not config.apply:
        return
    issue = config.resolved_forge.get_issue(config.parent_issue_number)
    if issue is None:
        raise RuntimeError(
            f"--parent-issue {config.parent_issue_number} does not "
            "exist; refusing to create a parent branch for it."
        )
    if not is_epic_issue(issue):
        raise RuntimeError(
            f"--parent-issue {config.parent_issue_number} "
            f"('{issue.title}') does not look like an EPIC issue "
            "created by orchestune provision (expected a '[EPIC] ' "
            "title and the decomposition-plan-parent marker in its "
            "body); refusing to create/reuse "
            f"'parent/issue-{config.parent_issue_number}'."
        )
    ensure_fn = (
        branch_port.ensure_parent_branch
        if branch_port is not None
        else ensure_parent_branch
    )
    ensure_fn(config.parent_issue_number)
