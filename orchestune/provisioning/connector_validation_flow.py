"""L2 pure v2 connector action selection, reconcile, and verify helpers."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from orchestune.issue_parsing import (
    DECOMPOSITION_PLAN_BLOCK_PATTERN,
    normalize_newlines,
)
from orchestune.labels import EPIC_LABEL
from orchestune.provisioning import connector_envelope as _env
from orchestune.provisioning.connector_validation import (
    ConnectorValidationFailure,
    ResolvedRelationshipGaps,
    ValidatedConnectorState,
    _allowed_prose_variants,
    _expected_child_body,
    _parse_manifest_blocks,
    _strip_manifest_exact,
    build_connector_manifest,
    validate_connector_envelopes,
)

RECONCILE_RESULT_KIND = "reconcile_result"
VERIFY_RESULT_KIND = "verify_result"


def _gaps_to_dict(gaps: ResolvedRelationshipGaps) -> dict[str, Any]:
    return {
        "missing_subtasks": list(gaps.missing_subtasks),
        "missing_sub_issues": list(gaps.missing_sub_issues),
        "missing_blocked_by": [
            {"subtask_id": sid, "depends_on": dep}
            for sid, dep in gaps.missing_blocked_by
        ],
        "unsupported_sub_issues": list(gaps.unsupported_sub_issues),
        "unsupported_blocked_by": [
            {"subtask_id": sid, "depends_on": dep}
            for sid, dep in gaps.unsupported_blocked_by
        ],
        "failed_relationships": [
            {
                "seq": item.seq,
                "kind": item.kind,
                "target": item.target.__dict__,
                "status": item.status,
                "reason_code": item.reason_code,
            }
            for item in gaps.failed_relationships
        ],
    }


@dataclass(frozen=True)
class ConnectorNextActionV2:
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
class ConnectorReconcileResultV2:
    repo: str
    status: str
    next_action: ConnectorNextActionV2 | None
    parent_issue_number: int | None
    resolved_subtask_numbers: Mapping[str, int]
    reused_subtasks: tuple[str, ...]
    gaps: ResolvedRelationshipGaps
    stop_reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": _env.CONNECTOR_ENVELOPE_SCHEMA_VERSION,
            "kind": RECONCILE_RESULT_KIND,
            "repo": self.repo,
            "status": self.status,
            "next_action": (
                self.next_action.to_dict() if self.next_action is not None else None
            ),
            "parent_issue_number": self.parent_issue_number,
            "resolved_subtask_numbers": dict(self.resolved_subtask_numbers),
            "reused_subtasks": list(self.reused_subtasks),
            "gaps": _gaps_to_dict(self.gaps),
            "stop_reasons": list(self.stop_reasons),
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)


@dataclass(frozen=True)
class ConnectorVerificationResultV2:
    repo: str
    classification: str
    parent_issue_number: int | None
    parent_body_preserved: bool
    manifest_present: bool
    registered_subtask_numbers: Mapping[str, int]
    gaps: ResolvedRelationshipGaps
    issues: tuple[str, ...]
    resume_point: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": _env.CONNECTOR_ENVELOPE_SCHEMA_VERSION,
            "kind": VERIFY_RESULT_KIND,
            "repo": self.repo,
            "classification": self.classification,
            "parent_issue_number": self.parent_issue_number,
            "parent_body_preserved": self.parent_body_preserved,
            "manifest_present": self.manifest_present,
            "registered_subtask_numbers": dict(self.registered_subtask_numbers),
            "gaps": _gaps_to_dict(self.gaps),
            "issues": list(self.issues),
            "resume_point": self.resume_point,
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)


_EMPTY_GAPS = ResolvedRelationshipGaps((), (), (), (), (), ())


def make_stopped_reconcile_result(
    stop_reasons: tuple[str, ...],
    *,
    repo: str = "",
    parent_issue_number: int | None = None,
) -> ConnectorReconcileResultV2:
    """Build a fail-closed stopped reconcile result with next_action=None."""
    return ConnectorReconcileResultV2(
        repo=repo,
        status="stopped",
        next_action=None,
        parent_issue_number=parent_issue_number,
        resolved_subtask_numbers=MappingProxyType({}),
        reused_subtasks=(),
        gaps=_EMPTY_GAPS,
        stop_reasons=stop_reasons,
    )


def make_incomplete_verify_result(
    issues: tuple[str, ...],
    *,
    repo: str = "",
    parent_issue_number: int | None = None,
) -> ConnectorVerificationResultV2:
    """Build a fail-closed incomplete verify result."""
    return ConnectorVerificationResultV2(
        repo=repo,
        classification="incomplete",
        parent_issue_number=parent_issue_number,
        parent_body_preserved=False,
        manifest_present=False,
        registered_subtask_numbers=MappingProxyType({}),
        gaps=_EMPTY_GAPS,
        issues=issues,
        resume_point=issues[0] if issues else None,
    )


def _select_parent_action_v2(
    state: ValidatedConnectorState,
) -> ConnectorNextActionV2 | None:
    p, parent = state.plan.scope.parent, state.parent
    if parent is None:
        return ConnectorNextActionV2(
            "create_parent", "parent", title=p.title, body=p.body, labels=p.labels
        )
    if p.operation == "normalize" and (
        (p.needs_title_update and parent.title != p.title)
        or (
            p.needs_body_update
            and _strip_manifest_exact(parent.body)
            not in _allowed_prose_variants(
                p.body,
                DECOMPOSITION_PLAN_BLOCK_PATTERN.search(normalize_newlines(parent.body))
                is not None,
            )
        )
    ):
        return ConnectorNextActionV2(
            "normalize_parent", "parent", parent.number, p.title, p.body, p.labels
        )
    if p.needs_epic_label and EPIC_LABEL not in parent.labels:
        return ConnectorNextActionV2(
            "add_parent_label", "parent", parent.number, labels=(EPIC_LABEL,)
        )
    return None


def _select_subtask_or_link_action_v2(
    state: ValidatedConnectorState,
) -> ConnectorNextActionV2 | None:
    if state.parent is None:
        return None
    pn, by_id, g = (
        state.parent.number,
        {s.subtask_id: s for s in state.plan.scope.subtasks},
        state.gaps,
    )
    if g.missing_subtasks:
        s = by_id[g.missing_subtasks[0]]
        return ConnectorNextActionV2(
            "create_subtask",
            s.subtask_id,
            title=s.title,
            body=_expected_child_body(s, pn),
            labels=s.labels,
            depends_on=s.depends_on,
            parent_issue_number=pn,
        )
    if g.missing_sub_issues:
        sid = g.missing_sub_issues[0]
        return ConnectorNextActionV2(
            "link_sub_issue",
            sid,
            state.resolved_subtask_numbers[sid],
            parent_issue_number=pn,
        )
    if g.missing_blocked_by:
        sid, dep = g.missing_blocked_by[0]
        return ConnectorNextActionV2(
            "link_blocked_by",
            f"{sid}<-{dep}",
            state.resolved_subtask_numbers[sid],
            depends_on=(dep,),
            dependency_issue_number=state.resolved_subtask_numbers[dep],
        )
    return None


def _select_sync_parent_action_v2(
    state: ValidatedConnectorState,
) -> ConnectorNextActionV2 | None:
    if state.parent is None or state.projected_manifest_body is None:
        return None
    if normalize_newlines(state.parent.body) == normalize_newlines(
        state.projected_manifest_body
    ):
        return None
    return ConnectorNextActionV2(
        "sync_parent_plan",
        "parent",
        state.parent.number,
        body=state.projected_manifest_body,
    )


def reconcile_connector_envelopes_v2(
    plan: _env.ApprovedPlanEnvelope,
    observation: _env.ObservationEnvelope,
    *,
    expected_digest: str | None,
) -> ConnectorReconcileResultV2:
    """Validate v2 envelopes and return at most one action from ValidatedConnectorState."""
    v = validate_connector_envelopes(plan, observation, expected_digest=expected_digest)
    if isinstance(v, ConnectorValidationFailure):
        return make_stopped_reconcile_result(
            v.codes,
            repo=plan.scope.repo,
            parent_issue_number=plan.scope.parent.issue_number,
        )
    action = (
        _select_parent_action_v2(v)
        or _select_subtask_or_link_action_v2(v)
        or _select_sync_parent_action_v2(v)
    )
    return ConnectorReconcileResultV2(
        v.plan.scope.repo,
        "ready" if action else "complete",
        action,
        v.parent_issue_number,
        v.resolved_subtask_numbers,
        v.reused_subtasks,
        v.gaps,
        (),
    )


def _check_body_preserved_v2(state: ValidatedConnectorState) -> bool:
    if state.parent is None:
        return False
    snap = state.plan.scope.parent_snapshot
    base_raw = (
        snap.body
        if isinstance(snap, _env.ParentSnapshotPresent)
        else state.plan.scope.parent.body
    )
    has_m = (
        DECOMPOSITION_PLAN_BLOCK_PATTERN.search(normalize_newlines(state.parent.body))
        is not None
    )
    allowed = _allowed_prose_variants(base_raw, has_m)
    if state.plan.scope.parent.needs_body_update:
        allowed.update(_allowed_prose_variants(state.plan.scope.parent.body, has_m))
    return _strip_manifest_exact(state.parent.body) in allowed


def _verify_resume_v2(state: ValidatedConnectorState, manifest_ok: bool) -> str | None:
    if (p_act := _select_parent_action_v2(state)) is not None:
        return p_act.kind
    g = state.gaps
    if g.missing_subtasks:
        return f"create_subtask:{g.missing_subtasks[0]}"
    if g.missing_sub_issues:
        return f"link_sub_issue:{g.missing_sub_issues[0]}"
    if g.missing_blocked_by:
        s, d = g.missing_blocked_by[0]
        return f"link_blocked_by:{s}<-{d}"
    return None if manifest_ok else "sync_parent_plan"


def _manifest_is_synced_v2(state: ValidatedConnectorState) -> bool:
    if state.parent is None:
        return False
    parsed, m_errs = _parse_manifest_blocks(
        state.parent.body, "$.observation.parent.body"
    )
    if m_errs or parsed is None:
        return False
    expected = build_connector_manifest(
        state.plan.scope,
        state.resolved_subtask_numbers,
        parent_issue_number=state.parent.number,
    )
    return parsed == expected


def _verify_classification_v2(
    g: ResolvedRelationshipGaps, issues: tuple[str, ...]
) -> str:
    if issues or g.missing_subtasks or g.missing_sub_issues or g.missing_blocked_by:
        return "incomplete"
    if g.unsupported_sub_issues or g.unsupported_blocked_by:
        return "degraded"
    return "complete"


def verify_connector_envelopes_v2(
    plan: _env.ApprovedPlanEnvelope,
    observation: _env.ObservationEnvelope,
    *,
    expected_digest: str | None,
) -> ConnectorVerificationResultV2:
    """Validate v2 envelopes and classify final state without emitting write actions."""
    v = validate_connector_envelopes(plan, observation, expected_digest=expected_digest)
    if isinstance(v, ConnectorValidationFailure):
        return make_incomplete_verify_result(
            v.codes,
            repo=plan.scope.repo,
            parent_issue_number=plan.scope.parent.issue_number,
        )
    body_ok, m_ok = _check_body_preserved_v2(v), _manifest_is_synced_v2(v)
    p_act = _select_parent_action_v2(v)
    issues = tuple(
        [
            *([f"parent_mutation_pending:{p_act.kind}"] if p_act is not None else []),
            *(
                ["parent_body_not_preserved"]
                if v.parent is not None and not body_ok
                else []
            ),
            *(["manifest_missing"] if not m_ok else []),
            *(["relationship_write_failed"] if v.gaps.failed_relationships else []),
        ]
    )
    return ConnectorVerificationResultV2(
        v.plan.scope.repo,
        _verify_classification_v2(v.gaps, issues),
        v.parent_issue_number,
        body_ok,
        m_ok,
        v.resolved_subtask_numbers,
        v.gaps,
        issues,
        _verify_resume_v2(v, m_ok),
    )
