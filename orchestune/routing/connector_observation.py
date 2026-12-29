"""L2 validator for versioned GitHub connector routing observation JSON."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from orchestune.integrator.failure_diagnostics import redact_diagnostic_text
from orchestune.models import IssueRecord
from orchestune.routing.contracts import ObservationCompleteness

CONNECTOR_OBSERVATION_SCHEMA_VERSION = 1

_VALID_COMPLETENESS = frozenset({"complete", "unsupported", "incomplete", "failed"})
_VALID_ISSUE_STATES = frozenset({"OPEN", "CLOSED"})

_ALLOWED_TOP_KEYS = frozenset(
    {
        "schema_version",
        "source",
        "repo",
        "issue_number",
        "completeness",
        "issue",
        "sub_issues",
        "metadata_children",
        "error",
    }
)

_FORBIDDEN_DECISION_KEYS = frozenset(
    {
        "claim_state",
        "claim_owner",
        "owner",
        "owner_kind",
        "approval",
        "approved",
        "requires_confirmation",
        "is_parent_epic",
        "parent_decision",
        "parent_evidence",
        "route",
        "decision",
        "next_action",
        "token",
        "access_token",
        "authorization",
        "password",
        "secret",
    }
)

_ALLOWED_ISSUE_KEYS = frozenset(
    {"state", "title", "body", "labels", "created_at", "parent"}
)
_ALLOWED_LIST_KEYS = frozenset({"status", "items"})
_ALLOWED_ERROR_KEYS = frozenset({"code", "message"})


class ConnectorObservationError(ValueError):
    """Raised when a connector observation payload fails strict validation."""

    def __init__(
        self,
        message: str,
        *,
        completeness: ObservationCompleteness = "failed",
        gaps: tuple[str, ...] = (),
    ) -> None:
        super().__init__(_redact_secrets(message))
        self.completeness = completeness
        self.gaps = gaps


@dataclass(frozen=True, slots=True)
class ValidatedConnectorObservation:
    """Validated connector snapshot containing raw observations only."""

    issue: IssueRecord
    sub_issues: tuple[IssueRecord, ...]
    metadata_children: tuple[IssueRecord, ...]
    completeness: ObservationCompleteness = "complete"
    gaps: tuple[str, ...] = ()


def _redact_secrets(text: str) -> str:
    return redact_diagnostic_text(text)


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _reject_unknown_or_forbidden_keys(
    payload: Mapping[str, Any],
    allowed: frozenset[str],
    context: str,
) -> None:
    forbidden = sorted(set(payload.keys()) & _FORBIDDEN_DECISION_KEYS)
    if forbidden:
        raise ConnectorObservationError(
            f"{context} contains forbidden fields: {', '.join(forbidden)}",
            completeness="failed",
            gaps=tuple(f"forbidden:{key}" for key in forbidden),
        )
    unknown = sorted(set(payload.keys()) - allowed)
    if unknown:
        raise ConnectorObservationError(
            f"{context} contains unknown fields: {', '.join(unknown)}",
            completeness="failed",
            gaps=tuple(f"unknown:{key}" for key in unknown),
        )


def _validate_header(
    payload: Mapping[str, Any],
    *,
    expected_repo: str | None,
    expected_issue: int,
) -> ObservationCompleteness:
    version = payload.get("schema_version")
    if isinstance(version, bool) or version != CONNECTOR_OBSERVATION_SCHEMA_VERSION:
        raise ConnectorObservationError(
            f"Unsupported connector observation schema_version: {version!r}",
            completeness="failed",
            gaps=("schema_version_mismatch",),
        )
    if payload.get("source") != "connector":
        raise ConnectorObservationError(
            "Connector observation source must be 'connector'",
            completeness="failed",
            gaps=("invalid_source",),
        )
    repo = payload.get("repo")
    if not isinstance(repo, str) or repo.count("/") != 1 or not repo.strip("/"):
        raise ConnectorObservationError(
            "Connector observation repo must be a valid 'owner/repo' string",
            completeness="failed",
            gaps=("invalid_repo",),
        )
    if expected_repo is not None and repo.lower() != expected_repo.lower():
        raise ConnectorObservationError(
            f"Connector observation repo mismatch: expected {expected_repo}, got {repo}",
            completeness="failed",
            gaps=("repo_mismatch",),
        )
    issue_num = payload.get("issue_number")
    if not _is_positive_int(issue_num) or issue_num != expected_issue:
        raise ConnectorObservationError(
            f"Connector observation issue_number mismatch: expected {expected_issue}, got {issue_num!r}",
            completeness="failed",
            gaps=("issue_number_mismatch",),
        )
    completeness = payload.get("completeness")
    if not isinstance(completeness, str) or completeness not in _VALID_COMPLETENESS:
        raise ConnectorObservationError(
            f"Invalid connector observation completeness: {completeness!r}",
            completeness="failed",
            gaps=("invalid_completeness",),
        )
    return completeness  # type: ignore[return-value]


def _validate_error_block(raw_error: Any) -> str | None:
    if raw_error is None:
        return None
    if not isinstance(raw_error, Mapping):
        raise ConnectorObservationError(
            "Connector observation error block must be an object",
            completeness="failed",
            gaps=("invalid_error_block",),
        )
    _reject_unknown_or_forbidden_keys(raw_error, _ALLOWED_ERROR_KEYS, "error")
    code = raw_error.get("code")
    message = raw_error.get("message")
    if code is not None and not isinstance(code, str):
        raise ConnectorObservationError(
            "Connector observation error.code must be a string",
            completeness="failed",
        )
    if message is not None and not isinstance(message, str):
        raise ConnectorObservationError(
            "Connector observation error.message must be a string",
            completeness="failed",
        )
    parts = [part for part in (code, message) if part]
    return _redact_secrets(": ".join(parts)) if parts else None


def _require_str_field(
    raw: Mapping[str, Any],
    key: str,
    context: str,
    *,
    non_empty: bool = False,
    default: str | None = None,
) -> str:
    value = raw.get(key, default)
    if not isinstance(value, str) or (non_empty and not value.strip()):
        kind = "non-empty string" if non_empty else "string"
        raise ConnectorObservationError(
            f"{context}.{key} must be a {kind}",
            completeness="incomplete",
            gaps=(f"{context}_{key}_invalid",),
        )
    return value


def _parse_parent_ref(raw_parent: Any, context: str) -> dict[str, int] | None:
    if raw_parent is None:
        return None
    if not isinstance(raw_parent, Mapping):
        raise ConnectorObservationError(
            f"{context}.parent must be null or an object with 'number'",
            completeness="incomplete",
            gaps=(f"{context}_parent_invalid",),
        )
    _reject_unknown_or_forbidden_keys(
        raw_parent, frozenset({"number"}), f"{context}.parent"
    )
    parent_number = raw_parent.get("number")
    if (
        not isinstance(parent_number, int)
        or isinstance(parent_number, bool)
        or parent_number <= 0
    ):
        raise ConnectorObservationError(
            f"{context}.parent.number must be a positive integer",
            completeness="incomplete",
            gaps=(f"{context}_parent_invalid",),
        )
    return {"number": parent_number}


def _parse_issue_record(raw: Any, issue_number: int, context: str) -> IssueRecord:
    if not isinstance(raw, Mapping):
        raise ConnectorObservationError(
            f"{context} must be an object",
            completeness="incomplete",
            gaps=(f"{context}_missing",),
        )
    _reject_unknown_or_forbidden_keys(raw, _ALLOWED_ISSUE_KEYS, context)
    raw_state = _require_str_field(raw, "state", context, non_empty=True)
    state = raw_state.upper()
    if state not in _VALID_ISSUE_STATES:
        raise ConnectorObservationError(
            f"{context}.state must be OPEN or CLOSED, got {raw_state!r}",
            completeness="incomplete",
            gaps=(f"{context}_state_invalid",),
        )
    title = _require_str_field(raw, "title", context)
    body = _require_str_field(raw, "body", context)
    created_at = _require_str_field(raw, "created_at", context, default="")
    labels = raw.get("labels")
    if not isinstance(labels, list) or not all(
        isinstance(item, str) for item in labels
    ):
        raise ConnectorObservationError(
            f"{context}.labels must be a list of strings",
            completeness="incomplete",
            gaps=(f"{context}_labels_invalid",),
        )
    parent = _parse_parent_ref(raw.get("parent"), context)
    return IssueRecord(
        number=issue_number,
        title=title,
        body=body,
        labels=tuple(labels),
        created_at=created_at,
        state=state,
        parent=parent,
    )


def _parse_child_issue(raw: Any, context: str) -> IssueRecord:
    if not isinstance(raw, Mapping):
        raise ConnectorObservationError(
            f"{context} entry must be an object",
            completeness="failed",
        )
    number = raw.get("number")
    if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
        raise ConnectorObservationError(
            f"{context} entry number must be a positive integer",
            completeness="failed",
        )
    allowed_child = _ALLOWED_ISSUE_KEYS | {"number"}
    _reject_unknown_or_forbidden_keys(raw, allowed_child, context)
    stripped = {k: v for k, v in raw.items() if k != "number"}
    return _parse_issue_record(stripped, number, context)


def _validate_child_collection(
    payload: Mapping[str, Any],
    field: str,
) -> tuple[IssueRecord, ...]:
    if field not in payload or payload[field] is None:
        raise ConnectorObservationError(
            f"Connector observation '{field}' was not observed (distinct from empty list)",
            completeness="incomplete",
            gaps=(f"{field}_unobserved",),
        )
    section = payload[field]
    if not isinstance(section, Mapping):
        raise ConnectorObservationError(
            f"Connector observation '{field}' must be an object",
            completeness="failed",
            gaps=(f"{field}_invalid",),
        )
    _reject_unknown_or_forbidden_keys(section, _ALLOWED_LIST_KEYS, field)
    status = section.get("status")
    if not isinstance(status, str) or status not in _VALID_COMPLETENESS:
        raise ConnectorObservationError(
            f"Connector observation '{field}.status' is invalid: {status!r}",
            completeness="failed",
            gaps=(f"{field}_status_invalid",),
        )
    if status != "complete":
        raise ConnectorObservationError(
            f"Connector observation '{field}' is {status}",
            completeness=status,  # type: ignore[arg-type]
            gaps=(f"{field}_{status}",),
        )
    items = section.get("items")
    if not isinstance(items, list):
        raise ConnectorObservationError(
            f"Connector observation '{field}.items' must be a list when status is 'complete'",
            completeness="incomplete",
            gaps=(f"{field}_items_missing",),
        )
    return tuple(_parse_child_issue(item, field) for item in items)


def load_connector_observation_file(path: Path) -> dict[str, Any]:
    """Read and parse a connector observation JSON file without mutating anything."""
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise ConnectorObservationError(
            f"Failed to read connector observation file: {error}",
            completeness="failed",
            gaps=("file_unreadable",),
        ) from error
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as error:
        raise ConnectorObservationError(
            f"Connector observation JSON is corrupted: {error.msg}",
            completeness="failed",
            gaps=("json_corrupted",),
        ) from error
    if not isinstance(parsed, dict):
        raise ConnectorObservationError(
            "Connector observation root must be a JSON object",
            completeness="failed",
            gaps=("invalid_root",),
        )
    return parsed


def validate_connector_observation(
    payload: Mapping[str, Any],
    *,
    expected_repo: str | None,
    expected_issue: int,
) -> ValidatedConnectorObservation:
    """Validate a versioned connector observation payload strictly (fail-closed)."""
    if not isinstance(payload, Mapping):
        raise ConnectorObservationError(
            "Connector observation root must be a JSON object",
            completeness="failed",
            gaps=("invalid_root",),
        )
    _reject_unknown_or_forbidden_keys(payload, _ALLOWED_TOP_KEYS, "observation")
    completeness = _validate_header(
        payload, expected_repo=expected_repo, expected_issue=expected_issue
    )
    error_detail = _validate_error_block(payload.get("error"))
    if completeness != "complete":
        detail = error_detail or f"completeness={completeness}"
        raise ConnectorObservationError(
            f"Connector observation is {completeness}: {detail}",
            completeness=completeness,
            gaps=(f"observation_{completeness}",),
        )
    issue = _parse_issue_record(payload.get("issue"), expected_issue, "issue")
    sub_issues = _validate_child_collection(payload, "sub_issues")
    metadata_children = _validate_child_collection(payload, "metadata_children")
    return ValidatedConnectorObservation(
        issue=issue,
        sub_issues=sub_issues,
        metadata_children=metadata_children,
        completeness="complete",
        gaps=(),
    )
