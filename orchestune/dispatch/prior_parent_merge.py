"""Fail-closed evidence evaluation for PRs merged into a child Issue's parent.

This module deliberately does not reuse :func:`pr_matches_issue`: that helper
also accepts ordinary title/body mentions, which are useful for discovery but
are never authority to close an Issue.  Callers must supply only PR history
obtained from a successful, parent-base-scoped Forge query.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from enum import StrEnum
from functools import cache
from typing import cast

from orchestune.dispatch.cycle.events import PriorMergeEvidenceCompletion
from orchestune.issue_parsing import effective_parent_number
from orchestune.labels import StatusLabel
from orchestune.ledger.status_labels import (
    PRIMARY_STATUS_LABELS,
    transition_status_label,
)
from orchestune.merge_evidence import identity_status, is_after_reopen
from orchestune.models import IssueRecord, PrRecord
from orchestune.pr_link_notice import ensure_pr_merged_notice
from orchestune.task_metadata import TaskMetadata


class PriorParentMergeStatus(StrEnum):
    """The three outcomes required before a lifecycle mutation is considered."""

    ALREADY_MERGED = "already_merged"
    NOT_FOUND = "not_found"
    INDETERMINATE = "indeterminate"


@dataclass(frozen=True, slots=True)
class PriorParentMergeEvidence:
    status: PriorParentMergeStatus
    pr_number: int | None = None
    base_ref: str = ""
    merged_at: str = ""
    reason: str = ""


MergeReachabilityProbe = Callable[[str, str], bool | None]
ReopenTimestampProvider = Callable[[], str | None]

#: #862: terminal status labels that already reflect a completed lifecycle;
#: their presence means label normalization is a no-op.
_TERMINAL_STATUS_LABELS = (StatusLabel.DONE, StatusLabel.NOT_NEEDED)


@dataclass(frozen=True, slots=True)
class PriorParentMergeReconciliation:
    """Cycle-bound evidence and side-effect audit for prior parent merges."""

    evidence_by_issue: dict[int, PriorParentMergeEvidence]
    held_issue_numbers: frozenset[int]
    # #799: issue番号で保持する。`tasks_by_issue`はグローバル（複数EPIC横断）
    # に構築されうるため、subtask_id文字列は別EPICの同名タスクと衝突しうる。
    completed_issue_numbers: frozenset[int]
    events: tuple[PriorMergeEvidenceCompletion, ...]
    # #1300: apply で書き込み（成功・失敗とも）に入ったIssue。cycle開始時の
    # listing はこの書き込みより前の値なので、同じ cycle の status repair は
    # これらを対象にしない。dry run・changed_before_repair・INDETERMINATE・
    # NOT_FOUND は書き込まないため入らない。
    repair_attempted_issue_numbers: frozenset[int] = frozenset()


def _validated_candidate(
    pr: PrRecord,
    *,
    issue_number: int,
    subtask_id: str,
    expected_base: str,
    get_last_reopened_at: ReopenTimestampProvider,
    merge_commit_is_reachable: MergeReachabilityProbe,
) -> tuple[PrRecord | None, str]:
    """Return a verified PR or the reason why a plausible candidate is unsafe."""
    if pr.state != "MERGED" or pr.base_ref != expected_base:
        return None, ""
    identity = identity_status(pr, issue_number, subtask_id)
    if identity == "none":
        return None, ""
    if identity == "conflict":
        return None, "conflicting PR branch and closing identity"
    if identity == "unknown":
        return None, "closing references unavailable"
    if pr.is_cross_repository is not False:
        return (
            (None, "missing repository identity metadata")
            if pr.is_cross_repository is None
            else (None, "")
        )
    if not pr.merged_at or not pr.merge_commit_oid:
        return None, "missing merged timestamp or merge commit metadata"
    after_reopen = is_after_reopen(pr.merged_at, get_last_reopened_at())
    if after_reopen is None:
        return None, "unparseable reopen or merge timestamp"
    if not after_reopen:
        return None, ""
    try:
        reachable = merge_commit_is_reachable(pr.merge_commit_oid, expected_base)
    except Exception:  # pragma: no cover - contract treats Forge failures uniformly  # noqa: BLE001 - boundary: unreadable merge evidence cannot prove parent integration
        reachable = None
    if reachable is None:
        return None, "could not verify merge commit in current parent tip"
    return (pr, "") if reachable else (None, "")


def evaluate_prior_parent_merge(
    *,
    issue_number: int,
    parent_issue_number: int | None,
    subtask_id: str,
    prs: Iterable[PrRecord],
    get_last_reopened_at: ReopenTimestampProvider,
    merge_commit_is_reachable: MergeReachabilityProbe,
) -> PriorParentMergeEvidence:
    """Evaluate historical PR records without allowing broad association.

    A verified result requires all of: a real parent, exact parent base, merged
    state, upstream repository identity, canonical task branch or explicit
    closing reference, complete merge metadata, a post-reopen merge time, and
    proof that the recorded merge commit remains in the current parent tip.
    """
    if parent_issue_number is None or not subtask_id:
        return PriorParentMergeEvidence(
            PriorParentMergeStatus.INDETERMINATE,
            reason="missing real child parent or subtask identity",
        )
    expected_base = f"parent/issue-{parent_issue_number}"
    cached_get_last_reopened_at = cache(get_last_reopened_at)
    candidates = [
        _validated_candidate(
            pr,
            issue_number=issue_number,
            subtask_id=subtask_id,
            expected_base=expected_base,
            get_last_reopened_at=cached_get_last_reopened_at,
            merge_commit_is_reachable=merge_commit_is_reachable,
        )
        for pr in prs
    ]
    verified = [pr for pr, _ in candidates if pr is not None]
    indeterminate_reason = next((reason for _, reason in candidates if reason), "")

    if verified:
        pr = max(verified, key=lambda candidate: candidate.merged_at)
        return PriorParentMergeEvidence(
            PriorParentMergeStatus.ALREADY_MERGED,
            pr_number=pr.number,
            base_ref=pr.base_ref,
            merged_at=pr.merged_at,
        )
    if indeterminate_reason:
        return PriorParentMergeEvidence(
            PriorParentMergeStatus.INDETERMINATE, reason=indeterminate_reason
        )
    return PriorParentMergeEvidence(PriorParentMergeStatus.NOT_FOUND)


def _merged_prs_for_parent_base(
    forge,
    base: str,
    merged_prs_by_base: dict[str, list[PrRecord] | Exception] | None,
) -> list[PrRecord]:
    if merged_prs_by_base is None:
        return cast(list[PrRecord], forge.list_merged_prs_for_base(base))
    cached = merged_prs_by_base.get(base)
    if cached is None:
        try:
            cached = forge.list_merged_prs_for_base(base)
        except Exception as error:  # noqa: BLE001 - cache lookup failures fail closed
            cached = error
        merged_prs_by_base[base] = cached
    if isinstance(cached, Exception):
        raise cached
    return cached


def _matching_current_parent(
    issue: IssueRecord, task: TaskMetadata
) -> tuple[int | None, str]:
    actual_parent = effective_parent_number(issue)
    if actual_parent != task.parent_number:
        return None, "current Issue parent differs from dispatch task parent"
    if actual_parent is None:
        return None, "current Issue has no verifiable parent"
    return actual_parent, ""


def _cached_merge_reachability_probe(
    forge, cache: dict[tuple[str, str], bool | None]
) -> MergeReachabilityProbe:
    def probe(commit_oid: str, base: str) -> bool | None:
        key = (commit_oid, base)
        if key not in cache:
            try:
                cache[key] = forge.is_merge_commit_reachable_from(commit_oid, base)
            except Exception:  # noqa: BLE001 - reachability probe failures fail closed
                # Siblings share this fail-closed result until the next cycle retries.
                cache[key] = None
        return cache[key]

    return probe


def _inspect_prior_parent_merge(
    forge,
    issue_number: int,
    task: TaskMetadata,
    issue: IssueRecord | None,
    merged_prs_by_base: dict[str, list[PrRecord] | Exception] | None,
    merge_reachability_by_key: dict[tuple[str, str], bool | None] | None,
) -> tuple[PriorParentMergeEvidence, IssueRecord | None]:
    issue = issue or forge.get_issue(issue_number)
    if issue is None:
        return (
            PriorParentMergeEvidence(
                PriorParentMergeStatus.INDETERMINATE,
                reason="current Issue metadata was unavailable",
            ),
            None,
        )
    actual_parent, parent_error = _matching_current_parent(issue, task)
    if parent_error:
        return (
            PriorParentMergeEvidence(
                PriorParentMergeStatus.INDETERMINATE,
                reason=parent_error,
            ),
            issue,
        )
    assert actual_parent is not None
    prs = _merged_prs_for_parent_base(
        forge, f"parent/issue-{actual_parent}", merged_prs_by_base
    )
    reachability_cache = (
        merge_reachability_by_key if merge_reachability_by_key is not None else {}
    )
    evidence = evaluate_prior_parent_merge(
        issue_number=issue_number,
        parent_issue_number=actual_parent,
        subtask_id=task.subtask_id,
        prs=prs,
        get_last_reopened_at=lambda: forge.get_issue_last_reopened_at(issue_number),
        merge_commit_is_reachable=_cached_merge_reachability_probe(
            forge, reachability_cache
        ),
    )
    return evidence, issue


def inspect_prior_parent_merge(
    forge,
    issue_number: int,
    task: TaskMetadata,
    issue: IssueRecord | None = None,
    merged_prs_by_base: dict[str, list[PrRecord] | Exception] | None = None,
    merge_reachability_by_key: dict[tuple[str, str], bool | None] | None = None,
) -> tuple[PriorParentMergeEvidence, IssueRecord | None]:
    """Read a current Issue and its parent-scoped PR history without mutation."""
    try:
        return _inspect_prior_parent_merge(
            forge,
            issue_number,
            task,
            issue,
            merged_prs_by_base,
            merge_reachability_by_key,
        )
    except Exception as error:  # noqa: BLE001 - evidence collection fails closed
        evidence = PriorParentMergeEvidence(
            PriorParentMergeStatus.INDETERMINATE,
            reason=f"prior merge evidence lookup failed: {type(error).__name__}",
        )
        return evidence, None


def _apply_verified_repair(
    forge, issue: IssueRecord, evidence: PriorParentMergeEvidence
) -> None:
    """Apply repair in restart-safe order after a second fresh evidence check."""
    stale_statuses = tuple(
        label for label in PRIMARY_STATUS_LABELS if label in issue.labels
    )
    transition_status_label(forge, issue.number, StatusLabel.DONE, stale_statuses)
    assert evidence.pr_number is not None
    delivery = ensure_pr_merged_notice(
        forge, issue.number, evidence.pr_number, evidence.base_ref
    )
    if not delivery.can_close:
        return
    forge.close_issue(issue.number, "completed")


def _normalize_closed_issue_label(forge, issue: IssueRecord) -> None:
    """#862: reflect verified prior-parent-merge evidence onto a closed Issue's

    labels without re-closing it or re-sending the merge notice. The Issue
    was closed by something other than Orchestune's own close path (which
    always labels before closing), so only the missing label state is
    repaired here; `close_issue`/`ensure_pr_merged_notice` must not run again
    against an already-closed Issue.

    A terminal label can already be present while a stale primary label
    (`status:queued` etc.) still lingers, if a prior attempt added the
    terminal label but then failed while removing the old one (PR #863
    review): the normal status-consistency repair skips closed Issues, so
    this path must finish that cleanup on retry rather than treating any
    terminal label as proof the Issue is already fully normalized.
    """
    stale_statuses = tuple(
        label for label in PRIMARY_STATUS_LABELS if label in issue.labels
    )
    if any(label in issue.labels for label in _TERMINAL_STATUS_LABELS):
        for stale in stale_statuses:
            forge.remove_label(issue.number, stale)
        return
    transition_status_label(forge, issue.number, StatusLabel.DONE, stale_statuses)


def _evidence_event(
    issue_number: int, evidence: PriorParentMergeEvidence
) -> PriorMergeEvidenceCompletion:
    return PriorMergeEvidenceCompletion(
        issue_number=issue_number,
        action=evidence.status.value,
        pr_number=evidence.pr_number,
        base_ref=evidence.base_ref,
        merged_at=evidence.merged_at,
        reason=evidence.reason,
    )


def _reverify_single_pr(
    forge, issue_number: int, task: TaskMetadata, pr_number: int
) -> tuple[PriorParentMergeEvidence, IssueRecord | None]:
    """Live-reverify a previously identified PR without re-listing all merged PRs."""
    try:
        fresh_issue = forge.get_issue(issue_number)
        if fresh_issue is None:
            return (
                PriorParentMergeEvidence(
                    PriorParentMergeStatus.INDETERMINATE,
                    reason="current Issue metadata was unavailable",
                ),
                None,
            )
        actual_parent, parent_error = _matching_current_parent(fresh_issue, task)
        if parent_error:
            return (
                PriorParentMergeEvidence(
                    PriorParentMergeStatus.INDETERMINATE,
                    reason=parent_error,
                ),
                fresh_issue,
            )
        fresh_pr = forge.get_pull_request(pr_number)
        if fresh_pr is None:
            return (
                PriorParentMergeEvidence(
                    PriorParentMergeStatus.INDETERMINATE,
                    reason="target PR metadata was unavailable",
                ),
                fresh_issue,
            )
        evidence = evaluate_prior_parent_merge(
            issue_number=issue_number,
            parent_issue_number=actual_parent,
            subtask_id=task.subtask_id,
            prs=(fresh_pr,),
            get_last_reopened_at=lambda: forge.get_issue_last_reopened_at(issue_number),
            merge_commit_is_reachable=lambda oid, base: (
                forge.is_merge_commit_reachable_from(oid, base)
            ),
        )
        return evidence, fresh_issue
    except Exception as error:  # noqa: BLE001 - evidence collection fails closed
        return (
            PriorParentMergeEvidence(
                PriorParentMergeStatus.INDETERMINATE,
                reason=f"prior merge evidence lookup failed: {type(error).__name__}",
            ),
            None,
        )


def _reverify_and_apply_repair(
    forge,
    issue_number: int,
    task: TaskMetadata,
    initial_evidence: PriorParentMergeEvidence | None = None,
) -> tuple[PriorMergeEvidenceCompletion, bool, bool]:
    """Freshly verify a successful scan, then apply its idempotent repair.

    Returns ``(event, completed, attempted)``; ``attempted`` is true once a
    write was started, whether or not it succeeded (#1300).
    """
    if initial_evidence is not None and initial_evidence.pr_number is not None:
        fresh, fresh_issue = _reverify_single_pr(
            forge, issue_number, task, initial_evidence.pr_number
        )
    else:
        fresh, fresh_issue = inspect_prior_parent_merge(forge, issue_number, task)
    event = _evidence_event(issue_number, fresh)
    if fresh.status is not PriorParentMergeStatus.ALREADY_MERGED or fresh_issue is None:
        return replace(event, action="prior_merge_changed_before_repair"), False, False
    if fresh_issue.state.upper() != "OPEN":
        try:
            _normalize_closed_issue_label(forge, fresh_issue)
        except Exception as error:  # noqa: BLE001 - retry idempotently next cycle
            return (
                replace(
                    event,
                    action="already_merged_repair_pending",
                    reason=f"repair failed: {type(error).__name__}",
                ),
                False,
                True,
            )
        return event, True, True
    try:
        _apply_verified_repair(forge, fresh_issue, fresh)
    except Exception as error:  # noqa: BLE001 - retry idempotently next cycle
        return (
            replace(
                event,
                action="already_merged_repair_pending",
                reason=f"repair failed: {type(error).__name__}",
            ),
            False,
            True,
        )
    return event, True, True


def _reconcile_prior_parent_merge(
    forge,
    issue_number: int,
    task: TaskMetadata,
    *,
    apply: bool,
    issue: IssueRecord | None,
    merged_prs_by_base: dict[str, list[PrRecord] | Exception],
    merge_reachability_by_key: dict[tuple[str, str], bool | None],
) -> tuple[PriorParentMergeEvidence, PriorMergeEvidenceCompletion, bool, bool]:
    evidence, _ = inspect_prior_parent_merge(
        forge,
        issue_number,
        task,
        issue,
        merged_prs_by_base,
        merge_reachability_by_key,
    )
    if evidence.status is PriorParentMergeStatus.NOT_FOUND:
        return evidence, _evidence_event(issue_number, evidence), False, False
    event = _evidence_event(issue_number, evidence)
    if evidence.status is PriorParentMergeStatus.INDETERMINATE:
        return evidence, event, False, False
    if apply:
        event, completed, attempted = _reverify_and_apply_repair(
            forge, issue_number, task, initial_evidence=evidence
        )
    else:
        event = replace(event, action="already_merged_dry_run")
        completed, attempted = True, False
    return evidence, event, completed, attempted


def reconcile_prior_parent_merges(
    forge,
    tasks_by_issue: dict[int, TaskMetadata],
    *,
    apply: bool,
    issues_by_number: dict[int, IssueRecord] | None = None,
    active_issue_numbers: frozenset[int] = frozenset(),
) -> PriorParentMergeReconciliation:
    """Repair only verified historical merges and hold only indeterminate tasks.

    In apply mode, the evaluator is repeated immediately before mutation: a
    reopen, reparent, or branch recreation observed between the initial scan
    and the close must invalidate the repair rather than be overwritten. A
    dry-run preview uses the evidence gathered during the initial scan.
    """
    evidence_by_issue: dict[int, PriorParentMergeEvidence] = {}
    held: set[int] = set()
    completed: set[int] = set()
    attempted: set[int] = set()
    events: list[PriorMergeEvidenceCompletion] = []
    merged_prs_by_base: dict[str, list[PrRecord] | Exception] = {}
    merge_reachability_by_key: dict[tuple[str, str], bool | None] = {}
    for issue_number, task in tasks_by_issue.items():
        if task.parent_number is None or not task.subtask_id:
            continue
        # A living local/cloud execution owns its worktree until GC observes a
        # natural completion.  Closing it here could strand that agent while it
        # still has unsaved work; GC re-evaluates the same evidence afterward.
        if issue_number in active_issue_numbers:
            continue
        evidence, event, repair_completed, repair_attempted = (
            _reconcile_prior_parent_merge(
                forge,
                issue_number,
                task,
                apply=apply,
                issue=(issues_by_number or {}).get(issue_number),
                merged_prs_by_base=merged_prs_by_base,
                merge_reachability_by_key=merge_reachability_by_key,
            )
        )
        evidence_by_issue[issue_number] = evidence
        if repair_attempted:
            attempted.add(issue_number)
        if evidence.status is PriorParentMergeStatus.NOT_FOUND:
            continue
        held.add(issue_number)
        if repair_completed:
            completed.add(issue_number)
        events.append(event)
    return PriorParentMergeReconciliation(
        evidence_by_issue=evidence_by_issue,
        held_issue_numbers=frozenset(held),
        completed_issue_numbers=frozenset(completed),
        events=tuple(events),
        repair_attempted_issue_numbers=frozenset(attempted),
    )


__all__ = [
    "PriorParentMergeEvidence",
    "PriorParentMergeReconciliation",
    "PriorParentMergeStatus",
    "ReopenTimestampProvider",
    "evaluate_prior_parent_merge",
    "inspect_prior_parent_merge",
    "reconcile_prior_parent_merges",
]
