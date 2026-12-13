"""Observation, approval verification, and safe execution for recovery plans (#2442)."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path

from orchestune.blocked_report import classify_comments
from orchestune.claim.workspace import ClaimWorkspace, resolve_claim_workspace
from orchestune.forge import Forge
from orchestune.infra.process_utils import run_state_lock
from orchestune.issue_parsing import find_children_by_parent
from orchestune.labels import StatusLabel
from orchestune.ledger.run_state import RunState, load_run_state_readonly
from orchestune.models import PrRecord
from orchestune.outcome_record import find_child_outcome_record
from orchestune.ownership_contracts import CompleteStage
from orchestune.pr_link_notice import pr_matches_issue
from orchestune.recovery.contracts import RecoveryRequest
from orchestune.recovery.diagnose import RecoveryObservation, observe_recovery
from orchestune.recovery.plan_builder import build_recovery_plan
from orchestune.recovery.plan_contracts import (
    ALLOWED_AUTOMATED_ACTIONS,
    RecoveryPlanDocument,
    RecoveryPlanInput,
    RecoveryPlanOutcome,
    RecoveryPlanRequest,
)
from orchestune.recovery.service import recover_claim

_REVIEWED_SHA_RE = re.compile(
    r"(?:reviewed_sha|expected_sha|head|sha)=([0-9a-fA-F]{7,40})"
)
_GATE_FAILURE_ROW_RE = re.compile(
    r"^\|\s*#(\d+)\s*\|[^|]*\|\s*`([^`]+)`\s*\|\s*(?:`([0-9a-fA-F]{7,40})`|—)\s*\|"
)
_CONFLICT_BRANCH_RE = re.compile(r"parent/issue-\d+")
_CONFLICT_FILE_LINE_RE = re.compile(r"^\s*[-*]\s+`([^`\n]+)`\s*$")
_HANDOFF_STAGES = frozenset(
    {
        CompleteStage.HANDED_OFF_TO_GC.value,
        "handoff_ready",
        "handed_off",
        "completed",
    }
)


def _extract_gate_failure_rows(
    bodies: Sequence[str],
) -> list[tuple[int, str, str | None]]:
    rows: list[tuple[int, str, str | None]] = []
    for body in bodies:
        for line in body.splitlines():
            row = _GATE_FAILURE_ROW_RE.match(line.strip())
            if row:
                rows.append((int(row.group(1)), row.group(2), row.group(3)))
    return rows


def _is_conflict_resolved_notice(body: str) -> bool:
    return (
        "マージ競合が解消されたことを確認しました" in body
        or "conflict_resolved" in body
    )


def _extract_comment_facts(
    bodies: Sequence[str],
) -> tuple[str | None, str | None, str | None, tuple[str, ...]]:
    recorded_sha: str | None = None
    gate_reason: str | None = None
    conflict_branch: str | None = None
    conflict_files: list[str] = []
    for _child, reason, _target_sha in _extract_gate_failure_rows(bodies):
        if reason == "sha_mismatch":
            gate_reason = "sha_mismatch"
    for body in bodies:
        if _is_conflict_resolved_notice(body):
            if gate_reason == "final_pr_conflict":
                gate_reason = None
            conflict_branch = None
            conflict_files.clear()
            continue
        has_conflict = "final_pr_conflict" in body or "final-pr-base-conflict" in body
        if "sha_mismatch" in body:
            gate_reason = "sha_mismatch"
        if has_conflict:
            gate_reason = gate_reason or "final_pr_conflict"
            conflict_files.clear()
            for line in body.splitlines():
                file_match = _CONFLICT_FILE_LINE_RE.match(line)
                if file_match and file_match.group(1) not in conflict_files:
                    conflict_files.append(file_match.group(1))
            branch_match = _CONFLICT_BRANCH_RE.search(body)
            conflict_branch = branch_match.group(0) if branch_match else None
        sha_match = _REVIEWED_SHA_RE.search(body)
        if sha_match and recorded_sha is None:
            recorded_sha = sha_match.group(1)
    return recorded_sha, gate_reason, conflict_branch, tuple(conflict_files)


def _resolve_target_issue(
    forge: Forge | None, requested_issue: int
) -> tuple[int | None, int | None, tuple[int, ...], tuple[str, ...]]:
    if forge is None:
        return requested_issue, None, (), ()
    try:
        found = find_children_by_parent(forge, requested_issue)
    except Exception:  # noqa: BLE001 - fall back to direct issue observation when child query is unsupported
        return requested_issue, None, (), ()
    if not found.issues:
        return requested_issue, None, (), ()
    blocked = sorted(
        child.number
        for child in found.issues
        if child.state.upper() == "OPEN"
        and StatusLabel.BLOCKED_HUMAN_REVIEW.value in child.labels
    )
    if len(blocked) == 1:
        return blocked[0], requested_issue, (blocked[0],), ()
    if len(blocked) > 1:
        return None, requested_issue, tuple(blocked), ()
    return requested_issue, None, (), ()


def _read_comments(
    forge: Forge | None, issue_number: int
) -> tuple[list[str], tuple[str, ...]]:
    if forge is None:
        return [], ()
    try:
        raw_comments = forge.list_all_issue_comments(issue_number)
    except Exception as error:  # noqa: BLE001 - capture API error into plan observation
        return [], (f"comments_read_failed: {error}",)
    if not isinstance(raw_comments, list):
        return [], ("comments_read_failed: invalid response",)
    bodies: list[str] = []
    for item in raw_comments:
        if isinstance(item, dict) and isinstance(item.get("body"), str):
            bodies.append(item["body"])
    return bodies, ()


def _select_pr_record(
    forge: Forge | None,
    diag: RecoveryObservation,
    candidate_issues: Sequence[int],
) -> tuple[PrRecord | None, tuple[str, ...]]:
    if forge is None:
        return None, ()
    try:
        prs = forge.list_open_prs()
    except Exception as error:  # noqa: BLE001 - capture PR query failure into plan observation
        return None, (f"pr_read_failed: {error}",)
    for issue_num in candidate_issues:
        matched = sorted(
            (pr for pr in prs if pr_matches_issue(pr, issue_num)),
            key=lambda item: item.number,
        )
        if matched:
            return matched[0], ()
    if diag.open_prs:
        for pr in prs:
            if pr.number in diag.open_prs:
                return pr, ()
    for issue_num in ():
        matched = sorted(
            (pr for pr in prs if pr_matches_issue(pr, issue_num)),
            key=lambda item: item.number,
        )
        if matched:
            return matched[0], ()
    return None, ()


def _active_claim_id_for_issue(state: RunState, issue_num: int) -> str | None:
    for active in state.active_worktrees.values():
        if active.core.issue_number == issue_num and active.claim.claim_id:
            return active.claim.claim_id
    return None


def _journal_entry_handed_off(
    entry: object, issue_num: int, active_claim_id: str | None
) -> bool:
    getter = entry.get if isinstance(entry, dict) else lambda k: getattr(entry, k, None)
    if getter("issue_number") != issue_num:
        return False
    entry_gen = getter("generation_id") or getter("claim_id")
    if active_claim_id is not None and entry_gen != active_claim_id:
        return False
    raw_stage = getter("stage")
    stage = getattr(raw_stage, "value", raw_stage)
    return bool(
        getter("handoff_ready") is True
        or getter("completion_handoff_ready") is True
        or stage in _HANDOFF_STAGES
        or getter("posting_evidence")
    )


def _child_outcome_head_sha(
    forge: Forge | None, issue_num: int, active_claim_id: str | None = None
) -> str | None:
    if forge is None:
        return None
    try:
        raw = forge.list_all_issue_comments(issue_num)
    except Exception:  # noqa: BLE001 - ignore child comment lookup errors here
        return None
    if not isinstance(raw, list):
        return None
    record = find_child_outcome_record(raw, issue_num)
    if record is None:
        return None
    if active_claim_id is not None and record.claim_id != active_claim_id:
        return None
    return record.head_sha or None


def _issue_has_handoff_evidence(
    issue_num: int,
    state: RunState,
    forge: Forge | None,
) -> bool:
    active_claim_id = _active_claim_id_for_issue(state, issue_num)
    if active_claim_id is None and any(
        cw.issue_number == issue_num for cw in state.completed_worktrees
    ):
        return True
    if any(
        _journal_entry_handed_off(entry, issue_num, active_claim_id)
        for entry in state.completion_journal.values()
    ):
        return True
    return _child_outcome_head_sha(forge, issue_num, active_claim_id) is not None


def _derive_review_and_ci(
    pr: PrRecord | None,
    recorded_sha: str | None,
    gate_reason: str | None,
    categories: Sequence[str],
) -> tuple[str | None, str | None]:
    review_state: str | None = None
    if gate_reason == "sha_mismatch" or (
        recorded_sha
        and pr
        and pr.head_sha
        and not pr.head_sha.startswith(recorded_sha)
        and not recorded_sha.startswith(pr.head_sha)
    ):
        review_state = "sha_mismatch"
    elif "semantic-review" in categories:
        review_state = "in_progress" if pr and pr.review_decision == "" else "missing"
    elif "child-review-gate" in categories:
        review_state = "missing"
    elif pr and pr.review_decision == "APPROVED":
        review_state = "passed"
    ci_state: str | None = None
    if pr is not None:
        ci_state = "passed" if pr.is_ci_passing else "failed"
    return review_state, ci_state


def _collect_contradictions(diag: RecoveryObservation) -> tuple[str, ...]:
    items: list[str] = []
    if diag.claim_id and diag.marker_present and not diag.marker_matches_generation:
        items.append("marker_generation_mismatch")
    return tuple(items)


def _extract_pr_review_kwargs(
    diag: RecoveryObservation,
    bodies: Sequence[str],
    pr: PrRecord | None,
    handoff_completed: bool,
    child_reviewed_sha: str | None = None,
) -> dict[str, object]:
    counts = classify_comments(bodies) if bodies else {}
    cat_set = {k for k, v in counts.items() if v > 0}
    if any(
        "orchestune:notice:semantic-review:" in body
        or "orchestune:semantic-review" in body
        for body in bodies
    ):
        cat_set.add("semantic-review")
    categories = tuple(sorted(cat_set))
    comment_sha, gate_reason, conflict_branch, conflict_files = _extract_comment_facts(
        bodies
    )
    recorded_sha = child_reviewed_sha or comment_sha
    review_state, ci_state = _derive_review_and_ci(
        pr, recorded_sha, gate_reason, categories
    )
    return {
        "marker_categories": categories,
        "handoff_completed": handoff_completed,
        "pr_number": pr.number if pr else (diag.open_prs[0] if diag.open_prs else None),
        "pr_head_sha": (pr.head_sha or None) if pr else None,
        "pr_base_sha": (pr.base_ref or None) if pr else None,
        "recorded_review_sha": recorded_sha,
        "review_state": review_state,
        "ci_state": ci_state,
        "gate_reason": gate_reason,
        "conflict_branch": conflict_branch,
        "conflict_files": conflict_files,
    }


def _build_plan_input_from_diag(
    *,
    target_scope: tuple[int, int, int | None, tuple[int, ...]],
    state: RunState,
    workspace: ClaimWorkspace,
    diag: RecoveryObservation,
    bodies: Sequence[str],
    pr: PrRecord | None,
    errors: Sequence[str],
    handoff_state: tuple[bool, str | None],
) -> RecoveryPlanInput:
    requested_issue, target_issue, parent_issue, candidates = target_scope
    handoff_completed, child_reviewed_sha = handoff_state
    other_reservations = sum(
        1
        for active in state.active_worktrees.values()
        if active.core.issue_number != target_issue
    )
    pr_kwargs = _extract_pr_review_kwargs(
        diag, bodies, pr, handoff_completed, child_reviewed_sha
    )
    return RecoveryPlanInput(
        repository_id=workspace.repository_identity,
        requested_issue_number=requested_issue,
        target_issue_number=target_issue,
        parent_issue_number=parent_issue,
        candidate_children=candidates,
        issue_state=diag.issue_state if isinstance(diag.issue_state, str) else None,
        issue_labels=diag.issue_labels,
        claim_id=diag.claim_id,
        claim_generation=diag.claim_id,
        owner_kind=diag.owner_kind,
        pid=diag.pid,
        worker_alive=diag.process_alive,
        external_id=diag.external_id,
        external_stop_confirmed=diag.existing_release_receipt_external_linked,
        worktree_exists=diag.worktree_exists,
        repo_matches=diag.repo_matches,
        marker_present=diag.marker_present,
        marker_matches_generation=diag.marker_matches_generation,
        completion_id=diag.completion_id,
        completion_stage=diag.completion_stage,
        uncommitted_changes=diag.worktree_status == "dirty",
        other_reservations_count=other_reservations,
        observation_errors=tuple(errors),
        contradictions=_collect_contradictions(diag),
        **pr_kwargs,  # type: ignore[arg-type]
    )


def _resolve_handoff_state(
    target_issue: int,
    gate_children: Sequence[int],
    diag_ready: bool,
    state: RunState,
    forge: Forge | None,
) -> tuple[bool, str | None]:
    if gate_children:
        primary_child = gate_children[0]
        active_id = _active_claim_id_for_issue(state, primary_child)
        completed = _issue_has_handoff_evidence(primary_child, state, forge)
        reviewed_sha = _child_outcome_head_sha(forge, primary_child, active_id)
        return completed, reviewed_sha
    completed = diag_ready or _issue_has_handoff_evidence(target_issue, state, forge)
    return completed, None


def _observe_plan_input(
    requested_issue: int,
    state: RunState,
    workspace: ClaimWorkspace,
    cwd: Path,
    forge: Forge | None,
) -> RecoveryPlanInput:
    target_issue, parent_issue, candidates, parent_errors = _resolve_target_issue(
        forge, requested_issue
    )
    if target_issue is None:
        return RecoveryPlanInput(
            repository_id=workspace.repository_identity,
            requested_issue_number=requested_issue,
            target_issue_number=None,
            parent_issue_number=parent_issue,
            candidate_children=candidates,
            observation_errors=parent_errors,
        )
    diag = observe_recovery(target_issue, state, workspace, cwd, forge=forge)
    bodies, comment_errors = _read_comments(forge, target_issue)
    gate_children = [row[0] for row in _extract_gate_failure_rows(bodies)]
    pr, pr_errors = _select_pr_record(forge, diag, [*gate_children, target_issue])
    handoff_completed, child_reviewed_sha = _resolve_handoff_state(
        target_issue, gate_children, diag.completion_handoff_ready, state, forge
    )
    errors = list(parent_errors) + list(comment_errors) + list(pr_errors)
    if diag.forge_error:
        errors.append(f"forge_error: {diag.forge_error}")
    if diag.remote_check_error:
        errors.append(f"remote_check_error: {diag.remote_check_error}")
    return _build_plan_input_from_diag(
        target_scope=(requested_issue, target_issue, parent_issue, candidates),
        state=state,
        workspace=workspace,
        diag=diag,
        bodies=bodies,
        pr=pr,
        errors=errors,
        handoff_state=(handoff_completed, child_reviewed_sha),
    )


def _find_restore_receipt_key(
    state: RunState, repository_id: str, issue_number: int, claim_id: str | None
) -> str | None:
    prefix = f"{repository_id}::{issue_number}::"
    for key in reversed(list(state.recovery_receipts)):
        if key.startswith(prefix) and "restore-marker" in key:
            if claim_id is None or claim_id in key:
                return key
    return None


def _matches_already_restored(
    fresh_obs: RecoveryPlanInput, approved_digest: str
) -> bool:
    if not (
        fresh_obs.claim_id
        and fresh_obs.marker_present
        and fresh_obs.marker_matches_generation
        and not fresh_obs.worker_alive
        and not fresh_obs.observation_errors
        and not fresh_obs.contradictions
    ):
        return False
    return any(
        build_recovery_plan(
            replace(
                fresh_obs,
                marker_present=False,
                marker_matches_generation=matched,
            )
        ).digest
        == approved_digest
        for matched in (False, True)
    )


def _apply_approved_plan(
    request: RecoveryPlanRequest,
    workspace: ClaimWorkspace,
    cwd: Path,
    forge: Forge | None,
) -> RecoveryPlanOutcome:
    assert request.approve_plan is not None
    approved = request.approve_plan.strip()
    with run_state_lock(workspace.lock_path, timeout=request.timeout_seconds):
        fresh_state = load_run_state_readonly(workspace.run_state_path)
        fresh_obs = _observe_plan_input(
            request.issue_number, fresh_state, workspace, cwd, forge
        )
        fresh_plan = build_recovery_plan(fresh_obs)
        if _matches_already_restored(fresh_obs, approved):
            return RecoveryPlanOutcome(
                ok=True,
                status="already_satisfied",
                plan=fresh_plan,
                execution_result={
                    "action": "no_op",
                    "claim_id": fresh_obs.claim_id,
                    "completion_id": fresh_obs.completion_id,
                },
                message="marker is already restored for this generation; skipped duplicate apply",
            )
        if fresh_plan.digest != approved:
            return RecoveryPlanOutcome(
                ok=False,
                status="held",
                plan=fresh_plan,
                message="plan digest mismatch; state changed since preview — re-run --plan",
            )
        return _execute_verified_steps(
            request, workspace, cwd, forge, fresh_obs, fresh_plan
        )


def _verify_restore_postcondition(
    request: RecoveryPlanRequest,
    workspace: ClaimWorkspace,
    cwd: Path,
    forge: Forge | None,
    obs: RecoveryPlanInput,
    restore_ok: bool,
    restore_reason: str | None,
) -> RecoveryPlanOutcome:
    assert obs.target_issue_number is not None
    post_state = load_run_state_readonly(workspace.run_state_path)
    post_obs = _observe_plan_input(
        request.issue_number, post_state, workspace, cwd, forge
    )
    post_plan = build_recovery_plan(post_obs)
    if not restore_ok or not (
        post_obs.marker_present
        and post_obs.marker_matches_generation
        and post_obs.claim_id == obs.claim_id
    ):
        return RecoveryPlanOutcome(
            ok=False,
            status="held",
            plan=post_plan,
            message=restore_reason
            or "postcondition verification failed after marker restore",
        )
    receipt_key = _find_restore_receipt_key(
        post_state, workspace.repository_identity, obs.target_issue_number, obs.claim_id
    )
    return RecoveryPlanOutcome(
        ok=True,
        status="applied",
        plan=post_plan,
        execution_result={
            "action": "restore_marker",
            "claim_id": obs.claim_id,
            "completion_id": obs.completion_id,
            "receipt_key": receipt_key,
        },
        message="restored missing claim marker and verified claim generation",
    )


def _execute_verified_steps(
    request: RecoveryPlanRequest,
    workspace: ClaimWorkspace,
    cwd: Path,
    forge: Forge | None,
    obs: RecoveryPlanInput,
    plan: RecoveryPlanDocument,
) -> RecoveryPlanOutcome:
    executable = [step for step in plan.steps if step.mode == "executable"]
    if not executable:
        return RecoveryPlanOutcome(
            ok=False,
            status="held",
            plan=plan,
            message="plan has no executable automatic steps; manual or waiting action required",
        )
    if any(step.action not in ALLOWED_AUTOMATED_ACTIONS for step in executable):
        return RecoveryPlanOutcome(
            ok=False,
            status="held",
            plan=plan,
            message="plan contains an action outside the allowed automated set",
        )
    assert obs.target_issue_number is not None
    res = recover_claim(
        RecoveryRequest(
            issue_number=obs.target_issue_number,
            to="restore-marker",
            apply=True,
            state_path=request.state_path,
            timeout_seconds=request.timeout_seconds,
        ),
        cwd=cwd,
        forge=forge,
    )
    return _verify_restore_postcondition(
        request, workspace, cwd, forge, obs, res.success, res.reason
    )


def run_recovery_plan(
    request: RecoveryPlanRequest,
    *,
    cwd: str | Path | None = None,
    forge: Forge | None = None,
    forge_factory: Callable[[], Forge] | None = None,
) -> RecoveryPlanOutcome:
    """Generate a deterministic recovery plan or safely apply an approved digest."""
    request.validate()
    workspace = resolve_claim_workspace(cwd, explicit_state_path=request.state_path)
    current = Path(cwd or Path.cwd()).resolve()
    active_forge = (
        forge
        if forge is not None
        else (forge_factory() if forge_factory is not None else None)
    )
    if request.apply:
        return _apply_approved_plan(request, workspace, current, active_forge)
    state = load_run_state_readonly(workspace.run_state_path)
    obs = _observe_plan_input(
        request.issue_number, state, workspace, current, active_forge
    )
    plan = build_recovery_plan(obs)
    ok = plan.cause not in {
        "observation_error",
        "contradictory_evidence",
        "insufficient_evidence",
    }
    return RecoveryPlanOutcome(ok=ok, status="planned" if ok else "held", plan=plan)
