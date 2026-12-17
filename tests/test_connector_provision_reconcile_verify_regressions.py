"""Migrated v2 regression tests for all 12 #2547 findings plus CLI boundary checks."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from orchestune.issue_parsing import (
    PARENT_MARKER,
    backfill_parent_issue_number,
    embed_decomposition_plan_in_parent_body,
)
from orchestune.labels import EPIC_LABEL
from orchestune.provisioning.cli import main as provision_main
from orchestune.provisioning.connector_envelope import (
    ApprovedBinding,
    ApprovedPlanEnvelope,
    BlockedByComplete,
    CompleteObservation,
    EnvelopeDecodeError,
    NativeParentNone,
    NativeParentPresent,
    ObservationEnvelope,
    ObservedChildIssue,
    ObservedParentIssue,
    ParentCreationCreated,
    ParentCreationNotAttempted,
    PreviewBinding,
    RelationshipOutcome,
    SubIssueOutcomeTarget,
    SubIssuesComplete,
    decode_approved_plan_envelope,
    decode_observation_envelope,
    serialize_envelope,
)
from orchestune.provisioning.connector_plan import (
    OPTIONAL_CONNECTOR_CAPABILITIES,
    REQUIRED_CONNECTOR_CAPABILITIES,
    ConnectorApprovalOptions,
    ConnectorBlockedResult,
    ConnectorPreviewEnvelope,
)
from orchestune.provisioning.connector_reconcile import reconcile_connector_provision
from orchestune.provisioning.connector_validation import build_connector_manifest
from orchestune.provisioning.connector_verify import verify_connector_provision
from orchestune.provisioning.flow import build_connector_provision_preview

ALL_CAPS = (*REQUIRED_CONNECTOR_CAPABILITIES, *OPTIONAL_CONNECTOR_CAPABILITIES)
TEMPLATE = Path(".github/issue_template.md").read_text(encoding="utf-8")


def _write_plan(
    tmp_path: Path,
    *,
    subtask_id: str = "task-1",
    description: str = "First task",
    parent_source: str = "derived",
    parent_number: int | None = None,
    parent_body: str = "Parent overview",
) -> tuple[Path, Path]:
    plan_path = tmp_path / "decomposition_plan.md"
    tpl_path = tmp_path / "issue_template.md"
    tpl_path.write_text(TEMPLATE, encoding="utf-8")
    p_num = f"parent_issue_number: {parent_number}\n" if parent_number else ""
    plan_path.write_text(
        "---\n"
        "plan_format: manifest-v1\n"
        "title: Regressions\n"
        f"parent_issue_source: {parent_source}\n"
        f"{p_num}"
        "subtasks:\n"
        f"  - id: {json.dumps(subtask_id)}\n"
        f"    description: {json.dumps(description, ensure_ascii=False)}\n"
        "    footprint: [a.py]\n"
        "    symbols: []\n"
        "    depends_on: []\n"
        "    priority: medium\n"
        "    risk: false\n"
        "---\n"
        f"{parent_body}\n",
        encoding="utf-8",
    )
    return plan_path, tpl_path


def _freeze(
    plan_path: Path,
    tpl_path: Path,
    *,
    parent: ObservedParentIssue | None = None,
    parent_issue: int | None = None,
    caps: tuple[str, ...] = ALL_CAPS,
) -> ApprovedPlanEnvelope:
    obs = ObservationEnvelope(
        schema_version=2,
        kind="observation",
        repo="Saltmu/orchestune",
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
    preview = build_connector_provision_preview(
        plan_path,
        repo="Saltmu/orchestune",
        template_path=tpl_path,
        parent_issue=parent_issue,
        observation=obs,
    )
    assert isinstance(preview, ConnectorPreviewEnvelope)
    frozen = build_connector_provision_preview(
        plan_path,
        repo="Saltmu/orchestune",
        template_path=tpl_path,
        parent_issue=parent_issue,
        observation=obs,
        approval=ConnectorApprovalOptions(
            approved=True, expected_digest=preview.approval_digest
        ),
    )
    assert isinstance(frozen, ApprovedPlanEnvelope)
    return frozen


def _approved_obs(
    plan: ApprovedPlanEnvelope,
    *,
    parent: ObservedParentIssue | None = None,
    children: tuple[ObservedChildIssue, ...] = (),
    sub_issues: tuple[int, ...] = (),
    caps: tuple[str, ...] = ALL_CAPS,
    outcomes: tuple[RelationshipOutcome, ...] = (),
    parent_creation=None,
) -> ObservationEnvelope:
    return ObservationEnvelope(
        schema_version=2,
        kind="observation",
        repo=plan.scope.repo,
        binding=ApprovedBinding(mode="approved", approval_digest=plan.approval_digest),
        observation=CompleteObservation(
            status="complete",
            parent=parent,
            children=children,
            available_capabilities=caps,
            sub_issues=SubIssuesComplete(status="complete", issue_numbers=sub_issues),
            blocked_by=BlockedByComplete(status="complete", edges=()),
            relationship_outcomes=outcomes,
            parent_creation=parent_creation
            or ParentCreationNotAttempted(status="not_attempted"),
        ),
    )


# 1/12
def test_parent_only_registered_subtask_blocks_before_sync(tmp_path: Path) -> None:
    plan_path, tpl_path = _write_plan(
        tmp_path, parent_source="adopted", parent_number=500
    )
    parent_with_extra = ObservedParentIssue(
        number=500,
        title="[EPIC] Regressions",
        body=embed_decomposition_plan_in_parent_body(
            f"{PARENT_MARKER}\n\nOverview",
            {
                "plan_format": "manifest-v1",
                "title": "Regressions",
                "parent_issue_number": 500,
                "parent_issue_source": "adopted",
                "subtasks": [
                    {
                        "id": "ghost-subtask",
                        "description": "Missing locally",
                        "depends_on": [],
                        "priority": "medium",
                        "risk": False,
                        "issue_number": 501,
                    }
                ],
            },
        ),
        labels=(EPIC_LABEL,),
        state="OPEN",
    )
    obs = ObservationEnvelope(
        schema_version=2,
        kind="observation",
        repo="Saltmu/orchestune",
        binding=PreviewBinding(mode="preview"),
        observation=CompleteObservation(
            status="complete",
            parent=parent_with_extra,
            children=(),
            available_capabilities=ALL_CAPS,
            sub_issues=SubIssuesComplete(status="complete", issue_numbers=()),
            blocked_by=BlockedByComplete(status="complete", edges=()),
            relationship_outcomes=(),
            parent_creation=ParentCreationNotAttempted(status="not_attempted"),
        ),
    )
    res = build_connector_provision_preview(
        plan_path, repo="Saltmu/orchestune", template_path=tpl_path, observation=obs
    )
    assert isinstance(res, ConnectorBlockedResult)
    assert any(r.startswith("parent_only_subtask:") for r in res.blocking_reasons)


# 2/12
def test_observation_from_dict_rejects_omitted_required_fields() -> None:
    with pytest.raises(EnvelopeDecodeError):
        decode_observation_envelope("{}")
    with pytest.raises(EnvelopeDecodeError):
        decode_observation_envelope(
            json.dumps(
                {
                    "schema_version": 2,
                    "kind": "observation",
                    "repo": "Saltmu/orchestune",
                    "binding": {"mode": "preview"},
                    "observation": {"status": "complete", "parent": None},
                }
            )
        )


# 3/12
def test_tampered_plan_json_with_stale_approval_digest_stops(tmp_path: Path) -> None:
    plan_path, tpl_path = _write_plan(tmp_path)
    plan = _freeze(plan_path, tpl_path)
    raw = json.loads(serialize_envelope(plan))
    raw["scope"]["subtasks"][0]["title"] = "Tampered Title"
    tampered = decode_approved_plan_envelope(json.dumps(raw))
    rec = reconcile_connector_provision(
        tampered, _approved_obs(plan), expected_digest=plan.approval_digest
    )
    assert rec.status == "stopped"
    assert rec.next_action is None


# 4/12
def test_cli_preview_accepts_observation_json_for_existing_parent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan_path, tpl_path = _write_plan(
        tmp_path, parent_source="adopted", parent_number=510
    )
    parent = ObservedParentIssue(
        number=510,
        title="Existing Epic",
        body="Existing prose",
        labels=("enhancement",),
        state="OPEN",
    )
    obs = ObservationEnvelope(
        schema_version=2,
        kind="observation",
        repo="Saltmu/orchestune",
        binding=PreviewBinding(mode="preview"),
        observation=CompleteObservation(
            status="complete",
            parent=parent,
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
                "--parent-issue",
                "510",
                "--observation-json",
                str(obs_path),
            ]
        )
    assert exc.value.code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["kind"] == "preview"
    assert out["scope"]["parent_snapshot"]["kind"] == "present"
    assert out["scope"]["parent_snapshot"]["number"] == 510


# 5/12
def test_normalize_parent_requires_expected_parent_snapshot(tmp_path: Path) -> None:
    plan_path, tpl_path = _write_plan(
        tmp_path, parent_source="adopted", parent_number=520
    )
    parent = ObservedParentIssue(
        number=520,
        title="Normalize Me",
        body="Keep me",
        labels=(),
        state="OPEN",
    )
    plan = _freeze(plan_path, tpl_path, parent=parent, parent_issue=520)
    # Tamper snapshot to absent -> decoder/validator rejects
    bad_scope = replace(
        plan.scope,
        parent_snapshot=plan.scope.parent_snapshot.__class__(
            **{**plan.scope.parent_snapshot.__dict__, "body": "Different"}
        ),
    )
    bad_plan = replace(plan, scope=bad_scope)
    rec = reconcile_connector_provision(
        bad_plan,
        _approved_obs(plan, parent=parent),
        expected_digest=plan.approval_digest,
    )
    assert rec.status == "stopped"
    assert rec.next_action is None


# 6/12
def test_reconcile_stops_when_required_capabilities_missing(tmp_path: Path) -> None:
    plan_path, tpl_path = _write_plan(tmp_path)
    plan = _freeze(plan_path, tpl_path)
    obs = _approved_obs(plan, caps=("issue:read",))
    rec = reconcile_connector_provision(plan, obs, expected_digest=plan.approval_digest)
    assert rec.status == "stopped"
    assert rec.next_action is None


# 7/12
def test_create_parent_resume_rejects_unrelated_observed_parent(tmp_path: Path) -> None:
    plan_path, tpl_path = _write_plan(tmp_path)
    plan = _freeze(plan_path, tpl_path)
    unrelated = ObservedParentIssue(
        number=999,
        title="Unrelated Issue",
        body="Not created by us",
        labels=(),
        state="OPEN",
    )
    obs = _approved_obs(
        plan,
        parent=unrelated,
        parent_creation=ParentCreationCreated(status="created", issue_number=999),
    )
    rec = reconcile_connector_provision(plan, obs, expected_digest=plan.approval_digest)
    assert rec.status == "stopped"
    assert rec.next_action is None


# 8/12
def test_closed_parent_stops_before_write_action(tmp_path: Path) -> None:
    plan_path, tpl_path = _write_plan(
        tmp_path, parent_source="adopted", parent_number=530
    )
    open_parent = ObservedParentIssue(
        number=530, title="Open", body="Prose", labels=(EPIC_LABEL,), state="OPEN"
    )
    plan = _freeze(plan_path, tpl_path, parent=open_parent, parent_issue=530)
    closed_parent = replace(open_parent, state="CLOSED")
    rec = reconcile_connector_provision(
        plan,
        _approved_obs(plan, parent=closed_parent),
        expected_digest=plan.approval_digest,
    )
    assert rec.status == "stopped"
    assert rec.next_action is None


# 9/12
def test_manifest_description_preserves_colon_subtask_id(tmp_path: Path) -> None:
    plan_path, tpl_path = _write_plan(
        tmp_path, subtask_id="feat:core", description="Handle: colons"
    )
    plan = _freeze(plan_path, tpl_path)
    manifest = build_connector_manifest(
        plan.scope, {"feat:core": 701}, parent_issue_number=700
    )
    assert manifest["subtasks"][0]["id"] == "feat:core"
    assert manifest["subtasks"][0]["description"] == "Handle: colons"


# 10/12
def test_external_edit_to_manifest_entry_description_stops(tmp_path: Path) -> None:
    plan_path, tpl_path = _write_plan(
        tmp_path, parent_source="adopted", parent_number=540
    )
    orig_body = embed_decomposition_plan_in_parent_body(
        f"{PARENT_MARKER}\n\nProse",
        {
            "plan_format": "manifest-v1",
            "title": "Regressions",
            "parent_issue_number": 540,
            "parent_issue_source": "adopted",
            "subtasks": [
                {
                    "id": "task-1",
                    "description": "First task",
                    "depends_on": [],
                    "priority": "medium",
                    "risk": False,
                    "issue_number": 541,
                }
            ],
        },
    )
    parent = ObservedParentIssue(
        number=540,
        title="[EPIC] Regressions",
        body=orig_body,
        labels=(EPIC_LABEL,),
        state="OPEN",
    )
    plan = _freeze(plan_path, tpl_path, parent=parent)
    edited_body = orig_body.replace("First task", "Externally edited task")
    edited_parent = replace(parent, body=edited_body)
    rec = reconcile_connector_provision(
        plan,
        _approved_obs(plan, parent=edited_parent),
        expected_digest=plan.approval_digest,
    )
    assert rec.status == "stopped"
    assert rec.next_action is None


# 11/12
def test_preflight_blocks_when_projected_manifest_exceeds_body_limit(
    tmp_path: Path,
) -> None:
    plan_path, tpl_path = _write_plan(tmp_path, parent_body="a" * 65500)
    obs = ObservationEnvelope(
        schema_version=2,
        kind="observation",
        repo="Saltmu/orchestune",
        binding=PreviewBinding(mode="preview"),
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
    res = build_connector_provision_preview(
        plan_path, repo="Saltmu/orchestune", template_path=tpl_path, observation=obs
    )
    assert isinstance(res, ConnectorBlockedResult)
    assert "parent_body_exceeds_limit" in res.blocking_reasons


# 12/12
def test_stale_failed_outcome_ignored_once_relationship_is_linked(
    tmp_path: Path,
) -> None:
    plan_path, tpl_path = _write_plan(tmp_path)
    plan = _freeze(plan_path, tpl_path)
    sub = plan.scope.subtasks[0]
    parent_body = embed_decomposition_plan_in_parent_body(
        plan.scope.parent.body,
        build_connector_manifest(
            plan.scope, {sub.subtask_id: 801}, parent_issue_number=800
        ),
    )
    parent = ObservedParentIssue(
        number=800,
        title=plan.scope.parent.title,
        body=parent_body,
        labels=plan.scope.parent.labels,
        state="OPEN",
    )
    child = ObservedChildIssue(
        number=801,
        title=sub.title,
        body=backfill_parent_issue_number(sub.body, 800) or sub.body,
        labels=sub.labels,
        state="OPEN",
        native_parent=NativeParentPresent(status="present", issue_number=800),
    )
    failed_then_linked = (
        RelationshipOutcome(
            seq=1,
            kind="sub_issue",
            target=SubIssueOutcomeTarget(
                kind="sub_issue", subtask_id=sub.subtask_id, issue_number=801
            ),
            status="failed",
            reason_code="timeout",
        ),
    )
    obs = _approved_obs(
        plan,
        parent=parent,
        children=(child,),
        sub_issues=(801,),
        outcomes=failed_then_linked,
        parent_creation=ParentCreationCreated(status="created", issue_number=800),
    )
    ver = verify_connector_provision(plan, obs, expected_digest=plan.approval_digest)
    assert ver.classification == "complete"
    assert not ver.gaps.failed_relationships


def test_cli_raw_json_rejects_duplicate_keys_and_corrupt_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan_path, tpl_path = _write_plan(tmp_path)
    plan = _freeze(plan_path, tpl_path)
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(serialize_envelope(plan), encoding="utf-8")

    dup_obs = tmp_path / "dup.json"
    dup_obs.write_text(
        '{"schema_version": 2, "schema_version": 2, "kind": "observation"}',
        encoding="utf-8",
    )
    with pytest.raises(SystemExit) as exc:
        provision_main(
            [
                "--connector-reconcile-json",
                "--plan-json",
                str(plan_file),
                "--observation-json",
                str(dup_obs),
                "--expected-digest",
                plan.approval_digest,
            ]
        )
    assert exc.value.code == 1
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "stopped"
    assert out["next_action"] is None
    assert "duplicate_key" in out["stop_reasons"][0]

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        provision_main(
            [
                "--connector-verify-json",
                "--plan-json",
                str(plan_file),
                "--observation-json",
                str(corrupt),
                "--expected-digest",
                plan.approval_digest,
            ]
        )
    assert exc.value.code == 1
    vout = json.loads(capsys.readouterr().out)
    assert vout["classification"] == "incomplete"


def test_cli_reconcile_rejects_preview_kind_and_missing_expected_digest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan_path, tpl_path = _write_plan(tmp_path)
    obs = ObservationEnvelope(
        schema_version=2,
        kind="observation",
        repo="Saltmu/orchestune",
        binding=PreviewBinding(mode="preview"),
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
    preview = build_connector_provision_preview(
        plan_path, repo="Saltmu/orchestune", template_path=tpl_path, observation=obs
    )
    assert isinstance(preview, ConnectorPreviewEnvelope)
    preview_file = tmp_path / "preview.json"
    preview_file.write_text(preview.to_json(), encoding="utf-8")
    obs_file = tmp_path / "obs.json"
    obs_file.write_text(serialize_envelope(obs), encoding="utf-8")

    # Preview kind rejected by reconcile
    with pytest.raises(SystemExit) as exc:
        provision_main(
            [
                "--connector-reconcile-json",
                "--plan-json",
                str(preview_file),
                "--observation-json",
                str(obs_file),
                "--expected-digest",
                preview.approval_digest,
            ]
        )
    assert exc.value.code == 1
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "stopped"
    assert out["next_action"] is None

    # Missing expected_digest rejected by reconcile
    plan = _freeze(plan_path, tpl_path)
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(serialize_envelope(plan), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        provision_main(
            [
                "--connector-reconcile-json",
                "--plan-json",
                str(plan_file),
                "--observation-json",
                str(obs_file),
            ]
        )
    assert exc.value.code == 1
    out2 = json.loads(capsys.readouterr().out)
    assert out2["status"] == "stopped"
    assert out2["next_action"] is None


def test_linked_outcome_contradicting_live_observation_stops(tmp_path: Path) -> None:
    plan_path, tpl_path = _write_plan(tmp_path)
    plan = _freeze(plan_path, tpl_path)
    sub = plan.scope.subtasks[0]
    parent = ObservedParentIssue(
        number=800,
        title=plan.scope.parent.title,
        body=plan.scope.parent.body,
        labels=plan.scope.parent.labels,
        state="OPEN",
    )
    child = ObservedChildIssue(
        number=801,
        title=sub.title,
        body=backfill_parent_issue_number(sub.body, 800) or sub.body,
        labels=sub.labels,
        state="OPEN",
        native_parent=NativeParentNone(status="none"),
    )
    contradicting = (
        RelationshipOutcome(
            seq=1,
            kind="sub_issue",
            target=SubIssueOutcomeTarget(
                kind="sub_issue", subtask_id=sub.subtask_id, issue_number=801
            ),
            status="linked",
            reason_code=None,
        ),
    )
    obs = _approved_obs(
        plan,
        parent=parent,
        children=(child,),
        sub_issues=(),
        outcomes=contradicting,
        parent_creation=ParentCreationCreated(status="created", issue_number=800),
    )
    rec = reconcile_connector_provision(plan, obs, expected_digest=plan.approval_digest)
    assert rec.status == "stopped"
    assert rec.next_action is None
