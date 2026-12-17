"""L2 pure v2 connector provisioning preview, draft, and freeze envelope builder."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from orchestune.dag.models import ISSUE_SOURCE_ADOPTED, DagResult, SubTask
from orchestune.footprint_paths import normalize_footprint_path
from orchestune.issue_parsing import (
    PARENT_MARKER,
    normalize_newlines,
)
from orchestune.labels import EPIC_LABEL, StatusLabel
from orchestune.models import IssueRecord
from orchestune.provisioning import connector_envelope as _env
from orchestune.provisioning.connector_validation import (
    _parse_manifest_blocks,
    _validate_manifest_schema,
    preflight_parent_body_fit_v2,
)
from orchestune.provisioning.parent import plan_explicit_parent_normalization
from orchestune.provisioning.plan import (
    PlanMetadata,
    _parent_body,
    parent_only_subtask_ids,
)
from orchestune.provisioning.rendering import (
    _build_subtask_issue_body,
    _derive_labels,
    _issue_title,
)
from orchestune.provisioning.subtasks import index_sub_issues_by_subtask_id

REQUIRED_CONNECTOR_CAPABILITIES: tuple[str, ...] = _env.REQUIRED_CAPABILITIES
OPTIONAL_CONNECTOR_CAPABILITIES: tuple[str, ...] = _env.OPTIONAL_CAPABILITIES
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_MANIFEST_FORMAT = "manifest-v1"


class ConnectorProvisionError(ValueError):
    """Raised when a plan violates connector provisioning preconditions."""

    def __init__(self, message: str, *, code: str = "invalid_plan") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ConnectorApprovalOptions:
    """Approval state and independently retained expected digest for freeze."""

    approved: bool = False
    expected_digest: str | None = None


@dataclass(frozen=True)
class ConnectorDraftPreview:
    """Offline preview without approval_digest or executable actions."""

    repo: str
    parent: dict[str, Any]
    subtasks: tuple[dict[str, Any], ...]
    dependency_edges: tuple[dict[str, str], ...]
    blocking_reasons: tuple[str, ...]
    schema_version: Literal[2] = 2
    kind: Literal["draft_preview"] = "draft_preview"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "kind": self.kind,
            "repo": self.repo,
            "parent": self.parent,
            "subtasks": list(self.subtasks),
            "dependency_edges": list(self.dependency_edges),
            "blocking_reasons": list(self.blocking_reasons),
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)


@dataclass(frozen=True)
class ConnectorPreviewEnvelope:
    """Approvable v2 preview distinct from approved_plan (cannot run directly)."""

    approval_digest: str
    scope: _env.ApprovedPlanScope
    schema_version: Literal[2] = 2
    kind: Literal["preview"] = "preview"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "kind": self.kind,
            "approval_digest": self.approval_digest,
            "scope": _env.serialize_envelope_to_dict(self.scope)
            if hasattr(_env, "serialize_envelope_to_dict")
            else _env.ApprovedPlanEnvelope(
                schema_version=2,
                kind="approved_plan",
                approval_digest=self.approval_digest,
                scope=self.scope,
            ).to_dict()["scope"],
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)


@dataclass(frozen=True)
class ConnectorBlockedResult:
    """Fail-closed result when preview or freeze cannot emit a valid envelope."""

    repo: str
    blocking_reasons: tuple[str, ...]
    schema_version: Literal[2] = 2
    kind: Literal["blocked"] = "blocked"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "kind": self.kind,
            "repo": self.repo,
            "blocking_reasons": list(self.blocking_reasons),
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)


ConnectorPreviewResult = (
    ConnectorDraftPreview
    | ConnectorPreviewEnvelope
    | _env.ApprovedPlanEnvelope
    | ConnectorBlockedResult
)


def _validate_repo_slug(repo: str) -> str:
    slug = repo.strip()
    if not _REPO_SLUG_RE.match(slug):
        raise ConnectorProvisionError(
            f"invalid repository slug (expected OWNER/REPO): {repo!r}",
            code="invalid_repo",
        )
    return slug


def _reject_adopted_children(subtasks: Sequence[SubTask]) -> None:
    adopted = [s.id for s in subtasks if s.issue_source == ISSUE_SOURCE_ADOPTED]
    if adopted:
        raise ConnectorProvisionError(
            "connector provisioning does not support adopted subtasks: "
            f"{', '.join(adopted)}",
            code="adopted_child_unsupported",
        )


def _template_sha256(template: str) -> str:
    return hashlib.sha256(normalize_newlines(template).encode("utf-8")).hexdigest()


def _to_issue_record(
    item: _env.ObservedParentIssue | _env.ObservedChildIssue,
) -> IssueRecord:
    return IssueRecord(
        number=item.number,
        title=item.title,
        body=item.body,
        labels=item.labels,
        state=item.state,
        created_at="",
    )


def _labels_with_epic(labels: Sequence[str], needs_epic_label: bool) -> tuple[str, ...]:
    return (
        tuple(dict.fromkeys([*labels, EPIC_LABEL]))
        if needs_epic_label
        else tuple(labels)
    )


def _placeholder_parent(
    metadata: PlanMetadata,
    *,
    source: str,
    issue_number: int | None,
    operation: str,
    needs_epic_label: bool = False,
) -> _env.PlanParentScope:
    return _env.PlanParentScope(
        source=source,
        issue_number=issue_number,
        operation=operation,
        title=f"[EPIC] {metadata.title}",
        body=_parent_body(metadata.title, metadata.description, None),
        labels=(EPIC_LABEL,),
        needs_title_update=False,
        needs_body_update=False,
        needs_epic_label=needs_epic_label,
    )


def _plan_adopted_parent(
    metadata: PlanMetadata,
    parent_num: int | None,
    observed_parent: IssueRecord | None,
    *,
    explicit: bool,
) -> tuple[_env.PlanParentScope, list[str]]:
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
    return _env.PlanParentScope(
        source="adopted",
        issue_number=norm.issue_number,
        operation="normalize" if norm.requires_mutation else "reuse",
        title=norm.planned_title,
        body=norm.planned_body,
        labels=_labels_with_epic(norm.labels, norm.needs_epic_label),
        needs_title_update=norm.needs_title_update,
        needs_body_update=norm.needs_body_update,
        needs_epic_label=norm.needs_epic_label,
    ), []


def _plan_derived_parent(
    metadata: PlanMetadata, observed_parent: IssueRecord | None
) -> tuple[_env.PlanParentScope, list[str]]:
    persisted = metadata.parent_issue_number
    if observed_parent is None:
        if persisted is not None:
            return _placeholder_parent(
                metadata, source="derived", issue_number=persisted, operation="reuse"
            ), ["observation_incomplete:parent"]
        return _placeholder_parent(
            metadata,
            source="derived",
            issue_number=None,
            operation="create",
            needs_epic_label=True,
        ), []
    if persisted is not None and observed_parent.number != persisted:
        return _placeholder_parent(
            metadata, source="derived", issue_number=persisted, operation="reuse"
        ), ["parent_mismatch"]
    if (
        observed_parent.title != f"[EPIC] {metadata.title}"
        or PARENT_MARKER not in observed_parent.body
    ):
        return _placeholder_parent(
            metadata,
            source="derived",
            issue_number=observed_parent.number,
            operation="reuse",
        ), ["parent_identity_mismatch"]
    needs_label = EPIC_LABEL not in observed_parent.labels
    return _env.PlanParentScope(
        source="derived",
        issue_number=observed_parent.number,
        operation="reuse",
        title=observed_parent.title,
        body=observed_parent.body,
        labels=_labels_with_epic(observed_parent.labels, needs_label),
        needs_title_update=False,
        needs_body_update=False,
        needs_epic_label=needs_label,
    ), []


def _plan_parent_v2(
    metadata: PlanMetadata,
    validated_parent: int | None,
    observed_parent: IssueRecord | None,
) -> tuple[_env.PlanParentScope, list[str]]:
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


def _build_subtask_scope(
    task: SubTask,
    *,
    issue_num: int | None,
    has_existing: bool,
    template: str,
    repo_root: Path,
    parent_issue_number: int | None,
    dependencies_done: bool,
) -> _env.PlanSubtaskScope:
    return _env.PlanSubtaskScope(
        subtask_id=task.id,
        issue_number=issue_num,
        description=task.description,
        title=_issue_title(task),
        body=_build_subtask_issue_body(task, template, repo_root, parent_issue_number),
        footprint=tuple(normalize_footprint_path(p) for p in task.footprint),
        symbols=tuple(task.symbols),
        labels=_derive_labels(task, dependencies_done=dependencies_done),
        priority=task.priority,
        risk=bool(task.risk),
        depends_on=tuple(task.depends_on),
        operation="reuse" if has_existing else "create",
        has_existing_issue=has_existing,
    )


def _plan_subtasks_v2(
    subtasks: Sequence[SubTask],
    dag: DagResult,
    template: str,
    repo_root: Path,
    parent_issue_number: int | None,
    existing_index: Mapping[str, IssueRecord],
) -> tuple[
    tuple[_env.PlanSubtaskScope, ...],
    tuple[_env.PlanDependencyEdgeScope, ...],
    tuple[_env.ExistingChildIdentity, ...],
    list[str],
]:
    by_id = {s.id: s for s in subtasks}
    planned: list[_env.PlanSubtaskScope] = []
    issue_nums: dict[str, int | None] = {}
    existing_children: list[_env.ExistingChildIdentity] = []
    reasons: list[str] = []
    deps_done: dict[str, bool] = {}

    for sid in dag.topological_order:
        task = by_id[sid]
        existing = existing_index.get(sid)
        if task.issue_number is not None and existing is None:
            reasons.append(f"observation_incomplete:subtask:{sid}")
        elif (
            task.issue_number is not None
            and existing is not None
            and existing.number != task.issue_number
        ):
            reasons.append(f"subtask_mismatch:{sid}")
        has_existing = task.issue_number is not None or existing is not None
        issue_num = existing.number if existing is not None else task.issue_number
        if existing is not None:
            existing_children.append(_env.ExistingChildIdentity(sid, existing.number))
        issue_nums[sid] = issue_num
        all_deps_done = all(deps_done.get(dep, False) for dep in task.depends_on)
        deps_done[sid] = existing is not None and StatusLabel.DONE in existing.labels
        planned.append(
            _build_subtask_scope(
                task,
                issue_num=issue_num,
                has_existing=has_existing,
                template=template,
                repo_root=repo_root,
                parent_issue_number=parent_issue_number,
                dependencies_done=all_deps_done,
            )
        )
    edges = _build_dependency_edges(planned, issue_nums)
    return tuple(planned), edges, tuple(existing_children), reasons


def _build_dependency_edges(
    planned: Sequence[_env.PlanSubtaskScope], issue_nums: Mapping[str, int | None]
) -> tuple[_env.PlanDependencyEdgeScope, ...]:
    return tuple(
        _env.PlanDependencyEdgeScope(
            subtask_id=item.subtask_id,
            depends_on=dep,
            subtask_issue_number=item.issue_number,
            dependency_issue_number=issue_nums.get(dep),
        )
        for item in planned
        for dep in item.depends_on
    )


def _assemble_scope(  # noqa: PLR0913 - ApprovedPlanScope fields
    *,
    repo: str,
    metadata: PlanMetadata,
    parent: _env.PlanParentScope,
    planned: tuple[_env.PlanSubtaskScope, ...],
    edges: tuple[_env.PlanDependencyEdgeScope, ...],
    template: str,
    parent_snapshot: _env.ParentSnapshot,
    existing_children: tuple[_env.ExistingChildIdentity, ...],
    available_capabilities: tuple[str, ...],
) -> _env.ApprovedPlanScope:
    return _env.ApprovedPlanScope(
        repo=repo,
        parent=parent,
        subtasks=planned,
        dependency_edges=edges,
        manifest_inputs=_env.ManifestInputsScope(
            plan_format=_MANIFEST_FORMAT,
            title=metadata.title or parent.title.removeprefix("[EPIC] ").strip(),
            parent_issue_source=parent.source,
            parent_issue_number=parent.issue_number,
        ),
        template_sha256=_template_sha256(template),
        capabilities=_env.CapabilityContract(
            REQUIRED_CONNECTOR_CAPABILITIES, OPTIONAL_CONNECTOR_CAPABILITIES
        ),
        parent_snapshot=parent_snapshot,
        existing_children=existing_children,
        capability_observation=_env.CapabilityObservation(available_capabilities),
    )


def _parent_snapshot(parent: _env.ObservedParentIssue | None) -> _env.ParentSnapshot:
    if parent is None:
        return _env.ParentSnapshotAbsent(kind="absent")
    return _env.ParentSnapshotPresent(
        kind="present",
        number=parent.number,
        title=parent.title,
        body=parent.body,
        labels=parent.labels,
        state=parent.state,
    )


def _build_draft_preview(
    repo: str,
    metadata: PlanMetadata,
    subtasks: Sequence[SubTask],
    dag: DagResult,
    template: str,
    repo_root: Path,
    validated_parent: int | None,
) -> ConnectorPreviewResult:
    parent, _ = _plan_parent_v2(metadata, validated_parent, None)
    planned, edges, _, _ = _plan_subtasks_v2(
        subtasks, dag, template, repo_root, parent.issue_number, {}
    )
    tmp_scope = _assemble_scope(
        repo=repo,
        metadata=metadata,
        parent=parent,
        planned=planned,
        edges=edges,
        template=template,
        parent_snapshot=_env.ParentSnapshotAbsent(kind="absent"),
        existing_children=(),
        available_capabilities=(),
    )
    reasons = [issue.code for issue in preflight_parent_body_fit_v2(tmp_scope)]
    reasons.append("observation_required")
    return ConnectorDraftPreview(
        repo=repo,
        parent={
            "source": parent.source,
            "issue_number": parent.issue_number,
            "operation": parent.operation,
            "title": parent.title,
        },
        subtasks=tuple(
            {
                "subtask_id": s.subtask_id,
                "description": s.description,
                "title": s.title,
                "depends_on": list(s.depends_on),
                "priority": s.priority,
                "risk": s.risk,
            }
            for s in planned
        ),
        dependency_edges=tuple(
            {"subtask_id": e.subtask_id, "depends_on": e.depends_on} for e in edges
        ),
        blocking_reasons=tuple(dict.fromkeys(reasons)),
    )


def _check_parent_manifest_and_only(
    parent_rec: IssueRecord | None,
    raw_frontmatter: dict[str, Any] | None,
) -> list[str]:
    if parent_rec is None:
        return []
    reasons: list[str] = []
    if parent_rec.state != "OPEN":
        reasons.append("parent_closed")
    parsed, m_errs = _parse_manifest_blocks(
        parent_rec.body, "$.observation.parent.body"
    )
    if m_errs:
        reasons.extend(err.code for err in m_errs)
    elif parsed is not None:
        reasons.extend(
            err.code
            for err in _validate_manifest_schema(parsed, "$.observation.parent.body")
        )
    if raw_frontmatter is not None:
        for sid in parent_only_subtask_ids(parent_rec.body, raw_frontmatter):
            reasons.append(f"parent_only_subtask:{sid}")
    return reasons


def _check_observation_preconditions(
    target_repo: str,
    observation: _env.ObservationEnvelope,
    appr: ConnectorApprovalOptions,
) -> tuple[_env.CompleteObservation | None, list[str]]:
    reasons: list[str] = []
    if observation.repo != target_repo:
        reasons.append("repo_mismatch")
    if not isinstance(observation.observation, _env.CompleteObservation):
        obs = observation.observation
        reasons.append(f"observation_{obs.status}:{obs.reason_code}")
        return None, reasons
    if not appr.approved and not isinstance(observation.binding, _env.PreviewBinding):
        reasons.append("observation_binding_mismatch")
    missing_req = [
        c
        for c in REQUIRED_CONNECTOR_CAPABILITIES
        if c not in observation.observation.available_capabilities
    ]
    if missing_req:
        reasons.extend(f"missing_capability:{c}" for c in missing_req)
    return observation.observation, reasons


def _finalize_observed_preview(
    target_repo: str,
    scope: _env.ApprovedPlanScope,
    observation: _env.ObservationEnvelope,
    reasons: list[str],
    appr: ConnectorApprovalOptions,
) -> ConnectorPreviewResult:
    deduped = tuple(dict.fromkeys(reasons))
    if deduped:
        return ConnectorBlockedResult(repo=target_repo, blocking_reasons=deduped)
    digest = _env.compute_approval_digest(scope)
    if not appr.approved:
        return ConnectorPreviewEnvelope(approval_digest=digest, scope=scope)
    if appr.expected_digest is None:
        return ConnectorBlockedResult(
            repo=target_repo, blocking_reasons=("expected_digest_required",)
        )
    if appr.expected_digest != digest:
        return ConnectorBlockedResult(
            repo=target_repo, blocking_reasons=("approval_digest_mismatch",)
        )
    if (
        isinstance(observation.binding, _env.ApprovedBinding)
        and observation.binding.approval_digest != digest
    ):
        return ConnectorBlockedResult(
            repo=target_repo, blocking_reasons=("observation_binding_mismatch",)
        )
    return _env.ApprovedPlanEnvelope(
        schema_version=2,
        kind="approved_plan",
        approval_digest=digest,
        scope=scope,
    )


def build_connector_provision_plan(  # noqa: PLR0913 - keyword-only v2 envelope builder inputs
    *,
    repo: str,
    subtasks: Sequence[SubTask],
    metadata: PlanMetadata,
    dag: DagResult,
    template: str,
    repo_root: Path,
    validated_parent: int | None = None,
    observation: _env.ObservationEnvelope | None = None,
    approval: ConnectorApprovalOptions | None = None,
    raw_frontmatter: dict[str, Any] | None = None,
) -> ConnectorPreviewResult:
    """Build a v2 draft preview, approvable preview, or frozen ApprovedPlanEnvelope."""
    appr = approval or ConnectorApprovalOptions()
    target_repo = _validate_repo_slug(repo)
    _reject_adopted_children(subtasks)
    if observation is None:
        if appr.approved or appr.expected_digest is not None:
            return ConnectorBlockedResult(
                repo=target_repo, blocking_reasons=("observation_required",)
            )
        return _build_draft_preview(
            target_repo, metadata, subtasks, dag, template, repo_root, validated_parent
        )
    comp, obs_reasons = _check_observation_preconditions(target_repo, observation, appr)
    if comp is None:
        return ConnectorBlockedResult(
            repo=target_repo, blocking_reasons=tuple(dict.fromkeys(obs_reasons))
        )
    return _build_observed_preview(
        target_repo=target_repo,
        comp=comp,
        observation=observation,
        obs_reasons=obs_reasons,
        metadata=metadata,
        subtasks=subtasks,
        dag=dag,
        template=template,
        repo_root=repo_root,
        validated_parent=validated_parent,
        raw_frontmatter=raw_frontmatter,
        appr=appr,
    )


def _build_observed_preview(  # noqa: PLR0913 - observed v2 preview assembly inputs
    *,
    target_repo: str,
    comp: _env.CompleteObservation,
    observation: _env.ObservationEnvelope,
    obs_reasons: list[str],
    metadata: PlanMetadata,
    subtasks: Sequence[SubTask],
    dag: DagResult,
    template: str,
    repo_root: Path,
    validated_parent: int | None,
    raw_frontmatter: dict[str, Any] | None,
    appr: ConnectorApprovalOptions,
) -> ConnectorPreviewResult:
    parent_rec = _to_issue_record(comp.parent) if comp.parent is not None else None
    child_recs = tuple(_to_issue_record(c) for c in comp.children)
    parent, p_reasons = _plan_parent_v2(metadata, validated_parent, parent_rec)
    existing_index = index_sub_issues_by_subtask_id(child_recs)
    planned, edges, existing_children, s_reasons = _plan_subtasks_v2(
        subtasks, dag, template, repo_root, parent.issue_number, existing_index
    )
    scope = _assemble_scope(
        repo=target_repo,
        metadata=metadata,
        parent=parent,
        planned=planned,
        edges=edges,
        template=template,
        parent_snapshot=_parent_snapshot(comp.parent),
        existing_children=existing_children,
        available_capabilities=comp.available_capabilities,
    )
    all_reasons = [
        *obs_reasons,
        *p_reasons,
        *s_reasons,
        *_check_parent_manifest_and_only(parent_rec, raw_frontmatter),
        *(issue.code for issue in preflight_parent_body_fit_v2(scope)),
    ]
    return _finalize_observed_preview(
        target_repo, scope, observation, all_reasons, appr
    )
