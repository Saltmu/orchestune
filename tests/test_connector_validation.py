"""Tests for connector v2 validation entry point and pure helpers (#2550)."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from types import MappingProxyType

import pytest

from orchestune.issue_parsing import (
    DECOMPOSITION_PLAN_MARKER,
    PARENT_MARKER,
    embed_decomposition_plan_in_parent_body,
)
from orchestune.labels import EPIC_LABEL
from orchestune.provisioning.connector_envelope import (
    OPTIONAL_CAPABILITIES,
    REQUIRED_CAPABILITIES,
    ApprovedBinding,
    ApprovedPlanEnvelope,
    ApprovedPlanScope,
    BlockedByComplete,
    BlockedByOutcomeTarget,
    CapabilityContract,
    CapabilityObservation,
    CompleteObservation,
    ExistingChildIdentity,
    IncompleteObservation,
    ManifestInputsScope,
    NativeParentDiagnostic,
    NativeParentNone,
    NativeParentPresent,
    ObservationEnvelope,
    ObservedChildIssue,
    ObservedParentIssue,
    ParentCreationCreated,
    ParentCreationNotAttempted,
    ParentCreationUnknown,
    ParentSnapshotAbsent,
    ParentSnapshotPresent,
    PlanDependencyEdgeScope,
    PlanParentScope,
    PlanSubtaskScope,
    PreviewBinding,
    RelationshipDiagnostic,
    RelationshipOutcome,
    SubIssueOutcomeTarget,
    SubIssuesComplete,
    compute_approval_digest,
)
from orchestune.provisioning.connector_validation import (
    ConnectorValidationFailure,
    ValidatedConnectorState,
    build_connector_manifest,
    build_connector_manifest_body,
    check_parent_body_limit,
    preflight_parent_body_fit_v2,
    validate_connector_envelopes,
)
from orchestune.provisioning.connector_validation_flow import (
    reconcile_connector_envelopes_v2,
    verify_connector_envelopes_v2,
)
from orchestune.provisioning.plan import GITHUB_ISSUE_BODY_LIMIT

_REPO = "owner/repo"
_ALL_CAPS = (*REQUIRED_CAPABILITIES, *OPTIONAL_CAPABILITIES)
_TEMPLATE_SHA = hashlib.sha256(b"template-v1").hexdigest()


def _child_body(subtask_id: str, parent_number: int | None = 100) -> str:
    parent_line = f"parent_issue_number: {parent_number}\n" if parent_number else ""
    return f"Body for {subtask_id}\n\n```yaml\nsubtask_id: {subtask_id}\n{parent_line}```\n"


def _make_subtask(
    subtask_id: str = "task-a",
    *,
    description: str = "Task A description",
    depends_on: tuple[str, ...] = (),
    issue_number: int | None = None,
) -> PlanSubtaskScope:
    return PlanSubtaskScope(
        subtask_id=subtask_id,
        issue_number=issue_number,
        description=description,
        title=f"[FEAT] {subtask_id}: {description}",
        body=_child_body(subtask_id, 100),
        footprint=("src/a.py",),
        symbols=(),
        labels=("status:queued", "priority:medium"),
        priority="medium",
        risk=False,
        depends_on=depends_on,
        operation="reuse" if issue_number is not None else "create",
        has_existing_issue=issue_number is not None,
    )


def _make_plan_and_obs(  # noqa: PLR0913
    *,
    parent_op: str = "reuse",
    parent_num: int | None = 100,
    parent_body: str = f"Intro text\n\n{PARENT_MARKER}\n",
    subtasks: tuple[PlanSubtaskScope, ...] | None = None,
    edges: tuple[PlanDependencyEdgeScope, ...] = (),
    caps: tuple[str, ...] = _ALL_CAPS,
    existing_children: tuple[ExistingChildIdentity, ...] = (),
    children: tuple[ObservedChildIssue, ...] = (),
    sub_issues: SubIssuesComplete | RelationshipDiagnostic | None = None,
    blocked_by: BlockedByComplete | RelationshipDiagnostic | None = None,
    outcomes: tuple[RelationshipOutcome, ...] = (),
    parent_creation: ParentCreationNotAttempted
    | ParentCreationCreated
    | ParentCreationUnknown
    | None = None,
    parent_override: ObservedParentIssue | None = None,
    parent_none: bool = False,
    template_sha: str = _TEMPLATE_SHA,
    req_caps: tuple[str, ...] = REQUIRED_CAPABILITIES,
    approval_caps: tuple[str, ...] = _ALL_CAPS,
) -> tuple[ApprovedPlanEnvelope, ObservationEnvelope, str]:
    subs = subtasks if subtasks is not None else (_make_subtask("task-a"),)
    snapshot = (
        ParentSnapshotAbsent(kind="absent")
        if parent_op == "create"
        else ParentSnapshotPresent(
            kind="present",
            number=parent_num or 100,
            title="[EPIC] Sample Plan",
            body=parent_body,
            labels=(EPIC_LABEL,),
            state="OPEN",
        )
    )
    scope = ApprovedPlanScope(
        repo=_REPO,
        parent=PlanParentScope(
            source="derived",
            issue_number=None if parent_op == "create" else (parent_num or 100),
            operation=parent_op,
            title="[EPIC] Sample Plan",
            body=parent_body,
            labels=(EPIC_LABEL,),
            needs_title_update=False,
            needs_body_update=False,
            needs_epic_label=False,
        ),
        subtasks=subs,
        dependency_edges=edges,
        manifest_inputs=ManifestInputsScope(
            plan_format="manifest-v1",
            title="Sample Plan",
            parent_issue_source="derived",
            parent_issue_number=None if parent_op == "create" else (parent_num or 100),
        ),
        template_sha256=template_sha,
        capabilities=CapabilityContract(
            required=req_caps,
            optional=OPTIONAL_CAPABILITIES,
        ),
        parent_snapshot=snapshot,
        existing_children=existing_children,
        capability_observation=CapabilityObservation(available=approval_caps),
    )
    digest = compute_approval_digest(scope)
    plan = ApprovedPlanEnvelope(
        schema_version=2,
        kind="approved_plan",
        approval_digest=digest,
        scope=scope,
    )
    obs_parent: ObservedParentIssue | None
    if parent_none:
        obs_parent = None
    elif parent_override is not None:
        obs_parent = parent_override
    elif parent_op == "create":
        obs_parent = None
    else:
        obs_parent = ObservedParentIssue(
            number=parent_num or 100,
            title="[EPIC] Sample Plan",
            body=parent_body,
            labels=(EPIC_LABEL,),
            state="OPEN",
        )
    obs = ObservationEnvelope(
        schema_version=2,
        kind="observation",
        repo=_REPO,
        binding=ApprovedBinding(mode="approved", approval_digest=digest),
        observation=CompleteObservation(
            status="complete",
            parent=obs_parent,
            children=children,
            available_capabilities=caps,
            sub_issues=sub_issues
            if sub_issues is not None
            else SubIssuesComplete(status="complete", issue_numbers=()),
            blocked_by=blocked_by
            if blocked_by is not None
            else BlockedByComplete(status="complete", edges=()),
            relationship_outcomes=outcomes,
            parent_creation=parent_creation
            if parent_creation is not None
            else ParentCreationNotAttempted(status="not_attempted"),
        ),
    )
    return plan, obs, digest


def test_valid_envelopes_return_deeply_immutable_state() -> None:
    plan, obs, digest = _make_plan_and_obs()
    res = validate_connector_envelopes(plan, obs, expected_digest=digest)
    assert isinstance(res, ValidatedConnectorState)
    assert isinstance(res.resolved_subtask_numbers, MappingProxyType)
    with pytest.raises(TypeError):
        res.resolved_subtask_numbers["x"] = 1  # type: ignore[index]


def test_digest_and_binding_checks() -> None:
    plan, obs, digest = _make_plan_and_obs()
    # missing expected_digest
    r_miss = validate_connector_envelopes(plan, obs, expected_digest=None)
    assert isinstance(r_miss, ConnectorValidationFailure)
    assert "expected_digest_required" in r_miss.codes
    # stale plan digest
    stale = replace(plan, approval_digest="0" * 64)
    r_stale = validate_connector_envelopes(stale, obs, expected_digest=digest)
    assert isinstance(r_stale, ConnectorValidationFailure)
    assert "approval_digest_mismatch" in r_stale.codes
    # tampered scope with recomputed digest vs independent expected_digest
    tampered_scope = replace(
        plan.scope, parent=replace(plan.scope.parent, title="[EPIC] Tampered")
    )
    tampered_plan = replace(
        plan,
        scope=tampered_scope,
        approval_digest=compute_approval_digest(tampered_scope),
    )
    r_tamp = validate_connector_envelopes(tampered_plan, obs, expected_digest=digest)
    assert isinstance(r_tamp, ConnectorValidationFailure)
    assert "expected_digest_mismatch" in r_tamp.codes
    # preview binding rejected
    preview_obs = replace(obs, binding=PreviewBinding(mode="preview"))
    r_prev = validate_connector_envelopes(plan, preview_obs, expected_digest=digest)
    assert isinstance(r_prev, ConnectorValidationFailure)
    assert "observation_binding_invalid" in r_prev.codes
    # repo mismatch
    other_repo = replace(obs, repo="other/repo")
    r_repo = validate_connector_envelopes(plan, other_repo, expected_digest=digest)
    assert isinstance(r_repo, ConnectorValidationFailure)
    assert "repo_mismatch" in r_repo.codes


def test_array_order_and_template_hash_affect_digest() -> None:
    s1 = _make_subtask("a")
    s2 = _make_subtask("b")
    p1, obs1, d1 = _make_plan_and_obs(subtasks=(s1, s2))
    p2, _, d2 = _make_plan_and_obs(subtasks=(s2, s1))
    assert d1 != d2
    r_order = validate_connector_envelopes(p2, obs1, expected_digest=d1)
    assert isinstance(r_order, ConnectorValidationFailure)
    assert "expected_digest_mismatch" in r_order.codes

    p_tpl, _, d_tpl = _make_plan_and_obs(
        subtasks=(s1, s2), template_sha=hashlib.sha256(b"template-v2").hexdigest()
    )
    assert d1 != d_tpl
    r_tpl = validate_connector_envelopes(p_tpl, obs1, expected_digest=d1)
    assert isinstance(r_tpl, ConnectorValidationFailure)


def test_capability_and_optional_degradation_checks() -> None:
    plan, obs, digest = _make_plan_and_obs(caps=("issue:read", "issue:write"))
    res = validate_connector_envelopes(plan, obs, expected_digest=digest)
    assert isinstance(res, ConnectorValidationFailure)
    assert "missing_capabilities" in res.codes

    p_bad_req, obs_ok, d_bad = _make_plan_and_obs(req_caps=("issue:read",))
    res_bad = validate_connector_envelopes(p_bad_req, obs_ok, expected_digest=d_bad)
    assert isinstance(res_bad, ConnectorValidationFailure)
    assert "capability_contract_invalid" in res_bad.codes

    p_inc, obs_inc, d_inc = _make_plan_and_obs(
        sub_issues=RelationshipDiagnostic(
            status="incomplete", reason_code="api_timeout", detail=None
        )
    )
    r_inc = validate_connector_envelopes(p_inc, obs_inc, expected_digest=d_inc)
    assert isinstance(r_inc, ConnectorValidationFailure)
    assert "relationship_observation_incomplete" in r_inc.codes

    p_unsup, obs_unsup, d_unsup = _make_plan_and_obs(
        sub_issues=RelationshipDiagnostic(
            status="unsupported", reason_code="endpoint_missing", detail=None
        )
    )
    r_unsup = validate_connector_envelopes(p_unsup, obs_unsup, expected_digest=d_unsup)
    assert isinstance(r_unsup, ValidatedConnectorState)
    assert r_unsup.sub_issue_degraded is True


def test_incomplete_observation_rejected() -> None:
    plan, obs, digest = _make_plan_and_obs()
    inc = replace(
        obs,
        observation=IncompleteObservation(
            status="incomplete", reason_code="pagination_truncated", detail=None
        ),
    )
    res = validate_connector_envelopes(plan, inc, expected_digest=digest)
    assert isinstance(res, ConnectorValidationFailure)
    assert "observation_incomplete" in res.codes


def test_parent_closed_and_whitespace_drift_detected() -> None:
    body = f"Line 1\n\nLine 2\n\n{PARENT_MARKER}\n"
    closed_parent = ObservedParentIssue(
        number=100,
        title="[EPIC] Sample Plan",
        body=body,
        labels=(EPIC_LABEL,),
        state="CLOSED",
    )
    p1, o1, d1 = _make_plan_and_obs(parent_body=body, parent_override=closed_parent)
    r1 = validate_connector_envelopes(p1, o1, expected_digest=d1)
    assert isinstance(r1, ConnectorValidationFailure)
    assert "parent_closed" in r1.codes

    edited_ws = ObservedParentIssue(
        number=100,
        title="[EPIC] Sample Plan",
        body=f"Line 1\n\n\nLine 2\n\n{PARENT_MARKER}\n",
        labels=(EPIC_LABEL,),
        state="OPEN",
    )
    p2, o2, d2 = _make_plan_and_obs(parent_body=body, parent_override=edited_ws)
    r2 = validate_connector_envelopes(p2, o2, expected_digest=d2)
    assert isinstance(r2, ConnectorValidationFailure)
    assert "parent_externally_modified" in r2.codes


def test_create_parent_creation_record_rules() -> None:
    body = f"New parent\n\n{PARENT_MARKER}\n"
    candidate = ObservedParentIssue(
        number=200,
        title="[EPIC] Sample Plan",
        body=body,
        labels=(EPIC_LABEL,),
        state="OPEN",
    )
    # unexpected candidate without creation record
    p1, o1, d1 = _make_plan_and_obs(
        parent_op="create",
        parent_num=None,
        parent_body=body,
        parent_override=candidate,
        parent_creation=ParentCreationNotAttempted(status="not_attempted"),
    )
    r1 = validate_connector_envelopes(p1, o1, expected_digest=d1)
    assert isinstance(r1, ConnectorValidationFailure)
    assert "parent_unexpected_candidate" in r1.codes

    # unknown creation outcome blocks auto-recreate
    p2, o2, d2 = _make_plan_and_obs(
        parent_op="create",
        parent_num=None,
        parent_body=body,
        parent_creation=ParentCreationUnknown(
            status="unknown", reason_code="timeout", detail=None
        ),
    )
    r2 = validate_connector_envelopes(p2, o2, expected_digest=d2)
    assert isinstance(r2, ConnectorValidationFailure)
    assert "parent_creation_unknown" in r2.codes

    # created record matching live parent succeeds
    p3, o3, d3 = _make_plan_and_obs(
        parent_op="create",
        parent_num=None,
        parent_body=body,
        parent_override=candidate,
        parent_creation=ParentCreationCreated(status="created", issue_number=200),
    )
    r3 = validate_connector_envelopes(p3, o3, expected_digest=d3)
    assert isinstance(r3, ValidatedConnectorState)
    assert r3.parent_issue_number == 200


def test_manifest_schema_colon_id_unicode_and_body_limits() -> None:
    sub = _make_subtask("ns:sub:日本語", description="コロン:入り説明 🚀")
    plan, _, _ = _make_plan_and_obs(subtasks=(sub,))
    manifest = build_connector_manifest(plan.scope, {"ns:sub:日本語": 101})
    assert manifest["subtasks"][0]["id"] == "ns:sub:日本語"
    assert manifest["subtasks"][0]["description"] == "コロン:入り説明 🚀"

    # duplicate block
    dup_block = (
        embed_decomposition_plan_in_parent_body(plan.scope.parent.body, manifest)
        + f"\n{DECOMPOSITION_PLAN_MARKER}\n```yaml\nplan_format: manifest-v1\n```\n"
    )
    p_dup, o_dup, d_dup = _make_plan_and_obs(
        subtasks=(sub,),
        parent_override=ObservedParentIssue(
            number=100,
            title="[EPIC] Sample Plan",
            body=dup_block,
            labels=(EPIC_LABEL,),
            state="OPEN",
        ),
    )
    r_dup = validate_connector_envelopes(p_dup, o_dup, expected_digest=d_dup)
    assert isinstance(r_dup, ConnectorValidationFailure)
    assert "manifest_duplicate_block" in r_dup.codes

    # unknown top-level key
    bad_manifest = {**manifest, "extra_unknown": True}
    bad_body = embed_decomposition_plan_in_parent_body(
        plan.scope.parent.body, bad_manifest
    )
    p_uk, o_uk, d_uk = _make_plan_and_obs(
        subtasks=(sub,),
        parent_override=ObservedParentIssue(
            number=100,
            title="[EPIC] Sample Plan",
            body=bad_body,
            labels=(EPIC_LABEL,),
            state="OPEN",
        ),
    )
    r_uk = validate_connector_envelopes(p_uk, o_uk, expected_digest=d_uk)
    assert isinstance(r_uk, ConnectorValidationFailure)
    assert "manifest_unknown_key" in r_uk.codes

    # parent body 65,535 / 65,536 / 65,537 character limits
    assert check_parent_body_limit("a" * (GITHUB_ISSUE_BODY_LIMIT - 1)) is True
    assert check_parent_body_limit("a" * GITHUB_ISSUE_BODY_LIMIT) is True
    assert check_parent_body_limit("a" * (GITHUB_ISSUE_BODY_LIMIT + 1)) is False
    oversized_scope = replace(
        plan.scope,
        parent=replace(plan.scope.parent, body="a" * (GITHUB_ISSUE_BODY_LIMIT + 1)),
    )
    assert preflight_parent_body_fit_v2(oversized_scope)


def test_native_parent_validation_and_consistency() -> None:
    sub = _make_subtask("task-a")
    diag_child = ObservedChildIssue(
        number=101,
        title=sub.title,
        body=sub.body,
        labels=sub.labels,
        state="OPEN",
        native_parent=NativeParentDiagnostic(
            status="incomplete", reason_code="api_error", detail=None
        ),
    )
    p1, o1, d1 = _make_plan_and_obs(subtasks=(sub,), children=(diag_child,))
    r1 = validate_connector_envelopes(p1, o1, expected_digest=d1)
    assert isinstance(r1, ConnectorValidationFailure)
    assert "native_parent_unreadable" in r1.codes

    reparented = replace(
        diag_child,
        native_parent=NativeParentPresent(status="present", issue_number=999),
    )
    p2, o2, d2 = _make_plan_and_obs(subtasks=(sub,), children=(reparented,))
    r2 = validate_connector_envelopes(p2, o2, expected_digest=d2)
    assert isinstance(r2, ConnectorValidationFailure)
    assert "child_reparented" in r2.codes

    inconsistent = replace(
        diag_child,
        native_parent=NativeParentPresent(status="present", issue_number=100),
    )
    p3, o3, d3 = _make_plan_and_obs(
        subtasks=(sub,),
        children=(inconsistent,),
        sub_issues=SubIssuesComplete(status="complete", issue_numbers=()),
    )
    r3 = validate_connector_envelopes(p3, o3, expected_digest=d3)
    assert isinstance(r3, ConnectorValidationFailure)
    assert "native_parent_inconsistent" in r3.codes

    meta_ok = replace(diag_child, native_parent=NativeParentNone(status="none"))
    p4, o4, d4 = _make_plan_and_obs(
        subtasks=(sub,),
        children=(meta_ok,),
        sub_issues=SubIssuesComplete(status="complete", issue_numbers=()),
    )
    r4 = validate_connector_envelopes(p4, o4, expected_digest=d4)
    assert isinstance(r4, ValidatedConnectorState)
    assert r4.resolved_subtask_numbers["task-a"] == 101


def test_relationship_outcome_history_rules() -> None:
    sub = _make_subtask("task-a")
    child = ObservedChildIssue(
        number=101,
        title=sub.title,
        body=sub.body,
        labels=sub.labels,
        state="OPEN",
        native_parent=NativeParentPresent(status="present", issue_number=100),
    )
    # seq gap rejected
    gap_out = RelationshipOutcome(
        seq=2,
        kind="sub_issue",
        target=SubIssueOutcomeTarget(
            kind="sub_issue", subtask_id="task-a", issue_number=101
        ),
        status="failed",
        reason_code="transient",
    )
    p1, o1, d1 = _make_plan_and_obs(
        subtasks=(sub,),
        children=(child,),
        sub_issues=SubIssuesComplete(status="complete", issue_numbers=(101,)),
        outcomes=(gap_out,),
    )
    r1 = validate_connector_envelopes(p1, o1, expected_digest=d1)
    assert isinstance(r1, ConnectorValidationFailure)
    assert "outcome_sequence_invalid" in r1.codes

    # unknown target rejected
    unk_out = RelationshipOutcome(
        seq=1,
        kind="blocked_by",
        target=BlockedByOutcomeTarget(
            kind="blocked_by",
            subtask_id="task-a",
            depends_on="ghost",
            issue_number=101,
            dependency_issue_number=102,
        ),
        status="failed",
        reason_code="x",
    )
    p2, o2, d2 = _make_plan_and_obs(
        subtasks=(sub,),
        children=(child,),
        sub_issues=SubIssuesComplete(status="complete", issue_numbers=(101,)),
        outcomes=(unk_out,),
    )
    r2 = validate_connector_envelopes(p2, o2, expected_digest=d2)
    assert isinstance(r2, ConnectorValidationFailure)
    assert "outcome_unknown_target" in r2.codes

    # failed earlier resolved by live link
    old_fail = RelationshipOutcome(
        seq=1,
        kind="sub_issue",
        target=SubIssueOutcomeTarget(
            kind="sub_issue", subtask_id="task-a", issue_number=101
        ),
        status="failed",
        reason_code="timeout",
    )
    p3, o3, d3 = _make_plan_and_obs(
        subtasks=(sub,),
        children=(child,),
        sub_issues=SubIssuesComplete(status="complete", issue_numbers=(101,)),
        outcomes=(old_fail,),
    )
    r3 = validate_connector_envelopes(p3, o3, expected_digest=d3)
    assert isinstance(r3, ValidatedConnectorState)
    assert r3.gaps.failed_relationships == ()

    # linked history contradicting live observation rejected
    bad_linked = replace(old_fail, status="linked", reason_code=None)
    meta_child = replace(child, native_parent=NativeParentNone(status="none"))
    p4, o4, d4 = _make_plan_and_obs(
        subtasks=(sub,),
        children=(meta_child,),
        sub_issues=SubIssuesComplete(status="complete", issue_numbers=()),
        outcomes=(bad_linked,),
    )
    r4 = validate_connector_envelopes(p4, o4, expected_digest=d4)
    assert isinstance(r4, ConnectorValidationFailure)
    assert "outcome_live_contradiction" in r4.codes


def test_reconcile_and_verify_v2_end_to_end() -> None:
    sub = _make_subtask("task-a", description="End to end task")
    child = ObservedChildIssue(
        number=101,
        title=sub.title,
        body=sub.body,
        labels=sub.labels,
        state="OPEN",
        native_parent=NativeParentPresent(status="present", issue_number=100),
    )
    plan, _, digest = _make_plan_and_obs(subtasks=(sub,))
    synced_body = build_connector_manifest_body(
        plan.scope.parent.body, plan.scope, {"task-a": 101}, parent_issue_number=100
    )
    synced_parent = ObservedParentIssue(
        number=100,
        title=plan.scope.parent.title,
        body=synced_body,
        labels=plan.scope.parent.labels,
        state="OPEN",
    )
    _, obs_done, _ = _make_plan_and_obs(
        subtasks=(sub,),
        children=(child,),
        sub_issues=SubIssuesComplete(status="complete", issue_numbers=(101,)),
        parent_override=synced_parent,
    )
    rec_done = reconcile_connector_envelopes_v2(plan, obs_done, expected_digest=digest)
    assert rec_done.status == "complete"
    assert rec_done.next_action is None

    ver_done = verify_connector_envelopes_v2(plan, obs_done, expected_digest=digest)
    assert ver_done.classification == "complete"

    # bad digest stops reconcile and makes verify incomplete
    rec_bad = reconcile_connector_envelopes_v2(plan, obs_done, expected_digest="bad")
    assert rec_bad.status == "stopped"
    assert rec_bad.next_action is None
    ver_bad = verify_connector_envelopes_v2(plan, obs_done, expected_digest="bad")
    assert ver_bad.classification == "incomplete"


def test_round1_parent_body_without_trailing_newline_syncs_cleanly() -> None:
    sub = _make_subtask("task-a")
    no_nl_body = f"Intro without trailing newline\n\n{PARENT_MARKER}"
    child = ObservedChildIssue(
        number=101,
        title=sub.title,
        body=sub.body,
        labels=sub.labels,
        state="OPEN",
        native_parent=NativeParentPresent(status="present", issue_number=100),
    )
    plan, _, digest = _make_plan_and_obs(subtasks=(sub,), parent_body=no_nl_body)
    synced_body = build_connector_manifest_body(
        no_nl_body, plan.scope, {"task-a": 101}, parent_issue_number=100
    )
    synced_parent = ObservedParentIssue(
        number=100,
        title=plan.scope.parent.title,
        body=synced_body,
        labels=plan.scope.parent.labels,
        state="OPEN",
    )
    _, obs_done, _ = _make_plan_and_obs(
        subtasks=(sub,),
        parent_body=no_nl_body,
        children=(child,),
        sub_issues=SubIssuesComplete(status="complete", issue_numbers=(101,)),
        parent_override=synced_parent,
    )
    res = reconcile_connector_envelopes_v2(plan, obs_done, expected_digest=digest)
    assert res.status == "complete"
    assert res.next_action is None
    ver = verify_connector_envelopes_v2(plan, obs_done, expected_digest=digest)
    assert ver.classification == "complete"


def test_round1_verify_rejects_manifest_missing_issue_number_or_wrong_parent() -> None:
    sub = _make_subtask("task-a")
    child = ObservedChildIssue(
        number=101,
        title=sub.title,
        body=sub.body,
        labels=sub.labels,
        state="OPEN",
        native_parent=NativeParentPresent(status="present", issue_number=100),
    )
    plan, _, digest = _make_plan_and_obs(subtasks=(sub,))
    manifest = build_connector_manifest(
        plan.scope, {"task-a": 101}, parent_issue_number=100
    )
    # omit child issue_number
    missing_num_manifest = {
        **manifest,
        "subtasks": [
            {k: v for k, v in manifest["subtasks"][0].items() if k != "issue_number"}
        ],
    }
    body_missing = embed_decomposition_plan_in_parent_body(
        plan.scope.parent.body, missing_num_manifest
    )
    _, obs_missing, _ = _make_plan_and_obs(
        subtasks=(sub,),
        children=(child,),
        sub_issues=SubIssuesComplete(status="complete", issue_numbers=(101,)),
        parent_override=ObservedParentIssue(
            number=100,
            title=plan.scope.parent.title,
            body=body_missing,
            labels=plan.scope.parent.labels,
            state="OPEN",
        ),
    )
    ver_missing = verify_connector_envelopes_v2(
        plan, obs_missing, expected_digest=digest
    )
    assert ver_missing.classification == "incomplete"
    assert ver_missing.resume_point == "sync_parent_plan"

    # wrong parent_issue_number
    wrong_parent_manifest = {**manifest, "parent_issue_number": 999}
    body_wrong = embed_decomposition_plan_in_parent_body(
        plan.scope.parent.body, wrong_parent_manifest
    )
    _, obs_wrong, _ = _make_plan_and_obs(
        subtasks=(sub,),
        children=(child,),
        sub_issues=SubIssuesComplete(status="complete", issue_numbers=(101,)),
        parent_override=ObservedParentIssue(
            number=100,
            title=plan.scope.parent.title,
            body=body_wrong,
            labels=plan.scope.parent.labels,
            state="OPEN",
        ),
    )
    ver_wrong = verify_connector_envelopes_v2(plan, obs_wrong, expected_digest=digest)
    assert ver_wrong.classification == "incomplete"
    assert ver_wrong.resume_point == "sync_parent_plan"


def test_round1_verify_reports_incomplete_when_parent_epic_label_pending() -> None:
    sub = _make_subtask("task-a")
    child = ObservedChildIssue(
        number=101,
        title=sub.title,
        body=sub.body,
        labels=sub.labels,
        state="OPEN",
        native_parent=NativeParentPresent(status="present", issue_number=100),
    )
    base_body = f"Intro text\n\n{PARENT_MARKER}\n"
    scope = ApprovedPlanScope(
        repo=_REPO,
        parent=PlanParentScope(
            source="derived",
            issue_number=100,
            operation="reuse",
            title="[EPIC] Sample Plan",
            body=base_body,
            labels=(EPIC_LABEL,),
            needs_title_update=False,
            needs_body_update=False,
            needs_epic_label=True,
        ),
        subtasks=(sub,),
        dependency_edges=(),
        manifest_inputs=ManifestInputsScope(
            plan_format="manifest-v1",
            title="Sample Plan",
            parent_issue_source="derived",
            parent_issue_number=100,
        ),
        template_sha256=_TEMPLATE_SHA,
        capabilities=CapabilityContract(
            required=REQUIRED_CAPABILITIES,
            optional=OPTIONAL_CAPABILITIES,
        ),
        parent_snapshot=ParentSnapshotPresent(
            kind="present",
            number=100,
            title="[EPIC] Sample Plan",
            body=base_body,
            labels=("priority:medium",),
            state="OPEN",
        ),
        existing_children=(),
        capability_observation=CapabilityObservation(available=_ALL_CAPS),
    )
    digest = compute_approval_digest(scope)
    plan = ApprovedPlanEnvelope(
        schema_version=2, kind="approved_plan", approval_digest=digest, scope=scope
    )
    synced_body = build_connector_manifest_body(
        base_body, scope, {"task-a": 101}, parent_issue_number=100
    )
    obs = ObservationEnvelope(
        schema_version=2,
        kind="observation",
        repo=_REPO,
        binding=ApprovedBinding(mode="approved", approval_digest=digest),
        observation=CompleteObservation(
            status="complete",
            parent=ObservedParentIssue(
                number=100,
                title="[EPIC] Sample Plan",
                body=synced_body,
                labels=("priority:medium",),
                state="OPEN",
            ),
            children=(child,),
            available_capabilities=_ALL_CAPS,
            sub_issues=SubIssuesComplete(status="complete", issue_numbers=(101,)),
            blocked_by=BlockedByComplete(status="complete", edges=()),
            relationship_outcomes=(),
            parent_creation=ParentCreationNotAttempted(status="not_attempted"),
        ),
    )
    ver = verify_connector_envelopes_v2(plan, obs, expected_digest=digest)
    assert ver.classification == "incomplete"
    assert ver.resume_point == "add_parent_label"
    assert "parent_mutation_pending:add_parent_label" in ver.issues


def test_round2_normalize_parent_without_trailing_newline_converges() -> None:
    sub = _make_subtask("task-a")
    child = ObservedChildIssue(
        number=101,
        title=sub.title,
        body=sub.body,
        labels=sub.labels,
        state="OPEN",
        native_parent=NativeParentPresent(status="present", issue_number=100),
    )
    snap_body = "Original parent body"
    norm_body = f"Original parent body\n\n{PARENT_MARKER}"
    scope = ApprovedPlanScope(
        repo=_REPO,
        parent=PlanParentScope(
            source="adopted",
            issue_number=100,
            operation="normalize",
            title="[EPIC] Sample Plan",
            body=norm_body,
            labels=(EPIC_LABEL,),
            needs_title_update=False,
            needs_body_update=True,
            needs_epic_label=False,
        ),
        subtasks=(sub,),
        dependency_edges=(),
        manifest_inputs=ManifestInputsScope(
            plan_format="manifest-v1",
            title="Sample Plan",
            parent_issue_source="adopted",
            parent_issue_number=100,
        ),
        template_sha256=_TEMPLATE_SHA,
        capabilities=CapabilityContract(
            required=REQUIRED_CAPABILITIES,
            optional=OPTIONAL_CAPABILITIES,
        ),
        parent_snapshot=ParentSnapshotPresent(
            kind="present",
            number=100,
            title="[EPIC] Sample Plan",
            body=snap_body,
            labels=(EPIC_LABEL,),
            state="OPEN",
        ),
        existing_children=(),
        capability_observation=CapabilityObservation(available=_ALL_CAPS),
    )
    digest = compute_approval_digest(scope)
    plan = ApprovedPlanEnvelope(
        schema_version=2, kind="approved_plan", approval_digest=digest, scope=scope
    )
    synced_body = build_connector_manifest_body(
        norm_body, scope, {"task-a": 101}, parent_issue_number=100
    )
    obs = ObservationEnvelope(
        schema_version=2,
        kind="observation",
        repo=_REPO,
        binding=ApprovedBinding(mode="approved", approval_digest=digest),
        observation=CompleteObservation(
            status="complete",
            parent=ObservedParentIssue(
                number=100,
                title="[EPIC] Sample Plan",
                body=synced_body,
                labels=(EPIC_LABEL,),
                state="OPEN",
            ),
            children=(child,),
            available_capabilities=_ALL_CAPS,
            sub_issues=SubIssuesComplete(status="complete", issue_numbers=(101,)),
            blocked_by=BlockedByComplete(status="complete", edges=()),
            relationship_outcomes=(),
            parent_creation=ParentCreationNotAttempted(status="not_attempted"),
        ),
    )
    rec = reconcile_connector_envelopes_v2(plan, obs, expected_digest=digest)
    assert rec.status == "complete"
    assert rec.next_action is None
    ver = verify_connector_envelopes_v2(plan, obs, expected_digest=digest)
    assert ver.classification == "complete"


def test_round3_non_string_manifest_keys_return_validation_failure() -> None:
    sub = _make_subtask("task-a")
    base_body = f"Intro text\n\n{PARENT_MARKER}\n"
    top_mixed = (
        f"{base_body}\n{DECOMPOSITION_PLAN_MARKER}\n"
        "```yaml\nplan_format: manifest-v1\nextra: 1\n123: 1\nsubtasks: []\n```\n"
    )
    p1, o1, d1 = _make_plan_and_obs(
        subtasks=(sub,),
        parent_body=base_body,
        parent_override=ObservedParentIssue(
            number=100,
            title="[EPIC] Sample Plan",
            body=top_mixed,
            labels=(EPIC_LABEL,),
            state="OPEN",
        ),
    )
    r1 = validate_connector_envelopes(p1, o1, expected_digest=d1)
    assert isinstance(r1, ConnectorValidationFailure)
    assert "manifest_corrupted" in r1.codes

    sub_mixed = (
        f"{base_body}\n{DECOMPOSITION_PLAN_MARKER}\n"
        "```yaml\nplan_format: manifest-v1\nsubtasks:\n  - id: task-a\n    extra: 1\n    123: 1\n```\n"
    )
    p2, o2, d2 = _make_plan_and_obs(
        subtasks=(sub,),
        parent_body=base_body,
        parent_override=ObservedParentIssue(
            number=100,
            title="[EPIC] Sample Plan",
            body=sub_mixed,
            labels=(EPIC_LABEL,),
            state="OPEN",
        ),
    )
    r2 = validate_connector_envelopes(p2, o2, expected_digest=d2)
    assert isinstance(r2, ConnectorValidationFailure)
    assert "manifest_corrupted" in r2.codes
