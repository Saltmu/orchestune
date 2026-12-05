"""Tests for remote lease contracts (L0), git primitives (L1), and service (L2)."""

from __future__ import annotations

import json
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from orchestune.claim.lease_contracts import (
    DEFAULT_REMOTE_LEASE_TTL_SECONDS,
    LEASE_BLOB_FILENAME,
    LEASE_REF_PREFIX,
    LEASE_SCHEMA_VERSION,
    LeaseOpStatus,
    RemoteLeaseRecord,
    lease_ref_for_issue,
    parse_issue_number_from_lease_ref,
)
from orchestune.claim.remote_lease import (
    acquire_remote_lease,
    default_worker_id,
    list_remote_leases,
    release_remote_lease,
    renew_remote_lease,
)
from orchestune.infra.git_cli import (
    create_orphan_blob_commit,
    list_remote_refs,
    push_remote_ref_cas,
    run_git,
)

pytestmark = pytest.mark.integration


def _make_record(**overrides: Any) -> RemoteLeaseRecord:
    defaults: dict[str, Any] = {
        "schema_version": LEASE_SCHEMA_VERSION,
        "issue_number": 2049,
        "parent_issue_number": 1952,
        "owner_kind": "interactive",
        "claim_id": "claim-aaa",
        "worker_id": "worker-1",
        "footprint": ("orchestune/claim/remote_lease.py",),
        "shared_contract": None,
        "acquired_at": "2026-12-03T00:00:00Z",
        "expires_at": "2026-12-03T04:00:00Z",
    }
    defaults.update(overrides)
    return RemoteLeaseRecord(**defaults)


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

    clone_a = tmp_path / "clone_a"
    clone_b = tmp_path / "clone_b"
    subprocess.run(
        ["git", "clone", str(bare), str(clone_a)], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "clone", str(bare), str(clone_b)], check=True, capture_output=True
    )
    return bare, clone_a, clone_b


def test_lease_ref_helpers_and_constants() -> None:
    assert LEASE_REF_PREFIX == "refs/orchestune/leases/"
    assert LEASE_SCHEMA_VERSION == 1
    assert LEASE_BLOB_FILENAME == "lease.json"
    assert DEFAULT_REMOTE_LEASE_TTL_SECONDS == 14400

    assert lease_ref_for_issue(2049) == "refs/orchestune/leases/issue-2049"
    assert (
        parse_issue_number_from_lease_ref("refs/orchestune/leases/issue-2049") == 2049
    )
    assert parse_issue_number_from_lease_ref("refs/orchestune/leases/issue-0") is None
    assert parse_issue_number_from_lease_ref("refs/orchestune/leases/issue-01") is None
    assert parse_issue_number_from_lease_ref("refs/heads/issue-2049") is None
    assert parse_issue_number_from_lease_ref("refs/orchestune/leases/other") is None

    with pytest.raises(ValueError):
        lease_ref_for_issue(0)
    with pytest.raises(ValueError):
        lease_ref_for_issue(-5)


def test_remote_lease_record_roundtrip_and_validation() -> None:
    record = _make_record(footprint=("a\\b.py", "./c/d.py", "a/b.py"))
    assert record.footprint == ("a/b.py", "c/d.py")

    raw_json = record.to_canonical_json()
    parsed = RemoteLeaseRecord.from_json_text(raw_json)
    assert parsed == record

    # Invalid JSON
    with pytest.raises(ValueError):
        RemoteLeaseRecord.from_json_text("{not-json")

    # Missing required key
    data = record.to_json_dict()
    del data["claim_id"]
    with pytest.raises(ValueError):
        RemoteLeaseRecord.from_json_text(json.dumps(data))

    # Wrong schema_version
    data = record.to_json_dict()
    data["schema_version"] = 2
    with pytest.raises(ValueError):
        RemoteLeaseRecord.from_json_text(json.dumps(data))

    # Expires <= acquired
    data = record.to_json_dict()
    data["expires_at"] = data["acquired_at"]
    with pytest.raises(ValueError):
        RemoteLeaseRecord.from_json_text(json.dumps(data))

    # Invalid owner_kind
    data = record.to_json_dict()
    data["owner_kind"] = "unknown"
    with pytest.raises(ValueError):
        RemoteLeaseRecord.from_json_text(json.dumps(data))


def test_remote_lease_record_is_expired_boundaries() -> None:
    record = _make_record(
        acquired_at="2026-12-03T00:00:00Z",
        expires_at="2026-12-03T04:00:00Z",
    )
    before = datetime(2026, 12, 3, 3, 59, 59, tzinfo=UTC)
    exact = datetime(2026, 12, 3, 4, 0, 0, tzinfo=UTC)
    after = datetime(2026, 12, 3, 4, 0, 1, tzinfo=UTC)

    assert record.is_expired(now=before) is False
    assert record.is_expired(now=exact) is True
    assert record.is_expired(now=after) is True


def test_default_worker_id_non_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    assert default_worker_id()
    monkeypatch.setattr("socket.gethostname", lambda: "")
    assert default_worker_id() == "unknown-worker"


def test_acquire_conflict_and_no_heads_created(tmp_path: Path) -> None:
    bare, clone_a, clone_b = _init_bare_and_two_clones(tmp_path)
    heads_before = list_remote_refs(clone_a, "refs/heads/")

    rec_a = _make_record(issue_number=2049, claim_id="claim-a", worker_id="worker-a")
    res_a = acquire_remote_lease(clone_a, rec_a)
    assert res_a.status is LeaseOpStatus.ACQUIRED
    assert res_a.ref == "refs/orchestune/leases/issue-2049"
    assert res_a.commit_sha is not None
    assert res_a.record == rec_a

    # Clone B tries to acquire the same issue -> CONFLICT via server-side CAS
    rec_b = _make_record(issue_number=2049, claim_id="claim-b", worker_id="worker-b")
    res_b = acquire_remote_lease(clone_b, rec_b)
    assert res_b.status is LeaseOpStatus.CONFLICT
    assert res_b.ref == "refs/orchestune/leases/issue-2049"

    # No refs/heads/* were created
    heads_after = list_remote_refs(clone_a, "refs/heads/")
    assert heads_after == heads_before


def test_owner_mismatch_on_renew_and_release(tmp_path: Path) -> None:
    _, clone_a, clone_b = _init_bare_and_two_clones(tmp_path)
    rec_a = _make_record(issue_number=2050, claim_id="claim-a", worker_id="worker-a")
    res_a = acquire_remote_lease(clone_a, rec_a)
    assert res_a.status is LeaseOpStatus.ACQUIRED

    # Clone B attempts renew with wrong claim_id -> OWNER_MISMATCH
    rec_b = _make_record(
        issue_number=2050,
        claim_id="claim-b",
        worker_id="worker-b",
        expires_at="2026-12-03T08:00:00Z",
    )
    renew_b = renew_remote_lease(
        clone_b, issue_number=2050, claim_id="claim-b", updated_record=rec_b
    )
    assert renew_b.status is LeaseOpStatus.OWNER_MISMATCH

    # Clone B attempts release with wrong claim_id -> OWNER_MISMATCH
    rel_b = release_remote_lease(clone_b, issue_number=2050, claim_id="claim-b")
    assert rel_b.status is LeaseOpStatus.OWNER_MISMATCH


def test_renew_release_and_already_absent(tmp_path: Path) -> None:
    _, clone_a, _ = _init_bare_and_two_clones(tmp_path)
    rec_a = _make_record(issue_number=2051, claim_id="claim-a")
    acq = acquire_remote_lease(clone_a, rec_a)
    assert acq.status is LeaseOpStatus.ACQUIRED

    updated = _make_record(
        issue_number=2051,
        claim_id="claim-a",
        footprint=("orchestune/claim/remote_lease.py", "orchestune/infra/git_cli.py"),
        expires_at="2026-12-03T08:00:00Z",
    )
    ren = renew_remote_lease(
        clone_a, issue_number=2051, claim_id="claim-a", updated_record=updated
    )
    assert ren.status is LeaseOpStatus.RENEWED
    assert ren.commit_sha is not None
    assert ren.commit_sha != acq.commit_sha
    assert ren.record == updated

    rel = release_remote_lease(clone_a, issue_number=2051, claim_id="claim-a")
    assert rel.status is LeaseOpStatus.RELEASED

    rel_again = release_remote_lease(clone_a, issue_number=2051, claim_id="claim-a")
    assert rel_again.status is LeaseOpStatus.ALREADY_ABSENT


def test_list_remote_leases_valid_expired_corrupt_and_filtered(tmp_path: Path) -> None:
    _, clone_a, _ = _init_bare_and_two_clones(tmp_path)
    now = datetime.now(UTC)

    valid_rec = _make_record(
        issue_number=101,
        parent_issue_number=1952,
        claim_id="claim-101",
        acquired_at=(now - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        expires_at=(now + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    expired_rec = _make_record(
        issue_number=102,
        parent_issue_number=9999,
        claim_id="claim-102",
        acquired_at=(now - timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        expires_at=(now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    assert acquire_remote_lease(clone_a, valid_rec).status is LeaseOpStatus.ACQUIRED
    assert acquire_remote_lease(clone_a, expired_rec).status is LeaseOpStatus.ACQUIRED

    # Push a corrupted JSON lease directly via L1 primitives
    corrupt_sha = create_orphan_blob_commit(
        clone_a,
        filename=LEASE_BLOB_FILENAME,
        content="{broken json",
        message="corrupt lease",
    )
    push_status, _ = push_remote_ref_cas(
        clone_a,
        ref=lease_ref_for_issue(103),
        commit_sha=corrupt_sha,
        expected_sha=None,
    )
    assert push_status == "ok"

    all_entries = list_remote_leases(clone_a)
    by_ref = {entry.ref: entry for entry in all_entries}
    assert len(all_entries) == 3

    e101 = by_ref[lease_ref_for_issue(101)]
    assert e101.parse_error is None
    assert e101.record == valid_rec
    assert e101.record.is_expired(now=now) is False

    e102 = by_ref[lease_ref_for_issue(102)]
    assert e102.parse_error is None
    assert e102.record == expired_rec
    assert e102.record.is_expired(now=now) is True

    e103 = by_ref[lease_ref_for_issue(103)]
    assert e103.record is None
    assert e103.parse_error is not None

    filtered = list_remote_leases(clone_a, parent_issue_number=1952)
    filtered_by_ref = {entry.ref: entry for entry in filtered}
    assert set(filtered_by_ref) == {
        lease_ref_for_issue(101),
        lease_ref_for_issue(103),
    }
    assert filtered_by_ref[lease_ref_for_issue(103)].parse_error is not None


def test_lease_contracts_boundary_validation() -> None:
    assert parse_issue_number_from_lease_ref(123) is None  # type: ignore[arg-type]

    for bad_kwargs in (
        {"parent_issue_number": 0},
        {"parent_issue_number": True},
        {"claim_id": "   "},
        {"worker_id": ""},
        {"shared_contract": "  "},
        {"acquired_at": "2026-12-03T00:00:00"},
        {"acquired_at": "2026-12-03T00:00:00+09:00"},
        {"acquired_at": "not-a-date"},
    ):
        with pytest.raises(ValueError):
            _make_record(**bad_kwargs)

    rec = _make_record(shared_contract="contract-v1")
    assert rec.shared_contract == "contract-v1"
    with pytest.raises(ValueError):
        rec.is_expired(now=datetime(2026, 12, 3, 0, 0, 0))

    for bad_json in (
        123,
        "[]",
        json.dumps({**_make_record().to_json_dict(), "footprint": [123]}),
    ):
        with pytest.raises(ValueError):
            RemoteLeaseRecord.from_json_text(bad_json)  # type: ignore[arg-type]


def test_remote_lease_boundary_and_error_paths(tmp_path: Path) -> None:
    _, clone_a, _ = _init_bare_and_two_clones(tmp_path)

    # Renew on absent ref -> ALREADY_ABSENT
    rec = _make_record(issue_number=300, claim_id="claim-300")
    assert (
        renew_remote_lease(
            clone_a, issue_number=300, claim_id="claim-300", updated_record=rec
        ).status
        is LeaseOpStatus.ALREADY_ABSENT
    )

    # Mismatched args -> ValueError
    with pytest.raises(ValueError):
        renew_remote_lease(
            clone_a, issue_number=301, claim_id="claim-300", updated_record=rec
        )

    # Acquire then release with wrong expected_sha -> CONFLICT
    acq = acquire_remote_lease(clone_a, rec)
    assert acq.status is LeaseOpStatus.ACQUIRED
    mismatch = release_remote_lease(
        clone_a, issue_number=300, claim_id="claim-300", expected_sha="0" * 40
    )
    assert mismatch.status is LeaseOpStatus.CONFLICT

    # Corrupt lease ref -> FAILED on renew/release
    corrupt_sha = create_orphan_blob_commit(
        clone_a, filename=LEASE_BLOB_FILENAME, content="bad", message="bad"
    )
    assert (
        push_remote_ref_cas(
            clone_a,
            ref=lease_ref_for_issue(302),
            commit_sha=corrupt_sha,
            expected_sha=None,
        )[0]
        == "ok"
    )
    assert (
        renew_remote_lease(
            clone_a,
            issue_number=302,
            claim_id="claim-302",
            updated_record=_make_record(issue_number=302, claim_id="claim-302"),
        ).status
        is LeaseOpStatus.FAILED
    )

    # Non-issue ref under prefix is ignored by list_remote_leases
    assert (
        push_remote_ref_cas(
            clone_a,
            ref=f"{LEASE_REF_PREFIX}notes",
            commit_sha=corrupt_sha,
            expected_sha=None,
        )[0]
        == "ok"
    )
    entries = list_remote_leases(clone_a)
    assert all(parse_issue_number_from_lease_ref(e.ref) is not None for e in entries)


def test_concurrent_overlapping_acquire_one_wins_other_conflicts(
    tmp_path: Path,
) -> None:
    _, clone_a, clone_b = _init_bare_and_two_clones(tmp_path)

    for idx in range(5):
        barrier = threading.Barrier(2)
        issue_num = 2062 + idx

        def _acquire(
            clone: Path,
            claim_id: str,
            issue: int = issue_num,
            b: threading.Barrier = barrier,
        ) -> LeaseOpStatus:
            rec = _make_record(
                issue_number=issue, claim_id=claim_id, worker_id=claim_id
            )
            b.wait(timeout=5)
            return acquire_remote_lease(clone, rec).status

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_a = pool.submit(_acquire, clone_a, "claim-a")
            f_b = pool.submit(_acquire, clone_b, "claim-b")
            statuses = [f_a.result(timeout=10), f_b.result(timeout=10)]

        assert sorted(s.value for s in statuses) == sorted(
            [LeaseOpStatus.ACQUIRED.value, LeaseOpStatus.CONFLICT.value]
        )
