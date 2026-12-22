"""Regression test: distinct integration targets in one repo use distinct evidence refs."""

from __future__ import annotations

from pathlib import Path

from orchestune.infra.git_cli import run_git
from orchestune.read_dependencies.contracts import ReadCoverage
from orchestune.read_dependencies.cross_epic_contracts import (
    CrossEpicTarget,
    EvidenceRecordId,
    EvidenceRecordKind,
    ImplementationEvidenceV2,
    WriteSet,
    evidence_record_ref,
    seal_cross_epic_record,
)
from orchestune.read_dependencies.cross_epic_storage import (
    read_evidence_record,
    write_immutable_evidence_ref,
)


def _git(cwd: Path, *args: str) -> str:
    return run_git(list(args), cwd=cwd).stdout.strip()


def _make_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "C1 Target Test")
    _git(repo, "config", "user.email", "c1@example.invalid")
    (repo / "f.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "f.py")
    _git(repo, "commit", "-m", "base")
    return repo, _git(repo, "rev-parse", "HEAD")


def _impl_for_target(target_ref: str, base_sha: str) -> ImplementationEvidenceV2:
    target = CrossEpicTarget(repository="owner/repo", target_ref=target_ref)
    rid = EvidenceRecordId(
        target=target,
        parent_issue_number=10,
        issue_number=101,
        subtask_id="task-1",
        claim_id="claim-1",
        attempt_id="attempt-1",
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
            head_sha=base_sha,
            declared_footprint=("f.py",),
            approved_footprint=("f.py",),
            declared_reads=(),
            shared_contracts=(),
            read_evidence_digest=None,
            read_coverage=ReadCoverage.COMPLETE,
            write_set=WriteSet(entries=()),
            implementation_generation=1,
            fix_lineage="lineage-10-101",
        )
    )


def test_evidence_ref_separates_targets_in_same_repository(tmp_path: Path) -> None:
    repo, base_sha = _make_repo(tmp_path)
    rec_main = _impl_for_target("refs/heads/main", base_sha)
    rec_rel = _impl_for_target("refs/heads/release", base_sha)
    ref_main = evidence_record_ref(rec_main.record_id)
    ref_rel = evidence_record_ref(rec_rel.record_id)
    assert ref_main != ref_rel
    assert ":" not in ref_main
    assert ":" not in ref_rel
    assert rec_main.record_id.target.target_id in ref_main
    assert rec_rel.record_id.target.target_id in ref_rel

    write_immutable_evidence_ref(rec_main, cwd=repo)
    write_immutable_evidence_ref(rec_rel, cwd=repo)
    assert read_evidence_record(rec_main.record_id, cwd=repo) == rec_main
    assert read_evidence_record(rec_rel.record_id, cwd=repo) == rec_rel
