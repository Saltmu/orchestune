"""Unit and Git-repo tests for `orchestune.routing.target_resolution`."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from orchestune.routing.contracts import RouteObservation, RouteRequest
from orchestune.routing.decide import decide_route
from orchestune.routing.target_resolution import (
    parse_issue_reference,
    parse_remote_url_to_repo,
    resolve_target,
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo(
    path: Path, remote_url: str | None = "https://github.com/acme/alpha.git"
) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    (path / "README.md").write_text("# alpha\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "init")
    if remote_url is not None:
        _git(path, "remote", "add", "origin", remote_url)
    return path


class TestReferenceParsing:
    @pytest.mark.parametrize(
        ("raw", "expected_repo", "expected_issue"),
        [
            ("42", None, 42),
            ("#42", None, 42),
            ("owner/repo#42", "owner/repo", 42),
            ("https://github.com/owner/repo/issues/42", "owner/repo", 42),
            (
                "https://github.com/owner/repo/issues/42#issuecomment-1",
                "owner/repo",
                42,
            ),
        ],
    )
    def test_parse_issue_reference_valid(
        self, raw: str, expected_repo: str | None, expected_issue: int
    ) -> None:
        parsed = parse_issue_reference(raw)
        assert parsed.error is None
        assert parsed.repo == expected_repo
        assert parsed.issue == expected_issue

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://github.com/acme/alpha.git", "acme/alpha"),
            ("git@github.com:acme/alpha.git", "acme/alpha"),
            ("ssh://git@github.com/acme/alpha.git", "acme/alpha"),
            ("not-a-url", None),
        ],
    )
    def test_parse_remote_url_to_repo(self, url: str, expected: str | None) -> None:
        assert parse_remote_url_to_repo(url) == expected


@pytest.mark.integration
class TestTargetResolutionWithGit:
    def test_resolves_from_subdirectory_and_linked_worktree(
        self, tmp_path: Path
    ) -> None:
        repo = _init_repo(tmp_path / "repo-a", "https://github.com/acme/alpha.git")
        subdir = repo / "src" / "pkg"
        subdir.mkdir(parents=True)

        res_sub = resolve_target(cwd=subdir, issue_ref="#15")
        assert res_sub.error is None
        assert res_sub.target.repo == "acme/alpha"
        assert res_sub.target.issue == 15
        assert Path(res_sub.target.primary_root or "").resolve() == repo.resolve()

        wt = tmp_path / "wt-a"
        _git(repo, "worktree", "add", "-b", "feat-15", str(wt))
        wt_sub = wt / "src"
        wt_sub.mkdir(exist_ok=True)

        res_wt = resolve_target(cwd=wt_sub, issue_ref="15")
        assert res_wt.error is None
        assert res_wt.target.repo == "acme/alpha"
        assert Path(res_wt.target.worktree_root or "").resolve() == wt.resolve()
        assert Path(res_wt.target.primary_root or "").resolve() == repo.resolve()

    def test_stops_on_ambiguous_fork_remotes(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "fork", "https://github.com/forkuser/alpha.git")
        _git(repo, "remote", "add", "upstream", "https://github.com/acme/alpha.git")

        res = resolve_target(cwd=repo, issue_ref="#15")
        assert res.error == "ambiguous_remotes"
        assert set(res.candidates) == {"forkuser/alpha", "acme/alpha"}

        dec = decide_route(
            RouteRequest(intent="implement", issue=15),
            RouteObservation(
                target=res.target, repo_error=res.error, repo_candidates=res.candidates
            ),
        )
        assert dec.route == "stop_target_unresolved"
        assert dec.requires_confirmation is True

    def test_stops_on_config_remote_conflict(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path / "conflict", "https://github.com/acme/alpha.git")
        (repo / "orchestune.toml").write_text('repo = "acme/other"\n', encoding="utf-8")

        res = resolve_target(cwd=repo, issue_ref="#15")
        assert res.error == "config_remote_conflict"
        assert set(res.candidates) == {"acme/alpha", "acme/other"}

    def test_cross_repo_explicit_allows_status_but_stops_mutating(
        self, tmp_path: Path
    ) -> None:
        repo_a = _init_repo(tmp_path / "repo-a", "https://github.com/acme/alpha.git")
        res = resolve_target(cwd=repo_a, issue_ref="acme/beta#77")
        assert res.error is None
        assert res.target.repo == "acme/beta"
        assert res.target.explicit_repo == "acme/beta"
        assert res.target.local_repo == "acme/alpha"

        obs = RouteObservation(
            target=res.target, auth_ok=True, issue_state="OPEN", claim_state="none"
        )
        dec_status = decide_route(RouteRequest(intent="status", issue=77), obs)
        assert dec_status.route == "show_status"
        assert dec_status.target.repo == "acme/beta"

        dec_impl = decide_route(RouteRequest(intent="implement", issue=77), obs)
        assert dec_impl.route == "stop_cross_repo_mismatch"
        assert dec_impl.requires_confirmation is True

    def test_linked_worktree_config_overrides_primary_for_fork_remotes(
        self, tmp_path: Path
    ) -> None:
        repo = _init_repo(
            tmp_path / "primary", remote_url="https://github.com/fork/app.git"
        )
        subprocess.run(
            ["git", "remote", "add", "upstream", "https://github.com/org/app.git"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        (repo / "orchestune.toml").write_text('repo = "fork/app"\n', encoding="utf-8")
        wt = tmp_path / "wt-1"
        subprocess.run(
            ["git", "worktree", "add", "-b", "task/wt-1", str(wt)],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        (wt / "orchestune.toml").write_text('repo = "org/app"\n', encoding="utf-8")

        res = resolve_target(cwd=wt, issue=42)
        assert res.error is None
        assert res.target.repo == "org/app"
        assert res.target.local_repo == "org/app"
        assert res.target.checkout_root == wt.resolve().as_posix()
        assert res.target.primary_root == repo.resolve().as_posix()
