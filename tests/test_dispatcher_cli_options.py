"""dispatcherのCLI引数パース・設定ファイル読み込みテスト。

`tests/test_dispatcher.py`の肥大化解消のため分割している（#349）。
`run_dispatch_cycle`自体のディスパッチループ統合テストは
`test_dispatcher_pipeline.py`へ、post-cycleのベストエフォート処理本体
（`_run_best_effort_phase`とその利用箇所）は`dispatch_postcycle`モジュールの
新設に合わせて`test_dispatch_postcycle.py`へそれぞれ分割し、本ファイルには
`_build_arg_parser`/`_config_defaults`/`main`のCLI引数・設定ファイル関連の
挙動のみを残している（`main`がpost-cycleフェーズをオーケストレーションする
配線自体は`TestDispatcherConfigLoading.test_post_cycle_failures_in_main`で
検証を続ける）。
"""

import tempfile
from pathlib import Path
from unittest.mock import Mock

import pytest

from orchestune.dispatch.cycle.run import CycleReport
from orchestune.dispatch.dispatcher import DispatcherRuntime, main
from orchestune.dispatch.result import PhaseResult, PhaseStatus
from tests.dispatch_test_support import (
    stub_forge_check_auth,
    stub_label_actor_permission,
)

pytestmark = pytest.mark.integration

tmp_path = Path(tempfile.mkdtemp(prefix="orchestune-test-state-"))


@pytest.fixture(autouse=True)
def _stub_forge_check_auth_by_default(fake_forge):
    """`GitHubForge.check_auth()`が実際のgh認証エラーを投げないようスタブする。"""
    return stub_forge_check_auth(fake_forge)


@pytest.fixture(autouse=True)
def _stub_label_actor_permission_by_default(fake_forge):
    """#119のactor権限検証が実際の`gh api`を叩かないようスタブする。"""
    stub_label_actor_permission(fake_forge)


@pytest.fixture(autouse=True)
def _resolve_legacy_temp_cwds(monkeypatch):
    """Use the linked checkout for workspace lookup in legacy temp-dir tests."""
    from orchestune.dispatch import dispatcher

    resolve = dispatcher._resolve_dispatch_shared_paths
    repository_cwd = Path(__file__).resolve().parents[1]

    def _resolve(args, cwd):
        if cwd is not None and (
            not cwd.resolve().is_relative_to(repository_cwd)
            or cwd.resolve().is_relative_to(repository_cwd / ".orchestune/tmp")
        ):
            cwd = repository_cwd
        return resolve(args, cwd)

    monkeypatch.setattr(dispatcher, "_resolve_dispatch_shared_paths", _resolve)


class TestBuildArgParser:
    def _parse_args(self, args=()):
        from orchestune.dispatch.dispatcher import _build_arg_parser

        return _build_arg_parser().parse_args(["--parent-issue", "100", *args])

    def test_apply_defaults_to_false_in_parser(self):
        args = self._parse_args([])
        assert args.apply is False

    def test_apply_flags_parse_correctly(self):
        assert self._parse_args(["--apply"]).apply is True
        with pytest.raises(SystemExit, match="2"):
            self._parse_args(["--no-apply"])

    def test_parent_issue_options(self):
        from orchestune.dispatch.dispatcher import _build_arg_parser

        parser = _build_arg_parser()
        assert parser.parse_args(["-p", "100"]).parent_issue == 100
        assert parser.parse_args(["--parent-issue", "100"]).parent_issue == 100
        with pytest.raises(SystemExit):
            parser.parse_args(["-p", "0"])
        with pytest.raises(SystemExit):
            parser.parse_args(["-p", "-1"])

    def test_dispatch_target_defaults_to_none_when_unspecified(self):
        args = self._parse_args([])
        assert args.dispatch_target is None

    @pytest.mark.parametrize(
        "target",
        [
            "local",
            "auto",
            "claude-cli",
            "agy-cli",
            "codex-cli",
            "grok-cli",
            "cloud-routine",
            "codex-cloud",
        ],
    )
    def test_dispatch_target_choices(self, target):
        args = self._parse_args(["--dispatch-target", target])
        assert args.dispatch_target == target

    def test_dispatch_target_invalid_choice_rejected(self):
        with pytest.raises(SystemExit):
            self._parse_args(["--dispatch-target", "invalid"])

    def test_max_concurrent_options(self):
        args = self._parse_args([])
        assert args.max_concurrent is None
        args = self._parse_args(["--max-concurrent", "5"])
        assert args.max_concurrent == 5
        with pytest.raises(SystemExit):
            self._parse_args(["--max-concurrent", "-1"])

    def test_profile_option(self):
        args = self._parse_args([])
        assert args.profile is None
        args = self._parse_args(["--profile", "deep-reasoning"])
        assert args.profile == "deep-reasoning"

    def test_allow_unsafe_option(self):
        args = self._parse_args([])
        assert args.allow_unsafe_agent_execution is False
        args = self._parse_args(["--allow-unsafe-agent-execution"])
        assert args.allow_unsafe_agent_execution is True

    def test_child_review_gate_option(self):
        args = self._parse_args([])
        assert args.child_review_gate is None
        args = self._parse_args(["--child-review-gate", "required"])
        assert args.child_review_gate == "required"
        args = self._parse_args(["--child-review-gate", "off"])
        assert args.child_review_gate == "off"
        with pytest.raises(SystemExit):
            self._parse_args(["--child-review-gate", "invalid"])

    @pytest.mark.parametrize(
        "removed_option",
        [
            "--max-tokens-per-window",
            "--max-tokens-per-task",
            "--reviewer-bot",
            "--codex-cloud-env",
            "--task-timeout-seconds",
            "--max-task-reclaims",
            "--early-death-window-seconds",
            "--max-early-death-retries",
            "--early-death-backoff-seconds",
            "--not-needed-review-timeout-seconds",
            "--zombie-gc",
            "--no-zombie-gc",
            "--model",
            "--effort",
            "--reasoning-effort",
            "--ci-command",
            "--run-state-path",
            "--worktree-root",
            "--log-dir",
            "--events-log-path",
            "--not-needed-review-state-path",
            "--routine-id",
            "--routine-token",
            "--local-cmd",
            "--consistency-repair-code",
        ],
    )
    def test_removed_options_raise_error(self, removed_option):
        """#1035: 削除された日常外オプションはCLIで渡すとエラーとなる。"""
        flag_args = [removed_option]
        if removed_option not in {"--zombie-gc", "--no-zombie-gc"}:
            flag_args.append("val")
        with pytest.raises(SystemExit):
            self._parse_args(flag_args)


class TestDispatcherCliSingleResponsibility:
    def test_parser_option_groups_preserve_all_destinations(self):
        from orchestune.dispatch.dispatcher import _build_arg_parser

        parser = _build_arg_parser()
        destinations = {action.dest for action in parser._actions}
        assert destinations == {
            "help",
            "parent_issue",
            "parents",
            "apply",
            "dispatch_target",
            "max_concurrent",
            "loop",
            "interval",
            "max_cycles",
            "max_duration_seconds",
            "max_consecutive_errors",
            "bell",
            "stop_at_final_pr",
            "profile",
            "dispatch_profile",
            "child_review_gate",
            "allow_unsafe_agent_execution",
            "semantic_review_mode",
            "final_acceptance_review",
            "force_integration_review",
            "integrate_only",
        }

    @pytest.mark.parametrize(
        ("statuses", "expected"),
        [
            ([], 0),
            ([PhaseStatus.SUCCESS], 0),
            ([PhaseStatus.RETRYABLE_FAILURE], 2),
            ([PhaseStatus.RETRYABLE_FAILURE, PhaseStatus.FATAL_FAILURE], 1),
        ],
    )
    def test_post_cycle_exit_code_is_calculated_independently(self, statuses, expected):
        from orchestune.dispatch.dispatcher import _post_cycle_exit_code

        results = [PhaseResult(phase_name="test", status=status) for status in statuses]
        assert _post_cycle_exit_code(results) == expected


class TestConfigDefaults:
    def test_config_defaults_load(self):
        from orchestune.dispatch.config.schema import validate_toml_config

        config_data = {
            "task-timeout-seconds": 1200,
            "max-task-reclaims": 5,
            "not-needed-review-timeout-seconds": 1800,
            "zombie-gc": False,
            "reviewer-bot": "claude",
        }
        defaults = validate_toml_config(config_data)
        assert defaults["task_timeout_seconds"] == 1200
        assert defaults["max_task_reclaims"] == 5
        assert defaults["not_needed_review_timeout_seconds"] == 1800
        assert defaults["zombie_gc"] is False
        assert defaults["reviewer_bot"] == "claude"

    def test_cli_reviewer_bot_overrides_config_default(self):
        from orchestune.dispatch.dispatcher import _build_arg_parser

        parser = _build_arg_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["--parent-issue", "100", "--reviewer-bot", "codex"])

    def test_config_defaults_validation_error(self):
        import pytest

        from orchestune.dispatch.dispatcher import _build_arg_parser, _config_defaults

        parser = _build_arg_parser()
        with pytest.raises(SystemExit):
            _config_defaults(parser, {"task-timeout-seconds": -1})

        with pytest.raises(SystemExit):
            _config_defaults(parser, {"zombie-gc": "invalid"})

        with pytest.raises(SystemExit):
            _config_defaults(parser, {"reviewer-bot": "gemini"})

        with pytest.raises(SystemExit):
            _config_defaults(parser, {"max-task-reclaims": -1})

        with pytest.raises(SystemExit):
            _config_defaults(parser, {"not-needed-review-timeout-seconds": -1})

    def test_dag_ignore_patterns_key_is_ignored_not_rejected(self):
        """#398/#404レビュー指摘: orchestune-dag CLIが同じ設定ファイル
        （orchestune.toml/[tool.orchestune]）から読む`dag_ignore_patterns`は
        dispatcher自身の引数ではないため、他のtypoと違って"unknown key"には
        せず無視して処理を継続できること。"""
        from orchestune.dispatch.dispatcher import _build_arg_parser, _config_defaults

        parser = _build_arg_parser()
        defaults = _config_defaults(
            parser,
            {
                "dag_ignore_patterns": ["(^|/)package.json$"],
                "max-concurrent": 3,
            },
        )
        assert "dag_ignore_patterns" not in defaults
        assert defaults["max_concurrent"] == 3

    def test_dag_similarity_threshold_key_is_ignored_not_rejected(self):
        """#407: orchestune-dag/orchestune-provisionが同じ設定ファイルから
        読む`dag_similarity_threshold`も、dag_ignore_patternsと同様に
        dispatcher自身の引数ではないため"unknown key"にせず無視できること。
        `_NON_DISPATCHER_CONFIG_KEYS`の完全一致リストへ個別に追記する方式
        だと、こうした「他ツール専用の新規キー」が増えるたびに手動追記が
        必要になる（Issue #407 項目3）。"""
        from orchestune.dispatch.dispatcher import _build_arg_parser, _config_defaults

        parser = _build_arg_parser()
        defaults = _config_defaults(
            parser,
            {
                "dag_similarity_threshold": 0.5,
                "max-concurrent": 3,
            },
        )
        assert "dag_similarity_threshold" not in defaults
        assert defaults["max_concurrent"] == 3

    def test_hyphenated_dag_similarity_threshold_key_is_also_ignored(self):
        """`dag-similarity-threshold`エイリアス表記でも同様に無視されること。"""
        from orchestune.dispatch.dispatcher import _build_arg_parser, _config_defaults

        parser = _build_arg_parser()
        defaults = _config_defaults(
            parser,
            {"dag-similarity-threshold": 0.5},
        )
        assert "dag_similarity_threshold" not in defaults
        assert "dag-similarity-threshold" not in defaults

    def test_misspelled_dag_key_is_still_rejected(self):
        """#415レビュー指摘: `dag_`prefixだけで無条件に許可すると、
        `dag_similarity_treshold`（スペルミス）や`dag_ignore_pattern`
        （末尾のs脱落）のようなtypoも黙って無視され、設定が効いていない
        ことにユーザーが気づけない。既知の共有DAGキー名の完全一致でのみ
        無視し、それ以外の`dag_`始まりキーは引き続き"unknown key"として
        拒否すること。"""
        from orchestune.dispatch.dispatcher import _build_arg_parser, _config_defaults

        parser = _build_arg_parser()
        with pytest.raises(SystemExit):
            _config_defaults(parser, {"dag_similarity_treshold": 0.5})

        with pytest.raises(SystemExit):
            _config_defaults(parser, {"dag_ignore_pattern": ["a.py"]})

    def test_mixed_separator_dag_key_is_still_rejected(self):
        """#415レビュー再指摘: 区切り文字が混在したtypo（`dag_similarity-threshold`
        や`dag-ignore_patterns`）は、`_normalize_config_key`のハイフン→
        アンダースコア正規化を経ると許可リストの正確な表記
        （`dag_similarity_threshold`/`dag_ignore_patterns`）に一致して
        しまい、"unknown key"検知をすり抜けてしまう。しかも
        `extract_dag_similarity_threshold`/`extract_dag_ignore_patterns`は
        元のキー文字列（正規化前）でしか値を読まないため、この場合は
        気づかれないまま値が一切読み取られずデフォルトへフォールバックする
        （二重の見逃し）。混在表記は正規のスペリングでは無いため、
        引き続き"unknown key"として拒否すること。"""
        from orchestune.dispatch.dispatcher import _build_arg_parser, _config_defaults

        parser = _build_arg_parser()
        with pytest.raises(SystemExit):
            _config_defaults(parser, {"dag_similarity-threshold": 0.5})

        with pytest.raises(SystemExit):
            _config_defaults(parser, {"dag-ignore_patterns": ["a.py"]})

    def test_unrelated_unknown_key_is_still_rejected(self):
        """`dag_ignore_patterns`の許容リストがdispatcher自身の設定の
        typo検知（意図的な仕様）を無効化しないこと。"""
        import pytest

        from orchestune.dispatch.dispatcher import _build_arg_parser, _config_defaults

        parser = _build_arg_parser()
        with pytest.raises(SystemExit):
            _config_defaults(parser, {"max-concurent": 5})


class TestMainDispatchTargetAutoDetection:
    """#121: --dispatch-target未指定時、mainが実行環境に応じた実ディスパッチ先を
    build_dispatch_targetへ渡すことを検証する（ダミー動作への誤フォールバック防止）。"""

    def _empty_report(self):
        return CycleReport(
            selected=[],
            quota_slots_available=0,
            lock_changes={"to_lock": [], "to_unlock": []},
            deviation_events=[],
            completion_events=[],
            promotion_events=[],
            applied=False,
        )

    def test_defaults_to_auto_outside_github_actions(self, tmp_path, monkeypatch):
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
        mock_build = Mock()
        mock_run = Mock(return_value=self._empty_report())
        runtime = DispatcherRuntime(
            build_dispatch_target=mock_build,
            run_dispatch_cycle=mock_run,
        )
        main(
            [
                "--parent-issue",
                "100",
            ],
            cwd=tmp_path,
            runtime=runtime,
        )

        assert mock_build.call_args.args[0].dispatch_target_name == "auto"

    def test_defaults_to_cloud_routine_in_github_actions(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        mock_build = Mock()
        mock_run = Mock(return_value=self._empty_report())
        runtime = DispatcherRuntime(
            build_dispatch_target=mock_build,
            run_dispatch_cycle=mock_run,
        )
        main(
            [
                "--parent-issue",
                "100",
            ],
            cwd=tmp_path,
            runtime=runtime,
        )

        assert mock_build.call_args.args[0].dispatch_target_name == "cloud-routine"

    def test_explicit_local_wins_even_inside_github_actions(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        mock_build = Mock()
        mock_run = Mock(return_value=self._empty_report())
        runtime = DispatcherRuntime(
            build_dispatch_target=mock_build,
            run_dispatch_cycle=mock_run,
        )
        main(
            [
                "--parent-issue",
                "100",
                "--dispatch-target",
                "local",
            ],
            cwd=tmp_path,
            runtime=runtime,
        )

        assert mock_build.call_args.args[0].dispatch_target_name == "local"

    def test_explicit_reviewer_bot_is_forwarded_to_target_builder(self, tmp_path):
        (tmp_path / "orchestune.toml").write_text(
            "reviewer-bot = 'codex'\n", encoding="utf-8"
        )
        mock_build = Mock()
        mock_run = Mock(return_value=self._empty_report())
        runtime = DispatcherRuntime(
            build_dispatch_target=mock_build,
            run_dispatch_cycle=mock_run,
        )
        main(
            [
                "--parent-issue",
                "100",
            ],
            cwd=tmp_path,
            runtime=runtime,
        )

        assert mock_build.call_args.args[0].reviewer_bot == "codex"

    def test_cli_model_and_effort_flags_removed(self, tmp_path):
        with pytest.raises(SystemExit):
            main(
                ["--parent-issue", "100", "--model", "claude-3-7-sonnet"], cwd=tmp_path
            )
        with pytest.raises(SystemExit):
            main(["--parent-issue", "100", "--effort", "high"], cwd=tmp_path)
        with pytest.raises(SystemExit):
            main(["--parent-issue", "100", "--reasoning-effort", "low"], cwd=tmp_path)

    def test_cli_profile_override_forwarded_to_dispatcher_config(self, tmp_path):
        (tmp_path / "orchestune.toml").write_text(
            'default_execution_profile = "deep-reasoning"\n[execution_profiles.deep-reasoning.local]\n',
            encoding="utf-8",
        )
        mock_cycle = Mock(return_value=self._empty_report())
        runtime = DispatcherRuntime(run_dispatch_cycle=mock_cycle)
        main(
            [
                "--parent-issue",
                "100",
                "--dispatch-target",
                "local",
                "--profile",
                "deep-reasoning",
            ],
            cwd=tmp_path,
            runtime=runtime,
        )

        config = mock_cycle.call_args.args[0]
        assert config.profile == "deep-reasoning"


class TestDispatchProfileCliAndLoaderIntegration:
    """#2561: --dispatch-profile CLI integration, precedence, and integrate_only resolution."""

    @pytest.fixture(autouse=True)
    def _isolate_workspace(self, tmp_path, monkeypatch):
        import orchestune.claim.workspace as claim_workspace

        monkeypatch.setattr(
            claim_workspace, "resolve_checkout_roots", lambda _p: (tmp_path, tmp_path)
        )

    def test_builtin_integrate_loop_equivalent_to_explicit_flags(
        self, tmp_path, monkeypatch
    ):
        from orchestune.dispatch.config import loader
        from orchestune.dispatch.loop import DispatchLoopOptions, resolve_loop_options
        from orchestune.dispatch.targets import build_dispatch_target

        toml_data = {
            "dispatch_profiles": {
                "integrate-loop": {"dispatch_target": "codex-cli"},
            }
        }
        monkeypatch.setattr(loader, "validate_toml_config", lambda d: dict(d))

        built_configs: list[object] = []

        def spy_build_target(cfg):
            built_configs.append(cfg)
            return build_dispatch_target(cfg)

        profiled_loop_holder: list[object] = []
        profiled_cfg = loader.load_and_resolve_config(
            [
                "-p",
                "100",
                "--dispatch-profile",
                "integrate-loop",
                "--apply",
                "--allow-unsafe-agent-execution",
            ],
            cwd=tmp_path,
            forge=Mock(),
            load_config_fn=lambda _root: dict(toml_data),
            build_target_fn=spy_build_target,
            resolve_paths_fn=lambda _a, _c: (
                tmp_path / "run_state.json",
                tmp_path / "worktrees",
            ),
            on_dispatch_profile_resolved=lambda _name, _prof, loop_args: (
                profiled_loop_holder.append(loop_args)
            ),
        )
        explicit_parsed = loader.build_arg_parser().parse_args(
            [
                "-p",
                "100",
                "--apply",
                "--integrate-only",
                "--loop",
                "--dispatch-target",
                "codex-cli",
                "--allow-unsafe-agent-execution",
            ]
        )
        explicit_cfg = loader.load_and_resolve_config(
            cwd=tmp_path,
            forge=Mock(),
            load_config_fn=lambda _root: dict(toml_data),
            build_target_fn=spy_build_target,
            resolve_paths_fn=lambda _a, _c: (
                tmp_path / "run_state.json",
                tmp_path / "worktrees",
            ),
            parsed_args=explicit_parsed,
        )

        assert profiled_cfg.integrate_only is True
        assert explicit_cfg.integrate_only is True
        assert profiled_cfg.apply is True
        assert len(built_configs) == 2
        assert built_configs[0] == built_configs[1]
        assert len(profiled_loop_holder) == 1
        assert (
            resolve_loop_options(
                profiled_loop_holder[0], apply=profiled_cfg.apply, report_path=None
            )
            == resolve_loop_options(
                explicit_parsed, apply=explicit_cfg.apply, report_path=None
            )
            == DispatchLoopOptions(interval=180)
        )

    def test_precedence_cli_gt_profile_gt_toml_and_arg_order_independence(
        self, tmp_path, monkeypatch
    ):
        from orchestune.dispatch.config import loader
        from orchestune.dispatch.loop import DispatchLoopOptions, resolve_loop_options

        toml_data = {
            "dispatch_target": "local",
            "default_execution_profile": "deep",
            "execution_profiles": {
                "deep": {
                    "claude-cli": {"model": "claude-sonnet-4-20250514"},
                    "codex-cli": {"model": "gpt-5.4"},
                }
            },
            "dispatch_profiles": {
                "custom": {
                    "dispatch_target": "codex-cli",
                    "loop": True,
                    "interval": 120,
                    "max_cycles": 5,
                }
            },
        }
        monkeypatch.setattr(loader, "validate_toml_config", lambda d: dict(d))

        cfg_profile = loader.load_and_resolve_config(
            ["-p", "100", "--dispatch-profile", "custom", "--profile", "deep"],
            cwd=tmp_path,
            forge=Mock(),
            load_config_fn=lambda _root: dict(toml_data),
            resolve_paths_fn=lambda _a, _c: (
                tmp_path / "run_state.json",
                tmp_path / "worktrees",
            ),
        )
        assert getattr(cfg_profile.dispatch_target, "target_name", None) == "codex-cli"
        assert cfg_profile.profile == "deep"

        for argv in (
            [
                "-p",
                "100",
                "--dispatch-profile",
                "custom",
                "--dispatch-target",
                "claude-cli",
                "--interval",
                "45",
                "--apply",
                "--allow-unsafe-agent-execution",
                "--profile",
                "deep",
            ],
            [
                "-p",
                "100",
                "--interval",
                "45",
                "--dispatch-target",
                "claude-cli",
                "--profile",
                "deep",
                "--apply",
                "--allow-unsafe-agent-execution",
                "--dispatch-profile",
                "custom",
            ],
        ):
            loop_holder: list[object] = []
            cfg_cli = loader.load_and_resolve_config(
                argv,
                cwd=tmp_path,
                forge=Mock(),
                load_config_fn=lambda _root: dict(toml_data),
                resolve_paths_fn=lambda _a, _c: (
                    tmp_path / "run_state.json",
                    tmp_path / "worktrees",
                ),
                on_dispatch_profile_resolved=(
                    lambda _n, _p, loop_args, holder=loop_holder: holder.append(
                        loop_args
                    )
                ),
            )
            assert getattr(cfg_cli.dispatch_target, "target_name", None) == "claude-cli"
            assert cfg_cli.profile == "deep"
            assert resolve_loop_options(
                loop_holder[0], apply=cfg_cli.apply, report_path=None
            ) == DispatchLoopOptions(interval=45, max_cycles=5)

    def test_integrate_only_single_resolution_and_conflict(self, tmp_path, monkeypatch):
        from orchestune.config_contracts import ConfigError
        from orchestune.dispatch.config import loader
        from orchestune.dispatch.targets import build_dispatch_target

        monkeypatch.setattr(loader, "validate_toml_config", lambda d: dict(d))
        built_integrate_only: list[bool] = []

        def spy_build(cfg):
            built_integrate_only.append(cfg.integrate_only)
            return build_dispatch_target(cfg)

        cfg_once = loader.load_and_resolve_config(
            ["-p", "100", "--dispatch-profile", "integrate-once"],
            cwd=tmp_path,
            forge=Mock(),
            load_config_fn=lambda _root: {},
            build_target_fn=spy_build,
            resolve_paths_fn=lambda _a, _c: (
                tmp_path / "run_state.json",
                tmp_path / "worktrees",
            ),
        )
        assert cfg_once.integrate_only is True
        assert built_integrate_only[-1] is True

        cfg_or = loader.load_and_resolve_config(
            ["-p", "100", "--dispatch-profile", "worker-loop"],
            cwd=tmp_path,
            forge=Mock(),
            load_config_fn=lambda _root: {"integrate_only": True},
            build_target_fn=spy_build,
            resolve_paths_fn=lambda _a, _c: (
                tmp_path / "run_state.json",
                tmp_path / "worktrees",
            ),
        )
        assert cfg_or.integrate_only is True
        assert built_integrate_only[-1] is True

        conflict_toml = {
            "integrate_only": True,
            "dispatch_profiles": {"no-int": {"integrate_only": False}},
        }
        with pytest.raises(ConfigError, match="integrate_only"):
            loader.load_and_resolve_config(
                [
                    "-p",
                    "100",
                    "--dispatch-profile",
                    "no-int",
                    "--integrate-only",
                ],
                cwd=tmp_path,
                forge=Mock(),
                load_config_fn=lambda _root: dict(conflict_toml),
                resolve_paths_fn=lambda _a, _c: (
                    tmp_path / "run_state.json",
                    tmp_path / "worktrees",
                ),
            )

    def test_unknown_dispatch_profile_rejected(self, tmp_path):
        from orchestune.config_contracts import ConfigError
        from orchestune.dispatch.config import loader

        with pytest.raises(ConfigError, match="unknown dispatch profile"):
            loader.load_and_resolve_config(
                ["-p", "100", "--dispatch-profile", "does-not-exist"],
                cwd=tmp_path,
                forge=Mock(),
                load_config_fn=lambda _root: {},
            )

    def test_dispatcher_main_with_dispatch_profile_logs_expanded_values(
        self, tmp_path, monkeypatch, capsys
    ):
        from orchestune.dispatch import dispatcher
        from orchestune.dispatch.config import loader, model
        from orchestune.dispatch.loop import DispatchLoopOptions

        captured: dict[str, object] = {}

        def fake_run_loop(cfg, loop_options, *, run_cycle):
            captured["config"] = cfg
            captured["loop_options"] = loop_options
            return 0

        monkeypatch.setattr(model, "GitHubForge", lambda: Mock())
        monkeypatch.setattr(dispatcher, "run_dispatch_loop", fake_run_loop)
        monkeypatch.setattr(loader, "validate_toml_config", lambda d: dict(d))

        rt = DispatcherRuntime(
            load_config_file=lambda _root: {"ci_command": "true"},
            resolve_shared_paths=lambda _a, _c: (
                tmp_path / "run_state.json",
                tmp_path / "worktrees",
            ),
        )
        code = main(
            [
                "-p",
                "42",
                "--dispatch-profile",
                "integrate-loop",
                "--apply",
                "--allow-unsafe-agent-execution",
            ],
            cwd=tmp_path,
            runtime=rt,
        )
        assert code == 0
        assert captured["loop_options"] == DispatchLoopOptions(interval=180)
        assert captured["config"].integrate_only is True
        err = capsys.readouterr().err
        assert "integrate-loop" in err
        assert "integrate_only=True" in err
        assert "loop=True" in err
        assert "interval=180" in err
        assert "allow_unsafe_agent_execution" not in err
        assert "apply=" not in err

    def test_dispatcher_main_without_dispatch_profile_omits_profile_log(
        self, tmp_path, monkeypatch, capsys
    ):
        from orchestune.dispatch import dispatcher
        from orchestune.dispatch.config import model

        monkeypatch.setattr(model, "GitHubForge", lambda: Mock())
        monkeypatch.setattr(dispatcher, "run_dispatch_loop", lambda *_a, **_kw: 0)
        rt = DispatcherRuntime(
            load_config_file=lambda _root: {"ci_command": "true"},
            resolve_shared_paths=lambda _a, _c: (
                tmp_path / "run_state.json",
                tmp_path / "worktrees",
            ),
        )
        code = main(
            ["-p", "42", "--apply", "--loop"],
            cwd=tmp_path,
            runtime=rt,
        )
        assert code == 0
        assert "dispatch_profile=" not in capsys.readouterr().err

    def test_dispatch_profile_loop_constraints_preserved(
        self, tmp_path, monkeypatch, capsys
    ):
        from orchestune.dispatch.config import loader, model

        monkeypatch.setattr(model, "GitHubForge", lambda: Mock())
        monkeypatch.setattr(loader, "validate_toml_config", lambda d: dict(d))
        rt = DispatcherRuntime(
            load_config_file=lambda _root: {
                "ci_command": "true",
                "dispatch_profiles": {"bad-no-loop": {"interval": 90}},
            },
            resolve_shared_paths=lambda _a, _c: (
                tmp_path / "run_state.json",
                tmp_path / "worktrees",
            ),
        )

        with pytest.raises(SystemExit) as exc_no_apply:
            main(
                ["-p", "42", "--dispatch-profile", "worker-loop"],
                cwd=tmp_path,
                runtime=rt,
            )
        assert exc_no_apply.value.code == 2
        assert "--loop requires --apply" in capsys.readouterr().err

        monkeypatch.setenv("ORCHESTUNE_DISPATCH_REPORT_PATH", "out.json")
        with pytest.raises(SystemExit) as exc_report:
            main(
                ["-p", "42", "--dispatch-profile", "integrate-loop", "--apply"],
                cwd=tmp_path,
                runtime=rt,
            )
        assert exc_report.value.code == 2
        assert "ORCHESTUNE_DISPATCH_REPORT_PATH" in capsys.readouterr().err
        monkeypatch.delenv("ORCHESTUNE_DISPATCH_REPORT_PATH")

        with pytest.raises(SystemExit) as exc_no_loop:
            main(
                ["-p", "42", "--dispatch-profile", "bad-no-loop", "--apply"],
                cwd=tmp_path,
                runtime=rt,
            )
        assert exc_no_loop.value.code == 2
        assert "Loop options require --loop" in capsys.readouterr().err

    def test_hyphen_dispatch_profiles_table_loads_through_real_validator(
        self, tmp_path
    ):
        # Regression (#2570 semantic review): with the supported
        # [dispatch-profiles.<name>] spelling, validate_toml_config keeps both
        # the raw hyphen key and the normalized underscore key, and the loader
        # then re-extracted profiles from that validated dict and raised a
        # duplicate-table ConfigError -- stopping every dispatch startup, with
        # or without --dispatch-profile. Unlike the tests above, this one must
        # not stub out validate_toml_config.
        from orchestune.dispatch.config import loader

        toml_data = {
            "dispatch-profiles": {
                "custom": {"loop": True, "max-cycles": 3},
            }
        }
        resolved: list[object] = []

        def load(argv):
            return loader.load_and_resolve_config(
                argv,
                cwd=tmp_path,
                forge=Mock(),
                load_config_fn=lambda _root: dict(toml_data),
                build_target_fn=lambda _cfg: Mock(),
                resolve_paths_fn=lambda _a, _c: (
                    tmp_path / "run_state.json",
                    tmp_path / "worktrees",
                ),
                on_dispatch_profile_resolved=lambda name, prof, loop_args: (
                    resolved.append((name, prof, loop_args))
                ),
            )

        load(["-p", "100"])
        assert resolved[-1][0] is None
        assert resolved[-1][1] is None

        load(["-p", "100", "--dispatch-profile", "custom"])
        name, profile, loop_args = resolved[-1]
        assert name == "custom"
        assert profile.loop is True
        assert profile.max_cycles == 3
        assert loop_args.loop is True
        assert loop_args.max_cycles == 3
