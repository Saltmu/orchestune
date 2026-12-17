"""L2 pure strict matching, idempotent resume, and next-action planning for connectors."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from orchestune.issue_parsing import (
    PARENT_MARKER,
    backfill_parent_issue_number,
    effective_parent_number,
    embed_decomposition_plan_in_parent_body,
    normalize_newlines,
)
from orchestune.labels import EPIC_LABEL
from orchestune.models import IssueRecord
from orchestune.provisioning.connector_parent_guard import (
    parent_changed_externally as _parent_changed_externally,
)
from orchestune.provisioning.connector_parent_guard import (
    strip_plan_block as _strip_plan_block,
)
from orchestune.provisioning.connector_parent_guard import (
    subtask_description_from_title as _subtask_description_from_title,
)
from orchestune.provisioning.connector_plan import (
    REQUIRED_CONNECTOR_CAPABILITIES,
    ConnectorDependencyEdge,
    ConnectorPlannedParent,
    ConnectorPlannedSubtask,
    ConnectorProvisionOperation,
    ConnectorProvisionPlan,
    compute_connector_approval_digest,
)
from orchestune.provisioning.plan import parent_only_subtask_ids
from orchestune.provisioning.plan_manifest import project_plan_manifest
from orchestune.provisioning.rendering import _subtask_id_from_body

SUB_ISSUE_WRITE_CAPABILITY = "sub_issue:write"
BLOCKED_BY_WRITE_CAPABILITY = "blocked_by:write"


@dataclass(frozen=True)
class ParentSnapshot:
    """Captured parent Issue state used to detect external edits after approval."""

    number: int
    title: str
    body: str
    labels: tuple[str, ...]
    state: str = "OPEN"

    @classmethod
    def from_issue(cls, issue: IssueRecord) -> ParentSnapshot:
        return cls(
            number=issue.number,
            title=issue.title,
            body=normalize_newlines(issue.body),
            labels=tuple(issue.labels),
            state=issue.state,
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ParentSnapshot:
        return cls(
            number=int(data["number"]),
            title=str(data["title"]),
            body=normalize_newlines(str(data["body"])),
            labels=tuple(str(item) for item in data.get("labels", ())),
            state=str(data.get("state", "OPEN")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "number": self.number,
            "title": self.title,
            "body": self.body,
            "labels": list(self.labels),
            "state": self.state,
        }


@dataclass(frozen=True)
class ConnectorRelationshipOutcome:
    """Outcome of attempting one native relationship write via a host connector."""

    kind: str  # "sub_issue" | "blocked_by"
    target: str  # subtask_id or "subtask_id<-dep_id"
    status: str  # "linked" | "unsupported" | "failed"
    reason: str = ""

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ConnectorRelationshipOutcome:
        return cls(
            kind=str(data["kind"]),
            target=str(data["target"]),
            status=str(data["status"]),
            reason=str(data.get("reason", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "target": self.target,
            "status": self.status,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ConnectorReconcileObservation:
    """Latest read-only GitHub state supplied by a host connector."""

    observed_repo: str | None = None
    observation_complete: bool = True
    observed_parent: IssueRecord | None = None
    observed_children: tuple[IssueRecord, ...] = ()
    parent_observed: bool = True
    children_observed: bool = True
    sub_issue_numbers: tuple[int, ...] | None = None
    blocked_by_edges: tuple[tuple[int, int], ...] | None = None
    available_capabilities: tuple[str, ...] | None = None
    relationship_outcomes: tuple[ConnectorRelationshipOutcome, ...] = ()
    expected_parent_snapshot: ParentSnapshot | None = None
    plan_frontmatter: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class ConnectorNextAction:
    """Single deterministic write action for the host connector to perform next."""

    kind: str
    target: str
    issue_number: int | None = None
    title: str | None = None
    body: str | None = None
    labels: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()
    parent_issue_number: int | None = None
    dependency_issue_number: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "target": self.target,
            "issue_number": self.issue_number,
            "title": self.title,
            "body": self.body,
            "labels": list(self.labels),
            "depends_on": list(self.depends_on),
            "parent_issue_number": self.parent_issue_number,
            "dependency_issue_number": self.dependency_issue_number,
        }


@dataclass(frozen=True)
class ConnectorReconcileResult:
    """Result of reconciling a connector provision plan against live observations."""

    repo: str
    status: str  # "ready" | "complete" | "stopped"
    next_action: ConnectorNextAction | None
    parent_issue_number: int | None
    resolved_subtask_numbers: dict[str, int]
    reused_subtasks: tuple[str, ...]
    missing_subtasks: tuple[str, ...]
    missing_sub_issues: tuple[str, ...]
    missing_blocked_by: tuple[tuple[str, str], ...]
    unsupported_sub_issues: tuple[str, ...]
    unsupported_blocked_by: tuple[tuple[str, str], ...]
    failed_relationships: tuple[ConnectorRelationshipOutcome, ...]
    stop_reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "status": self.status,
            "next_action": (
                self.next_action.to_dict() if self.next_action is not None else None
            ),
            "parent_issue_number": self.parent_issue_number,
            "resolved_subtask_numbers": dict(self.resolved_subtask_numbers),
            "reused_subtasks": list(self.reused_subtasks),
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
            "stop_reasons": list(self.stop_reasons),
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)


def issue_record_from_dict(data: Mapping[str, Any]) -> IssueRecord:
    """Deserialize an IssueRecord from JSON observation data."""
    parent_raw = data.get("parent")
    parent = dict(parent_raw) if isinstance(parent_raw, Mapping) else None
    blocked_raw = data.get("blocked_by", ())
    return IssueRecord(
        number=int(data["number"]),
        title=str(data["title"]),
        body=str(data.get("body", "")),
        labels=tuple(str(item) for item in data.get("labels", ())),
        created_at=str(data.get("created_at", "")),
        state=str(data.get("state", "OPEN")),
        parent=parent,
        blocked_by=tuple(int(item) for item in blocked_raw),
    )


def _parse_observed_parent_and_children(
    data: Mapping[str, Any],
) -> tuple[IssueRecord | None, tuple[IssueRecord, ...], bool, bool]:
    parent_raw = data.get("observed_parent")
    parent_observed = "observed_parent" in data and (
        parent_raw is None or isinstance(parent_raw, Mapping)
    )
    parent = (
        issue_record_from_dict(parent_raw) if isinstance(parent_raw, Mapping) else None
    )
    children_raw = data.get("observed_children")
    if isinstance(children_raw, list):
        return (
            parent,
            tuple(issue_record_from_dict(item) for item in children_raw),
            parent_observed,
            True,
        )
    return parent, (), parent_observed, False


def observation_from_dict(data: Mapping[str, Any]) -> ConnectorReconcileObservation:
    """Deserialize a ConnectorReconcileObservation from JSON data."""
    parent, children, parent_observed, children_observed = (
        _parse_observed_parent_and_children(data)
    )
    sub_nums_raw = data.get("sub_issue_numbers")
    sub_nums = (
        tuple(int(item) for item in sub_nums_raw) if sub_nums_raw is not None else None
    )
    blocked_raw = data.get("blocked_by_edges")
    blocked = (
        tuple((int(pair[0]), int(pair[1])) for pair in blocked_raw)
        if blocked_raw is not None
        else None
    )
    caps_raw = data.get("available_capabilities")
    caps = tuple(str(c) for c in caps_raw) if caps_raw is not None else None
    outcomes = tuple(
        ConnectorRelationshipOutcome.from_dict(item)
        for item in data.get("relationship_outcomes", ())
    )
    snapshot_raw = data.get("expected_parent_snapshot")
    snapshot = (
        ParentSnapshot.from_dict(snapshot_raw)
        if isinstance(snapshot_raw, Mapping)
        else None
    )
    fm_raw = data.get("plan_frontmatter")
    fm = dict(fm_raw) if isinstance(fm_raw, Mapping) else None
    return ConnectorReconcileObservation(
        observed_repo=(
            str(data["observed_repo"])
            if data.get("observed_repo") is not None
            else None
        ),
        observation_complete=data.get("observation_complete") is True,
        observed_parent=parent,
        observed_children=children,
        parent_observed=parent_observed,
        children_observed=children_observed,
        sub_issue_numbers=sub_nums,
        blocked_by_edges=blocked,
        available_capabilities=caps,
        relationship_outcomes=outcomes,
        expected_parent_snapshot=snapshot,
        plan_frontmatter=fm,
    )


def _parent_from_dict(data: Mapping[str, Any]) -> ConnectorPlannedParent:
    return ConnectorPlannedParent(
        source=str(data["source"]),
        issue_number=(
            int(data["issue_number"]) if data.get("issue_number") is not None else None
        ),
        title=str(data["title"]),
        body=str(data["body"]),
        labels=tuple(str(item) for item in data.get("labels", ())),
        operation=str(data["operation"]),
        needs_title_update=bool(data.get("needs_title_update", False)),
        needs_body_update=bool(data.get("needs_body_update", False)),
        needs_epic_label=bool(data.get("needs_epic_label", False)),
    )


def _subtask_from_dict(data: Mapping[str, Any]) -> ConnectorPlannedSubtask:
    return ConnectorPlannedSubtask(
        subtask_id=str(data["subtask_id"]),
        issue_number=(
            int(data["issue_number"]) if data.get("issue_number") is not None else None
        ),
        title=str(data["title"]),
        body=str(data["body"]),
        footprint=tuple(str(item) for item in data.get("footprint", ())),
        symbols=tuple(str(item) for item in data.get("symbols", ())),
        labels=tuple(str(item) for item in data.get("labels", ())),
        depends_on=tuple(str(item) for item in data.get("depends_on", ())),
        priority=str(data.get("priority", "medium")),
        risk=bool(data.get("risk", False)),
        operation=str(data["operation"]),
        has_existing_issue=bool(data.get("has_existing_issue", False)),
    )


def _edge_from_dict(data: Mapping[str, Any]) -> ConnectorDependencyEdge:
    return ConnectorDependencyEdge(
        subtask_id=str(data["subtask_id"]),
        depends_on=str(data["depends_on"]),
        subtask_issue_number=(
            int(data["subtask_issue_number"])
            if data.get("subtask_issue_number") is not None
            else None
        ),
        dependency_issue_number=(
            int(data["dependency_issue_number"])
            if data.get("dependency_issue_number") is not None
            else None
        ),
        operation=str(data.get("operation", "link_blocked_by")),
    )


def load_connector_plan_from_dict(data: Mapping[str, Any]) -> ConnectorProvisionPlan:
    """Deserialize a ConnectorProvisionPlan produced by --connector-preview-json."""
    return ConnectorProvisionPlan(
        schema_version=int(data["schema_version"]),
        repo=str(data["repo"]),
        approved=bool(data.get("approved", False)),
        status=str(data["status"]),
        approval_digest=str(data["approval_digest"]),
        parent=_parent_from_dict(data["parent"]),
        subtasks=tuple(_subtask_from_dict(item) for item in data.get("subtasks", ())),
        dependency_edges=tuple(
            _edge_from_dict(item) for item in data.get("dependency_edges", ())
        ),
        operations=tuple(
            ConnectorProvisionOperation(
                kind=str(op["kind"]),
                target=str(op["target"]),
                depends_on=tuple(str(d) for d in op.get("depends_on", ())),
            )
            for op in data.get("operations", ())
        ),
        missing_capabilities=tuple(
            str(c) for c in data.get("missing_capabilities", ())
        ),
        blocking_reasons=tuple(str(r) for r in data.get("blocking_reasons", ())),
        has_existing_generation=bool(data.get("has_existing_generation", False)),
        existing_subtask_ids=tuple(
            str(s) for s in data.get("existing_subtask_ids", ())
        ),
        parent_only_subtask_ids=tuple(
            str(s) for s in data.get("parent_only_subtask_ids", ())
        ),
    )


def _check_plan_approval(plan: ConnectorProvisionPlan) -> list[str]:
    reasons: list[str] = []
    if not plan.approved:
        reasons.append("plan_not_approved")
    if plan.status != "ready":
        reasons.append("plan_blocked")
    reasons.extend(plan.blocking_reasons)
    expected_digest = compute_connector_approval_digest(
        repo=plan.repo,
        parent=plan.parent,
        subtasks=plan.subtasks,
        dependency_edges=plan.dependency_edges,
    )
    if plan.approval_digest != expected_digest:
        reasons.append("approval_digest_mismatch")
    return reasons


def _check_observation_completeness(obs: ConnectorReconcileObservation) -> list[str]:
    reasons: list[str] = []
    if not obs.observation_complete:
        reasons.append("observation_incomplete")
    if not obs.parent_observed:
        reasons.append("observation_incomplete:parent")
    if not obs.children_observed:
        reasons.append("observation_incomplete:children")
    if obs.available_capabilities is not None:
        available = set(obs.available_capabilities)
        if any(cap not in available for cap in REQUIRED_CONNECTOR_CAPABILITIES):
            reasons.append("missing_capabilities")
    return reasons


def _check_parent_preconditions(
    plan: ConnectorProvisionPlan, obs: ConnectorReconcileObservation
) -> list[str]:
    reasons = _check_plan_approval(plan)
    if obs.observed_repo is not None and obs.observed_repo.strip() != plan.repo:
        reasons.append("repo_mismatch")
    reasons.extend(_check_observation_completeness(obs))
    parent = obs.observed_parent
    requires_parent_snapshot = plan.parent.operation == "normalize" or (
        plan.parent.operation != "create"
        and (
            plan.parent.needs_title_update
            or plan.parent.needs_body_update
            or plan.parent.needs_epic_label
        )
    )
    if obs.expected_parent_snapshot is not None:
        exp = obs.expected_parent_snapshot
        if parent is None:
            reasons.append("parent_missing_after_approval")
        elif _parent_changed_externally(parent, exp, plan):
            reasons.append("parent_externally_modified")
    elif requires_parent_snapshot:
        reasons.append("expected_parent_snapshot_missing")
    if parent is not None:
        if parent.state.strip().upper() != "OPEN":
            reasons.append("parent_closed")
        local_plan = {"subtasks": [{"id": s.subtask_id} for s in plan.subtasks]}
        if parent_only_subtask_ids(parent.body, local_plan):
            reasons.append("parent_only_subtasks")
    if (
        plan.parent.issue_number is not None
        and parent is not None
        and parent.number != plan.parent.issue_number
    ):
        reasons.append("parent_mismatch")
    if (
        plan.parent.operation == "create"
        and parent is not None
        and (
            parent.title != plan.parent.title
            or PARENT_MARKER not in parent.body
            or _strip_plan_block(parent.body) != _strip_plan_block(plan.parent.body)
        )
    ):
        reasons.append("parent_mismatch")
    if plan.parent.operation != "create" and parent is None:
        reasons.append("parent_missing")
    return reasons


def _expected_subtask_body(
    planned: ConnectorPlannedSubtask, expected_parent_number: int | None
) -> str:
    if expected_parent_number is None:
        return planned.body
    return (
        backfill_parent_issue_number(planned.body, expected_parent_number)
        or planned.body
    )


def _matches_planned_subtask_content(
    planned: ConnectorPlannedSubtask,
    candidate: IssueRecord,
    *,
    expected_parent_number: int | None = None,
) -> bool:
    if candidate.title != planned.title:
        return False
    expected_body = _expected_subtask_body(planned, expected_parent_number)
    if normalize_newlines(candidate.body) != normalize_newlines(expected_body):
        return False
    return set(candidate.labels) == set(planned.labels)


def reconcile_subtask_candidates(
    planned: ConnectorPlannedSubtask,
    candidates: Sequence[IssueRecord],
    *,
    expected_parent_number: int | None,
) -> tuple[IssueRecord | None, str | None]:
    """Strictly match one planned subtask against all observed candidate Issues."""
    matches = [
        issue
        for issue in candidates
        if _subtask_id_from_body(issue.body) == planned.subtask_id
    ]
    if not matches:
        if planned.issue_number is not None:
            if any(issue.number == planned.issue_number for issue in candidates):
                return None, f"subtask_unmatchable:{planned.subtask_id}"
            return None, f"subtask_missing:{planned.subtask_id}"
        return None, None
    if len(matches) > 1:
        return None, f"duplicate_subtask_matches:{planned.subtask_id}"

    candidate = matches[0]
    if planned.issue_number is not None and candidate.number != planned.issue_number:
        return None, f"subtask_mismatch:{planned.subtask_id}"

    cand_parent = effective_parent_number(candidate)
    if (
        expected_parent_number is not None
        and cand_parent is not None
        and cand_parent != expected_parent_number
    ):
        return None, f"subtask_parent_mismatch:{planned.subtask_id}"

    if not _matches_planned_subtask_content(
        planned, candidate, expected_parent_number=expected_parent_number
    ):
        return None, f"subtask_content_mismatch:{planned.subtask_id}"
    return candidate, None


def _match_all_subtasks(
    plan: ConnectorProvisionPlan,
    obs: ConnectorReconcileObservation,
    expected_parent_number: int | None,
) -> tuple[dict[str, int], tuple[str, ...], tuple[str, ...], list[str]]:
    resolved: dict[str, int] = {}
    reused: list[str] = []
    missing: list[str] = []
    reasons: list[str] = []

    for subtask in plan.subtasks:
        matched, err = reconcile_subtask_candidates(
            subtask,
            obs.observed_children,
            expected_parent_number=expected_parent_number,
        )
        if err is not None:
            reasons.append(err)
            continue
        if matched is not None:
            resolved[subtask.subtask_id] = matched.number
            reused.append(subtask.subtask_id)
        else:
            missing.append(subtask.subtask_id)
    return resolved, tuple(reused), tuple(missing), reasons


def _edge_key(subtask_id: str, depends_on: str) -> str:
    return f"{subtask_id}<-{depends_on}"


def _classify_sub_issues(
    plan: ConnectorProvisionPlan,
    obs: ConnectorReconcileObservation,
    resolved: Mapping[str, int],
    cap_no_sub: bool,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    outcomes = {o.target: o for o in obs.relationship_outcomes if o.kind == "sub_issue"}
    linked = set(obs.sub_issue_numbers) if obs.sub_issue_numbers is not None else set()
    missing: list[str] = []
    unsupported: list[str] = []
    for subtask in plan.subtasks:
        sid = subtask.subtask_id
        num = resolved.get(sid)
        if num is not None and num in linked:
            continue
        outcome = outcomes.get(sid)
        if outcome is not None and outcome.status == "unsupported":
            unsupported.append(sid)
        elif outcome is not None and outcome.status == "failed":
            missing.append(sid)
        elif cap_no_sub:
            unsupported.append(sid)
        else:
            missing.append(sid)
    return tuple(missing), tuple(unsupported)


def _classify_blocked_by(
    plan: ConnectorProvisionPlan,
    obs: ConnectorReconcileObservation,
    resolved: Mapping[str, int],
    cap_no_blk: bool,
) -> tuple[tuple[tuple[str, str], ...], tuple[tuple[str, str], ...]]:
    outcomes = {
        o.target: o for o in obs.relationship_outcomes if o.kind == "blocked_by"
    }
    linked = set(obs.blocked_by_edges) if obs.blocked_by_edges is not None else set()
    missing: list[tuple[str, str]] = []
    unsupported: list[tuple[str, str]] = []
    for edge in plan.dependency_edges:
        s_num = resolved.get(edge.subtask_id)
        d_num = resolved.get(edge.depends_on)
        if s_num is not None and d_num is not None and (s_num, d_num) in linked:
            continue
        outcome = outcomes.get(_edge_key(edge.subtask_id, edge.depends_on))
        if outcome is not None and outcome.status == "unsupported":
            unsupported.append((edge.subtask_id, edge.depends_on))
        elif outcome is not None and outcome.status == "failed":
            missing.append((edge.subtask_id, edge.depends_on))
        elif cap_no_blk:
            unsupported.append((edge.subtask_id, edge.depends_on))
        else:
            missing.append((edge.subtask_id, edge.depends_on))
    return tuple(missing), tuple(unsupported)


def _active_failed_relationship_outcomes(
    plan: ConnectorProvisionPlan,
    obs: ConnectorReconcileObservation,
    resolved: Mapping[str, int],
) -> tuple[ConnectorRelationshipOutcome, ...]:
    linked_subs = (
        set(obs.sub_issue_numbers) if obs.sub_issue_numbers is not None else set()
    )
    linked_blks = (
        set(obs.blocked_by_edges) if obs.blocked_by_edges is not None else set()
    )
    edge_pairs = {
        _edge_key(edge.subtask_id, edge.depends_on): (
            resolved.get(edge.subtask_id),
            resolved.get(edge.depends_on),
        )
        for edge in plan.dependency_edges
    }
    active: list[ConnectorRelationshipOutcome] = []
    for outcome in obs.relationship_outcomes:
        if outcome.status != "failed":
            continue
        if outcome.kind == "sub_issue":
            num = resolved.get(outcome.target)
            if num is not None and num in linked_subs:
                continue
        elif outcome.kind == "blocked_by":
            pair = edge_pairs.get(outcome.target)
            if (
                pair is not None
                and pair[0] is not None
                and pair[1] is not None
                and (pair[0], pair[1]) in linked_blks
            ):
                continue
        active.append(outcome)
    return tuple(active)


def classify_relationship_gaps(
    plan: ConnectorProvisionPlan,
    obs: ConnectorReconcileObservation,
    resolved: Mapping[str, int],
) -> tuple[
    tuple[str, ...],
    tuple[tuple[str, str], ...],
    tuple[str, ...],
    tuple[tuple[str, str], ...],
    tuple[ConnectorRelationshipOutcome, ...],
]:
    """Separate missing native relationships from structurally unsupported ones."""
    caps = (
        set(obs.available_capabilities)
        if obs.available_capabilities is not None
        else None
    )
    cap_no_sub = caps is not None and SUB_ISSUE_WRITE_CAPABILITY not in caps
    cap_no_blk = caps is not None and BLOCKED_BY_WRITE_CAPABILITY not in caps
    missing_subs, unsup_subs = _classify_sub_issues(plan, obs, resolved, cap_no_sub)
    missing_blks, unsup_blks = _classify_blocked_by(plan, obs, resolved, cap_no_blk)
    failed = _active_failed_relationship_outcomes(plan, obs, resolved)
    return missing_subs, missing_blks, unsup_subs, unsup_blks, failed


def build_parent_manifest_body(
    plan: ConnectorProvisionPlan,
    parent_body: str,
    resolved_numbers: Mapping[str, int],
    *,
    parent_issue_number: int | None = None,
    base_frontmatter: Mapping[str, Any] | None = None,
) -> str:
    """Build the parent Issue body embedding a manifest-v1 decomposition plan."""
    raw: dict[str, Any] = dict(base_frontmatter) if base_frontmatter is not None else {}
    raw.setdefault("title", plan.parent.title.removeprefix("[EPIC] ").strip())
    if parent_issue_number is not None:
        raw["parent_issue_number"] = parent_issue_number
        raw["parent_issue_source"] = plan.parent.source
    subtask_entries: list[dict[str, Any]] = []
    for subtask in plan.subtasks:
        entry: dict[str, Any] = {
            "id": subtask.subtask_id,
            "description": _subtask_description_from_title(subtask),
            "depends_on": list(subtask.depends_on),
            "priority": subtask.priority,
            "risk": subtask.risk,
        }
        if subtask.subtask_id in resolved_numbers:
            entry["issue_number"] = resolved_numbers[subtask.subtask_id]
        subtask_entries.append(entry)
    raw["subtasks"] = subtask_entries
    manifest = project_plan_manifest(raw)
    return embed_decomposition_plan_in_parent_body(parent_body, manifest)


def _select_parent_action(
    plan: ConnectorProvisionPlan, parent: IssueRecord | None
) -> ConnectorNextAction | None:
    if parent is None:
        return ConnectorNextAction(
            kind="create_parent",
            target="parent",
            title=plan.parent.title,
            body=plan.parent.body,
            labels=plan.parent.labels,
        )
    if plan.parent.operation == "normalize" and (
        (plan.parent.needs_title_update and parent.title != plan.parent.title)
        or (
            plan.parent.needs_body_update
            and _strip_plan_block(parent.body) != _strip_plan_block(plan.parent.body)
        )
    ):
        return ConnectorNextAction(
            kind="normalize_parent",
            target="parent",
            issue_number=parent.number,
            title=plan.parent.title,
            body=plan.parent.body,
            labels=plan.parent.labels,
        )
    if plan.parent.needs_epic_label and EPIC_LABEL not in parent.labels:
        return ConnectorNextAction(
            kind="add_parent_label",
            target="parent",
            issue_number=parent.number,
            labels=(EPIC_LABEL,),
        )
    return None


def _select_subtask_or_link_action(
    plan: ConnectorProvisionPlan,
    parent_number: int,
    resolved: Mapping[str, int],
    missing_subtasks: Sequence[str],
    missing_sub_issues: Sequence[str],
    missing_blocked_by: Sequence[tuple[str, str]],
) -> ConnectorNextAction | None:
    by_id = {sub.subtask_id: sub for sub in plan.subtasks}
    if missing_subtasks:
        sub = by_id[missing_subtasks[0]]
        return ConnectorNextAction(
            kind="create_subtask",
            target=sub.subtask_id,
            title=sub.title,
            body=_expected_subtask_body(sub, parent_number),
            labels=sub.labels,
            depends_on=sub.depends_on,
            parent_issue_number=parent_number,
        )
    if missing_sub_issues:
        sid = missing_sub_issues[0]
        return ConnectorNextAction(
            kind="link_sub_issue",
            target=sid,
            issue_number=resolved[sid],
            parent_issue_number=parent_number,
        )
    if missing_blocked_by:
        sid, dep = missing_blocked_by[0]
        return ConnectorNextAction(
            kind="link_blocked_by",
            target=_edge_key(sid, dep),
            issue_number=resolved[sid],
            depends_on=(dep,),
            dependency_issue_number=resolved[dep],
        )
    return None


def _stopped_result(
    plan: ConnectorProvisionPlan,
    parent_number: int | None,
    resolved: dict[str, int],
    reused: tuple[str, ...],
    missing: tuple[str, ...],
    reasons: Sequence[str],
) -> ConnectorReconcileResult:
    return ConnectorReconcileResult(
        repo=plan.repo,
        status="stopped",
        next_action=None,
        parent_issue_number=parent_number,
        resolved_subtask_numbers=resolved,
        reused_subtasks=reused,
        missing_subtasks=missing,
        missing_sub_issues=(),
        missing_blocked_by=(),
        unsupported_sub_issues=(),
        unsupported_blocked_by=(),
        failed_relationships=(),
        stop_reasons=tuple(dict.fromkeys(reasons)),
    )


def _select_sync_parent_action(
    plan: ConnectorProvisionPlan,
    parent: IssueRecord,
    resolved: Mapping[str, int],
    observation: ConnectorReconcileObservation,
) -> ConnectorNextAction | None:
    expected_body = build_parent_manifest_body(
        plan,
        parent.body,
        resolved,
        parent_issue_number=parent.number,
        base_frontmatter=observation.plan_frontmatter,
    )
    if normalize_newlines(parent.body) == normalize_newlines(expected_body):
        return None
    return ConnectorNextAction(
        kind="sync_parent_plan",
        target="parent",
        issue_number=parent.number,
        body=expected_body,
    )


def reconcile_connector_provision(
    plan: ConnectorProvisionPlan,
    observation: ConnectorReconcileObservation,
) -> ConnectorReconcileResult:
    """Reconcile a plan against live observations and return the next single action."""
    parent_reasons = _check_parent_preconditions(plan, observation)
    parent = observation.observed_parent
    parent_num = parent.number if parent is not None else plan.parent.issue_number
    resolved, reused, missing, match_reasons = _match_all_subtasks(
        plan, observation, parent_num
    )
    stop_reasons = [*parent_reasons, *match_reasons]
    if stop_reasons:
        return _stopped_result(
            plan, parent_num, resolved, reused, missing, stop_reasons
        )

    missing_subs, missing_blks, unsup_subs, unsup_blks, failed = (
        classify_relationship_gaps(plan, observation, resolved)
    )
    action = _select_parent_action(plan, parent)
    if action is None and parent is not None:
        action = _select_subtask_or_link_action(
            plan, parent.number, resolved, missing, missing_subs, missing_blks
        )
    if action is None and parent is not None:
        action = _select_sync_parent_action(plan, parent, resolved, observation)
    return ConnectorReconcileResult(
        repo=plan.repo,
        status="ready" if action is not None else "complete",
        next_action=action,
        parent_issue_number=parent_num,
        resolved_subtask_numbers=resolved,
        reused_subtasks=reused,
        missing_subtasks=missing,
        missing_sub_issues=missing_subs,
        missing_blocked_by=missing_blks,
        unsupported_sub_issues=unsup_subs,
        unsupported_blocked_by=unsup_blks,
        failed_relationships=failed,
        stop_reasons=(),
    )
