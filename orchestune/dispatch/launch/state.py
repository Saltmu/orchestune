"""Dispatch launch owner API for ActiveWorktree launch fields (#1130).

Launch construction, launch-only updates, execution selection and the
launch-time token estimate are written only through these functions. Claim
identity stays a ``ClaimInfo`` owned by ``claim.ownership``; completion fields
stay an ``ActiveCompletionJournal``. Launch attempt markers and dispatch handles
are a separate durable contract and are not modelled here.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Generic, TypeVar

from orchestune.context.compose import compose_for_dispatch
from orchestune.dependencies.policy import (
    DependencyPolicyView,
    StackDecision,
    decide_stack_target,
)
from orchestune.dispatch.cycle.action_contracts import CycleQueries
from orchestune.infra.git_cli import run_git
from orchestune.labels import StatusLabel
from orchestune.ledger.active_records import (
    ActiveCompletionJournal,
    ActiveWorktree,
    ActiveWorktreeCore,
    ClaimInfo,
    LaunchInfo,
)
from orchestune.ledger.run_state import (
    CompletedWorktree,
    RunState,
    load_run_state,
    save_run_state,
    usage_limit_wait,
)
from orchestune.models import IssueRecord, PrRecord
from orchestune.task_branch_resolution import BranchCapability
from orchestune.task_metadata import TaskMetadata

if TYPE_CHECKING:
    from orchestune.dispatch.config.model import DispatcherConfig
    from orchestune.targets.contracts import ExecutionSelection

TTask = TypeVar("TTask", bound=TaskMetadata)


def build_launch_record(
    *,
    core: ActiveWorktreeCore,
    launch: LaunchInfo,
    claim: ClaimInfo | None = None,
    completion: ActiveCompletionJournal | None = None,
) -> ActiveWorktree:
    """Build a dispatch record from typed owner records."""
    return ActiveWorktree.from_records(
        core=core,
        launch=launch,
        claim=ClaimInfo() if claim is None else claim,
        completion=ActiveCompletionJournal() if completion is None else completion,
    )


def with_launch(active: ActiveWorktree, launch: LaunchInfo) -> ActiveWorktree:
    """Return a copy replacing only launch-owned fields."""
    if not isinstance(launch, LaunchInfo):
        raise TypeError("launch must be LaunchInfo")
    return replace(active, launch=launch)


def update_launch(active: ActiveWorktree, launch: LaunchInfo) -> None:
    """Apply a launch update in place for observers retaining the active object."""
    if not isinstance(launch, LaunchInfo):
        raise TypeError("launch must be LaunchInfo")
    active.launch = launch


def with_launch_phase(active: ActiveWorktree, phase: str | None) -> ActiveWorktree:
    """Return a copy with only ``launch_phase`` changed."""
    return with_launch(active, replace(active.launch, launch_phase=phase))


def launch_info_with_selection(
    launch: LaunchInfo,
    selection: ExecutionSelection | None,
    *,
    fallback_profile: str | None = None,
) -> LaunchInfo:
    """Record the execution selection, or only the declared profile without one."""
    if selection is None:
        return replace(
            launch,
            profile=fallback_profile,
            model=None,
            reasoning_effort=None,
            selection_reason=None,
        )
    return replace(
        launch,
        profile=selection.profile,
        model=selection.model,
        reasoning_effort=selection.reasoning_effort,
        selection_reason=selection.reason,
    )


def launch_info_with_token_estimate(
    launch: LaunchInfo, estimated_tokens: int | None
) -> LaunchInfo:
    """Record the launch-time estimate; ``None`` still marks it as recorded."""
    return replace(
        launch, estimated_tokens=estimated_tokens, token_estimate_recorded=True
    )


def _completion_policy_snapshot(config: DispatcherConfig) -> ActiveCompletionJournal:
    return ActiveCompletionJournal(
        completion_policy_config={
            "max_tokens_per_task": config.max_tokens_per_task,
            "source": "dispatcher-effective-config",
            "log_dir": str(Path(config.log_dir).resolve()),
            "dispatch_target": getattr(config.dispatch_target, "target_name", None)
            or "auto",
        }
    )


def _launch_attribution(launch: Any) -> tuple[str | None, str | None, int | None]:
    target = getattr(launch, "target_name", None)
    log_path = getattr(launch, "log_path", None)
    offset = getattr(launch, "log_offset", None)
    return (
        target if isinstance(target, str) else None,
        log_path if isinstance(log_path, str) else None,
        offset
        if isinstance(offset, int) and not isinstance(offset, bool) and offset >= 0
        else None,
    )


def _launch_execution_origin(launch: Any) -> str | None:
    if launch.external_id is not None:
        return "dispatch_external"
    if launch.pid is not None:
        return "dispatch_local"
    return None


def _sync_claim_reservation_into_run_state(
    run_state: RunState, config: DispatcherConfig, issue_number: int
) -> None:
    fresh = load_run_state(config.run_state_path)
    key = str(issue_number)
    reservation = fresh.active_worktrees.get(key)
    if reservation is not None:
        run_state.active_worktrees[key] = reservation


def _read_issue_for_counters(
    issue_number: int, config: DispatcherConfig
) -> tuple[IssueRecord | None, str]:
    try:
        issue = config.resolved_forge.get_issue(issue_number)
    except Exception as exc:  # noqa: BLE001 - boundary: Git/Forge and launch-state persistence failures preserve the safe launch decision
        return None, f"failed to read recovery counters: {exc}"
    if issue is None:
        return None, "failed to read recovery counters: issue not found"
    return issue, ""


def _is_task_stack_eligible(
    task: TaskMetadata, view: DependencyPolicyView
) -> StackDecision:
    """Delegate launch eligibility and base selection to the shared policy."""
    return decide_stack_target(task.issue_number, view)


def _get_stack_eligible_tasks(
    tasks: Sequence[TTask], view: DependencyPolicyView
) -> tuple[list[TTask], dict[int, str]]:
    stack_eligible_tasks = []
    task_to_base_branch = {}
    for task in sorted(tasks, key=lambda candidate: candidate.issue_number):
        if not task.subtask_id or StatusLabel.IN_PROGRESS in task.status_labels:
            continue
        decision = _is_task_stack_eligible(task, view)
        if decision.target is None:
            continue
        stack_eligible_tasks.append(task)
        task_to_base_branch[task.issue_number] = decision.target.branch
    return stack_eligible_tasks, task_to_base_branch


def _launch_context_for(config: DispatcherConfig, task: TaskMetadata) -> object | None:
    number = task.issue_number
    if isinstance(number, bool) or not isinstance(number, int):
        return None
    try:
        parent = config.parent_issue_number
        parent_number = (
            parent if isinstance(parent, int) and not isinstance(parent, bool) else None
        )
        return compose_for_dispatch(
            config.resolved_forge,
            number,
            parent_issue_number=parent_number,
        )
    except Exception:  # noqa: BLE001 - boundary: context assembly must not block launch
        return None


def _record_failed_launch_phase(
    issue_number: int,
    run_state: RunState,
    config: DispatcherConfig,
    now: float | None = None,
    open_prs: Sequence[PrRecord] | None = None,
) -> None:
    active_entry = run_state.active_worktrees.get(str(issue_number))
    if active_entry is None:
        return
    run_state.active_worktrees[str(issue_number)] = with_launch_phase(
        active_entry, "failed"
    )
    try:
        save_run_state(
            run_state,
            config.run_state_path,
            now=now,
            launch_window_seconds=config.window_seconds,
            open_prs=open_prs,
        )
    except Exception as exc:  # noqa: BLE001 - boundary: Git/Forge and launch-state persistence failures preserve the safe launch decision
        print(
            f"Warning: failed to persist failed launch phase for issue #{issue_number}: {exc}",
            file=sys.stderr,
        )


@dataclass
class DuplicateCandidateDecision(Generic[TTask]):
    task: TTask
    is_duplicate: bool
    existing_pr: PrRecord | None = None


def _find_existing_pr_for_task(
    task: TaskMetadata, view: CycleQueries
) -> PrRecord | None:
    resolution = view.branch_resolution(task.issue_number)
    if resolution is None or not resolution.allows(BranchCapability.LINK_PR):
        return None
    return resolution.pr


def _fetch_remote_head_shas(ref_names: Sequence[str]) -> tuple[dict[str, str], bool]:
    if not ref_names:
        return {}, False
    try:
        res = run_git(["ls-remote", "origin", *ref_names], cwd=None, check=True)
    except Exception:  # noqa: BLE001 - boundary: Git/Forge and launch-state persistence failures preserve the safe launch decision
        return {}, True
    refs_map: dict[str, str] = {}
    for line in res.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2:
            refs_map[parts[1]] = parts[0]
    return refs_map, False


def _is_pr_duplicate_update(
    existing_pr: PrRecord,
    task: TaskMetadata,
    completed_worktrees: list[CompletedWorktree],
    *,
    remote_refs: Mapping[str, str] | None = None,
    remote_refs_failed: bool = False,
) -> bool:
    last_completed = next(
        (
            cw
            for cw in reversed(completed_worktrees)
            if cw.issue_number == task.issue_number
        ),
        None,
    )
    if not last_completed:
        return True
    if existing_pr.head_sha:
        remote_sha: str | None = existing_pr.head_sha
    elif remote_refs_failed:
        return True
    elif remote_refs is not None:
        remote_sha = remote_refs.get(f"refs/heads/{existing_pr.head_ref}")
    else:
        refs_map, failed = _fetch_remote_head_shas(
            [f"refs/heads/{existing_pr.head_ref}"]
        )
        if failed:
            return True
        remote_sha = refs_map.get(f"refs/heads/{existing_pr.head_ref}")
    if last_completed.commit_sha and remote_sha:
        if last_completed.commit_sha != remote_sha:
            return True
    return False


def _waits_for_usage_limit(
    plan: Any,
    run_state: RunState,
    now: float,
    config: DispatcherConfig,
) -> bool:
    target_name = getattr(config.dispatch_target, "target_name", None)
    return (
        usage_limit_wait(run_state, plan.task.issue_number, target_name, now)
        is not None
    )


def _record_failure_reason(
    failure_reasons: dict[int, str] | None,
    issue_number: int,
    reason: str,
) -> None:
    if failure_reasons is not None and reason.strip():
        failure_reasons[issue_number] = reason


def _emit_batch_hold(
    plan: Any,
    config: DispatcherConfig,
    reason: str,
    failure_reasons: dict[int, str] | None,
) -> None:
    config.progress.emit("task_launch", "started", task_issue=plan.task.issue_number)
    config.progress.emit(
        "task_launch", "held", task_issue=plan.task.issue_number, reason=reason
    )
    _record_failure_reason(failure_reasons, plan.task.issue_number, reason)
