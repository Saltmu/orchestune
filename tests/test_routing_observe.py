"""Read-only observation tests for `orchestune.routing.observe`."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from orchestune.claim.workspace import resolve_claim_workspace
from orchestune.forge import ForgeGraphQLUnavailableError
from orchestune.issue_parsing import PARENT_MARKER
from orchestune.models import IssueRecord
from orchestune.routing.contracts import RouteRequest
from orchestune.routing.decide import decide_route
from orchestune.routing.observe import observe_route_state

pytestmark = pytest.mark.integration


class _ReadOnlyFakeForge:
    """Fake forge that fails if any mutating method is called."""

    def __init__(
        self,
        issues: dict[int, IssueRecord],
        sub_issues: dict[int, list[IssueRecord]] | None = None,
        metadata_children: dict[int, list[IssueRecord]] | None = None,
        sub_issue_error: Exception | None = None,
    ) -> None:
        self.issues = issues
        self.sub_issues = sub_issues or {}
        self.metadata_children = metadata_children or {}
        self.sub_issue_error = sub_issue_error
        self.calls: list[str] = []

    def check_auth(self) -> None:
        self.calls.append("check_auth")

    def get_issue(self, number: int) -> IssueRecord:
        self.calls.append(f"get_issue:{number}")
        return self.issues[number]

    def list_sub_issues(self, number: int) -> list[IssueRecord]:
        self.calls.append(f"list_sub_issues:{number}")
        if self.sub_issue_error is not None:
            raise self.sub_issue_error
        return self.sub_issues.get(number, [])

    def find_issues_by_parent_metadata(self, number: int) -> list[IssueRecord]:
        self.calls.append(f"find_issues_by_parent_metadata:{number}")
        return self.metadata_children.get(number, [])

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"Unexpected mutating or unknown forge call: {name}")


def _init_git_repo(path: Path, slug: str) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "t@e.com"],
        cwd=path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "T"], cwd=path, check=True, capture_output=True
    )
    (path / "README.md").write_text("# test\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "README.md"], cwd=path, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "remote", "add", "origin", f"https://github.com/{slug}.git"],
        cwd=path,
        check=True,
        capture_output=True,
    )
    return path


def test_observe_has_zero_local_or_github_mutations(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo", "acme/alpha")
    forge = _ReadOnlyFakeForge(
        issues={
            10: IssueRecord(
                number=10,
                title="Task",
                body="do x",
                labels=(),
                state="OPEN",
                created_at="2026-01-01T00:00:00Z",
            )
        }
    )
    obs = observe_route_state(
        RouteRequest(intent="status", issue_ref="#10", cwd=repo),
        forge=forge,
    )
    assert obs.issue_state == "OPEN"
    assert obs.claim_state == "none"
    assert not (repo / "run_state.json").exists()
    assert set(forge.calls).issubset(
        {
            "check_auth",
            "get_issue:10",
            "list_sub_issues:10",
            "find_issues_by_parent_metadata:10",
        }
    )


def test_parent_epic_detected_without_agents_md(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "external", "acme/ext")
    assert not (repo / ".agents" / "AGENTS.md").exists()

    # Case 1: [EPIC] + PARENT_MARKER
    forge_marker = _ReadOnlyFakeForge(
        issues={
            20: IssueRecord(
                number=20,
                title="[EPIC] Big feature",
                body=f"Plan\n{PARENT_MARKER}\n",
                labels=(),
                state="OPEN",
                created_at="2026-01-01T00:00:00Z",
            )
        }
    )
    obs1 = observe_route_state(
        RouteRequest(intent="implement", issue_ref="#20", cwd=repo),
        forge=forge_marker,
    )
    assert obs1.is_parent_epic is True
    assert (
        decide_route(RouteRequest(intent="implement", issue=20), obs1).route
        == "delegate_worker_pull"
    )

    # Case 2: sub-issues without [EPIC] prefix
    forge_sub = _ReadOnlyFakeForge(
        issues={
            21: IssueRecord(
                number=21,
                title="Umbrella",
                body="",
                labels=(),
                state="OPEN",
                created_at="2026-01-01T00:00:00Z",
            )
        },
        sub_issues={
            21: [
                IssueRecord(
                    number=22,
                    title="Child",
                    body="",
                    labels=(),
                    state="OPEN",
                    created_at="2026-01-01T00:00:00Z",
                )
            ]
        },
    )
    obs2 = observe_route_state(
        RouteRequest(intent="implement", issue_ref="#21", cwd=repo),
        forge=forge_sub,
    )
    assert obs2.is_parent_epic is True
    assert (
        decide_route(RouteRequest(intent="implement", issue=21), obs2).route
        == "delegate_worker_pull"
    )


def test_handed_off_claim_blocks_reimplementation_and_isolates_repos(
    tmp_path: Path,
) -> None:
    repo_a = _init_git_repo(tmp_path / "repo-a", "acme/alpha")
    repo_b = _init_git_repo(tmp_path / "repo-b", "acme/beta")

    from orchestune.ledger.active_records import (
        ActiveCompletionJournal,
        ActiveWorktree,
        ActiveWorktreeCore,
        ClaimInfo,
    )
    from orchestune.ledger.run_state import RunState, save_run_state

    ws_a = resolve_claim_workspace(repo_a)
    active = ActiveWorktree(
        core=ActiveWorktreeCore(
            issue_number=10,
            branch="task/issue-10",
            worktree_path=(repo_a / "worktrees" / "task-10").as_posix(),
            declared_footprint=(),
        ),
        claim=ClaimInfo(
            claim_id="claim-a-10",
            owner_kind="interactive",
            repository_id=ws_a.repository_identity,
        ),
        completion=ActiveCompletionJournal(
            completion_handoff_ready=True,
            completion_id="comp-a-10",
        ),
    )
    save_run_state(RunState(active_worktrees={"10": active}), ws_a.run_state_path)

    forge = _ReadOnlyFakeForge(
        issues={
            10: IssueRecord(
                number=10,
                title="Task 10",
                body="",
                labels=(),
                state="OPEN",
                created_at="2026-01-01T00:00:00Z",
            )
        }
    )

    obs_a = observe_route_state(
        RouteRequest(intent="implement", issue_ref="#10", cwd=repo_a),
        forge=forge,
    )
    assert obs_a.claim_state == "handed_off"
    assert (
        decide_route(RouteRequest(intent="implement", issue=10), obs_a).route
        == "already_handed_off"
    )

    # Repo B has no run_state.json -> completely isolated from Repo A's claim on #10
    obs_b = observe_route_state(
        RouteRequest(intent="implement", issue_ref="#10", cwd=repo_b),
        forge=forge,
    )
    assert obs_b.claim_state == "none"


def test_detects_parent_via_metadata_linked_children_without_epic_marker(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(tmp_path / "repo", "acme/alpha")
    child_body = "```yaml\nparent_issue_number: 31\n```\n"
    forge = _ReadOnlyFakeForge(
        issues={
            31: IssueRecord(
                number=31,
                title="Umbrella task without EPIC tag",
                body="No marker",
                labels=(),
                state="OPEN",
                created_at="2026-01-01T00:00:00Z",
            )
        },
        metadata_children={
            31: [
                IssueRecord(
                    number=32,
                    title="Metadata-linked child",
                    body=child_body,
                    labels=(),
                    state="OPEN",
                    created_at="2026-01-01T00:00:00Z",
                )
            ]
        },
    )
    obs = observe_route_state(
        RouteRequest(intent="implement", issue_ref="#31", cwd=repo),
        forge=forge,
    )
    assert obs.is_parent_epic is True
    assert "sub_issues:1" in obs.parent_evidence
    assert (
        decide_route(RouteRequest(intent="implement", issue=31), obs).route
        == "delegate_worker_pull"
    )


def test_stops_routing_when_parent_relationship_observation_fails(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(tmp_path / "repo", "acme/alpha")
    forge = _ReadOnlyFakeForge(
        issues={
            41: IssueRecord(
                number=41,
                title="Ambiguous issue",
                body="No marker",
                labels=(),
                state="OPEN",
                created_at="2026-01-01T00:00:00Z",
            )
        },
        sub_issue_error=ForgeGraphQLUnavailableError("GraphQL rate limit"),
    )
    obs = observe_route_state(
        RouteRequest(intent="implement", issue_ref="#41", cwd=repo),
        forge=forge,
    )
    assert obs.issue_fetch_error is not None
    decision = decide_route(RouteRequest(intent="implement", issue=41), obs)
    assert decision.route == "stop_observation_failed"
    assert decision.requires_confirmation is True


def test_default_capability_detection_finds_installed_recovery_plan(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(tmp_path / "repo", "acme/alpha")
    forge = _ReadOnlyFakeForge(
        issues={
            51: IssueRecord(
                number=51,
                title="Stopped task",
                body="",
                labels=("status:blocked",),
                state="OPEN",
                created_at="2026-01-01T00:00:00Z",
            )
        }
    )
    obs = observe_route_state(
        RouteRequest(intent="resume", issue_ref="#51", cwd=repo),
        forge=forge,
    )
    assert obs.recovery_plan_supported is True
    decision = decide_route(RouteRequest(intent="resume", issue=51), obs)
    assert decision.route == "recovery_plan_preview"
    assert decision.next_action.argv == (
        "orchestune",
        "recover",
        "--issue",
        "51",
        "--plan",
        "--json",
    )


def test_active_interactive_claim_requires_caller_in_claimed_worktree(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(tmp_path / "repo", "acme/alpha")
    wt = tmp_path / "wt-61"
    subprocess.run(
        ["git", "worktree", "add", "-b", "task/issue-61", str(wt)],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    from orchestune.ledger.active_records import (
        ActiveWorktree,
        ActiveWorktreeCore,
        ClaimInfo,
    )
    from orchestune.ledger.run_state import RunState, save_run_state
    from orchestune.worktree_ops.claim_marker import write_claim_marker

    ws = resolve_claim_workspace(repo)
    active = ActiveWorktree(
        core=ActiveWorktreeCore(
            issue_number=61,
            branch="task/issue-61",
            worktree_path=wt.as_posix(),
            declared_footprint=(),
        ),
        claim=ClaimInfo(
            claim_id="claim-61",
            owner_kind="interactive",
            repository_id=ws.repository_identity,
        ),
    )
    save_run_state(RunState(active_worktrees={"61": active}), ws.run_state_path)
    write_claim_marker(
        wt,
        claim_id="claim-61",
        branch="task/issue-61",
        base_sha=None,
        branch_created=True,
    )
    sess = wt / ".orchestune" / "tmp" / "task-61-20261213T000000Z-abcd"
    sess.mkdir(parents=True)
    (sess / "implementation-plan.md").write_text("# Plan\n", encoding="utf-8")

    forge = _ReadOnlyFakeForge(
        issues={
            61: IssueRecord(
                number=61,
                title="Task 61",
                body="",
                labels=(),
                state="OPEN",
                created_at="2026-01-01T00:00:00Z",
            )
        }
    )

    # From primary checkout: NOT the claim owner -> unknown_owner -> confirm_owner
    obs_primary = observe_route_state(
        RouteRequest(intent="implement", issue_ref="#61", cwd=repo),
        forge=forge,
    )
    assert obs_primary.claim_state == "unknown_owner"
    dec_primary = decide_route(RouteRequest(intent="implement", issue=61), obs_primary)
    assert dec_primary.route == "confirm_owner"
    assert dec_primary.requires_confirmation is True

    # From inside the claimed worktree: verified owner -> own_active -> workflow_next
    obs_wt = observe_route_state(
        RouteRequest(intent="implement", issue_ref="#61", cwd=wt),
        forge=forge,
    )
    assert obs_wt.claim_state == "own_active"
    assert obs_wt.session_valid is True
    dec_wt = decide_route(RouteRequest(intent="implement", issue=61), obs_wt)
    assert dec_wt.route == "workflow_next"
    assert dec_wt.requires_confirmation is False


def test_workflow_detection_uses_caller_linked_worktree_not_primary(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(tmp_path / "repo", "acme/alpha")
    wt = tmp_path / "wt-wf"
    subprocess.run(
        ["git", "worktree", "add", "-b", "feature/wf", str(wt)],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    # Primary checkout has no AGENTS.md, while the linked worktree defines a complete workflow
    (wt / "AGENTS.md").write_text(
        "# Discipline\nRun `orchestune agent claim <N> --apply` and `orchestune agent complete --apply`.\n",
        encoding="utf-8",
    )
    obs = observe_route_state(RouteRequest(intent="plan", cwd=wt))
    assert obs.workflow_status == "custom_complete"
    assert "AGENTS.md" in obs.workflow_targets


@pytest.mark.parametrize(
    "intent",
    ["local", "local_status", "local_resume", "local_result"],
)
def test_local_intents_skip_github_auth_remote_and_issue_lookup(
    tmp_path: Path,
    intent: str,
) -> None:
    repo = tmp_path / "no-remote-repo"
    repo.mkdir(parents=True)
    subprocess.run(
        ["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True
    )
    sub = repo / "nested"
    sub.mkdir()

    class _FailOnCallForge:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(
                f"GitHub forge must not be called for {intent}: {name}"
            )

    before = sorted(
        p.relative_to(repo).as_posix() for p in repo.rglob("*") if ".git" not in p.parts
    )
    obs = observe_route_state(
        RouteRequest(intent=intent, cwd=sub),  # type: ignore[arg-type]
        forge=_FailOnCallForge(),
    )
    after = sorted(
        p.relative_to(repo).as_posix() for p in repo.rglob("*") if ".git" not in p.parts
    )
    assert obs.repo_error is None
    assert obs.auth_ok is None
    assert obs.target.checkout_root == repo.resolve().as_posix()
    assert before == after
