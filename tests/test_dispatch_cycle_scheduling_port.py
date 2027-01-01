"""#885: CycleActionAdapter (scan_external_locks/select_tasks/launch_tasks).

Wiring these ports into the live `cycle.py` pipeline is #873's job; these
tests exercise `CycleActionAdapter` directly against a bound `CycleQueries`
view (a real `CycleContext`, which already satisfies the Protocol).
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

import orchestune.claim.remote_lease as remote_lease_mod
import orchestune.dispatch.cycle.actions as cycle_actions_mod
import orchestune.dispatch.phase.gc as gc
import orchestune.dispatch.phase.scheduling as phase_scheduling_mod
import orchestune.infra.git_cli as git_cli_mod
from orchestune.dispatch.cycle.action_contracts import StackBase
from orchestune.dispatch.cycle.actions import CycleActionAdapter
from orchestune.ledger.run_state import RunState
from orchestune.task_metadata import CycleTask
from tests.dispatch_gc_test_support import _ctx, _task
from tests.dispatch_test_support import flat_active_worktree


class TestScanExternalLocks:
    def test_delegates_to_the_existing_sync_with_adapter_state(self):
        run_state = RunState(active_worktrees={})
        task = _task(status_labels=("status:queued",))
        ctx = _ctx(tasks_by_issue={280: task}, run_state=run_state)
        adapter = CycleActionAdapter(run_state, ctx.config, now=0.0)
        adapter.bind_context(ctx)

        with patch(
            "orchestune.dispatch.cycle.actions._sync_external_locks", autospec=True
        ) as mock_sync:
            result = adapter.scan_external_locks()

        args, kwargs = mock_sync.call_args
        assert args[0] == {280: CycleTask.from_task(task)}
        assert args[1] == []
        assert args[2] is run_state
        assert args[3] is ctx.config
        assert kwargs["view"] is ctx
        assert result is mock_sync.return_value


class TestSelectTasks:
    def test_selection_is_score_based_not_candidate_input_order(self):
        run_state = RunState(active_worktrees={})
        low = _task(
            issue_number=1, subtask_id="task-1", priority="low", status_labels=()
        )
        high = _task(
            issue_number=2, subtask_id="task-2", priority="high", status_labels=()
        )
        ctx = _ctx(tasks_by_issue={1: low, 2: high}, run_state=run_state)
        ctx.config.max_launches_per_window = 1
        adapter = CycleActionAdapter(run_state, ctx.config, now=1_800_000_000.0)
        adapter.bind_context(ctx)

        # Candidates passed in ascending issue-number order (low priority
        # first) -- the adapter must not assume or preserve this as the
        # selection order; only the underlying selector's scoring decides.
        result = adapter.select_tasks((low, high))

        assert len(result.decisions) == 2
        assert [task.issue_number for task in result.selected] == [2]

    def test_uses_the_full_task_population_for_quota_and_conflict_graph(self):
        """`queries.tasks()` (not just `candidates`) must feed
        `known_tasks`/`build_task_conflict_graph`, per the Issue body.
        """
        run_state = RunState(active_worktrees={})
        candidate = _task(
            issue_number=1, subtask_id="task-1", status_labels=(), depends_on=()
        )
        # Not in `candidates`, but part of the full population `known_tasks`
        # must see so critical-path ranking is not underestimated.
        downstream = _task(
            issue_number=2,
            subtask_id="task-2",
            status_labels=(),
            depends_on=("task-1",),
        )
        ctx = _ctx(tasks_by_issue={1: candidate, 2: downstream}, run_state=run_state)
        adapter = CycleActionAdapter(run_state, ctx.config, now=1_800_000_000.0)
        adapter.bind_context(ctx)

        with patch(
            "orchestune.dispatch.cycle.actions.select_tasks_with_decisions",
            autospec=True,
        ) as mock_select:
            adapter.select_tasks((candidate,))

        _, kwargs = mock_select.call_args
        assert set(kwargs["known_tasks"]) == {
            CycleTask.from_task(candidate),
            CycleTask.from_task(downstream),
        }


class TestLaunchTasks:
    def _adapter(self, run_state, ctx):
        adapter = CycleActionAdapter(run_state, ctx.config, now=1.0)
        adapter.bind_context(ctx)
        return adapter

    def test_dry_run_returns_selected_without_launching(self):
        run_state = RunState(active_worktrees={})
        task = _task()
        ctx = _ctx(tasks_by_issue={280: task}, run_state=run_state)
        ctx.config.apply = False
        adapter = self._adapter(run_state, ctx)

        with patch(
            "orchestune.dispatch.cycle.actions._launch_selected_tasks", autospec=True
        ) as mock_launch:
            result = adapter.launch_tasks((task,), (), (task,))

        mock_launch.assert_not_called()
        assert result == (task,)

    def test_converts_stack_bases_to_a_local_map_without_mutating_the_input(self):
        run_state = RunState(active_worktrees={})
        task = _task(status_labels=("status:in-progress",))
        ctx = _ctx(tasks_by_issue={280: task}, run_state=run_state)
        ctx.config.apply = True
        adapter = self._adapter(run_state, ctx)
        bases = (StackBase(issue_number=999, branch="parent/issue-100"),)
        bases_snapshot = tuple(bases)

        with (
            patch(
                "orchestune.dispatch.cycle.actions._launch_selected_tasks",
                autospec=True,
                return_value=[],
            ) as mock_launch,
            patch("orchestune.dispatch.cycle.actions.save_run_state", autospec=True),
        ):
            adapter.launch_tasks((), bases, ())

        launch_ctx = mock_launch.call_args.args[0]
        assert launch_ctx.task_to_base_branch == {999: "parent/issue-100"}
        assert bases == bases_snapshot

    def test_calls_the_underlying_launch_exactly_once(self):
        run_state = RunState(active_worktrees={})
        task = _task(status_labels=("status:in-progress",))
        ctx = _ctx(tasks_by_issue={280: task}, run_state=run_state)
        ctx.config.apply = True
        adapter = self._adapter(run_state, ctx)

        with (
            patch(
                "orchestune.dispatch.cycle.actions._launch_selected_tasks",
                autospec=True,
                return_value=[task],
            ) as mock_launch,
            patch("orchestune.dispatch.cycle.actions.save_run_state", autospec=True),
        ):
            result = adapter.launch_tasks((task,), (), (task,))

        mock_launch.assert_called_once()
        assert result == (task,)

    def test_committed_launch_fact_survives_a_later_forge_failure(self):
        """The only record point is the post-save `on_launch_committed`
        callback (#871's mechanism): once it fires, a later failure inside
        the same launch batch must not roll back the recorded fact.
        """
        run_state = RunState(active_worktrees={})
        task = _task(status_labels=("status:queued",))
        ctx = _ctx(tasks_by_issue={280: task}, run_state=run_state)
        ctx.config.apply = True
        adapter = self._adapter(run_state, ctx)
        active = flat_active_worktree(
            issue_number=280,
            branch="claude/issue-280-task-a",
            worktree_path="worktrees/w1",
            pid=4_200_123,
            started_at=1.0,
            declared_footprint=(),
            launch_phase="launched",
        )

        def _launch(launch_ctx):
            launch_ctx.on_launch_committed(active)
            raise RuntimeError("label API failed")

        with (
            patch(
                "orchestune.dispatch.cycle.actions._launch_selected_tasks",
                autospec=True,
                side_effect=_launch,
            ),
            pytest.raises(RuntimeError, match="label API failed"),
        ):
            adapter.launch_tasks((task,), (), (task,))

        assert ctx.launch_fact(280) is not None

    def test_record_launch_conflict_propagates(self):
        run_state = RunState(active_worktrees={})
        ctx = _ctx(tasks_by_issue={}, run_state=run_state)
        ctx.config.apply = True
        adapter = self._adapter(run_state, ctx)
        active = flat_active_worktree(
            issue_number=999,
            branch="claude/issue-999-unknown",
            worktree_path="worktrees/unknown",
            pid=4_200_123,
            started_at=1.0,
            declared_footprint=(),
            launch_phase="launched",
        )

        def _launch(launch_ctx):
            launch_ctx.on_launch_committed(active)
            raise AssertionError("record conflict must stop the launch batch")

        with (
            patch(
                "orchestune.dispatch.cycle.actions._launch_selected_tasks",
                autospec=True,
                side_effect=_launch,
            ),
            pytest.raises(
                RuntimeError,
                match="record_launch conflict for issue #999: unknown-issue",
            ),
        ):
            adapter.launch_tasks((), (), ())


class TestSchedulingAndLeaseBatchOptimizations:
    """#2231: actor照会削減・save_run_state抑制・backfill・has_origin_remote・lease一括fetch。"""

    def test_actor_unverified_does_not_requery_forge(self, tmp_path, fake_forge):
        from orchestune.dispatch.cycle.actions import (
            _filter_actor_permissions,
            _preselection_decisions,
        )
        from orchestune.dispatch.phase.scheduling import _collect_selection_skips
        from orchestune.dispatch.scoring import SchedulingResult
        from tests.dispatch_test_factories import make_dispatcher_config

        fake_forge.get_label_actor.return_value = "outsider"
        fake_forge.get_actor_permission.return_value = "read"
        config = make_dispatcher_config(tmp_path, apply=False, forge=fake_forge)
        task = _task(
            issue_number=7,
            subtask_id="unverified-task",
            status_labels=("status:queued",),
        )
        ctx = _ctx(tasks_by_issue={7: task}, config=config, forge=fake_forge)

        authorized, excluded = _filter_actor_permissions([task], config)
        assert authorized == []
        decisions = _preselection_decisions(excluded)
        assert (
            decisions[0].detail == "actor=outsider (permission=read, required=triage+)"
        )

        skips = []
        _collect_selection_skips(
            ctx,
            [task],
            SchedulingResult(selected=[], decisions=decisions),
            skips,
        )
        assert skips[0].detail == "actor=outsider (permission=read, required=triage+)"
        assert fake_forge.get_label_actor.call_count == 1
        assert fake_forge.get_actor_permission.call_count == 1

    def test_launch_tasks_skips_save_run_state_when_empty_and_unchanged(
        self, tmp_path, fake_forge
    ):
        from tests.dispatch_test_factories import make_dispatcher_config

        run_state = RunState(active_worktrees={})
        config = make_dispatcher_config(tmp_path, apply=True, forge=fake_forge)
        ctx = _ctx(
            tasks_by_issue={}, run_state=run_state, config=config, forge=fake_forge
        )
        adapter = CycleActionAdapter(run_state, config, now=1_800_000_000.0)
        adapter.bind_context(ctx)

        with patch.object(cycle_actions_mod, "save_run_state") as mock_save:
            res = adapter.launch_tasks((), (), ())
        assert tuple(res) == ()
        mock_save.assert_not_called()

    def test_scheduling_backfills_vacated_slot_but_never_on_unknown_outcome(
        self, tmp_path, fake_forge
    ):
        from orchestune.claim.lease_contracts import LeaseOperationResult, LeaseOpStatus
        from orchestune.dispatch.cycle.action_contracts import LaunchTasksResult
        from orchestune.dispatch.cycle.context import (
            IssuesByStatus,
            _build_cycle_context,
        )
        from orchestune.dispatch.locks import ExternalLockScanResult
        from orchestune.dispatch.phase.scheduling import run_scheduling_phase
        from orchestune.dispatch.scoring import SchedulingResult
        from tests.dispatch_test_factories import make_dispatcher_config
        from tests.dispatch_test_support import make_footprint_issue

        i1 = make_footprint_issue(
            1, labels=("status:queued",), subtask_id="t1", footprint=("a.py",)
        )
        i2 = make_footprint_issue(
            2, labels=("status:queued",), subtask_id="t2", footprint=("b.py",)
        )
        i3 = make_footprint_issue(
            3, labels=("status:queued",), subtask_id="t3", footprint=("c.py",)
        )
        run_state = RunState(active_worktrees={})
        config = make_dispatcher_config(
            tmp_path, apply=True, max_concurrent=2, forge=fake_forge
        )
        issues_obj = IssuesByStatus([i1, i2, i3], [], [], [], [], [])
        ctx = _build_cycle_context(issues_obj, run_state, config, preloaded_prs=[])
        t2 = ctx.task(2)

        select_calls = []

        from orchestune.dispatch.scoring import (
            SCHEDULING_MODE_CRITICAL_PATH,
            SchedulingDecision,
            ScoreComponents,
        )

        def fake_select(cands):
            select_calls.append([t.issue_number for t in cands])
            selected_cands = list(cands[:2])
            selected_ids = {t.issue_number for t in selected_cands}
            decs = [
                SchedulingDecision(
                    t.issue_number,
                    t.subtask_id,
                    SCHEDULING_MODE_CRITICAL_PATH,
                    1.0 if t.issue_number in selected_ids else 0.0,
                    ScoreComponents(),
                    selected=t.issue_number in selected_ids,
                    reason="" if t.issue_number in selected_ids else "quota-exhausted",
                )
                for t in cands
            ]
            return SchedulingResult(
                selected=selected_cands, decisions=decs, quota_slots_available=2
            )

        def fake_launch(selected, _bases, _cands):
            for t in selected:
                run_state.active_worktrees[f"wt-{t.issue_number}"] = (
                    flat_active_worktree(
                        t.issue_number,
                        t.subtask_id,
                        worktree_path=str(tmp_path / f"wt-{t.issue_number}"),
                        declared_footprint=tuple(t.footprint),
                    )
                )
            return LaunchTasksResult(selected)

        ctx.select_tasks = fake_select  # type: ignore[method-assign]
        ctx.launch_tasks = fake_launch  # type: ignore[method-assign]

        # t1 hits remote_lease_conflict -> t3 is backfilled
        with (
            patch.object(
                phase_scheduling_mod,
                "resolve_dispatch_repo_root",
                return_value=tmp_path,
            ),
            patch.object(gc, "resolve_dispatch_repo_root", return_value=tmp_path),
            patch.object(gc, "has_origin_remote", return_value=True) as mock_origin,
            patch.object(gc, "list_remote_leases", return_value=[]),
            patch.object(gc, "_load_push_leases", return_value={}),
            patch.object(gc, "_run_gc_reclaim_repair"),
            patch.object(phase_scheduling_mod, "has_origin_remote", mock_origin),
            patch.object(
                phase_scheduling_mod,
                "list_remote_leases",
                return_value=(),
            ),
            patch.object(
                phase_scheduling_mod,
                "acquire_remote_lease",
                side_effect=[
                    LeaseOperationResult(
                        status=LeaseOpStatus.CONFLICT,
                        ref="refs/orchestune/leases/issue-1",
                        detail="held",
                    ),
                    LeaseOperationResult(
                        status=LeaseOpStatus.ACQUIRED,
                        ref="refs/orchestune/leases/issue-x",
                    ),
                    LeaseOperationResult(
                        status=LeaseOpStatus.ACQUIRED,
                        ref="refs/orchestune/leases/issue-x",
                    ),
                ],
            ),
            patch.object(
                phase_scheduling_mod,
                "record_push_leases",
            ),
        ):
            adapter = CycleActionAdapter(run_state, config, now=1)
            adapter.bind_context(ctx)
            adapter.run_gc(())
            res = run_scheduling_phase(ctx, ExternalLockScanResult([], []), [])
        assert [t.issue_number for t in res.selected] == [2, 3], f"skips={res.skips}"
        decisions_by_issue = {d.issue_number: d for d in res.decisions}
        assert decisions_by_issue[3].selected is True
        assert decisions_by_issue[3].reason == ""
        assert mock_origin.call_count == 1

        # Unknown outcome must NOT backfill
        run_state2 = RunState(active_worktrees={})
        ctx2 = _build_cycle_context(issues_obj, run_state2, config, preloaded_prs=[])
        ctx2.select_tasks = (
            lambda cands: SchedulingResult(  # type: ignore[method-assign]
                selected=list(cands[:2]), decisions=[], quota_slots_available=2
            )
        )
        ctx2.launch_tasks = lambda _sel, _b, _c: LaunchTasksResult(  # type: ignore[method-assign]
            [t2], failure_reasons={1: "provider outcome unknown"}
        )
        with (
            patch.object(
                phase_scheduling_mod,
                "resolve_dispatch_repo_root",
                return_value=tmp_path,
            ),
            patch.object(
                phase_scheduling_mod,
                "has_origin_remote",
                return_value=False,
            ),
        ):
            res2 = run_scheduling_phase(ctx2, ExternalLockScanResult([], []), [])
        assert [t.issue_number for t in res2.selected] == [2]

    def test_list_remote_leases_batches_fetch_and_skips_when_known(self, tmp_path):
        from orchestune.claim.remote_lease import list_remote_leases

        sha1 = "1" * 40
        sha2 = "2" * 40
        sha3 = "3" * 40
        refs = {
            "refs/orchestune/leases/issue-1": sha1,
            "refs/orchestune/leases/issue-2": sha2,
            "refs/orchestune/leases/issue-3": sha3,
        }
        lease_json = (
            '{"schema_version": 1, "issue_number": 1, "parent_issue_number": 100, '
            '"owner_kind": "dispatch", "claim_id": "c1", "worker_id": "w1", '
            '"footprint": [], "shared_contract": null, '
            '"acquired_at": "2026-01-01T00:00:00Z", "expires_at": "2099-01-01T00:00:00Z"}'
        )

        # Case 1: all 3 missing -> 1 batch fetch, 3 read_commit_blob
        with (
            patch.object(
                remote_lease_mod, "list_remote_refs", return_value=refs
            ) as mock_ls,
            patch.object(
                remote_lease_mod,
                "find_missing_local_commits",
                return_value={sha1, sha2, sha3},
            ),
            patch.object(
                remote_lease_mod,
                "fetch_remote_refs_batch",
                return_value=True,
            ) as mock_batch,
            patch.object(
                remote_lease_mod,
                "read_commit_blob",
                return_value=lease_json,
            ) as mock_read,
        ):
            entries = list_remote_leases(tmp_path)
        assert len(entries) == 3
        assert mock_ls.call_count == 1
        assert mock_batch.call_count == 1
        assert mock_read.call_count == 3

        # Case 2: all known -> 0 fetch calls (batch called with empty or skipped)
        with (
            patch.object(
                remote_lease_mod, "list_remote_refs", return_value=refs
            ) as mock_ls2,
            patch.object(
                remote_lease_mod,
                "find_missing_local_commits",
                return_value=set(),
            ),
            patch.object(git_cli_mod, "run_git") as mock_run_git,
            patch.object(
                remote_lease_mod,
                "read_commit_blob",
                return_value=lease_json,
            ) as mock_read2,
        ):
            entries2 = list_remote_leases(tmp_path)
        assert len(entries2) == 3
        assert mock_ls2.call_count == 1
        assert mock_read2.call_count == 3
        mock_run_git.assert_not_called()

    def test_ensure_parent_branch_single_fetch_and_missing_ref_fallback(self):
        import subprocess

        from orchestune.infra.git_cli import ensure_parent_branch

        # Existing remote branch: 1 fetch, 0 ls-remote
        with patch.object(git_cli_mod, "run_git") as mock_git:
            mock_git.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout="", stderr=""
            )
            ensure_parent_branch(129)
        assert mock_git.call_count == 1
        assert mock_git.call_args_list[0].args[0] == [
            "fetch",
            "origin",
            "+refs/heads/parent/issue-129:refs/remotes/origin/parent/issue-129",
        ]

        # Missing remote ref: falls back to creating parent branch
        with patch.object(git_cli_mod, "run_git") as mock_git2:
            mock_git2.side_effect = [
                subprocess.CompletedProcess(
                    args=[],
                    returncode=128,
                    stdout="",
                    stderr="fatal: couldn't find remote ref refs/heads/parent/issue-129",
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout="", stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout="", stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout="", stderr=""
                ),
            ]
            ensure_parent_branch(129)
        assert mock_git2.call_count == 4

        # Network/auth error: does NOT create parent branch
        with patch.object(git_cli_mod, "run_git") as mock_git3:
            mock_git3.return_value = subprocess.CompletedProcess(
                args=[],
                returncode=128,
                stdout="",
                stderr="fatal: unable to access 'https://github.com/...': Could not resolve host",
            )
            ensure_parent_branch(129)
        assert mock_git3.call_count == 1

    def test_backfill_refreshes_distributed_conflicts_and_fails_closed(
        self, tmp_path, fake_forge
    ):
        from datetime import UTC, datetime, timedelta

        from orchestune.claim.lease_contracts import LeaseOperationResult, LeaseOpStatus
        from orchestune.claim.remote_lease import RemoteLeaseEntry, RemoteRefReadError
        from orchestune.dispatch.cycle.action_contracts import LaunchTasksResult
        from orchestune.dispatch.cycle.context import (
            IssuesByStatus,
            _build_cycle_context,
        )
        from orchestune.dispatch.locks import ExternalLockScanResult
        from orchestune.dispatch.phase.scheduling import run_scheduling_phase
        from orchestune.dispatch.scoring import (
            SCHEDULING_MODE_CRITICAL_PATH,
            SchedulingDecision,
            SchedulingResult,
            ScoreComponents,
        )
        from tests.dispatch_test_factories import make_dispatcher_config
        from tests.dispatch_test_support import make_footprint_issue

        i1 = make_footprint_issue(
            1, labels=("status:queued",), subtask_id="t1", footprint=("a.py",)
        )
        i2 = make_footprint_issue(
            2, labels=("status:queued",), subtask_id="t2", footprint=("b.py",)
        )
        i3 = make_footprint_issue(
            3, labels=("status:queued",), subtask_id="t3", footprint=("c.py",)
        )
        config = make_dispatcher_config(
            tmp_path, apply=True, max_concurrent=2, forge=fake_forge
        )
        issues_obj = IssuesByStatus([i1, i2, i3], [], [], [], [], [])

        def _make_ctx():
            rs = RunState(active_worktrees={})
            c = _build_cycle_context(issues_obj, rs, config, preloaded_prs=[])

            def fake_select(cands):
                selected_cands = list(cands[:2])
                selected_ids = {t.issue_number for t in selected_cands}
                decs = [
                    SchedulingDecision(
                        t.issue_number,
                        t.subtask_id,
                        SCHEDULING_MODE_CRITICAL_PATH,
                        1.0 if t.issue_number in selected_ids else 0.0,
                        ScoreComponents(),
                        selected=t.issue_number in selected_ids,
                        reason=""
                        if t.issue_number in selected_ids
                        else "quota-exhausted",
                    )
                    for t in cands
                ]
                return SchedulingResult(
                    selected=selected_cands, decisions=decs, quota_slots_available=2
                )

            def fake_launch(selected, _bases, _cands):
                for t in selected:
                    rs.active_worktrees[f"wt-{t.issue_number}"] = flat_active_worktree(
                        t.issue_number,
                        t.subtask_id,
                        worktree_path=str(tmp_path / f"wt-{t.issue_number}"),
                        declared_footprint=tuple(t.footprint),
                    )
                return LaunchTasksResult(selected)

            c.select_tasks = fake_select  # type: ignore[method-assign]
            c.launch_tasks = fake_launch  # type: ignore[method-assign]
            return c

        now = datetime.now(UTC)
        from orchestune.claim.lease_contracts import RemoteLeaseRecord

        fresh_overlapping_lease = RemoteLeaseEntry(
            ref="refs/orchestune/leases/issue-99",
            commit_sha="a" * 40,
            record=RemoteLeaseRecord(
                schema_version=1,
                issue_number=99,
                parent_issue_number=1,
                owner_kind="dispatch",
                claim_id="other-claim",
                worker_id="w-other",
                footprint=("c.py",),
                shared_contract="none",
                acquired_at=now.isoformat(),
                expires_at=(now + timedelta(minutes=10)).isoformat(),
            ),
        )
        ctx1 = _make_ctx()
        with (
            patch.object(
                phase_scheduling_mod,
                "resolve_dispatch_repo_root",
                return_value=tmp_path,
            ),
            patch.object(phase_scheduling_mod, "has_origin_remote", return_value=True),
            patch.object(
                phase_scheduling_mod,
                "list_remote_leases",
                side_effect=[(), (fresh_overlapping_lease,)],
            ),
            patch.object(
                phase_scheduling_mod,
                "acquire_remote_lease",
                side_effect=[
                    LeaseOperationResult(
                        status=LeaseOpStatus.CONFLICT,
                        ref="refs/orchestune/leases/issue-1",
                        detail="held",
                    ),
                    LeaseOperationResult(
                        status=LeaseOpStatus.ACQUIRED,
                        ref="refs/orchestune/leases/issue-2",
                    ),
                ],
            ),
            patch.object(phase_scheduling_mod, "record_push_leases"),
        ):
            res = run_scheduling_phase(ctx1, ExternalLockScanResult([], []), [])
        assert [t.issue_number for t in res.selected] == [2]
        assert any(
            s.issue_number == 3 and s.reason == "footprint_conflict" for s in res.skips
        )

        # Refresh failure during backfill fails closed (no backfill launch)
        ctx2 = _make_ctx()
        with (
            patch.object(
                phase_scheduling_mod,
                "resolve_dispatch_repo_root",
                return_value=tmp_path,
            ),
            patch.object(phase_scheduling_mod, "has_origin_remote", return_value=True),
            patch.object(
                phase_scheduling_mod,
                "list_remote_leases",
                side_effect=[(), RemoteRefReadError("network down")],
            ),
            patch.object(
                phase_scheduling_mod,
                "acquire_remote_lease",
                side_effect=[
                    LeaseOperationResult(
                        status=LeaseOpStatus.CONFLICT,
                        ref="refs/orchestune/leases/issue-1",
                        detail="held",
                    ),
                    LeaseOperationResult(
                        status=LeaseOpStatus.ACQUIRED,
                        ref="refs/orchestune/leases/issue-2",
                    ),
                ],
            ),
            patch.object(phase_scheduling_mod, "record_push_leases"),
        ):
            res2 = run_scheduling_phase(ctx2, ExternalLockScanResult([], []), [])
        assert [t.issue_number for t in res2.selected] == [2]


@pytest.mark.parametrize("failure", ["missing", "error", "exception", "other_root"])
def test_origin_probe_lifetime(tmp_path, fake_forge, failure):
    from subprocess import CompletedProcess

    from orchestune.dispatch.cycle.context import IssuesByStatus, _build_cycle_context
    from orchestune.dispatch.locks import ExternalLockScanResult
    from tests.dispatch_test_factories import make_dispatcher_config

    (tmp_path / ".git").mkdir()
    other = tmp_path / "other"
    (other / ".git").mkdir(parents=True)
    config = make_dispatcher_config(tmp_path, apply=True, forge=fake_forge)
    state = RunState(active_worktrees={})
    ok = CompletedProcess([], 0, "configured")
    for cycle in range(2):
        adapter = CycleActionAdapter(state, config, now=1)
        ctx = _build_cycle_context(
            IssuesByStatus([], [], [], [], [], []),
            state,
            config,
            actions=adapter,
            preloaded_prs=[],
        )
        adapter.bind_context(ctx)
        root = other if failure == "other_root" and cycle == 0 else tmp_path
        failed = {
            "missing": CompletedProcess([], 0, ""),
            "error": CompletedProcess([], 1, ""),
            "exception": OSError(),
            "other_root": CompletedProcess([], 1, ""),
        }[failure]
        with (
            patch.object(gc, "resolve_dispatch_repo_root", return_value=tmp_path),
            patch.object(
                phase_scheduling_mod, "resolve_dispatch_repo_root", return_value=root
            ),
            patch.object(
                gc, "run_git", side_effect=[failed, ok, ok] if not cycle else [ok, ok]
            ) as git,
            patch.object(gc, "list_remote_leases", return_value=[]) as leases,
            patch.object(gc, "_load_push_leases", return_value={}) as retired,
            patch.object(gc, "_run_gc_reclaim_repair"),
            patch.object(
                phase_scheduling_mod, "list_remote_leases", return_value=[]
            ) as remote,
        ):
            ctx.run_gc(())
            phase_scheduling_mod.run_scheduling_phase(
                ctx, ExternalLockScanResult([], []), []
            )
        assert leases.call_count == retired.call_count == cycle
        if not cycle and root == tmp_path:
            remote.assert_not_called()
        expected = [] if cycle else [(tmp_path, ["remote", "get-url", "origin"])]
        if cycle or root != tmp_path:
            expected.extend(
                [
                    (root, ["remote", "get-url", "origin"]),
                    (root, ["rev-parse", "--git-common-dir"]),
                ]
            )
        assert [(c.kwargs["cwd"], c.args[0]) for c in git.call_args_list] == expected
