"""Git parent branch discovery and automatic queue integration."""

import io
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.loop import CycleExecutionOutcome, DispatchLoopOptions
from orchestune.dispatch.queue import run_auto_epic_queue
from orchestune.infra import git_cli as git
from tests.test_epic_queue import (
    _auto_cfg,
    _auto_rt,
    _AutoDiscoveryFakeForge,
    _FakeLockSession,
    _make_issue,
    _make_run_result,
)

PREFIX = "refs/heads/parent/issue-"


@pytest.mark.parametrize("remote", [True, False])
def test_parent_refs(tmp_path: Path, remote: bool) -> None:
    refs = [PREFIX + n for n in ("12", "0", "01", "12-backup", "33", "-9")]
    with (
        patch.object(
            git,
            "run_git",
            side_effect=[
                git.GitResult(0, "origin" if remote else "other", ""),
                git.GitResult(0, "\n".join(refs), ""),
            ],
        ),
        patch.object(
            git, "list_remote_refs", return_value=dict.fromkeys(refs, "a" * 40)
        ) as read,
    ):
        assert git.list_remote_parent_branch_numbers(tmp_path) == {12, 33}
        if remote:
            read.assert_called_once_with(tmp_path, PREFIX, remote="origin")
        else:
            read.assert_not_called()


@pytest.mark.parametrize(
    "failure",
    [
        [OSError()],
        [git.GitResult(1, "", "bad config")],
        [git.GitResult(0, "", ""), git.GitResult(1, "", "failed")],
        [git.GitResult(0, "origin", ""), git.GitResult(1, "", "failed")],
    ],
)
def test_probe_errors(tmp_path: Path, failure: list[object]) -> None:
    with (
        patch.object(git, "run_git", side_effect=failure),
        pytest.raises(git.RemoteRefReadError),
    ):
        git.list_remote_parent_branch_numbers(tmp_path)


@pytest.mark.parametrize(
    ("apply", "loop"), [(False, False), (True, False), (True, True)]
)
def test_queue_snapshot(tmp_path: Path, apply: bool, loop: bool) -> None:
    forge = _AutoDiscoveryFakeForge(labeled_epics=[_make_issue(n) for n in (1, 2, 3)])
    log = io.StringIO()
    probe = Mock(side_effect=[{3}, {2}, set(), set()])
    rt = replace(
        _auto_rt(
            log,
            qlock=_FakeLockSession(use_remote=True),
            plock=_FakeLockSession(use_remote=True),
        ),
        list_in_progress_parents=probe,
    )
    seen: list[int] = []

    def cycle(c: DispatcherConfig) -> CycleExecutionOutcome:
        seen.append(c.parent_issue_number)
        forge.labeled_epics = [
            e for e in forge.labeled_epics if e.number != c.parent_issue_number
        ]
        return CycleExecutionOutcome(
            0, run_result=_make_run_result("parent_closed" if loop else "ok")
        )

    assert (
        run_auto_epic_queue(
            _auto_cfg(tmp_path, forge, apply=apply),
            loop_options=DispatchLoopOptions(interval=0, max_cycles=10)
            if loop
            else None,
            run_cycle=cycle,
            cwd=tmp_path,
            runtime=rt,
        )
        == 0
    )
    assert seen == ([3, 2, 1] if loop else [3])
    assert probe.call_count == (4 if loop else 1)
    assert "auto_selected=#3 in_progress=true" in log.getvalue()
    if loop:
        assert "auto_selected=#2 in_progress=true" in log.getvalue()
        assert "auto_selected=#1 in_progress" not in log.getvalue()


def test_queue_errors(tmp_path: Path) -> None:
    forge = _AutoDiscoveryFakeForge(labeled_epics=[_make_issue(1)])
    log = io.StringIO()
    rt = replace(
        _auto_rt(log),
        list_in_progress_parents=Mock(side_effect=git.RemoteRefReadError("secret")),
    )
    assert (
        run_auto_epic_queue(
            _auto_cfg(tmp_path, forge),
            loop_options=None,
            run_cycle=Mock(side_effect=AssertionError),
            cwd=tmp_path,
            runtime=rt,
        )
        == 1
    )
    assert "secret" not in log.getvalue()
    assert "consecutive_errors" in log.getvalue()


@pytest.mark.integration
def test_real_parent_heads(tmp_path: Path) -> None:
    with patch.object(
        git,
        "run_git",
        return_value=git.GitResult(
            128,
            "",
            "fatal: not a git repository (or any of the parent directories): .git",
        ),
    ):
        assert git.list_remote_parent_branch_numbers(tmp_path) == frozenset()
    git.run_git(["init"], cwd=tmp_path)
    git.run_git(
        [
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "--allow-empty",
            "-m",
            "base",
        ],
        cwd=tmp_path,
    )
    git.run_git(["branch", "parent/issue-20"], cwd=tmp_path)
    assert git.list_remote_parent_branch_numbers(tmp_path) == {20}
    git.run_git(["remote", "add", "origin", str(tmp_path)], cwd=tmp_path)
    assert git.list_remote_parent_branch_numbers(tmp_path) == {20}


def test_discovery_reads_once_and_respects_empty_override(tmp_path: Path) -> None:
    from orchestune.dispatch.queue import discover_next_open_epic

    forge = Mock()
    forge.list_issues_by_label.return_value = [_make_issue(1), _make_issue(2)]
    with patch.object(
        git, "list_remote_parent_branch_numbers", return_value=frozenset({2})
    ) as read:
        selected = discover_next_open_epic(forge, repo_root=tmp_path)
        assert selected.selected and selected.selected.number == 2
        empty = discover_next_open_epic(
            forge, repo_root=tmp_path, in_progress_parents=()
        )
        assert empty.selected and empty.selected.number == 1
        read.assert_called_once_with(tmp_path)


def test_queue_auth_error(tmp_path: Path) -> None:
    from orchestune.forge import ForgeAuthError

    forge = Mock()
    forge.list_issues_by_label.side_effect = ForgeAuthError("auth failed")
    log = io.StringIO()
    assert (
        run_auto_epic_queue(
            _auto_cfg(tmp_path, forge),
            loop_options=None,
            run_cycle=Mock(side_effect=AssertionError),
            cwd=tmp_path,
            runtime=_auto_rt(log),
        )
        == 1
    )
    assert "auth_error" in log.getvalue()
