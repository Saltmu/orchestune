import subprocess
from unittest.mock import patch

import pytest

import orchestune.dispatch.locks
from orchestune.claim.distributed_footprint import (
    ActiveOccupancy,
    DistributedOccupancySnapshot,
    OccupancySource,
)
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.run import CycleReport
from orchestune.dispatch.locks import (
    ExternalLockConflict,
    check_footprint_deviation,
)
from orchestune.dispatch.locks import (
    scan_external_locks as _scan_external_locks,
)
from orchestune.dispatch.phase.rebase import (
    _apply_external_lock_sync,
    _sync_external_locks,
)
from orchestune.dispatch.reporting.report import write_github_step_summary
from orchestune.dispatch.scoring import Task
from orchestune.ledger.run_state import RunState
from orchestune.models import PrRecord
from tests.dispatch_lock_test_support import LockDependencyTestView


def scan_external_locks(queued_tasks, remote_branches, prs, active_branches):
    return _scan_external_locks(
        queued_tasks,
        remote_branches,
        prs,
        active_branches,
        LockDependencyTestView.from_tasks(queued_tasks),
    )


@pytest.fixture(autouse=True)
def mock_resolve_branch(monkeypatch):
    monkeypatch.setattr(
        orchestune.dispatch.locks,
        "resolve_local_or_remote_branch",
        lambda worktree_path, branch, prefer_remote=False: branch,
    )


def _task(
    issue_number,
    priority="medium",
    risk=False,
    progress_partial=False,
    created_at="2023-01-01T00:00:00+00:00",
    footprint=("src/foo.py",),
    depends_on=(),
    status_labels=("status:queued",),
):
    return Task(
        issue_number=issue_number,
        subtask_id=f"task-{issue_number}",
        footprint=footprint,
        symbols=(),
        risk=risk,
        priority=priority,
        progress_partial=progress_partial,
        status_labels=status_labels,
        created_at=created_at,
        depends_on=depends_on,
    )


class TestScanExternalLocks:
    def test_locks_task_overlapping_open_pr(self):
        queued = [_task(1, footprint=("src/shared.py",))]
        prs = [
            PrRecord(number=99, head_ref="feat/other", changed_files=("src/shared.py",))
        ]
        result = scan_external_locks(
            queued, remote_branches=[], prs=prs, active_branches=[]
        )
        assert [t.issue_number for t in result.to_lock] == [1]
        assert result.to_unlock == []

    def test_does_not_lock_disjoint_footprint(self):
        queued = [_task(1, footprint=("src/unique.py",))]
        prs = [
            PrRecord(number=99, head_ref="feat/other", changed_files=("src/shared.py",))
        ]
        result = scan_external_locks(
            queued, remote_branches=[], prs=prs, active_branches=[]
        )
        assert result.to_lock == []

    def test_excludes_dispatcher_managed_branches(self):
        queued = [_task(1, footprint=("src/shared.py",))]
        prs = [
            PrRecord(
                number=99, head_ref="claude/issue-5-x", changed_files=("src/shared.py",)
            )
        ]
        result = scan_external_locks(
            queued, remote_branches=[], prs=prs, active_branches=["claude/issue-5-x"]
        )
        assert result.to_lock == []

    def test_does_not_lock_task_against_its_own_closing_pr(self):
        """#239: AIセッションがブランチ名指示に従わず、run_stateのブランチ名と
        一致しないPRを作成した場合でも、そのPRが自タスク自身のIssueを
        closesしているなら「他人の変更」として誤ロックしない。"""
        queued = [_task(218, footprint=("src/routes/review_history.py",))]
        prs = [
            PrRecord(
                number=238,
                head_ref="claude/elegant-noether-5rli7u",
                changed_files=("src/routes/review_history.py",),
                closes_issue_numbers=(218,),
            )
        ]
        result = scan_external_locks(
            queued,
            remote_branches=[],
            prs=prs,
            active_branches=["claude/issue-218-review-history-backend-api"],
        )
        assert result.to_lock == []

    def test_still_locks_other_task_overlapping_unrelated_closing_pr(self):
        """自PRの除外は「そのタスク自身のIssueをclosesする場合」のみに限定され、
        他タスクに対しては引き続き外部衝突として扱われる。"""
        queued = [_task(1, footprint=("src/shared.py",))]
        prs = [
            PrRecord(
                number=238,
                head_ref="claude/elegant-noether-5rli7u",
                changed_files=("src/shared.py",),
                closes_issue_numbers=(218,),
            )
        ]
        result = scan_external_locks(
            queued, remote_branches=[], prs=prs, active_branches=[]
        )
        assert [t.issue_number for t in result.to_lock] == [1]

    def test_locks_task_overlapping_101st_changed_file(self):
        """#250: 101件目のchanged fileだけがtask footprintと重なる場合でもロックする。"""
        changed_files = tuple(f"file{i}.py" for i in range(1, 102))
        queued = [_task(1, footprint=("file101.py",))]
        prs = [PrRecord(number=99, head_ref="feat/large", changed_files=changed_files)]
        result = scan_external_locks(
            queued, remote_branches=[], prs=prs, active_branches=[]
        )
        assert [t.issue_number for t in result.to_lock] == [1]

    def test_locks_task_when_pr_files_truncated(self):
        """#250: changed filesが完全取得できずtruncated状態のPRが存在する場合、fail closedで外部ロック判定する。"""
        queued = [_task(1, footprint=("completely_unrelated.py",))]
        prs = [
            PrRecord(
                number=99,
                head_ref="feat/truncated",
                changed_files=("file1.py",),
                is_files_truncated=True,
            )
        ]
        result = scan_external_locks(
            queued, remote_branches=[], prs=prs, active_branches=[]
        )
        assert [t.issue_number for t in result.to_lock] == [1]

    def test_ignores_truncated_pr_for_hotspot_or_empty_footprint_task(self):
        """#250: truncated状態のPRが存在しても、taskのfootprintが空またはhotspotのみの場合は外部ロックしない。"""
        queued = [
            _task(1, footprint=("uv.lock",)),
            _task(2, footprint=()),
        ]
        prs = [
            PrRecord(
                number=99,
                head_ref="feat/truncated",
                changed_files=("file1.py",),
                is_files_truncated=True,
            )
        ]
        result = scan_external_locks(
            queued, remote_branches=[], prs=prs, active_branches=[]
        )
        assert result.to_lock == []

    def test_unlocks_previously_locked_task_with_no_more_overlap(self):
        locked_task = Task(
            issue_number=1,
            subtask_id="task-1",
            footprint=("src/unique.py",),
            symbols=(),
            risk=False,
            priority="medium",
            progress_partial=False,
            status_labels=("status:external-lock",),
            created_at="2026-01-01T00:00:00+00:00",
        )
        result = scan_external_locks(
            [locked_task], remote_branches=[], prs=[], active_branches=[]
        )
        assert [t.issue_number for t in result.to_unlock] == [1]

    def test_done_task_is_never_locked(self):
        done_task = Task(
            issue_number=1,
            subtask_id="task-1",
            footprint=("src/shared.py",),
            symbols=(),
            risk=False,
            priority="medium",
            progress_partial=False,
            status_labels=("status:done",),
            created_at="2026-01-01T00:00:00+00:00",
        )
        prs = [
            PrRecord(number=99, head_ref="feat/other", changed_files=("src/shared.py",))
        ]
        result = scan_external_locks(
            [done_task], remote_branches=[], prs=prs, active_branches=[]
        )
        assert result.to_lock == []
        assert result.to_unlock == []

    def test_done_task_with_external_lock_label_is_unlocked(self):
        done_locked_task = Task(
            issue_number=1,
            subtask_id="task-1",
            footprint=("src/shared.py",),
            symbols=(),
            risk=False,
            priority="medium",
            progress_partial=False,
            status_labels=("status:done", "status:external-lock"),
            created_at="2026-01-01T00:00:00+00:00",
        )
        prs = [
            PrRecord(number=99, head_ref="feat/other", changed_files=("src/shared.py",))
        ]
        result = scan_external_locks(
            [done_locked_task], remote_branches=[], prs=prs, active_branches=[]
        )
        assert result.to_lock == []
        assert [t.issue_number for t in result.to_unlock] == [1]

    def test_not_needed_task_is_never_locked(self):
        """#261 Codexレビュー指摘(P2): status:not-neededタスクはstatus:done同様、
        既に対応不要と判定済みで再ディスパッチされないため、通常の重複判定でも
        lockの対象外とすべき。"""
        not_needed_task = Task(
            issue_number=1,
            subtask_id="task-1",
            footprint=("src/shared.py",),
            symbols=(),
            risk=False,
            priority="medium",
            progress_partial=False,
            status_labels=("status:not-needed",),
            created_at="2026-01-01T00:00:00+00:00",
        )
        prs = [
            PrRecord(number=99, head_ref="feat/other", changed_files=("src/shared.py",))
        ]
        result = scan_external_locks(
            [not_needed_task], remote_branches=[], prs=prs, active_branches=[]
        )
        assert result.to_lock == []
        assert result.to_unlock == []

    def test_not_needed_task_with_external_lock_label_is_unlocked(self):
        not_needed_locked_task = Task(
            issue_number=1,
            subtask_id="task-1",
            footprint=("src/shared.py",),
            symbols=(),
            risk=False,
            priority="medium",
            progress_partial=False,
            status_labels=("status:not-needed", "status:external-lock"),
            created_at="2026-01-01T00:00:00+00:00",
        )
        prs = [
            PrRecord(number=99, head_ref="feat/other", changed_files=("src/shared.py",))
        ]
        result = scan_external_locks(
            [not_needed_locked_task], remote_branches=[], prs=prs, active_branches=[]
        )
        assert result.to_lock == []
        assert [t.issue_number for t in result.to_unlock] == [1]

    def test_not_needed_task_is_excluded_from_fail_closed_locking(self):
        """#261 Codexレビュー指摘(P2) Reproducer: 差分取得不能なブランチが
        1件でもある場合のfail-closed判定(#245)は、status:doneのみを除外して
        いたため、既に解決済みのstatus:not-neededタスクにも
        status:external-lockが付与されうる状態だった。"""
        not_needed_task = Task(
            issue_number=1,
            subtask_id="task-1",
            footprint=("src/shared.py",),
            symbols=(),
            risk=False,
            priority="medium",
            progress_partial=False,
            status_labels=("status:not-needed",),
            created_at="2026-01-01T00:00:00+00:00",
        )
        result = scan_external_locks(
            [not_needed_task],
            remote_branches=[("feat/x", None)],
            prs=[],
            active_branches=[],
        )
        assert result.to_lock == []

    @pytest.mark.parametrize("lockfile", ["uv.lock", "poetry.lock"])
    def test_does_not_lock_on_hotspot_file_overlap_only(self, lockfile):
        """#209: lockfile等のホットスポットファイルだけが重複していても、
        実質的な直列化(外部ロック)を引き起こさない。"""
        queued = [_task(1, footprint=(lockfile,))]
        prs = [PrRecord(number=99, head_ref="feat/other", changed_files=(lockfile,))]
        result = scan_external_locks(
            queued, remote_branches=[], prs=prs, active_branches=[]
        )
        assert result.to_lock == []

    def test_still_locks_when_non_hotspot_overlap_remains(self):
        """ホットスポット除外は重複ファイル集合の一部にのみ適用され、
        非ホットスポットな重複が残っていれば従来通りロックする。"""
        queued = [_task(1, footprint=("uv.lock", "src/shared.py"))]
        prs = [
            PrRecord(
                number=99,
                head_ref="feat/other",
                changed_files=("uv.lock", "src/shared.py"),
            )
        ]
        result = scan_external_locks(
            queued, remote_branches=[], prs=prs, active_branches=[]
        )
        assert [t.issue_number for t in result.to_lock] == [1]

    def test_unlocks_previously_locked_task_when_only_hotspot_overlap_remains(self):
        locked_task = Task(
            issue_number=1,
            subtask_id="task-1",
            footprint=("uv.lock",),
            symbols=(),
            risk=False,
            priority="medium",
            progress_partial=False,
            status_labels=("status:external-lock",),
            created_at="2026-01-01T00:00:00+00:00",
        )
        prs = [PrRecord(number=99, head_ref="feat/other", changed_files=("uv.lock",))]
        result = scan_external_locks(
            [locked_task], remote_branches=[], prs=prs, active_branches=[]
        )
        assert result.to_lock == []
        assert [t.issue_number for t in result.to_unlock] == [1]


class TestScanExternalLocksWithUnknownFootprint:
    """#245: 差分取得不能（footprint不明）なブランチが1件でもある場合は
    fail closedとし、既存lockを維持し、新規taskも競合なしと判定しない。"""

    def _locked_task(self, footprint=("src/foo.py",)):
        return Task(
            issue_number=1,
            subtask_id="task-1",
            footprint=footprint,
            symbols=(),
            risk=False,
            priority="medium",
            progress_partial=False,
            status_labels=("status:external-lock",),
            created_at="2026-01-01T00:00:00+00:00",
        )

    def test_keeps_existing_lock_when_branch_footprint_is_unknown(self):
        """Reproducer: 従来は不明footprintが空集合に潰され、lockが解除されていた。"""
        result = scan_external_locks(
            [self._locked_task()],
            remote_branches=[("feat/x", None)],
            prs=[],
            active_branches=[],
        )
        assert result.to_unlock == []
        assert result.to_lock == []

    def test_keeps_existing_lock_when_remote_branches_is_a_single_use_iterator(self):
        """#261 Reproducer: `remote_branches`にgenerator等の単回走査イテレータが
        渡されると、2回走査する実装ではhas_unknown_branch_footprint判定が常に
        Falseとなり、fail-closed判定が無効化されて既存lockが解除されうる。"""

        def remote_branches_gen():
            yield ("feat/x", None)

        result = scan_external_locks(
            [self._locked_task()],
            remote_branches=remote_branches_gen(),
            prs=[],
            active_branches=[],
        )
        assert result.to_unlock == []
        assert result.to_lock == []

    def test_locks_queued_task_when_remote_branches_is_a_single_use_iterator(self):
        def remote_branches_gen():
            yield ("feat/x", None)

        queued = [_task(1, footprint=("src/foo.py",))]
        result = scan_external_locks(
            queued,
            remote_branches=remote_branches_gen(),
            prs=[],
            active_branches=[],
        )
        assert [t.issue_number for t in result.to_lock] == [1]

    def test_locks_queued_task_when_branch_footprint_is_unknown(self):
        queued = [_task(1, footprint=("src/foo.py",))]
        result = scan_external_locks(
            queued,
            remote_branches=[("feat/x", None)],
            prs=[],
            active_branches=[],
        )
        assert [t.issue_number for t in result.to_lock] == [1]

    def test_does_not_lock_task_with_empty_footprint(self):
        """footprint未宣言のtaskはどのブランチとも衝突し得ないため対象外。"""
        queued = [_task(1, footprint=())]
        result = scan_external_locks(
            queued,
            remote_branches=[("feat/x", None)],
            prs=[],
            active_branches=[],
        )
        assert result.to_lock == []

    def test_does_not_lock_task_with_hotspot_only_footprint(self):
        queued = [_task(1, footprint=("uv.lock",))]
        result = scan_external_locks(
            queued,
            remote_branches=[("feat/x", None)],
            prs=[],
            active_branches=[],
        )
        assert result.to_lock == []

    def test_unknown_footprint_of_active_branch_is_ignored(self):
        """dispatcher自身が管理するアクティブブランチの差分不明は対象外。"""
        queued = [_task(1, footprint=("src/foo.py",))]
        result = scan_external_locks(
            queued,
            remote_branches=[("claude/issue-5-x", None)],
            prs=[],
            active_branches=["claude/issue-5-x"],
        )
        assert result.to_lock == []

    def test_done_task_with_lock_is_still_unlocked_despite_unknown(self):
        done_locked_task = Task(
            issue_number=1,
            subtask_id="task-1",
            footprint=("src/foo.py",),
            symbols=(),
            risk=False,
            priority="medium",
            progress_partial=False,
            status_labels=("status:done", "status:external-lock"),
            created_at="2026-01-01T00:00:00+00:00",
        )
        result = scan_external_locks(
            [done_locked_task],
            remote_branches=[("feat/x", None)],
            prs=[],
            active_branches=[],
        )
        assert [t.issue_number for t in result.to_unlock] == [1]

    def test_known_footprints_still_behave_normally_alongside_unknown(self):
        """不明ブランチがあっても、既知footprintとの重複判定は通常通り機能する。"""
        queued = [
            _task(1, footprint=("src/foo.py",)),
            _task(2, footprint=()),
        ]
        result = scan_external_locks(
            queued,
            remote_branches=[("feat/known", ("src/other.py",)), ("feat/x", None)],
            prs=[],
            active_branches=[],
        )
        assert [t.issue_number for t in result.to_lock] == [1]


class TestCheckFootprintDeviation:
    def test_returns_files_outside_declared_footprint(self):
        with patch("orchestune.dispatch.locks.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout="1\t0\tsrc/foo.py\n20\t0\tsrc/unexpected.py\n",
                stderr="",
            )
            deviated = check_footprint_deviation(
                "worktrees/w1", declared_footprint=("src/foo.py",)
            )
        assert deviated == ["src/unexpected.py"]

    def test_no_deviation_returns_empty(self):
        with patch("orchestune.dispatch.locks.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout="1\t0\tsrc/foo.py\n", stderr=""
            )
            deviated = check_footprint_deviation(
                "worktrees/w1", declared_footprint=("src/foo.py",)
            )
        assert deviated == []

    def test_small_deviation_within_buffer_is_ignored(self):
        """#200: 数行程度の微小な逸脱はライブロック防止のバッファとして無視する。"""
        with patch("orchestune.dispatch.locks.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout="2\t1\tsrc/tiny_new_file.py\n",
                stderr="",
            )
            deviated = check_footprint_deviation(
                "worktrees/w1",
                declared_footprint=("src/foo.py",),
                min_changed_lines=5,
            )
        assert deviated == []

    def test_large_deviation_exceeding_buffer_is_reported(self):
        with patch("orchestune.dispatch.locks.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout="10\t2\tsrc/large_new_file.py\n",
                stderr="",
            )
            deviated = check_footprint_deviation(
                "worktrees/w1",
                declared_footprint=("src/foo.py",),
                min_changed_lines=5,
            )
        assert deviated == ["src/large_new_file.py"]

    def test_binary_file_change_always_reported_regardless_of_buffer(self):
        with patch("orchestune.dispatch.locks.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout="-\t-\tsrc/image.png\n", stderr=""
            )
            deviated = check_footprint_deviation(
                "worktrees/w1",
                declared_footprint=(),
                min_changed_lines=100,
            )
        assert deviated == ["src/image.png"]

    def test_hotspot_files_are_ignored_from_deviation(self):
        with patch("orchestune.dispatch.locks.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout="10\t0\tuv.lock\n10\t0\tsrc/routes.py\n10\t0\tsrc/unexpected.py\n",
                stderr="",
            )
            deviated = check_footprint_deviation(
                "worktrees/w1",
                declared_footprint=(),
            )
        assert deviated == ["src/unexpected.py"]

    def test_respects_custom_base_branch(self):
        with patch("orchestune.dispatch.locks.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout="", stderr=""
            )
            check_footprint_deviation(
                "worktrees/w1",
                declared_footprint=(),
                base="parent/issue-12",
            )
            mock_run.assert_called_once()
            called_args = mock_run.call_args[0][0]
            assert called_args[-1] == "parent/issue-12...HEAD"
            assert mock_run.call_args.kwargs["cwd"] == "worktrees/w1"

    def test_deviation_error_returns_none(self):
        with patch(
            "orchestune.dispatch.locks.subprocess.run",
            side_effect=OSError("git command failed"),
        ):
            deviated = check_footprint_deviation(
                "worktrees/w1",
                declared_footprint=(),
            )
        assert deviated is None


class TestSyncExternalLocks:
    @patch("orchestune.dispatch.phase.rebase.list_remote_branches", autospec=True)
    def test_sync_external_locks_unlocks_without_requeue_for_done_tasks(
        self, mock_list_branches, tmp_path, fake_forge
    ):
        mock_list_branches.return_value = []

        done_task = Task(
            issue_number=1,
            subtask_id="task-1",
            footprint=("src/shared.py",),
            symbols=(),
            risk=False,
            priority="medium",
            progress_partial=False,
            status_labels=("status:done", "status:external-lock"),
            created_at="2026-01-01T00:00:00+00:00",
        )

        run_state = RunState(active_worktrees={})
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            apply=True,
            forge=fake_forge,
        )

        res = _sync_external_locks(
            tasks_by_issue={1: done_task},
            prs=[],
            run_state=run_state,
            config=config,
            view=LockDependencyTestView.from_tasks([done_task]),
        )

        assert res.to_lock == []
        assert [t.issue_number for t in res.to_unlock] == [1]

        fake_forge.remove_label.assert_called_once_with(1, "status:external-lock")
        assert fake_forge.add_label.call_count == 0

    def test_write_github_step_summary(self, tmp_path):
        summary_file = tmp_path / "step_summary.md"

        task_selected = Task(
            issue_number=10,
            subtask_id="task-launch-10",
            footprint=(),
            symbols=(),
            risk=False,
            priority="high",
            progress_partial=False,
            status_labels=(),
            created_at="2026-01-01T00:00:00+00:00",
        )
        task_lock = Task(
            issue_number=20,
            subtask_id="task-lock-20",
            footprint=(),
            symbols=(),
            risk=False,
            priority="medium",
            progress_partial=False,
            status_labels=(),
            created_at="2026-01-01T00:00:00+00:00",
        )

        cycle_report = CycleReport(
            selected=[task_selected],
            quota_slots_available=1,
            lock_changes={
                "to_lock": [task_lock],
                "to_unlock": [],
            },
            deviation_events=[],
            completion_events=[],
            promotion_events=[],
            applied=True,
        )

        integrator_report = {
            "status": "partial_success",
            "merged": ["task-merged-1"],
            "failed": ["task-failed-2"],
            "failed_reasons": {
                "task-failed-2": "CI verification failed\nDetailed error message here"
            },
        }

        write_github_step_summary(
            cycle_report=cycle_report,
            integrator_report=integrator_report,
            summary_path=str(summary_file),
        )

        assert summary_file.exists()
        content = summary_file.read_text(encoding="utf-8")
        assert "## 🤖 Orchestune Dispatch Summary" in content
        assert "### 🔍 仮マージ検証（Integrator）結果" in content
        assert "全体ステータス: **partial_success**" in content
        assert "| `task-merged-1` | ✅ 成功 |" in content
        assert "| `task-failed-2` | ❌ 失敗 | CI verification failed |" in content
        assert "### 🚀 新規起動タスク" in content
        assert "| `task-launch-10` | #10 | high |" in content
        assert "### 🔒 外部ロック（External Lock）変更" in content
        assert (
            "| `task-lock-20` | #20 | 🔒 ロック付与 (`status:external-lock`) |"
            in content
        )

    def test_write_github_step_summary_includes_integration_pr_link(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("GITHUB_REPOSITORY", "Saltmu/manuscriptune")
        summary_file = tmp_path / "step_summary.md"

        integrator_report = {
            "status": "success",
            "merged": ["task-merged-1"],
            "failed": [],
            "integration_pr_number": 315,
        }

        write_github_step_summary(
            cycle_report=None,
            integrator_report=integrator_report,
            summary_path=str(summary_file),
        )

        content = summary_file.read_text(encoding="utf-8")
        assert "統合PR #315" in content
        assert "https://github.com/Saltmu/manuscriptune/pull/315" in content

    def test_write_github_step_summary_without_repository_env_omits_link(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
        summary_file = tmp_path / "step_summary.md"

        integrator_report = {
            "status": "success",
            "merged": ["task-merged-1"],
            "failed": [],
            "integration_pr_number": 315,
        }

        write_github_step_summary(
            cycle_report=None,
            integrator_report=integrator_report,
            summary_path=str(summary_file),
        )

        content = summary_file.read_text(encoding="utf-8")
        assert "統合PR #315" in content
        assert "https://github.com/" not in content

    def test_write_github_step_summary_no_pr_number_omits_pr_line(self, tmp_path):
        summary_file = tmp_path / "step_summary.md"

        integrator_report = {
            "status": "success",
            "merged": ["task-merged-1"],
            "failed": [],
            "integration_pr_number": None,
        }

        write_github_step_summary(
            cycle_report=None,
            integrator_report=integrator_report,
            summary_path=str(summary_file),
        )

        content = summary_file.read_text(encoding="utf-8")
        assert "統合PR" not in content


class TestExternalLockConflicts:
    """#787: ロック理由（衝突相手のブランチ/PRと衝突ファイル）を観測可能にする。"""

    def test_reports_conflicting_branch_and_files(self):
        queued = [_task(1, footprint=("tests/conftest.py", "src/only_mine.py"))]
        result = scan_external_locks(
            queued,
            remote_branches=[
                ("fix/issue-777-branch-naming", ("tests/conftest.py", "src/other.py"))
            ],
            prs=[],
            active_branches=[],
        )
        assert result.conflicts[1] == (
            ExternalLockConflict(
                kind="branch",
                source="fix/issue-777-branch-naming",
                files=("tests/conftest.py",),
            ),
        )

    def test_reports_conflicting_pr_number_and_files(self):
        queued = [_task(1, footprint=("src/shared.py",))]
        prs = [
            PrRecord(number=99, head_ref="feat/other", changed_files=("src/shared.py",))
        ]
        result = scan_external_locks(
            queued, remote_branches=[], prs=prs, active_branches=[]
        )
        assert result.conflicts[1] == (
            ExternalLockConflict(kind="pr", source="#99", files=("src/shared.py",)),
        )

    def test_reports_conflicts_for_task_that_stays_locked(self):
        """継続ロック中のタスクは`to_lock`に載らないため、
        `conflicts`から理由を引けないと運用者は原因を追えない（#695の実例）。"""
        locked = [
            _task(
                695,
                footprint=("tests/conftest.py",),
                status_labels=("status:external-lock",),
            )
        ]
        result = scan_external_locks(
            locked,
            remote_branches=[("fix/issue-777-branch-naming", ("tests/conftest.py",))],
            prs=[],
            active_branches=[],
        )
        assert result.to_lock == []
        assert result.to_unlock == []
        assert result.conflicts[695] == (
            ExternalLockConflict(
                kind="branch",
                source="fix/issue-777-branch-naming",
                files=("tests/conftest.py",),
            ),
        )

    def test_records_no_conflict_for_unlocked_task(self):
        queued = [_task(1, footprint=("src/unique.py",))]
        result = scan_external_locks(
            queued,
            remote_branches=[("feat/other", ("src/shared.py",))],
            prs=[],
            active_branches=[],
        )
        assert result.conflicts == {}

    def test_records_branch_diff_unknown_conflict(self):
        """差分取得不能ブランチによるfail closedロックは、専用の種別で観測できる。"""
        queued = [_task(1, footprint=("src/unrelated.py",))]
        result = scan_external_locks(
            queued,
            remote_branches=[("feat/unfetchable", None)],
            prs=[],
            active_branches=[],
        )
        assert [t.issue_number for t in result.to_lock] == [1]
        assert result.conflicts[1] == (
            ExternalLockConflict(
                kind="branch-diff-unknown", source="feat/unfetchable", files=()
            ),
        )

    def test_records_pr_files_truncated_conflict(self):
        queued = [_task(1, footprint=("src/unrelated.py",))]
        prs = [
            PrRecord(
                number=99,
                head_ref="feat/truncated",
                changed_files=("file1.py",),
                is_files_truncated=True,
            )
        ]
        result = scan_external_locks(
            queued, remote_branches=[], prs=prs, active_branches=[]
        )
        assert result.conflicts[1] == (
            ExternalLockConflict(kind="pr-files-truncated", source="#99", files=()),
        )

    def test_conflict_files_exclude_hotspot_paths(self):
        """hotspotファイルはロック判定から除外されるため、理由にも現れない。"""
        queued = [_task(1, footprint=("uv.lock", "src/shared.py"))]
        result = scan_external_locks(
            queued,
            remote_branches=[("feat/other", ("uv.lock", "src/shared.py"))],
            prs=[],
            active_branches=[],
        )
        assert result.conflicts[1] == (
            ExternalLockConflict(
                kind="branch", source="feat/other", files=("src/shared.py",)
            ),
        )

    def test_conflicts_are_deterministically_ordered(self):
        """同一の衝突集合からは毎サイクル同一の並びが得られる
        （Issueコメントの本文比較によるdedupがフラッピングしないため）。"""
        queued = [_task(1, footprint=("a.py", "b.py"))]
        prs = [
            PrRecord(number=7, head_ref="feat/z", changed_files=("b.py",)),
            PrRecord(number=3, head_ref="feat/y", changed_files=("a.py",)),
        ]
        result = scan_external_locks(
            queued,
            remote_branches=[("feat/b", ("b.py",)), ("feat/a", ("a.py", "b.py"))],
            prs=prs,
            active_branches=[],
        )
        assert result.conflicts[1] == (
            ExternalLockConflict(
                kind="branch", source="feat/a", files=("a.py", "b.py")
            ),
            ExternalLockConflict(kind="branch", source="feat/b", files=("b.py",)),
            ExternalLockConflict(kind="pr", source="#3", files=("a.py",)),
            ExternalLockConflict(kind="pr", source="#7", files=("b.py",)),
        )

    def test_done_task_records_no_conflict(self):
        done = [_task(1, footprint=("src/shared.py",), status_labels=("status:done",))]
        result = scan_external_locks(
            done,
            remote_branches=[("feat/other", ("src/shared.py",))],
            prs=[],
            active_branches=[],
        )
        assert result.conflicts == {}


class TestEscalatedExternalLockScan:
    """#1654: 人の確認待ちのタスクを判定結果に載せ、通知文を切り替えられるようにする。"""

    @pytest.mark.parametrize(
        "label", ["status:blocked-human-review", "status:manual-merge-required"]
    )
    def test_escalated_task_is_recorded(self, label):
        locked = [
            _task(
                1654,
                footprint=("tests/conftest.py",),
                status_labels=(label, "status:external-lock"),
            )
        ]
        result = scan_external_locks(
            locked,
            remote_branches=[("fix/issue-777-branch-naming", ("tests/conftest.py",))],
            prs=[],
            active_branches=[],
        )
        assert result.escalated_issues == frozenset({1654})
        assert result.conflicts[1654]

    @pytest.mark.parametrize("label", ["status:queued", "status:blocked"])
    def test_non_escalated_task_is_not_recorded(self, label):
        queued = [_task(1654, footprint=("tests/conftest.py",), status_labels=(label,))]
        result = scan_external_locks(
            queued,
            remote_branches=[("fix/issue-777-branch-naming", ("tests/conftest.py",))],
            prs=[],
            active_branches=[],
        )
        assert result.escalated_issues == frozenset()
        assert result.conflicts[1654]

    def test_escalated_task_that_is_unlocked_is_still_recorded(self):
        unlocked = [
            _task(
                1654,
                footprint=("tests/conftest.py",),
                status_labels=("status:blocked-human-review", "status:external-lock"),
            )
        ]
        result = scan_external_locks(
            unlocked,
            remote_branches=[],
            prs=[],
            active_branches=[],
        )
        assert [task.issue_number for task in result.to_unlock] == [1654]
        assert result.escalated_issues == frozenset({1654})


class TestCompletedIssueExclusion:
    """#2254: 同一サイクル内で完了確定した Issue を外部ロック対象から除外する。"""

    def test_completed_issue_numbers_skips_conflict_scan(self):
        stale_queued = _task(
            1, footprint=("src/foo.py",), status_labels=("status:queued",)
        )
        result = _scan_external_locks(
            [stale_queued],
            remote_branches=[("fix/issue-99-other", ("src/foo.py",))],
            prs=[],
            active_branches=[],
            view=LockDependencyTestView.from_tasks([stale_queued]),
            completed_issue_numbers={1},
        )
        assert result.to_lock == []
        assert result.to_unlock == []
        assert result.conflicts == {}

    def test_completed_issue_numbers_unlocks_existing_external_lock(self):
        stale_locked = _task(
            1,
            footprint=("src/foo.py",),
            status_labels=("status:queued", "status:external-lock"),
        )
        result = _scan_external_locks(
            [stale_locked],
            remote_branches=[("fix/issue-99-other", ("src/foo.py",))],
            prs=[],
            active_branches=[],
            view=LockDependencyTestView.from_tasks([stale_locked]),
            completed_issue_numbers={1},
        )
        assert result.to_lock == []
        assert [t.issue_number for t in result.to_unlock] == [1]
        assert result.conflicts == {}

    def test_completed_issue_numbers_does_not_skip_other_tasks_in_same_scan(self):
        completed_task = _task(
            1, footprint=("src/foo.py",), status_labels=("status:queued",)
        )
        active_queued = _task(
            2, footprint=("src/foo.py",), status_labels=("status:queued",)
        )
        result = _scan_external_locks(
            [completed_task, active_queued],
            remote_branches=[("fix/issue-99-other", ("src/foo.py",))],
            prs=[],
            active_branches=[],
            view=LockDependencyTestView.from_tasks([completed_task, active_queued]),
            completed_issue_numbers={1},
        )
        assert [t.issue_number for t in result.to_lock] == [2]
        assert result.to_unlock == []
        assert set(result.conflicts) == {2}

    def test_apply_external_lock_sync_does_not_requeue_completed_issue_on_unlock(
        self, tmp_path, fake_forge
    ):
        stale_locked = _task(
            1,
            footprint=("src/foo.py",),
            status_labels=("status:queued", "status:external-lock"),
        )
        lock_result = _scan_external_locks(
            [stale_locked],
            remote_branches=[],
            prs=[],
            active_branches=[],
            view=LockDependencyTestView.from_tasks([stale_locked]),
            completed_issue_numbers={1},
        )
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            apply=True,
            forge=fake_forge,
        )
        _apply_external_lock_sync(
            lock_result,
            config,
            RunState(active_worktrees={}),
            completed_issue_numbers={1},
        )
        fake_forge.remove_label.assert_called_once_with(1, "status:external-lock")
        fake_forge.add_label.assert_not_called()


class TestInProgressTaskExclusion:
    """#2319: 着手済み（status:in-progress）タスクを外部ロック付与対象から除外する。"""

    def test_in_progress_task_skips_branch_pr_remote_lease_and_escalation(self):
        in_progress = _task(
            1, footprint=("src/foo.py",), status_labels=("status:in-progress",)
        )
        occ = ActiveOccupancy(
            issue_number=200,
            owner_kind="interactive",
            footprint=("src/foo.py",),
            shared_contract=None,
            source=OccupancySource.REMOTE_LEASE,
            has_remote_backing=True,
            remote_footprint=("src/foo.py",),
        )
        pr = PrRecord(
            number=50,
            title="PR",
            body="b",
            state="OPEN",
            head_ref="task/issue-50-s",
            base_ref="main",
            changed_files=("src/foo.py",),
        )
        result = _scan_external_locks(
            [in_progress],
            [("fix/issue-99-other", ("src/foo.py",))],
            [pr],
            [],
            view=LockDependencyTestView.from_tasks([in_progress]),
            distributed_occupancies=DistributedOccupancySnapshot(occupancies=(occ,)),
        )
        assert (result.to_lock, result.to_unlock, result.conflicts) == ([], [], {})
        assert not result.escalated_issues

    def test_in_progress_task_unlocks_existing_lock_without_requeue(
        self, tmp_path, fake_forge
    ):
        cfg = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "e.jsonl",
            apply=True,
            forge=fake_forge,
        )
        for labels in (
            ("status:in-progress", "status:external-lock"),
            ("status:in-progress", "status:queued", "status:external-lock"),
        ):
            fake_forge.reset_mock()
            task = _task(1, footprint=("src/foo.py",), status_labels=labels)
            res = scan_external_locks(
                [task], [("fix/issue-99-other", ("src/foo.py",))], [], []
            )
            assert res.to_lock == [] and not res.conflicts
            assert [t.issue_number for t in res.to_unlock] == [1]
            _apply_external_lock_sync(res, cfg, RunState(active_worktrees={}))
            fake_forge.remove_label.assert_called_once_with(1, "status:external-lock")
            fake_forge.add_label.assert_not_called()
