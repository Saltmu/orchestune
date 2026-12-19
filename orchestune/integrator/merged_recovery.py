"""Fail-closed, idempotent ledger convergence for manually merged PRs (#2572)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from orchestune.forge import Forge

_INCLUDED_LABEL = "integration:included"


@dataclass(frozen=True)
class VerifiedMergedChild:
    """One child issue proven included in a reachable merged PR."""

    issue_number: int
    subtask_id: str
    issue_state: str
    status_labels: frozenset[str]


@dataclass(frozen=True)
class MergedRecoveryResult:
    """Structured outcome of reconciling merged PRs against the issue ledger."""

    recovered_children: tuple[int, ...] = ()
    newly_included: tuple[int, ...] = ()
    closed_issues: tuple[int, ...] = ()
    failed_label_issues: tuple[int, ...] = ()
    unverified_prs: tuple[int, ...] = ()

    @property
    def changed(self) -> bool:
        return bool(self.newly_included or self.closed_issues)

    def to_report_fields(self) -> dict[str, Any]:
        return {
            "recovered_merged_children": list(self.recovered_children),
            "merged_recovery_changed": self.changed,
            "newly_included": list(self.newly_included),
            "closed_issues": list(self.closed_issues),
            "unverified_merged_prs": list(self.unverified_prs),
        }


def _reconcile_one_child(
    forge: Forge,
    child: VerifiedMergedChild,
    pr_number: int,
    base_branch_name: str,
    *,
    newly_included: list[int],
    closed_issues: list[int],
    failed_label_issues: list[int],
) -> bool:
    """Apply missing included label and close only verified OPEN children."""
    if _INCLUDED_LABEL not in child.status_labels:
        try:
            forge.add_label(child.issue_number, _INCLUDED_LABEL)
        except Exception:  # noqa: BLE001 - fail-closed: skip close when label write fails
            failed_label_issues.append(child.issue_number)
            return False
        newly_included.append(child.issue_number)
    if child.issue_state.upper() != "CLOSED":
        comment = (
            f"Confirmed merged via PR #{pr_number} into `{base_branch_name}` "
            "(post-merge ledger reconciliation)."
        )
        forge.close_issue(child.issue_number, "completed", comment=comment)
        closed_issues.append(child.issue_number)
    return True


def _is_pr_merge_reachable(forge: Forge, pr: Any, base_branch_name: str) -> bool:
    merge_oid = getattr(pr, "merge_commit_sha", None) or getattr(
        pr, "merge_commit_oid", None
    )
    if not merge_oid or getattr(pr, "base_ref", None) != base_branch_name:
        return False
    try:
        return bool(forge.is_merge_commit_reachable_from(merge_oid, base_branch_name))
    except Exception:  # noqa: BLE001 - fail-closed: unreachable/unknown merge is unverified
        return False


def reconcile_merged_attempts(
    forge: Forge,
    base_branch: str,
    *,
    child_resolver: Callable[[Any], Sequence[VerifiedMergedChild] | None],
) -> MergedRecoveryResult:
    """Idempotently converge labels and issue states for verified merged PRs.

    Never infers merges from missing open PRs, labels alone, or PR body text.
    Never closes a child whose ``integration:included`` label write failed.
    """
    base_branch_name = base_branch.removeprefix("origin/")
    merged_prs = forge.list_merged_prs_for_base(base_branch_name)
    recovered: list[int] = []
    newly_included: list[int] = []
    closed_issues: list[int] = []
    failed_label_issues: list[int] = []
    unverified_prs: list[int] = []

    for pr in merged_prs:
        pr_number = int(pr.number)
        if not _is_pr_merge_reachable(forge, pr, base_branch_name):
            unverified_prs.append(pr_number)
            continue
        children = child_resolver(pr)
        if not children:
            unverified_prs.append(pr_number)
            continue
        for child in children:
            if _reconcile_one_child(
                forge,
                child,
                pr_number,
                base_branch_name,
                newly_included=newly_included,
                closed_issues=closed_issues,
                failed_label_issues=failed_label_issues,
            ):
                recovered.append(child.issue_number)

    return MergedRecoveryResult(
        recovered_children=tuple(dict.fromkeys(recovered)),
        newly_included=tuple(dict.fromkeys(newly_included)),
        closed_issues=tuple(dict.fromkeys(closed_issues)),
        failed_label_issues=tuple(dict.fromkeys(failed_label_issues)),
        unverified_prs=tuple(dict.fromkeys(unverified_prs)),
    )
