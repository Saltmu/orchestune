"""Pure retry decisions shared by every path that requeues a task (#1189).

This module owns the *meaning* of a retry limit, pending-reservation reuse and the
exponential backoff schedule. Callers own persistence and external effects (ledger
saves, labels, comments, worktree removal) and decide where ``pending`` is cleared.

It knows nothing about ``DispatcherConfig``, the ledger DTOs, the forge or the clock:
the caller passes plain numbers and the current time.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from enum import Enum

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
