"""Tier 1 in-memory two-cycle fault recovery tests for Lease, Complete, Claim, and Provisioning (FI-05..FI-08)."""

from __future__ import annotations

import hashlib
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from orchestune.claim import next_selector
from orchestune.claim.contracts import ClaimOutcome, ClaimRequest
from orchestune.claim.lease_contracts import (
    LEASE_BLOB_FILENAME,
    LEASE_SCHEMA_VERSION,
    RemoteLeaseRecord,
    lease_ref_for_issue,
)
from orchestune.claim.next_selector import claim_next_task
from orchestune.claim.ownership import owner_token_digest
from orchestune.claim.remote_lease import list_remote_leases
from orchestune.complete import service as complete_service
from orchestune.complete.contracts import CompleteFailureReason, CompleteRequest
from orchestune.complete.journal import completion_journal_lock
from orchestune.complete.replay import find_replay
from orchestune.complete.service import complete_task
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.consistency_adapters import (
    _run_recovery_bookkeeping_boundary,
)
from orchestune.dispatch.gc import completion as gc_completion
from orchestune.dispatch.gc import completion_policy as gc_completion_policy
from orchestune.dispatch.gc import git as gc_git
from orchestune.dispatch.gc.completion import _finalize_completed_worktree
from orchestune.dispatch.locks import ExternalLockScanResult
from orchestune.dispatch.phase import gc as gc_phase
from orchestune.dispatch.phase import scheduling as scheduling_phase
from orchestune.dispatch.phase.gc import collect_expired_remote_leases
from orchestune.dispatch.phase.scheduling import run_scheduling_phase
from orchestune.dispatch.scoring import SchedulingResult, Task
from orchestune.forge import ForgeError
from orchestune.infra.git_cli import GitResult
from orchestune.labels import StatusLabel
from orchestune.ledger.active_records import (
    ActiveCompletionJournal,
    ActiveWorktreeCore,
    ClaimInfo,
    LaunchInfo,
)
from orchestune.ledger.run_state import (
    ActiveWorktree,
    RunState,
    load_run_state_readonly,
    save_run_state,
)
from orchestune.outcome_record import parse_from_comments
from orchestune.provisioning.flow import provision_issues
from orchestune.review.markers import review_selection_marker
from orchestune.task_metadata import TaskMetadata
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


class _CompleteFakeForge(FakeForge):
    """FakeForge subclass returning durable html_url on create_issue_comment and syncing comments."""

    def create_issue_comment(
        self,
        issue_number: int | str,
        body: str,
        author: str | None = None,
        user_type: str | None = None,
    ) -> dict[str, Any]:
        comment = super().create_issue_comment(
            issue_number, body, author=author, user_type=user_type
        )
        comment["html_url"] = f"https://example.test/comments/{comment['id']}"
        self.event_comments[-1]["html_url"] = comment["html_url"]
        self.comments.setdefault(int(issue_number), []).append(dict(comment))
        return comment


@dataclass
class _InMemoryGitStore:
    """Minimal in-memory Git object and remote-ref store for FaultInjectingGitRunner."""

    repo_root: Path
    head_sha: str = "a" * 40
    remote_refs: dict[str, str] = field(default_factory=dict)
    blobs: dict[str, str] = field(default_factory=dict)
    trees: dict[str, dict[str, str]] = field(default_factory=dict)
    commits: dict[str, str] = field(default_factory=dict)
    local_commits: set[str] = field(default_factory=set)
    worktrees_created: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        (self.repo_root / ".git").mkdir(parents=True, exist_ok=True)

    def seed_remote_lease(self, record: RemoteLeaseRecord) -> str:
        ref = lease_ref_for_issue(record.issue_number)
        blob_sha = _sha1_hex(f"blob:{record.to_canonical_json()}")
        self.blobs[blob_sha] = record.to_canonical_json()
        tree_sha = _sha1_hex(f"tree:{LEASE_BLOB_FILENAME}:{blob_sha}")
        self.trees[tree_sha] = {LEASE_BLOB_FILENAME: blob_sha}
        commit_sha = _sha1_hex(f"commit:{tree_sha}:{record.claim_id}")
        self.commits[commit_sha] = tree_sha
        self.remote_refs[ref] = commit_sha
        return commit_sha

    def _handle_push(self, args: list[str], *, check: bool) -> GitResult:
        lease_arg = next(a for a in args if a.startswith("--force-with-lease="))
        ref, expected = lease_arg.removeprefix("--force-with-lease=").split(":", 1)
        refspec = args[-1]
        if self.remote_refs.get(ref) != (expected or None):
            stderr = f"! [rejected] {ref} -> {ref} (stale info)"
            if check:
                raise subprocess.CalledProcessError(1, ["git", *args], stderr=stderr)
            return GitResult(returncode=1, stdout="", stderr=stderr)
        if refspec.startswith(":"):
            self.remote_refs.pop(ref, None)
        else:
            new_sha, _ = refspec.split(":", 1)
            self.remote_refs[ref] = new_sha
        return GitResult(returncode=0, stdout="", stderr="")

    def _handle_object_cmd(
        self, subcmd: str, args: list[str], input_text: str | None
    ) -> GitResult | None:
        if subcmd == "hash-object":
            text = input_text or ""
            sha = _sha1_hex(f"blob:{text}")
            self.blobs[sha] = text
            return GitResult(returncode=0, stdout=f"{sha}\n", stderr="")
        if subcmd == "mktree":
            meta, filename = (input_text or "").rstrip("\0").split("\t", 1)
            blob_sha = meta.split()[2]
            tree_sha = _sha1_hex(f"tree:{filename}:{blob_sha}")
            self.trees[tree_sha] = {filename: blob_sha}
            return GitResult(returncode=0, stdout=f"{tree_sha}\n", stderr="")
        if subcmd == "commit-tree":
            tree_sha = args[1]
            msg = args[3] if len(args) > 3 else ""
            commit_sha = _sha1_hex(f"commit:{tree_sha}:{msg}")
            self.commits[commit_sha] = tree_sha
            self.local_commits.add(commit_sha)
            return GitResult(returncode=0, stdout=f"{commit_sha}\n", stderr="")
        return None

    def _handle_read_cmd(
        self, subcmd: str, args: list[str], input_text: str | None
    ) -> GitResult | None:
        if subcmd == "ls-remote":
            prefix = args[-1].removesuffix("*")
            lines = [
                f"{sha}\t{ref}"
                for ref, sha in sorted(self.remote_refs.items())
                if ref.startswith(prefix)
            ]
            return GitResult(0, ("\n".join(lines) + "\n") if lines else "", "")
        if subcmd == "cat-file":
            lines = [
                f"{s} {'commit' if s in self.local_commits else 'missing'}"
                for s in (input_text or "").splitlines()
                if s.strip()
            ]
            return GitResult(0, "\n".join(lines) + "\n", "")
        if subcmd == "fetch":
            for ref in args[4:]:
                if ref in self.remote_refs:
                    self.local_commits.add(self.remote_refs[ref])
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
            if "--git-common-dir" in args:
                return GitResult(0, ".git\n", "")
            if "--show-toplevel" in args:
                return GitResult(0, f"{self.repo_root}\n", "")
            return GitResult(0, f"{self.head_sha}\n", "")
        if subcmd == "rev-list":
            return GitResult(0, "1\n", "")
        if subcmd == "worktree" and len(args) > 1 and args[1] == "add":
            self.worktrees_created.append(args[2] if len(args) > 2 else "")
            return GitResult(0, "", "")
        if subcmd == "push":
            return self._handle_push(args, check=check)
        if obj := self._handle_object_cmd(subcmd, args, input_text):
            return obj
        if read := self._handle_read_cmd(subcmd, args, input_text):
            return read
        return GitResult(0, "", "")


class _Fi05SchedulingCtx:
    """Minimal CycleContext test double exercising real _acquire_push_leases."""

    def __init__(self, cfg: DispatcherConfig, tasks: Sequence[TaskMetadata]) -> None:
        self.config = cfg
        self._tasks = tuple(tasks)
        self.launched: list[int] = []

    def tasks(self) -> tuple[TaskMetadata, ...]:
        return self._tasks

    def queued_tasks(self) -> tuple[TaskMetadata, ...]:
        return tuple(t for t in self._tasks if StatusLabel.QUEUED in t.status_labels)

    def blocked_tasks(self) -> tuple[TaskMetadata, ...]:
        return ()

    def in_progress_tasks(self) -> tuple[TaskMetadata, ...]:
        return ()

    def task(self, issue_number: int) -> TaskMetadata | None:
        return next((t for t in self._tasks if t.issue_number == issue_number), None)

    def launch_fact(self, _issue_number: int) -> None:
        return None

    def is_prior_merge_held(self, _issue_number: int) -> bool:
        return False

    def active_worktrees(self) -> dict[str, Any]:
        return {}

    def assess_dependencies(self, _issue_number: int) -> Any:
        return SimpleNamespace(unresolved=(), resolved=())

    def dependency_view(self) -> Any:
        return self

    def select_tasks(self, candidates: Sequence[TaskMetadata]) -> SchedulingResult:
        return SchedulingResult(
            selected=list(candidates),
            decisions=[],
            quota_slots_available=len(candidates),
        )

    def launch_tasks(
        self, selected: Sequence[TaskMetadata], _bases: Any, _cands: Any
    ) -> tuple[TaskMetadata, ...]:
        self.launched.extend(t.issue_number for t in selected)
        return tuple(selected)


def _make_task(
    issue_number: int,
    subtask_id: str,
    path: str,
    parent: int,
    status: str = StatusLabel.QUEUED.value,
) -> Task:
    return Task(
        issue_number=issue_number,
        subtask_id=subtask_id,
        footprint=(path,),
        symbols=(),
        risk=False,
        priority="medium",
        progress_partial=False,
        created_at="2026-12-09T00:00:00Z",
        status_labels=(status,),
        parent_number=parent,
    )


def _issue_body(subtask_id: str, path: str, parent: int) -> str:
    return (
        f"## Footprint\n```yaml\nsubtask_id: {subtask_id}\n"
        f"footprint: [{path}]\nparent_issue_number: {parent}\n```\n"
    )


def _build_fi06_active(
    issue_num: int, parent_num: int, tmp_path: Path
) -> ActiveWorktree:
    return ActiveWorktree.from_records(
        core=ActiveWorktreeCore(
            issue_number=issue_num,
            branch=f"task/issue-{issue_num}-task-1110",
            worktree_path=str(tmp_path),
            declared_footprint=("code.py",),
        ),
        launch=LaunchInfo(pid=None, started_at=1.0),
        claim=ClaimInfo(
            owner_kind="interactive",
            claim_id="claim-1110",
            claim_stage="active_saved",
            base_ref=f"parent/issue-{parent_num}",
            base_sha="b" * 40,
            repository_id="repo",
            claimed_at=1.0,
            owner_token_digest=owner_token_digest("token"),
        ),
        completion=ActiveCompletionJournal(
            completion_policy_config={"max_tokens_per_task": None, "source": "test"},
        ),
    )


def _seed_fi06_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, _CompleteFakeForge, CompleteRequest, int]:
    state_path = tmp_path / "run_state.json"
    inner = _CompleteFakeForge()
    parent_num = inner.create_issue("Parent EPIC", "# Parent")
    issue_num = inner.create_issue(
        "Complete target",
        _issue_body("task-1110", "code.py", parent_num),
        labels=(StatusLabel.IN_PROGRESS.value,),
    )
    inner._next_pr_number = 42
    pr_num = inner.create_pull_request(
        f"task/issue-{issue_num}-task-1110",
        f"parent/issue-{parent_num}",
        f"PR for #{issue_num}",
        f"Closes #{issue_num}",
    )
    inner.prs[pr_num] = replace(
        inner.prs[pr_num],
        head_sha="a" * 40,
        changed_files=("code.py",),
        closes_issue_numbers=(issue_num,),
    )
    inner.create_issue_comment(pr_num, review_selection_marker("skip", "a" * 40))
    active = _build_fi06_active(issue_num, parent_num, tmp_path)
    with completion_journal_lock(state_path):
        save_run_state(RunState(active_worktrees={str(issue_num): active}), state_path)
    workspace = SimpleNamespace(
        run_state_path=state_path, repository_identity="repo", repository_root=tmp_path
    )
    ci = SimpleNamespace(to_dict=lambda: {"head_sha": "a" * 40, "definition": "fixed"})
    monkeypatch.setattr(
        complete_service, "resolve_claim_workspace", lambda **_: workspace
    )
    monkeypatch.setattr(complete_service, "_check", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        complete_service, "validate_local_claim", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(complete_service, "_head_sha", lambda _p: "a" * 40)
    monkeypatch.setattr(complete_service, "run_local_ci_if_needed", lambda _r: ci)
    monkeypatch.setattr(complete_service, "validate_ci_evidence", lambda _r: ci)
    request = CompleteRequest.done(
        issue_num,
        pr=pr_num,
        reviewer="skip",
        owner_token="token",
        claim_id="claim-1110",
        state_path=state_path,
        worktree_root=tmp_path,
    )
    return state_path, inner, request, parent_num


def _reconcile_fi06_via_gc(
    issue_number: int,
    parent_num: int,
    state_path: Path,
    tmp_path: Path,
    forge: FaultInjectingForge,
    now: float,
) -> None:
    cfg = DispatcherConfig(
        parent_issue_number=parent_num,
        apply=True,
        run_state_path=state_path,
        events_log_path=tmp_path / "events.jsonl",
        worktree_root=tmp_path / "worktrees",
        forge=forge,
    )
    recovered_state = load_run_state_readonly(state_path)
    assert recovered_state.active_worktrees == {}
    _run_recovery_bookkeeping_boundary(recovered_state, cfg, now=now)
    restored = next(
        a
        for a in recovered_state.active_worktrees.values()
        if a.core.issue_number == issue_number
    )
    task_meta = _make_task(
        issue_number, "task-1110", "code.py", parent_num, StatusLabel.IN_PROGRESS.value
    )
    ports: Any = SimpleNamespace(
        remove_worktree=lambda *_a, **_kw: None,
        worktree_has_uncommitted_changes=lambda _p: False,
        worktree_has_new_commits=lambda *_a, **_kw: True,
        is_process_alive=lambda _pid: False,
        save_run_state=lambda *_a, **_kw: None,
    )
    event = _finalize_completed_worktree(
        restored,
        task_meta,
        cfg,
        progress=recovered_state,
        ports=ports,
    )
    assert event.action == "completed"


def _outcome_comments(forge: FakeForge, issue_number: int) -> list[dict[str, Any]]:
    return [
        c
        for c in forge.comments.get(issue_number, [])
        if parse_from_comments([c]) is not None
    ]


def _make_virtual_datetime_cls(harness: TwoCycleHarness) -> type[datetime]:
    class _VirtualDateTime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> _VirtualDateTime:
            return cls.fromtimestamp(harness.now, tz or UTC)

    return _VirtualDateTime


def _write_fi08_plan_and_template(tmp_path: Path, parent_num: int) -> tuple[Path, Path]:
    template_path = tmp_path / ".github" / "issue_template.md"
    template_path.parent.mkdir(parents=True, exist_ok=True)
    template_path.write_text(
        "# {{title}}\n\n{{description}}\n\n"
        "## Footprint\n```yaml\n"
        "subtask_id: {{subtask_id_yaml}}\n"
        "footprint: {{footprint}}\n"
        "symbols: {{symbols}}\n"
        "depends_on: {{depends_on}}\n"
        "shared_contract: {{shared_contract}}\n"
        "writes_shared_contract: {{writes_shared_contract}}\n"
        "parent_issue_number: {{parent_issue_number}}\n"
        "execution_profile: {{execution_profile}}\n"
        "```\n",
        encoding="utf-8",
    )
    plan_path = tmp_path / "plan.md"
    plan_path.write_text(
        "---\n"
        "title: Fault injection epic\n"
        f"parent_issue_number: {parent_num}\n"
        "subtasks:\n"
        "  - id: task-a\n"
        "    title: Existing task\n"
        "    description: Already provisioned\n"
        "    footprint: [a.py]\n"
        "    depends_on: []\n"
        "    priority: medium\n"
        "  - id: task-b\n"
        "    title: New task\n"
        "    description: Needs provisioning\n"
        "    footprint: [b.py]\n"
        "    depends_on: []\n"
        "    priority: medium\n"
        "---\n# Plan\n",
        encoding="utf-8",
    )
    return plan_path, template_path


def test_fi05_remote_lease_cas_conflict_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FI-05: CAS conflict on Issue A skips A without clobbering lease or blocking Issue B; Cycle 2 recovers."""
    inner = FakeForge()
    git_store = _InMemoryGitStore(repo_root=tmp_path)
    other_sha = git_store.seed_remote_lease(
        RemoteLeaseRecord(
            schema_version=LEASE_SCHEMA_VERSION,
            issue_number=201,
            parent_issue_number=2350,
            owner_kind="dispatch",
            claim_id="other-runner-claim",
            worker_id="other-worker",
            footprint=("other.py",),
            shared_contract=None,
            acquired_at="2026-12-09T00:00:00Z",
            expires_at="2026-12-09T04:00:00Z",
        )
    )
    ref_a, ref_b = lease_ref_for_issue(201), lease_ref_for_issue(202)
    plan = FaultPlan().add(
        FaultRule(
            target="git:push",
            error=subprocess.CalledProcessError(
                1,
                ["git", "push"],
                stderr=f"! [rejected] {ref_a} -> {ref_a} (stale info)",
            ),
            on_call=1,
            predicate=lambda args, _kw: any(ref_a in a for a in args[0]),
        )
    )
    git_runner = FaultInjectingGitRunner(plan, delegate=git_store).install(
        monkeypatch, modules=(scheduling_phase, gc_phase)
    )
    forge = FaultInjectingForge(inner, plan)
    harness = TwoCycleHarness(tmp_path, forge, plan, git_runner)
    run_state_path = tmp_path / "run_state.json"
    cfg = DispatcherConfig(
        parent_issue_number=2350,
        apply=True,
        remote_lease_ttl_seconds=1800,
        run_state_path=run_state_path,
        events_log_path=tmp_path / "events.jsonl",
        forge=forge,
    )
    task_a, task_b = (
        _make_task(201, "task-a", "a.py", 2350),
        _make_task(202, "task-b", "b.py", 2350),
    )

    ctx1 = _Fi05SchedulingCtx(cfg, (task_a, task_b))
    res1 = run_scheduling_phase(ctx1, ExternalLockScanResult([], []), [])  # type: ignore[arg-type]
    plan.assert_triggered("git:push", min_count=1)
    assert [t.issue_number for t in res1.selected] == [202]
    assert ctx1.launched == [202]
    assert any(
        s.issue_number == 201 and s.reason == "remote_lease_conflict"
        for s in res1.skips
    )
    assert git_store.remote_refs[ref_a] == other_sha and ref_b in git_store.remote_refs
    assert not run_state_path.exists()

    git_store.remote_refs.pop(ref_a, None)
    ctx2 = _Fi05SchedulingCtx(cfg, (task_a,))
    res2 = harness.run_recovery_cycle(
        lambda: run_scheduling_phase(ctx2, ExternalLockScanResult([], []), [])  # type: ignore[arg-type]
    )
    assert [t.issue_number for t in res2.selected] == [201]
    assert ctx2.launched == [201]
    assert git_store.remote_refs[ref_a] != other_sha


@pytest.mark.parametrize("wipe_run_state", [False, True])
def test_fi06_complete_post_comment_crash_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wipe_run_state: bool
) -> None:
    """FI-06: Crash immediately after completion comment converges with 1 comment and no status:in-progress."""
    state_path, inner, request, parent_num = _seed_fi06_environment(
        tmp_path, monkeypatch
    )
    plan = FaultPlan().add(
        FaultRule(
            target="create_issue_comment",
            error=SimulatedCrash("crash after completion comment"),
            on_call=1,
            timing="after",
        )
    )
    git_runner = FaultInjectingGitRunner(
        plan, delegate=_InMemoryGitStore(repo_root=tmp_path)
    ).install(
        monkeypatch,
        modules=(complete_service, gc_completion, gc_completion_policy, gc_git),
    )
    forge = FaultInjectingForge(inner, plan)
    harness = TwoCycleHarness(tmp_path, forge, plan, git_runner)

    harness.run_faulty_cycle(
        lambda: complete_task(request, forge=forge), expected_error=SimulatedCrash
    )
    plan.assert_triggered("create_issue_comment", min_count=1)
    assert len(_outcome_comments(inner, request.issue_number)) == 1
    assert StatusLabel.IN_PROGRESS.value in inner.get_issue_labels(request.issue_number)

    if not wipe_run_state:
        res2 = harness.run_recovery_cycle(lambda: complete_task(request, forge=forge))
        assert res2.success is True
        replay = find_replay(request, load_run_state_readonly(state_path), "repo")
        assert replay is not None and replay.success is True
    else:
        harness.wipe_volatile_state(state_files=("run_state.json",))
        fail_closed = harness.run_recovery_cycle(
            lambda: complete_task(request, forge=forge)
        )
        assert fail_closed.success is False and fail_closed.failure is not None
        assert fail_closed.failure.reason is CompleteFailureReason.CLAIM_NOT_FOUND
        _reconcile_fi06_via_gc(
            request.issue_number,
            parent_num,
            state_path,
            tmp_path,
            forge,
            harness.now,
        )

    assert len(_outcome_comments(inner, request.issue_number)) == 1
    final_labels = inner.get_issue_labels(request.issue_number)
    assert StatusLabel.IN_PROGRESS.value not in final_labels
    assert StatusLabel.DONE.value in final_labels


def test_fi07_claim_worktree_and_rollback_failure_ttl_reclaim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FI-07: Worktree failure + lease rollback failure leaves orphaned lease, reclaimed via virtual TTL."""
    inner = FakeForge()
    issue_num = inner.create_issue(
        "Claim target",
        _issue_body("task-fi07", "fi07.py", 2350),
        labels=(StatusLabel.QUEUED.value,),
    )
    ttl_seconds = 600
    plan = (
        FaultPlan()
        .add(
            FaultRule(
                target="git:worktree",
                error=OSError("disk full"),
                on_call=1,
                predicate=lambda args, _kw: "add" in args[0],
            )
        )
        .add(
            FaultRule(
                target="git:push",
                error=subprocess.CalledProcessError(
                    128, ["git", "push"], stderr="network down"
                ),
                on_call=2,
            )
        )
    )
    git_runner = FaultInjectingGitRunner(
        plan, delegate=_InMemoryGitStore(repo_root=tmp_path)
    ).install(monkeypatch, modules=(next_selector, gc_phase))
    forge = FaultInjectingForge(inner, plan)
    harness = TwoCycleHarness(tmp_path, forge, plan, git_runner)
    harness.install_virtual_clock(monkeypatch, sleep_modules=(next_selector, gc_phase))
    monkeypatch.setattr(next_selector, "datetime", _make_virtual_datetime_cls(harness))
    workspace = SimpleNamespace(
        repository_root=tmp_path, run_state_path=tmp_path / "run_state.json"
    )
    monkeypatch.setattr(
        next_selector, "resolve_claim_workspace", lambda *_a, **_kw: workspace
    )

    def _claim_task_fn(req: ClaimRequest, **_kw: Any) -> ClaimOutcome:
        git_runner(
            ["worktree", "add", str(tmp_path / f"wt-{req.issue_number}")], cwd=tmp_path
        )
        return ClaimOutcome(
            success=True,
            issue_number=req.issue_number,
            claim_id=req.claim_id,
            worktree_path=tmp_path / f"wt-{req.issue_number}",
        )

    harness.run_faulty_cycle(
        lambda: claim_next_task(
            apply=True,
            ttl_seconds=ttl_seconds,
            forge=forge,
            cwd=tmp_path,
            claim_task_fn=_claim_task_fn,
        ),
        expected_error=OSError,
    )
    plan.assert_triggered("git:worktree", min_count=1)
    plan.assert_triggered("git:push", min_count=1)
    assert len(list_remote_leases(tmp_path)) == 1

    harness.advance_clock(ttl_seconds + 60)
    reclaimed = harness.run_recovery_cycle(
        lambda: collect_expired_remote_leases(
            tmp_path, forge, (), apply=True, ttl_seconds=ttl_seconds, now=harness.now
        )
    )
    assert len(reclaimed) == 1 and reclaimed[0]["issue_number"] == issue_num
    assert reclaimed[0]["action"] == "released" and list_remote_leases(tmp_path) == ()

    outcome = claim_next_task(
        apply=True,
        ttl_seconds=ttl_seconds,
        forge=forge,
        cwd=tmp_path,
        claim_task_fn=_claim_task_fn,
    )
    assert outcome.success is True and outcome.issue_number == issue_num
    assert outcome.lease_ref == lease_ref_for_issue(issue_num)


def test_fi08_provisioning_lookup_failure_no_duplicate_issues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FI-08: Transient ForgeError during sub-issue lookup fails closed without duplicating task-a."""
    inner = FakeForge()
    parent_num = inner.create_issue(
        "[EPIC] Fault injection epic", "<!-- orchestune-parent -->\nParent body"
    )
    existing_a = inner.create_issue(
        "[FEAT] task-a: Existing task",
        _issue_body("task-a", "a.py", parent_num),
        labels=(StatusLabel.QUEUED.value,),
    )
    inner.add_sub_issue(parent_num, existing_a)
    plan_path, template_path = _write_fi08_plan_and_template(tmp_path, parent_num)

    plan = FaultPlan().add(
        FaultRule(
            target="list_sub_issues",
            error=ForgeError("HTTP 502 Bad Gateway"),
            on_call=1,
        )
    )
    forge = FaultInjectingForge(inner, plan)
    harness = TwoCycleHarness(tmp_path, forge, plan)
    harness.install_virtual_clock(monkeypatch)

    harness.run_faulty_cycle(
        lambda: provision_issues(
            plan_path,
            forge=forge,
            apply=True,
            template_path=template_path,
            repo_root=tmp_path,
            parent_issue=parent_num,
        ),
        expected_error=ForgeError,
    )
    plan.assert_triggered("list_sub_issues", min_count=1)
    assert len(inner.list_sub_issues(parent_num)) == 1

    result = harness.run_recovery_cycle(
        lambda: provision_issues(
            plan_path,
            forge=forge,
            apply=True,
            template_path=template_path,
            repo_root=tmp_path,
            parent_issue=parent_num,
        )
    )
    assert result.reused == {"task-a": existing_a}
    assert list(result.created.keys()) == ["task-b"]
    assert len(inner.list_sub_issues(parent_num)) == 2
