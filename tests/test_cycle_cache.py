"""Unit tests for L0 cycle cache contracts, L2 CycleCache, and _CycleState hooks (#2269)."""

from __future__ import annotations

import ast
from pathlib import Path

from orchestune.cycle_cache_contracts import (
    CacheDomain,
    CycleCachePort,
    OutcomeCachePort,
)
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.cache import CycleCache
from orchestune.dispatch.cycle.context_state import RecordStatus, _CycleState
from orchestune.dispatch.rules import CycleContext, _RuleExecutionContext
from orchestune.labels import StatusLabel
from orchestune.ledger.run_state import RunState
from orchestune.models import IssueRecord, PrRecord
from orchestune.outcome_record import (
    OutcomeLookupResult,
    OutcomeLookupState,
    OutcomeRecord,
)
from tests.dispatch_cycle_context_test_support import _active, _task

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _issue(
    issue_number: int, labels: tuple[str, ...] = (StatusLabel.QUEUED,)
) -> IssueRecord:
    return IssueRecord(
        number=issue_number,
        title=f"issue {issue_number}",
        body="",
        labels=labels,
        created_at="2026-01-01T00:00:00Z",
    )


def _pr(number: int) -> PrRecord:
    return PrRecord(
        number=number,
        head_ref=f"task/issue-{number}",
        changed_files=(),
    )


def _outcome_found(issue_number: int) -> OutcomeLookupResult:
    return OutcomeLookupResult(
        state=OutcomeLookupState.FOUND,
        record=OutcomeRecord(
            issue=issue_number,
            result="done",
            completion_id="comp-1",
        ),
    )


class TestCycleCacheCore:
    def test_cache_domains_and_ports_exist(self) -> None:
        assert set(CacheDomain) == {
            CacheDomain.ISSUE_COMMENTS,
            CacheDomain.OUTCOME_LOOKUP,
            CacheDomain.ALL_PRS,
            CacheDomain.REPAIR_TASK,
            CacheDomain.DISTRIBUTED_CONFLICTS,
            CacheDomain.BRANCH_RESOLUTION,
            CacheDomain.BRANCH_PRESENCE,
            CacheDomain.SUB_ISSUE_LABELS,
        }
        cache = CycleCache()
        # Structural typing check via isinstance is not used unless @runtime_checkable,
        # so verify required methods exist and work.
        port: CycleCachePort = cache
        outcome_port: OutcomeCachePort = cache
        assert port is cache
        assert outcome_port is cache

    def test_outcome_lookup_unknown_never_cached(self) -> None:
        cache = CycleCache()
        unknown = OutcomeLookupResult(state=OutcomeLookupState.UNKNOWN)
        cache.set_outcome_lookup(10, None, unknown)
        assert cache.get_outcome_lookup(10, None) is None

    def test_outcome_lookup_absent_epoch_invalidation_and_found_preserved(self) -> None:
        cache = CycleCache()
        absent = OutcomeLookupResult(state=OutcomeLookupState.ABSENT)
        found = _outcome_found(20)
        cache.set_outcome_lookup(10, None, absent)
        cache.set_outcome_lookup(20, 100.0, found)
        cache.set_issue_comments(10, [{"id": 1}])
        cache.set_issue_comments(20, [{"id": 2}])

        assert cache.get_outcome_lookup(10, None) == absent
        assert cache.get_outcome_lookup(20, 100.0) == found
        assert cache.issue_epoch(10) == 0

        cache.notify_execution_exited(10)
        assert cache.issue_epoch(10) == 1
        assert cache.get_outcome_lookup(10, None) is None
        assert cache.get_issue_comments(10) is None

        # FOUND for issue 20 is preserved across notify_execution_exited(20)
        cache.notify_execution_exited(20)
        assert cache.issue_epoch(20) == 1
        assert cache.get_outcome_lookup(20, 100.0) == found
        assert cache.get_issue_comments(20) is None

    def test_repair_task_individual_and_bulk(self) -> None:
        cache = CycleCache()
        t1, t2 = _task(1), _task(2)
        assert cache.get_all_repair_tasks() is None
        cache.set_repair_task(1, t1)
        assert cache.get_repair_task(1) == t1
        assert cache.get_all_repair_tasks() is None

        cache.set_all_repair_tasks({1: t1, 2: t2})
        assert cache.get_all_repair_tasks() == {1: t1, 2: t2}
        assert cache.get_repair_task(2) == t2

        # Replacing full snapshot removes excluded issues from individual lookup
        cache.set_all_repair_tasks({2: t2})
        assert cache.get_repair_task(1) is None
        assert cache.get_repair_task(2) == t2

        # Invalidating a single issue invalidates bulk snapshot while preserving unaffected entries
        cache.set_all_repair_tasks({1: t1, 2: t2})
        cache.on_record_applied("launch", 1)
        assert cache.get_all_repair_tasks() is None
        assert cache.get_repair_task(1) is None
        assert cache.get_repair_task(2) == t2

        cache.clear_repair_tasks()
        assert cache.get_all_repair_tasks() is None
        assert cache.get_repair_task(1) is None

    def test_notify_forge_write_invalidation(self) -> None:
        cache = CycleCache()
        cache.set_repair_task(1, _task(1))
        cache.set_issue_comments(1, [{"id": 1}])
        cache.set_all_prs([_pr(10)])
        cache.set_branch_resolution("task/issue-1", "resolved")

        cache.notify_forge_write(issue_number=1, pr_changed=True, branch="task/issue-1")
        assert cache.issue_epoch(1) == 1
        assert cache.get_repair_task(1) is None
        assert cache.get_issue_comments(1) is None
        assert cache.get_all_prs() is None
        assert cache.get_branch_resolution("task/issue-1") is None

    def test_on_record_applied_invalidation_matrix(self) -> None:
        cache = CycleCache()
        t1, t2 = _task(1), _task(2)

        # 1. completion
        cache.set_issue_comments(1, [{"id": 1}])
        cache.set_outcome_lookup(1, None, _outcome_found(1))
        cache.set_repair_task(1, t1)
        cache.set_repair_task(2, t2)
        cache.set_all_prs([_pr(1)])
        cache.set_distributed_conflicts({"conflict": True})
        cache.set_sub_issue_labels({1: ("status:queued",)})

        cache.on_record_applied("completion", 1)
        assert cache.issue_epoch(1) == 1
        assert cache.get_issue_comments(1) is None
        assert cache.get_outcome_lookup(1, None) is None
        assert cache.get_repair_task(1) is None
        assert cache.get_repair_task(2) == t2
        assert cache.get_all_prs() is None
        assert cache.get_distributed_conflicts() is None
        assert cache.get_sub_issue_labels() is None

        # 2. launch
        cache.set_repair_task(1, t1)
        cache.set_all_prs([_pr(1)])
        cache.set_distributed_conflicts({"conflict": True})
        cache.set_branch_resolution(1, "task/issue-1")
        cache.set_sub_issue_labels({1: ("status:queued",)})

        cache.on_record_applied("launch", 1)
        assert cache.get_repair_task(1) is None
        assert cache.get_all_prs() == (_pr(1),)
        assert cache.get_distributed_conflicts() is None
        assert cache.get_branch_resolution(1) is None
        assert cache.get_sub_issue_labels() is None

        # 3. transition (non-terminal)
        cache.set_repair_task(1, t1)
        cache.set_distributed_conflicts({"conflict": True})
        cache.set_sub_issue_labels({1: ("status:queued",)})

        cache.on_record_applied("transition", 1, terminal=False)
        assert cache.get_repair_task(1) is None
        assert cache.get_distributed_conflicts() == {"conflict": True}
        assert cache.get_sub_issue_labels() is None

        # 4. transition (terminal=True)
        cache.set_repair_task(1, t1)
        cache.set_sub_issue_labels({1: ("status:done",)})
        cache.on_record_applied("transition", 1, terminal=True)
        assert cache.get_repair_task(1) is None
        assert cache.get_distributed_conflicts() is None
        assert cache.get_sub_issue_labels() is None

    def test_branch_presence_cache_and_invalidation(self) -> None:
        cache = CycleCache()
        assert cache.get_branch_presence("task/issue-1") is None

        cache.set_branch_presence("task/issue-1", True)
        assert cache.get_branch_presence("task/issue-1") is True

        # set_branch_presences ignores None (indeterminate) values
        cache.set_branch_presences(
            {"task/issue-2": False, "task/issue-3": None, "task/issue-4": True}
        )
        assert cache.get_branch_presence("task/issue-2") is False
        assert cache.get_branch_presence("task/issue-3") is None
        assert cache.get_branch_presence("task/issue-4") is True

        # Single-branch invalidation & notify_forge_write(branch=...)
        cache.invalidate_branch_presence("task/issue-2")
        assert cache.get_branch_presence("task/issue-2") is None
        assert cache.get_branch_presence("task/issue-1") is True

        cache.notify_forge_write(branch="task/issue-1")
        assert cache.get_branch_presence("task/issue-1") is None
        assert cache.get_branch_presence("task/issue-4") is True

        # on_record_applied("launch" / "completion") clears branch presence cache
        cache.on_record_applied("launch", 4)
        assert cache.get_branch_presence("task/issue-4") is None

        cache.set_branch_presence("task/issue-5", True)
        cache.on_record_applied("completion", 5)
        assert cache.get_branch_presence("task/issue-5") is None

        cache.set_branch_presence("task/issue-6", False)
        cache.invalidate_branch_presence()
        assert cache.get_branch_presence("task/issue-6") is None


class TestCycleStateAutoInvalidation:
    def test_record_completion_applied_vs_noop_vs_conflict(self) -> None:
        state = _CycleState(
            tasks_by_issue={
                1: _task(1),
                2: _task(2, status_labels=(StatusLabel.DONE,)),
            },
            issue_records_by_number={
                1: _issue(1),
                2: _issue(2, (StatusLabel.DONE,)),
            },
        )
        state.cache.set_issue_comments(1, [{"id": 1}])
        state.cache.set_all_prs([_pr(1)])
        state.cache.set_distributed_conflicts({"c": 1})

        # CONFLICT (unknown issue) -> no invalidation
        res_conflict = state.record_completion(999)
        assert res_conflict.status is RecordStatus.CONFLICT
        assert state.cache.get_issue_comments(1) == [{"id": 1}]
        assert state.cache.get_all_prs() == (_pr(1),)

        # NOOP (already done) -> no invalidation
        state.cache.set_issue_comments(2, [{"id": 2}])
        res_noop = state.record_completion(2)
        assert res_noop.status is RecordStatus.NOOP
        assert state.cache.get_issue_comments(2) == [{"id": 2}]
        assert state.cache.get_all_prs() == (_pr(1),)

        # APPLIED -> invalidates completion domains
        res_applied = state.record_completion(1)
        assert res_applied.status is RecordStatus.APPLIED
        assert state.cache.issue_epoch(1) == 1
        assert state.cache.get_issue_comments(1) is None
        assert state.cache.get_all_prs() is None
        assert state.cache.get_distributed_conflicts() is None

    def test_record_launch_applied_vs_noop_vs_conflict(self) -> None:
        active = _active(1)
        state = _CycleState(
            tasks_by_issue={1: _task(1)},
            issue_records_by_number={1: _issue(1)},
        )
        state.cache.set_repair_task(1, _task(1))
        state.cache.set_distributed_conflicts({"c": 1})
        state.cache.set_branch_resolution(1, "task/issue-1")

        # CONFLICT (unknown issue) -> no invalidation
        res_conflict = state.record_launch(_active(999))
        assert res_conflict.status is RecordStatus.CONFLICT
        assert state.cache.get_repair_task(1) is not None

        # APPLIED -> invalidates launch domains
        res_applied = state.record_launch(active)
        assert res_applied.status is RecordStatus.APPLIED
        assert state.cache.get_repair_task(1) is None
        assert state.cache.get_distributed_conflicts() is None
        assert state.cache.get_branch_resolution(1) is None

        # NOOP (same active launch) -> no invalidation
        state.cache.set_repair_task(1, _task(1))
        state.cache.set_distributed_conflicts({"c": 1})
        res_noop = state.record_launch(active)
        assert res_noop.status is RecordStatus.NOOP
        assert state.cache.get_repair_task(1) is not None
        assert state.cache.get_distributed_conflicts() == {"c": 1}

    def test_record_transition_applied_vs_noop_vs_conflict(self) -> None:
        state = _CycleState(
            tasks_by_issue={1: _task(1)},
            issue_records_by_number={1: _issue(1)},
        )
        state.cache.set_repair_task(1, _task(1))
        state.cache.set_distributed_conflicts({"c": 1})
        state.cache.set_sub_issue_labels({1: (StatusLabel.QUEUED,)})

        # NOOP -> no invalidation
        res_noop = state.record_transition(
            1,
            expected_labels=(StatusLabel.QUEUED,),
            verified_labels=(StatusLabel.QUEUED,),
            execution_active=False,
        )
        assert res_noop.status is RecordStatus.NOOP
        assert state.cache.get_repair_task(1) is not None
        assert state.cache.get_sub_issue_labels() is not None

        # CONFLICT (stale observation) -> no invalidation
        res_conflict = state.record_transition(
            1,
            expected_labels=(StatusLabel.BLOCKED,),
            verified_labels=(StatusLabel.BLOCKED,),
            execution_active=False,
        )
        assert res_conflict.status is RecordStatus.CONFLICT
        assert state.cache.get_repair_task(1) is not None

        # APPLIED (non-terminal) -> invalidates REPAIR_TASK & SUB_ISSUE_LABELS, keeps DISTRIBUTED_CONFLICTS
        res_applied = state.record_transition(
            1,
            expected_labels=(StatusLabel.QUEUED,),
            verified_labels=(StatusLabel.BLOCKED,),
            execution_active=False,
        )
        assert res_applied.status is RecordStatus.APPLIED
        assert state.cache.get_repair_task(1) is None
        assert state.cache.get_sub_issue_labels() is None
        assert state.cache.get_distributed_conflicts() == {"c": 1}

    def test_rule_execution_context_and_minimal_fake_compat(
        self, tmp_path: Path, fake_forge: object
    ) -> None:
        config = DispatcherConfig(
            parent_issue_number=2265,
            events_log_path=tmp_path / "events.jsonl",
            forge=fake_forge,  # type: ignore[arg-type]
        )
        ctx = CycleContext(
            RunState(),
            tasks_by_issue={1: _task(1)},
            issue_records_by_number={1: _issue(1)},
        )
        rule_ctx = _RuleExecutionContext(
            run_state=RunState(),
            queries=ctx,
            config=config,
        )
        assert rule_ctx.cache is ctx.cache
        ctx.cache.set_issue_comments(1, [{"id": 1}])
        rule_ctx.notify_execution_exited(1)
        assert ctx.cache.get_issue_comments(1) is None

        ctx.cache.set_all_prs([_pr(1)])
        rule_ctx.notify_forge_write(pr_changed=True)
        assert ctx.cache.get_all_prs() is None

        # Minimal fake without cache / notify_* attributes must not crash
        class _MinimalFakeQueries:
            pass

        fake_rule_ctx = _RuleExecutionContext(
            run_state=RunState(),
            queries=_MinimalFakeQueries(),  # type: ignore[arg-type]
            config=config,
        )
        assert fake_rule_ctx.cache is None
        fake_rule_ctx.notify_execution_exited(1)
        fake_rule_ctx.notify_forge_write(issue_number=1, pr_changed=True, branch="b")

    def test_no_external_io_imports_in_cache_modules(self) -> None:
        forbidden_prefixes = (
            "orchestune.forge",
            "orchestune.infra.git_cli",
            "subprocess",
        )
        for rel in (
            "orchestune/cycle_cache_contracts.py",
            "orchestune/dispatch/cycle/cache.py",
        ):
            tree = ast.parse((_REPO_ROOT / rel).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert not alias.name.startswith(forbidden_prefixes), alias.name
                elif isinstance(node, ast.ImportFrom) and node.module:
                    assert not node.module.startswith(forbidden_prefixes), node.module
