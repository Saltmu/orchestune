"""Tests for C3 (#2616 / EPIC #2542): cross-EPIC dynamic conflict graph & propagation."""

from __future__ import annotations

import random
import subprocess
from pathlib import Path

import pytest

from orchestune.integrator.read_context import load_cross_epic_conflict_inputs
from orchestune.integrator.read_gate import evaluate_cross_epic_conflict_graph
from orchestune.read_dependencies.contracts import ReadCoverage
from orchestune.read_dependencies.cross_epic_contracts import (
    CompletenessCheckResult,
    CompletenessStatus,
    ConfirmedHistoryEntry,
    CrossEpicIndexV2,
    CrossEpicTarget,
    EvidenceRecordId,
    EvidenceRecordKind,
    ImplementationEvidenceV2,
    IncompleteReason,
    IndexEntryV2,
    LegacyCompatibilityStatus,
    MergeResultEvidenceV2,
    ParentIntegrationEvidenceV2,
    WriteEntry,
    WriteSet,
    compute_expected_set_digest,
    evidence_record_ref,
    seal_cross_epic_record,
    seal_history_entry,
    seal_index,
)
from orchestune.read_dependencies.cross_epic_storage import (
    AtomicRefUpdate,
    append_confirmed_history,
    prepare_index_write,
    publish_atomic_ref_updates,
    write_immutable_evidence_ref,
)
from orchestune.read_dependencies.detection import (
    ConflictRelationKind,
    ConflictTaskNode,
    ScopeCertainty,
    SharedContractScope,
    build_cross_epic_conflict_graph,
    is_conflict_graph_stale,
    recompute_affected_subgraph,
)
from orchestune.read_dependencies.validation import (
    validate_cross_epic_completeness_input,
    validate_reader_evidence_identity,
)
from orchestune.replan.impact_models import propagate_impact_paths

_SHA_BASE = "1" * 40
_SHA_A = "a" * 40
_SHA_B = "b" * 40
_SHA_C = "c" * 40
_SHA_MAIN = "d" * 40
_DIGEST_1 = "2" * 64
_DIGEST_2 = "3" * 64
_DIGEST_3 = "4" * 64
_DIGEST_SET = "5" * 64
_OID_OLD = "6" * 40
_OID_NEW = "7" * 40

_TARGET = CrossEpicTarget(repository="Saltmu/orchestune", target_ref="refs/heads/main")


def _write(
    new_path: str | None,
    *,
    old_path: str | None = None,
    change_kind: str = "M",
) -> WriteEntry:
    return WriteEntry(
        old_path=old_path if old_path is not None else new_path,
        new_path=new_path,
        change_kind=change_kind,
        old_oid=None if change_kind == "A" else _OID_OLD,
        new_oid=None if change_kind == "D" else _OID_NEW,
        old_mode=None if change_kind == "A" else "100644",
        new_mode=None if change_kind == "D" else "100644",
    )


def _node(  # noqa: PLR0913
    *,
    parent: int,
    issue: int,
    subtask_id: str,
    claim_id: str = "claim-1",
    attempt_id: str = "att-1",
    gen: int = 1,
    reads: tuple[str, ...] | None = (),
    coverage: ReadCoverage = ReadCoverage.COMPLETE,
    writes: tuple[WriteEntry, ...] | None = (),
    shared_contracts: tuple[str, ...] = (),
    scope: SharedContractScope = SharedContractScope.PARENT,
    contract_writer: bool = False,
    digest: str = _DIGEST_1,
    head_sha: str = _SHA_A,
    is_integrated: bool = False,
    is_closed: bool = False,
    is_merged_to_main: bool = False,
) -> ConflictTaskNode:
    return ConflictTaskNode(
        target=_TARGET,
        parent_issue_number=parent,
        issue_number=issue,
        subtask_id=subtask_id,
        claim_id=claim_id,
        attempt_id=attempt_id,
        implementation_generation=gen,
        input_base_sha=_SHA_BASE,
        head_sha=head_sha,
        declared_reads=reads,
        read_coverage=coverage,
        write_set=WriteSet(entries=writes),
        shared_contracts=shared_contracts,
        shared_contract_scope=scope,
        contract_writer=contract_writer,
        evidence_digest=digest,
        is_integrated=is_integrated,
        is_closed=is_closed,
        is_merged_to_main=is_merged_to_main,
    )


def _complete(
    *,
    generation: int = 1,
    expected_set_digest: str = _DIGEST_SET,
) -> CompletenessCheckResult:
    return CompletenessCheckResult(
        status=CompletenessStatus.COMPLETE,
        reasons=(),
        detail="ok",
        publication_generation=generation,
        expected_set_digest=expected_set_digest,
        verified_records=(),
        allow_downstream_comparison=True,
        blocks_subsequent_merge=False,
    )


def _incomplete(
    *reasons: IncompleteReason,
    generation: int | None = 1,
    expected_set_digest: str | None = _DIGEST_SET,
) -> CompletenessCheckResult:
    return CompletenessCheckResult(
        status=CompletenessStatus.EVIDENCE_INCOMPLETE,
        reasons=reasons,
        detail="incomplete",
        publication_generation=generation,
        expected_set_digest=expected_set_digest,
        verified_records=(),
        allow_downstream_comparison=False,
        blocks_subsequent_merge=True,
    )


def test_bidirectional_wr_and_rw_edges_detected() -> None:
    writer = _node(
        parent=10,
        issue=101,
        subtask_id="t1",
        writes=(_write("a.py"),),
        digest=_DIGEST_1,
    )
    reader = _node(
        parent=20,
        issue=201,
        subtask_id="t1",
        reads=("a.py",),
        digest=_DIGEST_2,
        head_sha=_SHA_B,
    )
    independent = _node(
        parent=30,
        issue=301,
        subtask_id="t1",
        reads=("z.py",),
        digest=_DIGEST_3,
        head_sha=_SHA_C,
    )

    graph = build_cross_epic_conflict_graph(
        target=_TARGET,
        comparison_main_sha=_SHA_MAIN,
        nodes=(writer, reader, independent),
        completeness=_complete(),
    )

    assert graph.completeness_status is CompletenessStatus.COMPLETE
    assert graph.scope_certainty is ScopeCertainty.CONFIRMED
    wr_edges = [e for e in graph.edges if e.edge_kind is ConflictRelationKind.WR]
    rw_edges = [e for e in graph.edges if e.edge_kind is ConflictRelationKind.RW]
    assert len(wr_edges) == 1
    assert len(rw_edges) == 1
    assert wr_edges[0].source_node_key == writer.node_key
    assert wr_edges[0].target_node_key == reader.node_key
    assert wr_edges[0].resource == "a.py"
    assert rw_edges[0].source_node_key == reader.node_key
    assert rw_edges[0].target_node_key == writer.node_key
    assert independent.node_key in graph.independent_node_keys
    assert writer.node_key not in graph.independent_node_keys
    assert reader.node_key not in graph.independent_node_keys


def test_mutual_wr_and_rr_only_distinguished() -> None:
    a = _node(
        parent=10,
        issue=101,
        subtask_id="a",
        reads=("b.py", "shared.py"),
        writes=(_write("a.py"),),
        digest=_DIGEST_1,
    )
    b = _node(
        parent=20,
        issue=201,
        subtask_id="b",
        reads=("a.py", "shared.py"),
        writes=(_write("b.py"),),
        digest=_DIGEST_2,
        head_sha=_SHA_B,
    )
    graph = build_cross_epic_conflict_graph(
        target=_TARGET,
        comparison_main_sha=_SHA_MAIN,
        nodes=(a, b),
        completeness=_complete(),
    )
    kinds = {e.edge_kind for e in graph.edges}
    assert ConflictRelationKind.MUTUAL_WR in kinds
    assert ConflictRelationKind.RR in kinds
    # R/R alone does not create impact.
    c = _node(
        parent=30,
        issue=301,
        subtask_id="c",
        reads=("shared.py",),
        writes=(),
        digest=_DIGEST_3,
        head_sha=_SHA_C,
    )
    rr_graph = build_cross_epic_conflict_graph(
        target=_TARGET,
        comparison_main_sha=_SHA_MAIN,
        nodes=(a, c),
        completeness=_complete(),
    )
    assert all(e.edge_kind is ConflictRelationKind.RR for e in rr_graph.edges)
    assert set(rr_graph.independent_node_keys) == {a.node_key, c.node_key}


def test_undeclared_ww_conflict_and_rename_old_new_paths() -> None:
    a = _node(
        parent=10,
        issue=101,
        subtask_id="a",
        reads=(),
        writes=(_write("new.py", old_path="old.py", change_kind="R100"),),
        digest=_DIGEST_1,
    )
    b = _node(
        parent=20,
        issue=201,
        subtask_id="b",
        reads=(),
        writes=(_write("new.py"),),
        digest=_DIGEST_2,
        head_sha=_SHA_B,
    )
    old_reader = _node(
        parent=30,
        issue=301,
        subtask_id="r",
        reads=("old.py",),
        writes=(),
        digest=_DIGEST_3,
        head_sha=_SHA_C,
        is_integrated=True,
        is_closed=True,
        is_merged_to_main=True,
    )
    graph = build_cross_epic_conflict_graph(
        target=_TARGET,
        comparison_main_sha=_SHA_MAIN,
        nodes=(a, b, old_reader),
        completeness=_complete(),
    )
    ww_resources = {
        e.resource for e in graph.edges if e.edge_kind is ConflictRelationKind.WW
    }
    wr_resources = {
        e.resource for e in graph.edges if e.edge_kind is ConflictRelationKind.WR
    }
    assert ww_resources == {"new.py"}
    assert "old.py" in wr_resources
    assert old_reader.node_key in graph.direct_impact_node_keys


def test_same_subtask_id_across_parents_never_conflated() -> None:
    p1 = _node(
        parent=10,
        issue=101,
        subtask_id="task-1",
        writes=(_write("f.py"),),
        shared_contracts=("api-v1",),
        scope=SharedContractScope.PARENT,
        contract_writer=True,
        digest=_DIGEST_1,
    )
    p2 = _node(
        parent=20,
        issue=201,
        subtask_id="task-1",
        reads=("g.py",),
        shared_contracts=("api-v1",),
        scope=SharedContractScope.PARENT,
        contract_writer=False,
        digest=_DIGEST_2,
        head_sha=_SHA_B,
    )
    assert p1.node_key != p2.node_key
    graph = build_cross_epic_conflict_graph(
        target=_TARGET,
        comparison_main_sha=_SHA_MAIN,
        nodes=(p1, p2),
        completeness=_complete(),
    )
    # Parent-scoped contracts with the same name do NOT propagate across parents.
    assert graph.edges == ()
    assert set(graph.independent_node_keys) == {p1.node_key, p2.node_key}


def test_repository_scoped_contract_multihop_dag_and_cycle_safe() -> None:
    a1 = _node(
        parent=10,
        issue=101,
        subtask_id="a1",
        writes=(_write("contract.py"),),
        shared_contracts=("repo-api",),
        scope=SharedContractScope.REPOSITORY,
        contract_writer=True,
        digest=_DIGEST_1,
    )
    a2 = _node(
        parent=10,
        issue=102,
        subtask_id="a2",
        reads=("other.py",),
        digest=_DIGEST_2,
    )
    b1 = _node(
        parent=20,
        issue=201,
        subtask_id="b1",
        shared_contracts=("repo-api",),
        scope=SharedContractScope.REPOSITORY,
        contract_writer=False,
        digest=_DIGEST_2,
        head_sha=_SHA_B,
    )
    b2 = _node(
        parent=20,
        issue=202,
        subtask_id="b2",
        digest=_DIGEST_3,
        head_sha=_SHA_B,
    )
    c1 = _node(
        parent=30,
        issue=301,
        subtask_id="c1",
        reads=("unrelated.py",),
        digest=_DIGEST_3,
        head_sha=_SHA_C,
    )
    dag = [
        (a1.node_key, a2.node_key),
        (b1.node_key, b2.node_key),
        (b2.node_key, b1.node_key),
    ]
    dag_before = list(dag)

    graph = build_cross_epic_conflict_graph(
        target=_TARGET,
        comparison_main_sha=_SHA_MAIN,
        nodes=(a1, a2, b1, b2, c1),
        completeness=_complete(),
        plan_dag_edges=dag,
    )

    assert dag == dag_before  # plan DAG is never mutated
    assert b1.node_key in graph.indirect_impact_node_keys
    assert b2.node_key in graph.indirect_impact_node_keys
    assert a2.node_key in graph.indirect_impact_node_keys
    assert graph.independent_node_keys == (c1.node_key,)


@pytest.mark.parametrize(
    "reason",
    [
        IncompleteReason.MISSING_RECORD,
        IncompleteReason.INDEX_EMPTY_UNEXPECTED,
        IncompleteReason.INDEX_STALE_GENERATION,
        IncompleteReason.MISSING_HISTORY,
        IncompleteReason.HISTORY_REWIND,
    ],
)
def test_global_incomplete_evidence_fails_closed_no_independence_claimed(
    reason: IncompleteReason,
) -> None:
    a = _node(parent=10, issue=101, subtask_id="a", digest=_DIGEST_1)
    c = _node(parent=30, issue=301, subtask_id="c", digest=_DIGEST_3, head_sha=_SHA_C)
    graph = build_cross_epic_conflict_graph(
        target=_TARGET,
        comparison_main_sha=_SHA_MAIN,
        nodes=(a, c),
        completeness=_incomplete(reason),
    )
    assert graph.completeness_status is CompletenessStatus.EVIDENCE_INCOMPLETE
    assert graph.scope_certainty is ScopeCertainty.UNBOUNDED_UNKNOWN
    assert graph.independent_node_keys == ()
    assert reason in graph.incomplete_reasons


def test_bounded_partial_coverage_excludes_unknown_node_keeps_independent_c() -> None:
    a_partial = _node(
        parent=10,
        issue=101,
        subtask_id="a",
        reads=None,
        coverage=ReadCoverage.PARTIAL,
        digest=_DIGEST_1,
    )
    c_clean = _node(
        parent=30,
        issue=301,
        subtask_id="c",
        reads=(),
        writes=(),
        coverage=ReadCoverage.COMPLETE,
        digest=_DIGEST_3,
        head_sha=_SHA_C,
    )
    graph = build_cross_epic_conflict_graph(
        target=_TARGET,
        comparison_main_sha=_SHA_MAIN,
        nodes=(a_partial, c_clean),
        completeness=_complete(),
    )
    assert graph.completeness_status is CompletenessStatus.EVIDENCE_INCOMPLETE
    assert graph.scope_certainty is ScopeCertainty.BOUNDED_UNKNOWN
    assert a_partial.node_key not in graph.independent_node_keys
    assert c_clean.node_key in graph.independent_node_keys
    assert any(e.edge_kind is ConflictRelationKind.UNKNOWN for e in graph.edges)


def test_order_independence_digest_invariant() -> None:
    nodes = [
        _node(
            parent=10,
            issue=101,
            subtask_id="a1",
            writes=(_write("x.py"),),
            digest=_DIGEST_1,
        ),
        _node(
            parent=20,
            issue=201,
            subtask_id="b1",
            reads=("x.py",),
            writes=(_write("y.py"),),
            digest=_DIGEST_2,
            head_sha=_SHA_B,
        ),
        _node(
            parent=30,
            issue=301,
            subtask_id="c1",
            reads=("y.py",),
            digest=_DIGEST_3,
            head_sha=_SHA_C,
        ),
    ]
    baseline = build_cross_epic_conflict_graph(
        target=_TARGET,
        comparison_main_sha=_SHA_MAIN,
        nodes=nodes,
        completeness=_complete(),
    )
    rng = random.Random(42)
    for _ in range(5):
        shuffled = list(nodes)
        rng.shuffle(shuffled)
        candidate = build_cross_epic_conflict_graph(
            target=_TARGET,
            comparison_main_sha=_SHA_MAIN,
            nodes=shuffled,
            completeness=_complete(),
        )
        assert candidate.graph_digest == baseline.graph_digest
        assert candidate.edges == baseline.edges
        assert candidate.impacts == baseline.impacts


def test_staleness_and_reverse_index_recompute() -> None:
    a = _node(
        parent=10, issue=101, subtask_id="a", writes=(_write("x.py"),), digest=_DIGEST_1
    )
    b = _node(
        parent=20,
        issue=201,
        subtask_id="b",
        reads=("x.py",),
        digest=_DIGEST_2,
        head_sha=_SHA_B,
    )
    graph = build_cross_epic_conflict_graph(
        target=_TARGET,
        comparison_main_sha=_SHA_MAIN,
        nodes=(a, b),
        completeness=_complete(generation=2, expected_set_digest=_DIGEST_SET),
    )
    assert not is_conflict_graph_stale(
        graph,
        current_publication_generation=2,
        current_expected_set_digest=_DIGEST_SET,
        current_main_sha=_SHA_MAIN,
    )
    assert is_conflict_graph_stale(
        graph,
        current_publication_generation=3,
        current_expected_set_digest=_DIGEST_SET,
        current_main_sha=_SHA_MAIN,
    )
    assert is_conflict_graph_stale(
        graph,
        current_publication_generation=2,
        current_expected_set_digest=_DIGEST_1,
        current_main_sha=_SHA_MAIN,
    )
    assert is_conflict_graph_stale(
        graph,
        current_publication_generation=2,
        current_expected_set_digest=_DIGEST_SET,
        current_main_sha=_SHA_A,
    )
    updated_b = _node(
        parent=20,
        issue=201,
        subtask_id="b",
        reads=("z.py",),
        digest=_DIGEST_2,
        head_sha=_SHA_B,
    )
    recomputed = recompute_affected_subgraph(
        graph,
        changed_resources=("x.py",),
        target=_TARGET,
        comparison_main_sha=_SHA_MAIN,
        nodes=(a, updated_b),
        completeness=_complete(generation=2, expected_set_digest=_DIGEST_SET),
    )
    assert recomputed.edges == ()


def test_shared_propagate_impact_paths_deterministic_and_cycle_safe() -> None:
    paths = propagate_impact_paths(
        ["s"],
        dag_edges=[("s", "m"), ("m", "t"), ("t", "m")],
        seed_contracts={"s": ["c1"]},
        contract_consumers_by_contract={"c1": ["k"]},
        runtime_conflict_edges=[("k", "r"), ("r", "s")],
    )
    assert paths["m"] == (("s", "m"),)
    assert paths["t"] == (("s", "m", "t"),)
    assert paths["k"] == (("s", "k"),)
    assert paths["r"] == (("s", "k", "r"),)
    assert "s" not in paths


def test_validate_cross_epic_completeness_rejects_wrong_target_and_none() -> None:
    res = validate_cross_epic_completeness_input(
        None,  # type: ignore[arg-type]
        expected_target=_TARGET,
        expected_main_sha=_SHA_MAIN,
    )
    assert not res.complete
    assert res.unknown_scopes == ("repository",)

    other_target = CrossEpicTarget(
        repository="Saltmu/other", target_ref="refs/heads/main"
    )
    rec = seal_cross_epic_record(
        ImplementationEvidenceV2(
            record_id=EvidenceRecordId(
                target=other_target,
                parent_issue_number=10,
                issue_number=101,
                subtask_id="t1",
                claim_id="c1",
                attempt_id="a1",
                kind=EvidenceRecordKind.IMPLEMENTATION,
                generation=1,
            ),
            parent_branch="parent/issue-10",
            parent_target_sha=_SHA_BASE,
            input_base_sha=_SHA_BASE,
            snapshot_commits=(),
            head_sha=_SHA_A,
            declared_footprint=("a.py",),
            approved_footprint=None,
            declared_reads=(),
            shared_contracts=(),
            read_evidence_digest=None,
            read_coverage=ReadCoverage.COMPLETE,
            write_set=WriteSet(entries=()),
            implementation_generation=1,
            fix_lineage="lin-1",
        )
    )
    assert IncompleteReason.IDENTITY_MISMATCH in validate_reader_evidence_identity(
        rec, expected_target=_TARGET
    )
    tampered = ImplementationEvidenceV2(
        record_id=rec.record_id,
        parent_branch=rec.parent_branch,
        parent_target_sha=rec.parent_target_sha,
        input_base_sha=rec.input_base_sha,
        snapshot_commits=(),
        head_sha=rec.head_sha,
        declared_footprint=rec.declared_footprint,
        approved_footprint=None,
        declared_reads=None,
        shared_contracts=(),
        read_evidence_digest=None,
        read_coverage=ReadCoverage.COMPLETE,
        write_set=WriteSet(entries=()),
        implementation_generation=1,
        fix_lineage="lin-1",
        legacy_compatibility=LegacyCompatibilityStatus.LEGACY_V1_MISSING_FIELDS,
    )
    assert IncompleteReason.DIGEST_MISMATCH in validate_reader_evidence_identity(
        tampered, expected_target=other_target
    )


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()


def test_end_to_end_load_from_c1_storage_and_evaluate_gate(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "shared.py").write_text("v = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")

    (repo / "shared.py").write_text("v = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "writer")
    head_a = _git(repo, "rev-parse", "HEAD")

    rec_a = seal_cross_epic_record(
        ImplementationEvidenceV2(
            record_id=EvidenceRecordId(
                target=_TARGET,
                parent_issue_number=10,
                issue_number=101,
                subtask_id="t1",
                claim_id="claim-a",
                attempt_id="att-a",
                kind=EvidenceRecordKind.IMPLEMENTATION,
                generation=1,
            ),
            parent_branch="parent/issue-10",
            parent_target_sha=base_sha,
            input_base_sha=base_sha,
            snapshot_commits=(),
            head_sha=head_a,
            declared_footprint=("shared.py",),
            approved_footprint=None,
            declared_reads=(),
            shared_contracts=(),
            read_evidence_digest=None,
            read_coverage=ReadCoverage.COMPLETE,
            write_set=WriteSet(entries=(_write("shared.py"),)),
            implementation_generation=1,
            fix_lineage="lin-a",
        )
    )
    rec_b = seal_cross_epic_record(
        ImplementationEvidenceV2(
            record_id=EvidenceRecordId(
                target=_TARGET,
                parent_issue_number=20,
                issue_number=201,
                subtask_id="t1",
                claim_id="claim-b",
                attempt_id="att-b",
                kind=EvidenceRecordKind.IMPLEMENTATION,
                generation=1,
            ),
            parent_branch="parent/issue-20",
            parent_target_sha=base_sha,
            input_base_sha=base_sha,
            snapshot_commits=(),
            head_sha=base_sha,
            declared_footprint=("consumer.py",),
            approved_footprint=None,
            declared_reads=("shared.py",),
            shared_contracts=(),
            read_evidence_digest=None,
            read_coverage=ReadCoverage.COMPLETE,
            write_set=WriteSet(entries=()),
            implementation_generation=1,
            fix_lineage="lin-b",
        )
    )
    pi_b = seal_cross_epic_record(
        ParentIntegrationEvidenceV2(
            record_id=EvidenceRecordId(
                target=_TARGET,
                parent_issue_number=20,
                issue_number=201,
                subtask_id="t1",
                claim_id="claim-b",
                attempt_id="att-b",
                kind=EvidenceRecordKind.PARENT_INTEGRATION,
                generation=1,
            ),
            pre_integration_parent_sha=base_sha,
            candidate_head_sha=base_sha,
            integration_fix_sha=None,
            child_record_digests=(rec_b.digest or "",),
        )
    )
    mr_b = seal_cross_epic_record(
        MergeResultEvidenceV2(
            record_id=EvidenceRecordId(
                target=_TARGET,
                parent_issue_number=20,
                issue_number=201,
                subtask_id="t1",
                claim_id="claim-b",
                attempt_id="att-b",
                kind=EvidenceRecordKind.MERGE_RESULT,
                generation=1,
            ),
            operation_id="op-b-1",
            candidate_head_sha=base_sha,
            merged_sha=head_a,
            reconciliation_status="matched",
            retained_reader_digests=(rec_b.digest or "",),
        )
    )
    for rec in (rec_a, rec_b, pi_b, mr_b):
        write_immutable_evidence_ref(rec, cwd=repo)

    all_recs = (rec_a, rec_b, pi_b, mr_b)
    keys = tuple(r.record_id.key for r in all_recs)
    exp_digest = compute_expected_set_digest(keys)
    hist = seal_history_entry(
        ConfirmedHistoryEntry(
            sequence=1,
            publication_generation=1,
            event_kind="parent_integration",
            target=_TARGET,
            parent_issue_number=10,
            parent_sha=head_a,
            main_sha=head_a,
            expected_record_keys=keys,
            expected_set_digest=exp_digest,
            record_digest=rec_a.digest,
            previous_history_digest=None,
        )
    )
    append_confirmed_history(hist, expected_head_oid=None, cwd=repo)
    idx = seal_index(
        CrossEpicIndexV2(
            target=_TARGET,
            publication_generation=1,
            main_sha=head_a,
            parent_shas=((10, head_a), (20, base_sha)),
            expected_set_digest=exp_digest,
            history_digest=hist.digest or "",
            entries=tuple(
                IndexEntryV2(
                    record_id=r.record_id,
                    record_digest=r.digest or "",
                    ref_name=evidence_record_ref(r.record_id),
                )
                for r in all_recs
            ),
        )
    )
    prepared = prepare_index_write(idx, expected_oid=None, cwd=repo)
    publish_atomic_ref_updates(
        [
            AtomicRefUpdate(
                ref=prepared.ref,
                new_oid=prepared.new_commit_oid,
                expected_oid=prepared.expected_oid,
            )
        ],
        cwd=repo,
    )

    completeness, nodes = load_cross_epic_conflict_inputs(
        _TARGET,
        cwd=repo,
        expected_main_sha=head_a,
        known_min_generation=1,
        expected_parent_shas={10: head_a, 20: base_sha},
    )
    assert completeness.status is CompletenessStatus.COMPLETE
    assert len(nodes) == 2
    b_node = next(n for n in nodes if n.parent_issue_number == 20)
    assert b_node.is_integrated is True
    assert b_node.is_merged_to_main is True

    graph = evaluate_cross_epic_conflict_graph(
        _TARGET,
        cwd=repo,
        expected_main_sha=head_a,
        known_min_generation=1,
        expected_parent_shas={10: head_a, 20: base_sha},
    )
    assert any(
        e.edge_kind is ConflictRelationKind.WR and e.resource == "shared.py"
        for e in graph.edges
    )
