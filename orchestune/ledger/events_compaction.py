"""Safe, single-owner-locked compaction and archiving for ``events.jsonl`` (#1994)."""

from __future__ import annotations

import gzip
import json
import os
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from orchestune.infra.process_utils import FileLock, FileLockContentionError

COMPACTION_CHECKPOINT_EVENT_TYPE = "compaction_checkpoint"
COMPACTION_CHECKPOINT_SCHEMA_VERSION = 1


class EventsCompactionError(RuntimeError):
    """Raised when ``events.jsonl`` compaction fails validation or verification."""


class EventsCompactionLockError(EventsCompactionError):
    """Raised when compaction cannot acquire the required runtime locks."""


@dataclass(frozen=True, slots=True)
class EventsCompactionResult:
    """Outcome summary of an ``events.jsonl`` compaction or preview run."""

    applied: bool
    total_lines: int
    kept_lines: int
    compacted_lines: int
    preserved_intent_ids: int
    archive_path: Path | None
    reason: str


def _extract_entry_intent_ids(
    entry: dict[str, object], source_name: str, line_no: int
) -> list[str]:
    events = entry.get("promotion_events", [])
    if not isinstance(events, list):
        raise EventsCompactionError(
            f"{source_name} line {line_no} has non-list promotion_events"
        )
    return [
        event["intent_id"]
        for event in events
        if isinstance(event, dict) and isinstance(event.get("intent_id"), str)
    ]


def _parse_events_lines(path: Path) -> list[tuple[str, dict[str, object]]]:
    records: list[tuple[str, dict[str, object]]] = []
    try:
        with path.open(encoding="utf-8") as handle:
            for line_no, raw_line in enumerate(handle, start=1):
                stripped = raw_line.strip()
                if not stripped:
                    continue
                entry = json.loads(stripped)
                if not isinstance(entry, dict):
                    raise EventsCompactionError(
                        f"{path.name} line {line_no} is not a JSON object"
                    )
                _extract_entry_intent_ids(entry, path.name, line_no)
                records.append((stripped, entry))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EventsCompactionError(f"cannot read {path.name}: {exc}") from exc
    return records


def _collect_intent_ids(
    entries: Iterable[dict[str, object]], source_name: str
) -> frozenset[str]:
    ids: set[str] = set()
    for line_no, entry in enumerate(entries, start=1):
        ids.update(_extract_entry_intent_ids(entry, source_name, line_no))
    return frozenset(ids)


def extract_promotion_intent_ids(events_log_path: str | Path) -> frozenset[str]:
    """Extract all promotion ``intent_id`` values from ``events.jsonl``.

    Returns an empty ``frozenset`` if the file does not exist. Any malformed
    line or non-list ``promotion_events`` raises ``EventsCompactionError``.
    """
    path = Path(events_log_path)
    if not path.exists():
        return frozenset()
    records = _parse_events_lines(path)
    return _collect_intent_ids((entry for _, entry in records), path.name)


def _parse_record_timestamp(entry: dict[str, object]) -> datetime | None:
    for key in ("timestamp", "compacted_at"):
        raw = entry.get(key)
        if isinstance(raw, int | float) and not isinstance(raw, bool):
            try:
                return datetime.fromtimestamp(float(raw), tz=UTC)
            except (OverflowError, OSError, ValueError):
                continue
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            continue
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    return None


def _partition_records(
    records: list[tuple[str, dict[str, object]]],
    *,
    keep_lines: int,
    cutoff: datetime,
) -> tuple[list[tuple[str, dict[str, object]]], list[tuple[str, dict[str, object]]]]:
    total = len(records)
    tail_start = max(0, total - keep_lines)
    compacted: list[tuple[str, dict[str, object]]] = []
    kept: list[tuple[str, dict[str, object]]] = []
    for idx, item in enumerate(records):
        _, entry = item
        ts = _parse_record_timestamp(entry)
        if idx >= tail_start or (ts is not None and ts >= cutoff):
            kept.append(item)
        else:
            compacted.append(item)
    return compacted, kept


def _write_gzip_archive(lines: list[str], archive_path: Path) -> None:
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=archive_path.parent, prefix=f"{archive_path.name}.tmp."
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as raw_file:
            with gzip.GzipFile(fileobj=raw_file, mode="wb") as gz_file:
                payload = "".join(f"{line}\n" for line in lines).encode("utf-8")
                gz_file.write(payload)
            raw_file.flush()
            os.fsync(raw_file.fileno())
        os.replace(tmp_path, archive_path)
    except BaseException:  # cleanup: must run on BaseException
        tmp_path.unlink(missing_ok=True)
        raise


def _write_compacted_events(
    events_path: Path,
    checkpoint_line: str,
    kept_lines: list[str],
    expected_intent_ids: frozenset[str],
) -> None:
    events_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=events_path.parent, prefix=f"{events_path.name}.tmp."
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(checkpoint_line + "\n")
            for line in kept_lines:
                handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        verified_ids = extract_promotion_intent_ids(tmp_path)
        if verified_ids != expected_intent_ids:
            raise EventsCompactionError(
                "self-verification failed: preserved intent_ids mismatch"
            )
        os.replace(tmp_path, events_path)
    except BaseException:  # cleanup: must run on BaseException
        tmp_path.unlink(missing_ok=True)
        raise


def compact_events_log(
    events_log_path: str | Path,
    run_state_path: str | Path,
    *,
    keep_days: int = 14,
    keep_lines: int = 500,
    apply: bool = False,
    archive: bool = True,
    archive_dir: str | Path | None = None,
    now: datetime | None = None,
) -> EventsCompactionResult:
    """Preview or atomically compact ``events.jsonl`` under runtime locks."""
    if keep_days < 0 or keep_lines < 0:
        raise ValueError("keep_days and keep_lines must be non-negative")

    events_path = Path(events_log_path)
    state_path = Path(run_state_path)
    dispatch_lock_path = state_path.with_suffix(".dispatch-loop.lock")
    state_lock_path = state_path.with_suffix(".lock")

    try:
        with FileLock(dispatch_lock_path, timeout=0.0):
            with FileLock(state_lock_path, timeout=0.0):
                return _compact_locked(
                    events_path,
                    keep_days=keep_days,
                    keep_lines=keep_lines,
                    apply=apply,
                    archive=archive,
                    archive_dir=archive_dir,
                    now=now,
                )
    except FileLockContentionError as exc:
        raise EventsCompactionLockError(str(exc)) from exc


def _build_checkpoint(
    compacted: list[tuple[str, dict[str, object]]],
    source_name: str,
    ref_now: datetime,
) -> tuple[dict[str, object], list[str]]:
    compacted_ids = sorted(
        _collect_intent_ids((entry for _, entry in compacted), source_name)
    )
    checkpoint: dict[str, object] = {
        "schema_version": COMPACTION_CHECKPOINT_SCHEMA_VERSION,
        "event_type": COMPACTION_CHECKPOINT_EVENT_TYPE,
        "compacted_at": ref_now.isoformat().replace("+00:00", "Z"),
        "compacted_lines": len(compacted),
        "promotion_events": [{"intent_id": intent_id} for intent_id in compacted_ids],
    }
    return checkpoint, compacted_ids


def _resolve_archive_path(archive_dir: Path, ref_now: datetime) -> Path:
    stem = f"events-{ref_now.strftime('%Y%m%dT%H%M%SZ')}"
    candidate = archive_dir / f"{stem}.jsonl.gz"
    counter = 1
    while candidate.exists():
        candidate = archive_dir / f"{stem}-{counter}.jsonl.gz"
        counter += 1
    return candidate


def _apply_compaction(
    events_path: Path,
    records: list[tuple[str, dict[str, object]]],
    kept: list[tuple[str, dict[str, object]]],
    compacted: list[tuple[str, dict[str, object]]],
    original_intent_ids: frozenset[str],
    *,
    archive: bool,
    archive_dir: str | Path | None,
    ref_now: datetime,
) -> EventsCompactionResult:
    checkpoint, compacted_ids = _build_checkpoint(compacted, events_path.name, ref_now)
    archive_dest: Path | None = None
    if archive:
        target_archive_dir = (
            Path(archive_dir)
            if archive_dir is not None
            else events_path.parent / "archives"
        )
        archive_dest = _resolve_archive_path(target_archive_dir, ref_now)
        _write_gzip_archive([raw for raw, _ in records], archive_dest)

    checkpoint_line = json.dumps(checkpoint, ensure_ascii=False, separators=(",", ":"))
    _write_compacted_events(
        events_path,
        checkpoint_line,
        [raw for raw, _ in kept],
        original_intent_ids,
    )
    return EventsCompactionResult(
        applied=True,
        total_lines=len(records),
        kept_lines=len(kept),
        compacted_lines=len(compacted),
        preserved_intent_ids=len(compacted_ids),
        archive_path=archive_dest,
        reason="compacted",
    )


def _noop_result(
    reason: str, *, total_lines: int = 0, kept_lines: int = 0
) -> EventsCompactionResult:
    return EventsCompactionResult(
        applied=False,
        total_lines=total_lines,
        kept_lines=kept_lines,
        compacted_lines=0,
        preserved_intent_ids=0,
        archive_path=None,
        reason=reason,
    )


def _compact_locked(
    events_path: Path,
    *,
    keep_days: int,
    keep_lines: int,
    apply: bool,
    archive: bool,
    archive_dir: str | Path | None,
    now: datetime | None,
) -> EventsCompactionResult:
    if not events_path.exists():
        return _noop_result("events log not found")

    records = _parse_events_lines(events_path)
    original_intent_ids = _collect_intent_ids(
        (entry for _, entry in records), events_path.name
    )
    ref_now = (now or datetime.now(UTC)).astimezone(UTC)
    compacted, kept = _partition_records(
        records, keep_lines=keep_lines, cutoff=ref_now - timedelta(days=keep_days)
    )
    if not compacted:
        return _noop_result("no-op", total_lines=len(records), kept_lines=len(kept))

    if not apply:
        _, compacted_ids = _build_checkpoint(compacted, events_path.name, ref_now)
        return EventsCompactionResult(
            applied=False,
            total_lines=len(records),
            kept_lines=len(kept),
            compacted_lines=len(compacted),
            preserved_intent_ids=len(compacted_ids),
            archive_path=None,
            reason="preview",
        )

    return _apply_compaction(
        events_path,
        records,
        kept,
        compacted,
        original_intent_ids,
        archive=archive,
        archive_dir=archive_dir,
        ref_now=ref_now,
    )
