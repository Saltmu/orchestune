"""Regression tests for #2098: actionable next-step guidance on WARN/Error outputs."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from orchestune.dispatch import loop, targets
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.dispatcher import _DispatcherRunResult
from orchestune.dispatch.pre_scheduling_integration import _run_best_effort_phase
from orchestune.dispatch.reporting.summary import ForgeFailureCompletion, _warning_text
from orchestune.dispatch.result import PhaseResult, PhaseStatus
from orchestune.dispatch.targets import (
    TargetBuildConfig,
    _build_cloud_routine_target,
    _build_codex_cloud_target,
    build_dispatch_target,
)
from orchestune.operator_guidance import (
    format_integrator_warning_guidance,
    format_layer2_review_gate_guidance,
    format_semantic_review_warning_guidance,
)


def test_format_integrator_warning_guidance_covers_execution_statuses() -> None:
    for status in (
        "execution_cleanup_failed",
        "execution_retry_exhausted",
        "execution_indeterminate",
    ):
        text = format_integrator_warning_guidance(
            {"status": status, "integration_pr_number": 2092, "error": "timed out"},
            parent=1898,
        )
        assert text is not None
        assert "pr=#2092" in text
        assert "orchestune status -p 1898" in text
        assert "orchestune status -p 1898 --detail" in text


def test_format_semantic_review_warning_guidance_covers_warnings_and_cleanup() -> None:
    lines = format_semantic_review_warning_guidance(
        {
            "attempts": [
                {
                    "status": "held",
                    "pr_number": 2092,
                    "next_phase": "fix_in_progress",
                    "details": {"reason": "operation_in_flight"},
                }
            ],
            "cleanup": [{"status": "failed", "pr_number": 2092, "error": "git err"}],
        }
    )
    joined = "\n".join(lines)
    assert "pr=#2092" in joined
    assert "orchestune review status --pr 2092" in joined
    assert "cleanup" in joined.lower()


def test_pre_scheduling_integration_emits_hints_for_execution_and_semantic_warnings(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _run_best_effort_phase(
        phase_name="run_semantic_integrator",
        report_label="Integrator Report",
        work=lambda: {
            "status": "execution_indeterminate",
            "integration_pr_number": 2092,
            "error": "cleanup interrupted",
        },
        auth_error=None,
        auth_error_message="auth",
        failure_message="fail",
    )
    _run_best_effort_phase(
        phase_name="advance_pending_semantic_reviews",
        report_label="Semantic Review Cycle Report",
        work=lambda: {
            "attempts": [
                {
                    "status": "state_unreadable",
                    "pr_number": 2092,
                    "details": {"reason": "corrupt"},
                }
            ],
            "cleanup": [],
        },
        auth_error=None,
        auth_error_message="auth",
        failure_message="fail",
    )
    err = capsys.readouterr().err
    assert "execution_indeterminate" in err
    assert "orchestune review status --pr 2092" in err


def test_loop_cycle_status_lines_include_guidance_for_handoff_held_and_skips() -> None:
    event = SimpleNamespace(
        action="completion_handoff_held", issue_number=101, reason="dirty"
    )
    skip = SimpleNamespace(issue_number=102, reason="external_lock")
    run_result = SimpleNamespace(
        integrator_run_report=None,
        pre_integration_report=None,
        report=SimpleNamespace(
            completion_events=(event,),
            skips=(skip,),
        ),
        post_cycle_phases=(),
        pre_scheduling_phases=(),
    )
    outcome = SimpleNamespace(run_result=run_result)
    lines = loop._cycle_status_lines(cast(Any, outcome), parent=1898)  # noqa: SLF001
    joined = "\n".join(lines)
    assert "handoff_held=#101(dirty)" in joined
    assert "orchestune status -p 1898 --detail" in joined
    assert "orchestune recover --issue 101" in joined
    assert "skipped=#102(external_lock)" in joined


def test_loop_summary_includes_actionable_hints_for_auth_and_lock(
    tmp_path: Path,
) -> None:
    emitted: list[str] = []

    class _Out:
        def text_block(self, text: str, multiline: bool = True) -> str:
            return text

        def emit(self, text: str) -> None:
            emitted.append(text)

    cfg = DispatcherConfig(
        parent_issue_number=1898,
        run_state_path=tmp_path / "run_state.json",
        events_log_path=tmp_path / "events.jsonl",
        forge=MagicMock(),
    )
    session = SimpleNamespace(
        cycles=1,
        latest_report=None,
        invalid_parent_detail="",
        output=_Out(),
    )
    loop._summary(cfg, loop.LoopStopReason.AUTH_ERROR, cast(Any, session), 1.0)  # noqa: SLF001
    loop._summary(cfg, loop.LoopStopReason.LOCK_CONTENDED, cast(Any, session), 1.0)  # noqa: SLF001
    assert "gh auth status" in emitted[0]
    assert "lock:" in emitted[1]


def test_target_fallback_warnings_and_forge_warning_include_remediation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(targets, "detect_installed_local_cli", lambda: None)
    build_dispatch_target(
        TargetBuildConfig(
            dispatch_target_name="auto",
            routine_id=None,
            routine_token=None,
            log_dir=tmp_path,
            local_cmd=None,
            codex_cloud_env=None,
            allow_unsafe_agent_execution=False,
        )
    )
    monkeypatch.delenv("ORCHESTUNE_ROUTINE_ID", raising=False)
    monkeypatch.delenv("ORCHESTUNE_ROUTINE_TOKEN", raising=False)
    _build_cloud_routine_target(None, None, None)
    monkeypatch.delenv("ORCHESTUNE_CODEX_CLOUD_ENV", raising=False)
    _build_codex_cloud_target(None, tmp_path, None)
    err = capsys.readouterr().err
    assert "--dispatch-target" in err
    assert "orchestune.toml" in err

    warn_text = _warning_text(
        ForgeFailureCompletion(
            issue_number=101,
            worktree_path=str(tmp_path),
            operation="list_comments",
            error="HTTP 403",
        )
    )
    assert "gh auth status" in warn_text
    assert "rate limit" in warn_text


def test_loop_cycle_status_lines_reads_real_dispatcher_run_result_warnings() -> None:
    exec_phase = PhaseResult(
        phase_name="run_semantic_integrator",
        status=PhaseStatus.WARNING,
        report={
            "status": "execution_retry_exhausted",
            "integration_pr_number": 2092,
            "error": "cleanup timed out",
        },
    )
    sem_phase = PhaseResult(
        phase_name="advance_pending_semantic_reviews",
        status=PhaseStatus.WARNING,
        report={
            "attempts": [
                {
                    "status": "held",
                    "pr_number": 2092,
                    "details": {"reason": "operation_in_flight"},
                }
            ],
            "cleanup": [],
        },
    )
    run_result = _DispatcherRunResult(
        report=SimpleNamespace(completion_events=(), skips=()),
        post_cycle_results=[exec_phase, sem_phase],
        integrator_run_report=None,
        integration_results=[exec_phase, sem_phase],
    )
    outcome = SimpleNamespace(run_result=run_result)
    lines = loop._cycle_status_lines(cast(Any, outcome), parent=1898)  # noqa: SLF001
    joined = "\n".join(lines)
    assert lines.count(lines[0]) == 1
    assert "[orchestune:loop] execution_retry_exhausted pr=#2092" in joined
    assert "orchestune status -p 1898" in joined
    assert (
        "[orchestune:loop] semantic_review pr=#2092 reason=operation_in_flight"
        in joined
    )
    assert "orchestune review status --pr 2092" in joined


def test_layer2_guidance_for_invalidation_unconfirmed_avoids_retry_override_resume() -> (
    None
):
    text = format_layer2_review_gate_guidance(
        {
            "integration_pr_number": 2595,
            "semantic_review_phase": "escalated",
            "escalation_reason": "invalidation_unconfirmed",
            "semantic_operation_status": "running",
        }
    )
    assert text is not None
    assert "orchestune review status --pr 2595" in text
    assert "SemanticFixResultV1" in text
    assert "integration/semantic-fix/<operation_id>" in text
    assert "retry/override alone cannot clear this hold" in text
    assert "retry: `orchestune review retry" not in text
    assert "override: `orchestune review override" not in text


@pytest.mark.parametrize("status", ["held", "escalated"])
def test_semantic_review_warning_guidance_for_invalidation_unconfirmed(
    status: str,
) -> None:
    lines = format_semantic_review_warning_guidance(
        {
            "attempts": [
                {
                    "status": status,
                    "pr_number": 2595,
                    "details": {"reason": "invalidation_unconfirmed"},
                }
            ],
            "cleanup": [],
        }
    )
    assert len(lines) == 1
    assert "orchestune review status --pr 2595" in lines[0]
    assert "SemanticFixResultV1" in lines[0]
    assert "integration/semantic-fix/<operation_id>" in lines[0]


def test_layer2_guidance_preserves_existing_escalated_hints() -> None:
    ack = format_layer2_review_gate_guidance(
        {
            "integration_pr_number": 2595,
            "semantic_review_phase": "escalated",
            "escalation_reason": "review_not_acknowledged",
        }
    )
    assert ack is not None
    assert "orchestune review retry --pr 2595" in ack
    assert "orchestune review override --pr 2595" in ack
    unavail = format_layer2_review_gate_guidance(
        {
            "integration_pr_number": 2595,
            "semantic_review_phase": "escalated",
            "escalation_reason": "fix_provider_unavailable",
        }
    )
    assert unavail is not None
    assert "--allow-unsafe-agent-execution" in unavail
