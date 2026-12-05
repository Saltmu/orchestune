"""#512: ゾンビ／タイムアウト回収による再投入の回数上限テスト。

`--task-timeout-seconds` に正の値を設定していても、回収されたタスクは
タスクごとのカウンタを持たないまま `status:queued` へ戻され続けていた
（終端のない経路）。上限を超えた場合に `status:blocked-human-review`
へ遷移して停止することを検証する。
"""

from dataclasses import replace
from unittest.mock import patch

import pytest

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.gc.zombies import (
    ZombieOrTimeoutReclaim,
    _apply_zombie_or_timeout_reclaim,
)
from orchestune.ledger.run_state import (
    RunState,
    TaskReclaimRecord,
    load_run_state,
)
from tests.conftest import FakeForge
from tests.dispatch_gc_test_support import _in_progress_task as _task
from tests.dispatch_gc_test_support import _reclaim_active as _active
from tests.dispatch_gc_test_support import (
    decide_gc_reclaims as _decide_zombie_or_timeout_reclaims,
)
from tests.dispatch_gc_test_support import (
    run_gc_reclaims as _collect_zombies_and_timeouts,
)

pytestmark = pytest.mark.integration

_NOW = 2_000.0


def _config(tmp_path, **overrides):
    defaults = dict(
        events_log_path=tmp_path / "events.jsonl",
        run_state_path=tmp_path / "run_state.json",
        apply=True,
        zombie_gc=False,
        task_timeout_seconds=60,
        forge=FakeForge(),
    )
    defaults.update(overrides)
    return DispatcherConfig(parent_issue_number=100, **defaults)


def _run_timeout_cycles(run_state, config, cycles, task=None, tmp_path=None):
    """毎サイクル「起動 → タイムアウト → GC回収」を繰り返し、eventを返す。"""
    task = task or _task()
    events = []
    labels: list[tuple[str, str]] = []
    comments: list[str] = []
    forge = config.resolved_forge
    for _ in range(cycles):
        run_state.active_worktrees["280"] = _active(
            worktree_path=str((tmp_path or config.log_dir) / "missing-280")
        )
        with (
            patch("orchestune.dispatch.phase.gc.time.time", return_value=_NOW),
            patch.object(
                forge,
                "add_label",
                side_effect=lambda issue, label: labels.append(("add", label)),
            ),
            patch.object(
                forge,
                "remove_label",
                side_effect=lambda issue, label: labels.append(("remove", label)),
            ),
            patch.object(
                forge,
                "add_comment",
                side_effect=lambda issue, body: comments.append(body),
            ),
        ):
            cycle_events = _collect_zombies_and_timeouts(run_state, {280: task}, config)
        assert len(cycle_events) == 1
        events.append(cycle_events[0])
    return events, labels, comments


class TestReclaimRetryBound:
    def test_repeated_timeout_reclaims_stop_at_the_limit(self, tmp_path):
        """再現テスト(#512): 既定の上限を超えて回収されたタスクは
        `status:queued` へ再投入されず `status:blocked-human-review` で停止する。"""
        run_state = RunState(active_worktrees={})
        config = _config(tmp_path)

        events, labels, _ = _run_timeout_cycles(
            run_state, config, cycles=5, tmp_path=tmp_path
        )

        assert [event.to_dict()["action"] for event in events] == [
            "gc_reclaimed",
            "gc_reclaimed",
            "gc_reclaimed",
            "escalated_reclaim_limit_exceeded",
            "escalated_reclaim_limit_exceeded",
        ]
        assert ("add", "status:blocked-human-review") in labels
        # 上限超過後はもうqueuedへ戻されない
        assert labels.count(("add", "status:queued")) == 3

    def test_reclaims_up_to_the_limit_are_still_requeued(self, tmp_path):
        """境界値: 上限ちょうどまでは従来通りstatus:queuedへ再投入される。"""
        run_state = RunState(active_worktrees={})
        config = _config(tmp_path, max_task_reclaims=2)

        events, labels, _ = _run_timeout_cycles(
            run_state, config, cycles=3, tmp_path=tmp_path
        )

        assert [event.to_dict()["action"] for event in events] == [
            "gc_reclaimed",
            "gc_reclaimed",
            "escalated_reclaim_limit_exceeded",
        ]
        assert [event.to_dict()["reclaim_count"] for event in events] == [1, 2, 3]
        assert labels.count(("add", "status:queued")) == 2
        assert run_state.task_reclaim_counts[280] == TaskReclaimRecord(
            count=3, last_reclaimed_at=_NOW
        )

    def test_zero_limit_escalates_on_the_first_reclaim(self, tmp_path):
        """`max_task_reclaims=0`は「1回目の回収で即エスカレーション」を意味する。"""
        run_state = RunState(active_worktrees={})
        config = _config(tmp_path, max_task_reclaims=0)

        events, labels, _ = _run_timeout_cycles(
            run_state, config, cycles=1, tmp_path=tmp_path
        )

        assert events[0].to_dict()["action"] == "escalated_reclaim_limit_exceeded"
        assert ("add", "status:queued") not in labels

    def test_escalation_transitions_labels_and_reports_reason(self, tmp_path):
        """エスカレーション時に回収回数と理由がIssueへコメントされること。"""
        run_state = RunState(active_worktrees={})
        config = _config(tmp_path, max_task_reclaims=1)

        _, labels, comments = _run_timeout_cycles(
            run_state, config, cycles=2, tmp_path=tmp_path
        )

        assert ("add", "status:blocked-human-review") in labels
        assert ("remove", "status:in-progress") in labels
        escalation_comment = comments[-1]
        assert "2回目" in escalation_comment
        assert "max_task_reclaims=1" in escalation_comment
        assert "timeout exceeded" in escalation_comment

    def test_zombie_reclaims_share_the_same_counter(self, tmp_path):
        """タイムアウトだけでなくゾンビ回収も同じカウンタで拘束される。"""
        run_state = RunState(active_worktrees={})
        config = _config(
            tmp_path,
            zombie_gc=True,
            task_timeout_seconds=0,
            max_task_reclaims=1,
        )
        actions = []
        for _ in range(2):
            # pid不在・worktree不在・started_at不明はゾンビ相当（#383）
            run_state.active_worktrees["280"] = _active(
                started_at=None, worktree_path=str(tmp_path / "missing-280")
            )
            with (
                patch.object(config.resolved_forge, "add_label"),
                patch.object(config.resolved_forge, "remove_label"),
                patch.object(config.resolved_forge, "add_comment"),
            ):
                events = _collect_zombies_and_timeouts(
                    run_state, {280: _task()}, config
                )
            assert events[0].to_dict()["reason"] == "process disappeared"
            actions.append(events[0].to_dict()["action"])

        assert actions == ["gc_reclaimed", "escalated_reclaim_limit_exceeded"]

    def test_already_escalated_task_is_not_counted(self, tmp_path):
        """既に人間の確認待ちのタスクは再投入されないため回数にも数えない。"""
        active = _active(worktree_path=str(tmp_path / "missing-280"))
        run_state = RunState(active_worktrees={"280": active})
        config = _config(tmp_path)
        reclaim = ZombieOrTimeoutReclaim(
            key="280",
            active=active,
            subtask_id="task-a",
            reason="timeout exceeded",
            is_timeout=True,
            process_alive=False,
            status_labels=("status:blocked-human-review", "status:in-progress"),
            reclaim_count=1,
            now=_NOW,
        )

        with (
            patch.object(config.resolved_forge, "add_label") as mock_add_label,
            patch.object(config.resolved_forge, "remove_label") as mock_remove_label,
            patch.object(config.resolved_forge, "add_comment"),
        ):
            event = _apply_zombie_or_timeout_reclaim(run_state, reclaim, config)

        mock_add_label.assert_not_called()
        mock_remove_label.assert_not_called()
        assert event is not None
        assert event.to_dict()["action"] == "gc_reclaimed"
        assert event.to_dict()["reclaim_count"] == 0
        assert run_state.task_reclaim_counts == {}

    def test_dry_run_reports_escalation_without_touching_the_ledger(self, tmp_path):
        """dry runでは台帳を変更しないが、イベントは適用時と同じ判定を返す。"""
        active = _active(worktree_path=str(tmp_path / "missing-280"))
        run_state = RunState(
            active_worktrees={"280": active},
            task_reclaim_counts={
                280: TaskReclaimRecord(count=3, last_reclaimed_at=1.0)
            },
        )
        config = _config(tmp_path, apply=False)

        with patch("orchestune.dispatch.phase.gc.time.time", return_value=_NOW):
            events = _collect_zombies_and_timeouts(run_state, {280: _task()}, config)

        assert events[0].to_dict()["action"] == "escalated_reclaim_limit_exceeded"
        assert events[0].to_dict()["reclaim_count"] == 4
        assert run_state.task_reclaim_counts[280] == TaskReclaimRecord(
            count=3, last_reclaimed_at=1.0
        )
        assert run_state.active_worktrees == {"280": active}

    def test_reclaim_count_is_persisted_before_the_label_transition(self, tmp_path):
        """PR#520レビュー2巡目対応(Codex P2): `status:queued`を露出させる前に、
        回収回数がディスクへ書かれていること（ローカル先行）。

        逆順だと、ラベル遷移後・サイクル終端の保存前に落ちた場合に
        `run_state.json`へ回数が残らず、次サイクルのstaleエントリ破棄経由で
        回収を数えないまま再起動できてしまう。
        """
        active = _active(worktree_path=str(tmp_path / "missing-280"))
        run_state = RunState(active_worktrees={"280": active})
        config = _config(tmp_path)
        persisted: list[dict] = []

        def _record_persisted(issue_number, label):
            persisted.append(load_run_state(config.run_state_path).task_reclaim_counts)

        with (
            patch("orchestune.dispatch.phase.gc.time.time", return_value=_NOW),
            patch.object(
                config.resolved_forge, "add_label", side_effect=_record_persisted
            ),
            patch.object(
                config.resolved_forge,
                "remove_label",
                side_effect=_record_persisted,
            ),
            patch.object(config.resolved_forge, "add_comment"),
        ):
            _collect_zombies_and_timeouts(run_state, {280: _task()}, config)

        assert persisted
        # ラベル遷移の時点では「予約中（pending）」として載っている
        assert persisted[0] == {
            280: TaskReclaimRecord(count=1, last_reclaimed_at=_NOW, pending=True)
        }

    def test_reclaim_is_skipped_when_the_ledger_cannot_be_persisted(
        self, tmp_path, capsys
    ):
        """永続化に失敗した回収はfail-closedで見送り、プロセスkill・worktree削除・
        ラベル遷移のいずれの副作用も起こさない（記録が先、破壊は後）。"""
        worktree = tmp_path / "wt-280"
        worktree.mkdir()
        active = _active(worktree_path=str(worktree), pid=4_204_242)
        run_state = RunState(active_worktrees={"280": active})
        config = _config(tmp_path)

        with (
            patch("orchestune.dispatch.phase.gc.time.time", return_value=_NOW),
            patch(
                "orchestune.dispatch.gc.zombies.is_process_alive",
                autospec=True,
                return_value=True,
            ),
            patch(
                "orchestune.dispatch.execution_repair.is_process_alive",
                autospec=True,
                return_value=True,
            ),
            patch(
                "orchestune.dispatch.gc.zombies.save_run_state",
                autospec=True,
                side_effect=OSError("no space left on device"),
            ),
            patch("orchestune.dispatch.gc.zombies.os.kill") as mock_kill,
            patch(
                "orchestune.dispatch.gc.zombies.backup_wip_commit", autospec=True
            ) as mock_backup,
            patch(
                "orchestune.dispatch.gc.zombies.remove_worktree", autospec=True
            ) as mock_remove_worktree,
            patch.object(config.resolved_forge, "add_label") as mock_add_label,
            patch.object(config.resolved_forge, "remove_label") as mock_remove_label,
            patch.object(config.resolved_forge, "add_comment") as mock_add_comment,
        ):
            events = _collect_zombies_and_timeouts(run_state, {280: _task()}, config)

        assert events == []
        mock_kill.assert_not_called()
        mock_backup.assert_not_called()
        mock_remove_worktree.assert_not_called()
        mock_add_label.assert_not_called()
        mock_remove_label.assert_not_called()
        mock_add_comment.assert_not_called()
        # 次サイクルでやり直せるよう、台帳もactiveエントリもそのまま残す
        assert run_state.task_reclaim_counts == {}
        assert run_state.active_worktrees == {"280": active}
        assert "no space left on device" in capsys.readouterr().err

    def test_failed_persist_restores_a_previous_reclaim_count(self, tmp_path):
        """永続化に失敗しても、既存の回数をインクリメント後の値で汚さない。"""
        active = _active(worktree_path=str(tmp_path / "missing-280"))
        # #1279: 回収とは別枠の予算も含め、元のレコード全体へ戻る。
        previous = TaskReclaimRecord(
            count=1,
            last_reclaimed_at=1.0,
            early_death_retry_count=2,
            early_death_retry_at=5.0,
            review_timeout_retry_count=1,
            review_timeout_retry_pending=True,
            usage_limit_retry_count=1,
            usage_limit_retry_run="claim-1",
        )
        snapshot = replace(previous)
        run_state = RunState(
            active_worktrees={"280": active},
            task_reclaim_counts={280: previous},
        )
        config = _config(tmp_path)

        with (
            patch("orchestune.dispatch.phase.gc.time.time", return_value=_NOW),
            patch(
                "orchestune.dispatch.gc.zombies.save_run_state",
                autospec=True,
                side_effect=OSError("boom"),
            ),
            patch.object(config.resolved_forge, "add_label"),
            patch.object(config.resolved_forge, "remove_label"),
            patch.object(config.resolved_forge, "add_comment"),
        ):
            _collect_zombies_and_timeouts(run_state, {280: _task()}, config)

        assert run_state.task_reclaim_counts == {280: snapshot}
        assert previous == snapshot

    def _reclaim_with_failing_backup(self, tmp_path, run_state, config):
        worktree = tmp_path / "wt-280"
        worktree.mkdir(exist_ok=True)
        run_state.active_worktrees["280"] = _active(worktree_path=str(worktree))
        comments: list[str] = []
        with (
            patch("orchestune.dispatch.phase.gc.time.time", return_value=_NOW),
            patch(
                "orchestune.dispatch.gc.zombies.backup_wip_commit",
                autospec=True,
                return_value="fatal: unable to write new index file",
            ),
            patch(
                "orchestune.dispatch.gc.zombies.remove_worktree", autospec=True
            ) as mock_remove_worktree,
            patch.object(config.resolved_forge, "add_label") as mock_add_label,
            patch.object(config.resolved_forge, "remove_label"),
            patch.object(
                config.resolved_forge,
                "add_comment",
                side_effect=lambda issue, body: comments.append(body),
            ),
        ):
            events = _collect_zombies_and_timeouts(run_state, {280: _task()}, config)
        return events, comments, mock_add_label, mock_remove_worktree

    def test_repeated_wip_backup_failures_escalate_at_the_limit(self, tmp_path):
        """PR#520レビュー3巡目対応(Codex P1): WIPバックアップが失敗し続けるタスクも
        上限で終端する（status:in-progressのままクオータを占有し続けない）。"""
        run_state = RunState(active_worktrees={})
        config = _config(tmp_path, max_task_reclaims=1)

        # 1巡目: 従来どおりスキップ（コメントのみ、帳簿エントリは保持）
        events, comments, mock_add_label, mock_remove_worktree = (
            self._reclaim_with_failing_backup(tmp_path, run_state, config)
        )
        assert events == []
        mock_add_label.assert_not_called()
        mock_remove_worktree.assert_not_called()
        assert "一時スキップ" in comments[0]
        assert "280" in run_state.active_worktrees

        # 2巡目: 上限超過につき人間の確認へ回す
        events, comments, mock_add_label, mock_remove_worktree = (
            self._reclaim_with_failing_backup(tmp_path, run_state, config)
        )
        assert [event.to_dict()["action"] for event in events] == [
            "escalated_reclaim_limit_exceeded"
        ]
        mock_add_label.assert_called_once_with(280, "status:blocked-human-review")
        # 未コミットの作業データを守るため、worktreeは削除しない
        mock_remove_worktree.assert_not_called()
        assert (tmp_path / "wt-280").exists()
        # 帳簿エントリは解放し、クオータを占有し続けない
        assert run_state.active_worktrees == {}
        assert "worktreeは削除せずに残しています" in comments[0]
        assert "fatal: unable to write new index file" in comments[0]

    def test_github_failure_leaves_the_entry_reclaimable_next_cycle(self, tmp_path):
        """PR#520レビュー7巡目対応(Codex P1): GitHubへの反映が失敗しても、
        帳簿エントリがスロットを占有し続けない。

        ローカルプロセスが消え、worktreeが削除済みなので、タイムアウト判定が無効な構成では
        `started_at`を未知へ落として#383のゾンビ復旧経路に載せる。
        """
        worktree = tmp_path / "wt-280"
        worktree.mkdir()
        active = _active(worktree_path=str(worktree), pid=4_204_242)
        run_state = RunState(active_worktrees={"280": active})
        config = _config(
            tmp_path,
            zombie_gc=True,
            task_timeout_seconds=0,
            max_task_reclaims=0,
        )

        with (
            patch("orchestune.dispatch.phase.gc.time.time", return_value=_NOW),
            patch(
                "orchestune.dispatch.gc.zombies.is_process_alive",
                autospec=True,
                return_value=False,
            ),
            patch(
                "orchestune.dispatch.execution_repair.is_process_alive",
                autospec=True,
                return_value=False,
            ),
            patch(
                "orchestune.dispatch.gc.zombies.backup_wip_commit",
                autospec=True,
                return_value=None,
            ),
            patch("orchestune.dispatch.gc.zombies.remove_worktree", autospec=True),
            patch.object(
                config.resolved_forge,
                "add_label",
                side_effect=RuntimeError("gh: API is unavailable"),
            ),
            patch.object(config.resolved_forge, "remove_label"),
            patch.object(config.resolved_forge, "add_comment"),
        ):
            events = _collect_zombies_and_timeouts(run_state, {280: _task()}, config)

        assert events == []
        # エントリは残したまま、次サイクルのゾンビ判定で再び拾える。
        assert set(run_state.active_worktrees) == {"280"}
        assert run_state.active_worktrees["280"].launch.started_at is None
        # 回数は永続化済みのまま（二重には数えない）
        persisted = load_run_state(config.run_state_path)
        assert persisted.task_reclaim_counts[280].count == 1
        assert persisted.active_worktrees["280"].launch.started_at is None

    def test_github_failure_marks_for_retry_even_with_timeouts_enabled(self, tmp_path):
        """PR#520レビュー8巡目対応(Codex P2): タイムアウトが有効な構成でも印を付ける。

        started_atを残すと、GCフェーズより先に走る`_rule_completed`が
        「プロセス停止 + worktree不在」を完了とみなし、記録済みの回収を再試行せず
        `completed_no_commits`として即エスカレーションしてしまう。
        """
        worktree = tmp_path / "wt-280"
        worktree.mkdir()
        active = _active(worktree_path=str(worktree))
        run_state = RunState(active_worktrees={"280": active})
        config = _config(tmp_path, task_timeout_seconds=60, max_task_reclaims=0)

        with (
            patch("orchestune.dispatch.phase.gc.time.time", return_value=_NOW),
            patch(
                "orchestune.dispatch.gc.zombies.is_process_alive",
                autospec=True,
                return_value=False,
            ),
            patch(
                "orchestune.dispatch.execution_repair.is_process_alive",
                autospec=True,
                return_value=False,
            ),
            patch(
                "orchestune.dispatch.gc.zombies.backup_wip_commit",
                autospec=True,
                return_value=None,
            ),
            patch("orchestune.dispatch.gc.zombies.remove_worktree", autospec=True),
            patch.object(
                config.resolved_forge,
                "add_label",
                side_effect=RuntimeError("gh: API is unavailable"),
            ),
            patch.object(config.resolved_forge, "remove_label"),
            patch.object(config.resolved_forge, "add_comment"),
        ):
            events = _collect_zombies_and_timeouts(run_state, {280: _task()}, config)

        assert events == []
        assert run_state.active_worktrees["280"].launch.started_at is None

    def test_github_failure_keeps_started_at_while_the_process_is_alive(self, tmp_path):
        """killに失敗してプロセスが生き残っている場合は開始時刻を壊さない。

        ゾンビ判定はプロセス停止が前提で拾えないため、started_atを消すと
        タイムアウト判定まで無効化してしまう。
        """
        worktree = tmp_path / "wt-280"
        worktree.mkdir()
        active = _active(worktree_path=str(worktree), pid=4_204_242)
        run_state = RunState(active_worktrees={"280": active})
        config = _config(tmp_path, task_timeout_seconds=60, max_task_reclaims=0)

        with (
            patch("orchestune.dispatch.phase.gc.time.time", return_value=_NOW),
            patch(
                "orchestune.dispatch.gc.zombies.is_process_alive",
                autospec=True,
                return_value=True,
            ),
            patch(
                "orchestune.dispatch.execution_repair.is_process_alive",
                autospec=True,
                return_value=True,
            ),
            patch("orchestune.dispatch.gc.zombies.os.kill"),
            patch(
                "orchestune.dispatch.gc.zombies.backup_wip_commit",
                autospec=True,
                return_value=None,
            ),
            patch("orchestune.dispatch.gc.zombies.remove_worktree", autospec=True),
            patch.object(
                config.resolved_forge,
                "add_label",
                side_effect=RuntimeError("gh: API is unavailable"),
            ),
            patch.object(config.resolved_forge, "remove_label"),
            patch.object(config.resolved_forge, "add_comment"),
        ):
            events = _collect_zombies_and_timeouts(run_state, {280: _task()}, config)

        assert events == []
        assert (
            run_state.active_worktrees["280"].launch.started_at
            == active.launch.started_at
        )

    def test_settled_reclaim_is_persisted_immediately(self, tmp_path):
        """PR#520レビュー9巡目対応(Codex P1): 反映成功後の帳簿エントリ削除を、
        サイクル終端の保存を待たずにその場で永続化する。

        `status:blocked-human-review`のIssueは`_fetch_issues`の取得対象外のため、
        エントリだけが残るとstale判定にもゾンビ判定にも掛からず、同時実行スロットを
        永久に占有してしまう。
        """
        active = _active(worktree_path=str(tmp_path / "missing-280"))
        run_state = RunState(active_worktrees={"280": active})
        config = _config(tmp_path, max_task_reclaims=0)

        with (
            patch("orchestune.dispatch.phase.gc.time.time", return_value=_NOW),
            patch.object(config.resolved_forge, "add_label"),
            patch.object(config.resolved_forge, "remove_label"),
            patch.object(config.resolved_forge, "add_comment"),
        ):
            events = _collect_zombies_and_timeouts(run_state, {280: _task()}, config)

        assert events[0].to_dict()["action"] == "escalated_reclaim_limit_exceeded"
        persisted = load_run_state(config.run_state_path)
        assert persisted.active_worktrees == {}
        assert persisted.task_reclaim_counts[280].pending is False

    def test_github_failure_retry_reuses_the_reserved_count(self, tmp_path):
        """PR#520レビュー9巡目対応(Codex P2): 反映に失敗した回収の再試行は、
        同じ回数を再利用して枠を二重に消費しない。

        一時的なAPI障害の再試行で`status:queued`への差し戻しが一度も起きないまま
        上限に達してしまうと、「再投入の回数」を拘束するという仕様に反する。
        """
        config = _config(tmp_path, max_task_reclaims=1)
        run_state = RunState(active_worktrees={})
        failing = patch.object(
            config.resolved_forge,
            "add_label",
            side_effect=RuntimeError("gh: API is unavailable"),
        )

        # 3サイクル連続で反映に失敗しても、予約された回数は1のまま
        for _ in range(3):
            run_state.active_worktrees["280"] = _active(
                worktree_path=str(tmp_path / "missing-280")
            )
            with (
                patch("orchestune.dispatch.phase.gc.time.time", return_value=_NOW),
                failing,
                patch.object(config.resolved_forge, "remove_label"),
                patch.object(config.resolved_forge, "add_comment"),
            ):
                assert (
                    _collect_zombies_and_timeouts(run_state, {280: _task()}, config)
                    == []
                )
            assert run_state.task_reclaim_counts[280] == TaskReclaimRecord(
                count=1, last_reclaimed_at=_NOW, pending=True
            )

        # 復旧後の再試行は1回目の再投入として成立する（エスカレーションしない）
        run_state.active_worktrees["280"] = _active(
            worktree_path=str(tmp_path / "missing-280")
        )
        labels: list[tuple[str, str]] = []
        with (
            patch("orchestune.dispatch.phase.gc.time.time", return_value=_NOW),
            patch.object(
                config.resolved_forge,
                "add_label",
                side_effect=lambda issue, label: labels.append(("add", label)),
            ),
            patch.object(config.resolved_forge, "remove_label"),
            patch.object(config.resolved_forge, "add_comment"),
        ):
            events = _collect_zombies_and_timeouts(run_state, {280: _task()}, config)

        assert [event.to_dict()["action"] for event in events] == ["gc_reclaimed"]
        assert ("add", "status:queued") in labels
        assert run_state.task_reclaim_counts[280] == TaskReclaimRecord(
            count=1, last_reclaimed_at=_NOW, pending=False
        )

    def test_stale_label_removal_failure_still_releases_the_entry(self, tmp_path):
        """PR#520レビュー16巡目対応(Codex P1): 終端ラベルが付いた瞬間に確定させる。

        `status:blocked-human-review`の付与に成功して`status:in-progress`の除去が
        失敗した場合、Issueは両方のラベルを持つため以後もin-progressとして
        発見され続ける。ここで確定させないと、毎サイクル同じエスカレーションを
        再試行しながらクオータを占有してしまう。
        """
        active = _active(worktree_path=str(tmp_path / "missing-280"))
        run_state = RunState(active_worktrees={"280": active})
        config = _config(tmp_path, max_task_reclaims=0)

        with (
            patch("orchestune.dispatch.phase.gc.time.time", return_value=_NOW),
            patch.object(config.resolved_forge, "add_label"),
            patch.object(
                config.resolved_forge,
                "remove_label",
                side_effect=RuntimeError("gh: label removal failed"),
            ),
            patch.object(config.resolved_forge, "add_comment"),
        ):
            events = _collect_zombies_and_timeouts(run_state, {280: _task()}, config)

        assert [event.to_dict()["action"] for event in events] == [
            "escalated_reclaim_limit_exceeded"
        ]
        assert run_state.active_worktrees == {}
        persisted = load_run_state(config.run_state_path)
        assert persisted.active_worktrees == {}
        assert persisted.task_reclaim_counts[280].pending is False

    def test_comment_failure_after_escalation_settles_and_releases(self, tmp_path):
        """PR#520レビュー12巡目対応(Codex P1): エスカレーションのコメントだけが
        失敗しても、ラベルが付いた時点で予約を確定しエントリを解放する。

        ここを確定させないと、次サイクルでは当該Issueが取得対象外
        （status:blocked-human-review）となり`already_escalated`にも該当しないため、
        エスカレーションを延々と再試行しながらクオータを占有し続けてしまう。
        """
        active = _active(worktree_path=str(tmp_path / "missing-280"))
        run_state = RunState(active_worktrees={"280": active})
        config = _config(tmp_path, max_task_reclaims=0)
        labels: list[tuple[str, str]] = []

        with (
            patch("orchestune.dispatch.phase.gc.time.time", return_value=_NOW),
            patch.object(
                config.resolved_forge,
                "add_label",
                side_effect=lambda issue, label: labels.append(("add", label)),
            ),
            patch.object(config.resolved_forge, "remove_label"),
            patch.object(
                config.resolved_forge,
                "add_comment",
                side_effect=RuntimeError("gh: comment failed"),
            ),
        ):
            events = _collect_zombies_and_timeouts(run_state, {280: _task()}, config)

        assert [event.to_dict()["action"] for event in events] == [
            "escalated_reclaim_limit_exceeded"
        ]
        assert ("add", "status:blocked-human-review") in labels
        assert run_state.active_worktrees == {}
        persisted = load_run_state(config.run_state_path)
        assert persisted.active_worktrees == {}
        assert persisted.task_reclaim_counts[280].pending is False

    def test_comment_failure_after_requeue_still_settles_the_count(self, tmp_path):
        """PR#520レビュー10巡目対応(Codex P2): `status:queued`が見えた時点で予約を
        確定させる。

        予約を`pending`のまま残すと、次サイクルでstaleエントリが破棄されて
        タスクが再起動され、その回収が同じ回数を再利用してしまうため、コメント
        投稿の失敗1回につき起動枠が1回増えてしまう。
        """
        active = _active(worktree_path=str(tmp_path / "missing-280"))
        run_state = RunState(active_worktrees={"280": active})
        config = _config(tmp_path)
        labels: list[tuple[str, str]] = []

        with (
            patch("orchestune.dispatch.phase.gc.time.time", return_value=_NOW),
            patch.object(
                config.resolved_forge,
                "add_label",
                side_effect=lambda issue, label: labels.append(("add", label)),
            ),
            patch.object(config.resolved_forge, "remove_label"),
            patch.object(
                config.resolved_forge,
                "add_comment",
                side_effect=RuntimeError("gh: comment failed"),
            ),
        ):
            events = _collect_zombies_and_timeouts(run_state, {280: _task()}, config)

        # 再投入は成立しているので回収イベントを返し、予約も確定させる
        assert [event.to_dict()["action"] for event in events] == ["gc_reclaimed"]
        assert ("add", "status:queued") in labels
        assert run_state.active_worktrees == {}
        assert run_state.task_reclaim_counts[280] == TaskReclaimRecord(
            count=1, last_reclaimed_at=_NOW, pending=False
        )
        persisted = load_run_state(config.run_state_path)
        assert persisted.task_reclaim_counts[280].pending is False

    def test_backup_failure_settles_even_when_the_comment_fails(self, tmp_path):
        """PR#520レビュー13巡目対応(Codex P1): 通知の成否と関係なく1回分を確定する。

        予約を`pending`のまま残すと、コメント投稿が失敗し続ける環境では次サイクルが
        同じ回数を再利用して上限に到達できず、dirty worktreeを抱えたタスクが
        クオータを占有し続けてしまう。
        """
        worktree = tmp_path / "wt-280"
        worktree.mkdir()
        run_state = RunState(
            active_worktrees={"280": _active(worktree_path=str(worktree))}
        )
        config = _config(tmp_path, max_task_reclaims=3)

        with (
            patch("orchestune.dispatch.phase.gc.time.time", return_value=_NOW),
            patch(
                "orchestune.dispatch.gc.zombies.backup_wip_commit",
                autospec=True,
                return_value="fatal: unable to write new index file",
            ),
            patch.object(
                config.resolved_forge,
                "add_comment",
                side_effect=RuntimeError("gh: comment permission denied"),
            ),
        ):
            assert (
                _collect_zombies_and_timeouts(run_state, {280: _task()}, config) == []
            )

        assert run_state.task_reclaim_counts[280] == TaskReclaimRecord(
            count=1, last_reclaimed_at=_NOW, pending=False
        )
        assert (
            load_run_state(config.run_state_path).task_reclaim_counts[280].pending
            is False
        )
        # worktreeもエントリも残す（未コミットの作業を守るため）
        assert set(run_state.active_worktrees) == {"280"}
        assert worktree.exists()

    def test_backup_failure_escalation_releases_on_label_success(self, tmp_path):
        """上限超過時は、コメントが失敗してもラベル付与の時点でエントリを解放する。"""
        worktree = tmp_path / "wt-280"
        worktree.mkdir()
        run_state = RunState(
            active_worktrees={"280": _active(worktree_path=str(worktree))}
        )
        config = _config(tmp_path, max_task_reclaims=0)
        labels: list[tuple[str, str]] = []

        with (
            patch("orchestune.dispatch.phase.gc.time.time", return_value=_NOW),
            patch(
                "orchestune.dispatch.gc.zombies.backup_wip_commit",
                autospec=True,
                return_value="fatal: unable to write new index file",
            ),
            patch.object(
                config.resolved_forge,
                "add_label",
                side_effect=lambda issue, label: labels.append(("add", label)),
            ),
            patch.object(config.resolved_forge, "remove_label"),
            patch.object(
                config.resolved_forge,
                "add_comment",
                side_effect=RuntimeError("gh: comment permission denied"),
            ),
        ):
            events = _collect_zombies_and_timeouts(run_state, {280: _task()}, config)

        assert [event.to_dict()["action"] for event in events] == [
            "escalated_reclaim_limit_exceeded"
        ]
        assert ("add", "status:blocked-human-review") in labels
        assert run_state.active_worktrees == {}
        assert worktree.exists()

    def test_backup_failure_escalation_retries_when_the_label_fails(self, tmp_path):
        """ラベルすら付けられない場合は、回数だけ確定させて次サイクルで再試行する。"""
        worktree = tmp_path / "wt-280"
        worktree.mkdir()
        run_state = RunState(
            active_worktrees={"280": _active(worktree_path=str(worktree))}
        )
        config = _config(tmp_path, max_task_reclaims=0)

        with (
            patch("orchestune.dispatch.phase.gc.time.time", return_value=_NOW),
            patch(
                "orchestune.dispatch.gc.zombies.backup_wip_commit",
                autospec=True,
                return_value="fatal: unable to write new index file",
            ),
            patch.object(
                config.resolved_forge,
                "add_label",
                side_effect=RuntimeError("gh: API is unavailable"),
            ),
            patch.object(config.resolved_forge, "remove_label"),
            patch.object(config.resolved_forge, "add_comment"),
        ):
            events = _collect_zombies_and_timeouts(run_state, {280: _task()}, config)

        assert events == []
        assert set(run_state.active_worktrees) == {"280"}
        assert run_state.task_reclaim_counts[280].pending is False

    def test_backup_failure_settles_the_reserved_count(self, tmp_path):
        """バックアップ失敗によるスキップは1回分を使い切る（上限で終端させるため）。"""
        worktree = tmp_path / "wt-280"
        worktree.mkdir()
        run_state = RunState(
            active_worktrees={"280": _active(worktree_path=str(worktree))}
        )
        config = _config(tmp_path, max_task_reclaims=3)

        with (
            patch("orchestune.dispatch.phase.gc.time.time", return_value=_NOW),
            patch(
                "orchestune.dispatch.gc.zombies.backup_wip_commit",
                autospec=True,
                return_value="fatal: unable to write new index file",
            ),
            patch.object(config.resolved_forge, "add_comment"),
        ):
            assert (
                _collect_zombies_and_timeouts(run_state, {280: _task()}, config) == []
            )

        assert run_state.task_reclaim_counts[280] == TaskReclaimRecord(
            count=1, last_reclaimed_at=_NOW, pending=False
        )

    def test_decide_layer_does_not_mutate_the_ledger(self, tmp_path):
        """decide層は副作用を持たない（台帳の更新はapply層の責務）。"""
        active = _active(worktree_path=str(tmp_path / "missing-280"))
        run_state = RunState(active_worktrees={"280": active})
        config = _config(tmp_path)

        reclaims = _decide_zombie_or_timeout_reclaims(
            run_state, {280: _task()}, config, None, _NOW
        )

        assert len(reclaims) == 1
        assert reclaims[0].reclaim_count == 1
        assert reclaims[0].escalate is False
        assert run_state.task_reclaim_counts == {}
