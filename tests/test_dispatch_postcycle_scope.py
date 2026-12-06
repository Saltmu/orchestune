"""#2248: 親Issue向けDispatch Cycle Reportの完了イベントスコープフィルタのテスト。"""

from unittest.mock import MagicMock

from orchestune.dispatch.cycle.events import (
    InteractiveClaimInspectionRequired,
    InteractiveClosedTargetHeld,
    InteractiveExcludedCompletion,
)
from orchestune.dispatch.cycle.run import CycleReport
from orchestune.dispatch.postcycle import (
    _format_event_log_comment,
    _post_event_log_comment,
)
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
