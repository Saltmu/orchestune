"""Tests for C5b cross-EPIC partial recovery, revalidation, repair, and publish (#2619)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

from orchestune.dispatch.retry_policy import (
    ConflictResolutionBudgetState,
    RetryDisposition,
    consume_conflict_retry_attempt,
    merge_persisted_conflict_budget,
)
from orchestune.integrator import attempt as attempt_mod
from orchestune.integrator import read_publish as read_publish_mod
from orchestune.integrator import steps as steps_mod
from orchestune.integrator.attempt import (
    publish_parent_under_claim,
    restore_attempt_for_recovery,
)
from orchestune.integrator.attempt_state import (
    PartialRecoveryAction,
    PartialRecoveryStateV1,
    PartialRecoveryTaskState,
    RecoveryCheckpoint,
    RevalidationRequestRecord,
    format_partial_recovery_state_marker,
    restore_latest_partial_recovery_state,
    route_stale_classification,
)
from orchestune.integrator.coordinator import OrderSelectionGeneration
from orchestune.integrator.merge_policy import (
    EpicCandidateFacts,
    StandaloneViability,
    plan_cross_epic_integration_order,
)
from orchestune.integrator.read_publish import (
    PublicationReconcileStatus,
    reconcile_parent_publication_state,
)
from orchestune.integrator.steps import (
    PartialRecoveryTaskSpec,
    build_or_reuse_revalidation_record,
    collect_and_reclassify_revalidation,
    evaluate_integration_fix_followup,
    plan_partial_recovery_task,
)
from orchestune.read_dependencies.contracts import ReadCoverage, SnapshotWrite
from orchestune.read_dependencies.cross_epic_contracts import (
    CompletenessCheckResult,
    CompletenessStatus,
    CrossEpicTarget,
    WriteSet,
)
from orchestune.read_dependencies.detection import (
    ConflictTaskNode,
    build_cross_epic_conflict_graph,
)
from orchestune.read_dependencies.git import (
    CollectedWriteEntry,
    WriteCollectionResult,
    WriteCollectionStatus,
    WriteDiffKind,
)
from orchestune.read_dependencies.validation import (
    CandidateEvaluationState,
    CrossEpicStaleClassification,
    RevalidationRequestSpec,
    VerificationEvidenceItem,
    VerificationKind,
    VerificationStatus,
    classify_cross_epic_staleness,
)


def _spec(
    *,
    issue: int = 101,
    subtask: str = "task-a",
    attempt_id: str = "att-1",
    gen: int = 1,
    head: str = "a" * 40,
    base: str = "b" * 40,
    candidate_head: str = "c" * 40,
) -> RevalidationRequestSpec:
    return RevalidationRequestSpec(
        parent_issue_number=2542,
        issue_number=issue,
        subtask_id=subtask,
        attempt_id=attempt_id,
        attempt_generation=gen,
        origin_resources=("orchestune/mod.py",),
        observed_versions=(("orchestune/mod.py", "v1"),),
        candidate_versions=(("orchestune/mod.py", "v2"),),
        propagation_paths=(("orchestune/mod.py", "orchestune/consumer.py"),),
        required_kinds=(VerificationKind.ACCEPTANCE_TEST,),
        base_sha=base,
        implementation_head_sha=head,
        candidate_head_sha=candidate_head,
        candidate_id="cand-1",
        expected_set_digest="exp-digest-1",
        comparison_input_digest="cmp-digest-1",
        evidence_generation=gen,
    )


def _generation(
    *,
    main_sha: str = "1" * 40,
    pub_gen: int = 1,
    expected_digest: str = "exp-1",
    graph_digest: str = "grp-1",
    parent_heads: tuple[tuple[int, str], ...] = ((2542, "2" * 40),),
) -> OrderSelectionGeneration:
    return OrderSelectionGeneration(
        comparison_main_sha=main_sha,
        publication_generation=pub_gen,
        expected_set_digest=expected_digest,
        graph_digest=graph_digest,
        parent_head_shas=parent_heads,
    )


def _complete_check() -> CompletenessCheckResult:
    return CompletenessCheckResult(
        status=CompletenessStatus.COMPLETE,
        reasons=(),
        detail="ok",
        publication_generation=1,
        expected_set_digest="c" * 64,
        verified_records=(),
        allow_downstream_comparison=True,
        blocks_subsequent_merge=False,
    )


def test_route_all_six_c5a_classifications() -> None:
    expected = {
        CrossEpicStaleClassification.UNAFFECTED: PartialRecoveryAction.PRESERVE_ORIGIN,
        CrossEpicStaleClassification.REVALIDATED: PartialRecoveryAction.ATTACH_REVALIDATION,
        CrossEpicStaleClassification.REVALIDATION_REQUIRED: PartialRecoveryAction.REVALIDATE,
        CrossEpicStaleClassification.REIMPLEMENTATION_REQUIRED: PartialRecoveryAction.REIMPLEMENT_TASK,
        CrossEpicStaleClassification.INTEGRATION_FIX_REQUIRED: PartialRecoveryAction.FIX_INTEGRATION_CANDIDATE,
        CrossEpicStaleClassification.EVIDENCE_INCOMPLETE: PartialRecoveryAction.HOLD_FOR_RECOVERY_OR_REVIEW,
    }
    for cls_val, action in expected.items():
        decision = SimpleNamespace(primary=cls_val)
        assert route_stale_classification(decision) is action


def test_abc_partial_recovery_restores_same_attempt_after_request_crash() -> None:
    """First test from #2619: A revalidates, B unaffected, C repaired; crash after send."""
    state_a = CandidateEvaluationState(
        candidate_determined=True,
        candidate_id="cand-1",
        candidate_head_sha="c" * 40,
        base_sha="b" * 40,
        has_indirect_impact=True,
        validation_generation=1,
        expected_set_digest="exp-digest-1",
        actual_expected_set_digest="exp-digest-1",
        comparison_input_digest="cmp-digest-1",
        evidence_generation=1,
        verifications=(
            VerificationEvidenceItem(
                kind=VerificationKind.ACCEPTANCE_TEST,
                status=VerificationStatus.PENDING,
                requirement_id="req-a",
                target_head_sha="c" * 40,
                candidate_id="cand-1",
                base_sha="b" * 40,
                validation_generation=1,
                expected_set_digest="exp-digest-1",
            ),
        ),
    )
    state_b = CandidateEvaluationState(
        candidate_determined=True,
        candidate_id="cand-1",
        candidate_head_sha="c" * 40,
        base_sha="b" * 40,
        validation_generation=1,
        expected_set_digest="exp-digest-1",
        actual_expected_set_digest="exp-digest-1",
        comparison_input_digest="cmp-digest-1",
        evidence_generation=1,
    )
    state_c = CandidateEvaluationState(
        candidate_determined=True,
        candidate_id="cand-1",
        candidate_head_sha="c" * 40,
        base_sha="b" * 40,
        has_direct_impact=True,
        acceptance_failed=True,
        fix_target="task-c",
        fix_target_confirmed=True,
        validation_generation=1,
        expected_set_digest="exp-digest-1",
        actual_expected_set_digest="exp-digest-1",
        comparison_input_digest="cmp-digest-1",
        evidence_generation=1,
        verifications=(
            VerificationEvidenceItem(
                kind=VerificationKind.ACCEPTANCE_TEST,
                status=VerificationStatus.FAILED,
                requirement_id="req-c",
                target_head_sha="c" * 40,
                candidate_id="cand-1",
                base_sha="b" * 40,
                validation_generation=1,
                expected_set_digest="exp-digest-1",
                fix_target="task-c",
                fix_target_confirmed=True,
            ),
        ),
    )

    task_a = plan_partial_recovery_task(
        PartialRecoveryTaskSpec(
            subtask_id="task-a",
            issue_number=101,
            origin_artifact_id="art-a",
            origin_head_sha="1" * 40,
            claim_history=("claim-a1",),
            implementation_attempts=1,
            evaluation=state_a,
            revalidation_spec=_spec(issue=101, subtask="task-a"),
        )
    )
    task_b = plan_partial_recovery_task(
        PartialRecoveryTaskSpec(
            subtask_id="task-b",
            issue_number=102,
            origin_artifact_id="art-b",
            origin_head_sha="2" * 40,
            claim_history=("claim-b1",),
            implementation_attempts=1,
            evaluation=state_b,
        )
    )
    task_c = plan_partial_recovery_task(
        PartialRecoveryTaskSpec(
            subtask_id="task-c",
            issue_number=103,
            origin_artifact_id="art-c",
            origin_head_sha="3" * 40,
            claim_history=("claim-c1",),
            implementation_attempts=1,
            evaluation=state_c,
            approval_ref="approval-c1",
            footprint_approved=True,
            reservation_id="res-c1",
            ownership_generation=2,
            lineage_id="lin-c",
            base_sha="b" * 40,
        )
    )

    assert task_a.action is PartialRecoveryAction.REVALIDATE
    assert task_a.revalidation_request is not None
    assert task_b.action is PartialRecoveryAction.PRESERVE_ORIGIN
    assert task_b.revalidation_request is None
    assert task_b.repair_attempt is None
    assert task_b.origin_head_sha == "2" * 40
    assert task_b.implementation_attempts == 1
    assert task_b.claim_history == ("claim-b1",)
    assert task_c.action is PartialRecoveryAction.REIMPLEMENT_TASK
    assert task_c.repair_attempt is not None
    assert task_c.repair_attempt.is_integration_fix is False
    assert task_c.repair_attempt.attempt_number == 1

    persisted = PartialRecoveryStateV1(
        attempt_id="att-1",
        parent_issue_number=2542,
        target_generation=1,
        resume_point=RecoveryCheckpoint.EXTERNAL_LAUNCHED,
        tasks=(
            replace(task_a, resume_point=RecoveryCheckpoint.EXTERNAL_LAUNCHED),
            task_b,
            task_c,
        ),
    )
    marker = format_partial_recovery_state_marker(persisted)
    restored = restore_latest_partial_recovery_state([marker])
    assert restored == persisted

    reused_rec, was_reused = build_or_reuse_revalidation_record(
        _spec(issue=101, subtask="task-a"),
        executor_ref="worker-1",
        existing=restored.tasks[0].revalidation_request,
    )
    assert was_reused is True
    assert reused_rec.request_id == task_a.revalidation_request.request_id
    assert reused_rec.idempotency_key == task_a.revalidation_request.idempotency_key

    assert sum(1 for t in restored.tasks if t.revalidation_request is not None) == 1
    assert restored.tasks[1].revalidation_request is None
    assert restored.tasks[1].repair_attempt is None
    assert sum(1 for t in restored.tasks if t.repair_attempt is not None) == 1


def test_restore_attempt_for_recovery_attaches_partial_recovery_state() -> None:
    recovery = PartialRecoveryStateV1(
        attempt_id="att-1",
        parent_issue_number=2542,
        target_generation=3,
        resume_point=RecoveryCheckpoint.REQUEST_PERSISTED,
        tasks=(
            PartialRecoveryTaskState(
                subtask_id="task-a",
                issue_number=101,
                origin_artifact_id="art-a",
                origin_head_sha="1" * 40,
                target_generation=3,
                classification=CrossEpicStaleClassification.REVALIDATION_REQUIRED.value,
                action=PartialRecoveryAction.REVALIDATE,
                reasons=("pending",),
                claim_history=("claim-a1",),
                implementation_attempts=1,
                resume_point=RecoveryCheckpoint.REQUEST_PERSISTED,
                revalidation_request=RevalidationRequestRecord(
                    request_id="reval-123",
                    idempotency_key="idem-123",
                    target_subtask_id="task-a",
                    origin_artifact_id="art-a",
                    target_generation=3,
                    required_kinds=("targeted_test",),
                    executor_ref="worker-1",
                    status="persisted",
                    resume_point=RecoveryCheckpoint.REQUEST_PERSISTED.value,
                    reservation_id="res-a1",
                ),
            ),
        ),
    )
    comment_body = format_partial_recovery_state_marker(recovery)
    forge = SimpleNamespace(
        list_comments=lambda pr_num: [{"user": {"login": "bot"}, "body": comment_body}],
        get_actor_permission=lambda actor: "read",
    )
    trust = SimpleNamespace(
        get_self_identity=lambda: "bot",
        get_trusted_collaborators=lambda: (),
        extract_author=lambda c: c["user"]["login"],
    )
    pr = SimpleNamespace(
        number=42,
        head_ref="integration/temp-parent-issue-2542-abc",
        base_ref="parent/issue-2542",
        head_sha="f" * 40,
    )
    attempt, _, _ = restore_attempt_for_recovery(forge, cast(Any, trust), 2542, pr)
    assert attempt.partial_recovery_state == recovery


def test_collect_and_reclassify_rejects_old_generation_and_holds_unknown() -> None:
    spec = _spec(gen=2)
    req_rec, _ = build_or_reuse_revalidation_record(spec, executor_ref="worker-1")
    task = PartialRecoveryTaskState(
        subtask_id="task-a",
        issue_number=101,
        origin_artifact_id="art-a",
        origin_head_sha="a" * 40,
        target_generation=2,
        classification=CrossEpicStaleClassification.REVALIDATION_REQUIRED.value,
        action=PartialRecoveryAction.REVALIDATE,
        reasons=("pending",),
        claim_history=("claim-a1",),
        implementation_attempts=1,
        resume_point=RecoveryCheckpoint.EXTERNAL_LAUNCHED,
        revalidation_request=req_rec,
    )
    base_eval = CandidateEvaluationState(
        candidate_id="cand-1",
        candidate_head_sha="c" * 40,
        base_sha="b" * 40,
        has_indirect_impact=True,
        validation_generation=2,
        expected_set_digest="exp-digest-1",
        actual_expected_set_digest="exp-digest-1",
        comparison_input_digest="cmp-digest-1",
        evidence_generation=2,
    )

    unknown_task, unknown_ok, unknown_reasons = collect_and_reclassify_revalidation(
        task,
        spec=spec,
        collected_items=(),
        expected_validation_generation=2,
        expected_evidence_digest="ev-2",
        base_evaluation=base_eval,
    )
    assert unknown_ok is False
    assert unknown_task.resume_point is RecoveryCheckpoint.HELD
    assert unknown_task.revalidation_request is not None
    assert unknown_task.revalidation_request.status == "unknown"
    assert "collected_results_empty" in unknown_reasons

    old_gen_item = VerificationEvidenceItem(
        kind=VerificationKind.ACCEPTANCE_TEST,
        status=VerificationStatus.PASSED,
        requirement_id="req-a",
        target_head_sha="c" * 40,
        candidate_id="cand-1",
        base_sha="b" * 40,
        validation_generation=1,
        evidence_digest="ev-2",
        expected_set_digest="exp-digest-1",
        identity_verified=True,
    )
    stale_task, stale_ok, stale_reasons = collect_and_reclassify_revalidation(
        task,
        spec=spec,
        collected_items=(old_gen_item,),
        expected_validation_generation=2,
        expected_evidence_digest="ev-2",
        base_evaluation=base_eval,
    )
    assert stale_ok is False
    assert stale_task.resume_point is RecoveryCheckpoint.HELD
    assert stale_task.revalidation_request is not None
    assert stale_task.revalidation_request.status == "stale_rejected"
    assert any("generation_mismatch" in r for r in stale_reasons)

    valid_item = replace(old_gen_item, validation_generation=2)
    passed_task, passed_ok, passed_reasons = collect_and_reclassify_revalidation(
        task,
        spec=spec,
        collected_items=(valid_item,),
        expected_validation_generation=2,
        expected_evidence_digest="ev-2",
        base_evaluation=base_eval,
    )
    assert passed_ok is True
    assert passed_reasons == ()
    assert passed_task.action is PartialRecoveryAction.ATTACH_REVALIDATION
    assert passed_task.origin_head_sha == "a" * 40
    assert passed_task.repair_attempt is None
    assert passed_task.attached_validation_generation == 3


def test_repair_blocks_unapproved_scope_and_reuses_monotonic_lineage() -> None:
    eval_state = CandidateEvaluationState(
        candidate_determined=True,
        candidate_id="cand-1",
        candidate_head_sha="c" * 40,
        base_sha="b" * 40,
        has_direct_impact=True,
        integration_fix_required=True,
        validation_generation=1,
        expected_set_digest="exp-1",
        actual_expected_set_digest="exp-1",
        comparison_input_digest="cmp-1",
        evidence_generation=1,
        verifications=(
            VerificationEvidenceItem(
                kind=VerificationKind.ACCEPTANCE_TEST,
                status=VerificationStatus.PASSED,
                requirement_id="req-int-1",
                target_head_sha="c" * 40,
                candidate_id="cand-1",
                base_sha="b" * 40,
                validation_generation=1,
                expected_set_digest="exp-1",
            ),
        ),
    )
    unapproved = plan_partial_recovery_task(
        PartialRecoveryTaskSpec(
            subtask_id="task-closed",
            issue_number=200,
            origin_artifact_id="art-closed-1",
            origin_head_sha="4" * 40,
            claim_history=("claim-closed-1",),
            implementation_attempts=1,
            evaluation=eval_state,
            approval_ref=None,
            footprint_approved=False,
        )
    )
    assert unapproved.action is PartialRecoveryAction.FIX_INTEGRATION_CANDIDATE
    assert unapproved.resume_point is RecoveryCheckpoint.HELD
    assert unapproved.repair_attempt is None
    assert unapproved.hold_reason is not None

    budget = ConflictResolutionBudgetState(
        lineage_id="lin-closed",
        conflict_cause="integration_fix",
        related_tasks=("task-closed",),
        origin_artifact_generation="1",
        attempts_used=1,
        max_attempts=2,
    )
    disp, consumed = consume_conflict_retry_attempt(
        budget,
        reason="retry after fix",
        head_sha="5" * 40,
        claim_id="claim-closed-2",
        max_attempts=2,
        existing_purpose_limit=2,
    )
    assert disp is RetryDisposition.NEW
    assert consumed.attempts_used == 2
    merged = merge_persisted_conflict_budget(budget, consumed)
    assert merged.attempts_used == 2


def test_integration_fix_followup_collects_new_write_set_and_holds_on_expansion(
    tmp_path: Path,
) -> None:
    fake_write = WriteCollectionResult(
        base_sha="a" * 40,
        head_sha="b" * 40,
        diff_kind=WriteDiffKind.INTEGRATION_FIX,
        status=WriteCollectionStatus.COMPLETE,
        entries=(
            CollectedWriteEntry(
                old_path="orchestune/new_unapproved.py",
                new_path="orchestune/new_unapproved.py",
                status="M",
                change_kind="M",
                old_oid="1" * 40,
                new_oid="2" * 40,
                old_mode="100644",
                new_mode="100644",
            ),
        ),
    )
    with patch.object(
        steps_mod,
        "collect_integration_fix_write_set",
        return_value=fake_write,
    ) as collect_mock:
        result = evaluate_integration_fix_followup(
            before_sha="a" * 40,
            after_sha="b" * 40,
            cwd=tmp_path,
            approved_paths=("orchestune/allowed.py",),
            reevaluate_order=lambda paths: (True, None),
            reevaluate_staleness=lambda paths: classify_cross_epic_staleness(
                CandidateEvaluationState(
                    candidate_id="cand-1",
                    candidate_head_sha="b" * 40,
                    base_sha="a" * 40,
                )
            ),
        )
    collect_mock.assert_called_once_with("a" * 40, "b" * 40, cwd=tmp_path)
    assert result.scope_expanded is True
    assert result.new_unapproved_paths == ("orchestune/new_unapproved.py",)
    assert result.hold_reason == "integration_fix_scope_expanded"


def test_reconcile_parent_publication_state_handles_all_outcomes(
    tmp_path: Path,
) -> None:
    write = SnapshotWrite(
        parent_issue_number=2542,
        expected_oid="0" * 40,
        new_commit_oid="9" * 40,
        parent_head_sha="8" * 40,
        snapshot_digest="d" * 64,
    )
    report = SimpleNamespace(
        repository="Saltmu/orchestune",
        parent_issue_number=2542,
        parent_sha="7" * 40,
        candidate_head_sha="8" * 40,
        digest="rep-digest",
        readers=(),
        unknowns=(),
    )
    ctx = SimpleNamespace(
        repository_root=tmp_path,
        read_report=report,
        semantic_review_state=SimpleNamespace(
            base_sha="7" * 40,
            head_sha="8" * 40,
            read_report_digest="rep-digest",
            reviewed_read_report_digest="rep-digest",
        ),
        attempt_identity=SimpleNamespace(parent_issue_number=2542, child_sources=()),
        forge=SimpleNamespace(get_repository_slug=lambda: "Saltmu/orchestune"),
    )

    with (
        patch.object(read_publish_mod, "_passed_report", return_value=report),
        patch.object(
            read_publish_mod,
            "_remote_pair",
            return_value=("8" * 40, "9" * 40),
        ),
        patch.object(
            read_publish_mod,
            "read_snapshot",
            return_value=SimpleNamespace(digest="d" * 64, readers=()),
        ),
        patch.object(read_publish_mod, "_verify_published"),
    ):
        assert (
            reconcile_parent_publication_state(ctx, write)
            is PublicationReconcileStatus.CONFIRMED_BOTH
        )

    with (
        patch.object(read_publish_mod, "_passed_report", return_value=report),
        patch.object(
            read_publish_mod,
            "_remote_pair",
            return_value=("8" * 40, "0" * 40),
        ),
    ):
        assert (
            reconcile_parent_publication_state(ctx, write)
            is PublicationReconcileStatus.PARTIAL_MISMATCH
        )

    with (
        patch.object(read_publish_mod, "_passed_report", return_value=report),
        patch.object(
            read_publish_mod,
            "_remote_pair",
            return_value=("7" * 40, "0" * 40),
        ),
    ):
        assert (
            reconcile_parent_publication_state(ctx, write)
            is PublicationReconcileStatus.UNPUBLISHED
        )

    with (
        patch.object(read_publish_mod, "_passed_report", return_value=report),
        patch.object(
            read_publish_mod,
            "_remote_pair",
            side_effect=RuntimeError("network timeout"),
        ),
    ):
        assert (
            reconcile_parent_publication_state(ctx, write)
            is PublicationReconcileStatus.UNKNOWN
        )


def test_publish_parent_under_claim_rejects_drifted_order_plan_before_push(
    tmp_path: Path,
) -> None:
    from orchestune.integrator.semantic_claim import ClaimStatus

    target = CrossEpicTarget(
        repository="Saltmu/orchestune", target_ref="refs/heads/main"
    )
    node = ConflictTaskNode(
        target=target,
        parent_issue_number=2542,
        issue_number=101,
        subtask_id="task-101",
        claim_id="claim-101",
        attempt_id="attempt-101",
        implementation_generation=1,
        input_base_sha="1" * 40,
        head_sha="2" * 40,
        declared_reads=(),
        read_coverage=ReadCoverage.COMPLETE,
        write_set=WriteSet(entries=()),
        evidence_digest="e" * 64,
    )
    graph = build_cross_epic_conflict_graph(
        target=target,
        comparison_main_sha="1" * 40,
        completeness=_complete_check(),
        nodes=(node,),
    )
    candidates = {
        2542: EpicCandidateFacts(
            parent_issue_number=2542,
            target_main_sha="1" * 40,
            parent_head_sha="2" * 40,
            publication_generation=1,
            expected_set_digest="c" * 64,
            viability=StandaloneViability.VIABLE,
            is_started=False,
            priority=10,
            evidence_complete=True,
            plan_dag_ready=True,
            approved=True,
            required_review_passed=True,
            required_ci_passed=True,
        )
    }
    plan = plan_cross_epic_integration_order(graph=graph, candidates=candidates)
    drifted = _generation(pub_gen=99, expected_digest="c" * 64)

    ctx = SimpleNamespace(
        repository_root=tmp_path,
        config=SimpleNamespace(stale_read_gate="required"),
        attempt_identity=SimpleNamespace(
            parent_issue_number=2542,
            attempt_id="att-1",
        ),
        semantic_review_state=SimpleNamespace(base_sha="1" * 40, head_sha="2" * 40),
        forge=SimpleNamespace(get_authenticated_user=lambda: "bot"),
    )
    with (
        patch.object(
            attempt_mod,
            "acquire_semantic_claim",
            return_value=SimpleNamespace(
                status=ClaimStatus.ACQUIRED, claim=object(), detail=""
            ),
        ),
        patch.object(
            attempt_mod,
            "validate_finalization_context",
            return_value=None,
        ),
        patch.object(attempt_mod, "_publish_parent_refs") as push_mock,
    ):
        res = publish_parent_under_claim(
            ctx,
            order_plan=plan,
            load_current_generation=lambda: drifted,
        )
    assert res.pushed is False
    assert "order_plan_revalidation_failed" in res.detail
    assert "publication_generation_changed" in res.detail
    push_mock.assert_not_called()


def test_collect_and_reclassify_preserves_uncollected_same_kind_requirement() -> None:
    spec = _spec(gen=2)
    req_rec, _ = build_or_reuse_revalidation_record(spec, executor_ref="worker-1")
    task = PartialRecoveryTaskState(
        subtask_id="task-a",
        issue_number=101,
        origin_artifact_id="art-a",
        origin_head_sha="a" * 40,
        target_generation=2,
        classification=CrossEpicStaleClassification.REVALIDATION_REQUIRED.value,
        action=PartialRecoveryAction.REVALIDATE,
        reasons=("pending",),
        claim_history=("claim-a1",),
        implementation_attempts=1,
        resume_point=RecoveryCheckpoint.EXTERNAL_LAUNCHED,
        revalidation_request=req_rec,
    )
    req1_pending = VerificationEvidenceItem(
        kind=VerificationKind.ACCEPTANCE_TEST,
        status=VerificationStatus.PENDING,
        requirement_id="req-1",
        target_head_sha="c" * 40,
        candidate_id="cand-1",
        base_sha="b" * 40,
        validation_generation=2,
        evidence_digest="ev-2",
        expected_set_digest="exp-digest-1",
        identity_verified=True,
    )
    req2_pending = replace(req1_pending, requirement_id="req-2")
    base_eval = CandidateEvaluationState(
        candidate_id="cand-1",
        candidate_head_sha="c" * 40,
        base_sha="b" * 40,
        has_indirect_impact=True,
        validation_generation=2,
        expected_set_digest="exp-digest-1",
        actual_expected_set_digest="exp-digest-1",
        comparison_input_digest="cmp-digest-1",
        evidence_generation=2,
        verifications=(req1_pending, req2_pending),
    )
    req1_passed = replace(req1_pending, status=VerificationStatus.PASSED)
    updated, ok, reasons = collect_and_reclassify_revalidation(
        task,
        spec=spec,
        collected_items=(req1_passed,),
        expected_validation_generation=2,
        expected_evidence_digest="ev-2",
        base_evaluation=base_eval,
    )
    assert ok is True
    assert reasons == ()
    assert (
        updated.classification
        == CrossEpicStaleClassification.REVALIDATION_REQUIRED.value
    )
    assert updated.action is PartialRecoveryAction.REVALIDATE
    assert updated.attached_validation_generation is None


def test_publish_parent_under_claim_fails_closed_when_order_gate_lacks_plan(
    tmp_path: Path,
) -> None:
    from orchestune.integrator.semantic_claim import ClaimStatus

    ctx = SimpleNamespace(
        repository_root=tmp_path,
        config=SimpleNamespace(stale_read_gate="required", cross_epic_order_gate=True),
        attempt_identity=SimpleNamespace(
            parent_issue_number=2542,
            attempt_id="att-1",
        ),
        semantic_review_state=SimpleNamespace(base_sha="1" * 40, head_sha="2" * 40),
        forge=SimpleNamespace(get_authenticated_user=lambda: "bot"),
    )
    with (
        patch.object(
            attempt_mod,
            "acquire_semantic_claim",
            return_value=SimpleNamespace(
                status=ClaimStatus.ACQUIRED, claim=object(), detail=""
            ),
        ),
        patch.object(
            attempt_mod,
            "validate_finalization_context",
            return_value=None,
        ),
        patch.object(attempt_mod, "_publish_parent_refs") as push_mock,
    ):
        res = publish_parent_under_claim(ctx)
    assert res.pushed is False
    assert res.detail == "order_plan_revalidation_failed:missing_plan_or_loader"
    push_mock.assert_not_called()
