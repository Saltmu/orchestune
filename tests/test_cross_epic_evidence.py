"""TDD tests for C1 cross-EPIC Read-Write evidence contracts, codec, and storage."""

from __future__ import annotations

from pathlib import Path

import pytest

from orchestune.infra.git_cli import run_git
from orchestune.read_dependencies.contracts import (
    ParentReadSnapshotV1,
    ReadCoverage,
    ReaderSnapshotEntry,
    ReadEvidenceV1,
    ReadSource,
    parent_read_snapshot_ref,
    seal_evidence,
    seal_snapshot,
)
from orchestune.read_dependencies.cross_epic_codec import (
    adapt_legacy_read_evidence_v1,
    check_idempotent_resend,
    cross_epic_index_to_dict,
    evidence_record_to_dict,
    history_entry_to_dict,
    parse_cross_epic_index,
    parse_evidence_record,
    parse_history_entry,
)
from orchestune.read_dependencies.cross_epic_contracts import (
    CROSS_EPIC_SCHEMA_VERSION,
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
    MergeRequestEvidenceV2,
    MergeResultEvidenceV2,
    ParentIntegrationEvidenceV2,
    ReaderRetentionRecord,
    RecoveryEvidenceV2,
    RetentionStatus,
    ValidationEvidenceV2,
    WriteEntry,
    WriteSet,
    compute_expected_set_digest,
    evidence_record_ref,
    history_generation_ref,
    history_head_ref,
    index_ref,
    seal_cross_epic_record,
    seal_history_entry,
    seal_index,
)
from orchestune.read_dependencies.cross_epic_storage import (
    AtomicRefUpdate,
    CrossEpicStorageError,
    append_confirmed_history,
    is_evidence_protected,
    prepare_index_write,
    publish_atomic_ref_updates,
    read_confirmed_history,
    read_evidence_record,
    reconcile_merge_from_main_history,
    verify_evidence_completeness,
    write_immutable_evidence_ref,
)
from orchestune.read_dependencies.snapshot_codec import (
    legacy_snapshot_compatibility_info,
)


def _git(cwd: Path, *args: str) -> str:
    return run_git(list(args), cwd=cwd).stdout.strip()


def _commit(cwd: Path, filename: str, content: str, msg: str) -> str:
    path = cwd / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    _git(cwd, "add", filename)
    _git(cwd, "commit", "-m", msg)
    return _git(cwd, "rev-parse", "HEAD")


def _make_git_repo(tmp_path: Path) -> tuple[Path, str, str, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "C1 Test")
    _git(repo, "config", "user.email", "c1@example.invalid")
    base_sha = _commit(repo, "shared.py", "x = 1\n", "base commit")
    _git(repo, "checkout", "-b", "child-a")
    head_a = _commit(repo, "a.py", "a = 1\n", "child a commit")
    blob_a = _git(repo, "rev-parse", f"{head_a}:a.py")
    _git(repo, "checkout", "main")
    _git(repo, "checkout", "-b", "child-b")
    head_b = _commit(repo, "b.py", "b = 1\n", "child b commit")
    _git(repo, "checkout", "main")
    return repo, base_sha, head_a, head_b, blob_a


def _target(repo: str = "owner/repo", ref: str = "refs/heads/main") -> CrossEpicTarget:
    return CrossEpicTarget(repository=repo, target_ref=ref)


def _record_id(
    *,
    parent: int = 10,
    issue: int = 101,
    subtask_id: str = "task-1",
    claim_id: str = "claim-1",
    attempt_id: str = "attempt-1",
    kind: EvidenceRecordKind = EvidenceRecordKind.IMPLEMENTATION,
    generation: int = 1,
) -> EvidenceRecordId:
    return EvidenceRecordId(
        target=_target(),
        parent_issue_number=parent,
        issue_number=issue,
        subtask_id=subtask_id,
        claim_id=claim_id,
        attempt_id=attempt_id,
        kind=kind,
        generation=generation,
    )


def _impl_record(
    *,
    base_sha: str,
    head_sha: str,
    record_id: EvidenceRecordId | None = None,
    declared_reads: tuple[str, ...] | None = ("shared.py",),
    read_coverage: ReadCoverage = ReadCoverage.COMPLETE,
    write_set: WriteSet | None = None,
    read_evidence_digest: str | None = None,
) -> ImplementationEvidenceV2:
    rid = record_id or _record_id()
    ws = write_set if write_set is not None else WriteSet(entries=())
    return seal_cross_epic_record(
        ImplementationEvidenceV2(
            record_id=rid,
            parent_branch=f"parent/issue-{rid.parent_issue_number}",
            parent_target_sha=base_sha,
            input_base_sha=base_sha,
            snapshot_commits=(base_sha,),
            head_sha=head_sha,
            declared_footprint=("a.py",),
            approved_footprint=("a.py",),
            declared_reads=declared_reads,
            shared_contracts=(),
            read_evidence_digest=read_evidence_digest,
            read_coverage=read_coverage,
            write_set=ws,
            implementation_generation=rid.generation,
            fix_lineage=f"lineage-{rid.parent_issue_number}-{rid.issue_number}",
        )
    )


def test_ref_layout_and_schema_version_separation() -> None:
    assert CROSS_EPIC_SCHEMA_VERSION == 2
    assert (
        parent_read_snapshot_ref(2542)
        == "refs/orchestune/read-snapshots/parent-issue-2542"
    )
    target = _target()
    ev_ref = evidence_record_ref(_record_id())
    hist_gen_ref = history_generation_ref(target, 1)
    hist_head = history_head_ref(target)
    idx_ref = index_ref(target)
    assert ev_ref.startswith("refs/orchestune/evidence/")
    assert hist_gen_ref.startswith("refs/orchestune/history/")
    assert hist_head.startswith("refs/orchestune/history/")
    assert idx_ref.startswith("refs/orchestune/index/")
    assert len({ev_ref, hist_gen_ref, hist_head, idx_ref}) == 4
    with pytest.raises(ValueError):
        evidence_record_ref(_record_id(attempt_id="../escape"))
    with pytest.raises(ValueError):
        evidence_record_ref(_record_id(attempt_id="bad.lock"))


def test_distinguishes_attempts_kinds_generations_and_parents_same_subtask() -> None:
    sha = "a" * 40
    id_p10_a1_g1 = _record_id(parent=10, subtask_id="S1", attempt_id="a1", generation=1)
    id_p10_a1_g2 = _record_id(parent=10, subtask_id="S1", attempt_id="a1", generation=2)
    id_p10_a2_g1 = _record_id(parent=10, subtask_id="S1", attempt_id="a2", generation=1)
    id_p20_a1_g1 = _record_id(parent=20, subtask_id="S1", attempt_id="a1", generation=1)
    id_p10_val = _record_id(
        parent=10,
        subtask_id="S1",
        attempt_id="a1",
        kind=EvidenceRecordKind.VALIDATION,
        generation=1,
    )
    refs = {
        evidence_record_ref(item)
        for item in (
            id_p10_a1_g1,
            id_p10_a1_g2,
            id_p10_a2_g1,
            id_p20_a1_g1,
            id_p10_val,
        )
    }
    assert len(refs) == 5
    impl = _impl_record(base_sha=sha, head_sha=sha)
    for forbidden in ("hold_reason", "merge_result", "merged_sha", "fix_retry_count"):
        assert not hasattr(impl, forbidden)


def test_all_stage_records_round_trip_and_digest_validation() -> None:
    sha1, sha2, sha3 = "1" * 40, "2" * 40, "3" * 40
    impl = _impl_record(
        base_sha=sha1,
        head_sha=sha2,
        write_set=WriteSet(
            entries=(
                WriteEntry(
                    old_path=None,
                    new_path="a.py",
                    change_kind="add",
                    old_oid=None,
                    new_oid="b" * 40,
                    old_mode=None,
                    new_mode="100644",
                ),
            )
        ),
    )
    assert impl.digest is not None
    parent_int = seal_cross_epic_record(
        ParentIntegrationEvidenceV2(
            record_id=_record_id(kind=EvidenceRecordKind.PARENT_INTEGRATION),
            pre_integration_parent_sha=sha1,
            candidate_head_sha=sha2,
            integration_fix_sha=None,
            child_record_digests=(impl.digest,),
            prior_digests=(impl.digest,),
        )
    )
    assert parent_int.digest is not None
    val = seal_cross_epic_record(
        ValidationEvidenceV2(
            record_id=_record_id(kind=EvidenceRecordKind.VALIDATION),
            base_sha=sha1,
            candidate_head_sha=sha2,
            evidence_set_digest=compute_expected_set_digest((impl.record_id.key,)),
            required_checks=("ci", "review"),
            ci_result="passed",
            review_result="approved",
            acceptance_result="passed",
            prior_digests=(parent_int.digest,),
        )
    )
    assert val.digest is not None
    req = seal_cross_epic_record(
        MergeRequestEvidenceV2(
            record_id=_record_id(kind=EvidenceRecordKind.MERGE_REQUEST),
            candidate_head_sha=sha2,
            validation_generation=1,
            evidence_set_digest=val.evidence_set_digest,
            operation_id="op-1",
            permit_generation=1,
            prior_digests=(val.digest,),
        )
    )
    assert req.digest is not None
    res = seal_cross_epic_record(
        MergeResultEvidenceV2(
            record_id=_record_id(kind=EvidenceRecordKind.MERGE_RESULT),
            operation_id="op-1",
            candidate_head_sha=sha2,
            merged_sha=sha3,
            reconciliation_status="matched",
            retained_reader_digests=(impl.digest,),
            prior_digests=(req.digest,),
        )
    )
    rec = seal_cross_epic_record(
        RecoveryEvidenceV2(
            record_id=_record_id(kind=EvidenceRecordKind.RECOVERY),
            hold_reason="conflict",
            conflict_partners=("parent-20",),
            impact_path=("a.py",),
            fix_retry_count=1,
            consecutive_invalidation_budget=2,
            reservation_generations=(("protocol", 1), ("config", 2)),
            resume_condition="after-parent-20",
            prior_digests=(impl.digest,),
        )
    )
    for item in (impl, parent_int, val, req, res, rec):
        raw = evidence_record_to_dict(item)
        assert parse_evidence_record(raw) == item
        tampered = dict(raw)
        tampered["digest"] = "0" * 64
        with pytest.raises(ValueError, match="digest"):
            parse_evidence_record(tampered)


def test_empty_vs_unavailable_and_legacy_v1_compatibility() -> None:
    sha1, sha2 = "1" * 40, "2" * 40
    empty_impl = _impl_record(
        base_sha=sha1,
        head_sha=sha2,
        declared_reads=(),
        write_set=WriteSet(entries=()),
    )
    unavail_impl = _impl_record(
        base_sha=sha1,
        head_sha=sha2,
        declared_reads=None,
        read_coverage=ReadCoverage.UNAVAILABLE,
        write_set=WriteSet(entries=None),
    )
    rt_empty = parse_evidence_record(evidence_record_to_dict(empty_impl))
    rt_unavail = parse_evidence_record(evidence_record_to_dict(unavail_impl))
    assert isinstance(rt_empty, ImplementationEvidenceV2)
    assert isinstance(rt_unavail, ImplementationEvidenceV2)
    assert rt_empty.declared_reads == ()
    assert rt_empty.write_set.entries == ()
    assert rt_unavail.declared_reads is None
    assert rt_unavail.write_set.entries is None

    v1 = seal_evidence(
        ReadEvidenceV1(
            repository="owner/repo",
            issue_number=101,
            claim_id="claim-1",
            input_base_sha=sha1,
            head_sha=sha2,
            declared_reads=None,
            observations=(),
            source=ReadSource.UNAVAILABLE,
            coverage=ReadCoverage.UNAVAILABLE,
        )
    )
    adapted = adapt_legacy_read_evidence_v1(
        v1,
        target=_target(),
        parent_issue_number=10,
        parent_branch="parent/issue-10",
        parent_target_sha=sha1,
        subtask_id="legacy-task",
        attempt_id="legacy-attempt",
    )
    assert (
        adapted.legacy_compatibility
        is LegacyCompatibilityStatus.LEGACY_V1_MISSING_FIELDS
    )
    assert adapted.declared_reads is None
    assert adapted.write_set.entries is None
    assert "write_set" in adapted.missing_fields
    assert "declared_reads" in adapted.missing_fields

    snap = seal_snapshot(
        ParentReadSnapshotV1(
            repository="owner/repo",
            parent_issue_number=10,
            parent_head_sha=sha1,
            readers=(
                ReaderSnapshotEntry(
                    issue_number=101,
                    claim_id="claim-1",
                    completion_id="comp-1",
                    source_sha=sha2,
                    evidence_digest="c" * 64,
                ),
            ),
        )
    )
    compat = legacy_snapshot_compatibility_info(snap)
    assert compat["legacy_compatibility"] == "legacy_v1_missing_fields"
    assert "write_set" in compat["missing_fields"]


def test_idempotent_resend_and_conflict_rejection() -> None:
    sha = "a" * 40
    rec1 = _impl_record(base_sha=sha, head_sha=sha, declared_reads=("a.py",))
    rec1_dup = _impl_record(base_sha=sha, head_sha=sha, declared_reads=("a.py",))
    rec1_diff = _impl_record(base_sha=sha, head_sha=sha, declared_reads=("b.py",))
    assert check_idempotent_resend(rec1, rec1_dup) is True
    with pytest.raises(ValueError, match="conflict"):
        check_idempotent_resend(rec1, rec1_diff)


def test_retention_protection_rules() -> None:
    sha = "a" * 40
    rec = _impl_record(base_sha=sha, head_sha=sha)
    assert rec.digest is not None
    with pytest.raises(ValueError, match="rationale"):
        ReaderRetentionRecord(
            reader_record_id=rec.record_id,
            reader_digest=rec.digest,
            status=RetentionStatus.EXCLUDED,
            exclusion_rationale="   ",
            related_parent_issues=(10,),
            protected=False,
        )
    with pytest.raises(ValueError, match="unresolved"):
        ReaderRetentionRecord(
            reader_record_id=rec.record_id,
            reader_digest=rec.digest,
            status=RetentionStatus.EXCLUDED,
            exclusion_rationale="attempted exclusion",
            related_parent_issues=(10, 20),
            protected=False,
            unresolved_related_parents=(20,),
        )
    assert (
        is_evidence_protected(
            rec,
            retention=None,
            has_pending_merge=False,
            has_unresolved_related_parent=True,
        )
        is True
    )
    excluded = ReaderRetentionRecord(
        reader_record_id=rec.record_id,
        reader_digest=rec.digest,
        status=RetentionStatus.EXCLUDED,
        exclusion_rationale="all related EPICs merged and verified",
        related_parent_issues=(10, 20),
        protected=False,
        unresolved_related_parents=(),
    )
    assert (
        is_evidence_protected(
            rec,
            retention=excluded,
            has_pending_merge=False,
            has_unresolved_related_parent=False,
        )
        is False
    )


def test_git_storage_reachability_dedup_and_branch_deletion_recovery(
    tmp_path: Path,
) -> None:
    repo, base_sha, head_a, head_b, blob_a = _make_git_repo(tmp_path)
    impl_a = _impl_record(
        record_id=_record_id(
            parent=10, issue=101, subtask_id="S1", claim_id="c1", attempt_id="a1"
        ),
        base_sha=base_sha,
        head_sha=head_a,
        write_set=WriteSet(
            entries=(
                WriteEntry(
                    old_path=None,
                    new_path="a.py",
                    change_kind="add",
                    old_oid=None,
                    new_oid=blob_a,
                    old_mode=None,
                    new_mode="100644",
                ),
            )
        ),
    )
    commit1 = write_immutable_evidence_ref(impl_a, cwd=repo)
    # Idempotent resend keeps same OID / content
    commit1_resend = write_immutable_evidence_ref(impl_a, cwd=repo)
    assert commit1_resend == commit1

    # Conflicting resend fails closed
    conflict_a = _impl_record(
        record_id=_record_id(
            parent=10, issue=101, subtask_id="S1", claim_id="c1", attempt_id="a1"
        ),
        base_sha=base_sha,
        head_sha=head_b,
    )
    with pytest.raises(CrossEpicStorageError):
        write_immutable_evidence_ref(conflict_a, cwd=repo)

    # Duplicate content across different parents shares blob OID in Git
    impl_b = _impl_record(
        record_id=_record_id(
            parent=20, issue=201, subtask_id="S1", claim_id="c2", attempt_id="a1"
        ),
        base_sha=base_sha,
        head_sha=head_a,
        write_set=impl_a.write_set,
    )
    commit_b = write_immutable_evidence_ref(impl_b, cwd=repo)
    assert commit_b != commit1

    # Delete source child branch and prune unreachable objects
    _git(repo, "branch", "-D", "child-a")
    _git(repo, "gc", "--prune=now")

    # Evidence and referenced commits remain fully restorable
    restored = read_evidence_record(impl_a.record_id, cwd=repo)
    assert restored == impl_a
    assert _git(repo, "rev-parse", "--verify", f"{head_a}^{{commit}}") == head_a


def test_atomic_multi_ref_cas_publish_and_stale_abort(tmp_path: Path) -> None:
    repo, base_sha, head_a, _head_b, _blob_a = _make_git_repo(tmp_path)
    target = _target()
    impl_a = _impl_record(base_sha=base_sha, head_sha=head_a)
    assert impl_a.digest is not None
    ev_commit = write_immutable_evidence_ref(impl_a, cwd=repo)
    assert ev_commit

    expected_keys = (impl_a.record_id.key,)
    expected_digest = compute_expected_set_digest(expected_keys)
    hist = seal_history_entry(
        ConfirmedHistoryEntry(
            sequence=1,
            publication_generation=1,
            event_kind="parent_integration",
            target=target,
            parent_issue_number=10,
            parent_sha=head_a,
            main_sha=base_sha,
            expected_record_keys=expected_keys,
            expected_set_digest=expected_digest,
            record_digest=impl_a.digest,
            previous_history_digest=None,
        )
    )
    hist_oid = append_confirmed_history(hist, expected_head_oid=None, cwd=repo)
    assert hist.digest is not None
    idx = seal_index(
        CrossEpicIndexV2(
            target=target,
            publication_generation=1,
            main_sha=base_sha,
            parent_shas=((10, head_a),),
            expected_set_digest=expected_digest,
            history_digest=hist.digest,
            entries=(
                IndexEntryV2(
                    record_id=impl_a.record_id,
                    record_digest=impl_a.digest,
                    ref_name=evidence_record_ref(impl_a.record_id),
                ),
            ),
        )
    )
    idx_write = prepare_index_write(idx, expected_oid=None, cwd=repo)
    parent_ref = "refs/heads/parent/issue-10"

    # Bad expected OID for one ref aborts ENTIRE atomic update
    with pytest.raises(CrossEpicStorageError):
        publish_atomic_ref_updates(
            [
                AtomicRefUpdate(parent_ref, head_a, None),
                AtomicRefUpdate(idx_write.ref, idx_write.new_commit_oid, "f" * 40),
            ],
            cwd=repo,
        )
    assert (
        run_git(["rev-parse", "--verify", parent_ref], cwd=repo, check=False).returncode
        != 0
    )

    # Correct expected OIDs commit atomically
    publish_atomic_ref_updates(
        [
            AtomicRefUpdate(parent_ref, head_a, None),
            AtomicRefUpdate(idx_write.ref, idx_write.new_commit_oid, None),
        ],
        cwd=repo,
    )
    assert _git(repo, "rev-parse", parent_ref) == head_a
    assert _git(repo, "rev-parse", idx_write.ref) == idx_write.new_commit_oid
    assert len(read_confirmed_history(target, cwd=repo)) == 1
    assert hist_oid == _git(repo, "rev-parse", history_head_ref(target))

    # Stale CAS index update fails without losing confirmed evidence
    with pytest.raises(CrossEpicStorageError):
        publish_atomic_ref_updates(
            [AtomicRefUpdate(idx_write.ref, idx_write.new_commit_oid, None)],
            cwd=repo,
        )


def test_completeness_verification_all_fail_closed_cases(tmp_path: Path) -> None:
    repo, base_sha, head_a, _head_b, _blob_a = _make_git_repo(tmp_path)
    target = _target()

    # Missing history root -> fail-closed
    missing_hist = verify_evidence_completeness(target, cwd=repo)
    assert missing_hist.status is CompletenessStatus.EVIDENCE_INCOMPLETE
    assert IncompleteReason.MISSING_HISTORY in missing_hist.reasons
    assert missing_hist.blocks_subsequent_merge is True

    # Setup confirmed gen 1 with 1 record
    impl_a = _impl_record(base_sha=base_sha, head_sha=head_a)
    assert impl_a.digest is not None
    write_immutable_evidence_ref(impl_a, cwd=repo)
    expected_keys = (impl_a.record_id.key,)
    expected_digest = compute_expected_set_digest(expected_keys)
    hist1 = seal_history_entry(
        ConfirmedHistoryEntry(
            sequence=1,
            publication_generation=1,
            event_kind="parent_integration",
            target=target,
            parent_issue_number=10,
            parent_sha=head_a,
            main_sha=base_sha,
            expected_record_keys=expected_keys,
            expected_set_digest=expected_digest,
            record_digest=impl_a.digest,
            previous_history_digest=None,
        )
    )
    assert hist1.digest is not None
    hist1_oid = append_confirmed_history(hist1, expected_head_oid=None, cwd=repo)
    idx1 = seal_index(
        CrossEpicIndexV2(
            target=target,
            publication_generation=1,
            main_sha=base_sha,
            parent_shas=((10, head_a),),
            expected_set_digest=expected_digest,
            history_digest=hist1.digest,
            entries=(
                IndexEntryV2(
                    record_id=impl_a.record_id,
                    record_digest=impl_a.digest,
                    ref_name=evidence_record_ref(impl_a.record_id),
                ),
            ),
        )
    )
    idx1_write = prepare_index_write(idx1, expected_oid=None, cwd=repo)
    publish_atomic_ref_updates(
        [AtomicRefUpdate(idx1_write.ref, idx1_write.new_commit_oid, None)], cwd=repo
    )

    # Happy path: all 7 steps pass
    ok = verify_evidence_completeness(
        target,
        cwd=repo,
        expected_main_sha=base_sha,
        expected_parent_shas={10: head_a},
    )
    assert ok.status is CompletenessStatus.COMPLETE
    assert ok.allow_downstream_comparison is True
    assert ok.blocks_subsequent_merge is False

    # Rewind detected via known_min_generation
    rewind = verify_evidence_completeness(target, cwd=repo, known_min_generation=2)
    assert rewind.status is CompletenessStatus.EVIDENCE_INCOMPLETE
    assert IncompleteReason.HISTORY_REWIND in rewind.reasons

    # Empty index when expected set non-empty -> fail-closed
    empty_idx = seal_index(
        CrossEpicIndexV2(
            target=target,
            publication_generation=1,
            main_sha=base_sha,
            parent_shas=((10, head_a),),
            expected_set_digest=expected_digest,
            history_digest=hist1.digest,
            entries=(),
        )
    )
    empty_write = prepare_index_write(
        empty_idx, expected_oid=idx1_write.new_commit_oid, cwd=repo
    )
    publish_atomic_ref_updates(
        [
            AtomicRefUpdate(
                empty_write.ref,
                empty_write.new_commit_oid,
                idx1_write.new_commit_oid,
            )
        ],
        cwd=repo,
    )
    empty_res = verify_evidence_completeness(target, cwd=repo)
    assert empty_res.status is CompletenessStatus.EVIDENCE_INCOMPLETE
    assert IncompleteReason.INDEX_EMPTY_UNEXPECTED in empty_res.reasons

    # Valid old-generation index after history advances to gen 2 -> fail-closed
    hist2 = seal_history_entry(
        ConfirmedHistoryEntry(
            sequence=2,
            publication_generation=2,
            event_kind="parent_integration",
            target=target,
            parent_issue_number=10,
            parent_sha=head_a,
            main_sha=base_sha,
            expected_record_keys=expected_keys,
            expected_set_digest=expected_digest,
            record_digest=impl_a.digest,
            previous_history_digest=hist1.digest,
        )
    )
    append_confirmed_history(hist2, expected_head_oid=hist1_oid, cwd=repo)
    stale_idx = verify_evidence_completeness(target, cwd=repo)
    assert stale_idx.status is CompletenessStatus.EVIDENCE_INCOMPLETE
    assert IncompleteReason.INDEX_STALE_GENERATION in stale_idx.reasons


def test_split_merge_and_main_history_reconciliation(tmp_path: Path) -> None:
    repo, base_sha, head_a, _head_b, _blob_a = _make_git_repo(tmp_path)
    target = _target()
    impl_a = _impl_record(base_sha=base_sha, head_sha=head_a)
    assert impl_a.digest is not None
    write_immutable_evidence_ref(impl_a, cwd=repo)
    req = seal_cross_epic_record(
        MergeRequestEvidenceV2(
            record_id=_record_id(kind=EvidenceRecordKind.MERGE_REQUEST),
            candidate_head_sha=head_a,
            validation_generation=1,
            evidence_set_digest=compute_expected_set_digest((impl_a.record_id.key,)),
            operation_id="op-split-1",
            permit_generation=1,
            prior_digests=(impl_a.digest,),
        )
    )
    assert req.digest is not None
    write_immutable_evidence_ref(req, cwd=repo)

    # Merge child-a into main WITHOUT yet confirming MergeResultEvidenceV2
    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", "child-a", "-m", "merge child-a")
    merged_sha = _git(repo, "rev-parse", "main")

    # History lists MERGE_REQUEST but no MERGE_RESULT -> §4.7 block remains active
    expected_keys = (impl_a.record_id.key, req.record_id.key)
    expected_digest = compute_expected_set_digest(expected_keys)
    hist = seal_history_entry(
        ConfirmedHistoryEntry(
            sequence=1,
            publication_generation=1,
            event_kind="merge_request",
            target=target,
            parent_issue_number=10,
            parent_sha=head_a,
            main_sha=merged_sha,
            expected_record_keys=expected_keys,
            expected_set_digest=expected_digest,
            record_digest=req.digest,
            previous_history_digest=None,
        )
    )
    assert hist.digest is not None
    append_confirmed_history(hist, expected_head_oid=None, cwd=repo)
    idx = seal_index(
        CrossEpicIndexV2(
            target=target,
            publication_generation=1,
            main_sha=merged_sha,
            parent_shas=((10, head_a),),
            expected_set_digest=expected_digest,
            history_digest=hist.digest,
            entries=(
                IndexEntryV2(
                    record_id=impl_a.record_id,
                    record_digest=impl_a.digest,
                    ref_name=evidence_record_ref(impl_a.record_id),
                ),
                IndexEntryV2(
                    record_id=req.record_id,
                    record_digest=req.digest,
                    ref_name=evidence_record_ref(req.record_id),
                ),
            ),
        )
    )
    idx_write = prepare_index_write(idx, expected_oid=None, cwd=repo)
    publish_atomic_ref_updates(
        [AtomicRefUpdate(idx_write.ref, idx_write.new_commit_oid, None)], cwd=repo
    )

    blocked = verify_evidence_completeness(
        target, cwd=repo, expected_main_sha=merged_sha
    )
    assert blocked.status is CompletenessStatus.EVIDENCE_INCOMPLETE
    assert IncompleteReason.UNRESOLVED_MERGE_REQUEST in blocked.reasons
    assert blocked.blocks_subsequent_merge is True

    # Reconcile actual main history against merge request
    reconciled = reconcile_merge_from_main_history(
        req,
        target_main_sha=merged_sha,
        cwd=repo,
    )
    assert reconciled is not None
    assert reconciled.operation_id == "op-split-1"
    assert reconciled.merged_sha == merged_sha
    assert reconciled.candidate_head_sha == head_a

    # History / index codec round-trip sanity
    assert parse_history_entry(history_entry_to_dict(hist)) == hist
    assert parse_cross_epic_index(cross_epic_index_to_dict(idx)) == idx


def _publish_history_and_index(
    repo: Path,
    target: CrossEpicTarget,
    *,
    main_sha: str,
    parent_sha: str,
    records: tuple[object, ...],
    record_digest: str,
) -> None:
    keys = tuple(r.record_id.key for r in records)  # type: ignore[attr-defined]
    expected_digest = compute_expected_set_digest(keys)
    hist = seal_history_entry(
        ConfirmedHistoryEntry(
            sequence=1,
            publication_generation=1,
            event_kind="merge_result",
            target=target,
            parent_issue_number=10,
            parent_sha=parent_sha,
            main_sha=main_sha,
            expected_record_keys=keys,
            expected_set_digest=expected_digest,
            record_digest=record_digest,
            previous_history_digest=None,
        )
    )
    assert hist.digest is not None
    append_confirmed_history(hist, expected_head_oid=None, cwd=repo)
    entries = tuple(
        IndexEntryV2(
            record_id=r.record_id,  # type: ignore[attr-defined]
            record_digest=r.digest or "",  # type: ignore[attr-defined]
            ref_name=evidence_record_ref(r.record_id),  # type: ignore[attr-defined]
        )
        for r in records
    )
    idx = seal_index(
        CrossEpicIndexV2(
            target=target,
            publication_generation=1,
            main_sha=main_sha,
            parent_shas=((10, parent_sha),),
            expected_set_digest=expected_digest,
            history_digest=hist.digest,
            entries=entries,
        )
    )
    w = prepare_index_write(idx, expected_oid=None, cwd=repo)
    publish_atomic_ref_updates(
        [AtomicRefUpdate(w.ref, w.new_commit_oid, None)], cwd=repo
    )


def test_merge_result_mismatched_candidate_or_attempt_stays_unresolved(
    tmp_path: Path,
) -> None:
    repo, base_sha, head_a, head_b, _blob_a = _make_git_repo(tmp_path)
    target = _target()
    impl_a = _impl_record(base_sha=base_sha, head_sha=head_a)
    assert impl_a.digest is not None
    write_immutable_evidence_ref(impl_a, cwd=repo)
    req = seal_cross_epic_record(
        MergeRequestEvidenceV2(
            record_id=_record_id(
                kind=EvidenceRecordKind.MERGE_REQUEST, attempt_id="a1"
            ),
            candidate_head_sha=head_a,
            validation_generation=1,
            evidence_set_digest=compute_expected_set_digest((impl_a.record_id.key,)),
            operation_id="op-shared-1",
            permit_generation=1,
            prior_digests=(impl_a.digest,),
        )
    )
    assert req.digest is not None
    write_immutable_evidence_ref(req, cwd=repo)
    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", "child-a", "-m", "merge child-a")
    _git(repo, "merge", "--no-ff", "child-b", "-m", "merge child-b")
    merged_sha = _git(repo, "rev-parse", "main")

    # Wrong candidate_head_sha sharing the same operation_id must NOT resolve req
    bad_candidate_res = seal_cross_epic_record(
        MergeResultEvidenceV2(
            record_id=_record_id(kind=EvidenceRecordKind.MERGE_RESULT, attempt_id="a1"),
            operation_id="op-shared-1",
            candidate_head_sha=head_b,
            merged_sha=merged_sha,
            reconciliation_status="matched",
            retained_reader_digests=(impl_a.digest,),
            prior_digests=(req.digest,),
        )
    )
    # Wrong attempt_id sharing the same operation_id must NOT resolve req
    bad_attempt_res = seal_cross_epic_record(
        MergeResultEvidenceV2(
            record_id=_record_id(kind=EvidenceRecordKind.MERGE_RESULT, attempt_id="a2"),
            operation_id="op-shared-1",
            candidate_head_sha=head_a,
            merged_sha=merged_sha,
            reconciliation_status="matched",
            retained_reader_digests=(impl_a.digest,),
            prior_digests=(req.digest,),
        )
    )
    for bad_res in (bad_candidate_res, bad_attempt_res):
        assert bad_res.digest is not None
        write_immutable_evidence_ref(bad_res, cwd=repo)

    assert bad_candidate_res.digest is not None
    _publish_history_and_index(
        repo,
        target,
        main_sha=merged_sha,
        parent_sha=head_a,
        records=(impl_a, req, bad_candidate_res, bad_attempt_res),
        record_digest=bad_candidate_res.digest,
    )
    checked = verify_evidence_completeness(
        target, cwd=repo, expected_main_sha=merged_sha
    )
    assert checked.status is CompletenessStatus.EVIDENCE_INCOMPLETE
    assert IncompleteReason.UNRESOLVED_MERGE_REQUEST in checked.reasons
    assert checked.blocks_subsequent_merge is True


def test_reconcile_merge_idempotent_after_unrelated_main_advance(
    tmp_path: Path,
) -> None:
    repo, base_sha, head_a, _head_b, _blob_a = _make_git_repo(tmp_path)
    impl_a = _impl_record(base_sha=base_sha, head_sha=head_a)
    assert impl_a.digest is not None
    write_immutable_evidence_ref(impl_a, cwd=repo)
    req = seal_cross_epic_record(
        MergeRequestEvidenceV2(
            record_id=_record_id(kind=EvidenceRecordKind.MERGE_REQUEST),
            candidate_head_sha=head_a,
            validation_generation=1,
            evidence_set_digest=compute_expected_set_digest((impl_a.record_id.key,)),
            operation_id="op-idem-1",
            permit_generation=1,
            prior_digests=(impl_a.digest,),
        )
    )
    assert req.digest is not None
    write_immutable_evidence_ref(req, cwd=repo)

    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", "child-a", "-m", "merge child-a")
    merge_commit = _git(repo, "rev-parse", "main")
    res1 = reconcile_merge_from_main_history(
        req, target_main_sha=merge_commit, cwd=repo
    )
    assert res1 is not None
    oid1 = write_immutable_evidence_ref(res1, cwd=repo)

    # Advance main with an unrelated commit and retry reconciliation
    later_main = _commit(repo, "unrelated.txt", "u = 1\n", "unrelated main commit")
    res2 = reconcile_merge_from_main_history(req, target_main_sha=later_main, cwd=repo)
    assert res2 is not None
    assert res2.merged_sha == merge_commit
    assert res2.digest == res1.digest
    assert write_immutable_evidence_ref(res2, cwd=repo) == oid1


def test_retention_protection_requires_matching_record_id_and_digest() -> None:
    sha = "a" * 40
    rec_a1 = _impl_record(
        record_id=_record_id(attempt_id="a1"),
        base_sha=sha,
        head_sha=sha,
        declared_reads=("a.py",),
    )
    rec_a2 = _impl_record(
        record_id=_record_id(attempt_id="a2"),
        base_sha=sha,
        head_sha=sha,
        declared_reads=("a.py",),
    )
    assert rec_a1.digest is not None
    excluded_a1 = ReaderRetentionRecord(
        reader_record_id=rec_a1.record_id,
        reader_digest=rec_a1.digest,
        status=RetentionStatus.EXCLUDED,
        exclusion_rationale="attempt a1 fully superseded and verified",
        related_parent_issues=(10,),
        protected=False,
        unresolved_related_parents=(),
    )
    # Different attempt_id must stay protected
    assert (
        is_evidence_protected(
            rec_a2,
            retention=excluded_a1,
            has_pending_merge=False,
            has_unresolved_related_parent=False,
        )
        is True
    )
    # Same record_id but stale/mismatched digest must stay protected
    stale_digest_exclusion = ReaderRetentionRecord(
        reader_record_id=rec_a1.record_id,
        reader_digest="f" * 64,
        status=RetentionStatus.EXCLUDED,
        exclusion_rationale="old digest exclusion",
        related_parent_issues=(10,),
        protected=False,
        unresolved_related_parents=(),
    )
    assert (
        is_evidence_protected(
            rec_a1,
            retention=stale_digest_exclusion,
            has_pending_merge=False,
            has_unresolved_related_parent=False,
        )
        is True
    )


def test_atomic_ref_update_error_includes_git_stderr(tmp_path: Path) -> None:
    repo, _base_sha, head_a, _head_b, _blob_a = _make_git_repo(tmp_path)
    with pytest.raises(CrossEpicStorageError, match="update-ref") as exc_info:
        publish_atomic_ref_updates(
            [AtomicRefUpdate("refs/heads/parent/issue-99", head_a, "f" * 40)],
            cwd=repo,
        )
    assert "fatal" in str(exc_info.value).lower()


def test_verify_completeness_checks_merge_ancestry_without_expected_main_sha(
    tmp_path: Path,
) -> None:
    repo, base_sha, head_a, _head_b, _blob_a = _make_git_repo(tmp_path)
    target = _target()
    impl_a = _impl_record(base_sha=base_sha, head_sha=head_a)
    assert impl_a.digest is not None
    write_immutable_evidence_ref(impl_a, cwd=repo)
    req = seal_cross_epic_record(
        MergeRequestEvidenceV2(
            record_id=_record_id(kind=EvidenceRecordKind.MERGE_REQUEST),
            candidate_head_sha=head_a,
            validation_generation=1,
            evidence_set_digest=compute_expected_set_digest((impl_a.record_id.key,)),
            operation_id="op-unmerged-1",
            permit_generation=1,
            prior_digests=(impl_a.digest,),
        )
    )
    assert req.digest is not None
    write_immutable_evidence_ref(req, cwd=repo)
    # Candidate and merged_sha sit on unmerged child-a, while main stays at base_sha
    res = seal_cross_epic_record(
        MergeResultEvidenceV2(
            record_id=_record_id(kind=EvidenceRecordKind.MERGE_RESULT),
            operation_id="op-unmerged-1",
            candidate_head_sha=head_a,
            merged_sha=head_a,
            reconciliation_status="matched",
            retained_reader_digests=(impl_a.digest,),
            prior_digests=(req.digest,),
        )
    )
    assert res.digest is not None
    write_immutable_evidence_ref(res, cwd=repo)
    _publish_history_and_index(
        repo,
        target,
        main_sha=base_sha,
        parent_sha=head_a,
        records=(impl_a, req, res),
        record_digest=res.digest,
    )
    checked = verify_evidence_completeness(target, cwd=repo)
    assert checked.status is CompletenessStatus.EVIDENCE_INCOMPLETE
    assert IncompleteReason.MAIN_HISTORY_MISMATCH in checked.reasons
    assert checked.blocks_subsequent_merge is True
