"""L2 per-cycle in-memory cache with epoch tracking and auto-invalidation (#2269).

This module performs zero external I/O and has zero dependencies on Forge or git.
Invalidation only discards/updates in-memory entries; callers lazy-load on next read.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from orchestune.models import PrRecord
from orchestune.outcome_record import OutcomeLookupResult, OutcomeLookupState

RecordKind = Literal["completion", "launch", "transition"]


@dataclass(slots=True)
class CycleCache:
    """Single-cycle in-memory cache owned by `_CycleState` / `CycleContext`."""

    _issue_epochs: dict[int, int] = field(default_factory=dict)
    _issue_comments: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    _outcome_lookups: dict[
        tuple[int, float | None], tuple[OutcomeLookupResult, int]
    ] = field(default_factory=dict)
    _all_prs: tuple[PrRecord, ...] | None = None
    _repair_tasks: dict[int, Any] | None = None
    _repair_tasks_by_issue: dict[int, Any] = field(default_factory=dict)
    _distributed_conflicts: Any = None
    _branch_resolutions: dict[int | str, Any] = field(default_factory=dict)
    _branch_presence: dict[str, bool] = field(default_factory=dict)
    _sub_issue_labels: Any = None

    _origin_by_root: dict[Path, bool] = field(default_factory=dict)

    def get_origin(self, root: Path) -> bool | None:
        return self._origin_by_root.get(root)

    def set_origin(self, root: Path, available: bool) -> None:
        self._origin_by_root[root] = available

    def issue_epoch(self, issue_number: int) -> int:
        return self._issue_epochs.get(issue_number, 0)

    def _bump_issue_epoch(self, issue_number: int) -> int:
        new_epoch = self.issue_epoch(issue_number) + 1
        self._issue_epochs[issue_number] = new_epoch
        return new_epoch

    def get_issue_comments(self, issue_number: int) -> list[dict[str, Any]] | None:
        return self._issue_comments.get(issue_number)

    def set_issue_comments(
        self, issue_number: int, comments: list[dict[str, Any]]
    ) -> None:
        self._issue_comments[issue_number] = comments

    def get_outcome_lookup(
        self, issue_number: int, since: float | None = None
    ) -> OutcomeLookupResult | None:
        entry = self._outcome_lookups.get((issue_number, since))
        if entry is None:
            return None
        result, stored_epoch = entry
        if (
            result.state is OutcomeLookupState.ABSENT
            and stored_epoch != self.issue_epoch(issue_number)
        ):
            self._outcome_lookups.pop((issue_number, since), None)
            return None
        return result

    def set_outcome_lookup(
        self,
        issue_number: int,
        since: float | None,
        result: OutcomeLookupResult,
    ) -> None:
        if result.state is OutcomeLookupState.UNKNOWN:
            return
        self._outcome_lookups[(issue_number, since)] = (
            result,
            self.issue_epoch(issue_number),
        )

    def _drop_outcome_lookups(self, issue_number: int, *, absent_only: bool) -> None:
        stale = [
            key
            for key, (res, _epoch) in self._outcome_lookups.items()
            if key[0] == issue_number
            and (not absent_only or res.state is OutcomeLookupState.ABSENT)
        ]
        for key in stale:
            self._outcome_lookups.pop(key, None)

    def invalidate_issue(self, issue_number: int) -> None:
        self._bump_issue_epoch(issue_number)
        self._issue_comments.pop(issue_number, None)
        self._drop_outcome_lookups(issue_number, absent_only=True)

    def get_all_prs(self) -> tuple[PrRecord, ...] | None:
        return self._all_prs

    def set_all_prs(self, prs: Sequence[PrRecord]) -> None:
        self._all_prs = tuple(prs)

    def get_repair_task(self, issue_number: int) -> Any | None:
        if issue_number in self._repair_tasks_by_issue:
            return self._repair_tasks_by_issue[issue_number]
        if self._repair_tasks is not None:
            return self._repair_tasks.get(issue_number)
        return None

    def set_repair_task(self, issue_number: int, task: Any) -> None:
        self._repair_tasks_by_issue[issue_number] = task
        if self._repair_tasks is not None:
            self._repair_tasks[issue_number] = task

    def get_all_repair_tasks(self) -> dict[int, Any] | None:
        return self._repair_tasks

    def set_all_repair_tasks(self, tasks: Mapping[int, Any]) -> None:
        copied = dict(tasks)
        self._repair_tasks = copied
        self._repair_tasks_by_issue = dict(copied)

    def clear_repair_tasks(self) -> None:
        self._repair_tasks = None
        self._repair_tasks_by_issue.clear()

    def _invalidate_repair_task(self, issue_number: int) -> None:
        self._repair_tasks_by_issue.pop(issue_number, None)
        self._repair_tasks = None

    def get_distributed_conflicts(self) -> Any:
        return self._distributed_conflicts

    def set_distributed_conflicts(self, value: Any) -> None:
        self._distributed_conflicts = value

    def get_branch_resolution(self, key: int | str) -> Any:
        return self._branch_resolutions.get(key)

    def set_branch_resolution(self, key: int | str, value: Any) -> None:
        self._branch_resolutions[key] = value

    def get_branch_presence(self, branch: str) -> bool | None:
        return self._branch_presence.get(branch)

    def set_branch_presence(self, branch: str, exists: bool) -> None:
        self._branch_presence[branch] = exists

    def set_branch_presences(self, values: Mapping[str, bool | None]) -> None:
        for branch, exists in values.items():
            if isinstance(exists, bool):
                self._branch_presence[branch] = exists

    def invalidate_branch_presence(self, branch: str | None = None) -> None:
        if branch is None:
            self._branch_presence.clear()
            return
        self._branch_presence.pop(branch, None)

    def get_sub_issue_labels(self) -> Any:
        return self._sub_issue_labels

    def set_sub_issue_labels(self, value: Any) -> None:
        self._sub_issue_labels = value

    def on_record_applied(
        self,
        kind: RecordKind,
        issue_number: int,
        *,
        terminal: bool = False,
    ) -> None:
        if kind == "completion":
            self._bump_issue_epoch(issue_number)
            self._issue_comments.pop(issue_number, None)
            self._drop_outcome_lookups(issue_number, absent_only=False)
            self._invalidate_repair_task(issue_number)
            self._all_prs = None
            self._distributed_conflicts = None
            self._branch_presence.clear()
            self._sub_issue_labels = None
            return
        if kind == "launch":
            self._invalidate_repair_task(issue_number)
            self._distributed_conflicts = None
            self._branch_resolutions.pop(issue_number, None)
            self._branch_presence.clear()
            self._sub_issue_labels = None
            return
        if kind == "transition":
            self._invalidate_repair_task(issue_number)
            self._sub_issue_labels = None
            if terminal:
                self._distributed_conflicts = None
            return
        raise ValueError(f"Unknown record kind: {kind!r}")

    def notify_execution_exited(self, issue_number: int) -> None:
        self.invalidate_issue(issue_number)

    def notify_forge_write(
        self,
        *,
        issue_number: int | None = None,
        pr_changed: bool = False,
        branch: str | None = None,
    ) -> None:
        if issue_number is not None:
            self._bump_issue_epoch(issue_number)
            self._invalidate_repair_task(issue_number)
            self._issue_comments.pop(issue_number, None)
        if pr_changed:
            self._all_prs = None
        if branch is not None:
            self._branch_resolutions.pop(branch, None)
            self._branch_presence.pop(branch, None)


__all__ = ["CycleCache", "RecordKind"]
