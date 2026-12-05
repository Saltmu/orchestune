"""Integration tests for Dispatcher remote lock in dispatcher.py and loop.py."""

from __future__ import annotations

import io
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import Mock

import pytest

from orchestune.dispatch import dispatcher, remote_lock
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.report import CycleReport
from orchestune.dispatch.loop import (
    CycleExecutionOutcome,
    DispatchLoopOptions,
    _LoopRuntime,
    run_dispatch_loop,
)
from orchestune.dispatch.remote_lock import (
    DispatchLockError,
    DispatchLockSession,
    acquire_dispatch_lock,
)
from orchestune.dispatch.remote_lock_contracts import (
    DispatchLockResult,
    DispatchLockStatus,
    lock_ref_for_parent,
)
from orchestune.dispatch.result import PhaseResult, PhaseStatus
from orchestune.infra.cli_output import make_output
from orchestune.infra.git_cli import (
    create_orphan_blob_commit,
    list_remote_refs,
    push_remote_ref_cas,
    run_git,
)
from orchestune.infra.process_utils import FileLock
from orchestune.models import IssueRecord

pytestmark = pytest.mark.integration


def _init_bare_and_two_clones(tmp_path: Path) -> tuple[Path, Path, Path]:
    bare = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "--bare", str(bare)], check=True, capture_output=True
    )
    seed = tmp_path / "seed"
    subprocess.run(
        ["git", "clone", str(bare), str(seed)], check=True, capture_output=True
    )
    run_git(["config", "user.name", "Tester"], cwd=seed)
    run_git(["config", "user.email", "tester@example.com"], cwd=seed)
    (seed / "README.md").write_text("init\n", encoding="utf-8")
    run_git(["add", "README.md"], cwd=seed)
    run_git(["commit", "-m", "initial"], cwd=seed)
    run_git(["push", "origin", "HEAD:main"], cwd=seed)

    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    subprocess.run(
        ["git", "clone", str(bare), str(repo_a)], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "clone", str(bare), str(repo_b)], check=True, capture_output=True
    )
    return bare, repo_a, repo_b


def _make_config(
    base_dir: Path,
    *,
    apply: bool = True,
    dispatch_remote_lock: str = "auto",
    dispatch_lock_ttl_seconds: int = 900,
) -> DispatcherConfig:
    forge = Mock()
    forge.get_issue.return_value = IssueRecord(
        number=2123,
        title="parent epic",
        body="",
        labels=(),
        created_at="2026-12-05T00:00:00Z",
    )
    return DispatcherConfig(
        parent_issue_number=2123,
        apply=apply,
        run_state_path=base_dir / "run_state.json",
        events_log_path=base_dir / "events.jsonl",
        worktree_root=base_dir / "worktrees",
        dispatch_target=None,
        ci_command=["pytest"],
        dispatch_remote_lock=dispatch_remote_lock,
        dispatch_lock_ttl_seconds=dispatch_lock_ttl_seconds,
        forge=forge,
    )


def _empty_report(*, applied: bool = True) -> CycleReport:
    return CycleReport(
        selected=[],
        quota_slots_available=0,
        lock_changes={},
        deviation_events=[],
        completion_events=[],
        promotion_events=[],
        applied=applied,
    )


def _closed_parent_outcome() -> CycleExecutionOutcome:
    report = _empty_report(applied=True)
    run_result = dispatcher._DispatcherRunResult(
        report=report,
        post_cycle_results=[
            PhaseResult(
                "process_parent_completion",
                PhaseStatus.SUCCESS,
                report={"status": "parent_closed"},
            )
        ],
        integrator_run_report=None,
    )
    return CycleExecutionOutcome(exit_code=0, run_result=run_result)


def _runtime_for(stderr: io.StringIO) -> _LoopRuntime:
    return _LoopRuntime(
        monotonic=lambda: 0.0,
        wall_clock=lambda: 0.0,
        event_factory=Event,
        stderr=stderr,
        make_output=make_output,
        load_run_state_readonly=Mock(side_effect=FileNotFoundError),
        find_children_by_parent=Mock(
            return_value=Mock(
                issues=[
                    IssueRecord(
                        number=2183,
                        title="child",
                        body="",
                        labels=("status:queued",),
                        created_at="2026-12-05T00:00:00Z",
                    )
                ]
            )
        ),
    )


def _write_orchestune_toml(repo: Path, extra: str = "") -> None:
    events_path = (repo / "test-events.jsonl").as_posix()
    (repo / "orchestune.toml").write_text(
        f'ci-command = "pytest"\nevents-log-path = "{events_path}"\n{extra}',
        encoding="utf-8",
    )


def _patch_fake_forge(monkeypatch: pytest.MonkeyPatch) -> None:
    from orchestune.dispatch.config import model as config_model

    monkeypatch.setattr(config_model, "GitHubForge", lambda *a, **kw: Mock())


def test_single_apply_acquires_and_releases_remote_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, repo_a, _ = _init_bare_and_two_clones(tmp_path)
    _patch_fake_forge(monkeypatch)
    _write_orchestune_toml(repo_a)
    ref = lock_ref_for_parent(2123)
    observed_during_run: dict[str, str] = {}

    def fake_execute(config: DispatcherConfig, output: Any, **kwargs: Any) -> int:
        observed_during_run.update(list_remote_refs(repo_a, ref, remote="origin"))
        return 0

    monkeypatch.setattr(dispatcher, "_execute_and_save", fake_execute)
    code = dispatcher.main(["-p", "2123", "--apply"], cwd=repo_a)
    assert code == 0
    assert ref in observed_during_run
    assert list_remote_refs(repo_a, ref, remote="origin") == {}


def test_dry_run_never_acquires_remote_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, repo_a, repo_b = _init_bare_and_two_clones(tmp_path)
    _patch_fake_forge(monkeypatch)
    _write_orchestune_toml(repo_a, 'dispatch-remote-lock = "required"\n')
    ref = lock_ref_for_parent(2123)

    # Pre-acquire from repo_b; dry-run on repo_a should still succeed and not touch the ref.
    held = acquire_dispatch_lock(
        repo_b, parent_issue_number=2123, mode="single", holder_id="other-host"
    )
    assert held.status == DispatchLockStatus.ACQUIRED

    monkeypatch.setattr(dispatcher, "_execute_and_save", lambda _cfg, _out, **_kw: 0)
    code = dispatcher.main(["-p", "2123"], cwd=repo_a)
    assert code == 0
    assert list_remote_refs(repo_a, ref, remote="origin")[ref] == held.commit_sha


def test_loop_and_single_apply_mutually_exclude_via_remote_lock(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, repo_a, repo_b = _init_bare_and_two_clones(tmp_path)
    _patch_fake_forge(monkeypatch)
    _write_orchestune_toml(repo_a)
    _write_orchestune_toml(repo_b)
    ref = lock_ref_for_parent(2123)

    config_a = _make_config(repo_a, dispatch_remote_lock="auto")
    config_b = _make_config(repo_b, dispatch_remote_lock="auto")
    stderr_a = io.StringIO()
    stderr_b = io.StringIO()

    single_code_during_loop: list[int] = []
    second_loop_code: list[int] = []

    def cycle_a(_cfg: DispatcherConfig) -> CycleExecutionOutcome:
        # While loop A holds the remote lock, single apply and loop B must fail with exit 2.
        monkeypatch.setattr(dispatcher, "_execute_and_save", lambda _c, _o, **_kw: 0)
        single_code_during_loop.append(
            dispatcher.main(["-p", "2123", "--apply"], cwd=repo_b)
        )
        second_loop_code.append(
            run_dispatch_loop(
                config_b,
                DispatchLoopOptions(max_cycles=1),
                run_cycle=lambda _c: _closed_parent_outcome(),
                runtime=_runtime_for(stderr_b),
            )
        )
        return _closed_parent_outcome()

    loop_code = run_dispatch_loop(
        config_a,
        DispatchLoopOptions(max_cycles=1),
        run_cycle=cycle_a,
        runtime=_runtime_for(stderr_a),
    )

    assert loop_code == 0
    assert single_code_during_loop == [2]
    assert second_loop_code == [2]
    captured = capsys.readouterr()
    assert "remaining=" in captured.err
    assert "expires_at=" in captured.err
    assert ref in captured.err
    assert "lock_contended exit_code=2" in stderr_b.getvalue()
    assert "remaining=" in stderr_b.getvalue()
    assert "expires_at=" in stderr_b.getvalue()
    assert list_remote_refs(repo_a, ref, remote="origin") == {}


@pytest.mark.parametrize(
    ("policy", "status", "with_origin"),
    [
        ("required", DispatchLockStatus.FAILED, True),
        ("required", DispatchLockStatus.DENIED, True),
        ("required", DispatchLockStatus.ACQUIRED, False),
        ("auto", DispatchLockStatus.FAILED, True),
        ("auto", DispatchLockStatus.CORRUPT, True),
    ],
)
def test_fail_closed_without_local_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    policy: str,
    status: DispatchLockStatus,
    with_origin: bool,
) -> None:
    if with_origin:
        _, repo, _ = _init_bare_and_two_clones(tmp_path)
    else:
        repo = tmp_path / "no_origin"
        repo.mkdir()
        run_git(["init"], cwd=repo)

    monkeypatch.setattr(
        remote_lock,
        "acquire_dispatch_lock",
        lambda *_a, **_kw: DispatchLockResult(
            status=status,
            ref=lock_ref_for_parent(2123),
            detail=f"simulated {status.value}",
        ),
    )

    config = _make_config(repo, dispatch_remote_lock=policy)
    stderr = io.StringIO()
    run_cycle = Mock(return_value=_closed_parent_outcome())

    code = run_dispatch_loop(
        config,
        DispatchLoopOptions(max_cycles=1),
        run_cycle=run_cycle,
        runtime=_runtime_for(stderr),
    )
    assert code == 2
    run_cycle.assert_not_called()
    assert not (repo / "run_state.dispatch-loop.lock").exists()
    assert "lock_contended exit_code=2" in stderr.getvalue()


def test_auto_without_origin_and_off_fallback_to_local_file_lock(
    tmp_path: Path,
) -> None:
    local_dir = tmp_path / "local_only"
    local_dir.mkdir()
    config = _make_config(local_dir, dispatch_remote_lock="auto")
    stderr = io.StringIO()

    lock_path = local_dir / "run_state.dispatch-loop.lock"
    external_lock = FileLock(lock_path, timeout=0.0)
    external_lock.acquire()
    try:
        code = run_dispatch_loop(
            config,
            DispatchLoopOptions(max_cycles=1),
            run_cycle=lambda _c: _closed_parent_outcome(),
            runtime=_runtime_for(stderr),
        )
    finally:
        external_lock.release()

    assert code == 2
    assert "Another orchestune dispatch --loop is running" in stderr.getvalue()

    # With "off", even a repo with origin falls back to local FileLock.
    _, repo_a, _ = _init_bare_and_two_clones(tmp_path)
    config_off = _make_config(repo_a, dispatch_remote_lock="off")
    stderr_off = io.StringIO()
    code_off = run_dispatch_loop(
        config_off,
        DispatchLoopOptions(max_cycles=1),
        run_cycle=lambda _c: _closed_parent_outcome(),
        runtime=_runtime_for(stderr_off),
    )
    assert code_off == 0
    assert list_remote_refs(repo_a, lock_ref_for_parent(2123), remote="origin") == {}


def test_phase_boundary_auto_renew_and_takeover_abort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, repo_a, repo_b = _init_bare_and_two_clones(tmp_path)
    ref = lock_ref_for_parent(2123)
    now = [datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)]

    session = DispatchLockSession(
        repository_root=repo_a,
        parent_issue_number=2123,
        mode="single",
        policy="required",
        ttl_seconds=120,
        now_fn=lambda: now[0],
    )
    assert session.acquire() is True
    initial_sha = session.held_sha
    assert initial_sha is not None

    config = _make_config(repo_a, dispatch_remote_lock="required")
    scheduling_called = False

    def fake_pre_integration(_cfg: DispatcherConfig) -> CycleReport:
        # Advance time past half TTL (61s > 60s) so boundary 1 triggers renewal.
        now[0] = now[0] + timedelta(seconds=61)
        return _empty_report(applied=True)

    def fake_integration_boundary(_cfg: DispatcherConfig, _decide: Any) -> Any:
        # Verify boundary 1 renewed the lock on remote.
        assert session.held_sha != initial_sha
        # Simulate another host taking over the lock during integration.
        takeover_sha = create_orphan_blob_commit(
            repo_b,
            filename="dispatch-lock.json",
            content=json.dumps(
                {
                    "schema_version": 1,
                    "lock_id": "other-lock",
                    "parent_issue_number": 2123,
                    "holder_id": "hijacker",
                    "mode": "single",
                    "acquired_at": "2026-12-05T12:01:01Z",
                    "renewed_at": "2026-12-05T12:01:01Z",
                    "expires_at": "2026-12-05T12:16:01Z",
                    "ttl_seconds": 900,
                }
            ),
            message="takeover",
        )
        push_status, _ = push_remote_ref_cas(
            repo_b,
            ref=ref,
            commit_sha=takeover_sha,
            expected_sha=session.held_sha,
            remote="origin",
        )
        assert push_status == "ok"
        now[0] = now[0] + timedelta(seconds=65)
        return ([], None, False, None, False, False)

    def fake_scheduling(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal scheduling_called
        scheduling_called = True
        return (_empty_report(applied=True), None, False)

    monkeypatch.setattr(dispatcher, "run_pre_integration_cycle", fake_pre_integration)
    monkeypatch.setattr(
        dispatcher, "_run_integration_boundary", fake_integration_boundary
    )
    monkeypatch.setattr(dispatcher, "_run_scheduling_cycle_stage", fake_scheduling)

    with pytest.raises(DispatchLockError) as exc_info:
        dispatcher._run_dispatcher(config, lock_session=session)
    assert exc_info.value.status in (
        DispatchLockStatus.OWNER_MISMATCH,
        DispatchLockStatus.CONFLICT,
    )
    assert scheduling_called is False


def test_loop_cycle_start_renew_and_takeover_stops_with_exit_2(
    tmp_path: Path,
) -> None:
    _, repo_a, repo_b = _init_bare_and_two_clones(tmp_path)
    ref = lock_ref_for_parent(2123)
    now = [datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)]

    session = DispatchLockSession(
        repository_root=repo_a,
        parent_issue_number=2123,
        mode="loop",
        policy="required",
        ttl_seconds=120,
        now_fn=lambda: now[0],
    )
    config = _make_config(
        repo_a, dispatch_remote_lock="required", dispatch_lock_ttl_seconds=120
    )
    stderr = io.StringIO()
    runtime = _LoopRuntime(
        monotonic=lambda: 0.0,
        wall_clock=lambda: 0.0,
        event_factory=Event,
        stderr=stderr,
        make_output=make_output,
        load_run_state_readonly=Mock(side_effect=FileNotFoundError),
        find_children_by_parent=_runtime_for(stderr).find_children_by_parent,
        open_lock=lambda _cfg: session,
    )

    cycles = 0

    def run_cycle(_cfg: DispatcherConfig) -> CycleExecutionOutcome:
        nonlocal cycles
        cycles += 1
        if cycles == 1:
            # Advance past half TTL so cycle 2 triggers renew.
            now[0] = now[0] + timedelta(seconds=65)
            return CycleExecutionOutcome(exit_code=0, run_result=None)
        # On cycle 2, hijack the lock so cycle 3 aborts before running.
        takeover_sha = create_orphan_blob_commit(
            repo_b,
            filename="dispatch-lock.json",
            content=json.dumps(
                {
                    "schema_version": 1,
                    "lock_id": "hijack-2",
                    "parent_issue_number": 2123,
                    "holder_id": "other-runner",
                    "mode": "loop",
                    "acquired_at": "2026-12-05T12:02:00Z",
                    "renewed_at": "2026-12-05T12:02:00Z",
                    "expires_at": "2026-12-05T12:17:00Z",
                    "ttl_seconds": 900,
                }
            ),
            message="hijack",
        )
        push_status, _ = push_remote_ref_cas(
            repo_b,
            ref=ref,
            commit_sha=takeover_sha,
            expected_sha=session.held_sha,
            remote="origin",
        )
        assert push_status == "ok"
        now[0] = now[0] + timedelta(seconds=65)
        return CycleExecutionOutcome(exit_code=0, run_result=None)

    code = run_dispatch_loop(
        config,
        DispatchLoopOptions(interval=0, max_cycles=5),
        run_cycle=run_cycle,
        runtime=runtime,
    )
    assert code == 2
    assert cycles == 2
    assert "lock_contended exit_code=2" in stderr.getvalue()


def test_release_failure_logs_warning_without_overwriting_exit_code(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, repo_a, _ = _init_bare_and_two_clones(tmp_path)
    _patch_fake_forge(monkeypatch)
    _write_orchestune_toml(repo_a)

    monkeypatch.setattr(dispatcher, "_execute_and_save", lambda _c, _o, **_kw: 0)
    monkeypatch.setattr(
        remote_lock,
        "release_dispatch_lock",
        lambda *_a, **_kw: DispatchLockResult(
            status=DispatchLockStatus.FAILED,
            ref=lock_ref_for_parent(2123),
            detail="network timeout on release",
        ),
    )

    code = dispatcher.main(["-p", "2123", "--apply"], cwd=repo_a)
    assert code == 0
    captured = capsys.readouterr()
    assert "Warning:" in captured.err
    assert "network timeout on release" in captured.err


def test_loop_cycle_phase_boundary_takeover_stops_loop_with_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, repo_a, repo_b = _init_bare_and_two_clones(tmp_path)
    ref = lock_ref_for_parent(2123)
    now = [datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)]

    session = DispatchLockSession(
        repository_root=repo_a,
        parent_issue_number=2123,
        mode="loop",
        policy="required",
        ttl_seconds=120,
        now_fn=lambda: now[0],
    )
    config = _make_config(
        repo_a, dispatch_remote_lock="required", dispatch_lock_ttl_seconds=120
    )
    config.report_path = tmp_path / "loop-cycle-report.json"

    def fake_pre_integration(_cfg: DispatcherConfig) -> CycleReport:
        takeover_sha = create_orphan_blob_commit(
            repo_b,
            filename="dispatch-lock.json",
            content=json.dumps(
                {
                    "schema_version": 1,
                    "lock_id": "hijack-inside-cycle",
                    "parent_issue_number": 2123,
                    "holder_id": "other-runner",
                    "mode": "loop",
                    "acquired_at": "2026-12-05T12:01:00Z",
                    "renewed_at": "2026-12-05T12:01:00Z",
                    "expires_at": "2026-12-05T12:16:00Z",
                    "ttl_seconds": 900,
                }
            ),
            message="hijack",
        )
        push_status, _ = push_remote_ref_cas(
            repo_b,
            ref=ref,
            commit_sha=takeover_sha,
            expected_sha=session.held_sha,
            remote="origin",
        )
        assert push_status == "ok"
        now[0] = now[0] + timedelta(seconds=65)
        return _empty_report(applied=True)

    monkeypatch.setattr(dispatcher, "run_pre_integration_cycle", fake_pre_integration)

    stderr = io.StringIO()
    runtime = _LoopRuntime(
        monotonic=lambda: 0.0,
        wall_clock=lambda: 0.0,
        event_factory=Event,
        stderr=stderr,
        make_output=make_output,
        load_run_state_readonly=Mock(side_effect=FileNotFoundError),
        find_children_by_parent=_runtime_for(stderr).find_children_by_parent,
        open_lock=lambda _cfg: session,
    )
    code = run_dispatch_loop(
        config,
        DispatchLoopOptions(interval=0, max_cycles=3),
        run_cycle=dispatcher._run_loop_cycle,
        runtime=runtime,
    )
    assert code == 2
    assert "lock_contended exit_code=2" in stderr.getvalue()


def test_remote_lock_uses_checkout_even_when_run_state_path_is_outside_and_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, repo_a, _ = _init_bare_and_two_clones(tmp_path)
    _patch_fake_forge(monkeypatch)
    outside_state = tmp_path / "outside_nonexistent" / "nested" / "run_state.json"
    _write_orchestune_toml(
        repo_a,
        f'dispatch-remote-lock = "required"\nrun-state-path = "{outside_state.as_posix()}"\n',
    )
    ref = lock_ref_for_parent(2123)

    # 1. Single apply with cwd=None (resolved via chdir to repo_a)
    monkeypatch.chdir(repo_a)
    seen_single: dict[str, str] = {}

    def fake_execute(config: DispatcherConfig, output: Any, **kwargs: Any) -> int:
        seen_single.update(list_remote_refs(repo_a, ref, remote="origin"))
        return 0

    monkeypatch.setattr(dispatcher, "_execute_and_save", fake_execute)
    assert dispatcher.main(["-p", "2123", "--apply"]) == 0
    assert ref in seen_single
    assert list_remote_refs(repo_a, ref, remote="origin") == {}

    # 2. Loop mode via dispatcher.main with outside/missing run_state_path
    seen_loop: dict[str, str] = {}
    config_loop = _make_config(repo_a, dispatch_remote_lock="required")
    config_loop.run_state_path = outside_state
    monkeypatch.setattr(
        dispatcher, "load_and_resolve_config", lambda **_kw: config_loop
    )

    def fake_run_loop_cycle(cfg: DispatcherConfig) -> CycleExecutionOutcome:
        seen_loop.update(list_remote_refs(repo_a, ref, remote="origin"))
        return _closed_parent_outcome()

    monkeypatch.setattr(dispatcher, "_run_loop_cycle", fake_run_loop_cycle)
    assert (
        dispatcher.main(["-p", "2123", "--apply", "--loop", "--max-cycles", "1"]) == 0
    )
    assert ref in seen_loop
    assert list_remote_refs(repo_a, ref, remote="origin") == {}


def test_long_integration_boundary_renews_via_background_heartbeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    _, repo_a, _ = _init_bare_and_two_clones(tmp_path)
    ref = lock_ref_for_parent(2123)
    now = [datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)]

    session = DispatchLockSession(
        repository_root=repo_a,
        parent_issue_number=2123,
        mode="single",
        policy="required",
        ttl_seconds=120,
        now_fn=lambda: now[0],
    )
    assert session.acquire() is True
    initial_sha = session.held_sha
    assert initial_sha is not None

    orig_heartbeat = DispatchLockSession.heartbeat
    monkeypatch.setattr(
        session,
        "heartbeat",
        lambda: orig_heartbeat(session, interval_seconds=0.05),
    )

    config = _make_config(repo_a, dispatch_remote_lock="required")
    observed_mid_boundary_sha: list[str | None] = []

    def fake_pre_integration(_cfg: DispatcherConfig) -> CycleReport:
        return _empty_report(applied=True)

    def fake_integration_boundary(_cfg: DispatcherConfig, _decide: Any) -> Any:
        # Advance clock past half TTL while integration is still running.
        now[0] = now[0] + timedelta(seconds=65)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            remote_refs = list_remote_refs(repo_a, ref, remote="origin")
            if remote_refs.get(ref) != initial_sha:
                break
            time.sleep(0.05)
        observed_mid_boundary_sha.append(
            list_remote_refs(repo_a, ref, remote="origin").get(ref)
        )
        return ([], None, False, None, False, False)

    monkeypatch.setattr(dispatcher, "run_pre_integration_cycle", fake_pre_integration)
    monkeypatch.setattr(
        dispatcher, "_run_integration_boundary", fake_integration_boundary
    )
    monkeypatch.setattr(
        dispatcher,
        "_run_scheduling_cycle_stage",
        lambda *_a, **_kw: (_empty_report(applied=True), None, False),
    )
    monkeypatch.setattr(
        dispatcher, "_run_post_cycle_phases", lambda *_a, **_kw: ([], False)
    )

    dispatcher._run_dispatcher(config, lock_session=session)
    assert observed_mid_boundary_sha[0] is not None
    assert observed_mid_boundary_sha[0] != initial_sha
    session.release()
