import os

import yaml


def test_ci_workflow_has_explicit_permissions():
    ci_workflow_path = os.path.join(
        os.path.dirname(__file__), "..", ".github", "workflows", "ci.yml"
    )
    assert os.path.exists(ci_workflow_path), f"{ci_workflow_path} does not exist"

    with open(ci_workflow_path, encoding="utf-8") as f:
        workflow = yaml.safe_load(f)

    # ワークフローに permissions キーが存在することを確認
    assert (
        "permissions" in workflow
    ), "permissions block is missing in .github/workflows/ci.yml"

    # permissions が辞書型であることを確認
    permissions = workflow["permissions"]
    assert isinstance(permissions, dict), "permissions block must be a dictionary"

    # permissions に contents: read が含まれていることを確認
    assert (
        permissions.get("contents") == "read"
    ), "permissions.contents must be 'read' to restrict default token scope"


def test_ci_workflow_uses_setup_uv_and_frozen_sync():
    ci_workflow_path = os.path.join(
        os.path.dirname(__file__), "..", ".github", "workflows", "ci.yml"
    )
    assert os.path.exists(ci_workflow_path), f"{ci_workflow_path} does not exist"

    with open(ci_workflow_path, encoding="utf-8") as f:
        workflow = yaml.safe_load(f)

    # setup-uv / uv sync --frozen は Linux ゲートと Windows シャードの両方に必要
    for job_name in ("ci", "ci-windows-shard"):
        steps = workflow["jobs"][job_name]["steps"]

        setup_uv_steps = [
            s
            for s in steps
            if isinstance(s, dict) and "astral-sh/setup-uv" in s.get("uses", "")
        ]
        assert setup_uv_steps, f"expected astral-sh/setup-uv step in {job_name}"
        setup_uv = setup_uv_steps[0]
        assert (
            setup_uv.get("with", {}).get("enable-cache") is True
        ), f"enable-cache must be set to true for setup-uv in {job_name}"

        uv_sync_steps = [
            s
            for s in steps
            if isinstance(s, dict) and "uv sync --frozen" in s.get("run", "")
        ]
        assert uv_sync_steps, f"expected uv sync --frozen step in {job_name}"

    # poetry への依存が残っていないことの検証
    with open(ci_workflow_path, encoding="utf-8") as f:
        content = f.read()
    assert (
        "poetry" not in content.lower()
    ), "ci.yml must not contain any reference to poetry"


def test_ci_workflow_caches_gitleaks_binary():
    ci_workflow_path = os.path.join(
        os.path.dirname(__file__), "..", ".github", "workflows", "ci.yml"
    )
    assert os.path.exists(ci_workflow_path), f"{ci_workflow_path} does not exist"

    with open(ci_workflow_path, encoding="utf-8") as f:
        workflow = yaml.safe_load(f)

    job = workflow["jobs"]["ci"]
    steps = job["steps"]

    cache_steps = [
        s
        for s in steps
        if isinstance(s, dict)
        and "actions/cache" in s.get("uses", "")
        and "gitleaks" in s.get("name", "").lower()
    ]
    assert cache_steps, "expected actions/cache step for gitleaks in ci.yml"
    cache_step = cache_steps[0]
    with_block = cache_step.get("with", {})
    path = with_block.get("path", "")
    assert (
        ".local" in path and "gitleaks" in path
    ), f"cache path should target .local/bin/gitleaks*: {path}"
    key = with_block.get("key", "")
    assert (
        "runner.os" in key and "gitleaks" in key
    ), f"cache key should reference runner.os and gitleaks: {key}"


def test_pytest_addopts_uses_two_workers():
    """Ordinary pytest runs should use exactly two xdist workers by default."""
    import tomllib

    pyproject_path = os.path.join(os.path.dirname(__file__), "..", "pyproject.toml")
    with open(pyproject_path, "rb") as f:
        pyproject = tomllib.load(f)

    addopts = pyproject["tool"]["pytest"]["ini_options"]["addopts"].split()
    assert "-n" in addopts, "addopts must set the xdist worker count"
    worker_option_index = addopts.index("-n")
    assert (
        addopts[worker_option_index + 1] == "2"
    ), "ordinary pytest runs must use exactly two xdist workers"


def test_pytest_addopts_uses_loadgroup_distribution():
    """Default pytest addopts must co-locate grouped tests via --dist=loadgroup."""
    import tomllib

    pyproject_path = os.path.join(os.path.dirname(__file__), "..", "pyproject.toml")
    with open(pyproject_path, "rb") as f:
        pyproject = tomllib.load(f)

    addopts = pyproject["tool"]["pytest"]["ini_options"]["addopts"].split()
    assert (
        "--dist=loadgroup" in addopts
    ), "addopts must specify --dist=loadgroup for xdist test grouping"


def test_local_ci_sh_inherits_pytest_default():
    """scripts/local-ci.sh should inherit the two-worker pytest default."""
    local_ci_path = os.path.join(
        os.path.dirname(__file__), "..", "scripts", "local-ci.sh"
    )
    with open(local_ci_path, encoding="utf-8") as f:
        content = f.read()

    pytest_lines = [line for line in content.splitlines() if "uv run pytest" in line]
    assert pytest_lines, "expected a `uv run pytest` invocation in local-ci.sh"
    for line in pytest_lines:
        assert "-n " not in line and not line.rstrip().endswith("-n"), (
            f"local-ci.sh must not pass -n directly (bypasses the "
            f"two-worker default in pyproject.toml): {line!r}"
        )


def test_ci_workflow_disables_defender_only_on_windows_before_checks():
    """Only disposable Windows shard runners disable scanning, before CI starts."""
    workflow_path = os.path.join(
        os.path.dirname(__file__), "..", ".github", "workflows", "ci.yml"
    )
    with open(workflow_path, encoding="utf-8") as f:
        workflow = yaml.safe_load(f)

    steps = workflow["jobs"]["ci-windows-shard"]["steps"]
    defender_steps = [
        step for step in steps if "Set-MpPreference" in step.get("run", "")
    ]
    assert len(defender_steps) == 1
    defender_step = defender_steps[0]
    assert defender_step["shell"] == "pwsh"
    assert "Set-MpPreference -DisableRealtimeMonitoring $true" in defender_step["run"]
    windows_step = next(s for s in steps if s["name"] == "Run CI checks (Windows)")
    assert steps.index(defender_step) < steps.index(windows_step)
    for job_name in ("ci", "ci-windows"):
        other_steps = workflow["jobs"][job_name]["steps"]
        assert not any(
            "Set-MpPreference" in s.get("run", "") for s in other_steps
        ), f"Defender must only be disabled in ci-windows-shard, not {job_name}"


def test_ci_workflow_scopes_four_workers_and_durations_to_ci_steps():
    """Hosted Linux and Windows CI use four workers and durations without changing other jobs."""
    workflow_path = os.path.join(
        os.path.dirname(__file__), "..", ".github", "workflows", "ci.yml"
    )
    with open(workflow_path, encoding="utf-8") as f:
        workflow = yaml.safe_load(f)

    assert "ORCHESTUNE_TEST_WORKERS" not in workflow.get("env", {})
    assert "PYTEST_ADDOPTS" not in workflow.get("env", {})
    expected_addopts = {
        "Run CI checks (Linux)": "--durations=30",
        # Linux enforces the coverage gate; Windows skips the tracing overhead.
        "Run CI checks (Windows)": "--durations=30 --no-cov",
    }
    configured_steps = set()
    for job in workflow["jobs"].values():
        assert "ORCHESTUNE_TEST_WORKERS" not in job.get("env", {})
        assert "PYTEST_ADDOPTS" not in job.get("env", {})
        for step in job["steps"]:
            env = step.get("env", {})
            name = step.get("name")
            if name in expected_addopts:
                assert env["ORCHESTUNE_TEST_WORKERS"] == "4"
                assert env["PYTEST_ADDOPTS"] == expected_addopts[name]
                configured_steps.add(name)
            else:
                assert "ORCHESTUNE_TEST_WORKERS" not in env
                assert "PYTEST_ADDOPTS" not in env
    assert configured_steps == set(expected_addopts)


def test_ci_workflow_puts_windows_temp_on_the_runner_temp_drive():
    """Only the Windows CI step moves TEMP/TMP off the slow system drive."""
    workflow_path = os.path.join(
        os.path.dirname(__file__), "..", ".github", "workflows", "ci.yml"
    )
    with open(workflow_path, encoding="utf-8") as f:
        workflow = yaml.safe_load(f)

    for job in workflow["jobs"].values():
        for step in job["steps"]:
            env = step.get("env", {})
            if step.get("name") == "Run CI checks (Windows)":
                assert env["TEMP"] == "${{ runner.temp }}"
                assert env["TMP"] == "${{ runner.temp }}"
            else:
                assert "TEMP" not in env
                assert "TMP" not in env


def test_local_ci_scripts_split_coverage_and_heavy_tests_symmetrically():
    """Both local-ci.sh and local-ci.ps1 must run ignored heavy tests in a --no-cov phase."""
    expected_heavy = {
        "tests/e2e",
        "tests/test_quint_dependency_replay.py",
        "tests/test_dependency_liveness_stateful.py",
        "tests/test_status_reconciliation_stateful.py",
        "tests/test_status_events_stateful.py",
        "tests/test_status_machine_stateful.py",
    }
    root = os.path.join(os.path.dirname(__file__), "..")
    for name in ("local-ci.sh", "local-ci.ps1"):
        with open(os.path.join(root, "scripts", name), encoding="utf-8") as f:
            content = f.read()
        pytest_lines = [
            line.strip()
            for line in content.splitlines()
            if "uv run pytest" in line and not line.strip().startswith("#")
        ]
        assert (
            len(pytest_lines) == 3
        ), f"{name}: expected 3 pytest invocations (2 full + 1 fast), got {pytest_lines}"
        cov_line, nocov_line, fast_line = pytest_lines
        assert "--no-cov" in fast_line
        assert "--cov=orchestune" in cov_line
        assert "--cov-branch" in cov_line
        assert "--cov-fail-under=90" in cov_line
        assert "--no-cov" in nocov_line
        for target in expected_heavy:
            assert (
                f"--ignore={target}" in cov_line
            ), f"{name}: missing --ignore={target}"
            assert target in nocov_line, f"{name}: missing {target} in --no-cov phase"


def test_ci_workflow_forces_full_mode_on_linux_and_shards_windows():
    """Linux keeps the full gate; Windows runs sharded pytest behind an aggregator."""
    workflow_path = os.path.join(
        os.path.dirname(__file__), "..", ".github", "workflows", "ci.yml"
    )
    with open(workflow_path, encoding="utf-8") as f:
        workflow = yaml.safe_load(f)

    jobs = workflow["jobs"]
    linux_job = jobs["ci"]
    assert linux_job["strategy"]["matrix"]["os"] == ["ubuntu-latest"]
    linux_step = next(
        s for s in linux_job["steps"] if s["name"] == "Run CI checks (Linux)"
    )
    assert "./scripts/local-ci.sh --mode full" in linux_step["run"]

    shard_job = jobs["ci-windows-shard"]
    assert shard_job["strategy"]["matrix"]["shard"] == [1, 2, 3]
    assert shard_job["runs-on"] == "windows-latest"
    shard_runs = "\n".join(s.get("run", "") for s in shard_job["steps"])
    assert "select_test_shard.py" in shard_runs
    assert "--shard-count 3" in shard_runs
    assert "tests/test_quint_dependency_replay.py" in shard_runs
    assert "tests/test_quint_scenario_cache.py" in shard_runs
    assert "local-ci.ps1" not in shard_runs
    for step in shard_job["steps"]:
        assert "setup-node" not in step.get("uses", "")
        assert "gitleaks" not in step.get("uses", "")
        assert "gitleaks" not in step.get("name", "").lower()

    aggregator = jobs["ci-windows"]
    assert aggregator["name"] == "ci (windows-latest)"
    assert aggregator["needs"] == ["ci-windows-shard"]
    assert aggregator["if"] == "always()"
    aggregator_runs = "\n".join(s.get("run", "") for s in aggregator["steps"])
    assert "needs.ci-windows-shard.result" in aggregator_runs
    assert "exit 1" in aggregator_runs


def test_local_ci_scripts_support_mode_flag_and_record_ci_mode():
    """Both local-ci.sh and local-ci.ps1 must support mode selection and v2 evidence."""
    root = os.path.join(os.path.dirname(__file__), "..")
    for name, mode_token in (("local-ci.sh", "--mode"), ("local-ci.ps1", "$Mode")):
        with open(os.path.join(root, "scripts", name), encoding="utf-8") as f:
            content = f.read()
        assert mode_token in content
        assert "ORCHESTUNE_LOCAL_CI_MODE" in content
        assert "select_impacted_tests.py" in content
        assert "--ci-mode" in content
        assert "--selection-basis-json" in content


def test_ci_workflow_triggers_on_main_and_parent_pull_requests():
    """CI must run on pull requests targeting main and EPIC parent/** branches."""
    workflow_path = os.path.join(
        os.path.dirname(__file__), "..", ".github", "workflows", "ci.yml"
    )
    with open(workflow_path, encoding="utf-8") as f:
        workflow = yaml.safe_load(f)

    # PyYAML (YAML 1.1) parses bare `on` as boolean True.
    triggers = workflow.get("on") if "on" in workflow else workflow[True]
    pr_branches = triggers["pull_request"]["branches"]
    assert "main" in pr_branches
    assert "parent/**" in pr_branches


def test_ci_workflow_configures_pr_concurrency_cancellation():
    """PR runs should cancel superseded runs in-progress without cancelling main pushes."""
    workflow_path = os.path.join(
        os.path.dirname(__file__), "..", ".github", "workflows", "ci.yml"
    )
    with open(workflow_path, encoding="utf-8") as f:
        workflow = yaml.safe_load(f)

    concurrency = workflow.get("concurrency")
    assert isinstance(concurrency, dict), "concurrency block is missing in ci.yml"
    assert "github.workflow" in concurrency.get("group", "")
    assert "github.event.pull_request.number" in concurrency.get("group", "")
    cancel_expr = str(concurrency.get("cancel-in-progress", ""))
    assert "github.event_name == 'pull_request'" in cancel_expr
