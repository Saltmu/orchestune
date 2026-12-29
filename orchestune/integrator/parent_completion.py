"""Parent completion and advisory final acceptance requests.

Only a verified final merge closes the parent; acceptance review never gates it.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any

from orchestune.forge import Forge, GitHubForge
from orchestune.infra.git_cli import (
    MergeProbeResult,
    MergeProbeStatus,
    probe_merge_conflicts,
)
from orchestune.infra.json_state import read_json_readonly, write_json_atomic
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
    merge_request: GuardedMergeRequest | None = None,
    merge_record_path: Path | None = None,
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
        merge_request=merge_request,
        merge_record_path=merge_record_path,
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
    *,
    require_verified_merge: bool = False,
) -> dict | None:
    if (
        not require_verified_merge
        and expected_generation is None
        and verified_merge is None
    ):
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
    merge_request: GuardedMergeRequest | None = None,
    merge_record_path: Path | None = None,
) -> dict:
    guarded_result, expected_generation, verified_merge = (
        _process_guarded_final_pr_merge(
            parent,
            forge,
            expected_generation=expected_generation,
            verified_merge=verified_merge,
            merge_request=merge_request,
            merge_record_path=merge_record_path,
        )
    )
    if guarded_result is not None:
        return guarded_result
    unsafe_result, open_prs = _migrate_legacy_final_pr_before_completion(parent, forge)
    if unsafe_result is not None:
        return unsafe_result
    children = _sorted_children(find_children_by_parent(forge, parent).issues, parent)
    open_children = [c.number for c in children if c.state != "CLOSED"]
    if open_children:
        mark_parent_final_pr_pending(parent, children, forge, open_prs=open_prs)
        return {"status": "waiting_on_children", "open_children": open_children}
    parent_branch = f"parent/issue-{parent}"
    if is_current_parent_branch_merged(parent_branch, parent, forge):
        failure = _verified_merge_gate_failure(
            parent_branch,
            parent,
            forge,
            expected_generation,
            verified_merge,
            require_verified_merge=merge_record_path is not None,
        )
        return failure if failure is not None else _close_merged_parent(parent, forge)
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


def _sorted_children(
    discovered: Sequence[IssueRecord], parent: int
) -> list[IssueRecord]:
    return sorted(
        {c.number: c for c in discovered if c.number != parent}.values(),
        key=lambda c: c.number,
    )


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
        return _invalidate_for_generation_change(
            replace(record, evidence_verified=False),
            context,
            reason="reconciled_merge_invalidated",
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
    *,
    reason: str = "validation_generation_changed",
) -> FinalPrMergeRecord:
    budget = record.invalidation_budget or InvalidationBudget(
        lineage_key=f"pr-{record.pr_number}-{record.base_branch}",
        count=0,
        limit=context.max_invalidations,
    )
    updated_budget, exhausted = budget.consume(
        reason=reason,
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
    # A successful CLI/API call may enqueue the PR instead of merging immediately;
    # only read-only reconciliation promotes MERGE_PENDING to MERGED_EVIDENCE_PENDING.
    return pending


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


@dataclass(frozen=True, slots=True)
class GuardedMergeRequest:
    """Pairs a candidate FinalPrMergeRecord with its execution-time context."""

    record: FinalPrMergeRecord
    context: GuardedMergeContext


_INFLIGHT_MERGE_STATES = frozenset(
    {
        FinalPrMergeState.MERGE_AUTHORIZED,
        FinalPrMergeState.MERGE_PENDING,
        FinalPrMergeState.MERGE_UNKNOWN,
    }
)


def final_pr_merge_state_path(state_dir: Path, parent_issue_number: int) -> Path:
    """Return the persisted C6b merge-checkpoint path for a parent issue."""
    return Path(state_dir) / f"final_pr_merge_issue_{parent_issue_number}.json"


def _require_str_field(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"missing or invalid string field: {key}")
    return value


def _require_int_field(data: dict[str, Any], key: str) -> int:
    value = data.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"missing or invalid int field: {key}")
    return value


def serialize_final_pr_merge_record(record: FinalPrMergeRecord) -> dict[str, Any]:
    """Serialize a FinalPrMergeRecord into a versioned JSON-compatible dict."""
    payload = asdict(record)
    payload["schema_version"] = 1
    payload["state"] = record.state.value
    return payload


def _deserialize_generation(raw: object) -> FinalPrValidationGeneration:
    if not isinstance(raw, dict):
        raise ValueError("generation must be a JSON object")
    return FinalPrValidationGeneration(
        repo=_require_str_field(raw, "repo"),
        target_ref=_require_str_field(raw, "target_ref"),
        main_sha=_require_str_field(raw, "main_sha"),
        pr_head_sha=_require_str_field(raw, "pr_head_sha"),
        candidate_id=_require_str_field(raw, "candidate_id"),
        evidence_digest=_require_str_field(raw, "evidence_digest"),
        expected_set_digest=_require_str_field(raw, "expected_set_digest"),
        publication_generation=_require_int_field(raw, "publication_generation"),
        mechanism=_require_str_field(raw, "mechanism"),
    )


def _deserialize_budget(raw: object) -> InvalidationBudget | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("invalidation_budget must be a JSON object or null")
    return InvalidationBudget(
        lineage_key=_require_str_field(raw, "lineage_key"),
        count=_require_int_field(raw, "count"),
        limit=_require_int_field(raw, "limit"),
        last_reason=raw.get("last_reason"),
        previous_generation=raw.get("previous_generation"),
        current_generation=raw.get("current_generation"),
        updated_at=raw.get("updated_at"),
    )


def deserialize_final_pr_merge_record(raw: object) -> FinalPrMergeRecord:
    """Deserialize and validate a persisted FinalPrMergeRecord fail-closed."""
    if not isinstance(raw, dict):
        raise ValueError("merge record must be a JSON object")
    evidence_verified = raw.get("evidence_verified", False)
    if not isinstance(evidence_verified, bool):
        raise ValueError("evidence_verified must be a bool")
    return FinalPrMergeRecord(
        pr_number=_require_int_field(raw, "pr_number"),
        base_branch=_require_str_field(raw, "base_branch"),
        state=FinalPrMergeState(_require_str_field(raw, "state")),
        generation=_deserialize_generation(raw.get("generation")),
        operation_id=raw.get("operation_id"),
        merged_sha=raw.get("merged_sha"),
        evidence_verified=evidence_verified,
        hold_reason=raw.get("hold_reason"),
        invalidation_budget=_deserialize_budget(raw.get("invalidation_budget")),
    )


def load_final_pr_merge_record(path: str | Path) -> FinalPrMergeRecord | None:
    """Load persisted merge record without quarantining corruption."""
    raw = read_json_readonly(path)
    if raw is None:
        return None
    return deserialize_final_pr_merge_record(raw)


def save_final_pr_merge_record(path: str | Path, record: FinalPrMergeRecord) -> None:
    """Persist a C6b merge checkpoint atomically before any external merge call."""
    write_json_atomic(path, serialize_final_pr_merge_record(record))


EVIDENCE_GATE_CHECK_NAME = "orchestune/evidence-gate"


def recheck_c6a_capabilities(
    forge: Forge,
    base_branch: str,
    *,
    mechanism: str = "",
    required_checks: Sequence[str] = (),
) -> tuple[bool, str | None]:
    """Re-verify C6a ruleset protections immediately before authorizing a merge."""
    inspector = getattr(forge, "inspect_merge_protection_capabilities", None)
    if not callable(inspector):
        return False, "capability_inspector_missing"
    try:
        caps = inspector(base_branch)
    except Exception:  # noqa: BLE001 - boundary: fail closed on protection lookup errors
        return False, "capability_inspection_failed"
    observed = set(getattr(caps, "required_status_checks", ()) or ())
    expected = set(required_checks)
    if "evidence-gate" in mechanism:
        expected.add(EVIDENCE_GATE_CHECK_NAME)
    checks = (
        (getattr(caps, "source", None) == "ruleset", "protection_not_ruleset"),
        (not getattr(caps, "errors", ("missing",)), "protection_errors_present"),
        (bool(getattr(caps, "requires_pull_request", False)), "pr_not_required"),
        (bool(getattr(caps, "non_fast_forward_blocked", False)), "non_ff_allowed"),
        (bool(getattr(caps, "deletion_blocked", False)), "deletion_allowed"),
        (
            bool(getattr(caps, "strict_required_status_checks", False)),
            "strict_checks_disabled",
        ),
        (bool(observed), "required_checks_missing"),
        (expected.issubset(observed), "required_evidence_gate_missing"),
        (bool(getattr(caps, "is_unbypassable", False)), "protection_bypassable"),
    )
    for ok, reason in checks:
        if not ok:
            return False, reason
    return True, None


def reconcile_final_pr_merge_record(
    record: FinalPrMergeRecord,
    context: GuardedMergeContext,
    forge: Forge,
) -> str:
    """Read-only reconciliation for in-flight merges; never retries merge calls."""
    if context.reconcile_outcome is not None:
        return context.reconcile_outcome
    try:
        pr = forge.get_pull_request(record.pr_number)
    except Exception:  # noqa: BLE001 - boundary: unknown outcome blocks resend
        return "unknown"
    if pr.state == "MERGED" and pr.merged_at:
        if (
            pr.base_ref != record.base_branch
            or pr.head_sha != record.generation.pr_head_sha
        ):
            return "mismatch"
        if not pr.merge_commit_oid:
            return "unknown"
        try:
            reachable = forge.is_merge_commit_reachable_from(
                pr.merge_commit_oid, record.base_branch
            )
        except Exception:  # noqa: BLE001 - boundary: reachability failure holds merge
            return "mismatch"
        if not reachable:
            return "mismatch"
        return (
            "merged_verified"
            if context.evidence_complete
            else "merged_evidence_pending"
        )
    if pr.state in {"OPEN", "CLOSED"} and not pr.merged_at:
        if (
            pr.head_sha != record.generation.pr_head_sha
            or context.current_generation.fingerprint()
            != record.generation.fingerprint()
        ):
            return "unmerged_invalidated"
    return "unknown"


def _verify_merged_pr_evidence(
    parent: int,
    record: FinalPrMergeRecord,
    forge: Forge,
    *,
    evidence_verifier: Callable[[FinalPrMergeRecord], bool] | None = None,
) -> bool:
    """Fail-closed check: requires both merge reachability and generation evidence."""
    if evidence_verifier is None:
        return False
    try:
        pr = forge.get_pull_request(record.pr_number)
        if (
            pr.state != "MERGED"
            or not pr.merged_at
            or pr.base_ref != record.base_branch
            or pr.head_sha != record.generation.pr_head_sha
            or not pr.merge_commit_oid
        ):
            return False
        if not forge.is_merge_commit_reachable_from(
            pr.merge_commit_oid, record.base_branch
        ):
            return False
        if not is_current_parent_branch_merged(f"parent/issue-{parent}", parent, forge):
            return False
        return bool(evidence_verifier(record))
    except Exception:  # noqa: BLE001 - boundary: fail closed on evidence lookup errors
        return False


def _select_active_merge_record(
    persisted: FinalPrMergeRecord | None, merge_request: GuardedMergeRequest | None
) -> FinalPrMergeRecord | None:
    if persisted is None:
        return merge_request.record if merge_request is not None else None
    if (
        persisted.state
        in {FinalPrMergeState.INVALIDATED, FinalPrMergeState.MERGED_VERIFIED}
        and merge_request is not None
        and merge_request.record.state is FinalPrMergeState.VALIDATED
    ):
        cand_fp = merge_request.record.generation.fingerprint()
        ctx = merge_request.context
        if (
            cand_fp != persisted.generation.fingerprint()
            and ctx.current_generation.fingerprint() == cand_fp
            and ctx.expected_generation_fingerprint == cand_fp
        ):
            return replace(
                merge_request.record, invalidation_budget=persisted.invalidation_budget
            )
    return persisted


def _bind_evidence_to_record_generation(
    record: FinalPrMergeRecord, ctx: GuardedMergeContext
) -> GuardedMergeContext:
    if record.state not in {
        *_INFLIGHT_MERGE_STATES,
        FinalPrMergeState.MERGED_EVIDENCE_PENDING,
    }:
        return ctx
    rec_fp = record.generation.fingerprint()
    if (
        ctx.current_generation.fingerprint() == rec_fp
        and ctx.expected_generation_fingerprint == rec_fp
    ):
        return ctx
    outcome = (
        "merged_evidence_pending"
        if ctx.reconcile_outcome == "merged_verified"
        else ctx.reconcile_outcome
    )
    return replace(ctx, evidence_complete=False, reconcile_outcome=outcome)


def _effective_merge_context(
    parent: int,
    record: FinalPrMergeRecord,
    forge: Forge,
    guarded_merge_context: GuardedMergeContext | None,
    merge_record_path: Path | None,
) -> GuardedMergeContext:
    store = guarded_merge_context.record_store if guarded_merge_context else None
    if store is None and merge_record_path is not None:

        def _save_to_path(rec: FinalPrMergeRecord) -> None:
            save_final_pr_merge_record(merge_record_path, rec)

        store = _save_to_path
    if guarded_merge_context is None:
        needs_ev = record.state in {
            *_INFLIGHT_MERGE_STATES,
            FinalPrMergeState.MERGED_EVIDENCE_PENDING,
        }
        ctx = GuardedMergeContext(
            target_supported=False,
            current_generation=record.generation,
            expected_generation_fingerprint=record.generation.fingerprint(),
            operation_id=record.operation_id or "",
            capabilities_ok=False,
            required_checks_passed=False,
            queue_lock_held=False,
            record_store=store,
            evidence_complete=(
                _verify_merged_pr_evidence(parent, record, forge) if needs_ev else False
            ),
        )
    else:
        ctx = _bind_evidence_to_record_generation(
            record, replace(guarded_merge_context, record_store=store)
        )
    if record.state in _INFLIGHT_MERGE_STATES:
        return replace(
            ctx,
            reconcile_outcome=reconcile_final_pr_merge_record(record, ctx, forge),
        )
    if (
        record.state is FinalPrMergeState.VALIDATED
        and ctx.target_supported
        and ctx.capabilities_ok
    ):
        ok, _ = recheck_c6a_capabilities(
            forge, record.base_branch, mechanism=record.generation.mechanism
        )
        if not ok:
            return replace(ctx, capabilities_ok=False)
    return ctx


def _verified_merge_result(
    updated: FinalPrMergeRecord,
    base: dict[str, Any],
    *,
    expected_generation: str | None,
    merge_request: GuardedMergeRequest | None,
) -> tuple[dict | None, str | None, VerifiedMergeState | None]:
    gen_fp = updated.generation.fingerprint()
    required_gen = expected_generation or (
        merge_request.context.expected_generation_fingerprint
        if merge_request is not None
        else None
    )
    if required_gen is not None and gen_fp != required_gen:
        return (
            {"status": "merge_unverified", "expected_generation": required_gen, **base},
            required_gen,
            None,
        )
    verified = VerifiedMergeState(
        state=updated.state.value,
        generation=gen_fp,
        evidence_verified=updated.evidence_verified,
    )
    return None, required_gen or gen_fp, verified


def _merge_state_result(
    parent: int,
    updated: FinalPrMergeRecord,
    *,
    expected_generation: str | None,
    merge_request: GuardedMergeRequest | None = None,
) -> tuple[dict | None, str | None, VerifiedMergeState | None]:
    base = {
        "parent_issue_number": parent,
        "pr_number": updated.pr_number,
        "merge_state": updated.state.value,
    }
    if updated.state is FinalPrMergeState.MERGED_VERIFIED:
        return _verified_merge_result(
            updated,
            base,
            expected_generation=expected_generation,
            merge_request=merge_request,
        )
    if updated.state is FinalPrMergeState.MERGED_EVIDENCE_PENDING:
        return {"status": "merge_evidence_pending", **base}, expected_generation, None
    if updated.state in _INFLIGHT_MERGE_STATES:
        return (
            {
                "status": "merge_in_flight_stopped",
                "operation_id": updated.operation_id,
                **base,
            },
            expected_generation,
            None,
        )
    if updated.state is FinalPrMergeState.INVALIDATED:
        count = updated.invalidation_budget.count if updated.invalidation_budget else 0
        return (
            {"status": "merge_invalidated", "invalidation_count": count, **base},
            expected_generation,
            None,
        )
    if updated.state is FinalPrMergeState.HELD:
        return (
            {"status": "merge_held", "hold_reason": updated.hold_reason, **base},
            expected_generation,
            None,
        )
    return None, expected_generation, None


def _hold_payload(
    parent: int,
    reason: str,
    *,
    pr_number: int | None = None,
    merge_state: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": "merge_held",
        "parent_issue_number": parent,
        "hold_reason": reason,
    }
    if pr_number is not None:
        payload["pr_number"] = pr_number
    if merge_state is not None:
        payload["merge_state"] = merge_state
    if error is not None:
        payload["error"] = error
    return payload


def _process_guarded_final_pr_merge(
    parent: int,
    forge: Forge,
    *,
    expected_generation: str | None,
    verified_merge: VerifiedMergeState | None,
    merge_request: GuardedMergeRequest | None,
    merge_record_path: Path | None,
) -> tuple[dict | None, str | None, VerifiedMergeState | None]:
    if merge_record_path is None and merge_request is None:
        return None, expected_generation, verified_merge
    persisted: FinalPrMergeRecord | None = None
    if merge_record_path is not None:
        try:
            persisted = load_final_pr_merge_record(merge_record_path)
        except (OSError, ValueError) as exc:
            return (
                _hold_payload(parent, "merge_record_load_failed", error=str(exc)),
                expected_generation,
                None,
            )
    active = _select_active_merge_record(persisted, merge_request)
    if active is None:
        return None, expected_generation, verified_merge
    if active.state is FinalPrMergeState.HELD:
        held = _hold_payload(
            parent,
            active.hold_reason or "held",
            pr_number=active.pr_number,
            merge_state=active.state.value,
        )
        return held, expected_generation, None
    if active.state is FinalPrMergeState.VALIDATED:
        children = _sorted_children(
            find_children_by_parent(forge, parent).issues, parent
        )
        open_children = [c.number for c in children if c.state != "CLOSED"]
        if open_children:
            unsafe_result, open_prs = _migrate_legacy_final_pr_before_completion(
                parent, forge
            )
            if unsafe_result is not None:
                return unsafe_result, expected_generation, None
            mark_parent_final_pr_pending(parent, children, forge, open_prs=open_prs)
            return (
                {"status": "waiting_on_children", "open_children": open_children},
                expected_generation,
                None,
            )
    req_ctx = merge_request.context if merge_request is not None else None
    ctx = _effective_merge_context(parent, active, forge, req_ctx, merge_record_path)
    try:
        updated = advance_final_pr_merge_state(active, ctx, forge)
    except (OSError, ValueError) as exc:
        err = _hold_payload(
            parent, "record_store_failed", pr_number=active.pr_number, error=str(exc)
        )
        return err, expected_generation, None
    return _merge_state_result(
        parent,
        updated,
        expected_generation=expected_generation,
        merge_request=merge_request,
    )
