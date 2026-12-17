"""Regression tests for connector preview, reconcile, and verify (#2547)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from orchestune.issue_parsing import DECOMPOSITION_PLAN_MARKER, PARENT_MARKER
from orchestune.models import IssueRecord
from orchestune.provisioning.cli import main as provision_main
from orchestune.provisioning.connector_plan import (
    ConnectorApprovalOptions,
    ConnectorObservationSnapshot,
)
from orchestune.provisioning.connector_reconcile import (
    ConnectorReconcileObservation,
    ParentSnapshot,
    load_connector_plan_from_dict,
    observation_from_dict,
    reconcile_connector_provision,
)
from orchestune.provisioning.flow import build_connector_provision_preview
from tests.test_connector_provision_reconcile_verify import (
    _ORIGINAL_PROSE,
    _PARENT_NUMBER,
    _REPO,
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
