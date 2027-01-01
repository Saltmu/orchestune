"""Layer-2 integration-PR review/fix loop advanced from the Dispatcher post-cycle (#1362).

The pure round state machine lives in :mod:`orchestune.review.semantic_gate`;
the #1361 adapters trigger reviews, launch the judgment/fix job and escalate;
the #1370 claim makes one worker the only writer of a parent's attempts. This
runner observes each pending attempt, evaluates one transition and performs its
side effects under the claim. It never moves the parent branch: it stops at a
saved ``PASSED`` / ``SKIPPED_BY_HUMAN`` that the Integrator finalizes in the
same post-cycle.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from orchestune.branch_naming import (
    CLOUD_ROUTINE_TASK_BRANCH_PREFIX,
    build_task_branch_name,
)
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.semantic_review.ack import AckAction, AckAssessment
from orchestune.dispatch.semantic_review.adapters import (
    SemanticFixProgressContext,
    SemanticOperationResult,
    SemanticReviewPreflightResult,
    is_operation_stop_confirmed,
)
from orchestune.dispatch.semantic_review.ci import (
    RemoteHeadFn,
    remote_branch_sha,
    verify_semantic_ci,
)
from orchestune.dispatch.semantic_review.cleanup import run_attempt_cleanup
from orchestune.dispatch.semantic_review.diagnostics import (
    ReviewDiagnostics,
    build_review_diagnostics,
    describe_reviewer,
)
from orchestune.dispatch.semantic_review.effects import (
    SemanticReviewEffects,
    SemanticReviewOperations,
)
from orchestune.dispatch.semantic_review.evidence import (
    SemanticReviewEvidence as SemanticReviewEvidence,
)
from orchestune.dispatch.semantic_review.evidence import (
    _Attempt,
    _Review,
    _Stop,
)
from orchestune.dispatch.semantic_review.lease import (
    CLAIM_TTL_SECONDS,
    SemanticClaimClient,
    SemanticReviewLease,
)
from orchestune.dispatch.semantic_review.postcycle_support import (
    default_worker_id,
    resume_intermediate_wait,
    semantic_ci_verifier,
)
from orchestune.dispatch.semantic_review.read_context import SemanticReadContext
from orchestune.dispatch.semantic_review.triggers import (
    parse_iso,
    round_triggers,
)
from orchestune.forge import (
    Forge,
    ForgeAuthError,
    ForgeGraphQLUnavailableError,
    RelationshipUnavailableError,
)
from orchestune.infra.git_cli import run_git
from orchestune.integrator.attempt import (
    OpenAttempt,
    find_open_attempts,
)
from orchestune.integrator.attempt_cleanup import RemoteRefPorts
from orchestune.integrator.read_gate import make_default_read_context_builder
from orchestune.integrator.semantic_claim import (
    DETAIL_FIX_NOT_DESCENDANT,
    PushStatus,
)
from orchestune.labels import StatusLabel
from orchestune.review.acquisition import collect_review_state, has_reviewer_activity
from orchestune.review.markers import derive_review_target
from orchestune.review.rounds import (
    precise_created_at,
    trigger_comment_ids,
)
from orchestune.review.semantic_gate import (
    ACTIVE_PENDING_PHASES,
    IN_FLIGHT_OPERATION_STATUSES,
    REASON_CI_PENDING,
    REASON_CI_VERIFICATION_TIMEOUT,
    REASON_SKIPPED_BY_HUMAN_TIMEOUT,
    IntegrationAttemptIdentity,
    SemanticCiObservation,
    SemanticOperationObservation,
    SemanticOperationStatus,
    SemanticReviewMode,
    SemanticReviewPhase,
    SemanticReviewStateV1,
    SemanticTransitionDecision,
    SemanticTransitionObservation,
    evaluate_semantic_review_transition,
    needs_ci_after_skip,
    semantic_fix_output_branch,
)

_P = SemanticReviewPhase
_POLL_REUSE_PHASES = frozenset({_P.REVIEW_PENDING, _P.FIX_IN_PROGRESS, _P.ESCALATED})
_LOCAL_PROGRESS_FIX_PROVIDERS = frozenset(
    {"claude-cli", "codex-cli", "agy-cli", "grok-cli", "local"}
)


def _is_explicit_fix_retry(state: SemanticReviewStateV1, retry_request: Any) -> bool:
    return (
        state.phase == _P.ESCALATED
        and state.escalated_from == _P.FIX_IN_PROGRESS
        and state.operation_id is not None
        and retry_request is not None
        and retry_request.attempt_id == state.attempt_id
        and retry_request.head_sha == state.head_sha
        and retry_request.request_id != state.last_retry_request_id
        and retry_request.kind == "retry"
        and not retry_request.reset_limits
    )


def _poll_progress_context(
    config: DispatcherConfig,
    root: Path,
    state: SemanticReviewStateV1 | None = None,
) -> SemanticFixProgressContext | None:
    target = getattr(config.dispatch_target, "target_name", None)
    target_str = target if isinstance(target, str) else "local"
    fix_provider = (
        target_str
        if config.semantic_fix_provider == "auto"
        else config.semantic_fix_provider
    )
    if fix_provider not in _LOCAL_PROGRESS_FIX_PROVIDERS:
        return None
    return SemanticFixProgressContext(
        worktree_root=(root / config.worktree_root).resolve(),
        log_dir=config.log_dir,
        provider_handle=state.provider_handle if state else None,
        input_sha=(state.fix_input_sha or state.head_sha) if state else None,
        parent_issue_number=state.parent_issue_number if state else None,
    )


def _should_observe_ci(
    state: SemanticReviewStateV1,
    decision: SemanticTransitionDecision,
    *,
    ci_observed: bool,
    remote: bool,
) -> bool:
    """このサイクルでCIを観測するか（副作用なし、#2436/#2434）。

    通常の ci_pending に加え、remote で未観測のままフェーズ期限切れに
    なった最初の判定だけを暫定扱いにして1回照会する。観測後の再判定が
    確定判断になる。local の期限後新規起動はしない。対象は
    CI_VERIFICATION と未検証の SKIPPED_BY_HUMAN。
    """
    if state.phase == _P.CI_VERIFICATION:
        timeout_reason = REASON_CI_VERIFICATION_TIMEOUT
    elif needs_ci_after_skip(state):
        timeout_reason = REASON_SKIPPED_BY_HUMAN_TIMEOUT
    else:
        return False
    if decision.reason == REASON_CI_PENDING:
        return True
    return remote and not ci_observed and decision.reason == timeout_reason


def _can_reuse_restored_read_report(
    state: SemanticReviewStateV1,
    identity: IntegrationAttemptIdentity,
    observed_head_sha: str,
) -> bool:
    return (
        state.phase in _POLL_REUSE_PHASES
        and bool(state.read_report_digest)
        and observed_head_sha == state.head_sha
        and identity.base_sha == state.base_sha
        and identity.child_sources == state.child_sources
    )


def _batch_remote_branch_shas(
    repository_root: Path, branches: Sequence[str]
) -> dict[str, str]:
    unique_branches = list(dict.fromkeys(branches))
    if not unique_branches:
        return {}
    ref_specs = [f"refs/heads/{branch}" for branch in unique_branches]
    result = run_git(
        ["ls-remote", "origin", *ref_specs], cwd=repository_root, check=False
    )
    if result.returncode != 0:
        raise RuntimeError(f"failed to batch-read remote refs: {result.stderr}")
    shas: dict[str, str] = {}
    for line in result.stdout.splitlines():
        sha, _, ref = line.strip().partition("\t")
        if sha and ref.startswith("refs/heads/"):
            shas[ref.removeprefix("refs/heads/")] = sha.lower()
    return shas


def _child_labels_by_issue(
    forge: Forge,
    cache: dict[int, dict[int, tuple[str, ...]]],
    parent_issue_number: int,
    child_numbers: Sequence[int],
) -> dict[int, tuple[str, ...]]:
    cached = cache.get(parent_issue_number)
    if cached is None:
        try:
            issues = forge.list_sub_issues(parent_issue_number)
            cached = {issue.number: tuple(issue.labels) for issue in issues}
        except ForgeAuthError:
            raise
        except (
            RelationshipUnavailableError,
            ForgeGraphQLUnavailableError,
            AttributeError,
            NotImplementedError,
        ):
            cached = {}
        cache[parent_issue_number] = cached
    for num in child_numbers:
        if num not in cached:
            cached[num] = tuple(forge.get_issue_labels(num))
    return cached


def _resolve_done_child_branches(
    child_sources: Sequence[Any],
    labels_by_issue: dict[int, tuple[str, ...]],
) -> list[tuple[Any, str, str | None]]:
    done_candidates: list[tuple[Any, str, str | None]] = []
    for child in child_sources:
        if StatusLabel.DONE.value not in labels_by_issue[child.issue_number]:
            continue
        branch = build_task_branch_name(child.issue_number, child.subtask_id)
        # #2065: legacy cloud-routine prefix fallback if canonical is missing.
        legacy = build_task_branch_name(
            child.issue_number,
            child.subtask_id,
            prefix=CLOUD_ROUTINE_TASK_BRANCH_PREFIX,
        )
        done_candidates.append((child, branch, legacy if legacy != branch else None))
    return done_candidates


def _resolve_remote_shas(
    repository_root: Path,
    parent_branch: str,
    done_candidates: Sequence[tuple[Any, str, str | None]],
    custom_remote_head: RemoteHeadFn | None,
) -> tuple[str | None, list[Any]]:
    if custom_remote_head is not None:
        base = custom_remote_head(parent_branch)
        children = []
        for child, branch, legacy_branch in done_candidates:
            sha: str | None = custom_remote_head(branch)
            if sha is None and legacy_branch is not None:
                sha = custom_remote_head(legacy_branch)
            children.append(replace(child, source_sha=sha) if sha else child)
        return base, children
    all_branches = [parent_branch]
    for _, branch, legacy_branch in done_candidates:
        all_branches.append(branch)
        if legacy_branch is not None:
            all_branches.append(legacy_branch)
    shas = _batch_remote_branch_shas(repository_root, all_branches)
    base = shas.get(parent_branch)
    children = [
        replace(child, source_sha=resolved) if resolved else child
        for child, branch, legacy_branch in done_candidates
        for resolved in [
            shas.get(branch) or (shas.get(legacy_branch) if legacy_branch else None)
        ]
    ]
    return base, children


_TARGET_PHASES = ACTIVE_PENDING_PHASES | {_P.ESCALATED}
_REVIEW_PHASES = frozenset({_P.REVIEW_PENDING, _P.FIX_IN_PROGRESS, _P.CI_VERIFICATION})
_UNSETTLED_OPERATIONS = IN_FLIGHT_OPERATION_STATUSES | {
    SemanticOperationStatus.INDETERMINATE
}
#: A reviewer that showed no activity after its request (#1436).
_ACK_REASON = "review_not_acknowledged"
_SEMANTIC_MARKERS = (
    "orchestune:semantic-review-",
    "orchestune:semantic-fix-result",
    "```orchestune-review-judgments",
)
#: Report statuses of a cycle that went as designed (another worker holding
#: the claim is progress, not a failure).
SUCCESS_STATUSES = frozenset(
    {
        "no_pending_attempt",
        "not_pending",
        "held",
        "planned",
        "advanced",
        "claimed_by_other",
    }
)
#: Indeterminate outcomes a later cycle or a human settles; any other status
#: (`error`, a failed promotion, ...) is a definite failure to retry.
WARNING_STATUSES = frozenset(
    {
        "state_unreadable",
        "state_changed",
        "inputs_unknown",
        "claim_unknown",
        "claim_lost",
        "trigger_indeterminate",
        "ci_discarded",
    }
)

VerifyCiFn = Callable[[str, str], SemanticCiObservation | None]


@dataclass(frozen=True)
class SemanticReviewCycleReport:
    status: str
    attempt_id: str | None = None
    pr_number: int | None = None
    previous_phase: str | None = None
    next_phase: str | None = None
    round: int = 0
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SemanticReviewPorts:
    """Layer-2 semantic review runner port dependencies (#1666)."""

    forge: Forge
    verify_ci_fn: VerifyCiFn
    operations: SemanticReviewOperations | None = None
    claims: SemanticClaimClient | None = None
    remote_head_fn: RemoteHeadFn | None = None
    clock: Callable[[], datetime] | None = None


_PORT_FIELDS = frozenset(
    (
        "forge",
        "verify_ci_fn",
        "operations",
        "claims",
        "remote_head_fn",
        "clock",
    )
)


def _resolve_semantic_review_ports(
    ports: SemanticReviewPorts | None, kwargs: dict[str, Any]
) -> SemanticReviewPorts:
    overrides = {k: kwargs.pop(k) for k in _PORT_FIELDS if k in kwargs}
    if kwargs:
        unexpected = ", ".join(sorted(kwargs))
        raise TypeError(
            f"SemanticReviewCycleRunner.__init__() got unexpected keyword argument(s): {unexpected}"
        )
    if ports is None:
        return SemanticReviewPorts(**overrides)
    return replace(ports, **overrides) if overrides else ports


def _is_target(attempt: OpenAttempt) -> bool:
    if attempt.state_error is not None:
        return True
    return attempt.state is not None and (
        attempt.state.phase in _TARGET_PHASES or needs_ci_after_skip(attempt.state)
    )


def _has_semantic_marker(body: object) -> bool:
    return isinstance(body, str) and any(m in body for m in _SEMANTIC_MARKERS)


def _cleanup_invalidated_fix_artifacts(
    effects: SemanticReviewEffects,
    claims: SemanticClaimClient,
    root: Path,
    last_polls: dict[tuple[str, str], SemanticOperationResult],
    ctx: _Attempt,
    nxt: SemanticReviewStateV1,
    reason: str,
) -> None:
    polled = (
        last_polls.get((nxt.attempt_id, nxt.operation_id))
        if nxt.operation_id is not None
        else None
    )
    if polled is not None and getattr(polled, "confirmed_stopped", False):
        effects.note_invalidation_stop_evidence(ctx, nxt, reason, polled)
    claims.delete_fix_branches(root, nxt.attempt_id)
    if "state" in inspect.signature(effects.cleanup_fix_worktree).parameters:
        effects.cleanup_fix_worktree(nxt.operation_id, nxt.provider_handle, state=nxt)
    else:
        effects.cleanup_fix_worktree(nxt.operation_id, nxt.provider_handle)


def _hold(state: SemanticReviewStateV1, reason: str) -> SemanticTransitionDecision:
    return SemanticTransitionDecision(
        state.phase, state.round, state.fix_retries, reason, state
    )


def _escalated(
    state: SemanticReviewStateV1, reason: str, now: str, **changes: Any
) -> SemanticTransitionDecision:
    """A runner-made escalation (Preflight, invalidation, promotion) in the gate's shape."""
    if state.phase != _P.ESCALATED:
        changes |= {"escalated_from": state.phase, "phase_started_at": now}
    nxt = replace(
        state,
        phase=_P.ESCALATED,
        escalation_reason=reason,
        state_revision=state.state_revision + 1,
        updated_at=now,
        **changes,
    )
    return SemanticTransitionDecision(
        _P.ESCALATED, nxt.round, nxt.fix_retries, reason, nxt, requires_escalation=True
    )


class SemanticReviewCycleRunner:
    """Advance each pending integration attempt by at most one phase per cycle."""

    def __init__(
        self,
        config: DispatcherConfig,
        *,
        ports: SemanticReviewPorts | None = None,
        repository_root: Path,
        now: datetime,
        worker_id: str,
        **kwargs: Any,
    ) -> None:
        """``now`` fixes what this cycle observes and decides; claims are
        acquired, renewed and released at the ``clock`` time of each write,
        so a long CI run cannot leave a lease that expired before it began."""
        if now.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        rp = _resolve_semantic_review_ports(ports, kwargs)
        self._config, self._forge, self._root = config, rp.forge, repository_root
        self._evidence = SemanticReviewEvidence(rp.forge)
        self._now, self._worker = now.astimezone(UTC), worker_id
        self._clock = rp.clock or (lambda: datetime.now(UTC))
        self._verify_ci = rp.verify_ci_fn
        self._ops = rp.operations or SemanticReviewOperations()
        self._claims = rp.claims or SemanticClaimClient()
        self._custom_remote_head_fn = rp.remote_head_fn
        self._remote_head = rp.remote_head_fn or (
            lambda name: remote_branch_sha(repository_root, name)
        )
        self._sub_issue_labels_cache: dict[int, dict[int, tuple[str, ...]]] = {}
        self.last_open_attempts: tuple[OpenAttempt, ...] | None = None
        self._mode = SemanticReviewMode(config.semantic_review_mode)
        builder = self._ops.read_context_builder
        if builder is None and config.stale_read_gate != "off":
            builder = make_default_read_context_builder(self._forge, self._root)
        self._read_context = SemanticReadContext(
            self._forge, config.stale_read_gate, builder
        )
        self._lease = SemanticReviewLease(
            forge=self._forge,
            repository_root=self._root,
            claims=self._claims,
            worker_id=self._worker,
            clock=self._clock,
        )
        self._effects = SemanticReviewEffects(
            forge=self._forge,
            repository_root=self._root,
            config=self._config,
            operations=self._ops,
            evidence=self._evidence,
            lease=self._lease,
            reviewer=self._reviewer,
            stamp=lambda: self._stamp,
        )

    @property
    def _stamp(self) -> str:
        return self._now.isoformat().replace("+00:00", "Z")

    def run(self) -> list[SemanticReviewCycleReport]:
        all_open = tuple(
            find_open_attempts(self._forge, self._config.parent_issue_number)
        )
        self.last_open_attempts = all_open
        attempts = [attempt for attempt in all_open if _is_target(attempt)]
        if not attempts:
            return [SemanticReviewCycleReport("no_pending_attempt")]
        return [self._advance_attempt(attempt) for attempt in attempts]

    def inspect(
        self, pr: OpenAttempt
    ) -> tuple[SemanticReviewStateV1, ReviewDiagnostics]:
        """Read-only state and diagnostics of one attempt (`review status`)."""
        ctx = self._evidence.restore(pr)
        ctx.read_context = self._read_context.restore(ctx.state, ctx.pr.head_sha)
        return ctx.state, self._diagnose(ctx, ctx.state, self._acquire_review(ctx))[0]

    def _diagnose(
        self, ctx: _Attempt, state: SemanticReviewStateV1, review: _Review
    ) -> tuple[ReviewDiagnostics, AckAssessment]:
        return build_review_diagnostics(
            self._config,
            state,
            pr_number=ctx.pr.pr_number,
            requests=review.requests,
            acknowledged=review.acknowledged,
            now=self._now,
        )

    # -- restoration and observation ---------------------------------------

    def _advance_attempt(self, pr: OpenAttempt) -> SemanticReviewCycleReport:
        """One attempt's failure is reported and never stops the others."""
        ctx: _Attempt | None = None
        try:
            ctx = self._evidence.restore(pr)
            if ctx.state.phase not in _TARGET_PHASES and not needs_ci_after_skip(
                ctx.state
            ):
                return self._report(ctx, "not_pending", ctx.state)
            return self._carry_out(ctx, self._decide(ctx))
        except ForgeAuthError:
            raise
        except Exception as error:  # noqa: BLE001 - reported per attempt
            status = error.status if isinstance(error, _Stop) else "error"
            details = (
                error.details if isinstance(error, _Stop) else {"error": str(error)}
            )
            if ctx is None:
                return SemanticReviewCycleReport(
                    status, pr_number=pr.pr_number, details=details
                )
            return self._report(ctx, status, ctx.state, **details)

    def _current_identity(
        self, state: SemanticReviewStateV1
    ) -> IntegrationAttemptIdentity:
        """Identity of the current base and frozen children; dropped ones fall out."""
        try:
            labels_by_issue = _child_labels_by_issue(
                self._forge,
                self._sub_issue_labels_cache,
                state.parent_issue_number,
                [child.issue_number for child in state.child_sources],
            )
            done_candidates = _resolve_done_child_branches(
                state.child_sources, labels_by_issue
            )
            parent_branch = f"parent/issue-{state.parent_issue_number}"
            base, children = _resolve_remote_shas(
                self._root,
                parent_branch,
                done_candidates,
                self._custom_remote_head_fn,
            )
        except Exception as error:  # an unreadable input is never "unchanged"
            raise _Stop("inputs_unknown", error=str(error)) from error
        if base is None:
            raise _Stop("inputs_unknown", error="parent branch is missing")
        return IntegrationAttemptIdentity.create(
            state.parent_issue_number, base, children
        )

    def _observe(self, ctx: _Attempt) -> SemanticTransitionObservation:
        state = ctx.state
        identity = self._current_identity(state)
        ctx.read_context = self._read_context.restore(
            state,
            ctx.pr.head_sha,
            trust_restored=_can_reuse_restored_read_report(
                state, identity, ctx.pr.head_sha
            ),
        )
        retry_request = (
            self._evidence.retry_request(ctx) if state.phase == _P.ESCALATED else None
        )
        explicit_fix_retry = _is_explicit_fix_retry(state, retry_request)
        if (state.phase in _REVIEW_PHASES or explicit_fix_retry) and state.round > 0:
            ctx.review = self._acquire_review(ctx)
        operation = (
            self._poll(ctx) if (self._needs_poll(state) or explicit_fix_retry) else None
        )
        judgments = None
        if state.operation_id and (
            state.phase in (_P.FIX_IN_PROGRESS, _P.CI_VERIFICATION)
            or explicit_fix_retry
        ):
            judgments = self._evidence.judgments(ctx)
        obs = SemanticTransitionObservation(
            identity=identity,
            observed_head_sha=ctx.pr.head_sha,
            now=self._now,
            mode=self._mode,
            limits=self._config.semantic_review_limits,
            override=ctx.override,
            retry_request=retry_request,
            review_complete=ctx.review.complete,
            reviewed_sha=state.head_sha if ctx.review.complete else None,
            review_requested=bool(ctx.review.requests),
            judgments=judgments,
            operation=operation,
        )
        comment = self._evidence.judgment_comment(ctx) if state.operation_id else None
        return ctx.read_context.observation(
            obs, str(comment.get("body") or "") if comment else "", state
        )

    @staticmethod
    def _needs_poll(state: SemanticReviewStateV1) -> bool:
        if state.operation_id is None:
            return False
        return state.phase == _P.FIX_IN_PROGRESS or (
            state.phase == _P.ESCALATED
            and state.operation_status in _UNSETTLED_OPERATIONS
        )

    def _acquire_review(self, ctx: _Attempt) -> _Review:
        """The current round's review of the requested head, by its reviewer only."""
        state, comments = ctx.state, ctx.comments
        triggers = self._evidence.trusted_triggers(ctx)
        requested = round_triggers(triggers, state, fresh=True)
        if ctx.read_context is not None:
            requested = [
                t for t in requested if ctx.read_context.matches_trigger(t.body, state)
            ]
        if not requested:
            return _Review()
        trigger = requested[-1]
        requests = tuple(
            (str(t.id), parse_iso(precise_created_at(comments, t)) or self._now)
            for t in requested
        )
        later = [t for t in triggers if t.created_at > trigger.created_at]
        started = precise_created_at(comments, trigger)
        ended = precise_created_at(comments, later[0]) if later else ""
        excluded: set[int | str] = trigger_comment_ids(comments) | {
            c["id"] for c in comments if _has_semantic_marker(c.get("body"))
        }
        forge = cast(Any, self._forge)  # review listings are GitHubForge-only
        snapshot = {
            "issue_comments": comments,
            "reviews": forge.list_pull_request_reviews(ctx.pr.pr_number),
            "inline_comments": forge.list_pull_request_review_comments(
                ctx.pr.pr_number
            ),
        }
        window: dict[str, Any] = {
            "exclude_issue_comment_ids": excluded,
            "round_started_at": trigger.created_at,
            "round_ended_at": later[0].created_at if later else "",
            "requested_head_sha": state.head_sha,
            "activity_started_at": started,
            "activity_ended_at": ended,
        }
        result = collect_review_state(snapshot, trigger.reviewer, **window)
        acknowledged = result[
            "acquisition_status"
        ] != "unavailable" or has_reviewer_activity(
            snapshot, trigger.reviewer, **window
        )
        if result["acquisition_status"] != "acquired":
            return _Review(acknowledged=acknowledged, requests=requests)
        target, _ = derive_review_target(
            result["review_items"], state.head_sha, state.head_sha
        )
        result = {**result, "round": state.round}
        return _Review(target == state.head_sha, True, result, requests)

    def _poll(self, ctx: _Attempt) -> SemanticOperationObservation:
        state = ctx.state
        assert state.operation_id is not None
        poll_kwargs: dict[str, Any] = {
            "pr_number": ctx.pr.pr_number,
            "attempt_id": state.attempt_id,
            "operation_id": state.operation_id,
        }
        try:
            param_names: set[str] = set(inspect.signature(self._ops.poll).parameters)
        except (TypeError, ValueError):
            param_names = set()
        if "progress_context" in param_names:
            poll_kwargs["progress_context"] = _poll_progress_context(
                self._config, self._root, state
            )
        result = self._ops.poll(self._forge, self._root, **poll_kwargs)
        last_polls: dict[tuple[str, str], SemanticOperationResult] = getattr(
            self, "_last_poll_results", {}
        )
        last_polls[(state.attempt_id, state.operation_id)] = result
        self._last_poll_results = last_polls
        output = result.output_sha
        if result.status == SemanticOperationStatus.COMPLETED and output is None:
            output = result.input_sha  # a judgment-only result changed nothing
        if is_operation_stop_confirmed(result):
            self._effects.cleanup_fix_worktree(
                state.operation_id, state.provider_handle, state=state
            )
        return SemanticOperationObservation(
            state.operation_id,
            result.status,
            output,
            result.input_sha,
            progress_supported=getattr(result, "progress_supported", False),
            progress_kind=getattr(result, "progress_kind", None),
            progress_token=getattr(result, "progress_token", None),
            progress_error=getattr(result, "progress_error", None),
        )

    # -- decision -----------------------------------------------------------

    def _decide(self, ctx: _Attempt) -> SemanticTransitionDecision:
        state = ctx.state
        obs = ctx.obs = self._observe(ctx)
        decision = evaluate_semantic_review_transition(state, obs)
        if (
            decision.reason == "attempt_timeout"
            and self._config.ci_evidence_source == "remote"
        ):
            decision = resume_intermediate_wait(ctx.pr, state, obs, decision)
        if (
            decision.next_phase == _P.INVALIDATED
            or decision.reason == "read_report_changed"
        ):
            return self._guard_invalidation(state, obs, decision)
        if self._config.apply and self._needs_preflight(state, decision):
            preflight = self._ops.preflight(self._config, repository_root=self._root)
            if not preflight.ok:
                return self._preflight_failed(state, preflight)
        if decision.reason == "review_pending_timeout" and not ctx.review.acknowledged:
            nxt = replace(decision.next_state, escalation_reason=_ACK_REASON)
            return replace(decision, reason=_ACK_REASON, next_state=nxt)
        return self._ack_decision(ctx, decision)

    def _ack_decision(
        self, ctx: _Attempt, decision: SemanticTransitionDecision
    ) -> SemanticTransitionDecision:
        """Stop an unanswered request at the ack deadline instead of the (much
        later) review timeout; the opt-in retry is carried out by `_carry_out`."""
        if ctx.state.phase != _P.REVIEW_PENDING or decision.reason != "review_pending":
            return decision
        _, ctx.ack = self._diagnose(ctx, ctx.state, ctx.review)
        if ctx.ack.action is AckAction.ESCALATE:
            return _escalated(ctx.state, _ACK_REASON, self._stamp)
        return decision

    def _guard_invalidation(
        self,
        state: SemanticReviewStateV1,
        obs: SemanticTransitionObservation,
        decision: SemanticTransitionDecision,
    ) -> SemanticTransitionDecision:
        """Invalidate only once the old job is known to have stopped writing."""
        op = obs.operation
        unsettled = (
            state.operation_id is not None
            and state.operation_status in _UNSETTLED_OPERATIONS
            and (op is None or op.status in _UNSETTLED_OPERATIONS)
        )
        if not unsettled:
            return decision
        assert state.operation_id is not None
        polled = getattr(self, "_last_poll_results", {}).get(
            (state.attempt_id, state.operation_id)
        )
        if polled is not None and is_operation_stop_confirmed(polled):
            return decision
        reason = "invalidation_unconfirmed"
        if state.phase == _P.ESCALATED and state.escalation_reason == reason:
            return _hold(state, reason)
        return _escalated(state, reason, self._stamp)

    def _needs_preflight(
        self, state: SemanticReviewStateV1, decision: SemanticTransitionDecision
    ) -> bool:
        """New (NOT_STARTED) or resumed (ESCALATED) work; overrides come first."""
        if decision.next_phase in (_P.SKIPPED_BY_HUMAN, _P.ESCALATED):
            return False
        if self._mode == SemanticReviewMode.OFF:
            return False
        return state.phase in (_P.NOT_STARTED, _P.ESCALATED)

    def _preflight_failed(
        self, state: SemanticReviewStateV1, result: SemanticReviewPreflightResult
    ) -> SemanticTransitionDecision:
        reason = result.error_code or "preflight_failed"
        if (
            state.phase == _P.ESCALATED
            and state.preflight_notice_key == result.notice_key
        ):
            return _hold(state, reason)
        return _escalated(
            state, reason, self._stamp, preflight_notice_key=result.notice_key
        )

    # -- side effects -------------------------------------------------------

    def _needs_work(self, ctx: _Attempt, decision: SemanticTransitionDecision) -> bool:
        if decision.next_state != ctx.state or decision.requires_fix_promotion:
            return True
        if _should_observe_ci(
            ctx.state,
            decision,
            ci_observed=ctx.obs is not None and ctx.obs.ci is not None,
            remote=self._config.ci_evidence_source == "remote",
        ):
            return True
        if needs_ci_after_skip(decision.next_state):
            return True
        return (
            ctx.state.phase == _P.ESCALATED
            and not self._effects.escalation_recorded(ctx.state)
        )

    def _carry_out(
        self, ctx: _Attempt, decision: SemanticTransitionDecision
    ) -> SemanticReviewCycleReport:
        if ctx.ack is not None and ctx.ack.action is AckAction.RETRY:
            return self._repeat_request(ctx)
        if not self._needs_work(ctx, decision):
            return self._report(
                ctx, "held", decision.next_state, reason=decision.reason
            )
        if not self._config.apply:
            # 暫定の期限切れは確定済み停止ではなく観測予定として区別する。
            provisional = decision.reason in (
                REASON_CI_VERIFICATION_TIMEOUT,
                REASON_SKIPPED_BY_HUMAN_TIMEOUT,
            ) and _should_observe_ci(
                ctx.state,
                decision,
                ci_observed=ctx.obs is not None and ctx.obs.ci is not None,
                remote=self._config.ci_evidence_source == "remote",
            )
            if provisional:
                return self._report(
                    ctx, "planned", ctx.state, reason="ci_observation_planned"
                )
            return self._report(
                ctx, "planned", decision.next_state, reason=decision.reason
            )
        self._lease.acquire(ctx)
        try:
            self._lease.require_unchanged(ctx)
            decision = self._claimed_observations(ctx, decision)
            final = self._apply(ctx, decision)
        finally:
            self._lease.release(ctx)
        return self._report(ctx, "advanced", final, reason=decision.reason)

    def _repeat_request(self, ctx: _Attempt) -> SemanticReviewCycleReport:
        """Post the one extra request of an unanswered round (state unchanged)."""
        reason = "review_request_retried"
        if not self._config.apply:
            return self._report(ctx, "planned", ctx.state, reason=reason)
        self._lease.acquire(ctx)
        try:
            self._lease.require_unchanged(ctx)
            self._lease.revalidate(ctx)
            ctx.comments = self._forge.list_all_issue_comments(ctx.pr.pr_number)
            ctx.read_context = self._read_context.restore(ctx.state, ctx.pr.head_sha)
            if (
                ctx.read_context.required
                and ctx.read_context.digest != ctx.state.read_report_digest
            ):
                raise _Stop("read_context_invalid", error="retry report changed")
            ctx.read_context = self._read_context.persist(
                ctx.read_context, ctx.pr.pr_number
            )
            ctx.review = self._acquire_review(ctx)  # a late answer cancels the retry
            if self._diagnose(ctx, ctx.state, ctx.review)[1].action != AckAction.RETRY:
                return self._report(ctx, "held", ctx.state, reason="retry_not_due")
            self._forge.create_issue_comment(
                ctx.pr.pr_number, self._effects.trigger_body(ctx, ctx.state)
            )
        finally:
            self._lease.release(ctx)
        return self._report(ctx, "advanced", ctx.state, reason=reason)

    def _claimed_observations(
        self, ctx: _Attempt, decision: SemanticTransitionDecision
    ) -> SemanticTransitionDecision:
        """Promotion and CI run only under the claim; each may yield a new decision."""
        state = ctx.state
        if decision.next_phase == _P.INVALIDATED and state.operation_id is not None:
            if state.operation_status in _UNSETTLED_OPERATIONS:
                rechecked_identity = self._current_identity(state)
                if ctx.obs is not None and rechecked_identity != ctx.obs.identity:
                    raise _Stop(
                        "state_changed", error="inputs changed before invalidation"
                    )
                self._poll(ctx)
                rechecked = getattr(self, "_last_poll_results", {}).get(
                    (state.attempt_id, state.operation_id)
                )
                if rechecked is None or not is_operation_stop_confirmed(rechecked):
                    return _escalated(state, "invalidation_unconfirmed", self._stamp)
        if decision.requires_fix_promotion:
            return self._promote(ctx, decision)
        needs_skip_ci = needs_ci_after_skip(decision.next_state)
        if (
            not _should_observe_ci(
                state,
                decision,
                ci_observed=ctx.obs is not None and ctx.obs.ci is not None,
                remote=self._config.ci_evidence_source == "remote",
            )
            and not needs_skip_ci
        ):
            return decision
        self._lease.revalidate(
            ctx, self._config.semantic_ci_timeout_seconds + CLAIM_TTL_SECONDS
        )
        ci = self._verify_ci(ctx.pr.temp_branch, decision.next_state.head_sha)
        if ci is None:
            raise _Stop("ci_discarded", head_sha=decision.next_state.head_sha)
        assert ctx.obs is not None
        # Decided at the end of the run: the next phase starts (and its deadline
        # counts) from now, and an attempt deadline passed during CI applies.
        self._now = self._clock().astimezone(UTC)
        if decision.reason == REASON_CI_PENDING and state.phase == _P.CI_VERIFICATION:
            state = decision.next_state
        obs = replace(ctx.obs, ci=ci, now=self._now)
        return evaluate_semantic_review_transition(state, obs)

    def _promote(
        self, ctx: _Attempt, decision: SemanticTransitionDecision
    ) -> SemanticTransitionDecision:
        state = ctx.state
        assert ctx.claim is not None and state.operation_id is not None
        assert ctx.obs is not None and ctx.obs.operation is not None
        promoted = str(ctx.obs.operation.output_sha)
        ctx.read_context = self._read_context.restore(state, promoted)
        if ctx.read_context.required and ctx.read_context.digest is None:
            return _escalated(state, "read_report_missing", self._stamp)
        result = self._lease.promote_fix_output(
            ctx, fix_branch=semantic_fix_output_branch(state.operation_id)
        )
        if result.status is not PushStatus.PUSHED or result.claim is None:
            if result.detail == DETAIL_FIX_NOT_DESCENDANT:
                return _escalated(state, "fix_output_not_descendant", self._stamp)
            raise _Stop("promotion_failed", detail=result.detail)
        ctx.obs = ctx.read_context.observation(ctx.obs, "", state)
        moved = evaluate_semantic_review_transition(
            state, replace(ctx.obs, observed_head_sha=promoted)
        )
        if moved.next_phase != _P.CI_VERIFICATION:
            raise _Stop("promotion_unconfirmed", reason=moved.reason)
        return moved

    def _apply(
        self, ctx: _Attempt, decision: SemanticTransitionDecision
    ) -> SemanticReviewStateV1:
        nxt = decision.next_state
        if (
            ctx.read_context is not None
            and ctx.read_context.report is not None
            and (
                nxt.phase not in (_P.INVALIDATED, _P.ESCALATED)
                or decision.reason == "read_report_changed"
            )
        ):
            self._lease.revalidate(ctx)
            ctx.read_context = self._read_context.persist(
                ctx.read_context, ctx.pr.pr_number
            )
        if decision.requires_review_trigger:
            self._effects.post_trigger(ctx, nxt)
        if nxt != ctx.state:
            nxt = self._effects.save(ctx, nxt)
        if nxt.phase == _P.INVALIDATED:
            self._lease.revalidate(ctx)
            _cleanup_invalidated_fix_artifacts(
                self._effects,
                self._claims,
                self._root,
                getattr(self, "_last_poll_results", {}),
                ctx,
                nxt,
                decision.reason,
            )
        if decision.requires_fix_dispatch:
            nxt = self._effects.dispatch_fix(ctx, nxt)
        if nxt.phase == _P.SKIPPED_BY_HUMAN and ctx.state.phase != nxt.phase:
            self._effects.note_skip(ctx, nxt, decision.reason)
        if nxt.phase == _P.ESCALATED and not self._effects.escalation_recorded(nxt):
            self._lease.revalidate(ctx)
            reason = nxt.escalation_reason or "escalated"
            if reason == _ACK_REASON:
                guidance = self._ack_guidance(ctx, nxt)
            elif reason == "invalidation_unconfirmed":
                guidance = "\n\n" + self._diagnose(ctx, nxt, ctx.review)[0].guidance()
            else:
                guidance = ""
            self._effects.escalate(ctx, nxt, guidance)
        return nxt

    def _reviewer(self) -> str:
        """The reviewer Preflight resolved (same setting and dispatch target)."""
        target = getattr(self._config.dispatch_target, "target_name", None)
        resolution = describe_reviewer(
            self._config.semantic_review_provider,
            target if isinstance(target, str) else "local",
            self._config.reviewer_by_target,
            self._config.installed_review_vendors,
        )
        if resolution.reviewer is None:
            raise _Stop("reviewer_unresolved")
        return resolution.reviewer

    def _ack_guidance(self, ctx: _Attempt, state: SemanticReviewStateV1) -> str:
        """Facts and next steps of an unanswered request (#1436)."""
        review = ctx.review
        if not review.requests:  # recorded earlier: look at the PR again
            review = self._acquire_review(replace(ctx, state=state))
        return "\n\n" + self._diagnose(ctx, state, review)[0].guidance()

    def _report(
        self,
        ctx: _Attempt,
        status: str,
        state: SemanticReviewStateV1,
        **details: Any,
    ) -> SemanticReviewCycleReport:
        return SemanticReviewCycleReport(
            status=status,
            attempt_id=ctx.state.attempt_id,
            pr_number=ctx.pr.pr_number,
            previous_phase=ctx.state.phase.value,
            next_phase=state.phase.value,
            round=state.round,
            details=details,
        )


def advance_pending_semantic_reviews(
    config: DispatcherConfig,
    *,
    now: datetime | None = None,
    repository_root: Path | None = None,
    worker_id: str | None = None,
    verify_ci_fn: VerifyCiFn | None = None,
    operations: SemanticReviewOperations | None = None,
    claims: SemanticClaimClient | None = None,
    remote_head_fn: RemoteHeadFn | None = None,
    cleanup_refs: RemoteRefPorts | None = None,
) -> dict[str, Any]:
    """Advance every pending attempt of ``config``'s parent by at most one phase."""
    root = (repository_root or Path(".")).resolve()
    resolved_worker_id = worker_id or default_worker_id()
    runner = SemanticReviewCycleRunner(
        config,
        ports=SemanticReviewPorts(
            forge=config.resolved_forge,
            verify_ci_fn=verify_ci_fn
            or semantic_ci_verifier(config, root, remote_head_fn),
            operations=operations,
            claims=claims,
            remote_head_fn=remote_head_fn,
        ),
        repository_root=root,
        now=now or datetime.now(UTC),
        worker_id=resolved_worker_id,
    )
    reports = runner.run()
    statuses = sorted({report.status for report in reports})
    cleanup = run_attempt_cleanup(
        config,
        forge=config.resolved_forge,
        repository_root=root,
        worker_id=resolved_worker_id,
        claims=claims,
        poll=operations.poll if operations else None,
        refs=cleanup_refs,
        open_attempts=runner.last_open_attempts,
    )
    return {
        "status": statuses[0] if len(statuses) == 1 else "mixed",
        "mode": config.semantic_review_mode,
        "attempts": [report.to_dict() for report in reports],
        "cleanup": cleanup,
    }


__all__ = [
    "SemanticClaimClient",
    "SemanticReviewCycleReport",
    "SemanticReviewCycleRunner",
    "SemanticReviewOperations",
    "SemanticReviewPorts",
    "SUCCESS_STATUSES",
    "WARNING_STATUSES",
    "advance_pending_semantic_reviews",
    "remote_branch_sha",
    "verify_semantic_ci",
]
