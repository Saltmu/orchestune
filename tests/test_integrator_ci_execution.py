"""Integrator CI environment isolation and same-cycle dependency preparation.

The temporary merge worktree's CI must not write the parent task's CI evidence,
resolve its base from the parent task, or reuse the parent dispatcher's report.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from orchestune.infra.git_cli import run_git
from orchestune.infra.managed_process import (
    ManagedProcessResult,
    ManagedProcessSpec,
    ProcessOutcome,
)
from orchestune.infra.python_env import DEPENDENCY_STAGE
from orchestune.integrator.ci_execution import (
    CI_STAGE,
    prepare_environment,
    run_ci_stages,
)
from orchestune.integrator.git_ops import IntegrationMerger
from orchestune.integrator.timeout_policy import IntegrationExecutionPolicy
from orchestune.models import Task
from orchestune.task_branch_resolution import (
    CanonicalBranchState,
    TaskBranchResolution,
)
from tests.conftest import make_task

LEAKED = {
    "ORCHESTUNE_LOCAL_CI_MODE": "fast",
    "ORCHESTUNE_ISSUE_NUMBER": "2115",
    "ORCHESTUNE_EXPECTED_HEAD": "parent-head",
    "ORCHESTUNE_DISPATCH_REPORT_PATH": "/parent/report.json",
    "ORCHESTUNE_CHILD_REVIEW_GATE": "required",
    "ORCHESTUNE_CI_EVIDENCE_PATH": "/parent/evidence.json",
    "ORCHESTUNE_ROUTINE_TOKEN": "secret",
    "ORCHESTUNE_FUTURE_FLAG": "1",
}
RESOURCE_ENV = {
    "ORCHESTUNE_TEST_WORKERS": "4",
    "ORCHESTUNE_SHARED_MYPY_CACHE": "1",
    "ORCHESTUNE_LOCAL_CI_TIMING": "1",
}


class RecordingRunner:
    """Succeed every managed command and remember its spec."""

    def __init__(self) -> None:
        self.calls: list[ManagedProcessSpec] = []

    def run(self, spec: ManagedProcessSpec) -> ManagedProcessResult:
        self.calls.append(spec)
        return ManagedProcessResult(
            outcome=ProcessOutcome.SUCCESS,
            stage=spec.stage,
            returncode=0,
            elapsed_seconds=0.0,
            timeout_seconds=spec.timeout_seconds,
            stop_confirmed=True,
        )


@pytest.fixture
def leaked_parent_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in LEAKED.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("KEEP_ME", "kept")


def _repository(tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    return tmp_path


def _orchestune_keys(env: dict[str, str]) -> list[str]:
    return sorted(
        key for key in env if key.startswith("ORCHESTUNE_") and key not in RESOURCE_ENV
    )


@pytest.mark.usefixtures("leaked_parent_env")
def test_prepared_environment_drops_every_orchestune_variable(tmp_path: Path):
    repository = _repository(tmp_path)

    env, failure = prepare_environment(
        repository,
        repository,
        policy=IntegrationExecutionPolicy(),
        runner=RecordingRunner(),
    )

    assert failure is None
    assert _orchestune_keys(env) == []
    assert env["KEEP_ME"] == "kept"
    assert env["PYTHON_KEYRING_BACKEND"] == "keyring.backends.null.Keyring"


@pytest.mark.usefixtures("leaked_parent_env")
def test_dependency_and_ci_stages_run_without_orchestune_variables(tmp_path: Path):
    repository = _repository(tmp_path)
    runner = RecordingRunner()

    result = run_ci_stages(
        ["./scripts/local-ci.sh"],
        repository,
        repository,
        policy=IntegrationExecutionPolicy(),
        runner=runner,
    )

    assert result.ok
    assert [spec.stage for spec in runner.calls] == [DEPENDENCY_STAGE, CI_STAGE]
    for spec in runner.calls:
        assert spec.env is not None
        assert _orchestune_keys(dict(spec.env)) == []
        assert spec.env["KEEP_ME"] == "kept"
    for name, value in LEAKED.items():
        assert os.environ[name] == value


@pytest.mark.usefixtures("leaked_parent_env")
def test_only_documented_ci_resource_overrides_reach_ci(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in RESOURCE_ENV.items():
        monkeypatch.setenv(name, value)
    repository = _repository(tmp_path)
    runner = RecordingRunner()

    result = run_ci_stages(
        ["./scripts/local-ci.sh"],
        repository,
        repository,
        policy=IntegrationExecutionPolicy(),
        runner=runner,
    )

    assert result.ok
    for spec in runner.calls:
        assert spec.env is not None
        assert {name: spec.env.get(name) for name in RESOURCE_ENV} == RESOURCE_ENV
        assert _orchestune_keys(dict(spec.env)) == []


def test_prepared_environment_drops_local_ci_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ORCHESTUNE_LOCAL_CI_MODE", "fast")
    repository = _repository(tmp_path)

    env, failure = prepare_environment(
        repository,
        repository,
        policy=IntegrationExecutionPolicy(),
        runner=RecordingRunner(),
    )

    assert failure is None
    assert "ORCHESTUNE_LOCAL_CI_MODE" not in env


@pytest.mark.parametrize("cache_override", [None, "explicit", "opt-out"])
def test_temporary_worktree_cache_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cache_override: str | None
) -> None:
    original = tmp_path / "original"
    original.mkdir()
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    monkeypatch.delenv("MYPY_CACHE_DIR", raising=False)
    monkeypatch.delenv("RUFF_CACHE_DIR", raising=False)
    monkeypatch.delenv("ORCHESTUNE_SHARED_MYPY_CACHE", raising=False)
    expected = {
        "MYPY_CACHE_DIR": str(original / ".mypy_cache"),
        "RUFF_CACHE_DIR": str(original / ".ruff_cache"),
    }
    if cache_override == "explicit":
        for name in expected:
            expected[name] = str(tmp_path / name)
            monkeypatch.setenv(name, expected[name])
    if cache_override == "opt-out":
        monkeypatch.setenv("ORCHESTUNE_SHARED_MYPY_CACHE", "0")
        del expected["MYPY_CACHE_DIR"]

    env, failure = prepare_environment(
        worktree,
        original,
        policy=IntegrationExecutionPolicy(),
        runner=RecordingRunner(),
    )

    assert failure is None
    assert {
        name: env[name] for name in ("MYPY_CACHE_DIR", "RUFF_CACHE_DIR") if name in env
    } == expected


@pytest.mark.parametrize(
    ("changed_manifest", "expected_stages"),
    [
        (None, [DEPENDENCY_STAGE, CI_STAGE, CI_STAGE]),
        ("pyproject.toml", [DEPENDENCY_STAGE, CI_STAGE, DEPENDENCY_STAGE, CI_STAGE]),
        ("uv.lock", [DEPENDENCY_STAGE, CI_STAGE, DEPENDENCY_STAGE, CI_STAGE]),
    ],
)
def test_cycle_syncs_again_only_when_dependency_manifests_change(
    tmp_path: Path,
    changed_manifest: str | None,
    expected_stages: list[str],
) -> None:
    """Two CI runs in one merger cycle share the fingerprint state.

    The second run skips ``uv sync`` only when neither manifest changed;
    a merged task that touched ``pyproject.toml`` or ``uv.lock`` forces a
    re-sync (fail-closed).
    """
    repository = _repository(tmp_path)
    (repository / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    runner = RecordingRunner()
    merger = IntegrationMerger(repository, repository, ["ci"], process_runner=runner)

    assert merger.run_ci_stages().ok
    if changed_manifest is not None:
        with (repository / changed_manifest).open("a", encoding="utf-8") as file:
            file.write("# second task\n")
    assert merger.run_ci_stages().ok

    assert [spec.stage for spec in runner.calls] == expected_stages


@pytest.mark.integration
def test_merging_two_tasks_syncs_dependencies_exactly_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _repository(tmp_path)
    (repository / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    runner = RecordingRunner()
    merger = IntegrationMerger(repository, repository, ["ci"], process_runner=runner)

    run_git(["init", "-b", "main"], cwd=repository)
    merger.ensure_git_identity()
    run_git(["add", "."], cwd=repository)
    run_git(["commit", "-m", "base"], cwd=repository)
    tasks = [make_task(1), make_task(2)]
    for task in tasks:
        run_git(["checkout", "-b", task.subtask_id, "main"], cwd=repository)
        path = repository / task.subtask_id
        with path.open("a", encoding="utf-8") as file:
            file.write("# child task\n")
        run_git(["add", "."], cwd=repository)
        run_git(["commit", "-m", task.subtask_id], cwd=repository)
    run_git(["checkout", "main"], cwd=repository)

    def fetch_task(
        task: Task, _base_branch: str
    ) -> tuple[TaskBranchResolution, bool, str, str]:
        resolution = merger.branch_resolver.resolve(
            task.issue_number, task.subtask_id, CanonicalBranchState.PRESENT
        )
        source_sha = run_git(
            ["rev-parse", task.subtask_id], cwd=repository
        ).stdout.strip()
        return resolution, False, source_sha, ""

    monkeypatch.setattr(merger, "_resolve_and_fetch_task_branch", fetch_task)

    merged, failed, blocked, *_ = merger.merge_and_test_tasks(tasks, "main", apply=True)

    assert merged == [task.subtask_id for task in tasks]
    assert failed == blocked == []
    stages = [spec.stage for spec in runner.calls]
    assert stages.count(DEPENDENCY_STAGE) == 1


def test_skipped_sync_still_configures_the_virtualenv(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    runner = RecordingRunner()
    merger = IntegrationMerger(repository, repository, ["ci"], process_runner=runner)

    assert merger.run_ci_stages().ok
    venv = repository / ".venv"
    (venv / "bin").mkdir(parents=True)
    assert merger.run_ci_stages().ok

    assert [spec.stage for spec in runner.calls] == [
        DEPENDENCY_STAGE,
        CI_STAGE,
        CI_STAGE,
    ]
    env = runner.calls[-1].env
    assert env is not None
    assert env["VIRTUAL_ENV"] == str(venv.resolve())
    assert env["PATH"].split(os.pathsep)[0] == str((venv / "bin").resolve())


def test_manifest_that_cannot_be_fingerprinted_forces_sync(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    runner = RecordingRunner()
    merger = IntegrationMerger(repository, repository, ["ci"], process_runner=runner)

    assert merger.run_ci_stages().ok
    (repository / "uv.lock").mkdir()
    assert merger.run_ci_stages().ok

    assert [spec.stage for spec in runner.calls] == [
        DEPENDENCY_STAGE,
        CI_STAGE,
        DEPENDENCY_STAGE,
        CI_STAGE,
    ]


def test_sync_that_updates_lockfile_tracks_the_installed_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _repository(tmp_path)
    lockfile = repository / "uv.lock"
    runner = RecordingRunner()
    run = runner.run

    def sync_updates_lockfile(spec: ManagedProcessSpec) -> ManagedProcessResult:
        if not runner.calls and spec.stage == DEPENDENCY_STAGE:
            lockfile.touch()
        return run(spec)

    monkeypatch.setattr(runner, "run", sync_updates_lockfile)
    merger = IntegrationMerger(repository, repository, ["ci"], process_runner=runner)

    assert merger.run_ci_stages().ok
    assert merger.run_ci_stages().ok
    # A rollback can restore the original lockfile while leaving the venv intact.
    lockfile.unlink()
    assert merger.run_ci_stages().ok
    assert [spec.stage for spec in runner.calls] == [
        DEPENDENCY_STAGE,
        CI_STAGE,
        CI_STAGE,
        DEPENDENCY_STAGE,
        CI_STAGE,
    ]
