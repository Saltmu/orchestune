"""ディスパッチ選出の制約ソルバ（MWIS・貪欲法・トークン予算・競合整形）（#2293）。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Protocol, TypeVar, cast

from orchestune.dag.models import ConflictGraph
from orchestune.dispatch.cost_model import CostModel
from orchestune.ledger.run_state import RunState
from orchestune.task_metadata import TaskMetadata


class _ScoreComponentsLike(Protocol):
    @property
    def base_priority(self) -> float: ...
    @property
    def aging(self) -> float: ...


class _DecisionTLike(Protocol):
    @property
    def issue_number(self) -> int: ...
    @property
    def subtask_id(self) -> str: ...
    @property
    def score(self) -> float: ...
    @property
    def components(self) -> _ScoreComponentsLike: ...
    @property
    def estimated_tokens(self) -> int | None: ...


DecisionT = TypeVar("DecisionT", bound=_DecisionTLike)

REASON_SELECTED = "selected"
REASON_CONFLICT = "conflict"
REASON_QUOTA_EXHAUSTED = "quota-exhausted"
REASON_TOKEN_BUDGET = "token-budget"

_MAX_CONFLICT_RESOURCES = 2
_MWIS_MAX_BAND_CANDIDATES = 12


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
    reason: str, decision: DecisionT, quota_detail: str
) -> str:
    if reason == REASON_TOKEN_BUDGET:
        if decision.estimated_tokens is not None:
            return f"est={decision.estimated_tokens} > rem=0"
        return "token budget exhausted (rem=0)"
    return quota_detail


def _priority_band_key(
    task: TaskMetadata,
    decision: DecisionT,
    bounded_score_span: float,
) -> tuple[bool, float]:
    del task
    if decision.components.aging >= bounded_score_span:
        return (True, decision.score)
    return (False, decision.components.base_priority)


def _has_internal_conflict(
    band_eligible: Sequence[tuple[TaskMetadata, DecisionT]],
    conflict_graph: ConflictGraph,
) -> bool:
    for i, (task_a, _) in enumerate(band_eligible):
        for task_b, _ in band_eligible[i + 1 :]:
            if conflict_graph.has_conflict(task_a.subtask_id, task_b.subtask_id):
                return True
    return False


def _mwis_conflict_masks(
    band_eligible: Sequence[tuple[TaskMetadata, DecisionT]],
    conflict_graph: ConflictGraph,
) -> list[int]:
    n = len(band_eligible)
    masks = [0] * n
    for i in range(n):
        for j in range(i + 1, n):
            if conflict_graph.has_conflict(
                band_eligible[i][0].subtask_id, band_eligible[j][0].subtask_id
            ):
                masks[i] |= 1 << j
                masks[j] |= 1 << i
    return masks


def _select_band_mwis(
    band_eligible: Sequence[tuple[TaskMetadata, DecisionT]],
    rem_slots: int,
    token_budget: _TokenBudget,
    has_selected: bool,
    projected_tokens: int,
    conflict_graph: ConflictGraph,
) -> list[tuple[TaskMetadata, DecisionT]]:
    n = len(band_eligible)
    conflict_mask = _mwis_conflict_masks(band_eligible, conflict_graph)
    scores = [dec.score for _, dec in band_eligible]
    suffix_max = [0.0] * (n + 1)
    for i in range(n - 1, -1, -1):
        suffix_max[i] = suffix_max[i + 1] + max(0.0, scores[i])
    best_key: tuple[float, int, tuple[int, ...]] | None = None
    best_indices: tuple[int, ...] = ()

    def _dfs(idx: int, mask: int, chosen: list[int], s: float, tok: int) -> None:
        nonlocal best_key, best_indices
        if chosen:
            key = (
                round(s, 12),
                len(chosen),
                tuple(-band_eligible[k][0].issue_number for k in chosen),
            )
            if best_key is None or key > best_key:
                best_key, best_indices = key, tuple(chosen)
        if idx >= n or len(chosen) >= rem_slots:
            return
        if best_key is not None and round(s + suffix_max[idx], 12) < best_key[0]:
            return
        if not (conflict_mask[idx] & mask):
            cost = band_eligible[idx][1].estimated_tokens
            if not _token_budget_exceeded_detail(
                token_budget, has_selected or bool(chosen), cost, tok
            ):
                chosen.append(idx)
                _dfs(
                    idx + 1,
                    mask | (1 << idx),
                    chosen,
                    s + scores[idx],
                    tok + (cost or 0),
                )
                chosen.pop()
        _dfs(idx + 1, mask, chosen, s, tok)

    _dfs(0, 0, [], 0.0, projected_tokens)
    return [band_eligible[i] for i in best_indices]


def _select_band_greedy(
    band_eligible: Sequence[tuple[TaskMetadata, DecisionT]],
    rem_slots: int,
    token_budget: _TokenBudget,
    has_selected: bool,
    projected_tokens: int,
    conflict_graph: ConflictGraph | None,
) -> list[tuple[TaskMetadata, DecisionT]]:
    chosen: list[tuple[TaskMetadata, DecisionT]] = []
    chosen_ids: set[str] = set()
    cur_tokens = projected_tokens
    for task, decision in band_eligible:
        if len(chosen) >= rem_slots:
            break
        if conflict_graph is not None and any(
            conflict_graph.has_conflict(task.subtask_id, other) for other in chosen_ids
        ):
            continue
        cost = decision.estimated_tokens
        if _token_budget_exceeded_detail(
            token_budget, has_selected or bool(chosen), cost, cur_tokens
        ):
            continue
        chosen.append((task, decision))
        chosen_ids.add(task.subtask_id)
        cur_tokens += cost or 0
    return chosen


@dataclass(frozen=True)
class _ConstraintCtx:
    selected_count: int
    selected_ids: set[str]
    unavailable: set[str]
    projected_tokens: int
    slots: int
    token_budget: _TokenBudget
    conflict_graph: ConflictGraph | None
    slot_exhausted_reason: str
    issue_numbers: Mapping[str, int]
    slot_exhausted_detail: str


def _unselected_decision(
    task: TaskMetadata, decision: DecisionT, ctx: _ConstraintCtx
) -> DecisionT:
    if ctx.selected_count >= ctx.slots:
        if ctx.slots > 0 and (
            detail := _conflict_detail_for_task(
                task.subtask_id, ctx.selected_ids, ctx.conflict_graph, ctx.issue_numbers
            )
        ):
            return cast(
                DecisionT,
                replace(cast(Any, decision), reason=REASON_CONFLICT, detail=detail),
            )
        slot_detail = _slot_exhausted_detail_for(
            ctx.slot_exhausted_reason, decision, ctx.slot_exhausted_detail
        )
        return cast(
            DecisionT,
            replace(
                cast(Any, decision),
                reason=ctx.slot_exhausted_reason,
                detail=slot_detail,
            ),
        )
    if detail := _conflict_detail_for_task(
        task.subtask_id, ctx.unavailable, ctx.conflict_graph, ctx.issue_numbers
    ):
        return cast(
            DecisionT,
            replace(cast(Any, decision), reason=REASON_CONFLICT, detail=detail),
        )
    if detail := _token_budget_exceeded_detail(
        ctx.token_budget,
        ctx.selected_count > 0,
        decision.estimated_tokens,
        ctx.projected_tokens,
    ):
        return cast(
            DecisionT,
            replace(cast(Any, decision), reason=REASON_TOKEN_BUDGET, detail=detail),
        )
    slot_detail = _slot_exhausted_detail_for(
        ctx.slot_exhausted_reason, decision, ctx.slot_exhausted_detail
    )
    return cast(
        DecisionT,
        replace(
            cast(Any, decision), reason=ctx.slot_exhausted_reason, detail=slot_detail
        ),
    )


def _finalize_constraint_decisions(
    ranked: list[tuple[TaskMetadata, DecisionT]],
    selected: list[TaskMetadata],
    ctx: _ConstraintCtx,
) -> list[DecisionT]:
    selected_issues = {t.issue_number for t in selected}
    return [
        cast(
            DecisionT,
            replace(cast(Any, decision), selected=True, reason=REASON_SELECTED),
        )
        if task.issue_number in selected_issues
        else _unselected_decision(task, decision, ctx)
        for task, decision in ranked
    ]


def _select_band_candidates(
    band: Sequence[tuple[TaskMetadata, DecisionT]],
    rem_slots: int,
    unavailable: set[str],
    has_selected: bool,
    projected_tokens: int,
    token_budget: _TokenBudget,
    conflict_graph: ConflictGraph | None,
    issue_numbers: Mapping[str, int],
) -> list[tuple[TaskMetadata, DecisionT]]:
    band_eligible = [
        (task, dec)
        for task, dec in band
        if not _conflict_detail_for_task(
            task.subtask_id, unavailable, conflict_graph, issue_numbers
        )
        and not _token_budget_exceeded_detail(
            token_budget, has_selected, dec.estimated_tokens, projected_tokens
        )
    ]
    if (
        rem_slots >= 2
        and conflict_graph is not None
        and 2 <= len(band_eligible) <= _MWIS_MAX_BAND_CANDIDATES
        and _has_internal_conflict(band_eligible, conflict_graph)
    ):
        return _select_band_mwis(
            band_eligible,
            rem_slots,
            token_budget,
            has_selected,
            projected_tokens,
            conflict_graph,
        )
    return _select_band_greedy(
        band_eligible,
        rem_slots,
        token_budget,
        has_selected,
        projected_tokens,
        conflict_graph,
    )


def _group_priority_bands(
    ranked: list[tuple[TaskMetadata, DecisionT]],
    bounded_score_span: float,
) -> dict[tuple[bool, float], list[tuple[TaskMetadata, DecisionT]]]:
    bands: dict[tuple[bool, float], list[tuple[TaskMetadata, DecisionT]]] = {}
    for pair in ranked:
        bands.setdefault(_priority_band_key(*pair, bounded_score_span), []).append(pair)
    return bands


def _apply_resource_constraints(
    ranked: list[tuple[TaskMetadata, DecisionT]],
    slots: int,
    token_budget: _TokenBudget,
    conflict_graph: ConflictGraph | None,
    active_subtask_ids: set[str] | None,
    *,
    bounded_score_span: float,
    slot_exhausted_reason: str = REASON_QUOTA_EXHAUSTED,
    subtask_issue_numbers: Mapping[str, int] | None = None,
    slot_exhausted_detail: str = "",
) -> tuple[list[TaskMetadata], list[DecisionT]]:
    """クオータ・競合・トークン予算の順に制約を当て、同一帯はMWISで最適化する。"""
    unavailable = set(active_subtask_ids or ())
    issue_numbers = {
        **{t.subtask_id: t.issue_number for t, _ in ranked if t.subtask_id},
        **(subtask_issue_numbers or {}),
    }
    selected: list[TaskMetadata] = []
    projected_tokens = 0
    bands = _group_priority_bands(ranked, bounded_score_span)
    for key in sorted(bands, reverse=True):
        if (rem_slots := slots - len(selected)) <= 0:
            break
        chosen = _select_band_candidates(
            bands[key],
            rem_slots,
            unavailable,
            bool(selected),
            projected_tokens,
            token_budget,
            conflict_graph,
            issue_numbers,
        )
        for task, dec in chosen:
            selected.append(task)
            unavailable.add(task.subtask_id)
            projected_tokens += dec.estimated_tokens or 0
    ctx = _ConstraintCtx(
        len(selected), {t.subtask_id for t in selected}, unavailable, projected_tokens,
        slots, token_budget, conflict_graph, slot_exhausted_reason,
        issue_numbers, slot_exhausted_detail,
    )  # fmt: skip
    return selected, _finalize_constraint_decisions(ranked, selected, ctx)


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
