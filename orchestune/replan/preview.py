"""Pure, fail-closed classification of a replan generation replacement."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace

from orchestune import STATUS_LABEL_PREFIX, StatusLabel
from orchestune.dag.models import SubTask
from orchestune.models import IssueRecord
from orchestune.replan.audit import retirement_marker
from orchestune.replan.impact import build_impact_report
from orchestune.replan.impact_models import (
    ImpactClassification,
    ImpactItem,
    ImpactReport,
)
from orchestune.replan.models import PlanGeneration, PlanRevision, ReplanPlan
from orchestune.replan.plan import compute_plan_revision
from orchestune.replan.snapshot import ReplanSnapshot


@dataclass(frozen=True)
class PreviewDecision:
    """One stable action recommendation; preview never performs the action."""

    action: str
    subject: str
    reason: str
    issue_number: int | None = None


@dataclass(frozen=True)
class ReplanPreview:
    plan_revision: PlanRevision
    generations: tuple[PlanGeneration, ...]
    decisions: tuple[PreviewDecision, ...]
    preview_token: str
    impact_report: ImpactReport | None = None


def compute_preview_token(
    plan_revision: PlanRevision | str,
    snapshot: ReplanSnapshot,
    *,
    impact_report: ImpactReport | None = None,
    decisions: tuple[PreviewDecision, ...] | None = None,
) -> str:
    """Hash every observed input so changed GitHub state invalidates confirmation."""

    revision = PlanRevision(str(plan_revision))
    if impact_report is None and decisions is None:
        payload: dict[str, object] = {
            "plan_revision": str(revision),
            "snapshot": snapshot.state_fingerprint(),
        }
    else:
        payload = {
            "mode": "impact",
            "contract_version": (
                impact_report.schema_version if impact_report is not None else None
            ),
            "plan_revision": str(revision),
            "snapshot": snapshot.state_fingerprint(),
            "impact_report": (
                impact_report.to_dict() if impact_report is not None else None
            ),
            "decisions": [
                {
                    "action": item.action,
                    "subject": item.subject,
                    "reason": item.reason,
                    "issue_number": item.issue_number,
                }
                for item in (decisions or ())
            ],
        }
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return "replan-preview-v1:sha256:" + hashlib.sha256(encoded).hexdigest()


def _new_generation_decision(
    generation: PlanGeneration, children: tuple[IssueRecord, ...]
) -> PreviewDecision:
    matches = [issue for issue in children if generation.matches_body(issue.body)]
    if not matches:
        return PreviewDecision(
            "create", generation.subtask_id, "no matching new-generation Issue exists"
        )
    if len(matches) == 1:
        return PreviewDecision(
            "reuse",
            generation.subtask_id,
            "exact generation marker matches one child Issue",
            matches[0].number,
        )
    return PreviewDecision(
        "conflict",
        generation.subtask_id,
        "multiple child Issues carry the same generation marker",
    )


def _generations(
    new_plan: ReplanPlan, revision: PlanRevision
) -> tuple[PlanGeneration, ...]:
    return tuple(PlanGeneration(revision, subtask.id) for subtask in new_plan.subtasks)


def _closed_retirement_decision(
    issue: IssueRecord,
    status: str,
    subtask_id: str,
    revision: PlanRevision,
    comments: tuple[str, ...],
) -> PreviewDecision:
    marker = retirement_marker(revision)
    if status == StatusLabel.NOT_NEEDED and (
        marker in issue.body or any(marker in comment for comment in comments)
    ):
        return PreviewDecision(
            "no-op",
            subtask_id,
            "old Issue is already retired by this replacement",
            issue.number,
        )
    return PreviewDecision(
        "manual-review",
        subtask_id,
        "old Issue is closed without this retirement marker",
        issue.number,
    )


def _open_retirement_decision(
    issue: IssueRecord, status: str, subtask_id: str
) -> PreviewDecision:
    if status in {StatusLabel.QUEUED, StatusLabel.BLOCKED}:
        return PreviewDecision(
            "retire",
            subtask_id,
            "old Issue is open, unstarted, and has no merged result",
            issue.number,
        )
    return PreviewDecision(
        "manual-review",
        subtask_id,
        f"old Issue status {status} cannot be retired automatically",
        issue.number,
    )


def _is_recoverable_retirement(
    snapshot: ReplanSnapshot,
    issue: IssueRecord,
    issue_number: int,
    revision: PlanRevision,
    labels: set[str],
) -> bool:
    recoverable_labels = {
        StatusLabel.QUEUED,
        StatusLabel.BLOCKED,
        StatusLabel.NOT_NEEDED,
    }
    return bool(
        labels
        and issue.state.upper() == "OPEN"
        and labels <= recoverable_labels
        and any(
            retirement_marker(revision) in comment
            for comment in snapshot.comments_for(issue_number)
        )
    )


def _active_work_protection_reason(
    snapshot: ReplanSnapshot, issue_number: int
) -> str | None:
    if issue_number in snapshot.merged_closing_issue_numbers:
        return "a merged PR closes the old Issue"
    ev = snapshot.impact_evidence
    ev_prs = ev.prs if ev is not None and ev.prs is not None else ()
    if any(
        pr.state.lower() == "merged" and issue_number in pr.linked_issue_numbers
        for pr in ev_prs
    ):
        return "a merged PR references the old Issue"
    ev_claims = ev.claims if ev is not None and ev.claims is not None else ()
    if any(c.issue_number == issue_number for c in snapshot.active_claims) or any(
        c.issue_number == issue_number for c in ev_claims
    ):
        return "an active claim protects the old Issue"
    if any(
        pr.state.lower() == "open" and issue_number in pr.linked_issue_numbers
        for pr in (*snapshot.open_prs, *ev_prs)
    ):
        return "an open PR protects the old Issue"
    return None


def _old_generation_decision(
    snapshot: ReplanSnapshot,
    issue: IssueRecord | None,
    subtask_id: str,
    issue_number: int,
    revision: PlanRevision,
) -> PreviewDecision:
    if issue is None:
        return PreviewDecision(
            "conflict",
            subtask_id,
            "old Issue is absent from the parent children",
            issue_number,
        )
    labels = {label for label in issue.labels if label.startswith(STATUS_LABEL_PREFIX)}
    comments = snapshot.comments_for(issue_number)
    protection = _active_work_protection_reason(snapshot, issue_number)
    if protection is not None:
        return PreviewDecision("manual-review", subtask_id, protection, issue_number)
    if _is_recoverable_retirement(snapshot, issue, issue_number, revision, labels):
        return PreviewDecision(
            "retire",
            subtask_id,
            "matching retirement marker authorizes partial-failure recovery",
            issue.number,
        )
    if len(labels) != 1:
        return PreviewDecision(
            "conflict",
            subtask_id,
            "old Issue has missing or conflicting status labels",
            issue_number,
        )
    status = next(iter(labels))
    if issue.state.upper() != "OPEN":
        return _closed_retirement_decision(
            issue, status, subtask_id, revision, comments
        )
    return _open_retirement_decision(issue, status, subtask_id)


def _keep_decision(
    item: ImpactItem,
    new_task: SubTask | None,
    item_by_new_id: dict[str, ImpactItem],
    old_by_number: dict[int, IssueRecord],
) -> PreviewDecision:
    subject = item.new_id or item.old_id or "unknown"
    if item.old_issue_number is None:
        return PreviewDecision(
            "conflict", subject, "preserved subtask is missing its old Issue number"
        )
    if item.old_issue_number not in old_by_number:
        return PreviewDecision(
            "conflict",
            subject,
            "preserved subtask old Issue is absent from the parent children",
            item.old_issue_number,
        )
    for dep_id in new_task.depends_on if new_task is not None else ():
        dep_item = item_by_new_id.get(dep_id)
        if dep_item is None or dep_item.classification is not ImpactClassification.KEEP:
            return PreviewDecision(
                "manual-review",
                subject,
                f"preserved subtask depends on '{dep_id}' whose Issue target may "
                "change and requires link review",
                item.old_issue_number,
            )
    return PreviewDecision(
        "preserve", subject, item.reason_message, item.old_issue_number
    )


def _impact_old_decision(
    item: ImpactItem,
    snapshot: ReplanSnapshot,
    old_by_number: dict[int, IssueRecord],
    candidate_by_id: dict[str, int],
    revision: PlanRevision,
) -> PreviewDecision:
    subject = item.old_id or item.new_id or "unknown"
    old_num = item.old_issue_number
    if old_num is None and item.old_id is not None:
        old_num = candidate_by_id.get(item.old_id)
    if old_num is None:
        return PreviewDecision(
            "conflict", subject, "old subtask is missing its Issue number"
        )
    return _old_generation_decision(
        snapshot, old_by_number.get(old_num), subject, old_num, revision
    )


def _completed_retirement_recovery_decision(
    item: ImpactItem,
    snapshot: ReplanSnapshot,
    revision: PlanRevision,
    gen_by_id: dict[str, PlanGeneration],
    old_by_number: dict[int, IssueRecord],
    candidate_by_id: dict[str, int],
) -> list[PreviewDecision] | None:
    if item.reason_code not in {
        "protected_work_would_be_discarded",
        "protected_work_would_be_modified",
    }:
        return None
    old_num = item.old_issue_number
    if old_num is None and item.old_id is not None:
        old_num = candidate_by_id.get(item.old_id)
    if old_num is None or _active_work_protection_reason(snapshot, old_num) is not None:
        return None
    issue = old_by_number.get(old_num)
    if issue is None or issue.state.upper() == "OPEN":
        return None
    labels = {label for label in issue.labels if label.startswith(STATUS_LABEL_PREFIX)}
    if labels != {StatusLabel.NOT_NEEDED}:
        return None
    subject = item.old_id or item.new_id or "unknown"
    closed = _closed_retirement_decision(
        issue,
        StatusLabel.NOT_NEEDED,
        subject,
        revision,
        snapshot.comments_for(old_num),
    )
    if closed.action != "no-op":
        return None
    out: list[PreviewDecision] = []
    if item.new_id is not None and item.new_id in gen_by_id:
        out.append(
            _new_generation_decision(gen_by_id[item.new_id], snapshot.child_issues)
        )
    out.append(closed)
    return out


@dataclass(frozen=True)
class _ImpactContext:
    snapshot: ReplanSnapshot
    revision: PlanRevision
    gen_by_id: dict[str, PlanGeneration]
    new_task_by_id: dict[str, SubTask]
    old_by_number: dict[int, IssueRecord]
    candidate_by_id: dict[str, int]
    item_by_new_id: dict[str, ImpactItem]


def _new_decision(item: ImpactItem, ctx: _ImpactContext) -> PreviewDecision:
    assert item.new_id is not None
    return _new_generation_decision(
        ctx.gen_by_id[item.new_id], ctx.snapshot.child_issues
    )


def _old_decision(item: ImpactItem, ctx: _ImpactContext) -> PreviewDecision:
    return _impact_old_decision(
        item, ctx.snapshot, ctx.old_by_number, ctx.candidate_by_id, ctx.revision
    )


def _decisions_for_item(item: ImpactItem, ctx: _ImpactContext) -> list[PreviewDecision]:
    cls = item.classification
    if cls is ImpactClassification.KEEP:
        task = ctx.new_task_by_id.get(item.new_id) if item.new_id is not None else None
        return [_keep_decision(item, task, ctx.item_by_new_id, ctx.old_by_number)]
    if cls is ImpactClassification.ADD and item.new_id is not None:
        return [_new_decision(item, ctx)]
    if cls is ImpactClassification.MODIFY:
        out = [_new_decision(item, ctx)] if item.new_id is not None else []
        return [*out, _old_decision(item, ctx)]
    if cls is ImpactClassification.RETIRE_CANDIDATE:
        return [_old_decision(item, ctx)]
    recovered = _completed_retirement_recovery_decision(
        item,
        ctx.snapshot,
        ctx.revision,
        ctx.gen_by_id,
        ctx.old_by_number,
        ctx.candidate_by_id,
    )
    if recovered is not None:
        return recovered
    subject = item.new_id or item.old_id or "unknown"
    return [
        PreviewDecision(
            "manual-review", subject, item.reason_message, item.old_issue_number
        )
    ]


def _impact_decisions(
    new_plan: ReplanPlan,
    snapshot: ReplanSnapshot,
    revision: PlanRevision,
    generations: tuple[PlanGeneration, ...],
    report: ImpactReport,
) -> tuple[PreviewDecision, ...]:
    ctx = _ImpactContext(
        snapshot=snapshot,
        revision=revision,
        gen_by_id={gen.subtask_id: gen for gen in generations},
        new_task_by_id={task.id: task for task in new_plan.subtasks},
        old_by_number={issue.number: issue for issue in snapshot.old_issues},
        candidate_by_id={
            c.subtask_id: c.issue_number for c in snapshot.retirement_candidates
        },
        item_by_new_id={
            item.new_id: item for item in report.items if item.new_id is not None
        },
    )
    decisions: list[PreviewDecision] = []
    for item in report.items:
        decisions.extend(_decisions_for_item(item, ctx))
    decisions.extend(
        PreviewDecision("conflict", "snapshot", reason) for reason in snapshot.conflicts
    )
    decisions.extend(
        PreviewDecision("conflict", "impact", reason)
        for reason in report.blocking_reasons
    )
    return tuple(decisions)


def _plan_without_verified_generation_writebacks(
    new_plan: ReplanPlan,
    generations: tuple[PlanGeneration, ...],
    children: tuple[IssueRecord, ...],
) -> ReplanPlan:
    """Ignore issue_number writebacks that match a unique new-generation marker."""

    gen_by_id = {gen.subtask_id: gen for gen in generations}
    adjusted: list[SubTask] = []
    changed = False
    for subtask in new_plan.subtasks:
        if subtask.issue_number is not None:
            matches = [
                issue
                for issue in children
                if gen_by_id[subtask.id].matches_body(issue.body)
            ]
            if len(matches) == 1 and matches[0].number == subtask.issue_number:
                adjusted.append(replace(subtask, issue_number=None))
                changed = True
                continue
        adjusted.append(subtask)
    return replace(new_plan, subtasks=tuple(adjusted)) if changed else new_plan


def build_replan_preview(
    new_plan: ReplanPlan, snapshot: ReplanSnapshot
) -> ReplanPreview:
    """Classify generation creation/reuse, preservation, and old-generation retirement."""

    revision = compute_plan_revision(new_plan)
    generations = _generations(new_plan, revision)
    if snapshot.impact_evidence is not None:
        analysis_plan = _plan_without_verified_generation_writebacks(
            new_plan, generations, snapshot.child_issues
        )
        report = build_impact_report(
            analysis_plan, snapshot, old_plan=snapshot.old_plan
        )
        decisions = _impact_decisions(
            analysis_plan, snapshot, revision, generations, report
        )
        return ReplanPreview(
            revision,
            generations,
            decisions,
            compute_preview_token(
                revision, snapshot, impact_report=report, decisions=decisions
            ),
            impact_report=report,
        )
    old_by_number = {issue.number: issue for issue in snapshot.old_issues}
    legacy_decisions = [
        _new_generation_decision(generation, snapshot.child_issues)
        for generation in generations
    ]
    legacy_decisions.extend(
        _old_generation_decision(
            snapshot,
            old_by_number.get(candidate.issue_number),
            candidate.subtask_id,
            candidate.issue_number,
            revision,
        )
        for candidate in snapshot.retirement_candidates
    )
    legacy_decisions.extend(
        PreviewDecision("conflict", "snapshot", reason) for reason in snapshot.conflicts
    )
    return ReplanPreview(
        revision,
        generations,
        tuple(legacy_decisions),
        compute_preview_token(revision, snapshot),
    )


__all__ = [
    "PreviewDecision",
    "ReplanPreview",
    "build_replan_preview",
    "compute_preview_token",
]
