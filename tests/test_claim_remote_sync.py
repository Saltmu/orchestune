"""Tests for refreshing remote tracking refs during PR branch sync."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from orchestune.claim import next_selector as next_selector_mod
from orchestune.claim.contracts import ClaimFailureReason


@pytest.mark.integration
def test_sync_local_branch_to_remote_refreshes_existing_tracking_ref_in_single_branch_clone(
    tmp_path: Path,
) -> None:
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True)
    subprocess.run(["git", "init", "-b", "main", str(seed)], check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.name", "Test"], check=True)
    subprocess.run(
        ["git", "-C", str(seed), "config", "user.email", "t@example.com"], check=True
    )
    (seed / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-m", "init"], check=True)
    subprocess.run(
        ["git", "-C", str(seed), "remote", "add", "origin", str(origin)], check=True
    )
    subprocess.run(["git", "-C", str(seed), "push", "-u", "origin", "main"], check=True)

    pr_branch = "claude/issue-2347-t-2347"
    subprocess.run(["git", "-C", str(seed), "checkout", "-b", pr_branch], check=True)
    (seed / "file.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "file.txt"], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-m", "v1"], check=True)
    subprocess.run(
        ["git", "-C", str(seed), "push", "-u", "origin", pr_branch], check=True
    )

    # Single-branch clone on main with a cached origin/<pr_branch> tracking ref at v1.
    repo = tmp_path / "repo"
    subprocess.run(
        ["git", "clone", "--single-branch", "--branch", "main", str(origin), str(repo)],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "fetch",
            "origin",
            f"refs/heads/{pr_branch}:refs/remotes/origin/{pr_branch}",
        ],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "branch",
            pr_branch,
            f"refs/remotes/origin/{pr_branch}",
        ],
        check=True,
    )

    # Advance origin/<pr_branch> to v2 in another clone.
    other = tmp_path / "other"
    subprocess.run(["git", "clone", str(origin), str(other)], check=True)
    subprocess.run(["git", "-C", str(other), "config", "user.name", "Test"], check=True)
    subprocess.run(
        ["git", "-C", str(other), "config", "user.email", "t@example.com"], check=True
    )
    subprocess.run(["git", "-C", str(other), "checkout", pr_branch], check=True)
    (other / "file.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(other), "add", "file.txt"], check=True)
    subprocess.run(["git", "-C", str(other), "commit", "-m", "v2"], check=True)
    subprocess.run(["git", "-C", str(other), "push", "origin", pr_branch], check=True)
    remote_sha = subprocess.check_output(
        ["git", "-C", str(other), "rev-parse", "HEAD"], text=True
    ).strip()

    # Plain `git fetch origin` in a single-branch clone leaves origin/<pr_branch> stale at v1.
    subprocess.run(["git", "-C", str(repo), "fetch", "origin"], check=True)

    err = next_selector_mod.sync_local_branch_to_remote(repo, pr_branch)
    assert err is None
    local_sha = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", f"refs/heads/{pr_branch}"], text=True
    ).strip()
    tracking_sha = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", f"refs/remotes/origin/{pr_branch}"],
        text=True,
    ).strip()
    assert local_sha == remote_sha
    assert tracking_sha == remote_sha


def test_resolve_remote_branch_sha_fails_closed_when_refresh_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pr_branch = "claude/issue-2347-fail-closed"
    cached_sha = "a" * 40
    monkeypatch.setattr(next_selector_mod, "has_origin_remote", lambda _r: True)

    def _fake_git(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["show-ref", "--verify"]:
            return subprocess.CompletedProcess(
                args,
                0,
                stdout=f"{cached_sha} refs/remotes/origin/{pr_branch}\n",
                stderr="",
            )
        if args[0] == "fetch":
            return subprocess.CompletedProcess(
                args,
                128,
                stdout="",
                stderr="fatal: could not read from remote repository",
            )
        raise AssertionError(f"Unexpected git command: {args}")

    remote_sha, err = next_selector_mod._resolve_remote_branch_sha(
        tmp_path, pr_branch, _fake_git
    )
    assert remote_sha is None
    assert err is not None
    assert err.reason is ClaimFailureReason.CLAIM_CONFLICT
    assert err.conflicting_branch == pr_branch
