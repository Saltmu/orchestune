"""L2 pure connector provisioning plan, preview JSON, and approval digest."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from orchestune.dag.models import ISSUE_SOURCE_ADOPTED, DagResult, SubTask
from orchestune.footprint_paths import normalize_footprint_path
from orchestune.issue_parsing import (
    PARENT_MARKER,
    embed_decomposition_plan_in_parent_body,
)
from orchestune.labels import EPIC_LABEL, StatusLabel
from orchestune.models import IssueRecord
from orchestune.provisioning.parent import plan_explicit_parent_normalization
from orchestune.provisioning.plan import (
    GITHUB_ISSUE_BODY_LIMIT,
    PlanMetadata,
    _parent_body,
    parent_only_subtask_ids,
)
from orchestune.provisioning.plan_manifest import (
    PROJECTED_ISSUE_NUMBER,
    project_plan_manifest,
)
from orchestune.provisioning.rendering import (
    _build_subtask_issue_body,
    _derive_labels,
    _issue_title,
)
from orchestune.provisioning.subtasks import index_sub_issues_by_subtask_id

CONNECTOR_PROVISION_PLAN_SCHEMA_VERSION = 1

REQUIRED_CONNECTOR_CAPABILITIES: tuple[str, ...] = (
    "issue:read",
    "issue:write",
    "label:write",
)
OPTIONAL_CONNECTOR_CAPABILITIES: tuple[str, ...] = (
    "sub_issue:write",
    "blocked_by:write",
)

_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class ConnectorProvisionError(ValueError):
    """Raised when a plan violates connector provisioning preconditions."""

    def __init__(self, message: str, *, code: str = "invalid_plan") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ConnectorObservationSnapshot:
    """Read-only observations supplied to offline connector planning."""

    observed_repo: str | None = None
    observed_parent: IssueRecord | None = None
    observed_children: tuple[IssueRecord, ...] = ()
    observation_complete: bool = True
    available_capabilities: tuple[str, ...] | None = None
    raw_frontmatter: dict[str, Any] | None = None


@dataclass(frozen=True)
class ConnectorApprovalOptions:
    """Approval state and expected digest for fail-closed operation generation."""

    approved: bool = False
    expected_digest: str | None = None


@dataclass(frozen=True)
class ConnectorPlannedParent:
    source: str
    issue_number: int | None
    title: str
    body: str
    labels: tuple[str, ...]
    operation: str
    needs_title_update: bool = False
    needs_body_update: bool = False
    needs_epic_label: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "issue_number": self.issue_number,
            "title": self.title,
            "body": self.body,
            "labels": list(self.labels),
            "operation": self.operation,
            "needs_title_update": self.needs_title_update,
            "needs_body_update": self.needs_body_update,
            "needs_epic_label": self.needs_epic_label,
        }


@dataclass(frozen=True)
class ConnectorPlannedSubtask:
    subtask_id: str
    issue_number: int | None
    title: str
    body: str
    footprint: tuple[str, ...]
    symbols: tuple[str, ...]
    labels: tuple[str, ...]
    depends_on: tuple[str, ...]
    priority: str
    risk: bool
    operation: str
    has_existing_issue: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "subtask_id": self.subtask_id,
            "issue_number": self.issue_number,
            "title": self.title,
            "body": self.body,
            "footprint": list(self.footprint),
            "symbols": list(self.symbols),
            "labels": list(self.labels),
            "depends_on": list(self.depends_on),
            "priority": self.priority,
            "risk": self.risk,
            "operation": self.operation,
            "has_existing_issue": self.has_existing_issue,
        }


@dataclass(frozen=True)
class ConnectorDependencyEdge:
    subtask_id: str
    depends_on: str
    subtask_issue_number: int | None
    dependency_issue_number: int | None
    operation: str = "link_blocked_by"

    def to_dict(self) -> dict[str, Any]:
        return {
            "subtask_id": self.subtask_id,
            "depends_on": self.depends_on,
            "subtask_issue_number": self.subtask_issue_number,
            "dependency_issue_number": self.dependency_issue_number,
            "operation": self.operation,
        }


@dataclass(frozen=True)
class ConnectorProvisionOperation:
    kind: str
    target: str
    depends_on: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "target": self.target,
            "depends_on": list(self.depends_on),
        }


@dataclass(frozen=True)
class ConnectorProvisionPlan:
    schema_version: int
    repo: str
    approved: bool
    status: str
    approval_digest: str
    parent: ConnectorPlannedParent
    subtasks: tuple[ConnectorPlannedSubtask, ...]
    dependency_edges: tuple[ConnectorDependencyEdge, ...]
    operations: tuple[ConnectorProvisionOperation, ...]
    missing_capabilities: tuple[str, ...]
    blocking_reasons: tuple[str, ...]
    has_existing_generation: bool
    existing_subtask_ids: tuple[str, ...]
    parent_only_subtask_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "repo": self.repo,
            "approved": self.approved,
            "status": self.status,
            "approval_digest": self.approval_digest,
            "parent": self.parent.to_dict(),
            "subtasks": [item.to_dict() for item in self.subtasks],
            "dependency_edges": [edge.to_dict() for edge in self.dependency_edges],
            "operations": [op.to_dict() for op in self.operations],
            "missing_capabilities": list(self.missing_capabilities),
            "blocking_reasons": list(self.blocking_reasons),
            "has_existing_generation": self.has_existing_generation,
            "existing_subtask_ids": list(self.existing_subtask_ids),
            "parent_only_subtask_ids": list(self.parent_only_subtask_ids),
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)


def _validate_repo_slug(repo: str) -> str:
    cleaned = repo.strip()
    if not _REPO_SLUG_RE.fullmatch(cleaned):
        raise ConnectorProvisionError(
            f"target repo must be in 'owner/repo' format, got {repo!r}",
            code="invalid_repo",
        )
    return cleaned


def _reject_adopted_children(subtasks: Sequence[SubTask]) -> None:
    adopted = [s.id for s in subtasks if s.issue_source == ISSUE_SOURCE_ADOPTED]
    if adopted:
        names = ", ".join(adopted)
        raise ConnectorProvisionError(
            f"connector provisioning does not support adopted child subtask(s): {names}",
            code="adopted_child_not_supported",
        )


def _labels_with_epic(labels: Sequence[str], needs_epic_label: bool) -> tuple[str, ...]:
    return (
        tuple(dict.fromkeys([*labels, EPIC_LABEL]))
        if needs_epic_label
        else tuple(labels)
    )


def _plan_adopted_parent(
    metadata: PlanMetadata,
    parent_num: int | None,
    observed_parent: IssueRecord | None,
    *,
    explicit: bool,
) -> tuple[ConnectorPlannedParent, list[str]]:
    if observed_parent is None:
        return _placeholder_parent(
            metadata, source="adopted", issue_number=parent_num, operation="normalize"
        ), ["observation_incomplete:parent"]
    if parent_num is not None and observed_parent.number != parent_num:
        return _placeholder_parent(
            metadata, source="adopted", issue_number=parent_num, operation="normalize"
        ), ["parent_mismatch"]
    norm = plan_explicit_parent_normalization(observed_parent)
    if not explicit and not norm.already_epic:
        return _placeholder_parent(
            metadata, source="adopted", issue_number=parent_num, operation="reuse"
        ), ["adopted_parent_not_epic"]
    return ConnectorPlannedParent(
        source="adopted",
        issue_number=norm.issue_number,
        title=norm.planned_title,
        body=norm.planned_body,
        labels=_labels_with_epic(norm.labels, norm.needs_epic_label),
        operation="normalize" if norm.requires_mutation else "reuse",
        needs_title_update=norm.needs_title_update,
        needs_body_update=norm.needs_body_update,
        needs_epic_label=norm.needs_epic_label,
    ), []


def _placeholder_parent(
    metadata: PlanMetadata,
    *,
    source: str,
    issue_number: int | None,
    operation: str,
    needs_epic_label: bool = False,
) -> ConnectorPlannedParent:
    return ConnectorPlannedParent(
        source=source,
        issue_number=issue_number,
        title=f"[EPIC] {metadata.title}",
        body=_parent_body(metadata.title, metadata.description, None),
        labels=(EPIC_LABEL,),
        operation=operation,
        needs_epic_label=needs_epic_label,
    )


def _derived_parent_placeholder(
    metadata: PlanMetadata, num: int | None, op: str, *, needs_label: bool = False
) -> ConnectorPlannedParent:
    return _placeholder_parent(
        metadata,
        source="derived",
        issue_number=num,
        operation=op,
        needs_epic_label=needs_label,
    )


def _plan_derived_parent(
    metadata: PlanMetadata, observed_parent: IssueRecord | None
) -> tuple[ConnectorPlannedParent, list[str]]:
    persisted = metadata.parent_issue_number
    if observed_parent is None:
        if persisted is not None:
            return _derived_parent_placeholder(metadata, persisted, "reuse"), [
                "observation_incomplete:parent"
            ]
        return _derived_parent_placeholder(
            metadata, None, "create", needs_label=True
        ), []
    if persisted is not None and observed_parent.number != persisted:
        return _derived_parent_placeholder(metadata, persisted, "reuse"), [
            "parent_mismatch"
        ]
    if (
        observed_parent.title != f"[EPIC] {metadata.title}"
        or PARENT_MARKER not in observed_parent.body
    ):
        return _derived_parent_placeholder(metadata, observed_parent.number, "reuse"), [
            "parent_identity_mismatch"
        ]
    needs_label = EPIC_LABEL not in observed_parent.labels
    return ConnectorPlannedParent(
        source="derived",
        issue_number=observed_parent.number,
        title=observed_parent.title,
        body=observed_parent.body,
        labels=_labels_with_epic(observed_parent.labels, needs_label),
        operation="reuse",
        needs_epic_label=needs_label,
    ), []


def _plan_parent(
    metadata: PlanMetadata,
    validated_parent: int | None,
    observed_parent: IssueRecord | None,
) -> tuple[ConnectorPlannedParent, list[str]]:
    if validated_parent is not None or metadata.parent_issue_source == "adopted":
        parent_num = (
            validated_parent
            if validated_parent is not None
            else metadata.parent_issue_number
        )
        return _plan_adopted_parent(
            metadata, parent_num, observed_parent, explicit=validated_parent is not None
        )
    return _plan_derived_parent(metadata, observed_parent)


def _build_planned_subtask(
    task: SubTask,
    issue_num: int | None,
    has_existing: bool,
    template: str,
    repo_root: Path,
    parent_issue_number: int | None,
    *,
    dependencies_done: bool = False,
) -> ConnectorPlannedSubtask:
    return ConnectorPlannedSubtask(
        subtask_id=task.id,
        issue_number=issue_num,
        title=_issue_title(task),
        body=_build_subtask_issue_body(task, template, repo_root, parent_issue_number),
        footprint=tuple(normalize_footprint_path(p) for p in task.footprint),
        symbols=tuple(task.symbols),
        labels=_derive_labels(task, dependencies_done=dependencies_done),
        depends_on=tuple(task.depends_on),
        priority=task.priority,
        risk=bool(task.risk),
        operation="reuse" if has_existing else "create",
        has_existing_issue=has_existing,
    )


def _verify_persisted_child(task: SubTask, existing: IssueRecord | None) -> str | None:
    if task.issue_number is None:
        return None
    if existing is None:
        return f"observation_incomplete:subtask:{task.id}"
    if existing.number != task.issue_number:
        return f"subtask_mismatch:{task.id}"
    return None


def _plan_subtasks_and_edges(
    subtasks: Sequence[SubTask],
    dag: DagResult,
    template: str,
    repo_root: Path,
    parent_issue_number: int | None,
    existing_index: Mapping[str, IssueRecord],
) -> tuple[
    tuple[ConnectorPlannedSubtask, ...],
    tuple[ConnectorDependencyEdge, ...],
    tuple[str, ...],
    list[str],
]:
    by_id = {subtask.id: subtask for subtask in subtasks}
    planned_subtasks: list[ConnectorPlannedSubtask] = []
    issue_nums: dict[str, int | None] = {}
    existing_ids: list[str] = []
    subtask_reasons: list[str] = []
    deps_done: dict[str, bool] = {}

    for subtask_id in dag.topological_order:
        task = by_id[subtask_id]
        existing = existing_index.get(subtask_id)
        if reason := _verify_persisted_child(task, existing):
            subtask_reasons.append(reason)
        has_existing = task.issue_number is not None or existing is not None
        issue_num = existing.number if existing is not None else task.issue_number
        if has_existing:
            existing_ids.append(subtask_id)
        issue_nums[subtask_id] = issue_num
        all_deps_done = all(deps_done.get(dep, False) for dep in task.depends_on)
        deps_done[subtask_id] = (
            existing is not None and StatusLabel.DONE in existing.labels
        )
        planned_subtasks.append(
            _build_planned_subtask(
                task,
                issue_num,
                has_existing,
                template,
                repo_root,
                parent_issue_number,
                dependencies_done=all_deps_done,
            )
        )

    return (
        tuple(planned_subtasks),
        _build_dependency_edges(planned_subtasks, issue_nums),
        tuple(existing_ids),
        subtask_reasons,
    )


def _build_dependency_edges(
    planned_subtasks: Sequence[ConnectorPlannedSubtask],
    issue_nums: Mapping[str, int | None],
) -> tuple[ConnectorDependencyEdge, ...]:
    return tuple(
        ConnectorDependencyEdge(
            subtask_id=item.subtask_id,
            depends_on=dep,
            subtask_issue_number=item.issue_number,
            dependency_issue_number=issue_nums.get(dep),
        )
        for item in planned_subtasks
        for dep in item.depends_on
    )


def _compute_capability_gaps(
    available_capabilities: Sequence[str] | None,
) -> tuple[tuple[str, ...], list[str]]:
    if available_capabilities is None:
        return (), []
    available = set(available_capabilities)
    missing_req = tuple(
        cap for cap in REQUIRED_CONNECTOR_CAPABILITIES if cap not in available
    )
    missing_opt = tuple(
        cap for cap in OPTIONAL_CONNECTOR_CAPABILITIES if cap not in available
    )
    reasons = ["missing_capabilities"] if missing_req else []
    return missing_req + missing_opt, reasons


def _build_operations(
    parent: ConnectorPlannedParent,
    subtasks: Sequence[ConnectorPlannedSubtask],
    edges: Sequence[ConnectorDependencyEdge],
) -> tuple[ConnectorProvisionOperation, ...]:
    ops: list[ConnectorProvisionOperation] = []
    if parent.operation == "create":
        ops.append(ConnectorProvisionOperation("create_parent", "parent"))
    elif parent.operation == "normalize":
        ops.append(ConnectorProvisionOperation("normalize_parent", "parent"))
    if parent.needs_epic_label:
        ops.append(ConnectorProvisionOperation("add_parent_label", "parent"))

    for item in subtasks:
        kind = "reuse_subtask" if item.operation == "reuse" else "create_subtask"
        ops.append(ConnectorProvisionOperation(kind, item.subtask_id, item.depends_on))
        ops.append(
            ConnectorProvisionOperation("link_sub_issue", item.subtask_id, ("parent",))
        )

    for edge in edges:
        ops.append(
            ConnectorProvisionOperation(
                "link_blocked_by", edge.subtask_id, (edge.depends_on,)
            )
        )
    ops.append(ConnectorProvisionOperation("sync_parent_plan", "parent"))
    return tuple(ops)


def compute_connector_approval_digest(
    *,
    repo: str,
    parent: ConnectorPlannedParent,
    subtasks: Sequence[ConnectorPlannedSubtask],
    dependency_edges: Sequence[ConnectorDependencyEdge],
) -> str:
    """Compute a deterministic SHA-256 approval digest bound to repo, parent, and plan."""
    payload = {
        "schema_version": CONNECTOR_PROVISION_PLAN_SCHEMA_VERSION,
        "repo": repo,
        "parent": parent.to_dict(),
        "subtasks": [
            item.to_dict() for item in sorted(subtasks, key=lambda s: s.subtask_id)
        ],
        "dependency_edges": [
            edge.to_dict()
            for edge in sorted(
                dependency_edges, key=lambda e: (e.subtask_id, e.depends_on)
            )
        ],
    }
    encoded = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _collect_blocking_reasons(
    *,
    approved: bool,
    target_repo: str,
    observed_repo: str | None,
    observation_complete: bool,
    parent_reasons: Sequence[str],
    capability_reasons: Sequence[str],
    parent_only_ids: Sequence[str],
    expected_digest: str | None,
    approval_digest: str,
) -> tuple[str, ...]:
    reasons: list[str] = []
    if not approved:
        reasons.append("approval_required")
    if observed_repo is not None and observed_repo.strip() != target_repo:
        reasons.append("repo_mismatch")
    if not observation_complete:
        reasons.append("observation_incomplete")
    reasons.extend(parent_reasons)
    reasons.extend(capability_reasons)
    if parent_only_ids:
        reasons.append("parent_only_subtasks")
    if expected_digest is not None and expected_digest != approval_digest:
        reasons.append("approval_digest_mismatch")
    return tuple(dict.fromkeys(reasons))


def _detect_parent_only_subtasks(
    obs: ConnectorObservationSnapshot,
) -> tuple[str, ...]:
    if obs.observed_parent is None or obs.raw_frontmatter is None:
        return ()
    return parent_only_subtask_ids(obs.observed_parent.body, obs.raw_frontmatter)


def _finalize_connector_plan(
    target_repo: str,
    parent: ConnectorPlannedParent,
    planned_subtasks: tuple[ConnectorPlannedSubtask, ...],
    edges: tuple[ConnectorDependencyEdge, ...],
    existing_ids: tuple[str, ...],
    parent_reasons: Sequence[str],
    obs: ConnectorObservationSnapshot,
    appr: ConnectorApprovalOptions,
) -> ConnectorProvisionPlan:
    parent_only_ids = _detect_parent_only_subtasks(obs)
    missing_caps, cap_reasons = _compute_capability_gaps(obs.available_capabilities)
    digest = compute_connector_approval_digest(
        repo=target_repo,
        parent=parent,
        subtasks=planned_subtasks,
        dependency_edges=edges,
    )
    reasons = _collect_blocking_reasons(
        approved=appr.approved,
        target_repo=target_repo,
        observed_repo=obs.observed_repo,
        observation_complete=obs.observation_complete,
        parent_reasons=parent_reasons,
        capability_reasons=cap_reasons,
        parent_only_ids=parent_only_ids,
        expected_digest=appr.expected_digest,
        approval_digest=digest,
    )
    ops = () if reasons else _build_operations(parent, planned_subtasks, edges)
    return ConnectorProvisionPlan(
        schema_version=CONNECTOR_PROVISION_PLAN_SCHEMA_VERSION,
        repo=target_repo,
        approved=appr.approved,
        status="blocked" if reasons else "ready",
        approval_digest=digest,
        parent=parent,
        subtasks=planned_subtasks,
        dependency_edges=edges,
        operations=ops,
        missing_capabilities=missing_caps,
        blocking_reasons=reasons,
        has_existing_generation=bool(
            existing_ids or parent_only_ids or parent.operation == "reuse"
        ),
        existing_subtask_ids=existing_ids,
        parent_only_subtask_ids=parent_only_ids,
    )


def build_connector_provision_plan(
    *,
    repo: str,
    subtasks: Sequence[SubTask],
    metadata: PlanMetadata,
    dag: DagResult,
    template: str,
    repo_root: Path,
    validated_parent: int | None = None,
    observation: ConnectorObservationSnapshot | None = None,
    approval: ConnectorApprovalOptions | None = None,
) -> ConnectorProvisionPlan:
    """Build a pure, fail-closed connector provisioning plan and approval digest."""
    obs = observation or ConnectorObservationSnapshot()
    appr = approval or ConnectorApprovalOptions()
    target_repo = _validate_repo_slug(repo)
    _reject_adopted_children(subtasks)
    parent, parent_reasons = _plan_parent(
        metadata, validated_parent, obs.observed_parent
    )
    existing_index = index_sub_issues_by_subtask_id(obs.observed_children)
    planned_subtasks, edges, existing_ids, subtask_reasons = _plan_subtasks_and_edges(
        subtasks, dag, template, repo_root, parent.issue_number, existing_index
    )
    fit_reasons = _preflight_parent_body_fit(parent, planned_subtasks, metadata)
    return _finalize_connector_plan(
        target_repo,
        parent,
        planned_subtasks,
        edges,
        existing_ids,
        [*parent_reasons, *subtask_reasons, *fit_reasons],
        obs,
        appr,
    )


def _subtask_desc_for_manifest(sub: ConnectorPlannedSubtask) -> str:
    exact_re = re.compile(rf"^\[[A-Z]+\]\s+{re.escape(sub.subtask_id)}:\s*")
    if exact_re.match(sub.title):
        return exact_re.sub("", sub.title, count=1).strip()
    return re.sub(r"^\[[A-Z]+\]\s+[^:]+:\s*", "", sub.title, count=1).strip()


def _preflight_parent_body_fit(
    parent: ConnectorPlannedParent,
    planned_subtasks: Sequence[ConnectorPlannedSubtask],
    metadata: PlanMetadata,
) -> list[str]:
    if parent.operation == "create" and len(parent.body) > GITHUB_ISSUE_BODY_LIMIT:
        return ["parent_body_exceeds_limit"]
    raw: dict[str, Any] = {
        "title": metadata.title or parent.title.removeprefix("[EPIC] ").strip(),
        "parent_issue_number": (
            parent.issue_number
            if parent.issue_number is not None
            else PROJECTED_ISSUE_NUMBER
        ),
        "parent_issue_source": parent.source,
        "subtasks": [
            {
                "id": sub.subtask_id,
                "description": _subtask_desc_for_manifest(sub),
                "depends_on": list(sub.depends_on),
                "priority": sub.priority,
                "risk": sub.risk,
                "issue_number": (
                    sub.issue_number
                    if sub.issue_number is not None
                    else PROJECTED_ISSUE_NUMBER
                ),
            }
            for sub in planned_subtasks
        ],
    }
    manifest = project_plan_manifest(raw)
    projected_body = embed_decomposition_plan_in_parent_body(parent.body, manifest)
    if len(projected_body) > GITHUB_ISSUE_BODY_LIMIT:
        return ["parent_body_exceeds_limit"]
    return []
