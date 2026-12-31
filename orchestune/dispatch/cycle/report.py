"""1サイクル分の実行結果レポートと、KPI集計用イベントログの構築・追記。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from orchestune.consistency.invariants.status import (
    PRIMARY_STATUS_CONFLICT,
    PRIMARY_STATUS_MISSING,
    primary_status_labels,
)
from orchestune.consistency.supervisor import (
    ConsistencyCycleReport,
    ConsistencyMode,
    consistency_cycle_to_dict,
)
from orchestune.decision_explanation import (
    DecisionExplanation,
    DecisionOutcome,
    RawOutputRef,
    ReconciliationResult,
    WaitingOn,
    reconcile_explanations,
    utc_now_iso,
)
from orchestune.dispatch.cycle.events import (
    CompletionEvent,
    DeviationEvent,
    DirtyWorktreeEscalatedCompletion,
    EarlyDeathRequeuedCompletion,
    ForgeFailureCompletion,
    PromotionEvent,
    ReviewTimeoutRequeuedCompletion,
    StatusInitializationEvent,
    WorktreeCompletionHold,
)
from orchestune.dispatch.reporting.summary import SkipRecord, skip_record_to_dict
from orchestune.dispatch.scoring import (
    REASON_ALREADY_ACTIVE,
    REASON_EXTERNAL_LOCK,
    REASON_SELECTED,
    SchedulingDecision,
    decision_to_dict,
)
from orchestune.labels import StatusLabel
from orchestune.task_metadata import TaskMetadata

if TYPE_CHECKING:
    from orchestune.cycle_cache_contracts import OutcomeCachePort
    from orchestune.dispatch.cycle.context import IssuesByStatus
    from orchestune.dispatch.execution_profiles import ExecutionSelection
    from orchestune.models import IssueRecord, PrRecord


@dataclass(frozen=True, slots=True)
class PreIntegrationSnapshot:
    """Reusable read-only snapshot from pre_integration when no state changed (#2117)."""

    issues: IssuesByStatus
    open_prs: tuple[PrRecord, ...]
    active_worktree_fingerprint: tuple[tuple[str, int, str | None, str | None], ...]
    active_deviation_events: tuple[DeviationEvent, ...] = ()
    completion_events: tuple[CompletionEvent, ...] = ()
    held_issue_numbers: frozenset[int] = frozenset()
    completed_issue_numbers: frozenset[int] = frozenset()
    repair_attempted_issue_numbers: frozenset[int] = frozenset()


@dataclass(frozen=True)
class LocalCliPreview:
    """Launch plan for a local CLI preview. It does not include argv or prompts."""

    target: str
    reviewer: str | None
    command_source: str
    requires_unsafe_opt_in: bool
    warning_code: str | None = None

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "target": self.target,
            "reviewer": self.reviewer,
            "command_source": self.command_source,
            "requires_unsafe_opt_in": self.requires_unsafe_opt_in,
        }
        if self.warning_code is not None:
            payload["warning_code"] = self.warning_code
        return payload


@dataclass
class CycleReport:
    selected: list[TaskMetadata]
    quota_slots_available: int
    lock_changes: dict[str, list[TaskMetadata]]
    deviation_events: list[DeviationEvent]
    completion_events: list[CompletionEvent]
    promotion_events: list[PromotionEvent]
    applied: bool
    # #660: 全候補分の選定理由・rank・推定cost。既定値を持つのは、
    # スケジューリング以外の関心事でCycleReportを組み立てる呼び出し側
    # （レポート整形テスト等）に無関係な引数を強いないため。
    scheduling_decisions: list[SchedulingDecision] = field(default_factory=list)
    execution_selections: dict[int, ExecutionSelection] = field(default_factory=dict)
    # #787: 選定フェーズに到達する前に候補から外れたタスクと、その理由。
    skips: list[SkipRecord] = field(default_factory=list)
    # #787: 外部ロックの衝突理由（継続ロック中のタスクを含む）。プレビューでは
    # Issueコメントを投稿しないため、ドライランでの唯一の観測点になる。
    external_lock_conflicts: dict[int, list[dict]] = field(default_factory=dict)
    # #787: Forge API障害で判定を保留した記録。
    forge_warnings: list[ForgeFailureCompletion | WorktreeCompletionHold] = field(
        default_factory=list
    )
    consistency: ConsistencyCycleReport = field(
        default_factory=lambda: ConsistencyCycleReport(mode=ConsistencyMode.OFF)
    )
    stage: str = "scheduling"
    scheduling_deferred_reason: str | None = None
    local_cli_preview: LocalCliPreview | None = None
    discovered_children: tuple[IssueRecord, ...] | None = None
    pre_integration_snapshot: PreIntegrationSnapshot | None = None
    outcome_cache: OutcomeCachePort | None = None
    parent_issue: int | None = None
    integrator_retries: list[dict[str, object]] = field(default_factory=list)
    status_initializations: list[StatusInitializationEvent] = field(
        default_factory=list
    )
    raw_output_ref: RawOutputRef | None = None


_BLOCKED_ESCALATION_REASON_CODES: dict[str, str] = {
    "completed_no_commits": "empty_commits",
    "completed_orphaned_pr": "orphaned_pr",
    "completed_without_outcome": "missing_outcome",
    "escalated_base_branch_red": "base_branch_red",
    "escalated_review_timeout": "review_timeout",
    "escalated_token_limit_exceeded": "token_limit",
    "usage_limit_escalated": "usage_limit",
    "escalated_reclaim_limit_exceeded": "reclaim_limit_exceeded",
    "abandoned_external_execution_held": "external_execution_abandoned",
    "escalated_due_to_changes_requested": "dependency_changes_requested",
}


def _extract_blocked_escalations(
    completion_events: list[CompletionEvent],
) -> list[dict[str, object]]:
    escalations: list[dict[str, object]] = []
    for event in completion_events:
        action = getattr(event, "action", None)
        if isinstance(event, DirtyWorktreeEscalatedCompletion):
            reason_code: str | None = "dirty_worktree"
        elif isinstance(action, str):
            reason_code = _BLOCKED_ESCALATION_REASON_CODES.get(action)
        else:
            reason_code = None
        if reason_code is None:
            continue
        escalations.append(
            {
                "issue_number": event.issue_number,
                "action": action,
                "reason_code": reason_code,
            }
        )
    return escalations


def normalize_integrator_retry_reason(raw_reason: str | None) -> str:
    if not raw_reason:
        return "unknown"
    lowered = raw_reason.lower()
    if "cas" in lowered or "conflict" in lowered:
        return "cas_conflict"
    if "timeout" in lowered or "timed_out" in lowered:
        return "ci_timeout"
    if "diverg" in lowered or "fast_forward" in lowered:
        return "branch_diverged"
    if (
        "review" in lowered
        or "changes_requested" in lowered
        or "unconverged" in lowered
    ):
        return "review_unconverged"
    return raw_reason


def extract_integrator_retries(integrator_report: object) -> list[dict[str, object]]:
    if not isinstance(integrator_report, dict):
        return []
    retries: list[dict[str, object]] = []
    for raw in integrator_report.get("execution_failures") or ():
        if isinstance(raw, dict):
            raw_reason = (
                raw.get("cause") if raw.get("cause") is not None else raw.get("reason")
            )
            reason_str = str(raw_reason) if raw_reason is not None else None
            retries.append(
                {
                    "reason_code": normalize_integrator_retry_reason(reason_str),
                    "raw_reason": reason_str,
                }
            )
    for raw in integrator_report.get("child_review_gate_failures") or ():
        if isinstance(raw, dict):
            raw_reason = raw.get("reason")
            reason_str = str(raw_reason) if raw_reason is not None else None
            retries.append(
                {
                    "reason_code": "review_unconverged",
                    "raw_reason": reason_str,
                }
            )
    return retries


def _waiting_on_for_reason(reason_code: str) -> WaitingOn:
    if reason_code in {
        REASON_EXTERNAL_LOCK,
        "duplicate-pr",
        "global_reservation_denied",
        "remote_lease_conflict",
        "remote_lease_error",
    }:
        return WaitingOn.EXTERNAL
    if reason_code in {
        "actor-unverified",
        "deviation-blocked",
        "yaml-error",
        "invalid-footprint",
        "integrate_only",
    }:
        return WaitingOn.USER
    if reason_code in {REASON_ALREADY_ACTIVE}:
        return WaitingOn.AGENT
    return WaitingOn.ENGINE


def _explain_completion_event(
    event: CompletionEvent,
    *,
    ts: str,
    applied: bool,
    raw_output_ref: RawOutputRef | None,
) -> DecisionExplanation | None:
    issue_number = getattr(event, "issue_number", None)
    if not isinstance(issue_number, int) or isinstance(issue_number, bool):
        return None
    action = getattr(event, "action", None)
    action_str = action if isinstance(action, str) and action else "completed"
    if isinstance(event, ForgeFailureCompletion | WorktreeCompletionHold):
        return DecisionExplanation(
            subject=f"issue:{issue_number}",
            outcome=DecisionOutcome.DEGRADED,
            reason_code="forge_failure_hold",
            from_state=StatusLabel.IN_PROGRESS,
            to_state=StatusLabel.IN_PROGRESS,
            detail=f"completion hold: {getattr(event, 'error', None) or action_str}",
            waiting_on=WaitingOn.ENGINE,
            next_action="will retry automatically on next cycle",
            observed_at=ts,
            raw_output_ref=raw_output_ref,
        )
    if (
        isinstance(event, DirtyWorktreeEscalatedCompletion)
        or action_str in _BLOCKED_ESCALATION_REASON_CODES
    ):
        return DecisionExplanation(
            subject=f"issue:{issue_number}",
            outcome=DecisionOutcome.FAILED,
            reason_code="completion_escalated",
            from_state=StatusLabel.IN_PROGRESS,
            to_state=StatusLabel.BLOCKED,
            detail=f"completion escalated action={action_str}",
            waiting_on=WaitingOn.USER,
            next_action="inspect completion escalation diagnostics",
            observed_at=ts,
            raw_output_ref=raw_output_ref,
        )
    if action_str == "already_merged":
        if not applied:
            return DecisionExplanation(
                subject=f"issue:{issue_number}",
                outcome=DecisionOutcome.UNCHANGED,
                reason_code="already_merged",
                from_state=StatusLabel.IN_PROGRESS,
                to_state=StatusLabel.IN_PROGRESS,
                detail="preview already_merged completion only (applied=false)",
                waiting_on=WaitingOn.USER,
                next_action="re-run with --apply to record already_merged completion",
                observed_at=ts,
                raw_output_ref=raw_output_ref,
            )
        return DecisionExplanation(
            subject=f"issue:{issue_number}",
            outcome=DecisionOutcome.TRANSITIONED,
            reason_code="already_merged",
            from_state=StatusLabel.IN_PROGRESS,
            to_state=StatusLabel.DONE,
            detail="already merged completion detected",
            waiting_on=WaitingOn.NONE,
            next_action="none",
            observed_at=ts,
            raw_output_ref=raw_output_ref,
        )
    if action_str == "completed":
        if not applied:
            return DecisionExplanation(
                subject=f"issue:{issue_number}",
                outcome=DecisionOutcome.UNCHANGED,
                reason_code="completed_preview",
                from_state=StatusLabel.IN_PROGRESS,
                to_state=StatusLabel.IN_PROGRESS,
                detail="preview completion only (applied=false) action=completed",
                waiting_on=WaitingOn.USER,
                next_action="re-run with --apply to finalize completion",
                observed_at=ts,
                raw_output_ref=raw_output_ref,
            )
        return DecisionExplanation(
            subject=f"issue:{issue_number}",
            outcome=DecisionOutcome.TRANSITIONED,
            reason_code="completed",
            from_state=StatusLabel.IN_PROGRESS,
            to_state=StatusLabel.DONE,
            detail=f"completion observed action={action_str}",
            waiting_on=WaitingOn.NONE,
            next_action="await integration",
            observed_at=ts,
            raw_output_ref=raw_output_ref,
        )
    if (
        isinstance(
            event, EarlyDeathRequeuedCompletion | ReviewTimeoutRequeuedCompletion
        )
        or "requeued" in action_str
    ):
        if not applied:
            return DecisionExplanation(
                subject=f"issue:{issue_number}",
                outcome=DecisionOutcome.UNCHANGED,
                reason_code="completion_requeued_preview",
                from_state=StatusLabel.IN_PROGRESS,
                to_state=StatusLabel.IN_PROGRESS,
                detail=f"preview requeue only (applied=false) action={action_str}",
                waiting_on=WaitingOn.USER,
                next_action="re-run with --apply to requeue task",
                observed_at=ts,
                raw_output_ref=raw_output_ref,
            )
        return DecisionExplanation(
            subject=f"issue:{issue_number}",
            outcome=DecisionOutcome.TRANSITIONED,
            reason_code="completion_requeued",
            from_state=StatusLabel.IN_PROGRESS,
            to_state=StatusLabel.QUEUED,
            detail=f"task requeued action={action_str}",
            waiting_on=WaitingOn.ENGINE,
            next_action="will re-evaluate automatically on next cycle",
            observed_at=ts,
            raw_output_ref=raw_output_ref,
        )
    if any(token in action_str for token in ("held", "hold", "excluded", "inspection")):
        return DecisionExplanation(
            subject=f"issue:{issue_number}",
            outcome=DecisionOutcome.WAITING,
            reason_code="completion_held",
            from_state=StatusLabel.IN_PROGRESS,
            to_state=StatusLabel.IN_PROGRESS,
            detail=f"completion held action={action_str}",
            waiting_on=(
                WaitingOn.USER if "inspection" in action_str else WaitingOn.ENGINE
            ),
            next_action=(
                "inspect claim/execution state"
                if "inspection" in action_str
                else "await resolution or retry on next cycle"
            ),
            observed_at=ts,
            raw_output_ref=raw_output_ref,
        )
    return DecisionExplanation(
        subject=f"issue:{issue_number}",
        outcome=DecisionOutcome.UNCHANGED,
        reason_code="completion_recorded",
        detail=f"non-terminal completion event action={action_str}",
        waiting_on=WaitingOn.NONE,
        next_action="none",
        observed_at=ts,
        raw_output_ref=raw_output_ref,
    )


def _explain_status_init(
    init_event: StatusInitializationEvent,
    *,
    ts: str,
    raw_output_ref: RawOutputRef | None,
) -> DecisionExplanation:
    if init_event.result == "applied":
        outcome, reason_code, waiting_on = (
            DecisionOutcome.TRANSITIONED,
            "status_initialized",
            WaitingOn.ENGINE,
        )
        detail = init_event.reason
        next_action = "re-evaluate on next cycle"
    elif init_event.result == "failed":
        outcome, reason_code, waiting_on = (
            DecisionOutcome.FAILED,
            "status_initialization_failed",
            WaitingOn.USER,
        )
        detail = init_event.reason
        next_action = "inspect status repair diagnostics"
    elif init_event.result == "planned":
        outcome, reason_code, waiting_on = (
            DecisionOutcome.EXCLUDED,
            PRIMARY_STATUS_MISSING,
            WaitingOn.USER,
        )
        target_note = (
            f"planned label: {init_event.target_label}"
            if init_event.target_label
            else "missing primary status label"
        )
        detail = f"missing primary status label ({target_note}); {init_event.reason}"
        next_action = "run dispatch with --apply or assign primary status label"
    else:
        outcome, reason_code, waiting_on = (
            DecisionOutcome.EXCLUDED,
            PRIMARY_STATUS_MISSING,
            WaitingOn.USER,
        )
        detail = f"missing primary status label ({init_event.reason})"
        next_action = "resolve initialization guard or assign primary status label"
    return DecisionExplanation(
        subject=f"issue:{init_event.issue_number}",
        outcome=outcome,
        reason_code=reason_code,
        from_state=None,
        to_state=init_event.target_label,
        detail=detail,
        waiting_on=waiting_on,
        next_action=next_action,
        observed_at=ts,
        raw_output_ref=raw_output_ref,
    )


def _explain_unaccounted_child(
    child: IssueRecord,
    *,
    ts: str,
    raw_output_ref: RawOutputRef | None,
) -> DecisionExplanation:
    num = child.number
    primaries = primary_status_labels(child.labels)
    if not primaries:
        return DecisionExplanation(
            subject=f"issue:{num}",
            outcome=DecisionOutcome.EXCLUDED,
            reason_code=PRIMARY_STATUS_MISSING,
            from_state=None,
            to_state=None,
            detail=(
                f"missing primary status label (labels={list(child.labels)}; "
                "expected one of status:queued, status:blocked, status:in-progress, status:done)"
            ),
            evidence=(f"issue:{num}",),
            waiting_on=WaitingOn.USER,
            next_action="initialize or assign a primary status label",
            observed_at=ts,
            raw_output_ref=raw_output_ref,
        )
    if len(primaries) > 1:
        return DecisionExplanation(
            subject=f"issue:{num}",
            outcome=DecisionOutcome.EXCLUDED,
            reason_code=PRIMARY_STATUS_CONFLICT,
            from_state=",".join(primaries),
            to_state=",".join(primaries),
            detail=f"conflicting primary status labels: {', '.join(primaries)}",
            evidence=(f"issue:{num}",),
            waiting_on=WaitingOn.USER,
            next_action="reconcile conflicting primary status labels",
            observed_at=ts,
            raw_output_ref=raw_output_ref,
        )
    if primaries[0] == StatusLabel.IN_PROGRESS:
        return DecisionExplanation(
            subject=f"issue:{num}",
            outcome=DecisionOutcome.WAITING,
            reason_code=REASON_ALREADY_ACTIVE,
            from_state=StatusLabel.IN_PROGRESS,
            to_state=StatusLabel.IN_PROGRESS,
            detail="issue is already in progress",
            evidence=(f"issue:{num}",),
            waiting_on=WaitingOn.AGENT,
            next_action="wait for active worker or check worktree status",
            observed_at=ts,
            raw_output_ref=raw_output_ref,
        )
    if primaries[0] == StatusLabel.DONE:
        return DecisionExplanation(
            subject=f"issue:{num}",
            outcome=DecisionOutcome.UNCHANGED,
            reason_code="completed",
            from_state=StatusLabel.DONE,
            to_state=StatusLabel.DONE,
            detail="issue is marked status:done",
            evidence=(f"issue:{num}",),
            waiting_on=WaitingOn.NONE,
            next_action="await integration",
            observed_at=ts,
            raw_output_ref=raw_output_ref,
        )
    return DecisionExplanation(
        subject=f"issue:{num}",
        outcome=DecisionOutcome.EXCLUDED,
        reason_code="unknown",
        from_state=primaries[0],
        to_state=primaries[0],
        detail=(
            f"open child #{num} with primary label {primaries[0]} "
            "was not emitted by dispatch evaluation"
        ),
        evidence=(f"issue:{num}",),
        waiting_on=WaitingOn.ENGINE,
        next_action="inspect dispatch filter/selection path",
        observed_at=ts,
        raw_output_ref=raw_output_ref,
    )


def build_cycle_explanations(
    report: CycleReport,
    *,
    observed_at: str | None = None,
) -> tuple[list[DecisionExplanation], ReconciliationResult]:
    """Project a CycleReport into DecisionExplanation records + reconciliation (#2671)."""
    ts = observed_at or utc_now_iso()
    by_issue: dict[int, DecisionExplanation] = {}
    children_by_issue: dict[int, IssueRecord] = {
        child.number: child
        for child in (report.discovered_children or ())
        if child.state.upper() == "OPEN"
    }

    for task in report.selected:
        if report.applied:
            by_issue[task.issue_number] = DecisionExplanation(
                subject=f"issue:{task.issue_number}",
                outcome=DecisionOutcome.TRANSITIONED,
                reason_code=REASON_SELECTED,
                from_state=StatusLabel.QUEUED,
                to_state=StatusLabel.IN_PROGRESS,
                detail=f"selected subtask={task.subtask_id}",
                waiting_on=WaitingOn.AGENT,
                next_action="wait for worker completion",
                observed_at=ts,
                raw_output_ref=report.raw_output_ref,
            )
        else:
            by_issue[task.issue_number] = DecisionExplanation(
                subject=f"issue:{task.issue_number}",
                outcome=DecisionOutcome.UNCHANGED,
                reason_code="selected_preview",
                from_state=StatusLabel.QUEUED,
                to_state=StatusLabel.QUEUED,
                detail=f"preview selection only (applied=false) subtask={task.subtask_id}",
                waiting_on=WaitingOn.USER,
                next_action="re-run with --apply to launch worker",
                observed_at=ts,
                raw_output_ref=report.raw_output_ref,
            )

    for event in report.completion_events:
        completion_exp = _explain_completion_event(
            event,
            ts=ts,
            applied=report.applied,
            raw_output_ref=report.raw_output_ref,
        )
        if completion_exp is not None:
            issue_num = int(completion_exp.subject.split(":", 1)[1])
            by_issue.setdefault(issue_num, completion_exp)

    for init_event in report.status_initializations:
        by_issue.setdefault(
            init_event.issue_number,
            _explain_status_init(
                init_event, ts=ts, raw_output_ref=report.raw_output_ref
            ),
        )

    for skip in report.skips:
        if skip.issue_number in by_issue:
            continue
        waiting_on = _waiting_on_for_reason(skip.reason)
        outcome = (
            DecisionOutcome.EXCLUDED
            if skip.reason
            in {
                "yaml-error",
                "invalid-footprint",
                "actor-unverified",
                "deviation-blocked",
            }
            else DecisionOutcome.WAITING
        )
        by_issue[skip.issue_number] = DecisionExplanation(
            subject=f"issue:{skip.issue_number}",
            outcome=outcome,
            reason_code=skip.reason,
            detail=skip.detail,
            waiting_on=waiting_on,
            next_action=(
                "fix issue metadata/label and re-run"
                if waiting_on is WaitingOn.USER
                else "will re-evaluate automatically on next cycle"
            ),
            observed_at=ts,
            raw_output_ref=report.raw_output_ref,
        )

    for decision in report.scheduling_decisions:
        if decision.selected or decision.issue_number in by_issue:
            continue
        by_issue[decision.issue_number] = DecisionExplanation(
            subject=f"issue:{decision.issue_number}",
            outcome=DecisionOutcome.WAITING,
            reason_code=decision.reason,
            detail=decision.detail,
            waiting_on=_waiting_on_for_reason(decision.reason),
            next_action="will re-evaluate automatically on next cycle",
            observed_at=ts,
            raw_output_ref=report.raw_output_ref,
        )

    for num, child in sorted(children_by_issue.items()):
        if num not in by_issue:
            by_issue[num] = _explain_unaccounted_child(
                child, ts=ts, raw_output_ref=report.raw_output_ref
            )

    explanations = [by_issue[num] for num in sorted(by_issue)]
    open_child_subjects = {f"issue:{num}" for num in children_by_issue}
    completion_subjects = {
        f"issue:{event.issue_number}"
        for event in report.completion_events
        if isinstance(getattr(event, "issue_number", None), int)
        and not isinstance(getattr(event, "issue_number", None), bool)
    }
    input_subjects = (
        sorted(open_child_subjects | completion_subjects)
        if report.discovered_children is not None
        else [exp.subject for exp in explanations]
    )
    return explanations, reconcile_explanations(input_subjects, explanations)


def build_event_log_entry(report: CycleReport, now: float) -> dict[str, object]:
    """#239: KPI A1〜A4/C2/C3集計用に、1サイクル分のイベントをJSON Lines化する。"""
    selected_entries: list[dict[str, object]] = []
    for t in report.selected:
        entry: dict[str, object] = {
            "issue_number": t.issue_number,
            "subtask_id": t.subtask_id,
        }
        sel = report.execution_selections.get(t.issue_number)
        if sel is not None:
            entry["execution_profile"] = sel.profile
            if sel.model is not None:
                entry["model"] = sel.model
            if sel.reasoning_effort is not None:
                entry["reasoning_effort"] = sel.reasoning_effort
        elif t.execution_profile:
            entry["execution_profile"] = t.execution_profile
        selected_entries.append(entry)

    explanations, reconciliation = build_cycle_explanations(report)
    return {
        "timestamp": now,
        "stage": report.stage,
        "parent_issue": report.parent_issue,
        "quota_slots_available": report.quota_slots_available,
        "selected": selected_entries,
        "deviation_events": [event.to_dict() for event in report.deviation_events],
        "completion_events": [event.to_dict() for event in report.completion_events],
        "promotion_events": [event.to_dict() for event in report.promotion_events],
        "status_initializations": [
            event.to_dict() for event in report.status_initializations
        ],
        "scheduling_decisions": [
            decision_to_dict(decision) for decision in report.scheduling_decisions
        ],
        "skips": [skip_record_to_dict(record) for record in report.skips],
        # PR#789レビュー対応(Codex P2): events.jsonlを歴史的成果物として保持する
        # 運用でも、衝突相手のブランチ/PRと衝突ファイルを後から特定できるようにする。
        "external_lock_conflicts": report.external_lock_conflicts,
        "forge_warnings": [event.to_dict() for event in report.forge_warnings],
        "consistency": consistency_cycle_to_dict(report.consistency),
        "blocked_escalations": _extract_blocked_escalations(report.completion_events),
        "integrator_retries": list(report.integrator_retries),
        "decision_explanations": [exp.to_dict() for exp in explanations],
        "reconciliation": reconciliation.to_dict(),
        "degraded": reconciliation.degraded,
    }


def append_event_log(entry: dict[str, object], path: str | Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
