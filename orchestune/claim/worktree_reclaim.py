"""Verified takeover of a worktree retained by a GC-released generation (#1381).

GC keeps a dirty blocked/not-needed worktree and its claim marker when it
releases the generation, and saves a ``gc-release`` receipt in the same
run_state write. A later claim of the same Issue may move that marker to its
new generation only when the receipt still matches the immutable completion
evidence, the old execution is stopped and every retained change fits the new
reservation. Anything less leaves the worktree untouched for a human.

The takeover is recorded on the receipt as ``prepared`` before the marker
moves, ``active_saved`` with the new reservation and ``completed`` once the
claim is finalized, so an interrupted claim resumes with the same old/new pair.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, Literal

from orchestune.branch_naming import (
    CLOUD_ROUTINE_TASK_BRANCH_PREFIX,
    build_task_branch_name,
)
from orchestune.claim.contracts import ClaimRequest
from orchestune.claim.local_identity import (
    registered_claim_path,
    validate_claim_worktree,
)
from orchestune.claim.preflight import PreflightDecision
from orchestune.claim.workspace import ClaimWorkspace
from orchestune.infra.git_cli import resolve_local_or_remote_branch, run_git
from orchestune.infra.process_utils import is_process_alive
from orchestune.ledger.completion_records import InvalidLedgerRecord
from orchestune.ledger.completion_reservations import completion_handoff_matches_active
from orchestune.ledger.recovery_receipts import (
    RELEASE_OPERATION,
    GcReleaseReceipt,
    ReclaimReceipt,
    RecoveryReceiptValue,
    ReleaseReceipt,
    invalid_recovery_receipt_identity,
)
from orchestune.ledger.run_state import GC_RELEASE_OPERATION, ActiveWorktree, RunState
from orchestune.models import IssueRecord
from orchestune.ownership_contracts import ClaimStage, ReservationKind
from orchestune.validation import validate_ref_name
from orchestune.worktree_ops.claim_marker import read_claim_marker
from orchestune.worktree_ops.preparation import MarkerTakeover, resolve_worktree_path

PHASE_PREPARED: Literal["prepared"] = "prepared"
PHASE_ACTIVE_SAVED: Literal["active_saved"] = "active_saved"
PHASE_COMPLETED: Literal["completed"] = "completed"
_STAGE_PHASES: dict[str, Literal["prepared", "active_saved", "completed"]] = {
    ClaimStage.ACTIVE_SAVED.value: PHASE_ACTIVE_SAVED,
    ClaimStage.COMPLETED.value: PHASE_COMPLETED,
}


@dataclass(frozen=True)
class ReclaimAssessment:
    """``takeover`` is set only when the evidence allows it; otherwise
    ``diagnostic`` explains why a mismatched marker needs a human."""

    takeover: MarkerTakeover | None = None
    receipt_key: str | None = None
    diagnostic: str | None = None


def resolve_new_claim_branch(
    request: ClaimRequest,
    workspace: ClaimWorkspace,
    issue: IssueRecord,
    preflight: PreflightDecision,
) -> str:
    """新規claimのブランチ同一性を決める（#2065）。

    既定は `ClaimRequest.canonical_branch`。ただし既定prefix変更前に解放
    されたclaimのワークスペース（claim marker付き）が旧名のまま残って
    いる場合は、新しい既定名で作り直さず既存の同一性を引き継ぐ。
    canonical側にmarkerがある場合はそちらが現行世代なので既定を使う。
    """
    canonical = request.canonical_branch(issue.number, preflight.subtask_id)
    root = getattr(workspace, "worktree_root", None)
    if root is None or _retained_marker_exists(root, canonical):
        return canonical
    legacy = build_task_branch_name(
        issue.number, preflight.subtask_id, prefix=CLOUD_ROUTINE_TASK_BRANCH_PREFIX
    )
    if legacy != canonical and _retained_marker_exists(root, legacy):
        return legacy
    return canonical


def _retained_marker_exists(worktree_root: Path, branch: str) -> bool:
    try:
        path = resolve_worktree_path(worktree_root, branch)
    except ValueError:
        # 不正なブランチ名は従来どおり後段のpreparationが
        # INVALID_BRANCH_NAMEとして報告する。
        return False
    return read_claim_marker(path) is not None


def assess_worktree_reclaim(
    run_state: RunState,
    workspace: ClaimWorkspace,
    reservation: ActiveWorktree,
) -> ReclaimAssessment:
    """Run under the run_state lock, after the normal preflight and conflicts."""
    branch = reservation.core.branch
    try:
        path = resolve_worktree_path(workspace.worktree_root, branch)
    except ValueError:
        # preparation raises the same error and reports INVALID_BRANCH_NAME
        return ReclaimAssessment()
    marker = read_claim_marker(path)
    marker_claim = marker.get("claim_id") if marker else None
    if marker_claim is None or marker_claim == reservation.claim.claim_id:
        return ReclaimAssessment()
    manual = partial(_manual_review, path, branch, marker_claim)
    matches = _matching_receipts(run_state, workspace, reservation, str(marker_claim))
    if len(matches) != 1:
        return ReclaimAssessment(
            diagnostic=manual(
                "no GC release receipt for this generation"
                if not matches
                else "ambiguous GC release receipts"
            )
        )
    key, receipt = matches[0]
    if not isinstance(receipt, GcReleaseReceipt | ReleaseReceipt):
        detail = (
            "the GC release receipt snapshot is unreadable"
            if isinstance(receipt, InvalidLedgerRecord)
            and "active snapshot" in receipt.reason
            else "GC release receipt is invalid"
        )
        return ReclaimAssessment(diagnostic=manual(detail))
    try:
        released = _released_generation(
            run_state, workspace, reservation, receipt, path
        )
        previous = _previous_claim_ids(receipt, reservation)
    except ValueError as error:
        return ReclaimAssessment(diagnostic=manual(str(error)))
    verify = partial(_verify_retained, released, workspace.run_state_path, reservation)
    return ReclaimAssessment(
        takeover=MarkerTakeover(previous_claim_ids=previous, verify=verify),
        receipt_key=key,
    )


def begin_worktree_reclaim(
    run_state: RunState,
    workspace: ClaimWorkspace,
    reservation: ActiveWorktree,
    save: Callable[[RunState, Path], Any],
) -> tuple[ReclaimAssessment, str | None]:
    """Assess the reservation's worktree and persist a takeover as prepared.

    Returns the assessment and, when ``save`` failed, why the claim must stop
    before the marker moves.
    """
    assessment = assess_worktree_reclaim(run_state, workspace, reservation)
    if assessment.takeover is None:
        return assessment, None
    record_reclaim_phase(
        run_state,
        reservation.claim.claim_id,
        PHASE_PREPARED,
        receipt_key=assessment.receipt_key,
    )
    try:
        save(run_state, workspace.run_state_path)
    except (OSError, TypeError, ValueError) as error:
        return assessment, f"Failed to persist the prepared worktree takeover: {error}"
    return assessment, None


def takeover_rejection_message(reason: str | None, reclaim: ReclaimAssessment) -> str:
    message = f"prepare_task_worktree rejected: {reason}"
    return f"{message} ({reclaim.diagnostic})" if reclaim.diagnostic else message


def record_takeover_stage(run_state: RunState, reservation: ActiveWorktree) -> None:
    """Follow the claim stage being saved; a no-op for ordinary claims."""
    phase = _STAGE_PHASES.get(reservation.claim.claim_stage or "")
    if phase is not None:
        record_reclaim_phase(run_state, reservation.claim.claim_id, phase)


def record_reclaim_phase(
    run_state: RunState,
    claim_id: str | None,
    phase: Literal["prepared", "active_saved", "completed"],
    *,
    receipt_key: str | None = None,
) -> None:
    """Record the takeover phase on its receipt; a no-op for ordinary claims.

    The caller persists ``run_state`` with the matching claim stage.
    """
    key = receipt_key or next(
        (
            k
            for k, r in run_state.recovery_receipts.items()
            if isinstance(r, GcReleaseReceipt | ReleaseReceipt)
            and r.reclaim is not None
            and r.reclaim.new_claim_id == claim_id
        ),
        None,
    )
    if key is None or claim_id is None:
        return
    receipt = run_state.recovery_receipts[key]
    if not isinstance(receipt, GcReleaseReceipt | ReleaseReceipt):
        raise ValueError("reclaim phase receipt is not a gc-release record")
    previous = receipt.reclaim
    superseded = list(previous.superseded_claim_ids if previous else ())
    if previous is not None and previous.new_claim_id != claim_id:
        superseded.append(previous.new_claim_id)
    run_state.recovery_receipts[key] = replace(
        receipt,
        reclaim=ReclaimReceipt(
            new_claim_id=claim_id,
            phase=phase,
            recorded_at=datetime.now(UTC).isoformat(),
            superseded_claim_ids=tuple(superseded),
        ),
    )


def _manual_review(path: Path, branch: str, marker_claim: Any, problem: str) -> str:
    return (
        f"retained worktree {path} (branch {branch}) is marked by claim "
        f"{marker_claim}; {problem}. Inspect it manually; do not rewrite the "
        "claim marker by hand"
    )


def _is_reclaimable_invalid(
    receipt: RecoveryReceiptValue,
    workspace: ClaimWorkspace,
    issue_number: int,
    claim_id: str | None = None,
) -> bool:
    return any(
        invalid_recovery_receipt_identity(
            receipt,
            operation=op,
            repository_id=workspace.repository_identity,
            issue_number=issue_number,
            claim_id=claim_id,
        )
        for op in (GC_RELEASE_OPERATION, RELEASE_OPERATION)
    )


def _matching_receipts(
    run_state: RunState,
    workspace: ClaimWorkspace,
    reservation: ActiveWorktree,
    marker_claim: str,
) -> list[tuple[str, RecoveryReceiptValue]]:
    """The receipt of the marker's own generation, else of a takeover it only
    prepared (a generation that went further has a receipt of its own)."""
    issue = reservation.core.issue_number
    receipts = [
        (key, receipt)
        for key, receipt in run_state.recovery_receipts.items()
        if (
            isinstance(receipt, GcReleaseReceipt | ReleaseReceipt)
            and receipt.repository_id == workspace.repository_identity
            and receipt.issue_number == issue
        )
        or _is_reclaimable_invalid(receipt, workspace, issue)
    ]
    released = [
        (key, receipt)
        for key, receipt in receipts
        if (
            isinstance(receipt, GcReleaseReceipt | ReleaseReceipt)
            and receipt.claim_id == marker_claim
        )
        or _is_reclaimable_invalid(receipt, workspace, issue, marker_claim)
    ]
    return released or [
        (key, receipt)
        for key, receipt in receipts
        if isinstance(receipt, GcReleaseReceipt | ReleaseReceipt)
        and receipt.reclaim is not None
        and receipt.reclaim.new_claim_id == marker_claim
        and receipt.reclaim.phase == PHASE_PREPARED
    ]


def _validate_gc_receipt(
    workspace: ClaimWorkspace,
    reservation: ActiveWorktree,
    receipt: GcReleaseReceipt,
    path: Path,
) -> ActiveWorktree:
    if (
        receipt.schema_version != 1
        or receipt.repository_id != workspace.repository_identity
        or receipt.issue_number != reservation.core.issue_number
        or receipt.branch != reservation.core.branch
        or receipt.worktree_action != "retain"
        or receipt.stop_confirmed is not True
    ):
        raise ValueError("the GC release receipt does not match this claim")
    released = receipt.active.value
    if (
        released.core.issue_number,
        released.core.branch,
        released.claim.claim_id,
        released.claim.base_sha,
        released.completion.completion_id,
    ) != (
        reservation.core.issue_number,
        reservation.core.branch,
        receipt.claim_id,
        receipt.base_sha,
        receipt.completion_id,
    ):
        raise ValueError("the GC release receipt snapshot differs from the receipt")
    if receipt.worktree_path != str(path.resolve()):
        raise ValueError("the retained worktree path differs from the receipt")
    return released


def _validate_operator_release_receipt(
    workspace: ClaimWorkspace,
    reservation: ActiveWorktree,
    receipt: ReleaseReceipt,
    path: Path,
) -> ActiveWorktree:
    if (
        receipt.schema_version != 1
        or receipt.repository_id != workspace.repository_identity
        or receipt.issue_number != reservation.core.issue_number
        or receipt.worktree_action != "retain"
    ):
        raise ValueError("the release receipt does not match this claim")
    released = receipt.active.value
    if (
        released.core.issue_number,
        released.core.branch,
        released.claim.claim_id,
    ) != (
        reservation.core.issue_number,
        reservation.core.branch,
        receipt.claim_id,
    ):
        raise ValueError("the release receipt snapshot differs from the receipt")
    if released.completion.completion_result != "blocked":
        raise ValueError("operator release reclaim requires a blocked completion")
    if released.launch.external_id or released.launch.launch_phase in {
        "launching",
        "unknown",
        "prepared",
    }:
        raise ValueError("external or uncertain launch cannot be reclaimed")
    if (
        not released.core.worktree_path
        or registered_claim_path(released, workspace.run_state_path).resolve()
        != path.resolve()
    ):
        raise ValueError("the retained worktree path differs from the receipt")
    return released


def _released_generation(
    run_state: RunState,
    workspace: ClaimWorkspace,
    reservation: ActiveWorktree,
    receipt: GcReleaseReceipt | ReleaseReceipt,
    path: Path,
) -> ActiveWorktree:
    """Bind the receipt to the immutable completion evidence it released."""
    released = (
        _validate_gc_receipt(workspace, reservation, receipt, path)
        if isinstance(receipt, GcReleaseReceipt)
        else _validate_operator_release_receipt(workspace, reservation, receipt, path)
    )
    if not completion_handoff_matches_active(run_state, released):
        raise ValueError("the completion evidence does not match the released claim")
    if any(
        active.core.issue_number == reservation.core.issue_number
        and active.claim.claim_id != reservation.claim.claim_id
        for active in run_state.active_worktrees.values()
    ):
        raise ValueError("another generation of this Issue is still active")
    if is_process_alive(released.launch.pid):
        raise ValueError(
            f"process {released.launch.pid} of the released claim is alive"
        )
    return released


def _previous_claim_ids(
    receipt: GcReleaseReceipt | ReleaseReceipt, reservation: ActiveWorktree
) -> frozenset[str]:
    """Generations this claim may move the marker away from.

    A takeover that another claim only prepared never saved its reservation,
    so it never launched a provider and may be superseded. A saved one may not.
    """
    previous = {str(receipt.claim_id)}
    pending = receipt.reclaim
    pending_claim = pending.new_claim_id if pending else None
    if pending_claim not in (None, reservation.claim.claim_id):
        if pending is None or pending.phase != PHASE_PREPARED:
            raise ValueError(f"claim {pending_claim} already took over this worktree")
        previous.add(str(pending_claim))
    return frozenset(previous)


def _verify_retained(
    released: ActiveWorktree,
    state_path: Path,
    reservation: ActiveWorktree,
    path: Path,
) -> str | None:
    """Re-check the checkout under the worktree claim lock."""
    try:
        validate_claim_worktree(released, state_path, require_marker=False)
        if registered_claim_path(released, state_path).resolve() != path.resolve():
            return "the released claim registered a different worktree"
        outside = changes_outside_footprint(path, released.claim.base_sha, reservation)
    except (OSError, ValueError) as error:
        return str(error)
    if is_process_alive(released.launch.pid):
        return f"process {released.launch.pid} of the released claim is still alive"
    if outside:
        return "retained changes are outside the reservation footprint: " + ", ".join(
            outside
        )
    return None


def changes_outside_footprint(
    path: Path, base_sha: str | None, reservation: ActiveWorktree
) -> list[str]:
    """Committed, staged, unstaged and untracked files; ignored files are caches."""
    if not base_sha:
        raise ValueError("the released claim has no recorded base commit")
    if reservation.claim.reservation_kind == ReservationKind.REPOSITORY.value:
        return []
    comparison_base = _retained_comparison_base(
        path,
        base_sha,
        reservation.claim.base_ref or reservation.core.base_branch,
    )
    changed: set[str] = set()
    for args in (
        # commits, the index and the working tree are compared with the base
        # separately: each can hide a change the others restored to the base
        ["diff", "--name-only", "--no-renames", "-z", comparison_base, "HEAD"],
        ["diff", "--cached", "--name-only", "--no-renames", "-z", comparison_base],
        ["diff", "--name-only", "--no-renames", "-z", comparison_base],
        ["ls-files", "--others", "--exclude-standard", "-z"],
    ):
        result = run_git(args, cwd=path, check=False)
        if result.returncode != 0:
            raise ValueError(
                "unable to list retained changes: " + (result.stderr or "").strip()
            )
        changed.update(name for name in result.stdout.split("\0") if name)
    return sorted(changed - set(reservation.core.declared_footprint))


def _retained_comparison_base(path: Path, base_sha: str, parent_ref: str) -> str:
    """Use the retained worktree's merge-base with its current parent when safe."""
    try:
        validate_ref_name(parent_ref)
        resolved = resolve_local_or_remote_branch(
            path, parent_ref, prefer_remote=parent_ref.startswith("parent/")
        )
        candidate = run_git(["merge-base", "HEAD", resolved], cwd=path, check=False)
        if candidate.returncode != 0 or not candidate.stdout.strip():
            return base_sha
        merge_base = candidate.stdout.strip()
        ancestor = run_git(
            ["merge-base", "--is-ancestor", base_sha, merge_base], cwd=path, check=False
        )
        return merge_base if ancestor.returncode == 0 else base_sha
    except (OSError, ValueError):
        return base_sha
