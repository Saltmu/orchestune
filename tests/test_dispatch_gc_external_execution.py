"""#1154: 外部実行の停止未確認時は台帳・ハンドル・枠を保持する。"""

from unittest.mock import patch

import pytest

from orchestune.consistency.invariants.execution import EXECUTION_TIMED_OUT
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.execution_repair import ReclaimPrecondition
from orchestune.dispatch.external_execution import (
    ACTION_EXTERNAL_EXECUTION_HELD,
    ExternalExecutionHold,
    hold_if_not_stopped,
    observe_runtime_state,
    send_hold_to_human_review,
)
from orchestune.dispatch.gc.rule_chain import _apply_stale_active_entry_discard
from orchestune.dispatch.gc.zombies import (
    ZombieOrTimeoutReclaim,
    _apply_zombie_or_timeout_reclaim,
    _refresh_reclaim,
)
from orchestune.ledger.run_state import RunState
from tests.dispatch_gc_test_support import _active

pytestmark = pytest.mark.integration


def _config(tmp_path, fake_forge, **overrides) -> DispatcherConfig:
    values = {
        "events_log_path": tmp_path / "events.jsonl",
        "run_state_path": tmp_path / "run_state.json",
        "forge": fake_forge,
        "apply": True,
        "task_timeout_seconds": 60,
    }
    values.update(overrides)
    return DispatcherConfig(parent_issue_number=100, **values)


def _external(tmp_path):
    return _active(
        worktree_path=str(tmp_path / "missing"),
        pid=None,
        external_id="task_cloud_1",
        started_at=1.0,
    )


def _reclaim(active, *, is_timeout=True):
    return ZombieOrTimeoutReclaim(
        key="280",
        active=active,
        subtask_id="task-a",
        reason="timeout",
        is_timeout=is_timeout,
        process_alive=False,
        status_labels=("status:in-progress",),
    )


@pytest.mark.parametrize("state", ["running", "unknown"])
def test_timeout_reclaim_holds_slot_unless_stopped(tmp_path, fake_forge, state):
    active = _external(tmp_path)
    run_state = RunState(active_worktrees={"280": active})
    config = _config(tmp_path, fake_forge)
    with (
        patch.object(config.dispatch_target, "execution_status", return_value=state),
        patch("orchestune.dispatch.gc.zombies.os.kill") as kill,
        patch("orchestune.dispatch.gc.zombies.remove_worktree") as remove,
    ):
        event = _apply_zombie_or_timeout_reclaim(run_state, _reclaim(active), config)

    assert event.to_dict()["action"] == ACTION_EXTERNAL_EXECUTION_HELD
    assert event.to_dict()["runtime_state"] == state
    assert event.to_dict()["reason"] == "timeout"
    assert "280" in run_state.active_worktrees
    assert not run_state.task_reclaim_counts
    kill.assert_not_called()
    remove.assert_not_called()
    fake_forge.add_label.assert_any_call(280, "status:blocked-human-review")


def test_timeout_reclaim_hold_does_not_renotify_when_already_in_human_review(
    tmp_path, fake_forge
):
    active = _external(tmp_path)
    run_state = RunState(active_worktrees={"280": active})
    config = _config(tmp_path, fake_forge)
    reclaim = _reclaim(active)
    reclaim = ZombieOrTimeoutReclaim(
        **{
            **reclaim.__dict__,
            "status_labels": ("status:blocked-human-review",),
        }
    )
    with patch.object(
        config.dispatch_target, "execution_status", return_value="unknown"
    ):
        event = _apply_zombie_or_timeout_reclaim(run_state, reclaim, config)

    assert event.to_dict()["action"] == ACTION_EXTERNAL_EXECUTION_HELD
    fake_forge.add_label.assert_not_called()
    fake_forge.add_comment.assert_not_called()
    assert "280" in run_state.active_worktrees


def test_dry_run_reports_hold_without_writes(tmp_path, fake_forge):
    active = _external(tmp_path)
    run_state = RunState(active_worktrees={"280": active})
    config = _config(tmp_path, fake_forge, apply=False)
    with patch.object(
        config.dispatch_target, "execution_status", return_value="unknown"
    ):
        event = _apply_zombie_or_timeout_reclaim(run_state, _reclaim(active), config)

    assert event.to_dict()["action"] == ACTION_EXTERNAL_EXECUTION_HELD
    fake_forge.add_label.assert_not_called()
    fake_forge.remove_label.assert_not_called()
    fake_forge.add_comment.assert_not_called()
    assert "280" in run_state.active_worktrees


@pytest.mark.parametrize("state", ["running", "unknown"])
def test_stale_discard_holds_external_entry(tmp_path, fake_forge, state):
    active = _external(tmp_path)
    run_state = RunState(active_worktrees={"280": active})
    config = _config(tmp_path, fake_forge)
    events: list[dict] = []
    with patch.object(config.dispatch_target, "execution_status", return_value=state):
        discarded = _apply_stale_active_entry_discard(
            run_state,
            "280",
            active,
            "label removed",
            config,
            status_labels=("status:queued",),
            events=events,
        )

    assert discarded is False
    assert "280" in run_state.active_worktrees
    assert [e.to_dict()["action"] for e in events] == [ACTION_EXTERNAL_EXECUTION_HELD]
    fake_forge.add_label.assert_any_call(280, "status:blocked-human-review")


def test_stale_discard_proceeds_when_provider_confirms_stopped(tmp_path, fake_forge):
    active = _external(tmp_path)
    run_state = RunState(active_worktrees={"280": active})
    config = _config(tmp_path, fake_forge)
    with patch.object(
        config.dispatch_target, "execution_status", return_value="stopped"
    ):
        discarded = _apply_stale_active_entry_discard(
            run_state, "280", active, "label removed", config
        )

    assert discarded is True
    assert "280" not in run_state.active_worktrees


def test_local_execution_is_not_held_by_external_guard(tmp_path, fake_forge):
    active = _active(worktree_path=str(tmp_path / "missing"), pid=4_200_999)
    config = _config(tmp_path, fake_forge)
    assert hold_if_not_stopped(active, config, "stale") is None


def test_default_target_without_runtime_support_is_unknown(tmp_path, fake_forge):
    active = _external(tmp_path)
    config = _config(tmp_path, fake_forge)
    assert observe_runtime_state(active, config) == "unknown"


def test_runtime_status_exception_and_invalid_value_are_unknown(tmp_path, fake_forge):
    active = _external(tmp_path)
    config = _config(tmp_path, fake_forge)
    with patch.object(
        config.dispatch_target, "execution_status", side_effect=RuntimeError("boom")
    ):
        assert observe_runtime_state(active, config) == "unknown"
    with patch.object(config.dispatch_target, "execution_status", return_value="done"):
        assert observe_runtime_state(active, config) == "unknown"


class TestCompletedCloudHoldNotice:
    """#1154レビュー対応: 成果物完了でも停止未確認なら枠を保持し、理由をIssueへ残す。

    完了予約・結果ラベルを人間確認ラベルで上書きしないため、ラベルは変えない。
    """

    def _run(self, fake_forge, *, apply=True):
        from orchestune.dispatch.gc.rule_chain import _rule_completed
        from tests.dispatch_gc_test_support import _rule_ctx, _task

        active = _active(external_id="session-1")
        ctx = _rule_ctx(forge=fake_forge)
        ctx.config.apply = apply
        ctx.run_state.active_worktrees["1"] = active
        target = ctx.config.dispatch_target
        with (
            patch.object(
                target, "completion_status", return_value="completed", create=True
            ),
            patch.object(target, "execution_status", return_value="unknown"),
        ):
            outcome = _rule_completed(
                ctx, "1", active, _task(status_labels=("status:in-progress",))
            )
        return ctx, outcome

    def test_posts_notice_without_changing_labels(self, fake_forge):
        fake_forge.list_comments.return_value = []
        ctx, outcome = self._run(fake_forge)

        assert outcome is not None and outcome.terminal is True
        assert (
            outcome.completion_event.to_dict()["action"]
            == ACTION_EXTERNAL_EXECUTION_HELD
        )
        assert outcome.completion_event.to_dict()["reason"] == "completion"
        assert "1" in ctx.run_state.active_worktrees
        fake_forge.add_label.assert_not_called()
        fake_forge.remove_label.assert_not_called()
        fake_forge.add_comment.assert_called_once()
        issue_number, body = fake_forge.add_comment.call_args.args
        assert issue_number == 280
        assert "<!-- orchestune:notice:external-execution-held -->" in body
        assert "session-1" in body

    def test_does_not_repeat_unchanged_notice(self, fake_forge):
        fake_forge.list_comments.return_value = []
        self._run(fake_forge)
        posted = fake_forge.add_comment.call_args.args[1]
        fake_forge.add_comment.reset_mock()
        fake_forge.list_comments.return_value = [{"body": posted}]

        self._run(fake_forge)

        fake_forge.add_comment.assert_not_called()

    def test_dry_run_does_not_post(self, fake_forge):
        fake_forge.list_comments.return_value = []
        ctx, outcome = self._run(fake_forge, apply=False)

        assert (
            outcome.completion_event.to_dict()["action"]
            == ACTION_EXTERNAL_EXECUTION_HELD
        )
        fake_forge.add_comment.assert_not_called()
        fake_forge.list_comments.assert_not_called()


def _hold(issue_number: int = 280) -> ExternalExecutionHold:
    return ExternalExecutionHold(
        issue_number=issue_number,
        reason="stale",
        runtime_state="unknown",
        claim_id="claim-1",
        launch_attempt_id="attempt-1",
        external_id="session-1",
    )


def test_send_hold_to_human_review_preserves_done_label(tmp_path, fake_forge):
    fake_forge.list_comments.return_value = []
    config = _config(tmp_path, fake_forge)

    escalated = send_hold_to_human_review(_hold(), ("status:done",), config)

    assert escalated is False
    fake_forge.add_label.assert_not_called()
    fake_forge.remove_label.assert_not_called()
    fake_forge.add_comment.assert_called_once()
    issue_number, body = fake_forge.add_comment.call_args.args
    assert issue_number == 280
    assert "<!-- orchestune:notice:external-execution-held -->" in body


def test_stale_discard_hold_preserves_done_label(tmp_path, fake_forge):
    fake_forge.list_comments.return_value = []
    active = _external(tmp_path)
    run_state = RunState(active_worktrees={"280": active})
    config = _config(tmp_path, fake_forge)
    events: list[dict] = []
    with patch.object(
        config.dispatch_target, "execution_status", return_value="unknown"
    ):
        discarded = _apply_stale_active_entry_discard(
            run_state,
            "280",
            active,
            "completed",
            config,
            status_labels=("status:done",),
            events=events,
        )

    assert discarded is False
    assert "280" in run_state.active_worktrees
    assert [e.to_dict()["action"] for e in events] == [ACTION_EXTERNAL_EXECUTION_HELD]
    fake_forge.add_label.assert_not_called()
    fake_forge.remove_label.assert_not_called()


def test_timeout_reclaim_hold_preserves_done_label(tmp_path, fake_forge):
    fake_forge.list_comments.return_value = []
    active = _external(tmp_path)
    run_state = RunState(active_worktrees={"280": active})
    config = _config(tmp_path, fake_forge)
    reclaim = _reclaim(active)
    reclaim = ZombieOrTimeoutReclaim(
        **{
            **reclaim.__dict__,
            "status_labels": ("status:done",),
        }
    )
    with patch.object(
        config.dispatch_target, "execution_status", return_value="unknown"
    ):
        event = _apply_zombie_or_timeout_reclaim(run_state, reclaim, config)

    assert event.to_dict()["action"] == ACTION_EXTERNAL_EXECUTION_HELD
    assert "280" in run_state.active_worktrees
    fake_forge.add_label.assert_not_called()
    fake_forge.remove_label.assert_not_called()


def test_send_hold_to_human_review_handles_done_notice_error(
    tmp_path, fake_forge, capsys
):
    fake_forge.list_comments.side_effect = RuntimeError("api down")
    config = _config(tmp_path, fake_forge)

    escalated = send_hold_to_human_review(_hold(), ("status:done",), config)

    assert escalated is False
    fake_forge.add_label.assert_not_called()
    assert "[orchestune:warn]" in capsys.readouterr().err


def test_send_hold_to_human_review_refreshes_live_done_label(tmp_path, fake_forge):
    """#2208: 呼び出し元のスナップショットが status:in-progress でも、最新ラベルが status:done なら完了保持通知のみ行う。"""
    fake_forge.list_comments.return_value = []
    fake_forge.get_issue_labels.return_value = ("priority:low", "status:done")
    config = _config(tmp_path, fake_forge)

    escalated = send_hold_to_human_review(_hold(), ("status:in-progress",), config)

    assert escalated is False
    fake_forge.get_issue_labels.assert_called_once_with(280)
    fake_forge.add_label.assert_not_called()
    fake_forge.remove_label.assert_not_called()
    fake_forge.add_comment.assert_called_once()
    issue_number, body = fake_forge.add_comment.call_args.args
    assert issue_number == 280
    assert "完了結果を保つためラベルは変更していません" in body


def test_send_hold_to_human_review_skips_when_live_already_blocked_human_review(
    tmp_path, fake_forge
):
    """#2208: 最新ラベルに既に status:blocked-human-review が付いていれば重複通知しない。"""
    fake_forge.get_issue_labels.return_value = ("status:blocked-human-review",)
    config = _config(tmp_path, fake_forge)

    escalated = send_hold_to_human_review(_hold(), ("status:in-progress",), config)

    assert escalated is False
    fake_forge.add_label.assert_not_called()
    fake_forge.add_comment.assert_not_called()


def test_send_hold_to_human_review_fails_closed_on_live_label_fetch_error(
    tmp_path, fake_forge, capsys
):
    """#2208: 最新ラベル取得に失敗した場合は fail-closed で status:blocked-human-review を付与しない。"""
    fake_forge.get_issue_labels.side_effect = RuntimeError("github 502")
    config = _config(tmp_path, fake_forge)

    escalated = send_hold_to_human_review(_hold(), ("status:in-progress",), config)

    assert escalated is False
    fake_forge.add_label.assert_not_called()
    fake_forge.add_comment.assert_not_called()
    assert (
        "Warning: failed to send the held external execution" in capsys.readouterr().err
    )


def test_refresh_reclaim_updates_stale_status_labels_from_live_forge(
    tmp_path, fake_forge
):
    """#2208: _refresh_reclaim は最新の status:* ラベルを取得して reclaim.status_labels を更新する。"""
    active = _external(tmp_path)
    run_state = RunState(active_worktrees={"280": active})
    config = _config(tmp_path, fake_forge)
    fake_forge.get_issue_labels.return_value = ("priority:high", "status:done")
    reclaim = ZombieOrTimeoutReclaim(
        **{**_reclaim(active).__dict__, "finding_codes": (EXECUTION_TIMED_OUT,)}
    )
    precondition = ReclaimPrecondition(
        active=active, timed_out=True, process_alive=False, observed_at=100.0
    )

    refreshed = _refresh_reclaim(run_state, reclaim, config, precondition)

    assert refreshed.status_labels == ("status:done",)


def test_refresh_reclaim_falls_back_when_live_label_fetch_fails(tmp_path, fake_forge):
    """#2208: _refresh_reclaim で最新ラベル取得が失敗した場合は元の status_labels を維持する。"""
    active = _external(tmp_path)
    run_state = RunState(active_worktrees={"280": active})
    config = _config(tmp_path, fake_forge)
    fake_forge.get_issue_labels.side_effect = RuntimeError("network timeout")
    reclaim = ZombieOrTimeoutReclaim(
        **{**_reclaim(active).__dict__, "finding_codes": (EXECUTION_TIMED_OUT,)}
    )
    precondition = ReclaimPrecondition(
        active=active, timed_out=True, process_alive=False, observed_at=100.0
    )

    refreshed = _refresh_reclaim(run_state, reclaim, config, precondition)

    assert refreshed.status_labels == ("status:in-progress",)


def test_stale_reclaim_hold_with_stale_snapshot_and_live_done_does_not_escalate(
    tmp_path, fake_forge
):
    """#2208: stale 保持判定で古い status:in-progress が渡されても、最新が status:done なら blocked-human-review を付与しない。"""
    fake_forge.list_comments.return_value = []
    fake_forge.get_issue_labels.return_value = ("status:done",)
    active = _external(tmp_path)
    run_state = RunState(active_worktrees={"280": active})
    config = _config(tmp_path, fake_forge)
    reclaim = _reclaim(active, is_timeout=False)
    with patch.object(
        config.dispatch_target, "execution_status", return_value="unknown"
    ):
        event = _apply_zombie_or_timeout_reclaim(run_state, reclaim, config)

    assert event is not None
    assert event.to_dict()["action"] == ACTION_EXTERNAL_EXECUTION_HELD
    assert "280" in run_state.active_worktrees
    fake_forge.add_label.assert_not_called()
    fake_forge.remove_label.assert_not_called()
    fake_forge.add_comment.assert_called_once()


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        (
            {
                "owner_kind": "interactive",
                "external_id": "sess-1",
                "execution_origin": "dispatch_external",
            },
            False,
        ),
        (
            {
                "owner_kind": "dispatch",
                "external_id": "sess-1",
                "execution_origin": "dispatch_external",
            },
            True,
        ),
        (
            {
                "owner_kind": "dispatch",
                "external_id": None,
                "execution_origin": "dispatch_external",
            },
            False,
        ),
        (
            {
                "owner_kind": "dispatch",
                "external_id": "2204",
                "execution_origin": "external_unmanaged",
            },
            False,
        ),
        (
            {
                "owner_kind": "dispatch",
                "external_id": "2204",
                "execution_origin": "dispatch_local",
            },
            False,
        ),
        (
            {
                "owner_kind": "dispatch",
                "external_id": "recovered-pr:2204",
                "execution_origin": None,
            },
            False,
        ),
        (
            {
                "owner_kind": "dispatch",
                "external_id": "2204",
                "external_url": "PR#2204",
                "execution_origin": None,
                "launch_attempt_id": None,
                "launch_target": None,
                "launch_phase": None,
            },
            False,
        ),
        (
            {
                "owner_kind": "dispatch",
                "external_id": "2204",
                "external_url": "PR#2204",
                "execution_origin": None,
                "launch_attempt_id": "att-1",
            },
            True,
        ),
        (
            {
                "owner_kind": "dispatch",
                "external_id": "cloud-run-abc",
                "external_url": "https://example.test/runs/abc",
                "execution_origin": None,
            },
            True,
        ),
    ],
)
def test_is_managed_external_execution_branches(tmp_path, overrides, expected):
    from orchestune.dispatch.external_execution import (
        is_external_execution,
        is_managed_external_execution,
    )
    from orchestune.ledger.active_records import (
        is_managed_external_execution as ledger_is_managed_external_execution,
    )
    from tests.dispatch_test_support import replace_flat

    active = replace_flat(_active(worktree_path=str(tmp_path / "wt")), **overrides)
    assert is_managed_external_execution(active) is expected
    assert ledger_is_managed_external_execution(active) is expected
    assert is_external_execution(active) is expected


@pytest.mark.parametrize(
    ("pid", "external_id", "expected_origin"),
    [
        (None, "cloud-sess-1", "dispatch_external"),
        (12345, None, "dispatch_local"),
        (None, None, None),
    ],
)
def test_build_active_worktree_from_launch_sets_execution_origin(
    tmp_path, fake_forge, pid, external_id, expected_origin
):
    from types import SimpleNamespace

    from orchestune.dispatch.launch.service import (
        TaskLaunchPlan,
        _build_active_worktree_from_launch,
    )

    config = _config(tmp_path, fake_forge)
    reservation = _active(issue_number=280, worktree_path=str(tmp_path / "wt"))
    run_state = RunState(active_worktrees={"280": reservation})
    task = SimpleNamespace(
        issue_number=280,
        subtask_id="task-a",
        title="Test",
        footprint=["orchestune/a.py"],
        execution_profile=None,
        status_labels=(),
    )
    plan = TaskLaunchPlan(
        task=task,
        branch_name="task/issue-280",
        base_branch_for_launch="origin/main",
        base_branch_for_state="origin/main",
    )
    launch = SimpleNamespace(
        pid=pid,
        dispatch_started_at=10.0,
        external_id=external_id,
        external_url="https://example.test/1" if external_id else None,
        launch_attempt_id="att-1" if external_id else None,
        launch_target=None,
        launch_log_path=None,
        launch_log_offset=None,
        branch="task/issue-280",
        worktree_path=str(tmp_path / "wt"),
        base_ref="origin/main",
    )

    built = _build_active_worktree_from_launch(
        task, plan, launch, run_state, 10.0, config
    )
    assert built.launch.execution_origin == expected_origin


def test_active_from_attempt_sets_dispatch_external_origin(tmp_path, fake_forge):
    from types import SimpleNamespace

    from orchestune.dispatch.attempt_record import LaunchAttempt
    from orchestune.dispatch.launch.attempts import active_from_attempt

    config = _config(tmp_path, fake_forge)
    fake_forge.get_issue.return_value = None
    task = SimpleNamespace(
        issue_number=280,
        subtask_id="task-a",
        title="Test",
        footprint=["orchestune/a.py"],
        execution_profile=None,
        status_labels=(),
    )
    attempt = LaunchAttempt(
        attempt_id="att-1",
        target="cloud",
        phase="launched",
        branch="task/issue-280",
        base_branch="origin/main",
        started_at=10.0,
        external_id="cloud-sess-1",
        external_url="https://example.test/1",
    )
    active = active_from_attempt(attempt, task, config)
    assert active.launch.execution_origin == "dispatch_external"
