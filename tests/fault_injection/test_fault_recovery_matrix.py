"""Tier 2 fault recovery matrix tests (real git two-cycle & step-by-step crash matrix)."""

from __future__ import annotations

import hashlib
import subprocess
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from orchestune.claim import remote_lease
from orchestune.claim import service as claim_service
from orchestune.claim.lease_contracts import (
    LEASE_SCHEMA_VERSION,
    LeaseOpStatus,
    RemoteLeaseRecord,
    lease_ref_for_issue,
)
from orchestune.claim.remote_lease import acquire_remote_lease, list_remote_leases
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
from orchestune.dispatch.targets import DispatchHandle, DispatchTarget
from orchestune.forge import Forge
from orchestune.infra import git_cli
from orchestune.infra.git_cli import GitResult, get_clean_git_env
from orchestune.labels import StatusLabel
from orchestune.ledger.run_state import RunState, save_run_state
from orchestune.outcome_record import OutcomeRecord
from orchestune.targets.contracts import ExecutionSelection
from orchestune.task_metadata import TaskMetadata
from orchestune.worktree_ops import preparation as worktree_prep
from tests.dispatch_io_ports_support import FakeGcRuntimePorts, FakeGitBranchPort
from tests.dispatch_test_factories import (
    make_active_worktree,
    make_dispatcher_config,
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
from tests.git_repo_test_support import (
    clone_template_git_repo,
    create_template_git_repo,
)

pytestmark = [pytest.mark.integration, pytest.mark.fault_matrix]

_FORGE_WRITE_METHODS = frozenset(
    {
        "ensure_labels",
        "create_issue",
        "update_issue_body",
        "update_issue_title",
        "close_issue",
        "add_label",
        "remove_label",
        "add_comment",
        "create_issue_comment",
        "add_sub_issue",
        "remove_sub_issue",
        "set_blocked_by",
        "remove_blocked_by",
        "create_pull_request",
        "update_pull_request",
        "merge_pull_request",
        "close_pull_request",
        "delete_branch",
    }
)


def _sha1_hex(payload: str) -> str:
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


class _SyncingFakeForge(FakeForge):
    """FakeForge syncing event_comments and comments for dispatcher/GC reads."""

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


class _RecordingWriteForge(_SyncingFakeForge):
    """FakeForge subclass recording ordered (method_name, per_method_call_index) writes."""

    def __init__(self) -> None:
        super().__init__()
        self.write_log: list[tuple[str, int]] = []
        self._write_counts: dict[str, int] = {}

    def __getattribute__(self, name: str) -> Any:
        attr = super().__getattribute__(name)
        if name in _FORGE_WRITE_METHODS and callable(attr):

            def _recorded(*args: Any, **kwargs: Any) -> Any:
                idx = self._write_counts.get(name, 0) + 1
                self._write_counts[name] = idx
                self.write_log.append((name, idx))
                return attr(*args, **kwargs)

            return _recorded
        return attr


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

    def __post_init__(self) -> None:
        (self.repo_root / ".git").mkdir(parents=True, exist_ok=True)

    def _handle_push(self, args: list[str], *, check: bool) -> GitResult:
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


def _run_real_git_cmd(args: list[str], cwd: Path) -> None:
    subprocess.run(
        ["git", "-c", "maintenance.auto=false", "-c", "gc.auto=0", *args],
        cwd=str(cwd),
        env=get_clean_git_env(),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def test_real_git_cas_push_crash_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Crash right after real git CAS push + run_state wipe recovers from origin ref."""
    template = create_template_git_repo(tmp_path / "template", with_initial_commit=True)
    remote_bare = tmp_path / "remote.git"
    subprocess.run(
        ["git", "clone", "--bare", str(template), str(remote_bare)],
        env=get_clean_git_env(),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    repo_root = clone_template_git_repo(template, tmp_path / "repo")
    _run_real_git_cmd(["remote", "add", "origin", str(remote_bare)], repo_root)
    _run_real_git_cmd(["fetch", "origin"], repo_root)

    inner = _SyncingFakeForge()
    parent_num = inner.create_issue(
        "[EPIC] Real git fault matrix",
        "<!-- orchestune:decomposition-plan-parent -->\n# Parent",
    )
    child_num = inner.create_issue(
        "Queued task",
        _issue_body("task-a", "src/a.py", parent_num),
        labels=(StatusLabel.QUEUED.value,),
    )
    inner.set_label_actor(child_num, StatusLabel.QUEUED.value, "maintainer")
    inner.actor_permissions["maintainer"] = "write"

    _run_real_git_cmd(
        ["push", "origin", f"HEAD:refs/heads/parent/issue-{parent_num}"], repo_root
    )

    real_run_git = git_cli.run_git
    plan = FaultPlan().add(
        FaultRule(
            target="git:push",
            error=SimulatedCrash("simulated crash right after CAS push"),
            on_call=1,
            timing="after",
        )
    )
    git_runner = FaultInjectingGitRunner(plan, delegate=real_run_git).install(
        monkeypatch,
        modules=(
            scheduling_phase,
            gc_phase,
            cycle_run,
            launch_service,
            claim_service,
            remote_lease,
        ),
    )
    monkeypatch.setattr(claim_service, "run_git", git_runner)

    branch_port = FakeGitBranchPort(
        remote_branches=[f"origin/parent/issue-{parent_num}"]
    )
    monkeypatch.setattr(
        rebase_phase, "list_remote_branches", branch_port.list_remote_branches
    )
    monkeypatch.setattr(
        rebase_phase, "ensure_parent_branch", branch_port.ensure_parent_branch
    )
    monkeypatch.setattr(
        worktree_prep, "local_or_remote_branch_exists", lambda *_a, **_kw: False
    )

    forge = FaultInjectingForge(inner, plan)
    harness = TwoCycleHarness(repo_root, forge, plan, git_runner)
    target = _RecordingDispatchTarget()
    cfg = make_dispatcher_config(
        repo_root,
        parent_issue_number=parent_num,
        apply=True,
        max_concurrent=2,
        max_launches_per_window=4,
        remote_lease_ttl_seconds=1800,
        dispatch_target=target,
        forge=forge,
    )
    save_run_state(RunState(), cfg.run_state_path, now=harness.now)
    assert cfg.run_state_path.exists()

    harness.run_faulty_cycle(lambda: run_dispatch_cycle(cfg))
    plan.assert_triggered("git:push", min_count=1)
    assert target.launched_issues == []

    plan.disable()
    leases = list_remote_leases(repo_root, remote="origin")
    assert any(
        entry.record is not None and entry.record.issue_number == child_num
        for entry in leases
    )

    competing = RemoteLeaseRecord(
        schema_version=LEASE_SCHEMA_VERSION,
        issue_number=child_num,
        parent_issue_number=parent_num,
        owner_kind="dispatch",
        claim_id="claim-competing",
        worker_id="other-worker",
        footprint=("src/a.py",),
        shared_contract=None,
        acquired_at="2026-12-09T00:00:00Z",
        expires_at="2026-12-09T01:00:00Z",
    )
    conflict_res = acquire_remote_lease(repo_root, competing, remote="origin")
    assert conflict_res.status == LeaseOpStatus.CONFLICT
    assert conflict_res.ref == lease_ref_for_issue(child_num)

    harness.wipe_volatile_state()
    assert not cfg.run_state_path.exists()

    report2 = harness.run_recovery_cycle(lambda: run_dispatch_cycle(cfg))
    assert report2.selected == []
    assert target.launched_issues == []


def _setup_matrix_case(
    case_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    plan: FaultPlan,
    *,
    forge_cls: type[_SyncingFakeForge] = _SyncingFakeForge,
) -> tuple[
    _SyncingFakeForge,
    TwoCycleHarness,
    _RecordingDispatchTarget,
    Any,
    int,
    int,
]:
    inner = forge_cls()
    parent_num = inner.create_issue(
        "[EPIC] Step-by-step crash matrix",
        "<!-- orchestune:decomposition-plan-parent -->\n# Parent",
    )
    done_num = inner.create_issue(
        "Done task",
        _issue_body("task-done", "src/done.py", parent_num),
        labels=(StatusLabel.IN_PROGRESS.value,),
    )
    queued_num = inner.create_issue(
        "Queued task",
        _issue_body("task-queued", "src/queued.py", parent_num),
        labels=(StatusLabel.QUEUED.value,),
    )
    inner.set_label_actor(queued_num, StatusLabel.QUEUED.value, "maintainer")
    inner.actor_permissions["maintainer"] = "write"
    inner.add_comment(
        done_num,
        OutcomeRecord(
            result="done",
            issue=done_num,
            pr=42,
            head_sha="d" * 40,
        ).render(),
    )

    done_wt = case_dir / "worktrees" / f"task-issue-{done_num}-task-done"
    done_wt.mkdir(parents=True, exist_ok=True)
    active_done = make_active_worktree(
        issue_number=done_num,
        branch=f"task/issue-{done_num}-task-done",
        worktree_path=str(done_wt),
        declared_footprint=("src/done.py",),
        base_branch=f"origin/parent/issue-{parent_num}",
        pid=1001,
        started_at=1_700_000_000.0 - 10.0,
    )
    run_state = RunState(active_worktrees={str(done_num): active_done})

    git_store = _InMemoryGitStore(repo_root=case_dir)
    git_runner = FaultInjectingGitRunner(plan, delegate=git_store).install(
        monkeypatch,
        modules=(
            scheduling_phase,
            gc_phase,
            gc_service,
            gc_completion,
            gc_completion_policy,
            gc_git,
            cycle_run,
            launch_service,
            claim_service,
            remote_lease,
        ),
    )
    monkeypatch.setattr(claim_service, "run_git", git_runner)

    branch_port = FakeGitBranchPort(
        remote_branches=[f"origin/parent/issue-{parent_num}"]
    )
    monkeypatch.setattr(
        rebase_phase, "list_remote_branches", branch_port.list_remote_branches
    )
    monkeypatch.setattr(
        rebase_phase, "ensure_parent_branch", branch_port.ensure_parent_branch
    )
    monkeypatch.setattr(
        worktree_prep, "local_or_remote_branch_exists", lambda *_a, **_kw: False
    )

    ports = FakeGcRuntimePorts(
        alive_pids=set(),
        new_commits={(str(done_wt), f"origin/parent/issue-{parent_num}"): True},
    )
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

    forge = FaultInjectingForge(inner, plan)
    harness = TwoCycleHarness(case_dir, forge, plan, git_runner)
    harness.install_virtual_clock(monkeypatch)
    target = _RecordingDispatchTarget()
    cfg = make_dispatcher_config(
        case_dir,
        parent_issue_number=parent_num,
        apply=True,
        max_concurrent=2,
        max_launches_per_window=4,
        remote_lease_ttl_seconds=1800,
        dispatch_target=target,
        forge=forge,
    )
    save_run_state(run_state, cfg.run_state_path, now=harness.now)
    return inner, harness, target, cfg, done_num, queued_num


def test_step_by_step_crash_matrix_converges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inject SimulatedCrash after every FakeForge write step (1..N) and verify convergence."""
    baseline_plan = FaultPlan()
    baseline_inner, _, baseline_target, baseline_cfg, done_num, queued_num = (
        _setup_matrix_case(
            tmp_path / "baseline",
            monkeypatch,
            baseline_plan,
            forge_cls=_RecordingWriteForge,
        )
    )
    assert isinstance(baseline_inner, _RecordingWriteForge)
    baseline_inner.write_log.clear()
    baseline_inner._write_counts.clear()

    run_dispatch_cycle(baseline_cfg)
    write_steps = list(baseline_inner.write_log)
    assert len(write_steps) >= 4
    assert baseline_target.launched_issues == [queued_num]
    assert StatusLabel.DONE.value in baseline_inner.get_issue_labels(done_num)

    for step_index, (method_name, call_index) in enumerate(write_steps, start=1):
        case_dir = tmp_path / f"step_{step_index}"
        plan = FaultPlan().add(
            FaultRule(
                target=method_name,
                on_call=call_index,
                timing="after",
                error=SimulatedCrash(
                    f"matrix step {step_index}: {method_name}#{call_index}"
                ),
            )
        )
        inner, harness, target, cfg, step_done_num, step_queued_num = (
            _setup_matrix_case(case_dir, monkeypatch, plan)
        )

        harness.run_faulty_cycle(partial(run_dispatch_cycle, cfg))
        plan.assert_triggered(method_name, min_count=1)

        harness.wipe_volatile_state()
        harness.run_recovery_cycle(partial(run_dispatch_cycle, cfg))
        run_dispatch_cycle(cfg)

        assert len(target.launched_issues) <= 1, (
            f"step {step_index} ({method_name}#{call_index}) double-launched: "
            f"{target.launched_issues}"
        )
        assert len(set(target.launched_issues)) == len(target.launched_issues)

        done_labels = set(inner.get_issue_labels(step_done_num))
        assert done_labels & {
            StatusLabel.DONE.value,
            StatusLabel.BLOCKED_HUMAN_REVIEW.value,
        }, (
            f"step {step_index} ({method_name}#{call_index}) did not converge: "
            f"done_labels={done_labels}"
        )

        queued_labels = set(inner.get_issue_labels(step_queued_num))
        assert queued_labels & {
            StatusLabel.QUEUED.value,
            StatusLabel.IN_PROGRESS.value,
            StatusLabel.BLOCKED_HUMAN_REVIEW.value,
        }, (
            f"step {step_index} ({method_name}#{call_index}) unexpected queued_labels="
            f"{queued_labels}"
        )
