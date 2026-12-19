"""Crash-injection and E2E recovery tests for Issue #2572 remaining items."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from orchestune.dispatch.remote_lock import (
    acquire_dispatch_lock,
    collect_execution_identity,
    evaluate_holder_liveness,
    read_process_start_id,
)
from orchestune.dispatch.remote_lock_contracts import (
    DISPATCH_LOCK_SCHEMA_VERSION,
    DispatchLockRecord,
    DispatchLockStatus,
    ExecutionIdentity,
    format_utc_iso8601,
)
from orchestune.dispatch.semantic_review.cleanup import _settler
from orchestune.integrator.attempt_state import (
    HEAD_MOVED_ERROR,
    IDENTITY_MISMATCH_ERROR,
    OpenAttempt,
    classify_attempt_recovery,
    derive_successor_identity,
)
from orchestune.integrator.merged_recovery import (
    VerifiedMergedChild,
    reconcile_merged_attempts,
)
from orchestune.review.semantic_records import (
    IntegrationAttemptIdentity,
    SemanticOperationStatus,
    SemanticReviewPhase,
    SemanticReviewStateV1,
    is_operation_confirmed_settled,
)

_BASE_TIME = datetime(2026, 12, 19, 1, 0, 0, tzinfo=UTC)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _init_bare_and_clone(tmp_path: Path) -> Path:
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "--initial-branch=main")
    repo = tmp_path / "repo"
    _git(tmp_path, "clone", str(bare), str(repo))
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    _git(repo, "push", "-u", "origin", "main")
    return repo


# ---------------------------------------------------------------------------
# Area A: Real subprocess SIGKILL takeover
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.skipif(os.name == "nt", reason="SIGKILL /proc test is POSIX-only")
def test_sigkilled_holder_taken_over_before_ttl(tmp_path: Path) -> None:
    local = collect_execution_identity()
    if (
        local is None
        or not local.node_id
        or not local.boot_id
        or not local.pid_namespace
    ):
        pytest.skip("OS does not expose full Linux execution identity")

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        start_id = read_process_start_id(proc.pid)
        dead_ident = ExecutionIdentity(
            node_id=local.node_id,
            boot_id=local.boot_id,
            pid_namespace=local.pid_namespace,
            pid=proc.pid,
            process_start_id=start_id,
        )
        # While child is alive, takeover is forbidden.
        rec = DispatchLockRecord(
            schema_version=DISPATCH_LOCK_SCHEMA_VERSION,
            lock_id="child-lock",
            parent_issue_number=2572,
            holder_id="child",
            mode="single",
            acquired_at=format_utc_iso8601(_BASE_TIME),
            renewed_at=format_utc_iso8601(_BASE_TIME),
            expires_at=format_utc_iso8601(_BASE_TIME + timedelta(seconds=900)),
            ttl_seconds=900,
            scope="parent",
            execution_identity=dead_ident,
        )
        assert evaluate_holder_liveness(rec, local) == (False, "holder_alive")

        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)
        time.sleep(0.05)

        assert evaluate_holder_liveness(rec, local) == (True, "pid_gone")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    repo = _init_bare_and_clone(tmp_path)
    # Seed a lock held by the now-dead PID, then acquire from the live process.
    from orchestune.dispatch import remote_lock

    seed = remote_lock._push_acquire_candidate(
        repo,
        ref="refs/orchestune/dispatch-locks/parent-issue-2572",
        candidate=rec,
        expected_sha=None,
        current_now=_BASE_TIME,
        remote="origin",
    )
    assert seed.status is DispatchLockStatus.ACQUIRED

    taken = acquire_dispatch_lock(
        repo,
        parent_issue_number=2572,
        mode="single",
        lock_id="survivor-lock",
        now=_BASE_TIME + timedelta(seconds=5),
    )
    assert taken.status is DispatchLockStatus.ACQUIRED
    assert taken.commit_sha != seed.commit_sha


# ---------------------------------------------------------------------------
# Area B: Explicit terminal allowlist, recovery classification, successor ID
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (SemanticOperationStatus.COMPLETED, True),
        (SemanticOperationStatus.FAILED, True),
        (SemanticOperationStatus.RESERVED, False),
        (SemanticOperationStatus.DISPATCHING, False),
        (SemanticOperationStatus.RUNNING, False),
        (SemanticOperationStatus.INDETERMINATE, False),
        ("completed", False),
        ("unknown_future_status", False),
        (None, False),
    ],
)
def test_is_operation_confirmed_settled_allowlist(
    status: object, expected: bool
) -> None:
    assert is_operation_confirmed_settled(status) is expected


@pytest.mark.unit
def test_cleanup_settler_rejects_unknown_operation_status() -> None:
    identity = IntegrationAttemptIdentity.create(
        2572, "base123", [(10, "task-a", "sha-a")]
    )
    state = SemanticReviewStateV1(
        attempt_id=identity.attempt_id,
        parent_issue_number=2572,
        pr_number=2570,
        base_sha="base123",
        head_sha="head-1",
        child_sources=identity.child_sources,
        phase=SemanticReviewPhase.FIX_IN_PROGRESS,
        state_revision=2,
        round=1,
        operation_id="op-1",
        operation_status=SemanticOperationStatus.RUNNING,
    )
    settled_unknown = _settler(
        SimpleNamespace(),  # type: ignore[arg-type]
        Path("."),
        lambda *_a, **_kw: SimpleNamespace(status="unknown_status", error_code=None),
    )
    assert settled_unknown(state, 2570) is False

    settled_done = _settler(
        SimpleNamespace(),  # type: ignore[arg-type]
        Path("."),
        lambda *_a, **_kw: SimpleNamespace(
            status=SemanticOperationStatus.COMPLETED, error_code=None
        ),
    )
    assert settled_done(state, 2570) is True


@pytest.mark.unit
def test_classify_attempt_recovery_and_derive_successor() -> None:
    identity = IntegrationAttemptIdentity.create(
        2572, "base123", [(10, "task-a", "sha-a")]
    )
    active_state = SemanticReviewStateV1(
        attempt_id=identity.attempt_id,
        parent_issue_number=2572,
        pr_number=2570,
        base_sha="base123",
        head_sha="old-head",
        child_sources=identity.child_sources,
        phase=SemanticReviewPhase.REVIEW_PENDING,
        state_revision=1,
        round=1,
    )
    inv_state = SemanticReviewStateV1(
        attempt_id=identity.attempt_id,
        parent_issue_number=2572,
        pr_number=2570,
        base_sha="base123",
        head_sha="old-head",
        child_sources=identity.child_sources,
        phase=SemanticReviewPhase.INVALIDATED,
        state_revision=2,
        round=1,
    )
    assert (
        classify_attempt_recovery(
            OpenAttempt(2570, "b", "main", "h", state_error=HEAD_MOVED_ERROR)
        )
        == "head_moved"
    )
    assert (
        classify_attempt_recovery(
            OpenAttempt(2570, "b", "main", "h", state_error=IDENTITY_MISMATCH_ERROR)
        )
        == "identity_mismatch"
    )
    assert (
        classify_attempt_recovery(
            OpenAttempt(
                2570,
                "b",
                "main",
                "h",
                state=None,
                remote_ci_state=object(),  # type: ignore[arg-type]
            )
        )
        == "remote_ci_only"
    )
    assert (
        classify_attempt_recovery(OpenAttempt(2570, "b", "main", "h", state=inv_state))
        == "invalidated"
    )
    assert (
        classify_attempt_recovery(
            OpenAttempt(2570, "b", "main", "h", state=active_state)
        )
        == "active"
    )

    with pytest.raises(ValueError, match="INVALIDATED"):
        derive_successor_identity(
            active_state, observed_head_sha="new-head", reason="head_moved"
        )

    succ_1 = derive_successor_identity(
        inv_state, observed_head_sha="new-head", reason="head_moved"
    )
    succ_2 = derive_successor_identity(
        inv_state, observed_head_sha="new-head", reason="head_moved"
    )
    assert succ_1.attempt_id == succ_2.attempt_id
    assert succ_1.temp_branch == succ_2.temp_branch
    assert succ_1.attempt_id != identity.attempt_id


# ---------------------------------------------------------------------------
# Area C: Persistent fake Forge crash-injection matrix
# ---------------------------------------------------------------------------


class _PersistentLedgerFake:
    """Independent in-memory ledger supporting crash injection before/after writes."""

    def __init__(
        self,
        *,
        prs: list[SimpleNamespace],
        issues: dict[int, dict[str, Any]],
        reachable: set[str],
        crash_point: str | None = None,
    ) -> None:
        self.prs = prs
        self.issues = issues
        self.reachable = reachable
        self.crash_point = crash_point
        self.write_count = 0
        self._crashed = False

    def _maybe_crash(self, point: str) -> None:
        if self.crash_point == point and not self._crashed:
            self._crashed = True
            raise RuntimeError(f"injected crash at {point}")

    def list_merged_prs_for_base(self, base: str) -> list[SimpleNamespace]:
        return [pr for pr in self.prs if pr.base_ref == base]

    def is_merge_commit_reachable_from(self, oid: str, _base: str) -> bool:
        return oid in self.reachable

    def add_label(self, issue_number: int, label: str) -> None:
        self._maybe_crash(f"before_label:{issue_number}")
        self.issues[issue_number]["labels"].add(label)
        self.write_count += 1
        self._maybe_crash(f"after_label:{issue_number}")

    def close_issue(
        self, issue_number: int, _reason: str, *, comment: str = ""
    ) -> None:
        del comment
        self._maybe_crash(f"before_close:{issue_number}")
        self.issues[issue_number]["state"] = "CLOSED"
        self.write_count += 1
        self._maybe_crash(f"after_close:{issue_number}")

    def resolve_children(self, _pr: Any) -> list[VerifiedMergedChild]:
        return [
            VerifiedMergedChild(
                issue_number=num,
                subtask_id=data["subtask_id"],
                issue_state=data["state"],
                status_labels=frozenset(data["labels"]),
            )
            for num, data in sorted(self.issues.items())
        ]


def _make_ledger(crash_point: str | None = None) -> _PersistentLedgerFake:
    return _PersistentLedgerFake(
        prs=[
            SimpleNamespace(
                number=2570,
                base_ref="parent/issue-2516",
                merge_commit_sha="merge-sha-2570",
            )
        ],
        issues={
            101: {"subtask_id": "sub-1", "state": "OPEN", "labels": set()},
            102: {"subtask_id": "sub-2", "state": "CLOSED", "labels": set()},
        },
        reachable={"merge-sha-2570"},
        crash_point=crash_point,
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "crash_point",
    [
        None,
        "before_label:101",
        "after_label:101",
        "before_close:101",
        "after_close:101",
        "before_label:102",
        "after_label:102",
    ],
)
def test_merged_recovery_crash_injection_converges_and_is_idempotent(
    crash_point: str | None,
) -> None:
    fake = _make_ledger(crash_point=crash_point)
    if crash_point is not None and "label" in crash_point:
        crashed = reconcile_merged_attempts(
            fake,  # type: ignore[arg-type]
            "origin/parent/issue-2516",
            child_resolver=fake.resolve_children,
        )
        assert crashed.failed_label_issues
        if crash_point == "before_label:101":
            assert fake.issues[101]["state"] == "OPEN"
    elif crash_point is not None:
        with pytest.raises(RuntimeError, match="injected crash"):
            reconcile_merged_attempts(
                fake,  # type: ignore[arg-type]
                "origin/parent/issue-2516",
                child_resolver=fake.resolve_children,
            )

    # Fresh cycle converges to the exact same final state.
    res = reconcile_merged_attempts(
        fake,  # type: ignore[arg-type]
        "origin/parent/issue-2516",
        child_resolver=fake.resolve_children,
    )
    assert res.unverified_prs == ()
    assert res.failed_label_issues == ()
    assert fake.issues[101]["state"] == "CLOSED"
    assert "integration:included" in fake.issues[101]["labels"]
    assert fake.issues[102]["state"] == "CLOSED"
    assert "integration:included" in fake.issues[102]["labels"]

    # Re-running performs ZERO additional writes.
    writes_before = fake.write_count
    rerun = reconcile_merged_attempts(
        fake,  # type: ignore[arg-type]
        "origin/parent/issue-2516",
        child_resolver=fake.resolve_children,
    )
    assert rerun.changed is False
    assert fake.write_count == writes_before


@pytest.mark.unit
def test_merged_recovery_fail_closed_on_label_failure_and_unverified_merge() -> None:
    # Unreachable merge commit -> no writes, PR marked unverified.
    unreachable = _make_ledger()
    unreachable.reachable.clear()
    res_unreach = reconcile_merged_attempts(
        unreachable,  # type: ignore[arg-type]
        "parent/issue-2516",
        child_resolver=unreachable.resolve_children,
    )
    assert res_unreach.unverified_prs == (2570,)
    assert unreachable.write_count == 0

    # Empty child set -> no writes, PR marked unverified.
    empty = _make_ledger()
    res_empty = reconcile_merged_attempts(
        empty,  # type: ignore[arg-type]
        "parent/issue-2516",
        child_resolver=lambda _pr: [],
    )
    assert res_empty.unverified_prs == (2570,)
    assert empty.write_count == 0

    # Label write failure on issue 101 -> MUST NOT close issue 101.
    label_fail = _make_ledger()

    def _boom_label(issue_number: int, label: str) -> None:
        del label
        raise RuntimeError(f"label failed for {issue_number}")

    label_fail.add_label = _boom_label  # type: ignore[method-assign, assignment]
    res_fail = reconcile_merged_attempts(
        label_fail,  # type: ignore[arg-type]
        "parent/issue-2516",
        child_resolver=label_fail.resolve_children,
    )
    assert res_fail.failed_label_issues == (101, 102)
    assert label_fail.issues[101]["state"] == "OPEN"
    assert res_fail.closed_issues == ()
