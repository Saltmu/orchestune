"""Bind worker judgments to a freshly acquired, head-bound PR review round."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

from orchestune.complete.contracts import (
    CompleteFailureReason,
    CompleteRequest,
    DonePayload,
)
from orchestune.complete.journal import CompletionJournalError
from orchestune.forge import ForgeError
from orchestune.infra.git_cli import run_git
from orchestune.outcome_record import ReviewSummary
from orchestune.review.acquisition import collect_review_state, normalize_review_state
from orchestune.review.judgment import (
    judgment_digest,
    parse_judgments,
    stable_digest,
    validate_coverage,
)
from orchestune.review.local_evidence import (
    LocalReviewEvidence,
    compute_diff_digest,
    parse_local_review_evidence,
    to_review_acquisition_result,
)
from orchestune.review.markers import derive_review_target, parse_selection_marker
from orchestune.review.rounds import (
    MAX_REVIEW_ROUNDS,
    ReviewTrigger,
    bind_replacement_results,
    consumed_round,
    precise_created_at,
    restore_triggers,
    trigger_comment_ids,
)


class IssueReference(Protocol):
    """What a follow-up reference must reveal: its state and whether it is a PR."""

    @property
    def state(self) -> str: ...
    @property
    def is_pull_request(self) -> bool: ...


class ReviewEvidenceForge(Protocol):
    """Only review acquisition and follow-up lookups; the shared Forge protocol stays stable."""

    def get_repository_slug(self) -> str: ...
    def get_issue_reference(self, number: int) -> IssueReference | None:
        """The Issue-or-PR `number`, or None once the forge confirms it is absent."""
        ...

    def list_all_issue_comments(
        self, issue_number: int | str
    ) -> list[dict[str, Any]]: ...
    def list_pull_request_reviews(
        self, pr_number: int | str
    ) -> list[dict[str, Any]]: ...
    def list_pull_request_review_comments(
        self, pr_number: int | str
    ) -> list[dict[str, Any]]: ...


def _invalid(message: str) -> CompletionJournalError:
    return CompletionJournalError(
        CompleteFailureReason.REVIEW_EVIDENCE_INVALID, message
    )


def _missing(message: str) -> CompletionJournalError:
    return CompletionJournalError(CompleteFailureReason.EVIDENCE_MISSING, message)


def _short_sha(sha: str | None) -> str:
    return sha[:12] if sha else "none"


def _format_sources(sources: list[str], *, limit: int = 3) -> str:
    shown = ", ".join(sources[:limit])
    return f"{shown} (+{len(sources) - limit})" if len(sources) > limit else shown


def _head_mismatch(
    *,
    pr_head: str | None = None,
    local_head: str | None = None,
    review_target: str | None = None,
) -> CompletionJournalError:
    base = (
        "Review target is unknown or differs from PR/local HEAD; "
        "return to Step 11 for re-review"
    )
    if pr_head is not None or local_head is not None or review_target is not None:
        base = (
            f"{base} (pr_head={_short_sha(pr_head)}, "
            f"local_head={_short_sha(local_head)}, "
            f"review_target={_short_sha(review_target)})"
        )
    return CompletionJournalError(CompleteFailureReason.REVIEW_HEAD_MISMATCH, base)


def _fetch(forge: ReviewEvidenceForge, pr: int, reviewer: str) -> dict[str, Any]:
    try:
        state: dict[str, Any] = {"issue_comments": forge.list_all_issue_comments(pr)}
        if reviewer != "skip":
            state.update(
                reviews=forge.list_pull_request_reviews(pr),
                inline_comments=forge.list_pull_request_review_comments(pr),
            )
        # Every method returns only fully paginated results, or raises.
        normalized = normalize_review_state(state)
        return {**normalized, "completeness": dict.fromkeys(normalized, "complete")}
    except (ForgeError, OSError, ValueError, subprocess.CalledProcessError) as error:
        raise CompletionJournalError(
            CompleteFailureReason.EVIDENCE_MISSING,
            "Complete PR review snapshot is unavailable",
        ) from error


def _latest_trigger(comments: list[dict[str, Any]], reviewer: str) -> ReviewTrigger:
    """The PR-wide latest trigger; ambiguous or contradictory triggers are rejected."""
    try:
        triggers = restore_triggers(comments)
    except ValueError as error:
        raise _invalid(f"Review triggers are ambiguous: {error}") from error
    if not triggers:
        raise _invalid("Latest review trigger is missing")
    if triggers[-1].round != consumed_round(comments):
        raise _invalid("Latest consumed round has no active trigger")
    if triggers[-1].reviewer != reviewer:
        raise _invalid(
            "Latest trigger reviewer differs from --reviewer "
            f"(trigger={triggers[-1].reviewer}, --reviewer={reviewer})"
        )
    return triggers[-1]


def _verify_ancestor(worktree: Path, ancestor_sha: str, head_sha: str) -> None:
    try:
        proc = run_git(
            ["merge-base", "--is-ancestor", ancestor_sha, head_sha],
            cwd=worktree,
            check=False,
        )
    except OSError as error:
        raise _missing(
            f"Unable to verify git ancestry for {_short_sha(ancestor_sha)}..{_short_sha(head_sha)}"
        ) from error
    if proc.returncode == 0:
        return
    if proc.returncode == 1:
        raise CompletionJournalError(
            CompleteFailureReason.REVIEW_HEAD_MISMATCH,
            "Reviewed Round 5 commit is not an ancestor of current HEAD; "
            f"cannot use --post-limit-followup (reviewed={_short_sha(ancestor_sha)}, "
            f"head={_short_sha(head_sha)})",
        )
    raise _missing(
        f"Unable to verify git ancestry between {_short_sha(ancestor_sha)} and {_short_sha(head_sha)}"
    )


def _resolve_post_limit_target(
    result: dict[str, Any],
    requested: str,
    head: str | None,
    local_head: str | None,
) -> tuple[str, str]:
    current_items = [
        item for item in result["review_items"] if item.get("provenance") == "current"
    ]
    commit_ids = {
        str(item["commit_id"]).lower()
        for item in current_items
        if item.get("commit_id")
    }
    if commit_ids and commit_ids != {requested.lower()}:
        found = next(iter(commit_ids)) if len(commit_ids) == 1 else None
        raise _head_mismatch(
            pr_head=head, local_head=local_head or head, review_target=found
        )
    target, source = derive_review_target(result["review_items"], requested, requested)
    if target is None or target != requested:
        raise _head_mismatch(
            pr_head=head, local_head=local_head or head, review_target=target
        )
    return target, source


def _validate_trigger_head(
    trigger: ReviewTrigger,
    head: str | None,
    local_head: str | None,
    *,
    post_limit: bool,
) -> str:
    requested = trigger.requested_head_sha
    if post_limit:
        if trigger.round < MAX_REVIEW_ROUNDS:
            raise _invalid(
                f"--post-limit-followup requires round >= {MAX_REVIEW_ROUNDS} "
                f"(current round {trigger.round}/{MAX_REVIEW_ROUNDS})"
            )
        if requested is None:
            raise _head_mismatch(
                pr_head=head, local_head=local_head or head, review_target=None
            )
        if requested == head:
            raise _invalid(
                "--post-limit-followup is only valid when HEAD has advanced beyond the reviewed commit"
            )
        return requested
    # Even review_commit evidence requires a head-bound trigger; old requests
    # cannot certify which head was requested in this round.
    if requested is None or requested != head:
        raise _head_mismatch(
            pr_head=head, local_head=local_head or head, review_target=requested
        )
    return requested


def _acquire(
    state: dict[str, Any],
    reviewer: str,
    head: str | None,
    *,
    local_head: str | None = None,
    post_limit: bool = False,
) -> dict[str, Any]:
    trigger = _latest_trigger(state["issue_comments"], reviewer)
    requested = _validate_trigger_head(trigger, head, local_head, post_limit=post_limit)
    # The latest trigger is open-ended. A reused Codex tracker updated since the
    # trigger holds completion unless its commit explicitly names another head.
    result = collect_review_state(
        state,
        reviewer,
        exclude_issue_comment_ids=trigger_comment_ids(state["issue_comments"]),
        round_started_at=trigger.created_at,
        requested_head_sha=requested,
        activity_started_at=precise_created_at(state["issue_comments"], trigger),
    )
    bind_replacement_results(state["issue_comments"], trigger.id, result)
    if result["acquisition_status"] != "acquired" or any(
        status != "complete" for status in state["completeness"].values()
    ):
        raise _invalid("Review acquisition is incomplete or not final")
    if post_limit:
        resolved_target, source = _resolve_post_limit_target(
            result, requested, head, local_head
        )
    else:
        raw_target, source = derive_review_target(
            result["review_items"], requested, head
        )
        if raw_target is None or raw_target != head:
            raise _head_mismatch(
                pr_head=head, local_head=local_head or head, review_target=raw_target
            )
        resolved_target = raw_target
    return {
        **result,
        "round": trigger.round,
        "review_target_sha": resolved_target,
        "review_target_sha_source": source,
        "trigger_id": trigger.id,
    }


_URL = re.compile(r"https?://[^\s<>()\[\]\"'`,;]+")
_PROSE_TAIL = ".:!?*_~'\""
_SHORT = re.compile(r"(?<![\w/&#])#([1-9][0-9]*)(?!\w)")
_ISSUE_PATH = re.compile(r"/([^/]+)/([^/]+)/issues/([1-9][0-9]*)/?")


def _reference_candidates(evidence: str, slug: str | None) -> set[int]:
    """Issue numbers `evidence` names in this repository.

    A URL is parsed as a structure: its fragment never becomes a `#N` shorthand,
    and only an https://github.com/<this repository>/issues/<N> URL counts.
    """
    numbers: set[int] = set()
    for url in _URL.findall(evidence):
        try:
            # Sentence punctuation and Markdown emphasis end the prose, not the URL.
            parts = urlsplit(url.rstrip(_PROSE_TAIL))
            port, host = parts.port, parts.hostname
        except ValueError:
            continue
        match = _ISSUE_PATH.fullmatch(parts.path)
        if (
            slug is not None
            and parts.scheme == "https"
            and host == "github.com"
            and port is None
            and parts.username is None
            and match
            and f"{match[1]}/{match[2]}".lower() == slug.lower()
        ):
            numbers.add(int(match[3]))
    numbers.update(int(n) for n in _SHORT.findall(_URL.sub(" ", evidence)))
    return numbers


@dataclass
class _FollowUps:
    """Verifies final-round follow-up references, sharing each lookup in one completion."""

    forge: ReviewEvidenceForge
    own_numbers: frozenset[int]
    cache: dict[
        int,
        IssueReference
        | None
        | ForgeError
        | OSError
        | ValueError
        | subprocess.CalledProcessError
        | subprocess.TimeoutExpired,
    ] = field(default_factory=dict)
    slug: str | None = None

    def _lookup(
        self, number: int
    ) -> (
        IssueReference
        | None
        | ForgeError
        | OSError
        | ValueError
        | subprocess.CalledProcessError
        | subprocess.TimeoutExpired
    ):
        if number not in self.cache:
            try:
                self.cache[number] = self.forge.get_issue_reference(number)
            except (
                ForgeError,
                OSError,
                ValueError,
                subprocess.CalledProcessError,
                subprocess.TimeoutExpired,
            ) as error:
                self.cache[number] = error
        return self.cache[number]

    def _repository(self, evidence: str) -> str | None:
        if self.slug is None and _URL.search(evidence):
            try:
                self.slug = self.forge.get_repository_slug()
            except (
                ForgeError,
                OSError,
                ValueError,
                subprocess.CalledProcessError,
            ) as error:
                raise _missing("Repository identity is unavailable") from error
        return self.slug

    @staticmethod
    def _describe_invalid(number: int, found: IssueReference | None) -> str:
        if found is None:
            return f"#{number} (not found)"
        if found.is_pull_request:
            return f"#{number} (pull request)"
        return f"#{number} (state={found.state})"

    def verify(self, evidence: str, *, source: str = "") -> None:
        """Pass when one candidate is an OPEN Issue; otherwise reject or hold."""
        candidates = _reference_candidates(evidence, self._repository(evidence))
        checked = sorted(candidates - self.own_numbers)
        unknown_numbers: list[int] = []
        invalid_details: list[str] = []
        for number in checked:
            found = self._lookup(number)
            if isinstance(
                found,
                ForgeError
                | OSError
                | ValueError
                | subprocess.CalledProcessError
                | subprocess.TimeoutExpired,
            ):
                unknown_numbers.append(number)
            elif (
                found is not None
                and not found.is_pull_request
                and found.state.upper() == "OPEN"
            ):
                return
            else:
                invalid_details.append(self._describe_invalid(number, found))
        if unknown_numbers:
            refs = ", ".join(f"#{n}" for n in unknown_numbers)
            detail = f"{source}: {refs}" if source else refs
            raise _missing(f"Follow-up Issue lookup failed ({detail})")
        if invalid_details:
            reason = ", ".join(invalid_details)
        elif candidates:
            refs = ", ".join(f"#{n}" for n in sorted(candidates))
            reason = f"only self-reference ({refs})"
        else:
            reason = "no issue reference"
        detail = f"{source}: {reason}" if source else reason
        raise _invalid(
            f"Required deferred finding lacks a valid open follow-up Issue ({detail})"
        )


def _judgments(
    request: CompleteRequest, forge: ReviewEvidenceForge, result: dict[str, Any]
) -> tuple[str, dict[str, int]]:
    payload = request.payload
    assert isinstance(payload, DonePayload)
    if payload.review_reply is None:
        raise _invalid("--review-reply is required for claude/codex")
    try:
        table = parse_judgments(payload.review_reply.read_text(encoding="utf-8"))
        validate_coverage(table, result)
    except (OSError, UnicodeError, ValueError) as error:
        raise _invalid(f"Review judgments are invalid: {error}") from error
    rows = table["findings"]
    final = result["round"] >= MAX_REVIEW_ROUNDS
    followups = _FollowUps(forge, frozenset({request.issue_number, payload.pr}))
    unresolved = sorted(
        {
            row["source"]
            for row in rows
            if row["status"] == "unresolved"
            or (row["judgment"] == "needs_information" and row["status"] != "deferred")
        }
    )
    if unresolved:
        raise _invalid(
            "Review judgments contain unresolved findings: "
            f"{_format_sources(unresolved)}"
        )
    required_deferred = 0
    for row in rows:
        required = row["judgment"] in {"adopt", "needs_information"}
        if row["status"] == "deferred" and required:
            if not final:
                raise _invalid(
                    "Required findings can be deferred only in the final round: "
                    f"{row['source']} (round {result['round']}/{MAX_REVIEW_ROUNDS})"
                )
            followups.verify(row["evidence"], source=row["source"])
            required_deferred += 1
    digest, counts = judgment_digest(table)
    if required_deferred:
        counts = {**counts, "required_deferred": required_deferred}
    return digest, counts


def _review_binding(
    result: dict[str, Any],
    *,
    verified_head_sha: str | None = None,
    post_limit_followup: int | None = None,
) -> dict[str, Any]:
    """Bind current review content; unrelated PR conversation is not evidence."""
    binding: dict[str, Any] = {
        "round": result["round"],
        "trigger_id": result["trigger_id"],
        "review_target_sha": result["review_target_sha"],
        **{
            section: [
                item for item in result[section] if item["provenance"] == "current"
            ]
            for section in ("review_items", "inline_comments")
        },
    }
    if post_limit_followup is not None:
        binding["post_limit_followup"] = post_limit_followup
        binding["verified_head_sha"] = verified_head_sha
    return binding


def _verify_skip_reviewer(
    state: dict[str, Any], head_sha: str
) -> tuple[ReviewSummary, dict[str, Any]]:
    if not any(
        parse_selection_marker(item.get("body") or "") == ("skip", head_sha)
        for item in state["issue_comments"]
    ):
        raise _invalid("skip requires a review-selection marker for the current head")
    summary = ReviewSummary(bot="skip", verdict="skipped", reviewed_head_sha=head_sha)
    binding = {"selection": ("skip", head_sha)}
    return summary, binding


def _load_local_evidence(path: Path) -> LocalReviewEvidence:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return parse_local_review_evidence(raw)
    except FileNotFoundError as error:
        raise _missing("Local review evidence file is missing") from error
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
        raise _invalid(f"Local review evidence is invalid: {error}") from error


def _repository_slug(forge: ReviewEvidenceForge) -> str:
    try:
        return forge.get_repository_slug()
    except (
        ForgeError,
        OSError,
        ValueError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
    ) as error:
        raise _missing("Repository identity is unavailable") from error


def _require_matching_diff(
    request: CompleteRequest, evidence: LocalReviewEvidence, head_sha: str
) -> None:
    worktree = request.worktree_root or Path.cwd()
    try:
        git_result = run_git(
            ["diff", "--binary", f"{evidence.base_sha}..{head_sha}"],
            cwd=worktree,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as error:
        raise _invalid(f"Local review evidence is invalid: {error}") from error
    if compute_diff_digest(git_result.stdout) != evidence.diff_digest:
        raise _invalid(
            "Local review evidence diff_digest does not match local git diff"
        )


def _local_pass_summary(
    evidence: LocalReviewEvidence,
    head_sha: str,
    digest: str,
    counts: dict[str, int],
) -> tuple[ReviewSummary, dict[str, Any]]:
    summary = ReviewSummary(
        bot=evidence.reviewer,
        rounds=evidence.round,
        verdict="pass",
        reviewed_head_sha=head_sha,
        review_target_sha_source=(
            "local_cli_diff" if evidence.backend == "local-cli" else "subagent_diff"
        ),
        judgment_digest=digest,
        judgment_counts=counts,
        review_backend=evidence.backend,
        evidence_digest=evidence.evidence_digest,
    )
    binding = {
        "backend": evidence.backend,
        "round": evidence.round,
        "reviewed_head_sha": head_sha,
        "diff_digest": evidence.diff_digest,
        "evidence_digest": evidence.evidence_digest,
    }
    return summary, binding


def _verify_local_review_evidence(
    request: CompleteRequest,
    forge: ReviewEvidenceForge,
    pr: Any,
    head_sha: str,
) -> tuple[ReviewSummary, dict[str, Any]]:
    payload = request.payload
    assert isinstance(payload, DonePayload)
    if payload.reviewer == "skip":
        raise _invalid("--local-review-evidence cannot be used with --reviewer skip")
    path = payload.local_review_evidence
    assert path is not None
    evidence = _load_local_evidence(path)
    if evidence.pr_number != payload.pr:
        raise _invalid("Local review evidence pr_number does not match --pr")
    if evidence.repository.lower() != _repository_slug(forge).lower():
        raise _invalid("Local review evidence repository does not match")
    if payload.reviewer is not None and payload.reviewer != evidence.reviewer:
        raise _invalid(
            "Local review evidence reviewer does not match --reviewer "
            f"(evidence={evidence.reviewer}, --reviewer={payload.reviewer})"
        )
    if evidence.reviewed_head_sha != head_sha or pr.head_sha != head_sha:
        raise _head_mismatch(
            pr_head=pr.head_sha,
            local_head=head_sha,
            review_target=evidence.reviewed_head_sha,
        )
    _require_matching_diff(request, evidence, head_sha)
    digest, counts = _judgments(request, forge, to_review_acquisition_result(evidence))
    return _local_pass_summary(evidence, head_sha, digest, counts)


def _require_review_head(head_sha: str | None, pr_head: str | None) -> str:
    if (
        not head_sha
        or not re.fullmatch(r"[0-9a-f]{40}", head_sha)
        or pr_head != head_sha
    ):
        raise _head_mismatch(pr_head=pr_head, local_head=head_sha, review_target=None)
    return head_sha


def _store_review_snapshot(
    snapshot: dict[str, Any] | None,
    summary: ReviewSummary,
    binding: dict[str, Any],
    *,
    verified_head_sha: str | None = None,
) -> ReviewSummary:
    if snapshot is not None:
        snapshot.update(
            summary=summary.to_dict(), snapshot_digest=stable_digest(binding)
        )
        if verified_head_sha is not None:
            snapshot["verified_head_sha"] = verified_head_sha
    return summary


def _verify_bot_review(
    request: CompleteRequest,
    forge: ReviewEvidenceForge,
    state: dict[str, Any],
    pr_head: str | None,
    bound: str,
) -> tuple[ReviewSummary, dict[str, Any], str | None]:
    payload = request.payload
    assert isinstance(payload, DonePayload)
    followup = payload.post_limit_followup
    post_limit = followup is not None
    result = _acquire(
        state, payload.reviewer or "", pr_head, local_head=bound, post_limit=post_limit
    )
    if post_limit:
        assert followup is not None
        _verify_ancestor(
            request.worktree_root or Path.cwd(), result["review_target_sha"], bound
        )
        _FollowUps(forge, frozenset({request.issue_number, payload.pr})).verify(
            f"#{followup}", source="post-limit-followup"
        )
    digest, counts = _judgments(request, forge, result)
    summary = ReviewSummary(
        bot=payload.reviewer,
        rounds=result["round"],
        verdict="pass",
        reviewed_head_sha=result["review_target_sha"],
        review_target_sha_source=result["review_target_sha_source"],
        judgment_digest=digest,
        judgment_counts=counts,
        post_limit_followup_issue=followup,
    )
    binding = _review_binding(
        result,
        verified_head_sha=bound if post_limit else None,
        post_limit_followup=followup,
    )
    return summary, binding, (bound if post_limit else None)


def verify_review_evidence(
    request: CompleteRequest,
    forge: ReviewEvidenceForge,
    pr: Any,
    head_sha: str | None,
    *,
    snapshot: dict[str, Any] | None = None,
) -> ReviewSummary:
    """Only fresh acquisition plus a complete judgment table can produce pass."""
    payload = request.payload
    assert isinstance(payload, DonePayload)
    if payload.local_review_evidence is not None:
        if payload.post_limit_followup is not None:
            raise _invalid(
                "--post-limit-followup cannot be combined with --local-review-evidence"
            )
        bound = _require_review_head(head_sha, pr.head_sha)
        summary, binding = _verify_local_review_evidence(request, forge, pr, bound)
        return _store_review_snapshot(snapshot, summary, binding)
    reviewer = payload.reviewer
    if reviewer not in {"claude", "codex", "skip"}:
        raise _invalid("--reviewer is required for done")
    if reviewer == "skip" and payload.post_limit_followup is not None:
        raise _invalid("--post-limit-followup cannot be combined with --reviewer skip")
    bound = _require_review_head(head_sha, pr.head_sha)
    state = _fetch(forge, payload.pr, reviewer)
    if reviewer == "skip":
        summary, binding = _verify_skip_reviewer(state, bound)
        return _store_review_snapshot(snapshot, summary, binding)
    summary, binding, verified = _verify_bot_review(
        request, forge, state, pr.head_sha, bound
    )
    return _store_review_snapshot(
        snapshot, summary, binding, verified_head_sha=verified
    )
