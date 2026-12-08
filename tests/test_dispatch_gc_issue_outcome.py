"""Issue-canonical Outcome lookup regressions for GC (#1002)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

import orchestune.dispatch.gc.completion as completion_mod
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.gc.completion_status import (
    _fetch_outcome_for_active,
    _local_pr_completion_status,
)
from orchestune.dispatch.gc.rule_chain import _rule_completed, _rule_not_needed
from orchestune.models import IssueRecord, PrRecord
from orchestune.outcome_record import OutcomeLookupState, OutcomeRecord
from tests.dispatch_gc_test_support import _active, _rule_ctx, _task
from tests.dispatch_io_ports_support import FakeGcRuntimePorts
from tests.dispatch_test_support import flat_active_worktree


def _config(tmp_path, forge):
    return DispatcherConfig(
        parent_issue_number=100,
        events_log_path=tmp_path / "events.jsonl",
        run_state_path=tmp_path / "run_state.json",
        worktree_root=tmp_path / "worktrees",
        forge=forge,
    )


def test_issue_outcome_is_found_without_listing_pull_requests(tmp_path):
    active = flat_active_worktree(
        issue_number=702,
        branch="claude/issue-702-task-a",
        worktree_path=str(tmp_path / "worktree"),
        pid=4_200_123,
        started_at=None,
        declared_footprint=(),
    )
    forge = MagicMock()
    forge.list_comments.return_value = [
        {
            "body": OutcomeRecord(result="done", issue=702).render(),
            "created_at": "2026-09-24T00:00:00Z",
        }
    ]
    forge.list_prs.side_effect = RuntimeError("504 Gateway Timeout")

    lookup = _fetch_outcome_for_active(active, forge)

    assert lookup.state is OutcomeLookupState.FOUND
    assert lookup.record is not None
    assert lookup.record.result == "done"
    forge.list_prs.assert_not_called()
    forge.list_comments.assert_called_once_with(702)


def test_pr_only_outcome_is_ignored_by_local_completion(tmp_path):
    active = flat_active_worktree(
        issue_number=702,
        branch="claude/issue-702-task-a",
        worktree_path=str(tmp_path / "worktree"),
        pid=4_200_123,
        started_at=None,
        declared_footprint=(),
    )
    forge = MagicMock()
    forge.list_prs.return_value = [
        PrRecord(
            number=703,
            head_ref=active.core.branch,
            changed_files=(),
            state="OPEN",
        )
    ]
    forge.list_comments.side_effect = lambda number: (
        []
        if number == active.core.issue_number
        else [
            {
                "body": OutcomeRecord(result="done", issue=702).render(),
                "created_at": "2026-09-24T00:00:00Z",
            }
        ]
    )

    assert _local_pr_completion_status(active, _config(tmp_path, forge)) == "pending"
    assert [call.args[0] for call in forge.list_comments.call_args_list] == [702]


def test_issue_comment_lookup_failure_holds_before_closed_pr_reclaim(
    fake_forge,
):
    active = _active(pid=4_200_123)
    task = _task(status_labels=("status:in-progress",))
    ctx = _rule_ctx(forge=fake_forge)
    fake_forge.list_comments.side_effect = RuntimeError("page two failed")
    fake_forge.list_prs.return_value = [
        PrRecord(
            number=210,
            head_ref=active.core.branch,
            changed_files=(),
            closes_issue_numbers=(active.core.issue_number,),
            state="CLOSED",
        )
    ]

    with patch.object(
        completion_mod, "is_process_alive", FakeGcRuntimePorts().is_process_alive
    ):
        outcome = _rule_completed(ctx, "280", active, task)

    assert outcome is not None
    assert (
        outcome.completion_event.to_dict()["action"] == "completion_skipped_forge_error"
    )
    assert outcome.completion_event.to_dict()["operation"] == "list_comments"
    fake_forge.list_prs.assert_not_called()
    fake_forge.add_label.assert_not_called()


@pytest.mark.parametrize("failure", ["worktree", "close", "verification"])
def test_not_needed_finalization_failure_keeps_active_entry_for_retry(
    tmp_path, fake_forge, failure
):
    active = _active(pid=None)
    task = _task(status_labels=("status:in-progress",))
    ctx = _rule_ctx(
        forge=fake_forge,
        tasks_by_issue={active.core.issue_number: task},
    )
    ctx.config.apply = True
    ctx.run_state.active_worktrees["280"] = active
    fake_forge.get_issue.return_value = IssueRecord(
        number=280,
        title="task",
        body="",
        labels=("status:in-progress",),
        created_at="",
        state="OPEN",
    )
    if failure == "close":
        fake_forge.close_issue.side_effect = RuntimeError("close response lost")
    if failure == "worktree":
        remove_worktree = patch.object(
            completion_mod,
            "remove_worktree",
            side_effect=RuntimeError("worktree removal failed"),
        )
    else:
        remove_worktree = patch.object(
            completion_mod, "remove_worktree", FakeGcRuntimePorts().remove_worktree
        )

    with (
        patch(
            "orchestune.dispatch.gc.rule_chain._has_not_needed_outcome",
            return_value=True,
        ),
        patch.object(
            completion_mod,
            "worktree_has_uncommitted_changes",
            FakeGcRuntimePorts().worktree_has_uncommitted_changes,
        ),
        remove_worktree,
        pytest.raises(RuntimeError),
    ):
        _rule_not_needed(ctx, "280", active, task)

    assert ctx.run_state.active_worktrees["280"] is active
    assert ctx.run_state.completed_worktrees == []
    assert ctx.is_completion_confirmed(280) is False
    if failure == "worktree":
        fake_forge.close_issue.assert_not_called()
    else:
        fake_forge.close_issue.assert_called_once()


def test_handoff_verify_outcome_bypasses_gc_cycle_cache(tmp_path):
    from dataclasses import replace

    from orchestune.dispatch.cycle.cache import CycleCache
    from orchestune.dispatch.gc import completion
    from orchestune.dispatch.gc.completion import _resolve_active_outcome
    from orchestune.ledger.active_records import ActiveWorktree
    from orchestune.outcome_record import OutcomeLookupResult

    base_active = flat_active_worktree(
        issue_number=705,
        branch="task/issue-705-a",
        worktree_path=str(tmp_path / "wt"),
        pid=4_200_123,
        started_at=1_000.0,
        declared_footprint=(),
    )
    active = ActiveWorktree.from_records(
        core=base_active.core,
        launch=base_active.launch,
        claim=base_active.claim,
        completion=replace(
            base_active.completion,
            completion_handoff_ready=True,
            completion_id="claim-1",
            completion_result="done",
            completion_stage="handed_off",
        ),
    )
    cache = CycleCache()
    cache.set_issue_comments(705, [])
    cache.set_outcome_lookup(
        705, 1_000.0, OutcomeLookupResult(state=OutcomeLookupState.ABSENT)
    )
    live_record = OutcomeRecord(result="done", issue=705, pr=88)
    forge = MagicMock()

    with patch.object(
        completion,
        "_verify_outcome",
        return_value=(live_record, None),
    ) as mock_verify:
        record, err = _resolve_active_outcome(active, "sub-a", forge, gc_cache=cache)

    assert err is None
    assert record == live_record
    mock_verify.assert_called_once()
    forge.list_comments.assert_not_called()


def test_gc_cycle_cache_separates_outcome_lookups_by_started_at(tmp_path):
    from orchestune.dispatch.cycle.cache import CycleCache

    active_old = flat_active_worktree(
        issue_number=706,
        branch="task/issue-706-a",
        worktree_path=str(tmp_path / "wt1"),
        pid=4_200_123,
        started_at=1_000.0,
        declared_footprint=(),
    )
    active_new = flat_active_worktree(
        issue_number=706,
        branch="task/issue-706-a",
        worktree_path=str(tmp_path / "wt2"),
        pid=4_200_124,
        started_at=3_000.0,
        declared_footprint=(),
    )
    comment = {
        "id": 10,
        "created_at": "1970-01-01T00:33:20Z",  # epoch 2000.0s
        "body": OutcomeRecord(result="done", issue=706, pr=55).render(),
    }
    forge = MagicMock()
    forge.list_comments.return_value = [comment]
    cache = CycleCache()

    res_old = _fetch_outcome_for_active(active_old, forge, cache=cache)
    res_new = _fetch_outcome_for_active(active_new, forge, cache=cache)

    assert res_old.state is OutcomeLookupState.FOUND
    assert res_new.state is OutcomeLookupState.ABSENT
    assert forge.list_comments.call_count == 1
