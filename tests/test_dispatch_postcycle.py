"""dispatch cycle後のベストエフォート後処理オーケストレーション（dispatch_postcycle.py）のテスト。

`tests/test_dispatcher.py`の肥大化解消のため分割した`test_dispatcher_cli.py`
（#349）から、`dispatcher.py`のCLI配線とは独立して検証すべきpost-cycle
フェーズ本体（`_run_best_effort_phase`とその利用箇所）のテストをさらに
`dispatch_postcycle`モジュールの新設（アーキテクチャ層L3への切り出し）に
合わせて分離している。
"""

from unittest.mock import ANY, MagicMock, patch

import pytest

from orchestune.dag.models import compile_extra_ignore_patterns
from orchestune.dispatch.cycle.events import (
    AlreadyForcedSerialDeviation,
    ExternalExecutionHeldCompletion,
    ForcedSerialDeviation,
    InteractiveClaimInspectionRequired,
    PriorMergeEvidenceCompletion,
    PromotionEvent,
    RecomputedDeviation,
    UnknownSubtaskDeviation,
    UsageLimitCompletion,
    WorktreeCompletion,
)
from orchestune.dispatch.cycle.run import CycleReport
from orchestune.dispatch.postcycle import (
    _format_event_log_comment,
    _post_event_log_comment,
    _process_parent_completion,
    _run_best_effort_phase,
)
from orchestune.dispatch.pre_scheduling_integration import (
    _decide_semantic_review_enabled,
    _poll_pending_not_needed_reviews,
    _run_semantic_integrator,
)
from orchestune.dispatch.reporting.summary import (
    REASON_EXTERNAL_LOCK,
    SkipRecord,
    render_completions_markdown,
    render_diagnostic_events_markdown,
    render_in_progress_markdown,
)
from orchestune.dispatch.result import PhaseResult, PhaseStatus
from orchestune.dispatch.targets import (
    ClaudeCodeCloudRoutineDispatchTarget,
    LocalProcessDispatchTarget,
)
from orchestune.forge import ForgeAuthError
from orchestune.labels import StatusLabel
from orchestune.models import IssueRecord, Task, Usage
from tests.dispatch_test_factories import make_dispatcher_config


class TestDecideSemanticReviewEnabled:
    """#150: ORCHESTUNE_SEMANTIC_REVIEW環境変数によるON/OFF判定（副作用なし）。"""

    def test_enabled_by_default(self, monkeypatch):
        monkeypatch.delenv("ORCHESTUNE_SEMANTIC_REVIEW", raising=False)
        assert _decide_semantic_review_enabled() is True

    def test_disabled_when_env_var_is_zero(self, monkeypatch):
        monkeypatch.setenv("ORCHESTUNE_SEMANTIC_REVIEW", "0")
        assert _decide_semantic_review_enabled() is False

    def test_enabled_when_env_var_is_nonzero(self, monkeypatch):
        monkeypatch.setenv("ORCHESTUNE_SEMANTIC_REVIEW", "1")
        assert _decide_semantic_review_enabled() is True


class TestRunBestEffortPhase:
    """#232: 3つのベストエフォート後処理フェーズが共有する実行部の契約を検証する。"""

    def test_returns_success_with_report_when_work_succeeds(self):
        result = _run_best_effort_phase(
            phase_name="dummy_phase",
            report_label="Dummy Report",
            work=lambda: {"ok": True},
            auth_error=None,
            auth_error_message="authentication failed while doing dummy work",
            failure_message="failed to do dummy work",
        )

        assert isinstance(result, PhaseResult)
        assert result.phase_name == "dummy_phase"
        assert result.status == PhaseStatus.SUCCESS
        assert result.report == {"ok": True}
        assert result.retryable is False

    def test_returns_fatal_failure_on_forge_auth_error(self, capsys):
        result = _run_best_effort_phase(
            phase_name="dummy_phase",
            report_label="Dummy Report",
            work=lambda: {"ok": True},
            auth_error=ForgeAuthError("auth-failed"),
            auth_error_message="authentication failed while doing dummy work",
            failure_message="failed to do dummy work",
        )

        assert isinstance(result, PhaseResult)
        assert result.status == PhaseStatus.FATAL_FAILURE
        assert result.retryable is False
        assert result.error_message == "auth-failed"
        err = capsys.readouterr().err
        assert "authentication failed while doing dummy work" in err
        assert "auth-failed" in err

    def test_returns_retryable_failure_when_work_raises(self, capsys):
        def _boom() -> dict:
            raise RuntimeError("boom")

        result = _run_best_effort_phase(
            phase_name="dummy_phase",
            report_label="Dummy Report",
            work=_boom,
            auth_error=None,
            auth_error_message="authentication failed while doing dummy work",
            failure_message="failed to do dummy work",
        )

        assert isinstance(result, PhaseResult)
        assert result.status == PhaseStatus.RETRYABLE_FAILURE
        assert result.retryable is True
        assert result.error_message == "boom"
        err = capsys.readouterr().err
        assert "failed to do dummy work" in err
        assert "boom" in err

    def test_evaluate_report_overrides_status(self):
        result = _run_best_effort_phase(
            phase_name="dummy_phase",
            report_label="Dummy Report",
            work=lambda: {"status": "not_whitelisted"},
            auth_error=None,
            auth_error_message="authentication failed while doing dummy work",
            failure_message="failed to do dummy work",
            evaluate_report=lambda report: (PhaseStatus.RETRYABLE_FAILURE, True),
        )

        assert result.status == PhaseStatus.RETRYABLE_FAILURE
        assert result.retryable is True
        assert result.report == {"status": "not_whitelisted"}


class TestPollPendingNotNeededReviews:
    """#150/#282: 保留中のstatus:not-needed検証レビューのポーリング（ベストエフォート）。"""

    def test_returns_report_on_success(self, tmp_path):
        state_path = tmp_path / "s.json"
        with patch(
            "orchestune.dispatch.pre_scheduling_integration.process_pending_not_needed_reviews",
            autospec=True,
            return_value={"processed": 1},
        ) as mock_poll:
            result = _poll_pending_not_needed_reviews(state_path)

        assert isinstance(result, PhaseResult)
        assert result.status == PhaseStatus.SUCCESS
        assert result.report == {"processed": 1}
        mock_poll.assert_called_once_with(state_path, forge=ANY, timeout_seconds=ANY)

    def test_propagates_timeout_seconds_to_the_poll(self, tmp_path):
        """#511: `timeout_seconds`未指定時は有限の既定値
        （`DEFAULT_NOT_NEEDED_REVIEW_TIMEOUT_SECONDS`）を使い、指定時はそのまま
        `process_pending_not_needed_reviews`へ伝播する。"""
        state_path = tmp_path / "s.json"
        with patch(
            "orchestune.dispatch.pre_scheduling_integration.process_pending_not_needed_reviews",
            autospec=True,
            return_value={"processed": 1},
        ) as mock_poll:
            _poll_pending_not_needed_reviews(state_path, timeout_seconds=1800.0)

        mock_poll.assert_called_once_with(state_path, forge=ANY, timeout_seconds=1800.0)

    def test_defaults_to_a_finite_timeout_when_unspecified(self, tmp_path):
        from orchestune.integrator.coordinator import (
            DEFAULT_NOT_NEEDED_REVIEW_TIMEOUT_SECONDS,
        )

        state_path = tmp_path / "s.json"
        with patch(
            "orchestune.dispatch.pre_scheduling_integration.process_pending_not_needed_reviews",
            autospec=True,
            return_value={"processed": 1},
        ) as mock_poll:
            _poll_pending_not_needed_reviews(state_path)

        mock_poll.assert_called_once_with(
            state_path,
            forge=ANY,
            timeout_seconds=DEFAULT_NOT_NEEDED_REVIEW_TIMEOUT_SECONDS,
        )

    def test_returns_none_and_warns_on_failure(self, tmp_path, capsys):
        state_path = tmp_path / "s.json"
        with patch(
            "orchestune.dispatch.pre_scheduling_integration.process_pending_not_needed_reviews",
            autospec=True,
            side_effect=RuntimeError("boom"),
        ):
            result = _poll_pending_not_needed_reviews(state_path)

        assert isinstance(result, PhaseResult)
        assert result.status == PhaseStatus.RETRYABLE_FAILURE
        assert result.retryable is True
        assert "boom" in result.error_message
        assert "boom" in capsys.readouterr().err

    def test_returns_fatal_failure_on_forge_auth_error(self, tmp_path, capsys):
        state_path = tmp_path / "s.json"
        result = _poll_pending_not_needed_reviews(
            state_path, auth_error=ForgeAuthError("auth-failed")
        )

        assert isinstance(result, PhaseResult)
        assert result.status == PhaseStatus.FATAL_FAILURE
        assert result.retryable is False
        assert "auth-failed" in result.error_message
        assert "auth-failed" in capsys.readouterr().err


class TestRunSemanticIntegrator:
    """#150: Integrator実行と、クラウドルーチン利用時のみ意味的レビューを
    有効化する分岐（ベストエフォート）。"""

    @pytest.fixture(autouse=True)
    def _inject_fake_forge(self, fake_forge):
        pass

    def test_enables_semantic_review_for_cloud_routine_target(self, tmp_path):
        config = make_dispatcher_config(
            tmp_path,
            dispatch_target=ClaudeCodeCloudRoutineDispatchTarget("rid", "rtok"),
            semantic_review_mode="advisory",
        )
        mock_instance = MagicMock()
        mock_instance.run.return_value = {"status": "success", "ok": True}
        with (
            patch(
                "orchestune.dispatch.pre_scheduling_integration.Integrator",
                autospec=True,
                return_value=mock_instance,
            ) as mock_integrator_cls,
            patch(
                "orchestune.dispatch.pre_scheduling_integration.IntegrationCoordinator",
                autospec=True,
            ) as mock_coordinator_cls,
        ):
            result = _run_semantic_integrator(config, semantic_review_enabled=True)

        assert isinstance(result, PhaseResult)
        assert result.status == PhaseStatus.SUCCESS
        assert result.report == {"status": "success", "ok": True}
        integrator_config = mock_integrator_cls.call_args.args[0]
        assert integrator_config.enable_semantic_review is True
        mock_coordinator_cls.assert_called_once_with(config.dispatch_target)

    def test_disables_semantic_review_when_flag_off(self, tmp_path):
        config = make_dispatcher_config(
            tmp_path,
            dispatch_target=ClaudeCodeCloudRoutineDispatchTarget("rid", "rtok"),
            semantic_review_mode="advisory",
        )
        mock_instance = MagicMock()
        mock_instance.run.return_value = {"status": "success", "ok": True}
        with patch(
            "orchestune.dispatch.pre_scheduling_integration.Integrator",
            autospec=True,
            return_value=mock_instance,
        ) as mock_integrator_cls:
            result = _run_semantic_integrator(config, semantic_review_enabled=False)

        assert isinstance(result, PhaseResult)
        assert result.status == PhaseStatus.SUCCESS
        integrator_config = mock_integrator_cls.call_args.args[0]
        assert integrator_config.enable_semantic_review is False

    def test_disables_semantic_review_for_non_cloud_routine_target(self, tmp_path):
        config = make_dispatcher_config(
            tmp_path,
            dispatch_target=LocalProcessDispatchTarget(log_dir=tmp_path / "logs"),
            semantic_review_mode="advisory",
        )
        mock_instance = MagicMock()
        mock_instance.run.return_value = {"status": "success", "ok": True}
        with patch(
            "orchestune.dispatch.pre_scheduling_integration.Integrator",
            autospec=True,
            return_value=mock_instance,
        ) as mock_integrator_cls:
            result = _run_semantic_integrator(config, semantic_review_enabled=True)

        assert isinstance(result, PhaseResult)
        assert result.status == PhaseStatus.SUCCESS
        integrator_config = mock_integrator_cls.call_args.args[0]
        assert integrator_config.enable_semantic_review is False

    def test_required_mode_enables_semantic_review_regardless_of_target_and_flag(
        self, tmp_path
    ):
        """#1384: required mode enables semantic review for all targets and flags."""
        from orchestune.dispatch.pre_scheduling_integration import (
            _build_integrator_config,
        )

        targets = [
            ClaudeCodeCloudRoutineDispatchTarget("rid", "rtok"),
            LocalProcessDispatchTarget(log_dir=tmp_path / "logs"),
        ]
        for target in targets:
            for flag in (True, False):
                config = make_dispatcher_config(
                    tmp_path, dispatch_target=target, semantic_review_mode="required"
                )
                integrator_cfg = _build_integrator_config(
                    config, semantic_review_enabled=flag
                )
                assert integrator_cfg.enable_semantic_review is True
                assert integrator_cfg.coordinator is None

    def test_off_mode_disables_semantic_review_and_coordinator(self, tmp_path):
        """#1384: off mode always disables semantic review and coordinator."""
        from orchestune.dispatch.pre_scheduling_integration import (
            _build_integrator_config,
        )

        config = make_dispatcher_config(
            tmp_path,
            dispatch_target=ClaudeCodeCloudRoutineDispatchTarget("rid", "rtok"),
            semantic_review_mode="off",
        )
        integrator_cfg = _build_integrator_config(config, semantic_review_enabled=True)
        assert integrator_cfg.enable_semantic_review is False
        assert integrator_cfg.coordinator is None

    def test_propagates_ci_command_from_dispatcher_config(self, tmp_path):
        """#394: `DispatcherConfig.ci_command`が`IntegratorConfig.ci_command`
        へそのまま伝播すること。"""
        config = make_dispatcher_config(
            tmp_path,
            dispatch_target=LocalProcessDispatchTarget(log_dir=tmp_path / "logs"),
            ci_command=["make", "ci"],
        )
        mock_instance = MagicMock()
        mock_instance.run.return_value = {"status": "success", "ok": True}
        with patch(
            "orchestune.dispatch.pre_scheduling_integration.Integrator",
            autospec=True,
            return_value=mock_instance,
        ) as mock_integrator_cls:
            _run_semantic_integrator(config, semantic_review_enabled=False)

        integrator_config = mock_integrator_cls.call_args.args[0]
        assert integrator_config.ci_command == ["make", "ci"]

    def test_propagates_dag_ignore_patterns_from_dispatcher_config(self, tmp_path):
        """#407: `DispatcherConfig.dag_ignore_patterns`が
        `IntegratorConfig.dag_ignore_patterns`へそのまま伝播すること。
        伝播しないと、Integratorの`get_sorted_done_tasks`が無視されるべき
        footprint衝突を明示的な依存関係と組み合わせて偽のDagCycleErrorを
        誘発しうる（dispatch_rebase.py/provisioning.pyと同じ回帰）。"""
        ignore_patterns = compile_extra_ignore_patterns([r"(^|/)package\.json$"])
        config = make_dispatcher_config(
            tmp_path,
            dispatch_target=LocalProcessDispatchTarget(log_dir=tmp_path / "logs"),
            dag_ignore_patterns=ignore_patterns,
        )
        mock_instance = MagicMock()
        mock_instance.run.return_value = {"status": "success", "ok": True}
        with patch(
            "orchestune.dispatch.pre_scheduling_integration.Integrator",
            autospec=True,
            return_value=mock_instance,
        ) as mock_integrator_cls:
            _run_semantic_integrator(config, semantic_review_enabled=False)

        integrator_config = mock_integrator_cls.call_args.args[0]
        assert integrator_config.dag_ignore_patterns == ignore_patterns

    def test_dag_ignore_patterns_default_empty_when_unset(self, tmp_path):
        """#407: `DispatcherConfig.dag_ignore_patterns`未設定時は
        `IntegratorConfig.dag_ignore_patterns`も空タプルのまま。"""
        config = make_dispatcher_config(
            tmp_path,
            dispatch_target=LocalProcessDispatchTarget(log_dir=tmp_path / "logs"),
        )
        mock_instance = MagicMock()
        mock_instance.run.return_value = {"status": "success", "ok": True}
        with patch(
            "orchestune.dispatch.pre_scheduling_integration.Integrator",
            autospec=True,
            return_value=mock_instance,
        ) as mock_integrator_cls:
            _run_semantic_integrator(config, semantic_review_enabled=False)

        integrator_config = mock_integrator_cls.call_args.args[0]
        assert integrator_config.dag_ignore_patterns == ()

    def test_propagates_dag_similarity_threshold_from_dispatcher_config(self, tmp_path):
        """#407/#415レビュー指摘: `DispatcherConfig.dag_similarity_threshold`が
        `IntegratorConfig.dag_similarity_threshold`へそのまま伝播すること。"""
        config = make_dispatcher_config(
            tmp_path,
            dispatch_target=LocalProcessDispatchTarget(log_dir=tmp_path / "logs"),
            dag_similarity_threshold=0.1,
        )
        mock_instance = MagicMock()
        mock_instance.run.return_value = {"status": "success", "ok": True}
        with patch(
            "orchestune.dispatch.pre_scheduling_integration.Integrator",
            autospec=True,
            return_value=mock_instance,
        ) as mock_integrator_cls:
            _run_semantic_integrator(config, semantic_review_enabled=False)

        integrator_config = mock_integrator_cls.call_args.args[0]
        assert integrator_config.dag_similarity_threshold == 0.1

    def test_dag_similarity_threshold_defaults_when_unset(self, tmp_path):
        """#407/#415: `DispatcherConfig.dag_similarity_threshold`未設定時は
        `IntegratorConfig`側もそのデフォルト（`DEFAULT_SIMILARITY_THRESHOLD`）
        のまま。"""
        from orchestune.dag.similarity import DEFAULT_SIMILARITY_THRESHOLD

        config = make_dispatcher_config(
            tmp_path,
            dispatch_target=LocalProcessDispatchTarget(log_dir=tmp_path / "logs"),
        )
        mock_instance = MagicMock()
        mock_instance.run.return_value = {"status": "success", "ok": True}
        with patch(
            "orchestune.dispatch.pre_scheduling_integration.Integrator",
            autospec=True,
            return_value=mock_instance,
        ) as mock_integrator_cls:
            _run_semantic_integrator(config, semantic_review_enabled=False)

        integrator_config = mock_integrator_cls.call_args.args[0]
        assert (
            integrator_config.dag_similarity_threshold == DEFAULT_SIMILARITY_THRESHOLD
        )

    def test_ci_command_none_when_unset(self, tmp_path):
        """#394: `DispatcherConfig.ci_command`未設定時は`IntegratorConfig.ci_command`
        も`None`のままで、Integrator側の既定値フォールバックに委ねる。"""
        config = make_dispatcher_config(
            tmp_path,
            dispatch_target=LocalProcessDispatchTarget(log_dir=tmp_path / "logs"),
        )
        mock_instance = MagicMock()
        mock_instance.run.return_value = {"status": "success", "ok": True}
        with patch(
            "orchestune.dispatch.pre_scheduling_integration.Integrator",
            autospec=True,
            return_value=mock_instance,
        ) as mock_integrator_cls:
            _run_semantic_integrator(config, semantic_review_enabled=False)

        integrator_config = mock_integrator_cls.call_args.args[0]
        assert integrator_config.ci_command is None

    def test_propagates_child_review_gate_from_dispatcher_config(self, tmp_path):
        """#1031: DispatcherConfig.child_review_gate が IntegratorConfig へ伝播すること。"""
        config = make_dispatcher_config(
            tmp_path,
            dispatch_target=LocalProcessDispatchTarget(log_dir=tmp_path / "logs"),
            child_review_gate="off",
        )
        mock_instance = MagicMock()
        mock_instance.run.return_value = {"status": "success", "ok": True}
        with patch(
            "orchestune.dispatch.pre_scheduling_integration.Integrator",
            autospec=True,
            return_value=mock_instance,
        ) as mock_integrator_cls:
            _run_semantic_integrator(config, semantic_review_enabled=False)

        integrator_config = mock_integrator_cls.call_args.args[0]
        assert integrator_config.child_review_gate == "off"

    def test_review_gate_blocked_returns_warning_phase_result(self, tmp_path):
        """#1031: Integrator が REVIEW_GATE_BLOCKED を返した時、
        非再試行の WARNING PhaseResult として処理されること。"""
        from orchestune.integrator.types import IntegrationStatus

        config = make_dispatcher_config(
            tmp_path,
            dispatch_target=LocalProcessDispatchTarget(log_dir=tmp_path / "logs"),
        )
        mock_instance = MagicMock()
        mock_instance.run.return_value = {
            "status": IntegrationStatus.REVIEW_GATE_BLOCKED
        }
        with patch(
            "orchestune.dispatch.pre_scheduling_integration.Integrator",
            autospec=True,
            return_value=mock_instance,
        ):
            result = _run_semantic_integrator(config, semantic_review_enabled=False)

        assert isinstance(result, PhaseResult)
        assert result.status == PhaseStatus.WARNING
        assert result.retryable is False
        assert result.report == {"status": IntegrationStatus.REVIEW_GATE_BLOCKED}

    def test_returns_none_and_warns_on_failure(self, capsys, tmp_path):
        config = make_dispatcher_config(tmp_path)
        with patch(
            "orchestune.dispatch.pre_scheduling_integration.Integrator",
            autospec=True,
            side_effect=RuntimeError("boom"),
        ):
            result = _run_semantic_integrator(config, semantic_review_enabled=False)

        assert isinstance(result, PhaseResult)
        assert result.status == PhaseStatus.RETRYABLE_FAILURE
        assert result.retryable is True
        assert "boom" in result.error_message
        assert "boom" in capsys.readouterr().err

    def test_returns_retryable_failure_when_report_has_failed_tasks(self, tmp_path):
        config = make_dispatcher_config(tmp_path)
        mock_instance = MagicMock()
        mock_instance.run.return_value = {"status": "failure", "failed": ["task-1"]}
        with patch(
            "orchestune.dispatch.pre_scheduling_integration.Integrator",
            autospec=True,
            return_value=mock_instance,
        ):
            result = _run_semantic_integrator(config, semantic_review_enabled=False)

        assert isinstance(result, PhaseResult)
        assert result.status == PhaseStatus.RETRYABLE_FAILURE
        assert result.retryable is True
        assert result.report == {"status": "failure", "failed": ["task-1"]}

    @pytest.mark.parametrize(
        "error_status",
        [
            "failed_to_create_temp_worktree",
            "failed_to_create_temp_branch",
            "failed_to_push_temp_branch",
            "auto_merge_failed",
            "integration_branch_locked",
        ],
    )
    def test_returns_retryable_failure_for_pipeline_error_statuses_without_failed_key(
        self, error_status, tmp_path
    ):
        """#207: パイプラインが早期returnするエラーステータスは`failed`キーを
        伴わないため、ホワイトリスト方式（success/no_done_tasks以外は失敗）で
        判定されなければならない。"""
        config = make_dispatcher_config(tmp_path)
        mock_instance = MagicMock()
        mock_instance.run.return_value = {"status": error_status, "error": "boom"}
        with patch(
            "orchestune.dispatch.pre_scheduling_integration.Integrator",
            autospec=True,
            return_value=mock_instance,
        ):
            result = _run_semantic_integrator(config, semantic_review_enabled=False)

        assert isinstance(result, PhaseResult)
        assert result.status == PhaseStatus.RETRYABLE_FAILURE
        assert result.retryable is True
        assert result.report == {"status": error_status, "error": "boom"}

    @pytest.mark.parametrize("success_status", ["success", "no_done_tasks"])
    def test_returns_success_for_whitelisted_statuses(self, success_status, tmp_path):
        config = make_dispatcher_config(tmp_path)
        mock_instance = MagicMock()
        mock_instance.run.return_value = {"status": success_status}
        with patch(
            "orchestune.dispatch.pre_scheduling_integration.Integrator",
            autospec=True,
            return_value=mock_instance,
        ):
            result = _run_semantic_integrator(config, semantic_review_enabled=False)

        assert isinstance(result, PhaseResult)
        assert result.status == PhaseStatus.SUCCESS
        assert result.retryable is False

    def test_returns_fatal_failure_on_forge_auth_error(self, capsys, tmp_path):
        config = make_dispatcher_config(tmp_path)
        result = _run_semantic_integrator(
            config,
            semantic_review_enabled=False,
            auth_error=ForgeAuthError("auth-failed"),
        )

        assert isinstance(result, PhaseResult)
        assert result.status == PhaseStatus.FATAL_FAILURE
        assert result.retryable is False
        assert "auth-failed" in result.error_message
        assert "auth-failed" in capsys.readouterr().err


class TestProcessParentCompletion:
    """#170: 親Issue完了検知（best-effort）の配線を確認する。"""

    @pytest.fixture(autouse=True)
    def _inject_fake_forge(self, fake_forge):
        pass

    def test_returns_report_on_success(self, tmp_path):
        config = make_dispatcher_config(tmp_path, apply=True)
        with patch(
            "orchestune.dispatch.postcycle.process_parent_completion",
            autospec=True,
            return_value={"status": "waiting_on_children", "open_children": [101]},
        ) as mock_process:
            result = _process_parent_completion(config)

        assert isinstance(result, PhaseResult)
        assert result.status == PhaseStatus.SUCCESS
        assert result.report == {
            "status": "waiting_on_children",
            "open_children": [101],
        }
        mock_process.assert_called_once_with(
            100,
            True,
            forge=ANY,
            final_acceptance_review="advisory",
            final_acceptance_reviewer=None,
        )

    def test_returns_none_and_warns_on_failure(self, capsys, tmp_path):
        config = make_dispatcher_config(tmp_path, apply=True)
        with patch(
            "orchestune.dispatch.postcycle.process_parent_completion",
            autospec=True,
            side_effect=RuntimeError("boom"),
        ):
            result = _process_parent_completion(config)

        assert isinstance(result, PhaseResult)
        assert result.status == PhaseStatus.RETRYABLE_FAILURE
        assert result.retryable is True
        assert "boom" in result.error_message
        assert "boom" in capsys.readouterr().err

    def test_returns_fatal_failure_on_forge_auth_error(self, capsys, tmp_path):
        config = make_dispatcher_config(tmp_path, apply=True)
        result = _process_parent_completion(
            config, auth_error=ForgeAuthError("auth-failed")
        )

        assert isinstance(result, PhaseResult)
        assert result.status == PhaseStatus.FATAL_FAILURE
        assert result.retryable is False
        assert "auth-failed" in result.error_message
        assert "auth-failed" in capsys.readouterr().err


class TestPostEventLogComment:
    """#396: ディスパッチサイクルの意思決定ログを親Issueへコメント投稿する。

    当初はGitHub Actions artifactへのアップロードを想定していたが、
    ローカル実行・Codex Cloud等Actions以外の環境では成立しないため、
    全実行環境で共通の`gh`（Forge.add_comment）経由で親Issueへ投稿する
    方式に変更した（issue #396のコメント参照）。ベストエフォート処理。
    """

    @pytest.fixture(autouse=True)
    def _inject_fake_forge(self, fake_forge):
        pass

    def _report_with_events(self) -> CycleReport:
        return CycleReport(
            selected=[],
            quota_slots_available=1,
            lock_changes={"to_lock": [], "to_unlock": []},
            deviation_events=[
                RecomputedDeviation(
                    issue_number=1, deviated_files=("a.py",), conflicts=()
                )
            ],
            completion_events=[],
            promotion_events=[],
            applied=True,
        )

    def _empty_report(self) -> CycleReport:
        return CycleReport(
            selected=[],
            quota_slots_available=1,
            lock_changes={"to_lock": [], "to_unlock": []},
            deviation_events=[],
            completion_events=[],
            promotion_events=[],
            applied=True,
        )

    def _task(self, issue_number=1, subtask_id="task-a") -> Task:
        return Task(
            issue_number=issue_number,
            subtask_id=subtask_id,
            footprint=(),
            symbols=(),
            risk=False,
            priority="medium",
            progress_partial=False,
            status_labels=(),
            created_at="2026-01-01T00:00:00+00:00",
        )

    def test_posts_comment_with_selected_tasks_rendered(self, tmp_path):
        """#402レビュー指摘: selected分岐の整形が未検証だった。"""
        config = make_dispatcher_config(tmp_path, apply=True, forge=MagicMock())
        report = CycleReport(
            selected=[self._task(issue_number=42, subtask_id="task-x")],
            quota_slots_available=1,
            lock_changes={"to_lock": [], "to_unlock": []},
            deviation_events=[],
            completion_events=[],
            promotion_events=[],
            applied=True,
        )

        result = _post_event_log_comment(config, report)

        assert result.status == PhaseStatus.SUCCESS
        posted_body = config.forge.add_comment.call_args.args[1]
        assert "Issue #42" in posted_body
        assert "task-x" in posted_body

    def test_posts_comment_with_completion_and_promotion_events_rendered(
        self, tmp_path
    ):
        """#402レビュー指摘: completion/promotion分岐の整形が未検証だった。"""
        config = make_dispatcher_config(tmp_path, apply=True, forge=MagicMock())
        report = CycleReport(
            selected=[],
            quota_slots_available=1,
            lock_changes={"to_lock": [], "to_unlock": []},
            deviation_events=[],
            completion_events=[
                WorktreeCompletion(
                    issue_number=7,
                    worktree_path="worktree-7",
                    action="completed",
                    subtask_id="task-c",
                )
            ],
            promotion_events=[PromotionEvent(issue_number=8, subtask_id="task-p")],
            applied=True,
        )

        result = _post_event_log_comment(config, report)

        assert result.status == PhaseStatus.SUCCESS
        posted_body = config.forge.add_comment.call_args.args[1]
        assert "task-c" in posted_body
        assert "task-p" in posted_body

    def test_marks_a_late_report_as_the_verification_of_an_earlier_promotion(
        self, tmp_path
    ):
        """#1296: the comment must not present a late report as this cycle's change."""
        config = make_dispatcher_config(tmp_path, apply=True, forge=MagicMock())
        report = CycleReport(
            selected=[],
            quota_slots_available=1,
            lock_changes={"to_lock": [], "to_unlock": []},
            deviation_events=[],
            completion_events=[],
            promotion_events=[
                PromotionEvent(issue_number=8, subtask_id="task-p", intent_id="i-8"),
                PromotionEvent(
                    issue_number=9,
                    subtask_id="task-q",
                    recovered=True,
                    intent_id="i-9",
                ),
            ],
            applied=True,
        )

        _post_event_log_comment(config, report)

        lines = config.forge.add_comment.call_args.args[1].splitlines()
        fresh = next(line for line in lines if "task-p" in line)
        late = next(line for line in lines if "task-q" in line)
        assert "以前のcycleの昇格を検証" not in fresh
        assert "以前のcycleの昇格を検証" in late

    def test_skips_comment_when_only_steady_state_deviation_events(self, tmp_path):
        """#402レビュー指摘（最重要）: `already_forced_serial`のような
        「状態が変わらず定常的に再生成され続ける」逸脱イベントだけの
        サイクルは、`has_events`判定を素通りさせない。これを見落とすと、
        force-serial状態が続く限り毎サイクル同じ内容のコメントが投稿され、
        本来このガードが防ぐはずの「空コメントで埋め尽くされる」問題が
        非空コメントで再現してしまう。"""
        config = make_dispatcher_config(tmp_path, apply=True, forge=MagicMock())
        report = CycleReport(
            selected=[],
            quota_slots_available=1,
            lock_changes={"to_lock": [], "to_unlock": []},
            deviation_events=[
                AlreadyForcedSerialDeviation(issue_number=5, deviated_files=("a.py",)),
                UnknownSubtaskDeviation(issue_number=6, deviated_files=("b.py",)),
            ],
            completion_events=[],
            promotion_events=[],
            applied=True,
        )

        result = _post_event_log_comment(config, report)

        assert result.status == PhaseStatus.SUCCESS
        config.forge.add_comment.assert_not_called()
        assert result.report["posted"] is False

    def test_posts_comment_when_deviation_events_include_a_new_action(self, tmp_path):
        """定常状態の逸脱イベントに混ざっていても、`forced_serial`/`recomputed`
        のような新しい判断・状態遷移を表すイベントがあれば投稿する。"""
        config = make_dispatcher_config(tmp_path, apply=True, forge=MagicMock())
        report = CycleReport(
            selected=[],
            quota_slots_available=1,
            lock_changes={"to_lock": [], "to_unlock": []},
            deviation_events=[
                AlreadyForcedSerialDeviation(issue_number=5, deviated_files=("a.py",)),
                ForcedSerialDeviation(
                    issue_number=9, deviated_files=("c.py",), recompute_count=2
                ),
            ],
            completion_events=[],
            promotion_events=[],
            applied=True,
        )

        result = _post_event_log_comment(config, report)

        assert result.status == PhaseStatus.SUCCESS
        config.forge.add_comment.assert_called_once()
        posted_body = config.forge.add_comment.call_args.args[1]
        assert "forced_serial" in posted_body
        assert "already_forced_serial" not in posted_body

    def test_posts_comment_when_cycle_has_events(self, tmp_path):
        config = make_dispatcher_config(tmp_path, apply=True, forge=MagicMock())

        result = _post_event_log_comment(config, self._report_with_events())

        assert isinstance(result, PhaseResult)
        assert result.status == PhaseStatus.SUCCESS
        config.forge.add_comment.assert_called_once()
        posted_issue_number, posted_body = config.forge.add_comment.call_args.args
        assert posted_issue_number == 100
        assert "recomputed" in posted_body

    def test_skips_comment_when_cycle_has_no_events(self, tmp_path):
        """頻繁なディスパッチサイクルで親Issueが空コメントに埋め尽くされる
        のを防ぐため、何も起きなかったサイクルではコメントを投稿しない。"""
        config = make_dispatcher_config(tmp_path, apply=True, forge=MagicMock())

        result = _post_event_log_comment(config, self._empty_report())

        assert isinstance(result, PhaseResult)
        assert result.status == PhaseStatus.SUCCESS
        config.forge.add_comment.assert_not_called()
        assert result.report is not None
        assert result.report["posted"] is False

    def _config(self, tmp_path):
        return make_dispatcher_config(tmp_path, apply=True, forge=MagicMock())

    def test_includes_the_skipped_task_summary(self, tmp_path):
        """#787: 起動されなかったタスクの理由を親Issueのサイクルコメントに載せる。"""
        report = self._report_with_events()
        report.skips = [
            SkipRecord(
                issue_number=695,
                subtask_id="task-695",
                reason=REASON_EXTERNAL_LOCK,
                detail="fix/issue-777 [tests/conftest.py]",
            )
        ]
        config = self._config(tmp_path)

        _post_event_log_comment(config, report)

        posted_body = config.forge.add_comment.call_args.args[1]
        assert "未選定タスク" in posted_body
        assert "fix/issue-777 [tests/conftest.py]" in posted_body

    def test_skipped_tasks_alone_do_not_trigger_a_comment(self, tmp_path):
        """#787: 未選定は毎サイクル起こりうるため、投稿要否の判定には算入しない。
        算入すると何も動いていないサイクルでも親Issueにコメントが積み上がる。"""
        report = self._empty_report()
        report.skips = [
            SkipRecord(
                issue_number=695,
                subtask_id="task-695",
                reason=REASON_EXTERNAL_LOCK,
                detail="fix/issue-777 [tests/conftest.py]",
            )
        ]
        config = self._config(tmp_path)

        _post_event_log_comment(config, report)

        config.forge.add_comment.assert_not_called()

    def test_returns_retryable_failure_when_add_comment_raises(self, tmp_path, capsys):
        config = make_dispatcher_config(tmp_path, apply=True, forge=MagicMock())
        config.forge.add_comment.side_effect = RuntimeError("boom")

        result = _post_event_log_comment(config, self._report_with_events())

        assert isinstance(result, PhaseResult)
        assert result.status == PhaseStatus.RETRYABLE_FAILURE
        assert result.retryable is True
        assert "boom" in result.error_message
        assert "boom" in capsys.readouterr().err

    def test_returns_fatal_failure_on_forge_auth_error(self, tmp_path, capsys):
        config = make_dispatcher_config(tmp_path, apply=True)

        result = _post_event_log_comment(
            config,
            self._report_with_events(),
            auth_error=ForgeAuthError("auth-failed"),
        )

        assert isinstance(result, PhaseResult)
        assert result.status == PhaseStatus.FATAL_FAILURE
        assert result.retryable is False
        assert "auth-failed" in result.error_message
        assert "auth-failed" in capsys.readouterr().err

    def test_child_review_gate_off_warning_in_report_comment(self, tmp_path):
        """#1031: child_review_gate == 'off' のとき、ディスパッチサイクルレポートに警告が記載されること。"""
        config = make_dispatcher_config(
            tmp_path, apply=True, child_review_gate="off", forge=MagicMock()
        )
        result = _post_event_log_comment(config, self._report_with_events())

        assert result.status == PhaseStatus.SUCCESS
        posted_body = config.forge.add_comment.call_args.args[1]
        assert "Child Review Gate is OFF" in posted_body


class TestCycleReportImprovements:
    """#2185: 差分なし時スキップ・完了イベント表形式・進行中タスク表示。"""

    @staticmethod
    def _issue(
        number: int,
        subtask_id: str | None,
        labels: tuple[str, ...],
        *,
        state: str = "OPEN",
    ) -> IssueRecord:
        body = (
            f"## Footprint\n```yaml\nsubtask_id: {subtask_id}\nfootprint:\n  - a.py\n```\n"
            if subtask_id
            else ""
        )
        return IssueRecord(
            number=number,
            title=f"Task {number}",
            body=body,
            labels=labels,
            created_at="2026-12-05T00:00:00Z",
            state=state,
        )

    @staticmethod
    def _report(
        *, selected=(), completion_events=(), discovered_children=()
    ) -> CycleReport:
        return CycleReport(
            selected=list(selected),
            quota_slots_available=1,
            lock_changes={"to_lock": [], "to_unlock": []},
            deviation_events=[],
            completion_events=list(completion_events),
            promotion_events=[],
            applied=True,
            discovered_children=tuple(discovered_children),
        )

    @staticmethod
    def _forge_config(tmp_path):
        forge = MagicMock()
        forge.list_comments.return_value = []
        return forge, make_dispatcher_config(tmp_path, apply=True, forge=forge)

    IN_PROG = (StatusLabel.IN_PROGRESS.value,)

    @staticmethod
    def _prior_merge() -> PriorMergeEvidenceCompletion:
        return PriorMergeEvidenceCompletion(
            issue_number=2075,
            pr_number=2132,
            base_ref="parent/issue-1899",
            merged_at="2026-12-05T00:00:00Z",
            reason="already_merged",
            action="already_merged",
        )

    def test_skips_duplicate_cycle_report_with_completions_and_in_progress(
        self, tmp_path
    ):
        forge, config = self._forge_config(tmp_path)
        report = self._report(
            completion_events=[self._prior_merge()],
            discovered_children=(
                self._issue(2078, "adopt-flow-and-cli", self.IN_PROG),
            ),
        )
        first = _post_event_log_comment(config, report)
        assert first.status == PhaseStatus.SUCCESS
        assert first.report == {"posted": True, "issue_number": 100}
        posted_body = forge.add_comment.call_args.args[1]

        forge.add_comment.reset_mock()
        forge.list_comments.return_value = [{"body": posted_body}]
        second = _post_event_log_comment(config, report)
        assert second.status == PhaseStatus.SUCCESS
        assert second.report == {"posted": False, "reason": "duplicate cycle report"}
        forge.add_comment.assert_not_called()

    def test_posts_new_comment_when_in_progress_or_completion_changes(self, tmp_path):
        forge, config = self._forge_config(tmp_path)
        c1 = self._issue(2078, "adopt-flow-and-cli", self.IN_PROG)
        c2 = self._issue(2079, "next-task", self.IN_PROG)
        _post_event_log_comment(config, self._report(discovered_children=(c1,)))
        forge.list_comments.return_value = [
            {"body": forge.add_comment.call_args.args[1]}
        ]
        forge.add_comment.reset_mock()

        second = _post_event_log_comment(
            config, self._report(discovered_children=(c1, c2))
        )
        assert second.report == {"posted": True, "issue_number": 100}

        forge.list_comments.return_value = [
            {"body": forge.add_comment.call_args.args[1]}
        ]
        forge.add_comment.reset_mock()
        empty_report = self._report()
        third = _post_event_log_comment(config, empty_report)
        assert third.report == {"posted": True, "issue_number": 100}
        assert "進行中タスク" not in forge.add_comment.call_args.args[1]

        forge.list_comments.return_value = [
            {"body": forge.add_comment.call_args.args[1]}
        ]
        res4 = _post_event_log_comment(config, empty_report)
        assert res4.report == {"posted": False, "reason": "no events in this cycle"}

    def test_render_completions_markdown_table_and_escaping(self):
        events = [
            self._prior_merge(),
            ExternalExecutionHeldCompletion(
                issue_number=2080,
                subtask_id="held-task",
                reason="pipe | and\nnewline",
                claim_id="c-2080",
                launch_attempt_id="la-1",
                external_id=None,
                runtime_state="running",
            ),
            WorktreeCompletion(
                issue_number=2081,
                worktree_path="wt",
                action="completed",
                subtask_id="wt-task",
                usage=Usage(
                    model="claude-sonnet",
                    input_tokens=1000,
                    output_tokens=234,
                    total_tokens=1234,
                ),
            ),
            InteractiveClaimInspectionRequired(
                issue_number=2083,
                claim_id="c-2083",
                branch="task/issue-2083",
                worktree="wt-2083",
                pid=None,
                process_state="dead",
                reason="needs inspection",
                recovery_command="orchestune recover --issue 2083",
            ),
        ]
        comp = "\n".join(render_completions_markdown(events))
        diag = "\n".join(render_diagnostic_events_markdown(events))
        assert "### ✅ 完了イベント（Completion）" in comp
        assert "| Issue | サブタスクID | アクション | 詳細 |" in comp
        assert "| #2075 | `-` | `already_merged` |" in comp
        assert "PR #2132 (base: `parent/issue-1899`)" in comp
        assert "1,234 tokens" in comp and "`wt-task`" in comp
        assert "claude-sonnet" in comp
        assert "#2080" not in comp and "#2083" not in comp
        assert "### 🔍 進行中・保留イベント（Diagnostics / Holds）" in diag
        assert "| #2080 | `held-task` | `external_execution_held` |" in diag
        assert "pipe \\| and newline" in diag
        assert "command: `orchestune recover --issue 2083`" in diag
        assert "#2075" not in diag and "#2081" not in diag and "{" not in comp + diag

    def test_in_progress_section_deduplicates_selected_and_avoids_volatile_fields(self):
        selected_task = TestPostEventLogComment()._task(2078, "adopt-flow-and-cli")
        done_ev = WorktreeCompletion(
            issue_number=2084,
            worktree_path="wt",
            action="completed",
            subtask_id="done-task",
        )
        held_ev = UsageLimitCompletion(
            issue_number=2085,
            subtask_id="held-limit",
            reason="persist failed",
            action="usage_limit_held",
            target="claude-cli",
            reset_known=False,
            retries_remaining=1,
            retry_at=None,
        )
        report = self._report(
            selected=[selected_task],
            completion_events=[done_ev, held_ev],
            discovered_children=(
                self._issue(2078, "adopt-flow-and-cli", self.IN_PROG),
                self._issue(2079, "other-active", self.IN_PROG),
                self._issue(2082, "closed-task", self.IN_PROG, state="CLOSED"),
                self._issue(2084, "done-task", self.IN_PROG),
                self._issue(2085, "held-limit", self.IN_PROG),
            ),
        )
        rendered = _format_event_log_comment(report, [])
        block = rendered.split("### 🔄 進行中タスク（In-Progress）", 1)[1].split(
            "###", 1
        )[0]
        assert "| Issue | サブタスクID | 状態 / 詳細 |" in block
        assert block.count("| #2078 |") == 1
        assert (
            "| #2079 | `other-active` |" in block
            and "| #2085 | `held-limit` |" in block
        )
        assert "#2082" not in block and "#2084" not in block
        assert render_in_progress_markdown([]) == []

    def test_in_progress_enriches_owner_kind_and_branch_from_run_state(
        self, tmp_path, monkeypatch
    ):
        from types import SimpleNamespace

        from orchestune.dispatch import postcycle

        forge, config = self._forge_config(tmp_path)
        config.run_state_path.write_text("{}", encoding="utf-8")
        core = SimpleNamespace(issue_number=2078, branch="task/issue-2078", pid=99999)
        claim = SimpleNamespace(owner_kind="interactive")
        fake_state = SimpleNamespace(
            active_worktrees={"2078": SimpleNamespace(core=core, claim=claim)}
        )
        child = self._issue(
            2078, "adopt-flow-and-cli", (StatusLabel.IN_PROGRESS.value,)
        )
        report = self._report(discovered_children=(child,))
        monkeypatch.setattr(postcycle, "load_run_state_readonly", lambda _: fake_state)
        result = _post_event_log_comment(config, report)

        assert result.status == PhaseStatus.SUCCESS
        posted_body = forge.add_comment.call_args.args[1]
        assert (
            "| #2078 | `adopt-flow-and-cli` | `interactive` (`task/issue-2078`) |"
            in posted_body
        )
        assert "99999" not in posted_body


@pytest.mark.parametrize(
    ("provider", "target", "mode", "expected"),
    [
        ("auto", "codex-cli", "advisory", "claude"),
        ("auto", "claude-cli", "advisory", "codex"),
        ("auto", "local", "advisory", None),
        ("claude", "local", "advisory", "claude"),
        ("codex", "local", "advisory", "codex"),
        ("claude", "codex-cli", "off", None),
    ],
)
def test_final_acceptance_reviewer_wiring(tmp_path, provider, target, mode, expected):
    from types import SimpleNamespace

    config = make_dispatcher_config(
        tmp_path,
        apply=True,
        forge=MagicMock(),
        dispatch_target=SimpleNamespace(target_name=target),
        semantic_review_provider=provider,
        semantic_review_mode="off",
        final_acceptance_review=mode,
    )
    with patch(
        "orchestune.dispatch.postcycle.process_parent_completion",
        return_value={"status": "final_pr_ready"},
    ) as process:
        _process_parent_completion(config)
    assert process.call_args.kwargs["final_acceptance_reviewer"] == expected
    assert process.call_args.kwargs["final_acceptance_review"] == mode
