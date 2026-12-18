"""Regression tests for semantic-fix artifact adoption on retry and idle timeout (#2571)."""

from __future__ import annotations

from datetime import timedelta

from orchestune.review.semantic_gate import (
    SemanticOperationKind as KIND,
)
from orchestune.review.semantic_gate import (
    SemanticOperationObservation,
    SemanticOperationStatus,
    SemanticReviewLimits,
    semantic_operation_id,
)
from orchestune.review.semantic_gate import (
    SemanticReviewPhase as P,
)
from tests.review.semantic_review_state_support import (
    HEAD,
    IDENTITY,
    NOW,
    OTHER,
    retry_req,
)
from tests.review.test_semantic_gate import EVIDENCE, PASS, active, assert_hold, run


def test_retry_from_fix_adopts_completed_operation_without_new_reservation() -> None:
    op_id = semantic_operation_id(IDENTITY.attempt_id, 1, KIND.FIX, 0, 0)
    state = active(
        P.ESCALATED,
        escalated_from=P.FIX_IN_PROGRESS,
        escalation_reason="fix_in_progress_timeout",
        operation_id=op_id,
        operation_kind=KIND.FIX,
        operation_status=SemanticOperationStatus.INDETERMINATE,
        fix_input_sha=HEAD,
    )
    completed = SemanticOperationObservation(
        op_id,
        SemanticOperationStatus.COMPLETED,
        output_sha=OTHER,
        input_sha=HEAD,
    )
    await_promo = run(
        state,
        retry_request=retry_req(),
        operation=completed,
        judgments=PASS,
    )
    assert await_promo.requires_fix_promotion
    assert not await_promo.requires_fix_dispatch
    assert await_promo.next_state == state

    adopted = run(
        state,
        observed_head_sha=OTHER,
        retry_request=retry_req(),
        operation=completed,
        judgments=PASS,
    )
    assert adopted.next_phase == P.CI_VERIFICATION
    assert not adopted.requires_fix_dispatch
    assert not adopted.requires_fix_promotion
    assert adopted.next_state.head_sha == OTHER
    assert adopted.next_state.fix_output_sha == OTHER
    assert adopted.next_state.operation_id == op_id
    assert adopted.next_state.last_retry_request_id == "req-1"
    assert adopted.next_state.restart_count == 1
    assert adopted.next_state.escalation_reason is None
    assert adopted.next_state.escalated_from is None


def test_retry_from_fix_adopts_unchanged_completed_operation() -> None:
    op_id = semantic_operation_id(IDENTITY.attempt_id, 1, KIND.FIX, 0, 0)
    state = active(
        P.ESCALATED,
        escalated_from=P.FIX_IN_PROGRESS,
        escalation_reason="fix_in_progress_timeout",
        operation_id=op_id,
        operation_kind=KIND.FIX,
        operation_status=SemanticOperationStatus.INDETERMINATE,
        fix_input_sha=HEAD,
    )
    completed = SemanticOperationObservation(
        op_id,
        SemanticOperationStatus.COMPLETED,
        output_sha=HEAD,
        input_sha=HEAD,
    )
    decision = run(
        state,
        retry_request=retry_req(),
        operation=completed,
        **EVIDENCE,
        judgments=PASS,
    )
    assert decision.next_phase == P.CI_VERIFICATION
    assert not decision.requires_fix_dispatch
    assert decision.next_state.operation_id == op_id
    assert decision.next_state.last_retry_request_id == "req-1"


def test_retry_from_fix_resumes_in_flight_operation_without_duplicate_dispatch() -> (
    None
):
    op_id = semantic_operation_id(IDENTITY.attempt_id, 1, KIND.FIX, 0, 0)
    state = active(
        P.ESCALATED,
        escalated_from=P.FIX_IN_PROGRESS,
        escalation_reason="fix_in_progress_timeout",
        operation_id=op_id,
        operation_kind=KIND.FIX,
        operation_status=SemanticOperationStatus.INDETERMINATE,
        fix_input_sha=HEAD,
    )
    running = SemanticOperationObservation(
        op_id,
        SemanticOperationStatus.RUNNING,
        input_sha=HEAD,
    )
    decision = run(state, retry_request=retry_req(), operation=running)
    assert decision.next_phase == P.FIX_IN_PROGRESS
    assert not decision.requires_fix_dispatch
    assert decision.next_state.operation_id == op_id
    assert decision.next_state.operation_status == SemanticOperationStatus.RUNNING
    assert decision.next_state.last_retry_request_id == "req-1"


def test_retry_from_fix_reserves_new_generation_only_when_failed() -> None:
    op_id = semantic_operation_id(IDENTITY.attempt_id, 1, KIND.FIX, 0, 0)
    state = active(
        P.ESCALATED,
        escalated_from=P.FIX_IN_PROGRESS,
        escalation_reason="fix_in_progress_timeout",
        operation_id=op_id,
        operation_kind=KIND.FIX,
        operation_status=SemanticOperationStatus.INDETERMINATE,
        fix_input_sha=HEAD,
    )
    failed = SemanticOperationObservation(
        op_id, SemanticOperationStatus.FAILED, input_sha=HEAD
    )
    decision = run(state, retry_request=retry_req(), operation=failed)
    assert decision.next_phase == P.FIX_IN_PROGRESS
    assert decision.requires_fix_dispatch
    assert decision.next_state.operation_id == semantic_operation_id(
        IDENTITY.attempt_id, 1, KIND.FIX, 0, 1
    )
    assert decision.next_state.last_retry_request_id == "req-1"


def test_retry_from_fix_stops_on_indeterminate_or_missing_judgments() -> None:
    op_id = semantic_operation_id(IDENTITY.attempt_id, 1, KIND.FIX, 0, 0)
    state = active(
        P.ESCALATED,
        escalated_from=P.FIX_IN_PROGRESS,
        escalation_reason="fix_in_progress_timeout",
        operation_id=op_id,
        operation_kind=KIND.FIX,
        operation_status=SemanticOperationStatus.INDETERMINATE,
        fix_input_sha=HEAD,
    )
    indet = SemanticOperationObservation(
        op_id, SemanticOperationStatus.INDETERMINATE, input_sha=HEAD
    )
    d1 = run(state, retry_request=retry_req(), operation=indet)
    assert d1.next_phase == P.ESCALATED
    assert not d1.requires_fix_dispatch
    assert not d1.requires_fix_promotion
    assert d1.next_state.last_retry_request_id == "req-1"
    assert_hold(d1.next_state, "escalated", retry_request=retry_req(), operation=indet)

    completed = SemanticOperationObservation(
        op_id, SemanticOperationStatus.COMPLETED, output_sha=OTHER, input_sha=HEAD
    )
    d2 = run(
        state, retry_request=retry_req("retry", request_id="req-2"), operation=completed
    )
    assert d2.next_phase == P.ESCALATED
    assert not d2.requires_fix_dispatch
    assert not d2.requires_fix_promotion


def test_fix_idle_timeout_boundary_599s_vs_600s() -> None:
    op_id = semantic_operation_id(IDENTITY.attempt_id, 1, KIND.FIX, 0, 0)
    start = NOW
    state = active(
        P.FIX_IN_PROGRESS,
        operation_id=op_id,
        operation_kind=KIND.FIX,
        operation_status=SemanticOperationStatus.RUNNING,
        fix_input_sha=HEAD,
        phase_started_at="2026-10-18T12:00:00Z",
        attempt_started_at="2026-10-18T12:00:00Z",
    )
    running = SemanticOperationObservation(
        op_id, SemanticOperationStatus.RUNNING, input_sha=HEAD, progress_supported=True
    )
    at_599 = run(state, now=start + timedelta(seconds=599), operation=running)
    assert at_599.next_phase == P.FIX_IN_PROGRESS
    assert at_599.reason == "operation_in_flight"

    at_600 = run(state, now=start + timedelta(seconds=600), operation=running)
    assert at_600.next_phase == P.ESCALATED
    assert at_600.reason == "fix_in_progress_idle_timeout"
    assert at_600.next_state.escalated_from == P.FIX_IN_PROGRESS


def test_fix_idle_timeout_progress_just_before_deadline_and_dedup() -> None:
    op_id = semantic_operation_id(IDENTITY.attempt_id, 1, KIND.FIX, 0, 0)
    start = NOW
    state = active(
        P.FIX_IN_PROGRESS,
        operation_id=op_id,
        operation_kind=KIND.FIX,
        operation_status=SemanticOperationStatus.RUNNING,
        fix_input_sha=HEAD,
        phase_started_at="2026-10-18T12:00:00Z",
        attempt_started_at="2026-10-18T12:00:00Z",
    )
    prog_590 = SemanticOperationObservation(
        op_id,
        SemanticOperationStatus.RUNNING,
        input_sha=HEAD,
        progress_supported=True,
        progress_kind="log_output",
        progress_token="log:128",
    )
    d1 = run(state, now=start + timedelta(seconds=590), operation=prog_590)
    assert d1.next_phase == P.FIX_IN_PROGRESS
    assert d1.next_state.last_progress_at == "2026-10-18T12:09:50Z"
    assert d1.next_state.last_progress_token == "log:128"
    assert d1.next_state.phase_started_at == "2026-10-18T12:00:00Z"

    no_prog = SemanticOperationObservation(
        op_id, SemanticOperationStatus.RUNNING, input_sha=HEAD, progress_supported=True
    )
    d2 = run(d1.next_state, now=start + timedelta(seconds=600), operation=no_prog)
    assert d2.next_phase == P.FIX_IN_PROGRESS

    d3 = run(
        d1.next_state,
        now=start + timedelta(seconds=590 + 600),
        operation=prog_590,
    )
    assert d3.next_phase == P.ESCALATED
    assert d3.reason == "fix_in_progress_idle_timeout"


def test_fix_progress_survives_past_legacy_fix_and_attempt_timeouts() -> None:
    op_id = semantic_operation_id(IDENTITY.attempt_id, 1, KIND.FIX, 0, 0)
    start = NOW
    limits = SemanticReviewLimits(
        fix_timeout_seconds=600,
        fix_idle_timeout_seconds=600,
        attempt_timeout_seconds=1200,
    )
    state = active(
        P.FIX_IN_PROGRESS,
        operation_id=op_id,
        operation_kind=KIND.FIX,
        operation_status=SemanticOperationStatus.RUNNING,
        fix_input_sha=HEAD,
        phase_started_at="2026-10-18T12:00:00Z",
        attempt_started_at="2026-10-18T12:00:00Z",
        last_progress_at="2026-10-18T12:18:00Z",
        last_progress_token="log:256",
    )
    prog = SemanticOperationObservation(
        op_id,
        SemanticOperationStatus.RUNNING,
        input_sha=HEAD,
        progress_supported=True,
        progress_kind="worktree_diff",
        progress_token="diff:abc",
    )
    d = run(state, now=start + timedelta(seconds=1500), limits=limits, operation=prog)
    assert d.next_phase == P.FIX_IN_PROGRESS
    assert d.next_state.last_progress_token == "diff:abc"


def test_fix_idle_deadline_and_completion_simultaneous_prefers_completion() -> None:
    op_id = semantic_operation_id(IDENTITY.attempt_id, 1, KIND.FIX, 0, 0)
    start = NOW
    state = active(
        P.FIX_IN_PROGRESS,
        operation_id=op_id,
        operation_kind=KIND.FIX,
        operation_status=SemanticOperationStatus.RUNNING,
        fix_input_sha=HEAD,
        phase_started_at="2026-10-18T12:00:00Z",
        attempt_started_at="2026-10-18T12:00:00Z",
    )
    completed = SemanticOperationObservation(
        op_id,
        SemanticOperationStatus.COMPLETED,
        output_sha=OTHER,
        input_sha=HEAD,
        progress_supported=True,
    )
    d = run(
        state,
        now=start + timedelta(seconds=600),
        observed_head_sha=OTHER,
        operation=completed,
    )
    assert d.next_phase == P.CI_VERIFICATION
    assert d.reason == "head_changed_by_operation"


def test_fix_corrupt_progress_timestamp_and_progress_error_fail_closed() -> None:
    op_id = semantic_operation_id(IDENTITY.attempt_id, 1, KIND.FIX, 0, 0)
    completed = SemanticOperationObservation(
        op_id,
        SemanticOperationStatus.COMPLETED,
        output_sha=OTHER,
        input_sha=HEAD,
        progress_supported=True,
    )
    bad_ts_state = active(
        P.FIX_IN_PROGRESS,
        operation_id=op_id,
        operation_kind=KIND.FIX,
        operation_status=SemanticOperationStatus.RUNNING,
        fix_input_sha=HEAD,
        last_progress_at="not-a-timestamp",
    )
    d_bad = run(bad_ts_state, observed_head_sha=OTHER, operation=completed)
    assert d_bad.next_phase == P.ESCALATED
    assert d_bad.reason == "last_progress_at_invalid"

    ok_state = active(
        P.FIX_IN_PROGRESS,
        operation_id=op_id,
        operation_kind=KIND.FIX,
        operation_status=SemanticOperationStatus.RUNNING,
        fix_input_sha=HEAD,
    )
    err_op = SemanticOperationObservation(
        op_id,
        SemanticOperationStatus.RUNNING,
        input_sha=HEAD,
        progress_supported=True,
        progress_error="progress_probe_failed",
    )
    d_err = run(ok_state, operation=err_op)
    assert d_err.next_phase == P.ESCALATED
    assert d_err.reason == "progress_probe_failed"


def test_fix_completes_past_attempt_timeout_and_refreshes_ci_deadline() -> None:
    op_id = semantic_operation_id(IDENTITY.attempt_id, 1, KIND.FIX, 0, 0)
    start = NOW
    limits = SemanticReviewLimits(
        fix_timeout_seconds=600,
        fix_idle_timeout_seconds=600,
        attempt_timeout_seconds=1200,
    )
    state = active(
        P.FIX_IN_PROGRESS,
        operation_id=op_id,
        operation_kind=KIND.FIX,
        operation_status=SemanticOperationStatus.RUNNING,
        fix_input_sha=HEAD,
        phase_started_at="2026-10-18T12:00:00Z",
        attempt_started_at="2026-10-18T12:00:00Z",
        last_progress_at="2026-10-18T12:22:00Z",
        last_progress_token="diff:1",
    )
    # Even if completed observation does not re-send progress_supported=True,
    # last_progress_at preserves eligibility and refreshes attempt_deadline_started_at for CI.
    completed = SemanticOperationObservation(
        op_id,
        SemanticOperationStatus.COMPLETED,
        output_sha=OTHER,
        input_sha=HEAD,
    )
    d = run(
        state,
        now=start + timedelta(seconds=1500),
        observed_head_sha=OTHER,
        limits=limits,
        operation=completed,
    )
    assert d.next_phase == P.CI_VERIFICATION
    assert d.next_state.attempt_deadline_started_at == "2026-10-18T12:25:00Z"
    assert d.next_state.attempt_started_at == "2026-10-18T12:00:00Z"


def test_fix_awaiting_promotion_at_idle_deadline_is_preserved() -> None:
    op_id = semantic_operation_id(IDENTITY.attempt_id, 1, KIND.FIX, 0, 0)
    start = NOW
    state = active(
        P.FIX_IN_PROGRESS,
        operation_id=op_id,
        operation_kind=KIND.FIX,
        operation_status=SemanticOperationStatus.RUNNING,
        fix_input_sha=HEAD,
        phase_started_at="2026-10-18T12:00:00Z",
        attempt_started_at="2026-10-18T12:00:00Z",
    )
    completed = SemanticOperationObservation(
        op_id,
        SemanticOperationStatus.COMPLETED,
        output_sha=OTHER,
        input_sha=HEAD,
        progress_supported=True,
    )
    d = run(
        state,
        now=start + timedelta(seconds=600),
        observed_head_sha=HEAD,
        operation=completed,
    )
    assert d.next_phase == P.FIX_IN_PROGRESS
    assert d.requires_fix_promotion
    assert d.reason == "awaiting_fix_promotion"


def test_retry_resumes_in_flight_fix_with_renewed_idle_window() -> None:
    op_id = semantic_operation_id(IDENTITY.attempt_id, 1, KIND.FIX, 0, 0)
    start = NOW
    state = active(
        P.ESCALATED,
        escalated_from=P.FIX_IN_PROGRESS,
        escalation_reason="fix_in_progress_idle_timeout",
        operation_id=op_id,
        operation_kind=KIND.FIX,
        operation_status=SemanticOperationStatus.RUNNING,
        fix_input_sha=HEAD,
        phase_started_at="2026-10-18T11:30:00Z",
        attempt_started_at="2026-10-18T11:30:00Z",
        last_progress_at="2026-10-18T11:40:00Z",
        last_progress_token="log:100",
    )
    running_same_tok = SemanticOperationObservation(
        op_id,
        SemanticOperationStatus.RUNNING,
        input_sha=HEAD,
        progress_supported=True,
        progress_kind="log_output",
        progress_token="log:100",
    )
    resumed = run(
        state, now=start, retry_request=retry_req(), operation=running_same_tok
    )
    assert resumed.next_phase == P.FIX_IN_PROGRESS
    assert not resumed.requires_fix_dispatch
    assert resumed.next_state.last_progress_at == "2026-10-18T12:00:00Z"
    assert resumed.next_state.last_progress_token == "log:100"

    # Next poll 60s later with the same token stays in FIX_IN_PROGRESS (fresh 600s window)
    next_poll = run(
        resumed.next_state,
        now=start + timedelta(seconds=60),
        operation=running_same_tok,
    )
    assert next_poll.next_phase == P.FIX_IN_PROGRESS
    # After 600s without a new token, it times out again
    expired = run(
        resumed.next_state,
        now=start + timedelta(seconds=600),
        operation=running_same_tok,
    )
    assert expired.next_phase == P.ESCALATED
    assert expired.reason == "fix_in_progress_idle_timeout"


def test_retry_resumes_remote_in_flight_fix_without_switching_to_idle_mode() -> None:
    op_id = semantic_operation_id(IDENTITY.attempt_id, 1, KIND.FIX, 0, 0)
    start = NOW
    limits = SemanticReviewLimits(
        fix_timeout_seconds=1800,
        fix_idle_timeout_seconds=600,
    )
    state = active(
        P.ESCALATED,
        escalated_from=P.FIX_IN_PROGRESS,
        escalation_reason="fix_in_progress_timeout",
        operation_id=op_id,
        operation_kind=KIND.FIX,
        operation_status=SemanticOperationStatus.RUNNING,
        fix_input_sha=HEAD,
        phase_started_at="2026-10-18T11:00:00Z",
        attempt_started_at="2026-10-18T11:00:00Z",
    )
    remote_running = SemanticOperationObservation(
        op_id,
        SemanticOperationStatus.RUNNING,
        input_sha=HEAD,
        progress_supported=False,
    )
    resumed = run(
        state,
        now=start,
        limits=limits,
        retry_request=retry_req(),
        operation=remote_running,
    )
    assert resumed.next_phase == P.FIX_IN_PROGRESS
    assert resumed.next_state.last_progress_at is None

    # At 700s (> idle 600s, < wall-clock 1800s): still running under wall-clock policy
    still_running = run(
        resumed.next_state,
        now=start + timedelta(seconds=700),
        limits=limits,
        operation=remote_running,
    )
    assert still_running.next_phase == P.FIX_IN_PROGRESS
