"""L0 contract for local-CLI and subagent Layer-1 code review evidence."""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, cast

from orchestune.review.rounds import MAX_REVIEW_ROUNDS

LOCAL_REVIEW_EVIDENCE_SCHEMA_VERSION = 1
LocalReviewBackend = Literal["local-cli", "subagent"]
VALID_LOCAL_REVIEW_BACKENDS: frozenset[str] = frozenset({"local-cli", "subagent"})
REVIEW_TARGET_SHA_SOURCE_BY_BACKEND: dict[LocalReviewBackend, str] = {
    "local-cli": "local_cli_diff",
    "subagent": "subagent_diff",
}

_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_FINDING_REQUIRED_KEYS = frozenset({"source", "location", "body"})
_FINDING_ALLOWED_KEYS = _FINDING_REQUIRED_KEYS | {"severity"}
_EVIDENCE_REQUIRED_KEYS = frozenset(
    {
        "schema_version",
        "backend",
        "reviewer",
        "reviewer_meta",
        "repository",
        "pr_number",
        "round",
        "base_sha",
        "reviewed_head_sha",
        "diff_digest",
        "findings",
        "started_at",
        "completed_at",
        "evidence_digest",
    }
)


def _require_nonempty_str(value: object, field: str) -> str:
    if isinstance(value, str) and (stripped := value.strip()):
        return stripped
    raise ValueError(f"{field} must be a non-empty string")


def _require_int_in_range(
    value: object, field: str, *, minimum: int, maximum: int | None = None
) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{field} must be an integer")
    if value < minimum or (maximum is not None and value > maximum):
        bound = (
            f"between {minimum} and {maximum}"
            if maximum is not None
            else f">= {minimum}"
        )
        raise ValueError(f"{field} must be {bound}")
    return value


def _require_hex(
    value: object, field: str, pattern: re.Pattern[str], length: int
) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError(f"{field} must be a {length}-character lowercase hex string")
    return value


def _parse_aware_timestamp(value: object, field: str) -> tuple[str, datetime]:
    raw = _require_nonempty_str(value, field)
    normalized = f"{raw[:-1]}+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as error:
        raise ValueError(f"{field} must be a valid ISO-8601 timestamp") from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field} must include timezone offset")
    return raw, parsed


def _check_json_mapping_keys(value: object, field: str) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(f"{field} keys must be strings")
            _check_json_mapping_keys(item, field)
    elif isinstance(value, list | tuple):
        for item in value:
            _check_json_mapping_keys(item, field)


def _normalize_reviewer_meta(value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("reviewer_meta must be a JSON object")
    _check_json_mapping_keys(value, "reviewer_meta")
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise ValueError("reviewer_meta must be JSON-serializable") from error
    return cast(dict[str, Any], json.loads(encoded))


def _canonical_digest(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def compute_diff_digest(diff_text: str | bytes) -> str:
    """Compute the lowercase SHA-256 hex digest of a git diff payload."""
    if isinstance(diff_text, str):
        raw = diff_text.encode("utf-8")
    elif isinstance(diff_text, bytes):
        raw = diff_text
    else:
        raise ValueError("diff_text must be str or bytes")
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class LocalReviewFinding:
    """Single review finding emitted by a local CLI or subagent reviewer."""

    source: str
    location: str
    body: str
    severity: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "source": self.source,
            "location": self.location,
            "body": self.body,
        }
        if self.severity is not None:
            payload["severity"] = self.severity
        return payload

    @classmethod
    def from_raw(cls, item: object) -> LocalReviewFinding:
        if isinstance(item, cls):
            severity = (
                _require_nonempty_str(item.severity, "finding.severity")
                if item.severity is not None
                else None
            )
            return cls(
                source=_require_nonempty_str(item.source, "finding.source"),
                location=_require_nonempty_str(item.location, "finding.location"),
                body=_require_nonempty_str(item.body, "finding.body"),
                severity=severity,
            )
        if not isinstance(item, Mapping):
            raise ValueError("each finding must be a mapping")
        keys = set(item.keys())
        unknown = keys - _FINDING_ALLOWED_KEYS
        if unknown:
            raise ValueError(
                f"finding has unknown keys: {', '.join(sorted(map(str, unknown)))}"
            )
        missing = _FINDING_REQUIRED_KEYS - keys
        if missing:
            raise ValueError(f"finding is missing keys: {', '.join(sorted(missing))}")
        raw_severity = item.get("severity")
        severity = (
            _require_nonempty_str(raw_severity, "finding.severity")
            if raw_severity is not None
            else None
        )
        return cls(
            source=_require_nonempty_str(item["source"], "finding.source"),
            location=_require_nonempty_str(item["location"], "finding.location"),
            body=_require_nonempty_str(item["body"], "finding.body"),
            severity=severity,
        )


def _normalize_findings(
    findings: Sequence[LocalReviewFinding | Mapping[str, Any]] | object,
) -> tuple[LocalReviewFinding, ...]:
    if not isinstance(findings, Sequence) or isinstance(findings, str | bytes):
        raise ValueError("findings must be a sequence")
    normalized: list[LocalReviewFinding] = []
    seen_sources: set[str] = set()
    for item in findings:
        finding = LocalReviewFinding.from_raw(item)
        if finding.source in seen_sources:
            raise ValueError(f"duplicate finding source id: {finding.source!r}")
        seen_sources.add(finding.source)
        normalized.append(finding)
    return tuple(normalized)


@dataclass(frozen=True)
class LocalReviewEvidence:
    """Head-bound, tamper-evident Layer-1 review evidence for local-cli/subagent."""

    schema_version: int
    backend: LocalReviewBackend
    reviewer: str
    reviewer_meta: dict[str, Any]
    repository: str
    pr_number: int
    round: int
    base_sha: str
    reviewed_head_sha: str
    diff_digest: str
    findings: tuple[LocalReviewFinding, ...]
    started_at: str
    completed_at: str
    evidence_digest: str

    @property
    def review_target_sha_source(self) -> str:
        return REVIEW_TARGET_SHA_SOURCE_BY_BACKEND[self.backend]

    def _body_without_digest(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "backend": self.backend,
            "reviewer": self.reviewer,
            "reviewer_meta": copy.deepcopy(self.reviewer_meta),
            "repository": self.repository,
            "pr_number": self.pr_number,
            "round": self.round,
            "base_sha": self.base_sha,
            "reviewed_head_sha": self.reviewed_head_sha,
            "diff_digest": self.diff_digest,
            "findings": [finding.to_dict() for finding in self.findings],
            "started_at": self.started_at,
            "completed_at": self.completed_at,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            **self._body_without_digest(),
            "evidence_digest": self.evidence_digest,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)


def _validate_backend(value: object) -> LocalReviewBackend:
    if not isinstance(value, str) or value not in VALID_LOCAL_REVIEW_BACKENDS:
        choices = ", ".join(sorted(VALID_LOCAL_REVIEW_BACKENDS))
        raise ValueError(f"backend must be one of: {choices}")
    return cast(LocalReviewBackend, value)


def _validate_repository(value: object) -> str:
    if not isinstance(value, str) or not _REPO_SLUG_RE.fullmatch(value):
        raise ValueError("repository must be in 'owner/repo' format")
    return value


@dataclass(frozen=True)
class LocalReviewEvidenceInput:
    """Typed input bundle for constructing a digest-bound LocalReviewEvidence."""

    backend: LocalReviewBackend
    reviewer: str
    reviewer_meta: Mapping[str, Any]
    repository: str
    pr_number: int
    round: int
    base_sha: str
    reviewed_head_sha: str
    diff_digest: str
    findings: Sequence[LocalReviewFinding | Mapping[str, Any]]
    started_at: str
    completed_at: str
    schema_version: int = LOCAL_REVIEW_EVIDENCE_SCHEMA_VERSION

    def to_mapping(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "backend": self.backend,
            "reviewer": self.reviewer,
            "reviewer_meta": self.reviewer_meta,
            "repository": self.repository,
            "pr_number": self.pr_number,
            "round": self.round,
            "base_sha": self.base_sha,
            "reviewed_head_sha": self.reviewed_head_sha,
            "diff_digest": self.diff_digest,
            "findings": self.findings,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
        }


_BUILD_INPUT_REQUIRED_KEYS = _EVIDENCE_REQUIRED_KEYS - {
    "evidence_digest",
    "schema_version",
}
_BUILD_INPUT_ALLOWED_KEYS = _EVIDENCE_REQUIRED_KEYS - {"evidence_digest"}


def _extract_build_mapping(
    data: LocalReviewEvidenceInput | Mapping[str, Any],
) -> Mapping[str, Any]:
    if isinstance(data, LocalReviewEvidenceInput):
        return data.to_mapping()
    if not isinstance(data, Mapping):
        raise ValueError(
            "local review evidence input must be a mapping or LocalReviewEvidenceInput"
        )
    keys = set(data.keys())
    unknown = keys - _BUILD_INPUT_ALLOWED_KEYS
    if unknown:
        raise ValueError(
            f"local review evidence has unknown fields: {', '.join(sorted(map(str, unknown)))}"
        )
    missing = _BUILD_INPUT_REQUIRED_KEYS - keys
    if missing:
        raise ValueError(
            f"local review evidence is missing required fields: {', '.join(sorted(missing))}"
        )
    return data


def _validate_timestamps(started_at: object, completed_at: object) -> tuple[str, str]:
    started_str, started_dt = _parse_aware_timestamp(started_at, "started_at")
    completed_str, completed_dt = _parse_aware_timestamp(completed_at, "completed_at")
    if completed_dt < started_dt:
        raise ValueError("completed_at must not precede started_at")
    return started_str, completed_str


def build_local_review_evidence(
    data: LocalReviewEvidenceInput | Mapping[str, Any],
) -> LocalReviewEvidence:
    """Validate inputs and construct a digest-bound LocalReviewEvidence instance."""
    raw = _extract_build_mapping(data)
    version = _require_int_in_range(
        raw.get("schema_version", LOCAL_REVIEW_EVIDENCE_SCHEMA_VERSION),
        "schema_version",
        minimum=LOCAL_REVIEW_EVIDENCE_SCHEMA_VERSION,
        maximum=LOCAL_REVIEW_EVIDENCE_SCHEMA_VERSION,
    )
    started_str, completed_str = _validate_timestamps(
        raw["started_at"], raw["completed_at"]
    )
    validated_findings = _normalize_findings(raw["findings"])
    fields: dict[str, Any] = {
        "schema_version": version,
        "backend": _validate_backend(raw["backend"]),
        "reviewer": _require_nonempty_str(raw["reviewer"], "reviewer"),
        "reviewer_meta": _normalize_reviewer_meta(raw["reviewer_meta"]),
        "repository": _validate_repository(raw["repository"]),
        "pr_number": _require_int_in_range(raw["pr_number"], "pr_number", minimum=1),
        "round": _require_int_in_range(
            raw["round"], "round", minimum=1, maximum=MAX_REVIEW_ROUNDS
        ),
        "base_sha": _require_hex(raw["base_sha"], "base_sha", _SHA40_RE, 40),
        "reviewed_head_sha": _require_hex(
            raw["reviewed_head_sha"], "reviewed_head_sha", _SHA40_RE, 40
        ),
        "diff_digest": _require_hex(raw["diff_digest"], "diff_digest", _SHA256_RE, 64),
        "started_at": started_str,
        "completed_at": completed_str,
    }
    digest = _canonical_digest(
        {**fields, "findings": [finding.to_dict() for finding in validated_findings]}
    )
    return LocalReviewEvidence(
        **fields,
        findings=validated_findings,
        evidence_digest=digest,
    )


def parse_local_review_evidence(data: object) -> LocalReviewEvidence:
    """Parse and fail-closed validate LocalReviewEvidence from a mapping or JSON string."""
    raw: object = data
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as error:
            raise ValueError("local review evidence is not valid JSON") from error
    if not isinstance(raw, Mapping):
        raise ValueError("local review evidence must be a JSON object")

    keys = set(raw.keys())
    unknown = keys - _EVIDENCE_REQUIRED_KEYS
    if unknown:
        raise ValueError(
            f"local review evidence has unknown fields: {', '.join(sorted(map(str, unknown)))}"
        )
    missing = _EVIDENCE_REQUIRED_KEYS - keys
    if missing:
        raise ValueError(
            f"local review evidence is missing required fields: {', '.join(sorted(missing))}"
        )

    recorded_digest = _require_hex(
        raw["evidence_digest"], "evidence_digest", _SHA256_RE, 64
    )
    evidence = build_local_review_evidence(
        {k: v for k, v in raw.items() if k != "evidence_digest"}
    )
    if not hmac.compare_digest(recorded_digest, evidence.evidence_digest):
        raise ValueError("evidence_digest mismatch: local review evidence was modified")
    return evidence


def _finding_to_review_item(finding: LocalReviewFinding) -> dict[str, Any]:
    item: dict[str, Any] = {
        "provenance": "current",
        "body": finding.body,
        "location": finding.location,
    }
    if finding.severity is not None:
        item["severity"] = finding.severity
    if ":" in finding.source:
        kind, item_id = finding.source.split(":", 1)
        if kind and item_id:
            item["kind"] = kind
            item["id"] = item_id
            return item
    item["kind"] = "local_finding"
    item["id"] = None
    item["url"] = finding.source
    return item


def to_review_acquisition_result(evidence: LocalReviewEvidence) -> dict[str, Any]:
    """Convert validated LocalReviewEvidence into a judgment-compatible acquisition result."""
    return {
        "schema_version": evidence.schema_version,
        "acquisition_status": "acquired",
        "backend": evidence.backend,
        "repository": evidence.repository,
        "pr_number": evidence.pr_number,
        "reviewer": evidence.reviewer,
        "round": evidence.round,
        "base_sha": evidence.base_sha,
        "requested_head_sha": evidence.reviewed_head_sha,
        "reviewed_head_sha": evidence.reviewed_head_sha,
        "current_head_sha": evidence.reviewed_head_sha,
        "review_target_sha": evidence.reviewed_head_sha,
        "review_target_sha_source": evidence.review_target_sha_source,
        "diff_digest": evidence.diff_digest,
        "evidence_digest": evidence.evidence_digest,
        "review_items": [_finding_to_review_item(f) for f in evidence.findings],
        "inline_comments": [],
        "completeness": {
            "review_items": "complete",
            "inline_comments": "complete",
        },
        "timestamp": evidence.completed_at,
    }
