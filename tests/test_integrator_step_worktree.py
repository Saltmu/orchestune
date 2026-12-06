"""`SetupWorktreeStep`: 一時ワークツリーの作成・所有権確認・後始末。

並行実行が互いのワークツリーを破壊しないこと（#51）と、`repository_root`が
相対パスでもcwdとずれないこと（#48）を含む。
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest

from orchestune.integrator import Integrator, IntegratorConfig
from tests.conftest import IntegratorEnv, make_done_issue

pytestmark = pytest.mark.integration

_CUSTOM_ROOT = Path("/custom/repo/root")


def _worktree_remove_calls(env: IntegratorEnv) -> list:
    return env.calls_with("worktree", "remove")


class TestWorktreeIsolation:
    """#254: repository_rootの一時差し替え・ワークツリー分離・クリーンアップの検証。"""

    def test_cleanup_uses_original_root_not_cwd(self, integrator_env: IntegratorEnv):
        # repository_rootをカレントディレクトリ以外に明示指定した場合でも、
        # 一時ワークツリーの削除はoriginal_root（呼び出し時のrepository_root）
        # を基準に行われるべきで、決め打ちのPath(".")であってはならない。
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        integrator_env.create_pull_request.return_value = 1

        config = IntegratorConfig(
            parent_issue_number=100, apply=True, repository_root=_CUSTOM_ROOT
        )
        res = Integrator(config).run()

        assert res["status"] == "success"
        remove_calls = _worktree_remove_calls(integrator_env)
        assert len(remove_calls) == 1
        assert remove_calls[0].kwargs["cwd"] == _CUSTOM_ROOT.resolve()

    def test_cleanup_runs_even_when_merge_fails(self, integrator_env: IntegratorEnv):
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        integrator_env.fail_git(
            lambda args: "merge" in args and "--abort" not in args, stderr=b""
        )

        config = IntegratorConfig(
            parent_issue_number=100, apply=True, repository_root=_CUSTOM_ROOT
        )
        res = Integrator(config).run()

        assert res["status"] == "failure"
        remove_calls = _worktree_remove_calls(integrator_env)
        assert len(remove_calls) == 1
        assert remove_calls[0].kwargs["cwd"] == _CUSTOM_ROOT.resolve()

    def test_creation_failure_reports_status_and_skips_removal(
        self, integrator_env: IntegratorEnv
    ):
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        integrator_env.fail_git(
            lambda args: "worktree" in args and "add" in args, stderr=b""
        )

        res = Integrator(IntegratorConfig(parent_issue_number=100, apply=True)).run()

        assert res["status"] == "failed_to_create_temp_worktree"
        assert _worktree_remove_calls(integrator_env) == []


class TestWorktreeSafety:
    """#435: 統合ラン同士がworktreeを共有しないことの回帰テスト。"""

    def test_different_parent_issues_use_distinct_worktree_and_lock_paths(
        self, fake_forge
    ):
        # 親Issueごとに一意なworktree/lockパスが割り当てられ、異なる親Issueの
        # Integrator同士が互いのworktreeを踏みつけないことを確認する。
        integrator_a = Integrator(
            IntegratorConfig(apply=True, parent_issue_number=100, forge=fake_forge)
        )
        integrator_b = Integrator(
            IntegratorConfig(apply=True, parent_issue_number=200, forge=fake_forge)
        )

        assert integrator_a._temp_worktree_path() != integrator_b._temp_worktree_path()
        assert integrator_a._worktree_lock_path() != integrator_b._worktree_lock_path()

    def test_same_parent_runs_have_distinct_branch_worktree_and_lock_paths(
        self, fake_forge
    ):
        # 同じ親Issueに対する同時実行でも、run idが異なれば作業用リソースは
        # すべて別になる。CI中に全体ロックを保持する必要はない。
        integrator_a = Integrator(
            IntegratorConfig(
                apply=True,
                parent_issue_number=42,
                integration_run_id="run-a",
                forge=fake_forge,
            )
        )
        integrator_b = Integrator(
            IntegratorConfig(
                apply=True,
                parent_issue_number=42,
                integration_run_id="run-b",
                forge=fake_forge,
            )
        )

        assert integrator_a.config.temp_branch != integrator_b.config.temp_branch
        assert integrator_a._temp_worktree_path() != integrator_b._temp_worktree_path()
        assert integrator_a._worktree_lock_path() != integrator_b._worktree_lock_path()

    def test_flat_mode_runs_have_distinct_branch_worktree_and_lock_paths(
        self, fake_forge
    ):
        integrator_a = Integrator(
            IntegratorConfig(
                parent_issue_number=100,
                apply=True,
                integration_run_id="a",
                forge=fake_forge,
            )
        )
        integrator_b = Integrator(
            IntegratorConfig(
                parent_issue_number=100,
                apply=True,
                integration_run_id="b",
                forge=fake_forge,
            )
        )

        assert integrator_a.config.temp_branch != integrator_b.config.temp_branch
        assert integrator_a._temp_worktree_path() != integrator_b._temp_worktree_path()
        assert integrator_a._worktree_lock_path() != integrator_b._worktree_lock_path()

    def test_gc_contention_is_skipped_and_parent_ref_fetch_retries(
        self, integrator_env: IntegratorEnv
    ):
        """#435: 短時間ロックの競合は統合runを失敗させず、fetchは再試行する。"""
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        gc_conflict = MagicMock()
        gc_conflict.__enter__.side_effect = RuntimeError("GC lock is busy")
        fetch_conflict = MagicMock()
        fetch_conflict.__enter__.side_effect = RuntimeError("fetch lock is busy")
        acquired_lock = MagicMock()
        acquired_lock.__enter__.return_value = None

        def lock_for(path: Path) -> MagicMock:
            if path.name == "integration-gc.lock":
                return gc_conflict
            if path.name == "origin-parent-issue-100.lock":
                if not fetch_conflict.__enter__.called:
                    return fetch_conflict
            return acquired_lock

        with (
            patch(
                "orchestune.integrator.steps.file_lock",
                autospec=True,
                side_effect=lock_for,
            ),
            patch("orchestune.integrator.steps.time.sleep") as sleep,
        ):
            res = Integrator(
                IntegratorConfig(
                    apply=True, parent_issue_number=100, integration_run_id="lock-test"
                )
            ).run()

        assert res["status"] == "success"
        assert gc_conflict.__enter__.call_count == 3
        assert fetch_conflict.__enter__.call_count == 1
        assert sleep.call_args_list == [call(0.05), call(0.05), call(0.1)]
        fetch_calls = integrator_env.calls_with("fetch")
        assert any(
            "parent/issue-100" in arg
            for fetch_call in fetch_calls
            for arg in fetch_call.args[0]
        )

    def test_reclaim_refuses_to_delete_unrecognized_directory(self, fake_forge):
        # git worktreeとして認識できない（`.git`ポインタファイルを持たない）
        # 既存ディレクトリは、所有権を確認できないため削除してはならない。
        with tempfile.TemporaryDirectory() as tmp:
            integrator = Integrator(
                IntegratorConfig(
                    parent_issue_number=100,
                    apply=True,
                    repository_root=Path(tmp),
                    forge=fake_forge,
                )
            )
            foreign_dir = integrator._temp_worktree_path()
            foreign_dir.mkdir(parents=True)
            important_file = foreign_dir / "important_work.txt"
            important_file.write_text("do not delete")

            with pytest.raises(RuntimeError):
                integrator._reclaim_worktree_path(foreign_dir)

            assert important_file.exists()

    def test_reclaim_removes_recognized_leftover_worktree(self, fake_forge):
        # `.git`ポインタファイルを持つ、以前の実行が残した正規のリンクワークツリー
        # であれば`git worktree remove`経由で安全に除去できる。
        with tempfile.TemporaryDirectory() as tmp:
            integrator = Integrator(
                IntegratorConfig(
                    parent_issue_number=100,
                    apply=True,
                    repository_root=Path(tmp),
                    forge=fake_forge,
                )
            )
            leftover = integrator._temp_worktree_path()
            leftover.mkdir(parents=True)
            (leftover / ".git").write_text(
                "gitdir: /somewhere/.git/worktrees/integration-temp\n"
            )

            with patch("orchestune.integrator.subprocess.run") as mock_run:
                mock_run.return_value = subprocess.CompletedProcess(
                    args=[], returncode=0
                )
                integrator._reclaim_worktree_path(leftover)
                assert mock_run.call_count == 1
                assert "remove" in mock_run.call_args.args[0]

            assert not leftover.exists()


@pytest.mark.integration
class TestRelativeRepositoryRoot:
    """#48: repository_rootが`Path(".")`以外の相対パスの場合、worktreeの作成先と
    その後のcheckout/merge/CIが参照するcwdがずれて処理全体が失敗する不具合の回帰テスト。

    subprocessをモックせず、実際の一時Gitリポジトリに対してIntegratorを走らせる。
    """

    @staticmethod
    def _git(repo: Path, *args: str) -> None:
        subprocess.run(["git", *args], cwd=str(repo), check=True, capture_output=True)

    @classmethod
    def _commit_file(
        cls, repo: Path, rel_path: str, content: str, msg: str, executable: bool = False
    ) -> None:
        path = repo / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        if executable:
            path.chmod(0o755)
            cls._git(repo, "add", "--chmod=+x", rel_path)
        else:
            cls._git(repo, "add", rel_path)
        cls._git(repo, "commit", "-m", msg)

    def _build_repo(self, workspace: Path) -> Path:
        origin_path = workspace / "origin.git"
        origin_path.mkdir()
        subprocess.run(
            ["git", "init", "--bare"],
            cwd=str(origin_path),
            check=True,
            capture_output=True,
        )

        # Issueの再現例に合わせ、`.`以外の相対パス名でcloneする。
        repo_path = workspace / "repo"
        subprocess.run(
            ["git", "clone", str(origin_path), str(repo_path)],
            check=True,
            capture_output=True,
        )
        self._git(repo_path, "config", "user.name", "test-bot")
        self._git(repo_path, "config", "user.email", "test-bot@example.com")
        subprocess.run(
            ["git", "checkout", "-b", "main"], cwd=str(repo_path), capture_output=True
        )

        self._commit_file(repo_path, "README.md", "dummy\n", "Initial commit")
        if sys.platform == "win32":
            self._commit_file(
                repo_path,
                "scripts/local-ci.ps1",
                "exit 0\n",
                "Add local-ci.ps1",
            )
        else:
            self._commit_file(
                repo_path,
                "scripts/local-ci.sh",
                "#!/bin/bash\nexit 0\n",
                "Add local-ci.sh",
                executable=True,
            )
        self._git(repo_path, "push", "-u", "origin", "main")

        self._git(repo_path, "checkout", "-b", "parent/issue-100")
        self._git(repo_path, "push", "-u", "origin", "parent/issue-100")
        self._git(repo_path, "checkout", "-b", "task/issue-1-task-1")
        self._commit_file(repo_path, "feature.txt", "feature\n", "Add feature")
        self._git(repo_path, "push", "-u", "origin", "task/issue-1-task-1")
        self._git(repo_path, "checkout", "parent/issue-100")
        return repo_path

    def test_relative_repository_root_succeeds_with_real_git_repo(
        self, fake_forge: MagicMock
    ):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            self._build_repo(workspace)

            issue = make_done_issue(1, subtask_id="task-1")
            fake_forge.list_issues_by_label.side_effect = lambda label, *a, **k: [issue]
            fake_forge.list_open_prs.return_value = []
            fake_forge.create_pull_request.return_value = 999

            original_cwd = os.getcwd()
            # `repository_root=Path("repo")`が実際にプロセスのcwd相対のパスになるよう、
            # cloneした"repo"の親ディレクトリへchdirする。
            os.chdir(str(workspace))
            try:
                config = IntegratorConfig(
                    parent_issue_number=100,
                    repository_root=Path("repo"),
                    apply=True,
                    forge=fake_forge,
                    child_review_gate="off",
                    semantic_review_mode="off",
                )
                res = Integrator(config).run()
            finally:
                os.chdir(original_cwd)

            assert res["status"] == "success"
            assert res["merged"] == ["task-1"]
            assert res["integration_pr_number"] == 999

            # worktreeの作成先と参照先がずれた場合に発生していた「二重化されたパス」が
            # できていないことも確認する。
            assert not (workspace / "repo" / "repo").exists()


class TestHeldWorktrees:
    """#820: cleanup failures keep the worktree; reclaim never overwrites a hold."""

    def _integrator(self, tmp: str, fake_forge) -> Integrator:
        return Integrator(
            IntegratorConfig(
                parent_issue_number=100,
                apply=True,
                repository_root=Path(tmp),
                forge=fake_forge,
            )
        )

    def test_reclaim_refuses_a_held_worktree_even_if_it_looks_removable(
        self, fake_forge
    ):
        with tempfile.TemporaryDirectory() as tmp:
            integrator = self._integrator(tmp, fake_forge)
            held = integrator._temp_worktree_path()
            held.mkdir(parents=True)
            (held / ".git").write_text("gitdir: /somewhere/.git/worktrees/x\n")
            (held / "diagnostics.txt").write_text("keep me")
            integrator._worktree.write_hold(
                parent_issue_number=100, attempt_id="a1", reason="rollback failed"
            )

            with pytest.raises(RuntimeError, match="held"):
                integrator._reclaim_worktree_path(held)

            assert (held / "diagnostics.txt").exists()

    def test_reclaim_refuses_when_hold_records_cannot_be_reconciled(self, fake_forge):
        with tempfile.TemporaryDirectory() as tmp:
            integrator = self._integrator(tmp, fake_forge)
            leftover = integrator._temp_worktree_path()
            leftover.mkdir(parents=True)
            (leftover / ".git").write_text("gitdir: /somewhere/.git/worktrees/x\n")
            holds = Path(tmp) / "worktrees" / ".holds"
            holds.mkdir(parents=True)
            (holds / "other.json").write_text("not json at all")

            with pytest.raises(RuntimeError, match="held"):
                integrator._reclaim_worktree_path(leftover)

            assert leftover.exists()

    def test_the_hold_record_names_the_branch_worktree_and_reason(self, fake_forge):
        with tempfile.TemporaryDirectory() as tmp:
            integrator = self._integrator(tmp, fake_forge)

            path = integrator._worktree.write_hold(
                parent_issue_number=100, attempt_id="a1", reason="stop unconfirmed"
            )

            import json

            record = json.loads(path.read_text(encoding="utf-8"))
            assert record["temp_branch"] == integrator.config.temp_branch
            assert record["worktree_path"] == str(integrator._temp_worktree_path())
            assert record["parent_issue_number"] == 100
            assert record["attempt_id"] == "a1"
            assert record["reason"] == "stop unconfirmed"


class TestDeferredWorktreeAndStaleMarkerSkip:
    def test_semantic_review_pending_skips_worktree_creation_and_removal(
        self, integrator_env: IntegratorEnv, monkeypatch: pytest.MonkeyPatch
    ):
        from orchestune.integrator.attempt import OpenAttempt
        from orchestune.review.semantic_gate import (
            ChildSourceRef,
            IntegrationAttemptIdentity,
            SemanticReviewPhase,
            SemanticReviewStateV1,
        )

        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        base_sha = "a" * 40
        source_sha = "b" * 40
        children = (ChildSourceRef(1, "task-1", source_sha),)
        identity = IntegrationAttemptIdentity.create(100, base_sha, children)
        state = SemanticReviewStateV1(
            attempt_id=identity.attempt_id,
            parent_issue_number=100,
            pr_number=55,
            phase=SemanticReviewPhase.NOT_STARTED,
            round=1,
            head_sha="c" * 40,
            base_sha=base_sha,
            child_sources=children,
            ci_verified_sha="c" * 40,
        )
        open_attempt = OpenAttempt(
            pr_number=55,
            temp_branch=identity.temp_branch,
            base_branch="parent/issue-100",
            head_sha="c" * 40,
            state=state,
        )

        orig_side_effect = integrator_env.run.side_effect

        def git_side_effect(cmd, **kwargs):
            if (
                len(cmd) >= 4
                and cmd[0] == "git"
                and cmd[1:3] == ["rev-parse", "--verify"]
            ):
                ref = cmd[3]
                sha = base_sha if "parent/issue-100" in ref else source_sha
                return subprocess.CompletedProcess(
                    cmd, returncode=0, stdout=f"{sha}\n", stderr=""
                )
            if orig_side_effect is not None:
                return orig_side_effect(cmd, **kwargs)
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

        integrator_env.run.side_effect = git_side_effect

        from orchestune.integrator import steps as integrator_steps

        monkeypatch.setattr(
            integrator_steps,
            "find_open_attempts",
            lambda _forge, _parent: [open_attempt],
        )
        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100,
                apply=True,
                semantic_review_mode="required",
            )
        ).run()

        assert res["status"] == "semantic_review_pending"
        assert integrator_env.calls_with("worktree", "add") == []
        assert integrator_env.calls_with("worktree", "remove") == []
        assert integrator_env.calls_with("worktree", "prune") == []

    def test_review_gate_blocked_skips_worktree_creation_and_removal(
        self, integrator_env: IntegratorEnv
    ):
        integrator_env.set_done_issues(make_done_issue(1, subtask_id="task-1"))
        integrator_env.list_all_issue_comments.return_value = []

        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100,
                apply=True,
                child_review_gate="required",
            )
        ).run()

        assert res["status"] == "review_gate_blocked"
        assert integrator_env.calls_with("worktree", "add") == []
        assert integrator_env.calls_with("worktree", "remove") == []

    def test_clear_parent_branch_stale_marker_skips_when_known_labels_lack_marker(
        self, fake_forge, tmp_path: Path
    ):
        from orchestune.integrator.steps import clear_parent_branch_stale_marker
        from orchestune.integrator.types import IntegrationContext

        ctx = IntegrationContext(
            config=IntegratorConfig(
                parent_issue_number=100, apply=True, forge=fake_forge
            ),
            repository_root=tmp_path,
            original_root=tmp_path,
            base_branch="origin/parent/issue-100",
            temp_branch="integration/temp-100",
        )

        clear_parent_branch_stale_marker(
            ctx, known_parent_labels=("status:in-progress",)
        )
        fake_forge.remove_label.assert_not_called()

        clear_parent_branch_stale_marker(
            ctx, known_parent_labels=("integration:parent-branch-stale",)
        )
        fake_forge.remove_label.assert_called_once_with(
            100, "integration:parent-branch-stale"
        )

        fake_forge.remove_label.reset_mock()
        clear_parent_branch_stale_marker(ctx, known_parent_labels=None)
        fake_forge.remove_label.assert_called_once_with(
            100, "integration:parent-branch-stale"
        )
