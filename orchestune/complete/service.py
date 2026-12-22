"""Label-confirmed completion with fixed payloads and immutable replay receipts."""

from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol, TypedDict, cast
from uuid import uuid4

from orchestune.claim.local_identity import validate_local_claim
from orchestune.claim.next_selector import release_lease_on_complete
from orchestune.claim.ownership import owner_token_digest
from orchestune.claim.workspace import (
    ClaimWorkspace,
    repository_identities_equal,
    resolve_checkout_roots,
    resolve_claim_workspace,
)
from orchestune.complete.ci_command import configured_ci_command
from orchestune.complete.ci_evidence import (
    CI_MODE_FULL,
    CiEvidence,
    CiEvidenceError,
    CiEvidenceMissingError,
    CiExecutionError,
    run_local_ci_if_needed,
    validate_ci_evidence,
    validate_remote_ci_evidence,
)
from orchestune.complete.contracts import (
    CompleteFailure,
    CompleteFailureReason,
    CompleteRequest,
    CompleteResult,
    CompleteStage,
    DownstreamPolicyRecord,
)
from orchestune.complete.journal import (
    CompletionJournalError,
    _save_or_raise,
    completion_journal_lock,
    reserve_completion_locked,
)
from orchestune.complete.not_needed_policy import not_needed_policies
from orchestune.complete.not_needed_review_guard import review_requirement
from orchestune.complete.policy import evaluate_publication_policy
from orchestune.complete.policy_actions import escalate_token_limit_locked
from orchestune.complete.posting import (
    OutcomePostingError,
)
from orchestune.complete.preflight import _fetch_pr, evaluate_complete_preflight
from orchestune.complete.publication import (
    PublicationContext,
    publish_reserved_completion_locked,
)
from orchestune.complete.read_evidence import freeze_read_evidence, verify_read_evidence
from orchestune.complete.replay import find_replay
from orchestune.complete.review_evidence import (
    ReviewEvidenceForge,
    verify_review_evidence,
)
from orchestune.complete.unclaimed import complete_unclaimed, validate_unclaimed
from orchestune.config_contracts import ConfigError
from orchestune.config_schema import parse_required_ci_checks, validate_toml_config
from orchestune.forge import Forge, ForgeError, GitHubForge
from orchestune.infra.git_cli import run_git
from orchestune.infra.repository_config import find_and_load_config_file
from orchestune.labels import StatusLabel
from orchestune.ledger.active_codec import encode_active_worktree
from orchestune.ledger.active_records import ActiveWorktree, ClaimInfo
from orchestune.ledger.completion_records import (
    CompletionJournalRecord,
    InvalidLedgerRecord,
    PrepublicationPolicyEvidence,
)
from orchestune.ledger.run_state import RunState, load_run_state_readonly
from orchestune.outcome_record import (
    OutcomeRecord,
    ReviewSummary,
    review_covers_head,
)

logger = logging.getLogger(__name__)


class _FetchedPullRequest(Protocol):
    """Pull request attributes completion reads from an untyped forge fetch."""

    number: int
    head_sha: str
    head_ref: str
    base_ref: str
    changed_files: Sequence[str]
    is_ci_passing: bool


class _PolicyCi(TypedDict, total=False):
    head_sha: str


class _ReviewSummaryPayload(TypedDict, total=False):
    bot: str | None
    rounds: int | None
    verdict: str | None
    reviewed_head_sha: str | None
    review_target_sha_source: str | None
    judgment_digest: str | None
    judgment_counts: dict[str, int]
    review_backend: str | None
    evidence_digest: str | None
    post_limit_followup_issue: int | None


class _PolicyReview(TypedDict, total=False):
    summary: _ReviewSummaryPayload
    snapshot_digest: str
    verified_head_sha: str


class _PolicyPullRequest(TypedDict, total=False):
    number: object
    head_ref: object
    base_ref: object
    changed_files: object
    head_sha: object
    is_ci_passing: object
    state: object


class _PolicyValidation(TypedDict, total=False):
    ci: _PolicyCi | None
    review: _PolicyReview
    pr: _PolicyPullRequest
    read_evidence_digest: str


class _PolicyContext(TypedDict, total=False):
    active: object


class _InitialIssueEvidence(TypedDict):
    labels: list[str]
    state: str


class _PublicationPolicy(TypedDict, total=False):
    decision: str
    validation: _PolicyValidation
    initial_issue: _InitialIssueEvidence
    context: _PolicyContext
    escalation: object


def _as_json_dict(value: object) -> dict[str, Any]:
    """Adapt a typed policy object to a neighbor that still stores open JSON."""
    return cast(dict[str, Any], value)


def _pr_attr(pr: _FetchedPullRequest, name: str) -> object:
    return cast(object, getattr(pr, name, None))


def _fetched_pr(
    forge: Forge, pr_number: int
) -> tuple[_FetchedPullRequest | None, bool, str | None]:
    pr, supported, error = _fetch_pr(forge, pr_number)
    return cast(_FetchedPullRequest | None, pr), supported, error


def _failure(
    request: CompleteRequest,
    stage: CompleteStage,
    reason: CompleteFailureReason,
    message: str,
    completion_id: str | None = None,
) -> CompleteResult:
    return CompleteResult.failure_result(
        request.issue_number,
        request.result,
        stage,
        CompleteFailure(reason, message, issue_number=request.issue_number),
        claim_id=request.claim_id,
        owner_kind=request.owner_kind,
        completion_id=completion_id or request.completion_id,
    )


def _head_sha(worktree: Path) -> str | None:
    result = run_git(["rev-parse", "HEAD"], cwd=worktree, check=False)
    return (result.stdout.strip() or None) if result.returncode == 0 else None


def collect_completion_write_set(
    base_sha: str,
    head_sha: str,
    *,
    cwd: str | Path,
) -> Any:
    """Collect the complete implementation write set at completion time (C2)."""
    from orchestune.read_dependencies.git import WriteDiffKind, collect_write_set

    return collect_write_set(
        base_sha,
        head_sha,
        diff_kind=WriteDiffKind.IMPLEMENTATION,
        cwd=cwd,
    )


def _validate_claim_context(
    active: ActiveWorktree | None,
    repository: str,
    worktree: Path,
    state_path: Path,
    expected_claim_id: str | None,
) -> None:
    if active is None:
        return
    if not repository_identities_equal(repository, active.claim.repository_id):
        raise CompletionJournalError(
            CompleteFailureReason.REPOSITORY_IDENTITY_MISMATCH,
            "Claim belongs to another repository",
        )
    claimed_path = Path(active.core.worktree_path)
    if not claimed_path.is_absolute():
        claimed_path = state_path.parent / claimed_path
    if claimed_path.resolve() != worktree.resolve():
        raise CompletionJournalError(
            CompleteFailureReason.INVALID_REQUEST,
            "Completion must run from the claimed worktree",
        )
    try:
        validate_local_claim(
            active, expected_claim_id, cwd=worktree, state_path=state_path
        )
    except ValueError as error:
        raise CompletionJournalError(
            CompleteFailureReason.GENERATION_MISMATCH, str(error)
        ) from error


def _check(
    request: CompleteRequest, state: RunState, worktree: Path, forge: Forge
) -> None:
    active = state.active_worktrees.get(str(request.issue_number))
    if active is not None and request.claim_id != active.claim.claim_id:
        raise CompletionJournalError(
            CompleteFailureReason.GENERATION_MISMATCH, "Claim generation differs"
        )
    preflight = evaluate_complete_preflight(
        request,
        worktree_path=worktree,
        forge=forge,
        run_state=state,
        expected_base_ref=(active.claim.base_ref if active else None),
    )
    if not preflight.accepted:
        raise CompletionJournalError(
            preflight.failure_reason or CompleteFailureReason.INVALID_REQUEST,
            preflight.reason or "Preflight rejected",
        )


def _pending(
    request: CompleteRequest, state: RunState, repository: str, generation: str
) -> CompletionJournalRecord | None:
    records: list[CompletionJournalRecord] = []
    for raw in state.completion_journal.values():
        if isinstance(raw, InvalidLedgerRecord):
            if raw.raw_json.get("issue_number") == request.issue_number:
                raise CompletionJournalError(
                    CompleteFailureReason.INVALID_COMPLETION_STATE, raw.reason
                )
            continue
        if not isinstance(raw, CompletionJournalRecord):
            raise CompletionJournalError(
                CompleteFailureReason.INVALID_COMPLETION_STATE,
                "Completion journal value is not a typed record",
            )
        if (
            raw.repository_id == repository
            and raw.issue_number == request.issue_number
            and raw.generation_id == generation
        ):
            records.append(raw)
    if not records:
        return None
    if len(records) != 1:
        raise CompletionJournalError(
            CompleteFailureReason.CONCURRENT_COMPLETION, "Multiple pending completions"
        )
    record = records[0]
    if (
        request.completion_id is not None
        and request.completion_id != record.completion_id
    ):
        raise CompletionJournalError(
            CompleteFailureReason.CONCURRENT_COMPLETION,
            "A different completion is reserved",
        )
    if record.request_fingerprint != request.request_fingerprint:
        raise CompletionJournalError(
            CompleteFailureReason.REQUEST_FINGERPRINT_MISMATCH,
            "Reserved request payload differs",
        )
    return record


def _downstream_policies(
    request: CompleteRequest,
    active: ActiveWorktree,
    repository: str,
    completion_id: str,
    policy: _PublicationPolicy,
) -> tuple[DownstreamPolicyRecord, ...]:
    return not_needed_policies(
        request,
        active,
        repository,
        cast(str, active.claim.claim_id),
        completion_id,
        _as_json_dict(policy["context"]),
    )


def _ensure_validated_head(
    request: CompleteRequest, head_sha: str | None, policy: _PublicationPolicy
) -> None:
    if request.result != "done":
        return
    ci = policy.get("validation", {}).get("ci") or {}
    if head_sha is None or ci.get("head_sha") != head_sha:
        raise CompletionJournalError(
            CompleteFailureReason.REQUEST_FINGERPRINT_MISMATCH,
            "HEAD changed after CI validation",
        )


def _check_adopted_pr(
    claim: ClaimInfo, result: str, pr: int | None, head: str | None
) -> None:
    if result != "done" or claim.adopted_pr_number is None:
        return
    if pr != claim.adopted_pr_number or head != claim.adopted_pr_head_sha:
        raise CompletionJournalError(
            CompleteFailureReason.REQUEST_FINGERPRINT_MISMATCH,
            "Adopted PR or HEAD changed since claim; re-establish ownership and review evidence",
        )


def _initial_issue_evidence(forge: Forge, issue: int) -> _InitialIssueEvidence:
    try:
        return {
            "labels": list(forge.get_issue_labels(issue)),
            "state": forge.get_issue_state(issue),
        }
    except (ForgeError, OSError, subprocess.CalledProcessError) as error:
        raise CompletionJournalError(
            CompleteFailureReason.EVIDENCE_MISSING,
            "Initial Issue evidence is unavailable",
        ) from error


def _reviewed_outcome(
    outcome: OutcomeRecord, request: CompleteRequest, policy: _PublicationPolicy
) -> OutcomeRecord:
    review = policy.get("validation", {}).get("review")
    if request.result == "done" and review is not None:
        outcome = replace(outcome, review=ReviewSummary(**review["summary"]))
        covered = review_covers_head(outcome.review, outcome.head_sha)
        post_limit_drifted = (
            outcome.review.post_limit_followup_issue is not None
            and review.get("verified_head_sha") != outcome.head_sha
        )
        if not covered or post_limit_drifted:
            raise CompletionJournalError(
                CompleteFailureReason.REVIEW_HEAD_MISMATCH,
                "HEAD changed after review verification; return to Step 11 for re-review",
            )
    return outcome


def _new_record(
    request: CompleteRequest,
    active: ActiveWorktree,
    repository: str,
    worktree: Path,
    forge: Forge,
    policy: _PublicationPolicy,
) -> CompletionJournalRecord:
    completion_id = request.completion_id or f"completion-{uuid4().hex}"
    outcome = replace(
        request.to_outcome_record(),
        claim_id=active.claim.claim_id,
        completion_id=completion_id,
        head_sha=_head_sha(worktree),
    )
    _check_adopted_pr(active.claim, request.result, outcome.pr, outcome.head_sha)
    outcome = _reviewed_outcome(outcome, request, policy)
    outcome = freeze_read_evidence(
        outcome, policy.get("validation", {}).get("read_evidence_digest")
    )
    _ensure_validated_head(request, outcome.head_sha, policy)
    policy = _record_policy(policy, forge, request.issue_number, active)
    target = {
        "done": StatusLabel.DONE,
        "blocked": StatusLabel.BLOCKED,
        "not-needed": StatusLabel.NOT_NEEDED,
    }[request.result]
    policies = _downstream_policies(request, active, repository, completion_id, policy)
    if request.result == "not-needed":
        outcome = replace(outcome, not_needed_review=review_requirement(policies))
    return CompletionJournalRecord(
        repository,
        request.issue_number,
        cast(str, active.claim.claim_id),
        completion_id,
        active.claim.owner_token_digest
        or owner_token_digest(active.claim.claim_id or ""),
        request.request_fingerprint,
        request.result,
        target,
        {
            "issue": request.issue_number,
            "result": request.result,
            "body": outcome.render(),
            "head_sha": outcome.head_sha,
        },
        CompleteStage.RESERVED,
        prepublication_policy_evidence=cast(PrepublicationPolicyEvidence, policy),
        downstream_policy_records=policies,
    )


def _record_policy(
    policy: _PublicationPolicy, forge: Forge, issue: int, active: ActiveWorktree
) -> _PublicationPolicy:
    return {
        **policy,
        "initial_issue": _initial_issue_evidence(forge, issue),
        "context": {"active": encode_active_worktree(active)},
    }


def _reject_policy(
    context: PublicationContext, record: CompletionJournalRecord
) -> None:
    policy = record.prepublication_policy_evidence or {}
    if policy.get("decision") == "allowed":
        return
    if policy.get("decision") == "exceeded":
        escalation = escalate_token_limit_locked(
            context.forge,
            record.issue_number,
            record.completion_id,
            _as_json_dict(policy),
        )
        record = replace(
            record,
            prepublication_policy_evidence=cast(
                PrepublicationPolicyEvidence, {**policy, "escalation": escalation}
            ),
        )
        state = load_run_state_readonly(context.state_path)
        state.completion_journal[record.journal_key] = record
        _save_or_raise(state, context.state_path)
    raise CompletionJournalError(
        CompleteFailureReason.PUBLICATION_POLICY_FAILED,
        f"Done publication held: token usage {policy.get('decision', 'unknown')}",
    )


def _fresh_review(
    request: CompleteRequest,
    forge: Forge,
    pr: _FetchedPullRequest,
    ci: _PolicyCi | None,
) -> _PolicyReview:
    review: _PolicyReview = {}
    verify_review_evidence(
        request,
        cast(ReviewEvidenceForge, forge),
        pr,
        ci.get("head_sha") if ci else None,
        snapshot=_as_json_dict(review),
    )
    latest, _, error = _fetched_pr(forge, pr.number)
    if error or latest is None:
        raise CompletionJournalError(
            CompleteFailureReason.EVIDENCE_MISSING,
            "PR head could not be rechecked after review acquisition",
        )
    if latest.head_sha != pr.head_sha:
        raise CompletionJournalError(
            CompleteFailureReason.REVIEW_HEAD_MISMATCH,
            "PR HEAD changed during review acquisition; return to Step 11",
        )
    return review


def _pr_validation(pr: _FetchedPullRequest) -> _PolicyPullRequest:
    return cast(
        _PolicyPullRequest,
        {
            name: _pr_attr(pr, name)
            for name in (
                "number",
                "head_ref",
                "base_ref",
                "changed_files",
                "head_sha",
                "is_ci_passing",
            )
        },
    )


def _validation_policy(
    request: CompleteRequest,
    forge: Forge,
    policy: _PublicationPolicy,
    ci: _PolicyCi | None,
    active: ActiveWorktree,
    worktree: Path,
    *,
    legacy_review: bool = False,
) -> _PublicationPolicy:
    if request.result != "done":
        return policy
    pr_number = request.to_outcome_record().pr
    assert pr_number is not None
    pr, supported, error = _fetched_pr(forge, pr_number)
    if not supported or pr is None or error:
        raise CompletionJournalError(
            CompleteFailureReason.EVIDENCE_MISSING, "PR evidence is unavailable"
        )
    review: _PolicyReview = (
        {} if legacy_review else _fresh_review(request, forge, pr, ci)
    )
    digest = verify_read_evidence(
        request,
        forge,
        active.claim.claim_id,
        worktree,
        review.get("verified_head_sha")
        or review.get("summary", {}).get("reviewed_head_sha"),
    )
    if digest is not None:
        latest, _, error = _fetched_pr(forge, pr_number)
        if error or latest is None or latest.head_sha != pr.head_sha:
            raise CompletionJournalError(
                CompleteFailureReason.REVIEW_HEAD_MISMATCH,
                "PR HEAD changed during read evidence acquisition",
            )
    return {
        **policy,
        "validation": {
            "ci": ci,
            **({"read_evidence_digest": digest} if digest is not None else {}),
            **({"review": review} if not legacy_review else {}),
            "pr": _pr_validation(pr),
        },
    }


@dataclass
class _Progress:
    stage: CompleteStage = CompleteStage.INITIALIZING
    completion_id: str | None = None
    state_path: Path | None = None
    on_progress: Callable[[str, CompleteStage], None] | None = None

    def report(self, record: CompletionJournalRecord) -> None:
        changed = (self.completion_id, self.stage) != (
            record.completion_id,
            record.stage,
        )
        self.completion_id, self.stage = record.completion_id, record.stage
        if changed and self.on_progress is not None:
            self.on_progress(record.completion_id, record.stage)


def _preview(request: CompleteRequest) -> CompleteResult:
    return CompleteResult.preview_result(
        request.issue_number,
        request.result,
        claim_id=request.claim_id,
        owner_kind=request.owner_kind,
        pr=request.to_outcome_record().pr,
        outcome_record=request.to_outcome_record(),
        completion_id=request.completion_id,
    )


def _run_configured_ci(request: CompleteRequest) -> CiEvidence:
    if request.dry_run:
        return run_local_ci_if_needed(request)
    command = configured_ci_command(request.worktree_root)
    return (
        run_local_ci_if_needed(request)
        if command is None
        else run_local_ci_if_needed(request, ci_command=command)
    )


def _configured_ci_evidence_policy(
    worktree_root: Path | str | None,
) -> tuple[str, tuple[str, ...]]:
    primary, _ = resolve_checkout_roots(
        Path(worktree_root) if worktree_root is not None else Path.cwd()
    )
    try:
        config = validate_toml_config(find_and_load_config_file(primary))
    except ConfigError as exc:
        raise CiExecutionError(f"Invalid CI evidence configuration: {exc}") from exc
    source = str(config.get("ci_evidence_source", "local"))
    raw_required = config.get("required_ci_checks")
    required = (
        parse_required_ci_checks(raw_required) if raw_required is not None else ()
    )
    return source, required


def _validate_remote_ci(
    request: CompleteRequest,
    forge: Forge,
    configured_required: tuple[str, ...],
) -> CiEvidence:
    pr_number = request.to_outcome_record().pr
    if pr_number is None:
        raise CiEvidenceMissingError("PR number is required for remote CI evidence")
    pr, supported, error = _fetched_pr(forge, pr_number)
    if not supported or pr is None or error:
        raise CiEvidenceMissingError("PR evidence is unavailable for remote CI check")
    try:
        checks = tuple(forge.list_commit_checks(pr.head_sha))
    except Exception as exc:  # noqa: BLE001 - fail-closed on remote API errors
        raise CiEvidenceMissingError(
            f"Failed to fetch remote CI checks for {pr.head_sha}: {exc}"
        ) from exc
    required = configured_required
    if not required:
        fetcher = getattr(forge, "list_required_status_checks", None)
        if callable(fetcher) and pr.base_ref:
            try:
                required = tuple(fetcher(pr.base_ref))
            except Exception as exc:  # noqa: BLE001 - fail-closed on protection API errors
                raise CiEvidenceMissingError(
                    f"Failed to fetch required status checks for {pr.base_ref}: {exc}"
                ) from exc
    return validate_remote_ci_evidence(
        request,
        pr_head_sha=pr.head_sha,
        commit_checks=checks,
        required_checks=required,
    )


def _resolve_local_fast_and_remote_ci(
    request: CompleteRequest,
    forge: Forge,
    required: tuple[str, ...],
    *,
    pending: CompletionJournalRecord | None,
) -> CiEvidence:
    try:
        local_ev = validate_ci_evidence(request, allow_fast=True)
    except CiEvidenceError:
        if pending is not None or request.dry_run:
            raise
        return _run_configured_ci(request)
    if local_ev.ci_mode == CI_MODE_FULL:
        return local_ev
    return _validate_remote_ci(request, forge, required)


def _resolve_ci_evidence(
    request: CompleteRequest,
    forge: Forge,
    *,
    pending: CompletionJournalRecord | None,
) -> CiEvidence:
    source, required = _configured_ci_evidence_policy(request.worktree_root)
    if source == "local":
        return (
            validate_ci_evidence(request)
            if pending is not None
            else _run_configured_ci(request)
        )
    if source == "remote":
        return _validate_remote_ci(request, forge, required)
    if source == "local-fast-and-remote":
        return _resolve_local_fast_and_remote_ci(
            request, forge, required, pending=pending
        )
    try:
        return validate_ci_evidence(request)
    except CiEvidenceError:
        pass
    try:
        return _validate_remote_ci(request, forge, required)
    except CiEvidenceError:
        if pending is not None or request.dry_run:
            raise
    return _run_configured_ci(request)


def _policy_for_request(
    request: CompleteRequest,
    state: RunState,
    repository: str,
    worktree: Path,
    forge: Forge,
) -> _PublicationPolicy:
    active = state.active_worktrees[str(request.issue_number)]
    pending = _pending(request, state, repository, active.claim.claim_id or "")
    ci = (
        cast(
            _PolicyCi,
            _resolve_ci_evidence(request, forge, pending=pending).to_dict(),
        )
        if request.result == "done"
        else None
    )
    allowed: _PublicationPolicy = {"decision": "allowed"}
    policy = (
        cast(_PublicationPolicy, evaluate_publication_policy(active, worktree, forge))
        if request.result == "done"
        else allowed
    )
    return cast(
        _PublicationPolicy,
        json.loads(
            json.dumps(
                _validation_policy(
                    request,
                    forge,
                    policy,
                    ci,
                    active,
                    worktree,
                    legacy_review=(
                        pending is not None
                        and "review"
                        not in (pending.prepublication_policy_evidence or {}).get(
                            "validation", {}
                        )
                    ),
                )
            )
        ),
    )


def _store_retried_policy(
    record: CompletionJournalRecord,
    policy: _PublicationPolicy,
    state_path: Path,
) -> CompletionJournalRecord:
    previous = record.prepublication_policy_evidence or {}
    if previous.get("decision") != "unknown":
        return record
    updated = replace(
        record,
        prepublication_policy_evidence=cast(
            PrepublicationPolicyEvidence, {**previous, **policy}
        ),
    )
    state = load_run_state_readonly(state_path)
    state.completion_journal[updated.journal_key] = updated
    _save_or_raise(state, state_path)
    return updated


def _select_record(
    context: PublicationContext,
    state: RunState,
    repository: str,
    policy: _PublicationPolicy,
    progress: _Progress,
) -> CompletionJournalRecord:
    request, active = context.request, context.active
    assert active is not None
    assert context.worktree is not None
    _validate_claim_context(
        active, repository, context.worktree, context.state_path, request.claim_id
    )
    record = _pending(request, state, repository, active.claim.claim_id or "")
    if record is None:
        assert context.worktree is not None
        record = _new_record(
            request, active, repository, context.worktree, context.forge, policy
        )
        progress.report(record)
        record = reserve_completion_locked(
            record, owner_token=request.owner_token or "", state_path=context.state_path
        )
    elif context.worktree is not None and record.outcome_payload.get(
        "head_sha"
    ) != _head_sha(context.worktree):
        raise CompletionJournalError(
            CompleteFailureReason.REQUEST_FINGERPRINT_MISMATCH,
            "HEAD changed since completion was reserved",
        )
    previous = record.prepublication_policy_evidence or {}
    _ensure_validated_head(request, record.outcome_payload.get("head_sha"), policy)
    if request.result == "done" and not _same_validation(
        cast(_PublicationPolicy, previous), policy
    ):
        raise CompletionJournalError(
            CompleteFailureReason.REQUEST_FINGERPRINT_MISMATCH,
            "CI or PR evidence changed since reservation",
        )
    record = _store_retried_policy(record, policy, context.state_path)
    progress.report(record)
    return record


def _same_validation(previous: _PublicationPolicy, current: _PublicationPolicy) -> bool:
    old = json.loads(json.dumps(previous.get("validation")))
    new = json.loads(json.dumps(current.get("validation")))
    if isinstance(old, dict) and isinstance(new, dict):
        old_pr, new_pr = old.get("pr", {}), new.get("pr", {})
        old_pr.pop("state", None)
        new_pr.pop("state", None)
        # Legacy journals predate head_sha; payload HEAD and CI bind that head.
        if "head_sha" not in old_pr:
            new_pr.pop("head_sha", None)
        if "review" not in old:
            new.pop("review", None)
        old_ci, new_ci = old.get("ci"), new.get("ci")
        if (
            isinstance(old_ci, dict)
            and isinstance(new_ci, dict)
            and old_ci.get("os") == "remote"
            and new_ci.get("os") == "remote"
        ):
            for key in ("started_at", "completed_at", "base_sha"):
                old_ci.pop(key, None)
                new_ci.pop(key, None)
    return bool(old == new)


def _publish_request(
    request: CompleteRequest,
    repository: str,
    state_path: Path,
    worktree: Path,
    forge: Forge,
    policy: _PublicationPolicy,
    progress: _Progress,
) -> CompleteResult:
    with completion_journal_lock(state_path, 30):
        state = load_run_state_readonly(state_path)
        replay = find_replay(request, state, repository)
        if replay is not None:
            return replay
        active = state.active_worktrees.get(str(request.issue_number))
        if active is None:
            raise CompletionJournalError(
                CompleteFailureReason.CLAIM_NOT_FOUND,
                "Claim disappeared before publication",
            )
        _validate_claim_context(
            active,
            repository,
            worktree,
            state_path,
            request.claim_id,
        )
        _check(request, state, worktree, forge)
        context = PublicationContext(request, state_path, worktree, forge, active)
        record = _select_record(context, state, repository, policy, progress)
        _reject_policy(context, record)
        result = publish_reserved_completion_locked(context, record)
        release_lease_on_complete(
            worktree,
            issue_number=request.issue_number,
            claim_id=active.claim.claim_id or "",
        )
        return result


def _request_worktree(request: CompleteRequest, workspace: ClaimWorkspace) -> Path:
    return Path(
        getattr(workspace, "repository_root", request.worktree_root or Path.cwd())
    ).resolve()


def _active_preflight(
    request: CompleteRequest,
    state: RunState,
    workspace: ClaimWorkspace,
    worktree: Path,
    forge: Forge,
) -> None:
    active = state.active_worktrees[str(request.issue_number)]
    _check_adopted_pr(
        active.claim,
        request.result,
        request.to_outcome_record().pr,
        _head_sha(worktree),
    )
    _validate_claim_context(
        active,
        workspace.repository_identity,
        worktree,
        workspace.run_state_path,
        request.claim_id,
    )
    _check(request, state, worktree, forge)
    if request.dry_run:
        _pending(
            request, state, workspace.repository_identity, active.claim.claim_id or ""
        )


def _complete(
    request: CompleteRequest, forge: Forge | None, progress: _Progress
) -> CompleteResult:
    request.validate()
    workspace = resolve_claim_workspace(
        cwd=request.worktree_root,
        explicit_state_path=request.state_path,
        explicit_worktree_root=request.worktree_root,
    )
    state_path = Path(request.state_path or workspace.run_state_path)
    progress.state_path = state_path
    worktree = _request_worktree(request, workspace)
    state = load_run_state_readonly(state_path)
    replay = find_replay(request, state, workspace.repository_identity)
    if replay is not None:
        return replay
    forge = forge or GitHubForge(timeout_seconds=30)
    progress.stage = CompleteStage.PREFLIGHT_VALIDATING
    if str(request.issue_number) not in state.active_worktrees:
        if request.dry_run:
            validate_unclaimed(
                request, state, workspace.repository_identity, forge, state_path
            )
            return _preview(request)
        return complete_unclaimed(
            request, workspace.repository_identity, state_path, forge, progress.report
        )
    _active_preflight(request, state, workspace, worktree, forge)
    if request.dry_run:
        return _preview(request)
    progress.stage = CompleteStage.EVIDENCE_VERIFYING
    policy = _policy_for_request(
        request, state, workspace.repository_identity, worktree, forge
    )
    return _publish_request(
        request,
        workspace.repository_identity,
        state_path,
        worktree,
        forge,
        policy,
        progress,
    )


def _failure_stage(progress: _Progress) -> CompleteStage:
    if progress.state_path is not None and progress.completion_id is not None:
        try:
            state = load_run_state_readonly(progress.state_path)
            for raw in state.completion_journal.values():
                if (
                    isinstance(raw, CompletionJournalRecord)
                    and raw.completion_id == progress.completion_id
                ):
                    stage = raw.stage
                    return (
                        CompleteStage.LABEL_CONFIRMED
                        if stage is CompleteStage.HANDED_OFF
                        else stage
                    )
        except (ValueError, OSError):
            pass
    return progress.stage


def complete_task(
    request: CompleteRequest,
    *,
    forge: Forge | None = None,
    on_progress: Callable[[str, CompleteStage], None] | None = None,
) -> CompleteResult:
    """Replay first, validate CI outside the lock, then publish one frozen transaction."""
    progress = _Progress(completion_id=request.completion_id, on_progress=on_progress)
    try:
        return _complete(request, forge, progress)
    except CompletionJournalError as error:
        reason, message = error.reason, str(error)
    except CiEvidenceError as error:
        message = str(error)
        reason = CompleteFailureReason.EVIDENCE_MISSING
    except OutcomePostingError as error:
        message = str(error)
        reason = CompleteFailureReason.FORGE_POST_FAILED
    except Exception as error:  # noqa: BLE001 boundary: complete_task returns a failure result
        logger.exception("Unexpected completion failure")
        message = str(error)
        reason = CompleteFailureReason.INVALID_COMPLETION_STATE
    return _failure(
        request, _failure_stage(progress), reason, message, progress.completion_id
    )
