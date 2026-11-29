"""ディスパッチ優先度の算出・選出ロジック。

Precedence DAGのbottom levelと後続解放数を価値へ、
完了履歴から推定したトークン量と手戻りリスクをコストへ組み込み、resource制約
（同時実行数・起動レート・トークンウィンドウ・競合）の下で貪欲に選ぶ。

選出は`(candidate_tasks, run_state, now, 設定)`だけの純粋関数
であり、同じ入力からは常に同じ結果を返す。
"""

from __future__ import annotations

import dataclasses
import itertools
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, cast

from orchestune.dag.models import ConflictGraph, SubTask
from orchestune.dependencies.resolution import build_legacy_dag_inputs
from orchestune.dispatch.cost_model import (
    ESTIMATE_SOURCE_DEFAULT,
    CostEstimate,
    CostModel,
    build_cost_model,
)
from orchestune.dispatch.critical_path import (
    PrecedenceRanks,
    compute_precedence_ranks,
    pending_tasks,
)
from orchestune.issue_parsing import BASE_PRIORITY, parse_task_from_issue
from orchestune.issue_parsing import FOOTPRINT_BLOCK_PATTERN as _FOOTPRINT_BLOCK_PATTERN
from orchestune.labels import StatusLabel
from orchestune.ledger.run_state import RunState
from orchestune.models import Task
from orchestune.task_metadata import TaskMetadata, require_raw_tasks

# 以下3つは#286/#287(rewire-dispatch-imports/rewire-integrator-imports)で
# 呼び出し側の付け替えが完了するまでの後方互換再エクスポート。実体は
# orchestune.models / orchestune.issue_parsing に移設済み。
__all__ = [
    "Task",
    "_FOOTPRINT_BLOCK_PATTERN",
    "parse_task_from_issue",
    "quota_available",
    "remaining_token_budget",
    "ScheduleRequest",
    "select_next_tasks",
    "select_tasks_with_decisions",
    "decision_to_dict",
    "ScoreComponents",
    "SchedulingDecision",
    "SchedulingResult",
    "SCHEDULING_MODE_CRITICAL_PATH",
    "reconcile_decisions_with_launches",
]

PROGRESS_BONUS = 1.0

SCHEDULING_MODE_CRITICAL_PATH = "critical-path"

# critical-pathモードの重み。critical path由来のbonusとcost由来のpenaltyは
# いずれも正規化済みの[0, 1]に重みを掛けたものなので、「critical path上にある」
# ことが優先度ラベルを上書きしないよう総和を制限する。
#
# PR#665レビュー指摘(Codex P2): ここで制限すべきは片方の候補が得られるbonusの
# 合計ではなく、2候補**間**で開き得る差＝`QUALITY_SPAN`である。低priority側が
# bonusを満額得ると同時に高priority側がpenaltyを満額被り得るため、bonusの合計
# だけを1.0未満に抑えても、候補間では最大`bonus + penalty`だけ差がついて
# priority 1段階を逆転できてしまう（例: low 1.0 + 0.9 = 1.9 > medium 2.0 - 0.5
# = 1.5）。4項の総和を`MIN_PRIORITY_GAP`未満に保つことで逆転を閉じる。
CRITICAL_PATH_WEIGHT = 0.3
UNLOCK_WEIGHT = 0.25
TOKEN_COST_WEIGHT = 0.25
REWORK_WEIGHT = 0.15

# 2候補間でcritical path/cost由来の項が開き得る差の上限。
QUALITY_SPAN = CRITICAL_PATH_WEIGHT + UNLOCK_WEIGHT + TOKEN_COST_WEIGHT + REWORK_WEIGHT

# 隣接するpriority段階の最小の差。`QUALITY_SPAN`がこれ未満である限り、待ち時間が
# 等しい候補同士でpriorityの順序が逆転することはない（テストで機械的に検証する）。
MIN_PRIORITY_GAP = min(
    higher - lower
    for lower, higher in itertools.pairwise(sorted(BASE_PRIORITY.values()))
)

# 待ち時間項の重み。候補集合内の最小待ち時間との差を「ウィンドウ何個分か」で
# 測るため非有界であり、これが飢餓回避の終端保証になる（BOUNDED_SCORE_SPAN参照）。
AGING_WEIGHT = 1.0

# aging以外の全項が取り得る幅の上限。候補集合内の最小待ち時間より
# `BOUNDED_SCORE_SPAN`ウィンドウ以上長く待っているタスクは、他のどの成分の
# 組み合わせよりも高いスコアになる。したがって、resourceが供給され続ける限り
# 「継続的にeligibleなのに永久に選ばれないタスク」は存在し得ない。
BOUNDED_SCORE_SPAN = (
    max(BASE_PRIORITY.values())
    - min(BASE_PRIORITY.values())
    + PROGRESS_BONUS
    + QUALITY_SPAN
)

REASON_SELECTED = "selected"
REASON_CONFLICT = "conflict"
REASON_QUOTA_EXHAUSTED = "quota-exhausted"
REASON_TOKEN_BUDGET = "token-budget"
# PR#665レビュー指摘(Codex P2): 選出されたが実起動に失敗した（起動枠の予約が
# 取れなかった／`create_worktree_and_launch`が失敗した）タスクの理由。
REASON_LAUNCH_FAILED = "launch-failed"
# PR#665レビュー指摘(Codex P2): スコアリング以前に候補から外れる理由。
REASON_YAML_ERROR = "yaml-error"
REASON_INVALID_FOOTPRINT = "invalid-footprint"
REASON_EXTERNAL_LOCK = "external-lock"
REASON_BLOCKED_RECOMPUTE = "blocked-recompute"
REASON_ALREADY_ACTIVE = "already-active"


@dataclass(frozen=True)
class ScoreComponents:
    """1タスク分のスコア内訳（レポートで選定理由を説明するために保持する）。"""

    base_priority: float = 0.0
    aging: float = 0.0
    critical_path: float = 0.0
    unlock: float = 0.0
    progress: float = 0.0
    token_penalty: float = 0.0
    rework_penalty: float = 0.0

    @property
    def total(self) -> float:
        return (
            self.base_priority
            + self.aging
            + self.critical_path
            + self.unlock
            + self.progress
            - self.token_penalty
            - self.rework_penalty
        )


@dataclass(frozen=True)
class SchedulingDecision:
    """候補1件に対する選定結果。選ばれなかった候補にも必ず`reason`が付く。"""

    issue_number: int
    subtask_id: str
    mode: str
    score: float
    components: ScoreComponents
    bottom_level: float = 0.0
    unlocked_count: int = 0
    downstream_count: int = 0
    estimated_tokens: int | None = None
    estimated_duration_seconds: float = 0.0
    estimate_source: str = ESTIMATE_SOURCE_DEFAULT
    exact_bottom_level: bool = True
    exact_downstream: bool = True
    selected: bool = False
    reason: str = ""
    detail: str = ""


@dataclass(frozen=True)
class SchedulingResult:
    selected: list[TaskMetadata]
    decisions: list[SchedulingDecision]
    quota_slots_available: int | None = None


def decision_to_dict(decision: SchedulingDecision) -> dict:
    """イベントログ／JSONレポート用のプレーンなdictへ変換する。"""
    payload = dataclasses.asdict(decision)
    if not payload.get("detail"):
        payload.pop("detail", None)
    return payload


_MAX_DETAIL_LINE_LENGTH = 120


def _first_detail_line(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            if len(stripped) > _MAX_DETAIL_LINE_LENGTH:
                return stripped[: _MAX_DETAIL_LINE_LENGTH - 3].rstrip() + "..."
            return stripped
    return ""


def reconcile_decisions_with_launches(
    decisions: list[SchedulingDecision],
    launched: Iterable[TaskMetadata],
    failure_reasons: Mapping[int, str] | None = None,
) -> list[SchedulingDecision]:
    """実起動に失敗したタスクの判定を`launch-failed`へ落とす。

    PR#665レビュー指摘(Codex P2): 選出（scheduling）と実起動（launch）は別物で、
    `_apply_task_launches`は起動枠の予約が取れなかったタスクや
    `create_worktree_and_launch`が失敗したタスクを飛ばして部分集合を返す。
    選出時点の判定をそのまま出すと、`CycleReport.selected`に居ないタスクまで
    レポートに`✅ 起動`と表示され、診断情報として信用できなくなる。
    """
    launched_issues = {task.issue_number for task in launched}
    reasons = failure_reasons or {}
    return [
        decision
        if not decision.selected or decision.issue_number in launched_issues
        else replace(
            decision,
            selected=False,
            reason=REASON_LAUNCH_FAILED,
            detail=_first_detail_line(reasons.get(decision.issue_number, "")),
        )
        for decision in decisions
    ]


def remaining_token_budget(
    run_state: RunState,
    now: float,
    window_seconds: int,
    max_tokens_per_window: int | None,
) -> int | None:
    """ウィンドウ内に残っているトークン予算。上限未設定なら`None`（無制限）。"""
    if max_tokens_per_window is None:
        return None
    consumed = sum(
        w.usage.total_tokens
        for w in run_state.completed_worktrees
        if now - w.completed_at < window_seconds
        and w.usage is not None
        and w.usage.total_tokens is not None
    )
    return max(0, max_tokens_per_window - consumed)


@dataclass(frozen=True)
class _TokenBudget:
    """1サイクル分のバッチが使ってよいトークン量と、免除枠の可否。"""

    # 残予算。`None`は上限未設定（無制限）。
    remaining: int | None
    # 先頭1件を予算判定から除外してよいか。
    exempt_first: bool


def _reserved_token_estimate(run_state: RunState, cost_model: CostModel) -> int:
    """まだ完了していない起動が、このウィンドウで消費すると見込まれるトークン量。"""
    return sum(
        tokens
        for active in run_state.active_worktrees.values()
        if (
            tokens := (
                active.launch.estimated_tokens
                if active.launch.token_estimate_recorded
                else cost_model.tokens_for_issue(active.core.issue_number)
            )
        )
        is not None
    )


def _token_budget(
    run_state: RunState,
    now: float,
    window_seconds: int,
    max_tokens_per_window: int | None,
    cost_model: CostModel,
) -> _TokenBudget:
    """バッチのトークン予算を、実行中の起動の見込み消費を差し引いて求める。

    PR#665レビュー指摘(Codex P2): `remaining_token_budget`が数えるのは**完了した**
    worktreeの実測消費だけである（#438からの既存仕様で、`quota_available`の
    ハードゲートもこれに基づく）。そのため、同じウィンドウ内で
    ディスパッチャーが再実行されると、前サイクルで起動してまだ動いている
    タスクの消費が丸ごと忘れられ、しかも毎回新しい「先頭1件の免除」が
    発行されてしまう。上限500・見積り400なら、サイクル1でA、サイクル2でBを
    起動して見込み800とウィンドウ上限を超え得る。

    そこで、実行中タスクの推定消費を予約分として差し引き、予約がある間は
    免除枠を発行しない。免除枠は「単体で残予算を超える見積りのタスクしか
    無いときにキューが止まる」ことを防ぐためのものであり、既に何かが動いて
    いるならその完了自体が前進を保証するため、ここで免除する必要はない。
    """
    remaining = remaining_token_budget(
        run_state, now, window_seconds, max_tokens_per_window
    )
    if remaining is None:
        return _TokenBudget(remaining=None, exempt_first=True)
    reserved = _reserved_token_estimate(run_state, cost_model)
    return _TokenBudget(
        remaining=max(0, remaining - reserved), exempt_first=reserved == 0
    )


def quota_available(
    run_state: RunState,
    now: float,
    max_concurrent: int,
    max_launches_per_window: int | None,
    window_seconds: int,
    max_tokens_per_window: int | None = None,
) -> int:
    """起動可能数を返す。

    並行数（`max_concurrent`）が主軸。`max_launches_per_window`が`None`なら
    時間単位の起動数上限なし、`0`なら起動禁止、正数なら期間内上限。
    """
    concurrent_remaining = max(0, max_concurrent - len(run_state.active_worktrees))
    budget = remaining_token_budget(
        run_state, now, window_seconds, max_tokens_per_window
    )
    if budget is not None and budget <= 0:
        return 0
    if max_launches_per_window is None:
        return concurrent_remaining
    recent_launches = [t for t in run_state.launch_history if now - t < window_seconds]
    rate_remaining = max(0, max_launches_per_window - len(recent_launches))
    return min(concurrent_remaining, rate_remaining)


def _last_attempt_at(task: TaskMetadata, run_state: RunState) -> float | None:
    """このタスクが直近に試行完了(成功/失敗問わず)した時刻。履歴が無ければNone。"""
    timestamps = [
        w.completed_at
        for w in run_state.completed_worktrees
        if w.issue_number == task.issue_number
    ]
    return max(timestamps) if timestamps else None


def _wait_seconds(task: TaskMetadata, run_state: RunState, now: float) -> float:
    # #299: created_at（Issue作成時刻、不変値）だけを基準にすると、
    # ほぼ同時刻に作成された同priorityのタスク同士が恒常的に同点になり、
    # issue番号の小さい方がタイブレークで勝ち続けて番号の大きい方が
    # 「飢餓状態」になる。直近に試行済みのタスクは相対的に後回しに
    # なるよう、試行履歴があればそちらを基準にする。
    last_attempt = _last_attempt_at(task, run_state)
    if last_attempt is not None:
        return max(0.0, now - last_attempt)
    created = datetime.fromisoformat(task.created_at.replace("Z", "+00:00"))
    return max(0.0, now - created.timestamp())


@dataclass(frozen=True)
class _ScoringInputs:
    """1サイクル分の候補集合に対して一度だけ求めれば足りる共通項。"""

    ranks: PrecedenceRanks
    cost_model: CostModel
    estimates: dict[str, CostEstimate]
    min_wait: float
    max_bottom_level: float
    max_downstream: float
    max_tokens: float
    window_seconds: float


def _normalized(value: float, maximum: float) -> float:
    return value / maximum if maximum > 0 else 0.0


def _rank_inputs(
    graph_tasks: list[TaskMetadata],
    derived_inputs: tuple[SubTask, ...] | None,
) -> tuple[SubTask, ...]:
    """Adapt legacy direct selectors once before the canonical rank consumer."""
    if derived_inputs is not None:
        return derived_inputs
    raw_tasks = require_raw_tasks(graph_tasks, operation="select_tasks_with_decisions")
    return build_legacy_dag_inputs(tuple(raw_tasks))


def _build_scoring_inputs(
    eligible: Sequence[TaskMetadata],
    candidate_tasks: Sequence[TaskMetadata],
    run_state: RunState,
    now: float,
    window_seconds: int,
    known_tasks: Iterable[TaskMetadata] | None,
    cost_model: CostModel,
    derived_inputs: tuple[SubTask, ...] | None,
) -> _ScoringInputs:
    graph_tasks_by_id = {
        task.subtask_id: task
        for task in [*(known_tasks or ()), *candidate_tasks]
        if task.subtask_id
    }
    graph_tasks = pending_tasks(graph_tasks_by_id.values())
    rank_inputs = _rank_inputs(graph_tasks, derived_inputs)
    estimates = {task.subtask_id: cost_model.estimate(task) for task in graph_tasks}
    ranks = compute_precedence_ranks(
        rank_inputs,
        {
            subtask_id: estimate.duration_seconds
            for subtask_id, estimate in estimates.items()
        },
    )
    token_values = [
        estimate.tokens
        for estimate in (estimates.get(task.subtask_id) for task in eligible)
        if estimate is not None and estimate.tokens is not None
    ]
    return _ScoringInputs(
        ranks=ranks,
        cost_model=cost_model,
        estimates=estimates,
        min_wait=min(
            (_wait_seconds(task, run_state, now) for task in eligible), default=0.0
        ),
        max_bottom_level=max(
            (ranks.bottom_level_of(task.subtask_id) for task in eligible), default=0.0
        ),
        max_downstream=float(
            max(
                (ranks.downstream_count(task.subtask_id) for task in eligible),
                default=0,
            )
        ),
        max_tokens=float(max(token_values, default=0)),
        window_seconds=max(1.0, float(window_seconds)),
    )


def _token_penalty_factor(estimate: CostEstimate, max_tokens: float) -> float:
    """推定トークン量のpenalty係数。不明（`None`）なら`0.0`。

    PR#665レビュー指摘(Claude): `tokens or 0`という書き方は「不明＝無料」と
    読めてしまい、「0と推定して無料扱いにしない」という`cost_model`の設計意図と
    矛盾して見える。実際には矛盾しない——`CostModel.estimate`の縮退は
    「そのタスクの履歴 → fleet全体の履歴」であり、fleetに1件でもusage記録が
    あれば全候補が中央値を受け取る。つまり`tokens is None`は候補集合の全員で
    同時にしか成立せず（`max_tokens`も0になり）、penaltyは全員0で打ち消し合う
    ため順位に影響しない。「不明な候補だけが得をする」混在状態は起こらない。

    その前提が将来の変更で崩れないよう、`None`を明示的に分岐したうえで、
    混在が起きないことを`tests/test_dispatch_scheduling.py`で固定する。
    """
    if estimate.tokens is None:
        return 0.0
    return _normalized(float(estimate.tokens), max_tokens)


def _critical_path_decision(
    task: TaskMetadata, run_state: RunState, now: float, inputs: _ScoringInputs
) -> SchedulingDecision:
    estimate = inputs.estimates.get(task.subtask_id) or inputs.cost_model.estimate(task)
    bottom_level = inputs.ranks.bottom_level_of(task.subtask_id)
    downstream = inputs.ranks.downstream_count(task.subtask_id)
    wait = _wait_seconds(task, run_state, now)
    rank_bonus_enabled = inputs.ranks.exact_bottom_level
    components = ScoreComponents(
        base_priority=BASE_PRIORITY.get(task.priority, BASE_PRIORITY["medium"]),
        aging=AGING_WEIGHT * (wait - inputs.min_wait) / inputs.window_seconds,
        critical_path=(
            CRITICAL_PATH_WEIGHT * _normalized(bottom_level, inputs.max_bottom_level)
            if rank_bonus_enabled
            else 0.0
        ),
        unlock=(
            UNLOCK_WEIGHT * _normalized(downstream, inputs.max_downstream)
            if rank_bonus_enabled
            else 0.0
        ),
        progress=PROGRESS_BONUS if task.progress_partial else 0.0,
        token_penalty=TOKEN_COST_WEIGHT
        * _token_penalty_factor(estimate, inputs.max_tokens),
        rework_penalty=REWORK_WEIGHT * estimate.rework_risk,
    )
    return SchedulingDecision(
        issue_number=task.issue_number,
        subtask_id=task.subtask_id,
        mode=SCHEDULING_MODE_CRITICAL_PATH,
        score=components.total,
        components=components,
        bottom_level=bottom_level,
        unlocked_count=inputs.ranks.unlocked_count(task.subtask_id),
        downstream_count=downstream,
        estimated_tokens=estimate.tokens,
        estimated_duration_seconds=estimate.duration_seconds,
        estimate_source=estimate.source,
        exact_bottom_level=inputs.ranks.exact_bottom_level,
        exact_downstream=inputs.ranks.exact_downstream,
    )


def _rank_candidates(
    eligible: Sequence[TaskMetadata],
    run_state: RunState,
    now: float,
    inputs: _ScoringInputs,
) -> list[tuple[TaskMetadata, SchedulingDecision]]:
    """候補をスコア降順（同点はissue番号昇順）に並べる。"""
    decisions = [_critical_path_decision(t, run_state, now, inputs) for t in eligible]
    return sorted(
        zip(eligible, decisions, strict=True),
        key=lambda pair: (-pair[1].score, pair[1].issue_number),
    )


def _ineligibility_reason(
    task: TaskMetadata, active_issue_numbers: set[int]
) -> str | None:
    """スコアリング以前に候補から外れる理由。外れないなら`None`。"""
    if task.yaml_error:
        return REASON_YAML_ERROR
    if task.footprint_error:
        return REASON_INVALID_FOOTPRINT
    if StatusLabel.EXTERNAL_LOCK in task.status_labels:
        return REASON_EXTERNAL_LOCK
    if StatusLabel.BLOCKED_RECOMPUTE in task.status_labels:
        return REASON_BLOCKED_RECOMPUTE
    if task.issue_number in active_issue_numbers:
        return REASON_ALREADY_ACTIVE
    return None


def _partition_candidates(
    candidate_tasks: Sequence[TaskMetadata], run_state: RunState
) -> tuple[list[TaskMetadata], list[tuple[TaskMetadata, str]]]:
    """候補を「スコアリング対象」と「対象外＋その理由」に分ける。

    PR#665レビュー指摘(Codex P2): 対象外の候補を単に捨てると、`yaml_error`の
    タスクのようにapply時には実際に処理される（`_launch_selected_tasks`が
    `status:blocked-*`へ落とす）ものまでレポートから消え、「全候補の選定理由が
    観測できる」という本機能の主張が崩れる。運用者が「なぜ起動しなかったのか」を
    追えるよう、対象外も理由付きの未選出判定として残す。
    """
    active_issue_numbers = {int(k) for k in run_state.active_worktrees}
    eligible: list[TaskMetadata] = []
    excluded: list[tuple[TaskMetadata, str]] = []
    for task in candidate_tasks:
        reason = _ineligibility_reason(task, active_issue_numbers)
        if reason is None:
            eligible.append(task)
            continue
        excluded.append((task, reason))
    return eligible, sorted(excluded, key=lambda item: item[0].issue_number)


def _excluded_detail(task: TaskMetadata, reason: str) -> str:
    if reason == REASON_YAML_ERROR:
        if isinstance(task.yaml_error, str):
            return _first_detail_line(task.yaml_error)
        return "invalid footprint YAML block"
    if reason == REASON_INVALID_FOOTPRINT and task.footprint_error:
        return _first_detail_line(task.footprint_error)
    return ""


def _excluded_decision(
    task: TaskMetadata, reason: str, inputs: _ScoringInputs
) -> SchedulingDecision:
    """スコア対象外でも、診断に使うrankとcostは実値を保持する。"""
    estimate = inputs.estimates.get(task.subtask_id) or inputs.cost_model.estimate(task)
    return SchedulingDecision(
        issue_number=task.issue_number,
        subtask_id=task.subtask_id,
        mode=SCHEDULING_MODE_CRITICAL_PATH,
        score=0.0,
        components=ScoreComponents(),
        bottom_level=inputs.ranks.bottom_level_of(task.subtask_id),
        unlocked_count=inputs.ranks.unlocked_count(task.subtask_id),
        downstream_count=inputs.ranks.downstream_count(task.subtask_id),
        estimated_tokens=estimate.tokens,
        estimated_duration_seconds=estimate.duration_seconds,
        estimate_source=estimate.source,
        exact_bottom_level=inputs.ranks.exact_bottom_level,
        exact_downstream=inputs.ranks.exact_downstream,
        reason=reason,
        detail=_excluded_detail(task, reason),
    )


_MAX_CONFLICT_RESOURCES = 2


def _subtask_issue_numbers(
    known_tasks: Iterable[TaskMetadata] | None,
    candidate_tasks: Sequence[TaskMetadata],
) -> dict[str, int]:
    return {
        task.subtask_id: task.issue_number
        for task in (*(known_tasks or ()), *candidate_tasks)
        if task.subtask_id
    }


def _format_conflict_target(
    subtask_id: str,
    other: str,
    conflict_graph: ConflictGraph,
    issue_numbers: Mapping[str, int],
) -> str:
    issue_number = issue_numbers.get(other)
    label = f"#{issue_number} ({other})" if issue_number is not None else other
    pair = frozenset((subtask_id, other))
    resources = sorted(
        {
            resource
            for edge in conflict_graph.edges
            if edge.pair == pair
            for resource in edge.resources
        }
    )
    if not resources:
        return label
    shown = resources[:_MAX_CONFLICT_RESOURCES]
    remainder = len(resources) - len(shown)
    suffix = f", +{remainder}" if remainder else ""
    return f"{label} [{', '.join(shown)}{suffix}]"


def _conflict_detail_for_task(
    subtask_id: str,
    unavailable: set[str],
    conflict_graph: ConflictGraph | None,
    issue_numbers: Mapping[str, int],
) -> str:
    if conflict_graph is None:
        return ""
    conflicts = sorted(
        other for other in unavailable if conflict_graph.has_conflict(subtask_id, other)
    )
    if not conflicts:
        return ""
    entries = [
        _format_conflict_target(subtask_id, other, conflict_graph, issue_numbers)
        for other in conflicts
    ]
    return f"conflict: {', '.join(entries)}"


def _token_budget_exceeded_detail(
    token_budget: _TokenBudget,
    has_selected: bool,
    cost: int | None,
    projected_tokens: int,
) -> str:
    # 先頭1件はトークン予算で弾かない（ただし実行中タスクがある場合は免除しない）。
    if (
        token_budget.remaining is not None
        and (has_selected or not token_budget.exempt_first)
        and cost is not None
        and projected_tokens + cost > token_budget.remaining
    ):
        rem = max(0, token_budget.remaining - projected_tokens)
        return f"est={cost} > rem={rem}"
    return ""


def _slot_exhausted_detail_for(
    reason: str, decision: SchedulingDecision, quota_detail: str
) -> str:
    if reason == REASON_TOKEN_BUDGET:
        if decision.estimated_tokens is not None:
            return f"est={decision.estimated_tokens} > rem=0"
        return "token budget exhausted (rem=0)"
    return quota_detail


def _apply_resource_constraints(
    ranked: list[tuple[TaskMetadata, SchedulingDecision]],
    slots: int,
    token_budget: _TokenBudget,
    conflict_graph: ConflictGraph | None,
    active_subtask_ids: set[str] | None,
    slot_exhausted_reason: str = REASON_QUOTA_EXHAUSTED,
    subtask_issue_numbers: Mapping[str, int] | None = None,
    slot_exhausted_detail: str = "",
) -> SchedulingResult:
    """クオータ・競合・トークン予算の順に制約を当てて貪欲に選ぶ。"""
    unavailable = set(active_subtask_ids or ())
    issue_numbers = {
        **{task.subtask_id: task.issue_number for task, _ in ranked if task.subtask_id},
        **(subtask_issue_numbers or {}),
    }
    selected: list[TaskMetadata] = []
    decisions: list[SchedulingDecision] = []
    projected_tokens = 0

    for task, decision in ranked:
        if len(selected) >= slots:
            slot_detail = _slot_exhausted_detail_for(
                slot_exhausted_reason, decision, slot_exhausted_detail
            )
            decisions.append(
                replace(decision, reason=slot_exhausted_reason, detail=slot_detail)
            )
            continue
        if conflict_detail := _conflict_detail_for_task(
            task.subtask_id, unavailable, conflict_graph, issue_numbers
        ):
            decisions.append(
                replace(decision, reason=REASON_CONFLICT, detail=conflict_detail)
            )
            continue
        cost = decision.estimated_tokens
        if budget_detail := _token_budget_exceeded_detail(
            token_budget, bool(selected), cost, projected_tokens
        ):
            decisions.append(
                replace(decision, reason=REASON_TOKEN_BUDGET, detail=budget_detail)
            )
            continue
        selected.append(task)
        unavailable.add(task.subtask_id)
        projected_tokens += cost or 0
        decisions.append(replace(decision, selected=True, reason=REASON_SELECTED))

    return SchedulingResult(
        selected=selected, decisions=decisions, quota_slots_available=slots
    )


def _prepare_ranked_candidates(
    eligible: Sequence[TaskMetadata],
    candidate_tasks: Sequence[TaskMetadata],
    run_state: RunState,
    now: float,
    window_seconds: int,
    known_tasks: Iterable[TaskMetadata] | None,
    derived_inputs: tuple[SubTask, ...] | None,
) -> tuple[list[tuple[TaskMetadata, SchedulingDecision]], _ScoringInputs, CostModel]:
    cost_model = build_cost_model(run_state)
    inputs = _build_scoring_inputs(
        eligible,
        candidate_tasks,
        run_state,
        now,
        window_seconds,
        known_tasks,
        cost_model,
        derived_inputs,
    )
    ranked = _rank_candidates(eligible, run_state, now, inputs)
    return ranked, inputs, cost_model


def _slot_exhausted_reason(
    run_state: RunState,
    now: float,
    window_seconds: int,
    max_tokens_per_window: int | None,
) -> str:
    hard_token_budget = remaining_token_budget(
        run_state, now, window_seconds, max_tokens_per_window
    )
    if hard_token_budget is not None and hard_token_budget <= 0:
        return REASON_TOKEN_BUDGET
    return REASON_QUOTA_EXHAUSTED


def _quota_exhausted_detail(
    run_state: RunState,
    now: float,
    max_concurrent: int,
    max_launches_per_window: int | None,
    window_seconds: int,
    slots: int,
) -> str:
    active_count = len(run_state.active_worktrees)
    concurrent_remaining = max(0, max_concurrent - active_count)
    if max_launches_per_window is None:
        return f"concurrency limit ({active_count + slots}/{max_concurrent})"
    recent_count = sum(1 for t in run_state.launch_history if now - t < window_seconds)
    rate_remaining = max(0, max_launches_per_window - recent_count)
    if rate_remaining < concurrent_remaining:
        return (
            f"rate limit ({recent_count + slots}/{max_launches_per_window} per window)"
        )
    if concurrent_remaining < rate_remaining:
        return f"concurrency limit ({active_count + slots}/{max_concurrent})"
    return (
        f"concurrency limit ({active_count + slots}/{max_concurrent}), "
        f"rate limit ({recent_count + slots}/{max_launches_per_window} per window)"
    )


def _append_excluded_decisions(
    result: SchedulingResult,
    excluded: list[tuple[TaskMetadata, str]],
    inputs: _ScoringInputs,
) -> SchedulingResult:
    decisions = result.decisions + [
        _excluded_decision(task, reason, inputs) for task, reason in excluded
    ]
    return SchedulingResult(
        selected=result.selected,
        decisions=decisions,
        quota_slots_available=result.quota_slots_available,
    )


@dataclass(frozen=True)
class ScheduleRequest:
    """タスク選出入力パラメータオブジェクト（#1666）。"""

    candidate_tasks: Sequence[TaskMetadata]
    run_state: RunState
    now: float
    max_concurrent: int
    max_launches_per_window: int | None
    window_seconds: int
    max_tokens_per_window: int | None = None
    conflict_graph: ConflictGraph | None = None
    active_subtask_ids: set[str] | None = None
    known_tasks: Iterable[TaskMetadata] | None = None
    derived_inputs: tuple[SubTask, ...] | None = None


_SCHEDULE_OPTIONAL_FIELDS = frozenset(
    (
        "max_tokens_per_window",
        "conflict_graph",
        "active_subtask_ids",
        "known_tasks",
        "derived_inputs",
    )
)


def _resolve_schedule_request(
    request: ScheduleRequest | Sequence[TaskMetadata] | None,
    run_state: RunState | None,
    now: float | None,
    max_concurrent: int | None,
    max_launches_per_window: int | None,
    window_seconds: int | None,
    kwargs: dict[str, Any],
    fn_name: str,
) -> ScheduleRequest:
    opt = {k: kwargs.pop(k) for k in _SCHEDULE_OPTIONAL_FIELDS if k in kwargs}
    if isinstance(request, ScheduleRequest):
        if kwargs:
            unexpected = ", ".join(sorted(kwargs))
            raise TypeError(
                f"{fn_name}() got unexpected keyword argument(s): {unexpected}"
            )
        return replace(request, **opt) if opt else request
    candidates = kwargs.pop("candidate_tasks") if request is None else request
    if kwargs:
        unexpected = ", ".join(sorted(kwargs))
        raise TypeError(f"{fn_name}() got unexpected keyword argument(s): {unexpected}")
    assert run_state is not None and now is not None
    assert max_concurrent is not None and window_seconds is not None
    return ScheduleRequest(
        candidate_tasks=cast(Sequence[TaskMetadata], candidates),
        run_state=run_state,
        now=now,
        max_concurrent=max_concurrent,
        max_launches_per_window=max_launches_per_window,
        window_seconds=window_seconds,
        **opt,
    )


def _execute_schedule_request(req: ScheduleRequest) -> SchedulingResult:
    run_state = cast(RunState, vars(req)["run_state"])
    eligible, excluded = _partition_candidates(req.candidate_tasks, run_state)
    slots = quota_available(
        run_state,
        req.now,
        req.max_concurrent,
        req.max_launches_per_window,
        req.window_seconds,
        max_tokens_per_window=req.max_tokens_per_window,
    )
    ranked, inputs, cost_model = _prepare_ranked_candidates(
        eligible,
        req.candidate_tasks,
        run_state,
        req.now,
        req.window_seconds,
        req.known_tasks,
        req.derived_inputs,
    )
    result = _apply_resource_constraints(
        ranked,
        slots,
        _token_budget(
            run_state,
            req.now,
            req.window_seconds,
            req.max_tokens_per_window,
            cost_model,
        ),
        req.conflict_graph,
        req.active_subtask_ids,
        slot_exhausted_reason=_slot_exhausted_reason(
            run_state, req.now, req.window_seconds, req.max_tokens_per_window
        ),
        subtask_issue_numbers=_subtask_issue_numbers(
            req.known_tasks, req.candidate_tasks
        ),
        slot_exhausted_detail=_quota_exhausted_detail(
            run_state,
            req.now,
            req.max_concurrent,
            req.max_launches_per_window,
            req.window_seconds,
            slots,
        ),
    )
    return _append_excluded_decisions(result, excluded, inputs)


def select_tasks_with_decisions(
    request: ScheduleRequest | Sequence[TaskMetadata] | None = None,
    run_state: RunState | None = None,
    now: float | None = None,
    max_concurrent: int | None = None,
    max_launches_per_window: int | None = None,
    window_seconds: int | None = None,
    **kwargs: Any,
) -> SchedulingResult:
    """起動するタスクを選び、全候補分の選定理由付き内訳を併せて返す。

    `known_tasks`はPrecedence DAGを組み立てる母集団（通常はサイクルが見ている
    全タスク）。省略時は候補集合そのものを使う。
    """
    req = _resolve_schedule_request(
        request,
        run_state,
        now,
        max_concurrent,
        max_launches_per_window,
        window_seconds,
        kwargs,
        "select_tasks_with_decisions",
    )
    return _execute_schedule_request(req)


def select_next_tasks(
    request: ScheduleRequest | Sequence[TaskMetadata] | None = None,
    run_state: RunState | None = None,
    now: float | None = None,
    max_concurrent: int | None = None,
    max_launches_per_window: int | None = None,
    window_seconds: int | None = None,
    **kwargs: Any,
) -> list[TaskMetadata]:
    """選出されたタスクだけを返す薄いラッパー（選定理由が不要な呼び出し向け）。"""
    req = _resolve_schedule_request(
        request,
        run_state,
        now,
        max_concurrent,
        max_launches_per_window,
        window_seconds,
        kwargs,
        "select_next_tasks",
    )
    return select_tasks_with_decisions(req).selected
