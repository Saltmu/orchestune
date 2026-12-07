"""Tests for OutcomeCachePort DI into IntegrationContext and IntegratorConfig (#2272)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from orchestune.dispatch import pre_scheduling_integration
from orchestune.dispatch.cycle.cache import CycleCache
from orchestune.dispatch.pre_scheduling_integration import (
    _build_integrator_config,
    _pre_scheduling_integration_steps,
    _run_semantic_integrator,
)
from orchestune.integrator import (
    IntegrationContext,
    Integrator,
    IntegratorConfig,
    SingleIssueIntegrator,
)
from orchestune.integrator.step_preflight import (
    close_merged_child_issues,
    get_cached_child_review_gate_outcome,
)
from orchestune.models import Task
from orchestune.outcome_record import (
    RESULT_DONE,
    OutcomeLookupResult,
    OutcomeLookupState,
    OutcomeRecord,
    ReviewSummary,
)


def _make_found_outcome(
    issue_number: int, head_sha: str = "abc1234"
) -> OutcomeLookupResult:
    return OutcomeLookupResult(
        state=OutcomeLookupState.FOUND,
        record=OutcomeRecord(
            result=RESULT_DONE,
            issue=issue_number,
            pr=100 + issue_number,
            head_sha=head_sha,
            review=ReviewSummary(verdict="pass"),
        ),
    )


def _make_ctx(
    *,
    outcome_cache: CycleCache | None = None,
    forge: MagicMock | None = None,
) -> IntegrationContext:
    mock_forge = forge or MagicMock()
    config = IntegratorConfig(
        parent_issue_number=2265,
        repository_root=Path("."),
        forge=mock_forge,
        outcome_cache=outcome_cache,
    )
    return IntegrationContext(
        config=config,
        repository_root=Path("."),
        original_root=Path("."),
        base_branch="origin/parent/issue-2265",
        temp_branch="integration/temp-parent-issue-2265-test",
        outcome_cache=config.outcome_cache,
    )


def test_shared_cycle_cache_reuses_gc_outcome_without_extra_fetch() -> None:
    cache = CycleCache()
    expected = _make_found_outcome(2272)
    cache.set_outcome_lookup(2272, None, expected)

    forge = MagicMock()
    ctx = _make_ctx(outcome_cache=cache, forge=forge)
    fetcher = MagicMock(
        side_effect=AssertionError("fetch_outcome should not be called")
    )

    actual = get_cached_child_review_gate_outcome(ctx, 2272, fetch_outcome=fetcher)

    assert actual is expected
    fetcher.assert_not_called()
    forge.list_comments.assert_not_called()


def test_outcome_cache_populates_on_miss_and_does_not_cache_unknown() -> None:
    cache = CycleCache()
    ctx = _make_ctx(outcome_cache=cache)

    unknown = OutcomeLookupResult(state=OutcomeLookupState.UNKNOWN, record=None)
    found = _make_found_outcome(2272)
    fetcher = MagicMock(side_effect=[unknown, found])

    first = get_cached_child_review_gate_outcome(ctx, 2272, fetch_outcome=fetcher)
    assert first.state is OutcomeLookupState.UNKNOWN
    assert cache.get_outcome_lookup(2272, None) is None

    second = get_cached_child_review_gate_outcome(ctx, 2272, fetch_outcome=fetcher)
    assert second is found
    assert cache.get_outcome_lookup(2272, None) is found

    third = get_cached_child_review_gate_outcome(ctx, 2272, fetch_outcome=fetcher)
    assert third is found
    assert fetcher.call_count == 2


def test_close_merged_child_issues_invalidates_outcome_cache() -> None:
    cache = CycleCache()
    absent = OutcomeLookupResult(state=OutcomeLookupState.ABSENT, record=None)
    cache.set_outcome_lookup(2272, None, absent)
    assert cache.get_outcome_lookup(2272, None) is absent

    forge = MagicMock()
    ctx = _make_ctx(outcome_cache=cache, forge=forge)
    ctx.merged_tasks = ["sub-2272"]
    ctx.active_done_tasks = [
        Task(
            issue_number=2272,
            subtask_id="sub-2272",
            footprint=(),
            symbols=(),
            risk=False,
            priority="medium",
            progress_partial=False,
            status_labels=(),
            created_at="2026-12-06T00:00:00Z",
        )
    ]

    delivery = MagicMock(can_close=True, value="ready")
    closed = close_merged_child_issues(
        ctx,
        lambda _forge, _issue, _pr, _base: (delivery, "closed"),
    )

    assert closed == [2272]
    forge.close_issue.assert_called_once_with(2272, "completed", comment="closed")
    assert cache.get_outcome_lookup(2272, None) is None


def test_standalone_without_outcome_cache_uses_legacy_dict() -> None:
    ctx = _make_ctx(outcome_cache=None)
    found = _make_found_outcome(2272)
    fetcher = MagicMock(return_value=found)

    first = get_cached_child_review_gate_outcome(ctx, 2272, fetch_outcome=fetcher)
    second = get_cached_child_review_gate_outcome(ctx, 2272, fetch_outcome=fetcher)

    assert first is found
    assert second is found
    assert ctx.child_review_gate_cache[2272] is found
    fetcher.assert_called_once()


def test_integrator_run_forwards_outcome_cache_to_context(
    monkeypatch,
) -> None:
    cache = CycleCache()
    config = IntegratorConfig(
        parent_issue_number=2265,
        repository_root=Path("."),
        forge=MagicMock(),
        outcome_cache=cache,
    )
    integrator = Integrator(config)
    captured: list[IntegrationContext] = []

    def fake_execute(self, ctx: IntegrationContext) -> dict[str, object]:
        captured.append(ctx)
        return {"status": "no_done_tasks"}

    monkeypatch.setattr(
        SingleIssueIntegrator,
        "execute",
        fake_execute,
    )

    integrator.run()

    assert len(captured) == 1
    assert captured[0].outcome_cache is cache


def test_pre_scheduling_integration_forwards_outcome_cache(monkeypatch) -> None:
    cache = CycleCache()
    dispatcher_config = MagicMock()
    dispatcher_config.parent_issue_number = 2265
    dispatcher_config.apply = False
    dispatcher_config.forge = MagicMock()
    dispatcher_config.ci_command = None
    dispatcher_config.dag_ignore_patterns = ()
    dispatcher_config.dag_similarity_threshold = 0.8
    dispatcher_config.child_review_gate = "required"
    dispatcher_config.semantic_review_mode = "off"
    dispatcher_config.stale_read_gate = "off"
    dispatcher_config.force_integration_review = False
    dispatcher_config.integration_dependency_timeout_seconds = 60
    dispatcher_config.integration_ci_timeout_seconds = 60
    dispatcher_config.integration_remote_ci_timeout_seconds = 60
    dispatcher_config.ci_evidence_source = "local"
    dispatcher_config.required_ci_checks = ()
    dispatcher_config.integration_cycle_timeout_seconds = 60
    dispatcher_config.integration_cleanup_timeout_seconds = 60
    dispatcher_config.integration_command_timeout_seconds = 60
    dispatcher_config.max_integration_timeout_retries = 1
    dispatcher_config.integration_timeout_backoff_seconds = 1
    dispatcher_config.progress = None
    dispatcher_config.not_needed_review_state_path = Path("state.json")
    dispatcher_config.not_needed_review_timeout_seconds = 10

    built = _build_integrator_config(
        dispatcher_config,
        False,
        outcome_cache=cache,
    )
    assert built.outcome_cache is cache

    seen_caches: list[object] = []

    class FakeIntegrator:
        def __init__(self, cfg: IntegratorConfig) -> None:
            seen_caches.append(cfg.outcome_cache)

        def run(self) -> dict[str, object]:
            return {"status": "no_done_tasks"}

    monkeypatch.setattr(
        pre_scheduling_integration,
        "Integrator",
        FakeIntegrator,
    )

    _run_semantic_integrator(dispatcher_config, False, outcome_cache=cache)
    assert seen_caches == [cache]

    steps = _pre_scheduling_integration_steps(
        dispatcher_config,
        False,
        outcome_cache=cache,
    )
    run_step = dict((name, fn) for name, fn, _ in steps)["run_semantic_integrator"]
    run_step()
    assert seen_caches == [cache, cache]
