"""Execute supervisor-selected typed status repair commands."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import yaml

from orchestune.consistency.intents import IntentJournal
from orchestune.consistency.invariants.status import (
    PROMOTION_HOLD_LABELS,
    primary_status_labels,
)
from orchestune.consistency.models import (
    ConsistencyScope,
    DesiredFact,
    IntentStatus,
    RepairCommand,
    RepairResult,
    RepairStatus,
    TransitionIntent,
)
from orchestune.consistency.repairs.status import (
    COMMAND_ADD_LABEL,
    COMMAND_REMOVE_LABEL,
    COMMAND_TRANSITION_LABEL,
)
from orchestune.consistency.vocabulary import DESIRED_STATUS_LABEL
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.reporting.promotion import (
    PromotionReportJournal,
    PromotionReportRecord,
    is_reportable_promotion,
    promotion_report_journal_path,
)
from orchestune.dispatch.scoring import Task
from orchestune.dispatch.status_dependency_policy import dependencies_completed
from orchestune.dispatch.status_repair_dependencies import (
    CompletionEvidenceView,
    FreshDependencyEvaluation,
    evaluate_fresh_dependencies,
    task_lifecycle,
)
from orchestune.issue_parsing import FOOTPRINT_BLOCK_PATTERN
from orchestune.labels import StatusLabel
from orchestune.ledger.completion_reservations import completion_mutation_blocked_fresh
from orchestune.ledger.run_state import RunState
from orchestune.ledger.status_labels import transition_status_label
from orchestune.ledger.status_machine import (
    is_allowed,
    status_repair_preserves_protection,
)
from orchestune.outcome_record import OutcomeRecord, parse_from_comments

_STATUS_REPAIR_OPERATION = "supervisor-status-repair"
_LOGGER = logging.getLogger(__name__)


def _warn_illegal_transition(command: RepairCommand, labels: tuple[str, ...]) -> None:
    primary = primary_status_labels(labels)
    target = _expected_label(command)
    if command.code != COMMAND_TRANSITION_LABEL or len(primary) != 1:
        return
    if target not in primary_status_labels((target,) if target is not None else ()):
        return
    if not is_allowed(primary[0], target):
        _LOGGER.warning(
            "status.repair-illegal-transition issue=%s command=%s source=%s target=%s",
            command.subject_id,
            command.code,
            primary[0],
            target,
        )


def _repair_guard_holds(command: RepairCommand, labels: tuple[str, ...]) -> bool:
    target = _expected_label(command)
    if target == StatusLabel.QUEUED and any(
        label in labels for label in PROMOTION_HOLD_LABELS
    ):
        return False
    if not status_repair_preserves_protection(labels, target):
        return False
    # The rollback exception applies only to a removal of done, never a transition.
    primary = primary_status_labels(labels)
    if StatusLabel.DONE in primary and target == StatusLabel.QUEUED:
        return (
            command.code == COMMAND_REMOVE_LABEL
            and _parameters(command).get("label") == StatusLabel.DONE
        )
    # A handmade removal must not remove the retained/protected target.
    return (
        command.code != COMMAND_REMOVE_LABEL
        or _parameters(command).get("label") != target
    )


@dataclass(frozen=True, slots=True)
class VerifiedStatusTransition:
    """A status transition proven by live state and a verified intent journal."""

    issue_number: int
    before_labels: tuple[str, ...]
    verified_labels: tuple[str, ...]
    intent_id: str


@dataclass(frozen=True, slots=True)
class StatusRepairVerification:
    """An intent a later cycle verified, with the status it had before that.

    ``previous_status`` is read before the journal moves the intent on, so a
    ``PLANNED`` intent (applied by someone else) is not mistaken for ours.
    """

    intent: TransitionIntent
    previous_status: IntentStatus
    verified_labels: tuple[str, ...]


def status_intent_journal_path(config: DispatcherConfig) -> Path:
    """Keep transition intents beside the run-state file under a stable name."""
    return Path(config.run_state_path).with_suffix(".status-intents.json")


def _parameters(command: RepairCommand) -> dict[str, object]:
    return dict(command.parameters)


def _finding_code(command: RepairCommand) -> str | None:
    value = _parameters(command).get("finding_code")
    return value if isinstance(value, str) else None


def _retained_label(command: RepairCommand) -> str | None:
    prefix = "retains-primary-status:"
    return next(
        (
            precondition.removeprefix(prefix)
            for precondition in command.preconditions
            if precondition.startswith(prefix)
        ),
        None,
    )


def _expected_label(command: RepairCommand) -> str | None:
    parameters = _parameters(command)
    if command.code == COMMAND_ADD_LABEL:
        value = parameters.get("label")
    elif command.code == COMMAND_TRANSITION_LABEL:
        value = parameters.get("new_label")
    else:
        value = _retained_label(command)
    return value if isinstance(value, str) else None


def is_reportable_promotion_command(command: RepairCommand) -> bool:
    """Whether executing ``command`` records a promotion report (#1296)."""
    return is_reportable_promotion(
        f"{_STATUS_REPAIR_OPERATION}:{command.code}:{_finding_code(command) or 'unknown'}",
        _expected_label(command),
    )


def _new_intent(command: RepairCommand, now: datetime) -> TransitionIntent:
    expected = _expected_label(command)
    assert command.subject_id is not None and expected is not None
    finding_code = _finding_code(command) or "unknown"
    return TransitionIntent(
        intent_id=f"status-{command.subject_id}-{uuid4().hex}",
        scope=ConsistencyScope.TASK,
        subject_id=command.subject_id,
        operation=f"{_STATUS_REPAIR_OPERATION}:{command.code}:{finding_code}",
        created_at=now,
        status=IntentStatus.PLANNED,
        expected_changes=(
            DesiredFact(
                name=DESIRED_STATUS_LABEL,
                value=expected,
                scope=ConsistencyScope.TASK,
                subject_id=command.subject_id,
                reason=f"execute {command.idempotency_key}",
            ),
        ),
    )


def _intent_expected_label(intent: TransitionIntent) -> str | None:
    matches = tuple(
        change.value
        for change in intent.expected_changes
        if change.scope is ConsistencyScope.TASK
        and change.subject_id == intent.subject_id
        and change.name == DESIRED_STATUS_LABEL
        and isinstance(change.value, str)
    )
    return matches[0] if len(matches) == 1 else None


def _precondition_holds(
    precondition: str,
    *,
    labels: tuple[str, ...],
    dependencies_declared: bool,
    dependencies_resolved: bool,
    unresolved_dependencies: bool = False,
    parent_number: int | None = None,
    has_current_blocked_outcome: bool | None = None,
) -> bool:
    primary = primary_status_labels(labels)
    if precondition in {"finding-certainty:known", "issue-open"}:
        return True
    if precondition == "absent-primary-status":
        return not primary
    if precondition == "dependencies-declared":
        return dependencies_declared
    if precondition == "dependencies-resolved":
        return dependencies_resolved
    if precondition == "dependencies-unresolved":
        return not dependencies_resolved
    if precondition == "no-unresolved-dependencies":
        return not unresolved_dependencies
    if precondition.startswith("parent-issue:"):
        raw = precondition.removeprefix("parent-issue:")
        return raw.isdigit() and parent_number == int(raw)
    if precondition == "no-promotion-hold":
        return not any(label in labels for label in PROMOTION_HOLD_LABELS)
    if precondition == "no-current-blocked-outcome":
        return has_current_blocked_outcome is False
    if precondition.startswith("holds-primary-status:"):
        return precondition.removeprefix("holds-primary-status:") in primary
    if precondition.startswith("retains-primary-status:"):
        return precondition.removeprefix("retains-primary-status:") in primary
    return False


def _load_blocked_outcome(
    forge: Any, issue_number: int
) -> tuple[OutcomeRecord | None, str | None]:
    list_comments = getattr(forge, "list_all_issue_comments", None)
    if not callable(list_comments):
        list_comments = getattr(forge, "list_comments", None)
    if not callable(list_comments):
        return None, "forge comment listing method unavailable"
    try:
        comments = list_comments(issue_number)
    except Exception as exc:  # noqa: BLE001 - boundary: Forge/YAML read failures prevent status repair and return a diagnostic
        return None, f"failed to fetch issue comments: {exc}"
    outcome = parse_from_comments(comments)
    if outcome is None or outcome.result != "blocked":
        return None, None
    return outcome, None


def _load_issue_claim(forge: Any, issue_number: int) -> tuple[str | None, str | None]:
    get_issue = getattr(forge, "get_issue", None)
    if not callable(get_issue):
        return None, "forge get_issue method unavailable"
    try:
        issue = get_issue(issue_number)
    except Exception as exc:  # noqa: BLE001 - boundary: Forge/YAML read failures prevent status repair and return a diagnostic
        return None, f"failed to fetch issue: {exc}"
    if issue is None:
        return None, "issue record unavailable"

    match = FOOTPRINT_BLOCK_PATTERN.search(issue.body)
    if not match:
        return None, "blocked Outcome found but footprint block missing from issue"

    try:
        data = yaml.safe_load(match[1])
    except Exception as exc:  # noqa: BLE001 - boundary: Forge/YAML read failures prevent status repair and return a diagnostic
        return None, f"blocked Outcome found but footprint YAML parsing failed: {exc}"

    if not isinstance(data, dict):
        return None, "blocked Outcome found but footprint block is not a mapping"

    claim_id = data.get("claim_id")
    if claim_id is None:
        return None, "blocked Outcome found but footprint has no claim_id"

    return str(claim_id), None


def _inspect_blocked_outcome(
    task: Task,
    config: DispatcherConfig,
) -> tuple[bool, str | None]:
    forge = config.resolved_forge
    outcome, outcome_err = _load_blocked_outcome(forge, task.issue_number)
    if outcome_err is not None:
        return True, outcome_err
    if outcome is None:
        return False, None

    claim_id, issue_err = _load_issue_claim(forge, task.issue_number)
    if issue_err is not None:
        return True, issue_err

    if outcome.claim_id is None:
        return True, "blocked Outcome found but it has no claim_id"

    if claim_id == str(outcome.claim_id):
        return (
            True,
            f"current blocked Outcome: reason={outcome.reason}, claim_id={outcome.claim_id}",
        )

    return False, None


def _fresh_preconditions_hold(
    command: RepairCommand,
    task: Task,
    tasks_by_issue: Mapping[int, Task],
    completion_evidence: CompletionEvidenceView,
    config: DispatcherConfig,
) -> tuple[FreshDependencyEvaluation | None, str | None]:
    evaluation = evaluate_fresh_dependencies(
        task,
        tasks_by_issue,
        completion_evidence=completion_evidence,
        forge=config.resolved_forge,
    )
    if evaluation is None:
        return None, None
    labels = tuple(evaluation.task.status_labels)
    _warn_illegal_transition(command, labels)
    if evaluation.task.issue_state.upper() != "OPEN" or not _repair_guard_holds(
        command, labels
    ):
        return None, None

    dependencies_declared = not evaluation.dependencies.is_empty
    dependencies_resolved = dependencies_completed(evaluation.assessment)
    unresolved_dependencies = bool(evaluation.assessment.unresolved)

    for precondition in command.preconditions:
        if precondition == "no-current-blocked-outcome":
            continue
        if not _precondition_holds(
            precondition,
            labels=labels,
            dependencies_declared=dependencies_declared,
            dependencies_resolved=dependencies_resolved,
            unresolved_dependencies=unresolved_dependencies,
            parent_number=evaluation.task.parent_number,
        ):
            return None, None

    if "no-current-blocked-outcome" in command.preconditions:
        has_blocked, diag = _inspect_blocked_outcome(evaluation.task, config)
        if not _precondition_holds(
            "no-current-blocked-outcome",
            labels=labels,
            dependencies_declared=dependencies_declared,
            dependencies_resolved=dependencies_resolved,
            has_current_blocked_outcome=has_blocked,
        ):
            return None, diag

    return evaluation, None


def _apply_command(
    command: RepairCommand,
    task: Task,
    intent: TransitionIntent,
    journal: IntentJournal,
    config: DispatcherConfig,
) -> None:
    parameters = _parameters(command)
    if command.code == COMMAND_TRANSITION_LABEL:
        new_label = parameters["new_label"]
        old_labels = parameters["old_labels"]
        assert isinstance(new_label, str) and isinstance(old_labels, tuple)

        def mark_applied() -> None:
            journal.mark_applied(intent.intent_id)

        transition_status_label(
            config.resolved_forge,
            task.issue_number,
            new_label,
            tuple(label for label in old_labels if isinstance(label, str)),
            on_label_added=mark_applied,
        )
        return
    label = parameters.get("label")
    assert isinstance(label, str)
    if command.code == COMMAND_ADD_LABEL:
        config.resolved_forge.add_label(task.issue_number, label)
    else:
        config.resolved_forge.remove_label(task.issue_number, label)
    journal.mark_applied(intent.intent_id)


def _verified_status_labels(
    issue_number: int, expected_label: str, config: DispatcherConfig
) -> tuple[str, ...] | None:
    issue_state, raw_labels = config.resolved_forge.get_issue_state_and_labels(
        issue_number
    )
    if issue_state.upper() != "OPEN":
        return None
    labels = tuple(raw_labels)
    return labels if primary_status_labels(labels) == (expected_label,) else None


def _register_promotion_report(
    config: DispatcherConfig,
    intent: TransitionIntent,
    verified_labels: tuple[str, ...],
    *,
    subtask_id: str | None,
    recovered: bool,
    observed_at: datetime,
) -> None:
    """Persist the unreported promotion; raises so the intent stays unverified."""
    PromotionReportJournal(promotion_report_journal_path(config)).register(
        PromotionReportRecord(
            intent_id=intent.intent_id,
            issue_number=int(intent.subject_id or ""),
            subtask_id=subtask_id,
            verified_labels=verified_labels,
            verified_at=observed_at.isoformat(),
            recovered=recovered,
        )
    )


def _register_if_ours(
    config: DispatcherConfig,
    intent: TransitionIntent,
    expected: str | None,
    labels: tuple[str, ...],
    observed_at: datetime,
) -> None:
    """Record a promotion this process applied (``APPLIED``); ``PLANNED`` is not ours."""
    if intent.status is IntentStatus.APPLIED and is_reportable_promotion(
        intent.operation, expected
    ):
        _register_promotion_report(
            config,
            intent,
            labels,
            subtask_id=None,
            recovered=True,
            observed_at=observed_at,
        )


def reconcile_status_repair_intents(
    config: DispatcherConfig, *, now: datetime | None = None
) -> tuple[StatusRepairVerification, ...]:
    """Settle pending status Intents whose expected live state already exists.

    A promotion that this process applied (``APPLIED``) is recorded as an
    unreported promotion before the intent becomes ``VERIFIED``, so the cycle
    that verifies it late still reports it (#1296).
    """
    if not config.apply:
        return ()
    observed_at = datetime.now(UTC) if now is None else now
    journal = IntentJournal(status_intent_journal_path(config))
    try:
        pending = journal.pending(now=observed_at)
    except Exception:  # noqa: BLE001 - leave unreadable journal for a later cycle
        return ()

    verified: list[StatusRepairVerification] = []
    for intent in pending:
        expected = _intent_expected_label(intent)
        try:
            issue_number = int(intent.subject_id or "")
            if completion_mutation_blocked_fresh(
                RunState(), issue_number, config.run_state_path
            ):
                continue
            labels = (
                None
                if expected is None
                else _verified_status_labels(issue_number, expected, config)
            )
            if labels is None:
                continue
            previous = intent.status
            _register_if_ours(config, intent, expected, labels, observed_at)
            if previous is IntentStatus.PLANNED:
                journal.mark_applied(intent.intent_id)
            verified.append(
                StatusRepairVerification(
                    intent=journal.mark_verified(intent.intent_id),
                    previous_status=previous,
                    verified_labels=labels,
                )
            )
        except Exception as error:  # noqa: BLE001 - retry live verification next cycle
            _LOGGER.warning("swallowed broad exception: %s", error)
            continue
    return tuple(verified)


def _finalize_applied_transition(
    config: DispatcherConfig,
    current: TransitionIntent,
    command: RepairCommand,
    fresh_task: Task,
    verified_labels: tuple[str, ...],
    expected: str | None,
    journal: IntentJournal,
    now: datetime,
) -> None:
    journal.mark_applied(current.intent_id)
    if is_reportable_promotion(current.operation, expected):
        # #1343: only the promotion command re-checks the dependencies now.
        # Another command (a conflict cleanup) finishes an earlier promotion.
        _register_promotion_report(
            config,
            current,
            verified_labels,
            subtask_id=fresh_task.subtask_id or None,
            recovered=not is_reportable_promotion_command(command),
            observed_at=now,
        )
    journal.mark_verified(current.intent_id)


def _execute(
    command: RepairCommand,
    task: Task,
    tasks_by_issue: Mapping[int, Task],
    completion_evidence: CompletionEvidenceView,
    config: DispatcherConfig,
    journal: IntentJournal,
    now: datetime,
    intent: TransitionIntent | None = None,
) -> tuple[VerifiedStatusTransition | None, str | None]:
    fresh, diagnostic = _fresh_preconditions_hold(
        command,
        task,
        tasks_by_issue,
        completion_evidence,
        config,
    )
    if fresh is None:
        return None, diagnostic
    current = intent or journal.plan(_new_intent(command, now))
    _apply_command(command, fresh.task, current, journal, config)
    expected = _intent_expected_label(current)
    verified_labels = (
        None
        if expected is None
        else _verified_status_labels(fresh.task.issue_number, expected, config)
    )
    if verified_labels is None:
        return None, "post-write verification failed"
    _finalize_applied_transition(
        config, current, command, fresh.task, verified_labels, expected, journal, now
    )
    return (
        VerifiedStatusTransition(
            issue_number=fresh.task.issue_number,
            before_labels=tuple(fresh.task.status_labels),
            verified_labels=verified_labels,
            intent_id=current.intent_id,
        ),
        None,
    )


def _repair_subject_task(
    command: RepairCommand, tasks_by_issue: Mapping[int, Task]
) -> Task | None:
    if command.subject_id is None:
        return None
    try:
        return tasks_by_issue.get(int(command.subject_id or "0"))
    except ValueError:
        return None


def _matching_pending_intent(
    command: RepairCommand, pending: Iterable[TransitionIntent]
) -> TransitionIntent | None:
    exact_suffix = f":{command.code}:{_finding_code(command) or 'unknown'}"

    def resumable(candidate: TransitionIntent) -> bool:
        exact_command = candidate.operation.endswith(exact_suffix)
        interrupted_transition = (
            f":{COMMAND_TRANSITION_LABEL}:" in f":{candidate.operation}:"
            and command.code == COMMAND_REMOVE_LABEL
        )
        return exact_command or interrupted_transition

    matches = tuple(
        candidate
        for candidate in pending
        if candidate.subject_id == command.subject_id
        and _intent_expected_label(candidate) == _expected_label(command)
        and resumable(candidate)
    )
    return matches[0] if len(matches) == 1 else None


def _failed_repair_result(command: RepairCommand, exc: Exception) -> RepairResult:
    detail = str(exc).strip()
    diagnostic = f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
    return RepairResult(
        command=command,
        status=RepairStatus.FAILED,
        diagnostics=(diagnostic,),
    )


def _status_command_preflight(
    command: RepairCommand,
    tasks_by_issue: Mapping[int, Task],
    config: DispatcherConfig,
) -> RepairResult | None:
    if command.code not in {
        COMMAND_ADD_LABEL,
        COMMAND_REMOVE_LABEL,
        COMMAND_TRANSITION_LABEL,
    }:
        return RepairResult(
            command=command,
            status=RepairStatus.FAILED,
            diagnostics=(f"unsupported status repair command: {command.code}",),
        )
    if not config.apply:
        task = _repair_subject_task(command, tasks_by_issue)
        diagnostic = None
        if task is not None and "no-current-blocked-outcome" in command.preconditions:
            has_blocked, diag = _inspect_blocked_outcome(task, config)
            if has_blocked:
                diagnostic = diag
        diagnostics = (diagnostic,) if diagnostic else ()
        return RepairResult(
            command=command, status=RepairStatus.SKIPPED, diagnostics=diagnostics
        )
    if _repair_subject_task(command, tasks_by_issue) is None:
        return RepairResult(
            command=command,
            status=RepairStatus.SKIPPED,
            diagnostics=("repair subject is not an observed task",),
        )
    return None


def _execute_with_pending_intent(
    command: RepairCommand,
    task: Task,
    tasks_by_issue: Mapping[int, Task],
    completion_evidence: CompletionEvidenceView,
    config: DispatcherConfig,
    observed_at: datetime,
    on_verified: Callable[[VerifiedStatusTransition], None] | None,
) -> RepairResult:
    journal = IntentJournal(status_intent_journal_path(config))
    pending = journal.pending(now=observed_at)
    intent = _matching_pending_intent(command, pending)
    if intent is None and any(
        candidate.subject_id == command.subject_id for candidate in pending
    ):
        return RepairResult(
            command=command,
            status=RepairStatus.SKIPPED,
            diagnostics=("another live status transition covers this subject",),
        )
    try:
        evidence, diagnostic = _execute(
            command,
            task,
            tasks_by_issue,
            completion_evidence,
            config,
            journal,
            observed_at,
            intent,
        )
        if evidence is not None and on_verified is not None:
            on_verified(evidence)
    except Exception as exc:  # noqa: BLE001 - retain the Intent for restart
        return _failed_repair_result(command, exc)
    default_diagnostic = (
        diagnostic or "fresh status repair guard or live verification did not hold"
    )
    return RepairResult(
        command=command,
        status=RepairStatus.APPLIED if evidence is not None else RepairStatus.SKIPPED,
        diagnostics=() if evidence is not None else (default_diagnostic,),
    )


def execute_status_repair_command(
    command: RepairCommand,
    tasks_by_issue: Mapping[int, Task],
    *,
    completion_evidence: CompletionEvidenceView,
    config: DispatcherConfig,
    now: datetime | None = None,
    on_verified: Callable[[VerifiedStatusTransition], None] | None = None,
) -> RepairResult:
    """Execute one supervisor-selected command through live safeguards."""
    if str(command.subject_id or "").isdigit() and completion_mutation_blocked_fresh(
        RunState(), int(command.subject_id or "0"), config.run_state_path
    ):
        return RepairResult(
            command=command,
            status=RepairStatus.SKIPPED,
            diagnostics=("unfinished completion reservation",),
        )
    preflight = _status_command_preflight(command, tasks_by_issue, config)
    if preflight is not None:
        return preflight
    task = _repair_subject_task(command, tasks_by_issue)
    assert task is not None
    observed_at = datetime.now(UTC) if now is None else now
    return _execute_with_pending_intent(
        command,
        task,
        tasks_by_issue,
        completion_evidence,
        config,
        observed_at,
        on_verified,
    )


__all__ = [
    "StatusRepairVerification",
    "VerifiedStatusTransition",
    "execute_status_repair_command",
    "is_reportable_promotion_command",
    "reconcile_status_repair_intents",
    "status_intent_journal_path",
    "task_lifecycle",
]
