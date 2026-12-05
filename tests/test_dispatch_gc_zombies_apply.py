"""dispatch_gc内のZombie/Timeout回収apply層（ZombieOrTimeoutReclaim実行）テスト。

`tests/test_dispatch_gc_zombies.py`の再肥大化解消のため分割している（#829）。
zombie/timeout判定（decide層）とcollect層は`test_dispatch_gc_zombies.py`に残し、
本ファイルは`_apply_zombie_or_timeout_reclaim`の副作用検証（apply層）のみを扱う。
"""

from unittest.mock import patch

import pytest

from orchestune.consistency.invariants.execution import (
    EXECUTION_TIMED_OUT,
    LOCAL_PROCESS_DEAD,
)
from orchestune.consistency.models import (
    ConsistencyScope,
    RepairCommand,
    RepairStatus,
)
from orchestune.consistency.repairs.execution import COMMAND_RECLAIM
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.gc.zombies import (
    ZombieOrTimeoutReclaim,
    _apply_zombie_or_timeout_reclaim,
    execute_reclaim_repair_command,
)
from orchestune.ledger.run_state import RunState
from tests.dispatch_gc_test_support import _active, _task
from tests.dispatch_gc_test_support import (
    decide_gc_reclaims as _decide_zombie_or_timeout_reclaims,
)

pytestmark = pytest.mark.integration


class TestApplyZombieOrTimeoutReclaim:
    """#233: apply層はdecide層の判定結果に基づき副作用のみを担う。

    worktreeの存在有無は、ZombieOrTimeoutReclaimのフィールドとしては保持せず、
    apply実行の直前に毎回`os.path.exists`で再評価する（#236レビュー対応）。
    そのため各テストはreclaimに存在フラグを注入するのではなく、tmp_pathで
    実際のファイルシステム状態を用意して検証する。
    """

    def _reclaim(self, active, **overrides):
        defaults = dict(
            key="280",
            active=active,
            subtask_id="task-a",
            reason="process disappeared",
            is_timeout=False,
            process_alive=False,
        )
        defaults.update(overrides)
        return ZombieOrTimeoutReclaim(**defaults)

    def test_typed_reclaim_command_uses_existing_safe_lifecycle(
        self, tmp_path, fake_forge
    ):
        active = _active(worktree_path=str(tmp_path))
        run_state = RunState(active_worktrees={"280": active})
        reclaim = self._reclaim(active, finding_codes=(LOCAL_PROCESS_DEAD,))
        command = RepairCommand(
            code=COMMAND_RECLAIM,
            scope=ConsistencyScope.TASK,
            subject_id="280",
            idempotency_key="execution:280:reclaim",
            parameters=(("finding_codes", (LOCAL_PROCESS_DEAD,)),),
        )
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            forge=fake_forge,
        )

        with (
            patch(
                "orchestune.dispatch.gc.zombies.backup_wip_commit",
                autospec=True,
                return_value=None,
            ) as backup,
            patch(
                "orchestune.dispatch.gc.zombies.remove_worktree", autospec=True
            ) as remove,
            patch(
                "orchestune.dispatch.execution_repair.is_process_alive",
                autospec=True,
                return_value=False,
            ),
        ):
            result = execute_reclaim_repair_command(
                command,
                run_state,
                reclaim,
                config,
            )

        assert result.status is RepairStatus.APPLIED
        backup.assert_called_once()
        remove.assert_called_once_with(active.core.worktree_path)
        assert run_state.active_worktrees == {}

    def test_typed_reclaim_command_defers_after_active_execution_changes(
        self, tmp_path, fake_forge
    ):
        active = _active(worktree_path=str(tmp_path))
        replacement = _active(
            pid=4_200_999,
            worktree_path=str(tmp_path / "replacement"),
        )
        reclaim = self._reclaim(active, finding_codes=(LOCAL_PROCESS_DEAD,))
        command = RepairCommand(
            code=COMMAND_RECLAIM,
            scope=ConsistencyScope.TASK,
            subject_id="280",
            idempotency_key="execution:280:reclaim",
            parameters=(("finding_codes", (LOCAL_PROCESS_DEAD,)),),
        )
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            forge=fake_forge,
        )

        with patch(
            "orchestune.dispatch.gc.zombies._apply_zombie_or_timeout_reclaim",
            autospec=True,
        ) as apply_reclaim:
            result = execute_reclaim_repair_command(
                command,
                RunState(active_worktrees={"280": replacement}),
                reclaim,
                config,
            )

        assert result.status is RepairStatus.SKIPPED
        assert result.diagnostics == (
            "reclaim precondition no longer holds for subject 280",
        )
        apply_reclaim.assert_not_called()

    def test_typed_reclaim_rechecks_process_before_side_effects(
        self, tmp_path, fake_forge
    ):
        active = _active(worktree_path=str(tmp_path), pid=4_200_280, started_at=None)
        reclaim = self._reclaim(active, finding_codes=(LOCAL_PROCESS_DEAD,))
        command = RepairCommand(
            code=COMMAND_RECLAIM,
            scope=ConsistencyScope.TASK,
            subject_id="280",
            idempotency_key="execution:280:reclaim",
            parameters=(("finding_codes", (LOCAL_PROCESS_DEAD,)),),
        )
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            forge=fake_forge,
        )

        with (
            patch(
                "orchestune.dispatch.execution_repair.is_process_alive",
                autospec=True,
                return_value=True,
            ),
            patch(
                "orchestune.dispatch.gc.zombies._apply_zombie_or_timeout_reclaim",
                autospec=True,
            ) as apply_reclaim,
        ):
            result = execute_reclaim_repair_command(
                command,
                RunState(active_worktrees={"280": active}),
                reclaim,
                config,
            )

        assert result.status is RepairStatus.SKIPPED
        assert result.diagnostics == (
            "reclaim precondition no longer holds for subject 280",
        )
        apply_reclaim.assert_not_called()

    def test_typed_reclaim_holds_slot_when_cloud_status_is_unknown(
        self, tmp_path, fake_forge
    ):
        """#1154: 状態取得失敗は停止確認ではない。台帳を保持し人間確認へ送る。"""
        active = _active(
            worktree_path=str(tmp_path),
            pid=None,
            external_id="cloud-280",
            started_at=1.0,
        )
        reclaim = self._reclaim(
            active,
            is_timeout=True,
            finding_codes=(EXECUTION_TIMED_OUT,),
        )
        command = RepairCommand(
            code=COMMAND_RECLAIM,
            scope=ConsistencyScope.TASK,
            subject_id="280",
            idempotency_key="execution:280:reclaim",
            parameters=(("finding_codes", (EXECUTION_TIMED_OUT,)),),
        )
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            task_timeout_seconds=60,
            forge=fake_forge,
        )
        run_state = RunState(active_worktrees={"280": active})
        events: list[dict] = []

        with patch.object(
            config.dispatch_target,
            "execution_status",
            side_effect=RuntimeError("provider unavailable"),
        ):
            result = execute_reclaim_repair_command(
                command,
                run_state,
                reclaim,
                config,
                event_sink=events.append,
            )

        assert result.status is RepairStatus.SKIPPED
        assert "280" in run_state.active_worktrees
        assert [e.to_dict()["action"] for e in events] == ["external_execution_held"]
        assert events[0].to_dict()["runtime_state"] == "unknown"
        assert events[0].to_dict()["reason"] == "timeout"
        fake_forge.add_label.assert_any_call(280, "status:blocked-human-review")

    def test_typed_reclaim_command_reports_dry_run_without_false_precondition(
        self, tmp_path, fake_forge
    ):
        active = _active(worktree_path=str(tmp_path))
        reclaim = self._reclaim(active, finding_codes=(LOCAL_PROCESS_DEAD,))
        command = RepairCommand(
            code=COMMAND_RECLAIM,
            scope=ConsistencyScope.TASK,
            subject_id="280",
            idempotency_key="execution:280:reclaim",
            parameters=(("finding_codes", (LOCAL_PROCESS_DEAD,)),),
        )
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=False,
            forge=fake_forge,
        )

        with patch(
            "orchestune.dispatch.gc.zombies._apply_zombie_or_timeout_reclaim",
            autospec=True,
        ) as apply_reclaim:
            result = execute_reclaim_repair_command(
                command,
                RunState(active_worktrees={"280": active}),
                reclaim,
                config,
            )

        assert result.status is RepairStatus.SKIPPED
        assert result.diagnostics == ()
        apply_reclaim.assert_not_called()

    def test_zombie_apply_removes_worktree_and_requeues(self, tmp_path, fake_forge):
        active = _active(worktree_path=str(tmp_path))
        run_state = RunState(active_worktrees={"280": active})
        reclaim = self._reclaim(active)
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            forge=fake_forge,
        )

        with (
            patch(
                "orchestune.dispatch.gc.zombies.backup_wip_commit",
                autospec=True,
                return_value=None,
            ) as mock_backup,
            patch("orchestune.dispatch.gc.zombies.os.kill") as mock_kill,
            patch(
                "orchestune.dispatch.gc.zombies.remove_worktree", autospec=True
            ) as mock_remove_worktree,
        ):
            event = _apply_zombie_or_timeout_reclaim(run_state, reclaim, config)

        mock_backup.assert_called_once_with(
            active.core.worktree_path,
            "WIP: backup by Orchestune GC (process disappeared)",
        )
        mock_kill.assert_not_called()
        mock_remove_worktree.assert_called_once_with(active.core.worktree_path)
        fake_forge.remove_label.assert_called_once_with(280, "status:in-progress")
        fake_forge.add_label.assert_called_once_with(280, "status:queued")
        fake_forge.add_comment.assert_called_once()
        assert run_state.active_worktrees == {}
        assert event.to_dict() == {
            "issue_number": 280,
            "subtask_id": "task-a",
            "action": "gc_reclaimed",
            "reason": "process disappeared",
            # #512: 今回を含む累計回収回数
            "reclaim_count": 1,
        }

    def test_reclaim_adds_queued_before_removing_in_progress(
        self, tmp_path, fake_forge
    ):
        # #381: 途中でクラッシュしてもIssueが必ずいずれかのstatus:*ラベルを
        # 持ち続けるよう、addがremoveより先に呼ばれなければならない。
        active = _active(worktree_path=str(tmp_path))
        run_state = RunState(active_worktrees={"280": active})
        reclaim = self._reclaim(active)
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            forge=fake_forge,
        )
        call_order: list[tuple[str, str]] = []
        fake_forge.remove_label.side_effect = lambda issue, label: call_order.append(
            ("remove", label)
        )
        fake_forge.add_label.side_effect = lambda issue, label: call_order.append(
            ("add", label)
        )

        with (
            patch(
                "orchestune.dispatch.gc.zombies.backup_wip_commit",
                autospec=True,
                return_value=None,
            ),
            patch("orchestune.dispatch.gc.zombies.os.kill"),
            patch("orchestune.dispatch.gc.zombies.remove_worktree", autospec=True),
        ):
            _apply_zombie_or_timeout_reclaim(run_state, reclaim, config)

        assert call_order == [
            ("add", "status:queued"),
            ("remove", "status:in-progress"),
        ]

    def test_removes_stale_blocked_label_alongside_in_progress(
        self, tmp_path, fake_forge
    ):
        # #381レビュー対応(Codex P2): stacked launch中断で取り残された
        # status:blockedも併せて除去し、status:queuedへ確実に収束させる。
        active = _active(worktree_path=str(tmp_path))
        run_state = RunState(active_worktrees={"280": active})
        reclaim = self._reclaim(
            active, status_labels=("status:blocked", "status:in-progress")
        )
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            forge=fake_forge,
        )

        with (
            patch(
                "orchestune.dispatch.gc.zombies.backup_wip_commit",
                autospec=True,
                return_value=None,
            ),
            patch("orchestune.dispatch.gc.zombies.os.kill"),
            patch("orchestune.dispatch.gc.zombies.remove_worktree", autospec=True),
        ):
            _apply_zombie_or_timeout_reclaim(run_state, reclaim, config)

        fake_forge.add_label.assert_called_once_with(280, "status:queued")
        fake_forge.remove_label.assert_any_call(280, "status:in-progress")
        fake_forge.remove_label.assert_any_call(280, "status:blocked")
        assert fake_forge.remove_label.call_count == 2

    def test_does_not_overwrite_terminal_escalation_label(self, tmp_path, fake_forge):
        # 中断した以前の遷移でstatus:manual-merge-requiredが既に付与されている
        # 場合、status:queuedへの書き換えは人間の確認要求を握りつぶしてしまう
        # ため、ラベルには一切触れてはならない。
        active = _active(worktree_path=str(tmp_path))
        run_state = RunState(active_worktrees={"280": active})
        reclaim = self._reclaim(
            active,
            status_labels=("status:manual-merge-required", "status:in-progress"),
        )
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            forge=fake_forge,
        )

        with (
            patch(
                "orchestune.dispatch.gc.zombies.backup_wip_commit",
                autospec=True,
                return_value=None,
            ),
            patch("orchestune.dispatch.gc.zombies.os.kill"),
            patch("orchestune.dispatch.gc.zombies.remove_worktree", autospec=True),
        ):
            event = _apply_zombie_or_timeout_reclaim(run_state, reclaim, config)

        fake_forge.add_label.assert_not_called()
        fake_forge.remove_label.assert_not_called()
        fake_forge.add_comment.assert_called_once()
        assert event is not None
        assert event.to_dict()["action"] == "gc_reclaimed"

    def test_timeout_apply_kills_alive_process(self, tmp_path, fake_forge):
        active = _active(pid=4_200_111, worktree_path=str(tmp_path))
        run_state = RunState(active_worktrees={"280": active})
        reclaim = self._reclaim(
            active, reason="timeout exceeded", is_timeout=True, process_alive=True
        )
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            forge=fake_forge,
        )

        with (
            patch(
                "orchestune.dispatch.gc.zombies.backup_wip_commit",
                autospec=True,
                return_value=None,
            ),
            patch("orchestune.dispatch.gc.zombies.os.kill") as mock_kill,
            patch("orchestune.dispatch.gc.zombies.remove_worktree", autospec=True),
        ):
            _apply_zombie_or_timeout_reclaim(run_state, reclaim, config)

        mock_kill.assert_called_once_with(4_200_111, 9)

    def test_timeout_apply_kills_process_before_backing_up_wip(
        self, tmp_path, fake_forge
    ):
        """#385: タイムアウトかつプロセス生存中のケースでは、対象プロセスが
        まだworktreeへ書き込み中である可能性があるため、WIPバックアップより
        先にプロセスを停止（os.kill）しなければならない。順序が逆だと、
        書き込み途中の不整合なスナップショットやgit操作のロック競合を招く。"""
        active = _active(pid=4_200_111, worktree_path=str(tmp_path))
        run_state = RunState(active_worktrees={"280": active})
        reclaim = self._reclaim(
            active, reason="timeout exceeded", is_timeout=True, process_alive=True
        )
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            forge=fake_forge,
        )

        call_order: list[str] = []

        def fake_kill(pid, sig):
            call_order.append("kill")

        def fake_backup(worktree_path, message):
            call_order.append("backup")
            return None

        with (
            patch(
                "orchestune.dispatch.gc.zombies.backup_wip_commit",
                autospec=True,
                side_effect=fake_backup,
            ),
            patch("orchestune.dispatch.gc.zombies.os.kill", side_effect=fake_kill),
            patch("orchestune.dispatch.gc.zombies.remove_worktree", autospec=True),
        ):
            _apply_zombie_or_timeout_reclaim(run_state, reclaim, config)

        assert call_order == ["kill", "backup"]

    def test_timeout_apply_skips_kill_when_process_already_dead(
        self, tmp_path, fake_forge
    ):
        active = _active(pid=4_200_111, worktree_path=str(tmp_path))
        run_state = RunState(active_worktrees={"280": active})
        reclaim = self._reclaim(
            active, reason="timeout exceeded", is_timeout=True, process_alive=False
        )
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            forge=fake_forge,
        )

        with (
            patch(
                "orchestune.dispatch.gc.zombies.backup_wip_commit",
                autospec=True,
                return_value=None,
            ),
            patch("orchestune.dispatch.gc.zombies.os.kill") as mock_kill,
            patch("orchestune.dispatch.gc.zombies.remove_worktree", autospec=True),
        ):
            _apply_zombie_or_timeout_reclaim(run_state, reclaim, config)

        mock_kill.assert_not_called()

    def test_timeout_apply_skips_kill_when_pid_is_none(self, tmp_path, fake_forge):
        active = _active(pid=None, worktree_path=str(tmp_path))
        run_state = RunState(active_worktrees={"280": active})
        reclaim = self._reclaim(
            active, reason="timeout exceeded", is_timeout=True, process_alive=True
        )
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            forge=fake_forge,
        )

        with (
            patch(
                "orchestune.dispatch.gc.zombies.backup_wip_commit",
                autospec=True,
                return_value=None,
            ),
            patch("orchestune.dispatch.gc.zombies.os.kill") as mock_kill,
            patch("orchestune.dispatch.gc.zombies.remove_worktree", autospec=True),
        ):
            _apply_zombie_or_timeout_reclaim(run_state, reclaim, config)

        mock_kill.assert_not_called()

    def test_kill_exception_is_swallowed(self, tmp_path, fake_forge):
        active = _active(pid=4_200_111, worktree_path=str(tmp_path))
        run_state = RunState(active_worktrees={"280": active})
        reclaim = self._reclaim(
            active, reason="timeout exceeded", is_timeout=True, process_alive=True
        )
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            forge=fake_forge,
        )

        with (
            patch(
                "orchestune.dispatch.gc.zombies.backup_wip_commit",
                autospec=True,
                return_value=None,
            ),
            patch(
                "orchestune.dispatch.gc.zombies.os.kill", side_effect=Exception("boom")
            ),
            patch(
                "orchestune.dispatch.gc.zombies.remove_worktree", autospec=True
            ) as mock_remove_worktree,
        ):
            event = _apply_zombie_or_timeout_reclaim(run_state, reclaim, config)

        mock_remove_worktree.assert_called_once()
        fake_forge.remove_label.assert_called_once()
        fake_forge.add_label.assert_called_once()
        fake_forge.add_comment.assert_called_once()
        assert run_state.active_worktrees == {}
        assert event is not None

    def test_missing_worktree_skips_backup_and_remove_but_still_requeues(
        self, tmp_path, fake_forge
    ):
        active = _active(worktree_path=str(tmp_path / "missing"))
        run_state = RunState(active_worktrees={"280": active})
        reclaim = self._reclaim(active)
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            forge=fake_forge,
        )

        with (
            patch(
                "orchestune.dispatch.gc.zombies.backup_wip_commit", autospec=True
            ) as mock_backup,
            patch(
                "orchestune.dispatch.gc.zombies.remove_worktree", autospec=True
            ) as mock_remove_worktree,
        ):
            event = _apply_zombie_or_timeout_reclaim(run_state, reclaim, config)

        mock_backup.assert_not_called()
        mock_remove_worktree.assert_not_called()
        fake_forge.remove_label.assert_called_once_with(280, "status:in-progress")
        fake_forge.add_label.assert_called_once_with(280, "status:queued")
        assert (
            "物理worktreeが見つからなかったため"
            in fake_forge.add_comment.call_args.args[1]
        )
        assert run_state.active_worktrees == {}
        assert event is not None

    def test_backup_failure_skips_reclaim_and_returns_none(self, tmp_path, fake_forge):
        active = _active(worktree_path=str(tmp_path))
        run_state = RunState(active_worktrees={"280": active})
        reclaim = self._reclaim(active)
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            forge=fake_forge,
        )

        with (
            patch(
                "orchestune.dispatch.gc.zombies.backup_wip_commit",
                autospec=True,
                return_value="git commit failed",
            ),
            patch("orchestune.dispatch.gc.zombies.os.kill") as mock_kill,
            patch(
                "orchestune.dispatch.gc.zombies.remove_worktree", autospec=True
            ) as mock_remove_worktree,
        ):
            event = _apply_zombie_or_timeout_reclaim(run_state, reclaim, config)

        assert event is None
        fake_forge.add_comment.assert_called_once()
        assert "git commit failed" in fake_forge.add_comment.call_args.args[1]
        fake_forge.remove_label.assert_not_called()
        fake_forge.add_label.assert_not_called()
        mock_kill.assert_not_called()
        mock_remove_worktree.assert_not_called()
        assert run_state.active_worktrees == {"280": active}

    def test_dry_run_returns_event_without_side_effects(self, tmp_path, fake_forge):
        active = _active(worktree_path=str(tmp_path))
        run_state = RunState(active_worktrees={"280": active})
        reclaim = self._reclaim(active)
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=False,
            forge=fake_forge,
        )

        with (
            patch(
                "orchestune.dispatch.gc.zombies.backup_wip_commit", autospec=True
            ) as mock_backup,
            patch("orchestune.dispatch.gc.zombies.os.kill") as mock_kill,
            patch(
                "orchestune.dispatch.gc.zombies.remove_worktree", autospec=True
            ) as mock_remove_worktree,
        ):
            event = _apply_zombie_or_timeout_reclaim(run_state, reclaim, config)

        mock_backup.assert_not_called()
        mock_kill.assert_not_called()
        mock_remove_worktree.assert_not_called()
        fake_forge.remove_label.assert_not_called()
        fake_forge.add_label.assert_not_called()
        fake_forge.add_comment.assert_not_called()
        assert run_state.active_worktrees == {"280": active}
        assert event.to_dict() == {
            "issue_number": 280,
            "subtask_id": "task-a",
            "action": "gc_reclaimed",
            "reason": "process disappeared",
            # #512: 今回を含む累計回収回数
            "reclaim_count": 1,
        }

    def test_event_shape_omits_worktree_path(self, tmp_path, fake_forge):
        active = _active(worktree_path=str(tmp_path))
        run_state = RunState(active_worktrees={"280": active})
        reclaim = self._reclaim(active)
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=False,
            forge=fake_forge,
        )

        event = _apply_zombie_or_timeout_reclaim(run_state, reclaim, config)

        assert event is not None
        assert set(event.to_dict()) == {
            "issue_number",
            "subtask_id",
            "action",
            "reason",
            "reclaim_count",
        }

    def test_apply_backs_up_worktree_created_after_decide(self, tmp_path, fake_forge):
        """#236レビュー対応: decide時点では存在しなかったworktreeが、apply実行
        直前に作成された場合でも、apply側の再評価によりバックアップ・削除が
        正しく行われること（decide時点のスナップショットを固定して信用しない）。
        """
        worktree_dir = tmp_path / "wt"
        active = _active(
            worktree_path=str(worktree_dir), pid=4_200_111, started_at=1_000.0
        )
        run_state = RunState(active_worktrees={"280": active})
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            forge=fake_forge,
            task_timeout_seconds=60,
        )

        with patch(
            "orchestune.dispatch.execution_repair.is_process_alive",
            autospec=True,
            return_value=True,
        ):
            reclaims = _decide_zombie_or_timeout_reclaims(
                run_state,
                {280: _task(status_labels=("status:in-progress",))},
                config,
                None,
                now=2_000.0,
            )
        assert len(reclaims) == 1

        # decideからapply実行までの間にworktreeが作成されたことを模する。
        worktree_dir.mkdir()

        with (
            patch(
                "orchestune.dispatch.gc.zombies.backup_wip_commit",
                autospec=True,
                return_value=None,
            ) as mock_backup,
            patch(
                "orchestune.dispatch.gc.zombies.remove_worktree", autospec=True
            ) as mock_remove_worktree,
        ):
            event = _apply_zombie_or_timeout_reclaim(run_state, reclaims[0], config)

        mock_backup.assert_called_once_with(
            str(worktree_dir), "WIP: backup by Orchestune GC (timeout exceeded)"
        )
        mock_remove_worktree.assert_called_once_with(str(worktree_dir))
        assert event is not None

    def test_apply_skips_backup_when_worktree_removed_after_decide(
        self, tmp_path, fake_forge
    ):
        """#236レビュー対応: decide時点では存在したworktreeが、apply実行直前に
        削除された場合でも、apply側の再評価によりバックアップ・削除処理を安全に
        スキップし、orphan worktreeの参照や不要な操作を残さないこと。
        """
        worktree_dir = tmp_path / "wt"
        worktree_dir.mkdir()
        active = _active(
            worktree_path=str(worktree_dir), pid=4_200_111, started_at=None
        )
        run_state = RunState(active_worktrees={"280": active})
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            forge=fake_forge,
            zombie_gc=True,
            task_timeout_seconds=0,
        )

        with (
            patch(
                "orchestune.dispatch.execution_repair.is_process_alive",
                autospec=True,
                return_value=False,
            ),
        ):
            reclaims = _decide_zombie_or_timeout_reclaims(
                run_state,
                {280: _task(status_labels=("status:in-progress",))},
                config,
                None,
                now=2_000.0,
            )
        assert len(reclaims) == 1

        # decideからapply実行までの間にworktreeが削除されたことを模する。
        worktree_dir.rmdir()

        with (
            patch(
                "orchestune.dispatch.gc.zombies.backup_wip_commit", autospec=True
            ) as mock_backup,
            patch(
                "orchestune.dispatch.gc.zombies.remove_worktree", autospec=True
            ) as mock_remove_worktree,
        ):
            event = _apply_zombie_or_timeout_reclaim(run_state, reclaims[0], config)

        mock_backup.assert_not_called()
        mock_remove_worktree.assert_not_called()
        fake_forge.remove_label.assert_called_once_with(280, "status:in-progress")
        fake_forge.add_label.assert_called_once_with(280, "status:queued")
        assert (
            "物理worktreeが見つからなかったため"
            in fake_forge.add_comment.call_args.args[1]
        )
        assert run_state.active_worktrees == {}
        assert event is not None

    def test_apply_zombie_reclaim_skips_interactive_ownership(
        self, tmp_path, fake_forge
    ):
        """owner_kind=interactive の active は _apply_zombie_or_timeout_reclaim で
        副作用（プロセスkill、worktree削除、ラベル変更）を実行せず除外イベントを返す。"""
        active = _active(
            worktree_path=str(tmp_path / "interactive-worktree"),
            owner_kind="interactive",
            claim_id="claim-apply-1",
        )
        run_state = RunState(active_worktrees={"280": active})
        reclaim = self._reclaim(active, finding_codes=(LOCAL_PROCESS_DEAD,))
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            forge=fake_forge,
        )

        with (
            patch(
                "orchestune.dispatch.gc.zombies.backup_wip_commit", autospec=True
            ) as mock_backup,
            patch(
                "orchestune.dispatch.gc.zombies.remove_worktree", autospec=True
            ) as mock_remove,
            patch("os.kill") as mock_kill,
        ):
            event = _apply_zombie_or_timeout_reclaim(run_state, reclaim, config)

        mock_backup.assert_not_called()
        mock_remove.assert_not_called()
        mock_kill.assert_not_called()
        fake_forge.remove_label.assert_not_called()
        fake_forge.add_label.assert_not_called()
        assert "280" in run_state.active_worktrees
        assert event is not None
        assert event.to_dict()["action"] == "gc_reclaim_excluded_interactive"
        assert event.to_dict()["issue_number"] == 280

    def test_execute_reclaim_repair_command_skips_interactive_ownership(
        self, tmp_path, fake_forge
    ):
        """execute_reclaim_repair_command は owner_kind=interactive を安全にスキップし
        event_sink に除外イベントを通知する。"""
        active = _active(
            worktree_path=str(tmp_path / "interactive-worktree"),
            owner_kind="interactive",
        )
        run_state = RunState(active_worktrees={"280": active})
        reclaim = self._reclaim(active, finding_codes=(LOCAL_PROCESS_DEAD,))
        command = RepairCommand(
            code=COMMAND_RECLAIM,
            scope=ConsistencyScope.TASK,
            subject_id="280",
            idempotency_key="execution:280:reclaim",
            parameters=(("finding_codes", (LOCAL_PROCESS_DEAD,)),),
        )
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            forge=fake_forge,
        )
        sink_events: list[dict] = []

        result = execute_reclaim_repair_command(
            command,
            run_state,
            reclaim,
            config,
            event_sink=sink_events.append,
        )

        assert result.status is RepairStatus.SKIPPED
        assert "interactive" in result.diagnostics[0]
        assert len(sink_events) == 1
        assert sink_events[0].to_dict()["action"] == "gc_reclaim_excluded_interactive"
        assert "280" in run_state.active_worktrees
