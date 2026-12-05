"""Block unmocked GitHub CLI and HTTP calls throughout the test process tree.

The guards are best-effort: the socket check can identify GitHub hostnames,
not raw IP addresses, and shell command matching is heuristic rather than a
full shell parser. The process guard wraps ``subprocess.Popen``; direct
``os.system``, ``os.exec*``, ``os.spawn*`` and ``os.posix_spawn`` calls are
outside it. Python children started with ``-I`` or ``-S`` also skip the
``sitecustomize`` startup hook used to install their process-local guards.
"""

from __future__ import annotations

import functools
import http.client
import inspect
import ntpath
import os
import shlex
import shutil
import socket
import subprocess
import uuid
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

_LOG_ENV = "ORCHESTUNE_TEST_GITHUB_GUARD_LOG"
_PROCESS_ENV = "ORCHESTUNE_TEST_GITHUB_GUARD_PROCESS"
_BIN_ENV = "ORCHESTUNE_TEST_GITHUB_GUARD_BIN"
_PYTHON_ENV = "ORCHESTUNE_TEST_GITHUB_GUARD_PYTHON"
_PROJECT_ENV = "ORCHESTUNE_TEST_GITHUB_GUARD_PROJECT"
_SENSITIVE_GH_ENV = frozenset(
    {
        "gh_token",
        "github_token",
        "gh_enterprise_token",
        "github_enterprise_token",
        "gh_host",
    }
)
_GH_EXECUTABLES = frozenset({"gh", "gh.exe", "gh.cmd", "gh.bat"})
_GIT_EXECUTABLES = frozenset({"git", "git.exe", "git.cmd", "git.bat"})
_SHELL_EXECUTABLES = frozenset(
    {
        "bash",
        "csh",
        "cmd",
        "cmd.exe",
        "dash",
        "fish",
        "ksh",
        "powershell",
        "powershell.exe",
        "pwsh",
        "pwsh.exe",
        "sh",
        "tcsh",
        "zsh",
    }
)
_POSIX_SHELL_EXECUTABLES = frozenset(
    {"bash", "csh", "dash", "fish", "ksh", "sh", "tcsh", "zsh"}
)
_POSIX_SHELL_FLAGS = frozenset("abefhiklmnptuvx")
_GITHUB_SUFFIXES = ("github.com", "githubusercontent.com", "githubassets.com")
_CHILD_GUARDS_INSTALLED = False


class GitHubAccessBlocked(RuntimeError):
    """A test attempted an unmocked GitHub operation before transport."""


@dataclass
class GitHubAccessMonitor:
    """Record expected blocked calls without storing command arguments or secrets."""

    log_path: Path
    expected: Counter[str] = field(default_factory=Counter)

    def expect(self, kind: str, count: int = 1) -> None:
        self.expected[kind] += count

    def observed(self) -> Counter[str]:
        if not self.log_path.exists():
            return Counter()
        return Counter(self.log_path.read_text(encoding="utf-8").splitlines())

    def assert_expected(self) -> None:
        actual = self.observed()
        unexpected = actual - self.expected
        missing = self.expected - actual
        if unexpected or missing:
            raise AssertionError(
                "GitHub isolation event mismatch: "
                f"unexpected={dict(unexpected)}, missing={dict(missing)}"
            )


def _record_blocked(kind: str) -> None:
    log_path = os.environ.get(_LOG_ENV)
    if not log_path:
        return
    descriptor = os.open(log_path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    try:
        os.write(descriptor, f"{kind}\n".encode("ascii"))
    finally:
        os.close(descriptor)


def _blocked(kind: str, operation: str) -> None:
    _record_blocked(kind)
    raise GitHubAccessBlocked(
        f"blocked unmocked GitHub {operation} before external transport"
    )


def _as_text(value: Any) -> str:
    try:
        return os.fsdecode(os.fspath(value))
    except TypeError:
        return str(value)


def _is_gh_executable(value: Any) -> bool:
    token = _as_text(value).strip().strip("\"'")
    basename = ntpath.basename(token.replace("/", "\\")).lower()
    return basename in _GH_EXECUTABLES


def _command_parts(args: Any) -> list[str]:
    if isinstance(args, bytes | str):
        return [_as_text(args)]
    if isinstance(args, Sequence):
        return [_as_text(part) for part in args]
    return [_as_text(args)]


def _is_shell_command_option(value: str, shell_name: str) -> bool:
    lowered = value.lower()
    if shell_name in {"cmd", "cmd.exe"}:
        return lowered == "/c"
    if shell_name in {"powershell", "powershell.exe", "pwsh", "pwsh.exe"}:
        return lowered in {"-c", "-command"}
    if lowered == "-c":
        return True
    if shell_name not in _POSIX_SHELL_EXECUTABLES or not lowered.startswith("-"):
        return False
    flags = lowered[1:]
    return (
        flags.endswith("c")
        and bool(flags[:-1])
        and set(flags[:-1]) <= _POSIX_SHELL_FLAGS
    )


def _shell_contains_absolute_gh(args: Any, shell: bool = False) -> bool:
    parts = _command_parts(args)
    if shell and isinstance(args, bytes | str):
        commands = parts
    elif shell:
        # Popen(shell=True) treats the first sequence item as the shell command.
        commands = parts[:1]
    elif parts and ntpath.basename(parts[0].replace("/", "\\")).lower() in (
        _SHELL_EXECUTABLES
    ):
        shell_name = ntpath.basename(parts[0].replace("/", "\\")).lower()
        shell_args = parts[1:]
        command_option = next(
            (
                index
                for index, value in enumerate(shell_args)
                if _is_shell_command_option(value, shell_name)
            ),
            None,
        )
        if command_option is None:
            commands = []
        else:
            command_arguments = shell_args[command_option + 1 :]
            commands = (
                command_arguments[:1]
                if shell_name in _POSIX_SHELL_EXECUTABLES
                else command_arguments
            )
    else:
        return False
    for command in commands:
        try:
            tokens = shlex.split(command, posix=os.name != "nt")
        except ValueError:
            tokens = [command]
        for token in tokens:
            if _is_gh_executable(token) and ("/" in token or "\\" in token):
                return True
    return False


def _would_launch_github_cli(
    args: Any, executable: Any = None, shell: bool = False
) -> bool:
    if executable is not None and _is_gh_executable(executable):
        return True
    parts = _command_parts(args)
    return bool(parts and _is_gh_executable(parts[0])) or _shell_contains_absolute_gh(
        args, shell=shell
    )


def _is_git_executable(value: Any) -> bool:
    token = _as_text(value).strip().strip("\"'")
    basename = ntpath.basename(token.replace("/", "\\")).lower()
    return basename in _GIT_EXECUTABLES


def _is_local_git_remote_target(target: str) -> bool:
    stripped = target.strip()
    if not stripped:
        return True
    if _is_github_target(stripped):
        return False
    if "://" in stripped:
        parsed = urlsplit(stripped)
        if parsed.scheme.lower() == "file":
            return (parsed.hostname or "").rstrip(".").lower() in {"", "localhost"}
        return False
    # scp-style syntax like git@host:owner/repo.git (excluding Windows drive letters C:\...)
    if ":" in stripped and not (
        len(stripped) >= 2 and stripped[1] == ":" and stripped[0].isalpha()
    ):
        return False
    return True


def _parse_git_global_options(
    tokens: Sequence[str], initial_cwd: Any
) -> tuple[int, Path | None, list[str]]:
    cwd_path = Path(_as_text(initial_cwd)) if initial_cwd is not None else None
    git_dir_override: Path | None = None
    config_args: list[str] = []
    global_value_flags = {
        "-C",
        "-c",
        "--git-dir",
        "--work-tree",
        "--namespace",
        "--super-prefix",
        "--config-env",
    }
    index = 1
    while index < len(tokens):
        tok = tokens[index]
        if tok == "-C" and index + 1 < len(tokens):
            next_dir = Path(tokens[index + 1])
            cwd_path = (
                next_dir
                if next_dir.is_absolute() or cwd_path is None
                else cwd_path / next_dir
            )
            index += 2
        elif tok in {"-c", "--config-env"} and index + 1 < len(tokens):
            config_args.extend([tok, tokens[index + 1]])
            index += 2
        elif tok.startswith("--config-env="):
            config_args.append(tok)
            index += 1
        elif tok.startswith("--git-dir="):
            raw_dir = Path(tok.split("=", 1)[1])
            git_dir_override = (
                raw_dir
                if raw_dir.is_absolute() or cwd_path is None
                else cwd_path / raw_dir
            )
            index += 1
        elif tok == "--git-dir" and index + 1 < len(tokens):
            raw_dir = Path(tokens[index + 1])
            git_dir_override = (
                raw_dir
                if raw_dir.is_absolute() or cwd_path is None
                else cwd_path / raw_dir
            )
            index += 2
        elif tok in global_value_flags:
            index += 2
        elif tok.startswith("-"):
            index += 1
        else:
            break
    return index, git_dir_override or cwd_path, config_args


def _extract_git_push_target(
    tokens: Sequence[str], initial_cwd: Any
) -> tuple[str | None, Path | None, list[str]]:
    index, effective_dir, config_args = _parse_git_global_options(tokens, initial_cwd)
    if index >= len(tokens) or tokens[index] != "push":
        return None, None, []

    push_value_flags = {
        "-o",
        "--push-option",
        "--receive-pack",
        "--exec",
        "--repo",
        "--recurse-submodules",
    }
    repo_override: str | None = None
    positional: list[str] = []
    pos = index + 1
    while pos < len(tokens):
        tok = tokens[pos]
        if tok == "--":
            positional.extend(tokens[pos + 1 :])
            break
        if tok.startswith("--repo="):
            repo_override = tok.split("=", 1)[1]
            pos += 1
        elif tok == "--repo" and pos + 1 < len(tokens):
            repo_override = tokens[pos + 1]
            pos += 2
        elif tok in push_value_flags:
            pos += 2
        elif tok.startswith("-"):
            pos += 1
        else:
            positional.append(tok)
            pos += 1

    target = repo_override or (positional[0] if positional else None)
    return target, effective_dir, config_args


def _run_git_query(
    popen_cls: type[subprocess.Popen[Any]],
    base: Sequence[str],
    *args: str,
    env: Mapping[str, str] | None = None,
) -> tuple[int, str]:
    try:
        proc = popen_cls(
            [*base, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=dict(env) if env is not None else None,
        )
        stdout, _ = proc.communicate(timeout=5)
        return proc.returncode, stdout
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def _resolve_default_push_remote(
    popen_cls: type[subprocess.Popen[Any]],
    cwd: Path | None,
    config_args: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
) -> str:
    base = ["git"]
    if cwd is not None:
        base.extend(["-C", str(cwd)])
    base.extend(config_args)
    rc, branch_out = _run_git_query(
        popen_cls, base, "symbolic-ref", "--quiet", "--short", "HEAD", env=env
    )
    branch = branch_out.strip() if rc == 0 else ""
    if branch:
        rc, val = _run_git_query(
            popen_cls,
            base,
            "config",
            "--get",
            f"branch.{branch}.pushRemote",
            env=env,
        )
        if rc == 0 and val.strip():
            return val.strip()
    rc, out = _run_git_query(
        popen_cls, base, "config", "--get", "remote.pushDefault", env=env
    )
    if rc == 0 and out.strip():
        return out.strip()
    if branch:
        rc, val = _run_git_query(
            popen_cls, base, "config", "--get", f"branch.{branch}.remote", env=env
        )
        if rc == 0 and val.strip():
            return val.strip()
    return "origin"


def _resolve_git_remote_urls(
    popen_cls: type[subprocess.Popen[Any]],
    remote_name: str,
    cwd: Path | None,
    config_args: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
) -> list[str]:
    base = ["git"]
    if cwd is not None:
        base.extend(["-C", str(cwd)])
    base.extend(config_args)
    for query in (
        ("remote", "get-url", "--push", "--all", remote_name),
        ("config", "--get-all", f"remote.{remote_name}.pushurl"),
        ("config", "--get-all", f"remote.{remote_name}.url"),
    ):
        rc, stdout = _run_git_query(popen_cls, base, *query, env=env)
        if rc == 0:
            urls = [line.strip() for line in stdout.splitlines() if line.strip()]
            if urls:
                return urls
    return []


def _would_push_non_local_git_remote(
    args: Any,
    executable: Any = None,
    *,
    cwd: Any = None,
    shell: bool = False,
    popen_cls: type[subprocess.Popen[Any]] | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    if shell:
        return False
    parts = _command_parts(args)
    if not parts:
        return False
    exe = executable if executable is not None else parts[0]
    if not _is_git_executable(exe):
        return False
    index, _, _ = _parse_git_global_options(parts, cwd)
    if index >= len(parts) or parts[index] != "push":
        return False
    target, effective_cwd, config_args = _extract_git_push_target(parts, cwd)
    if target is None:
        if popen_cls is None:
            return False
        target = _resolve_default_push_remote(
            popen_cls, effective_cwd, config_args, env=env
        )
    if not _is_local_git_remote_target(target):
        return True
    if popen_cls is None:
        return False
    resolved_urls = _resolve_git_remote_urls(
        popen_cls, target, effective_cwd, config_args, env=env
    )
    return any(not _is_local_git_remote_target(url) for url in resolved_urls)


def _set_env_value(env: dict[str, str], name: str, value: str) -> None:
    for existing in tuple(env):
        if existing.lower() == name.lower():
            env[existing] = value
            return
    env[name] = value


def _environment_value(env: Mapping[str, Any], name: str) -> str:
    for key, value in env.items():
        if str(key).lower() == name.lower():
            return _as_text(value)
    return ""


def _child_environment(explicit: Mapping[str, Any] | None) -> dict[str, str]:
    source = os.environ if explicit is None else explicit
    env = {str(key): _as_text(value) for key, value in source.items()}
    env = {
        key: value for key, value in env.items() if key.lower() not in _SENSITIVE_GH_ENV
    }
    for name in (_LOG_ENV, _BIN_ENV, _PYTHON_ENV, _PROJECT_ENV, "GH_CONFIG_DIR"):
        value = os.environ.get(name)
        if value is not None:
            _set_env_value(env, name, value)

    if os.name == "nt":
        for name in ("SystemRoot", "COMSPEC", "PATHEXT", "SYSTEMDRIVE"):
            if not _environment_value(env, name) and name in os.environ:
                _set_env_value(env, name, os.environ[name])

    original_path = _environment_value(env, "PATH") or os.environ.get("PATH", "")
    guarded_path = os.pathsep.join(
        part for part in (os.environ.get(_BIN_ENV, ""), original_path) if part
    )
    _set_env_value(env, "PATH", guarded_path)

    original_pythonpath = _environment_value(env, "PYTHONPATH")
    if not original_pythonpath:
        original_pythonpath = os.environ.get("PYTHONPATH", "")
    guarded_pythonpath = os.pathsep.join(
        part
        for part in (
            os.environ.get(_PYTHON_ENV, ""),
            os.environ.get(_PROJECT_ENV, ""),
            original_pythonpath,
        )
        if part
    )
    _set_env_value(env, "PYTHONPATH", guarded_pythonpath)
    _set_env_value(env, _PROCESS_ENV, "child")
    return env


@functools.cache
def _make_popen_guard(
    original: type[subprocess.Popen[Any]],
) -> type[subprocess.Popen[Any]]:
    signature = inspect.signature(original.__init__)

    def guarded_init(self: Any, *popen_args: Any, **kwargs: Any) -> None:
        bound = signature.bind(self, *popen_args, **kwargs)
        values = bound.arguments
        if _would_launch_github_cli(
            values.get("args"),
            values.get("executable"),
            shell=values.get("shell", False),
        ):
            _blocked("cli", "CLI process")
        child_env = _child_environment(values.get("env"))
        if _would_push_non_local_git_remote(
            values.get("args"),
            values.get("executable"),
            cwd=values.get("cwd"),
            shell=values.get("shell", False),
            popen_cls=original,
            env=child_env,
        ):
            _blocked("git_push", "git push to non-local remote")
        values["env"] = child_env
        original.__init__(*bound.args, **bound.kwargs)

    return type(
        original.__name__,
        (original,),
        {
            "__init__": guarded_init,
            "__module__": original.__module__,
            "__qualname__": original.__qualname__,
        },
    )


def _is_github_host(host: Any) -> bool:
    candidate = str(host).strip()
    try:
        hostname = urlsplit(f"//{candidate}").hostname or candidate
    except ValueError:
        hostname = candidate
    normalized = hostname.rstrip(".").lower()
    return any(
        normalized == suffix or normalized.endswith(f".{suffix}")
        for suffix in _GITHUB_SUFFIXES
    )


def _is_github_target(target: Any) -> bool:
    parsed = urlsplit(_as_text(target))
    return parsed.scheme in {"http", "https"} and _is_github_host(parsed.hostname)


def _address_host(address: Any) -> str:
    if isinstance(address, tuple) and address:
        return str(address[0])
    return str(address)


def _install_guards(setter: Callable[[Any, str, Any], None]) -> None:
    original_popen = subprocess.Popen
    original_request = http.client.HTTPConnection.request

    def guarded_request(
        connection: Any, method: Any, url: Any, *args: Any, **kwargs: Any
    ) -> Any:
        if (
            _is_github_host(connection.host)
            or _is_github_host(getattr(connection, "_tunnel_host", None))
            or _is_github_target(url)
        ):
            _blocked("http", "HTTP request")
        return original_request(connection, method, url, *args, **kwargs)

    def guarded_connection(connect: Callable[..., Any]) -> Callable[..., Any]:
        def wrapped(connection: Any, *args: Any, **kwargs: Any) -> Any:
            if _is_github_host(connection.host) or _is_github_host(
                getattr(connection, "_tunnel_host", None)
            ):
                _blocked("http", "HTTP connection")
            return connect(connection, *args, **kwargs)

        return wrapped

    def guarded_create_connection(create: Callable[..., Any]) -> Callable[..., Any]:
        def wrapped(address: Any, *args: Any, **kwargs: Any) -> Any:
            if _is_github_host(_address_host(address)):
                _blocked("http", "socket connection")
            return create(address, *args, **kwargs)

        return wrapped

    def guarded_socket_connect(connect: Callable[..., Any]) -> Callable[..., Any]:
        def wrapped(sock: Any, address: Any, *args: Any, **kwargs: Any) -> Any:
            if _is_github_host(_address_host(address)):
                _blocked("http", "socket connection")
            return connect(sock, address, *args, **kwargs)

        return wrapped

    setter(subprocess, "Popen", _make_popen_guard(original_popen))
    setter(http.client.HTTPConnection, "request", guarded_request)
    setter(
        http.client.HTTPConnection,
        "connect",
        guarded_connection(http.client.HTTPConnection.connect),
    )
    setter(
        http.client.HTTPSConnection,
        "connect",
        guarded_connection(http.client.HTTPSConnection.connect),
    )
    setter(
        socket,
        "create_connection",
        guarded_create_connection(socket.create_connection),
    )
    setter(
        socket.socket,
        "connect",
        guarded_socket_connect(socket.socket.connect),
    )
    setter(
        socket.socket,
        "connect_ex",
        guarded_socket_connect(socket.socket.connect_ex),
    )


def install_child_guards() -> None:
    """Install stdlib boundaries in Python children through ``sitecustomize``."""
    global _CHILD_GUARDS_INSTALLED
    if _CHILD_GUARDS_INSTALLED:
        return
    _CHILD_GUARDS_INSTALLED = True
    os.environ[_PROCESS_ENV] = "child"
    _install_guards(setattr)


def _write_cli_shim(bin_dir: Path) -> None:
    bin_dir.mkdir(parents=True)
    if os.name == "nt":
        shim = bin_dir / "gh.cmd"
        shim.write_text(
            '@echo off\r\n>>"%ORCHESTUNE_TEST_GITHUB_GUARD_LOG%" echo cli\r\n'
            "echo blocked unmocked GitHub CLI invocation 1>&2\r\nexit /b 97\r\n",
            encoding="utf-8",
        )
        return

    shim = bin_dir / "gh"
    shim.write_text(
        "#!/bin/sh\nprintf '%s\\n' cli >> \"$ORCHESTUNE_TEST_GITHUB_GUARD_LOG\"\n"
        "echo 'blocked unmocked GitHub CLI invocation' >&2\nexit 97\n",
        encoding="utf-8",
    )
    shim.chmod(0o700)


def _write_sitecustomize(python_dir: Path) -> None:
    # This startup hook intentionally precedes any existing sitecustomize.
    # Python children using -I or -S skip it; see the module limitation above.
    # _child_environment must keep the project root on PYTHONPATH to import the guard.
    python_dir.mkdir(parents=True)
    (python_dir / "sitecustomize.py").write_text(
        "from tests.github_isolation import install_child_guards\n"
        "install_child_guards()\n",
        encoding="utf-8",
    )


@dataclass(frozen=True)
class GitHubIsolationWorkspace:
    """Session-scoped directories and shims for GitHub test isolation."""

    project_root: Path
    scratch: Path
    bin_dir: Path
    python_dir: Path
    config_dir: Path

    @classmethod
    def create(cls, project_root: Path) -> GitHubIsolationWorkspace:
        scratch = (
            project_root
            / ".orchestune"
            / "tmp"
            / f"github-isolation-{os.getpid()}-{uuid.uuid4().hex}"
        )
        bin_dir = scratch / "bin"
        python_dir = scratch / "python"
        config_dir = scratch / "gh-config"
        try:
            scratch.mkdir(parents=True)
            config_dir.mkdir()
            _write_cli_shim(bin_dir)
            _write_sitecustomize(python_dir)
        except BaseException:
            shutil.rmtree(scratch, ignore_errors=True)
            raise
        return cls(
            project_root=project_root,
            scratch=scratch,
            bin_dir=bin_dir,
            python_dir=python_dir,
            config_dir=config_dir,
        )

    def reset_config_dir(self) -> None:
        """Enumerate and delete files and subdirectories in config_dir."""
        for entry in list(self.config_dir.iterdir()):
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()

    def cleanup_log(self, log_path: Path) -> None:
        log_path.unlink(missing_ok=True)

    def destroy(self) -> None:
        shutil.rmtree(self.scratch, ignore_errors=True)


@contextmanager
def configure_test_isolation(
    setenv: Callable[[str, str], None],
    setattr: Callable[[Any, str, Any], None],
    project_root: Path,
    workspace: GitHubIsolationWorkspace | None = None,
) -> Iterator[GitHubAccessMonitor]:
    """Install parent and child guards and monitor blocked calls for one test."""
    owns_workspace = False
    if workspace is None:
        workspace = GitHubIsolationWorkspace.create(project_root)
        owns_workspace = True

    workspace.reset_config_dir()
    log_path = workspace.scratch / f"blocked-{uuid.uuid4().hex}.log"
    for name, value in (
        (_LOG_ENV, str(log_path)),
        (_PROCESS_ENV, "parent"),
        (_BIN_ENV, str(workspace.bin_dir)),
        (_PYTHON_ENV, str(workspace.python_dir)),
        (_PROJECT_ENV, str(project_root)),
        ("GH_CONFIG_DIR", str(workspace.config_dir)),
    ):
        setenv(name, value)

    current_path = os.environ.get("PATH", "")
    setenv(
        "PATH", os.pathsep.join(filter(None, (str(workspace.bin_dir), current_path)))
    )
    current_pythonpath = os.environ.get("PYTHONPATH", "")
    setenv(
        "PYTHONPATH",
        os.pathsep.join(
            filter(
                None, (str(workspace.python_dir), str(project_root), current_pythonpath)
            )
        ),
    )
    _install_guards(setattr)

    monitor = GitHubAccessMonitor(log_path)
    try:
        yield monitor
    finally:
        try:
            monitor.assert_expected()
        finally:
            try:
                workspace.cleanup_log(log_path)
                workspace.reset_config_dir()
            finally:
                if owns_workspace:
                    workspace.destroy()


@pytest.fixture(scope="session")
def _github_isolation_workspace(
    request: pytest.FixtureRequest,
) -> Iterator[GitHubIsolationWorkspace]:
    """Shared GitHub isolation directories and CLI shims for the pytest worker session."""
    workspace = GitHubIsolationWorkspace.create(Path(request.config.rootpath))
    try:
        yield workspace
    finally:
        workspace.destroy()
