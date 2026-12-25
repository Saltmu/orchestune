"""L2 Git ref CAS store for C7-M1 global Worker reservations."""

from __future__ import annotations

import subprocess
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from orchestune.claim.global_reservation_contracts import (
    GLOBAL_LEDGER_BLOB_FILENAME,
    GlobalReservationLedger,
    GlobalReservationOpStatus,
    GlobalReservationRecord,
    ReleaseConfirmation,
    ReservationIdentity,
    ReservationRequest,
    ReservationState,
    ReservationTransitionDecision,
    global_ledger_ref_for_target,
)
from orchestune.claim.global_reservation_rules import (
    advance_reservation_state,
    evaluate_and_reserve,
    reconcile_before_launch,
    release_reservation,
)
from orchestune.infra.git_cli import (
    RemoteRefReadError,
    create_orphan_blob_commit,
    fetch_remote_ref_blob,
    list_remote_refs,
    push_remote_ref_cas,
)
from orchestune.read_dependencies.cross_epic_contracts import CrossEpicTarget

LedgerMutator = Callable[[GlobalReservationLedger], ReservationTransitionDecision]


@dataclass(frozen=True, slots=True)
class GlobalLedgerOperationResult:
    """Result of reading, initializing, or CAS-mutating the global reservation ledger."""

    status: GlobalReservationOpStatus
    ref: str
    commit_sha: str | None = None
    ledger: GlobalReservationLedger | None = None
    reservation: GlobalReservationRecord | None = None
    detail: str = ""


def _map_push_failure(status: str) -> GlobalReservationOpStatus:
    mapping = {
        "conflict": GlobalReservationOpStatus.CONFLICT,
        "already_absent": GlobalReservationOpStatus.ALREADY_ABSENT,
        "denied": GlobalReservationOpStatus.DENIED,
    }
    return mapping.get(status, GlobalReservationOpStatus.FAILED)


def _read_current_ledger(
    repository_root: str | Path,
    ref: str,
    *,
    remote: str,
) -> tuple[str | None, GlobalReservationLedger | None, str | None]:
    current_sha: str | None = None
    try:
        refs = list_remote_refs(repository_root, ref, remote=remote)
        current_sha = refs.get(ref)
        if current_sha is None:
            return (None, None, None)
        text = fetch_remote_ref_blob(
            repository_root,
            ref,
            current_sha,
            GLOBAL_LEDGER_BLOB_FILENAME,
            remote=remote,
        )
        ledger = GlobalReservationLedger.from_json_text(text)
    except (
        RemoteRefReadError,
        subprocess.CalledProcessError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
    ) as exc:
        return (current_sha, None, str(exc))
    return (current_sha, ledger, None)


def read_global_ledger(
    repository_root: str | Path,
    target: CrossEpicTarget,
    *,
    remote: str = "origin",
) -> GlobalLedgerOperationResult:
    """Read the global reservation ledger for `target`, failing closed on any error."""
    ref = global_ledger_ref_for_target(target)
    current_sha, ledger, read_error = _read_current_ledger(
        repository_root, ref, remote=remote
    )
    if read_error is not None:
        return GlobalLedgerOperationResult(
            status=GlobalReservationOpStatus.FAILED,
            ref=ref,
            commit_sha=current_sha,
            detail=read_error,
        )
    if current_sha is None or ledger is None:
        return GlobalLedgerOperationResult(
            status=GlobalReservationOpStatus.ALREADY_ABSENT,
            ref=ref,
        )
    if ledger.target != target:
        return GlobalLedgerOperationResult(
            status=GlobalReservationOpStatus.FAILED,
            ref=ref,
            commit_sha=current_sha,
            detail="global ledger target mismatch",
        )
    return GlobalLedgerOperationResult(
        status=GlobalReservationOpStatus.UPDATED,
        ref=ref,
        commit_sha=current_sha,
        ledger=ledger,
    )


def initialize_global_ledger(
    repository_root: str | Path,
    ledger: GlobalReservationLedger,
    *,
    remote: str = "origin",
) -> GlobalLedgerOperationResult:
    """Create the initial global reservation ledger ref using create-only CAS."""
    ref = global_ledger_ref_for_target(ledger.target)
    commit_sha = create_orphan_blob_commit(
        repository_root,
        filename=GLOBAL_LEDGER_BLOB_FILENAME,
        content=ledger.to_canonical_json(),
        message=f"init global ledger gen-{ledger.ledger_generation}",
    )
    push_status, detail = push_remote_ref_cas(
        repository_root,
        ref=ref,
        commit_sha=commit_sha,
        expected_sha=None,
        remote=remote,
    )
    if push_status == "ok":
        return GlobalLedgerOperationResult(
            status=GlobalReservationOpStatus.ACQUIRED,
            ref=ref,
            commit_sha=commit_sha,
            ledger=ledger,
        )
    return GlobalLedgerOperationResult(
        status=_map_push_failure(push_status),
        ref=ref,
        detail=detail,
    )


def _decision_result(
    ref: str,
    decision: ReservationTransitionDecision,
    commit_sha: str,
    ledger: GlobalReservationLedger,
) -> GlobalLedgerOperationResult:
    return GlobalLedgerOperationResult(
        status=decision.status,
        ref=ref,
        commit_sha=commit_sha,
        ledger=ledger,
        reservation=decision.reservation,
        detail=decision.reason,
    )


def _cas_attempt_once(
    repository_root: str | Path,
    target: CrossEpicTarget,
    ref: str,
    mutator: LedgerMutator,
    *,
    remote: str,
    message: str,
) -> tuple[bool, GlobalLedgerOperationResult]:
    read_res = read_global_ledger(repository_root, target, remote=remote)
    if read_res.ledger is None or read_res.commit_sha is None:
        return (True, read_res)
    decision = mutator(read_res.ledger)
    if decision.ledger is None or decision.ledger == read_res.ledger:
        chosen = read_res.ledger if decision.ledger is None else decision.ledger
        return (True, _decision_result(ref, decision, read_res.commit_sha, chosen))
    new_sha = create_orphan_blob_commit(
        repository_root,
        filename=GLOBAL_LEDGER_BLOB_FILENAME,
        content=decision.ledger.to_canonical_json(),
        message=f"{message} gen-{decision.ledger.ledger_generation} cas-{uuid.uuid4().hex[:12]}",
    )
    push_status, detail = push_remote_ref_cas(
        repository_root,
        ref=ref,
        commit_sha=new_sha,
        expected_sha=read_res.commit_sha,
        remote=remote,
    )
    if push_status == "ok":
        return (True, _decision_result(ref, decision, new_sha, decision.ledger))
    return (
        push_status != "conflict",
        GlobalLedgerOperationResult(
            status=_map_push_failure(push_status),
            ref=ref,
            commit_sha=read_res.commit_sha,
            ledger=read_res.ledger,
            detail=detail,
        ),
    )


def mutate_global_ledger_cas(
    repository_root: str | Path,
    target: CrossEpicTarget,
    mutator: LedgerMutator,
    *,
    remote: str = "origin",
    max_retries: int = 0,
    message: str = "update global ledger",
) -> GlobalLedgerOperationResult:
    """Read, evaluate `mutator`, and CAS-push the global ledger ref."""
    if max_retries < 0:
        raise ValueError("max_retries must be >= 0")
    ref = global_ledger_ref_for_target(target)
    last_detail = ""
    for _ in range(max_retries + 1):
        done, result = _cas_attempt_once(
            repository_root,
            target,
            ref,
            mutator,
            remote=remote,
            message=message,
        )
        if done:
            return result
        last_detail = result.detail
    return GlobalLedgerOperationResult(
        status=GlobalReservationOpStatus.CONFLICT,
        ref=ref,
        detail=last_detail,
    )


def acquire_global_reservation(
    repository_root: str | Path,
    target: CrossEpicTarget,
    request: ReservationRequest,
    *,
    remote: str = "origin",
    max_retries: int = 0,
) -> GlobalLedgerOperationResult:
    """Atomically reserve a global Worker slot via the target's global ledger ref."""
    return mutate_global_ledger_cas(
        repository_root,
        target,
        lambda ledger: evaluate_and_reserve(ledger, request),
        remote=remote,
        max_retries=max_retries,
        message=f"acquire {request.reservation_id} issue-{request.issue_number}",
    )


def reconcile_global_reservation_before_launch(
    repository_root: str | Path,
    target: CrossEpicTarget,
    identity: ReservationIdentity,
    *,
    parent_owner: str | None,
    checked_at: str,
    remote: str = "origin",
    max_retries: int = 0,
) -> GlobalLedgerOperationResult:
    """Re-verify reservation preconditions before launch; hold in RECONCILING on drift."""
    return mutate_global_ledger_cas(
        repository_root,
        target,
        lambda ledger: reconcile_before_launch(
            ledger,
            reservation_id=identity.reservation_id,
            owner_id=identity.owner_id,
            claim_id=identity.claim_id,
            attempt_id=identity.attempt_id,
            expected_reservation_generation=identity.expected_reservation_generation,
            parent_owner=parent_owner,
            checked_at=checked_at,
        ),
        remote=remote,
        max_retries=max_retries,
        message=f"reconcile {identity.reservation_id}",
    )


def transition_global_reservation(
    repository_root: str | Path,
    target: CrossEpicTarget,
    identity: ReservationIdentity,
    *,
    new_state: ReservationState,
    updated_at: str,
    reconcile_reason: str | None = None,
    remote: str = "origin",
    max_retries: int = 0,
) -> GlobalLedgerOperationResult:
    """Transition an owned reservation to a new non-RELEASED state via global CAS."""
    return mutate_global_ledger_cas(
        repository_root,
        target,
        lambda ledger: advance_reservation_state(
            ledger,
            reservation_id=identity.reservation_id,
            owner_id=identity.owner_id,
            claim_id=identity.claim_id,
            attempt_id=identity.attempt_id,
            expected_reservation_generation=identity.expected_reservation_generation,
            new_state=new_state,
            updated_at=updated_at,
            reconcile_reason=reconcile_reason,
        ),
        remote=remote,
        max_retries=max_retries,
        message=f"transition {identity.reservation_id} -> {new_state.value}",
    )


def release_global_reservation(
    repository_root: str | Path,
    target: CrossEpicTarget,
    identity: ReservationIdentity,
    *,
    confirmation: ReleaseConfirmation,
    cancel_unlaunched: bool = False,
    remote: str = "origin",
    max_retries: int = 0,
) -> GlobalLedgerOperationResult:
    """Release an owned reservation under global CAS after matching generation check."""
    return mutate_global_ledger_cas(
        repository_root,
        target,
        lambda ledger: release_reservation(
            ledger,
            reservation_id=identity.reservation_id,
            owner_id=identity.owner_id,
            claim_id=identity.claim_id,
            attempt_id=identity.attempt_id,
            expected_reservation_generation=identity.expected_reservation_generation,
            confirmation=confirmation,
            cancel_unlaunched=cancel_unlaunched,
        ),
        remote=remote,
        max_retries=max_retries,
        message=f"release {identity.reservation_id}",
    )
