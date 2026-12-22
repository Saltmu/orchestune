"""One locked, resumable publication transaction for a fixed completion payload."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from orchestune.complete.contracts import (
    CompleteFailureReason,
    CompleteRequest,
    CompleteResult,
    CompleteStage,
    DownstreamPolicyRecord,
)
from orchestune.complete.journal import (
    CompletionJournalError,
    CompletionJournalRecord,
    CompletionReplayReceipt,
    _save_or_raise,
    apply_completion_record,
)
from orchestune.complete.not_needed_review_guard import (
    ensure_review_pending,
    review_requirement,
)
from orchestune.complete.posting import PostingRequest, post_issue_outcome
from orchestune.complete.replay import result_from_record
from orchestune.complete.status_labels import transition_completion_status_label
from orchestune.forge import ForgeError
from orchestune.infra.process_utils import assert_run_state_lock_held
from orchestune.labels import StatusLabel
from orchestune.ledger.completion_records import CompletionReservation
from orchestune.ledger.run_state import load_run_state_readonly
from orchestune.ledger.status_labels import PRIMARY_STATUS_LABELS
from orchestune.outcome_record import parse_from_comments


@dataclass(frozen=True)
class PublicationContext:
    request: CompleteRequest
    state_path: Path
    worktree: Path | None
    forge: Any
    active: Any | None = None


def _save(
    context: PublicationContext,
    record: CompletionJournalRecord,
    *,
    handoff: bool = False,
) -> None:
    state = load_run_state_readonly(context.state_path)
    state.completion_journal[record.journal_key] = record
    active = state.active_worktrees.get(str(record.issue_number))
    if active is not None:
        if active.claim.claim_id != record.generation_id:
            raise CompletionJournalError(
                CompleteFailureReason.GENERATION_MISMATCH,
                "Claim changed during publication",
            )
        state.active_worktrees[str(record.issue_number)] = apply_completion_record(
            active, record, handoff=handoff
        )
    if handoff:
        state.completion_replay_receipts[record.receipt_key] = CompletionReplayReceipt(
            record
        )
    _save_or_raise(state, context.state_path)


def generation_matches(
    context: PublicationContext, record: CompletionJournalRecord
) -> bool:
    state = load_run_state_readonly(context.state_path)
    reservation = state.completion_reservations.get(record.reservation_key)
    if (
        not isinstance(reservation, CompletionReservation)
        or reservation.generation_id != record.generation_id
        or reservation.completion_id != record.completion_id
    ):
        return False
    active = state.active_worktrees.get(str(record.issue_number))
    if context.active is not None:
        return (
            active is not None
            and active.claim.repository_id == record.repository_id
            and active.claim.claim_id == record.generation_id
            and active.claim.owner_token_digest == record.owner_token_digest
        )
    return active is None


def _confirm_labels(
    context: PublicationContext, record: CompletionJournalRecord
) -> CompletionJournalRecord:
    labels = transition_completion_status_label(
        context.forge,
        record.issue_number,
        record.target_label,
        generation_matches=lambda: generation_matches(context, record),
    )
    if not labels.confirmed:
        raise CompletionJournalError(
            labels.failure_reason or CompleteFailureReason.LABEL_STATE_UNKNOWN,
            f"Label transition failed: {labels.status.value}",
        )
    evidence = {
        "status": labels.status.value,
        "target_label": labels.target_label,
        "observed_labels": list(labels.observed_labels),
    }
    record = replace(
        record, stage=CompleteStage.LABEL_CONFIRMED, label_evidence=evidence
    )
    _save(context, record)
    return record


def _publication_labels(context: PublicationContext, issue: int) -> tuple[str, ...]:
    try:
        return tuple(context.forge.get_issue_labels(issue))
    except (ForgeError, OSError, subprocess.CalledProcessError) as error:
        raise CompletionJournalError(
            CompleteFailureReason.LABEL_STATE_UNKNOWN,
            "Issue labels are unavailable before publication",
        ) from error


def _ensure_review_hold(
    context: PublicationContext, record: CompletionJournalRecord, outcome: Any
) -> None:
    if record.result == "not-needed":
        requirement = review_requirement(record.downstream_policy_records)
        if (
            outcome.not_needed_review is not None
            and outcome.not_needed_review != requirement
        ):
            raise CompletionJournalError(
                CompleteFailureReason.INVALID_COMPLETION_STATE,
                "Fixed review requirement does not match reserved policy",
            )
        if (
            requirement.requirement == "required"
            and record.stage is not CompleteStage.HANDED_OFF
        ):
            try:
                ensure_review_pending(context.forge, record.issue_number)
            except (ForgeError, OSError, subprocess.CalledProcessError) as error:
                raise CompletionJournalError(
                    CompleteFailureReason.LABEL_STATE_UNKNOWN,
                    "Review hold is unavailable before publication",
                ) from error


def publish_reserved_completion_locked(
    context: PublicationContext, record: CompletionJournalRecord
) -> CompleteResult:
    """Publish under an already-held common lock; saved fixed bodies survive retries."""
    assert_run_state_lock_held(context.state_path.with_suffix(".lock"))
    if not generation_matches(context, record):
        raise CompletionJournalError(
            CompleteFailureReason.GENERATION_MISMATCH,
            "Completion generation no longer matches",
        )
    outcome = parse_from_comments([{"body": record.outcome_payload["body"]}])
    if outcome is None:
        raise CompletionJournalError(
            CompleteFailureReason.INVALID_COMPLETION_STATE, "Fixed outcome is malformed"
        )
    _ensure_review_hold(context, record, outcome)
    if record.stage is CompleteStage.RESERVED:
        labels = _publication_labels(context, record.issue_number)
        allowed = {
            *PRIMARY_STATUS_LABELS,
            record.target_label,
            StatusLabel.FORCE_SERIAL,
        }
        if any(
            label.startswith("status:") and label not in allowed for label in labels
        ):
            raise CompletionJournalError(
                CompleteFailureReason.LABEL_CONFLICT,
                "Protected status prevents outcome publication",
            )
        posted = post_issue_outcome(
            PostingRequest(record.issue_number, outcome), forge=context.forge
        )
        record = record.advance(
            CompleteStage.OUTCOME_POSTED,
            posting_evidence={
                "comment_id": posted.comment_id,
                "comment_url": posted.comment_url,
            },
        )
        _save(context, record)
    if record.stage in {CompleteStage.OUTCOME_POSTED, CompleteStage.LABEL_CONFIRMED}:
        record = _confirm_labels(context, record)
    if record.stage is CompleteStage.LABEL_CONFIRMED:
        record = record.advance(CompleteStage.HANDED_OFF)
        _save(context, record, handoff=True)
    return result_from_record(record, context.request)


def update_downstream_policy_locked(
    state_path: Path, record: CompletionJournalRecord, policy: DownstreamPolicyRecord
) -> CompletionJournalRecord:
    """Insert/update durable downstream context without dropping immutable replay data."""
    assert_run_state_lock_held(state_path.with_suffix(".lock"))
    state = load_run_state_readonly(state_path)
    current = state.completion_journal[record.journal_key]
    if not isinstance(current, CompletionJournalRecord):
        raise CompletionJournalError(
            CompleteFailureReason.INVALID_COMPLETION_STATE,
            "Completion journal value is invalid",
        )
    policies = {p.policy_kind: p for p in current.downstream_policy_records}
    policies[policy.policy_kind] = policy
    updated = replace(current, downstream_policy_records=tuple(policies.values()))
    state.completion_journal[updated.journal_key] = updated
    if updated.receipt_key in state.completion_replay_receipts:
        state.completion_replay_receipts[updated.receipt_key] = CompletionReplayReceipt(
            updated
        )
    _save_or_raise(state, state_path)
    return updated


def validate_publication_write_set(write_set: object) -> tuple[bool, str | None]:
    """Fail-closed gate ensuring unknown write sets are never published as empty."""
    from orchestune.read_dependencies.git import (
        WriteCollectionResult,
        WriteCollectionStatus,
    )

    if not isinstance(write_set, WriteCollectionResult):
        return False, "invalid_write_set"
    if (
        write_set.status is not WriteCollectionStatus.COMPLETE
        or write_set.entries is None
    ):
        reason = (
            write_set.failure_reason.value
            if write_set.failure_reason is not None
            else "write_set_incomplete"
        )
        return False, reason
    return True, None
