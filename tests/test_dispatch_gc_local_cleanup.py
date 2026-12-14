"""Real-Git + fake-Forge tests for local branch and orphaned worktree GC (#2249)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast

import pytest

from orchestune.claim.workspace import ClaimWorkspace, resolve_claim_workspace
from orchestune.dispatch.gc.handoff import GcRequest, HandoffForge
from orchestune.dispatch.gc_service import run_handoff_gc
from orchestune.infra.git_cli import run_git
from orchestune.infra.process_utils import file_lock, run_state_lock
from orchestune.ledger.run_state import RunState, save_run_state
from orchestune.models import IssueRecord, PrRecord
from orchestune.worktree_ops.claim_marker import claim_lock_path, write_claim_marker
from orchestune.worktree_ops.temp_branches import holds_dir
from tests.dispatch_test_support import flat_active_worktree

pytestmark = pytest.mark.integration


class _FakeGcForge:
    """In-memory Forge stub supporting issue states, parent links, and PRs."""

    def __init__(
        self,
        *,
        issues: dict[int, IssueRecord] | None = None,
        prs: list[PrRecord] | None = None,
        issue_error: Exception | None = None,
        pr_error: Exception | None = None,
    ) -> None:
        self._issues = issues or {}
        self._prs = prs or []
        self._issue_error = issue_error
        self._pr_error = pr_error
        self.issue_calls: list[int] = []
        self.pr_calls = 0

    def get_issue_state(self, issue_number: int | str) -> str:
        num = int(issue_number)
        self.issue_calls.append(num)
        if self._issue_error is not None:
            raise self._issue_error
        record = self._issues.get(num)
        if record is None:
            return "OPEN"
        return record.state

    def get_issue(self, issue_number: int | str) -> IssueRecord | None:
        num = int(issue_number)
        self.issue_calls.append(num)
        if self._issue_error is not None:
            raise self._issue_error
        return self._issues.get(num)

    def list_prs(
        self, *, state: str = "all", include_files: bool = False
    ) -> list[PrRecord]:
        self.pr_calls += 1
        if self._pr_error is not None:
            raise self._pr_error
        if state == "all":
            return list(self._prs)
        return [p for p in self._prs if p.state.upper() == state.upper()]

    def list_open_prs(self, *, include_files: bool = False) -> list[PrRecord]:
        return self.list_prs(state="OPEN", include_files=include_files)


def _forge_factory(forge: _FakeGcForge):
    return lambda: cast("HandoffForge", forge)


def _init_repo_with_origin(tmp_path: Path) -> tuple[Path, Path, ClaimWorkspace]:
    origin = tmp_path / "origin.git"
    run_git(["init", "--bare", "-b", "main", str(origin)], cwd=tmp_path)
    repo = tmp_path / "repo"
    run_git(["clone", str(origin), str(repo)], cwd=tmp_path)
    run_git(["config", "user.name", "Test"], cwd=repo)
    run_git(["config", "user.email", "test@example.test"], cwd=repo)
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    run_git(["add", "README.md"], cwd=repo)
    run_git(["commit", "-m", "init"], cwd=repo)
    run_git(["push", "-u", "origin", "main"], cwd=repo)
    run_git(["remote", "set-head", "origin", "main"], cwd=repo)
    workspace = resolve_claim_workspace(repo)
    with run_state_lock(workspace.lock_path):
        save_run_state(RunState(active_worktrees={}), workspace.run_state_path)
    return repo, origin, workspace


def _create_branch_with_commit(
    repo: Path, branch: str, filename: str, *, base: str = "main"
) -> str:
    run_git(["checkout", "-b", branch, base], cwd=repo)
    (repo / filename).write_text(f"content for {branch}\n", encoding="utf-8")
    run_git(["add", filename], cwd=repo)
    run_git(["commit", "-m", f"commit on {branch}"], cwd=repo)
    sha = run_git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()
    run_git(["checkout", base], cwd=repo)
    return sha


def _branch_exists(repo: Path, branch: str) -> bool:
    res = run_git(
        ["show-ref", "--verify", f"refs/heads/{branch}"], cwd=repo, check=False
    )
    return res.returncode == 0


def test_deletes_merged_and_squash_merged_and_parent_and_temp_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, _ = _init_repo_with_origin(tmp_path)
    monkeypatch.chdir(repo)

    # 1. Ancestor-merged task branch (closed issue #10)
    _create_branch_with_commit(repo, "task/issue-10-alpha", "a.txt")
    run_git(["merge", "--no-ff", "task/issue-10-alpha", "-m", "merge 10"], cwd=repo)
    run_git(["push", "origin", "main"], cwd=repo)

    # 2. Squash-merged task branch (PR merged with matching head_sha, issue #11)
    squash_sha = _create_branch_with_commit(repo, "claude/issue-11-beta", "b.txt")
    run_git(["merge", "--squash", "claude/issue-11-beta"], cwd=repo)
    run_git(["commit", "-m", "squash 11"], cwd=repo)
    run_git(["push", "origin", "main"], cwd=repo)

    # 3. Parent branch merged to main (issue #20)
    _create_branch_with_commit(repo, "parent/issue-20", "p.txt")
    run_git(["merge", "--no-ff", "parent/issue-20", "-m", "merge parent 20"], cwd=repo)
    run_git(["push", "origin", "main"], cwd=repo)

    # 4. Temp-parent branch merged to parent/main (issue #20)
    _create_branch_with_commit(
        repo, "integration/temp-parent-issue-20-abc123", "tp.txt"
    )
    run_git(
        [
            "merge",
            "--no-ff",
            "integration/temp-parent-issue-20-abc123",
            "-m",
            "merge tp",
        ],
        cwd=repo,
    )
    run_git(["push", "origin", "main"], cwd=repo)

    # 5. Non-managed branches must be untouched and omitted
    _create_branch_with_commit(repo, "feat/human-work", "h.txt")
    _create_branch_with_commit(repo, "integration/semantic-fix/10", "sf.txt")

    forge = _FakeGcForge(
        issues={
            10: IssueRecord(10, "t10", "", (), "", state="CLOSED"),
            11: IssueRecord(11, "t11", "", (), "", state="OPEN"),
            20: IssueRecord(20, "p20", "", (), "", state="CLOSED"),
        },
        prs=[
            PrRecord(
                number=101,
                head_ref="claude/issue-11-beta",
                changed_files=(),
                state="MERGED",
                head_sha=squash_sha,
            )
        ],
    )

    # Dry-run first: nothing changes
    preview = run_handoff_gc(
        GcRequest(apply=False), forge_factory=_forge_factory(forge)
    )
    assert preview.exit_code == 0
    assert {c.name for c in preview.local_cleanups if c.action == "would_delete"} == {
        "task/issue-10-alpha",
        "claude/issue-11-beta",
        "parent/issue-20",
        "integration/temp-parent-issue-20-abc123",
    }
    assert all(
        _branch_exists(repo, b)
        for b in (
            "task/issue-10-alpha",
            "claude/issue-11-beta",
            "parent/issue-20",
            "integration/temp-parent-issue-20-abc123",
            "feat/human-work",
            "integration/semantic-fix/10",
        )
    )

    # Apply: managed merged branches deleted, non-managed kept
    applied = run_handoff_gc(GcRequest(apply=True), forge_factory=_forge_factory(forge))
    assert applied.exit_code == 0
    assert {c.name for c in applied.local_cleanups if c.action == "deleted"} == {
        "task/issue-10-alpha",
        "claude/issue-11-beta",
        "parent/issue-20",
        "integration/temp-parent-issue-20-abc123",
    }
    assert not _branch_exists(repo, "task/issue-10-alpha")
    assert not _branch_exists(repo, "claude/issue-11-beta")
    assert not _branch_exists(repo, "parent/issue-20")
    assert not _branch_exists(repo, "integration/temp-parent-issue-20-abc123")
    assert _branch_exists(repo, "feat/human-work")
    assert _branch_exists(repo, "integration/semantic-fix/10")

    # Idempotency: second run does nothing
    second = run_handoff_gc(GcRequest(apply=True), forge_factory=_forge_factory(forge))
    assert second.exit_code == 0
    assert second.local_cleanups == ()


def test_deletes_orphan_worktree_and_its_branch_in_same_run_and_prunes_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, workspace = _init_repo_with_origin(tmp_path)
    monkeypatch.chdir(repo)

    # Orphan worktree for closed & merged issue #30
    wt_orphan = workspace.worktree_root / "task-issue-30-fix"
    run_git(
        ["worktree", "add", "-b", "task/issue-30-fix", str(wt_orphan), "main"], cwd=repo
    )
    (wt_orphan / "f30.txt").write_text("30\n", encoding="utf-8")
    run_git(["add", "f30.txt"], cwd=wt_orphan)
    run_git(["commit", "-m", "fix 30"], cwd=wt_orphan)
    run_git(["merge", "--no-ff", "task/issue-30-fix", "-m", "merge 30"], cwd=repo)
    run_git(["push", "origin", "main"], cwd=repo)

    # Prunable worktree (directory vanished on disk)
    wt_gone = workspace.worktree_root / "task-issue-31-gone"
    run_git(
        ["worktree", "add", "-b", "task/issue-31-gone", str(wt_gone), "main"], cwd=repo
    )
    import shutil

    shutil.rmtree(wt_gone)

    forge = _FakeGcForge(
        issues={
            30: IssueRecord(30, "t30", "", (), "", state="CLOSED"),
            31: IssueRecord(31, "t31", "", (), "", state="CLOSED"),
        }
    )

    preview = run_handoff_gc(
        GcRequest(apply=False), forge_factory=_forge_factory(forge)
    )
    assert {
        (c.kind, c.action, Path(c.name).name if c.kind == "worktree" else c.name)
        for c in preview.local_cleanups
    } >= {
        ("worktree", "would_remove", "task-issue-30-fix"),
        ("worktree", "would_prune", "task-issue-31-gone"),
        ("branch", "would_delete", "task/issue-30-fix"),
        ("branch", "would_delete", "task/issue-31-gone"),
    }
    assert wt_orphan.exists()

    applied = run_handoff_gc(GcRequest(apply=True), forge_factory=_forge_factory(forge))
    assert applied.exit_code == 0
    assert not wt_orphan.exists()
    assert not _branch_exists(repo, "task/issue-30-fix")
    assert not _branch_exists(repo, "task/issue-31-gone")
    wt_list = run_git(["worktree", "list", "--porcelain"], cwd=repo).stdout
    assert "task-issue-31-gone" not in wt_list


def test_task_branch_merged_into_parent_branch_is_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, _ = _init_repo_with_origin(tmp_path)
    monkeypatch.chdir(repo)

    run_git(["checkout", "-b", "parent/issue-50", "main"], cwd=repo)
    run_git(["checkout", "-b", "task/issue-51-child", "parent/issue-50"], cwd=repo)
    (repo / "child.txt").write_text("child\n", encoding="utf-8")
    run_git(["add", "child.txt"], cwd=repo)
    run_git(["commit", "-m", "child commit"], cwd=repo)
    run_git(["checkout", "parent/issue-50"], cwd=repo)
    run_git(["merge", "--no-ff", "task/issue-51-child", "-m", "merge child"], cwd=repo)
    run_git(["checkout", "main"], cwd=repo)

    forge = _FakeGcForge(
        issues={
            50: IssueRecord(50, "parent", "", (), "", state="OPEN"),
            51: IssueRecord(
                51, "child", "", (), "", state="CLOSED", parent={"number": 50}
            ),
        }
    )

    applied = run_handoff_gc(GcRequest(apply=True), forge_factory=_forge_factory(forge))
    assert not _branch_exists(repo, "task/issue-51-child")
    # parent/issue-50 is still OPEN so it must be held
    assert _branch_exists(repo, "parent/issue-50")
    assert any(
        c.kind == "branch" and c.name == "parent/issue-50" and c.action == "held"
        for c in applied.local_cleanups
    )


def test_holds_unmerged_and_post_squash_commits_and_open_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, _ = _init_repo_with_origin(tmp_path)
    monkeypatch.chdir(repo)

    # 1. Unmerged commits on closed issue
    _create_branch_with_commit(repo, "task/issue-60-unmerged", "u.txt")

    # 2. Squash merged PR, then extra local commit added afterwards
    squash_sha = _create_branch_with_commit(repo, "task/issue-61-extra", "s1.txt")
    run_git(["merge", "--squash", "task/issue-61-extra"], cwd=repo)
    run_git(["commit", "-m", "squash 61"], cwd=repo)
    run_git(["push", "origin", "main"], cwd=repo)
    run_git(["checkout", "task/issue-61-extra"], cwd=repo)
    (repo / "s2.txt").write_text("extra\n", encoding="utf-8")
    run_git(["add", "s2.txt"], cwd=repo)
    run_git(["commit", "-m", "extra local commit"], cwd=repo)
    run_git(["checkout", "main"], cwd=repo)

    # 3. Open issue
    _create_branch_with_commit(repo, "task/issue-62-open", "o.txt")

    forge = _FakeGcForge(
        issues={
            60: IssueRecord(60, "t60", "", (), "", state="CLOSED"),
            61: IssueRecord(61, "t61", "", (), "", state="CLOSED"),
            62: IssueRecord(62, "t62", "", (), "", state="OPEN"),
        },
        prs=[
            PrRecord(
                number=161,
                head_ref="task/issue-61-extra",
                changed_files=(),
                state="MERGED",
                head_sha=squash_sha,
            )
        ],
    )

    res = run_handoff_gc(GcRequest(apply=True), forge_factory=_forge_factory(forge))
    by_name = {c.name: c for c in res.local_cleanups}
    assert by_name["task/issue-60-unmerged"].action == "held"
    assert by_name["task/issue-60-unmerged"].reason == "unmerged_commits"
    assert by_name["task/issue-61-extra"].action == "held"
    assert by_name["task/issue-61-extra"].reason == "unmerged_commits"
    assert by_name["task/issue-62-open"].action == "held"
    assert by_name["task/issue-62-open"].reason == "target_open"
    assert all(
        _branch_exists(repo, b)
        for b in ("task/issue-60-unmerged", "task/issue-61-extra", "task/issue-62-open")
    )


@pytest.mark.parametrize("dirty_kind", ["untracked", "modified", "staged"])
def test_holds_dirty_orphan_worktree_and_its_checked_out_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dirty_kind: str
) -> None:
    repo, _, workspace = _init_repo_with_origin(tmp_path)
    monkeypatch.chdir(repo)

    wt = workspace.worktree_root / "task-issue-70-dirty"
    run_git(["worktree", "add", "-b", "task/issue-70-dirty", str(wt), "main"], cwd=repo)
    if dirty_kind == "untracked":
        (wt / "untracked.txt").write_text("x\n", encoding="utf-8")
    elif dirty_kind == "modified":
        (wt / "README.md").write_text("modified\n", encoding="utf-8")
    else:
        (wt / "staged.txt").write_text("staged\n", encoding="utf-8")
        run_git(["add", "staged.txt"], cwd=wt)

    forge = _FakeGcForge(
        issues={70: IssueRecord(70, "t70", "", (), "", state="CLOSED")}
    )

    res = run_handoff_gc(GcRequest(apply=True), forge_factory=_forge_factory(forge))
    assert wt.exists()
    assert _branch_exists(repo, "task/issue-70-dirty")
    wt_item = next(c for c in res.local_cleanups if c.kind == "worktree")
    br_item = next(c for c in res.local_cleanups if c.kind == "branch")
    assert wt_item.action == "held" and wt_item.reason == "dirty_worktree"
    assert br_item.action == "held" and br_item.reason == "checked_out"


def test_holds_cwd_locked_and_claim_lock_contention_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, workspace = _init_repo_with_origin(tmp_path)

    # 1. cwd inside worktree
    wt_cwd = workspace.worktree_root / "task-issue-80-cwd"
    run_git(
        ["worktree", "add", "-b", "task/issue-80-cwd", str(wt_cwd), "main"], cwd=repo
    )
    # 2. git locked worktree
    wt_locked = workspace.worktree_root / "task-issue-81-locked"
    run_git(
        ["worktree", "add", "-b", "task/issue-81-locked", str(wt_locked), "main"],
        cwd=repo,
    )
    run_git(["worktree", "lock", str(wt_locked)], cwd=repo)
    # 3. Orchestune claim lock contention
    wt_contended = workspace.worktree_root / "task-issue-82-lock"
    run_git(
        ["worktree", "add", "-b", "task/issue-82-lock", str(wt_contended), "main"],
        cwd=repo,
    )

    monkeypatch.chdir(wt_cwd)
    forge = _FakeGcForge(
        issues={
            80: IssueRecord(80, "t80", "", (), "", state="CLOSED"),
            81: IssueRecord(81, "t81", "", (), "", state="CLOSED"),
            82: IssueRecord(82, "t82", "", (), "", state="CLOSED"),
        }
    )

    with file_lock(claim_lock_path(wt_contended), timeout=1.0):
        res = run_handoff_gc(
            GcRequest(apply=True, timeout_seconds=0.0),
            forge_factory=_forge_factory(forge),
        )

    assert wt_cwd.exists()
    assert wt_locked.exists()
    assert wt_contended.exists()
    reasons = {
        Path(c.name).name: (c.action, c.reason)
        for c in res.local_cleanups
        if c.kind == "worktree"
    }
    assert reasons["task-issue-80-cwd"] == ("held", "current_worktree")
    assert reasons["task-issue-81-locked"] == ("held", "worktree_locked")
    assert reasons["task-issue-82-lock"] == ("held", "lock_timeout")


def test_holds_active_claim_and_referenced_parent_and_holds_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, workspace = _init_repo_with_origin(tmp_path)
    monkeypatch.chdir(repo)

    # Active worktree on parent/issue-90
    run_git(["checkout", "-b", "parent/issue-90", "main"], cwd=repo)
    run_git(["checkout", "main"], cwd=repo)
    wt_active = workspace.worktree_root / "task-issue-91-active"
    run_git(
        [
            "worktree",
            "add",
            "-b",
            "task/issue-91-active",
            str(wt_active),
            "parent/issue-90",
        ],
        cwd=repo,
    )
    active = flat_active_worktree(
        91,
        "task/issue-91-active",
        str(wt_active),
        None,
        None,
        (),
        claim_id="claim-91",
        claim_stage="completed",
        base_ref="parent/issue-90",
        base_sha=run_git(["rev-parse", "main"], cwd=repo).stdout.strip(),
        repository_id=workspace.repository_identity,
        owner_kind="interactive",
    )
    with run_state_lock(workspace.lock_path):
        save_run_state(
            RunState(active_worktrees={"91": active}), workspace.run_state_path
        )

    # .holds/ protected temp branch
    _create_branch_with_commit(repo, "integration/temp-parent-issue-92-hold1", "h.txt")
    run_git(
        ["merge", "--no-ff", "integration/temp-parent-issue-92-hold1", "-m", "m"],
        cwd=repo,
    )
    h_dir = holds_dir(repo)
    h_dir.mkdir(parents=True, exist_ok=True)
    (h_dir / "hold.json").write_text(
        json.dumps({"temp_branch": "integration/temp-parent-issue-92-hold1"}),
        encoding="utf-8",
    )

    forge = _FakeGcForge(
        issues={
            90: IssueRecord(90, "p90", "", (), "", state="CLOSED"),
            91: IssueRecord(91, "t91", "", (), "", state="OPEN"),
            92: IssueRecord(92, "p92", "", (), "", state="CLOSED"),
        }
    )

    res = run_handoff_gc(GcRequest(apply=True), forge_factory=_forge_factory(forge))
    by_name = {c.name: c for c in res.local_cleanups}
    assert by_name["parent/issue-90"].action == "held"
    assert by_name["parent/issue-90"].reason == "referenced_as_base"
    assert by_name["integration/temp-parent-issue-92-hold1"].action == "held"
    assert by_name["integration/temp-parent-issue-92-hold1"].reason == "held_record"
    assert _branch_exists(repo, "parent/issue-90")
    assert _branch_exists(repo, "integration/temp-parent-issue-92-hold1")
    assert _branch_exists(repo, "task/issue-91-active")


def test_holds_all_when_holds_dir_is_unreadable_or_forge_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, _ = _init_repo_with_origin(tmp_path)
    monkeypatch.chdir(repo)

    _create_branch_with_commit(repo, "task/issue-100-x", "x.txt")
    run_git(["merge", "--no-ff", "task/issue-100-x", "-m", "m"], cwd=repo)

    # Malformed .holds JSON -> fail closed
    h_dir = holds_dir(repo)
    h_dir.mkdir(parents=True, exist_ok=True)
    (h_dir / "bad.json").write_text("{not valid json", encoding="utf-8")

    forge = _FakeGcForge(
        issues={100: IssueRecord(100, "t100", "", (), "", state="CLOSED")}
    )
    res_bad_holds = run_handoff_gc(
        GcRequest(apply=True), forge_factory=_forge_factory(forge)
    )
    assert res_bad_holds.local_cleanups[0].action == "held"
    assert res_bad_holds.local_cleanups[0].reason == "holds_unreadable"
    assert _branch_exists(repo, "task/issue-100-x")

    # Fix holds, break forge -> fail closed
    (h_dir / "bad.json").unlink()

    def broken_forge():
        raise RuntimeError("gh unavailable")

    res_no_forge = run_handoff_gc(GcRequest(apply=True), forge_factory=broken_forge)
    assert res_no_forge.local_cleanups[0].action == "held"
    assert res_no_forge.local_cleanups[0].reason == "forge_unavailable"
    assert _branch_exists(repo, "task/issue-100-x")


def test_closed_target_release_and_local_cleanup_run_in_same_gc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, workspace = _init_repo_with_origin(tmp_path)
    monkeypatch.chdir(repo)

    wt = workspace.worktree_root / "task-issue-110-closed"
    run_git(
        ["worktree", "add", "-b", "task/issue-110-closed", str(wt), "main"], cwd=repo
    )
    (wt / "c.txt").write_text("110\n", encoding="utf-8")
    run_git(["add", "c.txt"], cwd=wt)
    run_git(["commit", "-m", "110"], cwd=wt)
    run_git(["merge", "--no-ff", "task/issue-110-closed", "-m", "merge 110"], cwd=repo)
    run_git(["push", "origin", "main"], cwd=repo)

    base = run_git(["rev-parse", "main~1"], cwd=repo).stdout.strip()
    active = flat_active_worktree(
        110,
        "task/issue-110-closed",
        str(wt),
        None,
        None,
        (),
        claim_id="claim-110",
        claim_stage="completed",
        base_ref="main",
        base_sha=base,
        repository_id=workspace.repository_identity,
        owner_kind="interactive",
    )
    write_claim_marker(
        wt,
        claim_id="claim-110",
        branch="task/issue-110-closed",
        base_sha=base,
        branch_created=True,
    )
    with run_state_lock(workspace.lock_path):
        save_run_state(
            RunState(active_worktrees={"110": active}), workspace.run_state_path
        )

    forge = _FakeGcForge(
        issues={110: IssueRecord(110, "t110", "", (), "", state="CLOSED")}
    )

    preview = run_handoff_gc(
        GcRequest(apply=False), forge_factory=_forge_factory(forge)
    )
    assert [(i.issue_number, i.action) for i in preview.items] == [
        (110, "would_release")
    ]
    assert {(c.kind, c.action) for c in preview.local_cleanups} == {
        ("worktree", "would_remove"),
        ("branch", "would_delete"),
    }

    applied = run_handoff_gc(GcRequest(apply=True), forge_factory=_forge_factory(forge))
    assert [(i.issue_number, i.action) for i in applied.items] == [(110, "released")]
    assert {(c.kind, c.action) for c in applied.local_cleanups} == {
        ("worktree", "removed"),
        ("branch", "deleted"),
    }
    assert not wt.exists()
    assert not _branch_exists(repo, "task/issue-110-closed")


def test_holds_on_tip_change_toctou_and_unresolved_base_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Repo with only "trunk" branch -> base_branch_unresolved
    repo = tmp_path / "repo_trunk"
    repo.mkdir()
    run_git(["init", "-b", "trunk"], cwd=repo)
    run_git(["config", "user.name", "Test"], cwd=repo)
    run_git(["config", "user.email", "test@example.test"], cwd=repo)
    (repo / "f.txt").write_text("base\n", encoding="utf-8")
    run_git(["add", "f.txt"], cwd=repo)
    run_git(["commit", "-m", "init"], cwd=repo)
    workspace = resolve_claim_workspace(repo)
    with run_state_lock(workspace.lock_path):
        save_run_state(RunState(active_worktrees={}), workspace.run_state_path)
    monkeypatch.chdir(repo)
    _create_branch_with_commit(repo, "task/issue-200-unresolved", "u.txt", base="trunk")

    forge = _FakeGcForge(
        issues={200: IssueRecord(200, "t200", "", (), "", state="CLOSED")}
    )
    res = run_handoff_gc(GcRequest(apply=True), forge_factory=_forge_factory(forge))
    assert res.local_cleanups[0].action == "held"
    assert res.local_cleanups[0].reason == "base_branch_unresolved"

    # 2. TOCTOU tip_changed check
    from orchestune.dispatch.gc.local_cleanup import _delete_branch_checked

    _create_branch_with_commit(repo, "task/issue-201-toctou", "t.txt", base="trunk")
    res_toctou = _delete_branch_checked(
        repo, "task/issue-201-toctou", "0" * 40, "-d", "merged_ancestor", 201
    )
    assert res_toctou.action == "held"
    assert res_toctou.reason == "tip_changed"
    assert _branch_exists(repo, "task/issue-201-toctou")


def test_ignores_manual_unrelated_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, _ = _init_repo_with_origin(tmp_path)
    monkeypatch.chdir(repo)
    manual_wt = tmp_path / "manual-wt"
    run_git(["worktree", "add", "-b", "feat/manual", str(manual_wt), "main"], cwd=repo)
    forge = _FakeGcForge()
    res = run_handoff_gc(GcRequest(apply=True), forge_factory=_forge_factory(forge))
    assert res.local_cleanups == ()
    assert manual_wt.exists()
    assert _branch_exists(repo, "feat/manual")


def test_preserves_protected_prunable_registration_during_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    repo, _, workspace = _init_repo_with_origin(tmp_path)
    monkeypatch.chdir(repo)

    # 1. Protected prunable worktree (in .holds/)
    wt_held = workspace.worktree_root / "task-issue-301-held"
    run_git(
        ["worktree", "add", "-b", "task/issue-301-held", str(wt_held), "main"], cwd=repo
    )
    shutil.rmtree(wt_held)
    h_dir = holds_dir(repo)
    h_dir.mkdir(parents=True, exist_ok=True)
    (h_dir / "hold.json").write_text(
        json.dumps(
            {"temp_branch": "task/issue-301-held", "worktree_path": str(wt_held)}
        ),
        encoding="utf-8",
    )

    # 2. Unprotected prunable worktree
    wt_other = workspace.worktree_root / "task-issue-302-gone"
    run_git(
        ["worktree", "add", "-b", "task/issue-302-gone", str(wt_other), "main"],
        cwd=repo,
    )
    shutil.rmtree(wt_other)

    # 3. Normal removable orphan worktree
    wt_ok = workspace.worktree_root / "task-issue-303-ok"
    run_git(
        ["worktree", "add", "-b", "task/issue-303-ok", str(wt_ok), "main"], cwd=repo
    )

    forge = _FakeGcForge(
        issues={
            301: IssueRecord(301, "t301", "", (), "", state="CLOSED"),
            302: IssueRecord(302, "t302", "", (), "", state="CLOSED"),
            303: IssueRecord(303, "t303", "", (), "", state="CLOSED"),
        }
    )

    res = run_handoff_gc(GcRequest(apply=True), forge_factory=_forge_factory(forge))
    assert not wt_ok.exists()
    wt_list = run_git(["worktree", "list", "--porcelain"], cwd=repo).stdout
    # Protected registration must NOT be pruned by global git worktree prune
    assert "task-issue-301-held" in wt_list
    reasons = {
        Path(c.name).name: (c.action, c.reason)
        for c in res.local_cleanups
        if c.kind == "worktree"
    }
    assert reasons["task-issue-301-held"] == ("held", "held_record")
    assert reasons["task-issue-302-gone"] == ("held", "protected_prunable_present")


def test_holds_detached_head_worktree_with_unmerged_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, workspace = _init_repo_with_origin(tmp_path)
    monkeypatch.chdir(repo)

    wt = workspace.worktree_root / "task-issue-310-detached"
    run_git(
        ["worktree", "add", "-b", "task/issue-310-detached", str(wt), "main"], cwd=repo
    )
    base = run_git(["rev-parse", "HEAD"], cwd=wt).stdout.strip()
    write_claim_marker(
        wt,
        claim_id="claim-310",
        branch="task/issue-310-detached",
        base_sha=base,
        branch_created=True,
    )
    run_git(["checkout", "--detach"], cwd=wt)
    (wt / "detached.txt").write_text("unmerged detached work\n", encoding="utf-8")
    run_git(["add", "detached.txt"], cwd=wt)
    run_git(["commit", "-m", "detached commit"], cwd=wt)

    forge = _FakeGcForge(
        issues={310: IssueRecord(310, "t310", "", (), "", state="CLOSED")}
    )

    res = run_handoff_gc(GcRequest(apply=True), forge_factory=_forge_factory(forge))
    assert wt.exists()
    wt_item = next(c for c in res.local_cleanups if c.kind == "worktree")
    assert wt_item.action == "held"
    assert wt_item.reason == "detached_unmerged_head"


def test_resolves_holds_from_primary_repo_root_with_external_worktree_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, workspace = _init_repo_with_origin(tmp_path)
    monkeypatch.chdir(repo)

    external_root = tmp_path / "external_wts"
    external_root.mkdir()
    wt = external_root / "task-issue-320-ext"
    run_git(["worktree", "add", "-b", "task/issue-320-ext", str(wt), "main"], cwd=repo)
    h_dir = holds_dir(repo)
    h_dir.mkdir(parents=True, exist_ok=True)
    (h_dir / "hold.json").write_text(
        json.dumps({"temp_branch": "task/issue-320-ext", "worktree_path": str(wt)}),
        encoding="utf-8",
    )

    ext_workspace = ClaimWorkspace(
        repository_identity=workspace.repository_identity,
        run_state_path=workspace.run_state_path,
        lock_path=workspace.lock_path,
        worktree_root=external_root,
        repository_root=repo,
        common_dir=workspace.common_dir,
    )
    forge = _FakeGcForge(
        issues={320: IssueRecord(320, "t320", "", (), "", state="CLOSED")}
    )

    from orchestune.dispatch.gc.local_cleanup import run_local_cleanup

    items = run_local_cleanup(ext_workspace, forge, apply=True)
    assert wt.exists()
    assert _branch_exists(repo, "task/issue-320-ext")
    assert all(i.action == "held" and i.reason == "held_record" for i in items)


def test_does_not_remove_worktree_switched_to_human_branch_despite_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, workspace = _init_repo_with_origin(tmp_path)
    monkeypatch.chdir(repo)

    wt = workspace.worktree_root / "task-issue-330-switched"
    run_git(["worktree", "add", "-b", "feat/manual-on-wt", str(wt), "main"], cwd=repo)
    base = run_git(["rev-parse", "HEAD"], cwd=wt).stdout.strip()
    write_claim_marker(
        wt,
        claim_id="claim-330",
        branch="task/issue-330-old",
        base_sha=base,
        branch_created=True,
    )
    forge = _FakeGcForge(
        issues={330: IssueRecord(330, "t330", "", (), "", state="CLOSED")}
    )

    res = run_handoff_gc(GcRequest(apply=True), forge_factory=_forge_factory(forge))
    assert wt.exists()
    assert res.local_cleanups == ()


def test_honors_invalid_completion_reservation_during_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, workspace = _init_repo_with_origin(tmp_path)
    monkeypatch.chdir(repo)

    _create_branch_with_commit(repo, "task/issue-340-inv", "inv.txt")
    run_git(["merge", "--no-ff", "task/issue-340-inv", "-m", "merge 340"], cwd=repo)
    run_git(["push", "origin", "main"], cwd=repo)

    from orchestune.dispatch.gc import local_cleanup
    from orchestune.ledger.completion_records import InvalidLedgerRecord

    invalid_state = RunState(
        active_worktrees={},
        completion_reservations={
            "repo::340": InvalidLedgerRecord(
                record_type="completion_reservation",
                reason="corrupt",
                raw_json={},
            )
        },
    )
    monkeypatch.setattr(
        local_cleanup, "load_run_state_readonly", lambda _: invalid_state
    )

    forge = _FakeGcForge(
        issues={340: IssueRecord(340, "t340", "", (), "", state="CLOSED")}
    )
    items = local_cleanup.run_local_cleanup(workspace, forge, apply=True)
    assert _branch_exists(repo, "task/issue-340-inv")
    assert len(items) == 1
    assert items[0].action == "held"
    assert items[0].reason == "active_claim"


def test_queries_open_prs_separately_from_bounded_all_prs_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, _ = _init_repo_with_origin(tmp_path)
    monkeypatch.chdir(repo)

    _create_branch_with_commit(repo, "task/issue-350-openpr", "op.txt")
    run_git(["merge", "--no-ff", "task/issue-350-openpr", "-m", "merge 350"], cwd=repo)
    run_git(["push", "origin", "main"], cwd=repo)

    class _BoundedForge(_FakeGcForge):
        def list_prs(
            self, *, state: str = "all", include_files: bool = False
        ) -> list[PrRecord]:
            if state == "all":
                return []  # Simulate older open PR truncated beyond 1000-PR limit
            return super().list_prs(state=state, include_files=include_files)

        def list_open_prs(self, *, include_files: bool = False) -> list[PrRecord]:
            return [
                PrRecord(
                    number=3500,
                    head_ref="task/issue-350-openpr",
                    changed_files=(),
                    state="OPEN",
                )
            ]

    forge = _BoundedForge(
        issues={350: IssueRecord(350, "t350", "", (), "", state="CLOSED")}
    )
    res = run_handoff_gc(GcRequest(apply=True), forge_factory=_forge_factory(forge))
    assert _branch_exists(repo, "task/issue-350-openpr")
    assert res.local_cleanups[0].action == "held"
    assert res.local_cleanups[0].reason == "open_pr"


def test_forge_index_uses_cleanup_pr_cache_and_defers_issue_reads() -> None:
    from orchestune.dispatch.gc.local_cleanup import _ForgeIndex, _ManagedTarget

    class CleanupForge(_FakeGcForge):
        def __init__(self) -> None:
            super().__init__(
                issues={351: IssueRecord(351, "t351", "", (), "", state="CLOSED")}
            )
            self.cleanup_calls = 0
            self.legacy_calls = 0

        def list_cleanup_prs(self) -> list[PrRecord]:
            self.cleanup_calls += 1
            return [PrRecord(351, "task/issue-351", (), state="OPEN")]

        def list_prs(
            self, *, state: str = "all", include_files: bool = False
        ) -> list[PrRecord]:
            self.legacy_calls += 1
            return super().list_prs(state=state, include_files=include_files)

        def list_open_prs(self, *, include_files: bool = False) -> list[PrRecord]:
            self.legacy_calls += 1
            return super().list_open_prs(include_files=include_files)

    forge = CleanupForge()
    index = _ForgeIndex(forge)
    target = _ManagedTarget("task", 351, "task/issue-351")

    assert index.is_target_closed_or_merged(target) == (False, "open_pr")
    assert index.is_target_closed_or_merged(target) == (False, "open_pr")
    assert forge.cleanup_calls == 1
    assert forge.legacy_calls == 0
    assert forge.issue_calls == []


def test_forge_index_fails_closed_on_cleanup_pr_error_without_issue_read() -> None:
    from orchestune.dispatch.gc.local_cleanup import _ForgeIndex, _ManagedTarget

    class BrokenCleanupForge(_FakeGcForge):
        def list_cleanup_prs(self) -> list[PrRecord]:
            raise ValueError("partial response")

    forge = BrokenCleanupForge(
        issues={352: IssueRecord(352, "t352", "", (), "", state="CLOSED")}
    )
    index = _ForgeIndex(forge)
    target = _ManagedTarget("task", 352, "task/issue-352")

    deletable, reason = index.is_target_closed_or_merged(target)

    assert not deletable
    assert reason.startswith("forge_error:")
    assert forge.issue_calls == []
