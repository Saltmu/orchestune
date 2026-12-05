"""Tests for CI evidence v2 schema invariants and fast/full modes (#2012)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from orchestune.complete.ci_evidence import (
    CI_MODE_FAST,
    CI_MODE_FULL,
    CURRENT_SCHEMA_VERSION,
    CiEvidence,
    CiEvidenceInvalidError,
    CiEvidenceMismatchError,
    CiRecordOptions,
    CiSelectionBasis,
    compute_ci_definition_digest,
    record_ci_evidence,
    validate_ci_evidence,
)
from orchestune.complete.ci_evidence import (
    main as ci_main,
)
from orchestune.complete.contracts import CompleteRequest

pytestmark = pytest.mark.integration


@pytest.fixture
def git_worktree(tmp_path: Path) -> Path:
    """Create a temporary git repository simulating a worktree."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "test@test.com"], cwd=repo, check=True
    )
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    scripts_dir = repo / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "local-ci.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (scripts_dir / "local-ci.ps1").write_text("exit 0\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        "[project]\nname = 'test'\nversion = '0.1.0'\n", encoding="utf-8"
    )
    (repo / "uv.lock").write_text("lockfile content\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".orchestune/ci/\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        ["git", "commit", "-m", "initial commit"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    return repo


class TestCiEvidenceV2SchemaAndModes:
    """Tests for v2 schema invariants, fast/full validation, and CLI recording."""

    @staticmethod
    def _valid_v2_payload(**overrides: object) -> dict[str, object]:
        payload: dict[str, object] = {
            "schema_version": CURRENT_SCHEMA_VERSION,
            "head_sha": "a" * 40,
            "base_sha": "b" * 40,
            "succeeded": True,
            "ci_definition_digest": "c" * 64,
            "lockfile_digest": "d" * 64,
            "os": "Linux",
            "architecture": "x86_64",
            "python_version": "CPython 3.12.0",
            "started_at": "2026-12-01T12:00:00Z",
            "completed_at": "2026-12-01T12:01:00Z",
            "exit_code": 0,
            "status": "passed",
            "worktree_clean": True,
            "tree_sha": "e" * 40,
            "ci_mode": CI_MODE_FULL,
            "coverage_enforced": True,
            "quint_executed": True,
            "selection_basis": None,
        }
        payload.update(overrides)
        return payload

    def test_from_dict_rejects_v1_schema(self) -> None:
        v1_data = self._valid_v2_payload(schema_version=1)
        with pytest.raises(CiEvidenceInvalidError, match="schema version"):
            CiEvidence.from_dict(v1_data)

    @pytest.mark.parametrize(
        "field_name",
        ["coverage_enforced", "quint_executed"],
    )
    def test_full_mode_rejects_disabled_gates(self, field_name: str) -> None:
        bad = self._valid_v2_payload(ci_mode=CI_MODE_FULL, **{field_name: False})
        with pytest.raises(CiEvidenceInvalidError, match=field_name):
            CiEvidence.from_dict(bad)

    def test_fast_mode_rejects_missing_or_invalid_selection_basis(self) -> None:
        missing = self._valid_v2_payload(
            ci_mode=CI_MODE_FAST,
            coverage_enforced=False,
            quint_executed=False,
            selection_basis=None,
        )
        with pytest.raises(CiEvidenceInvalidError, match="selection_basis"):
            CiEvidence.from_dict(missing)

        bad_count = self._valid_v2_payload(
            ci_mode=CI_MODE_FAST,
            coverage_enforced=False,
            quint_executed=False,
            selection_basis={
                "base_sha": "b" * 40,
                "changed_files_digest": "f" * 64,
                "fallback_to_full": False,
                "selected_test_count": -1,
                "contract_suite_count": 5,
            },
        )
        with pytest.raises(CiEvidenceInvalidError, match="selected_test_count"):
            CiEvidence.from_dict(bad_count)

    def test_validate_ci_evidence_rejects_fast_by_default_and_allows_when_opted_in(
        self, git_worktree: Path
    ) -> None:
        basis: CiSelectionBasis = {
            "base_sha": "b" * 40,
            "changed_files_digest": "f" * 64,
            "fallback_to_full": False,
            "selected_test_count": 3,
            "contract_suite_count": 4,
        }
        record_ci_evidence(
            worktree_root=git_worktree,
            options=CiRecordOptions(
                ci_mode=CI_MODE_FAST,
                coverage_enforced=False,
                quint_executed=False,
                selection_basis=basis,
            ),
        )
        req = CompleteRequest(
            issue_number=2012, result="done", worktree_root=git_worktree
        )
        with pytest.raises(CiEvidenceMismatchError, match="fast"):
            validate_ci_evidence(req)
        ev = validate_ci_evidence(req, allow_fast=True)
        assert ev.ci_mode == CI_MODE_FAST
        assert ev.coverage_enforced is False
        assert ev.quint_executed is False
        assert ev.selection_basis == basis

    def test_cli_record_fast_mode_roundtrip(
        self, git_worktree: Path, tmp_path: Path
    ) -> None:
        basis = {
            "base_sha": "b" * 40,
            "changed_files_digest": "f" * 64,
            "fallback_to_full": False,
            "selected_test_count": 2,
            "contract_suite_count": 4,
        }
        basis_file = tmp_path / "basis.json"
        basis_file.write_text(json.dumps(basis), encoding="utf-8")
        ci_main(
            [
                "record",
                "--worktree",
                str(git_worktree),
                "--ci-mode",
                "fast",
                "--no-coverage-enforced",
                "--no-quint-executed",
                "--selection-basis-json",
                f"@{basis_file}",
            ]
        )
        req = CompleteRequest(
            issue_number=2012, result="done", worktree_root=git_worktree
        )
        ev = validate_ci_evidence(req, allow_fast=True)
        assert ev.ci_mode == CI_MODE_FAST
        assert ev.selection_basis == basis

        with pytest.raises(
            CiEvidenceInvalidError, match="Invalid selection-basis JSON"
        ):
            ci_main(
                [
                    "record",
                    "--worktree",
                    str(git_worktree),
                    "--ci-mode",
                    "fast",
                    "--no-coverage-enforced",
                    "--no-quint-executed",
                    "--selection-basis-json",
                    "{broken",
                ]
            )

    def test_compute_ci_definition_digest_tracks_select_impacted_tests(
        self, git_worktree: Path
    ) -> None:
        d_before = compute_ci_definition_digest(git_worktree)
        selector = git_worktree / "scripts" / "select_impacted_tests.py"
        selector.write_text("print('v1')\n", encoding="utf-8")
        d_after = compute_ci_definition_digest(git_worktree)
        assert d_before != d_after
        selector.write_text("print('v2')\n", encoding="utf-8")
        assert compute_ci_definition_digest(git_worktree) != d_after

    def test_failed_record_overwrites_prior_passing_evidence(
        self, git_worktree: Path
    ) -> None:
        record_ci_evidence(worktree_root=git_worktree, exit_code=0)
        req = CompleteRequest(
            issue_number=2012, result="done", worktree_root=git_worktree
        )
        assert validate_ci_evidence(req).succeeded is True

        record_ci_evidence(worktree_root=git_worktree, exit_code=1)
        with pytest.raises(CiEvidenceInvalidError, match="exit code"):
            validate_ci_evidence(req)
