"""Language resolution and toggle helpers for Orchestune TUI."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Literal

Lang = Literal["ja", "en"]


def resolve_lang(
    explicit: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    default: Lang = "ja",
) -> Lang:
    """Resolve UI language from explicit flag, ORCHESTUNE_LANG, or locale."""
    if explicit is not None:
        normalized = explicit.strip().lower()
        if normalized.startswith("en"):
            return "en"
        if normalized.startswith("ja"):
            return "ja"

    environ = os.environ if env is None else env
    for key in ("ORCHESTUNE_LANG", "LC_ALL", "LANG"):
        raw = environ.get(key)
        if not raw:
            continue
        lowered = raw.strip().lower()
        if lowered.startswith("en"):
            return "en"
        if lowered.startswith("ja"):
            return "ja"

    return default


def toggle_lang(lang: Lang) -> Lang:
    """Switch between Japanese and English."""
    return "en" if lang == "ja" else "ja"
