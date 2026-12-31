"""L2 prelaunch revalidation for held Push global reservations (C7)."""

from __future__ import annotations

import contextlib
import contextvars
import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchestune.claim.global_reservation import (
    read_global_ledger,
    reconcile_global_reservation_before_launch,
)
from orchestune.claim.global_reservation_contracts import (
    GlobalReservationLedger,
    GlobalReservationOpStatus,
    ReservationIdentity,
    ReservationState,
    ReservationTransitionDecision,
)
from orchestune.claim.global_reservation_gc import (
    GcGuardDecision,
    GcProtectionEvidence,
    evaluate_consistency_repair,
    evaluate_gc_candidate,
)
from orchestune.read_dependencies.cross_epic_contracts import CrossEpicTarget

GLOBAL_RESERVATION_TARGET_ENV = "ORCHESTUNE_GLOBAL_RESERVATION_TARGET"


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _record_skip(
    skips: list[Any], task: Any, reason: str, detail: str, skip_factory: Any
) -> None:
    skips.append(
        skip_factory(task, reason, detail)
        if skip_factory is not None
        else (task.issue_number, reason, detail)
    )


def _reconcile_one_push_task(
    repo_root: str | Path,
    resolved: CrossEpicTarget,
    ledger: GlobalReservationLedger,
    task: Any,
    acquired: dict[int, str],
    now_iso: str,
) -> str | None:
    """Return None if task may launch, else the hold reason detail."""
    cid = acquired.get(task.issue_number)
    rec = next(
        (
            r
            for r in ledger.reservations
            if r.issue_number == task.issue_number
            and r.claim_id == cid
            and r.state is not ReservationState.RELEASED
        ),
        None,
    )
    if rec is None:
        return "reservation missing"
    identity = ReservationIdentity(
        rec.reservation_id,
        rec.owner_id,
        rec.claim_id,
        rec.attempt_id,
        rec.reservation_generation,
    )
    res = reconcile_global_reservation_before_launch(
        repo_root,
        resolved,
        identity,
        parent_owner=None,
        checked_at=now_iso,
        max_retries=3,
    )
    return None if res.status is GlobalReservationOpStatus.UPDATED else res.detail


def filter_reconciled_push_tasks(
    repository_root: str | Path,
    lease_ready: list[Any],
    acquired: dict[int, str],
    skips: list[Any],
    *,
    skip_factory: Any = None,
) -> list[Any]:
    """Revalidate held Push reservations before launch; hold on drift or error."""
    try:
        resolved = resolve_global_reservation_target()
    except ValueError as exc:
        for task in lease_ready:
            _record_skip(skips, task, "global_prelaunch_hold", str(exc), skip_factory)
        return []
    if resolved is None:
        return list(lease_ready)
    read_res = read_global_ledger(repository_root, resolved)
    if read_res.ledger is None:
        for task in lease_ready:
            _record_skip(
                skips, task, "global_prelaunch_hold", read_res.detail, skip_factory
            )
        return []
    kept: list[Any] = []
    now_iso = _utc_now_iso()
    for task in lease_ready:
        err = _reconcile_one_push_task(
            repository_root, resolved, read_res.ledger, task, acquired, now_iso
        )
        if err is not None:
            _record_skip(skips, task, "global_prelaunch_hold", err, skip_factory)
            continue
        kept.append(task)
    return kept


def parse_target_env(value: str | None) -> CrossEpicTarget | None:
    """Parse ``owner/repo:target_ref`` into a ``CrossEpicTarget``; reject malformed values."""
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    if ":" not in stripped:
        raise ValueError(
            f"{GLOBAL_RESERVATION_TARGET_ENV} must be 'owner/repo:target_ref', got {value!r}"
        )
    repository, target_ref = stripped.split(":", 1)
    repository, target_ref = repository.strip(), target_ref.strip()
    if not repository or not target_ref:
        raise ValueError(
            f"{GLOBAL_RESERVATION_TARGET_ENV} must be 'owner/repo:target_ref', got {value!r}"
        )
    return CrossEpicTarget(repository=repository, target_ref=target_ref)


def resolve_global_reservation_target(
    target: CrossEpicTarget | None = None,
) -> CrossEpicTarget | None:
    """Return explicit target or parse ``ORCHESTUNE_GLOBAL_RESERVATION_TARGET``."""
    if target is not None:
        return target
    return parse_target_env(os.environ.get(GLOBAL_RESERVATION_TARGET_ENV))


def reservation_identity_from_record(rec: Any) -> ReservationIdentity | None:
    """Build a ``ReservationIdentity`` from a reservation record if present."""
    if rec is None:
        return None
    return ReservationIdentity(
        reservation_id=str(rec.reservation_id),
        owner_id=str(rec.owner_id),
        claim_id=str(rec.claim_id),
        attempt_id=str(rec.attempt_id),
        expected_reservation_generation=int(rec.reservation_generation),
    )


def reservation_identity_to_dict(identity: ReservationIdentity) -> dict[str, Any]:
    """Serialize a ``ReservationIdentity`` for durable recovery storage."""
    return {
        "reservation_id": identity.reservation_id,
        "owner_id": identity.owner_id,
        "claim_id": identity.claim_id,
        "attempt_id": identity.attempt_id,
        "expected_reservation_generation": identity.expected_reservation_generation,
    }


def reservation_identity_from_dict(raw: Any) -> ReservationIdentity | None:
    """Deserialize a ``ReservationIdentity`` dict; return None if malformed."""
    if not isinstance(raw, dict):
        return None
    try:
        reservation_id = str(raw["reservation_id"])
        owner_id = str(raw["owner_id"])
        claim_id = str(raw["claim_id"])
        attempt_id = str(raw["attempt_id"])
        expected_gen = int(raw["expected_reservation_generation"])
    except (KeyError, TypeError, ValueError):
        return None
    if not (reservation_id and owner_id and claim_id and attempt_id):
        return None
    return ReservationIdentity(
        reservation_id=reservation_id,
        owner_id=owner_id,
        claim_id=claim_id,
        attempt_id=attempt_id,
        expected_reservation_generation=expected_gen,
    )


_SETTLED_RELEASE_STATUSES = frozenset(
    {
        GlobalReservationOpStatus.RELEASED,
        GlobalReservationOpStatus.ALREADY_ABSENT,
        GlobalReservationOpStatus.OWNER_MISMATCH,
        GlobalReservationOpStatus.GENERATION_MISMATCH,
    }
)


def is_release_obligation_settled(decision: ReservationTransitionDecision) -> bool:
    """Return True if a release decision needs no further retries for that identity."""
    if decision.ok or decision.status in _SETTLED_RELEASE_STATUSES:
        return True
    return (
        decision.status is GlobalReservationOpStatus.DENIED
        and "already RELEASED" in (decision.reason or "")
    )


def guard_gc_candidate(evidence: GcProtectionEvidence) -> GcGuardDecision:
    """Evaluate C7-M3 GC protection rules for a candidate."""
    return evaluate_gc_candidate(evidence)


def guard_gc_ownership_if_enabled(
    repository_root: str | Path,
    identity: ReservationIdentity | None,
    *,
    action: str = "gc",
    target: CrossEpicTarget | None = None,
    remote: str = "origin",
) -> ReservationTransitionDecision | None:
    """Verify reservation ownership and generation before destructive GC actions."""
    try:
        resolved = resolve_global_reservation_target(target)
    except ValueError as exc:
        return ReservationTransitionDecision(
            ok=False,
            status=GlobalReservationOpStatus.FAILED,
            ledger=None,
            reservation=None,
            reason=str(exc),
        )
    if resolved is None:
        return None
    if identity is None:
        return ReservationTransitionDecision(
            ok=False,
            status=GlobalReservationOpStatus.OWNER_MISMATCH,
            ledger=None,
            reservation=None,
            reason=f"consistency repair {action!r} rejected: missing reservation identity",
        )
    read_res = read_global_ledger(repository_root, resolved, remote=remote)
    if read_res.ledger is None:
        return ReservationTransitionDecision(
            ok=False,
            status=read_res.status,
            ledger=None,
            reservation=None,
            reason=f"consistency repair {action!r} rejected: {read_res.detail}",
        )
    return evaluate_consistency_repair(read_res.ledger, identity, action=action)


def resolve_and_guard_gc_ownership_if_enabled(
    repository_root: str | Path,
    issue_number: int,
    claim_id: str,
    owner_id: str,
    *,
    action: str = "gc",
    target: CrossEpicTarget | None = None,
    remote: str = "origin",
) -> ReservationTransitionDecision | None:
    """Resolve current reservation generation and guard destructive GC actions."""
    try:
        resolved = resolve_global_reservation_target(target)
    except ValueError as exc:
        return ReservationTransitionDecision(
            False, GlobalReservationOpStatus.FAILED, None, None, str(exc)
        )
    if resolved is None:
        return None
    read_res = read_global_ledger(repository_root, resolved, remote=remote)
    if read_res.ledger is None:
        return ReservationTransitionDecision(
            False,
            read_res.status,
            None,
            None,
            f"consistency repair {action!r} rejected: {read_res.detail}",
        )
    rec = next(
        (
            r
            for r in read_res.ledger.reservations
            if r.issue_number == issue_number
            and r.claim_id == claim_id
            and r.state is not ReservationState.RELEASED
        ),
        None,
    )
    identity = ReservationIdentity(
        reservation_id=rec.reservation_id if rec is not None else f"res-{claim_id}",
        owner_id=owner_id,
        claim_id=claim_id,
        attempt_id=rec.attempt_id if rec is not None else claim_id,
        expected_reservation_generation=(
            rec.reservation_generation if rec is not None else 1
        ),
    )
    return evaluate_consistency_repair(read_res.ledger, identity, action=action)


_HELD_CLAIM_IDS: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar(
    "_HELD_CLAIM_IDS", default=frozenset()
)
_HELD_ISSUE_CLAIMS: contextvars.ContextVar[dict[int, str]] = contextvars.ContextVar(
    "_HELD_ISSUE_CLAIMS", default={}
)


@contextlib.contextmanager
def global_reservation_already_held(claim_id: str) -> Iterator[None]:
    """Mark ``claim_id`` as already reserved in the current execution context."""
    current = _HELD_CLAIM_IDS.get()
    token = _HELD_CLAIM_IDS.set(current | {claim_id})
    try:
        yield
    finally:
        _HELD_CLAIM_IDS.reset(token)


@contextlib.contextmanager
def global_reservations_held_for_issues(
    claims_by_issue: dict[int, str],
) -> Iterator[None]:
    """Mark issue numbers as already reserved in the current Push launch context."""
    if not claims_by_issue:
        yield
        return
    merged = {**_HELD_ISSUE_CLAIMS.get(), **claims_by_issue}
    token = _HELD_ISSUE_CLAIMS.set(merged)
    try:
        yield
    finally:
        _HELD_ISSUE_CLAIMS.reset(token)


def held_claim_id_for_issue(issue_number: int | None) -> str | None:
    """Return the held Push claim_id for ``issue_number``, if any."""
    if issue_number is None:
        return None
    return _HELD_ISSUE_CLAIMS.get().get(issue_number)


def is_global_reservation_held(
    claim_id: str | None, issue_number: int | None = None
) -> bool:
    """Return True if the claim or issue was already reserved by an outer caller."""
    if claim_id and claim_id in _HELD_CLAIM_IDS.get():
        return True
    return held_claim_id_for_issue(issue_number) is not None
