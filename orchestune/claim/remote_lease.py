"""L2 remote lease service using Git custom refs and compare-and-swap pushes."""

from __future__ import annotations

import socket
import subprocess
from pathlib import Path

from orchestune.claim.lease_contracts import (
    LEASE_BLOB_FILENAME,
    LEASE_REF_PREFIX,
    LeaseOperationResult,
    LeaseOpStatus,
    RemoteLeaseEntry,
    RemoteLeaseRecord,
    lease_ref_for_issue,
    parse_issue_number_from_lease_ref,
)
from orchestune.infra.git_cli import (
    RemoteRefReadError,
    create_orphan_blob_commit,
    fetch_remote_ref_blob,
    fetch_remote_refs_batch,
    find_missing_local_commits,
    list_remote_refs,
    push_remote_ref_cas,
    read_commit_blob,
)


def default_worker_id() -> str:
    """Return a non-empty, non-secret worker identifier from the host name."""
    hostname = socket.gethostname().strip()
    if not hostname:
        return "unknown-worker"
    sanitized = "-".join(hostname.split())
    return sanitized or "unknown-worker"


def _map_push_failure(status: str) -> LeaseOpStatus:
    mapping = {
        "conflict": LeaseOpStatus.CONFLICT,
        "already_absent": LeaseOpStatus.ALREADY_ABSENT,
        "denied": LeaseOpStatus.DENIED,
    }
    return mapping.get(status, LeaseOpStatus.FAILED)


def _read_current_lease(
    repository_root: str | Path,
    ref: str,
    *,
    remote: str,
) -> tuple[str | None, RemoteLeaseRecord | None, str | None]:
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
            LEASE_BLOB_FILENAME,
            remote=remote,
        )
        record = RemoteLeaseRecord.from_json_text(text)
    except (
        RemoteRefReadError,
        subprocess.CalledProcessError,
        OSError,
        ValueError,
    ) as exc:
        return (current_sha, None, str(exc))
    return (current_sha, record, None)


def acquire_remote_lease(
    repository_root: str | Path,
    record: RemoteLeaseRecord,
    *,
    remote: str = "origin",
) -> LeaseOperationResult:
    """Atomically acquire a remote lease for `record.issue_number`."""
    ref = lease_ref_for_issue(record.issue_number)
    commit_sha = create_orphan_blob_commit(
        repository_root,
        filename=LEASE_BLOB_FILENAME,
        content=record.to_canonical_json(),
        message=f"acquire lease issue-{record.issue_number} {record.claim_id}",
    )
    push_status, detail = push_remote_ref_cas(
        repository_root,
        ref=ref,
        commit_sha=commit_sha,
        expected_sha=None,
        remote=remote,
    )
    if push_status == "ok":
        return LeaseOperationResult(
            status=LeaseOpStatus.ACQUIRED,
            ref=ref,
            commit_sha=commit_sha,
            record=record,
        )
    return LeaseOperationResult(
        status=_map_push_failure(push_status),
        ref=ref,
        detail=detail,
    )


def _load_owned_lease(
    repository_root: str | Path,
    ref: str,
    claim_id: str,
    *,
    remote: str,
) -> tuple[str | None, RemoteLeaseRecord | None, LeaseOperationResult | None]:
    current_sha, current_record, read_error = _read_current_lease(
        repository_root, ref, remote=remote
    )
    if read_error is not None:
        return (
            current_sha,
            None,
            LeaseOperationResult(
                status=LeaseOpStatus.FAILED,
                ref=ref,
                commit_sha=current_sha,
                detail=read_error,
            ),
        )
    if current_sha is None:
        return (
            None,
            None,
            LeaseOperationResult(status=LeaseOpStatus.ALREADY_ABSENT, ref=ref),
        )
    if current_record is None or current_record.claim_id != claim_id:
        return (
            current_sha,
            current_record,
            LeaseOperationResult(
                status=LeaseOpStatus.OWNER_MISMATCH,
                ref=ref,
                commit_sha=current_sha,
                record=current_record,
                detail="remote lease is owned by a different claim_id",
            ),
        )
    return (current_sha, current_record, None)


def renew_remote_lease(
    repository_root: str | Path,
    *,
    issue_number: int,
    claim_id: str,
    updated_record: RemoteLeaseRecord,
    remote: str = "origin",
) -> LeaseOperationResult:
    """Renew an existing remote lease only if `claim_id` and tip SHA match."""
    if (
        updated_record.issue_number != issue_number
        or updated_record.claim_id != claim_id
    ):
        raise ValueError(
            "updated_record issue_number and claim_id must match arguments"
        )
    ref = lease_ref_for_issue(issue_number)
    current_sha, current_record, error_result = _load_owned_lease(
        repository_root, ref, claim_id, remote=remote
    )
    if error_result is not None:
        return error_result
    new_sha = create_orphan_blob_commit(
        repository_root,
        filename=LEASE_BLOB_FILENAME,
        content=updated_record.to_canonical_json(),
        message=f"renew lease issue-{issue_number} {claim_id}",
    )
    push_status, detail = push_remote_ref_cas(
        repository_root,
        ref=ref,
        commit_sha=new_sha,
        expected_sha=current_sha,
        remote=remote,
    )
    if push_status == "ok":
        return LeaseOperationResult(
            status=LeaseOpStatus.RENEWED,
            ref=ref,
            commit_sha=new_sha,
            record=updated_record,
        )
    return LeaseOperationResult(
        status=_map_push_failure(push_status),
        ref=ref,
        commit_sha=current_sha,
        record=current_record,
        detail=detail,
    )


def release_remote_lease(
    repository_root: str | Path,
    *,
    issue_number: int,
    claim_id: str,
    expected_sha: str | None = None,
    remote: str = "origin",
) -> LeaseOperationResult:
    """Release an existing remote lease only if `claim_id` and tip SHA match."""
    ref = lease_ref_for_issue(issue_number)
    current_sha, current_record, error_result = _load_owned_lease(
        repository_root, ref, claim_id, remote=remote
    )
    if error_result is not None:
        return error_result
    if expected_sha is not None and current_sha != expected_sha.lower():
        return LeaseOperationResult(
            status=LeaseOpStatus.CONFLICT,
            ref=ref,
            commit_sha=current_sha,
            record=current_record,
            detail="remote lease tip SHA does not match expected_sha",
        )
    push_status, detail = push_remote_ref_cas(
        repository_root,
        ref=ref,
        commit_sha=None,
        expected_sha=current_sha,
        remote=remote,
    )
    if push_status == "ok":
        return LeaseOperationResult(
            status=LeaseOpStatus.RELEASED,
            ref=ref,
            commit_sha=current_sha,
            record=current_record,
        )
    return LeaseOperationResult(
        status=_map_push_failure(push_status),
        ref=ref,
        commit_sha=current_sha,
        record=current_record,
        detail=detail,
    )


def list_remote_leases(
    repository_root: str | Path,
    *,
    remote: str = "origin",
    parent_issue_number: int | None = None,
) -> tuple[RemoteLeaseEntry, ...]:
    """List remote leases under `refs/orchestune/leases/`, preserving parse errors."""
    refs = list_remote_refs(repository_root, LEASE_REF_PREFIX, remote=remote)
    valid_items = [
        (ref, sha)
        for ref, sha in sorted(refs.items())
        if parse_issue_number_from_lease_ref(ref) is not None
    ]
    if not valid_items:
        return ()
    missing_shas = find_missing_local_commits(
        repository_root, [sha for _, sha in valid_items]
    )
    missing_refs = [ref for ref, sha in valid_items if sha in missing_shas]
    batch_fetched = fetch_remote_refs_batch(
        repository_root, missing_refs, remote=remote
    )
    entries: list[RemoteLeaseEntry] = []
    for ref, sha in valid_items:
        record: RemoteLeaseRecord | None = None
        parse_error: str | None = None
        try:
            if sha not in missing_shas or batch_fetched:
                text = read_commit_blob(repository_root, sha, LEASE_BLOB_FILENAME)
            else:
                text = fetch_remote_ref_blob(
                    repository_root, ref, sha, LEASE_BLOB_FILENAME, remote=remote
                )
            record = RemoteLeaseRecord.from_json_text(text)
        except (subprocess.CalledProcessError, OSError, ValueError) as exc:
            parse_error = str(exc)
        if (
            parent_issue_number is not None
            and record is not None
            and record.parent_issue_number != parent_issue_number
        ):
            continue
        entries.append(
            RemoteLeaseEntry(
                ref=ref, commit_sha=sha, record=record, parse_error=parse_error
            )
        )
    return tuple(entries)
