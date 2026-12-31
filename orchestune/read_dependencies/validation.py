"""Strict read-validation blocks and exact round/head/report/candidate binding.

This checks coverage and identity, never the reviewer's semantic reasoning.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from orchestune.read_dependencies.contracts import (
    READ_VALIDATION_MARKER,
    CandidateConclusion,
    CandidateJudgment,
    ReadCoverage,
    ReadValidationV1,
)
from orchestune.read_dependencies.cross_epic_contracts import (
    CompletenessCheckResult,
    CompletenessStatus,
    CrossEpicTarget,
    ImplementationEvidenceV2,
    IncompleteReason,
    LegacyCompatibilityStatus,
    seal_cross_epic_record,
)

_FIELDS = frozenset(
    {"version", "round_number", "head_sha", "report_digest", "decisions"}
)
_DECISION_FIELDS = frozenset({"candidate_id", "conclusion", "rationale"})


def parse_read_validation(body: str) -> ReadValidationV1:
    """Require exactly one fenced JSON block; reject duplicate keys and IDs."""
    blocks = re.findall(
        rf"^```{READ_VALIDATION_MARKER}[^\S\n]*\n(.*?)^```[^\S\n]*$",
        body,
        re.M | re.S,
    )
    openers = re.findall(rf"^```{READ_VALIDATION_MARKER}\b", body, re.M)
    if len(blocks) != 1 or len(openers) != 1:
        raise ValueError("exactly one orchestune-read-validation block is required")
    try:
        raw = json.loads(
            blocks[0],
            object_pairs_hook=_unique_object,
            parse_constant=_invalid_constant,
        )
    except json.JSONDecodeError as error:
        raise ValueError("invalid read-validation JSON") from error
    data = _object(raw, _FIELDS)
    version = data["version"]
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        raise ValueError("version must be integer 1")
    if not isinstance(data["decisions"], list):
        raise ValueError("decisions must be a list")
    return ReadValidationV1(
        version=data["version"],
        round_number=data["round_number"],
        head_sha=data["head_sha"],
        report_digest=data["report_digest"],
        decisions=tuple(_decision(item) for item in data["decisions"]),
    )


def validate_read_validation(
    validation: ReadValidationV1,
    *,
    round_number: int,
    head_sha: str,
    report_digest: str,
    candidate_ids: tuple[str, ...],
) -> None:
    """Reject stale bindings, inexact coverage, and unknown conclusions."""
    if (
        validation.round_number != round_number
        or validation.head_sha != head_sha
        or validation.report_digest != report_digest
    ):
        raise ValueError("round/head/report digest mismatch")
    ids = [item.candidate_id for item in validation.decisions]
    if (
        len(ids) != len(set(ids))
        or len(candidate_ids) != len(set(candidate_ids))
        or set(ids) != set(candidate_ids)
    ):
        raise ValueError("candidate decisions must cover all IDs exactly once")
    if any(
        item.conclusion
        not in (CandidateConclusion.COMPATIBLE, CandidateConclusion.REPAIRED)
        for item in validation.decisions
    ):
        raise ValueError("unknown candidate conclusion cannot pass")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for key, value in pairs:
        if key in data:
            raise ValueError(f"duplicate JSON key: {key}")
        data[key] = value
    return data


def _invalid_constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant: {value}")


def _object(value: object, keys: frozenset[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError("read-validation object has missing or unexpected fields")
    return value


def _decision(value: object) -> CandidateJudgment:
    data = _object(value, _DECISION_FIELDS)
    if any(not isinstance(data[key], str) or not data[key].strip() for key in data):
        raise ValueError("candidate decision fields must be nonempty strings")
    return CandidateJudgment(
        candidate_id=data["candidate_id"],
        conclusion=CandidateConclusion(data["conclusion"]),
        rationale=data["rationale"],
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class CrossEpicInputValidationResult:
    """Fail-closed validation summary for cross-EPIC conflict graph inputs."""

    complete: bool
    reasons: tuple[IncompleteReason, ...]
    unknown_scopes: tuple[str, ...]
    detail: str


def validate_cross_epic_completeness_input(
    completeness: CompletenessCheckResult,
    *,
    expected_target: CrossEpicTarget | None = None,
    expected_main_sha: str | None = None,
) -> CrossEpicInputValidationResult:
    """Verify C1 completeness output before allowing conflict comparison.

    Rejects missing, non-complete, or mismatched target results without ever
    treating unknown inputs as empty or non-conflicting.
    """
    if not isinstance(completeness, CompletenessCheckResult):
        return CrossEpicInputValidationResult(
            complete=False,
            reasons=(IncompleteReason.MISSING_HISTORY,),
            unknown_scopes=("repository",),
            detail="completeness result is missing or invalid",
        )
    reasons = list(completeness.reasons)
    if (
        completeness.status is not CompletenessStatus.COMPLETE
        or not completeness.allow_downstream_comparison
    ):
        if not reasons:
            reasons.append(IncompleteReason.MISSING_HISTORY)
        return CrossEpicInputValidationResult(
            complete=False,
            reasons=tuple(sorted(set(reasons))),
            unknown_scopes=("repository",),
            detail=completeness.detail,
        )
    if expected_target is not None:
        for record in completeness.verified_records:
            if record.record_id.target != expected_target:
                reasons.append(IncompleteReason.IDENTITY_MISMATCH)
    if expected_main_sha is not None and not expected_main_sha.strip():
        reasons.append(IncompleteReason.MAIN_HISTORY_MISMATCH)
    if reasons:
        unique = tuple(sorted(set(reasons)))
        return CrossEpicInputValidationResult(
            complete=False,
            reasons=unique,
            unknown_scopes=("repository",),
            detail="cross-EPIC completeness target/main validation failed",
        )
    return CrossEpicInputValidationResult(
        complete=True,
        reasons=(),
        unknown_scopes=(),
        detail="cross-EPIC completeness verified",
    )


def validate_reader_evidence_identity(
    record: ImplementationEvidenceV2,
    *,
    expected_target: CrossEpicTarget,
) -> tuple[IncompleteReason, ...]:
    """Validate one implementation evidence record for cross-EPIC graph use."""
    reasons: list[IncompleteReason] = []
    if record.record_id.target != expected_target:
        reasons.append(IncompleteReason.IDENTITY_MISMATCH)
    sealed = seal_cross_epic_record(record)
    if record.digest is None or record.digest != sealed.digest:
        reasons.append(IncompleteReason.DIGEST_MISMATCH)
    if (
        record.read_coverage is not ReadCoverage.COMPLETE
        or record.declared_reads is None
        or record.write_set.entries is None
        or record.legacy_compatibility is not LegacyCompatibilityStatus.FULL
    ):
        reasons.append(IncompleteReason.MISSING_OBJECT)
    return tuple(sorted(set(reasons)))


class CrossEpicStaleClassification(StrEnum):
    """Six canonical C5a stale classifications."""

    EVIDENCE_INCOMPLETE = "EVIDENCE_INCOMPLETE"
    INTEGRATION_FIX_REQUIRED = "INTEGRATION_FIX_REQUIRED"
    REIMPLEMENTATION_REQUIRED = "REIMPLEMENTATION_REQUIRED"
    REVALIDATION_REQUIRED = "REVALIDATION_REQUIRED"
    REVALIDATED = "REVALIDATED"
    UNAFFECTED = "UNAFFECTED"


class VerificationKind(StrEnum):
    """Required verification types tracked across cross-EPIC candidates."""

    ACCEPTANCE_TEST = "acceptance_test"
    SHARED_CONTRACT = "shared_contract"
    CI = "ci"
    REVIEW = "review"
    PRIOR_OUTCOME_RETENTION = "prior_outcome_retention"


class VerificationStatus(StrEnum):
    """Outcome state of a single required verification item."""

    PASSED = "passed"
    FAILED = "failed"
    MISSING = "missing"
    PENDING = "pending"
    RUNNING = "running"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"
    STALE = "stale"


@dataclass(frozen=True, slots=True, kw_only=True)
class VerificationEvidenceItem:
    """One collected or expected verification result bound to a candidate."""

    kind: VerificationKind
    status: VerificationStatus
    requirement_id: str
    target_head_sha: str | None = None
    candidate_id: str | None = None
    base_sha: str | None = None
    validation_generation: int | None = None
    evidence_digest: str | None = None
    expected_set_digest: str | None = None
    identity_verified: bool = True
    fix_target: str | None = None
    fix_target_confirmed: bool = False
    permission_confirmed: bool = True
    detail: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class CandidateEvaluationState:
    """Normalized inputs for the C5a 8-row priority decision table."""

    candidate_determined: bool = True
    candidate_id: str = ""
    candidate_head_sha: str = ""
    base_sha: str = ""
    has_direct_impact: bool = False
    has_indirect_impact: bool = False
    integration_fix_required: bool = False
    prior_outcome_lost: bool = False
    prior_outcome_check_unavailable: bool = False
    acceptance_failed: bool = False
    fix_target: str | None = None
    fix_target_confirmed: bool = False
    review_rejected_unknown_scope: bool = False
    verifications: tuple[VerificationEvidenceItem, ...] = ()
    validation_generation: int = 0
    expected_set_digest: str | None = None
    actual_expected_set_digest: str | None = None
    comparison_input_digest: str | None = None
    evidence_generation: int | None = None
    identity_verified: bool = True
    processing_scope_known: bool = True
    missing_inputs: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class StaleClassificationDecision:
    """Deterministic C5a classification result preserving all reasons."""

    primary: CrossEpicStaleClassification
    reasons: tuple[str, ...]
    secondary_classifications: tuple[CrossEpicStaleClassification, ...]
    task_classification: CrossEpicStaleClassification
    task_reasons: tuple[str, ...]
    candidate_classification: CrossEpicStaleClassification
    candidate_reasons: tuple[str, ...]
    fix_target: str | None = None
    hold_reason: str | None = None
    candidate_ci_exempt: bool = False
    keep_implementation_head: bool = False
    advance_validation_generation: bool = False
    next_validation_generation: int | None = None
    required_verifications: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class RevalidationRequest:
    """Durable C5a verification request consumed by C5b/C6b without guessing."""

    request_id: str
    parent_issue_number: int
    issue_number: int
    subtask_id: str
    attempt_id: str
    attempt_generation: int
    origin_resources: tuple[str, ...]
    observed_versions: tuple[tuple[str, str], ...]
    candidate_versions: tuple[tuple[str, str], ...]
    propagation_paths: tuple[tuple[str, ...], ...]
    required_kinds: tuple[VerificationKind, ...]
    base_sha: str
    implementation_head_sha: str
    candidate_head_sha: str
    candidate_id: str
    expected_set_digest: str
    comparison_input_digest: str
    evidence_generation: int
    identity_binding: str


@dataclass(frozen=True, slots=True, kw_only=True)
class StaleClassificationCacheKey:
    """Strict cache key; changing any field invalidates cached verdicts."""

    target_ref: str
    target_sha: str
    parent_issue_number: int
    issue_number: int
    attempt_id: str
    attempt_generation: int
    candidate_head_sha: str
    candidate_id: str
    related_parent_evidence_generations: tuple[tuple[int, int], ...]
    expected_set_digest: str
    comparison_input_digest: str
    required_verification_id: str

    def digest(self) -> str:
        payload = {
            "target_ref": self.target_ref,
            "target_sha": self.target_sha,
            "parent_issue_number": self.parent_issue_number,
            "issue_number": self.issue_number,
            "attempt_id": self.attempt_id,
            "attempt_generation": self.attempt_generation,
            "candidate_head_sha": self.candidate_head_sha,
            "candidate_id": self.candidate_id,
            "related_parent_evidence_generations": [
                [p, g] for p, g in sorted(self.related_parent_evidence_generations)
            ],
            "expected_set_digest": self.expected_set_digest,
            "comparison_input_digest": self.comparison_input_digest,
            "required_verification_id": self.required_verification_id,
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _dedupe_reasons(reasons: list[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for reason in reasons:
        if reason and reason not in seen:
            seen.add(reason)
            ordered.append(reason)
    return tuple(ordered)


def _check_p1_evidence_gaps(state: CandidateEvaluationState) -> list[str]:
    reasons: list[str] = []
    if not state.identity_verified:
        reasons.append("identity_unknown")
    if not state.processing_scope_known:
        reasons.append("processing_scope_unknown")
    if state.missing_inputs:
        reasons.extend(f"missing_input:{name}" for name in state.missing_inputs)
    if (
        not state.expected_set_digest
        or not state.actual_expected_set_digest
        or state.expected_set_digest != state.actual_expected_set_digest
    ):
        reasons.append("expected_set_mismatch")
    if not state.comparison_input_digest:
        reasons.append("comparison_input_digest_missing")
    return reasons


def _partition_verification_states(
    state: CandidateEvaluationState,
) -> tuple[list[str], list[str], list[str], list[str]]:
    unavailable: list[str] = []
    acceptance_fail: list[str] = []
    pending: list[str] = []
    hold: list[str] = []
    for item in state.verifications:
        if not item.identity_verified or item.status in (
            VerificationStatus.UNAVAILABLE,
            VerificationStatus.UNKNOWN,
        ):
            unavailable.append(f"verification_unavailable:{item.requirement_id}")
        elif item.status is VerificationStatus.FAILED:
            if item.kind is VerificationKind.REVIEW and not item.fix_target_confirmed:
                hold.append(f"review_rejected_unknown_scope:{item.requirement_id}")
            else:
                acceptance_fail.append(f"verification_failed:{item.requirement_id}")
        elif item.status in (
            VerificationStatus.MISSING,
            VerificationStatus.PENDING,
            VerificationStatus.RUNNING,
            VerificationStatus.STALE,
        ):
            pending.append(f"verification_pending:{item.requirement_id}")
    return unavailable, acceptance_fail, pending, hold


def _select_task_classification(
    state: CandidateEvaluationState,
    *,
    p1: list[str],
    p3: list[str],
    p5: list[str],
    p6: list[str],
    hold: list[str],
    impacted: bool,
) -> tuple[CrossEpicStaleClassification, tuple[str, ...]]:
    if p1:
        return CrossEpicStaleClassification.EVIDENCE_INCOMPLETE, _dedupe_reasons(p1)
    if p3:
        return CrossEpicStaleClassification.EVIDENCE_INCOMPLETE, _dedupe_reasons(p3)
    if p5 and state.fix_target_confirmed and state.candidate_determined:
        return CrossEpicStaleClassification.REIMPLEMENTATION_REQUIRED, _dedupe_reasons(
            p5
        )
    unresolved = p6 + p5 + hold
    if unresolved and impacted:
        return CrossEpicStaleClassification.REVALIDATION_REQUIRED, _dedupe_reasons(
            unresolved
        )
    if impacted:
        return CrossEpicStaleClassification.REVALIDATED, (
            "impacted_verifications_passed",
        )
    return CrossEpicStaleClassification.UNAFFECTED, ("no_direct_or_indirect_impact",)


def _assemble_priority_hits(
    state: CandidateEvaluationState,
    *,
    impacted: bool,
    p1: list[str],
    p2: list[str],
    p3: list[str],
    p4: list[str],
    p5: list[str],
    p6: list[str],
    hold: list[str],
) -> list[tuple[CrossEpicStaleClassification, list[str]]]:
    has_issue = bool(p1 or p2 or p3 or p4 or p5 or p6 or hold)
    reimpl = bool(state.candidate_determined and p5 and state.fix_target_confirmed)
    rows = (
        (bool(p1), CrossEpicStaleClassification.EVIDENCE_INCOMPLETE, p1),
        (bool(p2), CrossEpicStaleClassification.INTEGRATION_FIX_REQUIRED, p2),
        (bool(p3), CrossEpicStaleClassification.EVIDENCE_INCOMPLETE, p3),
        (bool(p4), CrossEpicStaleClassification.INTEGRATION_FIX_REQUIRED, p4),
        (reimpl, CrossEpicStaleClassification.REIMPLEMENTATION_REQUIRED, p5),
        (
            bool(p6 or p5 or hold),
            CrossEpicStaleClassification.REVALIDATION_REQUIRED,
            p6 + p5 + hold,
        ),
        (
            impacted and not has_issue,
            CrossEpicStaleClassification.REVALIDATED,
            ["impacted_verifications_passed"],
        ),
        (
            not impacted and not has_issue,
            CrossEpicStaleClassification.UNAFFECTED,
            ["no_direct_or_indirect_impact"],
        ),
    )
    matched = [(cls_val, rsn) for cond, cls_val, rsn in rows if cond]
    return matched or [
        (
            CrossEpicStaleClassification.EVIDENCE_INCOMPLETE,
            ["classification_unresolved"],
        )
    ]


def _collect_all_hits(
    state: CandidateEvaluationState,
    *,
    impacted: bool,
) -> tuple[
    list[tuple[CrossEpicStaleClassification, list[str]]],
    list[str],
    list[str],
    list[str],
    list[str],
    list[str],
]:
    p1 = _check_p1_evidence_gaps(state)
    unavailable, verif_fail, pending, hold = _partition_verification_states(state)
    if state.prior_outcome_check_unavailable:
        unavailable.append("prior_outcome_check_unavailable")
    if state.review_rejected_unknown_scope:
        hold.append("review_rejected_unknown_scope")
    det = state.candidate_determined
    p2 = (
        ["integration_fix_required_candidate_undetermined"]
        if state.integration_fix_required and not det
        else []
    )
    p4 = [
        r
        for ok, r in (
            (det and state.prior_outcome_lost, "prior_outcome_lost"),
            (det and state.integration_fix_required, "integration_fix_required"),
        )
        if ok
    ]
    p5 = list(verif_fail) + (["acceptance_failed"] if state.acceptance_failed else [])
    p6 = list(pending) + (
        ["required_verifications_missing"]
        if impacted and not state.verifications
        else []
    )
    hits = _assemble_priority_hits(
        state,
        impacted=impacted,
        p1=p1,
        p2=p2,
        p3=unavailable,
        p4=p4,
        p5=p5,
        p6=p6,
        hold=hold,
    )
    return hits, p1, unavailable, p5, p6, hold


def classify_cross_epic_staleness(
    state: CandidateEvaluationState,
) -> StaleClassificationDecision:
    """Evaluate the deterministic 8-row C5a priority decision table.

    Never exempts UNAFFECTED from candidate-wide CI on a new base/candidate.
    """
    impacted = state.has_direct_impact or state.has_indirect_impact
    hits, p1, unavailable, p5, p6, hold = _collect_all_hits(state, impacted=impacted)
    primary, _ = hits[0]
    all_reasons = _dedupe_reasons([r for _, rs in hits for r in rs])
    secondary = tuple(
        cls_val
        for cls_val in dict.fromkeys(c for c, _ in hits[1:])
        if cls_val is not primary
    )
    task_cls, task_reasons = _select_task_classification(
        state, p1=p1, p3=unavailable, p5=p5, p6=p6, hold=hold, impacted=impacted
    )
    hold_reason = ";".join(_dedupe_reasons(hold)) if hold else None
    keep_head = primary in (
        CrossEpicStaleClassification.REVALIDATED,
        CrossEpicStaleClassification.UNAFFECTED,
    )
    advance_gen = primary is CrossEpicStaleClassification.REVALIDATED
    required_ids = tuple(
        item.requirement_id
        for item in state.verifications
        if item.status is not VerificationStatus.PASSED
    )
    return StaleClassificationDecision(
        primary=primary,
        reasons=all_reasons,
        secondary_classifications=secondary,
        task_classification=task_cls,
        task_reasons=task_reasons,
        candidate_classification=primary,
        candidate_reasons=all_reasons,
        fix_target=(
            state.fix_target
            if primary is CrossEpicStaleClassification.REIMPLEMENTATION_REQUIRED
            else None
        ),
        hold_reason=hold_reason,
        candidate_ci_exempt=False,
        keep_implementation_head=keep_head,
        advance_validation_generation=advance_gen,
        next_validation_generation=(
            state.validation_generation + 1 if advance_gen else None
        ),
        required_verifications=required_ids,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class RevalidationRequestSpec:
    """Inputs for building a deterministic RevalidationRequest."""

    parent_issue_number: int
    issue_number: int
    subtask_id: str
    attempt_id: str
    attempt_generation: int
    origin_resources: tuple[str, ...]
    observed_versions: tuple[tuple[str, str], ...]
    candidate_versions: tuple[tuple[str, str], ...]
    propagation_paths: tuple[tuple[str, ...], ...]
    required_kinds: tuple[VerificationKind, ...]
    base_sha: str
    implementation_head_sha: str
    candidate_head_sha: str
    candidate_id: str
    expected_set_digest: str
    comparison_input_digest: str
    evidence_generation: int


def build_revalidation_request(spec: RevalidationRequestSpec) -> RevalidationRequest:
    """Build a deterministic RevalidationRequest with digest-bound identity."""
    raw = json.dumps(
        {
            "parent": spec.parent_issue_number,
            "issue": spec.issue_number,
            "subtask": spec.subtask_id,
            "attempt": spec.attempt_id,
            "attempt_gen": spec.attempt_generation,
            "base": spec.base_sha,
            "head": spec.implementation_head_sha,
            "candidate_head": spec.candidate_head_sha,
            "candidate": spec.candidate_id,
            "expected": spec.expected_set_digest,
            "comparison": spec.comparison_input_digest,
            "evidence_gen": spec.evidence_generation,
            "kinds": sorted(k.value for k in spec.required_kinds),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return RevalidationRequest(
        request_id=f"reval-{digest[:16]}",
        parent_issue_number=spec.parent_issue_number,
        issue_number=spec.issue_number,
        subtask_id=spec.subtask_id,
        attempt_id=spec.attempt_id,
        attempt_generation=spec.attempt_generation,
        origin_resources=tuple(sorted(set(spec.origin_resources))),
        observed_versions=tuple(sorted(spec.observed_versions)),
        candidate_versions=tuple(sorted(spec.candidate_versions)),
        propagation_paths=tuple(spec.propagation_paths),
        required_kinds=tuple(sorted(set(spec.required_kinds), key=lambda k: k.value)),
        base_sha=spec.base_sha,
        implementation_head_sha=spec.implementation_head_sha,
        candidate_head_sha=spec.candidate_head_sha,
        candidate_id=spec.candidate_id,
        expected_set_digest=spec.expected_set_digest,
        comparison_input_digest=spec.comparison_input_digest,
        evidence_generation=spec.evidence_generation,
        identity_binding=digest,
    )


def _item_binding_mismatches(
    request: RevalidationRequest,
    item: VerificationEvidenceItem,
    *,
    expected_validation_generation: int,
    expected_evidence_digest: str,
) -> list[str]:
    checks = (
        (item.identity_verified, "identity_mismatch"),
        (
            bool(request.candidate_head_sha)
            and item.target_head_sha == request.candidate_head_sha,
            "head_mismatch",
        ),
        (
            bool(request.candidate_id) and item.candidate_id == request.candidate_id,
            "candidate_mismatch",
        ),
        (bool(request.base_sha) and item.base_sha == request.base_sha, "base_mismatch"),
        (
            item.validation_generation == expected_validation_generation,
            "generation_mismatch",
        ),
        (
            bool(request.expected_set_digest)
            and item.expected_set_digest == request.expected_set_digest,
            "expected_set_mismatch",
        ),
        (
            bool(expected_evidence_digest)
            and item.evidence_digest == expected_evidence_digest,
            "evidence_digest_mismatch",
        ),
    )
    return [f"{label}:{item.requirement_id}" for ok, label in checks if not ok]


def verify_collected_verification_result(
    request: RevalidationRequest,
    items: tuple[VerificationEvidenceItem, ...],
    *,
    expected_validation_generation: int,
    expected_evidence_digest: str,
) -> tuple[bool, tuple[str, ...]]:
    """Verify §4.5 binding of collected results before re-classification."""
    if not items:
        return False, ("collected_results_empty",)
    mismatches: list[str] = []
    seen_kinds: set[VerificationKind] = set()
    for item in items:
        seen_kinds.add(item.kind)
        mismatches.extend(
            _item_binding_mismatches(
                request,
                item,
                expected_validation_generation=expected_validation_generation,
                expected_evidence_digest=expected_evidence_digest,
            )
        )
    missing_kinds = set(request.required_kinds) - seen_kinds
    mismatches.extend(
        f"missing_required_kind:{k.value}"
        for k in sorted(missing_kinds, key=lambda k: k.value)
    )
    return (not mismatches), _dedupe_reasons(mismatches)
