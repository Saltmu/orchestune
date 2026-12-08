"""Session-scoped template git repository helpers for fast, isolated tests."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from orchestune.infra.git_cli import get_clean_git_env


def _run_template_git(args: list[str], cwd: Path, env: dict[str, str]) -> None:
    subprocess.run(
        ["git", "-c", "maintenance.auto=false", "-c", "gc.auto=0", *args],
        cwd=str(cwd),
        env=env,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def create_template_git_repo(
    root: Path,
    *,
    with_initial_commit: bool = True,
    gitconfig_path: Path | None = None,
) -> Path:
    """Initialize a clean template git repository at ``root``."""
    root.mkdir(parents=True, exist_ok=True)
    extra_env = (
        {"GIT_CONFIG_GLOBAL": str(gitconfig_path)}
        if gitconfig_path is not None
        else None
    )
    env = get_clean_git_env(extra_env)
    _run_template_git(["init", "-b", "main"], root, env)
    _run_template_git(["config", "user.name", "Test User"], root, env)
    _run_template_git(["config", "user.email", "test@example.com"], root, env)
    if with_initial_commit:
        (root / "README.md").write_text("initial\n", encoding="utf-8")
        _run_template_git(["add", "README.md"], root, env)
        _run_template_git(["commit", "-m", "initial commit"], root, env)
    return root


def _assert_no_template_paths_in_git_dir(git_dir: Path, template_dir: Path) -> None:
    """Verify copied ``.git/`` metadata contains no absolute template paths."""
    forbidden = {
        str(template_dir),
        str(template_dir.resolve()),
        template_dir.as_posix(),
        template_dir.resolve().as_posix(),
    }
    for item in git_dir.rglob("*"):
        if not item.is_file():
            continue
        raw = item.read_bytes()
        if b"\x00" in raw:
            continue
        text = raw.decode("utf-8", errors="ignore")
        for needle in forbidden:
            if needle and needle in text:
                raise AssertionError(
                    f"Copied git metadata {item} contains template path {needle!r}"
                )


def clone_template_git_repo(template_dir: Path, dest: Path) -> Path:
    """Copy ``template_dir`` into ``dest`` as an isolated working repository."""
    shutil.copytree(template_dir, dest)
    _assert_no_template_paths_in_git_dir(dest / ".git", template_dir)
    return dest
