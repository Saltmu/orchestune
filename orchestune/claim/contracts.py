"""Contracts and domain models for the task claiming lifecycle."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from orchestune.branch_naming import (
    DEFAULT_TASK_BRANCH_PREFIX,
    build_task_branch_name,
)
from orchestune.exit_codes import TaskExitCode, claim_failure_exit_code
from orchestune.ownership_contracts import ClaimStage as ClaimStage
from orchestune.ownership_contracts import OwnerKind as OwnerKind
from orchestune.ownership_contracts import ReservationKind as ReservationKind
from orchestune.task_metadata import TaskMetadata

ClaimExitCode = TaskExitCode


class ClaimFailureReason(str, Enum):
    """Machine-readable failure reasons for rejected or faulted claims."""

    ISSUE_NOT_FOUND = "issue_not_found"
    ISSUE_CLOSED = "issue_closed"
    ALREADY_IN_PROGRESS = "already_in_progress"
    TERMINAL_ESCALATION = "terminal_escalation"
    UNRESOLVED_DEPENDENCIES = "unresolved_dependencies"
    EXTERNAL_LOCK_CONFLICT = "external_lock_conflict"
    INVALID_RESUME = "invalid_resume"
    INVALID_BRANCH_NAME = "invalid_branch_name"
    INVALID_FOOTPRINT = "invalid_footprint"
    CLAIM_CONFLICT = "claim_conflict"
    EXISTING_CLAIM_UNRECOVERED = "existing_claim_unrecovered"
    STATE_LOCK_FAILED = "state_lock_failed"
    GIT_FETCH_FAILED = "git_fetch_failed"
    BASE_RESOLUTION_FAILED = "base_resolution_failed"
    WORKTREE_CREATION_FAILED = "worktree_creation_failed"
    STATE_SAVE_FAILED = "state_save_failed"
    LABEL_UPDATE_FAILED = "label_update_failed"
    FORGE_UNAVAILABLE = "forge_unavailable"
    NOT_AN_ISSUE = "not_an_issue"
    NO_ELIGIBLE_TASK = "no_eligible_task"
    REMOTE_LEASE_CONFLICT = "remote_lease_conflict"
    PARENT_ISSUE_NOT_CLAIMABLE = "parent_issue_not_claimable"


class ClaimConflictReason(str, Enum):
    """Machine-readable reasons that prevent a new reservation."""

    SAME_ISSUE = "same_issue"
    REPOSITORY_RESERVATION = "repository_reservation"
    FOOTPRINT_OVERLAP = "footprint_overlap"
    FORCED_SERIAL = "forced_serial"
    SHARED_CONTRACT = "shared_contract"


def failure_reason_to_exit_code(reason: ClaimFailureReason) -> ClaimExitCode:
    """Map a ClaimFailureReason to its corresponding ClaimExitCode."""
    if not isinstance(reason, ClaimFailureReason):
        raise KeyError(f"Unmapped claim failure reason: {reason!r}")
    return claim_failure_exit_code(reason.value)


@dataclass(frozen=True)
class ClaimFailure:
    """Structured diagnostics for a failed claim attempt."""

    reason: ClaimFailureReason
    message: str
    conflicting_issue_number: int | None = None
    conflicting_branch: str | None = None
    conflicting_path: Path | None = None
    next_actions: tuple[str, ...] = ()
    conflict_reason: ClaimConflictReason | None = None

    @property
    def exit_code(self) -> ClaimExitCode:
        """Derive exit code directly from the machine-readable reason."""
        return failure_reason_to_exit_code(self.reason)


@dataclass(frozen=True)
class ClaimOverlapWarning:
    """A footprint overlap between interactive reservations that does not block a claim."""

    issue_number: int
    paths: tuple[str, ...]
    branch: str | None = None
    worktree_path: Path | None = None


@dataclass(frozen=True)
class ClaimRequest:
    """Parameters required to claim an issue."""

    issue_number: int
    owner_kind: OwnerKind = OwnerKind.INTERACTIVE
    owner_id: str | None = None
    resume_claim_id: str | None = None
    adopt_pr: int | None = None
    owner_token: str | None = field(default=None, repr=False)
    dry_run: bool = False
    timeout_seconds: float | None = None
    state_path: Path | None = None
    # #943レビュー対応(Codex P1, round4): dispatchは`worktree_root`を既定値
    # （`<repo>/worktrees`）以外へ設定できる。未指定の場合、claimは既定値へ
    # 固定してしまい、実際にagentが起動されるディレクトリとdispatch自身が
    # 参照する`config.worktree_root`が食い違う。
    worktree_root: Path | None = None
    # #2065: dispatchの起動計画が解決したタスクブランチのprefix。未指定の
    # 場合は既定（`task`）。`cloud-routine`ターゲットでは計画側が`claude`を
    # 渡し、claimが作成するブランチを計画・ジャーナルと一致させる。
    branch_prefix: str | None = None
    claim_id: str | None = None

    def canonical_branch(self, issue_number: int, subtask_id: str | None) -> str:
        """このリクエストでclaimが作成するタスクブランチ名（#2065）。"""
        return build_task_branch_name(
            issue_number,
            subtask_id,
            prefix=self.branch_prefix or DEFAULT_TASK_BRANCH_PREFIX,
        )


@dataclass(frozen=True, slots=True)
class SkipSummaryEntry:
    """Reason why a candidate task was excluded from `claim --next` selection."""

    issue_number: int
    reason: str
    detail: str = ""


@dataclass(frozen=True, slots=True)
class NextClaimSelection:
    """Ranked candidate selection result from `select_next_claim_candidate`."""

    selected: TaskMetadata | None
    ranked_candidates: tuple[TaskMetadata, ...]
    skips: tuple[SkipSummaryEntry, ...]
    selection_reason: str | None = None


@dataclass(frozen=True)
class ClaimOutcome:
    """Outcome of a claim attempt."""

    success: bool
    issue_number: int
    claim_id: str | None = None
    branch: str | None = None
    worktree_path: Path | None = None
    base_ref: str | None = None
    owner_kind: OwnerKind | None = None
    reservation_kind: ReservationKind | None = None
    stage: ClaimStage | None = None
    failure: ClaimFailure | None = None
    owner_token: str | None = field(default=None, repr=False)
    warnings: tuple[ClaimOverlapWarning, ...] = ()
    lease_ref: str | None = None
    selection_reason: str | None = None
    skips: tuple[SkipSummaryEntry, ...] = ()
    existing_pr_number: int | None = None
    existing_pr_branch: str | None = None
    existing_pr_head_sha: str | None = None
    existing_pr_rollback_reason: str | None = None
    parent_issue_number: int | None = None
