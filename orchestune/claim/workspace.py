"""Workspace identity and root path resolution for task claim operations."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any

from orchestune.config_contracts import ConfigError
from orchestune.infra.git_cli import get_git_repository_paths, run_git
from orchestune.infra.repository_config import find_and_load_config_file


@dataclass(frozen=True)
class ClaimWorkspace:
    """Canonical workspace identity and paths for task claim operations."""

    repository_identity: str
    run_state_path: Path
    lock_path: Path
    worktree_root: Path
    repository_root: Path
    common_dir: Path


def resolve_relative_to(
    primary_root: Path, explicit_path: str | Path | None, default: str
) -> Path:
    if explicit_path is None:
        return primary_root / default
    path_obj = Path(explicit_path)
    return (
        path_obj.resolve()
        if path_obj.is_absolute()
        else (primary_root / path_obj).resolve()
    )


def resolve_primary_root(toplevel: Path, common_dir: Path) -> Path:
    """Return the primary checkout root for normal and linked worktrees.

    ``git-common-dir`` points at the primary checkout's ``.git`` directory for
    linked worktrees. For submodules and repositories created with
    ``--separate-git-dir`` it points elsewhere, so their checkout ``toplevel``
    remains the only safe root for relative shared paths.
    """
    git_marker = toplevel / ".git"
    if not git_marker.is_file():
        return toplevel
    try:
        marker = git_marker.read_text(encoding="utf-8").strip()
        prefix, _, raw_git_dir = marker.partition(":")
        if prefix != "gitdir" or not raw_git_dir.strip():
            return toplevel
        git_dir = Path(raw_git_dir.strip())
        if not git_dir.is_absolute():
            git_dir = (toplevel / git_dir).resolve()
        else:
            git_dir = git_dir.resolve()
    except OSError:
        return toplevel

    worktree_metadata = common_dir / "worktrees"
    if git_dir.is_relative_to(worktree_metadata):
        configured_worktree = _read_core_worktree(common_dir, toplevel)
        if configured_worktree is not None:
            return configured_worktree
        if common_dir.name == ".git":
            return common_dir.parent
        raise ValueError(
            "cannot determine the primary checkout for an external git directory; "
            "configure core.worktree or provide absolute shared paths"
        )
    return toplevel


def resolve_checkout_roots(target_cwd: Path) -> tuple[Path, Path]:
    """Return `(primary_root, checkout_root)` for `target_cwd`.

    Falls back to the resolved `target_cwd` for both when Git cannot identify
    the repository. A `ValueError` that prevents determining the primary
    checkout is not swallowed.
    """
    try:
        toplevel, common_dir = get_git_repository_paths(target_cwd)
        primary_root = resolve_primary_root(toplevel, common_dir)
        checkout_root = toplevel
    except (subprocess.CalledProcessError, OSError, RuntimeError):
        primary_root = target_cwd.resolve()
        checkout_root = target_cwd.resolve()
    return primary_root, checkout_root


def _read_core_worktree(common_dir: Path, toplevel: Path) -> Path | None:
    """Read an optional external-git-dir ``core.worktree`` declaration."""
    config_path = common_dir / "config"
    try:
        result = run_git(
            ["config", "--file", str(config_path), "--get", "core.worktree"],
            cwd=toplevel,
            check=False,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    if not value:
        return None
    worktree = Path(value)
    return (
        (common_dir / worktree).resolve()
        if not worktree.is_absolute()
        else worktree.resolve()
    )


def _configured_workspace_path(
    config: Mapping[str, Any],
    kebab_key: str,
    snake_key: str,
) -> str | None:
    """Read an optional string path from config, checking kebab-case then snake_case."""
    raw = config.get(kebab_key)
    if raw is None:
        raw = config.get(snake_key)
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ConfigError(
            f"Configuration '{kebab_key}' must be a string, got {type(raw).__name__}"
        )
    stripped = raw.strip()
    if not stripped:
        raise ConfigError(f"Configuration '{kebab_key}' must not be empty")
    return stripped


def resolve_claim_workspace(
    cwd: str | Path | None = None,
    *,
    explicit_state_path: str | Path | None = None,
    explicit_worktree_root: str | Path | None = None,
) -> ClaimWorkspace:
    """Resolve the repository root and shared state directory for claim operations.

    Resolves primary checkout, linked worktrees, and subdirectories to the same
    canonical repository identity, run_state.json path, and run_state.lock path.

    Priority order:
      1. Explicit arguments (`explicit_state_path` / `explicit_worktree_root`)
      2. Repository TOML config (`orchestune.toml` -> `pyproject.toml` `[tool.orchestune]`)
      3. Legacy defaults (`"run_state.json"` / `"worktrees"`)

    `explicit_worktree_root`（#943レビュー対応(Codex P1, round4)）: dispatchは
    `DispatcherConfig.worktree_root`をデフォルト値（`<repo>/worktrees`）以外へ
    設定できる。指定しない場合、claimは既定値へ固定してしまい、実際にagentが
    起動されるディレクトリと、dispatch自身のjournal復元・GCが参照する
    `config.worktree_root`が食い違ってしまう。

    Relative shared paths use the primary checkout for linked worktrees. For
    submodules and standalone external git directories, they use the checkout
    returned by ``git rev-parse --show-toplevel``. An external common directory
    with linked worktrees must declare ``core.worktree`` (or use absolute paths)
    so the primary checkout can be identified without guessing.
    """
    toplevel, common_dir = get_git_repository_paths(cwd)
    explicit_paths_are_absolute = all(
        path is not None and Path(path).is_absolute()
        for path in (explicit_state_path, explicit_worktree_root)
    )
    primary_root = (
        toplevel
        if explicit_paths_are_absolute
        else resolve_primary_root(toplevel, common_dir)
    )
    repository_identity = common_dir.as_posix()

    config: Mapping[str, Any] = {}
    if explicit_state_path is None or explicit_worktree_root is None:
        config = find_and_load_config_file(primary_root)

    effective_state_path: str | Path | None = (
        explicit_state_path
        if explicit_state_path is not None
        else _configured_workspace_path(config, "run-state-path", "run_state_path")
    )
    effective_worktree_root: str | Path | None = (
        explicit_worktree_root
        if explicit_worktree_root is not None
        else _configured_workspace_path(config, "worktree-root", "worktree_root")
    )

    run_state_path = resolve_relative_to(
        primary_root, effective_state_path, "run_state.json"
    )
    lock_path = run_state_path.with_suffix(".lock")
    worktree_root = resolve_relative_to(
        primary_root, effective_worktree_root, "worktrees"
    )

    return ClaimWorkspace(
        repository_identity=repository_identity,
        run_state_path=run_state_path,
        lock_path=lock_path,
        worktree_root=worktree_root,
        repository_root=toplevel,
        common_dir=common_dir,
    )


def normalize_repository_identity(value: str | None) -> str | None:
    """Normalize Windows path spelling and trailing separators."""
    if value is None:
        return None
    if re.match(r"^[A-Za-z]:[\\/]", value) or value.startswith(r"\\"):
        posix = PureWindowsPath(value).as_posix()
        if len(posix) >= 2 and posix[1] == ":" and posix[0].islower():
            posix = posix[0].upper() + posix[1:]
        if re.fullmatch(r"[A-Z]:/", posix):
            return posix
        value = posix
    return value.rstrip("/") or value[:1]


def repository_identities_equal(expected: str, recorded: str | None) -> bool:
    """Compare repository identities, including legacy absolute checkout paths."""
    expected_path = normalize_repository_identity(expected)
    recorded_path = normalize_repository_identity(recorded)
    if expected_path is None or recorded_path is None:
        return False
    if expected_path == recorded_path:
        return True
    return any(
        re.match(r"^(?:[A-Z]:)?/", root) and git_dir == f"{root.rstrip('/')}/.git"
        for root, git_dir in (
            (expected_path, recorded_path),
            (recorded_path, expected_path),
        )
    )


def check_repository_identity_match(
    expected_identity: str,
    recorded_identity: str | None,
) -> bool:
    """Check if the recorded repository identity matches the current workspace.

    A None recorded_identity is treated as compatible (legacy / uninitialized state).
    """
    if recorded_identity is None:
        return True
    return repository_identities_equal(expected_identity, recorded_identity)


def assert_repository_identity_match(
    expected_identity: str,
    recorded_identity: str | None,
) -> None:
    """Assert that the recorded repository identity matches the current workspace.

    Raises:
        ValueError: If recorded_identity is not None and does not match expected_identity.
    """
    if not check_repository_identity_match(expected_identity, recorded_identity):
        raise ValueError(
            f"Repository identity mismatch: expected '{expected_identity}', got '{recorded_identity}'"
        )
