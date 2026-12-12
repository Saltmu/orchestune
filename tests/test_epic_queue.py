"""Tests for explicit EPIC queue execution (`orchestune dispatch --parents`)."""

from __future__ import annotations

import io
import subprocess
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

import orchestune.claim.workspace as claim_workspace
from orchestune.config_contracts import ConfigError
from orchestune.dispatch import dispatcher
from orchestune.dispatch.config.loader import (
    _parse_parents_arg,
    build_arg_parser,
    load_and_resolve_config,
)
from orchestune.dispatch.config.model import DispatcherConfig, ParentQueueConfig
from orchestune.dispatch.loop import (
    CycleExecutionOutcome,
    DispatchLoopExitCode,
    DispatchLoopOptions,
    _LoopRuntime,
)
from orchestune.dispatch.queue import QueueRuntime, run_explicit_epic_queue
from orchestune.dispatch.queue_contracts import EpicQueueMode
from orchestune.dispatch.remote_lock import DispatchLockError, DispatchLockStatus
from orchestune.dispatch.result import PhaseResult, PhaseStatus
from orchestune.forge import Forge, ForgeAuthError
from orchestune.infra.git_cli import GitResult
from orchestune.infra.process_utils import FileLock
from orchestune.issue_parsing import ChildDiscoveryResult
from orchestune.models import IssueRecord


def _make_issue(
    number: int, state: str = "OPEN", labels: tuple[str, ...] = ()
) -> IssueRecord:
    return IssueRecord(
        number=number,
        title=f"[EPIC] Test #{number}",
        body="<!-- orchestune:decomposition-plan-parent -->",
        state=state,
        labels=labels,
        created_at="2026-01-01T00:00:00Z",
    )


def _make_run_result(completion_status: str, pr_number: int | None = None) -> Any:
    report: dict[str, Any] = {"status": completion_status}
    if pr_number is not None:
        report["pr_number"] = pr_number
    phase = PhaseResult(
        phase_name="process_parent_completion",
        status=PhaseStatus.SUCCESS,
        report=report,
    )

    class _FakeRunResult:
        def __init__(self) -> None:
            self.post_cycle_results = [phase]
            self.integrator_run_report = None
            self.scheduling_deferred_reason = None
            self.pre_integration_report = None

            class _FakeReport:
                selected: tuple[Any, ...] = ()
                completion_events: tuple[Any, ...] = ()
                promotion_events: tuple[Any, ...] = ()
                skips: tuple[Any, ...] = ()
                forge_warnings: tuple[Any, ...] = ()
                discovered_children = None

            self.report = _FakeReport()

    return _FakeRunResult()


class _FakeForge:
    def __init__(self, states: dict[int, str | Exception | None]) -> None:
        self._states = states
        self.children_by_parent: dict[int, list[IssueRecord]] = {}

    def get_issue_state(self, issue_number: int | str) -> str:
        num = int(issue_number)
        val = self._states.get(num)
        if isinstance(val, Exception):
            raise val
        if val is None:
            raise subprocess.CalledProcessError(1, ["gh", "issue", "view", str(num)])
        return val

    def get_issue(self, issue_number: int | str) -> IssueRecord | None:
        num = int(issue_number)
        val = self._states.get(num)
        if isinstance(val, Exception):
            raise val
        if val is None:
            return None
        return _make_issue(num, state=val)


class _FakeLockSession:
    def __init__(
        self,
        *,
        use_remote: bool = True,
        acquire_error: DispatchLockError | None = None,
        renew_error: DispatchLockError | None = None,
        fail_renew_after_calls: int | None = None,
    ) -> None:
        self.use_remote = use_remote
        self.acquire_error = acquire_error
        self.renew_error = renew_error
        self.fail_renew_after_calls = fail_renew_after_calls
        self.acquire_calls: list[bool] = []
        self.active_parents: list[int | None] = []
        self.renew_calls = 0
        self.heartbeat_entered = False
        self.released = False
        self.held_record = object() if use_remote else None
        self.parent_issue_number: int | None = None

    def acquire(self, *, check_queue_lock: bool = True) -> bool:
        self.acquire_calls.append(check_queue_lock)
        if self.acquire_error is not None:
            raise self.acquire_error
        return self.use_remote

    def update_active_parent(self, parent_issue_number: int | None) -> None:
        self.parent_issue_number = parent_issue_number
        self.active_parents.append(parent_issue_number)

    def renew_if_needed(self) -> None:
        self.renew_calls += 1
        if self.renew_error is not None and (
            self.fail_renew_after_calls is None
            or self.renew_calls >= self.fail_renew_after_calls
        ):
            raise self.renew_error

    def heartbeat(self, *, interval_seconds: float | None = None) -> Any:
        from contextlib import contextmanager

        @contextmanager
        def _hb() -> Any:
            self.heartbeat_entered = True
            yield

        return _hb()

    def release(self, *, warn_fn: Any = None) -> None:
        self.released = True


def _base_config(
    tmp_path: Path,
    parents: tuple[int, ...],
    states: Mapping[int, str | Exception | None],
    *,
    apply: bool = True,
    dispatch_remote_lock: str = "off",
) -> DispatcherConfig:
    return DispatcherConfig(
        parent_issue_number=parents[0],
        parent_queue=ParentQueueConfig(
            mode=EpicQueueMode.EXPLICIT,
            explicit_parents=parents,
        ),
        run_state_path=tmp_path / "run_state.json",
        worktree_root=tmp_path / "worktrees",
        log_dir=tmp_path / "logs",
        events_log_path=tmp_path / "events.jsonl",
        not_needed_review_state_path=tmp_path / "not_needed.json",
        report_dir=tmp_path / "reports",
        apply=apply,
        forge=_FakeForge(states),  # type: ignore[arg-type]
        dispatch_remote_lock=dispatch_remote_lock,
    )


def _make_loop_runtime(stderr: io.StringIO) -> _LoopRuntime:
    return _LoopRuntime(
        stderr=stderr,
        find_children_by_parent=lambda forge, parent: ChildDiscoveryResult(
            issues=[_make_issue(parent * 10 + 1, labels=("status:queued",))],
            metadata_search_supported=False,
        ),
        open_lock=lambda cfg: _FakeLockSession(use_remote=True),  # type: ignore[arg-type,return-value]
    )


def test_parse_parents_valid_and_trimmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claim_workspace, "resolve_checkout_roots", lambda d: (d, d))
    cfg = load_and_resolve_config(
        cli_args=["--parents", " 1898 , 1899 , 1942 "],
        cwd=tmp_path,
        forge=cast(Forge, _FakeForge({})),  # type: ignore[arg-type]
        load_config_fn=lambda _: {},
        resolve_paths_fn=lambda _, __: (
            tmp_path / "run_state.json",
            tmp_path / "worktrees",
        ),
    )
    assert cfg.parent_queue.mode == EpicQueueMode.EXPLICIT
    assert cfg.parent_queue.explicit_parents == (1898, 1899, 1942)
    assert cfg.parent_issue_number == 1898


@pytest.mark.parametrize(
    "raw_parents",
    [
        "",
        "   ",
        "1898,",
        ",1898",
        "1898,,1899",
        "0,1898",
        "-5,1898",
        "abc",
        "1898,1898",
    ],
)
def test_parse_parents_invalid_raises_config_error(
    tmp_path: Path, raw_parents: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claim_workspace, "resolve_checkout_roots", lambda d: (d, d))
    with pytest.raises(ConfigError):
        _parse_parents_arg(raw_parents)
    with pytest.raises(ConfigError):
        load_and_resolve_config(
            cli_args=[f"--parents={raw_parents}"],
            cwd=tmp_path,
            load_config_fn=lambda _: {},
            resolve_paths_fn=lambda _, __: (
                tmp_path / "run_state.json",
                tmp_path / "worktrees",
            ),
        )


def test_parents_and_parent_issue_mutually_exclusive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claim_workspace, "resolve_checkout_roots", lambda d: (d, d))
    with pytest.raises(ConfigError):
        load_and_resolve_config(
            cli_args=["-p", "1898", "--parents", "1899,1942"],
            cwd=tmp_path,
            load_config_fn=lambda _: {},
            resolve_paths_fn=lambda _, __: (
                tmp_path / "run_state.json",
                tmp_path / "worktrees",
            ),
        )


def test_parents_cli_exits_2_on_invalid_or_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claim_workspace, "resolve_checkout_roots", lambda d: (d, d))
    parser = build_arg_parser()
    parsed = parser.parse_args(["--parents", "1898,1898"])
    assert parsed.parents == "1898,1898"
    with pytest.raises(SystemExit) as exc_info:
        dispatcher.main(["-p", "1898", "--parents", "1899,1942"], cwd=tmp_path)
    assert exc_info.value.code == 2


def test_queue_skips_closed_epics_and_runs_remaining_serially(tmp_path: Path) -> None:
    cfg = _base_config(
        tmp_path, (101, 102, 103), {101: "CLOSED", 102: "OPEN", 103: "OPEN"}
    )
    stderr = io.StringIO()
    queue_lock = _FakeLockSession(use_remote=True)
    git_calls: list[list[str]] = []
    executed_parents: list[int] = []

    def run_cycle(c: DispatcherConfig) -> CycleExecutionOutcome:
        executed_parents.append(c.parent_issue_number)
        return CycleExecutionOutcome(0, run_result=_make_run_result("parent_closed"))

    def fake_git(
        args: list[str], *, cwd: Path | None = None, check: bool = True
    ) -> GitResult:
        git_calls.append(args)
        return GitResult(0, "", "")

    rt = QueueRuntime(
        stderr=stderr,
        open_queue_lock=lambda *_: queue_lock,  # type: ignore[arg-type,return-value]
        run_git=fake_git,
        loop_runtime=_make_loop_runtime(stderr),
    )
    code = run_explicit_epic_queue(
        cfg,
        loop_options=DispatchLoopOptions(interval=0, max_cycles=2),
        run_cycle=run_cycle,
        cwd=tmp_path,
        runtime=rt,
    )
    assert code == 0
    assert executed_parents == [102, 103]
    assert git_calls == [["fetch", "origin", "main"]]
    assert queue_lock.active_parents == [102, 103]
    assert queue_lock.released is True
    out = stderr.getvalue()
    assert "[orchestune:queue] skipped=#101 reason=already_closed" in out
    assert "[orchestune:queue] active=#102 (1/2) remaining=[#103]" in out
    assert "[orchestune:queue] completed=#102 -> next=#103" in out
    assert "[orchestune:queue] active=#103 (2/2) remaining=[]" in out
    assert (
        "[orchestune:queue] parent_completed exit_code=0 completed=[#102,#103]" in out
    )


def test_queue_all_closed_is_idempotent_exit_0(tmp_path: Path) -> None:
    cfg = _base_config(tmp_path, (101, 102), {101: "CLOSED", 102: "CLOSED"})
    stderr = io.StringIO()
    queue_lock = _FakeLockSession(use_remote=True)
    called = False

    def run_cycle(_: DispatcherConfig) -> CycleExecutionOutcome:
        nonlocal called
        called = True
        return CycleExecutionOutcome(0)

    rt = QueueRuntime(
        stderr=stderr,
        open_queue_lock=lambda *_: queue_lock,  # type: ignore[arg-type,return-value]
        loop_runtime=_make_loop_runtime(stderr),
    )
    code = run_explicit_epic_queue(
        cfg,
        loop_options=DispatchLoopOptions(interval=0),
        run_cycle=run_cycle,
        cwd=tmp_path,
        runtime=rt,
    )
    assert code == 0
    assert not called
    out = stderr.getvalue()
    assert "[orchestune:queue] skipped=#101 reason=already_closed" in out
    assert "[orchestune:queue] skipped=#102 reason=already_closed" in out
    assert "exit_code=0" in out


def test_queue_nonexistent_parent_returns_invalid_parent_exit_2(tmp_path: Path) -> None:
    cfg = _base_config(tmp_path, (101, 9999), {101: "OPEN", 9999: None})
    stderr = io.StringIO()
    queue_lock = _FakeLockSession(use_remote=True)
    called = False

    def run_cycle(_: DispatcherConfig) -> CycleExecutionOutcome:
        nonlocal called
        called = True
        return CycleExecutionOutcome(0)

    rt = QueueRuntime(
        stderr=stderr,
        open_queue_lock=lambda *_: queue_lock,  # type: ignore[arg-type,return-value]
        loop_runtime=_make_loop_runtime(stderr),
    )
    code = run_explicit_epic_queue(
        cfg,
        loop_options=DispatchLoopOptions(interval=0),
        run_cycle=run_cycle,
        cwd=tmp_path,
        runtime=rt,
    )
    assert code == DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR
    assert not called
    assert "invalid_parent" in stderr.getvalue()


def test_queue_auth_error_returns_exit_1(tmp_path: Path) -> None:
    cfg = _base_config(tmp_path, (101,), {101: ForgeAuthError("bad auth")})
    stderr = io.StringIO()
    rt = QueueRuntime(
        stderr=stderr,
        open_queue_lock=lambda *_: _FakeLockSession(use_remote=True),  # type: ignore[arg-type,return-value]
        loop_runtime=_make_loop_runtime(stderr),
    )
    code = run_explicit_epic_queue(
        cfg,
        loop_options=DispatchLoopOptions(interval=0),
        run_cycle=lambda _: CycleExecutionOutcome(0),
        cwd=tmp_path,
        runtime=rt,
    )
    assert code == DispatchLoopExitCode.ERROR
    assert "auth_error" in stderr.getvalue()


def test_queue_git_fetch_failure_warns_and_continues(tmp_path: Path) -> None:
    cfg = _base_config(tmp_path, (101, 102), {101: "OPEN", 102: "OPEN"})
    stderr = io.StringIO()
    executed: list[int] = []

    def failing_git(
        args: list[str], *, cwd: Path | None = None, check: bool = True
    ) -> GitResult:
        raise subprocess.CalledProcessError(1, ["git", *args], stderr="network down")

    def run_cycle(c: DispatcherConfig) -> CycleExecutionOutcome:
        executed.append(c.parent_issue_number)
        return CycleExecutionOutcome(0, run_result=_make_run_result("parent_closed"))

    rt = QueueRuntime(
        stderr=stderr,
        open_queue_lock=lambda *_: _FakeLockSession(use_remote=True),  # type: ignore[arg-type,return-value]
        run_git=failing_git,
        loop_runtime=_make_loop_runtime(stderr),
    )
    code = run_explicit_epic_queue(
        cfg,
        loop_options=DispatchLoopOptions(interval=0),
        run_cycle=run_cycle,
        cwd=tmp_path,
        runtime=rt,
    )
    assert code == 0
    assert executed == [101, 102]
    assert "Warning:" in stderr.getvalue()


def test_queue_stops_immediately_on_human_intervention_required(tmp_path: Path) -> None:
    cfg = _base_config(tmp_path, (101, 102), {101: "OPEN", 102: "OPEN"})
    stderr = io.StringIO()
    executed: list[int] = []

    def run_cycle(c: DispatcherConfig) -> CycleExecutionOutcome:
        executed.append(c.parent_issue_number)
        return CycleExecutionOutcome(
            0, run_result=_make_run_result("final_pr_conflict")
        )

    rt = QueueRuntime(
        stderr=stderr,
        open_queue_lock=lambda *_: _FakeLockSession(use_remote=True),  # type: ignore[arg-type,return-value]
        loop_runtime=_make_loop_runtime(stderr),
    )
    code = run_explicit_epic_queue(
        cfg,
        loop_options=DispatchLoopOptions(interval=0),
        run_cycle=run_cycle,
        cwd=tmp_path,
        runtime=rt,
    )
    assert code == DispatchLoopExitCode.HUMAN_INTERVENTION_REQUIRED
    assert executed == [101]
    assert "active=#101" in stderr.getvalue()


@pytest.mark.parametrize(
    ("parents", "expected_code"),
    [
        ((101, 102), DispatchLoopExitCode.HUMAN_INTERVENTION_REQUIRED),
        ((101,), DispatchLoopExitCode.COMPLETED),
    ],
)
def test_queue_stop_at_final_pr_behavior(
    tmp_path: Path, parents: tuple[int, ...], expected_code: DispatchLoopExitCode
) -> None:
    states = {p: "OPEN" for p in parents}
    cfg = _base_config(tmp_path, parents, states)
    stderr = io.StringIO()
    executed: list[int] = []

    def run_cycle(c: DispatcherConfig) -> CycleExecutionOutcome:
        executed.append(c.parent_issue_number)
        return CycleExecutionOutcome(
            0, run_result=_make_run_result("final_pr_ready", pr_number=555)
        )

    rt = QueueRuntime(
        stderr=stderr,
        open_queue_lock=lambda *_: _FakeLockSession(use_remote=True),  # type: ignore[arg-type,return-value]
        loop_runtime=_make_loop_runtime(stderr),
    )
    code = run_explicit_epic_queue(
        cfg,
        loop_options=DispatchLoopOptions(interval=0, stop_at_final_pr=True),
        run_cycle=run_cycle,
        cwd=tmp_path,
        runtime=rt,
    )
    assert code == expected_code
    assert executed == [101]


def test_queue_shares_max_cycles_budget_across_epics(tmp_path: Path) -> None:
    cfg = _base_config(tmp_path, (101, 102), {101: "OPEN", 102: "OPEN"})
    stderr = io.StringIO()
    counts = {101: 0, 102: 0}

    def run_cycle(c: DispatcherConfig) -> CycleExecutionOutcome:
        counts[c.parent_issue_number] += 1
        if c.parent_issue_number == 101 and counts[101] == 2:
            return CycleExecutionOutcome(
                0, run_result=_make_run_result("parent_closed")
            )
        return CycleExecutionOutcome(0, run_result=_make_run_result("in_progress"))

    rt = QueueRuntime(
        stderr=stderr,
        open_queue_lock=lambda *_: _FakeLockSession(use_remote=True),  # type: ignore[arg-type,return-value]
        run_git=lambda *_, **__: GitResult(0, "", ""),
        loop_runtime=_make_loop_runtime(stderr),
    )
    code = run_explicit_epic_queue(
        cfg,
        loop_options=DispatchLoopOptions(interval=0, max_cycles=3),
        run_cycle=run_cycle,
        cwd=tmp_path,
        runtime=rt,
    )
    assert code == DispatchLoopExitCode.LIMIT_REACHED
    assert counts == {101: 2, 102: 1}
    assert "cycles=3" in stderr.getvalue()


def test_queue_single_shot_without_loop_runs_first_unclosed_only(
    tmp_path: Path,
) -> None:
    cfg = _base_config(
        tmp_path, (101, 102, 103), {101: "CLOSED", 102: "OPEN", 103: "OPEN"}
    )
    stderr = io.StringIO()
    executed: list[int] = []
    parent_lock = _FakeLockSession(use_remote=True)

    def run_cycle(c: DispatcherConfig) -> CycleExecutionOutcome:
        executed.append(c.parent_issue_number)
        return CycleExecutionOutcome(0)

    rt = QueueRuntime(
        stderr=stderr,
        open_queue_lock=lambda *_: _FakeLockSession(use_remote=True),  # type: ignore[arg-type,return-value]
        open_parent_lock=lambda *_: parent_lock,  # type: ignore[arg-type,return-value]
        loop_runtime=_make_loop_runtime(stderr),
    )
    code = run_explicit_epic_queue(
        cfg,
        loop_options=None,
        run_cycle=run_cycle,
        cwd=tmp_path,
        runtime=rt,
    )
    assert code == 0
    assert executed == [102]
    assert parent_lock.acquire_calls == [False]
    assert parent_lock.released is True


def test_queue_lock_contention_returns_exit_2(tmp_path: Path) -> None:
    cfg = _base_config(tmp_path, (101,), {101: "OPEN"})
    stderr = io.StringIO()
    contended = _FakeLockSession(
        use_remote=True,
        acquire_error=DispatchLockError(DispatchLockStatus.CONFLICT, "queue locked"),
    )
    rt = QueueRuntime(
        stderr=stderr,
        open_queue_lock=lambda *_: contended,  # type: ignore[arg-type,return-value]
        loop_runtime=_make_loop_runtime(stderr),
    )
    code = run_explicit_epic_queue(
        cfg,
        loop_options=DispatchLoopOptions(interval=0),
        run_cycle=lambda _: CycleExecutionOutcome(0),
        cwd=tmp_path,
        runtime=rt,
    )
    assert code == DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR
    assert "lock_contended" in stderr.getvalue()


def test_queue_local_lock_fallback_contention_returns_exit_2(tmp_path: Path) -> None:
    cfg = _base_config(tmp_path, (101,), {101: "OPEN"}, dispatch_remote_lock="off")
    stderr = io.StringIO()
    lock_path = Path(cfg.run_state_path).with_suffix(".dispatch-queue.lock")
    holder = FileLock(lock_path, timeout=0.0)
    holder.acquire()
    try:
        rt = QueueRuntime(
            stderr=stderr,
            open_queue_lock=lambda *_: _FakeLockSession(use_remote=False),  # type: ignore[arg-type,return-value]
            loop_runtime=_make_loop_runtime(stderr),
        )
        code = run_explicit_epic_queue(
            cfg,
            loop_options=DispatchLoopOptions(interval=0),
            run_cycle=lambda _: CycleExecutionOutcome(0),
            cwd=tmp_path,
            runtime=rt,
        )
    finally:
        holder.release()
    assert code == DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR
    assert "lock_contended" in stderr.getvalue()


def test_dispatcher_main_routes_explicit_parents_to_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def fake_run_explicit_epic_queue(
        config: DispatcherConfig,
        *,
        loop_options: DispatchLoopOptions | None = None,
        run_cycle: Any,
        cwd: Path | None = None,
    ) -> int:
        captured["parents"] = config.parent_queue.explicit_parents
        captured["mode"] = config.parent_queue.mode
        captured["loop_options"] = loop_options
        return 0

    monkeypatch.setattr(
        dispatcher, "run_explicit_epic_queue", fake_run_explicit_epic_queue
    )
    monkeypatch.setattr(dispatcher, "_validate_apply_ci_command", lambda *_: None)
    monkeypatch.setattr(
        dispatcher,
        "load_and_resolve_config",
        lambda **kwargs: replace(
            _base_config(tmp_path, (1898, 1899), {1898: "OPEN", 1899: "OPEN"}),
            parent_queue=ParentQueueConfig(
                mode=EpicQueueMode.EXPLICIT, explicit_parents=(1898, 1899)
            ),
        ),
    )
    code = dispatcher.main(
        ["--parents", "1898,1899", "--apply", "--loop"], cwd=tmp_path
    )
    assert code == 0
    assert captured["mode"] == EpicQueueMode.EXPLICIT
    assert captured["parents"] == (1898, 1899)
    assert captured["loop_options"] is not None


def test_queue_shares_max_duration_seconds_across_epics(tmp_path: Path) -> None:
    cfg = _base_config(tmp_path, (101, 102), {101: "OPEN", 102: "OPEN"})
    stderr = io.StringIO()
    now = [100.0]

    def fake_monotonic() -> float:
        return now[0]

    def run_cycle(c: DispatcherConfig) -> CycleExecutionOutcome:
        now[0] += 10.0
        return CycleExecutionOutcome(0, run_result=_make_run_result("parent_closed"))

    loop_rt = _LoopRuntime(
        monotonic=fake_monotonic,
        stderr=stderr,
        find_children_by_parent=lambda forge, parent: ChildDiscoveryResult(
            issues=[_make_issue(parent * 10 + 1, labels=("status:queued",))],
            metadata_search_supported=False,
        ),
        open_lock=lambda cfg: _FakeLockSession(use_remote=True),  # type: ignore[arg-type,return-value]
    )
    rt = QueueRuntime(
        monotonic=fake_monotonic,
        stderr=stderr,
        open_queue_lock=lambda *_: _FakeLockSession(use_remote=True),  # type: ignore[arg-type,return-value]
        run_git=lambda *_, **__: GitResult(0, "", ""),
        loop_runtime=loop_rt,
    )
    code = run_explicit_epic_queue(
        cfg,
        loop_options=DispatchLoopOptions(interval=0, max_duration_seconds=5),
        run_cycle=run_cycle,
        cwd=tmp_path,
        runtime=rt,
    )
    assert code == DispatchLoopExitCode.LIMIT_REACHED
    assert "limit_reached" in stderr.getvalue()


def test_queue_enters_heartbeat_and_halts_on_renewal_failure(tmp_path: Path) -> None:
    cfg = _base_config(tmp_path, (101, 102), {101: "OPEN", 102: "OPEN"})
    stderr = io.StringIO()
    dispatched: list[int | None] = []

    def run_cycle(c: DispatcherConfig) -> CycleExecutionOutcome:
        dispatched.append(c.parent_issue_number)
        return CycleExecutionOutcome(0, run_result=_make_run_result("parent_closed"))

    queue_lock = _FakeLockSession(
        use_remote=True,
        renew_error=DispatchLockError(
            DispatchLockStatus.CONFLICT, "queue lock lost during execution"
        ),
        fail_renew_after_calls=3,
    )
    loop_rt = _LoopRuntime(
        stderr=stderr,
        find_children_by_parent=lambda forge, parent: ChildDiscoveryResult(
            issues=[_make_issue(parent * 10 + 1, labels=("status:queued",))],
            metadata_search_supported=False,
        ),
        open_lock=lambda cfg: _FakeLockSession(use_remote=True),  # type: ignore[arg-type,return-value]
    )
    rt = QueueRuntime(
        stderr=stderr,
        open_queue_lock=lambda *_: queue_lock,  # type: ignore[arg-type,return-value]
        run_git=lambda *_, **__: GitResult(0, "", ""),
        loop_runtime=loop_rt,
    )
    code = run_explicit_epic_queue(
        cfg,
        loop_options=DispatchLoopOptions(interval=0, max_cycles=5),
        run_cycle=run_cycle,
        cwd=tmp_path,
        runtime=rt,
    )
    assert code == DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR
    assert queue_lock.heartbeat_entered is True
    assert queue_lock.released is True
    assert dispatched == [101]
    assert "lock_contended" in stderr.getvalue()


def test_queue_dry_run_skips_remote_and_local_locks(tmp_path: Path) -> None:
    cfg = _base_config(
        tmp_path,
        (101, 102),
        {101: "OPEN", 102: "OPEN"},
        apply=False,
        dispatch_remote_lock="auto",
    )
    stderr = io.StringIO()
    dispatched: list[int | None] = []
    lock_opened = False

    def fail_open_lock(*_: Any) -> Any:
        nonlocal lock_opened
        lock_opened = True
        raise AssertionError("queue/parent lock should not be opened in dry-run")

    def run_cycle(c: DispatcherConfig) -> CycleExecutionOutcome:
        dispatched.append(c.parent_issue_number)
        return CycleExecutionOutcome(0, run_result=_make_run_result("ok"))

    rt = QueueRuntime(
        stderr=stderr,
        open_queue_lock=fail_open_lock,
        open_parent_lock=fail_open_lock,
    )
    code = run_explicit_epic_queue(
        cfg, loop_options=None, run_cycle=run_cycle, cwd=tmp_path, runtime=rt
    )
    assert code == 0
    assert lock_opened is False
    assert dispatched == [101]


def test_queue_multi_cycle_loop_halts_before_next_cycle_on_heartbeat_error(
    tmp_path: Path,
) -> None:
    cfg = _base_config(tmp_path, (101, 102), {101: "OPEN", 102: "OPEN"})
    stderr = io.StringIO()
    dispatched: list[int | None] = []

    def run_cycle(c: DispatcherConfig) -> CycleExecutionOutcome:
        dispatched.append(c.parent_issue_number)
        return CycleExecutionOutcome(0, run_result=_make_run_result("ok"))

    # renew_calls: 1 before _run_one_epic_in_loop, 2 before cycle 1, 3 before cycle 2 -> fail!
    queue_lock = _FakeLockSession(
        use_remote=True,
        renew_error=DispatchLockError(
            DispatchLockStatus.CONFLICT, "queue lock lost mid-epic"
        ),
        fail_renew_after_calls=3,
    )
    loop_rt = _LoopRuntime(
        stderr=stderr,
        find_children_by_parent=lambda forge, parent: ChildDiscoveryResult(
            issues=[_make_issue(parent * 10 + 1, labels=("status:queued",))],
            metadata_search_supported=False,
        ),
        open_lock=lambda cfg: _FakeLockSession(use_remote=True),  # type: ignore[arg-type,return-value]
    )
    rt = QueueRuntime(
        stderr=stderr,
        open_queue_lock=lambda *_: queue_lock,  # type: ignore[arg-type,return-value]
        run_git=lambda *_, **__: GitResult(0, "", ""),
        loop_runtime=loop_rt,
    )
    code = run_explicit_epic_queue(
        cfg,
        loop_options=DispatchLoopOptions(interval=0, max_cycles=5),
        run_cycle=run_cycle,
        cwd=tmp_path,
        runtime=rt,
    )
    assert code == DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR
    assert dispatched == [101]
    assert "lock_contended" in stderr.getvalue()


def test_resolve_parent_target_branch_and_auto_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import orchestune.dispatch.config.loader as config_loader
    from orchestune.dispatch.config.loader import resolve_parent_target

    monkeypatch.setattr(claim_workspace, "resolve_checkout_roots", lambda d: (d, d))

    def paths(_: Any, __: Any) -> tuple[Path, Path]:
        return tmp_path / "run_state.json", tmp_path / "worktrees"

    monkeypatch.setattr(
        config_loader, "_get_current_git_branch", lambda _: "parent/issue-100"
    )
    cfg_branch = load_and_resolve_config(
        cli_args=[],
        cwd=tmp_path,
        forge=cast(Forge, _FakeForge({})),
        load_config_fn=lambda _: {},
        resolve_paths_fn=paths,  # type: ignore[arg-type]
    )
    assert (
        cfg_branch.parent_queue.mode == EpicQueueMode.SINGLE
        and cfg_branch.parent_issue_number == 100
    )

    for branch_name in ("main", "HEAD", ""):
        monkeypatch.setattr(
            config_loader, "_get_current_git_branch", lambda _, b=branch_name: b
        )
        cfg_auto = load_and_resolve_config(
            cli_args=[],
            cwd=tmp_path,
            forge=cast(Forge, _FakeForge({})),
            load_config_fn=lambda _: {},
            resolve_paths_fn=paths,  # type: ignore[arg-type]
        )
        assert cfg_auto.parent_queue.mode == EpicQueueMode.AUTO

    parser = build_arg_parser()
    monkeypatch.setattr(config_loader, "_get_current_git_branch", lambda _: "main")
    assert resolve_parent_target(parser.parse_args(["-p", "42"]), tmp_path) == (
        42,
        ParentQueueConfig(mode=EpicQueueMode.SINGLE),
    )
    monkeypatch.setattr(
        config_loader, "_get_current_git_branch", lambda _: "parent/issue-100"
    )
    assert resolve_parent_target(
        parser.parse_args(["--parents", "10,20"]), tmp_path
    ) == (10, ParentQueueConfig(mode=EpicQueueMode.EXPLICIT, explicit_parents=(10, 20)))
    with pytest.raises(ConfigError):
        resolve_parent_target(
            parser.parse_args(["-p", "42", "--parents", "10,20"]), tmp_path
        )


class _AutoDiscoveryFakeForge(_FakeForge):
    def __init__(
        self,
        *,
        labeled_epics: list[IssueRecord],
        fallback_epics: list[IssueRecord] | None = None,
        states: dict[int, str | Exception | None] | None = None,
    ) -> None:
        super().__init__(states or {})
        self.labeled_epics, self.fallback_epics = labeled_epics, (fallback_epics or [])
        self.label_calls: list[tuple[str, str]] = []
        self.fallback_calls = 0
        self.state_calls: list[int] = []

    def list_issues_by_label(
        self, label: str, state: str = "open", limit: int = 1000
    ) -> list[IssueRecord]:
        self.label_calls.append((label, state))
        return [i for i in self.labeled_epics if i.state.upper() == state.upper()]

    def find_open_epic_issues(self, limit: int = 100) -> list[IssueRecord]:
        self.fallback_calls += 1
        return [i for i in self.fallback_epics if i.state.upper() == "OPEN"]

    def get_issue_state(self, issue_number: int | str) -> str:
        num = int(issue_number)
        self.state_calls.append(num)
        return super().get_issue_state(num)


def _auto_cfg(
    tmp_path: Path, forge: Any, *, apply: bool = True, lock: str = "off"
) -> DispatcherConfig:
    return DispatcherConfig(
        parent_issue_number=0,
        parent_queue=ParentQueueConfig(mode=EpicQueueMode.AUTO),
        run_state_path=tmp_path / "run_state.json",
        worktree_root=tmp_path / "worktrees",
        log_dir=tmp_path / "logs",
        events_log_path=tmp_path / "events.jsonl",
        not_needed_review_state_path=tmp_path / "not_needed.json",
        report_dir=tmp_path / "reports",
        apply=apply,
        forge=forge,
        dispatch_remote_lock=lock,
    )


def _auto_rt(
    stderr: io.StringIO, qlock: Any = None, plock: Any = None, run_git: Any = None
) -> QueueRuntime:
    return QueueRuntime(
        stderr=stderr,
        open_queue_lock=lambda *_: qlock or _FakeLockSession(use_remote=True),  # type: ignore[arg-type,return-value]
        open_parent_lock=(lambda *_: plock) if plock is not None else None,  # type: ignore[arg-type]
        run_git=run_git or (lambda *_, **__: GitResult(0, "", "")),
        loop_runtime=_make_loop_runtime(stderr),
    )


def test_discover_next_open_epic_primary_label_and_fallback() -> None:
    from orchestune.dispatch.queue import discover_next_open_epic
    from orchestune.dispatch.queue_contracts import EpicSelectionStatus
    from orchestune.labels import EPIC_LABEL

    ep1 = replace(
        _make_issue(101, labels=(EPIC_LABEL, "priority:high")), blocked_by=(999,)
    )
    ep2 = replace(
        _make_issue(102, labels=(EPIC_LABEL, "priority:medium")), blocked_by=(999,)
    )
    ep3 = _make_issue(103, labels=(EPIC_LABEL, "priority:low"))
    forge = _AutoDiscoveryFakeForge(
        labeled_epics=[ep1, ep2, ep3],
        fallback_epics=[_make_issue(999)],
        states={999: "OPEN"},
    )
    sel = discover_next_open_epic(forge)  # type: ignore[arg-type]
    assert (
        sel.status == EpicSelectionStatus.SELECTED
        and sel.selected
        and sel.selected.number == 103
    )
    assert (
        forge.label_calls == [(EPIC_LABEL, "open")]
        and forge.fallback_calls == 0
        and forge.state_calls == [999]
    )

    fb_forge = _AutoDiscoveryFakeForge(
        labeled_epics=[], fallback_epics=[_make_issue(201)]
    )
    fb_sel = discover_next_open_epic(fb_forge)  # type: ignore[arg-type]
    assert (
        fb_sel.status == EpicSelectionStatus.SELECTED
        and fb_sel.selected
        and fb_sel.selected.number == 201
        and fb_forge.fallback_calls == 1
    )


def test_auto_queue_empty_and_all_blocked(tmp_path: Path) -> None:
    from orchestune.dispatch.queue import run_auto_epic_queue
    from orchestune.labels import EPIC_LABEL, StatusLabel

    stderr = io.StringIO()
    code_empty = run_auto_epic_queue(
        _auto_cfg(tmp_path, _AutoDiscoveryFakeForge(labeled_epics=[])),
        loop_options=DispatchLoopOptions(interval=0),
        run_cycle=lambda _: CycleExecutionOutcome(0),
        cwd=tmp_path,
        runtime=_auto_rt(stderr),
    )
    assert (
        code_empty == 0
        and "[orchestune:queue] auto_queue_empty exit_code=0" in stderr.getvalue()
    )

    stderr_blk = io.StringIO()
    blk_forge = _AutoDiscoveryFakeForge(
        labeled_epics=[
            replace(_make_issue(201, labels=(EPIC_LABEL,)), blocked_by=(900,)),
            _make_issue(202, labels=(EPIC_LABEL, StatusLabel.BLOCKED_HUMAN_REVIEW)),
        ],
        states={900: "OPEN"},
    )
    code_blk = run_auto_epic_queue(
        _auto_cfg(tmp_path, blk_forge),
        loop_options=DispatchLoopOptions(interval=0),
        run_cycle=lambda _: CycleExecutionOutcome(0),
        cwd=tmp_path,
        runtime=_auto_rt(stderr_blk),
    )
    assert code_blk == DispatchLoopExitCode.HUMAN_INTERVENTION_REQUIRED
    assert (
        "#201" in stderr_blk.getvalue() and "blocked_by_open" in stderr_blk.getvalue()
    )
    assert "#202" in stderr_blk.getvalue() and "hold_label" in stderr_blk.getvalue()


def test_auto_queue_loop_rediscovers_and_single_shot_and_dry_run(
    tmp_path: Path,
) -> None:
    from orchestune.dispatch.queue import run_auto_epic_queue
    from orchestune.labels import EPIC_LABEL

    ep1, ep2 = (
        _make_issue(101, labels=(EPIC_LABEL, "priority:medium")),
        replace(
            _make_issue(102, labels=(EPIC_LABEL, "priority:high")), blocked_by=(101,)
        ),
    )
    forge = _AutoDiscoveryFakeForge(
        labeled_epics=[ep1, ep2], states={101: "OPEN", 102: "OPEN"}
    )
    stderr, qlock, git_calls, executed = (
        io.StringIO(),
        _FakeLockSession(use_remote=True),
        [],
        [],
    )

    def run_cycle(c: DispatcherConfig) -> CycleExecutionOutcome:
        executed.append(c.parent_issue_number)
        forge._states[c.parent_issue_number] = "CLOSED"
        forge.labeled_epics = [
            replace(ep, state="CLOSED") if ep.number == c.parent_issue_number else ep
            for ep in forge.labeled_epics
        ]
        return CycleExecutionOutcome(0, run_result=_make_run_result("parent_closed"))

    def fake_git(args: list[str], **_: Any) -> GitResult:
        git_calls.append(args)
        return GitResult(0, "", "")

    assert (
        run_auto_epic_queue(
            _auto_cfg(tmp_path, forge),
            loop_options=DispatchLoopOptions(interval=0, max_cycles=10),
            run_cycle=run_cycle,
            cwd=tmp_path,
            runtime=_auto_rt(stderr, qlock=qlock, run_git=fake_git),
        )
        == 0
    )
    assert (
        executed == [101, 102]
        and git_calls == [["fetch", "origin", "main"], ["fetch", "origin", "main"]]
        and qlock.active_parents == [101, 102]
        and qlock.released
    )

    ss_forge = _AutoDiscoveryFakeForge(
        labeled_epics=[
            _make_issue(101, labels=(EPIC_LABEL, "priority:low")),
            _make_issue(102, labels=(EPIC_LABEL, "priority:high")),
        ]
    )
    plock, ss_exec, dry_exec, dry_err = (
        _FakeLockSession(use_remote=True),
        [],
        [],
        io.StringIO(),
    )

    def ss_cycle(c: DispatcherConfig) -> CycleExecutionOutcome:
        ss_exec.append(c.parent_issue_number)
        return CycleExecutionOutcome(0)

    def dry_cycle(c: DispatcherConfig) -> CycleExecutionOutcome:
        dry_exec.append(c.parent_issue_number)
        return CycleExecutionOutcome(0, run_result=_make_run_result("ok"))

    rt_ss = _auto_rt(io.StringIO(), plock=plock)
    c1 = run_auto_epic_queue(
        _auto_cfg(tmp_path, ss_forge),
        loop_options=None,
        run_cycle=ss_cycle,
        cwd=tmp_path,
        runtime=rt_ss,
    )
    assert (
        c1 == 0
        and ss_exec == [102]
        and plock.acquire_calls == [False]
        and plock.released
    )

    def no_lock(*_: Any) -> Any:
        raise AssertionError("no lock")

    rt_dry = QueueRuntime(
        stderr=dry_err, open_queue_lock=no_lock, open_parent_lock=no_lock
    )
    c2 = run_auto_epic_queue(
        _auto_cfg(tmp_path, ss_forge, apply=False, lock="auto"),
        loop_options=None,
        run_cycle=dry_cycle,
        cwd=tmp_path,
        runtime=rt_dry,
    )
    assert (
        c2 == 0
        and dry_exec == [102]
        and "[orchestune:queue] auto_selected=#102" in dry_err.getvalue()
    )


def test_dispatcher_main_routes_auto_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def fake_auto(cfg: DispatcherConfig, *, loop_options: Any = None, **_: Any) -> int:
        captured["mode"], captured["loop_options"] = cfg.parent_queue.mode, loop_options
        return 0

    monkeypatch.setattr(dispatcher, "run_auto_epic_queue", fake_auto)
    monkeypatch.setattr(dispatcher, "_validate_apply_ci_command", lambda *_: None)
    monkeypatch.setattr(
        dispatcher,
        "load_and_resolve_config",
        lambda **_: _auto_cfg(tmp_path, _FakeForge({})),
    )
    assert dispatcher.main(["--apply", "--loop"], cwd=tmp_path) == 0
    assert (
        captured["mode"] == EpicQueueMode.AUTO and captured["loop_options"] is not None
    )


def test_create_queue_lock_and_queue_runners_use_valid_dispatch_lock_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime, timedelta

    from orchestune.dispatch import queue as queue_mod
    from orchestune.dispatch import remote_lock
    from orchestune.dispatch.queue import _create_queue_lock, run_auto_epic_queue
    from orchestune.dispatch.remote_lock_contracts import (
        DispatchLockRecord,
        DispatchLockResult,
        DispatchLockStatus,
        format_utc_iso8601,
    )

    cfg = _auto_cfg(tmp_path, _AutoDiscoveryFakeForge(labeled_epics=[]), lock="auto")
    seen_modes: list[tuple[str, str]] = []

    monkeypatch.setattr(queue_mod, "resolve_lock_repo_root", lambda _p: tmp_path)
    monkeypatch.setattr(remote_lock, "has_git_remote", lambda *_a, **_kw: True)

    def fake_acquire(
        _repo_root: Path,
        *,
        parent_issue_number: int | None = None,
        scope: str = "parent",
        mode: str = "single",
        ttl_seconds: int = 900,
        now: Any = None,
        remote: str = "origin",
    ) -> DispatchLockResult:
        seen_modes.append((scope, mode))
        ts = now or datetime.now(UTC)
        rec = DispatchLockRecord(
            schema_version=1,
            lock_id="lock-1",
            parent_issue_number=parent_issue_number,
            holder_id="holder-1",
            mode=mode,
            acquired_at=format_utc_iso8601(ts),
            renewed_at=format_utc_iso8601(ts),
            expires_at=format_utc_iso8601(ts + timedelta(seconds=ttl_seconds)),
            ttl_seconds=ttl_seconds,
            scope=scope,
        )
        return DispatchLockResult(
            status=DispatchLockStatus.ACQUIRED,
            ref="refs/orchestune/dispatch-locks/queue",
            record=rec,
            commit_sha="0" * 40,
        )

    def fake_release(*_a: Any, **_kw: Any) -> DispatchLockResult:
        return DispatchLockResult(
            status=DispatchLockStatus.RELEASED,
            ref="refs/orchestune/dispatch-locks/queue",
        )

    monkeypatch.setattr(remote_lock, "acquire_dispatch_lock", fake_acquire)
    monkeypatch.setattr(remote_lock, "release_dispatch_lock", fake_release)

    assert _create_queue_lock(cfg, tmp_path, QueueRuntime()).mode == "single"
    assert _create_queue_lock(cfg, tmp_path, QueueRuntime(), mode="loop").mode == "loop"

    err_loop = io.StringIO()
    code_loop = run_auto_epic_queue(
        cfg,
        loop_options=DispatchLoopOptions(max_cycles=1),
        run_cycle=lambda _c: CycleExecutionOutcome(0),
        cwd=tmp_path,
        runtime=QueueRuntime(stderr=err_loop),
    )
    assert code_loop == 0

    err_single = io.StringIO()
    code_single = run_auto_epic_queue(
        cfg,
        loop_options=None,
        run_cycle=lambda _c: CycleExecutionOutcome(0),
        cwd=tmp_path,
        runtime=QueueRuntime(stderr=err_single),
    )
    assert code_single == 0

    explicit_cfg = _base_config(
        tmp_path, (101,), {101: "CLOSED"}, dispatch_remote_lock="auto"
    )
    err_explicit = io.StringIO()
    code_explicit = run_explicit_epic_queue(
        explicit_cfg,
        loop_options=DispatchLoopOptions(max_cycles=1),
        run_cycle=lambda _c: CycleExecutionOutcome(0),
        cwd=tmp_path,
        runtime=QueueRuntime(stderr=err_explicit),
    )
    assert code_explicit == 0
    assert seen_modes == [("queue", "loop"), ("queue", "single"), ("queue", "loop")]
