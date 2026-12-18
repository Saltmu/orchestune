"""Regression tests for #2130: linked worktree config resolution with primary orchestune.toml."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from orchestune.config_contracts import ConfigError
from orchestune.config_schema import validate_toml_config
from orchestune.dispatch.config.loader import load_and_resolve_config
from orchestune.dispatch.review_cli import main as review_main
from orchestune.forge import Forge
from orchestune.infra.repository_config import (
    find_and_load_config_file,
    find_and_load_config_with_sources,
    resolve_primary_checkout_root,
)
from orchestune.maintenance.cli import _resolve_paths as resolve_maintenance_paths
from orchestune.targets.completion_policy import snapshot_publication_policy

pytestmark = pytest.mark.integration


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


def _create_primary_and_worktree(tmp_path: Path) -> tuple[Path, Path]:
    primary = tmp_path / "primary"
    primary.mkdir()
    _git(primary, "init", "-b", "main")
    _git(primary, "config", "user.email", "test@example.com")
    _git(primary, "config", "user.name", "Test User")
    (primary / ".gitignore").write_text("orchestune.toml\n", encoding="utf-8")
    (primary / "pyproject.toml").write_text(
        "[tool.orchestune]\n"
        'ci-evidence-source = "remote"\n'
        'reviewer-bot = "codex"\n'
        "max-concurrent = 2\n"
        "\n"
        "[tool.orchestune.reviewer_by_target]\n"
        'codex-cli = "claude"\n'
        'claude-cli = "codex"\n',
        encoding="utf-8",
    )
    _git(primary, "add", ".gitignore", "pyproject.toml")
    _git(primary, "commit", "-m", "initial")

    worktree = tmp_path / "linked-wt"
    _git(primary, "worktree", "add", "-b", "task/test", str(worktree))
    return primary, worktree


def test_linked_worktree_inherits_primary_gitignored_orchestune_toml(
    tmp_path: Path,
) -> None:
    primary, worktree = _create_primary_and_worktree(tmp_path)
    (primary / "orchestune.toml").write_text(
        'ci-command = "pytest -q"\n'
        'reviewer-bot = "claude"\n'
        "max-tokens-per-task = 12345\n",
        encoding="utf-8",
    )

    assert resolve_primary_checkout_root(worktree) == primary.resolve()

    loaded = find_and_load_config_with_sources(worktree)
    validated = validate_toml_config(loaded.config)

    assert loaded.loaded_files == ("pyproject.toml", "orchestune.toml")
    assert loaded.source_for_key("ci-evidence-source") == "pyproject.toml"
    assert loaded.source_for_key("ci-command") == "orchestune.toml"
    assert loaded.source_for_key("reviewer-bot") == "orchestune.toml"
    assert validated["ci_evidence_source"] == "remote"
    assert validated["ci_command"] == "pytest -q"
    assert validated["reviewer_bot"] == "claude"
    assert validated["max_tokens_per_task"] == 12345


def test_worktree_local_orchestune_toml_overrides_primary_per_key(
    tmp_path: Path,
) -> None:
    primary, worktree = _create_primary_and_worktree(tmp_path)
    (primary / "orchestune.toml").write_text(
        'ci-command = "pytest -q"\n'
        'reviewer-bot = "claude"\n'
        "max-concurrent = 4\n"
        "\n"
        "[reviewer_by_target]\n"
        'codex-cli = "codex"\n',
        encoding="utf-8",
    )
    (worktree / "orchestune.toml").write_text(
        'reviewer_bot = "codex"\n'
        "\n"
        "[reviewer-by-target]\n"
        'claude-cli = "claude"\n',
        encoding="utf-8",
    )

    loaded = find_and_load_config_with_sources(worktree)
    validated = validate_toml_config(loaded.config)

    assert loaded.loaded_files == ("pyproject.toml", "orchestune.toml")
    # Inherited from worktree/pyproject.toml
    assert validated["ci_evidence_source"] == "remote"
    # Inherited from primary/orchestune.toml
    assert validated["ci_command"] == "pytest -q"
    assert validated["max_concurrent"] == 4
    # Overridden by worktree/orchestune.toml (hyphen/underscore alias normalized)
    assert validated["reviewer_bot"] == "codex"
    # Nested table merged across all three layers
    assert validated["reviewer_by_target"] == {
        "codex-cli": "codex",
        "claude-cli": "claude",
    }


def test_worktree_uses_its_own_pyproject_as_base(tmp_path: Path) -> None:
    primary, worktree = _create_primary_and_worktree(tmp_path)
    (worktree / "pyproject.toml").write_text(
        "[tool.orchestune]\n" 'ci-evidence-source = "local"\n' "max-concurrent = 5\n",
        encoding="utf-8",
    )
    (primary / "orchestune.toml").write_text(
        'ci-command = "pytest"\n',
        encoding="utf-8",
    )

    validated = validate_toml_config(find_and_load_config_file(worktree))
    assert validated["ci_evidence_source"] == "local"
    assert validated["max_concurrent"] == 5
    assert validated["ci_command"] == "pytest"


def test_submodule_git_file_does_not_inherit_parent_orchestune_toml(
    tmp_path: Path,
) -> None:
    parent = tmp_path / "parent"
    (parent / ".git" / "modules" / "sub").mkdir(parents=True)
    (parent / "orchestune.toml").write_text(
        'reviewer-bot = "claude"\n', encoding="utf-8"
    )
    sub = parent / "sub"
    sub.mkdir()
    (sub / ".git").write_text("gitdir: ../.git/modules/sub\n", encoding="utf-8")

    assert resolve_primary_checkout_root(sub) == sub.resolve()
    assert find_and_load_config_file(sub) == {}


def test_malformed_primary_orchestune_toml_fails_closed_even_with_worktree_override(
    tmp_path: Path,
) -> None:
    primary, worktree = _create_primary_and_worktree(tmp_path)
    (primary / "orchestune.toml").write_text("[broken\n", encoding="utf-8")
    (worktree / "orchestune.toml").write_text(
        'reviewer-bot = "codex"\n', encoding="utf-8"
    )

    with pytest.raises(ConfigError, match="orchestune.toml"):
        find_and_load_config_file(worktree)


def test_completion_policy_dispatch_reviewer_and_maintenance_agree_in_linked_worktree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_forge: Forge,
) -> None:
    primary, worktree = _create_primary_and_worktree(tmp_path)
    (primary / "orchestune.toml").write_text(
        'reviewer-bot = "claude"\n'
        'dispatch-target = "local"\n'
        "max-tokens-per-task = 77777\n"
        'log-dir = "custom-logs"\n'
        'events-log-path = "custom-events.jsonl"\n',
        encoding="utf-8",
    )

    # 1. completion_policy
    policy = snapshot_publication_policy(worktree)
    assert policy["max_tokens_per_task"] == 77777
    assert policy["dispatch_target"] == "local"

    # 2. dispatch/config/loader
    dispatch_cfg = load_and_resolve_config(
        ["-p", "100"], cwd=worktree, forge=fake_forge
    )
    assert dispatch_cfg.max_tokens_per_task == 77777

    # 3. dispatch/review_cli resolve-bot (via cwd)
    monkeypatch.chdir(worktree)
    assert review_main(["resolve-bot", "--target", "codex-cli", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["reviewer"] == "claude"
    assert payload["config_source"] == "orchestune.toml"

    # 4. maintenance/cli
    maint_paths = resolve_maintenance_paths()
    assert maint_paths.log_dir == (primary / "custom-logs").resolve()
    assert maint_paths.events_log_path == (primary / "custom-events.jsonl").resolve()

    # Now add a worktree-local orchestune.toml override and verify all agree
    (worktree / "orchestune.toml").write_text(
        'reviewer-bot = "codex"\n'
        "max-tokens-per-task = 99999\n"
        'log-dir = "wt-logs"\n',
        encoding="utf-8",
    )

    policy_wt = snapshot_publication_policy(worktree)
    assert policy_wt["max_tokens_per_task"] == 99999
    assert policy_wt["dispatch_target"] == "local"

    dispatch_cfg_wt = load_and_resolve_config(
        ["-p", "100"], cwd=worktree, forge=fake_forge
    )
    assert dispatch_cfg_wt.max_tokens_per_task == 99999

    assert review_main(["resolve-bot", "--target", "codex-cli", "--json"]) == 0
    payload_wt = json.loads(capsys.readouterr().out)
    assert payload_wt["reviewer"] == "codex"
    assert payload_wt["config_source"] == "orchestune.toml"

    maint_paths_wt = resolve_maintenance_paths()
    assert maint_paths_wt.log_dir == (primary / "wt-logs").resolve()
    assert maint_paths_wt.events_log_path == (primary / "custom-events.jsonl").resolve()


def test_linked_worktree_merges_dispatch_profiles_across_layers(
    tmp_path: Path,
) -> None:
    primary, worktree = _create_primary_and_worktree(tmp_path)
    (primary / "orchestune.toml").write_text(
        "[dispatch_profiles.custom-run]\n" "max-cycles = 3\n" "loop = true\n",
        encoding="utf-8",
    )
    (worktree / "orchestune.toml").write_text(
        "[dispatch-profiles.custom-run]\n" "max_cycles = 7\n",
        encoding="utf-8",
    )

    loaded = find_and_load_config_with_sources(worktree)
    validated = validate_toml_config(loaded.config)

    assert validated["dispatch_profiles"]["custom-run"] == {
        "max_cycles": 7,
        "loop": True,
    }
    assert (
        loaded.source_for_key("dispatch_profiles", "custom-run", "max-cycles")
        == "orchestune.toml"
    )
    assert (
        loaded.source_for_key("dispatch_profiles", "custom-run", "loop")
        == "orchestune.toml"
    )
