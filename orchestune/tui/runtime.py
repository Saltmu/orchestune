"""TUI availability detection and fallback guidance without importing textual."""

from __future__ import annotations

import importlib.util
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

TuiMode = Literal["auto", "tui", "plain"]

_TRUTHY_ENV = frozenset({"1", "true", "yes", "on"})


@dataclass(frozen=True)
class TuiAvailability:
    """Decision on whether to launch the Textual TUI or fall back."""

    available: bool
    use_tui: bool
    reason: str


def is_textual_installed() -> bool:
    """Return True when the optional ``textual`` package can be imported."""
    return importlib.util.find_spec("textual") is not None


def _is_truthy(value: str | None) -> bool:
    if value is None:
        return False
    return value.strip().lower() in _TRUTHY_ENV


def resolve_tui_launch(
    mode: TuiMode,
    *,
    stdin_tty: bool,
    stdout_tty: bool,
    env: Mapping[str, str] | None = None,
    textual_installed: bool | None = None,
) -> TuiAvailability:
    """Decide whether to launch TUI based on mode, TTY, environment, and textual."""
    environ = os.environ if env is None else env
    installed = (
        is_textual_installed() if textual_installed is None else textual_installed
    )

    if mode == "plain":
        return TuiAvailability(
            available=installed, use_tui=False, reason="plain_requested"
        )

    if not stdin_tty or not stdout_tty:
        return TuiAvailability(available=installed, use_tui=False, reason="non_tty")

    if not installed:
        return TuiAvailability(available=False, use_tui=False, reason="missing_textual")

    if mode == "auto":
        if _is_truthy(environ.get("ORCHESTUNE_CLI_PLAIN")):
            return TuiAvailability(available=True, use_tui=False, reason="plain_env")
        if _is_truthy(environ.get("CI")):
            return TuiAvailability(available=True, use_tui=False, reason="ci_env")

    return TuiAvailability(available=True, use_tui=True, reason="ready")


def missing_textual_guidance(
    lang: str = "ja", *, fallback_command: str | None = None
) -> str:
    """Return a concise installation hint when ``orchestune[tui]`` is absent."""
    if lang == "en":
        lines = [
            'Textual TUI requires the optional "tui" dependency.',
            'Install it with: uv tool install "orchestune[tui]"  (or: pip install "orchestune[tui]")',
        ]
        if fallback_command:
            lines.append(f"Alternative without TUI: {fallback_command}")
        return "\n".join(lines)

    lines = [
        "Textual TUI を利用するにはオプショナル依存 `orchestune[tui]` が必要です。",
        '導入コマンド: uv tool install "orchestune[tui]" （または pip install "orchestune[tui]"）',
    ]
    if fallback_command:
        lines.append(f"TUI なしでの代替コマンド: {fallback_command}")
    return "\n".join(lines)
