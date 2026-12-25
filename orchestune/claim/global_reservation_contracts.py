"""Pure L0 contracts and atomic transition rules for C7-M1 global Worker reservations."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from orchestune.footprint_paths import parse_footprint_value
from orchestune.read_dependencies.cross_epic_contracts import CrossEpicTarget

GLOBAL_RESERVATION_SCHEMA_VERSION = 1
GLOBAL_LEDGER_BLOB_FILENAME = "global-ledger.json"
GLOBAL_RESERVATION_REF_PREFIX = "refs/orchestune/reservations/"
SUPPORTED_RESERVATION_PROTOCOL_GENERATION = 1

VALID_LEDGER_MODES = frozenset({"serial", "parallel", "migrating", "unknown"})
_VALID_OWNER_KINDS = frozenset({"dispatch", "interactive"})

_REQUIRED_LEDGER_KEYS = frozenset(
    {
        "schema_version",
        "repository",
        "target_ref",
        "mode",
        "reservation_protocol_generation",
        "config_generation",
        "participation_generation",
        "queue_ownership_generation",
        "ledger_generation",
        "max_active_epics",
        "max_concurrent",
        "pending_max_concurrent",
        "max_launches_per_window",
        "window_seconds",
        "eligible_parents",
        "reservations",
        "launch_history",
        "updated_at",
    }
)


class ReservationState(StrEnum):
    """Lifecycle states for a global Worker reservation slot."""

    RESERVED = "reserved"
    STARTING = "starting"
    RUNNING = "running"
    RECONCILING = "reconciling"
    RELEASED = "released"

    @property
    def consumes_slot(self) -> bool:
        """Every state except confirmed RELEASED continues to consume a global slot."""
        return self is not ReservationState.RELEASED


class LaunchStatus(StrEnum):
    """Shared launch-history accounting status for a reservation."""

    PENDING = "pending"
    LAUNCHED = "launched"
    CANCELLED_BEFORE_LAUNCH = "cancelled_before_launch"
    UNKNOWN = "unknown"

    @property
    def counts_against_window(self) -> bool:
        """Only confirmed unlaunched cancellations may stop counting."""
        return self is not LaunchStatus.CANCELLED_BEFORE_LAUNCH


class AcquisitionOutcome(StrEnum):
    """Whether the acquisition outcome for a reservation is confirmed or unknown."""

    CONFIRMED = "confirmed"
    UNKNOWN = "unknown"


class GlobalReservationOpStatus(StrEnum):
    """Outcome status of a global reservation ledger check or CAS operation."""

    ACQUIRED = "acquired"
    UPDATED = "updated"
    RELEASED = "released"
    CONFLICT = "conflict"
    ALREADY_ABSENT = "already_absent"
    DENIED = "denied"
    OWNER_MISMATCH = "owner_mismatch"
    GENERATION_MISMATCH = "generation_mismatch"
    NO_SLOT_AVAILABLE = "no_slot_available"
    ISSUE_ALREADY_RESERVED = "issue_already_reserved"
    FOOTPRINT_CONFLICT = "footprint_conflict"
    LAUNCH_LIMIT_EXCEEDED = "launch_limit_exceeded"
    PARTICIPATION_DENIED = "participation_denied"
    LOCAL_LIMIT_EXCEEDS_SHARED = "local_limit_exceeds_shared"
    RECONCILING_REQUIRED = "reconciling_required"
    FAILED = "failed"


def global_ledger_ref_for_target(target: CrossEpicTarget) -> str:
    """Return the canonical global ledger Git ref scoped by repository and target."""
    return f"{GLOBAL_RESERVATION_REF_PREFIX}{target.target_id}/global-ledger"


def _require_int(value: Any, name: str, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}, got {value!r}")
    return int(value)


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string, got {value!r}")
    return value


def _parse_utc_iso8601(value: Any, name: str) -> datetime:
    _require_non_empty_str(value, name)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(
            f"{name} is not a valid ISO-8601 timestamp: {value!r}"
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise ValueError(f"{name} must be UTC (offset +00:00 or Z): {value!r}")
    return parsed.astimezone(UTC)


require_int = _require_int
parse_utc_iso8601 = _parse_utc_iso8601


@dataclass(frozen=True, slots=True)
class ReleaseConfirmation:
    """Explicit confirmation required before a reservation releases its slot."""

    confirmed_by: str
    confirmed_at: str
    reason: str
    reservation_generation: int

    def __post_init__(self) -> None:
        _require_non_empty_str(self.confirmed_by, "confirmed_by")
        _parse_utc_iso8601(self.confirmed_at, "confirmed_at")
        _require_non_empty_str(self.reason, "reason")
        _require_int(self.reservation_generation, "reservation_generation", minimum=1)

    def to_dict(self) -> dict[str, Any]:
        return {
            "confirmed_by": self.confirmed_by,
            "confirmed_at": self.confirmed_at,
            "reason": self.reason,
            "reservation_generation": self.reservation_generation,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ReleaseConfirmation:
        return cls(
            confirmed_by=data["confirmed_by"],
            confirmed_at=data["confirmed_at"],
            reason=data["reason"],
            reservation_generation=data["reservation_generation"],
        )


@dataclass(frozen=True, slots=True)
class ParentParticipation:
    """Participation rules for one eligible parent EPIC."""

    parent_issue_number: int
    claimable: bool
    required_owner: str | None = None

    def __post_init__(self) -> None:
        _require_int(self.parent_issue_number, "parent_issue_number", minimum=1)
        if not isinstance(self.claimable, bool):
            raise ValueError("claimable must be a bool")
        if self.required_owner is not None:
            _require_non_empty_str(self.required_owner, "required_owner")

    def to_dict(self) -> dict[str, Any]:
        return {
            "parent_issue_number": self.parent_issue_number,
            "claimable": self.claimable,
            "required_owner": self.required_owner,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ParentParticipation:
        return cls(
            parent_issue_number=data["parent_issue_number"],
            claimable=data["claimable"],
            required_owner=data.get("required_owner"),
        )


@dataclass(frozen=True, slots=True)
class LaunchHistoryEntry:
    """Shared launch-window accounting record tied to a reservation generation."""

    reservation_id: str
    issue_number: int
    reservation_generation: int
    recorded_at: str
    status: LaunchStatus
    launched_at: str | None = None
    cancellation_confirmed_by: str | None = None

    def __post_init__(self) -> None:
        _require_non_empty_str(self.reservation_id, "reservation_id")
        _require_int(self.issue_number, "issue_number", minimum=1)
        _require_int(self.reservation_generation, "reservation_generation", minimum=1)
        _parse_utc_iso8601(self.recorded_at, "recorded_at")
        if not isinstance(self.status, LaunchStatus):
            raise ValueError(f"status must be LaunchStatus, got {self.status!r}")
        if self.launched_at is not None:
            _parse_utc_iso8601(self.launched_at, "launched_at")
        if self.cancellation_confirmed_by is not None:
            _require_non_empty_str(
                self.cancellation_confirmed_by, "cancellation_confirmed_by"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "reservation_id": self.reservation_id,
            "issue_number": self.issue_number,
            "reservation_generation": self.reservation_generation,
            "recorded_at": self.recorded_at,
            "status": self.status.value,
            "launched_at": self.launched_at,
            "cancellation_confirmed_by": self.cancellation_confirmed_by,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LaunchHistoryEntry:
        return cls(
            reservation_id=data["reservation_id"],
            issue_number=data["issue_number"],
            reservation_generation=data["reservation_generation"],
            recorded_at=data["recorded_at"],
            status=LaunchStatus(data["status"]),
            launched_at=data.get("launched_at"),
            cancellation_confirmed_by=data.get("cancellation_confirmed_by"),
        )


@dataclass(frozen=True, slots=True)
class GlobalReservationRecord:
    """One reservation slot entry in the shared global ledger."""

    reservation_id: str
    issue_number: int
    parent_issue_number: int
    claim_id: str
    attempt_id: str
    owner_id: str
    owner_kind: str
    worker_id: str
    reservation_generation: int
    participation_generation: int
    queue_ownership_generation: int
    config_generation: int
    footprint: tuple[str, ...]
    state: ReservationState
    acquisition_outcome: AcquisitionOutcome
    updated_at: str
    release_confirmation: ReleaseConfirmation | None = None
    reconcile_reason: str | None = None

    def __post_init__(self) -> None:
        for fname in (
            "reservation_id",
            "claim_id",
            "attempt_id",
            "owner_id",
            "worker_id",
        ):
            _require_non_empty_str(getattr(self, fname), fname)
        if self.owner_kind not in _VALID_OWNER_KINDS:
            raise ValueError(f"invalid owner_kind: {self.owner_kind!r}")
        for iname in (
            "issue_number",
            "parent_issue_number",
            "reservation_generation",
            "participation_generation",
            "queue_ownership_generation",
            "config_generation",
        ):
            _require_int(getattr(self, iname), iname, minimum=1)
        object.__setattr__(self, "footprint", parse_footprint_value(self.footprint))
        if not isinstance(self.state, ReservationState):
            raise ValueError(f"invalid state: {self.state!r}")
        if not isinstance(self.acquisition_outcome, AcquisitionOutcome):
            raise ValueError(
                f"invalid acquisition_outcome: {self.acquisition_outcome!r}"
            )
        _parse_utc_iso8601(self.updated_at, "updated_at")
        if (
            self.state is ReservationState.RELEASED
            and self.release_confirmation is None
        ):
            raise ValueError("RELEASED reservation requires release_confirmation")

    def to_dict(self) -> dict[str, Any]:
        return {
            "reservation_id": self.reservation_id,
            "issue_number": self.issue_number,
            "parent_issue_number": self.parent_issue_number,
            "claim_id": self.claim_id,
            "attempt_id": self.attempt_id,
            "owner_id": self.owner_id,
            "owner_kind": self.owner_kind,
            "worker_id": self.worker_id,
            "reservation_generation": self.reservation_generation,
            "participation_generation": self.participation_generation,
            "queue_ownership_generation": self.queue_ownership_generation,
            "config_generation": self.config_generation,
            "footprint": list(self.footprint),
            "state": self.state.value,
            "acquisition_outcome": self.acquisition_outcome.value,
            "updated_at": self.updated_at,
            "release_confirmation": (
                self.release_confirmation.to_dict()
                if self.release_confirmation is not None
                else None
            ),
            "reconcile_reason": self.reconcile_reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GlobalReservationRecord:
        raw_fp = data["footprint"]
        if not isinstance(raw_fp, list) or not all(isinstance(x, str) for x in raw_fp):
            raise ValueError("footprint must be a list of strings")
        raw_conf = data.get("release_confirmation")
        if raw_conf is not None and not isinstance(raw_conf, Mapping):
            raise ValueError("release_confirmation must be a JSON object or null")
        return cls(
            reservation_id=data["reservation_id"],
            issue_number=data["issue_number"],
            parent_issue_number=data["parent_issue_number"],
            claim_id=data["claim_id"],
            attempt_id=data["attempt_id"],
            owner_id=data["owner_id"],
            owner_kind=data["owner_kind"],
            worker_id=data["worker_id"],
            reservation_generation=data["reservation_generation"],
            participation_generation=data["participation_generation"],
            queue_ownership_generation=data["queue_ownership_generation"],
            config_generation=data["config_generation"],
            footprint=tuple(raw_fp),
            state=ReservationState(data["state"]),
            acquisition_outcome=AcquisitionOutcome(data["acquisition_outcome"]),
            updated_at=data["updated_at"],
            release_confirmation=(
                ReleaseConfirmation.from_dict(raw_conf)
                if raw_conf is not None
                else None
            ),
            reconcile_reason=data.get("reconcile_reason"),
        )


def _validate_ledger_fields(ledger: GlobalReservationLedger) -> None:
    if (
        isinstance(ledger.schema_version, bool)
        or ledger.schema_version != GLOBAL_RESERVATION_SCHEMA_VERSION
    ):
        raise ValueError(f"unsupported schema_version: {ledger.schema_version!r}")
    if ledger.mode not in VALID_LEDGER_MODES:
        raise ValueError(f"invalid ledger mode: {ledger.mode!r}")
    for name in (
        "reservation_protocol_generation",
        "config_generation",
        "participation_generation",
        "queue_ownership_generation",
        "ledger_generation",
        "max_active_epics",
        "window_seconds",
    ):
        _require_int(getattr(ledger, name), name, minimum=1)
    _require_int(ledger.max_concurrent, "max_concurrent", minimum=0)
    if ledger.pending_max_concurrent is not None:
        _require_int(ledger.pending_max_concurrent, "pending_max_concurrent", minimum=0)
    if ledger.max_launches_per_window is not None:
        _require_int(
            ledger.max_launches_per_window, "max_launches_per_window", minimum=0
        )
    _parse_utc_iso8601(ledger.updated_at, "updated_at")
    seen_parents = [p.parent_issue_number for p in ledger.eligible_parents]
    if len(seen_parents) != len(set(seen_parents)):
        raise ValueError("duplicate parent_issue_number in eligible_parents")
    seen_reservations = [r.reservation_id for r in ledger.reservations]
    if len(seen_reservations) != len(set(seen_reservations)):
        raise ValueError("duplicate reservation_id in reservations")


@dataclass(frozen=True, slots=True)
class GlobalReservationLedger:
    """Repository/target-scoped global Worker reservation ledger stored under CAS."""

    schema_version: int
    target: CrossEpicTarget
    mode: str
    reservation_protocol_generation: int
    config_generation: int
    participation_generation: int
    queue_ownership_generation: int
    ledger_generation: int
    max_active_epics: int
    max_concurrent: int
    pending_max_concurrent: int | None
    max_launches_per_window: int | None
    window_seconds: int
    eligible_parents: tuple[ParentParticipation, ...]
    reservations: tuple[GlobalReservationRecord, ...]
    launch_history: tuple[LaunchHistoryEntry, ...]
    updated_at: str

    def __post_init__(self) -> None:
        _validate_ledger_fields(self)

    @property
    def effective_max_concurrent(self) -> int:
        if self.pending_max_concurrent is None:
            return self.max_concurrent
        return min(self.max_concurrent, self.pending_max_concurrent)

    @property
    def active_reservations(self) -> tuple[GlobalReservationRecord, ...]:
        return tuple(r for r in self.reservations if r.state.consumes_slot)

    @property
    def available_slots(self) -> int:
        return max(0, self.effective_max_concurrent - len(self.active_reservations))

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "repository": self.target.repository,
            "target_ref": self.target.target_ref,
            "mode": self.mode,
            "reservation_protocol_generation": self.reservation_protocol_generation,
            "config_generation": self.config_generation,
            "participation_generation": self.participation_generation,
            "queue_ownership_generation": self.queue_ownership_generation,
            "ledger_generation": self.ledger_generation,
            "max_active_epics": self.max_active_epics,
            "max_concurrent": self.max_concurrent,
            "pending_max_concurrent": self.pending_max_concurrent,
            "max_launches_per_window": self.max_launches_per_window,
            "window_seconds": self.window_seconds,
            "eligible_parents": [p.to_dict() for p in self.eligible_parents],
            "reservations": [r.to_dict() for r in self.reservations],
            "launch_history": [h.to_dict() for h in self.launch_history],
            "updated_at": self.updated_at,
        }

    def to_canonical_json(self) -> str:
        return json.dumps(self.to_json_dict(), sort_keys=True, ensure_ascii=False)

    @classmethod
    def from_json_text(cls, text: str) -> GlobalReservationLedger:
        if not isinstance(text, str):
            raise ValueError("global ledger JSON payload must be a string")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid global ledger JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("global ledger JSON root must be an object")
        missing = _REQUIRED_LEDGER_KEYS - data.keys()
        if missing:
            raise ValueError(f"missing required global ledger keys: {sorted(missing)}")
        raw_parents = _require_object_list(data, "eligible_parents")
        raw_reservations = _require_object_list(data, "reservations")
        raw_history = _require_object_list(data, "launch_history")
        try:
            return cls(
                schema_version=data["schema_version"],
                target=CrossEpicTarget(
                    repository=data["repository"], target_ref=data["target_ref"]
                ),
                mode=data["mode"],
                reservation_protocol_generation=data["reservation_protocol_generation"],
                config_generation=data["config_generation"],
                participation_generation=data["participation_generation"],
                queue_ownership_generation=data["queue_ownership_generation"],
                ledger_generation=data["ledger_generation"],
                max_active_epics=data["max_active_epics"],
                max_concurrent=data["max_concurrent"],
                pending_max_concurrent=data["pending_max_concurrent"],
                max_launches_per_window=data["max_launches_per_window"],
                window_seconds=data["window_seconds"],
                eligible_parents=tuple(
                    ParentParticipation.from_dict(x) for x in raw_parents
                ),
                reservations=tuple(
                    GlobalReservationRecord.from_dict(x) for x in raw_reservations
                ),
                launch_history=tuple(
                    LaunchHistoryEntry.from_dict(x) for x in raw_history
                ),
                updated_at=data["updated_at"],
            )
        except (KeyError, TypeError) as exc:
            raise ValueError(f"invalid global ledger payload: {exc}") from exc


def _require_object_list(data: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
    raw = data[key]
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise ValueError(f"{key} must be a JSON array of objects")
    return raw


@dataclass(frozen=True, slots=True)
class ReservationRequest:
    """Input contract for an atomic global reservation attempt."""

    reservation_id: str
    issue_number: int
    parent_issue_number: int
    claim_id: str
    attempt_id: str
    owner_id: str
    owner_kind: str
    worker_id: str
    footprint: tuple[str, ...]
    expected_protocol_generation: int
    expected_config_generation: int
    expected_participation_generation: int
    expected_queue_ownership_generation: int
    requested_at: str
    parent_owner: str | None = None
    local_max_concurrent: int | None = None
    local_max_active_epics: int | None = None


@dataclass(frozen=True, slots=True)
class ReservationIdentity:
    """Ownership and expected generation identifying a single reservation."""

    reservation_id: str
    owner_id: str
    claim_id: str
    attempt_id: str
    expected_reservation_generation: int


@dataclass(frozen=True, slots=True)
class ReservationTransitionDecision:
    """Pure outcome of evaluating a reservation mutation against a ledger snapshot."""

    ok: bool
    status: GlobalReservationOpStatus
    ledger: GlobalReservationLedger | None
    reservation: GlobalReservationRecord | None
    reason: str = ""
