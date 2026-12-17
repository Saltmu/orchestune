"""v2 #2508 fixture tests for connector reconcile and verify flows."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from orchestune.issue_parsing import PARENT_MARKER
from orchestune.labels import EPIC_LABEL
from orchestune.provisioning.connector_envelope import (
    ApprovedBinding,
    ApprovedPlanEnvelope,
    BlockedByComplete,
    BlockedByEdge,
    BlockedByOutcomeTarget,
    CompleteObservation,
    NativeParentNone,
    NativeParentPresent,
    ObservationEnvelope,
    ObservedChildIssue,
    ObservedParentIssue,
    ParentCreationCreated,
    ParentCreationNotAttempted,
    PreviewBinding,
    RelationshipDiagnostic,
    RelationshipOutcome,
    SubIssueOutcomeTarget,
    SubIssuesComplete,
)
from orchestune.provisioning.connector_plan import (
    OPTIONAL_CONNECTOR_CAPABILITIES,
    REQUIRED_CONNECTOR_CAPABILITIES,
    ConnectorApprovalOptions,
)
from orchestune.provisioning.connector_reconcile import reconcile_connector_provision
from orchestune.provisioning.connector_verify import verify_connector_provision
from orchestune.provisioning.flow import build_connector_provision_preview

ALL_CAPS = (*REQUIRED_CONNECTOR_CAPABILITIES, *OPTIONAL_CONNECTOR_CAPABILITIES)
TEMPLATE = Path(".github/issue_template.md").read_text(encoding="utf-8")


def _write_2508_plan(tmp_path: Path) -> tuple[Path, Path]:
    plan_path = tmp_path / "decomposition_plan.md"
    tpl_path = tmp_path / "issue_template.md"
    tpl_path.write_text(TEMPLATE, encoding="utf-8")
    plan_path.write_text(
        "---\n"
        "plan_format: manifest-v1\n"
        "title: Fixture 2508\n"
        "parent_issue_source: adopted\n"
        "parent_issue_number: 2508\n"
        "subtasks:\n"
        "  - id: s1\n"
        "    description: First task\n"
        "    footprint: [a.py]\n"
        "    symbols: []\n"
        "    depends_on: []\n"
        "    priority: high\n"
        "    risk: false\n"
        "  - id: s2\n"
        "    description: Second task\n"
        "    footprint: [b.py]\n"
        "    symbols: []\n"
        "    depends_on: [s1]\n"
        "    priority: medium\n"
        "    risk: false\n"
        "  - id: s3\n"
        "    description: Third task\n"
        "    footprint: [c.py]\n"
        "    symbols: []\n"
        "    depends_on: [s1]\n"
        "    priority: medium\n"
        "    risk: false\n"
        "  - id: s4\n"
        "    description: Fourth task\n"
        "    footprint: [d.py]\n"
        "    symbols: []\n"
        "    depends_on: [s2]\n"
        "    priority: medium\n"
        "    risk: false\n"
        "  - id: s5\n"
        "    description: Fifth task\n"
        "    footprint: [e.py]\n"
        "    symbols: []\n"
        "    depends_on: [s3]\n"
        "    priority: low\n"
        "    risk: false\n"
        "---\n"
        "Existing user prose that must stay intact.\n",
        encoding="utf-8",
    )
    return plan_path, tpl_path


def _initial_parent() -> ObservedParentIssue:
    return ObservedParentIssue(
        number=2508,
        title="Original Parent Title",
        body="Existing user prose that must stay intact.",
        labels=("enhancement",),
        state="OPEN",
    )


def _freeze_2508(tmp_path: Path) -> ApprovedPlanEnvelope:
    plan_path, tpl_path = _write_2508_plan(tmp_path)
    obs = ObservationEnvelope(
        schema_version=2,
        kind="observation",
        repo="Saltmu/orchestune",
        binding=PreviewBinding(mode="preview"),
        observation=CompleteObservation(
            status="complete",
            parent=_initial_parent(),
            children=(),
            available_capabilities=ALL_CAPS,
            sub_issues=SubIssuesComplete(status="complete", issue_numbers=()),
            blocked_by=BlockedByComplete(status="complete", edges=()),
            relationship_outcomes=(),
            parent_creation=ParentCreationNotAttempted(status="not_attempted"),
        ),
    )
    preview = build_connector_provision_preview(
        plan_path,
        repo="Saltmu/orchestune",
        template_path=tpl_path,
        parent_issue=2508,
        observation=obs,
    )
    frozen = build_connector_provision_preview(
        plan_path,
        repo="Saltmu/orchestune",
        template_path=tpl_path,
        parent_issue=2508,
        observation=obs,
        approval=ConnectorApprovalOptions(
            approved=True,
            expected_digest=preview.approval_digest,  # type: ignore[union-attr]
        ),
    )
    assert isinstance(frozen, ApprovedPlanEnvelope)
    return frozen


class _Host2508:
    """Simulated GitHub connector maintaining strict native_parent vs sub_issues."""

    def __init__(self, parent: ObservedParentIssue) -> None:
        self.parent: ObservedParentIssue = parent
        self.children: dict[int, ObservedChildIssue] = {}
        self.sub_issues: set[int] = set()
        self.blocked_by: set[tuple[int, int]] = set()
        self.next_num = 3001
        self.created_count = 0
        self.outcomes: list[RelationshipOutcome] = []

    def observe(
        self,
        digest: str,
        *,
        caps: tuple[str, ...] = ALL_CAPS,
        sub_unsupported: bool = False,
        blk_unsupported: bool = False,
    ) -> ObservationEnvelope:
        sub_obs = (
            RelationshipDiagnostic(
                status="unsupported", reason_code="api_not_supported"
            )
            if sub_unsupported
            else SubIssuesComplete(
                status="complete", issue_numbers=tuple(sorted(self.sub_issues))
            )
        )
        blk_obs = (
            RelationshipDiagnostic(
                status="unsupported", reason_code="api_not_supported"
            )
            if blk_unsupported
            else BlockedByComplete(
                status="complete",
                edges=tuple(
                    BlockedByEdge(issue_number=i, blocked_by_issue_number=d)
                    for i, d in sorted(self.blocked_by)
                ),
            )
        )
        return ObservationEnvelope(
            schema_version=2,
            kind="observation",
            repo="Saltmu/orchestune",
            binding=ApprovedBinding(mode="approved", approval_digest=digest),
            observation=CompleteObservation(
                status="complete",
                parent=self.parent,
                children=tuple(self.children.values()),
                available_capabilities=caps,
                sub_issues=sub_obs,
                blocked_by=blk_obs,
                relationship_outcomes=tuple(self.outcomes),
                parent_creation=ParentCreationNotAttempted(status="not_attempted"),
            ),
        )

    def apply(self, action) -> None:  # type: ignore[no-untyped-def]
        kind = action.kind
        if kind == "normalize_parent":
            self.parent = replace(self.parent, title=action.title, body=action.body)
        elif kind == "add_parent_label":
            self.parent = replace(
                self.parent,
                labels=tuple(dict.fromkeys([*self.parent.labels, *action.labels])),
            )
        elif kind == "create_subtask":
            num = self.next_num
            self.next_num += 1
            self.created_count += 1
            # Freshly created child has body metadata and explicit native_parent=none
            self.children[num] = ObservedChildIssue(
                number=num,
                title=action.title,
                body=action.body,
                labels=action.labels,
                state="OPEN",
                native_parent=NativeParentNone(status="none"),
            )
        elif kind == "link_sub_issue":
            num = action.issue_number
            self.sub_issues.add(num)
            self.children[num] = replace(
                self.children[num],
                native_parent=NativeParentPresent(
                    status="present", issue_number=self.parent.number
                ),
            )
            self.outcomes.append(
                RelationshipOutcome(
                    seq=len(self.outcomes) + 1,
                    kind="sub_issue",
                    target=SubIssueOutcomeTarget(
                        kind="sub_issue",
                        subtask_id=action.target,
                        issue_number=num,
                    ),
                    status="linked",
                    reason_code=None,
                )
            )
        elif kind == "link_blocked_by":
            sid, dep = action.target.split("<-")
            self.blocked_by.add((action.issue_number, action.dependency_issue_number))
            self.outcomes.append(
                RelationshipOutcome(
                    seq=len(self.outcomes) + 1,
                    kind="blocked_by",
                    target=BlockedByOutcomeTarget(
                        kind="blocked_by",
                        subtask_id=sid,
                        depends_on=dep,
                        issue_number=action.issue_number,
                        dependency_issue_number=action.dependency_issue_number,
                    ),
                    status="linked",
                    reason_code=None,
                )
            )
        elif kind == "sync_parent_plan":
            self.parent = replace(self.parent, body=action.body)


def test_fixture_2508_full_lifecycle_five_subtasks_four_edges(tmp_path: Path) -> None:
    plan = _freeze_2508(tmp_path)
    host = _Host2508(_initial_parent())
    digest = plan.approval_digest

    for _ in range(30):
        obs = host.observe(digest)
        rec = reconcile_connector_provision(plan, obs, expected_digest=digest)
        if rec.status == "complete":
            break
        assert rec.status == "ready", rec.stop_reasons
        assert rec.next_action is not None
        host.apply(rec.next_action)

    assert host.created_count == 5
    assert len(host.sub_issues) == 5
    assert len(host.blocked_by) == 4
    assert "Existing user prose that must stay intact." in host.parent.body
    assert EPIC_LABEL in host.parent.labels
    assert PARENT_MARKER in host.parent.body

    verify = verify_connector_provision(
        plan, host.observe(digest), expected_digest=digest
    )
    assert verify.classification == "complete"
    assert verify.parent_body_preserved is True
    assert verify.manifest_present is True
    assert len(verify.registered_subtask_numbers) == 5


def test_fixture_2508_native_parent_conflict_stops(tmp_path: Path) -> None:
    plan = _freeze_2508(tmp_path)
    host = _Host2508(_initial_parent())
    digest = plan.approval_digest

    # Run until first child is created (native_parent=none) and linked
    for _ in range(15):
        obs = host.observe(digest)
        rec = reconcile_connector_provision(plan, obs, expected_digest=digest)
        assert rec.status == "ready"
        host.apply(rec.next_action)
        if host.sub_issues:
            break

    # Introduce intentional contradiction: sub_issues lists child, but child says native_parent=none
    linked_num = next(iter(host.sub_issues))
    host.children[linked_num] = replace(
        host.children[linked_num], native_parent=NativeParentNone(status="none")
    )
    stopped = reconcile_connector_provision(
        plan, host.observe(digest), expected_digest=digest
    )
    assert stopped.status == "stopped"
    assert stopped.next_action is None
    assert stopped.stop_reasons


def test_fixture_2508_degraded_when_optional_relationships_unsupported(
    tmp_path: Path,
) -> None:
    plan = _freeze_2508(tmp_path)
    host = _Host2508(_initial_parent())
    digest = plan.approval_digest
    req_only = REQUIRED_CONNECTOR_CAPABILITIES

    for _ in range(20):
        obs = host.observe(
            digest, caps=req_only, sub_unsupported=True, blk_unsupported=True
        )
        rec = reconcile_connector_provision(plan, obs, expected_digest=digest)
        if rec.status == "complete":
            break
        assert rec.status == "ready", rec.stop_reasons
        host.apply(rec.next_action)

    verify = verify_connector_provision(
        plan,
        host.observe(digest, caps=req_only, sub_unsupported=True, blk_unsupported=True),
        expected_digest=digest,
    )
    assert verify.classification == "degraded"
    assert len(verify.gaps.unsupported_sub_issues) == 5
    assert len(verify.gaps.unsupported_blocked_by) == 4


def test_new_parent_creation_recorded_and_resumed(tmp_path: Path) -> None:
    plan_path = tmp_path / "decomposition_plan.md"
    tpl_path = tmp_path / "issue_template.md"
    tpl_path.write_text(TEMPLATE, encoding="utf-8")
    plan_path.write_text(
        "---\n"
        "plan_format: manifest-v1\n"
        "title: New Epic\n"
        "parent_issue_source: derived\n"
        "subtasks:\n"
        "  - id: child-1\n"
        "    description: Child one\n"
        "    footprint: [x.py]\n"
        "    symbols: []\n"
        "    depends_on: []\n"
        "    priority: medium\n"
        "    risk: false\n"
        "---\n"
        "Body\n",
        encoding="utf-8",
    )
    preview_obs = ObservationEnvelope(
        schema_version=2,
        kind="observation",
        repo="Saltmu/orchestune",
        binding=PreviewBinding(mode="preview"),
        observation=CompleteObservation(
            status="complete",
            parent=None,
            children=(),
            available_capabilities=ALL_CAPS,
            sub_issues=SubIssuesComplete(status="complete", issue_numbers=()),
            blocked_by=BlockedByComplete(status="complete", edges=()),
            relationship_outcomes=(),
            parent_creation=ParentCreationNotAttempted(status="not_attempted"),
        ),
    )
    prev = build_connector_provision_preview(
        plan_path,
        repo="Saltmu/orchestune",
        template_path=tpl_path,
        observation=preview_obs,
    )
    plan = build_connector_provision_preview(
        plan_path,
        repo="Saltmu/orchestune",
        template_path=tpl_path,
        observation=preview_obs,
        approval=ConnectorApprovalOptions(
            approved=True,
            expected_digest=prev.approval_digest,  # type: ignore[union-attr]
        ),
    )
    assert isinstance(plan, ApprovedPlanEnvelope)
    digest = plan.approval_digest

    # Response lost (unknown) -> must stop
    unknown_obs = ObservationEnvelope(
        schema_version=2,
        kind="observation",
        repo="Saltmu/orchestune",
        binding=ApprovedBinding(mode="approved", approval_digest=digest),
        observation=CompleteObservation(
            status="complete",
            parent=None,
            children=(),
            available_capabilities=ALL_CAPS,
            sub_issues=SubIssuesComplete(status="complete", issue_numbers=()),
            blocked_by=BlockedByComplete(status="complete", edges=()),
            relationship_outcomes=(),
            parent_creation=ParentCreationNotAttempted(status="not_attempted"),
        ),
    )
    step1 = reconcile_connector_provision(plan, unknown_obs, expected_digest=digest)
    assert step1.status == "ready"
    assert step1.next_action is not None and step1.next_action.kind == "create_parent"

    # Created parent number recorded and verified -> proceeds to create_subtask
    created_parent = ObservedParentIssue(
        number=4001,
        title=plan.scope.parent.title,
        body=plan.scope.parent.body,
        labels=plan.scope.parent.labels,
        state="OPEN",
    )
    resumed_obs = ObservationEnvelope(
        schema_version=2,
        kind="observation",
        repo="Saltmu/orchestune",
        binding=ApprovedBinding(mode="approved", approval_digest=digest),
        observation=CompleteObservation(
            status="complete",
            parent=created_parent,
            children=(),
            available_capabilities=ALL_CAPS,
            sub_issues=SubIssuesComplete(status="complete", issue_numbers=()),
            blocked_by=BlockedByComplete(status="complete", edges=()),
            relationship_outcomes=(),
            parent_creation=ParentCreationCreated(status="created", issue_number=4001),
        ),
    )
    step2 = reconcile_connector_provision(plan, resumed_obs, expected_digest=digest)
    assert step2.status == "ready"
    assert step2.next_action is not None and step2.next_action.kind == "create_subtask"

    # Wrong parent number mixed in -> stopped
    wrong_parent = replace(created_parent, number=4999)
    wrong_obs = replace(
        resumed_obs,
        observation=replace(resumed_obs.observation, parent=wrong_parent),  # type: ignore[arg-type]
    )
    stopped = reconcile_connector_provision(plan, wrong_obs, expected_digest=digest)
    assert stopped.status == "stopped"
    assert stopped.next_action is None
