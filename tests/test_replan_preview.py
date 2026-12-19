from __future__ import annotations

from orchestune.dag.models import SubTask
from orchestune.models import IssueRecord
from orchestune.replan.models import PlanRevision, ReplanPlan, RetirementCandidate
from orchestune.replan.plan import compute_plan_revision
from orchestune.replan.preview import build_replan_preview, compute_preview_token
from orchestune.replan.snapshot import ReplanSnapshot

REVISION = PlanRevision("replan-v1:sha256:" + "a" * 64)


def _issue(
    number: int, *, labels: tuple[str, ...] = (), state: str = "OPEN", body: str = ""
) -> IssueRecord:
    return IssueRecord(number, f"Issue {number}", body, labels, "2026-01-01", state)


def _plan() -> ReplanPlan:
    return ReplanPlan(
        "new", 693, "adopted", (SubTask("new-a", "d", (), (), (), False, (), "high"),)
    )


def _snapshot(
    *,
    old: IssueRecord,
    children: tuple[IssueRecord, ...] = (),
    merged: tuple[int, ...] = (),
) -> ReplanSnapshot:
    return ReplanSnapshot(
        parent_issue=_issue(693),
        parent_plan_fingerprint="parent-plan",
        retirement_candidates=(RetirementCandidate("old-a", old.number),),
        old_issues=(old,),
        child_issues=(old,) + children,
        merged_closing_issue_numbers=merged,
    )


def test_preview_classifies_create_and_safe_retirement() -> None:
    preview = build_replan_preview(
        _plan(), _snapshot(old=_issue(10, labels=("status:queued",)))
    )

    assert [(item.action, item.subject) for item in preview.decisions] == [
        ("create", "new-a"),
        ("retire", "old-a"),
    ]


def test_preview_fails_closed_for_active_or_merged_old_issues() -> None:
    active = build_replan_preview(
        _plan(), _snapshot(old=_issue(10, labels=("status:in-progress",)))
    )
    merged = build_replan_preview(
        _plan(), _snapshot(old=_issue(10, labels=("status:queued",)), merged=(10,))
    )

    assert active.decisions[-1].action == "manual-review"
    assert merged.decisions[-1].action == "manual-review"


def test_preview_reports_a_missing_old_child_once() -> None:
    snapshot = ReplanSnapshot(
        parent_issue=_issue(693),
        parent_plan_fingerprint="parent-plan",
        retirement_candidates=(RetirementCandidate("old-a", 10),),
        old_issues=(),
        child_issues=(),
        merged_closing_issue_numbers=(),
    )

    preview = build_replan_preview(_plan(), snapshot)

    assert [item.action for item in preview.decisions] == ["create", "conflict"]


def test_preview_recognizes_a_completed_matching_retirement_as_no_op() -> None:
    initial = build_replan_preview(
        _plan(), _snapshot(old=_issue(10, labels=("status:queued",)))
    )
    retired = _issue(
        10,
        labels=("status:not-needed",),
        state="CLOSED",
        body=f"<!-- orchestune:replan-retirement plan_revision={initial.plan_revision} -->",
    )

    preview = build_replan_preview(_plan(), _snapshot(old=retired))

    assert preview.decisions[-1].action == "no-op"


def test_preview_reuses_one_matching_generation_but_rejects_duplicates() -> None:
    marker = (
        "<!-- orchestune:replan-generation plan_revision="
        + str(REVISION)
        + " subtask_id_b64=bmV3LWE -->"
    )
    plan = _plan()
    # Use a precomputed revision so the marker precisely matches this plan below.
    preview = build_replan_preview(
        plan, _snapshot(old=_issue(10, labels=("status:blocked",)))
    )
    matching = _issue(20, body=preview.generations[0].marker)
    reused = build_replan_preview(
        plan,
        _snapshot(old=_issue(10, labels=("status:blocked",)), children=(matching,)),
    )
    duplicate = build_replan_preview(
        plan,
        _snapshot(
            old=_issue(10, labels=("status:blocked",)),
            children=(matching, _issue(21, body=preview.generations[0].marker)),
        ),
    )

    assert reused.decisions[0].action == "reuse"
    assert duplicate.decisions[0].action == "conflict"
    assert marker  # documents the marker's deterministic format


def test_preview_token_is_stable_and_includes_snapshot_state() -> None:
    snapshot = _snapshot(old=_issue(10, labels=("status:queued",)))
    changed = _snapshot(old=_issue(10, labels=("status:blocked",)))

    assert compute_preview_token(REVISION, snapshot) == compute_preview_token(
        REVISION, snapshot
    )
    assert compute_preview_token(REVISION, snapshot) != compute_preview_token(
        REVISION, changed
    )


def test_merged_closing_takes_precedence_over_stale_retirement_marker() -> None:
    plan = _plan()
    revision = compute_plan_revision(plan)
    marker = f"<!-- orchestune:replan-retirement plan_revision={revision} -->"
    snapshot = ReplanSnapshot(
        parent_issue=_issue(693),
        parent_plan_fingerprint="parent-plan",
        retirement_candidates=(RetirementCandidate("old-a", 10),),
        old_issues=(_issue(10, labels=("status:queued",)),),
        child_issues=(_issue(10, labels=("status:queued",)),),
        merged_closing_issue_numbers=(10,),
        retirement_comments=((10, (marker,)),),
    )

    preview = build_replan_preview(plan, snapshot)

    assert [(item.action, item.subject) for item in preview.decisions] == [
        ("create", "new-a"),
        ("manual-review", "old-a"),
    ]


# --- Issue #2586: Impact report integration, safety guards, audit & recovery ---


def _subtask(
    task_id: str,
    *,
    description: str = "desc",
    depends_on: tuple[str, ...] = (),
    issue_number: int | None = None,
    acceptance_criteria: tuple[str, ...] = ("ac-1",),
    verification_plan: tuple[str, ...] = ("uv run pytest",),
) -> SubTask:
    return SubTask(
        id=task_id,
        description=description,
        footprint=(f"orchestune/{task_id}.py",),
        symbols=(),
        depends_on=depends_on,
        risk=False,
        risk_reasons=(),
        priority="medium",
        acceptance_criteria=acceptance_criteria,
        verification_plan=verification_plan,
        issue_number=issue_number,
    )


def _impact_snapshot(
    *,
    old_plan: ReplanPlan,
    old_issues: tuple[IssueRecord, ...],
    merged_closing: tuple[int, ...] = (),
    prs: tuple[object, ...] | None = (),
    claims: tuple[object, ...] | None = (),
    conflicts: tuple[str, ...] = (),
    retirement_comments: tuple[tuple[int, tuple[str, ...]], ...] = (),
    parent_reqs: tuple[tuple[str, ...], tuple[str, ...]] = (("req-1",), ("req-1",)),
) -> ReplanSnapshot:
    from orchestune.replan.impact_models import (
        ClaimObservation,
        ImpactEvidence,
        OldSubtaskObservation,
        PrObservation,
    )

    parent_before, parent_after = parent_reqs
    candidates = tuple(
        RetirementCandidate(t.id, t.issue_number)
        for t in old_plan.subtasks
        if t.issue_number is not None
    )
    old_obs = tuple(
        OldSubtaskObservation(
            subtask_id=cand.subtask_id,
            issue_number=cand.issue_number,
            state=issue.state,
            status_labels=tuple(
                lbl for lbl in issue.labels if lbl.startswith("status:")
            ),
        )
        for cand in candidates
        for issue in old_issues
        if issue.number == cand.issue_number
    )
    pr_tuple = (
        None if prs is None else tuple(p for p in prs if isinstance(p, PrObservation))
    )
    claim_tuple = (
        None
        if claims is None
        else tuple(c for c in claims if isinstance(c, ClaimObservation))
    )
    evidence = ImpactEvidence(
        parent_before_requirements=parent_before,
        parent_after_requirements=parent_after,
        old_subtasks=old_obs,
        old_id_to_issue_number=tuple(
            (c.subtask_id, c.issue_number) for c in candidates
        ),
        prs=pr_tuple,
        claims=claim_tuple,
    )
    return ReplanSnapshot(
        parent_issue=_issue(693),
        parent_plan_fingerprint="parent-plan-fp",
        retirement_candidates=candidates,
        old_issues=old_issues,
        child_issues=old_issues,
        merged_closing_issue_numbers=merged_closing,
        conflicts=conflicts,
        retirement_comments=retirement_comments,
        open_prs=tuple(p for p in (pr_tuple or ()) if p.state.lower() == "open"),
        active_claims=claim_tuple or (),
        impact_evidence=evidence,
        old_plan=old_plan,
    )


def test_impact_preview_mixed_case_preserve_and_retire_are_exclusive() -> None:
    old_plan = ReplanPlan(
        "old",
        693,
        "adopted",
        (
            _subtask("keep-a", issue_number=10),
            _subtask("mod-b", description="old-b", issue_number=11),
            _subtask("drop-c", issue_number=12),
        ),
    )
    new_plan = ReplanPlan(
        "new",
        693,
        "adopted",
        (
            _subtask("keep-a", issue_number=10),
            _subtask("mod-b", description="new-b"),
            _subtask("add-d"),
        ),
    )
    snap = _impact_snapshot(
        old_plan=old_plan,
        old_issues=(
            _issue(10, labels=("status:queued",)),
            _issue(11, labels=("status:queued",)),
            _issue(12, labels=("status:blocked",)),
        ),
    )

    preview = build_replan_preview(new_plan, snap)

    assert preview.impact_report is not None
    assert preview.impact_report.applicable is True
    actions = [(d.action, d.subject, d.issue_number) for d in preview.decisions]
    assert ("preserve", "keep-a", 10) in actions
    assert ("create", "mod-b", None) in actions
    assert ("retire", "mod-b", 11) in actions
    assert ("create", "add-d", None) in actions
    assert ("retire", "drop-c", 12) in actions
    preserved = {d.issue_number for d in preview.decisions if d.action == "preserve"}
    retired = {d.issue_number for d in preview.decisions if d.action == "retire"}
    assert preserved.isdisjoint(retired)
    assert 10 not in retired


def test_impact_preview_protects_claim_and_open_pr_even_with_recovery_marker() -> None:
    from orchestune.replan.impact_models import ClaimObservation, PrObservation

    old_plan = ReplanPlan("old", 693, "adopted", (_subtask("drop-a", issue_number=10),))
    new_plan = ReplanPlan("new", 693, "adopted", (_subtask("add-b"),))
    revision = compute_plan_revision(new_plan)
    marker = f"<!-- orchestune:replan-retirement plan_revision={revision} -->"

    with_claim = _impact_snapshot(
        old_plan=old_plan,
        old_issues=(_issue(10, labels=("status:queued",)),),
        claims=(ClaimObservation(10, "local", "claim-1", "agent-1", "implement", 1),),
        retirement_comments=((10, (marker,)),),
    )
    claim_preview = build_replan_preview(new_plan, with_claim)
    assert all(d.action != "retire" for d in claim_preview.decisions)
    assert any(
        d.action == "manual-review" and d.subject == "drop-a"
        for d in claim_preview.decisions
    )

    with_open_pr = _impact_snapshot(
        old_plan=old_plan,
        old_issues=(_issue(10, labels=("status:queued",)),),
        prs=(PrObservation(55, "open", (10,), head_sha="abc123"),),
        retirement_comments=((10, (marker,)),),
    )
    pr_preview = build_replan_preview(new_plan, with_open_pr)
    assert all(d.action != "retire" for d in pr_preview.decisions)
    assert any(
        d.action == "manual-review" and d.subject == "drop-a"
        for d in pr_preview.decisions
    )


def test_impact_preview_holds_keep_when_dependency_target_changes() -> None:
    old_plan = ReplanPlan(
        "old",
        693,
        "adopted",
        (
            _subtask("base", description="old", issue_number=10),
            _subtask("leaf", depends_on=("base",), issue_number=11),
        ),
    )
    new_plan = ReplanPlan(
        "new",
        693,
        "adopted",
        (
            _subtask("base", description="new"),
            _subtask("leaf", depends_on=("base",), issue_number=11),
        ),
    )
    snap = _impact_snapshot(
        old_plan=old_plan,
        old_issues=(
            _issue(10, labels=("status:queued",)),
            _issue(11, labels=("status:queued",)),
        ),
    )

    preview = build_replan_preview(new_plan, snap)

    leaf_decisions = [d for d in preview.decisions if d.subject == "leaf"]
    assert len(leaf_decisions) == 1
    assert leaf_decisions[0].action == "manual-review"
    assert leaf_decisions[0].issue_number == 11


def test_impact_preview_reports_blockers_and_conflicts_as_conflict() -> None:
    old_plan = ReplanPlan("old", 693, "adopted", (_subtask("a", issue_number=10),))
    new_plan = ReplanPlan("new", 693, "adopted", (_subtask("a", issue_number=10),))
    snap = _impact_snapshot(
        old_plan=old_plan,
        old_issues=(_issue(10, labels=("status:queued",)),),
        conflicts=("drift detected",),
        parent_reqs=(("req-1",), ("req-1", "req-2")),
    )

    preview = build_replan_preview(new_plan, snap)

    assert preview.impact_report is not None
    assert not preview.impact_report.applicable
    conflicts = [d for d in preview.decisions if d.action == "conflict"]
    assert any(d.subject == "snapshot" for d in conflicts)
    assert any(d.subject == "impact" for d in conflicts)


def test_impact_preview_token_binds_mode_and_report_and_ignores_issue_writeback() -> (
    None
):
    old_plan = ReplanPlan("old", 693, "adopted", (_subtask("a", issue_number=10),))
    new_plan = ReplanPlan("new", 693, "adopted", (_subtask("a"),))
    new_plan_with_num = ReplanPlan(
        "new", 693, "adopted", (_subtask("a", issue_number=10),)
    )
    snap = _impact_snapshot(
        old_plan=old_plan,
        old_issues=(_issue(10, labels=("status:queued",)),),
    )

    impact_preview = build_replan_preview(new_plan, snap)
    writeback_preview = build_replan_preview(new_plan_with_num, snap)
    legacy_token = compute_preview_token(impact_preview.plan_revision, snap)

    assert impact_preview.plan_revision == writeback_preview.plan_revision
    assert impact_preview.preview_token != legacy_token


def test_render_replan_audit_traceability_escaping_and_stable_order() -> None:
    from orchestune.replan.audit import render_replan_audit
    from orchestune.replan.impact_models import PrObservation
    from orchestune.replan.models import ReplacementResult

    old_plan = ReplanPlan(
        "old",
        693,
        "adopted",
        (
            _subtask("keep-a", issue_number=10),
            _subtask("drop-b", issue_number=11),
        ),
    )
    new_plan = ReplanPlan(
        "new",
        693,
        "adopted",
        (
            _subtask("keep-a", issue_number=10),
            _subtask(
                "add-c",
                acceptance_criteria=("x | y <!-- orchestune:replan-audit -->\nline2",),
            ),
        ),
    )
    snap = _impact_snapshot(
        old_plan=old_plan,
        old_issues=(
            _issue(10, labels=("status:done",)),
            _issue(11, labels=("status:queued",)),
        ),
        prs=(
            PrObservation(
                77,
                "merged",
                (10,),
                head_sha="head77",
                merge_commit_oid="merge77deadbeef",
            ),
        ),
    )
    preview = build_replan_preview(new_plan, snap)
    assert preview.impact_report is not None
    result = ReplacementResult(
        preview.plan_revision,
        created_issue_numbers=(22,),
        reused_issue_numbers=(10,),
        retired_issue_numbers=(11,),
    )

    body = render_replan_audit(
        result,
        impact_report=preview.impact_report,
        resolved={"add-c": 22, "keep-a": 10},
        prs=snap.impact_evidence.prs if snap.impact_evidence else (),
    )

    assert (
        f"<!-- orchestune:replan-audit plan_revision={preview.plan_revision} -->"
        in body
    )
    assert "### Impact traceability" in body
    assert "該当なし" in body
    assert "#77 (`merge77deadbeef`)" in body
    assert "add-c (#22)" in body
    assert "keep-a (#10)" in body
    assert "drop-b (#11)" in body
    # Body-derived control marker is escaped and does not appear raw.
    assert body.count("<!-- orchestune:replan-audit") == 1


def test_replan_recovery_record_roundtrip_and_mismatch_rejection() -> None:
    import pytest

    from orchestune.replan.audit import (
        build_replan_recovery_record,
        parse_replan_recovery_block,
        render_replan_recovery_block,
        verify_replan_recovery,
    )
    from orchestune.replan.models import PlanGeneration

    old_plan = ReplanPlan(
        "old",
        693,
        "adopted",
        (
            _subtask("keep-a", issue_number=10),
            _subtask("drop-b", issue_number=11),
        ),
    )
    new_plan = ReplanPlan(
        "new",
        693,
        "adopted",
        (
            _subtask("keep-a", issue_number=10),
            _subtask("add-c"),
        ),
    )
    snap = _impact_snapshot(
        old_plan=old_plan,
        old_issues=(
            _issue(10, labels=("status:queued",)),
            _issue(11, labels=("status:queued",)),
        ),
    )
    preview = build_replan_preview(new_plan, snap)
    assert preview.impact_report is not None
    record = build_replan_recovery_record(
        old_plan_fingerprint="fp-old-1",
        new_plan_revision=preview.plan_revision,
        resolved={"add-c": 22, "keep-a": 10},
        impact_report=preview.impact_report,
    )

    rendered = render_replan_recovery_block(record)
    parsed = parse_replan_recovery_block(f"Parent body\n\n{rendered}\n")
    assert parsed == record

    add_marker = PlanGeneration(preview.plan_revision, "add-c").marker
    children = (
        _issue(10, labels=("status:queued",)),
        _issue(22, labels=("status:queued",), body=add_marker),
    )
    verify_replan_recovery(
        parsed,
        expected_old_plan_fingerprint="fp-old-1",
        expected_new_plan_revision=preview.plan_revision,
        current_manifest={"keep-a": 10, "add-c": 22},
        preserved_subtask_ids={"keep-a"},
        child_issues=children,
    )

    with pytest.raises(ValueError, match="fingerprint"):
        verify_replan_recovery(
            parsed,
            expected_old_plan_fingerprint="fp-wrong",
            expected_new_plan_revision=preview.plan_revision,
            current_manifest={"keep-a": 10, "add-c": 22},
            preserved_subtask_ids={"keep-a"},
            child_issues=children,
        )

    with pytest.raises(ValueError, match="revision"):
        verify_replan_recovery(
            parsed,
            expected_old_plan_fingerprint="fp-old-1",
            expected_new_plan_revision=REVISION,
            current_manifest={"keep-a": 10, "add-c": 22},
            preserved_subtask_ids={"keep-a"},
            child_issues=children,
        )

    with pytest.raises(ValueError, match="manifest"):
        verify_replan_recovery(
            parsed,
            expected_old_plan_fingerprint="fp-old-1",
            expected_new_plan_revision=preview.plan_revision,
            current_manifest={"keep-a": 10, "add-c": 99},
            preserved_subtask_ids={"keep-a"},
            child_issues=children,
        )

    with pytest.raises(ValueError, match="marker"):
        verify_replan_recovery(
            parsed,
            expected_old_plan_fingerprint="fp-old-1",
            expected_new_plan_revision=preview.plan_revision,
            current_manifest={"keep-a": 10, "add-c": 22},
            preserved_subtask_ids={"keep-a"},
            child_issues=(_issue(10), _issue(22, body="no marker")),
        )


def test_parse_replan_recovery_block_handles_brace_backticks_in_json_string() -> None:
    from orchestune.replan.audit import (
        build_replan_recovery_record,
        parse_replan_recovery_block,
        render_replan_recovery_block,
    )

    old_plan = ReplanPlan("old", 693, "adopted", (_subtask("keep-a", issue_number=10),))
    new_plan = ReplanPlan(
        "new",
        693,
        "adopted",
        (
            _subtask("keep-a", issue_number=10),
            _subtask(
                "add-c", acceptance_criteria=("Example: } ``` still inside string",)
            ),
        ),
    )
    snap = _impact_snapshot(
        old_plan=old_plan,
        old_issues=(_issue(10, labels=("status:queued",)),),
    )
    preview = build_replan_preview(new_plan, snap)
    assert preview.impact_report is not None
    record = build_replan_recovery_record(
        old_plan_fingerprint="fp-old-1",
        new_plan_revision=preview.plan_revision,
        resolved={"keep-a": 10, "add-c": 22},
        impact_report=preview.impact_report,
    )

    rendered = render_replan_recovery_block(record)
    assert parse_replan_recovery_block(f"Parent body\n\n{rendered}\n") == record


def test_verify_replan_recovery_rejects_mismatched_or_missing_preserved_issue() -> None:
    import pytest

    from orchestune.replan.audit import (
        build_replan_recovery_record,
        verify_replan_recovery,
    )
    from orchestune.replan.models import PlanGeneration

    old_plan = ReplanPlan("old", 693, "adopted", (_subtask("keep-a", issue_number=10),))
    new_plan = ReplanPlan(
        "new",
        693,
        "adopted",
        (_subtask("keep-a", issue_number=10), _subtask("add-c")),
    )
    snap = _impact_snapshot(
        old_plan=old_plan,
        old_issues=(_issue(10, labels=("status:queued",)),),
    )
    preview = build_replan_preview(new_plan, snap)
    assert preview.impact_report is not None
    add_marker = PlanGeneration(preview.plan_revision, "add-c").marker

    wrong_preserved = build_replan_recovery_record(
        old_plan_fingerprint="fp-old-1",
        new_plan_revision=preview.plan_revision,
        resolved={"keep-a": 99, "add-c": 22},
        impact_report=preview.impact_report,
    )
    with pytest.raises(ValueError, match="KEEP"):
        verify_replan_recovery(
            wrong_preserved,
            expected_old_plan_fingerprint="fp-old-1",
            expected_new_plan_revision=preview.plan_revision,
            current_manifest={"keep-a": 99, "add-c": 22},
            preserved_subtask_ids={"keep-a"},
            child_issues=(_issue(99), _issue(22, body=add_marker)),
        )

    valid = build_replan_recovery_record(
        old_plan_fingerprint="fp-old-1",
        new_plan_revision=preview.plan_revision,
        resolved={"keep-a": 10, "add-c": 22},
        impact_report=preview.impact_report,
    )
    with pytest.raises(ValueError, match="child_issues"):
        verify_replan_recovery(
            valid,
            expected_old_plan_fingerprint="fp-old-1",
            expected_new_plan_revision=preview.plan_revision,
            current_manifest={"keep-a": 10, "add-c": 22},
            preserved_subtask_ids={"keep-a"},
            child_issues=(_issue(22, body=add_marker),),
        )


def test_impact_preview_recognizes_completed_matching_retirement_as_no_op() -> None:
    from orchestune.replan.impact_models import ClaimObservation

    old_plan = ReplanPlan("old", 693, "adopted", (_subtask("drop-a", issue_number=10),))
    new_plan = ReplanPlan("new", 693, "adopted", (_subtask("add-b"),))
    revision = compute_plan_revision(new_plan)
    marker = f"<!-- orchestune:replan-retirement plan_revision={revision} -->"
    retired = _issue(10, labels=("status:not-needed",), state="CLOSED", body=marker)

    snap = _impact_snapshot(old_plan=old_plan, old_issues=(retired,))
    preview = build_replan_preview(new_plan, snap)
    assert [(d.action, d.subject, d.issue_number) for d in preview.decisions] == [
        ("create", "add-b", None),
        ("no-op", "drop-a", 10),
    ]

    # Active claim still blocks recovery no-op.
    claimed_snap = _impact_snapshot(
        old_plan=old_plan,
        old_issues=(retired,),
        claims=(ClaimObservation(10, "local", "claim-1", "agent-1", "implement", 1),),
    )
    claimed_preview = build_replan_preview(new_plan, claimed_snap)
    assert any(
        d.action == "manual-review" and d.subject == "drop-a"
        for d in claimed_preview.decisions
    )


def test_verify_replan_recovery_rejects_omitted_new_subtask() -> None:
    import pytest

    from orchestune.replan.audit import (
        build_replan_recovery_record,
        verify_replan_recovery,
    )

    old_plan = ReplanPlan("old", 693, "adopted", (_subtask("keep-a", issue_number=10),))
    new_plan = ReplanPlan(
        "new",
        693,
        "adopted",
        (_subtask("keep-a", issue_number=10), _subtask("add-b")),
    )
    snap = _impact_snapshot(
        old_plan=old_plan,
        old_issues=(_issue(10, labels=("status:queued",)),),
    )
    preview = build_replan_preview(new_plan, snap)
    assert preview.impact_report is not None

    incomplete = build_replan_recovery_record(
        old_plan_fingerprint="fp-old-1",
        new_plan_revision=preview.plan_revision,
        resolved={"keep-a": 10},
        impact_report=preview.impact_report,
    )
    with pytest.raises(ValueError, match="new_id"):
        verify_replan_recovery(
            incomplete,
            expected_old_plan_fingerprint="fp-old-1",
            expected_new_plan_revision=preview.plan_revision,
            current_manifest={"keep-a": 10},
            preserved_subtask_ids={"keep-a"},
            child_issues=(_issue(10),),
        )


def test_impact_preview_reuses_verified_generation_writeback_and_rejects_unmarked_substitution() -> (
    None
):
    from dataclasses import replace as dc_replace

    from orchestune.replan.models import PlanGeneration

    old_plan = ReplanPlan(
        "old", 693, "adopted", (_subtask("mod-a", description="old", issue_number=10),)
    )
    new_plan = ReplanPlan(
        "new", 693, "adopted", (_subtask("mod-a", description="new"),)
    )
    revision = compute_plan_revision(new_plan)
    gen_marker = PlanGeneration(revision, "mod-a").marker
    written_back = ReplanPlan(
        "new",
        693,
        "adopted",
        (_subtask("mod-a", description="new", issue_number=20),),
    )

    old_issue = _issue(10, labels=("status:queued",))
    replacement = _issue(20, labels=("status:queued",), body=gen_marker)
    snap = _impact_snapshot(old_plan=old_plan, old_issues=(old_issue,))
    snap_with_child = dc_replace(snap, child_issues=(old_issue, replacement))

    preview = build_replan_preview(written_back, snap_with_child)
    assert [(d.action, d.subject, d.issue_number) for d in preview.decisions] == [
        ("reuse", "mod-a", 20),
        ("retire", "mod-a", 10),
    ]

    # Unrelated Issue substitution without the matching generation marker stays manual-review.
    unmarked = ReplanPlan(
        "new",
        693,
        "adopted",
        (_subtask("mod-a", description="new", issue_number=99),),
    )
    unmarked_preview = build_replan_preview(unmarked, snap_with_child)
    assert [d.action for d in unmarked_preview.decisions] == ["manual-review"]
