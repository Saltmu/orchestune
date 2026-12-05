"""L2 Dispatcher remote exclusive lock service using Git custom refs and CAS."""

from __future__ import annotations

import os
import socket
import subprocess
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from orchestune.dispatch.remote_lock_contracts import (
    DEFAULT_DISPATCH_LOCK_TTL_SECONDS,
    DISPATCH_LOCK_BLOB_FILENAME,
    DISPATCH_LOCK_SCHEMA_VERSION,
    DispatchLockRecord,
    DispatchLockResult,
    DispatchLockStatus,
    format_utc_iso8601,
    lock_ref_for_parent,
    require_aware_utc,
)
from orchestune.infra.git_cli import (
    RemoteRefReadError,
    create_orphan_blob_commit,
    fetch_remote_ref_blob,
    list_remote_refs,
    push_remote_ref_cas,
    run_git,
)

_GIT_IO_ERRORS = (RemoteRefReadError, subprocess.CalledProcessError, OSError)


def _sanitize_token(raw: str) -> str:
    return "-".join(raw.strip().split())


def default_holder_id() -> str:
    """Return a non-secret holder identifier from runtime environment or host."""
    cloud_run = _sanitize_token(os.environ.get("CLOUD_RUN_EXECUTION", ""))
    if cloud_run:
        return cloud_run

    gha_run_id = _sanitize_token(os.environ.get("GITHUB_RUN_ID", ""))
    if gha_run_id:
        gha_attempt = _sanitize_token(os.environ.get("GITHUB_RUN_ATTEMPT", ""))
        if gha_attempt:
            return f"gha-{gha_run_id}-{gha_attempt}"
        return f"gha-{gha_run_id}"

    hostname = _sanitize_token(socket.gethostname()) or "unknown-host"
    return f"{hostname}-{os.getpid()}"


def has_git_remote(repository_root: str | Path, *, remote: str = "origin") -> bool:
    """Return True if `remote` is configured in `repository_root`."""
    try:
        result = run_git(
            ["remote", "get-url", remote], cwd=repository_root, check=False
        )
    except OSError:
        return False
    return result.returncode == 0


def _map_push_failure(status: str) -> DispatchLockStatus:
    mapping = {
        "conflict": DispatchLockStatus.CONFLICT,
        "already_absent": DispatchLockStatus.ALREADY_ABSENT,
        "denied": DispatchLockStatus.DENIED,
    }
    return mapping.get(status, DispatchLockStatus.FAILED)


_MAX_READ_ATTEMPTS = 3


def _read_remote_lock(
    repository_root: str | Path,
    ref: str,
    *,
    remote: str,
) -> tuple[
    str | None, DispatchLockRecord | None, DispatchLockStatus | None, str | None
]:
    """Read `(commit_sha, record, error_status, detail)` for `ref`.

    Retries bounded times when the remote tip moves between `list_remote_refs`
    and `fetch_remote_ref_blob` (parentless lock commits are not fetched once
    superseded by a concurrent takeover).
    """
    try:
        current_sha = list_remote_refs(repository_root, ref, remote=remote).get(ref)
    except _GIT_IO_ERRORS as exc:
        return (None, None, DispatchLockStatus.FAILED, str(exc))

    for attempt in range(_MAX_READ_ATTEMPTS):
        if current_sha is None:
            return (None, None, None, None)
        try:
            text = fetch_remote_ref_blob(
                repository_root,
                ref,
                current_sha,
                DISPATCH_LOCK_BLOB_FILENAME,
                remote=remote,
            )
        except _GIT_IO_ERRORS as exc:
            if attempt + 1 >= _MAX_READ_ATTEMPTS:
                return (current_sha, None, DispatchLockStatus.FAILED, str(exc))
            try:
                next_sha = list_remote_refs(repository_root, ref, remote=remote).get(
                    ref
                )
            except _GIT_IO_ERRORS as relist_exc:
                return (current_sha, None, DispatchLockStatus.FAILED, str(relist_exc))
            if next_sha == current_sha:
                return (current_sha, None, DispatchLockStatus.FAILED, str(exc))
            current_sha = next_sha
            continue
        try:
            record = DispatchLockRecord.from_json_text(text)
        except ValueError as exc:
            return (current_sha, None, DispatchLockStatus.CORRUPT, str(exc))
        return (current_sha, record, None, None)

    return (None, None, None, None)


def _conflict_result_from_remote(
    repository_root: str | Path,
    ref: str,
    *,
    now: datetime,
    remote: str,
    fallback_detail: str,
) -> DispatchLockResult:
    """Best-effort re-read of the current holder after a CAS push conflict."""
    current_sha, record, _, _ = _read_remote_lock(repository_root, ref, remote=remote)
    if record is not None:
        return DispatchLockResult(
            status=DispatchLockStatus.CONFLICT,
            ref=ref,
            commit_sha=current_sha,
            record=record,
            detail=fallback_detail or f"dispatch lock held by {record.holder_id}",
            remaining_seconds=record.remaining_seconds(now=now),
        )
    return DispatchLockResult(
        status=DispatchLockStatus.CONFLICT,
        ref=ref,
        commit_sha=current_sha,
        detail=fallback_detail,
    )


def _push_lock_record(
    repository_root: str | Path,
    *,
    ref: str,
    record: DispatchLockRecord,
    expected_sha: str | None,
    message: str,
    remote: str,
) -> tuple[str, str | None, str]:
    """Create an orphan commit for `record` and CAS-push it; return `(status, sha, detail)`."""
    try:
        commit_sha = create_orphan_blob_commit(
            repository_root,
            filename=DISPATCH_LOCK_BLOB_FILENAME,
            content=record.to_canonical_json(),
            message=message,
        )
    except (subprocess.CalledProcessError, OSError, RuntimeError) as exc:
        return ("failed", None, str(exc))

    push_status, detail = push_remote_ref_cas(
        repository_root,
        ref=ref,
        commit_sha=commit_sha,
        expected_sha=expected_sha,
        remote=remote,
    )
    return (push_status, commit_sha, detail)


def _build_candidate_record(
    *,
    parent_issue_number: int,
    mode: str,
    ttl_seconds: int,
    holder_id: str | None,
    lock_id: str | None,
    current_now: datetime,
) -> DispatchLockRecord:
    now_iso = format_utc_iso8601(current_now)
    expires_iso = format_utc_iso8601(current_now + timedelta(seconds=ttl_seconds))
    return DispatchLockRecord(
        schema_version=DISPATCH_LOCK_SCHEMA_VERSION,
        lock_id=lock_id if lock_id is not None else str(uuid.uuid4()),
        parent_issue_number=parent_issue_number,
        holder_id=holder_id if holder_id is not None else default_holder_id(),
        mode=mode,
        acquired_at=now_iso,
        renewed_at=now_iso,
        expires_at=expires_iso,
        ttl_seconds=ttl_seconds,
    )


def acquire_dispatch_lock(
    repository_root: str | Path,
    *,
    parent_issue_number: int,
    mode: str,
    ttl_seconds: int = DEFAULT_DISPATCH_LOCK_TTL_SECONDS,
    holder_id: str | None = None,
    lock_id: str | None = None,
    now: datetime | None = None,
    remote: str = "origin",
) -> DispatchLockResult:
    """Atomically acquire or take over an expired Dispatcher remote lock."""
    current_now = require_aware_utc(now)
    ref = lock_ref_for_parent(parent_issue_number)
    candidate = _build_candidate_record(
        parent_issue_number=parent_issue_number,
        mode=mode,
        ttl_seconds=ttl_seconds,
        holder_id=holder_id,
        lock_id=lock_id,
        current_now=current_now,
    )

    current_sha, existing, read_error, error_detail = _read_remote_lock(
        repository_root, ref, remote=remote
    )
    if read_error is not None:
        return DispatchLockResult(
            status=read_error, ref=ref, commit_sha=current_sha, detail=error_detail
        )
    if existing is not None and not existing.is_expired(now=current_now):
        return DispatchLockResult(
            status=DispatchLockStatus.CONFLICT,
            ref=ref,
            commit_sha=current_sha,
            record=existing,
            detail=f"dispatch lock held by {existing.holder_id} until {existing.expires_at}",
            remaining_seconds=existing.remaining_seconds(now=current_now),
        )

    return _push_acquire_candidate(
        repository_root,
        ref=ref,
        candidate=candidate,
        expected_sha=current_sha,
        current_now=current_now,
        remote=remote,
    )


def _push_acquire_candidate(
    repository_root: str | Path,
    *,
    ref: str,
    candidate: DispatchLockRecord,
    expected_sha: str | None,
    current_now: datetime,
    remote: str,
) -> DispatchLockResult:
    push_status, commit_sha, detail = _push_lock_record(
        repository_root,
        ref=ref,
        record=candidate,
        expected_sha=expected_sha,
        message=f"acquire dispatch-lock parent-issue-{candidate.parent_issue_number} {candidate.lock_id}",
        remote=remote,
    )
    if push_status == "ok":
        return DispatchLockResult(
            status=DispatchLockStatus.ACQUIRED,
            ref=ref,
            commit_sha=commit_sha,
            record=candidate,
        )
    if push_status == "conflict":
        return _conflict_result_from_remote(
            repository_root, ref, now=current_now, remote=remote, fallback_detail=detail
        )
    return DispatchLockResult(
        status=_map_push_failure(push_status), ref=ref, detail=detail
    )


def _verify_held_lock(
    repository_root: str | Path,
    ref: str,
    *,
    lock_id: str,
    held_sha: str,
    remote: str,
) -> tuple[str | None, DispatchLockRecord | None, DispatchLockResult | None]:
    """Verify remote ref exists, matches `lock_id`, and matches `held_sha`."""
    current_sha, current_record, read_error, error_detail = _read_remote_lock(
        repository_root, ref, remote=remote
    )
    if read_error is not None:
        return (
            current_sha,
            None,
            DispatchLockResult(
                status=read_error, ref=ref, commit_sha=current_sha, detail=error_detail
            ),
        )
    if current_sha is None:
        return (
            None,
            None,
            DispatchLockResult(status=DispatchLockStatus.ALREADY_ABSENT, ref=ref),
        )
    if current_record is None or current_record.lock_id != lock_id:
        return (
            current_sha,
            current_record,
            DispatchLockResult(
                status=DispatchLockStatus.OWNER_MISMATCH,
                ref=ref,
                commit_sha=current_sha,
                record=current_record,
                detail="dispatch lock is held by a different lock_id",
            ),
        )
    if current_sha != held_sha.lower():
        return (
            current_sha,
            current_record,
            DispatchLockResult(
                status=DispatchLockStatus.CONFLICT,
                ref=ref,
                commit_sha=current_sha,
                record=current_record,
                detail="dispatch lock tip SHA does not match held_sha",
            ),
        )
    return (current_sha, current_record, None)


def renew_dispatch_lock(
    repository_root: str | Path,
    *,
    held_record: DispatchLockRecord,
    held_sha: str,
    now: datetime | None = None,
    remote: str = "origin",
) -> DispatchLockResult:
    """Renew an existing Dispatcher remote lock only if `lock_id` and `held_sha` match."""
    ref = lock_ref_for_parent(held_record.parent_issue_number)
    updated = held_record.with_renewal(now=now)
    current_sha, current_record, error_result = _verify_held_lock(
        repository_root,
        ref,
        lock_id=held_record.lock_id,
        held_sha=held_sha,
        remote=remote,
    )
    if error_result is not None:
        return error_result

    push_status, new_sha, detail = _push_lock_record(
        repository_root,
        ref=ref,
        record=updated,
        expected_sha=held_sha,
        message=f"renew dispatch-lock parent-issue-{held_record.parent_issue_number} {held_record.lock_id}",
        remote=remote,
    )
    if push_status == "ok":
        return DispatchLockResult(
            status=DispatchLockStatus.RENEWED,
            ref=ref,
            commit_sha=new_sha,
            record=updated,
        )
    return DispatchLockResult(
        status=_map_push_failure(push_status),
        ref=ref,
        commit_sha=current_sha,
        record=current_record,
        detail=detail,
    )


def release_dispatch_lock(
    repository_root: str | Path,
    *,
    parent_issue_number: int,
    lock_id: str,
    held_sha: str,
    remote: str = "origin",
) -> DispatchLockResult:
    """Release a Dispatcher remote lock only if `lock_id` and `held_sha` match."""
    ref = lock_ref_for_parent(parent_issue_number)
    current_sha, current_record, error_result = _verify_held_lock(
        repository_root,
        ref,
        lock_id=lock_id,
        held_sha=held_sha,
        remote=remote,
    )
    if error_result is not None:
        return error_result

    push_status, detail = push_remote_ref_cas(
        repository_root,
        ref=ref,
        commit_sha=None,
        expected_sha=held_sha,
        remote=remote,
    )
    if push_status == "ok":
        return DispatchLockResult(
            status=DispatchLockStatus.RELEASED,
            ref=ref,
            commit_sha=current_sha,
            record=current_record,
        )
    if push_status == "already_absent":
        return DispatchLockResult(
            status=DispatchLockStatus.ALREADY_ABSENT,
            ref=ref,
            detail=detail,
        )
    return DispatchLockResult(
        status=_map_push_failure(push_status),
        ref=ref,
        commit_sha=current_sha,
        record=current_record,
        detail=detail,
    )
