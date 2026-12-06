"""dispatch_cycle内のフットプリント逸脱フィルタリング（dispatch_filters.py関連）テスト。

`tests/test_dispatch_cycle.py`の肥大化解消のため、逸脱によるブロック候補の
フィルタリングと、footprint逸脱検知→DAG再計算の配線テストを分割している
（#343）。
"""

import json
from unittest.mock import MagicMock, patch

import pytest

from orchestune.claim.contracts import ClaimStage, ReservationKind
from orchestune.dag.models import FootprintConflict
from orchestune.dependencies.resolution import TaskDependencies
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.events import DeviationConflict, RecomputedDeviation
from orchestune.dispatch.cycle.run import (
    run_dispatch_cycle,
)
from orchestune.dispatch.filters import (
    _filter_candidates_for_forced_serial,
    _filter_deviation_blocked_candidates,
)
from orchestune.issue_parsing import PARENT_MARKER
from orchestune.ledger.run_state import (
    RunState,
)
from orchestune.models import IssueRecord
from tests.dispatch_test_support import (
    flat_active_worktree,
    stub_label_actor_permission,
)
from tests.dispatch_test_support import make_footprint_issue as _full_issue
from tests.dispatch_test_support import make_test_active_worktree as _active
from tests.dispatch_test_support import make_test_cycle_context as _cycle_context
from tests.dispatch_test_support import make_test_task as _task
from tests.dispatch_test_support import (
    patch_gc_process_alive as _patch_gc_process_alive,
)
from tests.dispatch_test_support import save_locked_run_state as save_run_state


@pytest.fixture(autouse=True)
def _stub_label_actor_permission_by_default(fake_forge):
    """#119のactor権限検証が実際の`gh api`を叩かないようスタブする。"""
    stub_label_actor_permission(fake_forge)


class TestFilterDeviationBlockedCandidates:
    def test_excludes_candidates_blocked_by_recomputed_deviation(self):
        blocked = _task(issue_number=2, subtask_id="task-blocked")
        retained = _task(issue_number=3, subtask_id="task-retained")
        events = [
            RecomputedDeviation(
                issue_number=1,
                deviated_files=(),
                conflicts=(
                    DeviationConflict(
                        subtask_id="",
                        other_subtask_id="",
                        similarity=0,
                        blocked_subtask_id="task-blocked",
                    ),
                    DeviationConflict(
                        subtask_id="",
                        other_subtask_id="",
                        similarity=0,
                        blocked_subtask_id="unknown-task",
                    ),
                ),
            )
        ]

        result = _filter_deviation_blocked_candidates(
            [blocked, retained], events, {"task-blocked": 2}
        )

        assert result == [retained]

    def test_ignores_non_recomputed_and_missing_blocked_ids(self):
        candidates = [_task(issue_number=2, subtask_id="task-blocked")]
        events = [
            {
                "action": "blocked-human-review",
                "conflicts": [{"blocked_subtask_id": "task-blocked"}],
            },
            {"action": "recomputed", "conflicts": [{}]},
            {"action": "recomputed"},
        ]

        result = _filter_deviation_blocked_candidates(
            candidates, events, {"task-blocked": 2}
        )

        assert result is candidates

    def test_returns_original_candidates_when_there_are_no_events(self):
        candidates = [_task()]

        result = _filter_deviation_blocked_candidates(candidates, [], {})

        assert result is candidates


@pytest.mark.integration
class TestRunDispatchCycleFootprintRecompute:
    """#192: footprint逸脱検知 → DAG再計算 → notify_recompute の配線。"""

    def _config(self, tmp_path, run_state_path, **overrides):
        defaults = dict(
            max_concurrent=2,
            max_launches_per_window=2,
            window_seconds=3600,
            task_timeout_seconds=0,
            run_state_path=run_state_path,
            worktree_root=tmp_path / "worktrees",
            log_dir=tmp_path / "logs",
            events_log_path=tmp_path / "events.jsonl",
            apply=True,
            parent_issue_number=181,
        )
        defaults.update(overrides)
        return DispatcherConfig(**defaults)

    def _epic_issue(self) -> IssueRecord:
        """#327: `parent_issue_number=181`は本物のEPICではない実在のバグIssue
        番号（このリポジトリの過去のIncidentに由来）であり、`ensure_parent_branch`
        呼び出し前の`is_epic_issue`検証が本物のGitHub `gh issue view 181`を
        呼ばないよう、EPIC形の`IssueRecord`を明示的にスタブする。"""
        return IssueRecord(
            number=181,
            title="[EPIC] Test plan",
            body=f"...\n{PARENT_MARKER}",
            labels=(),
            created_at="",
        )

    def test_significant_deviation_triggers_recompute_and_notify(
        self, tmp_path, fake_forge
    ):
        run_state_path = tmp_path / "run_state.json"
        save_run_state(
            RunState(
                active_worktrees={
                    "1": flat_active_worktree(
                        issue_number=1,
                        branch="claude/issue-1-task-a",
                        worktree_path=str(tmp_path / "w1"),
                        pid=4_200_111,
                        started_at=1_699_999_000.0,
                        declared_footprint=("src/foo.py",),
                    )
                },
                launch_history=[],
            ),
            run_state_path,
        )
        config = self._config(tmp_path, run_state_path)
        in_progress_issue = _full_issue(
            1,
            labels=("status:in-progress",),
            footprint=("src/foo.py",),
            symbols=("foo.Foo",),
            subtask_id="task-a",
            parent_number=181,
        )
        conflict = FootprintConflict(
            subtask_id="task-a",
            other_subtask_id="task-b",
            similarity=0.5,
            blocked_subtask_id="task-b",
        )
        fake_forge.list_sub_issues.reset_mock(side_effect=True)
        mock_list = fake_forge.list_sub_issues
        fake_forge.find_issues_by_parent_metadata.reset_mock(side_effect=True)
        fake_forge.find_issues_by_parent_metadata.return_value = []
        fake_forge.get_issue.reset_mock(side_effect=True)
        fake_forge.get_issue.return_value = self._epic_issue()
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        fake_forge.list_issues_by_label.return_value = []
        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        with (
            patch(
                "orchestune.dispatch.phase.rebase.ensure_parent_branch", autospec=True
            ),
            patch(
                "orchestune.dispatch.phase.rebase.list_remote_branches",
                autospec=True,
                return_value=[],
            ),
            patch("orchestune.dispatch.targets.subprocess.Popen"),
            _patch_gc_process_alive(return_value=True),
            patch(
                "orchestune.dispatch.rebase.check_footprint_deviation",
                autospec=True,
                return_value=["src/unexpected.py"],
            ) as mock_check_deviation,
            patch(
                "orchestune.dispatch.rebase.recompute_dag_for_footprint_change",
                autospec=True,
            ) as mock_recompute,
            patch(
                "orchestune.dispatch.rebase.notify_recompute",
                autospec=True,
                return_value=["body"],
            ) as mock_notify,
        ):
            mock_list.return_value = [in_progress_issue]
            mock_recompute.return_value = (MagicMock(), [conflict])

            report = run_dispatch_cycle(config)

        mock_add_label.assert_not_called()
        mock_check_deviation.assert_called_once()
        mock_recompute.assert_called_once()
        assert mock_recompute.call_args.args[1] == "task-a"
        mock_notify.assert_called_once()
        assert mock_notify.call_args.kwargs["apply"] is True
        assert len(report.deviation_events) == 1
        event = report.deviation_events[0]
        assert event.issue_number == 1
        assert event.action == "recomputed"
        assert event.deviated_files == ("src/unexpected.py",)

        persisted = json.loads(run_state_path.read_text())
        assert persisted["active_worktrees"]["1"]["recompute_count"] == 1

    def test_dry_run_recompute_does_not_persist_or_call_github(
        self, tmp_path, fake_forge
    ):
        run_state_path = tmp_path / "run_state.json"
        save_run_state(
            RunState(
                active_worktrees={
                    "1": flat_active_worktree(
                        issue_number=1,
                        branch="claude/issue-1-task-a",
                        worktree_path=str(tmp_path / "w1"),
                        pid=4_200_111,
                        started_at=1_699_999_000.0,
                        declared_footprint=("src/foo.py",),
                    )
                },
                launch_history=[],
            ),
            run_state_path,
        )
        config = self._config(tmp_path, run_state_path, apply=False)
        in_progress_issue = _full_issue(
            1, labels=("status:in-progress",), subtask_id="task-a"
        )
        conflict = FootprintConflict(
            subtask_id="task-a",
            other_subtask_id="task-b",
            similarity=0.5,
            blocked_subtask_id="task-b",
        )
        fake_forge.list_sub_issues.reset_mock(side_effect=True)
        mock_list = fake_forge.list_sub_issues
        fake_forge.find_issues_by_parent_metadata.reset_mock(side_effect=True)
        fake_forge.find_issues_by_parent_metadata.return_value = []
        fake_forge.get_issue.reset_mock(side_effect=True)
        fake_forge.get_issue.return_value = self._epic_issue()
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        fake_forge.list_issues_by_label.return_value = []
        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.add_comment.reset_mock(side_effect=True)
        mock_add_comment = fake_forge.add_comment
        with (
            patch(
                "orchestune.dispatch.phase.rebase.list_remote_branches",
                autospec=True,
                return_value=[],
            ),
            _patch_gc_process_alive(return_value=True),
            patch(
                "orchestune.dispatch.rebase.check_footprint_deviation",
                autospec=True,
                return_value=["src/unexpected.py"],
            ),
            patch(
                "orchestune.dispatch.rebase.recompute_dag_for_footprint_change",
                autospec=True,
            ) as mock_recompute,
            patch(
                "orchestune.dispatch.rebase.notify_recompute",
                autospec=True,
                return_value=["dry body"],
            ) as mock_notify,
        ):
            mock_list.return_value = [in_progress_issue]
            mock_recompute.return_value = (MagicMock(), [conflict])

            run_dispatch_cycle(config)

        mock_add_label.assert_not_called()
        mock_add_comment.assert_not_called()
        assert mock_notify.call_args.kwargs["apply"] is False

        persisted = json.loads(run_state_path.read_text())
        assert persisted["active_worktrees"]["1"]["recompute_count"] == 0

    def test_retry_limit_exceeded_triggers_forced_serialization(
        self, tmp_path, fake_forge
    ):
        """#200: リトライ上限超過時は再計算せず強制直列化にフォールバックする。"""
        run_state_path = tmp_path / "run_state.json"
        save_run_state(
            RunState(
                active_worktrees={
                    "1": flat_active_worktree(
                        issue_number=1,
                        branch="claude/issue-1-task-a",
                        worktree_path=str(tmp_path / "w1"),
                        pid=4_200_111,
                        started_at=1_699_999_000.0,
                        declared_footprint=("src/foo.py",),
                        recompute_count=2,
                    )
                },
                launch_history=[],
            ),
            run_state_path,
        )
        config = self._config(
            tmp_path,
            run_state_path,
            max_recompute_retries=2,
            max_concurrent=2,
        )
        in_progress_issue = _full_issue(
            1,
            labels=("status:in-progress",),
            subtask_id="task-a",
            footprint=("src/foo.py",),
        )
        other_queued_issue = _full_issue(
            2,
            labels=("status:queued",),
            subtask_id="task-b",
            footprint=("src/bar.py",),
        )

        def _launch_stub(ctx):
            save_run_state(ctx.run_state, ctx.config.run_state_path)
            return ctx.selected

        fake_forge.list_sub_issues.reset_mock(side_effect=True)
        mock_list = fake_forge.list_sub_issues
        fake_forge.find_issues_by_parent_metadata.reset_mock(side_effect=True)
        fake_forge.find_issues_by_parent_metadata.return_value = []
        fake_forge.get_issue.reset_mock(side_effect=True)
        fake_forge.get_issue.return_value = self._epic_issue()
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        fake_forge.list_issues_by_label.return_value = []
        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        fake_forge.add_comment.reset_mock(side_effect=True)
        mock_add_comment = fake_forge.add_comment
        with (
            patch(
                "orchestune.dispatch.phase.rebase.ensure_parent_branch", autospec=True
            ),
            patch(
                "orchestune.dispatch.phase.rebase.list_remote_branches",
                autospec=True,
                return_value=[],
            ),
            _patch_gc_process_alive(return_value=True),
            patch(
                "orchestune.dispatch.cycle.actions._launch_selected_tasks",
                autospec=True,
                side_effect=_launch_stub,
            ),
            patch(
                "orchestune.dispatch.rebase.check_footprint_deviation",
                autospec=True,
                return_value=["src/unexpected.py"],
            ),
            patch(
                "orchestune.dispatch.rebase.recompute_dag_for_footprint_change",
                autospec=True,
            ) as mock_recompute,
        ):
            mock_list.return_value = [other_queued_issue, in_progress_issue]

            report = run_dispatch_cycle(config)

        mock_recompute.assert_not_called()
        mock_add_label.assert_any_call(1, "status:force-serial")
        mock_add_comment.assert_called_once()
        assert [task.issue_number for task in report.selected] == [2]
        assert report.quota_slots_available == 1
        assert report.deviation_events[0].action == "forced_serial"

        persisted = json.loads(run_state_path.read_text())
        assert persisted["active_worktrees"]["1"]["forced_serial"] is True

    def test_forced_serial_filters_out_only_conflicting_candidates(
        self, tmp_path, fake_forge
    ):
        run_state_path = tmp_path / "run_state.json"
        save_run_state(
            RunState(
                active_worktrees={
                    "1": flat_active_worktree(
                        issue_number=1,
                        branch="claude/issue-1-task-a",
                        worktree_path=str(tmp_path / "w1"),
                        pid=4_200_111,
                        started_at=1_699_999_000.0,
                        declared_footprint=("src/foo.py",),
                        forced_serial=True,
                    )
                },
                launch_history=[],
            ),
            run_state_path,
        )
        config = self._config(tmp_path, run_state_path, max_concurrent=3)
        in_progress_issue = _full_issue(
            1,
            labels=("status:in-progress", "status:force-serial"),
            subtask_id="task-a",
            footprint=("src/foo.py",),
        )
        conflicting_issue = _full_issue(
            2,
            labels=("status:queued",),
            subtask_id="task-b",
            footprint=("src/foo.py",),
        )
        dependent_issue = _full_issue(
            3,
            labels=("status:queued",),
            subtask_id="task-c",
            footprint=("src/baz.py",),
            depends_on=("task-a",),
        )
        independent_issue = _full_issue(
            4,
            labels=("status:queued",),
            subtask_id="task-d",
            footprint=("src/qux.py",),
        )

        def _launch_stub(ctx):
            save_run_state(ctx.run_state, ctx.config.run_state_path)
            return ctx.selected

        fake_forge.list_sub_issues.reset_mock(side_effect=True)
        mock_list = fake_forge.list_sub_issues
        fake_forge.find_issues_by_parent_metadata.reset_mock(side_effect=True)
        fake_forge.find_issues_by_parent_metadata.return_value = []
        fake_forge.get_issue.reset_mock(side_effect=True)
        fake_forge.get_issue.return_value = self._epic_issue()
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        fake_forge.list_issues_by_label.return_value = []
        with (
            patch(
                "orchestune.dispatch.phase.rebase.ensure_parent_branch", autospec=True
            ),
            patch(
                "orchestune.dispatch.phase.rebase.list_remote_branches",
                autospec=True,
                return_value=[],
            ),
            _patch_gc_process_alive(return_value=True),
            patch(
                "orchestune.dispatch.cycle.actions._launch_selected_tasks",
                autospec=True,
                side_effect=_launch_stub,
            ),
            patch(
                "orchestune.dispatch.rebase.check_footprint_deviation",
                autospec=True,
                return_value=[],
            ),
        ):
            mock_list.return_value = [
                conflicting_issue,
                dependent_issue,
                independent_issue,
                in_progress_issue,
            ]
            report = run_dispatch_cycle(config)

        assert report.quota_slots_available == 2
        assert [task.issue_number for task in report.selected] == [4]

    def test_already_forced_serial_does_not_recompute_again(self, tmp_path, fake_forge):
        """一度強制直列化された後は、再度の再計算・通知でチャーンさせない。"""
        run_state_path = tmp_path / "run_state.json"
        save_run_state(
            RunState(
                active_worktrees={
                    "1": flat_active_worktree(
                        issue_number=1,
                        branch="claude/issue-1-task-a",
                        worktree_path=str(tmp_path / "w1"),
                        pid=4_200_111,
                        started_at=1_699_999_000.0,
                        declared_footprint=("src/foo.py",),
                        recompute_count=2,
                        forced_serial=True,
                    )
                },
                launch_history=[],
            ),
            run_state_path,
        )
        config = self._config(tmp_path, run_state_path, max_recompute_retries=2)
        in_progress_issue = _full_issue(
            1, labels=("status:in-progress",), subtask_id="task-a"
        )
        fake_forge.list_sub_issues.reset_mock(side_effect=True)
        mock_list = fake_forge.list_sub_issues
        fake_forge.find_issues_by_parent_metadata.reset_mock(side_effect=True)
        fake_forge.find_issues_by_parent_metadata.return_value = []
        fake_forge.get_issue.reset_mock(side_effect=True)
        fake_forge.get_issue.return_value = self._epic_issue()
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        fake_forge.list_issues_by_label.return_value = []
        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.add_comment.reset_mock(side_effect=True)
        mock_add_comment = fake_forge.add_comment
        with (
            patch(
                "orchestune.dispatch.phase.rebase.ensure_parent_branch", autospec=True
            ),
            patch(
                "orchestune.dispatch.phase.rebase.list_remote_branches",
                autospec=True,
                return_value=[],
            ),
            _patch_gc_process_alive(return_value=True),
            patch(
                "orchestune.dispatch.rebase.check_footprint_deviation",
                autospec=True,
                return_value=["src/unexpected.py"],
            ),
            patch(
                "orchestune.dispatch.rebase.recompute_dag_for_footprint_change",
                autospec=True,
            ) as mock_recompute,
        ):
            mock_list.return_value = [in_progress_issue]
            report = run_dispatch_cycle(config)

        mock_recompute.assert_not_called()
        mock_add_comment.assert_not_called()
        mock_add_label.assert_not_called()
        assert report.selected == []
        assert report.deviation_events[0].action == "already_forced_serial"


class TestFilterCandidatesForReservationActives:
    def test_repository_reservation_blocks_all_candidates_despite_empty_footprint(
        self,
    ):
        reservation_active = _active(
            issue_number=1,
            declared_footprint=(),
            reservation_kind=ReservationKind.REPOSITORY,
            forced_serial=False,
        )
        run_state = RunState(active_worktrees={"1": reservation_active})
        reserved_task = _task(issue_number=1, subtask_id="task-a", footprint=())
        candidate_a = _task(
            issue_number=2, subtask_id="task-b", footprint=("src/a.py",)
        )
        candidate_b = _task(
            issue_number=3, subtask_id="task-c", footprint=("src/b.py",)
        )
        view = _cycle_context(
            tasks_by_issue={1: reserved_task, 2: candidate_a, 3: candidate_b},
            resolve_dependencies=True,
        )

        result = _filter_candidates_for_forced_serial(
            [candidate_a, candidate_b], run_state, view
        )

        assert result == []

    def test_reservation_stage_active_blocks_same_issue_and_conflicting_footprint(
        self,
    ):
        reservation_active = _active(
            issue_number=5,
            declared_footprint=("src/x.py",),
            claim_stage=ClaimStage.RESERVED,
            forced_serial=False,
        )
        run_state = RunState(active_worktrees={"5": reservation_active})
        reserved_task = _task(
            issue_number=5, subtask_id="task-x", footprint=("src/x.py",)
        )
        same_issue_candidate = _task(
            issue_number=5, subtask_id="task-x", footprint=("src/x.py",)
        )
        conflicting_candidate = _task(
            issue_number=6, subtask_id="task-y", footprint=("src/x.py",)
        )
        independent_candidate = _task(
            issue_number=7, subtask_id="task-z", footprint=("src/y.py",)
        )
        view = _cycle_context(
            tasks_by_issue={
                5: reserved_task,
                6: conflicting_candidate,
                7: independent_candidate,
            },
            resolve_dependencies=True,
        )

        result = _filter_candidates_for_forced_serial(
            [same_issue_candidate, conflicting_candidate, independent_candidate],
            run_state,
            view,
        )

        assert result == [independent_candidate]

    def test_ordinary_dispatch_active_blocks_conflicting_footprint_candidate(
        self,
    ):
        dispatch_active = _active(
            issue_number=10,
            declared_footprint=("src/x.py",),
            forced_serial=False,
            owner_kind="dispatch",
        )
        run_state = RunState(active_worktrees={"10": dispatch_active})
        active_task = _task(
            issue_number=10, subtask_id="task-x", footprint=("src/x.py",)
        )
        conflicting_candidate = _task(
            issue_number=11, subtask_id="task-y", footprint=("src/x.py",)
        )
        view = _cycle_context(
            tasks_by_issue={10: active_task, 11: conflicting_candidate},
            resolve_dependencies=True,
        )

        result = _filter_candidates_for_forced_serial(
            [conflicting_candidate], run_state, view
        )

        assert result == []

    def test_ordinary_interactive_active_does_not_block_candidate(
        self,
    ):
        interactive_active = _active(
            issue_number=10,
            declared_footprint=("src/x.py",),
            forced_serial=False,
            owner_kind="interactive",
        )
        run_state = RunState(active_worktrees={"10": interactive_active})
        active_task = _task(
            issue_number=10, subtask_id="task-x", footprint=("src/x.py",)
        )
        conflicting_candidate = _task(
            issue_number=11, subtask_id="task-y", footprint=("src/x.py",)
        )
        view = _cycle_context(
            tasks_by_issue={10: active_task, 11: conflicting_candidate},
            resolve_dependencies=True,
        )

        result = _filter_candidates_for_forced_serial(
            [conflicting_candidate], run_state, view
        )

        assert result == [conflicting_candidate]

    def test_reserved_stage_non_forced_serial_blocks_dependent_candidate_without_footprint_overlap(
        self,
    ):
        reservation_active = _active(
            issue_number=5,
            declared_footprint=("src/x.py",),
            claim_stage=ClaimStage.RESERVED,
            forced_serial=False,
            owner_kind="dispatch",
        )
        run_state = RunState(active_worktrees={"5": reservation_active})
        reserved_task = _task(
            issue_number=5,
            subtask_id="task-x",
            footprint=("src/x.py",),
            depends_on=["task-y"],
        )
        dependent_candidate = _task(
            issue_number=6,
            subtask_id="task-y",
            footprint=("src/other.py",),
        )
        view = _cycle_context(
            tasks_by_issue={5: reserved_task, 6: dependent_candidate},
            dependency_resolution={
                5: TaskDependencies(resolved=(6,)),
                6: TaskDependencies(),
            },
        )

        result = _filter_candidates_for_forced_serial(
            [dependent_candidate], run_state, view
        )

        assert result == []


class TestIgnorePatternsAndLaunchBatching:
    """#2230: dag_ignore_patterns統一適用・強排他維持・launchバッチ最適化。"""

    def test_ordinary_dispatch_active_ignores_dag_ignore_patterns_only_overlap(self):
        import re

        dispatch_active = _active(
            issue_number=10,
            declared_footprint=("package.json", "pyproject.toml"),
            forced_serial=False,
            owner_kind="dispatch",
        )
        run_state = RunState(active_worktrees={"10": dispatch_active})
        active_task = _task(
            issue_number=10,
            subtask_id="task-x",
            footprint=("package.json", "pyproject.toml"),
        )
        ignored_only_candidate = _task(
            issue_number=11,
            subtask_id="task-y",
            footprint=("package.json", "pyproject.toml"),
        )
        non_ignored_candidate = _task(
            issue_number=12,
            subtask_id="task-z",
            footprint=("src/core.py",),
        )
        active_task_with_core = _task(
            issue_number=10,
            subtask_id="task-x",
            footprint=("package.json", "pyproject.toml", "src/core.py"),
        )
        view = _cycle_context(
            tasks_by_issue={
                10: active_task,
                11: ignored_only_candidate,
                12: non_ignored_candidate,
            },
            resolve_dependencies=True,
        )
        patterns = (
            re.compile(r"(^|/)package\.json$"),
            re.compile(r"(^|/)pyproject\.toml$"),
        )

        res_ignored = _filter_candidates_for_forced_serial(
            [ignored_only_candidate], run_state, view, ignore_patterns=patterns
        )
        assert res_ignored == [ignored_only_candidate]

        view_core = _cycle_context(
            tasks_by_issue={
                10: active_task_with_core,
                11: ignored_only_candidate,
                12: non_ignored_candidate,
            },
            resolve_dependencies=True,
        )
        res_core = _filter_candidates_for_forced_serial(
            [non_ignored_candidate], run_state, view_core, ignore_patterns=patterns
        )
        assert res_core == []

    def test_strong_serial_active_keeps_exclusion_despite_ignore_patterns(self):
        import re

        patterns = (re.compile(r"(^|/)package\.json$"),)
        candidate = _task(
            issue_number=11, subtask_id="task-y", footprint=("package.json",)
        )

        # forced_serial=True
        forced = _active(
            issue_number=10,
            declared_footprint=("package.json",),
            forced_serial=True,
            owner_kind="dispatch",
        )
        view = _cycle_context(
            tasks_by_issue={
                10: _task(
                    issue_number=10, subtask_id="task-x", footprint=("package.json",)
                ),
                11: candidate,
            },
            resolve_dependencies=True,
        )
        assert (
            _filter_candidates_for_forced_serial(
                [candidate],
                RunState(active_worktrees={"10": forced}),
                view,
                ignore_patterns=patterns,
            )
            == []
        )

        # ReservationKind.REPOSITORY
        repo_res = _active(
            issue_number=10,
            declared_footprint=("package.json",),
            reservation_kind=ReservationKind.REPOSITORY,
            forced_serial=False,
        )
        assert (
            _filter_candidates_for_forced_serial(
                [candidate],
                RunState(active_worktrees={"10": repo_res}),
                view,
                ignore_patterns=patterns,
            )
            == []
        )

        # ClaimStage.RESERVED
        stage_res = _active(
            issue_number=10,
            declared_footprint=("package.json",),
            claim_stage=ClaimStage.RESERVED,
            forced_serial=False,
        )
        assert (
            _filter_candidates_for_forced_serial(
                [candidate],
                RunState(active_worktrees={"10": stage_res}),
                view,
                ignore_patterns=patterns,
            )
            == []
        )

    def test_find_distributed_conflicts_with_ignore_patterns_and_boundaries(self):
        import re

        from orchestune.claim.distributed_footprint import (
            ActiveOccupancy,
            DistributedOccupancySnapshot,
            OccupancySource,
            find_distributed_conflicts,
        )

        patterns = (re.compile(r"(^|/)package\.json$"),)
        occ_pkg = ActiveOccupancy(
            issue_number=1,
            footprint=("package.json",),
            source=OccupancySource.LOCAL_ACTIVE,
            owner_kind="dispatch",
            shared_contract=None,
        )
        cand_pkg = _task(issue_number=2, subtask_id="t2", footprint=("package.json",))
        snap_pkg = DistributedOccupancySnapshot(occupancies=(occ_pkg,))
        assert (
            find_distributed_conflicts(
                cand_pkg,
                snap_pkg,
                candidate_owner_kind="dispatch",
                ignore_patterns=patterns,
            )
            == ()
        )

        # Empty footprint fail-closed
        cand_empty = _task(issue_number=3, subtask_id="t3", footprint=())
        assert find_distributed_conflicts(
            cand_empty,
            snap_pkg,
            candidate_owner_kind="dispatch",
            ignore_patterns=patterns,
        ) == (occ_pkg,)

        # Repository reservation fail-closed
        occ_repo = ActiveOccupancy(
            issue_number=4,
            footprint=("package.json",),
            source=OccupancySource.REMOTE_LEASE,
            owner_kind="dispatch",
            shared_contract=None,
            is_repository_reservation=True,
        )
        assert find_distributed_conflicts(
            cand_pkg,
            DistributedOccupancySnapshot(occupancies=(occ_repo,)),
            candidate_owner_kind="dispatch",
            ignore_patterns=patterns,
        ) == (occ_repo,)

        # Unparseable lease fail-closed
        occ_bad = ActiveOccupancy(
            issue_number=0,
            footprint=(),
            source=OccupancySource.REMOTE_LEASE,
            owner_kind="dispatch",
            shared_contract=None,
            is_unparseable_lease=True,
        )
        assert find_distributed_conflicts(
            cand_pkg,
            DistributedOccupancySnapshot(occupancies=(occ_bad,)),
            candidate_owner_kind="dispatch",
            ignore_patterns=patterns,
        ) == (occ_bad,)

        # Explicit shared_contract writer overlap
        occ_writer = ActiveOccupancy(
            issue_number=5,
            footprint=("package.json",),
            source=OccupancySource.REMOTE_LEASE,
            owner_kind="dispatch",
            shared_contract="api-v1",
            writes_shared_contract=True,
        )
        cand_writer = _task(
            issue_number=6,
            subtask_id="t6",
            footprint=("package.json",),
            shared_contract="api-v1",
            writes_shared_contract=True,
        )
        assert find_distributed_conflicts(
            cand_writer,
            DistributedOccupancySnapshot(occupancies=(occ_writer,)),
            candidate_owner_kind="dispatch",
            ignore_patterns=patterns,
        ) == (occ_writer,)

    def test_batch_launch_cost_model_reservation_label_and_save_optimizations(
        self, tmp_path
    ):
        from orchestune.claim.contracts import ClaimOutcome
        from orchestune.dispatch.execution_profiles import ExecutionSelection
        from orchestune.dispatch.launch import service as launch_service
        from orchestune.dispatch.launch.service import (
            TaskLaunchPlan,
            _apply_task_launches,
        )
        from orchestune.dispatch.worktree import LaunchResult

        forge = MagicMock()
        parent_issue = IssueRecord(
            number=1,
            title="Parent",
            body=f"{PARENT_MARKER}\n",
            state="OPEN",
            labels=(),
            created_at="2026-01-01T00:00:00+00:00",
        )
        forge.get_issue.return_value = parent_issue

        target = MagicMock()
        target.target_name = "claude-cli"
        target.profile_name = "default"
        config = DispatcherConfig(
            parent_issue_number=1,
            run_state_path=tmp_path / "run_state.json",
            events_log_path=tmp_path / "events.jsonl",
            forge=forge,
            dispatch_target=target,
        )

        tasks = [
            _task(issue_number=10, subtask_id="t10", status_labels=("status:queued",)),
            _task(issue_number=11, subtask_id="t11", status_labels=("status:queued",)),
            _task(issue_number=12, subtask_id="t12", status_labels=("status:queued",)),
        ]
        plans = [
            TaskLaunchPlan(
                task=t,
                branch_name=f"task/issue-{t.issue_number}",
                base_branch_for_launch="main",
                base_branch_for_state="main",
                execution_selection=ExecutionSelection(
                    profile="default", model=None, reasoning_effort=None, reason="test"
                ),
            )
            for t in tasks
        ]
        run_state = RunState()

        def fake_launch(plan, target, config, run_state, claim_fn, *, now, open_prs):
            issue_num = plan.task.issue_number
            run_state.active_worktrees[str(issue_num)] = _active(
                issue_number=issue_num, declared_footprint=("src/a.py",)
            )
            return LaunchResult(
                issue_number=issue_num,
                branch=f"task/issue-{issue_num}",
                worktree_path=str(tmp_path / f"wt-{issue_num}"),
                pid=1000 + issue_num,
                launched=True,
                claim_id=f"claim-{issue_num}",
            )

        with (
            patch.object(
                launch_service,
                "build_cost_model",
                wraps=__import__(
                    "orchestune.dispatch.cost_model", fromlist=["build_cost_model"]
                ).build_cost_model,
            ) as mock_cost_model,
            patch.object(
                launch_service,
                "prepare_journaled_target",
                side_effect=lambda p, rs, n, c, commit: target,
            ),
            patch.object(
                launch_service,
                "_try_launch_with_progress",
                side_effect=fake_launch,
            ),
            patch.object(launch_service, "transition_status_label") as mock_transition,
            patch.object(launch_service, "save_run_state") as mock_save,
        ):
            launched = _apply_task_launches(
                plans,
                run_state,
                1000.0,
                config,
                claim_fn=lambda req, base: ClaimOutcome(ok=True),
            )

        assert [t.issue_number for t in launched] == [10, 11, 12]
        assert mock_cost_model.call_count == 1
        assert forge.get_issue.call_count == 1
        assert forge.update_issue_body.call_count == 1
        assert mock_transition.call_count == 0
        # 3 tasks * 1 save inside _record_successful_launch, no trailing duplicate save
        assert mock_save.call_count == 3

    def test_batch_launch_releases_only_uncommitted_and_saves_on_unknown(
        self, tmp_path
    ):
        from orchestune.claim.contracts import ClaimOutcome
        from orchestune.dispatch.execution_profiles import ExecutionSelection
        from orchestune.dispatch.launch import service as launch_service
        from orchestune.dispatch.launch.service import (
            TaskLaunchPlan,
            _apply_task_launches,
        )
        from orchestune.dispatch.worktree import LaunchResult

        forge = MagicMock()
        parent_body = f"{PARENT_MARKER}\n"
        parent_issue = IssueRecord(
            number=1,
            title="Parent",
            body=parent_body,
            state="OPEN",
            labels=(),
            created_at="2026-01-01T00:00:00+00:00",
        )

        def get_issue_side_effect(num):
            return parent_issue

        def update_body_side_effect(num, body):
            nonlocal parent_issue
            parent_issue = IssueRecord(
                number=1,
                title="Parent",
                body=body,
                state="OPEN",
                labels=(),
                created_at="2026-01-01T00:00:00+00:00",
            )

        forge.get_issue.side_effect = get_issue_side_effect
        forge.update_issue_body.side_effect = update_body_side_effect

        target = MagicMock()
        target.target_name = "claude-cli"
        target.profile_name = "default"
        config = DispatcherConfig(
            parent_issue_number=1,
            run_state_path=tmp_path / "run_state.json",
            events_log_path=tmp_path / "events.jsonl",
            forge=forge,
            dispatch_target=target,
        )
        tasks = [
            _task(issue_number=10, subtask_id="t10", status_labels=("status:queued",)),
            _task(issue_number=11, subtask_id="t11", status_labels=("status:queued",)),
            _task(issue_number=12, subtask_id="t12", status_labels=("status:queued",)),
        ]
        plans = [
            TaskLaunchPlan(
                task=t,
                branch_name=f"task/issue-{t.issue_number}",
                base_branch_for_launch="main",
                base_branch_for_state="main",
                execution_selection=ExecutionSelection(
                    profile="default", model=None, reasoning_effort=None, reason="test"
                ),
            )
            for t in tasks
        ]
        run_state = RunState()

        def fake_launch(plan, target, config, run_state, claim_fn, *, now, open_prs):
            issue_num = plan.task.issue_number
            if issue_num == 12:
                return None  # unknown -> uncommitted, appends launch_history
            run_state.active_worktrees[str(issue_num)] = _active(
                issue_number=issue_num, declared_footprint=("src/a.py",)
            )
            return LaunchResult(
                issue_number=issue_num,
                branch=f"task/issue-{issue_num}",
                worktree_path=str(tmp_path / f"wt-{issue_num}"),
                pid=1000 + issue_num,
                launched=True,
                claim_id=f"claim-{issue_num}",
            )

        with (
            patch.object(
                launch_service,
                "prepare_journaled_target",
                side_effect=lambda p, rs, n, c, commit: target,
            ),
            patch.object(
                launch_service,
                "_try_launch_with_progress",
                side_effect=fake_launch,
            ),
            patch.object(launch_service, "save_run_state") as mock_save,
        ):
            launched = _apply_task_launches(
                plans,
                run_state,
                1000.0,
                config,
                claim_fn=lambda req, base: ClaimOutcome(ok=True),
            )

        assert [t.issue_number for t in launched] == [10, 11]
        # 1 reserve + 1 release for the single uncommitted task
        assert forge.get_issue.call_count == 2
        assert forge.update_issue_body.call_count == 2
        # 2 saves from _record_successful_launch + 1 final save because launch=None modified launch_history
        assert mock_save.call_count == 3

    def test_is_pr_duplicate_update_and_batch_ls_remote(self):
        from subprocess import CompletedProcess

        from orchestune.dispatch.launch import service as launch_service
        from orchestune.dispatch.launch.service import (
            _decide_duplicate_candidates,
            _is_pr_duplicate_update,
        )
        from orchestune.ledger.run_state import CompletedWorktree
        from orchestune.models import PrRecord

        cw1 = CompletedWorktree(10, "t10", "b10", 100.0, 200.0, commit_sha="sha-10")
        cw2 = CompletedWorktree(11, "t11", "b11", 100.0, 200.0, commit_sha="sha-11")
        pr_with_sha = PrRecord(
            number=100,
            head_ref="b10",
            base_ref="main",
            state="OPEN",
            changed_files=(),
            head_sha="sha-10",
        )
        t10 = _task(issue_number=10, subtask_id="t10")

        with patch.object(launch_service, "run_git") as mock_git:
            assert _is_pr_duplicate_update(pr_with_sha, t10, [cw1]) is False
            assert mock_git.call_count == 0

        # Multiple candidates without head_sha -> batched single ls-remote
        t11 = _task(issue_number=11, subtask_id="t11")
        pr10_no_sha = PrRecord(
            number=100,
            head_ref="b10",
            base_ref="main",
            state="OPEN",
            changed_files=(),
            head_sha="",
        )
        pr11_no_sha = PrRecord(
            number=101,
            head_ref="b11",
            base_ref="main",
            state="OPEN",
            changed_files=(),
            head_sha="",
        )
        ctx = _cycle_context(tasks_by_issue={10: t10, 11: t11})
        res10 = MagicMock()
        res10.allows.return_value = True
        res10.pr = pr10_no_sha
        res11 = MagicMock()
        res11.allows.return_value = True
        res11.pr = pr11_no_sha
        ctx.branch_resolution = lambda num: res10 if num == 10 else res11

        with patch.object(
            launch_service,
            "run_git",
            return_value=CompletedProcess(
                args=[],
                returncode=0,
                stdout="sha-10\trefs/heads/b10\nsha-11\trefs/heads/b11\n",
                stderr="",
            ),
        ) as mock_git:
            decisions = _decide_duplicate_candidates([t10, t11], ctx, [cw1, cw2])
            assert mock_git.call_count == 1
            assert all(not d.is_duplicate for d in decisions)

        # ls-remote failure -> fail-closed (True)
        with patch.object(
            launch_service,
            "run_git",
            side_effect=RuntimeError("git error"),
        ):
            decisions_err = _decide_duplicate_candidates([t10, t11], ctx, [cw1, cw2])
            assert all(d.is_duplicate for d in decisions_err)

    def test_batch_launch_idempotent_commit_per_task_on_durable_double_commit(
        self, tmp_path
    ):
        from orchestune.claim.contracts import ClaimOutcome
        from orchestune.dispatch.execution_profiles import ExecutionSelection
        from orchestune.dispatch.launch import service as launch_service
        from orchestune.dispatch.launch.service import (
            TaskLaunchPlan,
            _apply_task_launches,
        )
        from orchestune.dispatch.worktree import LaunchResult

        forge = MagicMock()
        parent_issue = IssueRecord(
            number=1,
            title="Parent",
            body=f"{PARENT_MARKER}\n",
            state="OPEN",
            labels=(),
            created_at="2026-01-01T00:00:00+00:00",
        )
        forge.get_issue.return_value = parent_issue
        target = MagicMock()
        target.target_name = "codex-cloud"
        target.profile_name = "default"
        config = DispatcherConfig(
            parent_issue_number=1,
            run_state_path=tmp_path / "run_state.json",
            events_log_path=tmp_path / "events.jsonl",
            forge=forge,
            dispatch_target=target,
        )
        t1 = _task(issue_number=10, subtask_id="t10", status_labels=("status:queued",))
        t2 = _task(issue_number=11, subtask_id="t11", status_labels=("status:queued",))
        plans = [
            TaskLaunchPlan(
                task=t,
                branch_name=f"task/issue-{t.issue_number}",
                base_branch_for_launch="main",
                base_branch_for_state="main",
                execution_selection=ExecutionSelection(
                    profile="default", model=None, reasoning_effort=None, reason="test"
                ),
            )
            for t in (t1, t2)
        ]
        run_state = RunState()

        def fake_prepare(plan, rs, now, cfg, commit):
            if plan.task.issue_number == 10:
                commit()  # first commit inside JournaledDispatchTarget.launch()
            return target

        def fake_launch(plan, tgt, cfg, rs, claim_fn, *, now, open_prs):
            issue_num = plan.task.issue_number
            if issue_num == 11:
                return LaunchResult(
                    issue_number=11,
                    branch="task/issue-11",
                    worktree_path="",
                    pid=None,
                    launched=False,
                    held=True,
                    error_message="provider busy",
                )
            rs.active_worktrees["10"] = _active(
                issue_number=10, declared_footprint=("src/a.py",)
            )
            return LaunchResult(
                issue_number=10,
                branch="task/issue-10",
                worktree_path=str(tmp_path / "wt-10"),
                pid=1010,
                launched=True,
                claim_id="claim-10",
            )

        with (
            patch.object(
                launch_service,
                "prepare_journaled_target",
                side_effect=fake_prepare,
            ),
            patch.object(
                launch_service,
                "_try_launch_with_progress",
                side_effect=fake_launch,
            ),
            patch.object(launch_service, "save_run_state"),
            patch.object(
                launch_service, "_release_launch_reservations_batch"
            ) as mock_release,
        ):
            launched = _apply_task_launches(
                plans,
                run_state,
                1000.0,
                config,
                claim_fn=lambda req, base: ClaimOutcome(ok=True),
            )

        assert [t.issue_number for t in launched] == [10]
        mock_release.assert_called_once_with(1000.0, 1, config)

    def test_filter_distributed_conflicts_passes_config_dag_ignore_patterns(
        self, tmp_path
    ):
        import re

        from orchestune.dispatch.phase import scheduling as scheduling_phase
        from orchestune.dispatch.phase.scheduling import _filter_distributed_conflicts

        patterns = (re.compile(r"(^|/)package\.json$"),)
        config = DispatcherConfig(
            parent_issue_number=1,
            run_state_path=tmp_path / "run_state.json",
            events_log_path=tmp_path / "events.jsonl",
            forge=MagicMock(),
            dag_ignore_patterns=patterns,
        )
        in_prog = _task(
            issue_number=10,
            subtask_id="t10",
            footprint=("package.json",),
            status_labels=("status:in-progress",),
        )
        cand = _task(
            issue_number=11,
            subtask_id="t11",
            footprint=("package.json",),
            status_labels=("status:queued",),
        )
        ctx = _cycle_context(
            tasks_by_issue={10: in_prog, 11: cand},
            config=config,
        )
        skips = []
        with (
            patch.object(
                scheduling_phase, "resolve_dispatch_repo_root", return_value=tmp_path
            ),
            patch.object(
                scheduling_phase,
                "_read_remote_leases_safe",
                return_value=((), None),
            ),
        ):
            kept, err = _filter_distributed_conflicts(ctx, [cand], skips)
        assert err is None
        assert kept == [cand]
        assert skips == []
