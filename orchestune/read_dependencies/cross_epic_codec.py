"""Strict JSON codec, idempotency checks, and legacy v1 adaptation for C1."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from orchestune.read_dependencies.contracts import ReadCoverage, ReadEvidenceV1
from orchestune.read_dependencies.cross_epic_contracts import (
    ConfirmedHistoryEntry,
    CrossEpicIndexV2,
    CrossEpicRecord,
    CrossEpicTarget,
    EvidenceRecordId,
    EvidenceRecordKind,
    ImplementationEvidenceV2,
    IndexEntryV2,
    LegacyCompatibilityStatus,
    MergeRequestEvidenceV2,
    MergeResultEvidenceV2,
    ParentIntegrationEvidenceV2,
    RecoveryEvidenceV2,
    ValidationEvidenceV2,
    ValidationRecordRef,
    WriteEntry,
    WriteSet,
    WWResolutionEvidence,
    seal_cross_epic_record,
    seal_history_entry,
    seal_index,
)

_SCHEMA_TO_KIND = {
    "cross-epic-implementation-v2": EvidenceRecordKind.IMPLEMENTATION,
    "cross-epic-parent-integration-v2": EvidenceRecordKind.PARENT_INTEGRATION,
    "cross-epic-validation-v2": EvidenceRecordKind.VALIDATION,
    "cross-epic-merge-request-v2": EvidenceRecordKind.MERGE_REQUEST,
    "cross-epic-merge-result-v2": EvidenceRecordKind.MERGE_RESULT,
    "cross-epic-recovery-v2": EvidenceRecordKind.RECOVERY,
}


def _require_mapping(value: object, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError(f"{label} must be a mapping")
    return value


def _require_exact_keys(raw: Mapping[str, Any], keys: set[str], label: str) -> None:
    if set(raw) != keys:
        missing = sorted(keys - set(raw))
        unknown = sorted(set(raw) - keys)
        raise ValueError(
            f"{label} fields mismatch: missing={missing} unknown={unknown}"
        )


def _opt_str_tuple(value: object, field: str) -> tuple[str, ...] | None:
    if value is None:
        return None
    if isinstance(value, str) or not isinstance(value, list):
        raise TypeError(f"{field} must be a list or null")
    return tuple(value)


def _str_tuple(value: object, field: str) -> tuple[str, ...]:
    if isinstance(value, str) or not isinstance(value, list):
        raise TypeError(f"{field} must be a list")
    return tuple(value)


def _parse_target(value: object) -> CrossEpicTarget:
    raw = _require_mapping(value, "target")
    _require_exact_keys(raw, {"repository", "target_ref"}, "target")
    return CrossEpicTarget(repository=raw["repository"], target_ref=raw["target_ref"])


def _parse_record_id(value: object) -> EvidenceRecordId:
    raw = _require_mapping(value, "record_id")
    keys = {
        "target",
        "parent_issue_number",
        "issue_number",
        "subtask_id",
        "claim_id",
        "attempt_id",
        "kind",
        "generation",
    }
    _require_exact_keys(raw, keys, "record_id")
    return EvidenceRecordId(
        target=_parse_target(raw["target"]),
        parent_issue_number=raw["parent_issue_number"],
        issue_number=raw["issue_number"],
        subtask_id=raw["subtask_id"],
        claim_id=raw["claim_id"],
        attempt_id=raw["attempt_id"],
        kind=EvidenceRecordKind(raw["kind"]),
        generation=raw["generation"],
    )


def _parse_write_set(value: object) -> WriteSet:
    if value is None:
        return WriteSet(entries=None)
    if not isinstance(value, list):
        raise TypeError("write_set must be a list or null")
    entries = []
    keys = {
        "old_path",
        "new_path",
        "change_kind",
        "old_oid",
        "new_oid",
        "old_mode",
        "new_mode",
    }
    for item in value:
        raw = _require_mapping(item, "write_entry")
        _require_exact_keys(raw, keys, "write_entry")
        entries.append(WriteEntry(**raw))
    return WriteSet(entries=tuple(entries))


def evidence_record_to_dict(record: CrossEpicRecord) -> dict[str, Any]:
    sealed = seal_cross_epic_record(record)
    if record.digest is not None and record.digest != sealed.digest:
        raise ValueError("evidence record digest does not match payload")
    payload: dict[str, Any] = sealed.digest_input()
    payload["digest"] = sealed.digest
    return payload


_IMPL_KEYS = {
    "schema",
    "version",
    "record_id",
    "parent_branch",
    "parent_target_sha",
    "input_base_sha",
    "snapshot_commits",
    "head_sha",
    "declared_footprint",
    "approved_footprint",
    "declared_reads",
    "shared_contracts",
    "read_evidence_digest",
    "read_coverage",
    "write_set",
    "implementation_generation",
    "fix_lineage",
    "prior_digests",
    "legacy_compatibility",
    "missing_fields",
    "digest",
}


def _parse_impl(raw: Mapping[str, Any]) -> ImplementationEvidenceV2:
    _require_exact_keys(raw, _IMPL_KEYS, "implementation record")

    return ImplementationEvidenceV2(
        version=raw["version"],
        record_id=_parse_record_id(raw["record_id"]),
        parent_branch=raw["parent_branch"],
        parent_target_sha=raw["parent_target_sha"],
        input_base_sha=raw["input_base_sha"],
        snapshot_commits=_str_tuple(raw["snapshot_commits"], "snapshot_commits"),
        head_sha=raw["head_sha"],
        declared_footprint=_opt_str_tuple(
            raw["declared_footprint"], "declared_footprint"
        ),
        approved_footprint=_opt_str_tuple(
            raw["approved_footprint"], "approved_footprint"
        ),
        declared_reads=_opt_str_tuple(raw["declared_reads"], "declared_reads"),
        shared_contracts=_str_tuple(raw["shared_contracts"], "shared_contracts"),
        read_evidence_digest=raw["read_evidence_digest"],
        read_coverage=ReadCoverage(raw["read_coverage"]),
        write_set=_parse_write_set(raw["write_set"]),
        implementation_generation=raw["implementation_generation"],
        fix_lineage=raw["fix_lineage"],
        prior_digests=_str_tuple(raw["prior_digests"], "prior_digests"),
        legacy_compatibility=LegacyCompatibilityStatus(raw["legacy_compatibility"]),
        missing_fields=_str_tuple(raw["missing_fields"], "missing_fields"),
    )


def _parse_parent_int(raw: Mapping[str, Any]) -> ParentIntegrationEvidenceV2:
    keys = {
        "schema",
        "version",
        "record_id",
        "pre_integration_parent_sha",
        "candidate_head_sha",
        "integration_fix_sha",
        "child_record_digests",
        "prior_digests",
        "digest",
    }
    _require_exact_keys(raw, keys, "parent integration record")
    return ParentIntegrationEvidenceV2(
        version=raw["version"],
        record_id=_parse_record_id(raw["record_id"]),
        pre_integration_parent_sha=raw["pre_integration_parent_sha"],
        candidate_head_sha=raw["candidate_head_sha"],
        integration_fix_sha=raw["integration_fix_sha"],
        child_record_digests=_str_tuple(
            raw["child_record_digests"], "child_record_digests"
        ),
        prior_digests=_str_tuple(raw["prior_digests"], "prior_digests"),
    )


_WW_RESOLUTION_KEYS = {
    "target",
    "predecessor_parent_issue_number",
    "successor_parent_issue_number",
    "predecessor_head_sha",
    "successor_head_sha",
    "comparison_main_sha",
    "publication_generation",
    "expected_set_digest",
    "conflict_resources_digest",
    "combined_candidate_sha",
    "rebased_on_sha",
    "predecessor_acceptance_ref",
    "successor_acceptance_ref",
    "shared_contracts_ref",
    "review_ref",
    "ci_ref",
}


def _parse_opt_validation_ref(value: object, label: str) -> ValidationRecordRef | None:
    if value is None:
        return None
    raw = _require_mapping(value, label)
    _require_exact_keys(raw, {"record_id", "record_digest"}, label)
    return ValidationRecordRef(
        record_id=_parse_record_id(raw["record_id"]),
        record_digest=raw["record_digest"],
    )


def ww_resolution_to_dict(ww: WWResolutionEvidence) -> dict[str, Any]:
    """Serialize a WWResolutionEvidence payload without altering pair order."""
    return ww.to_payload()


def parse_ww_resolution(value: object) -> WWResolutionEvidence:
    """Strictly parse a WWResolutionEvidence mapping."""
    raw = _require_mapping(value, "ww_resolution")
    _require_exact_keys(raw, _WW_RESOLUTION_KEYS, "ww_resolution")
    return WWResolutionEvidence(
        target=_parse_target(raw["target"]),
        predecessor_parent_issue_number=raw["predecessor_parent_issue_number"],
        successor_parent_issue_number=raw["successor_parent_issue_number"],
        predecessor_head_sha=raw["predecessor_head_sha"],
        successor_head_sha=raw["successor_head_sha"],
        comparison_main_sha=raw["comparison_main_sha"],
        publication_generation=raw["publication_generation"],
        expected_set_digest=raw["expected_set_digest"],
        conflict_resources_digest=raw["conflict_resources_digest"],
        combined_candidate_sha=raw["combined_candidate_sha"],
        rebased_on_sha=raw["rebased_on_sha"],
        predecessor_acceptance_ref=_parse_opt_validation_ref(
            raw["predecessor_acceptance_ref"], "predecessor_acceptance_ref"
        ),
        successor_acceptance_ref=_parse_opt_validation_ref(
            raw["successor_acceptance_ref"], "successor_acceptance_ref"
        ),
        shared_contracts_ref=_parse_opt_validation_ref(
            raw["shared_contracts_ref"], "shared_contracts_ref"
        ),
        review_ref=_parse_opt_validation_ref(raw["review_ref"], "review_ref"),
        ci_ref=_parse_opt_validation_ref(raw["ci_ref"], "ci_ref"),
    )


_VALIDATION_BASE_KEYS = {
    "schema",
    "version",
    "record_id",
    "base_sha",
    "candidate_head_sha",
    "evidence_set_digest",
    "required_checks",
    "ci_result",
    "review_result",
    "acceptance_result",
    "prior_digests",
    "digest",
}


def _parse_validation(raw: Mapping[str, Any]) -> ValidationEvidenceV2:
    allowed_with_ww = _VALIDATION_BASE_KEYS | {"ww_resolution"}
    if set(raw) not in (_VALIDATION_BASE_KEYS, allowed_with_ww):
        missing = sorted(_VALIDATION_BASE_KEYS - set(raw))
        unknown = sorted(set(raw) - allowed_with_ww)
        raise ValueError(
            f"validation record fields mismatch: missing={missing} unknown={unknown}"
        )
    ww_raw = raw.get("ww_resolution")
    ww = None if ww_raw is None else parse_ww_resolution(ww_raw)
    return ValidationEvidenceV2(
        version=raw["version"],
        record_id=_parse_record_id(raw["record_id"]),
        base_sha=raw["base_sha"],
        candidate_head_sha=raw["candidate_head_sha"],
        evidence_set_digest=raw["evidence_set_digest"],
        required_checks=_str_tuple(raw["required_checks"], "required_checks"),
        ci_result=raw["ci_result"],
        review_result=raw["review_result"],
        acceptance_result=raw["acceptance_result"],
        ww_resolution=ww,
        prior_digests=_str_tuple(raw["prior_digests"], "prior_digests"),
    )


def _parse_merge_request(raw: Mapping[str, Any]) -> MergeRequestEvidenceV2:
    keys = {
        "schema",
        "version",
        "record_id",
        "candidate_head_sha",
        "validation_generation",
        "evidence_set_digest",
        "operation_id",
        "permit_generation",
        "prior_digests",
        "digest",
    }
    _require_exact_keys(raw, keys, "merge request record")
    return MergeRequestEvidenceV2(
        version=raw["version"],
        record_id=_parse_record_id(raw["record_id"]),
        candidate_head_sha=raw["candidate_head_sha"],
        validation_generation=raw["validation_generation"],
        evidence_set_digest=raw["evidence_set_digest"],
        operation_id=raw["operation_id"],
        permit_generation=raw["permit_generation"],
        prior_digests=_str_tuple(raw["prior_digests"], "prior_digests"),
    )


def _parse_merge_result(raw: Mapping[str, Any]) -> MergeResultEvidenceV2:
    keys = {
        "schema",
        "version",
        "record_id",
        "operation_id",
        "candidate_head_sha",
        "merged_sha",
        "reconciliation_status",
        "retained_reader_digests",
        "prior_digests",
        "digest",
    }
    _require_exact_keys(raw, keys, "merge result record")
    return MergeResultEvidenceV2(
        version=raw["version"],
        record_id=_parse_record_id(raw["record_id"]),
        operation_id=raw["operation_id"],
        candidate_head_sha=raw["candidate_head_sha"],
        merged_sha=raw["merged_sha"],
        reconciliation_status=raw["reconciliation_status"],
        retained_reader_digests=_str_tuple(
            raw["retained_reader_digests"], "retained_reader_digests"
        ),
        prior_digests=_str_tuple(raw["prior_digests"], "prior_digests"),
    )


def _parse_recovery(raw: Mapping[str, Any]) -> RecoveryEvidenceV2:
    keys = {
        "schema",
        "version",
        "record_id",
        "hold_reason",
        "conflict_partners",
        "impact_path",
        "fix_retry_count",
        "consecutive_invalidation_budget",
        "reservation_generations",
        "resume_condition",
        "prior_digests",
        "digest",
    }
    _require_exact_keys(raw, keys, "recovery record")
    gens = raw["reservation_generations"]
    if not isinstance(gens, list):
        raise TypeError("reservation_generations must be a list")
    return RecoveryEvidenceV2(
        version=raw["version"],
        record_id=_parse_record_id(raw["record_id"]),
        hold_reason=raw["hold_reason"],
        conflict_partners=_str_tuple(raw["conflict_partners"], "conflict_partners"),
        impact_path=_str_tuple(raw["impact_path"], "impact_path"),
        fix_retry_count=raw["fix_retry_count"],
        consecutive_invalidation_budget=raw["consecutive_invalidation_budget"],
        reservation_generations=tuple((k, v) for k, v in gens),
        resume_condition=raw["resume_condition"],
        prior_digests=_str_tuple(raw["prior_digests"], "prior_digests"),
    )


_PARSERS: dict[EvidenceRecordKind, Callable[[Mapping[str, Any]], CrossEpicRecord]] = {
    EvidenceRecordKind.IMPLEMENTATION: _parse_impl,
    EvidenceRecordKind.PARENT_INTEGRATION: _parse_parent_int,
    EvidenceRecordKind.VALIDATION: _parse_validation,
    EvidenceRecordKind.MERGE_REQUEST: _parse_merge_request,
    EvidenceRecordKind.MERGE_RESULT: _parse_merge_result,
    EvidenceRecordKind.RECOVERY: _parse_recovery,
}


def parse_evidence_record(mapping: object) -> CrossEpicRecord:
    """Parse any v2 stage record and reject tampered/missing digests."""
    raw = _require_mapping(mapping, "evidence record")
    schema = raw.get("schema")
    kind = _SCHEMA_TO_KIND.get(str(schema))
    if kind is None:
        raise ValueError(f"unknown evidence record schema: {schema}")
    record = seal_cross_epic_record(_PARSERS[kind](raw))
    if raw.get("digest") != record.digest:
        raise ValueError("evidence record digest does not match payload")
    return record


def history_entry_to_dict(entry: ConfirmedHistoryEntry) -> dict[str, Any]:
    sealed = seal_history_entry(entry)
    if entry.digest is not None and entry.digest != sealed.digest:
        raise ValueError("history entry digest does not match payload")
    payload = sealed.digest_input()
    payload["digest"] = sealed.digest
    return payload


def parse_history_entry(mapping: object) -> ConfirmedHistoryEntry:
    raw = _require_mapping(mapping, "history entry")
    keys = {
        "schema",
        "version",
        "sequence",
        "publication_generation",
        "event_kind",
        "target",
        "parent_issue_number",
        "parent_sha",
        "main_sha",
        "expected_record_keys",
        "expected_set_digest",
        "record_digest",
        "previous_history_digest",
        "digest",
    }
    _require_exact_keys(raw, keys, "history entry")
    if raw["schema"] != "cross-epic-history-v2":
        raise ValueError("schema must be cross-epic-history-v2")
    entry = seal_history_entry(
        ConfirmedHistoryEntry(
            version=raw["version"],
            sequence=raw["sequence"],
            publication_generation=raw["publication_generation"],
            event_kind=raw["event_kind"],
            target=_parse_target(raw["target"]),
            parent_issue_number=raw["parent_issue_number"],
            parent_sha=raw["parent_sha"],
            main_sha=raw["main_sha"],
            expected_record_keys=_str_tuple(
                raw["expected_record_keys"], "expected_record_keys"
            ),
            expected_set_digest=raw["expected_set_digest"],
            record_digest=raw["record_digest"],
            previous_history_digest=raw["previous_history_digest"],
        )
    )
    if raw["digest"] != entry.digest:
        raise ValueError("history entry digest does not match payload")
    return entry


def cross_epic_index_to_dict(index: CrossEpicIndexV2) -> dict[str, Any]:
    sealed = seal_index(index)
    if index.digest is not None and index.digest != sealed.digest:
        raise ValueError("index digest does not match payload")
    payload = sealed.digest_input()
    payload["digest"] = sealed.digest
    return payload


_INDEX_KEYS = {
    "schema",
    "version",
    "target",
    "publication_generation",
    "main_sha",
    "parent_shas",
    "expected_set_digest",
    "history_digest",
    "entries",
    "digest",
}


def _parse_index_entries(raw_entries: object) -> tuple[IndexEntryV2, ...]:
    if not isinstance(raw_entries, list):
        raise TypeError("index entries must be a list")
    entries = []
    for item in raw_entries:
        em = _require_mapping(item, "index entry")
        _require_exact_keys(
            em, {"record_id", "record_digest", "ref_name"}, "index entry"
        )
        entries.append(
            IndexEntryV2(
                record_id=_parse_record_id(em["record_id"]),
                record_digest=em["record_digest"],
                ref_name=em["ref_name"],
            )
        )
    return tuple(entries)


def parse_cross_epic_index(mapping: object) -> CrossEpicIndexV2:
    raw = _require_mapping(mapping, "cross-epic index")
    _require_exact_keys(raw, _INDEX_KEYS, "cross-epic index")
    if raw["schema"] != "cross-epic-index-v2":
        raise ValueError("schema must be cross-epic-index-v2")
    parent_shas = raw["parent_shas"]
    if not isinstance(parent_shas, list):
        raise TypeError("parent_shas must be a list")
    idx = seal_index(
        CrossEpicIndexV2(
            version=raw["version"],
            target=_parse_target(raw["target"]),
            publication_generation=raw["publication_generation"],
            main_sha=raw["main_sha"],
            parent_shas=tuple((p, s) for p, s in parent_shas),
            expected_set_digest=raw["expected_set_digest"],
            history_digest=raw["history_digest"],
            entries=_parse_index_entries(raw["entries"]),
        )
    )
    if raw["digest"] != idx.digest:
        raise ValueError("index digest does not match payload")
    return idx


def check_idempotent_resend(
    existing: CrossEpicRecord, incoming: CrossEpicRecord
) -> bool:
    """Return True if identical resend; raise ValueError on conflicting content."""
    s_existing = seal_cross_epic_record(existing)
    s_incoming = seal_cross_epic_record(incoming)
    if s_existing.record_id != s_incoming.record_id:
        raise ValueError("cannot compare different record_ids for idempotency")
    if s_existing.digest != s_incoming.digest:
        raise ValueError("conflicting content for same record_id")
    return True


def _legacy_missing_and_commits(
    legacy: ReadEvidenceV1,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    missing = [
        "declared_footprint",
        "approved_footprint",
        "write_set",
        "shared_contracts",
    ]
    if legacy.declared_reads is None:
        missing.append("declared_reads")
    obs_commits = (
        obs.snapshot_commit for obs in legacy.observations if obs.snapshot_commit
    )
    commits = tuple(sorted({legacy.input_base_sha, *obs_commits}))
    return tuple(sorted(missing)), commits


def adapt_legacy_read_evidence_v1(
    legacy: ReadEvidenceV1,
    *,
    target: CrossEpicTarget,
    parent_issue_number: int,
    parent_branch: str,
    parent_target_sha: str,
    subtask_id: str,
    attempt_id: str,
    generation: int = 1,
) -> ImplementationEvidenceV2:
    """Adapt v1 ReadEvidence without backfilling missing R/W as empty sets."""
    missing, snapshot_commits = _legacy_missing_and_commits(legacy)
    return seal_cross_epic_record(
        ImplementationEvidenceV2(
            record_id=EvidenceRecordId(
                target=target,
                parent_issue_number=parent_issue_number,
                issue_number=legacy.issue_number,
                subtask_id=subtask_id,
                claim_id=legacy.claim_id,
                attempt_id=attempt_id,
                kind=EvidenceRecordKind.IMPLEMENTATION,
                generation=generation,
            ),
            parent_branch=parent_branch,
            parent_target_sha=parent_target_sha,
            input_base_sha=legacy.input_base_sha,
            snapshot_commits=snapshot_commits,
            head_sha=legacy.head_sha,
            declared_footprint=None,
            approved_footprint=None,
            declared_reads=legacy.declared_reads,
            shared_contracts=(),
            read_evidence_digest=legacy.digest,
            read_coverage=legacy.coverage,
            write_set=WriteSet(entries=None),
            implementation_generation=generation,
            fix_lineage=f"legacy-{parent_issue_number}-{legacy.issue_number}",
            legacy_compatibility=LegacyCompatibilityStatus.LEGACY_V1_MISSING_FIELDS,
            missing_fields=tuple(sorted(missing)),
        )
    )
