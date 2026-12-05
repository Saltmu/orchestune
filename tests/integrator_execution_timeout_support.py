"""Shared scripted runners, helpers, and fixtures for integrator execution timeout tests."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from orchestune.infra.managed_process import (
    ManagedProcessResult,
    ManagedProcessRunner,
    ManagedProcessSpec,
    ProcessOutcome,
)
from orchestune.integrator import Integrator, IntegratorConfig
from orchestune.integrator.timeout_retry import parse_event
from tests.conftest import IntegratorEnv, make_done_issue

PRE_MERGE_SHA = "c" * 40
BLOCKED = "status:blocked-human-review"


def _result(
    spec: ManagedProcessSpec, outcome: ProcessOutcome, **fields: Any
) -> ManagedProcessResult:
    defaults: dict[str, Any] = {
        "returncode": {ProcessOutcome.SUCCESS: 0, ProcessOutcome.NONZERO_EXIT: 1}.get(
            outcome
        ),
        "stop_confirmed": {
            ProcessOutcome.START_FAILED: None,
            ProcessOutcome.STOP_UNCONFIRMED: False,
        }.get(outcome, True),
        "stdout_tail": "",
        "stderr_tail": "",
        "detail": "",
    }
    defaults.update(fields)
    return ManagedProcessResult(
        outcome=outcome,
        stage=spec.stage,
        elapsed_seconds=spec.timeout_seconds,
        timeout_seconds=spec.timeout_seconds,
        **defaults,
    )


Step = ProcessOutcome | Callable[[ManagedProcessSpec], ManagedProcessResult]


class ScriptedRunner:
    """Answer each managed command from a script; later calls succeed."""

    def __init__(self, *script: Step) -> None:
        self.script = list(script)
        self.calls: list[ManagedProcessSpec] = []

    def run(self, spec: ManagedProcessSpec) -> ManagedProcessResult:
        self.calls.append(spec)
        step = self.script.pop(0) if self.script else ProcessOutcome.SUCCESS
        if callable(step):
            return step(spec)
        return _result(spec, step)


def _git(env: IntegratorEnv, **overrides: Any) -> None:
    """HEAD is a fixed SHA; ``overrides`` maps a git verb to a handler."""

    def handler(args: list[str]) -> Any:
        for verb, override in overrides.items():
            if verb in args:
                return override(args)
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(args, 0, stdout=f"{PRE_MERGE_SHA}\n")
        return None

    env.stub_git(handler)


def _integrator(
    tmp_path: Path, runner: ScriptedRunner | ManagedProcessRunner, **config: Any
) -> Integrator:
    return Integrator(
        IntegratorConfig(
            parent_issue_number=100,
            apply=True,
            repository_root=tmp_path,
            integration_run_id="run-1",
            process_runner=runner,
            **config,
        )
    )


def _events(forge: MagicMock) -> list[Any]:
    return [
        parse_event(comment["body"])
        for comment in forge.event_comments
        if comment["issue_number"] == 100
    ]


def _kinds(forge: MagicMock) -> list[tuple[str, str | None]]:
    return [(e.event, e.outcome) for e in _events(forge)]


def _pushed(env: IntegratorEnv) -> bool:
    return bool(env.calls_with("push"))


def _worktree_removed(env: IntegratorEnv) -> bool:
    return bool(env.calls_with("worktree", "remove"))


def make_one_task(integrator_env: IntegratorEnv) -> IntegratorEnv:
    integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
    _git(integrator_env)
    return integrator_env


def make_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """A movable cycle clock (monotonic) and wall clock (retry timestamps)."""
    state = [1000.0, 1_700_000_000.0]
    monkeypatch.setattr("orchestune.integrator.execution._monotonic", lambda: state[0])
    monkeypatch.setattr(
        "orchestune.integrator.timeout_retry._wall_clock", lambda: state[1]
    )
    return state
