"""#2231: サイクル統合・repairキャッシュ・get_issue_state_and_labels・rebaseメモ化テスト。"""

from __future__ import annotations

from unittest.mock import call, patch

import pytest

import orchestune.dispatch.cycle.actions as cycle_actions_mod
import orchestune.dispatch.cycle.run as cycle_run_mod
import orchestune.dispatch.phase.rebase as phase_rebase_mod
from orchestune.consistency.repairs.status import COMMAND_TRANSITION_LABEL
from orchestune.consistency.supervisor import ConsistencyMode
from orchestune.ledger.run_state import RunState
from tests.dispatch_test_factories import make_dispatcher_config
from tests.dispatch_test_support import flat_active_worktree
from tests.dispatch_test_support import make_footprint_issue as _full_issue
from tests.test_dispatch_cycle_reconciliation_flow import _track_forge_labels


class TestCycleFetchAndBatchOptimizations:
    """#2231: サイクル統合・repairキャッシュ・get_issue_state_and_labels・rebaseメモ化。"""

    def test_finish_consistency_shares_snapshot_across_pipeline_and_end_scans(
        self, tmp_path, fake_forge
    ):
        from orchestune.consistency.supervisor import ConsistencySupervisor
        from orchestune.dispatch.cycle.run import (
            _ConsistencyRuntime,
            _DispatchConsistencyAdapter,
            _finish_consistency_runtime,
            _RepairCycleState,
            _repository_id,
        )

        config = make_dispatcher_config(
            tmp_path, apply=False, consistency_mode=ConsistencyMode.SHADOW
        )
        run_state = RunState()
        from orchestune.dispatch.cycle.context import (
            IssuesByStatus,
            _build_cycle_context,
        )
        from orchestune.dispatch.cycle.report import CycleReport

        issues_obj = IssuesByStatus([], [], [], [], [], [])
        ctx = _build_cycle_context(issues_obj, run_state, config, preloaded_prs=[])
        adapter = _DispatchConsistencyAdapter(
            config, run_state, issues_obj, ctx, fresh=True
        )
        observe_calls = 0
        orig_observe = adapter.observe

        def counted_observe():
            nonlocal observe_calls
            observe_calls += 1
            return orig_observe()

        adapter.observe = counted_observe  # type: ignore[method-assign]
        from orchestune.consistency.engine import ConsistencyEngine

        supervisor = ConsistencySupervisor(
            repository_id=_repository_id(),
            engine=ConsistencyEngine(()),
        )
        runtime = _ConsistencyRuntime(
            supervisor=supervisor,
            cached_adapter=adapter,
            fresh_adapter=adapter,
        )
        from orchestune.dispatch.cycle.events import PromotionEvent

        report = CycleReport(
            [],
            0,
            {},
            [],
            [],
            [PromotionEvent(issue_number=2, subtask_id="task-b")],
            True,
        )
        _finish_consistency_runtime(
            runtime, report, ctx, 1_800_000_000.0, config, _RepairCycleState()
        )
        assert observe_calls == 1

    def test_finish_consistency_repair_pass_uses_live_adapter(
        self, tmp_path, fake_forge
    ):
        from orchestune.consistency.engine import ConsistencyEngine
        from orchestune.consistency.invariants.status import (
            BLOCKED_WITH_RESOLVED_DEPENDENCIES,
        )
        from orchestune.consistency.models import (
            ConsistencyFinding,
            FindingSeverity,
            RepairCommand,
            RepairResult,
            RepairStatus,
        )
        from orchestune.consistency.repairs.status import COMMAND_TRANSITION_LABEL
        from orchestune.consistency.supervisor import (
            ConsistencySupervisor,
            FunctionRepairPlanner,
        )
        from orchestune.dispatch.cycle.context import (
            IssuesByStatus,
            _build_cycle_context,
        )
        from orchestune.dispatch.cycle.report import CycleReport
        from orchestune.dispatch.cycle.run import (
            _ConsistencyRuntime,
            _DispatchConsistencyAdapter,
            _finish_consistency_runtime,
            _RepairCycleState,
            _repository_id,
        )

        config = make_dispatcher_config(
            tmp_path,
            apply=True,
            consistency_mode=ConsistencyMode.REPAIR,
            consistency_repair_allowlist=frozenset(
                {BLOCKED_WITH_RESOLVED_DEPENDENCIES, COMMAND_TRANSITION_LABEL}
            ),
        )
        run_state = RunState()
        issues_obj = IssuesByStatus([], [], [], [], [], [])
        ctx = _build_cycle_context(issues_obj, run_state, config, preloaded_prs=[])
        adapter = _DispatchConsistencyAdapter(
            config, run_state, issues_obj, ctx, fresh=True
        )
        observe_calls = 0
        orig_observe = adapter.observe

        def counted_observe():
            nonlocal observe_calls
            observe_calls += 1
            return orig_observe()

        adapter.observe = counted_observe  # type: ignore[method-assign]

        from orchestune.consistency.models import ConsistencyScope

        class _FakeInvariant:
            code = BLOCKED_WITH_RESOLVED_DEPENDENCIES
            scope = ConsistencyScope.TASK

            def evaluate(self, _observed, _desired):
                if observe_calls == 1:
                    from orchestune.consistency.models import (
                        ConsistencyScope,
                        Evidence,
                        Repairability,
                    )

                    return [
                        ConsistencyFinding(
                            code=BLOCKED_WITH_RESOLVED_DEPENDENCIES,
                            scope=ConsistencyScope.TASK,
                            severity=FindingSeverity.WARNING,
                            expected=Evidence("desired", (), "queued"),
                            observed=Evidence("observed", (), "blocked"),
                            repairability=Repairability.AUTOMATIC,
                            subject_id="2",
                        )
                    ]
                return []

        def _planner(report):
            return tuple(
                RepairCommand(
                    code=COMMAND_TRANSITION_LABEL,
                    scope=ConsistencyScope.TASK,
                    idempotency_key="k-2",
                    subject_id="2",
                    parameters=(
                        ("from_label", "status:blocked"),
                        ("to_label", "status:queued"),
                        ("finding_code", BLOCKED_WITH_RESOLVED_DEPENDENCIES),
                    ),
                )
                for _ in report.findings
            )

        supervisor = ConsistencySupervisor(
            repository_id=_repository_id(),
            engine=ConsistencyEngine((_FakeInvariant(),)),
            repair_planners=(FunctionRepairPlanner(_planner),),
        )
        runtime = _ConsistencyRuntime(
            supervisor=supervisor,
            cached_adapter=adapter,
            fresh_adapter=adapter,
        )
        with patch.object(
            ctx,
            "execute_repair",
            return_value=RepairResult(
                command=_planner(type("R", (), {"findings": [1]})())[0],
                status=RepairStatus.APPLIED,
            ),
        ):
            _finish_consistency_runtime(
                runtime,
                CycleReport([], 0, {}, [], [], [], False),
                ctx,
                1_800_000_000.0,
                config,
                _RepairCycleState(),
            )
        # 1st observe shared by pipeline + end; 2nd observe live after repair
        assert observe_calls == 2

    def test_prepare_cycle_context_fetches_open_prs_once(self, tmp_path, fake_forge):
        from orchestune.dispatch.cycle.run import _prepare_cycle_context

        config = make_dispatcher_config(tmp_path, apply=False)
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        with (
            patch.object(
                cycle_run_mod,
                "ensure_parent_branch_ready",
                autospec=True,
            ),
            patch.object(
                cycle_run_mod,
                "reconcile_status_repair_intents",
                autospec=True,
            ),
            patch.object(
                cycle_run_mod,
                "_run_recovery_bookkeeping_boundary",
                autospec=True,
            ) as mock_rec,
            patch.object(
                cycle_run_mod,
                "reconcile_prior_parent_merges",
                autospec=True,
            ) as mock_prior,
        ):
            from orchestune.consistency.supervisor import ConsistencyCycleReport
            from orchestune.dispatch.prior_parent_merge import (
                PriorParentMergeReconciliation,
            )

            mock_rec.return_value = ConsistencyCycleReport(mode=ConsistencyMode.SHADOW)
            mock_prior.return_value = PriorParentMergeReconciliation(
                {}, frozenset(), frozenset(), ()
            )
            _prepare_cycle_context(RunState(), config, 1_800_000_000.0)

        assert fake_forge.list_open_prs.call_count == 1

    def test_execute_repair_caches_issues_and_invalidates_only_written_issue(
        self, tmp_path, fake_forge
    ):
        from orchestune.consistency.models import (
            RepairCommand,
            RepairResult,
            RepairStatus,
        )
        from orchestune.dispatch.cycle.actions import CycleActionAdapter
        from orchestune.dispatch.cycle.context import (
            IssuesByStatus,
            _build_cycle_context,
        )

        issue_1 = _full_issue(1, labels=("status:blocked",), subtask_id="task-1")
        issue_2 = _full_issue(2, labels=("status:blocked",), subtask_id="task-2")
        _track_forge_labels(fake_forge, issue_1, issue_2)
        config = make_dispatcher_config(tmp_path, apply=True)
        issues_obj = IssuesByStatus([], [], [], [issue_1, issue_2], [], [])
        run_state = RunState()
        adapter = CycleActionAdapter(run_state, config, 1_800_000_000.0)
        ctx = _build_cycle_context(
            issues_obj, run_state, config, actions=adapter, preloaded_prs=[]
        )
        adapter.bind_context(ctx)

        from orchestune.consistency.models import ConsistencyScope

        cmd1 = RepairCommand(
            code=COMMAND_TRANSITION_LABEL,
            scope=ConsistencyScope.TASK,
            idempotency_key="k-1",
            subject_id="1",
            parameters=(
                ("from_label", "status:blocked"),
                ("to_label", "status:queued"),
            ),
        )
        cmd2 = RepairCommand(
            code=COMMAND_TRANSITION_LABEL,
            scope=ConsistencyScope.TASK,
            idempotency_key="k-2",
            subject_id="2",
            parameters=(
                ("from_label", "status:blocked"),
                ("to_label", "status:queued"),
            ),
        )
        with (
            patch.object(
                cycle_actions_mod,
                "_fetch_issues",
                autospec=True,
                return_value=issues_obj,
            ) as mock_fetch,
            patch.object(
                cycle_actions_mod,
                "execute_status_repair_command",
                autospec=True,
                side_effect=[
                    RepairResult(command=cmd1, status=RepairStatus.APPLIED),
                    RepairResult(command=cmd2, status=RepairStatus.APPLIED),
                ],
            ),
        ):
            adapter.execute_repair(cmd1)
            adapter.execute_repair(cmd2)

        assert mock_fetch.call_count == 1
        assert fake_forge.get_issue.call_count == 1
        fake_forge.get_issue.assert_called_once_with(1)

        # If get_issue fails during lazy reload, cache is cleared (fail-closed)
        ctx.cache.clear_repair_tasks()
        adapter._known_repair_issue_ids = None
        fake_forge.get_issue.side_effect = RuntimeError("boom")
        with (
            patch.object(
                cycle_actions_mod,
                "_fetch_issues",
                autospec=True,
                return_value=issues_obj,
            ) as mock_fetch2,
            patch.object(
                cycle_actions_mod,
                "execute_status_repair_command",
                autospec=True,
                return_value=RepairResult(command=cmd1, status=RepairStatus.APPLIED),
            ),
        ):
            adapter.execute_repair(cmd1)
            adapter.execute_repair(cmd2)
        assert mock_fetch2.call_count == 2

    def test_get_issue_state_and_labels_replaces_two_calls(self, tmp_path, fake_forge):
        from orchestune.consistency.models import RepairCommand
        from orchestune.dispatch.phase.gc import _stale_precondition
        from orchestune.dispatch.reconciliation import _live_verify_queued_transition
        from orchestune.dispatch.status_repair import _verified_status_labels

        fake_forge.get_issue_state_and_labels.return_value = (
            "OPEN",
            ("status:queued",),
        )
        fake_forge.get_issue_state.reset_mock()
        fake_forge.get_issue_labels.reset_mock()
        config = make_dispatcher_config(tmp_path, apply=True)

        assert _verified_status_labels(1, "status:queued", config) == ("status:queued",)
        assert (
            _live_verify_queued_transition(
                config, issue_number=1, before_labels=("status:in-progress",)
            )
            is not None
        )
        active = flat_active_worktree(
            1, "task-a", worktree_path=str(tmp_path / "w1"), declared_footprint=()
        )
        from orchestune.consistency.models import ConsistencyScope

        cmd = RepairCommand(
            code="gc.stale",
            scope=ConsistencyScope.TASK,
            idempotency_key="k-stale",
            subject_id="1",
        )
        labels, res = _stale_precondition(cmd, active, config)
        assert labels == ("status:queued",)
        assert res is None
        assert fake_forge.get_issue_state_and_labels.call_count == 3
        fake_forge.get_issue_state.assert_not_called()
        fake_forge.get_issue_labels.assert_not_called()

    def test_rebase_branch_diff_memoization_and_notice_throttling(
        self, tmp_path, fake_forge
    ):
        from orchestune.dispatch.cycle.context import (
            IssuesByStatus,
            _build_cycle_context,
        )
        from orchestune.dispatch.locks import (
            ExternalLockConflict,
            ExternalLockScanResult,
        )
        from orchestune.dispatch.phase.rebase import (
            _BRANCH_CHANGED_FILES_CACHE,
            _EXTERNAL_LOCK_NOTICE_CACHE,
            _clear_branch_diff_cache,
            _decide_external_lock_sync,
            _notify_external_locks,
        )

        _clear_branch_diff_cache()
        _EXTERNAL_LOCK_NOTICE_CACHE.clear()
        config = make_dispatcher_config(tmp_path, apply=True)
        task = _full_issue(1, labels=("status:queued",), subtask_id="task-a")
        run_state = RunState()
        ctx = _build_cycle_context(
            IssuesByStatus([task], [], [], [], [], []),
            run_state,
            config,
            preloaded_prs=[],
        )
        sha_a = "a" * 40
        sha_b = "b" * 40

        with (
            patch.object(
                phase_rebase_mod,
                "list_remote_branches",
                return_value=["origin/main", "origin/feature-x"],
            ),
            patch.object(
                phase_rebase_mod,
                "_resolve_observed_ref_shas",
                return_value={"origin/main": sha_a, "origin/feature-x": sha_b},
            ) as observe,
            patch.object(
                phase_rebase_mod, "_resolve_ref_shas", return_value={}
            ) as resolve,
            patch.object(
                phase_rebase_mod,
                "branch_changed_files",
                return_value=["other.py"],
            ) as mock_diff,
        ):
            _decide_external_lock_sync({1: ctx.task(1)}, [], run_state, view=ctx)
            _decide_external_lock_sync({1: ctx.task(1)}, [], run_state, view=ctx)
            assert mock_diff.call_count == 1
            assert list(_BRANCH_CHANGED_FILES_CACHE) == [
                ("origin/feature-x", sha_a, sha_b)
            ]
            observe.return_value["origin/main"] = "c" * 40
            _decide_external_lock_sync({1: ctx.task(1)}, [], run_state, view=ctx)
            assert mock_diff.call_count == 2
            observe.return_value["origin/feature-x"] = "d" * 40
            _decide_external_lock_sync({1: ctx.task(1)}, [], run_state, view=ctx)
            assert mock_diff.call_count == 3
            assert observe.call_count == 4
            resolve.assert_not_called()

        # Fail-closed: None is never cached
        _clear_branch_diff_cache()
        with (
            patch.object(
                phase_rebase_mod,
                "list_remote_branches",
                return_value=["origin/main", "origin/feature-x"],
            ),
            patch.object(
                phase_rebase_mod,
                "_resolve_observed_ref_shas",
                return_value={"origin/main": sha_a, "origin/feature-x": sha_b},
            ) as observe,
            patch.object(
                phase_rebase_mod, "_resolve_ref_shas", return_value={}
            ) as resolve,
            patch.object(
                phase_rebase_mod,
                "branch_changed_files",
                return_value=None,
            ) as mock_diff_none,
        ):
            _decide_external_lock_sync({1: ctx.task(1)}, [], run_state, view=ctx)
            _decide_external_lock_sync({1: ctx.task(1)}, [], run_state, view=ctx)
        assert mock_diff_none.call_count == 2
        assert observe.call_count == 2
        resolve.assert_not_called()
        assert _BRANCH_CHANGED_FILES_CACHE == {}

        # Notice throttling: continuing lock with same digest skips post_notice_if_changed
        conflict = ExternalLockConflict(
            kind="branch",
            source="feature-x",
            files=("a.py",),
        )
        lock_res = ExternalLockScanResult(
            to_lock=[],
            to_unlock=[],
            conflicts={1: [conflict]},
        )
        with patch.object(
            phase_rebase_mod,
            "post_notice_if_changed",
        ) as mock_post:
            mock_post.return_value.settled = True
            _notify_external_locks(lock_res, config, run_state)
            _notify_external_locks(lock_res, config, run_state)
            assert mock_post.call_count == 1

            # Unlock invalidates cache and posts release notice
            unlock_res = ExternalLockScanResult(
                to_lock=[],
                to_unlock=[ctx.task(1)],
                conflicts={},
            )
            _notify_external_locks(unlock_res, config, run_state)
            assert mock_post.call_count == 2
            assert 1 not in _EXTERNAL_LOCK_NOTICE_CACHE


@pytest.mark.parametrize(
    ("branches", "observed", "missing"),
    [
        ([], {}, []),
        (["origin/x"], {"main": "a" * 40, "x": "b" * 40}, []),
        (["origin/x"], {"x": "b" * 40}, ["origin/main"]),
        (
            ["origin/x", "origin/y", "origin/y"],
            {"main": "a" * 40, "x": "b" * 40, "y": "bad"},
            ["origin/y"],
        ),
        (["origin/x"], {}, ["origin/main", "origin/x"]),
    ],
)
def test_footprint_missing_refs(branches, observed, missing):
    from orchestune.dispatch.phase.rebase import (
        _clear_branch_diff_cache,
        _collect_remote_branch_footprints,
    )

    original = observed.copy()
    _clear_branch_diff_cache()
    with (
        patch.object(
            phase_rebase_mod,
            "_resolve_ref_shas",
            return_value={ref: "c" * 40 for ref in missing},
        ) as resolve,
        patch.object(
            phase_rebase_mod, "branch_changed_files", return_value=["file"]
        ) as diff,
    ):
        result = _collect_remote_branch_footprints(branches, observed)
        assert result == [(ref.removeprefix("origin/"), ("file",)) for ref in branches]
        assert resolve.call_args_list == ([call(missing)] if missing else [])
        assert diff.call_args_list == [call(ref) for ref in dict.fromkeys(branches)]
    assert observed == original
    _clear_branch_diff_cache()


def test_failed_resolution_bypasses_cache():
    from orchestune.dispatch.phase.rebase import (
        _BRANCH_CHANGED_FILES_CACHE,
        _clear_branch_diff_cache,
        _collect_remote_branch_footprints,
    )

    _clear_branch_diff_cache()
    with (
        patch.object(phase_rebase_mod, "_resolve_ref_shas", return_value={}),
        patch.object(
            phase_rebase_mod, "branch_changed_files", return_value=["file"]
        ) as diff,
    ):
        for _ in range(2):
            _collect_remote_branch_footprints(["origin/x"], {"main": "a" * 40})
        assert diff.call_count == 2
        assert not _BRANCH_CHANGED_FILES_CACHE
