"""Pure integration-attempt state models, marker codecs, and selection logic."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any

from orchestune.forge import Forge
from orchestune.models import sanitize_marker_summary
from orchestune.pr_link_notice_trust import TrustContext
from orchestune.review.semantic_gate import (
    TERMINAL_PASSED_PHASES,
    ChildSourceRef,
    IntegrationAttemptIdentity,
    SemanticReviewHumanOverrideV1,
    SemanticReviewPhase,
    SemanticReviewStateV1,
    normalize_child_sources,
    restore_latest_human_override,
)
from orchestune.review.semantic_records import compute_invalidation_key

_WRITE_PERMISSIONS = frozenset({"admin", "maintain", "write"})
_HUMAN_OVERRIDE_MARKER = "orchestune:semantic-review-override:v1"
_REMOTE_CI_MARKER_RE = re.compile(
    r"<!--\s*orchestune-remote-ci-state:v1\s+(\{.*?\})\s*-->"
)


@dataclass(frozen=True)
class RemoteCiAttemptStateV1:
    attempt_id: str
    parent_issue_number: int
    pr_number: int
    base_sha: str
    head_sha: str
    child_sources: tuple[ChildSourceRef, ...]
    started_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt_id": self.attempt_id,
            "parent_issue_number": self.parent_issue_number,
            "pr_number": self.pr_number,
            "base_sha": self.base_sha,
            "head_sha": self.head_sha,
            "child_sources": [
                {
                    "issue_number": c.issue_number,
                    "subtask_id": c.subtask_id,
                    "source_sha": c.source_sha,
                }
                for c in self.child_sources
            ],
            "started_at": self.started_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RemoteCiAttemptStateV1:
        raw_children = data.get("child_sources")
        if not isinstance(raw_children, list):
            raise ValueError("remote ci state child_sources must be a list")
        children = normalize_child_sources(
            [
                ChildSourceRef(
                    int(item["issue_number"]),
                    str(item["subtask_id"]),
                    str(item["source_sha"]),
                )
                for item in raw_children
            ]
        )
        return cls(
            attempt_id=str(data["attempt_id"]),
            parent_issue_number=int(data["parent_issue_number"]),
            pr_number=int(data["pr_number"]),
            base_sha=str(data["base_sha"]),
            head_sha=str(data["head_sha"]),
            child_sources=children,
            started_at=str(data["started_at"]),
        )


def format_remote_ci_state_marker(state: RemoteCiAttemptStateV1) -> str:
    head = sanitize_marker_summary(state.head_sha[:12])
    tasks = (
        sanitize_marker_summary(", ".join(c.subtask_id for c in state.child_sources))
        or "none"
    )
    summary = (
        f"⏳ Orchestune remote CI state: parent=#{state.parent_issue_number}, "
        f"head={head} (tasks={tasks})"
    )
    payload = json.dumps(state.to_dict(), sort_keys=True, separators=(",", ":"))
    payload = payload.replace("<", "\\u003c").replace(">", "\\u003e")
    return f"{summary}\n<!-- orchestune-remote-ci-state:v1 {payload} -->"


def restore_latest_remote_ci_state(
    bodies: Sequence[str],
) -> RemoteCiAttemptStateV1 | None:
    for body in reversed(bodies):
        matches = _REMOTE_CI_MARKER_RE.findall(body)
        if not matches:
            continue
        data = json.loads(matches[-1])
        if not isinstance(data, dict):
            raise ValueError("remote ci state payload must be an object")
        return RemoteCiAttemptStateV1.from_dict(data)
    return None


@dataclass(frozen=True)
class OpenAttempt:
    pr_number: int
    temp_branch: str
    base_branch: str
    head_sha: str
    state: SemanticReviewStateV1 | None = None
    override: SemanticReviewHumanOverrideV1 | None = None
    state_error: str | None = None
    remote_ci_state: RemoteCiAttemptStateV1 | None = None


@dataclass(frozen=True)
class AttemptSelection:
    children: tuple[ChildSourceRef, ...]
    deferred: tuple[ChildSourceRef, ...] = ()
    reusable: OpenAttempt | None = None
    invalidated: tuple[OpenAttempt, ...] = ()
    fail_closed: bool = False


class PublishStatus(StrEnum):
    CREATED = "created"
    ADOPTED = "adopted"
    BLOCKED = "blocked"
    FAILED = "failed"


@dataclass(frozen=True)
class PublishResult:
    status: PublishStatus
    remote_head_sha: str | None = None
    detail: str = ""

    @property
    def published(self) -> bool:
        return self.status in {PublishStatus.CREATED, PublishStatus.ADOPTED}


@dataclass(frozen=True)
class ParentPublishResult:
    handled: bool
    pushed: bool
    detail: str = ""


def trusted_state_authors(forge: Forge, trust: TrustContext) -> frozenset[str]:
    del forge
    trusted: set[str] = set()
    identity = trust.get_self_identity()
    if identity:
        trusted.add(identity.casefold())
    configured = trust.get_trusted_collaborators()
    if configured:
        trusted.update(
            author.casefold()
            for author in configured
            if author.casefold().endswith("[bot]")
        )
    return frozenset(trusted)


def _comment_body(comment: dict[str, object]) -> str | None:
    body = comment.get("body")
    return body if isinstance(body, str) else None


def _state_bodies(
    comments: Sequence[dict[str, object]], trust: TrustContext, trusted: frozenset[str]
) -> list[str]:
    bodies: list[str] = []
    for comment in comments:
        author = trust.extract_author(comment)
        body = _comment_body(comment)
        if author and body and author.casefold() in trusted:
            bodies.append(body)
    return bodies


def _human_override_bodies(
    forge: Forge, comments: Sequence[dict[str, object]], trust: TrustContext
) -> list[tuple[str, str]]:
    bodies: list[tuple[str, str]] = []
    for comment in comments:
        author = trust.extract_author(comment)
        body = _comment_body(comment)
        if (
            not author
            or not body
            or author.casefold().endswith("[bot]")
            or _HUMAN_OVERRIDE_MARKER not in body
        ):
            continue
        if forge.get_actor_permission(author).casefold() in _WRITE_PERMISSIONS:
            bodies.append((body, author))
    return bodies


def _restore_override(
    forge: Forge,
    comments: Sequence[dict[str, object]],
    trust: TrustContext,
    state: SemanticReviewStateV1,
) -> SemanticReviewHumanOverrideV1 | None:
    candidates = _human_override_bodies(forge, comments, trust)
    for index in range(len(candidates) - 1, -1, -1):
        body, actor = candidates[index]
        override = restore_latest_human_override(
            [body], attempt_id=state.attempt_id, head_sha=state.head_sha
        )
        if override is not None:
            return replace(override, actor=actor)
    return None


IDENTITY_MISMATCH_ERROR = "semantic state attempt identity does not match the PR branch"
PR_PARENT_MISMATCH_ERROR = "semantic state PR or parent binding does not match"
HEAD_MOVED_ERROR = "semantic state head does not match the PR head"


def classify_binding_error(error: str | None) -> str | None:
    """Classify a `_state_binding_error` message for recovery routing."""
    if error is None:
        return None
    if error == HEAD_MOVED_ERROR:
        return "head_moved"
    if error == IDENTITY_MISMATCH_ERROR:
        return "identity_mismatch"
    if error == PR_PARENT_MISMATCH_ERROR:
        return "pr_parent_mismatch"
    return "other"


def classify_attempt_recovery(attempt: OpenAttempt) -> str:
    """Classify one open attempt for shared preflight/prepare recovery routing."""
    if attempt.state_error:
        return classify_binding_error(attempt.state_error) or "other"
    if attempt.state is None and attempt.remote_ci_state is not None:
        return "remote_ci_only"
    if (
        attempt.state is not None
        and attempt.state.phase is SemanticReviewPhase.INVALIDATED
    ):
        return "invalidated"
    return "active"


def derive_successor_identity(
    predecessor_state: SemanticReviewStateV1,
    *,
    observed_head_sha: str,
    reason: str,
    base_sha: str | None = None,
    child_sources: Sequence[ChildSourceRef] | None = None,
) -> IntegrationAttemptIdentity:
    """Derive a deterministic successor identity from a confirmed INVALIDATED state."""
    if predecessor_state.phase is not SemanticReviewPhase.INVALIDATED:
        raise ValueError(
            "successor identity requires a confirmed INVALIDATED predecessor state"
        )
    if predecessor_state.pr_number is None or predecessor_state.pr_number < 1:
        raise ValueError("predecessor state must be bound to a valid PR number")
    inv_key = compute_invalidation_key(
        attempt_id=predecessor_state.attempt_id,
        pr_number=predecessor_state.pr_number,
        old_head_sha=predecessor_state.head_sha,
        observed_head_sha=observed_head_sha,
        state_revision=predecessor_state.state_revision,
        reason=reason,
    )
    return IntegrationAttemptIdentity.create(
        predecessor_state.parent_issue_number,
        base_sha if base_sha is not None else predecessor_state.base_sha,
        child_sources if child_sources is not None else predecessor_state.child_sources,
        predecessor_invalidation_key=inv_key,
    )


def _state_binding_error(
    state: SemanticReviewStateV1, pr_number: int, parent: int, branch: str, head: str
) -> str | None:
    identity = IntegrationAttemptIdentity.create(
        state.parent_issue_number, state.base_sha, state.child_sources
    )
    if state.attempt_id != identity.attempt_id or branch != identity.temp_branch:
        return IDENTITY_MISMATCH_ERROR
    if state.pr_number != pr_number or state.parent_issue_number != parent:
        return PR_PARENT_MISMATCH_ERROR
    if head and state.head_sha != head:
        return HEAD_MOVED_ERROR
    return None


def _remote_state_binding_error(
    rstate: RemoteCiAttemptStateV1, pr_number: int, parent: int, branch: str, head: str
) -> str | None:
    identity = IntegrationAttemptIdentity.create(
        rstate.parent_issue_number, rstate.base_sha, rstate.child_sources
    )
    if rstate.attempt_id != identity.attempt_id or branch != identity.temp_branch:
        return "remote ci state attempt identity does not match the PR branch"
    if rstate.pr_number != pr_number or rstate.parent_issue_number != parent:
        return "remote ci state PR or parent binding does not match"
    if head and rstate.head_sha != head:
        return "remote ci state head does not match the PR head"
    return None


def _attempt_matches(
    attempt: OpenAttempt,
    base_sha: str,
    children: tuple[ChildSourceRef, ...],
    recover_published: bool,
    *,
    allow_remote_ci: bool = True,
) -> bool:
    available = {child.key() for child in children}
    state = attempt.state
    if state is not None:
        if state.phase is SemanticReviewPhase.INVALIDATED:
            return False
        matching_base = state.base_sha == base_sha or (
            recover_published
            and state.phase in TERMINAL_PASSED_PHASES
            and state.head_sha == base_sha
        )
        return matching_base and all(
            child.key() in available for child in state.child_sources
        )
    rstate = attempt.remote_ci_state
    if rstate is None or not allow_remote_ci:
        return False
    return rstate.base_sha == base_sha and all(
        child.key() in available for child in rstate.child_sources
    )


def select_attempt_children(
    open_attempts: Sequence[OpenAttempt],
    base_sha: str,
    done_children: Sequence[ChildSourceRef],
    *,
    recover_published: bool = False,
    allow_remote_ci: bool = True,
) -> AttemptSelection:
    """Freeze the children of one matching attempt and defer later arrivals."""
    children = normalize_child_sources(done_children)
    broken = tuple(attempt for attempt in open_attempts if attempt.state_error)
    if broken:
        return AttemptSelection(children, fail_closed=True)
    matches = tuple(
        attempt
        for attempt in open_attempts
        if _attempt_matches(
            attempt,
            base_sha,
            children,
            recover_published,
            allow_remote_ci=allow_remote_ci,
        )
    )
    if len(matches) > 1:
        return AttemptSelection(children, fail_closed=True)
    invalidated = tuple(
        attempt
        for attempt in open_attempts
        if attempt not in matches
        and (
            (
                attempt.state is not None
                and attempt.state.phase is not SemanticReviewPhase.INVALIDATED
            )
            or attempt.remote_ci_state is not None
        )
    )
    if not matches:
        return AttemptSelection(children, invalidated=invalidated)
    matched = matches[0]
    if matched.state is not None:
        frozen = matched.state.child_sources
    else:
        assert matched.remote_ci_state is not None
        frozen = matched.remote_ci_state.child_sources
    frozen_keys = {child.key() for child in frozen}
    deferred = tuple(child for child in children if child.key() not in frozen_keys)
    return AttemptSelection(frozen, deferred, matches[0], invalidated)


def build_attempt_identity(
    parent_issue_number: int,
    base_sha: str,
    child_sources: Sequence[ChildSourceRef],
    *,
    predecessor_invalidation_key: str | None = None,
) -> IntegrationAttemptIdentity:
    return IntegrationAttemptIdentity.create(
        parent_issue_number,
        base_sha,
        child_sources,
        predecessor_invalidation_key=predecessor_invalidation_key,
    )


def _semantic_finalization_exempt(ctx: Any) -> bool:
    return ctx.config.semantic_review_mode in {"off", "advisory"}


def _reject_finalization_identity(
    ctx: Any,
    *,
    read_head: Callable[[], str] | None = None,
) -> str | None:
    identity = ctx.attempt_identity
    state = ctx.semantic_review_state
    if identity is None:
        exempt = _semantic_finalization_exempt(ctx)
        return None if exempt else "integration attempt identity is missing"
    if state is None:
        exempt = _semantic_finalization_exempt(ctx)
        return None if exempt else "semantic review state is missing"
    if state.phase not in TERMINAL_PASSED_PHASES:
        return f"semantic review phase is not passed: {state.phase.value}"
    if (
        not identity.matches_state(state)
        or identity.child_sources != state.child_sources
    ):
        return "semantic review state does not match the integration identity"
    if state.pr_number != ctx.integration_pr_number:
        return "semantic review state does not match the integration PR"
    if state.ci_verified_sha != state.head_sha:
        return "semantic review head lacks matching CI evidence"
    if read_head is not None:
        current = read_head()
        if current and current != state.head_sha:
            return "checked out integration head differs from semantic review state"
    return None


def _reject_skipped_review(ctx: Any, state: Any) -> str | None:
    if state.phase is SemanticReviewPhase.SKIPPED_BY_HUMAN:
        if ctx.config.semantic_review_mode != "off":
            override = ctx.semantic_review_override
            if override is None or override.attempt_id != state.attempt_id:
                return "human override evidence is missing"
            if override.head_sha != state.head_sha:
                return "human override does not match the passed head"
    return None


__all__ = [
    "AttemptSelection",
    "OpenAttempt",
    "ParentPublishResult",
    "PublishResult",
    "PublishStatus",
    "RemoteCiAttemptStateV1",
    "_attempt_matches",
    "_comment_body",
    "_human_override_bodies",
    "_reject_finalization_identity",
    "_reject_skipped_review",
    "_remote_state_binding_error",
    "_restore_override",
    "_semantic_finalization_exempt",
    "_state_binding_error",
    "_state_bodies",
    "build_attempt_identity",
    "format_remote_ci_state_marker",
    "restore_latest_remote_ci_state",
    "select_attempt_children",
    "trusted_state_authors",
]


@dataclass(frozen=True)
class CrossEpicValidationMetadata:
    """Optional C5a validation generation and classification attached to an attempt."""

    validation_generation: int
    stale_classification: str
    classification_reasons: tuple[str, ...]
    expected_set_digest: str
    comparison_input_digest: str
    candidate_id: str


def check_validation_generation_compat(
    stored: CrossEpicValidationMetadata | None,
    *,
    expected_generation: int,
    expected_candidate_id: str,
    expected_set_digest: str,
    comparison_input_digest: str,
) -> tuple[bool, str | None]:
    """Fail closed if a restored attempt's validation generation/digest drifts."""
    if stored is None:
        return False, "validation_metadata_missing"
    if stored.validation_generation != expected_generation:
        return False, "validation_generation_mismatch"
    if stored.candidate_id != expected_candidate_id:
        return False, "candidate_id_mismatch"
    if stored.expected_set_digest != expected_set_digest:
        return False, "expected_set_digest_mismatch"
    if stored.comparison_input_digest != comparison_input_digest:
        return False, "comparison_input_digest_mismatch"
    return True, None
