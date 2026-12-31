"""Read-only guidance shared by status, workflow next, and local execution.

The types depend only on the standard library. They do not decide state,
start a process, or record completion.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class EvidenceState(StrEnum):
    """How fresh the observation behind a guidance line is."""

    CURRENT = "current"
    STALE = "stale"
    UNAVAILABLE = "unavailable"


class NextOwner(StrEnum):
    """Who can move the work from the observation that was just read."""

    ENGINE = "engine"
    USER = "user"
    AGENT = "agent"
    UNKNOWN = "unknown"
    NONE = "none"


class ProgressOutlook(StrEnum):
    """Whether the work proceeds on its own, and under what limit."""

    IN_PROGRESS = "in_progress"
    CONDITIONAL = "conditional"
    MANUAL = "manual"
    UNKNOWN = "unknown"
    TERMINAL = "terminal"


@dataclass(frozen=True, kw_only=True)
class GuidanceAction:
    """One displayed candidate. ``argv`` is executable only when complete."""

    description: str
    argv: tuple[str, ...] | None = None
    preconditions: tuple[str, ...] = ()
    references: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class OperatorGuidance:
    """One human reading of an existing observation. Not a new decision."""

    target: str
    stage: str
    reason_codes: tuple[str, ...]
    explanation: str
    next_owner: NextOwner
    progress: ProgressOutlook
    progress_condition: str | None
    actions: tuple[GuidanceAction, ...]
    references: tuple[str, ...]
    evidence_state: EvidenceState
    evidence_note: str


def _layer2_next_commands(pr: int, phase: str, esc_reason: str, op_status: str) -> str:
    status_cmd = f"orchestune review status --pr {pr}"
    if phase == "escalated":
        if esc_reason == "invalidation_unconfirmed":
            return (
                f"{status_cmd} (old fix operation is unsettled; verify termination "
                "and restore the trusted SemanticFixResultV1 result before "
                "invalidation; push any fix commit to "
                "integration/semantic-fix/<operation_id>; "
                "retry/override alone cannot clear this hold)"
            )
        retry_cmd = f'orchestune review retry --pr {pr} --reason "<why>" --apply'
        if "fix_provider_unavailable" in esc_reason or "unsafe" in esc_reason:
            return (
                f"{status_cmd} (next: re-run with --allow-unsafe-agent-execution "
                f"or fix manually, then run `{retry_cmd}`)"
            )
        override_cmd = f'orchestune review override --pr {pr} --reason "<why>" --apply'
        return f"{status_cmd} (retry: `{retry_cmd}`, or override: `{override_cmd}`)"
    if phase == "fix_in_progress" and op_status == "indeterminate":
        return (
            f"{status_cmd} (inspect PR/fix branch or re-run with "
            "--allow-unsafe-agent-execution)"
        )
    return status_cmd


def _positive_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _non_negative_number(value: Any) -> int | float | None:
    if isinstance(value, int | float) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def build_semantic_review_pending_details(report: Mapping[str, Any]) -> dict[str, Any]:
    """Build structured explanation fields for semantic_review_pending (#2671)."""
    phase = (
        str(report.get("semantic_review_phase") or "review_pending").strip()
        or "review_pending"
    )
    op_status = str(report.get("semantic_operation_status") or "").strip()
    dispatch_mode = str(report.get("dispatch_mode") or "").strip()
    not_dispatched_reason = str(report.get("not_dispatched_reason") or "").strip()
    if not not_dispatched_reason:
        if dispatch_mode == "integrate-only":
            not_dispatched_reason = (
                "integrate-only mode does not dispatch semantic fix workers"
            )
        elif op_status in {"reserved", "dispatching", "running"}:
            not_dispatched_reason = f"fix operation already {op_status}"
        elif op_status == "indeterminate":
            not_dispatched_reason = "previous fix operation status is indeterminate"
        elif phase == "ci_verification":
            not_dispatched_reason = "waiting for CI verification to complete"
        else:
            not_dispatched_reason = "awaiting next semantic review dispatch cycle"

    if dispatch_mode == "integrate-only":
        waiting_on = NextOwner.USER.value
        next_action = (
            "run dispatch with semantic review enabled or complete review manually"
        )
    elif op_status == "indeterminate":
        waiting_on = NextOwner.USER.value
        next_action = (
            "inspect PR/fix branch or re-run with --allow-unsafe-agent-execution"
        )
    elif phase in {"ci_verification", "review_pending", "not_started"}:
        waiting_on = NextOwner.ENGINE.value
        next_action = (
            "progresses automatically on the next cycle once checks/review complete"
        )
    elif phase == "fix_in_progress":
        waiting_on = NextOwner.AGENT.value
        next_action = "wait for active fix operation or inspect idle timeout"
    else:
        waiting_on = NextOwner.UNKNOWN.value
        next_action = "inspect semantic review status"

    return {
        "phase": phase,
        "not_dispatched_reason": not_dispatched_reason,
        "waiting_on": waiting_on,
        "next_action": next_action,
    }


def build_fix_in_progress_details(report: Mapping[str, Any]) -> dict[str, Any]:
    """Build structured liveness fields for fix_in_progress (#2671)."""
    operation_id = (
        str(
            report.get("operation_id") or report.get("semantic_operation_id") or ""
        ).strip()
        or "unknown"
    )
    started_at = (
        str(report.get("phase_started_at") or report.get("started_at") or "").strip()
        or "unknown"
    )
    last_activity = (
        str(
            report.get("last_progress_at") or report.get("last_activity_at") or ""
        ).strip()
        or "unknown"
    )
    finding_count = _non_negative_number(report.get("finding_count"))
    remaining = _non_negative_number(report.get("idle_timeout_remaining_seconds"))
    if remaining is None:
        timeout = _non_negative_number(report.get("fix_idle_timeout_seconds"))
        elapsed = _non_negative_number(report.get("idle_elapsed_seconds"))
        if timeout is not None and elapsed is not None:
            remaining = max(0, timeout - elapsed)
    return {
        "operation_id": operation_id,
        "started_at": started_at,
        "last_activity_at": last_activity,
        "finding_count": finding_count,
        "idle_timeout_remaining_seconds": remaining,
    }


def format_layer2_review_gate_guidance(report: Mapping[str, Any]) -> str | None:
    """Format a concise operator guidance line for Layer-2 review gate blocks."""
    pr = _positive_int(report.get("integration_pr_number"))
    if pr is None:
        return None
    phase = report.get("semantic_review_phase")
    esc_reason = report.get("escalation_reason")
    op_status = report.get("semantic_operation_status")
    status = str(report.get("status") or "").strip()
    phase_str = phase.strip() if isinstance(phase, str) else ""
    esc_str = esc_reason.strip() if isinstance(esc_reason, str) else ""
    op_str = op_status.strip() if isinstance(op_status, str) else ""
    error = report.get("error")
    err_line = (
        error.strip().splitlines()[0]
        if isinstance(error, str) and error.strip()
        else ""
    )
    parts = [f"pr=#{pr}"]
    if phase_str:
        parts.append(f"phase={phase_str}")
    reason = esc_str or op_str or err_line
    if reason:
        parts.append(f"reason={reason}")
    if esc_str and op_str and op_str != esc_str:
        parts.append(f"op={op_str}")
    if status == "semantic_review_pending" or phase_str == "review_pending":
        pending = build_semantic_review_pending_details(report)
        parts.append(f"waiting_on={pending['waiting_on']}")
        parts.append(f"why={pending['not_dispatched_reason']}")
        parts.append(f"next={pending['next_action']}")
    if phase_str == "fix_in_progress":
        fix = build_fix_in_progress_details(report)
        if fix["operation_id"] != "unknown":
            parts.append(f"operation={fix['operation_id']}")
        if fix["started_at"] != "unknown":
            parts.append(f"started={fix['started_at']}")
        if fix["last_activity_at"] != "unknown":
            parts.append(f"last_activity={fix['last_activity_at']}")
        if fix["finding_count"] is not None:
            parts.append(f"findings={fix['finding_count']}")
        if fix["idle_timeout_remaining_seconds"] is not None:
            parts.append(f"idle_remaining={fix['idle_timeout_remaining_seconds']}s")
    commands = _layer2_next_commands(pr, phase_str, esc_str, op_str)
    return f"{' '.join(parts)}; run: {commands}"


_INTEGRATOR_WARNING_STATUSES = frozenset(
    {
        "execution_cleanup_failed",
        "execution_retry_exhausted",
        "execution_indeterminate",
    }
)
_SEMANTIC_WARNING_STATUSES = frozenset(
    {"held", "escalated", "state_unreadable", "invalidated", "error"}
)


def format_integrator_warning_guidance(
    report: Mapping[str, Any], *, parent: int | None = None
) -> str | None:
    """Format next-step guidance for non-review-gate Integrator warning statuses."""
    status = str(report.get("status") or "")
    if status not in _INTEGRATOR_WARNING_STATUSES:
        return None
    parts: list[str] = []
    pr = report.get("integration_pr_number")
    if isinstance(pr, int) and not isinstance(pr, bool) and pr > 0:
        parts.append(f"pr=#{pr}")
    error = report.get("error")
    if isinstance(error, str) and error.strip():
        parts.append(f"reason={error.strip().splitlines()[0]}")
    detail = " ".join(parts) if parts else f"status={status}"
    commands: list[str] = []
    if parent is not None and parent > 0:
        commands.append(f"orchestune status -p {parent}")
        commands.append(f"orchestune status -p {parent} --detail")
    if isinstance(pr, int) and not isinstance(pr, bool) and pr > 0:
        commands.append(f"orchestune review status --pr {pr}")
    if not commands:
        commands.append("inspect git worktree/branch state and retry")
    return f"{detail}; run: {' (or '.join(commands[:2]) + (')' if len(commands) >= 2 else '')}"


def format_semantic_review_warning_guidance(report: Mapping[str, Any]) -> list[str]:
    """Format next-step guidance lines for Semantic Review Cycle Report warnings."""
    lines: list[str] = []
    for attempt in report.get("attempts", []) or []:
        if not isinstance(attempt, Mapping):
            continue
        status = str(attempt.get("status") or "")
        if status not in _SEMANTIC_WARNING_STATUSES:
            continue
        pr = attempt.get("pr_number")
        details = attempt.get("details")
        reason = details.get("reason") if isinstance(details, Mapping) else None
        pr_part = (
            f"pr=#{pr} "
            if isinstance(pr, int) and not isinstance(pr, bool) and pr > 0
            else ""
        )
        reason_part = (
            f"reason={reason}"
            if isinstance(reason, str) and reason
            else f"status={status}"
        )
        cmd = (
            f"orchestune review status --pr {pr}"
            if isinstance(pr, int) and not isinstance(pr, bool) and pr > 0
            else "inspect open integration PR comments"
        )
        if reason == "invalidation_unconfirmed":
            lines.append(
                f"{pr_part}{reason_part}; run: {cmd} "
                "(old fix operation is unsettled; verify termination and restore "
                "the trusted SemanticFixResultV1 result before invalidation; "
                "push any fix commit to integration/semantic-fix/<operation_id>; "
                "retry/override alone cannot clear this hold)"
            )
        else:
            lines.append(f"{pr_part}{reason_part}; run: {cmd}")
    for entry in report.get("cleanup", []) or []:
        if not isinstance(entry, Mapping) or str(entry.get("status") or "") != "failed":
            continue
        pr = entry.get("pr_number")
        pr_part = (
            f"pr=#{pr} "
            if isinstance(pr, int) and not isinstance(pr, bool) and pr > 0
            else ""
        )
        lines.append(
            f"{pr_part}semantic review cleanup failed; inspect stale temp branch/worktree manually or retry next cycle"
        )
    return lines
