"""L2 immutable v2 envelope types, strict JSON decoders, and canonical digest."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from typing import Any, Literal, TypeVar

CONNECTOR_ENVELOPE_PROTOCOL = "orchestune-connector-provisioning"
CONNECTOR_ENVELOPE_SCHEMA_VERSION = 2
APPROVED_PLAN_KIND = "approved_plan"
PREVIEW_PLAN_KIND = "preview"
DRAFT_PREVIEW_PLAN_KIND = "draft_preview"
OBSERVATION_KIND = "observation"
REQUIRED_CAPABILITIES: tuple[str, ...] = ("issue:read", "issue:write", "label:write")
OPTIONAL_CAPABILITIES: tuple[str, ...] = ("sub_issue:write", "blocked_by:write")
MANIFEST_TOP_LEVEL_KEYS: frozenset[str] = frozenset(
    {"plan_format", "title", "parent_issue_number", "parent_issue_source", "subtasks"}
)

_PARENT_SOURCES = ("derived", "adopted")
_PARENT_OPS = ("create", "normalize", "reuse")
_SUBTASK_OPS = ("create", "reuse")
_ISSUE_STATES = ("OPEN", "CLOSED")
_OUTCOME_STATUSES = ("linked", "unsupported", "failed")
_DIAG_STATUSES = ("unsupported", "incomplete", "failed")
_MANIFEST_FORMATS = ("manifest-v1",)
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_T = TypeVar("_T")


class EnvelopeDecodeError(ValueError):
    """Raised when a connector v2 envelope fails strict JSON or schema validation."""

    def __init__(self, message: str, *, code: str, path: str = "$") -> None:
        super().__init__(f"{path}: {message}")
        self.code = code
        self.path = path


def _err(msg: str, code: str, path: str = "$") -> EnvelopeDecodeError:
    return EnvelopeDecodeError(msg, code=code, path=path)


def _norm_nl(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _to_plain(val: Any) -> Any:
    if is_dataclass(val) and not isinstance(val, type):
        return {f.name: _to_plain(getattr(val, f.name)) for f in fields(val)}
    if isinstance(val, tuple | list):
        return [_to_plain(i) for i in val]
    return val


def _no_dup_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise _err(f"duplicate JSON key {k!r}", "duplicate_key", f"$.{k}")
        out[k] = v
    return out


def _bad_const(val: str) -> Any:
    raise _err(f"non-standard JSON constant {val!r}", "invalid_json")


def _parse_json(raw: str | bytes | bytearray) -> dict[str, Any]:
    if isinstance(raw, bytes | bytearray):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _err(f"invalid UTF-8: {exc}", "invalid_json") from exc
    elif isinstance(raw, str):
        text = raw
    else:
        raise _err("expected raw JSON str or bytes", "invalid_type")
    try:
        parsed = json.loads(
            text, object_pairs_hook=_no_dup_hook, parse_constant=_bad_const
        )
    except EnvelopeDecodeError:
        raise
    except json.JSONDecodeError as exc:
        raise _err(f"invalid JSON: {exc}", "invalid_json") from exc
    if not isinstance(parsed, dict):
        raise _err("envelope root must be a JSON object", "invalid_type")
    return parsed


def _keys(obj: Mapping[str, Any], req: Sequence[str], path: str) -> None:
    allowed = set(req)
    for k in req:
        if k not in obj:
            raise _err(f"missing required key {k!r}", "missing_key", f"{path}.{k}")
    for k in obj:
        if k not in allowed:
            raise _err(f"unknown key {k!r}", "unknown_key", f"{path}.{k}")


def _obj(v: Any, path: str) -> dict[str, Any]:
    if not isinstance(v, dict):
        raise _err("expected JSON object", "invalid_type", path)
    return v


def _arr(v: Any, path: str) -> list[Any]:
    if not isinstance(v, list):
        raise _err("expected JSON array", "invalid_type", path)
    return v


def _s(v: Any, path: str, *, ne: bool = False) -> str:
    if not isinstance(v, str):
        raise _err("expected string", "invalid_type", path)
    if ne and not v.strip():
        raise _err("string must not be empty", "invalid_value", path)
    return v


def _ns(v: Any, path: str, *, ne: bool = False) -> str | None:
    return None if v is None else _s(v, path, ne=ne)


def _b(v: Any, path: str) -> bool:
    if not isinstance(v, bool):
        raise _err("expected boolean", "invalid_type", path)
    return v


def _pi(v: Any, path: str) -> int:
    if not isinstance(v, int) or isinstance(v, bool):
        raise _err("expected positive integer", "invalid_type", path)
    if v <= 0:
        raise _err("expected positive integer", "invalid_type", path)
    return v


def _npi(v: Any, path: str) -> int | None:
    return None if v is None else _pi(v, path)


def _st(v: Any, path: str, *, ne: bool = False) -> tuple[str, ...]:
    return tuple(_s(x, f"{path}[{i}]", ne=ne) for i, x in enumerate(_arr(v, path)))


def _it(v: Any, path: str) -> tuple[int, ...]:
    return tuple(_pi(x, f"{path}[{i}]") for i, x in enumerate(_arr(v, path)))


def _en(v: Any, allowed: Sequence[str], path: str, code: str = "invalid_value") -> str:
    t = _s(v, path)
    if t not in allowed:
        raise _err(f"expected one of {allowed!r}, got {t!r}", code, path)
    return t


def _tag(obj: Mapping[str, Any], k: str, allowed: Sequence[str], path: str) -> str:
    if k not in obj:
        raise _err(f"missing required key {k!r}", "missing_key", f"{path}.{k}")
    return _en(obj[k], allowed, f"{path}.{k}", "invalid_variant")


def _repo(v: Any, path: str) -> str:
    t = _s(v, path, ne=True)
    if not _REPO_SLUG_RE.fullmatch(t):
        raise _err(f"expected 'owner/repo' slug, got {t!r}", "invalid_value", path)
    return t


def _sha(v: Any, path: str) -> str:
    t = _s(v, path)
    if not _SHA256_RE.fullmatch(t):
        raise _err("expected 64-char lowercase hex SHA-256", "invalid_value", path)
    return t


def _ver(obj: Mapping[str, Any]) -> Literal[2]:
    v = obj["schema_version"]
    if (
        not isinstance(v, int)
        or isinstance(v, bool)
        or v != CONNECTOR_ENVELOPE_SCHEMA_VERSION
    ):
        raise _err(
            f"unsupported schema_version {v!r}",
            "unsupported_version",
            "$.schema_version",
        )
    return 2


def _seq(v: Any, path: str, fn: Callable[[Any, str], _T]) -> tuple[_T, ...]:
    return tuple(fn(x, f"{path}[{i}]") for i, x in enumerate(_arr(v, path)))


# ---------------------------------------------------------------------------
# Immutable v2 envelope models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ParentSnapshotPresent:
    kind: Literal["present"]
    number: int
    title: str
    body: str
    labels: tuple[str, ...]
    state: str


@dataclass(frozen=True)
class ParentSnapshotAbsent:
    kind: Literal["absent"]


ParentSnapshot = ParentSnapshotPresent | ParentSnapshotAbsent


@dataclass(frozen=True)
class CapabilityContract:
    required: tuple[str, ...]
    optional: tuple[str, ...]


@dataclass(frozen=True)
class CapabilityObservation:
    available: tuple[str, ...]


@dataclass(frozen=True)
class PlanParentScope:
    source: str
    issue_number: int | None
    operation: str
    title: str
    body: str
    labels: tuple[str, ...]
    needs_title_update: bool
    needs_body_update: bool
    needs_epic_label: bool


@dataclass(frozen=True)
class PlanSubtaskScope:
    subtask_id: str
    issue_number: int | None
    description: str
    title: str
    body: str
    footprint: tuple[str, ...]
    symbols: tuple[str, ...]
    labels: tuple[str, ...]
    priority: str
    risk: bool
    depends_on: tuple[str, ...]
    operation: str
    has_existing_issue: bool


@dataclass(frozen=True)
class PlanDependencyEdgeScope:
    subtask_id: str
    depends_on: str
    subtask_issue_number: int | None
    dependency_issue_number: int | None


@dataclass(frozen=True)
class ManifestInputsScope:
    plan_format: str
    title: str
    parent_issue_source: str
    parent_issue_number: int | None


@dataclass(frozen=True)
class ExistingChildIdentity:
    subtask_id: str
    issue_number: int


@dataclass(frozen=True)
class ApprovedPlanScope:
    repo: str
    parent: PlanParentScope
    subtasks: tuple[PlanSubtaskScope, ...]
    dependency_edges: tuple[PlanDependencyEdgeScope, ...]
    manifest_inputs: ManifestInputsScope
    template_sha256: str
    capabilities: CapabilityContract
    parent_snapshot: ParentSnapshot
    existing_children: tuple[ExistingChildIdentity, ...]
    capability_observation: CapabilityObservation


@dataclass(frozen=True)
class ApprovedPlanEnvelope:
    """Immutable v2 envelope carrying an approved connector provisioning plan."""

    schema_version: Literal[2]
    kind: Literal["approved_plan"]
    approval_digest: str
    scope: ApprovedPlanScope

    def to_dict(self) -> dict[str, Any]:
        return _to_plain(self)  # type: ignore[no-any-return]


@dataclass(frozen=True)
class PreviewBinding:
    mode: Literal["preview"]


@dataclass(frozen=True)
class ApprovedBinding:
    mode: Literal["approved"]
    approval_digest: str


ObservationBinding = PreviewBinding | ApprovedBinding


@dataclass(frozen=True)
class NativeParentPresent:
    status: Literal["present"]
    issue_number: int


@dataclass(frozen=True)
class NativeParentNone:
    status: Literal["none"]


@dataclass(frozen=True)
class NativeParentDiagnostic:
    status: str
    reason_code: str
    detail: str | None = None


NativeParentState = NativeParentPresent | NativeParentNone | NativeParentDiagnostic


@dataclass(frozen=True)
class ObservedParentIssue:
    number: int
    title: str
    body: str
    labels: tuple[str, ...]
    state: str


@dataclass(frozen=True)
class ObservedChildIssue:
    number: int
    title: str
    body: str
    labels: tuple[str, ...]
    state: str
    native_parent: NativeParentState


@dataclass(frozen=True)
class BlockedByEdge:
    issue_number: int
    blocked_by_issue_number: int


@dataclass(frozen=True)
class SubIssuesComplete:
    status: Literal["complete"]
    issue_numbers: tuple[int, ...]


@dataclass(frozen=True)
class BlockedByComplete:
    status: Literal["complete"]
    edges: tuple[BlockedByEdge, ...]


@dataclass(frozen=True)
class RelationshipDiagnostic:
    status: str
    reason_code: str
    detail: str | None = None


SubIssuesObservation = SubIssuesComplete | RelationshipDiagnostic
BlockedByObservation = BlockedByComplete | RelationshipDiagnostic


@dataclass(frozen=True)
class ParentCreationNotAttempted:
    status: Literal["not_attempted"]


@dataclass(frozen=True)
class ParentCreationCreated:
    status: Literal["created"]
    issue_number: int


@dataclass(frozen=True)
class ParentCreationUnknown:
    status: Literal["unknown"]
    reason_code: str
    detail: str | None = None


ParentCreationRecord = (
    ParentCreationNotAttempted | ParentCreationCreated | ParentCreationUnknown
)


@dataclass(frozen=True)
class SubIssueOutcomeTarget:
    kind: Literal["sub_issue"]
    subtask_id: str
    issue_number: int | None


@dataclass(frozen=True)
class BlockedByOutcomeTarget:
    kind: Literal["blocked_by"]
    subtask_id: str
    depends_on: str
    issue_number: int | None
    dependency_issue_number: int | None


RelationshipOutcomeTarget = SubIssueOutcomeTarget | BlockedByOutcomeTarget


@dataclass(frozen=True)
class RelationshipOutcome:
    seq: int
    kind: str
    target: RelationshipOutcomeTarget
    status: str
    reason_code: str | None


@dataclass(frozen=True)
class CompleteObservation:
    status: Literal["complete"]
    parent: ObservedParentIssue | None
    children: tuple[ObservedChildIssue, ...]
    available_capabilities: tuple[str, ...]
    sub_issues: SubIssuesObservation
    blocked_by: BlockedByObservation
    relationship_outcomes: tuple[RelationshipOutcome, ...]
    parent_creation: ParentCreationRecord


@dataclass(frozen=True)
class IncompleteObservation:
    status: str
    reason_code: str
    detail: str | None = None


ObservationPayload = CompleteObservation | IncompleteObservation


@dataclass(frozen=True)
class ObservationEnvelope:
    """Immutable v2 envelope carrying host connector observation and history."""

    schema_version: Literal[2]
    kind: Literal["observation"]
    repo: str
    binding: ObservationBinding
    observation: ObservationPayload

    def to_dict(self) -> dict[str, Any]:
        return _to_plain(self)  # type: ignore[no-any-return]


# ---------------------------------------------------------------------------
# Canonicalization, digest, and serialization
# ---------------------------------------------------------------------------


def _cset(values: Sequence[str]) -> list[str]:
    return sorted(set(values))


def canonicalize_scope(scope: ApprovedPlanScope) -> dict[str, Any]:
    """Return canonical dict for digesting; preserves execution-order array order."""
    data: dict[str, Any] = _to_plain(scope)
    data["parent"]["body"] = _norm_nl(scope.parent.body)
    data["parent"]["labels"] = _cset(scope.parent.labels)
    for item, sub in zip(data["subtasks"], scope.subtasks, strict=True):
        item["body"] = _norm_nl(sub.body)
        for k in ("footprint", "symbols", "labels", "depends_on"):
            item[k] = _cset(getattr(sub, k))
    if isinstance(scope.parent_snapshot, ParentSnapshotPresent):
        data["parent_snapshot"]["body"] = _norm_nl(scope.parent_snapshot.body)
        data["parent_snapshot"]["labels"] = _cset(scope.parent_snapshot.labels)
    data["capabilities"] = {
        "required": _cset(scope.capabilities.required),
        "optional": _cset(scope.capabilities.optional),
    }
    data["capability_observation"] = {
        "available": _cset(scope.capability_observation.available)
    }
    return data


def compute_approval_digest(scope: ApprovedPlanScope) -> str:
    """Compute SHA-256 over protocol, schema_version, and canonicalized scope."""
    payload = {
        "protocol": CONNECTOR_ENVELOPE_PROTOCOL,
        "schema_version": CONNECTOR_ENVELOPE_SCHEMA_VERSION,
        "scope": canonicalize_scope(scope),
    }
    encoded = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def serialize_envelope(
    envelope: ApprovedPlanEnvelope | ObservationEnvelope, *, indent: int | None = 2
) -> str:
    """Serialize an immutable v2 envelope to canonical key-sorted JSON."""
    return json.dumps(
        envelope.to_dict(), sort_keys=True, ensure_ascii=False, indent=indent
    )


# ---------------------------------------------------------------------------
# Strict decoders: ApprovedPlanEnvelope
# ---------------------------------------------------------------------------


def _dec_snapshot(v: Any, p: str) -> ParentSnapshot:
    o = _obj(v, p)
    k = _tag(o, "kind", ("present", "absent"), p)
    if k == "absent":
        _keys(o, ("kind",), p)
        return ParentSnapshotAbsent(kind="absent")
    _keys(o, ("kind", "number", "title", "body", "labels", "state"), p)
    return ParentSnapshotPresent(
        kind="present",
        number=_pi(o["number"], f"{p}.number"),
        title=_s(o["title"], f"{p}.title", ne=True),
        body=_s(o["body"], f"{p}.body"),
        labels=_st(o["labels"], f"{p}.labels", ne=True),
        state=_en(o["state"], _ISSUE_STATES, f"{p}.state"),
    )


def _dec_plan_parent(v: Any, p: str) -> PlanParentScope:
    o = _obj(v, p)
    _keys(
        o,
        (
            "source",
            "issue_number",
            "operation",
            "title",
            "body",
            "labels",
            "needs_title_update",
            "needs_body_update",
            "needs_epic_label",
        ),
        p,
    )
    return PlanParentScope(
        source=_en(o["source"], _PARENT_SOURCES, f"{p}.source"),
        issue_number=_npi(o["issue_number"], f"{p}.issue_number"),
        operation=_en(o["operation"], _PARENT_OPS, f"{p}.operation"),
        title=_s(o["title"], f"{p}.title", ne=True),
        body=_s(o["body"], f"{p}.body"),
        labels=_st(o["labels"], f"{p}.labels", ne=True),
        needs_title_update=_b(o["needs_title_update"], f"{p}.needs_title_update"),
        needs_body_update=_b(o["needs_body_update"], f"{p}.needs_body_update"),
        needs_epic_label=_b(o["needs_epic_label"], f"{p}.needs_epic_label"),
    )


def _dec_subtask(v: Any, p: str) -> PlanSubtaskScope:
    o = _obj(v, p)
    _keys(
        o,
        (
            "subtask_id",
            "issue_number",
            "description",
            "title",
            "body",
            "footprint",
            "symbols",
            "labels",
            "priority",
            "risk",
            "depends_on",
            "operation",
            "has_existing_issue",
        ),
        p,
    )
    return PlanSubtaskScope(
        subtask_id=_s(o["subtask_id"], f"{p}.subtask_id", ne=True),
        issue_number=_npi(o["issue_number"], f"{p}.issue_number"),
        description=_s(o["description"], f"{p}.description"),
        title=_s(o["title"], f"{p}.title", ne=True),
        body=_s(o["body"], f"{p}.body"),
        footprint=_st(o["footprint"], f"{p}.footprint", ne=True),
        symbols=_st(o["symbols"], f"{p}.symbols", ne=True),
        labels=_st(o["labels"], f"{p}.labels", ne=True),
        priority=_s(o["priority"], f"{p}.priority", ne=True),
        risk=_b(o["risk"], f"{p}.risk"),
        depends_on=_st(o["depends_on"], f"{p}.depends_on", ne=True),
        operation=_en(o["operation"], _SUBTASK_OPS, f"{p}.operation"),
        has_existing_issue=_b(o["has_existing_issue"], f"{p}.has_existing_issue"),
    )


def _dec_edge(v: Any, p: str) -> PlanDependencyEdgeScope:
    o = _obj(v, p)
    _keys(
        o,
        ("subtask_id", "depends_on", "subtask_issue_number", "dependency_issue_number"),
        p,
    )
    return PlanDependencyEdgeScope(
        subtask_id=_s(o["subtask_id"], f"{p}.subtask_id", ne=True),
        depends_on=_s(o["depends_on"], f"{p}.depends_on", ne=True),
        subtask_issue_number=_npi(
            o["subtask_issue_number"], f"{p}.subtask_issue_number"
        ),
        dependency_issue_number=_npi(
            o["dependency_issue_number"], f"{p}.dependency_issue_number"
        ),
    )


def _dec_manifest_inputs(v: Any, p: str) -> ManifestInputsScope:
    o = _obj(v, p)
    _keys(o, ("plan_format", "title", "parent_issue_source", "parent_issue_number"), p)
    return ManifestInputsScope(
        plan_format=_en(o["plan_format"], _MANIFEST_FORMATS, f"{p}.plan_format"),
        title=_s(o["title"], f"{p}.title", ne=True),
        parent_issue_source=_en(
            o["parent_issue_source"], _PARENT_SOURCES, f"{p}.parent_issue_source"
        ),
        parent_issue_number=_npi(o["parent_issue_number"], f"{p}.parent_issue_number"),
    )


def _dec_cap_contract(v: Any, p: str) -> CapabilityContract:
    o = _obj(v, p)
    _keys(o, ("required", "optional"), p)
    return CapabilityContract(
        required=_st(o["required"], f"{p}.required", ne=True),
        optional=_st(o["optional"], f"{p}.optional", ne=True),
    )


def _dec_cap_obs(v: Any, p: str) -> CapabilityObservation:
    o = _obj(v, p)
    _keys(o, ("available",), p)
    return CapabilityObservation(
        available=_st(o["available"], f"{p}.available", ne=True)
    )


def _dec_existing_child(v: Any, p: str) -> ExistingChildIdentity:
    o = _obj(v, p)
    _keys(o, ("subtask_id", "issue_number"), p)
    return ExistingChildIdentity(
        subtask_id=_s(o["subtask_id"], f"{p}.subtask_id", ne=True),
        issue_number=_pi(o["issue_number"], f"{p}.issue_number"),
    )


def _dec_scope(v: Any, p: str) -> ApprovedPlanScope:
    o = _obj(v, p)
    _keys(
        o,
        (
            "repo",
            "parent",
            "subtasks",
            "dependency_edges",
            "manifest_inputs",
            "template_sha256",
            "capabilities",
            "parent_snapshot",
            "existing_children",
            "capability_observation",
        ),
        p,
    )
    return ApprovedPlanScope(
        repo=_repo(o["repo"], f"{p}.repo"),
        parent=_dec_plan_parent(o["parent"], f"{p}.parent"),
        subtasks=_seq(o["subtasks"], f"{p}.subtasks", _dec_subtask),
        dependency_edges=_seq(
            o["dependency_edges"], f"{p}.dependency_edges", _dec_edge
        ),
        manifest_inputs=_dec_manifest_inputs(
            o["manifest_inputs"], f"{p}.manifest_inputs"
        ),
        template_sha256=_sha(o["template_sha256"], f"{p}.template_sha256"),
        capabilities=_dec_cap_contract(o["capabilities"], f"{p}.capabilities"),
        parent_snapshot=_dec_snapshot(o["parent_snapshot"], f"{p}.parent_snapshot"),
        existing_children=_seq(
            o["existing_children"], f"{p}.existing_children", _dec_existing_child
        ),
        capability_observation=_dec_cap_obs(
            o["capability_observation"], f"{p}.capability_observation"
        ),
    )


def decode_approved_plan_envelope(raw: str | bytes | bytearray) -> ApprovedPlanEnvelope:
    """Strictly decode a raw JSON string/bytes into an immutable ApprovedPlanEnvelope."""
    o = _parse_json(raw)
    _keys(o, ("schema_version", "kind", "approval_digest", "scope"), "$")
    sv = _ver(o)
    k = _s(o["kind"], "$.kind")
    if k != APPROVED_PLAN_KIND:
        raise _err(
            f"expected kind {APPROVED_PLAN_KIND!r}, got {k!r}", "invalid_kind", "$.kind"
        )
    return ApprovedPlanEnvelope(
        schema_version=sv,
        kind="approved_plan",
        approval_digest=_sha(o["approval_digest"], "$.approval_digest"),
        scope=_dec_scope(o["scope"], "$.scope"),
    )


# ---------------------------------------------------------------------------
# Strict decoders: ObservationEnvelope
# ---------------------------------------------------------------------------


def _dec_binding(v: Any, p: str) -> ObservationBinding:
    o = _obj(v, p)
    m = _tag(o, "mode", ("preview", "approved"), p)
    if m == "preview":
        _keys(o, ("mode",), p)
        return PreviewBinding(mode="preview")
    _keys(o, ("mode", "approval_digest"), p)
    return ApprovedBinding(
        mode="approved",
        approval_digest=_sha(o["approval_digest"], f"{p}.approval_digest"),
    )


def _dec_native_parent(v: Any, p: str) -> NativeParentState:
    o = _obj(v, p)
    st = _tag(o, "status", ("present", "none", *_DIAG_STATUSES), p)
    if st == "present":
        _keys(o, ("status", "issue_number"), p)
        return NativeParentPresent(
            status="present", issue_number=_pi(o["issue_number"], f"{p}.issue_number")
        )
    if st == "none":
        _keys(o, ("status",), p)
        return NativeParentNone(status="none")
    _keys(o, ("status", "reason_code", "detail"), p)
    return NativeParentDiagnostic(
        status=st,
        reason_code=_s(o["reason_code"], f"{p}.reason_code", ne=True),
        detail=_ns(o["detail"], f"{p}.detail"),
    )


def _dec_obs_parent(v: Any, p: str) -> ObservedParentIssue | None:
    if v is None:
        return None
    o = _obj(v, p)
    _keys(o, ("number", "title", "body", "labels", "state"), p)
    return ObservedParentIssue(
        number=_pi(o["number"], f"{p}.number"),
        title=_s(o["title"], f"{p}.title", ne=True),
        body=_s(o["body"], f"{p}.body"),
        labels=_st(o["labels"], f"{p}.labels", ne=True),
        state=_en(o["state"], _ISSUE_STATES, f"{p}.state"),
    )


def _dec_obs_child(v: Any, p: str) -> ObservedChildIssue:
    o = _obj(v, p)
    _keys(o, ("number", "title", "body", "labels", "state", "native_parent"), p)
    return ObservedChildIssue(
        number=_pi(o["number"], f"{p}.number"),
        title=_s(o["title"], f"{p}.title", ne=True),
        body=_s(o["body"], f"{p}.body"),
        labels=_st(o["labels"], f"{p}.labels", ne=True),
        state=_en(o["state"], _ISSUE_STATES, f"{p}.state"),
        native_parent=_dec_native_parent(o["native_parent"], f"{p}.native_parent"),
    )


def _dec_blk_edge(v: Any, p: str) -> BlockedByEdge:
    o = _obj(v, p)
    _keys(o, ("issue_number", "blocked_by_issue_number"), p)
    return BlockedByEdge(
        issue_number=_pi(o["issue_number"], f"{p}.issue_number"),
        blocked_by_issue_number=_pi(
            o["blocked_by_issue_number"], f"{p}.blocked_by_issue_number"
        ),
    )


def _dec_rel_diag(o: Mapping[str, Any], st: str, p: str) -> RelationshipDiagnostic:
    _keys(o, ("status", "reason_code", "detail"), p)
    return RelationshipDiagnostic(
        status=st,
        reason_code=_s(o["reason_code"], f"{p}.reason_code", ne=True),
        detail=_ns(o["detail"], f"{p}.detail"),
    )


def _dec_sub_issues(v: Any, p: str) -> SubIssuesObservation:
    o = _obj(v, p)
    st = _tag(o, "status", ("complete", *_DIAG_STATUSES), p)
    if st == "complete":
        _keys(o, ("status", "issue_numbers"), p)
        return SubIssuesComplete(
            status="complete",
            issue_numbers=_it(o["issue_numbers"], f"{p}.issue_numbers"),
        )
    return _dec_rel_diag(o, st, p)


def _dec_blocked_by(v: Any, p: str) -> BlockedByObservation:
    o = _obj(v, p)
    st = _tag(o, "status", ("complete", *_DIAG_STATUSES), p)
    if st == "complete":
        _keys(o, ("status", "edges"), p)
        return BlockedByComplete(
            status="complete", edges=_seq(o["edges"], f"{p}.edges", _dec_blk_edge)
        )
    return _dec_rel_diag(o, st, p)


def _dec_parent_creation(v: Any, p: str) -> ParentCreationRecord:
    o = _obj(v, p)
    st = _tag(o, "status", ("not_attempted", "created", "unknown"), p)
    if st == "not_attempted":
        _keys(o, ("status",), p)
        return ParentCreationNotAttempted(status="not_attempted")
    if st == "created":
        _keys(o, ("status", "issue_number"), p)
        return ParentCreationCreated(
            status="created", issue_number=_pi(o["issue_number"], f"{p}.issue_number")
        )
    _keys(o, ("status", "reason_code", "detail"), p)
    return ParentCreationUnknown(
        status="unknown",
        reason_code=_s(o["reason_code"], f"{p}.reason_code", ne=True),
        detail=_ns(o["detail"], f"{p}.detail"),
    )


def _dec_outcome_target(v: Any, expected: str, p: str) -> RelationshipOutcomeTarget:
    o = _obj(v, p)
    tk = _tag(o, "kind", ("sub_issue", "blocked_by"), p)
    if tk != expected:
        raise _err(
            f"target.kind {tk!r} != outcome kind {expected!r}",
            "invalid_variant",
            f"{p}.kind",
        )
    if tk == "sub_issue":
        _keys(o, ("kind", "subtask_id", "issue_number"), p)
        return SubIssueOutcomeTarget(
            kind="sub_issue",
            subtask_id=_s(o["subtask_id"], f"{p}.subtask_id", ne=True),
            issue_number=_npi(o["issue_number"], f"{p}.issue_number"),
        )
    _keys(
        o,
        ("kind", "subtask_id", "depends_on", "issue_number", "dependency_issue_number"),
        p,
    )
    return BlockedByOutcomeTarget(
        kind="blocked_by",
        subtask_id=_s(o["subtask_id"], f"{p}.subtask_id", ne=True),
        depends_on=_s(o["depends_on"], f"{p}.depends_on", ne=True),
        issue_number=_npi(o["issue_number"], f"{p}.issue_number"),
        dependency_issue_number=_npi(
            o["dependency_issue_number"], f"{p}.dependency_issue_number"
        ),
    )


def _dec_outcome(v: Any, p: str) -> RelationshipOutcome:
    o = _obj(v, p)
    _keys(o, ("seq", "kind", "target", "status", "reason_code"), p)
    k = _tag(o, "kind", ("sub_issue", "blocked_by"), p)
    return RelationshipOutcome(
        seq=_pi(o["seq"], f"{p}.seq"),
        kind=k,
        target=_dec_outcome_target(o["target"], k, f"{p}.target"),
        status=_en(o["status"], _OUTCOME_STATUSES, f"{p}.status"),
        reason_code=_ns(o["reason_code"], f"{p}.reason_code", ne=True),
    )


def _dec_complete_obs(o: Mapping[str, Any], p: str) -> CompleteObservation:
    _keys(
        o,
        (
            "status",
            "parent",
            "children",
            "available_capabilities",
            "sub_issues",
            "blocked_by",
            "relationship_outcomes",
            "parent_creation",
        ),
        p,
    )
    return CompleteObservation(
        status="complete",
        parent=_dec_obs_parent(o["parent"], f"{p}.parent"),
        children=_seq(o["children"], f"{p}.children", _dec_obs_child),
        available_capabilities=_st(
            o["available_capabilities"], f"{p}.available_capabilities", ne=True
        ),
        sub_issues=_dec_sub_issues(o["sub_issues"], f"{p}.sub_issues"),
        blocked_by=_dec_blocked_by(o["blocked_by"], f"{p}.blocked_by"),
        relationship_outcomes=_seq(
            o["relationship_outcomes"], f"{p}.relationship_outcomes", _dec_outcome
        ),
        parent_creation=_dec_parent_creation(
            o["parent_creation"], f"{p}.parent_creation"
        ),
    )


def _dec_obs_payload(v: Any, p: str) -> ObservationPayload:
    o = _obj(v, p)
    st = _tag(o, "status", ("complete", *_DIAG_STATUSES), p)
    if st == "complete":
        return _dec_complete_obs(o, p)
    _keys(o, ("status", "reason_code", "detail"), p)
    return IncompleteObservation(
        status=st,
        reason_code=_s(o["reason_code"], f"{p}.reason_code", ne=True),
        detail=_ns(o["detail"], f"{p}.detail"),
    )


def decode_observation_envelope(raw: str | bytes | bytearray) -> ObservationEnvelope:
    """Strictly decode a raw JSON string/bytes into an immutable ObservationEnvelope."""
    o = _parse_json(raw)
    _keys(o, ("schema_version", "kind", "repo", "binding", "observation"), "$")
    sv = _ver(o)
    k = _s(o["kind"], "$.kind")
    if k != OBSERVATION_KIND:
        raise _err(
            f"expected kind {OBSERVATION_KIND!r}, got {k!r}", "invalid_kind", "$.kind"
        )
    return ObservationEnvelope(
        schema_version=sv,
        kind="observation",
        repo=_repo(o["repo"], "$.repo"),
        binding=_dec_binding(o["binding"], "$.binding"),
        observation=_dec_obs_payload(o["observation"], "$.observation"),
    )
