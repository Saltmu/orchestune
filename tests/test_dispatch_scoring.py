from orchestune.dag.models import ConflictEdge, ConflictGraph
from orchestune.dispatch.scoring import (
    Task,
    parse_task_from_issue,
    quota_available,
    select_next_tasks,
)
from orchestune.ledger.run_state import CompletedWorktree, RunState
from orchestune.models import IssueRecord, Usage
from tests.dispatch_test_support import make_test_active_worktree


def _issue(
    number,
    labels=("status:queued",),
    footprint=("src/foo.py",),
    symbols=("foo.Foo",),
    subtask_id="task-a",
    depends_on=(),
    created_at="2026-01-01T00:00:00+00:00",
):
    footprint_lines = "\n".join(f"  - {f}" for f in footprint) if footprint else "  []"
    symbols_lines = "\n".join(f"  - {s}" for s in symbols) if symbols else "  []"
    depends_on_lines = (
        "\n".join(f"  - {d}" for d in depends_on) if depends_on else "  []"
    )
    body = (
        "## Footprint\n"
        "```yaml\n"
        f"subtask_id: {subtask_id}\n"
        "footprint:\n"
        f"{footprint_lines}\n"
        "symbols:\n"
        f"{symbols_lines}\n"
        "depends_on:\n"
        f"{depends_on_lines}\n"
        "```\n"
    )
    return IssueRecord(
        number=number, title="t", body=body, labels=labels, created_at=created_at
    )


def _task(
    issue_number,
    priority="medium",
    risk=False,
    progress_partial=False,
    created_at="2023-01-01T00:00:00+00:00",
    footprint=("src/foo.py",),
    depends_on=(),
):
    return Task(
        issue_number=issue_number,
        subtask_id=f"task-{issue_number}",
        footprint=footprint,
        symbols=(),
        risk=risk,
        priority=priority,
        progress_partial=progress_partial,
        status_labels=("status:queued",),
        created_at=created_at,
        depends_on=depends_on,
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
        issue = IssueRecord(
            number=issue.number,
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
        issue = IssueRecord(
            number=2,
            title="t",
            body="no block here",
            labels=(),
            created_at="2026-01-01T00:00:00+00:00",
        )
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
        issue = IssueRecord(
            number=issue.number,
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
        issue = IssueRecord(
            number=71,
            title="t",
            body=body,
            labels=(),
            created_at="2026-01-01T00:00:00+00:00",
        )
        assert parse_task_from_issue(issue).depends_on == ()

    def test_missing_depends_on_defaults_to_empty(self):
        issue = IssueRecord(
            number=8,
            title="t",
            body="no block here",
            labels=(),
            created_at="2026-01-01T00:00:00+00:00",
        )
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
        issue = IssueRecord(
            number=9,
            title="t",
            body=body,
            labels=(),
            created_at="2026-01-01T00:00:00+00:00",
        )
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
        issue = IssueRecord(
            number=9,
            title="t",
            body=body,
            labels=(),
            created_at="2026-01-01T00:00:00+00:00",
        )
        task = parse_task_from_issue(issue)
        assert task.yaml_error is False
        assert task.footprint_error is not None
        assert task.subtask_id == "task-invalid-fp"
        assert task.footprint == ()

    def test_parses_parent_number_from_issue(self):
        issue = IssueRecord(
            number=10,
            title="t",
            body="no yaml",
            labels=(),
            created_at="2026-01-01T00:00:00+00:00",
            parent={"number": 100},
        )
        task = parse_task_from_issue(issue)
        assert task.parent_number == 100

    def test_falls_back_to_body_metadata_for_parent_number_when_native_absent(self):
        # #485: MCP-only環境等でネイティブSub-issue関係を作れなかった
        # Issueでも、Footprint YAMLフェンスのparent_issue_numberから
        # 親を復元できる。
        issue = IssueRecord(
            number=13,
            title="t",
            body="```yaml\nsubtask_id: task-a\nparent_issue_number: 55\n```\n",
            labels=(),
            created_at="2026-01-01T00:00:00+00:00",
            parent=None,
        )
        task = parse_task_from_issue(issue)
        assert task.parent_number == 55
        assert task.parent_state is None

    def test_native_parent_takes_precedence_over_body_metadata(self):
        issue = IssueRecord(
            number=14,
            title="t",
            body="```yaml\nsubtask_id: task-a\nparent_issue_number: 55\n```\n",
            labels=(),
            created_at="2026-01-01T00:00:00+00:00",
            parent={"number": 100, "state": "OPEN"},
        )
        task = parse_task_from_issue(issue)
        assert task.parent_number == 100
        assert task.parent_state == "OPEN"

    def test_self_parenting_native_parent_is_excluded(self):
        """#799/#802: `Task.parent_number`も`effective_parent_number`と同様、
        自分自身を親とする自己親化を除外しなければならない。"""
        issue = IssueRecord(
            number=15,
            title="t",
            body="no yaml",
            labels=(),
            created_at="2026-01-01T00:00:00+00:00",
            parent={"number": 15, "state": "OPEN"},
        )
        task = parse_task_from_issue(issue)
        assert task.parent_number is None
        assert task.parent_state is None

    def test_native_blocked_by_is_kept_as_issue_numbers(self):
        """#799: ネイティブ`blocked_by`はIssue番号のまま`native_depends_on`に
        保持し、本文の`depends_on`（subtask_id文字列）とは混ぜない
        （依存解決は`orchestune.dependencies.resolution`が担う）。
        """
        issue = IssueRecord(
            number=11,
            title="t",
            body="no yaml",
            labels=(),
            created_at="2026-01-01T00:00:00+00:00",
            blocked_by=(20, 30),
        )
        task = parse_task_from_issue(issue)
        assert task.native_depends_on == (20, 30)
        assert task.depends_on == ()

    def test_body_depends_on_and_native_depends_on_are_independent(self):
        issue = IssueRecord(
            number=12,
            title="t",
            body=("```yaml\nsubtask_id: task-a\ndepends_on: [task-yaml-a]\n```\n"),
            labels=(),
            created_at="2026-01-01T00:00:00+00:00",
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
