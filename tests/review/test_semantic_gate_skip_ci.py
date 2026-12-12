"""Regression tests for SKIPPED_BY_HUMAN CI verification (#2401)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from orchestune.review.semantic_gate import (
    SemanticCiConclusion,
    SemanticCiObservation,
    SemanticReviewHumanOverrideV1,
    SemanticReviewMode,
)
from orchestune.review.semantic_gate import SemanticReviewPhase as P
from tests.e2e.test_layer2_semantic_review_gate import World
from tests.review.semantic_review_state_support import HEAD, IDENTITY, retry_req
from tests.review.test_semantic_gate import active, run


def test_human_override_and_skipped_by_human_record_ci_verified_sha() -> None:
    override = SemanticReviewHumanOverrideV1(IDENTITY.attempt_id, HEAD, "skip")
    ci_ok = SemanticCiObservation(HEAD, SemanticCiConclusion.SUCCESS)

    # 1. Override with CI_OK immediately records ci_verified_sha=HEAD.
    escalated = active(P.ESCALATED, ci_verified_sha=None)
    dec1 = run(escalated, override=override, ci=ci_ok)
    assert dec1.next_phase == P.SKIPPED_BY_HUMAN
    assert dec1.reason == "human_override"
    assert dec1.next_state.ci_verified_sha == HEAD

    # 2. Override without CI observation enters SKIPPED_BY_HUMAN (ci_verified_sha=None),
    #    then a subsequent evaluation with CI_OK populates ci_verified_sha=HEAD.
    dec2 = run(escalated, override=override, ci=None)
    assert dec2.next_phase == P.SKIPPED_BY_HUMAN
    assert dec2.next_state.ci_verified_sha is None

    dec3 = run(dec2.next_state, ci=ci_ok)
    assert dec3.next_phase == P.SKIPPED_BY_HUMAN
    assert dec3.reason == "ci_verified_after_skip"
    assert dec3.next_state.ci_verified_sha == HEAD

    # 3. Once ci_verified_sha == HEAD, further evaluations hold as terminal_passed.
    dec4 = run(dec3.next_state, ci=ci_ok)
    assert dec4.next_phase == P.SKIPPED_BY_HUMAN
    assert dec4.reason == "terminal_passed"
    assert dec4.next_state == dec3.next_state

    # 4. mode_off with CI_OK also records ci_verified_sha=HEAD.
    pending = active(P.REVIEW_PENDING, ci_verified_sha=None)
    dec5 = run(pending, mode=SemanticReviewMode.OFF, ci=ci_ok)
    assert dec5.next_phase == P.SKIPPED_BY_HUMAN
    assert dec5.reason == "mode_off"
    assert dec5.next_state.ci_verified_sha == HEAD
    assert replace(dec5.next_state, ci_verified_sha=HEAD).ci_verified_sha == HEAD


def test_postcycle_heals_skipped_by_human_with_missing_ci_verified_sha(
    tmp_path: Path,
) -> None:
    world = World(tmp_path, semantic_review_mode="required")
    world.seed(phase=P.SKIPPED_BY_HUMAN, ci_verified_sha=None)

    report = world.cycle()
    assert report["next_phase"] == "skipped_by_human"
    assert report["details"]["reason"] == "ci_verified_after_skip"
    assert world.state.ci_verified_sha == world.state.head_sha

    # Subsequent cycle sees it as settled (no_pending_attempt).
    report2 = world.cycle()
    assert report2["status"] == "no_pending_attempt"


def test_skipped_by_human_handles_ci_failure_and_pending() -> None:
    skipped = active(P.SKIPPED_BY_HUMAN, ci_verified_sha=None)
    ci_pending = SemanticCiObservation(HEAD, SemanticCiConclusion.PENDING)
    ci_fail = SemanticCiObservation(HEAD, SemanticCiConclusion.FAILURE)

    dec_pending = run(skipped, ci=ci_pending)
    assert dec_pending.next_phase == P.SKIPPED_BY_HUMAN
    assert dec_pending.reason == "ci_pending"
    assert dec_pending.next_state == skipped

    dec_fail = run(skipped, ci=ci_fail)
    assert dec_fail.next_phase == P.ESCALATED
    assert dec_fail.reason == "ci_failed"
    assert dec_fail.next_state.escalation_reason == "ci_failed"
    assert dec_fail.next_state.escalated_from == P.SKIPPED_BY_HUMAN
    assert dec_fail.next_state.ci_verified_sha is None

    # Retrying an escalation from SKIPPED_BY_HUMAN returns to SKIPPED_BY_HUMAN
    # so CI can be re-verified without restarting semantic review.
    dec_retry = run(dec_fail.next_state, retry_request=retry_req())
    assert dec_retry.next_phase == P.SKIPPED_BY_HUMAN
    assert dec_retry.reason == "retry_requested"

    ci_ok = SemanticCiObservation(HEAD, SemanticCiConclusion.SUCCESS)
    dec_healed = run(dec_retry.next_state, ci=ci_ok)
    assert dec_healed.next_phase == P.SKIPPED_BY_HUMAN
    assert dec_healed.reason == "ci_verified_after_skip"
    assert dec_healed.next_state.ci_verified_sha == HEAD
