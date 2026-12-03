"""Preflight validation and base resolution for task claim operations."""

from __future__ import annotations

import subprocess
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from orchestune.claim.contracts import (
    ClaimFailure,
    ClaimFailureReason,
    ReservationKind,
)
from orchestune.claim.distributed_footprint import (
    DistributedOccupancySnapshot,
    OccupancySource,
    find_distributed_conflicts,
)
from orchestune.dependencies.assessment import (
    DependencyAssessment,
    DependencyState,
)
from orchestune.dependencies.policy import (
    DependencyPolicyView,
    decide_stack_target,
    has_pending_dependencies,
)
from orchestune.forge import ForgeError
from orchestune.issue_parsing import (
    effective_parent_number,
    parse_task_from_issue,
)
from orchestune.labels import StatusLabel
from orchestune.ledger.status_labels import (
    PRIMARY_STATUS_LABELS,
    TERMINAL_ESCALATION_LABELS,
)
from orchestune.lock_contracts import (
    KIND_BRANCH,
    KIND_PR,
    ExternalLockConflict,
    ExternalLockScanResult,
)
from orchestune.models import IssueRecord
from orchestune.task_metadata import TaskMetadata


@runtime_checkable
class ClaimBaseResolutionView(DependencyPolicyView, Protocol):
    """Protocol for resolving stack target, dependencies, and parent issue bases."""

    default_base: str

    def assess_dependencies(self, issue_number: int) -> DependencyAssessment | None: ...

    def canonical_branch(self, issue_number: int) -> str | None: ...

    def parent_issue_number(self, issue_number: int) -> int | None: ...


@dataclass(frozen=True)
class ClaimBaseDecision:
    """Outcome of resolving the base branch and kind for a claim attempt."""

    allowed: bool
    base_ref: str | None = None
    kind: str | None = None  # "stack" | "normal"
    target_issue_number: int | None = None
    failure: ClaimFailure | None = None


@dataclass(frozen=True)
class PreflightDecision:
    """Evaluation result of preflight claim requirements."""

    allowed: bool
    issue_number: int
    subtask_id: str | None = None
    base_ref: str | None = None
    reservation_kind: ReservationKind = ReservationKind.FOOTPRINT
    failure: ClaimFailure | None = None
    stack_target_issue_number: int | None = None
    task: TaskMetadata | None = None


def resolve_claim_subtask_id(
    issue: IssueRecord, *, task: TaskMetadata | None = None
) -> str:
    """Resolve a stable subtask identifier for branch naming and tracking.

    Prioritizes subtask_id declared in Footprint YAML. If absent, empty,
    or if the YAML block is missing/malformed, generates a stable ID
    derived from the issue number (independent of issue title changes).
    """
    resolved_task = task if task is not None else parse_task_from_issue(issue)
    return resolved_task.subtask_id or f"task-{issue.number}"


def _base_ref_for_parent(default_base: str, parent_issue_number: int | None) -> str:
    """Return parent branch if parent exists, else fall back to default base."""
    if parent_issue_number is not None:
        return f"parent/issue-{parent_issue_number}"
    return default_base


def resolve_claim_base(
    issue_number: int,
    view: ClaimBaseResolutionView,
    *,
    default_base: str = "origin/main",
) -> ClaimBaseDecision:
    """Resolve base branch and stack/normal mode, rejecting unresolvable dependencies."""
    decision = decide_stack_target(issue_number, view)

    if decision.target is not None:
        return ClaimBaseDecision(
            allowed=True,
            base_ref=decision.target.branch,
            kind="stack",
            target_issue_number=decision.target.issue_number,
        )

    if decision.reason == "no-stack-dependency":
        parent_num = view.parent_issue_number(issue_number)
        effective_default = getattr(view, "default_base", default_base) or default_base
        base_ref = _base_ref_for_parent(effective_default, parent_num)
        return ClaimBaseDecision(allowed=True, base_ref=base_ref, kind="normal")

    return ClaimBaseDecision(
        allowed=False,
        failure=ClaimFailure(
            reason=ClaimFailureReason.UNRESOLVED_DEPENDENCIES,
            message=f"Dependency policy rejected claim for issue #{issue_number}: {decision.reason}",
            conflicting_issue_number=decision.blocking_issue_number,
        ),
    )


def _check_external_lock_conflicts(
    issue_number: int,
    labels: set[str],
    external_locks: ExternalLockScanResult | None,
) -> ClaimFailure | None:
    conflicts: tuple[ExternalLockConflict, ...] = ()
    if external_locks and issue_number in external_locks.conflicts:
        conflicts = external_locks.conflicts[issue_number]

    if StatusLabel.EXTERNAL_LOCK in labels or conflicts:
        conflicting_branch: str | None = None
        conflicting_issue: int | None = None
        reasons: list[str] = []

        for conflict in conflicts:
            reasons.append(f"{conflict.kind}:{conflict.source}")
            if conflict.kind == KIND_BRANCH and conflicting_branch is None:
                conflicting_branch = conflict.source
            elif (
                conflict.kind == KIND_PR
                and conflicting_issue is None
                and conflict.source.startswith("#")
            ):
                try:
                    conflicting_issue = int(conflict.source[1:])
                except ValueError:
                    pass

        msg = f"Issue #{issue_number} is locked against external branches/PRs."
        if reasons:
            msg += f" (conflicts: {', '.join(reasons)})"

        return ClaimFailure(
            reason=ClaimFailureReason.EXTERNAL_LOCK_CONFLICT,
            message=msg,
            conflicting_branch=conflicting_branch,
            conflicting_issue_number=conflicting_issue,
        )

    return None


def _check_status_labels(
    issue_number: int,
    label_set: set[str],
) -> ClaimFailure | None:
    terminal = [lbl for lbl in label_set if lbl in TERMINAL_ESCALATION_LABELS]
    if terminal:
        return ClaimFailure(
            reason=ClaimFailureReason.TERMINAL_ESCALATION,
            message=f"Issue #{issue_number} has terminal escalation: {', '.join(terminal)}.",
        )

    if StatusLabel.IN_PROGRESS in label_set:
        return ClaimFailure(
            reason=ClaimFailureReason.ALREADY_IN_PROGRESS,
            message=f"Issue #{issue_number} is already in progress.",
        )

    primary_present = [lbl for lbl in label_set if lbl in PRIMARY_STATUS_LABELS]
    if len(primary_present) > 1:
        return ClaimFailure(
            reason=ClaimFailureReason.CLAIM_CONFLICT,
            message=f"Issue #{issue_number} has conflicting primary status labels: {', '.join(primary_present)}.",
        )

    if StatusLabel.DONE in label_set or StatusLabel.NOT_NEEDED in label_set:
        return ClaimFailure(
            reason=ClaimFailureReason.CLAIM_CONFLICT,
            message=f"Issue #{issue_number} is already marked done/not-needed.",
        )

    return None


def _evaluate_footprint_reservation(
    task: TaskMetadata,
) -> tuple[ReservationKind, ClaimFailure | None]:
    if task.yaml_error:
        return ReservationKind.REPOSITORY, None
    if task.footprint_error is not None:
        failure = ClaimFailure(
            reason=ClaimFailureReason.INVALID_FOOTPRINT,
            message=task.footprint_error,
            next_actions=(
                "Fix the `footprint` list in the Issue body (repository-relative paths only) and retry.",
            ),
        )
        return ReservationKind.REPOSITORY, failure
    if task.footprint:
        return ReservationKind.FOOTPRINT, None
    return ReservationKind.REPOSITORY, None


def _resolve_reservation_kind(
    issue_or_task: IssueRecord | TaskMetadata,
) -> ReservationKind:
    task = (
        issue_or_task
        if isinstance(issue_or_task, TaskMetadata)
        else parse_task_from_issue(issue_or_task)
    )
    kind, _ = _evaluate_footprint_reservation(task)
    return kind


def _check_dependencies_without_view(
    issue_number: int,
    label_set: set[str],
    assessment: DependencyAssessment | None,
) -> ClaimFailure | None:
    if StatusLabel.BLOCKED in label_set:
        return ClaimFailure(
            reason=ClaimFailureReason.UNRESOLVED_DEPENDENCIES,
            message=f"Issue #{issue_number} is status:blocked but no resolution view is provided to verify stack eligibility.",
        )

    if assessment is not None and has_pending_dependencies(assessment):
        unresolved = [
            d.issue_number
            for d in assessment.resolved
            if d.state is not DependencyState.COMPLETED
        ]
        return ClaimFailure(
            reason=ClaimFailureReason.UNRESOLVED_DEPENDENCIES,
            message=f"Issue #{issue_number} has pending dependencies.",
            conflicting_issue_number=unresolved[0] if unresolved else None,
        )
    return None


def _resolve_dependencies_and_base(
    issue_number: int,
    label_set: set[str],
    assessment: DependencyAssessment | None,
    view: ClaimBaseResolutionView | None,
    default_base: str,
    *,
    parent_issue_number: int | None = None,
) -> tuple[ClaimFailure | None, str | None, int | None]:
    if view is not None:
        base_decision = resolve_claim_base(
            issue_number, view, default_base=default_base
        )
        if not base_decision.allowed:
            return base_decision.failure, None, None

        if StatusLabel.BLOCKED in label_set and base_decision.kind != "stack":
            return (
                ClaimFailure(
                    reason=ClaimFailureReason.UNRESOLVED_DEPENDENCIES,
                    message=f"Issue #{issue_number} is status:blocked but not stack-eligible.",
                ),
                None,
                None,
            )
        return None, base_decision.base_ref, base_decision.target_issue_number

    failure = _check_dependencies_without_view(issue_number, label_set, assessment)
    if failure is not None:
        return failure, None, None

    base_ref = _base_ref_for_parent(default_base, parent_issue_number)
    return None, base_ref, None


def _validate_issue_and_labels(
    issue: IssueRecord | None,
    labels: Sequence[str] | Iterable[str] | None,
    external_locks: ExternalLockScanResult | None,
) -> tuple[int, set[str], ClaimFailure | None]:
    if issue is None:
        return (
            0,
            set(),
            ClaimFailure(
                reason=ClaimFailureReason.ISSUE_NOT_FOUND,
                message="Issue was not found.",
            ),
        )
    if issue.state.upper() != "OPEN":
        return (
            issue.number,
            set(),
            ClaimFailure(
                reason=ClaimFailureReason.ISSUE_CLOSED,
                message=f"Issue #{issue.number} is closed.",
            ),
        )

    label_set = set(labels if labels is not None else issue.labels)
    failure = _check_status_labels(issue.number, label_set)
    if failure is None:
        failure = _check_external_lock_conflicts(
            issue.number, label_set, external_locks
        )
    return issue.number, label_set, failure


def _validate_issue_not_pr(issue_number: int, forge: Any) -> ClaimFailure | None:
    if forge is None or not hasattr(forge, "get_issue_reference"):
        return None
    try:
        ref = forge.get_issue_reference(issue_number)
        if ref is not None and getattr(ref, "is_pull_request", None) is True:
            return ClaimFailure(
                reason=ClaimFailureReason.NOT_AN_ISSUE,
                message=f"#{issue_number} is a pull request, not an issue.",
            )
    except (ForgeError, subprocess.CalledProcessError, OSError) as exc:
        return ClaimFailure(
            reason=ClaimFailureReason.FORGE_UNAVAILABLE,
            message=f"Failed to verify whether #{issue_number} is an issue: {exc}",
        )
    return None


def _check_distributed_preflight(
    task: TaskMetadata,
    distributed: DistributedOccupancySnapshot,
) -> ClaimFailure | None:
    if distributed.read_error is not None:
        return ClaimFailure(
            reason=ClaimFailureReason.GIT_FETCH_FAILED,
            message=f"Failed to read remote lease state: {distributed.read_error}",
        )
    remote_only = DistributedOccupancySnapshot(
        occupancies=tuple(
            occ
            for occ in distributed.occupancies
            if occ.is_unparseable_lease
            or occ.source is not OccupancySource.LOCAL_ACTIVE
        ),
        read_error=None,
    )
    conflicts = find_distributed_conflicts(
        task, remote_only, candidate_owner_kind="unknown"
    )
    if not conflicts:
        return None
    first = conflicts[0]
    if first.is_unparseable_lease:
        return ClaimFailure(
            reason=ClaimFailureReason.CLAIM_CONFLICT,
            message="Unparseable remote lease detected (Fail-Closed).",
            conflicting_issue_number=first.issue_number or None,
        )
    return ClaimFailure(
        reason=ClaimFailureReason.CLAIM_CONFLICT,
        message=(
            f"Issue #{task.issue_number} conflicts with remote occupancy "
            f"#{first.issue_number} ({first.source.value})."
        ),
        conflicting_issue_number=first.issue_number or None,
    )


def _distributed_read_error_decision(
    issue: IssueRecord | None, distributed: DistributedOccupancySnapshot | None
) -> PreflightDecision | None:
    if distributed is None or distributed.read_error is None:
        return None
    err = ClaimFailure(
        ClaimFailureReason.GIT_FETCH_FAILED,
        f"Failed to read remote lease state: {distributed.read_error}",
    )
    return PreflightDecision(
        allowed=False,
        issue_number=issue.number if issue is not None else 0,
        failure=err,
    )


def evaluate_claim_preflight(
    issue: IssueRecord | None,
    labels: Sequence[str] | Iterable[str] | None = None,
    assessment: DependencyAssessment | None = None,
    external_locks: ExternalLockScanResult | None = None,
    *,
    view: ClaimBaseResolutionView | None = None,
    default_base: str = "origin/main",
    forge: Any = None,
    distributed: DistributedOccupancySnapshot | None = None,
) -> PreflightDecision:
    """Validate issue status, labels, and dependencies before attempting claim."""
    if err_decision := _distributed_read_error_decision(issue, distributed):
        return err_decision
    issue_num, label_set, failure = _validate_issue_and_labels(
        issue, labels, external_locks
    )
    if failure is not None or issue is None:
        return PreflightDecision(allowed=False, issue_number=issue_num, failure=failure)

    pr_failure = _validate_issue_not_pr(issue.number, forge)
    if pr_failure is not None:
        return PreflightDecision(
            allowed=False, issue_number=issue.number, failure=pr_failure
        )

    task = parse_task_from_issue(issue)
    subtask_id = resolve_claim_subtask_id(issue, task=task)
    reservation_kind, failure = _evaluate_footprint_reservation(task)
    if failure is None and distributed is not None:
        failure = _check_distributed_preflight(task, distributed)
    base_ref, stack_target = None, None
    if failure is None:
        parent_number = effective_parent_number(issue) if view is None else None
        failure, base_ref, stack_target = _resolve_dependencies_and_base(
            issue.number,
            label_set,
            assessment,
            view,
            default_base,
            parent_issue_number=parent_number,
        )

    return PreflightDecision(
        allowed=failure is None,
        issue_number=issue.number,
        subtask_id=subtask_id,
        base_ref=base_ref,
        reservation_kind=reservation_kind,
        failure=failure,
        stack_target_issue_number=stack_target,
        task=task,
    )


__all__ = [
    "ClaimBaseDecision",
    "ClaimBaseResolutionView",
    "PreflightDecision",
    "evaluate_claim_preflight",
    "resolve_claim_base",
    "resolve_claim_subtask_id",
]
