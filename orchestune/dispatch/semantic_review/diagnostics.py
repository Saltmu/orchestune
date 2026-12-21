"""Operator diagnostics of a Layer-2 semantic review attempt (#1436).

One description serves the read-only ``orchestune review status`` output and the
escalation notice, so a stopped attempt can be understood from the notice alone.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Literal, cast

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.reviewer import (
    ReviewerBot,
    resolve_reviewer_bot,
    reviewer_for_installed_vendors,
)
from orchestune.dispatch.semantic_review.ack import AckAssessment, assess_review_ack
from orchestune.review.semantic_gate import SemanticReviewStateV1
from orchestune.review.semantic_records import (
    IN_FLIGHT_OPERATION_STATUSES,
    SemanticOperationKind,
    SemanticOperationStatus,
    semantic_fix_output_branch,
)

_ACK_REASON = "review_not_acknowledged"
_INVALIDATION_UNCONFIRMED_REASON = "invalidation_unconfirmed"
_FIX_RESULT_MARKER_NAME = "orchestune:semantic-fix-result:v1"
_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_UNSETTLED_OPERATION_STATUSES = frozenset(
    status.value
    for status in IN_FLIGHT_OPERATION_STATUSES | {SemanticOperationStatus.INDETERMINATE}
)


@dataclass(frozen=True)
class ReviewerResolution:
    reviewer: str | None
    #: How the reviewer was chosen, for the operator.
    origin: str


def describe_reviewer(
    provider: str,
    target_name: str,
    overrides: Mapping[str, ReviewerBot] | None = None,
    installed: frozenset[str] | None = None,
) -> ReviewerResolution:
    """The reviewer Layer-2 asks and why (explicit setting or auto + target)."""
    if provider in {"claude", "codex"}:
        return ReviewerResolution(
            provider, f'explicit `semantic_review_provider = "{provider}"`'
        )
    if provider != "auto":
        return ReviewerResolution(None, f"unsupported provider `{provider}`")
    reviewer = reviewer_for_installed_vendors(
        cast(Literal["auto"], provider), target_name, overrides, installed
    )
    if reviewer is None:
        return ReviewerResolution(
            None, f"`auto` cannot be resolved for dispatch target `{target_name}`"
        )
    if overrides and target_name in overrides:
        return ReviewerResolution(
            reviewer,
            f"`auto` with `reviewer_by_target` entry for dispatch target "
            f"`{target_name}`",
        )
    if reviewer != resolve_reviewer_bot("auto", target_name, overrides):
        return ReviewerResolution(
            reviewer, f"`auto`: only `{reviewer}` review CLI is on PATH"
        )
    return ReviewerResolution(
        reviewer,
        f"`auto` with dispatch target `{target_name}` (cross-vendor default)",
    )


@dataclass(frozen=True)
class ReviewDiagnostics:
    parent_issue_number: int
    pr_number: int
    attempt_id: str
    head_sha: str
    phase: str
    round: int
    reviewer: str | None
    reviewer_origin: str
    trigger_comment_id: str | None
    requested_at: str | None
    requests_on_record: int
    acknowledged: bool
    elapsed_seconds: int | None
    ack_timeout_seconds: int
    review_timeout_seconds: int
    auto_retry: bool
    ack_action: str
    escalation_reason: str | None
    escalated_from: str | None
    fix_timeout_mode: str = "wall_clock"
    fix_timeout_seconds: int = 1800
    operation_id: str | None = None
    operation_status: str | None = None
    operation_kind: str | None = None
    fix_input_sha: str | None = None
    fix_output_branch: str | None = None
    recovery_guidance: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def resume_commands(self) -> tuple[str, ...]:
        if self.escalation_reason == _INVALIDATION_UNCONFIRMED_REASON:
            return ()
        pr = self.pr_number
        return (
            f'orchestune review retry --pr {pr} --reason "<why>" --apply',
            f'orchestune review override --pr {pr} --reason "<why>" --apply',
        )

    def lines(self) -> list[str]:
        """The facts, one ``key: value`` per line."""
        ack = "yes" if self.acknowledged else "no"
        elapsed = "n/a" if self.elapsed_seconds is None else f"{self.elapsed_seconds}s"
        return [
            f"parent issue: #{self.parent_issue_number}",
            f"pull request: #{self.pr_number}",
            f"attempt: {self.attempt_id}",
            f"head: {self.head_sha}",
            f"phase: {self.phase} (round {self.round})",
            f"reviewer: {self.reviewer or 'unresolved'} - {self.reviewer_origin}",
            f"request comment: {self.trigger_comment_id or 'none'}"
            f" (at {self.requested_at or 'n/a'}, {self.requests_on_record} on record)",
            f"reviewer activity: {ack}; elapsed {elapsed}"
            f" (ack deadline {self.ack_timeout_seconds}s,"
            f" review timeout {self.review_timeout_seconds}s,"
            f" auto retry {'on' if self.auto_retry else 'off'})",
            f"fix timeout: {self.fix_timeout_mode} ({self.fix_timeout_seconds}s)",
            f"stop reason: {self.escalation_reason or 'none'}"
            + (f" (from {self.escalated_from})" if self.escalated_from else ""),
        ]

    def guidance(self) -> str:
        """What to check and how to resume, for the stop reason at hand."""
        lines = self.lines()
        if self.escalation_reason == _ACK_REASON and self.reviewer:
            lines += [
                f"The reviewer `{self.reviewer}` showed no activity after the request."
                " Check that its trigger path (workflow or App) exists on the default"
                " branch: `issue_comment` workflows run from the default branch,"
                " not the PR base.",
                "To ask another reviewer, set `semantic_review_provider` in"
                " orchestune.toml, then resume.",
            ]
        elif self.recovery_guidance:
            lines += list(self.recovery_guidance)
        lines += [f"Resume: `{cmd}`" for cmd in self.resume_commands]
        return "\n".join(f"- {line}" for line in lines)


def _fix_output_branch(operation_id: str | None) -> str | None:
    if not isinstance(operation_id, str) or not operation_id:
        return None
    try:
        return semantic_fix_output_branch(operation_id)
    except ValueError:
        return None


def _has_concrete_fix_details(
    *,
    operation_kind: str | None,
    operation_id: str | None,
    operation_status: str | None,
    fix_input_sha: str | None,
    fix_output_branch: str | None,
) -> bool:
    return (
        operation_kind == SemanticOperationKind.FIX.value
        and bool(operation_id)
        and operation_status in _UNSETTLED_OPERATION_STATUSES
        and isinstance(fix_input_sha, str)
        and bool(_SHA_RE.fullmatch(fix_input_sha))
        and fix_output_branch is not None
    )


def _invalidation_recovery_guidance(
    state: SemanticReviewStateV1, *, pr_number: int, fix_output_branch: str | None
) -> tuple[str, ...]:
    if (
        state.phase.value != "escalated"
        or state.escalation_reason != _INVALIDATION_UNCONFIRMED_REASON
    ):
        return ()
    op_kind = state.operation_kind.value if state.operation_kind is not None else None
    op_status = (
        state.operation_status.value if state.operation_status is not None else None
    )
    common = (
        "Previous semantic fix operation could not be confirmed settled, so attempt"
        " invalidation is held. retry/override alone cannot clear this hold.",
        "1. Confirm the previous fix process and any child writers have exited."
        " Do not report a result if termination cannot be confirmed.",
    )
    if not _has_concrete_fix_details(
        operation_kind=op_kind,
        operation_id=state.operation_id,
        operation_status=op_status,
        fix_input_sha=state.fix_input_sha,
        fix_output_branch=fix_output_branch,
    ):
        return (
            *common,
            "2. Inspect the persisted semantic review state, worktree, logs, PR"
            " comments, and remote branches before reporting any result (operation"
            " details are incomplete, so no push branch or input SHA is assumed).",
            f"3. Once confirmed, post the actual trusted `{_FIX_RESULT_MARKER_NAME}`"
            " marker if applicable, then re-run the dispatcher.",
        )
    return (
        *common,
        "2. Inspect the worktree, execution logs, existing result comments, and"
        " remote output branch (do not assume the result marker is missing).",
        f"3. If a fix commit exists, push a commit descended from {state.fix_input_sha}"
        f" to `{fix_output_branch}` (do not push directly to the integration PR head).",
        f"4. From a trusted author on PR #{pr_number}, post the"
        f" `{_FIX_RESULT_MARKER_NAME}` marker for the actual outcome: `failed`"
        " (`output_sha: null`) if confirmed failed, or `completed` (verified output"
        " commit SHA, or `null` if no changes were needed) with fields"
        f' `attempt_id="{state.attempt_id}"`, `operation_id="{state.operation_id}"`,'
        f' `input_sha="{state.fix_input_sha}"`, `output_sha`, `judgment_comment_id`'
        " (or `null`), and `status` (`completed` or `failed`).",
        "5. Re-run the dispatcher and confirm the old attempt invalidation result.",
    )


def _operation_diagnostics(
    state: SemanticReviewStateV1, *, pr_number: int
) -> dict[str, Any]:
    op_kind = state.operation_kind.value if state.operation_kind is not None else None
    op_status = (
        state.operation_status.value if state.operation_status is not None else None
    )
    out_branch = (
        _fix_output_branch(state.operation_id)
        if op_kind == SemanticOperationKind.FIX.value
        else None
    )
    return {
        "operation_id": state.operation_id,
        "operation_status": op_status,
        "operation_kind": op_kind,
        "fix_input_sha": state.fix_input_sha,
        "fix_output_branch": out_branch,
        "recovery_guidance": _invalidation_recovery_guidance(
            state, pr_number=pr_number, fix_output_branch=out_branch
        ),
    }


def _fix_timeout_summary(config: DispatcherConfig, target_str: str) -> tuple[str, int]:
    fix_provider = (
        target_str
        if config.semantic_fix_provider == "auto"
        else config.semantic_fix_provider
    )
    if fix_provider in {"claude-cli", "codex-cli", "agy-cli", "grok-cli", "local"}:
        return "idle", config.semantic_fix_idle_timeout_seconds
    return "wall_clock", config.semantic_fix_timeout_seconds


def _assess_diagnostics_ack(
    config: DispatcherConfig,
    requests: Sequence[tuple[str, datetime]],
    acknowledged: bool,
    now: datetime,
) -> AckAssessment:
    return assess_review_ack(
        trigger_times=[at for _, at in requests],
        now=now,
        acknowledged=acknowledged,
        ack_seconds=config.semantic_review_ack_deadline_seconds,
        auto_retry=config.semantic_review_auto_retry,
        backoff_seconds=config.semantic_review_retry_backoff_seconds,
    )


def build_review_diagnostics(
    config: DispatcherConfig,
    state: SemanticReviewStateV1,
    *,
    pr_number: int,
    requests: Sequence[tuple[str, datetime]],
    acknowledged: bool,
    now: datetime,
) -> tuple[ReviewDiagnostics, AckAssessment]:
    """Diagnostics of ``state`` plus the ack assessment they were derived with."""
    target = getattr(config.dispatch_target, "target_name", None)
    target_str = target if isinstance(target, str) else "local"
    res = describe_reviewer(
        config.semantic_review_provider,
        target_str,
        config.reviewer_by_target,
        config.installed_review_vendors,
    )
    ack = _assess_diagnostics_ack(config, requests, acknowledged, now)
    last = requests[-1] if requests else None
    fix_mode, fix_seconds = _fix_timeout_summary(config, target_str)
    esc = state.escalated_from.value if state.escalated_from else None
    return (
        ReviewDiagnostics(
            parent_issue_number=state.parent_issue_number,
            pr_number=pr_number,
            attempt_id=state.attempt_id,
            head_sha=state.head_sha,
            phase=state.phase.value,
            round=state.round,
            reviewer=res.reviewer,
            reviewer_origin=res.origin,
            trigger_comment_id=str(last[0]) if last else None,
            requested_at=last[1].isoformat() if last else None,
            requests_on_record=len(requests),
            acknowledged=acknowledged,
            elapsed_seconds=ack.elapsed_seconds if last else None,
            ack_timeout_seconds=config.semantic_review_ack_deadline_seconds,
            review_timeout_seconds=config.semantic_review_timeout_seconds,
            auto_retry=config.semantic_review_auto_retry,
            ack_action=ack.action.value,
            escalation_reason=state.escalation_reason,
            escalated_from=esc,
            fix_timeout_mode=fix_mode,
            fix_timeout_seconds=fix_seconds,
            **_operation_diagnostics(state, pr_number=pr_number),
        ),
        ack,
    )
