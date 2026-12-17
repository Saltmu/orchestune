"""Tests for pure provisioning planning and connector preview JSON/digest."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import orchestune.provisioning.cli as cli_module
from orchestune.issue_parsing import PARENT_MARKER
from orchestune.models import IssueRecord
from orchestune.provisioning.cli import main as provision_main
from orchestune.provisioning.connector_plan import (
    CONNECTOR_PROVISION_PLAN_SCHEMA_VERSION,
    ConnectorApprovalOptions,
    ConnectorObservationSnapshot,
    ConnectorProvisionError,
)
from orchestune.provisioning.flow import build_connector_provision_preview
from orchestune.provisioning.parent import plan_explicit_parent_normalization
from orchestune.provisioning.subtasks import (
    index_sub_issues_by_subtask_id,
    plan_subtask_relationship_links,
)

_TEMPLATE = """# [FEAT] {{subtask_id}}: {{description}}

## Footprint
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


def _write_plan_and_template(
    tmp_path: Path,
    *,
    title: str = "Connector Plan Test",
    parent_issue_number: int | None = None,
    parent_issue_source: str | None = None,
    subtasks_yaml: str | None = None,
) -> tuple[Path, Path]:
    template = tmp_path / ".github" / "issue_template.md"
    template.parent.mkdir(parents=True, exist_ok=True)
    template.write_text(_TEMPLATE, encoding="utf-8")

    if subtasks_yaml is None:
        subtasks_yaml = """  - id: task-a
    description: First task
    footprint: [src/a.py]
    depends_on: []
    priority: high
  - id: task-b
    description: Second task
    footprint: [src/b.py]
    depends_on: [task-a]
    priority: medium"""

    header = [f"title: {title}"]
    if parent_issue_number is not None:
        header.append(f"parent_issue_number: {parent_issue_number}")
    if parent_issue_source is not None:
        header.append(f"parent_issue_source: {parent_issue_source}")

    plan = tmp_path / "decomposition_plan.md"
    plan.write_text(
        "---\n"
        + "\n".join(header)
        + "\nsubtasks:\n"
        + subtasks_yaml
        + "\n---\n\n# Plan\n",
        encoding="utf-8",
    )
    return plan, template


def test_plan_explicit_parent_normalization_pure() -> None:
    raw = IssueRecord(
        number=42,
        title="Existing parent",
        body="Context here",
        state="OPEN",
        labels=(),
        created_at="2026-12-17T00:00:00Z",
    )
    plan = plan_explicit_parent_normalization(raw)
    assert plan.needs_title_update is True
    assert plan.planned_title == "[EPIC] Existing parent"
    assert plan.needs_body_update is True
    assert PARENT_MARKER in plan.planned_body
    assert plan.needs_epic_label is True
    assert plan.requires_mutation is True

    closed = IssueRecord(
        number=43,
        title="Closed",
        body="",
        state="CLOSED",
        labels=(),
        created_at="2026-12-17T00:00:00Z",
    )
    with pytest.raises(RuntimeError, match="closed"):
        plan_explicit_parent_normalization(closed)


def test_index_and_link_plan_pure() -> None:
    records = (
        IssueRecord(
            number=101,
            title="A",
            body="```yaml\nsubtask_id: task-a\n```",
            state="OPEN",
            labels=(),
            created_at="2026-12-17T00:00:00Z",
        ),
        IssueRecord(
            number=102,
            title="No id",
            body="plain body",
            state="OPEN",
            labels=(),
            created_at="2026-12-17T00:00:00Z",
        ),
    )
    index = index_sub_issues_by_subtask_id(records)
    assert list(index.keys()) == ["task-a"]
    assert index["task-a"].number == 101

    link_plan = plan_subtask_relationship_links(
        42, "task-b", ("task-a", "task-missing"), {"task-a": 101}
    )
    assert link_plan.resolved_dependencies == (("task-a", 101),)
    assert link_plan.unresolved_dependencies == ("task-missing",)


def test_offline_preview_schema_and_fail_closed_before_approval(
    tmp_path: Path,
) -> None:
    plan_path, template_path = _write_plan_and_template(tmp_path)

    preview = build_connector_provision_preview(
        plan_path,
        repo="Saltmu/orchestune",
        template_path=template_path,
        repo_root=tmp_path,
    )
    data = json.loads(preview.to_json())
    assert data["schema_version"] == CONNECTOR_PROVISION_PLAN_SCHEMA_VERSION
    assert data["repo"] == "Saltmu/orchestune"
    assert data["status"] == "blocked"
    assert data["operations"] == []
    assert "approval_required" in data["blocking_reasons"]
    assert data["parent"]["operation"] == "create"
    assert [s["subtask_id"] for s in data["subtasks"]] == ["task-a", "task-b"]
    assert data["subtasks"][0]["footprint"] == ["src/a.py"]
    assert data["subtasks"][0]["labels"]
    assert data["dependency_edges"] == [
        {
            "subtask_id": "task-b",
            "depends_on": "task-a",
            "subtask_issue_number": None,
            "dependency_issue_number": None,
            "operation": "link_blocked_by",
        }
    ]
    assert len(data["approval_digest"]) == 64

    approved = build_connector_provision_preview(
        plan_path,
        repo="Saltmu/orchestune",
        template_path=template_path,
        repo_root=tmp_path,
        observation=ConnectorObservationSnapshot(
            available_capabilities=(
                "issue:read",
                "issue:write",
                "label:write",
                "sub_issue:write",
                "blocked_by:write",
            )
        ),
        approval=ConnectorApprovalOptions(
            approved=True, expected_digest=preview.approval_digest
        ),
    )
    assert approved.status == "ready"
    assert approved.blocking_reasons == ()
    assert any(op.kind == "create_parent" for op in approved.operations)
    assert any(op.kind == "create_subtask" for op in approved.operations)
    assert any(op.kind == "link_blocked_by" for op in approved.operations)


def test_adopted_parent_allowed_but_adopted_child_rejected(tmp_path: Path) -> None:
    plan_path, template_path = _write_plan_and_template(tmp_path)
    parent_issue = IssueRecord(
        number=500,
        title="Existing Feature",
        body="Original description",
        state="OPEN",
        labels=(),
        created_at="2026-12-17T00:00:00Z",
    )
    preview = build_connector_provision_preview(
        plan_path,
        repo="Saltmu/orchestune",
        template_path=template_path,
        repo_root=tmp_path,
        parent_issue=500,
        observation=ConnectorObservationSnapshot(observed_parent=parent_issue),
        approval=ConnectorApprovalOptions(approved=True),
    )
    assert preview.status == "ready"
    assert preview.parent.source == "adopted"
    assert preview.parent.operation == "normalize"
    assert preview.parent.needs_title_update is True
    assert preview.parent.needs_body_update is True
    assert preview.parent.needs_epic_label is True
    assert any(op.kind == "normalize_parent" for op in preview.operations)

    adopted_child_plan, adopted_tpl = _write_plan_and_template(
        tmp_path / "child",
        subtasks_yaml="""  - id: task-x
    issue_source: adopted
    issue_number: 99
    description: Adopted child
    footprint: [src/x.py]
    depends_on: []
    priority: medium""",
    )
    with pytest.raises(ConnectorProvisionError) as exc_info:
        build_connector_provision_preview(
            adopted_child_plan,
            repo="Saltmu/orchestune",
            template_path=adopted_tpl,
            repo_root=tmp_path / "child",
        )
    assert exc_info.value.code == "adopted_child_not_supported"


def test_fail_closed_guards_and_capability_gaps(tmp_path: Path) -> None:
    plan_path, template_path = _write_plan_and_template(tmp_path)

    mismatch = build_connector_provision_preview(
        plan_path,
        repo="Saltmu/orchestune",
        template_path=template_path,
        repo_root=tmp_path,
        observation=ConnectorObservationSnapshot(observed_repo="other/repo"),
        approval=ConnectorApprovalOptions(approved=True),
    )
    assert mismatch.status == "blocked"
    assert mismatch.operations == ()
    assert "repo_mismatch" in mismatch.blocking_reasons

    incomplete = build_connector_provision_preview(
        plan_path,
        repo="Saltmu/orchestune",
        template_path=template_path,
        repo_root=tmp_path,
        parent_issue=500,
        observation=ConnectorObservationSnapshot(observation_complete=False),
        approval=ConnectorApprovalOptions(approved=True),
    )
    assert incomplete.status == "blocked"
    assert incomplete.operations == ()
    assert "observation_incomplete" in incomplete.blocking_reasons
    assert "observation_incomplete:parent" in incomplete.blocking_reasons

    missing_caps = build_connector_provision_preview(
        plan_path,
        repo="Saltmu/orchestune",
        template_path=template_path,
        repo_root=tmp_path,
        observation=ConnectorObservationSnapshot(
            available_capabilities=("issue:read",)
        ),
        approval=ConnectorApprovalOptions(approved=True),
    )
    assert missing_caps.status == "blocked"
    assert missing_caps.operations == ()
    assert "missing_capabilities" in missing_caps.blocking_reasons
    assert "issue:write" in missing_caps.missing_capabilities
    assert "label:write" in missing_caps.missing_capabilities
    assert "sub_issue:write" in missing_caps.missing_capabilities


def test_existing_generation_and_digest_sensitivity(tmp_path: Path) -> None:
    plan_path, template_path = _write_plan_and_template(tmp_path)
    existing_child = IssueRecord(
        number=201,
        title="Task A",
        body="```yaml\nsubtask_id: task-a\n```",
        state="OPEN",
        labels=(),
        created_at="2026-12-17T00:00:00Z",
    )
    with_existing = build_connector_provision_preview(
        plan_path,
        repo="Saltmu/orchestune",
        template_path=template_path,
        repo_root=tmp_path,
        observation=ConnectorObservationSnapshot(observed_children=(existing_child,)),
        approval=ConnectorApprovalOptions(approved=True),
    )
    assert with_existing.has_existing_generation is True
    assert with_existing.existing_subtask_ids == ("task-a",)
    assert with_existing.subtasks[0].operation == "reuse"
    assert with_existing.subtasks[0].issue_number == 201

    base = build_connector_provision_preview(
        plan_path,
        repo="Saltmu/orchestune",
        template_path=template_path,
        repo_root=tmp_path,
    )
    diff_repo = build_connector_provision_preview(
        plan_path,
        repo="Saltmu/other",
        template_path=template_path,
        repo_root=tmp_path,
    )
    diff_parent = build_connector_provision_preview(
        plan_path,
        repo="Saltmu/orchestune",
        template_path=template_path,
        repo_root=tmp_path,
        parent_issue=99,
        observation=ConnectorObservationSnapshot(
            observed_parent=IssueRecord(
                number=99,
                title="Alt Parent",
                body="x",
                state="OPEN",
                labels=(),
                created_at="2026-12-17T00:00:00Z",
            )
        ),
    )
    plan_changed, tpl_changed = _write_plan_and_template(
        tmp_path / "changed", title="Changed Title"
    )
    diff_plan = build_connector_provision_preview(
        plan_changed,
        repo="Saltmu/orchestune",
        template_path=tpl_changed,
        repo_root=tmp_path / "changed",
    )

    digests = {
        base.approval_digest,
        diff_repo.approval_digest,
        diff_parent.approval_digest,
        diff_plan.approval_digest,
    }
    assert len(digests) == 4

    bad_digest = build_connector_provision_preview(
        plan_path,
        repo="Saltmu/orchestune",
        template_path=template_path,
        repo_root=tmp_path,
        approval=ConnectorApprovalOptions(approved=True, expected_digest="0" * 64),
    )
    assert bad_digest.status == "blocked"
    assert bad_digest.operations == ()
    assert "approval_digest_mismatch" in bad_digest.blocking_reasons


def test_cli_connector_preview_json_offline(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan_path, template_path = _write_plan_and_template(tmp_path)
    called = False

    def _forbid_forge(*_args: object, **_kwargs: object) -> None:
        nonlocal called
        called = True
        raise AssertionError("GitHubForge must not be instantiated offline")

    monkeypatch.setattr(cli_module, "GitHubForge", _forbid_forge)
    with pytest.raises(SystemExit) as exc:
        provision_main(
            [
                "--plan",
                str(plan_path),
                "--template",
                str(template_path),
                "--connector-preview-json",
                "--repo",
                "Saltmu/orchestune",
            ]
        )
    assert exc.value.code == 0
    assert called is False
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "blocked"
    assert payload["operations"] == []
    assert payload["blocking_reasons"] == ["approval_required"]

    with pytest.raises(SystemExit) as exc_mismatch:
        provision_main(
            [
                "--plan",
                str(plan_path),
                "--template",
                str(template_path),
                "--connector-preview-json",
                "--repo",
                "Saltmu/orchestune",
                "--observed-repo",
                "other/repo",
                "--approved",
            ]
        )
    assert exc_mismatch.value.code == 1
    mismatch_payload = json.loads(capsys.readouterr().out)
    assert "repo_mismatch" in mismatch_payload["blocking_reasons"]


def test_persisted_parent_and_child_require_matching_observations(
    tmp_path: Path,
) -> None:
    persisted_parent_plan, tpl = _write_plan_and_template(
        tmp_path / "parent_persisted", parent_issue_number=500
    )
    missing_parent = build_connector_provision_preview(
        persisted_parent_plan,
        repo="Saltmu/orchestune",
        template_path=tpl,
        repo_root=tmp_path / "parent_persisted",
        approval=ConnectorApprovalOptions(approved=True),
    )
    assert missing_parent.status == "blocked"
    assert missing_parent.operations == ()
    assert missing_parent.parent.operation == "reuse"
    assert "observation_incomplete:parent" in missing_parent.blocking_reasons

    wrong_parent = build_connector_provision_preview(
        persisted_parent_plan,
        repo="Saltmu/orchestune",
        template_path=tpl,
        repo_root=tmp_path / "parent_persisted",
        parent_issue=500,
        observation=ConnectorObservationSnapshot(
            observed_parent=IssueRecord(
                number=999,
                title="Wrong",
                body="",
                state="OPEN",
                labels=(),
                created_at="2026-12-17T00:00:00Z",
            )
        ),
        approval=ConnectorApprovalOptions(approved=True),
    )
    assert wrong_parent.status == "blocked"
    assert wrong_parent.operations == ()
    assert wrong_parent.parent.issue_number == 500
    assert "parent_mismatch" in wrong_parent.blocking_reasons

    persisted_child_plan, child_tpl = _write_plan_and_template(
        tmp_path / "child_persisted",
        subtasks_yaml="""  - id: task-a
    issue_number: 201
    description: First task
    footprint: [src/a.py]
    depends_on: []
    priority: high""",
    )
    unverified_child = build_connector_provision_preview(
        persisted_child_plan,
        repo="Saltmu/orchestune",
        template_path=child_tpl,
        repo_root=tmp_path / "child_persisted",
        approval=ConnectorApprovalOptions(approved=True),
    )
    assert unverified_child.status == "blocked"
    assert unverified_child.operations == ()
    assert "observation_incomplete:subtask:task-a" in unverified_child.blocking_reasons

    mismatched_child = build_connector_provision_preview(
        persisted_child_plan,
        repo="Saltmu/orchestune",
        template_path=child_tpl,
        repo_root=tmp_path / "child_persisted",
        observation=ConnectorObservationSnapshot(
            observed_children=(
                IssueRecord(
                    number=999,
                    title="Wrong child",
                    body="```yaml\nsubtask_id: task-a\n```",
                    state="OPEN",
                    labels=(),
                    created_at="2026-12-17T00:00:00Z",
                ),
            )
        ),
        approval=ConnectorApprovalOptions(approved=True),
    )
    assert mismatched_child.status == "blocked"
    assert mismatched_child.operations == ()
    assert "subtask_mismatch:task-a" in mismatched_child.blocking_reasons


def test_derived_parent_identity_and_done_dependency_labels(
    tmp_path: Path,
) -> None:
    plan_path, tpl = _write_plan_and_template(
        tmp_path / "identity", parent_issue_number=500
    )
    bad_parent = build_connector_provision_preview(
        plan_path,
        repo="Saltmu/orchestune",
        template_path=tpl,
        repo_root=tmp_path / "identity",
        observation=ConnectorObservationSnapshot(
            observed_parent=IssueRecord(
                number=500,
                title="Unrelated title",
                body="No parent marker here",
                state="OPEN",
                labels=(),
                created_at="2026-12-17T00:00:00Z",
            )
        ),
        approval=ConnectorApprovalOptions(approved=True),
    )
    assert bad_parent.status == "blocked"
    assert bad_parent.operations == ()
    assert "parent_identity_mismatch" in bad_parent.blocking_reasons

    done_dep_plan, done_tpl = _write_plan_and_template(tmp_path / "done_dep")
    preview = build_connector_provision_preview(
        done_dep_plan,
        repo="Saltmu/orchestune",
        template_path=done_tpl,
        repo_root=tmp_path / "done_dep",
        observation=ConnectorObservationSnapshot(
            observed_children=(
                IssueRecord(
                    number=201,
                    title="Task A",
                    body="```yaml\nsubtask_id: task-a\n```",
                    state="CLOSED",
                    labels=("status:done",),
                    created_at="2026-12-17T00:00:00Z",
                ),
            )
        ),
        approval=ConnectorApprovalOptions(approved=True),
    )
    task_b = next(item for item in preview.subtasks if item.subtask_id == "task-b")
    assert "status:queued" in task_b.labels
    assert "status:blocked" not in task_b.labels


def test_cli_connector_preview_json_preserves_unicode_separator(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan_path, template_path = _write_plan_and_template(
        tmp_path / "unicode", title='"Line\\u2028Separator"'
    )
    with pytest.raises(SystemExit) as exc:
        provision_main(
            [
                "--plan",
                str(plan_path),
                "--template",
                str(template_path),
                "--connector-preview-json",
                "--repo",
                "Saltmu/orchestune",
            ]
        )
    assert exc.value.code == 0
    raw = capsys.readouterr().out
    assert "\u2028" in raw
    parsed = json.loads(raw)
    assert "\u2028" in parsed["parent"]["title"]


def test_persisted_adopted_parent_rejects_non_epic_without_explicit_flag(
    tmp_path: Path,
) -> None:
    plan_path, tpl = _write_plan_and_template(
        tmp_path / "persisted_adopted",
        parent_issue_number=500,
        parent_issue_source="adopted",
    )
    ordinary = IssueRecord(
        number=500,
        title="Ordinary Issue",
        body="No parent marker",
        state="OPEN",
        labels=(),
        created_at="2026-12-17T00:00:00Z",
    )
    blocked = build_connector_provision_preview(
        plan_path,
        repo="Saltmu/orchestune",
        template_path=tpl,
        repo_root=tmp_path / "persisted_adopted",
        observation=ConnectorObservationSnapshot(observed_parent=ordinary),
        approval=ConnectorApprovalOptions(approved=True),
    )
    assert blocked.status == "blocked"
    assert blocked.operations == ()
    assert "adopted_parent_not_epic" in blocked.blocking_reasons
