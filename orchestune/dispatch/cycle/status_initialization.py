"""Initialize missing primary status labels for OPEN native Sub-issues (#2662)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from orchestune.consistency.intents import IntentJournal
from orchestune.consistency.invariants.status import (
    PRIMARY_STATUS_MISSING,
    PROMOTION_HOLD_LABELS,
    STATUS_OBSERVATION_UNKNOWN,
    primary_status_labels,
)
from orchestune.consistency.models import (
    ConsistencyReport,
    Repairability,
    RepairCommand,
    RepairResult,
    RepairStatus,
)
from orchestune.consistency.repairs.status import (
    COMMAND_ADD_LABEL,
    plan_status_repairs,
)
from orchestune.consistency.supervisor import (
    ConsistencyCycleReport,
    ConsistencyMode,
    ConsistencyScanResult,
    ConsistencySupervisor,
)
from orchestune.dependencies.assessment import DependencyState
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.events import StatusInitializationEvent
from orchestune.dispatch.rules import CycleContext
from orchestune.dispatch.status_repair import status_intent_journal_path
from orchestune.labels import StatusLabel
from orchestune.ledger.completion_reservations import completion_mutation_blocked

if TYPE_CHECKING:
    from orchestune.dispatch.cycle.context import IssuesByStatus
    from orchestune.ledger.run_state import RunState


def _command_finding_code(command: RepairCommand) -> str | None:
    value = dict(command.parameters).get("finding_code")
    return value if isinstance(value, str) else None


def _command_issue_number(command: RepairCommand) -> int | None:
    if command.subject_id is None:
        return None
    try:
        return int(command.subject_id)
    except (ValueError, TypeError):
        return None


def _extra_preconditions(target: str, parent_issue_number: int | None) -> list[str]:
    extra: list[str] = []
    if parent_issue_number is not None:
        extra.append(f"parent-issue:{parent_issue_number}")
    if target == StatusLabel.QUEUED:
        extra.append("dependencies-resolved")
    elif target == StatusLabel.BLOCKED:
        extra.extend(("dependencies-unresolved", "no-unresolved-dependencies"))
    return extra


def build_status_initialization_planner(
    allowed_targets: Mapping[int, str],
    *,
    parent_issue_number: int | None,
) -> Callable[[ConsistencyReport], tuple[RepairCommand, ...]]:
    def _plan(report: ConsistencyReport) -> tuple[RepairCommand, ...]:
        filtered: list[RepairCommand] = []
        for command in plan_status_repairs(report):
            if command.code != COMMAND_ADD_LABEL:
                continue
            if _command_finding_code(command) != PRIMARY_STATUS_MISSING:
                continue
            issue_number = _command_issue_number(command)
            if issue_number is None or issue_number not in allowed_targets:
                continue
            target = allowed_targets[issue_number]
            if dict(command.parameters).get("label") != target:
                continue
            extra = _extra_preconditions(target, parent_issue_number)
            filtered.append(
                RepairCommand(
                    code=command.code,
                    scope=command.scope,
                    subject_id=command.subject_id,
                    idempotency_key=command.idempotency_key,
                    parameters=command.parameters,
                    preconditions=tuple(
                        dict.fromkeys((*command.preconditions, *extra))
                    ),
                )
            )
        return tuple(filtered)

    return _plan


def _issue_parent_number(issue: Any) -> int | None:
    parent = getattr(issue, "parent", None)
    if isinstance(parent, dict):
        number = parent.get("number")
        if isinstance(number, int) and not isinstance(number, bool):
            return number
    return None


def _initialization_candidates(
    issues: IssuesByStatus,
    *,
    parent_issue_number: int | None,
    conflicting_issue_numbers: frozenset[int],
) -> list[Any]:
    seen: set[int] = set()
    candidates: list[Any] = []
    for issue in getattr(issues, "discovered", ()):
        if issue.number in seen or issue.state.upper() != "OPEN":
            continue
        if parent_issue_number is not None:
            if _issue_parent_number(issue) != parent_issue_number:
                continue
        if primary_status_labels(issue.labels):
            continue
        if issue.number in conflicting_issue_numbers:
            continue
        seen.add(issue.number)
        candidates.append(issue)
    candidates.sort(key=lambda item: item.number)
    return candidates


def _initialization_guard_reason(
    issue_number: int,
    *,
    ctx: CycleContext,
    run_state: RunState,
    tasks_by_issue: Mapping[int, Any],
    mutation_blocked: Callable[[RunState, int], bool],
) -> str | None:
    task = tasks_by_issue.get(issue_number)
    if task is None or not task.subtask_id:
        return "missing task metadata (subtask_id)"
    active_issues = {
        active.core.issue_number for active in run_state.active_worktrees.values()
    }
    if ctx.launch_fact(issue_number) is not None or issue_number in active_issues:
        return "task execution is in progress"
    if ctx.is_effectively_done(issue_number):
        return "task is effectively done"
    if mutation_blocked(run_state, issue_number):
        return "completion reservation active"
    if ctx.is_prior_merge_held(issue_number):
        return "prior parent merge is held"
    if ctx.is_prior_merge_repair_attempted(issue_number):
        return "prior parent merge repair already attempted"
    return None


def _assessed_target(
    issue_number: int,
    issue_labels: tuple[str, ...],
    ctx: CycleContext,
) -> tuple[str | None, str]:
    assessment = ctx.assess_dependencies(issue_number)
    if assessment is None:
        return None, "dependency assessment unavailable"
    if assessment.unresolved:
        details = ", ".join(f"{u.reason}:{u.raw}" for u in assessment.unresolved)
        return None, f"unresolved dependencies: {details}"
    waiting = [
        dep.issue_number
        for dep in assessment.resolved
        if dep.state is not DependencyState.COMPLETED
    ]
    if waiting:
        return StatusLabel.BLOCKED, "waiting on dependencies: " + ", ".join(
            f"#{n}" for n in waiting
        )
    holds = [label for label in PROMOTION_HOLD_LABELS if label in issue_labels]
    if holds:
        return None, "promotion hold label present: " + ", ".join(holds)
    if assessment.resolved:
        done_ids = ", ".join(f"#{dep.issue_number}" for dep in assessment.resolved)
        return StatusLabel.QUEUED, f"all dependencies completed: {done_ids}"
    return StatusLabel.QUEUED, "no dependencies"


def _verify_missing_finding(
    subject_id: str,
    target: str,
    initial_scan: ConsistencyScanResult,
) -> str | None:
    findings = initial_scan.report.findings
    if any(
        f.code == STATUS_OBSERVATION_UNKNOWN and f.subject_id == subject_id
        for f in findings
    ):
        return "status observation unknown"
    missing = [
        f
        for f in findings
        if f.code == PRIMARY_STATUS_MISSING and f.subject_id == subject_id
    ]
    if not missing:
        return "missing primary status finding not emitted"
    finding = missing[0]
    if finding.repairability is not Repairability.AUTOMATIC:
        return "primary status missing finding is not automatically repairable"
    if finding.expected.value != target:
        return (
            f"desired status mismatch (desired={finding.expected.value}, "
            f"assessed={target})"
        )
    return None


def _classify_initialization_target(
    issue_number: int,
    *,
    issue_labels: tuple[str, ...],
    ctx: CycleContext,
    initial_scan: ConsistencyScanResult,
) -> tuple[str | None, str]:
    target, reason = _assessed_target(issue_number, issue_labels, ctx)
    if target is None:
        return None, reason
    mismatch = _verify_missing_finding(str(issue_number), target, initial_scan)
    if mismatch is not None:
        return None, mismatch
    return target, reason


def _pending_status_intents_by_subject(
    config: DispatcherConfig,
) -> dict[str, tuple[Any, ...]]:
    try:
        pending = IntentJournal(status_intent_journal_path(config)).pending(
            now=datetime.now(UTC)
        )
    except Exception:  # noqa: BLE001 - unreadable journal fails closed via guard below
        return {}
    grouped: dict[str, list[Any]] = {}
    for intent in pending:
        if intent.subject_id is not None:
            grouped.setdefault(intent.subject_id, []).append(intent)
    return {subject_id: tuple(items) for subject_id, items in grouped.items()}


def _has_blocking_pending_intent(
    issue_number: int,
    target_label: str,
    pending_by_subject: Mapping[str, tuple[Any, ...]],
) -> bool:
    matches = pending_by_subject.get(str(issue_number), ())
    if not matches:
        return False
    if len(matches) != 1:
        return True
    intent = matches[0]
    suffix = f":{COMMAND_ADD_LABEL}:{PRIMARY_STATUS_MISSING}"
    if not str(intent.operation).endswith(suffix):
        return True
    expected_values = tuple(
        change.value
        for change in intent.expected_changes
        if change.subject_id == str(issue_number) and isinstance(change.value, str)
    )
    return expected_values != (target_label,)


def _evaluate_candidates(
    candidates: list[Any],
    *,
    ctx: CycleContext,
    run_state: RunState,
    config: DispatcherConfig,
    initial_scan: ConsistencyScanResult,
    mutation_blocked: Callable[[RunState, int], bool],
) -> tuple[dict[int, StatusInitializationEvent], dict[int, str], dict[int, str]]:
    tasks_by_issue = {task.issue_number: task for task in ctx.tasks()}
    pending_by_subject = _pending_status_intents_by_subject(config)
    events: dict[int, StatusInitializationEvent] = {}
    allowed_targets: dict[int, str] = {}
    planned_reasons: dict[int, str] = {}
    for issue in candidates:
        num = issue.number
        guard = _initialization_guard_reason(
            num,
            ctx=ctx,
            run_state=run_state,
            tasks_by_issue=tasks_by_issue,
            mutation_blocked=mutation_blocked,
        )
        if guard is not None:
            events[num] = StatusInitializationEvent(
                issue_number=num, target_label=None, result="skipped", reason=guard
            )
            continue
        target, reason = _classify_initialization_target(
            num, issue_labels=tuple(issue.labels), ctx=ctx, initial_scan=initial_scan
        )
        if target is None:
            events[num] = StatusInitializationEvent(
                issue_number=num, target_label=None, result="skipped", reason=reason
            )
            continue
        if _has_blocking_pending_intent(num, target, pending_by_subject):
            events[num] = StatusInitializationEvent(
                issue_number=num,
                target_label=target,
                result="skipped",
                reason="live status transition intent exists",
            )
            continue
        allowed_targets[num] = target
        planned_reasons[num] = reason
    return events, allowed_targets, planned_reasons


def _record_applied_results(
    boundary_report: ConsistencyCycleReport,
    allowed_targets: Mapping[int, str],
    planned_reasons: Mapping[int, str],
    events: dict[int, StatusInitializationEvent],
) -> None:
    results_by_issue: dict[int, RepairResult] = {}
    for repair_pass in boundary_report.repair_passes:
        for result in repair_pass.results:
            cmd_issue = _command_issue_number(result.command)
            if cmd_issue is not None:
                results_by_issue[cmd_issue] = result
    for num, target in allowed_targets.items():
        res = results_by_issue.get(num)
        if res is None:
            events[num] = StatusInitializationEvent(
                issue_number=num,
                target_label=target,
                result="skipped",
                reason="fresh observation no longer requires initialization",
            )
        elif res.status is RepairStatus.APPLIED:
            events[num] = StatusInitializationEvent(
                issue_number=num,
                target_label=target,
                result="applied",
                reason=planned_reasons[num],
            )
        elif res.status is RepairStatus.FAILED or any(
            "verification failed" in diag for diag in res.diagnostics
        ):
            diag = "; ".join(res.diagnostics) or "status repair failed"
            events[num] = StatusInitializationEvent(
                issue_number=num, target_label=target, result="failed", reason=diag
            )
        else:
            diag = "; ".join(res.diagnostics) or "fresh preconditions did not hold"
            events[num] = StatusInitializationEvent(
                issue_number=num, target_label=target, result="skipped", reason=diag
            )


@dataclass(frozen=True, slots=True)
class StatusInitializationDeps:
    """Boundary adapters injected from consistency_adapters to avoid import cycles."""

    add_report: Callable[[ConsistencyCycleReport], None]
    cached_adapter: Any
    fresh_adapter: Any
    supervisor_factory: Callable[..., ConsistencySupervisor]
    executor: Any
    mutation_blocked: Callable[[RunState, int], bool] = completion_mutation_blocked


def _apply_initializations(
    initial_scan: ConsistencyScanResult,
    allowed_targets: Mapping[int, str],
    planned_reasons: Mapping[int, str],
    events: dict[int, StatusInitializationEvent],
    *,
    parent_issue_number: int | None,
    deps: StatusInitializationDeps,
) -> None:
    init_planner = build_status_initialization_planner(
        allowed_targets, parent_issue_number=parent_issue_number
    )
    init_supervisor = deps.supervisor_factory(repair_planner=init_planner)
    filtered_scan = type(initial_scan)(
        boundary=initial_scan.boundary,
        kind=initial_scan.kind,
        report=initial_scan.report,
        unknown_facts=initial_scan.unknown_facts,
        repair_candidates=init_planner(initial_scan.report),
        state_changes=initial_scan.state_changes,
        diagnostics=initial_scan.diagnostics,
    )
    init_supervisor.repair_until_stable(
        filtered_scan,
        observer=deps.fresh_adapter,
        deriver=deps.fresh_adapter,
        executor=deps.executor,
        allowlist=(PRIMARY_STATUS_MISSING,),
        max_passes=1,
    )
    boundary_report = init_supervisor.cycle_report(mode=ConsistencyMode.REPAIR)
    deps.add_report(boundary_report)
    _record_applied_results(boundary_report, allowed_targets, planned_reasons, events)


def run_status_initialization_boundary(
    *,
    issues: IssuesByStatus,
    run_state: RunState,
    ctx: CycleContext,
    config: DispatcherConfig,
    conflicting_issue_numbers: frozenset[int],
    deps: StatusInitializationDeps,
) -> list[StatusInitializationEvent]:
    candidates = _initialization_candidates(
        issues,
        parent_issue_number=config.parent_issue_number,
        conflicting_issue_numbers=conflicting_issue_numbers,
    )
    if not candidates:
        return []
    supervisor = deps.supervisor_factory()
    initial_scan = supervisor.full_scan(
        "status-primary-initialization",
        observer=deps.cached_adapter,
        deriver=deps.cached_adapter,
    )
    events, allowed_targets, planned_reasons = _evaluate_candidates(
        candidates,
        ctx=ctx,
        run_state=run_state,
        config=config,
        initial_scan=initial_scan,
        mutation_blocked=deps.mutation_blocked,
    )
    if not config.apply or not allowed_targets:
        for num, target in allowed_targets.items():
            events[num] = StatusInitializationEvent(
                issue_number=num,
                target_label=target,
                result="planned",
                reason=planned_reasons[num],
            )
        deps.add_report(supervisor.cycle_report(mode=ConsistencyMode.REPAIR))
        return [events[num] for num in sorted(events)]

    _apply_initializations(
        initial_scan,
        allowed_targets,
        planned_reasons,
        events,
        parent_issue_number=config.parent_issue_number,
        deps=deps,
    )
    return [events[num] for num in sorted(events)]
