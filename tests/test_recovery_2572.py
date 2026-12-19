"""Tests for Issue #2572 recovery paths (Areas A, B, C, and D)."""

from __future__ import annotations

import json
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from orchestune.dispatch.dispatcher import _integrator_entry_changed_state
from orchestune.dispatch.remote_lock import (
    acquire_dispatch_lock,
    evaluate_holder_liveness,
    release_dispatch_lock,
    renew_dispatch_lock,
)
from orchestune.dispatch.remote_lock_contracts import (
    DISPATCH_LOCK_SCHEMA_VERSION,
    DispatchLockRecord,
    DispatchLockStatus,
    ExecutionIdentity,
    format_utc_iso8601,
)
from orchestune.dispatch.semantic_review.postcycle import (
    SemanticReviewCycleRunner,
    _Attempt,
)
from orchestune.integrator import IntegrationStatus
from orchestune.integrator.attempt import restore_attempt, restore_attempt_for_recovery
from orchestune.integrator.attempt_state import (
    HEAD_MOVED_ERROR,
    IDENTITY_MISMATCH_ERROR,
    PR_PARENT_MISMATCH_ERROR,
    classify_binding_error,
)
from orchestune.integrator.step_preflight import verify_already_integrated
from orchestune.parent_status import (
    AttemptRollup,
    AttemptView,
    EvidenceState,
    _review_actions,
)
from orchestune.review.semantic_gate import SemanticTransitionDecision
from orchestune.review.semantic_records import (
    IntegrationAttemptIdentity,
    SemanticReviewPhase,
    SemanticReviewStateV1,
    compute_invalidation_key,
    format_semantic_review_state_marker,
)

_BASE_TIME = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)


def _identity(**overrides: object) -> ExecutionIdentity:
    defaults: dict[str, object] = {
        "node_id": "node-abc",
        "boot_id": "boot-111",
        "pid_namespace": "pid:[4026531836]",
        "pid": 12345,
        "process_start_id": "98765",
    }
    defaults.update(overrides)
    return ExecutionIdentity(**defaults)  # type: ignore[arg-type]


def _lock_record(**overrides: object) -> DispatchLockRecord:
    defaults: dict[str, object] = {
        "schema_version": DISPATCH_LOCK_SCHEMA_VERSION,
        "lock_id": "lock-1",
        "parent_issue_number": 2572,
        "holder_id": "holder-1",
        "mode": "single",
        "acquired_at": format_utc_iso8601(_BASE_TIME),
        "renewed_at": format_utc_iso8601(_BASE_TIME),
        "expires_at": format_utc_iso8601(_BASE_TIME + timedelta(seconds=900)),
        "ttl_seconds": 900,
        "scope": "parent",
        "execution_identity": _identity(),
    }
    defaults.update(overrides)
    return DispatchLockRecord(**defaults)  # type: ignore[arg-type]


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _init_bare_and_two_clones(tmp_path: Path) -> tuple[Path, Path]:
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "--initial-branch=main")
    repo_a = tmp_path / "repo_a"
    _git(tmp_path, "clone", str(bare), str(repo_a))
    _git(repo_a, "config", "user.email", "test@example.com")
    _git(repo_a, "config", "user.name", "Test User")
    (repo_a / "README.md").write_text("init\n", encoding="utf-8")
    _git(repo_a, "add", "README.md")
    _git(repo_a, "commit", "-m", "init")
    _git(repo_a, "push", "-u", "origin", "main")
    repo_b = tmp_path / "repo_b"
    _git(tmp_path, "clone", str(bare), str(repo_b))
    _git(repo_b, "config", "user.email", "test@example.com")
    _git(repo_b, "config", "user.name", "Test User")
    return repo_a, repo_b


# ---------------------------------------------------------------------------
# Area A: Dispatch lock early takeover
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_execution_identity_json_and_renewal_preservation() -> None:
    rec = _lock_record()
    parsed = DispatchLockRecord.from_json_text(rec.to_canonical_json())
    assert parsed.execution_identity == rec.execution_identity

    renewed = rec.with_renewal(now=_BASE_TIME + timedelta(seconds=120))
    assert renewed.execution_identity == rec.execution_identity

    legacy_dict = rec.to_json_dict()
    legacy_dict.pop("execution_identity")
    legacy = DispatchLockRecord.from_json_text(json.dumps(legacy_dict))
    assert legacy.execution_identity is None
    assert "execution_identity" not in legacy.to_json_dict()

    with pytest.raises(ValueError, match="unknown execution_identity keys"):
        ExecutionIdentity.from_json_dict({"node_id": "n1", "extra": "x"})
    with pytest.raises(ValueError, match="execution_identity.pid"):
        ExecutionIdentity(pid=0)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("holder_id", "local_id", "alive", "current_start", "expected"),
    [
        (_identity(), _identity(), False, None, (True, "pid_gone")),
        (_identity(), _identity(), True, "99999", (True, "pid_reused")),
        (
            _identity(boot_id="boot-old"),
            _identity(boot_id="boot-new"),
            True,
            "98765",
            (True, "node_rebooted"),
        ),
        (_identity(), _identity(), True, "98765", (False, "holder_alive")),
        (_identity(), _identity(), True, None, (False, "start_id_unreadable")),
        (
            _identity(node_id="node-a"),
            _identity(node_id="node-b"),
            False,
            None,
            (False, "different_node"),
        ),
        (
            _identity(pid_namespace="pid:[1]"),
            _identity(pid_namespace="pid:[2]"),
            False,
            None,
            (False, "different_pid_namespace"),
        ),
        (None, _identity(), False, None, (False, "missing_execution_identity")),
        (_identity(), None, False, None, (False, "missing_execution_identity")),
    ],
)
def test_evaluate_holder_liveness_matrix(
    holder_id: ExecutionIdentity | None,
    local_id: ExecutionIdentity | None,
    alive: bool,
    current_start: str | None,
    expected: tuple[bool, str],
) -> None:
    rec = _lock_record(execution_identity=holder_id)
    result = evaluate_holder_liveness(
        rec,
        local_id,
        is_pid_alive=lambda _pid: alive,
        read_start_id=lambda _pid: current_start,
    )
    assert result == expected


@pytest.mark.integration
def test_acquire_takeover_dead_holder_cas_and_old_owner_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from orchestune.dispatch import remote_lock

    repo_a, repo_b = _init_bare_and_two_clones(tmp_path)
    ident = _identity()
    monkeypatch.setattr(remote_lock, "collect_execution_identity", lambda: ident)
    monkeypatch.setattr(
        remote_lock, "read_process_start_id", lambda _pid: ident.process_start_id
    )
    first = acquire_dispatch_lock(
        repo_a,
        parent_issue_number=2572,
        mode="single",
        lock_id="lock-old",
        now=_BASE_TIME,
    )
    assert first.status is DispatchLockStatus.ACQUIRED
    assert first.record is not None and first.commit_sha is not None

    # Live holder blocks takeover before TTL expiry.
    monkeypatch.setattr(remote_lock.os, "kill", lambda _pid, _sig: None)
    contend = acquire_dispatch_lock(
        repo_b,
        parent_issue_number=2572,
        mode="single",
        lock_id="lock-blocked",
        now=_BASE_TIME + timedelta(seconds=10),
    )
    assert contend.status is DispatchLockStatus.CONFLICT

    # Dead holder allows atomic CAS takeover before TTL expiry.
    def _dead(_pid: int, _sig: int) -> None:
        raise ProcessLookupError(_pid, "dead")

    monkeypatch.setattr(remote_lock.os, "kill", _dead)
    taken = acquire_dispatch_lock(
        repo_b,
        parent_issue_number=2572,
        mode="single",
        lock_id="lock-new",
        now=_BASE_TIME + timedelta(seconds=10),
    )
    assert taken.status is DispatchLockStatus.ACQUIRED
    assert taken.commit_sha != first.commit_sha

    # Old holder renew/release cannot touch the new lock.
    old_renew = renew_dispatch_lock(
        repo_a,
        held_record=first.record,
        held_sha=first.commit_sha,
        now=_BASE_TIME + timedelta(seconds=20),
    )
    assert old_renew.status is DispatchLockStatus.OWNER_MISMATCH
    old_release = release_dispatch_lock(
        repo_a,
        parent_issue_number=2572,
        lock_id=first.record.lock_id,
        held_sha=first.commit_sha,
    )
    assert old_release.status is DispatchLockStatus.OWNER_MISMATCH


@pytest.mark.integration
def test_concurrent_dead_holder_takeover_single_winner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from orchestune.dispatch import remote_lock

    repo_a, repo_b = _init_bare_and_two_clones(tmp_path)
    ident = _identity()
    monkeypatch.setattr(remote_lock, "collect_execution_identity", lambda: ident)

    def _dead(_pid: int, _sig: int) -> None:
        raise ProcessLookupError(_pid, "dead")

    monkeypatch.setattr(remote_lock.os, "kill", _dead)
    first = acquire_dispatch_lock(
        repo_a,
        parent_issue_number=2572,
        mode="single",
        lock_id="lock-dead",
        now=_BASE_TIME,
    )
    assert first.status is DispatchLockStatus.ACQUIRED

    barrier = threading.Barrier(2)

    def _attempt(repo: Path, lock_id: str) -> DispatchLockStatus:
        barrier.wait()
        res = acquire_dispatch_lock(
            repo,
            parent_issue_number=2572,
            mode="single",
            lock_id=lock_id,
            now=_BASE_TIME + timedelta(seconds=5),
        )
        return res.status

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_attempt, repo_a, "winner-a")
        f2 = pool.submit(_attempt, repo_b, "winner-b")
        statuses = sorted([f1.result().value, f2.result().value])

    assert statuses == [
        DispatchLockStatus.ACQUIRED.value,
        DispatchLockStatus.CONFLICT.value,
    ]


# ---------------------------------------------------------------------------
# Area B: Trusted invalidation & successor attempt identity
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_successor_identity_deterministic_and_distinct() -> None:
    base = IntegrationAttemptIdentity.create(2572, "base123", [(10, "task-a", "sha-a")])
    same_base = IntegrationAttemptIdentity.create(
        2572, "base123", [(10, "task-a", "sha-a")], predecessor_invalidation_key=None
    )
    assert same_base.attempt_id == base.attempt_id
    assert same_base.temp_branch == base.temp_branch

    inv_key = compute_invalidation_key(
        attempt_id=base.attempt_id,
        pr_number=2570,
        old_head_sha="old-sha",
        observed_head_sha="new-sha",
        state_revision=2,
        reason="head_moved",
    )
    succ_1 = IntegrationAttemptIdentity.create(
        2572,
        "base123",
        [(10, "task-a", "sha-a")],
        predecessor_invalidation_key=inv_key,
    )
    succ_2 = IntegrationAttemptIdentity.create(
        2572,
        "base123",
        [(10, "task-a", "sha-a")],
        predecessor_invalidation_key=inv_key,
    )
    assert succ_1.attempt_id == succ_2.attempt_id
    assert succ_1.temp_branch == succ_2.temp_branch
    assert succ_1.attempt_id != base.attempt_id
    assert succ_1.temp_branch != base.temp_branch


@pytest.mark.unit
def test_classify_binding_error_and_recovery_restore() -> None:
    assert classify_binding_error(None) is None
    assert classify_binding_error(HEAD_MOVED_ERROR) == "head_moved"
    assert classify_binding_error(IDENTITY_MISMATCH_ERROR) == "identity_mismatch"
    assert classify_binding_error(PR_PARENT_MISMATCH_ERROR) == "pr_parent_mismatch"
    assert classify_binding_error("unexpected") == "other"

    identity = IntegrationAttemptIdentity.create(
        2572, "base123", [(10, "task-a", "sha-a")]
    )
    state = SemanticReviewStateV1(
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
    marker = format_semantic_review_state_marker(state)
    comment = {"body": marker, "user": {"login": "bot-user"}, "author": "bot-user"}
    forge = MagicMock()
    forge.list_comments.return_value = [comment]
    forge.get_authenticated_user.return_value = "bot-user"
    trust = SimpleNamespace(
        get_self_identity=lambda: "bot-user",
        get_trusted_collaborators=lambda: frozenset(),
        extract_author=lambda c: c["author"],
        get_comment_author=lambda c: c["author"],
        is_trusted_author=lambda author, _trusted: author == "bot-user",
    )
    pr_moved = SimpleNamespace(
        number=2570,
        head_ref=identity.temp_branch,
        base_ref="parent/issue-2572",
        head_sha="new-head",
    )

    # Normal restore MUST stay fail-closed.
    normal = restore_attempt(forge, trust, 2572, pr_moved)  # type: ignore[arg-type]
    assert normal.state is None
    assert normal.state_error == HEAD_MOVED_ERROR

    # Recovery-only restore surfaces the trusted prior state only for head_moved.
    attempt, recovered, kind = restore_attempt_for_recovery(
        forge,
        trust,  # type: ignore[arg-type]
        2572,
        pr_moved,
    )
    assert attempt.state is None
    assert kind == "head_moved"
    assert recovered == state

    # Wrong branch/identity MUST NOT recover prior state.
    pr_wrong_branch = SimpleNamespace(
        number=2570,
        head_ref="integration/temp-parent-issue-2572-deadbeefdead",
        base_ref="parent/issue-2572",
        head_sha="new-head",
    )
    _, recovered_bad, kind_bad = restore_attempt_for_recovery(
        forge,
        trust,  # type: ignore[arg-type]
        2572,
        pr_wrong_branch,
    )
    assert recovered_bad is None
    assert kind_bad == "identity_mismatch"


@pytest.mark.unit
def test_postcycle_apply_saves_invalidated_before_cleanup_and_stops_on_save_crash() -> (
    None
):
    identity = IntegrationAttemptIdentity.create(
        2572, "base123", [(10, "task-a", "sha-a")]
    )
    prior = SemanticReviewStateV1(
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
    invalidated = SemanticReviewStateV1(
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
    order: list[str] = []

    def _record_save(
        _ctx: _Attempt, st: SemanticReviewStateV1
    ) -> SemanticReviewStateV1:
        order.append("save")
        return st

    runner = object.__new__(SemanticReviewCycleRunner)
    runner._root = Path(".")
    runner._lease = SimpleNamespace(revalidate=lambda _ctx: order.append("revalidate"))  # type: ignore[assignment]
    runner._claims = SimpleNamespace(  # type: ignore[assignment]
        delete_fix_branches=lambda _root, _aid: order.append("delete_fix_branches")
    )
    runner._effects = SimpleNamespace(  # type: ignore[assignment]
        save=_record_save,
        cleanup_fix_worktree=lambda _op, _h: order.append("cleanup_fix_worktree"),
    )

    ctx = SimpleNamespace(
        state=prior,
        pr=SimpleNamespace(pr_number=2570),
        read_context=None,
    )
    decision = SemanticTransitionDecision(
        next_phase=SemanticReviewPhase.INVALIDATED,
        next_round=1,
        next_fix_retries=0,
        next_state=invalidated,
        reason="head_moved",
        requires_review_trigger=False,
        requires_fix_dispatch=False,
    )
    SemanticReviewCycleRunner._apply(runner, ctx, decision)  # type: ignore[arg-type]
    assert order == [
        "save",
        "revalidate",
        "delete_fix_branches",
        "cleanup_fix_worktree",
    ]

    # Crash during save MUST NOT delete fix branches or worktree.
    crash_order: list[str] = []

    def _boom(_ctx: _Attempt, _st: SemanticReviewStateV1) -> SemanticReviewStateV1:
        crash_order.append("save_boom")
        raise RuntimeError("simulated crash during INVALIDATED save")

    runner._effects = SimpleNamespace(  # type: ignore[assignment]
        save=_boom,
        cleanup_fix_worktree=lambda _op, _h: crash_order.append("cleanup_fix_worktree"),
    )
    runner._claims = SimpleNamespace(  # type: ignore[assignment]
        delete_fix_branches=lambda _root, _aid: crash_order.append(
            "delete_fix_branches"
        )
    )
    with pytest.raises(RuntimeError, match="simulated crash"):
        SemanticReviewCycleRunner._apply(runner, ctx, decision)  # type: ignore[arg-type]
    assert crash_order == ["save_boom"]


# ---------------------------------------------------------------------------
# Area C: Post-manual-merge ledger convergence
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_verify_already_integrated_rejects_empty_merged_tasks() -> None:
    ctx = SimpleNamespace(
        base_branch="origin/parent/issue-2572",
        active_done_tasks=[],
        merged_tasks=[],
        task_merge_receipts={},
        forge=MagicMock(),
    )
    assert verify_already_integrated(ctx) is False  # type: ignore[arg-type]


@pytest.mark.unit
def test_dispatcher_detects_merged_recovery_mutation_keys() -> None:
    assert (
        _integrator_entry_changed_state(
            {
                "status": IntegrationStatus.NO_DONE_TASKS,
                "recovered_merged_children": [101],
            }
        )
        is True
    )
    assert (
        _integrator_entry_changed_state(
            {
                "status": IntegrationStatus.NO_DONE_TASKS,
                "merged_recovery_changed": True,
            }
        )
        is True
    )
    assert (
        _integrator_entry_changed_state({"status": IntegrationStatus.NO_DONE_TASKS})
        is False
    )


# ---------------------------------------------------------------------------
# Area D: Read-only diagnostics
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_review_actions_include_attempt_sha_and_stop_reason() -> None:
    view = AttemptView(
        pr_number=2570,
        phase=None,
        state_error=HEAD_MOVED_ERROR,
        escalation_reason=None,
        needs_attention=True,
        head_sha="abcdef0123456789",
        attempt_id="1234567890abcdef",
    )
    rollup = AttemptRollup(views=(view,), evidence=EvidenceState.CURRENT, note=None)
    actions = _review_actions(rollup)
    assert len(actions) == 1
    assert "PR #2570" in actions[0].description
    assert "attempt=1234567890ab" in actions[0].description
    assert "sha=abcdef012345" in actions[0].description
    assert HEAD_MOVED_ERROR in actions[0].description
