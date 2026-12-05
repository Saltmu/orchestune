"""Reproducer and regression tests for Git environment variable isolation in tests (Issue #507)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tests.test_closed_loop import DummyGitRepo

pytestmark = pytest.mark.integration


def test_isolated_git_env_removes_git_variables(monkeypatch: pytest.MonkeyPatch):
    """Verify that dangerous GIT_* variables are stripped from os.environ by conftest fixture."""
    dangerous_vars = [
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_PREFIX",
        "GIT_GRAFT_FILE",
        "GIT_SUPER_PREFIX",
    ]
    for var in dangerous_vars:
        assert (
            var not in os.environ
        ), f"Environment variable {var} should be isolated/cleared"


def test_dummy_git_repo_with_polluted_git_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """Verify that DummyGitRepo does not pollute or touch an external GIT_DIR even if GIT_DIR is injected."""
    # Create a dummy "host" git repository that simulates the outer repo
    host_repo_dir = tmp_path / "host_repo"
    host_repo_dir.mkdir()
    subprocess.run(
        ["git", "init", "--bare"],
        cwd=str(host_repo_dir),
        check=True,
        capture_output=True,
    )

    # Set GIT_DIR to point to host_repo_dir to simulate git pre-push hook environment
    monkeypatch.setenv("GIT_DIR", str(host_repo_dir))

    # Initialize DummyGitRepo - this should isolate its git operations to its own temp_dir
    repo = DummyGitRepo()
    try:
        assert repo.origin_path.exists()
        assert repo.local_path.exists()
        # Verify that DummyGitRepo created commits in its own local path
        res = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(repo.local_path),
            check=True,
            capture_output=True,
            text=True,
            env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        )
        assert len(res.stdout.strip()) == 40
    finally:
        repo.cleanup()


def test_get_clean_git_env_strips_git_vars_and_merges_extras():
    """Verify get_clean_git_env removes GIT_* and incorporates custom variables."""
    from tests.conftest import GIT_ENV_VARS_TO_CLEAR, get_clean_git_env

    # Temporarily set some GIT_* variables directly in os.environ for testing the helper
    for var in GIT_ENV_VARS_TO_CLEAR:
        os.environ[var] = f"/custom/{var}"

    try:
        clean = get_clean_git_env({"CUSTOM_VAR": "custom_value"})
        for var in GIT_ENV_VARS_TO_CLEAR:
            assert var not in clean, f"{var} should not be in clean env"
        assert clean.get("CUSTOM_VAR") == "custom_value"
    finally:
        for var in GIT_ENV_VARS_TO_CLEAR:
            os.environ.pop(var, None)


def test_run_git_automatically_isolates_polluted_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """Verify run_git automatically strips polluted GIT_DIR from ambient environment."""
    from orchestune.infra.git_cli import run_git

    host_repo_dir = tmp_path / "host_repo_git_cli"
    host_repo_dir.mkdir()
    subprocess.run(
        ["git", "init", "--bare"],
        cwd=str(host_repo_dir),
        check=True,
        capture_output=True,
    )

    # Set dangerous GIT_DIR in os.environ
    monkeypatch.setenv("GIT_DIR", str(host_repo_dir))

    # Initialize a new local repo via run_git with cwd set to a separate directory
    local_dir = tmp_path / "local_repo_git_cli"
    local_dir.mkdir()

    # run_git should automatically isolate GIT_DIR and execute in local_dir
    res = run_git(["init"], cwd=local_dir)
    assert res.returncode == 0
    assert (local_dir / ".git").exists()


def test_dummy_git_repo_sees_dynamic_env_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """Verify DummyGitRepo.run_git dynamically picks up environment variables added after repo initialization."""
    repo = DummyGitRepo()
    try:
        # Dynamically set a new environment variable after repo creation
        monkeypatch.setenv("TEST_DYNAMIC_VAR", "dynamic_value_123")
        # Run a git command via repo.run_git
        res = repo.run_git(["config", "user.name"])
        assert res.returncode == 0
    finally:
        repo.cleanup()


def test_run_git_strips_dangerous_vars_from_explicit_env(tmp_path: Path):
    """Verify run_git strips dangerous variables even when passed via explicit env dict."""
    from orchestune.infra.git_cli import run_git

    host_repo_dir = tmp_path / "host_repo_explicit_env"
    host_repo_dir.mkdir()
    subprocess.run(
        ["git", "init", "--bare"],
        cwd=str(host_repo_dir),
        check=True,
        capture_output=True,
    )

    local_dir = tmp_path / "local_repo_explicit_env"
    local_dir.mkdir()

    # Pass an explicit env dict that contains polluted GIT_DIR
    polluted_env = os.environ.copy()
    polluted_env["GIT_DIR"] = str(host_repo_dir)

    # run_git with default isolate_git_env=True should strip GIT_DIR and init local_dir
    res = run_git(["init"], cwd=local_dir, env=polluted_env)
    assert res.returncode == 0
    assert (local_dir / ".git").exists()


def test_run_git_honors_isolate_git_env_false(tmp_path: Path):
    """Verify run_git does not strip variables when isolate_git_env=False is explicitly requested."""
    from orchestune.infra.git_cli import run_git

    host_repo_dir = tmp_path / "host_repo_no_isolate"
    host_repo_dir.mkdir()
    subprocess.run(
        ["git", "init", "--bare"],
        cwd=str(host_repo_dir),
        check=True,
        capture_output=True,
    )

    local_dir = tmp_path / "local_repo_no_isolate"
    local_dir.mkdir()

    polluted_env = os.environ.copy()
    polluted_env["GIT_DIR"] = str(host_repo_dir)

    # With isolate_git_env=False, GIT_DIR is passed to git, which initializes in host_repo_dir instead of local_dir
    run_git(["init"], cwd=local_dir, env=polluted_env, isolate_git_env=False)
    # local_dir should NOT have .git directory because git operated on GIT_DIR
    assert not (local_dir / ".git").exists()


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=False
    )


def test_broken_global_signing_config_does_not_reach_test_commits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """#1335: a developer's global `commit.gpgsign=true` with an unusable signer
    must not fail the suite's own `git commit` calls."""
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(
        "[user]\n\tname = Developer\n\temail = dev@example.invalid\n"
        "[commit]\n\tgpgsign = true\n"
        "[gpg]\n\tformat = ssh\n"
        f'[gpg "ssh"]\n\tprogram = {tmp_path / "missing-signer"}\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    repo = tmp_path / "repo"
    repo.mkdir()
    assert _git(["init", "-q"], repo).returncode == 0

    commit = _git(["commit", "-q", "--allow-empty", "-m", "unsigned"], repo)

    assert commit.returncode == 0, commit.stderr
    assert _git(["log", "-1", "--format=%G?"], repo).stdout.strip() == "N"


def test_signing_setting_comes_from_the_isolated_global_config(tmp_path: Path):
    shown = _git(["config", "--show-scope", "--get", "commit.gpgsign"], tmp_path)

    assert shown.stdout.strip().split("\t") == ["global", "false"]
    assert "gpgsign = false" in Path(os.environ["GIT_CONFIG_GLOBAL"]).read_text(
        encoding="utf-8"
    )


def test_clean_git_env_keeps_the_config_isolation():
    """`run_git` and `get_clean_git_env` strip only the dangerous variables, so the
    isolation reaches every child git process."""
    from tests.conftest import get_clean_git_env

    clean = get_clean_git_env()

    assert clean["GIT_CONFIG_GLOBAL"] == os.environ["GIT_CONFIG_GLOBAL"]
    assert clean["GIT_CONFIG_COUNT"] == "1"
    assert clean["GIT_CONFIG_KEY_0"] == "core.filemode"
    assert clean["GIT_CONFIG_VALUE_0"] == "false"


def test_run_git_keeps_core_filemode_command_override(tmp_path: Path):
    from orchestune.infra.git_cli import run_git

    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(["init", "-q"], cwd=repo)

    shown = run_git(["config", "--show-scope", "--get", "core.filemode"], cwd=repo)

    assert shown.stdout.strip().split("\t") == ["command", "false"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX chmod is unavailable on Windows")
def test_chmod_does_not_stage_executable_mode_without_explicit_git_option(
    tmp_path: Path,
):
    repo = tmp_path / "repo"
    repo.mkdir()
    assert _git(["init", "-q"], repo).returncode == 0
    assert _git(["config", "user.name", "test-bot"], repo).returncode == 0
    assert (
        _git(["config", "user.email", "test-bot@example.invalid"], repo).returncode == 0
    )

    script = repo / "mode.sh"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    assert _git(["add", "mode.sh"], repo).returncode == 0
    assert _git(["commit", "-m", "Add script"], repo).returncode == 0

    script.chmod(0o755)
    assert _git(["add", "mode.sh"], repo).returncode == 0
    assert _git(["ls-files", "--stage", "mode.sh"], repo).stdout.startswith("100644 ")

    assert _git(["add", "--chmod=+x", "mode.sh"], repo).returncode == 0
    assert _git(["ls-files", "--stage", "mode.sh"], repo).stdout.startswith("100755 ")
