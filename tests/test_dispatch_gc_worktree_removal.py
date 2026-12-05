"""dispatch_gcの共有gitプリミティブ(dispatch_gc_git)のテスト。

test_dispatch_gc.py (1418行) からgitプリミティブ関連(#479)を分割。
stale entryルールは test_dispatch_gc_stale_rules.py、完了ルールは
test_dispatch_gc_completed_rule.py、`run_dispatch_cycle`経由のエンドツーエンド
統合テストは test_dispatch_gc_integration.py を参照。

Zombie・Timeout回収（dispatch_gc_zombies）は`test_dispatch_gc_zombies.py`、
完了ワークツリー処理（dispatch_gc_completion）は`test_dispatch_gc_completion.py`
へそれぞれ分割している（#345）。
"""

import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.dispatch_gc_git_primitives_support import (
    build_git_remote_template,
    clone_git_repo_pair,
)
from tests.dispatch_test_support import flat_active_worktree

pytestmark = pytest.mark.integration


@pytest.fixture(scope="session")
def _git_remote_template(
    tmp_path_factory: pytest.TempPathFactory, _isolated_gitconfig: Path
) -> tuple[Path, Path]:
    return build_git_remote_template(tmp_path_factory, _isolated_gitconfig)


@pytest.fixture
def git_repo_pair(
    tmp_path: Path, _git_remote_template: tuple[Path, Path]
) -> tuple[Path, Path]:
    return clone_git_repo_pair(tmp_path, _git_remote_template)


class TestEvaluateWorktreeRemoval:
    """#1004: evaluate_worktree_removal による worktree 削除安全条件の検証。"""

    def test_clean_registered_matching_worktree_is_removable(self, tmp_path):
        from orchestune.dispatch.gc.git import evaluate_worktree_removal
        from orchestune.worktree_ops.claim_marker import write_claim_marker

        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        wt_path = tmp_path / "worktrees" / "wt-1"
        wt_path.mkdir(parents=True)

        write_claim_marker(
            wt_path,
            claim_id="claim-1004",
            branch="claude/issue-1004-task",
            base_sha="abc1234",
            branch_created=True,
        )

        active = flat_active_worktree(
            issue_number=1004,
            branch="claude/issue-1004-task",
            worktree_path=str(wt_path),
            pid=None,
            started_at=None,
            declared_footprint=(),
            claim_id="claim-1004",
        )

        worktree_list_output = (
            f"worktree {repo_root}\nHEAD 1111111\nbranch refs/heads/main\n\n"
            f"worktree {wt_path}\nHEAD 2222222\nbranch refs/heads/claude/issue-1004-task\n\n"
        )

        with patch("orchestune.dispatch.gc.git.run_git") as mock_git:

            def git_side_effect(args, cwd=None, check=True):
                if args == ["rev-parse", "--show-toplevel"]:
                    return subprocess.CompletedProcess(
                        args, 0, stdout=str(repo_root) + "\n", stderr=""
                    )
                if args == ["worktree", "list", "--porcelain"]:
                    return subprocess.CompletedProcess(
                        args, 0, stdout=worktree_list_output, stderr=""
                    )
                if args == ["status", "--porcelain"]:
                    return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
                raise AssertionError(f"Unexpected git call: {args}")

            mock_git.side_effect = git_side_effect
            evaluation = evaluate_worktree_removal(active, repo_root=repo_root)

        assert evaluation.can_remove is True
        assert evaluation.rejection_reason is None
        assert evaluation.request is not None

    def test_rejects_primary_worktree(self, tmp_path):
        from orchestune.dispatch.gc.git import evaluate_worktree_removal

        repo_root = tmp_path / "repo"
        repo_root.mkdir()

        active = flat_active_worktree(
            issue_number=1004,
            branch="main",
            worktree_path=str(repo_root),
            pid=None,
            started_at=None,
            declared_footprint=(),
        )

        with patch("orchestune.dispatch.gc.git.run_git") as mock_git:
            mock_git.return_value = subprocess.CompletedProcess(
                ["rev-parse", "--show-toplevel"],
                0,
                stdout=str(repo_root) + "\n",
                stderr="",
            )
            evaluation = evaluate_worktree_removal(active, repo_root=repo_root)

        assert evaluation.can_remove is False
        assert evaluation.rejection_reason == "primary_worktree"

    def test_rejects_unregistered_worktree(self, tmp_path):
        from orchestune.dispatch.gc.git import evaluate_worktree_removal

        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        wt_path = tmp_path / "worktrees" / "wt-unregistered"
        wt_path.mkdir(parents=True)

        active = flat_active_worktree(
            issue_number=1004,
            branch="claude/issue-1004-task",
            worktree_path=str(wt_path),
            pid=None,
            started_at=None,
            declared_footprint=(),
        )

        worktree_list_output = (
            f"worktree {repo_root}\nHEAD 1111111\nbranch refs/heads/main\n\n"
        )

        with patch("orchestune.dispatch.gc.git.run_git") as mock_git:

            def git_side_effect(args, cwd=None, check=True):
                if args == ["rev-parse", "--show-toplevel"]:
                    return subprocess.CompletedProcess(
                        args, 0, stdout=str(repo_root) + "\n", stderr=""
                    )
                if args == ["worktree", "list", "--porcelain"]:
                    return subprocess.CompletedProcess(
                        args, 0, stdout=worktree_list_output, stderr=""
                    )
                raise AssertionError(f"Unexpected git call: {args}")

            mock_git.side_effect = git_side_effect
            evaluation = evaluate_worktree_removal(active, repo_root=repo_root)

        assert evaluation.can_remove is False
        assert evaluation.rejection_reason == "unregistered_worktree"

    def test_rejects_dirty_worktree(self, tmp_path):
        from orchestune.dispatch.gc.git import evaluate_worktree_removal
        from orchestune.worktree_ops.claim_marker import write_claim_marker

        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        wt_path = tmp_path / "worktrees" / "wt-dirty"
        wt_path.mkdir(parents=True)

        write_claim_marker(
            wt_path,
            claim_id="claim-1004",
            branch="claude/issue-1004-task",
            base_sha="abc1234",
            branch_created=True,
        )

        active = flat_active_worktree(
            issue_number=1004,
            branch="claude/issue-1004-task",
            worktree_path=str(wt_path),
            pid=None,
            started_at=None,
            declared_footprint=(),
            claim_id="claim-1004",
        )

        worktree_list_output = (
            f"worktree {repo_root}\nHEAD 1111111\nbranch refs/heads/main\n\n"
            f"worktree {wt_path}\nHEAD 2222222\nbranch refs/heads/claude/issue-1004-task\n\n"
        )

        with patch("orchestune.dispatch.gc.git.run_git") as mock_git:

            def git_side_effect(args, cwd=None, check=True):
                if args == ["rev-parse", "--show-toplevel"]:
                    return subprocess.CompletedProcess(
                        args, 0, stdout=str(repo_root) + "\n", stderr=""
                    )
                if args == ["worktree", "list", "--porcelain"]:
                    return subprocess.CompletedProcess(
                        args, 0, stdout=worktree_list_output, stderr=""
                    )
                if args == ["status", "--porcelain"]:
                    return subprocess.CompletedProcess(
                        args, 0, stdout=" M dirty_file.py\n", stderr=""
                    )
                raise AssertionError(f"Unexpected git call: {args}")

            mock_git.side_effect = git_side_effect
            evaluation = evaluate_worktree_removal(active, repo_root=repo_root)

        assert evaluation.can_remove is False
        assert evaluation.rejection_reason == "dirty_worktree"

    def test_rejects_branch_mismatch(self, tmp_path):
        from orchestune.dispatch.gc.git import evaluate_worktree_removal
        from orchestune.worktree_ops.claim_marker import write_claim_marker

        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        wt_path = tmp_path / "worktrees" / "wt-mismatch"
        wt_path.mkdir(parents=True)

        write_claim_marker(
            wt_path,
            claim_id="claim-1004",
            branch="different-branch",
            base_sha="abc1234",
            branch_created=True,
        )

        active = flat_active_worktree(
            issue_number=1004,
            branch="claude/issue-1004-task",
            worktree_path=str(wt_path),
            pid=None,
            started_at=None,
            declared_footprint=(),
            claim_id="claim-1004",
        )

        worktree_list_output = (
            f"worktree {repo_root}\nHEAD 1111111\nbranch refs/heads/main\n\n"
            f"worktree {wt_path}\nHEAD 2222222\nbranch refs/heads/different-branch\n\n"
        )

        with patch("orchestune.dispatch.gc.git.run_git") as mock_git:

            def git_side_effect(args, cwd=None, check=True):
                if args == ["rev-parse", "--show-toplevel"]:
                    return subprocess.CompletedProcess(
                        args, 0, stdout=str(repo_root) + "\n", stderr=""
                    )
                if args == ["worktree", "list", "--porcelain"]:
                    return subprocess.CompletedProcess(
                        args, 0, stdout=worktree_list_output, stderr=""
                    )
                raise AssertionError(f"Unexpected git call: {args}")

            mock_git.side_effect = git_side_effect
            evaluation = evaluate_worktree_removal(active, repo_root=repo_root)

        assert evaluation.can_remove is False
        assert evaluation.rejection_reason == "branch_mismatch"

    def test_rejects_owner_mismatch(self, tmp_path):
        from orchestune.dispatch.gc.git import evaluate_worktree_removal
        from orchestune.worktree_ops.claim_marker import write_claim_marker

        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        wt_path = tmp_path / "worktrees" / "wt-wrong-owner"
        wt_path.mkdir(parents=True)

        write_claim_marker(
            wt_path,
            claim_id="other-claim-id",
            branch="claude/issue-1004-task",
            base_sha="abc1234",
            branch_created=True,
        )

        active = flat_active_worktree(
            issue_number=1004,
            branch="claude/issue-1004-task",
            worktree_path=str(wt_path),
            pid=None,
            started_at=None,
            declared_footprint=(),
            claim_id="claim-1004",
        )

        worktree_list_output = (
            f"worktree {repo_root}\nHEAD 1111111\nbranch refs/heads/main\n\n"
            f"worktree {wt_path}\nHEAD 2222222\nbranch refs/heads/claude/issue-1004-task\n\n"
        )

        with patch("orchestune.dispatch.gc.git.run_git") as mock_git:

            def git_side_effect(args, cwd=None, check=True):
                if args == ["rev-parse", "--show-toplevel"]:
                    return subprocess.CompletedProcess(
                        args, 0, stdout=str(repo_root) + "\n", stderr=""
                    )
                if args == ["worktree", "list", "--porcelain"]:
                    return subprocess.CompletedProcess(
                        args, 0, stdout=worktree_list_output, stderr=""
                    )
                if args == ["status", "--porcelain"]:
                    return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
                raise AssertionError(f"Unexpected git call: {args}")

            mock_git.side_effect = git_side_effect
            evaluation = evaluate_worktree_removal(active, repo_root=repo_root)

        assert evaluation.can_remove is False
        assert evaluation.rejection_reason == "owner_mismatch"

    def test_fails_closed_when_git_command_raises(self, tmp_path):
        from orchestune.dispatch.gc.git import evaluate_worktree_removal

        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        wt_path = tmp_path / "worktrees" / "wt-error"
        wt_path.mkdir(parents=True)

        active = flat_active_worktree(
            issue_number=1004,
            branch="claude/issue-1004-task",
            worktree_path=str(wt_path),
            pid=None,
            started_at=None,
            declared_footprint=(),
        )

        with patch("orchestune.dispatch.gc.git.run_git") as mock_git:
            mock_git.side_effect = subprocess.CalledProcessError(
                1, ["git", "worktree", "list"]
            )
            evaluation = evaluate_worktree_removal(active, repo_root=repo_root)

        assert evaluation.can_remove is False
        assert evaluation.rejection_reason == "git_worktree_list_failed"

    def test_rejects_symlink_mismatch(self, tmp_path):
        from orchestune.dispatch.gc.git import evaluate_worktree_removal

        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        wt_target = tmp_path / "worktrees" / "wt-target"
        wt_target.mkdir(parents=True)
        wt_symlink = tmp_path / "worktrees" / "wt-symlink"
        try:
            wt_symlink.symlink_to(wt_target)
        except OSError:
            pytest.skip("Symlink creation not permitted on this system")

        active = flat_active_worktree(
            issue_number=1004,
            branch="claude/issue-1004-task",
            worktree_path=str(wt_symlink),
            pid=None,
            started_at=None,
            declared_footprint=(),
        )

        worktree_list_output = (
            f"worktree {repo_root}\nHEAD 1111111\nbranch refs/heads/main\n\n"
            f"worktree {wt_symlink}\nHEAD 2222222\nbranch refs/heads/claude/issue-1004-task\n\n"
        )

        with patch("orchestune.dispatch.gc.git.run_git") as mock_git:

            def git_side_effect(args, cwd=None, check=True):
                if args == ["rev-parse", "--show-toplevel"]:
                    return subprocess.CompletedProcess(
                        args, 0, stdout=str(repo_root) + "\n", stderr=""
                    )
                if args == ["worktree", "list", "--porcelain"]:
                    return subprocess.CompletedProcess(
                        args, 0, stdout=worktree_list_output, stderr=""
                    )
                raise AssertionError(f"Unexpected git call: {args}")

            mock_git.side_effect = git_side_effect
            evaluation = evaluate_worktree_removal(active, repo_root=repo_root)

        assert evaluation.can_remove is False
        assert evaluation.rejection_reason == "symlink_mismatch"


class TestRemoveVerifiedWorktree:
    """#1004: remove_verified_worktree による安全な物理削除実行の検証。"""

    def test_removes_worktree_and_marker_on_success(self, tmp_path):
        from orchestune.dispatch.gc.git import (
            VerifiedWorktreeRemovalRequest,
            remove_verified_worktree,
        )
        from orchestune.worktree_ops.claim_marker import (
            claim_marker_path,
            write_claim_marker,
        )

        wt_path = tmp_path / "worktrees" / "wt-to-remove"
        wt_path.mkdir(parents=True)
        write_claim_marker(
            wt_path,
            claim_id="claim-1004",
            branch="claude/issue-1004-task",
            base_sha="abc1234",
            branch_created=True,
        )

        request = VerifiedWorktreeRemovalRequest(
            worktree_path=wt_path,
            branch="claude/issue-1004-task",
        )

        with patch("orchestune.dispatch.gc.git.run_git") as mock_git:

            def git_side_effect(args, cwd=None, check=True):
                if args[:3] == ["worktree", "remove", str(wt_path)]:
                    # 削除シミュレーション: ディレクトリを削除
                    import shutil

                    shutil.rmtree(wt_path)
                    return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
                raise AssertionError(f"Unexpected git call: {args}")

            mock_git.side_effect = git_side_effect
            result = remove_verified_worktree(request)

        assert result.success is True
        assert result.removed is True
        assert not wt_path.exists()
        assert not claim_marker_path(wt_path).exists()

    def test_preserves_marker_when_git_removal_fails(self, tmp_path):
        from orchestune.dispatch.gc.git import (
            VerifiedWorktreeRemovalRequest,
            remove_verified_worktree,
        )
        from orchestune.worktree_ops.claim_marker import (
            claim_marker_path,
            write_claim_marker,
        )

        wt_path = tmp_path / "worktrees" / "wt-cannot-remove"
        wt_path.mkdir(parents=True)
        write_claim_marker(
            wt_path,
            claim_id="claim-1004",
            branch="claude/issue-1004-task",
            base_sha="abc1234",
            branch_created=True,
        )

        request = VerifiedWorktreeRemovalRequest(
            worktree_path=wt_path,
            branch="claude/issue-1004-task",
        )

        with patch("orchestune.dispatch.gc.git.run_git") as mock_git:
            mock_git.side_effect = subprocess.CalledProcessError(
                1, ["git", "worktree", "remove"]
            )
            result = remove_verified_worktree(request)

        assert result.success is False
        assert result.removed is False
        assert wt_path.exists()
        assert claim_marker_path(wt_path).exists()


class TestWorktreeRemovalLog:
    """#1655: every Orchestune worktree removal leaves an audit line before deletion."""

    @staticmethod
    def _removal_request(tmp_path, name):
        from orchestune.dispatch.gc.git import VerifiedWorktreeRemovalRequest

        wt_path = tmp_path / "worktrees" / name
        wt_path.mkdir(parents=True)
        return wt_path, VerifiedWorktreeRemovalRequest(
            worktree_path=wt_path,
            branch="claude/issue-1655-task",
            claim_id="claim-1655",
            reason="gc_collection",
        )

    @staticmethod
    def _git_remove_side_effect(wt_path, before_remove=None):
        def side_effect(args, cwd=None, check=True):
            if args[:3] == ["worktree", "remove", str(wt_path)]:
                if before_remove is not None:
                    before_remove()
                import shutil

                shutil.rmtree(wt_path)
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
            raise AssertionError(f"Unexpected git call: {args}")

        return side_effect

    def test_records_reason_and_ignored_entries_before_removal(self, tmp_path):
        from orchestune.dispatch.gc import git as git_module
        from orchestune.dispatch.gc.git import remove_verified_worktree

        wt_path, request = self._removal_request(tmp_path, "wt-audited")
        (wt_path / ".orchestune" / "tmp").mkdir(parents=True)
        (wt_path / ".orchestune" / "tmp" / "review-reply.md").write_text("kept?")
        (wt_path / ".orchestune" / "tmp" / "plan.md").write_text("kept?")
        log_path = tmp_path / "worktrees" / "worktree-removals.jsonl"
        seen_before_removal = []

        def assert_logged_first():
            seen_before_removal.append(log_path.read_text(encoding="utf-8"))

        with patch.object(git_module, "run_git") as mock_git:
            mock_git.side_effect = self._git_remove_side_effect(
                wt_path, before_remove=assert_logged_first
            )
            result = remove_verified_worktree(request)

        assert result.success is True
        assert len(seen_before_removal) == 1
        record = json.loads(seen_before_removal[0].splitlines()[-1])
        assert record["worktree_path"] == str(wt_path)
        assert record["branch"] == "claude/issue-1655-task"
        assert record["claim_id"] == "claim-1655"
        assert record["reason"] == "gc_collection"
        assert record["ignored_entries"] == 2
        assert record["pid"] == os.getpid()
        assert record["removed_at"]

    def test_removal_proceeds_when_log_cannot_be_written(self, tmp_path, capsys):
        from orchestune.dispatch.gc import git as git_module
        from orchestune.dispatch.gc.git import remove_verified_worktree

        wt_path, request = self._removal_request(tmp_path, "wt-unlogged")
        # A directory at the log path makes the append fail with an OSError.
        (tmp_path / "worktrees" / "worktree-removals.jsonl").mkdir()

        with patch.object(git_module, "run_git") as mock_git:
            mock_git.side_effect = self._git_remove_side_effect(wt_path)
            result = remove_verified_worktree(request)

        assert result.success is True
        assert not wt_path.exists()
        assert "failed to record worktree removal" in capsys.readouterr().err

    def test_log_keeps_newest_half_when_over_limit(self, tmp_path, monkeypatch):
        from orchestune.dispatch.gc import git as git_module
        from orchestune.dispatch.gc.git import remove_verified_worktree

        monkeypatch.setattr(git_module, "WORKTREE_REMOVALS_LOG_MAX_BYTES", 200)
        wt_path, request = self._removal_request(tmp_path, "wt-trimmed")
        log_path = tmp_path / "worktrees" / "worktree-removals.jsonl"
        old_lines = [f'{{"old": {index}, "pad": "{"x" * 100}"}}' for index in range(10)]
        log_path.write_text("\n".join(old_lines) + "\n", encoding="utf-8")

        with patch.object(git_module, "run_git") as mock_git:
            mock_git.side_effect = self._git_remove_side_effect(wt_path)
            remove_verified_worktree(request)

        lines = log_path.read_text(encoding="utf-8").splitlines()
        assert lines[0] == old_lines[5]
        assert len(lines) == 6
        assert json.loads(lines[-1])["worktree_path"] == str(wt_path)

    def test_removal_proceeds_when_existing_log_is_not_utf8(self, tmp_path, capsys):
        from orchestune.dispatch.gc import git as git_module
        from orchestune.dispatch.gc.git import remove_verified_worktree

        wt_path, request = self._removal_request(tmp_path, "wt-bad-log")
        (tmp_path / "worktrees" / "worktree-removals.jsonl").write_bytes(b"\xff\xfe\n")

        with patch.object(git_module, "run_git") as mock_git:
            mock_git.side_effect = self._git_remove_side_effect(wt_path)
            result = remove_verified_worktree(request)

        assert result.success is True
        assert not wt_path.exists()
        assert "failed to record worktree removal" in capsys.readouterr().err

    def test_removal_proceeds_when_ignored_dir_vanishes(self, tmp_path):
        from orchestune.dispatch.gc import git as git_module
        from orchestune.dispatch.gc.git import remove_verified_worktree

        wt_path, request = self._removal_request(tmp_path, "wt-racy")
        (wt_path / ".orchestune" / "tmp").mkdir(parents=True)

        with (
            patch.object(git_module, "run_git") as mock_git,
            patch("pathlib.Path.iterdir", side_effect=FileNotFoundError("gone")),
        ):
            mock_git.side_effect = self._git_remove_side_effect(wt_path)
            result = remove_verified_worktree(request)

        assert result.success is True
        assert not wt_path.exists()
