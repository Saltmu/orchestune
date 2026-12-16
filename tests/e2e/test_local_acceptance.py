"""End-to-end acceptance tests for `orchestune local` without GitHub (#2513)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.e2e.test_local import _e2e_template, _run_cli, e2e_setup  # noqa: F401

pytestmark = pytest.mark.integration


def _install_github_guard(
    tmp_path: Path, base_env: dict[str, str]
) -> tuple[dict[str, str], Path, Path]:
    """Install fake `gh` and `git` wrappers that fail and log any GitHub/push calls."""
    real_git = shutil.which("git", path=base_env.get("PATH")) or "/usr/bin/git"
    guard_dir = tmp_path / "guard_bin"
    guard_dir.mkdir(exist_ok=True)
    gh_log = tmp_path / "gh_calls.log"
    push_log = tmp_path / "git_push_calls.log"

    gh_script = guard_dir / "gh"
    gh_script.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "from pathlib import Path\n"
        f"Path({str(gh_log)!r}).open('a').write(' '.join(sys.argv[1:]) + '\\n')\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    gh_script.chmod(0o755)

    git_script = guard_dir / "git"
    git_script.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "if 'push' in args:\n"
        f"    Path({str(push_log)!r}).open('a').write(' '.join(args) + '\\n')\n"
        "    sys.exit(1)\n"
        f"os.execv({real_git!r}, [{real_git!r}, *args])\n",
        encoding="utf-8",
    )
    git_script.chmod(0o755)

    env = dict(base_env)
    env["PATH"] = f"{guard_dir}{os.pathsep}{env['PATH']}"
    env.pop("GH_TOKEN", None)
    env.pop("GITHUB_TOKEN", None)
    return env, gh_log, push_log


def _run_pty_session(
    args: list[str],
    env: dict[str, str],
    cwd: Path,
    prompt_reply: tuple[str, bytes] | None = None,
    timeout: float = 120.0,
) -> tuple[int, str]:
    """Run `orchestune local <args>` on a PTY until process exit or overall deadline."""
    import pty
    import select
    import time

    master_fd, slave_fd = pty.openpty()
    cli_env = dict(env, PYTHONIOENCODING="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "orchestune.cli", "local", *args],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        cwd=cwd,
        env=cli_env,
        close_fds=True,
    )
    os.close(slave_fd)
    chunks: list[bytes] = []
    sent_reply = False
    deadline = time.monotonic() + timeout
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                proc.kill()
                proc.wait(timeout=5)
                raise TimeoutError(f"PTY command timed out after {timeout}s: {args}")
            rlist, _, _ = select.select([master_fd], [], [], min(0.25, remaining))
            if rlist:
                try:
                    data = os.read(master_fd, 4096)
                except OSError:
                    break
                if not data:
                    break
                chunks.append(data)
                if prompt_reply and not sent_reply:
                    if prompt_reply[0] in b"".join(chunks).decode(
                        "utf-8", errors="replace"
                    ):
                        os.write(master_fd, prompt_reply[1])
                        sent_reply = True
            elif proc.poll() is not None:
                break
    finally:
        os.close(master_fd)
    return proc.wait(timeout=10), b"".join(chunks).decode("utf-8", errors="replace")


def _run_tty_cli(args: list[str], env: dict[str, str], cwd: Path) -> tuple[int, str]:
    """Run `orchestune local <args>` on a PTY without interactive prompts."""
    return _run_pty_session(args, env, cwd)


def _run_tty_start_and_approve(
    repo: Path, env: dict[str, str], request_text: str
) -> tuple[int, str]:
    """Run `orchestune local start` on a PTY and confirm plan with `y`."""
    return _run_pty_session(
        ["start", "--request", request_text, "--repo", str(repo)],
        env,
        repo,
        prompt_reply=("この計画で実装しますか？ [y/N]:", b"y\n"),
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pty required")
def test_local_acceptance_interactive_tty_without_github(e2e_setup) -> None:  # noqa: F811
    """#2513: Interactive TTY flow needs 0 manual ID/digest inputs and 0 GitHub/push calls."""
    repo = e2e_setup["repo_dir"]
    env, gh_log, push_log = _install_github_guard(
        e2e_setup["tmp_path"], e2e_setup["env"]
    )
    base_head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    exclude = repo / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_text("/.orchestune/\n", encoding="utf-8")
    legacy_state = repo / ".orchestune" / "trials" / ("e" * 32) / "state.json"
    legacy_state.parent.mkdir(parents=True, exist_ok=True)
    legacy_state.write_text('{"legacy": true}', encoding="utf-8")

    rc, tty_out = _run_tty_start_and_approve(repo, env, "小さな変更を追加する")
    assert rc == 0, tty_out
    assert "この計画で実装しますか？ [y/N]:" in tty_out

    res_rc, res_out = _run_tty_cli(["result", "--repo", str(repo)], env, repo)
    assert res_rc == 0, res_out
    assert "effective_phase: ready" in res_out
    assert "sample.txt" in res_out

    head_after = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert head_after == base_head
    assert (repo / "sample.txt").read_text(encoding="utf-8") == "initial\n"
    assert legacy_state.read_text(encoding="utf-8") == '{"legacy": true}'
    assert not gh_log.exists()
    assert not push_log.exists()


def test_local_acceptance_json_multijob_wrong_digest_and_failure(e2e_setup) -> None:  # noqa: F811
    """#2513: Multi-job JSON flow, wrong-job digest rejection, and failure non-adoptability."""
    repo = e2e_setup["repo_dir"]
    env, gh_log, push_log = _install_github_guard(
        e2e_setup["tmp_path"], e2e_setup["env"]
    )

    env_b = dict(env, FAKE_CODEX_CI_CMD=json.dumps([sys.executable, "-B", "test.py"]))
    start_a = json.loads(
        _run_cli(
            ["start", "--request", "Job A", "--repo", str(repo), "--json"], env, repo
        ).stdout
    )
    start_b = json.loads(
        _run_cli(
            ["start", "--request", "Job B", "--repo", str(repo), "--json"], env_b, repo
        ).stdout
    )
    id_a, id_b = start_a["trial_id"], start_b["trial_id"]
    dig_a, dig_b = start_a["plan_digest"], start_b["plan_digest"]
    assert dig_a != dig_b
    assert start_a["effective_phase"] == "planned"

    wrong_res = _run_cli(
        ["resume", id_a, "--approve-plan", dig_b, "--repo", str(repo), "--json"],
        env,
        repo,
    )
    assert wrong_res.returncode == 1

    ok_b = _run_cli(
        ["resume", id_b, "--approve-plan", dig_b, "--repo", str(repo), "--json"],
        env,
        repo,
    )
    assert ok_b.returncode == 0, ok_b.stderr
    assert json.loads(ok_b.stdout)["ready_is_current"] is True
    assert (
        _run_cli(
            ["result", id_b, "--decision", "keep", "--repo", str(repo), "--json"],
            env,
            repo,
        ).returncode
        == 0
    )

    fail_env = dict(env, FAKE_CODEX_BEHAVIOR="ci_fail_always")
    fail_a = _run_cli(
        ["resume", id_a, "--approve-plan", dig_a, "--repo", str(repo), "--json"],
        fail_env,
        repo,
    )
    assert fail_a.returncode == 1
    fail_data = json.loads(fail_a.stdout)
    assert fail_data["effective_phase"] != "ready"
    assert fail_data["ready_is_current"] is False
    assert (
        _run_cli(
            ["result", id_a, "--decision", "adopted", "--repo", str(repo), "--json"],
            env,
            repo,
        ).returncode
        == 1
    )
    assert not gh_log.exists()
    assert not push_log.exists()


def test_local_acceptance_docs_match_cli_and_no_legacy_trial_guides(e2e_setup) -> None:  # noqa: F811
    """#2513: Current EN/JA guides use `orchestune local` and match actual CLI options."""
    root = Path(__file__).resolve().parents[2]
    current_docs = [
        root / "README.md",
        root / "README.ja.md",
        root / "docs" / "en" / "quickstart.md",
        root / "docs" / "ja" / "quickstart.md",
        root / "docs" / "en" / "setup.md",
        root / "docs" / "ja" / "setup.md",
        root / "docs" / "en" / "usage.md",
        root / "docs" / "ja" / "usage.md",
        root / "docs" / "en" / "usage" / "local-and-context.md",
        root / "docs" / "ja" / "usage" / "local-and-context.md",
    ]
    for doc in current_docs:
        text = doc.read_text(encoding="utf-8")
        assert "orchestune trial" not in text, f"Legacy command remains in {doc}"
        assert "trial-and-context.md" not in text, f"Legacy link remains in {doc}"

    assert (root / "CHANGELOG.md").is_file()
    assert (root / "docs" / "plans" / "local-smoke.md").is_file()
    assert (root / "docs" / "plans" / "local-trial-smoke.md").is_file()

    env = e2e_setup["env"]
    repo = e2e_setup["repo_dir"]
    for sub, flag in [
        ("start", "--request"),
        ("status", "--verbose"),
        ("resume", "--approve-plan"),
        ("result", "--decision"),
    ]:
        help_res = _run_cli([sub, "--help"], env, repo)
        assert help_res.returncode == 0
        assert flag in help_res.stdout
