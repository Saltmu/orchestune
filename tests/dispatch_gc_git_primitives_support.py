"""Shared git repo fixtures for dispatch_gc git primitives tests."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from orchestune.infra.git_cli import DANGEROUS_GIT_ENV_VARS


def _isolated_git_env(isolated_gitconfig: Path) -> dict[str, str]:
    env = dict(os.environ)
    for var in DANGEROUS_GIT_ENV_VARS:
        env.pop(var, None)
    env["GIT_CONFIG_GLOBAL"] = str(isolated_gitconfig)
    env["GIT_CONFIG_COUNT"] = "1"
    env["GIT_CONFIG_KEY_0"] = "core.filemode"
    env["GIT_CONFIG_VALUE_0"] = "false"
    return env


def build_git_remote_template(
    tmp_path_factory: pytest.TempPathFactory, isolated_gitconfig: Path
) -> tuple[Path, Path]:
    env = _isolated_git_env(isolated_gitconfig)
    base = tmp_path_factory.mktemp("gc-git-remote-template")
    remote = base / "remote"
    remote.mkdir()
    subprocess.run(["git", "init", "--bare"], cwd=str(remote), env=env, check=True)
    subprocess.run(
        ["git", "symbolic-ref", "HEAD", "refs/heads/main"],
        cwd=str(remote),
        env=env,
        check=True,
    )

    local = base / "local"
    local.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(local), env=env, check=True)
    subprocess.run(
        ["git", "config", "user.name", "Test User"], cwd=str(local), env=env, check=True
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=str(local),
        env=env,
        check=True,
    )
    (local / "file.txt").write_text("initial", encoding="utf-8")
    subprocess.run(["git", "add", "file.txt"], cwd=str(local), env=env, check=True)
    subprocess.run(
        ["git", "commit", "-m", "initial commit"], cwd=str(local), env=env, check=True
    )
    subprocess.run(
        ["git", "remote", "add", "origin", str(remote)],
        cwd=str(local),
        env=env,
        check=True,
    )
    subprocess.run(
        ["git", "push", "origin", "main"], cwd=str(local), env=env, check=True
    )
    return remote, local


def clone_git_repo_pair(
    tmp_path: Path, git_remote_template: tuple[Path, Path]
) -> tuple[Path, Path]:
    remote_tmpl, local_tmpl = git_remote_template
    remote = tmp_path / "remote"
    local = tmp_path / "local"
    shutil.copytree(remote_tmpl, remote)
    shutil.copytree(local_tmpl, local)
    subprocess.run(
        ["git", "remote", "set-url", "origin", str(remote)], cwd=str(local), check=True
    )
    return remote, local
