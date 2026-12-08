"""dispatch_gc内のZombie・Timeout回収（collect/decide層）テスト。

`tests/test_dispatch_gc.py`の肥大化解消のため分割している（#345）。
完了ワークツリー処理は`test_dispatch_gc_completion.py`、gitプリミティブや
`dispatch_gc.py`自身のルール・エンドツーエンド統合テストは
`test_dispatch_gc.py`に残している。apply層（`_apply_zombie_or_timeout_reclaim`の
副作用検証）は再肥大化のため`test_dispatch_gc_zombies_apply.py`へ分割している（#829）。
"""

from unittest.mock import patch

import pytest

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.gc import zombies
from orchestune.ledger.run_state import RunState
from tests.dispatch_gc_test_support import _active, _task
from tests.dispatch_gc_test_support import (
    decide_gc_reclaims as _decide_zombie_or_timeout_reclaims,
)
from tests.dispatch_gc_test_support import (
    run_gc_reclaims as _collect_zombies_and_timeouts,
)
from tests.dispatch_io_ports_support import FakeGcRuntimePorts

pytestmark = pytest.mark.integration


class TestCollectZombiesAndTimeouts:
    def test_handleless_recovery_without_worktree_is_reclaimed(
        self, tmp_path, fake_forge
    ):
        """#383の自己修復entryはカーネル判断で回収される。"""
        active = _active(
            started_at=None,
            worktree_path=str(tmp_path / "missing-worktree"),
            pid=None,
        )
        run_state = RunState(active_worktrees={"280": active})
        task = _task(status_labels=("status:in-progress",))
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            task_timeout_seconds=60,
            forge=fake_forge,
        )

        with (
            patch("orchestune.dispatch.phase.gc.time.time", return_value=2_000.0),
        ):
            events = _collect_zombies_and_timeouts(
                run_state, {active.core.issue_number: task}, config
            )

        assert len(events) == 1
        assert events[0].to_dict()["reason"] == "process disappeared"
        assert run_state.active_worktrees == {}
        fake_forge.remove_label.assert_called_once_with(280, "status:in-progress")
        fake_forge.add_label.assert_called_once_with(280, "status:queued")

    @pytest.mark.parametrize("launch_phase", [None, "failed"])
    def test_dispatch_prelaunch_orphan_with_physical_worktree_is_safely_reclaimed(
        self, tmp_path, fake_forge, launch_phase
    ):
        """#964: dispatch claim成功後・provider未呼出の孤児予約（worktreeあり）は安全に回収される。"""
        worktree_path = tmp_path / f"prelaunch-worktree-{launch_phase}"
        worktree_path.mkdir(parents=True)
        active = _active(
            started_at=None,
            worktree_path=str(worktree_path),
            pid=None,
            owner_kind="dispatch",
            claim_id="claim-test-123",
            claim_stage="ACTIVE_SAVED",
            launch_phase=launch_phase,
        )
        run_state = RunState(active_worktrees={"280": active})
        task = _task(status_labels=("status:in-progress",))
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            task_timeout_seconds=60,
            forge=fake_forge,
        )

        ports = FakeGcRuntimePorts()

        with (
            patch("orchestune.dispatch.phase.gc.time.time", return_value=2_000.0),
            patch.object(zombies, "backup_wip_commit", ports.backup_wip_commit),
            patch.object(zombies, "remove_worktree", ports.remove_worktree),
        ):
            events = _collect_zombies_and_timeouts(
                run_state, {active.core.issue_number: task}, config
            )

        assert len(events) == 1
        assert events[0].to_dict()["reason"] == "claimed but never launched"
        assert run_state.active_worktrees == {}
        assert len(ports.removed_worktrees) == 1
        fake_forge.remove_label.assert_called_once_with(280, "status:in-progress")
        fake_forge.add_label.assert_called_once_with(280, "status:queued")

    def test_dispatch_prelaunch_orphan_not_reclaimed_when_launching_or_launched(
        self, tmp_path, fake_forge
    ):
        """#964: launch_phaseがlaunchingまたはlaunchedの場合は回収されない。"""
        worktree_path = tmp_path / "launching-worktree"
        worktree_path.mkdir(parents=True)
        active = _active(
            started_at=None,
            worktree_path=str(worktree_path),
            pid=None,
            owner_kind="dispatch",
            claim_id="claim-test-456",
            claim_stage="ACTIVE_SAVED",
            launch_phase="launching",
        )
        run_state = RunState(active_worktrees={"280": active})
        task = _task(status_labels=("status:in-progress",))
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            task_timeout_seconds=60,
            forge=fake_forge,
        )

        with patch("orchestune.dispatch.phase.gc.time.time", return_value=2_000.0):
            events = _collect_zombies_and_timeouts(
                run_state, {active.core.issue_number: task}, config
            )

        assert events == []
        assert "280" in run_state.active_worktrees

    def test_timeout_without_physical_worktree_requeues_issue(
        self, tmp_path, fake_forge
    ):
        """#198: run_stateを削除するGC回収は、worktreeの有無にかかわらず
        GitHubのprimary stateもqueuedへ遷移させる。"""
        active = _active(
            started_at=1_000.0,
            worktree_path=str(tmp_path / "missing-worktree"),
            pid=4_200_111,
        )
        run_state = RunState(active_worktrees={"280": active})
        task = _task(status_labels=("status:in-progress",))
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            task_timeout_seconds=60,
            forge=fake_forge,
        )

        with (
            patch("orchestune.dispatch.phase.gc.time.time", return_value=2_000.0),
            patch(
                "orchestune.dispatch.execution_repair.is_process_alive",
                autospec=True,
                return_value=True,
            ),
        ):
            events = _collect_zombies_and_timeouts(
                run_state, {active.core.issue_number: task}, config
            )

        assert events[0].to_dict()["reason"] == "timeout exceeded"
        assert run_state.active_worktrees == {}
        fake_forge.remove_label.assert_called_once_with(280, "status:in-progress")
        fake_forge.add_label.assert_called_once_with(280, "status:queued")

    def test_held_worktree_is_not_reclaimed(self, tmp_path, fake_forge):
        """同一サイクルで人間確認待ちになったworktreeはGC対象から除外する。"""
        active = _active(pid=None)
        run_state = RunState(active_worktrees={"280": active})
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            zombie_gc=True,
            forge=fake_forge,
        )

        events = _collect_zombies_and_timeouts(
            run_state,
            {},
            config,
            held_worktree_paths={active.core.worktree_path},
        )

        assert events == []
        assert run_state.active_worktrees == {"280": active}
        fake_forge.remove_label.assert_not_called()
        fake_forge.add_label.assert_not_called()
        fake_forge.add_comment.assert_not_called()


class TestDecideZombieOrTimeoutReclaims:
    """#233: decide層は副作用（github/os.kill/subprocess呼び出し）を一切行わない。"""

    def test_zombie_dead_process_with_dirty_worktree_is_reclaimed(
        self, tmp_path, fake_forge
    ):
        active = _active(worktree_path=str(tmp_path), pid=4_200_111, started_at=None)
        run_state = RunState(active_worktrees={"280": active})
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            zombie_gc=True,
            task_timeout_seconds=0,
            forge=fake_forge,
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
        reclaim = reclaims[0]
        assert reclaim.reason == "process disappeared"
        assert reclaim.is_timeout is False
        assert reclaim.process_alive is False

    def test_dead_process_with_clean_worktree_is_reclaimed_as_zombie(
        self, tmp_path, fake_forge
    ):
        active = _active(worktree_path=str(tmp_path), pid=4_200_111, started_at=None)
        run_state = RunState(active_worktrees={"280": active})
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            zombie_gc=True,
            task_timeout_seconds=0,
            forge=fake_forge,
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
        reclaim = reclaims[0]
        assert reclaim.reason == "process disappeared"
        assert reclaim.is_timeout is False
        assert reclaim.process_alive is False

    def test_cloud_handle_without_pid_is_not_reclaimed_as_zombie(
        self, tmp_path, fake_forge
    ):
        """クラウド実行はローカルPIDを持たないため、進行中のセッションを
        process disappeared と誤認してはならない。"""
        active = _active(worktree_path=str(tmp_path), pid=None, started_at=1_000.0)
        run_state = RunState(active_worktrees={"280": active})
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            zombie_gc=True,
            task_timeout_seconds=0,
            forge=fake_forge,
        )

        reclaims = _decide_zombie_or_timeout_reclaims(
            run_state, {}, config, None, now=2_000.0
        )

        assert reclaims == []

    def test_timeout_exceeded_reclaims_with_reason_timeout(self, tmp_path, fake_forge):
        active = _active(started_at=1_000.0, pid=4_200_111)
        run_state = RunState(active_worktrees={"280": active})
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            task_timeout_seconds=60,
            forge=fake_forge,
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
        reclaim = reclaims[0]
        assert reclaim.reason == "timeout exceeded"
        assert reclaim.is_timeout is True
        assert reclaim.process_alive is True

    def test_unknown_start_time_is_not_timed_out(self, tmp_path, fake_forge):
        active = _active(started_at=None, pid=4_200_111)
        run_state = RunState(active_worktrees={"280": active})
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            task_timeout_seconds=60,
            forge=fake_forge,
        )

        with patch(
            "orchestune.dispatch.execution_repair.is_process_alive",
            autospec=True,
            return_value=True,
        ):
            reclaims = _decide_zombie_or_timeout_reclaims(
                run_state, {}, config, None, now=2_000.0
            )

        assert reclaims == []

    def test_self_healed_entry_without_worktree_or_start_time_is_reclaimed(
        self, tmp_path, fake_forge
    ):
        """#383の孤立entryはカーネルfindingから回収される。"""
        active = _active(
            worktree_path=str(tmp_path / "missing-worktree"),
            pid=None,
            started_at=None,
        )
        run_state = RunState(active_worktrees={"280": active})
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            zombie_gc=True,
            task_timeout_seconds=0,
            forge=fake_forge,
        )

        reclaims = _decide_zombie_or_timeout_reclaims(
            run_state,
            {280: _task(status_labels=("status:in-progress",))},
            config,
            None,
            now=2_000.0,
        )

        assert len(reclaims) == 1
        reclaim = reclaims[0]
        assert reclaim.reason == "process disappeared"
        assert reclaim.is_timeout is False
        assert reclaim.process_alive is False

    def test_held_worktree_path_is_excluded(self, tmp_path, fake_forge):
        active = _active(worktree_path=str(tmp_path), pid=4_200_111, started_at=None)
        run_state = RunState(active_worktrees={"280": active})
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            zombie_gc=True,
            task_timeout_seconds=0,
            forge=fake_forge,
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
                {},
                config,
                {active.core.worktree_path},
                now=2_000.0,
            )

        assert reclaims == []

    def test_zombie_and_timeout_disabled_returns_empty_immediately(
        self, tmp_path, fake_forge
    ):
        active = _active()
        run_state = RunState(active_worktrees={"280": active})
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            zombie_gc=False,
            task_timeout_seconds=0,
            forge=fake_forge,
        )

        with patch(
            "orchestune.dispatch.execution_repair.is_process_alive", autospec=True
        ) as mock_is_alive:
            reclaims = _decide_zombie_or_timeout_reclaims(
                run_state, {}, config, None, now=2_000.0
            )

        assert reclaims == []
        mock_is_alive.assert_not_called()

    def test_subtask_id_resolved_from_tasks_by_issue(self, tmp_path, fake_forge):
        active = _active(started_at=1_000.0, pid=4_200_111)
        task = _task(status_labels=("status:in-progress",))
        run_state = RunState(active_worktrees={"280": active})
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            task_timeout_seconds=60,
            forge=fake_forge,
        )

        with patch(
            "orchestune.dispatch.execution_repair.is_process_alive",
            autospec=True,
            return_value=True,
        ):
            reclaims_with_task = _decide_zombie_or_timeout_reclaims(
                run_state, {active.core.issue_number: task}, config, None, now=2_000.0
            )
            reclaims_without_task = _decide_zombie_or_timeout_reclaims(
                run_state, {}, config, None, now=2_000.0
            )

        assert reclaims_with_task[0].subtask_id == task.subtask_id
        assert reclaims_without_task[0].subtask_id == ""

    def test_key_field_matches_active_worktrees_dict_key(self, tmp_path, fake_forge):
        active = _active(started_at=1_000.0, pid=4_200_111)
        run_state = RunState(active_worktrees={"custom-key": active})
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            task_timeout_seconds=60,
            forge=fake_forge,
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

        assert reclaims[0].key == "custom-key"


class TestInteractiveOwnershipGcExclusion:
    """#940: owner_kind=interactive をPID死亡・early-death・timeout強制回収から除外する。"""

    def test_interactive_active_is_excluded_from_gc_reclaims(
        self, tmp_path, fake_forge
    ):
        """owner_kind=interactive の active はプロセス死亡やタイムアウトでも回収候補から除外され、
        run_gc_reclaims で回収・削除されず除外診断イベントが記録される。"""
        active_interactive = _active(
            started_at=1_000.0,
            worktree_path=str(tmp_path / "interactive-worktree"),
            pid=4_200_111,
            owner_kind="interactive",
            claim_id="claim-interactive-1",
        )
        run_state = RunState(active_worktrees={"280": active_interactive})
        task = _task(status_labels=("status:in-progress",))
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            zombie_gc=True,
            task_timeout_seconds=60,
            forge=fake_forge,
        )

        with (
            patch("orchestune.dispatch.phase.gc.time.time", return_value=2_000.0),
            patch(
                "orchestune.dispatch.execution_repair.is_process_alive",
                autospec=True,
                return_value=False,
            ),
        ):
            # decide層: 回収候補から除外され、空リストになる
            reclaims = _decide_zombie_or_timeout_reclaims(
                run_state,
                {active_interactive.core.issue_number: task},
                config,
                None,
                now=2_000.0,
            )
            assert reclaims == []

            # collect/apply層: 回収実行されず、active_worktreesに残り、除外診断イベントが記録される
            events = _collect_zombies_and_timeouts(
                run_state, {active_interactive.core.issue_number: task}, config
            )

        assert "280" in run_state.active_worktrees
        assert run_state.active_worktrees["280"].claim.owner_kind == "interactive"
        fake_forge.remove_label.assert_not_called()
        fake_forge.add_label.assert_not_called()
        exclusion_events = [
            e
            for e in events
            if e.to_dict()["action"] == "gc_reclaim_excluded_interactive"
        ]
        assert len(exclusion_events) == 1
        assert exclusion_events[0].to_dict()["issue_number"] == 280

    def test_dispatch_active_is_reclaimed_as_usual(self, tmp_path, fake_forge):
        """owner_kind=dispatch の active は従来どおりプロセス死亡で回収される（対で検証）。"""
        active_dispatch = _active(
            started_at=1_000.0,
            worktree_path=str(tmp_path / "dispatch-worktree"),
            pid=4_200_111,
            owner_kind="dispatch",
        )
        run_state = RunState(active_worktrees={"280": active_dispatch})
        task = _task(status_labels=("status:in-progress",))
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            zombie_gc=True,
            task_timeout_seconds=60,
            forge=fake_forge,
        )

        with (
            patch("orchestune.dispatch.phase.gc.time.time", return_value=2_000.0),
            patch(
                "orchestune.dispatch.execution_repair.is_process_alive",
                autospec=True,
                return_value=False,
            ),
        ):
            reclaims = _decide_zombie_or_timeout_reclaims(
                run_state,
                {active_dispatch.core.issue_number: task},
                config,
                None,
                now=2_000.0,
            )
            assert len(reclaims) == 1
            assert reclaims[0].active.claim.owner_kind == "dispatch"

            events = _collect_zombies_and_timeouts(
                run_state, {active_dispatch.core.issue_number: task}, config
            )

        assert run_state.active_worktrees == {}
        fake_forge.remove_label.assert_called_once_with(280, "status:in-progress")
        fake_forge.add_label.assert_called_once_with(280, "status:queued")
        assert len(events) == 1
        assert events[0].to_dict()["action"] == "gc_reclaimed"

    def test_list_unattended_interactive_claims_helper(self):
        """list_unattended_interactive_claims は active 内の owner_kind=interactive をレポート向けに列挙する。"""
        from orchestune.dispatch.gc.zombies import list_unattended_interactive_claims

        active_interactive = _active(
            issue_number=280,
            owner_kind="interactive",
            claim_id="claim-123",
            reservation_kind="repository",
        )
        active_dispatch = _active(
            issue_number=281,
            owner_kind="dispatch",
        )
        run_state = RunState(
            active_worktrees={"280": active_interactive, "281": active_dispatch}
        )
        task = _task(subtask_id="interactive-task")

        unattended = list_unattended_interactive_claims(
            run_state, tasks_by_issue={280: task}
        )
        assert len(unattended) == 1
        item = unattended[0]
        assert item["issue_number"] == 280
        assert item["subtask_id"] == "interactive-task"
        assert item["claim_id"] == "claim-123"
        assert item["reservation_kind"] == "repository"
        assert "interactive" in item["reason"]

    def test_interactive_active_is_excluded_from_completion_and_retries(
        self, tmp_path, fake_forge
    ):
        """owner_kind=interactive は _is_worktree_complete で未完了扱いとなり、
        early-death および review-timeout 再投入からも除外される。"""
        from orchestune.dispatch.gc.completion import (
            _apply_early_death_retry,
            _apply_review_timeout_retry,
            _is_worktree_complete,
        )

        active = _active(
            started_at=100.0,
            pid=4_200_111,
            owner_kind="interactive",
            claim_id="claim-test-1",
        )
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            early_death_window_seconds=120,
            max_early_death_retries=2,
            max_review_timeout_retries=2,
            forge=fake_forge,
        )
        run_state = RunState(active_worktrees={"280": active})

        with patch(
            "orchestune.dispatch.gc.completion.is_process_alive",
            autospec=True,
            return_value=False,
        ):
            # プロセス死亡でも _is_worktree_complete は False（作業中・生存扱い）
            assert _is_worktree_complete(active, config) is False

        # early-death 再投入からも除外される
        early_death = _apply_early_death_retry(
            active, _task(), config, run_state, now=110.0
        )
        assert early_death is None

        # review-timeout 再投入からも除外される
        review_timeout = _apply_review_timeout_retry(
            active, _task(), config, run_state, now=110.0
        )
        assert review_timeout is None

    def test_interactive_claim_process_exit_survives_across_cycles(
        self, tmp_path, fake_forge
    ):
        """短命なclaimプロセスが終了した直後の active（PID死亡）が、
        GCサイクルを複数回実行しても生存扱いとなり消えずに残る。"""
        from orchestune.dispatch.phase.gc import run_gc_phase

        worktree_path = tmp_path / "interactive-wt"
        worktree_path.mkdir(parents=True)
        active = _active(
            issue_number=280,
            started_at=1_000.0,
            worktree_path=str(worktree_path),
            pid=4_299_999,  # 終了した短命claimプロセスのPID
            owner_kind="interactive",
            claim_id="claim-h2-test",
        )
        run_state = RunState(active_worktrees={"280": active})
        task = _task(
            issue_number=280,
            status_labels=("status:in-progress",),
        )
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=str(tmp_path / "worktrees"),
            apply=True,
            zombie_gc=True,
            task_timeout_seconds=60,
            forge=fake_forge,
        )

        with patch(
            "orchestune.dispatch.execution_repair.is_process_alive",
            autospec=True,
            return_value=False,
        ):
            # 1サイクル目
            res1 = run_gc_phase(run_state, {280: task}, config, [], now=1_050.0)
            assert "280" in run_state.active_worktrees
            assert worktree_path.exists()
            assert any(
                e.action == "gc_reclaim_excluded_interactive"
                for e in res1.completion_events
            )

            # 2サイクル目（さらに時間が経過しても消えず、worktreeも残る）
            res2 = run_gc_phase(run_state, {280: task}, config, [], now=1_200.0)
            assert "280" in run_state.active_worktrees
            assert worktree_path.exists()
            assert any(
                e.action == "gc_reclaim_excluded_interactive"
                for e in res2.completion_events
            )

    def test_resolve_completion_guards_interactive_claims_before_routing(
        self, tmp_path, fake_forge
    ):
        """owner_kind=interactive は started_at=None や external_id の有無に関わらず、
        completion のあらゆるルーティング（クラウド判定・PR復元判定・ローカル判定）から除外され pending となる。
        """
        from orchestune.dispatch.external_execution import is_external_execution
        from orchestune.dispatch.gc.rule_chain import _resolve_completion
        from orchestune.dispatch.rules import _RuleExecutionContext
        from orchestune.models import PrRecord

        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=str(tmp_path / "worktrees"),
            forge=fake_forge,
        )
        from unittest.mock import MagicMock

        run_state = RunState(active_worktrees={})
        ctx = _RuleExecutionContext(
            run_state=run_state,
            queries=MagicMock(),
            config=config,
            prs=(),
        )

        # ケース1: external_id が付与されている（例: recovered PR）場合でも cloud completion に進まず pending
        active_with_external = _active(
            issue_number=301,
            started_at=None,
            external_id="recovered-pr:999",
            owner_kind="interactive",
            claim_id="claim-guard-1",
        )
        res1 = _resolve_completion(ctx, "301", active_with_external, None)
        assert res1.state == "pending"

        # ケース2: started_at=None, external_id=None で CLOSED PR が存在する場合でも
        # _resolve_recovered_completion に進んで abandoned 終了せず pending
        closed_pr = PrRecord(
            number=888,
            title="Old PR [skip ci]",
            body="fixes #302",
            state="CLOSED",
            head_ref="claude/issue-302-task",
            base_ref="main",
            changed_files=(),
        )
        fake_forge._prs = [closed_pr]
        active_recovered_pr = _active(
            issue_number=302,
            started_at=None,
            external_id=None,
            owner_kind="interactive",
            claim_id="claim-guard-2",
        )
        res2 = _resolve_completion(ctx, "302", active_recovered_pr, None)
        assert res2.state == "pending"

        # ケース3: observed_pr_number=999 + execution_origin="external_unmanaged" は
        # 非外部実行として扱われ、interactive でも cloud completion に進まない
        from dataclasses import replace

        from orchestune.ledger.active_records import ActiveWorktree

        base_observed_pr = _active(
            issue_number=303,
            started_at=None,
            external_id=None,
            owner_kind="interactive",
            claim_id="claim-guard-3",
        )
        active_observed_pr = ActiveWorktree.from_records(
            core=base_observed_pr.core,
            launch=replace(
                base_observed_pr.launch,
                execution_origin="external_unmanaged",
                observed_pr_number=999,
            ),
            claim=base_observed_pr.claim,
            completion=base_observed_pr.completion,
        )
        res3 = _resolve_completion(ctx, "303", active_observed_pr, None)
        assert res3.state == "pending"
        assert is_external_execution(active_observed_pr) is False


class TestLegacyCompletionGcExclusion:
    """旧completion handoffやcompleting状態のactive worktreeがゾンビGCで回収されないことを検証。"""

    def test_legacy_handoff_ready_without_completion_id_is_excluded_from_zombie_gc(
        self, tmp_path, fake_forge
    ):
        """T09: 予約なし legacy handoff (completion_handoff_ready=True, completion_id=None) は回収されない。"""
        active = _active(
            pid=None,
            started_at=1_000.0,
            completion_handoff_ready=True,
            completion_stage="handed_off_to_gc",
            completion_id=None,
        )
        run_state = RunState(active_worktrees={"280": active})
        task = _task(status_labels=("status:in-progress",))
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            zombie_gc=True,
            task_timeout_seconds=60,
            forge=fake_forge,
        )

        with patch("orchestune.dispatch.phase.gc.time.time", return_value=2_000.0):
            reclaims = _decide_zombie_or_timeout_reclaims(
                run_state, {active.core.issue_number: task}, config, None, now=2_000.0
            )

        assert reclaims == []

    def test_completing_state_with_completion_id_is_excluded_from_zombie_gc(
        self, tmp_path, fake_forge
    ):
        """T09: completing状態 (completion_id is not None) は回収されない。"""
        active = _active(
            pid=None,
            started_at=1_000.0,
            completion_id="cmpl-test-123",
            completion_stage="completing",
        )
        run_state = RunState(active_worktrees={"280": active})
        task = _task(status_labels=("status:in-progress",))
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            apply=True,
            zombie_gc=True,
            task_timeout_seconds=60,
            forge=fake_forge,
        )

        with patch("orchestune.dispatch.phase.gc.time.time", return_value=2_000.0):
            reclaims = _decide_zombie_or_timeout_reclaims(
                run_state, {active.core.issue_number: task}, config, None, now=2_000.0
            )

        assert reclaims == []


class TestRetryLimitMeaningPerKind:
    """#1189: early-death counts retries; review-timeout counts attempts (N-1 requeues)."""

    @staticmethod
    def _config(tmp_path, fake_forge, **overrides):
        return DispatcherConfig(
            parent_issue_number=100,
            apply=False,
            early_death_window_seconds=120,
            run_state_path=tmp_path / "state.json",
            events_log_path=tmp_path / "events.jsonl",
            forge=fake_forge,
            **overrides,
        )

    @pytest.mark.parametrize(
        ("configured", "count", "requeued"),
        [(0, 0, False), (1, 0, True), (1, 1, False), (2, 1, True), (2, 2, False)],
    )
    def test_early_death_allows_exactly_the_configured_requeues(
        self, tmp_path, fake_forge, configured, count, requeued
    ):
        from orchestune.dispatch.gc.completion import _apply_early_death_retry
        from orchestune.ledger.run_state import TaskReclaimRecord

        record = TaskReclaimRecord(early_death_retry_count=count)
        run_state = RunState(task_reclaim_counts={280: record})
        config = self._config(
            tmp_path,
            fake_forge,
            max_early_death_retries=configured,
            early_death_backoff_seconds=60,
        )
        event = _apply_early_death_retry(
            _active(started_at=100.0), _task(), config, run_state, now=110.0
        )
        assert (event is not None) is requeued
        assert record.early_death_retry_count == count + (1 if requeued else 0)
        if requeued:
            assert event.retry_at == 110.0 + 60 * 2**count

    @pytest.mark.parametrize(
        ("configured", "count", "requeued"),
        [(0, 0, False), (1, 0, False), (2, 0, True), (2, 1, False), (3, 1, True)],
    )
    def test_review_timeout_allows_one_fewer_requeue_than_configured(
        self, tmp_path, fake_forge, configured, count, requeued
    ):
        from orchestune.dispatch.gc.completion import _apply_review_timeout_retry
        from orchestune.ledger.run_state import TaskReclaimRecord

        record = TaskReclaimRecord(review_timeout_retry_count=count)
        run_state = RunState(task_reclaim_counts={280: record})
        config = self._config(
            tmp_path,
            fake_forge,
            max_review_timeout_retries=configured,
            review_timeout_backoff_seconds=60,
        )
        event = _apply_review_timeout_retry(
            _active(), _task(), config, run_state, now=110.0
        )
        assert (event is not None) is requeued
        assert record.review_timeout_retry_count == count + (1 if requeued else 0)
