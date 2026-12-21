"""Tests for pure L2 replan impact analyzer (#2584)."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from orchestune.dag.models import SubTask
from orchestune.replan.impact import build_impact_report
from orchestune.replan.impact_models import (
    ClaimObservation,
    ImpactClassification,
    ImpactEvidence,
    OldSubtaskObservation,
    PrObservation,
)
from orchestune.replan.models import ReplanPlan


@dataclass(frozen=True)
class _StubSnapshot:
    impact_evidence: ImpactEvidence


def _task(
    subtask_id: str,
    *,
    description: str = "desc",
    footprint: tuple[str, ...] = (),
    depends_on: tuple[str, ...] = (),
    acceptance_criteria: tuple[str, ...] = (),
    verification_plan: tuple[str, ...] = (),
    shared_contract: str | None = None,
    writes_shared_contract: bool = False,
) -> SubTask:
    return SubTask(
        id=subtask_id,
        description=description,
        footprint=footprint or (f"src/{subtask_id}.py",),
        symbols=(),
        depends_on=depends_on,
        risk=False,
        risk_reasons=(),
        acceptance_criteria=acceptance_criteria,
        verification_plan=verification_plan or (f"tests/test_{subtask_id}.py",),
        shared_contract=shared_contract,
        writes_shared_contract=writes_shared_contract,
    )


def _plan(*subtasks: SubTask, title: str = "plan") -> ReplanPlan:
    return ReplanPlan(
        title=title,
        parent_issue_number=2539,
        parent_issue_source="adopted",
        subtasks=tuple(subtasks),
    )


def test_excel_to_csv_scenario_keeps_excel_and_propagates_contract() -> None:
    old_core = _task(
        "core-iface",
        shared_contract="importer-api",
        writes_shared_contract=True,
        acceptance_criteria=("support excel",),
    )
    old_excel = _task(
        "excel-parser",
        depends_on=("core-iface",),
        shared_contract="importer-api",
        acceptance_criteria=("parse xlsx",),
    )
    old_unrelated = _task(
        "cli-help",
        acceptance_criteria=("show help",),
    )
    old_it = _task(
        "integration-test",
        depends_on=("excel-parser",),
        acceptance_criteria=("verify excel flow",),
    )

    new_core = _task(
        "core-iface",
        shared_contract="importer-api",
        writes_shared_contract=True,
        acceptance_criteria=("support excel", "support csv"),
    )
    new_excel = _task(
        "excel-parser",
        depends_on=("core-iface",),
        shared_contract="importer-api",
        acceptance_criteria=("parse xlsx",),
    )
    new_csv = _task(
        "csv-parser",
        depends_on=("core-iface",),
        shared_contract="importer-api",
        acceptance_criteria=("parse csv",),
    )
    new_unrelated = _task(
        "cli-help",
        acceptance_criteria=("show help",),
    )
    new_it = _task(
        "integration-test",
        depends_on=("excel-parser", "csv-parser"),
        acceptance_criteria=("verify excel flow", "verify csv flow"),
    )

    evidence = ImpactEvidence(
        parent_before_requirements=("excel import",),
        parent_after_requirements=("excel import", "csv import"),
        old_subtasks=(
            OldSubtaskObservation("core-iface", 10, "OPEN", ("status:queued",)),
            OldSubtaskObservation("excel-parser", 11, "CLOSED", ("status:done",)),
            OldSubtaskObservation("cli-help", 12, "CLOSED", ("status:done",)),
            OldSubtaskObservation("integration-test", 13, "OPEN", ("status:queued",)),
        ),
        old_id_to_issue_number=(
            ("core-iface", 10),
            ("excel-parser", 11),
            ("cli-help", 12),
            ("integration-test", 13),
        ),
        prs=(
            PrObservation(
                pr_number=50,
                state="merged",
                linked_issue_numbers=(11,),
                changed_files=("src/excel-parser.py",),
                complete=True,
            ),
            PrObservation(
                pr_number=51,
                state="merged",
                linked_issue_numbers=(12,),
                changed_files=("src/cli-help.py",),
                complete=True,
            ),
        ),
        claims=(),
    )

    report = build_impact_report(
        _plan(new_core, new_excel, new_csv, new_unrelated, new_it),
        _StubSnapshot(evidence),
        old_plan=_plan(old_core, old_excel, old_unrelated, old_it),
    )

    by_id = {item.new_id or item.old_id: item for item in report.items}
    assert report.applicable is True
    assert by_id["core-iface"].classification is ImpactClassification.MODIFY
    assert by_id["csv-parser"].classification is ImpactClassification.ADD
    assert by_id["integration-test"].classification is ImpactClassification.MODIFY

    # Excel parser is kept (NOT re-queued/modified), yet included in revalidation
    assert by_id["excel-parser"].classification is ImpactClassification.KEEP
    assert by_id["excel-parser"].new_issue_number == 11
    assert "core-iface" in by_id["excel-parser"].propagated_from_ids
    assert "tests/test_excel-parser.py" in by_id["excel-parser"].revalidate_targets
    assert "tests/test_excel-parser.py" in report.revalidate_targets

    # Unrelated completed task is untouched and NOT revalidated
    assert by_id["cli-help"].classification is ImpactClassification.KEEP
    assert by_id["cli-help"].propagated_from_ids == ()
    assert by_id["cli-help"].revalidate_targets == ()

    assert ("core-iface", "csv-parser") in report.edge_diff.added
    assert ("csv-parser", "integration-test") in report.edge_diff.added
    assert report.edge_diff.removed == ()
    assert report.parent_requirement_diff.added == ("csv import",)


def test_retire_candidate_vs_protected_old_only_task() -> None:
    old_queued = _task("obsolete-queued")
    old_claimed = _task("obsolete-claimed")
    old_done = _task("obsolete-done")

    evidence = ImpactEvidence(
        old_subtasks=(
            OldSubtaskObservation("obsolete-queued", 20, "OPEN", ("status:queued",)),
            OldSubtaskObservation(
                "obsolete-claimed", 21, "OPEN", ("status:in-progress",)
            ),
            OldSubtaskObservation("obsolete-done", 22, "CLOSED", ("status:done",)),
        ),
        old_id_to_issue_number=(
            ("obsolete-queued", 20),
            ("obsolete-claimed", 21),
            ("obsolete-done", 22),
        ),
        prs=(),
        claims=(
            ClaimObservation(
                issue_number=21,
                source="lease",
                claim_id="claim-21",
                owner_id="w1",
                stage="claimed",
                lease_generation=1,
            ),
        ),
    )

    report = build_impact_report(
        _plan(),
        _StubSnapshot(evidence),
        old_plan=_plan(old_queued, old_claimed, old_done),
    )
    by_id = {item.old_id: item for item in report.items}
    assert by_id["obsolete-queued"].classification is (
        ImpactClassification.RETIRE_CANDIDATE
    )
    assert by_id["obsolete-claimed"].classification is ImpactClassification.NEEDS_REVIEW
    assert by_id["obsolete-done"].classification is ImpactClassification.NEEDS_REVIEW
    assert report.applicable is False


def test_diamond_dependency_edge_removal_and_contract_reassignment() -> None:
    old_a = _task("a", shared_contract="c1", writes_shared_contract=True)
    old_b = _task("b", depends_on=("a",), shared_contract="c1")
    old_c = _task("c", depends_on=("a",))
    old_d = _task("d", depends_on=("b", "c"))

    new_a = _task("a", shared_contract="c2", writes_shared_contract=True)
    new_b = _task("b", depends_on=("a",), shared_contract="c1")
    new_c = _task("c", depends_on=("a",))
    new_d = _task("d", depends_on=("b",))

    evidence = ImpactEvidence(
        old_subtasks=(
            OldSubtaskObservation("a", 1, "OPEN", ("status:queued",)),
            OldSubtaskObservation("b", 2, "OPEN", ("status:queued",)),
            OldSubtaskObservation("c", 3, "OPEN", ("status:queued",)),
            OldSubtaskObservation("d", 4, "OPEN", ("status:queued",)),
        ),
        old_id_to_issue_number=(("a", 1), ("b", 2), ("c", 3), ("d", 4)),
        prs=(),
        claims=(),
    )

    report = build_impact_report(
        _plan(new_d, new_c, new_b, new_a),
        _StubSnapshot(evidence),
        old_plan=_plan(old_a, old_b, old_c, old_d),
    )
    reversed_report = build_impact_report(
        _plan(new_a, new_b, new_c, new_d),
        _StubSnapshot(evidence),
        old_plan=_plan(old_d, old_c, old_b, old_a),
    )
    assert report.to_canonical_json() == reversed_report.to_canonical_json()
    assert report.edge_diff.removed == (("c", "d"),)
    by_id = {item.new_id: item for item in report.items}
    assert by_id["a"].classification is ImpactClassification.MODIFY
    assert by_id["b"].classification is ImpactClassification.KEEP
    assert "a" in by_id["b"].propagated_from_ids
    assert by_id["c"].classification is ImpactClassification.KEEP
    assert "a" in by_id["c"].propagated_from_ids
    assert by_id["d"].classification is ImpactClassification.MODIFY


def test_cycle_and_unknown_and_self_dependency_block_apply() -> None:
    cyclic_a = _task("a", depends_on=("b",))
    cyclic_b = _task("b", depends_on=("a",))
    self_task = _task("self", depends_on=("self",))
    unknown_task = _task("orphan", depends_on=("missing",))

    evidence = ImpactEvidence(prs=(), claims=())
    report = build_impact_report(
        _plan(cyclic_a, cyclic_b, self_task, unknown_task),
        _StubSnapshot(evidence),
        old_plan=_plan(),
    )
    assert report.applicable is False
    assert any("cycle:new:a" in r for r in report.blocking_reasons)
    assert any("cycle:new:b" in r for r in report.blocking_reasons)
    assert "self_dependency:new:self" in report.blocking_reasons
    assert "unknown_dependency:new:orphan->missing" in report.blocking_reasons


def test_missing_evidence_incomplete_pr_and_pr_file_drift_force_needs_review() -> None:
    task_unobserved = _task("t-unobs")
    task_incomplete = _task("t-incomp")
    task_drift = _task("t-drift", footprint=("src/allowed.py",))

    # Missing prs / claims observation
    unobserved_report = build_impact_report(
        _plan(_task("t-unobs", description="changed")),
        _StubSnapshot(
            ImpactEvidence(
                old_subtasks=(
                    OldSubtaskObservation("t-unobs", 30, "OPEN", ("status:queued",)),
                ),
                old_id_to_issue_number=(("t-unobs", 30),),
                prs=None,
                claims=None,
            )
        ),
        old_plan=_plan(task_unobserved),
    )
    assert unobserved_report.applicable is False
    assert (
        unobserved_report.items[0].classification is ImpactClassification.NEEDS_REVIEW
    )
    assert unobserved_report.items[0].reason_code == "missing_observation_evidence"

    # Incomplete PR changed_files + out-of-footprint PR file drift
    drift_report = build_impact_report(
        _plan(task_incomplete, task_drift),
        _StubSnapshot(
            ImpactEvidence(
                old_subtasks=(
                    OldSubtaskObservation("t-incomp", 31, "CLOSED", ("status:done",)),
                    OldSubtaskObservation("t-drift", 32, "CLOSED", ("status:done",)),
                ),
                old_id_to_issue_number=(("t-incomp", 31), ("t-drift", 32)),
                prs=(
                    PrObservation(
                        pr_number=60,
                        state="merged",
                        linked_issue_numbers=(31,),
                        changed_files=("src/t-incomp.py",),
                        complete=False,
                    ),
                    PrObservation(
                        pr_number=61,
                        state="merged",
                        linked_issue_numbers=(32,),
                        changed_files=("src/allowed.py", "src/unexpected.py"),
                        complete=True,
                    ),
                ),
                claims=(),
            )
        ),
        old_plan=_plan(task_incomplete, task_drift),
    )
    by_id = {item.new_id: item for item in drift_report.items}
    assert drift_report.applicable is False
    assert by_id["t-incomp"].classification is ImpactClassification.NEEDS_REVIEW
    assert by_id["t-incomp"].reason_code == "incomplete_pr_observation"
    assert by_id["t-drift"].classification is ImpactClassification.NEEDS_REVIEW
    assert by_id["t-drift"].reason_code == "pr_changed_files_outside_footprint"


def test_missing_old_plan_and_unexplained_parent_diff_block() -> None:
    t = _task("a")
    missing_old = build_impact_report(
        _plan(t),
        _StubSnapshot(
            ImpactEvidence(
                prs=(),
                claims=(),
                old_plan_missing_reason="no manifest on parent",
            )
        ),
        old_plan=None,
    )
    assert missing_old.applicable is False
    assert "no manifest on parent" in missing_old.blocking_reasons
    assert missing_old.items[0].classification is ImpactClassification.NEEDS_REVIEW

    unexplained = build_impact_report(
        _plan(t),
        _StubSnapshot(
            ImpactEvidence(
                parent_before_requirements=("req-a",),
                parent_after_requirements=("req-a", "req-b"),
                old_subtasks=(
                    OldSubtaskObservation("a", 1, "OPEN", ("status:queued",)),
                ),
                old_id_to_issue_number=(("a", 1),),
                prs=(),
                claims=(),
            )
        ),
        old_plan=_plan(t),
    )
    assert unexplained.applicable is False
    assert "unexplained_parent_requirement_diff" in unexplained.blocking_reasons


def test_duplicate_ids_and_contradictory_mapping_block() -> None:
    t1 = _task("dup")
    t2 = _task("dup", description="second")
    evidence = ImpactEvidence(
        old_id_to_issue_number=(("dup", 1), ("dup", 2)),
        prs=(),
        claims=(),
        observation_errors=("rate_limited",),
    )
    report = build_impact_report(
        _plan(t1, t2),
        _StubSnapshot(evidence),
        old_plan=_plan(t1),
    )
    assert report.applicable is False
    assert "duplicate_subtask_id:new:dup" in report.blocking_reasons
    assert "contradictory_mapping:id:dup" in report.blocking_reasons
    assert "observation_error:rate_limited" in report.blocking_reasons


def test_mapping_mismatch_against_old_subtasks_blocks_and_protects() -> None:
    # Regression for PR #2591 P2: old_id_to_issue_number says a->10,
    # old_subtasks observes a->20 with a merged PR on #20.
    report = build_impact_report(
        _plan(),
        _StubSnapshot(
            ImpactEvidence(
                old_subtasks=(
                    OldSubtaskObservation("a", 20, "OPEN", ("status:queued",)),
                ),
                old_id_to_issue_number=(("a", 10),),
                prs=(
                    PrObservation(
                        pr_number=99,
                        state="merged",
                        linked_issue_numbers=(20,),
                        complete=True,
                    ),
                ),
                claims=(),
            )
        ),
        old_plan=_plan(_task("a")),
    )
    assert report.applicable is False
    assert "contradictory_mapping:id:a" in report.blocking_reasons
    assert report.items[0].classification is ImpactClassification.NEEDS_REVIEW


def test_contract_matched_consumer_without_edge_propagates_to_its_dependents() -> None:
    # Regression for PR #2591 P2: writer a (contract c) changes;
    # consumer b also uses contract c with NO edge a->b;
    # task d depends on b -> both b and d must be revalidated.
    old_a = _task("a", shared_contract="c", writes_shared_contract=True)
    new_a = _task(
        "a",
        shared_contract="c",
        writes_shared_contract=True,
        description="contract v2",
    )
    b = _task("b", shared_contract="c")
    d = _task("d", depends_on=("b",))

    evidence = ImpactEvidence(
        old_subtasks=(
            OldSubtaskObservation("a", 1, "OPEN", ("status:queued",)),
            OldSubtaskObservation("b", 2, "CLOSED", ("status:done",)),
            OldSubtaskObservation("d", 3, "CLOSED", ("status:done",)),
        ),
        old_id_to_issue_number=(("a", 1), ("b", 2), ("d", 3)),
        prs=(),
        claims=(),
    )
    report = build_impact_report(
        _plan(new_a, b, d),
        _StubSnapshot(evidence),
        old_plan=_plan(old_a, b, d),
    )
    by_id = {item.new_id: item for item in report.items}
    assert by_id["b"].classification is ImpactClassification.KEEP
    assert "a" in by_id["b"].propagated_from_ids
    assert "tests/test_b.py" in by_id["b"].revalidate_targets
    assert by_id["d"].classification is ImpactClassification.KEEP
    assert "a" in by_id["d"].propagated_from_ids
    assert "tests/test_d.py" in by_id["d"].revalidate_targets


def test_missing_issue_observation_forces_needs_review_for_modify_and_retire() -> None:
    # Regression for PR #2591 Round 2 P2: id_to_issue has mapping, prs=(), claims=(),
    # but old_subtasks omits the Issue observation.
    evidence = ImpactEvidence(
        old_subtasks=(),
        old_id_to_issue_number=(("mod", 10), ("rem", 11)),
        prs=(),
        claims=(),
    )
    report = build_impact_report(
        _plan(_task("mod", description="changed")),
        _StubSnapshot(evidence),
        old_plan=_plan(_task("mod"), _task("rem")),
    )
    by_id = {item.old_id: item for item in report.items}
    assert report.applicable is False
    assert by_id["mod"].classification is ImpactClassification.NEEDS_REVIEW
    assert by_id["mod"].reason_code == "missing_observation_evidence"
    assert by_id["rem"].classification is ImpactClassification.NEEDS_REVIEW
    assert by_id["rem"].reason_code == "missing_observation_evidence"


def test_removed_task_checks_closed_pr_completeness_and_footprint() -> None:
    # Regression for PR #2591 Round 2 P2: closed, unmerged PR on removed task
    # must still undergo completeness and footprint checks.
    evidence = ImpactEvidence(
        old_subtasks=(
            OldSubtaskObservation("incomp", 40, "OPEN", ("status:queued",)),
            OldSubtaskObservation("drift", 41, "OPEN", ("status:queued",)),
        ),
        old_id_to_issue_number=(("incomp", 40), ("drift", 41)),
        prs=(
            PrObservation(
                pr_number=70,
                state="closed",
                linked_issue_numbers=(40,),
                changed_files=("src/incomp.py",),
                complete=False,
            ),
            PrObservation(
                pr_number=71,
                state="closed",
                linked_issue_numbers=(41,),
                changed_files=("src/drift.py", "src/extra.py"),
                complete=True,
            ),
        ),
        claims=(),
    )
    report = build_impact_report(
        _plan(),
        _StubSnapshot(evidence),
        old_plan=_plan(_task("incomp"), _task("drift")),
    )
    by_id = {item.old_id: item for item in report.items}
    assert report.applicable is False
    assert by_id["incomp"].classification is ImpactClassification.NEEDS_REVIEW
    assert by_id["incomp"].reason_code == "incomplete_pr_observation"
    assert by_id["drift"].classification is ImpactClassification.NEEDS_REVIEW
    assert by_id["drift"].reason_code == "pr_changed_files_outside_footprint"


def test_inferred_contract_writer_propagates_to_consumer() -> None:
    # Regression for PR #2591 Round 3 P2: writes_shared_contract omitted (False, explicit=False)
    # with footprint src/registry.py must still be treated as a contract writer via
    # orchestune.dag.contracts.is_contract_writer.
    old_writer = _task(
        "writer",
        footprint=("src/registry.py",),
        shared_contract="api",
        writes_shared_contract=False,
    )
    new_writer = _task(
        "writer",
        footprint=("src/registry.py",),
        shared_contract="api",
        writes_shared_contract=False,
        description="registry v2",
    )
    consumer = _task("consumer", depends_on=("writer",), shared_contract="api")
    evidence = ImpactEvidence(
        old_subtasks=(
            OldSubtaskObservation("writer", 1, "OPEN", ("status:queued",)),
            OldSubtaskObservation("consumer", 2, "CLOSED", ("status:done",)),
        ),
        old_id_to_issue_number=(("writer", 1), ("consumer", 2)),
        prs=(),
        claims=(),
    )
    report = build_impact_report(
        _plan(new_writer, consumer),
        _StubSnapshot(evidence),
        old_plan=_plan(old_writer, consumer),
    )
    by_id = {item.new_id: item for item in report.items}
    assert by_id["writer"].classification is ImpactClassification.MODIFY
    assert by_id["consumer"].classification is ImpactClassification.KEEP
    assert "writer" in by_id["consumer"].propagated_from_ids
    assert "tests/test_consumer.py" in by_id["consumer"].revalidate_targets


def test_effective_contract_writer_switch_is_detected_and_propagated() -> None:
    # Regression for PR #2591 Round 4 P2: writes_shared_contract stays False,
    # but writes_shared_contract_explicit flips True -> False so is_contract_writer
    # flips False -> True.
    old_task = SubTask(
        id="switch",
        description="registry",
        footprint=("src/registry.py",),
        symbols=(),
        depends_on=(),
        risk=False,
        risk_reasons=(),
        verification_plan=("tests/test_switch.py",),
        shared_contract="api",
        writes_shared_contract=False,
        writes_shared_contract_explicit=True,
    )
    new_task = SubTask(
        id="switch",
        description="registry",
        footprint=("src/registry.py",),
        symbols=(),
        depends_on=(),
        risk=False,
        risk_reasons=(),
        verification_plan=("tests/test_switch.py",),
        shared_contract="api",
        writes_shared_contract=False,
        writes_shared_contract_explicit=False,
    )
    consumer = _task("consumer", depends_on=("switch",), shared_contract="api")
    evidence = ImpactEvidence(
        old_subtasks=(
            OldSubtaskObservation("switch", 1, "OPEN", ("status:queued",)),
            OldSubtaskObservation("consumer", 2, "CLOSED", ("status:done",)),
        ),
        old_id_to_issue_number=(("switch", 1), ("consumer", 2)),
        prs=(),
        claims=(),
    )
    report = build_impact_report(
        _plan(new_task, consumer),
        _StubSnapshot(evidence),
        old_plan=_plan(old_task, consumer),
    )
    by_id = {item.new_id: item for item in report.items}
    assert by_id["switch"].classification is ImpactClassification.MODIFY
    assert "is_contract_writer" in by_id["switch"].reason_message
    assert by_id["consumer"].classification is ImpactClassification.KEEP
    assert "switch" in by_id["consumer"].propagated_from_ids
    assert "tests/test_consumer.py" in by_id["consumer"].revalidate_targets


def test_snapshot_conflicts_and_missing_evidence_block_report() -> None:
    @dataclass(frozen=True)
    class _ConflictSnapshot:
        impact_evidence: ImpactEvidence | None
        conflicts: tuple[str, ...] = ()

    evidence = ImpactEvidence(
        old_subtasks=(OldSubtaskObservation("a", 10, "OPEN", ("status:queued",)),),
        old_id_to_issue_number=(("a", 10),),
        prs=(),
        claims=(),
        observation_errors=("already_in_evidence",),
    )
    conflict_report = build_impact_report(
        _plan(),
        _ConflictSnapshot(
            impact_evidence=evidence,
            conflicts=(
                "already_in_evidence",
                "old Issue #10 declares subtask_id 'other', expected 'a'",
            ),
        ),
        old_plan=_plan(_task("a")),
    )
    assert conflict_report.applicable is False
    assert "observation_error:already_in_evidence" in conflict_report.blocking_reasons
    assert (
        "snapshot_conflict:already_in_evidence" not in conflict_report.blocking_reasons
    )
    assert (
        "snapshot_conflict:old Issue #10 declares subtask_id 'other', expected 'a'"
        in conflict_report.blocking_reasons
    )

    missing_ev_report = build_impact_report(
        _plan(_task("a")),
        _ConflictSnapshot(impact_evidence=None, conflicts=("detached_missing",)),
        old_plan=_plan(_task("a")),
    )
    assert missing_ev_report.applicable is False
    assert (
        "observation_error:missing_impact_evidence"
        in missing_ev_report.blocking_reasons
    )
    assert "snapshot_conflict:detached_missing" in missing_ev_report.blocking_reasons


def test_adopted_issue_identity_change_needs_review() -> None:
    # Regression for PR #2595 Round 2 P2: changing only the adopted
    # issue_number must not be treated as an unchanged keep.
    from dataclasses import replace

    old_task = replace(_task("a"), issue_number=10, issue_source="adopted")
    new_task = replace(_task("a"), issue_number=20, issue_source="adopted")
    evidence = ImpactEvidence(
        old_subtasks=(OldSubtaskObservation("a", 10, "OPEN", ("status:queued",)),),
        old_id_to_issue_number=(("a", 10),),
        prs=(),
        claims=(),
    )
    report = build_impact_report(
        _plan(new_task), _StubSnapshot(evidence), old_plan=_plan(old_task)
    )
    item = report.items[0]
    assert item.classification is ImpactClassification.NEEDS_REVIEW
    assert item.reason_code == "adopted_issue_identity_changed"
    assert item.old_issue_number == 10


def test_recorded_old_issue_number_requires_observation_evidence() -> None:
    # Regression for PR #2595 Round 2 P2: an old task with a recorded
    # issue_number but no mapping/observation must fail closed on
    # removal and modification instead of retiring/modifying blind.
    from dataclasses import replace

    old_task = replace(_task("a"), issue_number=10, issue_source="adopted")
    evidence = ImpactEvidence(
        old_subtasks=(), old_id_to_issue_number=(), prs=(), claims=()
    )

    removed = build_impact_report(
        _plan(), _StubSnapshot(evidence), old_plan=_plan(old_task)
    )
    assert removed.items[0].classification is ImpactClassification.NEEDS_REVIEW
    assert removed.items[0].reason_code == "missing_observation_evidence"
    assert removed.items[0].old_issue_number == 10

    modified = build_impact_report(
        _plan(_task("a", description="changed")),
        _StubSnapshot(evidence),
        old_plan=_plan(old_task),
    )
    assert modified.items[0].classification is ImpactClassification.NEEDS_REVIEW
    assert modified.items[0].reason_code == "missing_observation_evidence"
    assert modified.items[0].old_issue_number == 10


def test_priority_or_risk_only_change_is_modify_not_keep() -> None:
    # Regression for PR #2604 re-review P2: scheduling metadata changes
    # must not classify as keep while the manifest takes new values.
    from dataclasses import replace

    old = _task("a", acceptance_criteria=("works",))
    for new in (
        replace(old, priority="high"),
        replace(old, risk=True, risk_reasons=("touches auth",)),
    ):
        evidence = ImpactEvidence(
            old_subtasks=(OldSubtaskObservation("a", 10, "OPEN", ("status:queued",)),),
            old_id_to_issue_number=(("a", 10),),
            prs=(),
            claims=(),
        )
        report = build_impact_report(
            _plan(new), _StubSnapshot(evidence), old_plan=_plan(old)
        )
        assert report.items[0].classification is ImpactClassification.MODIFY


def test_propagation_attribution_separated_per_shared_contract() -> None:
    # Regression for PR #2604 final-review P2: consumers of one changed
    # contract must not list an unrelated contract's writer as source.
    old = (
        _task("writer-a", shared_contract="api-a", writes_shared_contract=True),
        _task("writer-b", shared_contract="api-b", writes_shared_contract=True),
        _task("consumer-a", shared_contract="api-a"),
        _task("consumer-b", shared_contract="api-b"),
    )
    new = (
        _task(
            "writer-a",
            description="changed a",
            shared_contract="api-a",
            writes_shared_contract=True,
        ),
        _task(
            "writer-b",
            description="changed b",
            shared_contract="api-b",
            writes_shared_contract=True,
        ),
        _task("consumer-a", shared_contract="api-a"),
        _task("consumer-b", shared_contract="api-b"),
    )
    ids = ("writer-a", "writer-b", "consumer-a", "consumer-b")
    evidence = ImpactEvidence(
        old_subtasks=tuple(
            OldSubtaskObservation(sid, 10 + i, "OPEN", ("status:queued",))
            for i, sid in enumerate(ids)
        ),
        old_id_to_issue_number=tuple((sid, 10 + i) for i, sid in enumerate(ids)),
        prs=(),
        claims=(),
    )
    report = build_impact_report(
        _plan(*new), _StubSnapshot(evidence), old_plan=_plan(*old)
    )
    by_id = {item.new_id: item for item in report.items}
    assert by_id["consumer-a"].propagated_from_ids == ("writer-a",)
    assert by_id["consumer-b"].propagated_from_ids == ("writer-b",)


@pytest.mark.parametrize(
    ("status_label", "expected_classification", "expected_reason_code"),
    [
        (
            "status:review-ready",
            ImpactClassification.NEEDS_REVIEW,
            "protected_work_would_be_modified",
        ),
        (
            "status:external-lock",
            ImpactClassification.NEEDS_REVIEW,
            "protected_work_would_be_modified",
        ),
        (
            "status:manual-merge-required",
            ImpactClassification.NEEDS_REVIEW,
            "protected_work_would_be_modified",
        ),
        (
            "status:in-progress",
            ImpactClassification.NEEDS_REVIEW,
            "protected_work_would_be_modified",
        ),
        (
            "status:done",
            ImpactClassification.NEEDS_REVIEW,
            "protected_work_would_be_modified",
        ),
        (
            "status:blocked-human-review",
            ImpactClassification.NEEDS_REVIEW,
            "protected_work_would_be_modified",
        ),
        (
            "status:queued",
            ImpactClassification.MODIFY,
            None,
        ),
    ],
)
def test_protected_status_label_on_modified_open_task(
    status_label: str,
    expected_classification: ImpactClassification,
    expected_reason_code: str | None,
) -> None:
    """Verify OPEN task with no PR/claim is protected solely by status label on modify."""
    old_task = _task("task-a", description="old desc")
    new_task = _task("task-a", description="new desc")
    evidence = ImpactEvidence(
        old_subtasks=(OldSubtaskObservation("task-a", 10, "OPEN", (status_label,)),),
        old_id_to_issue_number=(("task-a", 10),),
        prs=(),
        claims=(),
    )
    report = build_impact_report(
        _plan(new_task), _StubSnapshot(evidence), old_plan=_plan(old_task)
    )
    assert len(report.items) == 1
    item = report.items[0]
    assert item.classification is expected_classification
    if expected_reason_code is not None:
        assert item.reason_code == expected_reason_code
    else:
        assert item.reason_code != "protected_work_would_be_modified"


@pytest.mark.parametrize(
    ("status_label", "expected_classification", "expected_reason_code"),
    [
        (
            "status:review-ready",
            ImpactClassification.NEEDS_REVIEW,
            "protected_work_would_be_discarded",
        ),
        (
            "status:external-lock",
            ImpactClassification.NEEDS_REVIEW,
            "protected_work_would_be_discarded",
        ),
        (
            "status:manual-merge-required",
            ImpactClassification.NEEDS_REVIEW,
            "protected_work_would_be_discarded",
        ),
        (
            "status:in-progress",
            ImpactClassification.NEEDS_REVIEW,
            "protected_work_would_be_discarded",
        ),
        (
            "status:done",
            ImpactClassification.NEEDS_REVIEW,
            "protected_work_would_be_discarded",
        ),
        (
            "status:blocked-human-review",
            ImpactClassification.NEEDS_REVIEW,
            "protected_work_would_be_discarded",
        ),
        (
            "status:queued",
            ImpactClassification.RETIRE_CANDIDATE,
            None,
        ),
    ],
)
def test_protected_status_label_on_removed_open_task(
    status_label: str,
    expected_classification: ImpactClassification,
    expected_reason_code: str | None,
) -> None:
    """Verify OPEN task with no PR/claim is protected solely by status label on removal."""
    old_task = _task("task-a", description="old desc")
    evidence = ImpactEvidence(
        old_subtasks=(OldSubtaskObservation("task-a", 10, "OPEN", (status_label,)),),
        old_id_to_issue_number=(("task-a", 10),),
        prs=(),
        claims=(),
    )
    report = build_impact_report(
        _plan(), _StubSnapshot(evidence), old_plan=_plan(old_task)
    )
    assert len(report.items) == 1
    item = report.items[0]
    assert item.classification is expected_classification
    if expected_reason_code is not None:
        assert item.reason_code == expected_reason_code
    else:
        assert item.reason_code != "protected_work_would_be_discarded"
