"""Remote CI gate step for the integration pipeline (#2221)."""

from __future__ import annotations

import sys
from datetime import UTC, datetime

from orchestune.infra.git_cli import run_git
from orchestune.integrator.attempt import (
    RemoteCiAttemptStateV1,
    check_fast_forward_identity,
    checkout_verified_attempt_head,
    format_remote_ci_state_marker,
)
from orchestune.integrator.pr import handle_merge_failure
from orchestune.integrator.types import (
    IntegrationComponent,
    IntegrationContext,
    IntegrationReport,
    IntegrationStatus,
)
from orchestune.remote_ci_checks import (
    CheckStatus,
    RemoteChecksEvaluation,
    evaluate_required_checks,
    normalize_required_checks,
)


def _delete_remote_temp_branch(ctx: IntegrationContext) -> None:
    if not ctx.temp_branch:
        return
    try:
        if ctx.forge.branch_exists(ctx.temp_branch):
            ctx.forge.delete_branch(ctx.temp_branch)
    except Exception as error:  # noqa: BLE001 - boundary: report temp-branch deletion failure and keep the cleanup pending
        print(
            f"Warning: Failed to delete remote branch '{ctx.temp_branch}': {error} "
            "(safe to ignore or delete the stale remote branch manually)",
            file=sys.stderr,
        )


class RemoteCiGateStep(IntegrationComponent):
    """Evaluate required GitHub Actions checks on the integration PR (#2221)."""

    def execute(self, ctx: IntegrationContext) -> IntegrationReport:
        if not ctx.config.apply or ctx.config.ci_evidence_source != "remote":
            return {"status": IntegrationStatus.SUCCESS}
        if ctx.failed_tasks or not ctx.merged_tasks:
            return {"status": ctx.status}
        if ctx.semantic_review_state is not None:
            return {"status": IntegrationStatus.SUCCESS}

        required = normalize_required_checks(ctx.config.required_ci_checks)
        if not required:
            return self._fail_closed(
                ctx,
                "ci_evidence_source='remote' requires non-empty required_ci_checks (fail-closed)",
            )
        if self._can_short_circuit_ff(ctx, required):
            return {"status": IntegrationStatus.SUCCESS}
        if ctx.integration_pr_number is None:
            return self._fail_closed(
                ctx,
                "Integration PR is missing; cannot verify remote CI checks",
            )
        return self._evaluate_pr_checks(ctx, required)

    def _can_short_circuit_ff(
        self, ctx: IntegrationContext, required: tuple[str, ...]
    ) -> bool:
        if (
            ctx.reuse_existing_temp_branch
            or len(ctx.merged_tasks) != 1
            or not ctx.attempt_base_sha
        ):
            return False
        subtask_id = ctx.merged_tasks[0]
        proof = next(
            (
                item
                for item in ctx.merged_task_proofs.values()
                if item.subtask_id == subtask_id
            ),
            None,
        )
        if proof is None or not proof.source_sha:
            return False
        if not check_fast_forward_identity(
            ctx.repository_root, ctx.attempt_base_sha, proof.source_sha
        ):
            return False
        src_tree = run_git(
            ["rev-parse", f"{proof.source_sha}^{{tree}}"],
            cwd=ctx.repository_root,
            check=False,
        ).stdout.strip()
        head_tree = run_git(
            ["rev-parse", "HEAD^{tree}"],
            cwd=ctx.repository_root,
            check=False,
        ).stdout.strip()
        if not src_tree or src_tree != head_tree:
            return False
        try:
            checks = ctx.forge.list_commit_checks(proof.source_sha)
        except Exception:  # noqa: BLE001 - boundary: fall back to PR check evaluation on source check lookup error
            return False
        return evaluate_required_checks(required, checks).status is CheckStatus.PASSED

    def _evaluate_pr_checks(
        self, ctx: IntegrationContext, required: tuple[str, ...]
    ) -> IntegrationReport:
        assert ctx.integration_pr_number is not None
        pr_head_sha = ""
        pr_created_at = ""
        try:
            pr = ctx.forge.get_pull_request(ctx.integration_pr_number)
            if not pr.head_sha:
                return self._fail_closed(
                    ctx,
                    f"Integration PR #{ctx.integration_pr_number} has no head_sha",
                )
            pr_head_sha = pr.head_sha
            pr_created_at = pr.created_at
            checks = ctx.forge.list_commit_checks(pr.head_sha)
        except Exception as error:  # noqa: BLE001 - boundary: fail closed on PR/check query error
            if not ctx.remote_ci_pending_recorded:
                fallback_sha = (
                    pr_head_sha
                    or run_git(
                        ["rev-parse", "HEAD"],
                        cwd=ctx.repository_root,
                        check=False,
                    ).stdout.strip()
                )
                if fallback_sha:
                    try:
                        now = datetime.now(UTC)
                        started_at = self._resolve_started_at(
                            ctx.remote_ci_started_at, pr_created_at, now
                        )
                        self._record_pending_state(ctx, fallback_sha, started_at)
                    except Exception:  # noqa: BLE001 - boundary: best-effort state persistence before returning query error
                        pass
            return {
                "status": IntegrationStatus.FAILURE,
                "error": f"Failed to query remote CI checks for PR #{ctx.integration_pr_number}: {error}",
            }

        evaluation = evaluate_required_checks(required, checks)
        if evaluation.status is CheckStatus.PASSED:
            return self._handle_passed(ctx, pr.head_sha)
        if evaluation.status is CheckStatus.FAILED:
            return self._fail_closed(ctx, self._format_failed_reason(evaluation))
        return self._handle_pending_or_missing(
            ctx, pr.head_sha, pr.created_at, evaluation
        )

    @staticmethod
    def _handle_passed(ctx: IntegrationContext, head_sha: str) -> IntegrationReport:
        if ctx.attempt_identity is not None:
            local_head = run_git(
                ["rev-parse", "HEAD"], cwd=ctx.repository_root, check=False
            ).stdout.strip()
            if ctx.reuse_existing_temp_branch or local_head != head_sha:
                verified = checkout_verified_attempt_head(
                    ctx.repository_root,
                    ctx.temp_branch,
                    head_sha,
                    ctx.attempt_base_sha,
                    ctx.attempt_identity.child_sources,
                )
                if not verified:
                    return {
                        "status": IntegrationStatus.REVIEW_GATE_BLOCKED,
                        "error": "failed to verify remote CI checked-out PR head",
                    }
        return {"status": IntegrationStatus.SUCCESS}

    def _handle_pending_or_missing(
        self,
        ctx: IntegrationContext,
        head_sha: str,
        pr_created_at: str,
        evaluation: RemoteChecksEvaluation,
    ) -> IntegrationReport:
        now = datetime.now(UTC)
        started_at = self._resolve_started_at(
            ctx.remote_ci_started_at, pr_created_at, now
        )
        timeout = ctx.config.execution_policy.integration_remote_ci_timeout_seconds
        elapsed = (now - started_at).total_seconds()
        if elapsed >= timeout:
            return self._fail_closed(
                ctx, self._format_timeout_reason(evaluation, timeout)
            )
        self._record_pending_state(ctx, head_sha, started_at)
        return {
            "status": IntegrationStatus.REMOTE_CI_PENDING,
            "integration_pr_number": ctx.integration_pr_number,
        }

    @staticmethod
    def _record_pending_state(
        ctx: IntegrationContext, head_sha: str, started_at: datetime
    ) -> None:
        if (
            ctx.remote_ci_pending_recorded
            or ctx.attempt_identity is None
            or ctx.integration_pr_number is None
        ):
            return
        started_iso = started_at.isoformat()
        state = RemoteCiAttemptStateV1(
            attempt_id=ctx.attempt_identity.attempt_id,
            parent_issue_number=ctx.attempt_identity.parent_issue_number,
            pr_number=ctx.integration_pr_number,
            base_sha=ctx.attempt_identity.base_sha,
            head_sha=head_sha,
            child_sources=ctx.attempt_identity.child_sources,
            started_at=started_iso,
        )
        ctx.forge.add_comment(
            ctx.integration_pr_number, format_remote_ci_state_marker(state)
        )
        ctx.remote_ci_started_at = started_iso
        ctx.remote_ci_pending_recorded = True

    @staticmethod
    def _resolve_started_at(
        recorded: str | None, pr_created_at: str, fallback: datetime
    ) -> datetime:
        for raw in (recorded, pr_created_at):
            if not raw:
                continue
            try:
                parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                return (
                    parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
                )
            except ValueError:
                continue
        return fallback

    @staticmethod
    def _format_failed_reason(evaluation: RemoteChecksEvaluation) -> str:
        parts = [
            f"{item.name} ({item.reason})" + (f" {item.url}" if item.url else "")
            for item in evaluation.failed
        ]
        return "Required remote CI check(s) failed: " + ", ".join(parts)

    @staticmethod
    def _format_timeout_reason(
        evaluation: RemoteChecksEvaluation, timeout_seconds: int
    ) -> str:
        pending = [
            f"{item.name} ({item.reason})" + (f" {item.url}" if item.url else "")
            for item in evaluation.pending
        ]
        missing = [f"{name} (missing)" for name in evaluation.missing]
        return f"Remote CI checks timed out after {timeout_seconds}s: " + ", ".join(
            [*pending, *missing]
        )

    @staticmethod
    def _fail_closed(ctx: IntegrationContext, reason: str) -> IntegrationReport:
        task_by_subtask = {
            task.subtask_id: task for task in ctx.active_done_tasks if task.subtask_id
        }
        for subtask_id in list(ctx.merged_tasks):
            ctx.failed_tasks.append(subtask_id)
            ctx.failed_reasons[subtask_id] = reason
            task = task_by_subtask.get(subtask_id)
            if task is not None:
                handle_merge_failure(task, reason, ctx.config.apply, forge=ctx.forge)
        if ctx.integration_pr_number is not None:
            try:
                ctx.forge.close_pull_request(ctx.integration_pr_number)
            except Exception as error:  # noqa: BLE001 - boundary: best-effort PR close on fail-closed remote CI
                print(
                    f"Warning: Failed to close integration PR #{ctx.integration_pr_number}: {error}",
                    file=sys.stderr,
                )
        _delete_remote_temp_branch(ctx)
        return {
            "status": IntegrationStatus.FAILURE,
            "error": reason,
            "failed": ctx.failed_tasks,
            "failed_reasons": ctx.failed_reasons,
        }


__all__ = ["RemoteCiGateStep", "_delete_remote_temp_branch"]


def ci_requirement_matches_candidate(
    *,
    checked_head_sha: str,
    checked_base_sha: str,
    expected_head_sha: str,
    expected_base_sha: str,
) -> bool:
    """Return True only when remote CI ran on the exact candidate base and HEAD."""
    return (
        bool(checked_head_sha)
        and bool(checked_base_sha)
        and checked_head_sha == expected_head_sha
        and checked_base_sha == expected_base_sha
    )


def classify_remote_ci_outcome(
    status: CheckStatus | None,
    *,
    lookup_error: bool = False,
) -> str:
    """Map remote CI check status to C5a verification status strings.

    Lookup/infra failures return ``unavailable`` and must never be treated as
    task reimplementation failures.
    """
    if lookup_error or status is None:
        return "unavailable"
    if status is CheckStatus.PASSED:
        return "passed"
    if status is CheckStatus.FAILED:
        return "failed"
    return "pending"
