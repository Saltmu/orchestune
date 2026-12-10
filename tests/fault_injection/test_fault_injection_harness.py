"""Unit tests for the L1 fault-injection harness and two-cycle recovery runner."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from orchestune.forge import Forge, ForgeError
from orchestune.infra import git_cli
from orchestune.infra.git_cli import GitResult
from orchestune.integrator import automerge_step
from tests.fake_forge_support import FakeForge
from tests.fault_injection_support import (
    FaultInjectingForge,
    FaultInjectingGitRunner,
    FaultPlan,
    FaultRule,
    SimulatedCrash,
    TwoCycleHarness,
)


class TestFaultPlanTimingAndMatching:
    def test_before_timing_raises_without_running_side_effect(self) -> None:
        inner = FakeForge()
        issue_num = inner.create_issue("title", "body")
        plan = FaultPlan().add(
            FaultRule(
                target="add_label",
                error=ForgeError("network down"),
                timing="before",
            )
        )
        forge = FaultInjectingForge(inner, plan)

        with pytest.raises(ForgeError, match="network down"):
            forge.add_label(issue_num, "status:in-progress")

        assert inner.get_issue_labels(issue_num) == ()
        plan.assert_triggered("add_label", min_count=1)
        assert plan.events[0].timing == "before"
        assert plan.events[0].call_index == 1
        assert plan.events[0].error_type == "ForgeError"

    def test_after_timing_commits_side_effect_and_crash_bypasses_except_exception(
        self,
    ) -> None:
        inner = FakeForge()
        pr_num = inner.create_pull_request("task/branch", "main", "PR", "body")
        plan = FaultPlan().add(
            FaultRule(
                target="merge_pull_request",
                error=lambda: SimulatedCrash("SIGKILL after merge"),
                timing="after",
            )
        )
        forge = FaultInjectingForge(inner, plan)

        caught_exception = False
        with pytest.raises(SimulatedCrash, match="SIGKILL after merge"):
            try:
                forge.merge_pull_request(pr_num)
            except Exception:  # noqa: BLE001
                caught_exception = True

        assert not caught_exception
        assert inner.get_pull_request(pr_num).state == "MERGED"
        plan.assert_triggered("merge_pull_request")
        assert plan.events[0].timing == "after"
        assert plan.events[0].error_type == "SimulatedCrash"

    def test_on_call_int_and_frozenset_with_predicate(self) -> None:
        plan = FaultPlan().add(
            FaultRule(
                target="op",
                error=lambda: RuntimeError("boom"),
                on_call=frozenset({2, 4}),
                predicate=lambda args, kwargs: args[0] == "hit",
            )
        )
        executed: list[str] = []

        def op(tag: str) -> str:
            executed.append(tag)
            return tag

        # Non-matching predicate does not advance match counter
        assert plan.intercept("op", op, "miss") == "miss"
        # Match #1 -> no fault
        assert plan.intercept("op", op, "hit") == "hit"
        # Match #2 -> fault
        with pytest.raises(RuntimeError, match="boom"):
            plan.intercept("op", op, "hit")
        # Match #3 -> no fault
        assert plan.intercept("op", op, "hit") == "hit"
        # Match #4 -> fault
        with pytest.raises(RuntimeError, match="boom"):
            plan.intercept("op", op, "hit")

        assert executed == ["miss", "hit", "hit"]
        plan.assert_triggered("op", min_count=2)
        assert [event.call_index for event in plan.events] == [2, 4]

    def test_disable_enable_reset_counts_and_assert_triggered(self) -> None:
        plan = FaultPlan().add(
            FaultRule(target="ping", error=ValueError("fail"), on_call=1)
        )

        with pytest.raises(AssertionError):
            plan.assert_triggered("ping")

        plan.disable()
        assert plan.intercept("ping", lambda: "ok") == "ok"
        assert plan.events == []

        plan.enable()
        with pytest.raises(ValueError, match="fail"):
            plan.intercept("ping", lambda: "ok")
        assert len(plan.events) == 1

        # Second call does not fire because on_call=1
        assert plan.intercept("ping", lambda: "ok") == "ok"

        # After reset_counts, next call fires again
        plan.reset_counts()
        with pytest.raises(ValueError, match="fail"):
            plan.intercept("ping", lambda: "ok")
        plan.assert_triggered("ping", min_count=2)
        plan.assert_triggered(min_count=2)


class TestFaultInjectingForge:
    def test_satisfies_forge_protocol_and_delegates_transparently(self) -> None:
        inner = FakeForge()
        plan = FaultPlan()
        forge = FaultInjectingForge(inner, plan)

        assert isinstance(forge, Forge)

        issue_num = forge.create_issue("Hello", "Body", labels=("status:queued",))
        assert forge.issues[issue_num].title == "Hello"
        assert forge.get_issue_labels(issue_num) == ("status:queued",)
        assert forge.comments == {}


class TestFaultInjectingGitRunner:
    def test_install_replaces_run_git_and_supports_exact_and_wildcard_targets(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        executed: list[list[str]] = []

        def fake_delegate(
            args: list[str],
            *,
            cwd: str | Path | None,
            check: bool = True,
            env: dict[str, str] | None = None,
            isolate_git_env: bool = True,
            input_text: str | None = None,
        ) -> GitResult:
            del cwd, check, env, isolate_git_env, input_text
            executed.append(list(args))
            return GitResult(returncode=0, stdout="ok\n", stderr="")

        plan = (
            FaultPlan()
            .add(
                FaultRule(
                    target="git:push",
                    error=SimulatedCrash("crash after push"),
                    timing="after",
                )
            )
            .add(
                FaultRule(
                    target="git:*",
                    error=OSError("git broken"),
                    on_call=2,
                    timing="before",
                )
            )
        )
        runner = FaultInjectingGitRunner(plan, delegate=fake_delegate).install(
            monkeypatch
        )
        assert git_cli.run_git is runner

        # Call 1 (git:push): git:* count=1 (no fire), delegate runs, git:push after fires
        with pytest.raises(SimulatedCrash, match="crash after push"):
            git_cli.run_git(["push", "origin", "main"], cwd=None)
        assert executed == [["push", "origin", "main"]]

        # Call 2 (git:fetch): git:* count=2 -> before fires, delegate not called
        with pytest.raises(OSError, match="git broken"):
            git_cli.run_git(["fetch", "origin"], cwd=None)
        assert executed == [["push", "origin", "main"]]

        plan.assert_triggered("git:push", min_count=1)
        plan.assert_triggered("git:*", min_count=2)

    def test_install_patches_already_imported_production_aliases(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plan = FaultPlan().add(
            FaultRule(
                target="git:push",
                error=SimulatedCrash("push intercepted at call site"),
                timing="before",
            )
        )
        runner = FaultInjectingGitRunner(plan).install(monkeypatch)

        assert automerge_step.run_git is runner
        with pytest.raises(SimulatedCrash, match="push intercepted at call site"):
            automerge_step.run_git(["push", "origin", "parent/issue-2350"], cwd=None)

        assert runner.calls == []
        plan.assert_triggered("git:push", min_count=1)

    def test_default_in_memory_response_without_delegate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plan = FaultPlan()
        FaultInjectingGitRunner(plan).install(monkeypatch)

        result = git_cli.run_git(["status"], cwd=None)
        assert result == GitResult(returncode=0, stdout="", stderr="")


class TestTwoCycleHarness:
    def test_wipe_clock_faulty_and_recovery_cycles(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        inner = FakeForge()
        issue_num = inner.create_issue("Task", "Body")
        plan = FaultPlan().add(
            FaultRule(
                target="add_label",
                error=SimulatedCrash("crash after label"),
                timing="after",
            )
        )
        forge = FaultInjectingForge(inner, plan)
        harness = TwoCycleHarness(workspace=tmp_path, forge=forge, plan=plan)

        # Virtual clock + no-op sleep
        sleep_mod: Any = SimpleNamespace(sleep=time.sleep, time=time.time)
        harness.install_virtual_clock(monkeypatch, sleep_modules=(sleep_mod,))
        start_now = time.time()
        assert start_now == 1_700_000_000.0
        assert sleep_mod.time() == 1_700_000_000.0
        time.sleep(999.0)
        sleep_mod.sleep(999.0)
        assert harness.advance_clock(120.5) == 1_700_000_120.5
        assert time.time() == 1_700_000_120.5
        assert sleep_mod.time() == 1_700_000_120.5

        # Create volatile state files and worktrees dir
        (tmp_path / "run_state.json").write_text("{}", encoding="utf-8")
        (tmp_path / "events.jsonl").write_text("{}\n", encoding="utf-8")
        (tmp_path / "cycle_cache.json").write_text("{}", encoding="utf-8")
        wt_dir = tmp_path / "worktrees" / "task-1"
        wt_dir.mkdir(parents=True)
        (wt_dir / "file.txt").write_text("x", encoding="utf-8")
        persistent = tmp_path / "keep.txt"
        persistent.write_text("keep", encoding="utf-8")

        # Cycle 1: faulty cycle
        exc = harness.run_faulty_cycle(
            lambda: forge.add_label(issue_num, "status:in-progress")
        )
        assert isinstance(exc, SimulatedCrash)
        assert "status:in-progress" in inner.get_issue_labels(issue_num)

        # Wipe volatile state (preserving worktrees first, then removing them)
        harness.wipe_volatile_state()
        assert not (tmp_path / "run_state.json").exists()
        assert not (tmp_path / "events.jsonl").exists()
        assert not (tmp_path / "cycle_cache.json").exists()
        assert (tmp_path / "worktrees").exists()
        assert persistent.exists()

        harness.wipe_volatile_state(remove_worktrees=True)
        assert not (tmp_path / "worktrees").exists()
        assert persistent.exists()

        # Cycle 2: recovery cycle disables faults and succeeds
        def recover() -> tuple[str, ...]:
            forge.add_label(issue_num, "status:done")
            return tuple(forge.get_issue_labels(issue_num))

        labels = harness.run_recovery_cycle(recover)
        assert not plan.enabled
        assert labels == ("status:in-progress", "status:done")

    def test_run_faulty_cycle_fails_when_expected_error_not_raised(
        self, tmp_path: Path
    ) -> None:
        inner = FakeForge()
        plan = FaultPlan()
        forge = FaultInjectingForge(inner, plan)
        harness = TwoCycleHarness(workspace=tmp_path, forge=forge, plan=plan)

        with pytest.raises(AssertionError, match="SimulatedCrash"):
            harness.run_faulty_cycle(lambda: "no crash")

    def test_run_faulty_cycle_fails_when_error_not_from_fault_plan(
        self, tmp_path: Path
    ) -> None:
        inner = FakeForge()
        plan = FaultPlan()
        forge = FaultInjectingForge(inner, plan)
        harness = TwoCycleHarness(workspace=tmp_path, forge=forge, plan=plan)

        def manual_crash() -> None:
            raise SimulatedCrash("manual")

        with pytest.raises(AssertionError, match="FaultPlan"):
            harness.run_faulty_cycle(manual_crash)
