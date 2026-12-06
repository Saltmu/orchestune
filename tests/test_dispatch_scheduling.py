"""#660: クリティカルパスとリソース制約を考慮したスケジューリングのテスト。"""

import pytest

from orchestune.dag.models import ConflictEdge, ConflictGraph
from orchestune.dispatch.cost_model import CostModel
from orchestune.dispatch.scoring import (
    MIN_PRIORITY_GAP,
    QUALITY_SPAN,
    SCHEDULING_MODE_CRITICAL_PATH,
    _reserved_token_estimate,
    decision_to_dict,
    reconcile_decisions_with_launches,
    remaining_token_budget,
    select_next_tasks,
    select_tasks_with_decisions,
)
from orchestune.ledger.run_state import CompletedWorktree, RunState
from orchestune.models import Task, Usage
from tests.dispatch_test_support import make_test_active_worktree

pytestmark = pytest.mark.integration

NOW = 1_800_000_000.0
CREATED_AT = "2026-01-01T00:00:00+00:00"


def _task(
    issue_number,
    subtask_id=None,
    priority="medium",
    depends_on=(),
    created_at=CREATED_AT,
    status_labels=("status:queued",),
    yaml_error=False,
    footprint_error=None,
    progress_partial=False,
):
    return Task(
        issue_number=issue_number,
        subtask_id=subtask_id or f"task-{issue_number}",
        footprint=(),
        symbols=(),
        risk=False,
        priority=priority,
        progress_partial=progress_partial,
        status_labels=status_labels,
        created_at=created_at,
        depends_on=depends_on,
        yaml_error=yaml_error,
        footprint_error=footprint_error,
    )


def _completed(issue_number, completed_at, total_tokens=None, duration=300.0):
    usage = (
        Usage(input_tokens=0, output_tokens=0, total_tokens=total_tokens)
        if total_tokens is not None
        else None
    )
    return CompletedWorktree(
        issue_number=issue_number,
        subtask_id=f"task-{issue_number}",
        branch=f"b{issue_number}",
        started_at=completed_at - duration,
        completed_at=completed_at,
        usage=usage,
    )


def _select(candidates, **kwargs):
    kwargs.setdefault("run_state", RunState())
    kwargs.setdefault("now", NOW)
    kwargs.setdefault("max_concurrent", 5)
    kwargs.setdefault("max_launches_per_window", 5)
    kwargs.setdefault("window_seconds", 3600)
    return select_tasks_with_decisions(candidates, **kwargs)


class TestCriticalPathPriority:
    def test_task_releasing_more_successors_wins_over_an_equal_priority_leaf(self):
        # 同priority・同時刻作成。issue番号のタイブレークではleafが勝つが、
        # 後続を2件解放するcontractの方がcritical path上の価値が高い。
        contract = _task(9, subtask_id="contract")
        leaf = _task(1, subtask_id="leaf")
        downstream = [
            _task(20, subtask_id="d1", depends_on=("contract",)),
            _task(21, subtask_id="d2", depends_on=("contract",)),
        ]

        result = _select(
            [leaf, contract],
            max_concurrent=1,
            known_tasks=[leaf, contract, *downstream],
        )

        assert result.selected == [contract]

    def test_priority_still_outranks_critical_path_position(self):
        # critical pathはpriorityを置き換えるものではなく、同順位の中の
        # 決め手として働く（bonusは正規化され[0,1]に収まる）。
        leaf = _task(1, subtask_id="leaf", priority="high")
        contract = _task(2, subtask_id="contract")
        downstream = [
            _task(20 + i, subtask_id=f"d{i}", depends_on=("contract",))
            for i in range(5)
        ]

        result = _select(
            [leaf, contract],
            max_concurrent=1,
            known_tasks=[leaf, contract, *downstream],
        )

        assert result.selected == [leaf]

    def test_longer_downstream_chain_wins_over_a_wider_shallow_one(self):
        deep = _task(1, subtask_id="deep")
        wide = _task(2, subtask_id="wide")
        known = [
            deep,
            wide,
            _task(10, subtask_id="deep1", depends_on=("deep",)),
            _task(11, subtask_id="deep2", depends_on=("deep1",)),
            _task(12, subtask_id="deep3", depends_on=("deep2",)),
            _task(13, subtask_id="wide1", depends_on=("wide",)),
        ]

        result = _select([wide, deep], max_concurrent=1, known_tasks=known)

        assert result.selected == [deep]

    def test_finished_downstream_tasks_do_not_inflate_the_rank(self):
        contract = _task(9, subtask_id="contract")
        leaf = _task(1, subtask_id="leaf")
        done_downstream = _task(
            20,
            subtask_id="d1",
            depends_on=("contract",),
            status_labels=("status:done",),
        )

        result = _select(
            [leaf, contract],
            max_concurrent=1,
            known_tasks=[leaf, contract, done_downstream],
        )

        assert result.selected == [leaf]

    def test_cycle_cannot_contribute_an_inexact_critical_path_bonus(self):
        # PR#665レビュー指摘の反例: p -> b, a <-> b, a -> x。
        # 循環によりbottom levelが厳密に求まらない場合は、グラフ全体で
        # critical-path項を中立化し、不正確な値でready候補を並べ替えない。
        predecessor = _task(9, subtask_id="p")
        leaf = _task(1, subtask_id="leaf")
        known = [
            predecessor,
            leaf,
            _task(20, subtask_id="b", depends_on=("p", "a")),
            _task(21, subtask_id="a", depends_on=("b",)),
            _task(22, subtask_id="x", depends_on=("a",)),
        ]

        result = _select([leaf, predecessor], max_concurrent=1, known_tasks=known)

        by_id = {d.subtask_id: d for d in result.decisions}
        assert by_id["p"].bottom_level == 0.0
        assert by_id["p"].components.critical_path == 0.0
        assert by_id["p"].components.unlock == 0.0
        assert by_id["p"].exact_bottom_level is False
        assert by_id["p"].exact_downstream is False
        assert by_id["leaf"].bottom_level == by_id["leaf"].estimated_duration_seconds
        assert by_id["leaf"].exact_bottom_level is True
        assert by_id["leaf"].exact_downstream is True


class TestResourceConstraints:
    def test_launch_window_ceiling_is_never_exceeded(self):
        candidates = [_task(i) for i in range(1, 6)]

        result = _select(candidates, max_launches_per_window=1)

        assert len(result.selected) == 1
        skipped = [d for d in result.decisions if not d.selected]
        assert {d.reason for d in skipped} == {"quota-exhausted"}

    def test_max_concurrent_ceiling_counts_active_worktrees(self):
        candidates = [_task(i) for i in range(1, 6)]

        result = _select(candidates, max_concurrent=2)

        assert len(result.selected) == 2

    def test_estimated_token_cost_bounds_a_batch_within_the_window(self):
        state = RunState(
            completed_worktrees=[_completed(1, NOW - 300, total_tokens=400)]
        )

        result = _select(
            [_task(2), _task(3)],
            run_state=state,
            max_tokens_per_window=1000,
        )

        assert [t.issue_number for t in result.selected] == [2]
        skipped = next(d for d in result.decisions if d.issue_number == 3)
        assert skipped.reason == "token-budget"
        assert skipped.estimated_tokens == 400

    def test_the_first_selection_is_never_blocked_by_the_token_budget(self):
        # 単体で上限を超える見積りのタスクしか無い場合でも、キューが
        # 永久に進まなくならないよう先頭1件は必ず起動できる。
        state = RunState(
            completed_worktrees=[_completed(1, NOW - 300, total_tokens=400)]
        )

        result = _select(
            [_task(2), _task(3)],
            run_state=state,
            max_tokens_per_window=500,
        )

        assert len(result.selected) == 1

    def test_hard_window_cap_still_stops_all_launches(self):
        state = RunState(
            completed_worktrees=[_completed(1, NOW - 300, total_tokens=1000)]
        )

        result = _select([_task(2)], run_state=state, max_tokens_per_window=1000)

        assert result.selected == []
        assert result.decisions[0].reason == "token-budget"

    def test_unknown_token_costs_degrade_to_no_filtering(self):
        state = RunState(completed_worktrees=[_completed(1, NOW - 300)])

        result = _select(
            [_task(2), _task(3)], run_state=state, max_tokens_per_window=10
        )

        assert len(result.selected) == 2
        assert all(d.estimated_tokens is None for d in result.decisions)

    def test_no_token_ceiling_means_no_token_budget(self):
        assert remaining_token_budget(RunState(), NOW, 3600, None) is None

    def test_remaining_budget_ignores_usage_outside_the_window(self):
        state = RunState(
            completed_worktrees=[_completed(1, NOW - 7200, total_tokens=900)]
        )

        assert remaining_token_budget(state, NOW, 3600, 1000) == 1000

    def test_conflicting_tasks_never_share_a_batch(self):
        conflicts = ConflictGraph(
            (ConflictEdge("task-1", "task-2", reason="similarity"),)
        )

        result = _select([_task(1), _task(2), _task(3)], conflict_graph=conflicts)

        assert [t.issue_number for t in result.selected] == [1, 3]
        blocked = next(d for d in result.decisions if d.issue_number == 2)
        assert blocked.reason == "conflict"

    def test_expensive_tasks_are_penalised_relative_to_cheap_ones(self):
        state = RunState(
            completed_worktrees=[
                _completed(1, NOW - 300, total_tokens=100_000),
                _completed(2, NOW - 300, total_tokens=100),
            ]
        )

        result = _select([_task(1), _task(2)], run_state=state, max_concurrent=1)

        assert [t.issue_number for t in result.selected] == [2]

    def test_repeatedly_reworked_tasks_are_penalised(self):
        state = RunState(
            completed_worktrees=[
                _completed(1, NOW - 300),
                _completed(1, NOW - 300),
                _completed(1, NOW - 300),
                _completed(2, NOW - 300),
            ]
        )

        result = _select([_task(1), _task(2)], run_state=state, max_concurrent=1)

        assert [t.issue_number for t in result.selected] == [2]


class TestFairness:
    def test_every_continuously_eligible_task_is_eventually_selected(self):
        # 「有限個の継続的にeligibleなタスクは、resourceが供給され続ける限り
        # 最終的に必ず選択される」——agingが非有界なため、bounded な
        # critical-path/価値項に勝つ時点が必ず訪れる。
        candidates = [
            _task(1, subtask_id="hub"),
            _task(2, subtask_id="plain-a"),
            _task(3, subtask_id="plain-b"),
            _task(4, subtask_id="plain-c", priority="low"),
        ]
        known = candidates + [
            _task(10 + i, subtask_id=f"d{i}", depends_on=("hub",)) for i in range(6)
        ]
        state = RunState()
        seen: set[str] = set()

        now = NOW
        for _ in range(60):
            result = _select(
                candidates,
                run_state=state,
                now=now,
                max_concurrent=1,
                max_launches_per_window=1,
                known_tasks=known,
            )
            assert result.selected, "resourceが供給されているのに何も選ばれなかった"
            task = result.selected[0]
            seen.add(task.subtask_id)
            now += 600.0
            state.completed_worktrees.append(_completed(task.issue_number, now))

        assert seen == {t.subtask_id for t in candidates}

    def test_a_starved_task_outscores_a_freshly_completed_high_value_one(self):
        hub = _task(1, subtask_id="hub")
        starved = _task(2, subtask_id="starved")
        known = [hub, starved] + [
            _task(10 + i, subtask_id=f"d{i}", depends_on=("hub",)) for i in range(4)
        ]
        state = RunState(completed_worktrees=[_completed(1, NOW - 60)])

        result = _select(
            [hub, starved], run_state=state, max_concurrent=1, known_tasks=known
        )

        assert result.selected == [starved]


class TestDeterminism:
    def test_identical_inputs_produce_identical_decisions(self):
        candidates = [_task(i) for i in range(1, 8)]
        known = candidates + [_task(30, subtask_id="d", depends_on=("task-3",))]
        state = RunState(completed_worktrees=[_completed(2, NOW - 900, 500)])

        first = _select(
            candidates, run_state=state, max_concurrent=3, known_tasks=known
        )
        second = _select(
            list(reversed(candidates)),
            run_state=state,
            max_concurrent=3,
            known_tasks=list(reversed(known)),
        )

        assert first.selected == second.selected
        assert sorted(first.decisions, key=lambda d: d.issue_number) == sorted(
            second.decisions, key=lambda d: d.issue_number
        )

    def test_large_candidate_sets_stay_within_the_search_bound(self):
        candidates = [_task(1)] + [
            _task(i, depends_on=(f"task-{i - 1}",)) for i in range(2, 601)
        ]

        result = _select(candidates, max_concurrent=2, known_tasks=candidates)

        assert len(result.selected) == 2
        assert len(result.decisions) == len(candidates)
        assert (
            result.selected
            == _select(candidates, max_concurrent=2, known_tasks=candidates).selected
        )


class TestObservability:
    def test_every_candidate_is_reported_exactly_once_with_a_reason(self):
        conflicts = ConflictGraph(
            (ConflictEdge("task-1", "task-2", reason="similarity"),)
        )
        candidates = [_task(i) for i in range(1, 5)]

        result = _select(candidates, max_concurrent=2, conflict_graph=conflicts)

        assert [d.issue_number for d in result.decisions] == [1, 2, 3, 4]
        assert {d.reason for d in result.decisions} <= {
            "selected",
            "conflict",
            "quota-exhausted",
            "token-budget",
        }

    def test_components_add_up_to_the_reported_score(self):
        known = [_task(1), _task(2), _task(10, subtask_id="d", depends_on=("task-1",))]

        result = _select([_task(1), _task(2)], known_tasks=known)

        for decision in result.decisions:
            assert decision.score == pytest.approx(decision.components.total)
            assert decision.mode == SCHEDULING_MODE_CRITICAL_PATH

    def test_decision_serialises_rank_and_estimated_cost(self):
        state = RunState(
            completed_worktrees=[_completed(1, NOW - 300, total_tokens=700)]
        )

        result = _select([_task(1)], run_state=state)

        payload = decision_to_dict(result.decisions[0])
        assert payload["subtask_id"] == "task-1"
        assert payload["bottom_level"] > 0
        assert payload["estimated_tokens"] == 700
        assert payload["estimated_duration_seconds"] == 300.0
        assert payload["reason"] == "selected"
        assert payload["components"]["critical_path"] >= 0.0

    def test_select_next_tasks_keeps_returning_a_plain_task_list(self):
        assert select_next_tasks(
            [_task(1)],
            RunState(),
            now=NOW,
            max_concurrent=1,
            max_launches_per_window=1,
            window_seconds=3600,
        ) == [_task(1)]


class TestPriorityOrderingInvariant:
    """PR#665レビュー指摘(Codex P2)の回帰防止。

    critical path/cost由来の項は、待ち時間が等しい候補同士でpriorityの順序を
    逆転させてはならない。逆転は「片方がbonus満額・もう片方がpenalty満額」で
    起きるため、判定すべきは片側のbonus合計ではなく候補**間**の差である。
    """

    def test_quality_terms_cannot_span_one_priority_step(self):
        assert QUALITY_SPAN < MIN_PRIORITY_GAP

    def test_cheap_high_fan_out_low_priority_loses_to_expensive_medium(self):
        # low側: 最長チェーン・最多後続・トークンほぼ0・試行1回
        hub = _task(1, subtask_id="hub", priority="low")
        # medium側: 後続なし・トークン最大・試行3回（＝penalty満額）
        costly = _task(2, subtask_id="costly", priority="medium")
        known = [
            hub,
            costly,
            _task(10, subtask_id="d1", depends_on=("hub",)),
            _task(11, subtask_id="d2", depends_on=("d1",)),
            _task(12, subtask_id="d3", depends_on=("d2",)),
        ]
        state = RunState(
            completed_worktrees=[
                _completed(1, NOW - 300, total_tokens=1),
                _completed(2, NOW - 300, total_tokens=100_000),
                _completed(2, NOW - 300, total_tokens=100_000),
                _completed(2, NOW - 300, total_tokens=100_000),
            ]
        )

        result = _select(
            [hub, costly], run_state=state, max_concurrent=1, known_tasks=known
        )

        assert result.selected == [costly]


class TestLaunchReconciliation:
    """PR#665レビュー指摘(Codex P2)の回帰防止。

    選出（scheduling）と実起動（launch）は別物であり、レポートは実際に起動された
    タスクだけを`✅ 起動`として扱わなければならない。
    """

    def _decisions(self):
        return _select([_task(1), _task(2)]).decisions

    def test_tasks_that_failed_to_launch_are_marked_launch_failed(self):
        decisions = self._decisions()
        assert [d.selected for d in decisions] == [True, True]

        reconciled = reconcile_decisions_with_launches(decisions, [_task(1)])

        assert reconciled[0].selected is True
        assert reconciled[0].reason == "selected"
        assert reconciled[1].selected is False
        assert reconciled[1].reason == "launch-failed"

    def test_already_skipped_decisions_keep_their_original_reason(self):
        conflicts = ConflictGraph(
            (ConflictEdge("task-1", "task-2", reason="similarity"),)
        )
        decisions = _select([_task(1), _task(2)], conflict_graph=conflicts).decisions

        reconciled = reconcile_decisions_with_launches(decisions, [_task(1)])

        assert [(d.selected, d.reason) for d in reconciled] == [
            (True, "selected"),
            (False, "conflict"),
        ]

    def test_a_fully_successful_launch_leaves_every_decision_untouched(self):
        decisions = self._decisions()

        assert (
            reconcile_decisions_with_launches(decisions, [_task(1), _task(2)])
            == decisions
        )


class TestUnknownTokenCostInvariant:
    """PR#665レビュー指摘(Claude)の回帰防止。

    「トークン量が不明な候補だけがpenalty 0で得をする」状態が起こらないこと。
    `CostModel`はfleet全体の中央値へ縮退するため、`tokens is None`は候補集合の
    全員で同時にしか成立しない——この前提が崩れると不明であることが有利に働く。
    """

    def test_a_task_without_its_own_usage_history_still_gets_a_fleet_estimate(self):
        # issue 1にだけusage記録があり、issue 2には無い状態でも「片方だけ不明」に
        # はならない（issue 2はfleet中央値を受け取る）。
        state = RunState(
            completed_worktrees=[_completed(1, NOW - 300, total_tokens=500)]
        )

        result = _select([_task(1), _task(2)], run_state=state)

        assert [d.estimated_tokens for d in result.decisions] == [500, 500]

    def test_when_no_usage_was_ever_recorded_every_token_penalty_is_zero(self):
        state = RunState(completed_worktrees=[_completed(1, NOW - 300)])

        result = _select([_task(1), _task(2)], run_state=state)

        assert all(d.estimated_tokens is None for d in result.decisions)
        assert all(d.components.token_penalty == 0.0 for d in result.decisions)

    def test_unknown_token_cost_is_never_mixed_with_known_ones(self):
        for state in (
            RunState(),
            RunState(completed_worktrees=[_completed(1, NOW - 300)]),
            RunState(completed_worktrees=[_completed(1, NOW - 300, total_tokens=900)]),
        ):
            decisions = _select(
                [_task(1), _task(2), _task(3)], run_state=state
            ).decisions
            unknown = [d.estimated_tokens is None for d in decisions]
            assert all(unknown) or not any(unknown)


class TestIneligibleCandidatesAreStillReported:
    """PR#665レビュー指摘(Codex P2)の回帰防止。

    スコアリング以前に候補から外れたタスクも、理由付きの未選出判定として
    レポートへ残さなければならない（特に`yaml_error`のタスクはapply時に
    実際に処理されるため、レポートから消えると運用者が追えなくなる）。
    """

    def test_yaml_error_candidate_is_reported_with_its_reason(self):
        broken = _task(2, yaml_error=True)

        result = _select([_task(1), broken])

        assert [t.issue_number for t in result.selected] == [1]
        excluded = next(d for d in result.decisions if d.issue_number == 2)
        assert excluded.selected is False
        assert excluded.reason == "yaml-error"
        assert excluded.score == 0.0

    def test_invalid_footprint_candidate_is_reported_with_its_reason(self):
        invalid = _task(2, footprint_error="bad path")

        result = _select([_task(1), invalid])

        assert [t.issue_number for t in result.selected] == [1]
        excluded = next(d for d in result.decisions if d.issue_number == 2)
        assert excluded.selected is False
        assert excluded.reason == "invalid-footprint"
        assert excluded.score == 0.0

    def test_ineligible_candidate_keeps_real_rank_and_cost_metadata(self):
        broken = _task(2, subtask_id="broken", yaml_error=True)
        child = _task(3, subtask_id="child", depends_on=("broken",))
        state = RunState(
            completed_worktrees=[
                _completed(99, NOW - 300, total_tokens=600, duration=900.0)
            ]
        )

        # known_tasksのスナップショットに候補自身が欠けていても、candidateとの和集合で
        # rank入力を作り、broken -> child の辺を復元する。
        result = _select([broken], run_state=state, known_tasks=[child])

        excluded = result.decisions[0]
        assert excluded.bottom_level == 1800.0
        assert excluded.unlocked_count == 1
        assert excluded.downstream_count == 1
        assert excluded.estimated_tokens == 600
        assert excluded.estimated_duration_seconds == 900.0
        assert excluded.estimate_source == "fleet-history"
        assert excluded.exact_bottom_level is True
        assert excluded.exact_downstream is True

    def test_externally_locked_candidate_is_reported(self):
        locked = _task(2, status_labels=("status:queued", "status:external-lock"))

        result = _select([_task(1), locked])

        assert result.selected == [_task(1)]
        assert (
            next(d for d in result.decisions if d.issue_number == 2).reason
            == "external-lock"
        )

    def test_blocked_recompute_candidate_is_reported(self):
        blocked = _task(2, status_labels=("status:queued", "status:blocked-recompute"))

        result = _select([_task(1), blocked])

        assert (
            next(d for d in result.decisions if d.issue_number == 2).reason
            == "blocked-recompute"
        )

    def test_already_active_candidate_is_reported(self):
        state = RunState(
            active_worktrees={
                "2": make_test_active_worktree(
                    2,
                    branch="b",
                    worktree_path="w",
                    pid=4_200_001,
                    started_at=NOW - 600,
                ),
            }
        )

        result = _select([_task(1), _task(2)], run_state=state)

        assert [t.issue_number for t in result.selected] == [1]
        assert (
            next(d for d in result.decisions if d.issue_number == 2).reason
            == "already-active"
        )

    def test_every_candidate_including_ineligible_ones_appears_exactly_once(self):
        candidates = [
            _task(1),
            _task(2, yaml_error=True),
            _task(3, status_labels=("status:queued", "status:external-lock")),
            _task(4),
        ]

        result = _select(candidates, max_concurrent=1)

        assert sorted(d.issue_number for d in result.decisions) == [1, 2, 3, 4]
        assert {d.reason for d in result.decisions} == {
            "selected",
            "yaml-error",
            "external-lock",
            "quota-exhausted",
        }

    def test_ineligible_candidates_do_not_consume_quota_slots(self):
        candidates = [
            _task(1, yaml_error=True),
            _task(2, yaml_error=True),
            _task(3),
            _task(4),
        ]

        result = _select(candidates, max_concurrent=2)

        assert [t.issue_number for t in result.selected] == [3, 4]

    def test_ineligible_decisions_carry_the_mode(self):
        result = _select([_task(1, yaml_error=True)])

        assert result.decisions[0].mode == SCHEDULING_MODE_CRITICAL_PATH


class TestTokenBudgetAcrossCycles:
    """PR#665レビュー指摘(Codex P2)の回帰防止。

    `remaining_token_budget`が数えるのは完了済みworktreeの実測消費だけ（#438
    からの既存仕様）なので、同じウィンドウ内でディスパッチャーが再実行されると
    前サイクルで起動した実行中タスクの消費が忘れられ、しかも毎回新しい
    「先頭1件の免除」が発行されてしまう。実行中の見込み消費を予約分として
    差し引き、予約がある間は免除枠を発行しないこと。
    """

    def _state(self, active=False):
        return RunState(
            # ウィンドウ内で実測400消費済み（上限1000に対して残600）。
            completed_worktrees=[_completed(9, NOW - 300, total_tokens=400)],
            active_worktrees=(
                {
                    "1": make_test_active_worktree(
                        1,
                        branch="b",
                        worktree_path="w",
                        pid=4_200_001,
                        started_at=NOW - 120,
                    )
                }
                if active
                else {}
            ),
        )

    def test_in_flight_launches_are_reserved_against_the_window(self):
        # 実行中のissue 1はfleet中央値400を消費すると見込まれるため、
        # バッチの残予算は 600 - 400 = 200。候補の見積り400は収まらない。
        result = _select(
            [_task(2)],
            run_state=self._state(active=True),
            max_concurrent=3,
            max_tokens_per_window=1000,
        )

        assert result.selected == []
        assert result.decisions[0].reason == "token-budget"

    def test_launch_time_reservation_does_not_shrink_with_a_mutating_fleet_median(self):
        # 起動時点ではtoken samples=[1000, 400, 0]で中央値400。その後、別の
        # タスクが0 tokenで完了してfleet中央値が200へ下がっても、実行中task-1の
        # 予約は起動時の400を維持する。候補task-2の固有見積り400を足すと上限600を
        # 超えるため、次サイクルでは起動しない。
        state = RunState(
            completed_worktrees=[
                _completed(90, NOW - 7200, total_tokens=1000),
                _completed(2, NOW - 7200, total_tokens=400),
                _completed(91, NOW - 7200, total_tokens=0),
                _completed(92, NOW - 300, total_tokens=0),
            ],
            active_worktrees={
                "1": make_test_active_worktree(
                    1,
                    branch="b",
                    worktree_path="w",
                    pid=4_200_001,
                    started_at=NOW - 120,
                    estimated_tokens=400,
                    token_estimate_recorded=True,
                )
            },
        )

        result = _select(
            [_task(2)],
            run_state=state,
            max_concurrent=3,
            max_tokens_per_window=600,
        )

        assert result.selected == []
        assert result.decisions[0].estimated_tokens == 400
        assert result.decisions[0].reason == "token-budget"

    def test_without_in_flight_launches_the_first_selection_is_still_exempt(self):
        result = _select(
            [_task(2)],
            run_state=self._state(active=False),
            max_concurrent=3,
            max_tokens_per_window=1000,
        )

        assert [t.issue_number for t in result.selected] == [2]

    def test_reservations_shrink_the_batch_rather_than_blocking_it_outright(self):
        # 予約400を引いても残る予算（上限2000 → 600+1000=1600のうち予約400で1200）
        # では、収まる範囲だけ起動する。
        result = _select(
            [_task(2), _task(3), _task(4), _task(5)],
            run_state=self._state(active=True),
            max_concurrent=5,
            max_tokens_per_window=2000,
        )

        # 残予算1200 / 見積り400 → 3件まで。
        assert [t.issue_number for t in result.selected] == [2, 3, 4]
        assert result.decisions[-1].reason == "token-budget"

    def test_an_in_flight_task_with_unknown_cost_reserves_nothing(self):
        # usage記録が皆無なら見積りも不明。根拠の無い予約で枠を潰さない。
        state = RunState(
            completed_worktrees=[_completed(9, NOW - 300)],
            active_worktrees={
                "1": make_test_active_worktree(
                    1,
                    branch="b",
                    worktree_path="w",
                    pid=4_200_001,
                    started_at=NOW - 120,
                )
            },
        )

        result = _select(
            [_task(2)],
            run_state=state,
            max_concurrent=3,
            max_tokens_per_window=1000,
        )

        assert [t.issue_number for t in result.selected] == [2]

    def test_recorded_unknown_reservation_stays_unknown_when_history_appears(self):
        # task-1の起動時には履歴が無く見積り不能だった。その後task-9のusageが
        # 記録されても、起動済みtask-1へfleet中央値400を遡及適用しない。
        state = RunState(
            completed_worktrees=[_completed(9, NOW - 300, total_tokens=400)],
            active_worktrees={
                "1": make_test_active_worktree(
                    1,
                    branch="b",
                    worktree_path="w",
                    pid=4_200_001,
                    started_at=NOW - 120,
                    estimated_tokens=None,
                    token_estimate_recorded=True,
                )
            },
        )

        result = _select(
            [_task(2)],
            run_state=state,
            max_concurrent=3,
            max_tokens_per_window=500,
        )

        assert [t.issue_number for t in result.selected] == [2]

    def test_no_token_ceiling_leaves_the_exemption_intact(self):
        result = _select(
            [_task(2)], run_state=self._state(active=True), max_concurrent=3
        )

        assert [t.issue_number for t in result.selected] == [2]


class _NestedOnlyActive:
    """flat fieldを持たず`core`/`launch`だけを公開するactive（view経由の読取を強制）。"""

    def __init__(self, active):
        self.core = active.core
        self.launch = active.launch


class TestReservedTokenEstimateReadsNestedViews:
    """#1128: 予約トークン見積りはflat fieldではなくnested viewから読む。"""

    @staticmethod
    def _state(**launch_overrides):
        active = make_test_active_worktree(1, **launch_overrides)
        return RunState(active_worktrees={"1": _NestedOnlyActive(active)})

    def test_recorded_estimate_is_reserved_as_is(self):
        state = self._state(estimated_tokens=400, token_estimate_recorded=True)
        assert _reserved_token_estimate(state, CostModel()) == 400

    def test_recorded_unknown_estimate_reserves_nothing(self):
        state = self._state(estimated_tokens=None, token_estimate_recorded=True)
        assert _reserved_token_estimate(state, CostModel()) == 0


class TestLaunchFailureReasonPropagation:
    """#1978: launch_tasks の失敗理由を run_scheduling_phase とレポートへ伝搬する。"""

    def test_apply_task_launches_records_error_message_and_hold_reasons(
        self, tmp_path, monkeypatch
    ) -> None:
        from unittest.mock import MagicMock

        from orchestune.dispatch.config.model import DispatcherConfig
        from orchestune.dispatch.launch import service as launch_service
        from orchestune.dispatch.launch.service import (
            TaskLaunchPlan,
            _apply_task_launches,
        )
        from orchestune.dispatch.worktree import LaunchResult

        t1, t2 = _task(11), _task(12)
        plans = [
            TaskLaunchPlan(
                task=t1,
                branch_name="claude/issue-11",
                base_branch_for_launch="main",
                base_branch_for_state="main",
            ),
            TaskLaunchPlan(
                task=t2,
                branch_name="claude/issue-12",
                base_branch_for_launch="main",
                base_branch_for_state="main",
            ),
        ]
        target = MagicMock()
        target.target_name = "claude-cli"
        config = DispatcherConfig(
            parent_issue_number=1,
            apply=True,
            run_state_path=tmp_path / "run_state.json",
            events_log_path=tmp_path / "events.jsonl",
            forge=MagicMock(),
            dispatch_target=target,
        )
        run_state = RunState(active_worktrees={})
        results = iter(
            [
                LaunchResult(
                    issue_number=11,
                    branch="claude/issue-11",
                    worktree_path="",
                    pid=None,
                    launched=False,
                    error_message="worktree creation failed\ndetailed trace",
                ),
                LaunchResult(
                    issue_number=12,
                    branch="claude/issue-12",
                    worktree_path="",
                    pid=None,
                    launched=False,
                    held=True,
                    error_message="provider busy",
                ),
            ]
        )

        class _Reserve:
            def __enter__(self):
                return lambda: None

            def __exit__(self, *args):
                return False

        monkeypatch.setattr(
            launch_service, "_launch_reservation", lambda *a, **k: _Reserve()
        )
        monkeypatch.setattr(
            launch_service, "_batch_launch_reservations", lambda *a, **k: _Reserve()
        )
        monkeypatch.setattr(
            launch_service, "prepare_journaled_target", lambda *a, **k: target
        )
        monkeypatch.setattr(
            launch_service, "_try_launch_with_progress", lambda *a, **k: next(results)
        )
        monkeypatch.setattr(
            launch_service, "_handle_launch_failure", lambda *a, **k: None
        )
        monkeypatch.setattr(launch_service, "save_run_state", lambda *a, **k: None)

        reasons: dict[int, str] = {}
        launched = _apply_task_launches(
            plans,
            run_state,
            NOW,
            config,
            claim_fn=MagicMock(),
            failure_reasons=reasons,
        )
        assert launched == []
        assert reasons == {
            11: "worktree creation failed\ndetailed trace",
            12: "provider busy",
        }

    def test_launch_tasks_result_is_tuple_compatible_and_immutable(self) -> None:
        from orchestune.dispatch.cycle.action_contracts import LaunchTasksResult

        t = _task(21)
        result: LaunchTasksResult = LaunchTasksResult(
            (t,), failure_reasons={22: "cli exit 1"}
        )
        assert result.failure_reasons == {22: "cli exit 1"}
        with pytest.raises(TypeError):
            result.failure_reasons[23] = "nope"  # type: ignore[index]
        assert isinstance(result, tuple)
        assert result == (t,)

    def test_run_scheduling_phase_propagates_failure_reasons_to_decisions_and_report(
        self, tmp_path
    ) -> None:
        from unittest.mock import MagicMock

        from orchestune.dispatch.config.model import DispatcherConfig
        from orchestune.dispatch.cycle.action_contracts import LaunchTasksResult
        from orchestune.dispatch.locks import ExternalLockScanResult
        from orchestune.dispatch.phase.scheduling import run_scheduling_phase
        from orchestune.dispatch.reporting.report import (
            CycleReport,
            _format_cycle_report_summary,
        )
        from orchestune.dispatch.scoring import (
            REASON_LAUNCH_FAILED,
            REASON_SELECTED,
            SchedulingDecision,
            SchedulingResult,
            ScoreComponents,
        )

        task = _task(31)
        ctx = MagicMock()
        ctx.config = DispatcherConfig(
            parent_issue_number=1,
            apply=True,
            run_state_path=tmp_path / "run_state.json",
            events_log_path=tmp_path / "events.jsonl",
            forge=MagicMock(),
        )
        ctx.active_issue_numbers.return_value = frozenset()
        ctx.all_tasks.return_value = (task,)
        ctx.done_issue_numbers.return_value = frozenset()
        ctx.ci_passed_pr_issue_numbers.return_value = frozenset()
        ctx.changes_requested_pr_issue_numbers.return_value = frozenset()
        ctx.dependency_assessment.return_value = MagicMock(
            blocked_by=(), unmerged_stackable=()
        )
        ctx.resolve_task_branch.return_value = MagicMock(
            branch=None, pr_number=None, base_branch=None
        )
        ctx.select_tasks.return_value = SchedulingResult(
            selected=[task],
            decisions=[
                SchedulingDecision(
                    issue_number=31,
                    subtask_id="task-31",
                    mode="throughput",
                    score=1.0,
                    components=ScoreComponents(),
                    selected=True,
                    reason=REASON_SELECTED,
                )
            ],
            quota_slots_available=1,
        )
        ctx.launch_tasks.return_value = LaunchTasksResult(
            (),
            failure_reasons={31: "worktree creation failed\nsecond line"},
        )

        phase_result = run_scheduling_phase(
            ctx,
            ExternalLockScanResult(to_lock=[], to_unlock=[]),
            deviation_events=[],
        )
        assert phase_result.selected == []
        assert len(phase_result.decisions) == 1
        decision = phase_result.decisions[0]
        assert decision.selected is False
        assert decision.reason == REASON_LAUNCH_FAILED
        assert decision.detail == "worktree creation failed"

        report = CycleReport(
            selected=[],
            lock_changes={"locked": [], "unlocked": []},
            deviation_events=[],
            completion_events=[],
            promotion_events=[],
            applied=True,
            scheduling_decisions=phase_result.decisions,
            quota_slots_available=1,
        )
        rendered = "\n".join(_format_cycle_report_summary(report))
        assert "worktree creation failed" in rendered

    def test_run_scheduling_phase_accepts_plain_tuple_launch_result(
        self, tmp_path
    ) -> None:
        from unittest.mock import MagicMock

        from orchestune.dispatch.config.model import DispatcherConfig
        from orchestune.dispatch.locks import ExternalLockScanResult
        from orchestune.dispatch.phase.scheduling import run_scheduling_phase
        from orchestune.dispatch.scoring import (
            REASON_LAUNCH_FAILED,
            REASON_SELECTED,
            SchedulingDecision,
            SchedulingResult,
            ScoreComponents,
        )

        task = _task(32)
        ctx = MagicMock()
        ctx.config = DispatcherConfig(
            parent_issue_number=1,
            apply=True,
            run_state_path=tmp_path / "run_state.json",
            events_log_path=tmp_path / "events.jsonl",
            forge=MagicMock(),
        )
        ctx.active_issue_numbers.return_value = frozenset()
        ctx.all_tasks.return_value = (task,)
        ctx.done_issue_numbers.return_value = frozenset()
        ctx.ci_passed_pr_issue_numbers.return_value = frozenset()
        ctx.changes_requested_pr_issue_numbers.return_value = frozenset()
        ctx.dependency_assessment.return_value = MagicMock(
            blocked_by=(), unmerged_stackable=()
        )
        ctx.resolve_task_branch.return_value = MagicMock(
            branch=None, pr_number=None, base_branch=None
        )
        ctx.select_tasks.return_value = SchedulingResult(
            selected=[task],
            decisions=[
                SchedulingDecision(
                    issue_number=32,
                    subtask_id="task-32",
                    mode="throughput",
                    score=1.0,
                    components=ScoreComponents(),
                    selected=True,
                    reason=REASON_SELECTED,
                )
            ],
            quota_slots_available=1,
        )
        ctx.launch_tasks.return_value = ()

        phase_result = run_scheduling_phase(
            ctx,
            ExternalLockScanResult(to_lock=[], to_unlock=[]),
            deviation_events=[],
        )
        assert phase_result.decisions[0].reason == REASON_LAUNCH_FAILED
        assert phase_result.decisions[0].detail == ""
