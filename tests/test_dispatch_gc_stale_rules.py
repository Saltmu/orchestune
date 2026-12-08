"""dispatch_gcのstale active entry破棄処理とSupervisor境界のテスト。

test_dispatch_gc.py (1418行) からstale entryルール関連(#479)を分割。
gitプリミティブは test_dispatch_gc_git_primitives.py、完了ルールは
test_dispatch_gc_completed_rule.py、エンドツーエンド統合テストは
test_dispatch_gc_integration.py を参照。
"""

import os
from dataclasses import dataclass, field
from unittest.mock import patch

import pytest

from orchestune.consistency.models import RepairStatus
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.events import TaskWorktreeCompletion
from orchestune.dispatch.gc import rule_chain
from orchestune.dispatch.gc.rule_chain import (
    _apply_stale_active_entry_discard,
    _rule_not_needed,
)
from orchestune.dispatch.phase.gc import run_gc_phase
from orchestune.ledger.run_state import RunState
from orchestune.outcome_record import OutcomeRecord
from tests.dispatch_gc_test_support import _active, _ctx, _task
from tests.dispatch_io_ports_support import FakeGcRuntimePorts

pytestmark = pytest.mark.integration


@dataclass
class _FakePortsWithKill(FakeGcRuntimePorts):
    killed_pids: list[tuple[int, int]] = field(default_factory=list)

    def kill_process(self, pid: int, sig: int) -> None:
        self.killed_pids.append((pid, sig))


class TestApplyStaleActiveEntryDiscard:
    """#382: 帳簿(run_state)破棄の前に、実際に稼働中かもしれない物理
    worktree・プロセスの後始末を行うことを検証する。"""

    def test_kills_live_process_and_removes_worktree(self, tmp_path, fake_forge):
        active = _active(worktree_path=str(tmp_path), pid=4_212_345)
        run_state = RunState(active_worktrees={"280": active})
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            apply=True,
            forge=fake_forge,
        )

        ports = _FakePortsWithKill(alive_pids={4_212_345})
        discarded = _apply_stale_active_entry_discard(
            run_state, "280", active, "test reason", config, ports=ports
        )

        assert discarded is True
        assert ports.backup_calls == [
            (str(tmp_path), "WIP: backup by Orchestune GC (stale active entry)")
        ]
        assert ports.killed_pids == [(4_212_345, 9)]
        assert [r["worktree_path"] for r in ports.removed_worktrees] == [str(tmp_path)]
        assert run_state.active_worktrees == {}

    def test_dead_process_skips_kill_but_still_removes_worktree(
        self, tmp_path, fake_forge
    ):
        active = _active(worktree_path=str(tmp_path), pid=4_212_345)
        run_state = RunState(active_worktrees={"280": active})
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            apply=True,
            forge=fake_forge,
        )

        ports = _FakePortsWithKill()
        discarded = _apply_stale_active_entry_discard(
            run_state, "280", active, "test reason", config, ports=ports
        )

        assert discarded is True
        assert ports.killed_pids == []
        assert [r["worktree_path"] for r in ports.removed_worktrees] == [str(tmp_path)]
        assert run_state.active_worktrees == {}

    def test_missing_worktree_skips_backup_and_removal(self, tmp_path, fake_forge):
        active = _active(worktree_path="worktrees/does-not-exist", pid=4_212_345)
        run_state = RunState(active_worktrees={"280": active})
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            apply=True,
            forge=fake_forge,
        )

        ports = _FakePortsWithKill(alive_pids={4_212_345})
        discarded = _apply_stale_active_entry_discard(
            run_state, "280", active, "test reason", config, ports=ports
        )

        assert discarded is True
        assert ports.backup_calls == []
        assert ports.removed_worktrees == []
        # プロセスが生存中なら、worktreeの有無に関わらず停止は行う。
        assert ports.killed_pids == [(4_212_345, 9)]
        assert run_state.active_worktrees == {}

    def test_backup_failure_skips_discard_and_preserves_entry(
        self, tmp_path, fake_forge
    ):
        active = _active(worktree_path=str(tmp_path), pid=4_212_345)
        run_state = RunState(active_worktrees={"280": active})
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            apply=True,
            forge=fake_forge,
        )

        ports = _FakePortsWithKill(
            alive_pids={4_212_345},
            backup_errors={str(tmp_path): "fatal: unable to write new index file"},
        )
        discarded = _apply_stale_active_entry_discard(
            run_state, "280", active, "test reason", config, ports=ports
        )

        assert discarded is False
        assert ports.killed_pids == []
        assert ports.removed_worktrees == []
        fake_forge.add_comment.assert_called_once()
        assert "test reason" in fake_forge.add_comment.call_args.args[1]
        # バックアップ失敗時は帳簿を温存し、次サイクルでの再試行に委ねる。
        assert run_state.active_worktrees == {"280": active}

    def test_dry_run_does_not_touch_anything(self, tmp_path, fake_forge):
        active = _active(worktree_path=str(tmp_path), pid=4_212_345)
        run_state = RunState(active_worktrees={"280": active})
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            apply=False,
            forge=fake_forge,
        )

        ports = _FakePortsWithKill(alive_pids={4_212_345})
        discarded = _apply_stale_active_entry_discard(
            run_state, "280", active, "test reason", config, ports=ports
        )

        assert discarded is True
        assert ports.backup_calls == []
        assert ports.killed_pids == []
        assert ports.removed_worktrees == []
        assert run_state.active_worktrees == {"280": active}


class TestSupervisorOwnedStaleEntry:
    def test_stale_entry_is_applied_by_the_typed_gc_repair(self, tmp_path, fake_forge):
        worktree = tmp_path / "active-worktree"
        worktree.mkdir()
        active = _active(worktree_path=str(worktree), pid=4_212_345)
        task = _task(status_labels=("status:blocked",))
        run_state = RunState(active_worktrees={"280": active})
        fake_forge.branch_exists.return_value = True
        fake_forge.get_issue_state.return_value = "OPEN"
        fake_forge.get_issue_labels.return_value = ("status:blocked",)
        config = DispatcherConfig(
            parent_issue_number=100,
            apply=True,
            run_state_path=tmp_path / "state.json",
            events_log_path=tmp_path / "events.jsonl",
            worktree_root=tmp_path / "worktrees",
            forge=fake_forge,
        )

        with (
            patch(
                "orchestune.dispatch.execution_repair.is_process_alive",
                autospec=True,
                return_value=True,
            ),
            patch.object(
                rule_chain, "backup_wip_commit", autospec=True, return_value=None
            ),
            patch.object(
                rule_chain, "is_process_alive", autospec=True, return_value=True
            ),
            patch.object(os, "kill") as kill,
            patch.object(rule_chain, "remove_worktree", autospec=True) as remove,
        ):
            outcome = run_gc_phase(
                run_state, {280: task}, config, [], open_prs=[], now=1_000.0
            )

        results = outcome.consistency.repair_passes[0].results
        assert [(result.command.code, result.status) for result in results] == [
            ("execution.reclaim", RepairStatus.APPLIED)
        ]
        assert [event.to_dict()["action"] for event in outcome.completion_events] == [
            "stale_active_entry_discarded"
        ]
        assert run_state.active_worktrees == {}
        kill.assert_called_once_with(4_212_345, 9)
        remove.assert_called_once()
        assert remove.call_args.args == (str(worktree),)

    def test_live_in_progress_label_cancels_stale_cleanup(self, tmp_path, fake_forge):
        active = _active(worktree_path=str(tmp_path / "active"), pid=4_212_345)
        cached_task = _task(status_labels=("status:blocked",))
        run_state = RunState(active_worktrees={"280": active})
        fake_forge.branch_exists.return_value = True
        fake_forge.get_issue_state.return_value = "OPEN"
        fake_forge.get_issue_labels.return_value = ("status:in-progress",)
        fake_forge.get_issue_state_and_labels.return_value = (
            "OPEN",
            ("status:in-progress",),
        )
        config = DispatcherConfig(
            parent_issue_number=100,
            apply=True,
            run_state_path=tmp_path / "state.json",
            events_log_path=tmp_path / "events.jsonl",
            worktree_root=tmp_path / "worktrees",
            forge=fake_forge,
        )

        with (
            patch(
                "orchestune.dispatch.execution_repair.is_process_alive",
                autospec=True,
                return_value=True,
            ),
            patch.object(os, "kill") as kill,
            patch.object(rule_chain, "remove_worktree", autospec=True) as remove,
        ):
            outcome = run_gc_phase(
                run_state,
                {280: cached_task},
                config,
                [],
                open_prs=[],
                now=1_000.0,
            )

        (result,) = outcome.consistency.repair_passes[0].results
        assert result.status is RepairStatus.SKIPPED
        assert result.diagnostics == (
            "stale cleanup precondition no longer holds: status:in-progress is live",
        )
        assert run_state.active_worktrees == {"280": active}
        assert outcome.completion_events == ()
        fake_forge.get_issue_state_and_labels.assert_called_with(280)
        kill.assert_not_called()
        remove.assert_not_called()

    def test_forge_error_defers_stale_cleanup(self, tmp_path, fake_forge):
        active = _active(worktree_path=str(tmp_path / "active"), pid=4_212_345)
        cached_task = _task(status_labels=("status:blocked",))
        run_state = RunState(active_worktrees={"280": active})
        fake_forge.branch_exists.return_value = True
        fake_forge.get_issue_state.side_effect = RuntimeError("Forge unavailable")
        fake_forge.get_issue_state_and_labels.side_effect = RuntimeError(
            "Forge unavailable"
        )
        config = DispatcherConfig(
            parent_issue_number=100,
            apply=True,
            run_state_path=tmp_path / "state.json",
            events_log_path=tmp_path / "events.jsonl",
            worktree_root=tmp_path / "worktrees",
            forge=fake_forge,
        )

        with (
            patch(
                "orchestune.dispatch.execution_repair.is_process_alive",
                autospec=True,
                return_value=True,
            ),
            patch.object(os, "kill") as kill,
            patch.object(rule_chain, "remove_worktree", autospec=True) as remove,
        ):
            outcome = run_gc_phase(
                run_state,
                {280: cached_task},
                config,
                [],
                open_prs=[],
                now=1_000.0,
            )

        (result,) = outcome.consistency.repair_passes[0].results
        assert result.status is RepairStatus.FAILED
        assert result.diagnostics == ("RuntimeError: Forge unavailable",)
        assert run_state.active_worktrees == {"280": active}
        assert outcome.completion_events == ()
        fake_forge.get_issue_labels.assert_not_called()
        kill.assert_not_called()
        remove.assert_not_called()


class TestRuleNotNeededOutcomeStaleness:
    def test_ignores_stale_not_needed_outcome_comment(self):
        active = _active(started_at=1787270400.0)  # 2026-08-21T00:00:00Z
        task = _task(status_labels=("status:in-progress",))
        ctx = _ctx()
        ctx.config.resolved_forge.list_comments = lambda issue_num: [  # type: ignore[method-assign]
            {
                "body": OutcomeRecord(result="not-needed", issue=280).render(),
                "created_at": "2026-08-20T00:00:00Z",  # Before started_at
            }
        ]

        outcome = _rule_not_needed(ctx, "280", active, task)

        # Stale not-needed comment is ignored, so _rule_not_needed returns None
        assert outcome is None

    def test_accepts_fresh_not_needed_outcome_comment(self):
        active = _active(started_at=1787270400.0)  # 2026-08-21T00:00:00Z
        task = _task(status_labels=("status:in-progress",))
        ctx = _ctx()
        ctx.config.resolved_forge.list_comments = lambda issue_num: [  # type: ignore[method-assign]
            {
                "body": OutcomeRecord(result="not-needed", issue=280).render(),
                "created_at": "2026-08-22T00:00:00Z",  # After started_at
            }
        ]

        outcome = _rule_not_needed(
            ctx,
            "280",
            active,
            task,
            finalize_not_needed_fn=lambda *_args, **_kwargs: TaskWorktreeCompletion(
                issue_number=280,
                subtask_id=task.subtask_id,
                worktree_path=active.core.worktree_path,
                action="not_needed",
            ),
        )

        assert outcome is not None
        assert outcome.completion_event.to_dict()["action"] == "not_needed"


class TestExternalDoneLedgerRelease:
    def test_external_unmanaged_done_releases_without_external_hold(
        self, tmp_path, fake_forge
    ):
        from dataclasses import replace

        from orchestune.dispatch.launch.state import with_launch

        active = _active(
            worktree_path=str(tmp_path / "missing"),
            pid=None,
            external_id=None,
        )
        active = with_launch(
            active,
            replace(
                active.launch,
                execution_origin="external_unmanaged",
                observed_pr_number=2204,
            ),
        )
        run_state = RunState(active_worktrees={"280": active})
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            apply=True,
            forge=fake_forge,
        )

        discarded = _apply_stale_active_entry_discard(
            run_state,
            "280",
            active,
            "label is status:done",
            config,
            status_labels=("status:done",),
        )

        assert discarded is True
        assert run_state.active_worktrees == {}
        fake_forge.add_label.assert_not_called()

    def test_external_unmanaged_done_retains_dirty_worktree_and_records_release_receipt(
        self, tmp_path, fake_forge, monkeypatch
    ):
        worktree = tmp_path / "dirty-worktree"
        worktree.mkdir()
        from dataclasses import replace

        from orchestune.dispatch.launch.state import with_launch

        active = _active(
            worktree_path=str(worktree),
            pid=None,
            claim_id="claim-dirty-2219",
            external_id=None,
        )
        active = with_launch(
            active,
            replace(
                active.launch,
                execution_origin="external_unmanaged",
                observed_pr_number=2204,
            ),
        )
        from orchestune.infra.process_utils import run_state_lock
        from orchestune.ledger.run_state import save_run_state

        run_state = RunState(active_worktrees={"280": active})
        run_state_path = tmp_path / "run_state.json"
        with run_state_lock(run_state_path.with_suffix(".lock")):
            save_run_state(run_state, run_state_path)
        config = DispatcherConfig(
            parent_issue_number=100,
            run_state_path=run_state_path,
            events_log_path=tmp_path / "events.jsonl",
            apply=True,
            forge=fake_forge,
        )

        ports = FakeGcRuntimePorts(uncommitted_changes={str(worktree): True})
        discarded = _apply_stale_active_entry_discard(
            run_state,
            "280",
            active,
            "label is status:done",
            config,
            status_labels=("status:done",),
            ports=ports,
        )

        assert discarded is True
        assert ports.backup_calls == []
        assert ports.removed_worktrees == []
        assert worktree.exists()
        assert run_state.active_worktrees == {}
        assert len(run_state.recovery_receipts) == 1
        receipt = next(iter(run_state.recovery_receipts.values()))
        assert receipt.operation == "release"
        assert receipt.reason == "external-done:retain-dirty"
        assert receipt.worktree_action == "retain"

    def test_dispatch_external_done_unknown_stop_holds_without_human_review_label(
        self, tmp_path, fake_forge
    ):
        from dataclasses import replace
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        from orchestune.dispatch.external_execution import (
            ACTION_EXTERNAL_EXECUTION_HELD,
        )
        from orchestune.dispatch.launch.state import with_launch

        active = _active(
            worktree_path=str(tmp_path / "ext"),
            pid=None,
            external_id="cloud-1",
        )
        active = with_launch(
            active,
            replace(active.launch, execution_origin="dispatch_external"),
        )
        run_state = RunState(active_worktrees={"280": active})
        target = MagicMock()
        target.target_name = "codex-cloud"
        target.launch_capabilities = SimpleNamespace(durable_attempt=False)
        target.execution_status.return_value = "unknown"
        config = DispatcherConfig(
            parent_issue_number=100,
            run_state_path=tmp_path / "run_state.json",
            events_log_path=tmp_path / "events.jsonl",
            apply=True,
            forge=fake_forge,
            dispatch_target=target,
        )
        events = []

        if True:
            discarded = _apply_stale_active_entry_discard(
                run_state,
                "280",
                active,
                "label is status:done",
                config,
                status_labels=("status:done",),
                events=events,
            )

        assert discarded is False
        assert "280" in run_state.active_worktrees
        assert [e.to_dict()["action"] for e in events] == [
            ACTION_EXTERNAL_EXECUTION_HELD
        ]
        fake_forge.add_label.assert_not_called()
        fake_forge.add_comment.assert_called_once()

    def test_interactive_stale_entry_not_removed_by_execute_stale_reclaim(
        self, tmp_path, fake_forge, monkeypatch
    ):
        worktree = tmp_path / "interactive-wt"
        worktree.mkdir()
        active = _active(
            worktree_path=str(worktree),
            pid=None,
            owner_kind="interactive",
        )
        task = _task(status_labels=("status:blocked",))
        run_state = RunState(active_worktrees={"280": active})
        fake_forge.branch_exists.return_value = True
        fake_forge.get_issue_state.return_value = "OPEN"
        fake_forge.get_issue_labels.return_value = ("status:blocked",)
        config = DispatcherConfig(
            parent_issue_number=100,
            apply=True,
            run_state_path=tmp_path / "state.json",
            events_log_path=tmp_path / "events.jsonl",
            worktree_root=tmp_path / "worktrees",
            forge=fake_forge,
        )

        from orchestune.consistency.invariants.execution import RUN_STATE_STALE
        from orchestune.consistency.models import (
            ConsistencyScope,
            RepairCommand,
            RepairStatus,
        )
        from orchestune.consistency.repairs.execution import COMMAND_RECLAIM
        from orchestune.dispatch.phase.gc import build_gc_reclaim_handler

        with patch.object(rule_chain, "remove_worktree", autospec=True) as mock_remove:
            outcome = run_gc_phase(
                run_state, {280: task}, config, [], open_prs=[], now=1_000.0
            )
            direct_events = []
            handler_with_sink = build_gc_reclaim_handler(
                run_state,
                {280: task},
                config,
                direct_events,
                open_prs=[],
                now=1_000.0,
            )
            res = handler_with_sink(
                RepairCommand(
                    code=COMMAND_RECLAIM,
                    scope=ConsistencyScope.TASK,
                    idempotency_key="reclaim:280",
                    subject_id="280",
                    parameters=(("finding_codes", RUN_STATE_STALE),),
                )
            )
            assert res.status is RepairStatus.SKIPPED
            assert [e.to_dict()["action"] for e in direct_events] == [
                "gc_reclaim_excluded_interactive"
            ]

            mock_remove.assert_not_called()
        assert worktree.exists()
        assert "280" in run_state.active_worktrees
        assert outcome.completion_events is not None
