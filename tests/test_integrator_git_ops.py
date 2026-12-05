"""integrator_git_ops.py のGit操作例外・コンフリクト境界値テスト (#339)。

`IntegrationMerger`は既存の`tests/test_integrator_step_merge.py`で正常系・
主要な失敗系（マージコンフリクト・CI失敗・fetch失敗）は検証済みだが、
以下は未検証だったため本ファイルで単体テストとして完結させる。

- dry-run（`apply=False`）時に一切のgit操作を行わずタスクをmerged扱いすること
- `create_temp_branch`のcheckout失敗時のfail-closed
- `ensure_full_history`のrev-parse/fetch失敗時のfail-open（無視して継続）
- merge試行前のHEAD SHA取得（`current_head_sha`）失敗時のタスク失敗扱い
- `run_ci_in_worktree`のvirtualenv自動検出における各フォールバック分岐
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from orchestune.infra.managed_process import ManagedProcessRunner
from orchestune.integrator import Integrator, IntegratorConfig, task_branch_source
from orchestune.integrator.ci_execution import CiStageResult
from orchestune.integrator.git_ops import IntegrationMerger
from orchestune.integrator.merge_workspace import MergeWorkspace
from orchestune.integrator.task_branch_source import TaskBranchSource
from orchestune.integrator.tasks import DependencyIntegrationStates
from orchestune.models import PrRecord, Task
from orchestune.task_branch_resolution import (
    BranchCapability,
    CanonicalBranchState,
    ResolutionSource,
    TaskBranchResolver,
)
from tests.conftest import IntegratorEnv, make_done_issue

pytestmark = pytest.mark.integration

_TASK_1_BRANCH = "task/issue-1-task-1"


def _ok(args: list[str], stdout: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=args, returncode=0, stdout=stdout)


class TestDryRun:
    def test_apply_false_skips_all_git_operations_and_counts_as_merged(
        self, integrator_env: IntegratorEnv
    ):
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))

        res = Integrator(IntegratorConfig(parent_issue_number=100, apply=False)).run()

        assert res["status"] == "success"
        assert res["merged"] == ["task-1"]
        assert integrator_env.run.call_count == 0
        integrator_env.list_open_prs.assert_not_called()


class TestCreateTempBranchFailure:
    def test_checkout_failure_reports_failed_to_create_temp_branch(
        self, integrator_env: IntegratorEnv
    ):
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        integrator_env.fail_git(
            lambda args: "checkout" in args and "-B" in args,
            stderr=b"fatal: unable to create temp branch",
        )

        res = Integrator(IntegratorConfig(parent_issue_number=100, apply=True)).run()

        assert res["status"] == "failed_to_create_temp_branch"
        # マージ・CI検証には一切進んでいないことを確認する
        assert integrator_env.calls_with("merge", "--no-ff") == []


class TestEnsureFullHistoryFailure:
    def test_continues_when_shallow_check_fails(self, integrator_env: IntegratorEnv):
        # rev-parse --is-shallow-repository自体が失敗しても、
        # 浅いリポジトリでないものとして扱い、統合処理は継続する。
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        integrator_env.fail_git(
            lambda args: "rev-parse" in args and "--is-shallow-repository" in args,
            stderr=b"fatal: not a git repository",
        )

        res = Integrator(IntegratorConfig(parent_issue_number=100, apply=True)).run()

        assert res["status"] == "success"
        assert res["merged"] == ["task-1"]
        assert integrator_env.calls_with("--unshallow") == []

    def test_continues_when_unshallow_fetch_fails(self, integrator_env: IntegratorEnv):
        # 浅いリポジトリと判定された後、履歴を深くするfetch自体が失敗しても、
        # 例外を無視して後続のタスクブランチfetch・マージへ進む。
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))

        def handler(args):
            if args[:3] == ["git", "rev-parse", "--is-shallow-repository"]:
                return _ok(args, "true\n")
            if args[:3] == ["git", "rev-parse", "--verify"]:
                return _ok(args, "a" * 40 + "\n")
            if "--unshallow" in args:
                raise subprocess.CalledProcessError(
                    returncode=1, cmd=args, stderr=b"fatal: unshallow failed"
                )
            return None

        integrator_env.stub_git(handler)

        res = Integrator(IntegratorConfig(parent_issue_number=100, apply=True)).run()

        assert res["status"] == "success"
        assert res["merged"] == ["task-1"]
        unshallow_calls = integrator_env.calls_with("--unshallow")
        assert len(unshallow_calls) == 1


class TestPreMergeShaCaptureFailure:
    def test_fails_task_when_head_capture_fails_after_successful_fetch(
        self, integrator_env: IntegratorEnv
    ):
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        integrator_env.fail_git(
            lambda args: args[-2:] == ["rev-parse", "HEAD"],
            stderr=b"fatal: ambiguous argument 'HEAD'",
        )

        res = Integrator(IntegratorConfig(parent_issue_number=100, apply=True)).run()

        assert res["status"] == "failure"
        assert res["failed"] == ["task-1"]
        integrator_env.remove_label.assert_any_call(1, "status:done")
        integrator_env.add_label.assert_called_with(1, "status:queued")
        comment_body = integrator_env.add_comment.call_args[0][1]
        assert "Failed to capture pre-merge HEAD" in comment_body
        # HEAD SHA取得失敗のため、マージ自体は試行されていない
        assert integrator_env.calls_with("merge", "--no-ff") == []


class TestRunCiVenvDetection:
    """`run_ci_in_worktree`のvirtualenv自動検出フォールバック分岐。"""

    def _merger(self, repo_root: Path, orig_root: Path) -> IntegrationMerger:
        return IntegrationMerger(
            repository_root=repo_root,
            original_root=orig_root,
            ci_command=["./scripts/local-ci.sh"],
        )

    def test_delegates_environment_setup_to_l1_python_env(self, tmp_path: Path):
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        original_root = tmp_path / "original"
        original_root.mkdir()
        venv_path = tmp_path / "venv"
        (venv_path / "bin").mkdir(parents=True)
        merger = self._merger(repo_root, original_root)

        with (
            patch(
                "orchestune.integrator.ci_execution.sync_dependencies",
                return_value=None,
            ) as install,
            patch(
                "orchestune.integrator.ci_execution.resolve_virtualenv_path",
                return_value=venv_path,
            ) as resolve,
        ):
            env, error = merger._prepare_ci_environment()

        assert error is None
        install.assert_called_once()
        assert install.call_args.args == (repo_root, env)
        assert install.call_args.kwargs["timeout_seconds"] == 600
        resolve.assert_called_once_with(repo_root, original_root, env)
        assert env["VIRTUAL_ENV"] == str(venv_path.resolve())

    def test_prefers_repository_root_venv_when_present(self, tmp_path):
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        orig_root = tmp_path / "orig"
        orig_root.mkdir()
        (repo_root / ".venv" / "bin").mkdir(parents=True)

        merger = self._merger(repo_root, orig_root)

        with patch("subprocess.run", side_effect=lambda args, **kw: _ok(args)) as run:
            passed, _ = merger.run_ci_in_worktree()

        assert passed
        ci_calls = [
            c for c in run.call_args_list if "./scripts/local-ci.sh" in c.args[0]
        ]
        assert len(ci_calls) == 1
        env = ci_calls[0].kwargs["env"]
        assert env["VIRTUAL_ENV"] == str((repo_root / ".venv").resolve())
        assert str((repo_root / ".venv" / "bin").resolve()) in env["PATH"]

    def test_climbs_to_workspace_venv_in_monorepo_layout(self, tmp_path):
        # original_rootが`tools/orchestune`のようにネストして配置されて
        # おり、リポジトリ直下にvenvが見つからない場合、`.venv`を持つ最初の
        # 祖先ディレクトリ（ここではワークスペースルート）へフォールバックする。
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        orig_root = tmp_path / "workspace" / "tools" / "orchestune"
        orig_root.mkdir(parents=True)
        workspace_venv = tmp_path / "workspace" / ".venv"
        (workspace_venv / "bin").mkdir(parents=True)

        merger = self._merger(repo_root, orig_root)

        with patch("subprocess.run", side_effect=lambda args, **kw: _ok(args)) as run:
            passed, _ = merger.run_ci_in_worktree()

        assert passed
        ci_calls = [
            c for c in run.call_args_list if "./scripts/local-ci.sh" in c.args[0]
        ]
        env = ci_calls[0].kwargs["env"]
        assert env["VIRTUAL_ENV"] == str(workspace_venv.resolve())

    def test_finds_ancestor_venv_regardless_of_path_name_or_depth(self, tmp_path):
        # #376 Reproducer: 旧実装は"tools/orchestune"という固定文字列一致と
        # ちょうど3階層上という決め打ちの深さに依存しており、それ以外の
        # パス名・ネスト深さのmonorepo配置ではvenvを発見できなかった。
        # 一般化された祖先探索は、パス名やネストの深さに関わらず`.venv`を
        # 持つ最も近い祖先を見つけられなければならない。
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        monorepo_root = tmp_path / "my-monorepo"
        monorepo_venv = monorepo_root / ".venv"
        (monorepo_venv / "bin").mkdir(parents=True)
        orig_root = monorepo_root / "packages" / "sub" / "deeply" / "nested"
        orig_root.mkdir(parents=True)

        merger = self._merger(repo_root, orig_root)

        with patch("subprocess.run", side_effect=lambda args, **kw: _ok(args)) as run:
            passed, _ = merger.run_ci_in_worktree()

        assert passed
        ci_calls = [
            c for c in run.call_args_list if "./scripts/local-ci.sh" in c.args[0]
        ]
        env = ci_calls[0].kwargs["env"]
        assert env["VIRTUAL_ENV"] == str(monorepo_venv.resolve())

    def test_prefers_nearest_ancestor_venv_over_a_farther_one(self, tmp_path):
        # 複数の祖先にvenvが存在する場合、最も近いものを優先する。
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        far_venv = tmp_path / ".venv"
        (far_venv / "bin").mkdir(parents=True)
        near_venv = tmp_path / "workspace" / ".venv"
        (near_venv / "bin").mkdir(parents=True)
        orig_root = tmp_path / "workspace" / "nested"
        orig_root.mkdir(parents=True)

        merger = self._merger(repo_root, orig_root)

        with patch("subprocess.run", side_effect=lambda args, **kw: _ok(args)) as run:
            passed, _ = merger.run_ci_in_worktree()

        assert passed
        ci_calls = [
            c for c in run.call_args_list if "./scripts/local-ci.sh" in c.args[0]
        ]
        env = ci_calls[0].kwargs["env"]
        assert env["VIRTUAL_ENV"] == str(near_venv.resolve())

    def test_sets_virtual_env_without_extending_path_when_bin_missing(self, tmp_path):
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        orig_root = tmp_path / "orig"
        # original_root/.venv は存在するが bin/ サブディレクトリは無い
        (orig_root / ".venv").mkdir(parents=True)

        merger = self._merger(repo_root, orig_root)

        with patch("subprocess.run", side_effect=lambda args, **kw: _ok(args)) as run:
            passed, _ = merger.run_ci_in_worktree()

        assert passed
        ci_calls = [
            c for c in run.call_args_list if "./scripts/local-ci.sh" in c.args[0]
        ]
        env = ci_calls[0].kwargs["env"]
        assert env["VIRTUAL_ENV"] == str((orig_root / ".venv").resolve())
        assert str(orig_root / ".venv" / "bin") not in env["PATH"]

    def test_monorepo_layout_without_any_existing_venv_leaves_virtual_env_untouched(
        self, tmp_path
    ):
        # ネストして配置されているが、祖先のどこにもvenvが存在しない場合は
        # どのvenvも見つからずVIRTUAL_ENVは（呼び出し元の環境から引き継いだ
        # 値のまま）変更されない。
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        orig_root = tmp_path / "workspace" / "tools" / "orchestune"
        orig_root.mkdir(parents=True)
        original_virtual_env = os.environ.get("VIRTUAL_ENV")

        merger = self._merger(repo_root, orig_root)

        with patch("subprocess.run", side_effect=lambda args, **kw: _ok(args)) as run:
            passed, _ = merger.run_ci_in_worktree()

        assert passed
        ci_calls = [
            c for c in run.call_args_list if "./scripts/local-ci.sh" in c.args[0]
        ]
        env = ci_calls[0].kwargs["env"]
        assert env.get("VIRTUAL_ENV") == original_virtual_env


def _task(
    issue_number: int = 1,
    subtask_id: str = "t1",
    depends_on: tuple[str, ...] = (),
    status_labels: tuple[str, ...] = (),
) -> Task:
    return Task(
        issue_number=issue_number,
        subtask_id=subtask_id,
        footprint=(),
        symbols=(),
        risk=False,
        priority="medium",
        progress_partial=False,
        status_labels=status_labels,
        created_at="2026-01-01T00:00:00Z",
        depends_on=depends_on,
    )


class TestCheckTaskBlocking:
    def _merger(self, tmp_path: Path) -> IntegrationMerger:
        return IntegrationMerger(
            repository_root=tmp_path,
            original_root=tmp_path,
            ci_command=["echo", "1"],
        )

    def test_blocks_on_escalation_label(self, tmp_path: Path):
        merger = self._merger(tmp_path)
        task = _task(
            issue_number=1,
            subtask_id="t1",
            status_labels=("status:blocked-human-review",),
        )
        reason = merger._check_task_blocking(task, unavailable_ids=set())
        assert reason is not None
        assert "status:blocked-human-reviewへエスカレーション済み" in reason

    def test_blocks_on_unavailable_dependency(self, tmp_path: Path):
        merger = self._merger(tmp_path)
        task = _task(
            issue_number=2,
            subtask_id="t2",
            depends_on=("t1",),
        )
        reason = merger._check_task_blocking(task, unavailable_ids={"t1"})
        assert reason is not None
        assert "依存タスク t1 が失敗または依存失敗のため" in reason

    def test_allows_non_blocked_task(self, tmp_path: Path):
        merger = self._merger(tmp_path)
        task = _task(
            issue_number=3,
            subtask_id="t3",
            depends_on=("t0",),
            status_labels=("status:done",),
        )
        reason = merger._check_task_blocking(task, unavailable_ids={"other"})
        assert reason is None

    @pytest.mark.parametrize("label", ["status:queued", "status:blocked-human-review"])
    def test_blocks_dependency_known_not_integrated(self, tmp_path: Path, label: str):
        merger = self._merger(tmp_path)
        task = _task(issue_number=2, subtask_id="t2", depends_on=("t1",))
        states = DependencyIntegrationStates(
            integrated=frozenset(), not_integrated={"t1": label}
        )

        reason = merger._check_task_blocking(
            task, unavailable_ids=set(), dependency_states=states
        )

        assert reason is not None
        assert "t1" in reason
        assert label in reason

    def test_allows_already_integrated_dependency(self, tmp_path: Path):
        merger = self._merger(tmp_path)
        task = _task(issue_number=2, subtask_id="t2", depends_on=("t1",))
        states = DependencyIntegrationStates(
            integrated=frozenset({"t1"}), not_integrated={}
        )

        reason = merger._check_task_blocking(
            task, unavailable_ids=set(), dependency_states=states
        )

        assert reason is None

    def test_fails_closed_for_unknown_dependency(self, tmp_path: Path):
        merger = self._merger(tmp_path)
        task = _task(issue_number=2, subtask_id="t2", depends_on=("missing",))
        states = DependencyIntegrationStates(integrated=frozenset(), not_integrated={})

        reason = merger._check_task_blocking(
            task, unavailable_ids=set(), dependency_states=states
        )

        assert reason is not None
        assert "missing" in reason
        assert "状態を確認できない" in reason

    def test_allows_dependency_merged_earlier_in_same_run(self, tmp_path: Path):
        merger = self._merger(tmp_path)
        task = _task(issue_number=2, subtask_id="t2", depends_on=("t1",))
        states = DependencyIntegrationStates(integrated=frozenset(), not_integrated={})

        reason = merger._check_task_blocking(
            task,
            unavailable_ids=set(),
            dependency_states=states,
            merged_ids={"t1"},
        )

        assert reason is None

    def test_merge_loop_allows_dependent_after_successful_dependency(
        self, tmp_path: Path
    ):
        merger = self._merger(tmp_path)
        upstream = _task(issue_number=1, subtask_id="t1")
        downstream = _task(issue_number=2, subtask_id="t2", depends_on=("t1",))
        states = DependencyIntegrationStates(
            integrated=frozenset(), not_integrated={"t1": "status:queued"}
        )

        def merge_task(task, _base, _apply, merged, _failed, _reasons, _unavailable):
            merged.append(task.subtask_id)

        with patch.object(merger, "_merge_task_if_needed", side_effect=merge_task):
            merged, failed, blocked, _, _ = merger.merge_and_test_tasks(
                [upstream, downstream],
                "main",
                apply=False,
                dependency_states=states,
            )

        assert merged == ["t1", "t2"]
        assert failed == []
        assert blocked == []


class TestFetchTaskBranch:
    def test_fetch_success(self, tmp_path: Path):
        merger = IntegrationMerger(tmp_path, tmp_path, ["echo", "1"])
        with (
            patch(
                "orchestune.integrator.task_branch_source.fetch_remote_branch",
                autospec=True,
                return_value="origin/feature",
            ),
            patch(
                "orchestune.integrator.task_branch_source.resolve_commit_sha",
                autospec=True,
                return_value="a" * 40,
            ),
        ):
            success, already_merged, source_sha, err = merger._fetch_task_branch(
                "feature", "main"
            )
        assert success is True
        assert already_merged is False
        assert source_sha == "a" * 40
        assert err == ""

    def test_fetch_failure_already_merged(self, tmp_path: Path):
        merger = IntegrationMerger(tmp_path, tmp_path, ["echo", "1"])
        with (
            patch.object(
                merger.forge,
                "get_current_branch_tip_sha_if_merged_into",
                return_value="a" * 40,
            ),
            patch(
                "orchestune.integrator.task_branch_source.fetch_remote_branch",
                autospec=True,
                side_effect=subprocess.CalledProcessError(
                    1, ["fetch"], stderr=b"fetch error"
                ),
            ),
        ):
            success, already_merged, source_sha, err = merger._fetch_task_branch(
                "feature", "main"
            )
        assert success is True
        assert already_merged is True
        assert source_sha == "a" * 40
        assert err == ""

    def test_already_merged_fallback_records_proof_for_finalization(
        self, tmp_path: Path
    ):
        fallback = PrRecord(
            number=10,
            head_ref="feat/issue-42-task-42",
            changed_files=(),
            closes_issue_numbers=(42,),
            is_cross_repository=False,
        )
        resolver = TaskBranchResolver((fallback,))
        merger = IntegrationMerger(
            tmp_path,
            tmp_path,
            ["echo", "1"],
            branch_resolver=resolver,
        )
        task = _task(issue_number=42, subtask_id="task-42")
        resolution = resolver.resolve(42, "task-42", CanonicalBranchState.ABSENT)
        with (
            patch.object(merger, "ensure_git_identity", autospec=True),
            patch.object(merger, "ensure_full_history", autospec=True),
            patch.object(
                merger,
                "_resolve_and_fetch_task_branch",
                autospec=True,
                return_value=(resolution, True, "a" * 40, ""),
            ),
        ):
            merged, failed, *_ = merger.merge_and_test_tasks([task], "main", apply=True)

        assert merged == ["task-42"]
        assert failed == []
        assert merger.merged_task_proofs[42].source_sha == "a" * 40
        assert merger.merged_task_proofs[42].source is ResolutionSource.PR_FALLBACK
        assert merger.merged_task_proofs[42].resolution is resolution

    def test_fetch_failure_not_merged(self, tmp_path: Path):
        merger = IntegrationMerger(tmp_path, tmp_path, ["echo", "1"])
        with (
            patch.object(
                merger.forge,
                "get_current_branch_tip_sha_if_merged_into",
                return_value=None,
            ),
            patch(
                "orchestune.integrator.task_branch_source.fetch_remote_branch",
                autospec=True,
                side_effect=subprocess.CalledProcessError(
                    1, ["fetch"], stderr=b"fetch error"
                ),
            ),
        ):
            success, already_merged, source_sha, err = merger._fetch_task_branch(
                "feature", "main"
            )
        assert success is False
        assert already_merged is False
        assert source_sha is None
        assert "fetch error" in err


class TestResolveAndFetchTaskBranch:
    def _merger(self, tmp_path: Path, forge, prs: tuple[PrRecord, ...]):
        return IntegrationMerger(
            tmp_path,
            tmp_path,
            ["echo", "1"],
            forge,
            branch_resolver=TaskBranchResolver(prs),
        )

    def test_falls_back_only_after_two_confirmed_canonical_absence_checks(
        self, tmp_path: Path, fake_forge
    ):
        fallback = PrRecord(
            number=10,
            head_ref="feat/issue-42-task-42",
            changed_files=(),
            closes_issue_numbers=(42,),
            is_cross_repository=False,
        )
        merger = self._merger(tmp_path, fake_forge, (fallback,))
        fake_forge.branch_exists.side_effect = [False, False]

        def fetch(_root: Path, branch: str) -> str:
            if branch.startswith("task/"):
                raise subprocess.CalledProcessError(1, ["fetch"], stderr=b"missing")
            return f"origin/{branch}"

        with (
            patch(
                "orchestune.integrator.task_branch_source.fetch_remote_branch",
                autospec=True,
                side_effect=fetch,
            ) as fetch_branch,
            patch(
                "orchestune.integrator.task_branch_source.resolve_commit_sha",
                autospec=True,
                return_value="a" * 40,
            ),
        ):
            resolution, already_merged, source_sha, error = (
                merger._resolve_and_fetch_task_branch(
                    _task(issue_number=42, subtask_id="task-42"), "main"
                )
            )

        assert resolution is not None
        assert resolution.source is ResolutionSource.PR_FALLBACK
        assert resolution.branch_name == fallback.head_ref
        assert already_merged is False
        assert source_sha == "a" * 40
        assert error == ""
        assert fake_forge.branch_exists.call_count == 2
        assert [call.args[1] for call in fetch_branch.call_args_list] == [
            "task/issue-42-task-42",
            fallback.head_ref,
        ]

    def test_fetches_legacy_branch_when_no_open_pr(self, tmp_path: Path, fake_forge):
        """#2065レビュー対応(Codex P2): PRが閉じている/無い done タスクでも、
        originに残る旧prefixブランチを直接fetchして統合を継続する。"""
        merger = self._merger(tmp_path, fake_forge, ())
        fake_forge.branch_exists.return_value = False

        def fetch(_root: Path, branch: str) -> str:
            if branch == "claude/issue-42-task-42":
                return f"origin/{branch}"
            raise subprocess.CalledProcessError(1, ["fetch"], stderr=b"missing")

        with (
            patch.object(
                task_branch_source,
                "fetch_remote_branch",
                autospec=True,
                side_effect=fetch,
            ),
            patch.object(
                task_branch_source,
                "resolve_commit_sha",
                autospec=True,
                return_value="a" * 40,
            ),
        ):
            resolution, already_merged, source_sha, error = (
                merger._resolve_and_fetch_task_branch(
                    _task(issue_number=42, subtask_id="task-42"), "main"
                )
            )

        assert resolution is not None
        assert resolution.source is ResolutionSource.LEGACY_FALLBACK
        assert resolution.branch_name == "claude/issue-42-task-42"
        assert resolution.allows(BranchCapability.FETCH_MERGE)
        assert not resolution.allows(BranchCapability.DELETE)
        assert already_merged is False
        assert source_sha == "a" * 40
        assert error == ""

    def test_auth_or_network_error_is_indeterminate_and_never_fetches_fallback(
        self, tmp_path: Path, fake_forge
    ):
        fallback = PrRecord(
            number=10,
            head_ref="feat/issue-42-task-42",
            changed_files=(),
            closes_issue_numbers=(42,),
            is_cross_repository=False,
        )
        merger = self._merger(tmp_path, fake_forge, (fallback,))
        fake_forge.branch_exists.side_effect = RuntimeError("rate limited")

        with patch(
            "orchestune.integrator.task_branch_source.fetch_remote_branch",
            autospec=True,
            side_effect=subprocess.CalledProcessError(
                1, ["fetch"], stderr=b"authentication failed"
            ),
        ) as fetch_branch:
            resolution, already_merged, source_sha, error = (
                merger._resolve_and_fetch_task_branch(
                    _task(issue_number=42, subtask_id="task-42"), "main"
                )
            )

        assert resolution is None
        assert already_merged is False
        assert source_sha is None
        assert "indeterminate" in error.lower()
        assert fetch_branch.call_count == 1

    def test_canonical_appearing_before_fallback_fetch_fails_closed(
        self, tmp_path: Path, fake_forge
    ):
        fallback = PrRecord(
            number=10,
            head_ref="feat/issue-42-task-42",
            changed_files=(),
            closes_issue_numbers=(42,),
            is_cross_repository=False,
        )
        merger = self._merger(tmp_path, fake_forge, (fallback,))
        fake_forge.branch_exists.side_effect = [False, True]

        with patch(
            "orchestune.integrator.task_branch_source.fetch_remote_branch",
            autospec=True,
            side_effect=subprocess.CalledProcessError(1, ["fetch"], stderr=b"missing"),
        ) as fetch_branch:
            resolution, already_merged, source_sha, error = (
                merger._resolve_and_fetch_task_branch(
                    _task(issue_number=42, subtask_id="task-42"), "main"
                )
            )

        assert resolution is None
        assert already_merged is False
        assert source_sha is None
        assert "appeared" in error.lower()
        assert fetch_branch.call_count == 1


class TestMergeTaskBranch:
    def test_merge_success(self, tmp_path: Path):
        merger = IntegrationMerger(tmp_path, tmp_path, ["echo", "1"])
        with (
            patch("orchestune.integrator.git_ops.run_git", autospec=True) as mock_git,
            patch("orchestune.integrator.merge_workspace.run_git", new=mock_git),
        ):
            mock_git.side_effect = [
                _ok(["rev-parse", "HEAD"], stdout="sha123\n"),
                _ok(["merge"]),
            ]
            success, pre_merge_sha, err = merger._merge_task_branch("feature", "a" * 40)
        assert success is True
        assert pre_merge_sha == "sha123"
        assert err == ""
        assert mock_git.call_args.args[0][-1] == "a" * 40

    def test_merge_conflict_aborts(self, tmp_path: Path):
        merger = IntegrationMerger(tmp_path, tmp_path, ["echo", "1"])
        with (
            patch("orchestune.integrator.git_ops.run_git", autospec=True) as mock_git,
            patch("orchestune.integrator.merge_workspace.run_git", new=mock_git),
        ):
            mock_git.side_effect = [
                _ok(["rev-parse", "HEAD"], stdout="sha123\n"),
                subprocess.CalledProcessError(1, ["merge"], stderr=b"CONFLICT"),
                _ok(["merge", "--abort"]),
            ]
            success, pre_merge_sha, err = merger._merge_task_branch("feature", "a" * 40)
        assert success is False
        assert pre_merge_sha == "sha123"
        assert "Merge conflict" in err

    def test_head_capture_failure_returns_none_sha(self, tmp_path: Path):
        merger = IntegrationMerger(tmp_path, tmp_path, ["echo", "1"])
        with (
            patch(
                "orchestune.integrator.git_ops.run_git",
                autospec=True,
                side_effect=subprocess.CalledProcessError(
                    1, ["rev-parse", "HEAD"], stderr=b"HEAD error"
                ),
            ) as mock_git,
            patch("orchestune.integrator.merge_workspace.run_git", new=mock_git),
        ):
            success, pre_merge_sha, err = merger._merge_task_branch("feature", "a" * 40)
        assert success is False
        assert pre_merge_sha is None
        assert "Failed to capture pre-merge HEAD" in err

    def test_merge_oserror_aborts_and_fails(self, tmp_path: Path):
        merger = IntegrationMerger(tmp_path, tmp_path, ["echo", "1"])
        with (
            patch("orchestune.integrator.git_ops.run_git", autospec=True) as mock_git,
            patch("orchestune.integrator.merge_workspace.run_git", new=mock_git),
        ):
            mock_git.side_effect = [
                _ok(["rev-parse", "HEAD"], stdout="sha123\n"),
                OSError("git process failed to start"),
                _ok(["merge", "--abort"]),
            ]
            success, pre_merge_sha, err = merger._merge_task_branch("feature", "a" * 40)
        assert success is False
        assert pre_merge_sha == "sha123"
        assert "Merge conflict" in err


class TestVerifyCiAndRollback:
    def test_ci_success(self, tmp_path: Path):
        merger = IntegrationMerger(tmp_path, tmp_path, ["echo", "1"])
        with patch.object(
            merger,
            "run_ci_stages",
            autospec=True,
            return_value=CiStageResult(ok=True, stage="ci"),
        ):
            success, reason, out = merger._verify_ci_and_rollback("sha123")
        assert success is True
        assert reason == ""
        assert out is None

    def test_ci_failure_triggers_rollback(self, tmp_path: Path):
        merger = IntegrationMerger(tmp_path, tmp_path, ["echo", "1"])
        with (
            patch.object(
                merger,
                "run_ci_stages",
                autospec=True,
                return_value=CiStageResult(ok=False, stage="ci", message="ci failed"),
            ),
            patch.object(
                merger, "rollback_to", autospec=True, return_value=True
            ) as mock_rollback,
        ):
            success, reason, out = merger._verify_ci_and_rollback("sha123")
        assert success is False
        assert "CI verification failed" in reason
        assert out == "ci failed"
        mock_rollback.assert_called_once_with("sha123")


class TestExecuteCiCommand:
    def test_success(self, tmp_path: Path):
        merger = IntegrationMerger(tmp_path, tmp_path, ["echo", "1"])
        with patch("subprocess.run", return_value=_ok([])):
            passed, out = merger._execute_ci_command({})
        assert passed is True
        assert out == ""

    def test_failure_formats_output(self, tmp_path: Path):
        merger = IntegrationMerger(tmp_path, tmp_path, ["echo", "1"])
        with patch(
            "subprocess.run",
            side_effect=subprocess.CalledProcessError(
                1, ["echo"], output=b"out-text", stderr=b"err-text"
            ),
        ):
            passed, out = merger._execute_ci_command({})
        assert passed is False
        assert "--- stdout ---\nout-text" in out
        assert "--- stderr ---\nerr-text" in out


def _event_log(forge: MagicMock) -> list:
    from orchestune.integrator.timeout_retry import parse_event

    return [
        parse_event(comment["body"])
        for comment in forge.event_comments
        if comment["issue_number"] == 100
    ]


def _git_cmd(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(repo), check=True, capture_output=True, text=True
    ).stdout


def _build_real_repo(workspace: Path) -> Path:
    """A clone with ``main``, ``parent/issue-100`` and one done child branch."""
    origin = workspace / "origin.git"
    origin.mkdir()
    subprocess.run(
        ["git", "init", "--bare"], cwd=str(origin), check=True, capture_output=True
    )
    repo = workspace / "repo"
    subprocess.run(
        ["git", "clone", str(origin), str(repo)], check=True, capture_output=True
    )
    _git_cmd(repo, "config", "user.name", "test-bot")
    _git_cmd(repo, "config", "user.email", "test-bot@example.com")
    subprocess.run(
        ["git", "checkout", "-b", "main"], cwd=str(repo), capture_output=True
    )
    (repo / "README.md").write_text("dummy\n", encoding="utf-8")
    _git_cmd(repo, "add", "README.md")
    _git_cmd(repo, "commit", "-m", "Initial commit")
    _git_cmd(repo, "push", "-u", "origin", "main")
    _git_cmd(repo, "checkout", "-b", "parent/issue-100")
    _git_cmd(repo, "push", "-u", "origin", "parent/issue-100")
    _git_cmd(repo, "checkout", "-b", "task/issue-1-task-1")
    (repo / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git_cmd(repo, "add", "feature.txt")
    _git_cmd(repo, "commit", "-m", "Add feature")
    _git_cmd(repo, "push", "-u", "origin", "task/issue-1-task-1")
    _git_cmd(repo, "checkout", "parent/issue-100")
    return repo


def _alive(pid: int) -> bool:
    if sys.platform == "win32":  # pragma: no cover - verified in managed_process tests
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return True
    return stat.rpartition(")")[2].split()[0] not in ("Z", "X")


@pytest.mark.integration
class TestRealGitAndRealProcess:
    """No git or process doubles: a hanging CI command in a real worktree."""

    def _config(
        self, repo: Path, forge: MagicMock, ci: list[str], **overrides: Any
    ) -> IntegratorConfig:
        return IntegratorConfig(
            parent_issue_number=100,
            repository_root=repo,
            apply=True,
            forge=forge,
            child_review_gate="off",
            semantic_review_mode="off",
            ci_command=ci,
            process_runner=ManagedProcessRunner(),
            integration_cleanup_timeout_seconds=10,
            **overrides,
        )

    def _forge(self, fake_forge: MagicMock) -> MagicMock:
        issue = make_done_issue(1, subtask_id="task-1")
        fake_forge.list_issues_by_label.side_effect = lambda label, *a, **k: [issue]
        fake_forge.list_open_prs.return_value = []
        fake_forge.create_pull_request.return_value = 999
        return fake_forge

    def test_a_hanging_ci_command_and_its_child_are_stopped_and_nothing_is_pushed(
        self, fake_forge: MagicMock, tmp_path: Path
    ) -> None:
        repo = _build_real_repo(tmp_path)
        pids = tmp_path / "pids"
        child = tmp_path / "child.py"
        child.write_text(
            "import os, time\n"
            f"open({str(pids)!r}, 'a').write(str(os.getpid()) + ' ')\n"
            "time.sleep(120)\n",
            encoding="utf-8",
        )
        hang = tmp_path / "hang.py"
        hang.write_text(
            "import os, subprocess, sys, time\n"
            f"subprocess.Popen([sys.executable, {str(child)!r}])\n"
            f"open({str(pids)!r}, 'a').write(str(os.getpid()) + ' ')\n"
            "time.sleep(120)\n",
            encoding="utf-8",
        )
        parent_before = _git_cmd(repo, "rev-parse", "origin/parent/issue-100").strip()
        forge = self._forge(fake_forge)

        res = Integrator(
            self._config(
                repo,
                forge,
                [sys.executable, str(hang)],
                integration_ci_timeout_seconds=2,
            )
        ).run()

        assert res["status"] == "execution_timed_out"
        failure = res["execution_failures"][0]
        assert failure["cause"] == "ci_timeout"
        assert failure["stop_confirmed"] is True
        assert failure["rollback_confirmed"] is True
        recorded = [int(p) for p in pids.read_text().split()]
        assert len(recorded) == 2
        for pid in recorded:
            deadline = time.monotonic() + 5
            while _alive(pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            assert not _alive(pid), f"pid {pid} survived the timeout"
        # Nothing reached the remote and the worker was not requeued.
        remote = _git_cmd(repo, "ls-remote", "origin")
        assert "integration/temp" not in remote
        _git_cmd(repo, "fetch", "origin")
        assert _git_cmd(repo, "rev-parse", "origin/parent/issue-100").strip() == (
            parent_before
        )
        forge.add_label.assert_not_called()
        forge.close_issue.assert_not_called()
        forge.create_pull_request.assert_not_called()
        # The temporary worktree was removed after the confirmed stop.
        assert not list((repo / "worktrees").glob("integration-temp-*"))

    def test_a_passing_ci_command_still_integrates(
        self, fake_forge: MagicMock, tmp_path: Path
    ) -> None:
        repo = _build_real_repo(tmp_path)
        ok = tmp_path / "ok.py"
        ok.write_text("print('ci ok')\n", encoding="utf-8")
        forge = self._forge(fake_forge)

        res = Integrator(self._config(repo, forge, [sys.executable, str(ok)])).run()

        assert res["status"] == "success"
        assert res["merged"] == ["task-1"]
        assert res["integration_pr_number"] == 999
        outcomes = [
            e.outcome
            for e in _event_log(forge)
            if e is not None and e.event == "finished"
        ]
        assert outcomes == ["success"]


class TestMergeWorkspaceDirect:
    def test_create_temp_branch_dry_run_noop(self, tmp_path: Path):
        ws = MergeWorkspace(tmp_path)
        with patch("orchestune.integrator.merge_workspace.run_git") as mock_git:
            assert ws.create_temp_branch("temp", "main", apply=False) is True
            mock_git.assert_not_called()

    def test_create_temp_branch_success_and_failure(self, tmp_path: Path):
        ws = MergeWorkspace(tmp_path)
        with patch("orchestune.integrator.merge_workspace.run_git") as mock_git:
            mock_git.return_value = _ok(["checkout"])
            assert ws.create_temp_branch("temp", "main", apply=True) is True
            mock_git.side_effect = subprocess.CalledProcessError(1, ["checkout"])
            assert ws.create_temp_branch("temp", "main", apply=True) is False

    def test_rollback_to_success_and_failure(self, tmp_path: Path):
        ws = MergeWorkspace(tmp_path)
        with patch("orchestune.integrator.merge_workspace.run_git") as mock_git:
            mock_git.return_value = _ok(["reset"])
            assert ws.rollback_to("sha123") is True
            mock_git.side_effect = OSError("git missing")
            assert ws.rollback_to("sha123") is False


class TestTaskBranchSourceDirect:
    def test_canonical_state_indeterminate_warning(
        self, tmp_path: Path, fake_forge, capsys
    ):
        source = TaskBranchSource(tmp_path, fake_forge, TaskBranchResolver(()))
        fake_forge.branch_exists.side_effect = RuntimeError("network fail")
        state = source.canonical_state("claude/task-1")
        assert state is CanonicalBranchState.INDETERMINATE
        assert "indeterminate" in capsys.readouterr().err


def test_merge_progress_dataclass_fields_and_properties():
    from orchestune.integrator.git_ops import MergeProgress

    progress = MergeProgress()
    assert progress.merged == []
    assert progress.failed == []
    assert progress.blocked == []
    assert progress.failed_reasons == {}
    assert progress.blocked_reasons == {}
    assert progress.unavailable == set()
    assert progress.merged_tasks is progress.merged
    assert progress.failed_tasks is progress.failed
    assert progress.blocked_tasks is progress.blocked
    assert progress.unavailable_ids is progress.unavailable

    progress.merged.append("t1")
    progress.failed.append("t2")
    progress.blocked.append("t3")
    progress.failed_reasons["t2"] = "error"
    progress.blocked_reasons["t3"] = "blocked"
    progress.unavailable.add("t2")
    progress.unavailable.add("t3")

    assert progress.merged_tasks == ["t1"]
    assert progress.failed_tasks == ["t2"]
    assert progress.blocked_tasks == ["t3"]
    assert progress.failed_reasons == {"t2": "error"}
    assert progress.blocked_reasons == {"t3": "blocked"}
    assert progress.unavailable_ids == {"t2", "t3"}


def test_merge_task_list_accepts_merge_progress(tmp_path: Path):
    from orchestune.integrator.git_ops import IntegrationMerger, MergeProgress

    merger = IntegrationMerger(Path(tmp_path), Path(tmp_path), ["true"])
    progress = MergeProgress()
    task = _task(subtask_id="t1")
    # apply=False so it succeeds without real git operations
    merger._merge_task_list([task], "main", False, progress=progress)
    assert progress.merged == ["t1"]


def test_merge_task_list_backward_compatibility_kwargs(tmp_path: Path):
    from orchestune.integrator.git_ops import IntegrationMerger

    merger = IntegrationMerger(Path(tmp_path), Path(tmp_path), ["true"])
    merged: list[str] = []
    failed: list[str] = []
    blocked: list[str] = []
    failed_reasons: dict[str, str] = {}
    blocked_reasons: dict[str, str] = {}
    unavailable: set[str] = set()
    task = _task(subtask_id="t1")

    merger._merge_task_list(
        [task],
        "main",
        False,
        merged=merged,
        failed=failed,
        blocked=blocked,
        failed_reasons=failed_reasons,
        blocked_reasons=blocked_reasons,
        unavailable=unavailable,
    )
    assert merged == ["t1"]


def test_merge_task_list_rejects_unexpected_kwargs(tmp_path: Path):
    from orchestune.integrator.git_ops import IntegrationMerger

    merger = IntegrationMerger(Path(tmp_path), Path(tmp_path), ["true"])
    task = _task(subtask_id="t1")

    with pytest.raises(TypeError, match="unexpected keyword argument"):
        merger._merge_task_list([task], "main", False, invalid_arg=True)
