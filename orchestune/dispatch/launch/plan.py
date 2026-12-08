"""起動計画の生成・重複判定・ActiveWorktree構築・claim失敗結果解決（L2純粋ロジック）。"""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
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
)
from orchestune.dispatch.cost_model import CostModel, build_cost_model
from orchestune.dispatch.cycle.action_contracts import CycleQueries
from orchestune.dispatch.execution_profiles import (
    ExecutionSelection,
    resolve_task_execution_selection,
)
from orchestune.dispatch.launch.state import (
    DuplicateCandidateDecision,
    _completion_policy_snapshot,
    _fetch_remote_head_shas,
    _find_existing_pr_for_task,
    _is_pr_duplicate_update,
    _launch_attribution,
    _launch_execution_origin,
    build_launch_record,
    launch_info_with_selection,
    launch_info_with_token_estimate,
)
from orchestune.dispatch.worktree import LaunchResult
from orchestune.execution_profiles import extract_target_name
from orchestune.labels import StatusLabel
from orchestune.ledger.active_records import ActiveWorktreeCore, LaunchInfo
from orchestune.ledger.run_state import ActiveWorktree, CompletedWorktree, RunState
from orchestune.models import PrRecord
from orchestune.task_metadata import TaskMetadata

if TYPE_CHECKING:
    from orchestune.dispatch.config.model import DispatcherConfig

LaunchCommitted = Callable[[ActiveWorktree], None]
TTask = TypeVar("TTask", bound=TaskMetadata)

# #943: `orchestune.claim.service`はL3（`dispatch.launch.*`はL2）のため、
# `claim_task`を直接importしない。L3呼び出し元から`ClaimFn`をDIで受け取る。
ClaimFn = Callable[[ClaimRequest, str], ClaimOutcome]


@dataclass
class TaskLaunchPlan(Generic[TTask]):
    task: TTask
    branch_name: str
    base_branch_for_launch: str | None
    base_branch_for_state: str
    execution_selection: ExecutionSelection | None = None
    # #2065: claim側が作成するブランチを計画・ジャーナルと一致させるため保持する。
    branch_prefix: str | None = None


@dataclass
class LaunchContext(Generic[TTask]):
    """#476: `_launch_selected_tasks`の引数を集約するDTO。"""

    selected: Sequence[TTask]
    task_to_base_branch: dict[int, str]
    candidate_tasks: Sequence[TTask]
    run_state: RunState
    now: float
    config: DispatcherConfig
    open_prs: Sequence[PrRecord] | None = None
    on_launch_committed: LaunchCommitted | None = None
    claim_fn: ClaimFn | None = None
    failure_reasons: dict[int, str] | None = None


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


def _build_duplicate_skip_message(issue_number: int, existing_pr: PrRecord) -> str:
    return (
        f"{duplicate_marker(existing_pr)}\n"
        f"重複起動防止: Issue #{issue_number} に open PR #{existing_pr.number} "
        f"(branch `{existing_pr.head_ref}`, head `{existing_pr.head_sha or 'unknown'}`) が存在します。\n"
        "旧実行の停止、PR の所有権、ローカル CI と HEAD に対するレビュー証跡は再確認が必要です。\n"
        f"条件を確認後 `orchestune agent claim {issue_number} --apply --adopt-pr {existing_pr.number}` → "
        "`./scripts/local-ci.sh` → "
        f"`orchestune agent complete --apply --issue {issue_number} --pr {existing_pr.number} "
        "--result done --reviewer <bot> --review-reply <file>`。\n"
        "手動マージは Layer-1 ゲートを通らない代替手段です。"
    )


def _decide_yaml_error_tasks(candidate_tasks: Sequence[TTask]) -> list[TTask]:
    """YAMLパースに失敗しているタスクを判定する（副作用なし）。"""
    return [task for task in candidate_tasks if task.yaml_error]


def _decide_invalid_footprint_tasks(candidate_tasks: Sequence[TTask]) -> list[TTask]:
    """Footprint値が不正なタスクを判定する（副作用なし）。"""
    return [
        task for task in candidate_tasks if task.footprint_error and not task.yaml_error
    ]


def _decide_task_launch_plan(
    selected: Sequence[TTask],
    task_to_base_branch: dict[int, str],
    config: DispatcherConfig,
) -> list[TaskLaunchPlan[TTask]]:
    """選出されたタスクごとに、起動時のブランチ名・ベースブランチを決定する（副作用なし）。"""
    plans = []
    # #943: claim_task側のフォールバック(`f"task-{issue_number}"`)と揃える。
    # #2065: cloud-routine時は`default_task_branch_prefix`が`claude/`へフォールバックする。
    branch_prefix = default_task_branch_prefix(
        extract_target_name(config.dispatch_target)
    )
    for task in selected:
        subtask_id = task.subtask_id or f"task-{task.issue_number}"
        branch_name = build_task_branch_name(
            task.issue_number, subtask_id, prefix=branch_prefix
        )
        base_branch = task_to_base_branch.get(task.issue_number)
        if base_branch is None:
            base_branch = f"parent/issue-{config.parent_issue_number}"
        plans.append(
            TaskLaunchPlan(
                task=task,
                branch_name=branch_name,
                base_branch_for_launch=base_branch,
                base_branch_for_state=base_branch,
                execution_selection=resolve_task_execution_selection(task, config),
                branch_prefix=branch_prefix,
            )
        )
    return plans


def _resolve_launch_failure_transition(
    task: TaskMetadata, launch
) -> tuple[StatusLabel, tuple[StatusLabel, ...], str]:
    # #943: claim成功後のagent起動失敗時はstaleなtask.status_labelsにIN_PROGRESSを追加して剥がす。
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
        return (
            StatusLabel.BLOCKED_HUMAN_REVIEW,
            old_labels,
            f"ブランチ名、subtask_id、またはfootprintが不正なため、タスクをブロックしました (`status:blocked-human-review`)。\n"
            f"エラー内容:\n```\n{launch.error_message}\n```",
        )
    return (
        StatusLabel.BLOCKED_HUMAN_REVIEW,
        old_labels,
        f"Git worktreeの作成またはエージェントの起動に失敗したため、人間のレビュー待ちにしました (`status:blocked-human-review`)。\n"
        f"エラー内容:\n```\n{launch.error_message}\n```",
    )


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
    core = ActiveWorktreeCore(
        issue_number=task.issue_number,
        branch=launch.branch,
        worktree_path=launch.worktree_path,
        declared_footprint=tuple(task.footprint),
        base_branch=launch.base_ref or plan.base_branch_for_state,
    )
    # The claim reservation is the only authoritative source for durable ownership.
    return build_launch_record(
        core=core,
        launch=launch_info,
        claim=reservation.claim,
        completion=_completion_policy_snapshot(config),
    )


def _resolve_claim_failure_launch_result(
    plan: TaskLaunchPlan[TTask], outcome: ClaimOutcome
) -> LaunchResult:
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


def _with_claim_identity(launch: LaunchResult, outcome: ClaimOutcome) -> LaunchResult:
    launch.base_ref = outcome.base_ref
    launch.claim_id = outcome.claim_id
    launch.reservation_kind = (
        outcome.reservation_kind.value if outcome.reservation_kind else None
    )
    return launch


@dataclass(frozen=True)
class LaunchingSubject:
    """launchingフェーズ永続化対象のIssue・ワークツリー識別（#1666）。"""

    issue_number: int
    key: str
    active_entry: ActiveWorktree
    held: LaunchResult
    issue: Any
    task_forced_serial: bool = False


@dataclass(frozen=True)
class _BatchLaunchCtx:
    commit: Callable[[], None]
    cost_model: CostModel | None = None


@dataclass(frozen=True)
class _BatchEnv:
    ledger: RunState
    now: float
    config: DispatcherConfig
    claim_fn: ClaimFn
    open_prs: Sequence[PrRecord] | None
    on_launch_committed: LaunchCommitted | None
    failure_reasons: dict[int, str] | None
    cost_model: CostModel | None = None


def _idempotent_commit(cb: Callable[[], None]) -> Callable[[], None]:
    committed = False

    def _commit() -> None:
        nonlocal committed
        if not committed:
            committed = True
            cb()

    return _commit
