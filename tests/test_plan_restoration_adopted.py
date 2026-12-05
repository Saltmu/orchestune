"""Tests for restoring plans containing adopted child issues."""

from __future__ import annotations

from pathlib import Path

import pytest

from orchestune.dag.models import ISSUE_SOURCE_ADOPTED, ISSUE_SOURCE_DERIVED, SubTask
from orchestune.dag.parsing import parse_decomposition_plan
from orchestune.issue_parsing import embed_decomposition_plan_in_parent_body
from orchestune.models import IssueRecord
from orchestune.provisioning.adoption import (
    append_adopted_subtask_metadata,
    format_adopted_subtask_marker,
)
from orchestune.provisioning.plan_restoration import (
    restore_plan_file_from_parent,
    restore_plan_from_parent,
)
from orchestune.provisioning.rendering import _render_issue_body
from tests.test_provisioning_support import FakeForge


def _issue(number: int, title: str, body: str) -> IssueRecord:
    return IssueRecord(
        number=number,
        title=title,
        body=body,
        labels=(),
        created_at="2026-12-05T00:00:00Z",
    )


DEFAULT_TEMPLATE = Path(".github/issue_template.md").read_text(encoding="utf-8")


class _InMemoryAdoptedForge(FakeForge):
    def __init__(self, issues: dict[int, IssueRecord]) -> None:
        super().__init__()
        for num, rec in issues.items():
            self.issues[num] = {
                "title": rec.title,
                "body": rec.body,
                "labels": list(rec.labels),
                "state": rec.state,
            }


def _make_adopted_child_body(
    *,
    original_body: str,
    subtask_id: str,
    parent_issue_number: int = 100,
    footprint: tuple[str, ...] = ("orchestune/adopted.py",),
    symbols: tuple[str, ...] = ("adopted_sym",),
    depends_on: tuple[str, ...] = (),
    execution_profile: str | None = "fast-code",
) -> str:
    subtask = SubTask(
        id=subtask_id,
        description="Adopted task description",
        overview="",
        proposed_changes=(),
        acceptance_criteria=(),
        verification_plan=(),
        footprint=footprint,
        symbols=symbols,
        depends_on=depends_on,
        risk=False,
        risk_reasons=(),
        issue_source=ISSUE_SOURCE_ADOPTED,
        issue_number=201,
        execution_profile=execution_profile,
    )
    return append_adopted_subtask_metadata(
        original_body,
        subtask,
        parent_issue_number,
        adopted_at="2026-12-05T00:00:00Z",
    )


def _make_derived_child_body(
    *,
    subtask_id: str,
    description: str,
    parent_issue_number: int = 100,
    footprint: tuple[str, ...] = ("orchestune/derived.py",),
    depends_on: tuple[str, ...] = (),
) -> str:
    task = SubTask(
        id=subtask_id,
        description=description,
        overview="Derived overview",
        proposed_changes=("Derived change",),
        acceptance_criteria=("Derived criterion",),
        verification_plan=("Derived verify",),
        footprint=footprint,
        symbols=("derived_sym",),
        depends_on=depends_on,
        risk=False,
        risk_reasons=(),
    )
    return _render_issue_body(task, DEFAULT_TEMPLATE, parent_issue_number)


def test_restore_adopted_only_plan_roundtrips_through_dag_parser(
    tmp_path: Path,
) -> None:
    parent_plan = {
        "plan_format": "manifest-v1",
        "title": "Adopted EPIC",
        "parent_issue_number": 100,
        "parent_issue_source": "adopted",
        "subtasks": [
            {
                "id": "adopt-one",
                "issue_source": "adopted",
                "issue_number": 201,
                "description": "Manifest summary for adopted issue",
                "depends_on": [],
                "priority": "medium",
                "risk": False,
                "execution_profile": "fast-code",
            }
        ],
    }
    parent_body = embed_decomposition_plan_in_parent_body(
        "# Adopted EPIC\nProse.", parent_plan
    )
    child_body = _make_adopted_child_body(
        original_body="Free-form bug report without template headings.\n\nSteps to reproduce: 1, 2, 3.",
        subtask_id="adopt-one",
        parent_issue_number=100,
    )

    forge = _InMemoryAdoptedForge(
        {
            100: _issue(100, "Adopted EPIC", parent_body),
            201: _issue(201, "[BUG] Original unrelated issue title", child_body),
        }
    )

    out_path = tmp_path / "restored-plan.md"
    written = restore_plan_file_from_parent(forge, 100, output_path=out_path)
    assert written == out_path
    parsed = parse_decomposition_plan(out_path)
    assert len(parsed) == 1
    task = parsed[0]
    assert task.id == "adopt-one"
    assert task.issue_source == ISSUE_SOURCE_ADOPTED
    assert task.issue_number == 201
    assert task.description == "Manifest summary for adopted issue"
    assert task.footprint == ("orchestune/adopted.py",)
    assert task.symbols == ("adopted_sym",)
    assert task.overview == ""
    assert task.proposed_changes == ()


def test_restore_mixed_derived_and_adopted_plan_with_dependencies(
    tmp_path: Path,
) -> None:
    parent_plan = {
        "plan_format": "manifest-v1",
        "title": "Mixed EPIC",
        "parent_issue_number": 100,
        "subtasks": [
            {
                "id": "derived-base",
                "description": "Base derived task",
                "issue_number": 201,
                "depends_on": [],
                "priority": "high",
                "risk": False,
            },
            {
                "id": "adopted-child",
                "issue_source": "adopted",
                "issue_number": 202,
                "description": "Adopted dependent task",
                "depends_on": ["derived-base"],
                "priority": "medium",
                "risk": False,
                "execution_profile": "fast-code",
            },
        ],
    }
    parent_body = embed_decomposition_plan_in_parent_body("# Mixed EPIC", parent_plan)
    derived_body = _make_derived_child_body(
        subtask_id="derived-base",
        description="Base derived task",
        parent_issue_number=100,
    )
    adopted_body = _make_adopted_child_body(
        original_body="Existing issue body.",
        subtask_id="adopted-child",
        parent_issue_number=100,
        footprint=("orchestune/adopted_dep.py",),
        depends_on=("derived-base",),
    )

    forge = _InMemoryAdoptedForge(
        {
            100: _issue(100, "Mixed EPIC", parent_body),
            201: _issue(201, "[FEAT] derived-base: Base derived task", derived_body),
            202: _issue(202, "Completely different GitHub title", adopted_body),
        }
    )

    out_path = tmp_path / "mixed-plan.md"
    restore_plan_file_from_parent(forge, 100, output_path=out_path)
    parsed = parse_decomposition_plan(out_path)
    by_id = {t.id: t for t in parsed}
    assert by_id["derived-base"].issue_source == ISSUE_SOURCE_DERIVED
    assert by_id["adopted-child"].issue_source == ISSUE_SOURCE_ADOPTED
    assert by_id["adopted-child"].depends_on == ("derived-base",)
    assert by_id["adopted-child"].description == "Adopted dependent task"


def test_restore_adopted_falls_back_to_child_title_when_manifest_desc_empty() -> None:
    parent_plan = {
        "plan_format": "manifest-v1",
        "title": "Adopted EPIC",
        "parent_issue_number": 100,
        "subtasks": [
            {
                "id": "adopt-empty-desc",
                "issue_source": "adopted",
                "issue_number": 201,
                "description": "",
                "depends_on": [],
            }
        ],
    }
    parent_body = embed_decomposition_plan_in_parent_body("# Adopted EPIC", parent_plan)
    child_body = _make_adopted_child_body(
        original_body="Original body.",
        subtask_id="adopt-empty-desc",
        parent_issue_number=100,
    )
    forge = _InMemoryAdoptedForge(
        {
            100: _issue(100, "Adopted EPIC", parent_body),
            201: _issue(201, "Original Issue Title", child_body),
        }
    )

    restored_plan, _, _ = restore_plan_from_parent(forge, 100)
    assert restored_plan["subtasks"][0]["description"] == "Original Issue Title"
    assert restored_plan["subtasks"][0]["issue_source"] == ISSUE_SOURCE_ADOPTED


def test_restore_fails_closed_when_adopted_child_lacks_marker(tmp_path: Path) -> None:
    parent_plan = {
        "plan_format": "manifest-v1",
        "title": "EPIC",
        "subtasks": [
            {
                "id": "adopt-missing-marker",
                "issue_source": "adopted",
                "issue_number": 201,
                "description": "Missing marker",
                "depends_on": [],
            }
        ],
    }
    parent_body = embed_decomposition_plan_in_parent_body("# EPIC", parent_plan)
    forge = _InMemoryAdoptedForge(
        {
            100: _issue(100, "EPIC", parent_body),
            201: _issue(201, "Plain issue", "No marker here."),
        }
    )

    out_path = tmp_path / "should-not-exist.md"
    with pytest.raises(ValueError, match="lacks adopted-subtask-v1 marker"):
        restore_plan_file_from_parent(forge, 100, output_path=out_path)
    assert not out_path.exists()


def test_restore_fails_closed_when_derived_child_has_adopted_marker(
    tmp_path: Path,
) -> None:
    parent_plan = {
        "plan_format": "manifest-v1",
        "title": "EPIC",
        "subtasks": [
            {
                "id": "derived-task",
                "issue_source": "derived",
                "issue_number": 201,
                "description": "Derived task",
                "depends_on": [],
            }
        ],
    }
    parent_body = embed_decomposition_plan_in_parent_body("# EPIC", parent_plan)
    adopted_body = _make_adopted_child_body(
        original_body="Plain body.",
        subtask_id="derived-task",
        parent_issue_number=100,
    )
    forge = _InMemoryAdoptedForge(
        {
            100: _issue(100, "EPIC", parent_body),
            201: _issue(201, "Plain issue", adopted_body),
        }
    )

    out_path = tmp_path / "should-not-exist.md"
    with pytest.raises(ValueError, match="has adopted-subtask-v1 marker"):
        restore_plan_file_from_parent(forge, 100, output_path=out_path)
    assert not out_path.exists()


def test_restore_fails_closed_on_adopted_marker_metadata_mismatch() -> None:
    parent_plan = {
        "plan_format": "manifest-v1",
        "title": "EPIC",
        "subtasks": [
            {
                "id": "adopt-one",
                "issue_source": "adopted",
                "issue_number": 201,
                "description": "Mismatch test",
                "depends_on": [],
            }
        ],
    }
    parent_body = embed_decomposition_plan_in_parent_body("# EPIC", parent_plan)
    bad_marker = format_adopted_subtask_marker(
        "adopt-one", 999, adopted_at="2026-12-05T00:00:00Z"
    )
    child_body = (
        "Original body.\n\n"
        "## Footprint\n\n"
        "```yaml\n"
        "subtask_id: adopt-one\n"
        "footprint:\n"
        "  - orchestune/adopted.py\n"
        "symbols: []\n"
        "depends_on: []\n"
        "parent_issue_number: 100\n"
        "```\n\n"
        f"{bad_marker}\n"
    )
    forge = _InMemoryAdoptedForge(
        {
            100: _issue(100, "EPIC", parent_body),
            201: _issue(201, "Original", child_body),
        }
    )

    with pytest.raises(ValueError, match="parent_issue_number mismatch"):
        restore_plan_from_parent(forge, 100)


def test_restore_fails_closed_when_adopted_child_changes_concurrently(
    tmp_path: Path,
) -> None:
    parent_plan = {
        "plan_format": "manifest-v1",
        "title": "EPIC",
        "subtasks": [
            {
                "id": "adopt-concurrent",
                "issue_source": "adopted",
                "issue_number": 201,
                "description": "Concurrent edit test",
                "depends_on": [],
            }
        ],
    }
    parent_body = embed_decomposition_plan_in_parent_body("# EPIC", parent_plan)
    initial_child_body = _make_adopted_child_body(
        original_body="Initial body.",
        subtask_id="adopt-concurrent",
        parent_issue_number=100,
    )
    mutated_child_body = _make_adopted_child_body(
        original_body="Edited concurrently!",
        subtask_id="adopt-concurrent",
        parent_issue_number=100,
    )

    class _ConcurrentForge(_InMemoryAdoptedForge):
        def __init__(self, issues: dict[int, IssueRecord]) -> None:
            super().__init__(issues)
            self._child_reads = 0

        def get_issue(self, issue_number: int | str) -> IssueRecord | None:
            rec = super().get_issue(issue_number)
            if int(issue_number) == 201 and rec is not None:
                self._child_reads += 1
                if self._child_reads >= 2:
                    return IssueRecord(
                        number=rec.number,
                        title=rec.title,
                        body=mutated_child_body,
                        labels=rec.labels,
                        created_at=rec.created_at,
                        state=rec.state,
                    )
            return rec

    forge = _ConcurrentForge(
        {
            100: _issue(100, "EPIC", parent_body),
            201: _issue(201, "Adopted", initial_child_body),
        }
    )

    out_path = tmp_path / "concurrent-should-not-exist.md"
    with pytest.raises(ValueError, match="changed concurrently"):
        restore_plan_file_from_parent(forge, 100, output_path=out_path)
    assert not out_path.exists()


def test_restore_treats_null_issue_source_as_derived() -> None:
    parent_plan = {
        "plan_format": "manifest-v1",
        "title": "Legacy Null Source EPIC",
        "parent_issue_number": 100,
        "subtasks": [
            {
                "id": "derived-null",
                "issue_source": None,
                "issue_number": 201,
                "description": "Derived with null source",
                "depends_on": [],
            },
            {
                "id": "unprovisioned-null",
                "issue_source": None,
                "issue_number": None,
                "description": "Unprovisioned with null source",
                "depends_on": ["derived-null"],
                "overview": "Unprovisioned",
                "proposed_changes": ["Change"],
                "acceptance_criteria": ["Criteria"],
                "verification_plan": ["Verify"],
                "footprint": ["orchestune/other.py"],
                "symbols": [],
            },
        ],
    }
    parent_body = embed_decomposition_plan_in_parent_body("# EPIC", parent_plan)
    derived_body = _make_derived_child_body(
        subtask_id="derived-null",
        description="Derived with null source",
        parent_issue_number=100,
    )
    forge = _InMemoryAdoptedForge(
        {
            100: _issue(100, "EPIC", parent_body),
            201: _issue(
                201, "[FEAT] derived-null: Derived with null source", derived_body
            ),
        }
    )

    restored_plan, _, _ = restore_plan_from_parent(forge, 100)
    assert len(restored_plan["subtasks"]) == 2
