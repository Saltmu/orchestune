"""Immutable contracts and validation for recovery plan preview and apply (#2442)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

RECOVERY_PLAN_SCHEMA_VERSION = 1

STEP_MODES = frozenset({"executable", "waiting", "manual"})
ALLOWED_AUTOMATED_ACTIONS = frozenset({"restore_marker"})


@dataclass(frozen=True)
class RecoveryPlanRequest:
    issue_number: int
    apply: bool = False
    approve_plan: str | None = None
    state_path: Path | None = None
    timeout_seconds: float = 0.0

    def validate(self) -> None:
        if self.issue_number <= 0 or self.timeout_seconds < 0:
            raise ValueError("Issue must be positive and timeout nonnegative")
        if self.approve_plan is not None and not self.approve_plan.strip():
            raise ValueError("--approve-plan must not be blank")
        if self.approve_plan is not None and not self.apply:
            raise ValueError("--approve-plan requires --apply")
        if self.apply and self.approve_plan is None:
            raise ValueError("--plan --apply requires --approve-plan <DIGEST>")


@dataclass(frozen=True)
class RecoveryPlanStep:
    action: str
    mode: str
    preconditions: tuple[str, ...]
    expected_result: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "mode": self.mode,
            "preconditions": list(self.preconditions),
            "expected_result": self.expected_result,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class RecoveryPlanInput:
    repository_id: str
    requested_issue_number: int
    target_issue_number: int | None
    parent_issue_number: int | None = None
    candidate_children: tuple[int, ...] = ()
    issue_state: str | None = None
    issue_labels: tuple[str, ...] = ()
    marker_categories: tuple[str, ...] = ()
    claim_id: str | None = None
    claim_generation: str | None = None
    owner_kind: str | None = None
    pid: int | None = None
    worker_alive: bool = False
    external_id: str | None = None
    external_stop_confirmed: bool = False
    worktree_exists: bool = False
    repo_matches: bool = False
    marker_present: bool = False
    marker_matches_generation: bool = False
    completion_id: str | None = None
    completion_stage: str | None = None
    handoff_completed: bool = False
    pr_number: int | None = None
    pr_head_sha: str | None = None
    pr_base_sha: str | None = None
    recorded_review_sha: str | None = None
    review_state: str | None = None
    ci_state: str | None = None
    pre_complete_satisfied: bool | None = None
    gate_reason: str | None = None
    conflict_branch: str | None = None
    conflict_files: tuple[str, ...] = ()
    uncommitted_changes: bool = False
    other_reservations_count: int = 0
    observation_errors: tuple[str, ...] = ()
    contradictions: tuple[str, ...] = ()
    missing_evidence: tuple[str, ...] = ()
    observed_at: str | None = None


@dataclass(frozen=True)
class RecoveryPlanDocument:
    schema_version: int
    target: dict[str, Any]
    cause: str
    evidence: dict[str, Any]
    resume_point: str
    preserved_artifacts: tuple[str, ...]
    steps: tuple[RecoveryPlanStep, ...]
    digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "target": dict(self.target),
            "cause": self.cause,
            "evidence": dict(self.evidence),
            "resume_point": self.resume_point,
            "preserved_artifacts": list(self.preserved_artifacts),
            "steps": [step.to_dict() for step in self.steps],
            "digest": self.digest,
        }


@dataclass(frozen=True)
class RecoveryPlanOutcome:
    ok: bool
    status: str
    plan: RecoveryPlanDocument
    execution_result: dict[str, Any] | None = None
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": self.ok,
            "status": self.status,
            "message": self.message,
            **self.plan.to_dict(),
        }
        if self.execution_result is not None:
            payload["execution_result"] = dict(self.execution_result)
        return payload
