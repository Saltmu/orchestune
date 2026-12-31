"""Tests for C4a (#2651): ordered-pair WWResolutionEvidence binding and persistence."""

from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from orchestune.integrator.merge_policy import (
    ConflictOrderAction,
    EpicCandidateFacts,
    StandaloneViability,
    plan_cross_epic_integration_order,
)
from orchestune.read_dependencies.contracts import ReadCoverage, canonical_json_sha256
from orchestune.read_dependencies.cross_epic_codec import (
    evidence_record_to_dict,
    parse_evidence_record,
)
from orchestune.read_dependencies.cross_epic_contracts import (
    CompletenessCheckResult,
    CompletenessStatus,
    CrossEpicTarget,
    EvidenceRecordId,
    EvidenceRecordKind,
    ValidationEvidenceV2,
    ValidationRecordRef,
    WriteEntry,
    WriteSet,
    WWResolutionEvidence,
    compute_conflict_resources_digest,
    seal_cross_epic_record,
)
from orchestune.read_dependencies.cross_epic_storage import (
    read_evidence_record,
    verify_ww_resolutions_from_storage,
    write_immutable_evidence_ref,
)
from orchestune.read_dependencies.detection import (
    ConflictTaskNode,
    build_cross_epic_conflict_graph,
)

TARGET = CrossEpicTarget(repository="Saltmu/orchestune", target_ref="refs/heads/main")
MAIN_SHA = "a" * 40
EXPECTED_DIGEST = "c" * 64
COMBINED_SHA = "d" * 40
ALT_COMBINED_SHA = "e" * 40


def _complete_check(generation: int = 1) -> CompletenessCheckResult:
    return CompletenessCheckResult(
        status=CompletenessStatus.COMPLETE,
        reasons=(),
        detail="ok",
        publication_generation=generation,
        expected_set_digest=EXPECTED_DIGEST,
        verified_records=(),
        allow_downstream_comparison=True,
        blocks_subsequent_merge=False,
    )


def _node(parent: int, issue: int, writes: tuple[str, ...]) -> ConflictTaskNode:
    entries = tuple(
        WriteEntry(
            change_kind="M",
            old_path=path,
            new_path=path,
            old_mode="100644",
            new_mode="100644",
            old_oid="1" * 40,
            new_oid="2" * 40,
        )
        for path in writes
    )
    return ConflictTaskNode(
        target=TARGET,
        parent_issue_number=parent,
        issue_number=issue,
        subtask_id=f"task-{issue}",
        claim_id=f"claim-{issue}",
        attempt_id=f"attempt-{issue}",
        implementation_generation=1,
        input_base_sha=MAIN_SHA,
        head_sha=f"{issue:040x}",
        declared_reads=(),
        read_coverage=ReadCoverage.COMPLETE,
        write_set=WriteSet(entries=entries),
        evidence_digest=f"{parent:032x}{issue:032x}",
    )


def _facts(
    parent: int,
    *,
    head_sha: str | None = None,
    priority: int | None = None,
    viability: StandaloneViability = StandaloneViability.VIABLE,
    required_ci_passed: bool = True,
    required_review_passed: bool = True,
) -> EpicCandidateFacts:
    return EpicCandidateFacts(
        parent_issue_number=parent,
        target_main_sha=MAIN_SHA,
        parent_head_sha=head_sha or f"{parent:040x}",
        publication_generation=1,
        expected_set_digest=EXPECTED_DIGEST,
        evidence_complete=True,
        plan_dag_ready=True,
        approved=True,
        required_review_passed=required_review_passed,
        required_ci_passed=required_ci_passed,
        viability=viability,
        is_started=False,
        priority=parent if priority is None else priority,
    )


def _ref(parent: int, attempt: str, digest_char: str) -> ValidationRecordRef:
    return ValidationRecordRef(
        record_id=EvidenceRecordId(
            target=TARGET,
            parent_issue_number=parent,
            issue_number=parent + 1,
            subtask_id=f"val-{attempt}",
            claim_id=f"claim-{attempt}",
            attempt_id=attempt,
            kind=EvidenceRecordKind.VALIDATION,
            generation=1,
        ),
        record_digest=digest_char * 64,
    )


def _ww_ev(
    pred: int,
    succ: int,
    resources: tuple[str, ...] = ("x",),
    *,
    pred_head: str | None = None,
    succ_head: str | None = None,
    combined_sha: str = COMBINED_SHA,
    rebased_on_sha: str | None = None,
    ci_missing: bool = False,
) -> WWResolutionEvidence:
    ph = pred_head or f"{pred:040x}"
    sh = succ_head or f"{succ:040x}"
    return WWResolutionEvidence(
        target=TARGET,
        predecessor_parent_issue_number=pred,
        successor_parent_issue_number=succ,
        predecessor_head_sha=ph,
        successor_head_sha=sh,
        comparison_main_sha=MAIN_SHA,
        publication_generation=1,
        expected_set_digest=EXPECTED_DIGEST,
        conflict_resources_digest=compute_conflict_resources_digest(resources),
        combined_candidate_sha=combined_sha,
        rebased_on_sha=rebased_on_sha or ph,
        predecessor_acceptance_ref=_ref(pred, f"pa-{pred}-{succ}", "1"),
        successor_acceptance_ref=_ref(succ, f"sa-{pred}-{succ}", "2"),
        shared_contracts_ref=_ref(succ, f"sc-{pred}-{succ}", "3"),
        review_ref=_ref(succ, f"rv-{pred}-{succ}", "4"),
        ci_ref=None if ci_missing else _ref(succ, f"ci-{pred}-{succ}", "5"),
    )


def _init_git_repo(tmp_path: Path) -> str:
    subprocess.run(["git", "init", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    (tmp_path / "f.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "f.txt"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=tmp_path, check=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_ww_evidence_preserves_order_and_rejects_same_parent() -> None:
    ev_ba = _ww_ev(20, 10)
    assert ev_ba.predecessor_parent_issue_number == 20
    assert ev_ba.successor_parent_issue_number == 10
    assert ev_ba.pair_scope_key() != _ww_ev(10, 20).pair_scope_key()
    with pytest.raises(ValueError, match="differ"):
        _ww_ev(10, 10)


def test_three_parent_ww_all_pairs_resolved_and_mismatch_cases() -> None:
    graph = build_cross_epic_conflict_graph(
        target=TARGET,
        comparison_main_sha=MAIN_SHA,
        nodes=[_node(10, 11, ("x",)), _node(20, 21, ("x",)), _node(30, 31, ("x",))],
        completeness=_complete_check(),
    )
    cands = {10: _facts(10), 20: _facts(20), 30: _facts(30)}
    all_ev = (_ww_ev(10, 20), _ww_ev(10, 30), _ww_ev(20, 30))

    plan_ok = plan_cross_epic_integration_order(
        graph=graph, candidates=cands, ww_resolutions=all_ev
    )
    assert plan_ok.groups[0].ordered_parents == (10, 20, 30)
    assert plan_ok.groups[0].ww_unresolved is False

    # Reversed direction (10->20 replaced with 20->10) stays unresolved.
    plan_rev = plan_cross_epic_integration_order(
        graph=graph,
        candidates=cands,
        ww_resolutions=(_ww_ev(20, 10), _ww_ev(10, 30), _ww_ev(20, 30)),
    )
    assert plan_rev.groups[0].ww_unresolved is True

    # Single-side HEAD change stays unresolved.
    cands_repushed = {**cands, 20: _facts(20, head_sha="f" * 40)}
    plan_head = plan_cross_epic_integration_order(
        graph=graph, candidates=cands_repushed, ww_resolutions=all_ev
    )
    assert plan_head.groups[0].ww_unresolved is True

    # Conflicting combined_candidate_sha for same pair scope stays unresolved.
    plan_conflict = plan_cross_epic_integration_order(
        graph=graph,
        candidates=cands,
        ww_resolutions=(*all_ev, _ww_ev(10, 20, combined_sha=ALT_COMBINED_SHA)),
    )
    assert plan_conflict.groups[0].ww_unresolved is True

    # Missing CI ref stays unresolved.
    plan_no_ci = plan_cross_epic_integration_order(
        graph=graph,
        candidates=cands,
        ww_resolutions=(
            _ww_ev(10, 20, ci_missing=True),
            _ww_ev(10, 30),
            _ww_ev(20, 30),
        ),
    )
    assert plan_no_ci.groups[0].ww_unresolved is True

    # Rebased-on SHA mismatch stays unresolved.
    plan_bad_rebase = plan_cross_epic_integration_order(
        graph=graph,
        candidates=cands,
        ww_resolutions=(
            _ww_ev(10, 20, rebased_on_sha="9" * 40),
            _ww_ev(10, 30),
            _ww_ev(20, 30),
        ),
    )
    assert plan_bad_rebase.groups[0].ww_unresolved is True


def test_ww_resource_addition_invalidates_evidence() -> None:
    graph = build_cross_epic_conflict_graph(
        target=TARGET,
        comparison_main_sha=MAIN_SHA,
        nodes=[_node(10, 11, ("x", "y")), _node(20, 21, ("x", "y"))],
        completeness=_complete_check(),
    )
    cands = {10: _facts(10), 20: _facts(20)}
    plan_old_res = plan_cross_epic_integration_order(
        graph=graph, candidates=cands, ww_resolutions=(_ww_ev(10, 20, ("x",)),)
    )
    assert plan_old_res.groups[0].ww_unresolved is True

    plan_new_res = plan_cross_epic_integration_order(
        graph=graph, candidates=cands, ww_resolutions=(_ww_ev(10, 20, ("x", "y")),)
    )
    assert plan_new_res.groups[0].ww_unresolved is False


def test_ww_order_undecided_stays_unresolved_and_preserves_hold() -> None:
    graph = build_cross_epic_conflict_graph(
        target=TARGET,
        comparison_main_sha=MAIN_SHA,
        nodes=[_node(10, 11, ("x",)), _node(20, 21, ("x",))],
        completeness=_complete_check(),
    )
    cands = {
        10: _facts(10, viability=StandaloneViability.NOT_VIABLE),
        20: _facts(20, viability=StandaloneViability.NOT_VIABLE),
    }
    plan = plan_cross_epic_integration_order(
        graph=graph, candidates=cands, ww_resolutions=(_ww_ev(10, 20),)
    )
    assert plan.groups[0].ww_unresolved is True
    assert all(
        d.action is ConflictOrderAction.HOLD_HUMAN_REVIEW for d in plan.decisions
    )


def test_legacy_v2_validation_record_digest_and_codec_preserved() -> None:
    rid = EvidenceRecordId(
        target=TARGET,
        parent_issue_number=10,
        issue_number=11,
        subtask_id="val-1",
        claim_id="claim-1",
        attempt_id="a1",
        kind=EvidenceRecordKind.VALIDATION,
        generation=1,
    )
    rec = seal_cross_epic_record(
        ValidationEvidenceV2(
            record_id=rid,
            base_sha=MAIN_SHA,
            candidate_head_sha=COMBINED_SHA,
            evidence_set_digest=EXPECTED_DIGEST,
            required_checks=("ci",),
            ci_result="passed",
            review_result="passed",
            acceptance_result="passed",
        )
    )
    payload = evidence_record_to_dict(rec)
    assert "ww_resolution" not in payload
    assert payload["digest"] == canonical_json_sha256(rec.digest_input())
    parsed = parse_evidence_record(payload)
    assert isinstance(parsed, ValidationEvidenceV2)
    assert parsed.ww_resolution is None
    assert parsed.digest == rec.digest


def test_ww_storage_round_trip_verification_and_conflicts(tmp_path: Path) -> None:
    sha = _init_git_repo(tmp_path)

    def _make_val(
        parent: int, attempt: str, *, ci: str = "passed", cand: str = sha
    ) -> ValidationEvidenceV2:
        rec = seal_cross_epic_record(
            ValidationEvidenceV2(
                record_id=EvidenceRecordId(
                    target=TARGET,
                    parent_issue_number=parent,
                    issue_number=parent + 1,
                    subtask_id=f"s-{attempt}",
                    claim_id=f"c-{attempt}",
                    attempt_id=attempt,
                    kind=EvidenceRecordKind.VALIDATION,
                    generation=1,
                ),
                base_sha=sha,
                candidate_head_sha=cand,
                evidence_set_digest=EXPECTED_DIGEST,
                required_checks=("ci",),
                ci_result=ci,
                review_result="passed",
                acceptance_result="passed",
            )
        )
        write_immutable_evidence_ref(rec, cwd=tmp_path)
        return rec

    pa = _make_val(10, "pa")
    sa = _make_val(20, "sa")
    sc = _make_val(20, "sc")
    rv = _make_val(20, "rv")
    ci = _make_val(20, "ci")
    assert pa.digest and sa.digest and sc.digest and rv.digest and ci.digest

    ww = WWResolutionEvidence(
        target=TARGET,
        predecessor_parent_issue_number=10,
        successor_parent_issue_number=20,
        predecessor_head_sha=sha,
        successor_head_sha=sha,
        comparison_main_sha=sha,
        publication_generation=1,
        expected_set_digest=EXPECTED_DIGEST,
        conflict_resources_digest=compute_conflict_resources_digest(("x",)),
        combined_candidate_sha=sha,
        rebased_on_sha=sha,
        predecessor_acceptance_ref=ValidationRecordRef(
            record_id=pa.record_id, record_digest=pa.digest
        ),
        successor_acceptance_ref=ValidationRecordRef(
            record_id=sa.record_id, record_digest=sa.digest
        ),
        shared_contracts_ref=ValidationRecordRef(
            record_id=sc.record_id, record_digest=sc.digest
        ),
        review_ref=ValidationRecordRef(record_id=rv.record_id, record_digest=rv.digest),
        ci_ref=ValidationRecordRef(record_id=ci.record_id, record_digest=ci.digest),
    )
    wrapper = seal_cross_epic_record(
        replace(
            pa,
            record_id=replace(pa.record_id, attempt_id="ww-wrap"),
            ww_resolution=ww,
        )
    )
    write_immutable_evidence_ref(wrapper, cwd=tmp_path)
    loaded = read_evidence_record(wrapper.record_id, cwd=tmp_path)
    verified = verify_ww_resolutions_from_storage([loaded], cwd=tmp_path)
    assert len(verified) == 1
    assert verified[0].ci_ref is not None

    # Failing CI record clears ci_ref on restoration.
    bad_ci = _make_val(20, "bad-ci", ci="failed")
    assert bad_ci.digest is not None
    ww_bad_ci = replace(
        ww,
        ci_ref=ValidationRecordRef(
            record_id=bad_ci.record_id, record_digest=bad_ci.digest
        ),
    )
    wrapper_bad = seal_cross_epic_record(
        replace(
            wrapper,
            record_id=replace(wrapper.record_id, attempt_id="ww-bad"),
            ww_resolution=ww_bad_ci,
        )
    )
    verified_bad = verify_ww_resolutions_from_storage([wrapper_bad], cwd=tmp_path)
    assert len(verified_bad) == 1
    assert verified_bad[0].ci_ref is None

    # Conflicting entries for same pair_scope_key are both dropped.
    assert (
        verify_ww_resolutions_from_storage([wrapper, wrapper_bad], cwd=tmp_path) == ()
    )

    # Acceptance record belonging to another parent (99) is rejected for 10->20.
    other_acc = _make_val(99, "other-acc")
    assert other_acc.digest is not None
    other_ref = ValidationRecordRef(
        record_id=other_acc.record_id, record_digest=other_acc.digest
    )
    ww_wrong_parents = replace(
        ww,
        predecessor_acceptance_ref=other_ref,
        successor_acceptance_ref=other_ref,
    )
    wrapper_wrong = seal_cross_epic_record(
        replace(
            wrapper,
            record_id=replace(wrapper.record_id, attempt_id="ww-wrong-parent"),
            ww_resolution=ww_wrong_parents,
        )
    )
    verified_wrong = verify_ww_resolutions_from_storage([wrapper_wrong], cwd=tmp_path)
    assert len(verified_wrong) == 1
    assert verified_wrong[0].predecessor_acceptance_ref is None
    assert verified_wrong[0].successor_acceptance_ref is None


def test_direct_policy_rejects_wrong_or_swapped_acceptance_parents() -> None:
    graph = build_cross_epic_conflict_graph(
        target=TARGET,
        comparison_main_sha=MAIN_SHA,
        nodes=[_node(10, 11, ("x",)), _node(20, 21, ("x",))],
        completeness=_complete_check(),
    )
    cands = {10: _facts(10), 20: _facts(20)}
    base = _ww_ev(10, 20)
    wrong_parent = replace(
        base,
        predecessor_acceptance_ref=_ref(99, "pa-99", "9"),
        successor_acceptance_ref=_ref(99, "sa-99", "9"),
    )
    swapped = replace(
        base,
        predecessor_acceptance_ref=_ref(20, "pa-20", "8"),
        successor_acceptance_ref=_ref(10, "sa-10", "7"),
    )
    for bad in (wrong_parent, swapped):
        plan = plan_cross_epic_integration_order(
            graph=graph, candidates=cands, ww_resolutions=(bad,)
        )
        assert plan.groups[0].ww_unresolved is True


def test_coordinator_forwards_ww_resolutions_and_checks_drift() -> None:
    from orchestune.integrator.coordinator import evaluate_cross_epic_integration_order

    graph = build_cross_epic_conflict_graph(
        target=TARGET,
        comparison_main_sha=MAIN_SHA,
        nodes=[_node(10, 11, ("x",)), _node(20, 21, ("x",))],
        completeness=_complete_check(),
    )
    cands = {10: _facts(10), 20: _facts(20)}
    ev = _ww_ev(10, 20)

    from orchestune.integrator.merge_policy import OrderSelectionGeneration

    resolved_plan = evaluate_cross_epic_integration_order(
        graph=graph,
        candidates=cands,
        load_current=lambda: OrderSelectionGeneration(
            comparison_main_sha=MAIN_SHA,
            publication_generation=1,
            expected_set_digest=EXPECTED_DIGEST,
            graph_digest=graph.graph_digest,
            parent_head_shas=tuple(
                sorted((p, f.parent_head_sha) for p, f in cands.items())
            ),
        ),
        ww_resolutions=(ev,),
    )
    assert resolved_plan.plan_invalidated is False
    assert resolved_plan.groups[0].ww_unresolved is False

    drifted_plan = evaluate_cross_epic_integration_order(
        graph=graph,
        candidates=cands,
        load_current=lambda: OrderSelectionGeneration(
            comparison_main_sha="b" * 40,
            publication_generation=1,
            expected_set_digest=EXPECTED_DIGEST,
            graph_digest=graph.graph_digest,
            parent_head_shas=tuple(
                sorted((p, f.parent_head_sha) for p, f in cands.items())
            ),
        ),
        ww_resolutions=(ev,),
    )
    assert drifted_plan.plan_invalidated is True
