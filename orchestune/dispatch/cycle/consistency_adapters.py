"""ディスパッチサイクル用の整合性アダプタ・境界修復ヘルパー群（#2293）。"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from orchestune.consistency.desired import (
    DesiredTaskInput,
    DispatchPolicy,
    derive_desired_repository_state,
)
from orchestune.consistency.engine import ConsistencyEngine
from orchestune.consistency.intents import IntentJournal
from orchestune.consistency.invariants.execution import execution_invariants
from orchestune.consistency.invariants.status import (
    PRIMARY_STATUS_MISSING,
    PROMOTION_HOLD_LABELS,
    STATUS_OBSERVATION_UNKNOWN,
    primary_status_labels,
    status_invariants,
)
from orchestune.consistency.models import (
    ConsistencyReport,
    DesiredRepositoryState,
    ObservedRepositoryState,
    Repairability,
    RepairCommand,
    RepairResult,
    RepairStatus,
)
from orchestune.consistency.observation import (
    EXECUTION_KIND_CLOUD,
    EXECUTION_KIND_LOCAL,
    ExecutionRecord,
    ForgeSnapshot,
    ObservationCollector,
)
from orchestune.consistency.repairs.execution import (
    COMMAND_BOOKKEEPING,
    COMMAND_REQUEUE,
    plan_execution_repairs,
)
from orchestune.consistency.repairs.status import (
    COMMAND_ADD_LABEL,
    plan_status_repairs,
)
from orchestune.consistency.supervisor import (
    ConsistencyCycleReport,
    ConsistencyMode,
    ConsistencyRepairOutcome,
    ConsistencyRepairPass,
    ConsistencySupervisor,
    FunctionRepairPlanner,
    RepairDisposition,
    repair_command_finding_codes,
)
from orchestune.dependencies.assessment import DependencyState
from orchestune.dispatch.config.model import (
    DEFAULT_SELF_HEALING_REPAIR_ALLOWLIST,
    DispatcherConfig,
)
from orchestune.dispatch.cycle.context import (
    _build_task_mappings,
    _explicit_branches_present,
    _fetch_issues,
    _open_unlabeled_native_children,
)
from orchestune.dispatch.cycle.events import (
    PromotionEvent,
    StatusInitializationEvent,
)
from orchestune.dispatch.cycle.report import CycleReport
from orchestune.dispatch.cycle.state_changes import _pipeline_state_changes
from orchestune.dispatch.execution_repair import (
    DispatchRepairExecutorAdapter,
    RepairCommandHandler,
)
from orchestune.dispatch.external_execution import probe_runtime_status
from orchestune.dispatch.recovery.service import (
    LAUNCH_ATTEMPT_PENDING,
    LAUNCH_HISTORY_STALE,
    RecoveryBookkeepingAdapter,
    execute_bookkeeping_repair_command,
    execute_recovery_requeue_command,
    plan_recovery_bookkeeping_repairs,
    recovery_bookkeeping_invariants,
)
from orchestune.dispatch.rules import CycleContext
from orchestune.dispatch.status_dependency_policy import (
    completed_dependency_ids,
    desired_dependency_ids,
)
from orchestune.dispatch.status_repair import (
    VerifiedStatusTransition,
    execute_status_repair_command,
    is_reportable_promotion_command,
    status_intent_journal_path,
    task_lifecycle,
)
from orchestune.dispatch.status_repair_dependencies import (
    CompletionEvidenceView,
    DependencyAssessmentView,
)
from orchestune.infra.process_utils import is_process_alive
from orchestune.labels import StatusLabel
from orchestune.ledger.completion_reservations import completion_mutation_blocked
from orchestune.task_metadata import TaskMetadata, require_raw_tasks

if TYPE_CHECKING:
    from collections.abc import Sequence

    from orchestune.consistency.supervisor import ConsistencyScanResult
    from orchestune.dispatch.cycle.context import IssuesByStatus
    from orchestune.ledger.run_state import RunState
    from orchestune.models import PrRecord


@dataclass(frozen=True, slots=True)
class _BranchProbe:
    config: DispatcherConfig

    def branch_exists(self, branch: str) -> bool:
        return self.config.resolved_forge.branch_exists(branch)


def _batch_resolve_branch_presence(
    forge: Any, names: Sequence[str]
) -> dict[str, bool | None]:
    if not names:
        return {}
    batch = _explicit_branches_present(forge)
    if batch is not None:
        try:
            raw = batch(names)
        except Exception:  # noqa: BLE001 - boundary: batch failure marks branches indeterminate (UNKNOWN)
            return dict.fromkeys(names)
        return {
            name: val if isinstance(val, bool) else None
            for name in names
            for val in (raw.get(name),)
        }
    resolved: dict[str, bool | None] = {}
    for name in names:
        try:
            resolved[name] = bool(forge.branch_exists(name))
        except Exception:  # noqa: BLE001 - boundary: probe failure marks branch indeterminate (UNKNOWN)
            resolved[name] = None
    return resolved


@dataclass(frozen=True, slots=True)
class _BatchedBranchProbe:
    resolved: Mapping[str, bool | None]
    fallback_forge: Any

    def branch_exists(self, branch: str) -> bool:
        if branch in self.resolved:
            val = self.resolved[branch]
            if isinstance(val, bool):
                return val
            raise RuntimeError(f"branch presence indeterminate for {branch!r}")
        return bool(self.fallback_forge.branch_exists(branch))


class _WorktreeProbe:
    def worktree_exists(self, path: str) -> bool:
        return Path(path).exists()


class _ProcessProbe:
    def is_alive(self, pid: int) -> bool:
        return is_process_alive(pid)


@dataclass(frozen=True, slots=True)
class _ExternalExecutionProbe:
    config: DispatcherConfig

    def status(self, external_id: str) -> str:
        """外部実行の実行状態（running/stopped/unknown）。成果物の完了判定ではない。"""
        return probe_runtime_status(self.config, external_id)


def _run_override(name: str, default: Any) -> Any:
    run_mod = sys.modules.get("orchestune.dispatch.cycle.run")
    if run_mod is not None and hasattr(run_mod, name):
        return getattr(run_mod, name)
    return default


def _repository_id() -> str:
    return os.environ.get("GITHUB_REPOSITORY") or "orchestune-repository"


class _SharedObservationAdapter:
    """targeted_scan と直後の full_scan 間で単一の observe() 結果を共有する。"""

    def __init__(self, inner: _DispatchConsistencyAdapter) -> None:
        self._inner = inner
        self._snapshot: ObservedRepositoryState | None = None

    def observe(self) -> ObservedRepositoryState:
        if self._snapshot is None:
            self._snapshot = self._inner.observe()
        return self._snapshot

    def derive(self, observed: ObservedRepositoryState) -> DesiredRepositoryState:
        return self._inner.derive(observed)


class _DispatchConsistencyAdapter:
    """Maps one dispatch-cycle view onto the consistency kernel contracts."""

    def __init__(
        self,
        config: DispatcherConfig,
        run_state: RunState,
        issues: IssuesByStatus,
        ctx: CycleContext,
        *,
        fresh: bool,
        include_status_intents: bool = True,
        fetch_issues: Callable[[DispatcherConfig], IssuesByStatus] | None = None,
    ) -> None:
        self._config = config
        self._run_state = run_state
        self._cached_issues = issues
        self._ctx = ctx
        self._fresh = fresh
        self._completion_evidence: DependencyAssessmentView = ctx
        self._include_status_intents = include_status_intents
        self._fetch_issues = fetch_issues or _fetch_issues
        self._observed_tasks_by_issue: dict[int, TaskMetadata] | None = None

    def _current_tasks_by_issue(self) -> dict[int, TaskMetadata]:
        if self._observed_tasks_by_issue is not None:
            return self._observed_tasks_by_issue
        return {task.issue_number: task for task in self._ctx.tasks()}

    def _source_records(self) -> tuple[IssuesByStatus, Sequence[PrRecord]]:
        if not self._fresh:
            return self._cached_issues, self._ctx.pull_requests()
        issues = self._fetch_issues(self._config)
        prs = self._config.resolved_forge.list_open_prs(paginate_files=True)
        return issues, prs

    def _executions(self) -> tuple[ExecutionRecord, ...]:
        return tuple(
            ExecutionRecord(
                issue_number=active.core.issue_number,
                branch=active.core.branch,
                worktree_path=active.core.worktree_path,
                pid=active.launch.pid,
                external_id=active.launch.external_id,
                started_at=active.launch.started_at,
                kind=(
                    EXECUTION_KIND_CLOUD
                    if active.launch.external_id is not None
                    else EXECUTION_KIND_LOCAL
                    if active.launch.pid is not None
                    else None
                ),
                owner_kind=active.claim.owner_kind,
                claim_id=active.claim.claim_id,
                claim_stage=active.claim.claim_stage,
                launch_phase=active.launch.launch_phase,
            )
            for _, active in sorted(self._run_state.active_worktrees.items())
        )

    def _branches_by_issue(self) -> dict[int, str]:
        branches = {
            active.core.issue_number: active.core.branch
            for active in self._run_state.active_worktrees.values()
        }
        issue_numbers = {
            *(task.issue_number for task in self._ctx.tasks()),
            *self._current_tasks_by_issue().keys(),
        }
        for issue_number in sorted(issue_numbers):
            branch = self._ctx.canonical_branch(issue_number)
            if branch is not None:
                branches.setdefault(issue_number, branch)
        return branches

    def _build_branch_probe(
        self, unique_branches: Sequence[str]
    ) -> _BatchedBranchProbe:
        forge = self._config.resolved_forge
        cache = getattr(self._ctx, "cache", None)
        if not self._fresh and cache is not None:
            resolved: dict[str, bool | None] = {}
            missing: list[str] = []
            for branch in unique_branches:
                cached = cache.get_branch_presence(branch)
                if cached is not None:
                    resolved[branch] = cached
                else:
                    missing.append(branch)
            if missing:
                fetched = _batch_resolve_branch_presence(forge, missing)
                cache.set_branch_presences(fetched)
                resolved.update(fetched)
            return _BatchedBranchProbe(resolved, forge)
        fetched = _batch_resolve_branch_presence(forge, unique_branches)
        if cache is not None:
            cache.set_branch_presences(fetched)
        return _BatchedBranchProbe(fetched, forge)

    def _merged_issues(self, issues: IssuesByStatus) -> list[Any]:
        return [*issues.all(), *_open_unlabeled_native_children(issues)]

    def observe(self) -> ObservedRepositoryState:
        issues, prs = self._source_records()
        all_issues = self._merged_issues(issues)
        self._observed_tasks_by_issue, _, _ = _build_task_mappings(all_issues)
        branches_by_issue = self._branches_by_issue()
        unique_branches = sorted(set(branches_by_issue.values()))
        observed_at = datetime.now(UTC)
        collector = ObservationCollector(
            repository_id=_repository_id(),
            git_probe=self._build_branch_probe(unique_branches),
            worktree_probe=_WorktreeProbe(),
            process_probe=_ProcessProbe(),
            external_probe=_ExternalExecutionProbe(self._config),
            clock=lambda: observed_at,
        )
        return collector.collect(
            forge=ForgeSnapshot(
                issues=tuple(all_issues),
                pull_requests=tuple(prs),
                fetched_at=observed_at,
            ),
            executions=self._executions(),
            branches_by_issue=branches_by_issue,
        )

    def _active_task_ids(self) -> tuple[str, ...]:
        return tuple(
            sorted(
                str(task.issue_number)
                for task in self._current_tasks_by_issue().values()
                if StatusLabel.IN_PROGRESS in task.status_labels and task.subtask_id
            )
        )

    def _desired_inputs(
        self,
    ) -> tuple[tuple[DesiredTaskInput, ...], frozenset[str]]:
        """#799: `DesiredTaskInput.task_id`/`depends_on`はIssue番号ベースで
        構築する。`subtask_id`は1つの分解計画（EPIC）内でしか一意性が
        保証されないため、`task_id=task.subtask_id`のままでは
        `--parent-issue`無指定時に別EPICの同名subtask_idが衝突し、
        `derive_desired_repository_state`が重複`task_id`でValueErrorを
        送出しうる（サイクル全体が例外停止するバグでもあった）。

        未解決の依存は、`completed_ids`に絶対に一致しない合成IDへ割り当てる
        ことで、`consistency.desired`側の仕組みをそのまま使って「恒久的に
        未解決」を表現する（依存なし扱いへ倒さない）。
        """
        forced_serial_issues = {
            active.core.issue_number
            for active in self._run_state.active_worktrees.values()
            if active.launch.forced_serial
        }
        tasks_by_issue = self._current_tasks_by_issue()
        assessments = {
            task.issue_number: self._completion_evidence.assess_dependencies(
                task.issue_number
            )
            for task in tasks_by_issue.values()
        }
        completed_ids = completed_dependency_ids(assessments.values())
        desired_tasks = tuple(
            DesiredTaskInput(
                task_id=str(task.issue_number),
                subject_id=str(task.issue_number),
                depends_on=desired_dependency_ids(
                    task.issue_number, assessments.get(task.issue_number)
                ),
                footprint=task.footprint,
                lifecycle=task_lifecycle(
                    task.status_labels,
                    completed=self._completion_evidence.is_completion_confirmed(
                        task.issue_number
                    ),
                ),
                forced_serial=task.issue_number in forced_serial_issues,
            )
            for task in sorted(
                tasks_by_issue.values(), key=lambda task: task.issue_number
            )
            if task.subtask_id
        )
        return desired_tasks, completed_ids

    def derive(self, observed: ObservedRepositoryState) -> DesiredRepositoryState:
        desired_tasks, completed_ids = self._desired_inputs()
        intents = (
            IntentJournal(status_intent_journal_path(self._config)).pending(
                now=observed.observed_at
            )
            if self._include_status_intents
            else ()
        )
        return derive_desired_repository_state(
            observed.repository_id,
            desired_tasks,
            active_task_ids=self._active_task_ids(),
            completed_task_ids=completed_ids,
            policy=DispatchPolicy(
                max_concurrent=self._config.max_concurrent,
                task_timeout_seconds=self._config.task_timeout_seconds,
                zombie_gc_enabled=self._config.zombie_gc,
            ),
            intents=intents,
            now=observed.observed_at,
        )

    @property
    def tasks_by_issue(self) -> dict[int, TaskMetadata]:
        return self._current_tasks_by_issue()

    @property
    def completion_evidence(self) -> CompletionEvidenceView:
        return self._completion_evidence


@dataclass(frozen=True, slots=True)
class _DispatchRepairExecutor:
    config: DispatcherConfig
    adapter: _DispatchConsistencyAdapter | RecoveryBookkeepingAdapter
    completion_evidence: CompletionEvidenceView | None = None
    on_status_verified: Callable[[VerifiedStatusTransition], None] | None = None
    execution_handlers: Mapping[str, RepairCommandHandler] = field(default_factory=dict)

    def execute(self, command: RepairCommand) -> RepairResult:
        if command.code.startswith("status."):
            if self.completion_evidence is None:
                return RepairResult(
                    command=command,
                    status=RepairStatus.FAILED,
                    diagnostics=("status completion evidence is unavailable",),
                )
            raw_tasks = require_raw_tasks(
                self.adapter.tasks_by_issue.values(),
                operation="_DispatchRepairExecutor.execute",
            )
            return execute_status_repair_command(
                command,
                {task.issue_number: task for task in raw_tasks},
                completion_evidence=self.completion_evidence,
                config=self.config,
                on_verified=self.on_status_verified,
            )
        return DispatchRepairExecutorAdapter(self.execution_handlers).execute(command)


@dataclass(frozen=True, slots=True)
class _ConsistencyRuntime:
    supervisor: ConsistencySupervisor
    cached_adapter: _DispatchConsistencyAdapter
    fresh_adapter: _DispatchConsistencyAdapter


@dataclass(slots=True)
class _RepairCycleState:
    claimed_repair_codes: set[str] = field(default_factory=set)
    reports: list[ConsistencyCycleReport] = field(default_factory=list)
    status_initializations: list[StatusInitializationEvent] = field(
        default_factory=list
    )

    def add_report(self, report: ConsistencyCycleReport) -> None:
        self.claimed_repair_codes.update(_attempted_repair_codes(report))
        has_repair_scope = any(
            scan.report.findings or scan.repair_candidates for scan in report.scans
        )
        if report.repair_passes or has_repair_scope:
            self.reports.append(report)


@dataclass(frozen=True, slots=True)
class _ContextRepairExecutor:
    """Adapt the Supervisor's generic executor name to the v3 action port."""

    ctx: CycleContext

    def execute(self, command: RepairCommand) -> RepairResult:
        return self.ctx.execute_repair(command)


def _status_repair_supervisor(
    repair_planner: Callable[[ConsistencyReport], tuple[RepairCommand, ...]]
    | None = None,
) -> ConsistencySupervisor:
    return ConsistencySupervisor(
        repository_id=_repository_id(),
        engine=ConsistencyEngine(status_invariants()),
        repair_planners=(FunctionRepairPlanner(repair_planner or plan_status_repairs),),
    )


def _status_initialization_planner(
    allowed_targets: Mapping[int, str],
    *,
    parent_issue_number: int | None,
) -> Callable[[ConsistencyReport], tuple[RepairCommand, ...]]:
    def _plan(report: ConsistencyReport) -> tuple[RepairCommand, ...]:
        filtered: list[RepairCommand] = []
        for command in plan_status_repairs(report):
            if command.code != COMMAND_ADD_LABEL:
                continue
            if _command_finding_code(command) != PRIMARY_STATUS_MISSING:
                continue
            issue_number = _command_issue_number(command)
            if issue_number is None or issue_number not in allowed_targets:
                continue
            target = allowed_targets[issue_number]
            if dict(command.parameters).get("label") != target:
                continue
            extra: list[str] = []
            if parent_issue_number is not None:
                extra.append(f"parent-issue:{parent_issue_number}")
            if target == StatusLabel.QUEUED:
                extra.append("dependencies-resolved")
            elif target == StatusLabel.BLOCKED:
                extra.extend(("dependencies-unresolved", "no-unresolved-dependencies"))
            filtered.append(
                RepairCommand(
                    code=command.code,
                    scope=command.scope,
                    subject_id=command.subject_id,
                    idempotency_key=command.idempotency_key,
                    parameters=command.parameters,
                    preconditions=tuple(
                        dict.fromkeys((*command.preconditions, *extra))
                    ),
                )
            )
        return tuple(filtered)

    return _plan


def _command_finding_code(command: RepairCommand) -> str | None:
    value = dict(command.parameters).get("finding_code")
    return value if isinstance(value, str) else None


def _attempted_repair_codes(report: ConsistencyCycleReport) -> set[str]:
    return {
        code
        for repair_pass in report.repair_passes
        for result in repair_pass.results
        for code in (
            result.command.code,
            *repair_command_finding_codes(result.command),
        )
    }


def _command_issue_number(command: RepairCommand) -> int | None:
    if command.subject_id is None:
        return None
    try:
        return int(command.subject_id)
    except (ValueError, TypeError):
        return None


def _status_repair_commands(
    boundary_report: ConsistencyCycleReport,
    initial_scan: ConsistencyScanResult,
    finding_code: str,
    *,
    applied: bool,
    run_state: RunState,
) -> tuple[RepairCommand, ...]:
    if not applied:
        commands: list[RepairCommand] = []
        for command in initial_scan.repair_candidates:
            if _command_finding_code(command) != finding_code:
                continue
            issue_number = _command_issue_number(command)
            if issue_number is None:
                continue
            # Dry-run checks the in-memory snapshot rather than reading fresh from disk.
            if _run_override(
                "completion_mutation_blocked", completion_mutation_blocked
            )(run_state, issue_number):
                continue
            commands.append(command)
        return tuple(commands)
    return tuple(
        result.command
        for repair_pass in boundary_report.repair_passes
        for result in repair_pass.results
        if result.status is RepairStatus.APPLIED
        and _command_finding_code(result.command) == finding_code
        # #1296: a verified promotion is reported from its persisted record.
        and not is_reportable_promotion_command(result.command)
    )


def _promotion_events(
    commands: tuple[RepairCommand, ...], adapter: _DispatchConsistencyAdapter
) -> list[PromotionEvent]:
    events: list[PromotionEvent] = []
    for command in commands:
        issue_number = _command_issue_number(command)
        if issue_number is None:
            continue
        task = adapter.tasks_by_issue.get(issue_number)
        if task is not None:
            events.append(
                PromotionEvent(
                    issue_number=task.issue_number, subtask_id=task.subtask_id
                )
            )
    return events


def _status_boundary_adapters(
    *,
    issues: IssuesByStatus,
    run_state: RunState,
    ctx: CycleContext,
    config: DispatcherConfig,
    fetch_issues: Callable[[DispatcherConfig], IssuesByStatus] | None = None,
) -> tuple[_DispatchConsistencyAdapter, _DispatchConsistencyAdapter]:
    cached = _DispatchConsistencyAdapter(
        config,
        run_state,
        issues,
        ctx,
        fresh=False,
        include_status_intents=False,
        fetch_issues=fetch_issues,
    )
    fresh = _DispatchConsistencyAdapter(
        config,
        run_state,
        issues,
        ctx,
        fresh=True,
        include_status_intents=False,
        fetch_issues=fetch_issues,
    )
    return cached, fresh


def _status_boundary_report(
    boundary: str,
    finding_code: str,
    *,
    cached_adapter: _DispatchConsistencyAdapter,
    fresh_adapter: _DispatchConsistencyAdapter,
    ctx: CycleContext,
    config: DispatcherConfig,
    repair_planner: Callable[[ConsistencyReport], tuple[RepairCommand, ...]]
    | None = None,
    allowlist_codes: tuple[str, ...] | None = None,
) -> tuple[ConsistencyScanResult, ConsistencyCycleReport]:
    supervisor = _status_repair_supervisor(repair_planner=repair_planner)
    initial_scan = supervisor.full_scan(
        boundary, observer=cached_adapter, deriver=cached_adapter
    )
    allowlist = (
        allowlist_codes
        if allowlist_codes is not None
        else (
            (finding_code,)
            if config.apply and finding_code in DEFAULT_SELF_HEALING_REPAIR_ALLOWLIST
            else ()
        )
    )
    supervisor.repair_until_stable(
        initial_scan,
        observer=fresh_adapter,
        deriver=fresh_adapter,
        executor=_run_override("_ContextRepairExecutor", _ContextRepairExecutor)(ctx),
        allowlist=allowlist,
        max_passes=1,
    )
    return initial_scan, supervisor.cycle_report(mode=ConsistencyMode.REPAIR)


def _issue_parent_number(issue: Any) -> int | None:
    parent = getattr(issue, "parent", None)
    if isinstance(parent, dict):
        number = parent.get("number")
        if isinstance(number, int) and not isinstance(number, bool):
            return number
    return None


def _initialization_candidates(
    issues: IssuesByStatus,
    *,
    parent_issue_number: int | None,
    conflicting_issue_numbers: frozenset[int],
) -> list[Any]:
    seen: set[int] = set()
    candidates: list[Any] = []
    for issue in getattr(issues, "discovered", ()):
        if issue.number in seen or issue.state.upper() != "OPEN":
            continue
        if parent_issue_number is not None:
            parent_num = _issue_parent_number(issue)
            if parent_num != parent_issue_number:
                continue
        if primary_status_labels(issue.labels):
            continue
        if issue.number in conflicting_issue_numbers:
            continue
        seen.add(issue.number)
        candidates.append(issue)
    candidates.sort(key=lambda item: item.number)
    return candidates


def _initialization_guard_reason(
    issue_number: int,
    *,
    ctx: CycleContext,
    run_state: RunState,
    tasks_by_issue: Mapping[int, Any],
) -> str | None:
    task = tasks_by_issue.get(issue_number)
    if task is None or not task.subtask_id:
        return "missing task metadata (subtask_id)"
    active_issues = {
        active.core.issue_number for active in run_state.active_worktrees.values()
    }
    if ctx.launch_fact(issue_number) is not None or issue_number in active_issues:
        return "task execution is in progress"
    if ctx.is_effectively_done(issue_number):
        return "task is effectively done"
    if _run_override("completion_mutation_blocked", completion_mutation_blocked)(
        run_state, issue_number
    ):
        return "completion reservation active"
    if ctx.is_prior_merge_held(issue_number):
        return "prior parent merge is held"
    if ctx.is_prior_merge_repair_attempted(issue_number):
        return "prior parent merge repair already attempted"
    return None


def _classify_initialization_target(
    issue_number: int,
    *,
    issue_labels: tuple[str, ...],
    ctx: CycleContext,
    initial_scan: ConsistencyScanResult,
) -> tuple[str | None, str]:
    assessment = ctx.assess_dependencies(issue_number)
    if assessment is None:
        return None, "dependency assessment unavailable"
    if assessment.unresolved:
        details = ", ".join(f"{u.reason}:{u.raw}" for u in assessment.unresolved)
        return None, f"unresolved dependencies: {details}"
    waiting = [
        dep.issue_number
        for dep in assessment.resolved
        if dep.state is not DependencyState.COMPLETED
    ]
    if waiting:
        target = StatusLabel.BLOCKED
        reason = "waiting on dependencies: " + ", ".join(f"#{n}" for n in waiting)
    else:
        holds = [label for label in PROMOTION_HOLD_LABELS if label in issue_labels]
        if holds:
            return None, "promotion hold label present: " + ", ".join(holds)
        target = StatusLabel.QUEUED
        if assessment.resolved:
            done_ids = ", ".join(f"#{dep.issue_number}" for dep in assessment.resolved)
            reason = f"all dependencies completed: {done_ids}"
        else:
            reason = "no dependencies"
    subject_id = str(issue_number)
    findings = initial_scan.report.findings
    if any(
        f.code == STATUS_OBSERVATION_UNKNOWN and f.subject_id == subject_id
        for f in findings
    ):
        return None, "status observation unknown"
    missing = [
        f
        for f in findings
        if f.code == PRIMARY_STATUS_MISSING and f.subject_id == subject_id
    ]
    if not missing:
        return None, "missing primary status finding not emitted"
    finding = missing[0]
    if finding.repairability is not Repairability.AUTOMATIC:
        return None, "primary status missing finding is not automatically repairable"
    if finding.expected.value != target:
        return (
            None,
            f"desired status mismatch (desired={finding.expected.value}, assessed={target})",
        )
    return target, reason


def _pending_status_intents_by_subject(
    config: DispatcherConfig,
) -> dict[str, tuple[Any, ...]]:
    try:
        pending = IntentJournal(status_intent_journal_path(config)).pending(
            now=datetime.now(UTC)
        )
    except Exception:  # noqa: BLE001 - unreadable journal fails closed via guard below
        return {}
    grouped: dict[str, list[Any]] = {}
    for intent in pending:
        if intent.subject_id is not None:
            grouped.setdefault(intent.subject_id, []).append(intent)
    return {subject_id: tuple(items) for subject_id, items in grouped.items()}


def _has_blocking_pending_intent(
    issue_number: int,
    target_label: str,
    pending_by_subject: Mapping[str, tuple[Any, ...]],
) -> bool:
    matches = pending_by_subject.get(str(issue_number), ())
    if not matches:
        return False
    if len(matches) != 1:
        return True
    intent = matches[0]
    suffix = f":{COMMAND_ADD_LABEL}:{PRIMARY_STATUS_MISSING}"
    if not str(intent.operation).endswith(suffix):
        return True
    expected_values = tuple(
        change.value
        for change in intent.expected_changes
        if change.subject_id == str(issue_number) and isinstance(change.value, str)
    )
    return expected_values != (target_label,)


def _run_status_initialization_boundary(
    *,
    issues: IssuesByStatus,
    run_state: RunState,
    ctx: CycleContext,
    config: DispatcherConfig,
    cycle_state: _RepairCycleState,
    conflicting_issue_numbers: frozenset[int],
    fetch_issues: Callable[[DispatcherConfig], IssuesByStatus] | None = None,
) -> list[StatusInitializationEvent]:
    candidates = _initialization_candidates(
        issues,
        parent_issue_number=config.parent_issue_number,
        conflicting_issue_numbers=conflicting_issue_numbers,
    )
    if not candidates:
        return []
    cached_adapter, fresh_adapter = _status_boundary_adapters(
        issues=issues,
        run_state=run_state,
        ctx=ctx,
        config=config,
        fetch_issues=fetch_issues,
    )
    supervisor = _status_repair_supervisor()
    initial_scan = supervisor.full_scan(
        "status-primary-initialization",
        observer=cached_adapter,
        deriver=cached_adapter,
    )
    tasks_by_issue = {task.issue_number: task for task in ctx.tasks()}
    pending_by_subject = _pending_status_intents_by_subject(config)

    events: dict[int, StatusInitializationEvent] = {}
    allowed_targets: dict[int, str] = {}
    planned_reasons: dict[int, str] = {}
    for issue in candidates:
        guard = _initialization_guard_reason(
            issue.number,
            ctx=ctx,
            run_state=run_state,
            tasks_by_issue=tasks_by_issue,
        )
        if guard is not None:
            events[issue.number] = StatusInitializationEvent(
                issue_number=issue.number,
                target_label=None,
                result="skipped",
                reason=guard,
            )
            continue
        target, reason = _classify_initialization_target(
            issue.number,
            issue_labels=tuple(issue.labels),
            ctx=ctx,
            initial_scan=initial_scan,
        )
        if target is None:
            events[issue.number] = StatusInitializationEvent(
                issue_number=issue.number,
                target_label=None,
                result="skipped",
                reason=reason,
            )
            continue
        if _has_blocking_pending_intent(issue.number, target, pending_by_subject):
            events[issue.number] = StatusInitializationEvent(
                issue_number=issue.number,
                target_label=target,
                result="skipped",
                reason="live status transition intent exists",
            )
            continue
        allowed_targets[issue.number] = target
        planned_reasons[issue.number] = reason

    if not config.apply or not allowed_targets:
        for num, target in allowed_targets.items():
            events[num] = StatusInitializationEvent(
                issue_number=num,
                target_label=target,
                result="planned",
                reason=planned_reasons[num],
            )
        cycle_state.add_report(supervisor.cycle_report(mode=ConsistencyMode.REPAIR))
        return [events[num] for num in sorted(events)]

    init_planner = _status_initialization_planner(
        allowed_targets, parent_issue_number=config.parent_issue_number
    )
    init_supervisor = _status_repair_supervisor(repair_planner=init_planner)
    filtered_scan = type(initial_scan)(
        boundary=initial_scan.boundary,
        kind=initial_scan.kind,
        report=initial_scan.report,
        unknown_facts=initial_scan.unknown_facts,
        repair_candidates=init_planner(initial_scan.report),
        state_changes=initial_scan.state_changes,
        diagnostics=initial_scan.diagnostics,
    )
    init_supervisor.repair_until_stable(
        filtered_scan,
        observer=fresh_adapter,
        deriver=fresh_adapter,
        executor=_run_override("_ContextRepairExecutor", _ContextRepairExecutor)(ctx),
        allowlist=(PRIMARY_STATUS_MISSING,),
        max_passes=1,
    )
    boundary_report = init_supervisor.cycle_report(mode=ConsistencyMode.REPAIR)
    cycle_state.add_report(boundary_report)
    results_by_issue: dict[int, RepairResult] = {}
    for repair_pass in boundary_report.repair_passes:
        for result in repair_pass.results:
            cmd_issue = _command_issue_number(result.command)
            if cmd_issue is not None:
                results_by_issue[cmd_issue] = result
    for num, target in allowed_targets.items():
        res = results_by_issue.get(num)
        if res is None:
            events[num] = StatusInitializationEvent(
                issue_number=num,
                target_label=target,
                result="skipped",
                reason="fresh observation no longer requires initialization",
            )
        elif res.status is RepairStatus.APPLIED:
            events[num] = StatusInitializationEvent(
                issue_number=num,
                target_label=target,
                result="applied",
                reason=planned_reasons[num],
            )
        elif res.status is RepairStatus.FAILED or any(
            "verification failed" in diag for diag in res.diagnostics
        ):
            diag = "; ".join(res.diagnostics) or "status repair failed"
            events[num] = StatusInitializationEvent(
                issue_number=num,
                target_label=target,
                result="failed",
                reason=diag,
            )
        else:
            diag = "; ".join(res.diagnostics) or "fresh preconditions did not hold"
            events[num] = StatusInitializationEvent(
                issue_number=num,
                target_label=target,
                result="skipped",
                reason=diag,
            )
    return [events[num] for num in sorted(events)]


def _run_status_repair_boundary(
    boundary: str,
    finding_code: str,
    *,
    issues: IssuesByStatus,
    run_state: RunState,
    ctx: CycleContext,
    config: DispatcherConfig,
    cycle_state: _RepairCycleState,
    fetch_issues: Callable[[DispatcherConfig], IssuesByStatus] | None = None,
) -> list[PromotionEvent]:
    """Run one status finding family through Supervisor and typed executor."""
    cached_adapter, fresh_adapter = _status_boundary_adapters(
        issues=issues,
        run_state=run_state,
        ctx=ctx,
        config=config,
        fetch_issues=fetch_issues,
    )
    initial_scan, boundary_report = _status_boundary_report(
        boundary,
        finding_code,
        cached_adapter=cached_adapter,
        fresh_adapter=fresh_adapter,
        ctx=ctx,
        config=config,
    )
    cycle_state.add_report(boundary_report)
    commands = _status_repair_commands(
        boundary_report,
        initial_scan,
        finding_code,
        applied=config.apply,
        run_state=run_state,
    )
    return _promotion_events(commands, fresh_adapter)


def _merge_consistency_reports(
    main: ConsistencyCycleReport,
    boundaries: list[ConsistencyCycleReport],
) -> ConsistencyCycleReport:
    if not boundaries:
        return main
    boundary_scans = tuple(scan for boundary in boundaries for scan in boundary.scans)
    scans = (*main.scans[:1], *boundary_scans, *main.scans[1:])
    raw_passes = [
        repair_pass
        for report in (*boundaries, main)
        for repair_pass in report.repair_passes
    ]
    repair_passes = tuple(
        ConsistencyRepairPass(number=index, results=repair_pass.results)
        for index, repair_pass in enumerate(raw_passes, start=1)
    )
    outcomes: dict[tuple[str, str, str], ConsistencyRepairOutcome] = {}
    for consistency_report in (*boundaries, main):
        for outcome in consistency_report.repair_outcomes:
            key = (outcome.scope.value, outcome.subject_id or "", outcome.finding_code)
            previous = outcomes.get(key)
            if previous is None:
                outcomes[key] = outcome
                continue
            disposition = (
                RepairDisposition.FAILED
                if RepairDisposition.FAILED
                in {previous.disposition, outcome.disposition}
                else outcome.disposition
            )
            outcomes[key] = ConsistencyRepairOutcome(
                finding_code=outcome.finding_code,
                scope=outcome.scope,
                subject_id=outcome.subject_id,
                disposition=disposition,
                diagnostics=tuple(
                    dict.fromkeys((*previous.diagnostics, *outcome.diagnostics))
                ),
            )
    return ConsistencyCycleReport(
        mode=main.mode,
        scans=scans,
        repair_passes=repair_passes,
        repair_outcomes=tuple(outcomes[key] for key in sorted(outcomes)),
    )


def _start_consistency_runtime(
    config: DispatcherConfig,
    run_state: RunState,
    issues: IssuesByStatus,
    ctx: CycleContext,
    *,
    fetch_issues: Callable[[DispatcherConfig], IssuesByStatus] | None = None,
) -> _ConsistencyRuntime | None:
    if config.consistency_mode is ConsistencyMode.OFF:
        return None
    supervisor = ConsistencySupervisor(
        repository_id=_repository_id(),
        engine=ConsistencyEngine((*status_invariants(), *execution_invariants())),
        repair_planners=(
            FunctionRepairPlanner(plan_status_repairs),
            FunctionRepairPlanner(plan_execution_repairs),
        ),
    )
    runtime = _ConsistencyRuntime(
        supervisor=supervisor,
        cached_adapter=_DispatchConsistencyAdapter(
            config, run_state, issues, ctx, fresh=False, fetch_issues=fetch_issues
        ),
        fresh_adapter=_DispatchConsistencyAdapter(
            config, run_state, issues, ctx, fresh=True, fetch_issues=fetch_issues
        ),
    )
    supervisor.full_scan(
        "start", observer=runtime.cached_adapter, deriver=runtime.cached_adapter
    )
    return runtime


def _run_final_repair_pass(
    runtime: _ConsistencyRuntime,
    final_scan: ConsistencyScanResult,
    report: CycleReport,
    ctx: CycleContext,
    now: float,
    config: DispatcherConfig,
    repair_cycle: _RepairCycleState,
) -> None:
    """サイクル終端のconsistency修復パスを実行する。

    #859: `done_issue_numbers`は検証済み先行マージを含むが、active worktreeの
    同一サイクル完了は含まない。最終境界の修復も、パイプライン内の各フェーズと
    同じ実効完了を見る。
    """
    final_allowlist = (
        config.consistency_repair_allowlist - repair_cycle.claimed_repair_codes
        if config.apply
        else frozenset()
    )
    runtime.supervisor.repair_until_stable(
        final_scan,
        observer=runtime.fresh_adapter,
        deriver=runtime.fresh_adapter,
        executor=_run_override("_ContextRepairExecutor", _ContextRepairExecutor)(ctx),
        allowlist=final_allowlist,
        max_passes=config.consistency_max_repair_passes,
    )


def _finish_consistency_runtime(
    runtime: _ConsistencyRuntime | None,
    report: CycleReport,
    ctx: CycleContext,
    now: float,
    config: DispatcherConfig,
    repair_cycle: _RepairCycleState,
) -> None:
    if runtime is None:
        report.consistency = _merge_consistency_reports(
            ConsistencyCycleReport(mode=config.consistency_mode), repair_cycle.reports
        )
        return
    shared = _SharedObservationAdapter(runtime.fresh_adapter)
    runtime.supervisor.targeted_scan(
        "pipeline",
        _pipeline_state_changes(report, now),
        observer=shared,
        deriver=shared,
    )
    final_scan = runtime.supervisor.full_scan("end", observer=shared, deriver=shared)
    if config.consistency_mode is ConsistencyMode.REPAIR:
        _run_final_repair_pass(
            runtime,
            final_scan,
            report,
            ctx,
            now,
            config,
            repair_cycle,
        )
    main_report = runtime.supervisor.cycle_report(mode=config.consistency_mode)
    report.consistency = _merge_consistency_reports(main_report, repair_cycle.reports)


def _run_recovery_bookkeeping_boundary(
    run_state: RunState, config: DispatcherConfig, *, now: float
) -> ConsistencyCycleReport:
    """Run startup recovery only through Supervisor and typed repair handlers."""
    adapter = RecoveryBookkeepingAdapter(_repository_id(), run_state, config, now=now)
    supervisor = ConsistencySupervisor(
        repository_id=_repository_id(),
        engine=ConsistencyEngine(recovery_bookkeeping_invariants()),
        repair_planners=(FunctionRepairPlanner(plan_recovery_bookkeeping_repairs),),
    )
    initial_scan = supervisor.full_scan(
        "recovery-bookkeeping", observer=adapter, deriver=adapter
    )
    handlers: Mapping[str, RepairCommandHandler] = {
        COMMAND_REQUEUE: lambda command: execute_recovery_requeue_command(
            command, run_state, adapter.snapshot, config
        ),
        COMMAND_BOOKKEEPING: lambda command: execute_bookkeeping_repair_command(
            command, run_state, adapter.snapshot, config
        ),
    }
    allowlist = (
        DEFAULT_SELF_HEALING_REPAIR_ALLOWLIST & {COMMAND_REQUEUE, COMMAND_BOOKKEEPING}
        if config.apply
        else {LAUNCH_HISTORY_STALE}
    )
    supervisor.repair_until_stable(
        initial_scan,
        observer=adapter,
        deriver=adapter,
        executor=_DispatchRepairExecutor(
            config=config,
            adapter=adapter,
            execution_handlers=handlers,
        ),
        allowlist=allowlist,
        max_passes=1,
    )
    return supervisor.cycle_report(mode=ConsistencyMode.REPAIR)


def _recovery_requeued(report: ConsistencyCycleReport) -> bool:
    return any(
        (
            result.command.code == COMMAND_REQUEUE
            or LAUNCH_ATTEMPT_PENDING in repair_command_finding_codes(result.command)
        )
        and result.status is RepairStatus.APPLIED
        for repair_pass in report.repair_passes
        for result in repair_pass.results
    )
