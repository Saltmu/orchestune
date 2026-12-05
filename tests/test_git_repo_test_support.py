"""Tests for session-scoped template git repository fixtures and isolation."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from orchestune.infra.git_cli import get_clean_git_env, run_git
from tests.git_repo_test_support import (
    clone_template_git_repo,
    create_template_git_repo,
)


def _git_stdout(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=get_clean_git_env(),
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def test_git_repo_factory_creates_isolated_repositories(
    git_repo_factory: Callable[..., Path],
    _template_git_repo: Path,
) -> None:
    repo_a = git_repo_factory("repo_a")
    repo_b = git_repo_factory("repo_b")

    assert repo_a != repo_b
    assert (repo_a / "README.md").is_file()
    assert (repo_b / "README.md").is_file()

    template_head = _git_stdout(_template_git_repo, "rev-parse", "HEAD")
    assert _git_stdout(repo_a, "rev-parse", "HEAD") == template_head
    assert _git_stdout(repo_b, "rev-parse", "HEAD") == template_head

    # Mutate repo_a: new branch, config change, and commit
    assert run_git(["checkout", "-b", "feat/isolated"], cwd=repo_a).returncode == 0
    assert run_git(["config", "user.name", "Mutated User"], cwd=repo_a).returncode == 0
    (repo_a / "extra.txt").write_text("only in a\n", encoding="utf-8")
    assert run_git(["add", "extra.txt"], cwd=repo_a).returncode == 0
    assert run_git(["commit", "-m", "commit in a"], cwd=repo_a).returncode == 0

    # repo_b and the session template must remain completely unaffected
    assert _git_stdout(repo_b, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert _git_stdout(repo_b, "rev-parse", "HEAD") == template_head
    assert _git_stdout(repo_b, "config", "user.name") == "Test User"
    assert not (repo_b / "extra.txt").exists()

    assert (
        _git_stdout(_template_git_repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    )
    assert _git_stdout(_template_git_repo, "rev-parse", "HEAD") == template_head
    assert _git_stdout(_template_git_repo, "config", "user.name") == "Test User"
    assert not (_template_git_repo / "extra.txt").exists()


def test_git_repo_factory_without_initial_commit_has_no_head(
    git_repo_factory: Callable[..., Path],
) -> None:
    repo = git_repo_factory("empty_repo", with_initial_commit=False)
    assert (repo / ".git").is_dir()
    assert not (repo / "README.md").exists()
    res = run_git(["rev-parse", "--verify", "HEAD"], cwd=repo, check=False)
    assert res.returncode != 0


def test_clone_template_git_repo_rejects_absolute_template_paths_in_git_dir(
    tmp_path: Path,
) -> None:
    template = create_template_git_repo(tmp_path / "tmpl")
    (template / ".git" / "leaked-path").write_text(
        f"path={template.resolve().as_posix()}\n",
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match="contains template path"):
        clone_template_git_repo(template, tmp_path / "copy")
