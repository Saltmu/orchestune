"""起動候補の選定（スタック可否判定・重複起動防止）と、選出タスクの実起動。"""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Generic, TypeVar

from orchestune.branch_naming import (
    build_task_branch_name,
    default_task_branch_prefix,
)
from orchestune.claim.adopt_pr import duplicate_marker
from orchestune.claim.contracts import (
    ClaimConflictReason,
    ClaimFailureReason,
    ClaimOutcome,
    ClaimRequest,
    ClaimStage,
    OwnerKind,
)
from orchestune.context.compose import compose_for_dispatch
from orchestune.dependencies.policy import (
    DependencyPolicyView,
    StackDecision,
    decide_stack_target,
)
from orchestune.dispatch.cost_model import CostModel, build_cost_model
from orchestune.dispatch.cycle.action_contracts import CycleQueries
from orchestune.dispatch.execution_profiles import (
    ExecutionSelection,
    resolve_task_execution_selection,
)
from orchestune.dispatch.launch.attempts import (
    LaunchOutcomeUnknown,
    prepare_journaled_target,
)
from orchestune.dispatch.launch.state import (
    build_launch_record,
    launch_info_with_selection,
    launch_info_with_token_estimate,
    with_launch,
    with_launch_phase,
)
from orchestune.dispatch.recovery.counters import launch_with_recovery_counters
from orchestune.dispatch.worktree import LaunchResult, _launch_on_prepared_worktree
from orchestune.execution_profiles import extract_target_name
from orchestune.infra.git_cli import run_git
from orchestune.issue_parsing import (
    backfill_launch_history,
    launch_history_from_body,
    launch_history_in_window,
)
from orchestune.labels import StatusLabel
from orchestune.ledger.active_records import (
    ActiveCompletionJournal,
    ActiveWorktreeCore,
    LaunchInfo,
)
from orchestune.ledger.escalation import apply_human_review_escalation
from orchestune.ledger.run_state import (
    ActiveWorktree,
    CompletedWorktree,
    RunState,
    load_run_state,
    save_run_state,
    usage_limit_wait,
)
from orchestune.ledger.status_labels import transition_status_label
from orchestune.models import IssueRecord, PrRecord
from orchestune.task_branch_resolution import BranchCapability
from orchestune.task_metadata import TaskMetadata

if TYPE_CHECKING:
    from orchestune.dispatch.config.model import DispatcherConfig
    from orchestune.dispatch.targets import DispatchTarget


LaunchCommitted = Callable[[ActiveWorktree], None]
TTask = TypeVar("TTask", bound=TaskMetadata)

# #943: `orchestune.claim.service`はL3（`dispatch.launch.service`はL2）のため、この
# モジュールは`claim_task`を直接importしない（`tests/test_architecture.py`の
# レイヤー境界を参照）。呼び出し元のL3層（`orchestune.dispatch.cycle.actions`）
# が`claim_task`を束縛した`ClaimFn`をDIで渡す。第2引数は`plan.base_branch_for_launch`
# 由来のdefault_base。
ClaimFn = Callable[[ClaimRequest, str], ClaimOutcome]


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
        if not task.subtask_id:
            continue
        if StatusLabel.IN_PROGRESS in task.status_labels:
            continue
        decision = _is_task_stack_eligible(task, view)
        if decision.target is None:
            continue
        stack_eligible_tasks.append(task)
        task_to_base_branch[task.issue_number] = decision.target.branch

    return stack_eligible_tasks, task_to_base_branch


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


def _decide_duplicate_candidates(
    candidate_tasks: Sequence[TTask],
    view: CycleQueries,
    completed_worktrees: list[CompletedWorktree] | None = None,
) -> list[DuplicateCandidateDecision[TTask]]:
    completed = completed_worktrees or []
    completed_issues = {cw.issue_number for cw in completed}
    prs_by_task = [
        (task, _find_existing_pr_for_task(task, view)) for task in candidate_tasks
    ]
    missing_refs = list(
        dict.fromkeys(
            f"refs/heads/{pr.head_ref}"
            for task, pr in prs_by_task
            if pr is not None
            and not pr.head_sha
            and task.issue_number in completed_issues
        )
    )
    refs_map, refs_failed = _fetch_remote_head_shas(missing_refs)
    decisions = []
    for task, existing_pr in prs_by_task:
        is_duplicate = False
        if existing_pr is not None:
            is_duplicate = _is_pr_duplicate_update(
                existing_pr,
                task,
                completed,
                remote_refs=refs_map,
                remote_refs_failed=refs_failed,
            )
        decisions.append(
            DuplicateCandidateDecision(
                task=task, is_duplicate=is_duplicate, existing_pr=existing_pr
            )
        )
    return decisions


def _apply_duplicate_skip(
    decisions: Sequence[DuplicateCandidateDecision[TTask]],
    config: DispatcherConfig,
) -> list[TTask]:
    """decide層が判定した重複候補をstatus:blocked-human-reviewへ遷移させ、
    重複でないタスクのみを起動候補として返す。"""
    valid_candidate_tasks = []
    for decision in decisions:
        task = decision.task
        if decision.is_duplicate and decision.existing_pr:
            existing_pr = decision.existing_pr
            message = (
                f"{duplicate_marker(existing_pr)}\n"
                f"重複起動防止: Issue #{task.issue_number} に open PR #{existing_pr.number} "
                f"(branch `{existing_pr.head_ref}`, head `{existing_pr.head_sha or 'unknown'}`) が存在します。\n"
                "旧実行の停止、PR の所有権、ローカル CI と HEAD に対するレビュー証跡は再確認が必要です。\n"
                f"条件を確認後 `orchestune agent claim {task.issue_number} --apply --adopt-pr {existing_pr.number}` → "
                "`./scripts/local-ci.sh` → "
                f"`orchestune agent complete --apply --issue {task.issue_number} --pr {existing_pr.number} "
                "--result done --reviewer <bot> --review-reply <file>`。\n"
                "手動マージは Layer-1 ゲートを通らない代替手段です。"
            )
            print(message, file=sys.stderr)
            if config.apply:
                apply_human_review_escalation(
                    task.issue_number,
                    task.status_labels,
                    message,
                    forge=config.resolved_forge,
                )
        else:
            valid_candidate_tasks.append(task)
    return valid_candidate_tasks


@dataclass
class TaskLaunchPlan(Generic[TTask]):
    task: TTask
    branch_name: str
    base_branch_for_launch: str | None
    base_branch_for_state: str
    execution_selection: ExecutionSelection | None = None
    # #2065: 起動計画で解決したタスクブランチの prefix。claim 側が実際に
    # 作成するブランチを計画・ジャーナルと一致させるため ClaimRequest へ渡す。
    branch_prefix: str | None = None


def _decide_yaml_error_tasks(candidate_tasks: Sequence[TTask]) -> list[TTask]:
    """YAMLパースに失敗しているタスクを判定する（副作用なし）。"""
    return [task for task in candidate_tasks if task.yaml_error]


def _apply_yaml_error_blocking(
    yaml_error_tasks: Sequence[TaskMetadata], config: DispatcherConfig
) -> None:
    for task in yaml_error_tasks:
        transition_status_label(
            config.resolved_forge,
            task.issue_number,
            StatusLabel.BLOCKED,
            (StatusLabel.QUEUED,),
        )
        config.resolved_forge.add_comment(
            task.issue_number,
            "YAMLのパースに失敗したため、タスクをブロックしました。フォーマットを確認してください。",
        )


def _decide_invalid_footprint_tasks(candidate_tasks: Sequence[TTask]) -> list[TTask]:
    """Footprint値が不正なタスクを判定する（副作用なし）。"""
    return [
        task for task in candidate_tasks if task.footprint_error and not task.yaml_error
    ]


def _apply_invalid_footprint_blocking(
    invalid_footprint_tasks: Sequence[TaskMetadata], config: DispatcherConfig
) -> None:
    for task in invalid_footprint_tasks:
        transition_status_label(
            config.resolved_forge,
            task.issue_number,
            StatusLabel.BLOCKED_HUMAN_REVIEW,
            (StatusLabel.QUEUED,),
        )
        detail = f": {task.footprint_error}" if task.footprint_error else ""
        config.resolved_forge.add_comment(
            task.issue_number,
            f"footprint が不正なため、タスクを人間のレビュー待ちにしました{detail}。Issue 本文の footprint を修正してください。",
        )


def _decide_task_launch_plan(
    selected: Sequence[TTask],
    task_to_base_branch: dict[int, str],
    config: DispatcherConfig,
) -> list[TaskLaunchPlan[TTask]]:
    """選出されたタスクごとに、起動時のブランチ名・ベースブランチを決定する（副作用なし）。"""
    plans = []
    for task in selected:
        # #943レビュー対応(Codex P2): subtask_idが未指定/空の場合、
        # `build_task_branch_name`自体の既定フォールバックは`"task"`だが、
        # claim_task側の`orchestune.claim.preflight.resolve_claim_subtask_id`は
        # `f"task-{issue_number}"`にフォールバックする。両者が食い違うと、
        # dispatchの計画・重複PR検出・launch-attempt journalが想定する
        # ブランチ名と、claim_task経由で実際に起動されるブランチ名が
        # 一致しなくなる（二重起動やjournal不整合の原因になる）。claimと
        # 同じフォールバックへ揃える。
        subtask_id = task.subtask_id or f"task-{task.issue_number}"
        # #2065: 既定プレフィックスは`task/`。`cloud-routine`ターゲット時のみ、
        # ルーチン側のデフォルトpush制限（`claude/`のみ許可）に合わせて
        # `default_task_branch_prefix`が`claude/`へフォールバックする。
        # prefixは計画に保持し、claimへも渡す（計画だけ変えてもclaimが
        # 既定prefixでブランチを作るため、実際に起動されるブランチが
        # 計画・ジャーナルと食い違ってしまう）。
        branch_prefix = default_task_branch_prefix(
            extract_target_name(config.dispatch_target)
        )
        branch_name = build_task_branch_name(
            task.issue_number,
            subtask_id,
            prefix=branch_prefix,
        )
        base_branch = task_to_base_branch.get(task.issue_number)
        if base_branch is None:
            base_branch_for_launch = f"parent/issue-{config.parent_issue_number}"
            base_branch_for_state = base_branch_for_launch
        else:
            base_branch_for_launch = base_branch
            base_branch_for_state = base_branch

        execution_selection = resolve_task_execution_selection(task, config)

        plans.append(
            TaskLaunchPlan(
                task=task,
                branch_name=branch_name,
                base_branch_for_launch=base_branch_for_launch,
                base_branch_for_state=base_branch_for_state,
                execution_selection=execution_selection,
                branch_prefix=branch_prefix,
            )
        )
    return plans


def _persist_launch_history(now: float, config: DispatcherConfig) -> None:
    """#514: 今回の起動タイムスタンプを親Issue本文へ起動前に追記する（スロット予約）。"""
    issue = config.resolved_forge.get_issue(config.parent_issue_number)
    if issue is None:
        return
    merged = launch_history_in_window(
        launch_history_from_body(issue.body), now, config.window_seconds
    )
    merged.append(now)
    patched_body = backfill_launch_history(issue.body, sorted(merged))
    if patched_body is not None:
        config.resolved_forge.update_issue_body(
            config.parent_issue_number, patched_body
        )


def _release_launch_reservation(now: float, config: DispatcherConfig) -> None:
    """#519: _persist_launch_historyで確保した予約を1件分解放する。"""
    try:
        issue = config.resolved_forge.get_issue(config.parent_issue_number)
        if issue is None:
            return
        remaining = launch_history_from_body(issue.body)
        if now not in remaining:
            return
        remaining.remove(now)
        patched_body = backfill_launch_history(issue.body, sorted(remaining))
        if patched_body is not None:
            config.resolved_forge.update_issue_body(
                config.parent_issue_number, patched_body
            )
    except Exception as e:  # noqa: BLE001 - boundary: Git/Forge and launch-state persistence failures preserve the safe launch decision
        print(
            f"Warning: failed to release the launch reservation in parent issue "
            f"#{config.parent_issue_number}: {e}",
            file=sys.stderr,
        )


@contextmanager
def _launch_reservation(
    now: float, config: DispatcherConfig, issue_number: int | None = None
) -> Iterator[Callable[[], None] | None]:
    try:
        _persist_launch_history(now, config)
    except Exception as e:  # noqa: BLE001 - boundary: Git/Forge and launch-state persistence failures preserve the safe launch decision
        target = f"issue #{issue_number}" if issue_number is not None else "task"
        print(
            f"Warning: skipping launch of {target}: failed to "
            f"reserve a launch slot in parent issue "
            f"#{config.parent_issue_number}: {e}",
            file=sys.stderr,
        )
        yield None
        return

    committed = False

    def commit() -> None:
        nonlocal committed
        committed = True

    try:
        yield commit
    finally:
        if not committed:
            _release_launch_reservation(now, config)


def _persist_launch_history_batch(
    now: float, count: int, config: DispatcherConfig
) -> None:
    if count <= 0:
        return
    issue = config.resolved_forge.get_issue(config.parent_issue_number)
    if issue is None:
        return
    merged = launch_history_in_window(
        launch_history_from_body(issue.body), now, config.window_seconds
    )
    merged.extend([now] * count)
    patched_body = backfill_launch_history(issue.body, sorted(merged))
    if patched_body is not None:
        config.resolved_forge.update_issue_body(
            config.parent_issue_number, patched_body
        )


def _release_launch_reservations_batch(
    now: float, count: int, config: DispatcherConfig
) -> None:
    if count <= 0:
        return
    try:
        issue = config.resolved_forge.get_issue(config.parent_issue_number)
        if issue is None:
            return
        remaining = launch_history_from_body(issue.body)
        removed = 0
        while removed < count and now in remaining:
            remaining.remove(now)
            removed += 1
        if removed == 0:
            return
        patched_body = backfill_launch_history(issue.body, sorted(remaining))
        if patched_body is not None:
            config.resolved_forge.update_issue_body(
                config.parent_issue_number, patched_body
            )
    except Exception as e:  # noqa: BLE001 - boundary: Git/Forge and launch-state persistence failures preserve the safe launch decision
        print(
            f"Warning: failed to release the launch reservation in parent issue "
            f"#{config.parent_issue_number}: {e}",
            file=sys.stderr,
        )


@contextmanager
def _batch_launch_reservations(
    now: float, count: int, config: DispatcherConfig
) -> Iterator[Callable[[], None] | None]:
    try:
        _persist_launch_history_batch(now, count, config)
    except Exception as e:  # noqa: BLE001 - boundary: Git/Forge and launch-state persistence failures preserve the safe launch decision
        print(
            f"Warning: skipping batch launch: failed to reserve {count} launch "
            f"slot(s) in parent issue #{config.parent_issue_number}: {e}",
            file=sys.stderr,
        )
        yield None
        return

    committed_count = 0

    def commit_one() -> None:
        nonlocal committed_count
        committed_count += 1

    try:
        yield commit_one
    finally:
        uncommitted = count - committed_count
        if uncommitted > 0:
            _release_launch_reservations_batch(now, uncommitted, config)


def _handle_launch_failure(
    task: TaskMetadata, launch, config: DispatcherConfig
) -> None:
    # #943レビュー対応(Codex P1): `launch.claim_id`が設定されているのは
    # claim_task自身が成功し（既に`status:in-progress`へ遷移済み）、その後の
    # 実際のagent起動が失敗したケースのみ（claim失敗時のLaunchResultは
    # `claim_id`を設定しない）。`task.status_labels`はclaim実行前のstale
    # スナップショットのため、IN_PROGRESSを含まない——ここで除去対象へ
    # 明示的に加えないと、失敗後の遷移がIN_PROGRESSを剥がさず、
    # `status:in-progress`と`status:blocked`が同時に付いた矛盾状態のまま
    # 残ってしまう。
    stale_labels = (
        (*task.status_labels, StatusLabel.IN_PROGRESS)
        if launch.claim_id is not None
        else task.status_labels
    )
    old_labels = tuple(
        label
        for label in (StatusLabel.QUEUED, StatusLabel.BLOCKED, StatusLabel.IN_PROGRESS)
        if label in stale_labels
    )
    if launch.validation_error:
        transition_status_label(
            config.resolved_forge,
            task.issue_number,
            StatusLabel.BLOCKED_HUMAN_REVIEW,
            old_labels,
        )
        config.resolved_forge.add_comment(
            task.issue_number,
            f"ブランチ名、subtask_id、またはfootprintが不正なため、タスクをブロックしました (`status:blocked-human-review`)。\n"
            f"エラー内容:\n```\n{launch.error_message}\n```",
        )
    else:
        transition_status_label(
            config.resolved_forge,
            task.issue_number,
            StatusLabel.BLOCKED,
            old_labels,
        )
        config.resolved_forge.add_comment(
            task.issue_number,
            f"Git worktreeの作成またはエージェントの起動に失敗しました。\n"
            f"エラー内容:\n```\n{launch.error_message}\n```",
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


def _launch_attribution(launch) -> tuple[str | None, str | None, int | None]:
    """#1270: target-supplied attribution, normalized so it can never fail the record.

    The process is already running when this is recorded; a malformed value from a
    custom target must degrade to "attribution unknown" rather than raise.
    """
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


def _build_active_worktree_from_launch(
    task: TaskMetadata,
    plan: TaskLaunchPlan,
    launch,
    run_state: RunState,
    now: float,
    config: DispatcherConfig,
    *,
    cost_model: CostModel | None = None,
) -> ActiveWorktree:
    reservation = run_state.active_worktrees.get(str(task.issue_number))
    if reservation is None:
        raise ValueError(
            f"Cannot record launch for issue #{task.issue_number} without its claim reservation"
        )

    launch_target, launch_log_path, launch_log_offset = _launch_attribution(launch)
    launch_info = LaunchInfo(
        pid=launch.pid,
        started_at=launch.dispatch_started_at or now,
        recompute_count=reservation.launch.recompute_count,
        forced_serial=reservation.launch.forced_serial,
        external_id=launch.external_id,
        external_url=launch.external_url,
        launch_attempt_id=launch.launch_attempt_id,
        launch_phase="launched",
        launch_target=launch_target,
        launch_log_path=launch_log_path,
        launch_log_offset=launch_log_offset,
        execution_origin=_launch_execution_origin(launch),
    )
    launch_info = launch_info_with_selection(
        launch_info, plan.execution_selection, fallback_profile=task.execution_profile
    )
    resolved_cost_model = cost_model or build_cost_model(run_state)
    launch_info = launch_info_with_token_estimate(
        launch_info, resolved_cost_model.tokens_for_issue(task.issue_number)
    )
    return build_launch_record(
        core=ActiveWorktreeCore(
            issue_number=task.issue_number,
            branch=launch.branch,
            worktree_path=launch.worktree_path,
            declared_footprint=tuple(task.footprint),
            base_branch=launch.base_ref or plan.base_branch_for_state,
        ),
        launch=launch_info,
        # The claim reservation is the only authoritative source for durable
        # ownership and identity.  Reconstructing any of these defaults here
        # would produce a ledger that the strict state reader must reject.
        claim=reservation.claim,
        completion=_completion_policy_snapshot(config),
    )


def _record_successful_launch(
    task: TaskMetadata,
    plan: TaskLaunchPlan,
    launch,
    run_state: RunState,
    now: float,
    config: DispatcherConfig,
    open_prs: Sequence[PrRecord] | None,
    on_launch_committed: LaunchCommitted | None = None,
    *,
    cost_model: CostModel | None = None,
) -> None:
    active = _build_active_worktree_from_launch(
        task, plan, launch, run_state, now, config, cost_model=cost_model
    )
    run_state.active_worktrees[str(task.issue_number)] = active
    run_state.launch_history.append(now)
    reclaim_record = run_state.task_reclaim_counts.get(task.issue_number)
    if reclaim_record is not None and reclaim_record.pending:
        reclaim_record.pending = False
    if reclaim_record is not None and reclaim_record.early_death_retry_pending:
        reclaim_record.early_death_retry_pending = False
    if reclaim_record is not None and reclaim_record.usage_limit_retry_pending:
        reclaim_record.usage_limit_retry_pending = False
    save_run_state(
        run_state,
        config.run_state_path,
        now=now,
        launch_window_seconds=config.window_seconds,
        open_prs=open_prs,
    )
    if on_launch_committed is not None:
        on_launch_committed(active)
    if getattr(launch, "claim_id", None) is None:
        transition_status_label(
            config.resolved_forge,
            task.issue_number,
            StatusLabel.IN_PROGRESS,
            (
                label
                for label in (StatusLabel.QUEUED, StatusLabel.BLOCKED)
                if label in task.status_labels
            ),
        )


def _resolve_claim_failure_launch_result(
    plan: TaskLaunchPlan[TTask], outcome: ClaimOutcome
) -> LaunchResult:
    """claim_taskの失敗outcomeを、既存のLaunchResultベースの失敗処理へ変換する。

    STATE_LOCK_FAILEDやACTIVE_SAVED段階の失敗はagent（provider）を一度も
    呼んでいないため、`held=True`の`LaunchResult`を返す（#943レビュー対応
    (Codex P1): 呼び出し元はこれを見てlaunch_history（quotaの消費記録）へ
    計上しない——providerを呼んでいないのにquotaを消費したことにすると、
    `max_launches_per_window=1`を明示した設定では他の全タスクが1時間ブロックされる）。
    それ以外の拒否理由は、branch/subtask_id
    の不正（`INVALID_BRANCH_NAME`）だけを`validation_error`として
    `status:blocked-human-review`へ、それ以外（`WORKTREE_CREATION_FAILED`を
    含む、OSError/git実行エラーのような一時的なインフラ障害や所有権拒否）は
    再試行可能な`status:blocked`へ振り分ける既存の`_handle_launch_failure`
    分岐へそのまま乗せる（#943レビュー対応(Codex P2):
    `WORKTREE_CREATION_FAILED`を一律`validation_error`扱いすると、一時的な
    worktree作成失敗まで恒久的な`status:blocked-human-review`へ誤って
    エスカレーションしてしまうため分離した）。

    #943: `outcome.stage is ClaimStage.ACTIVE_SAVED`は、claim_task内部の
    finalize段階（issue再検証・所有権メタデータ公開・ラベル遷移・完了保存の
    いずれか）で失敗したことを意味する——つまりclaim_task自身が既に
    `status:in-progress`への遷移を試み、場合によっては部分的に成功させて
    いる可能性がある。この場合に`_handle_launch_failure`の汎用フォールバック
    （dispatch自身が起動前のstale統な`task.status_labels`を元に、もう一度
    独立した`transition_status_label`を試みる）を重ねて適用すると、claimが
    既に付与済みの`status:in-progress`の上へさらに`status:blocked`を重ねて
    付与し、`status:queued`の除去も二重に試行してしまう——ラベルが混在した
    まま矛盾した状態になりかねない。claim_task自身の設計
    （「ラベル更新API失敗時に予約とworktreeが保持され、再選出させない」）が
    既に安全側に倒しているため、この段階の失敗は次サイクルの整合性回復
    （reconciliation）に委ね、dispatch側で重ねて手を加えない。
    """
    failure = outcome.failure
    assert failure is not None
    if (
        failure.reason is ClaimFailureReason.STATE_LOCK_FAILED
        or outcome.stage is ClaimStage.ACTIVE_SAVED
        or (
            failure.reason is ClaimFailureReason.CLAIM_CONFLICT
            and failure.conflict_reason is ClaimConflictReason.FOOTPRINT_OVERLAP
            and outcome.claim_id is None
        )
    ):
        print(
            f"Holding launch of issue #{plan.task.issue_number}: {failure.message}; retry next cycle",
            file=sys.stderr,
        )
        return LaunchResult(
            issue_number=plan.task.issue_number,
            branch=plan.branch_name,
            worktree_path="",
            pid=None,
            launched=False,
            error_message=failure.message,
            execution_selection=plan.execution_selection,
            held=True,
        )
    return LaunchResult(
        issue_number=plan.task.issue_number,
        branch=plan.branch_name,
        worktree_path="",
        pid=None,
        launched=False,
        error_message=failure.message,
        validation_error=failure.reason
        in (
            ClaimFailureReason.INVALID_BRANCH_NAME,
            ClaimFailureReason.INVALID_FOOTPRINT,
        ),
        execution_selection=plan.execution_selection,
    )


def _sync_claim_reservation_into_run_state(
    run_state: RunState, config: DispatcherConfig, issue_number: int
) -> None:
    """#943: claim_taskが自前のload/save往復でdiskへ直接永続化した予約を、
    サイクルが保持し続ける共有run_stateオブジェクトへも反映する。

    反映しないと、後続のagent起動が失敗した場合に`_apply_task_launches`末尾の
    `save_run_state`（サイクル全体で保持している古いin-memoryスナップショット）が
    claimの予約を上書き消去してしまう——GitHub上は`status:in-progress`なのに
    run_state.jsonにactiveエントリが無い孤児状態が生まれる。
    """
    fresh = load_run_state(config.run_state_path)
    key = str(issue_number)
    reservation = fresh.active_worktrees.get(key)
    if reservation is not None:
        run_state.active_worktrees[key] = reservation


def _read_issue_for_counters(
    issue_number: int, config: DispatcherConfig
) -> tuple[IssueRecord | None, str]:
    """#1280: the current Issue (never the cycle listing, which can lag) or why not."""
    try:
        issue = config.resolved_forge.get_issue(issue_number)
    except Exception as exc:  # noqa: BLE001 - boundary: Git/Forge and launch-state persistence failures preserve the safe launch decision
        return None, f"failed to read recovery counters: {exc}"
    if issue is None:
        return None, "failed to read recovery counters: issue not found"
    return issue, ""


@dataclass(frozen=True)
class LaunchingSubject:
    """launchingフェーズ永続化対象のIssue・ワークツリー識別（#1666）。"""

    issue_number: int
    key: str
    active_entry: ActiveWorktree
    held: LaunchResult
    issue: Any
    task_forced_serial: bool = False


def _write_launching_phase(
    subject: LaunchingSubject,
    run_state: RunState,
    config: DispatcherConfig,
    now: float | None = None,
    open_prs: Sequence[PrRecord] | None = None,
) -> LaunchResult | None:
    run_state.active_worktrees[subject.key] = with_launch_phase(
        with_launch(
            subject.active_entry,
            launch_with_recovery_counters(
                subject.active_entry.launch,
                subject.issue,
                task_forced_serial=subject.task_forced_serial,
            ),
        ),
        "launching",
    )
    try:
        save_run_state(
            run_state,
            config.run_state_path,
            now=now,
            launch_window_seconds=config.window_seconds,
            open_prs=open_prs,
        )
        return None
    except Exception as exc:  # noqa: BLE001 - boundary: Git/Forge and launch-state persistence failures preserve the safe launch decision
        run_state.active_worktrees[subject.key] = subject.active_entry
        print(
            f"Holding launch of issue #{subject.issue_number}: failed to persist launching phase: {exc}",
            file=sys.stderr,
        )
        return replace(
            subject.held, error_message=f"failed to persist launching phase: {exc}"
        )


def _persist_launching_phase(
    issue_number: int,
    outcome: ClaimOutcome,
    run_state: RunState,
    config: DispatcherConfig,
    now: float | None = None,
    open_prs: Sequence[PrRecord] | None = None,
    task_forced_serial: bool = False,
) -> LaunchResult | None:
    """#964: provider呼出直前にlaunch_phase="launching"を永続化する。

    #1280: 同じ保存でIssue本文の回復counter（recompute_count/forced_serial）も
    予約へ引き継ぐ。counterはproviderの前にだけ読み、取得・保存のどちらが
    失敗してもproviderを呼ばず起動を保留する。claimは`status:*`ラベルを剥がす
    ため、claim前のtask snapshotのforce-serialは`task_forced_serial`で渡す。
    """
    active_entry = run_state.active_worktrees.get(str(issue_number))
    if active_entry is None:
        return None
    key = str(issue_number)
    held = LaunchResult(
        issue_number=issue_number,
        branch=outcome.branch or "",
        worktree_path=str(outcome.worktree_path or ""),
        pid=None,
        launched=False,
        held=True,
    )
    issue, reason = _read_issue_for_counters(issue_number, config)
    if issue is None:
        print(f"Holding launch of issue #{issue_number}: {reason}", file=sys.stderr)
        return replace(held, error_message=reason)
    return _write_launching_phase(
        LaunchingSubject(
            issue_number=issue_number,
            key=key,
            active_entry=active_entry,
            held=held,
            issue=issue,
            task_forced_serial=task_forced_serial,
        ),
        run_state,
        config,
        now,
        open_prs,
    )


def _with_claim_identity(launch: LaunchResult, outcome: ClaimOutcome) -> LaunchResult:
    launch.base_ref = outcome.base_ref
    launch.claim_id = outcome.claim_id
    launch.reservation_kind = (
        outcome.reservation_kind.value if outcome.reservation_kind else None
    )
    return launch


def _commit_planned_launch(
    task: TTask,
    outcome: ClaimOutcome,
    target: DispatchTarget,
    plan: TaskLaunchPlan[TTask],
    config: DispatcherConfig,
) -> LaunchResult | None:
    assert outcome.worktree_path is not None
    assert outcome.branch is not None
    try:
        launch = _launch_on_prepared_worktree(
            task,
            outcome.branch,
            outcome.worktree_path,
            target,
            outcome.base_ref,
            execution_selection=plan.execution_selection,
            launch_context=_launch_context_for(config, task),
        )
    except LaunchOutcomeUnknown as exc:
        print(
            f"Holding launch of issue #{plan.task.issue_number}: {exc}; reconcile durable attempt on next cycle",
            file=sys.stderr,
        )
        return None

    return _with_claim_identity(launch, outcome)


def _try_planned_launch(
    plan: TaskLaunchPlan[TTask],
    target: DispatchTarget,
    config: DispatcherConfig,
    run_state: RunState,
    claim_fn: ClaimFn,
    now: float | None = None,
    open_prs: Sequence[PrRecord] | None = None,
) -> LaunchResult | None:
    """#943: worktree/所有権の取得をclaim_task（owner_kind=dispatch）経由に一本化する。"""
    task = plan.task
    request = ClaimRequest(
        issue_number=task.issue_number,
        owner_kind=OwnerKind.DISPATCH,
        state_path=config.run_state_path,
        worktree_root=config.worktree_root,
        branch_prefix=plan.branch_prefix,
    )
    outcome = claim_fn(request, plan.base_branch_for_launch or "origin/main")
    if outcome.claim_id is not None:
        _sync_claim_reservation_into_run_state(run_state, config, task.issue_number)

    if not outcome.success:
        return _resolve_claim_failure_launch_result(plan, outcome)

    assert outcome.worktree_path is not None
    assert outcome.branch is not None

    hold = _persist_launching_phase(
        task.issue_number,
        outcome,
        run_state,
        config,
        now=now,
        open_prs=open_prs,
        task_forced_serial=StatusLabel.FORCE_SERIAL in task.status_labels,
    )
    if hold is not None:
        return hold

    return _commit_planned_launch(task, outcome, target, plan, config)


def _launch_context_for(config: DispatcherConfig, task: TaskMetadata) -> object | None:
    """Build a launch context, or return None when Tier 1 is unavailable."""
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
    """#964: 明確な起動失敗時にlaunch_phase="failed"を永続化する。"""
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


def _waits_for_usage_limit(
    plan: TaskLaunchPlan[TTask],
    run_state: RunState,
    now: float,
    config: DispatcherConfig,
) -> bool:
    """#1270: the target actually chosen is re-checked right before launching, so a
    cooldown recorded after candidate selection cannot be bypassed."""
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


def _record_launched_task(  # noqa: PLR0913 - internal launch helper preserves positional signature
    plan: TaskLaunchPlan[TTask],
    launch: LaunchResult | None,
    run_state: RunState,
    now: float,
    config: DispatcherConfig,
    open_prs: Sequence[PrRecord] | None,
    on_launch_committed: LaunchCommitted | None,
    commit: Callable[[], None],
    emit: Callable[..., None],
    *,
    cost_model: CostModel | None = None,
) -> tuple[TTask | None, str | None]:
    assert config.dispatch_target is not None
    if launch is None:
        emit("unknown", reason="provider outcome unknown")
        run_state.launch_history.append(now)
        return None, "provider outcome unknown"
    if launch.held is True:
        emit("held", reason=launch.error_message)
        return None, (launch.error_message or "").strip() or "launch held"
    if not launch.launched:
        emit("failed", reason="provider launch failed; see stderr")
        _record_failed_launch_phase(
            plan.task.issue_number, run_state, config, now=now, open_prs=open_prs
        )
        _handle_launch_failure(plan.task, launch, config)
        return (
            None,
            (launch.error_message or "").strip()
            or "provider launch failed; see stderr",
        )
    commit()
    _commit_task_launch(
        plan,
        launch,
        run_state,
        now,
        config,
        open_prs,
        on_launch_committed,
        cost_model=cost_model,
    )
    emit("launched", reason=f"target={config.dispatch_target.target_name}")
    return plan.task, None


def _run_single_launch_with_commit(  # noqa: PLR0913 - internal launch helper
    plan: TaskLaunchPlan[TTask],
    run_state: RunState,
    now: float,
    config: DispatcherConfig,
    claim_fn: ClaimFn,
    open_prs: Sequence[PrRecord] | None,
    on_launch_committed: LaunchCommitted | None,
    failure_reasons: dict[int, str] | None,
    commit: Callable[[], None],
    emit: Callable[..., None],
    cost_model: CostModel | None,
) -> TTask | None:
    target = prepare_journaled_target(plan, run_state, now, config, commit)
    if target is None:
        emit("held", reason="durable attempt recovery hold")
        _record_failure_reason(
            failure_reasons, plan.task.issue_number, "durable attempt recovery hold"
        )
        return None
    launch = _try_launch_with_progress(
        plan, target, config, run_state, claim_fn, now=now, open_prs=open_prs
    )
    task, reason = _record_launched_task(
        plan,
        launch,
        run_state,
        now,
        config,
        open_prs,
        on_launch_committed,
        commit,
        emit,
        cost_model=cost_model,
    )
    if reason is not None:
        _record_failure_reason(failure_reasons, plan.task.issue_number, reason)
    return task


def _idempotent_commit(cb: Callable[[], None]) -> Callable[[], None]:
    committed = False

    def _commit() -> None:
        nonlocal committed
        if not committed:
            committed = True
            cb()

    return _commit


def _apply_single_task_launch(  # noqa: PLR0913 - preserves backward-compatible call signature
    plan: TaskLaunchPlan[TTask],
    run_state: RunState,
    now: float,
    config: DispatcherConfig,
    claim_fn: ClaimFn,
    open_prs: Sequence[PrRecord] | None,
    on_launch_committed: LaunchCommitted | None,
    failure_reasons: dict[int, str] | None = None,
    *,
    batch_commit: Callable[[], None] | None = None,
    cost_model: CostModel | None = None,
) -> TTask | None:
    assert config.dispatch_target is not None
    emit = partial(
        config.progress.emit, "task_launch", task_issue=plan.task.issue_number
    )
    if _waits_for_usage_limit(plan, run_state, now, config):
        _emit_batch_hold(plan, config, "session usage limit wait", failure_reasons)
        return None
    emit("started")
    args = (
        plan, run_state, now, config, claim_fn,
        open_prs, on_launch_committed, failure_reasons,
    )  # fmt: skip
    if batch_commit is not None:
        return _run_single_launch_with_commit(
            *args, _idempotent_commit(batch_commit), emit, cost_model
        )
    with _launch_reservation(
        now, config, issue_number=plan.task.issue_number
    ) as commit:
        if commit is None:
            emit("held", reason="launch reservation failed")
            _record_failure_reason(
                failure_reasons, plan.task.issue_number, "launch reservation failed"
            )
            return None
        return _run_single_launch_with_commit(*args, commit, emit, cost_model)


def _try_launch_with_progress(
    plan, target, config, run_state, claim_fn, *, now, open_prs
):
    try:
        return _try_planned_launch(
            plan, target, config, run_state, claim_fn, now=now, open_prs=open_prs
        )
    except Exception:
        config.progress.emit(
            "task_launch",
            "unknown",
            task_issue=plan.task.issue_number,
            reason="launch procedure failed; outcome unconfirmed",
        )
        raise


def _commit_task_launch(
    plan,
    launch,
    run_state,
    now,
    config,
    open_prs,
    on_launch_committed,
    *,
    cost_model: CostModel | None = None,
):
    try:
        _record_successful_launch(
            plan.task,
            plan,
            launch,
            run_state,
            now,
            config,
            open_prs,
            on_launch_committed,
            cost_model=cost_model,
        )
    except Exception:
        config.progress.emit(
            "task_launch",
            "unknown",
            task_issue=plan.task.issue_number,
            reason="launch occurred; persistence or label update failed",
        )
        raise


def _emit_batch_hold(
    plan: TaskLaunchPlan[TTask],
    config: DispatcherConfig,
    reason: str,
    failure_reasons: dict[int, str] | None,
) -> None:
    config.progress.emit("task_launch", "started", task_issue=plan.task.issue_number)
    config.progress.emit(
        "task_launch", "held", task_issue=plan.task.issue_number, reason=reason
    )
    _record_failure_reason(failure_reasons, plan.task.issue_number, reason)


def _run_batch_launch_loop(  # noqa: PLR0913 - internal batch helper
    launchable: Sequence[TaskLaunchPlan[TTask]],
    run_state: RunState,
    now: float,
    config: DispatcherConfig,
    claim_fn: ClaimFn,
    open_prs: Sequence[PrRecord] | None,
    on_launch_committed: LaunchCommitted | None,
    failure_reasons: dict[int, str] | None,
    commit_one: Callable[[], None],
    cost_model: CostModel,
) -> tuple[list[TTask], bool]:
    actually_selected: list[TTask] = []
    needs_final_save = False
    for plan in launchable:
        prev_len = len(run_state.launch_history)
        task = _apply_single_task_launch(
            plan,
            run_state,
            now,
            config,
            claim_fn,
            open_prs,
            on_launch_committed,
            failure_reasons,
            batch_commit=commit_one,
            cost_model=cost_model,
        )
        if task is not None:
            actually_selected.append(task)
        elif len(run_state.launch_history) > prev_len:
            needs_final_save = True
    return actually_selected, needs_final_save


def _apply_task_launches(
    plans: Sequence[TaskLaunchPlan[TTask]],
    run_state: RunState,
    now: float,
    config: DispatcherConfig,
    open_prs: Sequence[PrRecord] | None = None,
    on_launch_committed: LaunchCommitted | None = None,
    *,
    claim_fn: ClaimFn,
    failure_reasons: dict[int, str] | None = None,
) -> list[TTask]:
    if not plans:
        return []
    cost_model = build_cost_model(run_state)
    launchable = [
        p for p in plans if not _waits_for_usage_limit(p, run_state, now, config)
    ]
    for plan in plans:
        if plan not in launchable:
            _emit_batch_hold(plan, config, "session usage limit wait", failure_reasons)
    if not launchable:
        return []
    with _batch_launch_reservations(now, len(launchable), config) as commit_one:
        if commit_one is None:
            for plan in launchable:
                _emit_batch_hold(
                    plan, config, "launch reservation failed", failure_reasons
                )
            return []
        actually_selected, needs_final_save = _run_batch_launch_loop(
            launchable,
            run_state,
            now,
            config,
            claim_fn,
            open_prs,
            on_launch_committed,
            failure_reasons,
            commit_one,
            cost_model,
        )
    if needs_final_save:
        save_run_state(
            run_state,
            config.run_state_path,
            now=now,
            launch_window_seconds=config.window_seconds,
            open_prs=open_prs,
        )
    return actually_selected


@dataclass
class LaunchContext(Generic[TTask]):
    """#476: `_launch_selected_tasks`の7引数を集約するDTO。"""

    selected: Sequence[TTask]
    task_to_base_branch: dict[int, str]
    candidate_tasks: Sequence[TTask]
    run_state: RunState
    now: float
    config: DispatcherConfig
    open_prs: Sequence[PrRecord] | None = None
    on_launch_committed: LaunchCommitted | None = None
    # #943: `orchestune.claim.service`はL3のため、`claim_task`を束縛した
    # `ClaimFn`をL3層（`orchestune.dispatch.cycle.actions`）からDIで受け取る
    # （このモジュールの`ClaimFn`定義を参照）。
    claim_fn: ClaimFn | None = None
    failure_reasons: dict[int, str] | None = None


def _launch_selected_tasks(ctx: LaunchContext[TTask]) -> list[TTask]:
    """decide+applyの薄いラッパー（呼び出し互換のため維持）。"""
    yaml_error_tasks = _decide_yaml_error_tasks(ctx.candidate_tasks)
    _apply_yaml_error_blocking(yaml_error_tasks, ctx.config)
    invalid_footprint_tasks = _decide_invalid_footprint_tasks(ctx.candidate_tasks)
    _apply_invalid_footprint_blocking(invalid_footprint_tasks, ctx.config)

    plans = _decide_task_launch_plan(ctx.selected, ctx.task_to_base_branch, ctx.config)
    assert ctx.claim_fn is not None
    return _apply_task_launches(
        plans,
        ctx.run_state,
        ctx.now,
        ctx.config,
        open_prs=ctx.open_prs,
        on_launch_committed=ctx.on_launch_committed,
        claim_fn=ctx.claim_fn,
        failure_reasons=ctx.failure_reasons,
    )
