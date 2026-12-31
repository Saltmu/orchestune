"""Tests for decision explanation contract, reconciliation, reference compression, and guidance (#2671)."""

from __future__ import annotations

from orchestune.complete.contracts import CompleteFailureReason, CompleteRequest
from orchestune.complete.preflight import _validate_ownership
from orchestune.consistency.invariants.status import PRIMARY_STATUS_MISSING
from orchestune.decision_explanation import (
    DecisionExplanation,
    DecisionOutcome,
    WaitingOn,
    aggregate_waiting_explanations,
    build_raw_output_ref,
    reconcile_explanations,
)
from orchestune.operator_guidance import (
    build_fix_in_progress_details,
    build_semantic_review_pending_details,
    format_layer2_review_gate_guidance,
)


def test_reconcile_detects_empty_and_unknown_reason_codes() -> None:
    exps = [
        DecisionExplanation(
            subject="issue:1",
            outcome=DecisionOutcome.EXCLUDED,
            reason_code="",
        ),
        DecisionExplanation(
            subject="issue:2",
            outcome=DecisionOutcome.WAITING,
            reason_code="nonexistent_reason_xyz",
        ),
        DecisionExplanation(
            subject="issue:3",
            outcome=DecisionOutcome.EXCLUDED,
            reason_code="unknown",
            detail="",
        ),
    ]
    result = reconcile_explanations(["issue:1", "issue:2", "issue:3"], exps)
    codes = {finding.code for finding in result.findings}
    assert result.degraded is True
    assert "reason_code_empty" in codes
    assert "reason_code_unknown" in codes
    assert "unknown_reason_missing_detail" in codes


def test_reconcile_detects_missing_duplicate_and_count_mismatch() -> None:
    exps = [
        DecisionExplanation(
            subject="issue:1",
            outcome=DecisionOutcome.WAITING,
            reason_code="dependency",
        ),
        DecisionExplanation(
            subject="issue:1",
            outcome=DecisionOutcome.WAITING,
            reason_code="dependency",
        ),
    ]
    result = reconcile_explanations(["issue:1", "issue:2", "issue:3"], exps)
    codes = {finding.code for finding in result.findings}
    assert result.degraded is True
    assert result.input_count == 3
    assert result.output_count == 2
    assert "subject_missing_explanation" in codes
    assert "subject_duplicate_explanation" in codes
    assert "reconciliation_count_mismatch" in codes


def test_reconcile_clean_when_all_subjects_accounted_for() -> None:
    exps = [
        DecisionExplanation(
            subject="issue:1",
            outcome=DecisionOutcome.TRANSITIONED,
            reason_code="selected",
            waiting_on=WaitingOn.AGENT,
        ),
        DecisionExplanation(
            subject="issue:2",
            outcome=DecisionOutcome.EXCLUDED,
            reason_code=PRIMARY_STATUS_MISSING,
            detail="missing primary status label",
            waiting_on=WaitingOn.USER,
        ),
    ]
    result = reconcile_explanations(["issue:1", "issue:2"], exps)
    assert result.degraded is False
    assert result.findings == ()
    assert result.input_count == 2
    assert result.output_count == 2
    assert result.outcome_counts == {"excluded": 1, "transitioned": 1}


def test_raw_output_ref_pointer_and_truncation_notice() -> None:
    ref = build_raw_output_ref(
        "full log contents\nline2\n",
        path="reports/parent-1/run/result.json",
        report_id="run-123",
        truncated=True,
        truncation_range="bytes 0..1024/4096",
    )
    assert ref.digest is not None and ref.digest.startswith("sha256:")
    assert ref.size_bytes == len(b"full log contents\nline2\n")
    pointer = ref.format_pointer()
    assert "id=run-123" in pointer
    assert "path=reports/parent-1/run/result.json" in pointer
    assert "truncated(bytes 0..1024/4096)" in pointer


def test_aggregate_waiting_explanations_across_cycles() -> None:
    exps = [
        DecisionExplanation(
            subject="issue:10",
            outcome=DecisionOutcome.WAITING,
            reason_code="dependency",
            waiting_on=WaitingOn.ENGINE,
            observed_at="2026-12-31T10:00:00+00:00",
            since="2026-12-31T09:00:00+00:00",
        ),
        DecisionExplanation(
            subject="issue:11",
            outcome=DecisionOutcome.WAITING,
            reason_code="dependency",
            waiting_on=WaitingOn.ENGINE,
            observed_at="2026-12-31T10:00:00+00:00",
            since="2026-12-31T09:30:00+00:00",
        ),
    ]
    first = aggregate_waiting_explanations(exps)
    assert len(first) == 1
    assert first[0].count == 1
    assert first[0].first_seen == "2026-12-31T09:00:00+00:00"
    assert first[0].subjects == ("issue:10", "issue:11")

    second_exps = [
        DecisionExplanation(
            subject="issue:10",
            outcome=DecisionOutcome.WAITING,
            reason_code="dependency",
            waiting_on=WaitingOn.ENGINE,
            observed_at="2026-12-31T10:05:00+00:00",
        )
    ]
    prev = {f"{first[0].reason_code}:{first[0].waiting_on.value}": first[0].to_dict()}
    second = aggregate_waiting_explanations(second_exps, previous=prev)
    assert len(second) == 1
    assert second[0].count == 2
    assert second[0].first_seen == "2026-12-31T09:00:00+00:00"
    assert second[0].last_seen == "2026-12-31T10:05:00+00:00"


def test_semantic_review_pending_and_fix_in_progress_guidance() -> None:
    pending_report = {
        "status": "semantic_review_pending",
        "integration_pr_number": 2700,
        "semantic_review_phase": "review_pending",
        "dispatch_mode": "integrate-only",
    }
    pending = build_semantic_review_pending_details(pending_report)
    assert pending["phase"] == "review_pending"
    assert "integrate-only" in pending["not_dispatched_reason"]
    assert pending["waiting_on"] == "user"
    assert pending["next_action"]
    pending_line = format_layer2_review_gate_guidance(pending_report)
    assert pending_line is not None
    assert "waiting_on=user" in pending_line
    assert "why=" in pending_line
    assert "next=" in pending_line

    fix_report = {
        "status": "semantic_review_pending",
        "integration_pr_number": 2700,
        "semantic_review_phase": "fix_in_progress",
        "operation_id": "op-42",
        "phase_started_at": "2026-12-31T10:00:00Z",
        "last_progress_at": "2026-12-31T10:04:00Z",
        "finding_count": 3,
        "fix_idle_timeout_seconds": 600,
        "idle_elapsed_seconds": 180,
    }
    fix = build_fix_in_progress_details(fix_report)
    assert fix["operation_id"] == "op-42"
    assert fix["started_at"] == "2026-12-31T10:00:00Z"
    assert fix["last_activity_at"] == "2026-12-31T10:04:00Z"
    assert fix["finding_count"] == 3
    assert fix["idle_timeout_remaining_seconds"] == 420
    fix_line = format_layer2_review_gate_guidance(fix_report)
    assert fix_line is not None
    assert "operation=op-42" in fix_line
    assert "findings=3" in fix_line
    assert "idle_remaining=420s" in fix_line


def test_claim_not_found_includes_target_and_scope() -> None:
    req = CompleteRequest(
        issue_number=2671,
        result="done",
        claim_id="claim-missing-123",
    )
    ok, msg, reason, active = _validate_ownership(req, run_state=None)
    assert ok is False
    assert reason is CompleteFailureReason.CLAIM_NOT_FOUND
    assert active is None
    assert msg is not None
    assert "issue:#2671" in msg
    assert "claim-missing-123" in msg
    assert "run_state.active_worktrees[unavailable]" in msg
    assert "active_count=0" in msg
