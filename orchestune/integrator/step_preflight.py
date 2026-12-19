"""Preflight checks and batch branch-deletion helpers for integration steps."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from orchestune.infra.git_cli import ConditionalBranchDeletionResult, run_git
from orchestune.integrator.attempt import (
    AttemptSelection,
    OpenAttempt,
    _apply_restored_children,
    _discover_child_sources,
    select_attempt_children,
)
from orchestune.integrator.git_ops import IntegrationMerger
from orchestune.integrator.proofs import TaskIntegrationProof
from orchestune.integrator.review_gate import (
    REASON_INTEGRATION_EVIDENCE_MISSING,
    REASON_LOOKUP_UNKNOWN,
    ChildReviewGateDecision,
    ChildReviewGateFailure,
    ChildReviewGateInput,
    decide_child_review_gate,
    fetch_child_review_gate_outcome,
)
from orchestune.integrator.task_branch_source import (
    MergedPrRecoveryLookupError,
    TaskBranchSource,
)
from orchestune.integrator.types import (
    IntegrationContext,
    IntegrationReport,
    IntegrationStatus,
)
from orchestune.models import Task
from orchestune.outcome_record import OutcomeLookupResult, OutcomeLookupState
from orchestune.review.semantic_gate import (
    ACTIVE_PENDING_PHASES,
    TERMINAL_PASSED_PHASES,
)
from orchestune.task_branch_resolution import (
    BranchCapability,
    CanonicalBranchState,
    ResolutionSource,
    TaskBranchResolution,
    TaskBranchResolver,
    is_commit_oid,
)
from orchestune.validation import validate_ref_name


@dataclass
class CyclePreparationState:
    """Shared cycle-scoped state passed between worktree, merge, and cleanup steps."""

    branch_source: TaskBranchSource | None = None
    preflight_checked: bool = False
    attempt_checked_no_reusable: bool = False
    observed_parent_labels: tuple[str, ...] | None = None


def check_open_attempts_early_exit(
    ctx: IntegrationContext,
    merger: IntegrationMerger,
    attempts: list[OpenAttempt],
) -> IntegrationReport | None:
    """Return an early report when open attempts block or pause before worktree setup."""
    if any(attempt.state_error for attempt in attempts):
        return {
            "status": IntegrationStatus.REVIEW_GATE_BLOCKED,
            "error": "existing attempt needs trusted invalidation",
        }
    discovered = _discover_child_sources(ctx, merger)
    if discovered is None:
        return {
            "status": IntegrationStatus.REVIEW_GATE_BLOCKED,
            "error": "existing attempt child sources could not be verified",
        }
    children, proofs = discovered
    try:
        base_sha = run_git(
            ["rev-parse", "--verify", ctx.base_branch],
            cwd=ctx.original_root,
        ).stdout.strip()
    except (subprocess.CalledProcessError, OSError):
        return None
    selection = select_attempt_children(
        attempts,
        base_sha,
        children,
        recover_published=getattr(ctx.config, "stale_read_gate", "advisory")
        == "required",
        allow_remote_ci=getattr(ctx.config, "ci_evidence_source", "local") == "remote",
    )
    return evaluate_attempt_selection_early_exit(ctx, selection, proofs)


def evaluate_attempt_selection_early_exit(
    ctx: IntegrationContext,
    selection: AttemptSelection,
    proofs: dict[int, TaskIntegrationProof],
) -> IntegrationReport | None:
    """Evaluate a selected open attempt and return an early report if non-finalizable."""
    if selection.fail_closed:
        return {
            "status": IntegrationStatus.REVIEW_GATE_BLOCKED,
            "error": "existing attempt needs trusted invalidation",
        }
    if selection.invalidated and not all(
        inv.state is None and inv.remote_ci_state is not None
        for inv in selection.invalidated
    ):
        return {
            "status": IntegrationStatus.REVIEW_GATE_BLOCKED,
            "error": "existing attempt needs trusted invalidation",
        }
    reusable = selection.reusable
    if reusable is None or reusable.state is None:
        return None
    state = reusable.state
    if state.phase in TERMINAL_PASSED_PHASES:
        return None
    _apply_restored_children(
        ctx,
        state.parent_issue_number,
        state.base_sha,
        state.child_sources,
        reusable,
        selection,
        proofs,
    )
    ctx.semantic_review_state = state
    ctx.semantic_review_override = reusable.override
    status = (
        IntegrationStatus.SEMANTIC_REVIEW_PENDING
        if state.phase in ACTIVE_PENDING_PHASES
        else IntegrationStatus.REVIEW_GATE_BLOCKED
    )
    return {
        "status": status,
        "error": "integration attempt is not finalizable",
    }


def get_cached_child_review_gate_outcome(
    ctx: IntegrationContext,
    issue_number: int,
    *,
    fetch_outcome=None,
) -> OutcomeLookupResult:
    fetcher = (
        fetch_child_review_gate_outcome if fetch_outcome is None else fetch_outcome
    )
    if ctx.outcome_cache is not None:
        cached = ctx.outcome_cache.get_outcome_lookup(issue_number, None)
        if cached is not None:
            return cached
        result = fetcher(ctx.forge, issue_number)
        if result.state is not OutcomeLookupState.UNKNOWN:
            ctx.outcome_cache.set_outcome_lookup(issue_number, None, result)
        return result
    cached = ctx.child_review_gate_cache.get(issue_number)
    if cached is not None:
        return cached
    result = fetcher(ctx.forge, issue_number)
    ctx.child_review_gate_cache[issue_number] = result
    return result


def _evidence_missing(task: Task, integration_oid: str) -> ChildReviewGateFailure:
    return ChildReviewGateFailure(
        issue_number=task.issue_number,
        subtask_id=task.subtask_id,
        reason=REASON_INTEGRATION_EVIDENCE_MISSING,
        expected_sha=integration_oid or None,
    )


def build_child_review_gate_input(
    task: Task,
    integration_oid: str,
    resolution: TaskBranchResolution | None,
    lookup_result: OutcomeLookupResult,
) -> ChildReviewGateInput | ChildReviewGateFailure:
    """事前・最終ゲート共通の入力組み立て（#2435）。

    削除済み・マージ確認済み子PRの復旧経路では、親への到達性は
    マージコミットOID（integration_oid）で、Outcome/レビュー照合は
    同じPRの検証済みHEAD（head_sha）で行う。通常経路は従来通り
    fetchした先端OIDを使う。Outcome自身から期待SHAは作らない。
    """
    pr = resolution.pr if resolution is not None else None
    is_recovery_candidate = (
        resolution is not None
        and resolution.source is ResolutionSource.PR_FALLBACK
        and resolution.canonical_state is CanonicalBranchState.ABSENT
        and pr is not None
        and pr.state.upper() == "MERGED"
    )
    if not is_recovery_candidate:
        return ChildReviewGateInput(
            issue_number=task.issue_number,
            subtask_id=task.subtask_id,
            expected_commit_oid=integration_oid,
            lookup_result=lookup_result,
        )
    assert pr is not None
    if pr.merge_commit_oid != integration_oid or not is_commit_oid(pr.head_sha):
        return _evidence_missing(task, integration_oid)
    record = lookup_result.record
    if record is not None and record.pr is not None and record.pr != pr.number:
        return _evidence_missing(task, integration_oid)
    return ChildReviewGateInput(
        issue_number=task.issue_number,
        subtask_id=task.subtask_id,
        expected_commit_oid=pr.head_sha,
        lookup_result=lookup_result,
    )


def _recover_resolution_after_restart(
    ctx: IntegrationContext,
    task: Task,
    *,
    branch_name: str,
    integration_oid: str,
    lookup_result: OutcomeLookupResult,
) -> TaskBranchResolution | ChildReviewGateFailure | None:
    """resolution欠落のPR_FALLBACK証明で、必要な時だけ元PRを再照会する。

    Outcome HEADと統合OIDが一致する通常のfetch済みHEAD証明では再照会
    しない。不一致のときだけマージOID証明の可能性を検証し、欠落・曖昧は
    integration_evidence_missing、照会不能は lookup_unknown で止める。
    """
    record = lookup_result.record
    if record is None or record.head_sha == integration_oid:
        return None
    branch_source = TaskBranchSource(
        ctx.original_root,
        ctx.forge,
        ctx.task_branch_resolver or TaskBranchResolver(()),
    )
    try:
        pr = branch_source.recover_merged_child_pr(
            task,
            ctx.base_branch,
            branch_name=branch_name,
            merge_commit_oid=integration_oid,
        )
    except MergedPrRecoveryLookupError:
        return ChildReviewGateFailure(
            issue_number=task.issue_number,
            subtask_id=task.subtask_id,
            reason=REASON_LOOKUP_UNKNOWN,
            expected_sha=integration_oid,
        )
    if pr is None:
        return _evidence_missing(task, integration_oid)
    return TaskBranchResolution(
        issue_number=task.issue_number,
        canonical_branch=branch_name,
        branch_name=pr.head_ref,
        source=ResolutionSource.PR_FALLBACK,
        canonical_state=CanonicalBranchState.ABSENT,
        pr=pr,
    )


def _build_gate_entry(
    ctx: IntegrationContext,
    task: Task | None,
    subtask_id: str,
    *,
    fetch_outcome=None,
) -> ChildReviewGateInput | ChildReviewGateFailure:
    proof = None if task is None else ctx.merged_task_proofs.get(task.issue_number)
    receipt = (
        None
        if task is None
        else ctx.task_merge_receipts.get(
            task.issue_number, proof.merge_receipt if proof else None
        )
    )
    integration_oid = (
        receipt.fetched_commit_oid if receipt else (proof.source_sha if proof else "")
    )
    if task is None or not integration_oid:
        return ChildReviewGateFailure(
            issue_number=None if task is None else task.issue_number,
            subtask_id=subtask_id,
            reason=REASON_INTEGRATION_EVIDENCE_MISSING,
        )
    lookup_result = get_cached_child_review_gate_outcome(
        ctx, task.issue_number, fetch_outcome=fetch_outcome
    )
    resolution = proof.resolution if proof else None
    source = (
        proof.source
        if proof
        else (receipt.source if receipt else ResolutionSource.CANONICAL)
    )
    if resolution is None and source is ResolutionSource.PR_FALLBACK:
        branch_name = (
            proof.branch_name if proof else (receipt.branch_name if receipt else "")
        )
        recovered = _recover_resolution_after_restart(
            ctx,
            task,
            branch_name=branch_name,
            integration_oid=integration_oid,
            lookup_result=lookup_result,
        )
        if isinstance(recovered, ChildReviewGateFailure):
            return recovered
        resolution = recovered
    return build_child_review_gate_input(
        task, integration_oid, resolution, lookup_result
    )


def build_child_review_gate_inputs(
    ctx: IntegrationContext,
    *,
    fetch_outcome=None,
) -> tuple[list[ChildReviewGateInput], list[ChildReviewGateFailure]]:
    tasks_by_subtask = {
        task.subtask_id: task for task in ctx.active_done_tasks if task.subtask_id
    }
    gate_inputs: list[ChildReviewGateInput] = []
    failures: list[ChildReviewGateFailure] = []
    for subtask_id in ctx.merged_tasks:
        built = _build_gate_entry(
            ctx,
            tasks_by_subtask.get(subtask_id),
            subtask_id,
            fetch_outcome=fetch_outcome,
        )
        if isinstance(built, ChildReviewGateFailure):
            failures.append(built)
        else:
            gate_inputs.append(built)
    return gate_inputs, failures


def decide_child_review_gate_for_ctx(
    ctx: IntegrationContext,
    *,
    fetch_outcome=None,
) -> ChildReviewGateDecision:
    if ctx.config.child_review_gate == "off":
        return ChildReviewGateDecision(passed=True)
    inputs, failures = build_child_review_gate_inputs(ctx, fetch_outcome=fetch_outcome)
    return decide_child_review_gate(inputs, precomputed_failures=failures)


def _parse_porcelain_deletion_lines(
    stdout: str,
    ref_to_branch: dict[str, str],
) -> tuple[dict[str, ConditionalBranchDeletionResult], list[str]]:
    results: dict[str, ConditionalBranchDeletionResult] = {}
    lease_rejected_refs: list[str] = []
    for line in stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        flag, ref_pair, summary = parts[0], parts[1], parts[2].lower()
        _, sep, target_ref = ref_pair.partition(":")
        if not sep or target_ref not in ref_to_branch:
            continue
        branch = ref_to_branch[target_ref]
        if flag == "-":
            results[branch] = ConditionalBranchDeletionResult.DELETED
        elif flag == "!":
            if "remote ref does not exist" in summary:
                results[branch] = ConditionalBranchDeletionResult.ALREADY_ABSENT
            elif "stale info" in summary or (
                "[rejected]" in summary and "[remote rejected]" not in summary
            ):
                lease_rejected_refs.append(target_ref)
            elif "[remote rejected]" in summary:
                results[branch] = ConditionalBranchDeletionResult.DENIED
            else:
                results[branch] = ConditionalBranchDeletionResult.FAILED
    return results, lease_rejected_refs


def _classify_batch_lease_rejections(
    repository_root: Path,
    lease_rejected_refs: list[str],
    ref_to_branch: dict[str, str],
) -> dict[str, ConditionalBranchDeletionResult]:
    if not lease_rejected_refs:
        return {}
    try:
        listed = run_git(
            ["ls-remote", "--heads", "origin", *lease_rejected_refs],
            cwd=repository_root,
            check=False,
        )
    except OSError:
        return {
            ref_to_branch[ref]: ConditionalBranchDeletionResult.FAILED
            for ref in lease_rejected_refs
        }
    if listed.returncode != 0:
        return {
            ref_to_branch[ref]: ConditionalBranchDeletionResult.FAILED
            for ref in lease_rejected_refs
        }
    present_refs = {
        parts[1]
        for line in listed.stdout.splitlines()
        if len(parts := line.split()) >= 2
    }
    return {
        ref_to_branch[ref]: (
            ConditionalBranchDeletionResult.TIP_MISMATCH
            if ref in present_refs
            else ConditionalBranchDeletionResult.ALREADY_ABSENT
        )
        for ref in lease_rejected_refs
    }


def batch_delete_remote_branches_if_match(
    repository_root: Path,
    items: Sequence[tuple[str, str]],
) -> dict[str, ConditionalBranchDeletionResult]:
    """Delete multiple remote branches in one non-atomic porcelain push."""
    results: dict[str, ConditionalBranchDeletionResult] = {}
    ref_to_branch: dict[str, str] = {}
    leases: list[str] = []
    refspecs: list[str] = []
    for branch, expected_sha in items:
        try:
            safe_branch = validate_ref_name(branch)
        except ValueError:
            results[branch] = ConditionalBranchDeletionResult.FAILED
            continue
        if not is_commit_oid(expected_sha):
            results[branch] = ConditionalBranchDeletionResult.FAILED
            continue
        ref = f"refs/heads/{safe_branch}"
        ref_to_branch[ref] = branch
        leases.append(f"--force-with-lease={ref}:{expected_sha.lower()}")
        refspecs.append(f":{ref}")
    if not refspecs:
        return results
    try:
        pushed = run_git(
            ["push", "--porcelain", *leases, "origin", *refspecs],
            cwd=repository_root,
            check=False,
        )
    except OSError:
        for branch in ref_to_branch.values():
            results[branch] = ConditionalBranchDeletionResult.FAILED
        return results
    parsed, lease_rejected_refs = _parse_porcelain_deletion_lines(
        pushed.stdout, ref_to_branch
    )
    results.update(parsed)
    results.update(
        _classify_batch_lease_rejections(
            repository_root, lease_rejected_refs, ref_to_branch
        )
    )
    fallback = (
        ConditionalBranchDeletionResult.DELETED
        if pushed.returncode == 0
        else ConditionalBranchDeletionResult.FAILED
    )
    for branch in ref_to_branch.values():
        results.setdefault(branch, fallback)
    return results


def verify_already_integrated(ctx: IntegrationContext) -> bool:
    """`ctx.merged_tasks`の全ブランチが実際に`base_branch`へ含まれているか検証する。"""
    if not ctx.merged_tasks:
        return False
    base_branch_name = ctx.base_branch.removeprefix("origin/")
    task_by_subtask_id = {
        task.subtask_id: task for task in ctx.active_done_tasks if task.subtask_id
    }
    for subtask_id in ctx.merged_tasks:
        task = task_by_subtask_id.get(subtask_id)
        if task is None:
            return False
        receipt = ctx.task_merge_receipts.get(task.issue_number)
        if receipt is None or not receipt.allows(BranchCapability.VERIFY_MERGED):
            return False
        try:
            if not ctx.forge.is_merge_commit_reachable_from(
                receipt.fetched_commit_oid, base_branch_name
            ):
                return False
        except Exception as error:  # noqa: BLE001 - boundary: report verification failure instead of accepting unverified integration
            print(
                "Warning: Failed to verify whether fetched commit "
                f"{receipt.fetched_commit_oid} was already integrated into "
                f"{base_branch_name}: {error}",
                file=sys.stderr,
            )
            return False
    return True


def comment_on_merge_failure(ctx: IntegrationContext, error: Exception) -> None:
    task_by_subtask_id = {
        task.subtask_id: task for task in ctx.active_done_tasks if task.subtask_id
    }
    for subtask_id in ctx.merged_tasks:
        task = task_by_subtask_id.get(subtask_id)
        if task is None:
            continue
        try:
            ctx.forge.add_comment(
                task.issue_number,
                (
                    "Integratorによる統合PR "
                    f"#{ctx.integration_pr_number} の親ブランチ更新に失敗しました"
                    f"（{error}）。次回のディスパッチサイクルで自動的に"
                    "再試行されます。ブランチ保護や権限設定に起因する場合は、"
                    "人間による確認が必要です。"
                ),
            )
        except Exception as comment_error:  # noqa: BLE001 - boundary: report a failed diagnostic comment without masking merge failure
            print(
                "Warning: Failed to comment on merge failure for issue "
                f"#{task.issue_number}: {comment_error}",
                file=sys.stderr,
            )


def record_parent_branch_staleness(ctx: IntegrationContext, error: Exception) -> None:
    parent_issue_number = ctx.config.parent_issue_number
    try:
        ctx.forge.add_comment(
            parent_issue_number,
            (
                "⚠️ 親ブランチの陳腐化を検知しました（CAS拒否）\n\n"
                f"統合PR #{ctx.integration_pr_number} による `{ctx.base_branch.removeprefix('origin/')}` への更新が、"
                f"第三者による先行pushのためnon-fast-forwardで拒否されました（{error}）。親ブランチへの部分マージは残っていません。次回のディスパッチサイクルで自動的に再試行されます。"
            ),
        )
    except Exception as comment_error:  # noqa: BLE001 - boundary: report failed stale-parent notice delivery
        print(
            f"Warning: Failed to comment on merge failure for parent issue #{ctx.config.parent_issue_number}: {comment_error}",
            file=sys.stderr,
        )


def close_merged_child_issues(
    ctx: IntegrationContext,
    resolve_delivery,
    subtask_ids: set[str] | None = None,
) -> list[int]:
    closed_issues: list[int] = []
    task_by_subtask_id = {
        task.subtask_id: task for task in ctx.active_done_tasks if task.subtask_id
    }
    base_branch = ctx.base_branch.removeprefix("origin/")
    for subtask_id in ctx.merged_tasks:
        if subtask_ids is not None and subtask_id not in subtask_ids:
            continue
        task = task_by_subtask_id.get(subtask_id)
        if task is None:
            continue
        delivery, comment = resolve_delivery(
            ctx.forge, task.issue_number, ctx.integration_pr_number, base_branch
        )
        if not delivery.can_close:
            print(
                f"Warning: Deferred closing issue #{task.issue_number}: "
                f"notice delivery deferred ({delivery.value})",
                file=sys.stderr,
            )
            continue
        try:
            ctx.forge.close_issue(task.issue_number, "completed", comment=comment)
            closed_issues.append(task.issue_number)
            if ctx.outcome_cache is not None:
                ctx.outcome_cache.invalidate_issue(task.issue_number)
        except Exception as error:  # noqa: BLE001 - boundary: report child close failure while retaining integration evidence
            print(
                f"Warning: Failed to close issue #{task.issue_number} after auto-merge: {error} "
                f"(will retry next cycle or close issue #{task.issue_number} manually)",
                file=sys.stderr,
            )
    return closed_issues
