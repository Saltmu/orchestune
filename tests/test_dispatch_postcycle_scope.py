"""#2248: 親Issue向けDispatch Cycle Reportの完了イベントスコープフィルタのテスト。"""

from unittest.mock import MagicMock

from orchestune.dispatch.cycle.events import (
    CompletingExcludedCompletion,
    HandoffCollectionCompletion,
    InteractiveClaimInspectionRequired,
    InteractiveClosedTargetHeld,
    InteractiveExcludedCompletion,
    PriorMergeEvidenceCompletion,
    TaskWorktreeCompletion,
    UsageLimitCompletion,
)
from orchestune.dispatch.cycle.run import CycleReport
from orchestune.dispatch.postcycle import (
    _format_event_log_comment,
    _post_event_log_comment,
)
from orchestune.dispatch.reporting.summary import partition_completion_events
from orchestune.dispatch.result import PhaseStatus
from orchestune.labels import StatusLabel
from orchestune.models import IssueRecord
from tests.dispatch_test_factories import make_dispatcher_config


def _child_issue(
    number: int,
    subtask_id: str,
    labels: tuple[str, ...],
    *,
    state: str = "OPEN",
) -> IssueRecord:
    body = (
        f"## Footprint\n```yaml\nsubtask_id: {subtask_id}\nfootprint:\n  - a.py\n```\n"
    )
    return IssueRecord(
        number=number,
        title=f"Task {number}",
        body=body,
        labels=labels,
        created_at="2026-12-05T00:00:00Z",
        state=state,
    )


def _report(
    *,
    completion_events=(),
    discovered_children=None,
) -> CycleReport:
    return CycleReport(
        selected=[],
        quota_slots_available=1,
        lock_changes={"to_lock": [], "to_unlock": []},
        deviation_events=[],
        completion_events=list(completion_events),
        promotion_events=[],
        applied=True,
        discovered_children=discovered_children,
    )


def test_filters_unrelated_completion_events_when_discovered_children_known():
    child = _child_issue(
        2230, "dispatch-launch-batch", (StatusLabel.IN_PROGRESS.value,)
    )
    related_ev = InteractiveClaimInspectionRequired(
        issue_number=2230,
        claim_id="c-2230",
        branch="task/issue-2230",
        worktree="wt-2230",
        pid=None,
        process_state="unknown",
        reason="PID not recorded",
        recovery_command="orchestune recover --issue 2230 --to blocked-human-review --apply",
    )
    unrelated_held = InteractiveClosedTargetHeld(
        issue_number=2076,
        claim_id="c-2076",
        reason="launch status is uncertain or external",
    )
    unrelated_excluded = InteractiveExcludedCompletion(
        issue_number=2076,
        subtask_id=None,
        owner_kind="interactive",
        reason="interactive claim ownership is excluded",
    )
    report = _report(
        completion_events=[related_ev, unrelated_held, unrelated_excluded],
        discovered_children=(child,),
    )
    rendered = _format_event_log_comment(report, [])
    assert "#2230" in rendered
    assert "### 🔍 進行中・保留イベント（Diagnostics / Holds）" in rendered
    assert "### ✅ 完了イベント（Completion）" not in rendered
    assert "#2076" not in rendered
    assert "gc_release_held_interactive_closed_target" not in rendered


def test_skips_comment_when_only_unrelated_completion_events_exist(tmp_path):
    forge = MagicMock()
    forge.list_comments.return_value = []
    config = make_dispatcher_config(tmp_path, apply=True, forge=forge)
    queued_child = _child_issue(
        2230, "dispatch-launch-batch", (StatusLabel.QUEUED.value,)
    )
    unrelated_held = InteractiveClosedTargetHeld(
        issue_number=2076,
        claim_id="c-2076",
        reason="launch status is uncertain or external",
    )
    report = _report(
        completion_events=[unrelated_held],
        discovered_children=(queued_child,),
    )
    result = _post_event_log_comment(config, report)
    assert result.status == PhaseStatus.SUCCESS
    assert result.report == {"posted": False, "reason": "no events in this cycle"}
    forge.add_comment.assert_not_called()


def test_keeps_completion_events_when_discovered_children_is_none():
    unrelated_held = InteractiveClosedTargetHeld(
        issue_number=2076,
        claim_id="c-2076",
        reason="launch status is uncertain or external",
    )
    report = _report(
        completion_events=[unrelated_held],
        discovered_children=None,
    )
    rendered = _format_event_log_comment(report, [])
    assert "#2076" in rendered


def test_interactive_in_progress_excluded_from_completion_section():
    child = _child_issue(2293, "interactive-subtask", (StatusLabel.IN_PROGRESS.value,))
    diag_ev = InteractiveClaimInspectionRequired(
        issue_number=2293,
        claim_id="c-2293",
        branch="task/issue-2293",
        worktree="wt-2293",
        pid=None,
        process_state="unknown",
        reason="PID not recorded",
        recovery_command="orchestune recover --issue 2293 --to blocked-human-review --apply",
    )
    excluded_ev = InteractiveExcludedCompletion(
        issue_number=2293,
        subtask_id="interactive-subtask",
        owner_kind="interactive",
        reason="interactive claim ownership is excluded",
    )
    completing_ev = CompletingExcludedCompletion(
        issue_number=2294,
        subtask_id="completing-subtask",
        owner_kind="dispatcher",
        completion_id="comp-2294",
        completion_stage="finalizing",
        reason="completing",
    )
    report = _report(
        completion_events=[diag_ev, excluded_ev, completing_ev],
        discovered_children=(child,),
    )
    rendered = _format_event_log_comment(report, [])
    assert "### 🔄 進行中タスク（In-Progress）" in rendered
    assert "### ✅ 完了イベント（Completion）" not in rendered
    assert "### 🔍 進行中・保留イベント（Diagnostics / Holds）" in rendered
    assert "interactive_claim_inspection_required" in rendered
    assert (
        "command: `orchestune recover --issue 2293 --to blocked-human-review --apply`"
        in rendered
    )
    assert "gc_reclaim_excluded_interactive" not in rendered
    assert "gc_reclaim_excluded_completing" not in rendered


def test_skips_comment_when_only_excluded_or_diagnostic_events_and_no_in_progress(
    tmp_path,
):
    forge = MagicMock()
    forge.list_comments.return_value = []
    config = make_dispatcher_config(tmp_path, apply=True, forge=forge)
    diag_ev = InteractiveClaimInspectionRequired(
        issue_number=2293,
        claim_id="c-2293",
        branch="task/issue-2293",
        worktree="wt-2293",
        pid=None,
        process_state="unknown",
        reason="PID not recorded",
        recovery_command="orchestune recover --issue 2293",
    )
    excluded_ev = InteractiveExcludedCompletion(
        issue_number=2293,
        subtask_id="interactive-subtask",
        owner_kind="interactive",
        reason="interactive claim ownership is excluded",
    )
    report = _report(
        completion_events=[diag_ev, excluded_ev],
        discovered_children=(),
    )
    result = _post_event_log_comment(config, report)
    assert result.status == PhaseStatus.SUCCESS
    assert result.report == {"posted": False, "reason": "no events in this cycle"}
    forge.add_comment.assert_not_called()


def test_partition_completion_events_action_boundaries():
    events = [
        TaskWorktreeCompletion(
            issue_number=1,
            subtask_id="t1",
            worktree_path="wt1",
            action="completion_skipped_dirty_worktree",
        ),
        TaskWorktreeCompletion(
            issue_number=2,
            subtask_id="t2",
            worktree_path="wt2",
            action="not_needed",
        ),
        HandoffCollectionCompletion(
            issue_number=3,
            worktree_path="wt3",
            action="completion_handoff_held",
            reason="pending",
        ),
        HandoffCollectionCompletion(
            issue_number=4,
            worktree_path="wt4",
            action="completion_handoff_released",
            reason="released",
        ),
        UsageLimitCompletion(
            issue_number=5,
            subtask_id="t5",
            reason="held",
            action="usage_limit_held",
            target="claude-cli",
            reset_known=False,
            retries_remaining=1,
            retry_at=None,
        ),
        UsageLimitCompletion(
            issue_number=6,
            subtask_id="t6",
            reason="requeued",
            action="usage_limit_requeued",
            target="claude-cli",
            reset_known=False,
            retries_remaining=1,
            retry_at=None,
        ),
        PriorMergeEvidenceCompletion(
            issue_number=7,
            pr_number=None,
            base_ref=None,
            merged_at=None,
            action="indeterminate",
            reason="uncertain",
        ),
        PriorMergeEvidenceCompletion(
            issue_number=8,
            pr_number=80,
            base_ref="main",
            merged_at="2026-12-07T00:00:00Z",
            action="already_merged",
            reason="merged",
        ),
        InteractiveExcludedCompletion(
            issue_number=9,
            subtask_id="t9",
            owner_kind="interactive",
            reason="excluded",
        ),
    ]
    partitioned = partition_completion_events(events)
    assert [e.issue_number for e in partitioned.diagnostics] == [1, 3, 5, 7]
    assert [e.issue_number for e in partitioned.completions] == [2, 4, 6, 8]
    assert [e.issue_number for e in partitioned.hidden] == [9]


def test_event_log_comment_renders_promotion_and_deviation_as_escaped_tables():
    from orchestune.dispatch.cycle.events import (
        DeviationConflict,
        ForcedSerialDeviation,
        PromotionEvent,
        RecomputedDeviation,
    )
    from orchestune.dispatch.cycle.run import CycleReport
    from orchestune.dispatch.postcycle import _format_event_log_comment

    report = CycleReport(
        selected=[],
        quota_slots_available=1,
        skips={},
        lock_changes={},
        completion_events=[],
        deviation_events=[],
        promotion_events=[
            PromotionEvent(
                issue_number=2287,
                subtask_id="task|a\n<!--bad-->",
                recovered=True,
                intent_id="intent-1|x",
            )
        ],
        applied=True,
    )
    deviations = [
        ForcedSerialDeviation(
            issue_number=101,
            deviated_files=("a|b.py",),
            recompute_count=2,
        ),
        RecomputedDeviation(
            issue_number=102,
            deviated_files=("c.py",),
            conflicts=(
                DeviationConflict(
                    subtask_id="sub|1",
                    other_subtask_id="sub-2",
                    similarity=0.85,
                    blocked_subtask_id="sub-2",
                    reason="overlap\nline2",
                ),
            ),
        ),
    ]
    body = _format_event_log_comment(report, deviations)
    assert "| Issue | サブタスクID | 詳細 |" in body
    assert (
        r"| #2287 | `task\|a bad` | intent: `intent-1\|x` / 以前のcycleの昇格を検証 |"
        in body
    )
    assert "| Issue | アクション | 逸脱ファイル | 詳細 |" in body
    assert r"| #101 | `forced_serial` | `a\|b.py` | recompute_count: 2 |" in body
    assert (
        r"| #102 | `recomputed` | `c.py` | conflicts: sub\|1 vs sub-2 (0.85, overlap line2) |"
        in body
    )
    assert "<!--bad-->" not in body
    assert "{'issue_number':" not in body
