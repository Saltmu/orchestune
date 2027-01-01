"""Scheduling/Launch Phase コーディネーター。

外部ロック・actor権限・スタッキング可否・重複起動・強制直列化の各観点で
起動候補タスクを絞り込み、クオータ判定の上で実際にタスクを起動する。
C2 (EPIC #2542) では既存起動制御を変更せず、完全W収集APIとの境界のみを保つ（予約接続はC7担当）。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from orchestune.claim.contracts import OwnerKind
from orchestune.claim.distributed_footprint import (
    collect_distributed_occupancies,
    find_distributed_conflicts,
)
from orchestune.claim.global_reservation_prelaunch import filter_reconciled_push_tasks
from orchestune.claim.global_reservation_wiring import (
    admit_push_lease_if_enabled,
    global_reservations_held_for_issues,
    release_global_reservation_for_claim_if_enabled,
    rollback_reservation_if_enabled,
)
from orchestune.claim.lease_contracts import (
    LEASE_SCHEMA_VERSION,
    LeaseOpStatus,
    RemoteLeaseEntry,
    RemoteLeaseRecord,
)
from orchestune.claim.ownership import new_claim_id
from orchestune.claim.remote_lease import (
    acquire_remote_lease,
    default_worker_id,
    list_remote_leases,
    release_remote_lease,
)
from orchestune.dependencies.assessment import (
    DependencyAssessment,
    DependencyState,
)
from orchestune.dependencies.policy import (
    DependencyPolicyView,
    StackDecision,
)
from orchestune.dependencies.resolution import (
    describe_unresolved_dependency,
)
from orchestune.dispatch.cycle.action_contracts import StackBase
from orchestune.dispatch.cycle.events import DeviationEvent, RecomputedDeviation
from orchestune.dispatch.execution_profiles import (
    ExecutionSelection,
    resolve_task_execution_selection,
)
from orchestune.dispatch.filters import (
    _candidate_conflicts_with_forced_serial_active,
    _filter_deviation_blocked_candidates,
    _is_serializing_active,
)
from orchestune.dispatch.launch.service import (
    _get_stack_eligible_tasks,
    _is_task_stack_eligible,
)
from orchestune.dispatch.locks import ExternalLockScanResult, describe_conflict
from orchestune.dispatch.phase.gc import (
    cycle_origin_available,
    has_origin_remote,
    record_push_leases,
    resolve_dispatch_repo_root,
)
from orchestune.dispatch.reporting.summary import (
    REASON_ACTOR_UNVERIFIED,
    REASON_DEPENDENCY,
    REASON_DEVIATION_BLOCKED,
    REASON_DUPLICATE_PR,
    REASON_EARLY_DEATH_BACKOFF,
    REASON_EXTERNAL_LOCK,
    REASON_FORCED_SERIAL,
    REASON_REVIEW_TIMEOUT_BACKOFF,
    REASON_USAGE_LIMIT_BACKOFF,
    REASON_USAGE_LIMIT_COOLDOWN,
    SkipRecord,
    ascii_safe,
)
from orchestune.dispatch.rules import CycleContext
from orchestune.dispatch.scoring import (
    SchedulingDecision,
    SchedulingResult,
    reconcile_decisions_with_launches,
)
from orchestune.execution_profiles import extract_target_name
from orchestune.infra.git_cli import RemoteRefReadError
from orchestune.labels import StatusLabel
from orchestune.ledger.run_state import RunState
from orchestune.task_metadata import TaskMetadata


@dataclass(frozen=True)
class SchedulingPhaseResult:
    """1サイクル分の選出結果。

    #660: 起動されたタスクだけでなく、全候補分の選定理由・rank・推定costを
    `decisions`として持ち帰り、cycle reportとイベントログから観測できるようにする。
    """

    selected: list[TaskMetadata]
    quota_slots_available: int
    decisions: list[SchedulingDecision]
    execution_selections: dict[int, ExecutionSelection] = field(default_factory=dict)
    # #787: 選定フェーズに到達する前に候補から外れたタスクと、その理由。
    # `decisions`は候補集合しか説明しないため、これが無いと運用者からは
    # 「一覧にも出てこないまま起動されない」タスクに見える。
    skips: list[SkipRecord] = field(default_factory=list)


def _filter_queued_candidates(
    ctx: CycleContext,
    lock_result: ExternalLockScanResult,
    view: DependencyPolicyView,
) -> tuple[list[TaskMetadata], list[TaskMetadata]]:
    newly_locked = {t.issue_number for t in lock_result.to_lock}
    queued_candidates: list[TaskMetadata] = [
        task
        for task in ctx.queued_tasks()
        if task.issue_number not in newly_locked
        and not ctx.is_prior_merge_held(task.issue_number)
    ]
    dependency_rejected: list[TaskMetadata] = [
        task
        for task in queued_candidates
        if (assessment := view.assess_dependencies(task.issue_number)) is None
        or bool(assessment.unresolved)
    ]
    rejected_numbers = {task.issue_number for task in dependency_rejected}
    queued_candidates = [
        task for task in queued_candidates if task.issue_number not in rejected_numbers
    ]
    return queued_candidates, dependency_rejected


def _skip_record(task: TaskMetadata, reason: str, detail: str = "") -> SkipRecord:
    return SkipRecord(
        issue_number=task.issue_number,
        subtask_id=task.subtask_id,
        reason=reason,
        detail=detail,
    )


def _dropped_tasks(
    before: list[TaskMetadata], after: list[TaskMetadata]
) -> list[TaskMetadata]:
    """フィルタ適用の前後差分。フィルタ関数自体は純粋なまま理由を取り出す。"""
    survivors = {task.issue_number for task in after}
    return [task for task in before if task.issue_number not in survivors]


def _conflict_detail(lock_result: ExternalLockScanResult, issue_number: int) -> str:
    conflicts = lock_result.conflicts.get(issue_number, ())
    if not conflicts:
        return ""
    head = describe_conflict(conflicts[0])
    return head if len(conflicts) == 1 else f"{head}, +{len(conflicts) - 1}"


def _external_lock_skips(
    ctx: CycleContext, lock_result: ExternalLockScanResult
) -> list[SkipRecord]:
    """新規ロックと、前サイクルから継続してロック中のタスクの双方を拾う。

    継続ロックは`to_lock`にも`issues.queued`にも現れないため、これが無いと
    「ずっと止まっているのに一覧に出ない」タスクが残る（#695の実例）。

    PR#789レビュー対応(Codex P2): 母集団は`issues.locked`ではなく現在の
    `conflicts`とする。ラベルを持つIssueを起点にすると、同じサイクルで
    ロックを外すタスク（`to_unlock`）や、終端状態のまま古いラベルが残って
    いるタスクまで「外部ロックで見送った候補」として報告してしまう。
    `to_lock`は必ず`conflicts`に含まれる（`scan_external_locks`参照）。
    """
    candidate_numbers = {
        task.issue_number
        for task in ctx.tasks()
        if StatusLabel.IN_PROGRESS not in task.status_labels
        and (
            StatusLabel.QUEUED in task.status_labels
            or StatusLabel.BLOCKED in task.status_labels
            or StatusLabel.EXTERNAL_LOCK in task.status_labels
        )
    }
    return [
        _skip_record(
            task, REASON_EXTERNAL_LOCK, _conflict_detail(lock_result, issue_number)
        )
        for issue_number in sorted(lock_result.conflicts)
        if (task := ctx.task(issue_number)) is not None
        and issue_number in candidate_numbers
        and StatusLabel.IN_PROGRESS not in task.status_labels
        and ctx.launch_fact(issue_number) is None
    ]


def _dependency_skips(
    blocked_tasks: tuple[TaskMetadata, ...],
    queued_dependency_rejected: Sequence[TaskMetadata],
    stack_eligible: Sequence[TaskMetadata],
    view: DependencyPolicyView,
) -> list[SkipRecord]:
    """Assessment/policyが拒否したqueued/blockedタスクの依存診断を記録する。

    PR#789レビュー対応(Codex P2): `status:blocked`は依存待ち以外の経路でも付く
    （base-branch-redの保留は`gc.completion`が、ブランチ名不正等の起動失敗は
    `launch`が付ける）。それらを一律に「依存タスク未完了」と報告すると、待って
    いる相手が空欄のまま診断を誤らせる。依存が全て解決済みなのに`status:blocked`
    が残っている状態自体は、consistency kernelの
    `status.blocked-with-resolved-dependencies`が扱う関心事である。
    """
    eligible = {task.issue_number for task in stack_eligible}
    skips = []
    for task in (*blocked_tasks, *queued_dependency_rejected):
        if task.issue_number in eligible:
            continue
        assessment = view.assess_dependencies(task.issue_number)
        decision = _is_task_stack_eligible(task, view)
        detail = _dependency_detail(task, assessment, decision)
        if detail is None:
            continue
        skips.append(_skip_record(task, REASON_DEPENDENCY, detail))
    return skips


def _unresolved_detail(assessment: DependencyAssessment) -> list[str]:
    details = []
    for dependency in assessment.unresolved:
        rendered = describe_unresolved_dependency(dependency)
        if rendered == dependency.raw:
            suffix = f" ({dependency.reason}"
            if dependency.candidates:
                suffix += ": " + ", ".join(
                    f"#{number}" for number in dependency.candidates
                )
            rendered += suffix + ")"
        details.append(rendered)
    return details


def _waiting_detail(assessment: DependencyAssessment) -> str | None:
    waiting = [
        f"#{dependency.issue_number}"
        for dependency in assessment.resolved
        if dependency.state is not DependencyState.COMPLETED
    ]
    waiting.extend(_unresolved_detail(assessment))
    return None if not waiting else f"waiting: {', '.join(waiting)}"


def _dependency_detail(
    task: TaskMetadata,
    assessment: DependencyAssessment | None,
    decision: StackDecision,
) -> str | None:
    if assessment is None:
        return f"dependency assessment unavailable: #{task.issue_number}"
    if (
        decision.blocking_issue_number not in (None, task.issue_number)
        and decision.reason
        and (
            decision.reason.startswith("grand-")
            or decision.reason == "branch-unavailable"
        )
    ):
        blocking = decision.blocking_issue_number
        if decision.reason == "grand-assessment-unavailable":
            nested = f"dependency assessment unavailable: #{blocking}"
        elif decision.reason.startswith("grand-") and decision.assessment is not None:
            nested = _waiting_detail(decision.assessment) or decision.reason
        elif decision.reason == "branch-unavailable":
            nested = "branch unavailable"
        else:
            # Defensive fallback for future policy reasons that identify a
            # nested blocker without attaching its assessment.
            nested = _waiting_detail(assessment) or decision.reason
        return f"dependency #{blocking}: {nested}"
    return _waiting_detail(assessment)


def _combine_candidate_sources(
    ctx: CycleContext,
    queued_candidates: Sequence[TaskMetadata],
    stack_eligible_tasks: Sequence[TaskMetadata],
    task_to_base_branch: dict[int, str],
) -> tuple[list[TaskMetadata], dict[int, str]]:
    """Prefer queued tasks on overlap and return the canonical sorted population."""
    queued_numbers = {task.issue_number for task in queued_candidates}
    candidate_numbers = queued_numbers | {
        task.issue_number for task in stack_eligible_tasks
    }
    candidates: list[TaskMetadata] = [
        task
        for issue_number in sorted(candidate_numbers)
        if (task := ctx.task(issue_number)) is not None
        and not ctx.is_prior_merge_held(issue_number)
    ]
    stack_bases = {
        issue_number: branch
        for issue_number, branch in task_to_base_branch.items()
        if issue_number not in queued_numbers
    }
    return candidates, stack_bases


def _determine_candidate_tasks(
    ctx: CycleContext,
    lock_result: ExternalLockScanResult,
) -> tuple[list[TaskMetadata], dict[int, str], list[SkipRecord]]:
    """起動候補タスクを、外部ロック・actor権限・スタッキング可否・重複起動・
    強制直列化の各観点で絞り込んで確定させる。

    #787: 各絞り込み段の前後差分から、落ちたタスクとその理由(`SkipRecord`)も
    併せて持ち帰る。フィルタ関数自体は純粋なまま保つ。
    """
    queued_candidates, queued_dependency_rejected = _filter_queued_candidates(
        ctx, lock_result, ctx
    )

    stack_eligible_tasks, task_to_base_branch = _get_stack_eligible_tasks(
        ctx.blocked_tasks(), ctx
    )
    skips = [
        *_external_lock_skips(ctx, lock_result),
        *_dependency_skips(
            ctx.blocked_tasks(),
            queued_dependency_rejected,
            stack_eligible_tasks,
            ctx,
        ),
    ]

    candidate_tasks, task_to_base_branch = _combine_candidate_sources(
        ctx, queued_candidates, stack_eligible_tasks, task_to_base_branch
    )
    skips.sort(key=lambda record: (record.issue_number, record.reason, record.detail))
    return candidate_tasks, task_to_base_branch, skips


_PRESELECTION_REASONS = {
    REASON_ACTOR_UNVERIFIED,
    REASON_EARLY_DEATH_BACKOFF,
    REASON_REVIEW_TIMEOUT_BACKOFF,
    REASON_USAGE_LIMIT_BACKOFF,
    REASON_USAGE_LIMIT_COOLDOWN,
    REASON_FORCED_SERIAL,
    REASON_DUPLICATE_PR,
}


_MAX_DETAIL_ITEMS = 3

_BACKOFF_RETRY_ATTRS = {
    REASON_EARLY_DEATH_BACKOFF: "early_death_retry_at",
    REASON_REVIEW_TIMEOUT_BACKOFF: "review_timeout_retry_at",
    REASON_USAGE_LIMIT_BACKOFF: "usage_limit_retry_at",
}


def _format_limited(items: Sequence[str], *, limit: int = _MAX_DETAIL_ITEMS) -> str:
    shown = ", ".join(items[:limit])
    return f"{shown}, +{len(items) - limit}" if len(items) > limit else shown


def _format_utc(timestamp: float) -> str:
    if not math.isfinite(timestamp) or timestamp <= 0:
        return ""
    try:
        return datetime.fromtimestamp(timestamp, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return ""


def _task_label(ctx: CycleContext, issue_number: int) -> str:
    task = ctx.task(issue_number)
    if task is not None and task.subtask_id:
        return f"#{issue_number} ({task.subtask_id})"
    return f"#{issue_number}"


def _run_state_of(ctx: CycleContext) -> RunState | None:
    state = getattr(ctx, "_completion_reservation_state", None)
    return state if isinstance(state, RunState) else None


def _duplicate_detail(ctx: CycleContext, issue_number: int) -> str:
    # A duplicate skip is authorized by this same verified resolution. Do not
    # rescan raw PRs just to enrich diagnostics: that would reintroduce unsafe
    # closed/fork/shape-only candidates as if they were operational duplicates.
    resolution = ctx.branch_resolution(issue_number)
    duplicate = None if resolution is None else resolution.pr
    return "" if duplicate is None else f"PR #{duplicate.number}"


def _forced_serial_detail(ctx: CycleContext, task: TaskMetadata) -> str:
    state = _run_state_of(ctx)
    if state is None:
        return "forced-serial active"
    blockers = sorted(
        {
            active.core.issue_number
            for active in state.active_worktrees.values()
            if _is_serializing_active(active)
            and _candidate_conflicts_with_forced_serial_active(
                task, active, ctx.task(active.core.issue_number), ctx
            )
        }
    )
    if not blockers:
        return "forced-serial active"
    labels = [_task_label(ctx, number) for number in blockers]
    return ascii_safe(f"serial: {_format_limited(labels)}")


def _actor_unverified_detail(ctx: CycleContext, issue_number: int) -> str:
    del ctx, issue_number
    return "status:queued actor unverified (required=triage+)"


def _backoff_detail(ctx: CycleContext, issue_number: int, reason: str) -> str:
    state = _run_state_of(ctx)
    attr = _BACKOFF_RETRY_ATTRS[reason]
    record = None if state is None else state.task_reclaim_counts.get(issue_number)
    retry_at = 0.0 if record is None else float(getattr(record, attr, 0.0))
    formatted = _format_utc(retry_at)
    return f"retry_at={formatted}" if formatted else "retry backoff active"


def _cooldown_detail(ctx: CycleContext) -> str:
    state = _run_state_of(ctx)
    target = (
        None if ctx.config is None else extract_target_name(ctx.config.dispatch_target)
    )
    if target and state is not None:
        formatted = _format_utc(state.usage_limit_cooldowns.get(target, 0.0))
        if formatted:
            return ascii_safe(f"target={target}, until={formatted}")
        return ascii_safe(f"target={target}")
    if target:
        return ascii_safe(f"target={target}")
    if state is not None and state.usage_limit_cooldowns:
        parts = [
            f"{name} (until={iso})" if (iso := _format_utc(until)) else name
            for name, until in sorted(state.usage_limit_cooldowns.items())
        ]
        return ascii_safe(f"cooldown: {_format_limited(parts)}")
    return "usage-limit cooldown active"


def _selection_skip_detail(
    ctx: CycleContext, task: TaskMetadata, decision: SchedulingDecision
) -> str:
    if decision.detail:
        return ascii_safe(decision.detail)
    reason = decision.reason
    if reason == REASON_DUPLICATE_PR:
        return _duplicate_detail(ctx, decision.issue_number)
    if reason == REASON_FORCED_SERIAL:
        return _forced_serial_detail(ctx, task)
    if reason == REASON_ACTOR_UNVERIFIED:
        return _actor_unverified_detail(ctx, decision.issue_number)
    if reason in _BACKOFF_RETRY_ATTRS:
        return _backoff_detail(ctx, decision.issue_number, reason)
    if reason == REASON_USAGE_LIMIT_COOLDOWN:
        return _cooldown_detail(ctx)
    return ""


def _collect_selection_skips(
    ctx: CycleContext,
    candidate_tasks: list[TaskMetadata],
    scheduling: SchedulingResult,
    skips: list[SkipRecord],
) -> list[SchedulingDecision]:
    tasks_by_issue = {task.issue_number: task for task in candidate_tasks}
    for decision in scheduling.decisions:
        if decision.reason not in _PRESELECTION_REASONS:
            continue
        task = tasks_by_issue[decision.issue_number]
        detail = _selection_skip_detail(ctx, task, decision)
        skips.append(_skip_record(task, decision.reason, detail))
    return [
        decision
        for decision in scheduling.decisions
        if decision.reason not in _PRESELECTION_REASONS
    ]


def _deviation_detail(
    ctx: CycleContext,
    task: TaskMetadata,
    deviation_events: list[DeviationEvent],
    issue_number_by_subtask_id: dict[str, int],
) -> str:
    sources: dict[int, set[str]] = {}
    for event in deviation_events:
        if not isinstance(event, RecomputedDeviation):
            continue
        matching = [
            conflict
            for conflict in event.conflicts
            if issue_number_by_subtask_id.get(conflict.blocked_subtask_id)
            == task.issue_number
        ]
        if not matching:
            continue
        files = sources.setdefault(event.issue_number, set())
        if event.deviated_files:
            files.update(event.deviated_files)
        else:
            for conflict in matching:
                files.update(conflict.resources)
    if not sources:
        return "footprint deviation"
    parts = []
    for source_issue in sorted(sources):
        label = _task_label(ctx, source_issue)
        sorted_files = sorted(sources[source_issue])
        if sorted_files:
            parts.append(f"{label} [{_format_limited(sorted_files)}]")
        else:
            parts.append(label)
    return ascii_safe(_format_limited(parts))


def _filter_deviated_candidates(
    ctx: CycleContext,
    candidates: list[TaskMetadata],
    deviation_events: list[DeviationEvent],
    skips: list[SkipRecord],
) -> list[TaskMetadata]:
    issue_number_by_subtask_id = {
        task.subtask_id: task.issue_number for task in ctx.tasks() if task.subtask_id
    }
    undeviated = _filter_deviation_blocked_candidates(
        candidates,
        deviation_events,
        issue_number_by_subtask_id,
    )
    skips.extend(
        _skip_record(
            task,
            REASON_DEVIATION_BLOCKED,
            _deviation_detail(ctx, task, deviation_events, issue_number_by_subtask_id),
        )
        for task in _dropped_tasks(candidates, undeviated)
    )
    return undeviated


def _read_remote_leases_safe(
    repo_root: Path,
    *,
    origin_available: bool | None = None,
) -> tuple[tuple[RemoteLeaseEntry, ...], str | None]:
    has_origin = (
        has_origin_remote(repo_root) if origin_available is None else origin_available
    )
    if not has_origin:
        return (), None
    try:
        return list_remote_leases(repo_root), None
    except RemoteRefReadError as exc:
        return (), str(exc)


def _filter_distributed_conflicts(
    ctx: CycleContext,
    candidates: list[TaskMetadata],
    skips: list[SkipRecord],
    *,
    origin_available: bool | None = None,
) -> tuple[list[TaskMetadata], str | None]:
    repo_root = resolve_dispatch_repo_root(ctx.config.run_state_path)
    remote_leases, read_err = _read_remote_leases_safe(
        repo_root, origin_available=origin_available
    )
    if read_err is not None:
        return [], read_err
    run_state = getattr(ctx, "_completion_reservation_state", RunState())
    in_progress_tasks = tuple(
        t for t in ctx.tasks() if StatusLabel.IN_PROGRESS in t.status_labels
    )
    snapshot = collect_distributed_occupancies(
        run_state=run_state,
        remote_leases=remote_leases,
        in_progress_tasks=in_progress_tasks,
    )
    ignore_patterns = tuple(getattr(ctx.config, "dag_ignore_patterns", ()))
    kept: list[TaskMetadata] = []
    for task in candidates:
        conflicts = find_distributed_conflicts(
            task,
            snapshot,
            candidate_owner_kind=OwnerKind.DISPATCH.value,
            ignore_issue_numbers=frozenset({task.issue_number}),
            ignore_patterns=ignore_patterns,
        )
        if conflicts:
            detail = ", ".join(f"#{c.issue_number}" for c in conflicts[:3])
            skips.append(_skip_record(task, "footprint_conflict", detail))
            continue
        kept.append(task)
    return kept, None


def _acquire_push_leases(
    ctx: CycleContext,
    selected: Sequence[TaskMetadata],
    skips: list[SkipRecord],
    *,
    origin_available: bool | None = None,
) -> tuple[list[TaskMetadata], dict[int, str]]:
    repo_root = resolve_dispatch_repo_root(ctx.config.run_state_path)
    has_origin = (
        has_origin_remote(repo_root) if origin_available is None else origin_available
    )
    if not has_origin:
        return list(selected), {}
    ttl = ctx.config.remote_lease_ttl_seconds
    now = datetime.now(UTC)
    acquired_claims: dict[int, str] = {}
    launch_ready: list[TaskMetadata] = []
    for task in selected:
        claim_id = _try_acquire_push_lease(repo_root, task, ctx, now, ttl, skips)
        if claim_id is not None:
            acquired_claims[task.issue_number] = claim_id
            launch_ready.append(task)
    return launch_ready, acquired_claims


def _try_acquire_push_lease(
    repo_root: Path,
    task: TaskMetadata,
    ctx: CycleContext,
    now: datetime,
    ttl: int,
    skips: list[SkipRecord],
) -> str | None:
    claim_id = new_claim_id()
    parent_num = getattr(task, "parent_number", ctx.config.parent_issue_number)
    worker_id = default_worker_id()
    gres = admit_push_lease_if_enabled(
        repo_root, task, parent_num, claim_id, worker_id, ctx.config.max_concurrent
    )
    if gres is not None and not gres.ok:
        skips.append(_skip_record(task, "global_reservation_denied", gres.reason))
        return None
    rec = RemoteLeaseRecord(
        schema_version=LEASE_SCHEMA_VERSION,
        issue_number=task.issue_number,
        parent_issue_number=parent_num,
        owner_kind=OwnerKind.DISPATCH.value,
        claim_id=claim_id,
        worker_id=worker_id,
        footprint=tuple(task.footprint),
        shared_contract=task.shared_contract,
        acquired_at=now.isoformat().replace("+00:00", "Z"),
        expires_at=(now + timedelta(seconds=ttl)).isoformat().replace("+00:00", "Z"),
    )
    res = acquire_remote_lease(repo_root, rec)
    if res.status is LeaseOpStatus.CONFLICT:
        rollback_reservation_if_enabled(
            repo_root, gres, reason="push_remote_lease_conflict"
        )
        skips.append(_skip_record(task, "remote_lease_conflict", "remote lease held"))
        return None
    if res.status is not LeaseOpStatus.ACQUIRED:
        rollback_reservation_if_enabled(
            repo_root, gres, reason="push_remote_lease_error"
        )
        skips.append(_skip_record(task, "remote_lease_error", res.detail))
        return None
    return claim_id


def _release_unlaunched_leases(
    repo_root: Path,
    acquired_claims: dict[int, str],
    retained_ids: set[int],
) -> None:
    for issue_num, claim_id in acquired_claims.items():
        if issue_num not in retained_ids:
            release_remote_lease(repo_root, issue_number=issue_num, claim_id=claim_id)
            release_global_reservation_for_claim_if_enabled(
                repo_root,
                issue_num,
                claim_id,
                reason="push_launch_unlaunched",
                cancel_unlaunched=True,
            )


def _emit_dry_run_progress(ctx: CycleContext, selected: Sequence[TaskMetadata]) -> None:
    for task in selected:
        ctx.config.progress.emit("task_launch", "planned", task_issue=task.issue_number)
        ctx.config.progress.emit(
            "task_launch", "skipped", task_issue=task.issue_number, reason="dry_run"
        )


_MAX_BACKFILL_ROUNDS = 2
_UNKNOWN_LAUNCH_FAILURE_REASONS = frozenset(
    {
        "provider outcome unknown",
        "launch procedure failed; outcome unconfirmed",
        "launch occurred; persistence or label update failed",
    }
)


def _active_issue_ids(ctx: CycleContext) -> set[int]:
    run_state = getattr(ctx, "_completion_reservation_state", None)
    if run_state is None:
        return set()
    return {wt.core.issue_number for wt in run_state.active_worktrees.values()}


def _is_backfill_eligible_failure(
    issue_number: int,
    failure_reasons: Mapping[int, str],
    active_ids: set[int],
) -> bool:
    if issue_number in active_ids:
        return False
    return failure_reasons.get(issue_number, "") not in _UNKNOWN_LAUNCH_FAILURE_REASONS


def _finalize_push_leases(
    ctx: CycleContext,
    acquired_claims: dict[int, str],
    selected: Sequence[TaskMetadata],
) -> None:
    if not acquired_claims:
        return
    retained_ids = {t.issue_number for t in selected} | _active_issue_ids(ctx)
    _release_unlaunched_leases(
        resolve_dispatch_repo_root(ctx.config.run_state_path),
        acquired_claims,
        retained_ids,
    )
    retained_claims = {
        num: cid for num, cid in acquired_claims.items() if num in retained_ids
    }
    record_push_leases(ctx.config.run_state_path, retained_claims)


def _stack_bases(task_to_base_branch: Mapping[int, str]) -> tuple[StackBase, ...]:
    return tuple(
        StackBase(issue_number, branch)
        for issue_number, branch in sorted(task_to_base_branch.items())
    )


def _merge_backfill_decisions(
    decisions: list[SchedulingDecision] | None,
    next_decisions: Sequence[SchedulingDecision],
    batch_ids: set[int],
) -> None:
    if decisions is None or not batch_ids:
        return
    by_issue = {
        d.issue_number: d for d in next_decisions if d.issue_number in batch_ids
    }
    if not by_issue:
        return
    for idx, existing in enumerate(decisions):
        if existing.issue_number in by_issue:
            decisions[idx] = by_issue.pop(existing.issue_number)
    decisions.extend(by_issue.values())


@dataclass(frozen=True, slots=True)
class _BackfillScope:
    ctx: CycleContext
    candidate_tasks: Sequence[TaskMetadata]
    skips: list[SkipRecord]
    decisions: list[SchedulingDecision] | None
    origin_available: bool | None = None


def _next_backfill_batch(
    scope: _BackfillScope,
    attempted_issues: set[int],
    vacated: int,
) -> list[TaskMetadata]:
    remaining = [
        t for t in scope.candidate_tasks if t.issue_number not in attempted_issues
    ]
    if not remaining:
        return []
    filtered, read_err = _filter_distributed_conflicts(
        scope.ctx, remaining, scope.skips, origin_available=scope.origin_available
    )
    if read_err is not None or not filtered:
        return []
    next_scheduling = scope.ctx.select_tasks(tuple(filtered))
    batch = list(next_scheduling.selected)[:vacated]
    _merge_backfill_decisions(
        scope.decisions, next_scheduling.decisions, {t.issue_number for t in batch}
    )
    return batch


def _launch_with_held_reservations(
    ctx: CycleContext,
    lease_ready: list[TaskMetadata],
    acquired: dict[int, str],
    stack_bases: tuple[StackBase, ...],
    candidate_tasks: list[TaskMetadata],
    skips: list[SkipRecord],
) -> tuple[TaskMetadata, ...]:
    repo_root = resolve_dispatch_repo_root(ctx.config.run_state_path)
    checked = filter_reconciled_push_tasks(
        repo_root, lease_ready, acquired, skips, skip_factory=_skip_record
    )
    with global_reservations_held_for_issues(acquired):
        return ctx.launch_tasks(tuple(checked), stack_bases, tuple(candidate_tasks))


def _execute_scheduling_launches(
    ctx: CycleContext,
    scheduling: SchedulingResult,
    task_to_base_branch: dict[int, str],
    candidate_tasks: list[TaskMetadata],
    skips: list[SkipRecord],
    *,
    origin_available: bool | None = None,
    decisions: list[SchedulingDecision] | None = None,
) -> tuple[list[TaskMetadata], dict[int, str], Mapping[int, str] | None]:
    stack_bases = _stack_bases(task_to_base_branch)
    if not ctx.config.apply:
        _emit_dry_run_progress(ctx, list(scheduling.selected))
        res = ctx.launch_tasks(
            tuple(scheduling.selected), stack_bases, tuple(candidate_tasks)
        )
        return list(res), {}, getattr(res, "failure_reasons", None)

    attempted_issues: set[int] = set()
    all_selected: list[TaskMetadata] = []
    all_acquired: dict[int, str] = {}
    all_failure_reasons: dict[int, str] = {}
    scope = _BackfillScope(ctx, candidate_tasks, skips, decisions, origin_available)
    batch = list(scheduling.selected)
    for round_idx in range(_MAX_BACKFILL_ROUNDS + 1):
        if not batch and round_idx > 0:
            break
        attempted_issues.update(t.issue_number for t in batch)
        lease_ready = batch
        acquired: dict[int, str] = {}
        if batch:
            lease_ready, acquired = _acquire_push_leases(
                ctx, batch, skips, origin_available=origin_available
            )
            all_acquired.update(acquired)
        res = _launch_with_held_reservations(
            ctx, lease_ready, acquired, stack_bases, candidate_tasks, skips
        )
        all_selected.extend(res)
        batch_failures = getattr(res, "failure_reasons", None) or {}
        all_failure_reasons.update(batch_failures)
        vacated = _count_vacated_slots(
            batch, lease_ready, list(res), skips, batch_failures, _active_issue_ids(ctx)
        )
        if vacated <= 0 or round_idx >= _MAX_BACKFILL_ROUNDS:
            break
        batch = _next_backfill_batch(scope, attempted_issues, vacated)
        if not batch:
            break
    _finalize_push_leases(ctx, all_acquired, all_selected)
    return all_selected, all_acquired, all_failure_reasons


def _count_vacated_slots(
    batch: Sequence[TaskMetadata],
    lease_ready: Sequence[TaskMetadata],
    launched: Sequence[TaskMetadata],
    skips: Sequence[SkipRecord],
    failure_reasons: Mapping[int, str],
    active_ids: set[int],
) -> int:
    ready_ids = {t.issue_number for t in lease_ready}
    launched_ids = {t.issue_number for t in launched}
    conflict_ids = {
        s.issue_number for s in skips if s.reason == "remote_lease_conflict"
    }
    lease_vacated = sum(
        1
        for t in batch
        if t.issue_number not in ready_ids and t.issue_number in conflict_ids
    )
    launch_vacated = sum(
        1
        for t in lease_ready
        if t.issue_number not in launched_ids
        and _is_backfill_eligible_failure(t.issue_number, failure_reasons, active_ids)
    )
    return lease_vacated + launch_vacated


def run_scheduling_phase(
    ctx: CycleContext,
    lock_result: ExternalLockScanResult,
    deviation_events: list[DeviationEvent],
) -> SchedulingPhaseResult:
    """起動候補の確定からクオータ判定・実起動までの一連を行う。"""
    if ctx.config.integrate_only:
        skips = [
            _skip_record(t, "integrate_only", "integrate_only=true")
            for t in ctx.queued_tasks()
        ]
        return SchedulingPhaseResult([], 0, [], skips=skips)
    candidate_tasks, task_to_base_branch, skips = _determine_candidate_tasks(
        ctx, lock_result
    )
    candidate_tasks = _filter_deviated_candidates(
        ctx, candidate_tasks, deviation_events, skips
    )
    origin_available = cycle_origin_available(
        resolve_dispatch_repo_root(ctx.config.run_state_path),
        ctx.cache if isinstance(ctx, CycleContext) else None,
        has_origin_remote,
    )
    candidate_tasks, read_err = _filter_distributed_conflicts(
        ctx, candidate_tasks, skips, origin_available=origin_available
    )
    if read_err is not None:
        return SchedulingPhaseResult([], 0, [], skips=skips)
    scheduling = ctx.select_tasks(tuple(candidate_tasks))
    decisions = _collect_selection_skips(ctx, candidate_tasks, scheduling, skips)
    slots = scheduling.quota_slots_available or 0
    if (
        scheduling.quota_slots_available is not None
        and scheduling.quota_slots_available <= 0
    ):
        scheduling = SchedulingResult(
            [], scheduling.decisions, scheduling.quota_slots_available
        )
    selected, _, failure_reasons = _execute_scheduling_launches(
        ctx,
        scheduling,
        task_to_base_branch,
        candidate_tasks,
        skips,
        origin_available=origin_available,
        decisions=decisions,
    )
    return _build_scheduling_phase_result(
        ctx, selected, slots, decisions, failure_reasons, skips
    )


def _build_scheduling_phase_result(
    ctx: CycleContext,
    selected: list[TaskMetadata],
    slots: int,
    decisions: list[SchedulingDecision],
    failure_reasons: Mapping[int, str] | None,
    skips: list[SkipRecord],
) -> SchedulingPhaseResult:
    execution_selections = {
        task.issue_number: resolve_task_execution_selection(task, ctx.config)
        for task in selected
    }
    return SchedulingPhaseResult(
        selected=selected,
        quota_slots_available=slots,
        decisions=reconcile_decisions_with_launches(
            decisions, selected, failure_reasons=failure_reasons
        ),
        execution_selections=execution_selections,
        skips=sorted(skips, key=lambda r: (r.issue_number, r.reason, r.detail)),
    )
