"""Tests for orchestune.dispatch.local_semantic_fix."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from orchestune.dispatch import local_semantic_fix
from orchestune.dispatch.gc.git import WorktreeRemovalEvaluation
from orchestune.dispatch.local_semantic_fix import (
    build_local_semantic_fix_cmd,
    cleanup_semantic_fix_worktree,
    create_semantic_fix_worktree,
    launch_local_semantic_fix,
)
from orchestune.dispatch.targets import (
    LocalProcessDispatchTarget,
    TargetBuildConfig,
    _default_local_cmd_template,
    build_dispatch_target,
)
from orchestune.infra.detached_process import DetachedProcess
from orchestune.targets.contracts import DispatchHandle

_BUILTIN_CLI_TARGETS = ("claude-cli", "codex-cli", "agy-cli", "grok-cli")
_DISPATCH_ISSUE_TEXT = "GitHub Issue #{issue_number}"


class TestBuildLocalSemanticFixCmd:
    def test_claude_cli_command(self) -> None:
        cmd = build_local_semantic_fix_cmd("claude-cli", prompt="Fix this finding")
        assert cmd is not None
        assert cmd[0] == "claude"
        assert cmd[1] == "-p"
        assert cmd[2] == "Fix this finding"
        assert "--permission-mode" in cmd
        assert "bypassPermissions" in cmd
        assert "--output-format" in cmd
        assert "stream-json" in cmd
        assert "--verbose" in cmd

    def test_codex_cli_command(self) -> None:
        cmd = build_local_semantic_fix_cmd("codex-cli", prompt="Fix this finding")
        assert cmd is not None
        assert cmd[0] == "codex"
        assert cmd[1] == "exec"
        assert cmd[2] == "Fix this finding"
        assert "--dangerously-bypass-approvals-and-sandbox" in cmd

    def test_agy_cli_command(self) -> None:
        cmd = build_local_semantic_fix_cmd("agy-cli", prompt="Fix this finding")
        assert cmd is not None
        assert cmd[0] == "agy"
        assert cmd[1] == "-p"
        assert cmd[2] == "Fix this finding"
        assert "--dangerously-skip-permissions" in cmd
        assert "--print-timeout" not in cmd

    def test_grok_cli_command(self) -> None:
        cmd = build_local_semantic_fix_cmd("grok-cli", prompt="Fix this finding")
        assert cmd is not None
        assert cmd[:3] == ["grok", "-p", "Fix this finding"]
        assert "--always-approve" in cmd
        assert "--no-plan" in cmd

    def test_custom_local_cmd_unsupported(self) -> None:
        cmd = build_local_semantic_fix_cmd(
            "claude-cli",
            prompt="Fix this finding",
            custom_local_cmd="my-custom-runner {prompt}",
        )
        assert cmd is None

    def test_unknown_target_unsupported(self) -> None:
        cmd = build_local_semantic_fix_cmd("unknown-target", prompt="Fix this finding")
        assert cmd is None

    def test_permission_flags_match_targets_base(self) -> None:
        from orchestune.dispatch.targets import _LOCAL_CMD_BASE_BY_TARGET

        for target_name, flag in [
            ("claude-cli", "bypassPermissions"),
            ("codex-cli", "--dangerously-bypass-approvals-and-sandbox"),
            ("agy-cli", "--dangerously-skip-permissions"),
            ("grok-cli", "--always-approve"),
        ]:
            cmd = build_local_semantic_fix_cmd(target_name, prompt="test")
            assert cmd is not None
            assert flag in cmd or any(flag in arg for arg in cmd)
            assert flag in _LOCAL_CMD_BASE_BY_TARGET[target_name]


class TestSemanticFixWorktreeLifecycle:
    def test_create_semantic_fix_worktree(self, tmp_path: Path) -> None:
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        worktree_root = tmp_path / "worktrees"
        worktree_root.mkdir()

        with patch("orchestune.dispatch.local_semantic_fix.run_git") as mock_git:
            mock_git.return_value = MagicMock(returncode=0)
            wt_path = create_semantic_fix_worktree(
                repo_root=repo_root,
                worktree_root=worktree_root,
                operation_id="op-12345",
                input_sha="deadbeef" * 5,
            )
            assert wt_path == worktree_root / "semantic-fix-op-12345"
            mock_git.assert_called_once_with(
                [
                    "worktree",
                    "add",
                    "--detach",
                    str(wt_path),
                    "deadbeef" * 5,
                ],
                cwd=repo_root,
                check=True,
            )

    def test_cleanup_semantic_fix_worktree_success(self, tmp_path: Path) -> None:
        wt_path = tmp_path / "worktrees" / "semantic-fix-op-12345"
        repo_root = tmp_path / "repo"

        mock_eval = MagicMock(return_value=WorktreeRemovalEvaluation(can_remove=True))
        with patch("orchestune.dispatch.local_semantic_fix.run_git") as mock_git:
            mock_git.return_value = MagicMock(returncode=0)
            removed = cleanup_semantic_fix_worktree(
                wt_path, repo_root=repo_root, evaluate_fn=mock_eval
            )
            assert removed is True
            mock_eval.assert_called_once_with(
                worktree_path=wt_path, repo_root=repo_root
            )
            mock_git.assert_called_once_with(
                ["worktree", "remove", str(wt_path)], cwd=repo_root, check=False
            )

    def test_cleanup_semantic_fix_worktree_skips_when_cannot_remove(
        self, tmp_path: Path
    ) -> None:
        wt_path = tmp_path / "worktrees" / "semantic-fix-op-12345"
        repo_root = tmp_path / "repo"

        mock_eval = MagicMock(
            return_value=WorktreeRemovalEvaluation(
                can_remove=False, rejection_reason="dirty_worktree"
            )
        )
        with patch("orchestune.dispatch.local_semantic_fix.run_git") as mock_git:
            removed = cleanup_semantic_fix_worktree(
                wt_path, repo_root=repo_root, evaluate_fn=mock_eval
            )
            assert removed is False
            mock_git.assert_not_called()

    def test_cleanup_skips_when_process_alive(self, tmp_path: Path) -> None:
        wt_path = tmp_path / "worktrees" / "semantic-fix-alive"
        with patch(
            "orchestune.dispatch.local_semantic_fix.is_process_alive",
            return_value=True,
        ):
            with patch("orchestune.dispatch.local_semantic_fix.run_git") as mock_git:
                removed = cleanup_semantic_fix_worktree(wt_path, pid=9999)
                assert removed is False
                mock_git.assert_not_called()


class TestLocalProcessDispatchTargetLaunchSemanticFix:
    def test_delegates_to_launch_local_semantic_fix(self, tmp_path: Path) -> None:
        target = LocalProcessDispatchTarget(
            log_dir=tmp_path / "logs",
            target_name="claude-cli",
        )
        with patch(
            "orchestune.dispatch.targets.launch_local_semantic_fix",
            return_value=DispatchHandle(pid=1234, target_name="claude-cli"),
        ) as mock_launch:
            handle = target.launch_semantic_fix(
                operation_id="op-1",
                prompt="fix prompt",
                expected_head_sha="a" * 40,
                worktree_root=tmp_path / "worktrees",
                repo_root=tmp_path / "repo",
            )
            assert handle is not None
            assert handle.pid == 1234
            mock_launch.assert_called_once_with(
                target=target,
                operation_id="op-1",
                prompt="fix prompt",
                expected_head_sha="a" * 40,
                worktree_root=tmp_path / "worktrees",
                repo_root=tmp_path / "repo",
            )

    def test_custom_local_cmd_returns_none(self, tmp_path: Path) -> None:
        target = LocalProcessDispatchTarget(
            log_dir=tmp_path / "logs",
            local_cmd="custom runner",
            target_name="claude-cli",
        )
        handle = target.launch_semantic_fix(
            operation_id="op-1",
            prompt="fix prompt",
            expected_head_sha="a" * 40,
        )
        assert handle is None

    def test_start_process_failure_cleans_up_created_worktree(
        self, tmp_path: Path
    ) -> None:
        import pytest

        from orchestune.dispatch.local_semantic_fix import launch_local_semantic_fix

        target = LocalProcessDispatchTarget(
            log_dir=tmp_path / "logs",
            target_name="claude-cli",
            start_process=MagicMock(side_effect=OSError("executable not found")),
        )
        with (
            patch(
                "orchestune.dispatch.local_semantic_fix.create_semantic_fix_worktree",
                return_value=tmp_path / "worktrees" / "semantic-fix-op-err",
            ),
            patch(
                "orchestune.dispatch.local_semantic_fix.cleanup_semantic_fix_worktree"
            ) as mock_cleanup,
        ):
            with pytest.raises(OSError, match="executable not found"):
                launch_local_semantic_fix(
                    target=target,
                    operation_id="op-err",
                    prompt="fix prompt",
                    expected_head_sha="b" * 40,
                    repo_root=tmp_path / "repo",
                    worktree_root=tmp_path / "worktrees",
                )
            mock_cleanup.assert_called_once_with(
                tmp_path / "worktrees" / "semantic-fix-op-err",
                repo_root=tmp_path / "repo",
            )


def _record_start(calls: list[tuple[list[str], Path]]):
    def start(cmd: list[str], *, cwd: Path, log_path: Path) -> DetachedProcess:
        calls.append((list(cmd), Path(cwd)))
        return DetachedProcess(pid=11, log_path=Path(log_path), log_offset=0)

    return start


class TestBuiltinPresetSemanticFixLaunch:
    @pytest.mark.parametrize("target_name", _BUILTIN_CLI_TARGETS)
    def test_omitted_local_cmd_launches_fix_argv(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target_name: str
    ) -> None:
        built = build_dispatch_target(
            TargetBuildConfig(
                target_name,
                None,
                None,
                tmp_path / "logs",
                allow_unsafe_agent_execution=True,
            )
        )
        assert isinstance(built, LocalProcessDispatchTarget)
        target = built
        calls: list[tuple[list[str], Path]] = []
        worktree = tmp_path / "detached"
        monkeypatch.setattr(
            LocalProcessDispatchTarget,
            "start_process",
            property(lambda self: _record_start(calls)),
        )
        monkeypatch.setattr(
            local_semantic_fix,
            "create_semantic_fix_worktree",
            lambda **kwargs: worktree,
        )
        handle = target.launch_semantic_fix(
            operation_id="op-preset",
            prompt="fix prompt",
            expected_head_sha="a" * 40,
            worktree_root=tmp_path / "worktrees",
            repo_root=tmp_path / "repo",
        )
        expected = build_local_semantic_fix_cmd(target_name, prompt="fix prompt")
        assert handle is not None
        assert calls == [(expected, worktree)]
        assert all(_DISPATCH_ISSUE_TEXT not in arg for arg in calls[0][0])

    @pytest.mark.parametrize("target_name", _BUILTIN_CLI_TARGETS)
    def test_user_local_cmd_does_not_start(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target_name: str
    ) -> None:
        built = build_dispatch_target(
            TargetBuildConfig(
                target_name,
                None,
                None,
                tmp_path / "logs",
                local_cmd="custom runner",
                allow_unsafe_agent_execution=True,
            )
        )
        assert isinstance(built, LocalProcessDispatchTarget)
        target = built
        calls: list[tuple[list[str], Path]] = []
        monkeypatch.setattr(
            LocalProcessDispatchTarget,
            "start_process",
            property(lambda self: _record_start(calls)),
        )
        handle = target.launch_semantic_fix(
            operation_id="op-custom",
            prompt="fix prompt",
            expected_head_sha="c" * 40,
        )
        assert handle is None
        assert calls == []

    def test_none_reviewer_preset_template_launches(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target = LocalProcessDispatchTarget(
            log_dir=tmp_path / "logs",
            target_name="claude-cli",
            reviewer_bot=None,
            local_cmd=_default_local_cmd_template("claude-cli", None),
        )
        calls: list[tuple[list[str], Path]] = []
        worktree = tmp_path / "detached"
        monkeypatch.setattr(
            LocalProcessDispatchTarget,
            "start_process",
            property(lambda self: _record_start(calls)),
        )
        monkeypatch.setattr(
            local_semantic_fix,
            "create_semantic_fix_worktree",
            lambda **kwargs: worktree,
        )
        handle = target.launch_semantic_fix(
            operation_id="op-none-reviewer",
            prompt="fix prompt",
            expected_head_sha="d" * 40,
            repo_root=tmp_path / "repo",
            worktree_root=tmp_path / "worktrees",
        )
        expected = build_local_semantic_fix_cmd("claude-cli", prompt="fix prompt")
        assert handle is not None
        assert calls == [(expected, worktree)]

    def test_other_reviewer_template_returns_none(self, tmp_path: Path) -> None:
        target = LocalProcessDispatchTarget(
            log_dir=tmp_path / "logs",
            target_name="claude-cli",
            reviewer_bot="claude",
            local_cmd=_default_local_cmd_template("claude-cli", None),
        )
        handle = target.launch_semantic_fix(
            operation_id="op-mismatch",
            prompt="fix prompt",
            expected_head_sha="e" * 40,
        )
        assert handle is None

    def test_preset_start_failure_cleans_up_worktree(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        built = build_dispatch_target(
            TargetBuildConfig(
                "claude-cli",
                None,
                None,
                tmp_path / "logs",
                allow_unsafe_agent_execution=True,
            )
        )
        assert isinstance(built, LocalProcessDispatchTarget)
        target = built
        worktree = tmp_path / "worktrees" / "semantic-fix-op-preset-err"

        def fail_start(cmd: list[str], *, cwd: Path, log_path: Path) -> DetachedProcess:
            raise OSError("executable not found")

        monkeypatch.setattr(
            LocalProcessDispatchTarget,
            "start_process",
            property(lambda self: fail_start),
        )
        monkeypatch.setattr(
            local_semantic_fix,
            "create_semantic_fix_worktree",
            lambda **kwargs: worktree,
        )
        cleanup = MagicMock()
        monkeypatch.setattr(
            local_semantic_fix,
            "cleanup_semantic_fix_worktree",
            cleanup,
        )
        with pytest.raises(OSError, match="executable not found"):
            launch_local_semantic_fix(
                target=target,
                operation_id="op-preset-err",
                prompt="fix prompt",
                expected_head_sha="b" * 40,
                repo_root=tmp_path / "repo",
                worktree_root=tmp_path / "worktrees",
            )
        cleanup.assert_called_once_with(worktree, repo_root=tmp_path / "repo")


class TestLocalFixRunRecordsAndExitVerification:
    def test_launch_writes_atomic_record_and_issues_unique_handle(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from orchestune.dispatch.local_semantic_fix import (
            LOCAL_FIX_HANDLE_PREFIX,
            local_fix_record_path,
            parse_local_fix_launch_id,
            verify_local_fix_exit,
        )

        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        worktree = tmp_path / "worktrees" / "semantic-fix-op-rec"
        worktree.mkdir(parents=True)
        calls: list[tuple[list[str], Path]] = []
        target = LocalProcessDispatchTarget(
            log_dir=tmp_path / "logs",
            target_name="codex-cli",
            start_process=_record_start(calls),
        )
        monkeypatch.setattr(
            local_semantic_fix,
            "create_semantic_fix_worktree",
            lambda **kwargs: worktree,
        )

        handle = launch_local_semantic_fix(
            target=target,
            operation_id="op-rec",
            prompt="fix prompt",
            expected_head_sha="a" * 40,
            repo_root=repo_root,
            worktree_root=tmp_path / "worktrees",
            parent_issue_number=2542,
            pr_number=2637,
            attempt_id="attempt-2637",
        )
        assert handle is not None
        assert handle.external_id is not None
        assert handle.external_id.startswith(LOCAL_FIX_HANDLE_PREFIX)
        launch_id = parse_local_fix_launch_id(handle.external_id)
        assert launch_id is not None
        rec_path = local_fix_record_path(repo_root, launch_id)
        assert rec_path.exists()
        assert not rec_path.is_relative_to(worktree)

        verification = verify_local_fix_exit(
            repo_root,
            provider_handle=handle.external_id,
            operation_id="op-rec",
            input_sha="a" * 40,
            parent_issue_number=2542,
            pr_number=2637,
            attempt_id="attempt-2637",
        )
        assert verification.confirmed_stopped is False
        assert verification.reason == "still_running"

    @pytest.mark.skipif(
        os.name != "posix", reason="POSIX process-group exit confirmation only"
    )
    def test_supervise_local_fix_records_exit_and_confirms_gone(
        self, tmp_path: Path
    ) -> None:
        import sys

        from orchestune.dispatch.local_semantic_fix import (
            _supervise_local_fix,
            make_local_fix_handle,
            verify_local_fix_exit,
            write_local_fix_launch_record,
        )

        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        wt = tmp_path / "wt"
        wt.mkdir()
        log_path = tmp_path / "fix.log"
        launch_id = "0123456789abcdef0123456789abcdef"
        rec_path = write_local_fix_launch_record(
            repo_root,
            launch_id=launch_id,
            operation_id="op-sup",
            input_sha="b" * 40,
            parent_issue_number=2542,
            pr_number=2637,
            attempt_id="attempt-sup",
        )

        rc = _supervise_local_fix(
            rec_path,
            [sys.executable, "-c", "print('done')"],
            cwd=wt,
            log_path=log_path,
        )
        assert rc == 0

        verification = verify_local_fix_exit(
            repo_root,
            provider_handle=make_local_fix_handle(launch_id),
            operation_id="op-sup",
            input_sha="b" * 40,
            parent_issue_number=2542,
            pr_number=2637,
            attempt_id="attempt-sup",
        )
        assert verification.confirmed_stopped is True
        assert verification.reason == "exit_confirmed"
        assert verification.returncode == 0
        assert verification.launch_id == launch_id
        assert verification.exited_at is not None

    @pytest.mark.parametrize(
        ("mutate", "expected_reason"),
        [
            ("missing", "record_missing"),
            ("host", "host_mismatch"),
            ("repo_root", "binding_mismatch"),
            ("parent_issue_number", "binding_mismatch"),
            ("pr_number", "binding_mismatch"),
            ("attempt_id", "binding_mismatch"),
            ("operation_id", "binding_mismatch"),
            ("input_sha", "binding_mismatch"),
            ("tamper_no_digest", "record_invalid"),
            ("still_running", "still_running"),
            ("descendants_alive", "descendants_unconfirmed"),
            ("corrupt_json", "record_invalid"),
            ("bad_handle", "missing_launch_id"),
        ],
    )
    def test_verify_local_fix_exit_rejects_untrusted_records(
        self, tmp_path: Path, mutate: str, expected_reason: str
    ) -> None:
        import json

        from orchestune.dispatch.local_semantic_fix import (
            _write_signed_record,
            local_fix_record_path,
            make_local_fix_handle,
            verify_local_fix_exit,
            write_local_fix_launch_record,
        )

        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        launch_id = "abcdef0123456789abcdef0123456789"
        rec_path = write_local_fix_launch_record(
            repo_root,
            launch_id=launch_id,
            operation_id="op-v",
            input_sha="c" * 40,
            parent_issue_number=2542,
            pr_number=2637,
            attempt_id="attempt-v",
        )
        data = json.loads(rec_path.read_text(encoding="utf-8"))
        data["status"] = "exited"
        data["returncode"] = 1
        data["exited_at"] = "2026-12-23T00:00:00Z"
        data["descendants_confirmed_gone"] = True
        _write_signed_record(rec_path, data)

        handle = make_local_fix_handle(launch_id)
        if mutate == "missing":
            rec_path.unlink()
        elif mutate == "host":
            data["host"] = "other-host"
            _write_signed_record(rec_path, data)
        elif mutate == "repo_root":
            data["repo_root"] = str(tmp_path / "other-repo")
            _write_signed_record(rec_path, data)
        elif mutate == "parent_issue_number":
            data["parent_issue_number"] = 9999
            _write_signed_record(rec_path, data)
        elif mutate == "pr_number":
            data["pr_number"] = 9999
            _write_signed_record(rec_path, data)
        elif mutate == "attempt_id":
            data["attempt_id"] = "other-attempt"
            _write_signed_record(rec_path, data)
        elif mutate == "operation_id":
            data["operation_id"] = "other-op"
            _write_signed_record(rec_path, data)
        elif mutate == "input_sha":
            data["input_sha"] = "d" * 40
            _write_signed_record(rec_path, data)
        elif mutate == "tamper_no_digest":
            data["returncode"] = 0
            rec_path.write_text(json.dumps(data), encoding="utf-8")
        elif mutate == "still_running":
            data["status"] = "running"
            _write_signed_record(rec_path, data)
        elif mutate == "descendants_alive":
            data["descendants_confirmed_gone"] = False
            _write_signed_record(rec_path, data)
        elif mutate == "corrupt_json":
            rec_path.write_text("{not-json", encoding="utf-8")
        elif mutate == "bad_handle":
            handle = "12345"

        result = verify_local_fix_exit(
            repo_root,
            provider_handle=handle,
            operation_id="op-v",
            input_sha="c" * 40,
            parent_issue_number=2542,
            pr_number=2637,
            attempt_id="attempt-v",
        )
        assert result.confirmed_stopped is False
        assert result.reason == expected_reason
        assert local_fix_record_path(repo_root, launch_id) == rec_path

    def test_verify_rejects_symlink_record(self, tmp_path: Path) -> None:
        from orchestune.dispatch.local_semantic_fix import (
            local_fix_record_path,
            make_local_fix_handle,
            verify_local_fix_exit,
            write_local_fix_launch_record,
        )

        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        launch_id = "11111111222222223333333344444444"
        rec_path = write_local_fix_launch_record(
            repo_root,
            launch_id=launch_id,
            operation_id="op-sym",
            input_sha="e" * 40,
            parent_issue_number=2542,
            pr_number=2637,
            attempt_id="attempt-sym",
        )
        real_copy = tmp_path / "real.json"
        real_copy.write_text(rec_path.read_text(encoding="utf-8"), encoding="utf-8")
        rec_path.unlink()
        rec_path.symlink_to(real_copy)

        result = verify_local_fix_exit(
            repo_root,
            provider_handle=make_local_fix_handle(launch_id),
            operation_id="op-sym",
            input_sha="e" * 40,
            parent_issue_number=2542,
            pr_number=2637,
            attempt_id="attempt-sym",
        )
        assert result.confirmed_stopped is False
        assert result.reason == "record_invalid"
        assert local_fix_record_path(repo_root, launch_id) == rec_path

    @pytest.mark.skipif(
        os.name != "posix", reason="POSIX process-group exit confirmation only"
    )
    def test_supervisor_bootstrap_loads_dispatcher_not_worker_cwd(
        self, tmp_path: Path
    ) -> None:
        import subprocess
        import sys

        from orchestune.dispatch.local_semantic_fix import (
            _supervisor_argv,
            make_local_fix_handle,
            verify_local_fix_exit,
            write_local_fix_launch_record,
        )

        # Put a decoy orchestune package in worker cwd that would fail if imported
        worker_wt = tmp_path / "worker-wt"
        decoy_pkg = worker_wt / "orchestune" / "dispatch"
        decoy_pkg.mkdir(parents=True)
        (worker_wt / "orchestune" / "__init__.py").write_text("", encoding="utf-8")
        (decoy_pkg / "__init__.py").write_text("", encoding="utf-8")
        (decoy_pkg / "local_semantic_fix.py").write_text(
            "raise RuntimeError('wrong import path')\n", encoding="utf-8"
        )
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        launch_id = "99998888777766665555444433332222"
        rec_path = write_local_fix_launch_record(
            repo_root,
            launch_id=launch_id,
            operation_id="op-iso",
            input_sha="f" * 40,
            parent_issue_number=2542,
            pr_number=2637,
            attempt_id="attempt-iso",
        )
        argv = _supervisor_argv(
            rec_path,
            worker_wt,
            tmp_path / "fix.log",
            [sys.executable, "-c", "print('ok')"],
        )
        proc = subprocess.run(argv, cwd=worker_wt, check=False, capture_output=True)
        assert proc.returncode == 0, proc.stderr.decode(errors="replace")
        verified = verify_local_fix_exit(
            repo_root,
            provider_handle=make_local_fix_handle(launch_id),
            operation_id="op-iso",
            input_sha="f" * 40,
            parent_issue_number=2542,
            pr_number=2637,
            attempt_id="attempt-iso",
        )
        assert verified.confirmed_stopped is True

    @pytest.mark.skipif(
        os.name != "posix", reason="POSIX process-group exit confirmation only"
    )
    def test_supervise_waits_for_descendant_beyond_fast_grace_period(
        self, tmp_path: Path
    ) -> None:
        import json
        import sys

        from orchestune.dispatch.local_semantic_fix import (
            _supervise_local_fix,
            make_local_fix_handle,
            verify_local_fix_exit,
            write_local_fix_launch_record,
        )

        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        wt = tmp_path / "wt"
        wt.mkdir()
        launch_id = "1234567890abcdef1234567890abcdef"
        rec_path = write_local_fix_launch_record(
            repo_root,
            launch_id=launch_id,
            operation_id="op-desc",
            input_sha="a" * 40,
            parent_issue_number=2542,
            pr_number=2637,
            attempt_id="attempt-desc",
        )
        # Main exits immediately; descendant sleeps 1.3s (> 1.0s fast grace period)
        cmd = [
            sys.executable,
            "-c",
            "import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(1.3)'])",
        ]
        rc = _supervise_local_fix(rec_path, cmd, cwd=wt, log_path=tmp_path / "desc.log")
        assert rc == 0
        raw = json.loads(rec_path.read_text(encoding="utf-8"))
        assert raw["descendants_confirmed_gone"] is True
        verified = verify_local_fix_exit(
            repo_root,
            provider_handle=make_local_fix_handle(launch_id),
            operation_id="op-desc",
            input_sha="a" * 40,
            parent_issue_number=2542,
            pr_number=2637,
            attempt_id="attempt-desc",
        )
        assert verified.confirmed_stopped is True

    @pytest.mark.skipif(
        os.name != "posix", reason="POSIX process-group exit confirmation only"
    )
    def test_is_process_group_alive_excludes_zombies_via_posix_group(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from orchestune.dispatch.local_semantic_fix import _is_process_group_alive
        from orchestune.infra import managed_process_posix

        monkeypatch.setattr(managed_process_posix.os, "killpg", lambda _p, _s: None)
        monkeypatch.setattr(
            managed_process_posix, "_linux_live_members", lambda _p: False
        )
        assert _is_process_group_alive(4242) is False
        monkeypatch.setattr(
            managed_process_posix, "_linux_live_members", lambda _p: True
        )
        assert _is_process_group_alive(4242) is True
