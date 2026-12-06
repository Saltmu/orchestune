"""Tests for live preview, fail-closed checks, and confirmation tokens (#2077)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import orchestune.provisioning.adoption_preview as adoption_preview_mod
from orchestune.claim.lease_contracts import RemoteLeaseEntry, RemoteLeaseRecord
from orchestune.dag.models import ISSUE_SOURCE_ADOPTED, SubTask
from orchestune.issue_parsing import PARENT_MARKER
from orchestune.models import IssueRecord
from orchestune.provisioning.adoption import (
    GITHUB_ISSUE_BODY_LIMIT,
    append_adopted_subtask_metadata,
)
from orchestune.provisioning.adoption_preview import (
    ADOPTION_PREVIEW_TOKEN_PREFIX,
    REMEDIATION_MARKER,
    build_adoption_preview,
    verify_adoption_confirm_token,
)
from tests.fake_forge_support import FakeForge


class _StubForge(FakeForge):
    def __init__(self, issues: dict[int, IssueRecord] | None = None) -> None:
        super().__init__()
        self.issues = dict(issues or {})

    def get_issue(self, issue_number: int | str) -> IssueRecord | None:
        return self.issues.get(int(issue_number))


def _subtask(
    subtask_id: str = "adopt-a",
    issue_number: int = 101,
    *,
    footprint: tuple[str, ...] = ("orchestune/a.py",),
    depends_on: tuple[str, ...] = (),
    priority: str = "high",
    risk: bool = False,
) -> SubTask:
    return SubTask(
        id=subtask_id,
        description=f"Adopt #{issue_number}",
        overview="",
        proposed_changes=(),
        acceptance_criteria=(),
        verification_plan=(),
        footprint=footprint,
        symbols=(),
        depends_on=depends_on,
        priority=priority,
        risk=risk,
        risk_reasons=(),
        issue_source=ISSUE_SOURCE_ADOPTED,
        issue_number=issue_number,
    )


def _issue(
    number: int,
    *,
    state: str = "OPEN",
    title: str = "Existing issue",
    body: str = "Original description.",
    labels: tuple[str, ...] = (),
    parent: dict[str, int] | None = None,
    blocked_by: tuple[int, ...] = (),
) -> IssueRecord:
    return IssueRecord(
        number=number,
        title=title,
        body=body,
        labels=labels,
        created_at="2026-12-01T00:00:00Z",
        state=state,
        parent=parent,
        blocked_by=blocked_by,
    )


def test_build_adoption_preview_success_and_deterministic_token() -> None:
    parent = _issue(
        1899, title="[EPIC] Adopt existing", body=f"Parent\n\n{PARENT_MARKER}"
    )
    child = _issue(101, title="Fix edge case", body="Details here.")
    forge = _StubForge({1899: parent, 101: child})
    subtask = _subtask("fix-edge", 101, risk=True)

    r1 = build_adoption_preview(
        forge,
        [subtask],
        1899,
        parent_issue_source="adopted",
        active_lease_issues=frozenset(),
    )
    r2 = build_adoption_preview(
        forge,
        [subtask],
        1899,
        parent_issue_source="adopted",
        active_lease_issues=frozenset(),
    )

    assert r1.ok is True
    assert r1.problems == ()
    assert r1.token is not None
    assert r1.token.startswith(ADOPTION_PREVIEW_TOKEN_PREFIX)
    assert r1.token == r2.token
    assert len(r1.targets) == 1
    target = r1.targets[0]
    assert target.already_adopted is False
    assert "## Footprint" in target.appended_preview
    assert "status:queued" in target.labels_to_add
    assert "priority:high" in target.labels_to_add
    assert "risk:flagged" in target.labels_to_add
    verify_adoption_confirm_token(r1.token, r2.token)


def test_build_adoption_preview_already_adopted_is_idempotent() -> None:
    subtask = _subtask("adopt-a", 101)
    adopted_body = append_adopted_subtask_metadata(
        "Original text.", subtask, 1899, adopted_at="2026-12-02T00:00:00Z"
    )
    forge = _StubForge(
        {
            1899: _issue(1899, body=PARENT_MARKER),
            101: _issue(101, body=adopted_body, parent={"number": 1899}),
        }
    )

    res = build_adoption_preview(
        forge,
        [subtask],
        1899,
        parent_issue_source="adopted",
        active_lease_issues=frozenset(),
    )

    assert res.ok is True
    assert res.problems == ()
    assert res.token is not None
    assert res.targets[0].already_adopted is True
    assert res.targets[0].appended_preview == ""


def test_rejects_missing_and_closed_issues() -> None:
    forge = _StubForge(
        {
            1899: _issue(1899, body=PARENT_MARKER),
            102: _issue(102, state="CLOSED"),
        }
    )
    res = build_adoption_preview(
        forge,
        [_subtask("missing", 101), _subtask("closed", 102)],
        1899,
        active_lease_issues=frozenset(),
    )

    assert res.ok is False
    assert res.token is None
    codes = {p.code for p in res.problems}
    assert codes == {"issue_not_found", "issue_closed"}


def test_rejects_parent_collision_duplicate_and_parent_marker() -> None:
    forge = _StubForge(
        {
            1899: _issue(1899, body=PARENT_MARKER),
            101: _issue(101, body="normal"),
            102: _issue(102, body=f"epic\n\n{PARENT_MARKER}"),
        }
    )
    res = build_adoption_preview(
        forge,
        [
            _subtask("self-parent", 1899),
            _subtask("dup-1", 101),
            _subtask("dup-2", 101),
            _subtask("is-epic", 102),
        ],
        1899,
        active_lease_issues=frozenset(),
    )

    codes = {p.code for p in res.problems}
    assert {"parent_collision", "duplicate_issue_number", "is_parent_issue"} <= codes
    assert res.token is None


@pytest.mark.parametrize(
    ("parent", "body"),
    [
        ({"number": 999}, "no body parent"),
        (None, "```yaml\nsubtask_id: x\nparent_issue_number: 999\n```"),
    ],
)
def test_rejects_different_parent(parent: dict[str, int] | None, body: str) -> None:
    forge = _StubForge(
        {
            1899: _issue(1899, body=PARENT_MARKER),
            101: _issue(101, body=body, parent=parent),
        }
    )
    res = build_adoption_preview(
        forge, [_subtask("a", 101)], 1899, active_lease_issues=frozenset()
    )
    assert not res.ok
    assert "different_parent" in {p.code for p in res.problems}


@pytest.mark.parametrize(
    "bad_label",
    [
        "status:in-progress",
        "status:done",
        "status:not-needed",
        "status:blocked-human-review",
    ],
)
def test_rejects_disallowed_lifecycle_labels(bad_label: str) -> None:
    forge = _StubForge(
        {
            1899: _issue(1899, body=PARENT_MARKER),
            101: _issue(101, labels=(bad_label,)),
        }
    )
    res = build_adoption_preview(
        forge, [_subtask("a", 101)], 1899, active_lease_issues=frozenset()
    )
    assert not res.ok
    assert "disallowed_lifecycle_label" in {p.code for p in res.problems}


def test_rejects_multiple_lifecycle_labels() -> None:
    forge = _StubForge(
        {
            1899: _issue(1899, body=PARENT_MARKER),
            101: _issue(101, labels=("status:queued", "status:blocked")),
        }
    )
    res = build_adoption_preview(
        forge, [_subtask("a", 101)], 1899, active_lease_issues=frozenset()
    )
    assert not res.ok
    assert "multiple_lifecycle_labels" in {p.code for p in res.problems}


def test_rejects_active_claim_metadata_and_remote_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    forge = _StubForge(
        {
            1899: _issue(1899, body=PARENT_MARKER),
            101: _issue(101, body="```yaml\nclaim_id: claim-abc\n```"),
            102: _issue(102, body="plain"),
        }
    )
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    entry = RemoteLeaseEntry(
        ref="refs/orchestune/leases/issue-102",
        commit_sha="deadbeef",
        record=RemoteLeaseRecord(
            schema_version=1,
            issue_number=102,
            parent_issue_number=1899,
            owner_kind="interactive",
            claim_id="claim-102",
            worker_id="w1",
            footprint=("a.py",),
            shared_contract=None,
            acquired_at="2026-12-01T00:00:00Z",
            expires_at=future,
        ),
    )
    monkeypatch.setattr(
        adoption_preview_mod, "list_remote_leases", lambda _root: (entry,)
    )

    res = build_adoption_preview(
        forge,
        [_subtask("a", 101), _subtask("b", 102)],
        1899,
        repo_root=tmp_path,
    )
    assert not res.ok
    assert [p.code for p in res.problems if p.code == "active_claim_or_lease"] == [
        "active_claim_or_lease",
        "active_claim_or_lease",
    ]


def test_rejects_marker_and_footprint_conflicts() -> None:
    other_adopted = append_adopted_subtask_metadata(
        "text", _subtask("other", 102), 1899
    )
    forge = _StubForge(
        {
            1899: _issue(1899, body=PARENT_MARKER),
            101: _issue(101, body=f"fix\n\n{REMEDIATION_MARKER}"),
            102: _issue(102, body=other_adopted),
            103: _issue(
                103, body="```yaml\nsubtask_id: legacy\nfootprint: [x.py]\n```"
            ),
        }
    )
    res = build_adoption_preview(
        forge,
        [_subtask("a", 101), _subtask("b", 102), _subtask("c", 103)],
        1899,
        active_lease_issues=frozenset(),
    )
    codes = {p.code for p in res.problems}
    assert {"marker_conflict", "footprint_conflict"} <= codes


def test_external_blockers_open_rejected_and_closed_or_planned_allowed() -> None:
    forge = _StubForge(
        {
            1899: _issue(1899, body=PARENT_MARKER),
            101: _issue(101),
            102: _issue(102, blocked_by=(101, 500)),
            103: _issue(103, blocked_by=(501,)),
            500: _issue(500, state="CLOSED"),
            501: _issue(501, state="OPEN"),
        }
    )
    res_ok = build_adoption_preview(
        forge,
        [_subtask("a", 101), _subtask("b", 102, depends_on=("a",))],
        1899,
        active_lease_issues=frozenset(),
    )
    assert res_ok.ok is True

    res_bad = build_adoption_preview(
        forge,
        [_subtask("c", 103)],
        1899,
        active_lease_issues=frozenset(),
    )
    assert not res_bad.ok
    assert {p.code for p in res_bad.problems} == {"unresolved_external_blocker"}


def test_rejects_child_and_parent_body_limit_exceeded() -> None:
    huge_child = "x" * (GITHUB_ISSUE_BODY_LIMIT - 20)
    huge_parent = "p" * (GITHUB_ISSUE_BODY_LIMIT - 20)
    forge = _StubForge(
        {
            1899: _issue(1899, body=f"{huge_parent}\n\n{PARENT_MARKER}"),
            101: _issue(101, body=huge_child),
        }
    )
    raw_frontmatter = {
        "title": "Plan",
        "parent_issue_number": 1899,
        "subtasks": [{"id": "a", "issue_source": "adopted", "issue_number": 101}],
    }
    res = build_adoption_preview(
        forge,
        [_subtask("a", 101)],
        1899,
        raw_frontmatter=raw_frontmatter,
        active_lease_issues=frozenset(),
    )
    assert not res.ok
    assert [p.code for p in res.problems if p.code == "body_limit_exceeded"] == [
        "body_limit_exceeded",
        "body_limit_exceeded",
    ]


def test_token_changes_on_any_mutation_and_verify_rejects_mismatch() -> None:
    parent = _issue(1899, body=PARENT_MARKER)
    child = _issue(101, body="Original text.", labels=("priority:high",))
    forge = _StubForge({1899: parent, 101: child})
    subtask = _subtask("a", 101)

    base = build_adoption_preview(
        forge, [subtask], 1899, active_lease_issues=frozenset()
    )
    assert base.token is not None

    forge.issues[101] = replace(child, body="Original text!")
    body_changed = build_adoption_preview(
        forge, [subtask], 1899, active_lease_issues=frozenset()
    )
    assert body_changed.token != base.token

    forge.issues[101] = replace(child, labels=("priority:medium",))
    label_changed = build_adoption_preview(
        forge, [subtask], 1899, active_lease_issues=frozenset()
    )
    assert label_changed.token != base.token

    forge.issues[101] = child
    fp_changed = build_adoption_preview(
        forge,
        [_subtask("a", 101, footprint=("orchestune/b.py",))],
        1899,
        active_lease_issues=frozenset(),
    )
    assert fp_changed.token != base.token

    with pytest.raises(ValueError, match="missing"):
        verify_adoption_confirm_token(base.token, None)
    with pytest.raises(ValueError, match="missing"):
        verify_adoption_confirm_token(base.token, "   ")
    with pytest.raises(ValueError, match="mismatch"):
        verify_adoption_confirm_token(base.token, fp_changed.token)


def test_token_changes_when_derived_subtask_changes_and_resolves_derived_blockers() -> (
    None
):
    forge = _StubForge(
        {
            1899: _issue(1899, body=PARENT_MARKER),
            101: _issue(101, blocked_by=(102,)),
            102: _issue(102, state="OPEN"),
        }
    )
    adopted = _subtask("a", 101, depends_on=("b",))
    derived = replace(
        _subtask("b", 102, footprint=("orchestune/derived.py",)),
        issue_source="derived",
    )

    res1 = build_adoption_preview(
        forge, [adopted, derived], 1899, active_lease_issues=frozenset()
    )
    assert res1.ok is True
    assert res1.token is not None

    derived_changed = replace(derived, description="Updated derived task")
    res2 = build_adoption_preview(
        forge, [adopted, derived_changed], 1899, active_lease_issues=frozenset()
    )
    assert res2.ok is True
    assert res2.token != res1.token


def test_malformed_adopted_footprint_yaml_is_classified_as_conflict() -> None:
    adopted_body = append_adopted_subtask_metadata(
        "Original description.", _subtask("a", 101), 1899
    ).replace("footprint:", "symbols: [\nfootprint:")
    forge = _StubForge(
        {
            1899: _issue(1899, body=PARENT_MARKER),
            101: _issue(101, body=adopted_body),
        }
    )
    res = build_adoption_preview(
        forge, [_subtask("a", 101)], 1899, active_lease_issues=frozenset()
    )
    assert not res.ok
    assert res.token is None
    assert {p.code for p in res.problems} == {"footprint_conflict"}


def test_preview_allows_unadopted_standalone_footprint_and_issues_token() -> None:
    standalone_body = (
        "## Overview\n"
        "Standalone feature issue.\n\n"
        "## Footprint\n"
        "```yaml\n"
        "subtask_id: adopt-a\n"
        "footprint:\n"
        "  - orchestune/a.py\n"
        "symbols: []\n"
        "depends_on: []\n"
        "```\n"
    )
    forge = _StubForge(
        {
            1899: _issue(1899, body=PARENT_MARKER),
            101: _issue(101, body=standalone_body),
        }
    )
    res = build_adoption_preview(
        forge, [_subtask("adopt-a", 101)], 1899, active_lease_issues=frozenset()
    )
    assert res.ok is True
    assert res.problems == ()
    assert res.token is not None
    assert res.token.startswith(ADOPTION_PREVIEW_TOKEN_PREFIX)
    assert res.targets[0].already_adopted is False
    assert "## Footprint" in res.targets[0].appended_preview
    assert "parent_issue_number: 1899" in res.targets[0].appended_preview


@pytest.mark.parametrize(
    "bad_body",
    [
        "## Footprint\n```yaml\nsubtask_id: a\nparent_issue_number: 999\n```",
        "## Footprint\n```yaml\nsubtask_id: a\nclaim_id: claim-abc\n```",
        "## Footprint\n```yaml\nsubtask_id: a\nowner_kind: interactive\n```",
        "## Footprint\n```yaml\nsubtask_id: a\nreservation_kind: repository\n```",
        (
            "## Footprint\n```yaml\nsubtask_id: a\n```\n\n"
            "## Footprint\n```yaml\nsubtask_id: b\n```"
        ),
        "## Footprint\n```yaml\nfootprint: [broken\n```",
    ],
)
def test_preview_keeps_incompatible_standalone_footprint_blocked(bad_body: str) -> None:
    forge = _StubForge(
        {
            1899: _issue(1899, body=PARENT_MARKER),
            101: _issue(101, body=bad_body),
        }
    )
    res = build_adoption_preview(
        forge, [_subtask("adopt-a", 101)], 1899, active_lease_issues=frozenset()
    )
    assert not res.ok
    assert res.token is None
    assert "footprint_conflict" in {p.code for p in res.problems}
