"""L2 Dispatcher remote exclusive lock service using Git custom refs and CAS."""

from __future__ import annotations

import os
import socket
import subprocess
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path

from orchestune.claim.workspace import resolve_checkout_roots
from orchestune.dispatch.remote_lock_contracts import (
    _UNSET,
    DEFAULT_DISPATCH_LOCK_TTL_SECONDS,
    DISPATCH_LOCK_BLOB_FILENAME,
    DISPATCH_LOCK_SCHEMA_VERSION,
    VALID_DISPATCH_LOCK_SCOPES,
    DispatchLockRecord,
    DispatchLockResult,
    DispatchLockStatus,
    ExecutionIdentity,
    UnsetType,
    format_utc_iso8601,
    lock_ref_for_parent,
    lock_ref_for_queue,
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


def _read_trimmed_text_file(path: Path) -> str | None:
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


def read_process_start_id(pid: int) -> str | None:
    """Return kernel process start time token from `/proc/<pid>/stat`, or None."""
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    close_paren = stat_text.rfind(")")
    if close_paren == -1:
        return None
    fields = stat_text[close_paren + 2 :].split()
    # Field 22 in /proc/<pid>/stat is index 19 after comm (field 2) + ')'.
    if len(fields) <= 19:
        return None
    token = fields[19].strip()
    return token or None


def collect_execution_identity() -> ExecutionIdentity | None:
    """Collect OS-backed node/boot/namespace/process identity; never uses hostname."""
    node_id = _read_trimmed_text_file(
        Path("/etc/machine-id")
    ) or _read_trimmed_text_file(Path("/var/lib/dbus/machine-id"))
    boot_id = _read_trimmed_text_file(Path("/proc/sys/kernel/random/boot_id"))
    try:
        pid_namespace = os.readlink("/proc/self/ns/pid").strip() or None
    except OSError:
        pid_namespace = None
    pid = os.getpid()
    process_start_id = read_process_start_id(pid)
    if not any((node_id, boot_id, pid_namespace, process_start_id)):
        return None
    return ExecutionIdentity(
        node_id=node_id,
        boot_id=boot_id,
        pid_namespace=pid_namespace,
        pid=pid,
        process_start_id=process_start_id,
    )


def _check_pid_liveness(
    holder: ExecutionIdentity,
    *,
    is_pid_alive: Callable[[int], bool] | None,
    read_start_id: Callable[[int], str | None] | None,
) -> tuple[bool, str]:
    pid = holder.pid
    if pid is None:
        return (False, "missing_pid")
    if is_pid_alive is not None:
        if not is_pid_alive(pid):
            return (True, "pid_gone")
    else:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return (True, "pid_gone")
        except PermissionError:
            return (False, "permission_denied")
        except OSError:
            return (False, "probe_failed")
    if holder.process_start_id is not None:
        reader = read_start_id if read_start_id is not None else read_process_start_id
        current_start = reader(pid)
        if current_start is None:
            return (False, "start_id_unreadable")
        if current_start != holder.process_start_id:
            return (True, "pid_reused")
    return (False, "holder_alive")


def evaluate_holder_liveness(
    existing: DispatchLockRecord,
    local: ExecutionIdentity | None,
    *,
    is_pid_alive: Callable[[int], bool] | None = None,
    read_start_id: Callable[[int], str | None] | None = None,
) -> tuple[bool, str]:
    """Return `(can_take_over, reason)` using fail-closed OS identity checks."""
    holder = existing.execution_identity
    if holder is None or local is None:
        return (False, "missing_execution_identity")
    if not holder.node_id or not local.node_id:
        return (False, "missing_node_id")
    if holder.node_id != local.node_id:
        return (False, "different_node")
    if not holder.boot_id or not local.boot_id:
        return (False, "missing_boot_id")
    if holder.boot_id != local.boot_id:
        return (True, "node_rebooted")
    if not holder.pid_namespace or not local.pid_namespace:
        return (False, "missing_pid_namespace")
    if holder.pid_namespace != local.pid_namespace:
        return (False, "different_pid_namespace")
    return _check_pid_liveness(
        holder, is_pid_alive=is_pid_alive, read_start_id=read_start_id
    )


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


def _validate_lock_scope_and_parent(
    current_sha: str,
    record: DispatchLockRecord,
    *,
    expected_scope: str | None,
    expected_parent_issue_number: int | None | UnsetType,
) -> tuple[str, None, DispatchLockStatus, str] | None:
    if expected_scope is not None and record.scope != expected_scope:
        return (
            current_sha,
            None,
            DispatchLockStatus.CORRUPT,
            f"dispatch lock scope mismatch: expected {expected_scope!r}, got {record.scope!r}",
        )
    if (
        not isinstance(expected_parent_issue_number, UnsetType)
        and record.parent_issue_number != expected_parent_issue_number
    ):
        return (
            current_sha,
            None,
            DispatchLockStatus.CORRUPT,
            f"dispatch lock parent mismatch: expected {expected_parent_issue_number!r}, got {record.parent_issue_number!r}",
        )
    return None


def _parse_and_validate_lock(
    current_sha: str,
    text: str,
    *,
    expected_scope: str | None,
    expected_parent_issue_number: int | None | UnsetType,
) -> tuple[
    str | None, DispatchLockRecord | None, DispatchLockStatus | None, str | None
]:
    try:
        record = DispatchLockRecord.from_json_text(text)
    except ValueError as exc:
        return (current_sha, None, DispatchLockStatus.CORRUPT, str(exc))
    mismatch = _validate_lock_scope_and_parent(
        current_sha,
        record,
        expected_scope=expected_scope,
        expected_parent_issue_number=expected_parent_issue_number,
    )
    return mismatch if mismatch is not None else (current_sha, record, None, None)


def _read_remote_lock(
    repository_root: str | Path,
    ref: str,
    *,
    remote: str,
    expected_scope: str | None = None,
    expected_parent_issue_number: int | None | UnsetType = _UNSET,
) -> tuple[
    str | None, DispatchLockRecord | None, DispatchLockStatus | None, str | None
]:
    """Read `(commit_sha, record, error_status, detail)` for `ref`."""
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
        return _parse_and_validate_lock(
            current_sha,
            text,
            expected_scope=expected_scope,
            expected_parent_issue_number=expected_parent_issue_number,
        )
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


def _resolve_lock_ref(scope: str, parent_issue_number: int | None) -> str:
    if scope not in VALID_DISPATCH_LOCK_SCOPES:
        raise ValueError(
            f"scope must be one of {sorted(VALID_DISPATCH_LOCK_SCOPES)}, got {scope!r}"
        )
    if scope == "queue":
        return lock_ref_for_queue()
    if parent_issue_number is None:
        raise ValueError("parent_issue_number is required when scope='parent'")
    return lock_ref_for_parent(parent_issue_number)


def _lock_label(scope: str, parent_issue_number: int | None) -> str:
    if scope == "queue":
        return (
            "queue"
            if parent_issue_number is None
            else f"queue-parent-{parent_issue_number}"
        )
    return f"parent-issue-{parent_issue_number}"


def _build_candidate_record(
    *,
    parent_issue_number: int | None,
    scope: str,
    mode: str,
    ttl_seconds: int,
    holder_id: str | None,
    lock_id: str | None,
    current_now: datetime,
    execution_identity: ExecutionIdentity | None | UnsetType = _UNSET,
) -> DispatchLockRecord:
    now_iso = format_utc_iso8601(current_now)
    expires_iso = format_utc_iso8601(current_now + timedelta(seconds=ttl_seconds))
    resolved_identity = (
        collect_execution_identity()
        if isinstance(execution_identity, UnsetType)
        else execution_identity
    )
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
        scope=scope,
        execution_identity=resolved_identity,
    )


def _acquire_dispatch_lock_core(
    repository_root: str | Path,
    *,
    ref: str,
    candidate: DispatchLockRecord,
    expected_parent: int | None | UnsetType,
    current_now: datetime,
    remote: str,
    is_pid_alive: Callable[[int], bool] | None = None,
    read_start_id: Callable[[int], str | None] | None = None,
) -> DispatchLockResult:
    current_sha, existing, read_error, error_detail = _read_remote_lock(
        repository_root,
        ref,
        remote=remote,
        expected_scope=candidate.scope,
        expected_parent_issue_number=expected_parent,
    )
    if read_error is not None:
        return DispatchLockResult(
            status=read_error, ref=ref, commit_sha=current_sha, detail=error_detail
        )
    if existing is not None and not existing.is_expired(now=current_now):
        can_take_over, _reason = evaluate_holder_liveness(
            existing,
            candidate.execution_identity,
            is_pid_alive=is_pid_alive,
            read_start_id=read_start_id,
        )
        if not can_take_over:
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


def acquire_dispatch_lock(
    repository_root: str | Path,
    *,
    parent_issue_number: int | None = None,
    scope: str = "parent",
    mode: str,
    ttl_seconds: int = DEFAULT_DISPATCH_LOCK_TTL_SECONDS,
    holder_id: str | None = None,
    lock_id: str | None = None,
    now: datetime | None = None,
    remote: str = "origin",
) -> DispatchLockResult:
    """Atomically acquire or take over an expired or proven-dead Dispatcher remote lock."""
    current_now = require_aware_utc(now)
    ref = _resolve_lock_ref(scope, parent_issue_number)
    candidate = _build_candidate_record(
        parent_issue_number=parent_issue_number,
        scope=scope,
        mode=mode,
        ttl_seconds=ttl_seconds,
        holder_id=holder_id,
        lock_id=lock_id,
        current_now=current_now,
    )
    expected_parent: int | None | UnsetType = (
        parent_issue_number if scope == "parent" else _UNSET
    )
    return _acquire_dispatch_lock_core(
        repository_root,
        ref=ref,
        candidate=candidate,
        expected_parent=expected_parent,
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
        message=f"acquire dispatch-lock {_lock_label(candidate.scope, candidate.parent_issue_number)} {candidate.lock_id}",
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
    parent_issue_number: int | None | UnsetType = _UNSET,
) -> DispatchLockResult:
    """Renew an existing Dispatcher remote lock only if `lock_id` and `held_sha` match."""
    ref = _resolve_lock_ref(held_record.scope, held_record.parent_issue_number)
    updated = held_record.with_renewal(now=now, parent_issue_number=parent_issue_number)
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
        message=f"renew dispatch-lock {_lock_label(updated.scope, updated.parent_issue_number)} {held_record.lock_id}",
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
    parent_issue_number: int | None = None,
    lock_id: str,
    held_sha: str,
    scope: str = "parent",
    remote: str = "origin",
) -> DispatchLockResult:
    """Release a Dispatcher remote lock only if `lock_id` and `held_sha` match."""
    ref = _resolve_lock_ref(scope, parent_issue_number)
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


def inspect_active_queue_lock(
    repository_root: str | Path,
    *,
    now: datetime | None = None,
    remote: str = "origin",
) -> DispatchLockResult:
    """Inspect `refs/orchestune/dispatch-locks/queue` without mutating it."""
    current_now = require_aware_utc(now)
    ref = lock_ref_for_queue()
    current_sha, existing, read_error, error_detail = _read_remote_lock(
        repository_root, ref, remote=remote, expected_scope="queue"
    )
    if read_error is not None:
        return DispatchLockResult(
            status=read_error, ref=ref, commit_sha=current_sha, detail=error_detail
        )
    if existing is None or existing.is_expired(now=current_now):
        return DispatchLockResult(
            status=DispatchLockStatus.ALREADY_ABSENT,
            ref=ref,
            commit_sha=current_sha,
            record=existing,
        )
    return DispatchLockResult(
        status=DispatchLockStatus.CONFLICT,
        ref=ref,
        commit_sha=current_sha,
        record=existing,
        detail=f"dispatch queue lock held by {existing.holder_id} until {existing.expires_at}",
        remaining_seconds=existing.remaining_seconds(now=current_now),
    )


class DispatchLockError(RuntimeError):
    """Fail-closed error raised when a Dispatcher remote lock cannot be held."""

    def __init__(self, status: DispatchLockStatus, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def format_lock_error_detail(result: DispatchLockResult) -> str:
    """Format a diagnostic message for a failed or contended lock operation."""
    if result.status == DispatchLockStatus.CONFLICT and result.record is not None:
        rec = result.record
        remaining = (
            result.remaining_seconds
            if result.remaining_seconds is not None
            else rec.remaining_seconds()
        )
        return (
            f"Dispatch remote lock held by {rec.holder_id} "
            f"(remaining={remaining}s, expires_at={rec.expires_at}, ref={result.ref})"
        )
    detail = result.detail or result.status.value
    return f"Dispatch remote lock {result.status.value} ({result.ref}): {detail}"


def _default_utc_now() -> datetime:
    return datetime.now(UTC)


class DispatchLockSession:
    """Stateful remote lock lifecycle helper for single-run and loop dispatchers."""

    def __init__(
        self,
        *,
        repository_root: Path | None,
        parent_issue_number: int | None = None,
        mode: str,
        policy: str,
        scope: str = "parent",
        ttl_seconds: int = DEFAULT_DISPATCH_LOCK_TTL_SECONDS,
        remote: str = "origin",
        now_fn: Callable[[], datetime] = _default_utc_now,
    ) -> None:
        _resolve_lock_ref(scope, parent_issue_number)
        self.repository_root = repository_root
        self.parent_issue_number = parent_issue_number
        self.mode = mode
        self.policy = policy
        self.scope = scope
        self.ttl_seconds = ttl_seconds
        self.remote = remote
        self.now_fn = now_fn
        self.held_record: DispatchLockRecord | None = None
        self.held_sha: str | None = None
        self.heartbeat_error: DispatchLockError | None = None
        self._op_lock = threading.Lock()
        self._heartbeat_active = False

    def use_remote_lock(self) -> bool:
        """Return True if remote locking should be used, or raise on required failure."""
        if self.policy == "off":
            return False
        has_remote = self.repository_root is not None and has_git_remote(
            self.repository_root, remote=self.remote
        )
        if self.policy == "required":
            if not has_remote:
                raise DispatchLockError(
                    DispatchLockStatus.FAILED,
                    f"dispatch_remote_lock='required' requires git remote '{self.remote}'",
                )
            return True
        return has_remote

    def _ensure_no_conflicting_queue_lock(self, now: datetime) -> None:
        assert self.repository_root is not None
        queue_status = inspect_active_queue_lock(
            self.repository_root, now=now, remote=self.remote
        )
        if queue_status.status != DispatchLockStatus.ALREADY_ABSENT:
            raise DispatchLockError(
                queue_status.status, format_lock_error_detail(queue_status)
            )

    def acquire(self, *, check_queue_lock: bool = True) -> bool:
        """Acquire the remote lock when enabled; return False on local fallback."""
        if not self.use_remote_lock():
            return False
        assert self.repository_root is not None
        with self._op_lock:
            self.heartbeat_error = None
            now = self.now_fn()
            if self.scope == "parent" and check_queue_lock:
                self._ensure_no_conflicting_queue_lock(now)
            result = acquire_dispatch_lock(
                self.repository_root,
                parent_issue_number=self.parent_issue_number,
                scope=self.scope,
                mode=self.mode,
                ttl_seconds=self.ttl_seconds,
                now=now,
                remote=self.remote,
            )
            if (
                result.status == DispatchLockStatus.ACQUIRED
                and result.record is not None
                and result.commit_sha is not None
            ):
                if self.scope == "parent" and check_queue_lock:
                    try:
                        self._ensure_no_conflicting_queue_lock(self.now_fn())
                    except DispatchLockError:
                        self._rollback_acquired_lock(
                            result.record.lock_id, result.commit_sha
                        )
                        raise
                self.held_record = result.record
                self.held_sha = result.commit_sha
                return True
            raise DispatchLockError(result.status, format_lock_error_detail(result))

    def _rollback_acquired_lock(self, lock_id: str, commit_sha: str) -> None:
        assert self.repository_root is not None
        try:
            release_dispatch_lock(
                self.repository_root,
                parent_issue_number=self.parent_issue_number,
                lock_id=lock_id,
                held_sha=commit_sha,
                scope=self.scope,
                remote=self.remote,
            )
        except Exception:  # noqa: BLE001 - rollback must not mask primary lock conflict
            pass

    def update_active_parent(self, parent_issue_number: int | None) -> None:
        """CAS-update the active parent issue recorded in a held queue lock."""
        if self.scope != "queue":
            raise ValueError("update_active_parent is only valid for scope='queue'")
        with self._op_lock:
            self.parent_issue_number = parent_issue_number
            if self.held_record is None or self.held_sha is None:
                return
            assert self.repository_root is not None
            result = renew_dispatch_lock(
                self.repository_root,
                held_record=self.held_record,
                held_sha=self.held_sha,
                now=self.now_fn(),
                remote=self.remote,
                parent_issue_number=parent_issue_number,
            )
            if (
                result.status == DispatchLockStatus.RENEWED
                and result.record is not None
                and result.commit_sha is not None
            ):
                self.held_record = result.record
                self.held_sha = result.commit_sha
                return
            raise DispatchLockError(result.status, format_lock_error_detail(result))

    def renew_if_needed(self) -> None:
        """Renew the held lock when remaining TTL drops below half of `ttl_seconds`."""
        with self._op_lock:
            if self.heartbeat_error is not None:
                raise self.heartbeat_error
            if self.held_record is None or self.held_sha is None:
                return
            now = self.now_fn()
            if not self.held_record.needs_renewal(now=now):
                return
            assert self.repository_root is not None
            result = renew_dispatch_lock(
                self.repository_root,
                held_record=self.held_record,
                held_sha=self.held_sha,
                now=now,
                remote=self.remote,
            )
            if (
                result.status == DispatchLockStatus.RENEWED
                and result.record is not None
                and result.commit_sha is not None
            ):
                self.held_record = result.record
                self.held_sha = result.commit_sha
                return
            raise DispatchLockError(result.status, format_lock_error_detail(result))

    @contextmanager
    def heartbeat(self, *, interval_seconds: float | None = None) -> Iterator[None]:
        """Periodically renew the held lock in a background thread during long phases."""
        if self.held_record is None or self._heartbeat_active:
            yield
            return
        poll = (
            interval_seconds
            if interval_seconds is not None
            else min(30.0, max(1.0, self.ttl_seconds / 4.0))
        )
        stop = threading.Event()
        self._heartbeat_active = True

        def _worker() -> None:
            while not stop.wait(poll):
                try:
                    self.renew_if_needed()
                except DispatchLockError as exc:
                    self.heartbeat_error = exc
                    stop.set()
                    return

        thread = threading.Thread(
            target=_worker, name="orchestune-lock-heartbeat", daemon=True
        )
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=5.0)
            self._heartbeat_active = False
        if self.heartbeat_error is not None:
            raise self.heartbeat_error

    def release(self, warn_fn: Callable[[str], None] | None = None) -> None:
        """Release the held lock best-effort without raising."""
        with self._op_lock:
            if (
                self.held_record is None
                or self.held_sha is None
                or self.repository_root is None
            ):
                self.held_record = None
                self.held_sha = None
                return
            try:
                result = release_dispatch_lock(
                    self.repository_root,
                    parent_issue_number=self.parent_issue_number,
                    lock_id=self.held_record.lock_id,
                    held_sha=self.held_sha,
                    scope=self.scope,
                    remote=self.remote,
                )
                if result.status not in (
                    DispatchLockStatus.RELEASED,
                    DispatchLockStatus.ALREADY_ABSENT,
                ):
                    if warn_fn is not None:
                        warn_fn(f"Warning: {format_lock_error_detail(result)}")
            except Exception as exc:  # noqa: BLE001 - release must not mask primary exit code
                if warn_fn is not None:
                    warn_fn(f"Warning: failed to release dispatch remote lock: {exc}")
            finally:
                self.held_record = None
                self.held_sha = None


_ACTIVE_LOCK_SESSION: ContextVar[DispatchLockSession | None] = ContextVar(
    "orchestune_active_dispatch_lock_session", default=None
)


def current_lock_session() -> DispatchLockSession | None:
    """Return the active `DispatchLockSession` bound by `run_dispatch_loop`, if any."""
    return _ACTIVE_LOCK_SESSION.get()


@contextmanager
def active_lock_session(session: DispatchLockSession | None) -> Iterator[None]:
    """Bind `session` as the active lock session for the current loop cycle."""
    token = _ACTIVE_LOCK_SESSION.set(session)
    try:
        yield
    finally:
        _ACTIVE_LOCK_SESSION.reset(token)


_ACTIVE_LOCK_REPO_ROOT: ContextVar[Path | None] = ContextVar(
    "orchestune_active_dispatch_lock_repo_root", default=None
)


def current_lock_repo_root() -> Path | None:
    """Return the dispatch checkout root bound by `dispatcher._main_with_sink`, if any."""
    return _ACTIVE_LOCK_REPO_ROOT.get()


@contextmanager
def active_lock_repo_root(repo_root: Path | None) -> Iterator[None]:
    """Bind `repo_root` as the dispatch checkout root for `run_dispatch_loop`."""
    token = _ACTIVE_LOCK_REPO_ROOT.set(repo_root)
    try:
        yield
    finally:
        _ACTIVE_LOCK_REPO_ROOT.reset(token)


def resolve_lock_repo_root(target: Path) -> Path | None:
    """Return the Git checkout root for `target` when `.git` exists at or above it."""
    try:
        resolved = target.resolve()
        for candidate in (resolved, *resolved.parents):
            if (candidate / ".git").exists():
                _, checkout = resolve_checkout_roots(candidate)
                return checkout
        return None
    except (ValueError, TypeError, OSError):
        return None
