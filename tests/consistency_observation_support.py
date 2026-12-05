"""Shared test doubles and builders for consistency observation tests."""

from __future__ import annotations

from datetime import UTC, datetime

from orchestune.consistency import (
    ConsistencyScope,
    Observation,
    ObservedRepositoryState,
    ScopedObservations,
)
from orchestune.consistency.observation import (
    ExecutionRecord,
    ForgeSnapshot,
    ObservationCollector,
)
from orchestune.models import IssueRecord, PrRecord

REPOSITORY_ID = "Saltmu/orchestune"
NOW = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)
FETCHED_AT = datetime(2026, 8, 28, 11, 59, tzinfo=UTC)


def _clock() -> datetime:
    return NOW


# --------------------------------------------------------------------------
# Test doubles
# --------------------------------------------------------------------------


class RecordingProbe:
    """Base double that records every read call the collector makes."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []


class FakeForgeProbe(RecordingProbe):
    def __init__(self, snapshot: ForgeSnapshot | Exception) -> None:
        super().__init__()
        self._snapshot = snapshot

    def fetch_snapshot(self) -> ForgeSnapshot:
        self.calls.append(("fetch_snapshot", None))
        if isinstance(self._snapshot, Exception):
            raise self._snapshot
        return self._snapshot

    # Mutating operations a real Forge would offer.  The collector must never
    # reach for them; calling one fails the test that owns this double.
    def add_label(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("collector applied a repair: add_label")

    def create_pull_request(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("collector applied a repair: create_pull_request")

    def post_comment(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("collector applied a repair: post_comment")


class FakeGitProbe(RecordingProbe):
    def __init__(self, existing: set[str] | Exception) -> None:
        super().__init__()
        self._existing = existing

    def branch_exists(self, branch: str) -> bool:
        self.calls.append(("branch_exists", branch))
        if isinstance(self._existing, Exception):
            raise self._existing
        return branch in self._existing

    def delete_branch(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("collector applied a repair: delete_branch")


class FakeWorktreeProbe(RecordingProbe):
    def __init__(self, existing: set[str] | Exception) -> None:
        super().__init__()
        self._existing = existing

    def worktree_exists(self, path: str) -> bool:
        self.calls.append(("worktree_exists", path))
        if isinstance(self._existing, Exception):
            raise self._existing
        return path in self._existing

    def remove_worktree(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("collector applied a repair: remove_worktree")


class FakeProcessProbe(RecordingProbe):
    def __init__(self, alive: set[int] | Exception) -> None:
        super().__init__()
        self._alive = alive

    def is_alive(self, pid: int) -> bool:
        self.calls.append(("is_alive", pid))
        if isinstance(self._alive, Exception):
            raise self._alive
        return pid in self._alive

    def terminate(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("collector applied a repair: terminate")


class FakeExternalProbe(RecordingProbe):
    def __init__(self, statuses: dict[str, str] | Exception) -> None:
        super().__init__()
        self._statuses = statuses

    def status(self, external_id: str) -> str:
        self.calls.append(("status", external_id))
        if isinstance(self._statuses, Exception):
            raise self._statuses
        return self._statuses[external_id]

    def cancel(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("collector applied a repair: cancel")


# --------------------------------------------------------------------------
# Fixtures / helpers
# --------------------------------------------------------------------------


def _issue(
    number: int,
    *,
    labels: tuple[str, ...] = ("status:in-progress",),
    state: str = "OPEN",
    parent: dict | None = None,
) -> IssueRecord:
    return IssueRecord(
        number=number,
        title=f"task {number}",
        body="",
        labels=labels,
        created_at="2026-08-28T00:00:00Z",
        state=state,
        parent=parent,
    )


def _pr(
    number: int,
    head_ref: str,
    *,
    state: str = "OPEN",
    base_ref: str = "parent/issue-700",
) -> PrRecord:
    return PrRecord(
        number=number,
        head_ref=head_ref,
        changed_files=(),
        state=state,
        base_ref=base_ref,
    )


def _execution(
    issue_number: int,
    *,
    branch: str | None = None,
    worktree_path: str | None = "worktrees/703",
    pid: int | None = 4_204_242,
    external_id: str | None = None,
) -> ExecutionRecord:
    return ExecutionRecord(
        issue_number=issue_number,
        branch=branch if branch is not None else f"claude/issue-{issue_number}",
        worktree_path=worktree_path,
        pid=pid,
        external_id=external_id,
    )


def _scoped(
    state: ObservedRepositoryState,
    scope: ConsistencyScope,
    subject_id: str | None = None,
) -> ScopedObservations:
    for scoped in state.observations:
        if scoped.scope is scope and scoped.subject_id == subject_id:
            return scoped
    raise AssertionError(f"no {scope} observations for subject {subject_id!r}")


def _fact(
    state: ObservedRepositoryState,
    scope: ConsistencyScope,
    subject_id: str | None,
    name: str,
) -> Observation:
    for observation in _scoped(state, scope, subject_id).facts:
        if observation.name == name:
            return observation
    raise AssertionError(f"no {name!r} fact for subject {subject_id!r}")


def _task_fact(
    state: ObservedRepositoryState, issue_number: int, name: str
) -> Observation:
    return _fact(state, ConsistencyScope.TASK, str(issue_number), name)


def _collector(**kwargs) -> ObservationCollector:
    kwargs.setdefault("repository_id", REPOSITORY_ID)
    kwargs.setdefault("clock", _clock)
    return ObservationCollector(**kwargs)


def _full_inputs() -> tuple[ForgeSnapshot, tuple[ExecutionRecord, ...]]:
    snapshot = ForgeSnapshot(
        issues=(
            _issue(704, parent={"number": 700, "state": "OPEN"}),
            _issue(703, parent={"number": 700, "state": "OPEN"}),
        ),
        pull_requests=(_pr(720, "claude/issue-703"),),
        fetched_at=FETCHED_AT,
    )
    executions = (
        _execution(704, pid=None, external_id="codex-cloud:abc"),
        _execution(703),
    )
    return snapshot, executions
