"""Contract tests for connector reconcile, idempotent resume, and verify (#2531)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from orchestune.issue_parsing import (
    DECOMPOSITION_PLAN_MARKER,
    PARENT_MARKER,
    decomposition_plan_from_parent_body,
)
from orchestune.labels import EPIC_LABEL, StatusLabel
from orchestune.models import IssueRecord
from orchestune.provisioning.cli import main as provision_main
from orchestune.provisioning.connector_plan import (
    ConnectorApprovalOptions,
    ConnectorObservationSnapshot,
    ConnectorProvisionPlan,
)
from orchestune.provisioning.connector_reconcile import (
    ConnectorReconcileObservation,
    ConnectorRelationshipOutcome,
    ParentSnapshot,
    load_connector_plan_from_dict,
    observation_from_dict,
    reconcile_connector_provision,
)
from orchestune.provisioning.connector_verify import verify_connector_provision
from orchestune.provisioning.flow import build_connector_provision_preview
from orchestune.provisioning.plan_manifest import is_manifest_plan

_TEMPLATE = """# [FEAT] {{subtask_id}}: {{description}}

## Overview
{{overview}}

## Proposed Changes
{{proposed_changes}}

## Acceptance Criteria
{{acceptance_criteria}}

## Verification Plan
{{verification_plan}}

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

_REPO = "owner/repo"
_PARENT_NUMBER = 2508
_ORIGINAL_PROSE = "Existing parent description preserved verbatim."


def _serial_five_subtasks_yaml() -> str:
    lines: list[str] = []
    for idx in range(1, 6):
        dep = f"[step-{idx - 1}]" if idx > 1 else "[]"
        lines.append(
            f"  - id: step-{idx}\n"
            f"    description: Step {idx} task\n"
            f"    overview: Implement step {idx}\n"
            f"    proposed_changes: [Add step_{idx}.py]\n"
            f"    acceptance_criteria: [Step {idx} passes tests]\n"
            f"    verification_plan: [pytest test_step_{idx}.py]\n"
            f"    footprint: [src/step_{idx}.py]\n"
            f"    symbols: [step_{idx}.run]\n"
            f"    depends_on: {dep}\n"
            f"    priority: medium"
        )
    return "\n".join(lines)


def _setup_serial_five_plan(
    tmp_path: Path,
) -> tuple[Path, Path, ConnectorProvisionPlan, IssueRecord]:
    template = tmp_path / ".github" / "issue_template.md"
    template.parent.mkdir(parents=True, exist_ok=True)
    template.write_text(_TEMPLATE, encoding="utf-8")

    plan_path = tmp_path / "decomposition_plan.md"
    plan_path.write_text(
        "---\n"
        "title: Serial Five Fixture\n"
        f"parent_issue_number: {_PARENT_NUMBER}\n"
        "parent_issue_source: adopted\n"
        "subtasks:\n"
        f"{_serial_five_subtasks_yaml()}\n"
        "---\n\n# Plan\n",
        encoding="utf-8",
    )

    parent = IssueRecord(
        number=_PARENT_NUMBER,
        title="[EPIC] Serial Five Fixture",
        body=f"{_ORIGINAL_PROSE}\n\n{PARENT_MARKER}",
        labels=(EPIC_LABEL,),
        created_at="2026-12-17T00:00:00Z",
    )
    obs = ConnectorObservationSnapshot(
        observed_repo=_REPO,
        observed_parent=parent,
        observation_complete=True,
    )
    preview = build_connector_provision_preview(
        plan_path,
        repo=_REPO,
        template_path=template,
        repo_root=tmp_path,
        parent_issue=_PARENT_NUMBER,
        observation=obs,
        approval=ConnectorApprovalOptions(approved=False),
    )
    approved = build_connector_provision_preview(
        plan_path,
        repo=_REPO,
        template_path=template,
        repo_root=tmp_path,
        parent_issue=_PARENT_NUMBER,
        observation=obs,
        approval=ConnectorApprovalOptions(
            approved=True, expected_digest=preview.approval_digest
        ),
    )
    assert approved.status == "ready"
    return plan_path, template, approved, parent


@dataclass
class _FakeConnectorHost:
    parent: IssueRecord
    next_number: int = 3001
    children: dict[int, IssueRecord] = field(default_factory=dict)
    sub_issues: list[int] = field(default_factory=list)
    blocked_by: list[tuple[int, int]] = field(default_factory=list)
    created_count: int = 0
    drop_response_on_create_index: int | None = None
    unsupported_caps: set[str] = field(default_factory=set)
    failed_links: dict[tuple[str, str], str] = field(default_factory=dict)
    outcomes: list[ConnectorRelationshipOutcome] = field(default_factory=list)

    def observe(
        self,
        *,
        expected_snapshot: ParentSnapshot | None = None,
        available_capabilities: tuple[str, ...] | None = None,
    ) -> ConnectorReconcileObservation:
        return ConnectorReconcileObservation(
            observed_repo=_REPO,
            observation_complete=True,
            observed_parent=self.parent,
            observed_children=tuple(self.children.values()),
            sub_issue_numbers=tuple(self.sub_issues),
            blocked_by_edges=tuple(self.blocked_by),
            available_capabilities=available_capabilities,
            relationship_outcomes=tuple(self.outcomes),
            expected_parent_snapshot=expected_snapshot,
        )

    def execute_action(self, action) -> bool:
        if action.kind == "create_subtask":
            num = self.next_number
            self.next_number += 1
            self.created_count += 1
            self.children[num] = IssueRecord(
                number=num,
                title=action.title,
                body=action.body,
                labels=action.labels,
                created_at="2026-12-17T00:01:00Z",
                parent={"number": self.parent.number},
            )
            if self.drop_response_on_create_index == self.created_count:
                self.drop_response_on_create_index = None
                return False  # simulate lost response after remote write
            return True
        if action.kind == "link_sub_issue":
            key = ("sub_issue", action.target)
            if "sub_issue:write" in self.unsupported_caps:
                self._record_outcome("sub_issue", action.target, "unsupported")
                return True
            if key in self.failed_links:
                self._record_outcome(
                    "sub_issue", action.target, "failed", self.failed_links[key]
                )
                return False
            self.sub_issues.append(action.issue_number)
            self._record_outcome("sub_issue", action.target, "linked")
            return True
        if action.kind == "link_blocked_by":
            key = ("blocked_by", action.target)
            if "blocked_by:write" in self.unsupported_caps:
                self._record_outcome("blocked_by", action.target, "unsupported")
                return True
            if key in self.failed_links:
                self._record_outcome(
                    "blocked_by", action.target, "failed", self.failed_links[key]
                )
                return False
            self.blocked_by.append(
                (action.issue_number, action.dependency_issue_number)
            )
            self._record_outcome("blocked_by", action.target, "linked")
            return True
        if action.kind == "sync_parent_plan":
            self.parent = IssueRecord(
                number=self.parent.number,
                title=self.parent.title,
                body=action.body,
                labels=self.parent.labels,
                created_at=self.parent.created_at,
            )
            return True
        raise AssertionError(f"unexpected action kind: {action.kind}")

    def _record_outcome(
        self, kind: str, target: str, status: str, reason: str = ""
    ) -> None:
        self.outcomes = [
            o for o in self.outcomes if not (o.kind == kind and o.target == target)
        ]
        self.outcomes.append(ConnectorRelationshipOutcome(kind, target, status, reason))


def _run_reconcile_loop(
    plan: ConnectorProvisionPlan,
    host: _FakeConnectorHost,
    *,
    expected_snapshot: ParentSnapshot | None = None,
    available_capabilities: tuple[str, ...] | None = None,
    max_steps: int = 30,
):
    for _ in range(max_steps):
        res = reconcile_connector_provision(
            plan,
            host.observe(
                expected_snapshot=expected_snapshot,
                available_capabilities=available_capabilities,
            ),
        )
        if res.status in ("complete", "stopped"):
            return res
        assert res.next_action is not None
        ok = host.execute_action(res.next_action)
        if not ok:
            return res
    raise AssertionError("reconcile loop exceeded max_steps")


def test_serial_five_fixture_complete_and_restorable(tmp_path: Path) -> None:
    _, template, plan, parent = _setup_serial_five_plan(tmp_path)
    snapshot = ParentSnapshot.from_issue(parent)
    host = _FakeConnectorHost(parent=parent)

    final_res = _run_reconcile_loop(plan, host, expected_snapshot=snapshot)
    assert final_res.status == "complete"
    assert len(host.children) == 5
    assert host.created_count == 5

    # First subtask queued, remaining 4 blocked
    by_sid = final_res.resolved_subtask_numbers
    assert StatusLabel.QUEUED in host.children[by_sid["step-1"]].labels
    for idx in range(2, 6):
        assert StatusLabel.BLOCKED in host.children[by_sid[f"step-{idx}"]].labels

    # Parent body preserved and manifest-v1 embedded
    assert _ORIGINAL_PROSE in host.parent.body
    embedded = decomposition_plan_from_parent_body(host.parent.body)
    assert isinstance(embedded, dict)
    assert is_manifest_plan(embedded)

    verify = verify_connector_provision(
        plan,
        host.observe(expected_snapshot=snapshot),
        template_path=template,
    )
    assert verify.classification == "complete"
    assert verify.parent_body_preserved is True
    assert verify.manifest_present is True
    assert verify.restored_subtask_ids == (
        "step-1",
        "step-2",
        "step-3",
        "step-4",
        "step-5",
    )
    assert verify.restored_edge_count == 4
    assert verify.resume_point is None


def test_resume_after_lost_response_on_second_child_creates_zero_duplicates(
    tmp_path: Path,
) -> None:
    _, template, plan, parent = _setup_serial_five_plan(tmp_path)
    plan_json = json.loads(plan.to_json())
    reloaded_plan = load_connector_plan_from_dict(plan_json)
    host = _FakeConnectorHost(parent=parent, drop_response_on_create_index=2)

    # First run stops when 2nd create succeeds remotely but response is lost
    interrupted = _run_reconcile_loop(reloaded_plan, host)
    assert interrupted.next_action is not None
    assert interrupted.next_action.target == "step-2"
    assert len(host.children) == 2

    # Resume with NO local progress state — only the same plan JSON + fresh observation
    resumed = _run_reconcile_loop(load_connector_plan_from_dict(plan_json), host)
    assert resumed.status == "complete"
    assert len(host.children) == 5
    assert host.created_count == 5  # zero duplicates!

    # Re-sending the exact same plan again is a complete no-op
    replay = reconcile_connector_provision(
        load_connector_plan_from_dict(plan_json), host.observe()
    )
    assert replay.status == "complete"
    assert replay.next_action is None
    assert len(host.children) == 5

    verify = verify_connector_provision(
        reloaded_plan, host.observe(), template_path=template
    )
    assert verify.classification == "complete"


@pytest.mark.parametrize(
    ("unsupported_caps", "expect_sub_unsup", "expect_blk_unsup"),
    [
        ({"sub_issue:write"}, 5, 0),
        ({"blocked_by:write"}, 0, 4),
        ({"sub_issue:write", "blocked_by:write"}, 5, 4),
    ],
)
def test_structural_native_relationship_degradation(
    tmp_path: Path,
    unsupported_caps: set[str],
    expect_sub_unsup: int,
    expect_blk_unsup: int,
) -> None:
    _, template, plan, parent = _setup_serial_five_plan(tmp_path)
    host = _FakeConnectorHost(parent=parent, unsupported_caps=unsupported_caps)
    caps = tuple(
        c
        for c in (
            "issue:read",
            "issue:write",
            "label:write",
            "sub_issue:write",
            "blocked_by:write",
        )
        if c not in unsupported_caps
    )

    final_res = _run_reconcile_loop(plan, host, available_capabilities=caps)
    assert final_res.status == "complete"
    verify = verify_connector_provision(
        plan,
        host.observe(available_capabilities=caps),
        template_path=template,
    )
    assert verify.classification == "degraded"
    assert len(verify.unsupported_sub_issues) == expect_sub_unsup
    assert len(verify.unsupported_blocked_by) == expect_blk_unsup
    assert verify.missing_sub_issues == ()
    assert verify.missing_blocked_by == ()
    assert verify.restored_edge_count == 4


def test_transient_relationship_failure_is_incomplete_not_degraded(
    tmp_path: Path,
) -> None:
    _, template, plan, parent = _setup_serial_five_plan(tmp_path)
    host = _FakeConnectorHost(
        parent=parent,
        failed_links={("blocked_by", "step-2<-step-1"): "HTTP 502 Bad Gateway"},
    )

    _run_reconcile_loop(plan, host)
    verify = verify_connector_provision(
        plan,
        host.observe(
            available_capabilities=(
                "issue:read",
                "issue:write",
                "label:write",
                "sub_issue:write",
                "blocked_by:write",
            )
        ),
        template_path=template,
    )
    assert verify.classification == "incomplete"
    assert len(verify.registered_subtask_numbers) == 5
    assert ("step-2", "step-1") in verify.missing_blocked_by
    assert verify.unsupported_blocked_by == ()
    assert len(verify.failed_relationships) == 1
    assert verify.resume_point == "link_blocked_by:step-2<-step-1"


def test_strict_matching_stops_without_mutation(tmp_path: Path) -> None:
    _, _, plan, parent = _setup_serial_five_plan(tmp_path)
    step1 = plan.subtasks[0]
    snapshot = ParentSnapshot.from_issue(parent)

    # 1. Duplicate matches
    dup_a = IssueRecord(
        4001,
        step1.title,
        step1.body,
        step1.labels,
        "",
        parent={"number": _PARENT_NUMBER},
    )
    dup_b = IssueRecord(
        4002,
        step1.title,
        step1.body,
        step1.labels,
        "",
        parent={"number": _PARENT_NUMBER},
    )
    res_dup = reconcile_connector_provision(
        plan,
        ConnectorReconcileObservation(
            observed_repo=_REPO,
            observed_parent=parent,
            observed_children=(dup_a, dup_b),
        ),
    )
    assert res_dup.status == "stopped"
    assert res_dup.next_action is None
    assert "duplicate_subtask_matches:step-1" in res_dup.stop_reasons

    # 2. Content mismatch
    bad_body = IssueRecord(
        4003,
        step1.title,
        step1.body + "\nextra edit",
        step1.labels,
        "",
        parent={"number": _PARENT_NUMBER},
    )
    res_content = reconcile_connector_provision(
        plan,
        ConnectorReconcileObservation(
            observed_repo=_REPO,
            observed_parent=parent,
            observed_children=(bad_body,),
        ),
    )
    assert res_content.status == "stopped"
    assert "subtask_content_mismatch:step-1" in res_content.stop_reasons

    # 3. Different parent
    other_parent = IssueRecord(
        4004, step1.title, step1.body, step1.labels, "", parent={"number": 9999}
    )
    res_parent = reconcile_connector_provision(
        plan,
        ConnectorReconcileObservation(
            observed_repo=_REPO,
            observed_parent=parent,
            observed_children=(other_parent,),
        ),
    )
    assert res_parent.status == "stopped"
    assert "subtask_parent_mismatch:step-1" in res_parent.stop_reasons

    # 4. External parent modification after approval
    edited_parent = IssueRecord(
        parent.number,
        parent.title,
        f"Externally rewritten prose.\n\n{PARENT_MARKER}",
        parent.labels,
        parent.created_at,
    )
    res_ext = reconcile_connector_provision(
        plan,
        ConnectorReconcileObservation(
            observed_repo=_REPO,
            observed_parent=edited_parent,
            expected_parent_snapshot=snapshot,
        ),
    )
    assert res_ext.status == "stopped"
    assert "parent_externally_modified" in res_ext.stop_reasons


def test_cli_reconcile_and_verify_json_outputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, template, plan, parent = _setup_serial_five_plan(tmp_path)
    plan_json_path = tmp_path / "plan.json"
    plan_json_path.write_text(plan.to_json(), encoding="utf-8")

    obs_path = tmp_path / "obs.json"
    obs_path.write_text(
        json.dumps(
            {
                "observed_repo": _REPO,
                "observation_complete": True,
                "observed_parent": {
                    "number": parent.number,
                    "title": parent.title,
                    "body": parent.body,
                    "labels": list(parent.labels),
                },
                "observed_children": [],
                "sub_issue_numbers": [],
                "blocked_by_edges": [],
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc:
        provision_main(
            [
                "--connector-reconcile-json",
                "--plan-json",
                str(plan_json_path),
                "--observation-json",
                str(obs_path),
            ]
        )
    assert exc.value.code == 0
    rec_payload = json.loads(capsys.readouterr().out)
    assert rec_payload["status"] == "ready"
    assert rec_payload["next_action"]["kind"] == "create_subtask"
    assert rec_payload["next_action"]["target"] == "step-1"

    with pytest.raises(SystemExit) as verify_exc:
        provision_main(
            [
                "--connector-verify-json",
                "--plan-json",
                str(plan_json_path),
                "--observation-json",
                str(obs_path),
                "--template",
                str(template),
            ]
        )
    assert verify_exc.value.code == 1
    verify_payload = json.loads(capsys.readouterr().out)
    assert verify_payload["classification"] == "incomplete"
    assert verify_payload["resume_point"] == "create_subtask:step-1"


def test_unapproved_or_blocked_plan_is_rejected_before_actions(tmp_path: Path) -> None:
    plan_path, template, _, parent = _setup_serial_five_plan(tmp_path)
    obs = ConnectorObservationSnapshot(
        observed_repo=_REPO,
        observed_parent=parent,
        observation_complete=True,
    )
    unapproved = build_connector_provision_preview(
        plan_path,
        repo=_REPO,
        template_path=template,
        repo_root=tmp_path,
        parent_issue=_PARENT_NUMBER,
        observation=obs,
        approval=ConnectorApprovalOptions(approved=False),
    )
    assert unapproved.status == "blocked"
    res = reconcile_connector_provision(
        unapproved,
        ConnectorReconcileObservation(observed_repo=_REPO, observed_parent=parent),
    )
    assert res.status == "stopped"
    assert res.next_action is None
    assert "plan_not_approved" in res.stop_reasons
    assert "plan_blocked" in res.stop_reasons
    assert "approval_required" in res.stop_reasons


def test_normalize_and_epic_label_parent_with_snapshot_reaches_complete(
    tmp_path: Path,
) -> None:
    plan_path, template, _, _ = _setup_serial_five_plan(tmp_path)
    raw_parent = IssueRecord(
        number=_PARENT_NUMBER,
        title="Serial Five Fixture",
        body=_ORIGINAL_PROSE,
        labels=(),
        created_at="2026-12-17T00:00:00Z",
    )
    snapshot = ParentSnapshot.from_issue(raw_parent)
    obs = ConnectorObservationSnapshot(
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
        observation=obs,
        approval=ConnectorApprovalOptions(approved=False),
    )
    approved = build_connector_provision_preview(
        plan_path,
        repo=_REPO,
        template_path=template,
        repo_root=tmp_path,
        parent_issue=_PARENT_NUMBER,
        observation=obs,
        approval=ConnectorApprovalOptions(
            approved=True, expected_digest=preview.approval_digest
        ),
    )
    assert approved.parent.needs_title_update is True
    assert approved.parent.needs_body_update is True
    assert approved.parent.needs_epic_label is True

    @dataclass
    class _NormHost(_FakeConnectorHost):
        def execute_action(self, action) -> bool:
            if action.kind == "normalize_parent":
                self.parent = IssueRecord(
                    number=self.parent.number,
                    title=action.title,
                    body=action.body,
                    labels=self.parent.labels,
                    created_at=self.parent.created_at,
                )
                return True
            if action.kind == "add_parent_label":
                self.parent = IssueRecord(
                    number=self.parent.number,
                    title=self.parent.title,
                    body=self.parent.body,
                    labels=tuple(dict.fromkeys([*self.parent.labels, *action.labels])),
                    created_at=self.parent.created_at,
                )
                return True
            return super().execute_action(action)

    host = _NormHost(parent=raw_parent)
    final_res = _run_reconcile_loop(approved, host, expected_snapshot=snapshot)
    assert final_res.status == "complete"
    assert final_res.next_action is None
    verify = verify_connector_provision(
        approved,
        host.observe(expected_snapshot=snapshot),
        template_path=template,
    )
    assert verify.classification == "complete"
    assert verify.parent_body_preserved is True


def test_verify_ignores_replaced_previous_manifest_block(tmp_path: Path) -> None:
    plan_path, template, _, _ = _setup_serial_five_plan(tmp_path)
    old_manifest = (
        f"{_ORIGINAL_PROSE}\n\n{PARENT_MARKER}\n\n"
        f"{DECOMPOSITION_PLAN_MARKER}\n"
        "```yaml\nplan_format: manifest-v1\ntitle: Serial Five Fixture\nsubtasks: []\n```\n"
        "Trailing parent suffix preserved."
    )
    parent = IssueRecord(
        number=_PARENT_NUMBER,
        title="[EPIC] Serial Five Fixture",
        body=old_manifest,
        labels=(EPIC_LABEL,),
        created_at="2026-12-17T00:00:00Z",
    )
    snapshot = ParentSnapshot.from_issue(parent)
    obs = ConnectorObservationSnapshot(
        observed_repo=_REPO,
        observed_parent=parent,
        observation_complete=True,
    )
    preview = build_connector_provision_preview(
        plan_path,
        repo=_REPO,
        template_path=template,
        repo_root=tmp_path,
        parent_issue=_PARENT_NUMBER,
        observation=obs,
        approval=ConnectorApprovalOptions(approved=False),
    )
    approved = build_connector_provision_preview(
        plan_path,
        repo=_REPO,
        template_path=template,
        repo_root=tmp_path,
        parent_issue=_PARENT_NUMBER,
        observation=obs,
        approval=ConnectorApprovalOptions(
            approved=True, expected_digest=preview.approval_digest
        ),
    )
    host = _FakeConnectorHost(parent=parent)
    final_res = _run_reconcile_loop(approved, host, expected_snapshot=snapshot)
    assert final_res.status == "complete"
    verify = verify_connector_provision(
        approved,
        host.observe(expected_snapshot=snapshot),
        template_path=template,
    )
    assert verify.classification == "complete"
    assert verify.parent_body_preserved is True


def test_external_edit_to_suffix_after_manifest_is_detected(tmp_path: Path) -> None:
    plan_path, template, _, _ = _setup_serial_five_plan(tmp_path)
    parent = IssueRecord(
        number=_PARENT_NUMBER,
        title="[EPIC] Serial Five Fixture",
        body=(
            f"{_ORIGINAL_PROSE}\n\n{PARENT_MARKER}\n\n"
            f"{DECOMPOSITION_PLAN_MARKER}\n"
            "```yaml\nplan_format: manifest-v1\ntitle: Serial Five Fixture\nsubtasks: []\n```\n\n"
            "Original trailing note."
        ),
        labels=(EPIC_LABEL,),
        created_at="2026-12-17T00:00:00Z",
    )
    snapshot = ParentSnapshot.from_issue(parent)
    obs = ConnectorObservationSnapshot(
        observed_repo=_REPO,
        observed_parent=parent,
        observation_complete=True,
    )
    preview = build_connector_provision_preview(
        plan_path,
        repo=_REPO,
        template_path=template,
        repo_root=tmp_path,
        parent_issue=_PARENT_NUMBER,
        observation=obs,
        approval=ConnectorApprovalOptions(approved=False),
    )
    approved = build_connector_provision_preview(
        plan_path,
        repo=_REPO,
        template_path=template,
        repo_root=tmp_path,
        parent_issue=_PARENT_NUMBER,
        observation=obs,
        approval=ConnectorApprovalOptions(
            approved=True, expected_digest=preview.approval_digest
        ),
    )
    tampered = IssueRecord(
        number=parent.number,
        title=parent.title,
        body=parent.body.replace("Original trailing note.", "Edited trailing note."),
        labels=parent.labels,
        created_at=parent.created_at,
    )
    res = reconcile_connector_provision(
        approved,
        ConnectorReconcileObservation(
            observed_repo=_REPO,
            observed_parent=tampered,
            expected_parent_snapshot=snapshot,
        ),
    )
    assert res.status == "stopped"
    assert "parent_externally_modified" in res.stop_reasons


def test_verify_flags_numberless_manifest_as_incomplete_sync(tmp_path: Path) -> None:
    _, template, plan, parent = _setup_serial_five_plan(tmp_path)
    host = _FakeConnectorHost(parent=parent)
    final_res = _run_reconcile_loop(plan, host)
    assert final_res.status == "complete"

    numberless_entries = "\n".join(
        f"  - id: step-{i}\n    depends_on: [{'step-' + str(i - 1) if i > 1 else ''}]"
        for i in range(1, 6)
    )
    host.parent = IssueRecord(
        number=parent.number,
        title=parent.title,
        body=(
            f"{_ORIGINAL_PROSE}\n\n{PARENT_MARKER}\n\n"
            f"{DECOMPOSITION_PLAN_MARKER}\n"
            f"```yaml\nplan_format: manifest-v1\ntitle: Serial Five Fixture\nsubtasks:\n{numberless_entries}\n```\n"
        ),
        labels=parent.labels,
        created_at=parent.created_at,
    )
    verify = verify_connector_provision(plan, host.observe(), template_path=template)
    assert verify.classification == "incomplete"
    assert "manifest_issue_number_mismatch" in verify.issues
    assert verify.resume_point == "sync_parent_plan"


def test_derived_parent_backfills_parent_issue_number_into_child_bodies(
    tmp_path: Path,
) -> None:
    template = tmp_path / ".github" / "issue_template.md"
    template.parent.mkdir(parents=True, exist_ok=True)
    template.write_text(_TEMPLATE, encoding="utf-8")
    plan_path = tmp_path / "decomposition_plan.md"
    plan_path.write_text(
        "---\n"
        "title: Derived Parent Fixture\n"
        "subtasks:\n"
        f"{_serial_five_subtasks_yaml()}\n"
        "---\n\n# Plan\n",
        encoding="utf-8",
    )
    obs = ConnectorObservationSnapshot(observed_repo=_REPO, observation_complete=True)
    preview = build_connector_provision_preview(
        plan_path,
        repo=_REPO,
        template_path=template,
        repo_root=tmp_path,
        observation=obs,
        approval=ConnectorApprovalOptions(approved=False),
    )
    approved = build_connector_provision_preview(
        plan_path,
        repo=_REPO,
        template_path=template,
        repo_root=tmp_path,
        observation=obs,
        approval=ConnectorApprovalOptions(
            approved=True, expected_digest=preview.approval_digest
        ),
    )
    assert approved.parent.operation == "create"
    assert "parent_issue_number: null" in approved.subtasks[0].body

    created_parent = IssueRecord(
        number=5000,
        title=approved.parent.title,
        body=approved.parent.body,
        labels=approved.parent.labels,
        created_at="2026-12-17T00:00:00Z",
    )
    host = _FakeConnectorHost(
        parent=created_parent, next_number=5001, unsupported_caps={"sub_issue:write"}
    )
    final_res = _run_reconcile_loop(
        approved,
        host,
        available_capabilities=(
            "issue:read",
            "issue:write",
            "label:write",
            "blocked_by:write",
        ),
    )
    assert final_res.status == "complete"
    for child in host.children.values():
        assert "parent_issue_number: 5000" in child.body


def test_verify_flags_pending_parent_epic_label_as_incomplete(tmp_path: Path) -> None:
    plan_path, template, _, _ = _setup_serial_five_plan(tmp_path)
    raw_parent = IssueRecord(
        number=_PARENT_NUMBER,
        title="[EPIC] Serial Five Fixture",
        body=f"{_ORIGINAL_PROSE}\n\n{PARENT_MARKER}",
        labels=(),
        created_at="2026-12-17T00:00:00Z",
    )
    snapshot = ParentSnapshot.from_issue(raw_parent)
    obs = ConnectorObservationSnapshot(
        observed_repo=_REPO, observed_parent=raw_parent, observation_complete=True
    )
    preview = build_connector_provision_preview(
        plan_path,
        repo=_REPO,
        template_path=template,
        repo_root=tmp_path,
        parent_issue=_PARENT_NUMBER,
        observation=obs,
        approval=ConnectorApprovalOptions(approved=False),
    )
    approved = build_connector_provision_preview(
        plan_path,
        repo=_REPO,
        template_path=template,
        repo_root=tmp_path,
        parent_issue=_PARENT_NUMBER,
        observation=obs,
        approval=ConnectorApprovalOptions(
            approved=True, expected_digest=preview.approval_digest
        ),
    )
    assert approved.parent.needs_epic_label is True

    # Build a host with all children/links/manifest present, but EPIC label still missing
    host = _FakeConnectorHost(
        parent=IssueRecord(
            number=raw_parent.number,
            title=raw_parent.title,
            body=raw_parent.body,
            labels=(EPIC_LABEL,),
            created_at=raw_parent.created_at,
        )
    )
    final_res = _run_reconcile_loop(approved, host, expected_snapshot=snapshot)
    assert final_res.status == "complete"
    host.parent = IssueRecord(
        number=host.parent.number,
        title=host.parent.title,
        body=host.parent.body,
        labels=(),  # remove EPIC label to simulate unapplied add_parent_label
        created_at=host.parent.created_at,
    )
    verify = verify_connector_provision(
        approved, host.observe(expected_snapshot=snapshot), template_path=template
    )
    assert verify.classification == "incomplete"
    assert "parent_mutation_pending:add_parent_label" in verify.issues
    assert verify.resume_point == "add_parent_label"


def test_missing_previously_registered_child_stops_without_recreate(
    tmp_path: Path,
) -> None:
    plan_path, template, _, parent = _setup_serial_five_plan(tmp_path)
    existing_step1 = IssueRecord(
        number=3001,
        title="[FEAT] step-1: Step 1 task",
        body="placeholder",
        labels=(StatusLabel.QUEUED,),
        created_at="2026-12-17T00:00:00Z",
        parent={"number": _PARENT_NUMBER},
    )
    obs = ConnectorObservationSnapshot(
        observed_repo=_REPO,
        observed_parent=parent,
        observed_children=(existing_step1,),
        observation_complete=True,
    )
    # Use a plan where step-1 already records issue_number=3001
    plan_json = json.loads(
        build_connector_provision_preview(
            plan_path,
            repo=_REPO,
            template_path=template,
            repo_root=tmp_path,
            parent_issue=_PARENT_NUMBER,
            observation=obs,
            approval=ConnectorApprovalOptions(approved=True),
        ).to_json()
    )
    plan_json["subtasks"][0]["issue_number"] = 3001
    plan_with_id = load_connector_plan_from_dict(plan_json)

    # Latest observation is missing #3001 (e.g. deleted or transferred)
    res = reconcile_connector_provision(
        plan_with_id,
        ConnectorReconcileObservation(
            observed_repo=_REPO,
            observed_parent=parent,
            observed_children=(),
        ),
    )
    assert res.status == "stopped"
    assert res.next_action is None
    assert "subtask_missing:step-1" in res.stop_reasons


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
