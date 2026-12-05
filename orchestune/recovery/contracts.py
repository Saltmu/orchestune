"""Requests, plans, and safe diagnostics for unified local operator recovery."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

VALID_RECOVERY_TARGETS = frozenset(
    {"auto", "queued", "blocked-human-review", "restart", "restore-marker"}
)


@dataclass(frozen=True)
class RecoveryRequest:
    issue_number: int
    to: str = "auto"
    apply: bool = False
    confirm_external_stopped: bool = False
    allow_repo_mismatch: bool = False
    reason: str | None = None
    state_path: Path | None = None
    timeout_seconds: float = 0.0

    def validate(self) -> None:
        if self.issue_number <= 0 or self.timeout_seconds < 0:
            raise ValueError("Issue must be positive and timeout nonnegative")
        if self.to not in VALID_RECOVERY_TARGETS:
            raise ValueError(
                "--to must be one of: auto, queued, blocked-human-review, restart, restore-marker"
            )
        if self.confirm_external_stopped and self.to == "restore-marker":
            raise ValueError(
                "--confirm-external-stopped cannot be combined with --to restore-marker"
            )
        if self.reason is not None and not self.reason.strip():
            raise ValueError("--reason must not be blank")


@dataclass(frozen=True)
class RecoveryPlan:
    action: str
    reason: str
    summary: str
    next_command: str | None = None
    requires_confirm_external_stopped: bool = False
    requires_allow_repo_mismatch: bool = False
    target_status: str | None = None
    claim_id: str | None = None
    receipt_key: str | None = None
    diagnostics: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RecoveryResult:
    success: bool
    issue_number: int
    action: str
    reason: str
    diagnostics: dict[str, Any] = field(default_factory=dict)
