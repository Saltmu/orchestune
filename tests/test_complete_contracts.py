"""Tests for complete package shared contracts and domain models (#997)."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from orchestune.claim.contracts import OwnerKind
from orchestune.complete import (
    BlockedPayload,
    CompleteExitCode,
    CompleteFailure,
    CompleteFailureReason,
    CompleteRequest,
    CompleteResult,
    CompleteStage,
    CompletionEvidence,
    DonePayload,
    NotNeededPayload,
    can_transition,
    failure_reason_to_exit_code,
)
from orchestune.outcome_record import (
    MAX_REASON_LENGTH,
    REASON_BASE_BRANCH_RED,
    RESULT_BLOCKED,
    RESULT_DONE,
    RESULT_NOT_NEEDED,
    OutcomeRecord,
    ReviewSummary,
    parse_from_comments,
)


class TestCompletePayloadsAndRequests:
    """Test input types and validation for done/not-needed/blocked (#997)."""

    def test_done_request_construction_and_validation(self):
        req = CompleteRequest.done(
            issue_number=997,
            pr=1001,
            owner_token="token-123",
            claim_id="claim-abc",
            owner_kind=OwnerKind.INTERACTIVE,
            review=ReviewSummary(bot="claude", rounds=1, verdict="approved"),
            ci="passed",
            baseline_regressions=("test_a",),
        )
        assert req.issue_number == 997
        assert req.result == RESULT_DONE
        assert req.owner_token == "token-123"
        assert req.claim_id == "claim-abc"
        assert req.owner_kind == OwnerKind.INTERACTIVE
        assert isinstance(req.payload, DonePayload)
        assert req.payload.pr == 1001
        assert req.payload.review.verdict == "approved"
        assert req.payload.ci == "passed"
        assert req.payload.baseline_regressions == ("test_a",)

        # Validation succeeds
        req.validate()

    def test_completion_evidence_parameter_object(self):
        evidence = CompletionEvidence(
            review=ReviewSummary(bot="codex", rounds=2, verdict="pass"),
            reviewer="codex",
            review_reply=Path("reply.md"),
            ci="passed",
            baseline_regressions=("reg1",),
            base_sha="base123",
            attempt=2,
        )
        assert evidence.reviewer == "codex"
        assert evidence.review.verdict == "pass"
        assert evidence.review_reply == Path("reply.md")
        assert evidence.ci == "passed"
        assert evidence.baseline_regressions == ("reg1",)
        assert evidence.base_sha == "base123"
        assert evidence.attempt == 2

    def test_done_request_with_completion_evidence(self):
        evidence = CompletionEvidence(
            review=ReviewSummary(bot="codex", rounds=1, verdict="pass"),
            reviewer="codex",
            review_reply=Path(".orchestune/reply.md"),
            ci="passed",
            baseline_regressions=("test_b",),
        )
        req = CompleteRequest.done(
            issue_number=1663,
            pr=2001,
            evidence=evidence,
            owner_token="token-evidence",
            claim_id="claim-evidence",
        )
        assert req.issue_number == 1663
        assert req.result == RESULT_DONE
        assert req.owner_token == "token-evidence"
        assert req.claim_id == "claim-evidence"
        assert isinstance(req.payload, DonePayload)
        assert req.payload.pr == 2001
        assert req.payload.reviewer == "codex"
        assert req.payload.review_reply == Path(".orchestune/reply.md")
        assert req.payload.review.verdict == "pass"
        assert req.payload.ci == "passed"
        assert req.payload.baseline_regressions == ("test_b",)
        req.validate()

    def test_blocked_request_with_completion_evidence(self):
        evidence = CompletionEvidence(
            review=ReviewSummary(bot="claude", rounds=2, verdict="timeout"),
            ci="failed",
            base_sha="base-sha-456",
            attempt=3,
        )
        req = CompleteRequest.blocked(
            issue_number=1663,
            reason="ci-failed",
            evidence=evidence,
            claim_id="claim-blocked",
        )
        assert req.issue_number == 1663
        assert req.result == RESULT_BLOCKED
        assert isinstance(req.payload, BlockedPayload)
        assert req.payload.reason == "ci-failed"
        assert req.payload.base_sha == "base-sha-456"
        assert req.payload.attempt == 3
        assert req.payload.review.verdict == "timeout"
        assert req.payload.ci == "failed"
        req.validate()

    def test_done_and_blocked_reject_unexpected_kwargs(self):
        with pytest.raises(TypeError, match="unexpected keyword argument"):
            CompleteRequest.done(1663, 1, invalid_arg="bad")
        with pytest.raises(TypeError, match="unexpected keyword argument"):
            CompleteRequest.blocked(1663, "reason", invalid_arg="bad")

    def test_not_needed_request_construction_and_validation(self):
        req = CompleteRequest.not_needed(
            issue_number=997,
            owner_token="token-123",
            claim_id="claim-abc",
        )
        assert req.issue_number == 997
        assert req.result == RESULT_NOT_NEEDED
        assert isinstance(req.payload, NotNeededPayload)

        # Validation succeeds
        req.validate()

    def test_request_fingerprint_tracks_only_canonical_user_intent(self):
        first = CompleteRequest.done(
            issue_number=997,
            pr=1001,
            owner_token="token-one",
            claim_id="claim-one",
            review=ReviewSummary(bot="claude", rounds=1, verdict="approved"),
            ci="passed",
            baseline_regressions=("test_a",),
        )
        same_request = CompleteRequest.done(
            issue_number=997,
            pr=1001,
            owner_token="token-two",
            claim_id="claim-two",
            review=ReviewSummary(bot="claude", rounds=1, verdict="approved"),
            ci="passed",
            baseline_regressions=("test_a",),
        )
        changed_request = CompleteRequest.done(
            issue_number=997,
            pr=1002,
            review=ReviewSummary(bot="claude", rounds=1, verdict="approved"),
            ci="passed",
            baseline_regressions=("test_a",),
        )

        assert first.request_fingerprint == same_request.request_fingerprint
        assert first.request_fingerprint != changed_request.request_fingerprint
        assert len(first.request_fingerprint) == 64
        assert (
            first.request_fingerprint
            == "70cff0a7d3dff5211623cb6e30d94cadd5839e356ae5a7b9bb5b81b04ce572aa"
        )

    def test_blocked_request_construction_and_validation(self):
        req = CompleteRequest.blocked(
            issue_number=997,
            reason=REASON_BASE_BRANCH_RED,
            base_sha="abc1234",
            attempt=1,
            owner_token="token-123",
            claim_id="claim-abc",
            review=ReviewSummary(bot="claude", rounds=2, verdict="timeout"),
        )
        assert req.issue_number == 997
        assert req.result == RESULT_BLOCKED
        assert isinstance(req.payload, BlockedPayload)
        assert req.payload.reason == REASON_BASE_BRANCH_RED
        assert req.payload.base_sha == "abc1234"
        assert req.payload.attempt == 1
        assert req.payload.review.verdict == "timeout"

        # Validation succeeds
        req.validate()

    def test_validation_rejects_mismatched_payloads(self):
        # done without DonePayload / without pr
        invalid_done = CompleteRequest(
            issue_number=997,
            result=RESULT_DONE,
            payload=None,
        )
        with pytest.raises(
            ValueError,
            match="Done request requires a DonePayload with a valid positive integer pr",
        ):
            invalid_done.validate()

        # not-needed with DonePayload or BlockedPayload
        invalid_not_needed = CompleteRequest(
            issue_number=997,
            result=RESULT_NOT_NEEDED,
            payload=DonePayload(pr=100),
        )
        with pytest.raises(
            ValueError,
            match="Not-needed request must only have NotNeededPayload or None",
        ):
            invalid_not_needed.validate()

        invalid_not_needed_blocked = CompleteRequest(
            issue_number=997,
            result=RESULT_NOT_NEEDED,
            payload=BlockedPayload(reason="some reason"),
        )
        with pytest.raises(
            ValueError,
            match="Not-needed request must only have NotNeededPayload or None",
        ):
            invalid_not_needed_blocked.validate()

        # boolean or non-positive PR number rejected
        for bad_pr in (True, False, 0, -1):
            with pytest.raises(
                ValueError,
                match="pr must be a valid positive non-boolean integer",
            ):
                DonePayload(pr=bad_pr)  # type: ignore

        # boolean or non-positive issue_number rejected across factories and classes
        for bad_issue in (True, False, 0, -1):
            with pytest.raises(
                ValueError,
                match="issue_number must be a valid positive non-boolean integer",
            ):
                CompleteRequest.done(issue_number=bad_issue, pr=1001)  # type: ignore

            with pytest.raises(
                ValueError,
                match="issue_number must be a valid positive non-boolean integer",
            ):
                CompleteRequest.not_needed(issue_number=bad_issue)  # type: ignore

            with pytest.raises(
                ValueError,
                match="issue_number must be a valid positive non-boolean integer",
            ):
                CompleteRequest.blocked(issue_number=bad_issue, reason="blocked reason")  # type: ignore

            with pytest.raises(
                ValueError,
                match="issue_number must be a valid positive non-boolean integer",
            ):
                CompleteRequest(  # type: ignore
                    issue_number=bad_issue,
                    result=RESULT_DONE,
                    payload=DonePayload(pr=1001),
                )

            with pytest.raises(
                ValueError,
                match="issue_number must be a valid positive non-boolean integer",
            ):
                CompleteResult.success_result(  # type: ignore
                    issue_number=bad_issue,
                    result=RESULT_DONE,
                )

            with pytest.raises(
                ValueError,
                match="issue_number must be None or a valid positive non-boolean integer",
            ):
                CompleteFailure(  # type: ignore
                    reason=CompleteFailureReason.INVALID_REQUEST,
                    message="test",
                    issue_number=bad_issue,
                )

        # boolean or non-positive attempt rejected in BlockedPayload
        for bad_attempt in (True, False, 0, -1):
            with pytest.raises(
                ValueError,
                match="attempt must be None or a valid positive non-boolean integer",
            ):
                BlockedPayload(reason="some reason", attempt=bad_attempt)  # type: ignore

        # valid attempt values accepted
        assert BlockedPayload(reason="some reason", attempt=None).attempt is None
        assert BlockedPayload(reason="some reason", attempt=1).attempt == 1
        assert BlockedPayload(reason="some reason", attempt=3).attempt == 3

        # blocked with empty or whitespace-only reason rejected
        for bad_reason in ("", "   ", "\t\n\r"):
            with pytest.raises(
                ValueError,
                match="reason must be a non-empty string containing non-whitespace characters",
            ):
                BlockedPayload(reason=bad_reason)

        # boolean or non-positive review rounds rejected in DonePayload and BlockedPayload
        for bad_rounds in (True, False, 0, -1):
            bad_review = ReviewSummary(
                bot="codex", rounds=bad_rounds, verdict="approved"
            )  # type: ignore
            with pytest.raises(
                ValueError,
                match="review must be a ReviewSummary with rounds as None or a valid positive non-boolean integer",
            ):
                DonePayload(pr=1001, review=bad_review)

            with pytest.raises(
                ValueError,
                match="review must be a ReviewSummary with rounds as None or a valid positive non-boolean integer",
            ):
                BlockedPayload(reason="some reason", review=bad_review)

            with pytest.raises(
                ValueError,
                match="review must be a ReviewSummary with rounds as None or a valid positive non-boolean integer",
            ):
                CompleteRequest.done(issue_number=997, pr=1001, review=bad_review)

            with pytest.raises(
                ValueError,
                match="review must be a ReviewSummary with rounds as None or a valid positive non-boolean integer",
            ):
                CompleteRequest.blocked(
                    issue_number=997, reason="some reason", review=bad_review
                )

        # valid review accepted
        valid_review_none = ReviewSummary(bot="codex", rounds=None, verdict="approved")
        valid_review_num = ReviewSummary(bot="codex", rounds=2, verdict="approved")
        assert DonePayload(pr=1001, review=valid_review_none).review.rounds is None
        assert DonePayload(pr=1001, review=valid_review_num).review.rounds == 2
        assert (
            BlockedPayload(reason="some reason", review=valid_review_none).review.rounds
            is None
        )
        assert (
            BlockedPayload(reason="some reason", review=valid_review_num).review.rounds
            == 2
        )

        # blocked reason exceeding MAX_REASON_LENGTH is capped to canonical length
        long_reason = "x" * 150
        payload_long = BlockedPayload(reason=long_reason)
        assert len(payload_long.reason) == 100
        assert payload_long.reason == "x" * 100

        # invalid result kind
        invalid_result = CompleteRequest(
            issue_number=997,
            result="unknown-kind",
            payload=None,
        )
        with pytest.raises(ValueError, match="Invalid complete result: 'unknown-kind'"):
            invalid_result.validate()

    def test_to_outcome_record_derivation(self):
        req_done = CompleteRequest.done(
            issue_number=997,
            pr=1001,
            review=ReviewSummary(bot="claude", rounds=1, verdict="approved"),
            ci="passed",
            baseline_regressions=("test_a",),
        )
        rec_done = req_done.to_outcome_record()
        assert rec_done.result == RESULT_DONE
        assert rec_done.issue == 997
        assert rec_done.pr == 1001
        assert rec_done.review.verdict == "approved"
        assert rec_done.ci == "passed"
        assert rec_done.baseline_regressions == ("test_a",)

        req_not_needed = CompleteRequest.not_needed(issue_number=997)
        rec_not_needed = req_not_needed.to_outcome_record()
        assert rec_not_needed.result == RESULT_NOT_NEEDED
        assert rec_not_needed.issue == 997
        assert rec_not_needed.pr is None

        req_blocked = CompleteRequest.blocked(
            issue_number=997,
            reason=f"  \t {REASON_BASE_BRANCH_RED} \n ",
            base_sha="def5678",
            attempt=2,
        )
        rec_blocked = req_blocked.to_outcome_record()
        assert rec_blocked.result == RESULT_BLOCKED
        assert rec_blocked.issue == 997
        assert rec_blocked.reason == REASON_BASE_BRANCH_RED
        assert rec_blocked.base_sha == "def5678"
        assert rec_blocked.attempt == 2

        # Round trip test: rendered records can be parsed back with canonical preservation
        for rec in (rec_done, rec_not_needed, rec_blocked):
            rendered = rec.render()
            parsed = parse_from_comments([{"body": rendered}])
            assert parsed is not None
            assert parsed == rec

        # Round trip with long reason exceeds MAX_REASON_LENGTH: preserved identically
        req_long_blocked = CompleteRequest.blocked(
            issue_number=997,
            reason="long reason prefix: " + "y" * 120,
        )
        rec_long_blocked = req_long_blocked.to_outcome_record()
        assert len(rec_long_blocked.reason) == MAX_REASON_LENGTH
        parsed_long = parse_from_comments([{"body": rec_long_blocked.render()}])
        assert parsed_long is not None
        assert parsed_long.reason == rec_long_blocked.reason

    def test_owner_token_is_masked_in_repr(self):
        req = CompleteRequest.done(
            issue_number=997,
            pr=1001,
            owner_token="super-secret-token-value",
        )
        assert "super-secret-token-value" not in repr(req)


class TestCompleteStageTransitions:
    """Test progression stages and state transitions (#997)."""

    def test_valid_sequential_transitions(self):
        # Normal complete progression
        assert can_transition(
            CompleteStage.INITIALIZING, CompleteStage.PREFLIGHT_VALIDATING
        )
        assert can_transition(
            CompleteStage.PREFLIGHT_VALIDATING, CompleteStage.EVIDENCE_VERIFYING
        )
        assert can_transition(
            CompleteStage.EVIDENCE_VERIFYING, CompleteStage.JOURNALING
        )
        assert can_transition(CompleteStage.JOURNALING, CompleteStage.POSTING)
        assert can_transition(CompleteStage.POSTING, CompleteStage.HANDED_OFF_TO_GC)

    def test_skipping_stages_or_backward_transitions_rejected(self):
        # Backward transitions rejected
        assert not can_transition(CompleteStage.HANDED_OFF_TO_GC, CompleteStage.POSTING)
        assert not can_transition(CompleteStage.POSTING, CompleteStage.INITIALIZING)

        # Illegal skipping rejected
        assert not can_transition(CompleteStage.INITIALIZING, CompleteStage.POSTING)
        assert not can_transition(
            CompleteStage.INITIALIZING, CompleteStage.HANDED_OFF_TO_GC
        )

    def test_label_confirmed_lifecycle_is_additive_to_the_legacy_handoff_path(self):
        assert can_transition(CompleteStage.RESERVED, CompleteStage.OUTCOME_POSTED)
        assert can_transition(
            CompleteStage.OUTCOME_POSTED, CompleteStage.LABEL_CONFIRMED
        )
        assert can_transition(CompleteStage.LABEL_CONFIRMED, CompleteStage.HANDED_OFF)
        assert not can_transition(CompleteStage.RESERVED, CompleteStage.HANDED_OFF)
        assert not can_transition(
            CompleteStage.OUTCOME_POSTED, CompleteStage.HANDED_OFF
        )

        # The #1001 writer remains usable until #1110 switches it.
        assert can_transition(CompleteStage.POSTING, CompleteStage.HANDED_OFF_TO_GC)

    def test_completion_journal_record_round_trips_and_rejects_skipped_stages(self):
        from orchestune.complete.journal import CompletionJournalRecord

        record = CompletionJournalRecord(
            repository_id="Saltmu/orchestune",
            issue_number=1003,
            generation_id="claim-1003",
            completion_id="completion-1003",
            owner_token_digest="a" * 64,
            request_fingerprint="b" * 64,
            result="done",
            target_label="status:done",
            outcome_payload={"result": "done", "issue": 1003, "pr": 42},
            stage=CompleteStage.RESERVED,
        )

        restored = CompletionJournalRecord.from_dict(record.to_dict())
        assert restored == record

        with pytest.raises(ValueError, match="result must match"):
            dataclasses.replace(record, outcome_payload={"issue": 1003, "pr": 42})
        with pytest.raises(ValueError, match="issue must match"):
            dataclasses.replace(record, outcome_payload={"result": "done", "pr": 42})

        with pytest.raises(ValueError, match="transition"):
            record.advance(
                CompleteStage.LABEL_CONFIRMED,
                label_evidence={
                    "status": "confirmed",
                    "observed_labels": ["status:done"],
                },
            )

    def test_label_transition_result_contract_distinguishes_failures(self):
        from orchestune.complete.contracts import (
            CompletionLabelStatus,
            CompletionLabelTransitionResult,
        )

        confirmed = CompletionLabelTransitionResult(
            status=CompletionLabelStatus.CONFIRMED,
            target_label="status:done",
            observed_labels=("status:done",),
        )
        assert confirmed.confirmed
        assert confirmed.exit_code == CompleteExitCode.SUCCESS

        conflict = CompletionLabelTransitionResult(
            status=CompletionLabelStatus.CONFLICT,
            target_label="status:done",
            observed_labels=("status:blocked-human-review",),
            failure_reason=CompleteFailureReason.LABEL_CONFLICT,
        )
        assert not conflict.confirmed
        assert conflict.exit_code == CompleteExitCode.LABEL_CONFLICT

        with pytest.raises(ValueError, match="observed_labels"):
            CompletionLabelTransitionResult(
                status=CompletionLabelStatus.CONFIRMED,
                target_label="status:done",
                observed_labels=(),
            )


class TestCompleteResultAndGCBoundary:
    """Test CLI and GC boundary: success means handoff to GC and excludes CompletionReceipt (#997)."""

    def test_successful_complete_result_represents_gc_handoff(self):
        res = CompleteResult.success_result(
            issue_number=997,
            result=RESULT_DONE,
            stage=CompleteStage.HANDED_OFF_TO_GC,
            claim_id="claim-abc",
            owner_kind=OwnerKind.INTERACTIVE,
            pr=1001,
        )
        assert res.success is True
        assert res.issue_number == 997
        assert res.result == RESULT_DONE
        assert res.stage == CompleteStage.HANDED_OFF_TO_GC
        assert res.handed_off_to_gc is True
        assert res.pr == 1001
        assert res.failure is None

    def test_complete_result_excludes_completion_receipt(self):
        """Acceptance Criteria: 成功はGC引渡しまでを意味し、CompletionReceiptを含まない。"""
        field_names = {f.name for f in dataclasses.fields(CompleteResult)}
        # Ensure CompletionReceipt is NOT a field of CompleteResult
        assert "receipt" not in field_names
        assert "completion_receipt" not in field_names

        # Inspect annotations to verify no reference to CompletionReceipt
        for field_type in CompleteResult.__annotations__.values():
            assert "CompletionReceipt" not in str(field_type)

        res = CompleteResult.success_result(
            issue_number=997,
            result=RESULT_DONE,
            stage=CompleteStage.HANDED_OFF_TO_GC,
        )
        assert not hasattr(res, "receipt")
        assert not hasattr(res, "completion_receipt")

    def test_successful_complete_result_rejects_non_handed_off_stage(self):
        """Codex finding: Reject successful results before GC handoff."""
        with pytest.raises(
            ValueError,
            match="Successful CompleteResult requires CompleteStage.HANDED_OFF_TO_GC",
        ):
            CompleteResult.success_result(
                issue_number=997,
                result=RESULT_DONE,
                stage=CompleteStage.INITIALIZING,
            )

    def test_complete_result_rejects_invalid_pr_number(self):
        for bad_pr in (True, False, 0, -1):
            with pytest.raises(
                ValueError,
                match="pr must be None or a valid positive non-boolean integer",
            ):
                CompleteResult.success_result(  # type: ignore
                    issue_number=997,
                    result=RESULT_DONE,
                    pr=bad_pr,
                )

    def test_constructor_enforces_gc_handoff_invariant(self):
        """Codex finding: Enforce the GC-handoff invariant in the constructor."""
        # success=True with earlier stage rejected
        with pytest.raises(
            ValueError,
            match="Successful CompleteResult requires CompleteStage.HANDED_OFF_TO_GC",
        ):
            CompleteResult(
                success=True,
                issue_number=997,
                result=RESULT_DONE,
                stage=CompleteStage.INITIALIZING,
                handed_off_to_gc=False,
            )

        # success=True without handed_off_to_gc=True rejected
        with pytest.raises(
            ValueError,
            match="Successful CompleteResult requires handed_off_to_gc=True",
        ):
            CompleteResult(
                success=True,
                issue_number=997,
                result=RESULT_DONE,
                stage=CompleteStage.HANDED_OFF_TO_GC,
                handed_off_to_gc=False,
            )

        # success=False with handed_off_to_gc=True rejected
        failure = CompleteFailure(
            reason=CompleteFailureReason.INVALID_REQUEST,
            message="bad request",
            issue_number=997,
        )
        with pytest.raises(
            ValueError,
            match="Failed CompleteResult cannot have handed_off_to_gc=True",
        ):
            CompleteResult(
                success=False,
                issue_number=997,
                result=RESULT_DONE,
                stage=CompleteStage.INITIALIZING,
                failure=failure,
                handed_off_to_gc=True,
            )

        # success=False with stage=HANDED_OFF_TO_GC rejected (constructor & factory)
        with pytest.raises(
            ValueError,
            match="Failed CompleteResult cannot be at CompleteStage.HANDED_OFF_TO_GC",
        ):
            CompleteResult(
                success=False,
                issue_number=997,
                result=RESULT_DONE,
                stage=CompleteStage.HANDED_OFF_TO_GC,
                failure=failure,
                handed_off_to_gc=False,
            )

        with pytest.raises(
            ValueError,
            match="Failed CompleteResult cannot be at CompleteStage.HANDED_OFF_TO_GC",
        ):
            CompleteResult.failure_result(
                issue_number=997,
                result=RESULT_DONE,
                stage=CompleteStage.HANDED_OFF_TO_GC,
                failure=failure,
            )

        # success=False without failure object rejected
        with pytest.raises(
            ValueError,
            match="Failed CompleteResult requires a CompleteFailure object",
        ):
            CompleteResult(
                success=False,
                issue_number=997,
                result=RESULT_DONE,
                stage=CompleteStage.INITIALIZING,
                failure=None,
                handed_off_to_gc=False,
            )

    def test_complete_result_rejects_noncanonical_result(self):
        """Codex finding: Reject noncanonical successful and failure result values."""
        failure = CompleteFailure(
            reason=CompleteFailureReason.INVALID_REQUEST,
            message="bad request",
            issue_number=997,
        )
        for bad_result in ("don", "not_needed", "block", "", "INVALID"):
            with pytest.raises(ValueError, match="Invalid complete result"):
                CompleteResult.success_result(
                    issue_number=997,
                    result=bad_result,
                )

            with pytest.raises(ValueError, match="Invalid complete result"):
                CompleteResult.failure_result(
                    issue_number=997,
                    result=bad_result,
                    stage=CompleteStage.INITIALIZING,
                    failure=failure,
                )

            with pytest.raises(ValueError, match="Invalid complete result"):
                CompleteResult(
                    success=True,
                    issue_number=997,
                    result=bad_result,
                    stage=CompleteStage.HANDED_OFF_TO_GC,
                    handed_off_to_gc=True,
                )

    def test_complete_result_validates_embedded_outcome_record(self):
        """Codex finding: Verify embedded outcome records match the result identity."""
        valid_record = OutcomeRecord(result=RESULT_DONE, issue=997, pr=1001)

        # Successful result accepts matching record
        res = CompleteResult.success_result(
            issue_number=997,
            result=RESULT_DONE,
            pr=1001,
            outcome_record=valid_record,
        )
        assert res.outcome_record == valid_record

        # Mismatched issue rejected
        mismatched_issue = OutcomeRecord(result=RESULT_DONE, issue=998, pr=1001)
        with pytest.raises(
            ValueError, match=r"outcome_record\.issue \(998\) does not match"
        ):
            CompleteResult.success_result(
                issue_number=997,
                result=RESULT_DONE,
                pr=1001,
                outcome_record=mismatched_issue,
            )

        # Mismatched result rejected
        mismatched_result = OutcomeRecord(
            result=RESULT_BLOCKED, issue=997, reason="base-branch-red"
        )
        with pytest.raises(
            ValueError, match=r"outcome_record\.result \('blocked'\) does not match"
        ):
            CompleteResult.success_result(
                issue_number=997,
                result=RESULT_DONE,
                pr=1001,
                outcome_record=mismatched_result,
            )

        # Boolean issue rejected in embedded record even if issue_number == 1
        boolean_issue_rec = OutcomeRecord(result=RESULT_DONE, issue=True, pr=1001)  # type: ignore
        with pytest.raises(
            ValueError,
            match=r"outcome_record\.issue must be a valid positive non-boolean integer",
        ):
            CompleteResult.success_result(
                issue_number=1,
                result=RESULT_DONE,
                pr=1001,
                outcome_record=boolean_issue_rec,
            )

        # One-sided PR mismatch rejected (top-level has PR, outcome_record has None)
        one_sided_pr_rec = OutcomeRecord(result=RESULT_DONE, issue=997, pr=None)
        with pytest.raises(
            ValueError,
            match=r"outcome_record\.pr \(None\) does not match CompleteResult\.pr \(1001\)",
        ):
            CompleteResult.success_result(
                issue_number=997,
                result=RESULT_DONE,
                pr=1001,
                outcome_record=one_sided_pr_rec,
            )

        # One-sided PR mismatch rejected (top-level has None, outcome_record has PR)
        with pytest.raises(
            ValueError,
            match=r"outcome_record\.pr \(1001\) does not match CompleteResult\.pr \(None\)",
        ):
            CompleteResult.success_result(
                issue_number=997,
                result=RESULT_DONE,
                pr=None,
                outcome_record=valid_record,
            )

        # Boolean PR rejected in embedded record
        boolean_pr_rec = OutcomeRecord(result=RESULT_DONE, issue=997, pr=True)  # type: ignore
        with pytest.raises(
            ValueError,
            match=r"outcome_record\.pr must be None or a valid positive non-boolean integer",
        ):
            CompleteResult.success_result(
                issue_number=997,
                result=RESULT_DONE,
                pr=1,
                outcome_record=boolean_pr_rec,
            )

        # Boolean attempt rejected in embedded record
        for bad_attempt in (True, False, 0, -1):
            bad_attempt_rec = OutcomeRecord(
                result=RESULT_DONE,
                issue=997,
                pr=1001,
                attempt=bad_attempt,  # type: ignore
            )
            with pytest.raises(
                ValueError,
                match=r"outcome_record\.attempt must be None or a valid positive non-boolean integer",
            ):
                CompleteResult.success_result(
                    issue_number=997,
                    result=RESULT_DONE,
                    pr=1001,
                    outcome_record=bad_attempt_rec,
                )

        # Boolean review rounds rejected in embedded record
        for bad_rounds in (True, False, 0, -1):
            bad_rounds_rec = OutcomeRecord(
                result=RESULT_DONE,
                issue=997,
                pr=1001,
                review=ReviewSummary(bot="codex", rounds=bad_rounds),  # type: ignore
            )
            with pytest.raises(
                ValueError,
                match=r"outcome_record\.review must be a ReviewSummary with rounds as None or a valid positive non-boolean integer",
            ):
                CompleteResult.success_result(
                    issue_number=997,
                    result=RESULT_DONE,
                    pr=1001,
                    outcome_record=bad_rounds_rec,
                )

        # Embedded blocked outcome_record requires canonical reason equal to sanitized form
        for bad_reason in (
            None,
            "",
            "   ",
            "\t\n",
            "  base-branch-red  ",
            "base-branch-red\n",
            "base\tbranch\nred",
            "base  branch  red",
            "x" * (MAX_REASON_LENGTH + 1),
        ):
            bad_blocked_rec = OutcomeRecord(
                result=RESULT_BLOCKED,
                issue=997,
                reason=bad_reason,  # type: ignore
            )
            with pytest.raises(
                ValueError,
                match=r"Blocked outcome_record requires a canonical reason string equal to its sanitized form",
            ):
                CompleteResult.success_result(
                    issue_number=997,
                    result=RESULT_BLOCKED,
                    outcome_record=bad_blocked_rec,
                )

        # Embedded non-blocked outcome_record rejects arbitrary non-canonical reason
        for bad_done_reason in ("custom-reason", "some-unregistered-reason"):
            bad_done_rec = OutcomeRecord(
                result=RESULT_DONE,
                issue=997,
                pr=1001,
                reason=bad_done_reason,
            )
            with pytest.raises(
                ValueError,
                match=r"Non-blocked outcome_record reason must be None or in VALID_REASONS",
            ):
                CompleteResult.success_result(
                    issue_number=997,
                    result=RESULT_DONE,
                    pr=1001,
                    outcome_record=bad_done_rec,
                )

        # Valid blocked outcome_record accepted and round-trips through render/parse
        valid_blocked_rec = OutcomeRecord(
            result=RESULT_BLOCKED,
            issue=997,
            reason=REASON_BASE_BRANCH_RED,
        )
        res_blocked = CompleteResult.success_result(
            issue_number=997,
            result=RESULT_BLOCKED,
            outcome_record=valid_blocked_rec,
        )
        assert res_blocked.outcome_record == valid_blocked_rec
        parsed = parse_from_comments([{"body": valid_blocked_rec.render()}])
        assert parsed == valid_blocked_rec

        # Valid non-blocked outcome_record with None or known reason accepted
        valid_done_none = OutcomeRecord(
            result=RESULT_DONE, issue=997, pr=1001, reason=None
        )
        res_done_none = CompleteResult.success_result(
            issue_number=997,
            result=RESULT_DONE,
            pr=1001,
            outcome_record=valid_done_none,
        )
        assert res_done_none.outcome_record == valid_done_none
        assert (
            parse_from_comments([{"body": valid_done_none.render()}]) == valid_done_none
        )

        valid_not_needed = OutcomeRecord(
            result=RESULT_NOT_NEEDED,
            issue=997,
            reason=REASON_BASE_BRANCH_RED,
        )
        res_not_needed = CompleteResult.success_result(
            issue_number=997,
            result=RESULT_NOT_NEEDED,
            outcome_record=valid_not_needed,
        )
        assert res_not_needed.outcome_record == valid_not_needed
        assert (
            parse_from_comments([{"body": valid_not_needed.render()}])
            == valid_not_needed
        )

    def test_failure_result_aligns_issue_number(self):
        """Codex finding: Keep failure diagnostics aligned with the result issue."""
        failure_issue_2 = CompleteFailure(
            reason=CompleteFailureReason.INVALID_REQUEST,
            message="bad request",
            issue_number=2,
        )

        # Mismatched issue_number rejected in failure_result
        with pytest.raises(
            ValueError,
            match=r"failure\.issue_number \(2\) does not match CompleteResult\.issue_number \(1\)",
        ):
            CompleteResult.failure_result(
                issue_number=1,
                result=RESULT_DONE,
                stage=CompleteStage.PREFLIGHT_VALIDATING,
                failure=failure_issue_2,
            )

        # Mismatched issue_number rejected in constructor
        with pytest.raises(
            ValueError,
            match=r"failure\.issue_number \(2\) does not match CompleteResult\.issue_number \(1\)",
        ):
            CompleteResult(
                success=False,
                issue_number=1,
                result=RESULT_DONE,
                stage=CompleteStage.PREFLIGHT_VALIDATING,
                failure=failure_issue_2,
                handed_off_to_gc=False,
            )

        # Matching issue_number accepted
        failure_issue_1 = CompleteFailure(
            reason=CompleteFailureReason.INVALID_REQUEST,
            message="bad request",
            issue_number=1,
        )
        res_matched = CompleteResult.failure_result(
            issue_number=1,
            result=RESULT_DONE,
            stage=CompleteStage.PREFLIGHT_VALIDATING,
            failure=failure_issue_1,
        )
        assert res_matched.failure.issue_number == 1

        # None issue_number accepted
        failure_issue_none = CompleteFailure(
            reason=CompleteFailureReason.INVALID_REQUEST,
            message="bad request",
            issue_number=None,
        )
        res_none = CompleteResult.failure_result(
            issue_number=1,
            result=RESULT_DONE,
            stage=CompleteStage.PREFLIGHT_VALIDATING,
            failure=failure_issue_none,
        )
        assert res_none.failure.issue_number is None


class TestCompleteFailureAndExitCodes:
    """Test failure reasons and mapping to exit codes (#997)."""

    def test_failure_exit_code_derivation(self):
        failure = CompleteFailure(
            reason=CompleteFailureReason.CLAIM_NOT_FOUND,
            message="No active claim found for issue #997",
            issue_number=997,
        )
        assert failure.exit_code == CompleteExitCode.CLAIM_NOT_FOUND
        assert failure.exit_code == 41

    def test_all_failure_reasons_mapped(self):
        for reason in CompleteFailureReason:
            exit_code = failure_reason_to_exit_code(reason)
            assert isinstance(exit_code, CompleteExitCode)

    def test_unmapped_failure_reason_raises_key_error(self):
        with pytest.raises(KeyError, match="Unmapped complete failure reason"):
            failure_reason_to_exit_code("unknown-reason")  # type: ignore

    def test_complete_result_failure_representation(self):
        failure = CompleteFailure(
            reason=CompleteFailureReason.OWNER_TOKEN_MISMATCH,
            message="Caller owner token does not match active claim",
            issue_number=997,
        )
        res = CompleteResult.failure_result(
            issue_number=997,
            result=RESULT_DONE,
            stage=CompleteStage.PREFLIGHT_VALIDATING,
            failure=failure,
        )
        assert res.success is False
        assert res.handed_off_to_gc is False
        assert res.failure == failure

    def test_new_failure_codes_are_additive_and_completion_id_survives_result(self):
        failure = CompleteFailure(
            reason=CompleteFailureReason.LABEL_CONFLICT,
            message="A protected status label prevents completion.",
            issue_number=997,
        )
        res = CompleteResult.failure_result(
            issue_number=997,
            result=RESULT_DONE,
            stage=CompleteStage.OUTCOME_POSTED,
            failure=failure,
            completion_id="completion-997",
        )

        assert failure.exit_code == 55
        assert CompleteExitCode.FORGE_POST_FAILED == 51
        assert res.completion_id == "completion-997"


# Persisted completion-stage values, spelled out independently of the Enum so a
# rename or reorder cannot slip through a self-derived comparison (#1346).
_PERSISTED_COMPLETE_STAGES = (
    ("INITIALIZING", "initializing"),
    ("PREFLIGHT_VALIDATING", "preflight_validating"),
    ("EVIDENCE_VERIFYING", "evidence_verifying"),
    ("JOURNALING", "journaling"),
    ("POSTING", "posting"),
    ("HANDED_OFF_TO_GC", "handed_off_to_gc"),
    ("RESERVED", "reserved"),
    ("OUTCOME_POSTED", "outcome_posted"),
    ("LABEL_CONFIRMED", "label_confirmed"),
    ("HANDED_OFF", "handed_off"),
)


def test_complete_stage_is_the_shared_ownership_contract() -> None:
    import orchestune.complete as complete_package
    from orchestune import ownership_contracts
    from orchestune.complete import contracts

    assert contracts.CompleteStage is ownership_contracts.CompleteStage
    assert complete_package.CompleteStage is ownership_contracts.CompleteStage


def test_complete_stage_keeps_persisted_names_values_and_order() -> None:
    assert [(s.name, s.value) for s in CompleteStage] == list(
        _PERSISTED_COMPLETE_STAGES
    )
    assert all(isinstance(stage, str) for stage in CompleteStage)
    assert str(CompleteStage.HANDED_OFF) == "CompleteStage.HANDED_OFF"
    assert repr(CompleteStage.HANDED_OFF) == "<CompleteStage.HANDED_OFF: 'handed_off'>"
    assert CompleteStage("handed_off") is CompleteStage.HANDED_OFF
    with pytest.raises(ValueError):
        CompleteStage("handed-off")


def test_stage_transitions_are_shared_with_the_ledger_contract() -> None:
    from orchestune import ownership_contracts

    assert ownership_contracts.can_transition is can_transition
    assert can_transition(CompleteStage.JOURNALING, CompleteStage.RESERVED)
    assert not can_transition(CompleteStage.RESERVED, CompleteStage.HANDED_OFF)


class TestPostLimitFollowupContracts:
    def test_done_payload_and_fingerprint_include_post_limit_followup(self, tmp_path):
        reply = tmp_path / "review-reply.md"
        req_plain = CompleteRequest.done(
            2252,
            2260,
            reviewer="codex",
            review_reply=reply,
        )
        req_followup = CompleteRequest.done(
            2252,
            2260,
            evidence=CompletionEvidence(
                reviewer="codex",
                review_reply=reply,
                post_limit_followup=2253,
            ),
        )
        assert isinstance(req_followup.payload, DonePayload)
        assert req_followup.payload.post_limit_followup == 2253
        assert req_plain.request_fingerprint != req_followup.request_fingerprint

    @pytest.mark.parametrize("bad", [0, -5, True, "2253"])
    def test_invalid_post_limit_followup_rejected(self, bad):
        with pytest.raises(ValueError, match="post_limit_followup"):
            DonePayload(pr=2260, post_limit_followup=bad)

    def test_post_limit_followup_forbidden_with_skip_local_or_blocked(self, tmp_path):
        with pytest.raises(ValueError, match="--reviewer skip"):
            DonePayload(pr=2260, reviewer="skip", post_limit_followup=2253)
        with pytest.raises(ValueError, match="--local-review-evidence"):
            DonePayload(
                pr=2260,
                reviewer="codex",
                local_review_evidence=tmp_path / "local.json",
                post_limit_followup=2253,
            )
        with pytest.raises(
            ValueError, match="post_limit_followup is only valid for done"
        ):
            CompleteRequest.blocked(
                2252,
                "review-round-limit",
                evidence=CompletionEvidence(post_limit_followup=2253),
            )
