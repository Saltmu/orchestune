"""Read-only `orchestune reviewer resolve` for interactive review selection."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from orchestune.claim.workspace import resolve_checkout_roots
from orchestune.config_contracts import ConfigError
from orchestune.dispatch.config.schema import (
    extract_reviewer_by_target,
    validate_toml_config,
)
from orchestune.dispatch.reviewer import resolve_reviewer_bot
from orchestune.infra.repository_config import (
    LoadedRepositoryConfig,
    find_and_load_config_with_sources,
)
from orchestune.targets.contracts import ReviewerBot, ReviewerBotSetting

_OVERRIDES = ("claude", "codex", "skip")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="orchestune reviewer",
        description=(
            "Resolve the interactive review bot from checkout config (read-only)."
        ),
    )
    commands = parser.add_subparsers(dest="command", required=True)
    resolve = commands.add_parser(
        "resolve",
        help="print claude, codex, or skip for one target",
        description=(
            "Read checkout config and print one reviewer. "
            "Does not post to GitHub or change files."
        ),
    )
    resolve.add_argument(
        "--target",
        required=True,
        help="concrete execution target, for example codex-cli",
    )
    resolve.add_argument(
        "--override",
        choices=_OVERRIDES,
        help="explicit claude, codex, or skip; wins over config",
    )
    resolve.add_argument("--json", action="store_true", help="print a JSON object")
    return parser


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


def _emit(payload: dict[str, str], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, sort_keys=True))
        return
    print(payload["reviewer"])


def _checkout_roots(explicit: Path | None) -> tuple[Path | None, Path]:
    if explicit is not None:
        return None, explicit
    primary, checkout = resolve_checkout_roots(Path.cwd())
    return primary, checkout


def _payload(
    root: Path, target: str, reviewer: str, source: str, config_source: str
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
        return _payload(root, target, override, "override", "unreadable")
    return _payload(
        root,
        target,
        override,
        "override",
        _format_loaded_files(loaded.loaded_files),
    )


def main(
    argv: Sequence[str] | None = None, *, checkout_root: Path | None = None
) -> int:
    """Print one reviewer, or exit 1 without guessing when resolution fails."""
    args = _parser().parse_args(argv)
    primary_root, root = _checkout_roots(checkout_root)
    if args.override is not None:
        _emit(
            _with_override(root, args.target, args.override, primary_root=primary_root),
            args.json,
        )
        return 0
    try:
        validated, loaded = _load_config(root, primary_root=primary_root)
        reviewer, source = _resolved(validated, args.target)
    except ConfigError as error:
        print(f"orchestune reviewer: {error}", file=sys.stderr)
        return 1
    except ValueError:
        print(
            "orchestune reviewer: cannot resolve a reviewer for target "
            f"{args.target!r}",
            file=sys.stderr,
        )
        return 1
    _emit(
        _payload(
            root,
            args.target,
            reviewer,
            source,
            _resolve_config_source(loaded, source, args.target),
        ),
        args.json,
    )
    return 0
