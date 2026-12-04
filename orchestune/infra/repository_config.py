"""Shared repository configuration file discovery without workflow dependencies."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import orchestune.config_contracts as config_contracts

_TOML_LOAD_ERRORS = (
    OSError,
    UnicodeDecodeError,
    tomllib.TOMLDecodeError,
    RecursionError,
)


def resolve_repo_root(plan_path: str | Path) -> Path:
    """Locate the Git repository root a plan file lives under.

    Walks upward from `plan_path`'s parent directory looking for a `.git`
    marker (a directory in a normal checkout, or a file pointing at the
    real gitdir in a linked worktree). Outside a Git repository, falls back
    to the plan's own parent directory to preserve pre-#410 behavior.

    Shared by orchestune-dag (dag_cli.py) and orchestune-provision
    (provisioning.py) so that both tools agree on which directory's
    orchestune.toml / pyproject.toml `[tool.orchestune]` table to read when
    `--plan` points to a file nested below the repository root (#410, #418).
    """
    plan_parent = Path(plan_path).resolve().parent
    for candidate in (plan_parent, *plan_parent.parents):
        git_marker = candidate / ".git"
        if git_marker.is_file() or (git_marker / "HEAD").is_file():
            return candidate
    return plan_parent


def _load_pyproject_orchestune_table(pyproject_toml: Path) -> dict[str, Any]:
    if not pyproject_toml.exists():
        return {}
    try:
        with open(pyproject_toml, "rb") as f:
            data = tomllib.load(f)
    except _TOML_LOAD_ERRORS as e:
        raise config_contracts.ConfigError(
            f"failed to load {pyproject_toml}: {e}"
        ) from e
    tool = data.get("tool", {})
    if not isinstance(tool, dict):
        raise config_contracts.ConfigError(f"{pyproject_toml}: [tool] must be a table")
    config = tool.get("orchestune", {})
    if not isinstance(config, dict):
        raise config_contracts.ConfigError(
            f"{pyproject_toml}: [tool.orchestune] must be a table"
        )
    return config


def _load_orchestune_toml(orchestune_toml: Path) -> dict[str, Any]:
    if not orchestune_toml.exists():
        return {}
    try:
        with open(orchestune_toml, "rb") as f:
            return tomllib.load(f)
    except _TOML_LOAD_ERRORS as e:
        raise config_contracts.ConfigError(
            f"failed to load {orchestune_toml}: {e}"
        ) from e


def _merge_config_tables(
    base: dict[str, Any],
    override: dict[str, Any],
    *,
    _path: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Merge override onto base per-key (recursively for nested tables).

    Schema levels match hyphen/underscore aliases across files so overrides
    replace their base alias cleanly without cross-file collisions (while
    duplicate aliases within a single file remain untouched). Direct children
    of ``execution_profiles`` are literal profile identifiers and are never
    alias-collapsed, whereas target and setting keys beneath a profile are.
    """
    normalize_aliases = not (len(_path) == 1 and _path[0] == "execution_profiles")
    merged: dict[str, Any] = dict(base)
    for key, override_val in override.items():
        existing_val: Any = None
        has_existing = False
        norm = key.replace("-", "_")
        if key in merged:
            existing_val = merged[key]
            has_existing = True
        elif normalize_aliases:
            for base_key in list(merged):
                if base_key not in override and base_key.replace("-", "_") == norm:
                    existing_val = merged.pop(base_key)
                    has_existing = True
                    break
        if (
            has_existing
            and isinstance(existing_val, dict)
            and isinstance(override_val, dict)
        ):
            next_seg = norm if normalize_aliases else key
            merged[key] = _merge_config_tables(
                existing_val, override_val, _path=(*_path, next_seg)
            )
        else:
            merged[key] = override_val
    return merged


def find_and_load_config_file(checkout_root: str | Path) -> dict[str, Any]:
    """Load and merge configuration from pyproject.toml and orchestune.toml.

    Uses `<checkout_root>/pyproject.toml`'s `[tool.orchestune]` table as the
    repository base and overlays keys from `<checkout_root>/orchestune.toml` on
    top (#2127). Keys present only in `pyproject.toml` remain active even when a
    local `orchestune.toml` exists; matching keys in `orchestune.toml` take
    precedence. Missing files return an empty dict.

    Shared by orchestune-dag, orchestune-dispatch, orchestune-provision, and
    orchestune complete so all agree on the same discovery order and error
    semantics (#404 review, #2127).
    """
    checkout_root = Path(checkout_root)
    base = _load_pyproject_orchestune_table(checkout_root / "pyproject.toml")
    override = _load_orchestune_toml(checkout_root / "orchestune.toml")
    if not base:
        return override
    if not override:
        return base
    return _merge_config_tables(base, override)
