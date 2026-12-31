"""Support helpers for advance_pending_semantic_reviews to avoid module bloat and cycles."""

from __future__ import annotations

import os
import socket
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.semantic_review.ci import (
    RemoteHeadFn,
    SemanticCiObservation,
    verify_remote_semantic_ci,
    verify_semantic_ci,
)
from orchestune.dispatch.semantic_review.cleanup import run_attempt_cleanup
from orchestune.dispatch.semantic_review.triggers import parse_iso
from orchestune.integrator.attempt_cleanup import RemoteRefPorts
from orchestune.integrator.attempt_state import OpenAttempt
from orchestune.review.semantic_gate import (
    SemanticReviewPhase,
    SemanticReviewStateV1,
    SemanticTransitionDecision,
    SemanticTransitionObservation,
    evaluate_semantic_review_transition,
)

VerifyCiFn = Callable[[str, str], SemanticCiObservation | None]


def default_worker_id() -> str:
    return f"semantic-runner@{socket.gethostname()}:{os.getpid()}"


def semantic_ci_verifier(
    config: DispatcherConfig,
    repository_root: Path,
    remote_head_fn: RemoteHeadFn | None = None,
) -> VerifyCiFn:
    def verify(
        temp_branch: str, expected_head_sha: str
    ) -> SemanticCiObservation | None:
        if config.ci_evidence_source == "remote":
            return verify_remote_semantic_ci(
                temp_branch,
                expected_head_sha,
                config=config,
                repository_root=repository_root,
                remote_head_fn=remote_head_fn,
            )
        return verify_semantic_ci(
            temp_branch,
            expected_head_sha,
            config=config,
            repository_root=repository_root,
            remote_head_fn=remote_head_fn,
        )

    return verify


def run_cycle_cleanup(
    config: DispatcherConfig,
    *,
    repository_root: Path,
    worker_id: str | None = None,
    claims: Any = None,
    poll: Any = None,
    refs: RemoteRefPorts | None = None,
) -> list[dict[str, Any]]:
    return run_attempt_cleanup(
        config,
        forge=config.resolved_forge,
        repository_root=repository_root,
        worker_id=worker_id or default_worker_id(),
        claims=claims,
        poll=poll,
        refs=refs,
    )


def resume_intermediate_wait(
    pr: OpenAttempt,
    state: SemanticReviewStateV1,
    obs: SemanticTransitionObservation,
    expired: SemanticTransitionDecision,
) -> SemanticTransitionDecision:
    """One recovery after both deadlines elapsed, only for the same Layer-2 PR."""
    if (
        expired.reason != "attempt_timeout"
        or state.attempt_deadline_started_at is not None
        or state.restart_count
        or pr.pr_number != state.pr_number
        or pr.head_sha != state.head_sha
        or pr.temp_branch != obs.identity.temp_branch
        or pr.base_branch != f"parent/issue-{state.parent_issue_number}"
    ):
        return expired
    if state.phase == SemanticReviewPhase.CI_VERIFICATION:
        limit = obs.limits.ci_timeout_seconds
    elif (
        state.phase == SemanticReviewPhase.REVIEW_PENDING
        and obs.review_complete
        and obs.reviewed_sha == state.head_sha
    ):
        limit = obs.limits.review_timeout_seconds
    else:
        return expired
    started = parse_iso(state.phase_started_at)
    if started is None or (obs.now - started).total_seconds() < limit:
        return expired

    # Preserve the original attempt, evidence, rounds and fix budget. The
    # separate deadline anchor prevents renewing again on another long gap.
    stamp = obs.now.isoformat().replace("+00:00", "Z")
    resumed = replace(state, phase_started_at=stamp, attempt_deadline_started_at=stamp)
    decision = evaluate_semantic_review_transition(resumed, obs)
    if decision.next_state == resumed:
        updated = replace(
            resumed, state_revision=state.state_revision + 1, updated_at=stamp
        )
        return replace(decision, next_state=updated)
    return decision
