"""Tests for #2271: GC cycle cache migration to CycleContext.cache."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from orchestune.dispatch.cycle.cache import CycleCache
from orchestune.dispatch.gc import completion_status, rule_chain
from orchestune.dispatch.gc.completion_status import (
    _fetch_outcome_for_active,
    _local_pr_completion_status,
)
from orchestune.dispatch.gc.rule_chain import (
    _cycle_cache_for,
    _find_recovery_pr,
    _resolve_cloud_completion,
    _resolve_local_completion,
    _rule_completed,
    _rule_not_needed,
)
from orchestune.models import PrRecord
from orchestune.outcome_record import (
    OutcomeLookupResult,
    OutcomeLookupState,
    OutcomeRecord,
)
from tests.dispatch_gc_test_support import _active, _task
from tests.dispatch_gc_test_support import _rule_ctx as _ctx

pytestmark = pytest.mark.integration


def test_legacy_gc_cycle_cache_symbols_removed():
    assert not hasattr(rule_chain, "_GC_CYCLE_CACHES")
    assert not hasattr(rule_chain, "_MAX_GC_CACHE_CONTEXTS")
    assert not hasattr(rule_chain, "_gc_cache_for")
    assert not hasattr(completion_status, "_GcCycleCache")


def test_same_cycle_context_shares_comments_and_prs_via_cycle_cache(fake_forge):
    active_a = _active(
        issue_number=227101, branch="task/issue-227101-a", started_at=1.0
    )
    active_b = _active(
        issue_number=227102, branch="task/issue-227102-b", started_at=1.0
    )
    task_a = _task(
        issue_number=227101, subtask_id="a", status_labels=("status:in-progress",)
    )
    task_b = _task(
        issue_number=227102, subtask_id="b", status_labels=("status:in-progress",)
    )
    fake_forge.list_comments.return_value = []
    fake_forge.list_prs.return_value = []
    ctx = _ctx(forge=fake_forge)

    assert _rule_not_needed(ctx, "227101", active_a, task_a) is None
    with patch.object(
        rule_chain,
        "_is_worktree_complete",
        autospec=True,
        return_value=True,
    ):
        _rule_completed(ctx, "227101", active_a, task_a)
        _rule_completed(ctx, "227102", active_b, task_b)
        _find_recovery_pr(active_a, ctx.config, cache=_cycle_cache_for(ctx))

    assert fake_forge.list_prs.call_count == 1
    assert ctx.cache is not None
    assert ctx.cache.get_all_prs() == ()


def test_local_process_exit_auto_invalidates_prior_absent_outcome_cache(fake_forge):
    active = _active(
        issue_number=227103,
        branch="task/issue-227103-a",
        pid=4_200_123,
        started_at=1_000.0,
    )
    task = _task(
        issue_number=227103, subtask_id="a", status_labels=("status:in-progress",)
    )
    outcome_comment = {
        "id": 42,
        "created_at": "1970-01-01T00:33:20Z",  # epoch 2000.0s > started_at 1000.0s
        "body": OutcomeRecord(result="done", issue=227103, pr=99).render(),
    }
    fake_forge.list_comments.side_effect = [[], [outcome_comment]]
    fake_forge.list_prs.return_value = []
    ctx = _ctx(forge=fake_forge)

    # Prior check in the same cycle caches ABSENT
    assert _rule_not_needed(ctx, "227103", active, task) is None
    assert ctx.cache is not None
    prior = ctx.cache.get_outcome_lookup(227103, 1_000.0)
    assert prior is not None and prior.state is OutcomeLookupState.ABSENT

    # Process exits -> _resolve_local_completion calls notify_execution_exited
    with patch.object(
        rule_chain,
        "_is_worktree_complete",
        autospec=True,
        return_value=True,
    ):
        resolution = _resolve_local_completion(ctx, "227103", active, task)

    assert resolution.state == "ready"
    assert fake_forge.list_comments.call_count == 2
    refreshed = ctx.cache.get_outcome_lookup(227103, 1_000.0)
    assert refreshed is not None and refreshed.state is OutcomeLookupState.FOUND


@pytest.mark.parametrize("cloud_mode", ["completed", "orphaned_pr"])
def test_cloud_completion_auto_invalidates_prior_absent_outcome_cache(
    fake_forge, tmp_path, cloud_mode
):
    active = _active(
        issue_number=227104,
        branch="task/issue-227104-a",
        external_id="session-cloud-1",
        started_at=1_000.0,
    )
    task = _task(
        issue_number=227104, subtask_id="a", status_labels=("status:in-progress",)
    )
    ctx = _ctx(forge=fake_forge)
    assert ctx.cache is not None
    ctx.cache.set_outcome_lookup(
        227104, 1_000.0, OutcomeLookupResult(state=OutcomeLookupState.ABSENT)
    )
    assert ctx.cache.issue_epoch(227104) == 0

    if cloud_mode == "completed":
        with (
            patch.object(
                rule_chain,
                "_cloud_worktree_completion_status",
                autospec=True,
                return_value="completed",
            ),
            patch.object(
                rule_chain,
                "fresh_external_hold",
                autospec=True,
                return_value=None,
            ),
        ):
            resolution = _resolve_cloud_completion(ctx, "227104", active, task)
    else:
        pr = PrRecord(
            number=501,
            head_ref=active.core.branch,
            changed_files=("a.py",),
            closes_issue_numbers=(227104,),
            created_at="2024-01-01T00:00:00Z",
            state="OPEN",
        )
        ctx = _ctx(forge=fake_forge, prs=[pr])
        assert ctx.cache is not None
        ctx.cache.set_outcome_lookup(
            227104, 1_000.0, OutcomeLookupResult(state=OutcomeLookupState.ABSENT)
        )
        with (
            patch.object(
                rule_chain,
                "_cloud_worktree_completion_status",
                autospec=True,
                return_value="pending",
            ),
            patch.object(
                rule_chain,
                "find_orphaned_pr",
                autospec=True,
                return_value=pr,
            ),
            patch.object(
                rule_chain,
                "fresh_external_hold",
                autospec=True,
                return_value=None,
            ),
        ):
            resolution = _resolve_cloud_completion(ctx, "227104", active, task)

    assert resolution.state == "ready"
    assert ctx.cache.issue_epoch(227104) == 1
    assert ctx.cache.get_outcome_lookup(227104, 1_000.0) is None


def test_unknown_outcome_and_list_prs_errors_are_not_cached(fake_forge):
    active = _active(issue_number=227105, started_at=1_000.0)
    cache = CycleCache()
    fake_forge.list_comments.side_effect = [RuntimeError("boom"), []]
    fake_forge.list_prs.side_effect = [RuntimeError("boom"), []]
    cfg = _ctx(forge=fake_forge).config

    first = _fetch_outcome_for_active(active, fake_forge, cache=cache)
    assert first.state is OutcomeLookupState.UNKNOWN
    assert cache.get_outcome_lookup(227105, 1_000.0) is None

    assert _local_pr_completion_status(active, cfg, cache=cache) == "unknown"
    assert _local_pr_completion_status(active, cfg, cache=cache) == "pending"
    assert fake_forge.list_comments.call_count == 2
    assert fake_forge.list_prs.call_count == 2


def test_fake_queries_without_cache_falls_back_safely(fake_forge):
    active = _active(issue_number=227106, started_at=1_000.0)
    task = _task(
        issue_number=227106, subtask_id="a", status_labels=("status:in-progress",)
    )
    fake_forge.list_comments.return_value = []
    real_ctx = _ctx(forge=fake_forge)
    fake_ctx = SimpleNamespace(
        run_state=real_ctx.run_state,
        queries=SimpleNamespace(),
        config=real_ctx.config,
        prs=(),
        not_needed_review_dispatcher=None,
        issue_records_by_number={},
    )

    assert _cycle_cache_for(fake_ctx) is None  # type: ignore[arg-type]
    assert _rule_not_needed(fake_ctx, "227106", active, task) is None  # type: ignore[arg-type]
    assert fake_forge.list_comments.call_count == 1
