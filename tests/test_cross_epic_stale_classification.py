"""Unit and contract tests for C5a cross-EPIC stale classification (#2618)."""

from __future__ import annotations

from dataclasses import replace

from orchestune.integrator.attempt import verify_restored_attempt_cross_epic_alignment
from orchestune.integrator.attempt_state import (
    CrossEpicValidationMetadata,
    check_validation_generation_compat,
)
from orchestune.integrator.final_acceptance_review import (
    evaluate_post_merge_acceptance_conditions,
)
from orchestune.integrator.read_context import build_cross_epic_reader_requirements
from orchestune.integrator.read_gate import (
    CrossEpicStaleCache,
    evaluate_cross_epic_stale_classification,
)
from orchestune.integrator.remote_ci_gate import (
    ci_requirement_matches_candidate,
    classify_remote_ci_outcome,
)
from orchestune.integrator.review_gate import review_covers_candidate
from orchestune.read_dependencies.contracts import ReadCoverage
from orchestune.read_dependencies.cross_epic_contracts import (
    CrossEpicTarget,
    LegacyCompatibilityStatus,
    WriteSet,
)
from orchestune.read_dependencies.detection import (
    ConflictTaskNode,
    TaskImpactEntry,
    compare_observed_and_candidate_versions,
    is_indirect_only_impact,
)
from orchestune.read_dependencies.validation import (
    CandidateEvaluationState,
    CrossEpicStaleClassification,
    RevalidationRequestSpec,
    StaleClassificationCacheKey,
    VerificationEvidenceItem,
    VerificationKind,
    VerificationStatus,
    build_revalidation_request,
    classify_cross_epic_staleness,
    verify_collected_verification_result,
)
from orchestune.remote_ci_checks import CheckStatus


def _base_state(**overrides: object) -> CandidateEvaluationState:
    base = CandidateEvaluationState(
        candidate_determined=True,
        candidate_id="cand-1",
        candidate_head_sha="a" * 40,
        base_sha="b" * 40,
        expected_set_digest="d" * 64,
        actual_expected_set_digest="d" * 64,
        comparison_input_digest="e" * 64,
        evidence_generation=1,
        validation_generation=1,
        identity_verified=True,
        processing_scope_known=True,
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


def _passed_item(
    kind: VerificationKind = VerificationKind.ACCEPTANCE_TEST,
    req_id: str = "req-1",
    **overrides: object,
) -> VerificationEvidenceItem:
    item = VerificationEvidenceItem(
        kind=kind,
        status=VerificationStatus.PASSED,
        requirement_id=req_id,
        target_head_sha="a" * 40,
        candidate_id="cand-1",
        base_sha="b" * 40,
        validation_generation=1,
        evidence_digest="f" * 64,
        expected_set_digest="d" * 64,
        identity_verified=True,
    )
    return replace(item, **overrides)  # type: ignore[arg-type]


def _cache_key(**overrides: object) -> StaleClassificationCacheKey:
    base = StaleClassificationCacheKey(
        target_ref="refs/heads/main",
        target_sha="1" * 40,
        parent_issue_number=2542,
        issue_number=2618,
        attempt_id="att-1",
        attempt_generation=1,
        candidate_head_sha="a" * 40,
        candidate_id="cand-1",
        related_parent_evidence_generations=((2542, 3), (2539, 5)),
        expected_set_digest="d" * 64,
        comparison_input_digest="e" * 64,
        required_verification_id="rv-1",
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


def test_p1_evidence_incomplete_overrides_other_failures_and_keeps_reasons() -> None:
    state = _base_state(
        processing_scope_known=False,
        expected_set_digest="x" * 64,
        actual_expected_set_digest="y" * 64,
        integration_fix_required=True,
        prior_outcome_lost=True,
        acceptance_failed=True,
        fix_target="task-a",
        fix_target_confirmed=True,
        has_direct_impact=True,
    )
    decision = classify_cross_epic_staleness(state)
    assert decision.primary is CrossEpicStaleClassification.EVIDENCE_INCOMPLETE
    assert "processing_scope_unknown" in decision.reasons
    assert "expected_set_mismatch" in decision.reasons
    assert "prior_outcome_lost" in decision.reasons
    assert "acceptance_failed" in decision.reasons
    assert (
        CrossEpicStaleClassification.INTEGRATION_FIX_REQUIRED
        in decision.secondary_classifications
    )
    assert decision.candidate_ci_exempt is False


def test_p2_undetermined_candidate_prefers_integration_fix_over_reimplementation() -> (
    None
):
    state = _base_state(
        candidate_determined=False,
        integration_fix_required=True,
        acceptance_failed=True,
        fix_target="task-a",
        fix_target_confirmed=True,
        has_direct_impact=True,
    )
    decision = classify_cross_epic_staleness(state)
    assert decision.primary is CrossEpicStaleClassification.INTEGRATION_FIX_REQUIRED
    assert "integration_fix_required_candidate_undetermined" in decision.reasons
    assert (
        decision.task_classification
        is CrossEpicStaleClassification.REVALIDATION_REQUIRED
    )
    assert (
        decision.candidate_classification
        is CrossEpicStaleClassification.INTEGRATION_FIX_REQUIRED
    )
    assert decision.fix_target is None


def test_p3_verification_unavailable_overlapping_failure_prefers_incomplete() -> None:
    verifs = (
        _passed_item(
            VerificationKind.CI,
            "ci-1",
            status=VerificationStatus.UNAVAILABLE,
        ),
        _passed_item(
            VerificationKind.ACCEPTANCE_TEST,
            "acc-1",
            status=VerificationStatus.FAILED,
            fix_target_confirmed=True,
        ),
    )
    state = _base_state(
        has_direct_impact=True,
        verifications=verifs,
        fix_target="task-b",
        fix_target_confirmed=True,
    )
    decision = classify_cross_epic_staleness(state)
    assert decision.primary is CrossEpicStaleClassification.EVIDENCE_INCOMPLETE
    assert "verification_unavailable:ci-1" in decision.reasons
    assert "verification_failed:acc-1" in decision.reasons


def test_p4_prior_outcome_lost_on_auto_merge_requires_integration_fix() -> None:
    state = _base_state(
        candidate_determined=True,
        prior_outcome_lost=True,
        has_direct_impact=True,
        verifications=(_passed_item(VerificationKind.PRIOR_OUTCOME_RETENTION, "po-1"),),
    )
    decision = classify_cross_epic_staleness(state)
    assert decision.primary is CrossEpicStaleClassification.INTEGRATION_FIX_REQUIRED
    assert "prior_outcome_lost" in decision.reasons
    assert decision.keep_implementation_head is False


def test_p5_reimplementation_only_when_acceptance_failed_and_fix_target_confirmed() -> (
    None
):
    confirmed = classify_cross_epic_staleness(
        _base_state(
            has_direct_impact=True,
            acceptance_failed=True,
            fix_target="task-c",
            fix_target_confirmed=True,
            verifications=(
                _passed_item(
                    status=VerificationStatus.FAILED, fix_target_confirmed=True
                ),
            ),
        )
    )
    assert confirmed.primary is CrossEpicStaleClassification.REIMPLEMENTATION_REQUIRED
    assert confirmed.fix_target == "task-c"

    unconfirmed = classify_cross_epic_staleness(
        _base_state(
            has_direct_impact=True,
            review_rejected_unknown_scope=True,
            verifications=(
                _passed_item(
                    VerificationKind.REVIEW,
                    "rev-1",
                    status=VerificationStatus.FAILED,
                    fix_target_confirmed=False,
                ),
            ),
        )
    )
    assert unconfirmed.primary is CrossEpicStaleClassification.REVALIDATION_REQUIRED
    assert unconfirmed.hold_reason is not None
    assert "review_rejected_unknown_scope" in unconfirmed.hold_reason
    assert (
        unconfirmed.task_classification
        is CrossEpicStaleClassification.REVALIDATION_REQUIRED
    )
    assert "review_rejected_unknown_scope:rev-1" in unconfirmed.task_reasons


def test_p6_p7_p8_indirect_only_never_unaffected_and_ci_never_exempt() -> None:
    indirect_pending = classify_cross_epic_staleness(
        _base_state(
            has_direct_impact=False,
            has_indirect_impact=True,
            verifications=(_passed_item(status=VerificationStatus.PENDING),),
        )
    )
    assert (
        indirect_pending.primary is CrossEpicStaleClassification.REVALIDATION_REQUIRED
    )

    revalidated = classify_cross_epic_staleness(
        _base_state(
            has_indirect_impact=True,
            validation_generation=2,
            verifications=(_passed_item(status=VerificationStatus.PASSED),),
        )
    )
    assert revalidated.primary is CrossEpicStaleClassification.REVALIDATED
    assert revalidated.keep_implementation_head is True
    assert revalidated.advance_validation_generation is True
    assert revalidated.next_validation_generation == 3
    assert (
        CrossEpicStaleClassification.UNAFFECTED
        not in revalidated.secondary_classifications
    )
    assert "no_direct_or_indirect_impact" not in revalidated.reasons

    unaffected = classify_cross_epic_staleness(
        _base_state(has_direct_impact=False, has_indirect_impact=False)
    )
    assert unaffected.primary is CrossEpicStaleClassification.UNAFFECTED
    assert unaffected.keep_implementation_head is True
    assert unaffected.candidate_ci_exempt is False

    unaffected_pending_ci = classify_cross_epic_staleness(
        _base_state(
            has_direct_impact=False,
            has_indirect_impact=False,
            verifications=(
                _passed_item(
                    VerificationKind.CI, "ci-cand", status=VerificationStatus.PENDING
                ),
            ),
        )
    )
    assert (
        unaffected_pending_ci.primary
        is CrossEpicStaleClassification.REVALIDATION_REQUIRED
    )
    assert (
        unaffected_pending_ci.task_classification
        is CrossEpicStaleClassification.UNAFFECTED
    )
    assert "verification_pending:ci-cand" in unaffected_pending_ci.reasons


def test_version_comparison_and_indirect_only_helper() -> None:
    cmp = compare_observed_and_candidate_versions(
        observed={"a.py": "v1", "b.py": None, "c.py": "v2"},
        candidate={"a.py": "v1", "b.py": "v1", "c.py": "v3"},
    )
    assert cmp.unchanged_paths == ("a.py",)
    assert cmp.added_for_absent_premise == ("b.py",)
    assert cmp.changed_paths == ("c.py",)
    assert cmp.has_change is True

    indirect_entry = TaskImpactEntry(
        node_key="k1",
        parent_issue_number=2542,
        issue_number=2618,
        subtask_id="t1",
        impact_kind="indirect",
        origin_node_keys=("k0",),
        propagation_paths=(("k0", "k1"),),
        resources=("a.py",),
        is_independent=False,
    )
    assert is_indirect_only_impact(indirect_entry) is True


def test_revalidation_request_and_result_binding() -> None:
    impl_head = "1" * 40
    cand_head = "a" * 40
    spec = RevalidationRequestSpec(
        parent_issue_number=2542,
        issue_number=2618,
        subtask_id="task-2618",
        attempt_id="att-1",
        attempt_generation=1,
        origin_resources=("a.py",),
        observed_versions=(("a.py", "v1"),),
        candidate_versions=(("a.py", "v2"),),
        propagation_paths=(("p1:1", "p2:2"),),
        required_kinds=(
            VerificationKind.ACCEPTANCE_TEST,
            VerificationKind.CI,
            VerificationKind.REVIEW,
        ),
        base_sha="b" * 40,
        implementation_head_sha=impl_head,
        candidate_head_sha=cand_head,
        candidate_id="cand-1",
        expected_set_digest="d" * 64,
        comparison_input_digest="e" * 64,
        evidence_generation=1,
    )
    req = build_revalidation_request(spec)
    assert req.request_id.startswith("reval-")
    assert req.implementation_head_sha == impl_head
    assert req.candidate_head_sha == cand_head
    other_cand_req = build_revalidation_request(
        replace(spec, candidate_head_sha="c" * 40)
    )
    assert other_cand_req.request_id != req.request_id
    assert other_cand_req.identity_binding != req.identity_binding

    ok, errs = verify_collected_verification_result(
        req,
        (
            _passed_item(
                VerificationKind.ACCEPTANCE_TEST, "acc-1", target_head_sha=cand_head
            ),
            _passed_item(VerificationKind.CI, "ci-1", target_head_sha=cand_head),
            _passed_item(VerificationKind.REVIEW, "rev-1", target_head_sha=cand_head),
        ),
        expected_validation_generation=1,
        expected_evidence_digest="f" * 64,
    )
    assert ok is True
    assert errs == ()

    bad, bad_errs = verify_collected_verification_result(
        req,
        (
            _passed_item(
                VerificationKind.ACCEPTANCE_TEST, "acc-1", candidate_id="other"
            ),
        ),
        expected_validation_generation=2,
        expected_evidence_digest="0" * 64,
    )
    assert bad is False
    assert "candidate_mismatch:acc-1" in bad_errs
    assert "generation_mismatch:acc-1" in bad_errs
    assert "evidence_digest_mismatch:acc-1" in bad_errs
    assert "missing_required_kind:ci" in bad_errs
    assert "missing_required_kind:review" in bad_errs
    wrong_head, wrong_head_errs = verify_collected_verification_result(
        req,
        (
            _passed_item(
                VerificationKind.ACCEPTANCE_TEST, "acc-1", target_head_sha=impl_head
            ),
            _passed_item(VerificationKind.CI, "ci-1", target_head_sha=None),
            _passed_item(VerificationKind.REVIEW, "rev-1", target_head_sha="9" * 40),
        ),
        expected_validation_generation=1,
        expected_evidence_digest="f" * 64,
    )
    assert wrong_head is False
    assert "head_mismatch:acc-1" in wrong_head_errs
    assert "head_mismatch:ci-1" in wrong_head_errs
    assert "head_mismatch:rev-1" in wrong_head_errs
    empty_cand_req = build_revalidation_request(replace(spec, candidate_head_sha=""))
    empty_ok, empty_errs = verify_collected_verification_result(
        empty_cand_req,
        (
            _passed_item(VerificationKind.ACCEPTANCE_TEST, "acc-1", target_head_sha=""),
            _passed_item(VerificationKind.CI, "ci-1", target_head_sha=""),
            _passed_item(VerificationKind.REVIEW, "rev-1", target_head_sha=""),
        ),
        expected_validation_generation=1,
        expected_evidence_digest="f" * 64,
    )
    assert empty_ok is False
    assert "head_mismatch:acc-1" in empty_errs
    assert "head_mismatch:ci-1" in empty_errs
    assert "head_mismatch:rev-1" in empty_errs


def test_cache_invalidates_on_every_key_field() -> None:
    cache = CrossEpicStaleCache()
    base_key = _cache_key()
    decision = evaluate_cross_epic_stale_classification(
        _base_state(), cache=cache, cache_key=base_key
    )
    assert cache.get(base_key) == decision
    assert cache.get(_cache_key(target_sha="2" * 40)) is None
    assert (
        cache.get(
            _cache_key(related_parent_evidence_generations=((2542, 3), (2539, 6)))
        )
        is None
    )
    assert cache.get(_cache_key(expected_set_digest="9" * 64)) is None
    assert cache.get(_cache_key(comparison_input_digest="8" * 64)) is None
    assert cache.get(_cache_key(candidate_id="cand-2")) is None
    assert cache.get(_cache_key(attempt_generation=2)) is None
    assert cache.get(_cache_key(required_verification_id="rv-2")) is None
    pending_state = _base_state(
        has_direct_impact=True,
        verifications=(_passed_item(status=VerificationStatus.PENDING),),
    )
    passed_state = _base_state(
        has_direct_impact=True,
        verifications=(_passed_item(status=VerificationStatus.PASSED),),
    )
    d1 = evaluate_cross_epic_stale_classification(
        pending_state, cache=cache, cache_key=base_key
    )
    d2 = evaluate_cross_epic_stale_classification(
        passed_state, cache=cache, cache_key=base_key
    )
    assert d1.primary is CrossEpicStaleClassification.REVALIDATION_REQUIRED
    assert d2.primary is CrossEpicStaleClassification.REVALIDATED
    mismatched_set = replace(passed_state, actual_expected_set_digest="0" * 64)
    d3 = evaluate_cross_epic_stale_classification(
        mismatched_set, cache=cache, cache_key=base_key
    )
    assert d3.primary is CrossEpicStaleClassification.EVIDENCE_INCOMPLETE
    assert "expected_set_mismatch" in d3.reasons


def test_reader_requirements_attempt_ci_review_and_post_merge_helpers() -> None:
    target = CrossEpicTarget(
        repository="Saltmu/orchestune", target_ref="refs/heads/main"
    )
    node_merged = ConflictTaskNode(
        target=target,
        parent_issue_number=2539,
        issue_number=2592,
        subtask_id="t1",
        claim_id="c1",
        attempt_id="a1",
        implementation_generation=1,
        input_base_sha="1" * 40,
        head_sha="2" * 40,
        declared_reads=("x.py",),
        read_coverage=ReadCoverage.COMPLETE,
        write_set=WriteSet(entries=()),
        evidence_digest="d" * 64,
        is_closed=True,
        is_merged_to_main=True,
    )
    reqs = build_cross_epic_reader_requirements(
        (node_merged,), ww_node_keys=frozenset({node_merged.node_key})
    )
    assert {r.reason for r in reqs} == {
        "ww_both_sides_verification",
        "merged_to_main_reader",
    }
    assert all(r.evidence_complete for r in reqs)

    meta = CrossEpicValidationMetadata(
        validation_generation=2,
        stale_classification="REVALIDATED",
        classification_reasons=("impacted_verifications_passed",),
        expected_set_digest="d" * 64,
        comparison_input_digest="e" * 64,
        candidate_id="cand-1",
    )
    assert check_validation_generation_compat(
        meta,
        expected_generation=2,
        expected_candidate_id="cand-1",
        expected_set_digest="d" * 64,
        comparison_input_digest="e" * 64,
    ) == (True, None)
    assert verify_restored_attempt_cross_epic_alignment(
        meta,
        expected_generation=3,
        expected_candidate_id="cand-1",
        expected_set_digest="d" * 64,
        comparison_input_digest="e" * 64,
    ) == (False, "validation_generation_mismatch")

    assert ci_requirement_matches_candidate(
        checked_head_sha="a" * 40,
        checked_base_sha="b" * 40,
        expected_head_sha="a" * 40,
        expected_base_sha="b" * 40,
    )
    assert classify_remote_ci_outcome(None, lookup_error=True) == "unavailable"
    assert classify_remote_ci_outcome(CheckStatus.FAILED) == "failed"
    assert classify_remote_ci_outcome(CheckStatus.PASSED) == "passed"

    assert review_covers_candidate(
        reviewed_head_sha="a" * 40,
        reviewed_candidate_id="cand-1",
        reviewed_generation=2,
        expected_head_sha="a" * 40,
        expected_candidate_id="cand-1",
        expected_generation=2,
    )
    assert not review_covers_candidate(
        reviewed_head_sha="a" * 40,
        reviewed_candidate_id="cand-1",
        reviewed_generation=1,
        expected_head_sha="a" * 40,
        expected_candidate_id="cand-1",
        expected_generation=2,
    )

    ok_post, post_reasons = evaluate_post_merge_acceptance_conditions(
        both_sides_ww_verified=True,
        merged_readers_verified=True,
        prior_outcome_retained=True,
        ci_covers_candidate=True,
        review_covers_candidate_ok=True,
    )
    assert ok_post is True
    assert post_reasons == ()
    bad_post, bad_reasons = evaluate_post_merge_acceptance_conditions(
        both_sides_ww_verified=False,
        merged_readers_verified=True,
        prior_outcome_retained=False,
        ci_covers_candidate=True,
        review_covers_candidate_ok=False,
    )
    assert bad_post is False
    assert set(bad_reasons) == {
        "prior_outcome_lost",
        "ww_both_sides_unverified",
        "review_candidate_mismatch",
    }


def test_decision_table_is_total_across_all_flag_combinations() -> None:
    import itertools

    flags = (
        "candidate_determined",
        "integration_fix_required",
        "prior_outcome_lost",
        "prior_outcome_check_unavailable",
        "acceptance_failed",
        "fix_target_confirmed",
        "review_rejected_unknown_scope",
        "has_direct_impact",
        "has_indirect_impact",
    )
    for combo in itertools.product((False, True), repeat=len(flags)):
        kw = dict(zip(flags, combo, strict=True))
        decision = classify_cross_epic_staleness(_base_state(**kw))
        assert decision.candidate_ci_exempt is False
        has_problem = (
            kw["integration_fix_required"]
            or (kw["candidate_determined"] and kw["prior_outcome_lost"])
            or kw["prior_outcome_check_unavailable"]
            or kw["acceptance_failed"]
            or kw["review_rejected_unknown_scope"]
        )
        if has_problem:
            assert decision.primary not in (
                CrossEpicStaleClassification.REVALIDATED,
                CrossEpicStaleClassification.UNAFFECTED,
            )


def test_build_cross_epic_reader_requirements_preserves_node_evidence_gaps() -> None:
    target = CrossEpicTarget(
        repository="Saltmu/orchestune", target_ref="refs/heads/main"
    )
    complete_node = ConflictTaskNode(
        target=target,
        parent_issue_number=2539,
        issue_number=2592,
        subtask_id="t1",
        claim_id="c1",
        attempt_id="a1",
        implementation_generation=1,
        input_base_sha="1" * 40,
        head_sha="2" * 40,
        declared_reads=("x.py",),
        read_coverage=ReadCoverage.COMPLETE,
        write_set=WriteSet(entries=()),
        evidence_digest="d" * 64,
        is_closed=True,
        is_merged_to_main=True,
    )
    incomplete_variants = (
        replace(complete_node, issue_number=2593, contract_metadata_missing=True),
        replace(complete_node, issue_number=2594, write_set=WriteSet(entries=None)),
        replace(
            complete_node,
            issue_number=2595,
            legacy_compatibility=LegacyCompatibilityStatus.LEGACY_V1_MISSING_FIELDS,
        ),
        replace(
            complete_node,
            issue_number=2596,
            is_merged_to_main=False,
            evidence_digest="   ",
        ),
    )
    for node in incomplete_variants:
        reqs = build_cross_epic_reader_requirements(
            (node,), ww_node_keys=frozenset({node.node_key})
        )
        assert len(reqs) == 2
        assert all(not r.evidence_complete for r in reqs)
