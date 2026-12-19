"""Tests for Python bytecode suppression in local CI and agent subprocesses (#2577)."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest

from orchestune.infra.git_cli import run_git
from orchestune.infra.local_agent import LocalAgentRunner
from orchestune.infra.local_process_env import (
    PYTHONDONTWRITEBYTECODE_ENV,
    build_local_process_env,
)
from orchestune.infra.managed_process import (
    ManagedProcessResult,
    ManagedProcessSpec,
    ProcessOutcome,
    get_default_runner,
)
from orchestune.local.contracts import TrialError, state_plan_digest
from orchestune.local.models import (
    AgentInfo,
    AgentPayload,
    AgentRequest,
    AttemptInput,
    AttemptKind,
    AttemptResult,
    Budget,
    Change,
    Checkpoint,
    DisciplineStatus,
    Evidence,
    ImplementationPayload,
    Observation,
    PlanPayload,
    ProcessRecord,
    ProcessStatus,
    RepositoryIdentity,
    RequestSnapshot,
    ReviewPayload,
    ReviewVerdict,
    TrialPhase,
    TrialPlan,
    TrialState,
    WorkspaceIdentity,
)
from orchestune.local.service import (
    ResumeRequest,
    StartRequest,
    TrialDependencies,
    _execute_ci,
    resume_trial,
    start_trial,
)
from orchestune.local.state import LocalTrialStore
from orchestune.local.workspace import LocalTrialWorkspace
from tests.test_local_service import (
    FakeAgentRunner,
    FakeProcessRunner,
    FakeStore,
    FakeWorkspace,
    _make_fake_deps,
)


class _RecordingProcessRunner:
    def __init__(
        self,
        *,
        on_run: Any | None = None,
    ) -> None:
        self.specs: list[ManagedProcessSpec] = []
        self._on_run = on_run

    def run(self, spec: ManagedProcessSpec) -> ManagedProcessResult:
        self.specs.append(spec)
        if self._on_run is not None:
            self._on_run(spec)
        return ManagedProcessResult(
            outcome=ProcessOutcome.SUCCESS,
            stage=spec.stage,
            returncode=0,
            elapsed_seconds=0.1,
            timeout_seconds=spec.timeout_seconds,
            stdout_tail="ok\n",
            stderr_tail="",
            stop_confirmed=True,
        )


def _make_approved_ci_state(
    tmp_path: Path,
    ci_argv: tuple[str, ...] = ("python3", "-m", "pytest", "-q"),
) -> TrialState:
    return TrialState(
        schema_version=1,
        trial_id="1" * 32,
        repository=RepositoryIdentity(
            source_root=str(tmp_path),
            primary_root=str(tmp_path),
            common_dir=str(tmp_path / ".git"),
            base_ref="main",
            base_sha="0" * 40,
        ),
        workspace=WorkspaceIdentity(
            implementation_path=str(tmp_path),
            review_path=str(tmp_path / "review"),
            branch="trial-1",
        ),
        request=RequestSnapshot(text="add slugify", digest="d" * 64),
        agent=AgentInfo(name="codex", executable="/bin/codex", version="1.0.0"),
        plan=TrialPlan(
            goal="add slugify",
            acceptance_criteria=("tests pass",),
            write_paths=("textutil.py", "test_textutil.py"),
            discipline_paths=(),
            discipline_notes=(),
            ci_argv=ci_argv,
            discipline_status=DisciplineStatus.COMPATIBLE,
        ),
        approved_plan_digest="p" * 64,
        approved_worktree_digest=None,
        approved_index_digest=None,
        phase=TrialPhase.IMPLEMENTING,
        checkpoint=Checkpoint.CI,
        reason=None,
        revision=1,
        budget=Budget(plan_revision=0, cycles_started=1, reviews_started=0),
        head_sha="a" * 40,
        pending_attempt=None,
        pending_git=None,
        attempt_ids=(),
        ci_evidence=None,
        review_evidence=None,
        findings=(),
        responses=(),
        stop_confirmations=(),
        controller=None,
        observation=Observation(
            started_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
            elapsed_seconds=0.0,
        ),
        decision=None,
    )


def _make_agent_request(
    tmp_path: Path,
    kind: AttemptKind,
) -> AgentRequest:
    cwd = tmp_path / "worktree"
    artifact_dir = cwd / ".orchestune" / "artifacts" / kind.value
    artifact_dir.mkdir(parents=True, exist_ok=True)
    return AgentRequest(
        input=AttemptInput(
            trial_id="1" * 32,
            attempt_id="2" * 32,
            kind=kind,
            input_head_sha="a" * 40,
            base_sha="0" * 40,
            plan_digest="p" * 64,
            plan_revision=0,
            cwd=str(cwd),
            artifact_dir=str(artifact_dir),
            started_at="2026-01-01T00:00:00Z",
        ),
        prompt="Run task",
        context={"goal": "test"},
        schema={"type": "object"},
    )


def _init_repo_without_gitignore(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    run_git(["init", "-b", "main"], cwd=path)
    run_git(["config", "user.name", "Test User"], cwd=path)
    run_git(["config", "user.email", "test@example.com"], cwd=path)
    # Isolate from global excludes so test never passes by accident.
    empty_excludes = path.parent / f"{path.name}-empty-excludes"
    empty_excludes.write_text("", encoding="utf-8")
    run_git(["config", "core.excludesFile", str(empty_excludes)], cwd=path)
    (path / "textutil.py").write_text(
        "def hello() -> str:\n    return 'hi'\n", encoding="utf-8"
    )
    run_git(["add", "textutil.py"], cwd=path)
    run_git(["commit", "-m", "initial commit"], cwd=path)
    return run_git(["rev-parse", "HEAD"], cwd=path).stdout.strip()


@pytest.mark.parametrize("initial", [None, "0", "", "1"])
def test_build_local_process_env_sets_and_overrides_bytecode_flag(
    initial: str | None,
) -> None:
    base: dict[str, str] = {"KEEP_ME": "yes"}
    if initial is not None:
        base[PYTHONDONTWRITEBYTECODE_ENV] = initial
    snapshot = dict(base)

    env = build_local_process_env(base)

    assert env[PYTHONDONTWRITEBYTECODE_ENV] == "1"
    assert env["KEEP_ME"] == "yes"
    assert base == snapshot
    assert env is not base


def test_build_local_process_env_copies_os_environ_without_mutating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ORCHESTUNE_TEST_KEEP", "preserved")
    monkeypatch.setenv(PYTHONDONTWRITEBYTECODE_ENV, "0")

    env = build_local_process_env()

    assert env[PYTHONDONTWRITEBYTECODE_ENV] == "1"
    assert env["ORCHESTUNE_TEST_KEEP"] == "preserved"
    assert os.environ[PYTHONDONTWRITEBYTECODE_ENV] == "0"


@pytest.mark.parametrize("parent_value", [None, "0", "", "1"])
def test_execute_ci_passes_bytecode_suppressed_env_and_preserves_argv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    parent_value: str | None,
) -> None:
    if parent_value is None:
        monkeypatch.delenv(PYTHONDONTWRITEBYTECODE_ENV, raising=False)
    else:
        monkeypatch.setenv(PYTHONDONTWRITEBYTECODE_ENV, parent_value)
    monkeypatch.setenv("ORCHESTUNE_CI_KEEP", "ok")

    deps, _store, _ws, _agents, _proc = _make_fake_deps(tmp_path)
    recorder = _RecordingProcessRunner()
    deps = TrialDependencies(
        store=deps.store,
        workspace=deps.workspace,
        agents=deps.agents,
        process_runner=recorder,
        clock=deps.clock,
        new_id=deps.new_id,
        controller_alive=deps.controller_alive,
    )
    ci_argv = ("python3", "-m", "pytest", "-q")
    state = _make_approved_ci_state(tmp_path, ci_argv=ci_argv)

    result = _execute_ci(state, deps)

    assert result.checkpoint == Checkpoint.REVIEW
    assert len(recorder.specs) == 1
    spec = recorder.specs[0]
    assert list(spec.args) == list(ci_argv)
    assert spec.env is not None
    assert spec.env[PYTHONDONTWRITEBYTECODE_ENV] == "1"
    assert spec.env["ORCHESTUNE_CI_KEEP"] == "ok"
    assert os.environ.get(PYTHONDONTWRITEBYTECODE_ENV) == parent_value


@pytest.mark.parametrize(
    "dirty_change",
    [
        "__pycache__/intentional.pyc",
        "untracked.txt",
        "textutil.py",
    ],
)
def test_execute_ci_still_rejects_dirty_worktree_including_pyc(
    tmp_path: Path,
    dirty_change: str,
) -> None:
    deps, _store, ws, _agents, _proc = _make_fake_deps(tmp_path)

    def _dirty_on_run(_spec: ManagedProcessSpec) -> None:
        ws.changes = (
            (Change(status="??", path=dirty_change),)
            if dirty_change != "textutil.py"
            else (Change(status="M", path=dirty_change),)
        )

    recorder = _RecordingProcessRunner(on_run=_dirty_on_run)
    deps = TrialDependencies(
        store=deps.store,
        workspace=ws,
        agents=deps.agents,
        process_runner=recorder,
        clock=deps.clock,
        new_id=deps.new_id,
        controller_alive=deps.controller_alive,
    )
    state = _make_approved_ci_state(tmp_path)

    with pytest.raises(TrialError) as exc_info:
        _execute_ci(state, deps)

    assert exc_info.value.code == "worktree_dirty"


@pytest.mark.parametrize("agent_name", ["codex", "claude"])
@pytest.mark.parametrize(
    "kind",
    [AttemptKind.PLAN, AttemptKind.IMPLEMENT, AttemptKind.FIX, AttemptKind.REVIEW],
)
def test_local_agent_run_passes_bytecode_suppressed_env_for_all_kinds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent_name: str,
    kind: AttemptKind,
) -> None:
    monkeypatch.setenv(PYTHONDONTWRITEBYTECODE_ENV, "0")
    monkeypatch.setenv("ORCHESTUNE_AGENT_KEEP", "kept")

    recorder = _RecordingProcessRunner()
    runner = LocalAgentRunner(runner=recorder)
    agent = AgentInfo(name=agent_name, executable=f"/bin/{agent_name}", version="1.0.0")
    req = _make_agent_request(tmp_path, kind)
    expected_cmd = runner.build_command(req, agent)

    runner.run(req, agent)

    assert len(recorder.specs) == 1
    spec = recorder.specs[0]
    assert tuple(spec.args) == expected_cmd
    assert spec.env is not None
    assert spec.env[PYTHONDONTWRITEBYTECODE_ENV] == "1"
    assert spec.env["ORCHESTUNE_AGENT_KEEP"] == "kept"
    assert os.environ[PYTHONDONTWRITEBYTECODE_ENV] == "0"
    if agent_name == "codex":
        expected_sandbox = (
            "read-only"
            if kind in (AttemptKind.PLAN, AttemptKind.REVIEW)
            else "workspace-write"
        )
        sandbox_idx = list(spec.args).index("--sandbox")
        assert spec.args[sandbox_idx + 1] == expected_sandbox


class _RealRepoFakeAgentRunner:
    def __init__(self, agent: AgentInfo) -> None:
        self._agent = agent

    def detect(self) -> tuple[AgentInfo, ...]:
        return (self._agent,)

    def run(self, req: AgentRequest, agent: AgentInfo) -> AttemptResult:
        cwd = Path(req.input.cwd)
        proc = ProcessRecord(
            outcome=ProcessStatus.SUCCESS,
            returncode=0,
            elapsed_seconds=0.1,
            timeout_seconds=60.0,
            stdout_tail="",
            stderr_tail="",
            stop_confirmed=True,
            detail="",
        )
        kind = req.input.kind
        inner: PlanPayload | ImplementationPayload | ReviewPayload
        if kind == AttemptKind.PLAN:
            inner = PlanPayload(
                plan=TrialPlan(
                    goal="add slugify",
                    acceptance_criteria=("pytest passes",),
                    write_paths=("textutil.py", "test_textutil.py"),
                    discipline_paths=(),
                    discipline_notes=(),
                    ci_argv=(sys.executable, "-m", "pytest", "-q"),
                    discipline_status=DisciplineStatus.COMPATIBLE,
                )
            )
        elif kind in (AttemptKind.IMPLEMENT, AttemptKind.FIX):
            (cwd / "textutil.py").write_text(
                "def slugify(text: str) -> str:\n    return text.strip().lower().replace(' ', '-')\n",
                encoding="utf-8",
            )
            (cwd / "test_textutil.py").write_text(
                "from textutil import slugify\n\n\ndef test_slugify() -> None:\n    assert slugify('Hello World') == 'hello-world'\n",
                encoding="utf-8",
            )
            inner = ImplementationPayload(summary="added slugify", responses=())
        elif kind == AttemptKind.REVIEW:
            inner = ReviewPayload(verdict=ReviewVerdict.PASS, findings=())
        else:
            raise ValueError(f"Unexpected kind: {kind}")
        agent_payload = AgentPayload(
            schema_version=1,
            trial_id=req.input.trial_id,
            attempt_id=req.input.attempt_id,
            kind=kind,
            input_head_sha=req.input.input_head_sha,
            plan_digest=req.input.plan_digest,
            payload=inner,
        )
        return AttemptResult(
            schema_version=1,
            input=req.input,
            process=proc,
            agent_payload=agent_payload,
            ended_at="2026-01-01T00:00:00Z",
        )


@pytest.mark.integration
def test_real_git_repo_pytest_ci_reaches_ready_without_bytecode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PYTHONDONTWRITEBYTECODE_ENV, raising=False)
    repo = tmp_path / "repo"
    _init_repo_without_gitignore(repo)

    ws = LocalTrialWorkspace()
    repo_id = ws.discover(str(repo))
    store = LocalTrialStore(repo_id.common_dir, repo_id.primary_root)
    agent = AgentInfo(name="codex", executable="/bin/codex", version="1.0.0")
    id_counter = 0

    def _new_id() -> str:
        nonlocal id_counter
        id_counter += 1
        return f"{id_counter:032x}"

    deps = TrialDependencies(
        store=store,
        workspace=ws,
        agents=_RealRepoFakeAgentRunner(agent),
        process_runner=get_default_runner(),
        clock=lambda: "2026-01-01T00:00:00Z",
        new_id=_new_id,
        controller_alive=lambda _pid: True,
    )

    view1 = start_trial(
        StartRequest(repo=str(repo), request_text="add slugify", agent_name="codex"),
        deps,
    )
    assert view1.state is not None
    trial_id = view1.state.trial_id
    plan_dig = state_plan_digest(view1.state)

    view2 = resume_trial(
        ResumeRequest(trial_id=trial_id, approve_plan=plan_dig),
        deps,
    )
    assert view2.state is not None
    assert view2.effective_phase == TrialPhase.READY

    impl_path = Path(view2.state.workspace.implementation_path)
    assert list(impl_path.rglob("*.pyc")) == []
    assert list(impl_path.rglob("__pycache__")) == []
    assert run_git(["status", "--porcelain"], cwd=impl_path).stdout.strip() == ""
    assert not (impl_path / ".gitignore").exists()
    exclude_path = Path(view2.state.repository.common_dir) / "info" / "exclude"
    exclude_text = (
        exclude_path.read_text(encoding="utf-8") if exclude_path.exists() else ""
    )
    assert "__pycache__" not in exclude_text
    assert ".pyc" not in exclude_text


@pytest.mark.integration
def test_workspace_rejects_pyc_outside_write_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    head_sha = _init_repo_without_gitignore(repo)
    ws = LocalTrialWorkspace()
    repo_id = ws.discover(str(repo))
    ws_id = WorkspaceIdentity(
        implementation_path=str(repo),
        review_path=str(tmp_path / "review"),
        branch="main",
    )
    (repo / "textutil.py").write_text("x = 1\n", encoding="utf-8")
    pycache = repo / "__pycache__"
    pycache.mkdir()
    (pycache / "textutil.cpython-312.pyc").write_bytes(b"fake")

    state = TrialState(
        schema_version=1,
        trial_id="a" * 32,
        repository=repo_id,
        workspace=ws_id,
        request=RequestSnapshot(text="test", digest="d" * 64),
        agent=AgentInfo(name="codex", executable="codex", version="1.0"),
        plan=TrialPlan(
            goal="test",
            acceptance_criteria=("ok",),
            write_paths=("textutil.py",),
            discipline_paths=(),
            discipline_notes=(),
            ci_argv=("pytest",),
            discipline_status=DisciplineStatus.COMPATIBLE,
        ),
        approved_plan_digest=None,
        approved_worktree_digest=None,
        approved_index_digest=None,
        phase=TrialPhase.IMPLEMENTING,
        checkpoint=Checkpoint.IMPLEMENT,
        reason=None,
        revision=1,
        budget=Budget(plan_revision=0, cycles_started=1, reviews_started=0),
        head_sha=head_sha,
        pending_attempt=None,
        pending_git=None,
        attempt_ids=(),
        ci_evidence=None,
        review_evidence=None,
        findings=(),
        responses=(),
        stop_confirmations=(),
        controller=None,
        observation=Observation(
            started_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
            elapsed_seconds=0.0,
        ),
        decision=None,
    )

    with pytest.raises(TrialError) as exc_info:
        ws.stage_commit(state)

    assert exc_info.value.code == "out_of_scope"


def test_resume_rejects_pyc_added_after_ci_evidence(tmp_path: Path) -> None:
    store = FakeStore()
    ws = FakeWorkspace(tmp_path)
    agent = AgentInfo(name="codex", executable="/bin/codex", version="1.0.0")
    agents = FakeAgentRunner(agent, ws=ws)
    proc_runner = FakeProcessRunner()
    deps = TrialDependencies(
        store=store,
        workspace=ws,
        agents=agents,
        process_runner=proc_runner,
        clock=lambda: "2026-01-01T00:00:00Z",
        new_id=lambda: "1" * 32,
        controller_alive=lambda _pid: True,
    )
    state = _make_approved_ci_state(tmp_path)
    state_with_ev = TrialState(
        **{
            **state.__dict__,
            "checkpoint": Checkpoint.REVIEW,
            "ci_evidence": Evidence(
                attempt_id="c" * 32,
                base_sha=state.repository.base_sha,
                head_sha=state.head_sha,
                plan_digest=state.approved_plan_digest or "",
                ci_argv_digest="e" * 64,
                passed=True,
            ),
        }
    )
    ws.base_sha = state.repository.base_sha
    store.save(state_with_ev, expected_revision=None)
    ws.changes = (Change(status="??", path="__pycache__/late.pyc"),)

    view = resume_trial(ResumeRequest(trial_id=state.trial_id), deps)

    assert view.effective_phase == TrialPhase.NEEDS_ATTENTION
    assert view.reason == "worktree_dirty"
