"""Tier 1 in-memory two-cycle fault recovery tests for Integrator, Launch, and GC (FI-01..FI-04)."""

from __future__ import annotations

import hashlib
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from orchestune.claim import service as claim_service
from orchestune.claim.lease_contracts import lease_ref_for_issue
from orchestune.dispatch import execution_repair, gc_service
from orchestune.dispatch.cycle import consistency_adapters
from orchestune.dispatch.cycle import run as cycle_run
from orchestune.dispatch.cycle.run import run_dispatch_cycle
from orchestune.dispatch.gc import completion as gc_completion
from orchestune.dispatch.gc import completion_policy as gc_completion_policy
from orchestune.dispatch.gc import git as gc_git
from orchestune.dispatch.gc import rule_chain as gc_rule_chain
from orchestune.dispatch.gc import usage_limit as gc_usage_limit
from orchestune.dispatch.gc import zombies as gc_zombies
from orchestune.dispatch.launch import service as launch_service
from orchestune.dispatch.phase import gc as gc_phase
from orchestune.dispatch.phase import rebase as rebase_phase
from orchestune.dispatch.phase import scheduling as scheduling_phase
from orchestune.dispatch.targets import DispatchHandle
from orchestune.forge import Forge, ForgeError
from orchestune.infra.git_cli import GitResult
from orchestune.integrator import attempt as integrator_attempt
from orchestune.integrator import automerge_step as integrator_automerge
from orchestune.integrator import child_issue_close as integrator_close
from orchestune.integrator import finalization as integrator_finalization
from orchestune.integrator import steps as integrator_steps
from orchestune.integrator.attempt import build_attempt_identity
from orchestune.integrator.automerge_step import AutoMergeChildIntegrationStep
from orchestune.integrator.child_issue_close import RetryChildIssueCloseStep
from orchestune.integrator.finalization import RECEIPT_MARKER
from orchestune.integrator.proofs import TaskIntegrationProof
from orchestune.integrator.steps import EnsureIntegrationPrStep, PushTempBranchStep
from orchestune.integrator.types import (
    IntegrationContext,
    IntegrationStatus,
    IntegratorConfig,
)
from orchestune.labels import StatusLabel
from orchestune.ledger.run_state import RunState, save_run_state
from orchestune.models import Task
from orchestune.outcome_record import OutcomeRecord
from orchestune.review.semantic_gate import ChildSourceRef
from orchestune.targets.contracts import DispatchTarget, ExecutionSelection
from orchestune.task_metadata import TaskMetadata
from orchestune.worktree_ops import preparation as worktree_prep
from tests.dispatch_io_ports_support import FakeGcRuntimePorts, FakeGitBranchPort
from tests.dispatch_test_factories import (
    make_active_worktree,
    make_dispatcher_config,
    make_task_record,
)
from tests.fake_forge_support import FakeForge
from tests.fault_injection_support import (
    FaultInjectingForge,
    FaultInjectingGitRunner,
    FaultPlan,
    FaultRule,
    SimulatedCrash,
    TwoCycleHarness,
)


def _sha1_hex(payload: str) -> str:
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


class _SyncingFakeForge(FakeForge):
    """FakeForge syncing event_comments and comments for integrator/GC reads."""

    def add_comment(
        self, issue_number: int | str, body: str, author: str = "orchestune-bot"
    ) -> None:
        super().add_comment(issue_number, body, author=author)
        self.event_comments.append(
            {
                "id": len(self.event_comments) + 1,
                "issue_number": int(issue_number),
                "body": body,
                "author": author,
                "user": {"login": author, "type": "Bot"},
                "created_at": "2026-12-09T00:00:00Z",
            }
        )


@dataclass
class _InMemoryGitStore:
    """Minimal in-memory Git object, branch, and CAS remote-ref store."""

    repo_root: Path
    head_sha: str = "a" * 40
    tree_sha: str = "t" * 40
    remote_refs: dict[str, str] = field(default_factory=dict)
    blobs: dict[str, str] = field(default_factory=dict)
    trees: dict[str, dict[str, str]] = field(default_factory=dict)
    commits: dict[str, str] = field(default_factory=dict)
    local_commits: set[str] = field(default_factory=set)
    push_calls: list[list[str]] = field(default_factory=list)

    def __post_init__(self) -> None:
        (self.repo_root / ".git").mkdir(parents=True, exist_ok=True)

    def _handle_push(self, args: list[str], *, check: bool) -> GitResult:
        self.push_calls.append(list(args))
        lease_arg = next((a for a in args if a.startswith("--force-with-lease=")), None)
        refspec = args[-1]
        if lease_arg is not None:
            ref, expected = lease_arg.removeprefix("--force-with-lease=").split(":", 1)
            if self.remote_refs.get(ref) != (expected or None):
                stderr = f"! [rejected] {ref} -> {ref} (stale info)"
                if check:
                    raise subprocess.CalledProcessError(
                        1, ["git", *args], stderr=stderr
                    )
                return GitResult(1, "", stderr)
            if refspec.startswith(":"):
                self.remote_refs.pop(ref, None)
            else:
                new_sha, _ = refspec.split(":", 1)
                self.remote_refs[ref] = self.head_sha if new_sha == "HEAD" else new_sha
            return GitResult(0, "", "")
        if refspec.startswith(":"):
            self.remote_refs.pop(refspec[1:], None)
        elif ":" in refspec:
            src, dst = refspec.split(":", 1)
            self.remote_refs[dst] = self.head_sha if src == "HEAD" else src
        return GitResult(0, "", "")

    def _handle_object_cmd(
        self, subcmd: str, args: list[str], input_text: str | None
    ) -> GitResult | None:
        if subcmd == "hash-object":
            text = input_text or ""
            sha = _sha1_hex(f"blob:{text}")
            self.blobs[sha] = text
            return GitResult(0, f"{sha}\n", "")
        if subcmd == "mktree":
            meta, filename = (input_text or "").rstrip("\0").split("\t", 1)
            blob_sha = meta.split()[2]
            t_sha = _sha1_hex(f"tree:{filename}:{blob_sha}")
            self.trees[t_sha] = {filename: blob_sha}
            return GitResult(0, f"{t_sha}\n", "")
        if subcmd == "commit-tree":
            t_sha = args[1]
            msg = args[3] if len(args) > 3 else ""
            c_sha = _sha1_hex(f"commit:{t_sha}:{msg}")
            self.commits[c_sha] = t_sha
            self.local_commits.add(c_sha)
            return GitResult(0, f"{c_sha}\n", "")
        return None

    def _handle_read_cmd(
        self, subcmd: str, args: list[str], input_text: str | None
    ) -> GitResult | None:
        if subcmd == "ls-remote":
            pattern = args[-1]
            prefix = pattern.removesuffix("*")
            matched = [
                f"{sha}\t{ref}"
                for ref, sha in sorted(self.remote_refs.items())
                if (ref.startswith(prefix) if pattern.endswith("*") else ref == pattern)
            ]
            if not matched and "--exit-code" in args:
                return GitResult(2, "", "")
            return GitResult(0, ("\n".join(matched) + "\n") if matched else "", "")
        if subcmd == "cat-file":
            lines = [
                f"{s} {'commit' if s in self.local_commits else 'missing'}"
                for s in (input_text or "").splitlines()
                if s.strip()
            ]
            return GitResult(0, "\n".join(lines) + "\n", "")
        if subcmd == "fetch":
            for arg in args[2:]:
                if arg in self.remote_refs:
                    self.local_commits.add(self.remote_refs[arg])
            return GitResult(0, "", "")
        if subcmd == "show":
            commit_sha, filename = args[1].split(":", 1)
            blob_sha = self.trees[self.commits[commit_sha]][filename]
            return GitResult(0, self.blobs[blob_sha], "")
        return None

    def __call__(
        self,
        args: list[str],
        *,
        cwd: str | Path | None,
        check: bool = True,
        env: dict[str, str] | None = None,
        isolate_git_env: bool = True,
        input_text: str | None = None,
    ) -> GitResult:
        del cwd, env, isolate_git_env
        subcmd = args[0] if args else ""
        if subcmd == "remote":
            out = (
                "https://example.test/org/repo.git\n"
                if "get-url" in args
                else "origin\n"
            )
            return GitResult(0, out, "")
        if subcmd == "rev-parse":
            if "--show-toplevel" in args and "--git-common-dir" in args:
                return GitResult(
                    0, f"{self.repo_root}\n{self.repo_root / '.git'}\n", ""
                )
            if "--git-common-dir" in args:
                return GitResult(0, ".git\n", "")
            if "--show-toplevel" in args:
                return GitResult(0, f"{self.repo_root}\n", "")
            if any(a.endswith("^{tree}") for a in args):
                return GitResult(0, f"{self.tree_sha}\n", "")
            return GitResult(0, f"{self.head_sha}\n", "")
        if subcmd in {"merge-base", "rev-list"}:
            return GitResult(0, "1\n" if subcmd == "rev-list" else "", "")
        if subcmd == "push":
            return self._handle_push(args, check=check)
        if obj := self._handle_object_cmd(subcmd, args, input_text):
            return obj
        if read := self._handle_read_cmd(subcmd, args, input_text):
            return read
        return GitResult(0, "", "")


class _RecordingDispatchTarget(DispatchTarget):
    """In-memory DispatchTarget recording every launch invocation without subprocesses."""

    target_name = "in-memory-test"

    def __init__(self) -> None:
        self.launched_issues: list[int] = []

    def launch(
        self,
        task: TaskMetadata,
        branch_name: str,
        worktree_path: Path,
        *,
        force_push: bool = False,
        execution_selection: ExecutionSelection | None = None,
        base_branch: str | None = None,
        launch_context: object | None = None,
    ) -> DispatchHandle:
        del worktree_path, force_push, execution_selection, base_branch, launch_context
        self.launched_issues.append(task.issue_number)
        return DispatchHandle(
            pid=9000 + len(self.launched_issues),
            branch_name=branch_name,
            issue_number=task.issue_number,
            started_at=1.0,
        )

    def is_complete(self, handle: DispatchHandle, forge: Forge | None = None) -> bool:
        del handle, forge
        return False

    def collect_usage(self, handle: DispatchHandle, **kwargs: Any) -> None:
        del handle, kwargs
        return None


def _issue_body(subtask_id: str, path: str, parent: int) -> str:
    return (
        f"## Footprint\n```yaml\nsubtask_id: {subtask_id}\n"
        f"footprint: [{path}]\nparent_issue_number: {parent}\n```\n"
    )


def _make_fi01_context(
    tmp_path: Path,
    forge: FaultInjectingForge,
    parent_num: int,
    child_num: int,
    labels: tuple[str, ...],
    pr_num: int | None,
) -> IntegrationContext:
    cfg = IntegratorConfig(
        parent_issue_number=parent_num,
        apply=True,
        child_review_gate="off",
        semantic_review_mode="off",
        stale_read_gate="off",
        forge=forge,
    )
    child_sha = "c" * 40
    branch_name = f"task/issue-{child_num}-task-a"
    task = Task(
        issue_number=child_num,
        subtask_id="task-a",
        footprint=("src/a.py",),
        symbols=(),
        risk=False,
        priority="medium",
        progress_partial=False,
        created_at="2026-12-09T00:00:00Z",
        status_labels=labels,
        parent_number=parent_num,
    )
    proof = TaskIntegrationProof(
        issue_number=child_num,
        subtask_id="task-a",
        branch_name=branch_name,
        source_sha=child_sha,
    )
    return IntegrationContext(
        config=cfg,
        repository_root=tmp_path,
        original_root=tmp_path,
        base_branch=cfg.base_branch,
        temp_branch=cfg.temp_branch,
        merged_tasks=["task-a"],
        merged_task_proofs={child_num: proof},
        active_done_tasks=[task],
        integration_pr_number=pr_num,
    )


def _receipt_comments(forge: FakeForge, issue_number: int) -> list[dict[str, Any]]:
    return [
        c
        for c in forge.comments.get(issue_number, [])
        if RECEIPT_MARKER in str(c.get("body", ""))
    ]


def _make_fi02_context(
    tmp_path: Path,
    forge: FaultInjectingForge,
    parent_num: int,
    identity: Any,
    child_num: int,
) -> IntegrationContext:
    cfg = IntegratorConfig(
        parent_issue_number=parent_num,
        apply=True,
        child_review_gate="off",
        semantic_review_mode="off",
        stale_read_gate="off",
        forge=forge,
    )
    task = Task(
        issue_number=child_num,
        subtask_id="task-a",
        footprint=("src/a.py",),
        symbols=(),
        risk=False,
        priority="medium",
        progress_partial=False,
        created_at="2026-12-09T00:00:00Z",
        status_labels=(StatusLabel.DONE.value,),
        parent_number=parent_num,
    )
    return IntegrationContext(
        config=cfg,
        repository_root=tmp_path,
        original_root=tmp_path,
        base_branch=cfg.base_branch,
        temp_branch=identity.temp_branch,
        merged_tasks=["task-a"],
        active_done_tasks=[task],
        attempt_identity=identity,
    )


def _wire_fi03_in_memory(
    monkeypatch: pytest.MonkeyPatch,
    branch_port: FakeGitBranchPort,
) -> None:
    monkeypatch.setattr(
        rebase_phase, "list_remote_branches", branch_port.list_remote_branches
    )
    monkeypatch.setattr(
        rebase_phase, "ensure_parent_branch", branch_port.ensure_parent_branch
    )
    monkeypatch.setattr(
        worktree_prep, "local_or_remote_branch_exists", lambda *_a, **_kw: False
    )


def _seed_fi04_state(
    tmp_path: Path, inner: _SyncingFakeForge
) -> tuple[int, int, int, RunState, dict[int, Task], FakeGcRuntimePorts]:
    parent_num = inner.create_issue(
        "[EPIC] Fault injection",
        "<!-- orchestune:decomposition-plan-parent -->\n# Parent",
    )
    done_num = inner.create_issue(
        "Done task",
        _issue_body("task-done", "src/done.py", parent_num),
        labels=(StatusLabel.IN_PROGRESS.value,),
    )
    wip_num = inner.create_issue(
        "WIP task",
        _issue_body("task-wip", "src/wip.py", parent_num),
        labels=(StatusLabel.IN_PROGRESS.value,),
    )
    outcome = OutcomeRecord(
        result="done",
        issue=done_num,
        pr=42,
        head_sha="d" * 40,
    )
    inner.add_comment(done_num, outcome.render())
    done_wt = tmp_path / "worktrees" / f"task-issue-{done_num}-task-done"
    wip_wt = tmp_path / "worktrees" / f"task-issue-{wip_num}-task-wip"
    done_wt.mkdir(parents=True, exist_ok=True)
    wip_wt.mkdir(parents=True, exist_ok=True)
    active_done = make_active_worktree(
        issue_number=done_num,
        branch=f"task/issue-{done_num}-task-done",
        worktree_path=str(done_wt),
        declared_footprint=("src/done.py",),
        base_branch=f"origin/parent/issue-{parent_num}",
        pid=1001,
        started_at=time.time() - 10.0,
    )
    active_wip = make_active_worktree(
        issue_number=wip_num,
        branch=f"task/issue-{wip_num}-task-wip",
        worktree_path=str(wip_wt),
        declared_footprint=("src/wip.py",),
        base_branch=f"origin/parent/issue-{parent_num}",
        pid=2002,
        started_at=time.time() - 10.0,
    )
    run_state = RunState(
        active_worktrees={str(done_num): active_done, str(wip_num): active_wip}
    )
    tasks_by_issue = {
        done_num: make_task_record(
            done_num,
            subtask_id="task-done",
            footprint=("src/done.py",),
            status_labels=(StatusLabel.IN_PROGRESS.value,),
        ),
        wip_num: make_task_record(
            wip_num,
            subtask_id="task-wip",
            footprint=("src/wip.py",),
            status_labels=(StatusLabel.IN_PROGRESS.value,),
        ),
    }
    ports = FakeGcRuntimePorts(
        alive_pids={2002},
        new_commits={(str(done_wt), f"origin/parent/issue-{parent_num}"): True},
    )
    return parent_num, done_num, wip_num, run_state, tasks_by_issue, ports


def test_fi01_child_pr_merged_close_failure_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FI-01: close_issue failure after parent merge recovers in Cycle 2 with 1 push and 1 receipt."""
    inner = _SyncingFakeForge()
    parent_num = inner.create_issue(
        "[EPIC] Fault injection",
        "<!-- orchestune:decomposition-plan-parent -->\n# Parent",
    )
    child_num = inner.create_issue(
        "Child task",
        _issue_body("task-a", "src/a.py", parent_num),
        labels=(StatusLabel.DONE.value,),
    )
    pr_num = inner.create_pull_request(
        f"integration/temp-parent-issue-{parent_num}-run1",
        f"parent/issue-{parent_num}",
        "Integrate task-a",
        "body",
    )
    git_store = _InMemoryGitStore(repo_root=tmp_path)
    plan = FaultPlan().add(
        FaultRule(
            target="close_issue",
            error=ForgeError("HTTP 500 Internal Server Error"),
            on_call=1,
            timing="before",
        )
    )
    git_runner = FaultInjectingGitRunner(plan, delegate=git_store).install(
        monkeypatch,
        modules=(
            integrator_automerge,
            integrator_close,
            integrator_finalization,
            integrator_attempt,
        ),
    )
    forge = FaultInjectingForge(inner, plan)
    harness = TwoCycleHarness(tmp_path, forge, plan, git_runner)

    ctx1 = _make_fi01_context(
        tmp_path, forge, parent_num, child_num, (StatusLabel.DONE.value,), pr_num
    )
    rep1 = AutoMergeChildIntegrationStep().execute(ctx1)
    plan.assert_triggered("close_issue", min_count=1)
    assert rep1["closed_issues"] == []
    assert inner.issues[child_num].state == "OPEN"
    assert "integration:included" in inner.get_issue_labels(child_num)
    assert len(_receipt_comments(inner, child_num)) == 1
    parent_pushes_before = [
        c
        for c in git_store.push_calls
        if f"refs/heads/parent/issue-{parent_num}" in c[-1]
    ]
    assert len(parent_pushes_before) == 1

    harness.wipe_volatile_state()
    ctx2 = _make_fi01_context(
        tmp_path, forge, parent_num, child_num, inner.get_issue_labels(child_num), None
    )
    rep2 = harness.run_recovery_cycle(lambda: RetryChildIssueCloseStep().execute(ctx2))
    assert rep2["retried_closed_issues"] == [child_num]
    assert ctx2.active_done_tasks == []
    assert inner.issues[child_num].state == "CLOSED"
    assert len(_receipt_comments(inner, child_num)) == 1
    parent_pushes_after = [
        c
        for c in git_store.push_calls
        if f"refs/heads/parent/issue-{parent_num}" in c[-1]
    ]
    assert len(parent_pushes_after) == 1


def test_fi02_parent_cas_push_crash_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FI-02: SIGKILL after CAS temp-branch push adopts remote ref in Cycle 2 with no duplicate PR."""
    inner = _SyncingFakeForge()
    parent_num = inner.create_issue(
        "[EPIC] Fault injection",
        "<!-- orchestune:decomposition-plan-parent -->\n# Parent",
    )
    child_num = inner.create_issue(
        "Child task",
        _issue_body("task-a", "src/a.py", parent_num),
        labels=(StatusLabel.DONE.value,),
    )
    identity = build_attempt_identity(
        parent_num,
        "b" * 40,
        (ChildSourceRef(child_num, "task-a", "c" * 40),),
    )
    git_store = _InMemoryGitStore(repo_root=tmp_path)
    plan = FaultPlan().add(
        FaultRule(
            target="git:push",
            error=SimulatedCrash("SIGKILL after CAS push"),
            on_call=1,
            timing="after",
        )
    )
    git_runner = FaultInjectingGitRunner(plan, delegate=git_store).install(
        monkeypatch, modules=(integrator_steps, integrator_attempt)
    )
    forge = FaultInjectingForge(inner, plan)
    harness = TwoCycleHarness(tmp_path, forge, plan, git_runner)

    ctx1 = _make_fi02_context(tmp_path, forge, parent_num, identity, child_num)
    harness.run_faulty_cycle(
        lambda: PushTempBranchStep().execute(ctx1), expected_error=SimulatedCrash
    )
    plan.assert_triggered("git:push", min_count=1)
    assert f"refs/heads/{identity.temp_branch}" in git_store.remote_refs
    assert inner.list_open_prs() == []

    (tmp_path / "worktrees" / "temp").mkdir(parents=True, exist_ok=True)
    harness.wipe_volatile_state(remove_worktrees=True)

    ctx2 = _make_fi02_context(tmp_path, forge, parent_num, identity, child_num)
    push_rep2 = harness.run_recovery_cycle(lambda: PushTempBranchStep().execute(ctx2))
    assert push_rep2["status"] == IntegrationStatus.SUCCESS
    pr_rep2 = EnsureIntegrationPrStep().execute(ctx2)
    assert pr_rep2["status"] == IntegrationStatus.SUCCESS
    first_pr = pr_rep2["integration_pr_number"]
    assert isinstance(first_pr, int)

    ctx3 = _make_fi02_context(tmp_path, forge, parent_num, identity, child_num)
    pr_rep3 = EnsureIntegrationPrStep().execute(ctx3)
    assert pr_rep3["integration_pr_number"] == first_pr
    matching_prs = [
        pr for pr in inner.list_open_prs() if pr.head_ref == identity.temp_branch
    ]
    assert len(matching_prs) == 1


def test_fi03_launch_label_or_lease_update_failure_no_duplicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FI-03: add_label failure after launch + run_state wipe does not double-launch in Cycle 2."""
    inner = _SyncingFakeForge()
    parent_num = inner.create_issue(
        "[EPIC] Fault injection",
        "<!-- orchestune:decomposition-plan-parent -->\n# Parent",
    )
    child_num = inner.create_issue(
        "Queued task",
        _issue_body("task-a", "src/a.py", parent_num),
        labels=(StatusLabel.QUEUED.value,),
    )
    inner.set_label_actor(child_num, StatusLabel.QUEUED.value, "maintainer")
    inner.actor_permissions["maintainer"] = "write"
    git_store = _InMemoryGitStore(repo_root=tmp_path)
    plan = FaultPlan().add(
        FaultRule(
            target="add_label",
            error=ForgeError("HTTP 503 Service Unavailable"),
            on_call=1,
            timing="before",
        )
    )
    git_runner = FaultInjectingGitRunner(plan, delegate=git_store).install(
        monkeypatch,
        modules=(scheduling_phase, gc_phase, cycle_run, launch_service, claim_service),
    )
    monkeypatch.setattr(claim_service, "run_git", git_runner)
    forge = FaultInjectingForge(inner, plan)
    harness = TwoCycleHarness(tmp_path, forge, plan, git_runner)
    branch_port = FakeGitBranchPort(
        remote_branches=[f"origin/parent/issue-{parent_num}"]
    )
    _wire_fi03_in_memory(monkeypatch, branch_port)
    target = _RecordingDispatchTarget()
    cfg = make_dispatcher_config(
        tmp_path,
        parent_issue_number=parent_num,
        apply=True,
        max_concurrent=2,
        max_launches_per_window=4,
        remote_lease_ttl_seconds=1800,
        dispatch_target=target,
        forge=forge,
    )

    report1 = run_dispatch_cycle(cfg)
    plan.assert_triggered("add_label", min_count=1)
    assert report1.selected == []
    assert target.launched_issues == []
    assert lease_ref_for_issue(child_num) in git_store.remote_refs
    assert StatusLabel.QUEUED.value in inner.get_issue_labels(child_num)

    harness.wipe_volatile_state()
    report2 = harness.run_recovery_cycle(lambda: run_dispatch_cycle(cfg))
    assert len(target.launched_issues) <= 1
    assert target.launched_issues == []
    assert report2.selected == []
    assert lease_ref_for_issue(child_num) in git_store.remote_refs


def test_fi04_gc_partial_fetch_failure_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FI-04: GC partial Forge 403 holds fail-closed in Cycle 1 and completes safely in Cycle 2."""
    inner = _SyncingFakeForge()
    parent_num, done_num, wip_num, run_state, tasks_by_issue, ports = _seed_fi04_state(
        tmp_path, inner
    )
    git_store = _InMemoryGitStore(repo_root=tmp_path)
    plan = FaultPlan().add(
        FaultRule(
            target="list_comments",
            error=ForgeError("HTTP 403 API rate limit exceeded"),
            on_call=frozenset(range(1, 10)),
            timing="before",
            predicate=lambda args, _kw: bool(args) and args[0] == done_num,
        )
    )
    git_runner = FaultInjectingGitRunner(plan, delegate=git_store).install(
        monkeypatch,
        modules=(gc_phase, gc_service, gc_completion, gc_completion_policy, gc_git),
    )
    forge = FaultInjectingForge(inner, plan)
    harness = TwoCycleHarness(tmp_path, forge, plan, git_runner)
    cfg = make_dispatcher_config(
        tmp_path,
        parent_issue_number=parent_num,
        apply=True,
        forge=forge,
    )
    save_run_state(run_state, cfg.run_state_path, now=harness.now)

    del tasks_by_issue
    branch_port = FakeGitBranchPort(
        remote_branches=[f"origin/parent/issue-{parent_num}"]
    )
    _wire_fi03_in_memory(monkeypatch, branch_port)
    monkeypatch.setattr(
        gc_completion,
        "worktree_has_uncommitted_changes",
        ports.worktree_has_uncommitted_changes,
    )
    monkeypatch.setattr(
        gc_completion, "worktree_has_new_commits", ports.worktree_has_new_commits
    )
    monkeypatch.setattr(gc_completion, "remove_worktree", ports.remove_worktree)
    for mod in (
        gc_completion,
        gc_zombies,
        gc_rule_chain,
        gc_usage_limit,
        execution_repair,
        consistency_adapters,
    ):
        monkeypatch.setattr(mod, "is_process_alive", ports.is_process_alive)

    rep1 = run_dispatch_cycle(cfg)
    plan.assert_triggered("list_comments", min_count=1)
    assert any(
        getattr(e, "issue_number", None) == done_num
        and getattr(e, "action", None) == "completion_skipped_forge_error"
        for e in rep1.completion_events
    ), f"unexpected completion_events: {rep1.completion_events!r}"
    assert StatusLabel.IN_PROGRESS.value in inner.get_issue_labels(done_num)
    assert StatusLabel.QUEUED.value not in inner.get_issue_labels(done_num)
    assert inner.issues[done_num].state == "OPEN"
    assert ports.removed_worktrees == []

    rep2 = harness.run_recovery_cycle(lambda: run_dispatch_cycle(cfg))
    assert any(
        getattr(e, "issue_number", None) == done_num
        and getattr(e, "action", None) == "completed"
        for e in rep2.completion_events
    )
    assert StatusLabel.DONE.value in inner.get_issue_labels(done_num)
    assert StatusLabel.IN_PROGRESS.value in inner.get_issue_labels(wip_num)
    assert len(ports.removed_worktrees) == 1
    assert str(done_num) in ports.removed_worktrees[0]["worktree_path"]
