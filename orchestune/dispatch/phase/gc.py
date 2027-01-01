"""Supervisor-owned maintenance GC for stale, zombie, and timed-out executions."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from orchestune.claim.global_reservation_wiring import (
    is_release_obligation_settled,
    release_global_reservation_by_identity_if_enabled,
    release_global_reservation_for_claim_if_enabled,
    reservation_identity_from_dict,
    reservation_identity_from_record,
    reservation_identity_to_dict,
    resolve_and_guard_gc_ownership_if_enabled,
)
from orchestune.claim.lease_contracts import (
    LeaseOpStatus,
    RemoteLeaseEntry,
)
from orchestune.claim.remote_lease import list_remote_leases, release_remote_lease
from orchestune.claim.workspace import resolve_claim_workspace
from orchestune.consistency.engine import ConsistencyEngine
from orchestune.consistency.invariants.execution import (
    RUN_STATE_STALE,
    execution_invariants,
)
from orchestune.consistency.models import (
    DesiredRepositoryState,
    ObservedRepositoryState,
    RepairCommand,
    RepairResult,
    RepairStatus,
)
from orchestune.consistency.repairs.execution import (
    COMMAND_RECLAIM,
    plan_execution_repairs,
)
from orchestune.consistency.supervisor import (
    ConsistencyMode,
    ConsistencySupervisor,
    FunctionRepairPlanner,
)
from orchestune.dispatch.config.model import (
    DEFAULT_SELF_HEALING_REPAIR_ALLOWLIST,
    DispatcherConfig,
)
from orchestune.dispatch.cycle.action_contracts import GcPhaseResult
from orchestune.dispatch.cycle.cache import CycleCache
from orchestune.dispatch.cycle.events import (
    CompletionEvent,
    ForgeFailureCompletion,
    StaleEntryDiscardedCompletion,
    TaskWorktreeCompletion,
    WorktreeCompletionHold,
)
from orchestune.dispatch.execution_repair import (
    DispatchRepairExecutorAdapter,
    RepairCommandHandler,
    collect_execution_observed_state,
    command_finding_codes,
    derive_execution_desired_state,
)
from orchestune.dispatch.gc.closed_target import release_closed_target_claims
from orchestune.dispatch.gc.completion import is_completion_hold_event
from orchestune.dispatch.gc.interactive_diagnostics import (
    diagnose_unattended_interactive_claims,
)
from orchestune.dispatch.gc.remote_leases import (
    _recover_in_progress_issue_after_release as _recover_in_progress_issue_after_release,
)
from orchestune.dispatch.gc.remote_leases import (
    active_lease_issue_numbers as _active_lease_issue_numbers,
)
from orchestune.dispatch.gc.remote_leases import (
    clear_pending_lease_recovery as _clear_pending_lease_recovery,
)
from orchestune.dispatch.gc.remote_leases import (
    has_pending_lease_recoveries as has_pending_lease_recoveries,
)
from orchestune.dispatch.gc.remote_leases import (
    load_pending_lease_recoveries as _load_pending_lease_recoveries,
)
from orchestune.dispatch.gc.remote_leases import (
    reconcile_pending_lease_recoveries as _reconcile_pending_lease_recoveries,
)
from orchestune.dispatch.gc.remote_leases import (
    record_pending_global_release as _record_pending_global_release,
)
from orchestune.dispatch.gc.remote_leases import (
    record_pending_lease_recovery as _record_pending_lease_recovery,
)
from orchestune.dispatch.gc.rule_chain import _apply_stale_active_entry_discard
from orchestune.dispatch.gc.usage_limit import handle_usage_limit_reclaim
from orchestune.dispatch.gc.zombies import (
    ZombieOrTimeoutReclaim,
    _preview_reclaim_event,
    _reclaim_candidate_from_command,
    build_interactive_exclusion_event,
    execute_reclaim_repair_command,
)
from orchestune.infra.git_cli import RemoteRefReadError, run_git
from orchestune.labels import StatusLabel
from orchestune.ledger.run_state import ActiveWorktree, RunState
from orchestune.models import IssueRecord, PrRecord
from orchestune.pr_link_notice import pr_matches_issue
from orchestune.task_metadata import TaskMetadata


@dataclass(frozen=True, slots=True)
class _GcReclaimAdapter:
    run_state: RunState
    tasks_by_issue: Mapping[int, TaskMetadata]
    config: DispatcherConfig
    open_prs: tuple[PrRecord, ...]
    now: float | None

    def observe(self) -> ObservedRepositoryState:
        observed_at = (
            datetime.now(UTC)
            if self.now is None
            else datetime.fromtimestamp(self.now, UTC)
        )
        return collect_execution_observed_state(
            self.run_state,
            self.tasks_by_issue,
            self.config,
            self.open_prs,
            branches_by_issue=None,
            repository_id=_repository_id(),
            observed_at=observed_at,
        )

    def derive(self, observed: ObservedRepositoryState) -> DesiredRepositoryState:
        return derive_execution_desired_state(
            self.tasks_by_issue,
            self.config,
            observed.repository_id,
            observed.observed_at,
        )


def _repository_id() -> str:
    return os.environ.get("GITHUB_REPOSITORY") or "orchestune-repository"


def _gc_supervisor() -> ConsistencySupervisor:
    return ConsistencySupervisor(
        repository_id=_repository_id(),
        engine=ConsistencyEngine(execution_invariants()),
        repair_planners=(FunctionRepairPlanner(plan_execution_repairs),),
    )


def _held_worktree_paths(
    completion_events: Sequence[CompletionEvent],
) -> frozenset[str]:
    return frozenset(
        event.worktree_path
        for event in completion_events
        if is_completion_hold_event(event)
        and isinstance(
            event,
            WorktreeCompletionHold | TaskWorktreeCompletion | ForgeFailureCompletion,
        )
        and event.worktree_path
    )


def _planned_reclaims(
    commands: Sequence[RepairCommand],
    run_state: RunState,
    tasks_by_issue: Mapping[int, TaskMetadata],
    config: DispatcherConfig,
    now: float | None,
) -> dict[str, ZombieOrTimeoutReclaim]:
    active_by_subject = {
        str(active.core.issue_number): (key, replace(active))
        for key, active in run_state.active_worktrees.items()
    }
    observed_at = time.time() if now is None else now
    planned = (
        _reclaim_candidate_from_command(
            command,
            active_by_subject,
            tasks_by_issue,
            run_state,
            config.max_task_reclaims,
            observed_at,
        )
        for command in commands
    )
    return {
        str(reclaim.active.core.issue_number): reclaim
        for reclaim in planned
        if reclaim is not None
    }


def _reclaim_handler(
    planned: dict[str, ZombieOrTimeoutReclaim],
    run_state: RunState,
    config: DispatcherConfig,
    open_prs: tuple[PrRecord, ...],
    held_paths: frozenset[str],
    events: list[CompletionEvent],
    now: float | None,
) -> Callable[[RepairCommand], RepairResult]:
    def execute(command: RepairCommand) -> RepairResult:
        reclaim = planned.get(command.subject_id or "")
        if reclaim is None:
            return RepairResult(
                command=command,
                status=RepairStatus.SKIPPED,
                diagnostics=("no planned GC reclaim matches the typed command",),
            )
        if not config.apply and reclaim.active.core.worktree_path not in held_paths:
            events.append(_preview_reclaim_event(reclaim))
        return execute_reclaim_repair_command(
            command,
            run_state,
            reclaim,
            config,
            open_prs,
            held_worktree_paths=held_paths,
            now=now,
            event_sink=events.append,
        )

    return execute


def _stale_active_entry(
    command: RepairCommand,
    run_state: RunState,
) -> tuple[str, ActiveWorktree] | None:
    if (
        command.code != COMMAND_RECLAIM
        or command.subject_id is None
        or RUN_STATE_STALE not in command_finding_codes(command)
    ):
        return None
    return next(
        (
            (key, active)
            for key, active in run_state.active_worktrees.items()
            if str(active.core.issue_number) == command.subject_id
        ),
        None,
    )


def _stale_discard_event(
    active: ActiveWorktree, task: TaskMetadata, reason: str
) -> StaleEntryDiscardedCompletion:
    return StaleEntryDiscardedCompletion(
        issue_number=active.core.issue_number,
        subtask_id=task.subtask_id,
        reason=reason,
    )


def _stale_precondition(
    command: RepairCommand, active: ActiveWorktree, config: DispatcherConfig
) -> tuple[tuple[str, ...], RepairResult | None]:
    """staleのまま（in-progressが復活していない）ことを直前に再確認する。"""
    forge = config.resolved_forge
    issue_state, raw_labels = forge.get_issue_state_and_labels(active.core.issue_number)
    live_labels = tuple(raw_labels)
    if issue_state.upper() == "OPEN" and StatusLabel.IN_PROGRESS in live_labels:
        return live_labels, RepairResult(
            command=command,
            status=RepairStatus.SKIPPED,
            diagnostics=(
                "stale cleanup precondition no longer holds: "
                "status:in-progress is live",
            ),
        )
    return live_labels, None


def _execute_stale_reclaim(
    command: RepairCommand,
    run_state: RunState,
    tasks_by_issue: Mapping[int, TaskMetadata],
    config: DispatcherConfig,
    events: list[CompletionEvent],
) -> RepairResult | None:
    resolved = _stale_active_entry(command, run_state)
    if resolved is None:
        return None
    key, active = resolved
    if active.claim.owner_kind == "interactive":
        return None
    task = tasks_by_issue.get(active.core.issue_number)
    if task is None:
        return RepairResult(
            command=command,
            status=RepairStatus.SKIPPED,
            diagnostics=("stale cleanup subject is not an observed task",),
        )

    live_labels, skipped = _stale_precondition(command, active, config)
    if skipped is not None:
        return skipped

    reason = (
        f"issue label is no longer status:in-progress (labels={sorted(live_labels)})"
    )
    discarded = _apply_stale_active_entry_discard(
        run_state,
        key,
        active,
        reason,
        config,
        status_labels=live_labels,
        subtask_id=task.subtask_id or "",
        events=events,
    )
    if not discarded:
        return RepairResult(
            command=command,
            status=RepairStatus.SKIPPED,
            diagnostics=("stale cleanup deferred by existing safety boundary",),
        )
    events.append(_stale_discard_event(active, task, reason))
    return RepairResult(
        command=command,
        status=RepairStatus.APPLIED if config.apply else RepairStatus.SKIPPED,
    )


def _check_interactive_exclusion(
    command: RepairCommand,
    run_state: RunState,
    tasks_by_issue: Mapping[int, TaskMetadata],
    events: list[CompletionEvent],
) -> RepairResult | None:
    subject_id = command.subject_id
    if subject_id is None:
        return None
    active_entry = next(
        (
            (k, a)
            for k, a in run_state.active_worktrees.items()
            if str(a.core.issue_number) == subject_id
        ),
        None,
    )
    if active_entry is not None and active_entry[1].claim.owner_kind == "interactive":
        task = tasks_by_issue.get(active_entry[1].core.issue_number)
        events.append(build_interactive_exclusion_event(active_entry[1], task))
        return RepairResult(
            command=command,
            status=RepairStatus.SKIPPED,
            diagnostics=(
                "interactive claim ownership is excluded from automatic GC reclaim",
            ),
        )
    return None


def _excluded_before_reclaim(
    command: RepairCommand,
    run_state: RunState,
    tasks_by_issue: Mapping[int, TaskMetadata],
    config: DispatcherConfig,
    events: list[CompletionEvent],
) -> RepairResult | None:
    """A stale or interactively owned subject never reaches the reclaim policy."""
    return _execute_stale_reclaim(
        command, run_state, tasks_by_issue, config, events
    ) or _check_interactive_exclusion(command, run_state, tasks_by_issue, events)


def build_gc_reclaim_handler(
    run_state: RunState,
    tasks_by_issue: Mapping[int, TaskMetadata],
    config: DispatcherConfig,
    completion_events: list[CompletionEvent],
    open_prs: Sequence[PrRecord] | None = None,
    *,
    event_sink: list[CompletionEvent] | None = None,
    now: float | None = None,
) -> RepairCommandHandler:
    """Bind the shared typed reclaim command to the guarded GC lifecycle."""
    observed_now = time.time() if now is None else now
    prs = tuple(open_prs or ())
    held_paths = _held_worktree_paths(completion_events)
    events = completion_events if event_sink is None else event_sink

    def execute(command: RepairCommand) -> RepairResult:
        excluded = _excluded_before_reclaim(
            command, run_state, tasks_by_issue, config, events
        )
        if excluded is not None:
            return excluded
        usage_limit_result = handle_usage_limit_reclaim(
            command,
            run_state,
            tasks_by_issue,
            config,
            events,
            prs,
            held_paths,
            observed_now,
            prior_events=completion_events,
        )
        if usage_limit_result is not None:
            return usage_limit_result
        planned = _planned_reclaims(
            (command,), run_state, tasks_by_issue, config, observed_now
        )
        return _reclaim_handler(
            planned,
            run_state,
            config,
            prs,
            held_paths,
            events,
            observed_now,
        )(command)

    return execute


_gc_logger = logging.getLogger(__name__)


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def has_origin_remote(repo_root: Path) -> bool:
    """Return True if `origin` remote is configured for `repo_root`."""
    if not (repo_root / ".git").exists():
        return False
    try:
        res = run_git(["remote", "get-url", "origin"], cwd=repo_root, check=False)
        if (
            res.returncode != 0
            or not isinstance(res.stdout, str)
            or not res.stdout.strip()
        ):
            return False
        gd = run_git(["rev-parse", "--git-common-dir"], cwd=repo_root, check=False)
        return (
            gd.returncode == 0
            and isinstance(gd.stdout, str)
            and bool(gd.stdout.strip())
        )
    except (subprocess.SubprocessError, OSError):
        return False


def cycle_origin_available(
    repo_root: Path, cache: CycleCache | None, probe: Callable[[Path], bool]
) -> bool:
    if cache is None:
        return probe(repo_root)
    available = cache.get_origin(repo_root)
    if available is None:
        available = probe(repo_root)
        cache.set_origin(repo_root, available)
    return available


def _is_scratch_state_path(rel_path: Path) -> bool:
    parts = rel_path.parts
    if len(parts) >= 2 and parts[:2] == (".orchestune", "tmp"):
        return True
    return any(
        part == ".pytest_tmp" or part.startswith("pytest-") for part in parts[:-1]
    )


def resolve_dispatch_repo_root(run_state_path: Path) -> Path:
    """Resolve the git repository root when run_state_path belongs to it or its claim workspace."""
    try:
        ws = resolve_claim_workspace(explicit_state_path=run_state_path)
        if getattr(ws, "run_state_path", None) is None:
            return ws.repository_root
        default_ws = resolve_claim_workspace()
        resolved_state = run_state_path.resolve()
        repo_root = ws.repository_root.resolve()
        if resolved_state == default_ws.run_state_path.resolve():
            return ws.repository_root
        if resolved_state.is_relative_to(repo_root) and not _is_scratch_state_path(
            resolved_state.relative_to(repo_root)
        ):
            return ws.repository_root
    except Exception:  # noqa: BLE001 - isolated tmp_path tests without a git repo
        pass
    return run_state_path.parent


def _pr_activity_timestamp(pr: PrRecord, repo_root: Path) -> datetime | None:
    created_dt = _parse_iso_utc(pr.created_at)
    if not pr.head_sha:
        return created_dt
    try:
        res = run_git(
            ["log", "-1", "--format=%cI", pr.head_sha], cwd=repo_root, check=False
        )
        if res.returncode == 0:
            commit_dt = _parse_iso_utc(res.stdout.strip())
            if commit_dt is not None:
                return max(commit_dt, created_dt) if created_dt else commit_dt
    except (subprocess.SubprocessError, OSError):
        pass
    # Fail-closed: if head_sha cannot be resolved locally, treat activity as unknown.
    return None


def _has_recent_open_pr_activity(
    issue_number: int,
    open_prs: Sequence[PrRecord],
    repo_root: Path,
    now_dt: datetime,
    ttl_seconds: int,
) -> bool:
    for pr in open_prs:
        if not pr_matches_issue(pr, issue_number):
            continue
        activity_dt = _pr_activity_timestamp(pr, repo_root)
        if activity_dt is None:
            return True
        if (now_dt - activity_dt).total_seconds() <= ttl_seconds:
            return True
    return False


def _pr_inactivity_window_seconds(entry: RemoteLeaseEntry, ttl_seconds: int) -> int:
    if entry.record is None:
        return ttl_seconds
    acquired_dt = _parse_iso_utc(entry.record.acquired_at)
    expires_dt = _parse_iso_utc(entry.record.expires_at)
    if acquired_dt is None or expires_dt is None:
        return ttl_seconds
    lease_duration = max(0, int((expires_dt - acquired_dt).total_seconds()))
    return min(ttl_seconds, lease_duration)


def _reclaimable_issue(
    entry: RemoteLeaseEntry,
    repo_root: Path,
    forge: Any,
    open_prs: Sequence[PrRecord],
    now_dt: datetime,
    ttl_seconds: int,
) -> IssueRecord | None:
    if entry.record is None or not entry.record.is_expired(now=now_dt):
        return None
    try:
        issue = cast(IssueRecord | None, forge.get_issue(entry.record.issue_number))
    except Exception:  # noqa: BLE001 - fail-closed when Forge state cannot be verified
        return None
    if issue is None:
        return None
    labels = set(issue.labels)
    if (
        issue.state.upper() == "CLOSED"
        or StatusLabel.DONE.value in labels
        or StatusLabel.QUEUED.value in labels
    ):
        return issue
    if StatusLabel.IN_PROGRESS.value in labels:
        pr_window = _pr_inactivity_window_seconds(entry, ttl_seconds)
        if not _has_recent_open_pr_activity(
            issue.number, open_prs, repo_root, now_dt, pr_window
        ):
            return issue
    return None


def _is_expired_lease_reclaimable(
    entry: RemoteLeaseEntry,
    repo_root: Path,
    forge: Any,
    open_prs: Sequence[PrRecord],
    now_dt: datetime,
    ttl_seconds: int,
) -> bool:
    return (
        _reclaimable_issue(entry, repo_root, forge, open_prs, now_dt, ttl_seconds)
        is not None
    )


def _finalize_expired_lease_release(
    entry: RemoteLeaseEntry,
    repo_root: Path,
    requeue_action: str | None,
    *,
    reservation_identity: dict[str, Any] | None = None,
    recorded_entry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    assert entry.record is not None
    issue_num = entry.record.issue_number
    if requeue_action != "requeue_failed":
        parsed_identity = reservation_identity_from_dict(reservation_identity)
        if parsed_identity is not None:
            global_res = release_global_reservation_by_identity_if_enabled(
                repo_root, parsed_identity, reason="task_completed"
            )
        else:
            global_res = release_global_reservation_for_claim_if_enabled(
                repo_root, issue_num, entry.record.claim_id, reason="task_completed"
            )
        if global_res is not None and not is_release_obligation_settled(global_res):
            effective_identity = reservation_identity
            if global_res.reservation is not None:
                promoted = reservation_identity_from_record(global_res.reservation)
                if promoted is not None:
                    effective_identity = reservation_identity_to_dict(promoted)
            _record_pending_global_release(
                repo_root, entry, reservation_identity=effective_identity
            )
            pending_result: dict[str, Any] = {
                "issue_number": issue_num,
                "ref": entry.ref,
                "action": "global_reservation_release_pending",
                "error": global_res.reason,
            }
            if requeue_action is not None:
                pending_result["requeue_action"] = requeue_action
            return pending_result
        _clear_pending_lease_recovery(
            repo_root, issue_num, expected_entry=recorded_entry
        )
    result: dict[str, Any] = {
        "issue_number": issue_num,
        "ref": entry.ref,
        "action": "released",
    }
    if requeue_action is not None:
        result["requeue_action"] = requeue_action
    return result


def _apply_expired_lease_release(
    entry: RemoteLeaseEntry,
    issue: IssueRecord,
    repo_root: Path,
    forge: Any,
    prs: Sequence[PrRecord],
    *,
    reservation_identity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    assert entry.record is not None
    recorded = _record_pending_lease_recovery(
        repo_root, entry, reservation_identity=reservation_identity
    )
    release_res = release_remote_lease(
        repo_root,
        issue_number=entry.record.issue_number,
        claim_id=entry.record.claim_id,
        expected_sha=entry.commit_sha,
    )
    if release_res.status != LeaseOpStatus.RELEASED:
        _clear_pending_lease_recovery(
            repo_root, entry.record.issue_number, expected_entry=recorded
        )
        return {
            "issue_number": entry.record.issue_number,
            "ref": entry.ref,
            "action": f"release_{release_res.status.value}",
            "error": release_res.detail or release_res.status.value,
        }
    requeue_action = _recover_in_progress_issue_after_release(
        entry, issue, forge, prs, repo_root=repo_root
    )
    return _finalize_expired_lease_release(
        entry,
        repo_root,
        requeue_action,
        reservation_identity=reservation_identity,
        recorded_entry=recorded,
    )


def _snapshot_reservation_identity(guard_res: Any) -> dict[str, Any] | None:
    if guard_res is None:
        return None
    identity_obj = reservation_identity_from_record(guard_res.reservation)
    return reservation_identity_to_dict(identity_obj) if identity_obj else None


def _process_lease_entry(
    entry: RemoteLeaseEntry,
    repo_root: Path,
    forge: Any,
    prs: Sequence[PrRecord],
    now_dt: datetime,
    ttl_seconds: int,
    *,
    apply: bool,
) -> dict[str, Any] | None:
    if entry.record is None or entry.parse_error is not None:
        _gc_logger.warning("Corrupt remote lease %s: %s", entry.ref, entry.parse_error)
        return {
            "ref": entry.ref,
            "action": "corrupt_lease_warning",
            "error": entry.parse_error or "missing_record",
        }
    issue = _reclaimable_issue(entry, repo_root, forge, prs, now_dt, ttl_seconds)
    if issue is None:
        return None
    if not apply:
        return {
            "issue_number": entry.record.issue_number,
            "ref": entry.ref,
            "action": "preview_release",
        }
    guard_res = resolve_and_guard_gc_ownership_if_enabled(
        repo_root,
        entry.record.issue_number,
        entry.record.claim_id,
        entry.record.worker_id,
        action="expired_lease_release",
    )
    if guard_res is not None and not guard_res.ok:
        return {
            "issue_number": entry.record.issue_number,
            "ref": entry.ref,
            "action": "global_reservation_guard_blocked",
            "error": guard_res.reason,
        }
    return _apply_expired_lease_release(
        entry,
        issue,
        repo_root,
        forge,
        prs,
        reservation_identity=_snapshot_reservation_identity(guard_res),
    )


def collect_expired_remote_leases(
    repo_root: Path,
    forge: Any,
    open_prs: Sequence[PrRecord],
    *,
    apply: bool,
    ttl_seconds: int = 14400,
    now: float | None = None,
    origin_available: bool | None = None,
) -> list[dict[str, Any]]:
    """Fail-closed collection of expired remote leases."""
    if origin_available is None:
        origin_available = has_origin_remote(repo_root)
    if not origin_available:
        return []
    try:
        entries = list_remote_leases(repo_root)
    except RemoteRefReadError as exc:
        _gc_logger.warning("Failed to list remote leases: %s", exc)
        return []
    pending = _load_pending_lease_recoveries(repo_root)
    if not entries and not pending:
        return []
    now_dt = datetime.now(UTC) if now is None else datetime.fromtimestamp(now, UTC)
    prs = open_prs or (forge.list_open_prs() if hasattr(forge, "list_open_prs") else ())
    active_issue_numbers = _active_lease_issue_numbers(entries)
    results: list[dict[str, Any]] = []
    for entry in entries:
        item = _process_lease_entry(
            entry, repo_root, forge, prs, now_dt, ttl_seconds, apply=apply
        )
        if item is not None:
            results.append(item)
    results.extend(
        _reconcile_pending_lease_recoveries(
            repo_root,
            forge,
            prs,
            apply=apply,
            active_issue_numbers=active_issue_numbers,
        )
    )
    return results


def _push_lease_map_path(run_state_path: Path) -> Path:
    return run_state_path.with_suffix(".push_leases.json")


def _load_push_leases(run_state_path: Path) -> dict[int, str]:
    path = _push_lease_map_path(run_state_path)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {int(k): str(v) for k, v in data.items() if str(v).strip()}
    except (OSError, ValueError, TypeError):
        return {}
    return {}


def _save_push_leases(run_state_path: Path, mapping: dict[int, str]) -> None:
    path = _push_lease_map_path(run_state_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {str(k): v for k, v in sorted(mapping.items())}
    path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")


def record_push_leases(run_state_path: Path, claims: Mapping[int, str]) -> None:
    """Persist acquired Push lease claim_ids keyed by issue number."""
    if not claims:
        return
    mapping = _load_push_leases(run_state_path)
    mapping.update(claims)
    _save_push_leases(run_state_path, mapping)


def _release_retired_dispatch_leases(
    repo_root: Path,
    before_issues: set[int],
    run_state: RunState,
    run_state_path: Path,
    *,
    origin_available: bool | None = None,
) -> None:
    if origin_available is None:
        origin_available = has_origin_remote(repo_root)
    if not origin_available:
        return
    lease_map = _load_push_leases(run_state_path)
    after_issues = {wt.core.issue_number for wt in run_state.active_worktrees.values()}
    retired = (before_issues | set(lease_map)) - after_issues
    if not retired:
        return
    changed = False
    for issue_num in sorted(retired):
        expected_claim_id = lease_map.get(issue_num)
        if expected_claim_id is None:
            continue
        res = release_remote_lease(
            repo_root, issue_number=issue_num, claim_id=expected_claim_id
        )
        if res.status != LeaseOpStatus.FAILED:
            lease_map.pop(issue_num, None)
            changed = True
    if changed:
        _save_push_leases(run_state_path, lease_map)


def _run_gc_reclaim_repair(
    run_state: RunState,
    tasks_by_issue: Mapping[int, TaskMetadata],
    config: DispatcherConfig,
    completion_events: list[CompletionEvent],
    prs: tuple[PrRecord, ...],
    events: list[CompletionEvent],
    observed_now: float,
) -> Any:
    adapter = _GcReclaimAdapter(run_state, tasks_by_issue, config, prs, observed_now)
    supervisor = _gc_supervisor()
    initial_scan = supervisor.full_scan("gc-reclaim", observer=adapter, deriver=adapter)
    reclaim = build_gc_reclaim_handler(
        run_state,
        tasks_by_issue,
        config,
        completion_events,
        prs,
        event_sink=events,
        now=observed_now,
    )
    executor = DispatchRepairExecutorAdapter({COMMAND_RECLAIM: reclaim})
    supervisor.repair_until_stable(
        initial_scan,
        observer=adapter,
        deriver=adapter,
        executor=executor,
        allowlist=DEFAULT_SELF_HEALING_REPAIR_ALLOWLIST & {COMMAND_RECLAIM},
        max_passes=1,
    )
    return supervisor.cycle_report(mode=ConsistencyMode.REPAIR)


def run_gc_phase(
    run_state: RunState,
    tasks_by_issue: Mapping[int, TaskMetadata],
    config: DispatcherConfig,
    completion_events: list[CompletionEvent],
    open_prs: Sequence[PrRecord] | None = None,
    *,
    now: float | None = None,
    issues_by_number: Mapping[int, IssueRecord] | None = None,
    cache: CycleCache | None = None,
) -> GcPhaseResult:
    now = time.time() if now is None else now
    prs = tuple(open_prs or ())
    repo_root = resolve_dispatch_repo_root(config.run_state_path)
    before_issues = {wt.core.issue_number for wt in run_state.active_worktrees.values()}
    origin_available = cycle_origin_available(repo_root, cache, has_origin_remote)
    collect_expired_remote_leases(
        repo_root,
        config.resolved_forge,
        prs,
        apply=config.apply,
        origin_available=origin_available,
        ttl_seconds=config.remote_lease_ttl_seconds,
        now=now,
    )
    events: list[CompletionEvent] = [
        *release_closed_target_claims(
            run_state, config, now=now, open_prs=prs, issues_by_number=issues_by_number
        ),
        *diagnose_unattended_interactive_claims(
            run_state, config, open_prs=prs, issues_by_number=issues_by_number
        ),
    ]
    consistency = _run_gc_reclaim_repair(
        run_state, tasks_by_issue, config, completion_events, prs, events, now
    )
    if config.apply:
        _release_retired_dispatch_leases(
            repo_root,
            before_issues,
            run_state,
            config.run_state_path,
            origin_available=origin_available,
        )
    return GcPhaseResult(
        completion_events=tuple([*completion_events, *events]),
        consistency=consistency,
    )


__all__ = [
    "GcPhaseResult",
    "build_gc_reclaim_handler",
    "collect_expired_remote_leases",
    "has_origin_remote",
    "record_push_leases",
    "resolve_dispatch_repo_root",
    "run_gc_phase",
]
