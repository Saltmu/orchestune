"""Tests for fail-fast git commit identity validation (#2576)."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from orchestune.infra.git_cli import GitResult
from orchestune.local import cli as local_cli
from orchestune.local.contracts import TrialError, TrialWorkspace, state_plan_digest
from orchestune.local.models import (
    AgentInfo,
    AttemptKind,
    TrialPhase,
)
from orchestune.local.service import (
    ResumeRequest,
    StartRequest,
    TrialDependencies,
    inspect_trial,
    resume_trial,
    start_trial,
)
from orchestune.local.workspace import LocalTrialWorkspace
from tests.test_local_service import (
    FakeAgentRunner,
    FakeProcessRunner,
    FakeStore,
    FakeWorkspace,
)

_FAKE_AGENT_SCRIPT = """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

if "--version" in sys.argv:
    print("codex 1.0.0")
    sys.exit(0)

output_file = None
for i, arg in enumerate(sys.argv):
    if arg == "--output-last-message" and i + 1 < len(sys.argv):
        output_file = sys.argv[i + 1]

artifact_dir = Path(output_file).parent if output_file else Path.cwd()
context_file = artifact_dir / "context.json"
ctx = json.loads(context_file.read_text(encoding="utf-8")) if context_file.exists() else {}
kind = ctx.get("kind", "plan")
ci_cmd = json.loads(os.environ["FAKE_CODEX_CI_CMD"])

if kind == "plan":
    payload = {
        "plan": {
            "goal": "Identity test goal",
            "acceptance_criteria": ["ok"],
            "write_paths": ["sample.txt"],
            "discipline_paths": [],
            "discipline_notes": [],
            "ci_argv": ci_cmd,
            "discipline_status": "compatible",
        }
    }
elif kind in ("implement", "fix"):
    Path("sample.txt").write_text("updated\\n", encoding="utf-8")
    payload = {"summary": "done", "responses": []}
else:
    payload = {"verdict": "approved", "findings": []}

envelope = {
    "schema_version": 1,
    "trial_id": ctx.get("trial_id", "0" * 32),
    "attempt_id": ctx.get("attempt_id", "0" * 32),
    "kind": kind,
    "input_head_sha": ctx.get("input_head_sha", "a" * 40),
    "plan_digest": ctx.get("plan_digest"),
    "payload": payload,
}
Path(output_file).write_text(json.dumps(envelope), encoding="utf-8")
"""


def _isolated_git_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_", "GIT_CONFIG_"))
        and k not in ("EMAIL", "HOME", "XDG_CONFIG_HOME")
    }
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    home.mkdir(parents=True, exist_ok=True)
    xdg.mkdir(parents=True, exist_ok=True)
    env["HOME"] = str(home)
    env["XDG_CONFIG_HOME"] = str(xdg)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = str(tmp_path / "empty_gitconfig")
    env.update(extra)
    return env


def _git(
    args: list[str], cwd: Path, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )


def _init_repo_without_identity(repo: Path, env: dict[str, str]) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(["init", "-b", "main"], cwd=repo, env=env)
    (repo / "sample.txt").write_text("hello\n", encoding="utf-8")
    (repo / "test.py").write_text("print('ok')\n", encoding="utf-8")
    _git(["add", "sample.txt", "test.py"], cwd=repo, env=env)
    commit_env = {
        **env,
        "GIT_AUTHOR_NAME": "Init",
        "GIT_AUTHOR_EMAIL": "init@example.com",
        "GIT_COMMITTER_NAME": "Init",
        "GIT_COMMITTER_EMAIL": "init@example.com",
    }
    _git(["commit", "-m", "init"], cwd=repo, env=commit_env)


def _make_git_runner(mapping: dict[str, GitResult | Exception]):
    def _runner(
        cmd: list[str], cwd: str | None = None, check: bool = True
    ) -> GitResult:
        key = cmd[1] if len(cmd) >= 2 and cmd[0] == "config" else ""
        val = mapping[key]
        if isinstance(val, Exception):
            raise val
        return val

    return _runner


class TestVerifyCommitIdentity:
    def test_protocol_includes_method(self) -> None:
        ws = LocalTrialWorkspace()
        assert isinstance(ws, TrialWorkspace)
        assert callable(ws.verify_commit_identity)

    @pytest.mark.parametrize(
        ("name_res", "email_res", "expected_missing", "absent_key"),
        [
            (
                GitResult(1, "", ""),
                GitResult(1, "", ""),
                ("user.name", "user.email"),
                None,
            ),
            (
                GitResult(0, "Alice\n", ""),
                GitResult(1, "", ""),
                ("user.email",),
                "user.name",
            ),
            (
                GitResult(1, "", ""),
                GitResult(0, "alice@example.com\n", ""),
                ("user.name",),
                "user.email",
            ),
            (
                GitResult(0, "\n", ""),
                GitResult(0, "alice@example.com\n", ""),
                ("user.name",),
                "user.email",
            ),
            (
                GitResult(0, "   \t\n", ""),
                GitResult(0, "   \n", ""),
                ("user.name", "user.email"),
                None,
            ),
        ],
    )
    def test_missing_or_blank_rejected_without_leaking_values(
        self,
        name_res: GitResult,
        email_res: GitResult,
        expected_missing: tuple[str, ...],
        absent_key: str | None,
    ) -> None:
        ws = LocalTrialWorkspace(
            runner=_make_git_runner({"user.name": name_res, "user.email": email_res})
        )
        with pytest.raises(TrialError) as exc:
            ws.verify_commit_identity("/tmp/my repo")
        assert exc.value.code == "commit_identity_missing"
        msg = exc.value.message
        assert msg.startswith("git user.name and user.email must be configured.")
        assert f"Missing: {', '.join(expected_missing)}." in msg
        assert "--local" in msg
        assert "Then retry the operation." in msg
        assert "Alice" not in msg
        assert "alice@example.com" not in msg
        if absent_key is not None:
            assert (
                f"config --local {absent_key} " in msg
                if absent_key in expected_missing
                else f"config --local {absent_key} " not in msg
            )

    @pytest.mark.parametrize("code", [2, 128])
    def test_abnormal_exit_code_rejected_even_with_stdout(self, code: int) -> None:
        ws = LocalTrialWorkspace(
            runner=_make_git_runner(
                {
                    "user.name": GitResult(code, "Alice\n", "fatal: bad config"),
                    "user.email": GitResult(0, "alice@example.com\n", ""),
                }
            )
        )
        with pytest.raises(TrialError) as exc:
            ws.verify_commit_identity("/tmp/repo")
        assert exc.value.code == "repository_invalid"

    def test_runner_exception_rejected(self) -> None:
        ws = LocalTrialWorkspace(
            runner=_make_git_runner(
                {
                    "user.name": RuntimeError("git boom"),
                    "user.email": GitResult(0, "alice@example.com\n", ""),
                }
            )
        )
        with pytest.raises(TrialError) as exc:
            ws.verify_commit_identity("/tmp/repo")
        assert exc.value.code == "repository_invalid"

    def test_message_quotes_special_paths_and_sanitizes_control_chars(self) -> None:
        ws = LocalTrialWorkspace(
            runner=_make_git_runner(
                {"user.name": GitResult(1, "", ""), "user.email": GitResult(1, "", "")}
            )
        )
        special_path = "/path/to/my 'quoted' repo"
        with pytest.raises(TrialError) as exc:
            ws.verify_commit_identity(special_path)
        assert "git -C " in exc.value.message
        assert "config --local user.name" in exc.value.message
        if os.name != "nt":
            assert shlex.quote(special_path) in exc.value.message

        ctrl_path = "/path/with\nnewline\rrepo"
        with pytest.raises(TrialError) as exc2:
            ws.verify_commit_identity(ctrl_path)
        assert "\nnewline" not in exc2.value.message
        assert "<repo>" in exc2.value.message

    @pytest.mark.integration
    def test_real_git_scope_matrix(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        base_env = _isolated_git_env(tmp_path)
        global_cfg = tmp_path / "global.gitconfig"
        system_cfg = tmp_path / "system.gitconfig"
        global_cfg.write_text("", encoding="utf-8")
        system_cfg.write_text("", encoding="utf-8")
        repo = tmp_path / "repo"
        _init_repo_without_identity(repo, base_env)

        monkeypatch.setenv("HOME", base_env["HOME"])
        monkeypatch.setenv("XDG_CONFIG_HOME", base_env["XDG_CONFIG_HOME"])
        monkeypatch.delenv("GIT_CONFIG_NOSYSTEM", raising=False)
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_cfg))
        monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(system_cfg))
        for k in (
            "GIT_AUTHOR_NAME",
            "GIT_AUTHOR_EMAIL",
            "GIT_COMMITTER_NAME",
            "GIT_COMMITTER_EMAIL",
            "EMAIL",
        ):
            monkeypatch.delenv(k, raising=False)

        ws = LocalTrialWorkspace()

        # Env vars only -> rejected
        monkeypatch.setenv("GIT_AUTHOR_NAME", "Env")
        monkeypatch.setenv("GIT_AUTHOR_EMAIL", "env@example.com")
        monkeypatch.setenv("GIT_COMMITTER_NAME", "Env")
        monkeypatch.setenv("GIT_COMMITTER_EMAIL", "env@example.com")
        monkeypatch.setenv("EMAIL", "env@example.com")
        with pytest.raises(TrialError) as exc:
            ws.verify_commit_identity(str(repo))
        assert exc.value.code == "commit_identity_missing"

        # Mixed system + global -> allowed
        env = _isolated_git_env(
            tmp_path,
            GIT_CONFIG_GLOBAL=str(global_cfg),
            GIT_CONFIG_SYSTEM=str(system_cfg),
        )
        _git(
            ["config", "--file", str(system_cfg), "user.name", "Sys"], cwd=repo, env=env
        )
        _git(
            ["config", "--file", str(global_cfg), "user.email", "g@example.com"],
            cwd=repo,
            env=env,
        )
        ws.verify_commit_identity(str(repo))

        # Global valid overridden by repo-local empty -> rejected
        _git(["config", "--local", "user.email", ""], cwd=repo, env=env)
        with pytest.raises(TrialError) as exc2:
            ws.verify_commit_identity(str(repo))
        assert exc2.value.code == "commit_identity_missing"


class TestStartTrialIdentityGate:
    def _make_deps(
        self, tmp_path: Path, ws: FakeWorkspace
    ) -> tuple[TrialDependencies, FakeStore, FakeAgentRunner]:
        store = FakeStore()
        agent = AgentInfo(name="codex", executable="codex", version="1.0.0")
        agents = FakeAgentRunner(agent, ws=ws)
        deps = TrialDependencies(
            store=store,
            workspace=ws,
            agents=agents,
            process_runner=FakeProcessRunner(),
            clock=lambda: "2026-01-01T00:00:00Z",
            new_id=lambda: "1" * 32,
            controller_alive=lambda pid: True,
        )
        return deps, store, agents

    def test_start_trial_fails_before_lock_storage_prepare_and_agent(
        self, tmp_path: Path
    ) -> None:
        ws = FakeWorkspace(tmp_path)
        ws.identity_error = TrialError("commit_identity_missing", "missing")
        deps, store, agents = self._make_deps(tmp_path, ws)
        ws.ensure_storage_ignored = MagicMock()  # type: ignore[method-assign]
        ws.prepare = MagicMock()  # type: ignore[method-assign]
        store.lock = MagicMock()  # type: ignore[method-assign]
        store.save = MagicMock()  # type: ignore[method-assign]
        store.record_attempt = MagicMock()  # type: ignore[method-assign]
        agents.run = MagicMock()  # type: ignore[method-assign]

        req = StartRequest(
            repo=str(tmp_path), request_text="do work", agent_name="codex"
        )
        with pytest.raises(TrialError) as exc:
            start_trial(req, deps)

        assert exc.value.code == "commit_identity_missing"
        assert ws.verified_identity_cwds == [str(tmp_path)]
        store.lock.assert_not_called()
        ws.ensure_storage_ignored.assert_not_called()
        store.save.assert_not_called()
        ws.prepare.assert_not_called()
        agents.run.assert_not_called()
        store.record_attempt.assert_not_called()

    def test_existing_trial_status_not_blocked_by_missing_identity(
        self, tmp_path: Path
    ) -> None:
        ws = FakeWorkspace(tmp_path)
        deps, _store, _agents = self._make_deps(tmp_path, ws)
        view = start_trial(
            StartRequest(
                repo=str(tmp_path), request_text="do work", agent_name="codex"
            ),
            deps,
        )
        ws.identity_error = TrialError("commit_identity_missing", "missing")
        assert view.state is not None
        status_view = inspect_trial(view.state.trial_id, deps)
        assert status_view.state is not None
        assert status_view.state.trial_id == view.state.trial_id


class TestReconciliationPreservesApprovalOnIdentityFailure:
    def test_stage_commit_identity_missing_preserves_approval_and_resumes(
        self, tmp_path: Path
    ) -> None:
        ws = FakeWorkspace(tmp_path)
        store = FakeStore()
        agent = AgentInfo(name="codex", executable="codex", version="1.0.0")
        runner = FakeAgentRunner(agent, ws=ws)

        deps = TrialDependencies(
            store=store,
            workspace=ws,
            agents=runner,
            process_runner=FakeProcessRunner(),
            clock=lambda: "2026-01-01T00:00:00Z",
            new_id=lambda: "2" * 32,
            controller_alive=lambda pid: True,
        )
        started = start_trial(
            StartRequest(
                repo=str(tmp_path), request_text="do work", agent_name="codex"
            ),
            deps,
        )
        assert started.state is not None
        trial_id = started.state.trial_id
        state = store.load(trial_id)
        digest = state_plan_digest(state)

        orig_stage = ws.stage_commit

        def _fail_identity(s):
            raise TrialError("commit_identity_missing", "missing")

        ws.stage_commit = _fail_identity  # type: ignore[method-assign]
        with pytest.raises(TrialError) as exc:
            resume_trial(
                ResumeRequest(trial_id=trial_id, approve_plan=digest),
                deps,
            )
        assert exc.value.code == "commit_identity_missing"

        mid = store.load(trial_id)
        assert mid.approved_plan_digest == digest
        assert mid.pending_attempt is not None
        assert mid.pending_git is None

        ws.stage_commit = orig_stage  # type: ignore[method-assign]
        resumed = resume_trial(ResumeRequest(trial_id=trial_id), deps)
        assert runner.call_history.count(str(AttemptKind.IMPLEMENT)) == 1
        assert resumed.state is not None
        assert resumed.state.trial_id == trial_id


class TestCliAndE2EIdentityError:
    def test_cli_json_and_text_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        err = TrialError(
            "commit_identity_missing",
            "git user.name and user.email must be configured.\n"
            "Missing: user.name, user.email.\n"
            "Configure the repository with your own name and email:\n"
            f"  git -C {shlex.quote(str(tmp_path))} config --local user.name 'Your Name'\n"
            f"  git -C {shlex.quote(str(tmp_path))} config --local user.email 'you@example.com'\n"
            "Then retry the operation.",
        )
        fake_deps = TrialDependencies(
            store=FakeStore(),
            workspace=FakeWorkspace(tmp_path),
            agents=FakeAgentRunner(
                AgentInfo(name="codex", executable="codex", version="1.0.0")
            ),
            process_runner=FakeProcessRunner(),
            clock=lambda: "2026-01-01T00:00:00Z",
            new_id=lambda: "3" * 32,
            controller_alive=lambda pid: True,
        )
        with (
            patch.object(local_cli, "make_dependencies", return_value=fake_deps),
            patch.object(local_cli, "start_trial", side_effect=err),
        ):
            rc = local_cli.main(
                [
                    "start",
                    "--request",
                    "do work",
                    "--repo",
                    str(tmp_path),
                    "--agent",
                    "codex",
                    "--json",
                ]
            )
        assert rc == 1
        data = json.loads(capsys.readouterr().out)
        assert data["ok"] is False
        assert data["error_code"] == "commit_identity_missing"
        assert "config --local user.name" in data["error_message"]

        with (
            patch.object(local_cli, "make_dependencies", return_value=fake_deps),
            patch.object(local_cli, "start_trial", side_effect=err),
        ):
            rc2 = local_cli.main(
                [
                    "start",
                    "--request",
                    "do work",
                    "--repo",
                    str(tmp_path),
                    "--agent",
                    "codex",
                ]
            )
        assert rc2 == 1
        stderr = capsys.readouterr().err
        assert "commit_identity_missing" in stderr
        assert "config --local user.email" in stderr

    @pytest.mark.integration
    def test_e2e_start_rejects_missing_identity_then_succeeds(
        self, tmp_path: Path
    ) -> None:
        env = _isolated_git_env(tmp_path)
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        codex = bin_dir / "codex"
        codex.write_text(_FAKE_AGENT_SCRIPT, encoding="utf-8")
        codex.chmod(0o755)
        if sys.platform == "win32":
            (bin_dir / "codex.cmd").write_text(
                f'@"{sys.executable}" "{codex}" %*\n', encoding="utf-8"
            )
        ci_cmd_str = shlex.join([Path(sys.executable).as_posix(), "test.py"])
        env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
        env["FAKE_CODEX_CI_CMD"] = json.dumps(
            [Path(sys.executable).as_posix(), "test.py"]
        )

        repo = tmp_path / "my repo"
        _init_repo_without_identity(repo, env)

        res = subprocess.run(
            [
                sys.executable,
                "-m",
                "orchestune.cli",
                "local",
                "start",
                "--request",
                "update sample",
                "--repo",
                str(repo),
                "--agent",
                "codex",
                "--ci-command",
                ci_cmd_str,
                "--json",
            ],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert res.returncode == 1
        payload = json.loads(res.stdout)
        assert payload["error_code"] == "commit_identity_missing"
        assert not (repo / ".orchestune" / "local" / "jobs").exists()

        _git(["config", "--local", "user.name", "Tester"], cwd=repo, env=env)
        _git(
            ["config", "--local", "user.email", "tester@example.com"], cwd=repo, env=env
        )

        res_ok = subprocess.run(
            [
                sys.executable,
                "-m",
                "orchestune.cli",
                "local",
                "start",
                "--request",
                "update sample",
                "--repo",
                str(repo),
                "--agent",
                "codex",
                "--ci-command",
                ci_cmd_str,
                "--json",
            ],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert res_ok.returncode == 0, res_ok.stderr + res_ok.stdout
        ok_payload = json.loads(res_ok.stdout)
        assert ok_payload["phase"] == TrialPhase.PLANNED.value
