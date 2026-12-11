from __future__ import annotations

from dataclasses import FrozenInstanceError
from typing import cast

import pytest

from orchestune.dag.models import FootprintConflict
from orchestune.dispatch.cycle.events import (
    AbandonedExternalExecutionHeldCompletion,
    AbandonmentPersistenceFailureCompletion,
    ActiveReservationHold,
    AlreadyForcedSerialDeviation,
    ChangesRequestedEscalationCompletion,
    CompletingExcludedCompletion,
    ConfirmedExternalExecutionHeldCompletion,
    DeviationConflict,
    DeviationEvent,
    DirtyWorktreeEscalatedCompletion,
    EarlyDeathRequeuedCompletion,
    ExternalExecutionHeldCompletion,
    ForcedSerialDeviation,
    ForgeFailureCompletion,
    HandoffCollectionCompletion,
    HandoffPreviewCompletion,
    InteractiveClaimInspectionRequired,
    InteractiveExcludedCompletion,
    PolicyHoldCompletion,
    PolicyProgressCompletion,
    PolicyUnavailableCompletion,
    PriorMergeEvidenceCompletion,
    PromotionEvent,
    ReclaimedCompletion,
    RecomputedDeviation,
    ReviewTimeoutRequeuedCompletion,
    StaleEntryDiscardedCompletion,
    TaskWorktreeCompletion,
    TokenHoldCompletion,
    UnclaimedReservationHold,
    UnknownSubtaskDeviation,
    UsageLimitCompletion,
    WorktreeCompletion,
    WorktreeCompletionHold,
    freeze_json,
)
from orchestune.models import Usage


def test_deviation_serializers_preserve_schema_and_key_order() -> None:
    cases = [
        (
            AlreadyForcedSerialDeviation(issue_number=1, deviated_files=("a.py",)),
            {
                "issue_number": 1,
                "deviated_files": ["a.py"],
                "action": "already_forced_serial",
            },
        ),
        (
            UnknownSubtaskDeviation(issue_number=2, deviated_files=()),
            {
                "issue_number": 2,
                "deviated_files": [],
                "action": "skipped_unknown_subtask",
            },
        ),
        (
            ForcedSerialDeviation(
                issue_number=3, deviated_files=("b.py",), recompute_count=4
            ),
            {
                "issue_number": 3,
                "deviated_files": ["b.py"],
                "action": "forced_serial",
                "recompute_count": 4,
            },
        ),
        (
            RecomputedDeviation(issue_number=4, deviated_files=(), conflicts=()),
            {
                "issue_number": 4,
                "deviated_files": [],
                "action": "recomputed",
                "conflicts": [],
            },
        ),
    ]

    for event, expected in cases:
        actual = cast(DeviationEvent, event).to_dict()
        assert actual == expected
        assert list(actual) == list(expected)


def test_deviation_conflict_is_a_detached_immutable_snapshot() -> None:
    resources = ["file:a.py"]
    source = FootprintConflict(
        subtask_id="a",
        other_subtask_id="b",
        similarity=0.5,
        blocked_subtask_id="b",
        resources=resources,  # type: ignore[arg-type]
    )
    conflict = DeviationConflict.from_conflict(source)
    resources.append("file:b.py")

    assert conflict.to_dict() == {
        "subtask_id": "a",
        "other_subtask_id": "b",
        "similarity": 0.5,
        "blocked_subtask_id": "b",
        "reason": "similarity",
        "resources": ("file:a.py",),
    }
    with pytest.raises(FrozenInstanceError):
        conflict.blocked_subtask_id = "changed"  # type: ignore[misc]


def test_deviation_and_promotion_events_are_frozen_and_rebuild_output() -> None:
    event = RecomputedDeviation(
        issue_number=5,
        deviated_files=("c.py",),
        conflicts=(
            DeviationConflict(
                subtask_id="a",
                other_subtask_id="b",
                similarity=1.0,
                blocked_subtask_id="b",
            ),
        ),
    )
    first = event.to_dict()
    cast(list[str], first["deviated_files"]).append("mutated.py")
    cast(list[object], first["conflicts"]).clear()
    assert event.to_dict()["deviated_files"] == ["c.py"]
    assert len(cast(list[object], event.to_dict()["conflicts"])) == 1

    promotion = PromotionEvent(issue_number=6, subtask_id="task-z")
    assert promotion.to_dict() == {"issue_number": 6, "subtask_id": "task-z"}
    assert list(promotion.to_dict()) == ["issue_number", "subtask_id"]
    with pytest.raises(FrozenInstanceError):
        promotion.issue_number = 7  # type: ignore[misc]


def test_completion_variants_keep_their_distinct_key_order_and_null_contracts() -> None:
    cases = [
        (
            WorktreeCompletion(
                issue_number=1,
                worktree_path="w",
                action="completed",
                usage=Usage(1, 2, 3),
                subtask_id="task-a",
                commit_sha="abc",
            ),
            (
                "issue_number",
                "worktree_path",
                "action",
                "usage",
                "subtask_id",
                "commit_sha",
            ),
        ),
        (
            WorktreeCompletion(
                issue_number=2, worktree_path="w", action="completed_no_commits"
            ),
            ("issue_number", "worktree_path", "action", "commit_sha"),
        ),
        (
            EarlyDeathRequeuedCompletion(
                issue_number=3, worktree_path="w", early_death_retry_at=4.5
            ),
            (
                "issue_number",
                "worktree_path",
                "action",
                "commit_sha",
                "early_death_retry_at",
            ),
        ),
        (
            ReviewTimeoutRequeuedCompletion(
                issue_number=4, worktree_path="w", review_timeout_retry_at=5.5
            ),
            (
                "issue_number",
                "worktree_path",
                "action",
                "commit_sha",
                "review_timeout_retry_at",
            ),
        ),
        (
            WorktreeCompletionHold(
                issue_number=5,
                worktree_path="w",
                action="completion_skipped_forge_error",
                error="",
            ),
            ("issue_number", "worktree_path", "action", "error"),
        ),
        (
            TaskWorktreeCompletion(
                issue_number=6,
                subtask_id="task-a",
                worktree_path="w",
                action="not_needed",
            ),
            ("issue_number", "subtask_id", "worktree_path", "action"),
        ),
        (
            DirtyWorktreeEscalatedCompletion(issue_number=7, worktree_path="w"),
            ("issue_number", "worktree_path", "action"),
        ),
        (
            ActiveReservationHold(issue_number=8, worktree_path="w"),
            ("issue_number", "worktree_path", "action"),
        ),
        (
            UnclaimedReservationHold(
                issue_number=9,
                completion_id="c",
                generation_id="g",
                reason="pending",
                downstream_policy_records=freeze_json([{"id": "p", "items": [1]}]),  # type: ignore[arg-type]
            ),
            (
                "issue_number",
                "completion_id",
                "generation_id",
                "action",
                "reason",
                "downstream_policy_records",
            ),
        ),
        (
            ExternalExecutionHeldCompletion(
                issue_number=10,
                subtask_id="task-a",
                reason="timeout",
                claim_id=None,
                launch_attempt_id=None,
                external_id=None,
                runtime_state="unknown",
            ),
            (
                "issue_number",
                "subtask_id",
                "action",
                "reason",
                "claim_id",
                "launch_attempt_id",
                "external_id",
                "runtime_state",
            ),
        ),
        (
            ConfirmedExternalExecutionHeldCompletion(
                issue_number=11,
                worktree_path="w",
                subtask_id="task-a",
                reason="stale",
                claim_id="c",
                launch_attempt_id="l",
                external_id="x",
                runtime_state="running",
            ),
            (
                "issue_number",
                "worktree_path",
                "action",
                "subtask_id",
                "reason",
                "claim_id",
                "launch_attempt_id",
                "external_id",
                "runtime_state",
            ),
        ),
        (
            AbandonedExternalExecutionHeldCompletion(
                issue_number=12, subtask_id="task-a", worktree_path="w"
            ),
            ("issue_number", "subtask_id", "worktree_path", "action"),
        ),
        (
            ForgeFailureCompletion(issue_number=13, worktree_path="w"),
            ("issue_number", "worktree_path", "action"),
        ),
        (
            HandoffPreviewCompletion(issue_number=14, worktree_path="w"),
            ("issue_number", "worktree_path", "action"),
        ),
        (
            HandoffCollectionCompletion(
                issue_number=15,
                worktree_path="w",
                action="completion_handoff_released",
                reason="approved",
            ),
            ("issue_number", "worktree_path", "action", "reason"),
        ),
        (
            PolicyProgressCompletion(
                issue_number=16,
                completion_id="c",
                generation_id="g",
                action="completion_policy_pending",
                reason="preview",
            ),
            ("issue_number", "completion_id", "generation_id", "action", "reason"),
        ),
        (
            PolicyHoldCompletion(issue_number=17, completion_id="c", reason="invalid"),
            ("issue_number", "completion_id", "action", "reason"),
        ),
        (
            PolicyUnavailableCompletion(issue_number=18),
            ("issue_number", "action", "reason"),
        ),
        (
            TokenHoldCompletion(issue_number=19, reason="OSError"),
            ("issue_number", "action", "reason"),
        ),
        (
            InteractiveExcludedCompletion(
                issue_number=20,
                subtask_id="task-a",
                reason="owner_kind",
                owner_kind="interactive",
            ),
            ("issue_number", "subtask_id", "action", "reason", "owner_kind"),
        ),
        (
            CompletingExcludedCompletion(
                issue_number=21,
                subtask_id="task-a",
                reason="completing",
                owner_kind="dispatch",
                completion_id="c",
                completion_stage="publishing",
            ),
            (
                "issue_number",
                "subtask_id",
                "action",
                "reason",
                "owner_kind",
                "completion_id",
                "completion_stage",
            ),
        ),
        (
            ReclaimedCompletion(
                issue_number=22,
                subtask_id="task-a",
                action="gc_reclaimed",
                reason="stale",
                reclaim_count=2,
            ),
            ("issue_number", "subtask_id", "action", "reason", "reclaim_count"),
        ),
        (
            StaleEntryDiscardedCompletion(
                issue_number=23, subtask_id="task-a", reason="missing"
            ),
            ("issue_number", "subtask_id", "action", "reason"),
        ),
        (
            AbandonmentPersistenceFailureCompletion(
                issue_number=24, subtask_id="task-a", worktree_path="w"
            ),
            ("issue_number", "subtask_id", "worktree_path", "action"),
        ),
        (
            ChangesRequestedEscalationCompletion(issue_number=25, subtask_id="task-a"),
            ("issue_number", "subtask_id", "action"),
        ),
        (
            PriorMergeEvidenceCompletion(
                issue_number=26,
                action="indeterminate",
                pr_number=None,
                base_ref="main",
                merged_at=None,
                reason="forge_error",
            ),
            ("issue_number", "action", "pr_number", "base_ref", "merged_at", "reason"),
        ),
        (
            UsageLimitCompletion(
                issue_number=12,
                action="usage_limit_requeued",
                target="claude-cli",
                reset_known=True,
                reset_at=100.0,
                timezone="Asia/Tokyo",
                retry_at=130.0,
                retries_remaining=1,
                subtask_id="task-a",
            ),
            (
                "issue_number",
                "subtask_id",
                "action",
                "target",
                "reset_known",
                "reset_at",
                "timezone",
                "retry_at",
                "retries_remaining",
            ),
        ),
        (
            UsageLimitCompletion(
                issue_number=13,
                action="usage_limit_held",
                target="claude-cli",
                reset_known=False,
                retries_remaining=0,
                reason="ledger_save_failed",
            ),
            (
                "issue_number",
                "action",
                "target",
                "reset_known",
                "retries_remaining",
                "reason",
            ),
        ),
        (
            InteractiveClaimInspectionRequired(
                issue_number=28,
                claim_id="claim-28",
                branch="b",
                worktree="w",
                pid=None,
                process_state="unknown",
                reason="r",
                recovery_command="c",
            ),
            (
                "issue_number",
                "claim_id",
                "branch",
                "worktree",
                "pid",
                "process_state",
                "reason",
                "recovery_command",
                "action",
            ),
        ),
    ]

    for event, expected_keys in cases:
        actual = event.to_dict()
        assert tuple(actual) == expected_keys

    assert cases[0][0].to_dict()["usage"] == {
        "input_tokens": 1,
        "output_tokens": 2,
        "total_tokens": 3,
        "model": None,
        "cost_usd": None,
    }
    assert cases[1][0].to_dict()["commit_sha"] is None
    assert cases[9][0].to_dict()["external_id"] is None


def test_unclaimed_reservation_snapshot_is_detached_and_output_is_fresh() -> None:
    source = [{"stage": "review", "labels": ["queued"]}]
    event = UnclaimedReservationHold(
        issue_number=27,
        completion_id="c",
        generation_id="g",
        reason="pending",
        downstream_policy_records=freeze_json(source),  # type: ignore[arg-type]
    )
    source[0]["labels"] = ["queued", "changed"]
    first = event.to_dict()
    cast(list[dict[str, object]], first["downstream_policy_records"])[0]["labels"] = [
        "mutated"
    ]
    assert event.to_dict()["downstream_policy_records"] == [
        {"stage": "review", "labels": ["queued"]}
    ]


def test_build_event_log_entry_includes_parent_issue_and_reason_codes() -> None:
    from orchestune.dispatch.cycle.report import CycleReport, build_event_log_entry

    report = CycleReport(
        selected=[],
        quota_slots_available=1,
        lock_changes={"to_lock": [], "to_unlock": []},
        deviation_events=[],
        completion_events=[
            WorktreeCompletion(
                issue_number=101,
                worktree_path="/tmp/wt-101",
                action="completed_no_commits",
            ),
            WorktreeCompletion(
                issue_number=102,
                worktree_path="/tmp/wt-102",
                action="escalated_review_timeout",
            ),
            WorktreeCompletion(
                issue_number=103,
                worktree_path="/tmp/wt-103",
                action="completed",
            ),
            ChangesRequestedEscalationCompletion(
                issue_number=104,
                subtask_id="sub-104",
            ),
        ],
        promotion_events=[],
        applied=True,
        parent_issue=2363,
        integrator_retries=[
            {"reason_code": "cas_conflict", "raw_reason": "cas_mismatch"},
            {"reason_code": "ci_timeout", "raw_reason": "ci_timed_out"},
        ],
    )

    entry = build_event_log_entry(report, 1700000000.0)
    assert entry["parent_issue"] == 2363
    assert entry["blocked_escalations"] == [
        {
            "issue_number": 101,
            "action": "completed_no_commits",
            "reason_code": "empty_commits",
        },
        {
            "issue_number": 102,
            "action": "escalated_review_timeout",
            "reason_code": "review_timeout",
        },
        {
            "issue_number": 104,
            "action": "escalated_due_to_changes_requested",
            "reason_code": "dependency_changes_requested",
        },
    ]
    assert entry["integrator_retries"] == [
        {"reason_code": "cas_conflict", "raw_reason": "cas_mismatch"},
        {"reason_code": "ci_timeout", "raw_reason": "ci_timed_out"},
    ]


def test_build_event_log_entry_defaults_legacy_telemetry_fields() -> None:
    from orchestune.dispatch.cycle.report import CycleReport, build_event_log_entry

    report = CycleReport(
        selected=[],
        quota_slots_available=0,
        lock_changes={"to_lock": [], "to_unlock": []},
        deviation_events=[],
        completion_events=[],
        promotion_events=[],
        applied=True,
    )
    entry = build_event_log_entry(report, 1700000000.0)
    assert entry["parent_issue"] is None
    assert entry["blocked_escalations"] == []
    assert entry["integrator_retries"] == []


def test_extract_integrator_retries_normalizes_reason_codes() -> None:
    from orchestune.dispatch.dispatcher import extract_integrator_retries

    integrator_report = {
        "execution_failures": [
            {"reason": "cas_conflict", "stage": "merge"},
            {"reason": "ci_timed_out"},
            {"reason": "branch_diverged"},
        ],
        "child_review_gate_failures": [
            {"reason": "changes_requested", "pr_number": 99},
        ],
    }
    assert extract_integrator_retries(integrator_report) == [
        {"reason_code": "cas_conflict", "raw_reason": "cas_conflict"},
        {"reason_code": "ci_timeout", "raw_reason": "ci_timed_out"},
        {"reason_code": "branch_diverged", "raw_reason": "branch_diverged"},
        {"reason_code": "review_unconverged", "raw_reason": "changes_requested"},
    ]
    assert extract_integrator_retries(None) == []


def test_extract_integrator_retries_reads_execution_failure_cause() -> None:
    from orchestune.dispatch.dispatcher import extract_integrator_retries
    from orchestune.integrator.execution import ExecutionFailure
    from orchestune.integrator.timeout_policy import ExecutionFailureCause

    failure = ExecutionFailure(
        cause=ExecutionFailureCause.CI_TIMEOUT,
        stage="ci",
        parent_issue_number=2363,
        issue_number=101,
    )
    assert extract_integrator_retries({"execution_failures": [failure.to_dict()]}) == [
        {"reason_code": "ci_timeout", "raw_reason": "ci_timeout"}
    ]


def test_build_event_log_entry_distinguishes_reclaim_limit_escalations() -> None:
    from orchestune.dispatch.cycle.events import (
        DirtyWorktreeEscalatedCompletion,
        ReclaimedCompletion,
    )
    from orchestune.dispatch.cycle.report import CycleReport, build_event_log_entry

    report = CycleReport(
        selected=[],
        quota_slots_available=0,
        lock_changes={"to_lock": [], "to_unlock": []},
        deviation_events=[],
        completion_events=[
            DirtyWorktreeEscalatedCompletion(issue_number=101, worktree_path="/tmp/wt"),
            ReclaimedCompletion(
                issue_number=102,
                subtask_id="sub-102",
                reason="reclaim_limit",
                reclaim_count=3,
                action="escalated_reclaim_limit_exceeded",
            ),
        ],
        promotion_events=[],
        applied=True,
    )
    entry = build_event_log_entry(report, 1700000000.0)
    assert entry["blocked_escalations"] == [
        {
            "issue_number": 101,
            "action": "escalated_reclaim_limit_exceeded",
            "reason_code": "dirty_worktree",
        },
        {
            "issue_number": 102,
            "action": "escalated_reclaim_limit_exceeded",
            "reason_code": "reclaim_limit_exceeded",
        },
    ]
