"""Requests and safe diagnostics for local operator recovery."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class RecoveryRequest:
    issue_number: int
    claim_id: str | None = None
    reason: str | None = None
    apply: bool = False
    restore_marker: bool = False
    state_path: Path | None = None
    timeout_seconds: float = 0.0
    external_id: str | None = None
    launch_attempt_id: str | None = None
    confirm_external_stopped: bool = False
    restart_blocked: bool = False
    takeover_dispatch: bool = False
    release_to_review: bool = False
    release_abandoned_in_progress: bool = False
    target_status: str = "queued"
    allow_repo_mismatch: bool = field(default=False, kw_only=True)

    def _validate_abandoned_in_progress(self) -> None:
        if self.target_status not in {"queued", "blocked-human-review"}:
            raise ValueError(
                "--target-status must be 'queued' or 'blocked-human-review'"
            )
        if not self.release_abandoned_in_progress:
            if self.target_status != "queued":
                raise ValueError(
                    "--target-status requires --release-abandoned-in-progress"
                )
            return
        if (
            self.restore_marker
            or self.confirm_external_stopped
            or self.restart_blocked
            or self.takeover_dispatch
            or self.release_to_review
            or self.external_id is not None
            or self.launch_attempt_id is not None
        ):
            raise ValueError(
                "--release-abandoned-in-progress cannot mix recovery modes"
            )
        if self.claim_id is not None:
            raise ValueError(
                "--release-abandoned-in-progress does not accept --claim-id"
            )

    def _validate_modes(self) -> None:
        if self.allow_repo_mismatch and (
            self.restore_marker
            or self.restart_blocked
            or self.confirm_external_stopped
            or self.release_to_review
            or self.release_abandoned_in_progress
        ):
            raise ValueError("--allow-repo-mismatch cannot mix recovery modes")
        self._validate_abandoned_in_progress()
        if self.takeover_dispatch and not self.restart_blocked:
            raise ValueError("--takeover-dispatch requires --restart-blocked")
        if self.release_to_review:
            if (
                self.restore_marker
                or self.confirm_external_stopped
                or self.restart_blocked
                or self.takeover_dispatch
                or self.external_id is not None
                or self.launch_attempt_id is not None
                or not self.claim_id
                or not self.claim_id.strip()
                or not self.reason
                or not self.reason.strip()
            ):
                raise ValueError(
                    "--release-to-review requires --claim-id and --reason; cannot mix recovery modes"
                )
        if self.restart_blocked and (
            self.restore_marker
            or self.confirm_external_stopped
            or not self.claim_id
            or not self.claim_id.strip()
            or not self.reason
            or not self.reason.strip()
        ):
            raise ValueError(
                "Blocked restart requires --claim-id and --reason; cannot mix recovery modes"
            )

    def _validate_external(self) -> None:
        if not self.confirm_external_stopped and (
            self.external_id is not None or self.launch_attempt_id is not None
        ):
            raise ValueError("External IDs require --confirm-external-stopped")
        if self.confirm_external_stopped:
            if self.restore_marker:
                raise ValueError("External confirmation cannot restore a marker")
            if (
                not self.claim_id
                or not self.external_id
                or not self.claim_id.strip()
                or not self.external_id.strip()
                or not self.reason
                or not self.reason.strip()
            ):
                raise ValueError(
                    "External preview requires --claim-id, --external-id and --reason"
                )

    def validate(self) -> None:
        self._validate_modes()
        if self.issue_number <= 0 or self.timeout_seconds < 0:
            raise ValueError("Issue must be positive and timeout nonnegative")
        self._validate_external()
        if self.release_abandoned_in_progress:
            if self.apply and (not self.reason or not self.reason.strip()):
                raise ValueError("Apply requires --reason")
        elif self.apply and (
            not self.claim_id or not self.reason or not self.reason.strip()
        ):
            raise ValueError("Apply requires --claim-id and --reason")


@dataclass(frozen=True)
class RecoveryResult:
    success: bool
    issue_number: int
    action: str
    reason: str
    diagnostics: dict[str, Any] = field(default_factory=dict)
