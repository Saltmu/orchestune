"""1 dispatch cycleの状態queryと実行portの型契約。

`CycleQueries`は`CycleContext`が公開する意味付きの状態窓口、`CycleActions`は
各phaseが呼ぶ実行portである。本モジュールは署名と値型だけを定義し、実装adapterを
持たない。L2 contractはL3 implementationをimportせず、既存の結果型を再利用する。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Protocol

from orchestune.consistency.models import RepairCommand, RepairResult
from orchestune.consistency.supervisor import ConsistencyCycleReport
from orchestune.cycle_cache_contracts import CycleCachePort
from orchestune.dag.models import SubTask
from orchestune.dependencies.assessment import DependencyAssessment
from orchestune.dependencies.resolution import TaskDependencies
from orchestune.dispatch.cycle.context_state import LaunchFact, RecordResult
from orchestune.dispatch.cycle.events import (
    CompletionEvent,
    DeviationEvent,
    PromotionEvent,
)
from orchestune.dispatch.locks import ExternalLockScanResult
from orchestune.dispatch.scoring import SchedulingResult
from orchestune.ledger.run_state import ActiveWorktree
from orchestune.models import IssueRecord, PrRecord
from orchestune.task_branch_resolution import TaskBranchResolution
from orchestune.task_metadata import CycleTask, TaskMetadata


@dataclass(frozen=True, slots=True)
class ActivePhaseResult:
    """active worktreeフェーズが返すレポート用イベントと直列化フラグ。

    typed immutable event values contain no aliases to Task/RunState state.
    """

    completion_events: tuple[CompletionEvent, ...]
    deviation_events: tuple[DeviationEvent, ...]
    any_forced_serial: bool


@dataclass(frozen=True, slots=True)
class StackBase:
    """起動時にstack可能と判定された依存先のbase。"""

    issue_number: int
    branch: str


@dataclass(frozen=True, slots=True)
class GcPhaseResult:
    """Events and typed repair audit data produced at the GC boundary."""

    completion_events: tuple[CompletionEvent, ...]
    consistency: ConsistencyCycleReport


class LaunchTasksResult(tuple[TaskMetadata, ...]):
    """起動済みタスクtupleに、起動失敗・保留理由マップを添えた後方互換結果型。"""

    failure_reasons: Mapping[int, str]

    def __new__(
        cls,
        launched: Iterable[TaskMetadata] = (),
        *,
        failure_reasons: Mapping[int, str] | None = None,
    ) -> LaunchTasksResult:
        obj = tuple.__new__(cls, launched)
        obj.failure_reasons = MappingProxyType(dict(failure_reasons or {}))
        return obj


class CycleQueries(Protocol):
    """1サイクルの意味付き状態を読み書きする単一窓口。

    `task`/`tasks`はrecord反映後の実効値、`issue_records`/`pull_requests`は
    初期Forge観測を返す。全件queryはIssue/PR番号昇順。Taskの返却型は
    raw依存宣言を持たない不変な`CycleTask`として返す。
    """

    def task(self, issue_number: int) -> CycleTask | None: ...

    def dependencies_of(self, issue_number: int) -> TaskDependencies | None: ...

    def assess_dependencies(self, issue_number: int) -> DependencyAssessment | None: ...

    def is_effectively_done(self, issue_number: int) -> bool: ...

    def is_completion_confirmed(self, issue_number: int) -> bool: ...

    def has_changes_requested(self, issue_number: int) -> bool: ...

    def is_ci_passed(self, issue_number: int) -> bool: ...

    def canonical_branch(self, issue_number: int) -> str | None: ...

    def branch_resolution(self, issue_number: int) -> TaskBranchResolution | None: ...

    def launch_fact(self, issue_number: int) -> LaunchFact | None: ...

    def queued_tasks(self) -> tuple[CycleTask, ...]: ...

    def blocked_tasks(self) -> tuple[CycleTask, ...]: ...

    def tasks(self) -> tuple[CycleTask, ...]: ...

    def issue_records(self) -> tuple[IssueRecord, ...]: ...

    def pull_requests(self) -> tuple[PrRecord, ...]: ...

    def is_prior_merge_held(self, issue_number: int) -> bool: ...

    def is_prior_merge_repair_attempted(self, issue_number: int) -> bool: ...

    def dag_inputs(self, issue_numbers: tuple[int, ...]) -> tuple[SubTask, ...]: ...

    def record_completion(self, issue_number: int) -> RecordResult: ...

    def record_launch(self, active: ActiveWorktree) -> RecordResult: ...

    def record_transition(
        self,
        issue_number: int,
        *,
        expected_labels: tuple[str, ...],
        verified_labels: tuple[str, ...],
        execution_active: bool,
    ) -> RecordResult: ...

    @property
    def cache(self) -> CycleCachePort: ...

    def notify_execution_exited(self, issue_number: int) -> None: ...

    def notify_forge_write(
        self,
        *,
        issue_number: int | None = None,
        pr_changed: bool = False,
        branch: str | None = None,
    ) -> None: ...


class CycleActions(Protocol):
    """フェーズが呼ぶ実行port。実装だけが同一のRunStateを低レベルactへ渡す。"""

    def process_active_worktrees(self) -> ActivePhaseResult: ...

    def run_gc(self, events: tuple[CompletionEvent, ...]) -> GcPhaseResult: ...

    def reconcile_recovery(self) -> tuple[PromotionEvent, ...]: ...

    def scan_external_locks(self) -> ExternalLockScanResult: ...

    def select_tasks(
        self, candidates: tuple[TaskMetadata, ...]
    ) -> SchedulingResult: ...

    def launch_tasks(
        self,
        selected: tuple[TaskMetadata, ...],
        bases: tuple[StackBase, ...],
        candidates: tuple[TaskMetadata, ...],
    ) -> tuple[TaskMetadata, ...]: ...

    def execute_repair(self, command: RepairCommand) -> RepairResult: ...


__all__ = [
    "ActivePhaseResult",
    "CycleActions",
    "CycleQueries",
    "GcPhaseResult",
    "LaunchTasksResult",
    "StackBase",
]
