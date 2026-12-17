"""Contract tests for v2 connector provisioning preview, draft, and freeze."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from orchestune.issue_parsing import PARENT_MARKER
from orchestune.provisioning.cli import main as provision_main
from orchestune.provisioning.connector_envelope import (
    ApprovedBinding,
    ApprovedPlanEnvelope,
    BlockedByComplete,
    CompleteObservation,
    IncompleteObservation,
    ObservationEnvelope,
    ObservedParentIssue,
    ParentCreationNotAttempted,
    PreviewBinding,
    SubIssuesComplete,
    decode_approved_plan_envelope,
    serialize_envelope,
)
from orchestune.provisioning.connector_plan import (
    OPTIONAL_CONNECTOR_CAPABILITIES,
    REQUIRED_CONNECTOR_CAPABILITIES,
    ConnectorApprovalOptions,
    ConnectorBlockedResult,
    ConnectorDraftPreview,
    ConnectorPreviewEnvelope,
    ConnectorProvisionError,
)
from orchestune.provisioning.flow import build_connector_provision_preview

ALL_CAPS = (*REQUIRED_CONNECTOR_CAPABILITIES, *OPTIONAL_CONNECTOR_CAPABILITIES)
TEMPLATE = Path(".github/issue_template.md").read_text(encoding="utf-8")


def _write_plan(
    tmp_path: Path,
    *,
    subtask_id: str = "step-a",
    description: str = "Implement step A",
    parent_description: str = "Parent overview",
    parent_issue_number: int | None = None,
    parent_issue_source: str = "derived",
    issue_source: str | None = None,
) -> tuple[Path, Path]:
    plan_path = tmp_path / "decomposition_plan.md"
    template_path = tmp_path / "issue_template.md"
    template_path.write_text(TEMPLATE, encoding="utf-8")
    p_num = (
        f"parent_issue_number: {parent_issue_number}\n" if parent_issue_number else ""
    )
    src = (
        f"    issue_source: {issue_source}\n    issue_number: 99\n"
        if issue_source
        else ""
    )
    plan_path.write_text(
        "---\n"
        "plan_format: manifest-v1\n"
        "title: Sample Feature\n"
        f"parent_issue_source: {parent_issue_source}\n"
        f"{p_num}"
        "subtasks:\n"
        f"  - id: {subtask_id}\n"
        f"    description: {json.dumps(description, ensure_ascii=False)}\n"
        f"{src}"
        "    footprint:\n"
        "      - orchestune/sample.py\n"
        "    symbols:\n"
        "      - orchestune.sample.run\n"
        "    depends_on: []\n"
        "    priority: medium\n"
        "    risk: false\n"
        "---\n"
        f"{parent_description}\n",
        encoding="utf-8",
    )
    return plan_path, template_path


def _preview_obs(
    repo: str = "Saltmu/orchestune",
    *,
    parent: ObservedParentIssue | None = None,
    caps: tuple[str, ...] = ALL_CAPS,
) -> ObservationEnvelope:
    return ObservationEnvelope(
        schema_version=2,
        kind="observation",
        repo=repo,
        binding=PreviewBinding(mode="preview"),
        observation=CompleteObservation(
            status="complete",
            parent=parent,
            children=(),
            available_capabilities=caps,
            sub_issues=SubIssuesComplete(status="complete", issue_numbers=()),
            blocked_by=BlockedByComplete(status="complete", edges=()),
            relationship_outcomes=(),
            parent_creation=ParentCreationNotAttempted(status="not_attempted"),
        ),
    )


def test_offline_preview_emits_draft_without_digest(tmp_path: Path) -> None:
    plan_path, tpl_path = _write_plan(tmp_path)
    res = build_connector_provision_preview(
        plan_path, repo="Saltmu/orchestune", template_path=tpl_path
    )
    assert isinstance(res, ConnectorDraftPreview)
    payload = res.to_dict()
    assert payload["schema_version"] == 2
    assert payload["kind"] == "draft_preview"
    assert "approval_digest" not in payload
    assert "operations" not in payload
    assert "observation_required" in payload["blocking_reasons"]


def test_complete_observation_emits_preview_then_freezes_approved_plan(
    tmp_path: Path,
) -> None:
    plan_path, tpl_path = _write_plan(tmp_path)
    obs = _preview_obs()
    preview = build_connector_provision_preview(
        plan_path,
        repo="Saltmu/orchestune",
        template_path=tpl_path,
        observation=obs,
    )
    assert isinstance(preview, ConnectorPreviewEnvelope)
    assert preview.kind == "preview"
    assert len(preview.approval_digest) == 64

    frozen = build_connector_provision_preview(
        plan_path,
        repo="Saltmu/orchestune",
        template_path=tpl_path,
        observation=obs,
        approval=ConnectorApprovalOptions(
            approved=True, expected_digest=preview.approval_digest
        ),
    )
    assert isinstance(frozen, ApprovedPlanEnvelope)
    decoded = decode_approved_plan_envelope(serialize_envelope(frozen))
    assert decoded.approval_digest == preview.approval_digest
    assert decoded.scope.subtasks[0].description == "Implement step A"


def test_freeze_rejects_missing_or_mismatched_digest(tmp_path: Path) -> None:
    plan_path, tpl_path = _write_plan(tmp_path)
    obs = _preview_obs()
    no_digest = build_connector_provision_preview(
        plan_path,
        repo="Saltmu/orchestune",
        template_path=tpl_path,
        observation=obs,
        approval=ConnectorApprovalOptions(approved=True, expected_digest=None),
    )
    assert isinstance(no_digest, ConnectorBlockedResult)
    assert "expected_digest_required" in no_digest.blocking_reasons

    bad_digest = build_connector_provision_preview(
        plan_path,
        repo="Saltmu/orchestune",
        template_path=tpl_path,
        observation=obs,
        approval=ConnectorApprovalOptions(approved=True, expected_digest="0" * 64),
    )
    assert isinstance(bad_digest, ConnectorBlockedResult)
    assert "approval_digest_mismatch" in bad_digest.blocking_reasons


def test_incomplete_observation_blocks_without_falling_back_to_draft(
    tmp_path: Path,
) -> None:
    plan_path, tpl_path = _write_plan(tmp_path)
    obs = ObservationEnvelope(
        schema_version=2,
        kind="observation",
        repo="Saltmu/orchestune",
        binding=PreviewBinding(mode="preview"),
        observation=IncompleteObservation(
            status="incomplete", reason_code="pagination_truncated"
        ),
    )
    res = build_connector_provision_preview(
        plan_path,
        repo="Saltmu/orchestune",
        template_path=tpl_path,
        observation=obs,
    )
    assert isinstance(res, ConnectorBlockedResult)
    assert "observation_incomplete:pagination_truncated" in res.blocking_reasons


def test_missing_required_capability_and_repo_mismatch_block(tmp_path: Path) -> None:
    plan_path, tpl_path = _write_plan(tmp_path)
    res = build_connector_provision_preview(
        plan_path,
        repo="Saltmu/orchestune",
        template_path=tpl_path,
        observation=_preview_obs(repo="other/repo", caps=("issue:read",)),
    )
    assert isinstance(res, ConnectorBlockedResult)
    assert "repo_mismatch" in res.blocking_reasons
    assert "missing_capability:issue:write" in res.blocking_reasons
    assert "missing_capability:label:write" in res.blocking_reasons


def test_adopted_child_is_rejected(tmp_path: Path) -> None:
    plan_path, tpl_path = _write_plan(
        tmp_path, issue_source="adopted", parent_issue_number=10
    )
    with pytest.raises(ConnectorProvisionError, match="adopted subtasks"):
        build_connector_provision_preview(
            plan_path, repo="Saltmu/orchestune", template_path=tpl_path
        )


def test_cli_preview_rejects_deprecated_flags(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan_path, tpl_path = _write_plan(tmp_path)
    for flag in ("--observed-repo", "--capability", "--observation-incomplete"):
        args = [
            "--connector-preview-json",
            "--plan",
            str(plan_path),
            "--template",
            str(tpl_path),
            "--repo",
            "Saltmu/orchestune",
            flag,
        ]
        if flag != "--observation-incomplete":
            args.append("value")
        with pytest.raises(SystemExit) as exc:
            provision_main(args)
        assert exc.value.code == 2
    assert "unrecognized arguments" in capsys.readouterr().err


def test_cli_preview_draft_and_freeze_roundtrip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan_path, tpl_path = _write_plan(tmp_path, description="日本語タスク: 詳細")
    obs_path = tmp_path / "obs.json"
    obs_path.write_text(serialize_envelope(_preview_obs()), encoding="utf-8")

    # 1. Offline draft preview
    with pytest.raises(SystemExit) as exc:
        provision_main(
            [
                "--connector-preview-json",
                "--plan",
                str(plan_path),
                "--template",
                str(tpl_path),
                "--repo",
                "Saltmu/orchestune",
            ]
        )
    assert exc.value.code == 0
    draft = json.loads(capsys.readouterr().out)
    assert draft["kind"] == "draft_preview"
    assert "approval_digest" not in draft

    # 2. Approvable preview with observation
    with pytest.raises(SystemExit) as exc:
        provision_main(
            [
                "--connector-preview-json",
                "--plan",
                str(plan_path),
                "--template",
                str(tpl_path),
                "--repo",
                "Saltmu/orchestune",
                "--observation-json",
                str(obs_path),
            ]
        )
    assert exc.value.code == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["kind"] == "preview"
    digest = preview["approval_digest"]

    # 3. Freeze with independently retained expected digest
    with pytest.raises(SystemExit) as exc:
        provision_main(
            [
                "--connector-preview-json",
                "--plan",
                str(plan_path),
                "--template",
                str(tpl_path),
                "--repo",
                "Saltmu/orchestune",
                "--observation-json",
                str(obs_path),
                "--approved",
                "--expected-digest",
                digest,
            ]
        )
    assert exc.value.code == 0
    frozen_raw = capsys.readouterr().out
    frozen = decode_approved_plan_envelope(frozen_raw)
    assert frozen.approval_digest == digest


def test_cli_preview_approved_binding_rejected_without_approved_flag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan_path, tpl_path = _write_plan(tmp_path)
    obs = ObservationEnvelope(
        schema_version=2,
        kind="observation",
        repo="Saltmu/orchestune",
        binding=ApprovedBinding(mode="approved", approval_digest="a" * 64),
        observation=CompleteObservation(
            status="complete",
            parent=None,
            children=(),
            available_capabilities=ALL_CAPS,
            sub_issues=SubIssuesComplete(status="complete", issue_numbers=()),
            blocked_by=BlockedByComplete(status="complete", edges=()),
            relationship_outcomes=(),
            parent_creation=ParentCreationNotAttempted(status="not_attempted"),
        ),
    )
    obs_path = tmp_path / "obs.json"
    obs_path.write_text(serialize_envelope(obs), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        provision_main(
            [
                "--connector-preview-json",
                "--plan",
                str(plan_path),
                "--template",
                str(tpl_path),
                "--repo",
                "Saltmu/orchestune",
                "--observation-json",
                str(obs_path),
            ]
        )
    assert exc.value.code == 1
    out = json.loads(capsys.readouterr().out)
    assert out["kind"] == "blocked"
    assert "observation_binding_mismatch" in out["blocking_reasons"]


def test_cli_modes_are_mutually_exclusive(tmp_path: Path) -> None:
    plan_path, _ = _write_plan(tmp_path)
    with pytest.raises(SystemExit) as exc:
        provision_main(
            [
                "--connector-preview-json",
                "--connector-reconcile-json",
                "--plan",
                str(plan_path),
                "--repo",
                "Saltmu/orchestune",
            ]
        )
    assert exc.value.code == 2


def test_parent_body_limit_boundary_65535_65536_65537(tmp_path: Path) -> None:
    # Base description length tuned around GitHub's 65,536-char limit on create
    base_plan, tpl_path = _write_plan(tmp_path, parent_description="x")
    draft = build_connector_provision_preview(
        base_plan, repo="Saltmu/orchestune", template_path=tpl_path
    )
    assert isinstance(draft, ConnectorDraftPreview)
    overhead = len(f"{PARENT_MARKER}\n\n# Sample Feature\n\nx")
    for body_len, expect_blocked in ((65535, True), (65536, True), (65537, True)):
        # With manifest overhead projected, bodies near 65536 exceed projected limit
        desc = "a" * (body_len - overhead + 1)
        p_path, _ = _write_plan(tmp_path, parent_description=desc)
        res = build_connector_provision_preview(
            p_path, repo="Saltmu/orchestune", template_path=tpl_path
        )
        assert isinstance(res, ConnectorDraftPreview)
        assert ("parent_body_exceeds_limit" in res.blocking_reasons) == expect_blocked
