"""L2 pure verification and classification of connector-provisioned Issues."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from orchestune.issue_parsing import decomposition_plan_from_parent_body
from orchestune.models import IssueRecord
from orchestune.provisioning.connector_plan import ConnectorProvisionPlan
from orchestune.provisioning.connector_reconcile import (
    ConnectorReconcileObservation,
    ConnectorRelationshipOutcome,
    _check_parent_preconditions,
    _edge_key,
    _match_all_subtasks,
    _select_parent_action,
    _strip_plan_block,
    classify_relationship_gaps,
)
from orchestune.provisioning.plan_manifest import is_manifest_plan
from orchestune.provisioning.plan_restoration import restore_plan_from_parent


class _SnapshotReadForge:
    """In-memory read-only IssueForge adapter for reusing restore_plan_from_parent."""

    def __init__(
        self,
        parent: IssueRecord | None,
        children: Sequence[IssueRecord],
    ) -> None:
        self._issues: dict[int, IssueRecord] = {}
        if parent is not None:
            self._issues[parent.number] = parent
        for child in children:
            self._issues[child.number] = child

    def get_issue(self, number: int) -> IssueRecord | None:
        return self._issues.get(number)


@dataclass(frozen=True)
class ConnectorVerificationResult:
    """Final verification classification for a connector provisioning run."""

    repo: str
    classification: str  # "complete" | "degraded" | "incomplete"
    parent_issue_number: int | None
    parent_body_preserved: bool
    manifest_present: bool
    restored_subtask_ids: tuple[str, ...]
    restored_edge_count: int
    registered_subtask_numbers: dict[str, int]
    missing_subtasks: tuple[str, ...]
    missing_sub_issues: tuple[str, ...]
    missing_blocked_by: tuple[tuple[str, str], ...]
    unsupported_sub_issues: tuple[str, ...]
    unsupported_blocked_by: tuple[tuple[str, str], ...]
    failed_relationships: tuple[ConnectorRelationshipOutcome, ...]
    label_mismatches: tuple[str, ...]
    dependency_mismatches: tuple[str, ...]
    issues: tuple[str, ...]
    resume_point: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "classification": self.classification,
            "parent_issue_number": self.parent_issue_number,
            "parent_body_preserved": self.parent_body_preserved,
            "manifest_present": self.manifest_present,
            "restored_subtask_ids": list(self.restored_subtask_ids),
            "restored_edge_count": self.restored_edge_count,
            "registered_subtask_numbers": dict(self.registered_subtask_numbers),
            "missing_subtasks": list(self.missing_subtasks),
            "missing_sub_issues": list(self.missing_sub_issues),
            "missing_blocked_by": [
                {"subtask_id": sid, "depends_on": dep}
                for sid, dep in self.missing_blocked_by
            ],
            "unsupported_sub_issues": list(self.unsupported_sub_issues),
            "unsupported_blocked_by": [
                {"subtask_id": sid, "depends_on": dep}
                for sid, dep in self.unsupported_blocked_by
            ],
            "failed_relationships": [
                item.to_dict() for item in self.failed_relationships
            ],
            "label_mismatches": list(self.label_mismatches),
            "dependency_mismatches": list(self.dependency_mismatches),
            "issues": list(self.issues),
            "resume_point": self.resume_point,
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)


def _check_parent_body_preserved(
    plan: ConnectorProvisionPlan,
    obs: ConnectorReconcileObservation,
) -> bool:
    parent = obs.observed_parent
    if parent is None:
        return False
    expected_prose = _strip_plan_block(plan.parent.body).strip()
    if obs.expected_parent_snapshot is not None:
        expected_prose = _strip_plan_block(obs.expected_parent_snapshot.body).strip()
    if not expected_prose:
        return True
    return expected_prose in _strip_plan_block(parent.body)


def _check_labels(
    plan: ConnectorProvisionPlan,
    obs: ConnectorReconcileObservation,
    resolved: Mapping[str, int],
) -> tuple[str, ...]:
    by_num = {issue.number: issue for issue in obs.observed_children}
    mismatches: list[str] = []
    for subtask in plan.subtasks:
        num = resolved.get(subtask.subtask_id)
        if num is None or num not in by_num:
            continue
        if set(by_num[num].labels) != set(subtask.labels):
            mismatches.append(subtask.subtask_id)
    return tuple(mismatches)


def _verify_restoration(
    plan: ConnectorProvisionPlan,
    obs: ConnectorReconcileObservation,
    resolved: Mapping[str, int],
    template_path: str | Path | None,
) -> tuple[bool, tuple[str, ...], int, tuple[str, ...], list[str]]:
    parent = obs.observed_parent
    if parent is None:
        return False, (), 0, (), ["parent_missing"]
    parent_plan = decomposition_plan_from_parent_body(parent.body)
    if not isinstance(parent_plan, dict):
        return False, (), 0, (), ["manifest_missing"]
    try:
        manifest_ok = is_manifest_plan(parent_plan)
    except ValueError:
        return False, (), 0, (), ["manifest_invalid"]
    if not manifest_ok:
        return False, (), 0, (), ["manifest_not_v1"]

    forge = _SnapshotReadForge(parent, obs.observed_children)
    try:
        restored, _, _ = restore_plan_from_parent(
            forge,  # type: ignore[arg-type]
            parent.number,
            template_path=template_path,
        )
    except Exception as exc:  # noqa: BLE001 - boundary: classify restoration failure as incomplete
        return True, (), 0, (), [f"restoration_failed:{exc}"]

    restored_ids = tuple(str(entry["id"]) for entry in restored["subtasks"])
    expected_ids = {sub.subtask_id for sub in plan.subtasks}
    expected_edges = {(e.subtask_id, e.depends_on) for e in plan.dependency_edges}
    actual_edges = {
        (str(entry["id"]), str(dep))
        for entry in restored["subtasks"]
        for dep in entry.get("depends_on", ())
    }
    dep_mismatches: list[str] = []
    if set(restored_ids) != expected_ids:
        dep_mismatches.append("subtask_set_mismatch")
    for sid, dep in sorted(expected_edges ^ actual_edges):
        dep_mismatches.append(_edge_key(sid, dep))
    restore_issues: list[str] = []
    for entry in restored["subtasks"]:
        sid = str(entry["id"])
        expected_num = resolved.get(sid)
        if expected_num is not None and entry.get("issue_number") != expected_num:
            restore_issues.append("manifest_issue_number_mismatch")
            break
    return True, restored_ids, len(actual_edges), tuple(dep_mismatches), restore_issues


def _choose_resume_point(
    parent_present: bool,
    missing_subtasks: Sequence[str],
    missing_sub_issues: Sequence[str],
    missing_blocked_by: Sequence[tuple[str, str]],
    manifest_present: bool,
    issues: Sequence[str],
) -> str | None:
    if not parent_present:
        return "create_parent"
    for issue in issues:
        if issue.startswith("parent_mutation_pending:"):
            return issue.split(":", maxsplit=1)[1]
    if missing_subtasks:
        return f"create_subtask:{missing_subtasks[0]}"
    if missing_sub_issues:
        return f"link_sub_issue:{missing_sub_issues[0]}"
    if missing_blocked_by:
        sid, dep = missing_blocked_by[0]
        return f"link_blocked_by:{_edge_key(sid, dep)}"
    if not manifest_present or "manifest_issue_number_mismatch" in issues:
        return "sync_parent_plan"
    if issues:
        return issues[0]
    return None


def _collect_verify_issues(
    *,
    parent_present: bool,
    base_issues: Sequence[str],
    body_preserved: bool,
    label_mismatches: Sequence[str],
    dep_mismatches: Sequence[str],
    failed: Sequence[ConnectorRelationshipOutcome],
) -> list[str]:
    issues = list(dict.fromkeys(base_issues))
    if parent_present and not body_preserved:
        issues.append("parent_body_not_preserved")
    if label_mismatches:
        issues.append("label_mismatch")
    if dep_mismatches:
        issues.append("dependency_mismatch")
    if failed:
        issues.append("relationship_write_failed")
    return issues


def _pick_classification(
    parent_present: bool,
    missing_subtasks: Sequence[str],
    missing_subs: Sequence[str],
    missing_blks: Sequence[tuple[str, str]],
    unsup_subs: Sequence[str],
    unsup_blks: Sequence[tuple[str, str]],
    manifest_present: bool,
    all_issues: Sequence[str],
) -> tuple[str, str | None]:
    if all_issues or missing_subtasks or missing_subs or missing_blks:
        return (
            "incomplete",
            _choose_resume_point(
                parent_present,
                missing_subtasks,
                missing_subs,
                missing_blks,
                manifest_present,
                all_issues,
            ),
        )
    if unsup_subs or unsup_blks:
        return "degraded", None
    return "complete", None


def _evaluate_restore_and_issues(
    plan: ConnectorProvisionPlan,
    observation: ConnectorReconcileObservation,
    resolved: Mapping[str, int],
    match_issues: Sequence[str],
    failed: Sequence[ConnectorRelationshipOutcome],
    template_path: str | Path | None,
) -> tuple[
    bool, bool, tuple[str, ...], int, tuple[str, ...], tuple[str, ...], list[str]
]:
    body_ok = _check_parent_body_preserved(plan, observation)
    label_bad = _check_labels(plan, observation, resolved)
    manifest_ok, restored_ids, edge_count, dep_bad, restore_bad = _verify_restoration(
        plan, observation, resolved, template_path
    )
    parent_pending: list[str] = []
    if observation.observed_parent is not None:
        pending_action = _select_parent_action(plan, observation.observed_parent)
        if pending_action is not None:
            parent_pending.append(f"parent_mutation_pending:{pending_action.kind}")
    issues = _collect_verify_issues(
        parent_present=observation.observed_parent is not None,
        base_issues=[
            *_check_parent_preconditions(plan, observation),
            *parent_pending,
            *match_issues,
            *restore_bad,
        ],
        body_preserved=body_ok,
        label_mismatches=label_bad,
        dep_mismatches=dep_bad,
        failed=failed,
    )
    return body_ok, manifest_ok, restored_ids, edge_count, label_bad, dep_bad, issues


def verify_connector_provision(
    plan: ConnectorProvisionPlan,
    observation: ConnectorReconcileObservation,
    *,
    template_path: str | Path | None = None,
) -> ConnectorVerificationResult:
    """Verify final connector-provisioned state against the plan and restoration."""
    parent = observation.observed_parent
    parent_num = parent.number if parent is not None else plan.parent.issue_number
    resolved, _, missing_subtasks, match_issues = _match_all_subtasks(
        plan, observation, parent_num
    )
    missing_subs, missing_blks, unsup_subs, unsup_blks, failed = (
        classify_relationship_gaps(plan, observation, resolved)
    )
    body_ok, manifest_ok, restored_ids, edge_count, label_bad, dep_bad, issues = (
        _evaluate_restore_and_issues(
            plan, observation, resolved, match_issues, failed, template_path
        )
    )
    classification, resume = _pick_classification(
        parent is not None,
        missing_subtasks,
        missing_subs,
        missing_blks,
        unsup_subs,
        unsup_blks,
        manifest_ok,
        issues,
    )
    return ConnectorVerificationResult(
        repo=plan.repo,
        classification=classification,
        parent_issue_number=parent_num,
        parent_body_preserved=body_ok,
        manifest_present=manifest_ok,
        restored_subtask_ids=restored_ids,
        restored_edge_count=edge_count,
        registered_subtask_numbers=resolved,
        missing_subtasks=missing_subtasks,
        missing_sub_issues=missing_subs,
        missing_blocked_by=missing_blks,
        unsupported_sub_issues=unsup_subs,
        unsupported_blocked_by=unsup_blks,
        failed_relationships=failed,
        label_mismatches=label_bad,
        dependency_mismatches=dep_bad,
        issues=tuple(issues),
        resume_point=resume,
    )
