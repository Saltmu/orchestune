"""Headless Textual Pilot tests and CLI fallback tests for orchestune config TUI."""

from __future__ import annotations

import asyncio
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from textual.pilot import Pilot
from textual.widgets import Button, ContentSwitcher, Input, ListView, Static

from orchestune.config_wizard import cli as config_cli_mod
from orchestune.config_wizard.tui import ConfigWizardApp, _prepare_session
from orchestune.config_wizard.wizard import WizardResult
from orchestune.tui import runtime as tui_runtime_mod
from orchestune.tui.theme import CONCERT_HALL_THEME_NAME


async def _wait_until(
    pilot: Pilot[Any],
    predicate: Callable[[], bool],
    *,
    timeout: float = 5.0,
) -> None:
    """Drain Textual messages until ``predicate()`` becomes true or timeout expires."""
    await pilot.pause()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            break
        await pilot.pause(0.02)


class TestConfigWizardTuiPilot:
    def test_init_edit_fields_and_save_writes_orchestune_toml(
        self, tmp_path: Path
    ) -> None:
        async def _scenario() -> WizardResult | None:
            session = _prepare_session("init", tmp_path)
            app = ConfigWizardApp(session, lang="ja")
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                assert app.theme == CONCERT_HALL_THEME_NAME

                ci_input = app.query_one("#field-ci_command", Input)
                ci_input.value = "pytest -q"
                conc_input = app.query_one("#field-max_concurrent", Input)
                conc_input.value = "3"
                await _wait_until(
                    pilot,
                    lambda: (
                        app._values.get("ci-command") == "pytest -q"
                        and app._values.get("max-concurrent") == 3
                    ),
                )

                # Switch category to timeouts via ListView
                cat_list = app.query_one("#category-list", ListView)
                cat_list.index = 1
                await _wait_until(
                    pilot,
                    lambda: (
                        app.query_one("#category-switcher", ContentSwitcher).current
                        == "timeouts"
                    ),
                )
                assert (
                    app.query_one("#category-switcher", ContentSwitcher).current
                    == "timeouts"
                )

                # Open Preview & Save modal and click Save
                await pilot.press("ctrl+s")
                await _wait_until(pilot, lambda: bool(app.screen.query("#btn-save")))
                save_btn = app.screen.query_one("#btn-save", Button)
                assert save_btn.disabled is False
                await pilot.click("#btn-save")
                await pilot.pause()
            return app.return_value

        result = asyncio.run(_scenario())
        assert result is not None and result.status == "saved"
        saved_path = tmp_path / "orchestune.toml"
        assert saved_path.is_file()
        data = tomllib.loads(saved_path.read_text(encoding="utf-8"))
        assert data["ci-command"] == "pytest -q"
        assert data["max-concurrent"] == 3
        assert data["run-state-path"] == ".orchestune/runtime/run_state.json"

    def test_validation_error_blocks_save_until_fixed(self, tmp_path: Path) -> None:
        toml_path = tmp_path / "orchestune.toml"
        toml_path.write_text(
            'ci-command = "pytest"\nmax-concurrent = 2\n', encoding="utf-8"
        )

        async def _scenario() -> WizardResult | None:
            session = _prepare_session("edit", tmp_path)
            app = ConfigWizardApp(session, lang="en")
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                conc = app.query_one("#field-max_concurrent", Input)
                conc.value = "not-an-int"
                await _wait_until(pilot, lambda: "max-concurrent" in app._field_errors)
                assert "max-concurrent" in app._field_errors

                await pilot.press("ctrl+s")
                await _wait_until(pilot, lambda: bool(app.screen.query("#btn-save")))
                assert app.screen.query_one("#btn-save", Button).disabled is True
                await pilot.click("#btn-back")
                await _wait_until(pilot, lambda: not app.screen.query("#btn-save"))

                conc.value = "4"
                await _wait_until(
                    pilot,
                    lambda: (
                        "max-concurrent" not in app._field_errors
                        and app._values.get("max-concurrent") == 4
                    ),
                )
                assert "max-concurrent" not in app._field_errors

                await pilot.press("ctrl+s")
                await _wait_until(pilot, lambda: bool(app.screen.query("#btn-save")))
                assert app.screen.query_one("#btn-save", Button).disabled is False
                await pilot.click("#btn-save")
                await pilot.pause()
            return app.return_value

        result = asyncio.run(_scenario())
        assert result is not None and result.status == "saved"
        data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
        assert data["max-concurrent"] == 4

    def test_language_and_theme_toggles_and_discard_confirm(
        self, tmp_path: Path
    ) -> None:
        async def _scenario() -> tuple[str, str, WizardResult | None]:
            session = _prepare_session("init", tmp_path)
            app = ConfigWizardApp(session, lang="ja")
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                assert "基本設定" in str(app.query_one("#cat-label-basic").render())

                await pilot.press("f2")
                await _wait_until(pilot, lambda: app._lang == "en")
                assert app._lang == "en"
                assert "Basic" in str(app.query_one("#cat-label-basic").render())
                assert "CI Command" in str(
                    app.query_one("#label-ci_command", Static).render()
                )
                assert "CI command run before task completion" in str(
                    app.query_one("#help-ci_command", Static).render()
                )

                await pilot.press("f3")
                await _wait_until(pilot, lambda: app.theme != CONCERT_HALL_THEME_NAME)
                switched_theme = app.theme
                assert switched_theme != CONCERT_HALL_THEME_NAME

                # Modify a field so quit asks for confirmation
                app.query_one("#field-ci_command", Input).value = "make test"
                await _wait_until(
                    pilot, lambda: app._values.get("ci-command") == "make test"
                )

                await pilot.press("ctrl+q")
                await _wait_until(
                    pilot, lambda: bool(app.screen.query("#btn-confirm-discard"))
                )
                assert app.screen.query_one("#modal-title", Static) is not None
                await pilot.click("#btn-confirm-discard")
                await pilot.pause()
            return app._lang, switched_theme, app.return_value

        lang, switched_theme, result = asyncio.run(_scenario())
        assert lang == "en"
        assert switched_theme == "tokyo-night"
        assert result is not None and result.status == "cancelled"
        assert not (tmp_path / "orchestune.toml").exists()

    def test_invalid_only_edit_still_prompts_discard_confirmation(
        self, tmp_path: Path
    ) -> None:
        toml_path = tmp_path / "orchestune.toml"
        toml_path.write_text("max-concurrent = 2\n", encoding="utf-8")

        async def _scenario() -> tuple[bool, WizardResult | None]:
            session = _prepare_session("edit", tmp_path)
            app = ConfigWizardApp(session, lang="en")
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                app.query_one("#field-max_concurrent", Input).value = "2x"
                await _wait_until(pilot, lambda: "max-concurrent" in app._field_errors)
                assert "max-concurrent" in app._field_errors

                await pilot.press("ctrl+q")
                await _wait_until(
                    pilot, lambda: bool(app.screen.query("#btn-confirm-discard"))
                )
                modal_shown = app.screen.query_one("#modal-title", Static) is not None
                await pilot.click("#btn-confirm-discard")
                await pilot.pause()
            return modal_shown, app.return_value

        modal_shown, result = asyncio.run(_scenario())
        assert modal_shown is True
        assert result is not None and result.status == "cancelled"

    def test_preview_renders_bracketed_toml_verbatim(self, tmp_path: Path) -> None:
        toml_path = tmp_path / "orchestune.toml"
        toml_path.write_text(
            'max-concurrent = 2\n\n[reviewer_by_target]\nclaude-cli = "codex"\n',
            encoding="utf-8",
        )

        async def _scenario() -> str:
            session = _prepare_session("edit", tmp_path)
            app = ConfigWizardApp(session, lang="en")
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                app.query_one("#field-max_concurrent", Input).value = "3"
                await _wait_until(pilot, lambda: app._values.get("max-concurrent") == 3)
                await pilot.press("ctrl+s")
                await _wait_until(pilot, lambda: bool(app.screen.query("#modal-diff")))
                diff_widget = app.screen.query_one("#modal-diff", Static)
                rendered = str(diff_widget.render())
                await pilot.click("#btn-discard")
                await pilot.pause()
                return rendered

        rendered = asyncio.run(_scenario())
        assert "[reviewer_by_target]" in rendered


class TestConfigCliTuiRouting:
    def test_explicit_tui_without_textual_exits_2_with_guidance(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(tui_runtime_mod, "is_textual_installed", lambda: False)
        with (
            patch("sys.stdin.isatty", return_value=True),
            patch("sys.stdout.isatty", return_value=True),
        ):
            code = config_cli_mod.main(
                ["init", "--project-dir", str(tmp_path), "--tui"]
            )
        assert code == 2
        err = capsys.readouterr().err
        assert "orchestune[tui]" in err
        assert "--no-tui" in err

    def test_no_tui_flag_uses_classic_prompt(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured_kwargs: dict[str, object] = {}

        def _fake_wizard(*, mode, project_dir, prompt, runner=None):
            captured_kwargs["runner"] = runner
            return WizardResult(status="cancelled")

        monkeypatch.setattr(tui_runtime_mod, "is_textual_installed", lambda: True)
        monkeypatch.setattr(config_cli_mod, "run_config_wizard", _fake_wizard)
        with (
            patch("sys.stdin.isatty", return_value=True),
            patch("sys.stdout.isatty", return_value=True),
        ):
            code = config_cli_mod.main(
                ["init", "--project-dir", str(tmp_path), "--no-tui"]
            )
        assert code == 0
        assert captured_kwargs["runner"] is None

    def test_auto_mode_uses_tui_when_tty_and_textual_available(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("CI", raising=False)
        monkeypatch.delenv("ORCHESTUNE_CLI_PLAIN", raising=False)
        captured_kwargs: dict[str, object] = {}

        def _fake_wizard(*, mode, project_dir, prompt, runner=None):
            captured_kwargs["runner"] = runner
            return WizardResult(status="cancelled")

        monkeypatch.setattr(tui_runtime_mod, "is_textual_installed", lambda: True)
        monkeypatch.setattr(config_cli_mod, "run_config_wizard", _fake_wizard)
        with (
            patch("sys.stdin.isatty", return_value=True),
            patch("sys.stdout.isatty", return_value=True),
        ):
            code = config_cli_mod.main(["init", "--project-dir", str(tmp_path)])
        assert code == 0
        assert callable(captured_kwargs["runner"])

    def test_auto_mode_falls_back_to_prompt_when_textual_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("CI", raising=False)
        monkeypatch.delenv("ORCHESTUNE_CLI_PLAIN", raising=False)
        captured_kwargs: dict[str, object] = {}

        def _fake_wizard(*, mode, project_dir, prompt, runner=None):
            captured_kwargs["runner"] = runner
            return WizardResult(status="cancelled")

        monkeypatch.setattr(tui_runtime_mod, "is_textual_installed", lambda: False)
        monkeypatch.setattr(config_cli_mod, "run_config_wizard", _fake_wizard)
        with (
            patch("sys.stdin.isatty", return_value=True),
            patch("sys.stdout.isatty", return_value=True),
        ):
            code = config_cli_mod.main(["init", "--project-dir", str(tmp_path)])
        assert code == 0
        assert captured_kwargs["runner"] is None
