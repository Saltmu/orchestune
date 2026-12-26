"""Cross-EPIC Read-Write evidence contract (schema v2, Issue #2614 / EPIC #2542 C1).

Separates durable Git ref namespaces while keeping existing
``refs/orchestune/read-snapshots/parent-issue-N`` as the canonical parent Read
snapshot source of truth:

1. Immutable evidence records (attempt / kind / generation):
   ``refs/orchestune/evidence/<target_id>/parent-<P>/attempt-<attempt>/<kind>/gen-<G>``
2. Confirmed history & publication generations (append-only):
   ``refs/orchestune/history/<target_id>/gen-<G>`` and ``.../head``
3. Updatable cross-EPIC index per integration target:
   ``refs/orchestune/index/<target_id>``
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any, TypeVar

from orchestune.read_dependencies.contracts import (
    GIT_FILE_MODES,
    ReadCoverage,
    canonical_json_sha256,
    normalize_read_path,
)

CROSS_EPIC_SCHEMA_VERSION = 2

_SHA = re.compile(r"^[0-9a-f]{40}$")
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_REPO = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_REF_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_REF_PREFIX = re.compile(r"^refs/[A-Za-z0-9._/-]+$")


class EvidenceRecordKind(StrEnum):
    IMPLEMENTATION = "implementation"
    PARENT_INTEGRATION = "parent_integration"
    VALIDATION = "validation"
    MERGE_REQUEST = "merge_request"
    MERGE_RESULT = "merge_result"
    RECOVERY = "recovery"


class RetentionStatus(StrEnum):
    RETAINED = "retained"
    EXCLUDED = "excluded"


class LegacyCompatibilityStatus(StrEnum):
    FULL = "full"
    LEGACY_V1_MISSING_FIELDS = "legacy_v1_missing_fields"


class CompletenessStatus(StrEnum):
    COMPLETE = "complete"
    EVIDENCE_INCOMPLETE = "evidence_incomplete"


class IncompleteReason(StrEnum):
    MISSING_HISTORY = "missing_history"
    MISSING_INDEX = "missing_index"
    INDEX_EMPTY_UNEXPECTED = "index_empty_unexpected"
    INDEX_STALE_GENERATION = "index_stale_generation"
    HISTORY_REWIND = "history_rewind"
    MISSING_RECORD = "missing_record"
    DUPLICATE_RECORD = "duplicate_record"
    DIGEST_MISMATCH = "digest_mismatch"
    IDENTITY_MISMATCH = "identity_mismatch"
    MISSING_OBJECT = "missing_object"
    MAIN_HISTORY_MISMATCH = "main_history_mismatch"
    UNRESOLVED_MERGE_REQUEST = "unresolved_merge_request"


def _require_pos_int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{field} must be a positive integer")
    return value


def _require_non_neg_int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field} must be a non-negative integer")
    return value


def _require_sha(value: object, field: str) -> str:
    if not isinstance(value, str) or _SHA.fullmatch(value) is None:
        raise ValueError(f"{field} must be 40 lowercase hex characters")
    return value


def _require_opt_sha(value: object, field: str) -> str | None:
    return None if value is None else _require_sha(value, field)


def _require_digest(value: object, field: str) -> str:
    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        raise ValueError(f"{field} must be 64 lowercase hex characters")
    return value


def _require_opt_digest(value: object, field: str = "digest") -> str | None:
    return None if value is None else _require_digest(value, field)


def _require_token(value: object, field: str) -> str:
    if (
        not isinstance(value, str)
        or _REF_TOKEN.fullmatch(value) is None
        or ".." in value
        or value.endswith(".lock")
    ):
        raise ValueError(f"{field} must be a safe Git ref token")
    return value


def _require_opt_mode(value: object, field: str) -> str | None:
    if value is None:
        return None
    if value not in GIT_FILE_MODES:
        raise ValueError(f"{field} must be a valid Git file mode")
    return str(value)


def _canon_paths(values: tuple[str, ...] | None) -> tuple[str, ...] | None:
    if values is None:
        return None
    return tuple(sorted({normalize_read_path(p) for p in values}))


def _canon_strs(values: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(sorted(set(values)))


def _require_target_ref(ref: object) -> str:
    if (
        not isinstance(ref, str)
        or _REF_PREFIX.fullmatch(ref) is None
        or ".." in ref
        or "//" in ref
        or ref.endswith("/")
        or ref.endswith(".lock")
    ):
        raise ValueError("target_ref must be a valid Git ref under refs/")
    return ref


def _short_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


@dataclass(frozen=True, slots=True, kw_only=True)
class CrossEpicTarget:
    """Integration destination identifying a repository and target ref."""

    repository: str
    target_ref: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.repository, str)
            or _REPO.fullmatch(self.repository) is None
        ):
            raise ValueError("repository must be owner/name")
        _require_target_ref(self.target_ref)

    @property
    def repo_id(self) -> str:
        return _short_hash(self.repository)

    @property
    def target_id(self) -> str:
        return _short_hash(f"{self.repository}\0{self.target_ref}")


@dataclass(frozen=True, slots=True, kw_only=True)
class EvidenceRecordId:
    """Cross-EPIC unique identity: attempt + record kind + generation."""

    target: CrossEpicTarget
    parent_issue_number: int
    issue_number: int
    subtask_id: str
    claim_id: str
    attempt_id: str
    kind: EvidenceRecordKind
    generation: int

    def __post_init__(self) -> None:
        _require_pos_int(self.parent_issue_number, "parent_issue_number")
        _require_pos_int(self.issue_number, "issue_number")
        _require_token(self.subtask_id, "subtask_id")
        _require_token(self.claim_id, "claim_id")
        _require_token(self.attempt_id, "attempt_id")
        _require_pos_int(self.generation, "generation")

    @property
    def key(self) -> str:
        return (
            f"{self.target.target_id}:p{self.parent_issue_number}:"
            f"i{self.issue_number}:s{self.subtask_id}:c{self.claim_id}:"
            f"a{self.attempt_id}:{self.kind.value}:g{self.generation}"
        )


def evidence_record_ref(record_id: EvidenceRecordId) -> str:
    """Git ref for one immutable evidence record."""
    return (
        f"refs/orchestune/evidence/{record_id.target.target_id}/"
        f"parent-{record_id.parent_issue_number}/"
        f"attempt-{record_id.attempt_id}/{record_id.kind.value}/"
        f"gen-{record_id.generation}"
    )


def history_generation_ref(target: CrossEpicTarget, generation: int) -> str:
    """Git ref for one immutable confirmed history publication generation."""
    _require_pos_int(generation, "generation")
    return f"refs/orchestune/history/{target.target_id}/gen-{generation}"


def history_head_ref(target: CrossEpicTarget) -> str:
    """Git ref pointing to the latest confirmed history generation."""
    return f"refs/orchestune/history/{target.target_id}/head"


def index_ref(target: CrossEpicTarget) -> str:
    """Git ref storing the updatable cross-EPIC index for one target."""
    return f"refs/orchestune/index/{target.target_id}"


def compute_expected_set_digest(record_keys: tuple[str, ...]) -> str:
    """Canonical SHA-256 digest of a set of expected evidence record keys."""
    return canonical_json_sha256(
        {"schema": "expected-set-v2", "keys": sorted(set(record_keys))}
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class WriteEntry:
    """One file-level write entry with pre/post Git object metadata."""

    old_path: str | None
    new_path: str | None
    change_kind: str
    old_oid: str | None
    new_oid: str | None
    old_mode: str | None
    new_mode: str | None

    def __post_init__(self) -> None:
        if self.old_path is not None:
            object.__setattr__(self, "old_path", normalize_read_path(self.old_path))
        if self.new_path is not None:
            object.__setattr__(self, "new_path", normalize_read_path(self.new_path))
        if self.old_path is None and self.new_path is None:
            raise ValueError("write entry requires old_path or new_path")
        _require_opt_sha(self.old_oid, "old_oid")
        _require_opt_sha(self.new_oid, "new_oid")
        _require_opt_mode(self.old_mode, "old_mode")
        _require_opt_mode(self.new_mode, "new_mode")


@dataclass(frozen=True, slots=True, kw_only=True)
class WriteSet:
    """``entries=None`` means unavailable; ``entries=()`` means confirmed empty."""

    entries: tuple[WriteEntry, ...] | None

    def __post_init__(self) -> None:
        if self.entries is not None:
            ordered = tuple(
                sorted(
                    set(self.entries),
                    key=lambda e: (
                        e.old_path or "",
                        e.new_path or "",
                        e.change_kind,
                        e.old_oid or "",
                        e.new_oid or "",
                    ),
                )
            )
            object.__setattr__(self, "entries", ordered)


def _record_id_payload(rid: EvidenceRecordId) -> dict[str, Any]:
    return {
        "target": {
            "repository": rid.target.repository,
            "target_ref": rid.target.target_ref,
        },
        "parent_issue_number": rid.parent_issue_number,
        "issue_number": rid.issue_number,
        "subtask_id": rid.subtask_id,
        "claim_id": rid.claim_id,
        "attempt_id": rid.attempt_id,
        "kind": rid.kind.value,
        "generation": rid.generation,
    }


def _write_entry_payload(entry: WriteEntry) -> dict[str, Any]:
    return {
        "old_path": entry.old_path,
        "new_path": entry.new_path,
        "change_kind": entry.change_kind,
        "old_oid": entry.old_oid,
        "new_oid": entry.new_oid,
        "old_mode": entry.old_mode,
        "new_mode": entry.new_mode,
    }


@dataclass(frozen=True, slots=True, kw_only=True)
class ImplementationEvidenceV2:
    """Immutable completion-time implementation record (no future outcomes)."""

    version: int = CROSS_EPIC_SCHEMA_VERSION
    record_id: EvidenceRecordId
    parent_branch: str
    parent_target_sha: str
    input_base_sha: str
    snapshot_commits: tuple[str, ...]
    head_sha: str
    declared_footprint: tuple[str, ...] | None
    approved_footprint: tuple[str, ...] | None
    declared_reads: tuple[str, ...] | None
    shared_contracts: tuple[str, ...]
    read_evidence_digest: str | None
    read_coverage: ReadCoverage
    write_set: WriteSet
    implementation_generation: int
    fix_lineage: str
    prior_digests: tuple[str, ...] = ()
    legacy_compatibility: LegacyCompatibilityStatus = LegacyCompatibilityStatus.FULL
    missing_fields: tuple[str, ...] = ()
    digest: str | None = None

    def __post_init__(self) -> None:
        if self.version != CROSS_EPIC_SCHEMA_VERSION:
            raise ValueError("schema version must be 2")
        if self.record_id.kind is not EvidenceRecordKind.IMPLEMENTATION:
            raise ValueError("record_id.kind must be implementation")
        _require_sha(self.parent_target_sha, "parent_target_sha")
        _require_sha(self.input_base_sha, "input_base_sha")
        _require_sha(self.head_sha, "head_sha")
        for c in self.snapshot_commits:
            _require_sha(c, "snapshot_commits")
        _require_opt_digest(self.read_evidence_digest, "read_evidence_digest")
        _require_pos_int(self.implementation_generation, "implementation_generation")
        _require_opt_digest(self.digest)
        object.__setattr__(self, "snapshot_commits", _canon_strs(self.snapshot_commits))
        object.__setattr__(self, "declared_reads", _canon_paths(self.declared_reads))
        object.__setattr__(self, "shared_contracts", _canon_strs(self.shared_contracts))
        object.__setattr__(self, "prior_digests", _canon_strs(self.prior_digests))
        object.__setattr__(self, "missing_fields", _canon_strs(self.missing_fields))

    def digest_input(self) -> dict[str, Any]:
        return {
            "schema": "cross-epic-implementation-v2",
            "version": self.version,
            "record_id": _record_id_payload(self.record_id),
            "parent_branch": self.parent_branch,
            "parent_target_sha": self.parent_target_sha,
            "input_base_sha": self.input_base_sha,
            "snapshot_commits": list(self.snapshot_commits),
            "head_sha": self.head_sha,
            "declared_footprint": (
                None
                if self.declared_footprint is None
                else list(self.declared_footprint)
            ),
            "approved_footprint": (
                None
                if self.approved_footprint is None
                else list(self.approved_footprint)
            ),
            "declared_reads": (
                None if self.declared_reads is None else list(self.declared_reads)
            ),
            "shared_contracts": list(self.shared_contracts),
            "read_evidence_digest": self.read_evidence_digest,
            "read_coverage": self.read_coverage.value,
            "write_set": (
                None
                if self.write_set.entries is None
                else [_write_entry_payload(e) for e in self.write_set.entries]
            ),
            "implementation_generation": self.implementation_generation,
            "fix_lineage": self.fix_lineage,
            "prior_digests": list(self.prior_digests),
            "legacy_compatibility": self.legacy_compatibility.value,
            "missing_fields": list(self.missing_fields),
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class ParentIntegrationEvidenceV2:
    """Immutable record published atomically with a parent ref update."""

    version: int = CROSS_EPIC_SCHEMA_VERSION
    record_id: EvidenceRecordId
    pre_integration_parent_sha: str
    candidate_head_sha: str
    integration_fix_sha: str | None
    child_record_digests: tuple[str, ...]
    prior_digests: tuple[str, ...] = ()
    digest: str | None = None

    def __post_init__(self) -> None:
        if self.version != CROSS_EPIC_SCHEMA_VERSION:
            raise ValueError("schema version must be 2")
        if self.record_id.kind is not EvidenceRecordKind.PARENT_INTEGRATION:
            raise ValueError("record_id.kind must be parent_integration")
        _require_sha(self.pre_integration_parent_sha, "pre_integration_parent_sha")
        _require_sha(self.candidate_head_sha, "candidate_head_sha")
        _require_opt_sha(self.integration_fix_sha, "integration_fix_sha")
        for d in self.child_record_digests:
            _require_digest(d, "child_record_digests")
        _require_opt_digest(self.digest)
        object.__setattr__(
            self, "child_record_digests", _canon_strs(self.child_record_digests)
        )
        object.__setattr__(self, "prior_digests", _canon_strs(self.prior_digests))

    def digest_input(self) -> dict[str, Any]:
        return {
            "schema": "cross-epic-parent-integration-v2",
            "version": self.version,
            "record_id": _record_id_payload(self.record_id),
            "pre_integration_parent_sha": self.pre_integration_parent_sha,
            "candidate_head_sha": self.candidate_head_sha,
            "integration_fix_sha": self.integration_fix_sha,
            "child_record_digests": list(self.child_record_digests),
            "prior_digests": list(self.prior_digests),
        }


def compute_conflict_resources_digest(resources: Iterable[str]) -> str:
    """Canonical SHA-256 digest of a normalized conflict resource set."""
    return canonical_json_sha256(
        {
            "schema": "ww-conflict-resources-v2",
            "resources": sorted({r.strip() for r in resources if r.strip()}),
        }
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class ValidationRecordRef:
    """Pointer to an immutable C1 validation evidence record."""

    record_id: EvidenceRecordId
    record_digest: str

    def __post_init__(self) -> None:
        if self.record_id.kind is not EvidenceRecordKind.VALIDATION:
            raise ValueError("record_id.kind must be validation")
        _require_digest(self.record_digest, "record_digest")

    def to_payload(self) -> dict[str, Any]:
        return {
            "record_id": _record_id_payload(self.record_id),
            "record_digest": self.record_digest,
        }


WWPairScopeKey = tuple[str, str, int, int, str, str, str, int, str, str]
WWBindingKey = tuple[str, str, int, int, str, str, str, int, str, str, str]


@dataclass(frozen=True, slots=True, kw_only=True)
class WWResolutionEvidence:
    """Immutable W/W resolution evidence bound to an ordered parent pair and heads.

    Ordered parent numbers ``(predecessor, successor)`` are never sorted.
    """

    target: CrossEpicTarget
    predecessor_parent_issue_number: int
    successor_parent_issue_number: int
    predecessor_head_sha: str
    successor_head_sha: str
    comparison_main_sha: str
    publication_generation: int
    expected_set_digest: str
    conflict_resources_digest: str
    combined_candidate_sha: str
    rebased_on_sha: str
    predecessor_acceptance_ref: ValidationRecordRef | None = None
    successor_acceptance_ref: ValidationRecordRef | None = None
    shared_contracts_ref: ValidationRecordRef | None = None
    review_ref: ValidationRecordRef | None = None
    ci_ref: ValidationRecordRef | None = None

    def __post_init__(self) -> None:
        _require_pos_int(
            self.predecessor_parent_issue_number, "predecessor_parent_issue_number"
        )
        _require_pos_int(
            self.successor_parent_issue_number, "successor_parent_issue_number"
        )
        if self.predecessor_parent_issue_number == self.successor_parent_issue_number:
            raise ValueError("predecessor and successor parent numbers must differ")
        _require_sha(self.predecessor_head_sha, "predecessor_head_sha")
        _require_sha(self.successor_head_sha, "successor_head_sha")
        _require_sha(self.comparison_main_sha, "comparison_main_sha")
        _require_pos_int(self.publication_generation, "publication_generation")
        _require_digest(self.expected_set_digest, "expected_set_digest")
        _require_digest(self.conflict_resources_digest, "conflict_resources_digest")
        _require_sha(self.combined_candidate_sha, "combined_candidate_sha")
        _require_sha(self.rebased_on_sha, "rebased_on_sha")

    def pair_scope_key(self) -> WWPairScopeKey:
        """Ordered identity key excluding combined_candidate_sha (conflict detection)."""
        return (
            self.target.repository,
            self.target.target_ref,
            self.predecessor_parent_issue_number,
            self.successor_parent_issue_number,
            self.predecessor_head_sha,
            self.successor_head_sha,
            self.comparison_main_sha,
            self.publication_generation,
            self.expected_set_digest,
            self.conflict_resources_digest,
        )

    def binding_key(self) -> WWBindingKey:
        """Full ordered binding key including combined_candidate_sha."""
        return (*self.pair_scope_key(), self.combined_candidate_sha)

    def all_refs(self) -> tuple[tuple[str, ValidationRecordRef | None], ...]:
        """Return named verification record references."""
        return (
            ("predecessor_acceptance_ref", self.predecessor_acceptance_ref),
            ("successor_acceptance_ref", self.successor_acceptance_ref),
            ("shared_contracts_ref", self.shared_contracts_ref),
            ("review_ref", self.review_ref),
            ("ci_ref", self.ci_ref),
        )

    def to_payload(self) -> dict[str, Any]:
        return {
            "target": {
                "repository": self.target.repository,
                "target_ref": self.target.target_ref,
            },
            "predecessor_parent_issue_number": self.predecessor_parent_issue_number,
            "successor_parent_issue_number": self.successor_parent_issue_number,
            "predecessor_head_sha": self.predecessor_head_sha,
            "successor_head_sha": self.successor_head_sha,
            "comparison_main_sha": self.comparison_main_sha,
            "publication_generation": self.publication_generation,
            "expected_set_digest": self.expected_set_digest,
            "conflict_resources_digest": self.conflict_resources_digest,
            "combined_candidate_sha": self.combined_candidate_sha,
            "rebased_on_sha": self.rebased_on_sha,
            "predecessor_acceptance_ref": (
                None
                if self.predecessor_acceptance_ref is None
                else self.predecessor_acceptance_ref.to_payload()
            ),
            "successor_acceptance_ref": (
                None
                if self.successor_acceptance_ref is None
                else self.successor_acceptance_ref.to_payload()
            ),
            "shared_contracts_ref": (
                None
                if self.shared_contracts_ref is None
                else self.shared_contracts_ref.to_payload()
            ),
            "review_ref": (
                None if self.review_ref is None else self.review_ref.to_payload()
            ),
            "ci_ref": None if self.ci_ref is None else self.ci_ref.to_payload(),
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class ValidationEvidenceV2:
    """Immutable validation record bound to base, candidate, and evidence set."""

    version: int = CROSS_EPIC_SCHEMA_VERSION
    record_id: EvidenceRecordId
    base_sha: str
    candidate_head_sha: str
    evidence_set_digest: str
    required_checks: tuple[str, ...]
    ci_result: str
    review_result: str
    acceptance_result: str
    ww_resolution: WWResolutionEvidence | None = None
    prior_digests: tuple[str, ...] = ()
    digest: str | None = None

    def __post_init__(self) -> None:
        if self.version != CROSS_EPIC_SCHEMA_VERSION:
            raise ValueError("schema version must be 2")
        if self.record_id.kind is not EvidenceRecordKind.VALIDATION:
            raise ValueError("record_id.kind must be validation")
        _require_sha(self.base_sha, "base_sha")
        _require_sha(self.candidate_head_sha, "candidate_head_sha")
        _require_digest(self.evidence_set_digest, "evidence_set_digest")
        _require_opt_digest(self.digest)
        object.__setattr__(self, "required_checks", _canon_strs(self.required_checks))
        object.__setattr__(self, "prior_digests", _canon_strs(self.prior_digests))

    def digest_input(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": "cross-epic-validation-v2",
            "version": self.version,
            "record_id": _record_id_payload(self.record_id),
            "base_sha": self.base_sha,
            "candidate_head_sha": self.candidate_head_sha,
            "evidence_set_digest": self.evidence_set_digest,
            "required_checks": list(self.required_checks),
            "ci_result": self.ci_result,
            "review_result": self.review_result,
            "acceptance_result": self.acceptance_result,
            "prior_digests": list(self.prior_digests),
        }
        if self.ww_resolution is not None:
            payload["ww_resolution"] = self.ww_resolution.to_payload()
        return payload


@dataclass(frozen=True, slots=True, kw_only=True)
class MergeRequestEvidenceV2:
    """Durable pre-merge request persisted before submitting the final merge."""

    version: int = CROSS_EPIC_SCHEMA_VERSION
    record_id: EvidenceRecordId
    candidate_head_sha: str
    validation_generation: int
    evidence_set_digest: str
    operation_id: str
    permit_generation: int
    prior_digests: tuple[str, ...] = ()
    digest: str | None = None

    def __post_init__(self) -> None:
        if self.version != CROSS_EPIC_SCHEMA_VERSION:
            raise ValueError("schema version must be 2")
        if self.record_id.kind is not EvidenceRecordKind.MERGE_REQUEST:
            raise ValueError("record_id.kind must be merge_request")
        _require_sha(self.candidate_head_sha, "candidate_head_sha")
        _require_pos_int(self.validation_generation, "validation_generation")
        _require_digest(self.evidence_set_digest, "evidence_set_digest")
        _require_token(self.operation_id, "operation_id")
        _require_pos_int(self.permit_generation, "permit_generation")
        _require_opt_digest(self.digest)
        object.__setattr__(self, "prior_digests", _canon_strs(self.prior_digests))

    def digest_input(self) -> dict[str, Any]:
        return {
            "schema": "cross-epic-merge-request-v2",
            "version": self.version,
            "record_id": _record_id_payload(self.record_id),
            "candidate_head_sha": self.candidate_head_sha,
            "validation_generation": self.validation_generation,
            "evidence_set_digest": self.evidence_set_digest,
            "operation_id": self.operation_id,
            "permit_generation": self.permit_generation,
            "prior_digests": list(self.prior_digests),
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class MergeResultEvidenceV2:
    """Confirmed reconciliation result linking a merge operation to main SHA."""

    version: int = CROSS_EPIC_SCHEMA_VERSION
    record_id: EvidenceRecordId
    operation_id: str
    candidate_head_sha: str
    merged_sha: str
    reconciliation_status: str
    retained_reader_digests: tuple[str, ...]
    prior_digests: tuple[str, ...] = ()
    digest: str | None = None

    def __post_init__(self) -> None:
        if self.version != CROSS_EPIC_SCHEMA_VERSION:
            raise ValueError("schema version must be 2")
        if self.record_id.kind is not EvidenceRecordKind.MERGE_RESULT:
            raise ValueError("record_id.kind must be merge_result")
        _require_token(self.operation_id, "operation_id")
        _require_sha(self.candidate_head_sha, "candidate_head_sha")
        _require_sha(self.merged_sha, "merged_sha")
        _require_opt_digest(self.digest)
        object.__setattr__(
            self, "retained_reader_digests", _canon_strs(self.retained_reader_digests)
        )
        object.__setattr__(self, "prior_digests", _canon_strs(self.prior_digests))

    def digest_input(self) -> dict[str, Any]:
        return {
            "schema": "cross-epic-merge-result-v2",
            "version": self.version,
            "record_id": _record_id_payload(self.record_id),
            "operation_id": self.operation_id,
            "candidate_head_sha": self.candidate_head_sha,
            "merged_sha": self.merged_sha,
            "reconciliation_status": self.reconciliation_status,
            "retained_reader_digests": list(self.retained_reader_digests),
            "prior_digests": list(self.prior_digests),
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class RecoveryEvidenceV2:
    """Immutable state-transition record for holds, retries, and budgets."""

    version: int = CROSS_EPIC_SCHEMA_VERSION
    record_id: EvidenceRecordId
    hold_reason: str
    conflict_partners: tuple[str, ...]
    impact_path: tuple[str, ...]
    fix_retry_count: int
    consecutive_invalidation_budget: int
    reservation_generations: tuple[tuple[str, int], ...]
    resume_condition: str
    prior_digests: tuple[str, ...] = ()
    digest: str | None = None

    def __post_init__(self) -> None:
        if self.version != CROSS_EPIC_SCHEMA_VERSION:
            raise ValueError("schema version must be 2")
        if self.record_id.kind is not EvidenceRecordKind.RECOVERY:
            raise ValueError("record_id.kind must be recovery")
        _require_non_neg_int(self.fix_retry_count, "fix_retry_count")
        _require_non_neg_int(
            self.consecutive_invalidation_budget, "consecutive_invalidation_budget"
        )
        _require_opt_digest(self.digest)
        object.__setattr__(
            self, "conflict_partners", _canon_strs(self.conflict_partners)
        )
        object.__setattr__(self, "impact_path", _canon_strs(self.impact_path))
        object.__setattr__(
            self,
            "reservation_generations",
            tuple(sorted(self.reservation_generations)),
        )
        object.__setattr__(self, "prior_digests", _canon_strs(self.prior_digests))

    def digest_input(self) -> dict[str, Any]:
        return {
            "schema": "cross-epic-recovery-v2",
            "version": self.version,
            "record_id": _record_id_payload(self.record_id),
            "hold_reason": self.hold_reason,
            "conflict_partners": list(self.conflict_partners),
            "impact_path": list(self.impact_path),
            "fix_retry_count": self.fix_retry_count,
            "consecutive_invalidation_budget": self.consecutive_invalidation_budget,
            "reservation_generations": [
                [k, v] for k, v in self.reservation_generations
            ],
            "resume_condition": self.resume_condition,
            "prior_digests": list(self.prior_digests),
        }


CrossEpicRecord = (
    ImplementationEvidenceV2
    | ParentIntegrationEvidenceV2
    | ValidationEvidenceV2
    | MergeRequestEvidenceV2
    | MergeResultEvidenceV2
    | RecoveryEvidenceV2
)


_RecordT = TypeVar("_RecordT", bound=CrossEpicRecord)


def seal_cross_epic_record(record: _RecordT) -> _RecordT:
    """Compute and attach canonical SHA-256 digest to a stage record."""
    return replace(record, digest=canonical_json_sha256(record.digest_input()))


@dataclass(frozen=True, slots=True, kw_only=True)
class ReaderRetentionRecord:
    """Retention/exclusion tracking record required by §4.4."""

    reader_record_id: EvidenceRecordId
    reader_digest: str
    status: RetentionStatus
    exclusion_rationale: str | None
    related_parent_issues: tuple[int, ...]
    protected: bool
    unresolved_related_parents: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        _require_digest(self.reader_digest, "reader_digest")
        if self.status is RetentionStatus.EXCLUDED:
            if not self.exclusion_rationale or not self.exclusion_rationale.strip():
                raise ValueError("excluded reader requires non-empty rationale")
            if self.unresolved_related_parents:
                raise ValueError(
                    "cannot exclude reader with unresolved related parents"
                )


@dataclass(frozen=True, slots=True, kw_only=True)
class ConfirmedHistoryEntry:
    """One append-only confirmed history event defining expected evidence."""

    version: int = CROSS_EPIC_SCHEMA_VERSION
    sequence: int
    publication_generation: int
    event_kind: str
    target: CrossEpicTarget
    parent_issue_number: int | None
    parent_sha: str | None
    main_sha: str
    expected_record_keys: tuple[str, ...]
    expected_set_digest: str
    record_digest: str | None
    previous_history_digest: str | None
    digest: str | None = None

    def __post_init__(self) -> None:
        if self.version != CROSS_EPIC_SCHEMA_VERSION:
            raise ValueError("schema version must be 2")
        _require_pos_int(self.sequence, "sequence")
        _require_pos_int(self.publication_generation, "publication_generation")
        _require_opt_sha(self.parent_sha, "parent_sha")
        _require_sha(self.main_sha, "main_sha")
        _require_digest(self.expected_set_digest, "expected_set_digest")
        _require_opt_digest(self.record_digest, "record_digest")
        _require_opt_digest(self.previous_history_digest, "previous_history_digest")
        _require_opt_digest(self.digest)
        object.__setattr__(
            self, "expected_record_keys", _canon_strs(self.expected_record_keys)
        )

    def digest_input(self) -> dict[str, Any]:
        return {
            "schema": "cross-epic-history-v2",
            "version": self.version,
            "sequence": self.sequence,
            "publication_generation": self.publication_generation,
            "event_kind": self.event_kind,
            "target": {
                "repository": self.target.repository,
                "target_ref": self.target.target_ref,
            },
            "parent_issue_number": self.parent_issue_number,
            "parent_sha": self.parent_sha,
            "main_sha": self.main_sha,
            "expected_record_keys": list(self.expected_record_keys),
            "expected_set_digest": self.expected_set_digest,
            "record_digest": self.record_digest,
            "previous_history_digest": self.previous_history_digest,
        }


def seal_history_entry(entry: ConfirmedHistoryEntry) -> ConfirmedHistoryEntry:
    return replace(entry, digest=canonical_json_sha256(entry.digest_input()))


@dataclass(frozen=True, slots=True, kw_only=True)
class IndexEntryV2:
    """One pointer inside the updatable cross-EPIC index."""

    record_id: EvidenceRecordId
    record_digest: str
    ref_name: str

    def __post_init__(self) -> None:
        _require_digest(self.record_digest, "record_digest")
        _require_target_ref(self.ref_name)


@dataclass(frozen=True, slots=True, kw_only=True)
class CrossEpicIndexV2:
    """Updatable search index for one target (never sole source of expected set)."""

    version: int = CROSS_EPIC_SCHEMA_VERSION
    target: CrossEpicTarget
    publication_generation: int
    main_sha: str
    parent_shas: tuple[tuple[int, str], ...]
    expected_set_digest: str
    history_digest: str
    entries: tuple[IndexEntryV2, ...]
    digest: str | None = None

    def __post_init__(self) -> None:
        if self.version != CROSS_EPIC_SCHEMA_VERSION:
            raise ValueError("schema version must be 2")
        _require_pos_int(self.publication_generation, "publication_generation")
        _require_sha(self.main_sha, "main_sha")
        _require_digest(self.expected_set_digest, "expected_set_digest")
        _require_digest(self.history_digest, "history_digest")
        _require_opt_digest(self.digest)
        for _parent, sha in self.parent_shas:
            _require_sha(sha, "parent_sha")
        object.__setattr__(self, "parent_shas", tuple(sorted(self.parent_shas)))

    def digest_input(self) -> dict[str, Any]:
        return {
            "schema": "cross-epic-index-v2",
            "version": self.version,
            "target": {
                "repository": self.target.repository,
                "target_ref": self.target.target_ref,
            },
            "publication_generation": self.publication_generation,
            "main_sha": self.main_sha,
            "parent_shas": [[p, s] for p, s in self.parent_shas],
            "expected_set_digest": self.expected_set_digest,
            "history_digest": self.history_digest,
            "entries": [
                {
                    "record_id": _record_id_payload(e.record_id),
                    "record_digest": e.record_digest,
                    "ref_name": e.ref_name,
                }
                for e in self.entries
            ],
        }


def seal_index(index: CrossEpicIndexV2) -> CrossEpicIndexV2:
    return replace(index, digest=canonical_json_sha256(index.digest_input()))


@dataclass(frozen=True, slots=True, kw_only=True)
class CompletenessCheckResult:
    """Result of the 7-step completeness verification procedure."""

    status: CompletenessStatus
    reasons: tuple[IncompleteReason, ...]
    detail: str
    publication_generation: int | None
    expected_set_digest: str | None
    verified_records: tuple[CrossEpicRecord, ...]
    allow_downstream_comparison: bool
    blocks_subsequent_merge: bool
