"""Regression tests for #2127: per-key merging of pyproject.toml and orchestune.toml."""

from __future__ import annotations

from pathlib import Path

import pytest

from orchestune.complete.service import _configured_ci_evidence_policy
from orchestune.config_contracts import ConfigError
from orchestune.config_schema import validate_toml_config
from orchestune.infra.repository_config import (
    find_and_load_config_file,
    find_and_load_config_with_sources,
)

pytestmark = pytest.mark.integration


def test_local_orchestune_toml_merges_over_pyproject_per_key(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.orchestune]\nci-evidence-source = "remote"\n'
        'required-ci-checks = ["ci (ubuntu-latest)", "ci (windows-latest)"]\n'
        'reviewer-bot = "codex"\n',
        encoding="utf-8",
    )
    (tmp_path / "orchestune.toml").write_text(
        'ci-command = "pytest -q"\nreviewer-bot = "claude"\n',
        encoding="utf-8",
    )

    loaded = find_and_load_config_file(tmp_path)
    validated = validate_toml_config(loaded)

    assert validated["ci_evidence_source"] == "remote"
    assert validated["required_ci_checks"] == [
        "ci (ubuntu-latest)",
        "ci (windows-latest)",
    ]
    assert validated["ci_command"] == "pytest -q"
    assert validated["reviewer_bot"] == "claude"


def test_cross_file_hyphen_and_underscore_alias_override_without_collision(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.orchestune]\nci-evidence-source = "remote"\n\n'
        '[tool.orchestune.reviewer-by-target]\nclaude-cli = "codex"\ncodex-cli = "claude"\n',
        encoding="utf-8",
    )
    (tmp_path / "orchestune.toml").write_text(
        'ci_evidence_source = "local-fast-and-remote"\n\n'
        '[reviewer_by_target]\nclaude-cli = "claude"\n',
        encoding="utf-8",
    )

    loaded = find_and_load_config_file(tmp_path)
    validated = validate_toml_config(loaded)

    assert validated["ci_evidence_source"] == "local-fast-and-remote"
    assert validated["reviewer_by_target"] == {
        "claude-cli": "claude",
        "codex-cli": "claude",
    }


def test_single_file_only_behavior_is_unchanged(tmp_path: Path) -> None:
    only_pyproject = tmp_path / "only_pyproject"
    only_pyproject.mkdir()
    (only_pyproject / "pyproject.toml").write_text(
        '[tool.orchestune]\nci-evidence-source = "remote"\n',
        encoding="utf-8",
    )
    assert find_and_load_config_file(only_pyproject) == {"ci-evidence-source": "remote"}

    only_local = tmp_path / "only_local"
    only_local.mkdir()
    (only_local / "orchestune.toml").write_text(
        'ci-command = "make ci"\n',
        encoding="utf-8",
    )
    assert find_and_load_config_file(only_local) == {"ci-command": "make ci"}

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    assert find_and_load_config_file(empty_dir) == {}


def test_invalid_single_file_duplicate_alias_is_still_rejected(tmp_path: Path) -> None:
    (tmp_path / "orchestune.toml").write_text(
        '[reviewer_by_target]\nclaude-cli = "codex"\n\n'
        '[reviewer-by-target]\ncodex-cli = "claude"\n',
        encoding="utf-8",
    )
    loaded = find_and_load_config_file(tmp_path)
    with pytest.raises(ConfigError, match="reviewer_by_target"):
        validate_toml_config(loaded)


def test_complete_ci_evidence_policy_sees_pyproject_remote_when_local_toml_exists(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.orchestune]\nci-evidence-source = "remote"\n'
        'required-ci-checks = ["ci (ubuntu-latest)"]\n',
        encoding="utf-8",
    )
    (tmp_path / "orchestune.toml").write_text(
        'ci-command = "./scripts/local-ci.sh"\n',
        encoding="utf-8",
    )

    source, required = _configured_ci_evidence_policy(tmp_path)

    assert source == "remote"
    assert required == ("ci (ubuntu-latest)",)


def test_nested_table_preserves_literal_execution_profile_names(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.orchestune.execution_profiles.fast-run]\nmodel = "fast-a"\n',
        encoding="utf-8",
    )
    (tmp_path / "orchestune.toml").write_text(
        '[execution_profiles.fast_run]\nmodel = "fast-b"\n',
        encoding="utf-8",
    )

    loaded = find_and_load_config_file(tmp_path)
    profiles = loaded["execution_profiles"]

    assert profiles["fast-run"] == {"model": "fast-a"}
    assert profiles["fast_run"] == {"model": "fast-b"}


def test_execution_profile_target_and_setting_aliases_override_cleanly(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[tool.orchestune.execution_profiles.balanced.codex-cli]\n"
        'reasoning_effort = "high"\n'
        'model = "gpt-5"\n',
        encoding="utf-8",
    )
    (tmp_path / "orchestune.toml").write_text(
        "[execution_profiles.balanced.codex_cli]\n" 'reasoning-effort = "low"\n',
        encoding="utf-8",
    )

    loaded = find_and_load_config_file(tmp_path)
    balanced = loaded["execution_profiles"]["balanced"]

    assert list(balanced.keys()) == ["codex_cli"]
    assert balanced["codex_cli"] == {"model": "gpt-5", "reasoning-effort": "low"}


def test_find_and_load_config_with_sources_tracks_per_key_origin(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.orchestune]\nci-command = "pytest"\n'
        'reviewer-bot = "codex"\n'
        '[tool.orchestune.reviewer-by-target]\ncodex-cli = "codex"\nclaude-cli = "codex"\n',
        encoding="utf-8",
    )
    (tmp_path / "orchestune.toml").write_text(
        'reviewer_bot = "claude"\n' '[reviewer_by_target]\nclaude-cli = "claude"\n',
        encoding="utf-8",
    )

    loaded = find_and_load_config_with_sources(tmp_path)

    assert loaded.loaded_files == ("pyproject.toml", "orchestune.toml")
    assert loaded.source_for_key("ci-command") == "pyproject.toml"
    assert loaded.source_for_key("ci_command") == "pyproject.toml"
    assert loaded.source_for_key("reviewer-bot") == "orchestune.toml"
    assert loaded.source_for_key("reviewer_bot") == "orchestune.toml"
    assert loaded.source_for_key("reviewer_by_target", "codex-cli") == "pyproject.toml"
    assert (
        loaded.source_for_key("reviewer-by-target", "claude-cli") == "orchestune.toml"
    )
    assert loaded.source_for_key("nonexistent") is None


def test_find_and_load_config_with_sources_loaded_files_for_single_or_empty(
    tmp_path: Path,
) -> None:
    no_tool = tmp_path / "no_tool"
    no_tool.mkdir()
    (no_tool / "pyproject.toml").write_text(
        '[project]\nname = "demo"\n', encoding="utf-8"
    )
    (no_tool / "orchestune.toml").write_text(
        'reviewer-bot = "codex"\n', encoding="utf-8"
    )

    loaded = find_and_load_config_with_sources(no_tool)
    assert loaded.loaded_files == ("orchestune.toml",)
    assert loaded.source_for_key("reviewer-bot") == "orchestune.toml"

    only_project_no_tool = tmp_path / "only_project_no_tool"
    only_project_no_tool.mkdir()
    (only_project_no_tool / "pyproject.toml").write_text(
        '[project]\nname = "demo"\n', encoding="utf-8"
    )
    loaded_empty = find_and_load_config_with_sources(only_project_no_tool)
    assert loaded_empty.loaded_files == ()
    assert loaded_empty.config == {}
    assert loaded_empty.source_for_key() is None


def test_find_and_load_config_with_sources_clears_overwritten_nested_sources_and_keeps_literal_profiles(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.orchestune.reviewer_by_target]\ncodex-cli = "codex"\n'
        '[tool.orchestune.execution_profiles.fast-run.codex-cli]\nmodel = "gpt-5"\n',
        encoding="utf-8",
    )
    (tmp_path / "orchestune.toml").write_text(
        'reviewer-by-target = "invalid-scalar"\n'
        '[execution_profiles.fast_run.codex_cli]\nmodel = "gpt-5-mini"\n',
        encoding="utf-8",
    )

    loaded = find_and_load_config_with_sources(tmp_path)

    assert loaded.source_for_key("reviewer_by_target") == "orchestune.toml"
    assert loaded.source_for_key("reviewer_by_target", "codex-cli") is None
    assert (
        loaded.source_for_key("execution_profiles", "fast-run", "codex-cli", "model")
        == "pyproject.toml"
    )
    assert (
        loaded.source_for_key("execution_profiles", "fast_run", "codex-cli", "model")
        == "orchestune.toml"
    )


def test_nested_table_preserves_literal_dispatch_profile_names(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[tool.orchestune.dispatch_profiles.a-b]\n"
        "max-cycles = 2\n"
        "[tool.orchestune.dispatch_profiles.a_b]\n"
        "max-cycles = 3\n",
        encoding="utf-8",
    )
    (tmp_path / "orchestune.toml").write_text(
        "[dispatch_profiles.A-b]\n" "max-cycles = 4\n",
        encoding="utf-8",
    )

    loaded = find_and_load_config_file(tmp_path)
    profiles = loaded["dispatch_profiles"]

    assert profiles["a-b"] == {"max-cycles": 2}
    assert profiles["a_b"] == {"max-cycles": 3}
    assert profiles["A-b"] == {"max-cycles": 4}


def test_dispatch_profile_settings_merge_across_layers_and_track_sources(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[tool.orchestune.dispatch_profiles.custom-loop]\n"
        "max-cycles = 3\n"
        "loop = true\n",
        encoding="utf-8",
    )
    (tmp_path / "orchestune.toml").write_text(
        "[dispatch-profiles.custom-loop]\n" "max_cycles = 5\n",
        encoding="utf-8",
    )

    loaded = find_and_load_config_with_sources(tmp_path)
    validated = validate_toml_config(loaded.config)
    custom = validated["dispatch_profiles"]["custom-loop"]

    assert custom == {"max_cycles": 5, "loop": True}
    assert (
        loaded.source_for_key("dispatch_profiles", "custom-loop", "max-cycles")
        == "orchestune.toml"
    )
    assert (
        loaded.source_for_key("dispatch_profiles", "custom-loop", "max_cycles")
        == "orchestune.toml"
    )
    assert (
        loaded.source_for_key("dispatch_profiles", "custom-loop", "loop")
        == "pyproject.toml"
    )
