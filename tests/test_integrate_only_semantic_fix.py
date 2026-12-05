"""Regression tests for #2093: --integrate-only semantic fix and pre-launch refusal."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from orchestune.dispatch import targets
from orchestune.dispatch.config.loader import load_and_resolve_config
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.semantic_review import adapters
from orchestune.dispatch.targets import (
    LocalLaunchRefusedError,
    LocalProcessDispatchTarget,
)
from orchestune.review.semantic_gate import SemanticOperationStatus
from orchestune.targets.contracts import DispatchHandle
from tests.review.semantic_review_state_support import HEAD

pytestmark = pytest.mark.integration


def test_integrate_only_apply_with_unsafe_flag_allows_semantic_fix_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = load_and_resolve_config(
        [
            "-p",
            "1898",
            "--apply",
            "--integrate-only",
            "--allow-unsafe-agent-execution",
            "--dispatch-target",
            "codex-cli",
        ],
        cwd=tmp_path,
        forge=MagicMock(),
        load_config_fn=lambda _p: {},
    )
    assert isinstance(cfg.dispatch_target, LocalProcessDispatchTarget)
    assert cfg.dispatch_target.preview is False
    assert cfg.dispatch_target.requires_unsafe_opt_in is False

    monkeypatch.setattr(adapters, "probe_claim_backend", lambda _root: None)
    preflight = adapters.validate_semantic_review_preflight(
        cfg,
        repository_root=tmp_path,
        which_fn=lambda binary: f"/usr/bin/{binary}",
    )
    assert preflight.ok is True, preflight

    expected_handle = DispatchHandle(
        pid=4242, branch_name="fix/op-1", target_name="codex-cli"
    )
    launch_stub = MagicMock(return_value=expected_handle)
    monkeypatch.setattr(targets, "launch_local_semantic_fix", launch_stub)
    handle = cfg.dispatch_target.launch_semantic_fix(
        operation_id="op-1",
        prompt="fix review findings",
        expected_head_sha=HEAD,
        worktree_root=tmp_path,
        repo_root=tmp_path,
    )
    assert handle == expected_handle
    launch_stub.assert_called_once()


def test_integrate_only_apply_without_unsafe_flag_fails_closed_for_local_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = load_and_resolve_config(
        [
            "-p",
            "1898",
            "--apply",
            "--integrate-only",
            "--dispatch-target",
            "codex-cli",
        ],
        cwd=tmp_path,
        forge=MagicMock(),
        load_config_fn=lambda _p: {},
    )
    assert isinstance(cfg.dispatch_target, LocalProcessDispatchTarget)
    assert cfg.dispatch_target.preview is False
    assert cfg.dispatch_target.requires_unsafe_opt_in is True

    monkeypatch.setattr(adapters, "probe_claim_backend", lambda _root: None)
    preflight = adapters.validate_semantic_review_preflight(
        cfg,
        repository_root=tmp_path,
        which_fn=lambda binary: f"/usr/bin/{binary}",
    )
    assert preflight.ok is False
    assert preflight.error_code == "fix_provider_unavailable"
    assert preflight.error_message is not None
    assert "--allow-unsafe-agent-execution" in preflight.error_message

    with pytest.raises(LocalLaunchRefusedError, match="allow-unsafe-agent-execution"):
        cfg.dispatch_target.launch_semantic_fix(
            operation_id="op-1",
            prompt="fix review findings",
            expected_head_sha=HEAD,
            worktree_root=tmp_path,
            repo_root=tmp_path,
        )

    result = adapters.dispatch_semantic_fix_agent(
        cfg.dispatch_target,
        pr_number=2092,
        attempt_id="attempt-2093",
        operation_id="op-1",
        temp_branch="tmp/int-1898",
        expected_head_sha=HEAD,
        round_number=1,
    )
    assert result.status == SemanticOperationStatus.FAILED
    assert result.error_code == "launch_refused"


def test_preview_mode_still_refuses_semantic_fix_launch(tmp_path: Path) -> None:
    cfg = load_and_resolve_config(
        [
            "-p",
            "1898",
            "--integrate-only",
            "--allow-unsafe-agent-execution",
            "--dispatch-target",
            "codex-cli",
        ],
        cwd=tmp_path,
        forge=MagicMock(),
        load_config_fn=lambda _p: {},
    )
    assert isinstance(cfg.dispatch_target, LocalProcessDispatchTarget)
    assert cfg.dispatch_target.preview is True
    with pytest.raises(
        LocalLaunchRefusedError, match="preview does not launch local CLI agents"
    ):
        cfg.dispatch_target.launch_semantic_fix(
            operation_id="op-1",
            prompt="fix review findings",
            expected_head_sha=HEAD,
            worktree_root=tmp_path,
            repo_root=tmp_path,
        )

    result = adapters.dispatch_semantic_fix_agent(
        cfg.dispatch_target,
        pr_number=2092,
        attempt_id="attempt-2093",
        operation_id="op-1",
        temp_branch="tmp/int-1898",
        expected_head_sha=HEAD,
        round_number=1,
    )
    assert result.status == SemanticOperationStatus.FAILED
    assert result.error_code == "launch_refused"


def test_fix_provider_error_allows_non_local_target_without_unsafe_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = DispatcherConfig(
        parent_issue_number=1898,
        apply=True,
        integrate_only=True,
        semantic_review_mode="required",
        semantic_review_provider="codex",
        semantic_fix_provider="codex-cloud",
        events_log_path=tmp_path / "events.jsonl",
        forge=MagicMock(),
    )
    monkeypatch.setenv("ORCHESTUNE_CODEX_CLOUD_ENV", "env-123")
    monkeypatch.setattr(adapters, "probe_claim_backend", lambda _root: None)
    preflight = adapters.validate_semantic_review_preflight(
        cfg,
        repository_root=tmp_path,
        which_fn=lambda binary: f"/usr/bin/{binary}",
    )
    assert preflight.ok is True, preflight


def test_integrate_only_apply_without_unsafe_flag_emits_startup_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    load_and_resolve_config(
        [
            "-p",
            "1898",
            "--apply",
            "--integrate-only",
            "--dispatch-target",
            "codex-cli",
        ],
        cwd=tmp_path,
        forge=MagicMock(),
        load_config_fn=lambda _p: {},
    )
    err = capsys.readouterr().err
    assert "Warning:" in err
    assert "fix_provider_unavailable" in err
    assert "--allow-unsafe-agent-execution" in err
    assert "codex-cli" in err


def test_integrate_only_apply_with_unsafe_flag_emits_no_startup_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    load_and_resolve_config(
        [
            "-p",
            "1898",
            "--apply",
            "--integrate-only",
            "--allow-unsafe-agent-execution",
            "--dispatch-target",
            "codex-cli",
        ],
        cwd=tmp_path,
        forge=MagicMock(),
        load_config_fn=lambda _p: {},
    )
    err = capsys.readouterr().err
    assert "fix_provider_unavailable" not in err


def test_integrate_only_apply_with_semantic_review_off_emits_no_startup_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    load_and_resolve_config(
        [
            "-p",
            "1898",
            "--apply",
            "--integrate-only",
            "--semantic-review-mode",
            "off",
            "--dispatch-target",
            "codex-cli",
        ],
        cwd=tmp_path,
        forge=MagicMock(),
        load_config_fn=lambda _p: {},
    )
    err = capsys.readouterr().err
    assert "fix_provider_unavailable" not in err


def test_integrate_only_preview_or_cloud_fix_provider_emits_no_startup_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    load_and_resolve_config(
        [
            "-p",
            "1898",
            "--integrate-only",
            "--dispatch-target",
            "codex-cli",
        ],
        cwd=tmp_path,
        forge=MagicMock(),
        load_config_fn=lambda _p: {},
    )
    load_and_resolve_config(
        [
            "-p",
            "1898",
            "--apply",
            "--integrate-only",
            "--dispatch-target",
            "codex-cli",
        ],
        cwd=tmp_path,
        forge=MagicMock(),
        load_config_fn=lambda _p: {"semantic-fix-provider": "codex-cloud"},
    )
    err = capsys.readouterr().err
    assert "fix_provider_unavailable" not in err
