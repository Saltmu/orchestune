"""Pure retry decisions shared by every path that requeues a task (#1189).

This module owns the *meaning* of a retry limit, pending-reservation reuse and the
exponential backoff schedule. Callers own persistence and external effects (ledger
saves, labels, comments, worktree removal) and decide where ``pending`` is cleared.

It knows nothing about ``DispatcherConfig``, the ledger DTOs, the forge or the clock:
the caller passes plain numbers and the current time.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any

# Defaults for the finite retry settings. ``DispatcherConfig`` references these so a
# default is changed in exactly one place.
DEFAULT_REVIEW_TIMEOUT_MAX_ATTEMPTS = 2
DEFAULT_REVIEW_TIMEOUT_BACKOFF_SECONDS = 60
DEFAULT_EARLY_DEATH_MAX_RETRIES = 2
DEFAULT_EARLY_DEATH_BACKOFF_SECONDS = 60
DEFAULT_MAX_USAGE_LIMIT_RETRIES = 2
DEFAULT_USAGE_LIMIT_BACKOFF_SECONDS = 900
DEFAULT_USAGE_LIMIT_RESET_GRACE_SECONDS = 30
DEFAULT_BACKOFF_JITTER_RATIO = 0.2
# C4 (#2617): initial cap for automatic cross-EPIC conflict re-resolution attempts.
DEFAULT_CONFLICT_RESOLUTION_MAX_ATTEMPTS = 2


@dataclass(frozen=True)
class RetryPolicy:
    """How many requeues are allowed and the base backoff for the first one."""

    max_requeues: int
    backoff_seconds: float


@dataclass(frozen=True)
class RetryState:
    """The persisted retry bookkeeping of one retry kind for one task."""

    count: int = 0
    retry_at: float = 0.0
    pending: bool = False


class RetryDisposition(Enum):
    NEW = "new"
    RESUME = "resume"
    EXHAUSTED = "exhausted"


@dataclass(frozen=True)
class RetryPlan:
    disposition: RetryDisposition
    state: RetryState


def review_timeout_policy(
    max_attempts: int,
    backoff_seconds: float = DEFAULT_REVIEW_TIMEOUT_BACKOFF_SECONDS,
) -> RetryPolicy:
    """The configured number N counts attempts: the last timeout is terminal.

    N therefore allows N-1 requeues. The backoff is irrelevant to a pure
    classification, so it may be omitted when only the disposition is needed.
    """
    return RetryPolicy(max_requeues=max_attempts - 1, backoff_seconds=backoff_seconds)


def early_death_policy(
    max_retries: int,
    backoff_seconds: float = DEFAULT_EARLY_DEATH_BACKOFF_SECONDS,
) -> RetryPolicy:
    """The configured number N counts retries: N allows exactly N requeues."""
    return RetryPolicy(max_requeues=max_retries, backoff_seconds=backoff_seconds)


def usage_limit_policy(
    max_retries: int,
    backoff_seconds: float = DEFAULT_USAGE_LIMIT_BACKOFF_SECONDS,
) -> RetryPolicy:
    """#1270: N counts additional launches after session-limit exits: N allows N requeues.

    The backoff only applies while the reset time is unknown; a known reset
    overrides ``retry_at`` in ``usage_limit.plan_usage_limit_retry``.
    """
    return RetryPolicy(max_requeues=max_retries, backoff_seconds=backoff_seconds)


def retry_disposition(
    policy: RetryPolicy, count: int, pending: bool
) -> RetryDisposition:
    """Single owner of the limit comparison.

    A pending reservation is always resumed, even when the limit has since been
    lowered, so a retry that was already reserved is never counted twice.
    """
    if pending:
        return RetryDisposition.RESUME
    if count >= policy.max_requeues:
        return RetryDisposition.EXHAUSTED
    return RetryDisposition.NEW


def deterministic_backoff_jitter(
    base_seconds: float,
    *,
    issue_number: int | None,
    retry_count: int = 0,
    max_ratio: float = DEFAULT_BACKOFF_JITTER_RATIO,
) -> float:
    """Compute deterministic jitter in [0, base_seconds * max_ratio) from issue/retry."""
    if issue_number is None or base_seconds <= 0 or max_ratio <= 0:
        return 0.0
    digest = hashlib.sha256(f"{issue_number}:{retry_count}".encode()).digest()
    raw = int.from_bytes(digest[:4], "big")
    fraction = raw / (2**32)
    return base_seconds * max_ratio * fraction


def plan_retry(
    policy: RetryPolicy,
    state: RetryState,
    *,
    now: float,
    issue_number: int | None = None,
) -> RetryPlan:
    """Decide the next retry state without mutating ``state``.

    ``pending`` is only ever set here, never cleared: confirming the requeue (clearing
    ``pending``) happens in the caller once its own external effects are complete.
    """
    disposition = retry_disposition(policy, state.count, state.pending)
    if disposition is RetryDisposition.NEW:
        base_delay = policy.backoff_seconds * 2**state.count
        jitter = deterministic_backoff_jitter(
            base_delay, issue_number=issue_number, retry_count=state.count
        )
        return RetryPlan(
            disposition,
            RetryState(
                count=state.count + 1,
                retry_at=now + base_delay + jitter,
                pending=True,
            ),
        )
    return RetryPlan(disposition, state)


def _require_non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative int")
    return int(value)


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def compute_conflict_lineage_id(
    conflict_cause: str,
    related_tasks: Collection[str],
    origin_artifact_generation: str,
) -> str:
    """Compute a deterministic lineage ID independent of HEAD SHA or claim ID."""
    cause = _require_non_empty_str(conflict_cause, "conflict_cause")
    origin = _require_non_empty_str(
        origin_artifact_generation, "origin_artifact_generation"
    )
    tasks = sorted({_require_non_empty_str(t, "related_task") for t in related_tasks})
    if not tasks:
        raise ValueError("related_tasks must not be empty")
    payload = json.dumps(
        {
            "conflict_cause": cause,
            "origin_artifact_generation": origin,
            "related_tasks": tasks,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True, slots=True)
class ConflictResolutionBudgetState:
    """Monotonic per-lineage retry budget persisted across HEAD updates/re-claims/restarts.

    External main updates, candidate regenerations, and evidence-generation changes are
    tracked by C6b's independent budget referenced via ``external_invalidation_budget_id``.
    """

    lineage_id: str
    conflict_cause: str
    related_tasks: tuple[str, ...]
    origin_artifact_generation: str
    attempts_used: int
    max_attempts: int = DEFAULT_CONFLICT_RESOLUTION_MAX_ATTEMPTS
    last_decision_reason: str | None = None
    last_head_sha: str | None = None
    last_claim_id: str | None = None
    external_invalidation_budget_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "lineage_id": self.lineage_id,
            "conflict_cause": self.conflict_cause,
            "related_tasks": list(self.related_tasks),
            "origin_artifact_generation": self.origin_artifact_generation,
            "attempts_used": self.attempts_used,
            "max_attempts": self.max_attempts,
            "last_decision_reason": self.last_decision_reason,
            "last_head_sha": self.last_head_sha,
            "last_claim_id": self.last_claim_id,
            "external_invalidation_budget_id": self.external_invalidation_budget_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ConflictResolutionBudgetState:
        raw_tasks = data.get("related_tasks")
        if not isinstance(raw_tasks, list | tuple) or not raw_tasks:
            raise ValueError("related_tasks must be a non-empty sequence")
        tasks = tuple(
            sorted({_require_non_empty_str(t, "related_task") for t in raw_tasks})
        )
        return cls(
            lineage_id=_require_non_empty_str(data.get("lineage_id"), "lineage_id"),
            conflict_cause=_require_non_empty_str(
                data.get("conflict_cause"), "conflict_cause"
            ),
            related_tasks=tasks,
            origin_artifact_generation=_require_non_empty_str(
                data.get("origin_artifact_generation"), "origin_artifact_generation"
            ),
            attempts_used=_require_non_negative_int(
                data.get("attempts_used"), "attempts_used"
            ),
            max_attempts=_require_non_negative_int(
                data.get("max_attempts"), "max_attempts"
            ),
            last_decision_reason=data.get("last_decision_reason"),
            last_head_sha=data.get("last_head_sha"),
            last_claim_id=data.get("last_claim_id"),
            external_invalidation_budget_id=data.get("external_invalidation_budget_id"),
        )


def effective_conflict_retry_limit(
    configured_max_attempts: int,
    *,
    existing_purpose_limit: int | None,
) -> int:
    """Return the strictest finite cap among default (2), configured, and existing limits."""
    configured = _require_non_negative_int(
        configured_max_attempts, "configured_max_attempts"
    )
    cap = min(DEFAULT_CONFLICT_RESOLUTION_MAX_ATTEMPTS, configured)
    if existing_purpose_limit is not None:
        purpose_cap = _require_non_negative_int(
            existing_purpose_limit, "existing_purpose_limit"
        )
        cap = min(cap, purpose_cap)
    return cap


def evaluate_conflict_retry_budget(
    state: ConflictResolutionBudgetState,
    *,
    max_attempts: int,
    existing_purpose_limit: int | None,
) -> RetryDisposition:
    """Return NEW when budget remains, EXHAUSTED once the strictest limit is reached."""
    cap = min(
        state.max_attempts,
        effective_conflict_retry_limit(
            max_attempts, existing_purpose_limit=existing_purpose_limit
        ),
    )
    if state.attempts_used >= cap:
        return RetryDisposition.EXHAUSTED
    return RetryDisposition.NEW


def consume_conflict_retry_attempt(
    state: ConflictResolutionBudgetState,
    *,
    reason: str,
    head_sha: str,
    claim_id: str,
    max_attempts: int,
    existing_purpose_limit: int | None,
) -> tuple[RetryDisposition, ConflictResolutionBudgetState]:
    """Monotonically consume one conflict re-resolution attempt without resetting lineage."""
    disposition = evaluate_conflict_retry_budget(
        state,
        max_attempts=max_attempts,
        existing_purpose_limit=existing_purpose_limit,
    )
    cap = min(
        state.max_attempts,
        effective_conflict_retry_limit(
            max_attempts, existing_purpose_limit=existing_purpose_limit
        ),
    )
    next_used = (
        state.attempts_used + 1
        if disposition is RetryDisposition.NEW
        else state.attempts_used
    )
    return (
        disposition,
        ConflictResolutionBudgetState(
            lineage_id=state.lineage_id,
            conflict_cause=state.conflict_cause,
            related_tasks=state.related_tasks,
            origin_artifact_generation=state.origin_artifact_generation,
            attempts_used=next_used,
            max_attempts=cap,
            last_decision_reason=reason,
            last_head_sha=head_sha,
            last_claim_id=claim_id,
            external_invalidation_budget_id=state.external_invalidation_budget_id,
        ),
    )


def merge_persisted_conflict_budget(
    current: ConflictResolutionBudgetState,
    persisted: ConflictResolutionBudgetState,
) -> ConflictResolutionBudgetState:
    """Merge restart/re-claim budget snapshots monotonically (never decrease count)."""
    if current.lineage_id != persisted.lineage_id:
        raise ValueError(
            f"lineage_id mismatch: {current.lineage_id} != {persisted.lineage_id}"
        )
    return ConflictResolutionBudgetState(
        lineage_id=current.lineage_id,
        conflict_cause=current.conflict_cause,
        related_tasks=current.related_tasks,
        origin_artifact_generation=current.origin_artifact_generation,
        attempts_used=max(current.attempts_used, persisted.attempts_used),
        max_attempts=min(current.max_attempts, persisted.max_attempts),
        last_decision_reason=(
            persisted.last_decision_reason or current.last_decision_reason
        ),
        last_head_sha=persisted.last_head_sha or current.last_head_sha,
        last_claim_id=persisted.last_claim_id or current.last_claim_id,
        external_invalidation_budget_id=(
            persisted.external_invalidation_budget_id
            or current.external_invalidation_budget_id
        ),
    )
