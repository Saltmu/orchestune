from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from orchestune.dispatch.doctor.fix import run_bootstrap
from orchestune.forge import BootstrapResult, ForgeAuthError, ForgeError

pytestmark = pytest.mark.integration


def _fake_forge(*, auth_error: ForgeAuthError | None = None, result=None) -> MagicMock:
    forge = MagicMock()
    if auth_error is not None:
        forge.check_auth.side_effect = auth_error
    if result is not None:
        forge.ensure_labels.return_value = result
    return forge


class TestRunBootstrap:
    def test_returns_1_and_prints_error_on_auth_failure(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        forge = _fake_forge(auth_error=ForgeAuthError("boom"))

        exit_code = run_bootstrap(forge=forge)

        assert exit_code == 1
        captured = capsys.readouterr()
        assert "[FAIL] Error: boom" in captured.err
        forge.ensure_labels.assert_not_called()

    def test_returns_0_and_prints_summary_on_success(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        forge = _fake_forge(
            result=BootstrapResult(created_labels=("a",), existing_labels=("b", "c"))
        )

        exit_code = run_bootstrap(forge=forge)

        assert exit_code == 0
        captured = capsys.readouterr()
        assert "[OK] Labels created: 1" in captured.out
        assert "[INFO] Labels already present: 2" in captured.out

    def test_returns_0_and_writes_summary_to_stderr_when_quiet_stdout(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        forge = _fake_forge(
            result=BootstrapResult(created_labels=("a",), existing_labels=("b",))
        )

        exit_code = run_bootstrap(forge=forge, summary_to_stderr=True)

        assert exit_code == 0
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "[OK] Labels created: 1" in captured.err

    def test_returns_1_and_prints_error_when_label_listing_may_be_truncated(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        forge = MagicMock()
        forge.ensure_labels.side_effect = ForgeError(
            "既存ラベル一覧の取得件数が上限に達しました。取得が打ち切られた可能性があります。"
        )

        exit_code = run_bootstrap(forge=forge)

        assert exit_code == 1
        captured = capsys.readouterr()
        assert "打ち切" in captured.err

    def test_uses_injected_forge(self, fake_forge: MagicMock) -> None:
        fake_forge.ensure_labels.return_value = BootstrapResult(
            created_labels=(), existing_labels=()
        )

        exit_code = run_bootstrap(forge=fake_forge)

        fake_forge.check_auth.assert_called_once_with()
        fake_forge.ensure_labels.assert_called_once()
        assert exit_code == 0


@pytest.mark.integration
class TestEmptyRepoInit:
    def test_empty_repo_initialization(self, tmp_path: Path) -> None:
        remote_dir = tmp_path / "remote.git"
        remote_dir.mkdir()
        subprocess.run(["git", "init", "--bare"], cwd=str(remote_dir), check=True)

        local_dir = tmp_path / "local"
        local_dir.mkdir()
        subprocess.run(["git", "init"], cwd=str(local_dir), check=True)
        subprocess.run(
            ["git", "remote", "add", "origin", str(remote_dir)],
            cwd=str(local_dir),
            check=True,
        )

        res = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(local_dir), capture_output=True
        )
        assert res.returncode != 0

        forge = _fake_forge(
            result=BootstrapResult(created_labels=(), existing_labels=())
        )

        exit_code = run_bootstrap(forge=forge, cwd=local_dir)

        assert exit_code == 0
        res_log = subprocess.run(
            ["git", "log", "-n", "1", "--oneline"],
            cwd=str(local_dir),
            capture_output=True,
            text=True,
        )
        assert res_log.returncode == 0
        assert "Initial commit" in res_log.stdout
        assert (local_dir / "README.md").exists()

        res_remote = subprocess.run(
            ["git", "ls-remote", "origin", "refs/heads/main"],
            cwd=str(local_dir),
            capture_output=True,
            text=True,
        )
        assert "refs/heads/main" in res_remote.stdout

    def test_empty_repo_initialization_fails_with_pre_staged_files(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        local_dir = tmp_path / "local"
        local_dir.mkdir()
        subprocess.run(["git", "init"], cwd=str(local_dir), check=True)

        secret_file = local_dir / "secret.txt"
        secret_file.write_text("sensitive content", encoding="utf-8")
        subprocess.run(["git", "add", "secret.txt"], cwd=str(local_dir), check=True)

        forge = _fake_forge(
            result=BootstrapResult(created_labels=(), existing_labels=())
        )

        exit_code = run_bootstrap(forge=forge, cwd=local_dir)

        assert exit_code == 1
        captured = capsys.readouterr()
        assert "staged" in captured.err.lower()

    def test_empty_repo_initialization_surfaces_git_stderr_on_push_failure(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        local_dir = tmp_path / "local"
        local_dir.mkdir()
        subprocess.run(["git", "init"], cwd=str(local_dir), check=True)
        subprocess.run(
            ["git", "remote", "add", "origin", str(tmp_path / "does-not-exist.git")],
            cwd=str(local_dir),
            check=True,
        )

        forge = _fake_forge(
            result=BootstrapResult(created_labels=(), existing_labels=())
        )

        exit_code = run_bootstrap(forge=forge, cwd=local_dir)

        assert exit_code == 1
        captured = capsys.readouterr()
        assert (
            "does-not-exist.git" in captured.err or "not found" in captured.err.lower()
        )
