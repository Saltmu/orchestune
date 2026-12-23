"""Validation adapters and diagnosis helpers for the configuration wizard."""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from typing import Any

from orchestune.config_contracts import ConfigError
from orchestune.dag.models import (
    DAG_TOOL_CONFIG_KEYS,
    compile_extra_ignore_patterns,
    extract_dag_ignore_patterns,
    extract_dag_similarity_threshold,
)
from orchestune.dispatch.config.schema import (
    BOOLEAN_CONFIG_KEYS,
    NON_NEGATIVE_INT_KEYS,
    PATH_CONFIG_KEYS,
    POSITIVE_INT_KEYS,
    PROHIBITED_TOML_KEYS,
    STRING_KEYS,
    validate_toml_config,
)
from orchestune.dispatch.execution_profiles import extract_execution_profile_config
from orchestune.dispatch_profiles import extract_dispatch_profiles
from orchestune.infra.repository_config import merge_config_tables

_KNOWN_SCALAR_KEYS = frozenset(
    BOOLEAN_CONFIG_KEYS
    | PATH_CONFIG_KEYS
    | STRING_KEYS
    | NON_NEGATIVE_INT_KEYS
    | POSITIVE_INT_KEYS
    | {
        "dispatch_target",
        "reviewer_bot",
        "consistency_mode",
        "child_review_gate",
        "consistency_repair_code",
        "consistency_max_repair_passes",
        "ci_command",
    }
)

_KNOWN_COMPOUND_KEYS = frozenset(
    {
        "execution_profiles",
        "dispatch_profiles",
        "reviewer_by_target",
    }
    | DAG_TOOL_CONFIG_KEYS
)


def _is_known_key(key: str) -> bool:
    norm = key.replace("-", "_")
    return (
        norm in _KNOWN_SCALAR_KEYS
        or norm in _KNOWN_COMPOUND_KEYS
        or key in DAG_TOOL_CONFIG_KEYS
    )


def diagnose_existing_document(doc_data: dict[str, Any]) -> list[str]:
    """Diagnose existing TOML content for prohibited keys, unknown keys, or invalid values without leaking secrets."""
    diagnostics: list[str] = []
    seen: set[str] = set()

    for raw_key in doc_data:
        norm_key = raw_key.replace("-", "_")
        if raw_key in PROHIBITED_TOML_KEYS or norm_key in PROHIBITED_TOML_KEYS:
            guidance = (
                PROHIBITED_TOML_KEYS[raw_key]
                if raw_key in PROHIBITED_TOML_KEYS
                else PROHIBITED_TOML_KEYS[norm_key]
            )
            msg = f"Prohibited key '{raw_key}': {guidance}"
            diagnostics.append(msg)
            seen.add(raw_key)
            seen.add(norm_key)
        elif not _is_known_key(raw_key):
            msg = f"Unknown key '{raw_key}' is not recognized in the current configuration schema."
            diagnostics.append(msg)
            seen.add(raw_key)
            seen.add(norm_key)

    try:
        validate_toml_config(doc_data)
    except ConfigError as exc:
        err_msg = str(exc)
        # Avoid redundant duplicate message if key was already diagnosed
        already_reported = any(f"'{k}'" in err_msg for k in seen)
        if not already_reported:
            diagnostics.append(err_msg)
    except Exception as exc:  # noqa: BLE001 - boundary: expose unexpected schema-validator failures as configuration diagnostics
        diagnostics.append(f"Validation error: {exc}")

    return diagnostics


def _collect_dag_section_errors(data: dict[str, Any], errors: list[str]) -> None:
    if any(k in data for k in ("dag_similarity_threshold", "dag-similarity-threshold")):
        try:
            extract_dag_similarity_threshold(data)
        except ConfigError as exc:
            if str(exc) not in errors:
                errors.append(str(exc))

    if any(k in data for k in ("dag_ignore_patterns", "dag-ignore-patterns")):
        try:
            patterns = extract_dag_ignore_patterns(data)
            compile_extra_ignore_patterns(patterns)
        except ConfigError as exc:
            if str(exc) not in errors:
                errors.append(str(exc))


def _collect_candidate_section_errors(data: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    try:
        validate_toml_config(data)
    except ConfigError as exc:
        errors.append(str(exc))
    except Exception as exc:  # noqa: BLE001 - boundary: expose unexpected schema-validator failures as configuration diagnostics
        errors.append(f"Unexpected validation error: {exc}")

    if any(
        k in data
        for k in (
            "execution_profiles",
            "execution-profiles",
            "default_execution_profile",
            "default-execution-profile",
        )
    ):
        try:
            extract_execution_profile_config(data)
        except ConfigError as exc:
            if str(exc) not in errors:
                errors.append(str(exc))
        except Exception as exc:  # noqa: BLE001 - boundary: expose unexpected profile-validator failures as configuration diagnostics
            errors.append(f"Profile error: {exc}")

    if any(k in data for k in ("dispatch_profiles", "dispatch-profiles")):
        try:
            extract_dispatch_profiles(data)
        except ConfigError as exc:
            if str(exc) not in errors:
                errors.append(str(exc))
        except Exception as exc:  # noqa: BLE001 - boundary: expose unexpected profile-validator failures as configuration diagnostics
            errors.append(f"Profile error: {exc}")

    _collect_dag_section_errors(data, errors)
    _collect_multi_epic_errors(data, errors)
    return errors


def _collect_multi_epic_errors(data: dict[str, Any], errors: list[str]) -> None:
    raw_max = data.get("max_active_epics", data.get("max-active-epics"))
    if not isinstance(raw_max, int) or isinstance(raw_max, bool) or raw_max <= 1:
        return
    from orchestune.dispatch.config.multi_epic import validate_multi_epic_config_rules

    effective_gate = str(
        data.get("stale_read_gate", data.get("stale-read-gate", "advisory"))
    )
    effective_semantic = data.get(
        "semantic_review_mode", data.get("semantic-review-mode")
    )
    msg = validate_multi_epic_config_rules(
        max_active_epics=raw_max,
        stale_read_gate=effective_gate,
        semantic_review_mode=str(effective_semantic)
        if effective_semantic is not None
        else None,
        review_enabled=None,
    )
    if msg is not None and msg not in errors:
        errors.append(msg)


def validate_candidate_document(
    doc_str: str,
    *,
    base_data: Mapping[str, Any] | None = None,
) -> tuple[bool, list[str]]:
    """Validate full candidate TOML string against all existing schema validators."""
    try:
        data = tomllib.loads(doc_str)
    except tomllib.TOMLDecodeError as exc:
        return False, [f"TOML syntax error: {exc}"]

    effective = merge_config_tables(base_data, data) if base_data else data
    errors = _collect_candidate_section_errors(effective)
    return len(errors) == 0, errors
