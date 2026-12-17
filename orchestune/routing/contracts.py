"""L0 data contracts for read-only agent request routing."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

RouteIntent = Literal[
    "status",
    "refine",
    "implement",
    "plan",
    "resume",
    "local",
    "local_status",
    "local_resume",
    "local_result",
]

VALID_INTENTS: tuple[RouteIntent, ...] = (
    "status",
    "refine",
    "implement",
    "plan",
    "resume",
    "local",
    "local_status",
    "local_resume",
    "local_result",
)

RouteBackend = Literal["auto", "gh", "connector"]
VALID_ROUTE_BACKENDS: tuple[RouteBackend, ...] = ("auto", "gh", "connector")

ObservationSource = Literal["none", "gh", "connector"]
ObservationCompleteness = Literal["complete", "unsupported", "incomplete", "failed"]
ConnectorFallbackReason = Literal[
    "gh_missing",
    "gh_unauthenticated",
    "gh_unsupported_issue_fields",
]

ClaimState = Literal[
    "none",
    "own_active",
    "other_active",
    "unknown_owner",
    "stopped",
    "handed_off",
    "state_error",
]


@dataclass(frozen=True, slots=True)
class RouteConstraints:
    """Explicit user-stated execution constraints."""

    no_changes: bool = False
    design_only: bool = False
    parallel: bool = False
    provision_only: bool = False


@dataclass(frozen=True, slots=True)
class RouteTarget:
    """Resolved target repository, issue, and local checkout roots."""

    repo: str | None = None
    issue: int | None = None
    explicit_repo: str | None = None
    local_repo: str | None = None
    worktree_root: str | None = None
    primary_root: str | None = None
    checkout_root: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "issue": self.issue,
            "explicit_repo": self.explicit_repo,
            "local_repo": self.local_repo,
            "worktree_root": self.worktree_root,
            "primary_root": self.primary_root,
            "checkout_root": self.checkout_root,
        }


@dataclass(frozen=True, slots=True)
class RouteAction:
    """Structured next action with a defined operation ID and validated argv."""

    id: str
    argv: tuple[str, ...] = ()
    description: str = ""
    skill: str | None = None
    requires_confirmation: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "argv": list(self.argv),
            "description": self.description,
            "skill": self.skill,
            "requires_confirmation": self.requires_confirmation,
        }


@dataclass(frozen=True, slots=True)
class RouteDecision:
    """Pure, deterministic routing decision emitted by `orchestune agent route`."""

    intent: RouteIntent
    target: RouteTarget
    route: str
    reason: str
    evidence: tuple[str, ...]
    missing: tuple[str, ...]
    requires_confirmation: bool
    next_action: RouteAction

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent": self.intent,
            "target": self.target.to_dict(),
            "route": self.route,
            "reason": self.reason,
            "evidence": list(self.evidence),
            "missing": list(self.missing),
            "requires_confirmation": self.requires_confirmation,
            "next_action": self.next_action.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class RouteRequest:
    """Structured input extracted from a user request before routing."""

    intent: RouteIntent
    issue_ref: str | None = None
    issue: int | None = None
    repo: str | None = None
    cwd: Path | None = None
    session_dir: Path | None = None
    constraints: RouteConstraints = RouteConstraints()
    candidates: tuple[str, ...] = ()
    conflict_reason: str | None = None
    backend: RouteBackend = "auto"
    connector_observation_path: Path | None = None


@dataclass(frozen=True, slots=True)
class RouteObservation:
    """Read-only observation snapshot passed to the pure decision function."""

    target: RouteTarget
    repo_error: str | None = None
    repo_candidates: tuple[str, ...] = ()
    auth_ok: bool | None = None
    auth_error: str | None = None
    issue_state: str | None = None
    issue_labels: tuple[str, ...] = ()
    issue_fetch_error: str | None = None
    is_parent_epic: bool = False
    parent_evidence: tuple[str, ...] = ()
    claim_state: ClaimState = "none"
    claim_evidence: tuple[str, ...] = ()
    claim_error: str | None = None
    claim_worktree_path: str | None = None
    session_dir: str | None = None
    session_valid: bool | None = None
    session_error: str | None = None
    workflow_status: str | None = None
    workflow_targets: tuple[str, ...] = ()
    workflow_missing: tuple[str, ...] = ()
    workflow_template_placeholders: bool = False
    recovery_plan_supported: bool = False
    trial_parallel_supported: bool = False
    observation_source: ObservationSource = "none"
    observation_completeness: ObservationCompleteness | None = None
    observation_gaps: tuple[str, ...] = ()
    fallback_reason: ConnectorFallbackReason | None = None
