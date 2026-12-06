from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Protocol, TypeVar

from orchestune.claim.contracts import ClaimStage, OwnerKind, ReservationKind
from orchestune.dag.models import is_ignored_footprint
from orchestune.dependencies.resolution import (
    EMPTY_DEPENDENCIES,
    TaskDependencies,
)
from orchestune.dispatch.cycle.events import DeviationEvent, RecomputedDeviation
from orchestune.ledger.run_state import ActiveWorktree, RunState
from orchestune.task_metadata import TaskMetadata

TTask = TypeVar("TTask", bound=TaskMetadata)


class ForcedSerialDependencyView(Protocol):
    def task(self, issue_number: int) -> TaskMetadata | None: ...

    def dependencies_of(self, issue_number: int) -> TaskDependencies | None: ...


def _effective_footprint(
    paths: Iterable[str],
    ignore_patterns: tuple[re.Pattern[str], ...],
) -> set[str]:
    return {path for path in paths if not is_ignored_footprint(path, ignore_patterns)}


def _is_strong_serializing_active(active: ActiveWorktree) -> bool:
    return (
        active.launch.forced_serial
        or active.claim.reservation_kind == ReservationKind.REPOSITORY
        or active.claim.claim_stage == ClaimStage.RESERVED
        or active.claim.claim_stage == ClaimStage.RESERVED.value
    )


def _resolve_ignore_patterns(
    view: ForcedSerialDependencyView,
    ignore_patterns: Iterable[re.Pattern[str]] | None,
) -> tuple[re.Pattern[str], ...]:
    if ignore_patterns is not None:
        return tuple(ignore_patterns)
    config = getattr(view, "config", None)
    return tuple(getattr(config, "dag_ignore_patterns", ()))


def _candidate_conflicts_with_forced_serial_active(
    candidate: TaskMetadata,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    view: ForcedSerialDependencyView,
    *,
    ignore_patterns: Iterable[re.Pattern[str]] | None = None,
) -> bool:
    """#799: タスク間依存判定はsubtask_idの文字列一致ではなく、親Issueで
    スコープ済みに解決されたIssue番号（`view.dependencies_of`）で行う。
    `active_task`が特定できない場合は、従来通り依存関係による判定は行わず
    footprintの重なりのみで判定する。
    """
    if active.core.issue_number == candidate.issue_number:
        return True
    if active.claim.reservation_kind == ReservationKind.REPOSITORY:
        return True

    active_footprint = set(active.core.declared_footprint)
    if active_task is not None and active_task.footprint:
        active_footprint.update(active_task.footprint)

    if not _is_strong_serializing_active(active):
        patterns = _resolve_ignore_patterns(view, ignore_patterns)
        return bool(
            _effective_footprint(candidate.footprint, patterns)
            & _effective_footprint(active_footprint, patterns)
        )

    if set(candidate.footprint) & active_footprint:
        return True
    if active_task is None:
        return False

    active_deps = view.dependencies_of(active_task.issue_number) or EMPTY_DEPENDENCIES
    if candidate.issue_number in active_deps.resolved:
        return True

    candidate_deps = view.dependencies_of(candidate.issue_number) or EMPTY_DEPENDENCIES
    return active_task.issue_number in candidate_deps.resolved


def _is_serializing_active(active: ActiveWorktree) -> bool:
    """他候補の起動を止める対象として扱うactiveかどうか。"""
    return (
        _is_strong_serializing_active(active)
        or active.claim.owner_kind != OwnerKind.INTERACTIVE.value
    )


def _filter_candidates_for_forced_serial(
    candidate_tasks: list[TTask],
    run_state: RunState,
    view: ForcedSerialDependencyView,
    *,
    ignore_patterns: Iterable[re.Pattern[str]] | None = None,
) -> list[TTask]:
    serializing_actives = [
        (active, view.task(active.core.issue_number))
        for active in run_state.active_worktrees.values()
        if _is_serializing_active(active)
    ]
    if not serializing_actives:
        return candidate_tasks

    resolved_patterns = _resolve_ignore_patterns(view, ignore_patterns)
    return [
        candidate
        for candidate in candidate_tasks
        if not any(
            _candidate_conflicts_with_forced_serial_active(
                candidate,
                active,
                active_task,
                view,
                ignore_patterns=resolved_patterns,
            )
            for active, active_task in serializing_actives
        )
    ]


def _filter_deviation_blocked_candidates(
    candidate_tasks: list[TTask],
    deviation_events: list[DeviationEvent],
    issue_number_by_subtask_id: dict[str, int],
) -> list[TTask]:
    """同一サイクルのfootprint逸脱でブロックされた候補を除外する。"""
    newly_blocked_recompute_issues = set()
    for event in deviation_events:
        if isinstance(event, RecomputedDeviation):
            for conflict in event.conflicts:
                issue_number = issue_number_by_subtask_id.get(
                    conflict.blocked_subtask_id
                )
                if issue_number is not None:
                    newly_blocked_recompute_issues.add(issue_number)

    if not newly_blocked_recompute_issues:
        return candidate_tasks

    return [
        task
        for task in candidate_tasks
        if task.issue_number not in newly_blocked_recompute_issues
    ]
