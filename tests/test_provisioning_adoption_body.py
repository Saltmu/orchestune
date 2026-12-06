"""Unit tests for adopted subtask schema, manifest projection, and body parsing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from orchestune.dag.models import (
    ISSUE_SOURCE_ADOPTED,
    ISSUE_SOURCE_DERIVED,
    SubTask,
)
from orchestune.dag.parsing import parse_decomposition_plan, parse_subtask
from orchestune.provisioning.adoption import (
    ADOPTED_SUBTASK_MARKER_PREFIX,
    AdoptedSubtaskMarker,
    append_adopted_subtask_metadata,
    expected_adopted_footprint,
    extract_adopted_subtask_marker,
    format_adopted_subtask_marker,
    is_adoptable_standalone_footprint,
    is_already_adopted,
    upsert_adopted_subtask_metadata,
    validate_adopted_subtask,
)
from orchestune.provisioning.body_parsing import (
    extract_adopted_subtask_marker as reexported_extract_marker,
)
from orchestune.provisioning.body_parsing import (
    parse_adopted_subtask_issue_body,
)
from orchestune.provisioning.plan import GITHUB_ISSUE_BODY_LIMIT
from orchestune.provisioning.plan_manifest import (
    project_plan_manifest,
    project_single_subtask,
)


def _make_adopted_subtask(
    *,
    subtask_id: str = "adopt-task",
    issue_number: int | None = 42,
    issue_source: str = "adopted",
    footprint: tuple[str, ...] = ("orchestune/foo.py",),
    symbols: tuple[str, ...] = ("foo_fn",),
    depends_on: tuple[str, ...] = (),
    shared_contract: str | None = None,
    writes_shared_contract: bool = False,
    execution_profile: str | None = "fast-code",
) -> SubTask:
    return SubTask(
        id=subtask_id,
        description="Existing issue title",
        footprint=footprint,
        symbols=symbols,
        depends_on=depends_on,
        risk=False,
        risk_reasons=(),
        issue_number=issue_number,
        execution_profile=execution_profile,
        issue_source=issue_source,  # type: ignore[arg-type]
        shared_contract=shared_contract,
        writes_shared_contract=writes_shared_contract,
    )


class TestDagParsingAdoptedSubtasks:
    def test_parse_subtask_defaults_to_derived(self) -> None:
        subtask = parse_subtask({"id": "task-a", "description": "desc"})
        assert subtask.issue_source == ISSUE_SOURCE_DERIVED
        assert subtask.issue_number is None

    def test_parse_subtask_none_issue_source_defaults_to_derived(self) -> None:
        subtask = parse_subtask(
            {"id": "task-a", "issue_source": None, "issue_number": 10}
        )
        assert subtask.issue_source == ISSUE_SOURCE_DERIVED
        assert subtask.issue_number == 10

    def test_parse_subtask_adopted_allows_empty_prose(self) -> None:
        subtask = parse_subtask(
            {
                "id": "task-adopted",
                "issue_source": ISSUE_SOURCE_ADOPTED,
                "issue_number": 101,
                "footprint": ["src/a.py"],
            }
        )
        assert subtask.issue_source == ISSUE_SOURCE_ADOPTED
        assert subtask.issue_number == 101
        assert subtask.overview == ""
        assert subtask.proposed_changes == ()
        assert subtask.acceptance_criteria == ()
        assert subtask.verification_plan == ()

    @pytest.mark.parametrize("bad_source", ["manual", "ADOPTED", 123, True])
    def test_parse_subtask_rejects_invalid_issue_source(
        self, bad_source: object
    ) -> None:
        with pytest.raises(ValueError, match="issue_source"):
            parse_subtask(
                {"id": "task-bad", "issue_source": bad_source, "issue_number": 10}
            )

    def test_parse_subtask_adopted_requires_issue_number(self) -> None:
        with pytest.raises(ValueError, match="issue_number"):
            parse_subtask({"id": "task-missing", "issue_source": "adopted"})

    @pytest.mark.parametrize("bad_num", [0, -1, True, False, "42", 1.5])
    def test_parse_subtask_rejects_invalid_issue_number(self, bad_num: object) -> None:
        with pytest.raises(ValueError, match="issue_number"):
            parse_subtask(
                {
                    "id": "task-bad-num",
                    "issue_source": "adopted",
                    "issue_number": bad_num,
                }
            )

    def test_parse_decomposition_plan_rejects_duplicate_adopted_issue_number(
        self, tmp_path: Path
    ) -> None:
        plan_path = tmp_path / "plan.md"
        plan_path.write_text(
            "---\n"
            "parent_issue_number: 500\n"
            "subtasks:\n"
            "  - id: a\n"
            "    issue_source: adopted\n"
            "    issue_number: 10\n"
            "  - id: b\n"
            "    issue_source: adopted\n"
            "    issue_number: 10\n"
            "---\n",
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="重複"):
            parse_decomposition_plan(plan_path)

    def test_parse_decomposition_plan_rejects_parent_issue_collision(
        self, tmp_path: Path
    ) -> None:
        plan_path = tmp_path / "plan.md"
        plan_path.write_text(
            "---\n"
            "parent_issue_number: 500\n"
            "subtasks:\n"
            "  - id: a\n"
            "    issue_source: adopted\n"
            "    issue_number: 500\n"
            "---\n",
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="parent_issue_number"):
            parse_decomposition_plan(plan_path)


class TestPlanManifestIssueSource:
    def test_project_single_subtask_preserves_adopted_and_omits_prose(self) -> None:
        projected = project_single_subtask(
            {
                "id": "sub-1",
                "issue_source": "adopted",
                "issue_number": 77,
                "overview": "should be omitted",
                "footprint": ["a.py"],
                "depends_on": [],
            }
        )
        assert projected["issue_source"] == "adopted"
        assert projected["issue_number"] == 77
        assert "overview" not in projected
        assert "footprint" not in projected

    def test_project_single_subtask_omits_derived_issue_source(self) -> None:
        projected = project_single_subtask(
            {
                "id": "sub-2",
                "issue_source": "derived",
                "issue_number": 88,
                "overview": "omitted",
            }
        )
        assert "issue_source" not in projected
        assert projected["issue_number"] == 88

    def test_project_single_subtask_rejects_invalid_issue_source(self) -> None:
        with pytest.raises(ValueError, match="issue_source"):
            project_single_subtask({"id": "sub-bad", "issue_source": "invalid"})

    def test_project_plan_manifest_mixed_plan(self) -> None:
        plan = {
            "plan_format": "manifest-v1",
            "title": "Mixed plan",
            "subtasks": [
                {"id": "d1", "issue_source": "derived", "issue_number": 10},
                {"id": "a1", "issue_source": "adopted", "issue_number": 20},
                {"id": "p1", "description": "pending"},
            ],
        }
        projected = project_plan_manifest(plan)
        assert "issue_source" not in projected["subtasks"][0]
        assert projected["subtasks"][1]["issue_source"] == "adopted"
        assert "issue_source" not in projected["subtasks"][2]


class TestAdoptionMarkerAndAppend:
    def test_reexport_matches_adoption_module(self) -> None:
        assert reexported_extract_marker is extract_adopted_subtask_marker

    def test_validate_adopted_subtask_checks_fields(self) -> None:
        validate_adopted_subtask(_make_adopted_subtask())
        with pytest.raises(ValueError):
            validate_adopted_subtask(_make_adopted_subtask(issue_source="derived"))
        with pytest.raises(ValueError):
            validate_adopted_subtask(_make_adopted_subtask(issue_number=None))
        with pytest.raises(ValueError):
            validate_adopted_subtask(_make_adopted_subtask(subtask_id="  "))

    def test_format_and_extract_marker_roundtrip(self) -> None:
        marker_str = format_adopted_subtask_marker(
            "adopt-task", 1899, adopted_at="2026-12-04T00:00:00Z"
        )
        assert marker_str.startswith(ADOPTED_SUBTASK_MARKER_PREFIX)
        parsed = extract_adopted_subtask_marker(f"hello\n\n{marker_str}\n")
        assert parsed == AdoptedSubtaskMarker(
            schema=1,
            subtask_id="adopt-task",
            parent_issue_number=1899,
            adopted_at="2026-12-04T00:00:00Z",
        )

    def test_extract_marker_none_and_failures(self) -> None:
        assert extract_adopted_subtask_marker("plain body") is None
        m1 = format_adopted_subtask_marker("a", 1, adopted_at="2026-12-04T00:00:00Z")
        with pytest.raises(ValueError):
            extract_adopted_subtask_marker(f"{m1}\n{m1}")
        with pytest.raises(ValueError):
            extract_adopted_subtask_marker(
                "<!-- orchestune:adopted-subtask-v1 {bad json} -->"
            )
        bad_schema = json.dumps(
            {
                "schema": 2,
                "subtask_id": "a",
                "parent_issue_number": 1,
                "adopted_at": "x",
            }
        )
        with pytest.raises(ValueError):
            extract_adopted_subtask_marker(
                f"<!-- orchestune:adopted-subtask-v1 {bad_schema} -->"
            )

    @pytest.mark.parametrize(
        "existing_body",
        [
            "",
            "Original bug description.\n- item 1",
            "Original bug description.\r\n\r\n",
        ],
    )
    def test_append_adopted_subtask_metadata_nondestructive(
        self, existing_body: str
    ) -> None:
        subtask = _make_adopted_subtask()
        new_body = append_adopted_subtask_metadata(
            existing_body,
            subtask,
            1899,
            adopted_at="2026-12-04T00:00:00Z",
        )
        if existing_body.strip():
            normalized_prefix = existing_body.replace("\r\n", "\n").rstrip("\n")
            assert new_body.startswith(normalized_prefix + "\n\n## Footprint\n")
        else:
            assert new_body.startswith("## Footprint\n")
        assert is_already_adopted(new_body, subtask, 1899) is True

    def test_is_already_adopted_detects_mismatch(self) -> None:
        subtask = _make_adopted_subtask()
        new_body = append_adopted_subtask_metadata(
            "hello", subtask, 1899, adopted_at="2026-12-04T00:00:00Z"
        )
        assert is_already_adopted("hello", subtask, 1899) is False
        other = _make_adopted_subtask(footprint=("orchestune/other.py",))
        assert is_already_adopted(new_body, other, 1899) is False
        assert is_already_adopted(new_body, subtask, 9999) is False

    def test_append_rejects_oversized_body(self) -> None:
        subtask = _make_adopted_subtask()
        oversized = "x" * (GITHUB_ISSUE_BODY_LIMIT - 10)
        with pytest.raises(ValueError, match="limit"):
            append_adopted_subtask_metadata(
                oversized, subtask, 1899, adopted_at="2026-12-04T00:00:00Z"
            )

    def test_expected_adopted_footprint_shape(self) -> None:
        subtask = _make_adopted_subtask(
            shared_contract="contracts/x.py",
            writes_shared_contract=True,
        )
        fp = expected_adopted_footprint(subtask, 1899)
        assert fp == {
            "subtask_id": "adopt-task",
            "footprint": ["orchestune/foo.py"],
            "symbols": ["foo_fn"],
            "depends_on": [],
            "shared_contract": "contracts/x.py",
            "writes_shared_contract": True,
            "parent_issue_number": 1899,
            "execution_profile": "fast-code",
        }


class TestParseAdoptedSubtaskIssueBody:
    def test_parse_adopted_subtask_issue_body_roundtrip(self) -> None:
        subtask = _make_adopted_subtask()
        body = append_adopted_subtask_metadata(
            "User-written description",
            subtask,
            1899,
            adopted_at="2026-12-04T00:00:00Z",
        )
        parsed = parse_adopted_subtask_issue_body("  Existing Issue Title  ", body)
        assert parsed == {
            "subtask_id": "adopt-task",
            "description": "Existing Issue Title",
            "overview": "",
            "proposed_changes": [],
            "acceptance_criteria": [],
            "verification_plan": [],
            "footprint": ["orchestune/foo.py"],
            "symbols": ["foo_fn"],
            "depends_on": [],
            "shared_contract": None,
            "writes_shared_contract": False,
            "parent_issue_number": 1899,
            "execution_profile": "fast-code",
            "issue_source": "adopted",
        }

    def test_parse_adopted_subtask_issue_body_rejects_missing_marker(self) -> None:
        with pytest.raises(ValueError, match="adopted-subtask-v1"):
            parse_adopted_subtask_issue_body("Title", "## Footprint\n```yaml\n{}\n```")

    def test_parse_adopted_subtask_issue_body_rejects_id_or_parent_mismatch(
        self,
    ) -> None:
        subtask = _make_adopted_subtask()
        body = append_adopted_subtask_metadata(
            "User-written",
            subtask,
            1899,
            adopted_at="2026-12-04T00:00:00Z",
        )
        tampered = body.replace(
            '"parent_issue_number":1899', '"parent_issue_number":9999'
        )
        with pytest.raises(ValueError, match="parent_issue_number"):
            parse_adopted_subtask_issue_body("Title", tampered)

        tampered_id = body.replace('"subtask_id":"adopt-task"', '"subtask_id":"other"')
        with pytest.raises(ValueError, match="subtask_id"):
            parse_adopted_subtask_issue_body("Title", tampered_id)

    def test_append_and_parse_ignore_existing_yaml_fences_in_issue_body(self) -> None:
        subtask = _make_adopted_subtask()
        existing_with_yaml = (
            "Bug report with config example:\n\n"
            "```yaml\n"
            "foo: bar\n"
            "nested:\n"
            "  - item\n"
            "```\n\n"
            "Please fix this."
        )
        new_body = append_adopted_subtask_metadata(
            existing_with_yaml,
            subtask,
            1899,
            adopted_at="2026-12-04T00:00:00Z",
        )
        assert new_body.startswith(existing_with_yaml + "\n\n## Footprint\n")
        assert is_already_adopted(new_body, subtask, 1899) is True
        parsed = parse_adopted_subtask_issue_body("Bug Title", new_body)
        assert parsed["subtask_id"] == "adopt-task"
        assert parsed["parent_issue_number"] == 1899
        assert parsed["footprint"] == ["orchestune/foo.py"]


class TestStandaloneFootprintAdoption:
    def test_upsert_replaces_end_of_body_standalone_footprint_in_place(self) -> None:
        subtask = _make_adopted_subtask(
            subtask_id="standalone-task",
            footprint=("orchestune/alpha.py",),
            symbols=("alpha_fn",),
        )
        existing = (
            "## Overview\n"
            "Standalone issue description.\n\n"
            "## Footprint\n"
            "```yaml\n"
            "subtask_id: standalone-task\n"
            "footprint:\n"
            "  - orchestune/alpha.py\n"
            "symbols:\n"
            "  - alpha_fn\n"
            "depends_on: []\n"
            "```\n"
        )
        assert is_adoptable_standalone_footprint(existing) is True

        new_body = upsert_adopted_subtask_metadata(
            existing, subtask, 1899, adopted_at="2026-12-06T00:00:00Z"
        )
        assert new_body.startswith(
            "## Overview\nStandalone issue description.\n\n## Footprint\n"
        )
        assert new_body.count("## Footprint") == 1
        assert is_already_adopted(new_body, subtask, 1899) is True
        parsed = parse_adopted_subtask_issue_body("Standalone Title", new_body)
        assert parsed["subtask_id"] == "standalone-task"
        assert parsed["parent_issue_number"] == 1899

    def test_upsert_replaces_mid_body_standalone_footprint_preserving_surrounding_sections(
        self,
    ) -> None:
        subtask = _make_adopted_subtask(subtask_id="mid-task")
        existing = (
            "## Overview\n"
            "Top section.\n\n"
            "## Footprint\n"
            "```yaml\n"
            "subtask_id: mid-task\n"
            "footprint: [orchestune/foo.py]\n"
            "```\n\n"
            "## Additional Notes\n"
            "Keep this trailing section intact.\n"
        )
        assert is_adoptable_standalone_footprint(existing) is True

        new_body = upsert_adopted_subtask_metadata(
            existing, subtask, 1899, adopted_at="2026-12-06T00:00:00Z"
        )
        assert new_body.startswith("## Overview\nTop section.\n\n## Footprint\n")
        assert new_body.endswith(
            "## Additional Notes\nKeep this trailing section intact.\n"
        )
        assert new_body.count("## Footprint") == 1
        assert is_already_adopted(new_body, subtask, 1899) is True
        parsed = parse_adopted_subtask_issue_body("Mid Title", new_body)
        assert parsed["subtask_id"] == "mid-task"
        assert parsed["parent_issue_number"] == 1899

    def test_upsert_delegates_to_append_when_no_footprint_exists(self) -> None:
        subtask = _make_adopted_subtask()
        existing = "Plain description without footprint."
        new_body = upsert_adopted_subtask_metadata(
            existing, subtask, 1899, adopted_at="2026-12-06T00:00:00Z"
        )
        expected = append_adopted_subtask_metadata(
            existing, subtask, 1899, adopted_at="2026-12-06T00:00:00Z"
        )
        assert new_body == expected

    @pytest.mark.parametrize(
        "body",
        [
            "## Footprint\n```yaml\nsubtask_id: x\nparent_issue_number: 999\n```",
            (
                "## Footprint\n```yaml\nsubtask_id: a\n```\n\n"
                "## Footprint\n```yaml\nsubtask_id: b\n```"
            ),
            "## Footprint\n```yaml\nfootprint: [unclosed\n```",
            "## Footprint\n```yaml\n- just-a-list\n```",
            "## Footprint\n```yaml\nsubtask_id: x\nclaim_id: claim-1\n```",
            "## Footprint\n```yaml\nsubtask_id: x\nowner_kind: worker\n```",
            "## Footprint\n```yaml\nsubtask_id: x\nreservation_kind: footprint\n```",
            "## Footprint\n```yaml\nsubtask_id: x\nfootprint: not-a-list\n```",
            "## Footprint\n```yaml\nsubtask_id: x\nsymbols: [1, 2]\n```",
            "## Footprint\n```yaml\nsubtask_id: x\ndepends_on: 123\n```",
            "```yaml\nsubtask_id: bare-yaml-no-heading\n```",
        ],
    )
    def test_rejects_non_adoptable_footprint_fail_closed(self, body: str) -> None:
        assert is_adoptable_standalone_footprint(body) is False
        subtask = _make_adopted_subtask()
        with pytest.raises(ValueError, match="adoptable standalone Footprint"):
            upsert_adopted_subtask_metadata(
                body, subtask, 1899, adopted_at="2026-12-06T00:00:00Z"
            )

    def test_rejects_already_marked_body_as_standalone(self) -> None:
        subtask = _make_adopted_subtask()
        adopted = append_adopted_subtask_metadata(
            "Hello", subtask, 1899, adopted_at="2026-12-06T00:00:00Z"
        )
        assert is_adoptable_standalone_footprint(adopted) is False
        malformed_marker = (
            "## Footprint\n```yaml\nsubtask_id: x\n```\n\n"
            "<!-- orchestune:adopted-subtask-v1 {bad} -->"
        )
        assert is_adoptable_standalone_footprint(malformed_marker) is False

    def test_upsert_recognizes_issue_template_footprint_heading_and_comment(
        self,
    ) -> None:
        subtask = _make_adopted_subtask(
            subtask_id="tpl-task",
            footprint=("orchestune/foo.py",),
            symbols=("foo_fn",),
        )
        existing = (
            "## 概要・目的\n"
            "Template issue body.\n\n"
            "---\n\n"
            "## Footprint (ディスパッチャー読み取り用)\n"
            "<!--\n"
            "Orchestuneによる並列開発・スケジューリングを行う場合、以下を記述してください。\n"
            "-->\n\n"
            "```yaml\n"
            "subtask_id: tpl-task\n"
            "footprint:\n"
            "  - orchestune/foo.py\n"
            "symbols:\n"
            "  - foo_fn\n"
            "depends_on: []\n"
            "```\n\n"
            "## 影響範囲\n"
            "Keep this section.\n"
        )
        assert is_adoptable_standalone_footprint(existing) is True
        new_body = upsert_adopted_subtask_metadata(
            existing, subtask, 1899, adopted_at="2026-12-06T00:00:00Z"
        )
        assert "## 概要・目的\nTemplate issue body." in new_body
        assert "## 影響範囲\nKeep this section." in new_body
        assert "ディスパッチャー読み取り用" not in new_body
        assert is_already_adopted(new_body, subtask, 1899) is True

    def test_rejects_yaml_in_later_section_after_empty_footprint_comment(self) -> None:
        body = (
            "## Footprint (ディスパッチャー読み取り用)\n"
            "<!-- template comment without yaml -->\n\n"
            "## Config Example\n"
            "<!-- unrelated comment -->\n"
            "```yaml\n"
            "subtask_id: unrelated\n"
            "footprint: [config.yml]\n"
            "```\n"
        )
        assert is_adoptable_standalone_footprint(body) is False
        with pytest.raises(ValueError, match="adoptable standalone Footprint"):
            upsert_adopted_subtask_metadata(
                body, _make_adopted_subtask(), 1899, adopted_at="2026-12-06T00:00:00Z"
            )
