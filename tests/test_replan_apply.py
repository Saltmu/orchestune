from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from orchestune.dag.parsing import extract_frontmatter_and_body
from orchestune.forge import RelationshipUnavailableError
from orchestune.issue_parsing import (
    decomposition_plan_from_parent_body,
    embed_decomposition_plan_in_parent_body,
    parent_issue_number_from_body,
)
from orchestune.models import IssueRecord, PrRecord
from orchestune.provisioning.plan import GITHUB_ISSUE_BODY_LIMIT
from orchestune.provisioning.plan_manifest import (
    PROJECTED_ISSUE_NUMBER,
    project_plan_manifest,
)
from orchestune.replan.apply import apply_replan
from orchestune.replan.audit import replan_audit_marker, retirement_marker
from orchestune.replan.plan import load_replan_plan
from orchestune.replan.preview import build_replan_preview
from orchestune.replan.snapshot import collect_replan_snapshot

PARENT = 693
OLD_PLAN = {
    "title": "Old plan",
    "parent_issue_number": PARENT,
    "parent_issue_source": "adopted",
    "subtasks": [
        {"id": "old-a", "description": "Old A", "issue_number": 10},
    ],
}
PLAN_TEXT = """\
---
title: New plan
parent_issue_number: 693
parent_issue_source: adopted
plan_revision: keep-this-local-value
subtasks:
  - id: task-a
    description: Prepare A
    priority: high
    footprint: [orchestune/a.py]
    symbols: [a.prepare]
    depends_on: []
    issue_number: null
  - id: task-b
    description: Prepare B
    priority: medium
    footprint: [orchestune/b.py]
    symbols: [b.prepare]
    depends_on: [task-a]
    issue_number: null
---

# New plan prose
"""
# Plan grammar variants that `load_plan` normalizes: padded IDs and the empty
# scalar it also accepts as an unassigned Issue number.
PADDED_ID_PLAN_TEXT = PLAN_TEXT.replace("  - id: task-", '  - id: " task-').replace(
    "\n    description:", ' "\n    description:'
)
EMPTY_ISSUE_NUMBER_PLAN_TEXT = PLAN_TEXT.replace(
    "issue_number: null", "issue_number: ''"
)
# A plan still carrying the Issue numbers of an interrupted earlier apply.
STALE_ISSUE_NUMBER_PLAN_TEXT = PLAN_TEXT.replace(
    "issue_number: null", "issue_number: 1", 1
).replace("issue_number: null", "issue_number: 2", 1)
TEMPLATE = """\
# [FEAT] {{subtask_id}}: {{description}}

## Overview
{{overview}}

## Proposed Changes
{{proposed_changes}}

## Acceptance Criteria
{{acceptance_criteria}}

## Verification Plan
{{verification_plan}}

```yaml
subtask_id: {{subtask_id_yaml}}
footprint: {{footprint}}
symbols: {{symbols}}
depends_on: {{depends_on}}
shared_contract: {{shared_contract}}
writes_shared_contract: {{writes_shared_contract}}
parent_issue_number: {{parent_issue_number}}
execution_profile: {{execution_profile}}
```
"""


class FakeReplanForge:
    def __init__(self, *, old_status: str = "status:queued") -> None:
        parent_body = embed_decomposition_plan_in_parent_body(
            "Requirements stay here.\n\n## Human Notes\nDo not rewrite me.\n", OLD_PLAN
        )
        self.issues: dict[int, dict[str, Any]] = {
            PARENT: {
                "title": "[EPIC] Parent",
                "body": parent_body,
                "labels": [],
                "state": "OPEN",
            },
            10: {
                "title": "Old A",
                "body": "```yaml\nsubtask_id: old-a\nparent_issue_number: 693\n```\n",
                "labels": [old_status],
                "state": "OPEN",
            },
        }
        self.parents = {10: PARENT}
        self.blockers: dict[int, set[int]] = {}
        self.comments: dict[int, list[str]] = {}
        self.mutations: list[str] = []
        self.next_number = 100
        self.fail_after: str | None = None

    def _mutated(self, operation: str) -> None:
        self.mutations.append(operation)
        if self.fail_after == operation:
            self.fail_after = None
            raise RuntimeError(f"simulated crash after {operation}")

    def _record(self, number: int) -> IssueRecord:
        issue = self.issues[number]
        return IssueRecord(
            number,
            str(issue["title"]),
            str(issue["body"]),
            tuple(issue["labels"]),
            "",
            state=str(issue["state"]),
            parent=(
                {"number": self.parents[number]} if number in self.parents else None
            ),
            blocked_by=tuple(sorted(self.blockers.get(number, set()))),
        )

    def get_issue(self, issue_number: int | str) -> IssueRecord | None:
        number = int(issue_number)
        return self._record(number) if number in self.issues else None

    def list_sub_issues(self, parent_issue_number: int | str) -> list[IssueRecord]:
        parent = int(parent_issue_number)
        return [
            self._record(number)
            for number in sorted(self.issues)
            if self.parents.get(number) == parent
        ]

    def find_issues_by_parent_metadata(
        self, parent_issue_number: int | str
    ) -> list[IssueRecord]:
        parent = int(parent_issue_number)
        return [
            self._record(number)
            for number in sorted(self.issues)
            if number != parent
            and parent_issue_number_from_body(str(self.issues[number]["body"]))
            == parent
        ]

    def list_prs(self, state: str = "open", **_: object) -> list[PrRecord]:
        assert state == "merged"
        return []

    def create_issue(self, title: str, body: str, labels: Sequence[str] = ()) -> int:
        number = self.next_number
        self.next_number += 1
        self.issues[number] = {
            "title": title,
            "body": body,
            "labels": list(labels),
            "state": "OPEN",
        }
        self._mutated(f"create:{number}")
        return number

    def update_issue_body(self, issue_number: int | str, body: str) -> None:
        number = int(issue_number)
        self.issues[number]["body"] = body
        self._mutated("parent-body" if number == PARENT else f"body:{number}")

    def add_sub_issue(
        self, parent_issue_number: int | str, child_issue_number: int | str
    ) -> None:
        parent, child = int(parent_issue_number), int(child_issue_number)
        if self.parents.get(child) == parent:
            return
        self.parents[child] = parent
        self._mutated(f"parent:{child}")

    def remove_sub_issue(
        self, parent_issue_number: int | str, child_issue_number: int | str
    ) -> None:
        parent, child = int(parent_issue_number), int(child_issue_number)
        if self.parents.get(child) != parent:
            return
        del self.parents[child]
        self._mutated(f"detach:{child}")

    def set_blocked_by(
        self, issue_number: int | str, blocking_issue_number: int | str
    ) -> None:
        number, blocker = int(issue_number), int(blocking_issue_number)
        if blocker in self.blockers.setdefault(number, set()):
            return
        self.blockers[number].add(blocker)
        self._mutated(f"blocked:{number}:{blocker}")

    def add_label(self, issue_number: int | str, label: str) -> None:
        number = int(issue_number)
        labels = self.issues[number]["labels"]
        if label in labels:
            return
        labels.append(label)
        self._mutated(f"label+:{number}:{label}")

    def remove_label(self, issue_number: int | str, label: str) -> None:
        number = int(issue_number)
        labels = self.issues[number]["labels"]
        if label not in labels:
            return
        labels.remove(label)
        self._mutated(f"label-:{number}:{label}")

    def get_issue_labels(self, issue_number: int | str) -> tuple[str, ...]:
        return tuple(self.issues[int(issue_number)]["labels"])

    def get_issue_state(self, issue_number: int | str) -> str:
        return str(self.issues[int(issue_number)]["state"])

    def close_issue(
        self, issue_number: int | str, reason: str, comment: str | None = None
    ) -> None:
        assert reason == "not planned"
        assert comment is None
        number = int(issue_number)
        if self.issues[number]["state"] == "CLOSED":
            return
        self.issues[number]["state"] = "CLOSED"
        self._mutated(f"close:{number}")

    def add_comment(self, issue_number: int | str, body: str) -> None:
        number = int(issue_number)
        self.comments.setdefault(number, []).append(body)
        marker = "audit" if number == PARENT else "retirement"
        self._mutated(f"comment:{marker}:{number}")

    def list_comments(self, issue_number: int | str) -> list[dict[str, Any]]:
        return [
            {"body": body, "author": "test", "created_at": ""}
            for body in self.comments.get(int(issue_number), [])
        ]


class DegradedForge(FakeReplanForge):
    def add_sub_issue(
        self, parent_issue_number: int | str, child_issue_number: int | str
    ) -> None:
        if int(child_issue_number) == 10:
            return super().add_sub_issue(parent_issue_number, child_issue_number)
        raise RelationshipUnavailableError("native parents unavailable")

    def remove_sub_issue(
        self, parent_issue_number: int | str, child_issue_number: int | str
    ) -> None:
        raise RelationshipUnavailableError("native parents unavailable")

    def set_blocked_by(
        self, issue_number: int | str, blocking_issue_number: int | str
    ) -> None:
        raise RelationshipUnavailableError("native dependencies unavailable")


@pytest.fixture
def replan_files(tmp_path: Path) -> tuple[Path, Path]:
    plan = tmp_path / "decomposition_plan.md"
    plan.write_text(PLAN_TEXT, encoding="utf-8")
    template = tmp_path / "issue_template.md"
    template.write_text(TEMPLATE, encoding="utf-8")
    return plan, template


def preview_token(forge: FakeReplanForge, plan: Path) -> str:
    return build_replan_preview(
        load_replan_plan(plan), collect_replan_snapshot(forge, PARENT)
    ).preview_token


def test_apply_rejects_stale_token_before_the_first_write(
    replan_files: tuple[Path, Path],
) -> None:
    plan, template = replan_files
    forge = FakeReplanForge()

    with pytest.raises(ValueError, match="preview token"):
        apply_replan(
            plan,
            "replan-preview-v1:sha256:" + "0" * 64,
            forge=forge,
            template_path=template,
            repo_root=plan.parent,
        )

    assert forge.mutations == []
    assert "issue_number: null" in plan.read_text(encoding="utf-8")


def test_apply_rejects_unwritable_plan_before_creating_replacement_issues(
    replan_files: tuple[Path, Path],
) -> None:
    plan, template = replan_files
    plan.write_text(
        plan.read_text(encoding="utf-8").replace("  - id: task-a", '  - "id": task-a'),
        encoding="utf-8",
    )
    forge = FakeReplanForge()

    with pytest.raises(ValueError, match="task-a"):
        apply_replan(
            plan,
            preview_token(forge, plan),
            forge=forge,
            template_path=template,
            repo_root=plan.parent,
        )

    assert forge.mutations == []


def test_apply_rejects_an_unsafe_old_generation_before_writing(
    replan_files: tuple[Path, Path],
) -> None:
    plan, template = replan_files
    forge = FakeReplanForge(old_status="status:in-progress")

    with pytest.raises(ValueError, match="cannot be applied automatically"):
        apply_replan(
            plan,
            preview_token(forge, plan),
            forge=forge,
            template_path=template,
            repo_root=plan.parent,
        )

    assert forge.mutations == []


def test_apply_prepares_new_generation_then_retires_and_switches_parent_plan(
    replan_files: tuple[Path, Path],
) -> None:
    plan, template = replan_files
    forge = FakeReplanForge()

    result = apply_replan(
        plan,
        preview_token(forge, plan),
        forge=forge,
        template_path=template,
        repo_root=plan.parent,
    )

    assert result.created_issue_numbers == (100, 101)
    assert result.reused_issue_numbers == ()
    assert result.retired_issue_numbers == (10,)
    assert result.degraded is False
    assert forge.parents == {100: PARENT, 101: PARENT}
    assert forge.blockers == {101: {100}}
    assert forge.issues[10]["labels"] == ["status:not-needed"]
    assert forge.issues[10]["state"] == "CLOSED"
    assert retirement_marker(result.plan_revision) in forge.comments[10][0]
    assert replan_audit_marker(result.plan_revision) in forge.comments[PARENT][0]

    operations = forge.mutations
    assert max(
        operations.index("parent:100"), operations.index("parent:101")
    ) < operations.index("comment:retirement:10")
    assert operations.index("detach:10") < operations.index("parent-body")
    assert operations.index("parent-body") < operations.index(f"comment:audit:{PARENT}")

    parent_body = str(forge.issues[PARENT]["body"])
    assert "Requirements stay here." in parent_body
    assert "## Human Notes\nDo not rewrite me." in parent_body
    stored = decomposition_plan_from_parent_body(parent_body)
    assert stored is not None
    assert [entry["issue_number"] for entry in stored["subtasks"]] == [100, 101]
    local = plan.read_text(encoding="utf-8")
    assert "plan_revision: keep-this-local-value" in local
    assert "issue_number: 100" in local
    assert "issue_number: 101" in local
    assert "body:10" not in operations


def test_apply_succeeds_with_compact_sequence_plan(
    replan_files: tuple[Path, Path],
) -> None:
    plan, template = replan_files
    plan.write_text(
        plan.read_text(encoding="utf-8")
        .replace("  - id:", "- id:")
        .replace("\n    ", "\n  "),
        encoding="utf-8",
    )
    forge = FakeReplanForge()

    result = apply_replan(
        plan,
        preview_token(forge, plan),
        forge=forge,
        template_path=template,
        repo_root=plan.parent,
    )

    assert result.created_issue_numbers == (100, 101)
    assert "issue_number: 100" in plan.read_text(encoding="utf-8")
    assert "issue_number: 101" in plan.read_text(encoding="utf-8")


def test_same_subtask_id_still_creates_a_new_revision_issue(
    replan_files: tuple[Path, Path],
) -> None:
    plan, template = replan_files
    forge = FakeReplanForge()
    old_plan = dict(OLD_PLAN)
    old_plan["subtasks"] = [
        {"id": "task-a", "description": "Old A", "issue_number": 10}
    ]
    forge.issues[PARENT]["body"] = embed_decomposition_plan_in_parent_body(
        str(forge.issues[PARENT]["body"]), old_plan
    )
    forge.issues[10]["body"] = str(forge.issues[10]["body"]).replace(
        "subtask_id: old-a", "subtask_id: task-a"
    )

    result = apply_replan(
        plan,
        preview_token(forge, plan),
        forge=forge,
        template_path=template,
        repo_root=plan.parent,
    )

    assert result.created_issue_numbers == (100, 101)
    assert result.reused_issue_numbers == ()
    assert result.retired_issue_numbers == (10,)


def test_invalid_template_is_rejected_before_writes(
    replan_files: tuple[Path, Path],
) -> None:
    plan, template = replan_files
    template.write_text("missing identity fields", encoding="utf-8")
    forge = FakeReplanForge()

    with pytest.raises(ValueError, match="subtask_id"):
        apply_replan(
            plan,
            preview_token(forge, plan),
            forge=forge,
            template_path=template,
            repo_root=plan.parent,
        )

    assert forge.mutations == []


def test_relationship_capability_absence_returns_a_degraded_result(
    replan_files: tuple[Path, Path],
) -> None:
    plan, template = replan_files
    forge = DegradedForge()

    result = apply_replan(
        plan,
        preview_token(forge, plan),
        forge=forge,
        template_path=template,
        repo_root=plan.parent,
    )

    assert result.degraded is True
    assert parent_issue_number_from_body(str(forge.issues[100]["body"])) == PARENT
    assert "depends_on: [task-a]" in str(forge.issues[101]["body"])


def test_completed_generation_is_a_write_free_no_op(
    replan_files: tuple[Path, Path],
) -> None:
    plan, template = replan_files
    forge = FakeReplanForge()
    apply_replan(
        plan,
        preview_token(forge, plan),
        forge=forge,
        template_path=template,
        repo_root=plan.parent,
    )
    forge.mutations.clear()

    result = apply_replan(
        plan,
        preview_token(forge, plan),
        forge=forge,
        template_path=template,
        repo_root=plan.parent,
    )

    assert result.created_issue_numbers == ()
    assert result.reused_issue_numbers == (100, 101)
    assert result.retired_issue_numbers == ()
    assert forge.mutations == []


def test_unrelated_parent_comments_do_not_invalidate_preview_token(
    replan_files: tuple[Path, Path],
) -> None:
    plan, template = replan_files
    forge = FakeReplanForge()
    token = preview_token(forge, plan)

    # An unrelated bot comment or notification is posted to the parent issue
    forge.comments.setdefault(PARENT, []).append(
        "<!-- orchestune:issue-notice --> Automated notification: branch rebased."
    )

    # apply_replan should succeed with the original token without raising stale token error!
    result = apply_replan(
        plan,
        token,
        forge=forge,
        template_path=template,
        repo_root=plan.parent,
    )
    assert result.created_issue_numbers == (100, 101)


def _parent_body_projecting_to(
    plan: Path, target_length: int, numbers: Sequence[int] = ()
) -> str:
    """Build a parent body whose replan-embedded projection is exactly ``target_length``.

    ``numbers`` embeds the Issue numbers apply will assign; the widest projected
    number stands in for every unassigned subtask without one.
    """

    plan_data, _ = extract_frontmatter_and_body(plan.read_text(encoding="utf-8"))
    assigned = list(numbers)
    for subtask in plan_data["subtasks"]:
        subtask["issue_number"] = (
            assigned.pop(0) if assigned else PROJECTED_ISSUE_NUMBER
        )
    manifest_data = project_plan_manifest(plan_data)

    def build(prose_length: int) -> tuple[str, str]:
        body = embed_decomposition_plan_in_parent_body(
            "x" * prose_length + "\n", OLD_PLAN
        )
        return body, embed_decomposition_plan_in_parent_body(body, manifest_data)

    _, probe = build(0)
    body, projected = build(target_length - len(probe))
    assert len(projected) == target_length
    return body


def test_apply_rejects_an_oversized_parent_body_before_the_first_write(
    replan_files: tuple[Path, Path],
) -> None:
    plan, template = replan_files
    forge = FakeReplanForge()
    forge.issues[PARENT]["body"] = _parent_body_projecting_to(
        plan, GITHUB_ISSUE_BODY_LIMIT + 1
    )
    parent_body = forge.issues[PARENT]["body"]
    token = preview_token(forge, plan)

    with pytest.raises(ValueError, match="over GitHub's 65536 character limit"):
        apply_replan(
            plan,
            token,
            forge=forge,
            template_path=template,
            repo_root=plan.parent,
        )

    assert forge.mutations == []
    assert forge.issues[PARENT]["body"] == parent_body
    assert forge.issues[10]["state"] == "OPEN"
    assert forge.comments == {}
    assert "issue_number: null" in plan.read_text(encoding="utf-8")


def test_apply_rejects_an_empty_issue_number_plan_before_the_first_write(
    replan_files: tuple[Path, Path],
) -> None:
    """An empty issue_number is unassigned too, so its projection must grow."""

    plan, template = replan_files
    plan.write_text(EMPTY_ISSUE_NUMBER_PLAN_TEXT, encoding="utf-8")
    forge = FakeReplanForge()
    # Sized so that only the assigned numbers, not the empty scalars, overflow.
    forge.issues[PARENT]["body"] = _parent_body_projecting_to(
        plan, GITHUB_ISSUE_BODY_LIMIT + 1, numbers=(100, 101)
    )
    parent_body = forge.issues[PARENT]["body"]

    with pytest.raises(ValueError, match="over GitHub's 65536 character limit"):
        apply_replan(
            plan,
            preview_token(forge, plan),
            forge=forge,
            template_path=template,
            repo_root=plan.parent,
        )

    assert forge.mutations == []
    assert forge.issues[PARENT]["body"] == parent_body
    assert forge.issues[10]["state"] == "OPEN"


def test_apply_rejects_a_stale_issue_number_plan_before_the_first_write(
    replan_files: tuple[Path, Path],
) -> None:
    """Apply rewrites every subtask number, so a stale one must not shrink the projection."""

    plan, template = replan_files
    plan.write_text(STALE_ISSUE_NUMBER_PLAN_TEXT, encoding="utf-8")
    forge = FakeReplanForge()
    # Sized so that only the numbers apply will write back, not the stale ones, overflow.
    forge.issues[PARENT]["body"] = _parent_body_projecting_to(
        plan, GITHUB_ISSUE_BODY_LIMIT + 1, numbers=(100, 101)
    )
    parent_body = forge.issues[PARENT]["body"]

    with pytest.raises(ValueError, match="over GitHub's 65536 character limit"):
        apply_replan(
            plan,
            preview_token(forge, plan),
            forge=forge,
            template_path=template,
            repo_root=plan.parent,
        )

    assert forge.mutations == []
    assert forge.issues[PARENT]["body"] == parent_body
    assert forge.issues[10]["state"] == "OPEN"


def test_apply_accepts_a_parent_body_projected_onto_the_size_limit(
    replan_files: tuple[Path, Path],
) -> None:
    plan, template = replan_files
    forge = FakeReplanForge()
    forge.issues[PARENT]["body"] = _parent_body_projecting_to(
        plan, GITHUB_ISSUE_BODY_LIMIT
    )
    token = preview_token(forge, plan)

    result = apply_replan(
        plan,
        token,
        forge=forge,
        template_path=template,
        repo_root=plan.parent,
    )

    assert result.degraded is False
    assert result.created_issue_numbers == (100, 101)
    assert len(str(forge.issues[PARENT]["body"])) <= GITHUB_ISSUE_BODY_LIMIT
    switched = decomposition_plan_from_parent_body(str(forge.issues[PARENT]["body"]))
    assert switched is not None
    assert [subtask["issue_number"] for subtask in switched["subtasks"]] == [100, 101]


@pytest.mark.parametrize(
    "replanned_text",
    [PLAN_TEXT, PADDED_ID_PLAN_TEXT],
    ids=["verbatim-ids", "padded-ids"],
)
def test_apply_projects_a_reused_generation_with_its_real_issue_number(
    replan_files: tuple[Path, Path],
    replanned_text: str,
) -> None:
    """A reuse decision must be projected with its known number, not the sentinel."""

    plan, template = replan_files

    class LateParentSwitchForge(FakeReplanForge):
        """Simulates an earlier apply whose parent-plan switch never landed."""

        suppress_parent_body = True

        def update_issue_body(self, issue_number: int | str, body: str) -> None:
            if int(issue_number) == PARENT and self.suppress_parent_body:
                return
            super().update_issue_body(issue_number, body)

    forge = LateParentSwitchForge()
    apply_replan(
        plan,
        preview_token(forge, plan),
        forge=forge,
        template_path=template,
        repo_root=plan.parent,
    )
    forge.suppress_parent_body = False
    plan.write_text(replanned_text, encoding="utf-8")
    # Only the create-sentinel projection overflows; #100 and #101 already exist.
    forge.issues[PARENT]["body"] = _parent_body_projecting_to(
        plan, GITHUB_ISSUE_BODY_LIMIT + 1
    )

    result = apply_replan(
        plan,
        preview_token(forge, plan),
        forge=forge,
        template_path=template,
        repo_root=plan.parent,
    )

    assert result.created_issue_numbers == ()
    assert result.reused_issue_numbers == (100, 101)
    switched = decomposition_plan_from_parent_body(str(forge.issues[PARENT]["body"]))
    assert switched is not None
    assert [subtask["issue_number"] for subtask in switched["subtasks"]] == [100, 101]


def test_parent_body_inflated_after_preflight_degrades_without_raising(
    replan_files: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A parent body that grows mid-apply degrades instead of crashing after writes."""

    plan, template = replan_files

    class InflatingForge(FakeReplanForge):
        def get_issue(self, issue_number: int | str) -> IssueRecord | None:
            if int(issue_number) == PARENT and self.mutations:
                self.issues[PARENT]["body"] = (
                    "x" * GITHUB_ISSUE_BODY_LIMIT
                    + "\n"
                    + str(self.issues[PARENT]["body"])
                )
            return super().get_issue(issue_number)

    forge = InflatingForge()
    result = apply_replan(
        plan,
        preview_token(forge, plan),
        forge=forge,
        template_path=template,
        repo_root=plan.parent,
    )

    assert result.degraded is True
    assert "over GitHub's 65536 character limit" in capsys.readouterr().err
    assert "parent-body" not in forge.mutations


def test_replan_migrates_parent_to_manifest_format(
    replan_files: tuple[Path, Path],
) -> None:
    plan, template = replan_files
    forge = FakeReplanForge()
    result = apply_replan(
        plan,
        preview_token(forge, plan),
        forge=forge,
        template_path=template,
        repo_root=plan.parent,
    )
    assert result.degraded is False
    parent = forge.get_issue(PARENT)
    assert parent is not None
    extracted = decomposition_plan_from_parent_body(parent.body)
    assert extracted is not None
    assert extracted["plan_format"] == "manifest-v1"
    for st in extracted["subtasks"]:
        assert "overview" not in st
        assert "proposed_changes" not in st
        assert "acceptance_criteria" not in st
        assert "verification_plan" not in st
        assert "footprint" not in st
        assert "symbols" not in st


def test_replan_rejects_non_reversible_subtask_before_writes(
    replan_files: tuple[Path, Path],
) -> None:
    plan, template = replan_files
    # Add a non-reversible subtask
    text = plan.read_text(encoding="utf-8")
    bad_plan = text.replace(
        "issue_number: null",
        "issue_number: null\n    proposed_changes:\n      - 特になし",
        1,
    )
    plan.write_text(bad_plan, encoding="utf-8")
    forge = FakeReplanForge()
    with pytest.raises(ValueError, match="cannot be '特になし'"):
        apply_replan(
            plan,
            "dummy-token",
            forge=forge,
            template_path=template,
            repo_root=plan.parent,
        )
    assert len(forge.mutations) == 0


class ImpactFakeForge(FakeReplanForge):
    """Fake Forge supporting open/merged/closed PR queries and provisioned old children."""

    def __init__(self) -> None:
        super().__init__()
        self.prs: list[PrRecord] = []

    def list_prs(self, state: str = "open", **_: object) -> list[PrRecord]:
        return [pr for pr in self.prs if pr.state.lower() == state.lower()]


class StaticClaimReader:
    def __init__(
        self, claims: Sequence[Any] = (), *, error: Exception | None = None
    ) -> None:
        self.claims, self.error = tuple(claims), error

    def read_claims(self, issue_numbers: tuple[int, ...]) -> tuple[Any, ...]:
        if self.error is not None:
            raise self.error
        return tuple(c for c in self.claims if c.issue_number in set(issue_numbers))


def _mk_subtask(
    sid: str,
    desc: str,
    deps: tuple[str, ...] = (),
    ac: str = "works",
    num: int | None = None,
) -> Any:
    from orchestune.dag.models import SubTask

    return SubTask(
        id=sid,
        description=desc,
        footprint=(f"orchestune/{sid}.py",),
        symbols=(f"{sid}.run",),
        depends_on=deps,
        risk=False,
        risk_reasons=(),
        priority="medium",
        overview=f"Overview {sid}",
        acceptance_criteria=(ac,),
        proposed_changes=(f"Impl {sid}",),
        verification_plan=(f"pytest {sid}",),
        issue_number=num,
    )


def _setup_impact_case(
    tmp_path: Path,
    *,
    parent_after_reqs: Sequence[str] = ("- Excel import works", "- CSV import works"),
    modify_b: bool = True,
    include_add_c: bool = True,
    retire_d: bool = True,
    new_title: str = "Updated plan",
) -> tuple[ImpactFakeForge, Path, Path, Path]:
    import yaml

    from orchestune.provisioning.rendering import (
        build_subtask_issue_body,
        subtask_issue_title,
    )

    tmp_path.mkdir(parents=True, exist_ok=True)
    impact_tpl = TEMPLATE.replace("\n```yaml\n", "\n## Footprint\n```yaml\n")
    template = tmp_path / "issue_template.md"
    template.write_text(impact_tpl, encoding="utf-8")
    old_sts = [
        _mk_subtask("keep-a", "Keep A", (), "A works", 10),
        _mk_subtask("mod-b", "Old B", ("keep-a",), "B old", 11),
        _mk_subtask("ret-d", "Old D", (), "D old", 12),
    ]
    old_manifest = {
        "plan_format": "manifest-v1",
        "title": "Initial plan",
        "parent_issue_number": PARENT,
        "parent_issue_source": "adopted",
        "subtasks": [
            {
                "id": s.id,
                "description": s.description,
                "depends_on": list(s.depends_on),
                "priority": s.priority,
                "risk": False,
                "execution_profile": None,
                "shared_contract": None,
                "writes_shared_contract": False,
                "issue_number": s.issue_number,
            }
            for s in old_sts
        ],
    }
    before_path = tmp_path / "parent-before.md"
    before_path.write_text(
        embed_decomposition_plan_in_parent_body(
            "## 受入条件\n- Excel import works\n", old_manifest
        ),
        encoding="utf-8",
    )
    after_prose = "## 受入条件\n" + "\n".join(parent_after_reqs) + "\n"
    forge = ImpactFakeForge()
    forge.issues = {
        PARENT: {
            "title": "[EPIC] Parent",
            "body": embed_decomposition_plan_in_parent_body(after_prose, old_manifest),
            "labels": [],
            "state": "OPEN",
        }
    }
    forge.parents = {s.issue_number: PARENT for s in old_sts}
    for s in old_sts:
        forge.issues[s.issue_number] = {
            "title": subtask_issue_title(s),
            "body": build_subtask_issue_body(s, impact_tpl, tmp_path, PARENT),
            "labels": ["status:queued"],
            "state": "OPEN",
        }

    new_sts = [
        _mk_subtask("keep-a", "Keep A", (), "A works"),
        _mk_subtask(
            "mod-b", "Old B", ("keep-a",), "B updated for CSV" if modify_b else "B old"
        ),
    ]
    if include_add_c:
        new_sts.append(
            _mk_subtask("add-c", "Add CSV", ("keep-a", "mod-b"), "CSV works")
        )
    if not retire_d:
        new_sts.append(_mk_subtask("ret-d", "Old D", (), "D old"))
    fm = {
        "title": new_title,
        "parent_issue_number": PARENT,
        "parent_issue_source": "adopted",
        "subtasks": [
            {
                "id": s.id,
                "description": s.description,
                "priority": s.priority,
                "overview": s.overview,
                "proposed_changes": list(s.proposed_changes),
                "acceptance_criteria": list(s.acceptance_criteria),
                "verification_plan": list(s.verification_plan),
                "footprint": list(s.footprint),
                "symbols": list(s.symbols),
                "depends_on": list(s.depends_on),
                "issue_number": None,
            }
            for s in new_sts
        ],
    }
    plan_path = tmp_path / "new_plan.md"
    dumped = yaml.dump(
        fm, allow_unicode=True, default_flow_style=False, sort_keys=False
    )
    plan_path.write_text(f"---\n{dumped}---\n", encoding="utf-8")
    return forge, plan_path, before_path, template


def _impact_token(
    forge: ImpactFakeForge,
    plan_path: Path,
    before_path: Path,
    template_path: Path,
    claim_reader: Any,
) -> str:
    from orchestune.replan.apply import observe_replan_preview

    return observe_replan_preview(
        forge,
        plan_path,
        template_path=template_path,
        before_parent_path=before_path,
        claim_reader=claim_reader,
    )[3].preview_token


@pytest.mark.parametrize(
    "drift_kind",
    ["parent_requirements", "parent_generation", "claim_change", "pr_head_change"],
)
def test_impact_apply_rejects_each_single_drift_with_zero_writes(
    tmp_path: Path, drift_kind: str
) -> None:
    from orchestune.replan.impact_models import ClaimObservation

    forge, plan_path, before_path, template = _setup_impact_case(tmp_path)
    if drift_kind == "pr_head_change":
        forge.prs.append(
            PrRecord(
                50,
                "task/issue-10",
                ("orchestune/keep-a.py",),
                state="open",
                head_sha="1" * 40,
                closes_issue_numbers=(10,),
            )
        )
    reader = StaticClaimReader()
    token = _impact_token(forge, plan_path, before_path, template, reader)
    original_plan = plan_path.read_text(encoding="utf-8")
    if drift_kind == "parent_requirements":
        forge.issues[PARENT]["body"] = str(forge.issues[PARENT]["body"]).replace(
            "- CSV import works", "- CSV and TSV import work"
        )
    elif drift_kind == "parent_generation":
        forge.issues[PARENT]["body"] = str(forge.issues[PARENT]["body"]).replace(
            "title: Initial plan", "title: Externally edited plan"
        )
    elif drift_kind == "claim_change":
        reader = StaticClaimReader(
            (ClaimObservation(10, "lease", "claim-9", "worker-1", "claimed", 1),)
        )
    elif drift_kind == "pr_head_change":
        forge.prs[0] = PrRecord(
            50,
            "task/issue-10",
            ("orchestune/keep-a.py",),
            state="open",
            head_sha="2" * 40,
            closes_issue_numbers=(10,),
        )
    with pytest.raises(ValueError, match="preview token"):
        apply_replan(
            plan_path,
            token,
            forge=forge,
            template_path=template,
            repo_root=tmp_path,
            before_parent_path=before_path,
            claim_reader=reader,
        )
    assert (
        forge.mutations == [] and plan_path.read_text(encoding="utf-8") == original_plan
    )


def test_impact_apply_blocks_cycles_protected_work_conflicts_and_cross_mode_tokens(
    tmp_path: Path,
) -> None:
    from orchestune.replan.impact_models import ClaimObservation

    forge, plan_path, before_path, template = _setup_impact_case(tmp_path)
    original_plan = plan_path.read_text(encoding="utf-8")

    # Cycle in proposed plan is rejected before writes
    cycle_plan = tmp_path / "cycle_plan.md"
    cycle_plan.write_text(
        original_plan.replace("depends_on: []", "depends_on:\n  - mod-b", 1),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="cycle"):
        apply_replan(
            cycle_plan,
            "tok",
            forge=forge,
            template_path=template,
            repo_root=tmp_path,
            before_parent_path=before_path,
            claim_reader=StaticClaimReader(),
        )

    # Active claim on modified subtask #11 or claim read failure blocks apply
    for bad_reader in (
        StaticClaimReader(
            (
                ClaimObservation(
                    11, "run_state", "claim-11", "worker-b", "completed", None
                ),
            )
        ),
        StaticClaimReader(error=RuntimeError("corrupt run_state")),
    ):
        tok = _impact_token(forge, plan_path, before_path, template, bad_reader)
        with pytest.raises(ValueError, match="cannot be applied automatically"):
            apply_replan(
                plan_path,
                tok,
                forge=forge,
                template_path=template,
                repo_root=tmp_path,
                before_parent_path=before_path,
                claim_reader=bad_reader,
            )

    # Cross-mode token reuse and missing before_parent_path fail closed
    clean_reader = StaticClaimReader()
    impact_tok = _impact_token(forge, plan_path, before_path, template, clean_reader)
    with pytest.raises(ValueError, match="preview token"):
        apply_replan(
            plan_path,
            impact_tok,
            forge=forge,
            template_path=template,
            repo_root=tmp_path,
        )
    with pytest.raises(OSError):
        apply_replan(
            plan_path,
            impact_tok,
            forge=forge,
            template_path=template,
            repo_root=tmp_path,
            before_parent_path=tmp_path / "missing-before.md",
            claim_reader=clean_reader,
        )
    assert (
        forge.mutations == [] and plan_path.read_text(encoding="utf-8") == original_plan
    )


def test_impact_apply_preserves_keep_links_new_and_embeds_recovery_and_audit(
    tmp_path: Path,
) -> None:
    from orchestune.replan.audit import parse_replan_recovery_block

    forge, plan_path, before_path, template = _setup_impact_case(tmp_path)
    reader = StaticClaimReader()
    keep_body_before = str(forge.issues[10]["body"])
    result = apply_replan(
        plan_path,
        _impact_token(forge, plan_path, before_path, template, reader),
        forge=forge,
        template_path=template,
        repo_root=tmp_path,
        before_parent_path=before_path,
        claim_reader=reader,
    )
    assert (
        result.created_issue_numbers,
        result.reused_issue_numbers,
        result.retired_issue_numbers,
    ) == (
        (100, 101),
        (10,),
        (11, 12),
    )
    assert (
        forge.issues[10]["state"] == "OPEN"
        and forge.issues[10]["body"] == keep_body_before
    )
    assert forge.parents[10] == PARENT and not any(
        m in {"body:10", "close:10", "detach:10", "comment:retirement:10"}
        or m.startswith(("label+:10:", "label-:10:"))
        for m in forge.mutations
    )
    assert forge.blockers[100] == {10, 101} and forge.blockers[101] == {10}
    assert forge.mutations.count("parent-body") == 1
    recovery = parse_replan_recovery_block(str(forge.issues[PARENT]["body"]))
    assert recovery is not None and dict(recovery.resolved_issue_numbers) == {
        "add-c": 100,
        "keep-a": 10,
        "mod-b": 101,
    }
    audit_body = forge.comments[PARENT][0]
    assert "### Impact traceability" in audit_body and "keep-a (#10)" in audit_body
    assert "issue_number: 10\n" in plan_path.read_text(encoding="utf-8")


def test_switched_recovery_reapplies_missing_dependency_edges(
    tmp_path: Path,
) -> None:
    # Regression for PR #2604 final-review P1: a one-time
    # RelationshipUnavailableError during apply switches the parent plan
    # with degraded=True; the retry must repair the missing blocked-by
    # edges instead of reporting degraded=False with edges still absent.
    from orchestune.forge import RelationshipUnavailableError

    forge, plan_path, before_path, template = _setup_impact_case(tmp_path)
    reader = StaticClaimReader()
    original_set_blocked_by = forge.set_blocked_by
    failures = {"remaining": 1}

    def flaky_set_blocked_by(issue_number: Any, blocking: Any) -> None:
        if failures["remaining"]:
            failures["remaining"] -= 1
            raise RelationshipUnavailableError("simulated one-time failure")
        original_set_blocked_by(issue_number, blocking)

    forge.set_blocked_by = flaky_set_blocked_by  # type: ignore[method-assign]
    first = apply_replan(
        plan_path,
        _impact_token(forge, plan_path, before_path, template, reader),
        forge=forge,
        template_path=template,
        repo_root=tmp_path,
        before_parent_path=before_path,
        claim_reader=reader,
    )
    assert first.degraded is True
    assert forge.blockers.get(100, set()) != {10, 101} or forge.blockers.get(
        101, set()
    ) != {10}

    second = apply_replan(
        plan_path,
        _impact_token(forge, plan_path, before_path, template, reader),
        forge=forge,
        template_path=template,
        repo_root=tmp_path,
        before_parent_path=before_path,
        claim_reader=reader,
    )
    assert second.degraded is False
    assert forge.blockers[100] == {10, 101}
    assert forge.blockers[101] == {10}


def test_switched_recovery_retries_pending_retirement_detachments(
    tmp_path: Path,
) -> None:
    # Regression for PR #2604 re-review P2: a one-time detachment
    # failure during retirement must be repaired by the switched
    # recovery retry, not left attached with degraded=False.
    from orchestune.forge import RelationshipUnavailableError

    forge, plan_path, before_path, template = _setup_impact_case(tmp_path)
    reader = StaticClaimReader()
    original_remove = forge.remove_sub_issue
    failures = {"remaining": 1}

    def flaky_remove(parent: Any, child: Any) -> None:
        if failures["remaining"]:
            failures["remaining"] -= 1
            raise RelationshipUnavailableError("simulated one-time failure")
        original_remove(parent, child)

    forge.remove_sub_issue = flaky_remove  # type: ignore[method-assign]
    first = apply_replan(
        plan_path,
        _impact_token(forge, plan_path, before_path, template, reader),
        forge=forge,
        template_path=template,
        repo_root=tmp_path,
        before_parent_path=before_path,
        claim_reader=reader,
    )
    assert first.degraded is True
    still_attached = {n for n, p in forge.parents.items() if p == PARENT}
    assert still_attached - {10, 100, 101}

    second = apply_replan(
        plan_path,
        _impact_token(forge, plan_path, before_path, template, reader),
        forge=forge,
        template_path=template,
        repo_root=tmp_path,
        before_parent_path=before_path,
        claim_reader=reader,
    )
    assert second.degraded is False
    assert {n for n, p in forge.parents.items() if p == PARENT} == {10, 100, 101}


def test_recovered_preview_keeps_verified_retirement_noop_decisions(
    tmp_path: Path,
) -> None:
    # Regression for PR #2604 final-review P2: the switched-recovery
    # preview must keep verified retirement no-op decisions, or CLI
    # preview/apply reject the completed plan (exit 6) while the
    # service API accepts it.
    from orchestune.replan.apply import observe_replan_preview

    forge, plan_path, before_path, template = _setup_impact_case(tmp_path)
    reader = StaticClaimReader()
    apply_replan(
        plan_path,
        _impact_token(forge, plan_path, before_path, template, reader),
        forge=forge,
        template_path=template,
        repo_root=tmp_path,
        before_parent_path=before_path,
        claim_reader=reader,
    )
    _, _, _, preview = observe_replan_preview(
        forge,
        plan_path,
        template_path=template,
        before_parent_path=before_path,
        claim_reader=reader,
    )
    noop_numbers = {d.issue_number for d in preview.decisions if d.action == "no-op"}
    assert {11, 12} <= noop_numbers


def _dummy_prs(count: int, state: str, start: int = 5000) -> list[PrRecord]:
    return [
        PrRecord(
            number=start + i,
            head_ref=f"task/issue-{9000 + i}-other",
            changed_files=("other.py",),
            closes_issue_numbers=(9000 + i,),
            state=state.upper(),
            head_sha=f"sha-{start + i}",
        )
        for i in range(count)
    ]


@pytest.mark.parametrize("limit_state", ["merged", "open"])
def test_impact_apply_aborts_retire_when_pr_list_limit_reached_mid_flight(
    tmp_path: Path, limit_state: str
) -> None:
    from orchestune.replan.apply import ReplanMidFlightDriftError
    from orchestune.replan.snapshot import REPLAN_PR_LIST_LIMIT

    forge, plan_path, before_path, template = _setup_impact_case(tmp_path)
    reader = StaticClaimReader()
    token = _impact_token(forge, plan_path, before_path, template, reader)
    orig_list_prs = forge.list_prs
    calls = 0

    def flaky_list_prs(state: str = "open", **kwargs: object) -> list[PrRecord]:
        nonlocal calls
        calls += 1
        # Initial snapshot re-collection runs 4 list_prs calls; trip on retire re-check.
        if calls > 4 and state == limit_state:
            return _dummy_prs(REPLAN_PR_LIST_LIMIT, state)
        return orig_list_prs(state=state, **kwargs)

    forge.list_prs = flaky_list_prs  # type: ignore[method-assign]
    with pytest.raises(ReplanMidFlightDriftError, match="pr_list_limit_reached"):
        apply_replan(
            plan_path,
            token,
            forge=forge,
            template_path=template,
            repo_root=tmp_path,
            before_parent_path=before_path,
            claim_reader=reader,
        )
    assert forge.issues[12]["state"].upper() == "OPEN"


def test_impact_apply_rejects_initial_pr_limit_with_zero_writes(
    tmp_path: Path,
) -> None:
    from orchestune.replan.snapshot import REPLAN_PR_LIST_LIMIT

    forge, plan_path, before_path, template = _setup_impact_case(tmp_path)
    reader = StaticClaimReader()
    token = _impact_token(forge, plan_path, before_path, template, reader)
    forge.prs.extend(_dummy_prs(REPLAN_PR_LIST_LIMIT, "merged"))
    with pytest.raises(ValueError, match="pr_list_limit_reached|preview|conflict"):
        apply_replan(
            plan_path,
            token,
            forge=forge,
            template_path=template,
            repo_root=tmp_path,
            before_parent_path=before_path,
            claim_reader=reader,
        )
    assert len(forge.mutations) == 0


def test_impact_apply_rejects_merged_pr_past_1000_during_retire_recheck(
    tmp_path: Path,
) -> None:
    from orchestune.replan.apply import ReplanMidFlightDriftError

    forge, plan_path, before_path, template = _setup_impact_case(tmp_path)
    reader = StaticClaimReader()
    token = _impact_token(forge, plan_path, before_path, template, reader)
    orig_list_prs = forge.list_prs
    calls = 0

    def delayed_merged(state: str = "open", **kwargs: object) -> list[PrRecord]:
        nonlocal calls
        calls += 1
        if calls > 4 and state == "merged":
            target = PrRecord(
                8888,
                "task/issue-12-ret-d",
                ("orchestune/ret-d.py",),
                closes_issue_numbers=(12,),
                state="MERGED",
            )
            return [*_dummy_prs(1000, "merged"), target]
        return orig_list_prs(state=state, **kwargs)

    forge.list_prs = delayed_merged  # type: ignore[method-assign]
    with pytest.raises(ReplanMidFlightDriftError, match="merged PR detected for #12"):
        apply_replan(
            plan_path,
            token,
            forge=forge,
            template_path=template,
            repo_root=tmp_path,
            before_parent_path=before_path,
            claim_reader=reader,
        )
    assert forge.issues[12]["state"].upper() == "OPEN"
