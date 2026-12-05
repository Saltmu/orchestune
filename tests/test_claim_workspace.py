"""Tests for claim workspace identity, common-dir resolution, and run_state paths (#934)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from orchestune.claim import workspace as claim_workspace
from orchestune.claim.workspace import (
    ClaimWorkspace,
    assert_repository_identity_match,
    check_repository_identity_match,
    normalize_repository_identity,
    repository_identities_equal,
    resolve_checkout_roots,
    resolve_claim_workspace,
    resolve_primary_root,
    resolve_relative_to,
)
from orchestune.infra.git_cli import run_git

pytestmark = pytest.mark.integration


@pytest.fixture
def git_repo_with_worktree(tmp_path: Path) -> tuple[Path, Path]:
    """Create a primary git repo and a linked worktree for testing."""
    primary_repo = tmp_path / "primary_repo"
    primary_repo.mkdir()

    # git init
    run_git(["init", "-b", "main"], cwd=primary_repo)
    run_git(["config", "user.name", "Test User"], cwd=primary_repo)
    run_git(["config", "user.email", "test@example.com"], cwd=primary_repo)

    # Initial commit so HEAD exists
    (primary_repo / "README.md").write_text("hello")
    run_git(["add", "README.md"], cwd=primary_repo)
    run_git(["commit", "-m", "initial commit"], cwd=primary_repo)

    # Create a linked worktree
    linked_worktree = tmp_path / "linked_worktree"
    run_git(
        ["worktree", "add", "-b", "feat/test", str(linked_worktree), "main"],
        cwd=primary_repo,
    )

    return primary_repo, linked_worktree


class TestResolveClaimWorkspace:
    def test_resolve_from_primary_checkout(
        self, git_repo_with_worktree: tuple[Path, Path]
    ) -> None:
        primary_repo, _ = git_repo_with_worktree
        ws = resolve_claim_workspace(cwd=primary_repo)

        assert isinstance(ws, ClaimWorkspace)
        assert ws.repository_root == primary_repo.resolve()
        assert ws.common_dir == (primary_repo / ".git").resolve()
        assert ws.repository_identity == (primary_repo / ".git").resolve().as_posix()
        assert ws.run_state_path == primary_repo.resolve() / "run_state.json"
        assert ws.lock_path == primary_repo.resolve() / "run_state.lock"
        assert ws.worktree_root == primary_repo.resolve() / "worktrees"

    def test_resolve_from_linked_worktree(
        self, git_repo_with_worktree: tuple[Path, Path]
    ) -> None:
        primary_repo, linked_worktree = git_repo_with_worktree
        ws_primary = resolve_claim_workspace(cwd=primary_repo)
        ws_linked = resolve_claim_workspace(cwd=linked_worktree)

        # Linked worktree must resolve to the exact same repository identity, run_state_path, lock_path, and worktree_root
        assert ws_linked.repository_identity == ws_primary.repository_identity
        assert ws_linked.common_dir == ws_primary.common_dir
        assert ws_linked.run_state_path == ws_primary.run_state_path
        assert ws_linked.lock_path == ws_primary.lock_path
        assert ws_linked.worktree_root == ws_primary.worktree_root

        # Only repository_root distinguishes the current checkout
        assert ws_linked.repository_root == linked_worktree.resolve()

    def test_resolve_from_subdirectory(
        self, git_repo_with_worktree: tuple[Path, Path]
    ) -> None:
        primary_repo, linked_worktree = git_repo_with_worktree
        sub_primary = primary_repo / "subdir" / "nested"
        sub_primary.mkdir(parents=True)
        sub_linked = linked_worktree / "pkg" / "inner"
        sub_linked.mkdir(parents=True)

        ws_primary = resolve_claim_workspace(cwd=primary_repo)
        ws_from_sub_primary = resolve_claim_workspace(cwd=sub_primary)
        ws_from_sub_linked = resolve_claim_workspace(cwd=sub_linked)

        # All subdirectories must normalize to the canonical paths
        assert ws_from_sub_primary.repository_identity == ws_primary.repository_identity
        assert ws_from_sub_primary.run_state_path == ws_primary.run_state_path
        assert ws_from_sub_primary.lock_path == ws_primary.lock_path
        assert ws_from_sub_primary.worktree_root == ws_primary.worktree_root
        assert ws_from_sub_primary.repository_root == primary_repo.resolve()

        assert ws_from_sub_linked.repository_identity == ws_primary.repository_identity
        assert ws_from_sub_linked.run_state_path == ws_primary.run_state_path
        assert ws_from_sub_linked.lock_path == ws_primary.lock_path
        assert ws_from_sub_linked.worktree_root == ws_primary.worktree_root
        assert ws_from_sub_linked.repository_root == linked_worktree.resolve()

    def test_resolve_with_explicit_relative_state_path(
        self, git_repo_with_worktree: tuple[Path, Path]
    ) -> None:
        primary_repo, linked_worktree = git_repo_with_worktree
        sub_linked = linked_worktree / "some" / "deep" / "dir"
        sub_linked.mkdir(parents=True)

        rel_path = Path("custom_dir/custom_state.json")
        ws_primary = resolve_claim_workspace(
            cwd=primary_repo, explicit_state_path=rel_path
        )
        ws_linked_sub = resolve_claim_workspace(
            cwd=sub_linked, explicit_state_path=rel_path
        )

        # Relative paths must be anchored to primary repository root, NOT to cwd
        expected_path = (primary_repo / rel_path).resolve()
        assert ws_primary.run_state_path == expected_path
        assert ws_linked_sub.run_state_path == expected_path
        assert ws_primary.lock_path == expected_path.with_suffix(".lock")
        assert ws_linked_sub.lock_path == expected_path.with_suffix(".lock")

    def test_resolve_with_explicit_absolute_state_path(
        self, git_repo_with_worktree: tuple[Path, Path], tmp_path: Path
    ) -> None:
        primary_repo, linked_worktree = git_repo_with_worktree
        abs_path = (tmp_path / "shared" / "global_state.json").resolve()

        ws_primary = resolve_claim_workspace(
            cwd=primary_repo, explicit_state_path=abs_path
        )
        ws_linked = resolve_claim_workspace(
            cwd=linked_worktree, explicit_state_path=abs_path
        )

        assert ws_primary.run_state_path == abs_path
        assert ws_linked.run_state_path == abs_path
        assert ws_primary.lock_path == abs_path.with_suffix(".lock")
        assert ws_linked.lock_path == abs_path.with_suffix(".lock")

    def test_resolve_with_explicit_worktree_root(
        self, git_repo_with_worktree: tuple[Path, Path], tmp_path: Path
    ) -> None:
        """#943レビュー対応(Codex P1, round4): dispatchが`--worktree-root`で
        既定値以外を設定した場合、claimも同じディレクトリを使わないと、
        agentの起動先とdispatch自身が参照するディレクトリが食い違う。"""
        primary_repo, linked_worktree = git_repo_with_worktree
        custom_root = (tmp_path / "custom" / "worktrees").resolve()

        ws_primary = resolve_claim_workspace(
            cwd=primary_repo, explicit_worktree_root=custom_root
        )
        ws_linked = resolve_claim_workspace(
            cwd=linked_worktree, explicit_worktree_root=custom_root
        )

        assert ws_primary.worktree_root == custom_root
        assert ws_linked.worktree_root == custom_root

    def test_resolve_outside_git_repository_raises(self, tmp_path: Path) -> None:
        not_a_repo = tmp_path / "not_git"
        not_a_repo.mkdir()

        with pytest.raises((RuntimeError, subprocess.CalledProcessError)):
            resolve_claim_workspace(cwd=not_a_repo)

    def test_resolve_with_external_git_dir_anchors_to_checkout(
        self, tmp_path: Path
    ) -> None:
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        external_git_dir = tmp_path / "git-dir"
        run_git(
            [
                "init",
                "-b",
                "main",
                "--separate-git-dir",
                str(external_git_dir),
                str(checkout),
            ],
            cwd=tmp_path,
        )

        ws = resolve_claim_workspace(cwd=checkout)

        assert ws.repository_root == checkout.resolve()
        assert ws.run_state_path == checkout / "run_state.json"
        assert ws.worktree_root == checkout / "worktrees"

    def test_external_git_dir_linked_worktree_shares_primary_paths(
        self, tmp_path: Path
    ) -> None:
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        external_git_dir = tmp_path / "git-dir"
        run_git(
            [
                "init",
                "-b",
                "main",
                "--separate-git-dir",
                str(external_git_dir),
                str(checkout),
            ],
            cwd=tmp_path,
        )
        run_git(["config", "user.name", "Test User"], cwd=checkout)
        run_git(["config", "user.email", "test@example.com"], cwd=checkout)
        run_git(["config", "core.worktree", str(checkout)], cwd=checkout)
        (checkout / "README.md").write_text("hello")
        run_git(["add", "README.md"], cwd=checkout)
        run_git(["commit", "-m", "initial commit"], cwd=checkout)
        linked = tmp_path / "linked"
        run_git(
            ["worktree", "add", "-b", "linked", str(linked), "main"],
            cwd=checkout,
        )

        ws_primary = resolve_claim_workspace(cwd=checkout)
        ws_linked = resolve_claim_workspace(cwd=linked)

        assert ws_linked.repository_identity == ws_primary.repository_identity
        assert ws_linked.run_state_path == ws_primary.run_state_path
        assert ws_linked.worktree_root == ws_primary.worktree_root

    def test_external_git_dir_linked_worktree_without_primary_metadata_fails_closed(
        self, tmp_path: Path
    ) -> None:
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        external_git_dir = tmp_path / "git-dir"
        run_git(
            [
                "init",
                "-b",
                "main",
                "--separate-git-dir",
                str(external_git_dir),
                str(checkout),
            ],
            cwd=tmp_path,
        )
        run_git(["config", "user.name", "Test User"], cwd=checkout)
        run_git(["config", "user.email", "test@example.com"], cwd=checkout)
        (checkout / "README.md").write_text("hello")
        run_git(["add", "README.md"], cwd=checkout)
        run_git(["commit", "-m", "initial commit"], cwd=checkout)
        linked = tmp_path / "linked"
        run_git(
            ["worktree", "add", "-b", "linked", str(linked), "main"],
            cwd=checkout,
        )

        with pytest.raises(ValueError, match="external git directory"):
            resolve_claim_workspace(cwd=linked)

        state_path = (tmp_path / "absolute-state.json").resolve()
        worktree_root = (tmp_path / "absolute-worktrees").resolve()
        ws = resolve_claim_workspace(
            cwd=linked,
            explicit_state_path=state_path,
            explicit_worktree_root=worktree_root,
        )
        assert ws.run_state_path == state_path
        assert ws.worktree_root == worktree_root

    def test_claim_workspace_is_frozen(
        self, git_repo_with_worktree: tuple[Path, Path]
    ) -> None:
        primary_repo, _ = git_repo_with_worktree
        ws = resolve_claim_workspace(cwd=primary_repo)
        with pytest.raises((AttributeError, TypeError)):
            ws.repository_identity = "modified"  # type: ignore[misc]

    @pytest.mark.parametrize(
        ("toml_body"),
        [
            'run-state-path = ".orchestune/runtime/run_state.json"\n'
            'worktree-root = ".orchestune/runtime/worktrees"\n',
            'run_state_path = ".orchestune/runtime/run_state.json"\n'
            'worktree_root = ".orchestune/runtime/worktrees"\n',
        ],
    )
    def test_resolve_priority_explicit_over_orchestune_toml_over_pyproject(
        self,
        git_repo_with_worktree: tuple[Path, Path],
        toml_body: str,
    ) -> None:
        primary_repo, _ = git_repo_with_worktree
        (primary_repo / "pyproject.toml").write_text(
            '[tool.orchestune]\nrun_state_path = "py_state.json"\nworktree_root = "py_wt"\n',
            encoding="utf-8",
        )
        ws_py = resolve_claim_workspace(cwd=primary_repo)
        assert ws_py.run_state_path == (primary_repo / "py_state.json").resolve()
        assert ws_py.worktree_root == (primary_repo / "py_wt").resolve()

        (primary_repo / "orchestune.toml").write_text(toml_body, encoding="utf-8")
        ws_toml = resolve_claim_workspace(cwd=primary_repo)
        assert (
            ws_toml.run_state_path
            == (primary_repo / ".orchestune/runtime/run_state.json").resolve()
        )
        assert (
            ws_toml.worktree_root
            == (primary_repo / ".orchestune/runtime/worktrees").resolve()
        )

        ws_explicit = resolve_claim_workspace(
            cwd=primary_repo,
            explicit_state_path="cli_state.json",
            explicit_worktree_root="cli_wt",
        )
        assert ws_explicit.run_state_path == (primary_repo / "cli_state.json").resolve()
        assert ws_explicit.worktree_root == (primary_repo / "cli_wt").resolve()

    def test_resolve_does_not_read_config_when_both_explicit(
        self,
        git_repo_with_worktree: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        primary_repo, _ = git_repo_with_worktree

        def fail_load(_root: object) -> dict[str, object]:
            raise AssertionError("find_and_load_config_file should not be called")

        monkeypatch.setattr(claim_workspace, "find_and_load_config_file", fail_load)
        ws = resolve_claim_workspace(
            cwd=primary_repo,
            explicit_state_path="explicit_state.json",
            explicit_worktree_root="explicit_wt",
        )
        assert ws.run_state_path == (primary_repo / "explicit_state.json").resolve()
        assert ws.worktree_root == (primary_repo / "explicit_wt").resolve()

    def test_resolve_from_linked_worktree_uses_primary_orchestune_toml(
        self,
        git_repo_with_worktree: tuple[Path, Path],
    ) -> None:
        from orchestune.dispatch.config.loader import (
            _default_resolve_dispatch_shared_paths,
            _PathArgs,
        )

        primary_repo, linked_worktree = git_repo_with_worktree
        (primary_repo / "orchestune.toml").write_text(
            'run-state-path = ".orchestune/runtime/run_state.json"\n'
            'worktree-root = ".orchestune/runtime/worktrees"\n',
            encoding="utf-8",
        )
        ws_linked = resolve_claim_workspace(cwd=linked_worktree)
        dispatch_state, dispatch_wt = _default_resolve_dispatch_shared_paths(
            _PathArgs(), linked_worktree
        )
        assert (
            ws_linked.run_state_path
            == (primary_repo / ".orchestune/runtime/run_state.json").resolve()
        )
        assert (
            ws_linked.worktree_root
            == (primary_repo / ".orchestune/runtime/worktrees").resolve()
        )
        assert ws_linked.run_state_path == dispatch_state
        assert ws_linked.worktree_root == dispatch_wt

    @pytest.mark.parametrize(
        "bad_toml",
        [
            'run-state-path = ""\n',
            "worktree-root = 123\n",
        ],
    )
    def test_resolve_invalid_config_path_raises_config_error(
        self,
        git_repo_with_worktree: tuple[Path, Path],
        bad_toml: str,
    ) -> None:
        from orchestune.config_contracts import ConfigError

        primary_repo, _ = git_repo_with_worktree
        (primary_repo / "orchestune.toml").write_text(bad_toml, encoding="utf-8")
        with pytest.raises(ConfigError):
            resolve_claim_workspace(cwd=primary_repo)


class TestResolveCheckoutRoots:
    def test_primary_checkout_returns_same_root_twice(
        self, git_repo_with_worktree: tuple[Path, Path]
    ) -> None:
        primary_repo, _ = git_repo_with_worktree
        primary, checkout = resolve_checkout_roots(primary_repo)
        assert (primary, checkout) == (primary_repo.resolve(), primary_repo.resolve())

    def test_linked_worktree_returns_primary_then_checkout(
        self, git_repo_with_worktree: tuple[Path, Path]
    ) -> None:
        primary_repo, linked = git_repo_with_worktree
        primary, checkout = resolve_checkout_roots(linked)
        assert (primary, checkout) == (primary_repo.resolve(), linked.resolve())

    def test_external_git_dir_anchors_to_checkout(self, tmp_path: Path) -> None:
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        run_git(
            [
                "init",
                "-b",
                "main",
                "--separate-git-dir",
                str(tmp_path / "gd"),
                str(checkout),
            ],
            cwd=tmp_path,
        )
        assert resolve_checkout_roots(checkout) == (
            checkout.resolve(),
            checkout.resolve(),
        )

    def test_directory_outside_git_falls_back_to_itself(self, tmp_path: Path) -> None:
        plain = tmp_path / "plain"
        plain.mkdir()
        assert resolve_checkout_roots(plain) == (plain.resolve(), plain.resolve())

    def test_value_error_is_not_swallowed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(
            "orchestune.claim.workspace.get_git_repository_paths",
            lambda cwd: (tmp_path, tmp_path / ".git"),
        )

        def boom(toplevel: Path, common_dir: Path) -> Path:
            raise ValueError("cannot determine primary checkout")

        monkeypatch.setattr("orchestune.claim.workspace.resolve_primary_root", boom)
        with pytest.raises(ValueError, match="primary checkout"):
            resolve_checkout_roots(tmp_path)


class TestPublicPathHelpers:
    def test_resolve_relative_to_uses_default_under_primary_root(
        self, tmp_path: Path
    ) -> None:
        assert resolve_relative_to(tmp_path, None, "run_state.json") == (
            tmp_path / "run_state.json"
        )

    def test_resolve_primary_root_of_plain_checkout_is_toplevel(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".git").mkdir()
        assert resolve_primary_root(tmp_path, tmp_path / ".git") == tmp_path


class TestRepositoryIdentityValidation:
    def test_normalize_repository_identity(self) -> None:
        assert normalize_repository_identity("D:\\repo\\.git") == "D:/repo/.git"
        assert normalize_repository_identity("d:/repo/.git") == "D:/repo/.git"
        assert normalize_repository_identity("D:/repo\\.git") == "D:/repo/.git"
        assert (
            normalize_repository_identity("\\\\srv\\share\\repo\\.git")
            == "//srv/share/repo/.git"
        )
        assert normalize_repository_identity("/tmp/a\\b/.git") == "/tmp/a\\b/.git"
        assert (
            normalize_repository_identity("unverified-recovery")
            == "unverified-recovery"
        )
        assert normalize_repository_identity("owner/repo") == "owner/repo"
        assert normalize_repository_identity(None) is None

    def test_repository_identities_equal(self) -> None:
        assert repository_identities_equal("/a/repo/.git/", "/a/repo/") is True
        assert repository_identities_equal("C:\\repo\\.git", "c:/repo") is True
        assert repository_identities_equal("/a/repo/.git", "/b/repo") is False
        assert repository_identities_equal("owner/repo", "owner/repo/.git") is False
        assert repository_identities_equal("C:/", "C:/.git") is True
        assert repository_identities_equal("C:", "C:/.git") is False
        assert repository_identities_equal("D:/repo/.git", "D:\\repo\\.git") is True
        assert repository_identities_equal("C:/repo/.git", "c:/repo/.git") is True
        assert repository_identities_equal("D:/repo/.git", "D:/other/.git") is False
        assert repository_identities_equal("D:/repo/.git", None) is False

    def test_check_repository_identity_match(self) -> None:
        ident_a = "/path/to/repo/.git"
        ident_b = "/path/to/other/.git"

        # None recorded (legacy or uninitialized state) is permitted
        assert check_repository_identity_match(ident_a, None) is True

        # Matching identity
        assert check_repository_identity_match(ident_a, ident_a) is True

        # Mismatch
        assert check_repository_identity_match(ident_a, ident_b) is False

        # Windows path separators and drive case normalization
        assert check_repository_identity_match("D:/repo/.git", "D:\\repo\\.git") is True
        assert check_repository_identity_match("C:/repo/.git", "c:/repo/.git") is True
        assert check_repository_identity_match("D:/repo/.git", "D:/other/.git") is False
        assert check_repository_identity_match("D:/repo/.git", None) is True

    def test_assert_repository_identity_match(self) -> None:
        ident_a = "/path/to/repo/.git"
        ident_b = "/path/to/other/.git"

        # Should not raise when matched or None
        assert_repository_identity_match(ident_a, None)
        assert_repository_identity_match(ident_a, ident_a)

        # Should raise on mismatch (fail-closed)
        with pytest.raises(ValueError, match="Repository identity mismatch"):
            assert_repository_identity_match(ident_a, ident_b)
