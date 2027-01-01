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

    def test_removal_proceeds_when_existing_log_is_not_utf8(
        self, tmp_path, capsys, monkeypatch
    ):
        from orchestune.dispatch.gc import git as git_module
        from orchestune.dispatch.gc.git import remove_verified_worktree

        monkeypatch.setattr(git_module, "WORKTREE_REMOVALS_LOG_MAX_BYTES", 0)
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

    @pytest.mark.parametrize(
        "case,initial_bytes,expected_read_bytes",
        [
            ("new", None, 0),
            ("empty", b"", 0),
            ("trailing_lf", '{"old": 1, "note": "既存"}\n'.encode(), 1),
            ("no_trailing_lf", '{"old": 1, "note": "既存"}'.encode(), 1),
        ],
    )
    def test_normal_append_reads_at_most_one_byte_and_preserves_utf8_jsonl(
        self, tmp_path, monkeypatch, case, initial_bytes, expected_read_bytes
    ):
        import builtins

        from orchestune.dispatch.gc import git as git_module
        from orchestune.dispatch.gc.git import (
            VerifiedWorktreeRemovalRequest,
            _append_worktree_removal_log,
        )

        wt_path = tmp_path / "worktrees" / f"wt-{case}"
        wt_path.mkdir(parents=True)
        log_path = tmp_path / "worktrees" / "worktree-removals.jsonl"
        if initial_bytes is not None:
            log_path.write_bytes(initial_bytes)

        request = VerifiedWorktreeRemovalRequest(
            worktree_path=wt_path,
            branch="feature/日本語-ブランチ",
            claim_id=f"claim-{case}",
            reason="完了整理",
        )

        bytes_read = 0
        append_writes = 0
        real_open = builtins.open

        class CountingFile:
            def __init__(self, inner):
                self._inner = inner

            def read(self, size=-1):
                nonlocal bytes_read
                data = self._inner.read(size)
                bytes_read += len(data)
                return data

            def write(self, data):
                nonlocal append_writes
                append_writes += 1
                return self._inner.write(data)

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, *args):
                return self._inner.__exit__(*args)

        def tracking_open(file, mode="r", *args, **kwargs):
            fh = real_open(file, mode, *args, **kwargs)
            if Path(file) == log_path:
                return CountingFile(fh)
            return fh

        with (
            patch.object(builtins, "open", side_effect=tracking_open),
            patch.object(git_module.Path, "read_text") as mock_read_text,
            patch.object(git_module.os, "replace") as mock_replace,
        ):
            _append_worktree_removal_log(request)

        assert mock_read_text.call_count == 0
        assert bytes_read == expected_read_bytes
        assert append_writes == 1
        assert mock_replace.call_count == 0

        raw = log_path.read_bytes()
        assert raw.endswith(b"\n")
        assert not raw.startswith(b"\n")
        records = [json.loads(line) for line in raw.decode("utf-8").splitlines()]
        if initial_bytes:
            assert len(records) == 2
            assert records[0] == {"old": 1, "note": "既存"}
        else:
            assert len(records) == 1
        assert records[-1]["claim_id"] == f"claim-{case}"
        assert records[-1]["branch"] == "feature/日本語-ブランチ"
        assert records[-1]["reason"] == "完了整理"
        assert "日本語" in log_path.read_text(encoding="utf-8")

    @pytest.mark.parametrize(
        "delta,should_compact", [(-1, False), (0, False), (1, True)]
    )
    def test_size_boundary_triggers_compaction_only_when_strictly_over_limit(
        self, tmp_path, monkeypatch, delta, should_compact
    ):
        from orchestune.dispatch.gc import git as git_module
        from orchestune.dispatch.gc.git import (
            VerifiedWorktreeRemovalRequest,
            _append_worktree_removal_log,
        )

        wt_path = tmp_path / "worktrees" / f"wt-bound-{delta}"
        wt_path.mkdir(parents=True)
        log_path = tmp_path / "worktrees" / "worktree-removals.jsonl"
        old_lines = [f'{{"i": {i}}}' for i in range(6)]
        content = ("\n".join(old_lines) + "\n").encode("utf-8")
        log_path.write_bytes(content)

        limit = len(content) - delta
        monkeypatch.setattr(git_module, "WORKTREE_REMOVALS_LOG_MAX_BYTES", limit)
        request = VerifiedWorktreeRemovalRequest(
            worktree_path=wt_path,
            branch="main",
            claim_id=f"claim-bound-{delta}",
            reason="boundary",
        )

        compact_calls = 0
        replace_calls = 0
        real_compact = git_module._compact_worktree_removal_log
        real_replace = os.replace

        def spy_compact(*args, **kwargs):
            nonlocal compact_calls
            compact_calls += 1
            return real_compact(*args, **kwargs)

        def spy_replace(*args, **kwargs):
            nonlocal replace_calls
            replace_calls += 1
            return real_replace(*args, **kwargs)

        with (
            patch.object(
                git_module, "_compact_worktree_removal_log", side_effect=spy_compact
            ),
            patch.object(git_module.os, "replace", side_effect=spy_replace),
        ):
            _append_worktree_removal_log(request)

        assert compact_calls == (1 if should_compact else 0)
        assert replace_calls == (1 if should_compact else 0)

        lines = log_path.read_text(encoding="utf-8").splitlines()
        if should_compact:
            assert lines[:-1] == old_lines[3:]
        else:
            assert lines[:-1] == old_lines
        claim_ids = [
            json.loads(line).get("claim_id") for line in lines if "claim_id" in line
        ]
        assert claim_ids == [f"claim-bound-{delta}"]

    @pytest.mark.parametrize("count", [5, 6])
    def test_compaction_keeps_second_half_order_for_odd_and_even_line_counts(
        self, tmp_path, monkeypatch, count
    ):
        from orchestune.dispatch.gc import git as git_module
        from orchestune.dispatch.gc.git import (
            VerifiedWorktreeRemovalRequest,
            _append_worktree_removal_log,
        )

        wt_path = tmp_path / "worktrees" / f"wt-parity-{count}"
        wt_path.mkdir(parents=True)
        log_path = tmp_path / "worktrees" / "worktree-removals.jsonl"
        old_lines = [f'{{"i": {i}}}' for i in range(count)]
        content = ("\n".join(old_lines) + "\n").encode("utf-8")
        log_path.write_bytes(content)

        monkeypatch.setattr(
            git_module, "WORKTREE_REMOVALS_LOG_MAX_BYTES", len(content) - 1
        )
        request = VerifiedWorktreeRemovalRequest(
            worktree_path=wt_path,
            branch="main",
            claim_id=f"claim-parity-{count}",
            reason="parity",
        )

        _append_worktree_removal_log(request)

        lines = log_path.read_text(encoding="utf-8").splitlines()
        assert lines[:-1] == old_lines[count // 2 :]
        assert len(lines) == (count - count // 2) + 1
        assert sum(1 for line in lines if f"claim-parity-{count}" in line) == 1

    def test_concurrent_compaction_and_append_preserve_both_new_ids(
        self, tmp_path, monkeypatch
    ):
        import threading

        from orchestune.dispatch.gc import git as git_module
        from orchestune.dispatch.gc.git import (
            VerifiedWorktreeRemovalRequest,
            _append_worktree_removal_log,
        )

        worktrees_dir = tmp_path / "worktrees"
        wt_a = worktrees_dir / "wt-a"
        wt_b = worktrees_dir / "wt-b"
        wt_a.mkdir(parents=True)
        wt_b.mkdir(parents=True)

        log_path = worktrees_dir / "worktree-removals.jsonl"
        old_lines = [f'{{"old": {i}, "pad": "{"x" * 200}"}}' for i in range(8)]
        content = ("\n".join(old_lines) + "\n").encode("utf-8")
        log_path.write_bytes(content)

        # Over limit before the first write, back under limit after compaction.
        monkeypatch.setattr(
            git_module, "WORKTREE_REMOVALS_LOG_MAX_BYTES", len(content) - 1
        )
        monkeypatch.setattr(
            git_module, "WORKTREE_REMOVALS_LOG_LOCK_TIMEOUT_SECONDS", 5.0
        )

        barrier = threading.Barrier(2)
        errors: list[BaseException] = []

        def worker(wt_path, claim_id):
            try:
                barrier.wait(timeout=5.0)
                _append_worktree_removal_log(
                    VerifiedWorktreeRemovalRequest(
                        worktree_path=wt_path,
                        branch="main",
                        claim_id=claim_id,
                        reason="concurrent",
                    )
                )
            except (
                OSError,
                ValueError,
                RuntimeError,
                threading.BrokenBarrierError,
            ) as exc:
                errors.append(exc)

        t1 = threading.Thread(target=worker, args=(wt_a, "claim-concurrent-a"))
        t2 = threading.Thread(target=worker, args=(wt_b, "claim-concurrent-b"))
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)

        assert not errors
        assert not t1.is_alive() and not t2.is_alive()
        records = [
            json.loads(line)
            for line in log_path.read_text(encoding="utf-8").splitlines()
        ]
        claim_ids = [r["claim_id"] for r in records if "claim_id" in r]
        assert claim_ids.count("claim-concurrent-a") == 1
        assert claim_ids.count("claim-concurrent-b") == 1

    def test_lock_timeout_warns_and_removal_continues_without_lockless_retry(
        self, tmp_path, capsys, monkeypatch
    ):
        from orchestune.dispatch.gc import git as git_module
        from orchestune.dispatch.gc.git import remove_verified_worktree
        from orchestune.infra.process_utils import file_lock

        monkeypatch.setattr(
            git_module, "WORKTREE_REMOVALS_LOG_LOCK_TIMEOUT_SECONDS", 0.05
        )
        wt_path, request = self._removal_request(tmp_path, "wt-locked")
        log_path = tmp_path / "worktrees" / "worktree-removals.jsonl"
        lock_path = log_path.with_name(f"{log_path.name}.lock")
        log_path.write_text('{"old": 1}\n', encoding="utf-8")

        with (
            file_lock(lock_path, timeout=1.0),
            patch.object(git_module, "run_git") as mock_git,
        ):
            mock_git.side_effect = self._git_remove_side_effect(wt_path)
            result = remove_verified_worktree(request)

        assert result.success is True
        assert not wt_path.exists()
        assert "failed to record worktree removal" in capsys.readouterr().err
        assert log_path.read_text(encoding="utf-8") == '{"old": 1}\n'

    def test_append_write_failure_warns_and_removal_continues(self, tmp_path, capsys):
        from orchestune.dispatch.gc import git as git_module
        from orchestune.dispatch.gc.git import remove_verified_worktree

        wt_path, request = self._removal_request(tmp_path, "wt-append-fail")
        log_path = tmp_path / "worktrees" / "worktree-removals.jsonl"
        log_path.write_text('{"old": 1}\n', encoding="utf-8")

        with (
            patch.object(
                git_module,
                "_append_worktree_removal_line",
                side_effect=OSError("disk full"),
            ),
            patch.object(git_module, "run_git") as mock_git,
        ):
            mock_git.side_effect = self._git_remove_side_effect(wt_path)
            result = remove_verified_worktree(request)

        assert result.success is True
        assert not wt_path.exists()
        assert "disk full" in capsys.readouterr().err
        assert log_path.read_text(encoding="utf-8") == '{"old": 1}\n'

    def test_compaction_temp_write_failure_cleans_up_and_preserves_original_log(
        self, tmp_path, capsys, monkeypatch
    ):
        from orchestune.dispatch.gc import git as git_module
        from orchestune.dispatch.gc.git import remove_verified_worktree

        wt_path, request = self._removal_request(tmp_path, "wt-tmp-write-fail")
        log_path = tmp_path / "worktrees" / "worktree-removals.jsonl"
        original = '{"old": 1}\n{"old": 2}\n'
        log_path.write_text(original, encoding="utf-8")
        monkeypatch.setattr(git_module, "WORKTREE_REMOVALS_LOG_MAX_BYTES", 1)

        class FailingWriter:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def write(self, data):
                raise OSError("write boom")

        def fake_fdopen(fd, *args, **kwargs):
            os.close(fd)
            return FailingWriter()

        with (
            patch.object(git_module.os, "fdopen", side_effect=fake_fdopen),
            patch.object(git_module, "run_git") as mock_git,
        ):
            mock_git.side_effect = self._git_remove_side_effect(wt_path)
            result = remove_verified_worktree(request)

        assert result.success is True
        assert not wt_path.exists()
        assert "write boom" in capsys.readouterr().err
        assert log_path.read_text(encoding="utf-8") == original
        assert list(log_path.parent.glob("*.tmp")) == []

    def test_compaction_replace_failure_cleans_up_and_preserves_original_log(
        self, tmp_path, capsys, monkeypatch
    ):
        from orchestune.dispatch.gc import git as git_module
        from orchestune.dispatch.gc.git import remove_verified_worktree

        wt_path, request = self._removal_request(tmp_path, "wt-replace-fail")
        log_path = tmp_path / "worktrees" / "worktree-removals.jsonl"
        original = '{"old": 1}\n{"old": 2}\n'
        log_path.write_text(original, encoding="utf-8")
        monkeypatch.setattr(git_module, "WORKTREE_REMOVALS_LOG_MAX_BYTES", 1)

        with (
            patch.object(git_module.os, "replace", side_effect=OSError("replace boom")),
            patch.object(git_module, "run_git") as mock_git,
        ):
            mock_git.side_effect = self._git_remove_side_effect(wt_path)
            result = remove_verified_worktree(request)

        assert result.success is True
        assert not wt_path.exists()
        assert "replace boom" in capsys.readouterr().err
        assert log_path.read_text(encoding="utf-8") == original
        assert list(log_path.parent.glob("*.tmp")) == []
