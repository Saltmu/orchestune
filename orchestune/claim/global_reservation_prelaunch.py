"""L2 prelaunch revalidation for held Push global reservations (C7)."""

from __future__ import annotations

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
)
from orchestune.claim.global_reservation_wiring import resolve_global_reservation_target
from orchestune.read_dependencies.cross_epic_contracts import CrossEpicTarget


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
