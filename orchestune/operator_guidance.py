"""Read-only guidance shared by status, workflow next, and local trial.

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


def format_layer2_review_gate_guidance(report: Mapping[str, Any]) -> str | None:
    """Format a concise operator guidance line for Layer-2 review gate blocks."""
    pr = report.get("integration_pr_number")
    if not isinstance(pr, int) or isinstance(pr, bool) or pr <= 0:
        return None
    phase = report.get("semantic_review_phase")
    esc_reason = report.get("escalation_reason")
    op_status = report.get("semantic_operation_status")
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
    commands = _layer2_next_commands(pr, phase_str, esc_str, op_str)
    return f"{' '.join(parts)}; run: {commands}"
