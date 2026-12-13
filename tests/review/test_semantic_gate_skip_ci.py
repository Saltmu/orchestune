"""Regression tests for SKIPPED_BY_HUMAN CI verification (#2401)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from orchestune.review.semantic_gate import (
    SemanticCiConclusion,
    SemanticCiObservation,
    SemanticReviewHumanOverrideV1,
    SemanticReviewMode,
    SemanticReviewStateV1,
)
from orchestune.review.semantic_gate import SemanticReviewPhase as P
from tests.e2e.test_layer2_semantic_review_gate import World
from tests.review.semantic_review_state_support import (
    HEAD,
    IDENTITY,
    make_state,
    retry_req,
)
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
    stamp = world.clock.isoformat().replace("+00:00", "Z")
    world.seed(
        phase=P.SKIPPED_BY_HUMAN,
        ci_verified_sha=None,
        attempt_started_at=stamp,
        phase_started_at=stamp,
    )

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


# --- #2434: 未検証SKIPPED_BY_HUMANの有限待機期限 ---
# LIMITS: ci_timeout=600s, attempt_timeout=3600s, NOW=2026-10-18T12:00:00Z

_NOW = datetime(2026, 10, 18, 12, 0, tzinfo=UTC)


def _ago(seconds: float) -> str:
    return (_NOW - timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def _skipped_unverified(**changes: Any) -> SemanticReviewStateV1:
    defaults = {
        "ci_verified_sha": None,
        "attempt_started_at": _ago(60),
        "phase_started_at": _ago(60),
    }
    return active(P.SKIPPED_BY_HUMAN, **{**defaults, **changes})


def test_unverified_skip_pending_before_deadlines_holds_ci_pending() -> None:
    skipped = _skipped_unverified()
    for ci in (
        None,
        SemanticCiObservation(HEAD, SemanticCiConclusion.PENDING),
    ):
        dec = run(skipped, ci=ci)
        assert dec.reason == "ci_pending"
        assert dec.next_state == skipped


def test_unverified_skip_phase_deadline_escalates_when_undetermined() -> None:
    skipped = _skipped_unverified(phase_started_at=_ago(600))
    for ci in (
        None,
        SemanticCiObservation(HEAD, SemanticCiConclusion.PENDING),
    ):
        dec = run(skipped, ci=ci)
        assert dec.next_phase == P.ESCALATED
        assert dec.reason == "skipped_by_human_timeout"
        assert dec.next_state.escalated_from == P.SKIPPED_BY_HUMAN


def test_unverified_skip_phase_deadline_success_and_failure_decide() -> None:
    skipped = _skipped_unverified(phase_started_at=_ago(601))
    dec_ok = run(skipped, ci=SemanticCiObservation(HEAD, SemanticCiConclusion.SUCCESS))
    assert dec_ok.next_phase == P.SKIPPED_BY_HUMAN
    assert dec_ok.next_state.ci_verified_sha == HEAD

    dec_fail = run(
        skipped, ci=SemanticCiObservation(HEAD, SemanticCiConclusion.FAILURE)
    )
    assert dec_fail.next_phase == P.ESCALATED
    assert dec_fail.reason == "ci_failed"


def test_unverified_skip_attempt_deadline_wins_over_ci_result() -> None:
    skipped = _skipped_unverified(
        attempt_started_at=_ago(3600), phase_started_at=_ago(60)
    )
    for ci in (
        None,
        SemanticCiObservation(HEAD, SemanticCiConclusion.PENDING),
        SemanticCiObservation(HEAD, SemanticCiConclusion.SUCCESS),
    ):
        dec = run(skipped, ci=ci)
        assert dec.next_phase == P.ESCALATED
        assert dec.reason == "attempt_timeout"
        assert dec.next_state.ci_verified_sha is None


def test_unverified_skip_invalid_timestamps_stop_with_reason() -> None:
    for changes, reason in (
        ({"attempt_started_at": None}, "attempt_started_at_invalid"),
        ({"phase_started_at": "not-a-time"}, "phase_started_at_invalid"),
    ):
        dec = run(_skipped_unverified(**changes), ci=None)
        assert dec.next_phase == P.ESCALATED
        assert dec.reason == reason


def test_verified_skip_is_terminal_even_past_deadlines() -> None:
    verified = active(
        P.SKIPPED_BY_HUMAN,
        ci_verified_sha=HEAD,
        attempt_started_at=_ago(7200),
        phase_started_at=_ago(7200),
    )
    dec = run(verified, ci=None)
    assert dec.reason == "terminal_passed"
    assert dec.next_state == verified


def test_override_initial_failure_is_not_overwritten_by_approval() -> None:
    override = SemanticReviewHumanOverrideV1(IDENTITY.attempt_id, HEAD, "skip")
    pending = active(P.REVIEW_PENDING, ci_verified_sha=None)
    dec = run(
        pending,
        override=override,
        ci=SemanticCiObservation(HEAD, SemanticCiConclusion.FAILURE),
    )
    assert dec.next_phase == P.ESCALATED
    assert dec.reason == "ci_failed"
    assert dec.next_state.escalated_from == P.SKIPPED_BY_HUMAN
    assert dec.next_state.state_revision == pending.state_revision + 1


def test_override_attempt_start_initialized_only_from_not_started() -> None:
    override = SemanticReviewHumanOverrideV1(IDENTITY.attempt_id, HEAD, "skip")
    not_started = make_state(ci_verified_sha=None)
    dec = run(not_started, override=override, ci=None)
    assert dec.next_phase == P.SKIPPED_BY_HUMAN
    assert dec.next_state.attempt_started_at == "2026-10-18T12:00:00Z"
    assert dec.next_state.phase_started_at == "2026-10-18T12:00:00Z"

    pending = active(
        P.REVIEW_PENDING, ci_verified_sha=None, attempt_started_at=_ago(3000)
    )
    dec2 = run(pending, override=override, ci=None)
    assert dec2.next_state.attempt_started_at == _ago(3000)


def _escalated_from_skip(**changes: Any) -> SemanticReviewStateV1:
    defaults = {
        "ci_verified_sha": None,
        "escalated_from": P.SKIPPED_BY_HUMAN,
        "escalation_reason": "skipped_by_human_timeout",
        "attempt_started_at": _ago(60),
        "phase_started_at": _ago(60),
    }
    return active(P.ESCALATED, **{**defaults, **changes})


def test_old_override_does_not_reenter_after_skip_escalation() -> None:
    override = SemanticReviewHumanOverrideV1(IDENTITY.attempt_id, HEAD, "skip")
    dec = run(_escalated_from_skip(), override=override, ci=None)
    assert dec.next_phase == P.ESCALATED
    assert dec.reason == "escalated"


def test_retry_from_skip_evaluates_ci_in_same_cycle() -> None:
    escalated = _escalated_from_skip()
    dec_fail = run(
        escalated,
        retry_request=retry_req(),
        ci=SemanticCiObservation(HEAD, SemanticCiConclusion.FAILURE),
    )
    assert dec_fail.next_phase == P.ESCALATED
    assert dec_fail.reason == "ci_failed"
    assert dec_fail.next_state.escalated_from == P.SKIPPED_BY_HUMAN
    assert dec_fail.next_state.state_revision == escalated.state_revision + 1
    assert dec_fail.next_state.last_retry_request_id == "req-1"

    dec_ok = run(
        escalated,
        retry_request=retry_req(),
        ci=SemanticCiObservation(HEAD, SemanticCiConclusion.SUCCESS),
    )
    assert dec_ok.next_phase == P.SKIPPED_BY_HUMAN
    assert dec_ok.next_state.ci_verified_sha == HEAD
    assert dec_ok.next_state.state_revision == escalated.state_revision + 1

    dec_pending = run(
        escalated,
        retry_request=retry_req(),
        ci=SemanticCiObservation(HEAD, SemanticCiConclusion.PENDING),
    )
    assert dec_pending.next_phase == P.SKIPPED_BY_HUMAN
    assert dec_pending.reason == "retry_requested"
    assert dec_pending.next_state.phase_started_at == "2026-10-18T12:00:00Z"
    assert dec_pending.next_state.attempt_started_at == _ago(60)


def test_retry_from_skip_past_attempt_deadline_does_not_extend() -> None:
    escalated = _escalated_from_skip(attempt_started_at=_ago(3600))
    dec = run(escalated, retry_request=retry_req(), ci=None)
    assert dec.next_phase == P.ESCALATED
    assert dec.reason == "attempt_timeout"
    assert dec.next_state.escalated_from == P.SKIPPED_BY_HUMAN
