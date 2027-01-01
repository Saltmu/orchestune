"""Collect read-only parent-scoped internal evidence for external-lock scans (#2691)."""

from __future__ import annotations

import logging
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from orchestune.branch_naming import build_task_branch_name
from orchestune.forge import Forge
from orchestune.integrator.attempt_state import (
    RemoteCiAttemptStateV1,
    restore_latest_remote_ci_state,
    trusted_state_authors,
)
from orchestune.issue_parsing import parse_task_from_issue
from orchestune.labels import StatusLabel
from orchestune.lock_contracts import (
    MANAGED_REF_KIND_INTEGRATION_TEMP,
    MANAGED_REF_KIND_PARENT_FINAL,
    MANAGED_REF_KIND_SEMANTIC_FIX,
    MANAGED_REF_KIND_SIBLING_TASK,
    ParentManagedLockEvidence,
    ParentManagedRefDiagnostic,
    ParentManagedRefEvidence,
    is_valid_commit_sha,
)
from orchestune.models import PrRecord
from orchestune.pr_link_notice_trust import TrustContext
from orchestune.review.semantic_records import (
    IN_FLIGHT_OPERATION_STATUSES,
    IntegrationAttemptIdentity,
    SemanticReviewPhase,
    SemanticReviewStateV1,
    parse_semantic_fix_result_marker,
    parse_semantic_review_state_marker,
    restore_latest_semantic_review_state,
    semantic_fix_output_branch,
)
from orchestune.task_metadata import TaskMetadata

logger = logging.getLogger(__name__)

_SEMANTIC_FIX_PREFIX = "integration/semantic-fix/"
_TASK_BRANCH_ISSUE_RE = re.compile(r"^task/issue-(\d+)-")
_DEFAULT_REPO_ID = "local"


@dataclass
class _EvidenceAccumulator:
    """Mutable cycle-local collector converted to frozen evidence before returning."""

    repository_id: str
    forge: Forge
    open_prs: tuple[PrRecord, ...]
    observed_branches: frozenset[str]
    observed_ref_shas: Mapping[str, str]
    active_branches: frozenset[str]
    completed_issue_numbers: frozenset[int]
    default_base: str
    merged_tip_cache: dict[tuple[str, str], str | None] = field(default_factory=dict)
    refs: dict[tuple[str, int, str], ParentManagedRefEvidence] = field(
        default_factory=dict
    )
    prs_map: dict[tuple[str, int, int], ParentManagedRefEvidence] = field(
        default_factory=dict
    )
    ambiguous_refs: set[tuple[str, int, str]] = field(default_factory=set)
    diagnostics: list[ParentManagedRefDiagnostic] = field(default_factory=list)
    verified_fix_branches: set[str] = field(default_factory=set)
    _trust: TrustContext | None = None
    _trusted_authors: frozenset[str] | None = None
    _closed_prs_cache: list[PrRecord] | None = None
    _issue_cache: dict[int, TaskMetadata | None] = field(default_factory=dict)

    def diag(
        self, parent: int, target: str, kind: str, reason: str, detail: str = ""
    ) -> None:
        self.diagnostics.append(
            ParentManagedRefDiagnostic(
                self.repository_id, parent, target, kind, reason, detail
            )
        )

    def add_ref(self, ev: ParentManagedRefEvidence) -> bool:
        key = (ev.repository_id, ev.parent_issue_number, ev.ref_name)
        if key in self.ambiguous_refs:
            return False
        existing = self.refs.get(key)
        if existing is not None and (
            existing.head_sha.lower() != ev.head_sha.lower()
            or existing.attempt_id != ev.attempt_id
            or existing.source_issue_number != ev.source_issue_number
        ):
            self.refs.pop(key, None)
            self.ambiguous_refs.add(key)
            self.diag(ev.parent_issue_number, ev.ref_name, ev.kind, "ambiguous_owner")
            return False
        self.refs[key] = ev
        return True

    def add_pr(self, ev: ParentManagedRefEvidence) -> None:
        if ev.pr_number is not None:
            self.prs_map[(ev.repository_id, ev.parent_issue_number, ev.pr_number)] = ev

    def trusted_context(self) -> tuple[TrustContext, frozenset[str]]:
        if self._trust is None:
            self._trust = TrustContext(self.forge)
            self._trusted_authors = trusted_state_authors(self.forge, self._trust)
        return self._trust, self._trusted_authors or frozenset()

    def merged_tip_sha(self, branch: str, base: str) -> str | None:
        key = (branch, base)
        if key not in self.merged_tip_cache:
            self.merged_tip_cache[key] = None
            try:
                sha = self.forge.get_current_branch_tip_sha_if_merged_into(branch, base)
            except Exception as error:  # noqa: BLE001 - boundary: fail closed on lookup error
                logger.warning("parent lock containment lookup failed: %s", error)
                return None
            if is_valid_commit_sha(sha):
                self.merged_tip_cache[key] = str(sha).lower()
        return self.merged_tip_cache[key]

    def closed_prs(self) -> list[PrRecord]:
        if self._closed_prs_cache is None:
            try:
                self._closed_prs_cache = list(self.forge.list_prs(state="closed"))
            except Exception as error:  # noqa: BLE001 - boundary: fail closed on lookup error
                logger.warning("parent lock closed-PR lookup failed: %s", error)
                self._closed_prs_cache = []
        return self._closed_prs_cache

    def lookup_task(self, issue_number: int) -> TaskMetadata | None:
        if issue_number not in self._issue_cache:
            self._issue_cache[issue_number] = None
            try:
                issue = self.forge.get_issue(issue_number)
            except Exception as error:  # noqa: BLE001 - boundary: fail closed on lookup error
                logger.warning(
                    "parent lock sibling #%d lookup failed: %s", issue_number, error
                )
                return None
            if issue is not None:
                self._issue_cache[issue_number] = parse_task_from_issue(issue)
        return self._issue_cache[issue_number]


def _resolve_repository_id(forge: Forge | None) -> str:
    if forge is not None:
        getter = getattr(forge, "get_repository_slug", None)
        if callable(getter):
            try:
                slug = getter()
            except Exception:  # noqa: BLE001 - boundary: fallback when slug lookup fails
                slug = None
            if isinstance(slug, str) and slug.strip():
                return slug.strip()
    return _DEFAULT_REPO_ID


def _trusted_comment_bodies(
    comments: Sequence[dict[str, Any]],
    trust: TrustContext,
    trusted_authors: frozenset[str],
) -> list[str]:
    return [
        body
        for comment in comments
        if (author := trust.extract_author(comment))
        and isinstance(body := comment.get("body"), str)
        and author.casefold() in trusted_authors
    ]


def _parent_final_pr_candidates(
    acc: _EvidenceAccumulator, parent: int, parent_branch: str
) -> list[PrRecord]:
    same_repo: list[PrRecord] = []
    for pr in acc.open_prs:
        if pr.head_ref != parent_branch or pr.base_ref != acc.default_base:
            continue
        if pr.is_cross_repository is not False:
            acc.diag(
                parent,
                f"#{pr.number}",
                MANAGED_REF_KIND_PARENT_FINAL,
                "cross_repository_pr",
            )
            continue
        same_repo.append(pr)
    return same_repo


def _collect_parent_final_pr(acc: _EvidenceAccumulator, parent: int) -> None:
    parent_branch = f"parent/issue-{parent}"
    same_repo = _parent_final_pr_candidates(acc, parent, parent_branch)
    if len(same_repo) > 1:
        for pr in same_repo:
            acc.diag(
                parent,
                f"#{pr.number}",
                MANAGED_REF_KIND_PARENT_FINAL,
                "ambiguous_owner",
            )
        return
    if not same_repo:
        return
    pr = same_repo[0]
    if not is_valid_commit_sha(pr.head_sha):
        acc.diag(
            parent, f"#{pr.number}", MANAGED_REF_KIND_PARENT_FINAL, "missing_head_sha"
        )
        return
    pr_sha = pr.head_sha.lower()
    observed = acc.observed_ref_shas.get(parent_branch, "").lower()
    if observed and observed != pr_sha:
        acc.diag(
            parent,
            f"#{pr.number}",
            MANAGED_REF_KIND_PARENT_FINAL,
            "head_sha_mismatch",
            detail=f"pr_sha={pr_sha} ref_sha={observed}",
        )
        return
    acc.add_pr(
        ParentManagedRefEvidence(
            acc.repository_id,
            parent,
            parent_branch,
            MANAGED_REF_KIND_PARENT_FINAL,
            pr_sha,
            pr_number=pr.number,
            base_ref=pr.base_ref,
        )
    )


def _gather_attempt_prs(
    acc: _EvidenceAccumulator,
    parent: int,
    observed_temps: Sequence[str],
    observed_fixes: Sequence[str],
) -> list[PrRecord]:
    temp_prefix = f"integration/temp-parent-issue-{parent}-"
    parent_base = f"parent/issue-{parent}"
    by_number: dict[int, PrRecord] = {}

    def _consider(pr: PrRecord) -> None:
        if not pr.head_ref.startswith(temp_prefix) or pr.base_ref != parent_base:
            return
        if pr.is_cross_repository is not False:
            acc.diag(
                parent,
                f"#{pr.number}",
                MANAGED_REF_KIND_INTEGRATION_TEMP,
                "cross_repository_pr",
            )
            return
        by_number[pr.number] = pr

    for pr in acc.open_prs:
        _consider(pr)
    covered = {pr.head_ref for pr in by_number.values()}
    for branch in observed_temps:
        if branch in covered:
            continue
        try:
            found = acc.forge.list_prs(state="all", head=branch)
        except Exception as error:  # noqa: BLE001 - boundary: fail closed on lookup error
            logger.warning("parent lock attempt PR lookup failed: %s", error)
            continue
        for pr in found:
            if pr.head_ref == branch:
                _consider(pr)
    covered_ids = {pr.head_ref[len(temp_prefix) :] for pr in by_number.values()}
    if any(
        b[len(_SEMANTIC_FIX_PREFIX) :].split("-", 1)[0] not in covered_ids
        for b in observed_fixes
    ):
        for pr in acc.closed_prs():
            _consider(pr)
    return sorted(by_number.values(), key=lambda pr: pr.number)


def _verify_attempt_state(
    bodies: Sequence[str], parent: int, pr: PrRecord
) -> tuple[SemanticReviewStateV1 | RemoteCiAttemptStateV1 | None, str | None]:
    try:
        state: SemanticReviewStateV1 | RemoteCiAttemptStateV1 | None = (
            restore_latest_semantic_review_state(bodies)
            or restore_latest_remote_ci_state(bodies)
        )
    except (ValueError, KeyError, TypeError) as error:
        return None, str(error)
    if state is None:
        return None, "missing trusted attempt state"
    try:
        identity = IntegrationAttemptIdentity.create(
            state.parent_issue_number, state.base_sha, state.child_sources
        )
    except ValueError as error:
        return None, str(error)
    if (
        state.parent_issue_number != parent
        or state.pr_number != pr.number
        or state.attempt_id != identity.attempt_id
        or pr.head_ref != identity.temp_branch
    ):
        return None, "attempt identity does not match PR/parent"
    return state, None


def _extract_semantic_fix_outputs(
    attempt_id: str, bodies: Sequence[str]
) -> tuple[dict[str, str], set[str]]:
    op_shas: dict[str, str] = {}
    conflicted: set[str] = set()

    def _record(op_id: str, sha: str) -> None:
        low = sha.lower()
        prev = op_shas.get(op_id)
        if prev is not None and prev != low:
            conflicted.add(op_id)
            op_shas.pop(op_id, None)
        elif op_id not in conflicted:
            op_shas[op_id] = low

    for body in bodies:
        try:
            fix = parse_semantic_fix_result_marker(body)
        except ValueError:
            fix = None
        if (
            fix is not None
            and fix.attempt_id == attempt_id
            and fix.status == "completed"
            and is_valid_commit_sha(fix.output_sha)
        ):
            _record(fix.operation_id, str(fix.output_sha))
        try:
            st = parse_semantic_review_state_marker(body)
        except ValueError:
            st = None
        if (
            st is not None
            and st.attempt_id == attempt_id
            and st.operation_id
            and is_valid_commit_sha(st.fix_output_sha)
        ):
            _record(st.operation_id, str(st.fix_output_sha))
    return op_shas, conflicted


def _register_semantic_fix_ref(
    acc: _EvidenceAccumulator,
    parent: int,
    pr_number: int,
    attempt_id: str,
    op_id: str,
    expected_sha: str | None,
) -> None:
    try:
        fix_branch = semantic_fix_output_branch(op_id)
    except ValueError:
        return
    if fix_branch not in acc.observed_branches:
        return
    observed = acc.observed_ref_shas.get(fix_branch, "").lower()
    if not is_valid_commit_sha(observed):
        acc.diag(
            parent, fix_branch, MANAGED_REF_KIND_SEMANTIC_FIX, "missing_observed_tip"
        )
        return
    if expected_sha is not None and observed != expected_sha:
        acc.diag(parent, fix_branch, MANAGED_REF_KIND_SEMANTIC_FIX, "head_sha_mismatch")
        return
    added = acc.add_ref(
        ParentManagedRefEvidence(
            acc.repository_id,
            parent,
            fix_branch,
            MANAGED_REF_KIND_SEMANTIC_FIX,
            expected_sha or observed,
            attempt_id=attempt_id,
            operation_id=op_id,
            pr_number=pr_number,
            base_ref=f"parent/issue-{parent}",
        )
    )
    if added:
        acc.verified_fix_branches.add(fix_branch)
    else:
        acc.verified_fix_branches.discard(fix_branch)


def _collect_semantic_fix_ops(
    acc: _EvidenceAccumulator,
    parent: int,
    pr: PrRecord,
    attempt_id: str,
    bodies: Sequence[str],
    latest_state: SemanticReviewStateV1 | RemoteCiAttemptStateV1,
) -> None:
    op_shas, conflicted = _extract_semantic_fix_outputs(attempt_id, bodies)
    for op_id in sorted(conflicted):
        try:
            target = semantic_fix_output_branch(op_id)
        except ValueError:
            target = op_id
        acc.diag(parent, target, MANAGED_REF_KIND_SEMANTIC_FIX, "ambiguous_owner")
    in_flight = (
        latest_state.operation_id
        if pr.state.upper() == "OPEN"
        and isinstance(latest_state, SemanticReviewStateV1)
        and latest_state.phase is SemanticReviewPhase.FIX_IN_PROGRESS
        and latest_state.operation_id
        and latest_state.operation_status in IN_FLIGHT_OPERATION_STATUSES
        else None
    )
    candidates = (set(op_shas) | ({in_flight} if in_flight else set())) - conflicted
    for op_id in sorted(candidates):
        _register_semantic_fix_ref(
            acc, parent, pr.number, attempt_id, op_id, op_shas.get(op_id)
        )


def _verify_attempt_pr_head(
    acc: _EvidenceAccumulator,
    parent: int,
    pr: PrRecord,
    state: SemanticReviewStateV1 | RemoteCiAttemptStateV1,
) -> str | None:
    if not is_valid_commit_sha(pr.head_sha):
        acc.diag(
            parent,
            f"#{pr.number}",
            MANAGED_REF_KIND_INTEGRATION_TEMP,
            "missing_head_sha",
        )
        return None
    pr_sha = pr.head_sha.lower()
    recorded_sha = state.head_sha.lower()
    if pr.state.upper() == "OPEN":
        if pr_sha != recorded_sha:
            acc.diag(
                parent,
                f"#{pr.number}",
                MANAGED_REF_KIND_INTEGRATION_TEMP,
                "head_sha_mismatch",
            )
            return None
        return recorded_sha
    if pr_sha == recorded_sha:
        return recorded_sha
    if acc.merged_tip_sha(pr.head_ref, f"parent/issue-{parent}") == pr_sha:
        return pr_sha
    acc.diag(
        parent, pr.head_ref, MANAGED_REF_KIND_INTEGRATION_TEMP, "head_sha_mismatch"
    )
    return None


def _read_trusted_attempt_bodies(
    acc: _EvidenceAccumulator,
    parent: int,
    pr: PrRecord,
    trust: TrustContext,
    trusted_authors: frozenset[str],
) -> list[str] | None:
    try:
        comments = acc.forge.list_pr_comments(pr.number)
    except Exception as error:  # noqa: BLE001 - boundary: fail closed on lookup error
        logger.warning(
            "parent lock comment lookup failed for PR #%d: %s", pr.number, error
        )
        acc.diag(
            parent,
            f"#{pr.number}",
            MANAGED_REF_KIND_INTEGRATION_TEMP,
            "unverified_owner",
        )
        return None
    return _trusted_comment_bodies(comments, trust, trusted_authors)


def _process_attempt_pr(
    acc: _EvidenceAccumulator,
    parent: int,
    pr: PrRecord,
    trust: TrustContext,
    trusted_authors: frozenset[str],
) -> str | None:
    bodies = _read_trusted_attempt_bodies(acc, parent, pr, trust, trusted_authors)
    if bodies is None:
        return None
    state, err = _verify_attempt_state(bodies, parent, pr)
    if state is None:
        acc.diag(
            parent,
            f"#{pr.number}",
            MANAGED_REF_KIND_INTEGRATION_TEMP,
            "unverified_owner",
            err or "",
        )
        return None
    _collect_semantic_fix_ops(acc, parent, pr, state.attempt_id, bodies, state)
    effective_sha = _verify_attempt_pr_head(acc, parent, pr, state)
    if effective_sha is None:
        return None
    ref_observed = pr.head_ref in acc.observed_branches
    obs_sha = acc.observed_ref_shas.get(pr.head_ref, "").lower()
    if ref_observed and obs_sha != effective_sha:
        reason = "missing_observed_tip" if not obs_sha else "head_sha_mismatch"
        acc.diag(parent, pr.head_ref, MANAGED_REF_KIND_INTEGRATION_TEMP, reason)
        return None
    ev = ParentManagedRefEvidence(
        acc.repository_id,
        parent,
        pr.head_ref,
        MANAGED_REF_KIND_INTEGRATION_TEMP,
        effective_sha,
        attempt_id=state.attempt_id,
        pr_number=pr.number,
        base_ref=f"parent/issue-{parent}",
    )
    if pr.state.upper() == "OPEN":
        acc.add_pr(ev)
    if ref_observed:
        acc.add_ref(ev)
        return pr.head_ref
    return None


def _collect_integration_attempts(
    acc: _EvidenceAccumulator, parent: int, observed_fixes: Sequence[str]
) -> None:
    temp_prefix = f"integration/temp-parent-issue-{parent}-"
    observed_temps = sorted(
        b for b in acc.observed_branches if b.startswith(temp_prefix)
    )
    candidate_prs = _gather_attempt_prs(acc, parent, observed_temps, observed_fixes)
    trust, trusted_authors = acc.trusted_context()
    verified_temps = {
        head
        for pr in candidate_prs
        if (head := _process_attempt_pr(acc, parent, pr, trust, trusted_authors))
        is not None
    }
    for branch in observed_temps:
        if (
            branch not in verified_temps
            and (acc.repository_id, parent, branch) not in acc.ambiguous_refs
        ):
            acc.diag(
                parent, branch, MANAGED_REF_KIND_INTEGRATION_TEMP, "unverified_owner"
            )


def _sibling_tasks_for_parent(
    acc: _EvidenceAccumulator,
    parent: int,
    tasks: Sequence[TaskMetadata],
    observed_all: Collection[str],
) -> list[TaskMetadata]:
    by_issue: dict[int, TaskMetadata] = {
        t.issue_number: t
        for t in tasks
        if t.parent_number == parent and t.subtask_id.strip()
    }
    known_issues = {t.issue_number for t in tasks}
    for branch in sorted(observed_all):
        match = _TASK_BRANCH_ISSUE_RE.match(branch)
        if match is None:
            continue
        issue_num = int(match.group(1))
        if issue_num in known_issues or issue_num in by_issue:
            continue
        fetched = acc.lookup_task(issue_num)
        if (
            fetched is not None
            and fetched.parent_number == parent
            and fetched.subtask_id.strip()
        ):
            by_issue[issue_num] = fetched
    return sorted(by_issue.values(), key=lambda t: t.issue_number)


def _is_sibling_completed(
    sib: TaskMetadata, completed_issue_numbers: frozenset[int]
) -> bool:
    return (
        StatusLabel.DONE in sib.status_labels
        or StatusLabel.NOT_NEEDED in sib.status_labels
        or sib.issue_number in completed_issue_numbers
        or sib.issue_state.upper() == "CLOSED"
    )


def _record_sibling_prs(
    acc: _EvidenceAccumulator, parent: int, sib: TaskMetadata, branch: str, tip_sha: str
) -> None:
    parent_base = f"parent/issue-{parent}"
    for pr in acc.open_prs:
        if pr.head_ref != branch:
            continue
        if pr.is_cross_repository is not False:
            acc.diag(
                parent,
                f"#{pr.number}",
                MANAGED_REF_KIND_SIBLING_TASK,
                "cross_repository_pr",
            )
        elif pr.base_ref != parent_base or pr.head_sha.lower() != tip_sha:
            acc.diag(
                parent,
                f"#{pr.number}",
                MANAGED_REF_KIND_SIBLING_TASK,
                "head_sha_mismatch",
            )
        else:
            acc.add_pr(
                ParentManagedRefEvidence(
                    acc.repository_id,
                    parent,
                    branch,
                    MANAGED_REF_KIND_SIBLING_TASK,
                    tip_sha,
                    source_issue_number=sib.issue_number,
                    pr_number=pr.number,
                    base_ref=parent_base,
                )
            )


def _collect_sibling_tasks(
    acc: _EvidenceAccumulator, parent: int, tasks: Sequence[TaskMetadata]
) -> None:
    parent_base = f"parent/issue-{parent}"
    observed_all = acc.observed_branches | {pr.head_ref for pr in acc.open_prs}
    by_branch: dict[str, list[TaskMetadata]] = {}
    for sib in _sibling_tasks_for_parent(acc, parent, tasks, observed_all):
        branch = build_task_branch_name(sib.issue_number, sib.subtask_id)
        if branch in observed_all and branch not in acc.active_branches:
            by_branch.setdefault(branch, []).append(sib)
    for branch, group in sorted(by_branch.items()):
        if len(group) > 1:
            acc.diag(parent, branch, MANAGED_REF_KIND_SIBLING_TASK, "ambiguous_owner")
            continue
        sib = group[0]
        if not _is_sibling_completed(sib, acc.completed_issue_numbers):
            acc.diag(
                parent,
                branch,
                MANAGED_REF_KIND_SIBLING_TASK,
                "unmanaged_unmerged_sibling",
            )
            continue
        tip_sha = acc.merged_tip_sha(branch, parent_base)
        if tip_sha is None:
            acc.diag(
                parent,
                branch,
                MANAGED_REF_KIND_SIBLING_TASK,
                "unmerged_completed_sibling",
            )
            continue
        if branch in acc.observed_branches:
            obs = acc.observed_ref_shas.get(branch, "").lower()
            if obs != tip_sha:
                reason = "missing_observed_tip" if not obs else "head_sha_mismatch"
                acc.diag(parent, branch, MANAGED_REF_KIND_SIBLING_TASK, reason)
            else:
                acc.add_ref(
                    ParentManagedRefEvidence(
                        acc.repository_id,
                        parent,
                        branch,
                        MANAGED_REF_KIND_SIBLING_TASK,
                        tip_sha,
                        source_issue_number=sib.issue_number,
                        base_ref=parent_base,
                    )
                )
        _record_sibling_prs(acc, parent, sib, branch, tip_sha)


def _record_unverified_fix_diagnostics(
    acc: _EvidenceAccumulator,
    observed_fixes: Sequence[str],
    parent_issue_number: int | None,
    parents: set[int],
) -> None:
    target_parent = (
        parent_issue_number
        if isinstance(parent_issue_number, int) and parent_issue_number > 0
        else min(parents)
    )
    diagnosed = {
        d.target for d in acc.diagnostics if d.kind == MANAGED_REF_KIND_SEMANTIC_FIX
    }
    for branch in observed_fixes:
        if branch not in acc.verified_fix_branches and branch not in diagnosed:
            acc.diag(
                target_parent, branch, MANAGED_REF_KIND_SEMANTIC_FIX, "unverified_owner"
            )


def _parents_in_scope(
    tasks: Sequence[TaskMetadata], parent_issue_number: int | None
) -> set[int]:
    parents = {
        t.parent_number
        for t in tasks
        if isinstance(t.parent_number, int) and t.parent_number > 0
    }
    if isinstance(parent_issue_number, int) and parent_issue_number > 0:
        parents.add(parent_issue_number)
    return parents


def collect_parent_managed_lock_evidence(
    tasks: Sequence[TaskMetadata],
    prs: Sequence[PrRecord],
    observed_branches: Collection[str],
    observed_ref_shas: Mapping[str, str],
    forge: Forge | None,
    *,
    parent_issue_number: int | None = None,
    completed_issue_numbers: Collection[int] = (),
    active_branches: Collection[str] = (),
    merged_tip_cache: dict[tuple[str, str], str | None] | None = None,
) -> ParentManagedLockEvidence:
    """Collect read-only parent-scoped internal refs/PRs once per dispatch cycle."""
    repo_id = _resolve_repository_id(forge)
    parents = _parents_in_scope(tasks, parent_issue_number)
    if not parents or forge is None:
        return ParentManagedLockEvidence(
            repository_id=repo_id, observed_ref_shas=observed_ref_shas
        )
    acc = _EvidenceAccumulator(
        repository_id=repo_id,
        forge=forge,
        open_prs=tuple(prs),
        observed_branches=frozenset(observed_branches),
        observed_ref_shas={k: v.lower() for k, v in observed_ref_shas.items()},
        active_branches=frozenset(active_branches),
        completed_issue_numbers=frozenset(completed_issue_numbers),
        default_base="main",
        merged_tip_cache={} if merged_tip_cache is None else merged_tip_cache,
    )
    observed_fixes = sorted(
        b for b in acc.observed_branches if b.startswith(_SEMANTIC_FIX_PREFIX)
    )
    for parent in sorted(parents):
        _collect_parent_final_pr(acc, parent)
        _collect_integration_attempts(acc, parent, observed_fixes)
        _collect_sibling_tasks(acc, parent, tasks)
    _record_unverified_fix_diagnostics(
        acc, observed_fixes, parent_issue_number, parents
    )
    return ParentManagedLockEvidence(
        repository_id=repo_id,
        refs=acc.refs,
        prs=acc.prs_map,
        observed_ref_shas=acc.observed_ref_shas,
        diagnostics=tuple(acc.diagnostics),
    )
