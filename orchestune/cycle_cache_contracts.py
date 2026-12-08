"""L0 contracts for per-cycle entity caches and invalidation ports (#2269)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Any, Protocol

from orchestune.models import PrRecord
from orchestune.outcome_record import OutcomeLookupResult


class CacheDomain(StrEnum):
    """Logical cache domains managed within a single dispatch/integration cycle."""

    ISSUE_COMMENTS = "issue_comments"
    OUTCOME_LOOKUP = "outcome_lookup"
    ALL_PRS = "all_prs"
    REPAIR_TASK = "repair_task"
    DISTRIBUTED_CONFLICTS = "distributed_conflicts"
    BRANCH_RESOLUTION = "branch_resolution"
    BRANCH_PRESENCE = "branch_presence"
    SUB_ISSUE_LABELS = "sub_issue_labels"


class OutcomeCachePort(Protocol):
    """Minimal L0 port for reading/writing/invalidating Issue outcome caches."""

    def get_issue_comments(self, issue_number: int) -> list[dict[str, Any]] | None: ...

    def set_issue_comments(
        self, issue_number: int, comments: list[dict[str, Any]]
    ) -> None: ...

    def get_outcome_lookup(
        self, issue_number: int, since: float | None = None
    ) -> OutcomeLookupResult | None: ...

    def set_outcome_lookup(
        self,
        issue_number: int,
        since: float | None,
        result: OutcomeLookupResult,
    ) -> None: ...

    def invalidate_issue(self, issue_number: int) -> None: ...


class CycleCachePort(OutcomeCachePort, Protocol):
    """Full L0 port for cycle-scoped caches and invalidation notifications."""

    def get_all_prs(self) -> tuple[PrRecord, ...] | None: ...

    def set_all_prs(self, prs: Sequence[PrRecord]) -> None: ...

    def get_repair_task(self, issue_number: int) -> Any | None: ...

    def set_repair_task(self, issue_number: int, task: Any) -> None: ...

    def get_all_repair_tasks(self) -> dict[int, Any] | None: ...

    def set_all_repair_tasks(self, tasks: Mapping[int, Any]) -> None: ...

    def clear_repair_tasks(self) -> None: ...

    def get_branch_presence(self, branch: str) -> bool | None: ...

    def set_branch_presence(self, branch: str, exists: bool) -> None: ...

    def set_branch_presences(self, values: Mapping[str, bool | None]) -> None: ...

    def invalidate_branch_presence(self, branch: str | None = None) -> None: ...

    def issue_epoch(self, issue_number: int) -> int: ...

    def notify_execution_exited(self, issue_number: int) -> None: ...

    def notify_forge_write(
        self,
        *,
        issue_number: int | None = None,
        pr_changed: bool = False,
        branch: str | None = None,
    ) -> None: ...


__all__ = [
    "CacheDomain",
    "CycleCachePort",
    "OutcomeCachePort",
]
