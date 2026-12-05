"""Reviewer selection policy for autonomous dispatch runs and interactive CLI."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from orchestune.claim.workspace import resolve_checkout_roots
from orchestune.config_contracts import ConfigError
from orchestune.dispatch.config.schema import (
    extract_reviewer_by_target,
    validate_toml_config,
)
from orchestune.infra.repository_config import (
    LoadedRepositoryConfig,
    find_and_load_config_with_sources,
)
from orchestune.targets.contracts import (
    ReviewerBot as ReviewerBot,
)
from orchestune.targets.contracts import (
    ReviewerBotSetting as ReviewerBotSetting,
)

REVIEWER_OVERRIDES = ("claude", "codex", "skip")

_AUTO_REVIEWER_BY_TARGET: dict[str, ReviewerBot] = {
    "claude-cli": "codex",
    "cloud-routine": "codex",
    "codex-cli": "claude",
    "codex-cloud": "claude",
    "agy-cli": "claude",
    "grok-cli": "claude",
}


def resolve_reviewer_bot(
    setting: ReviewerBotSetting,
    resolved_target_name: str,
    overrides: Mapping[str, ReviewerBot] | None = None,
) -> ReviewerBot | None:
    """Resolve an explicit or cross-vendor reviewer without side effects.

    An explicit ``claude``/``codex`` setting always wins. For ``auto``, a
    ``[reviewer_by_target]`` entry (``overrides``, #1560) replaces the built-in
    cross-vendor default of that one target; unlisted targets keep it.

    Generic targets such as ``local`` return ``None`` for ``auto`` unless the
    configuration names a reviewer, because the execution vendor cannot be
    inferred reliably from an arbitrary command.
    """
    if setting == "claude" or setting == "codex":
        return setting
    if setting != "auto":
        raise ValueError(f"unsupported reviewer bot: {setting}")
    if overrides and resolved_target_name in overrides:
        return overrides[resolved_target_name]
    return _AUTO_REVIEWER_BY_TARGET.get(resolved_target_name)


def reviewer_for_installed_vendors(
    setting: ReviewerBotSetting,
    target_name: str,
    overrides: Mapping[str, ReviewerBot] | None = None,
    installed: frozenset[str] | None = None,
) -> ReviewerBot | None:
    """Prefer the sole installed review vendor for an unoverridden auto target."""
    reviewer = resolve_reviewer_bot(setting, target_name, overrides)
    if setting != "auto" or (overrides and target_name in overrides):
        return reviewer
    vendors = (installed or frozenset()) & {"claude", "codex"}
    if reviewer is not None and len(vendors) == 1:
        return "claude" if "claude" in vendors else "codex"
    return reviewer


def _format_loaded_files(loaded_files: Sequence[str]) -> str:
    if not loaded_files:
        return "none"
    return "+".join(loaded_files)


def _resolve_config_source(
    loaded: LoadedRepositoryConfig,
    source: str,
    target: str,
) -> str:
    if source == "reviewer-bot":
        return loaded.source_for_key("reviewer_bot") or _format_loaded_files(
            loaded.loaded_files
        )
    if source == "reviewer_by_target":
        return (
            loaded.source_for_key("reviewer_by_target", target)
            or loaded.source_for_key("reviewer_by_target")
            or _format_loaded_files(loaded.loaded_files)
        )
    return _format_loaded_files(loaded.loaded_files)


def _load_config(
    checkout_root: Path,
    *,
    primary_root: Path | None = None,
) -> tuple[dict[str, Any], LoadedRepositoryConfig]:
    loaded = find_and_load_config_with_sources(checkout_root, primary_root=primary_root)
    if not loaded.config:
        return {}, loaded
    return validate_toml_config(loaded.config), loaded


def _selection_source(
    setting: str,
    target: str,
    table: Mapping[str, ReviewerBot],
    override: str | None,
) -> str:
    if override is not None:
        return "override"
    if setting in {"claude", "codex"}:
        return "reviewer-bot"
    if target in table:
        return "reviewer_by_target"
    return "builtin"


def _resolved(loaded: Mapping[str, Any], target: str) -> tuple[str, str]:
    table = extract_reviewer_by_target(dict(loaded))
    setting = cast(ReviewerBotSetting, loaded.get("reviewer_bot", "auto"))
    source = _selection_source(setting, target, table, None)
    reviewer = resolve_reviewer_bot(setting, target, table)
    if reviewer is None:
        raise ValueError(target)
    return reviewer, source


def _checkout_roots(explicit: Path | None) -> tuple[Path | None, Path]:
    if explicit is not None:
        return None, explicit
    primary, checkout = resolve_checkout_roots(Path.cwd())
    return primary, checkout


def _payload(
    target: str, reviewer: str, source: str, config_source: str
) -> dict[str, str]:
    return {
        "config_source": config_source,
        "reviewer": reviewer,
        "source": source,
        "target": target,
    }


def _with_override(
    root: Path, target: str, override: str, *, primary_root: Path | None = None
) -> dict[str, str]:
    try:
        _, loaded = _load_config(root, primary_root=primary_root)
    except ConfigError:
        return _payload(target, override, "override", "unreadable")
    return _payload(
        target,
        override,
        "override",
        _format_loaded_files(loaded.loaded_files),
    )


def resolve_interactive_reviewer(
    target: str,
    *,
    override: str | None = None,
    checkout_root: Path | None = None,
) -> dict[str, str]:
    """Resolve the interactive review bot payload from checkout config."""
    primary_root, root = _checkout_roots(checkout_root)
    if override is not None:
        return _with_override(root, target, override, primary_root=primary_root)
    validated, loaded = _load_config(root, primary_root=primary_root)
    reviewer, source = _resolved(validated, target)
    return _payload(
        target,
        reviewer,
        source,
        _resolve_config_source(loaded, source, target),
    )
