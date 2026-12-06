"""Tests for #2230: launch batching, dag_ignore_patterns admission, local cycle isolation, and banded MWIS."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from subprocess import CompletedProcess
from unittest.mock import MagicMock, patch

import pytest

from orchestune.claim.contracts import ClaimOutcome, ClaimStage, ReservationKind
from orchestune.claim.distributed_footprint import (
    ActiveOccupancy,
    DistributedOccupancySnapshot,
    OccupancySource,
    find_distributed_conflicts,
)
from orchestune.claim.ownership import assess_claim_conflicts
from orchestune.dag.models import ConflictEdge, ConflictGraph, SubTask
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.critical_path import compute_precedence_ranks
from orchestune.dispatch.execution_profiles import ExecutionSelection
from orchestune.dispatch.filters import _filter_candidates_for_forced_serial
from orchestune.dispatch.launch import service as launch_service
from orchestune.dispatch.launch.service import (
    TaskLaunchPlan,
    _apply_task_launches,
    _decide_duplicate_candidates,
    _is_pr_duplicate_update,
)
from orchestune.dispatch.phase import scheduling as scheduling_phase
from orchestune.dispatch.phase.scheduling import _filter_distributed_conflicts
from orchestune.dispatch.scoring import (
    _MWIS_MAX_BAND_CANDIDATES,
    BOUNDED_SCORE_SPAN,
    REASON_CONFLICT,
    select_tasks_with_decisions,
)
from orchestune.dispatch.worktree import LaunchResult
from orchestune.issue_parsing import PARENT_MARKER
from orchestune.ledger.run_state import CompletedWorktree, RunState
from orchestune.models import IssueRecord, PrRecord
from tests.dispatch_test_support import make_test_active_worktree as _active
from tests.dispatch_test_support import make_test_cycle_context as _cycle_context
from tests.dispatch_test_support import make_test_task as _task
from tests.dispatch_test_support import stub_label_actor_permission


@pytest.fixture(autouse=True)
def _stub_label_actor_permission_by_default(fake_forge):
    stub_label_actor_permission(fake_forge)


class TestIgnorePatternsAndLaunchBatching:
    """#2230: dag_ignore_patterns統一適用・強排他維持・launchバッチ最適化。"""

    def test_ordinary_dispatch_active_ignores_dag_ignore_patterns_only_overlap(self):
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
        patterns = (re.compile(r"(^|/)package\.json$"),)
        candidate = _task(
            issue_number=11, subtask_id="task-y", footprint=("package.json",)
        )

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

        cand_empty = _task(issue_number=3, subtask_id="t3", footprint=())
        assert find_distributed_conflicts(
            cand_empty,
            snap_pkg,
            candidate_owner_kind="dispatch",
            ignore_patterns=patterns,
        ) == (occ_pkg,)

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

    def test_claim_admission_applies_dag_ignore_patterns_for_ordinary_active(
        self, tmp_path
    ):
        patterns = (re.compile(r"(^|/)package\.json$"),)
        config = DispatcherConfig(
            parent_issue_number=1,
            run_state_path=tmp_path / "run_state.json",
            events_log_path=tmp_path / "events.jsonl",
            forge=MagicMock(),
            dag_ignore_patterns=patterns,
        )
        active = _active(
            issue_number=10,
            declared_footprint=("package.json",),
            forced_serial=False,
            owner_kind="dispatch",
        )
        reservation = _active(
            issue_number=11,
            declared_footprint=("package.json",),
            forced_serial=False,
            owner_kind="dispatch",
        )
        t10 = _task(issue_number=10, subtask_id="t10", footprint=("package.json",))
        t11 = _task(issue_number=11, subtask_id="t11", footprint=("package.json",))
        view = _cycle_context(tasks_by_issue={10: t10, 11: t11}, config=config)

        assessment = assess_claim_conflicts(
            reservation, RunState(active_worktrees={"10": active}), view
        )
        assert assessment.conflict is None

        # Strong exclusion (forced_serial=True) still blocks even on ignored path
        forced = _active(
            issue_number=10,
            declared_footprint=("package.json",),
            forced_serial=True,
            owner_kind="dispatch",
        )
        forced_assessment = assess_claim_conflicts(
            reservation, RunState(active_worktrees={"10": forced}), view
        )
        assert forced_assessment.conflict is not None

    def test_batch_launch_cost_model_reservation_label_and_save_optimizations(
        self, tmp_path
    ):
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
        assert mock_save.call_count == 3

    def test_batch_launch_releases_only_uncommitted_and_saves_on_unknown(
        self, tmp_path
    ):
        forge = MagicMock()
        parent_issue = IssueRecord(
            number=1,
            title="Parent",
            body=f"{PARENT_MARKER}\n",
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
                return None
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
        assert forge.get_issue.call_count == 2
        assert forge.update_issue_body.call_count == 2
        assert mock_save.call_count == 3

    def test_is_pr_duplicate_update_and_batch_ls_remote(self):
        from orchestune.dispatch.launch import state as launch_state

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

        with patch.object(launch_state, "run_git") as mock_git:
            assert _is_pr_duplicate_update(pr_with_sha, t10, [cw1]) is False
            assert mock_git.call_count == 0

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
            launch_state,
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

        with patch.object(
            launch_state,
            "run_git",
            side_effect=RuntimeError("git error"),
        ):
            decisions_err = _decide_duplicate_candidates([t10, t11], ctx, [cw1, cw2])
            assert all(d.is_duplicate for d in decisions_err)

    def test_batch_launch_idempotent_commit_per_task_on_durable_double_commit(
        self, tmp_path
    ):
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
                commit()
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


class TestLocalCycleAndBandedMwis:
    """#2230: 局所閉路時の独立サブグラフランク維持と同一帯MWIS最適化。"""

    def test_local_cycle_preserves_independent_subgraph_ranks(self):
        def _st(sid: str, deps: tuple[str, ...] = ()) -> SubTask:
            return SubTask(
                id=sid,
                description="",
                footprint=(),
                symbols=(),
                risk=False,
                risk_reasons=(),
                depends_on=deps,
            )

        subtasks = (
            _st("A", ("B", "U")),
            _st("B", ("A",)),
            _st("U"),
            _st("X"),
            _st("Y", ("X",)),
            _st("Z", ("Y",)),
        )
        ranks = compute_precedence_ranks(subtasks)
        assert {"A", "B", "U"} <= ranks.tainted_nodes
        assert {"X", "Y", "Z"}.isdisjoint(ranks.tainted_nodes)
        for node in ("A", "B", "U"):
            assert ranks.bottom_level_of(node) == 0.0
            assert ranks.is_bottom_level_exact(node) is False
        assert ranks.bottom_level_of("X") == 3.0
        assert ranks.bottom_level_of("Y") == 2.0
        assert ranks.bottom_level_of("Z") == 1.0
        assert ranks.downstream_count("X") == 2
        assert ranks.downstream_count("Y") == 1
        assert ranks.downstream_count("Z") == 0
        for node in ("X", "Y", "Z"):
            assert ranks.is_bottom_level_exact(node) is True

        now = 1_700_000_000.0
        t_u = _task(1, subtask_id="U", created_at="2026-01-01T00:00:00+00:00")
        t_a = _task(
            2,
            subtask_id="A",
            depends_on=("B", "U"),
            created_at="2026-01-01T00:00:00+00:00",
        )
        t_b = _task(
            3,
            subtask_id="B",
            depends_on=("A",),
            created_at="2026-01-01T00:00:00+00:00",
        )
        t_x = _task(4, subtask_id="X", created_at="2026-01-01T00:00:00+00:00")
        t_z_leaf = _task(
            5,
            subtask_id="Z",
            depends_on=("Y",),
            created_at="2026-01-01T00:00:00+00:00",
        )
        t_y = _task(
            6,
            subtask_id="Y",
            depends_on=("X",),
            created_at="2026-01-01T00:00:00+00:00",
        )

        res = select_tasks_with_decisions(
            [t_z_leaf, t_x],
            RunState(),
            now=now,
            max_concurrent=1,
            max_launches_per_window=1,
            window_seconds=3600,
            known_tasks=[t_u, t_a, t_b, t_x, t_y, t_z_leaf],
            derived_inputs=subtasks,
        )
        assert [t.subtask_id for t in res.selected] == ["X"]

    def test_mwis_selects_higher_total_weight_independent_pair_within_same_band(self):
        now = 1_700_000_000.0
        t_a = _task(
            1,
            subtask_id="task-a",
            priority="medium",
            created_at="2026-01-01T00:00:00+00:00",
        )
        t_b = _task(
            2,
            subtask_id="task-b",
            priority="medium",
            created_at="2026-01-01T00:12:00+00:00",
        )
        t_c = _task(
            3,
            subtask_id="task-c",
            priority="medium",
            created_at="2026-01-01T00:18:00+00:00",
        )
        conflicts = ConflictGraph(
            (
                ConflictEdge(
                    "task-a", "task-b", reason="footprint", resources=("f1.py",)
                ),
                ConflictEdge(
                    "task-a", "task-c", reason="footprint", resources=("f2.py",)
                ),
            )
        )

        res = select_tasks_with_decisions(
            [t_a, t_b, t_c],
            RunState(),
            now=now,
            max_concurrent=2,
            max_launches_per_window=2,
            window_seconds=3600,
            conflict_graph=conflicts,
        )
        assert [t.subtask_id for t in res.selected] == ["task-b", "task-c"]
        by_id = {d.subtask_id: d for d in res.decisions}
        assert by_id["task-a"].reason == REASON_CONFLICT

    def test_priority_hierarchy_and_starvation_not_inverted_by_mwis(self):
        t_high = _task(1, subtask_id="t-high", priority="high")
        t_med1 = _task(2, subtask_id="t-med1", priority="medium")
        t_med2 = _task(3, subtask_id="t-med2", priority="medium")
        conflicts = ConflictGraph(
            (
                ConflictEdge(
                    "t-high", "t-med1", reason="footprint", resources=("a.py",)
                ),
                ConflictEdge(
                    "t-high", "t-med2", reason="footprint", resources=("b.py",)
                ),
            )
        )
        res_prio = select_tasks_with_decisions(
            [t_high, t_med1, t_med2],
            RunState(),
            now=1_700_000_000.0,
            max_concurrent=2,
            max_launches_per_window=2,
            window_seconds=3600,
            conflict_graph=conflicts,
        )
        assert [t.subtask_id for t in res_prio.selected] == ["t-high"]

        starving_wait = int((BOUNDED_SCORE_SPAN + 1.0) * 3600)
        now = 1_700_000_000.0
        old_iso = datetime.fromtimestamp(now - starving_wait, tz=UTC).isoformat()
        new_iso = datetime.fromtimestamp(now - 60, tz=UTC).isoformat()
        t_starving = _task(
            10, subtask_id="t-starve", priority="low", created_at=old_iso
        )
        t_h1 = _task(11, subtask_id="t-h1", priority="high", created_at=new_iso)
        t_h2 = _task(12, subtask_id="t-h2", priority="high", created_at=new_iso)
        starve_conflicts = ConflictGraph(
            (
                ConflictEdge(
                    "t-starve", "t-h1", reason="footprint", resources=("x.py",)
                ),
                ConflictEdge(
                    "t-starve", "t-h2", reason="footprint", resources=("y.py",)
                ),
            )
        )
        res_starve = select_tasks_with_decisions(
            [t_starving, t_h1, t_h2],
            RunState(),
            now=now,
            max_concurrent=2,
            max_launches_per_window=2,
            window_seconds=3600,
            conflict_graph=starve_conflicts,
        )
        assert [t.subtask_id for t in res_starve.selected] == ["t-starve"]

    def test_mwis_falls_back_to_greedy_when_band_exceeds_max_candidates(self):
        tasks = [
            _task(
                i,
                subtask_id=f"t-{i}",
                priority="medium",
                created_at=f"2026-01-01T00:{i:02d}:00+00:00",
            )
            for i in range(1, _MWIS_MAX_BAND_CANDIDATES + 2)
        ]
        conflicts = ConflictGraph(
            (
                ConflictEdge("t-1", "t-2", reason="footprint", resources=("a.py",)),
                ConflictEdge("t-1", "t-3", reason="footprint", resources=("b.py",)),
            )
        )
        res = select_tasks_with_decisions(
            tasks,
            RunState(),
            now=1_700_000_000.0,
            max_concurrent=2,
            max_launches_per_window=2,
            window_seconds=3600,
            conflict_graph=conflicts,
        )
        assert [t.subtask_id for t in res.selected] == ["t-1", "t-4"]

    def test_starvation_eligible_bands_preserve_unbounded_aging_order(self):
        now = 1_700_000_000.0
        low_iso = datetime.fromtimestamp(now - 100 * 3600, tz=UTC).isoformat()
        high_iso = datetime.fromtimestamp(now - 10 * 3600, tz=UTC).isoformat()
        t_low = _task(1, subtask_id="t-low", priority="low", created_at=low_iso)
        t_high = _task(2, subtask_id="t-high", priority="high", created_at=high_iso)
        res = select_tasks_with_decisions(
            [t_high, t_low],
            RunState(),
            now=now,
            max_concurrent=1,
            max_launches_per_window=1,
            window_seconds=3600,
        )
        assert [t.subtask_id for t in res.selected] == ["t-low"]
