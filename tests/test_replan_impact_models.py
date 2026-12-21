"""Tests for pure L0 replan impact-analysis DTO contracts (#2583)."""

from __future__ import annotations

import json
from dataclasses import FrozenInstanceError

import pytest

import orchestune.replan as replan_pkg
from orchestune.replan.impact_models import (
    IMPACT_REPORT_SCHEMA_VERSION,
    ClaimObservation,
    EdgeDiff,
    ImpactClassification,
    ImpactEvidence,
    ImpactItem,
    ImpactReport,
    OldSubtaskObservation,
    PrObservation,
    RequirementDiff,
)


def test_public_reexports() -> None:
    for name in (
        "IMPACT_REPORT_SCHEMA_VERSION",
        "ClaimObservation",
        "EdgeDiff",
        "ImpactClassification",
        "ImpactEvidence",
        "ImpactItem",
        "ImpactReport",
        "OldSubtaskObservation",
        "PrObservation",
        "RequirementDiff",
    ):
        assert hasattr(replan_pkg, name)
        assert name in replan_pkg.__all__


def test_impact_classification_values() -> None:
    assert [member.value for member in ImpactClassification] == [
        "keep",
        "modify",
        "add",
        "retire_candidate",
        "needs_review",
    ]
    assert isinstance(ImpactClassification.KEEP, str)
    assert ImpactClassification.KEEP == "keep"


def test_pr_observation_normalization_and_immutability() -> None:
    obs = PrObservation(
        pr_number=42,
        state="open",
        linked_issue_numbers=(10, 5, 10),
        head_sha="abc123",
        merge_commit_oid=None,
        changed_files=("b.py", "a.py", "b.py"),
        complete=True,
    )
    assert obs.linked_issue_numbers == (5, 10)
    assert obs.changed_files == ("a.py", "b.py")
    with pytest.raises(FrozenInstanceError):
        obs.state = "closed"  # type: ignore[misc]


@pytest.mark.parametrize("bad_number", [0, -1, True, False, "1"])
def test_pr_observation_rejects_invalid_pr_number(bad_number: object) -> None:
    with pytest.raises(ValueError, match="pr_number"):
        PrObservation(
            pr_number=bad_number,  # type: ignore[arg-type]
            state="open",
        )


def test_pr_observation_rejects_invalid_linked_issue_numbers() -> None:
    with pytest.raises(ValueError, match="linked_issue_numbers"):
        PrObservation(pr_number=1, state="open", linked_issue_numbers=(0,))
    with pytest.raises(ValueError, match="linked_issue_numbers"):
        PrObservation(pr_number=1, state="open", linked_issue_numbers=(True,))


def test_claim_observation_validation_and_immutability() -> None:
    obs = ClaimObservation(
        issue_number=2583,
        source="lease",
        claim_id="claim-1",
        owner_id="worker-a",
        stage="claimed",
        lease_generation=2,
    )
    assert obs.issue_number == 2583
    assert obs.lease_generation == 2
    with pytest.raises(FrozenInstanceError):
        obs.stage = "done"  # type: ignore[misc]
    with pytest.raises(ValueError, match="issue_number"):
        ClaimObservation(
            issue_number=0,
            source="lease",
            claim_id="claim-1",
            owner_id="worker-a",
            stage="claimed",
            lease_generation=1,
        )
    with pytest.raises(ValueError, match="lease_generation"):
        ClaimObservation(
            issue_number=1,
            source="lease",
            claim_id="claim-1",
            owner_id="worker-a",
            stage="claimed",
            lease_generation=-1,
        )


def test_requirement_diff_preserves_line_order() -> None:
    diff = RequirementDiff(
        subject_id="parent:2539",
        before=("excel import", "validation"),
        after=("validation", "excel import", "csv import"),
        added=("csv import",),
        removed=(),
        has_evidence=True,
    )
    assert diff.before == ("excel import", "validation")
    assert diff.after == ("validation", "excel import", "csv import")
    assert diff.added == ("csv import",)
    assert diff.removed == ()
    assert diff.has_evidence is True
    with pytest.raises(ValueError, match="subject_id"):
        RequirementDiff(
            subject_id=" ",
            before=(),
            after=(),
        )


def test_edge_diff_deduplicates_and_sorts_pairs() -> None:
    diff = EdgeDiff(
        added=(("b", "c"), ("a", "b"), ("b", "c")),
        removed=(("x", "y"), ("a", "z"), ("x", "y")),
    )
    assert diff.added == (("a", "b"), ("b", "c"))
    assert diff.removed == (("a", "z"), ("x", "y"))
    with pytest.raises(ValueError, match="prerequisite"):
        EdgeDiff(added=(("", "b"),), removed=())
    with pytest.raises(ValueError, match="pairs"):
        EdgeDiff(added=(("a",),), removed=())  # type: ignore[arg-type]


def test_old_subtask_observation_normalizes_collections() -> None:
    obs = OldSubtaskObservation(
        subtask_id="excel-parser",
        issue_number=101,
        state="CLOSED",
        status_labels=("status:done", "priority:high", "status:done"),
        dependency_issue_numbers=(100, 99, 100),
    )
    assert obs.status_labels == ("priority:high", "status:done")
    assert obs.dependency_issue_numbers == (99, 100)
    with pytest.raises(ValueError, match="issue_number"):
        OldSubtaskObservation(subtask_id="a", issue_number=0, state="OPEN")


def test_impact_evidence_distinguishes_unobserved_from_empty() -> None:
    unobserved = ImpactEvidence(
        parent_before_requirements=("r1",),
        parent_after_requirements=("r1", "r2"),
        prs=None,
        claims=None,
    )
    assert unobserved.prs is None
    assert unobserved.claims is None

    empty_observed = ImpactEvidence(
        parent_before_requirements=("r1",),
        parent_after_requirements=("r1", "r2"),
        prs=(),
        claims=(),
    )
    assert empty_observed.prs == ()
    assert empty_observed.claims == ()


def test_impact_evidence_normalizes_mappings_and_requires_reason_when_missing_plan() -> (
    None
):
    pr1 = PrObservation(pr_number=20, state="open", linked_issue_numbers=(2, 1))
    pr2 = PrObservation(pr_number=10, state="merged", linked_issue_numbers=(1,))
    claim1 = ClaimObservation(
        issue_number=2,
        source="lease",
        claim_id="c2",
        owner_id="w2",
        stage="claimed",
        lease_generation=1,
    )
    claim2 = ClaimObservation(
        issue_number=1,
        source="lease",
        claim_id="c1",
        owner_id="w1",
        stage="claimed",
        lease_generation=1,
    )
    sub1 = OldSubtaskObservation(subtask_id="b", issue_number=2, state="OPEN")
    sub2 = OldSubtaskObservation(subtask_id="a", issue_number=1, state="CLOSED")
    evidence = ImpactEvidence(
        parent_before_requirements=("a", "b"),
        parent_after_requirements=("b", "a"),
        old_subtasks=(sub1, sub2),
        old_id_to_issue_number=(("b", 2), ("a", 1)),
        prs=(pr1, pr2),
        claims=(claim1, claim2),
        observation_errors=("err2", "err1", "err2"),
        old_plan_missing_reason="parent plan marker absent",
    )
    assert evidence.old_subtasks == (sub2, sub1)
    assert evidence.old_id_to_issue_number == (("a", 1), ("b", 2))
    assert evidence.prs == (pr2, pr1)
    assert evidence.claims == (claim2, claim1)
    assert evidence.observation_errors == ("err1", "err2")
    assert evidence.old_plan_missing_reason == "parent plan marker absent"


def test_impact_item_validation_and_normalization() -> None:
    keep_item = ImpactItem(
        old_id="excel-parser",
        new_id="excel-parser",
        old_issue_number=101,
        new_issue_number=None,
        classification=ImpactClassification.KEEP,
        reason_code="unchanged",
        reason_message="No contract or requirement change",
        evidence_pr_numbers=(12, 10, 12),
        propagated_from_ids=("core-iface", "api", "core-iface"),
        revalidate_targets=("tests/test_b.py", "tests/test_a.py", "tests/test_b.py"),
    )
    # keep inherits old_issue_number when new_issue_number is None
    assert keep_item.new_issue_number == 101
    assert keep_item.evidence_pr_numbers == (10, 12)
    assert keep_item.propagated_from_ids == ("api", "core-iface")
    assert keep_item.revalidate_targets == ("tests/test_a.py", "tests/test_b.py")

    # Both IDs missing -> rejected
    with pytest.raises(ValueError, match="old_id or new_id"):
        ImpactItem(
            old_id=None,
            new_id=None,
            old_issue_number=None,
            new_issue_number=None,
            classification=ImpactClassification.NEEDS_REVIEW,
            reason_code="missing",
            reason_message="missing",
        )

    # ADD cannot have old_id
    with pytest.raises(ValueError, match="add"):
        ImpactItem(
            old_id="old",
            new_id="new",
            old_issue_number=None,
            new_issue_number=None,
            classification=ImpactClassification.ADD,
            reason_code="new_req",
            reason_message="added",
        )

    # KEEP requires both old_id and new_id
    with pytest.raises(ValueError, match="keep"):
        ImpactItem(
            old_id="old",
            new_id=None,
            old_issue_number=1,
            new_issue_number=None,
            classification=ImpactClassification.KEEP,
            reason_code="unchanged",
            reason_message="unchanged",
        )

    # RETIRE_CANDIDATE cannot have new_id
    with pytest.raises(ValueError, match="retire_candidate"):
        ImpactItem(
            old_id="old",
            new_id="new",
            old_issue_number=1,
            new_issue_number=None,
            classification=ImpactClassification.RETIRE_CANDIDATE,
            reason_code="removed",
            reason_message="removed",
        )

    # Non-positive issue number rejected
    with pytest.raises(ValueError, match="old_issue_number"):
        ImpactItem(
            old_id="old",
            new_id="old",
            old_issue_number=0,
            new_issue_number=None,
            classification=ImpactClassification.KEEP,
            reason_code="unchanged",
            reason_message="unchanged",
        )


def test_impact_report_determinism_hash_and_applicability() -> None:
    item_keep = ImpactItem(
        old_id="excel-parser",
        new_id="excel-parser",
        old_issue_number=101,
        new_issue_number=None,
        classification=ImpactClassification.KEEP,
        reason_code="unchanged",
        reason_message="Excel parser unaffected",
        revalidate_targets=("tests/test_excel.py",),
    )
    item_add = ImpactItem(
        old_id=None,
        new_id="csv-parser",
        old_issue_number=None,
        new_issue_number=None,
        classification=ImpactClassification.ADD,
        reason_code="new_requirement",
        reason_message="CSV import requested",
        revalidate_targets=("tests/test_csv.py",),
    )
    parent_diff = RequirementDiff(
        subject_id="parent:2539",
        before=("excel",),
        after=("excel", "csv"),
        added=("csv",),
        removed=(),
        has_evidence=True,
    )
    edge_diff = EdgeDiff(
        added=(("core", "csv-parser"), ("core", "excel-parser")),
        removed=(),
    )

    report_a = ImpactReport(
        items=(item_keep, item_add),
        parent_requirement_diff=parent_diff,
        edge_diff=edge_diff,
        revalidate_targets=("tests/test_integration.py", "tests/test_csv.py"),
        blocking_reasons=(),
    )
    report_b = ImpactReport(
        items=(item_add, item_keep),
        parent_requirement_diff=parent_diff,
        edge_diff=EdgeDiff(
            added=(("core", "excel-parser"), ("core", "csv-parser")),
            removed=(),
        ),
        revalidate_targets=("tests/test_csv.py", "tests/test_integration.py"),
        blocking_reasons=(),
    )

    assert report_a.schema_version == IMPACT_REPORT_SCHEMA_VERSION
    assert report_a.applicable is True
    assert report_a.to_dict() == report_b.to_dict()
    assert report_a.to_canonical_json() == report_b.to_canonical_json()
    assert report_a.canonical_hash() == report_b.canonical_hash()
    parsed = json.loads(report_a.to_canonical_json())
    assert parsed["schema_version"] == IMPACT_REPORT_SCHEMA_VERSION
    assert parsed["applicable"] is True

    # needs_review item makes report non-applicable
    review_item = ImpactItem(
        old_id="ambiguous",
        new_id=None,
        old_issue_number=105,
        new_issue_number=None,
        classification=ImpactClassification.NEEDS_REVIEW,
        reason_code="insufficient_evidence",
        reason_message="Cannot verify ownership",
    )
    non_applicable_review = ImpactReport(
        items=(review_item,),
        parent_requirement_diff=parent_diff,
        edge_diff=EdgeDiff(),
    )
    assert non_applicable_review.applicable is False

    # blocking_reasons makes report non-applicable
    non_applicable_blocker = ImpactReport(
        items=(item_keep,),
        parent_requirement_diff=parent_diff,
        edge_diff=EdgeDiff(),
        blocking_reasons=("stale_plan_generation",),
    )
    assert non_applicable_blocker.applicable is False


def test_nested_collections_are_immutable_tuples() -> None:
    report = ImpactReport(
        items=(
            ImpactItem(
                old_id="a",
                new_id="a",
                old_issue_number=1,
                new_issue_number=1,
                classification=ImpactClassification.MODIFY,
                reason_code="contract_changed",
                reason_message="shared interface updated",
                evidence_pr_numbers=[3, 1],  # type: ignore[arg-type]
                propagated_from_ids=["z", "a"],  # type: ignore[arg-type]
                revalidate_targets=["t2", "t1"],  # type: ignore[arg-type]
            ),
        ),
        parent_requirement_diff=RequirementDiff(
            subject_id="parent:1",
            before=["r1"],  # type: ignore[arg-type]
            after=["r1", "r2"],  # type: ignore[arg-type]
            added=["r2"],  # type: ignore[arg-type]
            removed=[],  # type: ignore[arg-type]
        ),
        edge_diff=EdgeDiff(
            added=[("b", "c"), ("a", "b")],  # type: ignore[arg-type]
            removed=[],  # type: ignore[arg-type]
        ),
        revalidate_targets=["t2", "t1"],  # type: ignore[arg-type]
        blocking_reasons=["b2", "b1"],  # type: ignore[arg-type]
    )
    assert isinstance(report.items, tuple)
    assert isinstance(report.items[0].evidence_pr_numbers, tuple)
    assert isinstance(report.items[0].propagated_from_ids, tuple)
    assert isinstance(report.items[0].revalidate_targets, tuple)
    assert isinstance(report.parent_requirement_diff.before, tuple)
    assert isinstance(report.edge_diff.added, tuple)
    assert isinstance(report.revalidate_targets, tuple)
    assert isinstance(report.blocking_reasons, tuple)
    assert report.blocking_reasons == ("b1", "b2")


def test_observation_to_dict_and_invalid_types() -> None:
    pr = PrObservation(
        pr_number=7,
        state="merged",
        linked_issue_numbers=(3, 1),
        head_sha="deadbeef",
        merge_commit_oid="cafebabe",
        changed_files=("b.py", "a.py"),
        complete=False,
    )
    assert pr.to_dict() == {
        "pr_number": 7,
        "state": "merged",
        "linked_issue_numbers": [1, 3],
        "head_sha": "deadbeef",
        "merge_commit_oid": "cafebabe",
        "changed_files": ["a.py", "b.py"],
        "complete": False,
    }
    claim = ClaimObservation(
        issue_number=3,
        source="issue_body",
        claim_id="c-1",
        owner_id="w-1",
        stage="in_progress",
        lease_generation=None,
    )
    assert claim.to_dict() == {
        "issue_number": 3,
        "source": "issue_body",
        "claim_id": "c-1",
        "owner_id": "w-1",
        "stage": "in_progress",
        "lease_generation": None,
    }
    with pytest.raises(TypeError, match="complete"):
        PrObservation(pr_number=1, state="open", complete="yes")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="strings"):
        RequirementDiff(subject_id="p:1", before=(1,), after=())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="has_evidence"):
        RequirementDiff(subject_id="p:1", before=(), after=(), has_evidence=1)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="OldSubtaskObservation"):
        ImpactEvidence(old_subtasks=("bad",))  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="PrObservation"):
        ImpactEvidence(prs=("bad",))  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="ClaimObservation"):
        ImpactEvidence(claims=("bad",))  # type: ignore[arg-type]
    req = RequirementDiff(
        subject_id="a",
        before=("old",),
        after=("new",),
        added=("new",),
        removed=("old",),
    )
    item = ImpactItem(
        old_id="a",
        new_id="a",
        old_issue_number=1,
        new_issue_number=1,
        classification="modify",  # type: ignore[arg-type]
        reason_code="changed",
        reason_message="updated",
        requirement_diff=req,
    )
    assert item.classification is ImpactClassification.MODIFY
    assert item.to_dict()["requirement_diff"] == req.to_dict()
    with pytest.raises(TypeError, match="RequirementDiff"):
        ImpactItem(
            old_id="a",
            new_id="a",
            old_issue_number=1,
            new_issue_number=1,
            classification=ImpactClassification.MODIFY,
            reason_code="changed",
            reason_message="updated",
            requirement_diff="bad",  # type: ignore[arg-type]
        )
    with pytest.raises(TypeError, match="parent_requirement_diff"):
        ImpactReport(
            items=(),
            parent_requirement_diff="bad",  # type: ignore[arg-type]
            edge_diff=EdgeDiff(),
        )
    with pytest.raises(TypeError, match="EdgeDiff"):
        ImpactReport(
            items=(),
            parent_requirement_diff=req,
            edge_diff="bad",  # type: ignore[arg-type]
        )
    with pytest.raises(TypeError, match="ImpactItem"):
        ImpactReport(
            items=("bad",),  # type: ignore[arg-type]
            parent_requirement_diff=req,
            edge_diff=EdgeDiff(),
        )
