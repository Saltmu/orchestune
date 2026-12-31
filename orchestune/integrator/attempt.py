"""Deterministic integration-attempt discovery and git operations."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchestune.forge import Forge
from orchestune.infra.git_cli import run_git
from orchestune.integrator.attempt_state import (
    AttemptSelection,
    OpenAttempt,
    ParentPublishResult,
    PublishResult,
    PublishStatus,
    RemoteCiAttemptStateV1,
    _attempt_matches,  # noqa: F401
    _comment_body,  # noqa: F401
    _human_override_bodies,  # noqa: F401
    _reject_finalization_identity,
    _reject_skipped_review,
    _remote_state_binding_error,
    _restore_override,
    _semantic_finalization_exempt,  # noqa: F401
    _state_binding_error,
    _state_bodies,
    build_attempt_identity,
    check_validation_generation_compat,
    classify_binding_error,
    format_remote_ci_state_marker,
    restore_latest_partial_recovery_state,
    restore_latest_remote_ci_state,
    select_attempt_children,
    trusted_state_authors,
)
from orchestune.integrator.finalization import get_cycle_comment_cache
from orchestune.integrator.merge_policy import order_plan_digest_matches
from orchestune.integrator.order_plan_types import (
    ORDER_PLAN_DIGEST_VERSION,
    OrderSelectionGeneration,
)
from orchestune.integrator.pr import list_open_attempt_prs
from orchestune.integrator.proofs import TaskIntegrationProof
from orchestune.integrator.read_gate import (
    prepare_read_gate,
    validate_read_finalization,
)
from orchestune.integrator.read_publish import (
    prepare_parent_read_publication,
    reconcile_parent_read_publication,
)
from orchestune.integrator.semantic_claim import (
    ClaimStatus,
    RefUpdate,
    acquire_semantic_claim,
    delete_attempt_fix_branches,
    push_refs_under_claim,
)
from orchestune.integrator.semantic_claim import (
    PushStatus as ClaimPushStatus,
)
from orchestune.pr_link_notice_trust import TrustContext
from orchestune.review.semantic_gate import (
    ACTIVE_PENDING_PHASES,
    TERMINAL_PASSED_PHASES,
    ChildSourceRef,
    IntegrationAttemptIdentity,
    SemanticReviewPhase,
    SemanticReviewStateV1,
    evaluate_single_task_fast_path,
    format_semantic_review_state_marker,
    restore_latest_semantic_review_state,
)


def _error_detail(error: BaseException) -> str:
    detail = getattr(error, "stderr", None)
    return detail if isinstance(detail, str) and detail else str(error)


def mark_tasks_included(ctx: Any, subtask_ids: set[str] | None = None) -> list[str]:
    """Label only finalized children that are not already marked included."""
    newly_included: list[str] = []
    tasks = {task.subtask_id: task for task in ctx.active_done_tasks if task.subtask_id}
    for subtask_id in ctx.merged_tasks:
        if subtask_ids is not None and subtask_id not in subtask_ids:
            continue
        task = tasks.get(subtask_id)
        if task is None or "integration:included" in task.status_labels:
            continue
        try:
            ctx.forge.add_label(task.issue_number, "integration:included")
            newly_included.append(subtask_id)
        except Exception as error:  # noqa: BLE001 - boundary: keep task preparation moving after a reported label write failure
            print(
                "Warning: Failed to add integration:included label to "
                f"issue #{task.issue_number}: {error}",
                file=sys.stderr,
            )
    return newly_included


def restore_attempt(forge: Forge, trust: TrustContext, parent: int, pr) -> OpenAttempt:
    """Trusted state and override of one attempt PR, open or closed (#1440)."""
    comments = forge.list_comments(pr.number)
    trusted = trusted_state_authors(forge, trust)
    remote_ci_state: RemoteCiAttemptStateV1 | None = None
    try:
        bodies = _state_bodies(comments, trust, trusted)
        state = restore_latest_semantic_review_state(bodies)
        error = "trusted semantic review state is missing" if state is None else None
        if state is not None:
            error = _state_binding_error(
                state, pr.number, parent, pr.head_ref, pr.head_sha
            )
        else:
            remote_ci_state = restore_latest_remote_ci_state(bodies)
            if remote_ci_state is not None:
                error = _remote_state_binding_error(
                    remote_ci_state, pr.number, parent, pr.head_ref, pr.head_sha
                )
        override = (
            _restore_override(forge, comments, trust, state)
            if state is not None
            and error is None
            and state.phase is not SemanticReviewPhase.INVALIDATED
            else None
        )
    except (ValueError, OSError, KeyError, TypeError) as exc:
        state, override, remote_ci_state, error = None, None, None, str(exc)
    return OpenAttempt(
        pr.number,
        pr.head_ref,
        pr.base_ref,
        pr.head_sha,
        state=state if error is None else None,
        override=override,
        state_error=error,
        remote_ci_state=remote_ci_state if error is None else None,
    )


def restore_attempt_for_recovery(
    forge: Forge, trust: TrustContext, parent: int, pr
) -> tuple[OpenAttempt, SemanticReviewStateV1 | None, str | None]:
    """Restore an attempt for trusted invalidation recovery only.

    Normal reuse and finalization MUST keep using ``restore_attempt``, which
    clears ``state`` on any binding mismatch. This helper additionally returns
    the verified prior ``SemanticReviewStateV1`` only when the sole binding
    mismatch is ``head_moved`` (repository, parent, PR, base/head ref,
    attempt_id, trusted author, and revision all validated).
    """
    comments = forge.list_comments(pr.number)
    trusted = trusted_state_authors(forge, trust)
    remote_ci_state: RemoteCiAttemptStateV1 | None = None
    partial_recovery_state = None
    recovered_state: SemanticReviewStateV1 | None = None
    mismatch_kind: str | None = None
    try:
        bodies = _state_bodies(comments, trust, trusted)
        partial_recovery_state = restore_latest_partial_recovery_state(bodies)
        state = restore_latest_semantic_review_state(bodies)
        error = "trusted semantic review state is missing" if state is None else None
        if state is not None:
            error = _state_binding_error(
                state, pr.number, parent, pr.head_ref, pr.head_sha
            )
            mismatch_kind = classify_binding_error(error)
            if mismatch_kind == "head_moved":
                recovered_state = state
        else:
            remote_ci_state = restore_latest_remote_ci_state(bodies)
            if remote_ci_state is not None:
                error = _remote_state_binding_error(
                    remote_ci_state, pr.number, parent, pr.head_ref, pr.head_sha
                )
        override = (
            _restore_override(forge, comments, trust, state)
            if state is not None
            and error is None
            and state.phase is not SemanticReviewPhase.INVALIDATED
            else None
        )
    except (ValueError, OSError, KeyError, TypeError) as exc:
        state, override, remote_ci_state, error = None, None, None, str(exc)
        recovered_state, mismatch_kind = None, "other"
    attempt = OpenAttempt(
        pr.number,
        pr.head_ref,
        pr.base_ref,
        pr.head_sha,
        state=state if error is None else None,
        override=override,
        state_error=error,
        remote_ci_state=remote_ci_state if error is None else None,
        partial_recovery_state=partial_recovery_state,
    )
    return attempt, recovered_state, mismatch_kind


def find_open_attempts(forge: Forge, parent_issue_number: int) -> list[OpenAttempt]:
    """Restore trusted attempts for one parent; broken histories remain visible."""
    trust = TrustContext(forge)
    attempts: list[OpenAttempt] = []
    for pr in list_open_attempt_prs(forge, parent_issue_number):
        try:
            attempts.append(restore_attempt(forge, trust, parent_issue_number, pr))
        except Exception as exc:  # noqa: BLE001 - boundary: retain an unreadable open attempt as an error-bearing blocked attempt
            attempts.append(
                OpenAttempt(
                    pr.number,
                    pr.head_ref,
                    pr.base_ref,
                    pr.head_sha,
                    state_error=str(exc),
                )
            )
    return attempts


def _base_sha(ctx: Any) -> str:
    return run_git(
        ["rev-parse", "--verify", ctx.base_branch], cwd=ctx.repository_root
    ).stdout.strip()


def _discover_child_sources(
    ctx: Any, merger: Any
) -> tuple[list[ChildSourceRef], dict[int, TaskIntegrationProof]] | None:
    children: list[ChildSourceRef] = []
    proofs: dict[int, TaskIntegrationProof] = {}
    for task in ctx.active_done_tasks:
        resolution, _, source_sha, _ = merger._resolve_and_fetch_task_branch(  # noqa: SLF001
            task, ctx.base_branch
        )
        if resolution is None or source_sha is None:
            return None
        children.append(ChildSourceRef(task.issue_number, task.subtask_id, source_sha))
        proofs[task.issue_number] = TaskIntegrationProof(
            task.issue_number,
            task.subtask_id,
            resolution.branch_name,
            source_sha,
            resolution.source,
            resolution,
        )
    return children, proofs


def _apply_restored_children(
    ctx: Any,
    parent_issue_number: int,
    base_sha: str,
    child_sources: tuple[ChildSourceRef, ...],
    attempt: OpenAttempt,
    selection: AttemptSelection,
    proofs: dict,
) -> None:
    ctx.attempt_identity = build_attempt_identity(
        parent_issue_number, base_sha, child_sources
    )
    ctx.attempt_base_sha = base_sha
    ctx.temp_branch = ctx.config.temp_branch = attempt.temp_branch
    ctx.integration_pr_number = attempt.pr_number
    ctx.reuse_existing_temp_branch = True
    ctx.deferred_tasks = [child.subtask_id for child in selection.deferred]
    selected = {child.subtask_id for child in child_sources}
    ctx.active_done_tasks = [
        task for task in ctx.active_done_tasks if task.subtask_id in selected
    ]
    ctx.merged_tasks = [child.subtask_id for child in child_sources]
    ctx.merged_task_proofs.update(
        {
            number: proof
            for number, proof in proofs.items()
            if proof.subtask_id in selected
        }
    )
    ctx.task_merge_receipts.update(
        {
            number: proof.merge_receipt
            for number, proof in ctx.merged_task_proofs.items()
        }
    )


def _restore_attempt_context(
    ctx: Any, selection: AttemptSelection, proofs: dict
) -> str:
    attempt = selection.reusable
    assert attempt is not None
    if attempt.state is None:
        rstate = attempt.remote_ci_state
        assert rstate is not None
        _apply_restored_children(
            ctx,
            rstate.parent_issue_number,
            rstate.base_sha,
            rstate.child_sources,
            attempt,
            selection,
            proofs,
        )
        ctx.remote_ci_started_at = rstate.started_at
        ctx.remote_ci_pending_recorded = True
        return "success"
    state = attempt.state
    _apply_restored_children(
        ctx,
        state.parent_issue_number,
        state.base_sha,
        state.child_sources,
        attempt,
        selection,
        proofs,
    )
    ctx.semantic_review_state = state
    ctx.semantic_review_override = attempt.override
    if state.phase in ACTIVE_PENDING_PHASES:
        return "semantic_review_pending"
    if state.phase not in TERMINAL_PASSED_PHASES:
        return "review_gate_blocked"
    verified = checkout_verified_attempt_head(
        ctx.repository_root,
        attempt.temp_branch,
        state.head_sha,
        state.base_sha,
        state.child_sources,
    )
    return "success" if verified else "review_gate_blocked"


def prepare_attempt_context(ctx: Any, merger: Any) -> tuple[str | None, str | None]:
    """Restore a reusable attempt before merge, or permit a fresh merge."""
    if not ctx.config.apply:
        return None, None
    attempts = find_open_attempts(ctx.forge, ctx.config.parent_issue_number)
    if not attempts:
        return None, None
    discovered = _discover_child_sources(ctx, merger)
    if discovered is None:
        return (
            "review_gate_blocked",
            "existing attempt child sources could not be verified",
        )
    children, proofs = discovered
    selection = select_attempt_children(
        attempts,
        _base_sha(ctx),
        children,
        recover_published=getattr(ctx.config, "stale_read_gate", "advisory")
        == "required",
        allow_remote_ci=getattr(ctx.config, "ci_evidence_source", "local") == "remote",
    )
    if selection.fail_closed:
        return "review_gate_blocked", "existing attempt needs trusted invalidation"
    if selection.invalidated:
        if all(
            inv.state is None and inv.remote_ci_state is not None
            for inv in selection.invalidated
        ):
            _cleanup_invalidated_remote_ci_attempts(ctx.forge, selection.invalidated)
        else:
            # #1362 owns the durable INVALIDATED transition. Until that trusted
            # marker exists, publishing a replacement attempt would race its runner.
            return "review_gate_blocked", "existing attempt needs trusted invalidation"
    if selection.reusable is None:
        return None, None
    status = _restore_attempt_context(ctx, selection, proofs)
    error = None if status == "success" else "integration attempt is not finalizable"
    return status, error


def set_new_attempt_identity(ctx: Any) -> None:
    children = [
        ChildSourceRef(proof.issue_number, proof.subtask_id, proof.source_sha)
        for proof in ctx.merged_task_proofs.values()
        if proof.subtask_id in ctx.merged_tasks
    ]
    identity = build_attempt_identity(
        ctx.config.parent_issue_number, ctx.attempt_base_sha, children
    )
    ctx.attempt_identity = identity
    ctx.temp_branch = ctx.config.temp_branch = identity.temp_branch


def handle_non_required_review(ctx: Any) -> tuple[bool, bool]:
    """Handle off/advisory modes and return ``(handled, dispatched)``."""
    mode = ctx.config.semantic_review_mode
    if mode == "required":
        return False, False
    if mode == "off" or not ctx.config.enable_semantic_review:
        print(
            "Warning: semantic_review_mode is off; skipping layer-2 review",
            file=sys.stderr,
        )
        return True, False
    if mode != "advisory":
        return False, False
    coordinator = ctx.config.coordinator
    if coordinator is None:
        return True, False
    try:
        coordinator.dispatch_review(
            temp_branch=ctx.temp_branch,
            base_branch=ctx.base_branch,
            pr_number=ctx.integration_pr_number,
            parent_issue_number=ctx.config.parent_issue_number,
            merged_subtask_ids=ctx.merged_tasks,
        )
        ctx.semantic_review_dispatched = True
        return True, True
    except Exception as error:  # noqa: BLE001 - boundary: report reviewer dispatch failure and preserve the pending phase
        print(f"Warning: Failed to dispatch semantic review: {error}", file=sys.stderr)
        return True, False


def start_required_review(ctx: Any, fetch_outcome: Callable[[Forge, int], Any]) -> str:
    """Persist NOT_STARTED for Runner #1362, which owns required review dispatch."""
    identity = ctx.attempt_identity
    assert identity is not None and ctx.integration_pr_number is not None
    head = (
        run_git(["rev-parse", "HEAD"], cwd=ctx.repository_root).stdout.strip() or "HEAD"
    )
    phase = SemanticReviewPhase.NOT_STARTED
    read_gate = prepare_read_gate(ctx, head)
    if read_gate.allow_fast_path:
        try:
            if len(identity.child_sources) == 1:
                phase = _single_fast_path(ctx, identity, fetch_outcome).phase
            elif len(identity.child_sources) > 1 and _reviewed_union(
                ctx, identity, head, read_gate, fetch_outcome
            ):
                phase = SemanticReviewPhase.FAST_PATH_PASSED
        except Exception as error:  # noqa: BLE001 - missing evidence always requires review
            print(
                f"Warning: cannot verify child review evidence: {error}",
                file=sys.stderr,
            )
    state = SemanticReviewStateV1(
        identity.attempt_id,
        identity.parent_issue_number,
        ctx.integration_pr_number,
        phase,
        0,
        head,
        identity.base_sha,
        identity.child_sources,
        ci_verified_sha=head,
        read_report_digest=read_gate.report_digest,
        reviewed_read_report_digest=(
            read_gate.report_digest
            if phase is SemanticReviewPhase.FAST_PATH_PASSED
            else None
        ),
    )
    ctx.forge.add_comment(
        ctx.integration_pr_number, format_semantic_review_state_marker(state)
    )
    get_cycle_comment_cache(ctx).invalidate(ctx.integration_pr_number)
    ctx.semantic_review_state = state
    return (
        "success"
        if phase is SemanticReviewPhase.FAST_PATH_PASSED
        else "semantic_review_pending"
    )


def _tree_changes(root: Path, base: str, tip: str) -> dict[str, str]:
    """Compare paths, file modes and full object IDs, including deletions."""
    raw = run_git(
        [
            "-c",
            "core.quotePath=true",
            "diff-tree",
            "-r",
            "--raw",
            "--no-abbrev",
            "--no-renames",
            "--ignore-submodules=none",
            "--no-commit-id",
            base,
            tip,
            "--",
        ],
        cwd=root,
    ).stdout
    changes = {}
    for line in raw.splitlines():
        metadata, path = line.split("\t", 1)
        if not path or path in changes or not metadata.startswith(":"):
            raise ValueError("ambiguous tree change")
        changes[path] = metadata
    return changes


def _reviewed_union(
    ctx: Any,
    identity: IntegrationAttemptIdentity,
    head: str,
    gate: Any,
    fetch_outcome: Callable[[Forge, int], Any],
) -> bool:
    """Only skip duplicate Layer 2 for exact, disjoint, reviewed child deltas."""
    if (
        ctx.config.force_integration_review
        or ctx.config.child_review_gate != "required"
        or ctx.temp_branch != identity.temp_branch
        or ctx.base_branch != f"origin/parent/issue-{identity.parent_issue_number}"
        or gate.verdict != "fresh"
        or gate.coverage != "complete"
        or not gate.report_digest
    ):
        return False
    root, base = ctx.repository_root, identity.base_sha
    expected: dict[str, str] = {}
    for child in identity.child_sources:
        sha = child.source_sha
        record = fetch_outcome(ctx.forge, child.issue_number).record
        if (
            record is None
            or record.result != "done"
            or record.head_sha != sha
            or record.review.verdict != "pass"
            or record.review.reviewed_head_sha != sha
            or not check_fast_forward_identity(root, base, sha)
            or not check_fast_forward_identity(root, sha, head)
        ):
            return False
        delta = _tree_changes(root, base, sha)
        if not delta or expected.keys() & delta.keys():
            return False
        expected.update(delta)
    return expected == _tree_changes(root, base, head)


def _single_fast_path(
    ctx: Any,
    identity: IntegrationAttemptIdentity,
    fetch_outcome: Callable[[Forge, int], Any],
):
    child = identity.child_sources[0]
    record = fetch_outcome(ctx.forge, child.issue_number).record
    fast_forward = check_fast_forward_identity(
        ctx.repository_root, identity.base_sha, child.source_sha
    )
    return evaluate_single_task_fast_path(
        child_count=1,
        force_integration_review=ctx.config.force_integration_review,
        base_sha_matches=fast_forward,
        tree_matches_without_conflict=fast_forward,
        layer1_verdict=None if record is None else record.review.verdict,
        layer1_reviewed_sha=None if record is None else record.review.reviewed_head_sha,
        source_sha=child.source_sha,
    )


def validate_finalization_context(ctx: Any) -> str | None:
    """Revalidate durable state, checkout and live PR before finalization."""
    rejected = _reject_finalization_identity(
        ctx,
        read_head=lambda: run_git(
            ["rev-parse", "HEAD"], cwd=ctx.repository_root
        ).stdout.strip(),
    )
    if rejected:
        return rejected
    identity = ctx.attempt_identity
    state = ctx.semantic_review_state
    if identity is None or state is None:
        return None
    matching = [
        pr
        for pr in list_open_attempt_prs(ctx.forge, identity.parent_issue_number)
        if pr.number == state.pr_number
    ]
    if len(matching) != 1 or matching[0].head_sha != state.head_sha:
        return "live integration PR does not match the passed semantic review head"
    return _reject_skipped_review(ctx, state) or validate_read_finalization(ctx)


def publish_parent_under_claim(
    ctx: Any,
    *,
    order_plan: Any = None,
    load_current_generation: Callable[[], Any] | None = None,
) -> ParentPublishResult:
    """Atomically advance the parent ref and the semantic claim."""
    state, identity = ctx.semantic_review_state, ctx.attempt_identity
    if state is None or identity is None:
        required = getattr(ctx.config, "stale_read_gate", "advisory") == "required"
        return ParentPublishResult(
            required, False, "read publication identity is missing"
        )
    holder = ctx.forge.get_authenticated_user() or "orchestune-integrator"
    now = datetime.now(UTC)
    acquired = acquire_semantic_claim(
        ctx.repository_root,
        parent_issue_number=identity.parent_issue_number,
        attempt_id=identity.attempt_id,
        holder=holder,
        now=now,
        ttl_seconds=300,
    )
    if acquired.status is not ClaimStatus.ACQUIRED or acquired.claim is None:
        return ParentPublishResult(
            True, False, acquired.detail or acquired.status.value
        )
    read_error = (
        validate_finalization_context(ctx)
        if getattr(ctx.config, "stale_read_gate", "advisory") == "required"
        else validate_read_finalization(ctx)
    )
    if read_error is not None:
        return ParentPublishResult(True, False, read_error)
    order_error = _check_order_plan_if_gated(ctx, order_plan, load_current_generation)
    if order_error is not None:
        return ParentPublishResult(True, False, order_error)
    return _publish_parent_refs(ctx, acquired.claim)


def _check_order_plan_if_gated(
    ctx: Any,
    order_plan: Any,
    load_current_generation: Callable[[], Any] | None,
) -> str | None:
    resolved_plan = (
        order_plan if order_plan is not None else getattr(ctx, "order_plan", None)
    )
    resolved_loader = (
        load_current_generation
        if load_current_generation is not None
        else getattr(ctx, "load_current_generation", None)
    )
    order_required = bool(
        getattr(ctx.config, "cross_epic_order_gate", False)
        or getattr(ctx.config, "require_order_revalidation", False)
    )
    if not (order_required or resolved_plan is not None or resolved_loader is not None):
        return None
    reason = _revalidate_order_plan_reason(resolved_plan, resolved_loader)
    return f"order_plan_revalidation_failed:{reason}" if reason is not None else None


def _revalidate_order_plan_reason(
    plan: Any, load_current: Callable[[], Any] | None
) -> str | None:
    if plan is None or load_current is None:
        return "missing_plan_or_loader"
    if plan.plan_invalidated:
        return str(plan.invalidation_reason or "plan_already_invalidated")
    if plan.digest_version != ORDER_PLAN_DIGEST_VERSION:
        return "order_plan_digest_version_mismatch"
    if not order_plan_digest_matches(plan):
        return "order_plan_digest_mismatch"
    expected_missing = plan.selection_generation.missing_required_reason(
        prefix="selection"
    )
    if expected_missing is not None:
        return str(expected_missing)
    try:
        current = load_current()
    except Exception:  # noqa: BLE001 - fail-closed: unreadable generation is invalid
        return "current_generation_unavailable"
    if not isinstance(current, OrderSelectionGeneration):
        return "current_generation_unavailable"
    missing = current.missing_required_reason(prefix="current")
    if missing is not None:
        return missing
    stale, compare_reason = plan.selection_generation.compare(current)
    return (compare_reason or "generation_changed") if stale else None


def _publish_parent_refs(ctx: Any, claim: Any) -> ParentPublishResult:
    state, identity = ctx.semantic_review_state, ctx.attempt_identity
    parent_ref = f"refs/heads/parent/issue-{identity.parent_issue_number}"
    updates = [RefUpdate(parent_ref, state.head_sha, state.base_sha)]
    write = None
    try:
        if getattr(ctx.config, "stale_read_gate", "advisory") == "required":
            prepared = prepare_parent_read_publication(ctx)
            if prepared.recovered:
                return ParentPublishResult(
                    True, True, "recovered published parent/snapshot"
                )
            write = prepared.write
            if write is None:
                raise ValueError("required snapshot update is missing")
            updates.append(
                RefUpdate(write.ref, write.new_commit_oid, write.expected_oid)
            )
        result = push_refs_under_claim(
            ctx.repository_root,
            claim,
            updates,
            now=datetime.now(UTC),
        )
        if write is not None:
            recovered = reconcile_parent_read_publication(ctx, write)
            return ParentPublishResult(
                True, recovered, result.detail or result.status.value
            )
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        return ParentPublishResult(True, False, str(error))
    return ParentPublishResult(
        True,
        result.status is ClaimPushStatus.PUSHED,
        result.detail or result.status.value,
    )


def cleanup_attempt_fix_outputs(ctx: Any) -> None:
    if ctx.attempt_identity is not None:
        delete_attempt_fix_branches(
            ctx.repository_root, ctx.attempt_identity.attempt_id
        )


def check_fast_forward_identity(
    repository_root: Path, base_sha: str, child_source_sha: str
) -> bool:
    result = run_git(
        ["merge-base", "--is-ancestor", base_sha, child_source_sha],
        cwd=repository_root,
        check=False,
    )
    return result.returncode == 0


def _remote_head(repository_root: Path, branch: str) -> str | None:
    result = run_git(
        ["ls-remote", "--exit-code", "origin", f"refs/heads/{branch}"],
        cwd=repository_root,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return None
    return result.stdout.split()[0].lower()


def _tree(repository_root: Path, ref: str) -> str:
    return run_git(["rev-parse", f"{ref}^{{tree}}"], cwd=repository_root).stdout.strip()


def _adoptable_existing_ref(
    repository_root: Path,
    identity: IntegrationAttemptIdentity,
    local_head_sha: str,
    remote_head: str,
) -> bool:
    run_git(
        [
            "fetch",
            "origin",
            f"{identity.temp_branch}:refs/remotes/origin/{identity.temp_branch}",
        ],
        cwd=repository_root,
    )
    remote_ref = f"origin/{identity.temp_branch}"
    if _tree(repository_root, remote_ref) != _tree(repository_root, local_head_sha):
        return False
    ancestors = (
        identity.base_sha,
        *(child.source_sha for child in identity.child_sources),
    )
    return all(
        run_git(
            ["merge-base", "--is-ancestor", ancestor, remote_head],
            cwd=repository_root,
            check=False,
        ).returncode
        == 0
        for ancestor in ancestors
    )


def publish_attempt_branch(
    repository_root: Path,
    identity: IntegrationAttemptIdentity,
    local_head_sha: str,
) -> PublishResult:
    """Create the deterministic remote ref without overwriting an existing tip."""
    ref = f"refs/heads/{identity.temp_branch}"
    try:
        run_git(
            [
                "push",
                "--porcelain",
                f"--force-with-lease={ref}:",
                "origin",
                f"{local_head_sha}:{ref}",
            ],
            cwd=repository_root,
        )
        return PublishResult(PublishStatus.CREATED, local_head_sha)
    except (subprocess.CalledProcessError, OSError) as exc:
        try:
            remote_head = _remote_head(repository_root, identity.temp_branch)
        except (subprocess.CalledProcessError, OSError):
            return PublishResult(PublishStatus.FAILED, detail=_error_detail(exc))
        if remote_head is None:
            return PublishResult(PublishStatus.FAILED, detail=_error_detail(exc))
        try:
            if _adoptable_existing_ref(
                repository_root, identity, local_head_sha, remote_head
            ):
                return PublishResult(PublishStatus.ADOPTED, remote_head)
        except (subprocess.CalledProcessError, OSError, ValueError) as verify_error:
            return PublishResult(PublishStatus.BLOCKED, remote_head, str(verify_error))
        return PublishResult(PublishStatus.BLOCKED, remote_head, "existing ref differs")


def checkout_verified_attempt_head(
    repository_root: Path,
    temp_branch: str,
    expected_head_sha: str,
    base_sha: str,
    child_sources: Sequence[ChildSourceRef],
) -> bool:
    """Fetch and detach at a passed attempt only after all identity checks hold."""
    try:
        remote = f"origin/{temp_branch}"
        run_git(
            ["fetch", "origin", f"{temp_branch}:refs/remotes/{remote}"],
            cwd=repository_root,
        )
        observed = run_git(["rev-parse", remote], cwd=repository_root).stdout.strip()
        if observed != expected_head_sha:
            return False
        for ancestor in (base_sha, *(child.source_sha for child in child_sources)):
            result = run_git(
                ["merge-base", "--is-ancestor", ancestor, expected_head_sha],
                cwd=repository_root,
                check=False,
            )
            if result.returncode != 0:
                return False
        run_git(
            ["checkout", "--detach", expected_head_sha],
            cwd=repository_root,
            check=True,
        )
        return True
    except (subprocess.CalledProcessError, OSError, ValueError):
        return False


__all__ = [
    "AttemptSelection",
    "OpenAttempt",
    "ParentPublishResult",
    "PublishResult",
    "PublishStatus",
    "RemoteCiAttemptStateV1",
    "build_attempt_identity",
    "check_fast_forward_identity",
    "checkout_verified_attempt_head",
    "cleanup_attempt_fix_outputs",
    "find_open_attempts",
    "format_remote_ci_state_marker",
    "handle_non_required_review",
    "publish_attempt_branch",
    "prepare_attempt_context",
    "publish_parent_under_claim",
    "mark_tasks_included",
    "restore_attempt",
    "restore_latest_remote_ci_state",
    "select_attempt_children",
    "set_new_attempt_identity",
    "start_required_review",
    "trusted_state_authors",
    "validate_finalization_context",
]


def _cleanup_invalidated_remote_ci_attempts(
    forge: Forge, invalidated: Sequence[OpenAttempt]
) -> None:
    for attempt in invalidated:
        try:
            forge.close_pull_request(attempt.pr_number)
        except Exception as error:  # noqa: BLE001 - boundary: best-effort cleanup of stale remote-CI PR
            print(
                f"Warning: Failed to close invalidated remote-CI PR #{attempt.pr_number}: {error}",
                file=sys.stderr,
            )
        try:
            if attempt.temp_branch and forge.branch_exists(attempt.temp_branch):
                forge.delete_branch(attempt.temp_branch)
        except Exception as error:  # noqa: BLE001 - boundary: best-effort cleanup of stale remote-CI branch
            print(
                f"Warning: Failed to delete invalidated remote-CI branch '{attempt.temp_branch}': {error}",
                file=sys.stderr,
            )


def verify_restored_attempt_cross_epic_alignment(
    stored_metadata: Any,
    *,
    expected_generation: int,
    expected_candidate_id: str,
    expected_set_digest: str,
    comparison_input_digest: str,
) -> tuple[bool, str | None]:
    """Check restored attempt alignment with C5a validation generation/digests."""
    return check_validation_generation_compat(
        stored_metadata,
        expected_generation=expected_generation,
        expected_candidate_id=expected_candidate_id,
        expected_set_digest=expected_set_digest,
        comparison_input_digest=comparison_input_digest,
    )
