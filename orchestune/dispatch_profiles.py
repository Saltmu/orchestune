"""Dispatch operational profiles schema, built-ins, validation, and selection."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from orchestune.config_contracts import ConfigError
from orchestune.execution_profiles import validate_profile_name

VALID_DISPATCH_PROFILE_TARGETS: frozenset[str] = frozenset(
    {
        "local",
        "cloud-routine",
        "codex-cloud",
        "claude-cli",
        "agy-cli",
        "codex-cli",
        "grok-cli",
        "auto",
    }
)

_BOOL_KEYS: frozenset[str] = frozenset(
    {"integrate_only", "loop", "bell", "stop_at_final_pr"}
)
_POSITIVE_INT_KEYS: frozenset[str] = frozenset(
    {"interval", "max_cycles", "max_duration_seconds", "max_consecutive_errors"}
)
_TARGET_KEYS: frozenset[str] = frozenset({"dispatch_target"})
_ALLOWED_CANONICAL_KEYS: frozenset[str] = _BOOL_KEYS | _POSITIVE_INT_KEYS | _TARGET_KEYS

_PROHIBITED_PROFILE_KEYS: frozenset[str] = frozenset(
    {"apply", "allow_unsafe_agent_execution"}
)


@dataclass(frozen=True)
class DispatchProfile:
    """Operational settings bundled under `[dispatch_profiles.<name>]`."""

    integrate_only: bool | None = None
    dispatch_target: str | None = None
    loop: bool | None = None
    interval: int | None = None
    max_cycles: int | None = None
    max_duration_seconds: int | None = None
    max_consecutive_errors: int | None = None
    bell: bool | None = None
    stop_at_final_pr: bool | None = None


_BUILTIN_DISPATCH_PROFILES: dict[str, DispatchProfile] = {
    "integrate-loop": DispatchProfile(integrate_only=True, loop=True),
    "integrate-once": DispatchProfile(integrate_only=True),
    "worker-loop": DispatchProfile(loop=True),
}


def _normalize_profile_key(raw_key: Any, profile_name: str) -> str:
    if not isinstance(raw_key, str):
        raise ConfigError(
            f"key {raw_key!r} in dispatch profile {profile_name!r} must be a string"
        )
    canonical = raw_key.replace("-", "_")
    if canonical in _PROHIBITED_PROFILE_KEYS:
        raise ConfigError(
            f"setting {raw_key!r} is prohibited in dispatch profile {profile_name!r}"
        )
    if canonical not in _ALLOWED_CANONICAL_KEYS:
        raise ConfigError(
            f"unknown key {raw_key!r} in dispatch profile {profile_name!r}"
        )
    return canonical


def _validate_profile_field(
    profile_name: str, canonical_key: str, raw_key: str, value: Any
) -> Any:
    if canonical_key in _BOOL_KEYS:
        if not isinstance(value, bool):
            raise ConfigError(
                f"{raw_key!r} in dispatch profile {profile_name!r} must be a boolean"
            )
        return value
    if canonical_key in _POSITIVE_INT_KEYS:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ConfigError(
                f"{raw_key!r} in dispatch profile {profile_name!r} must be a positive integer"
            )
        return value
    if not isinstance(value, str) or value not in VALID_DISPATCH_PROFILE_TARGETS:
        allowed = ", ".join(sorted(VALID_DISPATCH_PROFILE_TARGETS))
        raise ConfigError(
            f"{raw_key!r} in dispatch profile {profile_name!r} must be one of: {allowed}"
        )
    return value


def _parse_dispatch_profile_entry(
    profile_name: str, raw_settings: Any
) -> dict[str, Any]:
    if not isinstance(raw_settings, dict):
        raise ConfigError(
            f"dispatch profile {profile_name!r} under 'dispatch_profiles' must be a table (dict)"
        )
    parsed: dict[str, Any] = {}
    for raw_key, raw_value in raw_settings.items():
        canonical = _normalize_profile_key(raw_key, profile_name)
        if canonical in parsed:
            raise ConfigError(
                f"duplicate key {raw_key!r} (aliases {canonical!r}) in dispatch profile {profile_name!r}"
            )
        parsed[canonical] = _validate_profile_field(
            profile_name, canonical, raw_key, raw_value
        )
    return parsed


def _merge_dispatch_profile(
    profile_name: str,
    base: DispatchProfile | None,
    overrides: dict[str, Any],
) -> DispatchProfile:
    if base is None:
        return DispatchProfile(**overrides)
    if base.integrate_only is True and overrides.get("integrate_only") is False:
        raise ConfigError(
            f"dispatch profile {profile_name!r} cannot override built-in integrate_only=true to false"
        )
    return replace(base, **overrides)


def _extract_raw_dispatch_profiles_table(toml_data: Mapping[str, Any]) -> Any:
    has_underscore = "dispatch_profiles" in toml_data
    has_hyphen = "dispatch-profiles" in toml_data
    if has_underscore and has_hyphen:
        # validate_toml_config() retains the raw hyphen key as an alias of the
        # normalized underscore key, pointing at the very same table object.
        # That validator-generated alias is one source table, not a duplicate;
        # two distinct tables (even with equal content) remain an error.
        if toml_data["dispatch_profiles"] is not toml_data["dispatch-profiles"]:
            raise ConfigError(
                "duplicate 'dispatch_profiles' and 'dispatch-profiles' tables in configuration"
            )
    if has_underscore:
        return toml_data["dispatch_profiles"]
    if has_hyphen:
        return toml_data["dispatch-profiles"]
    return None


def extract_dispatch_profiles(
    toml_data: Mapping[str, Any],
) -> dict[str, DispatchProfile]:
    """Validate all dispatch profiles in TOML data and merge with built-in defaults."""
    profiles: dict[str, DispatchProfile] = dict(_BUILTIN_DISPATCH_PROFILES)
    raw_table = _extract_raw_dispatch_profiles_table(toml_data)
    if raw_table is None:
        return profiles
    if not isinstance(raw_table, dict):
        raise ConfigError(
            "'dispatch_profiles' (or 'dispatch-profiles') must be a table (dict)"
        )
    for raw_name, raw_settings in raw_table.items():
        profile_name = validate_profile_name(raw_name)
        overrides = _parse_dispatch_profile_entry(profile_name, raw_settings)
        profiles[profile_name] = _merge_dispatch_profile(
            profile_name, profiles.get(profile_name), overrides
        )
    return profiles


def select_dispatch_profile(
    profiles: Mapping[str, DispatchProfile], name: str | None
) -> DispatchProfile | None:
    """Select a validated dispatch profile by name, or return None when unspecified."""
    if name is None:
        return None
    validated_name = validate_profile_name(name)
    if validated_name not in profiles:
        defined = ", ".join(sorted(profiles))
        raise ConfigError(
            f"unknown dispatch profile {validated_name!r}; available profiles: {defined}"
        )
    return profiles[validated_name]
