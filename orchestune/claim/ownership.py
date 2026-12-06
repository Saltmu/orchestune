"""Pure reservation construction and conflict evaluation for claim ownership."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe
from typing import Protocol
from uuid import uuid4

from orchestune.claim.contracts import (
    ClaimConflictReason,
    ClaimOverlapWarning,
    ClaimRequest,
    ClaimStage,
    OwnerKind,
    ReservationKind,
)
from orchestune.claim.distributed_footprint import (
    ActiveOccupancy,
    DistributedOccupancySnapshot,
    OccupancySource,
    remote_only_occupancies,
)
from orchestune.dag.contracts import is_contract_writer
from orchestune.dag.models import is_ignored_footprint
from orchestune.ledger.active_lifecycle import (
    has_completion_reservation as has_completion_reservation,
)
from orchestune.ledger.active_records import (
    ActiveCompletionJournal,
    ActiveWorktreeCore,
    ClaimInfo,
    LaunchInfo,
)
from orchestune.ledger.run_state import ActiveWorktree, RunState
from orchestune.task_metadata import TaskMetadata


@dataclass(frozen=True, slots=True, repr=False)
class OwnerToken:
    """An owner credential whose display form never reveals its raw value."""

    value: str

    def __post_init__(self) -> None:
        if not self.value or not self.value.strip():
            raise ValueError("owner token must not be empty")

    def __repr__(self) -> str:
        return "OwnerToken(***redacted***)"

    def __str__(self) -> str:
        return "***redacted***"


__all__ = [
    "ClaimConflict",
    "ClaimConflictAssessment",
    "ClaimConflictReason",
    "ClaimConflictView",
    "OwnerToken",
    "assess_claim_conflicts",
    "build_claim_info",
    "build_reservation",
    "evaluate_claim_conflicts",
    "has_completion_reservation",
    "held_claim_next_actions",
    "new_claim_id",
    "new_owner_token",
    "owner_token_digest",
    "with_claim",
]


@dataclass(frozen=True, slots=True)
class ClaimConflict:
    """A conflict between a prospective reservation and an active reservation."""

    reason: ClaimConflictReason
    active: ActiveWorktree


class ClaimConflictView(Protocol):
    """The read-only task lookup needed for shared-contract evaluation."""

    def task(self, issue_number: int) -> TaskMetadata | None: ...


def new_claim_id() -> str:
    """Create an opaque, collision-resistant claim identifier."""
    return f"claim-{uuid4().hex}"


def new_owner_token() -> OwnerToken:
    """Create a high-entropy owner token with a redacted representation."""
    return OwnerToken(token_urlsafe(32))


def owner_token_digest(token: OwnerToken | str) -> str:
    """Return a one-way digest suitable for durable owner-token comparison."""
    value = token.value if isinstance(token, OwnerToken) else token
    if not value or not value.strip():
        raise ValueError("owner token must not be empty")
    return sha256(value.encode("utf-8")).hexdigest()


def build_claim_info(request: ClaimRequest, task_metadata: TaskMetadata) -> ClaimInfo:
    """Build claim identity for interactive or dispatch records without I/O."""
    footprint = tuple(task_metadata.footprint)
    if not request.owner_token or not request.owner_token.strip():
        raise ValueError("owner token must be generated and retained by the caller")
    token = OwnerToken(request.owner_token)
    reservation_kind = (
        ReservationKind.FOOTPRINT if footprint else ReservationKind.REPOSITORY
    )
    claim_id = (
        request.claim_id.strip()
        if request.claim_id and request.claim_id.strip()
        else new_claim_id()
    )
    return ClaimInfo(
        owner_kind=request.owner_kind.value,
        claim_id=claim_id,
        claim_stage=ClaimStage.RESERVED.value,
        reservation_kind=reservation_kind.value,
        owner_token_digest=owner_token_digest(token),
    )


def build_reservation(
    request: ClaimRequest, task_metadata: TaskMetadata
) -> ActiveWorktree:
    """Build a reservation from upstream-canonicalized footprint paths."""
    return ActiveWorktree.from_records(
        core=ActiveWorktreeCore(
            request.issue_number, "", "", tuple(task_metadata.footprint)
        ),
        launch=LaunchInfo(),
        claim=build_claim_info(request, task_metadata),
        completion=ActiveCompletionJournal(),
    )


def with_claim(active: ActiveWorktree, claim: ClaimInfo) -> ActiveWorktree:
    """Return a copy replacing only claim-owned fields through the owner boundary."""
    if not isinstance(claim, ClaimInfo):
        raise TypeError("claim must be ClaimInfo")
    return replace(active, claim=claim)


def _is_repository_reservation(reservation: ActiveWorktree) -> bool:
    return reservation.claim.reservation_kind == ReservationKind.REPOSITORY.value


def _shared_contract_conflicts(
    reservation_task: TaskMetadata | None, active_task: TaskMetadata | None
) -> bool:
    if reservation_task is None or active_task is None:
        return False
    return (
        is_contract_writer(reservation_task)
        and is_contract_writer(active_task)
        and reservation_task.shared_contract is not None
        and reservation_task.shared_contract == active_task.shared_contract
    )


@dataclass(frozen=True, slots=True)
class ClaimConflictAssessment:
    """A blocking conflict, if any, plus overlaps that only warrant a warning."""

    conflict: ClaimConflict | None
    warnings: tuple[ClaimOverlapWarning, ...] = ()


def _is_interactive(reservation: ActiveWorktree) -> bool:
    return reservation.claim.owner_kind == OwnerKind.INTERACTIVE.value


def _overlap_warning(
    active: ActiveWorktree, overlap: tuple[str, ...]
) -> ClaimOverlapWarning:
    return ClaimOverlapWarning(
        issue_number=active.core.issue_number,
        paths=overlap,
        branch=active.core.branch or None,
        worktree_path=Path(active.core.worktree_path)
        if active.core.worktree_path
        else None,
    )


def _synthetic_active_from_occupancy(occ: ActiveOccupancy) -> ActiveWorktree:
    reservation_kind = (
        ReservationKind.REPOSITORY.value
        if occ.is_repository_reservation
        else ReservationKind.FOOTPRINT.value
    )
    valid_owner = (
        occ.owner_kind if occ.owner_kind in ("dispatch", "interactive") else "dispatch"
    )
    return ActiveWorktree.from_records(
        core=ActiveWorktreeCore(occ.issue_number, "", "", occ.footprint),
        launch=LaunchInfo(),
        claim=ClaimInfo(
            owner_kind=valid_owner,
            claim_id=occ.claim_id or "",
            reservation_kind=reservation_kind,
        ),
        completion=ActiveCompletionJournal(),
    )


def _conflict_with_distributed_occupancy(
    reservation: ActiveWorktree,
    reservation_task: TaskMetadata | None,
    occ: ActiveOccupancy,
    *,
    ignore_patterns: tuple[re.Pattern[str], ...] = (),
) -> ClaimConflict | None:
    if occ.is_unparseable_lease:
        return ClaimConflict(
            ClaimConflictReason.REPOSITORY_RESERVATION,
            _synthetic_active_from_occupancy(occ),
        )
    if occ.issue_number == reservation.core.issue_number:
        return ClaimConflict(
            ClaimConflictReason.SAME_ISSUE,
            _synthetic_active_from_occupancy(occ),
        )
    if _is_repository_reservation(reservation) or occ.is_repository_reservation:
        return ClaimConflict(
            ClaimConflictReason.REPOSITORY_RESERVATION,
            _synthetic_active_from_occupancy(occ),
        )
    raw_overlap = set(reservation.core.declared_footprint) & set(occ.footprint)
    effective_overlap = (
        {p for p in raw_overlap if not is_ignored_footprint(p, ignore_patterns)}
        if ignore_patterns
        else raw_overlap
    )
    if effective_overlap:
        return ClaimConflict(
            ClaimConflictReason.FOOTPRINT_OVERLAP,
            _synthetic_active_from_occupancy(occ),
        )
    if (
        reservation_task is not None
        and is_contract_writer(reservation_task)
        and occ.writes_shared_contract
        and reservation_task.shared_contract is not None
        and reservation_task.shared_contract in occ.all_shared_contracts()
    ):
        return ClaimConflict(
            ClaimConflictReason.SHARED_CONTRACT,
            _synthetic_active_from_occupancy(occ),
        )
    return None


def _check_distributed_conflicts(
    reservation: ActiveWorktree,
    reservation_task: TaskMetadata | None,
    run_state: RunState,
    distributed: DistributedOccupancySnapshot,
    *,
    ignore_patterns: tuple[re.Pattern[str], ...] = (),
) -> ClaimConflict | None:
    del (
        run_state
    )  # Local active_worktrees are already evaluated with warning semantics.
    if distributed.read_error is not None:
        return ClaimConflict(
            ClaimConflictReason.REPOSITORY_RESERVATION,
            _synthetic_active_from_occupancy(
                ActiveOccupancy(
                    issue_number=0,
                    owner_kind="unknown",
                    footprint=(),
                    shared_contract=None,
                    source=OccupancySource.REMOTE_LEASE,
                    is_repository_reservation=True,
                    is_unparseable_lease=True,
                )
            ),
        )
    for occ in remote_only_occupancies(distributed).occupancies:
        conflict = _conflict_with_distributed_occupancy(
            reservation, reservation_task, occ, ignore_patterns=ignore_patterns
        )
        if conflict is not None:
            return conflict
    return None


def _is_strong_exclusion(active: ActiveWorktree) -> bool:
    return (
        active.launch.forced_serial
        or _is_repository_reservation(active)
        or active.claim.claim_stage == ClaimStage.RESERVED
        or active.claim.claim_stage == ClaimStage.RESERVED.value
    )


def assess_claim_conflicts(
    reservation: ActiveWorktree,
    run_state: RunState,
    view: ClaimConflictView,
    *,
    distributed: DistributedOccupancySnapshot | None = None,
    ignore_patterns: Iterable[re.Pattern[str]] | None = None,
) -> ClaimConflictAssessment:
    """Scan every active reservation for a blocking conflict and overlap warnings.

    A plain footprint overlap only warns when both reservations are interactive:
    people on both sides can coordinate the merge. Overlap with a dispatch
    reservation, and every other reason, still blocks. The scan continues past
    warned overlaps so a later blocking reservation is never missed.

    Assumes footprint paths on both ``reservation`` and active worktrees in
    ``run_state`` are canonical POSIX paths (normalized on reservation build
    and on run state loading).
    """
    patterns = (
        tuple(ignore_patterns)
        if ignore_patterns is not None
        else tuple(getattr(getattr(view, "config", None), "dag_ignore_patterns", ()))
    )
    reservation_task = view.task(reservation.core.issue_number)
    warnings: list[ClaimOverlapWarning] = []
    for active in run_state.active_worktrees.values():
        conflict, overlap = _conflict_with_active(
            reservation, reservation_task, active, view, ignore_patterns=patterns
        )
        if conflict is not None:
            return ClaimConflictAssessment(conflict, tuple(warnings))
        if overlap:
            warnings.append(_overlap_warning(active, overlap))
    if distributed is not None:
        dist_conflict = _check_distributed_conflicts(
            reservation,
            reservation_task,
            run_state,
            distributed,
            ignore_patterns=patterns,
        )
        if dist_conflict is not None:
            return ClaimConflictAssessment(dist_conflict, tuple(warnings))
    return ClaimConflictAssessment(None, tuple(warnings))


def evaluate_claim_conflicts(
    reservation: ActiveWorktree, run_state: RunState, view: ClaimConflictView
) -> ClaimConflict | None:
    """Return the first active reservation that excludes ``reservation``."""
    return assess_claim_conflicts(reservation, run_state, view).conflict


def _conflict_with_active(
    reservation: ActiveWorktree,
    reservation_task: TaskMetadata | None,
    active: ActiveWorktree,
    view: ClaimConflictView,
    *,
    ignore_patterns: tuple[re.Pattern[str], ...] = (),
) -> tuple[ClaimConflict | None, tuple[str, ...]]:
    """Return a blocking conflict with ``active``, else the overlap to warn about."""
    if active.core.issue_number == reservation.core.issue_number:
        return ClaimConflict(ClaimConflictReason.SAME_ISSUE, active), ()
    if _is_repository_reservation(reservation) or _is_repository_reservation(active):
        return ClaimConflict(ClaimConflictReason.REPOSITORY_RESERVATION, active), ()
    raw_overlap = tuple(
        sorted(
            set(reservation.core.declared_footprint)
            & set(active.core.declared_footprint)
        )
    )
    overlap = (
        raw_overlap
        if (_is_strong_exclusion(active) or not ignore_patterns)
        else tuple(
            p for p in raw_overlap if not is_ignored_footprint(p, ignore_patterns)
        )
    )
    footprint_overlap = bool(overlap)
    if active.launch.forced_serial and footprint_overlap:
        return ClaimConflict(ClaimConflictReason.FORCED_SERIAL, active), ()
    if footprint_overlap and not (
        _is_interactive(reservation) and _is_interactive(active)
    ):
        return ClaimConflict(ClaimConflictReason.FOOTPRINT_OVERLAP, active), ()
    if _shared_contract_conflicts(
        reservation_task, view.task(active.core.issue_number)
    ):
        return ClaimConflict(ClaimConflictReason.SHARED_CONTRACT, active), ()
    return None, overlap


def held_claim_next_actions(active: ActiveWorktree) -> tuple[str, ...]:
    """Recovery hints for a re-claim rejected because the issue is already held."""
    n = active.core.issue_number
    actions = []
    if active.core.worktree_path:
        actions.append(
            f"Continue work in the existing worktree: {active.core.worktree_path}"
        )
    if active.claim.owner_kind != OwnerKind.INTERACTIVE.value:
        if _is_repository_reservation(active):
            actions.append("The claim already reserves the whole repository.")
        elif (
            active.claim.claim_stage == ClaimStage.COMPLETED.value
            and not has_completion_reservation(active)
        ):
            actions.append(
                "If the task needs files outside its reservation, run: "
                f"orchestune agent claim {n} --apply --amend-footprint --add-path <path>... "
                f"(if rejected due to conflicts, run: orchestune agent complete --apply --issue {n} --result blocked --reason footprint-expansion-required)"
            )
        else:
            actions.append(
                "If the task needs files outside its reservation (and amendment is unavailable due to claim stage), run: orchestune agent complete --apply "
                f"--issue {n} --result blocked --reason footprint-expansion-required"
            )
        return tuple(actions)
    if active.claim.claim_id:
        actions.append(
            f"If the claim was interrupted, run: orchestune agent claim {n} --apply --resume {active.claim.claim_id}"
        )
    if _is_repository_reservation(active):
        actions.append("The claim already reserves the whole repository.")
    elif (
        active.claim.claim_stage == ClaimStage.COMPLETED.value
        and not has_completion_reservation(active)
    ):
        actions.append(
            "If the task needs files outside its reservation, update the Issue footprint "
            f"and run: orchestune agent claim {n} --apply --amend-footprint"
        )
    return tuple(actions)
