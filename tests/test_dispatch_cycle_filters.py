"""dispatch_cycle内のフットプリント逸脱フィルタリング（dispatch_filters.py関連）テスト。

`tests/test_dispatch_cycle.py`の肥大化解消のため、逸脱によるブロック候補の
フィルタリングと、footprint逸脱検知→DAG再計算の配線テストを分割している
（#343）。
"""

import json
from unittest.mock import patch

import pytest

import orchestune.dispatch.phase.rebase as phase_rebase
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
from tests.dispatch_io_ports_support import FakeGitBranchPort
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
            patch.object(
                phase_rebase,
                "ensure_parent_branch",
                FakeGitBranchPort().ensure_parent_branch,
            ),
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
            patch("orchestune.dispatch.targets.subprocess.Popen"),
            _patch_gc_process_alive(return_value=True),
            patch(
                "orchestune.dispatch.rebase.check_footprint_deviation",
                autospec=True,
                return_value=["src/unexpected.py"],
            ) as mock_check_deviation,
            patch(
                "orchestune.dispatch.rebase.FootprintConflictChecker",
                autospec=True,
            ) as mock_checker,
            patch(
                "orchestune.dispatch.rebase.notify_recompute",
                autospec=True,
                return_value=["body"],
            ) as mock_notify,
        ):
            mock_list.return_value = [in_progress_issue]
            mock_checker.return_value.check.return_value = [conflict]

            report = run_dispatch_cycle(config)

        mock_add_label.assert_not_called()
        mock_check_deviation.assert_called_once()
        mock_checker.assert_called_once()
        mock_checker.return_value.check.assert_called_once()
        assert mock_checker.return_value.check.call_args.args[0] == "task-a"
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
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
            _patch_gc_process_alive(return_value=True),
            patch(
                "orchestune.dispatch.rebase.check_footprint_deviation",
                autospec=True,
                return_value=["src/unexpected.py"],
            ),
            patch(
                "orchestune.dispatch.rebase.FootprintConflictChecker",
                autospec=True,
            ) as mock_checker,
            patch(
                "orchestune.dispatch.rebase.notify_recompute",
                autospec=True,
                return_value=["dry body"],
            ) as mock_notify,
        ):
            mock_list.return_value = [in_progress_issue]
            mock_checker.return_value.check.return_value = [conflict]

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
            patch.object(
                phase_rebase,
                "ensure_parent_branch",
                FakeGitBranchPort().ensure_parent_branch,
            ),
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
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
                "orchestune.dispatch.rebase.FootprintConflictChecker",
                autospec=True,
            ) as mock_checker,
        ):
            mock_list.return_value = [other_queued_issue, in_progress_issue]

            report = run_dispatch_cycle(config)

        mock_checker.assert_not_called()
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
            patch.object(
                phase_rebase,
                "ensure_parent_branch",
                FakeGitBranchPort().ensure_parent_branch,
            ),
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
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
            patch.object(
                phase_rebase,
                "ensure_parent_branch",
                FakeGitBranchPort().ensure_parent_branch,
            ),
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
            _patch_gc_process_alive(return_value=True),
            patch(
                "orchestune.dispatch.rebase.check_footprint_deviation",
                autospec=True,
                return_value=["src/unexpected.py"],
            ),
            patch(
                "orchestune.dispatch.rebase.FootprintConflictChecker",
                autospec=True,
            ) as mock_checker,
        ):
            mock_list.return_value = [in_progress_issue]
            report = run_dispatch_cycle(config)

        mock_checker.assert_not_called()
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
