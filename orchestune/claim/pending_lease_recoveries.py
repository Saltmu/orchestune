"""Shared durable journal for pending remote lease and global reservation recoveries."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from orchestune.claim.lease_contracts import (
    LEASE_SCHEMA_VERSION,
    RemoteLeaseEntry,
    RemoteLeaseRecord,
)
from orchestune.infra.process_utils import file_lock


def _resolve_git_common_dir(repo_root: Path) -> Path | None:
    dot_git = repo_root / ".git"
    if dot_git.is_dir():
        return dot_git
    if not dot_git.is_file():
        return None
    try:
        text = dot_git.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text.startswith("gitdir:"):
        return None
    raw_gitdir = text.split(":", 1)[1].strip()
    gitdir = Path(raw_gitdir)
    if not gitdir.is_absolute():
        gitdir = (repo_root / gitdir).resolve()
    commondir_file = gitdir / "commondir"
    if commondir_file.is_file():
        try:
            raw_common = commondir_file.read_text(encoding="utf-8").strip()
            common = Path(raw_common)
            return common if common.is_absolute() else (gitdir / common).resolve()
        except OSError:
            return gitdir
    return gitdir


def pending_lease_recoveries_path(repo_root: Path) -> Path:
    common_git_dir = _resolve_git_common_dir(repo_root)
    if common_git_dir is not None:
        return common_git_dir / "orchestune" / "pending_lease_recoveries.json"
    return repo_root / ".orchestune" / "pending_lease_recoveries.json"


def _legacy_worktree_recoveries_path(repo_root: Path) -> Path | None:
    if not (repo_root / ".git").is_file():
        return None
    legacy = repo_root / ".orchestune" / "pending_lease_recoveries.json"
    if legacy.resolve() == pending_lease_recoveries_path(repo_root).resolve():
        return None
    return legacy


def _read_recoveries_file(path: Path) -> dict[int, dict[str, Any]]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                int(k): v
                for k, v in data.items()
                if isinstance(v, dict) and isinstance(v.get("record"), dict)
            }
    except (OSError, ValueError, TypeError):
        return {}
    return {}


def load_pending_lease_recoveries(repo_root: Path) -> dict[int, dict[str, Any]]:
    mapping = _read_recoveries_file(pending_lease_recoveries_path(repo_root))
    legacy_path = _legacy_worktree_recoveries_path(repo_root)
    if legacy_path is not None and legacy_path.is_file():
        for issue_num, entry in _read_recoveries_file(legacy_path).items():
            mapping.setdefault(issue_num, entry)
    return mapping


def _pending_lease_recoveries_lock_path(repo_root: Path) -> Path:
    return pending_lease_recoveries_path(repo_root).with_suffix(".lock")


def save_pending_lease_recoveries(
    repo_root: Path, mapping: dict[int, dict[str, Any]]
) -> None:
    path = pending_lease_recoveries_path(repo_root)
    if not mapping:
        if path.is_file():
            try:
                path.unlink()
            except OSError:
                pass
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {str(k): v for k, v in sorted(mapping.items())}, sort_keys=True
    )
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _update_pending_lease_recoveries(
    repo_root: Path,
    updater: Callable[[dict[int, dict[str, Any]]], bool],
) -> None:
    lock_path = _pending_lease_recoveries_lock_path(repo_root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(lock_path, timeout=10.0):
        shared_path = pending_lease_recoveries_path(repo_root)
        mapping = _read_recoveries_file(shared_path)
        legacy_path = _legacy_worktree_recoveries_path(repo_root)
        migrated = False
        if legacy_path is not None and legacy_path.is_file():
            for issue_num, entry in _read_recoveries_file(legacy_path).items():
                if issue_num not in mapping:
                    mapping[issue_num] = entry
                    migrated = True
        updated = updater(mapping)
        if migrated or updated:
            save_pending_lease_recoveries(repo_root, mapping)
        if legacy_path is not None and legacy_path.is_file():
            try:
                legacy_path.unlink()
            except OSError:
                pass


def _carry_reservation_identity(
    mapping: dict[int, dict[str, Any]],
    issue_number: int,
    reservation_identity: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if reservation_identity is not None:
        return reservation_identity
    existing = mapping.get(issue_number)
    if isinstance(existing, dict) and isinstance(
        existing.get("reservation_identity"), dict
    ):
        return cast(dict[str, Any], existing["reservation_identity"])
    return None


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def record_pending_lease_recovery(
    repo_root: Path,
    entry: RemoteLeaseEntry,
    *,
    reservation_identity: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if entry.record is None:
        return None
    record = entry.record
    written: dict[str, Any] | None = None

    def _apply(mapping: dict[int, dict[str, Any]]) -> bool:
        nonlocal written
        identity = _carry_reservation_identity(
            mapping, record.issue_number, reservation_identity
        )
        payload: dict[str, Any] = {
            "phase": "labels",
            "ref": entry.ref,
            "commit_sha": entry.commit_sha,
            "record": record.to_json_dict(),
        }
        if identity is not None:
            payload["reservation_identity"] = identity
        mapping[record.issue_number] = payload
        written = payload
        return True

    _update_pending_lease_recoveries(repo_root, _apply)
    return written


def record_pending_comment_retry(
    repo_root: Path,
    entry: RemoteLeaseEntry,
    *,
    requeue_action: str,
    comment_body: str,
    reservation_identity: dict[str, Any] | None = None,
) -> None:
    if entry.record is None:
        return
    record = entry.record

    def _apply(mapping: dict[int, dict[str, Any]]) -> bool:
        identity = _carry_reservation_identity(
            mapping, record.issue_number, reservation_identity
        )
        payload: dict[str, Any] = {
            "phase": "comment",
            "requeue_action": requeue_action,
            "comment_body": comment_body,
            "ref": entry.ref,
            "commit_sha": entry.commit_sha,
            "record": record.to_json_dict(),
        }
        if identity is not None:
            payload["reservation_identity"] = identity
        mapping[record.issue_number] = payload
        return True

    _update_pending_lease_recoveries(repo_root, _apply)


def record_pending_global_release(
    repo_root: Path,
    entry: RemoteLeaseEntry,
    *,
    reservation_identity: dict[str, Any] | None = None,
    reason: str = "task_completed",
    recorded_at: str | None = None,
    expected_entry: dict[str, Any] | None = None,
) -> None:
    if entry.record is None:
        return
    record = entry.record

    def _apply(mapping: dict[int, dict[str, Any]]) -> bool:
        if expected_entry is not None and json.dumps(
            mapping.get(record.issue_number), sort_keys=True
        ) != json.dumps(expected_entry, sort_keys=True):
            # A newer obligation was recorded after the caller's snapshot;
            # keep it instead of overwriting with the stale identity.
            return False
        existing = mapping.get(record.issue_number)
        identity = _carry_reservation_identity(
            mapping, record.issue_number, reservation_identity
        )
        effective_recorded_at = recorded_at
        if effective_recorded_at is None and isinstance(existing, dict):
            prev_ts = existing.get("recorded_at")
            if isinstance(prev_ts, str) and prev_ts:
                effective_recorded_at = prev_ts
        payload: dict[str, Any] = {
            "phase": "global_release",
            "reason": reason,
            "ref": entry.ref,
            "commit_sha": entry.commit_sha,
            "record": record.to_json_dict(),
        }
        if identity is not None:
            payload["reservation_identity"] = identity
        if effective_recorded_at is not None:
            payload["recorded_at"] = effective_recorded_at
        mapping[record.issue_number] = payload
        return True

    _update_pending_lease_recoveries(repo_root, _apply)


def record_pending_global_release_obligation(
    repo_root: Path,
    *,
    issue_number: int,
    claim_id: str,
    reservation_identity: dict[str, Any] | None = None,
    reason: str = "task_completed",
    recorded_at: str | None = None,
) -> None:
    """Persist a pending global reservation release obligation without a lease entry."""
    owner_id = (
        str(reservation_identity.get("owner_id") or "unknown")
        if isinstance(reservation_identity, dict)
        else "unknown"
    )
    synthetic = RemoteLeaseRecord(
        schema_version=LEASE_SCHEMA_VERSION,
        issue_number=issue_number,
        parent_issue_number=issue_number,
        owner_kind="interactive",
        claim_id=claim_id,
        worker_id=owner_id,
        footprint=(),
        shared_contract=None,
        acquired_at="1970-01-01T00:00:00Z",
        expires_at="1970-01-01T00:00:01Z",
    )
    entry = RemoteLeaseEntry(
        ref=f"refs/orchestune/leases/{issue_number}",
        commit_sha="",
        record=synthetic,
    )
    record_pending_global_release(
        repo_root,
        entry,
        reservation_identity=reservation_identity,
        reason=reason,
        recorded_at=(
            recorded_at
            if recorded_at is not None
            else (_utc_now_iso() if reservation_identity is None else None)
        ),
    )


def clear_pending_lease_recovery(
    repo_root: Path,
    issue_number: int,
    *,
    expected_entry: dict[str, Any] | None = None,
) -> None:
    def _apply(mapping: dict[int, dict[str, Any]]) -> bool:
        if issue_number not in mapping:
            return False
        if expected_entry is not None and json.dumps(
            mapping[issue_number], sort_keys=True
        ) != json.dumps(expected_entry, sort_keys=True):
            return False
        mapping.pop(issue_number, None)
        return True

    _update_pending_lease_recoveries(repo_root, _apply)


def has_pending_lease_recoveries(repo_root: Path) -> bool:
    """Return True if any pending lease recovery records await reconciliation."""
    return bool(load_pending_lease_recoveries(repo_root))
