"""Pure parent snapshot and manifest-drift checks for connector reconciliation."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from orchestune.issue_parsing import (
    DECOMPOSITION_PLAN_BLOCK_PATTERN,
    decomposition_plan_from_parent_body,
    normalize_newlines,
)
from orchestune.labels import EPIC_LABEL
from orchestune.models import IssueRecord
from orchestune.provisioning.connector_plan import (
    ConnectorPlannedSubtask,
    ConnectorProvisionPlan,
)

_TITLE_PREFIX_RE = re.compile(r"^\[[A-Z]+\]\s+[^:]+:\s*")


def subtask_description_from_title(subtask: ConnectorPlannedSubtask) -> str:
    """Extract the subtask description by stripping the exact prefix for subtask_id."""
    exact_re = re.compile(rf"^\[[A-Z]+\]\s+{re.escape(subtask.subtask_id)}:\s*")
    if exact_re.match(subtask.title):
        return exact_re.sub("", subtask.title, count=1).strip()
    return _TITLE_PREFIX_RE.sub("", subtask.title, count=1).strip()


def strip_plan_block(body: str) -> str:
    """Return a parent body without its embedded decomposition-plan block."""
    norm = normalize_newlines(body)
    stripped = DECOMPOSITION_PLAN_BLOCK_PATTERN.sub("", norm)
    return re.sub(r"\n{3,}", "\n\n", stripped).strip()


def _manifest_matches_snapshot(cur: Mapping[str, Any], exp: Mapping[str, Any]) -> bool:
    ignored_top = {"parent_issue_number", "parent_issue_source", "subtasks"}
    if {k: v for k, v in cur.items() if k not in ignored_top} != {
        k: v for k, v in exp.items() if k not in ignored_top
    }:
        return False
    cur_subs = cur.get("subtasks")
    exp_subs = exp.get("subtasks")
    if not isinstance(cur_subs, list) or not isinstance(exp_subs, list):
        return False
    if len(cur_subs) != len(exp_subs):
        return False
    for cur_item, exp_item in zip(cur_subs, exp_subs, strict=True):
        if not isinstance(cur_item, Mapping) or not isinstance(exp_item, Mapping):
            return False
        cur_no_num = {k: v for k, v in cur_item.items() if k != "issue_number"}
        exp_no_num = {k: v for k, v in exp_item.items() if k != "issue_number"}
        if cur_no_num != exp_no_num:
            return False
        if "issue_number" in exp_item and cur_item.get("issue_number") != exp_item.get(
            "issue_number"
        ):
            return False
    return True


def _manifest_matches_planned(
    cur: Mapping[str, Any], plan: ConnectorProvisionPlan
) -> bool:
    cur_subs = cur.get("subtasks")
    if not isinstance(cur_subs, list) or len(cur_subs) != len(plan.subtasks):
        return False
    for cur_item, planned in zip(cur_subs, plan.subtasks, strict=True):
        if not isinstance(cur_item, Mapping):
            return False
        expected_entry = {
            "id": planned.subtask_id,
            "description": subtask_description_from_title(planned),
            "depends_on": list(planned.depends_on),
            "priority": planned.priority,
            "risk": planned.risk,
        }
        cur_no_num = {k: v for k, v in cur_item.items() if k != "issue_number"}
        if cur_no_num != expected_entry:
            return False
    return True


def manifest_changed_externally(
    parent_body: str, exp_body: str, plan: ConnectorProvisionPlan
) -> bool:
    """Return True when the embedded parent manifest has an unexpected edit."""
    exp_manifest = decomposition_plan_from_parent_body(exp_body)
    cur_manifest = decomposition_plan_from_parent_body(parent_body)
    if exp_manifest is None and cur_manifest is None:
        return False
    if cur_manifest is None:
        return True
    if exp_manifest is not None and _manifest_matches_snapshot(
        cur_manifest, exp_manifest
    ):
        return False
    return not _manifest_matches_planned(cur_manifest, plan)


def parent_changed_externally(
    parent: IssueRecord, exp: Any, plan: ConnectorProvisionPlan
) -> bool:
    """Return True when the live parent Issue drifted outside planned updates."""
    if parent.number != exp.number:
        return True
    if parent.state.strip().upper() != exp.state.strip().upper():
        return True
    allowed_titles = {exp.title}
    if plan.parent.needs_title_update:
        allowed_titles.add(plan.parent.title)
    if parent.title not in allowed_titles:
        return True
    allowed_bodies = {strip_plan_block(exp.body)}
    if plan.parent.needs_body_update:
        allowed_bodies.add(strip_plan_block(plan.parent.body))
    if strip_plan_block(parent.body) not in allowed_bodies:
        return True
    if manifest_changed_externally(parent.body, exp.body, plan):
        return True
    allowed_labels = {frozenset(exp.labels)}
    if plan.parent.needs_epic_label:
        allowed_labels.add(frozenset({*exp.labels, EPIC_LABEL}))
    return frozenset(parent.labels) not in allowed_labels
