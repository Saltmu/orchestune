"""Unit and real-Git CAS integration tests for Dispatcher remote lock (L0/L2)."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from orchestune.dispatch import remote_lock
from orchestune.dispatch.remote_lock import (
    acquire_dispatch_lock,
    default_holder_id,
    has_git_remote,
    release_dispatch_lock,
    renew_dispatch_lock,
)
from orchestune.dispatch.remote_lock_contracts import (
    DEFAULT_DISPATCH_LOCK_TTL_SECONDS,
    DISPATCH_LOCK_BLOB_FILENAME,
    DISPATCH_LOCK_REF_PREFIX,
    DISPATCH_LOCK_SCHEMA_VERSION,
    MIN_DISPATCH_LOCK_TTL_SECONDS,
    VALID_DISPATCH_LOCK_MODES,
    DispatchLockRecord,
    DispatchLockStatus,
    lock_ref_for_parent,
)
from orchestune.infra.git_cli import (
    create_orphan_blob_commit,
    list_remote_refs,
    push_remote_ref_cas,
    run_git,
)


def _make_record(**overrides: Any) -> DispatchLockRecord:
    defaults: dict[str, Any] = {
        "schema_version": DISPATCH_LOCK_SCHEMA_VERSION,
        "lock_id": "lock-aaa",
        "parent_issue_number": 2123,
        "holder_id": "cloudrun-exec-001",
        "mode": "single",
        "acquired_at": "2026-12-05T11:30:00Z",
        "renewed_at": "2026-12-05T11:30:00Z",
        "expires_at": "2026-12-05T11:45:00Z",
        "ttl_seconds": DEFAULT_DISPATCH_LOCK_TTL_SECONDS,
    }
    defaults.update(overrides)
    return DispatchLockRecord(**defaults)


def _init_bare_and_two_clones(tmp_path: Path) -> tuple[Path, Path, Path]:
    bare = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "--bare", str(bare)], check=True, capture_output=True
    )

    seed = tmp_path / "seed"
    subprocess.run(
        ["git", "clone", str(bare), str(seed)], check=True, capture_output=True
    )
    run_git(["config", "user.name", "Tester"], cwd=seed)
    run_git(["config", "user.email", "tester@example.com"], cwd=seed)
    (seed / "README.md").write_text("init\n", encoding="utf-8")
    run_git(["add", "README.md"], cwd=seed)
    run_git(["commit", "-m", "initial"], cwd=seed)
    run_git(["push", "origin", "HEAD:main"], cwd=seed)

    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    subprocess.run(
        ["git", "clone", str(bare), str(repo_a)], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "clone", str(bare), str(repo_b)], check=True, capture_output=True
    )
    return bare, repo_a, repo_b


@pytest.mark.unit
def test_constants_and_lock_ref_for_parent() -> None:
    assert DISPATCH_LOCK_REF_PREFIX == "refs/orchestune/dispatch-locks/"
    assert DISPATCH_LOCK_SCHEMA_VERSION == 1
    assert DISPATCH_LOCK_BLOB_FILENAME == "dispatch-lock.json"
    assert DEFAULT_DISPATCH_LOCK_TTL_SECONDS == 900
    assert MIN_DISPATCH_LOCK_TTL_SECONDS == 60
    assert VALID_DISPATCH_LOCK_MODES == frozenset({"single", "loop"})

    assert (
        lock_ref_for_parent(2123) == "refs/orchestune/dispatch-locks/parent-issue-2123"
    )

    for bad in (0, -1, True, False, "2123"):
        with pytest.raises(ValueError):
            lock_ref_for_parent(bad)  # type: ignore[arg-type]


@pytest.mark.unit
def test_record_roundtrip_and_validation() -> None:
    record = _make_record(mode="loop")
    raw = record.to_canonical_json()
    parsed = DispatchLockRecord.from_json_text(raw)
    assert parsed == record

    with pytest.raises(ValueError):
        DispatchLockRecord.from_json_text("{not-json")
    with pytest.raises(ValueError):
        DispatchLockRecord.from_json_text("[]")

    data = record.to_json_dict()
    del data["lock_id"]
    with pytest.raises(ValueError):
        DispatchLockRecord.from_json_text(json.dumps(data))

    for field, bad_val in (
        ("schema_version", 2),
        ("schema_version", True),
        ("parent_issue_number", 0),
        ("parent_issue_number", True),
        ("lock_id", "   "),
        ("holder_id", ""),
        ("mode", "invalid"),
        ("ttl_seconds", 59),
        ("ttl_seconds", True),
        ("acquired_at", "2026-12-05T11:30:00+09:00"),
        ("renewed_at", "2026-12-05T11:29:59Z"),
        ("expires_at", "2026-12-05T11:30:00Z"),
    ):
        broken = record.to_json_dict()
        broken[field] = bad_val
        with pytest.raises(ValueError):
            DispatchLockRecord.from_json_text(json.dumps(broken))


@pytest.mark.unit
def test_record_time_helpers_and_with_renewal() -> None:
    record = _make_record(
        acquired_at="2026-12-05T11:30:00Z",
        renewed_at="2026-12-05T11:30:00Z",
        expires_at="2026-12-05T11:45:00Z",
        ttl_seconds=900,
    )
    t_early = datetime(2026, 12, 5, 11, 35, 0, tzinfo=UTC)
    t_half = datetime(2026, 12, 5, 11, 37, 30, tzinfo=UTC)
    t_late = datetime(2026, 12, 5, 11, 37, 31, tzinfo=UTC)
    t_exact = datetime(2026, 12, 5, 11, 45, 0, tzinfo=UTC)
    t_after = datetime(2026, 12, 5, 11, 45, 1, tzinfo=UTC)
    t_naive = datetime(2026, 12, 5, 11, 35, 0)

    assert record.is_expired(now=t_early) is False
    assert record.is_expired(now=t_exact) is True
    assert record.is_expired(now=t_after) is True

    assert record.remaining_seconds(now=t_early) == 600
    assert record.remaining_seconds(now=t_exact) == 0
    assert record.remaining_seconds(now=t_after) == 0

    assert record.needs_renewal(now=t_early) is False
    assert record.needs_renewal(now=t_half) is False
    assert record.needs_renewal(now=t_late) is True
    assert record.needs_renewal(now=t_after) is True

    for fn in (
        record.is_expired,
        record.remaining_seconds,
        record.needs_renewal,
        record.with_renewal,
    ):
        with pytest.raises(ValueError):
            fn(now=t_naive)

    renewed = record.with_renewal(now=t_late)
    assert renewed.lock_id == record.lock_id
    assert renewed.parent_issue_number == record.parent_issue_number
    assert renewed.holder_id == record.holder_id
    assert renewed.mode == record.mode
    assert renewed.acquired_at == record.acquired_at
    assert renewed.renewed_at == "2026-12-05T11:37:31Z"
    assert renewed.expires_at == "2026-12-05T11:52:31Z"
    assert renewed.ttl_seconds == 900

    renewed_custom_ttl = record.with_renewal(now=t_late, ttl_seconds=120)
    assert renewed_custom_ttl.ttl_seconds == 120
    assert renewed_custom_ttl.expires_at == "2026-12-05T11:39:31Z"


@pytest.mark.unit
def test_default_holder_id_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLOUD_RUN_EXECUTION", raising=False)
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    monkeypatch.delenv("GITHUB_RUN_ATTEMPT", raising=False)

    monkeypatch.setenv("CLOUD_RUN_EXECUTION", "  cloudrun exec 42  ")
    monkeypatch.setenv("GITHUB_RUN_ID", "9999")
    assert default_holder_id() == "cloudrun-exec-42"

    monkeypatch.delenv("CLOUD_RUN_EXECUTION")
    monkeypatch.setenv("GITHUB_RUN_ID", "9999")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    assert default_holder_id() == "gha-9999-2"

    monkeypatch.delenv("GITHUB_RUN_ATTEMPT")
    assert default_holder_id() == "gha-9999"

    monkeypatch.delenv("GITHUB_RUN_ID")
    monkeypatch.setattr(socket, "gethostname", lambda: "dev host")
    assert default_holder_id() == f"dev-host-{os.getpid()}"

    monkeypatch.setattr(socket, "gethostname", lambda: "   ")
    assert default_holder_id() == f"unknown-host-{os.getpid()}"


@pytest.mark.integration
def test_has_git_remote(tmp_path: Path) -> None:
    _, repo_a, _ = _init_bare_and_two_clones(tmp_path)
    assert has_git_remote(repo_a) is True
    assert has_git_remote(repo_a, remote="nonexistent") is False

    local_only = tmp_path / "local_only"
    subprocess.run(["git", "init", str(local_only)], check=True, capture_output=True)
    assert has_git_remote(local_only) is False


@pytest.mark.integration
def test_acquire_conflict_and_expired_takeover(tmp_path: Path) -> None:
    _, repo_a, repo_b = _init_bare_and_two_clones(tmp_path)
    t0 = datetime(2026, 12, 5, 11, 30, 0, tzinfo=UTC)

    res_a = acquire_dispatch_lock(
        repo_a,
        parent_issue_number=2123,
        mode="single",
        ttl_seconds=900,
        holder_id="host-a",
        lock_id="lock-a",
        now=t0,
    )
    assert res_a.status is DispatchLockStatus.ACQUIRED
    assert res_a.ref == "refs/orchestune/dispatch-locks/parent-issue-2123"
    assert res_a.commit_sha is not None
    assert res_a.record is not None
    assert res_a.record.holder_id == "host-a"

    # Active lock blocks repo_b with CONFLICT + holder record + remaining_seconds
    t_mid = t0 + timedelta(seconds=300)
    res_b = acquire_dispatch_lock(
        repo_b,
        parent_issue_number=2123,
        mode="loop",
        ttl_seconds=900,
        holder_id="host-b",
        lock_id="lock-b",
        now=t_mid,
    )
    assert res_b.status is DispatchLockStatus.CONFLICT
    assert res_b.commit_sha == res_a.commit_sha
    assert res_b.record == res_a.record
    assert res_b.remaining_seconds == 600

    # At or after expires_at, repo_b takes over via CAS
    t_expired = t0 + timedelta(seconds=900)
    res_takeover = acquire_dispatch_lock(
        repo_b,
        parent_issue_number=2123,
        mode="loop",
        ttl_seconds=900,
        holder_id="host-b",
        lock_id="lock-b",
        now=t_expired,
    )
    assert res_takeover.status is DispatchLockStatus.ACQUIRED
    assert res_takeover.commit_sha is not None
    assert res_takeover.commit_sha != res_a.commit_sha
    assert res_takeover.record is not None
    assert res_takeover.record.holder_id == "host-b"


@pytest.mark.integration
def test_concurrent_expired_takeover_single_winner(tmp_path: Path) -> None:
    _, repo_a, repo_b = _init_bare_and_two_clones(tmp_path)
    t0 = datetime(2026, 12, 5, 11, 30, 0, tzinfo=UTC)
    initial = acquire_dispatch_lock(
        repo_a,
        parent_issue_number=2124,
        mode="single",
        ttl_seconds=60,
        holder_id="stale-host",
        lock_id="lock-stale",
        now=t0,
    )
    assert initial.status is DispatchLockStatus.ACQUIRED

    t_expired = t0 + timedelta(seconds=120)
    barrier = threading.Barrier(2)

    def _compete(repo: Path, holder: str, lock_id: str) -> Any:
        barrier.wait()
        return acquire_dispatch_lock(
            repo,
            parent_issue_number=2124,
            mode="single",
            ttl_seconds=900,
            holder_id=holder,
            lock_id=lock_id,
            now=t_expired,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_a = pool.submit(_compete, repo_a, "host-a", "lock-a")
        fut_b = pool.submit(_compete, repo_b, "host-b", "lock-b")
        results = [fut_a.result(), fut_b.result()]

    statuses = sorted(r.status.value for r in results)
    assert statuses == [
        DispatchLockStatus.ACQUIRED.value,
        DispatchLockStatus.CONFLICT.value,
    ]


@pytest.mark.integration
def test_corrupt_and_unknown_schema_fail_closed(tmp_path: Path) -> None:
    _, repo_a, repo_b = _init_bare_and_two_clones(tmp_path)
    ref_corrupt = lock_ref_for_parent(2125)
    corrupt_sha = create_orphan_blob_commit(
        repo_a,
        filename=DISPATCH_LOCK_BLOB_FILENAME,
        content="{broken json",
        message="corrupt lock",
    )
    status, _ = push_remote_ref_cas(
        repo_a, ref=ref_corrupt, commit_sha=corrupt_sha, expected_sha=None
    )
    assert status == "ok"

    res_corrupt = acquire_dispatch_lock(
        repo_b, parent_issue_number=2125, mode="single", holder_id="host-b"
    )
    assert res_corrupt.status is DispatchLockStatus.CORRUPT
    assert res_corrupt.commit_sha == corrupt_sha
    assert list_remote_refs(repo_a, ref_corrupt).get(ref_corrupt) == corrupt_sha

    ref_schema = lock_ref_for_parent(2126)
    unknown_payload = _make_record(parent_issue_number=2126).to_json_dict()
    unknown_payload["schema_version"] = 99
    schema_sha = create_orphan_blob_commit(
        repo_a,
        filename=DISPATCH_LOCK_BLOB_FILENAME,
        content=json.dumps(unknown_payload),
        message="unknown schema lock",
    )
    status2, _ = push_remote_ref_cas(
        repo_a, ref=ref_schema, commit_sha=schema_sha, expected_sha=None
    )
    assert status2 == "ok"

    res_schema = acquire_dispatch_lock(
        repo_b, parent_issue_number=2126, mode="single", holder_id="host-b"
    )
    assert res_schema.status is DispatchLockStatus.CORRUPT
    assert res_schema.commit_sha == schema_sha
    assert list_remote_refs(repo_a, ref_schema).get(ref_schema) == schema_sha


@pytest.mark.integration
def test_missing_remote_fails_closed(tmp_path: Path) -> None:
    _, repo_a, _ = _init_bare_and_two_clones(tmp_path)
    res = acquire_dispatch_lock(
        repo_a,
        parent_issue_number=2127,
        mode="single",
        remote="missing-remote",
    )
    assert res.status is DispatchLockStatus.FAILED
    assert res.detail


@pytest.mark.integration
def test_renew_success_owner_mismatch_conflict_and_absent(tmp_path: Path) -> None:
    _, repo_a, repo_b = _init_bare_and_two_clones(tmp_path)
    t0 = datetime(2026, 12, 5, 11, 30, 0, tzinfo=UTC)

    acq = acquire_dispatch_lock(
        repo_a,
        parent_issue_number=2128,
        mode="loop",
        ttl_seconds=600,
        holder_id="host-a",
        lock_id="lock-a",
        now=t0,
    )
    assert acq.status is DispatchLockStatus.ACQUIRED
    assert acq.record is not None and acq.commit_sha is not None

    # Renew advances renewed_at, expires_at, and commit_sha
    t1 = t0 + timedelta(seconds=350)
    ren = renew_dispatch_lock(
        repo_a, held_record=acq.record, held_sha=acq.commit_sha, now=t1
    )
    assert ren.status is DispatchLockStatus.RENEWED
    assert ren.commit_sha is not None and ren.commit_sha != acq.commit_sha
    assert ren.record is not None
    assert ren.record.renewed_at == "2026-12-05T11:35:50Z"
    assert ren.record.expires_at == "2026-12-05T11:45:50Z"

    # Stale held_sha for same lock_id -> CONFLICT
    stale_ren = renew_dispatch_lock(
        repo_a,
        held_record=acq.record,
        held_sha=acq.commit_sha,
        now=t1 + timedelta(seconds=10),
    )
    assert stale_ren.status is DispatchLockStatus.CONFLICT

    # After expiry, repo_b takes over; repo_a renew -> OWNER_MISMATCH
    t_exp = t1 + timedelta(seconds=600)
    takeover = acquire_dispatch_lock(
        repo_b,
        parent_issue_number=2128,
        mode="loop",
        ttl_seconds=600,
        holder_id="host-b",
        lock_id="lock-b",
        now=t_exp,
    )
    assert takeover.status is DispatchLockStatus.ACQUIRED
    assert takeover.commit_sha is not None and takeover.record is not None

    mismatch = renew_dispatch_lock(
        repo_a,
        held_record=ren.record,
        held_sha=ren.commit_sha,
        now=t_exp + timedelta(seconds=5),
    )
    assert mismatch.status is DispatchLockStatus.OWNER_MISMATCH
    assert mismatch.record == takeover.record

    # After repo_b releases, renew returns ALREADY_ABSENT
    rel = release_dispatch_lock(
        repo_b,
        parent_issue_number=2128,
        lock_id="lock-b",
        held_sha=takeover.commit_sha,
    )
    assert rel.status is DispatchLockStatus.RELEASED

    absent = renew_dispatch_lock(
        repo_b,
        held_record=takeover.record,
        held_sha=takeover.commit_sha,
        now=t_exp + timedelta(seconds=10),
    )
    assert absent.status is DispatchLockStatus.ALREADY_ABSENT


@pytest.mark.integration
def test_release_success_idempotent_and_owner_mismatch(tmp_path: Path) -> None:
    _, repo_a, repo_b = _init_bare_and_two_clones(tmp_path)
    t0 = datetime(2026, 12, 5, 11, 30, 0, tzinfo=UTC)

    acq_a = acquire_dispatch_lock(
        repo_a,
        parent_issue_number=2129,
        mode="single",
        ttl_seconds=60,
        holder_id="host-a",
        lock_id="lock-a",
        now=t0,
    )
    assert acq_a.status is DispatchLockStatus.ACQUIRED
    assert acq_a.commit_sha is not None

    # Takeover by repo_b after expiry
    acq_b = acquire_dispatch_lock(
        repo_b,
        parent_issue_number=2129,
        mode="single",
        ttl_seconds=600,
        holder_id="host-b",
        lock_id="lock-b",
        now=t0 + timedelta(seconds=60),
    )
    assert acq_b.status is DispatchLockStatus.ACQUIRED
    assert acq_b.commit_sha is not None

    # repo_a tries to release -> OWNER_MISMATCH and repo_b's ref stays intact
    rel_a = release_dispatch_lock(
        repo_a,
        parent_issue_number=2129,
        lock_id="lock-a",
        held_sha=acq_a.commit_sha,
    )
    assert rel_a.status is DispatchLockStatus.OWNER_MISMATCH
    assert list_remote_refs(repo_b, acq_b.ref).get(acq_b.ref) == acq_b.commit_sha

    # repo_b releases -> RELEASED and ref removed
    rel_b = release_dispatch_lock(
        repo_b,
        parent_issue_number=2129,
        lock_id="lock-b",
        held_sha=acq_b.commit_sha,
    )
    assert rel_b.status is DispatchLockStatus.RELEASED
    assert list_remote_refs(repo_b, acq_b.ref).get(acq_b.ref) is None

    # Second release -> ALREADY_ABSENT (idempotent)
    rel_b_again = release_dispatch_lock(
        repo_b,
        parent_issue_number=2129,
        lock_id="lock-b",
        held_sha=acq_b.commit_sha,
    )
    assert rel_b_again.status is DispatchLockStatus.ALREADY_ABSENT


@pytest.mark.unit
def test_contracts_edge_error_paths() -> None:
    with pytest.raises(ValueError):
        DispatchLockRecord.from_json_text(123)  # type: ignore[arg-type]

    bad_ts = _make_record().to_json_dict()
    bad_ts["acquired_at"] = "not-a-timestamp"
    with pytest.raises(ValueError):
        DispatchLockRecord.from_json_text(json.dumps(bad_ts))

    empty_ts = _make_record().to_json_dict()
    empty_ts["acquired_at"] = "   "
    with pytest.raises(ValueError):
        DispatchLockRecord.from_json_text(json.dumps(empty_ts))


@pytest.mark.unit
def test_remote_lock_error_and_denied_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _raise_oserror(*args: Any, **kwargs: Any) -> Any:
        raise OSError("git not found")

    monkeypatch.setattr(remote_lock, "run_git", _raise_oserror)
    assert has_git_remote(tmp_path) is False

    with pytest.raises(ValueError):
        acquire_dispatch_lock(
            tmp_path,
            parent_issue_number=2130,
            mode="single",
            now=datetime(2026, 12, 5, 11, 30, 0),
        )

    monkeypatch.setattr(
        remote_lock,
        "list_remote_refs",
        lambda *_a, **_kw: {},
    )
    monkeypatch.setattr(
        remote_lock,
        "create_orphan_blob_commit",
        lambda *_a, **_kw: "a" * 40,
    )
    monkeypatch.setattr(
        remote_lock,
        "push_remote_ref_cas",
        lambda *_a, **_kw: ("denied", "remote rejected"),
    )
    res_denied = acquire_dispatch_lock(
        tmp_path, parent_issue_number=2130, mode="single"
    )
    assert res_denied.status is DispatchLockStatus.DENIED
    assert res_denied.detail == "remote rejected"

    monkeypatch.setattr(
        remote_lock,
        "create_orphan_blob_commit",
        _raise_oserror,
    )
    res_create_err = acquire_dispatch_lock(
        tmp_path, parent_issue_number=2130, mode="single"
    )
    assert res_create_err.status is DispatchLockStatus.FAILED


@pytest.mark.integration
def test_release_stale_sha_conflict_preserves_ref(tmp_path: Path) -> None:
    _, repo_a, _ = _init_bare_and_two_clones(tmp_path)
    t0 = datetime(2026, 12, 5, 11, 30, 0, tzinfo=UTC)
    acq = acquire_dispatch_lock(
        repo_a,
        parent_issue_number=2131,
        mode="loop",
        ttl_seconds=600,
        holder_id="host-a",
        lock_id="lock-a",
        now=t0,
    )
    assert acq.status is DispatchLockStatus.ACQUIRED
    assert acq.record is not None and acq.commit_sha is not None

    ren = renew_dispatch_lock(
        repo_a,
        held_record=acq.record,
        held_sha=acq.commit_sha,
        now=t0 + timedelta(seconds=350),
    )
    assert ren.status is DispatchLockStatus.RENEWED
    assert ren.commit_sha is not None

    # Release with stale SHA from before renew -> CONFLICT, ref untouched
    rel = release_dispatch_lock(
        repo_a,
        parent_issue_number=2131,
        lock_id="lock-a",
        held_sha=acq.commit_sha,
    )
    assert rel.status is DispatchLockStatus.CONFLICT
    assert list_remote_refs(repo_a, acq.ref).get(acq.ref) == ren.commit_sha


@pytest.mark.integration
def test_acquire_retries_read_when_remote_tip_changes_during_fetch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, repo_a, repo_b = _init_bare_and_two_clones(tmp_path)
    t0 = datetime(2026, 12, 5, 11, 30, 0, tzinfo=UTC)
    initial = acquire_dispatch_lock(
        repo_a,
        parent_issue_number=2132,
        mode="single",
        ttl_seconds=60,
        holder_id="stale-host",
        lock_id="lock-stale",
        now=t0,
    )
    assert initial.status is DispatchLockStatus.ACQUIRED

    t_expired = t0 + timedelta(seconds=120)
    real_list_remote_refs = remote_lock.list_remote_refs
    race_injected = False
    winner_result: list[Any] = []

    def _list_with_takeover_race(
        repository_root: str | Path, prefix: str, *, remote: str = "origin"
    ) -> dict[str, str]:
        nonlocal race_injected
        refs = real_list_remote_refs(repository_root, prefix, remote=remote)
        if not race_injected and Path(repository_root) == repo_b:
            race_injected = True
            winner = acquire_dispatch_lock(
                repo_a,
                parent_issue_number=2132,
                mode="single",
                ttl_seconds=900,
                holder_id="winner-host",
                lock_id="lock-winner",
                now=t_expired,
            )
            winner_result.append(winner)
        return refs

    monkeypatch.setattr(remote_lock, "list_remote_refs", _list_with_takeover_race)

    loser = acquire_dispatch_lock(
        repo_b,
        parent_issue_number=2132,
        mode="single",
        ttl_seconds=900,
        holder_id="loser-host",
        lock_id="lock-loser",
        now=t_expired + timedelta(seconds=10),
    )
    assert len(winner_result) == 1
    assert winner_result[0].status is DispatchLockStatus.ACQUIRED
    assert loser.status is DispatchLockStatus.CONFLICT
    assert loser.commit_sha == winner_result[0].commit_sha
    assert loser.record == winner_result[0].record
    assert loser.remaining_seconds == 890


@pytest.mark.unit
def test_queue_scope_constants_and_v1_backward_compat() -> None:
    from orchestune.dispatch.remote_lock_contracts import (
        DISPATCH_LOCK_QUEUE_REF,
        VALID_DISPATCH_LOCK_SCOPES,
        lock_ref_for_queue,
    )

    assert DISPATCH_LOCK_QUEUE_REF == "refs/orchestune/dispatch-locks/queue"
    assert lock_ref_for_queue() == DISPATCH_LOCK_QUEUE_REF
    assert VALID_DISPATCH_LOCK_SCOPES == frozenset({"parent", "queue"})

    # v1 JSON without "scope" parses as scope="parent"
    v1_payload = {
        "schema_version": DISPATCH_LOCK_SCHEMA_VERSION,
        "lock_id": "lock-v1",
        "parent_issue_number": 2123,
        "holder_id": "host-v1",
        "mode": "single",
        "acquired_at": "2026-12-05T11:30:00Z",
        "renewed_at": "2026-12-05T11:30:00Z",
        "expires_at": "2026-12-05T11:45:00Z",
        "ttl_seconds": DEFAULT_DISPATCH_LOCK_TTL_SECONDS,
    }
    parsed_v1 = DispatchLockRecord.from_json_text(json.dumps(v1_payload))
    assert parsed_v1.scope == "parent"
    assert parsed_v1.parent_issue_number == 2123
    assert "scope" not in parsed_v1.to_json_dict()

    # queue scope allows parent_issue_number=None and round-trips scope="queue"
    queue_rec = _make_record(scope="queue", parent_issue_number=None, mode="loop")
    parsed_queue = DispatchLockRecord.from_json_text(queue_rec.to_canonical_json())
    assert parsed_queue.scope == "queue"
    assert parsed_queue.parent_issue_number is None

    # with_renewal updates parent_issue_number when specified and preserves when unset
    t_next = datetime(2026, 12, 5, 11, 40, 0, tzinfo=UTC)
    activated = parsed_queue.with_renewal(now=t_next, parent_issue_number=501)
    assert activated.scope == "queue"
    assert activated.parent_issue_number == 501
    cleared = activated.with_renewal(now=t_next, parent_issue_number=None)
    assert cleared.parent_issue_number is None

    # parent scope rejects None parent_issue_number and invalid scope
    with pytest.raises(ValueError):
        _make_record(scope="parent", parent_issue_number=None)
    with pytest.raises(ValueError):
        _make_record(scope="invalid")  # type: ignore[arg-type]


@pytest.mark.integration
def test_queue_lock_cas_lifecycle_and_parent_transitions(tmp_path: Path) -> None:
    from orchestune.dispatch.remote_lock import (
        DispatchLockError,
        DispatchLockSession,
        inspect_active_queue_lock,
    )

    _, repo_a, repo_b = _init_bare_and_two_clones(tmp_path)
    t0 = datetime(2026, 12, 5, 11, 30, 0, tzinfo=UTC)

    absent = inspect_active_queue_lock(repo_a, now=t0)
    assert absent.status is DispatchLockStatus.ALREADY_ABSENT

    queue_session = DispatchLockSession(
        repository_root=repo_a,
        scope="queue",
        parent_issue_number=None,
        mode="loop",
        policy="required",
        ttl_seconds=600,
        holder_id="queue-host",
        now_fn=lambda: t0,
    )
    assert queue_session.acquire() is True
    assert queue_session.held_record is not None
    assert queue_session.held_record.scope == "queue"
    assert queue_session.held_record.parent_issue_number is None

    # Active queue lock blocks single-parent acquisition from another holder
    blocked_parent = DispatchLockSession(
        repository_root=repo_b,
        scope="parent",
        parent_issue_number=101,
        mode="single",
        policy="required",
        holder_id="manual-host",
        now_fn=lambda: t0 + timedelta(seconds=10),
    )
    with pytest.raises(DispatchLockError) as exc_info:
        blocked_parent.acquire()
    assert exc_info.value.status is DispatchLockStatus.CONFLICT

    # Orchestrator updates active parent on queue lock, then acquires parent 101 with check_queue_lock=False
    queue_session.update_active_parent(101)
    assert queue_session.held_record is not None
    assert queue_session.held_record.parent_issue_number == 101

    parent_101 = DispatchLockSession(
        repository_root=repo_a,
        scope="parent",
        parent_issue_number=101,
        mode="loop",
        policy="required",
        check_queue_lock=False,
        holder_id="queue-host",
        now_fn=lambda: t0 + timedelta(seconds=20),
    )
    assert parent_101.acquire() is True
    parent_101.release()

    # Transition to parent 102 while holding queue lock
    queue_session.update_active_parent(102)
    assert queue_session.held_record.parent_issue_number == 102
    parent_102 = DispatchLockSession(
        repository_root=repo_a,
        scope="parent",
        parent_issue_number=102,
        mode="loop",
        policy="required",
        check_queue_lock=False,
        holder_id="queue-host",
        now_fn=lambda: t0 + timedelta(seconds=30),
    )
    assert parent_102.acquire() is True
    parent_102.release()
    queue_session.release()

    after_release = inspect_active_queue_lock(repo_a, now=t0 + timedelta(seconds=40))
    assert after_release.status is DispatchLockStatus.ALREADY_ABSENT


@pytest.mark.integration
def test_expired_queue_lock_allows_single_parent_and_takeover(tmp_path: Path) -> None:
    from orchestune.dispatch.remote_lock import (
        DispatchLockSession,
        inspect_active_queue_lock,
    )

    _, repo_a, repo_b = _init_bare_and_two_clones(tmp_path)
    t0 = datetime(2026, 12, 5, 11, 30, 0, tzinfo=UTC)

    stale = acquire_dispatch_lock(
        repo_a,
        scope="queue",
        parent_issue_number=None,
        mode="loop",
        ttl_seconds=60,
        holder_id="crashed-queue",
        lock_id="lock-stale-queue",
        now=t0,
    )
    assert stale.status is DispatchLockStatus.ACQUIRED

    t_expired = t0 + timedelta(seconds=120)
    inspected = inspect_active_queue_lock(repo_b, now=t_expired)
    assert inspected.status is DispatchLockStatus.ALREADY_ABSENT

    # Single-parent session succeeds when queue lock is expired
    single_parent = DispatchLockSession(
        repository_root=repo_b,
        scope="parent",
        parent_issue_number=201,
        mode="single",
        policy="required",
        holder_id="manual-host",
        now_fn=lambda: t_expired,
    )
    assert single_parent.acquire() is True
    single_parent.release()

    # Another queue worker can take over expired queue lock
    takeover = acquire_dispatch_lock(
        repo_b,
        scope="queue",
        parent_issue_number=None,
        mode="loop",
        ttl_seconds=900,
        holder_id="new-queue",
        lock_id="lock-new-queue",
        now=t_expired,
    )
    assert takeover.status is DispatchLockStatus.ACQUIRED


@pytest.mark.integration
def test_single_parent_cli_returns_exit_2_when_queue_lock_held(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from orchestune.dispatch import dispatcher
    from orchestune.dispatch.config import model as config_model

    _, repo_a, repo_b = _init_bare_and_two_clones(tmp_path)
    monkeypatch.setattr(config_model, "GitHubForge", lambda *a, **kw: object())
    events_path = (repo_b / "test-events.jsonl").as_posix()
    (repo_b / "orchestune.toml").write_text(
        f'ci-command = "pytest"\nevents-log-path = "{events_path}"\n',
        encoding="utf-8",
    )

    held = acquire_dispatch_lock(
        repo_a,
        scope="queue",
        parent_issue_number=None,
        mode="loop",
        ttl_seconds=900,
        holder_id="active-queue-host",
        lock_id="lock-queue-active",
    )
    assert held.status is DispatchLockStatus.ACQUIRED

    monkeypatch.setattr(dispatcher, "_execute_and_save", lambda _c, _o, **_kw: 0)
    code = dispatcher.main(["-p", "2123", "--apply"], cwd=repo_b)
    captured = capsys.readouterr()
    assert code == 2
    assert "active-queue-host" in captured.err
    assert "refs/orchestune/dispatch-locks/queue" in captured.err


@pytest.mark.integration
def test_queue_lock_edge_cases_and_loop_contended(tmp_path: Path) -> None:
    import io
    from threading import Event
    from unittest.mock import Mock

    from orchestune.dispatch.config.model import DispatcherConfig
    from orchestune.dispatch.loop import (
        CycleExecutionOutcome,
        DispatchLoopOptions,
        _LoopRuntime,
        run_dispatch_loop,
    )
    from orchestune.dispatch.remote_lock import (
        DispatchLockSession,
        inspect_active_queue_lock,
    )
    from orchestune.dispatch.remote_lock_contracts import lock_ref_for_queue
    from orchestune.infra.cli_output import make_output
    from orchestune.models import IssueRecord

    _, repo_a, repo_b = _init_bare_and_two_clones(tmp_path)

    # Corrupt queue ref returns CORRUPT from inspect_active_queue_lock
    bad_sha = create_orphan_blob_commit(
        repo_a,
        filename=DISPATCH_LOCK_BLOB_FILENAME,
        content="{broken",
        message="corrupt queue lock",
    )
    push_status, _ = push_remote_ref_cas(
        repo_a,
        ref=lock_ref_for_queue(),
        commit_sha=bad_sha,
        expected_sha=None,
        remote="origin",
    )
    assert push_status == "ok"
    corrupt_res = inspect_active_queue_lock(repo_b)
    assert corrupt_res.status is DispatchLockStatus.CORRUPT

    # Remove corrupt ref by pushing deletion, then test valid queue lock vs loop
    del_status, _ = push_remote_ref_cas(
        repo_a,
        ref=lock_ref_for_queue(),
        commit_sha=None,
        expected_sha=bad_sha,
        remote="origin",
    )
    assert del_status == "ok"

    # update_active_parent rejects non-queue session
    parent_session = DispatchLockSession(
        repository_root=repo_a,
        parent_issue_number=2123,
        mode="single",
        policy="off",
    )
    with pytest.raises(ValueError):
        parent_session.update_active_parent(2124)

    # Active queue lock causes run_dispatch_loop to return LOCK_CONTENDED (exit 2)
    held = acquire_dispatch_lock(
        repo_a,
        scope="queue",
        parent_issue_number=None,
        mode="loop",
        ttl_seconds=900,
        holder_id="queue-loop-owner",
        lock_id="lock-q-loop",
    )
    assert held.status is DispatchLockStatus.ACQUIRED

    forge = Mock()
    forge.get_issue.return_value = IssueRecord(
        number=2123,
        title="parent",
        body="",
        labels=(),
        created_at="2026-12-05T00:00:00Z",
    )
    cfg = DispatcherConfig(
        parent_issue_number=2123,
        apply=True,
        run_state_path=repo_b / "run_state.json",
        events_log_path=repo_b / "events.jsonl",
        worktree_root=repo_b / "worktrees",
        dispatch_target=None,
        ci_command=["pytest"],
        dispatch_remote_lock="required",
        forge=forge,
    )
    stderr = io.StringIO()
    runtime = _LoopRuntime(
        monotonic=lambda: 0.0,
        wall_clock=lambda: 0.0,
        event_factory=Event,
        stderr=stderr,
        make_output=make_output,
        load_run_state_readonly=Mock(side_effect=FileNotFoundError),
    )
    exit_code = run_dispatch_loop(
        cfg,
        DispatchLoopOptions(max_cycles=1),
        run_cycle=lambda _c: CycleExecutionOutcome(exit_code=0, run_result=None),
        runtime=runtime,
    )
    assert exit_code == 2
    assert "queue-loop-owner" in stderr.getvalue()


@pytest.mark.integration
def test_parent_acquire_rolls_back_when_queue_lock_acquired_mid_flight(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from orchestune.dispatch.remote_lock import (
        DispatchLockError,
        DispatchLockSession,
    )
    from orchestune.dispatch.remote_lock_contracts import lock_ref_for_queue

    _, repo_a, repo_b = _init_bare_and_two_clones(tmp_path)
    t0 = datetime(2026, 12, 5, 11, 30, 0, tzinfo=UTC)
    real_acquire = remote_lock.acquire_dispatch_lock
    raced = False

    def _acquire_with_queue_race(repository_root: str | Path, **kwargs: Any) -> Any:
        nonlocal raced
        if not raced and kwargs.get("scope") == "parent":
            raced = True
            queue_res = real_acquire(
                repo_a,
                scope="queue",
                parent_issue_number=None,
                mode="loop",
                ttl_seconds=900,
                holder_id="racing-queue-host",
                lock_id="lock-racing-queue",
                now=t0,
            )
            assert queue_res.status is DispatchLockStatus.ACQUIRED
        return real_acquire(repository_root, **kwargs)

    monkeypatch.setattr(remote_lock, "acquire_dispatch_lock", _acquire_with_queue_race)

    parent_session = DispatchLockSession(
        repository_root=repo_b,
        scope="parent",
        parent_issue_number=2199,
        mode="single",
        policy="required",
        holder_id="manual-host",
        now_fn=lambda: t0 + timedelta(seconds=1),
    )
    with pytest.raises(DispatchLockError) as exc_info:
        parent_session.acquire()

    assert raced is True
    assert exc_info.value.status is DispatchLockStatus.CONFLICT
    assert parent_session.held_record is None
    assert parent_session.held_sha is None
    assert list_remote_refs(repo_b, lock_ref_for_parent(2199)) == {}
    assert lock_ref_for_queue() in list_remote_refs(repo_b, lock_ref_for_queue())
