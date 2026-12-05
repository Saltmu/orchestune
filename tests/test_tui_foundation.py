"""Unit tests for shared Orchestune TUI foundation (runtime, theme, i18n)."""

from __future__ import annotations

import subprocess
import sys

import pytest

from orchestune.tui.i18n import resolve_lang, toggle_lang
from orchestune.tui.runtime import (
    missing_textual_guidance,
    resolve_tui_launch,
)
from orchestune.tui.theme import (
    AVAILABLE_THEMES,
    CONCERT_HALL_COLORS,
    CONCERT_HALL_THEME_NAME,
    build_concert_hall_theme,
    next_theme,
)


@pytest.mark.integration
def test_runtime_module_does_not_import_textual() -> None:
    res = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import orchestune.tui.runtime; "
            "assert 'textual' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr


@pytest.mark.parametrize(
    "mode,stdin_tty,stdout_tty,env,installed,expected_use,expected_reason",
    [
        ("auto", True, True, {}, True, True, "ready"),
        ("auto", True, True, {}, False, False, "missing_textual"),
        ("auto", False, True, {}, True, False, "non_tty"),
        ("auto", True, False, {}, True, False, "non_tty"),
        ("auto", True, True, {"ORCHESTUNE_CLI_PLAIN": "1"}, True, False, "plain_env"),
        ("auto", True, True, {"CI": "true"}, True, False, "ci_env"),
        ("plain", True, True, {}, True, False, "plain_requested"),
        ("tui", True, True, {"CI": "true"}, True, True, "ready"),
        ("tui", True, True, {}, False, False, "missing_textual"),
        ("tui", False, False, {}, True, False, "non_tty"),
    ],
)
def test_resolve_tui_launch_matrix(
    mode,
    stdin_tty,
    stdout_tty,
    env,
    installed,
    expected_use,
    expected_reason,
) -> None:
    res = resolve_tui_launch(
        mode,
        stdin_tty=stdin_tty,
        stdout_tty=stdout_tty,
        env=env,
        textual_installed=installed,
    )
    assert res.use_tui is expected_use
    assert res.reason == expected_reason
    assert res.available is installed


def test_missing_textual_guidance_supports_ja_and_en() -> None:
    ja = missing_textual_guidance(
        "ja", fallback_command="orchestune config edit --no-tui"
    )
    en = missing_textual_guidance(
        "en", fallback_command="orchestune config edit --no-tui"
    )
    assert "orchestune[tui]" in ja and "--no-tui" in ja
    assert "orchestune[tui]" in en and "--no-tui" in en


def test_concert_hall_theme_and_rotation() -> None:
    theme = build_concert_hall_theme()
    assert theme.name == CONCERT_HALL_THEME_NAME
    assert theme.background == CONCERT_HALL_COLORS["background"]
    assert theme.primary == CONCERT_HALL_COLORS["primary"]
    assert theme.dark is True

    current = AVAILABLE_THEMES[0]
    visited = [current]
    for _ in range(len(AVAILABLE_THEMES)):
        current = next_theme(current)
        visited.append(current)
    assert visited[-1] == AVAILABLE_THEMES[0]
    assert next_theme("unknown-theme") == AVAILABLE_THEMES[0]


def test_lang_resolution_and_toggle() -> None:
    assert resolve_lang("en", env={"ORCHESTUNE_LANG": "ja"}) == "en"
    assert resolve_lang("ja", env={"ORCHESTUNE_LANG": "en"}) == "ja"
    assert resolve_lang(None, env={"ORCHESTUNE_LANG": "en"}) == "en"
    assert resolve_lang(None, env={"LANG": "en_US.UTF-8"}) == "en"
    assert resolve_lang(None, env={"LANG": "ja_JP.UTF-8"}) == "ja"
    assert resolve_lang(None, env={}) == "ja"
    assert toggle_lang("ja") == "en"
    assert toggle_lang("en") == "ja"
