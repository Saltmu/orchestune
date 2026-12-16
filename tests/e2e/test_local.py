"""End-to-end tests for local trial CLI workflow (#1734, #1738)."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Any

import pytest

from orchestune.config_schema import parse_ci_command
from orchestune.infra.git_cli import get_clean_git_env
from orchestune.local.contracts import plan_digest
from orchestune.local.models import TrialPlan

pytestmark = pytest.mark.integration

_FAKE_CODEX_SCRIPT = """#!/usr/bin/env python3
import sys
import json
import os
from pathlib import Path

if "--version" in sys.argv:
    print("codex 1.0.0")
    sys.exit(0)

gate_file = os.environ.get("FAKE_CODEX_GATE_FILE")
if gate_file and os.path.exists(gate_file):
    marker = os.environ.get("FAKE_CODEX_GATE_ENTERED")
    if marker:
        Path(marker).write_text("entered")
    import time
    while os.path.exists(gate_file):
        time.sleep(0.05)

marker_dir = os.environ.get("FAKE_CODEX_MARKER_DIR")
if marker_dir:
    Path(marker_dir).mkdir(parents=True, exist_ok=True)
    count = len(list(Path(marker_dir).glob("run_*.json")))
    Path(marker_dir, f"run_{count:03d}.json").write_text(
        json.dumps({"cwd": os.getcwd(), "argv": sys.argv})
    )

output_file = None
for i, arg in enumerate(sys.argv):
    if arg == "--output-last-message" and i + 1 < len(sys.argv):
        output_file = sys.argv[i + 1]

artifact_dir = Path(output_file).parent if output_file else Path.cwd()
context_file = artifact_dir / "context.json"
context = json.loads(context_file.read_text(encoding="utf-8")) if context_file.exists() else {}

trial_id = context.get("trial_id", "0" * 32)
attempt_id = context.get("attempt_id", "0" * 32)
kind = context.get("kind", "plan")
input_head_sha = context.get("input_head_sha", "a" * 40)
p_dig = context.get("plan_digest")

ci_cmd_raw = os.environ.get("FAKE_CODEX_CI_CMD")
ci_cmd = json.loads(ci_cmd_raw) if ci_cmd_raw else [sys.executable, "test.py"]
behavior = os.environ.get("FAKE_CODEX_BEHAVIOR", "normal")

if kind == "plan":
    payload = {
        "plan": {
            "goal": "E2E sample goal",
            "acceptance_criteria": ["Sample test passes"],
            "write_paths": ["sample.txt"],
            "discipline_paths": [],
            "discipline_notes": [],
            "ci_argv": ci_cmd,
            "discipline_status": "compatible",
        }
    }
elif kind in ("implement", "fix"):
    target = Path("sample.txt")
    if behavior == "ci_fail_always":
        target.write_text(f"fail {attempt_id}\\n")
    elif kind == "fix":
        target.write_text("implementation done fixed\\n")
    elif behavior == "ci_fail_first":
        target.write_text("implement with fail\\n")
    else:
        target.write_text("implementation done\\n")
    previous = context.get("findings", [])
    responses = [
        {"finding_id": f["id"], "action": "fixed", "explanation": "fixed in sample.txt"}
        for f in previous
    ]
    payload = {
        "summary": "Implemented changes",
        "responses": responses,
    }
elif kind == "review":
    if behavior == "review_findings":
        count_file = Path(marker_dir) / "review_count.txt" if marker_dir else None
        rc = int(count_file.read_text()) if count_file and count_file.exists() else 0
        if rc == 0:
            if count_file:
                count_file.write_text("1")
            payload = {
                "verdict": "changes_requested",
                "findings": [
                    {
                        "id": "f" * 32,
                        "severity": "medium",
                        "path": "sample.txt",
                        "line": 1,
                        "reason": "Style issue detected",
                        "requested_change": "Fix style",
                    }
                ],
            }
        else:
            payload = {
                "verdict": "pass",
                "findings": [],
            }
    else:
        payload = {
            "verdict": "pass",
            "findings": [],
        }
else:
    payload = {}

result = {
    "schema_version": 1,
    "trial_id": trial_id,
    "attempt_id": attempt_id,
    "kind": kind,
    "input_head_sha": input_head_sha,
    "plan_digest": p_dig,
    "payload": payload,
}

if output_file:
    Path(output_file).write_text(json.dumps(result))
"""

_TEST_PY_CONTENT = """import sys
from pathlib import Path

sample = Path("sample.txt")
if sample.exists() and "fail" in sample.read_text():
    print("CI failed: fail in sample.txt", file=sys.stderr)
    sys.exit(1)
print("CI passed")
sys.exit(0)
"""


def _build_e2e_path(bin_dir: Path) -> str:
    git_bin_dir = str(Path(shutil.which("git") or "/usr/bin/git").parent)
    python_bin_dir = str(Path(sys.executable).parent)
    path_dirs = [str(bin_dir), git_bin_dir, python_bin_dir]
    if sys.platform == "win32":
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        path_dirs.extend([system_root, str(Path(system_root) / "System32")])
    else:
        path_dirs.extend(["/bin", "/usr/bin"])
    return os.pathsep.join(path_dirs)


@pytest.fixture(scope="module")
def _e2e_template(tmp_path_factory: pytest.TempPathFactory, _isolated_gitconfig: Path):
    base_dir = tmp_path_factory.mktemp("e2e_template")
    bin_dir = base_dir / "bin"
    bin_dir.mkdir()
    fake_codex = bin_dir / "codex"
    fake_codex.write_text(_FAKE_CODEX_SCRIPT)
    fake_codex.chmod(
        fake_codex.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH
    )
    if sys.platform == "win32":
        fake_codex_cmd = bin_dir / "codex.cmd"
        fake_codex_cmd.write_text(f'@"{sys.executable}" "{fake_codex}" %*\n')

    repo_dir = base_dir / "repo"
    repo_dir.mkdir()

    # Initial git repo under isolated Git environment (no ambient GIT_* / global config)
    init_env = get_clean_git_env()
    init_env["PATH"] = _build_e2e_path(bin_dir)
    init_env["GIT_CONFIG_GLOBAL"] = str(_isolated_gitconfig)
    init_env["GIT_CONFIG_COUNT"] = "1"
    init_env["GIT_CONFIG_KEY_0"] = "core.filemode"
    init_env["GIT_CONFIG_VALUE_0"] = "false"

    subprocess.run(
        ["git", "init", "-b", "main"],
        cwd=repo_dir,
        env=init_env,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Trial Tester"],
        cwd=repo_dir,
        env=init_env,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "trial@example.com"],
        cwd=repo_dir,
        env=init_env,
        check=True,
    )

    (repo_dir / "sample.txt").write_text("initial\n")
    (repo_dir / "test.py").write_text(_TEST_PY_CONTENT)
    subprocess.run(["git", "add", "."], cwd=repo_dir, env=init_env, check=True)
    subprocess.run(
        ["git", "commit", "-m", "initial commit"],
        cwd=repo_dir,
        env=init_env,
        check=True,
    )

    return {"repo_dir": repo_dir, "bin_dir": bin_dir}


@pytest.fixture
def e2e_setup(tmp_path: Path, _e2e_template: dict):
    repo_dir = tmp_path / "repo"
    shutil.copytree(_e2e_template["repo_dir"], repo_dir)

    env = os.environ.copy()
    env["PATH"] = _build_e2e_path(_e2e_template["bin_dir"])

    marker_dir = tmp_path / "markers"
    marker_dir.mkdir()
    env["FAKE_CODEX_MARKER_DIR"] = str(marker_dir)

    req_file = tmp_path / "request.txt"
    req_file.write_text("Please implement requested sample feature.\n")

    return {
        "repo_dir": repo_dir,
        "req_file": req_file,
        "env": env,
        "marker_dir": marker_dir,
        "tmp_path": tmp_path,
    }


def _single_status_json(repo: Path, env: dict[str, str]) -> dict[str, Any]:
    list_res = _run_cli(["status", "--repo", str(repo), "--json"], env, repo)
    assert list_res.returncode == 0, list_res.stderr
    items = json.loads(list_res.stdout)["items"]
    assert len(items) == 1
    tid = items[0]["id"]
    detail_res = _run_cli(["status", tid, "--repo", str(repo), "--json"], env, repo)
    assert detail_res.returncode == 0, detail_res.stderr
    parsed: dict[str, Any] = json.loads(detail_res.stdout)
    return parsed


def _run_cli(
    args: list[str], env: dict[str, str], cwd: Path
) -> subprocess.CompletedProcess[str]:
    cli_env = dict(env)
    cli_env["PYTHONIOENCODING"] = "utf-8"
    cmd = [sys.executable, "-m", "orchestune.cli", "local", *args]
    return subprocess.run(
        cmd,
        env=cli_env,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def test_e2e_normal_flow_keep(e2e_setup):
    repo = e2e_setup["repo_dir"]
    req = e2e_setup["req_file"]
    env = e2e_setup["env"]
    marker_dir = e2e_setup["marker_dir"]

    # 1. Start trial non-interactively
    res = _run_cli(
        ["start", "--request-file", str(req), "--repo", str(repo)], env, repo
    )
    assert res.returncode == 0, res.stderr
    assert "effective_phase: planned" in res.stdout

    # 2. Status inspection
    status_data = _single_status_json(repo, env)
    trial_id = status_data["trial_id"]
    assert status_data["effective_phase"] == "planned"
    assert status_data["ready_is_current"] is False

    st = status_data["state"]
    plan_dict = st["plan"]
    p_obj = TrialPlan(
        goal=plan_dict["goal"],
        acceptance_criteria=tuple(plan_dict["acceptance_criteria"]),
        write_paths=tuple(plan_dict["write_paths"]),
        discipline_paths=tuple(plan_dict["discipline_paths"]),
        discipline_notes=tuple(plan_dict["discipline_notes"]),
        ci_argv=tuple(plan_dict["ci_argv"]),
        discipline_status=plan_dict["discipline_status"],
    )
    p_dig = plan_digest(
        p_obj,
        st["request"]["digest"],
        st["repository"]["base_sha"],
        trial_id=st["trial_id"],
        agent_name=st["agent"]["name"],
        plan_revision=st["budget"]["plan_revision"],
    )

    # 3. Resume with approval
    res = _run_cli(
        ["resume", trial_id, "--repo", str(repo), "--approve-plan", p_dig], env, repo
    )
    assert res.returncode == 0, res.stderr
    assert "effective_phase: ready" in res.stdout

    # 4. Status verify ready
    res = _run_cli(["status", trial_id, "--repo", str(repo), "--json"], env, repo)
    assert res.returncode == 0, res.stderr
    status_data = json.loads(res.stdout)
    assert status_data["effective_phase"] == "ready"
    assert status_data["ready_is_current"] is True

    # 5. Record decision keep
    res = _run_cli(
        ["result", trial_id, "--decision", "keep", "--repo", str(repo)], env, repo
    )
    assert res.returncode == 0, res.stderr
    assert "decision: keep" in res.stdout

    # 6. Verify worktrees were distinct for implementation vs review
    runs = sorted(marker_dir.glob("run_*.json"))
    assert len(runs) >= 3  # plan, implement, review
    run_records = [json.loads(r.read_text()) for r in runs]
    impl_cwds = [
        r["cwd"] for r in run_records if any("implement" in a for a in r["argv"])
    ]
    rev_cwds = [r["cwd"] for r in run_records if any("review" in a for a in r["argv"])]
    if impl_cwds and rev_cwds:
        assert impl_cwds[0] != rev_cwds[0]


def test_e2e_inline_request_and_omitted_id(e2e_setup):
    """#1901: --request inline start and omitted-id resume/result."""
    repo = e2e_setup["repo_dir"]
    req = e2e_setup["req_file"]
    env = e2e_setup["env"]
    inline = "Please implement requested sample feature inline."

    # No request source in a non-interactive run is rejected (exit 2).
    res = _run_cli(["start", "--repo", str(repo)], env, repo)
    assert res.returncode == 1, res.stderr

    # --request and --request-file are mutually exclusive (argparse returns 2).
    res = _run_cli(
        ["start", "--request", inline, "--request-file", str(req), "--repo", str(repo)],
        env,
        repo,
    )
    assert res.returncode == 2, res.stderr

    # 1. Start trial with inline request text
    res = _run_cli(["start", "--request", inline, "--repo", str(repo)], env, repo)
    assert res.returncode == 0, res.stderr
    assert "effective_phase: planned" in res.stdout

    # 2. Status inspection without an id resolves the active trial
    status_data = _single_status_json(repo, env)
    trial_id = status_data["trial_id"]
    assert status_data["effective_phase"] == "planned"
    assert status_data["state"]["request"]["text"] == inline

    st = status_data["state"]
    plan_dict = st["plan"]
    p_obj = TrialPlan(
        goal=plan_dict["goal"],
        acceptance_criteria=tuple(plan_dict["acceptance_criteria"]),
        write_paths=tuple(plan_dict["write_paths"]),
        discipline_paths=tuple(plan_dict["discipline_paths"]),
        discipline_notes=tuple(plan_dict["discipline_notes"]),
        ci_argv=tuple(plan_dict["ci_argv"]),
        discipline_status=plan_dict["discipline_status"],
    )
    p_dig = plan_digest(
        p_obj,
        st["request"]["digest"],
        st["repository"]["base_sha"],
        trial_id=st["trial_id"],
        agent_name=st["agent"]["name"],
        plan_revision=st["budget"]["plan_revision"],
    )

    # 3. Non-interactive resume without full id is rejected with candidate & example
    res_noid = _run_cli(
        ["resume", "--repo", str(repo), "--approve-plan", p_dig], env, repo
    )
    assert res_noid.returncode == 1, res_noid.stderr
    assert trial_id in res_noid.stderr

    # Explicit full id approves the plan
    res = _run_cli(
        ["resume", trial_id, "--repo", str(repo), "--approve-plan", p_dig], env, repo
    )
    assert res.returncode == 0, res.stderr
    assert "effective_phase: ready" in res.stdout

    # 4. Non-interactive result without full id is rejected, explicit id records keep
    res_rnoid = _run_cli(
        ["result", "--decision", "keep", "--repo", str(repo)], env, repo
    )
    assert res_rnoid.returncode == 1, res_rnoid.stderr

    res = _run_cli(
        ["result", trial_id, "--decision", "keep", "--repo", str(repo)], env, repo
    )
    assert res.returncode == 0, res.stderr
    assert "decision: keep" in res.stdout

    # 5. Re-display the closed trial with explicit id, and verify omitted id is rejected
    res = _run_cli(["result", trial_id, "--repo", str(repo), "--json"], env, repo)
    assert res.returncode == 0, res.stderr
    result_data = json.loads(res.stdout)
    assert result_data["trial_id"] == trial_id
    assert result_data["state"]["decision"]["value"] == "keep"

    res = _run_cli(["result", "--repo", str(repo), "--json"], env, repo)
    assert res.returncode == 1, res.stderr

    res = _run_cli(["resume", "--repo", str(repo)], env, repo)
    assert res.returncode == 1, res.stderr


def test_e2e_manual_adoption(e2e_setup):
    repo = e2e_setup["repo_dir"]
    req = e2e_setup["req_file"]
    env = e2e_setup["env"]

    # Start and resume
    res = _run_cli(
        ["start", "--request-file", str(req), "--repo", str(repo)], env, repo
    )
    assert res.returncode == 0
    data = _single_status_json(repo, env)
    trial_id = data["trial_id"]
    plan_dict = data["state"]["plan"]
    p_obj = TrialPlan(
        goal=plan_dict["goal"],
        acceptance_criteria=tuple(plan_dict["acceptance_criteria"]),
        write_paths=tuple(plan_dict["write_paths"]),
        discipline_paths=tuple(plan_dict["discipline_paths"]),
        discipline_notes=tuple(plan_dict["discipline_notes"]),
        ci_argv=tuple(plan_dict["ci_argv"]),
        discipline_status=plan_dict["discipline_status"],
    )
    p_dig = plan_digest(
        p_obj,
        data["state"]["request"]["digest"],
        data["state"]["repository"]["base_sha"],
        trial_id=data["state"]["trial_id"],
        agent_name=data["state"]["agent"]["name"],
        plan_revision=data["state"]["budget"]["plan_revision"],
    )

    res = _run_cli(
        ["resume", trial_id, "--repo", str(repo), "--approve-plan", p_dig], env, repo
    )
    assert res.returncode == 0

    trial_branch = data["state"]["workspace"]["branch"]

    # User manually performs ff-only merge into base branch
    merge_res = subprocess.run(
        ["git", "merge", "--ff-only", trial_branch],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert merge_res.returncode == 0, merge_res.stderr

    # Result --decision adopted
    res = _run_cli(
        ["result", trial_id, "--decision", "adopted", "--repo", str(repo)], env, repo
    )
    assert res.returncode == 0, res.stderr
    assert "decision: adopted" in res.stdout

    # Verify content in source repository
    assert (repo / "sample.txt").read_text() == "implementation done\n"


def test_e2e_ci_failure_and_fix(e2e_setup):
    repo = e2e_setup["repo_dir"]
    req = e2e_setup["req_file"]
    env = e2e_setup["env"].copy()
    env["FAKE_CODEX_BEHAVIOR"] = "ci_fail_first"

    res = _run_cli(
        ["start", "--request-file", str(req), "--repo", str(repo)], env, repo
    )
    assert res.returncode == 0
    data = _single_status_json(repo, env)
    trial_id = data["trial_id"]
    plan_dict = data["state"]["plan"]
    p_obj = TrialPlan(
        goal=plan_dict["goal"],
        acceptance_criteria=tuple(plan_dict["acceptance_criteria"]),
        write_paths=tuple(plan_dict["write_paths"]),
        discipline_paths=tuple(plan_dict["discipline_paths"]),
        discipline_notes=tuple(plan_dict["discipline_notes"]),
        ci_argv=tuple(plan_dict["ci_argv"]),
        discipline_status=plan_dict["discipline_status"],
    )
    p_dig = plan_digest(
        p_obj,
        data["state"]["request"]["digest"],
        data["state"]["repository"]["base_sha"],
        trial_id=data["state"]["trial_id"],
        agent_name=data["state"]["agent"]["name"],
        plan_revision=data["state"]["budget"]["plan_revision"],
    )

    # Resume: initial CI fails, fix runs with clean content, re-runs CI -> ready
    res = _run_cli(
        ["resume", trial_id, "--repo", str(repo), "--approve-plan", p_dig], env, repo
    )
    assert res.returncode == 0, res.stderr
    assert "effective_phase: ready" in res.stdout


def test_e2e_review_findings_and_fix(e2e_setup):
    repo = e2e_setup["repo_dir"]
    req = e2e_setup["req_file"]
    env = e2e_setup["env"].copy()
    env["FAKE_CODEX_BEHAVIOR"] = "review_findings"

    res = _run_cli(
        ["start", "--request-file", str(req), "--repo", str(repo)], env, repo
    )
    assert res.returncode == 0
    data = _single_status_json(repo, env)
    trial_id = data["trial_id"]
    plan_dict = data["state"]["plan"]
    p_obj = TrialPlan(
        goal=plan_dict["goal"],
        acceptance_criteria=tuple(plan_dict["acceptance_criteria"]),
        write_paths=tuple(plan_dict["write_paths"]),
        discipline_paths=tuple(plan_dict["discipline_paths"]),
        discipline_notes=tuple(plan_dict["discipline_notes"]),
        ci_argv=tuple(plan_dict["ci_argv"]),
        discipline_status=plan_dict["discipline_status"],
    )
    p_dig = plan_digest(
        p_obj,
        data["state"]["request"]["digest"],
        data["state"]["repository"]["base_sha"],
        trial_id=data["state"]["trial_id"],
        agent_name=data["state"]["agent"]["name"],
        plan_revision=data["state"]["budget"]["plan_revision"],
    )

    res = _run_cli(
        ["resume", trial_id, "--repo", str(repo), "--approve-plan", p_dig], env, repo
    )
    assert res.returncode == 0, res.stderr
    assert "effective_phase: ready" in res.stdout


def test_e2e_multiple_trials_and_omitted_id_ambiguity(e2e_setup):
    repo = e2e_setup["repo_dir"]
    req = e2e_setup["req_file"]
    env = e2e_setup["env"]

    # Start first trial
    res = _run_cli(
        ["start", "--request-file", str(req), "--repo", str(repo)], env, repo
    )
    assert res.returncode == 0

    # Second trial on same repo also succeeds
    res2 = _run_cli(
        ["start", "--request-file", str(req), "--repo", str(repo)], env, repo
    )
    assert res2.returncode == 0

    # Omitted ID with multiple trials lists all trials (exit 0) while resume requires full ID (exit 1)
    res_status = _run_cli(["status", "--repo", str(repo)], env, repo)
    assert res_status.returncode == 0
    res_resume = _run_cli(["resume", "--repo", str(repo)], env, repo)
    assert res_resume.returncode == 1
    assert "orchestune local resume" in res_resume.stderr


def test_e2e_base_changed_invalidates_ready(e2e_setup):
    repo = e2e_setup["repo_dir"]
    req = e2e_setup["req_file"]
    env = e2e_setup["env"]

    res = _run_cli(
        ["start", "--request-file", str(req), "--repo", str(repo)], env, repo
    )
    assert res.returncode == 0
    data = _single_status_json(repo, env)
    trial_id = data["trial_id"]
    plan_dict = data["state"]["plan"]
    p_obj = TrialPlan(
        goal=plan_dict["goal"],
        acceptance_criteria=tuple(plan_dict["acceptance_criteria"]),
        write_paths=tuple(plan_dict["write_paths"]),
        discipline_paths=tuple(plan_dict["discipline_paths"]),
        discipline_notes=tuple(plan_dict["discipline_notes"]),
        ci_argv=tuple(plan_dict["ci_argv"]),
        discipline_status=plan_dict["discipline_status"],
    )
    p_dig = plan_digest(
        p_obj,
        data["state"]["request"]["digest"],
        data["state"]["repository"]["base_sha"],
        trial_id=data["state"]["trial_id"],
        agent_name=data["state"]["agent"]["name"],
        plan_revision=data["state"]["budget"]["plan_revision"],
    )

    res = _run_cli(
        ["resume", trial_id, "--repo", str(repo), "--approve-plan", p_dig], env, repo
    )
    assert res.returncode == 0

    # Advance base branch with new commit
    subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "advance base"],
        cwd=repo,
        env=env,
        check=True,
    )

    # Check status
    res = _run_cli(["status", trial_id, "--repo", str(repo), "--json"], env, repo)
    assert res.returncode == 0
    data = json.loads(res.stdout)
    assert data["ready_is_current"] is False
    assert data["reason"] == "base_changed"

    # Adopted rejected
    res = _run_cli(
        ["result", trial_id, "--decision", "adopted", "--repo", str(repo)], env, repo
    )
    assert res.returncode == 1


def test_e2e_budget_exhaustion_stops(e2e_setup):
    repo = e2e_setup["repo_dir"]
    req = e2e_setup["req_file"]
    env = e2e_setup["env"].copy()
    env["FAKE_CODEX_BEHAVIOR"] = "ci_fail_always"
    marker_dir = e2e_setup["marker_dir"]

    res = _run_cli(
        ["start", "--request-file", str(req), "--repo", str(repo)], env, repo
    )
    assert res.returncode == 0
    data = _single_status_json(repo, env)
    trial_id = data["trial_id"]
    plan_dict = data["state"]["plan"]
    p_obj = TrialPlan(
        goal=plan_dict["goal"],
        acceptance_criteria=tuple(plan_dict["acceptance_criteria"]),
        write_paths=tuple(plan_dict["write_paths"]),
        discipline_paths=tuple(plan_dict["discipline_paths"]),
        discipline_notes=tuple(plan_dict["discipline_notes"]),
        ci_argv=tuple(plan_dict["ci_argv"]),
        discipline_status=plan_dict["discipline_status"],
    )
    p_dig = plan_digest(
        p_obj,
        data["state"]["request"]["digest"],
        data["state"]["repository"]["base_sha"],
        trial_id=data["state"]["trial_id"],
        agent_name=data["state"]["agent"]["name"],
        plan_revision=data["state"]["budget"]["plan_revision"],
    )

    # Resume: fails after 3 cycles and stops at needs_attention
    res = _run_cli(
        ["resume", trial_id, "--repo", str(repo), "--approve-plan", p_dig], env, repo
    )
    assert res.returncode == 1
    assert "budget_exhausted" in res.stdout

    initial_runs = len(list(marker_dir.glob("run_*.json")))
    assert initial_runs >= 4  # plan + 3 cycles

    # Repeated resume does not increase agent runs
    res_repeat = _run_cli(["resume", trial_id, "--repo", str(repo)], env, repo)
    assert res_repeat.returncode == 1
    assert len(list(marker_dir.glob("run_*.json"))) == initial_runs


def test_e2e_stopped_confirmation(e2e_setup):
    repo = e2e_setup["repo_dir"]
    req = e2e_setup["req_file"]
    env = e2e_setup["env"]
    marker_dir = e2e_setup["marker_dir"]

    res = _run_cli(
        ["start", "--request-file", str(req), "--repo", str(repo)], env, repo
    )
    assert res.returncode == 0
    data = _single_status_json(repo, env)
    trial_id = data["trial_id"]
    initial_runs = len(list(marker_dir.glob("run_*.json")))

    # Inject real interrupted needs_attention state with pending_attempt
    state_file = repo / ".orchestune" / "local" / "jobs" / trial_id / "state.json"
    state_data = json.loads(state_file.read_text(encoding="utf-8"))
    plan_dict = state_data["plan"]
    p_obj = TrialPlan(
        goal=plan_dict["goal"],
        acceptance_criteria=tuple(plan_dict["acceptance_criteria"]),
        write_paths=tuple(plan_dict["write_paths"]),
        discipline_paths=tuple(plan_dict["discipline_paths"]),
        discipline_notes=tuple(plan_dict["discipline_notes"]),
        ci_argv=tuple(plan_dict["ci_argv"]),
        discipline_status=plan_dict["discipline_status"],
    )
    plan_dig = plan_digest(
        p_obj,
        state_data["request"]["digest"],
        state_data["repository"]["base_sha"],
        trial_id=state_data["trial_id"],
        agent_name=state_data["agent"]["name"],
        plan_revision=state_data["budget"]["plan_revision"],
    )
    attempt_id = "e" * 32
    state_data["phase"] = "needs_attention"
    state_data["checkpoint"] = "implement"
    state_data["reason"] = "execution_unknown"
    state_data["approved_plan_digest"] = plan_dig
    state_data["budget"]["cycles_started"] = 0
    state_data["pending_attempt"] = {
        "trial_id": trial_id,
        "attempt_id": attempt_id,
        "kind": "implement",
        "input_head_sha": state_data["head_sha"],
        "base_sha": state_data["repository"]["base_sha"],
        "plan_digest": plan_dig,
        "plan_revision": 0,
        "cwd": state_data["workspace"]["implementation_path"],
        "artifact_dir": f"{state_data['workspace']['implementation_path']}/.orchestune/artifacts/{attempt_id}",
        "started_at": "2026-01-01T00:00:00Z",
    }
    state_file.write_text(json.dumps(state_data))

    # 1. Resume without confirmation fails with execution_unknown
    res_fail = _run_cli(["resume", trial_id, "--repo", str(repo)], env, repo)
    assert res_fail.returncode == 1
    assert "execution_unknown" in res_fail.stderr
    assert len(list(marker_dir.glob("run_*.json"))) == initial_runs

    # 2. Confirmation call records receipt, clears pending, launches 0 processes
    res_conf = _run_cli(
        ["resume", trial_id, "--confirm-stopped", attempt_id, "--repo", str(repo)],
        env,
        repo,
    )
    assert res_conf.returncode == 1
    assert "trial_id:" in res_conf.stdout
    assert "phase: needs_attention" in res_conf.stdout
    assert "stopped_confirmed" in res_conf.stdout
    assert len(list(marker_dir.glob("run_*.json"))) == initial_runs

    # 3. Subsequent separate resume call resumes from safe checkpoint (implement) to ready
    res_resumed = _run_cli(["resume", trial_id, "--repo", str(repo)], env, repo)
    assert res_resumed.returncode == 0
    assert "phase: ready" in res_resumed.stdout
    assert len(list(marker_dir.glob("run_*.json"))) > initial_runs

    # Status verifies ready and receipt persisted
    res_st = _run_cli(["status", trial_id, "--repo", str(repo), "--json"], env, repo)
    st_data = json.loads(res_st.stdout)
    assert st_data["effective_phase"] == "ready"
    assert len(st_data["state"]["stop_confirmations"]) == 1


def _ci_command(executable: PurePath, *args: str) -> str:
    return shlex.join([executable.as_posix(), *args])


@pytest.mark.parametrize(
    "executable,script,expected",
    [
        (
            PureWindowsPath("C:/Python/python.exe"),
            "new_test.py",
            ["C:/Python/python.exe", "new_test.py"],
        ),
        (
            PureWindowsPath("C:/Program Files/Python/python.exe"),
            "new test.py",
            ["C:/Program Files/Python/python.exe", "new test.py"],
        ),
        (
            PurePosixPath("/opt/python/bin/python"),
            "new_test.py",
            ["/opt/python/bin/python", "new_test.py"],
        ),
        (
            PurePosixPath("/opt/python env/bin/python"),
            "new test.py",
            ["/opt/python env/bin/python", "new test.py"],
        ),
    ],
)
def test_ci_command_round_trips_platform_paths(executable, script, expected):
    assert parse_ci_command(_ci_command(executable, script)) == expected


@pytest.mark.parametrize("script_name", ["new_test.py", "new test.py"])
def test_e2e_ci_command_change_reapproval(e2e_setup, script_name):
    repo = e2e_setup["repo_dir"]
    req = e2e_setup["req_file"]
    env = e2e_setup["env"]

    new_ci_script = repo / script_name
    marker_path = repo / "new_ci_marker.txt"
    new_ci_script.write_text(
        f"""import sys
from pathlib import Path
Path({repr(str(marker_path))}).write_text("ran new ci")
sys.exit(0)
"""
    )
    subprocess.run(["git", "add", script_name], cwd=repo, env=env, check=True)
    subprocess.run(
        ["git", "commit", "-m", "add new_test.py"], cwd=repo, env=env, check=True
    )

    # 1. Start trial non-interactively
    res = _run_cli(
        ["start", "--request-file", str(req), "--repo", str(repo)], env, repo
    )
    assert res.returncode == 0, res.stderr
    assert "effective_phase: planned" in res.stdout

    # Get trial id and initial plan digest
    data = _single_status_json(repo, env)
    trial_id = data["trial_id"]
    st = data["state"]
    plan_dict = st["plan"]
    p_obj = TrialPlan(
        goal=plan_dict["goal"],
        acceptance_criteria=tuple(plan_dict["acceptance_criteria"]),
        write_paths=tuple(plan_dict["write_paths"]),
        discipline_paths=tuple(plan_dict["discipline_paths"]),
        discipline_notes=tuple(plan_dict["discipline_notes"]),
        ci_argv=tuple(plan_dict["ci_argv"]),
        discipline_status=plan_dict["discipline_status"],
    )
    old_dig = plan_digest(
        p_obj,
        st["request"]["digest"],
        st["repository"]["base_sha"],
        trial_id=st["trial_id"],
        agent_name=st["agent"]["name"],
        plan_revision=st["budget"]["plan_revision"],
    )

    # 2. Change CI command to new_test.py
    new_cmd = _ci_command(Path(sys.executable), script_name)
    res = _run_cli(
        ["resume", trial_id, "--ci-command", new_cmd, "--repo", str(repo)],
        env,
        repo,
    )
    assert res.returncode == 0, res.stderr
    assert "effective_phase: planned" in res.stdout
    assert not marker_path.exists(), "New CI command must not run before approval"

    # Verify old digest is rejected
    res_stale = _run_cli(
        ["resume", trial_id, "--approve-plan", old_dig, "--repo", str(repo)],
        env,
        repo,
    )
    assert res_stale.returncode != 0
    assert "approval_stale" in res_stale.stderr

    # Get new digest from status
    res = _run_cli(["status", trial_id, "--repo", str(repo), "--json"], env, repo)
    data = json.loads(res.stdout)
    st = data["state"]
    plan_dict = st["plan"]
    p_obj_new = TrialPlan(
        goal=plan_dict["goal"],
        acceptance_criteria=tuple(plan_dict["acceptance_criteria"]),
        write_paths=tuple(plan_dict["write_paths"]),
        discipline_paths=tuple(plan_dict["discipline_paths"]),
        discipline_notes=tuple(plan_dict["discipline_notes"]),
        ci_argv=tuple(plan_dict["ci_argv"]),
        discipline_status=plan_dict["discipline_status"],
    )
    new_dig = plan_digest(
        p_obj_new,
        st["request"]["digest"],
        st["repository"]["base_sha"],
        trial_id=st["trial_id"],
        agent_name=st["agent"]["name"],
        plan_revision=st["budget"]["plan_revision"],
    )
    assert new_dig != old_dig

    # 3. Approve new plan -> executes new CI
    res = _run_cli(
        ["resume", trial_id, "--approve-plan", new_dig, "--repo", str(repo)],
        env,
        repo,
    )
    assert res.returncode == 0, res.stderr
    assert "effective_phase: ready" in res.stdout
    assert marker_path.exists(), "New CI command was executed"


def test_e2e_persisted_attempt_reconciliation(e2e_setup):
    repo = e2e_setup["repo_dir"]
    req = e2e_setup["req_file"]
    env = e2e_setup["env"]

    res = _run_cli(
        ["start", "--request-file", str(req), "--repo", str(repo)], env, repo
    )
    assert res.returncode == 0
    data = _single_status_json(repo, env)
    trial_id = data["trial_id"]
    head_sha = data["state"]["head_sha"]
    base_sha = data["state"]["repository"]["base_sha"]
    impl_path = data["state"]["workspace"]["implementation_path"]

    # Inject pending_attempt and its corresponding persisted attempt file
    attempt_id = "f" * 32
    attempt_input = {
        "trial_id": trial_id,
        "attempt_id": attempt_id,
        "kind": "plan",
        "input_head_sha": head_sha,
        "base_sha": base_sha,
        "plan_digest": None,
        "plan_revision": 0,
        "cwd": impl_path,
        "artifact_dir": f"{impl_path}/.orchestune/artifacts/{attempt_id}",
        "started_at": "2026-01-01T00:00:00Z",
    }
    state_file = repo / ".orchestune" / "local" / "jobs" / trial_id / "state.json"
    state_data = json.loads(state_file.read_text(encoding="utf-8"))
    state_data["pending_attempt"] = attempt_input
    state_file.write_text(json.dumps(state_data))

    attempt_file = (
        repo
        / ".orchestune"
        / "local"
        / "jobs"
        / trial_id
        / "attempts"
        / f"{attempt_id}.json"
    )
    attempt_file.parent.mkdir(parents=True, exist_ok=True)
    attempt_payload = {
        "schema_version": 1,
        "input": attempt_input,
        "process": {
            "outcome": "success",
            "returncode": 0,
            "stop_confirmed": True,
            "elapsed_seconds": 1.0,
            "timeout_seconds": 60.0,
            "stdout_tail": "",
            "stderr_tail": "",
            "detail": "",
        },
        "agent_payload": {
            "schema_version": 1,
            "trial_id": trial_id,
            "attempt_id": attempt_id,
            "kind": "plan",
            "input_head_sha": head_sha,
            "plan_digest": None,
            "payload": {
                "plan": {
                    "goal": "persisted plan goal",
                    "acceptance_criteria": ["ac1"],
                    "write_paths": ["hello.py"],
                    "discipline_paths": [],
                    "discipline_notes": [],
                    "ci_argv": ["pytest"],
                    "discipline_status": "compatible",
                }
            },
        },
        "ended_at": "2026-01-01T00:00:01Z",
    }
    attempt_file.write_text(json.dumps(attempt_payload))

    # Resume succeeds and reconciles the persisted attempt
    res = _run_cli(["resume", trial_id, "--repo", str(repo)], env, repo)
    assert res.returncode == 0, res.stderr
    assert "effective_phase: planned" in res.stdout

    # Verify status reflects the reconciled attempt
    res_st = _run_cli(["status", trial_id, "--repo", str(repo), "--json"], env, repo)
    data_st = json.loads(res_st.stdout)
    assert data_st["effective_phase"] == "planned"
    assert data_st["state"]["pending_attempt"] is None
    assert attempt_id in data_st["state"]["attempt_ids"]
    assert data_st["state"]["plan"]["goal"] == "persisted plan goal"


def test_local_ignores_legacy_trial_artifacts_and_rejects_trial_command(
    e2e_setup,
) -> None:
    """#2509: legacy trial storage/pointers are untouched and `orchestune trial` fails."""
    repo = e2e_setup["repo_dir"]
    req = e2e_setup["req_file"]
    env = e2e_setup["env"]
    exclude = repo / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_text("/.orchestune/\n", encoding="utf-8")
    legacy_id = "d" * 32
    legacy_state = repo / ".orchestune" / "trials" / legacy_id / "state.json"
    legacy_state.parent.mkdir(parents=True, exist_ok=True)
    legacy_state.write_text('{"legacy": true}', encoding="utf-8")
    legacy_ptr = repo / ".git" / "orchestune" / "trial-active.json"
    legacy_ptr.parent.mkdir(parents=True, exist_ok=True)
    legacy_ptr.write_text('{"trial_id": "' + legacy_id + '"}', encoding="utf-8")
    legacy_wt_diff = (
        repo / ".orchestune" / "worktrees" / f"trial-{legacy_id}" / "dirty.txt"
    )
    legacy_wt_diff.parent.mkdir(parents=True, exist_ok=True)
    legacy_wt_diff.write_text("keep me", encoding="utf-8")

    old_cmd = subprocess.run(
        [sys.executable, "-m", "orchestune.cli", "trial", "start", "--repo", str(repo)],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert old_cmd.returncode == 1
    assert "Unknown command: trial" in old_cmd.stdout

    res = _run_cli(
        ["start", "--request-file", str(req), "--repo", str(repo)], env, repo
    )
    assert res.returncode == 0, res.stderr
    data = _single_status_json(repo, env)
    job_id = data["trial_id"]
    assert (repo / ".orchestune" / "local" / "jobs" / job_id / "state.json").is_file()
    assert legacy_state.read_text(encoding="utf-8") == '{"legacy": true}'
    assert legacy_ptr.read_text(encoding="utf-8") == '{"trial_id": "' + legacy_id + '"}'
    assert legacy_wt_diff.read_text(encoding="utf-8") == "keep me"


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


def _run_tty_cli(args: list[str], env: dict[str, str], cwd: Path) -> tuple[int, str]:
    """Run `orchestune local <args>` on a PTY without interactive prompts."""
    import pty
    import select

    master_fd, slave_fd = pty.openpty()
    cli_env = dict(env)
    cli_env["PYTHONIOENCODING"] = "utf-8"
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
    try:
        while True:
            rlist, _, _ = select.select([master_fd], [], [], 30.0)
            if not rlist:
                break
            try:
                data = os.read(master_fd, 4096)
            except OSError:
                break
            if not data:
                break
            chunks.append(data)
    finally:
        os.close(master_fd)
    return proc.wait(timeout=30), b"".join(chunks).decode("utf-8", errors="replace")


def _run_tty_start_and_approve(
    repo: Path, env: dict[str, str], request_text: str
) -> tuple[int, str]:
    """Run `orchestune local start` on a PTY and confirm plan with `y`."""
    import pty
    import select

    master_fd, slave_fd = pty.openpty()
    cli_env = dict(env)
    cli_env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "orchestune.cli",
            "local",
            "start",
            "--request",
            request_text,
            "--repo",
            str(repo),
        ],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        cwd=repo,
        env=cli_env,
        close_fds=True,
    )
    os.close(slave_fd)
    chunks: list[bytes] = []
    sent_y = False
    try:
        while True:
            rlist, _, _ = select.select([master_fd], [], [], 30.0)
            if not rlist:
                break
            try:
                data = os.read(master_fd, 4096)
            except OSError:
                break
            if not data:
                break
            chunks.append(data)
            text = b"".join(chunks).decode("utf-8", errors="replace")
            if not sent_y and "この計画で実装しますか？ [y/N]:" in text:
                os.write(master_fd, b"y\n")
                sent_y = True
    finally:
        os.close(master_fd)
    rc = proc.wait(timeout=30)
    return rc, b"".join(chunks).decode("utf-8", errors="replace")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pty required")
def test_local_acceptance_interactive_tty_without_github(e2e_setup) -> None:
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


def test_local_acceptance_json_multijob_wrong_digest_and_failure(e2e_setup) -> None:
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


def test_local_acceptance_docs_match_cli_and_no_legacy_trial_guides(e2e_setup) -> None:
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
