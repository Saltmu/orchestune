"""#2273: CycleContext unified cache consistency, Integrator wiring, and AST guard tests."""

from __future__ import annotations

import ast
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from orchestune.consistency.models import (
    ConsistencyScope,
    ObservationCertainty,
    ObservedRepositoryState,
)
from orchestune.consistency.vocabulary import (
    FACT_BRANCH_EXISTS,
    FACT_PULL_REQUEST_NUMBER,
)
from orchestune.dispatch import dispatcher as dispatcher_mod
from orchestune.dispatch import pre_scheduling_integration
from orchestune.dispatch.cycle.cache import CycleCache
from orchestune.dispatch.cycle.context import IssuesByStatus, _build_cycle_context
from orchestune.dispatch.cycle.context_state import RecordStatus
from orchestune.dispatch.cycle.report import CycleReport
from orchestune.dispatch.cycle.run import (
    _DispatchConsistencyAdapter,
    run_pre_integration_cycle,
)
from orchestune.dispatch.rules import CycleContext
from orchestune.integrator import IntegrationContext, IntegratorConfig
from orchestune.integrator.step_preflight import get_cached_child_review_gate_outcome
from orchestune.labels import StatusLabel
from orchestune.ledger.run_state import RunState
from orchestune.models import PrRecord
from orchestune.outcome_record import (
    RESULT_DONE,
    OutcomeLookupResult,
    OutcomeLookupState,
    OutcomeRecord,
    ReviewSummary,
)
from tests.dispatch_test_factories import make_dispatcher_config
from tests.dispatch_test_support import flat_active_worktree
from tests.dispatch_test_support import make_footprint_issue as _make_issue

pytestmark = pytest.mark.integration


def _make_found_outcome(issue_number: int) -> OutcomeLookupResult:
    return OutcomeLookupResult(
        state=OutcomeLookupState.FOUND,
        record=OutcomeRecord(
            result=RESULT_DONE,
            issue=issue_number,
            pr=1000 + issue_number,
            head_sha="deadbeef",
            review=ReviewSummary(verdict="pass"),
        ),
    )


def _make_integration_ctx(
    *, outcome_cache: CycleCache, forge: MagicMock
) -> IntegrationContext:
    cfg = IntegratorConfig(
        parent_issue_number=2265,
        repository_root=Path("."),
        forge=forge,
        outcome_cache=outcome_cache,
    )
    return IntegrationContext(
        config=cfg,
        repository_root=Path("."),
        original_root=Path("."),
        base_branch="origin/parent/issue-2265",
        temp_branch="integration/temp-parent-issue-2265-test",
        outcome_cache=cfg.outcome_cache,
    )


class _MutableCycleContextProxy:
    """Thin proxy over CycleContext allowing dynamic PR/branch updates after adapter init."""

    def __init__(self, inner: CycleContext) -> None:
        self._inner = inner
        self.prs: tuple[PrRecord, ...] = inner.pull_requests()
        self.branch_overrides: dict[int, str] = {}

    def pull_requests(self) -> tuple[PrRecord, ...]:
        return self.prs

    def canonical_branch(self, issue_number: int) -> str | None:
        if issue_number in self.branch_overrides:
            return self.branch_overrides[issue_number]
        return self._inner.canonical_branch(issue_number)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def test_consistency_adapter_fresh_false_reads_live_cycle_context_views(
    tmp_path: Path, fake_forge
) -> None:
    issue_a = _make_issue(
        101,
        labels=(StatusLabel.IN_PROGRESS,),
        footprint=("a.py",),
        subtask_id="task-a",
        parent_number=2265,
    )
    issue_b = _make_issue(
        102,
        labels=(StatusLabel.BLOCKED,),
        footprint=("b.py",),
        subtask_id="task-b",
        depends_on=("task-a",),
        parent_number=2265,
    )
    issues = IssuesByStatus(
        queued=[],
        blocked=[issue_b],
        in_progress=[issue_a],
        done=[],
        not_needed=[],
        locked=[],
    )
    run_state = RunState()
    config = make_dispatcher_config(tmp_path, apply=False, parent_issue_number=2265)
    ctx = _build_cycle_context(issues, run_state, config, preloaded_prs=[])
    proxy = _MutableCycleContextProxy(ctx)

    adapter = _DispatchConsistencyAdapter(
        config,
        run_state,
        issues,
        cast(CycleContext, proxy),
        fresh=False,
    )

    # Mutate CycleContext state & dynamic PR/branch views AFTER adapter creation.
    assert ctx.record_completion(101).status is RecordStatus.APPLIED
    assert (
        ctx.record_transition(
            102,
            expected_labels=(StatusLabel.BLOCKED,),
            verified_labels=(StatusLabel.QUEUED,),
            execution_active=False,
        ).status
        is RecordStatus.APPLIED
    )
    new_pr = PrRecord(
        number=501,
        head_ref="task/issue-101-task-a",
        base_ref="parent/issue-2265",
        title="Task A",
        state="OPEN",
        changed_files=(),
    )
    proxy.prs = (new_pr,)
    proxy.branch_overrides[101] = "task/issue-101-task-a"

    # Before observe(), tasks_by_issue dynamically reads self._ctx.tasks().
    assert StatusLabel.DONE in adapter.tasks_by_issue[101].status_labels
    assert StatusLabel.QUEUED in adapter.tasks_by_issue[102].status_labels

    observed = adapter.observe()

    # Dynamic pull_requests() and canonical_branch() are reflected in observe().
    pr_facts = [
        fact
        for scoped in observed.observations
        if scoped.scope is ConsistencyScope.TASK and scoped.subject_id == "101"
        for fact in scoped.facts
        if fact.name == FACT_PULL_REQUEST_NUMBER
    ]
    assert pr_facts and pr_facts[0].value == 501
    assert adapter._branches_by_issue()[101] == "task/issue-101-task-a"

    # derive() sees consistent post-mutation lifecycle without stale copies.
    desired = adapter.derive(
        ObservedRepositoryState(
            repository_id=observed.repository_id,
            observed_at=datetime.now(UTC),
        )
    )
    assert desired.repository_id == observed.repository_id


def test_single_cycle_record_mutations_gc_integrator_and_adapter_stay_consistent(
    tmp_path: Path, fake_forge
) -> None:
    issue_done = _make_issue(
        201,
        labels=(StatusLabel.IN_PROGRESS,),
        footprint=("done.py",),
        subtask_id="task-done",
        parent_number=2265,
    )
    issue_launch = _make_issue(
        202,
        labels=(StatusLabel.QUEUED,),
        footprint=("launch.py",),
        subtask_id="task-launch",
        parent_number=2265,
    )
    issue_promote = _make_issue(
        203,
        labels=(StatusLabel.BLOCKED,),
        footprint=("promote.py",),
        subtask_id="task-promote",
        depends_on=("task-done",),
        parent_number=2265,
    )
    issues = IssuesByStatus(
        queued=[issue_launch],
        blocked=[issue_promote],
        in_progress=[issue_done],
        done=[],
        not_needed=[],
        locked=[],
    )
    run_state = RunState()
    config = make_dispatcher_config(tmp_path, apply=False, parent_issue_number=2265)
    ctx = _build_cycle_context(issues, run_state, config, preloaded_prs=[])
    adapter = _DispatchConsistencyAdapter(config, run_state, issues, ctx, fresh=False)

    # 1. Pre-populate CycleCache with ABSENT outcome (as GC would before completion)
    #    plus repair task and PR list caches.
    absent = OutcomeLookupResult(state=OutcomeLookupState.ABSENT, record=None)
    ctx.cache.set_outcome_lookup(201, None, absent)
    ctx.cache.set_issue_comments(201, [])
    ctx.cache.set_all_prs(())
    ctx.cache.set_repair_task(201, SimpleNamespace(issue_number=201))
    ctx.cache.set_repair_task(202, SimpleNamespace(issue_number=202))
    ctx.cache.set_repair_task(203, SimpleNamespace(issue_number=203))
    epoch_before = ctx.cache.issue_epoch(201)

    # 2. record_completion invalidates #201 ABSENT outcome, comments, PRs, repair task.
    assert ctx.record_completion(201).status is RecordStatus.APPLIED
    assert ctx.cache.issue_epoch(201) == epoch_before + 1
    assert ctx.cache.get_outcome_lookup(201, None) is None
    assert ctx.cache.get_issue_comments(201) is None
    assert ctx.cache.get_all_prs() is None
    assert ctx.cache.get_repair_task(201) is None

    # 3. record_launch & record_transition invalidate their respective repair caches.
    active_launch = flat_active_worktree(
        issue_number=202,
        branch="task/issue-202-task-launch",
        worktree_path=str(tmp_path / "wt-202"),
        declared_footprint=("launch.py",),
        pid=99999,
        launch_phase="launched",
    )
    assert ctx.record_launch(active_launch).status is RecordStatus.APPLIED
    assert ctx.cache.get_repair_task(202) is None

    assert (
        ctx.record_transition(
            203,
            expected_labels=(StatusLabel.BLOCKED,),
            verified_labels=(StatusLabel.QUEUED,),
            execution_active=False,
        ).status
        is RecordStatus.APPLIED
    )
    assert ctx.cache.get_repair_task(203) is None

    # 4. Integrator preflight sharing ctx.cache sees cache miss (not stale ABSENT),
    #    fetches fresh FOUND outcome once, and caches it for reuse.
    found = _make_found_outcome(201)
    fetcher = MagicMock(return_value=found)
    int_ctx = _make_integration_ctx(outcome_cache=ctx.cache, forge=MagicMock())
    first_outcome = get_cached_child_review_gate_outcome(
        int_ctx, 201, fetch_outcome=fetcher
    )
    second_outcome = get_cached_child_review_gate_outcome(
        int_ctx, 201, fetch_outcome=fetcher
    )
    assert first_outcome is found
    assert second_outcome is found
    assert fetcher.call_count == 1

    # 5. Consistency adapter (fresh=False) reads live ctx.tasks() and derives
    #    consistent post-mutation completion evidence without stale copies.
    assert StatusLabel.DONE in adapter.tasks_by_issue[201].status_labels
    assert StatusLabel.IN_PROGRESS in adapter.tasks_by_issue[202].status_labels
    assert StatusLabel.QUEUED in adapter.tasks_by_issue[203].status_labels
    observed = adapter.observe()
    desired = adapter.derive(observed)
    assert ctx.is_completion_confirmed(201)
    assert desired.repository_id == observed.repository_id


def test_pre_integration_cycle_attaches_cache_and_dispatcher_forwards_to_integrator(
    tmp_path: Path, fake_forge, monkeypatch
) -> None:
    config = make_dispatcher_config(tmp_path, apply=True, parent_issue_number=2265)
    pre_report = run_pre_integration_cycle(config)
    assert isinstance(pre_report.outcome_cache, CycleCache)

    captured_kwargs: list[dict] = []

    def fake_steps(cfg, semantic_review_enabled, auth_error=None, **kwargs):
        captured_kwargs.append(dict(kwargs))
        return []

    monkeypatch.setattr(
        dispatcher_mod, "run_pre_integration_cycle", lambda _cfg: pre_report
    )
    monkeypatch.setattr(
        pre_scheduling_integration, "_pre_scheduling_integration_steps", fake_steps
    )
    monkeypatch.setattr(
        dispatcher_mod,
        "_run_scheduling_cycle_stage",
        lambda *_a, **_kw: (pre_report, None, False),
    )
    monkeypatch.setattr(
        dispatcher_mod, "_run_post_cycle_phases", lambda *_a, **_kw: ([], False)
    )
    monkeypatch.setattr(
        dispatcher_mod, "_decide_semantic_review_enabled", lambda: False
    )

    dispatcher_mod._run_dispatcher_apply(
        config,
        lock_session=None,
        skip_auth_check=True,
        prev_cycle_idle=False,
    )

    assert len(captured_kwargs) == 1
    assert captured_kwargs[0].get("outcome_cache") is pre_report.outcome_cache


def test_dispatcher_omits_outcome_cache_kwarg_when_pre_report_has_none(
    tmp_path: Path, fake_forge, monkeypatch
) -> None:
    config = make_dispatcher_config(tmp_path, apply=True, parent_issue_number=2265)
    stub_report = CycleReport([], 0, {}, [], [], [], True)
    assert stub_report.outcome_cache is None

    captured_kwargs: list[dict] = []

    def fake_steps(cfg, semantic_review_enabled, auth_error=None, **kwargs):
        captured_kwargs.append(dict(kwargs))
        return []

    monkeypatch.setattr(
        dispatcher_mod, "run_pre_integration_cycle", lambda _cfg: stub_report
    )
    monkeypatch.setattr(
        pre_scheduling_integration, "_pre_scheduling_integration_steps", fake_steps
    )
    monkeypatch.setattr(
        dispatcher_mod,
        "_run_scheduling_cycle_stage",
        lambda *_a, **_kw: (stub_report, None, False),
    )
    monkeypatch.setattr(
        dispatcher_mod, "_run_post_cycle_phases", lambda *_a, **_kw: ([], False)
    )
    monkeypatch.setattr(
        dispatcher_mod, "_decide_semantic_review_enabled", lambda: False
    )

    dispatcher_mod._run_dispatcher_apply(
        config,
        lock_session=None,
        skip_auth_check=True,
        prev_cycle_idle=False,
    )

    assert captured_kwargs == [{}]


def test_dispatch_global_mutable_cache_ast_guard_detects_new_caches() -> None:
    from tests.test_architecture import _dispatch_global_mutable_caches

    synthetic_source = """
from collections import OrderedDict, defaultdict

_MAX_CACHE_ITEMS = 128
_NEW_DICT_CACHE = {}
_ANNOTATED_CACHE: dict[int, str] = {}
_ORDERED_CACHE = OrderedDict()
_DEFAULT_CACHE = defaultdict(list)
_DICT_CALL_CACHE = dict()
_LOOKUP_TABLE = {}
"""
    trees = {
        "orchestune.dispatch.sample_mod": ast.parse(synthetic_source),
        "orchestune.integrator.other_mod": ast.parse("_OTHER_CACHE = {}"),
    }
    found = _dispatch_global_mutable_caches(trees)
    assert found == {
        ("dispatch.sample_mod", "_NEW_DICT_CACHE"),
        ("dispatch.sample_mod", "_ANNOTATED_CACHE"),
        ("dispatch.sample_mod", "_ORDERED_CACHE"),
        ("dispatch.sample_mod", "_DEFAULT_CACHE"),
        ("dispatch.sample_mod", "_DICT_CALL_CACHE"),
    }


def _branch_exists_facts(
    observed: ObservedRepositoryState,
) -> dict[str, tuple[Any, ObservationCertainty]]:
    result: dict[str, tuple[Any, ObservationCertainty]] = {}
    for scoped in observed.observations:
        if scoped.scope is not ConsistencyScope.TASK or scoped.subject_id is None:
            continue
        for fact in scoped.facts:
            if fact.name == FACT_BRANCH_EXISTS:
                result[scoped.subject_id] = (fact.value, fact.certainty)
    return result


def test_consistency_adapter_batches_branches_present_and_reuses_cache(
    tmp_path: Path, fake_forge
) -> None:
    class _BatchForge:
        def __init__(self, inner: Any) -> None:
            self._inner = inner
            self.batch_calls: list[tuple[str, ...]] = []
            self.single_calls: list[str] = []

        def branches_present(self, names: Any) -> dict[str, bool | None]:
            batch = tuple(names)
            self.batch_calls.append(batch)
            return {name: name.endswith("task-a") for name in batch}

        def branch_exists(self, branch: str) -> bool:
            self.single_calls.append(branch)
            return branch.endswith("task-a")

        def list_open_prs(self, **_kw: Any) -> list[PrRecord]:
            return [pr_b]

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    batch_forge = _BatchForge(fake_forge)
    issue_a = _make_issue(
        301,
        labels=(StatusLabel.IN_PROGRESS,),
        footprint=("a.py",),
        subtask_id="task-a",
        parent_number=2265,
    )
    issue_b = _make_issue(
        302,
        labels=(StatusLabel.QUEUED,),
        footprint=("b.py",),
        subtask_id="task-b",
        parent_number=2265,
    )
    issues = IssuesByStatus(
        queued=[issue_b],
        blocked=[],
        in_progress=[issue_a],
        done=[],
        not_needed=[],
        locked=[],
    )
    run_state = RunState(
        active_worktrees={
            "wt-301": flat_active_worktree(
                issue_number=301,
                branch="task/issue-301-task-a",
                worktree_path="wt-301",
                declared_footprint=("a.py",),
            )
        }
    )
    config = make_dispatcher_config(
        tmp_path, apply=False, parent_issue_number=2265, forge=batch_forge
    )
    pr_b = PrRecord(
        number=602,
        head_ref="task/issue-302-task-b",
        base_ref="parent/issue-2265",
        title="Task B",
        state="OPEN",
        changed_files=(),
    )
    ctx = _build_cycle_context(
        issues, run_state, cast(Any, config), preloaded_prs=[pr_b]
    )

    cached_adapter = _DispatchConsistencyAdapter(
        cast(Any, config), run_state, issues, ctx, fresh=False
    )
    obs1 = cached_adapter.observe()
    facts1 = _branch_exists_facts(obs1)
    assert facts1["301"] == (True, ObservationCertainty.KNOWN)
    assert facts1["302"] == (False, ObservationCertainty.KNOWN)
    assert len(batch_forge.batch_calls) == 1
    assert set(batch_forge.batch_calls[0]) == {
        "task/issue-301-task-a",
        "task/issue-302-task-b",
    }
    assert batch_forge.single_calls == []

    # Second observe() on fresh=False hits CycleCache with zero extra API calls
    obs2 = cached_adapter.observe()
    assert _branch_exists_facts(obs2) == facts1
    assert len(batch_forge.batch_calls) == 1

    # Partial cache miss only fetches the uncached branch
    ctx.cache.invalidate_branch_presence("task/issue-302-task-b")
    cached_adapter.observe()
    assert len(batch_forge.batch_calls) == 2
    assert batch_forge.batch_calls[1] == ("task/issue-302-task-b",)

    # fresh=True always batches all branches and writes back to CycleCache
    fresh_adapter = _DispatchConsistencyAdapter(
        cast(Any, config),
        run_state,
        issues,
        ctx,
        fresh=True,
        fetch_issues=lambda _cfg: issues,
    )
    ctx.cache.invalidate_branch_presence()
    fresh_adapter.observe()
    assert len(batch_forge.batch_calls) == 3
    assert set(batch_forge.batch_calls[2]) == {
        "task/issue-301-task-a",
        "task/issue-302-task-b",
    }
    assert ctx.cache.get_branch_presence("task/issue-301-task-a") is True
    assert ctx.cache.get_branch_presence("task/issue-302-task-b") is False


def test_consistency_adapter_fallback_and_indeterminate_unknown(
    tmp_path: Path, fake_forge
) -> None:
    issue_a = _make_issue(
        401,
        labels=(StatusLabel.IN_PROGRESS,),
        footprint=("a.py",),
        subtask_id="task-a",
        parent_number=2265,
    )
    issues = IssuesByStatus(
        queued=[], blocked=[], in_progress=[issue_a], done=[], not_needed=[], locked=[]
    )
    run_state = RunState(
        active_worktrees={
            "wt-401": flat_active_worktree(
                issue_number=401,
                branch="task/issue-401-task-a",
                worktree_path="wt-401",
                declared_footprint=("a.py",),
            )
        }
    )

    # 1. MagicMock without explicit branches_present falls back to branch_exists
    mock_forge = MagicMock()
    mock_forge.branch_exists.return_value = True
    config_mock = make_dispatcher_config(
        tmp_path, apply=False, parent_issue_number=2265, forge=mock_forge
    )
    ctx_mock = _build_cycle_context(
        issues, run_state, cast(Any, config_mock), preloaded_prs=[]
    )
    adapter_mock = _DispatchConsistencyAdapter(
        cast(Any, config_mock), run_state, issues, ctx_mock, fresh=False
    )
    obs_mock = adapter_mock.observe()
    assert _branch_exists_facts(obs_mock)["401"] == (True, ObservationCertainty.KNOWN)
    assert mock_forge.branches_present.call_count == 0
    assert mock_forge.branch_exists.call_count == 1

    # 2. Explicit branches_present returning None produces UNKNOWN (never False) and is not cached
    class _IndeterminateForge:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def branches_present(self, names: Any) -> dict[str, bool | None]:
            return {name: None for name in names}

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    ind_forge = _IndeterminateForge(fake_forge)
    config_ind = make_dispatcher_config(
        tmp_path, apply=False, parent_issue_number=2265, forge=ind_forge
    )
    ctx_ind = _build_cycle_context(
        issues, run_state, cast(Any, config_ind), preloaded_prs=[]
    )
    adapter_ind = _DispatchConsistencyAdapter(
        cast(Any, config_ind), run_state, issues, ctx_ind, fresh=False
    )
    obs_ind = adapter_ind.observe()
    assert _branch_exists_facts(obs_ind)["401"] == (None, ObservationCertainty.UNKNOWN)
    assert ctx_ind.cache.get_branch_presence("task/issue-401-task-a") is None

    # 3. Explicit branches_present raising an exception produces UNKNOWN (never False)
    class _RaisingBatchForge:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def branches_present(self, names: Any) -> dict[str, bool | None]:
            raise RuntimeError("graphql unavailable")

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    raising_forge = _RaisingBatchForge(fake_forge)
    config_err = make_dispatcher_config(
        tmp_path, apply=False, parent_issue_number=2265, forge=raising_forge
    )
    ctx_err = _build_cycle_context(
        issues, run_state, cast(Any, config_err), preloaded_prs=[]
    )
    adapter_err = _DispatchConsistencyAdapter(
        cast(Any, config_err), run_state, issues, ctx_err, fresh=False
    )
    obs_err = adapter_err.observe()
    assert _branch_exists_facts(obs_err)["401"] == (None, ObservationCertainty.UNKNOWN)
    assert ctx_err.cache.get_branch_presence("task/issue-401-task-a") is None
