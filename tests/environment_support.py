"""Isolate process environment settings inherited by the test suite."""

import os
import shutil
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from orchestune.infra.git_cli import DANGEROUS_GIT_ENV_VARS


@pytest.fixture
def worktree_tmp_path(request: pytest.FixtureRequest) -> Iterator[Path]:
    """Create test scratch beneath this worktree to exercise ancestor discovery."""
    path = (
        Path(request.config.rootpath)
        / ".orchestune"
        / "tmp"
        / f"pytest-worktree-{uuid.uuid4().hex}"
    )
    path.mkdir(parents=True, exist_ok=False)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture(scope="session")
def _isolated_gitconfig(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """#1335: the only global git config test processes read.

    Commits must not depend on the developer's signing setup, so signing is off.
    `init.defaultBranch` stays unset to keep git's built-in default, as on CI.
    The system config stays in effect: it belongs to the installed git (Git for
    Windows enables `core.autocrlf` there) and tests rely on those defaults.
    """
    path = tmp_path_factory.mktemp("gitconfig") / "gitconfig"
    path.write_text(
        "[user]\n"
        "\tname = Orchestune Test\n"
        "\temail = test@example.invalid\n"
        "[commit]\n"
        "\tgpgsign = false\n"
        "[tag]\n"
        "\tgpgsign = false\n",
        encoding="utf-8",
    )
    return path


@pytest.fixture(autouse=True)
def _isolate_git_env(monkeypatch: pytest.MonkeyPatch, _isolated_gitconfig: Path):
    """Ensure tests run in an isolated Git environment where GIT_* variables are stripped
    and the developer's global git config is not read (#1335). Keep filemode
    detection disabled so Git mode staging behaves the same across operating systems (#1823)."""
    for var in DANGEROUS_GIT_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(_isolated_gitconfig))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.filemode")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")
    yield


@pytest.fixture(autouse=True)
def _isolate_github_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep ambient GitHub credentials, host overrides and Orchestune state out.

    #1248: a shell launched by a dispatcher or completion exports ``ORCHESTUNE_*``
    (report path, CI evidence, base resolution); tests set what they need.
    """
    for name in [key for key in os.environ if key.startswith("ORCHESTUNE_")]:
        monkeypatch.delenv(name, raising=False)
    for name in (
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GH_ENTERPRISE_TOKEN",
        "GITHUB_ENTERPRISE_TOKEN",
        "GH_HOST",
    ):
        monkeypatch.delenv(name, raising=False)
