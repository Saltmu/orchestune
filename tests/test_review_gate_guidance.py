"""Regression tests for #2096: Layer-2 review_gate_blocked / pending guidance."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from orchestune.dispatch.loop import _review_gate_line
from orchestune.dispatch.pre_scheduling_integration import _run_best_effort_phase
from orchestune.integrator import IntegrationPipeline, IntegratorConfig
from orchestune.integrator.types import IntegrationContext, IntegrationStatus
from orchestune.review.semantic_gate import (
    SemanticOperationKind,
    SemanticOperationStatus,
    SemanticReviewPhase,
)
from tests.review.semantic_review_state_support import HEAD, IDENTITY, make_state


def _context(tmp_path: Path, *, status: IntegrationStatus, state) -> IntegrationContext:
    cfg = IntegratorConfig(
        parent_issue_number=1898,
        apply=True,
        forge=MagicMock(),
    )
    ctx = IntegrationContext(
        config=cfg,
        original_root=tmp_path,
        repository_root=tmp_path,
        base_branch="parent/issue-1898",
        temp_branch="tmp/int-1898",
    )
    ctx.status = status
    ctx.merged_tasks = ["docs-operator-guide-layer"]
    ctx.integration_pr_number = 2092
    ctx.attempt_identity = IDENTITY
    ctx.semantic_review_state = state
    ctx.error = "integration attempt is not finalizable"
    return ctx


def test_integrator_final_report_includes_semantic_context_on_review_gate_blocked(
    tmp_path: Path,
) -> None:
    state = make_state(
        phase=SemanticReviewPhase.ESCALATED,
        round=1,
        head_sha=HEAD,
        escalation_reason="ci_verification_timeout",
        operation_id="op-2096-r1",
        operation_kind=SemanticOperationKind.FIX,
        operation_status=SemanticOperationStatus.INDETERMINATE,
    )
    ctx = _context(tmp_path, status=IntegrationStatus.REVIEW_GATE_BLOCKED, state=state)
    report = IntegrationPipeline._build_final_report(
        ctx, {"status": IntegrationStatus.REVIEW_GATE_BLOCKED}
    )
    assert report["status"] == IntegrationStatus.REVIEW_GATE_BLOCKED
    assert report["integration_pr_number"] == 2092
    assert report["attempt_id"] == IDENTITY.attempt_id
    assert report["semantic_review_phase"] == "escalated"
    assert report["escalation_reason"] == "ci_verification_timeout"
    assert report["semantic_operation_status"] == "indeterminate"


def test_integrator_final_report_includes_operation_status_on_semantic_review_pending(
    tmp_path: Path,
) -> None:
    state = make_state(
        phase=SemanticReviewPhase.FIX_IN_PROGRESS,
        round=1,
        head_sha=HEAD,
        operation_id="op-2096-r1",
        operation_kind=SemanticOperationKind.FIX,
        operation_status=SemanticOperationStatus.INDETERMINATE,
    )
    ctx = _context(
        tmp_path, status=IntegrationStatus.SEMANTIC_REVIEW_PENDING, state=state
    )
    report = IntegrationPipeline._build_final_report(
        ctx, {"status": IntegrationStatus.SEMANTIC_REVIEW_PENDING}
    )
    assert report["integration_pr_number"] == 2092
    assert report["semantic_review_phase"] == "fix_in_progress"
    assert report["semantic_operation_status"] == "indeterminate"


def test_review_gate_line_guides_layer2_escalated_with_pr_reason_and_commands() -> None:
    report = {
        "status": "review_gate_blocked",
        "error": "integration attempt is not finalizable",
        "integration_pr_number": 2092,
        "semantic_review_phase": "escalated",
        "escalation_reason": "ci_verification_timeout",
    }
    line = _review_gate_line(report, 1898)
    assert "pr=#2092" in line
    assert "ci_verification_timeout" in line
    assert "orchestune review status --pr 2092" in line
    assert "orchestune review retry --pr 2092" in line
    assert " | " not in line


def test_review_gate_line_guides_fix_provider_unavailable_with_unsafe_hint() -> None:
    report = {
        "status": "review_gate_blocked",
        "error": "integration attempt is not finalizable",
        "integration_pr_number": 2092,
        "semantic_review_phase": "escalated",
        "escalation_reason": "fix_provider_unavailable",
    }
    line = _review_gate_line(report, 1898)
    assert "pr=#2092" in line
    assert "fix_provider_unavailable" in line
    assert "orchestune review status --pr 2092" in line
    assert "--allow-unsafe-agent-execution" in line


def test_review_gate_line_guides_fix_in_progress_indeterminate() -> None:
    report = {
        "status": "review_gate_blocked",
        "error": "integration attempt is not finalizable",
        "integration_pr_number": 2092,
        "semantic_review_phase": "fix_in_progress",
        "semantic_operation_status": "indeterminate",
    }
    line = _review_gate_line(report, 1898)
    assert "pr=#2092" in line
    assert "fix_in_progress" in line
    assert "indeterminate" in line
    assert "orchestune review status --pr 2092" in line


def test_review_gate_line_preserves_child_review_gate_and_generic_error() -> None:
    child_line = _review_gate_line(
        {
            "status": "review_gate_blocked",
            "child_review_gate_failures": [{"issue_number": 1947, "reason": "skipped"}],
        },
        42,
    )
    assert (
        child_line
        == "[orchestune:loop] review_gate_blocked targets=#1947(skipped); run: orchestune status -p 42"
    )

    generic_line = _review_gate_line(
        {"status": "review_gate_blocked", "error": "stale review"}, 42
    )
    assert (
        generic_line
        == "[orchestune:loop] review_gate_blocked reason=stale review; run: orchestune status -p 42"
    )


def test_pre_scheduling_integration_emits_layer2_guidance_on_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    report = {
        "status": "review_gate_blocked",
        "error": "integration attempt is not finalizable",
        "integration_pr_number": 2092,
        "semantic_review_phase": "escalated",
        "escalation_reason": "ci_verification_timeout",
    }
    _run_best_effort_phase(
        phase_name="integrator",
        report_label="Integrator Report",
        work=lambda: report,
        auth_error=None,
        auth_error_message="auth failed",
        failure_message="failed",
    )
    stderr = capsys.readouterr().err
    assert "pr=#2092" in stderr
    assert "orchestune review status --pr 2092" in stderr
    assert "orchestune review retry --pr 2092" in stderr
