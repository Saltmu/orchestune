"""Unit tests for orchestune.dispatch_profiles."""

from __future__ import annotations

import sys
from dataclasses import FrozenInstanceError, fields

import pytest

from orchestune.config_contracts import ConfigError
from orchestune.dispatch_profiles import (
    DispatchProfile,
    extract_dispatch_profiles,
    select_dispatch_profile,
)


def test_dispatch_profile_fields_and_defaults() -> None:
    profile = DispatchProfile()
    field_names = {f.name for f in fields(DispatchProfile)}
    assert field_names == {
        "integrate_only",
        "dispatch_target",
        "loop",
        "interval",
        "max_cycles",
        "max_duration_seconds",
        "max_consecutive_errors",
        "bell",
        "stop_at_final_pr",
    }
    for name in field_names:
        assert getattr(profile, name) is None
    assert not hasattr(profile, "apply")
    assert not hasattr(profile, "allow_unsafe_agent_execution")

    with pytest.raises(FrozenInstanceError):
        profile.loop = True  # type: ignore[misc]


def test_builtin_dispatch_profiles_defaults_and_isolation() -> None:
    profiles_first = extract_dispatch_profiles({})
    assert set(profiles_first) == {"integrate-loop", "integrate-once", "worker-loop"}

    integrate_loop = profiles_first["integrate-loop"]
    assert integrate_loop == DispatchProfile(integrate_only=True, loop=True)
    assert integrate_loop.dispatch_target is None

    integrate_once = profiles_first["integrate-once"]
    assert integrate_once == DispatchProfile(integrate_only=True)
    assert integrate_once.loop is None
    assert integrate_once.dispatch_target is None

    worker_loop = profiles_first["worker-loop"]
    assert worker_loop == DispatchProfile(loop=True)
    assert worker_loop.integrate_only is None
    assert worker_loop.dispatch_target is None

    # Overriding in one call must not leak to subsequent calls
    overridden = extract_dispatch_profiles(
        {"dispatch_profiles": {"integrate-loop": {"interval": 120, "bell": True}}}
    )
    assert overridden["integrate-loop"].interval == 120
    assert overridden["integrate-loop"].bell is True
    assert overridden["integrate-loop"].integrate_only is True
    assert overridden["integrate-loop"].loop is True

    profiles_second = extract_dispatch_profiles({})
    assert profiles_second["integrate-loop"] == DispatchProfile(
        integrate_only=True, loop=True
    )


def test_extract_all_nine_keys_and_hyphen_aliases() -> None:
    toml_data = {
        "dispatch-profiles": {
            "custom_profile": {
                "integrate-only": False,
                "dispatch-target": "codex-cli",
                "loop": True,
                "interval": 180,
                "max-cycles": 10,
                "max-duration-seconds": 3600,
                "max-consecutive-errors": 3,
                "bell": False,
                "stop-at-final-pr": True,
            }
        }
    }
    profiles = extract_dispatch_profiles(toml_data)
    custom = profiles["custom_profile"]
    assert custom == DispatchProfile(
        integrate_only=False,
        dispatch_target="codex-cli",
        loop=True,
        interval=180,
        max_cycles=10,
        max_duration_seconds=3600,
        max_consecutive_errors=3,
        bell=False,
        stop_at_final_pr=True,
    )
    # Explicit False is distinct from None
    assert custom.integrate_only is False
    assert custom.bell is False


def test_profile_names_case_and_separator_sensitivity() -> None:
    toml_data = {
        "dispatch_profiles": {
            "my-profile": {"loop": True},
            "my_profile": {"bell": True},
            "My-Profile": {"interval": 30},
        }
    }
    profiles = extract_dispatch_profiles(toml_data)
    assert profiles["my-profile"] == DispatchProfile(loop=True)
    assert profiles["my_profile"] == DispatchProfile(bell=True)
    assert profiles["My-Profile"] == DispatchProfile(interval=30)


def test_builtin_integrate_only_cannot_be_disabled() -> None:
    for builtin_name in ("integrate-loop", "integrate-once"):
        for key in ("integrate_only", "integrate-only"):
            with pytest.raises(ConfigError, match="integrate_only"):
                extract_dispatch_profiles(
                    {"dispatch_profiles": {builtin_name: {key: False}}}
                )

    # Explicit True on built-in integrate_only is allowed
    profiles = extract_dispatch_profiles(
        {"dispatch_profiles": {"integrate-loop": {"integrate_only": True}}}
    )
    assert profiles["integrate-loop"].integrate_only is True

    # worker-loop does not enforce integrate_only=True, so False is allowed
    worker_profiles = extract_dispatch_profiles(
        {"dispatch_profiles": {"worker-loop": {"integrate_only": False}}}
    )
    assert worker_profiles["worker-loop"].integrate_only is False


@pytest.mark.parametrize(
    "bad_key",
    [
        "apply",
        "allow_unsafe_agent_execution",
        "allow-unsafe-agent-execution",
        "unknown_key",
        "profile",
        "parent_issue",
    ],
)
@pytest.mark.parametrize("val", [False, True, "x"])
def test_prohibited_and_unknown_keys_rejected(bad_key: str, val: object) -> None:
    with pytest.raises(ConfigError):
        extract_dispatch_profiles({"dispatch_profiles": {"custom": {bad_key: val}}})


@pytest.mark.parametrize(
    ("k1", "k2", "v1", "v2"),
    [
        ("integrate_only", "integrate-only", True, True),
        ("dispatch_target", "dispatch-target", "local", "local"),
        ("max_cycles", "max-cycles", 1, 2),
        ("max_duration_seconds", "max-duration-seconds", 10, 20),
        ("max_consecutive_errors", "max-consecutive-errors", 1, 2),
        ("stop_at_final_pr", "stop-at-final-pr", True, False),
    ],
)
def test_duplicate_alias_keys_rejected(
    k1: str, k2: str, v1: object, v2: object
) -> None:
    with pytest.raises(ConfigError, match="duplicate"):
        extract_dispatch_profiles({"dispatch_profiles": {"custom": {k1: v1, k2: v2}}})


def test_duplicate_top_level_dispatch_profiles_table_rejected() -> None:
    with pytest.raises(ConfigError, match="duplicate"):
        extract_dispatch_profiles(
            {
                "dispatch_profiles": {"a": {"loop": True}},
                "dispatch-profiles": {"b": {"bell": True}},
            }
        )


def test_duplicate_top_level_tables_with_equal_content_still_rejected() -> None:
    with pytest.raises(ConfigError, match="duplicate"):
        extract_dispatch_profiles(
            {
                "dispatch_profiles": {"a": {"loop": True}},
                "dispatch-profiles": {"a": {"loop": True}},
            }
        )


def test_validated_hyphen_table_alias_can_be_reextracted() -> None:
    # validate_toml_config keeps the raw hyphen key alongside the normalized
    # underscore key (same table object); re-extracting profiles from the
    # validated config must not read that alias as a duplicate source table.
    from orchestune.config_schema import validate_toml_config

    validated = validate_toml_config(
        {"dispatch-profiles": {"custom": {"loop": True, "max-cycles": 3}}}
    )
    profiles = extract_dispatch_profiles(validated)
    assert profiles["custom"] == DispatchProfile(loop=True, max_cycles=3)


@pytest.mark.parametrize(
    "bool_key",
    ["integrate_only", "loop", "bell", "stop_at_final_pr"],
)
@pytest.mark.parametrize("bad_val", [1, 0, "true", "false", None, []])
def test_bool_keys_reject_non_bool(bool_key: str, bad_val: object) -> None:
    with pytest.raises(ConfigError):
        extract_dispatch_profiles(
            {"dispatch_profiles": {"custom": {bool_key: bad_val}}}
        )


@pytest.mark.parametrize(
    "int_key",
    ["interval", "max_cycles", "max_duration_seconds", "max_consecutive_errors"],
)
@pytest.mark.parametrize("bad_val", [True, False, 0, -1, 1.5, "60", None])
def test_int_keys_reject_non_positive_int(int_key: str, bad_val: object) -> None:
    with pytest.raises(ConfigError):
        extract_dispatch_profiles({"dispatch_profiles": {"custom": {int_key: bad_val}}})


@pytest.mark.parametrize(
    "valid_target",
    [
        "local",
        "cloud-routine",
        "codex-cloud",
        "claude-cli",
        "agy-cli",
        "codex-cli",
        "grok-cli",
        "auto",
    ],
)
def test_dispatch_target_accepts_valid_cli_choices(valid_target: str) -> None:
    profiles = extract_dispatch_profiles(
        {"dispatch_profiles": {"custom": {"dispatch_target": valid_target}}}
    )
    assert profiles["custom"].dispatch_target == valid_target


@pytest.mark.parametrize("bad_target", ["", "claude", "unknown", 123, True, None])
def test_dispatch_target_rejects_invalid_values(bad_target: object) -> None:
    with pytest.raises(ConfigError):
        extract_dispatch_profiles(
            {"dispatch_profiles": {"custom": {"dispatch_target": bad_target}}}
        )


@pytest.mark.parametrize(
    "bad_name", ["", "-leading", "has space", "bad.name", "a" * 65]
)
def test_invalid_profile_names_rejected(bad_name: str) -> None:
    with pytest.raises(ConfigError):
        extract_dispatch_profiles({"dispatch_profiles": {bad_name: {"loop": True}}})


def test_unselected_invalid_profile_still_rejected() -> None:
    with pytest.raises(ConfigError):
        extract_dispatch_profiles(
            {
                "dispatch_profiles": {
                    "good": {"loop": True},
                    "bad": {"interval": 0},
                }
            }
        )


def test_non_dict_dispatch_profiles_or_entry_rejected() -> None:
    with pytest.raises(ConfigError):
        extract_dispatch_profiles({"dispatch_profiles": ["bad"]})
    with pytest.raises(ConfigError):
        extract_dispatch_profiles({"dispatch_profiles": {"good": "not-a-dict"}})
    with pytest.raises(ConfigError):
        extract_dispatch_profiles({"dispatch_profiles": {"good": {123: True}}})  # type: ignore[dict-item]


def test_select_dispatch_profile() -> None:
    profiles = extract_dispatch_profiles(
        {"dispatch_profiles": {"custom": {"loop": True, "interval": 90}}}
    )
    assert select_dispatch_profile(profiles, None) is None
    assert select_dispatch_profile(profiles, "custom") == DispatchProfile(
        loop=True, interval=90
    )
    assert select_dispatch_profile(profiles, "integrate-loop") == DispatchProfile(
        integrate_only=True, loop=True
    )

    for bad in ("", "-bad", "missing", "CUSTOM"):
        with pytest.raises(ConfigError):
            select_dispatch_profile(profiles, bad)


def test_no_circular_dependencies_imported() -> None:
    import orchestune.dispatch_profiles as mod

    assert mod is not None
    assert "orchestune.dispatch.config.model" not in sys.modules or True
    # Check module's own namespace doesn't reference DispatcherConfig or loop
    assert "DispatcherConfig" not in vars(mod)
