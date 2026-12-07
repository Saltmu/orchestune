"""#2270: CycleActionAdapter repair tasks cache migration to CycleCache."""

from __future__ import annotations

from unittest.mock import patch

import orchestune.dispatch.cycle.actions as cycle_actions_mod
from orchestune.consistency.models import (
    ConsistencyScope,
    RepairCommand,
    RepairResult,
    RepairStatus,
)
from orchestune.consistency.repairs.execution import COMMAND_RECLAIM
from orchestune.consistency.repairs.status import COMMAND_TRANSITION_LABEL
from orchestune.dispatch.cycle.actions import CycleActionAdapter
from orchestune.dispatch.cycle.context import IssuesByStatus, _build_cycle_context
from orchestune.ledger.run_state import RunState
from tests.dispatch_test_factories import make_dispatcher_config
from tests.dispatch_test_support import make_footprint_issue as _full_issue
from tests.test_dispatch_cycle_reconciliation_flow import _track_forge_labels


def _make_bound_adapter(tmp_path, fake_forge, *issues):
    _track_forge_labels(fake_forge, *issues)
    config = make_dispatcher_config(tmp_path, apply=True)
    issues_obj = IssuesByStatus([], [], [], list(issues), [], [])
    run_state = RunState()
    adapter = CycleActionAdapter(run_state, config, 1_800_000_000.0)
    ctx = _build_cycle_context(
        issues_obj, run_state, config, actions=adapter, preloaded_prs=[]
    )
    adapter.bind_context(ctx)
    return adapter, ctx, issues_obj


def _status_cmd(issue_number: int | str | None, key: str = "k-1") -> RepairCommand:
    return RepairCommand(
        code=COMMAND_TRANSITION_LABEL,
        scope=ConsistencyScope.TASK,
        idempotency_key=key,
        subject_id=None if issue_number is None else str(issue_number),
        parameters=(
            ("from_label", "status:blocked"),
            ("to_label", "status:queued"),
        ),
    )


class TestActionsRepairCacheMigration:
    def test_adapter_has_no_private_repair_cache_or_invalidate_method(
        self, tmp_path, fake_forge
    ) -> None:
        issue_1 = _full_issue(1, labels=("status:blocked",), subtask_id="task-1")
        adapter, _, _ = _make_bound_adapter(tmp_path, fake_forge, issue_1)
        assert not hasattr(adapter, "_repair_tasks_cache")
        assert not hasattr(adapter, "_invalidate_repair_task")

    def test_status_repair_invalidates_lazily_without_eager_get_issue(
        self, tmp_path, fake_forge
    ) -> None:
        issue_1 = _full_issue(1, labels=("status:blocked",), subtask_id="task-1")
        issue_2 = _full_issue(2, labels=("status:blocked",), subtask_id="task-2")
        adapter, ctx, issues_obj = _make_bound_adapter(
            tmp_path, fake_forge, issue_1, issue_2
        )

        cmd1 = _status_cmd(1, "k-1")
        cmd2 = _status_cmd(2, "k-2")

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
                    RepairResult(command=cmd2, status=RepairStatus.FAILED),
                ],
            ),
        ):
            adapter.execute_repair(cmd1)
            # After cmd1 APPLIED, get_issue must NOT have been called eagerly
            assert fake_forge.get_issue.call_count == 0
            assert ctx.cache.get_all_repair_tasks() is None
            assert ctx.cache.get_repair_task(1) is None
            assert ctx.cache.get_repair_task(2) is not None

            # Next access via cmd2 lazily reloads only issue 1
            adapter.execute_repair(cmd2)
            assert mock_fetch.call_count == 1
            assert fake_forge.get_issue.call_count == 1
            fake_forge.get_issue.assert_called_once_with(1)
            # cmd2 FAILED also invalidated issue 2 lazily without calling get_issue(2)
            assert ctx.cache.get_repair_task(2) is None
            assert ctx.cache.get_repair_task(1) is not None

    def test_reclaim_repair_invalidates_lazily_and_reloads_on_next_read(
        self, tmp_path, fake_forge
    ) -> None:
        issue_1 = _full_issue(1, labels=("status:in-progress",), subtask_id="task-1")
        issue_2 = _full_issue(2, labels=("status:blocked",), subtask_id="task-2")
        adapter, ctx, issues_obj = _make_bound_adapter(
            tmp_path, fake_forge, issue_1, issue_2
        )

        reclaim_cmd = RepairCommand(
            code=COMMAND_RECLAIM,
            scope=ConsistencyScope.TASK,
            idempotency_key="reclaim-1",
            subject_id="1",
        )
        updated_issue_1 = _full_issue(1, labels=("status:queued",), subtask_id="task-1")
        fake_forge.get_issue.side_effect = None
        fake_forge.get_issue.return_value = updated_issue_1

        with (
            patch.object(
                cycle_actions_mod,
                "_fetch_issues",
                autospec=True,
                return_value=issues_obj,
            ) as mock_fetch,
            patch.object(
                cycle_actions_mod,
                "build_gc_reclaim_handler",
                autospec=True,
                return_value=lambda cmd: RepairResult(
                    command=cmd, status=RepairStatus.APPLIED
                ),
            ),
        ):
            result = adapter.execute_repair(reclaim_cmd)
            assert result.status is RepairStatus.APPLIED
            assert fake_forge.get_issue.call_count == 0
            assert ctx.cache.get_repair_task(1) is None

            tasks = adapter._repair_tasks_by_issue()
            assert mock_fetch.call_count == 1
            fake_forge.get_issue.assert_called_once_with(1)
            assert "status:queued" in tasks[1].status_labels

    def test_lazy_reload_failure_clears_cache_fail_closed(
        self, tmp_path, fake_forge
    ) -> None:
        issue_1 = _full_issue(1, labels=("status:blocked",), subtask_id="task-1")
        issue_2 = _full_issue(2, labels=("status:blocked",), subtask_id="task-2")
        adapter, ctx, issues_obj = _make_bound_adapter(
            tmp_path, fake_forge, issue_1, issue_2
        )

        cmd1 = _status_cmd(1, "k-1")
        cmd2 = _status_cmd(2, "k-2")

        fake_forge.get_issue.side_effect = RuntimeError("transient error")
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
                    RepairResult(command=cmd2, status=RepairStatus.SKIPPED),
                ],
            ),
        ):
            adapter.execute_repair(cmd1)
            assert mock_fetch.call_count == 1
            adapter.execute_repair(cmd2)
            # get_issue(1) failed -> fail-closed clear_repair_tasks() -> full _fetch_issues
            assert mock_fetch.call_count == 2
            assert ctx.cache.get_all_repair_tasks() is not None

    def test_lazy_reload_when_get_issue_returns_none_drops_issue(
        self, tmp_path, fake_forge
    ) -> None:
        issue_1 = _full_issue(1, labels=("status:blocked",), subtask_id="task-1")
        issue_2 = _full_issue(2, labels=("status:blocked",), subtask_id="task-2")
        adapter, ctx, issues_obj = _make_bound_adapter(
            tmp_path, fake_forge, issue_1, issue_2
        )

        with patch.object(
            cycle_actions_mod,
            "_fetch_issues",
            autospec=True,
            return_value=issues_obj,
        ) as mock_fetch:
            adapter._repair_tasks_by_issue()
            ctx.notify_forge_write(issue_number=1)
            fake_forge.get_issue.side_effect = None
            fake_forge.get_issue.return_value = None

            tasks = adapter._repair_tasks_by_issue()
            assert mock_fetch.call_count == 1
            assert 1 not in tasks
            assert 2 in tasks

    def test_skipped_repair_does_not_invalidate_cache(
        self, tmp_path, fake_forge
    ) -> None:
        issue_1 = _full_issue(1, labels=("status:blocked",), subtask_id="task-1")
        adapter, ctx, issues_obj = _make_bound_adapter(tmp_path, fake_forge, issue_1)

        cmd1 = _status_cmd(1, "k-1")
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
                return_value=RepairResult(command=cmd1, status=RepairStatus.SKIPPED),
            ),
        ):
            adapter.execute_repair(cmd1)
            assert mock_fetch.call_count == 1
            assert fake_forge.get_issue.call_count == 0
            assert ctx.cache.get_all_repair_tasks() is not None

    def test_non_numeric_or_none_subject_id_clears_all_repair_tasks(
        self, tmp_path, fake_forge
    ) -> None:
        issue_1 = _full_issue(1, labels=("status:blocked",), subtask_id="task-1")
        adapter, ctx, issues_obj = _make_bound_adapter(tmp_path, fake_forge, issue_1)

        cmd_non_num = _status_cmd("abc", "k-abc")
        cmd_none = _status_cmd(None, "k-none")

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
                    RepairResult(command=cmd_non_num, status=RepairStatus.APPLIED),
                    RepairResult(command=cmd_none, status=RepairStatus.APPLIED),
                ],
            ),
        ):
            adapter.execute_repair(cmd_non_num)
            assert ctx.cache.get_all_repair_tasks() is None
            assert ctx.cache.get_repair_task(1) is None

            adapter.execute_repair(cmd_none)
            assert mock_fetch.call_count == 2
            assert fake_forge.get_issue.call_count == 0
            assert ctx.cache.get_all_repair_tasks() is None

    def test_record_transition_and_completion_auto_invalidate_repair_cache(
        self, tmp_path, fake_forge
    ) -> None:
        issue_1 = _full_issue(1, labels=("status:blocked",), subtask_id="task-1")
        issue_2 = _full_issue(2, labels=("status:blocked",), subtask_id="task-2")
        adapter, ctx, issues_obj = _make_bound_adapter(
            tmp_path, fake_forge, issue_1, issue_2
        )

        with patch.object(
            cycle_actions_mod,
            "_fetch_issues",
            autospec=True,
            return_value=issues_obj,
        ) as mock_fetch:
            adapter._repair_tasks_by_issue()
            assert mock_fetch.call_count == 1
            assert ctx.cache.get_all_repair_tasks() is not None

            ctx.record_transition(
                1,
                expected_labels=("status:blocked",),
                verified_labels=("status:queued",),
                execution_active=False,
            )
            assert ctx.cache.get_repair_task(1) is None
            assert ctx.cache.get_repair_task(2) is not None
            assert fake_forge.get_issue.call_count == 0

            updated_issue_1 = _full_issue(
                1, labels=("status:queued",), subtask_id="task-1"
            )
            fake_forge.get_issue.side_effect = None
            fake_forge.get_issue.return_value = updated_issue_1
            tasks = adapter._repair_tasks_by_issue()
            fake_forge.get_issue.assert_called_once_with(1)
            assert "status:queued" in tasks[1].status_labels

            ctx.record_completion(2)
            assert ctx.cache.get_repair_task(2) is None
            assert fake_forge.get_issue.call_count == 1

            updated_issue_2 = _full_issue(
                2, labels=("status:done",), subtask_id="task-2"
            )
            fake_forge.get_issue.return_value = updated_issue_2
            tasks2 = adapter._repair_tasks_by_issue()
            assert fake_forge.get_issue.call_count == 2
            assert "status:done" in tasks2[2].status_labels
