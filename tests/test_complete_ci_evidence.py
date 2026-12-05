"""Tests for complete CI evidence recording and validation (#1000)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from orchestune.complete.ci_evidence import (
    CI_EVIDENCE_FILENAME,
    CURRENT_SCHEMA_VERSION,
    CiEvidence,
    CiEvidenceError,
    CiEvidenceInvalidError,
    CiEvidenceMismatchError,
    CiEvidenceMissingError,
    CiExecutionError,
    invalidate_ci_evidence,
    record_ci_evidence,
    resolve_evidence_path,
    run_local_ci_if_needed,
    validate_ci_evidence,
)
from orchestune.complete.contracts import CompleteRequest
from tests.complete_ci_evidence_support import make_git_worktree

pytestmark = pytest.mark.integration


@pytest.fixture
def git_worktree(tmp_path: Path) -> Path:
    """Create a temporary git repository simulating a worktree."""
    return make_git_worktree(tmp_path)


class TestCiEvidenceDataclass:
    """Test CiEvidence dataclass creation, validation, and JSON serialization."""

    def test_construction_and_defaults(self):
        ev = CiEvidence(
            head_sha="a" * 40,
            base_sha="b" * 40,
            succeeded=True,
            schema_version=CURRENT_SCHEMA_VERSION,
            ci_definition_digest="c" * 64,
            lockfile_digest="d" * 64,
            os="Linux",
            architecture="x86_64",
            python_version="CPython 3.13.0",
            started_at="2026-09-24T12:00:00Z",
            completed_at="2026-09-24T12:01:00Z",
            exit_code=0,
            status="passed",
        )
        assert (ev.head_sha, ev.base_sha) == ("a" * 40, "b" * 40)
        assert ev.succeeded is True
        assert ev.schema_version == CURRENT_SCHEMA_VERSION
        assert ev.exit_code == 0
        assert ev.status == "passed"

    def test_to_and_from_dict_roundtrip(self):
        ev = CiEvidence(
            head_sha="a" * 40,
            base_sha="b" * 40,
            succeeded=True,
            schema_version=CURRENT_SCHEMA_VERSION,
            ci_definition_digest="c" * 64,
            lockfile_digest="d" * 64,
            os="Linux",
            architecture="x86_64",
            python_version="CPython 3.13.0",
            started_at="2026-09-24T12:00:00Z",
            completed_at="2026-09-24T12:01:00Z",
            exit_code=0,
            status="passed",
        )
        data = ev.to_dict()
        assert isinstance(data, dict)
        assert data["schema_version"] == CURRENT_SCHEMA_VERSION
        assert data["exit_code"] == 0
        assert data["status"] == "passed"
        assert data["succeeded"] is True

        restored = CiEvidence.from_dict(data)
        assert restored == ev

    def test_from_dict_rejects_unknown_schema(self):
        data = {
            "schema_version": 999,
            "head_sha": "a" * 40,
            "base_sha": "b" * 40,
            "succeeded": True,
            "ci_definition_digest": "c" * 64,
            "lockfile_digest": "d" * 64,
            "os": "Linux",
            "architecture": "x86_64",
            "python_version": "CPython 3.13.0",
            "started_at": "2026-09-24T12:00:00Z",
            "completed_at": "2026-09-24T12:01:00Z",
            "exit_code": 0,
            "status": "passed",
        }
        with pytest.raises(CiEvidenceInvalidError, match="schema version"):
            CiEvidence.from_dict(data)

    def test_from_dict_rejects_missing_or_failed_status(self):
        base_data = dict(
            CiEvidence(
                head_sha="a" * 40,
                base_sha="b" * 40,
                succeeded=True,
                ci_definition_digest="c" * 64,
                lockfile_digest="d" * 64,
                os="Linux",
                architecture="x86_64",
                python_version="CPython 3.13.0",
                started_at="2026-09-24T12:00:00Z",
                completed_at="2026-09-24T12:01:00Z",
                tree_sha="e" * 40,
            ).to_dict()
        )

        # Failed exit code
        failed_exit = dict(base_data, exit_code=1)
        with pytest.raises(CiEvidenceInvalidError, match="exit code"):
            CiEvidence.from_dict(failed_exit)

        # succeeded is False
        failed_succeeded = dict(base_data, succeeded=False)
        with pytest.raises(CiEvidenceInvalidError, match="succeeded"):
            CiEvidence.from_dict(failed_succeeded)

        # status is not passed/success
        invalid_status = dict(base_data, status="failed")
        with pytest.raises(CiEvidenceInvalidError, match="status"):
            CiEvidence.from_dict(invalid_status)

        # Missing required field
        missing_sha = dict(base_data)
        del missing_sha["head_sha"]
        with pytest.raises(CiEvidenceInvalidError, match="head_sha"):
            CiEvidence.from_dict(missing_sha)


class TestEvidenceStorageAndAtomicRename:
    """Test resolution of evidence path, invalidation, and atomic persistence."""

    def test_evidence_stored_outside_worktree_tracking_area(self, git_worktree: Path):
        ev_path = resolve_evidence_path(git_worktree)
        # Should be inside .orchestune/ci
        assert ev_path == git_worktree / ".orchestune" / "ci" / CI_EVIDENCE_FILENAME
        assert ev_path.name == CI_EVIDENCE_FILENAME

        # Record evidence
        record_ci_evidence(
            worktree_root=git_worktree,
            started_at="2026-09-24T12:00:00Z",
            exit_code=0,
        )

        assert ev_path.is_file()

        # git status must remain clean
        res = subprocess.run(
            ["git", "status", "--porcelain=v1", "--untracked-files=all"],
            cwd=git_worktree,
            capture_output=True,
            text=True,
            check=True,
        )
        assert res.stdout.strip() == "", "Evidence file must not appear in git status"

    def test_concurrent_worktrees_have_isolated_evidence(
        self, git_worktree: Path, tmp_path: Path
    ):
        """Issue #1049: Concurrent worktrees do not share or overwrite each other's evidence."""
        wt1 = tmp_path / "wt1"
        wt2 = tmp_path / "wt2"
        subprocess.run(
            ["git", "worktree", "add", str(wt1), "-b", "branch-wt1"],
            cwd=git_worktree,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "worktree", "add", str(wt2), "-b", "branch-wt2"],
            cwd=git_worktree,
            check=True,
            capture_output=True,
        )

        ev_path1 = resolve_evidence_path(wt1)
        ev_path2 = resolve_evidence_path(wt2)
        assert ev_path1 != ev_path2
        assert ev_path1 == wt1 / ".orchestune" / "ci" / CI_EVIDENCE_FILENAME
        assert ev_path2 == wt2 / ".orchestune" / "ci" / CI_EVIDENCE_FILENAME

        record_ci_evidence(
            worktree_root=wt1,
            started_at="2026-09-24T12:00:00Z",
            exit_code=0,
        )
        assert ev_path1.is_file()
        assert not ev_path2.exists()

    def test_legacy_git_evidence_not_reused_without_new_ci(self, git_worktree: Path):
        """Issue #1049: Legacy evidence under .git is not reused by default path."""
        legacy_path = git_worktree / ".git" / CI_EVIDENCE_FILENAME
        legacy_path.write_text("{}", encoding="utf-8")
        req = CompleteRequest.done(issue_number=1049, pr=1, worktree_root=git_worktree)
        with pytest.raises(CiEvidenceMissingError, match="No CI evidence found"):
            validate_ci_evidence(req)

    def test_evidence_storage_fails_with_clear_error_when_storage_not_writable(
        self, git_worktree: Path, tmp_path: Path
    ):
        """Issue #1049: When evidence storage directory is not writable, fails with clear error."""
        non_writable_dir = tmp_path / "ro_storage"
        non_writable_dir.mkdir()
        ro_evidence = non_writable_dir / "sub" / CI_EVIDENCE_FILENAME
        with patch.dict(os.environ, {"ORCHESTUNE_CI_EVIDENCE_PATH": str(ro_evidence)}):
            with patch("os.replace", side_effect=OSError("Permission denied")):
                with pytest.raises(
                    CiEvidenceError, match="Failed to persist CI evidence"
                ):
                    record_ci_evidence(
                        worktree_root=git_worktree,
                        started_at="2026-09-24T12:00:00Z",
                        exit_code=0,
                    )
        tmp_files = list(ro_evidence.parent.glob(f"{CI_EVIDENCE_FILENAME}.tmp.*"))
        assert len(tmp_files) == 0

    def test_evidence_storage_succeeds_when_git_dir_is_read_only(
        self, git_worktree: Path, tmp_path: Path
    ):
        """Issue #1049: evidence invalidation, recording, and validation must succeed

        even when git metadata directory (e.g. .git/worktrees/<name>) is read-only.
        """
        linked_wt = tmp_path / "linked_wt"
        subprocess.run(
            ["git", "worktree", "add", str(linked_wt), "-b", "linked-branch"],
            cwd=git_worktree,
            check=True,
            capture_output=True,
        )
        (linked_wt / ".gitignore").write_text(".orchestune/ci/\n", encoding="utf-8")
        gitdir_content = (linked_wt / ".git").read_text(encoding="utf-8").strip()
        assert gitdir_content.startswith("gitdir:")
        gitdir_rel = gitdir_content.split("gitdir:", 1)[1].strip()
        gitdir_path = Path(gitdir_rel)
        if not gitdir_path.is_absolute():
            gitdir_path = (linked_wt / gitdir_path).resolve()

        if hasattr(os, "geteuid") and os.geteuid() == 0:
            pytest.skip(
                "Root user bypasses DAC permission checks for read-only directory"
            )

        original_mode = gitdir_path.stat().st_mode
        try:
            os.chmod(gitdir_path, 0o555)
            # Verify that gitdir genuinely blocks raw writes before trusting reproducer
            probe_file = gitdir_path / "probe.tmp"
            try:
                probe_file.write_text("probe", encoding="utf-8")
                probe_file.unlink(missing_ok=True)
                is_read_only = False
            except OSError:
                is_read_only = True

            if not is_read_only:
                pytest.skip(
                    "Filesystem does not enforce DAC read-only permissions in this environment"
                )

            ev = record_ci_evidence(
                worktree_root=linked_wt,
                started_at="2026-09-24T12:00:00Z",
                exit_code=0,
            )
            assert ev.succeeded is True
            req = CompleteRequest.done(issue_number=1049, pr=1, worktree_root=linked_wt)
            validated = validate_ci_evidence(req)
            assert validated.succeeded is True
            assert (
                resolve_evidence_path(linked_wt)
                == linked_wt / ".orchestune" / "ci" / CI_EVIDENCE_FILENAME
            )
        finally:
            os.chmod(gitdir_path, original_mode)

    def test_invalidate_removes_old_evidence_and_temp_files(self, git_worktree: Path):
        ev_path = resolve_evidence_path(git_worktree)
        ev_path.parent.mkdir(parents=True, exist_ok=True)
        ev_path.write_text("{}", encoding="utf-8")

        temp_file = ev_path.with_name(f"{CI_EVIDENCE_FILENAME}.tmp.12345.xyz")
        temp_file.write_text("partial", encoding="utf-8")

        assert ev_path.exists()
        assert temp_file.exists()

        invalidate_ci_evidence(git_worktree)

        assert not ev_path.exists()
        assert not temp_file.exists()

    def test_atomic_rename_ensures_no_partial_write(self, git_worktree: Path):
        record_ci_evidence(
            worktree_root=git_worktree,
            started_at="2026-09-24T12:00:00Z",
            exit_code=0,
        )
        ev_path = resolve_evidence_path(git_worktree)
        assert ev_path.is_file()
        content = json.loads(ev_path.read_text(encoding="utf-8"))
        assert content["succeeded"] is True
        assert content["exit_code"] == 0

        # No residual .tmp files
        tmp_files = list(ev_path.parent.glob(f"{CI_EVIDENCE_FILENAME}.tmp.*"))
        assert len(tmp_files) == 0


class TestValidateCiEvidence:
    """Test validation of CI evidence against worktree state and acceptance criteria."""

    def test_validate_succeeds_when_matching(self, git_worktree: Path):
        record_ci_evidence(
            worktree_root=git_worktree,
            started_at="2026-09-24T12:00:00Z",
            exit_code=0,
        )
        req = CompleteRequest.done(
            issue_number=1000, pr=100, worktree_root=git_worktree
        )
        ev = validate_ci_evidence(req)
        assert ev.succeeded is True
        assert ev.exit_code == 0

    def test_validate_rejects_missing_evidence(self, git_worktree: Path):
        invalidate_ci_evidence(git_worktree)
        req = CompleteRequest.done(
            issue_number=1000, pr=100, worktree_root=git_worktree
        )
        with pytest.raises(CiEvidenceMissingError, match="No CI evidence found"):
            validate_ci_evidence(req)

    def test_validate_rejects_corrupted_json(self, git_worktree: Path):
        ev_path = resolve_evidence_path(git_worktree)
        ev_path.parent.mkdir(parents=True, exist_ok=True)
        ev_path.write_text("{corrupted json", encoding="utf-8")

        req = CompleteRequest.done(
            issue_number=1000, pr=100, worktree_root=git_worktree
        )
        with pytest.raises(CiEvidenceInvalidError, match="Corrupt"):
            validate_ci_evidence(req)

    def test_validate_rejects_head_sha_mismatch(self, git_worktree: Path):
        record_ci_evidence(
            worktree_root=git_worktree,
            started_at="2026-09-24T12:00:00Z",
            exit_code=0,
        )
        # Create a new commit to advance HEAD
        (git_worktree / "file.txt").write_text("updated\n", encoding="utf-8")
        subprocess.run(
            ["git", "commit", "-am", "new commit"],
            cwd=git_worktree,
            check=True,
            capture_output=True,
        )

        req = CompleteRequest.done(
            issue_number=1000, pr=100, worktree_root=git_worktree
        )
        with pytest.raises(CiEvidenceMismatchError, match="HEAD SHA mismatch"):
            validate_ci_evidence(req)

    def test_validate_accepts_evidence_when_base_advances(self, git_worktree: Path):
        # Create a base branch with an initial commit
        subprocess.run(
            ["git", "branch", "parent/issue-894", "HEAD"], cwd=git_worktree, check=True
        )
        record_ci_evidence(
            worktree_root=git_worktree,
            started_at="2026-09-24T12:00:00Z",
            exit_code=0,
        )

        # Advance parent/issue-894 with a new commit (simulate base advancing)
        subprocess.run(
            ["git", "checkout", "parent/issue-894"],
            cwd=git_worktree,
            check=True,
            capture_output=True,
        )
        (git_worktree / "base_file.txt").write_text("base update\n", encoding="utf-8")
        subprocess.run(["git", "add", "base_file.txt"], cwd=git_worktree, check=True)
        subprocess.run(
            ["git", "commit", "-m", "advance base"],
            cwd=git_worktree,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "checkout", "main"],
            cwd=git_worktree,
            check=True,
            capture_output=True,
        )

        req = CompleteRequest.done(
            issue_number=1000, pr=100, worktree_root=git_worktree
        )
        # HEAD and tree are unchanged, so the evidence still covers what CI tested.
        ev = validate_ci_evidence(req)
        assert ev.succeeded is True
        # A sibling merge into the base must not force a full CI rerun (#1047).
        ev = run_local_ci_if_needed(req, ci_command=["false"])
        assert ev.succeeded is True

    def test_validate_rejects_ci_definition_mismatch(self, git_worktree: Path):
        ev_obj = record_ci_evidence(
            worktree_root=git_worktree,
            started_at="2026-09-24T12:00:00Z",
            exit_code=0,
        )
        ev_path = resolve_evidence_path(git_worktree)
        data = ev_obj.to_dict()
        data["ci_definition_digest"] = "0" * 64
        ev_path.write_text(json.dumps(data), encoding="utf-8")

        req = CompleteRequest.done(
            issue_number=1000, pr=100, worktree_root=git_worktree
        )
        with pytest.raises(
            CiEvidenceMismatchError, match="CI definition digest mismatch"
        ):
            validate_ci_evidence(req)

    def test_validate_rejects_lockfile_mismatch(self, git_worktree: Path):
        ev_obj = record_ci_evidence(
            worktree_root=git_worktree,
            started_at="2026-09-24T12:00:00Z",
            exit_code=0,
        )
        ev_path = resolve_evidence_path(git_worktree)
        data = ev_obj.to_dict()
        data["lockfile_digest"] = "0" * 64
        ev_path.write_text(json.dumps(data), encoding="utf-8")

        req = CompleteRequest.done(
            issue_number=1000, pr=100, worktree_root=git_worktree
        )
        with pytest.raises(CiEvidenceMismatchError, match="Lockfile digest mismatch"):
            validate_ci_evidence(req)

    def test_validate_rejects_dirty_worktree(self, git_worktree: Path):
        record_ci_evidence(
            worktree_root=git_worktree,
            started_at="2026-09-24T12:00:00Z",
            exit_code=0,
        )
        (git_worktree / "uncommitted.txt").write_text("uncommitted\n", encoding="utf-8")
        req = CompleteRequest.done(
            issue_number=1000, pr=100, worktree_root=git_worktree
        )
        with pytest.raises(
            CiEvidenceMismatchError, match="Worktree has uncommitted changes"
        ):
            validate_ci_evidence(req)

    def test_validate_rejects_evidence_recorded_from_dirty_worktree(
        self, git_worktree: Path
    ):
        (git_worktree / "uncommitted.txt").write_text("uncommitted\n", encoding="utf-8")
        record_ci_evidence(
            worktree_root=git_worktree,
            started_at="2026-09-24T12:00:00Z",
            exit_code=0,
        )
        # Discard uncommitted changes to make current worktree clean
        (git_worktree / "uncommitted.txt").unlink()
        req = CompleteRequest.done(
            issue_number=1000, pr=100, worktree_root=git_worktree
        )
        with pytest.raises(
            CiEvidenceMismatchError, match="recorded from a dirty worktree"
        ):
            validate_ci_evidence(req)

    def test_validate_rejects_tree_sha_mismatch(self, git_worktree: Path):
        ev_obj = record_ci_evidence(
            worktree_root=git_worktree,
            started_at="2026-09-24T12:00:00Z",
            exit_code=0,
        )
        ev_path = resolve_evidence_path(git_worktree)
        data = ev_obj.to_dict()
        data["tree_sha"] = "0" * 40
        ev_path.write_text(json.dumps(data), encoding="utf-8")

        req = CompleteRequest.done(
            issue_number=1000, pr=100, worktree_root=git_worktree
        )
        with pytest.raises(CiEvidenceMismatchError, match="Tree SHA mismatch"):
            validate_ci_evidence(req)

    def test_validate_rejects_environment_mismatch(self, git_worktree: Path):
        ev_obj = record_ci_evidence(
            worktree_root=git_worktree,
            started_at="2026-09-24T12:00:00Z",
            exit_code=0,
        )
        # Tamper OS in evidence
        ev_path = resolve_evidence_path(git_worktree)
        data = ev_obj.to_dict()
        data["os"] = "NonExistentOS"
        ev_path.write_text(json.dumps(data), encoding="utf-8")

        req = CompleteRequest.done(
            issue_number=1000, pr=100, worktree_root=git_worktree
        )
        with pytest.raises(CiEvidenceMismatchError, match="environment mismatch"):
            validate_ci_evidence(req)


class TestRunLocalCiIfNeeded:
    """Test run_local_ci_if_needed behavior, dry-run safety, and execution rules."""

    def test_reuses_valid_evidence_without_rerun(self, git_worktree: Path):
        record_ci_evidence(
            worktree_root=git_worktree,
            started_at="2026-09-24T12:00:00Z",
            exit_code=0,
        )
        req = CompleteRequest.done(
            issue_number=1000, pr=100, worktree_root=git_worktree
        )

        # Mock runner command that fails if called
        ev = run_local_ci_if_needed(req, ci_command=["false"])
        assert ev.succeeded is True

    def test_reruns_ci_on_missing_or_mismatched_evidence(self, git_worktree: Path):
        invalidate_ci_evidence(git_worktree)
        req = CompleteRequest.done(
            issue_number=1000, pr=100, worktree_root=git_worktree
        )

        # Provide a mock CI command that records evidence
        mock_cmd = [
            sys.executable,
            "-c",
            "from orchestune.complete.ci_evidence import record_ci_evidence; "
            "record_ci_evidence(worktree_root='.', exit_code=0)",
        ]
        ev = run_local_ci_if_needed(req, ci_command=mock_cmd)
        assert ev.succeeded is True
        assert ev.exit_code == 0

    def test_ci_failure_raises_and_rejects_done(self, git_worktree: Path):
        invalidate_ci_evidence(git_worktree)
        req = CompleteRequest.done(
            issue_number=1000, pr=100, worktree_root=git_worktree
        )

        # CI command that fails
        failing_cmd = [sys.executable, "-c", "import sys; sys.exit(2)"]
        with pytest.raises(CiExecutionError, match="Local CI execution failed"):
            run_local_ci_if_needed(req, ci_command=failing_cmd)

    def test_dry_run_never_executes_ci_and_only_reads(self, git_worktree: Path):
        invalidate_ci_evidence(git_worktree)
        req = CompleteRequest.done(
            issue_number=1000, pr=100, worktree_root=git_worktree, dry_run=True
        )

        # Must not run CI command
        with pytest.raises(CiEvidenceMissingError):
            run_local_ci_if_needed(req, ci_command=["touch", "should_not_run"])

        assert not (git_worktree / "should_not_run").exists()

    def test_not_needed_and_blocked_do_not_run_ci(self, git_worktree: Path):
        # not-needed request
        req_nn = CompleteRequest.not_needed(
            issue_number=1000, worktree_root=git_worktree
        )
        with pytest.raises(ValueError, match="not applicable"):
            run_local_ci_if_needed(req_nn, ci_command=["touch", "should_not_run_nn"])

        assert not (git_worktree / "should_not_run_nn").exists()

        # blocked request
        req_bl = CompleteRequest.blocked(
            issue_number=1000, reason="some-reason", worktree_root=git_worktree
        )
        with pytest.raises(ValueError, match="not applicable"):
            run_local_ci_if_needed(req_bl, ci_command=["touch", "should_not_run_bl"])

        assert not (git_worktree / "should_not_run_bl").exists()


class TestCliEntrypoint:
    """Test python -m orchestune.complete.ci_evidence CLI commands."""

    def test_cli_invalidate_and_record(self, git_worktree: Path):
        # 1. Invalidate
        res_inv = subprocess.run(
            [
                sys.executable,
                "-m",
                "orchestune.complete.ci_evidence",
                "invalidate",
                "--worktree",
                str(git_worktree),
            ],
            capture_output=True,
            text=True,
        )
        assert res_inv.returncode == 0

        # 2. Record
        res_rec = subprocess.run(
            [
                sys.executable,
                "-m",
                "orchestune.complete.ci_evidence",
                "record",
                "--worktree",
                str(git_worktree),
                "--started-at",
                "2026-09-24T12:00:00Z",
                "--exit-code",
                "0",
            ],
            capture_output=True,
            text=True,
        )
        assert res_rec.returncode == 0

        ev_path = resolve_evidence_path(git_worktree)
        assert ev_path.is_file()
        data = json.loads(ev_path.read_text(encoding="utf-8"))
        assert data["exit_code"] == 0
        assert data["succeeded"] is True


class TestRunnerScriptsEvidenceHook:
    """Verify local-ci.sh and local-ci.ps1 include evidence invalidation and recording."""

    def test_local_ci_sh_invokes_ci_evidence(self):
        script = Path("scripts/local-ci.sh").read_text(encoding="utf-8")
        assert "orchestune.complete.ci_evidence invalidate" in script
        assert "orchestune.complete.ci_evidence record" in script

    def test_local_ci_ps1_invokes_ci_evidence(self):
        script = Path("scripts/local-ci.ps1").read_text(encoding="utf-8")
        assert "orchestune.complete.ci_evidence invalidate" in script
        assert "orchestune.complete.ci_evidence record" in script
