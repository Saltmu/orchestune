"""Shared repository configuration file discovery without workflow dependencies."""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import orchestune.config_contracts as config_contracts

ConfigSourceName = Literal["pyproject.toml", "orchestune.toml"]

_TOML_LOAD_ERRORS = (
    OSError,
    UnicodeDecodeError,
    tomllib.TOMLDecodeError,
    RecursionError,
)


def _normalize_key_path(path: tuple[str, ...]) -> tuple[str, ...]:
    normalized: list[str] = []
    for idx, seg in enumerate(path):
        if idx == 1 and normalized[0] in ("execution_profiles", "dispatch_profiles"):
            normalized.append(seg)
        else:
            normalized.append(seg.replace("-", "_"))
    return tuple(normalized)


@dataclass(frozen=True)
class LoadedRepositoryConfig:
    """Merged repository configuration with per-key source file attribution."""

    config: dict[str, Any]
    key_sources: dict[tuple[str, ...], ConfigSourceName]
    loaded_files: tuple[ConfigSourceName, ...]

    def source_for_key(self, *path: str) -> ConfigSourceName | None:
        """Return the defining file for a top-level or nested configuration key."""
        if not path:
            return None
        return self.key_sources.get(_normalize_key_path(path))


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


def resolve_primary_checkout_root(checkout_root: str | Path) -> Path:
    """Return the primary checkout root when `checkout_root` is a linked worktree.

    Inspects `<checkout_root>/.git` without spawning Git subprocesses:
    - Normal checkouts (`.git` directory) and non-Git directories return the
      resolved `checkout_root` unchanged.
    - Linked worktrees (`.git` file pointing inside `<common_dir>/worktrees/...`)
      resolve to `<common_dir>.parent` when `common_dir.name == ".git"`.
    - Submodules and standalone separate-git-dir checkouts whose gitdir does not
      live under `<common_dir>/worktrees` return `checkout_root` unchanged.
    """
    root = Path(checkout_root).resolve()
    git_marker = root / ".git"
    if not git_marker.is_file():
        return root
    try:
        marker = git_marker.read_text(encoding="utf-8").strip()
    except OSError:
        return root
    prefix, _, raw_git_dir = marker.partition(":")
    if prefix != "gitdir" or not raw_git_dir.strip():
        return root
    git_dir = Path(raw_git_dir.strip())
    git_dir = (
        (root / git_dir).resolve() if not git_dir.is_absolute() else git_dir.resolve()
    )

    commondir_file = git_dir / "commondir"
    common_dir: Path | None = None
    if commondir_file.is_file():
        try:
            raw_common = commondir_file.read_text(encoding="utf-8").strip()
        except OSError:
            raw_common = ""
        if raw_common:
            common_path = Path(raw_common)
            common_dir = (
                (git_dir / common_path).resolve()
                if not common_path.is_absolute()
                else common_path.resolve()
            )
    elif git_dir.parent.name == "worktrees":
        common_dir = git_dir.parent.parent.resolve()

    if common_dir is None or not git_dir.is_relative_to(common_dir / "worktrees"):
        return root
    if common_dir.name == ".git":
        return common_dir.parent.resolve()
    return root


def _load_pyproject_orchestune_table_with_presence(
    pyproject_toml: Path,
) -> tuple[dict[str, Any], bool]:
    if not pyproject_toml.exists():
        return {}, False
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
    if "orchestune" not in tool:
        return {}, False
    config = tool["orchestune"]
    if not isinstance(config, dict):
        raise config_contracts.ConfigError(
            f"{pyproject_toml}: [tool.orchestune] must be a table"
        )
    return config, True


def load_pyproject_orchestune_table(pyproject_toml: Path) -> dict[str, Any]:
    """Load the `[tool.orchestune]` table from pyproject.toml, or `{}` if absent."""
    config, _ = _load_pyproject_orchestune_table_with_presence(pyproject_toml)
    return config


def _load_pyproject_orchestune_table(pyproject_toml: Path) -> dict[str, Any]:
    return load_pyproject_orchestune_table(pyproject_toml)


def _load_orchestune_toml_with_presence(
    orchestune_toml: Path,
) -> tuple[dict[str, Any], bool]:
    if not orchestune_toml.exists():
        return {}, False
    try:
        with open(orchestune_toml, "rb") as f:
            return tomllib.load(f), True
    except _TOML_LOAD_ERRORS as e:
        raise config_contracts.ConfigError(
            f"failed to load {orchestune_toml}: {e}"
        ) from e


def _load_orchestune_toml(orchestune_toml: Path) -> dict[str, Any]:
    config, _ = _load_orchestune_toml_with_presence(orchestune_toml)
    return config


def _record_table_sources(
    table: Mapping[str, Any],
    source: ConfigSourceName,
    key_sources: dict[tuple[str, ...], ConfigSourceName],
    *,
    _path: tuple[str, ...] = (),
) -> None:
    normalize_aliases = not (
        len(_path) == 1 and _path[0] in ("execution_profiles", "dispatch_profiles")
    )
    for key, val in table.items():
        seg = key.replace("-", "_") if normalize_aliases else key
        current_path = (*_path, seg)
        if not isinstance(val, dict):
            stale_prefix_len = len(current_path)
            for existing in list(key_sources):
                if (
                    len(existing) > stale_prefix_len
                    and existing[:stale_prefix_len] == current_path
                ):
                    del key_sources[existing]
        key_sources[current_path] = source
        if isinstance(val, dict):
            _record_table_sources(val, source, key_sources, _path=current_path)


def merge_config_tables(
    base: Mapping[str, Any],
    override: Mapping[str, Any],
) -> dict[str, Any]:
    """Merge override onto base per-key (recursively for nested tables)."""
    return _merge_config_tables(dict(base), dict(override))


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
    of ``execution_profiles`` and ``dispatch_profiles`` are literal profile
    identifiers and are never alias-collapsed, whereas target and setting keys
    beneath a profile are.
    """
    normalize_aliases = not (
        len(_path) == 1 and _path[0] in ("execution_profiles", "dispatch_profiles")
    )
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


def find_and_load_config_with_sources(
    checkout_root: str | Path,
    *,
    primary_root: str | Path | None = None,
) -> LoadedRepositoryConfig:
    """Load and merge repository configuration with per-key source attribution.

    Precedence order (lowest to highest):
    1. `<checkout_root>/pyproject.toml` `[tool.orchestune]`
    2. `<primary_root>/orchestune.toml` (when `checkout_root` is a linked worktree)
    3. `<checkout_root>/orchestune.toml` (worktree-local override when present)
    """
    checkout = Path(checkout_root)
    primary = (
        Path(primary_root)
        if primary_root is not None
        else resolve_primary_checkout_root(checkout)
    )
    is_linked_worktree = primary.resolve() != checkout.resolve()

    base, has_pyproject = _load_pyproject_orchestune_table_with_presence(
        checkout / "pyproject.toml"
    )
    primary_local: dict[str, Any] = {}
    has_primary_local = False
    if is_linked_worktree:
        primary_local, has_primary_local = _load_orchestune_toml_with_presence(
            primary / "orchestune.toml"
        )
    checkout_local, has_checkout_local = _load_orchestune_toml_with_presence(
        checkout / "orchestune.toml"
    )

    loaded_files: list[ConfigSourceName] = []
    key_sources: dict[tuple[str, ...], ConfigSourceName] = {}
    merged: dict[str, Any] = {}

    if has_pyproject:
        loaded_files.append("pyproject.toml")
        _record_table_sources(base, "pyproject.toml", key_sources)
        merged = base

    if has_primary_local:
        loaded_files.append("orchestune.toml")
        _record_table_sources(primary_local, "orchestune.toml", key_sources)
        merged = (
            _merge_config_tables(merged, primary_local) if merged else primary_local
        )

    if has_checkout_local:
        if "orchestune.toml" not in loaded_files:
            loaded_files.append("orchestune.toml")
        _record_table_sources(checkout_local, "orchestune.toml", key_sources)
        merged = (
            _merge_config_tables(merged, checkout_local) if merged else checkout_local
        )

    return LoadedRepositoryConfig(
        config=merged,
        key_sources=key_sources,
        loaded_files=tuple(loaded_files),
    )


def find_and_load_config_file(
    checkout_root: str | Path,
    *,
    primary_root: str | Path | None = None,
) -> dict[str, Any]:
    """Load and merge configuration from pyproject.toml and orchestune.toml.

    Uses `<checkout_root>/pyproject.toml`'s `[tool.orchestune]` table as the
    repository base and overlays git-ignored `orchestune.toml` on top (#2127,
    #2130). When invoked from a linked worktree (`primary_root != checkout_root`),
    `<primary_root>/orchestune.toml` is applied first and an explicit
    `<checkout_root>/orchestune.toml` overlays it per-key with highest
    precedence. Missing files return an empty dict.

    Shared by orchestune-dag, orchestune-dispatch, orchestune-provision, and
    orchestune agent complete so all agree on the same discovery order and error
    semantics (#404 review, #2127, #2130).
    """
    return find_and_load_config_with_sources(
        checkout_root, primary_root=primary_root
    ).config
