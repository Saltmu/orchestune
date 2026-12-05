"""Shared git worktree fixture builder for complete CI evidence tests."""

from __future__ import annotations

import subprocess
from pathlib import Path


def make_git_worktree(tmp_path: Path) -> Path:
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
    (repo / "file.txt").write_text("initial\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".orchestune/ci/\n", encoding="utf-8")

    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        ["git", "commit", "-m", "initial commit"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    return repo
