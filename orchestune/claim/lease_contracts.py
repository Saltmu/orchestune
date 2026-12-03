"""Pure L0 contracts, constants, and validation for remote issue leases."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from orchestune.footprint_paths import parse_footprint_value

LEASE_REF_PREFIX = "refs/orchestune/leases/"
LEASE_SCHEMA_VERSION = 1
LEASE_BLOB_FILENAME = "lease.json"
DEFAULT_REMOTE_LEASE_TTL_SECONDS = 14400

_LEASE_REF_PATTERN = re.compile(r"^refs/orchestune/leases/issue-([1-9][0-9]*)$")
_VALID_OWNER_KINDS = frozenset({"dispatch", "interactive"})
_REQUIRED_RECORD_KEYS = frozenset(
    {
        "schema_version",
        "issue_number",
        "parent_issue_number",
        "owner_kind",
        "claim_id",
        "worker_id",
        "footprint",
        "shared_contract",
        "acquired_at",
        "expires_at",
    }
)


class LeaseOpStatus(StrEnum):
    """Result status of a remote lease CAS operation."""

    ACQUIRED = "acquired"
    RENEWED = "renewed"
    RELEASED = "released"
    ALREADY_ABSENT = "already_absent"
    CONFLICT = "conflict"
    OWNER_MISMATCH = "owner_mismatch"
    DENIED = "denied"
    FAILED = "failed"


def lease_ref_for_issue(issue_number: int) -> str:
    """Return the canonical Git ref name for an issue's remote lease."""
    if (
        isinstance(issue_number, bool)
        or not isinstance(issue_number, int)
        or issue_number <= 0
    ):
        raise ValueError(
            f"issue_number must be a positive integer, got {issue_number!r}"
        )
    return f"{LEASE_REF_PREFIX}issue-{issue_number}"


def parse_issue_number_from_lease_ref(ref: str) -> int | None:
    """Extract the issue number if `ref` strictly matches the lease ref format."""
    if not isinstance(ref, str):
        return None
    match = _LEASE_REF_PATTERN.fullmatch(ref)
    if match is None:
        return None
    return int(match.group(1))


def _require_positive_int(value: Any, field_name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"{field_name} must be a positive integer, got {value!r}")
    return value


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string, got {value!r}")
    return value


def _parse_utc_iso8601(value: Any, field_name: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a UTC ISO-8601 string, got {value!r}")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(
            f"{field_name} is not a valid ISO-8601 timestamp: {value!r}"
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise ValueError(f"{field_name} must be UTC (offset +00:00 or Z): {value!r}")
    return parsed.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class RemoteLeaseRecord:
    """Validated remote lease payload stored as `lease.json`."""

    schema_version: int
    issue_number: int
    parent_issue_number: int | None
    owner_kind: str
    claim_id: str
    worker_id: str
    footprint: tuple[str, ...]
    shared_contract: str | None
    acquired_at: str
    expires_at: str

    def __post_init__(self) -> None:
        if (
            isinstance(self.schema_version, bool)
            or not isinstance(self.schema_version, int)
            or self.schema_version != LEASE_SCHEMA_VERSION
        ):
            raise ValueError(
                f"schema_version must equal {LEASE_SCHEMA_VERSION}, got {self.schema_version!r}"
            )
        _require_positive_int(self.issue_number, "issue_number")
        if self.parent_issue_number is not None:
            _require_positive_int(self.parent_issue_number, "parent_issue_number")
        if (
            not isinstance(self.owner_kind, str)
            or self.owner_kind not in _VALID_OWNER_KINDS
        ):
            raise ValueError(
                f"owner_kind must be one of {sorted(_VALID_OWNER_KINDS)}, got {self.owner_kind!r}"
            )
        _require_non_empty_str(self.claim_id, "claim_id")
        _require_non_empty_str(self.worker_id, "worker_id")
        normalized_footprint = parse_footprint_value(self.footprint)
        object.__setattr__(self, "footprint", normalized_footprint)
        if self.shared_contract is not None:
            _require_non_empty_str(self.shared_contract, "shared_contract")
        acquired_dt = _parse_utc_iso8601(self.acquired_at, "acquired_at")
        expires_dt = _parse_utc_iso8601(self.expires_at, "expires_at")
        if expires_dt <= acquired_dt:
            raise ValueError(
                f"expires_at ({self.expires_at}) must be after acquired_at ({self.acquired_at})"
            )

    def to_json_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "schema_version": self.schema_version,
            "issue_number": self.issue_number,
            "parent_issue_number": self.parent_issue_number,
            "owner_kind": self.owner_kind,
            "claim_id": self.claim_id,
            "worker_id": self.worker_id,
            "footprint": list(self.footprint),
            "shared_contract": self.shared_contract,
            "acquired_at": self.acquired_at,
            "expires_at": self.expires_at,
        }

    def to_canonical_json(self) -> str:
        """Serialize the record deterministically with sorted keys."""
        return json.dumps(self.to_json_dict(), sort_keys=True, ensure_ascii=False)

    @classmethod
    def from_json_text(cls, text: str) -> RemoteLeaseRecord:
        """Parse and strictly validate a `RemoteLeaseRecord` from JSON text."""
        if not isinstance(text, str):
            raise ValueError("lease JSON payload must be a string")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid lease JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("lease JSON root must be an object")
        missing = _REQUIRED_RECORD_KEYS - data.keys()
        if missing:
            raise ValueError(f"missing required lease keys: {sorted(missing)}")
        raw_footprint = data["footprint"]
        if not isinstance(raw_footprint, list) or not all(
            isinstance(item, str) for item in raw_footprint
        ):
            raise ValueError("footprint must be a list of strings")
        return cls(
            schema_version=data["schema_version"],
            issue_number=data["issue_number"],
            parent_issue_number=data["parent_issue_number"],
            owner_kind=data["owner_kind"],
            claim_id=data["claim_id"],
            worker_id=data["worker_id"],
            footprint=tuple(raw_footprint),
            shared_contract=data["shared_contract"],
            acquired_at=data["acquired_at"],
            expires_at=data["expires_at"],
        )

    def is_expired(self, *, now: datetime | None = None) -> bool:
        """Return True if the lease has reached or passed `expires_at`."""
        current = datetime.now(UTC) if now is None else now
        if current.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        expires_dt = _parse_utc_iso8601(self.expires_at, "expires_at")
        return current.astimezone(UTC) >= expires_dt


@dataclass(frozen=True, slots=True)
class RemoteLeaseEntry:
    """Observed remote lease ref entry, preserving parse errors for Fail-Closed callers."""

    ref: str
    commit_sha: str
    record: RemoteLeaseRecord | None
    parse_error: str | None = None


@dataclass(frozen=True, slots=True)
class LeaseOperationResult:
    """Outcome of a remote lease acquire, renew, or release operation."""

    status: LeaseOpStatus
    ref: str
    commit_sha: str | None = None
    record: RemoteLeaseRecord | None = None
    detail: str = ""
