import pytest

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.ledger.run_state import RunState
from orchestune.worktree_ops import preparation
from tests.conftest import make_issue, real_claim_fn
from tests.dispatch_launch_persistence_support import (
    _configure_checkpoint_api,
    _task,
)

pytestmark = pytest.mark.integration


class TestApplyTaskLaunchesLaunchHistoryCrashSafety:
    """#519レビュー指摘(P1/P2): 親Issueへのリモート書き込みが、既存の
    クラッシュ安全順序（ローカル確定 → GitHub反映）を迂回してはならない。
    また親ごとのストアへ、他の親の起動履歴を混ぜてはならない。
    """

    def _launch_plan(self, tmp_path, forge=None):
        from orchestune.dispatch.launch.service import TaskLaunchPlan
        from orchestune.dispatch.targets import (
            LocalProcessDispatchTarget,
            default_dry_run_command_builder,
        )

        task = _task(1, subtask_id="task-1", forge=forge)
        plans = [TaskLaunchPlan(task, "claude/issue-1-task-1", None, "origin/main")]
        dispatch_target = LocalProcessDispatchTarget(
            default_dry_run_command_builder, log_dir=tmp_path / "logs"
        )
        return plans, dispatch_target

    def _run(self, tmp_path, run_state, now, forge, *, run_state_path=None):
        from unittest.mock import MagicMock, patch

        from orchestune.dispatch.launch.service import _apply_task_launches

        _configure_checkpoint_api(forge)
        plans, dispatch_target = self._launch_plan(tmp_path)
        config = DispatcherConfig(
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=run_state_path or (tmp_path / "run_state.json"),
            worktree_root=tmp_path / "worktrees",
            dispatch_target=dispatch_target,
            parent_issue_number=100,
            forge=forge,
        )
        with (
            patch(
                "orchestune.worktree_ops.preparation.local_or_remote_branch_exists",
                autospec=True,
                return_value=False,
            ),
            patch("orchestune.infra.git_cli.subprocess.run") as mock_run,
            patch("orchestune.dispatch.targets.subprocess.Popen") as mock_popen,
            patch.object(
                preparation,
                "resolve_worktree_head_sha",
                return_value="a" * 40,
            ),
        ):
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            mock_popen.return_value.pid = 4_201_234
            _apply_task_launches(
                plans, run_state, now, config, claim_fn=real_claim_fn(config)
            )

    def test_reserves_the_slot_before_launching(self, tmp_path, fake_forge):
        """#519レビュー2巡目(P1): レート制限の永続化は「使う前に予約する」
        順序でなければならない。起動後に書いて失敗を握り潰すと、ステートレス
        ランナーでは「エージェントは起動済みだが親Issueにも消えたrun_stateにも
        記録が無い」状態になり、次サイクルが同じ窓の中でもう1件起動できる——
        この永続化がdurableにしようとしている当の上限が破れる。
        """
        from unittest.mock import MagicMock, patch

        import orchestune.dispatch.launch.service as launch_module
        from orchestune.dispatch.launch.service import _apply_task_launches

        calls: list[str] = []
        forge = MagicMock()
        _configure_checkpoint_api(forge)
        forge.get_issue.side_effect = lambda n: (
            make_issue(number=1, subtask_id="task-1")
            if int(n) == 1
            else MagicMock(body="EPIC body")
        )
        forge.update_issue_body.side_effect = lambda n, *a, **k: calls.append(
            "persist" if int(n) == 100 else "claim-metadata"
        )

        plans, dispatch_target = self._launch_plan(tmp_path, forge=fake_forge)
        config = DispatcherConfig(
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=dispatch_target,
            parent_issue_number=100,
            forge=forge,
        )
        real_launch = launch_module._launch_on_prepared_worktree

        def _record_launch(*args, **kwargs):
            calls.append("launch")
            return real_launch(*args, **kwargs)

        with (
            patch(
                "orchestune.worktree_ops.preparation.local_or_remote_branch_exists",
                autospec=True,
                return_value=False,
            ),
            patch("orchestune.infra.git_cli.subprocess.run") as mock_run,
            patch("orchestune.dispatch.targets.subprocess.Popen") as mock_popen,
            patch.object(
                preparation,
                "resolve_worktree_head_sha",
                return_value="a" * 40,
            ),
            patch(
                "orchestune.dispatch.launch.service._launch_on_prepared_worktree",
                autospec=True,
                side_effect=_record_launch,
            ),
        ):
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            mock_popen.return_value.pid = 4_201_234
            _apply_task_launches(
                plans,
                RunState(active_worktrees={}),
                5_000_000.0,
                config,
                claim_fn=real_claim_fn(config),
            )

        # #943: claim_task経由になったことで、実際のagent起動("launch")の前に
        # claim自身の所有権メタデータ公開("claim-metadata")が挟まるようになった。
        # 検証したい不変条件（起動窓の予約("persist")が実際の起動より先に行われる
        # こと）自体は変わらない。
        assert calls[0] == "persist"
        assert "launch" in calls
        assert calls.index("persist") < calls.index("launch")
        forge.create_issue_comment.assert_called_once()

    def test_fails_closed_and_does_not_launch_when_the_reservation_fails(
        self,
        tmp_path,
        fake_forge,
    ):
        """予約に失敗したら起動しない（fail-closed）。記録できない起動を
        作らないので、上限が緩む方向へは壊れない。タスクはqueuedのまま
        次サイクルで再試行される。"""
        from unittest.mock import MagicMock, patch

        from orchestune.dispatch.launch.service import _apply_task_launches

        forge = MagicMock()
        forge.get_issue.return_value = MagicMock(body="EPIC body")
        forge.update_issue_body.side_effect = RuntimeError("transient GitHub error")

        plans, dispatch_target = self._launch_plan(tmp_path, forge=fake_forge)
        config = DispatcherConfig(
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=dispatch_target,
            parent_issue_number=100,
            forge=forge,
        )
        run_state = RunState(active_worktrees={})

        def _unexpected_claim_fn(*args, **kwargs):
            raise AssertionError(
                "claim_fn must not be called when the launch-history reservation fails"
            )

        with (
            patch(
                "orchestune.worktree_ops.preparation.local_or_remote_branch_exists",
                autospec=True,
                return_value=False,
            ),
            patch("orchestune.infra.git_cli.subprocess.run") as mock_run,
            patch("orchestune.dispatch.targets.subprocess.Popen") as mock_popen,
        ):
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            mock_popen.return_value.pid = 4_201_234
            selected = _apply_task_launches(
                plans,
                run_state,
                5_000_000.0,
                config,
                claim_fn=_unexpected_claim_fn,
            )

        assert selected == []
        assert run_state.active_worktrees == {}
        assert run_state.launch_history == []
        assert not any(
            call.args[1] == "status:in-progress"
            for call in forge.add_label.call_args_list
        )

    def test_releases_the_reservation_when_launch_fails_preflight(
        self, tmp_path, fake_forge
    ):
        """#519レビュー4巡目(P2): 予約が守っているのは**エージェントのクオータ**。
        起動前の決定論的な失敗（不正なブランチ名・worktree作成失敗など）は
        クオータを消費していないので、予約を解放しなければならない。
        さもないと既定(max_launches_per_window=1)では、1件の失敗が同じ親配下の
        全タスクを1時間ブロックしてしまう。
        """
        from unittest.mock import MagicMock

        from orchestune.claim.contracts import (
            ClaimFailure,
            ClaimFailureReason,
            ClaimOutcome,
        )
        from orchestune.dispatch.launch.service import _apply_task_launches
        from orchestune.issue_parsing import launch_history_from_body

        now = 5_000_000.0
        bodies = {"current": "EPIC body"}
        forge = MagicMock()
        forge.get_issue.side_effect = lambda _n: MagicMock(body=bodies["current"])

        def _capture(_n, body):
            bodies["current"] = body

        forge.update_issue_body.side_effect = _capture

        plans, dispatch_target = self._launch_plan(tmp_path, forge=fake_forge)
        config = DispatcherConfig(
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=dispatch_target,
            parent_issue_number=100,
            forge=forge,
        )

        # #943: worktree/branch決定論的失敗はclaim_task自体の失敗
        # （WORKTREE_CREATION_FAILED）として現れるようになった。
        def _failing_claim_fn(request, default_base):
            return ClaimOutcome(
                success=False,
                issue_number=request.issue_number,
                failure=ClaimFailure(
                    reason=ClaimFailureReason.WORKTREE_CREATION_FAILED,
                    message="worktree creation failed",
                ),
            )

        selected = _apply_task_launches(
            plans,
            RunState(active_worktrees={}),
            now,
            config,
            claim_fn=_failing_claim_fn,
        )

        assert selected == []
        assert launch_history_from_body(bodies["current"]) == []

    def test_held_claim_does_not_consume_run_state_launch_history_quota(
        self, tmp_path, fake_forge
    ):
        """#943レビュー対応(Codex P1): claim_task自体がACTIVE_SAVED段階で
        held（providerを一度も呼んでいない）になったケースでは、
        `run_state.launch_history`（`max_launches_per_window`が参照するquota）
        を消費してはならない。誤って消費すると、既定
        （`max_launches_per_window=1`）では他の全タスクが1時間ブロックされる。
        """
        from unittest.mock import MagicMock

        from orchestune.claim.contracts import (
            ClaimFailure,
            ClaimFailureReason,
            ClaimOutcome,
            ClaimStage,
        )
        from orchestune.dispatch.launch.service import _apply_task_launches

        now = 5_000_000.0
        forge = MagicMock()
        forge.get_issue.return_value = MagicMock(body="EPIC body")

        plans, dispatch_target = self._launch_plan(tmp_path, forge=fake_forge)
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=dispatch_target,
            forge=forge,
        )

        def _held_claim_fn(request, default_base):
            return ClaimOutcome(
                success=False,
                issue_number=request.issue_number,
                stage=ClaimStage.ACTIVE_SAVED,
                failure=ClaimFailure(
                    reason=ClaimFailureReason.LABEL_UPDATE_FAILED,
                    message="label update failed",
                ),
            )

        run_state = RunState(active_worktrees={})
        selected = _apply_task_launches(
            plans, run_state, now, config, claim_fn=_held_claim_fn
        )

        assert selected == []
        assert run_state.launch_history == []
        assert not forge.add_label.called

    def test_footprint_overlap_conflict_does_not_consume_quota_or_modify_labels(
        self,
        tmp_path,
        fake_forge,
    ):
        """#1643: footprint overlap during claim launch is held and must not consume quota,
        post failure comments, or modify status labels."""
        from unittest.mock import MagicMock

        from orchestune.claim.contracts import (
            ClaimConflictReason,
            ClaimFailure,
            ClaimFailureReason,
            ClaimOutcome,
        )
        from orchestune.dispatch.launch.service import _apply_task_launches

        now = 5_000_000.0
        forge = MagicMock()
        forge.get_issue.return_value = MagicMock(body="EPIC body")

        plans, dispatch_target = self._launch_plan(tmp_path, forge=fake_forge)
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=dispatch_target,
            forge=forge,
        )

        def _conflict_claim_fn(request, default_base):
            return ClaimOutcome(
                success=False,
                issue_number=request.issue_number,
                claim_id=None,
                failure=ClaimFailure(
                    reason=ClaimFailureReason.CLAIM_CONFLICT,
                    message="Claim conflict with issue #1629: footprint_overlap",
                    conflict_reason=ClaimConflictReason.FOOTPRINT_OVERLAP,
                ),
            )

        run_state = RunState(active_worktrees={})
        selected = _apply_task_launches(
            plans, run_state, now, config, claim_fn=_conflict_claim_fn
        )

        assert selected == []
        assert run_state.launch_history == []
        assert not forge.add_label.called
        assert not forge.add_comment.called

    def test_releases_the_reservation_before_reporting_to_the_forge(
        self, tmp_path, fake_forge
    ):
        """#519レビュー7巡目(P2): 解放をGitHubへの報告より**後**に置くと、
        `transition_status_label`/`add_comment`が一時的なforgeエラーで送出した
        場合に解放へ到達せず、起動していないエージェントの予約が漏れる。
        既定(max_launches_per_window=1)では、その1件が同じ親配下の全タスクを
        1ウィンドウぶんブロックしてしまう。
        """
        from unittest.mock import MagicMock

        from orchestune.claim.contracts import (
            ClaimFailure,
            ClaimFailureReason,
            ClaimOutcome,
        )
        from orchestune.dispatch.launch.service import _apply_task_launches
        from orchestune.issue_parsing import launch_history_from_body

        now = 5_000_000.0
        bodies = {"current": "EPIC body"}
        forge = MagicMock()
        forge.get_issue.side_effect = lambda _n: MagicMock(body=bodies["current"])
        forge.update_issue_body.side_effect = lambda _n, body: bodies.update(
            current=body
        )
        # 起動失敗の報告そのものが失敗する（forge側の一時障害）
        forge.add_label.side_effect = RuntimeError("forge is unavailable")

        plans, dispatch_target = self._launch_plan(tmp_path, forge=fake_forge)
        config = DispatcherConfig(
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=dispatch_target,
            parent_issue_number=100,
            forge=forge,
        )

        def _failing_claim_fn(request, default_base):
            return ClaimOutcome(
                success=False,
                issue_number=request.issue_number,
                failure=ClaimFailure(
                    reason=ClaimFailureReason.WORKTREE_CREATION_FAILED,
                    message="worktree creation failed",
                ),
            )

        with pytest.raises(RuntimeError):
            _apply_task_launches(
                plans,
                RunState(active_worktrees={}),
                now,
                config,
                claim_fn=_failing_claim_fn,
            )

        # 報告が失敗してもクオータは解放済み（次サイクルで再試行できる）
        assert launch_history_from_body(bodies["current"]) == []

    def test_releases_the_reservation_when_launch_raises_unexpected_exception(
        self,
        tmp_path,
        fake_forge,
    ):
        """#568: 起動処理自体（#943以降はclaim_task）が予期せぬ例外（OSErrorや
        クラッシュ等）を送出した場合でも、try/finally (コンテキストマネージャ)
        により確実に予約が解放される。
        """
        from unittest.mock import MagicMock

        from orchestune.dispatch.launch.service import _apply_task_launches
        from orchestune.issue_parsing import launch_history_from_body

        now = 5_000_000.0
        bodies = {"current": "EPIC body"}
        forge = MagicMock()
        forge.get_issue.side_effect = lambda _n: MagicMock(body=bodies["current"])
        forge.update_issue_body.side_effect = lambda _n, body: bodies.update(
            current=body
        )

        plans, dispatch_target = self._launch_plan(tmp_path, forge=fake_forge)
        config = DispatcherConfig(
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=dispatch_target,
            parent_issue_number=100,
            forge=forge,
        )

        def _crashing_claim_fn(request, default_base):
            raise RuntimeError("unexpected crash during worktree creation")

        with pytest.raises(
            RuntimeError, match="unexpected crash during worktree creation"
        ):
            _apply_task_launches(
                plans,
                RunState(active_worktrees={}),
                now,
                config,
                claim_fn=_crashing_claim_fn,
            )

        # 予期せぬ例外で脱出しても、finally でクオータは解放される
        assert launch_history_from_body(bodies["current"]) == []

    def test_keeps_the_reservation_when_launch_succeeds(self, tmp_path):
        """成功時は当然、予約を残す（解放処理が誤って消さないこと）。"""
        from unittest.mock import MagicMock

        from orchestune.issue_parsing import launch_history_from_body

        now = 5_000_000.0
        bodies = {"current": "EPIC body"}
        forge = MagicMock()
        forge.get_issue.side_effect = lambda n: (
            make_issue(number=1, subtask_id="task-1")
            if int(n) == 1
            else MagicMock(body=bodies["current"])
        )

        def _update_issue_body(n, body):
            if int(n) == 100:
                bodies["current"] = body

        forge.update_issue_body.side_effect = _update_issue_body

        self._run(tmp_path, RunState(active_worktrees={}), now, forge)

        assert launch_history_from_body(bodies["current"]) == [now]

    def test_does_not_copy_other_parents_launches_into_this_parent(self, tmp_path):
        """#519レビュー指摘(P2): run_state.launch_historyは複数の親をまたいで
        共有される。親Bのサイクルで、親Aの起動タイムスタンプを親Bの本文へ
        書き込んではならない（永続化される上限は親ごとと文書化しているため）。"""
        from unittest.mock import MagicMock

        from orchestune.issue_parsing import launch_history_from_body

        forge = MagicMock()
        forge.get_issue.side_effect = lambda n: (
            make_issue(number=1, subtask_id="task-1")
            if int(n) == 1
            else MagicMock(body="EPIC body")
        )
        now = 5_000_000.0
        other_parents_launch = now - 60.0

        self._run(
            tmp_path,
            RunState(active_worktrees={}, launch_history=[other_parents_launch]),
            now,
            forge,
        )

        # #943: claim_task経由になったことで、起動対象タスク自身(#1)にも
        # 所有権メタデータ公開のためのupdate_issue_body呼び出しが挟まる。
        # ここで検証したいのは親Issue(#100)の本文なので、その呼び出しを
        # 明示的に選び出す。
        parent_call = next(
            call
            for call in forge.update_issue_body.call_args_list
            if call.args[0] == 100
        )
        written_body = parent_call.args[1]
        assert launch_history_from_body(written_body) == [now]

    def test_appends_to_the_parents_own_persisted_history(self, tmp_path):
        """親自身の既存履歴には追記する（多重集合として重複も保つ）。"""
        from unittest.mock import MagicMock

        from orchestune.issue_parsing import launch_history_from_body

        now = 5_000_000.0
        prior = now - 30.0
        forge = MagicMock()
        forge.get_issue.side_effect = lambda n: (
            make_issue(number=1, subtask_id="task-1")
            if int(n) == 1
            else MagicMock(
                body=(
                    "EPIC\n\n<!-- orchestune:launch-history -->\n"
                    f"```yaml\nlaunch_history:\n- {prior}\n```\n"
                )
            )
        )

        self._run(tmp_path, RunState(active_worktrees={}), now, forge)

        parent_call = next(
            call
            for call in forge.update_issue_body.call_args_list
            if call.args[0] == 100
        )
        written_body = parent_call.args[1]
        assert launch_history_from_body(written_body) == [prior, now]


class TestLaunchReservationContextManager:
    """#568: _launch_reservation コンテキストマネージャ単体の構造的保証を検証する。"""

    def test_launch_reservation_preserves_slot_when_committed(
        self, tmp_path, fake_forge
    ):
        from unittest.mock import MagicMock

        from orchestune.dispatch.launch.service import _launch_reservation
        from orchestune.issue_parsing import launch_history_from_body

        now = 5_000_000.0
        bodies = {"current": "EPIC body"}
        forge = MagicMock()
        forge.get_issue.side_effect = lambda _n: MagicMock(body=bodies["current"])
        forge.update_issue_body.side_effect = lambda _n, body: bodies.update(
            current=body
        )
        config = DispatcherConfig(
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=MagicMock(),
            parent_issue_number=100,
            forge=forge,
        )

        with _launch_reservation(now, config) as commit:
            assert launch_history_from_body(bodies["current"]) == [now]
            commit()

        assert launch_history_from_body(bodies["current"]) == [now]

    def test_launch_reservation_releases_slot_when_not_committed(
        self, tmp_path, fake_forge
    ):
        from unittest.mock import MagicMock

        from orchestune.dispatch.launch.service import _launch_reservation
        from orchestune.issue_parsing import launch_history_from_body

        now = 5_000_000.0
        bodies = {"current": "EPIC body"}
        forge = MagicMock()
        forge.get_issue.side_effect = lambda _n: MagicMock(body=bodies["current"])
        forge.update_issue_body.side_effect = lambda _n, body: bodies.update(
            current=body
        )
        config = DispatcherConfig(
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=MagicMock(),
            parent_issue_number=100,
            forge=forge,
        )

        with _launch_reservation(now, config):
            assert launch_history_from_body(bodies["current"]) == [now]
            # commit is not called

        assert launch_history_from_body(bodies["current"]) == []

    def test_launch_reservation_releases_slot_on_exception(self, tmp_path, fake_forge):
        from unittest.mock import MagicMock

        from orchestune.dispatch.launch.service import _launch_reservation
        from orchestune.issue_parsing import launch_history_from_body

        now = 5_000_000.0
        bodies = {"current": "EPIC body"}
        forge = MagicMock()
        forge.get_issue.side_effect = lambda _n: MagicMock(body=bodies["current"])
        forge.update_issue_body.side_effect = lambda _n, body: bodies.update(
            current=body
        )
        config = DispatcherConfig(
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=MagicMock(),
            parent_issue_number=100,
            forge=forge,
        )

        with pytest.raises(ValueError, match="simulated failure"):
            with _launch_reservation(now, config):
                assert launch_history_from_body(bodies["current"]) == [now]
                raise ValueError("simulated failure")

        assert launch_history_from_body(bodies["current"]) == []

    def test_launch_reservation_yields_none_when_persist_fails(
        self, tmp_path, fake_forge
    ):
        from unittest.mock import MagicMock

        from orchestune.dispatch.launch.service import _launch_reservation
        from orchestune.issue_parsing import launch_history_from_body

        now = 5_000_000.0
        bodies = {"current": "EPIC body"}
        forge = MagicMock()
        forge.get_issue.return_value = MagicMock(body=bodies["current"])
        forge.update_issue_body.side_effect = RuntimeError("transient GitHub error")
        config = DispatcherConfig(
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            dispatch_target=MagicMock(),
            parent_issue_number=100,
            forge=forge,
        )

        with _launch_reservation(now, config, issue_number=1) as commit:
            assert commit is None

        assert launch_history_from_body(bodies["current"]) == []
