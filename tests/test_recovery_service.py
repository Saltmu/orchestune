"""Operator recovery retains real worktrees and unrelated durable state."""

import json
import os
from dataclasses import replace

import pytest

from orchestune.infra.process_utils import run_state_lock
from orchestune.ledger.run_state import (
    TaskReclaimRecord,
    load_run_state_readonly,
    save_run_state,
)
from orchestune.recovery.contracts import RecoveryRequest
from orchestune.recovery.service import recover_claim
from orchestune.worktree_ops.claim_marker import claim_marker_path
from tests.dispatch_test_support import replace_flat

pytest_plugins = ["tests.test_local_claim_identity"]


@pytest.mark.parametrize("target_exists", [False, True])
def test_cross_vm_claim_release(local_claim, target_exists):
    workspace, active, worktree = local_claim
    missing = worktree / "missing-parent" / "worktree"
    target = worktree if target_exists else missing
    recorded_id = "/previous-vm/repository/.git"
    state = load_run_state_readonly(workspace.run_state_path)
    state.active_worktrees["7"] = replace_flat(
        active, repository_id=recorded_id, worktree_path=str(target)
    )
    with run_state_lock(workspace.lock_path):
        save_run_state(state, workspace.run_state_path)

    before = workspace.run_state_path.read_bytes()
    cwd = workspace.repository_root
    assert (
        recover_claim(RecoveryRequest(7), cwd=cwd).reason
        == "repository identity differs"
    )
    request = RecoveryRequest(
        7, claim_id=active.claim.claim_id, reason="VM moved", allow_repo_mismatch=True
    )
    preview = recover_claim(request, cwd=cwd)
    assert workspace.run_state_path.read_bytes() == before
    result = recover_claim(replace(request, apply=True), cwd=cwd)
    if target_exists:
        assert preview.action == result.action == "held"
        assert (
            result.reason
            == "repository identity differs and worktree exists; refusing to release"
        )
        assert workspace.run_state_path.read_bytes() == before
        assert target.is_dir()
    else:
        assert preview.action == "would_release"
        assert result.action == "released"
        assert result.diagnostics["repository_identity_mismatch"] is True
        assert result.diagnostics["recorded_repository_id"] == recorded_id
        assert result.diagnostics["worktree_action"] == "retain"
        assert not target.parent.exists()
        assert recover_claim(request, cwd=cwd).action == "already_released"


@pytest.mark.parametrize(
    ("values", "reason"),
    [
        ({"pid": os.getpid()}, "agent is still running"),
        ({"launch_phase": "unknown"}, "launch status is uncertain or external"),
        ({"external_id": "run"}, "launch status is uncertain or external"),
        ({"completion_id": "pending"}, "completion publication is unfinished"),
    ],
)
def test_cross_vm_release_still_checks_lifecycle(local_claim, values, reason):
    workspace, active, worktree = local_claim
    state = load_run_state_readonly(workspace.run_state_path)
    state.active_worktrees["7"] = replace_flat(
        active,
        repository_id="/previous-vm/repository/.git",
        worktree_path=str(worktree / "missing-parent" / "worktree"),
        **values,
    )
    with run_state_lock(workspace.lock_path):
        save_run_state(state, workspace.run_state_path)
    before = workspace.run_state_path.read_bytes()
    result = recover_claim(
        RecoveryRequest(
            7, active.claim.claim_id, "VM moved", apply=True, allow_repo_mismatch=True
        ),
        cwd=workspace.repository_root,
    )
    assert result.action == "held"
    assert reason in result.reason
    assert workspace.run_state_path.read_bytes() == before


def test_preview_release_and_replay_preserve_work(local_claim):
    from orchestune.recovery.contracts import RecoveryRequest
    from orchestune.recovery.service import recover_claim

    workspace, active, worktree = local_claim
    (worktree / "file").write_text("unsaved work")
    state = load_run_state_readonly(workspace.run_state_path)
    state.active_worktrees["8"] = replace_flat(active, issue_number=8, claim_id="other")
    state.task_reclaim_counts[7] = TaskReclaimRecord()
    with run_state_lock(workspace.lock_path):
        save_run_state(state, workspace.run_state_path)
    before = workspace.run_state_path.read_bytes()
    preview = recover_claim(RecoveryRequest(7), cwd=workspace.repository_root)
    assert preview.success and preview.action == "would_release"
    assert workspace.run_state_path.read_bytes() == before
    request = RecoveryRequest(
        7, claim_id=active.claim.claim_id, reason="worker stopped", apply=True
    )
    result = recover_claim(request, cwd=workspace.repository_root)
    assert result.success and result.action == "released"
    state = load_run_state_readonly(workspace.run_state_path)
    assert "7" not in state.active_worktrees and "8" in state.active_worktrees
    assert 7 in state.task_reclaim_counts
    assert state.recovery_receipts
    assert (worktree / "file").read_text() == "unsaved work"
    assert (
        recover_claim(request, cwd=workspace.repository_root).action
        == "already_released"
    )


def test_replay_reports_release_origin_and_worktree_state(local_claim):
    import shutil

    from orchestune.recovery.contracts import RecoveryRequest
    from orchestune.recovery.service import recover_claim

    workspace, active, worktree = local_claim
    request = RecoveryRequest(
        7, claim_id=active.claim.claim_id, reason="worker stopped", apply=True
    )
    assert recover_claim(request, cwd=workspace.repository_root).action == "released"
    replay = recover_claim(request, cwd=workspace.repository_root)
    assert replay.action == "already_released"
    diagnostics = replay.diagnostics
    assert diagnostics["release_operation"] == "release"
    assert diagnostics["release_reason"] == "worker stopped"
    assert diagnostics["released_at"]
    assert diagnostics["worktree"] == str(worktree)
    assert diagnostics["worktree_action"] == "retain"
    assert diagnostics["worktree_status"] in ("clean", "dirty")
    shutil.rmtree(worktree)
    gone = recover_claim(request, cwd=workspace.repository_root)
    assert gone.action == "already_released"
    assert gone.diagnostics["worktree_status"] == "absent"


def test_replay_reports_closed_target_release_reason(local_claim):
    from orchestune.recovery.contracts import RecoveryRequest
    from orchestune.recovery.service import recover_claim

    workspace, active, _worktree = local_claim
    request = RecoveryRequest(
        7,
        claim_id=active.claim.claim_id,
        reason="closed-target:CLOSED",
        apply=True,
    )
    assert recover_claim(request, cwd=workspace.repository_root).success
    replay = recover_claim(request, cwd=workspace.repository_root)
    assert replay.action == "already_released"
    assert replay.diagnostics["release_reason"] == "closed-target:CLOSED"


def test_changed_generation_and_live_process_hold(local_claim):
    from orchestune.recovery.contracts import RecoveryRequest
    from orchestune.recovery.service import recover_claim

    workspace, active, worktree = local_claim
    request = RecoveryRequest(
        7, claim_id="old-generation", reason="stopped", apply=True
    )
    assert not recover_claim(request, cwd=workspace.repository_root).success
    active.launch = replace(active.launch, pid=os.getpid())
    state = load_run_state_readonly(workspace.run_state_path)
    state.active_worktrees["7"] = active
    with run_state_lock(workspace.lock_path):
        save_run_state(state, workspace.run_state_path)
    request = replace(request, claim_id=active.claim.claim_id)
    assert not recover_claim(request, cwd=workspace.repository_root).success


def test_missing_marker_can_be_restored_or_released(local_claim):
    from orchestune.recovery.contracts import RecoveryRequest
    from orchestune.recovery.service import recover_claim

    workspace, active, worktree = local_claim
    claim_marker_path(worktree).unlink()
    request = RecoveryRequest(
        7,
        claim_id=active.claim.claim_id,
        reason="missing marker",
        apply=True,
        restore_marker=True,
    )
    assert (
        recover_claim(request, cwd=workspace.repository_root).action
        == "marker_restored"
    )
    assert claim_marker_path(worktree).exists()


def test_pending_publication_is_held(local_claim):
    from orchestune.recovery.contracts import RecoveryRequest
    from orchestune.recovery.service import recover_claim

    workspace, active, _ = local_claim
    state = load_run_state_readonly(workspace.run_state_path)
    state.active_worktrees["7"].completion = replace(
        state.active_worktrees["7"].completion, completion_id="pending"
    )
    with run_state_lock(workspace.lock_path):
        save_run_state(state, workspace.run_state_path)
    result = recover_claim(
        RecoveryRequest(
            7, claim_id=active.claim.claim_id, reason="stopped", apply=True
        ),
        cwd=workspace.repository_root,
    )
    assert not result.success and "completion" in result.reason


def test_atomic_release_preserves_extensions_and_retries(local_claim, monkeypatch):
    from orchestune.recovery import service
    from orchestune.recovery.contracts import RecoveryRequest

    workspace, active, _ = local_claim
    raw = json.loads(workspace.run_state_path.read_text())
    raw["operator_extension"] = {"opaque": [1, 2, 3]}
    workspace.run_state_path.write_text(json.dumps(raw))
    before = workspace.run_state_path.read_bytes()
    request = RecoveryRequest(
        7, claim_id=active.claim.claim_id, reason="stopped", apply=True
    )
    write = service.write_json_atomic
    monkeypatch.setattr(
        service,
        "write_json_atomic",
        lambda *_: (_ for _ in ()).throw(OSError("disk full")),
    )
    assert not service.recover_claim(request, cwd=workspace.repository_root).success
    assert workspace.run_state_path.read_bytes() == before
    monkeypatch.setattr(service, "write_json_atomic", write)
    assert service.recover_claim(request, cwd=workspace.repository_root).success
    assert (
        json.loads(workspace.run_state_path.read_text())["operator_extension"]
        == raw["operator_extension"]
    )


def test_dispatch_release_and_old_preview_hold(local_claim):
    from orchestune.ledger.run_state import claim_was_released
    from orchestune.recovery.contracts import RecoveryRequest
    from orchestune.recovery.service import recover_claim

    workspace, active, _ = local_claim
    active.claim = replace(active.claim, owner_kind="dispatch")
    state = load_run_state_readonly(workspace.run_state_path)
    state.active_worktrees["7"] = active
    with run_state_lock(workspace.lock_path):
        save_run_state(state, workspace.run_state_path)
    assert recover_claim(RecoveryRequest(7), cwd=workspace.repository_root).success
    request = RecoveryRequest(
        7, claim_id=active.claim.claim_id, reason="stopped", apply=True
    )
    assert recover_claim(request, cwd=workspace.repository_root).success
    state = load_run_state_readonly(workspace.run_state_path)
    assert claim_was_released(state, 7, active.claim.claim_id)
    state.active_worktrees["7"] = replace_flat(active, claim_id="new-generation")
    with run_state_lock(workspace.lock_path):
        save_run_state(state, workspace.run_state_path)
    assert not recover_claim(request, cwd=workspace.repository_root).success


def test_unprepared_claim_reports_no_worktree(local_claim):
    from orchestune.recovery.contracts import RecoveryRequest
    from orchestune.recovery.service import recover_claim

    workspace, active, _ = local_claim
    state = load_run_state_readonly(workspace.run_state_path)
    state.active_worktrees["7"] = replace_flat(
        active, worktree_path="", claim_stage="reserved"
    )
    with run_state_lock(workspace.lock_path):
        save_run_state(state, workspace.run_state_path)
    result = recover_claim(RecoveryRequest(7), cwd=workspace.repository_root)
    assert result.success
    assert result.diagnostics["worktree_status"] == "absent"


def test_release_receipt_keeps_the_flat_active_snapshot_shape(local_claim):
    """The persisted receipt stays the pre-cutover flat ``asdict`` shape."""
    from orchestune.ledger.active_codec import _ACTIVE_FIELD_NAMES
    from orchestune.ledger.recovery_receipts import legacy_active_snapshot

    _, active, _ = local_claim

    snapshot = legacy_active_snapshot(active)

    # #1270: launch attribution is omitted while null, like before its introduction.
    attribution = {
        "launch_target",
        "launch_log_path",
        "launch_log_offset",
        "adopted_pr_number",
        "adopted_pr_head_sha",
    }
    assert tuple(snapshot) == tuple(
        name for name in _ACTIVE_FIELD_NAMES if name not in attribution
    )
    assert snapshot["completion_policy_config"] is None
    assert snapshot["claim_id"] == active.claim.claim_id
    assert snapshot["declared_footprint"] == list(active.core.declared_footprint)


def test_missing_active_claim_points_to_orphan_adoption(local_claim):
    from orchestune.recovery.contracts import RecoveryRequest
    from orchestune.recovery.service import recover_claim

    workspace, _, _ = local_claim
    state = load_run_state_readonly(workspace.run_state_path)
    state.active_worktrees.pop("7")
    with run_state_lock(workspace.lock_path):
        save_run_state(state, workspace.run_state_path)
    result = recover_claim(RecoveryRequest(7), cwd=workspace.repository_root)
    assert not result.success
    assert "orchestune claim 7 --adopt-pr <PR>" in result.reason


def test_replay_marks_unreadable_release_receipt(local_claim):
    from orchestune.recovery.contracts import RecoveryRequest
    from orchestune.recovery.service import recover_claim

    workspace, active, _worktree = local_claim
    request = RecoveryRequest(
        7, claim_id=active.claim.claim_id, reason="worker stopped", apply=True
    )
    assert recover_claim(request, cwd=workspace.repository_root).success
    raw = json.loads(workspace.run_state_path.read_text(encoding="utf-8"))
    (receipt_key,) = (
        key for key in raw["recovery_receipts"] if key.endswith("::release")
    )
    raw["recovery_receipts"][receipt_key]["active"] = {"damaged": True}
    workspace.run_state_path.write_text(json.dumps(raw), encoding="utf-8")
    replay = recover_claim(request, cwd=workspace.repository_root)
    assert replay.action == "already_released"
    assert replay.diagnostics == {"release_reason": "unreadable"}


def test_replay_resolves_relative_receipt_path_from_ledger(local_claim):
    import os

    from orchestune.recovery.contracts import RecoveryRequest
    from orchestune.recovery.service import recover_claim

    workspace, active, worktree = local_claim
    request = RecoveryRequest(
        7, claim_id=active.claim.claim_id, reason="worker stopped", apply=True
    )
    assert recover_claim(request, cwd=workspace.repository_root).success
    raw = json.loads(workspace.run_state_path.read_text(encoding="utf-8"))
    (receipt_key,) = (
        key for key in raw["recovery_receipts"] if key.endswith("::release")
    )
    relative = os.path.relpath(worktree, workspace.run_state_path.parent)
    raw["recovery_receipts"][receipt_key]["active"]["worktree_path"] = relative
    workspace.run_state_path.write_text(json.dumps(raw), encoding="utf-8")
    replay = recover_claim(request, cwd=workspace.repository_root)
    assert replay.diagnostics["worktree"] == relative
    assert replay.diagnostics["worktree_status"] in ("clean", "dirty")


def _setup_abandoned_repo(tmp_path):
    import subprocess

    from orchestune.claim.workspace import resolve_claim_workspace
    from orchestune.ledger.run_state import RunState, save_run_state

    repo = tmp_path / "repo"
    remote = tmp_path / "remote.git"
    subprocess.run(
        ["git", "init", "--bare", str(remote)], check=True, capture_output=True
    )
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=repo, check=True
    )
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "remote", "add", "origin", str(remote)], cwd=repo, check=True
    )
    subprocess.run(
        ["git", "push", "-u", "origin", "main"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    state_file = repo / ".orchestune" / "run_state.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    ws = resolve_claim_workspace(repo, explicit_state_path=state_file)
    save_run_state(RunState(active_worktrees={}), state_file)
    return ws, repo, remote, state_file


def test_release_abandoned_in_progress_preview_and_apply(tmp_path):
    from orchestune.labels import StatusLabel
    from orchestune.recovery.contracts import RecoveryRequest
    from orchestune.recovery.service import recover_claim
    from tests.conftest import FakeForge, make_issue

    _ws, repo, _remote, state_file = _setup_abandoned_repo(tmp_path)
    forge = FakeForge()
    forge.issues[2025] = make_issue(2025, labels=(StatusLabel.IN_PROGRESS,))

    preview = recover_claim(
        RecoveryRequest(
            2025,
            release_abandoned_in_progress=True,
            state_path=state_file,
        ),
        cwd=repo,
        forge=forge,
    )
    assert preview.success is True
    assert preview.action == "preview_release_abandoned_in_progress"
    assert preview.diagnostics["target_label"] == "status:queued"
    assert preview.diagnostics["checks"] == {
        "local_active_claim": "none",
        "local_worktrees": 0,
        "open_prs": 0,
        "remote_task_branches": 0,
    }
    assert list(forge.get_issue_labels(2025)) == [StatusLabel.IN_PROGRESS]
    assert forge.comments == {}

    applied = recover_claim(
        RecoveryRequest(
            2025,
            reason="other session vanished",
            apply=True,
            release_abandoned_in_progress=True,
            target_status="blocked-human-review",
            state_path=state_file,
        ),
        cwd=repo,
        forge=forge,
    )
    assert applied.success is True
    assert applied.action == "released_abandoned_in_progress"
    assert list(forge.get_issue_labels(2025)) == [StatusLabel.BLOCKED_HUMAN_REVIEW]
    assert len(forge.comments[2025]) == 1
    comment = forge.comments[2025][0]["body"]
    assert "<!-- orchestune:abandoned-in-progress-recovery -->" in comment
    assert "other session vanished" in comment
    assert "status:blocked-human-review" in comment


def test_release_abandoned_in_progress_holds_on_local_claim_or_reservation(tmp_path):
    from orchestune.labels import StatusLabel
    from orchestune.ledger.completion_records import CompletionReservation
    from orchestune.ledger.run_state import RunState, save_run_state
    from orchestune.recovery.contracts import RecoveryRequest
    from orchestune.recovery.service import recover_claim
    from tests.conftest import FakeForge, make_issue
    from tests.dispatch_test_support import make_test_active_worktree

    ws, repo, _remote, state_file = _setup_abandoned_repo(tmp_path)
    forge = FakeForge()
    forge.issues[2025] = make_issue(2025, labels=(StatusLabel.IN_PROGRESS,))

    active = make_test_active_worktree(
        issue_number=2025,
        claim_id="claim-2025",
        repository_id=ws.repository_identity,
    )
    save_run_state(RunState(active_worktrees={"2025": active}), state_file)
    held_claim = recover_claim(
        RecoveryRequest(
            2025, release_abandoned_in_progress=True, state_path=state_file
        ),
        cwd=repo,
        forge=forge,
    )
    assert held_claim.success is False
    assert held_claim.action == "held"
    assert (
        "--claim-id claim-2025 --release-to-review"
        in held_claim.diagnostics["next_action"]
    )

    res = CompletionReservation(
        schema_version=1,
        repository_id=ws.repository_identity,
        issue_number=2025,
        generation_id="claim-2025",
        completion_id="comp-1",
        owner_token_digest="a" * 64,
        request_fingerprint="b" * 64,
        result="done",
        target_label="status:done",
        outcome_payload={"issue_number": 2025, "result": "done"},
    )
    save_run_state(
        RunState(
            active_worktrees={},
            completion_reservations={res.reservation_key: res},
        ),
        state_file,
    )
    held_res = recover_claim(
        RecoveryRequest(
            2025, release_abandoned_in_progress=True, state_path=state_file
        ),
        cwd=repo,
        forge=forge,
    )
    assert held_res.success is False
    assert held_res.action == "held"


def test_release_abandoned_in_progress_holds_on_worktree_pr_remote_and_failures(
    tmp_path, monkeypatch
):
    import subprocess

    from orchestune.labels import StatusLabel
    from orchestune.models import PrRecord
    from orchestune.recovery import abandoned_in_progress
    from orchestune.recovery.contracts import RecoveryRequest
    from orchestune.recovery.service import recover_claim
    from tests.conftest import FakeForge, make_issue

    _ws, repo, _remote, state_file = _setup_abandoned_repo(tmp_path)
    forge = FakeForge()
    forge.issues[2025] = make_issue(2025, labels=(StatusLabel.IN_PROGRESS,))

    # 1. Local worktree with matching task branch
    wt = tmp_path / "wt-2025"
    subprocess.run(
        ["git", "worktree", "add", "-b", "claude/issue-2025-task", str(wt)],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    held_wt = recover_claim(
        RecoveryRequest(
            2025, release_abandoned_in_progress=True, state_path=state_file
        ),
        cwd=repo,
        forge=forge,
    )
    assert held_wt.success is False
    assert held_wt.diagnostics["local_worktrees"] == ["claude/issue-2025-task"]
    subprocess.run(
        ["git", "worktree", "remove", "--force", str(wt)],
        cwd=repo,
        check=True,
        capture_output=True,
    )

    # 2. Open PR matching issue
    forge.prs[42] = PrRecord(
        number=42,
        title="Fix #2025",
        body="",
        head_ref="claude/issue-2025-task",
        base_ref="main",
        state="OPEN",
        changed_files=(),
    )
    held_pr = recover_claim(
        RecoveryRequest(
            2025, release_abandoned_in_progress=True, state_path=state_file
        ),
        cwd=repo,
        forge=forge,
    )
    assert held_pr.success is False
    assert held_pr.diagnostics["open_prs"] == [42]
    assert (
        held_pr.diagnostics["next_action"]
        == "orchestune claim 2025 --adopt-pr 42 --apply"
    )
    forge.prs.clear()

    # 3. Remote parent/issue-2025 is ignored, but task branch on origin holds
    subprocess.run(
        ["git", "push", "origin", "HEAD:refs/heads/parent/issue-2025"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    ok_with_parent = recover_claim(
        RecoveryRequest(
            2025, release_abandoned_in_progress=True, state_path=state_file
        ),
        cwd=repo,
        forge=forge,
    )
    assert ok_with_parent.success is True

    subprocess.run(
        ["git", "push", "origin", "HEAD:refs/heads/claude/issue-2025-subtask"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    held_remote = recover_claim(
        RecoveryRequest(
            2025, release_abandoned_in_progress=True, state_path=state_file
        ),
        cwd=repo,
        forge=forge,
    )
    assert held_remote.success is False
    assert held_remote.diagnostics["remote_task_branches"] == [
        "claude/issue-2025-subtask"
    ]

    # 4. Forge list_open_prs failure is fail-closed
    def boom_prs():
        raise RuntimeError("network down")

    monkeypatch.setattr(forge, "list_open_prs", boom_prs)
    held_err = recover_claim(
        RecoveryRequest(
            2025, release_abandoned_in_progress=True, state_path=state_file
        ),
        cwd=repo,
        forge=forge,
    )
    assert held_err.success is False
    assert held_err.action == "held"

    # 5. git ls-remote failure is fail-closed
    monkeypatch.setattr(
        abandoned_in_progress,
        "run_git",
        lambda *a, **k: (_ for _ in ()).throw(OSError("git failed")),
    )
    held_git = recover_claim(
        RecoveryRequest(
            2025, release_abandoned_in_progress=True, state_path=state_file
        ),
        cwd=repo,
        forge=forge,
    )
    assert held_git.success is False
    assert held_git.action == "held"


def test_release_abandoned_in_progress_holds_on_forge_called_process_error(
    tmp_path, monkeypatch
):
    # GitHubForge propagates subprocess.CalledProcessError from gh CLI calls;
    # the recovery boundary must convert it to a held result, not a traceback.
    import subprocess

    from orchestune.labels import StatusLabel
    from orchestune.recovery.contracts import RecoveryRequest
    from orchestune.recovery.service import recover_claim
    from tests.conftest import FakeForge, make_issue

    _ws, repo, _remote, state_file = _setup_abandoned_repo(tmp_path)
    forge = FakeForge()
    forge.issues[2025] = make_issue(2025, labels=(StatusLabel.IN_PROGRESS,))

    def boom_prs():
        raise subprocess.CalledProcessError(1, "gh")

    monkeypatch.setattr(forge, "list_open_prs", boom_prs)
    held_lookup = recover_claim(
        RecoveryRequest(
            2025, release_abandoned_in_progress=True, state_path=state_file
        ),
        cwd=repo,
        forge=forge,
    )
    assert held_lookup.success is False
    assert held_lookup.action == "held"
    monkeypatch.undo()

    def boom_comment(issue_number, body):
        raise subprocess.CalledProcessError(1, "gh")

    monkeypatch.setattr(forge, "add_comment", boom_comment)
    held_comment = recover_claim(
        RecoveryRequest(
            2025,
            reason="other session vanished",
            apply=True,
            release_abandoned_in_progress=True,
            state_path=state_file,
        ),
        cwd=repo,
        forge=forge,
    )
    assert held_comment.success is False
    assert held_comment.action == "held"
    assert "label transitioned to status:queued" in held_comment.reason
    assert held_comment.diagnostics["target_label"] == "status:queued"
