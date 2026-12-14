"""dispatch_rebase内のリベース判定ルール（decide層）テスト。

`tests/test_dispatch_rebase.py`の肥大化解消のため分割している（#347）。
実際のgitコマンド実行を伴うrebase適用テストは`test_dispatch_rebase_git.py`、
通知処理・エンドツーエンド統合テストは`test_dispatch_rebase.py`に残している。
"""

from unittest.mock import MagicMock, patch

from orchestune.dag.models import compile_extra_ignore_patterns
from orchestune.dependencies.assessment import (
    DependencyAssessment,
    assess_dependencies,
)
from orchestune.dependencies.resolution import (
    REASON_MISSING,
    TaskDependencies,
    UnresolvedDependency,
    build_legacy_dag_inputs,
)
from orchestune.dispatch import rebase as rebase_module
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.rebase import (
    FootprintDeviationDecision,
    RebaseContext,
    _apply_footprint_deviation_outcome,
    _build_subtasks_for_recompute,
    _decide_rebase_needed,
    _decide_rebase_target,
    _try_auto_rebase,
)
from orchestune.dispatch.rebase import (
    _decide_footprint_deviation_outcome as _decide_footprint_deviation_outcome_impl,
)
from orchestune.dispatch.scoring import Task
from orchestune.ledger.run_state import ActiveWorktree, RunState
from tests.dispatch_test_support import make_test_active_worktree, make_test_task


def _decide_footprint_deviation_outcome(
    active, deviated, tasks_by_issue, config, derived_inputs=None
):
    if derived_inputs is None:
        derived_inputs = build_legacy_dag_inputs(tuple(tasks_by_issue.values()))
    return _decide_footprint_deviation_outcome_impl(
        active, deviated, tasks_by_issue, config, derived_inputs
    )


class _PolicyView:
    def __init__(
        self,
        dependency_resolution: dict[int, TaskDependencies],
        *,
        done: set[int] | None = None,
        ci_passed: set[int] | None = None,
        branches: dict[int, str] | None = None,
    ) -> None:
        self.dependency_resolution = dependency_resolution
        self.done = done or set()
        self.ci_passed = ci_passed or set()
        self.branches = branches or {}

    def assess_dependencies(self, issue_number: int) -> DependencyAssessment | None:
        dependencies = self.dependency_resolution.get(issue_number)
        if dependencies is None:
            return None
        return assess_dependencies(dependencies, self)

    def is_effectively_done(self, issue_number: int) -> bool:
        return issue_number in self.done

    def has_changes_requested(self, issue_number: int) -> bool:
        return False

    def is_ci_passed(self, issue_number: int) -> bool:
        return issue_number in self.ci_passed

    def canonical_branch(self, issue_number: int) -> str | None:
        return self.branches.get(issue_number)


def _task(**overrides):
    """rebase系テストの既定Task（footprintを宣言した`status:in-progress`）。"""
    defaults = {"footprint": ("src/foo.py",)}
    defaults.update(overrides)
    return make_test_task(**defaults)


def _active(**overrides):
    """rebase系テストの既定ActiveWorktree（footprintを宣言済み）。"""
    defaults = {"declared_footprint": ("src/foo.py",)}
    defaults.update(overrides)
    return make_test_active_worktree(**defaults)


def _context(
    active: ActiveWorktree,
    task: Task,
    run_state: RunState,
    config: DispatcherConfig,
    *,
    ci_passed_pr_issue_numbers: set[int],
    branch_by_issue_number: dict[int, str],
    dependency_resolution: dict[int, TaskDependencies] | None = None,
) -> RebaseContext:
    dependencies = _PolicyView(
        dependency_resolution or {},
        ci_passed=ci_passed_pr_issue_numbers,
        branches=branch_by_issue_number,
    )
    return RebaseContext(
        active=active,
        active_task=task,
        key="1",
        run_state=run_state,
        dependencies=dependencies,
        config=config,
    )


class TestDecideFootprintDeviationOutcome:
    """decide層: DAG再計算自体は純粋計算で、githubへの通知やactive/run_stateの
    変更は行わない。"""

    def test_recompute_builder_accepts_only_derived_inputs(self):
        task = _task()
        derived_inputs = build_legacy_dag_inputs((task,))

        assert _build_subtasks_for_recompute(derived_inputs) == {
            task.subtask_id: derived_inputs[0]
        }

    def test_already_forced_serial_is_noop(self, tmp_path, fake_forge):
        active = _active(forced_serial=True)
        decision = _decide_footprint_deviation_outcome(
            active,
            ["src/foo.py"],
            {},
            DispatcherConfig(
                parent_issue_number=100,
                events_log_path=tmp_path / "events.jsonl",
                forge=fake_forge,
            ),
        )
        assert decision.action == "already_forced_serial"

    def test_unknown_subtask_is_skipped(self, tmp_path, fake_forge):
        active = _active()
        decision = _decide_footprint_deviation_outcome(
            active,
            ["src/foo.py"],
            {},
            DispatcherConfig(
                parent_issue_number=100,
                events_log_path=tmp_path / "events.jsonl",
                forge=fake_forge,
            ),
        )
        assert decision.action == "skipped_unknown_subtask"

    def test_retry_limit_exceeded_forces_serial(self, tmp_path, fake_forge):
        active = _active(recompute_count=2)
        task = _task()
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            max_recompute_retries=2,
            forge=fake_forge,
        )
        with patch.object(
            rebase_module,
            "FootprintConflictChecker",
            autospec=True,
        ) as mock_checker:
            decision = _decide_footprint_deviation_outcome(
                active, ["src/foo.py"], {1: task}, config
            )
        mock_checker.assert_not_called()
        assert decision.action == "forced_serial"
        assert decision.recompute_count == 2
        # decide層はactive.forced_serialを書き換えない
        assert active.launch.forced_serial is False

    def test_under_retry_limit_recomputes(self, tmp_path, fake_forge):
        active = _active(recompute_count=0)
        task = _task()
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            max_recompute_retries=2,
            forge=fake_forge,
        )
        decision = _decide_footprint_deviation_outcome(
            active, ["src/bar.py"], {1: task}, config
        )
        assert decision.action == "recomputed"
        assert decision.subtask_id == "task-a"
        # decide層はactive.recompute_countを書き換えない
        assert active.launch.recompute_count == 0

    def test_recompute_reports_conflict_for_shared_manifest_by_default(
        self, tmp_path, fake_forge
    ):
        # #398/#404: dag_ignore_patterns未指定時は既存挙動どおり、
        # 実行中に新たに触れたファイル（package.json）が既存の他サブタスクと
        # 衝突すれば競合として検知されること（後方互換の確認）
        active = _active(recompute_count=0, declared_footprint=("src/only_a.py",))
        task_a = _task(subtask_id="task-a", footprint=("src/only_a.py",))
        task_b = _task(issue_number=2, subtask_id="task-b", footprint=("package.json",))
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            forge=fake_forge,
        )
        decision = _decide_footprint_deviation_outcome(
            active, ["package.json"], {1: task_a, 2: task_b}, config
        )
        assert decision.action == "recomputed"
        assert len(decision.conflicts) == 1

    def test_dag_ignore_patterns_suppresses_recompute_conflict(
        self, tmp_path, fake_forge
    ):
        # #398/#404: orchestune-dag向けに設定したdag_ignore_patternsは、
        # dispatcherの実行時DAG再計算（footprint逸脱時）にも適用され、
        # 初回検証で無視される設定のファイルの衝突を誤って競合検知しないこと
        active = _active(recompute_count=0, declared_footprint=("src/only_a.py",))
        task_a = _task(subtask_id="task-a", footprint=("src/only_a.py",))
        task_b = _task(issue_number=2, subtask_id="task-b", footprint=("package.json",))
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            dag_ignore_patterns=compile_extra_ignore_patterns([r"(^|/)package\.json$"]),
            forge=fake_forge,
        )
        decision = _decide_footprint_deviation_outcome(
            active, ["package.json"], {1: task_a, 2: task_b}, config
        )
        assert decision.action == "recomputed"
        assert decision.conflicts == []

    def test_dag_similarity_threshold_is_forwarded_to_recompute(
        self, tmp_path, fake_forge
    ):
        """#407/#415レビュー指摘: dag_similarity_thresholdもdag_ignore_patterns
        と同様に実行時DAG再計算（footprint逸脱時）へ伝搬させること。伝搬しないと、
        orchestune-dagで意図的に低い閾値へ変更したエッジがrecompute側の
        既定閾値で計算し直され、結果が食い違いうる。"""
        active = _active(recompute_count=0, declared_footprint=("src/only_a.py",))
        task_a = _task(subtask_id="task-a", footprint=("src/only_a.py",))
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            dag_similarity_threshold=0.1,
            forge=fake_forge,
        )

        with patch(
            "orchestune.dispatch.rebase.FootprintConflictChecker",
            autospec=True,
        ) as mock_checker:
            mock_checker.return_value.check.return_value = []
            _decide_footprint_deviation_outcome(
                active, ["package.json"], {1: task_a}, config
            )

        assert mock_checker.call_args.kwargs.get("threshold") == 0.1


class TestDecideRebaseTarget:
    """#799: `_decide_rebase_target`は`dependency_resolution`が解決済みの
    Issue番号で判定する（親Issueでスコープした解決結果を使い、subtask_id
    文字列を直接見ない）。"""

    def test_no_depends_on_returns_none(self):
        task = _task(depends_on=())
        deps = {1: TaskDependencies()}
        assert _decide_rebase_target(task, _PolicyView(deps)) is None

    def test_returns_branch_when_exactly_one_ci_passed_dependency_exists(self):
        task = _task(depends_on=("task-x", "task-y"))
        deps = {
            1: TaskDependencies(resolved=(2, 3)),
            3: TaskDependencies(),
        }
        branch = _decide_rebase_target(
            task,
            _PolicyView(
                deps,
                done={2},
                ci_passed={3},
                branches={3: "claude/issue-2-task-y"},
            ),
        )
        assert branch == "claude/issue-2-task-y"

    def test_no_ci_passed_dependency_returns_none(self):
        task = _task(depends_on=("task-x",))
        deps = {1: TaskDependencies(resolved=(2,))}
        assert _decide_rebase_target(task, _PolicyView(deps)) is None

    def test_multiple_ci_passed_dependencies_return_none(self):
        task = _task(depends_on=("task-x", "task-y"))
        deps = {1: TaskDependencies(resolved=(2, 3))}
        assert (
            _decide_rebase_target(
                task,
                _PolicyView(
                    deps,
                    ci_passed={2, 3},
                    branches={
                        2: "claude/issue-2-task-x",
                        3: "claude/issue-3-task-y",
                    },
                ),
            )
            is None
        )

    def test_unresolved_dependency_blocks_auto_rebase(self):
        """#799: 未解決の依存が1件でもあれば、他が解決済みでもリベース先を推測しない。"""
        task = _task(depends_on=("task-x", "task-y"))
        deps = {
            1: TaskDependencies(
                resolved=(3,),
                unresolved=(UnresolvedDependency(raw="task-x", reason=REASON_MISSING),),
            )
        }
        assert (
            _decide_rebase_target(
                task,
                _PolicyView(
                    deps,
                    ci_passed={3},
                    branches={3: "claude/issue-3-task-y"},
                ),
            )
            is None
        )

    def test_done_dependencies_are_ignored_when_exactly_one_ci_passed(self):
        task = _task(depends_on=("task-x", "task-y"))
        deps = {
            1: TaskDependencies(resolved=(2, 3)),
            3: TaskDependencies(),
        }
        branch = _decide_rebase_target(
            task,
            _PolicyView(
                deps,
                done={2},
                ci_passed={3},
                branches={3: "claude/issue-3-task-y"},
            ),
        )
        assert branch == "claude/issue-3-task-y"


class TestDecideRebaseNeeded:
    def test_ancestor_means_no_rebase_needed(self):
        with (
            patch("orchestune.dispatch.rebase.subprocess.run") as mock_run,
            patch(
                "orchestune.dispatch.rebase.resolve_local_or_remote_branch",
                autospec=True,
                return_value="main",
            ),
        ):
            mock_run.return_value.returncode = 0
            assert _decide_rebase_needed("main", "feature", "worktrees/w1") is False

    def test_not_ancestor_means_rebase_needed(self):
        with (
            patch("orchestune.dispatch.rebase.subprocess.run") as mock_run,
            patch(
                "orchestune.dispatch.rebase.resolve_local_or_remote_branch",
                autospec=True,
                return_value="main",
            ),
        ):
            mock_run.return_value.returncode = 1
            assert _decide_rebase_needed("main", "feature", "worktrees/w1") is True

    def test_returncode_128_logs_warning_and_returns_false(self):
        with (
            patch("orchestune.dispatch.rebase.subprocess.run") as mock_run,
            patch(
                "orchestune.dispatch.rebase.resolve_local_or_remote_branch",
                autospec=True,
                return_value="nonexistent-branch",
            ),
            patch(
                "orchestune.dispatch.rebase.logger.warning", autospec=True
            ) as mock_warn,
        ):
            mock_run.return_value.returncode = 128
            mock_run.return_value.stderr = (
                "fatal: Not a valid object name nonexistent-branch"
            )
            assert (
                _decide_rebase_needed("nonexistent-branch", "feature", "worktrees/w1")
                is False
            )
            mock_warn.assert_called_once()
            assert "128" in mock_warn.call_args[0][0]

    def test_missing_ref_resolution_failure_logs_warning_and_returns_false(self):
        with (
            patch(
                "orchestune.dispatch.rebase.resolve_local_or_remote_branch",
                autospec=True,
                side_effect=ValueError("Invalid ref name"),
            ),
            patch(
                "orchestune.dispatch.rebase.logger.warning", autospec=True
            ) as mock_warn,
        ):
            assert (
                _decide_rebase_needed("invalid..ref", "feature", "worktrees/w1")
                is False
            )
            mock_warn.assert_called_once()
            assert "Failed to resolve branch" in mock_warn.call_args[0][0]

    def test_os_error_logs_warning_and_returns_false(self):
        with (
            patch(
                "orchestune.dispatch.rebase.subprocess.run",
                side_effect=OSError("command not found"),
            ),
            patch(
                "orchestune.dispatch.rebase.resolve_local_or_remote_branch",
                autospec=True,
                return_value="main",
            ),
            patch(
                "orchestune.dispatch.rebase.logger.warning", autospec=True
            ) as mock_warn,
        ):
            assert _decide_rebase_needed("main", "feature", "worktrees/w1") is False
            mock_warn.assert_called_once()
            assert "OSError" in mock_warn.call_args[0][0]


class TestTryAutoRebase:
    def test_rebase_not_needed_returns_false(self, tmp_path, fake_forge):
        active = _active(branch="feature")
        task = _task(depends_on=("task-parent",))

        ci_passed_pr_issue_numbers = {2}
        branch_by_issue_number = {2: "parent-branch"}
        dependency_resolution = {
            1: TaskDependencies(resolved=(2,)),
            2: TaskDependencies(),
        }

        run_state = RunState(active_worktrees={})
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            forge=fake_forge,
        )

        with (
            patch(
                "orchestune.dispatch.rebase._decide_rebase_needed",
                autospec=True,
                return_value=False,
            ),
            patch(
                "orchestune.dispatch.rebase._apply_auto_rebase", autospec=True
            ) as mock_apply,
        ):
            result = _try_auto_rebase(
                _context(
                    active,
                    task,
                    run_state,
                    config,
                    ci_passed_pr_issue_numbers=ci_passed_pr_issue_numbers,
                    branch_by_issue_number=branch_by_issue_number,
                    dependency_resolution=dependency_resolution,
                )
            )

        assert result is False
        mock_apply.assert_not_called()

    def test_rebase_needed_returns_true(self, tmp_path, fake_forge):
        active = _active(branch="feature")
        task = _task(depends_on=("task-parent",))

        ci_passed_pr_issue_numbers = {2}
        branch_by_issue_number = {2: "parent-branch"}
        dependency_resolution = {
            1: TaskDependencies(resolved=(2,)),
            2: TaskDependencies(),
        }

        run_state = RunState(active_worktrees={})
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            forge=fake_forge,
        )

        with (
            patch(
                "orchestune.dispatch.rebase._decide_rebase_needed",
                autospec=True,
                return_value=True,
            ),
            patch(
                "orchestune.dispatch.rebase._apply_auto_rebase", autospec=True
            ) as mock_apply,
        ):
            context = _context(
                active,
                task,
                run_state,
                config,
                ci_passed_pr_issue_numbers=ci_passed_pr_issue_numbers,
                branch_by_issue_number=branch_by_issue_number,
                dependency_resolution=dependency_resolution,
            )
            result = _try_auto_rebase(context)

        assert result is True
        mock_apply.assert_called_once_with(context, "parent-branch")


class TestApplyFootprintDeviationOutcomePersistsRecoveryCounters:
    """#513: recompute_count/forced_serialをIssue本文へ永続化する（書き込み側）。
    読み出し側（自己修復）のテストはtest_dispatch_recovery.pyを参照。
    """

    def _forge_with_body(self, body: str):
        forge = MagicMock()
        forge.get_issue.return_value = MagicMock(body=body)
        return forge

    def test_recomputed_action_writes_incremented_recompute_count(self, tmp_path):
        active = _active(recompute_count=1)
        decision = FootprintDeviationDecision(
            action="recomputed", subtask_id="task-a", conflicts=[]
        )
        body = "```yaml\nsubtask_id: task-a\nrecompute_count: 1\n```\n"
        forge = self._forge_with_body(body)
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            apply=True,
            forge=forge,
        )

        _apply_footprint_deviation_outcome(
            active, ["src/bar.py"], decision, {"task-a": 1}, config
        )

        assert active.launch.recompute_count == 2
        forge.get_issue.assert_called_once_with(1)
        written_body = forge.update_issue_body.call_args.args[1]
        assert "recompute_count: 2" in written_body

    def test_forced_serial_action_writes_forced_serial_true(self, tmp_path):
        active = _active(recompute_count=2)
        decision = FootprintDeviationDecision(
            action="forced_serial", subtask_id="task-a", recompute_count=2
        )
        body = "```yaml\nsubtask_id: task-a\nrecompute_count: 2\n```\n"
        forge = self._forge_with_body(body)
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            apply=True,
            forge=forge,
        )

        _apply_footprint_deviation_outcome(
            active, ["src/bar.py"], decision, {"task-a": 1}, config
        )

        assert active.launch.forced_serial is True
        written_body = forge.update_issue_body.call_args.args[1]
        assert "forced_serial: true" in written_body

    def test_does_not_write_when_apply_is_false(self, tmp_path):
        """dry-run（dry run）では他の副作用と同様、書き込みを行わない。"""
        active = _active(recompute_count=1)
        decision = FootprintDeviationDecision(
            action="recomputed", subtask_id="task-a", conflicts=[]
        )
        forge = MagicMock()
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            apply=False,
            forge=forge,
        )

        _apply_footprint_deviation_outcome(
            active, ["src/bar.py"], decision, {"task-a": 1}, config
        )

        forge.get_issue.assert_not_called()
        forge.update_issue_body.assert_not_called()

    def test_does_not_write_when_value_already_matches(self, tmp_path):
        """既に本文の値が一致していれば無駄なupdate_issue_body呼び出しをしない。"""
        active = _active(recompute_count=1)
        decision = FootprintDeviationDecision(
            action="recomputed", subtask_id="task-a", conflicts=[]
        )
        body = "```yaml\nsubtask_id: task-a\nrecompute_count: 2\n```\n"
        forge = self._forge_with_body(body)
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            apply=True,
            forge=forge,
        )

        _apply_footprint_deviation_outcome(
            active, ["src/bar.py"], decision, {"task-a": 1}, config
        )

        forge.update_issue_body.assert_not_called()

    def test_stale_active_counters_never_lower_the_persisted_body(self, tmp_path):
        """#1280: an execution that does not know the persisted budget (count 0)
        recomputes once more, but the body keeps the larger count and the
        forced_serial it already holds."""
        active = _active(recompute_count=0)
        decision = FootprintDeviationDecision(
            action="recomputed", subtask_id="task-a", conflicts=[]
        )
        body = "```yaml\nsubtask_id: task-a\nrecompute_count: 2\nforced_serial: true\n```\n"
        forge = self._forge_with_body(body)
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            apply=True,
            forge=forge,
        )

        _apply_footprint_deviation_outcome(
            active, ["src/bar.py"], decision, {"task-a": 1}, config
        )

        forge.update_issue_body.assert_not_called()

    def test_write_back_merges_the_body_and_the_execution_counters(self, tmp_path):
        active = _active(recompute_count=1, forced_serial=True)
        decision = FootprintDeviationDecision(
            action="recomputed", subtask_id="task-a", conflicts=[]
        )
        body = "```yaml\nsubtask_id: task-a\nrecompute_count: 2\n```\n"
        forge = self._forge_with_body(body)
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            apply=True,
            forge=forge,
        )

        _apply_footprint_deviation_outcome(
            active, ["src/bar.py"], decision, {"task-a": 1}, config
        )

        written_body = forge.update_issue_body.call_args[0][1]
        assert "recompute_count: 2" in written_body
        assert "forced_serial: true" in written_body

    def test_persists_body_before_publishing_the_durable_label(self, tmp_path):
        """#516レビュー指摘: `add_label`成功後、`_persist_recovery_counters`が
        落ちる（プロセス停止・API失敗）と、GitHub上には永続的な
        `status:force-serial`ラベルが付いているのにIssue本文の
        `forced_serial`はfalseのまま、という不整合が残る。typed recovery
        projectionは本文とラベルを照合するが、本文を先に永続化すれば
        どちらの観測経路でも既に強制直列化済みの事実を失わない。

        本文の永続化がラベル付与より先に行われることを検証する:
        `add_label`が例外を送出しても、その時点で本文は既に書き込み
        済みでなければならない。
        """
        active = _active(recompute_count=2)
        decision = FootprintDeviationDecision(
            action="forced_serial", subtask_id="task-a", recompute_count=2
        )
        body = "```yaml\nsubtask_id: task-a\nrecompute_count: 2\n```\n"
        forge = self._forge_with_body(body)
        forge.add_label.side_effect = RuntimeError("simulated crash after persist")
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            apply=True,
            forge=forge,
        )

        try:
            _apply_footprint_deviation_outcome(
                active, ["src/bar.py"], decision, {"task-a": 1}, config
            )
        except RuntimeError:
            pass

        forge.update_issue_body.assert_called_once()
        written_body = forge.update_issue_body.call_args.args[1]
        assert "forced_serial: true" in written_body

    def test_does_not_write_when_get_issue_returns_none(self, tmp_path):
        """#513: Issue取得時点で既に見つからない（削除・番号相違等の異常系）
        場合はスキップする。次回の逸脱イベントで再試行される。"""
        active = _active(recompute_count=1)
        decision = FootprintDeviationDecision(
            action="recomputed", subtask_id="task-a", conflicts=[]
        )
        forge = MagicMock()
        forge.get_issue.return_value = None
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            apply=True,
            forge=forge,
        )

        _apply_footprint_deviation_outcome(
            active, ["src/bar.py"], decision, {"task-a": 1}, config
        )

        forge.update_issue_body.assert_not_called()
