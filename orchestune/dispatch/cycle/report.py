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


@dataclass(frozen=True, slots=True)
class _ExpCtx:
    ts: str
    applied: bool
    raw_output_ref: RawOutputRef | None

    def make(
        self,
        issue_number: int,
        outcome: DecisionOutcome,
        reason_code: str,
        **kwargs: object,
    ) -> DecisionExplanation:
        return DecisionExplanation(
            subject=f"issue:{issue_number}",
            outcome=outcome,
            reason_code=reason_code,
            observed_at=self.ts,
            raw_output_ref=self.raw_output_ref,
            **kwargs,  # type: ignore[arg-type]
        )


def _explain_terminal_completion(
    issue_number: int, action_str: str, ctx: _ExpCtx
) -> DecisionExplanation:
    ip, done = StatusLabel.IN_PROGRESS, StatusLabel.DONE
    if action_str == "already_merged":
        if not ctx.applied:
            return ctx.make(
                issue_number,
                DecisionOutcome.UNCHANGED,
                "already_merged",
                from_state=ip,
                to_state=ip,
                waiting_on=WaitingOn.USER,
                detail="preview already_merged completion only (applied=false)",
                next_action="re-run with --apply to record already_merged completion",
            )
        return ctx.make(
            issue_number,
            DecisionOutcome.TRANSITIONED,
            "already_merged",
            from_state=ip,
            to_state=done,
            detail="already merged completion detected",
            next_action="none",
        )
    if not ctx.applied:
        return ctx.make(
            issue_number,
            DecisionOutcome.UNCHANGED,
            "completed_preview",
            from_state=ip,
            to_state=ip,
            waiting_on=WaitingOn.USER,
            detail="preview completion only (applied=false) action=completed",
            next_action="re-run with --apply to finalize completion",
        )
    return ctx.make(
        issue_number,
        DecisionOutcome.TRANSITIONED,
        "completed",
        from_state=ip,
        to_state=done,
        detail=f"completion observed action={action_str}",
        next_action="await integration",
    )


def _explain_requeue_completion(
    issue_number: int, action_str: str, ctx: _ExpCtx
) -> DecisionExplanation:
    ip = StatusLabel.IN_PROGRESS
    if not ctx.applied:
        return ctx.make(
            issue_number,
            DecisionOutcome.UNCHANGED,
            "completion_requeued_preview",
            from_state=ip,
            to_state=ip,
            waiting_on=WaitingOn.USER,
            detail=f"preview requeue only (applied=false) action={action_str}",
            next_action="re-run with --apply to requeue task",
        )
    return ctx.make(
        issue_number,
        DecisionOutcome.TRANSITIONED,
        "completion_requeued",
        from_state=ip,
        to_state=StatusLabel.QUEUED,
        waiting_on=WaitingOn.ENGINE,
        detail=f"task requeued action={action_str}",
        next_action="will re-evaluate automatically on next cycle",
    )


def _explain_held_or_recorded(
    issue_number: int, act: str, ctx: _ExpCtx
) -> DecisionExplanation:
    ip = StatusLabel.IN_PROGRESS
    if any(tok in act for tok in ("held", "hold", "excluded", "inspection")):
        insp = "inspection" in act
        return ctx.make(
            issue_number,
            DecisionOutcome.WAITING,
            "completion_held",
            from_state=ip,
            to_state=ip,
            detail=f"completion held action={act}",
            waiting_on=WaitingOn.USER if insp else WaitingOn.ENGINE,
            next_action="inspect claim/execution state"
            if insp
            else "await resolution or retry on next cycle",
        )
    return ctx.make(
        issue_number,
        DecisionOutcome.UNCHANGED,
        "completion_recorded",
        detail=f"non-terminal completion event action={act}",
        next_action="none",
    )


def _explain_completion_event(
    event: CompletionEvent, ctx: _ExpCtx
) -> DecisionExplanation | None:
    issue_number = getattr(event, "issue_number", None)
    if not isinstance(issue_number, int) or isinstance(issue_number, bool):
        return None
    action = getattr(event, "action", None)
    act = action if isinstance(action, str) and action else "completed"
    ip = StatusLabel.IN_PROGRESS
    if isinstance(event, ForgeFailureCompletion | WorktreeCompletionHold):
        err = getattr(event, "error", None) or act
        return ctx.make(
            issue_number,
            DecisionOutcome.DEGRADED,
            "forge_failure_hold",
            from_state=ip,
            to_state=ip,
            detail=f"completion hold: {err}",
            waiting_on=WaitingOn.ENGINE,
            next_action="will retry automatically on next cycle",
        )
    if (
        isinstance(event, DirtyWorktreeEscalatedCompletion)
        or act in _BLOCKED_ESCALATION_REASON_CODES
    ):
        return ctx.make(
            issue_number,
            DecisionOutcome.FAILED,
            "completion_escalated",
            from_state=ip,
            to_state=StatusLabel.BLOCKED,
            detail=f"completion escalated action={act}",
            waiting_on=WaitingOn.USER,
            next_action="inspect completion escalation diagnostics",
        )
    if act in {"already_merged", "completed"}:
        return _explain_terminal_completion(issue_number, act, ctx)
    if (
        isinstance(
            event, EarlyDeathRequeuedCompletion | ReviewTimeoutRequeuedCompletion
        )
        or "requeued" in act
    ):
        return _explain_requeue_completion(issue_number, act, ctx)
    return _explain_held_or_recorded(issue_number, act, ctx)


def _status_init_spec(
    init_event: StatusInitializationEvent,
) -> tuple[DecisionOutcome, str, WaitingOn, str, str]:
    res, reason = init_event.result, init_event.reason
    if res == "applied":
        return (
            DecisionOutcome.TRANSITIONED,
            "status_initialized",
            WaitingOn.ENGINE,
            reason,
            "re-evaluate on next cycle",
        )
    if res == "failed":
        return (
            DecisionOutcome.FAILED,
            "status_initialization_failed",
            WaitingOn.USER,
            reason,
            "inspect status repair diagnostics",
        )
    if res == "planned":
        note = (
            f"planned label: {init_event.target_label}"
            if init_event.target_label
            else "missing primary status label"
        )
        return (
            DecisionOutcome.EXCLUDED,
            PRIMARY_STATUS_MISSING,
            WaitingOn.USER,
            f"missing primary status label ({note}); {reason}",
            "run dispatch with --apply or assign primary status label",
        )
    return (
        DecisionOutcome.EXCLUDED,
        PRIMARY_STATUS_MISSING,
        WaitingOn.USER,
        f"missing primary status label ({reason})",
        "resolve initialization guard or assign primary status label",
    )


def _explain_status_init(
    init_event: StatusInitializationEvent, ctx: _ExpCtx
) -> DecisionExplanation:
    outcome, code, owner, detail, next_action = _status_init_spec(init_event)
    return ctx.make(
        init_event.issue_number,
        outcome,
        code,
        to_state=init_event.target_label,
        detail=detail,
        waiting_on=owner,
        next_action=next_action,
    )


def _explain_single_primary_child(
    num: int, label: str, ev: tuple[str, ...], ctx: _ExpCtx
) -> DecisionExplanation:
    if label == StatusLabel.IN_PROGRESS:
        return ctx.make(
            num,
            DecisionOutcome.WAITING,
            REASON_ALREADY_ACTIVE,
            evidence=ev,
            waiting_on=WaitingOn.AGENT,
            from_state=label,
            to_state=label,
            detail="issue is already in progress",
            next_action="wait for active worker or check worktree status",
        )
    if label == StatusLabel.DONE:
        return ctx.make(
            num,
            DecisionOutcome.UNCHANGED,
            "completed",
            evidence=ev,
            from_state=label,
            to_state=label,
            detail="issue is marked status:done",
            next_action="await integration",
        )
    return ctx.make(
        num,
        DecisionOutcome.EXCLUDED,
        "unknown",
        evidence=ev,
        waiting_on=WaitingOn.ENGINE,
        from_state=label,
        to_state=label,
        detail=f"open child #{num} with primary label {label} was not emitted by dispatch evaluation",
        next_action="inspect dispatch filter/selection path",
    )


def _explain_unaccounted_child(child: IssueRecord, ctx: _ExpCtx) -> DecisionExplanation:
    num, primaries = child.number, primary_status_labels(child.labels)
    ev = (f"issue:{num}",)
    if not primaries:
        detail = f"missing primary status label (labels={list(child.labels)}; expected status:queued/blocked/in-progress/done)"
        return ctx.make(
            num,
            DecisionOutcome.EXCLUDED,
            PRIMARY_STATUS_MISSING,
            evidence=ev,
            waiting_on=WaitingOn.USER,
            detail=detail,
            next_action="initialize or assign a primary status label",
        )
    if len(primaries) > 1:
        joined = ",".join(primaries)
        return ctx.make(
            num,
            DecisionOutcome.EXCLUDED,
            PRIMARY_STATUS_CONFLICT,
            evidence=ev,
            waiting_on=WaitingOn.USER,
            from_state=joined,
            to_state=joined,
            detail=f"conflicting primary status labels: {', '.join(primaries)}",
            next_action="reconcile conflicting primary status labels",
        )
    return _explain_single_primary_child(num, primaries[0], ev, ctx)


_EXCLUDED_SKIP_REASONS = frozenset(
    {"yaml-error", "invalid-footprint", "actor-unverified", "deviation-blocked"}
)


def _explain_selected_task(task: TaskMetadata, ctx: _ExpCtx) -> DecisionExplanation:
    if ctx.applied:
        return ctx.make(
            task.issue_number,
            DecisionOutcome.TRANSITIONED,
            REASON_SELECTED,
            from_state=StatusLabel.QUEUED,
            to_state=StatusLabel.IN_PROGRESS,
            detail=f"selected subtask={task.subtask_id}",
            waiting_on=WaitingOn.AGENT,
            next_action="wait for worker completion",
        )
    return ctx.make(
        task.issue_number,
        DecisionOutcome.UNCHANGED,
        "selected_preview",
        from_state=StatusLabel.QUEUED,
        to_state=StatusLabel.QUEUED,
        detail=f"preview selection only (applied=false) subtask={task.subtask_id}",
        waiting_on=WaitingOn.USER,
        next_action="re-run with --apply to launch worker",
    )


def _populate_skip_and_decision_explanations(
    report: CycleReport, by_issue: dict[int, DecisionExplanation], ctx: _ExpCtx
) -> None:
    for skip in report.skips:
        if skip.issue_number in by_issue:
            continue
        owner = _waiting_on_for_reason(skip.reason)
        outcome = (
            DecisionOutcome.EXCLUDED
            if skip.reason in _EXCLUDED_SKIP_REASONS
            else DecisionOutcome.WAITING
        )
        action = (
            "fix issue metadata/label and re-run"
            if owner is WaitingOn.USER
            else "will re-evaluate automatically on next cycle"
        )
        by_issue[skip.issue_number] = ctx.make(
            skip.issue_number,
            outcome,
            skip.reason,
            detail=skip.detail,
            waiting_on=owner,
            next_action=action,
        )
    for decision in report.scheduling_decisions:
        if not decision.selected and decision.issue_number not in by_issue:
            by_issue[decision.issue_number] = ctx.make(
                decision.issue_number,
                DecisionOutcome.WAITING,
                decision.reason,
                detail=decision.detail,
                waiting_on=_waiting_on_for_reason(decision.reason),
                next_action="will re-evaluate automatically on next cycle",
            )


def build_cycle_explanations(
    report: CycleReport, *, observed_at: str | None = None
) -> tuple[list[DecisionExplanation], ReconciliationResult]:
    """Project a CycleReport into DecisionExplanation records + reconciliation (#2671)."""
    ctx = _ExpCtx(observed_at or utc_now_iso(), report.applied, report.raw_output_ref)
    by_issue = {t.issue_number: _explain_selected_task(t, ctx) for t in report.selected}
    for event in report.completion_events:
        exp = _explain_completion_event(event, ctx)
        if exp is not None:
            by_issue.setdefault(int(exp.subject.split(":", 1)[1]), exp)
    for init_event in report.status_initializations:
        by_issue.setdefault(
            init_event.issue_number, _explain_status_init(init_event, ctx)
        )
    _populate_skip_and_decision_explanations(report, by_issue, ctx)
    children = {
        c.number: c
        for c in (report.discovered_children or ())
        if c.state.upper() == "OPEN"
    }
    for num, child in sorted(children.items()):
        by_issue.setdefault(num, _explain_unaccounted_child(child, ctx))
    explanations = [by_issue[num] for num in sorted(by_issue)]
    comp_subjects = {
        f"issue:{e.issue_number}"
        for e in report.completion_events
        if isinstance(getattr(e, "issue_number", None), int)
        and not isinstance(getattr(e, "issue_number", None), bool)
    }
    inputs = (
        sorted({f"issue:{n}" for n in children} | comp_subjects)
        if report.discovered_children is not None
        else [e.subject for e in explanations]
    )
    return explanations, reconcile_explanations(inputs, explanations)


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
