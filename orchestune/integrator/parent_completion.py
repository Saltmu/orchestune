"""Parent completion and advisory final acceptance requests.

Only a verified final merge closes the parent; acceptance review never gates it.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import Enum

from orchestune.forge import Forge, GitHubForge
from orchestune.infra.git_cli import (
    MergeProbeResult,
    MergeProbeStatus,
    probe_merge_conflicts,
)
from orchestune.integrator.final_acceptance_review import (
    request_final_acceptance_review,
)
from orchestune.integrator.final_pr_body import collect_child_summaries
from orchestune.integrator.parent_branch_state import (
    VerifiedMergeState,
    is_current_parent_branch_merged,
    is_verified_parent_merge,
)
from orchestune.integrator.pr import (
    ParentFinalPrMigrationError,
    ensure_parent_final_pr,
    load_and_migrate_parent_final_pr,
    mark_parent_final_pr_pending,
)
from orchestune.issue_notice import post_notice_if_changed
from orchestune.issue_parsing import find_children_by_parent
from orchestune.models import IssueRecord, PrRecord

NOTICE_KIND_FINAL_PR_BASE_CONFLICT = "final-pr-base-conflict"


def render_final_pr_base_conflict_notice(
    parent: int, conflicting_files: Sequence[str]
) -> str:
    files_list = "\n".join(f"- `{f}`" for f in conflicting_files)
    return (
        f"親ブランチ `parent/issue-{parent}` と `main` の間にマージ競合が検出されたため、"
        "最終統合PRの作成を保留しました。\n\n"
        f"**競合ファイル:**\n{files_list}\n\n"
        "`main` の最新の変更を親ブランチへマージして競合を解消してください。"
    )


def render_final_pr_base_conflict_resolved_notice(parent: int) -> str:
    return (
        f"親ブランチ `parent/issue-{parent}` と `main` の間のマージ競合が解消されたことを確認しました。"
        "最終統合PRの作成を再開します。"
    )


def _unsafe_parent_final_pr_result(
    parent_issue_number: int, error: ParentFinalPrMigrationError
) -> dict:
    print(
        f"Error: Parent issue #{parent_issue_number} remains unsafe until final "
        f"PR #{error.pr_number} is migrated: {error.error}",
        file=sys.stderr,
    )
    return {
        "status": "unsafe_final_pr",
        "pr_number": error.pr_number,
        "reason": str(error.error),
    }


def _migrate_legacy_final_pr_before_completion(
    parent_issue_number: int, forge: Forge
) -> tuple[dict | None, tuple[PrRecord, ...] | None]:
    """Migrate before child discovery.

    The tuple is the selected PR to reuse when nothing was written. ``None``
    tells the pending marker to read the list again after a successful write.
    """
    try:
        selected, wrote = load_and_migrate_parent_final_pr(
            parent_issue_number, forge=forge
        )
    except ParentFinalPrMigrationError as error:
        return _unsafe_parent_final_pr_result(parent_issue_number, error), None
    if wrote or selected is None:
        return None, None if wrote else ()
    return None, (selected,)


def process_parent_completion(
    parent_issue_number: int,
    apply: bool,
    forge: Forge | None = None,
    *,
    final_acceptance_review: str = "advisory",
    final_acceptance_reviewer: str | None = None,
    expected_generation: str | None = None,
    verified_merge: VerifiedMergeState | None = None,
) -> dict:
    if not apply:
        return {
            "status": "skipped",
            "final_acceptance_review": {
                "status": "skipped_dry_run",
                "reason": "dry_run",
            },
        }
    result = _process_parent_completion(
        parent_issue_number,
        forge or GitHubForge(),
        final_acceptance_review,
        final_acceptance_reviewer,
        expected_generation=expected_generation,
        verified_merge=verified_merge,
    )
    result.setdefault(
        "final_acceptance_review",
        {"status": "not_applicable", "reason": result["status"]},
    )
    return result


def _verified_merge_gate_failure(
    parent_branch: str,
    parent: int,
    forge: Forge,
    expected_generation: str | None,
    verified_merge: VerifiedMergeState | None,
) -> dict | None:
    if expected_generation is None and verified_merge is None:
        return None
    if is_verified_parent_merge(
        parent_branch,
        parent,
        forge,
        expected_generation=expected_generation or "",
        verified_merge=verified_merge,
    ):
        return None
    return {
        "status": "merge_unverified",
        "parent_issue_number": parent,
        "expected_generation": expected_generation,
        "merge_state": verified_merge.state if verified_merge is not None else None,
    }


def _process_parent_completion(
    parent: int,
    forge: Forge,
    mode: str,
    reviewer: str | None,
    *,
    expected_generation: str | None = None,
    verified_merge: VerifiedMergeState | None = None,
) -> dict:
    unsafe_result, open_prs = _migrate_legacy_final_pr_before_completion(parent, forge)
    if unsafe_result is not None:
        return unsafe_result
    discovered = find_children_by_parent(forge, parent).issues
    children = sorted(
        {
            child.number: child for child in discovered if child.number != parent
        }.values(),
        key=lambda child: child.number,
    )
    # Reopened/added children take precedence over historical merged-PR records.
    open_children = [child.number for child in children if child.state != "CLOSED"]
    if open_children:
        mark_parent_final_pr_pending(parent, children, forge, open_prs=open_prs)
        return {"status": "waiting_on_children", "open_children": open_children}
    parent_branch = f"parent/issue-{parent}"
    if is_current_parent_branch_merged(parent_branch, parent, forge):
        failure = _verified_merge_gate_failure(
            parent_branch, parent, forge, expected_generation, verified_merge
        )
        if failure is not None:
            return failure
        return _close_merged_parent(parent, forge)
    if children:
        return _prepare_final_pr(
            parent, children, forge, mode, reviewer, open_prs=open_prs
        )
    return {
        "status": "waiting_on_children",
        "open_children": [],
        "final_acceptance_review": {
            "status": "not_applicable",
            "reason": "no_children",
        },
    }


def _close_merged_parent(parent: int, forge: Forge) -> dict:
    if forge.get_issue_state(parent) != "OPEN":
        return {"status": "already_closed"}
    forge.close_issue(
        parent,
        "completed",
        comment=(
            f"親ブランチ `parent/issue-{parent}` からmainへの最終PRのマージを"
            "検知したため、このIssueを自動的にクローズしました。"
        ),
    )
    return {"status": "parent_closed", "parent_issue_number": parent}


def _probe_and_notify_final_pr_conflicts(
    parent: int,
    base_branch: str,
    forge: Forge,
) -> tuple[bool, MergeProbeResult]:
    parent_branch = f"parent/issue-{parent}"
    probe = probe_merge_conflicts(base_branch, parent_branch)
    if probe.status == MergeProbeStatus.conflict:
        post_notice_if_changed(
            forge,
            parent,
            NOTICE_KIND_FINAL_PR_BASE_CONFLICT,
            render_final_pr_base_conflict_notice(parent, probe.conflicting_files),
        )
        return False, probe
    if probe.status == MergeProbeStatus.clean:
        post_notice_if_changed(
            forge,
            parent,
            NOTICE_KIND_FINAL_PR_BASE_CONFLICT,
            render_final_pr_base_conflict_resolved_notice(parent),
            update_only=True,
        )
    else:  # unknown
        print(
            f"Warning: probe_merge_conflicts for parent issue #{parent} against "
            f"{base_branch!r} returned unknown: {probe.detail}",
            file=sys.stderr,
        )
    return True, probe


def _run_final_acceptance_review(
    forge: Forge,
    parent: int,
    pr: int | None,
    children: Sequence[IssueRecord],
    summaries: Sequence,
    mode: str,
    reviewer: str | None,
) -> dict:
    if pr is None:
        return {"status": "not_applicable", "reason": "pr_unavailable"}
    if mode == "off":
        return {"status": "skipped_off", "reason": "off"}
    if reviewer not in {"claude", "codex"}:
        return {"status": "reviewer_unresolved", "reason": "reviewer_unresolved"}
    try:
        return request_final_acceptance_review(
            forge=forge,
            parent_issue_number=parent,
            pr_number=pr,
            children=children,
            summaries=summaries,
            reviewer=reviewer,
        )
    except Exception as error:  # noqa: BLE001 - boundary: report advisory review failure without discarding the prepared PR
        # An advisory failure cannot discard the already prepared final PR.
        print(f"Warning: final acceptance review #{pr}: {error}", file=sys.stderr)
        return {"status": "failed", "reason": "request_failed"}


def _prepare_final_pr(
    parent: int,
    children: Sequence[IssueRecord],
    forge: Forge,
    mode: str,
    reviewer: str | None,
    *,
    open_prs: Sequence[PrRecord] | None = None,
) -> dict:
    base_branch = "main"
    can_proceed, probe = _probe_and_notify_final_pr_conflicts(
        parent, base_branch, forge
    )
    if not can_proceed:
        return {
            "status": "final_pr_conflict",
            "conflicting_files": list(probe.conflicting_files),
        }

    summaries = collect_child_summaries(forge, parent, children)
    try:
        pr = ensure_parent_final_pr(
            parent,
            forge=forge,
            children=children,
            summaries=summaries,
            open_prs=open_prs,
        )
    except ParentFinalPrMigrationError as error:
        return _unsafe_parent_final_pr_result(parent, error)
    result = {"status": "final_pr_ready", "pr_number": pr}
    if probe.status == MergeProbeStatus.unknown:
        result["base_merge_probe"] = "unknown"
    review = _run_final_acceptance_review(
        forge, parent, pr, children, summaries, mode, reviewer
    )
    return {**result, "final_acceptance_review": review}


class FinalPrMergeState(str, Enum):
    """Canonical C6b final-PR conditional merge state machine."""

    PR_PREPARED = "PR_PREPARED"
    QUEUE_REQUESTED = "QUEUE_REQUESTED"
    CANDIDATE_READY = "CANDIDATE_READY"
    VALIDATING = "VALIDATING"
    VALIDATED = "VALIDATED"
    MERGE_AUTHORIZED = "MERGE_AUTHORIZED"
    MERGE_PENDING = "MERGE_PENDING"
    INVALIDATED = "INVALIDATED"
    MERGE_UNKNOWN = "MERGE_UNKNOWN"
    MERGED_EVIDENCE_PENDING = "MERGED_EVIDENCE_PENDING"
    MERGED_VERIFIED = "MERGED_VERIFIED"
    HELD = "HELD"


@dataclass(frozen=True, slots=True)
class FinalPrValidationGeneration:
    """Validation generation bound to a single conditional final-PR merge."""

    repo: str
    target_ref: str
    main_sha: str
    pr_head_sha: str
    candidate_id: str
    evidence_digest: str
    expected_set_digest: str
    publication_generation: int
    mechanism: str

    def fingerprint(self) -> str:
        payload = json.dumps(
            {
                "repo": self.repo,
                "target_ref": self.target_ref,
                "main_sha": self.main_sha,
                "pr_head_sha": self.pr_head_sha,
                "candidate_id": self.candidate_id,
                "evidence_digest": self.evidence_digest,
                "expected_set_digest": self.expected_set_digest,
                "publication_generation": self.publication_generation,
                "mechanism": self.mechanism,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class InvalidationBudget:
    """Durable continuous-invalidation budget independent of code-fix retries."""

    lineage_key: str
    count: int
    limit: int
    last_reason: str | None = None
    previous_generation: str | None = None
    current_generation: str | None = None
    updated_at: str | None = None

    def consume(
        self,
        *,
        reason: str,
        previous_generation: str,
        current_generation: str,
        updated_at: str | None = None,
    ) -> tuple[InvalidationBudget, bool]:
        new_count = self.count + 1
        updated = replace(
            self,
            count=new_count,
            last_reason=reason,
            previous_generation=previous_generation,
            current_generation=current_generation,
            updated_at=updated_at or datetime.now(UTC).isoformat(),
        )
        return updated, new_count >= self.limit


@dataclass(frozen=True, slots=True)
class FinalPrMergeRecord:
    """Persisted checkpoint for a final PR's conditional merge lifecycle."""

    pr_number: int
    base_branch: str
    state: FinalPrMergeState
    generation: FinalPrValidationGeneration
    operation_id: str | None = None
    merged_sha: str | None = None
    evidence_verified: bool = False
    hold_reason: str | None = None
    invalidation_budget: InvalidationBudget | None = None


@dataclass(frozen=True, slots=True)
class GuardedMergeContext:
    """Runtime checks evaluated immediately before executing a final-PR merge."""

    target_supported: bool
    current_generation: FinalPrValidationGeneration
    expected_generation_fingerprint: str
    operation_id: str
    capabilities_ok: bool
    required_checks_passed: bool
    queue_lock_held: bool
    max_invalidations: int = 3
    record_store: Callable[[FinalPrMergeRecord], None] | None = None
    reconcile_outcome: str | None = None
    evidence_complete: bool = False


def _persist_merge_record(
    record: FinalPrMergeRecord,
    context: GuardedMergeContext,
) -> FinalPrMergeRecord:
    if context.record_store is not None:
        context.record_store(record)
    return record


def _reconcile_unknown_merge(
    record: FinalPrMergeRecord,
    context: GuardedMergeContext,
) -> FinalPrMergeRecord:
    outcome = context.reconcile_outcome
    if outcome == "merged_verified":
        return _persist_merge_record(
            replace(
                record,
                state=FinalPrMergeState.MERGED_VERIFIED,
                evidence_verified=True,
                hold_reason=None,
            ),
            context,
        )
    if outcome == "merged_evidence_pending":
        return _persist_merge_record(
            replace(
                record,
                state=FinalPrMergeState.MERGED_EVIDENCE_PENDING,
                evidence_verified=False,
                hold_reason=None,
            ),
            context,
        )
    if outcome == "unmerged_invalidated":
        return _persist_merge_record(
            replace(
                record,
                state=FinalPrMergeState.INVALIDATED,
                evidence_verified=False,
                hold_reason=None,
            ),
            context,
        )
    if outcome == "mismatch":
        return _persist_merge_record(
            replace(
                record,
                state=FinalPrMergeState.HELD,
                evidence_verified=False,
                hold_reason="reconciliation_mismatch",
            ),
            context,
        )
    return record


def _check_merge_prerequisites(
    record: FinalPrMergeRecord,
    context: GuardedMergeContext,
) -> FinalPrMergeRecord | None:
    checks = (
        (context.record_store is not None, "record_store_missing"),
        (context.target_supported, "target_environment_not_supported"),
        (context.capabilities_ok, "merge_capabilities_unavailable"),
        (context.queue_lock_held, "queue_lock_lost"),
        (context.required_checks_passed, "required_checks_not_passed"),
    )
    for passed, reason in checks:
        if not passed:
            return _persist_merge_record(
                replace(
                    record,
                    state=FinalPrMergeState.HELD,
                    hold_reason=reason,
                ),
                context,
            )
    return None


def _invalidate_for_generation_change(
    record: FinalPrMergeRecord,
    context: GuardedMergeContext,
) -> FinalPrMergeRecord:
    budget = record.invalidation_budget or InvalidationBudget(
        lineage_key=f"pr-{record.pr_number}-{record.base_branch}",
        count=0,
        limit=context.max_invalidations,
    )
    updated_budget, exhausted = budget.consume(
        reason="validation_generation_changed",
        previous_generation=record.generation.fingerprint(),
        current_generation=context.current_generation.fingerprint(),
    )
    if exhausted:
        return _persist_merge_record(
            replace(
                record,
                state=FinalPrMergeState.HELD,
                hold_reason="invalidation_budget_exhausted",
                invalidation_budget=updated_budget,
            ),
            context,
        )
    return _persist_merge_record(
        replace(
            record,
            state=FinalPrMergeState.INVALIDATED,
            hold_reason=None,
            invalidation_budget=updated_budget,
        ),
        context,
    )


def _execute_authorized_merge(
    record: FinalPrMergeRecord,
    context: GuardedMergeContext,
    forge: Forge,
) -> FinalPrMergeRecord:
    authorized = _persist_merge_record(
        replace(
            record,
            state=FinalPrMergeState.MERGE_AUTHORIZED,
            operation_id=context.operation_id,
            hold_reason=None,
        ),
        context,
    )
    pending = _persist_merge_record(
        replace(authorized, state=FinalPrMergeState.MERGE_PENDING),
        context,
    )
    try:
        forge.merge_pull_request(
            pending.pr_number,
            match_head_commit=pending.generation.pr_head_sha,  # type: ignore[call-arg]
        )
    except (
        TimeoutError,
        OSError,
        subprocess.TimeoutExpired,
        subprocess.CalledProcessError,
    ):
        return _persist_merge_record(
            replace(pending, state=FinalPrMergeState.MERGE_UNKNOWN),
            context,
        )
    return _persist_merge_record(
        replace(
            pending,
            state=FinalPrMergeState.MERGED_EVIDENCE_PENDING,
            evidence_verified=False,
        ),
        context,
    )


def _recover_inflight_merge(
    record: FinalPrMergeRecord,
    context: GuardedMergeContext,
) -> FinalPrMergeRecord:
    reconciled = _reconcile_unknown_merge(record, context)
    if reconciled.state in {
        FinalPrMergeState.MERGE_AUTHORIZED,
        FinalPrMergeState.MERGE_PENDING,
    }:
        return _persist_merge_record(
            replace(reconciled, state=FinalPrMergeState.MERGE_UNKNOWN),
            context,
        )
    return reconciled


def advance_final_pr_merge_state(
    record: FinalPrMergeRecord,
    context: GuardedMergeContext,
    forge: Forge,
) -> FinalPrMergeRecord:
    """Advance one guarded final-PR merge step fail-closed without blind retries."""
    if record.state is FinalPrMergeState.MERGED_VERIFIED:
        return record
    if record.state is FinalPrMergeState.MERGED_EVIDENCE_PENDING:
        if not context.evidence_complete:
            return record
        return _persist_merge_record(
            replace(
                record,
                state=FinalPrMergeState.MERGED_VERIFIED,
                evidence_verified=True,
                hold_reason=None,
            ),
            context,
        )
    if record.state in {
        FinalPrMergeState.MERGE_UNKNOWN,
        FinalPrMergeState.MERGE_AUTHORIZED,
        FinalPrMergeState.MERGE_PENDING,
    }:
        return _recover_inflight_merge(record, context)
    if record.state is not FinalPrMergeState.VALIDATED:
        return record
    held = _check_merge_prerequisites(record, context)
    if held is not None:
        return held
    expected = context.expected_generation_fingerprint
    if (
        record.generation.fingerprint() != expected
        or context.current_generation.fingerprint() != expected
    ):
        return _invalidate_for_generation_change(record, context)
    return _execute_authorized_merge(record, context, forge)
