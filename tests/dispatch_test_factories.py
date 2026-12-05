"""Shared test factories for dispatch test suites."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.scoring import Task
from orchestune.models import IssueRecord
from tests.conftest import make_issue
from tests.dispatch_test_support import (
    DEFAULT_CREATED_AT,
    flat_active_worktree,
    make_test_active_worktree,
    make_test_dispatcher_config,
    make_test_task,
)
from tests.fake_forge_support import FakeForge

__all__ = [
    "FakeForge",
    "flat_active_worktree",
    "make_active_worktree",
    "make_dispatcher_config",
    "make_issue_record",
    "make_sub_issue",
    "make_task_record",
]

make_active_worktree = make_test_active_worktree


def make_dispatcher_config(
    tmp_path: Path | None = None,
    *,
    parent_issue_number: int = 100,
    **overrides: Any,
) -> DispatcherConfig:
    """Build a ``DispatcherConfig`` rooted under ``tmp_path``."""
    if parent_issue_number == 100:
        return make_test_dispatcher_config(state_root=tmp_path, **overrides)
    base = make_test_dispatcher_config(state_root=tmp_path)
    values: dict[str, Any] = {
        "events_log_path": base.events_log_path,
        "run_state_path": base.run_state_path,
        "worktree_root": base.worktree_root,
    }
    if getattr(DispatcherConfig.__init__, "__name__", "") != "init_with_fake_forge":
        values["forge"] = base.forge
    values.update(overrides)
    return DispatcherConfig(parent_issue_number=parent_issue_number, **values)


def make_issue_record(
    number: int = 1,
    *,
    title: str = "t",
    body: str | None = None,
    labels: tuple[str, ...] = ("status:queued",),
    footprint: tuple[str, ...] = ("src/foo.py",),
    symbols: tuple[str, ...] = ("foo.Foo",),
    subtask_id: str = "task-a",
    depends_on: tuple[str, ...] = (),
    **overrides: Any,
) -> IssueRecord:
    """Build an ``IssueRecord`` with optional Footprint YAML body."""
    created_at = overrides.pop("created_at", DEFAULT_CREATED_AT)
    state = overrides.pop("state", "OPEN")
    parent = overrides.pop("parent", None)
    if body is None:
        return make_issue(
            number,
            title=title,
            labels=labels,
            footprint=footprint,
            symbols=symbols,
            subtask_id=subtask_id,
            depends_on=depends_on,
            created_at=created_at,
            state=state,
            parent=parent,
            **overrides,
        )
    return IssueRecord(
        number=number,
        title=title,
        body=body,
        labels=labels,
        created_at=created_at,
        state=state,
        parent=parent,
        **overrides,
    )


def make_sub_issue(
    number: int,
    labels: tuple[str, ...] = (),
    state: str = "OPEN",
    parent_number: int = 100,
) -> IssueRecord:
    """Build a child ``IssueRecord`` without a Footprint body."""
    return IssueRecord(
        number=number,
        title=f"issue-{number}",
        body="",
        labels=labels,
        created_at=DEFAULT_CREATED_AT,
        state=state,
        parent={"number": parent_number},
    )


def make_task_record(
    issue_number: int = 1,
    *,
    priority: str = "medium",
    risk: bool = False,
    progress_partial: bool = False,
    created_at: str = "2023-01-01T00:00:00+00:00",
    footprint: tuple[str, ...] = ("src/foo.py",),
    depends_on: tuple[str, ...] = (),
    status_labels: tuple[str, ...] = ("status:queued",),
    **overrides: Any,
) -> Task:
    """Build a queued ``Task`` suitable for scoring/selection tests."""
    return make_test_task(
        issue_number=issue_number,
        subtask_id=overrides.pop("subtask_id", f"task-{issue_number}"),
        footprint=footprint,
        risk=risk,
        priority=priority,
        progress_partial=progress_partial,
        status_labels=status_labels,
        created_at=created_at,
        depends_on=depends_on,
        **overrides,
    )
