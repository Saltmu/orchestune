"""Tests for dispatch cycle report completeness and reconciliation (#2671)."""

from __future__ import annotations

from types import SimpleNamespace

from orchestune.consistency.invariants.status import PRIMARY_STATUS_MISSING
from orchestune.decision_explanation import build_raw_output_ref
from orchestune.dispatch.cycle.events import (
    EarlyDeathRequeuedCompletion,
    ExternalExecutionHeldCompletion,
    InteractiveClosedTargetReleased,
    ReviewTimeoutRequeuedCompletion,
    StatusInitializationEvent,
    WorktreeCompletion,
)
from orchestune.dispatch.cycle.report import (
    CycleReport,
    build_cycle_explanations,
    build_event_log_entry,
)
from orchestune.dispatch.reporting.report import (
    _format_cycle_report_summary,
    _report_to_dict,
)
from orchestune.dispatch.reporting.summary import SkipRecord
from orchestune.models import IssueRecord


def _empty_report(**overrides: object) -> CycleReport:
    defaults: dict[str, object] = {
        "selected": [],
        "quota_slots_available": 1,
        "lock_changes": {"to_lock": [], "to_unlock": []},
        "deviation_events": [],
        "completion_events": [],
        "promotion_events": [],
        "applied": False,
    }
    defaults.update(overrides)
    return CycleReport(**defaults)  # type: ignore[arg-type]


def test_label_less_subissue_is_reported_as_excluded_with_missing_label() -> None:
    child_unlabeled = IssueRecord(
        number=2662,
        title="Unlabeled child",
        body="body",
        labels=("type:bug",),
        created_at="2026-12-30T00:00:00Z",
        state="OPEN",
    )
    child_waiting = IssueRecord(
        number=2663,
        title="Waiting child",
        body="body",
        labels=("status:queued",),
        created_at="2026-12-30T00:00:00Z",
        state="OPEN",
    )
    report = _empty_report(
        discovered_children=(child_unlabeled, child_waiting),
        skips=[
            SkipRecord(
                issue_number=2663,
                subtask_id="sub-2663",
                reason="dependency",
                detail="waiting on #2661",
            )
        ],
    )
    exps, recon = build_cycle_explanations(report, observed_at="2026-12-31T10:00:00Z")
    assert recon.degraded is False
    assert recon.input_count == 2
    assert recon.output_count == 2

    by_subject = {exp.subject: exp for exp in exps}
    assert by_subject["issue:2662"].outcome.value == "excluded"
    assert by_subject["issue:2662"].reason_code == PRIMARY_STATUS_MISSING
    assert "missing primary status label" in by_subject["issue:2662"].detail
    assert by_subject["issue:2663"].outcome.value == "waiting"
    assert by_subject["issue:2663"].reason_code == "dependency"

    payload = _report_to_dict(report)
    assert payload["reconciliation"]["input_count"] == 2
    assert payload["reconciliation"]["output_count"] == 2
    assert payload["degraded"] is False
    assert len(payload["decision_explanations"]) == 2

    summary = "\n".join(_format_cycle_report_summary(report))
    assert "issue:2662" in summary
    assert PRIMARY_STATUS_MISSING in summary
    assert "照合結果: input=2 / output=2" in summary
    assert "待機集約" in summary

    event = build_event_log_entry(report, now=123.0)
    assert event["degraded"] is False
    assert event["reconciliation"]["input_count"] == 2  # type: ignore[index]


def test_planned_status_initialization_stays_excluded_with_missing_label() -> None:
    child = IssueRecord(
        number=2664,
        title="Needs init",
        body="body",
        labels=(),
        created_at="2026-12-30T00:00:00Z",
        state="OPEN",
    )
    report = _empty_report(
        discovered_children=(child,),
        status_initializations=[
            StatusInitializationEvent(
                issue_number=2664,
                target_label="status:queued",
                result="planned",
                reason="no dependencies",
            )
        ],
    )
    exps, recon = build_cycle_explanations(report)
    assert recon.degraded is False
    assert len(exps) == 1
    assert exps[0].outcome.value == "excluded"
    assert exps[0].reason_code == PRIMARY_STATUS_MISSING
    assert "status:queued" in exps[0].detail


def test_summary_includes_raw_output_reference_pointer() -> None:
    ref = build_raw_output_ref(
        "raw-cycle-json",
        path="reports/parent-1/cycle-1/result.json",
        report_id="cycle-1",
    )
    report = _empty_report(raw_output_ref=ref)
    summary = "\n".join(_format_cycle_report_summary(report))
    assert "raw_output: id=cycle-1" in summary
    assert "path=reports/parent-1/cycle-1/result.json" in summary

    payload = _report_to_dict(report)
    assert payload["raw_output_ref"]["report_id"] == "cycle-1"
    assert payload["raw_output_ref"]["digest"].startswith("sha256:")


def test_scheduling_skip_codes_are_in_known_vocabulary() -> None:
    reasons = (
        "integrate_only",
        "footprint_conflict",
        "global_reservation_denied",
        "remote_lease_conflict",
        "remote_lease_error",
    )
    children = tuple(
        IssueRecord(
            number=3000 + idx,
            title=f"Skip {r}",
            body="body",
            labels=("status:queued",),
            created_at="2026-12-30T00:00:00Z",
            state="OPEN",
        )
        for idx, r in enumerate(reasons)
    )
    skips = [
        SkipRecord(issue_number=3000 + idx, subtask_id=f"s-{idx}", reason=r)
        for idx, r in enumerate(reasons)
    ]
    report = _empty_report(discovered_children=children, skips=skips)
    exps, recon = build_cycle_explanations(report)
    assert recon.degraded is False
    assert {e.reason_code for e in exps} == set(reasons)


def test_preview_selection_is_not_reported_as_applied_transition() -> None:
    task = SimpleNamespace(issue_number=2701, subtask_id="sub-2701")
    child = IssueRecord(
        number=2701,
        title="Preview task",
        body="body",
        labels=("status:queued",),
        created_at="2026-12-30T00:00:00Z",
        state="OPEN",
    )
    dry_report = _empty_report(
        selected=[task], discovered_children=(child,), applied=False
    )
    dry_exps, dry_recon = build_cycle_explanations(dry_report)
    assert dry_recon.degraded is False
    assert dry_exps[0].outcome.value == "unchanged"
    assert dry_exps[0].reason_code == "selected_preview"
    assert dry_exps[0].to_state == "status:queued"

    applied_report = _empty_report(
        selected=[task], discovered_children=(child,), applied=True
    )
    applied_exps, applied_recon = build_cycle_explanations(applied_report)
    assert applied_recon.degraded is False
    assert applied_exps[0].outcome.value == "transitioned"
    assert applied_exps[0].reason_code == "selected"
    assert applied_exps[0].to_state == "status:in-progress"


def test_completion_event_overrides_stale_in_progress_discovery_label() -> None:
    child = IssueRecord(
        number=2702,
        title="Completed task",
        body="body",
        labels=("status:in-progress",),
        created_at="2026-12-30T00:00:00Z",
        state="OPEN",
    )
    report = _empty_report(
        applied=True,
        discovered_children=(child,),
        completion_events=[
            WorktreeCompletion(
                issue_number=2702,
                subtask_id="sub-2702",
                worktree_path="worktrees/task-2702",
                action="completed",
            )
        ],
    )
    exps, recon = build_cycle_explanations(report)
    assert recon.degraded is False
    assert len(exps) == 1
    assert exps[0].outcome.value == "transitioned"
    assert exps[0].reason_code == "completed"
    assert exps[0].to_state == "status:done"

    dry_report = _empty_report(
        applied=False,
        discovered_children=(child,),
        completion_events=[
            WorktreeCompletion(
                issue_number=2702,
                subtask_id="sub-2702",
                worktree_path="worktrees/task-2702",
                action="completed",
            )
        ],
    )
    dry_exps, dry_recon = build_cycle_explanations(dry_report)
    assert dry_recon.degraded is False
    assert dry_exps[0].outcome.value == "unchanged"
    assert dry_exps[0].reason_code == "completed_preview"
    assert dry_exps[0].to_state == "status:in-progress"


def test_nonterminal_completion_events_do_not_report_done() -> None:
    report = _empty_report(
        applied=True,
        completion_events=[
            EarlyDeathRequeuedCompletion(
                issue_number=2703,
                worktree_path="worktrees/task-2703",
                early_death_retry_at=100.0,
                subtask_id="sub-2703",
            ),
            ExternalExecutionHeldCompletion(
                issue_number=2704,
                subtask_id="sub-2704",
                reason="still_running",
                claim_id="claim-2704",
                launch_attempt_id="launch-2704",
                external_id="ext-2704",
                runtime_state="running",
            ),
            ReviewTimeoutRequeuedCompletion(
                issue_number=2706,
                worktree_path="worktrees/task-2706",
                review_timeout_retry_at=200.0,
                subtask_id="sub-2706",
            ),
        ],
    )
    exps, recon = build_cycle_explanations(report)
    assert recon.degraded is False
    by_subject = {e.subject: e for e in exps}
    assert by_subject["issue:2703"].reason_code == "completion_requeued"
    assert by_subject["issue:2703"].to_state == "status:queued"
    assert by_subject["issue:2704"].outcome.value == "waiting"
    assert by_subject["issue:2704"].reason_code == "completion_held"
    assert by_subject["issue:2704"].to_state != "status:done"
    assert by_subject["issue:2706"].reason_code == "completion_requeued"
    assert by_subject["issue:2706"].to_state == "status:queued"
    assert by_subject["issue:2706"].waiting_on.value == "engine"


def test_closed_target_release_event_reconciles_without_degraded() -> None:
    closed_child = IssueRecord(
        number=2705,
        title="Closed interactive issue",
        body="body",
        labels=("status:done",),
        created_at="2026-12-30T00:00:00Z",
        state="CLOSED",
    )
    report = _empty_report(
        discovered_children=(closed_child,),
        completion_events=[
            InteractiveClosedTargetReleased(
                issue_number=2705,
                claim_id="claim-2705",
                target_state="closed",
                reason="issue closed",
            )
        ],
    )
    exps, recon = build_cycle_explanations(report)
    assert recon.degraded is False
    assert recon.input_count == 1
    assert recon.output_count == 1
    assert exps[0].subject == "issue:2705"
    assert exps[0].reason_code == "completion_recorded"
