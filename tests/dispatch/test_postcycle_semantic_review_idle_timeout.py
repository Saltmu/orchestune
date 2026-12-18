"""Postcycle regression tests for #2570/#2571 fix adoption and idle timeout."""

from __future__ import annotations

from typing import Any

from orchestune.dispatch.semantic_review.adapters import SemanticOperationResult
from orchestune.integrator.semantic_claim import PushResult, PushStatus
from orchestune.review.semantic_gate import (
    SemanticFixResultV1,
    SemanticOperationStatus,
    SemanticReviewRetryV1,
    format_semantic_fix_result_marker,
    format_semantic_review_retry_marker,
)
from orchestune.review.semantic_gate import (
    SemanticReviewPhase as P,
)
from tests.dispatch.test_postcycle_semantic_review import (
    ATTEMPT,
    FIXED,
    HEAD,
    PR,
    World,
    _phases,
)
from tests.dispatch.test_postcycle_semantic_review import (
    world as _world_fixture,
)

world = _world_fixture


class TestFixAdoptionAndIdleTimeout:
    def test_manual_fix_after_timeout_retry_adopts_and_runs_ci(
        self, world: World
    ) -> None:
        world.seed()
        world.cycle()
        world.review()
        world.cycle()
        op_id = world.state.operation_id
        assert op_id is not None
        dispatched_before = len(world.dispatched)
        world.cycle(minutes=60 * 7)
        assert world.state.phase is P.ESCALATED
        assert world.state.escalated_from is P.FIX_IN_PROGRESS
        world.finish_job(output=FIXED)
        req = SemanticReviewRetryV1(ATTEMPT, HEAD, "req-manual", "retry", "manual fix")
        world.post(PR, format_semantic_review_retry_marker(req), "alice")
        report = world.cycle()
        assert _phases(report) == ("escalated", "ci_verification")
        assert len(world.dispatched) == dispatched_before
        assert world.pr_head == FIXED
        assert world.state.head_sha == FIXED
        assert world.state.operation_id == op_id
        assert world.state.last_retry_request_id == "req-manual"
        world.ci_result = "success"
        report2 = world.cycle()
        assert _phases(report2) == ("ci_verification", "review_pending")

    def test_manual_fix_adoption_recovers_after_promotion_crash_without_double_promote(
        self, world: World
    ) -> None:
        world.seed()
        world.cycle()
        world.review()
        world.cycle()
        world.cycle(minutes=90)
        assert world.state.phase is P.ESCALATED
        world.finish_job(output=FIXED)
        world.pr_head = FIXED
        promoted: list[str] = []

        def _record_promote(*_a: Any, **_k: Any) -> PushResult:
            promoted.append("x")
            return PushResult(PushStatus.PUSHED, world.claim)

        world.claim_overrides["promote"] = _record_promote
        req = SemanticReviewRetryV1(ATTEMPT, HEAD, "req-crash", "retry", "manual fix")
        world.post(PR, format_semantic_review_retry_marker(req), "alice")
        report = world.cycle()
        assert _phases(report) == ("escalated", "ci_verification")
        assert len(promoted) == 0
        assert len(world.dispatched) == 1

    def test_retry_rejects_old_generation_and_invalid_artifacts(
        self, world: World
    ) -> None:
        world.seed()
        world.cycle()
        world.review()
        world.cycle()
        old_op = world.state.operation_id
        assert old_op is not None
        world.cycle(minutes=90)
        assert world.state.phase is P.ESCALATED
        wrong_result = SemanticFixResultV1(
            ATTEMPT, "wrong-op-id", HEAD, FIXED, 999, "completed"
        )
        world.post(PR, format_semantic_fix_result_marker(wrong_result))
        world.ops_overrides["poll"] = lambda *a, **k: SemanticOperationResult(
            old_op,
            SemanticOperationStatus.INDETERMINATE,
            input_sha=HEAD,
            error_code="artifact_mismatch",
        )
        req = SemanticReviewRetryV1(ATTEMPT, HEAD, "req-bad", "retry", "check")
        world.post(PR, format_semantic_review_retry_marker(req), "alice")
        world.cycle()
        assert world.state.phase is P.ESCALATED
        assert world.pr_head == HEAD
        assert len(world.dispatched) == 1

    def test_failed_operation_retry_read_twice_reserves_once(
        self, world: World
    ) -> None:
        world.seed()
        world.cycle()
        world.review()
        world.cycle()
        op_id = world.state.operation_id
        assert op_id is not None
        world.cycle(minutes=90)
        assert world.state.phase is P.ESCALATED
        world.ops_overrides["poll"] = lambda *a, operation_id, **k: (
            SemanticOperationResult(
                operation_id,
                SemanticOperationStatus.FAILED,
                input_sha=HEAD,
                error_code="fix_failed",
            )
            if operation_id == op_id
            else SemanticOperationResult(operation_id, SemanticOperationStatus.RUNNING)
        )
        req = SemanticReviewRetryV1(ATTEMPT, HEAD, "req-fail", "retry", "retry failed")
        world.post(PR, format_semantic_review_retry_marker(req), "alice")
        world.cycle()
        assert world.state.phase is P.FIX_IN_PROGRESS
        assert len(world.dispatched) == 2
        world.cycle()
        assert len(world.dispatched) == 2

    def test_fix_idle_timeout_extends_on_new_progress_and_persists_across_restart(
        self, world: World
    ) -> None:
        world.seed()
        world.cycle()
        world.review()
        world.cycle()
        op_id = world.state.operation_id
        assert op_id is not None
        token = "log:100"
        world.ops_overrides["poll"] = lambda *a, **k: SemanticOperationResult(
            op_id,
            SemanticOperationStatus.RUNNING,
            input_sha=HEAD,
            progress_supported=True,
            progress_kind="log_output",
            progress_token=token,
        )
        world.cycle(minutes=9)
        assert world.state.phase is P.FIX_IN_PROGRESS
        assert world.state.last_progress_token == "log:100"
        progress_at = world.state.last_progress_at
        assert progress_at is not None

        world.cycle(minutes=5)
        assert world.state.phase is P.FIX_IN_PROGRESS
        assert world.state.last_progress_at == progress_at

        world.cycle(minutes=6)
        assert world.state.phase is P.ESCALATED
        assert world.state.escalation_reason == "fix_in_progress_idle_timeout"
