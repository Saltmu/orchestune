"""Fail-closed compaction and archiving for ``run_state.json``."""

from __future__ import annotations

import contextlib
import dataclasses
import gzip
import json
import os
import tempfile
import time
import uuid
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from orchestune.infra.process_utils import (
    FileLock,
    FileLockContentionError,
    is_run_state_lock_held,
    run_state_lock,
)
from orchestune.ledger.completion_records import (
    CompletionJournalRecord,
    CompletionJournalValue,
    CompletionReplayReceiptValue,
    CompletionReservationValue,
    InvalidLedgerRecord,
    encode_completion_value,
    journal_key_for,
)
from orchestune.ledger.recovery_receipts import (
    RecoveryReceiptValue,
    encode_recovery_receipt,
)
from orchestune.ledger.run_state import (
    CompletedWorktree,
    RunState,
    TaskReclaimRecord,
    load_run_state_readonly,
    save_run_state,
)
from orchestune.ownership_contracts import CompleteStage


class RunStateCompactionError(RuntimeError):
    """Base error raised when run-state compaction fails."""


class RunStateCompactionLockError(RunStateCompactionError):
    """Raised when dispatch-loop or run-state locks are already held."""


@dataclass(frozen=True)
class RunStateCompactionResult:
    """Summary of a run-state compaction preview or apply run."""

    applied: bool
    removed_counts: dict[str, int]
    archive_path: Path | None
    reason: str


@dataclass(frozen=True)
class _CompactionPlan:
    new_state: RunState
    removed_counts: dict[str, int]
    archive_payload: dict[str, Any]


@contextlib.contextmanager
def _acquire_compaction_locks(run_state_path: Path) -> Iterator[None]:
    dispatch_lock_path = run_state_path.with_suffix(".dispatch-loop.lock")
    state_lock_path = run_state_path.with_suffix(".lock")
    try:
        with FileLock(dispatch_lock_path, timeout=0.0):
            if is_run_state_lock_held(state_lock_path):
                raise RunStateCompactionLockError(
                    f"run_state lock is already held: {state_lock_path}"
                )
            try:
                with run_state_lock(state_lock_path, timeout=0.0):
                    yield
            except RunStateCompactionError:
                raise
            except RuntimeError as error:
                raise RunStateCompactionLockError(str(error)) from error
    except FileLockContentionError as error:
        raise RunStateCompactionLockError(str(error)) from error


def _parse_iso_epoch(raw_timestamp: object) -> float | None:
    if not isinstance(raw_timestamp, str) or not raw_timestamp.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw_timestamp)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.timestamp()


class _OpenPullRequest(Protocol):
    @property
    def closes_issue_numbers(self) -> Sequence[int]: ...

    @property
    def head_ref(self) -> str: ...


def _protected_completed_ids(
    completed_worktrees: list[CompletedWorktree],
    open_prs: Sequence[_OpenPullRequest] | None,
) -> set[int]:
    if not open_prs:
        return set()
    open_issues: set[int] = set()
    open_branches: set[str] = set()
    for pr in open_prs:
        closes = getattr(pr, "closes_issue_numbers", ())
        if closes:
            open_issues.update(closes)
        head_ref = getattr(pr, "head_ref", None)
        if head_ref:
            open_branches.add(head_ref)
    latest_by_issue: dict[int, CompletedWorktree] = {}
    for cw in completed_worktrees:
        if cw.issue_number in open_issues or cw.branch in open_branches:
            prev = latest_by_issue.get(cw.issue_number)
            if prev is None or cw.completed_at >= prev.completed_at:
                latest_by_issue[cw.issue_number] = cw
    return {id(cw) for cw in latest_by_issue.values()}


def _latest_completed_at_by_issue(
    completed_worktrees: list[CompletedWorktree],
) -> dict[int, float]:
    latest: dict[int, float] = {}
    for entry in completed_worktrees:
        prev = latest.get(entry.issue_number)
        if prev is None or entry.completed_at > prev:
            latest[entry.issue_number] = entry.completed_at
    return latest


def _partition_task_reclaim_counts(
    records: dict[int, TaskReclaimRecord],
    *,
    active_issues: frozenset[int],
    closed_set: frozenset[int],
) -> tuple[dict[int, TaskReclaimRecord], dict[int, TaskReclaimRecord]]:
    kept: dict[int, TaskReclaimRecord] = {}
    removed: dict[int, TaskReclaimRecord] = {}
    for issue_number, rec in records.items():
        has_pending = (
            rec.pending
            or rec.early_death_retry_pending
            or rec.review_timeout_retry_pending
            or rec.usage_limit_retry_pending
        )
        if (
            issue_number not in active_issues
            and not has_pending
            and issue_number in closed_set
        ):
            removed[issue_number] = rec
        else:
            kept[issue_number] = rec
    return kept, removed


def _clamp_cursor(cursor: int, remaining_count: int) -> int:
    if remaining_count <= 0:
        return 0
    return min(max(0, cursor), remaining_count - 1)


def _has_pending_downstream_policy(rec: CompletionJournalRecord) -> bool:
    return any(policy.status != "applied" for policy in rec.downstream_policy_records)


def _partition_completion_journal(
    journal: dict[str, CompletionJournalValue],
    *,
    active_issues: frozenset[int],
    active_claims: frozenset[str],
    closed_set: frozenset[int],
    latest_completed: dict[int, float],
    cutoff_epoch: float,
    keep_days: int,
) -> tuple[
    dict[str, CompletionJournalValue], dict[str, CompletionJournalValue], set[int]
]:
    kept: dict[str, CompletionJournalValue] = {}
    removed: dict[str, CompletionJournalValue] = {}
    pending_issues: set[int] = set()
    for key, rec in journal.items():
        if isinstance(rec, InvalidLedgerRecord):
            kept[key] = rec
            continue
        if rec.stage != CompleteStage.HANDED_OFF or _has_pending_downstream_policy(rec):
            pending_issues.add(rec.issue_number)
            kept[key] = rec
            continue
        if rec.issue_number in active_issues or rec.generation_id in active_claims:
            kept[key] = rec
            continue
        completed_at = latest_completed.get(rec.issue_number)
        if (
            rec.issue_number in closed_set
            or (completed_at is not None and completed_at <= cutoff_epoch)
            or keep_days == 0
        ):
            removed[key] = rec
        else:
            kept[key] = rec
    return kept, removed, pending_issues


def _partition_completion_reservations(
    reservations: dict[str, CompletionReservationValue],
    journal: dict[str, CompletionJournalValue],
    removed_journal_keys: frozenset[str],
    *,
    active_issues: frozenset[int],
    active_claims: frozenset[str],
    closed_set: frozenset[int],
) -> tuple[
    dict[str, CompletionReservationValue], dict[str, CompletionReservationValue]
]:
    kept: dict[str, CompletionReservationValue] = {}
    removed: dict[str, CompletionReservationValue] = {}
    for key, rec in reservations.items():
        if isinstance(rec, InvalidLedgerRecord):
            kept[key] = rec
            continue
        if rec.issue_number in active_issues or rec.generation_id in active_claims:
            kept[key] = rec
            continue
        j_key = journal_key_for(
            rec.repository_id, rec.issue_number, rec.generation_id, rec.completion_id
        )
        j_rec = journal.get(j_key)
        is_incomplete = j_rec is not None and (
            isinstance(j_rec, InvalidLedgerRecord)
            or j_rec.stage != CompleteStage.HANDED_OFF
            or _has_pending_downstream_policy(j_rec)
        )
        if is_incomplete:
            kept[key] = rec
            continue
        if j_key in removed_journal_keys or rec.issue_number in closed_set:
            removed[key] = rec
        else:
            kept[key] = rec
    return kept, removed


def _partition_replay_receipts(
    receipts: dict[str, CompletionReplayReceiptValue],
    removed_journal_keys: frozenset[str],
    pending_journal_issues: frozenset[int],
    *,
    active_issues: frozenset[int],
    active_claims: frozenset[str],
    closed_set: frozenset[int],
    latest_completed: dict[int, float],
    cutoff_epoch: float,
    keep_days: int,
) -> tuple[
    dict[str, CompletionReplayReceiptValue], dict[str, CompletionReplayReceiptValue]
]:
    kept: dict[str, CompletionReplayReceiptValue] = {}
    removed: dict[str, CompletionReplayReceiptValue] = {}
    for key, rec in receipts.items():
        if isinstance(rec, InvalidLedgerRecord):
            kept[key] = rec
            continue
        if (
            rec.record.issue_number in active_issues
            or rec.record.generation_id in active_claims
            or rec.record.issue_number in pending_journal_issues
            or rec.record.stage != CompleteStage.HANDED_OFF
            or _has_pending_downstream_policy(rec.record)
        ):
            kept[key] = rec
            continue
        j_key = journal_key_for(
            rec.record.repository_id,
            rec.record.issue_number,
            rec.record.generation_id,
            rec.record.completion_id,
        )
        completed_at = latest_completed.get(rec.record.issue_number)
        if (
            j_key in removed_journal_keys
            or rec.record.issue_number in closed_set
            or (completed_at is not None and completed_at <= cutoff_epoch)
            or keep_days == 0
        ):
            removed[key] = rec
        else:
            kept[key] = rec
    return kept, removed


def _partition_recovery_receipts(
    receipts: dict[str, RecoveryReceiptValue],
    *,
    active_issues: frozenset[int],
    active_claims: frozenset[str],
    closed_set: frozenset[int],
    cutoff_epoch: float,
) -> tuple[dict[str, RecoveryReceiptValue], dict[str, RecoveryReceiptValue]]:
    kept: dict[str, RecoveryReceiptValue] = {}
    removed: dict[str, RecoveryReceiptValue] = {}
    for key, rec in receipts.items():
        if isinstance(rec, InvalidLedgerRecord):
            kept[key] = rec
            continue
        if rec.issue_number in active_issues or rec.claim_id in active_claims:
            kept[key] = rec
            continue
        if (
            getattr(rec, "worktree_action", None) == "retain"
            and rec.issue_number not in closed_set
        ):
            kept[key] = rec
            continue
        recorded_epoch = _parse_iso_epoch(getattr(rec, "recorded_at", None))
        if recorded_epoch is not None and recorded_epoch <= cutoff_epoch:
            removed[key] = rec
        else:
            kept[key] = rec
    return kept, removed


@dataclass(frozen=True)
class _PartitionedLedgers:
    kept_journal: dict[str, CompletionJournalValue]
    removed_journal: dict[str, CompletionJournalValue]
    kept_res: dict[str, CompletionReservationValue]
    removed_res: dict[str, CompletionReservationValue]
    kept_replay: dict[str, CompletionReplayReceiptValue]
    removed_replay: dict[str, CompletionReplayReceiptValue]
    kept_recovery: dict[str, RecoveryReceiptValue]
    removed_recovery: dict[str, RecoveryReceiptValue]


def _build_archive_payload(
    *,
    now_epoch: float,
    keep_days: int,
    removed_launch: list[float],
    removed_cooldowns: dict[str, float],
    removed_cw: list[CompletedWorktree],
    removed_reclaim: dict[int, TaskReclaimRecord],
    ledgers: _PartitionedLedgers,
) -> dict[str, Any]:
    return {
        "archived_at": datetime.fromtimestamp(now_epoch, tz=UTC).isoformat(),
        "keep_days": keep_days,
        "launch_history": removed_launch,
        "usage_limit_cooldowns": removed_cooldowns,
        "completed_worktrees": [dataclasses.asdict(cw) for cw in removed_cw],
        "task_reclaim_counts": {
            str(k): dataclasses.asdict(v) for k, v in removed_reclaim.items()
        },
        "completion_journal": {
            k: encode_completion_value(v) for k, v in ledgers.removed_journal.items()
        },
        "completion_reservations": {
            k: encode_completion_value(v) for k, v in ledgers.removed_res.items()
        },
        "completion_replay_receipts": {
            k: encode_completion_value(v) for k, v in ledgers.removed_replay.items()
        },
        "recovery_receipts": {
            k: encode_recovery_receipt(v) for k, v in ledgers.removed_recovery.items()
        },
    }


def _partition_ledgers(
    state: RunState,
    *,
    keep_days: int,
    closed_set: frozenset[int],
    active_issues: frozenset[int],
    active_claims: frozenset[str],
    latest_completed: dict[int, float],
    cutoff_epoch: float,
) -> _PartitionedLedgers:
    kj, rj, pending = _partition_completion_journal(
        state.completion_journal,
        active_issues=active_issues,
        active_claims=active_claims,
        closed_set=closed_set,
        latest_completed=latest_completed,
        cutoff_epoch=cutoff_epoch,
        keep_days=keep_days,
    )
    rj_keys = frozenset(rj.keys())
    kr, rr = _partition_completion_reservations(
        state.completion_reservations,
        state.completion_journal,
        rj_keys,
        active_issues=active_issues,
        active_claims=active_claims,
        closed_set=closed_set,
    )
    kp, rp = _partition_replay_receipts(
        state.completion_replay_receipts,
        rj_keys,
        frozenset(pending),
        active_issues=active_issues,
        active_claims=active_claims,
        closed_set=closed_set,
        latest_completed=latest_completed,
        cutoff_epoch=cutoff_epoch,
        keep_days=keep_days,
    )
    krec, rrec = _partition_recovery_receipts(
        state.recovery_receipts,
        active_issues=active_issues,
        active_claims=active_claims,
        closed_set=closed_set,
        cutoff_epoch=cutoff_epoch,
    )
    return _PartitionedLedgers(kj, rj, kr, rr, kp, rp, krec, rrec)


def _build_new_state(
    state: RunState,
    *,
    kept_launch: list[float],
    kept_cw: list[CompletedWorktree],
    kept_reclaim: dict[int, TaskReclaimRecord],
    kept_cd: dict[str, float],
    ledgers: _PartitionedLedgers,
) -> RunState:
    return RunState(
        active_worktrees=dict(state.active_worktrees),
        launch_history=kept_launch,
        completed_worktrees=kept_cw,
        last_reconciled_at=state.last_reconciled_at,
        task_reclaim_counts=kept_reclaim,
        task_reclaim_lookup_cursor=_clamp_cursor(
            state.task_reclaim_lookup_cursor, len(kept_reclaim)
        ),
        pending_lock_release_notices=list(state.pending_lock_release_notices),
        completion_journal=ledgers.kept_journal,
        completion_reservations=ledgers.kept_res,
        completion_replay_receipts=ledgers.kept_replay,
        recovery_receipts=ledgers.kept_recovery,
        usage_limit_cooldowns=kept_cd,
    )


def _count_removed_entries(
    removed_launch: list[float],
    removed_cd: dict[str, float],
    removed_cw: list[CompletedWorktree],
    removed_reclaim: dict[int, TaskReclaimRecord],
    ledgers: _PartitionedLedgers,
) -> dict[str, int]:
    raw_counts = {
        "launch_history": len(removed_launch),
        "usage_limit_cooldowns": len(removed_cd),
        "completed_worktrees": len(removed_cw),
        "task_reclaim_counts": len(removed_reclaim),
        "completion_journal": len(ledgers.removed_journal),
        "completion_reservations": len(ledgers.removed_res),
        "completion_replay_receipts": len(ledgers.removed_replay),
        "recovery_receipts": len(ledgers.removed_recovery),
    }
    return {k: v for k, v in raw_counts.items() if v > 0}


def _partition_completed_worktrees(
    completed_worktrees: list[CompletedWorktree],
    *,
    cutoff_epoch: float,
    open_prs: Sequence[_OpenPullRequest] | None,
) -> tuple[list[CompletedWorktree], list[CompletedWorktree]]:
    protected = _protected_completed_ids(completed_worktrees, open_prs)
    kept = [
        cw
        for cw in completed_worktrees
        if cw.completed_at > cutoff_epoch or id(cw) in protected
    ]
    removed = [
        cw
        for cw in completed_worktrees
        if cw.completed_at <= cutoff_epoch and id(cw) not in protected
    ]
    return kept, removed


def _make_compaction_plan(
    state: RunState,
    *,
    now_epoch: float,
    keep_days: int,
    cutoff_epoch: float,
    kept_reclaim: dict[int, TaskReclaimRecord],
    removed_reclaim: dict[int, TaskReclaimRecord],
    ledgers: _PartitionedLedgers,
    open_prs: Sequence[_OpenPullRequest] | None = None,
) -> _CompactionPlan:
    kept_launch = [ts for ts in state.launch_history if ts > cutoff_epoch]
    removed_launch = [ts for ts in state.launch_history if ts <= cutoff_epoch]
    kept_cd = {k: v for k, v in state.usage_limit_cooldowns.items() if v > now_epoch}
    removed_cd = {
        k: v for k, v in state.usage_limit_cooldowns.items() if v <= now_epoch
    }
    kept_cw, removed_cw = _partition_completed_worktrees(
        state.completed_worktrees, cutoff_epoch=cutoff_epoch, open_prs=open_prs
    )
    archive_payload = _build_archive_payload(
        now_epoch=now_epoch,
        keep_days=keep_days,
        removed_launch=removed_launch,
        removed_cooldowns=removed_cd,
        removed_cw=removed_cw,
        removed_reclaim=removed_reclaim,
        ledgers=ledgers,
    )
    new_state = _build_new_state(
        state,
        kept_launch=kept_launch,
        kept_cw=kept_cw,
        kept_reclaim=kept_reclaim,
        kept_cd=kept_cd,
        ledgers=ledgers,
    )
    return _CompactionPlan(
        new_state=new_state,
        removed_counts=_count_removed_entries(
            removed_launch, removed_cd, removed_cw, removed_reclaim, ledgers
        ),
        archive_payload=archive_payload,
    )


def _build_compaction_plan(
    state: RunState,
    *,
    keep_days: int,
    closed_issue_numbers: Collection[int],
    now_epoch: float,
    open_prs: Sequence[_OpenPullRequest] | None = None,
) -> _CompactionPlan:
    cutoff_epoch = now_epoch - keep_days * 86400.0
    closed_set = frozenset(closed_issue_numbers)
    active_issues = frozenset(
        aw.core.issue_number for aw in state.active_worktrees.values()
    )
    active_claims = frozenset(
        aw.claim.claim_id for aw in state.active_worktrees.values() if aw.claim.claim_id
    )
    latest_completed = _latest_completed_at_by_issue(state.completed_worktrees)
    kept_reclaim, removed_reclaim = _partition_task_reclaim_counts(
        state.task_reclaim_counts,
        active_issues=active_issues,
        closed_set=closed_set,
    )
    ledgers = _partition_ledgers(
        state,
        keep_days=keep_days,
        closed_set=closed_set,
        active_issues=active_issues,
        active_claims=active_claims,
        latest_completed=latest_completed,
        cutoff_epoch=cutoff_epoch,
    )
    return _make_compaction_plan(
        state,
        now_epoch=now_epoch,
        keep_days=keep_days,
        cutoff_epoch=cutoff_epoch,
        kept_reclaim=kept_reclaim,
        removed_reclaim=removed_reclaim,
        ledgers=ledgers,
        open_prs=open_prs,
    )


def _commit_archive_file(tmp_path: Path, archive_dir: Path, ts_str: str) -> Path:
    for attempt in range(16):
        suffix = "" if attempt == 0 else f"-{uuid.uuid4().hex[:8]}"
        candidate = archive_dir / f"run_state-{ts_str}{suffix}.json.gz"
        try:
            os.link(tmp_path, candidate)
            return candidate
        except FileExistsError:
            continue
    raise RunStateCompactionError(
        f"Failed to allocate unique archive filename in {archive_dir}"
    )


def _write_archive_atomic(
    archive_dir: Path, payload: dict[str, Any], now_epoch: float
) -> Path:
    archive_dir.mkdir(parents=True, exist_ok=True)
    ts_str = datetime.fromtimestamp(now_epoch, tz=UTC).strftime("%Y%m%dT%H%M%SZ")
    encoded = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")

    fd, tmp_name = tempfile.mkstemp(
        dir=archive_dir, prefix=f".run_state-{ts_str}-", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as raw_fh:
            with gzip.GzipFile(fileobj=raw_fh, mode="wb") as gz_fh:
                gz_fh.write(encoded)
            raw_fh.flush()
            os.fsync(raw_fh.fileno())
        return _commit_archive_file(tmp_path, archive_dir, ts_str)
    finally:
        with contextlib.suppress(OSError):
            tmp_path.unlink()


def _apply_compaction_plan(
    path: Path,
    plan: _CompactionPlan,
    *,
    keep_days: int,
    archive: bool,
    archive_dir: str | Path | None,
    now_epoch: float,
    open_prs: Sequence[_OpenPullRequest] | None = None,
) -> RunStateCompactionResult:
    written_archive: Path | None = None
    if archive:
        target_dir = (
            Path(archive_dir) if archive_dir is not None else path.parent / "archives"
        )
        written_archive = _write_archive_atomic(
            target_dir, plan.archive_payload, now_epoch
        )

    retention_seconds = max(0.0, keep_days * 86400.0)
    save_run_state(
        plan.new_state,
        path,
        now=now_epoch,
        launch_window_seconds=retention_seconds,
        completed_retention_seconds=retention_seconds,
        open_prs=open_prs,
        max_completed_worktrees=max(500, len(plan.new_state.completed_worktrees)),
    )
    return RunStateCompactionResult(
        applied=True,
        removed_counts=plan.removed_counts,
        archive_path=written_archive,
        reason="compacted",
    )


def _load_state(path: Path) -> RunState:
    try:
        return load_run_state_readonly(path)
    except (OSError, ValueError) as error:
        raise RunStateCompactionError(
            f"Failed to load run_state at {path}: {error}"
        ) from error


def compact_run_state(
    run_state_path: str | Path,
    *,
    keep_days: int = 14,
    apply: bool = False,
    archive: bool = True,
    archive_dir: str | Path | None = None,
    closed_issue_numbers: Collection[int] = (),
    open_prs: Sequence[_OpenPullRequest] | None = None,
    now: float | None = None,
) -> RunStateCompactionResult:
    """Compact completed/expired history in ``run_state.json`` fail-closed."""
    if isinstance(keep_days, bool) or keep_days < 0:
        raise ValueError("keep_days must be >= 0")

    path = Path(run_state_path)
    now_epoch = time.time() if now is None else float(now)

    with _acquire_compaction_locks(path):
        if not path.exists():
            return RunStateCompactionResult(False, {}, None, "run_state not found")
        plan = _build_compaction_plan(
            _load_state(path),
            keep_days=keep_days,
            closed_issue_numbers=closed_issue_numbers,
            now_epoch=now_epoch,
            open_prs=open_prs,
        )
        if sum(plan.removed_counts.values()) == 0:
            return RunStateCompactionResult(False, {}, None, "no-op")
        if not apply:
            return RunStateCompactionResult(False, plan.removed_counts, None, "preview")
        return _apply_compaction_plan(
            path,
            plan,
            keep_days=keep_days,
            archive=archive,
            archive_dir=archive_dir,
            now_epoch=now_epoch,
            open_prs=open_prs,
        )
