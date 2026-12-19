"""Pure L0 contracts, constants, and validation for Dispatcher remote locks."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

DISPATCH_LOCK_REF_PREFIX = "refs/orchestune/dispatch-locks/"
DISPATCH_LOCK_QUEUE_REF = f"{DISPATCH_LOCK_REF_PREFIX}queue"
DISPATCH_LOCK_SCHEMA_VERSION = 1
DISPATCH_LOCK_BLOB_FILENAME = "dispatch-lock.json"
DEFAULT_DISPATCH_LOCK_TTL_SECONDS = 900
MIN_DISPATCH_LOCK_TTL_SECONDS = 60
VALID_DISPATCH_LOCK_MODES = frozenset({"single", "loop"})
VALID_DISPATCH_LOCK_SCOPES = frozenset({"parent", "queue"})

_REQUIRED_RECORD_KEYS = frozenset(
    {
        "schema_version",
        "lock_id",
        "parent_issue_number",
        "holder_id",
        "mode",
        "acquired_at",
        "renewed_at",
        "expires_at",
        "ttl_seconds",
    }
)


class UnsetType:
    """Sentinel type distinguishing an omitted optional argument from ``None``."""


_UNSET = UnsetType()


class DispatchLockStatus(StrEnum):
    """Result status of a Dispatcher remote lock CAS operation."""

    ACQUIRED = "acquired"
    RENEWED = "renewed"
    RELEASED = "released"
    ALREADY_ABSENT = "already_absent"
    CONFLICT = "conflict"
    OWNER_MISMATCH = "owner_mismatch"
    CORRUPT = "corrupt"
    DENIED = "denied"
    FAILED = "failed"


def _require_min_int(value: Any, *, minimum: int, field_name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ValueError(f"{field_name} must be an integer >= {minimum}, got {value!r}")
    return value


def _require_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a non-empty string, got {value!r}")
    if not value.strip():
        raise ValueError(f"{field_name} must not be blank")
    return value


def lock_ref_for_parent(parent_issue_number: int) -> str:
    """Return the canonical Git ref name for a parent issue's Dispatcher lock."""
    _require_min_int(parent_issue_number, minimum=1, field_name="parent_issue_number")
    return f"{DISPATCH_LOCK_REF_PREFIX}parent-issue-{parent_issue_number}"


def lock_ref_for_queue() -> str:
    """Return the canonical Git ref name for the repository-wide queue lock."""
    return DISPATCH_LOCK_QUEUE_REF


def require_aware_utc(now: datetime | None) -> datetime:
    """Return `now` normalized to UTC, defaulting to current UTC time."""
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return now.astimezone(UTC)


def format_utc_iso8601(dt: datetime) -> str:
    """Format a timezone-aware datetime as a UTC ISO-8601 string with `Z` suffix."""
    return require_aware_utc(dt).isoformat().replace("+00:00", "Z")


def _parse_lock_timestamp(raw: Any, field_name: str) -> datetime:
    text = _require_text(raw, field_name)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"invalid ISO-8601 {field_name}: {raw!r}") from exc
    offset = parsed.utcoffset()
    if offset is None or offset != timedelta(0):
        raise ValueError(f"{field_name} must have UTC offset (+00:00 or Z): {raw!r}")
    return parsed.astimezone(UTC)


_EXECUTION_IDENTITY_KEYS = frozenset(
    {
        "node_id",
        "boot_id",
        "pid_namespace",
        "pid",
        "process_start_id",
    }
)


@dataclass(frozen=True, slots=True)
class ExecutionIdentity:
    """Optional host/process identity for fail-closed dead-holder detection."""

    node_id: str | None = None
    boot_id: str | None = None
    pid_namespace: str | None = None
    pid: int | None = None
    process_start_id: str | None = None

    def __post_init__(self) -> None:
        for field_name in ("node_id", "boot_id", "pid_namespace", "process_start_id"):
            value = getattr(self, field_name)
            if value is not None:
                _require_text(value, f"execution_identity.{field_name}")
        if self.pid is not None:
            _require_min_int(self.pid, minimum=1, field_name="execution_identity.pid")

    def to_json_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict containing only populated fields."""
        payload: dict[str, Any] = {}
        for field_name in (
            "node_id",
            "boot_id",
            "pid_namespace",
            "pid",
            "process_start_id",
        ):
            value = getattr(self, field_name)
            if value is not None:
                payload[field_name] = value
        return payload

    @classmethod
    def from_json_dict(cls, data: Any) -> ExecutionIdentity:
        """Parse and strictly validate an `ExecutionIdentity` mapping."""
        if not isinstance(data, dict):
            raise ValueError("execution_identity must be an object")
        unknown = set(data.keys()) - _EXECUTION_IDENTITY_KEYS
        if unknown:
            raise ValueError(f"unknown execution_identity keys: {sorted(unknown)}")
        return cls(
            node_id=data.get("node_id"),
            boot_id=data.get("boot_id"),
            pid_namespace=data.get("pid_namespace"),
            pid=data.get("pid"),
            process_start_id=data.get("process_start_id"),
        )


@dataclass(frozen=True, slots=True)
class DispatchLockRecord:
    """Validated Dispatcher remote lock payload stored as `dispatch-lock.json`."""

    schema_version: int
    lock_id: str
    parent_issue_number: int | None
    holder_id: str
    mode: str
    acquired_at: str
    renewed_at: str
    expires_at: str
    ttl_seconds: int
    scope: str = "parent"
    execution_identity: ExecutionIdentity | None = None

    def __post_init__(self) -> None:
        self._validate_identity_and_scope()
        self._validate_timestamps()

    def _validate_identity_and_scope(self) -> None:
        if (
            not isinstance(self.schema_version, int)
            or isinstance(self.schema_version, bool)
            or self.schema_version != DISPATCH_LOCK_SCHEMA_VERSION
        ):
            raise ValueError(
                f"schema_version must equal {DISPATCH_LOCK_SCHEMA_VERSION}, got {self.schema_version!r}"
            )
        if (
            not isinstance(self.scope, str)
            or self.scope not in VALID_DISPATCH_LOCK_SCOPES
        ):
            raise ValueError(
                f"scope must be one of {sorted(VALID_DISPATCH_LOCK_SCOPES)}, got {self.scope!r}"
            )
        _require_text(self.lock_id, "lock_id")
        if self.scope == "parent" or self.parent_issue_number is not None:
            _require_min_int(
                self.parent_issue_number, minimum=1, field_name="parent_issue_number"
            )
        _require_text(self.holder_id, "holder_id")
        if not isinstance(self.mode, str) or self.mode not in VALID_DISPATCH_LOCK_MODES:
            raise ValueError(
                f"mode must be one of {sorted(VALID_DISPATCH_LOCK_MODES)}, got {self.mode!r}"
            )

    def _validate_timestamps(self) -> None:
        _require_min_int(
            self.ttl_seconds,
            minimum=MIN_DISPATCH_LOCK_TTL_SECONDS,
            field_name="ttl_seconds",
        )
        acquired_dt = _parse_lock_timestamp(self.acquired_at, "acquired_at")
        renewed_dt = _parse_lock_timestamp(self.renewed_at, "renewed_at")
        expires_dt = _parse_lock_timestamp(self.expires_at, "expires_at")
        if renewed_dt < acquired_dt:
            raise ValueError(
                f"renewed_at ({self.renewed_at}) must not precede acquired_at ({self.acquired_at})"
            )
        if expires_dt <= renewed_dt:
            raise ValueError(
                f"expires_at ({self.expires_at}) must be after renewed_at ({self.renewed_at})"
            )

    def to_json_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "lock_id": self.lock_id,
            "parent_issue_number": self.parent_issue_number,
            "holder_id": self.holder_id,
            "mode": self.mode,
            "acquired_at": self.acquired_at,
            "renewed_at": self.renewed_at,
            "expires_at": self.expires_at,
            "ttl_seconds": self.ttl_seconds,
        }
        if self.scope != "parent":
            payload["scope"] = self.scope
        if self.execution_identity is not None:
            payload["execution_identity"] = self.execution_identity.to_json_dict()
        return payload

    def to_canonical_json(self) -> str:
        """Serialize the record deterministically with sorted keys."""
        return json.dumps(self.to_json_dict(), sort_keys=True, ensure_ascii=False)

    @classmethod
    def from_json_text(cls, text: str) -> DispatchLockRecord:
        """Parse and strictly validate a `DispatchLockRecord` from JSON text."""
        if not isinstance(text, str):
            raise ValueError("dispatch lock JSON payload must be a string")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid dispatch lock JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("dispatch lock JSON root must be an object")
        missing = _REQUIRED_RECORD_KEYS - data.keys()
        if missing:
            raise ValueError(f"missing required dispatch lock keys: {sorted(missing)}")
        raw_identity = data.get("execution_identity")
        execution_identity = (
            ExecutionIdentity.from_json_dict(raw_identity)
            if raw_identity is not None
            else None
        )
        return cls(
            schema_version=data["schema_version"],
            lock_id=data["lock_id"],
            parent_issue_number=data["parent_issue_number"],
            holder_id=data["holder_id"],
            mode=data["mode"],
            acquired_at=data["acquired_at"],
            renewed_at=data["renewed_at"],
            expires_at=data["expires_at"],
            ttl_seconds=data["ttl_seconds"],
            scope=data.get("scope", "parent"),
            execution_identity=execution_identity,
        )

    def is_expired(self, *, now: datetime | None = None) -> bool:
        """Return True if the lock has reached or passed `expires_at`."""
        current = require_aware_utc(now)
        expires_dt = _parse_lock_timestamp(self.expires_at, "expires_at")
        return current >= expires_dt

    def remaining_seconds(self, *, now: datetime | None = None) -> int:
        """Return remaining TTL in whole seconds (ceiling, clamped at 0)."""
        current = require_aware_utc(now)
        expires_dt = _parse_lock_timestamp(self.expires_at, "expires_at")
        return max(0, math.ceil((expires_dt - current).total_seconds()))

    def needs_renewal(self, *, now: datetime | None = None) -> bool:
        """Return True when less than half of `ttl_seconds` remains."""
        current = require_aware_utc(now)
        expires_dt = _parse_lock_timestamp(self.expires_at, "expires_at")
        return (expires_dt - current).total_seconds() < self.ttl_seconds / 2

    def with_renewal(
        self,
        *,
        now: datetime | None = None,
        ttl_seconds: int | None = None,
        parent_issue_number: int | None | UnsetType = _UNSET,
    ) -> DispatchLockRecord:
        """Return a renewed copy preserving lock identity and `acquired_at`."""
        current = require_aware_utc(now)
        next_ttl = self.ttl_seconds if ttl_seconds is None else ttl_seconds
        _require_min_int(
            next_ttl, minimum=MIN_DISPATCH_LOCK_TTL_SECONDS, field_name="ttl_seconds"
        )
        next_parent = (
            self.parent_issue_number
            if isinstance(parent_issue_number, UnsetType)
            else parent_issue_number
        )
        renewed_iso = format_utc_iso8601(current)
        expires_iso = format_utc_iso8601(current + timedelta(seconds=next_ttl))
        return DispatchLockRecord(
            schema_version=self.schema_version,
            lock_id=self.lock_id,
            parent_issue_number=next_parent,
            holder_id=self.holder_id,
            mode=self.mode,
            acquired_at=self.acquired_at,
            renewed_at=renewed_iso,
            expires_at=expires_iso,
            ttl_seconds=next_ttl,
            scope=self.scope,
            execution_identity=self.execution_identity,
        )


@dataclass(frozen=True, slots=True)
class DispatchLockResult:
    """Outcome of a Dispatcher remote lock acquire, renew, or release operation."""

    status: DispatchLockStatus
    ref: str
    commit_sha: str | None = None
    record: DispatchLockRecord | None = None
    detail: str | None = None
    remaining_seconds: int | None = None
