"""Local CLI target execution and worktree lifecycle for semantic fix agents."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from orchestune.infra.detached_process import (
    DetachedProcessStarter,
    start_detached_process,
)
from orchestune.infra.git_cli import run_git
from orchestune.infra.managed_process_posix import PosixProcessGroup
from orchestune.infra.process_utils import is_process_alive
from orchestune.targets.contracts import DispatchHandle

LOCAL_FIX_HANDLE_PREFIX = "local-fix:"
LOCAL_FIX_RECORD_SCHEMA_VERSION = 1
_LAUNCH_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_GROUP_WAIT_FAST_SECONDS = 1.0
_GROUP_WAIT_FAST_INTERVAL_SECONDS = 0.05
_GROUP_WAIT_SLOW_INTERVAL_SECONDS = 0.25
_SUPERVISOR_BOOTSTRAP = (
    "import sys; "
    "root = sys.argv.pop(1); "
    "sys.path[:] = [p for p in sys.path if p not in ('', '.')]; "
    "sys.path.insert(0, root); "
    "from orchestune.dispatch.local_semantic_fix import _cli_main; "
    "raise SystemExit(_cli_main(sys.argv[1:]))"
)


@dataclass(frozen=True)
class LocalFixExitVerification:
    """Result of verifying a managed local semantic fix exit record."""

    confirmed_stopped: bool
    reason: str
    launch_id: str | None = None
    returncode: int | None = None
    exited_at: str | None = None


class LocalSemanticFixTarget(Protocol):
    """Protocol for targets capable of launching a local semantic fix agent."""

    @property
    def log_dir(self) -> Path: ...

    @property
    def local_cmd(self) -> str | None: ...

    @property
    def semantic_fix_custom_local_cmd(self) -> str | None: ...

    @property
    def target_name(self) -> str | None: ...

    @property
    def start_process(self) -> DetachedProcessStarter: ...


def make_local_fix_handle(launch_id: str) -> str:
    """Encode a local fix launch id as a provider handle string."""
    return f"{LOCAL_FIX_HANDLE_PREFIX}{launch_id}"


def parse_local_fix_launch_id(provider_handle: str | None) -> str | None:
    """Extract and validate the launch id from a local-fix provider handle."""
    if not isinstance(provider_handle, str):
        return None
    if not provider_handle.startswith(LOCAL_FIX_HANDLE_PREFIX):
        return None
    launch_id = provider_handle.removeprefix(LOCAL_FIX_HANDLE_PREFIX)
    return launch_id if _LAUNCH_ID_RE.fullmatch(launch_id) else None


def local_fix_record_dir(repo_root: Path) -> Path:
    """Return the managed directory storing local fix launch/exit records."""
    return Path(repo_root).resolve() / ".orchestune" / "semantic-fix-runs"


def local_fix_record_path(repo_root: Path, launch_id: str) -> Path:
    """Return the record file path for a validated launch id."""
    if not _LAUNCH_ID_RE.fullmatch(launch_id):
        raise ValueError(f"invalid local fix launch id: {launch_id!r}")
    return local_fix_record_dir(repo_root) / f"{launch_id}.json"


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _record_digest(payload: Mapping[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k != "record_sha256"}
    canonical = json.dumps(
        body, sort_keys=True, ensure_ascii=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _write_signed_record(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write a JSON record with a canonical SHA-256 integrity digest."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    signed = dict(payload)
    signed["record_sha256"] = _record_digest(signed)
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(signed, fh, sort_keys=True, ensure_ascii=True, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        if os.name == "posix":
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def write_local_fix_launch_record(
    repo_root: Path,
    *,
    launch_id: str,
    operation_id: str,
    input_sha: str,
    parent_issue_number: int | None = None,
    pr_number: int | None = None,
    attempt_id: str | None = None,
    status: str = "running",
) -> Path:
    """Create the initial managed launch record outside the worker worktree."""
    rec_path = local_fix_record_path(repo_root, launch_id)
    payload: dict[str, Any] = {
        "schema_version": LOCAL_FIX_RECORD_SCHEMA_VERSION,
        "launch_id": launch_id,
        "host": socket.gethostname(),
        "repo_root": str(Path(repo_root).resolve()),
        "parent_issue_number": parent_issue_number,
        "pr_number": pr_number,
        "attempt_id": attempt_id,
        "operation_id": operation_id,
        "input_sha": input_sha,
        "pid": None,
        "pgid": None,
        "status": status,
        "returncode": None,
        "started_at": _utc_now_iso(),
        "exited_at": None,
        "descendants_confirmed_gone": False,
    }
    _write_signed_record(rec_path, payload)
    return rec_path


def _is_process_group_alive(pgid: int | None) -> bool | None:
    if os.name != "posix" or pgid is None:
        return None
    try:
        return PosixProcessGroup(pgid).alive()
    except OSError:
        return None


def _wait_for_process_group_exit(
    pgid: int | None, *, timeout_seconds: float | None = None
) -> bool:
    """Wait until the process group is confirmed gone (False if unknown/timed out)."""
    started = time.monotonic()
    deadline = None if timeout_seconds is None else started + timeout_seconds
    while True:
        alive = _is_process_group_alive(pgid)
        if alive is False:
            return True
        if alive is None:
            return False
        now = time.monotonic()
        if deadline is not None and now >= deadline:
            return False
        interval = (
            _GROUP_WAIT_FAST_INTERVAL_SECONDS
            if now - started < _GROUP_WAIT_FAST_SECONDS
            else _GROUP_WAIT_SLOW_INTERVAL_SECONDS
        )
        time.sleep(interval)


def _supervise_local_fix(
    record_path: Path,
    cmd: list[str],
    *,
    cwd: Path,
    log_path: Path,
) -> int:
    """Run a local semantic fix command in its own process group and record exit."""
    data = json.loads(record_path.read_text(encoding="utf-8"))
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as log_fh:
        child = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    pgid: int | None = None
    if os.name == "posix":
        try:
            pgid = os.getpgid(child.pid)
        except OSError:
            pgid = child.pid
    data["pid"] = child.pid
    data["pgid"] = pgid
    data["status"] = "running"
    _write_signed_record(record_path, data)
    returncode = child.wait()
    data["status"] = "exited"
    data["returncode"] = returncode
    data["exited_at"] = _utc_now_iso()
    data["descendants_confirmed_gone"] = False
    _write_signed_record(record_path, data)
    descendants_gone = _wait_for_process_group_exit(pgid)
    if descendants_gone:
        data["descendants_confirmed_gone"] = True
        _write_signed_record(record_path, data)
    return returncode


def _load_verified_record(
    repo_root: Path, launch_id: str
) -> tuple[dict[str, Any] | None, str]:
    rec_dir = local_fix_record_dir(repo_root)
    if rec_dir.is_symlink():
        return None, "record_invalid"
    rec_path = rec_dir / f"{launch_id}.json"
    if rec_path.is_symlink():
        return None, "record_invalid"
    if not rec_path.exists():
        return None, "record_missing"
    try:
        data = json.loads(rec_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, "record_invalid"
    if not isinstance(data, dict):
        return None, "record_invalid"
    if data.get("schema_version") != LOCAL_FIX_RECORD_SCHEMA_VERSION:
        return None, "record_invalid"
    stored_digest = data.get("record_sha256")
    if not isinstance(stored_digest, str) or stored_digest != _record_digest(data):
        return None, "record_invalid"
    return data, "ok"


def _binding_matches(
    data: Mapping[str, Any],
    *,
    repo_root: Path,
    launch_id: str,
    operation_id: str,
    input_sha: str | None,
    parent_issue_number: int | None,
    pr_number: int | None,
    attempt_id: str | None,
) -> bool:
    if data.get("launch_id") != launch_id:
        return False
    if data.get("repo_root") != str(Path(repo_root).resolve()):
        return False
    if data.get("operation_id") != operation_id:
        return False
    if input_sha is not None and data.get("input_sha") != input_sha:
        return False
    for key, expected in (
        ("parent_issue_number", parent_issue_number),
        ("pr_number", pr_number),
        ("attempt_id", attempt_id),
    ):
        if expected is not None and data.get(key) != expected:
            return False
    return True


def _verify_exit_fields(
    data: Mapping[str, Any], launch_id: str
) -> LocalFixExitVerification:
    if data.get("status") != "exited":
        return LocalFixExitVerification(False, "still_running", launch_id=launch_id)
    rc, exited_at = data.get("returncode"), data.get("exited_at")
    if (
        not isinstance(rc, int)
        or isinstance(rc, bool)
        or not isinstance(exited_at, str)
        or not exited_at
    ):
        return LocalFixExitVerification(False, "record_invalid", launch_id=launch_id)
    if data.get("descendants_confirmed_gone") is not True:
        return LocalFixExitVerification(
            False, "descendants_unconfirmed", launch_id=launch_id
        )
    return LocalFixExitVerification(True, "exit_confirmed", launch_id, rc, exited_at)


def verify_local_fix_exit(
    repo_root: Path,
    *,
    provider_handle: str | None,
    operation_id: str,
    input_sha: str | None,
    parent_issue_number: int | None = None,
    pr_number: int | None = None,
    attempt_id: str | None = None,
    current_host: str | None = None,
) -> LocalFixExitVerification:
    """Confirm a local semantic fix process group has exited using its managed record."""
    launch_id = parse_local_fix_launch_id(provider_handle)
    if launch_id is None:
        return LocalFixExitVerification(False, "missing_launch_id")
    data, err = _load_verified_record(repo_root, launch_id)
    if data is None:
        return LocalFixExitVerification(False, err, launch_id=launch_id)
    if data.get("host") != (current_host or socket.gethostname()):
        return LocalFixExitVerification(False, "host_mismatch", launch_id=launch_id)
    if not _binding_matches(
        data,
        repo_root=repo_root,
        launch_id=launch_id,
        operation_id=operation_id,
        input_sha=input_sha,
        parent_issue_number=parent_issue_number,
        pr_number=pr_number,
        attempt_id=attempt_id,
    ):
        return LocalFixExitVerification(False, "binding_mismatch", launch_id=launch_id)
    return _verify_exit_fields(data, launch_id)


def local_fix_recorded_pid(repo_root: Path, provider_handle: str | None) -> int | None:
    """Return the recorded process id from a valid local-fix record, if present."""
    launch_id = parse_local_fix_launch_id(provider_handle)
    if launch_id is None:
        return None
    data, _ = _load_verified_record(repo_root, launch_id)
    pid = data.get("pid") if data is not None else None
    return pid if isinstance(pid, int) and not isinstance(pid, bool) else None


def build_local_semantic_fix_cmd(
    target_name: str,
    prompt: str,
    custom_local_cmd: str | None = None,
) -> list[str] | None:
    """Build the CLI execution command for a semantic fix agent.

    Built-in CLI templates (claude, codex, agy, grok) substitute the prompt directly while
    reusing permission and format flags. Custom user local_cmd is rejected because
    its command structure cannot safely substitute the prompt.
    """
    if custom_local_cmd is not None:
        return None

    normalized = target_name.removesuffix("-cli").strip().lower()
    if normalized == "claude":
        return [
            "claude",
            "-p",
            prompt,
            "--permission-mode",
            "bypassPermissions",
            "--output-format",
            "stream-json",
            "--verbose",
        ]
    if normalized == "codex":
        return [
            "codex",
            "exec",
            prompt,
            "--dangerously-bypass-approvals-and-sandbox",
        ]
    if normalized == "agy":
        return [
            "agy",
            "-p",
            prompt,
            "--add-dir",
            ".",
            "--dangerously-skip-permissions",
        ]
    if normalized == "grok":
        return [
            "grok",
            "-p",
            prompt,
            "--always-approve",
            "--no-plan",
            "--no-auto-update",
        ]
    return None


def create_semantic_fix_worktree(
    repo_root: Path,
    worktree_root: Path,
    operation_id: str,
    input_sha: str,
) -> Path:
    """Create a detached worktree for the semantic fix agent."""
    wt_path = worktree_root / f"semantic-fix-{operation_id}"
    worktree_root.mkdir(parents=True, exist_ok=True)
    run_git(
        [
            "worktree",
            "add",
            "--detach",
            str(wt_path),
            input_sha,
        ],
        cwd=repo_root,
        check=True,
    )
    return wt_path


def cleanup_semantic_fix_worktree(
    worktree_path: Path,
    repo_root: Path | None = None,
    *,
    evaluate_fn: Callable[..., Any] | None = None,
    pid: int | None = None,
) -> bool:
    """Clean up a semantic fix worktree after terminal operation state.

    Only deletes the worktree if evaluate_fn confirms it is safe
    (registered, non-primary, not dirty) and any associated agent pid is dead.
    """
    if pid is not None and is_process_alive(pid):
        return False
    if evaluate_fn is not None:
        evaluation = evaluate_fn(worktree_path=worktree_path, repo_root=repo_root)
        if not getattr(evaluation, "can_remove", False):
            return False
    res = run_git(
        ["worktree", "remove", str(worktree_path)], cwd=repo_root, check=False
    )
    return res.returncode == 0


def _dispatcher_import_root() -> str:
    """Return the package root containing this dispatcher implementation."""
    return str(Path(__file__).resolve().parents[2])


def _supervisor_argv(
    record_path: Path, cwd: Path, log_path: Path, cmd: list[str]
) -> list[str]:
    return [
        sys.executable,
        "-c",
        _SUPERVISOR_BOOTSTRAP,
        _dispatcher_import_root(),
        "--supervise",
        str(record_path),
        "--cwd",
        str(cwd),
        "--log-path",
        str(log_path),
        "--",
        *cmd,
    ]


def _spawn_recorded_local_fix(
    target: LocalSemanticFixTarget,
    rec_path: Path,
    cmd: list[str],
    wt_path: Path,
    log_path: Path,
    repo_root: Path,
) -> Any:
    starter = target.start_process
    is_real = starter is start_detached_process
    spawn_cmd = _supervisor_argv(rec_path, wt_path, log_path, cmd) if is_real else cmd
    spawn_cwd = repo_root if is_real else wt_path
    try:
        proc = starter(spawn_cmd, cwd=spawn_cwd, log_path=log_path)
    except Exception:
        rec_path.unlink(missing_ok=True)
        cleanup_semantic_fix_worktree(wt_path, repo_root=repo_root)
        raise
    if not is_real:
        data = json.loads(rec_path.read_text(encoding="utf-8"))
        data["pid"] = proc.pid
        data["status"] = "running"
        _write_signed_record(rec_path, data)
    return proc


def launch_local_semantic_fix(
    target: LocalSemanticFixTarget,
    operation_id: str,
    prompt: str,
    expected_head_sha: str | None = None,
    *,
    repo_root: Path | None = None,
    worktree_root: Path | None = None,
    parent_issue_number: int | None = None,
    pr_number: int | None = None,
    attempt_id: str | None = None,
) -> DispatchHandle | None:
    """Launch a semantic fix agent on a local CLI target."""
    cmd = build_local_semantic_fix_cmd(
        target.target_name or "", prompt, target.semantic_fix_custom_local_cmd
    )
    if cmd is None:
        return None
    resolved_repo = (repo_root or Path.cwd()).resolve()
    input_sha = expected_head_sha or "HEAD"
    wt_path = create_semantic_fix_worktree(
        repo_root=resolved_repo,
        worktree_root=worktree_root or (resolved_repo / "worktrees"),
        operation_id=operation_id,
        input_sha=input_sha,
    )
    target.log_dir.mkdir(parents=True, exist_ok=True)
    log_path = target.log_dir / f"semantic-fix-{operation_id}.log"
    launch_id = uuid.uuid4().hex
    rec_path = write_local_fix_launch_record(
        resolved_repo,
        launch_id=launch_id,
        operation_id=operation_id,
        input_sha=input_sha,
        parent_issue_number=parent_issue_number,
        pr_number=pr_number,
        attempt_id=attempt_id,
        status="starting",
    )
    proc = _spawn_recorded_local_fix(
        target, rec_path, cmd, wt_path, log_path, resolved_repo
    )
    return DispatchHandle(
        pid=proc.pid,
        external_id=make_local_fix_handle(launch_id),
        branch_name=f"semantic-fix-{operation_id}",
        target_name=target.target_name,
        log_path=str(proc.log_path),
        log_offset=proc.log_offset,
    )


def _cli_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Local semantic fix supervisor")
    parser.add_argument("--supervise", required=True)
    parser.add_argument("--cwd", required=True)
    parser.add_argument("--log-path", required=True)
    parser.add_argument("cmd", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    cmd = args.cmd[1:] if args.cmd and args.cmd[0] == "--" else args.cmd
    if not cmd:
        return 2
    return _supervise_local_fix(
        Path(args.supervise),
        cmd,
        cwd=Path(args.cwd),
        log_path=Path(args.log_path),
    )


if __name__ == "__main__":
    raise SystemExit(_cli_main(sys.argv[1:]))
