"""#820: an Integrator cycle is bounded, stops what it started and keeps a durable budget.

Git and GitHub are doubled by ``integrator_env``; the dependency/CI runner is scripted
so each outcome (success, non-zero exit, timeout, unconfirmed stop, ...) is exact.
Real process behaviour is covered separately in ``test_managed_process*.py`` and by the
real-git test at the end of this module.
"""

from __future__ import annotations

import subprocess
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from orchestune.infra.managed_process import (
    ManagedProcessResult,
    ManagedProcessSpec,
    ProcessOutcome,
)
from orchestune.integrator import Integrator, IntegratorConfig
from orchestune.integrator.execution import ExecutionState
from orchestune.integrator.timeout_retry import (
    EVENT_FINISHED,
    EVENT_RESERVED,
    BudgetReadError,
)
from orchestune.worktree_ops.temp_branches import load_holds
from tests.conftest import IntegratorEnv, make_done_issue
from tests.integrator_execution_timeout_support import (
    PRE_MERGE_SHA,
    ScriptedRunner,
    _events,
    _git,
    _integrator,
    _kinds,
    _pushed,
    _result,
    _worktree_removed,
    make_clock,
    make_one_task,
)

pytestmark = pytest.mark.integration


@pytest.fixture
def one_task(integrator_env: IntegratorEnv) -> IntegratorEnv:
    return make_one_task(integrator_env)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    return make_clock(monkeypatch)


def test_active_generation_does_not_swallow_unexpected_budget_store_errors() -> None:
    state = cast(Any, object.__new__(ExecutionState))
    state.budget = None
    state.scope = SimpleNamespace(cleanup_phase=nullcontext)

    def fail_unexpectedly():
        raise RuntimeError("unexpected store failure")

    state.store = SimpleNamespace(load=fail_unexpectedly)

    with pytest.raises(RuntimeError, match="unexpected store failure"):
        state._active_generation()


def test_active_generation_defaults_for_a_typed_budget_read_failure() -> None:
    state = cast(Any, object.__new__(ExecutionState))
    state.budget = None
    state.scope = SimpleNamespace(cleanup_phase=nullcontext)

    def fail_read():
        raise BudgetReadError("budget unavailable")

    state.store = SimpleNamespace(load=fail_read)

    assert state._active_generation() == 1


class TestConfirmedTimeout:
    def test_a_ci_timeout_is_its_own_status_and_never_requeues_the_worker(
        self, one_task: IntegratorEnv, fake_forge: MagicMock, tmp_path: Path
    ) -> None:
        runner = ScriptedRunner(
            lambda spec: _result(
                spec,
                ProcessOutcome.TIMED_OUT,
                stdout_tail="running tests...",
                stderr_tail="Terminated",
            )
        )

        res = _integrator(tmp_path, runner).run()

        assert res["status"] == "execution_timed_out"
        assert "failed" not in res
        failure = res["execution_failures"][0]
        assert failure["cause"] == "ci_timeout"
        assert failure["stage"] == "ci"
        assert (failure["issue_number"], failure["subtask_id"]) == (1, "task-1")
        assert failure["configured_limit_seconds"] == 1800.0
        assert failure["effective_limit_seconds"] == 1800.0
        assert failure["stop_confirmed"] is True
        assert failure["rollback_confirmed"] is True
        assert failure["side_effect_state"] == "none"
        assert failure["attempt"] == 1 and failure["max_attempts"] == 3
        assert failure["next_retry_at"]
        assert "Terminated" in failure["output_tail"]
        # Not an ordinary CI failure: the worker is not re-queued or told "CI failed".
        one_task.add_label.assert_not_called()
        one_task.remove_label.assert_not_called()
        one_task.add_comment.assert_not_called()

    def test_the_merge_is_rolled_back_to_the_saved_sha_after_the_stop(
        self, one_task: IntegratorEnv, tmp_path: Path
    ) -> None:
        runner = ScriptedRunner(ProcessOutcome.TIMED_OUT)

        _integrator(tmp_path, runner).run()

        reset = one_task.calls_with("reset", "--hard")
        assert [call.args[0] for call in reset] == [
            ["git", "reset", "--hard", PRE_MERGE_SHA]
        ]
        assert one_task.call_index(one_task.calls_with("merge", "--no-ff")[0]) < (
            one_task.call_index(reset[0])
        )

    def test_nothing_unreflected_is_pushed_included_closed_or_deleted(
        self, integrator_env: IntegratorEnv, tmp_path: Path
    ) -> None:
        integrator_env.set_done_issues(
            make_done_issue(1, subtask_id="task-1"),
            make_done_issue(2, subtask_id="task-2", depends_on=("task-1",)),
        )
        _git(integrator_env)
        # Optimistic batch [task-1, task-2] fails CI, then bisect runs task-1
        # (passes) and task-2 (times out): the whole cycle is abandoned.
        runner = ScriptedRunner(
            ProcessOutcome.NONZERO_EXIT,
            ProcessOutcome.SUCCESS,
            ProcessOutcome.TIMED_OUT,
        )

        res = _integrator(tmp_path, runner).run()

        assert res["status"] == "execution_timed_out"
        assert res["merged"] == []
        assert not _pushed(integrator_env)
        integrator_env.close_issue.assert_not_called()
        integrator_env.add_label.assert_not_called()
        integrator_env.delete_branch.assert_not_called()
        integrator_env.create_pull_request.assert_not_called()
        integrator_env.merge_pull_request.assert_not_called()
        assert res["execution_failures"][0]["subtask_id"] == "task-2"

    def test_the_worktree_is_removed_after_a_confirmed_timeout(
        self, one_task: IntegratorEnv, tmp_path: Path
    ) -> None:
        _integrator(tmp_path, ScriptedRunner(ProcessOutcome.TIMED_OUT)).run()

        assert _worktree_removed(one_task)
        assert load_holds(tmp_path) == []

    def test_a_failed_worktree_removal_is_reported_not_silent_or_fatal(
        self, integrator_env: IntegratorEnv, tmp_path: Path, capsys: Any
    ) -> None:
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))

        def handler(args: list[str]) -> Any:
            if args[:3] == ["git", "worktree", "remove"]:
                raise subprocess.CalledProcessError(1, args, stderr=b"busy")
            if args[:3] == ["git", "rev-parse", "HEAD"]:
                return subprocess.CompletedProcess(args, 0, stdout=f"{PRE_MERGE_SHA}\n")
            return None

        integrator_env.stub_git(handler)

        res = _integrator(tmp_path, ScriptedRunner(ProcessOutcome.TIMED_OUT)).run()

        # The result is already saved and the processes stopped: still a clean timeout.
        assert res["status"] == "execution_timed_out"
        assert "could not remove the temporary integration worktree" in (
            capsys.readouterr().err
        )

    def test_the_worktree_is_removed_only_after_the_result_is_saved(
        self, one_task: IntegratorEnv, fake_forge: MagicMock, tmp_path: Path
    ) -> None:
        saved_before_removal: list[bool] = []
        real = one_task.run.side_effect

        def watch(args: list[str], **kwargs: Any) -> Any:
            if args[:3] == ["git", "worktree", "remove"]:
                saved_before_removal.append(
                    (EVENT_FINISHED, "ci_timeout") in _kinds(fake_forge)
                )
            return real(args, **kwargs)

        one_task.run.side_effect = watch

        _integrator(tmp_path, ScriptedRunner(ProcessOutcome.TIMED_OUT)).run()

        assert saved_before_removal == [True]

    def test_the_attempt_is_reserved_before_ci_and_finished_after(
        self, one_task: IntegratorEnv, fake_forge: MagicMock, tmp_path: Path
    ) -> None:
        seen_before_ci: list[list[tuple[str, str | None]]] = []

        def ci(spec: ManagedProcessSpec) -> ManagedProcessResult:
            seen_before_ci.append(_kinds(fake_forge))
            return _result(spec, ProcessOutcome.TIMED_OUT)

        _integrator(tmp_path, ScriptedRunner(ci)).run()

        assert seen_before_ci == [[(EVENT_RESERVED, None)]]
        assert _kinds(fake_forge) == [
            (EVENT_RESERVED, None),
            (EVENT_FINISHED, "ci_timeout"),
        ]
        finished = _events(fake_forge)[-1]
        assert finished.stop_confirmed is True and finished.rollback_confirmed is True
        assert finished.next_retry_at is not None
        assert finished.targets[0].subtask_id == "task-1"

    def test_dry_run_starts_nothing_and_writes_nothing(
        self, one_task: IntegratorEnv, fake_forge: MagicMock, tmp_path: Path
    ) -> None:
        runner = ScriptedRunner(ProcessOutcome.TIMED_OUT)

        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100,
                apply=False,
                repository_root=tmp_path,
                process_runner=runner,
            )
        ).run()

        assert res["status"] == "success"
        assert runner.calls == []
        fake_forge.create_issue_comment.assert_not_called()
        one_task.add_label.assert_not_called()

    def test_dry_run_still_validates_the_policy(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="integration_ci_timeout_seconds"):
            IntegratorConfig(
                parent_issue_number=100,
                apply=False,
                repository_root=tmp_path,
                integration_ci_timeout_seconds=0,
            )


class TestNormalOutcomesAreUnchanged:
    def test_a_nonzero_ci_exit_still_requeues_and_is_not_counted(
        self, one_task: IntegratorEnv, fake_forge: MagicMock, tmp_path: Path
    ) -> None:
        runner = ScriptedRunner(
            lambda spec: _result(
                spec, ProcessOutcome.NONZERO_EXIT, stderr_tail="1 failed"
            )
        )

        res = _integrator(tmp_path, runner).run()

        assert res["status"] == "failure"
        assert res["failed"] == ["task-1"]
        one_task.add_label.assert_called_with(1, "status:queued")
        assert "1 failed" in one_task.add_comment.call_args[0][1]
        assert "execution_failures" not in res
        assert _kinds(fake_forge) == [
            (EVENT_RESERVED, None),
            (EVENT_FINISHED, "failed"),
        ]

    def test_a_ci_start_failure_is_an_ordinary_failure_with_its_reason(
        self, one_task: IntegratorEnv, tmp_path: Path
    ) -> None:
        runner = ScriptedRunner(
            lambda spec: _result(
                spec, ProcessOutcome.START_FAILED, detail="FileNotFoundError: ci"
            )
        )

        res = _integrator(tmp_path, runner).run()

        assert res["status"] == "failure"
        assert "FileNotFoundError: ci" in one_task.add_comment.call_args[0][1]

    def test_success_closes_the_generation_so_old_timeouts_stop_counting(
        self, one_task: IntegratorEnv, fake_forge: MagicMock, tmp_path: Path, clock
    ) -> None:
        _integrator(tmp_path, ScriptedRunner(ProcessOutcome.TIMED_OUT)).run()
        clock[1] += 3600
        res = _integrator(tmp_path, ScriptedRunner()).run()

        assert res["status"] == "success"
        outcomes = [e.outcome for e in _events(fake_forge) if e.event == EVENT_FINISHED]
        assert outcomes == ["ci_timeout", "success"]

    def test_dependency_preparation_is_skipped_without_a_pyproject(
        self, integrator_env: IntegratorEnv, tmp_path: Path
    ) -> None:
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        _git(integrator_env)
        # The (mocked) worktree has no pyproject.toml, so only the CI stage runs.
        runner = ScriptedRunner()

        res = _integrator(tmp_path, runner).run()

        assert res["status"] == "success"
        assert [spec.stage for spec in runner.calls] == ["ci"]


class TestBounds:
    @pytest.mark.parametrize("started_at", [1000.0, 412.007])
    def test_the_stage_limit_is_capped_by_the_remaining_cycle_time(
        self,
        one_task: IntegratorEnv,
        tmp_path: Path,
        clock: list[float],
        started_at: float,
    ) -> None:
        clock[0] = started_at
        runner = ScriptedRunner()

        _integrator(
            tmp_path,
            runner,
            integration_cycle_timeout_seconds=100,
            integration_ci_timeout_seconds=1800,
        ).run()

        assert runner.calls[0].timeout_seconds <= 100

    def test_a_short_ci_limit_wins_over_a_long_cycle(
        self, one_task: IntegratorEnv, tmp_path: Path
    ) -> None:
        runner = ScriptedRunner()

        _integrator(
            tmp_path,
            runner,
            integration_cycle_timeout_seconds=3600,
            integration_ci_timeout_seconds=45,
        ).run()

        assert runner.calls[0].timeout_seconds == 45

    def test_the_deadline_is_not_renewed_per_task_or_stage(
        self, integrator_env: IntegratorEnv, tmp_path: Path, clock: list[float]
    ) -> None:
        integrator_env.set_done_issues(
            make_done_issue(1, subtask_id="task-1"),
            make_done_issue(2, subtask_id="task-2", depends_on=("task-1",)),
            make_done_issue(3, subtask_id="task-3", depends_on=("task-2",)),
        )
        _git(integrator_env)
        limits: list[float] = []

        def slow_ci_fail(spec: ManagedProcessSpec) -> ManagedProcessResult:
            limits.append(spec.timeout_seconds)
            clock[0] += 40
            return _result(spec, ProcessOutcome.NONZERO_EXIT)

        def slow_ci(spec: ManagedProcessSpec) -> ManagedProcessResult:
            limits.append(spec.timeout_seconds)
            clock[0] += 40
            return _result(spec, ProcessOutcome.SUCCESS)

        # Optimistic batch fails (100s -> 60s), bisect task-1 passes (60s -> 20s),
        # bisect [task-2, task-3] gets 20s and runs out of cycle time at push guard.
        runner = ScriptedRunner(slow_ci_fail, slow_ci, slow_ci)

        res = _integrator(
            tmp_path,
            runner,
            integration_cycle_timeout_seconds=100,
            integration_ci_timeout_seconds=1800,
        ).run()

        # 100 s for the whole parent cycle: 100 -> 60 -> 20; task-3 gets what is left
        # and the third stage then runs out of cycle time at the push guard.
        assert limits == [100.0, 60.0, 20.0]
        assert res["status"] == "execution_timed_out"
        assert res["execution_failures"][0]["cause"] == "cycle_deadline_exceeded"

    def test_no_stage_starts_after_the_cycle_deadline(
        self, integrator_env: IntegratorEnv, tmp_path: Path, clock: list[float]
    ) -> None:
        integrator_env.set_done_issues(
            make_done_issue(1, subtask_id="task-1"),
            make_done_issue(2, subtask_id="task-2"),
        )
        _git(integrator_env)

        def consume_cycle(spec: ManagedProcessSpec) -> ManagedProcessResult:
            clock[0] += 500
            return _result(spec, ProcessOutcome.SUCCESS)

        runner = ScriptedRunner(consume_cycle)

        res = _integrator(tmp_path, runner, integration_cycle_timeout_seconds=100).run()

        assert len(runner.calls) == 1  # the second task's CI never starts
        assert res["status"] == "execution_timed_out"
        failure = res["execution_failures"][0]
        assert failure["cause"] == "cycle_deadline_exceeded"
        assert failure["rollback_confirmed"] is True
        assert not _pushed(integrator_env)

    def test_the_deadline_before_push_stops_the_cycle_without_a_write(
        self, one_task: IntegratorEnv, tmp_path: Path, clock: list[float]
    ) -> None:
        def pass_ci_then_run_out(spec: ManagedProcessSpec) -> ManagedProcessResult:
            clock[0] += 200
            return _result(spec, ProcessOutcome.SUCCESS)

        res = _integrator(
            tmp_path,
            ScriptedRunner(pass_ci_then_run_out),
            integration_cycle_timeout_seconds=100,
        ).run()

        assert res["status"] == "execution_timed_out"
        failure = res["execution_failures"][0]
        assert failure["stage"] == "PushTempBranchStep"
        assert failure["side_effect_state"] == "none"
        assert not _pushed(one_task)
        one_task.close_issue.assert_not_called()

    def test_cleanup_gets_its_own_budget_after_the_deadline(
        self, one_task: IntegratorEnv, tmp_path: Path, clock: list[float]
    ) -> None:
        def hang_past_the_deadline(spec: ManagedProcessSpec) -> ManagedProcessResult:
            clock[0] += 500
            return _result(spec, ProcessOutcome.TIMED_OUT)

        res = _integrator(
            tmp_path,
            ScriptedRunner(hang_past_the_deadline),
            integration_cycle_timeout_seconds=100,
        ).run()

        # Rollback and the result record still ran although the cycle had expired.
        assert res["status"] == "execution_timed_out"
        assert one_task.calls_with("reset", "--hard")
        assert _worktree_removed(one_task)

    def test_git_calls_are_bounded_by_the_scope(
        self, one_task: IntegratorEnv, tmp_path: Path
    ) -> None:
        _integrator(
            tmp_path, ScriptedRunner(), integration_command_timeout_seconds=7
        ).run()

        timeouts = {
            call.kwargs.get("timeout")
            for call in one_task.run.call_args_list
            if call.args[0][:2] == ["git", "merge"]
        }
        assert timeouts == {7}


class TestFailureRecordingWrites:
    """A timeout while *reporting* an ordinary failure leaves that write unknown."""

    def _ci_fails(self) -> ScriptedRunner:
        return ScriptedRunner(lambda spec: _result(spec, ProcessOutcome.NONZERO_EXIT))

    @pytest.mark.parametrize("write", ["add_label", "remove_label", "add_comment"])
    def test_a_write_timeout_while_reporting_ci_failure_is_indeterminate(
        self, one_task: IntegratorEnv, write: str, tmp_path: Path
    ) -> None:
        from orchestune.infra.execution_deadline import ExecutionCommandTimeout

        getattr(one_task, write).side_effect = ExecutionCommandTimeout(
            f"gh {write}", 60, "normal"
        )

        res = _integrator(tmp_path, self._ci_fails()).run()

        assert res["status"] == "execution_indeterminate"
        failure = res["execution_failures"][0]
        assert failure["cause"] == "side_effect_indeterminate"
        assert failure["stage"] == "record-task-failure"
        assert failure["side_effect_state"] == "unknown"
        assert (failure["issue_number"], failure["subtask_id"]) == (1, "task-1")
        assert load_holds(tmp_path)
        assert not _worktree_removed(one_task)

    def test_the_unknown_write_blocks_the_next_cycle_and_is_not_a_counted_timeout(
        self, one_task: IntegratorEnv, fake_forge: MagicMock, tmp_path: Path, clock
    ) -> None:
        from orchestune.infra.execution_deadline import ExecutionCommandTimeout

        one_task.add_comment.side_effect = ExecutionCommandTimeout("gh", 60, "normal")
        _integrator(tmp_path, self._ci_fails()).run()
        second = ScriptedRunner()

        res = _integrator(tmp_path, second).run()

        assert second.calls == []
        assert res["status"] == "execution_indeterminate"
        outcomes = [e.outcome for e in _events(fake_forge) if e.event == EVENT_FINISHED]
        assert outcomes == ["side_effect_indeterminate"]


class TestMergeTimeout:
    """A timed-out ``git merge`` never returns its saved SHA; it must still be used."""

    def _merge_times_out(self, args: list[str]) -> Any:
        raise subprocess.TimeoutExpired(args, 60)

    def test_a_merge_timeout_resets_to_the_sha_saved_before_it(
        self, integrator_env: IntegratorEnv, tmp_path: Path
    ) -> None:
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        _git(integrator_env, merge=self._merge_times_out)

        res = _integrator(tmp_path, ScriptedRunner()).run()

        assert res["status"] == "execution_timed_out"
        resets = integrator_env.calls_with("reset", "--hard")
        assert [call.args[0] for call in resets] == [
            ["git", "reset", "--hard", PRE_MERGE_SHA]
        ]
        failure = res["execution_failures"][0]
        assert failure["stage"] == "merge"
        assert failure["rollback_confirmed"] is True
        assert "failed" not in res  # not requeued as a merge conflict

    def test_a_failed_reset_after_a_merge_timeout_holds_the_worktree(
        self, integrator_env: IntegratorEnv, tmp_path: Path
    ) -> None:
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))

        def reset_fails(args: list[str]) -> Any:
            raise subprocess.CalledProcessError(1, args, stderr=b"locked")

        _git(integrator_env, merge=self._merge_times_out, reset=reset_fails)

        res = _integrator(tmp_path, ScriptedRunner()).run()

        assert res["status"] == "execution_cleanup_failed"
        assert res["execution_failures"][0]["rollback_confirmed"] is False
        assert load_holds(tmp_path)
        assert not _worktree_removed(integrator_env)

    def test_a_timeout_before_any_merge_needs_no_rollback(
        self, integrator_env: IntegratorEnv, tmp_path: Path
    ) -> None:
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))

        def fetch_times_out(args: list[str]) -> Any:
            if "fetch" in args and any("refs/heads/task" in a for a in args):
                raise subprocess.TimeoutExpired(args, 60)
            return None

        integrator_env.stub_git(fetch_times_out)

        res = _integrator(tmp_path, ScriptedRunner()).run()

        assert res["status"] == "execution_timed_out"
        assert not integrator_env.calls_with("reset", "--hard")
        assert res["execution_failures"][0]["rollback_confirmed"] is True
