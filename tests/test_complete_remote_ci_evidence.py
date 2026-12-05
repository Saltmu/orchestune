"""Tests for remote CI completion evidence mode (#1980)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock

import pytest

from orchestune.complete import service as complete_service
from orchestune.complete.ci_evidence import (
    CI_MODE_FAST,
    CiEvidenceError,
    CiEvidenceInvalidError,
    CiEvidenceMismatchError,
    CiEvidenceMissingError,
    CiRecordOptions,
    record_ci_evidence,
    validate_remote_ci_evidence,
)
from orchestune.complete.contracts import CompleteRequest
from orchestune.complete.service import _resolve_ci_evidence
from orchestune.config_contracts import ConfigError
from orchestune.config_schema import (
    VALID_CI_EVIDENCE_SOURCES,
    parse_required_ci_checks,
    validate_toml_config,
)
from orchestune.forge.pr_merge_state import GitHubPullRequestMergeStateMixin
from orchestune.models import CommitCheck

pytestmark = pytest.mark.integration


def _init_git_repo(path: Path, toml_content: str | None = None) -> str:
    subprocess.run(
        ["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=path, check=True
    )
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=path, check=True)
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    (path / ".gitignore").write_text(".orchestune/\n", encoding="utf-8")
    if toml_content is not None:
        (path / "orchestune.toml").write_text(toml_content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True
    )
    res = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _request(
    worktree: Path, *, pr_number: int = 42, dry_run: bool = False
) -> CompleteRequest:
    return CompleteRequest.done(
        issue_number=1980,
        pr=pr_number,
        worktree_root=worktree,
        dry_run=dry_run,
    )


def _check(
    name: str, *, completed: bool = True, conclusion: str = "success"
) -> CommitCheck:
    return CommitCheck(
        name=name,
        kind="check_run",
        completed=completed,
        conclusion=conclusion,
        url="",
    )


class _DummyMergeState(GitHubPullRequestMergeStateMixin):
    def __init__(self, runner):
        self._run = runner


class TestConfigSchemaRemoteCi:
    @pytest.mark.parametrize("source", sorted(VALID_CI_EVIDENCE_SOURCES))
    def test_accepts_valid_ci_evidence_source(self, source: str) -> None:
        validated = validate_toml_config({"ci-evidence-source": source})
        assert validated["ci_evidence_source"] == source

    @pytest.mark.parametrize("bad_value", ["cloud", "", 123, True])
    def test_rejects_invalid_ci_evidence_source(self, bad_value: object) -> None:
        with pytest.raises(ConfigError, match="ci-evidence-source"):
            validate_toml_config({"ci-evidence-source": bad_value})

    def test_accepts_required_ci_checks_and_deduplicates(self) -> None:
        validated = validate_toml_config(
            {
                "required-ci-checks": [
                    "ci (ubuntu-latest)",
                    "ci (windows-latest)",
                    "ci (ubuntu-latest)",
                ]
            }
        )
        assert validated["required_ci_checks"] == [
            "ci (ubuntu-latest)",
            "ci (windows-latest)",
        ]
        assert parse_required_ci_checks([]) == ()

    @pytest.mark.parametrize("bad_value", ["ci", [123], [""], ["   "]])
    def test_rejects_invalid_required_ci_checks(self, bad_value: object) -> None:
        with pytest.raises(ConfigError, match="required-ci-checks"):
            validate_toml_config({"required-ci-checks": bad_value})


class TestListRequiredStatusChecks:
    def test_reads_contexts_and_checks_deduplicated(self) -> None:
        payload = json.dumps(
            {
                "contexts": ["ci (ubuntu-latest)"],
                "checks": [
                    {"context": "ci (ubuntu-latest)"},
                    {"context": "ci (windows-latest)"},
                ],
            }
        )
        forge = _DummyMergeState(lambda args: payload)
        assert forge.list_required_status_checks("main") == (
            "ci (ubuntu-latest)",
            "ci (windows-latest)",
        )

    def test_returns_empty_on_404(self) -> None:
        def _raise_404(args):
            raise subprocess.CalledProcessError(1, args, stderr="HTTP 404: Not Found")

        forge = _DummyMergeState(_raise_404)
        assert forge.list_required_status_checks("main") == ()

    def test_raises_on_non_404_error(self) -> None:
        def _raise_403(args):
            raise subprocess.CalledProcessError(1, args, stderr="HTTP 403: Forbidden")

        forge = _DummyMergeState(_raise_403)
        with pytest.raises(subprocess.CalledProcessError):
            forge.list_required_status_checks("main")


class TestValidateRemoteCiEvidence:
    def test_passes_when_all_required_checks_succeed_even_with_skipped_optional(
        self, tmp_path: Path
    ) -> None:
        head = _init_git_repo(tmp_path)
        checks = (
            _check("ci (ubuntu-latest)"),
            _check("ci (windows-latest)"),
            _check("CodeQL", conclusion="skipped"),
        )
        evidence = validate_remote_ci_evidence(
            _request(tmp_path),
            pr_head_sha=head,
            commit_checks=checks,
            required_checks=("ci (ubuntu-latest)", "ci (windows-latest)"),
        )
        assert evidence.succeeded is True
        assert evidence.head_sha == head
        assert evidence.os == "remote"

    def test_rejects_head_sha_mismatch(self, tmp_path: Path) -> None:
        _init_git_repo(tmp_path)
        with pytest.raises(CiEvidenceMismatchError, match="HEAD SHA mismatch"):
            validate_remote_ci_evidence(
                _request(tmp_path),
                pr_head_sha="0" * 40,
                commit_checks=(_check("ci (ubuntu-latest)"),),
                required_checks=("ci (ubuntu-latest)",),
            )

    def test_rejects_empty_required_checks(self, tmp_path: Path) -> None:
        head = _init_git_repo(tmp_path)
        with pytest.raises(
            CiEvidenceMissingError, match="No required remote CI checks"
        ):
            validate_remote_ci_evidence(
                _request(tmp_path),
                pr_head_sha=head,
                commit_checks=(_check("ci (ubuntu-latest)"),),
                required_checks=(),
            )

    def test_rejects_missing_required_check(self, tmp_path: Path) -> None:
        head = _init_git_repo(tmp_path)
        with pytest.raises(CiEvidenceMissingError, match="ci \\(windows-latest\\)"):
            validate_remote_ci_evidence(
                _request(tmp_path),
                pr_head_sha=head,
                commit_checks=(_check("ci (ubuntu-latest)"),),
                required_checks=("ci (ubuntu-latest)", "ci (windows-latest)"),
            )

    @pytest.mark.parametrize(
        ("completed", "conclusion"),
        [
            (False, ""),
            (True, "skipped"),
            (True, "neutral"),
            (True, "failure"),
            (True, "cancelled"),
        ],
    )
    def test_rejects_incomplete_or_non_success_required_check(
        self, tmp_path: Path, completed: bool, conclusion: str
    ) -> None:
        head = _init_git_repo(tmp_path)
        with pytest.raises(CiEvidenceInvalidError, match="ci \\(ubuntu-latest\\)"):
            validate_remote_ci_evidence(
                _request(tmp_path),
                pr_head_sha=head,
                commit_checks=(
                    _check(
                        "ci (ubuntu-latest)", completed=completed, conclusion=conclusion
                    ),
                ),
                required_checks=("ci (ubuntu-latest)",),
            )

    def test_rejects_dirty_worktree(self, tmp_path: Path) -> None:
        head = _init_git_repo(tmp_path)
        (tmp_path / "dirty.txt").write_text("wip", encoding="utf-8")
        with pytest.raises(CiEvidenceInvalidError, match="clean"):
            validate_remote_ci_evidence(
                _request(tmp_path),
                pr_head_sha=head,
                commit_checks=(_check("ci (ubuntu-latest)"),),
                required_checks=("ci (ubuntu-latest)",),
            )


class TestServiceCiEvidenceRouting:
    def _mock_forge(
        self,
        head: str,
        checks: tuple[CommitCheck, ...],
        required: tuple[str, ...] = (),
    ) -> MagicMock:
        forge = MagicMock()
        forge.get_pull_request.return_value = SimpleNamespace(
            number=42,
            head_sha=head,
            head_ref="feature",
            base_ref="main",
            changed_files=(),
            is_ci_passing=True,
        )
        forge.list_commit_checks.return_value = checks
        forge.list_required_status_checks.return_value = required
        return forge

    def test_default_local_mode_never_calls_remote_checks(self, tmp_path: Path) -> None:
        head = _init_git_repo(tmp_path)
        record_ci_evidence(tmp_path)
        forge = self._mock_forge(head, ())
        ev = _resolve_ci_evidence(_request(tmp_path), forge, pending=None)
        assert ev.head_sha == head
        assert ev.os != "remote"
        forge.list_commit_checks.assert_not_called()

    def test_remote_mode_accepts_green_configured_checks_without_local_ci(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        head = _init_git_repo(
            tmp_path,
            'ci-evidence-source = "remote"\nrequired-ci-checks = ["ci (ubuntu-latest)"]\n',
        )
        forge = self._mock_forge(head, (_check("ci (ubuntu-latest)"),))
        mock_local = MagicMock()
        monkeypatch.setattr(complete_service, "_run_configured_ci", mock_local)
        ev = _resolve_ci_evidence(_request(tmp_path), forge, pending=None)
        assert ev.head_sha == head
        assert ev.os == "remote"
        mock_local.assert_not_called()

    def test_remote_mode_falls_back_to_branch_protection_required_checks(
        self, tmp_path: Path
    ) -> None:
        head = _init_git_repo(tmp_path, 'ci-evidence-source = "remote"\n')
        forge = self._mock_forge(
            head, (_check("ci (ubuntu-latest)"),), required=("ci (ubuntu-latest)",)
        )
        ev = _resolve_ci_evidence(_request(tmp_path), forge, pending=None)
        assert ev.head_sha == head
        forge.list_required_status_checks.assert_called_once_with("main")

    def test_remote_mode_fails_closed_on_api_error(self, tmp_path: Path) -> None:
        head = _init_git_repo(
            tmp_path,
            'ci-evidence-source = "remote"\nrequired-ci-checks = ["ci (ubuntu-latest)"]\n',
        )
        forge = self._mock_forge(head, ())
        forge.list_commit_checks.side_effect = RuntimeError("rate limited")
        with pytest.raises(CiEvidenceMissingError, match="Failed to fetch remote CI"):
            _resolve_ci_evidence(_request(tmp_path), forge, pending=None)

    def test_local_or_remote_prefers_valid_local_evidence(self, tmp_path: Path) -> None:
        head = _init_git_repo(
            tmp_path,
            'ci-evidence-source = "local-or-remote"\nrequired-ci-checks = ["ci (ubuntu-latest)"]\n',
        )
        record_ci_evidence(tmp_path)
        forge = self._mock_forge(head, ())
        ev = _resolve_ci_evidence(_request(tmp_path), forge, pending=None)
        assert ev.head_sha == head
        assert ev.os != "remote"
        forge.list_commit_checks.assert_not_called()

    def test_local_or_remote_uses_remote_when_local_evidence_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        head = _init_git_repo(
            tmp_path,
            'ci-evidence-source = "local-or-remote"\nrequired-ci-checks = ["ci (ubuntu-latest)"]\n',
        )
        forge = self._mock_forge(head, (_check("ci (ubuntu-latest)"),))
        mock_local = MagicMock()
        monkeypatch.setattr(complete_service, "_run_configured_ci", mock_local)
        ev = _resolve_ci_evidence(_request(tmp_path), forge, pending=None)
        assert ev.os == "remote"
        mock_local.assert_not_called()

    def test_local_or_remote_falls_back_to_local_run_when_remote_not_green(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        head = _init_git_repo(
            tmp_path,
            'ci-evidence-source = "local-or-remote"\nrequired-ci-checks = ["ci (ubuntu-latest)"]\n',
        )
        forge = self._mock_forge(
            head, (_check("ci (ubuntu-latest)", completed=False, conclusion=""),)
        )
        sentinel = MagicMock(head_sha=head)
        mock_local = MagicMock(return_value=sentinel)
        monkeypatch.setattr(complete_service, "_run_configured_ci", mock_local)
        ev = _resolve_ci_evidence(_request(tmp_path), forge, pending=None)
        assert ev is sentinel
        mock_local.assert_called_once()

    def test_local_or_remote_dry_run_fails_closed_without_running_local_ci(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        head = _init_git_repo(
            tmp_path,
            'ci-evidence-source = "local-or-remote"\nrequired-ci-checks = ["ci (ubuntu-latest)"]\n',
        )
        forge = self._mock_forge(
            head, (_check("ci (ubuntu-latest)", completed=False, conclusion=""),)
        )
        mock_local = MagicMock()
        monkeypatch.setattr(complete_service, "_run_configured_ci", mock_local)
        with pytest.raises(CiEvidenceInvalidError, match="in_progress"):
            _resolve_ci_evidence(_request(tmp_path, dry_run=True), forge, pending=None)
        mock_local.assert_not_called()


class TestRemoteCiEvidenceRetryStability:
    def test_same_validation_ignores_remote_observation_timestamps(self) -> None:
        base_ci = {
            "head_sha": "abc123",
            "base_sha": "base00",
            "succeeded": True,
            "schema_version": 2,
            "ci_definition_digest": "d1",
            "lockfile_digest": "l1",
            "os": "remote",
            "architecture": "remote",
            "python_version": "remote",
            "exit_code": 0,
            "status": "passed",
            "worktree_clean": True,
            "tree_sha": "t1",
            "ci_mode": "full",
            "coverage_enforced": True,
            "quint_executed": True,
            "selection_basis": None,
        }
        previous = {
            "validation": {
                "ci": {
                    **base_ci,
                    "started_at": "2026-11-30T01:00:00+00:00",
                    "completed_at": "2026-11-30T01:00:00+00:00",
                },
                "pr": {"number": 10, "head_sha": "abc123", "state": "open"},
            }
        }
        current = {
            "validation": {
                "ci": {
                    **base_ci,
                    "base_sha": "base01",
                    "started_at": "2026-11-30T01:05:00+00:00",
                    "completed_at": "2026-11-30T01:05:00+00:00",
                },
                "pr": {"number": 10, "head_sha": "abc123", "state": "open"},
            }
        }
        assert (
            complete_service._same_validation(
                cast(complete_service._PublicationPolicy, previous),
                cast(complete_service._PublicationPolicy, current),
            )
            is True
        )

    def test_same_validation_rejects_remote_head_change(self) -> None:
        base_ci = {
            "head_sha": "abc123",
            "os": "remote",
            "started_at": "2026-11-30T01:00:00+00:00",
            "completed_at": "2026-11-30T01:00:00+00:00",
        }
        previous = {"validation": {"ci": dict(base_ci), "pr": {"number": 10}}}
        current = {
            "validation": {
                "ci": {**base_ci, "head_sha": "def456"},
                "pr": {"number": 10},
            }
        }
        assert (
            complete_service._same_validation(
                cast(complete_service._PublicationPolicy, previous),
                cast(complete_service._PublicationPolicy, current),
            )
            is False
        )

    def test_same_validation_keeps_strict_timestamps_for_local_evidence(self) -> None:
        base_ci = {
            "head_sha": "abc123",
            "os": "linux",
            "started_at": "2026-11-30T01:00:00+00:00",
            "completed_at": "2026-11-30T01:00:00+00:00",
        }
        previous = {"validation": {"ci": dict(base_ci), "pr": {"number": 10}}}
        current = {
            "validation": {
                "ci": {
                    **base_ci,
                    "started_at": "2026-11-30T01:05:00+00:00",
                    "completed_at": "2026-11-30T01:05:00+00:00",
                },
                "pr": {"number": 10},
            }
        }
        assert (
            complete_service._same_validation(
                cast(complete_service._PublicationPolicy, previous),
                cast(complete_service._PublicationPolicy, current),
            )
            is False
        )


class TestLocalFastAndRemotePolicy:
    """Fail-closed tests for ci_evidence_source = 'local-fast-and-remote'."""

    @staticmethod
    def _write_local_evidence(repo: Path, *, ci_mode: str) -> None:
        if ci_mode == CI_MODE_FAST:
            opts = CiRecordOptions(
                ci_mode=CI_MODE_FAST,
                coverage_enforced=False,
                quint_executed=False,
                selection_basis={
                    "base_sha": "0" * 40,
                    "changed_files_digest": "1" * 64,
                    "fallback_to_full": False,
                    "selected_test_count": 2,
                    "contract_suite_count": 4,
                },
            )
        else:
            opts = CiRecordOptions()
        record_ci_evidence(worktree_root=repo, options=opts)

    def test_local_full_passes_without_remote_checks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _init_git_repo(
            tmp_path,
            'ci-evidence-source = "local-fast-and-remote"\nrequired-ci-checks = ["ci (ubuntu-latest)"]\n',
        )
        self._write_local_evidence(tmp_path, ci_mode="full")
        forge = MagicMock()
        ev = _resolve_ci_evidence(_request(tmp_path), forge, pending=None)
        assert ev.ci_mode == "full"
        forge.get_pr.assert_not_called()

    def test_local_fast_with_passing_remote_checks_succeeds(
        self, tmp_path: Path
    ) -> None:
        head = _init_git_repo(
            tmp_path,
            'ci-evidence-source = "local-fast-and-remote"\nrequired-ci-checks = ["ci (ubuntu-latest)"]\n',
        )
        self._write_local_evidence(tmp_path, ci_mode="fast")
        forge = TestServiceCiEvidenceRouting()._mock_forge(
            head, (_check("ci (ubuntu-latest)", completed=True, conclusion="success"),)
        )
        ev = _resolve_ci_evidence(_request(tmp_path), forge, pending=None)
        assert ev.ci_mode == "full"
        assert ev.os == "remote"

    def test_local_fast_fails_closed_when_remote_unavailable_or_unconfigured(
        self, tmp_path: Path
    ) -> None:
        head = _init_git_repo(
            tmp_path,
            'ci-evidence-source = "local-fast-and-remote"\n',
        )
        self._write_local_evidence(tmp_path, ci_mode="fast")
        forge = TestServiceCiEvidenceRouting()._mock_forge(head, ())
        with pytest.raises(
            CiEvidenceMissingError, match="No required remote CI checks"
        ):
            _resolve_ci_evidence(_request(tmp_path), forge, pending=None)

        head = _init_git_repo(
            tmp_path,
            'ci-evidence-source = "local-fast-and-remote"\nrequired-ci-checks = ["ci (ubuntu-latest)"]\n',
        )
        self._write_local_evidence(tmp_path, ci_mode="fast")
        forge_err = TestServiceCiEvidenceRouting()._mock_forge(head, ())
        forge_err.list_commit_checks.side_effect = RuntimeError("offline")
        with pytest.raises(CiEvidenceMissingError, match="offline"):
            _resolve_ci_evidence(_request(tmp_path), forge_err, pending=None)

    @pytest.mark.parametrize("source", ["local", "local-or-remote"])
    def test_local_and_local_or_remote_reject_fast_only(
        self, tmp_path: Path, source: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        head = _init_git_repo(
            tmp_path,
            f'ci-evidence-source = "{source}"\nrequired-ci-checks = ["ci (ubuntu-latest)"]\n',
        )
        self._write_local_evidence(tmp_path, ci_mode="fast")
        forge = TestServiceCiEvidenceRouting()._mock_forge(head, ())
        with pytest.raises(CiEvidenceError):
            _resolve_ci_evidence(_request(tmp_path, dry_run=True), forge, pending=None)


class TestRepositoryRemoteCiAdoption:
    """Verify repository-wide remote CI adoption and pending/replay parity (#2055)."""

    def test_repo_pyproject_configures_remote_ci_evidence(self, tmp_path: Path) -> None:
        repo_pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
        _init_git_repo(tmp_path)
        (tmp_path / "pyproject.toml").write_text(
            repo_pyproject.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        source, required = complete_service._configured_ci_evidence_policy(tmp_path)
        assert source == "remote"
        assert required == ("ci (ubuntu-latest)", "ci (windows-latest)")

    def test_pyproject_toml_config_loads_without_orchestune_toml(
        self, tmp_path: Path
    ) -> None:
        _init_git_repo(tmp_path)
        (tmp_path / "pyproject.toml").write_text(
            '[tool.orchestune]\nci-evidence-source = "remote"\n'
            'required-ci-checks = ["ci (ubuntu-latest)", "ci (windows-latest)"]\n',
            encoding="utf-8",
        )
        source, required = complete_service._configured_ci_evidence_policy(tmp_path)
        assert source == "remote"
        assert required == ("ci (ubuntu-latest)", "ci (windows-latest)")

    @pytest.mark.parametrize("with_pending", [False, True])
    def test_remote_policy_succeeds_without_local_evidence_on_pending_replay(
        self, tmp_path: Path, with_pending: bool
    ) -> None:
        head = _init_git_repo(tmp_path)
        (tmp_path / "pyproject.toml").write_text(
            '[tool.orchestune]\nci-evidence-source = "remote"\n'
            'required-ci-checks = ["ci (ubuntu-latest)", "ci (windows-latest)"]\n',
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "pyproject.toml"], cwd=tmp_path, check=True)
        subprocess.run(
            ["git", "commit", "-m", "add pyproject"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        forge = TestServiceCiEvidenceRouting()._mock_forge(
            head,
            (
                _check("ci (ubuntu-latest)", completed=True, conclusion="success"),
                _check("ci (windows-latest)", completed=True, conclusion="success"),
            ),
        )
        pending = MagicMock() if with_pending else None
        ev = _resolve_ci_evidence(_request(tmp_path), forge, pending=pending)
        assert ev.succeeded is True
        assert ev.head_sha == head
        assert ev.os == "remote"
        assert not (tmp_path / ".orchestune" / "ci" / "ci_evidence.json").exists()

    def test_remote_policy_fails_closed_on_pending_replay_when_invalid(
        self, tmp_path: Path
    ) -> None:
        head = _init_git_repo(
            tmp_path,
            'ci-evidence-source = "remote"\n'
            'required-ci-checks = ["ci (ubuntu-latest)", "ci (windows-latest)"]\n',
        )
        pending = MagicMock()
        forge_missing = TestServiceCiEvidenceRouting()._mock_forge(
            head, (_check("ci (ubuntu-latest)"),)
        )
        with pytest.raises(CiEvidenceMissingError):
            _resolve_ci_evidence(_request(tmp_path), forge_missing, pending=pending)

        forge_failed = TestServiceCiEvidenceRouting()._mock_forge(
            head,
            (
                _check("ci (ubuntu-latest)"),
                _check("ci (windows-latest)", conclusion="failure"),
            ),
        )
        with pytest.raises(CiEvidenceInvalidError):
            _resolve_ci_evidence(_request(tmp_path), forge_failed, pending=pending)

        forge_mismatch = TestServiceCiEvidenceRouting()._mock_forge(
            "0" * 40,
            (_check("ci (ubuntu-latest)"), _check("ci (windows-latest)")),
        )
        with pytest.raises(CiEvidenceMismatchError):
            _resolve_ci_evidence(_request(tmp_path), forge_mismatch, pending=pending)

        (tmp_path / "README.md").write_text("dirty\n", encoding="utf-8")
        forge_ok = TestServiceCiEvidenceRouting()._mock_forge(
            head, (_check("ci (ubuntu-latest)"), _check("ci (windows-latest)"))
        )
        with pytest.raises(CiEvidenceInvalidError, match="not clean"):
            _resolve_ci_evidence(_request(tmp_path), forge_ok, pending=pending)
