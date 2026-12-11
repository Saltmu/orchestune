"""Plan or upload local telemetry with a checkpoint independent of dispatch."""

from __future__ import annotations

import gzip
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from uuid import uuid4

from orchestune.infra.gcs_upload import fetch_access_token, upload_gzip_object
from orchestune.infra.json_state import write_json_atomic
from orchestune.infra.process_utils import file_lock
from orchestune.maintenance.stats import resolve_repo_slug
from orchestune.maintenance.sync_records import Record, collect_sync_records

_BUCKET_URI = re.compile(r"gs://([a-z0-9][a-z0-9._-]{1,220}[a-z0-9])/?")
_REPO_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+")
_OBJECT_SUFFIX = re.compile(
    r"dt=\d{4}-\d{2}-\d{2}/\d{8}T\d{6}Z-(?:local|ci|vm)-[a-f0-9]{32}\.jsonl\.gz"
)


@dataclass(frozen=True)
class SyncTarget:
    bucket: str
    repo: str
    source: str
    key_path: Path

    @classmethod
    def resolve(
        cls, root: Path, bucket_uri: str, source: str, key_path: Path
    ) -> SyncTarget:
        bucket = _BUCKET_URI.fullmatch(bucket_uri)
        if bucket is None:
            raise ValueError("telemetry bucket must be a gs://<bucket> URI")
        repo = resolve_repo_slug(root)
        if not _REPO_SLUG.fullmatch(repo):
            raise ValueError(
                "telemetry sync requires an origin remote with an owner/repo"
            )
        if source not in {"local", "ci", "vm"}:
            raise ValueError("ORCHESTUNE_TELEMETRY_SOURCE must be local, ci, or vm")
        return cls(bucket.group(1), repo, source, key_path)

    @property
    def prefix(self) -> str:
        return f"telemetry/repo={self.repo.replace('/', '__')}/"

    def checkpoint(self, root: Path) -> Path:
        destination = f"{self.bucket}/{self.prefix}"
        identity = hashlib.sha256(destination.encode()).hexdigest()
        return root / ".orchestune" / "telemetry-sync" / f"{identity}.json"


@dataclass(frozen=True)
class _Batch:
    name: str
    records: dict[str, Record]

    def gzip_payload(self) -> bytes:
        lines = (
            json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False)
            for record in self.records.values()
        )
        return gzip.compress(("".join(line + "\n" for line in lines)).encode(), mtime=0)


@dataclass
class _Checkpoint:
    sent: set[str] = field(default_factory=set)
    pending: _Batch | None = None

    def save(self, path: Path) -> None:
        pending = self.pending
        write_json_atomic(
            path,
            {
                "version": 1,
                "sent": sorted(self.sent),
                "pending": {"name": pending.name, "records": pending.records}
                if pending
                else None,
            },
        )


def _parse_pending(value: object, prefix: str) -> _Batch | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError
    name, records = value.get("name"), value.get("records")
    if not isinstance(name, str) or not name.startswith(prefix):
        raise ValueError
    if not _OBJECT_SUFFIX.fullmatch(name.removeprefix(prefix)):
        raise ValueError
    if (
        not isinstance(records, dict)
        or not records
        or not all(isinstance(record, dict) for record in records.values())
    ):
        raise ValueError
    return _Batch(name, records)


def _load_checkpoint(path: Path, prefix: str) -> _Checkpoint:
    try:
        raw = json.loads(path.read_bytes())
        if not isinstance(raw, dict) or raw.get("version") != 1:
            raise ValueError
        sent = raw.get("sent")
        if not isinstance(sent, list) or not all(
            isinstance(item, str) for item in sent
        ):
            raise ValueError
        return _Checkpoint(set(sent), _parse_pending(raw["pending"], prefix))
    except FileNotFoundError:
        return _Checkpoint()
    except (ValueError, KeyError, RecursionError):
        raise ValueError("telemetry sync checkpoint is invalid") from None


def _plan_batches(
    target: SyncTarget, state: _Checkpoint, records: dict[str, Record]
) -> list[_Batch]:
    batches = [state.pending] if state.pending else []
    pending_ids = state.pending.records.keys() if state.pending else set()
    by_day: dict[str, dict[str, Record]] = {}
    for identity, record in records.items():
        if identity not in state.sent and identity not in pending_ids:
            day = cast(str, record["recorded_at"])[:10]
            by_day.setdefault(day, {})[identity] = record

    now = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    batches.extend(
        _Batch(
            f"{target.prefix}dt={day}/{now}-{target.source}-{uuid4().hex}.jsonl.gz",
            records,
        )
        for day, records in sorted(by_day.items())
    )
    return batches


@dataclass(frozen=True)
class SyncResult:
    objects: tuple[tuple[str, int], ...]
    malformed: int


@dataclass(frozen=True)
class TelemetrySync:
    root: Path
    events_log: Path
    archive_dir: Path
    report_dir: Path
    target: SyncTarget

    def run(self, *, apply: bool) -> SyncResult:
        checkpoint_path = self.target.checkpoint(self.root)
        if apply:
            lock = checkpoint_path.with_suffix(".lock")
            if lock.is_symlink():
                raise ValueError("telemetry sync lock must not be a symlink")
            with file_lock(lock):
                return self._run_locked(checkpoint_path, apply=True)
        return self._run_locked(checkpoint_path, apply=False)

    def _run_locked(self, path: Path, *, apply: bool) -> SyncResult:
        if path.is_symlink():
            raise ValueError("telemetry sync checkpoint must not be a symlink")
        target = self.target
        state = _load_checkpoint(path, target.prefix)
        records, malformed = collect_sync_records(
            self.events_log,
            self.archive_dir,
            self.report_dir,
            repo=target.repo,
            source=target.source,
        )
        batches = _plan_batches(target, state, records)
        if apply and batches:
            token = fetch_access_token(target.key_path)
            for batch in batches:
                # Persist both the UUID and projected payload before the POST,
                # so restarts can replay it even if the input logs were pruned.
                state.pending = batch
                state.save(path)
                upload_gzip_object(
                    target.bucket, batch.name, batch.gzip_payload(), token
                )
                state.sent.update(batch.records)
                state.pending = None
                state.save(path)
        return SyncResult(
            tuple(
                (f"gs://{target.bucket}/{batch.name}", len(batch.records))
                for batch in batches
            ),
            malformed,
        )
