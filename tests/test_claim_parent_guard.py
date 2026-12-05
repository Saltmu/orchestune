"""Unit tests for Fail-Closed parent/EPIC issue guard in claim admission."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from orchestune.claim import next_selector as next_selector_mod
from orchestune.claim.admission import _detect_parent_issue_failure
from orchestune.claim.contracts import ClaimFailureReason, ClaimRequest
from orchestune.claim.lease_contracts import LeaseOperationResult, LeaseOpStatus
from orchestune.claim.next_selector import run_claim_next_for_workspace
from orchestune.claim.service import claim_task
from orchestune.exit_codes import TaskExitCode
from orchestune.forge import ForgeError, ForgeGraphQLUnavailableError, GitHubForge
from orchestune.issue_parsing import PARENT_MARKER
from orchestune.labels import StatusLabel
from orchestune.ledger.run_state import RunState, load_run_state
from orchestune.models import IssueRecord
from tests.claim_helpers import MockForge, _make_issue

pytestmark = pytest.mark.integration


class _SubIssueForge(MockForge):
    """MockForge supporting configurable sub-issue responses and errors."""

    def __init__(
        self,
        issues: dict[int, IssueRecord] | None = None,
        sub_issues_by_parent: dict[int, list[IssueRecord]] | None = None,
        sub_issues_error: Exception | None = None,
        issues_by_label: dict[str, list[IssueRecord]] | None = None,
    ) -> None:
        super().__init__(issues)
        self._sub_issues_by_parent = dict(sub_issues_by_parent or {})
        self._sub_issues_error = sub_issues_error
        self._issues_by_label = dict(issues_by_label or {})

    def list_issues_by_label(
        self, label: str, state: str = "open", limit: int = 1000
    ) -> list[IssueRecord]:
        del state, limit
        return list(self._issues_by_label.get(label, []))

    def list_sub_issues(self, issue_number: int | str) -> list[IssueRecord]:
        if self._sub_issues_error is not None:
            raise self._sub_issues_error
        return list(self._sub_issues_by_parent.get(int(issue_number), []))


class _MinimalForgeWithoutSubIssues:
    """Minimal fake forge lacking list_sub_issues."""


@pytest.mark.parametrize("dry_run", [True, False])
def test_epic_issue_rejected_without_side_effects(
    claim_env: dict[str, Path], dry_run: bool
) -> None:
    repo_root = claim_env["repo_root"]
    state_path = claim_env["state_path"]
    epic_issue = _make_issue(
        number=500,
        title="[EPIC] Parent Feature",
        body=f"Parent overview\n\n{PARENT_MARKER}\n",
    )
    forge = _SubIssueForge({500: epic_issue})
    request = ClaimRequest(issue_number=500, dry_run=dry_run, state_path=state_path)

    outcome = claim_task(request, forge=forge, cwd=repo_root)

    assert outcome.success is False
    assert outcome.failure is not None
    assert outcome.failure.reason == ClaimFailureReason.PARENT_ISSUE_NOT_CLAIMABLE
    assert outcome.failure.exit_code == TaskExitCode.PARENT_ISSUE_NOT_CLAIMABLE
    assert (
        "orchestune agent claim --next -p 500 --apply --json"
        in outcome.failure.next_actions
    )
    assert forge.labels_added == []
    assert forge.labels_removed == []
    assert load_run_state(state_path).active_worktrees == {}
    assert list((repo_root / "worktrees").iterdir()) == []


def test_non_epic_issue_with_sub_issues_rejected(
    claim_env: dict[str, Path],
) -> None:
    repo_root = claim_env["repo_root"]
    state_path = claim_env["state_path"]
    parent_issue = _make_issue(
        number=600, title="[企画] Umbrella Issue", body="Umbrella"
    )
    child_issue = _make_issue(number=601, title="[FEAT] Child Task")
    forge = _SubIssueForge(
        {600: parent_issue}, sub_issues_by_parent={600: [child_issue]}
    )
    request = ClaimRequest(issue_number=600, dry_run=False, state_path=state_path)

    outcome = claim_task(request, forge=forge, cwd=repo_root)

    assert outcome.success is False
    assert outcome.failure is not None
    assert outcome.failure.reason == ClaimFailureReason.PARENT_ISSUE_NOT_CLAIMABLE
    assert "orchestune agent claim --next -p 600 --json" in outcome.failure.next_actions
    assert forge.labels_added == []
    assert load_run_state(state_path).active_worktrees == {}


def test_normal_issue_without_sub_issues_proceeds(
    claim_env: dict[str, Path],
) -> None:
    repo_root = claim_env["repo_root"]
    state_path = claim_env["state_path"]
    normal_issue = _make_issue(number=700, title="[FEAT] Standalone Task")
    minimal_forge: Any = _MinimalForgeWithoutSubIssues()
    assert _detect_parent_issue_failure(normal_issue, minimal_forge) is None

    forge = _SubIssueForge({700: normal_issue}, sub_issues_by_parent={700: []})
    request = ClaimRequest(issue_number=700, dry_run=True, state_path=state_path)
    outcome = claim_task(request, forge=forge, cwd=repo_root)

    assert outcome.success is True
    assert outcome.issue_number == 700


def test_sub_issues_forge_error_handled_safely() -> None:
    normal_issue = _make_issue(number=800, title="[FEAT] Normal Task")
    epic_issue = _make_issue(
        number=801,
        title="[EPIC] Parent Task",
        body=f"Overview\n\n{PARENT_MARKER}\n",
    )
    forge: Any = _SubIssueForge(sub_issues_error=ForgeError("sub-issues unavailable"))

    assert _detect_parent_issue_failure(normal_issue, forge) is None

    epic_failure = _detect_parent_issue_failure(epic_issue, forge)
    assert epic_failure is not None
    assert epic_failure.reason == ClaimFailureReason.PARENT_ISSUE_NOT_CLAIMABLE


def _rest_only_forge(
    monkeypatch: pytest.MonkeyPatch,
    rest_responses: dict[str, str],
) -> GitHubForge:
    forge = GitHubForge()

    def _fake_run(args: list[str], input_text: str | None = None) -> str:
        if "graphql" in args:
            raise subprocess.CalledProcessError(
                1,
                args,
                stderr="gh: HTTP 403: https://api.github.com/graphql",
            )
        endpoint = next(arg for arg in args if arg.startswith("repos/"))
        return rest_responses[endpoint]

    monkeypatch.setattr(forge, "_run", _fake_run)
    return forge


def test_rest_only_github_forge_allows_leaf_and_rejects_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    leaf_payload = json.dumps(
        {
            "number": 900,
            "title": "[FEAT] Leaf",
            "body": "Body",
            "state": "open",
            "labels": [],
            "created_at": "2026-12-01T00:00:00Z",
            "sub_issues_summary": {"total": 0},
            "issue_dependencies_summary": {"total_blocked_by": 0},
        }
    )
    parent_payload = json.dumps(
        {
            "number": 901,
            "title": "[企画] Parent",
            "body": "Body",
            "state": "open",
            "labels": [],
            "created_at": "2026-12-01T00:00:00Z",
            "sub_issues_summary": {"total": 1},
            "issue_dependencies_summary": {"total_blocked_by": 0},
        }
    )
    child_payload = json.dumps(
        [
            [
                {
                    "number": 902,
                    "title": "[FEAT] Child",
                    "body": "Body",
                    "state": "open",
                    "labels": [],
                    "created_at": "2026-12-01T00:00:00Z",
                    "sub_issues_summary": {"total": 0},
                    "issue_dependencies_summary": {"total_blocked_by": 0},
                }
            ]
        ]
    )
    forge = _rest_only_forge(
        monkeypatch,
        {
            "repos/{owner}/{repo}/issues/900": leaf_payload,
            "repos/{owner}/{repo}/issues/901": parent_payload,
            "repos/{owner}/{repo}/issues/901/sub_issues?per_page=100": child_payload,
        },
    )

    leaf_issue = _make_issue(number=900, title="[FEAT] Leaf")
    parent_issue = _make_issue(number=901, title="[企画] Parent")
    assert _detect_parent_issue_failure(leaf_issue, forge) is None
    parent_failure = _detect_parent_issue_failure(parent_issue, forge)
    assert parent_failure is not None
    assert parent_failure.reason == ClaimFailureReason.PARENT_ISSUE_NOT_CLAIMABLE


def test_rest_missing_sub_issues_summary_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    incomplete_payload = json.dumps(
        {
            "number": 903,
            "title": "[FEAT] Unknown",
            "body": "Body",
            "state": "open",
            "labels": [],
            "created_at": "2026-12-01T00:00:00Z",
        }
    )
    forge = _rest_only_forge(
        monkeypatch,
        {"repos/{owner}/{repo}/issues/903": incomplete_payload},
    )
    with pytest.raises(ForgeGraphQLUnavailableError):
        _detect_parent_issue_failure(
            _make_issue(number=903, title="[FEAT] Unknown"), forge
        )


def test_claim_next_skips_parent_and_claims_leaf(
    claim_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = claim_env["repo_root"]
    state_path = claim_env["state_path"]
    monkeypatch.setattr(
        next_selector_mod,
        "acquire_remote_lease",
        lambda _r, rec: LeaseOperationResult(
            status=LeaseOpStatus.ACQUIRED,
            ref=f"refs/orchestune/leases/issue-{rec.issue_number}",
        ),
    )
    monkeypatch.setattr(
        next_selector_mod, "release_remote_lease", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(next_selector_mod, "list_remote_leases", lambda _r: ())
    parent = _make_issue(number=910, title="[企画] Queued Parent")
    leaf = _make_issue(number=911, title="[FEAT] Queued Leaf")
    child = _make_issue(number=912, title="[FEAT] Subtask of 910")
    forge = _SubIssueForge(
        {910: parent, 911: leaf, 912: child},
        sub_issues_by_parent={910: [child], 911: []},
        issues_by_label={StatusLabel.QUEUED: [parent, leaf]},
    )

    preview = run_claim_next_for_workspace(
        repository_root=repo_root,
        run_state=RunState(),
        forge=forge,
        parent_issue_number=None,
        apply=False,
        ttl_seconds=3600,
        claim_fn=lambda req: claim_task(req, forge=forge, cwd=repo_root),
    )
    assert preview.success is True
    assert preview.issue_number == 911
    assert any(
        s.issue_number == 910 and s.reason == "parent_issue_not_claimable"
        for s in preview.skips
    )

    applied = run_claim_next_for_workspace(
        repository_root=repo_root,
        run_state=RunState(),
        forge=forge,
        parent_issue_number=None,
        apply=True,
        ttl_seconds=3600,
        claim_fn=lambda req: claim_task(
            replace(req, dry_run=True, state_path=state_path),
            forge=forge,
            cwd=repo_root,
        ),
    )
    assert applied.success is True
    assert applied.issue_number == 911


def test_claim_next_skips_more_than_five_parents_without_exhausting_cas_budget(
    claim_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = claim_env["repo_root"]
    state_path = claim_env["state_path"]
    monkeypatch.setattr(
        next_selector_mod,
        "acquire_remote_lease",
        lambda _r, rec: LeaseOperationResult(
            status=LeaseOpStatus.ACQUIRED,
            ref=f"refs/orchestune/leases/issue-{rec.issue_number}",
        ),
    )
    monkeypatch.setattr(
        next_selector_mod, "release_remote_lease", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(next_selector_mod, "list_remote_leases", lambda _r: ())
    parents = [
        _make_issue(number=920 + i, title=f"[企画] Parent {i}") for i in range(6)
    ]
    child = _make_issue(number=999, title="[FEAT] Unqueued Child")
    leaf = _make_issue(number=930, title="[FEAT] Eligible Leaf")
    forge = _SubIssueForge(
        {**{p.number: p for p in parents}, leaf.number: leaf, child.number: child},
        sub_issues_by_parent={**{p.number: [child] for p in parents}, leaf.number: []},
        issues_by_label={StatusLabel.QUEUED: [*parents, leaf]},
    )

    applied = run_claim_next_for_workspace(
        repository_root=repo_root,
        run_state=RunState(),
        forge=forge,
        parent_issue_number=None,
        apply=True,
        ttl_seconds=3600,
        claim_fn=lambda req: claim_task(
            replace(req, dry_run=True, state_path=state_path),
            forge=forge,
            cwd=repo_root,
        ),
    )
    assert applied.success is True
    assert applied.issue_number == 930


def test_parent_scoped_preview_skips_intermediate_parent_with_sub_issues(
    claim_env: dict[str, Path],
) -> None:
    repo_root = claim_env["repo_root"]
    intermediate = _make_issue(
        number=941,
        title="[企画] Intermediate Parent",
        body="```yaml\nsubtask_id: mid\nfootprint: [a.py]\nparent_issue_number: 940\n```",
    )
    leaf = _make_issue(
        number=942,
        title="[FEAT] Leaf Sibling",
        body="```yaml\nsubtask_id: leaf\nfootprint: [b.py]\nparent_issue_number: 940\n```",
    )
    grandchild = _make_issue(number=943, title="[FEAT] Grandchild")
    forge = _SubIssueForge(
        {941: intermediate, 942: leaf, 943: grandchild},
        sub_issues_by_parent={
            940: [intermediate, leaf],
            941: [grandchild],
            942: [],
        },
    )
    preview = run_claim_next_for_workspace(
        repository_root=repo_root,
        run_state=RunState(),
        forge=forge,
        parent_issue_number=940,
        apply=False,
        ttl_seconds=3600,
        claim_fn=lambda req: claim_task(req, forge=forge, cwd=repo_root),
    )
    assert preview.success is True
    assert preview.issue_number == 942
    assert any(
        s.issue_number == 941 and s.reason == "parent_issue_not_claimable"
        for s in preview.skips
    )
