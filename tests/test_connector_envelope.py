"""Contract tests for L2 connector provisioning v2 envelopes and strict decoders."""

from __future__ import annotations

import copy
import json
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest

from orchestune.provisioning.connector_envelope import (
    APPROVED_PLAN_KIND,
    CONNECTOR_ENVELOPE_PROTOCOL,
    CONNECTOR_ENVELOPE_SCHEMA_VERSION,
    DRAFT_PREVIEW_PLAN_KIND,
    OBSERVATION_KIND,
    OPTIONAL_CAPABILITIES,
    PREVIEW_PLAN_KIND,
    REQUIRED_CAPABILITIES,
    ApprovedBinding,
    ApprovedPlanEnvelope,
    BlockedByComplete,
    CompleteObservation,
    EnvelopeDecodeError,
    IncompleteObservation,
    NativeParentDiagnostic,
    NativeParentNone,
    NativeParentPresent,
    ObservationEnvelope,
    ParentCreationCreated,
    ParentCreationNotAttempted,
    ParentCreationUnknown,
    ParentSnapshotAbsent,
    ParentSnapshotPresent,
    PreviewBinding,
    RelationshipDiagnostic,
    SubIssuesComplete,
    canonicalize_scope,
    compute_approval_digest,
    decode_approved_plan_envelope,
    decode_observation_envelope,
    serialize_envelope,
)

SAMPLE_TEMPLATE_SHA = "a" * 64
SAMPLE_DIGEST = "b" * 64


# ---------------------------------------------------------------------------
# Reusable v2 envelope fixtures (for A, B, and C)
# ---------------------------------------------------------------------------


def make_valid_plan_scope_dict(
    *, parent_snapshot_kind: str = "present"
) -> dict[str, Any]:
    snapshot: dict[str, Any]
    if parent_snapshot_kind == "present":
        snapshot = {
            "kind": "present",
            "number": 100,
            "title": "[EPIC] Demo parent",
            "body": "<!-- orchestune-parent -->\nParent body line 1\n",
            "labels": ["orchestune:epic"],
            "state": "OPEN",
        }
    else:
        snapshot = {"kind": "absent"}
    return {
        "repo": "owner/repo",
        "parent": {
            "source": "adopted" if parent_snapshot_kind == "present" else "derived",
            "issue_number": 100 if parent_snapshot_kind == "present" else None,
            "operation": "reuse" if parent_snapshot_kind == "present" else "create",
            "title": "[EPIC] Demo parent",
            "body": "<!-- orchestune-parent -->\nParent body line 1\n",
            "labels": ["orchestune:epic"],
            "needs_title_update": False,
            "needs_body_update": False,
            "needs_epic_label": False,
        },
        "subtasks": [
            {
                "subtask_id": "step-a",
                "issue_number": 101,
                "description": "First step",
                "title": "[FEAT] step-a: First step",
                "body": "Body for step-a\n",
                "footprint": ["orchestune/a.py"],
                "symbols": ["orchestune.a.func"],
                "labels": ["status:queued", "priority:medium"],
                "priority": "medium",
                "risk": False,
                "depends_on": [],
                "operation": "reuse",
                "has_existing_issue": True,
            },
            {
                "subtask_id": "step-b",
                "issue_number": None,
                "description": "Second step",
                "title": "[FEAT] step-b: Second step",
                "body": "Body for step-b\n",
                "footprint": ["orchestune/b.py"],
                "symbols": ["orchestune.b.func"],
                "labels": ["status:blocked", "priority:high"],
                "priority": "high",
                "risk": True,
                "depends_on": ["step-a"],
                "operation": "create",
                "has_existing_issue": False,
            },
        ],
        "dependency_edges": [
            {
                "subtask_id": "step-b",
                "depends_on": "step-a",
                "subtask_issue_number": None,
                "dependency_issue_number": 101,
            }
        ],
        "manifest_inputs": {
            "plan_format": "manifest-v1",
            "title": "Demo parent",
            "parent_issue_source": (
                "adopted" if parent_snapshot_kind == "present" else "derived"
            ),
            "parent_issue_number": 100 if parent_snapshot_kind == "present" else None,
        },
        "template_sha256": SAMPLE_TEMPLATE_SHA,
        "capabilities": {
            "required": list(REQUIRED_CAPABILITIES),
            "optional": list(OPTIONAL_CAPABILITIES),
        },
        "parent_snapshot": snapshot,
        "existing_children": [{"subtask_id": "step-a", "issue_number": 101}],
        "capability_observation": {
            "available": [*REQUIRED_CAPABILITIES, *OPTIONAL_CAPABILITIES]
        },
    }


def make_valid_approved_plan_dict(
    *, parent_snapshot_kind: str = "present"
) -> dict[str, Any]:
    return {
        "schema_version": CONNECTOR_ENVELOPE_SCHEMA_VERSION,
        "kind": APPROVED_PLAN_KIND,
        "approval_digest": SAMPLE_DIGEST,
        "scope": make_valid_plan_scope_dict(parent_snapshot_kind=parent_snapshot_kind),
    }


def make_valid_observation_dict(
    *,
    binding_mode: str = "approved",
    obs_status: str = "complete",
    native_parent_status: str = "present",
    sub_issues_status: str = "complete",
    blocked_by_status: str = "complete",
    parent_creation_status: str = "not_attempted",
    outcomes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    binding: dict[str, Any]
    if binding_mode == "preview":
        binding = {"mode": "preview"}
    else:
        binding = {"mode": "approved", "approval_digest": SAMPLE_DIGEST}

    if obs_status != "complete":
        observation: dict[str, Any] = {
            "status": obs_status,
            "reason_code": f"obs_{obs_status}",
            "detail": f"detail for {obs_status}",
        }
    else:
        if native_parent_status == "present":
            native_parent: dict[str, Any] = {"status": "present", "issue_number": 100}
        elif native_parent_status == "none":
            native_parent = {"status": "none"}
        else:
            native_parent = {
                "status": native_parent_status,
                "reason_code": f"np_{native_parent_status}",
                "detail": None,
            }

        sub_issues: dict[str, Any] = (
            {"status": "complete", "issue_numbers": [101]}
            if sub_issues_status == "complete"
            else {
                "status": sub_issues_status,
                "reason_code": f"sub_{sub_issues_status}",
                "detail": "diag",
            }
        )
        blocked_by: dict[str, Any] = (
            {
                "status": "complete",
                "edges": [{"issue_number": 102, "blocked_by_issue_number": 101}],
            }
            if blocked_by_status == "complete"
            else {
                "status": blocked_by_status,
                "reason_code": f"blk_{blocked_by_status}",
                "detail": "diag",
            }
        )
        if parent_creation_status == "not_attempted":
            parent_creation: dict[str, Any] = {"status": "not_attempted"}
        elif parent_creation_status == "created":
            parent_creation = {"status": "created", "issue_number": 100}
        else:
            parent_creation = {
                "status": "unknown",
                "reason_code": "timeout",
                "detail": "response lost",
            }
        observation = {
            "status": "complete",
            "parent": {
                "number": 100,
                "title": "[EPIC] Demo parent",
                "body": "<!-- orchestune-parent -->\nParent body line 1\n",
                "labels": ["orchestune:epic"],
                "state": "OPEN",
            },
            "children": [
                {
                    "number": 101,
                    "title": "[FEAT] step-a: First step",
                    "body": "Body for step-a\n",
                    "labels": ["status:queued", "priority:medium"],
                    "state": "OPEN",
                    "native_parent": native_parent,
                }
            ],
            "available_capabilities": [*REQUIRED_CAPABILITIES, *OPTIONAL_CAPABILITIES],
            "sub_issues": sub_issues,
            "blocked_by": blocked_by,
            "relationship_outcomes": outcomes if outcomes is not None else [],
            "parent_creation": parent_creation,
        }

    return {
        "schema_version": CONNECTOR_ENVELOPE_SCHEMA_VERSION,
        "kind": OBSERVATION_KIND,
        "repo": "owner/repo",
        "binding": binding,
        "observation": observation,
    }


def _dump(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Valid round-trip & immutability tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("snapshot_kind", ["present", "absent"])
def test_approved_plan_round_trip_and_immutability(snapshot_kind: str) -> None:
    raw = _dump(make_valid_approved_plan_dict(parent_snapshot_kind=snapshot_kind))
    env = decode_approved_plan_envelope(raw)
    assert isinstance(env, ApprovedPlanEnvelope)
    assert env.schema_version == 2
    assert env.kind == APPROVED_PLAN_KIND
    if snapshot_kind == "present":
        assert isinstance(env.scope.parent_snapshot, ParentSnapshotPresent)
    else:
        assert isinstance(env.scope.parent_snapshot, ParentSnapshotAbsent)

    serialized = serialize_envelope(env)
    redecoded = decode_approved_plan_envelope(serialized)
    assert redecoded == env

    # Deep immutability check
    with pytest.raises(FrozenInstanceError):
        env.approval_digest = "c" * 64  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        env.scope.repo = "other/repo"  # type: ignore[misc]
    assert isinstance(env.scope.subtasks, tuple)
    assert isinstance(env.scope.parent.labels, tuple)


@pytest.mark.parametrize("binding_mode", ["preview", "approved"])
@pytest.mark.parametrize(
    "obs_status", ["complete", "unsupported", "incomplete", "failed"]
)
def test_observation_variants_round_trip(binding_mode: str, obs_status: str) -> None:
    raw = _dump(
        make_valid_observation_dict(binding_mode=binding_mode, obs_status=obs_status)
    ).encode("utf-8")
    env = decode_observation_envelope(raw)
    assert isinstance(env, ObservationEnvelope)
    assert env.kind == OBSERVATION_KIND
    assert isinstance(
        env.binding, PreviewBinding if binding_mode == "preview" else ApprovedBinding
    )
    if obs_status == "complete":
        assert isinstance(env.observation, CompleteObservation)
    else:
        assert isinstance(env.observation, IncompleteObservation)
        assert env.observation.status == obs_status
    assert decode_observation_envelope(serialize_envelope(env)) == env


@pytest.mark.parametrize(
    "np_status,expected_cls",
    [
        ("present", NativeParentPresent),
        ("none", NativeParentNone),
        ("unsupported", NativeParentDiagnostic),
        ("incomplete", NativeParentDiagnostic),
        ("failed", NativeParentDiagnostic),
    ],
)
def test_native_parent_variants(np_status: str, expected_cls: type) -> None:
    env = decode_observation_envelope(
        _dump(make_valid_observation_dict(native_parent_status=np_status))
    )
    assert isinstance(env.observation, CompleteObservation)
    assert isinstance(env.observation.children[0].native_parent, expected_cls)


@pytest.mark.parametrize(
    "sub_status,blk_status",
    [
        ("complete", "complete"),
        ("unsupported", "unsupported"),
        ("incomplete", "failed"),
        ("failed", "incomplete"),
    ],
)
def test_relationship_observation_variants(sub_status: str, blk_status: str) -> None:
    env = decode_observation_envelope(
        _dump(
            make_valid_observation_dict(
                sub_issues_status=sub_status, blocked_by_status=blk_status
            )
        )
    )
    assert isinstance(env.observation, CompleteObservation)
    assert isinstance(
        env.observation.sub_issues,
        SubIssuesComplete if sub_status == "complete" else RelationshipDiagnostic,
    )
    assert isinstance(
        env.observation.blocked_by,
        BlockedByComplete if blk_status == "complete" else RelationshipDiagnostic,
    )


@pytest.mark.parametrize(
    "pc_status,expected_cls",
    [
        ("not_attempted", ParentCreationNotAttempted),
        ("created", ParentCreationCreated),
        ("unknown", ParentCreationUnknown),
    ],
)
def test_parent_creation_variants(pc_status: str, expected_cls: type) -> None:
    env = decode_observation_envelope(
        _dump(make_valid_observation_dict(parent_creation_status=pc_status))
    )
    assert isinstance(env.observation, CompleteObservation)
    assert isinstance(env.observation.parent_creation, expected_cls)


def test_relationship_outcomes_round_trip() -> None:
    outcomes = [
        {
            "seq": 1,
            "kind": "sub_issue",
            "target": {
                "kind": "sub_issue",
                "subtask_id": "step-a",
                "issue_number": 101,
            },
            "status": "linked",
            "reason_code": None,
        },
        {
            "seq": 2,
            "kind": "blocked_by",
            "target": {
                "kind": "blocked_by",
                "subtask_id": "step-b",
                "depends_on": "step-a",
                "issue_number": 102,
                "dependency_issue_number": 101,
            },
            "status": "failed",
            "reason_code": "api_timeout",
        },
    ]
    env = decode_observation_envelope(
        _dump(make_valid_observation_dict(outcomes=outcomes))
    )
    assert decode_observation_envelope(serialize_envelope(env)) == env


# ---------------------------------------------------------------------------
# Strict rejection: missing keys, unknown keys, duplicate keys, bad types
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        ("schema_version",),
        ("kind",),
        ("approval_digest",),
        ("scope",),
        ("scope", "repo"),
        ("scope", "parent"),
        ("scope", "parent", "source"),
        ("scope", "parent", "issue_number"),
        ("scope", "parent", "operation"),
        ("scope", "parent", "title"),
        ("scope", "parent", "body"),
        ("scope", "parent", "labels"),
        ("scope", "parent", "needs_title_update"),
        ("scope", "parent", "needs_body_update"),
        ("scope", "parent", "needs_epic_label"),
        ("scope", "subtasks"),
        ("scope", "subtasks", 0, "subtask_id"),
        ("scope", "subtasks", 0, "issue_number"),
        ("scope", "subtasks", 0, "description"),
        ("scope", "subtasks", 0, "title"),
        ("scope", "subtasks", 0, "body"),
        ("scope", "subtasks", 0, "footprint"),
        ("scope", "subtasks", 0, "symbols"),
        ("scope", "subtasks", 0, "labels"),
        ("scope", "subtasks", 0, "priority"),
        ("scope", "subtasks", 0, "risk"),
        ("scope", "subtasks", 0, "depends_on"),
        ("scope", "subtasks", 0, "operation"),
        ("scope", "subtasks", 0, "has_existing_issue"),
        ("scope", "dependency_edges"),
        ("scope", "dependency_edges", 0, "subtask_id"),
        ("scope", "dependency_edges", 0, "depends_on"),
        ("scope", "dependency_edges", 0, "subtask_issue_number"),
        ("scope", "dependency_edges", 0, "dependency_issue_number"),
        ("scope", "manifest_inputs"),
        ("scope", "manifest_inputs", "plan_format"),
        ("scope", "manifest_inputs", "title"),
        ("scope", "manifest_inputs", "parent_issue_source"),
        ("scope", "manifest_inputs", "parent_issue_number"),
        ("scope", "template_sha256"),
        ("scope", "capabilities"),
        ("scope", "capabilities", "required"),
        ("scope", "capabilities", "optional"),
        ("scope", "parent_snapshot"),
        ("scope", "parent_snapshot", "kind"),
        ("scope", "parent_snapshot", "number"),
        ("scope", "parent_snapshot", "title"),
        ("scope", "parent_snapshot", "body"),
        ("scope", "parent_snapshot", "labels"),
        ("scope", "parent_snapshot", "state"),
        ("scope", "existing_children"),
        ("scope", "existing_children", 0, "subtask_id"),
        ("scope", "existing_children", 0, "issue_number"),
        ("scope", "capability_observation"),
        ("scope", "capability_observation", "available"),
    ],
)
def test_approved_plan_rejects_missing_required_fields(path: tuple[Any, ...]) -> None:
    data = make_valid_approved_plan_dict()
    cur: Any = data
    for key in path[:-1]:
        cur = cur[key]
    del cur[path[-1]]
    with pytest.raises(EnvelopeDecodeError) as exc_info:
        decode_approved_plan_envelope(_dump(data))
    assert exc_info.value.code == "missing_key"


@pytest.mark.parametrize(
    "path",
    [
        ("schema_version",),
        ("kind",),
        ("repo",),
        ("binding",),
        ("binding", "mode"),
        ("binding", "approval_digest"),
        ("observation",),
        ("observation", "status"),
        ("observation", "parent"),
        ("observation", "parent", "number"),
        ("observation", "parent", "title"),
        ("observation", "parent", "body"),
        ("observation", "parent", "labels"),
        ("observation", "parent", "state"),
        ("observation", "children"),
        ("observation", "children", 0, "number"),
        ("observation", "children", 0, "title"),
        ("observation", "children", 0, "body"),
        ("observation", "children", 0, "labels"),
        ("observation", "children", 0, "state"),
        ("observation", "children", 0, "native_parent"),
        ("observation", "available_capabilities"),
        ("observation", "sub_issues"),
        ("observation", "sub_issues", "issue_numbers"),
        ("observation", "blocked_by"),
        ("observation", "blocked_by", "edges"),
        ("observation", "relationship_outcomes"),
        ("observation", "parent_creation"),
    ],
)
def test_observation_rejects_missing_required_fields(path: tuple[Any, ...]) -> None:
    data = make_valid_observation_dict()
    cur: Any = data
    for key in path[:-1]:
        cur = cur[key]
    del cur[path[-1]]
    with pytest.raises(EnvelopeDecodeError) as exc_info:
        decode_observation_envelope(_dump(data))
    assert exc_info.value.code == "missing_key"


@pytest.mark.parametrize(
    "extra_key",
    ["approved", "status", "operations", "blocking_reasons", "unexpected"],
)
def test_approved_plan_rejects_unknown_and_derived_root_keys(extra_key: str) -> None:
    data = make_valid_approved_plan_dict()
    data[extra_key] = True
    with pytest.raises(EnvelopeDecodeError) as exc_info:
        decode_approved_plan_envelope(_dump(data))
    assert exc_info.value.code == "unknown_key"


@pytest.mark.parametrize(
    "bad_kind", [PREVIEW_PLAN_KIND, DRAFT_PREVIEW_PLAN_KIND, "other"]
)
def test_approved_plan_decoder_rejects_non_approved_kinds(bad_kind: str) -> None:
    data = make_valid_approved_plan_dict()
    data["kind"] = bad_kind
    with pytest.raises(EnvelopeDecodeError) as exc_info:
        decode_approved_plan_envelope(_dump(data))
    assert exc_info.value.code == "invalid_kind"


@pytest.mark.parametrize("bad_version", [1, 3, "2", True, None, 2.0])
def test_rejects_unsupported_schema_version(bad_version: Any) -> None:
    plan = make_valid_approved_plan_dict()
    plan["schema_version"] = bad_version
    with pytest.raises(EnvelopeDecodeError) as exc_info:
        decode_approved_plan_envelope(_dump(plan))
    assert exc_info.value.code == "unsupported_version"

    obs = make_valid_observation_dict()
    obs["schema_version"] = bad_version
    with pytest.raises(EnvelopeDecodeError) as exc_info:
        decode_observation_envelope(_dump(obs))
    assert exc_info.value.code == "unsupported_version"


@pytest.mark.parametrize("bad_num", [True, False, "100", 0, -5, 1.5, None])
def test_rejects_invalid_issue_number_types(bad_num: Any) -> None:
    data = make_valid_approved_plan_dict()
    data["scope"]["parent_snapshot"]["number"] = bad_num
    with pytest.raises(EnvelopeDecodeError) as exc_info:
        decode_approved_plan_envelope(_dump(data))
    assert exc_info.value.code == "invalid_type"


def test_rejects_duplicate_json_keys_at_root_and_nested() -> None:
    raw_root = (
        '{"schema_version": 2, "schema_version": 2, '
        '"kind": "approved_plan", "approval_digest": "'
        + SAMPLE_DIGEST
        + '", "scope": {}}'
    )
    with pytest.raises(EnvelopeDecodeError) as exc_info:
        decode_approved_plan_envelope(raw_root)
    assert exc_info.value.code == "duplicate_key"

    raw_nested = _dump(make_valid_observation_dict()).replace(
        '"mode": "approved"', '"mode": "approved", "mode": "preview"'
    )
    with pytest.raises(EnvelopeDecodeError) as exc_info:
        decode_observation_envelope(raw_nested)
    assert exc_info.value.code == "duplicate_key"


def test_rejects_variant_violations() -> None:
    # absent snapshot with extra field
    plan = make_valid_approved_plan_dict(parent_snapshot_kind="absent")
    plan["scope"]["parent_snapshot"]["number"] = 100
    with pytest.raises(EnvelopeDecodeError) as exc_info:
        decode_approved_plan_envelope(_dump(plan))
    assert exc_info.value.code == "unknown_key"

    # unobserved snapshot variant does not exist
    plan2 = make_valid_approved_plan_dict()
    plan2["scope"]["parent_snapshot"] = {"kind": "unobserved"}
    with pytest.raises(EnvelopeDecodeError) as exc_info:
        decode_approved_plan_envelope(_dump(plan2))
    assert exc_info.value.code == "invalid_variant"

    # incomplete observation carrying complete payload field
    obs = make_valid_observation_dict(obs_status="incomplete")
    obs["observation"]["children"] = []
    with pytest.raises(EnvelopeDecodeError) as exc_info:
        decode_observation_envelope(_dump(obs))
    assert exc_info.value.code == "unknown_key"

    # outcome target.kind mismatch
    obs2 = make_valid_observation_dict(
        outcomes=[
            {
                "seq": 1,
                "kind": "sub_issue",
                "target": {
                    "kind": "blocked_by",
                    "subtask_id": "step-b",
                    "depends_on": "step-a",
                    "issue_number": 102,
                    "dependency_issue_number": 101,
                },
                "status": "linked",
                "reason_code": None,
            }
        ]
    )
    with pytest.raises(EnvelopeDecodeError) as exc_info:
        decode_observation_envelope(_dump(obs2))
    assert exc_info.value.code == "invalid_variant"


def test_rejects_non_standard_json_and_bad_input_type() -> None:
    with pytest.raises(EnvelopeDecodeError) as exc_info:
        decode_approved_plan_envelope('{"x": NaN}')
    assert exc_info.value.code == "invalid_json"
    with pytest.raises(EnvelopeDecodeError) as exc_info:
        decode_approved_plan_envelope(b"\xff\xfe")
    assert exc_info.value.code == "invalid_json"
    with pytest.raises(EnvelopeDecodeError) as exc_info:
        decode_approved_plan_envelope({"schema_version": 2})  # type: ignore[arg-type]
    assert exc_info.value.code == "invalid_type"
    with pytest.raises(EnvelopeDecodeError) as exc_info:
        decode_observation_envelope("[]")
    assert exc_info.value.code == "invalid_type"


# ---------------------------------------------------------------------------
# Canonicalization & digest guarantees
# ---------------------------------------------------------------------------


def test_digest_invariance_for_keys_sets_and_newlines() -> None:
    base_dict = make_valid_approved_plan_dict()
    base_env = decode_approved_plan_envelope(_dump(base_dict))
    base_digest = compute_approval_digest(base_env.scope)

    # Reorder object keys via reverse-sorted JSON
    reversed_raw = json.dumps(base_dict, ensure_ascii=False, sort_keys=False)
    reordered_env = decode_approved_plan_envelope(reversed_raw)
    assert compute_approval_digest(reordered_env.scope) == base_digest

    # Reorder set-defined fields + CRLF newlines
    mutated = copy.deepcopy(base_dict)
    mutated["scope"]["subtasks"][0]["labels"] = list(
        reversed(mutated["scope"]["subtasks"][0]["labels"])
    )
    mutated["scope"]["capabilities"]["required"] = list(
        reversed(mutated["scope"]["capabilities"]["required"])
    )
    mutated["scope"]["parent"]["body"] = mutated["scope"]["parent"]["body"].replace(
        "\n", "\r\n"
    )
    mutated_env = decode_approved_plan_envelope(_dump(mutated))
    assert compute_approval_digest(mutated_env.scope) == base_digest
    assert canonicalize_scope(mutated_env.scope) == canonicalize_scope(base_env.scope)
    assert CONNECTOR_ENVELOPE_PROTOCOL == "orchestune-connector-provisioning"


def test_digest_changes_on_subtask_order_and_body_edit() -> None:
    base_dict = make_valid_approved_plan_dict()
    base_digest = compute_approval_digest(
        decode_approved_plan_envelope(_dump(base_dict)).scope
    )

    # Reorder execution-order-sensitive subtasks array -> digest MUST change
    reordered = copy.deepcopy(base_dict)
    reordered["scope"]["subtasks"] = list(reversed(reordered["scope"]["subtasks"]))
    assert (
        compute_approval_digest(decode_approved_plan_envelope(_dump(reordered)).scope)
        != base_digest
    )

    # Non-newline body edit -> digest MUST change
    edited_body = copy.deepcopy(base_dict)
    edited_body["scope"]["subtasks"][0]["body"] += " "
    assert (
        compute_approval_digest(decode_approved_plan_envelope(_dump(edited_body)).scope)
        != base_digest
    )

    # Template hash edit -> digest MUST change
    edited_tpl = copy.deepcopy(base_dict)
    edited_tpl["scope"]["template_sha256"] = "c" * 64
    assert (
        compute_approval_digest(decode_approved_plan_envelope(_dump(edited_tpl)).scope)
        != base_digest
    )


def test_production_connector_modules_switched_to_envelope_v2_in_phase_c() -> None:
    provisioning_dir = Path("orchestune/provisioning")
    for name in ("connector_plan.py", "flow.py", "cli.py"):
        source = (provisioning_dir / name).read_text(encoding="utf-8")
        assert "connector_envelope" in source
    for name in ("connector_reconcile.py", "connector_verify.py"):
        source = (provisioning_dir / name).read_text(encoding="utf-8")
        assert "connector_validation_flow" in source
