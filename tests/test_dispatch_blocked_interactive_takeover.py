"""#1953: safe interactive takeover of completed blocked dispatch worktrees."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from orchestune.claim import service as claim_service
from orchestune.claim.contracts import ClaimRequest, ClaimStage, OwnerKind
from orchestune.claim.service import claim_task
from orchestune.claim.workspace import resolve_claim_workspace
from orchestune.complete import service as complete_service
from orchestune.complete.contracts import CompleteRequest
from orchestune.complete.service import complete_task
from orchestune.infra.git_cli import run_git
from orchestune.infra.process_utils import run_state_lock
from orchestune.labels import StatusLabel
from orchestune.ledger.active_records import (
    ActiveCompletionJournal,
    ActiveWorktreeCore,
    ClaimInfo,
    LaunchInfo,
)
from orchestune.ledger.completion_records import CompletionReplayReceipt
from orchestune.ledger.recovery_receipts import ReleaseReceipt
from orchestune.ledger.run_state import (
    ActiveWorktree,
    RunState,
    load_run_state_readonly,
    save_run_state,
)
from orchestune.models import IssueRecord, PrRecord
from orchestune.recovery import cli as recovery_cli
from orchestune.recovery.contracts import RecoveryRequest, RecoveryResult
from orchestune.recovery.service import recover_claim
from orchestune.review.markers import review_selection_marker
from orchestune.worktree_ops.claim_marker import (
    claim_marker_path,
    read_claim_marker,
    write_claim_marker,
)
from tests.claim_helpers import MockForge
from tests.complete_lifecycle_test_support import PublicationForge

ISSUE = 1939
BRANCH = "claude/issue-1939-dispatch-blocked-docs"
FOOTPRINT = ("README.md", "notes.txt")
OLD_CLAIM = "claim-dispatch-old"


class TakeoverForge(PublicationForge):
    def __init__(self) -> None:
        super().__init__()
        self.pr = PrRecord(
            1951,
            BRANCH,
            FOOTPRINT,
            base_ref="main",
            head_sha="a" * 40,
        )
        self.body = (
            "## Footprint\n\n"
            "```yaml\n"
            "subtask_id: dispatch-blocked-docs\n"
            "footprint:\n"
            "  - README.md\n"
            "  - notes.txt\n"
            "```\n"
        )

    def list_all_issue_comments(self, issue: int) -> list[dict[str, object]]:
        if issue == self.pr.number:
            return [{"body": review_selection_marker("skip", self.pr.head_sha)}]
        return list(self.comments)

    def get_issue(self, number: int) -> SimpleNamespace:
        return SimpleNamespace(number=number, body=self.body)

    def update_issue_body(self, number: int, body: str) -> None:
        self.body = body


@dataclass(frozen=True)
class DispatchBlockedEnv:
    repo: Path
    worktree: Path
    state_path: Path
    lock_path: Path
    base_sha: str
    active: ActiveWorktree
    forge: Any
    blocked_request: CompleteRequest
    blocked_completion_id: str


def _git(cwd: Path, *args: str) -> str:
    return run_git(list(args), cwd=cwd).stdout


def _snapshot(worktree: Path) -> tuple[str, str, str, str]:
    return (
        _git(worktree, "rev-parse", "HEAD"),
        _git(worktree, "status", "--porcelain", "--untracked-files=all"),
        _git(worktree, "diff", "--cached"),
        _git(worktree, "diff"),
    )


def _issue_record(
    footprint: tuple[str, ...] = FOOTPRINT,
    labels: tuple[str, ...] = (StatusLabel.QUEUED,),
) -> IssueRecord:
    paths = "".join(f"  - {path}\n" for path in footprint)
    return IssueRecord(
        number=ISSUE,
        title="[BUG] dispatch blocked takeover",
        body=(
            f"## Footprint\n\n```yaml\nsubtask_id: dispatch-blocked-docs\n"
            f"footprint:\n{paths}```\n"
        ),
        labels=labels,
        created_at="2026-10-01T00:00:00Z",
        state="OPEN",
    )


@pytest.fixture
def dispatch_blocked_env(tmp_path: Path) -> DispatchBlockedEnv:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", str(origin))
    _git(repo, "remote", "add", "origin", str(origin))
    (repo / "README.md").write_text("initial\n", encoding="utf-8")
    (repo / "outside.txt").write_text("untouched\n", encoding="utf-8")
    _git(repo, "add", "README.md", "outside.txt")
    _git(repo, "commit", "-m", "initial")
    _git(repo, "push", "-u", "origin", "main")

    worktree = repo / "worktrees" / BRANCH.replace("/", "-")
    worktree.parent.mkdir()
    _git(repo, "worktree", "add", "-b", BRANCH, str(worktree), "main")
    base_sha = _git(worktree, "rev-parse", "HEAD").strip()

    # Commit one in-footprint change to simulate an existing PR branch.
    (worktree / "README.md").write_text("dispatch pr work\n", encoding="utf-8")
    _git(worktree, "add", "README.md")
    _git(worktree, "commit", "-m", "dispatch work")

    workspace = resolve_claim_workspace(repo)
    active = ActiveWorktree.from_records(
        core=ActiveWorktreeCore(
            issue_number=ISSUE,
            branch=BRANCH,
            worktree_path=str(worktree),
            declared_footprint=FOOTPRINT,
            base_branch="main",
        ),
        launch=LaunchInfo(
            pid=None,
            started_at=100.0,
            launch_phase="launched",
            launch_attempt_id="attempt-1",
            profile="default",
            model="codex",
        ),
        claim=ClaimInfo(
            owner_kind="dispatch",
            claim_id=OLD_CLAIM,
            claim_stage="completed",
            base_ref="origin/main",
            base_sha=base_sha,
            reservation_kind="footprint",
            repository_id=workspace.repository_identity,
            claimed_at=90.0,
            owner_token_digest="d" * 64,
        ),
        completion=ActiveCompletionJournal(),
    )
    write_claim_marker(
        worktree,
        claim_id=OLD_CLAIM,
        branch=BRANCH,
        base_sha=base_sha,
        branch_created=True,
    )
    with run_state_lock(workspace.lock_path):
        save_run_state(
            RunState(active_worktrees={str(ISSUE): active}), workspace.run_state_path
        )

    forge: Any = TakeoverForge()
    forge.labels = {StatusLabel.IN_PROGRESS}
    blocked_req = CompleteRequest.blocked(
        ISSUE,
        "review-usage-limit",
        claim_id=OLD_CLAIM,
        worktree_root=worktree,
    )
    blocked_res = complete_task(blocked_req, forge=forge)
    assert blocked_res.success, blocked_res.failure
    assert blocked_res.completion_id is not None

    return DispatchBlockedEnv(
        repo=repo,
        worktree=worktree,
        state_path=workspace.run_state_path,
        lock_path=workspace.lock_path,
        base_sha=base_sha,
        active=load_run_state_readonly(workspace.run_state_path).active_worktrees[
            str(ISSUE)
        ],
        forge=forge,
        blocked_request=blocked_req,
        blocked_completion_id=blocked_res.completion_id,
    )


def _claim_interactive(
    env: DispatchBlockedEnv,
    monkeypatch: pytest.MonkeyPatch,
    issue: IssueRecord | None = None,
):
    request = ClaimRequest(
        issue_number=ISSUE,
        owner_kind=OwnerKind.INTERACTIVE,
        state_path=env.state_path,
    )
    monkeypatch.setattr(claim_service, "_perform_git_fetch", lambda *a, **kw: None)
    return claim_task(
        request,
        forge=MockForge({ISSUE: issue or _issue_record()}),
        cwd=env.repo,
    )


# --- Path A: recover --apply (release) -> status:queued -> interactive claim -> done ---


def test_recover_release_then_interactive_claim_and_done_preserves_old_outcome(
    dispatch_blocked_env: DispatchBlockedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = dispatch_blocked_env
    (env.worktree / "notes.txt").write_text("retained note\n", encoding="utf-8")
    before_worktree = _snapshot(env.worktree)

    released = recover_claim(
        RecoveryRequest(
            ISSUE,
            claim_id=OLD_CLAIM,
            reason="interactive takeover after review limit",
            apply=True,
        ),
        cwd=env.repo,
    )
    assert released.success and released.action == "released", released.reason

    outcome = _claim_interactive(env, monkeypatch)
    assert outcome.success, outcome.failure
    assert outcome.stage == ClaimStage.COMPLETED
    assert outcome.worktree_path == env.worktree
    assert outcome.claim_id not in (None, OLD_CLAIM)
    assert _snapshot(env.worktree) == before_worktree

    marker = read_claim_marker(env.worktree)
    assert marker is not None
    assert (marker["claim_id"], marker["branch"], marker["base_sha"]) == (
        outcome.claim_id,
        BRANCH,
        env.base_sha,
    )

    state = load_run_state_readonly(env.state_path)
    current = state.active_worktrees[str(ISSUE)]
    assert current.claim.owner_kind == "interactive"
    assert current.claim.claim_id == outcome.claim_id
    release_receipts = [
        r for r in state.recovery_receipts.values() if isinstance(r, ReleaseReceipt)
    ]
    assert len(release_receipts) == 1
    assert release_receipts[0].reclaim is not None
    assert release_receipts[0].reclaim.new_claim_id == outcome.claim_id
    assert release_receipts[0].reclaim.phase == "completed"

    # Commit and push the retained in-footprint work, then complete with done.
    _git(env.worktree, "add", "notes.txt")
    _git(env.worktree, "commit", "-m", "interactive follow-up")
    _git(env.worktree, "push", "-u", "origin", BRANCH)
    head_sha = _git(env.worktree, "rev-parse", "HEAD").strip()
    env.forge.pr = replace(env.forge.pr, head_sha=head_sha)
    env.forge.labels = {StatusLabel.IN_PROGRESS}
    old_receipts = dict(state.completion_replay_receipts)
    ci = SimpleNamespace(to_dict=lambda: {"head_sha": head_sha, "definition": "fixed"})
    monkeypatch.setattr(complete_service, "run_local_ci_if_needed", lambda *a, **kw: ci)
    monkeypatch.setattr(complete_service, "validate_ci_evidence", lambda *a, **kw: ci)
    done_res = complete_task(
        CompleteRequest.done(
            ISSUE,
            1951,
            reviewer="skip",
            claim_id=outcome.claim_id,
            worktree_root=env.worktree,
        ),
        forge=env.forge,
    )
    assert done_res.success, done_res.failure

    after_done = load_run_state_readonly(env.state_path)
    assert len(after_done.completion_replay_receipts) == 2
    for key, old in old_receipts.items():
        assert after_done.completion_replay_receipts[key] == old
    replay = complete_task(
        replace(env.blocked_request, completion_id=env.blocked_completion_id),
        forge=env.forge,
    )
    assert replay.success and replay.result == "blocked"


@pytest.mark.parametrize(
    "problem",
    [
        "running",
        "unfinished-publication",
        "non-blocked-release",
        "outside-footprint",
        "external-execution",
    ],
)
def test_recover_release_reclaim_rejects_unsafe_conditions(
    dispatch_blocked_env: DispatchBlockedEnv,
    monkeypatch: pytest.MonkeyPatch,
    problem: str,
) -> None:
    env = dispatch_blocked_env
    released = recover_claim(
        RecoveryRequest(
            ISSUE,
            claim_id=OLD_CLAIM,
            reason="interactive takeover",
            apply=True,
        ),
        cwd=env.repo,
    )
    assert released.success, released.reason

    raw = json.loads(env.state_path.read_text(encoding="utf-8"))
    receipt_key = next(
        k
        for k, v in raw["recovery_receipts"].items()
        if v.get("operation") == "release"
    )
    if problem == "running":
        raw["recovery_receipts"][receipt_key]["active"]["pid"] = os.getpid()
    elif problem == "unfinished-publication":
        raw["completion_replay_receipts"] = {}
    elif problem == "non-blocked-release":
        raw["recovery_receipts"][receipt_key]["active"]["completion_result"] = None
        raw["recovery_receipts"][receipt_key]["active"]["completion_id"] = None
        raw["recovery_receipts"][receipt_key]["active"]["completion_stage"] = None
        raw["recovery_receipts"][receipt_key]["active"]["completion_handoff_ready"] = (
            False
        )
    elif problem == "outside-footprint":
        (env.worktree / "outside.txt").write_text("rogue edit\n", encoding="utf-8")
    elif problem == "external-execution":
        raw["recovery_receipts"][receipt_key]["active"]["external_id"] = "ext-run-1"
    env.state_path.write_text(json.dumps(raw), encoding="utf-8")

    before_marker = claim_marker_path(env.worktree).read_bytes()
    outcome = _claim_interactive(env, monkeypatch)
    assert not outcome.success
    assert claim_marker_path(env.worktree).read_bytes() == before_marker


# --- Path B: recover --restart-blocked --takeover-dispatch -> done ---


def test_restart_blocked_takeover_dispatch_switches_to_interactive_and_completes_done(
    dispatch_blocked_env: DispatchBlockedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = dispatch_blocked_env
    env.forge.labels = {StatusLabel.IN_PROGRESS}
    (env.worktree / "notes.txt").write_text("retained note\n", encoding="utf-8")
    before_worktree = _snapshot(env.worktree)

    # Without --takeover-dispatch, dispatch claims remain rejected with a clear hint.
    plain = recover_claim(
        RecoveryRequest(
            ISSUE,
            claim_id=OLD_CLAIM,
            reason="resolved",
            restart_blocked=True,
            apply=True,
        ),
        cwd=env.repo,
        forge=env.forge,
    )
    assert not plain.success
    assert "--takeover-dispatch" in plain.reason

    # Preview leaves run_state and marker untouched.
    before_state = env.state_path.read_bytes()
    before_marker = claim_marker_path(env.worktree).read_bytes()
    preview = recover_claim(
        RecoveryRequest(
            ISSUE,
            claim_id=OLD_CLAIM,
            reason="human resolved review limit",
            restart_blocked=True,
            takeover_dispatch=True,
            apply=False,
        ),
        cwd=env.repo,
        forge=env.forge,
    )
    assert preview.success and preview.action == "would_restart_blocked", preview.reason
    assert env.state_path.read_bytes() == before_state
    assert claim_marker_path(env.worktree).read_bytes() == before_marker

    # Apply switches generation to interactive and clears dispatch launch state.
    request = RecoveryRequest(
        ISSUE,
        claim_id=OLD_CLAIM,
        reason="human resolved review limit",
        restart_blocked=True,
        takeover_dispatch=True,
        apply=True,
    )
    result = recover_claim(request, cwd=env.repo, forge=env.forge)
    assert result.success and result.action == "restarted_blocked", result.reason

    state = load_run_state_readonly(env.state_path)
    current = state.active_worktrees[str(ISSUE)]
    assert current.claim.owner_kind == "interactive"
    assert current.claim.claim_id not in (None, OLD_CLAIM)
    assert current.launch == LaunchInfo()
    assert current.completion.completion_id is None
    assert current.core == env.active.core
    assert _snapshot(env.worktree) == before_worktree
    new_marker = read_claim_marker(env.worktree)
    assert new_marker is not None
    assert current.claim.claim_id is not None
    assert new_marker["claim_id"] == current.claim.claim_id
    assert current.claim.claim_id in env.forge.body
    assert "interactive" in env.forge.body

    # Idempotent replay of the same request.
    retry = recover_claim(request, cwd=env.repo, forge=env.forge)
    assert retry.success and retry.action == "already_restarted_blocked"

    # Commit and push the retained in-footprint work, then complete with done; old blocked receipt stays intact.
    _git(env.worktree, "add", "notes.txt")
    _git(env.worktree, "commit", "-m", "interactive follow-up")
    _git(env.worktree, "push", "-u", "origin", BRANCH)
    head_sha = _git(env.worktree, "rev-parse", "HEAD").strip()
    env.forge.pr = replace(env.forge.pr, head_sha=head_sha)
    old_receipts = dict(state.completion_replay_receipts)
    ci = SimpleNamespace(to_dict=lambda: {"head_sha": head_sha, "definition": "fixed"})
    monkeypatch.setattr(complete_service, "run_local_ci_if_needed", lambda *a, **kw: ci)
    monkeypatch.setattr(complete_service, "validate_ci_evidence", lambda *a, **kw: ci)
    done_res = complete_task(
        CompleteRequest.done(
            ISSUE,
            1951,
            reviewer="skip",
            claim_id=current.claim.claim_id,
            worktree_root=env.worktree,
        ),
        forge=env.forge,
    )
    assert done_res.success, done_res.failure

    after_done = load_run_state_readonly(env.state_path)
    assert len(after_done.completion_replay_receipts) == 2
    for key, old in old_receipts.items():
        assert isinstance(old, CompletionReplayReceipt)
        assert after_done.completion_replay_receipts[key] == old
    replay = complete_task(
        replace(env.blocked_request, completion_id=env.blocked_completion_id),
        forge=env.forge,
    )
    assert replay.success and replay.result == "blocked"


@pytest.mark.parametrize(
    "problem",
    [
        "running",
        "unfinished-publication",
        "outside-footprint",
        "external",
        "blocked-label",
    ],
)
def test_restart_blocked_takeover_dispatch_rejects_unsafe_conditions(
    dispatch_blocked_env: DispatchBlockedEnv, problem: str
) -> None:
    env = dispatch_blocked_env
    env.forge.labels = {StatusLabel.IN_PROGRESS}
    state = load_run_state_readonly(env.state_path)
    current = state.active_worktrees[str(ISSUE)]
    if problem == "running":
        current.launch = replace(current.launch, pid=os.getpid())
    elif problem == "unfinished-publication":
        state.completion_replay_receipts.clear()
    elif problem == "outside-footprint":
        (env.worktree / "outside.txt").write_text("rogue edit\n", encoding="utf-8")
    elif problem == "external":
        current.launch = replace(current.launch, external_id="ext-1")
    elif problem == "blocked-label":
        env.forge.labels = {StatusLabel.BLOCKED}
    with run_state_lock(env.lock_path):
        save_run_state(state, env.state_path)

    before = env.state_path.read_bytes()
    result = recover_claim(
        RecoveryRequest(
            ISSUE,
            claim_id=OLD_CLAIM,
            reason="resolved",
            restart_blocked=True,
            takeover_dispatch=True,
            apply=True,
        ),
        cwd=env.repo,
        forge=env.forge,
    )
    assert not result.success
    assert env.state_path.read_bytes() == before


def test_restart_blocked_takeover_dispatch_resumes_after_crash(
    dispatch_blocked_env: DispatchBlockedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    from orchestune.recovery import blocked_restart

    env = dispatch_blocked_env
    env.forge.labels = {StatusLabel.IN_PROGRESS}
    request = RecoveryRequest(
        ISSUE,
        claim_id=OLD_CLAIM,
        reason="resolved",
        restart_blocked=True,
        takeover_dispatch=True,
        apply=True,
    )
    original = blocked_restart._persist
    writes = 0

    def interrupt_final_write(path, raw):
        nonlocal writes
        writes += 1
        if writes == 2:
            raise KeyboardInterrupt("simulated crash")
        original(path, raw)

    monkeypatch.setattr(blocked_restart, "_persist", interrupt_final_write)
    with pytest.raises(KeyboardInterrupt):
        recover_claim(request, cwd=env.repo, forge=env.forge)

    preview = recover_claim(
        replace(request, apply=False), cwd=env.repo, forge=env.forge
    )
    assert preview.success and preview.action == "would_resume_blocked_restart"

    monkeypatch.setattr(blocked_restart, "_persist", original)
    resumed = recover_claim(request, cwd=env.repo, forge=env.forge)
    assert resumed.success, resumed.reason
    current = load_run_state_readonly(env.state_path).active_worktrees[str(ISSUE)]
    assert current.claim.owner_kind == "interactive"
    assert current.launch == LaunchInfo()


def test_takeover_dispatch_cli_validation(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    requests: list[RecoveryRequest] = []

    def capture(request: RecoveryRequest) -> RecoveryResult:
        requests.append(request)
        return RecoveryResult(
            True, request.issue_number, "would_restart_blocked", "preview"
        )

    monkeypatch.setattr(recovery_cli, "recover_claim", capture)
    with pytest.raises(SystemExit) as err:
        recovery_cli.main(
            [
                "--issue",
                str(ISSUE),
                "--claim-id",
                OLD_CLAIM,
                "--reason",
                "resolved",
                "--takeover-dispatch",
            ]
        )
    assert err.value.code == 2
    capsys.readouterr()

    exit_code = recovery_cli.main(
        [
            "--issue",
            str(ISSUE),
            "--claim-id",
            OLD_CLAIM,
            "--reason",
            "resolved",
            "--restart-blocked",
            "--takeover-dispatch",
        ]
    )
    assert exit_code == 0
    assert requests[0].restart_blocked and requests[0].takeover_dispatch
