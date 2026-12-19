"""Pre-scheduling integration boundary for the Dispatcher (#1377).

Orchestrates pending not-needed review polling, layer-2 semantic review advancement,
and Integrator execution between the pre-integration cycle and the scheduling cycle,
outside the run_state lock.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from pathlib import Path

from orchestune.config_schema import stale_read_gate_conflict
from orchestune.cycle_cache_contracts import OutcomeCachePort
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.result import PhaseResult, PhaseStatus
from orchestune.dispatch.semantic_review.postcycle import (
    SUCCESS_STATUSES as SEMANTIC_SUCCESS_STATUSES,
)
from orchestune.dispatch.semantic_review.postcycle import (
    WARNING_STATUSES,
    advance_pending_semantic_reviews,
)
from orchestune.dispatch.targets import ClaudeCodeCloudRoutineDispatchTarget
from orchestune.forge import Forge, ForgeAuthError
from orchestune.integrator import IntegrationStatus, Integrator, IntegratorConfig
from orchestune.integrator.coordinator import (
    DEFAULT_NOT_NEEDED_REVIEW_TIMEOUT_SECONDS,
    IntegrationCoordinator,
    process_pending_not_needed_reviews,
)
from orchestune.integrator.failure_diagnostics import (
    extract_failure_diagnostics,
    format_failure_summary,
)
from orchestune.operator_guidance import (
    format_integrator_warning_guidance,
    format_layer2_review_gate_guidance,
    format_semantic_review_warning_guidance,
)

_INTEGRATOR_SUCCESS_STATUSES = {
    IntegrationStatus.SUCCESS,
    IntegrationStatus.NO_DONE_TASKS,
    IntegrationStatus.SEMANTIC_REVIEW_PENDING,
    IntegrationStatus.REMOTE_CI_PENDING,
}

_INTEGRATOR_MUTATION_KEYS = (
    "retried_closed_issues",
    "retried_deleted_branches",
    "closed_issues",
    "deleted_branches",
    "merged_tasks",
    "failed_tasks",
    "newly_included",
    "escalated_issues",
    "recovered_merged_children",
    "merged_recovery_changed",
)

_INTEGRATOR_HUMAN_REVIEW_STATUSES = {
    IntegrationStatus.EXECUTION_CLEANUP_FAILED,
    IntegrationStatus.EXECUTION_RETRY_EXHAUSTED,
    IntegrationStatus.EXECUTION_INDETERMINATE,
}


def _decide_semantic_review_enabled() -> bool:
    return os.environ.get("ORCHESTUNE_SEMANTIC_REVIEW", "1") != "0"


def _emit_layer2_guidance_hint(report: dict) -> None:
    for line in format_semantic_review_warning_guidance(report):
        print(f"Hint: semantic_review {line}", file=sys.stderr)
    targets = [report]
    details = report.get("details")
    if isinstance(details, dict):
        targets.extend(v for v in details.values() if isinstance(v, dict))
    for item in targets:
        status = str(item.get("status") or "")
        if status in {
            IntegrationStatus.REVIEW_GATE_BLOCKED.value,
            IntegrationStatus.SEMANTIC_REVIEW_PENDING.value,
        }:
            guidance = format_layer2_review_gate_guidance(item)
            if guidance is not None:
                print(f"Hint: {status} {guidance}", file=sys.stderr)
        elif (exec_hint := format_integrator_warning_guidance(item)) is not None:
            print(f"Hint: {status} {exec_hint}", file=sys.stderr)


def _run_best_effort_phase(
    *,
    phase_name: str,
    report_label: str,
    work: Callable[[], dict],
    auth_error: ForgeAuthError | None,
    auth_error_message: str,
    failure_message: str,
    evaluate_report: Callable[[dict], tuple[PhaseStatus, bool]] | None = None,
) -> PhaseResult:
    try:
        if auth_error is not None:
            raise auth_error

        report = work()
        print(f"{report_label}:", file=sys.stderr)
        print(json.dumps(report, ensure_ascii=False, indent=2), file=sys.stderr)
        _emit_layer2_guidance_hint(report)

        if evaluate_report is not None:
            status, retryable = evaluate_report(report)
        else:
            status, retryable = PhaseStatus.SUCCESS, False

        return PhaseResult(
            phase_name=phase_name,
            status=status,
            report=report,
            retryable=retryable,
            stage="integration_boundary",
        )
    except ForgeAuthError as e:
        print(f"Error: {auth_error_message}: {e}", file=sys.stderr)
        return PhaseResult(
            phase_name=phase_name,
            status=PhaseStatus.FATAL_FAILURE,
            error_message=str(e),
            retryable=False,
            stage="integration_boundary",
        )
    except Exception as e:  # noqa: BLE001 - boundary: normalize integration failures into the existing retryable/fatal phase result
        diag = extract_failure_diagnostics(e, step=phase_name)
        summary = format_failure_summary(diag)
        print(f"Warning: {failure_message}: {summary}", file=sys.stderr)
        return PhaseResult(
            phase_name=phase_name,
            status=PhaseStatus.RETRYABLE_FAILURE,
            report={"error": summary, "failure_diagnostics": diag},
            error_message=summary,
            retryable=True,
            stage="integration_boundary",
        )


def _poll_pending_not_needed_reviews(
    state_path: Path,
    forge: Forge | None = None,
    auth_error: ForgeAuthError | None = None,
    timeout_seconds: float = DEFAULT_NOT_NEEDED_REVIEW_TIMEOUT_SECONDS,
) -> PhaseResult:
    def work() -> dict:
        return process_pending_not_needed_reviews(
            state_path, forge=forge, timeout_seconds=timeout_seconds
        )

    return _run_best_effort_phase(
        phase_name="poll_pending_not_needed_reviews",
        report_label="Pending Not-Needed Review Report",
        work=work,
        auth_error=auth_error,
        auth_error_message="authentication failed while polling reviews",
        failure_message="failed to process pending not-needed reviews",
    )


def _build_integrator_config(
    config: DispatcherConfig,
    semantic_review_enabled: bool,
    outcome_cache: OutcomeCachePort | None = None,
) -> IntegratorConfig:
    integrator_config = IntegratorConfig(
        parent_issue_number=config.parent_issue_number,
        apply=config.apply,
        forge=config.forge,
        ci_command=config.ci_command,
        dag_ignore_patterns=config.dag_ignore_patterns,
        dag_similarity_threshold=config.dag_similarity_threshold,
        child_review_gate=config.child_review_gate,
        semantic_review_mode=config.semantic_review_mode,
        stale_read_gate=config.stale_read_gate,
        force_integration_review=config.force_integration_review,
        integration_dependency_timeout_seconds=config.integration_dependency_timeout_seconds,
        integration_ci_timeout_seconds=config.integration_ci_timeout_seconds,
        integration_remote_ci_timeout_seconds=config.integration_remote_ci_timeout_seconds,
        ci_evidence_source=config.ci_evidence_source,
        required_ci_checks=config.required_ci_checks,
        integration_cycle_timeout_seconds=config.integration_cycle_timeout_seconds,
        integration_cleanup_timeout_seconds=config.integration_cleanup_timeout_seconds,
        integration_command_timeout_seconds=config.integration_command_timeout_seconds,
        max_integration_timeout_retries=config.max_integration_timeout_retries,
        integration_timeout_backoff_seconds=config.integration_timeout_backoff_seconds,
        progress=config.progress,
        outcome_cache=outcome_cache,
    )
    if config.semantic_review_mode == "required":
        integrator_config.enable_semantic_review = True
    elif config.semantic_review_mode == "advisory":
        if semantic_review_enabled and isinstance(
            config.dispatch_target, ClaudeCodeCloudRoutineDispatchTarget
        ):
            integrator_config.enable_semantic_review = True
            integrator_config.coordinator = IntegrationCoordinator(
                config.dispatch_target
            )
        else:
            integrator_config.enable_semantic_review = False
    else:
        integrator_config.enable_semantic_review = False
    _reject_stale_read_gate_handoff(config, semantic_review_enabled)
    return integrator_config


def _reject_stale_read_gate_handoff(
    config: DispatcherConfig, semantic_review_enabled: bool
) -> None:
    """Use the incoming enable flag, not the mode-forced attribute (#1384)."""
    message = stale_read_gate_conflict(
        config.stale_read_gate,
        config.semantic_review_mode,
        review_enabled=semantic_review_enabled,
    )
    if message is not None:
        raise ValueError(message)


def _advance_pending_semantic_reviews(
    config: DispatcherConfig, auth_error: ForgeAuthError | None = None
) -> PhaseResult:
    def work() -> dict:
        return advance_pending_semantic_reviews(config)

    def evaluate_report(report: dict) -> tuple[PhaseStatus, bool]:
        statuses = {attempt.get("status") for attempt in report.get("attempts", [])}
        if statuses - SEMANTIC_SUCCESS_STATUSES - WARNING_STATUSES:
            return PhaseStatus.RETRYABLE_FAILURE, True
        cleanup = {entry.get("status") for entry in report.get("cleanup", [])}
        if statuses & WARNING_STATUSES or "failed" in cleanup:
            return PhaseStatus.WARNING, False
        return PhaseStatus.SUCCESS, False

    return _run_best_effort_phase(
        phase_name="advance_pending_semantic_reviews",
        report_label="Semantic Review Cycle Report",
        work=work,
        auth_error=auth_error,
        auth_error_message="authentication failed while advancing semantic reviews",
        failure_message="failed to advance pending semantic reviews",
        evaluate_report=evaluate_report,
    )


def _run_semantic_integrator(
    config: DispatcherConfig,
    semantic_review_enabled: bool,
    auth_error: ForgeAuthError | None = None,
    outcome_cache: OutcomeCachePort | None = None,
) -> PhaseResult:
    def work() -> dict:
        if outcome_cache is None:
            integrator_config = _build_integrator_config(
                config,
                semantic_review_enabled,
            )
        else:
            integrator_config = _build_integrator_config(
                config,
                semantic_review_enabled,
                outcome_cache=outcome_cache,
            )
        return dict(Integrator(integrator_config).run())

    def evaluate_report(report: dict) -> tuple[PhaseStatus, bool]:
        status = report.get("status")
        if status == IntegrationStatus.REVIEW_GATE_BLOCKED:
            return PhaseStatus.WARNING, False
        if status in _INTEGRATOR_HUMAN_REVIEW_STATUSES:
            return PhaseStatus.WARNING, False
        if status not in _INTEGRATOR_SUCCESS_STATUSES:
            return PhaseStatus.RETRYABLE_FAILURE, True
        return PhaseStatus.SUCCESS, False

    return _run_best_effort_phase(
        phase_name="run_semantic_integrator",
        report_label="Integrator Report",
        work=work,
        auth_error=auth_error,
        auth_error_message="authentication failed while running Integrator",
        failure_message="Integrator failed to run",
        evaluate_report=evaluate_report,
    )


def _pre_scheduling_integration_steps(
    config: DispatcherConfig,
    semantic_review_enabled: bool,
    auth_error: ForgeAuthError | None = None,
    outcome_cache: OutcomeCachePort | None = None,
) -> list[tuple[str, Callable[[], PhaseResult], bool]]:
    return [
        (
            "poll_pending_not_needed_reviews",
            lambda: _poll_pending_not_needed_reviews(
                config.not_needed_review_state_path,
                forge=config.forge,
                auth_error=auth_error,
                timeout_seconds=config.not_needed_review_timeout_seconds,
            ),
            semantic_review_enabled,
        ),
        (
            "advance_pending_semantic_reviews",
            lambda: _advance_pending_semantic_reviews(config, auth_error=auth_error),
            True,
        ),
        (
            "run_semantic_integrator",
            lambda: (
                _run_semantic_integrator(
                    config,
                    semantic_review_enabled,
                    auth_error=auth_error,
                )
                if outcome_cache is None
                else _run_semantic_integrator(
                    config,
                    semantic_review_enabled,
                    auth_error=auth_error,
                    outcome_cache=outcome_cache,
                )
            ),
            True,
        ),
    ]
