"""Decision explanation contract, completeness reconciliation, and reference compression (#2671).

This module defines the shared read-only DTOs used by dispatch cycle reports,
operator guidance, and diagnostic projections so that every excluded, waiting,
stalled, or failed subject carries an explicit reason code and pointer to raw
evidence without silently dropping items.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from orchestune.consistency.invariants.status import (
    PRIMARY_STATUS_CONFLICT,
    PRIMARY_STATUS_MISSING,
    STATUS_OBSERVATION_UNKNOWN,
)
from orchestune.dispatch.reporting.summary import (
    REASON_ACTOR_UNVERIFIED,
    REASON_DEVIATION_BLOCKED,
    REASON_DUPLICATE_PR,
    REASON_EARLY_DEATH_BACKOFF,
    REASON_FORCED_SERIAL,
    REASON_REVIEW_TIMEOUT_BACKOFF,
    REASON_USAGE_LIMIT_BACKOFF,
    REASON_USAGE_LIMIT_COOLDOWN,
)
from orchestune.dispatch.reporting.summary import (
    REASON_DEPENDENCY as _SUMMARY_REASON_DEPENDENCY,
)
from orchestune.dispatch.scoring import (
    REASON_ALREADY_ACTIVE,
    REASON_BLOCKED_RECOMPUTE,
    REASON_CONFLICT,
    REASON_EXTERNAL_LOCK,
    REASON_INVALID_FOOTPRINT,
    REASON_LAUNCH_FAILED,
    REASON_QUOTA_EXHAUSTED,
    REASON_SELECTED,
    REASON_TOKEN_BUDGET,
    REASON_YAML_ERROR,
)


class DecisionOutcome(StrEnum):
    """Normalized outcome for one evaluated subject."""

    TRANSITIONED = "transitioned"
    UNCHANGED = "unchanged"
    EXCLUDED = "excluded"
    WAITING = "waiting"
    FAILED = "failed"
    DEGRADED = "degraded"
    UNKNOWN = "unknown"


class WaitingOn(StrEnum):
    """Actor or system responsible for the next step."""

    ENGINE = "engine"
    USER = "user"
    AGENT = "agent"
    EXTERNAL = "external"
    NONE = "none"
    UNKNOWN = "unknown"


#: Canonical reason-code vocabulary aligned with dispatch scoring/reporting,
#: consistency invariants, semantic review, and completion contracts (#2671).
KNOWN_REASON_CODES: frozenset[str] = frozenset(
    {
        # Dispatch selection / skip codes
        REASON_SELECTED,
        REASON_CONFLICT,
        REASON_QUOTA_EXHAUSTED,
        REASON_TOKEN_BUDGET,
        REASON_LAUNCH_FAILED,
        REASON_YAML_ERROR,
        REASON_INVALID_FOOTPRINT,
        REASON_EXTERNAL_LOCK,
        REASON_BLOCKED_RECOMPUTE,
        REASON_ALREADY_ACTIVE,
        _SUMMARY_REASON_DEPENDENCY,
        REASON_DUPLICATE_PR,
        REASON_FORCED_SERIAL,
        REASON_ACTOR_UNVERIFIED,
        REASON_EARLY_DEATH_BACKOFF,
        REASON_REVIEW_TIMEOUT_BACKOFF,
        REASON_USAGE_LIMIT_BACKOFF,
        REASON_USAGE_LIMIT_COOLDOWN,
        REASON_DEVIATION_BLOCKED,
        # Consistency / status label exclusion & initialization codes (#2662)
        PRIMARY_STATUS_MISSING,
        PRIMARY_STATUS_CONFLICT,
        STATUS_OBSERVATION_UNKNOWN,
        "status_initialized",
        "status_initialization_planned",
        "status_initialization_skipped",
        "status_initialization_failed",
        # Lifecycle / completion / promotion / forge
        "completed",
        "already_merged",
        "promoted",
        "excluded_non_open",
        "excluded_active_worktree",
        "excluded_completing",
        "excluded_interactive",
        "forge_failure_hold",
        "claim_not_found",
        # Semantic review / integrator
        "semantic_review_pending",
        "fix_in_progress",
        "fix_in_progress_idle_timeout",
        "review_gate_blocked",
        "cas_conflict",
        "ci_timeout",
        "branch_diverged",
        "review_unconverged",
        # Explicit fallback (must carry detail)
        "unknown",
    }
)


@dataclass(frozen=True, slots=True)
class RawOutputRef:
    """Pointer to preserved full raw output (compress by reference, not deletion)."""

    path: str | None = None
    report_id: str | None = None
    digest: str | None = None
    size_bytes: int | None = None
    truncated: bool = False
    truncation_range: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "path": self.path,
            "report_id": self.report_id,
            "digest": self.digest,
            "size_bytes": self.size_bytes,
            "truncated": self.truncated,
        }
        if self.truncation_range is not None:
            payload["truncation_range"] = self.truncation_range
        return payload

    def format_pointer(self) -> str:
        parts: list[str] = []
        if self.report_id:
            parts.append(f"id={self.report_id}")
        if self.path:
            parts.append(f"path={self.path}")
        if self.digest:
            parts.append(f"digest={self.digest[:12]}")
        if self.size_bytes is not None:
            parts.append(f"size={self.size_bytes}B")
        if self.truncated:
            range_note = f"({self.truncation_range})" if self.truncation_range else ""
            parts.append(f"truncated{range_note}")
        return ", ".join(parts) if parts else "unavailable"


def build_raw_output_ref(
    content: str | bytes,
    *,
    path: str | Path | None = None,
    report_id: str | None = None,
    truncated: bool = False,
    truncation_range: str | None = None,
) -> RawOutputRef:
    """Build a deterministic sha256-backed pointer for preserved raw output."""
    raw = content.encode("utf-8") if isinstance(content, str) else content
    digest = f"sha256:{hashlib.sha256(raw).hexdigest()}"
    return RawOutputRef(
        path=str(path) if path is not None else None,
        report_id=report_id,
        digest=digest,
        size_bytes=len(raw),
        truncated=truncated,
        truncation_range=truncation_range,
    )


@dataclass(frozen=True, slots=True)
class DecisionExplanation:
    """Structured explanation for one subject's outcome in a decision path."""

    subject: str
    outcome: DecisionOutcome
    reason_code: str
    from_state: str | None = None
    to_state: str | None = None
    detail: str = ""
    evidence: tuple[str, ...] = ()
    waiting_on: WaitingOn = WaitingOn.NONE
    next_action: str = ""
    observed_at: str | None = None
    since: str | None = None
    raw_output_ref: RawOutputRef | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "subject": self.subject,
            "outcome": self.outcome.value,
            "from": self.from_state,
            "to": self.to_state,
            "reason_code": self.reason_code,
            "detail": self.detail,
            "evidence": list(self.evidence),
            "waiting_on": self.waiting_on.value,
            "next_action": self.next_action,
            "observed_at": self.observed_at,
            "since": self.since,
        }
        if self.raw_output_ref is not None:
            payload["raw_output_ref"] = self.raw_output_ref.to_dict()
        return payload


@dataclass(frozen=True, slots=True)
class CompletenessFinding:
    """Defect found when validating explanation coverage or reason codes."""

    code: str
    subject: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "subject": self.subject,
            "message": self.message,
        }


@dataclass(frozen=True, slots=True)
class ReconciliationResult:
    """Input vs. output accounting check for decision explanations."""

    input_count: int
    output_count: int
    outcome_counts: dict[str, int]
    findings: tuple[CompletenessFinding, ...] = ()

    @property
    def degraded(self) -> bool:
        return bool(self.findings)

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_count": self.input_count,
            "output_count": self.output_count,
            "outcome_counts": dict(self.outcome_counts),
            "degraded": self.degraded,
            "findings": [finding.to_dict() for finding in self.findings],
        }


def reconcile_explanations(
    input_subjects: Sequence[str],
    explanations: Sequence[DecisionExplanation],
    *,
    known_reason_codes: frozenset[str] = KNOWN_REASON_CODES,
) -> ReconciliationResult:
    """Validate reason codes and 1:1 accounting between input and output subjects."""
    findings: list[CompletenessFinding] = []
    seen: Counter[str] = Counter()
    outcome_counts: Counter[str] = Counter()

    for exp in explanations:
        seen[exp.subject] += 1
        outcome_counts[exp.outcome.value] += 1
        if not exp.reason_code or not exp.reason_code.strip():
            findings.append(
                CompletenessFinding(
                    code="reason_code_empty",
                    subject=exp.subject,
                    message="decision explanation has empty reason_code",
                )
            )
        elif exp.reason_code not in known_reason_codes:
            findings.append(
                CompletenessFinding(
                    code="reason_code_unknown",
                    subject=exp.subject,
                    message=f"unknown reason_code: {exp.reason_code}",
                )
            )
        elif exp.reason_code == "unknown" and not exp.detail.strip():
            findings.append(
                CompletenessFinding(
                    code="unknown_reason_missing_detail",
                    subject=exp.subject,
                    message="reason_code='unknown' requires non-empty detail",
                )
            )

    input_set = set(input_subjects)
    for subject in sorted(input_set):
        if seen[subject] == 0:
            findings.append(
                CompletenessFinding(
                    code="subject_missing_explanation",
                    subject=subject,
                    message=f"input subject {subject} missing from explanations",
                )
            )
    for subject, count in sorted(seen.items()):
        if count > 1:
            findings.append(
                CompletenessFinding(
                    code="subject_duplicate_explanation",
                    subject=subject,
                    message=f"subject {subject} appears {count} times",
                )
            )

    input_count = len(input_set)
    output_count = len(explanations)
    if input_count != output_count:
        findings.append(
            CompletenessFinding(
                code="reconciliation_count_mismatch",
                subject="*",
                message=f"input_count={input_count} != output_count={output_count}",
            )
        )

    return ReconciliationResult(
        input_count=input_count,
        output_count=output_count,
        outcome_counts=dict(sorted(outcome_counts.items())),
        findings=tuple(findings),
    )


@dataclass(frozen=True, slots=True)
class WaitAggregationEntry:
    """Aggregated waiting record across repeated observations/cycles."""

    reason_code: str
    waiting_on: WaitingOn
    first_seen: str
    last_seen: str
    count: int
    subjects: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "reason_code": self.reason_code,
            "waiting_on": self.waiting_on.value,
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            "count": self.count,
            "subjects": list(self.subjects),
        }


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def aggregate_waiting_explanations(
    explanations: Iterable[DecisionExplanation],
    *,
    previous: Mapping[str, Mapping[str, Any]] | None = None,
    observed_at: str | None = None,
) -> list[WaitAggregationEntry]:
    """Group waiting explanations by reason_code + waiting_on while preserving subjects."""
    now_iso = observed_at or utc_now_iso()
    grouped: dict[tuple[str, WaitingOn], list[DecisionExplanation]] = {}
    for exp in explanations:
        if exp.outcome is not DecisionOutcome.WAITING:
            continue
        key = (exp.reason_code, exp.waiting_on)
        grouped.setdefault(key, []).append(exp)

    entries: list[WaitAggregationEntry] = []
    for (reason_code, waiting_on), items in sorted(
        grouped.items(), key=lambda pair: (pair[0][0], pair[0][1].value)
    ):
        subjects = tuple(sorted({item.subject for item in items}))
        prev_key = f"{reason_code}:{waiting_on.value}"
        prev = previous.get(prev_key) if previous else None
        prev_first = (
            str(prev["first_seen"])
            if isinstance(prev, Mapping) and prev.get("first_seen")
            else None
        )
        prev_count = (
            int(prev["count"])
            if isinstance(prev, Mapping) and isinstance(prev.get("count"), int)
            else 0
        )
        item_since = next((item.since for item in items if item.since), None)
        item_observed = next(
            (item.observed_at for item in items if item.observed_at), now_iso
        )
        entries.append(
            WaitAggregationEntry(
                reason_code=reason_code,
                waiting_on=waiting_on,
                first_seen=prev_first or item_since or item_observed,
                last_seen=item_observed,
                count=prev_count + 1,
                subjects=subjects,
            )
        )
    return entries
