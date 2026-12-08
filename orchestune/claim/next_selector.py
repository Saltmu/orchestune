"""L2 next-candidate selector and remote lease lifecycle helpers for `claim --next`."""

from __future__ import annotations

import json
import logging
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from orchestune.branch_naming import branch_matches_task, build_task_branch_name
from orchestune.claim.admission import _detect_parent_issue_failure
from orchestune.claim.contracts import (
    ClaimFailure,
    ClaimFailureReason,
    ClaimOutcome,
    ClaimRequest,
    NextClaimSelection,
    OwnerKind,
    SkipSummaryEntry,
)
from orchestune.claim.distributed_footprint import (
    DistributedOccupancySnapshot,
    OccupancySource,
    collect_distributed_occupancies,
    find_distributed_conflicts,
)
from orchestune.claim.lease_contracts import (
    DEFAULT_REMOTE_LEASE_TTL_SECONDS,
    LEASE_BLOB_FILENAME,
    LEASE_SCHEMA_VERSION,
    LeaseOpStatus,
    RemoteLeaseEntry,
    RemoteLeaseRecord,
    lease_ref_for_issue,
)
from orchestune.claim.ownership import new_claim_id, new_owner_token
from orchestune.claim.remote_lease import (
    acquire_remote_lease,
    default_worker_id,
    list_remote_leases,
    release_remote_lease,
    renew_remote_lease,
)
from orchestune.claim.workspace import resolve_claim_workspace
from orchestune.dependencies.assessment import (
    DependencyAssessment,
    assess_dependencies,
)
from orchestune.dependencies.policy import has_pending_dependencies
from orchestune.dependencies.resolution import resolve_task_dependencies
from orchestune.forge import Forge, ForgeError, GitHubForge
from orchestune.forge.graphql_fallback import error_detail
from orchestune.forge.issues_rest import is_graphql_unavailable
from orchestune.infra.git_cli import (
    RemoteRefReadError,
    fetch_remote_ref_blob,
    list_remote_refs,
    run_git,
)
from orchestune.issue_parsing import parse_task_from_issue
from orchestune.labels import NOT_NEEDED_REVIEW_PENDING, StatusLabel
from orchestune.ledger.run_state import RunState, load_run_state
from orchestune.models import PrRecord, Task
from orchestune.task_metadata import CycleTask, TaskMetadata

logger = logging.getLogger(__name__)
_PARENT_BRANCH_PATTERN = re.compile(r"^parent/issue-([1-9][0-9]*)$")
_MAX_CAS_FALLBACK_ATTEMPTS = 5
_PRIORITY_ORDER = {"high": 0, "medium": 1, "low": 2}


def infer_parent_issue_from_branch(cwd: str | Path | None = None) -> int | None:
    """Infer parent issue number from current branch `parent/issue-<N>`, if any."""
    try:
        res = run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd, check=False)
    except (subprocess.SubprocessError, OSError):
        return None
    if res.returncode != 0:
        return None
    match = _PARENT_BRANCH_PATTERN.fullmatch(res.stdout.strip())
    return int(match.group(1)) if match is not None else None


def has_origin_remote(repository_root: str | Path) -> bool:
    """Return True if `origin` remote is configured in `repository_root`."""
    try:
        res = run_git(["remote"], cwd=repository_root, check=False)
    except (subprocess.SubprocessError, OSError):
        return False
    return res.returncode == 0 and "origin" in res.stdout.splitlines()


def _skip_reason_for_task(
    task: TaskMetadata,
    *,
    distributed: DistributedOccupancySnapshot,
    excluded_issue_numbers: frozenset[int],
    dependency_assessments: Mapping[int, DependencyAssessment] | None,
    known_parents: frozenset[int] = frozenset(),
) -> SkipSummaryEntry | None:
    if task.issue_number in excluded_issue_numbers:
        return SkipSummaryEntry(task.issue_number, "excluded")
    if task.issue_number in known_parents:
        return SkipSummaryEntry(task.issue_number, "parent_issue_not_claimable")
    if StatusLabel.IN_PROGRESS in task.status_labels:
        return SkipSummaryEntry(task.issue_number, "already_in_progress")
    if StatusLabel.EXTERNAL_LOCK in task.status_labels:
        return SkipSummaryEntry(task.issue_number, "external_lock")
    if StatusLabel.BLOCKED in task.status_labels:
        return SkipSummaryEntry(task.issue_number, "blocked")
    if StatusLabel.QUEUED not in task.status_labels:
        return SkipSummaryEntry(task.issue_number, "not_queued")
    if dependency_assessments is not None:
        assessment = dependency_assessments.get(task.issue_number)
        if assessment is not None and has_pending_dependencies(assessment):
            return SkipSummaryEntry(task.issue_number, "dependency_unresolved")
    conflicts = find_distributed_conflicts(
        task, distributed, candidate_owner_kind="interactive"
    )
    if conflicts:
        reason = (
            "remote_lease_held"
            if any(c.source is OccupancySource.REMOTE_LEASE for c in conflicts)
            else "footprint_conflict"
        )
        return SkipSummaryEntry(task.issue_number, reason)
    return None


def _rank_key(task: TaskMetadata) -> tuple[int, int, str, int]:
    prio = _PRIORITY_ORDER.get(task.priority.lower(), 1)
    risk_order = 0 if task.risk else 1
    return (prio, risk_order, task.created_at, task.issue_number)


def select_next_claim_candidate(
    *,
    tasks: Sequence[TaskMetadata],
    run_state: RunState,
    distributed: DistributedOccupancySnapshot,
    parent_issue_number: int | None = None,
    excluded_issue_numbers: frozenset[int] = frozenset(),
    dependency_assessments: Mapping[int, DependencyAssessment] | None = None,
) -> NextClaimSelection:
    """Select the next eligible queued task deterministically."""
    del run_state  # Reflected in `distributed` snapshot.
    if distributed.read_error is not None:
        return NextClaimSelection(
            selected=None,
            ranked_candidates=(),
            skips=(
                SkipSummaryEntry(0, "remote_lease_read_error", distributed.read_error),
            ),
        )
    known_parents = frozenset(
        t.parent_number for t in tasks if t.parent_number is not None
    )
    eligible: list[TaskMetadata] = []
    skips: list[SkipSummaryEntry] = []
    for task in tasks:
        if (
            parent_issue_number is not None
            and task.parent_number != parent_issue_number
        ):
            continue
        skip = _skip_reason_for_task(
            task,
            distributed=distributed,
            excluded_issue_numbers=excluded_issue_numbers,
            dependency_assessments=dependency_assessments,
            known_parents=known_parents,
        )
        (skips.append(skip) if skip is not None else eligible.append(task))
    if not eligible:
        return NextClaimSelection(
            selected=None, ranked_candidates=(), skips=tuple(skips)
        )
    ranked = tuple(sorted(eligible, key=_rank_key))
    selected = ranked[0]
    return NextClaimSelection(
        selected=selected,
        ranked_candidates=ranked,
        skips=tuple(skips),
        selection_reason=f"priority={selected.priority}",
    )


def _build_lease_record(
    task: TaskMetadata, *, claim_id: str, ttl_seconds: int
) -> RemoteLeaseRecord:
    now = datetime.now(UTC)
    expires = now + timedelta(seconds=ttl_seconds)
    return RemoteLeaseRecord(
        schema_version=LEASE_SCHEMA_VERSION,
        issue_number=task.issue_number,
        parent_issue_number=task.parent_number,
        owner_kind=OwnerKind.INTERACTIVE.value,
        claim_id=claim_id,
        worker_id=default_worker_id(),
        footprint=task.footprint,
        shared_contract=task.shared_contract,
        acquired_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        expires_at=expires.strftime("%Y-%m-%dT%H:%M:%SZ"),
    )


_ROLLBACK_MARKERS = ("仮マージ", "差し戻", "rollback", "rolled back")
_MAX_ROLLBACK_REASON_CHARS = 240


@dataclass(frozen=True, slots=True)
class ExistingOpenPrContext:
    """Metadata for a single same-repository open PR linked to a queued issue."""

    pr_number: int
    branch: str
    head_sha: str | None = None
    rollback_reason: str | None = None
    base_ref: str = ""


def _extract_rollback_reason(forge: Any, issue_number: int) -> str | None:
    list_comments = getattr(forge, "list_all_issue_comments", None)
    if not callable(list_comments):
        return None
    try:
        comments = list_comments(issue_number)
    except (
        ForgeError,
        NotImplementedError,
        OSError,
        RuntimeError,
        ValueError,
        subprocess.SubprocessError,
    ):
        return None
    for comment in reversed(list(comments)):
        body = str(comment.get("body", "")).strip()
        if not body or not any(marker in body.lower() for marker in _ROLLBACK_MARKERS):
            continue
        lines = [line.strip() for line in body.splitlines() if line.strip()]
        reason_line = next(
            (
                ln
                for ln in lines
                if ln.startswith("理由:") or ln.lower().startswith("reason:")
            ),
            lines[0],
        )
        return reason_line[:_MAX_ROLLBACK_REASON_CHARS]
    return None


def _list_open_prs_rest(forge: Any) -> list[PrRecord] | None:
    run = getattr(forge, "_run", None)
    if not callable(run):
        return None
    raw = json.loads(
        run(
            [
                "gh",
                "api",
                "--paginate",
                "--slurp",
                "repos/{owner}/{repo}/pulls?state=open&per_page=100",
            ]
        )
    )
    if not isinstance(raw, list):
        return None
    items = (
        [item for page in raw for item in page if isinstance(item, dict)]
        if all(isinstance(page, list) for page in raw)
        else [item for item in raw if isinstance(item, dict)]
    )
    records: list[PrRecord] = []
    for item in items:
        num = item.get("number")
        if not isinstance(num, int) or isinstance(num, bool):
            continue
        raw_head = item.get("head")
        raw_base = item.get("base")
        head = raw_head if isinstance(raw_head, dict) else {}
        base = raw_base if isinstance(raw_base, dict) else {}
        head_repo = head.get("repo")
        base_repo = base.get("repo")
        is_cross: bool | None = None
        if head_repo is None and isinstance(base_repo, dict):
            is_cross = True
        elif isinstance(head_repo, dict) and isinstance(base_repo, dict):
            is_cross = head_repo.get("full_name") != base_repo.get("full_name")
        records.append(
            PrRecord(
                number=num,
                head_ref=str(head.get("ref") or ""),
                changed_files=(),
                state=str(item.get("state") or "open").upper(),
                base_ref=str(base.get("ref") or ""),
                is_cross_repository=is_cross,
                title=str(item.get("title") or ""),
                body=str(item.get("body") or ""),
                head_sha=str(head.get("sha") or ""),
                closing_references_known=False,
            )
        )
    return records


def _fetch_open_prs_for_claim(forge: Any) -> Sequence[Any] | None:
    graphql_unavailable = bool(getattr(forge, "_graphql_unavailable", False))
    list_open_prs = getattr(forge, "list_open_prs", None)
    list_prs = getattr(forge, "list_prs", None)
    prs: Sequence[Any] | None = None
    if not graphql_unavailable:
        try:
            if callable(list_open_prs):
                prs = list_open_prs()
            elif callable(list_prs):
                prs = list_prs(state="open")
            else:
                return None
        except subprocess.CalledProcessError as exc:
            if not is_graphql_unavailable(error_detail(exc)):
                return None
            graphql_unavailable = True
        except (
            ForgeError,
            NotImplementedError,
            OSError,
            RuntimeError,
            ValueError,
            subprocess.SubprocessError,
        ):
            return None
    if graphql_unavailable:
        try:
            return _list_open_prs_rest(forge)
        except (
            ForgeError,
            NotImplementedError,
            OSError,
            RuntimeError,
            ValueError,
            subprocess.SubprocessError,
            json.JSONDecodeError,
        ):
            return None
    return prs


def find_existing_open_pr_for_issue(
    forge: Any,
    issue_number: int,
    *,
    subtask_id: str | None = None,
) -> ExistingOpenPrContext | None:
    """Return unique same-repo open PR metadata for `issue_number`, or None."""
    prs = _fetch_open_prs_for_claim(forge)
    if prs is None:
        return None
    matches = [
        pr
        for pr in prs
        if getattr(pr, "state", "OPEN").upper() == "OPEN"
        and getattr(pr, "is_cross_repository", None) is not True
        and getattr(pr, "head_ref", "")
        and (
            issue_number in getattr(pr, "closes_issue_numbers", ())
            or branch_matches_task(pr.head_ref, issue_number, subtask_id)
        )
    ]
    if len(matches) != 1:
        return None
    pr = matches[0]
    head_sha = getattr(pr, "head_sha", None) or None
    return ExistingOpenPrContext(
        pr_number=pr.number,
        branch=pr.head_ref,
        head_sha=head_sha,
        rollback_reason=_extract_rollback_reason(forge, issue_number),
        base_ref=getattr(pr, "base_ref", "") or "",
    )


def _is_branch_checked_out_in_worktree(
    repo_root: Path, branch: str, git_runner: Callable[..., Any] = run_git
) -> bool:
    try:
        res = git_runner(
            ["worktree", "list", "--porcelain"], cwd=repo_root, check=False
        )
    except OSError:
        return False
    return (
        res.returncode == 0 and f"branch refs/heads/{branch}" in res.stdout.splitlines()
    )


def _branch_sync_conflict(branch: str, message: str) -> ClaimFailure:
    return ClaimFailure(
        reason=ClaimFailureReason.CLAIM_CONFLICT,
        message=message,
        conflicting_branch=branch,
        next_actions=(
            f"Inspect local vs remote commits on `{branch}` (`git log --oneline {branch}..origin/{branch}` and `origin/{branch}..{branch}`).",
            f"Reconcile or delete the stale local branch `{branch}` before re-claiming.",
        ),
    )


def _show_ref_sha(
    repo_root: Path, ref: str, git_runner: Callable[..., Any]
) -> str | None:
    res = git_runner(["show-ref", "--verify", ref], cwd=repo_root, check=False)
    return res.stdout.strip().split()[0] if res.returncode == 0 else None


def _resolve_remote_branch_sha(
    repo_root: Path, branch: str, git_runner: Callable[..., Any]
) -> tuple[str | None, ClaimFailure | None]:
    remote_ref = f"refs/remotes/origin/{branch}"
    remote_sha = _show_ref_sha(repo_root, remote_ref, git_runner)
    if remote_sha is not None or not has_origin_remote(repo_root):
        return remote_sha, None
    git_runner(
        [
            "fetch",
            "--no-write-fetch-head",
            "origin",
            f"refs/heads/{branch}:{remote_ref}",
        ],
        cwd=repo_root,
        check=False,
    )
    remote_sha = _show_ref_sha(repo_root, remote_ref, git_runner)
    if remote_sha is None:
        return None, _branch_sync_conflict(
            branch,
            f"Remote branch 'origin/{branch}' for the existing PR could not be resolved.",
        )
    return remote_sha, None


def sync_local_branch_to_remote(
    repo_root: Path, branch: str, *, git_runner: Callable[..., Any] = run_git
) -> ClaimFailure | None:
    """Fast-forward a stale local branch to `origin/<branch>`, or fail closed on divergence."""
    try:
        remote_sha, remote_err = _resolve_remote_branch_sha(
            repo_root, branch, git_runner
        )
        if remote_err is not None:
            return remote_err
        local_sha = _show_ref_sha(repo_root, f"refs/heads/{branch}", git_runner)
        if remote_sha is None or local_sha is None:
            return None
        if remote_sha == local_sha:
            return None
        if _is_branch_checked_out_in_worktree(repo_root, branch, git_runner):
            return _branch_sync_conflict(
                branch,
                f"Local branch '{branch}' is checked out in another worktree and out of sync with origin/{branch}.",
            )
        anc = git_runner(
            [
                "merge-base",
                "--is-ancestor",
                f"refs/heads/{branch}",
                f"refs/remotes/origin/{branch}",
            ],
            cwd=repo_root,
            check=False,
        )
        if anc.returncode != 0:
            return _branch_sync_conflict(
                branch,
                f"Local branch '{branch}' has diverged from origin/{branch}; refusing to overwrite local commits.",
            )
        upd = git_runner(
            ["branch", "-f", branch, f"refs/remotes/origin/{branch}"],
            cwd=repo_root,
            check=False,
        )
        if upd.returncode != 0:
            return _branch_sync_conflict(
                branch,
                f"Failed to fast-forward local branch '{branch}' to origin/{branch}.",
            )
    except OSError as exc:
        return _branch_sync_conflict(
            branch, f"Failed to inspect local branch '{branch}': {exc}"
        )
    return None


def ensure_reservation_branch(
    reservation: Any,
    canonical_branch: str,
    run_state: RunState,
    state_path: Path,
    save_fn: Callable[[RunState, Path], Any],
) -> Any:
    if reservation.core.branch == canonical_branch:
        return reservation
    updated = reservation.with_core(replace(reservation.core, branch=canonical_branch))
    run_state.active_worktrees[str(updated.core.issue_number)] = updated
    save_fn(run_state, state_path)
    return updated


def _base_mismatch_failure(
    issue_number: int, existing_pr: ExistingOpenPrContext, expected_base: str
) -> ClaimOutcome:
    return ClaimOutcome(
        success=False,
        issue_number=issue_number,
        failure=ClaimFailure(
            reason=ClaimFailureReason.CLAIM_CONFLICT,
            message=(
                f"Existing open PR #{existing_pr.pr_number} targets base '{existing_pr.base_ref}', "
                f"which differs from expected base '{expected_base}'."
            ),
            conflicting_branch=existing_pr.branch,
            next_actions=(
                f"Retarget PR #{existing_pr.pr_number} base to `{expected_base}` or close the mismatched PR before re-claiming.",
            ),
        ),
    )


def run_with_existing_pr_context(
    forge: Any,
    issue_number: int,
    subtask_id: str | None,
    fallback_branch_fn: Callable[[], str],
    runner: Callable[[str, bool], ClaimOutcome],
    *,
    expected_base: str | None = None,
) -> ClaimOutcome:
    existing_pr = find_existing_open_pr_for_issue(
        forge, issue_number, subtask_id=subtask_id
    )
    if existing_pr is not None and existing_pr.base_ref and expected_base:
        normalized = expected_base.removeprefix("refs/remotes/origin/").removeprefix(
            "origin/"
        )
        if existing_pr.base_ref != normalized:
            return _base_mismatch_failure(issue_number, existing_pr, normalized)
    branch = existing_pr.branch if existing_pr is not None else fallback_branch_fn()
    outcome = runner(branch, existing_pr is not None)
    if outcome.success and existing_pr is not None:
        return attach_existing_pr_context(outcome, existing_pr)
    return outcome


def attach_existing_pr_context(
    outcome: ClaimOutcome, existing_pr: ExistingOpenPrContext
) -> ClaimOutcome:
    return replace(
        outcome,
        existing_pr_number=existing_pr.pr_number,
        existing_pr_branch=existing_pr.branch,
        existing_pr_head_sha=existing_pr.head_sha,
        existing_pr_rollback_reason=existing_pr.rollback_reason,
    )


def _preview_outcome(
    selection: NextClaimSelection,
    existing_pr: ExistingOpenPrContext | None = None,
) -> ClaimOutcome:
    assert selection.selected is not None
    task = selection.selected
    base_ref = (
        f"parent/issue-{task.parent_number}"
        if task.parent_number is not None
        else "origin/main"
    )
    branch = (
        existing_pr.branch
        if existing_pr is not None
        else build_task_branch_name(task.issue_number, task.subtask_id)
    )
    return ClaimOutcome(
        success=True,
        issue_number=task.issue_number,
        claim_id=new_claim_id(),
        branch=branch,
        base_ref=base_ref,
        owner_kind=OwnerKind.INTERACTIVE,
        lease_ref=lease_ref_for_issue(task.issue_number),
        selection_reason=selection.selection_reason,
        skips=selection.skips,
        existing_pr_number=existing_pr.pr_number if existing_pr else None,
        existing_pr_branch=existing_pr.branch if existing_pr else None,
        existing_pr_head_sha=existing_pr.head_sha if existing_pr else None,
        existing_pr_rollback_reason=existing_pr.rollback_reason
        if existing_pr
        else None,
    )


def _has_precedence_conflict(
    task: TaskMetadata, snapshot: DistributedOccupancySnapshot
) -> bool:
    conflicts = find_distributed_conflicts(
        task,
        snapshot,
        candidate_owner_kind=OwnerKind.INTERACTIVE.value,
        ignore_issue_numbers=frozenset({task.issue_number}),
    )
    return any(
        occ.source is not OccupancySource.REMOTE_LEASE
        or occ.issue_number < task.issue_number
        for occ in conflicts
    )


def _post_acquisition_check(
    repository_root: str | Path,
    task: TaskMetadata,
    lease_claim_id: str,
    refresh_distributed: Callable[[], DistributedOccupancySnapshot | ClaimOutcome],
) -> tuple[bool, ClaimOutcome, DistributedOccupancySnapshot | None] | None:
    try:
        post_acq = refresh_distributed()
    except Exception:
        release_remote_lease(
            repository_root, issue_number=task.issue_number, claim_id=lease_claim_id
        )
        raise
    if isinstance(post_acq, ClaimOutcome):
        release_remote_lease(
            repository_root, issue_number=task.issue_number, claim_id=lease_claim_id
        )
        return False, post_acq, None
    if _has_precedence_conflict(task, post_acq):
        release_remote_lease(
            repository_root, issue_number=task.issue_number, claim_id=lease_claim_id
        )
        return (
            True,
            ClaimOutcome(success=False, issue_number=task.issue_number),
            post_acq,
        )
    return None


def _try_acquire_and_claim(
    repository_root: str | Path,
    selection: NextClaimSelection,
    *,
    ttl_seconds: int,
    claim_fn: Callable[[ClaimRequest], ClaimOutcome],
    refresh_distributed: Callable[[], DistributedOccupancySnapshot | ClaimOutcome]
    | None = None,
) -> tuple[bool, ClaimOutcome, DistributedOccupancySnapshot | None]:
    """Return `(cas_conflict, outcome, refreshed_snapshot)` for the selected candidate."""
    assert selection.selected is not None
    task = selection.selected
    lease_claim_id = new_claim_id()
    lease_rec = _build_lease_record(
        task, claim_id=lease_claim_id, ttl_seconds=ttl_seconds
    )
    lease_res = acquire_remote_lease(repository_root, lease_rec)
    if lease_res.status is LeaseOpStatus.CONFLICT:
        return True, ClaimOutcome(success=False, issue_number=task.issue_number), None
    if lease_res.status is not LeaseOpStatus.ACQUIRED:
        failure = ClaimFailure(
            ClaimFailureReason.GIT_FETCH_FAILED,
            f"Failed to acquire remote lease: {lease_res.detail}",
        )
        return (
            False,
            ClaimOutcome(
                success=False,
                issue_number=task.issue_number,
                skips=selection.skips,
                failure=failure,
            ),
            None,
        )
    if refresh_distributed is not None:
        conflict_res = _post_acquisition_check(
            repository_root, task, lease_claim_id, refresh_distributed
        )
        if conflict_res is not None:
            return conflict_res
    return _invoke_claim_with_rollback(
        repository_root, selection, lease_claim_id, lease_res.ref, claim_fn
    )


def _invoke_claim_with_rollback(
    repository_root: str | Path,
    selection: NextClaimSelection,
    lease_claim_id: str,
    lease_ref: str | None,
    claim_fn: Callable[[ClaimRequest], ClaimOutcome],
) -> tuple[bool, ClaimOutcome, DistributedOccupancySnapshot | None]:
    assert selection.selected is not None
    task = selection.selected
    try:
        outcome = claim_fn(
            ClaimRequest(
                issue_number=task.issue_number,
                owner_token=new_owner_token().value,
                claim_id=lease_claim_id,
            )
        )
    except Exception:
        release_remote_lease(
            repository_root, issue_number=task.issue_number, claim_id=lease_claim_id
        )
        raise
    if not outcome.success:
        release_remote_lease(
            repository_root, issue_number=task.issue_number, claim_id=lease_claim_id
        )
        retry_next = (
            outcome.failure is not None
            and outcome.failure.reason is ClaimFailureReason.PARENT_ISSUE_NOT_CLAIMABLE
        )
        return retry_next, outcome, None
    return (
        False,
        replace(
            outcome,
            lease_ref=lease_ref,
            selection_reason=selection.selection_reason,
            skips=selection.skips,
        ),
        None,
    )


@dataclass(frozen=True)
class _SelectionContext:
    tasks: Sequence[TaskMetadata]
    run_state: RunState
    distributed: DistributedOccupancySnapshot
    parent_issue_number: int | None = None
    dependency_assessments: Mapping[int, DependencyAssessment] | None = None


def _next_cas_selection(
    ctx: _SelectionContext,
    distributed: DistributedOccupancySnapshot,
    excluded: set[int],
    initial_selection: NextClaimSelection,
) -> NextClaimSelection:
    if not excluded:
        return initial_selection
    return select_next_claim_candidate(
        tasks=ctx.tasks,
        run_state=ctx.run_state,
        distributed=distributed,
        parent_issue_number=ctx.parent_issue_number,
        excluded_issue_numbers=frozenset(excluded),
        dependency_assessments=ctx.dependency_assessments,
    )


def _cas_loop_exhausted_outcome(
    initial_selection: NextClaimSelection,
    parent_skips: list[SkipSummaryEntry],
    saw_cas_conflict: bool,
) -> ClaimOutcome:
    if not saw_cas_conflict and parent_skips:
        return ClaimOutcome(
            success=False,
            issue_number=0,
            skips=initial_selection.skips + tuple(parent_skips),
            failure=ClaimFailure(
                ClaimFailureReason.NO_ELIGIBLE_TASK,
                "No eligible queued task found.",
            ),
        )
    return ClaimOutcome(
        success=False,
        issue_number=0,
        skips=initial_selection.skips,
        failure=ClaimFailure(
            ClaimFailureReason.REMOTE_LEASE_CONFLICT,
            "All eligible candidates lost remote lease CAS race.",
        ),
    )


def _run_cas_loop(
    *,
    repository_root: str | Path,
    ctx: _SelectionContext,
    ttl_seconds: int,
    claim_fn: Callable[[ClaimRequest], ClaimOutcome],
    initial_selection: NextClaimSelection,
    refresh_distributed: Callable[[], DistributedOccupancySnapshot | ClaimOutcome]
    | None = None,
) -> ClaimOutcome:
    excluded: set[int] = set()
    distributed = ctx.distributed
    cas_attempts = 0
    parent_skips: list[SkipSummaryEntry] = []
    while cas_attempts < _MAX_CAS_FALLBACK_ATTEMPTS:
        cur_sel = _next_cas_selection(ctx, distributed, excluded, initial_selection)
        if cur_sel.selected is None:
            break
        cas_conflict, outcome, post_acq = _try_acquire_and_claim(
            repository_root,
            cur_sel,
            ttl_seconds=ttl_seconds,
            claim_fn=claim_fn,
            refresh_distributed=refresh_distributed,
        )
        if not cas_conflict:
            return outcome
        excluded.add(cur_sel.selected.issue_number)
        if (
            outcome.failure is not None
            and outcome.failure.reason is ClaimFailureReason.PARENT_ISSUE_NOT_CLAIMABLE
        ):
            parent_skips.append(
                SkipSummaryEntry(
                    cur_sel.selected.issue_number, "parent_issue_not_claimable"
                )
            )
            continue
        cas_attempts += 1
        if post_acq is not None:
            distributed = post_acq
        elif refresh_distributed is not None:
            refreshed = refresh_distributed()
            if isinstance(refreshed, ClaimOutcome):
                return refreshed
            distributed = refreshed
    return _cas_loop_exhausted_outcome(
        initial_selection, parent_skips, cas_attempts > 0
    )


def _execute_with_context(
    *,
    repository_root: str | Path,
    ctx: _SelectionContext,
    apply: bool = False,
    ttl_seconds: int = DEFAULT_REMOTE_LEASE_TTL_SECONDS,
    claim_fn: Callable[[ClaimRequest], ClaimOutcome] | None = None,
    refresh_distributed: Callable[[], DistributedOccupancySnapshot | ClaimOutcome]
    | None = None,
) -> ClaimOutcome:
    selection = select_next_claim_candidate(
        tasks=ctx.tasks,
        run_state=ctx.run_state,
        distributed=ctx.distributed,
        parent_issue_number=ctx.parent_issue_number,
        dependency_assessments=ctx.dependency_assessments,
    )
    if selection.selected is None:
        return ClaimOutcome(
            success=False,
            issue_number=0,
            skips=selection.skips,
            failure=ClaimFailure(
                ClaimFailureReason.NO_ELIGIBLE_TASK, "No eligible queued task found."
            ),
        )
    if not apply:
        return _preview_outcome(selection)
    assert claim_fn is not None
    return _run_cas_loop(
        repository_root=repository_root,
        ctx=ctx,
        ttl_seconds=ttl_seconds,
        claim_fn=claim_fn,
        initial_selection=selection,
        refresh_distributed=refresh_distributed,
    )


def execute_claim_next(
    *,
    repository_root: str | Path,
    tasks: Sequence[TaskMetadata],
    run_state: RunState,
    distributed: DistributedOccupancySnapshot,
    parent_issue_number: int | None = None,
    apply: bool = False,
    ttl_seconds: int = DEFAULT_REMOTE_LEASE_TTL_SECONDS,
    claim_fn: Callable[[ClaimRequest], ClaimOutcome] | None = None,
    dependency_assessments: Mapping[int, DependencyAssessment] | None = None,
) -> ClaimOutcome:
    """Run candidate selection, CAS lease acquisition with fallback, and claim rollback."""
    return _execute_with_context(
        repository_root=repository_root,
        ctx=_SelectionContext(
            tasks=tasks,
            run_state=run_state,
            distributed=distributed,
            parent_issue_number=parent_issue_number,
            dependency_assessments=dependency_assessments,
        ),
        apply=apply,
        ttl_seconds=ttl_seconds,
        claim_fn=claim_fn,
    )


def renew_lease_on_amend(
    repository_root: str | Path,
    *,
    issue_number: int,
    claim_id: str,
    footprint: tuple[str, ...],
) -> None:
    """Best-effort CAS renewal of a remote lease's footprint after `--amend-footprint`."""
    if not claim_id or not has_origin_remote(repository_root):
        return
    ref = lease_ref_for_issue(issue_number)
    try:
        refs = list_remote_refs(repository_root, ref)
        sha = refs.get(ref)
        if sha is None:
            return
        text = fetch_remote_ref_blob(repository_root, ref, sha, LEASE_BLOB_FILENAME)
        current = RemoteLeaseRecord.from_json_text(text)
        updated = replace(current, footprint=footprint)
        renew_remote_lease(
            repository_root,
            issue_number=issue_number,
            claim_id=claim_id,
            updated_record=updated,
        )
    except Exception as exc:  # noqa: BLE001 best-effort lease renewal
        logger.warning(
            "Remote lease renewal after amend failed for #%s: %s", issue_number, exc
        )


def release_lease_on_complete(
    repository_root: str | Path,
    *,
    issue_number: int,
    claim_id: str,
) -> None:
    """Best-effort CAS release of a remote lease after `orchestune agent complete --apply`."""
    if not claim_id or not has_origin_remote(repository_root):
        return
    try:
        res = release_remote_lease(
            repository_root, issue_number=issue_number, claim_id=claim_id
        )
        if res.status not in (LeaseOpStatus.RELEASED, LeaseOpStatus.ALREADY_ABSENT):
            logger.warning(
                "Remote lease release after complete returned %s for #%s: %s",
                res.status.value,
                issue_number,
                res.detail,
            )
    except Exception as exc:  # noqa: BLE001 best-effort lease release
        logger.warning(
            "Remote lease release after complete failed for #%s: %s", issue_number, exc
        )


def _read_remote_leases_or_error(
    repository_root: Path,
) -> tuple[tuple[RemoteLeaseEntry, ...], ClaimOutcome | None]:
    if not has_origin_remote(repository_root):
        return (), None
    try:
        return list_remote_leases(repository_root), None
    except (RemoteRefReadError, OSError) as exc:
        return (), ClaimOutcome(
            success=False,
            issue_number=0,
            failure=ClaimFailure(
                ClaimFailureReason.GIT_FETCH_FAILED,
                f"Failed to read remote leases: {exc}",
            ),
        )


class _LocalDependencyStateView:
    def __init__(self, tasks_by_issue: Mapping[int, Task]) -> None:
        self._tasks = tasks_by_issue

    def is_effectively_done(self, issue_number: int) -> bool:
        task = self._tasks.get(issue_number)
        if task is None:
            return False
        if NOT_NEEDED_REVIEW_PENDING in task.status_labels:
            return False
        if (
            StatusLabel.NOT_NEEDED in task.status_labels
            or task.issue_state.upper() == "CLOSED"
        ):
            return True
        if task.parent_number is not None:
            return False
        return StatusLabel.DONE in task.status_labels

    def has_changes_requested(self, issue_number: int) -> bool:
        del issue_number
        return False

    def is_ci_passed(self, issue_number: int) -> bool:
        del issue_number
        return False


def _build_dependency_assessments(
    raw_tasks_by_issue: Mapping[int, Task],
) -> dict[int, DependencyAssessment]:
    state_view = _LocalDependencyStateView(raw_tasks_by_issue)
    assessments: dict[int, DependencyAssessment] = {}
    for issue_num, raw_task in raw_tasks_by_issue.items():
        if not raw_task.depends_on and not raw_task.native_depends_on:
            continue
        deps = resolve_task_dependencies(raw_task, raw_tasks_by_issue)
        assessments[issue_num] = assess_dependencies(deps, state_view)
    return assessments


def _fetch_missing_native_dependencies(
    raw_by_issue: dict[int, Task],
    forge: Any,
) -> None:
    for raw_task in list(raw_by_issue.values()):
        for dep_issue in raw_task.native_depends_on:
            if dep_issue not in raw_by_issue:
                raw_by_issue[dep_issue] = parse_task_from_issue(
                    forge.get_issue(dep_issue)
                )


def _collect_workspace_distributed(
    repository_root: Path,
    run_state: RunState,
    forge: Any,
    repo_in_progress_issues: Sequence[Any] | None = None,
) -> DistributedOccupancySnapshot | ClaimOutcome:
    remote_leases, err_outcome = _read_remote_leases_or_error(repository_root)
    if err_outcome is not None:
        return err_outcome
    in_progress_issues = (
        repo_in_progress_issues
        if repo_in_progress_issues is not None
        else forge.list_issues_by_label(StatusLabel.IN_PROGRESS)
    )
    in_progress = tuple(
        CycleTask.from_task(parse_task_from_issue(issue))
        for issue in in_progress_issues
        if issue.state.upper() == "OPEN"
    )
    return collect_distributed_occupancies(
        run_state=run_state, remote_leases=remote_leases, in_progress_tasks=in_progress
    )


def _preview_non_parent_outcome(
    ctx: _SelectionContext,
    candidate_issues: Sequence[Any],
    forge: Any,
) -> ClaimOutcome:
    candidate_by_number = {issue.number: issue for issue in candidate_issues}
    excluded: set[int] = set()
    parent_skips: list[SkipSummaryEntry] = []
    while True:
        selection = select_next_claim_candidate(
            tasks=ctx.tasks,
            run_state=ctx.run_state,
            distributed=ctx.distributed,
            parent_issue_number=ctx.parent_issue_number,
            excluded_issue_numbers=frozenset(excluded),
            dependency_assessments=ctx.dependency_assessments,
        )
        if selection.selected is None:
            return ClaimOutcome(
                success=False,
                issue_number=0,
                skips=selection.skips + tuple(parent_skips),
                failure=ClaimFailure(
                    ClaimFailureReason.NO_ELIGIBLE_TASK,
                    "No eligible queued task found.",
                ),
            )
        issue = candidate_by_number.get(selection.selected.issue_number)
        if issue is not None and _detect_parent_issue_failure(issue, forge) is not None:
            excluded.add(selection.selected.issue_number)
            parent_skips.append(
                SkipSummaryEntry(
                    selection.selected.issue_number, "parent_issue_not_claimable"
                )
            )
            continue
        existing_pr = find_existing_open_pr_for_issue(
            forge,
            selection.selected.issue_number,
            subtask_id=selection.selected.subtask_id,
        )
        return replace(
            _preview_outcome(selection, existing_pr=existing_pr),
            skips=selection.skips + tuple(parent_skips),
        )


def run_claim_next_for_workspace(
    *,
    repository_root: Path,
    run_state: RunState,
    forge: Any,
    parent_issue_number: int | None,
    apply: bool,
    ttl_seconds: int,
    claim_fn: Callable[[ClaimRequest], ClaimOutcome],
) -> ClaimOutcome:
    """Read repo-wide remote leases/in-progress occupancies and run `claim --next`."""
    candidate_issues = (
        forge.list_sub_issues(parent_issue_number)
        if parent_issue_number is not None
        else forge.list_issues_by_label(StatusLabel.QUEUED)
    )
    repo_in_progress_issues = forge.list_issues_by_label(StatusLabel.IN_PROGRESS)
    distributed_or_err = _collect_workspace_distributed(
        repository_root, run_state, forge, repo_in_progress_issues
    )
    if isinstance(distributed_or_err, ClaimOutcome):
        return distributed_or_err
    raw_by_issue = {
        issue.number: parse_task_from_issue(issue)
        for issue in (*candidate_issues, *repo_in_progress_issues)
    }
    tasks = tuple(
        CycleTask.from_task(raw)
        for raw in raw_by_issue.values()
        if raw.issue_state.upper() == "OPEN"
    )
    _fetch_missing_native_dependencies(raw_by_issue, forge)
    ctx = _SelectionContext(
        tasks=tasks,
        run_state=run_state,
        distributed=distributed_or_err,
        parent_issue_number=parent_issue_number,
        dependency_assessments=_build_dependency_assessments(raw_by_issue),
    )
    if not apply:
        return _preview_non_parent_outcome(ctx, candidate_issues, forge)
    return _execute_with_context(
        repository_root=repository_root,
        ctx=ctx,
        apply=apply,
        ttl_seconds=ttl_seconds,
        claim_fn=claim_fn,
        refresh_distributed=lambda: _collect_workspace_distributed(
            repository_root, run_state, forge
        ),
    )


def claim_next_task(
    *,
    parent_issue_number: int | None = None,
    apply: bool = False,
    ttl_seconds: int = DEFAULT_REMOTE_LEASE_TTL_SECONDS,
    state_path: Path | None = None,
    timeout_seconds: float | None = None,
    forge: Forge | None = None,
    cwd: str | Path | None = None,
    claim_task_fn: Callable[..., ClaimOutcome] | None = None,
) -> ClaimOutcome:
    """Select and optionally claim the next eligible queued task with CAS lease."""
    workspace = resolve_claim_workspace(cwd, explicit_state_path=state_path)
    active_forge = forge or GitHubForge()
    run_state = (
        load_run_state(workspace.run_state_path)
        if workspace.run_state_path.exists()
        else RunState()
    )
    assert claim_task_fn is not None
    return run_claim_next_for_workspace(
        repository_root=workspace.repository_root,
        run_state=run_state,
        forge=active_forge,
        parent_issue_number=parent_issue_number,
        apply=apply,
        ttl_seconds=ttl_seconds,
        claim_fn=lambda req: claim_task_fn(
            replace(req, state_path=state_path, timeout_seconds=timeout_seconds),
            apply=True,
            forge=active_forge,
            cwd=cwd,
        ),
    )
