"""Shared test factories and default test isolation fixtures."""

from __future__ import annotations

import contextlib
import functools
import os
import subprocess
import tempfile
import threading
import uuid
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.scoring import Task
from orchestune.forge import BootstrapResult, Forge, GitHubForge
from orchestune.infra.git_cli import (
    DANGEROUS_GIT_ENV_VARS,
)
from orchestune.infra.git_cli import (
    get_clean_git_env as get_clean_git_env,
)
from orchestune.integrator.types import IntegratorConfig
from orchestune.models import IssueRecord, PrRecord
from tests.fake_forge_support import FakeForge
from tests.forge_event_support import (
    install_event_comment_store,
)
from tests.git_repo_test_support import (
    clone_template_git_repo,
    create_template_git_repo,
)
from tests.suite_collection_support import (
    _HEAVY_TEST_MODULE_PRIORITY as _HEAVY_TEST_MODULE_PRIORITY,
)
from tests.suite_collection_support import (
    order_and_classify,
)

pytest_plugins = [
    "tests.process_runner_support",
    "tests.test_provisioning_support",
    "tests.claim_helpers",
    "tests.environment_support",
    "tests.github_isolation",
    "tests.hypothesis_profiles",
]

GIT_ENV_VARS_TO_CLEAR = DANGEROUS_GIT_ENV_VARS


def __getattr__(name: str) -> Any:
    if name == "_github_isolation_workspace":
        from tests.github_isolation import _github_isolation_workspace

        return _github_isolation_workspace
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# ---------------------------------------------------------------------------
# Git environment capability probes
#
# Some environments harden git so that repository hooks never execute and
# repository-local receive configuration is ignored (for example a wrapper
# that forces core.hooksPath=/dev/null). Tests that depend on those
# capabilities skip with a reason in such environments and run unchanged
# everywhere else. Each probe checks the behaviour against scratch
# repositories under the same clean git env the tests use, and is cached
# for the whole test session.
# ---------------------------------------------------------------------------


def _probe_git(
    env: dict[str, str], cwd: Path, *args: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _scratch_origin_and_worker(root: Path, env: dict[str, str]) -> tuple[Path, Path]:
    """Create a bare origin and a worker clone with one commit on main."""
    origin = root / "origin.git"
    worker = root / "worker"
    setup = [
        (root, ["init", "--bare", str(origin)]),
        (root, ["init", "-b", "main", str(worker)]),
        (worker, ["config", "user.name", "Probe User"]),
        (worker, ["config", "user.email", "probe@example.com"]),
        (worker, ["remote", "add", "origin", str(origin)]),
    ]
    for cwd, args in setup:
        if _probe_git(env, cwd, *args).returncode != 0:
            raise RuntimeError(f"probe setup failed: git {' '.join(args)}")
    (worker / "probe.txt").write_text("probe\n", encoding="utf-8")
    for args in (
        ["add", "probe.txt"],
        ["commit", "-m", "probe"],
        ["push", "-u", "origin", "main"],
    ):
        if _probe_git(env, worker, *args).returncode != 0:
            raise RuntimeError(f"probe setup failed: git {' '.join(args)}")
    return origin, worker


def _probe_push_rejected(mutate: Callable[[Path, Path, dict[str, str]], None]) -> bool:
    """True when a push that ``mutate`` arms the remote to refuse is refused."""
    env = get_clean_git_env()
    try:
        with tempfile.TemporaryDirectory() as td:
            origin, worker = _scratch_origin_and_worker(Path(td), env)
            mutate(origin, worker, env)
            (worker / "probe2.txt").write_text("probe2\n", encoding="utf-8")
            if _probe_git(env, worker, "add", "probe2.txt").returncode != 0:
                return False
            if _probe_git(env, worker, "commit", "-m", "probe2").returncode != 0:
                return False
            return _probe_git(env, worker, "push", "origin", "main").returncode != 0
    except (OSError, RuntimeError):
        return False


@functools.lru_cache(maxsize=1)
def git_hooks_execute() -> bool:
    """True when a pre-receive hook installed in a bare repo rejects a push."""

    def install_rejecting_hook(origin: Path, worker: Path, env: dict[str, str]) -> None:
        del worker, env
        hook = origin / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)

    return _probe_push_rejected(install_rejecting_hook)


@functools.lru_cache(maxsize=1)
def git_receive_deny_deletes_honored() -> bool:
    """True when receive.denyDeletes=true on the remote refuses a deletion."""
    env = get_clean_git_env()
    try:
        with tempfile.TemporaryDirectory() as td:
            origin, worker = _scratch_origin_and_worker(Path(td), env)
            if _probe_git(env, worker, "checkout", "-b", "side").returncode != 0:
                return False
            if _probe_git(env, worker, "push", "origin", "side").returncode != 0:
                return False
            if (
                _probe_git(
                    env, origin, "config", "receive.denyDeletes", "true"
                ).returncode
                != 0
            ):
                return False
            return _probe_git(env, worker, "push", "origin", ":side").returncode != 0
    except (OSError, RuntimeError):
        return False


@functools.lru_cache(maxsize=1)
def git_receive_advertise_atomic_honored() -> bool:
    """True when receive.advertiseAtomic=false makes --atomic pushes fail."""

    def disable_atomic(origin: Path, worker: Path, env: dict[str, str]) -> None:
        del worker
        _probe_git(env, origin, "config", "receive.advertiseAtomic", "false")

    env = get_clean_git_env()
    try:
        with tempfile.TemporaryDirectory() as td:
            origin, worker = _scratch_origin_and_worker(Path(td), env)
            disable_atomic(origin, worker, env)
            (worker / "probe2.txt").write_text("probe2\n", encoding="utf-8")
            if _probe_git(env, worker, "add", "probe2.txt").returncode != 0:
                return False
            if _probe_git(env, worker, "commit", "-m", "probe2").returncode != 0:
                return False
            result = _probe_git(
                env,
                worker,
                "push",
                "--atomic",
                "origin",
                "main:refs/heads/probe-a",
                "main:refs/heads/probe-b",
            )
            return result.returncode != 0
    except (OSError, RuntimeError):
        return False


@functools.lru_cache(maxsize=1)
def git_hooks_path_usable() -> bool:
    """True when the resolved hooks dir is a writable directory."""
    env = get_clean_git_env()
    try:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            if _probe_git(env, Path(td), "init", str(repo)).returncode != 0:
                return False
            result = _probe_git(env, repo, "rev-parse", "--git-path", "hooks")
            if result.returncode != 0:
                return False
            hooks_dir = Path(result.stdout.strip())
            if not hooks_dir.is_absolute():
                hooks_dir = repo / hooks_dir
            if hooks_dir.exists() and not hooks_dir.is_dir():
                return False
            hooks_dir.mkdir(parents=True, exist_ok=True)
            probe_file = hooks_dir / ".orchestune-probe"
            probe_file.write_text("", encoding="utf-8")
            probe_file.unlink()
            return True
    except OSError:
        return False


def require_git_hooks() -> None:
    if not git_hooks_execute():
        pytest.skip(
            "git hooks do not execute in this environment "
            "(e.g. core.hooksPath is forced elsewhere)"
        )


def require_git_receive_deny_deletes() -> None:
    if not git_receive_deny_deletes_honored():
        pytest.skip("receive.denyDeletes is not honored in this git environment")


def require_git_receive_advertise_atomic() -> None:
    if not git_receive_advertise_atomic_honored():
        pytest.skip("receive.advertiseAtomic is not honored in this git environment")


def require_git_hooks_path() -> None:
    if not git_hooks_path_usable():
        pytest.skip(
            "the git hooks path is not a usable directory in this environment "
            "(e.g. core.hooksPath points at /dev/null)"
        )


@pytest.fixture(scope="session", autouse=True)
def _install_github_guards_session() -> Iterator[None]:
    """Install session-wide GitHub isolation stdlib/subprocess guards."""
    from tests.github_isolation import _install_guards

    mp = pytest.MonkeyPatch()
    _install_guards(mp.setattr)
    try:
        yield
    finally:
        mp.undo()


@pytest.fixture(autouse=True)
def github_access_isolation(
    request: pytest.FixtureRequest,
    _isolate_github_env: None,
) -> Iterator[Any]:
    """Guard every test and inherited Python/shell child against live GitHub access."""
    from tests.github_isolation import (
        _BIN_ENV,
        _LOG_ENV,
        _PROCESS_ENV,
        _PROJECT_ENV,
        _PYTHON_ENV,
        GitHubAccessMonitor,
    )

    workspace = request.getfixturevalue("_github_isolation_workspace")
    project_root = workspace.project_root
    log_path = workspace.scratch / f"blocked-{uuid.uuid4().hex}.log"
    env_updates = {
        _LOG_ENV: str(log_path),
        _PROCESS_ENV: "parent",
        _BIN_ENV: str(workspace.bin_dir),
        _PYTHON_ENV: str(workspace.python_dir),
        _PROJECT_ENV: str(project_root),
        "GH_CONFIG_DIR": str(workspace.config_dir),
        "PATH": os.pathsep.join(
            filter(None, (str(workspace.bin_dir), os.environ.get("PATH", "")))
        ),
        "PYTHONPATH": os.pathsep.join(
            filter(
                None,
                (
                    str(workspace.python_dir),
                    str(project_root),
                    os.environ.get("PYTHONPATH", ""),
                ),
            )
        ),
    }
    saved_env = {k: os.environ.get(k) for k in env_updates}
    os.environ.update(env_updates)

    monitor = GitHubAccessMonitor(log_path)
    try:
        yield monitor
    finally:
        try:
            monitor.assert_expected()
        finally:
            for k, prev in saved_env.items():
                if prev is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = prev
            try:
                workspace.cleanup_log(log_path)
                workspace.reset_config_dir()
            except OSError:
                pass


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Give every collected test exactly one mutually exclusive suite marker and order items."""
    order_and_classify(items)


def make_task(issue_number: int = 1, **overrides: Any) -> Task:
    """Create a Task with valid defaults; override only fields relevant to a test."""
    values: dict[str, Any] = {
        "issue_number": issue_number,
        "subtask_id": f"task-{issue_number}",
        "footprint": ("src/foo.py",),
        "symbols": (),
        "risk": False,
        "priority": "medium",
        "progress_partial": False,
        "status_labels": ("status:queued",),
        "created_at": "2026-01-01T00:00:00+00:00",
        "depends_on": (),
        # #799: `make_issue`のparentデフォルト（`{"number": 100}`）と揃える。
        # 依存解決は`(parent_number, subtask_id)`でスコープするため、これが
        # 揃っていないと`make_task`で組んだ`depends_on`が既定では一切
        # 解決できない。
        "parent_number": 100,
    }
    values.update(overrides)
    return Task(**values)


def make_issue(number: int = 1, **overrides: Any) -> IssueRecord:
    """Create an IssueRecord containing a valid Footprint YAML block by default."""
    footprint = tuple(overrides.pop("footprint", ("src/foo.py",)))
    symbols = tuple(overrides.pop("symbols", ("foo.Foo",)))
    depends_on = tuple(overrides.pop("depends_on", ()))
    subtask_id = overrides.pop("subtask_id", f"task-{number}")
    footprint_lines = "\n".join(f"  - {item}" for item in footprint) or "  []"
    symbols_lines = "\n".join(f"  - {item}" for item in symbols) or "  []"
    depends_on_lines = "\n".join(f"  - {item}" for item in depends_on) or "  []"
    body = overrides.pop(
        "body",
        "\n".join(
            (
                "## Footprint",
                "```yaml",
                f"subtask_id: {subtask_id}",
                "footprint:",
                footprint_lines,
                "symbols:",
                symbols_lines,
                "depends_on:",
                depends_on_lines,
                "```",
                "",
            )
        ),
    )
    values: dict[str, Any] = {
        "number": number,
        "title": f"Test Issue {number}",
        "body": body,
        "labels": ("status:queued",),
        "created_at": "2026-01-01T00:00:00+00:00",
        "parent": {"number": 100},
    }
    values.update(overrides)
    return IssueRecord(**values)


def make_done_issue(number: int = 1, **overrides: Any) -> IssueRecord:
    """Create a `status:done` child IssueRecord for Integrator tests.

    Footprint/symbols default to empty so the parsed `Task` carries only the
    `subtask_id`/`depends_on` that integration ordering actually depends on.
    """
    values: dict[str, Any] = {
        "labels": ("status:done",),
        "footprint": (),
        "symbols": (),
        "parent": {"number": 100, "state": "OPEN"},
    }
    values.update(overrides)
    return make_issue(number, **values)


def make_pr(number: int = 1, **overrides: Any) -> PrRecord:
    """Create a PrRecord with a conventional issue branch by default."""
    values: dict[str, Any] = {
        "number": number,
        "head_ref": f"claude/issue-{number}-task-{number}",
        "changed_files": (),
    }
    values.update(overrides)
    return PrRecord(**values)


@pytest.fixture
def fake_forge(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """A configurable Forge double injected into dispatcher configs that request it."""
    forge = MagicMock(spec=Forge)
    install_event_comment_store(forge)  # #820: bounded + retry-budget comments
    # RepoAdminForge
    forge.check_auth.return_value = None
    forge.list_existing_label_names.return_value = set()
    forge.ensure_labels.return_value = BootstrapResult((), ())
    # IssueForge
    forge.list_issues_by_label.return_value = []
    forge.list_sub_issues.return_value = []
    forge.find_issues_by_parent_metadata.return_value = []

    def list_sub_issues_from_status_queries(_parent_issue_number):
        """Adapt legacy status-query fixtures to the parent-child Forge API."""
        if configured := forge.list_sub_issues.return_value:
            return configured
        labels = (
            "status:queued",
            "external-lock",
            "status:in-progress",
            "status:blocked",
            "status:done",
            "status:not-needed",
        )
        by_number = {}
        for label in labels:
            for issue in forge.list_issues_by_label(label, state="all"):
                by_number[issue.number] = issue
        return list(by_number.values())

    forge.list_sub_issues.side_effect = list_sub_issues_from_status_queries
    forge.get_issue_labels.return_value = ()
    forge.get_issue.return_value = None
    forge.get_issue_state.return_value = "OPEN"
    forge.get_issue_state_and_labels.return_value = ("OPEN", ())
    forge.get_issue_last_reopened_at.return_value = None
    forge.get_label_actor.return_value = ""
    forge.get_actor_permission.return_value = "none"
    forge.list_comments.return_value = []
    forge.get_authenticated_user.return_value = "bot"
    forge.find_open_issues_by_exact_title.return_value = []
    forge.find_issues_by_parent_metadata.return_value = []
    forge.find_open_epic_issues.return_value = []
    forge.create_issue.return_value = 1
    # PullRequestForge
    forge.list_open_prs.return_value = []
    forge.list_prs.return_value = []
    forge.create_pull_request.return_value = 1
    forge.branch_exists.return_value = True
    forge.is_branch_merged_into.return_value = False
    forge.is_current_branch_tip_merged_into.return_value = False
    forge.get_current_branch_tip_sha_if_merged_into.return_value = None
    forge.get_merged_pr_timestamp.return_value = None
    forge.is_merge_commit_reachable_from.return_value = True
    forge.list_merged_prs_for_base.return_value = []

    original_init = DispatcherConfig.__init__

    def init_with_fake_forge(
        config: DispatcherConfig, *args: Any, **kwargs: Any
    ) -> None:
        kwargs.setdefault("forge", forge)
        original_init(config, *args, **kwargs)

    monkeypatch.setattr(DispatcherConfig, "__init__", init_with_fake_forge)
    return forge


_CLAIM_WORKSPACE_STUB_TESTS = frozenset(
    {
        "test_dispatch_launch_basic.py",
        "test_dispatch_launch_persistence.py",
        "test_dispatch_launch_persistence_crash_safety.py",
        "test_dispatch_launch_attempts.py",
        "test_dispatch_cycle.py",
        # #943: these exercise `run_dispatch_cycle` end-to-end (real launch path,
        # now claim_task-backed) against a plain `tmp_path` that is not a real git
        # checkout; they need the same workspace/git-fetch stubbing as above.
        "test_dispatch_cycle_completion.py",
        "test_dispatch_rebase_stacking.py",
        "test_dispatcher_pipeline.py",
        "test_execution_profile_e2e.py",
        "test_dispatch_cycle_reconciliation_flow.py",
    }
)


_claim_workspace_stub_tmp_path: Path | None = None


@pytest.fixture(scope="session", autouse=True)
def _install_claim_workspace_stubs_session() -> Iterator[None]:
    """Install session-wide claim workspace git repo wrappers controlled by per-test tmp_path."""
    from orchestune.claim import service as claim_service
    from orchestune.claim import workspace as claim_workspace
    from orchestune.infra.git_cli import GitResult

    orig_get_git_repository_paths = claim_workspace.get_git_repository_paths
    orig_run_git = claim_service.run_git

    def _get_git_repository_paths_wrapper(*args: Any, **kwargs: Any) -> Any:
        if _claim_workspace_stub_tmp_path is not None:
            return (
                _claim_workspace_stub_tmp_path,
                _claim_workspace_stub_tmp_path / ".git",
            )
        return orig_get_git_repository_paths(*args, **kwargs)

    def _run_git_wrapper(*args: Any, **kwargs: Any) -> Any:
        if _claim_workspace_stub_tmp_path is not None:
            return GitResult(returncode=0, stdout="", stderr="")
        return orig_run_git(*args, **kwargs)

    with (
        patch.object(
            claim_workspace,
            "get_git_repository_paths",
            _get_git_repository_paths_wrapper,
        ),
        patch.object(
            claim_service,
            "run_git",
            _run_git_wrapper,
        ),
    ):
        yield


@pytest.fixture(autouse=True)
def stub_claim_workspace_git_repo(
    request: pytest.FixtureRequest,
) -> Iterator[None]:
    """#943: dispatchのlaunchがclaim_task経由になったことで、これらのテストは
    `orchestune.claim.workspace.resolve_claim_workspace`（内部で
    `get_git_repository_paths`によるgit rev-parse呼び出しを伴う）と、claimの
    `git fetch origin`（`orchestune.claim.service`内の`run_git`呼び出し）も
    通過するようになった。

    これらのテストの多くは`orchestune.infra.git_cli.subprocess.run`を汎用的な
    `MagicMock(returncode=0, stdout="", stderr="")`でグローバルに差し替えており
    （同じ`subprocess`モジュールオブジェクト経由で`orchestune.infra.git_cli.run_git`
    にも波及する）、`rev-parse --show-toplevel --git-common-dir`の空stdoutは
    `get_git_repository_paths`の`RuntimeError`を招く。さらに実プロセスのcwdから
    解決される`primary_root`は、これらのテストが`config.worktree_root`/
    `config.run_state_path`として使う`tmp_path`とも一致しない。一部のテストは
    `worktree_ops.preparation.local_or_remote_branch_exists`のみを個別にモックし、
    subprocessを汎用的には差し替えて
    いないため、claimの`git fetch origin`はreal git（リモートoriginを持たない
    `tmp_path`）に対して実行され失敗する。
    `get_git_repository_paths`をこのモジュール境界でスタブして`tmp_path`を
    リポジトリrootとして返し（claimが解決するworktree_rootをテストの既存の
    `tmp_path`前提と一致させる）、`orchestune.claim.service.run_git`（claimの
    fetchステップのみ。共有worktree準備のgit呼び出しは各テスト個別のモックのまま）
    を常に成功させる。
    """
    if request.path.name not in _CLAIM_WORKSPACE_STUB_TESTS:
        yield
        return

    global _claim_workspace_stub_tmp_path
    prev = _claim_workspace_stub_tmp_path
    _claim_workspace_stub_tmp_path = request.getfixturevalue("tmp_path")
    try:
        yield
    finally:
        _claim_workspace_stub_tmp_path = prev


def real_claim_fn(config: DispatcherConfig) -> Callable[[Any, str], Any]:
    """#943: `orchestune.dispatch.launch.service`はL2、`orchestune.claim.service`はL3の
    ため、本番コードは`orchestune.dispatch.cycle.actions`（L3）でclaim_taskを
    束縛したcallableをDIで渡す（`tests/test_architecture.py`のレイヤー境界を
    参照）。テストは同じ理由で`_apply_task_launches`/`LaunchContext`へ
    `claim_fn=`を明示的に渡す必要があるため、本番と同じ束縛をここに集約する。
    """

    def _claim_fn(request: Any, default_base: str) -> Any:
        from orchestune.claim.service import claim_task

        return claim_task(
            request,
            apply=True,
            forge=config.resolved_forge,
            default_base=default_base,
        )

    return _claim_fn


def register_task_issue(
    issue_number: int,
    subtask_id: str,
    forge: MagicMock | None = None,
    **overrides: Any,
) -> None:
    """#943: dispatch launchはclaim_taskを経由してforgeからIssueを再取得する
    ようになったため、`_apply_task_launches`を通す既存テストが引き続き成功する
    には、テストが手で組み立てた`Task`と一致するIssueRecord（同じsubtask_id/
    status:queuedラベル）が共有fake forgeへ登録されている必要がある。純粋な
    decide層テスト（forgeを使わない、または`spec=Forge`のMagicMockでない
    forgeを使う）では何もしない。"""
    if not isinstance(forge, MagicMock):
        return
    try:
        existing = forge.get_issue.side_effect
    except AttributeError:
        return
    registry = (
        existing.__self__
        if callable(existing) and hasattr(existing, "__self__")
        else None
    )
    if not isinstance(registry, dict):
        registry = {}
        forge.get_issue.side_effect = registry.get
    if issue_number in registry:
        return
    # #943: 空のfootprintはclaimのpreflight(`_resolve_reservation_kind`)から
    # reservation_kind=repository（全面予約）として扱われ、他issueの並行起動を
    # すべてブロックしてしまう。これらのテストの`Task`は`footprint=()`のまま
    # 複数タスクを同時に起動する前提のものが多いため、登録するIssue側には
    # 実際の予約範囲を狭めるダミーのfootprintをissueごとに用意する。
    registry[issue_number] = make_issue(
        number=issue_number,
        subtask_id=subtask_id,
        footprint=overrides.pop("footprint", (f"src/task-{issue_number}.py",)),
        depends_on=overrides.pop("depends_on", ()),
        **overrides,
    )


@pytest.fixture
def in_memory_forge() -> FakeForge:
    """An in-memory FakeForge instance tracking real state for tests."""
    return FakeForge()


def _completed(args: Sequence[str] | None = None, stdout: Any = "") -> Any:
    return subprocess.CompletedProcess(
        args=list(args or []), returncode=0, stdout=stdout, stderr=""
    )


def _default_git_completed(args: Sequence[str]) -> Any:
    """Default successful git output used by integration doubles.

    Child integration now resolves the fetched remote ref to an immutable SHA,
    so the generic fake must provide a valid result for that plumbing command.
    """
    if (
        len(args) >= 4
        and args[:3] == ["git", "rev-parse", "--verify"]
        and str(args[3]).startswith("origin/")
    ):
        return _completed(args, stdout="a" * 40 + "\n")
    if args[:3] == ["git", "merge-base", "--is-ancestor"]:
        # #827: default to "not yet an ancestor" (git's exit code 1) so the
        # normal fetch->merge->CI path still runs by default; a test that
        # wants to exercise the already-integrated no-op-merge short-circuit
        # stubs this command explicitly.
        return subprocess.CompletedProcess(
            args=list(args), returncode=1, stdout="", stderr=""
        )
    return _completed(args)


@dataclass
class IntegratorEnv:
    """All external edges of an `Integrator.run()` replaced by doubles.

    Integrator tests otherwise repeat a six-to-eight deep `@patch` stack plus
    the same default return values; this collects them behind one fixture so a
    test only spells out the behaviour it is actually asserting on.
    """

    run: MagicMock
    list_issues_by_label: MagicMock
    list_open_prs: MagicMock
    create_pull_request: MagicMock
    merge_pull_request: MagicMock
    close_issue: MagicMock
    add_label: MagicMock
    remove_label: MagicMock
    add_comment: MagicMock
    is_current_branch_tip_merged_into: MagicMock
    is_merge_commit_reachable_from: MagicMock
    current_branch_tip_sha_if_merged_into: MagicMock
    delete_branch: MagicMock
    branch_exists: MagicMock
    get_issue_labels: MagicMock
    ensure_labels: MagicMock
    create_issue_comment: MagicMock = None  # type: ignore[assignment]
    list_all_issue_comments: MagicMock = None  # type: ignore[assignment]

    def set_done_issues(
        self,
        *issues: IssueRecord,
        done: Sequence[IssueRecord] | None = None,
    ) -> None:
        """Answer the `status:done` lookup and the DAG-building label lookups.

        `done` overrides only the `status:done` answer, which lets a test hand
        back a deliberately unsorted list to prove topological ordering.
        """
        done_issues = list(done) if done is not None else list(issues)
        all_issues = list(issues)
        self.list_issues_by_label.side_effect = (
            lambda label, *a, **k: done_issues if label == "status:done" else all_issues
        )

    def stub_git(self, handler: Callable[[list[str]], Any]) -> None:
        """Route `subprocess.run` through `handler`, defaulting to success.

        `handler` returns `None` for every command it does not care about.
        """

        def side_effect(args: list[str], **kwargs: Any) -> Any:
            if (
                len(args) >= 4
                and args[:3] == ["git", "rev-parse", "--verify"]
                and str(args[3]).startswith("origin/")
            ):
                return _default_git_completed(args)
            result = handler(args)
            return _default_git_completed(args) if result is None else result

        self.run.side_effect = side_effect

    def fail_git(
        self,
        matches: Callable[[list[str]], bool],
        *,
        stderr: Any = b"",
        output: Any = None,
    ) -> None:
        """Raise `CalledProcessError` for the commands `matches` selects."""

        def handler(args: list[str]) -> Any:
            if matches(args):
                raise subprocess.CalledProcessError(
                    returncode=1, cmd=args, output=output, stderr=stderr
                )
            return None

        self.stub_git(handler)

    def calls_with(self, *tokens: str) -> list[Any]:
        """Recorded `subprocess.run` calls whose argv contains every token."""
        return [
            call
            for call in self.run.call_args_list
            if all(token in call.args[0] for token in tokens)
        ]

    def call_index(self, call: Any) -> int:
        """Position of a recorded call, for asserting relative ordering."""
        return self.run.call_args_list.index(call)


@pytest.fixture
def integrator_env(
    fake_forge: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> Iterator[IntegratorEnv]:
    from orchestune.infra.git_cli import ConditionalBranchDeletionResult

    original_init = IntegratorConfig.__init__

    def init_with_fake_forge(
        config: IntegratorConfig, *args: Any, **kwargs: Any
    ) -> None:
        kwargs.setdefault("forge", fake_forge)
        kwargs.setdefault("child_review_gate", "off")
        kwargs.setdefault("semantic_review_mode", "off")
        original_init(config, *args, **kwargs)

    monkeypatch.setattr(IntegratorConfig, "__init__", init_with_fake_forge)
    monkeypatch.setattr(
        "orchestune.integrator.automerge_step.delete_remote_branch_if_matches",
        lambda *args: ConditionalBranchDeletionResult.DELETED,
    )
    monkeypatch.setattr(
        "orchestune.integrator.child_issue_close.delete_remote_branch_if_matches",
        lambda *args: ConditionalBranchDeletionResult.DELETED,
    )
    with patch("orchestune.integrator.subprocess.run") as run:
        fake_forge.list_issues_by_label.side_effect = lambda label, *a, **k: []
        fake_forge.list_open_prs.return_value = []
        fake_forge.create_pull_request.return_value = 999
        fake_forge.is_current_branch_tip_merged_into.return_value = False
        fake_forge.is_merge_commit_reachable_from.return_value = False
        fake_forge.get_current_branch_tip_sha_if_merged_into.return_value = None
        fake_forge.branch_exists.return_value = True
        fake_forge.get_issue_labels.return_value = ()
        fake_forge.ensure_labels.return_value = BootstrapResult((), ())
        run.side_effect = lambda args, **kwargs: _default_git_completed(args)
        yield IntegratorEnv(
            run=run,
            list_issues_by_label=fake_forge.list_issues_by_label,
            list_open_prs=fake_forge.list_open_prs,
            create_pull_request=fake_forge.create_pull_request,
            merge_pull_request=fake_forge.merge_pull_request,
            close_issue=fake_forge.close_issue,
            add_label=fake_forge.add_label,
            remove_label=fake_forge.remove_label,
            add_comment=fake_forge.add_comment,
            is_current_branch_tip_merged_into=fake_forge.is_current_branch_tip_merged_into,
            is_merge_commit_reachable_from=fake_forge.is_merge_commit_reachable_from,
            current_branch_tip_sha_if_merged_into=fake_forge.get_current_branch_tip_sha_if_merged_into,
            delete_branch=fake_forge.delete_branch,
            branch_exists=fake_forge.branch_exists,
            get_issue_labels=fake_forge.get_issue_labels,
            ensure_labels=fake_forge.ensure_labels,
            create_issue_comment=fake_forge.create_issue_comment,
            list_all_issue_comments=fake_forge.list_all_issue_comments,
        )


@pytest.fixture
def gh_run() -> Iterator[MagicMock]:
    """`subprocess.run` as seen by `GitHubForge`, defaulting to empty success.

    `GitHubForge` contract tests only ever vary the captured stdout, so the
    fixture exposes `gh_run.stdout(payload)` instead of making each test
    rebuild a `CompletedProcess`.
    """
    with patch("orchestune.forge.subprocess.run") as run:
        run.return_value = _completed()
        run.stdout = lambda payload: run.configure_mock(
            return_value=_completed(stdout=payload)
        )
        run.stdout_sequence = lambda *payloads: run.configure_mock(
            side_effect=[_completed(stdout=payload) for payload in payloads]
        )
        yield run


@pytest.fixture
def forge() -> GitHubForge:
    """A real `GitHubForge`, used with `gh_run` to assert the gh CLI contract."""
    return GitHubForge()


_use_real_file_lock: bool = False
_use_real_lock_assertion: bool = False
_allow_real_forge: bool = False


@contextlib.contextmanager
def _in_memory_run_state_lock(
    lock_path: Path,
    *args: Any,
    **kwargs: Any,
) -> Iterator[None]:
    from orchestune.infra.process_utils import _get_run_state_lock_state

    norm_path = Path(lock_path).resolve()
    state = _get_run_state_lock_state(norm_path)
    current_thread = threading.get_ident()

    with state.cond:
        while state.owner_thread is not None and state.owner_thread != current_thread:
            state.cond.wait()
        if state.owner_thread == current_thread:
            state.count += 1
        else:
            state.owner_thread = current_thread
            state.count = 1
    try:
        yield
    finally:
        with state.cond:
            state.count -= 1
            if state.count == 0:
                state.owner_thread = None
                state.cond.notify_all()


@pytest.fixture(scope="session", autouse=True)
def _install_lock_stubs_session():
    """Install session-wide lock wrappers controlled by per-test flags."""
    from orchestune.dispatch.cycle import run as cycle_run
    from orchestune.integrator import coordinator as integrator_coordinator
    from orchestune.integrator import steps as integrator_steps
    from orchestune.ledger import run_state as ledger_run_state

    orig_run_state_lock = cycle_run.run_state_lock
    orig_coord_file_lock = integrator_coordinator.file_lock
    orig_steps_file_lock = integrator_steps.file_lock
    orig_assert_lock = ledger_run_state.assert_run_state_lock_held

    def _run_state_lock_wrapper(lock_path: Path, *args: Any, **kwargs: Any):
        if _use_real_file_lock:
            return orig_run_state_lock(lock_path, *args, **kwargs)
        return _in_memory_run_state_lock(lock_path, *args, **kwargs)

    def _coord_file_lock_wrapper(lock_path: Path, *args: Any, **kwargs: Any):
        if _use_real_file_lock:
            return orig_coord_file_lock(lock_path, *args, **kwargs)
        return contextlib.nullcontext()

    def _steps_file_lock_wrapper(lock_path: Path, *args: Any, **kwargs: Any):
        if _use_real_file_lock:
            return orig_steps_file_lock(lock_path, *args, **kwargs)
        return contextlib.nullcontext()

    def _assert_lock_wrapper(*args: Any, **kwargs: Any) -> None:
        if _use_real_lock_assertion:
            orig_assert_lock(*args, **kwargs)

    with (
        patch("orchestune.dispatch.cycle.run.run_state_lock", _run_state_lock_wrapper),
        patch("orchestune.integrator.coordinator.file_lock", _coord_file_lock_wrapper),
        patch("orchestune.integrator.steps.file_lock", _steps_file_lock_wrapper),
        patch(
            "orchestune.ledger.run_state.assert_run_state_lock_held",
            _assert_lock_wrapper,
        ),
    ):
        yield


@pytest.fixture(autouse=True)
def _stub_file_lock_by_default(request: pytest.FixtureRequest):
    """Avoid process-wide fcntl contention except in lock-specific tests."""
    global _use_real_file_lock
    if request.node.get_closest_marker("uses_real_file_lock") is None:
        yield
        return
    _use_real_file_lock = True
    try:
        yield
    finally:
        _use_real_file_lock = False


@pytest.fixture(autouse=True)
def _stub_run_state_lock_assertion_by_default(request: pytest.FixtureRequest):
    """Keep focused unit tests independent of cycle-level lock orchestration."""
    global _use_real_lock_assertion
    if request.node.get_closest_marker("uses_run_state_lock_assertion") is None:
        yield
        return
    _use_real_lock_assertion = True
    try:
        yield
    finally:
        _use_real_lock_assertion = False


_ROOT_EVENTS_LOG = Path(__file__).resolve().parent.parent / "events.jsonl"


def _events_log_state(path: Path) -> tuple[float, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime, st.st_size)
    except FileNotFoundError:
        return None


@pytest.fixture(scope="session", autouse=True)
def _install_config_guards_session():
    """Install session-wide DispatcherConfig/IntegratorConfig isolation guards."""
    orig_dispatcher_init = DispatcherConfig.__init__
    orig_integrator_init = IntegratorConfig.__init__

    def guarded_dispatcher_init(
        self: DispatcherConfig, *args: Any, **kwargs: Any
    ) -> None:
        orig_dispatcher_init(self, *args, **kwargs)
        if self.events_log_path == Path("events.jsonl"):
            pytest.fail(
                "DispatcherConfig initialized with default events_log_path ('events.jsonl'). "
                "Specify events_log_path=tmp_path / 'events.jsonl' in tests for isolation."
            )
        if not _allow_real_forge and type(self.forge) is GitHubForge:
            pytest.fail(
                "DispatcherConfig initialized with real GitHubForge (forge=None fallback). "
                "Specify forge=fake_forge or use the fake_forge fixture in tests for isolation, "
                "or mark with @pytest.mark.uses_real_forge if intentionally testing real forge creation."
            )

    def guarded_integrator_init(
        self: IntegratorConfig, *args: Any, **kwargs: Any
    ) -> None:
        orig_integrator_init(self, *args, **kwargs)
        if not _allow_real_forge and type(self.forge) is GitHubForge:
            pytest.fail(
                "IntegratorConfig initialized with real GitHubForge (forge=None fallback). "
                "Specify forge=fake_forge or use the integrator_env fixture in tests for isolation, "
                "or mark with @pytest.mark.uses_real_forge if intentionally testing real forge creation."
            )

    mp = pytest.MonkeyPatch()
    mp.setattr(DispatcherConfig, "__init__", guarded_dispatcher_init)
    mp.setattr(IntegratorConfig, "__init__", guarded_integrator_init)
    try:
        yield
    finally:
        mp.undo()


@pytest.fixture(autouse=True)
def _guard_events_log_path():
    """Ensure tests do not create or modify 'events.jsonl' in the repository root."""
    state_before = _events_log_state(_ROOT_EVENTS_LOG)
    yield
    state_after = _events_log_state(_ROOT_EVENTS_LOG)
    if state_before is None and state_after is not None:
        pytest.fail(
            "Test created 'events.jsonl' in the repository root instead of using tmp_path."
        )
    elif state_before is not None and state_after is None:
        pytest.fail("Test deleted 'events.jsonl' from the repository root.")
    elif state_before != state_after:
        pytest.fail(
            "Test modified 'events.jsonl' in the repository root instead of using tmp_path."
        )


@pytest.fixture(autouse=True)
def _guard_forge_fallback(request: pytest.FixtureRequest):
    """Ensure tests do not construct DispatcherConfig or IntegratorConfig with real GitHubForge."""
    global _allow_real_forge
    if request.node.get_closest_marker("uses_real_forge") is None:
        yield
        return
    _allow_real_forge = True
    try:
        yield
    finally:
        _allow_real_forge = False


_parent_branch_guard_active: bool = False
_parent_branch_guard_test_name: str = ""
_isolate_parent_branch_ready: bool = False


@pytest.fixture(scope="session", autouse=True)
def _install_parent_branch_guards_session() -> Iterator[None]:
    """Install session-wide parent branch isolation wrappers controlled by per-test flags."""
    import orchestune.claim.base_branch as claim_base_branch
    from orchestune.dispatch.cycle import run as cycle_run
    from orchestune.dispatch.phase import rebase as phase_rebase

    orig_rebase_ensure = phase_rebase.ensure_parent_branch
    orig_claim_ensure = claim_base_branch.ensure_parent_branch
    orig_ensure_ready = cycle_run.ensure_parent_branch_ready

    def _make_guarded_ensure(orig_fn: Callable[..., Any]) -> Callable[..., Any]:
        def guarded_ensure(parent_issue_number: int, **kwargs: Any) -> Any:
            if _parent_branch_guard_active:
                pytest.fail(
                    f"Test '{_parent_branch_guard_test_name}' called unmocked `ensure_parent_branch({parent_issue_number})`. "
                    "Dispatch cycle and claim tests must patch `orchestune.dispatch.phase.rebase.ensure_parent_branch` "
                    "or `orchestune.claim.base_branch.ensure_parent_branch` "
                    "to prevent accidental git branch creation/push to remote origin."
                )
            return orig_fn(parent_issue_number, **kwargs)

        return guarded_ensure

    def isolate_parent_branch_ready(config: DispatcherConfig) -> Any:
        """Keep generic cycle tests independent of parent-branch provisioning.

        Parent-branch validation and provisioning have dedicated tests.  Every
        other unit test reaches the cycle through its scheduling behavior, and
        must not invoke the external branch operation guarded above.
        """
        if _isolate_parent_branch_ready:
            return None
        return orig_ensure_ready(config)

    with (
        patch.object(
            phase_rebase,
            "ensure_parent_branch",
            _make_guarded_ensure(orig_rebase_ensure),
        ),
        patch.object(
            claim_base_branch,
            "ensure_parent_branch",
            _make_guarded_ensure(orig_claim_ensure),
        ),
        patch.object(
            cycle_run,
            "ensure_parent_branch_ready",
            isolate_parent_branch_ready,
        ),
    ):
        yield


@pytest.fixture(autouse=True)
def _guard_dispatch_cycle_ensure_parent_branch(request: pytest.FixtureRequest):
    """Ensure unit tests do not execute real git operations via unmocked ensure_parent_branch during dispatch cycles."""
    global \
        _parent_branch_guard_active, \
        _parent_branch_guard_test_name, \
        _isolate_parent_branch_ready
    if request.node.get_closest_marker("uses_real_parent_branch") is not None:
        yield
        return

    prev_active = _parent_branch_guard_active
    prev_name = _parent_branch_guard_test_name
    prev_isolate = _isolate_parent_branch_ready
    _parent_branch_guard_active = True
    _parent_branch_guard_test_name = request.node.name
    _isolate_parent_branch_ready = (
        request.node.cls is None
        or request.node.cls.__name__ != "TestRunDispatchCycleParentIssueValidation"
    )
    try:
        yield
    finally:
        _parent_branch_guard_active = prev_active
        _parent_branch_guard_test_name = prev_name
        _isolate_parent_branch_ready = prev_isolate


@pytest.fixture(autouse=True)
def _guard_unmocked_git_in_unit_tests(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
):
    """Ensure unit tests running without pytest.mark.integration do not execute real git commands."""
    if request.node.get_closest_marker("integration") is not None:
        yield
        return

    import orchestune.infra.git_cli as git_cli

    def guarded_run_git(args: list[str], *a: Any, **kw: Any) -> Any:
        pytest.fail(
            f"Test '{request.node.nodeid}' executed unmocked real git command {list(args)[:3]} without @pytest.mark.integration. "
            "Tests invoking real external git processes must be marked with @pytest.mark.integration."
        )

    monkeypatch.setattr(git_cli, "run_git", guarded_run_git)
    yield


@pytest.fixture(scope="session")
def built_package_artifacts(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, Path]:
    repo_root = Path(__file__).parents[1]
    out_dir = tmp_path_factory.mktemp("dist")
    result = subprocess.run(
        ["uv", "build", "--out-dir", str(out_dir)],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert (
        result.returncode == 0
    ), f"uv build failed:\nSTDOUT: {result.stdout}\nSTDERR: {result.stderr}"
    wheels = sorted(out_dir.glob("*.whl"))
    sdists = sorted(out_dir.glob("*.tar.gz"))
    assert len(wheels) == 1, f"Expected 1 wheel file, found {wheels}"
    assert len(sdists) == 1, f"Expected 1 sdist file, found {sdists}"
    return wheels[0], sdists[0]


@pytest.fixture(scope="session")
def _template_git_repo(
    tmp_path_factory: pytest.TempPathFactory,
    _isolated_gitconfig: Path,
) -> Path:
    """Create a session-scoped template git repo with one initial commit."""
    root = tmp_path_factory.mktemp("git-template-committed") / "repo"
    return create_template_git_repo(
        root, with_initial_commit=True, gitconfig_path=_isolated_gitconfig
    )


@pytest.fixture(scope="session")
def _empty_template_git_repo(
    tmp_path_factory: pytest.TempPathFactory,
    _isolated_gitconfig: Path,
) -> Path:
    """Create a session-scoped template git repo without an initial commit."""
    root = tmp_path_factory.mktemp("git-template-empty") / "repo"
    return create_template_git_repo(
        root, with_initial_commit=False, gitconfig_path=_isolated_gitconfig
    )


@pytest.fixture
def git_repo_factory(
    tmp_path: Path,
    _template_git_repo: Path,
    _empty_template_git_repo: Path,
) -> Callable[..., Path]:
    """Return a factory creating isolated git repositories cloned from session templates."""

    def _create(name: str = "repo", *, with_initial_commit: bool = True) -> Path:
        template = (
            _template_git_repo if with_initial_commit else _empty_template_git_repo
        )
        return clone_template_git_repo(template, tmp_path / name)

    return _create
