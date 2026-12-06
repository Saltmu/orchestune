"""Unit tests for Dispatcher remote lock configuration (#2181)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

import orchestune.claim.workspace as claim_workspace
from orchestune.config_contracts import ConfigError
from orchestune.config_schema import (
    VALID_DISPATCH_REMOTE_LOCK_MODES as SCHEMA_MODES,
)
from orchestune.config_schema import (
    validate_toml_config,
)
from orchestune.dispatch.config.loader import load_and_resolve_config
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.config.schema import (
    VALID_DISPATCH_REMOTE_LOCK_MODES,
)
from orchestune.dispatch.config.values import (
    RUNTIME_TUNING_KEYS,
    runtime_tuning_overrides,
)


def _make_config(tmp_path: Path, **overrides: Any) -> DispatcherConfig:
    return DispatcherConfig(
        parent_issue_number=1,
        events_log_path=tmp_path / "events.jsonl",
        forge=Mock(),
        **overrides,
    )


class TestDispatchRemoteLockDefaults:
    def test_dispatcher_config_defaults(self, tmp_path: Path) -> None:
        config = _make_config(tmp_path)
        assert config.dispatch_remote_lock == "auto"
        assert config.dispatch_lock_ttl_seconds == 900

    def test_valid_modes_constant_reexported(self) -> None:
        expected = frozenset({"auto", "required", "off"})
        assert SCHEMA_MODES == expected
        assert VALID_DISPATCH_REMOTE_LOCK_MODES == expected

    def test_runtime_tuning_keys_include_lock_settings(self) -> None:
        assert "dispatch_remote_lock" in RUNTIME_TUNING_KEYS
        assert "dispatch_lock_ttl_seconds" in RUNTIME_TUNING_KEYS


class TestValidateTomlConfigDispatchLock:
    @pytest.mark.parametrize("key", ["dispatch-remote-lock", "dispatch_remote_lock"])
    @pytest.mark.parametrize("mode", ["auto", "required", "off"])
    def test_accepts_valid_modes(self, key: str, mode: str) -> None:
        validated = validate_toml_config({key: mode})
        assert validated["dispatch_remote_lock"] == mode
        assert validated[key] == mode

    @pytest.mark.parametrize(
        "key", ["dispatch-lock-ttl-seconds", "dispatch_lock_ttl_seconds"]
    )
    @pytest.mark.parametrize("ttl", [60, 900, 3600])
    def test_accepts_valid_ttl_values(self, key: str, ttl: int) -> None:
        validated = validate_toml_config({key: ttl})
        assert validated["dispatch_lock_ttl_seconds"] == ttl
        assert validated[key] == ttl

    @pytest.mark.parametrize("key", ["dispatch-remote-lock", "dispatch_remote_lock"])
    @pytest.mark.parametrize("bad_mode", ["always", "", 123, True, None])
    def test_rejects_invalid_modes(self, key: str, bad_mode: Any) -> None:
        with pytest.raises(ConfigError):
            validate_toml_config({key: bad_mode})

    @pytest.mark.parametrize(
        "key", ["dispatch-lock-ttl-seconds", "dispatch_lock_ttl_seconds"]
    )
    @pytest.mark.parametrize("bad_ttl", [59, 0, -1, True, False, "900", 60.5])
    def test_rejects_invalid_ttl_values(self, key: str, bad_ttl: Any) -> None:
        with pytest.raises(ConfigError):
            validate_toml_config({key: bad_ttl})


class TestDispatcherConfigValidation:
    @pytest.mark.parametrize("mode", ["auto", "required", "off"])
    def test_accepts_valid_modes(self, tmp_path: Path, mode: str) -> None:
        config = _make_config(tmp_path, dispatch_remote_lock=mode)
        assert config.dispatch_remote_lock == mode

    @pytest.mark.parametrize("ttl", [60, 900, 3600])
    def test_accepts_valid_ttl(self, tmp_path: Path, ttl: int) -> None:
        config = _make_config(tmp_path, dispatch_lock_ttl_seconds=ttl)
        assert config.dispatch_lock_ttl_seconds == ttl

    @pytest.mark.parametrize("bad_mode", ["always", "", 123, True, None])
    def test_rejects_invalid_modes(self, tmp_path: Path, bad_mode: Any) -> None:
        with pytest.raises(ValueError, match="dispatch_remote_lock"):
            _make_config(tmp_path, dispatch_remote_lock=bad_mode)

    @pytest.mark.parametrize("bad_ttl", [59, 0, -1, True, False, "60", 90.0])
    def test_rejects_invalid_ttl(self, tmp_path: Path, bad_ttl: Any) -> None:
        with pytest.raises(ValueError, match="dispatch_lock_ttl_seconds"):
            _make_config(tmp_path, dispatch_lock_ttl_seconds=bad_ttl)


class TestLoaderAndOverrides:
    def test_runtime_tuning_overrides_forwards_explicit_values(self) -> None:
        values = {
            "dispatch_remote_lock": "required",
            "dispatch_lock_ttl_seconds": 1200,
            "unrelated": "ignored",
        }
        assert runtime_tuning_overrides(values) == {
            "dispatch_remote_lock": "required",
            "dispatch_lock_ttl_seconds": 1200,
        }

    def test_runtime_tuning_overrides_omits_unset_keys(self) -> None:
        assert runtime_tuning_overrides({}) == {}

    def test_load_and_resolve_config_reads_toml_lock_settings(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            claim_workspace,
            "resolve_checkout_roots",
            lambda _cwd: (tmp_path, tmp_path),
        )
        (tmp_path / "orchestune.toml").write_text(
            'dispatch-remote-lock = "required"\ndispatch-lock-ttl-seconds = 1800\n',
            encoding="utf-8",
        )
        config = load_and_resolve_config(
            cli_args=["--parent-issue", "1", "--dispatch-target", "local"],
            cwd=tmp_path,
            forge=Mock(),
            resolve_paths_fn=lambda _o, _c: (
                tmp_path / "run_state.json",
                tmp_path / "worktrees",
            ),
        )
        assert config.dispatch_remote_lock == "required"
        assert config.dispatch_lock_ttl_seconds == 1800

    def test_load_and_resolve_config_uses_defaults_when_omitted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            claim_workspace,
            "resolve_checkout_roots",
            lambda _cwd: (tmp_path, tmp_path),
        )
        (tmp_path / "orchestune.toml").write_text("", encoding="utf-8")
        config = load_and_resolve_config(
            cli_args=["--parent-issue", "1", "--dispatch-target", "local"],
            cwd=tmp_path,
            forge=Mock(),
            resolve_paths_fn=lambda _o, _c: (
                tmp_path / "run_state.json",
                tmp_path / "worktrees",
            ),
        )
        assert config.dispatch_remote_lock == "auto"
        assert config.dispatch_lock_ttl_seconds == 900
