"""Regression tests for connector preview, reconcile, and verify (#2547)."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from orchestune.issue_parsing import (
    DECOMPOSITION_PLAN_MARKER,
    PARENT_MARKER,
    decomposition_plan_from_parent_body,
    embed_decomposition_plan_in_parent_body,
)
from orchestune.models import IssueRecord
from orchestune.provisioning.cli import main as provision_main
from orchestune.provisioning.connector_plan import (
    ConnectorApprovalOptions,
    ConnectorObservationSnapshot,
    ConnectorPlannedSubtask,
    compute_connector_approval_digest,
)
from orchestune.provisioning.connector_reconcile import (
    ConnectorReconcileObservation,
    ConnectorRelationshipOutcome,
    ParentSnapshot,
    build_parent_manifest_body,
    load_connector_plan_from_dict,
    observation_from_dict,
    reconcile_connector_provision,
)
from orchestune.provisioning.connector_verify import verify_connector_provision
from orchestune.provisioning.flow import build_connector_provision_preview
from orchestune.provisioning.plan import GITHUB_ISSUE_BODY_LIMIT
from tests.test_connector_provision_reconcile_verify import (
    _ORIGINAL_PROSE,
    _PARENT_NUMBER,
    _REPO,
    _FakeConnectorHost,
    _run_reconcile_loop,
    _setup_serial_five_plan,
)


def test_parent_only_registered_subtask_blocks_before_sync(tmp_path: Path) -> None:
    _, _, plan, parent = _setup_serial_five_plan(tmp_path)
    snapshot = ParentSnapshot.from_issue(parent)
    remediation_block = (
        f"{_ORIGINAL_PROSE}\n\n{PARENT_MARKER}\n\n"
        f"{DECOMPOSITION_PLAN_MARKER}\n"
        "```yaml\n"
        "plan_format: manifest-v1\n"
        "title: Serial Five Fixture\n"
        "subtasks:\n"
        "  - id: rem-999\n"
        "    issue_number: 9999\n"
        "    depends_on: []\n"
        "```\n"
    )
    updated_parent = IssueRecord(
        number=parent.number,
        title=parent.title,
        body=remediation_block,
        labels=parent.labels,
        created_at=parent.created_at,
    )
    res = reconcile_connector_provision(
        plan,
        ConnectorReconcileObservation(
            observed_repo=_REPO,
            observed_parent=updated_parent,
            observed_children=(),
            expected_parent_snapshot=snapshot,
        ),
    )
    assert res.status == "stopped"
    assert res.next_action is None
    assert "parent_only_subtasks" in res.stop_reasons


def test_observation_from_dict_rejects_omitted_required_fields(tmp_path: Path) -> None:
    _, _, plan, parent = _setup_serial_five_plan(tmp_path)
    empty_obs = observation_from_dict({})
    res_empty = reconcile_connector_provision(plan, empty_obs)
    assert res_empty.status == "stopped"
    assert res_empty.next_action is None
    assert "observation_incomplete" in res_empty.stop_reasons
    assert "observation_incomplete:parent" in res_empty.stop_reasons
    assert "observation_incomplete:children" in res_empty.stop_reasons

    missing_children_obs = observation_from_dict(
        {
            "observed_repo": _REPO,
            "observation_complete": True,
            "observed_parent": {
                "number": parent.number,
                "title": parent.title,
                "body": parent.body,
                "labels": list(parent.labels),
            },
        }
    )
    res_no_children = reconcile_connector_provision(plan, missing_children_obs)
    assert res_no_children.status == "stopped"
    assert res_no_children.next_action is None
    assert "observation_incomplete:children" in res_no_children.stop_reasons


def test_tampered_plan_json_with_stale_approval_digest_stops(tmp_path: Path) -> None:
    _, _, plan, parent = _setup_serial_five_plan(tmp_path)
    tampered_dict = json.loads(plan.to_json())
    tampered_dict["parent"]["title"] = "[EPIC] Tampered Unapproved Title"
    tampered_plan = load_connector_plan_from_dict(tampered_dict)
    res = reconcile_connector_provision(
        tampered_plan,
        ConnectorReconcileObservation(
            observed_repo=_REPO,
            observed_parent=parent,
            observed_children=(),
        ),
    )
    assert res.status == "stopped"
    assert res.next_action is None
    assert "approval_digest_mismatch" in res.stop_reasons


def test_cli_preview_accepts_observation_json_for_existing_parent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan_path, template, _, _ = _setup_serial_five_plan(tmp_path)
    obs_path = tmp_path / "obs.json"
    obs_path.write_text(
        json.dumps(
            {
                "observed_repo": _REPO,
                "observation_complete": True,
                "observed_parent": {
                    "number": _PARENT_NUMBER,
                    "title": "Serial Five Fixture",
                    "body": _ORIGINAL_PROSE,
                    "labels": [],
                },
                "observed_children": [],
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as preview_exc:
        provision_main(
            [
                "--plan",
                str(plan_path),
                "--repo",
                _REPO,
                "--template",
                str(template),
                "--parent-issue",
                str(_PARENT_NUMBER),
                "--observation-json",
                str(obs_path),
                "--connector-preview-json",
            ]
        )
    assert preview_exc.value.code == 0
    preview_payload = json.loads(capsys.readouterr().out)
    assert "observation_incomplete:parent" not in preview_payload["blocking_reasons"]
    assert preview_payload["parent"]["needs_title_update"] is True
    assert preview_payload["parent"]["needs_body_update"] is True
    assert preview_payload["parent"]["needs_epic_label"] is True

    digest = preview_payload["approval_digest"]
    with pytest.raises(SystemExit) as approved_exc:
        provision_main(
            [
                "--plan",
                str(plan_path),
                "--repo",
                _REPO,
                "--template",
                str(template),
                "--parent-issue",
                str(_PARENT_NUMBER),
                "--observation-json",
                str(obs_path),
                "--connector-preview-json",
                "--approved",
                "--expected-digest",
                digest,
            ]
        )
    assert approved_exc.value.code == 0
    approved_payload = json.loads(capsys.readouterr().out)
    assert approved_payload["status"] == "ready"
    assert approved_payload["approved"] is True
    assert approved_payload["approval_digest"] == digest


def test_normalize_parent_requires_expected_parent_snapshot(tmp_path: Path) -> None:
    plan_path, template, _, _ = _setup_serial_five_plan(tmp_path)
    raw_parent = IssueRecord(
        number=_PARENT_NUMBER,
        title="Serial Five Fixture",
        body=_ORIGINAL_PROSE,
        labels=(),
        created_at="2026-12-17T00:00:00Z",
    )
    obs_preview = ConnectorObservationSnapshot(
        observed_repo=_REPO,
        observed_parent=raw_parent,
        observation_complete=True,
    )
    preview = build_connector_provision_preview(
        plan_path,
        repo=_REPO,
        template_path=template,
        repo_root=tmp_path,
        parent_issue=_PARENT_NUMBER,
        observation=obs_preview,
        approval=ConnectorApprovalOptions(approved=False),
    )
    approved = build_connector_provision_preview(
        plan_path,
        repo=_REPO,
        template_path=template,
        repo_root=tmp_path,
        parent_issue=_PARENT_NUMBER,
        observation=obs_preview,
        approval=ConnectorApprovalOptions(
            approved=True, expected_digest=preview.approval_digest
        ),
    )
    assert approved.parent.needs_body_update is True

    res = reconcile_connector_provision(
        approved,
        ConnectorReconcileObservation(
            observed_repo=_REPO,
            observed_parent=raw_parent,
            observed_children=(),
            expected_parent_snapshot=None,
        ),
    )
    assert res.status == "stopped"
    assert res.next_action is None
    assert "expected_parent_snapshot_missing" in res.stop_reasons


def test_reconcile_stops_when_required_capabilities_missing(tmp_path: Path) -> None:
    _, _, plan, parent = _setup_serial_five_plan(tmp_path)
    res = reconcile_connector_provision(
        plan,
        ConnectorReconcileObservation(
            observed_repo=_REPO,
            observed_parent=parent,
            observed_children=(),
            available_capabilities=("issue:read",),
        ),
    )
    assert res.status == "stopped"
    assert res.next_action is None
    assert "missing_capabilities" in res.stop_reasons


def test_create_parent_resume_rejects_unrelated_observed_parent(tmp_path: Path) -> None:
    _, _, base_plan, parent = _setup_serial_five_plan(tmp_path)
    create_parent = replace(base_plan.parent, operation="create", issue_number=None)
    digest = compute_connector_approval_digest(
        repo=base_plan.repo,
        parent=create_parent,
        subtasks=base_plan.subtasks,
        dependency_edges=base_plan.dependency_edges,
    )
    plan = replace(base_plan, parent=create_parent, approval_digest=digest)
    assert plan.parent.operation == "create"

    unrelated_title = IssueRecord(
        number=9991,
        title="Unrelated Issue",
        body=parent.body,
        labels=parent.labels,
        created_at=parent.created_at,
    )
    res_title = reconcile_connector_provision(
        plan,
        ConnectorReconcileObservation(
            observed_repo=_REPO,
            observed_parent=unrelated_title,
            observed_children=(),
        ),
    )
    assert res_title.status == "stopped"
    assert res_title.next_action is None
    assert "parent_mismatch" in res_title.stop_reasons

    missing_marker = IssueRecord(
        number=9992,
        title=parent.title,
        body="Just some unrelated body without parent marker.",
        labels=parent.labels,
        created_at=parent.created_at,
    )
    res_marker = reconcile_connector_provision(
        plan,
        ConnectorReconcileObservation(
            observed_repo=_REPO,
            observed_parent=missing_marker,
            observed_children=(),
        ),
    )
    assert res_marker.status == "stopped"
    assert res_marker.next_action is None
    assert "parent_mismatch" in res_marker.stop_reasons


def test_closed_parent_stops_before_write_action(tmp_path: Path) -> None:
    _, _, plan, parent = _setup_serial_five_plan(tmp_path)
    open_snapshot = ParentSnapshot.from_issue(parent)
    assert open_snapshot.state == "OPEN"
    assert ParentSnapshot.from_dict(open_snapshot.to_dict()).state == "OPEN"

    closed_parent = IssueRecord(
        number=parent.number,
        title=parent.title,
        body=parent.body,
        labels=parent.labels,
        created_at=parent.created_at,
        state="CLOSED",
    )
    res = reconcile_connector_provision(
        plan,
        ConnectorReconcileObservation(
            observed_repo=_REPO,
            observed_parent=closed_parent,
            observed_children=(),
            expected_parent_snapshot=open_snapshot,
        ),
    )
    assert res.status == "stopped"
    assert res.next_action is None
    assert "parent_closed" in res.stop_reasons
    assert "parent_externally_modified" in res.stop_reasons


def test_manifest_description_preserves_colon_subtask_id(tmp_path: Path) -> None:
    _, _, plan, parent = _setup_serial_five_plan(tmp_path)
    colon_sub = ConnectorPlannedSubtask(
        subtask_id="api:parser",
        issue_number=None,
        title="[FEAT] api:parser: Parse API payloads",
        body="body",
        footprint=("orchestune/api.py",),
        symbols=("parse",),
        labels=(),
        depends_on=(),
        priority="P2",
        risk=False,
        operation="create",
    )
    colon_plan = replace(plan, subtasks=(colon_sub,), dependency_edges=())
    manifest_body = build_parent_manifest_body(
        colon_plan,
        parent.body,
        {"api:parser": 6001},
        parent_issue_number=parent.number,
    )
    embedded = decomposition_plan_from_parent_body(manifest_body)
    assert embedded is not None
    assert embedded["subtasks"][0]["id"] == "api:parser"
    assert embedded["subtasks"][0]["description"] == "Parse API payloads"


def test_external_edit_to_manifest_entry_description_stops(tmp_path: Path) -> None:
    _, _, plan, parent = _setup_serial_five_plan(tmp_path)
    original_manifest = {
        "plan_format": "manifest-v1",
        "title": "Serial Five Fixture",
        "parent_issue_number": parent.number,
        "parent_issue_source": plan.parent.source,
        "subtasks": [
            {
                "id": sub.subtask_id,
                "description": f"Approved desc {sub.subtask_id}",
                "depends_on": list(sub.depends_on),
                "priority": sub.priority,
                "risk": sub.risk,
                "issue_number": 7000 + idx,
            }
            for idx, sub in enumerate(plan.subtasks, start=1)
        ],
    }
    approved_body = embed_decomposition_plan_in_parent_body(
        parent.body, original_manifest
    )
    approved_parent = IssueRecord(
        number=parent.number,
        title=parent.title,
        body=approved_body,
        labels=parent.labels,
        created_at=parent.created_at,
    )
    snapshot = ParentSnapshot.from_issue(approved_parent)

    edited_manifest = json.loads(json.dumps(original_manifest))
    edited_manifest["subtasks"][0]["description"] = "Human edited description"
    edited_body = embed_decomposition_plan_in_parent_body(parent.body, edited_manifest)
    edited_parent = IssueRecord(
        number=parent.number,
        title=parent.title,
        body=edited_body,
        labels=parent.labels,
        created_at=parent.created_at,
    )

    res = reconcile_connector_provision(
        plan,
        ConnectorReconcileObservation(
            observed_repo=_REPO,
            observed_parent=edited_parent,
            observed_children=(),
            expected_parent_snapshot=snapshot,
        ),
    )
    assert res.status == "stopped"
    assert res.next_action is None
    assert "parent_externally_modified" in res.stop_reasons


def test_preflight_blocks_when_projected_manifest_exceeds_body_limit(
    tmp_path: Path,
) -> None:
    plan_path, template, _, parent = _setup_serial_five_plan(tmp_path)
    # Fits before manifest is embedded, overflows once projected manifest is added.
    near_limit_body = f"{_ORIGINAL_PROSE}\n\n{PARENT_MARKER}\n\n" + (
        "x" * (GITHUB_ISSUE_BODY_LIMIT - 200)
    )
    assert len(near_limit_body) < GITHUB_ISSUE_BODY_LIMIT
    near_limit_parent = IssueRecord(
        number=parent.number,
        title=parent.title,
        body=near_limit_body,
        labels=parent.labels,
        created_at=parent.created_at,
    )
    obs = ConnectorObservationSnapshot(
        observed_repo=_REPO,
        observed_parent=near_limit_parent,
        observation_complete=True,
    )
    preview = build_connector_provision_preview(
        plan_path,
        repo=_REPO,
        template_path=template,
        repo_root=tmp_path,
        parent_issue=parent.number,
        observation=obs,
        approval=ConnectorApprovalOptions(approved=False),
    )
    approved = build_connector_provision_preview(
        plan_path,
        repo=_REPO,
        template_path=template,
        repo_root=tmp_path,
        parent_issue=parent.number,
        observation=obs,
        approval=ConnectorApprovalOptions(
            approved=True, expected_digest=preview.approval_digest
        ),
    )
    assert approved.status == "blocked"
    assert "parent_body_exceeds_limit" in approved.blocking_reasons
    assert approved.operations == ()


def test_stale_failed_outcome_ignored_once_relationship_is_linked(
    tmp_path: Path,
) -> None:
    _, template, plan, parent = _setup_serial_five_plan(tmp_path)
    snapshot = ParentSnapshot.from_issue(parent)
    host = _FakeConnectorHost(parent=parent)
    final_res = _run_reconcile_loop(plan, host, expected_snapshot=snapshot)
    assert final_res.status == "complete"

    first_sub = plan.subtasks[0].subtask_id
    first_edge = plan.dependency_edges[0]
    stale_failures = (
        ConnectorRelationshipOutcome(
            kind="sub_issue",
            target=first_sub,
            status="failed",
            reason="transient 502 before retry succeeded",
        ),
        ConnectorRelationshipOutcome(
            kind="blocked_by",
            target=f"{first_edge.subtask_id}<-{first_edge.depends_on}",
            status="failed",
            reason="lost response after write succeeded",
        ),
    )

    obs_linked = host.observe(expected_snapshot=snapshot)
    obs_with_stale_failures = ConnectorReconcileObservation(
        observed_repo=obs_linked.observed_repo,
        observation_complete=obs_linked.observation_complete,
        observed_parent=obs_linked.observed_parent,
        observed_children=obs_linked.observed_children,
        sub_issue_numbers=obs_linked.sub_issue_numbers,
        blocked_by_edges=obs_linked.blocked_by_edges,
        available_capabilities=obs_linked.available_capabilities,
        relationship_outcomes=stale_failures,
        expected_parent_snapshot=obs_linked.expected_parent_snapshot,
    )
    verify_ok = verify_connector_provision(
        plan, obs_with_stale_failures, template_path=template
    )
    assert verify_ok.classification == "complete"
    assert not any("relationship_write_failed" in issue for issue in verify_ok.issues)

    # Fail-closed: if the link is still missing, the failed outcome must remain flagged.
    unlinked_num = final_res.resolved_subtask_numbers[first_sub]
    obs_still_unlinked = ConnectorReconcileObservation(
        observed_repo=obs_linked.observed_repo,
        observation_complete=obs_linked.observation_complete,
        observed_parent=obs_linked.observed_parent,
        observed_children=obs_linked.observed_children,
        sub_issue_numbers=tuple(
            n for n in (obs_linked.sub_issue_numbers or ()) if n != unlinked_num
        ),
        blocked_by_edges=obs_linked.blocked_by_edges,
        available_capabilities=obs_linked.available_capabilities,
        relationship_outcomes=(stale_failures[0],),
        expected_parent_snapshot=obs_linked.expected_parent_snapshot,
    )
    verify_fail = verify_connector_provision(
        plan, obs_still_unlinked, template_path=template
    )
    assert verify_fail.classification == "incomplete"
    assert any("relationship_write_failed" in issue for issue in verify_fail.issues)
