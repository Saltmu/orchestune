"""Tests for complete CI evidence recording and validation (#1000)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from orchestune.complete.ci_evidence import (
    CiEvidence,
    CiEvidenceError,
    CiEvidenceInvalidError,
    CiEvidenceMismatchError,
    CiRecordOptions,
    _resolve_runner_environment,
    compute_lockfile_digest,
    invalidate_ci_evidence,
    record_ci_evidence,
    resolve_evidence_dir,
    resolve_evidence_path,
    run_local_ci_if_needed,
    validate_ci_evidence,
)
from orchestune.complete.ci_evidence import (
    main as ci_main,
)
from orchestune.complete.contracts import CompleteRequest
from tests.complete_ci_evidence_support import make_git_worktree

pytestmark = pytest.mark.integration


@pytest.fixture
def git_worktree(tmp_path: Path) -> Path:
    """Create a temporary git repository simulating a worktree."""
    return make_git_worktree(tmp_path)


class TestEdgeCasesAndBoundaryConditions:
    """Test boundary conditions, environment overrides, and error fallbacks."""

    def test_from_dict_rejects_non_dict(self):
        with pytest.raises(CiEvidenceInvalidError, match="must be a dictionary"):
            CiEvidence.from_dict("not-a-dict")  # type: ignore

    def test_environment_override_path(self, tmp_path: Path):
        override_file = tmp_path / "custom_evidence.json"
        with patch.dict(
            os.environ, {"ORCHESTUNE_CI_EVIDENCE_PATH": str(override_file)}
        ):
            assert resolve_evidence_path() == override_file
            assert resolve_evidence_dir() == tmp_path

    def test_lockfile_digest_when_absent(self, tmp_path: Path):
        digest = compute_lockfile_digest(tmp_path)
        assert isinstance(digest, str)
        assert len(digest) == 64

    def test_resolve_base_sha_from_payload(self, git_worktree: Path):
        req = CompleteRequest.blocked(
            issue_number=1000,
            reason="base-branch-red",
            base_sha="f" * 40,
            worktree_root=git_worktree,
        )
        from orchestune.complete.ci_evidence import _resolve_base_sha

        assert _resolve_base_sha(git_worktree, req) == "f" * 40

    def test_resolve_head_sha_failure(self, tmp_path: Path):
        from orchestune.complete.ci_evidence import _resolve_head_sha

        with pytest.raises(CiEvidenceError, match="Failed to resolve HEAD"):
            _resolve_head_sha(tmp_path)

    def test_default_ci_command_windows(self, tmp_path: Path):
        from orchestune.complete.ci_evidence import _resolve_default_ci_command

        with patch("sys.platform", "win32"):
            cmd = _resolve_default_ci_command(tmp_path)
            assert cmd[0] == "powershell"
            assert "local-ci.ps1" in cmd[-1]

    def test_run_local_ci_string_command(self, git_worktree: Path):
        invalidate_ci_evidence(git_worktree)
        req = CompleteRequest.done(
            issue_number=1000, pr=100, worktree_root=git_worktree
        )
        py_exe = sys.executable.replace("\\", "/")
        py_cmd = (
            f'"{py_exe}" -c "from orchestune.complete.ci_evidence import record_ci_evidence; '
            "record_ci_evidence(worktree_root='.', exit_code=0)\""
        )
        ev = run_local_ci_if_needed(req, ci_command=py_cmd)
        assert ev.succeeded is True

    def test_validate_ci_evidence_without_worktree_root_in_request(
        self, git_worktree: Path
    ):
        record_ci_evidence(
            worktree_root=git_worktree,
            started_at="2026-09-24T12:00:00Z",
            exit_code=0,
        )
        req = CompleteRequest.done(issue_number=1000, pr=100)
        old_cwd = os.getcwd()
        try:
            os.chdir(git_worktree)
            ev = validate_ci_evidence(req)
            assert ev.succeeded is True
        finally:
            os.chdir(old_cwd)

    def test_default_ci_command_posix(self, tmp_path: Path):
        from orchestune.complete.ci_evidence import _resolve_default_ci_command

        with patch("sys.platform", "linux"):
            cmd = _resolve_default_ci_command(tmp_path)
            assert "local-ci.sh" in cmd[0]

    def test_main_function_direct_call(self, git_worktree: Path):
        from orchestune.complete.ci_evidence import main

        main(["invalidate", "--worktree", str(git_worktree)])
        main(
            [
                "record",
                "--worktree",
                str(git_worktree),
                "--started-at",
                "2026-09-24T12:00:00Z",
            ]
        )
        ev_path = resolve_evidence_path(git_worktree)
        assert ev_path.is_file()

    def test_resolve_evidence_dir_oserror_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from orchestune.complete.ci_evidence import resolve_evidence_dir

        monkeypatch.chdir(tmp_path)
        with patch(
            "orchestune.complete.ci_evidence.run_git",
            side_effect=OSError("git not found"),
        ) as mock_git:
            d = resolve_evidence_dir()
            mock_git.assert_called_once()
            assert d == (tmp_path / ".orchestune" / "ci").resolve()

    def test_resolve_evidence_dir_uses_show_toplevel_when_worktree_root_is_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from orchestune.complete.ci_evidence import resolve_evidence_dir
        from orchestune.infra.git_cli import GitResult

        sub_dir = tmp_path / "subdir"
        sub_dir.mkdir()
        monkeypatch.chdir(sub_dir)

        with patch(
            "orchestune.complete.ci_evidence.run_git",
            return_value=GitResult(
                returncode=0, stdout=str(tmp_path) + "\n", stderr=""
            ),
        ) as mock_git:
            d = resolve_evidence_dir()
            mock_git.assert_called_once_with(
                ["rev-parse", "--show-toplevel"],
                cwd=sub_dir.resolve(),
                check=False,
            )
            assert d == (tmp_path / ".orchestune" / "ci").resolve()

    def test_resolve_evidence_dir_resolves_toplevel_even_when_subdirectory_passed_as_worktree_root(
        self, git_worktree: Path
    ):
        """Round 3 review finding: If worktree_root is a subdirectory (e.g.

        from orchestune agent complete invoked in a subdir), resolve_evidence_dir
        must resolve to the true worktree root via git rev-parse --show-toplevel.
        """
        from orchestune.complete.ci_evidence import resolve_evidence_dir

        sub_dir = git_worktree / "subdir"
        sub_dir.mkdir()
        ev_dir = resolve_evidence_dir(sub_dir)
        assert ev_dir == git_worktree / ".orchestune" / "ci"

    def test_query_remote_ref_tip_authoritative(
        self, git_worktree: Path, tmp_path: Path
    ):
        from orchestune.complete.ci_evidence import (
            _query_remote_ref_tip,
            _resolve_ref_tip,
        )

        upstream = tmp_path / "upstream.git"
        subprocess.run(
            ["git", "clone", "--bare", str(git_worktree), str(upstream)],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "remote", "add", "origin", str(upstream)],
            cwd=git_worktree,
            check=True,
        )

        remote_tip = _query_remote_ref_tip(git_worktree, "main")
        assert remote_tip is not None
        assert len(remote_tip) == 40
        assert _resolve_ref_tip(git_worktree, "main") == remote_tip

    def test_query_remote_ref_tip_fallback_when_remote_unavailable(
        self, git_worktree: Path
    ):
        from orchestune.complete.ci_evidence import (
            _query_remote_ref_tip,
            _resolve_ref_tip,
        )

        assert _query_remote_ref_tip(git_worktree, "main") is None
        local_tip = _resolve_ref_tip(git_worktree, "main")
        assert local_tip is not None
        assert len(local_tip) == 40

    def test_query_remote_ref_tip_fails_closed_when_origin_unreachable(
        self, git_worktree: Path, tmp_path: Path
    ):
        from orchestune.complete.ci_evidence import (
            _query_remote_ref_tip,
            _resolve_ref_tip,
        )
        from orchestune.infra.git_cli import GitResult

        # Add a dummy origin remote
        subprocess.run(
            ["git", "remote", "add", "origin", "https://invalid.example.com/repo.git"],
            cwd=git_worktree,
            check=True,
        )

        with patch("orchestune.complete.ci_evidence.run_git") as mock_git:
            # remote get-url origin succeeds
            def fake_run_git(args, **kwargs):
                if args[:2] == ["remote", "get-url"]:
                    return GitResult(
                        returncode=0, stdout="https://invalid.example.com", stderr=""
                    )
                if args[0] == "ls-remote":
                    return GitResult(
                        returncode=128, stdout="", stderr="fatal: unable to access"
                    )
                return GitResult(returncode=0, stdout="a" * 40, stderr="")

            mock_git.side_effect = fake_run_git

            with pytest.raises(
                CiEvidenceError, match="Failed to query authoritative remote tip"
            ):
                _query_remote_ref_tip(git_worktree, "origin/main")

            with pytest.raises(
                CiEvidenceError, match="Failed to query authoritative remote tip"
            ):
                _resolve_ref_tip(git_worktree, "origin/main")

    def test_record_respects_custom_state_path_and_explicit_base(
        self, git_worktree: Path, tmp_path: Path
    ):
        custom_base_sha = "1" * 40
        # Explicit base_sha passed directly
        ev1 = record_ci_evidence(
            worktree_root=git_worktree,
            started_at="2026-09-24T12:00:00Z",
            exit_code=0,
            base_sha=custom_base_sha,
        )
        assert ev1.base_sha == custom_base_sha

        # Via ORCHESTUNE_BASE_SHA environment variable
        with patch.dict(os.environ, {"ORCHESTUNE_BASE_SHA": "2" * 40}):
            ev2 = record_ci_evidence(
                worktree_root=git_worktree,
                started_at="2026-09-24T12:00:00Z",
                exit_code=0,
            )
            assert ev2.base_sha == "2" * 40

        # Via custom state_path and issue
        state_file = tmp_path / "custom_state.json"
        state_file.write_text(
            json.dumps(
                {
                    "active_worktrees": {
                        "2000": {
                            "worktree_path": str(git_worktree),
                            "base_ref": "custom-base",
                            "base_sha": "3" * 40,
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        ev3 = record_ci_evidence(
            worktree_root=git_worktree,
            started_at="2026-09-24T12:00:00Z",
            exit_code=0,
            state_path=state_file,
            issue_number=2000,
        )
        assert ev3.base_sha == "3" * 40

    def test_local_ci_scripts_invalidate_before_uv_guard(self):
        sh_text = Path("scripts/local-ci.sh").read_text(encoding="utf-8")
        ps1_text = Path("scripts/local-ci.ps1").read_text(encoding="utf-8")

        # In bash script, direct removal occurs before command -v uv check
        idx_sh_rm = sh_text.find("rm -f")
        idx_sh_uv = sh_text.find("command -v uv")
        assert idx_sh_rm != -1 and idx_sh_uv != -1
        assert (
            idx_sh_rm < idx_sh_uv
        ), "Direct removal must occur before uv check in local-ci.sh"

        # In PowerShell script, Remove-Item occurs before Get-Command uv check
        idx_ps1_rm = ps1_text.find("Remove-Item")
        idx_ps1_uv = ps1_text.find("Get-Command uv")
        assert idx_ps1_rm != -1 and idx_ps1_uv != -1
        assert (
            idx_ps1_rm < idx_ps1_uv
        ), "Direct removal must occur before uv check in local-ci.ps1"

    def test_validate_resolves_runner_environment_rather_than_verifier_process(
        self, git_worktree: Path
    ):
        ev = record_ci_evidence(
            worktree_root=git_worktree,
            started_at="2026-09-24T12:00:00Z",
            exit_code=0,
        )
        req = CompleteRequest.done(
            issue_number=1000, pr=100, worktree_root=git_worktree
        )

        with patch(
            "orchestune.complete.ci_evidence.platform.python_version",
            return_value="3.12.0",
        ):
            validated = validate_ci_evidence(req)
            assert validated.succeeded is True
            assert validated.python_version == ev.python_version

    def test_invalidate_ci_evidence_raises_when_file_cannot_be_removed(
        self, git_worktree: Path
    ):
        ev_path = resolve_evidence_path(git_worktree)
        ev_path.parent.mkdir(parents=True, exist_ok=True)
        ev_path.write_text("{}", encoding="utf-8")

        with patch.object(Path, "unlink", side_effect=OSError("Permission denied")):
            with pytest.raises(
                CiEvidenceError, match="Failed to remove prior CI evidence"
            ):
                invalidate_ci_evidence(git_worktree)

    def test_local_ci_scripts_verify_evidence_absence(self):
        sh_text = Path("scripts/local-ci.sh").read_text(encoding="utf-8")
        ps1_text = Path("scripts/local-ci.ps1").read_text(encoding="utf-8")

        assert 'echo "ERROR: Failed to remove prior CI evidence' in sh_text
        assert "Failed to remove prior CI evidence" in ps1_text
        assert ".orchestune/ci/ci_evidence.json" in sh_text
        assert ".orchestune\\ci\\ci_evidence.json" in ps1_text
        assert 'GIT_DIR="$(git rev-parse --git-dir' not in sh_text
        assert "$GitDir = (git rev-parse --git-dir" not in ps1_text

    def test_resolve_runner_environment_does_not_create_venv(self, tmp_path: Path):
        (tmp_path / "pyproject.toml").write_text(
            "[project]\nname = 'test'\nversion = '0.1.0'\n", encoding="utf-8"
        )
        _os, _arch, py_ver = _resolve_runner_environment(tmp_path)
        assert py_ver
        assert not (tmp_path / ".venv").exists()

    def test_resolve_runner_environment_respects_uv_project_environment(
        self, tmp_path: Path
    ):
        custom_bin = tmp_path / "custom" / "bin"
        custom_bin.mkdir(parents=True)
        py_mock = custom_bin / "python"
        py_mock.write_text("#!/bin/sh\n", encoding="utf-8")

        with patch.dict(
            os.environ, {"UV_PROJECT_ENVIRONMENT": str(tmp_path / "custom")}
        ):
            with patch(
                "orchestune.complete.ci_evidence._query_python_version",
                return_value="CPython 3.13.9",
            ) as mock_query:
                _os, _arch, py_ver = _resolve_runner_environment(tmp_path)
                assert py_ver == "CPython 3.13.9"
                mock_query.assert_called_once_with(
                    [str(py_mock)], cwd=tmp_path.resolve()
                )

    def test_record_ci_evidence_rejects_head_change_during_run(
        self, git_worktree: Path
    ):
        with pytest.raises(CiEvidenceMismatchError, match="HEAD changed during CI run"):
            record_ci_evidence(
                worktree_root=git_worktree,
                expected_head="0" * 40,
            )

    def test_record_ci_evidence_rejects_tree_change_during_run(
        self, git_worktree: Path
    ):
        with pytest.raises(CiEvidenceMismatchError, match="Tree changed during CI run"):
            record_ci_evidence(
                worktree_root=git_worktree,
                expected_tree="0" * 40,
            )

    def test_record_ci_evidence_ignores_base_tip_change_during_run(
        self, git_worktree: Path
    ):
        with patch.dict(os.environ, {"ORCHESTUNE_EXPECTED_BASE": "0" * 40}):
            ev = record_ci_evidence(worktree_root=git_worktree, base_sha="1" * 40)
        assert ev.base_sha == "1" * 40

    def test_run_local_ci_accepts_base_advancing_during_run(self, git_worktree: Path):
        subprocess.run(
            ["git", "branch", "parent/issue-894", "HEAD"], cwd=git_worktree, check=True
        )
        invalidate_ci_evidence(git_worktree)
        req = CompleteRequest.done(
            issue_number=1000, pr=100, worktree_root=git_worktree
        )
        # The fake CI advances the base branch before recording evidence.
        advance_and_record = [
            sys.executable,
            "-c",
            "import subprocess\n"
            "tree = subprocess.check_output(['git', 'write-tree'], text=True).strip()\n"
            "commit = subprocess.check_output(\n"
            "    ['git', 'commit-tree', tree, '-p', 'HEAD', '-m', 'advance base'],\n"
            "    text=True,\n"
            ").strip()\n"
            "subprocess.check_call(\n"
            "    ['git', 'update-ref', 'refs/heads/parent/issue-894', commit]\n"
            ")\n"
            "from orchestune.complete.ci_evidence import record_ci_evidence\n"
            "record_ci_evidence(worktree_root='.', exit_code=0)\n",
        ]
        initial_base = subprocess.check_output(
            ["git", "rev-parse", "parent/issue-894"], cwd=git_worktree, text=True
        ).strip()
        ev = run_local_ci_if_needed(req, ci_command=advance_and_record)
        assert ev.succeeded is True
        assert ev.base_sha == initial_base

    def test_local_ci_scripts_capture_and_pass_expected_head_and_tree(self):
        sh_text = Path("scripts/local-ci.sh").read_text(encoding="utf-8")
        ps1_text = Path("scripts/local-ci.ps1").read_text(encoding="utf-8")

        assert "CI_START_HEAD=$(git rev-parse HEAD" in sh_text
        assert "CI_START_TREE=$(git rev-parse 'HEAD^{tree}'" in sh_text
        assert "CI_START_BASE=$(uv run --no-sync python" in sh_text
        assert '--expected-head" "${CI_START_HEAD}"' in sh_text
        assert '--expected-tree" "${CI_START_TREE}"' in sh_text
        assert "--expected-base" not in sh_text
        assert '--base-sha" "${CI_START_BASE}"' in sh_text

        assert "$CiStartHead = (git rev-parse HEAD" in ps1_text
        assert "$CiStartTree = (git rev-parse 'HEAD^{tree}'" in ps1_text
        assert "$resolvedBase = (uv run --no-sync python" in ps1_text
        assert '"--expected-head", $CiStartHead' in ps1_text
        assert '"--expected-tree", $CiStartTree' in ps1_text
        assert "--expected-base" not in ps1_text
        assert '"--base-sha", $CiStartBase' in ps1_text

    def test_cli_resolve_base_outputs_base_sha(
        self, git_worktree: Path, capsys: pytest.CaptureFixture[str]
    ):
        ci_main(["resolve-base", "--worktree", str(git_worktree)])
        captured = capsys.readouterr()
        assert len(captured.out.strip()) == 40

    def test_find_configured_python_passes_no_downloads_and_offline(
        self, tmp_path: Path
    ):
        from orchestune.complete.ci_evidence import _find_configured_python

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=0, stdout=str(tmp_path / "python")
            )
            with patch.object(Path, "is_file", return_value=True):
                res = _find_configured_python(tmp_path)
                assert res == tmp_path / "python"
                mock_run.assert_called_once()
                cmd = mock_run.call_args[0][0]
                assert "--no-python-downloads" in cmd
                assert "--offline" in cmd

    def test_local_ci_scripts_fail_closed_on_base_resolution_failure(self):
        sh_text = Path("scripts/local-ci.sh").read_text(encoding="utf-8")
        ps1_text = Path("scripts/local-ci.ps1").read_text(encoding="utf-8")

        assert "Failed to resolve initial base SHA before starting CI." in sh_text
        assert "Failed to resolve initial base SHA before starting CI." in ps1_text

    def test_record_ci_evidence_with_options_object(self, git_worktree: Path):
        options = CiRecordOptions(
            started_at="2026-11-05T00:00:00Z",
            completed_at="2026-11-05T00:01:00Z",
            exit_code=0,
            base_sha="0" * 40,
        )
        ev = record_ci_evidence(
            worktree_root=git_worktree,
            options=options,
        )
        assert ev.succeeded is True
        assert ev.base_sha == "0" * 40
        assert ev.started_at == "2026-11-05T00:00:00Z"
        assert ev.completed_at == "2026-11-05T00:01:00Z"

    def test_record_ci_evidence_rejects_unexpected_kwargs(self, git_worktree: Path):
        with pytest.raises(TypeError, match="unexpected keyword argument"):
            record_ci_evidence(worktree_root=git_worktree, invalid_kwarg="val")
