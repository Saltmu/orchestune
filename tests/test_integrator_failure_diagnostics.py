"""Tests for integrator failure diagnostics extraction, masking, and persistence (#2523)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from orchestune.dispatch import pre_scheduling_integration as psi_module
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.dispatcher import DispatcherRuntime, main
from orchestune.dispatch.pre_scheduling_integration import _run_semantic_integrator
from orchestune.dispatch.result import PhaseStatus
from orchestune.forge import ForgeAuthError, ForgeError
from orchestune.infra.execution_deadline import ExecutionCommandTimeout
from orchestune.integrator import Integrator, IntegratorConfig
from orchestune.integrator.failure_diagnostics import (
    extract_failure_diagnostics,
    format_failure_summary,
    redact_diagnostic_text,
    truncate_text,
)
from orchestune.integrator.types import IntegrationStatus


class TestMaskAndTruncate:
    def test_mask_secrets_redacts_tokens_headers_and_urls(self):
        raw = (
            "ghp_1234567890abcdef token=my_secret_value "
            "Authorization: Bearer abcdef1234567890 "
            "https://x-access-token:ghs_secret999@github.com/org/repo.git "
            "--token supersecretflag"
        )
        masked = redact_diagnostic_text(raw)
        assert "ghp_1234567890abcdef" not in masked
        assert "my_secret_value" not in masked
        assert "abcdef1234567890" not in masked
        assert "ghs_secret999" not in masked
        assert "supersecretflag" not in masked
        assert "[REDACTED]" in masked

    def test_mask_secrets_redacts_quoted_values_with_whitespace(self):
        raw = (
            "stderr: password=\"dummy sensitive value\" api_key: 'another secret token'"
        )
        masked = redact_diagnostic_text(raw)
        assert "dummy sensitive value" not in masked
        assert "another secret token" not in masked
        assert 'password="[REDACTED]"' in masked
        assert "api_key:'[REDACTED]'" in masked

    def test_truncate_text_bounds_long_output(self):
        long_text = "x" * 2000
        truncated = truncate_text(long_text, max_chars=200)
        assert len(truncated) <= 200
        assert truncated.endswith("... [truncated]")


class TestExtractFailureDiagnostics:
    def test_extracts_called_process_error_with_masked_cmd_exit_and_stderr(self):
        err = subprocess.CalledProcessError(
            returncode=128,
            cmd=["gh", "issue", "list", "--token", ("ghp_" + "secret12345")],
            stderr=b"fatal: authentication failed with https://user:secretpw@github.com",
        )
        diag = extract_failure_diagnostics(err, step="PrepareTasksStep")
        assert diag["error_type"] == "CalledProcessError"
        assert diag["step"] == "PrepareTasksStep"
        assert diag["exit_code"] == 128
        assert "gh issue list" in diag["command"]
        assert ("ghp_" + "secret12345") not in diag["command"]
        assert "secretpw" not in diag["stderr"]
        assert "fatal: authentication failed" in diag["stderr"]

        summary = format_failure_summary(diag)
        assert "PrepareTasksStep" in summary
        assert "exit_code=128" in summary
        assert "gh issue list" in summary
        assert ("ghp_" + "secret12345") not in summary

    def test_redacts_separate_secret_flag_argument_in_message_and_summary(self):
        err = subprocess.CalledProcessError(
            returncode=1,
            cmd=["tool", "--password", "dummy-sensitive-value"],
        )
        diag = extract_failure_diagnostics(err, step="PrepareTasksStep")
        assert "dummy-sensitive-value" not in diag["command"]
        assert "dummy-sensitive-value" not in diag["message"]
        assert "dummy-sensitive-value" not in format_failure_summary(diag)

        try:
            raise ForgeError(f"wrapped: {err}") from err
        except ForgeError as wrapped:
            wrapped_diag = extract_failure_diagnostics(wrapped)
        assert "dummy-sensitive-value" not in wrapped_diag["message"]
        assert "dummy-sensitive-value" not in format_failure_summary(wrapped_diag)

    def test_redacts_inline_secret_flag_with_spaces_in_command_and_message(self):
        err = subprocess.CalledProcessError(
            returncode=1,
            cmd=["tool", "--password=dummy sensitive value"],
        )
        diag = extract_failure_diagnostics(err, step="PrepareTasksStep")
        assert "dummy" not in diag["command"]
        assert "sensitive value" not in diag["command"]
        assert "sensitive value" not in diag["message"]
        assert "sensitive value" not in format_failure_summary(diag)
        assert "--password=[REDACTED]" in diag["command"]

        try:
            raise ForgeError(f"wrapped: {err}") from err
        except ForgeError as wrapped:
            wrapped_diag = extract_failure_diagnostics(wrapped)
        assert "sensitive value" not in wrapped_diag["message"]
        assert "sensitive value" not in format_failure_summary(wrapped_diag)

    def test_extracts_chained_called_process_error_from_forge_error(self):
        inner = subprocess.CalledProcessError(
            returncode=1,
            cmd=["gh", "pr", "list", "--repo", "Saltmu/orchestune"],
            stderr="GraphQL: API rate limit exceeded",
        )
        try:
            raise ForgeError("gh pr list failed") from inner
        except ForgeError as outer:
            diag = extract_failure_diagnostics(outer, step="PrepareTasksStep")

        assert diag["error_type"] == "ForgeError"
        assert diag["exit_code"] == 1
        assert "gh pr list" in diag["command"]
        assert "API rate limit exceeded" in diag["stderr"]

    def test_extracts_os_error_details(self):
        err = FileNotFoundError(2, "No such file or directory", "/tmp/missing-bin")
        diag = extract_failure_diagnostics(err, step="PrepareTasksStep")
        assert diag["error_type"] == "FileNotFoundError"
        assert diag["errno"] == 2
        assert diag["filename"] == "/tmp/missing-bin"


class TestPipelineAndDispatchDiagnostics:
    def test_pipeline_records_and_logs_diagnostics_on_unexpected_exception(
        self, integrator_env, capsys
    ):
        err = RuntimeError("unexpected boom with ghp_leakedtoken999")
        integrator_env.list_issues_by_label.side_effect = err

        with pytest.raises(RuntimeError, match="unexpected boom"):
            Integrator(IntegratorConfig(parent_issue_number=100, apply=True)).run()

        captured = capsys.readouterr()
        assert "PrepareTasksStep" in captured.err
        assert "RuntimeError" in captured.err
        assert "ghp_leakedtoken999" not in captured.err

    def test_pre_scheduling_integrator_preserves_diagnostics_on_uncaught_exception(
        self, monkeypatch, capsys, tmp_path: Path, fake_forge
    ):
        err = subprocess.CalledProcessError(
            returncode=22,
            cmd=["gh", "api", "graphql"],
            stderr="HTTP 502 Bad Gateway",
        )
        monkeypatch.setattr(
            psi_module,
            "Integrator",
            Mock(return_value=Mock(run=Mock(side_effect=err))),
        )
        cfg = DispatcherConfig(
            parent_issue_number=100,
            apply=False,
            semantic_review_mode="off",
            events_log_path=tmp_path / "events.jsonl",
            forge=fake_forge,
        )
        result = _run_semantic_integrator(cfg, semantic_review_enabled=False)

        assert result.status == PhaseStatus.RETRYABLE_FAILURE
        assert result.retryable is True
        assert result.error_message is not None
        assert "exit_code=22" in result.error_message
        assert "HTTP 502 Bad Gateway" in result.error_message
        assert result.report is not None
        assert result.report["failure_diagnostics"]["exit_code"] == 22
        assert "HTTP 502 Bad Gateway" in capsys.readouterr().err

    def test_pre_scheduling_integrator_preserves_forge_auth_error_fatal(
        self, monkeypatch, tmp_path: Path, fake_forge
    ):
        monkeypatch.setattr(
            psi_module,
            "Integrator",
            Mock(
                return_value=Mock(run=Mock(side_effect=ForgeAuthError("not logged in")))
            ),
        )
        cfg = DispatcherConfig(
            parent_issue_number=100,
            apply=False,
            semantic_review_mode="off",
            events_log_path=tmp_path / "events.jsonl",
            forge=fake_forge,
        )
        result = _run_semantic_integrator(cfg, semantic_review_enabled=False)

        assert result.status == PhaseStatus.FATAL_FAILURE
        assert result.retryable is False

    def test_failed_cycle_saves_failure_evidence_without_creating_result_json(
        self, tmp_path: Path, fake_forge
    ):
        err = subprocess.CalledProcessError(
            returncode=1,
            cmd=["git", "fetch", "https://user:secret_tok@github.com/org/repo.git"],
            stderr="fatal: could not read from remote repository",
        )
        cfg = DispatcherConfig(
            parent_issue_number=100,
            apply=False,
            report_path=tmp_path / "result.json",
            run_state_path=tmp_path / "run-state.json",
            events_log_path=tmp_path / "events.jsonl",
            not_needed_review_state_path=tmp_path / "not-needed.json",
            report_dir=tmp_path / "reports",
            forge=fake_forge,
        )
        runtime = DispatcherRuntime(
            load_and_resolve_config=Mock(return_value=cfg),
            run_dispatch_cycle=Mock(side_effect=err),
        )
        assert main([], runtime=runtime) == 1
        assert cfg.report_path is not None
        assert not cfg.report_path.exists()
        failure_path = tmp_path / "result.failure.json"
        assert failure_path.exists()
        payload = json.loads(failure_path.read_text(encoding="utf-8"))
        assert payload["status"] == "failed"
        assert payload["failure_diagnostics"]["exit_code"] == 1
        assert "secret_tok" not in payload["failure_diagnostics"]["command"]
        assert (
            "could not read from remote repository"
            in payload["failure_diagnostics"]["stderr"]
        )

    def test_execution_timeout_not_swallowed_by_prepare_tasks(
        self, integrator_env, tmp_path: Path, fake_forge
    ):
        from orchestune.integrator.steps import PrepareTasksStep
        from orchestune.integrator.types import IntegrationContext

        integrator_env.list_issues_by_label.side_effect = ExecutionCommandTimeout(
            "gh issue list", 60, "normal"
        )
        cfg = IntegratorConfig(
            parent_issue_number=100,
            apply=True,
            repository_root=tmp_path,
            forge=fake_forge,
        )
        ctx = IntegrationContext(
            config=cfg,
            repository_root=tmp_path,
            original_root=tmp_path,
            base_branch="main",
            temp_branch="temp",
        )
        with pytest.raises(ExecutionCommandTimeout):
            PrepareTasksStep().execute(ctx)

        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()
        assert res["status"] in (
            IntegrationStatus.EXECUTION_TIMED_OUT,
            IntegrationStatus.EXECUTION_RETRY_EXHAUSTED,
        )
