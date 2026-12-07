"""dispatch_rebaseの通知処理（notify_recompute/notify_force_serial）の
ユニットテスト。

リベース判定ルール（decide層）は`test_dispatch_rebase_rules.py`、実際の
git rebase実行（apply層）は`test_dispatch_rebase_git.py`、依存関係スタッキング
のエンドツーエンド統合テストは`test_dispatch_rebase_stacking.py`へそれぞれ
分割している（#347、#943）。
"""

from dataclasses import fields
from inspect import signature
from unittest.mock import ANY, MagicMock, patch

import pytest

from orchestune.dag.models import FootprintConflict
from orchestune.dispatch.rebase import notify_force_serial, notify_recompute


class TestRebaseContext:
    def test_context_carries_auto_rebase_dependencies(self):
        from orchestune.dispatch.rebase import RebaseContext

        assert {field.name for field in fields(RebaseContext)} == {
            "active",
            "active_task",
            "key",
            "run_state",
            "dependencies",
            "config",
        }

    def test_rebase_functions_accept_context_instead_of_many_arguments(self):
        from orchestune.dispatch.rebase import _apply_auto_rebase, _try_auto_rebase

        assert len(signature(_try_auto_rebase).parameters) <= 3
        assert len(signature(_apply_auto_rebase).parameters) <= 3


class TestNotifyRecompute:
    def test_dry_run_reports_without_calling_github(self, fake_forge):
        conflict = FootprintConflict(
            subtask_id="task-a",
            other_subtask_id="task-b",
            similarity=0.5,
            blocked_subtask_id="task-b",
        )
        bodies = notify_recompute(
            conflict,
            "作業内容の要約",
            parent_issue_number=181,
            apply=False,
            issue_number_by_subtask_id={"task-a": 1, "task-b": 2},
            forge=fake_forge,
        )
        fake_forge.add_comment.assert_not_called()
        fake_forge.add_label.assert_not_called()
        assert len(bodies) >= 2

    def test_apply_posts_comments_and_labels_blocked_subtask(self, fake_forge):
        conflict = FootprintConflict(
            subtask_id="task-a",
            other_subtask_id="task-b",
            similarity=0.5,
            blocked_subtask_id="task-b",
        )
        notify_recompute(
            conflict,
            "作業内容の要約",
            parent_issue_number=181,
            apply=True,
            issue_number_by_subtask_id={"task-a": 1, "task-b": 2},
            forge=fake_forge,
        )
        assert (
            fake_forge.add_comment.call_count >= 3
        )  # task-a issue, task-b issue, parent issue
        fake_forge.add_label.assert_any_call(2, "status:blocked-recompute")

    def test_apply_removes_queued_and_adds_blocked_labels(self, fake_forge):
        conflict = FootprintConflict(
            subtask_id="task-a",
            other_subtask_id="task-b",
            similarity=0.5,
            blocked_subtask_id="task-b",
        )
        notify_recompute(
            conflict,
            "作業内容の要約",
            parent_issue_number=181,
            apply=True,
            issue_number_by_subtask_id={"task-a": 1, "task-b": 2},
            forge=fake_forge,
        )
        fake_forge.remove_label.assert_any_call(2, "status:queued")
        fake_forge.add_label.assert_any_call(2, "status:blocked")
        fake_forge.add_label.assert_any_call(2, "status:blocked-recompute")

    def test_adds_blocked_labels_before_removing_queued(self, fake_forge):
        # #381: 途中でクラッシュしてもIssueが必ずいずれかのstatus:*ラベルを
        # 持ち続けるよう、addがremoveより先に呼ばれなければならない。
        conflict = FootprintConflict(
            subtask_id="task-a",
            other_subtask_id="task-b",
            similarity=0.5,
            blocked_subtask_id="task-b",
        )
        call_order: list[tuple[str, str]] = []
        with (
            patch.object(
                fake_forge,
                "add_label",
                side_effect=lambda issue, label: call_order.append(("add", label)),
            ),
            patch.object(
                fake_forge,
                "remove_label",
                side_effect=lambda issue, label: call_order.append(("remove", label)),
            ),
        ):
            notify_recompute(
                conflict,
                "作業内容の要約",
                parent_issue_number=181,
                apply=True,
                issue_number_by_subtask_id={"task-a": 1, "task-b": 2},
                forge=fake_forge,
            )
        assert call_order == [
            ("add", "status:blocked"),
            ("remove", "status:queued"),
            ("add", "status:blocked-recompute"),
        ]


class TestNotifyForceSerial:
    """#200: リトライ上限超過時の強制直列化フォールバック通知。"""

    def test_dry_run_does_not_call_github(self, fake_forge):
        body = notify_force_serial(
            "task-a",
            issue_number=1,
            parent_issue_number=181,
            retry_count=2,
            apply=False,
            forge=fake_forge,
        )
        fake_forge.add_comment.assert_not_called()
        assert "task-a" in body

    def test_apply_posts_comment_to_parent_issue(self, fake_forge):
        notify_force_serial(
            "task-a",
            issue_number=1,
            parent_issue_number=181,
            retry_count=2,
            apply=True,
            forge=fake_forge,
        )
        fake_forge.add_comment.assert_called_once_with(181, ANY)


class TestNotifyForceSerialWithFakeForge:
    """#293: `mock.patch`によるグローバルなクラスメソッド差し替えではなく、
    `forge`引数への注入だけでテストが書けることを示す。"""

    def test_uses_injected_fake_forge_instead_of_patching(self):
        fake_forge = MagicMock()

        notify_force_serial(
            "task-a",
            issue_number=1,
            parent_issue_number=181,
            retry_count=2,
            apply=True,
            forge=fake_forge,
        )

        fake_forge.add_comment.assert_called_once()
        assert fake_forge.add_comment.call_args.args[0] == 181


class TestAutoRebaseResolutionAndDeferredLockSplit:
    """Issue #2235: branch resolution dedup and unlocked auto-rebase split."""

    def test_try_auto_rebase_resolves_parent_branch_only_once(
        self, tmp_path, fake_forge
    ):
        from pathlib import Path
        from types import SimpleNamespace

        from orchestune.dispatch import rebase as rebase_mod
        from orchestune.dispatch.config.model import DispatcherConfig
        from orchestune.dispatch.rebase import RebaseContext, _try_auto_rebase
        from orchestune.ledger.run_state import RunState
        from tests.dispatch_test_support import (
            make_test_active_worktree,
            make_test_task,
        )

        active = make_test_active_worktree(
            branch="task/issue-1-t1",
            worktree_path=str(tmp_path / "wt1"),
            declared_footprint=("a.py",),
        )
        task = make_test_task(issue_number=1, footprint=("a.py",))
        run_state = RunState(active_worktrees={"1": active})
        mock_target = MagicMock()
        mock_target.launch.return_value = MagicMock(
            pid=4_200_333, external_id="ext-1", external_url="url-1"
        )
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=mock_target,
            apply=True,
            forge=fake_forge,
        )
        ctx = RebaseContext(
            active=active,
            active_task=task,
            key="1",
            run_state=run_state,
            dependencies=MagicMock(),
            config=config,
        )

        with (
            patch.object(
                rebase_mod, "_decide_rebase_target", return_value="parent/issue-100"
            ),
            patch.object(
                rebase_mod,
                "resolve_local_or_remote_branch",
                return_value="origin/parent/issue-100",
            ) as mock_resolve,
            patch.object(
                rebase_mod,
                "run_git",
                side_effect=[
                    SimpleNamespace(returncode=1, stderr=""),
                    SimpleNamespace(returncode=0, stderr=""),
                ],
            ),
            patch.object(
                rebase_mod, "_prepare_wip_backup_for_rebase", return_value=True
            ),
            patch.object(rebase_mod, "_run_rebase_ci_check", return_value=None),
        ):
            assert _try_auto_rebase(ctx) is True

        assert mock_resolve.call_count == 1
        assert Path(active.core.worktree_path) == tmp_path / "wt1"

    def test_deferred_auto_rebase_marks_rebasing_and_runs_ci_outside_run_state_lock(
        self, tmp_path, fake_forge
    ):
        from pathlib import Path
        from types import SimpleNamespace

        from orchestune.dispatch import rebase as rebase_mod
        from orchestune.dispatch.config.model import DispatcherConfig
        from orchestune.dispatch.rebase import (
            RebaseContext,
            _apply_auto_rebase,
            collect_deferred_auto_rebases,
            execute_auto_rebase_unlocked,
        )
        from orchestune.infra.process_utils import (
            is_run_state_lock_held,
            run_state_lock,
        )
        from orchestune.ledger.run_state import RunState, load_run_state_readonly
        from tests.dispatch_test_support import (
            make_test_active_worktree,
            make_test_task,
        )

        wt_path = tmp_path / "wt1"
        wt_path.mkdir()
        run_state_path = tmp_path / "run_state.json"
        lock_path = run_state_path.with_suffix(".lock")
        active = make_test_active_worktree(
            branch="task/issue-1-t1",
            worktree_path=str(wt_path),
            declared_footprint=("a.py",),
        )
        task = make_test_task(issue_number=1, footprint=("a.py",))
        run_state = RunState(active_worktrees={"1": active})
        mock_target = MagicMock()
        mock_target.launch.return_value = MagicMock(
            pid=4_200_444, external_id="ext-2", external_url="url-2"
        )
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=run_state_path,
            worktree_root=tmp_path / "worktrees",
            dispatch_target=mock_target,
            apply=True,
            forge=fake_forge,
        )
        ctx = RebaseContext(
            active=active,
            active_task=task,
            key="1",
            run_state=run_state,
            dependencies=MagicMock(),
            config=config,
        )

        ci_lock_states: list[bool] = []

        def fake_ci_check(worktree_path: str, cfg: DispatcherConfig) -> None:
            ci_lock_states.append(is_run_state_lock_held(lock_path))

        with (
            patch.object(
                rebase_mod, "_prepare_wip_backup_for_rebase", return_value=True
            ),
            patch.object(
                rebase_mod,
                "run_git",
                return_value=SimpleNamespace(returncode=0, stderr=""),
            ),
            patch.object(
                rebase_mod, "_run_rebase_ci_check", side_effect=fake_ci_check
            ) as mock_ci,
        ):
            with collect_deferred_auto_rebases() as pending:
                with run_state_lock(lock_path):
                    _apply_auto_rebase(
                        ctx,
                        "parent/issue-100",
                        resolved_parent="origin/parent/issue-100",
                    )
            assert mock_ci.call_count == 0
            assert len(pending) == 1
            persisted = load_run_state_readonly(run_state_path)
            assert persisted.active_worktrees["1"].launch.launch_phase == "rebasing"

            outcome = execute_auto_rebase_unlocked(pending[0])

        assert outcome.succeeded is True
        assert outcome.rebased is not None
        assert ci_lock_states == [False]
        assert Path(pending[0].worktree_path) == wt_path

    def test_commit_auto_rebase_outcome_skips_when_completion_reservation_exists(
        self, tmp_path, fake_forge
    ):
        from orchestune.dispatch import rebase as rebase_mod
        from orchestune.dispatch.config.model import DispatcherConfig
        from orchestune.dispatch.rebase import (
            AutoRebaseOutcome,
            PendingAutoRebase,
            commit_auto_rebase_outcome,
        )
        from orchestune.infra.process_utils import run_state_lock
        from orchestune.ledger.run_state import RunState
        from tests.dispatch_test_support import (
            make_test_active_worktree,
            make_test_task,
        )

        run_state_path = tmp_path / "run_state.json"
        lock_path = run_state_path.with_suffix(".lock")
        active = make_test_active_worktree(
            issue_number=1,
            base_branch="origin/main",
            launch_phase="rebasing",
            declared_footprint=("a.py",),
        )
        rebased = make_test_active_worktree(
            issue_number=1,
            base_branch="parent/issue-100",
            pid=4_200_555,
            declared_footprint=("a.py",),
        )
        task = make_test_task(issue_number=1, footprint=("a.py",))
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=run_state_path,
            worktree_root=tmp_path / "worktrees",
            apply=True,
            forge=fake_forge,
        )
        pending = PendingAutoRebase(
            key="1",
            issue_number=1,
            worktree_path=active.core.worktree_path,
            branch=active.core.branch,
            parent_branch="parent/issue-100",
            resolved_parent="origin/parent/issue-100",
            active_snapshot=active,
            active_task=task,
            config=config,
        )
        outcome = AutoRebaseOutcome(succeeded=True, rebased=rebased)
        run_state = RunState(
            active_worktrees={"1": active},
            completion_reservations={
                "repo::1": {"issue_number": 1, "stage": "reserved"}
            },
        )

        with (
            patch.object(rebase_mod.os, "kill") as mock_kill,
            patch.object(rebase_mod, "save_run_state") as mock_save,
            run_state_lock(lock_path),
        ):
            commit_auto_rebase_outcome(run_state, pending, outcome)

        assert run_state.active_worktrees["1"].core.base_branch == "origin/main"
        assert run_state.active_worktrees["1"].launch.launch_phase == "rebasing"
        mock_kill.assert_called_once_with(4_200_555, 9)
        mock_save.assert_not_called()

    def test_rebasing_worktree_is_held_out_of_completion_and_rule_fallthrough(
        self, tmp_path, fake_forge
    ):
        from orchestune.dispatch.config.model import DispatcherConfig
        from orchestune.dispatch.gc.completion import _is_worktree_complete
        from orchestune.dispatch.rebase import _rule_auto_rebase
        from orchestune.ledger.run_state import RunState
        from tests.dispatch_test_support import make_test_active_worktree

        active = make_test_active_worktree(
            issue_number=1,
            pid=999_999,
            started_at=1700000000.0,
            launch_phase="rebasing",
            declared_footprint=("a.py",),
        )
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            apply=True,
            forge=fake_forge,
        )

        assert _is_worktree_complete(active, config) is False
        rule_ctx = MagicMock(run_state=RunState(active_worktrees={"1": active}))
        outcome = _rule_auto_rebase(rule_ctx, "1", active, None)
        assert outcome is not None
        assert outcome.terminal is True

    def test_commit_auto_rebase_outcome_skips_when_execution_identity_changed(
        self, tmp_path, fake_forge
    ):
        from orchestune.dispatch import rebase as rebase_mod
        from orchestune.dispatch.config.model import DispatcherConfig
        from orchestune.dispatch.rebase import (
            AutoRebaseOutcome,
            PendingAutoRebase,
            commit_auto_rebase_outcome,
        )
        from orchestune.infra.process_utils import run_state_lock
        from orchestune.ledger.run_state import RunState
        from tests.dispatch_test_support import (
            make_test_active_worktree,
            make_test_task,
        )

        run_state_path = tmp_path / "run_state.json"
        lock_path = run_state_path.with_suffix(".lock")
        original = make_test_active_worktree(
            issue_number=1,
            branch="task/issue-1-old",
            worktree_path=str(tmp_path / "wt-old"),
            base_branch="origin/main",
            pid=4_200_111,
            launch_phase="rebasing",
            claim_id="claim-old",
            declared_footprint=("a.py",),
        )
        replacement = make_test_active_worktree(
            issue_number=1,
            branch="task/issue-1-new",
            worktree_path=str(tmp_path / "wt-new"),
            base_branch="origin/main",
            pid=4_200_222,
            launch_phase="launched",
            claim_id="claim-new",
            declared_footprint=("a.py",),
        )
        rebased = make_test_active_worktree(
            issue_number=1,
            branch="task/issue-1-old",
            worktree_path=str(tmp_path / "wt-old"),
            base_branch="parent/issue-100",
            pid=4_200_777,
            declared_footprint=("a.py",),
        )
        task = make_test_task(issue_number=1, footprint=("a.py",))
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=run_state_path,
            worktree_root=tmp_path / "worktrees",
            apply=True,
            forge=fake_forge,
        )
        pending = PendingAutoRebase(
            key="1",
            issue_number=1,
            worktree_path=original.core.worktree_path,
            branch=original.core.branch,
            parent_branch="parent/issue-100",
            resolved_parent="origin/parent/issue-100",
            active_snapshot=original,
            active_task=task,
            config=config,
        )
        run_state = RunState(active_worktrees={"1": replacement})

        with (
            patch.object(rebase_mod.os, "kill") as mock_kill,
            patch.object(rebase_mod, "save_run_state") as mock_save,
            run_state_lock(lock_path),
        ):
            # Success outcome must not overwrite replacement and must stop orphan PID.
            commit_auto_rebase_outcome(
                run_state, pending, AutoRebaseOutcome(succeeded=True, rebased=rebased)
            )
            # Failure outcome must not delete replacement or mutate labels.
            commit_auto_rebase_outcome(
                run_state,
                pending,
                AutoRebaseOutcome(succeeded=False, error=RuntimeError("boom")),
            )

        assert run_state.active_worktrees["1"] is replacement
        assert replacement.launch.pid == 4_200_222
        assert replacement.launch.launch_phase == "launched"
        mock_kill.assert_called_once_with(4_200_777, 9)
        mock_save.assert_not_called()
        fake_forge.add_label.assert_not_called()


class TestExecuteCycleDeferredRebaseLockRetry:
    """Issue #2235: lock-reacquisition retry and orphan cleanup for deferred auto-rebase."""

    def _rebase_env(self, tmp_path, fake_forge, issue_ids=(1,), pids=(4_200_666,)):
        from orchestune.dispatch.config.model import DispatcherConfig
        from orchestune.ledger.run_state import RunState
        from tests.dispatch_test_support import (
            make_test_active_worktree,
            make_test_task,
            save_locked_run_state,
        )

        run_state_path = tmp_path / "run_state.json"
        actives, tasks = {}, {}
        for issue_id in issue_ids:
            wt = tmp_path / f"wt{issue_id}"
            wt.mkdir(exist_ok=True)
            actives[str(issue_id)] = make_test_active_worktree(
                issue_number=issue_id,
                branch=f"task/issue-{issue_id}-t{issue_id}",
                worktree_path=str(wt),
                base_branch="origin/main",
                declared_footprint=(f"f{issue_id}.py",),
            )
            tasks[str(issue_id)] = make_test_task(
                issue_number=issue_id, footprint=(f"f{issue_id}.py",)
            )
        mock_target = MagicMock()
        mock_target.launch.side_effect = [
            MagicMock(pid=pid, external_id=f"ext-{i}", external_url=f"url-{i}")
            for i, pid in enumerate(pids, start=1)
        ]
        config = DispatcherConfig(
            parent_issue_number=100,
            run_state_path=run_state_path,
            events_log_path=tmp_path / "events.jsonl",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=mock_target,
            apply=True,
            forge=fake_forge,
        )
        save_locked_run_state(RunState(active_worktrees=actives), run_state_path)
        return run_state_path, config, tasks

    @pytest.mark.uses_real_file_lock
    def test_execute_cycle_retries_state_lock_reacquisition_for_deferred_auto_rebase(
        self, tmp_path, fake_forge
    ):
        from contextlib import contextmanager
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        from orchestune.dispatch import rebase as rebase_mod
        from orchestune.dispatch.cycle import execution as cycle_execution
        from orchestune.dispatch.rebase import RebaseContext, _apply_auto_rebase
        from orchestune.infra.process_utils import run_state_lock
        from orchestune.ledger.run_state import load_run_state_readonly

        run_state_path, config, tasks = self._rebase_env(
            tmp_path, fake_forge, pids=(4_200_777,)
        )
        sentinel = SimpleNamespace(stage="full")
        lock_calls = 0

        @contextmanager
        def flaky_state_lock(path):
            nonlocal lock_calls
            lock_calls += 1
            if lock_calls == 2:
                raise RuntimeError("transient contention")
            with run_state_lock(path):
                yield

        def fake_locked_cycle(deps, cfg, *_args, **_kwargs):
            state = deps.load_state(cfg.run_state_path)
            ctx = RebaseContext(
                state.active_worktrees["1"], tasks["1"], "1", state, MagicMock(), cfg
            )
            _apply_auto_rebase(
                ctx, "parent/issue-100", resolved_parent="origin/parent/issue-100"
            )
            return sentinel

        deps = SimpleNamespace(
            state_lock=flaky_state_lock,
            load_state=load_run_state_readonly,
            now=lambda: 0.0,
            reuse_context=None,
        )
        with (
            patch.object(
                cycle_execution, "execute_locked_cycle", side_effect=fake_locked_cycle
            ),
            patch.object(cycle_execution.time, "sleep", return_value=None),
            patch.object(
                rebase_mod, "_prepare_wip_backup_for_rebase", return_value=True
            ),
            patch.object(
                rebase_mod,
                "run_git",
                return_value=SimpleNamespace(returncode=0, stderr=""),
            ),
            patch.object(rebase_mod, "_run_rebase_ci_check", return_value=None),
        ):
            result = cycle_execution.execute_cycle(deps, config)

        assert result is sentinel
        assert lock_calls == 3
        final_state = load_run_state_readonly(run_state_path)
        assert final_state.active_worktrees["1"].launch.pid == 4_200_777
        assert final_state.active_worktrees["1"].launch.launch_phase == "launched"

    @pytest.mark.uses_real_file_lock
    def test_execute_cycle_stops_orphan_and_continues_remaining_rebases_on_persistent_lock_failure(
        self, tmp_path, fake_forge
    ):
        from contextlib import contextmanager
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        from orchestune.dispatch import rebase as rebase_mod
        from orchestune.dispatch.cycle import execution as cycle_execution
        from orchestune.dispatch.rebase import RebaseContext, _apply_auto_rebase
        from orchestune.infra.process_utils import run_state_lock
        from orchestune.ledger.run_state import load_run_state_readonly

        run_state_path, config, tasks = self._rebase_env(
            tmp_path, fake_forge, issue_ids=(1, 2), pids=(4_200_881, 4_200_882)
        )
        sentinel = SimpleNamespace(stage="full")
        lock_calls = 0

        @contextmanager
        def failing_then_ok_lock(path):
            nonlocal lock_calls
            lock_calls += 1
            if 2 <= lock_calls <= 6:
                raise RuntimeError("persistent contention")
            with run_state_lock(path):
                yield

        def fake_locked_cycle(deps, cfg, *_args, **_kwargs):
            state = deps.load_state(cfg.run_state_path)
            for key in ("1", "2"):
                ctx = RebaseContext(
                    state.active_worktrees[key],
                    tasks[key],
                    key,
                    state,
                    MagicMock(),
                    cfg,
                )
                _apply_auto_rebase(
                    ctx, "parent/issue-100", resolved_parent="origin/parent/issue-100"
                )
            return sentinel

        deps = SimpleNamespace(
            state_lock=failing_then_ok_lock,
            load_state=load_run_state_readonly,
            now=lambda: 0.0,
            reuse_context=None,
        )
        with (
            patch.object(
                cycle_execution, "execute_locked_cycle", side_effect=fake_locked_cycle
            ),
            patch.object(cycle_execution.time, "sleep", return_value=None),
            patch.object(
                rebase_mod, "_prepare_wip_backup_for_rebase", return_value=True
            ),
            patch.object(
                rebase_mod,
                "run_git",
                return_value=SimpleNamespace(returncode=0, stderr=""),
            ),
            patch.object(rebase_mod, "_run_rebase_ci_check", return_value=None),
            patch.object(rebase_mod.os, "kill") as mock_kill,
        ):
            result = cycle_execution.execute_cycle(deps, config)

        assert result is sentinel
        mock_kill.assert_called_once_with(4_200_881, 9)
        final_state = load_run_state_readonly(run_state_path)
        assert final_state.active_worktrees["2"].launch.pid == 4_200_882
        assert final_state.active_worktrees["2"].launch.launch_phase == "launched"

    @pytest.mark.uses_real_file_lock
    def test_execute_cycle_settles_queued_rebases_when_locked_cycle_raises(
        self, tmp_path, fake_forge
    ):
        from types import SimpleNamespace

        from orchestune.dispatch import rebase as rebase_mod
        from orchestune.dispatch.cycle import execution as cycle_execution
        from orchestune.dispatch.rebase import RebaseContext, _apply_auto_rebase
        from orchestune.infra.process_utils import run_state_lock
        from orchestune.ledger.run_state import load_run_state_readonly

        run_state_path, config, tasks = self._rebase_env(
            tmp_path, fake_forge, pids=(4_200_999,)
        )

        def fake_locked_cycle(deps, cfg, *_args, **_kwargs):
            state = deps.load_state(cfg.run_state_path)
            ctx = RebaseContext(
                state.active_worktrees["1"], tasks["1"], "1", state, MagicMock(), cfg
            )
            _apply_auto_rebase(
                ctx, "parent/issue-100", resolved_parent="origin/parent/issue-100"
            )
            raise RuntimeError("event log write failed")

        deps = SimpleNamespace(
            state_lock=run_state_lock,
            load_state=load_run_state_readonly,
            now=lambda: 0.0,
            reuse_context=None,
        )
        with (
            patch.object(
                cycle_execution, "execute_locked_cycle", side_effect=fake_locked_cycle
            ),
            patch.object(
                rebase_mod, "_prepare_wip_backup_for_rebase", return_value=True
            ),
            patch.object(
                rebase_mod,
                "run_git",
                return_value=SimpleNamespace(returncode=0, stderr=""),
            ),
            patch.object(rebase_mod, "_run_rebase_ci_check", return_value=None),
            pytest.raises(RuntimeError, match="event log write failed"),
        ):
            cycle_execution.execute_cycle(deps, config)

        final_state = load_run_state_readonly(run_state_path)
        assert final_state.active_worktrees["1"].launch.pid == 4_200_999
        assert final_state.active_worktrees["1"].launch.launch_phase == "launched"
