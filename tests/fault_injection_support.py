"""Shared L1 fault-injection test harness and two-cycle recovery runner."""

from __future__ import annotations

import shutil
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, TypeVar

import pytest

from orchestune.forge import Forge, IssueForge, PullRequestForge, RepoAdminForge
from orchestune.infra import git_cli
from orchestune.infra.git_cli import GitResult
from tests.fake_forge_support import FakeForge

T = TypeVar("T")

FaultTiming = Literal["before", "after"]
FaultPredicate = Callable[[tuple[Any, ...], dict[str, Any]], bool]
FaultErrorFactory = BaseException | Callable[[], BaseException]

_ARGS_SUMMARY_MAX_LEN = 200
_FORGE_PROTOCOLS = (IssueForge, PullRequestForge, RepoAdminForge, Forge)
_ORIGINAL_RUN_GIT = git_cli.run_git


class SimulatedCrash(BaseException):
    """プロセス強制終了を模す疑似クラッシュ。プロダクションの `except Exception` を貫通する。"""


@dataclass(frozen=True)
class FaultRule:
    target: str
    error: FaultErrorFactory
    on_call: int | frozenset[int] = 1
    timing: FaultTiming = "before"
    predicate: FaultPredicate | None = None


@dataclass(frozen=True)
class FaultEvent:
    target: str
    call_index: int
    timing: FaultTiming
    error_type: str
    args_summary: str


def _target_matches(rule_target: str, target: str) -> bool:
    if rule_target == target or rule_target == "*":
        return True
    if rule_target.endswith(":*"):
        return target.startswith(rule_target[:-1])
    return False


def _matches_call_index(on_call: int | frozenset[int], call_index: int) -> bool:
    if isinstance(on_call, int):
        return call_index == on_call
    return call_index in on_call


def _build_error(factory: FaultErrorFactory) -> BaseException:
    if isinstance(factory, BaseException):
        return factory
    return factory()


def _summarize_args(args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
    summary = f"args={args!r}, kwargs={kwargs!r}"
    if len(summary) > _ARGS_SUMMARY_MAX_LEN:
        return f"{summary[: _ARGS_SUMMARY_MAX_LEN - 3]}..."
    return summary


def _noop_sleep(_seconds: float) -> None:
    return None


def _is_run_git_alias(attr_val: Any, current_run_git: Any) -> bool:
    if attr_val is current_run_git or attr_val is _ORIGINAL_RUN_GIT:
        return True
    return (
        callable(attr_val)
        and getattr(attr_val, "__module__", None) == git_cli.__name__
        and getattr(attr_val, "__name__", None) == "run_git"
    )


@dataclass
class FaultPlan:
    rules: list[FaultRule] = field(default_factory=list)
    events: list[FaultEvent] = field(default_factory=list)
    _counts: dict[int, int] = field(default_factory=dict)
    enabled: bool = True

    def add(self, rule: FaultRule) -> FaultPlan:
        self.rules.append(rule)
        return self

    def disable(self) -> None:
        self.enabled = False

    def enable(self) -> None:
        self.enabled = True

    def reset_counts(self) -> None:
        self._counts.clear()

    def _evaluate_rules(
        self,
        target: str,
        timing: FaultTiming,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> None:
        for idx, rule in enumerate(self.rules):
            if rule.timing != timing or not _target_matches(rule.target, target):
                continue
            if rule.predicate is not None and not rule.predicate(args, kwargs):
                continue
            call_index = self._counts.get(idx, 0) + 1
            self._counts[idx] = call_index
            if _matches_call_index(rule.on_call, call_index):
                err = _build_error(rule.error)
                self.events.append(
                    FaultEvent(
                        target=target,
                        call_index=call_index,
                        timing=timing,
                        error_type=type(err).__name__,
                        args_summary=_summarize_args(args, kwargs),
                    )
                )
                raise err

    def intercept(
        self, target: str, fn: Callable[..., T], *args: Any, **kwargs: Any
    ) -> T:
        if not self.enabled:
            return fn(*args, **kwargs)
        self._evaluate_rules(target, "before", args, kwargs)
        result = fn(*args, **kwargs)
        self._evaluate_rules(target, "after", args, kwargs)
        return result

    def assert_triggered(
        self, target: str | None = None, *, min_count: int = 1
    ) -> None:
        matched = (
            self.events
            if target is None
            else [e for e in self.events if _target_matches(target, e.target)]
        )
        if len(matched) < min_count:
            scope = target if target is not None else "<any>"
            raise AssertionError(
                f"Expected at least {min_count} fault event(s) for {scope}, "
                f"got {len(matched)}"
            )


class FaultInjectingForge:
    """Transparent Forge proxy that intercepts FakeForge method calls via FaultPlan."""

    def __init__(self, inner: FakeForge, plan: FaultPlan) -> None:
        self._inner = inner
        self._plan = plan

    @property
    def inner(self) -> FakeForge:
        return self._inner

    @property
    def plan(self) -> FaultPlan:
        return self._plan

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr

        def _wrapped(*args: Any, **kwargs: Any) -> Any:
            return self._plan.intercept(name, attr, *args, **kwargs)

        return _wrapped


def _make_forge_method(name: str) -> Callable[..., Any]:
    def _method(self: FaultInjectingForge, *args: Any, **kwargs: Any) -> Any:
        attr = getattr(self._inner, name)
        return self._plan.intercept(name, attr, *args, **kwargs)

    _method.__name__ = name
    return _method


def _bind_forge_protocol_methods(cls: type[FaultInjectingForge]) -> None:
    for proto in _FORGE_PROTOCOLS:
        for attr_name, attr_val in proto.__dict__.items():
            if (
                not attr_name.startswith("_")
                and callable(attr_val)
                and attr_name not in cls.__dict__
            ):
                setattr(cls, attr_name, _make_forge_method(attr_name))


_bind_forge_protocol_methods(FaultInjectingForge)


class FaultInjectingGitRunner:
    """In-memory `git_cli.run_git` replacement with declarative FaultPlan hooks."""

    def __init__(
        self,
        plan: FaultPlan,
        delegate: Callable[..., GitResult] | None = None,
    ) -> None:
        self._plan = plan
        self._delegate = delegate
        self.calls: list[tuple[list[str], str | Path | None]] = []

    def _invoke(
        self,
        args: list[str],
        *,
        cwd: str | Path | None,
        check: bool = True,
        env: dict[str, str] | None = None,
        isolate_git_env: bool = True,
        input_text: str | None = None,
    ) -> GitResult:
        self.calls.append((list(args), cwd))
        if self._delegate is not None:
            return self._delegate(
                args,
                cwd=cwd,
                check=check,
                env=env,
                isolate_git_env=isolate_git_env,
                input_text=input_text,
            )
        return GitResult(returncode=0, stdout="", stderr="")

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
        subcmd = args[0] if args else ""
        target = f"git:{subcmd}"
        return self._plan.intercept(
            target,
            self._invoke,
            args,
            cwd=cwd,
            check=check,
            env=env,
            isolate_git_env=isolate_git_env,
            input_text=input_text,
        )

    def install(
        self,
        monkeypatch: pytest.MonkeyPatch,
        modules: Sequence[Any] = (),
    ) -> FaultInjectingGitRunner:
        current = git_cli.run_git
        monkeypatch.setattr(git_cli, "run_git", self)
        targets: list[Any] = [
            mod
            for name, mod in list(sys.modules.items())
            if mod is not None
            and mod is not git_cli
            and (name == "orchestune" or name.startswith("orchestune."))
        ]
        targets.extend(modules)
        for mod in targets:
            for attr_name, attr_val in list(vars(mod).items()):
                if _is_run_git_alias(attr_val, current):
                    monkeypatch.setattr(mod, attr_name, self)
        return self


@dataclass
class TwoCycleHarness:
    workspace: Path
    forge: FaultInjectingForge
    plan: FaultPlan
    git_runner: FaultInjectingGitRunner | None = None
    now: float = 1_700_000_000.0

    def _current_time(self) -> float:
        return self.now

    def advance_clock(self, seconds: float) -> float:
        self.now += seconds
        return self.now

    def install_virtual_clock(
        self,
        monkeypatch: pytest.MonkeyPatch,
        sleep_modules: Sequence[Any] = (),
    ) -> None:
        monkeypatch.setattr(time, "sleep", _noop_sleep)
        monkeypatch.setattr(time, "time", self._current_time)
        for mod in sleep_modules:
            if hasattr(mod, "sleep"):
                monkeypatch.setattr(mod, "sleep", _noop_sleep)
            if callable(getattr(mod, "time", None)):
                monkeypatch.setattr(mod, "time", self._current_time)

    def wipe_volatile_state(
        self,
        *,
        state_files: Sequence[str] = (
            "run_state.json",
            "events.jsonl",
            "cycle_cache.json",
        ),
        remove_worktrees: bool = False,
    ) -> None:
        for rel in state_files:
            target = self.workspace / rel
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            elif target.exists() or target.is_symlink():
                target.unlink()
        if remove_worktrees:
            worktrees_dir = self.workspace / "worktrees"
            if worktrees_dir.exists():
                shutil.rmtree(worktrees_dir)

    def run_faulty_cycle(
        self,
        fn: Callable[[], T],
        *,
        expected_error: type[BaseException] = SimulatedCrash,
    ) -> BaseException:
        before_events = len(self.plan.events)
        try:
            fn()
        except expected_error as exc:
            if len(self.plan.events) <= before_events:
                raise AssertionError(
                    "Expected FaultPlan to record at least one event during faulty cycle"
                ) from exc
            return exc
        raise AssertionError(
            f"Expected {expected_error.__name__} to be raised during faulty cycle"
        )

    def run_recovery_cycle(
        self,
        fn: Callable[[], T],
        *,
        disable_faults: bool = True,
    ) -> T:
        if disable_faults:
            self.plan.disable()
        return fn()
