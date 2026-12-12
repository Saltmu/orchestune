"""Regression tests for unreviewed head ci_failed -> unchanged fix (#2399)."""

from __future__ import annotations

from orchestune.review.semantic_gate import (
    SemanticCiConclusion,
    SemanticCiObservation,
    SemanticOperationKind,
    SemanticOperationStatus,
)
from orchestune.review.semantic_gate import (
    SemanticReviewPhase as P,
)
from tests.review.semantic_review_state_support import HEAD, OTHER
from tests.review.test_semantic_gate import active, done, run


def test_ci_failed_on_unreviewed_head_then_unchanged_fix_routes_to_ci_and_review() -> (
    None
):
    # After fix-0 changed head to OTHER, CI_VERIFICATION has reviewed_sha=None.
    ci_state = active(
        P.CI_VERIFICATION,
        round=1,
        head_sha=OTHER,
        reviewed_sha=None,
        fix_input_sha=HEAD,
        fix_output_sha=OTHER,
        fix_completed=True,
    )
    ci_fail = run(
        ci_state,
        observed_head_sha=OTHER,
        ci=SemanticCiObservation(OTHER, SemanticCiConclusion.FAILURE),
    )
    assert ci_fail.next_phase == P.FIX_IN_PROGRESS
    assert ci_fail.reason == "ci_failed"

    # fix-1 completes with no code changes (output_sha == head_sha) and no review
    # was ever requested for OTHER (review_requested=False).
    fix_state = ci_fail.next_state
    assert fix_state.operation_kind == SemanticOperationKind.FIX
    unchanged = run(
        fix_state,
        observed_head_sha=OTHER,
        operation=done(fix_state, output=OTHER),
        review_complete=False,
        review_requested=False,
    )
    assert unchanged.next_phase == P.CI_VERIFICATION
    assert unchanged.reason == "unchanged_after_ci_fix"
    assert unchanged.next_state.operation_status == SemanticOperationStatus.COMPLETED
    assert unchanged.next_state.fix_completed is True

    # Once CI passes on OTHER, it advances to REVIEW_PENDING (round 2).
    ci_ok = run(
        unchanged.next_state,
        observed_head_sha=OTHER,
        ci=SemanticCiObservation(OTHER, SemanticCiConclusion.SUCCESS),
    )
    assert ci_ok.next_phase == P.REVIEW_PENDING
    assert ci_ok.reason == "re_review_changed_head"
    assert ci_ok.next_round == 2
