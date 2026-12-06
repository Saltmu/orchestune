from datetime import UTC

from orchestune.dag.models import ConflictEdge, ConflictGraph
from orchestune.dispatch.scoring import (
    Task,
    parse_task_from_issue,
    quota_available,
    select_next_tasks,
)
from orchestune.ledger.run_state import CompletedWorktree, RunState
from orchestune.models import Usage
from tests.dispatch_test_factories import (
    make_active_worktree as make_test_active_worktree,
)
from tests.dispatch_test_factories import (
    make_issue_record as _issue,
)
from tests.dispatch_test_factories import (
    make_task_record as _task,
)


class TestParseTaskFromIssue:
    def test_parses_footprint_and_symbols_from_body(self):
        issue = _issue(1, footprint=("src/foo.py", "src/bar.py"), symbols=("foo.Foo",))
        task = parse_task_from_issue(issue)
        assert task.footprint == ("src/foo.py", "src/bar.py")
        assert task.symbols == ("foo.Foo",)
        assert task.subtask_id == "task-a"

    def test_parses_shared_contract_metadata_from_body(self):
        issue = _issue(16)
        issue = _issue(
            issue.number,
            title=issue.title,
            body=issue.body.replace(
                "depends_on:\n  []\n",
                "depends_on:\n  []\nshared_contract: plugin-registry\n"
                "writes_shared_contract: true\n",
            ),
            labels=issue.labels,
            created_at=issue.created_at,
        )

        task = parse_task_from_issue(issue)

        assert task.shared_contract == "plugin-registry"
        assert task.writes_shared_contract is True

    def test_missing_footprint_block_defaults_to_empty(self):
        issue = _issue(2, body="no block here", labels=())
        task = parse_task_from_issue(issue)
        assert task.footprint == ()
        assert task.symbols == ()

    def test_priority_label_parsed(self):
        issue = _issue(3, labels=("status:queued", "priority:high"))
        assert parse_task_from_issue(issue).priority == "high"

    def test_priority_defaults_to_medium(self):
        issue = _issue(4, labels=("status:queued",))
        assert parse_task_from_issue(issue).priority == "medium"

    def test_unknown_priority_label_normalized_to_medium(self):
        # #206: 未知の priority:* ラベル(priority:critical等)は
        # BASE_PRIORITYに存在せず、そのままKeyErrorでcycle全体を
        # クラッシュさせていた。既定優先度(medium)へ正規化する。
        issue = _issue(13, labels=("status:queued", "priority:critical"))
        assert parse_task_from_issue(issue).priority == "medium"

    def test_unknown_priority_label_wins_regardless_of_order_after_valid(self):
        # レビュー指摘: 有効なラベルの後に未知ラベルが来ると、既存値が
        # 残ってしまい medium へフォールバックされない不具合があった。
        # ラベルの並び順に依存せず、未知ラベルが1つでもあれば medium に
        # 正規化されなければならない。
        issue = _issue(
            14, labels=("status:queued", "priority:high", "priority:critical")
        )
        assert parse_task_from_issue(issue).priority == "medium"

    def test_unknown_priority_label_wins_regardless_of_order_before_valid(self):
        issue = _issue(
            15, labels=("status:queued", "priority:critical", "priority:high")
        )
        assert parse_task_from_issue(issue).priority == "medium"

    def test_risk_label_parsed(self):
        issue = _issue(5, labels=("status:queued", "risk:flagged"))
        assert parse_task_from_issue(issue).risk is True

    def test_progress_partial_label_parsed(self):
        issue = _issue(6, labels=("status:queued", "progress:partial"))
        assert parse_task_from_issue(issue).progress_partial is True

    def test_depends_on_parsed_from_body(self):
        issue = _issue(7, depends_on=("task-a", "task-b"))
        assert parse_task_from_issue(issue).depends_on == ("task-a", "task-b")

    def test_non_iterable_depends_on_metadata_defaults_to_empty(self):
        issue = _issue(17)
        issue = _issue(
            issue.number,
            title=issue.title,
            body=issue.body.replace("depends_on:\n  []\n", "depends_on: 123\n"),
            labels=issue.labels,
            created_at=issue.created_at,
        )

        assert parse_task_from_issue(issue).depends_on == ()

    def test_depends_on_inline_empty_parsed_from_body(self):
        body = (
            "## Footprint\n"
            "```yaml\n"
            "subtask_id: task-a\n"
            "footprint: []\n"
            "symbols: []\n"
            "depends_on: []\n"
            "```\n"
        )
        issue = _issue(71, body=body, labels=())
        assert parse_task_from_issue(issue).depends_on == ()

    def test_missing_depends_on_defaults_to_empty(self):
        issue = _issue(8, body="no block here", labels=())
        assert parse_task_from_issue(issue).depends_on == ()

    def test_invalid_yaml_sets_yaml_error(self):
        body = (
            "## Footprint\n"
            "```yaml\n"
            "subtask_id: task-invalid\n"
            "footprint:\n"
            "  - [invalid-yaml-structure:\n"
            "```\n"
        )
        issue = _issue(9, body=body, labels=())
        task = parse_task_from_issue(issue)
        assert task.yaml_error is True
        assert task.subtask_id == ""

    def test_invalid_footprint_sets_footprint_error(self):
        body = (
            "## Footprint\n"
            "```yaml\n"
            "subtask_id: task-invalid-fp\n"
            "footprint:\n"
            "  - ../escape.py\n"
            "```\n"
        )
        issue = _issue(9, body=body, labels=())
        task = parse_task_from_issue(issue)
        assert task.yaml_error is False
        assert task.footprint_error is not None
        assert task.subtask_id == "task-invalid-fp"
        assert task.footprint == ()

    def test_parses_parent_number_from_issue(self):
        issue = _issue(10, body="no yaml", labels=(), parent={"number": 100})
        task = parse_task_from_issue(issue)
        assert task.parent_number == 100

    def test_falls_back_to_body_metadata_for_parent_number_when_native_absent(self):
        # #485: MCP-only環境等でネイティブSub-issue関係を作れなかった
        # Issueでも、Footprint YAMLフェンスのparent_issue_numberから
        # 親を復元できる。
        issue = _issue(
            13,
            body="```yaml\nsubtask_id: task-a\nparent_issue_number: 55\n```\n",
            labels=(),
            parent=None,
        )
        task = parse_task_from_issue(issue)
        assert task.parent_number == 55
        assert task.parent_state is None

    def test_native_parent_takes_precedence_over_body_metadata(self):
        issue = _issue(
            14,
            body="```yaml\nsubtask_id: task-a\nparent_issue_number: 55\n```\n",
            labels=(),
            parent={"number": 100, "state": "OPEN"},
        )
        task = parse_task_from_issue(issue)
        assert task.parent_number == 100
        assert task.parent_state == "OPEN"

    def test_self_parenting_native_parent_is_excluded(self):
        """#799/#802: `Task.parent_number`も`effective_parent_number`と同様、
        自分自身を親とする自己親化を除外しなければならない。"""
        issue = _issue(
            15, body="no yaml", labels=(), parent={"number": 15, "state": "OPEN"}
        )
        task = parse_task_from_issue(issue)
        assert task.parent_number is None
        assert task.parent_state is None

    def test_native_blocked_by_is_kept_as_issue_numbers(self):
        """#799: ネイティブ`blocked_by`はIssue番号のまま`native_depends_on`に
        保持し、本文の`depends_on`（subtask_id文字列）とは混ぜない
        （依存解決は`orchestune.dependencies.resolution`が担う）。
        """
        issue = _issue(11, body="no yaml", labels=(), blocked_by=(20, 30))
        task = parse_task_from_issue(issue)
        assert task.native_depends_on == (20, 30)
        assert task.depends_on == ()

    def test_body_depends_on_and_native_depends_on_are_independent(self):
        issue = _issue(
            12,
            body="```yaml\nsubtask_id: task-a\ndepends_on: [task-yaml-a]\n```\n",
            labels=(),
            blocked_by=(20,),
        )
        task = parse_task_from_issue(issue)
        assert task.depends_on == ("task-yaml-a",)
        assert task.native_depends_on == (20,)


class TestQuotaAvailable:
    def test_full_quota_when_state_empty(self):
        state = RunState(active_worktrees={}, launch_history=[])
        assert (
            quota_available(
                state,
                now=1_700_000_000.0,
                max_concurrent=2,
                max_launches_per_window=1,
                window_seconds=3600,
            )
            == 1
        )

    def test_zero_when_concurrent_limit_reached(self):
        state = RunState(
            active_worktrees={
                "1": make_test_active_worktree(
                    1,
                    branch="b1",
                    worktree_path="w1",
                    pid=4_200_001,
                    started_at=1_699_999_000.0,
                ),
                "2": make_test_active_worktree(
                    2,
                    branch="b2",
                    worktree_path="w2",
                    pid=4_200_002,
                    started_at=1_699_999_000.0,
                ),
            },
            launch_history=[],
        )
        assert (
            quota_available(
                state,
                now=1_700_000_000.0,
                max_concurrent=2,
                max_launches_per_window=5,
                window_seconds=3600,
            )
            == 0
        )

    def test_zero_when_launch_rate_exhausted_within_window(self):
        state = RunState(active_worktrees={}, launch_history=[1_699_998_000.0])
        assert (
            quota_available(
                state,
                now=1_700_000_000.0,
                max_concurrent=5,
                max_launches_per_window=1,
                window_seconds=3600,
            )
            == 0
        )

    def test_old_launches_outside_window_do_not_count(self):
        state = RunState(active_worktrees={}, launch_history=[1_699_000_000.0])
        assert (
            quota_available(
                state,
                now=1_700_000_000.0,
                max_concurrent=5,
                max_launches_per_window=1,
                window_seconds=3600,
            )
            == 1
        )


class TestSelectNextTasks:
    def test_greedily_selects_a_deterministic_non_conflicting_set(self):
        state = RunState(active_worktrees={}, launch_history=[])
        high = _task(1, priority="high")
        conflicting = _task(2, priority="medium")
        independent = _task(3, priority="low")
        conflicts = ConflictGraph(
            (ConflictEdge("task-1", "task-2", reason="similarity"),)
        )

        selected = select_next_tasks(
            [independent, conflicting, high],
            state,
            now=1_700_000_000.0,
            max_concurrent=3,
            max_launches_per_window=3,
            window_seconds=3600,
            conflict_graph=conflicts,
        )

        assert selected == [high, independent]

    def test_excludes_candidates_conflicting_with_an_active_task(self):
        state = RunState(
            active_worktrees={
                "1": make_test_active_worktree(
                    1,
                    branch="b",
                    worktree_path="w",
                    pid=4_200_001,
                    started_at=1_699_999_000.0,
                )
            },
            launch_history=[],
        )
        conflicting = _task(2, priority="high")
        independent = _task(3)
        conflicts = ConflictGraph(
            (ConflictEdge("task-1", "task-2", reason="similarity"),)
        )

        selected = select_next_tasks(
            [conflicting, independent],
            state,
            now=1_700_000_000.0,
            max_concurrent=3,
            max_launches_per_window=3,
            window_seconds=3600,
            conflict_graph=conflicts,
            active_subtask_ids={"task-1"},
        )

        assert selected == [independent]

    def test_risk_flagged_tasks_remain_eligible_for_dispatch(self):
        # risk:flagged is documentation-only visibility (docs/en/architecture.md
        # Human Approval Points, docs/en/status-labels.md); it must not act as
        # a third blocking gate that keeps otherwise-eligible tasks queued forever.
        state = RunState(active_worktrees={}, launch_history=[])
        safe = _task(1)
        risky = _task(2, risk=True, priority="high")
        selected = select_next_tasks(
            [safe, risky],
            state,
            now=1_700_000_000.0,
            max_concurrent=2,
            max_launches_per_window=2,
            window_seconds=3600,
        )
        assert risky in selected
        assert safe in selected

    def test_excludes_already_active_issue(self):
        state = RunState(
            active_worktrees={
                "1": make_test_active_worktree(
                    1,
                    branch="b",
                    worktree_path="w",
                    pid=4_200_001,
                    started_at=1_699_999_000.0,
                )
            },
            launch_history=[],
        )
        active_task = _task(1)
        other = _task(2)
        selected = select_next_tasks(
            [active_task, other],
            state,
            now=1_700_000_000.0,
            max_concurrent=5,
            max_launches_per_window=5,
            window_seconds=3600,
        )
        assert active_task not in selected
        assert other in selected

    def test_respects_quota_limit(self):
        state = RunState(active_worktrees={}, launch_history=[])
        tasks = [_task(i) for i in range(1, 5)]
        selected = select_next_tasks(
            tasks,
            state,
            now=1_700_000_000.0,
            max_concurrent=2,
            max_launches_per_window=5,
            window_seconds=3600,
        )
        assert len(selected) == 2

    def test_selects_by_descending_score_with_deterministic_tiebreak(self):
        state = RunState(active_worktrees={}, launch_history=[])
        low = _task(2, priority="low")
        high = _task(1, priority="high")
        selected = select_next_tasks(
            [low, high],
            state,
            now=1_700_000_000.0,
            max_concurrent=1,
            max_launches_per_window=5,
            window_seconds=3600,
        )
        assert selected == [high]

    def test_starved_higher_numbered_task_wins_over_frequently_retried_sibling(self):
        # #299相当のシナリオ: 同時刻作成・同priorityの2タスクがクオータ1枠を
        # 取り合うと、issue番号の大きい方が試行履歴に関わらず選出されない
        # ままになっていた。直近の試行履歴を見て、長らく未試行の方
        # （issue番号は大きい）を優先選出できることを確認する。
        now = 1_700_000_000.0
        same_created = "2026-01-01T00:00:00+00:00"
        frequently_retried = _task(1, created_at=same_created)
        starved = _task(2, created_at=same_created)

        state = RunState(
            active_worktrees={},
            launch_history=[],
            completed_worktrees=[
                CompletedWorktree(
                    issue_number=1,
                    subtask_id="task-1",
                    branch="b1",
                    started_at=now - 600,
                    completed_at=now - 300,
                ),
                CompletedWorktree(
                    issue_number=2,
                    subtask_id="task-2",
                    branch="b2",
                    started_at=now - 30000,
                    completed_at=now - 28800,
                ),
            ],
        )

        selected = select_next_tasks(
            [frequently_retried, starved],
            state,
            now=now,
            max_concurrent=1,
            max_launches_per_window=5,
            window_seconds=3600,
        )
        assert selected == [starved]

    def test_select_next_tasks_excludes_blocked_recompute(self):
        state = RunState(active_worktrees={}, launch_history=[])
        normal = _task(1)
        blocked = Task(
            issue_number=2,
            subtask_id="task-2",
            footprint=("src/bar.py",),
            symbols=(),
            risk=False,
            priority="medium",
            progress_partial=False,
            status_labels=("status:queued", "status:blocked-recompute"),
            created_at="2026-01-01T00:00:00+00:00",
            depends_on=(),
        )
        selected = select_next_tasks(
            [normal, blocked],
            state,
            now=1_700_000_000.0,
            max_concurrent=2,
            max_launches_per_window=5,
            window_seconds=3600,
        )
        assert normal in selected
        assert blocked not in selected


class TestLaunchQuotaPrimaryConcurrency:
    """#1154: 並行数が主軸。起動数上限は`None`=無効、`0`=起動禁止、正数=上限。"""

    NOW = 1_700_000_000.0

    def _quota(self, state, limit, window=3600, **kwargs):
        return quota_available(
            state,
            now=self.NOW,
            max_concurrent=kwargs.pop("max_concurrent", 2),
            max_launches_per_window=limit,
            window_seconds=window,
            **kwargs,
        )

    def test_unset_limit_ignores_recent_launch_history(self):
        state = RunState(active_worktrees={}, launch_history=[self.NOW - 10])
        assert self._quota(state, None) == 2

    def test_unset_limit_is_still_bounded_by_active_count(self):
        state = RunState(
            active_worktrees={
                "1": make_test_active_worktree(1, branch="b1", worktree_path="w1"),
                "2": make_test_active_worktree(2, branch="b2", worktree_path="w2"),
            },
            launch_history=[],
        )
        assert self._quota(state, None) == 0

    def test_zero_limit_prohibits_launch(self):
        state = RunState(active_worktrees={}, launch_history=[])
        assert self._quota(state, 0) == 0

    def test_unset_limit_does_not_bypass_token_budget(self):
        state = RunState(
            active_worktrees={},
            launch_history=[],
            completed_worktrees=[
                CompletedWorktree(
                    issue_number=9,
                    subtask_id="t9",
                    branch="b",
                    started_at=self.NOW - 50,
                    completed_at=self.NOW - 5,
                    usage=Usage(input_tokens=250, output_tokens=250, total_tokens=500),
                )
            ],
        )
        assert self._quota(state, None, max_tokens_per_window=100) == 0

    def test_positive_limit_boundary_is_exclusive_of_window_edge(self):
        inside = RunState(active_worktrees={}, launch_history=[self.NOW - 3599])
        edge = RunState(active_worktrees={}, launch_history=[self.NOW - 3600])
        assert self._quota(inside, 1) == 0
        assert self._quota(edge, 1) == 1

    def test_window_default_change_counts_90_minute_old_launch(self):
        state = RunState(active_worktrees={}, launch_history=[self.NOW - 5400])
        assert self._quota(state, 1, window=7200) == 0
        assert self._quota(state, 1, window=3600) == 1


class TestSharedDocumentConflictsInSelection:
    """#724: shared-document edges reuse the existing exclusion path."""

    def _graph(self):
        from orchestune.dag.documents import build_shared_document_conflicts
        from orchestune.dag.models import SubTask

        subtasks = [
            SubTask(
                id=f"task-{n}",
                description="",
                footprint=("docs/ja/usage.md",),
                symbols=(),
                depends_on=(),
                risk=False,
                risk_reasons=(),
            )
            for n in (1, 2, 3)
        ]
        return ConflictGraph(tuple(build_shared_document_conflicts(subtasks)))

    def test_same_batch_selects_only_one_document_writer(self):
        state = RunState(active_worktrees={}, launch_history=[])
        tasks = [_task(1), _task(2), _task(3)]

        selected = select_next_tasks(
            tasks,
            state,
            now=1_700_000_000.0,
            max_concurrent=3,
            max_launches_per_window=3,
            window_seconds=3600,
            conflict_graph=self._graph(),
        )

        assert len(selected) == 1

    def test_running_document_writer_blocks_candidates(self):
        state = RunState(
            active_worktrees={
                "1": make_test_active_worktree(
                    1,
                    branch="b",
                    worktree_path="w",
                    pid=4_200_001,
                    started_at=1_699_999_000.0,
                )
            },
            launch_history=[],
        )

        selected = select_next_tasks(
            [_task(2), _task(3)],
            state,
            now=1_700_000_000.0,
            max_concurrent=3,
            max_launches_per_window=3,
            window_seconds=3600,
            conflict_graph=self._graph(),
            active_subtask_ids={"task-1"},
        )

        assert selected == []


class TestScheduleRequestParameterObject:
    """#1666: select_next_tasks and select_tasks_with_decisions accept ScheduleRequest."""

    def test_select_with_schedule_request(self):
        import pytest

        from orchestune.dispatch.scoring import (
            ScheduleRequest,
            select_tasks_with_decisions,
        )

        state = RunState(active_worktrees={}, launch_history=[])
        high = _task(1, priority="high")
        low = _task(2, priority="low")
        request = ScheduleRequest(
            candidate_tasks=[low, high],
            run_state=state,
            now=1_700_000_000.0,
            max_concurrent=1,
            max_launches_per_window=5,
            window_seconds=3600,
        )
        assert select_next_tasks(request) == [high]
        result = select_tasks_with_decisions(request)
        assert result.selected == [high]
        assert len(result.decisions) == 2

        with pytest.raises(TypeError, match="unexpected keyword"):
            select_next_tasks(request, unexpected=1)


class TestConflictDecisionDetails:
    """#1962: REASON_CONFLICT 時に競合先のタスク情報を決定的な順序で記録する。"""

    def test_records_active_conflict_target_with_issue_number(self):
        from orchestune.dispatch.scoring import (
            REASON_CONFLICT,
            select_tasks_with_decisions,
        )

        active = Task(
            issue_number=1947,
            subtask_id="local-review-evidence-contract",
            footprint=("orchestune/complete/review.py",),
            symbols=(),
            risk=False,
            priority="medium",
            progress_partial=False,
            status_labels=("status:in-progress",),
            created_at="2026-01-01T00:00:00+00:00",
            depends_on=(),
        )
        candidate = Task(
            issue_number=1948,
            subtask_id="complete-local-review-gate",
            footprint=("orchestune/complete/review.py",),
            symbols=(),
            risk=False,
            priority="medium",
            progress_partial=False,
            status_labels=("status:queued",),
            created_at="2026-01-01T00:00:00+00:00",
            depends_on=(),
        )
        state = RunState(
            active_worktrees={
                "1947": make_test_active_worktree(
                    1947,
                    branch="b",
                    worktree_path="w",
                    pid=4_200_001,
                    started_at=1_699_999_000.0,
                )
            },
            launch_history=[],
        )
        conflicts = ConflictGraph(
            (
                ConflictEdge(
                    "local-review-evidence-contract",
                    "complete-local-review-gate",
                    reason="similarity",
                ),
            )
        )

        result = select_tasks_with_decisions(
            [candidate],
            state,
            now=1_700_000_000.0,
            max_concurrent=3,
            max_launches_per_window=3,
            window_seconds=3600,
            conflict_graph=conflicts,
            active_subtask_ids={"local-review-evidence-contract"},
            known_tasks=[active, candidate],
        )

        assert result.selected == []
        assert len(result.decisions) == 1
        assert result.decisions[0].reason == REASON_CONFLICT
        assert (
            result.decisions[0].detail
            == "conflict: #1947 (local-review-evidence-contract)"
        )

    def test_records_active_conflict_target_subtask_id_without_issue_number(self):
        from orchestune.dispatch.scoring import (
            REASON_CONFLICT,
            select_tasks_with_decisions,
        )

        state = RunState(active_worktrees={}, launch_history=[])
        candidate = _task(2)
        conflicts = ConflictGraph(
            (ConflictEdge("task-1", "task-2", reason="similarity"),)
        )

        result = select_tasks_with_decisions(
            [candidate],
            state,
            now=1_700_000_000.0,
            max_concurrent=3,
            max_launches_per_window=3,
            window_seconds=3600,
            conflict_graph=conflicts,
            active_subtask_ids={"task-1"},
        )

        assert result.decisions[0].reason == REASON_CONFLICT
        assert result.decisions[0].detail == "conflict: task-1"

    def test_records_same_batch_selected_conflict_target(self):
        from orchestune.dispatch.scoring import (
            REASON_CONFLICT,
            REASON_SELECTED,
            select_tasks_with_decisions,
        )

        state = RunState(active_worktrees={}, launch_history=[])
        high = _task(1, priority="high")
        conflicting = _task(2, priority="medium")
        conflicts = ConflictGraph(
            (ConflictEdge("task-1", "task-2", reason="similarity"),)
        )

        result = select_tasks_with_decisions(
            [conflicting, high],
            state,
            now=1_700_000_000.0,
            max_concurrent=3,
            max_launches_per_window=3,
            window_seconds=3600,
            conflict_graph=conflicts,
        )

        by_issue = {d.issue_number: d for d in result.decisions}
        assert by_issue[1].reason == REASON_SELECTED
        assert by_issue[1].detail == ""
        assert by_issue[2].reason == REASON_CONFLICT
        assert by_issue[2].detail == "conflict: #1 (task-1)"

    def test_records_multiple_conflict_targets_in_deterministic_sorted_order(self):
        from orchestune.dispatch.scoring import (
            REASON_CONFLICT,
            select_tasks_with_decisions,
        )

        state = RunState(active_worktrees={}, launch_history=[])
        candidate = _task(2)
        conflicts = ConflictGraph(
            (
                ConflictEdge("task-z", "task-2", reason="similarity"),
                ConflictEdge("task-a", "task-2", reason="similarity"),
                ConflictEdge("task-m", "task-2", reason="similarity"),
            )
        )

        result = select_tasks_with_decisions(
            [candidate],
            state,
            now=1_700_000_000.0,
            max_concurrent=3,
            max_launches_per_window=3,
            window_seconds=3600,
            conflict_graph=conflicts,
            active_subtask_ids={"task-z", "task-a", "task-m"},
        )

        assert result.decisions[0].reason == REASON_CONFLICT
        assert result.decisions[0].detail == "conflict: task-a, task-m, task-z"

    def test_records_conflict_resources_when_present(self):
        from orchestune.dispatch.scoring import (
            REASON_CONFLICT,
            select_tasks_with_decisions,
        )

        state = RunState(active_worktrees={}, launch_history=[])
        candidate = _task(2)
        conflicts = ConflictGraph(
            (
                ConflictEdge(
                    "task-1",
                    "task-2",
                    reason="shared-document",
                    resources=("docs/c.md", "docs/a.md", "docs/b.md"),
                ),
            )
        )

        result = select_tasks_with_decisions(
            [candidate],
            state,
            now=1_700_000_000.0,
            max_concurrent=3,
            max_launches_per_window=3,
            window_seconds=3600,
            conflict_graph=conflicts,
            active_subtask_ids={"task-1"},
        )

        assert result.decisions[0].reason == REASON_CONFLICT
        assert (
            result.decisions[0].detail == "conflict: task-1 [docs/a.md, docs/b.md, +1]"
        )

    def test_decision_to_dict_includes_detail_only_when_non_empty(self):
        from orchestune.dispatch.scoring import (
            REASON_CONFLICT,
            REASON_SELECTED,
            SchedulingDecision,
            ScoreComponents,
            decision_to_dict,
        )

        selected_payload = decision_to_dict(
            SchedulingDecision(
                issue_number=1,
                subtask_id="task-1",
                mode="critical-path",
                score=1.0,
                components=ScoreComponents(),
                selected=True,
                reason=REASON_SELECTED,
            )
        )
        conflict_payload = decision_to_dict(
            SchedulingDecision(
                issue_number=2,
                subtask_id="task-2",
                mode="critical-path",
                score=0.5,
                components=ScoreComponents(),
                selected=False,
                reason=REASON_CONFLICT,
                detail="conflict: #1 (task-1)",
            )
        )
        assert "detail" not in selected_payload
        assert conflict_payload["detail"] == "conflict: #1 (task-1)"


class TestRemainingSkipDecisionDetails:
    """#1966: yaml-error / invalid-footprint / launch-failed / token-budget / quota-exhausted の詳細を記録する。"""

    def test_yaml_and_footprint_errors_record_detail(self):
        from orchestune.dispatch.scoring import (
            REASON_INVALID_FOOTPRINT,
            REASON_YAML_ERROR,
            select_tasks_with_decisions,
        )

        bad_yaml = Task(
            10,
            "",
            (),
            (),
            False,
            "medium",
            False,
            ("status:queued",),
            "2026-01-01T00:00:00+00:00",
            (),
            yaml_error=True,
        )
        bad_fp = Task(
            11,
            "task-11",
            (),
            (),
            False,
            "medium",
            False,
            ("status:queued",),
            "2026-01-01T00:00:00+00:00",
            (),
            footprint_error="path traversal not allowed: ../escape.py\nsecond line ignored",
        )
        result = select_tasks_with_decisions(
            [bad_yaml, bad_fp],
            RunState(),
            now=1_700_000_000.0,
            max_concurrent=2,
            max_launches_per_window=5,
            window_seconds=3600,
        )
        by_issue = {d.issue_number: d for d in result.decisions}
        assert by_issue[10].reason == REASON_YAML_ERROR
        assert by_issue[10].detail == "invalid footprint YAML block"
        assert by_issue[11].reason == REASON_INVALID_FOOTPRINT
        assert by_issue[11].detail == "path traversal not allowed: ../escape.py"

    def test_token_budget_records_estimated_and_remaining_detail(self):
        from orchestune.dispatch.scoring import (
            REASON_TOKEN_BUDGET,
            select_tasks_with_decisions,
        )

        now = 1_700_000_000.0
        w1 = CompletedWorktree(
            1, "task-1", "b1", now - 5000, now - 4000, usage=Usage(200, 200, 400)
        )
        w2 = CompletedWorktree(
            2, "task-2", "b2", now - 5000, now - 4000, usage=Usage(300, 300, 600)
        )
        res = select_tasks_with_decisions(
            [_task(1, priority="high"), _task(2, priority="low")],
            RunState(completed_worktrees=[w1, w2]),
            now=now,
            max_concurrent=2,
            max_launches_per_window=5,
            window_seconds=3600,
            max_tokens_per_window=700,
        )
        by_issue = {d.issue_number: d for d in res.decisions}
        assert by_issue[2].reason == REASON_TOKEN_BUDGET
        assert by_issue[2].detail == "est=600 > rem=300"

        w_recent = CompletedWorktree(
            1, "task-1", "b1", now - 100, now - 10, usage=Usage(300, 300, 600)
        )
        hard = select_tasks_with_decisions(
            [_task(1)],
            RunState(completed_worktrees=[w_recent]),
            now=now,
            max_concurrent=2,
            max_launches_per_window=5,
            window_seconds=3600,
            max_tokens_per_window=500,
        )
        assert hard.decisions[0].reason == REASON_TOKEN_BUDGET
        assert hard.decisions[0].detail == "est=600 > rem=0"

    def test_quota_exhausted_records_concurrency_and_rate_limit_details(self):
        from orchestune.dispatch.scoring import (
            REASON_QUOTA_EXHAUSTED,
            select_tasks_with_decisions,
        )

        now = 1_700_000_000.0
        conc_state = RunState(
            active_worktrees={
                "9": make_test_active_worktree(9, branch="b9", worktree_path="w9")
            }
        )
        conc = select_tasks_with_decisions(
            [_task(1, priority="high"), _task(2, priority="low")],
            conc_state,
            now=now,
            max_concurrent=2,
            max_launches_per_window=5,
            window_seconds=3600,
        )
        by_issue = {d.issue_number: d for d in conc.decisions}
        assert by_issue[2].reason == REASON_QUOTA_EXHAUSTED
        assert by_issue[2].detail == "concurrency limit (2/2)"

        rate = select_tasks_with_decisions(
            [_task(1)],
            RunState(launch_history=[now - 60]),
            now=now,
            max_concurrent=4,
            max_launches_per_window=1,
            window_seconds=3600,
        )
        assert rate.decisions[0].reason == REASON_QUOTA_EXHAUSTED
        assert rate.decisions[0].detail == "rate limit (1/1 per window)"

    def test_reconcile_decisions_with_launches_records_optional_failure_reason(self):
        from orchestune.dispatch.scoring import (
            REASON_LAUNCH_FAILED,
            REASON_SELECTED,
            SchedulingDecision,
            ScoreComponents,
            reconcile_decisions_with_launches,
        )

        d1 = SchedulingDecision(
            1,
            "task-1",
            "critical-path",
            2.0,
            ScoreComponents(),
            selected=True,
            reason=REASON_SELECTED,
        )
        d2 = SchedulingDecision(
            2,
            "task-2",
            "critical-path",
            1.0,
            ScoreComponents(),
            selected=True,
            reason=REASON_SELECTED,
        )
        reconciled = reconcile_decisions_with_launches(
            [d1, d2],
            [_task(1)],
            failure_reasons={2: "worktree creation failed\nmore details"},
        )
        assert reconciled[1].reason == REASON_LAUNCH_FAILED
        assert reconciled[1].detail == "worktree creation failed"
        assert reconcile_decisions_with_launches([d1, d2], [_task(1)])[1].detail == ""


class TestLocalCycleAndBandedMwis:
    """#2230: 局所閉路時の独立サブグラフランク維持と同一帯MWIS最適化。"""

    def test_local_cycle_preserves_independent_subgraph_ranks(self):
        from orchestune.dag.models import SubTask
        from orchestune.dispatch.critical_path import compute_precedence_ranks
        from orchestune.dispatch.scoring import select_tasks_with_decisions

        def _st(sid: str, deps: tuple[str, ...] = ()) -> SubTask:
            return SubTask(
                id=sid,
                description="",
                footprint=(),
                symbols=(),
                risk=False,
                risk_reasons=(),
                depends_on=deps,
            )

        # A <-> B, U -> A, and independent chain X -> Y -> Z
        subtasks = (
            _st("A", ("B", "U")),
            _st("B", ("A",)),
            _st("U"),
            _st("X"),
            _st("Y", ("X",)),
            _st("Z", ("Y",)),
        )
        ranks = compute_precedence_ranks(subtasks)
        assert {"A", "B", "U"} <= ranks.tainted_nodes
        assert {"X", "Y", "Z"}.isdisjoint(ranks.tainted_nodes)
        for node in ("A", "B", "U"):
            assert ranks.bottom_level_of(node) == 0.0
            assert ranks.is_bottom_level_exact(node) is False
        assert ranks.bottom_level_of("X") == 3.0
        assert ranks.bottom_level_of("Y") == 2.0
        assert ranks.bottom_level_of("Z") == 1.0
        assert ranks.downstream_count("X") == 2
        assert ranks.downstream_count("Y") == 1
        assert ranks.downstream_count("Z") == 0
        for node in ("X", "Y", "Z"):
            assert ranks.is_bottom_level_exact(node) is True

        now = 1_700_000_000.0
        t_u = _task(1, subtask_id="U", created_at="2026-01-01T00:00:00+00:00")
        t_a = _task(
            2,
            subtask_id="A",
            depends_on=("B", "U"),
            created_at="2026-01-01T00:00:00+00:00",
        )
        t_b = _task(
            3, subtask_id="B", depends_on=("A",), created_at="2026-01-01T00:00:00+00:00"
        )
        t_x = _task(4, subtask_id="X", created_at="2026-01-01T00:00:00+00:00")
        t_z_leaf = _task(
            5, subtask_id="Z", depends_on=("Y",), created_at="2026-01-01T00:00:00+00:00"
        )
        t_y = _task(
            6, subtask_id="Y", depends_on=("X",), created_at="2026-01-01T00:00:00+00:00"
        )

        res = select_tasks_with_decisions(
            [t_z_leaf, t_x],
            RunState(),
            now=now,
            max_concurrent=1,
            max_launches_per_window=1,
            window_seconds=3600,
            known_tasks=[t_u, t_a, t_b, t_x, t_y, t_z_leaf],
            derived_inputs=subtasks,
        )
        assert [t.subtask_id for t in res.selected] == ["X"]

    def test_mwis_selects_higher_total_weight_independent_pair_within_same_band(self):
        from orchestune.dispatch.scoring import (
            REASON_CONFLICT,
            select_tasks_with_decisions,
        )

        now = 1_700_000_000.0
        # Same medium band: A has slightly higher aging (0.4 -> ~2.4) but conflicts with B & C;
        # B (aging ~0.2 -> ~2.2) and C (aging ~0.1 -> ~2.1) are independent.
        t_a = _task(
            1,
            subtask_id="task-a",
            priority="medium",
            created_at="2026-01-01T00:00:00+00:00",
        )
        t_b = _task(
            2,
            subtask_id="task-b",
            priority="medium",
            created_at="2026-01-01T00:12:00+00:00",
        )
        t_c = _task(
            3,
            subtask_id="task-c",
            priority="medium",
            created_at="2026-01-01T00:18:00+00:00",
        )
        conflicts = ConflictGraph(
            (
                ConflictEdge(
                    "task-a", "task-b", reason="footprint", resources=("f1.py",)
                ),
                ConflictEdge(
                    "task-a", "task-c", reason="footprint", resources=("f2.py",)
                ),
            )
        )

        res = select_tasks_with_decisions(
            [t_a, t_b, t_c],
            RunState(),
            now=now,
            max_concurrent=2,
            max_launches_per_window=2,
            window_seconds=3600,
            conflict_graph=conflicts,
        )
        assert [t.subtask_id for t in res.selected] == ["task-b", "task-c"]
        by_id = {d.subtask_id: d for d in res.decisions}
        assert by_id["task-a"].reason == REASON_CONFLICT

    def test_priority_hierarchy_and_starvation_not_inverted_by_mwis(self):
        from orchestune.dispatch.scoring import (
            BOUNDED_SCORE_SPAN,
            select_tasks_with_decisions,
        )

        # Case 1: 1 high vs 2 independent mediums (high conflicts with both) -> [high]
        t_high = _task(1, subtask_id="t-high", priority="high")
        t_med1 = _task(2, subtask_id="t-med1", priority="medium")
        t_med2 = _task(3, subtask_id="t-med2", priority="medium")
        conflicts = ConflictGraph(
            (
                ConflictEdge(
                    "t-high", "t-med1", reason="footprint", resources=("a.py",)
                ),
                ConflictEdge(
                    "t-high", "t-med2", reason="footprint", resources=("b.py",)
                ),
            )
        )
        res_prio = select_tasks_with_decisions(
            [t_high, t_med1, t_med2],
            RunState(),
            now=1_700_000_000.0,
            max_concurrent=2,
            max_launches_per_window=2,
            window_seconds=3600,
            conflict_graph=conflicts,
        )
        assert [t.subtask_id for t in res_prio.selected] == ["t-high"]

        # Case 2: starving low task (aging >= BOUNDED_SCORE_SPAN) vs 2 independent highs
        starving_wait = int((BOUNDED_SCORE_SPAN + 1.0) * 3600)
        from datetime import datetime

        now = 1_700_000_000.0
        old_iso = datetime.fromtimestamp(now - starving_wait, tz=UTC).isoformat()
        new_iso = datetime.fromtimestamp(now - 60, tz=UTC).isoformat()
        t_starving = _task(
            10, subtask_id="t-starve", priority="low", created_at=old_iso
        )
        t_h1 = _task(11, subtask_id="t-h1", priority="high", created_at=new_iso)
        t_h2 = _task(12, subtask_id="t-h2", priority="high", created_at=new_iso)
        starve_conflicts = ConflictGraph(
            (
                ConflictEdge(
                    "t-starve", "t-h1", reason="footprint", resources=("x.py",)
                ),
                ConflictEdge(
                    "t-starve", "t-h2", reason="footprint", resources=("y.py",)
                ),
            )
        )
        res_starve = select_tasks_with_decisions(
            [t_starving, t_h1, t_h2],
            RunState(),
            now=now,
            max_concurrent=2,
            max_launches_per_window=2,
            window_seconds=3600,
            conflict_graph=starve_conflicts,
        )
        assert [t.subtask_id for t in res_starve.selected] == ["t-starve"]

    def test_mwis_falls_back_to_greedy_when_band_exceeds_max_candidates(self):
        from orchestune.dispatch.scoring import (
            _MWIS_MAX_BAND_CANDIDATES,
            select_tasks_with_decisions,
        )

        # Create _MWIS_MAX_BAND_CANDIDATES + 1 tasks in the same band.
        # Task 1 has highest score (oldest) and conflicts with 2 & 3; greedy picks 1 (and 4..).
        tasks = [
            _task(
                i,
                subtask_id=f"t-{i}",
                priority="medium",
                created_at=f"2026-01-01T00:{i:02d}:00+00:00",
            )
            for i in range(1, _MWIS_MAX_BAND_CANDIDATES + 2)
        ]
        conflicts = ConflictGraph(
            (
                ConflictEdge("t-1", "t-2", reason="footprint", resources=("a.py",)),
                ConflictEdge("t-1", "t-3", reason="footprint", resources=("b.py",)),
            )
        )
        res = select_tasks_with_decisions(
            tasks,
            RunState(),
            now=1_700_000_000.0,
            max_concurrent=2,
            max_launches_per_window=2,
            window_seconds=3600,
            conflict_graph=conflicts,
        )
        # Greedy picks t-1 (highest score) and then t-4 (first non-conflicting after t-2, t-3)
        assert [t.subtask_id for t in res.selected] == ["t-1", "t-4"]

    def test_starvation_eligible_bands_preserve_unbounded_aging_order(self):
        from datetime import datetime

        from orchestune.dispatch.scoring import select_tasks_with_decisions

        now = 1_700_000_000.0
        low_iso = datetime.fromtimestamp(now - 100 * 3600, tz=UTC).isoformat()
        high_iso = datetime.fromtimestamp(now - 10 * 3600, tz=UTC).isoformat()
        t_low = _task(1, subtask_id="t-low", priority="low", created_at=low_iso)
        t_high = _task(2, subtask_id="t-high", priority="high", created_at=high_iso)
        res = select_tasks_with_decisions(
            [t_high, t_low],
            RunState(),
            now=now,
            max_concurrent=1,
            max_launches_per_window=1,
            window_seconds=3600,
        )
        assert [t.subtask_id for t in res.selected] == ["t-low"]
