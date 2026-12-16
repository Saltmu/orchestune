from __future__ import annotations

import uuid
from dataclasses import replace
from pathlib import Path

import pytest

from orchestune.local.contracts import (
    AgentInfo,
    AgentPayload,
    AttemptInput,
    AttemptKind,
    AttemptResult,
    Checkpoint,
    DisciplineStatus,
    FindingResponse,
    ImplementationPayload,
    PlanPayload,
    ProcessRecord,
    ProcessStatus,
    TrialError,
    TrialPhase,
    TrialPlan,
)
from orchestune.local.models import Change, GitIntent
from orchestune.local.planning import validate_plan
from orchestune.local.service import (
    ResumeRequest,
    StartRequest,
    TrialDependencies,
    _reconcile_pending_git,
    inspect_trial,
    list_jobs,
    record_decision,
    resolve_job_id,
    resume_trial,
    start_trial,
)
from orchestune.local.state import LocalTrialStore
from tests.test_local_service import (
    FakeAgentRunner,
    FakeProcessRunner,
    FakeWorkspace,
    _make_fake_deps,
)


def _proc_rec(
    *,
    outcome: ProcessStatus = ProcessStatus.SUCCESS,
    returncode: int | None = 0,
    stop_confirmed: bool = True,
    elapsed_seconds: float = 1.0,
    timeout_seconds: float = 60.0,
    stdout_tail: str = "",
    stderr_tail: str = "",
    detail: str = "",
) -> ProcessRecord:
    return ProcessRecord(
        outcome=outcome,
        returncode=returncode,
        stop_confirmed=stop_confirmed,
        elapsed_seconds=elapsed_seconds,
        timeout_seconds=timeout_seconds,
        stdout_tail=stdout_tail,
        stderr_tail=stderr_tail,
        detail=detail,
    )


def test_reconcile_pending_git_prepare_and_review(tmp_path: Path) -> None:
    deps, store, ws, agents, proc_runner = _make_fake_deps(tmp_path)
    req = StartRequest(repo=str(tmp_path), request_text="req", agent_name="codex")
    view = start_trial(req, deps)
    state = view.state
    assert state is not None

    # Test "prepare"
    intent_prep = GitIntent(
        operation="prepare",
        pre_head_sha=ws.base_sha,
        expected_tree_sha=None,
        target_sha=ws.base_sha,
        allowed_paths=(),
    )
    s_prep = replace(state, pending_git=intent_prep)
    store.save(s_prep, expected_revision=None)
    reconciled = _reconcile_pending_git(s_prep, deps)
    assert reconciled.pending_git is None
    assert reconciled.checkpoint == Checkpoint.PLAN

    # Resuming after prepare recovery runs planning stage to AWAIT_APPROVAL
    res_prep = resume_trial(ResumeRequest(trial_id=state.trial_id), deps)
    assert res_prep.state is not None
    assert res_prep.state.pending_git is None
    assert res_prep.state.checkpoint == Checkpoint.AWAIT_APPROVAL
    assert res_prep.effective_phase == TrialPhase.PLANNED

    # Test "prepare_review"
    intent_rev = GitIntent(
        operation="prepare_review",
        pre_head_sha=state.head_sha,
        expected_tree_sha=None,
        target_sha=state.head_sha,
        allowed_paths=(),
    )
    s_rev = replace(state, pending_git=intent_rev)
    store.save(s_rev, expected_revision=None)
    reconciled_rev = _reconcile_pending_git(s_rev, deps)
    assert reconciled_rev.pending_git is None


def test_reconcile_pending_git_commit(tmp_path: Path) -> None:
    deps, store, ws, agents, proc_runner = _make_fake_deps(tmp_path)
    req = StartRequest(repo=str(tmp_path), request_text="req", agent_name="codex")
    view = start_trial(req, deps)
    state = view.state
    assert state is not None

    intent = GitIntent(
        operation="commit",
        pre_head_sha=ws.head_sha,
        expected_tree_sha=None,
        target_sha="b" * 40,
        allowed_paths=("foo.py",),
    )
    s_commit = replace(state, pending_git=intent)
    store.save(s_commit, expected_revision=None)

    class NoneReconcileWs(FakeWorkspace):
        def reconcile_commit(self, st, it):
            return None

    deps_none = replace(deps, workspace=NoneReconcileWs(tmp_path))
    with pytest.raises(TrialError) as exc:
        _reconcile_pending_git(s_commit, deps_none)
    assert exc.value.code == "execution_unknown"
    assert store.load(state.trial_id).pending_git is not None

    reconciled = _reconcile_pending_git(s_commit, deps)
    assert reconciled.pending_git is None
    assert reconciled.checkpoint == Checkpoint.CI
    assert reconciled.head_sha == ws.head_sha


def test_reconcile_pending_attempt_validation_errors(tmp_path: Path) -> None:
    deps, store, ws, agents, proc_runner = _make_fake_deps(tmp_path)
    req = StartRequest(repo=str(tmp_path), request_text="req", agent_name="codex")
    view = start_trial(req, deps)
    state = view.state
    assert state is not None

    att_inp = AttemptInput(
        trial_id=state.trial_id,
        attempt_id="att1",
        kind=AttemptKind.PLAN,
        input_head_sha=state.head_sha,
        base_sha=state.repository.base_sha,
        plan_digest=None,
        plan_revision=0,
        cwd=state.workspace.implementation_path,
        artifact_dir="/art",
        started_at="2026-01-01T00:00:00Z",
    )
    s_pending = replace(state, pending_attempt=att_inp)
    store.save(s_pending, expected_revision=None)

    # 1. Missing persisted attempt -> execution_unknown
    with pytest.raises(TrialError) as exc1:
        resume_trial(ResumeRequest(trial_id=state.trial_id), deps)
    assert exc1.value.code == "execution_unknown"

    # 2. Stop not confirmed -> execution_unknown
    proc_unconf = _proc_rec(stop_confirmed=False)
    res_unconf = AttemptResult(
        schema_version=1,
        input=att_inp,
        process=proc_unconf,
        agent_payload=None,
        ended_at="2026-01-01T00:00:00Z",
    )
    store.record_attempt(res_unconf)
    with pytest.raises(TrialError) as exc2:
        resume_trial(ResumeRequest(trial_id=state.trial_id), deps)
    assert exc2.value.code == "execution_unknown"

    # 3. Input mismatch -> artifact_invalid
    proc_ok = _proc_rec(stop_confirmed=True)
    mismatch_inp = replace(att_inp, base_sha="different_base")
    res_mismatch = replace(res_unconf, input=mismatch_inp, process=proc_ok)
    store.record_attempt(res_mismatch)
    with pytest.raises(TrialError) as exc3:
        resume_trial(ResumeRequest(trial_id=state.trial_id), deps)
    assert exc3.value.code == "artifact_invalid"

    # 4. Dirty worktree during PLAN -> worktree_dirty
    valid_res = replace(res_unconf, process=proc_ok)
    store.record_attempt(valid_res)
    ws.changes = (Change(status="M", path="dirty.py"),)
    with pytest.raises(TrialError) as exc4:
        resume_trial(ResumeRequest(trial_id=state.trial_id), deps)
    assert exc4.value.code == "worktree_dirty"


def test_reconcile_pending_attempt_success_plan_and_ci(tmp_path: Path) -> None:
    deps, store, ws, agents, proc_runner = _make_fake_deps(tmp_path)
    req = StartRequest(repo=str(tmp_path), request_text="req", agent_name="codex")
    view = start_trial(req, deps)
    state = view.state
    assert state is not None

    plan = TrialPlan(
        goal="test plan",
        acceptance_criteria=("ac1",),
        write_paths=("foo.py",),
        discipline_paths=(),
        discipline_notes=(),
        ci_argv=("pytest",),
        discipline_status=DisciplineStatus.COMPATIBLE,
    )
    att_id = "plan_att_1"
    plan_inp = AttemptInput(
        trial_id=state.trial_id,
        attempt_id=att_id,
        kind=AttemptKind.PLAN,
        input_head_sha=state.head_sha,
        base_sha=state.repository.base_sha,
        plan_digest=None,
        plan_revision=0,
        cwd=state.workspace.implementation_path,
        artifact_dir="/art",
        started_at="2026-01-01T00:00:00Z",
    )
    plan_res = AttemptResult(
        schema_version=1,
        input=plan_inp,
        process=_proc_rec(stop_confirmed=True),
        agent_payload=AgentPayload(
            schema_version=1,
            trial_id=state.trial_id,
            attempt_id=att_id,
            kind=AttemptKind.PLAN,
            input_head_sha=state.head_sha,
            plan_digest=None,
            payload=PlanPayload(plan=plan),
        ),
        ended_at="2026-01-01T00:00:00Z",
    )
    store.record_attempt(plan_res)
    s_plan = replace(state, pending_attempt=plan_inp)
    store.save(s_plan, expected_revision=None)

    agent_calls = len(agents.call_history)
    res_view = resume_trial(ResumeRequest(trial_id=state.trial_id), deps)
    assert len(agents.call_history) == agent_calls
    assert res_view.state is not None
    assert res_view.state.pending_attempt is None
    assert res_view.state.checkpoint == Checkpoint.AWAIT_APPROVAL
    assert att_id in res_view.state.attempt_ids

    # Persisted plan failure attempt recovers to NEEDS_ATTENTION with agent_failed
    fail_id = "plan_att_fail"
    fail_inp = replace(plan_inp, attempt_id=fail_id)
    fail_res = AttemptResult(
        schema_version=1,
        input=fail_inp,
        process=_proc_rec(
            outcome=ProcessStatus.NONZERO_EXIT,
            returncode=1,
            stop_confirmed=True,
            detail="Planning agent crashed",
        ),
        agent_payload=None,
        ended_at="2026-01-01T00:00:00Z",
    )
    store.record_attempt(fail_res)
    s_plan_fail = replace(state, pending_attempt=fail_inp)
    store.save(s_plan_fail, expected_revision=None)

    res_fail_view = resume_trial(ResumeRequest(trial_id=state.trial_id), deps)
    assert res_fail_view.effective_phase == TrialPhase.NEEDS_ATTENTION
    assert res_fail_view.reason == "agent_failed"
    assert res_fail_view.state is not None
    assert res_fail_view.state.pending_attempt is None


def test_reconcile_pending_attempt_implement_and_review(tmp_path: Path) -> None:
    deps, store, ws, agents, proc_runner = _make_fake_deps(tmp_path)
    req = StartRequest(repo=str(tmp_path), request_text="req", agent_name="codex")
    view = start_trial(req, deps)
    state = view.state
    assert state is not None and state.plan is not None

    plan_dig = validate_plan(state.plan, tmp_path, "req", ws.base_sha)
    s_approved = replace(
        state,
        approved_plan_digest=plan_dig,
        checkpoint=Checkpoint.IMPLEMENT,
        phase=TrialPhase.IMPLEMENTING,
        budget=replace(state.budget, cycles_started=1),
        responses=(
            FindingResponse(finding_id="f1", action="declined", explanation="old"),
        ),
    )

    impl_id = "impl_att_1"
    impl_inp = AttemptInput(
        trial_id=state.trial_id,
        attempt_id=impl_id,
        kind=AttemptKind.IMPLEMENT,
        input_head_sha=state.head_sha,
        base_sha=state.repository.base_sha,
        plan_digest=plan_dig,
        plan_revision=0,
        cwd=state.workspace.implementation_path,
        artifact_dir="/art",
        started_at="2026-01-01T00:00:00Z",
    )
    impl_res = AttemptResult(
        schema_version=1,
        input=impl_inp,
        process=_proc_rec(stop_confirmed=True),
        agent_payload=AgentPayload(
            schema_version=1,
            trial_id=state.trial_id,
            attempt_id=impl_id,
            kind=AttemptKind.IMPLEMENT,
            input_head_sha=state.head_sha,
            plan_digest=plan_dig,
            payload=ImplementationPayload(
                summary="done",
                responses=(
                    FindingResponse(finding_id="f1", action="fixed", explanation="new"),
                ),
            ),
        ),
        ended_at="2026-01-01T00:00:00Z",
    )
    store.record_attempt(impl_res)
    ws.changes = (Change(status="M", path="foo.py"),)
    s_impl = replace(s_approved, pending_attempt=impl_inp)
    store.save(s_impl, expected_revision=None)

    agent_calls = len(agents.call_history)
    res_view = resume_trial(ResumeRequest(trial_id=state.trial_id), deps)
    assert "implement" not in agents.call_history[agent_calls:]
    assert res_view.effective_phase == TrialPhase.READY
    assert res_view.state is not None
    assert impl_id in res_view.state.attempt_ids
    assert res_view.state.budget.cycles_started == 1
    assert any(
        r.finding_id == "f1" and r.explanation == "new"
        for r in res_view.state.responses
    )


def test_reconcile_pending_attempt_ci_and_review(tmp_path: Path) -> None:
    deps, store, ws, agents, proc_runner = _make_fake_deps(tmp_path)
    req = StartRequest(repo=str(tmp_path), request_text="req", agent_name="codex")
    view = start_trial(req, deps)
    state = view.state
    assert state is not None and state.plan is not None

    plan_dig = validate_plan(state.plan, tmp_path, "req", ws.base_sha)
    s_ci = replace(
        state,
        approved_plan_digest=plan_dig,
        checkpoint=Checkpoint.CI,
        phase=TrialPhase.VALIDATING,
        budget=replace(state.budget, cycles_started=3),
    )

    # Persisted CI failure attempt
    ci_id = "ci_att_1"
    ci_inp = AttemptInput(
        trial_id=state.trial_id,
        attempt_id=ci_id,
        kind=AttemptKind.CI,
        input_head_sha=state.head_sha,
        base_sha=state.repository.base_sha,
        plan_digest=plan_dig,
        plan_revision=0,
        cwd=state.workspace.implementation_path,
        artifact_dir="/art",
        started_at="2026-01-01T00:00:00Z",
    )
    ci_res = AttemptResult(
        schema_version=1,
        input=ci_inp,
        process=_proc_rec(
            outcome=ProcessStatus.NONZERO_EXIT,
            returncode=1,
            stop_confirmed=True,
            stdout_tail="pytest failed\n",
        ),
        agent_payload=None,
        ended_at="2026-01-01T00:00:00Z",
    )
    store.record_attempt(ci_res)
    s_ci_pending = replace(s_ci, pending_attempt=ci_inp)
    store.save(s_ci_pending, expected_revision=None)

    ci_calls = len(proc_runner.call_history)
    res_view = resume_trial(ResumeRequest(trial_id=state.trial_id), deps)
    # Process runner wasn't called again for the reconciled CI attempt
    assert len(proc_runner.call_history) == ci_calls
    assert res_view.effective_phase == TrialPhase.NEEDS_ATTENTION
    assert res_view.reason == "budget_exhausted"
    assert res_view.state is not None
    assert ci_id in res_view.state.attempt_ids

    # Persisted CI timed out attempt recovers to NEEDS_ATTENTION with ci_failed
    ci_to_id = "ci_att_to"
    ci_to_inp = replace(ci_inp, attempt_id=ci_to_id)
    ci_to_res = AttemptResult(
        schema_version=1,
        input=ci_to_inp,
        process=_proc_rec(
            outcome=ProcessStatus.TIMED_OUT,
            returncode=None,
            stop_confirmed=True,
            stdout_tail="CI timed out\n",
        ),
        agent_payload=None,
        ended_at="2026-01-01T00:00:00Z",
    )
    store.record_attempt(ci_to_res)
    s_ci_to_pending = replace(s_ci, pending_attempt=ci_to_inp)
    store.save(s_ci_to_pending, expected_revision=None)

    res_to_view = resume_trial(ResumeRequest(trial_id=state.trial_id), deps)
    assert res_to_view.effective_phase == TrialPhase.NEEDS_ATTENTION
    assert res_to_view.reason == "ci_failed"
    assert res_to_view.state is not None
    assert res_to_view.state.pending_attempt is None
    assert ci_to_id in res_to_view.state.attempt_ids


def test_reconcile_with_real_store(tmp_path: Path) -> None:
    store = LocalTrialStore(
        common_dir=tmp_path / "common", primary_root=tmp_path / "primary"
    )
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
        new_id=lambda: uuid.uuid4().hex,
        controller_alive=lambda pid: True,
    )
    req = StartRequest(repo=str(tmp_path), request_text="req", agent_name="codex")
    view = start_trial(req, deps)
    state = view.state
    assert state is not None and state.plan is not None

    plan_dig = validate_plan(state.plan, tmp_path, "req", ws.base_sha)

    # Simulate an interrupted attempt persisted with real store
    attempt_id = "b" * 32
    att_inp = AttemptInput(
        trial_id=state.trial_id,
        attempt_id=attempt_id,
        kind=AttemptKind.IMPLEMENT,
        input_head_sha=state.head_sha,
        base_sha=state.repository.base_sha,
        plan_digest=plan_dig,
        plan_revision=0,
        cwd=state.workspace.implementation_path,
        artifact_dir=f"{state.workspace.implementation_path}/.orchestune/artifacts/{attempt_id}",
        started_at="2026-01-01T00:00:00Z",
    )
    st_loaded = store.load(state.trial_id)
    st_pending = replace(
        st_loaded,
        revision=st_loaded.revision + 1,
        approved_plan_digest=plan_dig,
        checkpoint=Checkpoint.IMPLEMENT,
        phase=TrialPhase.IMPLEMENTING,
        budget=replace(st_loaded.budget, cycles_started=1),
        pending_attempt=att_inp,
    )
    with store.lock():
        store.save(st_pending, expected_revision=st_loaded.revision)
        store.record_attempt(
            AttemptResult(
                schema_version=1,
                input=att_inp,
                process=_proc_rec(stop_confirmed=True),
                agent_payload=AgentPayload(
                    schema_version=1,
                    trial_id=state.trial_id,
                    attempt_id=attempt_id,
                    kind=AttemptKind.IMPLEMENT,
                    input_head_sha=state.head_sha,
                    plan_digest=plan_dig,
                    payload=ImplementationPayload(summary="done", responses=()),
                ),
                ended_at="2026-01-01T00:00:00Z",
            )
        )
    ws.changes = (Change(status="M", path="foo.py"),)

    res_view = resume_trial(ResumeRequest(trial_id=state.trial_id), deps)
    assert res_view.effective_phase == TrialPhase.READY
    assert res_view.state is not None
    assert res_view.state.pending_attempt is None
    assert attempt_id in res_view.state.attempt_ids

    # Repeated resume does not fail with stale_revision
    res_repeat = resume_trial(ResumeRequest(trial_id=state.trial_id), deps)
    assert res_repeat.effective_phase == TrialPhase.READY


def test_reconcile_persisted_implement_and_review_failure(tmp_path: Path) -> None:
    deps, store, ws, agents, proc_runner = _make_fake_deps(tmp_path)
    req = StartRequest(repo=str(tmp_path), request_text="req", agent_name="codex")
    view = start_trial(req, deps)
    state = view.state
    assert state is not None and state.plan is not None
    plan_dig = validate_plan(state.plan, tmp_path, "req", ws.base_sha)
    state = replace(
        state,
        approved_plan_digest=plan_dig,
        phase=TrialPhase.IMPLEMENTING,
        checkpoint=Checkpoint.IMPLEMENT,
        budget=replace(state.budget, cycles_started=1),
    )
    store.save(state, expected_revision=None)

    # Persisted failed IMPLEMENT attempt with stop_confirmed=True
    imp_id = "imp_fail_1"
    imp_inp = AttemptInput(
        trial_id=state.trial_id,
        attempt_id=imp_id,
        kind=AttemptKind.IMPLEMENT,
        input_head_sha=state.head_sha,
        base_sha=state.repository.base_sha,
        plan_digest=state.approved_plan_digest,
        plan_revision=1,
        cwd=state.workspace.implementation_path,
        artifact_dir="/art",
        started_at="2026-01-01T00:00:00Z",
    )
    imp_res = AttemptResult(
        schema_version=1,
        input=imp_inp,
        process=_proc_rec(
            outcome=ProcessStatus.NONZERO_EXIT, returncode=1, stop_confirmed=True
        ),
        agent_payload=None,
        ended_at="2026-01-01T00:00:00Z",
    )
    store.record_attempt(imp_res)
    s_imp = replace(state, pending_attempt=imp_inp, checkpoint=Checkpoint.IMPLEMENT)
    store.save(s_imp, expected_revision=None)

    v1 = resume_trial(ResumeRequest(trial_id=state.trial_id), deps)
    assert v1.effective_phase == TrialPhase.NEEDS_ATTENTION
    assert v1.state is not None
    assert v1.state.pending_attempt is None
    assert imp_id in v1.state.attempt_ids
    assert v1.state.reason == "agent_failed"

    # Persisted failed REVIEW attempt with stop_confirmed=True
    rev_id = "rev_fail_1"
    rev_inp = AttemptInput(
        trial_id=state.trial_id,
        attempt_id=rev_id,
        kind=AttemptKind.REVIEW,
        input_head_sha=state.head_sha,
        base_sha=state.repository.base_sha,
        plan_digest=state.approved_plan_digest,
        plan_revision=1,
        cwd=state.workspace.implementation_path,
        artifact_dir="/art",
        started_at="2026-01-01T00:00:00Z",
    )
    rev_res = AttemptResult(
        schema_version=1,
        input=rev_inp,
        process=_proc_rec(
            outcome=ProcessStatus.NONZERO_EXIT, returncode=1, stop_confirmed=True
        ),
        agent_payload=None,
        ended_at="2026-01-01T00:00:00Z",
    )
    store.record_attempt(rev_res)
    s_rev = replace(
        v1.state,
        pending_attempt=rev_inp,
        checkpoint=Checkpoint.REVIEW,
        phase=TrialPhase.REVIEWING,
    )
    store.save(s_rev, expected_revision=None)

    v2 = resume_trial(ResumeRequest(trial_id=state.trial_id), deps)
    assert v2.effective_phase == TrialPhase.NEEDS_ATTENTION
    assert v2.state is not None
    assert v2.state.pending_attempt is None
    assert rev_id in v2.state.attempt_ids
    assert v2.state.reason == "agent_failed"


def test_fault_injection_after_git_commit_and_ci_attempt(tmp_path: Path) -> None:
    deps, store, ws, agents, proc_runner = _make_fake_deps(tmp_path)
    req = StartRequest(repo=str(tmp_path), request_text="req", agent_name="codex")
    view = start_trial(req, deps)
    state = view.state
    assert state is not None and state.plan is not None
    plan_dig = validate_plan(state.plan, tmp_path, "req", ws.base_sha)
    s_app = replace(
        state,
        approved_plan_digest=plan_dig,
        phase=TrialPhase.IMPLEMENTING,
        checkpoint=Checkpoint.COMMIT,
        pending_git=GitIntent(
            operation="commit",
            pre_head_sha=ws.head_sha,
            expected_tree_sha=None,
            target_sha="c" * 40,
            allowed_paths=("foo.py",),
        ),
    )
    store.save(s_app, expected_revision=None)
    # Simulate git commit landed on disk before crash
    ws.head_sha = "c" * 40

    # FakeProcessRunner succeeds by default (returncode=0, stop_confirmed=True)
    res_view = resume_trial(ResumeRequest(trial_id=state.trial_id), deps)
    assert res_view.effective_phase == TrialPhase.READY
    assert res_view.state is not None
    assert res_view.state.pending_git is None
    assert res_view.state.head_sha == "c" * 40

    # Now simulate crash right after CI record_attempt before state advance
    ci_id = "c1" * 16
    ci_inp = AttemptInput(
        trial_id=state.trial_id,
        attempt_id=ci_id,
        kind=AttemptKind.CI,
        input_head_sha="c" * 40,
        base_sha=ws.base_sha,
        plan_digest=plan_dig,
        plan_revision=0,
        cwd=state.workspace.implementation_path,
        artifact_dir="/art",
        started_at="2026-01-01T00:00:00Z",
    )
    ci_res = AttemptResult(
        schema_version=1,
        input=ci_inp,
        process=_proc_rec(
            outcome=ProcessStatus.SUCCESS, returncode=0, stop_confirmed=True
        ),
        agent_payload=None,
        ended_at="2026-01-01T00:00:01Z",
    )
    store.record_attempt(ci_res)
    s_ci = replace(
        res_view.state,
        phase=TrialPhase.IMPLEMENTING,
        checkpoint=Checkpoint.CI,
        pending_attempt=ci_inp,
        ci_evidence=None,
        review_evidence=None,
    )
    store.save(s_ci, expected_revision=None)
    ci_calls_before = len(proc_runner.call_history)
    res_ci = resume_trial(ResumeRequest(trial_id=state.trial_id), deps)
    assert res_ci.effective_phase == TrialPhase.READY
    assert len(proc_runner.call_history) == ci_calls_before  # Did not re-run CI


def test_confirm_worktree_and_confirm_stopped_do_not_clear_each_other(
    tmp_path: Path,
) -> None:
    deps, store, ws, agents, proc_runner = _make_fake_deps(tmp_path)
    req = StartRequest(repo=str(tmp_path), request_text="req", agent_name="codex")
    view = start_trial(req, deps)
    state = view.state
    assert state is not None and state.plan is not None
    plan_dig = validate_plan(state.plan, tmp_path, "req", ws.base_sha)

    att_id = "e" * 32
    pending_att = AttemptInput(
        trial_id=state.trial_id,
        attempt_id=att_id,
        kind=AttemptKind.IMPLEMENT,
        input_head_sha=state.head_sha,
        base_sha=ws.base_sha,
        plan_digest=plan_dig,
        plan_revision=0,
        cwd=state.workspace.implementation_path,
        artifact_dir="/art",
        started_at="2026-01-01T00:00:00Z",
    )
    ws.changes = (Change(status=" M", path="foo.py"),)
    snap = ws.inspect(state.repository, state.workspace)
    from orchestune.local.workspace import workspace_digest

    wt_dig = workspace_digest(snap)
    s_both = replace(
        state,
        approved_plan_digest=plan_dig,
        phase=TrialPhase.NEEDS_ATTENTION,
        checkpoint=Checkpoint.IMPLEMENT,
        reason="execution_unknown",
        pending_attempt=pending_att,
    )
    store.save(s_both, expected_revision=None)

    # --confirm-worktree must NOT clear pending_attempt or advance past execution_unknown
    with pytest.raises(TrialError) as exc:
        resume_trial(
            ResumeRequest(trial_id=state.trial_id, confirm_worktree=wt_dig), deps
        )
    assert exc.value.code == "execution_unknown"
    after_wt = store.load(state.trial_id)
    assert after_wt.pending_attempt == pending_att
    assert after_wt.approved_worktree_digest == wt_dig

    # --confirm-stopped clears pending_attempt without clearing approved_worktree_digest
    res_stop = resume_trial(
        ResumeRequest(trial_id=state.trial_id, confirm_stopped=att_id), deps
    )
    assert res_stop.state is not None
    assert res_stop.state.pending_attempt is None
    assert res_stop.state.approved_worktree_digest == wt_dig


def test_multiple_jobs_start_and_independent_resume(tmp_path: Path) -> None:
    deps, store, ws, agents, proc_runner = _make_fake_deps(tmp_path)
    ids = iter(
        [
            "a" * 32,
            "1" * 32,
            "b" * 32,
            "2" * 32,
            "3" * 32,
            "4" * 32,
            "5" * 32,
            "6" * 32,
            "7" * 32,
            "8" * 32,
            "9" * 32,
            "0" * 32,
        ]
    )
    deps = replace(deps, new_id=lambda: next(ids))

    view_a = start_trial(
        StartRequest(repo=str(tmp_path), request_text="job A", agent_name="codex"), deps
    )
    view_b = start_trial(
        StartRequest(repo=str(tmp_path), request_text="job B", agent_name="codex"), deps
    )
    assert view_a.state is not None and view_b.state is not None
    id_a = view_a.state.trial_id
    id_b = view_b.state.trial_id
    assert id_a != id_b

    # Complete B to CLOSED
    assert view_b.state.plan is not None
    dig_b = validate_plan(view_b.state.plan, tmp_path, "job B", ws.base_sha)
    res_b = resume_trial(ResumeRequest(trial_id=id_b, approve_plan=dig_b), deps)
    assert res_b.effective_phase == TrialPhase.READY
    record_decision(id_b, "keep", deps)
    assert store.load(id_b).phase == TrialPhase.CLOSED
    assert store.load(id_a).phase == TrialPhase.PLANNED

    # Resume A independently (reset shared FakeWorkspace head_sha to A's head)
    ws.head_sha = view_a.state.head_sha
    assert view_a.state.plan is not None
    dig_a = validate_plan(view_a.state.plan, tmp_path, "job A", ws.base_sha)
    res_a = resume_trial(ResumeRequest(trial_id=id_a, approve_plan=dig_a), deps)
    assert res_a.effective_phase == TrialPhase.READY


def test_resume_closed_rejected_and_ready_no_rerun(tmp_path: Path) -> None:
    deps, store, ws, agents, proc_runner = _make_fake_deps(tmp_path)
    view = start_trial(
        StartRequest(repo=str(tmp_path), request_text="req", agent_name="codex"), deps
    )
    assert view.state is not None and view.state.plan is not None
    tid = view.state.trial_id
    dig = validate_plan(view.state.plan, tmp_path, "req", ws.base_sha)
    ready_view = resume_trial(ResumeRequest(trial_id=tid, approve_plan=dig), deps)
    assert ready_view.effective_phase == TrialPhase.READY

    runs_before = len(agents.call_history)
    ci_before = len(proc_runner.call_history)
    ready_again = resume_trial(ResumeRequest(trial_id=tid), deps)
    assert ready_again.effective_phase == TrialPhase.READY
    assert len(agents.call_history) == runs_before
    assert len(proc_runner.call_history) == ci_before

    record_decision(tid, "keep", deps)
    with pytest.raises(TrialError) as exc:
        resume_trial(ResumeRequest(trial_id=tid), deps)
    assert exc.value.code == "state_invalid"


def test_resolve_job_id_omitted_cases(tmp_path: Path) -> None:
    deps, store, ws, agents, proc_runner = _make_fake_deps(tmp_path)
    # 0 jobs -> not_found
    with pytest.raises(TrialError) as exc:
        resolve_job_id(None, deps, include_closed=True)
    assert exc.value.code == "not_found"

    # 1 job (closed)
    view1 = start_trial(
        StartRequest(repo=str(tmp_path), request_text="job 1", agent_name="codex"), deps
    )
    assert view1.state is not None and view1.state.plan is not None
    tid1 = view1.state.trial_id
    dig1 = validate_plan(view1.state.plan, tmp_path, "job 1", ws.base_sha)
    resume_trial(ResumeRequest(trial_id=tid1, approve_plan=dig1), deps)
    record_decision(tid1, "keep", deps)

    assert resolve_job_id(None, deps, include_closed=True) == tid1
    with pytest.raises(TrialError) as exc2:
        resolve_job_id(None, deps, include_closed=False)
    assert exc2.value.code == "not_found"

    # 1 valid + 1 corrupt -> state_invalid (never auto-select valid job)
    store.corrupt_ids.append("f" * 32)
    with pytest.raises(TrialError) as exc3:
        resolve_job_id(None, deps, include_closed=True)
    assert exc3.value.code == "state_invalid"
    store.corrupt_ids.clear()

    # 2 jobs -> invalid_input
    deps2 = replace(deps, new_id=lambda: "e" * 32)
    start_trial(
        StartRequest(repo=str(tmp_path), request_text="job 2", agent_name="codex"),
        deps2,
    )
    with pytest.raises(TrialError) as exc4:
        resolve_job_id(None, deps, include_closed=True)
    assert exc4.value.code == "invalid_input"


def test_concurrent_resume_lock_contention_and_readonly_inspect(tmp_path: Path) -> None:
    deps, store, ws, agents, proc_runner = _make_fake_deps(tmp_path)
    view = start_trial(
        StartRequest(repo=str(tmp_path), request_text="req", agent_name="codex"), deps
    )
    assert view.state is not None
    tid = view.state.trial_id

    with store.lock():
        # Read-only operations succeed without acquiring lock
        assert len(list_jobs(deps)) == 1
        inspected = inspect_trial(tid, deps)
        assert inspected.state is not None

        # Write operation fails immediately with already_active
        with pytest.raises(TrialError) as exc:
            resume_trial(ResumeRequest(trial_id=tid), deps)
        assert exc.value.code == "already_active"


def test_resume_trial_ci_override_preserves_budget(tmp_path: Path) -> None:
    deps, store, ws, agents, proc_runner = _make_fake_deps(tmp_path)
    req = StartRequest(
        repo=str(tmp_path), request_text="implement something", agent_name="codex"
    )
    view = start_trial(req, deps)
    assert view.state is not None and view.state.plan is not None
    tid = view.state.trial_id
    plan_dig = validate_plan(
        view.state.plan, tmp_path, "implement something", ws.base_sha
    )
    res_ready = resume_trial(ResumeRequest(trial_id=tid, approve_plan=plan_dig), deps)
    assert res_ready.state is not None
    assert res_ready.effective_phase == TrialPhase.READY

    # Simulate exhausted reviews budget
    store.state = replace(
        res_ready.state,
        budget=replace(res_ready.state.budget, reviews_started=3),
    )

    # Change CI command
    res_override = resume_trial(
        ResumeRequest(trial_id=tid, ci_argv_override=("pytest", "-v")), deps
    )
    assert res_override.state is not None and res_override.state.plan is not None
    assert res_override.state.budget.reviews_started == 3
    dig = validate_plan(
        res_override.state.plan, tmp_path, "implement something", ws.base_sha
    )

    # Approving halts with budget_exhausted instead of bypassing limits
    res_blocked = resume_trial(ResumeRequest(trial_id=tid, approve_plan=dig), deps)
    assert res_blocked.effective_phase == TrialPhase.NEEDS_ATTENTION
    assert res_blocked.reason == "budget_exhausted"
