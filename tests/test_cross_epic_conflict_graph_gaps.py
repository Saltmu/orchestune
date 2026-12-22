"""Regression tests for C3 (#2616): unbounded gaps & contract metadata restoration."""

from __future__ import annotations

from pathlib import Path

from orchestune.integrator.read_gate import evaluate_cross_epic_conflict_graph
from orchestune.read_dependencies.contracts import ReadCoverage
from orchestune.read_dependencies.cross_epic_contracts import (
    CompletenessStatus,
    ConfirmedHistoryEntry,
    CrossEpicIndexV2,
    EvidenceRecordId,
    EvidenceRecordKind,
    ImplementationEvidenceV2,
    IndexEntryV2,
    LegacyCompatibilityStatus,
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
)
from tests.test_cross_epic_conflict_graph import (
    _DIGEST_1,
    _DIGEST_2,
    _SHA_A,
    _SHA_B,
    _SHA_BASE,
    _SHA_MAIN,
    _TARGET,
    _complete,
    _git,
    _node,
    _write,
)


def test_unavailable_write_set_is_unbounded_unknown() -> None:
    missing_writes = _node(
        parent=10,
        issue=101,
        subtask_id="w-missing",
        reads=(),
        coverage=ReadCoverage.COMPLETE,
        writes=None,
        digest=_DIGEST_1,
    )
    clean_reader = _node(
        parent=20,
        issue=201,
        subtask_id="reader",
        reads=("any.py",),
        coverage=ReadCoverage.COMPLETE,
        writes=(),
        digest=_DIGEST_2,
        head_sha=_SHA_B,
    )
    graph = build_cross_epic_conflict_graph(
        target=_TARGET,
        comparison_main_sha=_SHA_MAIN,
        nodes=(missing_writes, clean_reader),
        completeness=_complete(),
    )
    assert graph.completeness_status is CompletenessStatus.EVIDENCE_INCOMPLETE
    assert graph.scope_certainty is ScopeCertainty.UNBOUNDED_UNKNOWN
    assert graph.independent_node_keys == ()
    assert "repository" in graph.unknown_scopes
    assert any(
        e.edge_kind is ConflictRelationKind.UNKNOWN
        and e.unknown_reason == "write_set_unavailable"
        and e.unknown_scope == "repository"
        for e in graph.edges
    )


def test_unavailable_read_coverage_is_unbounded_unknown() -> None:
    unavail = _node(
        parent=10,
        issue=101,
        subtask_id="r-unavail",
        reads=(),
        coverage=ReadCoverage.UNAVAILABLE,
        writes=(),
        digest=_DIGEST_1,
    )
    clean = _node(
        parent=20,
        issue=201,
        subtask_id="clean",
        reads=(),
        coverage=ReadCoverage.COMPLETE,
        writes=(),
        digest=_DIGEST_2,
        head_sha=_SHA_B,
    )
    graph = build_cross_epic_conflict_graph(
        target=_TARGET,
        comparison_main_sha=_SHA_MAIN,
        nodes=(unavail, clean),
        completeness=_complete(),
    )
    assert graph.completeness_status is CompletenessStatus.EVIDENCE_INCOMPLETE
    assert graph.scope_certainty is ScopeCertainty.UNBOUNDED_UNKNOWN
    assert graph.independent_node_keys == ()
    assert any(
        e.edge_kind is ConflictRelationKind.UNKNOWN
        and e.unknown_reason == "read_coverage_unavailable"
        for e in graph.edges
    )


def test_complete_coverage_with_none_declared_reads_is_unbounded_unknown() -> None:
    inconsistent = _node(
        parent=10,
        issue=101,
        subtask_id="bad-reads",
        reads=None,
        coverage=ReadCoverage.COMPLETE,
        writes=(),
        digest=_DIGEST_1,
    )
    clean = _node(
        parent=20,
        issue=201,
        subtask_id="clean",
        reads=("z.py",),
        coverage=ReadCoverage.COMPLETE,
        writes=(),
        digest=_DIGEST_2,
        head_sha=_SHA_B,
    )
    graph = build_cross_epic_conflict_graph(
        target=_TARGET,
        comparison_main_sha=_SHA_MAIN,
        nodes=(inconsistent, clean),
        completeness=_complete(),
    )
    assert graph.scope_certainty is ScopeCertainty.UNBOUNDED_UNKNOWN
    assert graph.independent_node_keys == ()
    assert any(
        e.edge_kind is ConflictRelationKind.UNKNOWN
        and e.unknown_reason == "declared_reads_unavailable"
        for e in graph.edges
    )


def test_partial_read_coverage_with_other_writer_is_unbounded_unknown() -> None:
    partial_reader = _node(
        parent=10,
        issue=101,
        subtask_id="partial",
        reads=None,
        coverage=ReadCoverage.PARTIAL,
        writes=(),
        digest=_DIGEST_1,
    )
    writer = _node(
        parent=20,
        issue=201,
        subtask_id="writer",
        reads=(),
        coverage=ReadCoverage.COMPLETE,
        writes=(_write("a.py"),),
        digest=_DIGEST_2,
        head_sha=_SHA_B,
    )
    graph = build_cross_epic_conflict_graph(
        target=_TARGET,
        comparison_main_sha=_SHA_MAIN,
        nodes=(partial_reader, writer),
        completeness=_complete(),
    )
    assert graph.scope_certainty is ScopeCertainty.UNBOUNDED_UNKNOWN
    assert graph.independent_node_keys == ()


def test_legacy_missing_fields_node_is_unbounded_unknown() -> None:
    legacy = ConflictTaskNode(
        target=_TARGET,
        parent_issue_number=10,
        issue_number=101,
        subtask_id="legacy",
        claim_id="claim-1",
        attempt_id="att-1",
        implementation_generation=1,
        input_base_sha=_SHA_BASE,
        head_sha=_SHA_A,
        declared_reads=(),
        read_coverage=ReadCoverage.COMPLETE,
        write_set=WriteSet(entries=()),
        evidence_digest=_DIGEST_1,
        legacy_compatibility=LegacyCompatibilityStatus.LEGACY_V1_MISSING_FIELDS,
        missing_fields=("declared_reads",),
    )
    clean = _node(
        parent=20,
        issue=201,
        subtask_id="clean",
        digest=_DIGEST_2,
        head_sha=_SHA_B,
    )
    graph = build_cross_epic_conflict_graph(
        target=_TARGET,
        comparison_main_sha=_SHA_MAIN,
        nodes=(legacy, clean),
        completeness=_complete(),
    )
    assert graph.scope_certainty is ScopeCertainty.UNBOUNDED_UNKNOWN
    assert graph.independent_node_keys == ()


def _publish_contract_fixture(tmp_path: Path) -> tuple[Path, str, str, str, str]:
    repo = tmp_path / "repo_contracts"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "api.py").write_text("v = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")

    (repo / "api.py").write_text("v = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "writer")
    head_a = _git(repo, "rev-parse", "HEAD")

    rec_writer = seal_cross_epic_record(
        ImplementationEvidenceV2(
            record_id=EvidenceRecordId(
                target=_TARGET,
                parent_issue_number=10,
                issue_number=101,
                subtask_id="w1",
                claim_id="claim-w",
                attempt_id="att-w",
                kind=EvidenceRecordKind.IMPLEMENTATION,
                generation=1,
            ),
            parent_branch="parent/issue-10",
            parent_target_sha=base_sha,
            input_base_sha=base_sha,
            snapshot_commits=(),
            head_sha=head_a,
            declared_footprint=("api.py",),
            approved_footprint=None,
            declared_reads=(),
            shared_contracts=("repo-api",),
            read_evidence_digest=None,
            read_coverage=ReadCoverage.COMPLETE,
            write_set=WriteSet(entries=(_write("api.py"),)),
            implementation_generation=1,
            fix_lineage="lin-w",
        )
    )
    rec_consumer = seal_cross_epic_record(
        ImplementationEvidenceV2(
            record_id=EvidenceRecordId(
                target=_TARGET,
                parent_issue_number=20,
                issue_number=201,
                subtask_id="c1",
                claim_id="claim-c",
                attempt_id="att-c",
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
            declared_reads=(),
            shared_contracts=("repo-api",),
            read_evidence_digest=None,
            read_coverage=ReadCoverage.COMPLETE,
            write_set=WriteSet(entries=()),
            implementation_generation=1,
            fix_lineage="lin-c",
        )
    )
    rec_indep = seal_cross_epic_record(
        ImplementationEvidenceV2(
            record_id=EvidenceRecordId(
                target=_TARGET,
                parent_issue_number=30,
                issue_number=301,
                subtask_id="i1",
                claim_id="claim-i",
                attempt_id="att-i",
                kind=EvidenceRecordKind.IMPLEMENTATION,
                generation=1,
            ),
            parent_branch="parent/issue-30",
            parent_target_sha=base_sha,
            input_base_sha=base_sha,
            snapshot_commits=(),
            head_sha=base_sha,
            declared_footprint=("unrelated.py",),
            approved_footprint=None,
            declared_reads=("unrelated.py",),
            shared_contracts=(),
            read_evidence_digest=None,
            read_coverage=ReadCoverage.COMPLETE,
            write_set=WriteSet(entries=()),
            implementation_generation=1,
            fix_lineage="lin-i",
        )
    )
    all_recs = (rec_writer, rec_consumer, rec_indep)
    for rec in all_recs:
        write_immutable_evidence_ref(rec, cwd=repo)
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
            record_digest=rec_writer.digest,
            previous_history_digest=None,
        )
    )
    append_confirmed_history(hist, expected_head_oid=None, cwd=repo)
    idx = seal_index(
        CrossEpicIndexV2(
            target=_TARGET,
            publication_generation=1,
            main_sha=head_a,
            parent_shas=((10, head_a), (20, base_sha), (30, base_sha)),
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
    return (
        repo,
        base_sha,
        head_a,
        rec_writer.record_id.key,
        rec_consumer.record_id.key,
    )


def test_evaluate_restores_contract_writer_and_repository_scope(
    tmp_path: Path,
) -> None:
    repo, base_sha, head_a, writer_key, consumer_key = _publish_contract_fixture(
        tmp_path
    )
    graph = evaluate_cross_epic_conflict_graph(
        _TARGET,
        cwd=repo,
        expected_main_sha=head_a,
        known_min_generation=1,
        expected_parent_shas={10: head_a, 20: base_sha, 30: base_sha},
        contract_writers={writer_key: True, consumer_key: False},
        shared_contract_scopes={
            writer_key: SharedContractScope.REPOSITORY,
            consumer_key: SharedContractScope.REPOSITORY,
        },
    )
    assert graph.completeness_status is CompletenessStatus.COMPLETE
    by_parent = {n.parent_issue_number: n for n in graph.nodes}
    assert by_parent[10].contract_writer is True
    assert by_parent[10].shared_contract_scope is SharedContractScope.REPOSITORY
    assert by_parent[20].contract_writer is False
    assert by_parent[20].shared_contract_scope is SharedContractScope.REPOSITORY
    assert by_parent[20].node_key in graph.indirect_impact_node_keys
    assert graph.independent_node_keys == (by_parent[30].node_key,)

    # Missing contract metadata for records with shared_contracts must fail closed.
    graph_missing = evaluate_cross_epic_conflict_graph(
        _TARGET,
        cwd=repo,
        expected_main_sha=head_a,
        known_min_generation=1,
        expected_parent_shas={10: head_a, 20: base_sha, 30: base_sha},
    )
    assert graph_missing.scope_certainty is ScopeCertainty.UNBOUNDED_UNKNOWN
    assert graph_missing.independent_node_keys == ()
