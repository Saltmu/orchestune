"""L2 pure validation entry point and immutable validated state for connector v2."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal

import yaml

from orchestune.issue_parsing import (
    DECOMPOSITION_PLAN_BLOCK_PATTERN,
    PARENT_MARKER,
    backfill_parent_issue_number,
    embed_decomposition_plan_in_parent_body,
    normalize_newlines,
    parent_issue_number_from_body,
)
from orchestune.labels import EPIC_LABEL
from orchestune.provisioning import connector_envelope as _env
from orchestune.provisioning.plan import GITHUB_ISSUE_BODY_LIMIT
from orchestune.provisioning.plan_manifest import PROJECTED_ISSUE_NUMBER
from orchestune.provisioning.rendering import _subtask_id_from_body

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SUB_KEYS = frozenset(
    {"id", "description", "depends_on", "priority", "risk", "issue_number"}
)
_MANIFEST_WITH_SEP_RE = re.compile(
    r"\n?" + DECOMPOSITION_PLAN_BLOCK_PATTERN.pattern, re.DOTALL
)


@dataclass(frozen=True)
class ValidationIssue:
    code: str
    message: str
    path: str = "$"


@dataclass(frozen=True)
class ConnectorValidationFailure:
    issues: tuple[ValidationIssue, ...]
    ok: Literal[False] = False

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(i.code for i in self.issues))


@dataclass(frozen=True)
class ResolvedRelationshipGaps:
    missing_subtasks: tuple[str, ...]
    missing_sub_issues: tuple[str, ...]
    missing_blocked_by: tuple[tuple[str, str], ...]
    unsupported_sub_issues: tuple[str, ...]
    unsupported_blocked_by: tuple[tuple[str, str], ...]
    failed_relationships: tuple[_env.RelationshipOutcome, ...]


@dataclass(frozen=True)
class ValidatedConnectorState:
    plan: _env.ApprovedPlanEnvelope
    observation: _env.ObservationEnvelope
    complete_observation: _env.CompleteObservation
    expected_digest: str
    parent_issue_number: int | None
    parent: _env.ObservedParentIssue | None
    resolved_subtask_numbers: Mapping[str, int]
    reused_subtasks: tuple[str, ...]
    gaps: ResolvedRelationshipGaps
    sub_issue_degraded: bool
    blocked_by_degraded: bool
    projected_manifest_body: str | None
    ok: Literal[True] = True

    def __post_init__(self) -> None:
        if not isinstance(self.resolved_subtask_numbers, MappingProxyType):
            object.__setattr__(
                self,
                "resolved_subtask_numbers",
                MappingProxyType(dict(self.resolved_subtask_numbers)),
            )


ConnectorValidationResult = ValidatedConnectorState | ConnectorValidationFailure


def _issue(code: str, msg: str, path: str = "$") -> ValidationIssue:
    return ValidationIssue(code=code, message=msg, path=path)


def _allowed_prose_variants(base_body: str, target_has_manifest: bool) -> set[str]:
    base = _strip_manifest_exact(base_body)
    allowed = {base}
    if (
        target_has_manifest
        and base
        and not base.endswith("\n")
        and DECOMPOSITION_PLAN_BLOCK_PATTERN.search(normalize_newlines(base_body))
        is None
    ):
        allowed.add(base + "\n")
    return allowed


def _strip_manifest_exact(body: str) -> str:
    return _MANIFEST_WITH_SEP_RE.sub("", normalize_newlines(body))


def _parse_manifest_blocks(
    body: str, path: str
) -> tuple[dict[str, Any] | None, list[ValidationIssue]]:
    matches = list(DECOMPOSITION_PLAN_BLOCK_PATTERN.finditer(normalize_newlines(body)))
    if not matches:
        return None, []
    if len(matches) > 1:
        msg = f"found {len(matches)} decomposition plan blocks"
        return None, [_issue("manifest_duplicate_block", msg, path)]
    try:
        parsed = yaml.safe_load(matches[0].group(1))
    except yaml.YAMLError as exc:
        return None, [_issue("manifest_corrupted", f"invalid YAML: {exc}", path)]
    if not isinstance(parsed, dict):
        return None, [_issue("manifest_corrupted", "manifest must be a mapping", path)]
    return parsed, []


def _validate_manifest_subtasks(subs: Any, path: str) -> list[ValidationIssue]:
    if not isinstance(subs, list):
        return [_issue("manifest_corrupted", "subtasks must be a list", path)]
    errs: list[ValidationIssue] = []
    for i, item in enumerate(subs):
        ip = f"{path}[{i}]"
        if not isinstance(item, Mapping):
            errs.append(_issue("manifest_corrupted", "entry must be a mapping", ip))
        elif any(not isinstance(k, str) for k in item):
            errs.append(
                _issue("manifest_corrupted", "subtask keys must be strings", ip)
            )
        elif extra := sorted(set(item) - _SUB_KEYS):
            errs.append(_issue("manifest_unknown_subtask_key", f"{extra!r}", ip))
    return errs


def _validate_manifest_schema(
    manifest: Mapping[str, Any], path: str, *, require_all: bool = False
) -> list[ValidationIssue]:
    errs: list[ValidationIssue] = []
    if any(not isinstance(k, str) for k in manifest):
        errs.append(_issue("manifest_corrupted", "manifest keys must be strings", path))
        return errs
    if unknown := sorted(set(manifest) - _env.MANIFEST_TOP_LEVEL_KEYS):
        errs.append(_issue("manifest_unknown_key", f"{unknown!r}", path))
    if require_all and (
        missing := sorted(_env.MANIFEST_TOP_LEVEL_KEYS - set(manifest))
    ):
        errs.append(_issue("manifest_missing_key", f"{missing!r}", path))
    fmt = manifest.get("plan_format")
    if "plan_format" in manifest and fmt != "manifest-v1":
        errs.append(
            _issue("manifest_invalid_format", f"{fmt!r}", f"{path}.plan_format")
        )
    if "subtasks" in manifest:
        errs.extend(
            _validate_manifest_subtasks(manifest["subtasks"], f"{path}.subtasks")
        )
    return errs


def build_connector_manifest(
    scope: _env.ApprovedPlanScope,
    resolved: Mapping[str, int],
    *,
    parent_issue_number: int | None = None,
    use_projected_numbers: bool = False,
) -> dict[str, Any]:
    """Single source of truth for connector manifest-v1 generation from scope."""
    p_num = parent_issue_number or scope.manifest_inputs.parent_issue_number
    if p_num is None and use_projected_numbers:
        p_num = PROJECTED_ISSUE_NUMBER
    entries: list[dict[str, Any]] = []
    for sub in scope.subtasks:
        e: dict[str, Any] = {
            "id": sub.subtask_id,
            "description": sub.description,
            "depends_on": list(sub.depends_on),
            "priority": sub.priority,
            "risk": sub.risk,
        }
        num = resolved.get(sub.subtask_id, sub.issue_number)
        if num is not None:
            e["issue_number"] = num
        elif use_projected_numbers:
            e["issue_number"] = PROJECTED_ISSUE_NUMBER
        entries.append(e)
    return {
        "plan_format": scope.manifest_inputs.plan_format,
        "title": scope.manifest_inputs.title,
        "parent_issue_number": p_num,
        "parent_issue_source": scope.manifest_inputs.parent_issue_source,
        "subtasks": entries,
    }


def build_connector_manifest_body(
    parent_body: str,
    scope: _env.ApprovedPlanScope,
    resolved: Mapping[str, int],
    *,
    parent_issue_number: int | None = None,
    use_projected_numbers: bool = False,
) -> str:
    """Embed canonical connector manifest into parent body."""
    m = build_connector_manifest(
        scope,
        resolved,
        parent_issue_number=parent_issue_number,
        use_projected_numbers=use_projected_numbers,
    )
    return embed_decomposition_plan_in_parent_body(parent_body, m)


def check_parent_body_limit(body: str) -> bool:
    """Return True when body length <= GitHub's 65,536-character limit."""
    return len(body) <= GITHUB_ISSUE_BODY_LIMIT


def preflight_parent_body_fit_v2(
    scope: _env.ApprovedPlanScope,
) -> tuple[ValidationIssue, ...]:
    """Check 65,536-character limit for create and projected manifest sync bodies."""
    if scope.parent.operation == "create" and not check_parent_body_limit(
        scope.parent.body
    ):
        return (
            _issue("parent_body_exceeds_limit", f"{len(scope.parent.body)} > limit"),
        )
    proj = build_connector_manifest_body(
        scope.parent.body, scope, {}, use_projected_numbers=True
    )
    if not check_parent_body_limit(proj):
        return (_issue("parent_body_exceeds_limit", f"{len(proj)} > limit"),)
    return ()


def _check_digest_and_binding(
    plan: _env.ApprovedPlanEnvelope, obs: _env.ObservationEnvelope, expected: str | None
) -> list[ValidationIssue]:
    if not isinstance(expected, str) or not _SHA256_RE.fullmatch(expected):
        return [_issue("expected_digest_required", "64-char SHA-256 required")]
    errs: list[ValidationIssue] = []
    rec = _env.compute_approval_digest(plan.scope)
    if plan.approval_digest != rec:
        errs.append(_issue("approval_digest_mismatch", "plan digest != recomputed"))
    if expected != rec or expected != plan.approval_digest:
        errs.append(_issue("expected_digest_mismatch", "expected digest mismatch"))
    if not isinstance(obs.binding, _env.ApprovedBinding):
        errs.append(_issue("observation_binding_invalid", "binding must be approved"))
    elif obs.binding.approval_digest != rec:
        errs.append(_issue("observation_binding_mismatch", "binding digest mismatch"))
    if obs.repo != plan.scope.repo:
        errs.append(_issue("repo_mismatch", f"{obs.repo!r} != {plan.scope.repo!r}"))
    return errs


def _check_capabilities(
    scope: _env.ApprovedPlanScope, obs: _env.CompleteObservation
) -> list[ValidationIssue]:
    errs: list[ValidationIssue] = []
    req, opt = set(_env.REQUIRED_CAPABILITIES), set(_env.OPTIONAL_CAPABILITIES)
    if set(scope.capabilities.required) != req:
        errs.append(_issue("capability_contract_invalid", "required caps mismatch"))
    if not set(scope.capabilities.optional).issubset(opt):
        errs.append(_issue("capability_contract_invalid", "unknown optional caps"))
    if not req.issubset(set(scope.capability_observation.available)):
        errs.append(
            _issue("missing_capabilities_at_approval", "approval caps incomplete")
        )
    if missing := sorted(req - set(obs.available_capabilities)):
        errs.append(_issue("missing_capabilities", f"missing {missing!r}"))
    return errs


def _manifest_matches_planned_v2(
    manifest: Mapping[str, Any],
    scope: _env.ApprovedPlanScope,
    resolved: Mapping[str, int],
) -> bool:
    if set(manifest) != _env.MANIFEST_TOP_LEVEL_KEYS:
        return False
    exp = build_connector_manifest(
        scope, resolved, parent_issue_number=manifest.get("parent_issue_number")
    )
    if any(
        manifest.get(k) != exp[k]
        for k in ("plan_format", "title", "parent_issue_source")
    ):
        return False
    cur_subs, exp_subs = manifest.get("subtasks"), exp["subtasks"]
    if not isinstance(cur_subs, list) or len(cur_subs) != len(exp_subs):
        return False
    for c, e in zip(cur_subs, exp_subs, strict=True):
        if not isinstance(c, Mapping):
            return False
        if {k: v for k, v in c.items() if k != "issue_number"} != {
            k: v for k, v in e.items() if k != "issue_number"
        }:
            return False
        if (
            "issue_number" in c
            and "issue_number" in e
            and c["issue_number"] != e["issue_number"]
        ):
            return False
    return True


def _check_manifest_drift_v2(
    parent_body: str,
    snap_body: str | None,
    scope: _env.ApprovedPlanScope,
    resolved: Mapping[str, int],
) -> list[ValidationIssue]:
    cur, cur_err = _parse_manifest_blocks(parent_body, "$.observation.parent.body")
    if cur_err:
        return cur_err
    snap, snap_err = (
        _parse_manifest_blocks(snap_body, "$.scope.parent_snapshot.body")
        if snap_body is not None
        else (None, [])
    )
    if snap_err:
        return snap_err
    if cur is not None:
        if schema_err := _validate_manifest_schema(cur, "$.observation.parent.body"):
            return schema_err
        planned = {s.subtask_id for s in scope.subtasks}
        extra = [
            i["id"]
            for i in cur.get("subtasks", ())
            if isinstance(i, Mapping)
            and isinstance(i.get("id"), str)
            and i["id"] not in planned
        ]
        if extra:
            return [_issue("parent_only_subtasks", f"{extra!r}")]
    if snap is None and cur is None:
        return []
    if cur is None:
        return [_issue("manifest_missing_after_approval", "manifest disappeared")]
    if (snap is not None and cur == snap) or _manifest_matches_planned_v2(
        cur, scope, resolved
    ):
        return []
    return [_issue("manifest_externally_modified", "unplanned manifest change")]


def _check_parent_for_create(
    scope: _env.ApprovedPlanScope, obs: _env.CompleteObservation
) -> tuple[_env.ObservedParentIssue | None, list[ValidationIssue]]:
    if not isinstance(scope.parent_snapshot, _env.ParentSnapshotAbsent):
        return obs.parent, [_issue("invalid_parent_snapshot", "create requires absent")]
    rec = obs.parent_creation
    if isinstance(rec, _env.ParentCreationUnknown):
        return obs.parent, [_issue("parent_creation_unknown", rec.reason_code)]
    if isinstance(rec, _env.ParentCreationNotAttempted):
        if obs.parent is not None:
            return None, [
                _issue("parent_unexpected_candidate", "parent without record")
            ]
        return None, []
    assert isinstance(rec, _env.ParentCreationCreated)
    if obs.parent is None:
        return None, [
            _issue("parent_missing_after_creation", f"#{rec.issue_number} missing")
        ]
    p = obs.parent
    errs: list[ValidationIssue] = []
    if p.number != rec.issue_number:
        errs.append(_issue("parent_mismatch", f"#{p.number} != #{rec.issue_number}"))
    if p.state != "OPEN":
        errs.append(_issue("parent_closed", f"state {p.state}"))
    if p.title != scope.parent.title or PARENT_MARKER not in p.body:
        errs.append(_issue("parent_mismatch", "title or marker mismatch"))
    has_m = (
        DECOMPOSITION_PLAN_BLOCK_PATTERN.search(normalize_newlines(p.body)) is not None
    )
    if _strip_manifest_exact(p.body) not in _allowed_prose_variants(
        scope.parent.body, has_m
    ):
        errs.append(_issue("parent_externally_modified", "body drifted"))
    return p, errs


def _check_parent_for_existing(
    scope: _env.ApprovedPlanScope, obs: _env.CompleteObservation
) -> tuple[_env.ObservedParentIssue | None, list[ValidationIssue]]:
    snap = scope.parent_snapshot
    if not isinstance(snap, _env.ParentSnapshotPresent):
        return obs.parent, [
            _issue("expected_parent_snapshot_missing", "present required")
        ]
    if obs.parent is None:
        return None, [
            _issue("parent_missing_after_approval", f"#{snap.number} missing")
        ]
    p = obs.parent
    errs: list[ValidationIssue] = []
    if p.number != snap.number or (
        scope.parent.issue_number is not None and p.number != scope.parent.issue_number
    ):
        errs.append(_issue("parent_mismatch", f"#{p.number} != #{snap.number}"))
    if p.state != "OPEN" or snap.state != "OPEN":
        errs.append(_issue("parent_closed", f"state {p.state}"))
    titles = {snap.title} | (
        {scope.parent.title} if scope.parent.needs_title_update else set()
    )
    if p.title not in titles:
        errs.append(_issue("parent_externally_modified", "title drifted"))
    has_m = (
        DECOMPOSITION_PLAN_BLOCK_PATTERN.search(normalize_newlines(p.body)) is not None
    )
    bodies = _allowed_prose_variants(snap.body, has_m)
    if scope.parent.needs_body_update:
        bodies.update(_allowed_prose_variants(scope.parent.body, has_m))
    if _strip_manifest_exact(p.body) not in bodies:
        errs.append(_issue("parent_externally_modified", "body drifted"))
    labels = {frozenset(snap.labels)}
    if scope.parent.needs_epic_label:
        labels.add(frozenset({*snap.labels, EPIC_LABEL}))
    if frozenset(p.labels) not in labels:
        errs.append(_issue("parent_externally_modified", "labels drifted"))
    return p, errs


def _check_child_parent_link(
    sid: str,
    child: _env.ObservedChildIssue,
    exp_parent: int | None,
    sub_obs: _env.SubIssuesComplete | _env.RelationshipDiagnostic,
) -> list[ValidationIssue]:
    np = child.native_parent
    if isinstance(np, _env.NativeParentDiagnostic):
        return [
            _issue("native_parent_unreadable", f"{sid}: {np.status}:{np.reason_code}")
        ]
    if isinstance(np, _env.NativeParentPresent):
        errs: list[ValidationIssue] = []
        if exp_parent is not None and np.issue_number != exp_parent:
            errs.append(
                _issue(
                    "child_reparented", f"{sid}: #{np.issue_number} != #{exp_parent}"
                )
            )
        if (
            isinstance(sub_obs, _env.SubIssuesComplete)
            and exp_parent is not None
            and np.issue_number == exp_parent
            and child.number not in sub_obs.issue_numbers
        ):
            errs.append(_issue("native_parent_inconsistent", f"#{child.number} absent"))
        return errs
    assert isinstance(np, _env.NativeParentNone)
    errs = []
    if (
        isinstance(sub_obs, _env.SubIssuesComplete)
        and child.number in sub_obs.issue_numbers
    ):
        errs.append(
            _issue("native_parent_inconsistent", f"#{child.number} in sub_issues")
        )
    meta_p = parent_issue_number_from_body(child.body)
    if exp_parent is not None and meta_p is not None and meta_p != exp_parent:
        errs.append(
            _issue("subtask_parent_mismatch", f"{sid}: #{meta_p} != #{exp_parent}")
        )
    return errs


def _expected_child_body(sub: _env.PlanSubtaskScope, parent_number: int | None) -> str:
    if parent_number is None:
        return sub.body
    return backfill_parent_issue_number(sub.body, parent_number) or sub.body


def _match_one_subtask(
    sub: _env.PlanSubtaskScope,
    exp_num: int | None,
    by_id: Mapping[str, list[_env.ObservedChildIssue]],
    by_num: Mapping[int, _env.ObservedChildIssue],
    exp_parent: int | None,
    sub_obs: _env.SubIssuesComplete | _env.RelationshipDiagnostic,
) -> tuple[int | None, bool, list[ValidationIssue]]:
    matches = by_id.get(sub.subtask_id, [])
    if not matches:
        if exp_num is None:
            return None, True, []
        code = "subtask_unmatchable" if exp_num in by_num else "existing_child_missing"
        return None, False, [_issue(code, f"{sub.subtask_id} (#{exp_num})")]
    if len(matches) > 1:
        return None, False, [_issue("duplicate_subtask_matches", sub.subtask_id)]
    cand = matches[0]
    if exp_num is not None and cand.number != exp_num:
        return (
            None,
            False,
            [_issue("subtask_mismatch", f"#{cand.number} != #{exp_num}")],
        )
    errs = _check_child_parent_link(sub.subtask_id, cand, exp_parent, sub_obs)
    exp_body = _expected_child_body(sub, exp_parent)
    if (
        cand.title != sub.title
        or normalize_newlines(cand.body) != normalize_newlines(exp_body)
        or frozenset(cand.labels) != frozenset(sub.labels)
    ):
        errs.append(
            _issue("subtask_content_mismatch", f"{sub.subtask_id} (#{cand.number})")
        )
        return None, False, errs
    return cand.number, False, errs


def _match_children_v2(
    scope: _env.ApprovedPlanScope, obs: _env.CompleteObservation, exp_parent: int | None
) -> tuple[dict[str, int], tuple[str, ...], tuple[str, ...], list[ValidationIssue]]:
    by_id: dict[str, list[_env.ObservedChildIssue]] = {}
    by_num: dict[int, _env.ObservedChildIssue] = {}
    errs: list[ValidationIssue] = []
    for c in obs.children:
        if c.number in by_num:
            errs.append(_issue("duplicate_child_number", f"#{c.number}"))
        by_num[c.number] = c
        if sid := _subtask_id_from_body(c.body):
            by_id.setdefault(sid, []).append(c)
    existing = {e.subtask_id: e.issue_number for e in scope.existing_children}
    resolved: dict[str, int] = {}
    reused: list[str] = []
    missing: list[str] = []
    for sub in scope.subtasks:
        num, is_miss, m_errs = _match_one_subtask(
            sub,
            sub.issue_number or existing.get(sub.subtask_id),
            by_id,
            by_num,
            exp_parent,
            obs.sub_issues,
        )
        errs.extend(m_errs)
        if num is not None:
            resolved[sub.subtask_id] = num
            reused.append(sub.subtask_id)
        elif is_miss:
            missing.append(sub.subtask_id)
    return resolved, tuple(reused), tuple(missing), errs


def _outcome_key(o: _env.RelationshipOutcome) -> tuple[str, ...]:
    t = o.target
    return (
        ("sub_issue", t.subtask_id)
        if isinstance(t, _env.SubIssueOutcomeTarget)
        else ("blocked_by", t.subtask_id, t.depends_on)
    )


def _check_num(
    actual: int | None, resolved: Mapping[str, int], sid: str, path: str
) -> list[ValidationIssue]:
    if actual is not None and sid in resolved and actual != resolved[sid]:
        return [
            _issue(
                "outcome_issue_number_mismatch", f"#{actual} != #{resolved[sid]}", path
            )
        ]
    return []


def _check_one_outcome(
    o: _env.RelationshipOutcome,
    scope: _env.ApprovedPlanScope,
    obs: _env.CompleteObservation,
    resolved: Mapping[str, int],
    linked_subs: set[int],
    linked_blks: set[tuple[int, int]],
    path: str,
) -> list[ValidationIssue]:
    t = o.target
    if isinstance(t, _env.SubIssueOutcomeTarget):
        if t.subtask_id not in {s.subtask_id for s in scope.subtasks}:
            return [_issue("outcome_unknown_target", t.subtask_id, path)]
        errs = _check_num(t.issue_number, resolved, t.subtask_id, path)
        if (
            o.status == "linked"
            and isinstance(obs.sub_issues, _env.SubIssuesComplete)
            and t.subtask_id in resolved
            and resolved[t.subtask_id] not in linked_subs
        ):
            errs.append(_issue("outcome_live_contradiction", t.subtask_id, path))
        return errs
    assert isinstance(t, _env.BlockedByOutcomeTarget)
    if (t.subtask_id, t.depends_on) not in {
        (e.subtask_id, e.depends_on) for e in scope.dependency_edges
    }:
        return [
            _issue("outcome_unknown_target", f"{t.subtask_id}<-{t.depends_on}", path)
        ]
    errs = [
        *_check_num(t.issue_number, resolved, t.subtask_id, path),
        *_check_num(t.dependency_issue_number, resolved, t.depends_on, path),
    ]
    if (
        o.status == "linked"
        and isinstance(obs.blocked_by, _env.BlockedByComplete)
        and t.subtask_id in resolved
        and t.depends_on in resolved
        and (resolved[t.subtask_id], resolved[t.depends_on]) not in linked_blks
    ):
        errs.append(
            _issue(
                "outcome_live_contradiction", f"{t.subtask_id}<-{t.depends_on}", path
            )
        )
    return errs


def _live_sets(obs: _env.CompleteObservation) -> tuple[set[int], set[tuple[int, int]]]:
    subs = (
        set(obs.sub_issues.issue_numbers)
        if isinstance(obs.sub_issues, _env.SubIssuesComplete)
        else set()
    )
    blks = (
        {(e.issue_number, e.blocked_by_issue_number) for e in obs.blocked_by.edges}
        if isinstance(obs.blocked_by, _env.BlockedByComplete)
        else set()
    )
    return subs, blks


def _validate_and_index_outcomes(
    scope: _env.ApprovedPlanScope,
    obs: _env.CompleteObservation,
    resolved: Mapping[str, int],
) -> tuple[dict[tuple[str, ...], _env.RelationshipOutcome], list[ValidationIssue]]:
    errs: list[ValidationIssue] = []
    latest: dict[tuple[str, ...], _env.RelationshipOutcome] = {}
    linked_subs, linked_blks = _live_sets(obs)
    for idx, o in enumerate(obs.relationship_outcomes):
        path = f"$.observation.relationship_outcomes[{idx}]"
        if o.seq != idx + 1:
            errs.append(
                _issue("outcome_sequence_invalid", f"{o.seq} != {idx + 1}", path)
            )
        errs.extend(
            _check_one_outcome(o, scope, obs, resolved, linked_subs, linked_blks, path)
        )
        key = _outcome_key(o)
        prev = latest.get(key)
        if (
            prev
            and prev.status == o.status
            and prev.reason_code == o.reason_code
            and prev.status != "failed"
        ):
            errs.append(_issue("outcome_duplicate_event", f"{key!r}", path))
        latest[key] = o
    return latest, errs


def _classify_opt(
    rel: _env.SubIssuesComplete | _env.BlockedByComplete | _env.RelationshipDiagnostic,
    cap: str,
    caps: Sequence[str],
    path: str,
) -> tuple[bool, list[ValidationIssue]]:
    if isinstance(rel, _env.RelationshipDiagnostic):
        if rel.status == "unsupported":
            return True, []
        return False, [
            _issue("relationship_observation_incomplete", rel.reason_code, path)
        ]
    return cap not in caps, []


def _classify_kind(
    items: Sequence[tuple[Any, tuple[str, ...], bool]],
    degraded: bool,
    latest: Mapping[tuple[str, ...], _env.RelationshipOutcome],
) -> tuple[list[Any], list[Any], list[_env.RelationshipOutcome]]:
    miss, unsup, fail = [], [], []
    for item_id, key, linked in items:
        if linked:
            continue
        out = latest.get(key)
        if out is not None and out.status == "failed":
            fail.append(out)
            miss.append(item_id)
        elif (out is not None and out.status == "unsupported") or degraded:
            unsup.append(item_id)
        else:
            miss.append(item_id)
    return miss, unsup, fail


def _classify_gaps_v2(
    scope: _env.ApprovedPlanScope,
    obs: _env.CompleteObservation,
    resolved: Mapping[str, int],
    missing_subs: tuple[str, ...],
    latest: Mapping[tuple[str, ...], _env.RelationshipOutcome],
) -> tuple[ResolvedRelationshipGaps, bool, bool, list[ValidationIssue]]:
    sd, se = _classify_opt(
        obs.sub_issues, "sub_issue:write", obs.available_capabilities, "$.sub_issues"
    )
    bd, be = _classify_opt(
        obs.blocked_by, "blocked_by:write", obs.available_capabilities, "$.blocked_by"
    )
    l_subs, l_blks = _live_sets(obs)
    s_items = [
        (
            s.subtask_id,
            ("sub_issue", s.subtask_id),
            resolved.get(s.subtask_id) in l_subs,
        )
        for s in scope.subtasks
    ]
    b_items = [
        (
            (e.subtask_id, e.depends_on),
            ("blocked_by", e.subtask_id, e.depends_on),
            (resolved.get(e.subtask_id), resolved.get(e.depends_on)) in l_blks,
        )
        for e in scope.dependency_edges
    ]
    ms, us, fs = _classify_kind(s_items, sd, latest)
    mb, ub, fb = _classify_kind(b_items, bd, latest)
    gaps = ResolvedRelationshipGaps(
        missing_subs, tuple(ms), tuple(mb), tuple(us), tuple(ub), tuple([*fs, *fb])
    )
    return gaps, sd, bd, [*se, *be]


def _check_parent_and_children(
    scope: _env.ApprovedPlanScope, obs: _env.CompleteObservation
) -> tuple[
    _env.ObservedParentIssue | None,
    int | None,
    dict[str, int],
    tuple[str, ...],
    tuple[str, ...],
    list[ValidationIssue],
]:
    if scope.parent.operation == "create":
        parent, errs = _check_parent_for_create(scope, obs)
        snap_body = None
    else:
        parent, errs = _check_parent_for_existing(scope, obs)
        snap_body = (
            scope.parent_snapshot.body
            if isinstance(scope.parent_snapshot, _env.ParentSnapshotPresent)
            else None
        )
    p_num = parent.number if parent is not None else scope.parent.issue_number
    resolved, reused, missing, c_errs = _match_children_v2(scope, obs, p_num)
    errs.extend(c_errs)
    if parent is not None:
        errs.extend(_check_manifest_drift_v2(parent.body, snap_body, scope, resolved))
    return parent, p_num, resolved, reused, missing, errs


def validate_connector_envelopes(
    plan: _env.ApprovedPlanEnvelope,
    observation: _env.ObservationEnvelope,
    *,
    expected_digest: str | None,
) -> ConnectorValidationResult:
    """Validate approved plan + observation envelopes; return immutable state on success."""
    errs = _check_digest_and_binding(plan, observation, expected_digest)
    if not isinstance(observation.observation, _env.CompleteObservation):
        errs.append(
            _issue("observation_incomplete", observation.observation.reason_code)
        )
        return ConnectorValidationFailure(issues=tuple(errs))
    obs = observation.observation
    errs.extend(_check_capabilities(plan.scope, obs))
    errs.extend(preflight_parent_body_fit_v2(plan.scope))
    parent, p_num, resolved, reused, missing, pc_errs = _check_parent_and_children(
        plan.scope, obs
    )
    errs.extend(pc_errs)
    latest, o_errs = _validate_and_index_outcomes(plan.scope, obs, resolved)
    errs.extend(o_errs)
    gaps, sd, bd, g_errs = _classify_gaps_v2(plan.scope, obs, resolved, missing, latest)
    errs.extend(g_errs)
    proj = (
        build_connector_manifest_body(
            parent.body, plan.scope, resolved, parent_issue_number=parent.number
        )
        if parent is not None
        else None
    )
    if proj is not None and not check_parent_body_limit(proj):
        errs.append(_issue("parent_body_exceeds_limit", f"{len(proj)} > limit"))
    if errs:
        return ConnectorValidationFailure(issues=tuple(errs))
    assert expected_digest is not None
    return ValidatedConnectorState(
        plan,
        observation,
        obs,
        expected_digest,
        p_num,
        parent,
        MappingProxyType(resolved),
        reused,
        gaps,
        sd,
        bd,
        proj,
    )
