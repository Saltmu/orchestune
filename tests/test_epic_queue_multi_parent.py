"""TDD tests for C8b single-Dispatcher multi-EPIC allocation (#2624)."""

from __future__ import annotations

import io
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from orchestune.dispatch.config.multi_epic import (
    MULTI_EPIC_MODE_PARALLEL,
    MultiEpicCapabilities,
    SharedMultiEpicState,
)
from orchestune.dispatch.loop import (
    CycleExecutionOutcome,
    DispatchLoopExitCode,
    DispatchLoopOptions,
    LoopStopReason,
    _LoopRuntime,
    run_dispatch_loop,
)
from orchestune.dispatch.queue import (
    QueueRuntime,
    run_auto_epic_queue,
    run_explicit_epic_queue,
)
from orchestune.dispatch.queue_contracts import (
    AllocationHistoryEntry,
    BudgetOverrunRecord,
    MultiEpicSchedulerState,
    ParentRuntimeState,
    SafePauseEvidence,
    SharedBudgetSnapshot,
    load_scheduler_state,
    reconcile_scheduler_state,
    save_scheduler_state,
    select_next_epic_for_allocation,
)
from orchestune.issue_parsing import ChildDiscoveryResult
from orchestune.models import IssueRecord
from tests.test_epic_queue import (
    _AutoDiscoveryFakeForge,
    _base_config,
    _FakeForge,
    _FakeLockSession,
)

_PARENT_BODY = "<!-- orchestune:decomposition-plan-parent -->\n"


def _epic(
    number: int, priority: str = "medium", labels: tuple[str, ...] = ()
) -> IssueRecord:
    return IssueRecord(
        number=number,
        title=f"[EPIC] Parent {number}",
        body=_PARENT_BODY,
        state="OPEN",
        labels=(f"priority:{priority}", *labels),
        blocked_by=(),
        created_at="2026-12-27T00:00:00Z",
    )


def _all_ready_caps() -> MultiEpicCapabilities:
    return MultiEpicCapabilities(
        c6a_supported=True,
        c6b_ready=True,
        c7_ready=True,
        c8b_ready=True,
        legacy_paths_excluded=True,
        existing_state_reconciled=True,
    )


def _parallel_shared_state(
    *,
    max_active_epics: int = 2,
    max_concurrent: int = 2,
    config_generation: int = 1,
    caps: MultiEpicCapabilities | None = None,
) -> SharedMultiEpicState:
    return SharedMultiEpicState(
        repository="Saltmu/orchestune",
        target_branch="main",
        mode=MULTI_EPIC_MODE_PARALLEL,
        reservation_protocol_generation=1,
        config_generation=config_generation,
        max_active_epics=max_active_epics,
        max_concurrent=max_concurrent,
        max_launches_per_window=10,
        window_seconds=7200,
        stale_read_gate="required",
        capabilities=caps if caps is not None else _all_ready_caps(),
    )


def test_round_robin_bounded_fairness_survives_restart(tmp_path: Path) -> None:
    """Fixed clock, equal-tier A/B/C, 1 slot: recreated state selects each once in 3."""
    state_path = tmp_path / "scheduler.json"
    candidates = [_epic(10), _epic(20), _epic(30)]
    budget = SharedBudgetSnapshot(max_active_epics=3, max_concurrent=3)

    picked: list[int | None] = []
    for _ in range(3):
        state = load_scheduler_state(state_path)
        choice = select_next_epic_for_allocation(
            candidates,
            resolve_blocker_state=lambda _n: "CLOSED",
            state=state,
            free_slots=1,
            budget=budget,
        )
        assert choice.selected_parent is not None
        assert choice.opportunity_id is not None
        picked.append(choice.selected_parent)
        entry = AllocationHistoryEntry(
            opportunity_id=choice.opportunity_id,
            parent_issue_number=choice.selected_parent,
            tier_key=choice.tier_key or "",
            reason=choice.reason,
            launch_status="launched",
            participation_generation=state.participation_generation,
            candidate_set=choice.candidate_set,
            recorded_at="2026-12-27T00:00:00Z",
        )
        next_state = replace(
            state,
            tier_cursors=tuple(sorted(choice.next_cursors.items())),
            opportunity_counter=choice.opportunity_id,
            allocation_history=(*state.allocation_history, entry),
        )
        save_scheduler_state(state_path, next_state)

    assert picked == [10, 20, 30]
    reloaded = load_scheduler_state(state_path)
    assert reloaded.opportunity_counter == 3
    assert len(reloaded.allocation_history) == 3


def test_skipped_opportunity_does_not_advance_cursor() -> None:
    candidates = [_epic(10), _epic(20)]
    cursors = {"1:-2.0": 10}
    state = MultiEpicSchedulerState(
        tier_cursors=tuple(cursors.items()), opportunity_counter=5
    )

    no_slot = select_next_epic_for_allocation(
        candidates,
        resolve_blocker_state=lambda _n: "CLOSED",
        state=state,
        free_slots=0,
    )
    assert no_slot.selected_parent is None
    assert no_slot.reason == "no_free_slots"
    assert no_slot.next_cursors == cursors
    assert no_slot.opportunity_id is None

    no_budget = select_next_epic_for_allocation(
        candidates,
        resolve_blocker_state=lambda _n: "CLOSED",
        state=state,
        free_slots=1,
        budget=SharedBudgetSnapshot(
            max_active_epics=2, max_concurrent=2, remaining_cycles=0
        ),
    )
    assert no_budget.selected_parent is None
    assert no_budget.reason == "cycle_budget_exhausted"
    assert no_budget.next_cursors == cursors
    assert no_budget.opportunity_id is None


def test_falls_back_to_parent_b_when_parent_a_has_no_runnable_child() -> None:
    candidates = [_epic(10), _epic(20)]
    choice = select_next_epic_for_allocation(
        candidates,
        resolve_blocker_state=lambda _n: "CLOSED",
        in_progress_parents={10},
        state=MultiEpicSchedulerState(active_parents=(10,)),
        unavailable_parents={10},
        free_slots=1,
        budget=SharedBudgetSnapshot(max_active_epics=2, max_concurrent=2),
    )
    assert choice.selected_parent == 20


def test_max_active_epics_caps_new_parents_but_allows_active_parent() -> None:
    candidates = [_epic(10), _epic(20), _epic(30)]
    budget = SharedBudgetSnapshot(max_active_epics=2, max_concurrent=3)

    capped = select_next_epic_for_allocation(
        candidates,
        resolve_blocker_state=lambda _n: "CLOSED",
        state=MultiEpicSchedulerState(active_parents=(10, 20)),
        unavailable_parents={10, 20},
        free_slots=1,
        budget=budget,
    )
    assert capped.selected_parent is None
    assert capped.reason == "max_active_epics_reached"

    reuse = select_next_epic_for_allocation(
        candidates,
        resolve_blocker_state=lambda _n: "CLOSED",
        state=MultiEpicSchedulerState(active_parents=(10, 20)),
        unavailable_parents={10},
        free_slots=1,
        budget=budget,
    )
    assert reuse.selected_parent == 20


def test_explicit_only_never_expands_outside_specified_parents() -> None:
    candidates = [_epic(10, priority="high"), _epic(20, priority="low")]
    choice = select_next_epic_for_allocation(
        candidates,
        resolve_blocker_state=lambda _n: "CLOSED",
        explicit_only_parents={20},
        free_slots=1,
        budget=SharedBudgetSnapshot(max_active_epics=2, max_concurrent=2),
    )
    assert choice.selected_parent == 20


def test_unknown_token_usage_fails_closed() -> None:
    budget = SharedBudgetSnapshot(
        max_active_epics=2,
        max_concurrent=2,
        token_budget=1000,
        tokens_consumed=None,
    )
    allowed, reason = budget.can_allocate_worker()
    assert not allowed
    assert reason == "token_usage_unknown"

    exhausted = SharedBudgetSnapshot(
        max_active_epics=2,
        max_concurrent=2,
        token_budget=1000,
        tokens_consumed=700,
        tokens_reserved=300,
    )
    allowed2, reason2 = exhausted.can_allocate_worker()
    assert not allowed2
    assert reason2 == "token_budget_exhausted"


def test_safe_pause_requires_all_five_conditions() -> None:
    hold_only = SafePauseEvidence(
        stop_and_generation_bumped=False,
        no_active_or_pending_workers=True,
        completions_and_releases_reconciled=True,
        pending_publish_checked=True,
        evidence_preserved=True,
    )
    ok, missing = hold_only.can_safely_pause()
    assert not ok
    assert "stop_and_generation_bumped" in missing

    complete = SafePauseEvidence(
        stop_and_generation_bumped=True,
        no_active_or_pending_workers=True,
        completions_and_releases_reconciled=True,
        pending_publish_checked=True,
        evidence_preserved=True,
    )
    ok2, missing2 = complete.can_safely_pause()
    assert ok2
    assert missing2 == ()


def test_scheduler_state_persistence_and_restart_reconciliation(tmp_path: Path) -> None:
    state_path = tmp_path / "scheduler.json"
    state = MultiEpicSchedulerState(
        participation_generation=2,
        active_parents=(10,),
        paused_parents=(20,),
        completed_parents=(30,),
        parent_states=((10, ParentRuntimeState.RUNNING.value),),
        tier_cursors=(("0:-2.0", 10),),
        opportunity_counter=4,
        cycles_consumed=7,
        consumed_cycle_ids=("c-1", "c-2"),
        tokens_consumed=500,
        budget_overruns=(
            BudgetOverrunRecord(
                budget_kind="token",
                overrun_amount=42,
                observed_at="2026-12-27T00:01:00Z",
                worker_id="w-1",
                remaining_at_launch=100,
                stopped_at="2026-12-27T00:01:05Z",
            ),
        ),
        allocation_history=(
            AllocationHistoryEntry(
                opportunity_id=4,
                parent_issue_number=10,
                tier_key="0:-2.0",
                reason="round_robin",
                reservation_id="res-unknown",
                launch_status="unknown",
                participation_generation=2,
                candidate_set=(10, 20),
                recorded_at="2026-12-27T00:00:50Z",
            ),
        ),
    )
    save_scheduler_state(state_path, state)
    loaded = load_scheduler_state(state_path)
    assert loaded == state

    unknown_entries = reconcile_scheduler_state(loaded)
    assert [e.reservation_id for e in unknown_entries] == ["res-unknown"]


def test_queue_stops_on_generation_mismatch_or_capability_loss_on_recheck(
    tmp_path: Path,
) -> None:
    shared_v1 = _parallel_shared_state(config_generation=1)
    shared_v2 = _parallel_shared_state(config_generation=2)
    calls = 0

    def get_shared() -> SharedMultiEpicState:
        nonlocal calls
        calls += 1
        return shared_v1 if calls == 1 else shared_v2

    cfg = replace(
        _base_config(
            tmp_path, (101, 102), {101: "OPEN", 102: "OPEN"}, dispatch_remote_lock="off"
        ),
        max_active_epics=2,
        max_concurrent=2,
        max_launches_per_window=10,
        window_seconds=7200,
        stale_read_gate="required",
        semantic_review_mode="required",
    )
    err = io.StringIO()
    code = run_explicit_epic_queue(
        cfg,
        loop_options=DispatchLoopOptions(max_cycles=1),
        run_cycle=lambda _c: CycleExecutionOutcome(0),
        cwd=tmp_path,
        runtime=QueueRuntime(
            stderr=err,
            shared_state=shared_v1,
            capabilities=shared_v1.capabilities,
            local_config_generation=1,
            get_shared_state=get_shared,
        ),
    )
    assert code == int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)
    assert "generation" in err.getvalue().lower()


def test_queue_capability_fetch_failure_stops_new_allocation(tmp_path: Path) -> None:
    shared = _parallel_shared_state(config_generation=1)

    def broken_caps() -> MultiEpicCapabilities | None:
        raise RuntimeError("capability probe failed")

    cfg = replace(
        _base_config(tmp_path, (101,), {101: "OPEN"}, dispatch_remote_lock="off"),
        max_active_epics=2,
        max_concurrent=2,
        max_launches_per_window=10,
        window_seconds=7200,
        stale_read_gate="required",
        semantic_review_mode="required",
    )
    err = io.StringIO()
    code = run_auto_epic_queue(
        cfg,
        loop_options=DispatchLoopOptions(max_cycles=1),
        run_cycle=lambda _c: CycleExecutionOutcome(0),
        cwd=tmp_path,
        runtime=QueueRuntime(
            stderr=err,
            shared_state=shared,
            capabilities=shared.capabilities,
            local_config_generation=1,
            get_capabilities=broken_caps,
            list_in_progress_parents=lambda _: (),
        ),
    )
    assert code == int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)
    assert "capability" in err.getvalue().lower()


def test_queue_unmanaged_serial_stays_compatible(tmp_path: Path) -> None:
    cfg = replace(
        _base_config(tmp_path, (101,), {101: "OPEN"}, dispatch_remote_lock="off"),
        max_active_epics=1,
    )
    seen: list[int] = []

    def fake_cycle(c):
        seen.append(c.parent_issue_number)
        return CycleExecutionOutcome(0)

    code = run_explicit_epic_queue(
        cfg,
        loop_options=None,
        run_cycle=fake_cycle,
        cwd=tmp_path,
        runtime=QueueRuntime(stderr=io.StringIO()),
    )
    assert code == 0
    assert seen == [101]


def test_loop_before_cycle_guard_stops_new_cycle(tmp_path: Path) -> None:
    forge = _AutoDiscoveryFakeForge(labeled_epics=[])
    cfg = replace(
        _base_config(tmp_path, (101,), {101: "OPEN"}, dispatch_remote_lock="off"),
        forge=forge,  # type: ignore[arg-type]
        parent_issue_number=101,
    )
    called = False

    def fake_cycle(_c):
        nonlocal called
        called = True
        return CycleExecutionOutcome(0)

    err = io.StringIO()
    rt = _LoopRuntime(
        stderr=err,
        find_children_by_parent=lambda _f, _p: ChildDiscoveryResult(
            issues=[_epic(102)], metadata_search_supported=True
        ),
        before_cycle_guard=lambda: LoopStopReason.LIMIT_REACHED,
    )
    code = run_dispatch_loop(
        cfg,
        DispatchLoopOptions(max_cycles=3),
        run_cycle=fake_cycle,
        runtime=rt,
    )
    assert code == int(DispatchLoopExitCode.LIMIT_REACHED), err.getvalue()
    assert not called


def test_recheck_multi_epic_rejects_none_probe_for_previously_managed_state(
    tmp_path: Path,
) -> None:
    shared = _parallel_shared_state(config_generation=1)
    cfg = replace(
        _base_config(tmp_path, (101,), {101: "OPEN"}, dispatch_remote_lock="off"),
        max_active_epics=1,
        max_concurrent=2,
        max_launches_per_window=10,
        window_seconds=7200,
        stale_read_gate="required",
        semantic_review_mode="required",
    )
    err_shared = io.StringIO()
    code_shared = run_explicit_epic_queue(
        cfg,
        loop_options=None,
        run_cycle=lambda _c: CycleExecutionOutcome(0),
        cwd=tmp_path,
        runtime=QueueRuntime(
            stderr=err_shared,
            shared_state=shared,
            capabilities=shared.capabilities,
            local_config_generation=1,
            get_shared_state=lambda: None,
        ),
    )
    assert code_shared == int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)
    assert "unavailable" in err_shared.getvalue().lower()

    err_caps = io.StringIO()
    code_caps = run_explicit_epic_queue(
        cfg,
        loop_options=None,
        run_cycle=lambda _c: CycleExecutionOutcome(0),
        cwd=tmp_path,
        runtime=QueueRuntime(
            stderr=err_caps,
            shared_state=shared,
            capabilities=shared.capabilities,
            local_config_generation=1,
            get_capabilities=lambda: None,
        ),
    )
    assert code_caps == int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)
    assert "unavailable" in err_caps.getvalue().lower()


def test_recheck_multi_epic_validates_refreshed_shared_state_capabilities(
    tmp_path: Path,
) -> None:
    ready_shared = _parallel_shared_state(config_generation=1, caps=_all_ready_caps())
    revoked_caps = replace(_all_ready_caps(), c7_ready=False)
    revoked_shared = _parallel_shared_state(config_generation=1, caps=revoked_caps)
    calls = 0

    def get_shared() -> SharedMultiEpicState:
        nonlocal calls
        calls += 1
        return ready_shared if calls == 1 else revoked_shared

    cfg = replace(
        _base_config(tmp_path, (101,), {101: "OPEN"}, dispatch_remote_lock="off"),
        max_active_epics=2,
        max_concurrent=2,
        max_launches_per_window=10,
        window_seconds=7200,
        stale_read_gate="required",
        semantic_review_mode="required",
    )
    err = io.StringIO()
    code = run_explicit_epic_queue(
        cfg,
        loop_options=None,
        run_cycle=lambda _c: CycleExecutionOutcome(0),
        cwd=tmp_path,
        runtime=QueueRuntime(
            stderr=err,
            shared_state=ready_shared,
            capabilities=ready_shared.capabilities,
            local_config_generation=1,
            get_shared_state=get_shared,
        ),
    )
    assert code == int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)
    assert "c7" in err.getvalue().lower()


def test_queue_rechecks_shared_state_before_every_cycle_and_preserves_caller_guard(
    tmp_path: Path,
) -> None:
    ready_shared = _parallel_shared_state(config_generation=1, caps=_all_ready_caps())
    revoked_shared = _parallel_shared_state(
        config_generation=1, caps=replace(_all_ready_caps(), c7_ready=False)
    )
    shared_calls = 0
    caller_guard_calls = 0

    def get_shared() -> SharedMultiEpicState:
        nonlocal shared_calls
        shared_calls += 1
        return ready_shared if shared_calls <= 2 else revoked_shared

    def caller_guard() -> LoopStopReason | None:
        nonlocal caller_guard_calls
        caller_guard_calls += 1
        return None

    cfg = replace(
        _base_config(tmp_path, (101,), {101: "OPEN"}, dispatch_remote_lock="off"),
        max_active_epics=2,
        max_concurrent=2,
        max_launches_per_window=10,
        window_seconds=7200,
        stale_read_gate="required",
        semantic_review_mode="required",
    )
    cycle_called = False

    def fake_cycle(_c):
        nonlocal cycle_called
        cycle_called = True
        return CycleExecutionOutcome(0)

    loop_rt = _LoopRuntime(
        stderr=io.StringIO(),
        find_children_by_parent=lambda _f, _p: ChildDiscoveryResult(
            issues=[_epic(102)], metadata_search_supported=True
        ),
        before_cycle_guard=caller_guard,
    )
    code = run_explicit_epic_queue(
        cfg,
        loop_options=DispatchLoopOptions(max_cycles=2),
        run_cycle=fake_cycle,
        cwd=tmp_path,
        runtime=QueueRuntime(
            stderr=io.StringIO(),
            shared_state=ready_shared,
            capabilities=ready_shared.capabilities,
            local_config_generation=1,
            get_shared_state=get_shared,
            loop_runtime=loop_rt,
        ),
    )
    assert code == int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)
    assert caller_guard_calls == 1
    assert not cycle_called


def test_queue_applies_effective_config_from_cycle_recheck(tmp_path: Path) -> None:
    parallel = _parallel_shared_state(config_generation=1, caps=_all_ready_caps())
    calls = 0

    def get_shared() -> SharedMultiEpicState | None:
        nonlocal calls
        calls += 1
        return None if calls <= 2 else parallel

    cfg = replace(
        _base_config(tmp_path, (101,), {101: "OPEN"}, dispatch_remote_lock="off"),
        max_active_epics=1,
        max_concurrent=2,
        max_launches_per_window=10,
        window_seconds=7200,
        stale_read_gate="advisory",
        semantic_review_mode="required",
    )
    seen: list[tuple[str, int]] = []

    def fake_cycle(epic_cfg):
        seen.append((epic_cfg.stale_read_gate, epic_cfg.window_seconds))
        return CycleExecutionOutcome(0)

    loop_rt = _LoopRuntime(
        stderr=io.StringIO(),
        find_children_by_parent=lambda _f, _p: ChildDiscoveryResult(
            issues=[_epic(102)], metadata_search_supported=True
        ),
    )
    err = io.StringIO()
    code = run_explicit_epic_queue(
        cfg,
        loop_options=DispatchLoopOptions(max_cycles=1),
        run_cycle=fake_cycle,
        cwd=tmp_path,
        runtime=QueueRuntime(
            stderr=err,
            local_config_generation=1,
            get_shared_state=get_shared,
            loop_runtime=loop_rt,
        ),
    )
    assert code == int(DispatchLoopExitCode.LIMIT_REACHED), err.getvalue()
    assert seen == [("required", 7200)]


def test_queue_preserves_refreshed_shared_state_across_parent_switches(
    tmp_path: Path,
) -> None:
    parallel = _parallel_shared_state(config_generation=1, caps=_all_ready_caps())
    calls = 0

    def get_shared() -> SharedMultiEpicState | None:
        nonlocal calls
        calls += 1
        # 1-2: startup checks (None -> unmanaged serial)
        # 3: parent 101 first cycle check (adopts parallel)
        # 4+: parent 102 check (returns None -> must fail closed!)
        if calls <= 2:
            return None
        if calls == 3:
            return parallel
        return None

    cfg = replace(
        _base_config(
            tmp_path, (101, 102), {101: "OPEN", 102: "OPEN"}, dispatch_remote_lock="off"
        ),
        max_active_epics=1,
        max_concurrent=2,
        max_launches_per_window=10,
        window_seconds=7200,
        stale_read_gate="advisory",
        semantic_review_mode="required",
    )
    seen: list[tuple[int, str]] = []

    def fake_cycle(epic_cfg):
        seen.append((epic_cfg.parent_issue_number, epic_cfg.stale_read_gate))
        return CycleExecutionOutcome(0)

    def fake_children(_f, _p: int) -> ChildDiscoveryResult:
        return ChildDiscoveryResult(issues=[_epic(201)], metadata_search_supported=True)

    loop_rt = _LoopRuntime(
        stderr=io.StringIO(),
        find_children_by_parent=fake_children,
    )
    # Use parent_completed check via fake _run_one_epic_in_loop? Instead run two epics directly
    from orchestune.dispatch.queue import _QueueContext, _run_one_epic_in_loop
    from orchestune.infra.cli_output import make_output

    err = io.StringIO()
    ctx = _QueueContext(
        config=cfg,
        queue_lock=None,
        run_cycle=fake_cycle,
        cwd=tmp_path,
        rt=QueueRuntime(
            stderr=err,
            local_config_generation=1,
            get_shared_state=get_shared,
            loop_runtime=loop_rt,
        ),
        output=make_output(err),
        started=0.0,
    )
    # Simulate startup checks
    calls = 2
    code1, _, _ = _run_one_epic_in_loop(
        ctx, DispatchLoopOptions(max_cycles=1), 101, 60, 2
    )
    assert code1 == int(DispatchLoopExitCode.LIMIT_REACHED)
    assert seen == [(101, "required")]
    assert ctx.rt.shared_state is parallel
    assert ctx.config.stale_read_gate == "required"

    # Switch to parent 102: getter now returns None -> must fail closed!
    code2, _, _ = _run_one_epic_in_loop(
        ctx, DispatchLoopOptions(max_cycles=1), 102, 60, 1
    )
    assert code2 == int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)
    assert seen == [(101, "required")]
    assert "unavailable" in err.getvalue().lower()


def test_recheck_pins_observed_shared_generation_when_local_unset(
    tmp_path: Path,
) -> None:
    shared_v1 = _parallel_shared_state(config_generation=1)
    shared_v2 = _parallel_shared_state(config_generation=2)
    cfg = replace(
        _base_config(tmp_path, (101,), {101: "OPEN"}, dispatch_remote_lock="off"),
        max_active_epics=2,
        max_concurrent=2,
        max_launches_per_window=10,
        window_seconds=7200,
        stale_read_gate="required",
        semantic_review_mode="required",
    )
    err = io.StringIO()
    code = run_explicit_epic_queue(
        cfg,
        loop_options=None,
        run_cycle=lambda _c: CycleExecutionOutcome(0),
        cwd=tmp_path,
        runtime=QueueRuntime(
            stderr=err,
            shared_state=shared_v1,
            capabilities=shared_v1.capabilities,
            local_config_generation=None,
            get_shared_state=lambda: shared_v2,
        ),
    )
    assert code == int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)
    assert "generation" in err.getvalue().lower()


def test_recheck_requires_capabilities_when_adopting_newly_discovered_shared_state(
    tmp_path: Path,
) -> None:
    parallel = _parallel_shared_state(config_generation=1, caps=_all_ready_caps())
    shared_calls = 0

    def get_shared() -> SharedMultiEpicState | None:
        nonlocal shared_calls
        shared_calls += 1
        return None if shared_calls <= 2 else parallel

    cfg = replace(
        _base_config(tmp_path, (101,), {101: "OPEN"}, dispatch_remote_lock="off"),
        max_active_epics=1,
        max_concurrent=2,
        max_launches_per_window=10,
        window_seconds=7200,
        stale_read_gate="advisory",
        semantic_review_mode="required",
    )
    cycle_called = False

    def fake_cycle(_c):
        nonlocal cycle_called
        cycle_called = True
        return CycleExecutionOutcome(0)

    loop_rt = _LoopRuntime(
        stderr=io.StringIO(),
        find_children_by_parent=lambda _f, _p: ChildDiscoveryResult(
            issues=[_epic(102)], metadata_search_supported=True
        ),
    )
    err = io.StringIO()
    code = run_explicit_epic_queue(
        cfg,
        loop_options=DispatchLoopOptions(max_cycles=1),
        run_cycle=fake_cycle,
        cwd=tmp_path,
        runtime=QueueRuntime(
            stderr=err,
            local_config_generation=1,
            get_shared_state=get_shared,
            get_capabilities=lambda: None,
            loop_runtime=loop_rt,
        ),
    )
    assert code == int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)
    assert "capability" in err.getvalue().lower()
    assert "unavailable" in err.getvalue().lower()
    assert not cycle_called


def test_single_shot_explicit_queue_rechecks_shared_state_after_discovery(
    tmp_path: Path,
) -> None:
    ready_shared = _parallel_shared_state(config_generation=1, caps=_all_ready_caps())
    revoked_shared = _parallel_shared_state(
        config_generation=1, caps=replace(_all_ready_caps(), c7_ready=False)
    )
    current_shared = ready_shared

    class _RevokingForge(_FakeForge):
        def get_issue_state(self, issue_number: int | str) -> str:
            nonlocal current_shared
            current_shared = revoked_shared
            return super().get_issue_state(issue_number)

    parent_lock = _FakeLockSession(use_remote=True)
    cfg = replace(
        _base_config(tmp_path, (101,), {101: "OPEN"}, dispatch_remote_lock="off"),
        forge=_RevokingForge({101: "OPEN"}),  # type: ignore[arg-type]
        max_active_epics=2,
        max_concurrent=2,
        max_launches_per_window=10,
        window_seconds=7200,
        stale_read_gate="required",
        semantic_review_mode="required",
    )
    cycle_called = False

    def fake_cycle(_c):
        nonlocal cycle_called
        cycle_called = True
        return CycleExecutionOutcome(0)

    err = io.StringIO()
    code = run_explicit_epic_queue(
        cfg,
        loop_options=None,
        run_cycle=fake_cycle,
        cwd=tmp_path,
        runtime=QueueRuntime(
            stderr=err,
            shared_state=ready_shared,
            capabilities=ready_shared.capabilities,
            local_config_generation=1,
            get_shared_state=lambda: current_shared,
            open_parent_lock=cast(Any, lambda _cfg, _p, _cwd: parent_lock),
        ),
    )
    assert code == int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)
    assert "c7" in err.getvalue().lower()
    assert not cycle_called
    assert parent_lock.released


def test_single_shot_auto_queue_rechecks_shared_state_after_discovery(
    tmp_path: Path,
) -> None:
    shared_v1 = _parallel_shared_state(config_generation=1, caps=_all_ready_caps())
    shared_v2 = _parallel_shared_state(config_generation=2, caps=_all_ready_caps())
    current_shared = shared_v1

    def list_in_progress(_root: Path) -> tuple[int, ...]:
        nonlocal current_shared
        current_shared = shared_v2
        return ()

    forge = _AutoDiscoveryFakeForge(labeled_epics=[_epic(101)])
    cfg = replace(
        _base_config(tmp_path, (101,), {101: "OPEN"}, dispatch_remote_lock="off"),
        forge=forge,  # type: ignore[arg-type]
        max_active_epics=2,
        max_concurrent=2,
        max_launches_per_window=10,
        window_seconds=7200,
        stale_read_gate="required",
        semantic_review_mode="required",
    )
    cycle_called = False

    def fake_cycle(_c):
        nonlocal cycle_called
        cycle_called = True
        return CycleExecutionOutcome(0)

    err = io.StringIO()
    code = run_auto_epic_queue(
        cfg,
        loop_options=None,
        run_cycle=fake_cycle,
        cwd=tmp_path,
        runtime=QueueRuntime(
            stderr=err,
            shared_state=shared_v1,
            capabilities=shared_v1.capabilities,
            local_config_generation=1,
            get_shared_state=lambda: current_shared,
            list_in_progress_parents=list_in_progress,
        ),
    )
    assert code == int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)
    assert "generation" in err.getvalue().lower()
    assert not cycle_called


def test_single_shot_queue_applies_effective_config_from_pre_cycle_recheck(
    tmp_path: Path,
) -> None:
    parallel = _parallel_shared_state(config_generation=1, caps=_all_ready_caps())
    calls = 0

    def get_shared() -> SharedMultiEpicState | None:
        nonlocal calls
        calls += 1
        return None if calls <= 2 else parallel

    cfg = replace(
        _base_config(tmp_path, (101,), {101: "OPEN"}, dispatch_remote_lock="off"),
        max_active_epics=1,
        max_concurrent=2,
        max_launches_per_window=10,
        window_seconds=7200,
        stale_read_gate="advisory",
        semantic_review_mode="required",
    )
    seen: list[tuple[str, int]] = []

    def fake_cycle(epic_cfg):
        seen.append((epic_cfg.stale_read_gate, epic_cfg.window_seconds))
        return CycleExecutionOutcome(0)

    err = io.StringIO()
    code = run_explicit_epic_queue(
        cfg,
        loop_options=None,
        run_cycle=fake_cycle,
        cwd=tmp_path,
        runtime=QueueRuntime(
            stderr=err,
            local_config_generation=1,
            get_shared_state=get_shared,
        ),
    )
    assert code == 0, err.getvalue()
    assert seen == [("required", 7200)]


def test_select_next_epic_for_allocation_respects_budget_ok_flag() -> None:
    class _FixedBudget(SharedBudgetSnapshot):
        def __init__(self, result: tuple[bool, str | None]) -> None:
            super().__init__(max_active_epics=2, max_concurrent=2)
            self._result = result

        def can_allocate_worker(self) -> tuple[bool, str | None]:
            return self._result

    candidates = [_epic(101)]

    denied_none = select_next_epic_for_allocation(
        candidates,
        resolve_blocker_state=lambda _n: None,
        budget=_FixedBudget((False, None)),
    )
    assert denied_none.selected_parent is None
    assert denied_none.reason == "budget_exhausted"

    denied_empty = select_next_epic_for_allocation(
        candidates,
        resolve_blocker_state=lambda _n: None,
        budget=_FixedBudget((False, "")),
    )
    assert denied_empty.selected_parent is None
    assert denied_empty.reason == "budget_exhausted"

    allowed_with_note = select_next_epic_for_allocation(
        candidates,
        resolve_blocker_state=lambda _n: None,
        budget=_FixedBudget((True, "advisory_note")),
    )
    assert allowed_with_note.selected_parent == 101


def test_recheck_multi_epic_reports_capability_state_unavailable(
    tmp_path: Path,
) -> None:
    shared = _parallel_shared_state(config_generation=1, caps=_all_ready_caps())
    cfg = replace(
        _base_config(tmp_path, (101,), {101: "OPEN"}, dispatch_remote_lock="off"),
        max_active_epics=2,
        max_concurrent=2,
        max_launches_per_window=10,
        window_seconds=7200,
        stale_read_gate="required",
        semantic_review_mode="required",
    )
    err = io.StringIO()
    code = run_explicit_epic_queue(
        cfg,
        loop_options=None,
        run_cycle=lambda _c: CycleExecutionOutcome(0),
        cwd=tmp_path,
        runtime=QueueRuntime(
            stderr=err,
            shared_state=shared,
            capabilities=shared.capabilities,
            local_config_generation=1,
            get_capabilities=lambda: None,
        ),
    )
    assert code == int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)
    assert "capability state unavailable" in err.getvalue().lower()
