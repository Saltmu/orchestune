"""Tests for orchestune.ledger.events_compaction."""

from __future__ import annotations

import gzip
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from orchestune.dispatch.reporting.promotion import confirmed_promotion_intent_ids
from orchestune.infra.process_utils import FileLock
from orchestune.ledger import events_compaction
from orchestune.ledger.events_compaction import (
    COMPACTION_CHECKPOINT_EVENT_TYPE,
    COMPACTION_CHECKPOINT_SCHEMA_VERSION,
    EventsCompactionError,
    EventsCompactionLockError,
    EventsCompactionResult,
    compact_events_log,
    extract_promotion_intent_ids,
)


def _write_jsonl(path: Path, records: list[dict[str, object]]) -> str:
    content = "".join(json.dumps(r) + "\n" for r in records)
    path.write_text(content, encoding="utf-8")
    return content


def _make_record(
    ts: datetime,
    intent_ids: list[str] | None = None,
    *,
    extra: dict[str, object] | None = None,
) -> dict[str, object]:
    record: dict[str, object] = {
        "timestamp": ts.isoformat().replace("+00:00", "Z"),
        "promotion_events": [{"intent_id": iid} for iid in (intent_ids or [])],
    }
    if extra:
        record.update(extra)
    return record


def test_preview_does_not_modify_file_and_returns_planned_counts(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
    events_path = tmp_path / "events.jsonl"
    run_state_path = tmp_path / "run_state.json"

    records = [
        _make_record(now - timedelta(days=30), ["intent-1", "intent-2"]),
        _make_record(now - timedelta(days=20), ["intent-2", "intent-3"]),
        _make_record(now - timedelta(days=2), ["intent-4"]),
    ]
    original_text = _write_jsonl(events_path, records)

    result = compact_events_log(
        events_path,
        run_state_path,
        keep_days=14,
        keep_lines=1,
        apply=False,
        now=now,
    )

    assert isinstance(result, EventsCompactionResult)
    assert result.applied is False
    assert result.total_lines == 3
    assert result.kept_lines == 1
    assert result.compacted_lines == 2
    assert result.preserved_intent_ids == 3
    assert result.archive_path is None
    assert result.reason == "preview"
    assert events_path.read_text(encoding="utf-8") == original_text
    assert not (tmp_path / "archives").exists()


def test_apply_creates_gzip_archive_and_preserves_confirmed_intent_ids(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
    events_path = tmp_path / "events.jsonl"
    run_state_path = tmp_path / "run_state.json"

    records = [
        _make_record(now - timedelta(days=30), ["intent-b", "intent-a"]),
        _make_record(now - timedelta(days=25), ["intent-c", "intent-a"]),
        _make_record(now - timedelta(days=1), ["intent-d"]),
    ]
    _write_jsonl(events_path, records)
    before_ids = confirmed_promotion_intent_ids(events_path)

    result = compact_events_log(
        events_path,
        run_state_path,
        keep_days=14,
        keep_lines=1,
        apply=True,
        archive=True,
        now=now,
    )

    assert result.applied is True
    assert result.total_lines == 3
    assert result.kept_lines == 1
    assert result.compacted_lines == 2
    assert result.preserved_intent_ids == 3
    assert result.reason == "compacted"
    assert result.archive_path is not None
    assert result.archive_path.exists()
    assert result.archive_path.name == "events-20261130T120000Z.jsonl.gz"

    with gzip.open(result.archive_path, "rt", encoding="utf-8") as gz:
        archived_lines = [line for line in gz.read().splitlines() if line.strip()]
    assert len(archived_lines) == 3

    after_ids = confirmed_promotion_intent_ids(events_path)
    assert after_ids == before_ids
    assert extract_promotion_intent_ids(events_path) == before_ids

    new_lines = [
        json.loads(line)
        for line in events_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(new_lines) == 2
    checkpoint = new_lines[0]
    assert checkpoint["schema_version"] == COMPACTION_CHECKPOINT_SCHEMA_VERSION
    assert checkpoint["event_type"] == COMPACTION_CHECKPOINT_EVENT_TYPE
    assert checkpoint["compacted_lines"] == 2
    assert checkpoint["promotion_events"] == [
        {"intent_id": "intent-a"},
        {"intent_id": "intent-b"},
        {"intent_id": "intent-c"},
    ]


def test_compaction_is_idempotent_across_multiple_runs_with_checkpoint(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
    events_path = tmp_path / "events.jsonl"
    run_state_path = tmp_path / "run_state.json"

    records = [
        {
            "schema_version": 1,
            "event_type": COMPACTION_CHECKPOINT_EVENT_TYPE,
            "compacted_at": (now - timedelta(days=40))
            .isoformat()
            .replace("+00:00", "Z"),
            "compacted_lines": 5,
            "promotion_events": [{"intent_id": "intent-old-0"}],
        },
        _make_record(now - timedelta(days=25), ["intent-old-1"]),
        _make_record(now - timedelta(days=20), ["intent-old-2"]),
        _make_record(now - timedelta(days=1), ["intent-recent"]),
    ]
    _write_jsonl(events_path, records)
    expected_ids = confirmed_promotion_intent_ids(events_path)

    first = compact_events_log(
        events_path,
        run_state_path,
        keep_days=14,
        keep_lines=1,
        apply=True,
        now=now,
    )
    assert first.applied is True
    assert confirmed_promotion_intent_ids(events_path) == expected_ids

    # Second compaction later in time so the first checkpoint and kept line are now old
    later = now + timedelta(days=20)
    second = compact_events_log(
        events_path,
        run_state_path,
        keep_days=14,
        keep_lines=0,
        apply=True,
        now=later,
    )
    assert second.applied is True
    assert confirmed_promotion_intent_ids(events_path) == expected_ids


def test_keep_days_and_keep_lines_union_boundary_and_noop(tmp_path: Path) -> None:
    now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
    events_path = tmp_path / "events.jsonl"
    run_state_path = tmp_path / "run_state.json"

    # 1st: old & outside keep_lines -> compacted
    # 2nd: recent & outside keep_lines (index 1 < 4-1=3) -> kept by keep_days
    # 3rd: old & inside keep_lines? Let's put recent at index 1,2 and old at index 3 (last line)
    records = [
        _make_record(now - timedelta(days=30), ["old-drop"]),
        _make_record(now - timedelta(days=2), ["recent-1"]),
        _make_record(now - timedelta(days=1), ["recent-2"]),
        _make_record(now - timedelta(days=40), ["old-tail-kept"]),
    ]
    _write_jsonl(events_path, records)

    result = compact_events_log(
        events_path,
        run_state_path,
        keep_days=14,
        keep_lines=1,
        apply=False,
        now=now,
    )
    assert result.total_lines == 4
    assert result.kept_lines == 3
    assert result.compacted_lines == 1
    assert result.reason == "preview"

    # When keep_lines >= total_lines, compacted_lines == 0 -> no-op
    noop = compact_events_log(
        events_path,
        run_state_path,
        keep_days=14,
        keep_lines=10,
        apply=True,
        now=now,
    )
    assert noop.applied is False
    assert noop.compacted_lines == 0
    assert noop.kept_lines == 4
    assert noop.reason == "no-op"


@pytest.mark.parametrize(
    "bad_line",
    [
        "{not-json",
        "[]",
        '{"timestamp": "2026-11-01T00:00:00Z", "promotion_events": "not-a-list"}',
    ],
)
def test_fail_closed_on_malformed_line_leaves_files_untouched(
    tmp_path: Path, bad_line: str
) -> None:
    now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
    events_path = tmp_path / "events.jsonl"
    run_state_path = tmp_path / "run_state.json"
    archive_dir = tmp_path / "archives"

    good_line = json.dumps(_make_record(now - timedelta(days=30), ["intent-1"]))
    original = f"{good_line}\n{bad_line}\n"
    events_path.write_text(original, encoding="utf-8")

    with pytest.raises(EventsCompactionError):
        compact_events_log(
            events_path,
            run_state_path,
            keep_days=14,
            keep_lines=1,
            apply=True,
            archive_dir=archive_dir,
            now=now,
        )

    assert events_path.read_text(encoding="utf-8") == original
    assert not archive_dir.exists()


@pytest.mark.parametrize("lock_suffix", [".dispatch-loop.lock", ".lock"])
def test_lock_contention_raises_lock_error(tmp_path: Path, lock_suffix: str) -> None:
    events_path = tmp_path / "events.jsonl"
    run_state_path = tmp_path / "run_state.json"
    _write_jsonl(events_path, [_make_record(datetime.now(UTC), ["intent-1"])])

    lock_path = run_state_path.with_suffix(lock_suffix)
    with FileLock(lock_path, timeout=0.0):
        with pytest.raises(EventsCompactionLockError):
            compact_events_log(events_path, run_state_path, apply=False)


def test_apply_without_archive_creates_no_archive_file(tmp_path: Path) -> None:
    now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
    events_path = tmp_path / "events.jsonl"
    run_state_path = tmp_path / "run_state.json"

    records = [
        _make_record(now - timedelta(days=30), ["intent-1"]),
        _make_record(now - timedelta(days=1), ["intent-2"]),
    ]
    _write_jsonl(events_path, records)
    before_ids = confirmed_promotion_intent_ids(events_path)

    result = compact_events_log(
        events_path,
        run_state_path,
        keep_days=14,
        keep_lines=1,
        apply=True,
        archive=False,
        now=now,
    )

    assert result.applied is True
    assert result.archive_path is None
    assert not (tmp_path / "archives").exists()
    assert confirmed_promotion_intent_ids(events_path) == before_ids


def test_missing_events_log_and_invalid_arguments(tmp_path: Path) -> None:
    events_path = tmp_path / "missing.jsonl"
    run_state_path = tmp_path / "run_state.json"

    assert extract_promotion_intent_ids(events_path) == frozenset()

    res = compact_events_log(events_path, run_state_path)
    assert res.applied is False
    assert res.reason == "events log not found"

    with pytest.raises(ValueError):
        compact_events_log(events_path, run_state_path, keep_days=-1)

    with pytest.raises(ValueError):
        compact_events_log(events_path, run_state_path, keep_lines=-1)


def test_self_verification_mismatch_aborts_without_modifying_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
    events_path = tmp_path / "events.jsonl"
    run_state_path = tmp_path / "run_state.json"

    records = [
        _make_record(now - timedelta(days=30), ["intent-1"]),
        _make_record(now - timedelta(days=1), ["intent-2"]),
    ]
    original = _write_jsonl(events_path, records)

    real_extract = events_compaction.extract_promotion_intent_ids

    def fake_extract(path: str | Path) -> frozenset[str]:
        if ".tmp." in Path(path).name:
            return frozenset({"corrupted"})
        return real_extract(path)

    monkeypatch.setattr(events_compaction, "extract_promotion_intent_ids", fake_extract)

    with pytest.raises(EventsCompactionError):
        compact_events_log(
            events_path,
            run_state_path,
            keep_days=14,
            keep_lines=1,
            apply=True,
            archive=False,
            now=now,
        )

    assert events_path.read_text(encoding="utf-8") == original
    leftover_temps = list(tmp_path.glob("events.jsonl.tmp.*"))
    assert leftover_temps == []


def test_blank_lines_and_invalid_or_naive_timestamps(tmp_path: Path) -> None:
    now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
    events_path = tmp_path / "events.jsonl"
    run_state_path = tmp_path / "run_state.json"

    lines = [
        "",
        json.dumps(
            {"timestamp": "not-a-date", "promotion_events": [{"intent_id": "i1"}]}
        ),
        json.dumps(
            {
                "timestamp": (now - timedelta(days=1)).replace(tzinfo=None).isoformat(),
                "promotion_events": [{"intent_id": "i2"}],
            }
        ),
        json.dumps({"promotion_events": [{"intent_id": "i3"}]}),
    ]
    events_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    result = compact_events_log(
        events_path,
        run_state_path,
        keep_days=14,
        keep_lines=1,
        apply=True,
        archive=False,
        now=now,
    )
    assert result.applied is True
    assert result.total_lines == 3
    assert result.kept_lines == 2
    assert result.compacted_lines == 1
    assert extract_promotion_intent_ids(events_path) == frozenset({"i1", "i2", "i3"})


def test_numeric_unix_timestamps_are_retained_by_keep_days(tmp_path: Path) -> None:
    now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
    events_path = tmp_path / "events.jsonl"
    run_state_path = tmp_path / "run_state.json"

    records = [
        {
            "timestamp": (now - timedelta(days=30)).timestamp(),
            "promotion_events": [{"intent_id": "old-num"}],
        },
        {
            "timestamp": (now - timedelta(hours=1)).timestamp(),
            "promotion_events": [{"intent_id": "recent-num-1"}],
        },
        {
            "timestamp": (now - timedelta(minutes=10)).timestamp(),
            "promotion_events": [{"intent_id": "recent-num-2"}],
        },
    ]
    _write_jsonl(events_path, records)

    result = compact_events_log(
        events_path,
        run_state_path,
        keep_days=14,
        keep_lines=1,
        apply=True,
        archive=False,
        now=now,
    )
    assert result.applied is True
    assert result.total_lines == 3
    assert result.kept_lines == 2
    assert result.compacted_lines == 1
    assert confirmed_promotion_intent_ids(events_path) == frozenset(
        {"old-num", "recent-num-1", "recent-num-2"}
    )


def test_consecutive_compactions_within_same_second_do_not_overwrite_archive(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
    events_path = tmp_path / "events.jsonl"
    run_state_path = tmp_path / "run_state.json"

    _write_jsonl(
        events_path,
        [_make_record(now - timedelta(days=1), ["intent-1"])],
    )

    first = compact_events_log(
        events_path,
        run_state_path,
        keep_days=0,
        keep_lines=0,
        apply=True,
        archive=True,
        now=now,
    )
    assert first.applied is True
    assert first.archive_path is not None
    assert first.archive_path.name == "events-20261130T120000Z.jsonl.gz"

    second = compact_events_log(
        events_path,
        run_state_path,
        keep_days=0,
        keep_lines=0,
        apply=True,
        archive=True,
        now=now + timedelta(microseconds=500_000),
    )
    assert second.applied is True
    assert second.archive_path is not None
    assert second.archive_path.name == "events-20261130T120000Z-1.jsonl.gz"
    assert first.archive_path.exists()
    assert second.archive_path.exists()
