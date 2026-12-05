from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.forge import (
    BootstrapResult,
    Forge,
    GitHubForge,
    IssueForge,
    LabelSpec,
    PullRequestForge,
    RepoAdminForge,
)
from orchestune.integrator.types import IntegratorConfig
from tests.conftest import FakeForge, IntegratorEnv


def test_guard_events_log_path_fails_on_default_init():
    """`DispatcherConfig` initialized with default `Path('events.jsonl')` should fail immediately in tests."""
    with pytest.raises(pytest.fail.Exception) as exc_info:
        DispatcherConfig(
            parent_issue_number=100,
        )

    assert (
        "DispatcherConfig initialized with default events_log_path ('events.jsonl')"
        in str(exc_info.value)
    )


def test_guard_events_log_path_succeeds_with_explicit_tmp_path(
    tmp_path: Path, fake_forge: MagicMock
):
    """`DispatcherConfig` initialized with explicit isolated `events_log_path` should succeed."""
    config = DispatcherConfig(
        parent_issue_number=100, events_log_path=tmp_path / "events.jsonl"
    )
    assert config.events_log_path == tmp_path / "events.jsonl"


def test_guard_dispatch_cycle_ensure_parent_branch_is_isolated_in_unit_tests():
    """The low-level parent branch guard still rejects unmocked calls."""
    import orchestune.dispatch.phase.rebase

    with pytest.raises(pytest.fail.Exception, match="unmocked `ensure_parent_branch"):
        orchestune.dispatch.phase.rebase.ensure_parent_branch(181)


@pytest.mark.integration
def test_guard_dispatch_cycle_ensure_parent_branch_still_guards_integration_tests():
    """Integration marker alone does not bypass ensure_parent_branch guard."""
    import orchestune.dispatch.phase.rebase

    with pytest.raises(pytest.fail.Exception, match="unmocked `ensure_parent_branch"):
        orchestune.dispatch.phase.rebase.ensure_parent_branch(181)


@pytest.mark.uses_real_parent_branch
def test_guard_dispatch_cycle_ensure_parent_branch_bypasses_with_dedicated_marker():
    """`uses_real_parent_branch` marker bypasses the guard."""
    from tests.conftest import _parent_branch_guard_active

    assert not _parent_branch_guard_active


def test_guard_unmocked_git_fails_in_unit_test():
    """Tests without @pytest.mark.integration fail if they execute real git."""
    from pathlib import Path

    from orchestune.infra.git_cli import run_git

    with pytest.raises(pytest.fail.Exception, match="unmocked real git command"):
        run_git(["version"], cwd=Path.cwd())


@pytest.mark.integration
def test_guard_unmocked_git_permits_in_integration_test():
    """Tests with @pytest.mark.integration are permitted to execute real git."""
    from pathlib import Path

    from orchestune.infra.git_cli import run_git

    proc = run_git(["version"], cwd=Path.cwd())
    assert proc.returncode == 0
    assert "git version" in proc.stdout


def test_guard_forge_fallback_fails_on_default_dispatcher_init(tmp_path: Path):
    """`DispatcherConfig` initialized without explicit forge should fail immediately in tests."""
    with pytest.raises(pytest.fail.Exception) as exc_info:
        DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
        )

    assert "DispatcherConfig initialized with real GitHubForge" in str(exc_info.value)


def test_guard_forge_fallback_fails_on_default_integrator_init():
    """`IntegratorConfig` initialized without explicit forge should fail immediately in tests."""
    with pytest.raises(pytest.fail.Exception) as exc_info:
        IntegratorConfig(
            parent_issue_number=100,
        )

    assert "IntegratorConfig initialized with real GitHubForge" in str(exc_info.value)


def test_guard_forge_fallback_succeeds_with_explicit_mock_forge(tmp_path: Path):
    """Explicitly passing a mock Forge allows DispatcherConfig and IntegratorConfig creation."""
    mock_forge = MagicMock(spec=Forge)
    d_cfg = DispatcherConfig(
        parent_issue_number=100,
        events_log_path=tmp_path / "events.jsonl",
        forge=mock_forge,
    )
    assert d_cfg.forge is mock_forge

    i_cfg = IntegratorConfig(
        parent_issue_number=100,
        forge=mock_forge,
    )
    assert i_cfg.forge is mock_forge


def test_guard_forge_fallback_succeeds_with_fake_forge_fixture(
    tmp_path: Path, fake_forge: MagicMock
):
    """Using fake_forge fixture automatically injects mock forge into DispatcherConfig."""
    d_cfg = DispatcherConfig(
        parent_issue_number=100,
        events_log_path=tmp_path / "events.jsonl",
    )
    assert d_cfg.forge is fake_forge


def test_guard_forge_fallback_succeeds_with_integrator_env_fixture(
    integrator_env: IntegratorEnv,
):
    """Using integrator_env fixture automatically injects mock forge into IntegratorConfig."""
    i_cfg = IntegratorConfig(parent_issue_number=100)
    assert i_cfg.forge is not None
    assert type(i_cfg.forge) is not GitHubForge


@pytest.mark.uses_real_forge
def test_guard_forge_fallback_bypassed_with_uses_real_forge_marker(tmp_path: Path):
    """Tests marked with uses_real_forge can construct unmocked configs."""
    d_cfg = DispatcherConfig(
        parent_issue_number=100,
        events_log_path=tmp_path / "events.jsonl",
    )
    assert type(d_cfg.forge) is GitHubForge

    i_cfg = IntegratorConfig(parent_issue_number=100)
    assert type(i_cfg.forge) is GitHubForge


class TestFakeForgeFixture:
    def test_fake_forge_is_magic_mock_with_forge_spec(self, fake_forge: MagicMock):
        assert isinstance(fake_forge, MagicMock)
        # Verify RepoAdminForge methods
        assert fake_forge.check_auth() is None
        res = fake_forge.ensure_labels((LabelSpec("status:queued", "000000", "desc"),))
        assert isinstance(res, BootstrapResult)

        # Verify IssueForge default returns
        assert fake_forge.list_issues_by_label("status:queued") == []
        assert fake_forge.list_sub_issues(100) == []
        assert fake_forge.get_issue_labels(1) == ()
        assert fake_forge.get_issue(1) is None
        assert fake_forge.get_issue_state(1) == "OPEN"
        assert fake_forge.get_issue_last_reopened_at(1) is None
        assert fake_forge.get_label_actor(1, "status:queued") == ""
        assert fake_forge.get_actor_permission("user") == "none"
        assert fake_forge.list_comments(1) == []
        assert fake_forge.find_open_issues_by_exact_title("Title") == []
        assert fake_forge.find_issues_by_parent_metadata(100) == []

        # Verify PullRequestForge default returns
        assert fake_forge.list_open_prs() == []
        assert fake_forge.list_prs() == []
        assert fake_forge.branch_exists("main") is True
        assert fake_forge.is_branch_merged_into("feature", "main") is False
        assert fake_forge.is_current_branch_tip_merged_into("feature", "main") is False
        assert fake_forge.get_merged_pr_timestamp("feature", "main") is None


class TestFakeForgeClass:
    def test_implements_forge_protocol(self):
        forge = FakeForge()
        assert isinstance(forge, Forge)
        assert isinstance(forge, IssueForge)
        assert isinstance(forge, PullRequestForge)
        assert isinstance(forge, RepoAdminForge)

    def test_issue_lifecycle(self):
        forge = FakeForge()
        issue_num = forge.create_issue(
            title="Feature task",
            body="Task body",
            labels=["status:queued", "priority:high"],
        )
        assert issue_num == 1
        issue = forge.get_issue(1)
        assert issue is not None
        assert issue.number == 1
        assert issue.title == "Feature task"
        assert issue.body == "Task body"
        assert set(issue.labels) == {"status:queued", "priority:high"}
        assert forge.get_issue_state(1) == "OPEN"

        # Update body and title
        forge.update_issue_body(1, "New body")
        forge.update_issue_title(1, "New title")
        issue = forge.get_issue(1)
        assert issue is not None
        assert issue.body == "New body"
        assert issue.title == "New title"

        # Close issue
        forge.close_issue(1, reason="completed", comment="All done")
        assert forge.get_issue_state(1) == "CLOSED"
        comments = forge.list_comments(1)
        assert len(comments) == 1
        assert comments[0]["body"] == "All done"

    def test_label_operations(self):
        forge = FakeForge()
        forge.create_issue(title="Task", body="Body", labels=["status:queued"])
        forge.set_label_actor(1, "status:queued", "alice")

        assert forge.get_issue_labels(1) == ("status:queued",)
        assert forge.get_label_actor(1, "status:queued") == "alice"

        forge.add_label(1, "status:in-progress", actor="bob")
        assert "status:in-progress" in forge.get_issue_labels(1)
        assert forge.get_label_actor(1, "status:in-progress") == "bob"

        forge.remove_label(1, "status:queued")
        assert "status:queued" not in forge.get_issue_labels(1)

        # list_issues_by_label
        open_tasks = forge.list_issues_by_label("status:in-progress")
        assert len(open_tasks) == 1
        assert open_tasks[0].number == 1

    def test_sub_issues_and_relationships(self):
        forge = FakeForge()
        parent_num = forge.create_issue(title="Epic", body="Parent body")
        child_num = forge.create_issue(title="Child", body="Child body")

        forge.add_sub_issue(parent_num, child_num)
        sub_issues = forge.list_sub_issues(parent_num)
        assert len(sub_issues) == 1
        assert sub_issues[0].number == child_num

        forge.set_blocked_by(child_num, 999)
        child = forge.get_issue(child_num)
        assert child is not None
        assert child.blocked_by == (999,)

        # Metadata-only child discovery
        metadata_child = forge.create_issue(
            title="Metadata Child",
            body="```yaml\nfootprint:\n  parent_issue_number: 1\n```",
        )
        found = forge.find_issues_by_parent_metadata(1)
        found_numbers = {i.number for i in found}
        assert child_num in found_numbers
        assert metadata_child in found_numbers

    def test_pull_request_operations(self):
        forge = FakeForge()
        pr_num = forge.create_pull_request(
            head="feat/foo",
            base="parent/issue-100",
            title="Add foo",
            body="PR body",
        )
        assert pr_num == 1
        open_prs = forge.list_open_prs()
        assert len(open_prs) == 1
        assert open_prs[0].number == 1
        assert open_prs[0].head_ref == "feat/foo"
        assert open_prs[0].base_ref == "parent/issue-100"
        assert open_prs[0].is_cross_repository is False

        forge.update_pull_request(1, title="New PR title", body="New PR body")
        pr = forge.get_pr(1)
        assert pr is not None
        assert pr.head_ref == "feat/foo"

        assert forge.branch_exists("feat/foo") is True
        forge.merge_pull_request(1)
        assert forge.is_branch_merged_into("feat/foo", "parent/issue-100") is True
        assert forge.get_merged_pr_timestamp("feat/foo", "parent/issue-100") is not None
        assert len(forge.list_open_prs()) == 0

        all_prs = forge.list_prs(state="all")
        assert len(all_prs) == 1
        assert all_prs[0].state == "MERGED"
        assert all_prs[0].closed_at != ""

        forge.delete_branch("feat/foo")
        assert forge.branch_exists("feat/foo") is False

    def test_close_pull_request_is_idempotent_and_keeps_a_merged_pr_merged(self):
        forge = FakeForge()
        first = forge.create_pull_request("feat/a", "parent/issue-1", "t", "b")
        second = forge.create_pull_request("feat/b", "parent/issue-1", "t", "b")
        forge.merge_pull_request(second)

        forge.close_pull_request(first)
        forge.close_pull_request(first)
        forge.close_pull_request(second)

        assert forge.list_open_prs() == []
        assert [pr.state for pr in forge.list_prs(state="closed")] == ["CLOSED"]
        assert forge.get_pull_request(first).state == "CLOSED"
        assert forge.get_pull_request(first).closed_at != ""
        assert forge.get_pull_request(second).state == "MERGED"
        assert forge.branch_exists("feat/a") is True

    def test_seed_pr_state_inference(self):
        forge = FakeForge()
        from orchestune.models import PrRecord

        merged_pr = PrRecord(
            number=42,
            head_ref="feat/bar",
            base_ref="parent/issue-10",
            changed_files=(),
            state="MERGED",
            closed_at="2026-08-23T12:00:00Z",
        )
        forge.seed_pr(merged_pr)
        assert forge.list_open_prs() == []
        all_prs = forge.list_prs(state="all")
        assert len(all_prs) == 1
        assert all_prs[0].number == 42
        assert forge.is_branch_merged_into("feat/bar", "parent/issue-10") is True
        assert (
            forge.get_merged_pr_timestamp("feat/bar", "parent/issue-10")
            == "2026-08-23T12:00:00Z"
        )

    def test_actor_permissions_and_reopen(self):
        forge = FakeForge()
        forge.set_actor_permission("charlie", "admin")
        assert forge.get_actor_permission("charlie") == "admin"
        assert forge.get_actor_permission("unknown") == "none"

        forge.create_issue(title="Task", body="Body")
        forge.set_issue_last_reopened_at(1, "2026-08-23T10:00:00Z")
        assert forge.get_issue_last_reopened_at(1) == "2026-08-23T10:00:00Z"


def test_root_events_log_constant() -> None:
    from tests.conftest import _ROOT_EVENTS_LOG

    expected = Path(__file__).resolve().parent.parent / "events.jsonl"
    assert _ROOT_EVENTS_LOG == expected


def test_events_log_state_helper(tmp_path: Path) -> None:
    from tests.conftest import _events_log_state

    missing_file = tmp_path / "nonexistent.jsonl"
    assert _events_log_state(missing_file) is None

    existing_file = tmp_path / "events.jsonl"
    existing_file.write_text("hello\n", encoding="utf-8")
    st = existing_file.stat()
    assert _events_log_state(existing_file) == (st.st_mtime, st.st_size)

    # PermissionError or unexpected OSError must not be caught
    from unittest.mock import patch

    with patch.object(Path, "stat", side_effect=PermissionError("denied")):
        with pytest.raises(PermissionError):
            _events_log_state(existing_file)


def test_guard_events_log_path_stat_aggregation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_guard_events_log_path calls _events_log_state once before and once after."""
    from tests import conftest
    from tests.conftest import _guard_events_log_path

    call_count = 0
    test_file = tmp_path / "fake_events.jsonl"
    monkeypatch.setattr(conftest, "_ROOT_EVENTS_LOG", test_file)

    orig_events_log_state = getattr(conftest, "_events_log_state", None)
    if orig_events_log_state is not None:

        def spy_events_log_state(path: Path):
            nonlocal call_count
            call_count += 1
            return orig_events_log_state(path)

        monkeypatch.setattr(conftest, "_events_log_state", spy_events_log_state)

    gen = cast(Any, _guard_events_log_path).__wrapped__()
    next(gen)
    assert call_count == 1, "Must call state check once before test"

    with pytest.raises(StopIteration):
        next(gen)
    assert call_count == 2, "Must call state check once after test"


def test_function_autouse_fixtures_do_not_request_monkeypatch() -> None:
    """#2188: Optimized function-scoped autouse fixtures must not request monkeypatch."""
    import inspect

    from tests import conftest

    for name in (
        "_guard_events_log_path",
        "_guard_dispatch_cycle_ensure_parent_branch",
        "github_access_isolation",
        "stub_claim_workspace_git_repo",
    ):
        fn = getattr(conftest, name)
        sig = inspect.signature(cast(Any, fn).__wrapped__)
        assert (
            "monkeypatch" not in sig.parameters
        ), f"{name} should not request monkeypatch per test"


def test_parent_branch_guard_allows_per_test_monkeypatch_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2188: Per-test monkeypatch.setattr overrides the session wrapper and restores it."""
    import orchestune.dispatch.phase.rebase as phase_rebase

    called_with: list[int] = []
    monkeypatch.setattr(
        phase_rebase,
        "ensure_parent_branch",
        lambda parent_issue_number, **_kwargs: called_with.append(parent_issue_number),
    )
    phase_rebase.ensure_parent_branch(2188)
    assert called_with == [2188]

    monkeypatch.undo()
    with pytest.raises(pytest.fail.Exception, match="unmocked `ensure_parent_branch"):
        phase_rebase.ensure_parent_branch(2188)
