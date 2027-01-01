"""Issue取得(GitHub)から、後続の各フェーズが読み取り専用で参照する
`CycleContext`の構築までを担うコーディネーター。"""

from __future__ import annotations

import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from orchestune.branch_naming import build_task_branch_name
from orchestune.consistency.invariants.status import primary_status_labels
from orchestune.dependencies.resolution import resolve_all_dependencies
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.action_contracts import CycleActions
from orchestune.dispatch.rules import CycleContext
from orchestune.dispatch.scoring import parse_task_from_issue
from orchestune.dispatch.targets import ClaudeCodeCloudRoutineDispatchTarget
from orchestune.integrator.coordinator import (
    IntegrationCoordinator,
    record_pending_not_needed_review,
)
from orchestune.issue_parsing import find_children_by_parent
from orchestune.labels import StatusLabel
from orchestune.ledger.run_state import RunState
from orchestune.models import IssueRecord, PrRecord
from orchestune.task_branch_resolution import (
    BranchCapability,
    CanonicalBranchState,
    TaskBranchResolution,
    TaskBranchResolver,
    probe_canonical_states,
)


def _dispatch_not_needed_review(
    issue_number: int, subtask_id: str, config: DispatcherConfig
) -> None:
    # #886: moved here (from cycle_actions.py, which itself moved it here from
    # phase_reconciliation.py in #884) to break a real import cycle:
    # cycle_actions.py -> cycle.py -> cycle_context.py -> cycle_actions.py.
    # cycle_context.py has no need to import anything from cycle_actions.py,
    # so this definition -- needed by both -- has to live wherever neither
    # side creates a cycle importing it; this module qualifies, cycle_actions.py
    # does not.
    dispatch_target = config.dispatch_target
    if not isinstance(dispatch_target, ClaudeCodeCloudRoutineDispatchTarget):
        raise RuntimeError("not-needed review requires a cloud routine dispatch target")
    coordinator = IntegrationCoordinator(dispatch_target)
    handle = coordinator.dispatch_not_needed_review(issue_number, subtask_id)
    record_pending_not_needed_review(
        config.not_needed_review_state_path,
        issue_number=issue_number,
        subtask_id=subtask_id,
        session_handle=handle,
    )


@dataclass
class IssuesByStatus:
    """ステータスラベル別に取得したIssueの束。

    Issue取得直後は`list[IssueRecord]`が6個ばらばらのローカル変数になりがちで、
    後段で似た名前の変数を取り違えるミスを誘発しやすいため、1つの型にまとめる。
    """

    queued: list[IssueRecord]
    locked: list[IssueRecord]
    in_progress: list[IssueRecord]
    blocked: list[IssueRecord]
    done: list[IssueRecord]
    not_needed: list[IssueRecord]
    closed_unterminated: list[IssueRecord] = field(default_factory=list)
    discovered: tuple[IssueRecord, ...] = ()

    def all(self) -> list[IssueRecord]:
        return [
            *self.queued,
            *self.locked,
            *self.in_progress,
            *self.blocked,
            *self.done,
            *self.not_needed,
            *self.closed_unterminated,
        ]


# #512/PR#520レビュー8巡目対応(Codex P2): 台帳に残るIssueの状態を一括で解決する
# ためのラベル。`_fetch_issues`が取得しない終端ラベル——とりわけ本機能自身が付与する
# `status:blocked-human-review`——を1リクエストずつ問い合わせると、エスカレーション
# 済みのタスクが増えるほど毎サイクルのAPI呼び出しが線形に増えてしまう。
_LEDGER_BULK_LOOKUP_LABELS = (
    StatusLabel.BLOCKED_HUMAN_REVIEW,
    StatusLabel.MANUAL_MERGE_REQUIRED,
)

# #512/PR#520レビュー14巡目対応(Codex P2): 一括取得の取得件数と、1サイクルあたりの
# 個別問い合わせ件数の上限。台帳には件数上限を設けていない（未完了タスクの回数を
# 失わないため）ので、解決処理側でAPI呼び出し回数を有界に保つ。
_LEDGER_BULK_LOOKUP_MIN_LIMIT = 1000
_LEDGER_DIRECT_LOOKUPS_PER_CYCLE = 50


def _rotated_lookup_batch(run_state: RunState, unresolved: set[int]) -> list[int]:
    """一括問い合わせに回す記録を、サイクルをまたいで走査位置を進めながら選ぶ。

    PR#520レビュー15巡目対応(Codex P2): 常にIssue番号の若い順で先頭N件を見ると、
    それより後ろの記録は永久に確認されない（若い番号のIssueが開いたままなら、
    その後ろでクローズされた記録の回数がいつまでも台帳に残る）。

    同16巡目対応(Codex P2): 走査位置は壁時計ではなく`run_state`のカーソルで進める。
    `int(time.time()) % 件数`だと、一定周期で起動されるディスパッチャー
    （例: 300秒cron・未解決600件）では常に同じ2箇所しか見ないという組み合わせが
    生じ、間の記録が永久に取り残される。カーソルなら起動間隔に関わらず、
    高々`ceil(件数 / 1サイクルの上限)`サイクルで全件を一巡できる。

    ここで決めるのは「クローズ確認をどの順で行うか」だけで、ディスパッチの判断
    （起動対象・エスカレーションの有無）はこの順序に依存しない——確認できなかった
    記録は保持され、次サイクル以降で確認されるだけである。
    """
    ordered = sorted(unresolved)
    if len(ordered) <= _LEDGER_DIRECT_LOOKUPS_PER_CYCLE:
        run_state.task_reclaim_lookup_cursor = 0
        return ordered
    offset = run_state.task_reclaim_lookup_cursor % len(ordered)
    rotated = ordered[offset:] + ordered[:offset]
    batch = rotated[:_LEDGER_DIRECT_LOOKUPS_PER_CYCLE]
    run_state.task_reclaim_lookup_cursor = (offset + len(batch)) % len(ordered)
    return batch


def _resolve_bulk_label_states(
    unresolved: set[int], states: dict[int, str], config: DispatcherConfig
) -> set[int]:
    for label in _LEDGER_BULK_LOOKUP_LABELS:
        if not unresolved:
            return unresolved
        try:
            fetched = config.resolved_forge.list_issues_by_label(
                label,
                state="all",
                limit=max(_LEDGER_BULK_LOOKUP_MIN_LIMIT, len(unresolved) * 2),
            )
        except Exception as e:  # noqa: BLE001 - 解決できない分は次の手段へ
            print(
                f"Warning: could not list {label!r} issues while checking reclaim "
                f"counts: {e}",
                file=sys.stderr,
            )
            continue
        for issue in fetched:
            if issue.number in unresolved:
                states[issue.number] = issue.state.upper()
        unresolved -= set(states)
    return unresolved


def _resolve_direct_lookup_states(
    run_state: RunState,
    unresolved: set[int],
    states: dict[int, str],
    config: DispatcherConfig,
) -> None:
    batch = _rotated_lookup_batch(run_state, unresolved)
    if not batch:
        return
    try:
        confirmed = config.resolved_forge.get_issue_states(batch)
    except Exception as exc:  # noqa: BLE001 - 確認できない記録は保持する
        print(f"Warning: keeping reclaim counts for {batch}: {exc}", file=sys.stderr)
        return
    states.update(confirmed)
    if missing := sorted(set(batch) - confirmed.keys()):
        print(
            f"Warning: unknown issue states for {missing}; keeping reclaim counts",
            file=sys.stderr,
        )


def _resolve_ledger_issue_states(
    run_state: RunState, issues: IssuesByStatus, config: DispatcherConfig
) -> dict[int, str]:
    recorded = set(run_state.task_reclaim_counts)
    states = {
        issue.number: issue.state.upper()
        for issue in issues.all()
        if issue.number in recorded
    }
    unresolved = recorded - set(states)
    unresolved = _resolve_bulk_label_states(unresolved, states, config)
    _resolve_direct_lookup_states(run_state, unresolved, states, config)
    return states


def discard_reclaim_counts_for_closed_issues(
    run_state: RunState, issues: IssuesByStatus, config: DispatcherConfig
) -> list[int]:
    if not run_state.task_reclaim_counts:
        return []
    states = _resolve_ledger_issue_states(run_state, issues, config)
    removed: list[int] = []
    for issue_number in sorted(run_state.task_reclaim_counts):
        if states.get(issue_number) == "CLOSED":
            del run_state.task_reclaim_counts[issue_number]
            removed.append(issue_number)
    return removed


def _group_by_status(issues: list[IssueRecord]) -> IssuesByStatus:
    queued: list[IssueRecord] = []
    locked: list[IssueRecord] = []
    in_progress: list[IssueRecord] = []
    blocked: list[IssueRecord] = []
    done: list[IssueRecord] = []
    not_needed: list[IssueRecord] = []
    closed_unterminated: list[IssueRecord] = []

    for issue in issues:
        is_open = issue.state == "OPEN"
        has_terminal = (
            StatusLabel.DONE in issue.labels or StatusLabel.NOT_NEEDED in issue.labels
        )
        if is_open and StatusLabel.QUEUED in issue.labels:
            queued.append(issue)
        if is_open and StatusLabel.EXTERNAL_LOCK in issue.labels:
            locked.append(issue)
        if is_open and StatusLabel.IN_PROGRESS in issue.labels:
            in_progress.append(issue)
        if is_open and StatusLabel.BLOCKED in issue.labels:
            blocked.append(issue)
        if StatusLabel.DONE in issue.labels:
            done.append(issue)
        if StatusLabel.NOT_NEEDED in issue.labels:
            not_needed.append(issue)
        # #865: クローズ済みだが終端ラベルを持たないIssueを保持する。
        # 最初の終端ラベル付与APIコールが失敗した場合でも、all()に残ることで
        # 先行マージ整合（reconcile_prior_parent_merges）による再試行を可能にする。
        if not is_open and not has_terminal:
            closed_unterminated.append(issue)

    return IssuesByStatus(
        queued=queued,
        locked=locked,
        in_progress=in_progress,
        blocked=blocked,
        done=done,
        not_needed=not_needed,
        closed_unterminated=closed_unterminated,
        discovered=tuple(issues),
    )


def _fetch_issues(config: DispatcherConfig) -> IssuesByStatus:
    result = find_children_by_parent(config.resolved_forge, config.parent_issue_number)
    return _group_by_status(result.issues)


def _build_task_mappings(
    all_issues: list[IssueRecord],
) -> tuple[dict, dict, set[int]]:
    tasks_by_issue = {
        issue.number: parse_task_from_issue(issue) for issue in all_issues
    }
    # #799: 表示・footprint DAG通知専用（依存解決には使わない。
    # `dependency_resolution`参照）。
    issue_number_by_subtask_id = {
        task.subtask_id: task.issue_number
        for task in tasks_by_issue.values()
        if task.subtask_id
    }
    # 各タスク自身のissue_numberをキーにするだけなので、subtask_idの
    # グローバル一意性には依存しない。
    done_issue_numbers = {
        task.issue_number
        for task in tasks_by_issue.values()
        if StatusLabel.DONE in task.status_labels
    }
    return tasks_by_issue, issue_number_by_subtask_id, done_issue_numbers


def _explicit_branches_present(
    forge: object,
) -> Callable[[Sequence[str]], Mapping[str, bool | None]] | None:
    """Use a batch probe only when the concrete type defines one."""
    for cls in type(forge).__mro__:
        method = cls.__dict__.get("branches_present")
        if not callable(method):
            continue
        bound = getattr(forge, "branches_present", None)
        return bound if callable(bound) else None
    return None


def _verified_canonical_names(
    tasks_by_issue: dict, resolver: TaskBranchResolver
) -> list[str]:
    names: list[str] = []
    for task in tasks_by_issue.values():
        if not task.subtask_id:
            continue
        if resolver.has_verified_candidate(task.issue_number, task.subtask_id):
            names.append(build_task_branch_name(task.issue_number, task.subtask_id))
    return names


def _probed_canonical_states(
    tasks_by_issue: dict,
    resolver: TaskBranchResolver,
    canonical_state: Callable[[str], bool] | None,
    branches_present: Callable[[Sequence[str]], Mapping[str, bool | None]] | None,
) -> dict[str, CanonicalBranchState]:
    names = _verified_canonical_names(tasks_by_issue, resolver)
    if not names or (canonical_state is None and branches_present is None):
        return {}
    return probe_canonical_states(names, lookup=canonical_state, batch=branches_present)


def _build_pr_mappings(
    tasks_by_issue: dict,
    prs: list,
    *,
    canonical_state: Callable[[str], bool] | None = None,
    branches_present: Callable[[Sequence[str]], Mapping[str, bool | None]]
    | None = None,
) -> tuple[
    set[int],
    set[int],
    dict[int, str],
    dict[int, TaskBranchResolution],
]:
    ci_passed_pr_issue_numbers: set[int] = set()
    changes_requested_issue_numbers: set[int] = set()
    branch_by_issue_number: dict[int, str] = {}
    resolutions: dict[int, TaskBranchResolution] = {}
    resolver = TaskBranchResolver(prs)
    probed = _probed_canonical_states(
        tasks_by_issue, resolver, canonical_state, branches_present
    )

    for task in tasks_by_issue.values():
        if not task.subtask_id:
            continue
        canonical = build_task_branch_name(task.issue_number, task.subtask_id)
        has_candidate = resolver.has_verified_candidate(
            task.issue_number, task.subtask_id
        )
        state = CanonicalBranchState.INDETERMINATE
        if has_candidate and probed:
            state = probed.get(canonical, CanonicalBranchState.INDETERMINATE)
        resolution = resolver.resolve(task.issue_number, task.subtask_id, state)
        resolutions[task.issue_number] = resolution
        branch_by_issue_number[task.issue_number] = resolution.branch_name

        pr = resolution.pr
        if pr and resolution.allows(BranchCapability.FETCH_MERGE):
            if pr.review_decision == "CHANGES_REQUESTED":
                changes_requested_issue_numbers.add(task.issue_number)
            elif pr.is_ci_passing:
                ci_passed_pr_issue_numbers.add(task.issue_number)

    return (
        ci_passed_pr_issue_numbers,
        changes_requested_issue_numbers,
        branch_by_issue_number,
        resolutions,
    )


def _open_unlabeled_native_children(issues: IssuesByStatus) -> list[IssueRecord]:
    """Return OPEN native children lacking any primary status label (#2662).

    Kept separate from ``IssuesByStatus.all()`` so callers expecting only
    status-bucketed issues (e.g. human-review-only issues in ``discovered``)
    retain their existing behavior.
    """
    existing = {issue.number for issue in issues.all()}
    return [
        issue
        for issue in getattr(issues, "discovered", ())
        if issue.number not in existing
        and issue.state.upper() == "OPEN"
        and not primary_status_labels(issue.labels)
    ]


def _build_cycle_context(
    issues: IssuesByStatus,
    run_state: RunState,
    config: DispatcherConfig,
    *,
    prior_parent_merge_hold_issue_numbers: frozenset[int] = frozenset(),
    prior_parent_merge_completed_issue_numbers: frozenset[int] = frozenset(),
    prior_parent_merge_repair_attempted_issue_numbers: frozenset[int] = frozenset(),
    actions: CycleActions | None = None,
    preloaded_prs: Sequence[PrRecord] | None = None,
) -> CycleContext:
    all_issues = [*issues.all(), *_open_unlabeled_native_children(issues)]
    tasks_by_issue, _, _ = _build_task_mappings(all_issues)
    dependency_resolution = resolve_all_dependencies(tasks_by_issue)

    prs = (
        list(preloaded_prs)
        if preloaded_prs is not None
        else config.resolved_forge.list_open_prs(paginate_files=True)
    )
    (
        ci_passed_pr_issue_numbers,
        changes_requested_issue_numbers,
        branch_by_issue_number,
        branch_resolutions_by_issue,
    ) = _build_pr_mappings(
        tasks_by_issue,
        prs,
        canonical_state=config.resolved_forge.branch_exists,
        branches_present=_explicit_branches_present(config.resolved_forge),
    )

    return CycleContext(
        run_state=run_state,
        tasks_by_issue=tasks_by_issue,
        dependency_resolution=dependency_resolution,
        ci_passed_pr_issue_numbers=ci_passed_pr_issue_numbers,
        changes_requested_issue_numbers=changes_requested_issue_numbers,
        branch_by_issue_number=branch_by_issue_number,
        prs=prs,
        config=config,
        branch_resolutions_by_issue=branch_resolutions_by_issue,
        not_needed_review_dispatcher=_dispatch_not_needed_review,
        issue_records_by_number={issue.number: issue for issue in all_issues},
        prior_parent_merge_hold_issue_numbers=prior_parent_merge_hold_issue_numbers,
        prior_parent_merge_completed_issue_numbers=prior_parent_merge_completed_issue_numbers,
        prior_parent_merge_repair_attempted_issue_numbers=prior_parent_merge_repair_attempted_issue_numbers,
        actions=actions,
    )
