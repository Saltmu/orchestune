"""TDD regression tests: verify_evidence_completeness fails closed with default args."""

from __future__ import annotations

from pathlib import Path

from orchestune.infra.git_cli import run_git
from orchestune.read_dependencies.contracts import ReadCoverage
from orchestune.read_dependencies.cross_epic_contracts import (
    CompletenessStatus,
    ConfirmedHistoryEntry,
    CrossEpicIndexV2,
    CrossEpicTarget,
    EvidenceRecordId,
    EvidenceRecordKind,
    ImplementationEvidenceV2,
    IncompleteReason,
    IndexEntryV2,
    WriteSet,
    compute_expected_set_digest,
    evidence_record_ref,
    history_generation_ref,
    history_head_ref,
    seal_cross_epic_record,
    seal_history_entry,
    seal_index,
)
from orchestune.read_dependencies.cross_epic_storage import (
    AtomicRefUpdate,
    append_confirmed_history,
    prepare_index_write,
    publish_atomic_ref_updates,
    verify_evidence_completeness,
    write_immutable_evidence_ref,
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


def _setup_repo(tmp_path: Path) -> tuple[Path, str, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "C1 Default Check Test")
    _git(repo, "config", "user.email", "c1@example.invalid")
    base = _commit(repo, "base.py", "b = 0\n", "base")
    _git(repo, "checkout", "-b", "child-a")
    head_a = _commit(repo, "a.py", "a = 1\n", "child a")
    _git(repo, "checkout", "main")
    _git(repo, "checkout", "-b", "child-b")
    head_b = _commit(repo, "b.py", "b = 1\n", "child b")
    _git(repo, "checkout", "main")
    return repo, base, head_a, head_b


def _impl(
    target: CrossEpicTarget, base_sha: str, head_sha: str
) -> ImplementationEvidenceV2:
    rid = EvidenceRecordId(
        target=target,
        parent_issue_number=10,
        issue_number=101,
        subtask_id="task-1",
        claim_id="claim-1",
        attempt_id="a1",
        kind=EvidenceRecordKind.IMPLEMENTATION,
        generation=1,
    )
    return seal_cross_epic_record(
        ImplementationEvidenceV2(
            record_id=rid,
            parent_branch="parent/issue-10",
            parent_target_sha=base_sha,
            input_base_sha=base_sha,
            snapshot_commits=(base_sha,),
            head_sha=head_sha,
            declared_footprint=("a.py",),
            approved_footprint=("a.py",),
            declared_reads=(),
            shared_contracts=(),
            read_evidence_digest=None,
            read_coverage=ReadCoverage.COMPLETE,
            write_set=WriteSet(entries=()),
            implementation_generation=1,
            fix_lineage="lineage-10-101",
        )
    )


def _publish(
    repo: Path,
    target: CrossEpicTarget,
    *,
    main_sha: str,
    history_parent_sha: str,
    index_parent_sha: str,
    record: ImplementationEvidenceV2,
    entry_ref_name: str | None = None,
    history_record_digest: str | None = None,
    index_target: CrossEpicTarget | None = None,
) -> tuple[str, str]:
    assert record.digest is not None
    keys = (record.record_id.key,)
    expected_digest = compute_expected_set_digest(keys)
    hist = seal_history_entry(
        ConfirmedHistoryEntry(
            sequence=1,
            publication_generation=1,
            event_kind="parent_integration",
            target=target,
            parent_issue_number=10,
            parent_sha=history_parent_sha,
            main_sha=main_sha,
            expected_record_keys=keys,
            expected_set_digest=expected_digest,
            record_digest=history_record_digest or record.digest,
            previous_history_digest=None,
        )
    )
    assert hist.digest is not None
    hist_oid = append_confirmed_history(hist, expected_head_oid=None, cwd=repo)
    idx = seal_index(
        CrossEpicIndexV2(
            target=index_target or target,
            publication_generation=1,
            main_sha=main_sha,
            parent_shas=((10, index_parent_sha),),
            expected_set_digest=expected_digest,
            history_digest=hist.digest,
            entries=(
                IndexEntryV2(
                    record_id=record.record_id,
                    record_digest=record.digest,
                    ref_name=entry_ref_name or evidence_record_ref(record.record_id),
                ),
            ),
        )
    )
    w = prepare_index_write(idx, expected_oid=None, cwd=repo)
    publish_atomic_ref_updates(
        [
            AtomicRefUpdate(
                f"refs/orchestune/index/{target.target_id}", w.new_commit_oid, None
            )
        ],
        cwd=repo,
    )
    return hist_oid, hist.digest


def test_default_verify_rejects_stale_index_after_main_advances(tmp_path: Path) -> None:
    repo, base, head_a, _head_b = _setup_repo(tmp_path)
    target = CrossEpicTarget(repository="owner/repo", target_ref="refs/heads/main")
    rec = _impl(target, base, head_a)
    write_immutable_evidence_ref(rec, cwd=repo)
    _publish(
        repo,
        target,
        main_sha=base,
        history_parent_sha=head_a,
        index_parent_sha=head_a,
        record=rec,
    )
    # Main advances after publication with implementation-only evidence
    _commit(repo, "later.py", "l = 1\n", "main advances")
    checked = verify_evidence_completeness(target, cwd=repo)
    assert checked.status is CompletenessStatus.EVIDENCE_INCOMPLETE
    assert IncompleteReason.MAIN_HISTORY_MISMATCH in checked.reasons
    assert checked.blocks_subsequent_merge is True


def test_default_verify_rejects_index_parent_sha_mismatch_against_history(
    tmp_path: Path,
) -> None:
    repo, base, head_a, head_b = _setup_repo(tmp_path)
    target = CrossEpicTarget(repository="owner/repo", target_ref="refs/heads/main")
    rec = _impl(target, base, head_a)
    write_immutable_evidence_ref(rec, cwd=repo)
    _publish(
        repo,
        target,
        main_sha=base,
        history_parent_sha=head_a,
        index_parent_sha=head_b,
        record=rec,
    )
    checked = verify_evidence_completeness(target, cwd=repo)
    assert checked.status is CompletenessStatus.EVIDENCE_INCOMPLETE
    assert IncompleteReason.IDENTITY_MISMATCH in checked.reasons
    assert checked.blocks_subsequent_merge is True


def test_default_verify_detects_history_head_rewind_via_stored_gen_refs(
    tmp_path: Path,
) -> None:
    repo, base, head_a, _head_b = _setup_repo(tmp_path)
    target = CrossEpicTarget(repository="owner/repo", target_ref="refs/heads/main")
    rec = _impl(target, base, head_a)
    assert rec.digest is not None
    write_immutable_evidence_ref(rec, cwd=repo)
    hist1_oid, hist1_digest = _publish(
        repo,
        target,
        main_sha=base,
        history_parent_sha=head_a,
        index_parent_sha=head_a,
        record=rec,
    )
    keys = (rec.record_id.key,)
    hist2 = seal_history_entry(
        ConfirmedHistoryEntry(
            sequence=2,
            publication_generation=2,
            event_kind="parent_integration",
            target=target,
            parent_issue_number=10,
            parent_sha=head_a,
            main_sha=base,
            expected_record_keys=keys,
            expected_set_digest=compute_expected_set_digest(keys),
            record_digest=rec.digest,
            previous_history_digest=hist1_digest,
        )
    )
    hist2_oid = append_confirmed_history(hist2, expected_head_oid=hist1_oid, cwd=repo)
    # Rewind history/head back to gen-1 while gen-2 ref remains stored
    publish_atomic_ref_updates(
        [AtomicRefUpdate(history_head_ref(target), hist1_oid, hist2_oid)], cwd=repo
    )
    assert _git(repo, "rev-parse", history_generation_ref(target, 2)) == hist2_oid
    checked = verify_evidence_completeness(target, cwd=repo)
    assert checked.status is CompletenessStatus.EVIDENCE_INCOMPLETE
    assert IncompleteReason.HISTORY_REWIND in checked.reasons


def test_default_verify_rejects_mismatched_index_ref_name(tmp_path: Path) -> None:
    repo, base, head_a, _head_b = _setup_repo(tmp_path)
    target = CrossEpicTarget(repository="owner/repo", target_ref="refs/heads/main")
    rec = _impl(target, base, head_a)
    write_immutable_evidence_ref(rec, cwd=repo)
    _publish(
        repo,
        target,
        main_sha=base,
        history_parent_sha=head_a,
        index_parent_sha=head_a,
        record=rec,
        entry_ref_name="refs/orchestune/evidence/wrong-target/parent-10/attempt-a1/implementation/gen-1",
    )
    checked = verify_evidence_completeness(target, cwd=repo)
    assert checked.status is CompletenessStatus.EVIDENCE_INCOMPLETE
    assert IncompleteReason.IDENTITY_MISMATCH in checked.reasons


def test_default_verify_rejects_cross_target_record_in_index(tmp_path: Path) -> None:
    repo, base, head_a, _head_b = _setup_repo(tmp_path)
    target_main = CrossEpicTarget(repository="owner/repo", target_ref="refs/heads/main")
    target_rel = CrossEpicTarget(
        repository="owner/repo", target_ref="refs/heads/release"
    )
    rec_rel = _impl(target_rel, base, head_a)
    write_immutable_evidence_ref(rec_rel, cwd=repo)
    _publish(
        repo,
        target_main,
        main_sha=base,
        history_parent_sha=head_a,
        index_parent_sha=head_a,
        record=rec_rel,
    )
    checked = verify_evidence_completeness(target_main, cwd=repo)
    assert checked.status is CompletenessStatus.EVIDENCE_INCOMPLETE
    assert IncompleteReason.IDENTITY_MISMATCH in checked.reasons


def test_default_verify_rejects_history_record_digest_mismatch(tmp_path: Path) -> None:
    repo, base, head_a, _head_b = _setup_repo(tmp_path)
    target = CrossEpicTarget(repository="owner/repo", target_ref="refs/heads/main")
    rec = _impl(target, base, head_a)
    write_immutable_evidence_ref(rec, cwd=repo)
    _publish(
        repo,
        target,
        main_sha=base,
        history_parent_sha=head_a,
        index_parent_sha=head_a,
        record=rec,
        history_record_digest="f" * 64,
    )
    checked = verify_evidence_completeness(target, cwd=repo)
    assert checked.status is CompletenessStatus.EVIDENCE_INCOMPLETE
    assert IncompleteReason.DIGEST_MISMATCH in checked.reasons
    assert checked.blocks_subsequent_merge is True


def test_default_verify_rejects_index_target_mismatch_against_history(
    tmp_path: Path,
) -> None:
    repo, base, head_a, _head_b = _setup_repo(tmp_path)
    target_main = CrossEpicTarget(repository="owner/repo", target_ref="refs/heads/main")
    target_rel = CrossEpicTarget(
        repository="owner/repo", target_ref="refs/heads/release"
    )
    rec = _impl(target_main, base, head_a)
    write_immutable_evidence_ref(rec, cwd=repo)
    _publish(
        repo,
        target_main,
        main_sha=base,
        history_parent_sha=head_a,
        index_parent_sha=head_a,
        record=rec,
        index_target=target_rel,
    )
    checked = verify_evidence_completeness(target_main, cwd=repo)
    assert checked.status is CompletenessStatus.EVIDENCE_INCOMPLETE
    assert IncompleteReason.IDENTITY_MISMATCH in checked.reasons
    assert checked.blocks_subsequent_merge is True


def test_default_verify_allows_retired_reader_excluded_from_latest_expected_set(
    tmp_path: Path,
) -> None:
    repo, base, head_a, head_b = _setup_repo(tmp_path)
    target = CrossEpicTarget(repository="owner/repo", target_ref="refs/heads/main")
    rec_a = _impl(target, base, head_a)
    write_immutable_evidence_ref(rec_a, cwd=repo)
    # Gen 1: rec_a is retained and expected
    hist1_oid, hist1_digest = _publish(
        repo,
        target,
        main_sha=base,
        history_parent_sha=head_a,
        index_parent_sha=head_a,
        record=rec_a,
    )
    assert verify_evidence_completeness(target, cwd=repo).status is (
        CompletenessStatus.COMPLETE
    )
    # Gen 2: rec_a is explicitly excluded/retired; new publication replaces expected set with rec_b
    rec_b = seal_cross_epic_record(
        ImplementationEvidenceV2(
            record_id=EvidenceRecordId(
                target=target,
                parent_issue_number=10,
                issue_number=102,
                subtask_id="task-2",
                claim_id="claim-2",
                attempt_id="a2",
                kind=EvidenceRecordKind.IMPLEMENTATION,
                generation=1,
            ),
            parent_branch="parent/issue-10",
            parent_target_sha=base,
            input_base_sha=base,
            snapshot_commits=(base,),
            head_sha=head_b,
            declared_footprint=("b.py",),
            approved_footprint=("b.py",),
            declared_reads=(),
            shared_contracts=(),
            read_evidence_digest=None,
            read_coverage=ReadCoverage.COMPLETE,
            write_set=WriteSet(entries=()),
            implementation_generation=1,
            fix_lineage="lineage-10-102",
        )
    )
    assert rec_b.digest is not None
    write_immutable_evidence_ref(rec_b, cwd=repo)
    keys2 = (rec_b.record_id.key,)
    expected_digest2 = compute_expected_set_digest(keys2)
    hist2 = seal_history_entry(
        ConfirmedHistoryEntry(
            sequence=2,
            publication_generation=2,
            event_kind="parent_integration",
            target=target,
            parent_issue_number=10,
            parent_sha=head_b,
            main_sha=base,
            expected_record_keys=keys2,
            expected_set_digest=expected_digest2,
            record_digest=rec_b.digest,
            previous_history_digest=hist1_digest,
        )
    )
    assert hist2.digest is not None
    append_confirmed_history(hist2, expected_head_oid=hist1_oid, cwd=repo)
    idx_ref = f"refs/orchestune/index/{target.target_id}"
    old_idx_oid = _git(repo, "rev-parse", idx_ref)
    idx2 = seal_index(
        CrossEpicIndexV2(
            target=target,
            publication_generation=2,
            main_sha=base,
            parent_shas=((10, head_b),),
            expected_set_digest=expected_digest2,
            history_digest=hist2.digest,
            entries=(
                IndexEntryV2(
                    record_id=rec_b.record_id,
                    record_digest=rec_b.digest,
                    ref_name=evidence_record_ref(rec_b.record_id),
                ),
            ),
        )
    )
    w2 = prepare_index_write(idx2, expected_oid=old_idx_oid, cwd=repo)
    publish_atomic_ref_updates(
        [AtomicRefUpdate(idx_ref, w2.new_commit_oid, old_idx_oid)], cwd=repo
    )
    checked = verify_evidence_completeness(target, cwd=repo)
    assert checked.status is CompletenessStatus.COMPLETE
    assert checked.allow_downstream_comparison is True
    assert checked.blocks_subsequent_merge is False
