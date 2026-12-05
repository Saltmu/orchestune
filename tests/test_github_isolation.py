"""Regression tests for process-wide GitHub access isolation."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import urllib.request
from http.client import HTTPConnection, HTTPSConnection
from pathlib import Path
from typing import Any

import pytest

from orchestune.forge import GitHubForge, LabelSpec
from tests.github_isolation import (
    GitHubAccessBlocked,
    GitHubAccessMonitor,
    _is_github_host,
    _shell_contains_absolute_gh,
)

pytestmark = pytest.mark.integration

_ORIGINAL_POPEN = subprocess.Popen


@pytest.mark.uses_real_forge
@pytest.mark.parametrize("operation", ["run", "stdin", "auth", "labels"])
def test_real_forge_construction_cannot_communicate_with_github(
    github_access_isolation: GitHubAccessMonitor, operation: str
) -> None:
    github_access_isolation.expect("cli")
    forge = GitHubForge()

    with pytest.raises(GitHubAccessBlocked, match="blocked unmocked GitHub"):
        if operation == "run":
            forge._run(["gh", "api", "/user"])
        elif operation == "stdin":
            forge._run(
                ["gh", "api", "/repos/owner/repo/issues", "--method", "POST"],
                input_text='{"title":"test"}',
            )
        elif operation == "auth":
            forge.check_auth()
        else:
            forge.ensure_labels((LabelSpec("risk:flagged", "E11D21", "risky"),))


def test_popen_executable_override_cannot_launch_absolute_gh(
    github_access_isolation: GitHubAccessMonitor,
) -> None:
    github_access_isolation.expect("cli")
    gh_path = Path(os.sep) / "missing" / ("gh.exe" if os.name == "nt" else "gh")

    with pytest.raises(GitHubAccessBlocked, match="blocked unmocked GitHub"):
        subprocess.Popen([sys.executable, "-c", "pass"], executable=str(gh_path))


def test_popen_guard_preserves_the_popen_class_contract() -> None:
    assert isinstance(subprocess.Popen, type)
    assert issubclass(subprocess.Popen, _ORIGINAL_POPEN)

    process = subprocess.Popen([sys.executable, "-c", "pass"])

    assert isinstance(process, subprocess.Popen)
    assert isinstance(process, _ORIGINAL_POPEN)
    assert process.wait(timeout=10) == 0


def test_non_shell_argument_with_absolute_gh_path_is_not_a_cli_launch() -> None:
    gh_path = Path(os.sep) / "missing" / ("gh.exe" if os.name == "nt" else "gh")

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; print(sys.argv[1])",
            str(gh_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.strip() == str(gh_path)


def test_shell_cannot_launch_absolute_gh(
    github_access_isolation: GitHubAccessMonitor,
) -> None:
    github_access_isolation.expect("cli")
    gh_path = Path(os.sep) / "missing" / ("gh.exe" if os.name == "nt" else "gh")
    command = f'"{gh_path}" api /user'

    with pytest.raises(GitHubAccessBlocked, match="blocked unmocked GitHub"):
        subprocess.Popen(command, shell=True)


def test_shell_list_cannot_launch_absolute_gh(
    github_access_isolation: GitHubAccessMonitor,
) -> None:
    github_access_isolation.expect("cli")
    gh_path = Path(os.sep) / "missing" / ("gh.exe" if os.name == "nt" else "gh")
    if os.name == "nt":
        command = ["cmd.exe", "/c", f'"{gh_path}" api /user']
    else:
        command = ["sh", "-c", f"{gh_path} api /user"]

    with pytest.raises(GitHubAccessBlocked, match="blocked unmocked GitHub"):
        subprocess.Popen(command)


def test_shell_true_sequence_scans_command_position_for_absolute_gh(
    github_access_isolation: GitHubAccessMonitor,
) -> None:
    github_access_isolation.expect("cli")
    gh_path = Path(os.sep) / "missing" / ("gh.exe" if os.name == "nt" else "gh")
    command = f"echo safe; {gh_path} api /user"

    with pytest.raises(GitHubAccessBlocked, match="blocked unmocked GitHub"):
        subprocess.Popen([command], shell=True)


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell sequence semantics")
def test_shell_true_sequence_does_not_scan_extra_arguments_as_commands() -> None:
    gh_path = Path(os.sep) / "missing" / "gh"

    result = subprocess.run(["true", str(gh_path)], shell=True, check=True)

    assert result.returncode == 0


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell command flags")
def test_combined_shell_command_flag_cannot_launch_absolute_gh(
    github_access_isolation: GitHubAccessMonitor,
) -> None:
    github_access_isolation.expect("cli")
    gh_path = Path(os.sep) / "missing" / "gh"

    with pytest.raises(GitHubAccessBlocked, match="blocked unmocked GitHub"):
        subprocess.Popen(["sh", "-ec", f"{gh_path} api /user"])


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell positional arguments")
def test_shell_command_payload_does_not_scan_positional_arguments() -> None:
    gh_path = Path(os.sep) / "missing" / "gh"

    result = subprocess.run(["sh", "-c", "true", str(gh_path)], check=True)

    assert result.returncode == 0


def test_unrecognized_shell_option_does_not_select_a_command_payload() -> None:
    gh_path = Path(os.sep) / "missing" / "gh"

    assert not _shell_contains_absolute_gh(["bash", "-norc", str(gh_path)])


def test_unbalanced_bracket_host_is_not_mistaken_for_a_github_host() -> None:
    assert not _is_github_host("sock[1")


def test_shell_child_uses_the_guarded_path_shim(
    github_access_isolation: GitHubAccessMonitor,
) -> None:
    github_access_isolation.expect("cli")
    if os.name == "nt":
        command = ["cmd.exe", "/c", "gh api /user"]
    else:
        command = ["sh", "-c", "gh api /user"]

    result = subprocess.run(command, capture_output=True, text=True, check=False)

    assert result.returncode == 97
    assert "blocked unmocked GitHub CLI" in result.stderr


def test_shell_child_keeps_the_guarded_shim_with_explicit_environment(
    github_access_isolation: GitHubAccessMonitor,
) -> None:
    github_access_isolation.expect("cli")
    shim_dir = str(github_access_isolation.log_path.parent / "bin")
    path_without_shim = os.pathsep.join(
        part
        for part in os.environ.get("PATH", "").split(os.pathsep)
        if part != shim_dir
    )
    env = {"PATH": path_without_shim, "GH_TOKEN": "test-secret"}
    if os.name == "nt":
        command = ["cmd.exe", "/c", "gh api /user"]
    else:
        command = ["sh", "-c", "gh api /user"]

    result = subprocess.run(command, env=env, capture_output=True, text=True)

    assert result.returncode == 97
    assert "blocked unmocked GitHub CLI" in result.stderr


def test_python_child_inherits_the_process_guard(
    github_access_isolation: GitHubAccessMonitor,
) -> None:
    github_access_isolation.expect("cli")
    gh_path = Path(os.sep) / "missing" / ("gh.exe" if os.name == "nt" else "gh")
    child_code = f"import subprocess; subprocess.run([{str(gh_path)!r}])"

    result = subprocess.run(
        [sys.executable, "-c", child_code], capture_output=True, text=True
    )

    assert result.returncode != 0
    assert "GitHubAccessBlocked" in result.stderr


def test_python_child_with_explicit_environment_keeps_absolute_cli_guard(
    github_access_isolation: GitHubAccessMonitor,
) -> None:
    github_access_isolation.expect("cli")
    gh_path = Path(os.sep) / "missing" / ("gh.exe" if os.name == "nt" else "gh")
    child_code = f"import subprocess; subprocess.run([{str(gh_path)!r}])"
    env = {
        "PATH": os.environ.get("PATH", ""),
        "GH_TOKEN": "test-secret",
        "GH_CONFIG_DIR": str(github_access_isolation.log_path.parent),
    }

    result = subprocess.run(
        [sys.executable, "-c", child_code], env=env, capture_output=True, text=True
    )

    assert result.returncode != 0
    assert "GitHubAccessBlocked" in result.stderr


def test_python_child_with_empty_environment_does_not_inherit_parent_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ORCHESTUNE_TEST_EMPTY_ENV_SENTINEL", "parent-value")
    child_code = (
        "import json, os; "
        "print(json.dumps(os.environ.get('ORCHESTUNE_TEST_EMPTY_ENV_SENTINEL')))"
    )

    result = subprocess.run(
        [sys.executable, "-c", child_code],
        env={},
        capture_output=True,
        text=True,
        check=True,
    )

    assert json.loads(result.stdout) is None


def test_positional_child_environment_is_sanitized_and_guarded(
    github_access_isolation: GitHubAccessMonitor,
) -> None:
    github_access_isolation.expect("cli")
    gh_path = Path(os.sep) / "missing" / ("gh.exe" if os.name == "nt" else "gh")
    child_code = (
        "import json, os, subprocess\n"
        f"gh_path = {str(gh_path.parent)!r} + os.sep + {gh_path.name!r}\n"
        "blocked = None\n"
        "try:\n"
        "    subprocess.run([gh_path])\n"
        "except Exception as error:\n"
        "    blocked = type(error).__name__\n"
        "print(json.dumps({'token': os.environ.get('GH_TOKEN'), 'blocked': blocked}))\n"
    )
    explicit_env = {"PATH": os.environ.get("PATH", ""), "GH_TOKEN": "test-secret"}

    process = subprocess.Popen(
        [sys.executable, "-c", child_code],
        -1,
        None,
        subprocess.DEVNULL,
        subprocess.PIPE,
        subprocess.PIPE,
        None,
        True,
        False,
        None,
        explicit_env,
        text=True,
    )
    stdout, stderr = process.communicate(timeout=10)

    assert process.returncode == 0, stderr
    child_result = json.loads(stdout)
    assert child_result["token"] is None
    assert child_result["blocked"] == "GitHubAccessBlocked"


def test_child_processes_receive_no_github_credentials_or_user_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in (
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GH_ENTERPRISE_TOKEN",
        "GITHUB_ENTERPRISE_TOKEN",
        "GH_HOST",
    ):
        monkeypatch.setenv(name, "test-secret")
    child_code = (
        "import json, os; "
        "print(json.dumps({name: os.environ.get(name) for name in "
        "('GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN', "
        "'GITHUB_ENTERPRISE_TOKEN', 'GH_HOST')}))"
    )

    result = subprocess.run(
        [sys.executable, "-c", child_code], capture_output=True, text=True, check=True
    )

    assert json.loads(result.stdout) == {
        "GH_TOKEN": None,
        "GITHUB_TOKEN": None,
        "GH_ENTERPRISE_TOKEN": None,
        "GITHUB_ENTERPRISE_TOKEN": None,
        "GH_HOST": None,
    }
    config_dir = Path(os.environ["GH_CONFIG_DIR"])
    assert config_dir.is_dir()
    assert list(config_dir.iterdir()) == []


@pytest.mark.parametrize(
    "url", ["https://api.github.com/user", "https://github.com/Saltmu/orchestune"]
)
def test_python_http_clients_are_blocked_before_transport(
    github_access_isolation: GitHubAccessMonitor, url: str
) -> None:
    github_access_isolation.expect("http")

    with pytest.raises(GitHubAccessBlocked, match="blocked unmocked GitHub"):
        urllib.request.urlopen(url, timeout=0.01)


def test_https_proxy_tunnel_to_github_is_blocked_before_transport(
    github_access_isolation: GitHubAccessMonitor,
) -> None:
    github_access_isolation.expect("http")
    connection = HTTPSConnection("proxy.invalid")
    connection.set_tunnel("api.github.com", 443)

    with pytest.raises(GitHubAccessBlocked, match="blocked unmocked GitHub"):
        connection.connect()


def test_http_proxy_request_to_github_is_blocked_before_transport(
    github_access_isolation: GitHubAccessMonitor,
) -> None:
    github_access_isolation.expect("http")
    connection = HTTPConnection("proxy.invalid")

    with pytest.raises(GitHubAccessBlocked, match="blocked unmocked GitHub"):
        connection.request("GET", "http://github.com/Saltmu/orchestune")


def test_local_socket_connections_remain_available() -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        with socket.create_connection(listener.getsockname(), timeout=1) as client:
            assert client.getpeername() == listener.getsockname()


def test_github_isolation_workspace_lifecycle(tmp_path: Path) -> None:
    from tests.github_isolation import GitHubIsolationWorkspace

    workspace = GitHubIsolationWorkspace.create(tmp_path)
    try:
        assert workspace.scratch.is_dir()
        assert workspace.bin_dir.is_dir()
        assert workspace.python_dir.is_dir()
        assert workspace.config_dir.is_dir()

        # Check CLI shim
        shim = workspace.bin_dir / ("gh.cmd" if os.name == "nt" else "gh")
        assert shim.is_file()

        # Check sitecustomize
        sitecustomize = workspace.python_dir / "sitecustomize.py"
        assert sitecustomize.is_file()

        # Check reset_config_dir cleans residual files and dirs
        sub_dir = workspace.config_dir / "subdir"
        sub_dir.mkdir()
        (sub_dir / "token.txt").write_text("secret", encoding="utf-8")
        (workspace.config_dir / "config.yml").write_text("key: val", encoding="utf-8")

        workspace.reset_config_dir()
        assert workspace.config_dir.is_dir()
        assert list(workspace.config_dir.iterdir()) == []
    finally:
        workspace.destroy()
        assert not workspace.scratch.exists()


def test_make_popen_guard_is_cached_per_original_class() -> None:
    from tests.github_isolation import _make_popen_guard

    guard1 = _make_popen_guard(subprocess.Popen)
    guard2 = _make_popen_guard(subprocess.Popen)
    assert guard1 is guard2

    class OtherPopen(subprocess.Popen):
        pass

    other_guard = _make_popen_guard(OtherPopen)
    assert other_guard is not guard1
    assert _make_popen_guard(OtherPopen) is other_guard


def test_cached_popen_guard_resolves_environment_dynamically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.github_isolation import (
        _BIN_ENV,
        _LOG_ENV,
        _PROJECT_ENV,
        _PYTHON_ENV,
        _make_popen_guard,
    )

    guard_cls = _make_popen_guard(subprocess.Popen)
    log1 = tmp_path / "blocked1.log"
    monkeypatch.setenv(_LOG_ENV, str(log1))
    monkeypatch.setenv(_BIN_ENV, str(tmp_path / "bin"))
    monkeypatch.setenv(_PYTHON_ENV, str(tmp_path / "python"))
    monkeypatch.setenv(_PROJECT_ENV, str(tmp_path))
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh-config"))

    # When instantiated, env is computed dynamically from current os.environ
    proc1 = guard_cls(
        [
            sys.executable,
            "-c",
            "import os; print(os.environ.get('ORCHESTUNE_TEST_GITHUB_GUARD_LOG'))",
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    out1, _ = proc1.communicate()
    assert out1.strip() == str(log1)

    # Change environment
    log2 = tmp_path / "blocked2.log"
    monkeypatch.setenv(_LOG_ENV, str(log2))
    proc2 = guard_cls(
        [
            sys.executable,
            "-c",
            "import os; print(os.environ.get('ORCHESTUNE_TEST_GITHUB_GUARD_LOG'))",
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    out2, _ = proc2.communicate()
    assert out2.strip() == str(log2)


def test_configure_test_isolation_with_shared_workspace(tmp_path: Path) -> None:
    from tests.github_isolation import (
        GitHubIsolationWorkspace,
        configure_test_isolation,
    )

    workspace = GitHubIsolationWorkspace.create(tmp_path)
    env_store = {}
    attr_store = []

    def setenv(k: str, v: str) -> None:
        env_store[k] = v

    def setattr_(target: Any, name: str, val: Any) -> None:
        attr_store.append((target, name, getattr(target, name)))
        setattr(target, name, val)

    try:
        # Test 1
        with configure_test_isolation(
            setenv, setattr_, tmp_path, workspace=workspace
        ) as mon1:
            log1 = mon1.log_path
            assert not log1.exists(), "Log must not be pre-touched"
            assert log1.parent == workspace.scratch
            # Write a residual in config_dir
            (workspace.config_dir / "test.txt").write_text("residual", encoding="utf-8")

        assert not log1.exists()
        assert (
            list(workspace.config_dir.iterdir()) == []
        ), "reset_config_dir should clean up"

        # Test 2 with same workspace
        with configure_test_isolation(
            setenv, setattr_, tmp_path, workspace=workspace
        ) as mon2:
            log2 = mon2.log_path
            assert log2 != log1, "Consecutive tests must receive distinct log paths"
            assert not log2.exists()
    finally:
        workspace.destroy()


def test_blocks_git_push_to_github_remote_url(
    github_access_isolation: GitHubAccessMonitor, tmp_path: Path
) -> None:
    github_access_isolation.expect("git_push")
    with pytest.raises(GitHubAccessBlocked):
        subprocess.run(
            [
                "git",
                "push",
                "https://github.com/Saltmu/orchestune.git",
                "HEAD:refs/heads/blocked",
            ],
            cwd=tmp_path,
            check=False,
        )


def test_blocks_git_push_to_named_github_remote(
    github_access_isolation: GitHubAccessMonitor, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True)
    subprocess.run(
        [
            "git",
            "remote",
            "add",
            "origin",
            "https://github.com/Saltmu/orchestune.git",
        ],
        cwd=repo,
        check=True,
    )
    github_access_isolation.expect("git_push")
    with pytest.raises(GitHubAccessBlocked):
        subprocess.run(["git", "push", "origin", "main"], cwd=repo, check=False)


def test_allows_git_push_to_local_bare_remote(tmp_path: Path) -> None:
    bare = tmp_path / "origin.git"
    clone = tmp_path / "clone"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True)
    subprocess.run(["git", "init", "-b", "main", str(clone)], check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=clone, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=clone, check=True
    )
    subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=clone, check=True)
    (clone / "file.txt").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "file.txt"], cwd=clone, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=clone, check=True)

    result = subprocess.run(
        ["git", "push", "-u", "origin", "main"],
        cwd=clone,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_blocks_git_push_scp_style_and_dash_c(
    github_access_isolation: GitHubAccessMonitor, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True)
    subprocess.run(
        [
            "git",
            "remote",
            "add",
            "origin",
            "git@github.com:Saltmu/orchestune.git",
        ],
        cwd=repo,
        check=True,
    )
    github_access_isolation.expect("git_push", 2)
    with pytest.raises(GitHubAccessBlocked):
        subprocess.run(
            ["git", "-C", str(repo), "push", "origin", "main"],
            cwd=tmp_path,
            check=False,
        )
    with pytest.raises(GitHubAccessBlocked):
        subprocess.run(
            ["git", "push", "git@github.com:Saltmu/orchestune.git", "main"],
            cwd=tmp_path,
            check=False,
        )


def test_blocks_git_push_after_force_with_lease_and_pushurl(
    github_access_isolation: GitHubAccessMonitor, tmp_path: Path
) -> None:
    bare = tmp_path / "local.git"
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "remote",
            "set-url",
            "--push",
            "origin",
            "https://github.com/Saltmu/orchestune.git",
        ],
        cwd=repo,
        check=True,
    )
    github_access_isolation.expect("git_push", 2)
    with pytest.raises(GitHubAccessBlocked):
        subprocess.run(
            [
                "git",
                "push",
                "--force-with-lease",
                "https://github.com/Saltmu/orchestune.git",
                "main",
            ],
            cwd=tmp_path,
            check=False,
        )
    with pytest.raises(GitHubAccessBlocked):
        subprocess.run(["git", "push", "origin", "main"], cwd=repo, check=False)


def test_blocks_git_push_with_dash_c_remote_config_override(
    github_access_isolation: GitHubAccessMonitor, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True)
    github_access_isolation.expect("git_push")
    with pytest.raises(GitHubAccessBlocked):
        subprocess.run(
            [
                "git",
                "-c",
                "remote.guardprobe.url=https://github.com/Saltmu/orchestune.git",
                "push",
                "guardprobe",
                "HEAD",
            ],
            cwd=repo,
            check=False,
        )


def test_blocks_git_push_recurse_submodules_and_push_default(
    github_access_isolation: GitHubAccessMonitor, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True)
    github_access_isolation.expect("git_push", 2)
    with pytest.raises(GitHubAccessBlocked):
        subprocess.run(
            [
                "git",
                "push",
                "--recurse-submodules",
                "no",
                "https://github.com/Saltmu/orchestune.git",
                "HEAD",
            ],
            cwd=repo,
            check=False,
        )
    with pytest.raises(GitHubAccessBlocked):
        subprocess.run(
            [
                "git",
                "-c",
                "remote.guardprobe.url=https://github.com/Saltmu/orchestune.git",
                "-c",
                "remote.pushDefault=guardprobe",
                "-c",
                "push.default=current",
                "push",
            ],
            cwd=repo,
            check=False,
        )


def test_blocks_git_push_slash_remote_relative_git_dir_and_branch_push_remote(
    github_access_isolation: GitHubAccessMonitor, tmp_path: Path
) -> None:
    bare = tmp_path / "local.git"
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True)
    subprocess.run(
        [
            "git",
            "remote",
            "add",
            "team/upstream",
            "https://github.com/Saltmu/orchestune.git",
        ],
        cwd=repo,
        check=True,
    )
    subprocess.run(["git", "remote", "add", "local", str(bare)], cwd=repo, check=True)
    subprocess.run(
        ["git", "remote", "add", "ext", "https://github.com/Saltmu/orchestune.git"],
        cwd=repo,
        check=True,
    )
    subprocess.run(
        ["git", "config", "remote.pushDefault", "local"], cwd=repo, check=True
    )
    subprocess.run(
        ["git", "config", "branch.main.pushRemote", "ext"], cwd=repo, check=True
    )
    github_access_isolation.expect("git_push", 3)
    with pytest.raises(GitHubAccessBlocked):
        subprocess.run(["git", "push", "team/upstream", "HEAD"], cwd=repo, check=False)
    with pytest.raises(GitHubAccessBlocked):
        subprocess.run(
            ["git", "--git-dir=repo/.git", "push", "ext", "HEAD"],
            cwd=tmp_path,
            check=False,
        )
    with pytest.raises(GitHubAccessBlocked):
        subprocess.run(["git", "push"], cwd=repo, check=False)


def test_git_push_config_env_and_local_pushurl_with_https_fetch(
    github_access_isolation: GitHubAccessMonitor, tmp_path: Path
) -> None:
    bare = tmp_path / "local.git"
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=repo, check=True
    )
    (repo / "file.txt").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "file.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/Saltmu/orchestune.git"],
        cwd=repo,
        check=True,
    )
    subprocess.run(
        ["git", "remote", "set-url", "--push", "origin", str(bare)],
        cwd=repo,
        check=True,
    )
    res = subprocess.run(
        ["git", "push", "origin", "main"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr

    github_access_isolation.expect("git_push")
    with pytest.raises(GitHubAccessBlocked):
        subprocess.run(
            [
                "git",
                "--config-env=remote.probe.url=REVIEW_REMOTE_URL",
                "push",
                "probe",
                "HEAD",
            ],
            cwd=repo,
            env={
                "PATH": os.environ.get("PATH", ""),
                "REVIEW_REMOTE_URL": "https://github.com/Saltmu/orchestune.git",
            },
            check=False,
        )


def test_git_push_file_url_host_validation(
    github_access_isolation: GitHubAccessMonitor, tmp_path: Path
) -> None:
    bare = tmp_path / "github.com" / "local.git"
    bare.parent.mkdir(parents=True)
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=repo, check=True
    )
    (repo / "file.txt").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "file.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True)

    res = subprocess.run(
        ["git", "push", bare.as_uri(), "main"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr

    github_access_isolation.expect("git_push")
    with pytest.raises(GitHubAccessBlocked):
        subprocess.run(
            ["git", "push", "file://github.com/Saltmu/orchestune.git", "main"],
            cwd=repo,
            check=False,
        )
