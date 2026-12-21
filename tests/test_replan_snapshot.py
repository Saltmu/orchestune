from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from orchestune.dag.contracts import is_contract_writer
from orchestune.dag.parsing import parse_subtask
from orchestune.models import IssueRecord, PrRecord
from orchestune.replan.impact import build_impact_report
from orchestune.replan.impact_models import ClaimObservation, ImpactClassification
from orchestune.replan.models import ReplanPlan
from orchestune.replan.snapshot import collect_replan_snapshot


def _issue(number: int, body: str = "", *, state: str = "OPEN") -> IssueRecord:
    return IssueRecord(number, f"Issue {number}", body, (), "2026-01-01", state)


@dataclass
class FakeForge:
    parent: IssueRecord
    children: list[IssueRecord]
    prs: list[PrRecord]

    def get_issue(self, number: int) -> IssueRecord | None:
        return self.parent if number == self.parent.number else None

    def list_sub_issues(self, number: int) -> list[IssueRecord]:
        assert number == self.parent.number
        return self.children

    def list_prs(self, state: str = "open", **_: object) -> list[PrRecord]:
        assert state == "merged"
        return self.prs


def test_collects_only_issues_enumerated_by_parent_plan_and_is_read_only() -> None:
    parent = _issue(
        693,
        "<!-- orchestune:decomposition-plan -->\n```yaml\nsubtasks:\n"
        "- id: old-a\n  issue_number: 10\n```\n",
    )
    forge = FakeForge(
        parent,
        [_issue(10), _issue(11)],
        [PrRecord(99, "x", (), closes_issue_numbers=(10,))],
    )

    snapshot = collect_replan_snapshot(forge, 693)

    assert snapshot.retirement_candidates[0].issue_number == 10
    assert [issue.number for issue in snapshot.old_issues] == [10]
    assert [issue.number for issue in snapshot.child_issues] == [10, 11]
    assert snapshot.merged_closing_issue_numbers == (10,)


def test_collects_merged_subissue_branch_issue_without_closing_reference() -> None:
    parent = _issue(
        693,
        "<!-- orchestune:decomposition-plan -->\n```yaml\nsubtasks:\n"
        "- id: old-a\n  issue_number: 10\n```\n",
    )
    forge = FakeForge(
        parent,
        [_issue(10)],
        [
            PrRecord(
                99,
                "claude/issue-10-old-a",
                (),
                closes_issue_numbers=(),
            )
        ],
    )

    snapshot = collect_replan_snapshot(forge, 693)

    assert snapshot.merged_closing_issue_numbers == (10,)


def test_snapshot_fails_closed_when_parent_plan_number_and_body_id_disagree() -> None:
    parent = _issue(
        693,
        "<!-- orchestune:decomposition-plan -->\n```yaml\nsubtasks:\n"
        "- id: old-a\n  issue_number: 10\n```\n",
    )
    forge = FakeForge(parent, [_issue(10, "```yaml\nsubtask_id: other\n```")], [])

    snapshot = collect_replan_snapshot(forge, 693)

    assert snapshot.conflicts == (
        "old Issue #10 declares subtask_id 'other', expected 'old-a'",
    )


def test_snapshot_rejects_non_string_subtask_id_in_parent_plan() -> None:
    parent = _issue(
        693,
        "<!-- orchestune:decomposition-plan -->\n```yaml\nsubtasks:\n"
        "- id: 12\n  issue_number: 10\n```\n",
    )

    with pytest.raises(ValueError, match="invalid old subtask"):
        collect_replan_snapshot(FakeForge(parent, [_issue(10)], []), 693)


@pytest.mark.parametrize(
    "tier_yaml", ["weak", "middle", "strong", "''", "false", "0", "[]", "{}"]
)
@pytest.mark.parametrize("number_yaml", ["  issue_number: 10\n", ""])
def test_snapshot_rejects_retired_tier_in_all_parent_entries(tier_yaml, number_yaml):
    parent = _issue(
        693,
        "<!-- orchestune:decomposition-plan -->\n```yaml\nsubtasks:\n"
        f"- id: old-a\n{number_yaml}  model_tier: {tier_yaml}\n```\n",
    )
    with pytest.raises(ValueError, match="model_tier.*retired.*execution_profile"):
        collect_replan_snapshot(FakeForge(parent, [], []), 693)


@pytest.mark.parametrize("tier_yaml", ["null", ""])
def test_snapshot_accepts_empty_and_null_tier(tier_yaml):
    parent = _issue(
        693,
        "<!-- orchestune:decomposition-plan -->\n```yaml\nsubtasks:\n"
        f"- id: old-a\n  issue_number: 10\n  model_tier: {tier_yaml}\n```\n",
    )
    assert (
        collect_replan_snapshot(FakeForge(parent, [], []), 693)
        .retirement_candidates[0]
        .issue_number
        == 10
    )


@dataclass
class EvidenceFakeForge:
    parent: IssueRecord
    children: list[IssueRecord]
    open_prs: list[PrRecord]
    merged_prs: list[PrRecord]
    extra_issues: dict[int, IssueRecord] | None = None

    def get_issue(self, number: int) -> IssueRecord | None:
        if number == self.parent.number:
            return self.parent
        return (self.extra_issues or {}).get(number)

    def list_sub_issues(self, number: int) -> list[IssueRecord]:
        assert number == self.parent.number
        return self.children

    def list_prs(self, state: str = "open", **kwargs: object) -> list[PrRecord]:
        recorded: list[tuple[str, dict[str, object]]] = getattr(self, "last_kwargs", [])
        recorded.append((state, dict(kwargs)))
        self.last_kwargs = recorded
        if state == "open":
            return self.open_prs
        if state == "merged":
            return self.merged_prs
        if state == "closed":
            return getattr(self, "closed_prs", [])
        raise AssertionError(f"unexpected PR state: {state}")


class _StaticClaimReader:
    def __init__(self, claims: tuple[ClaimObservation, ...]) -> None:
        self._claims = claims

    def read_claims(
        self, issue_numbers: tuple[int, ...]
    ) -> tuple[ClaimObservation, ...]:
        allowed = set(issue_numbers)
        return tuple(c for c in self._claims if c.issue_number in allowed)


class _FailingClaimReader:
    def read_claims(
        self, issue_numbers: tuple[int, ...]
    ) -> tuple[ClaimObservation, ...]:
        raise RuntimeError("lease store unavailable")


def test_impact_evidence_collects_open_pr_heads_claims_and_ignores_unrelated_prs() -> (
    None
):
    before_body = (
        "## 受入条件\n- [x] Excel import\n\n"
        "<!-- orchestune:decomposition-plan -->\n```yaml\n"
        "parent_issue_number: 693\n"
        "subtasks:\n- id: old-a\n  description: excel parser\n"
        "  acceptance_criteria: [parse xlsx]\n  issue_number: 10\n```\n"
    )
    after_body = (
        "## 受入条件\n- [x] Excel import\n- [ ] CSV import\n\n"
        "<!-- orchestune:decomposition-plan -->\n```yaml\n"
        "parent_issue_number: 693\n"
        "subtasks:\n- id: old-a\n  description: excel parser\n"
        "  acceptance_criteria: [parse xlsx]\n  issue_number: 10\n```\n"
    )
    child_10 = _issue(
        10, "## Footprint\n```yaml\nsubtask_id: old-a\nfootprint: [src/a.py]\n```\n"
    )
    pr_target = PrRecord(
        50,
        "task/issue-10-old-a",
        ("src/a.py",),
        closes_issue_numbers=(10,),
        state="OPEN",
        head_sha="sha-1",
    )
    pr_unrelated = PrRecord(
        99,
        "task/issue-999-other",
        ("other.py",),
        closes_issue_numbers=(999,),
        state="OPEN",
        head_sha="sha-other",
    )
    claim_1 = ClaimObservation(10, "lease", "c-1", "worker-a", "claimed", 1)
    forge = EvidenceFakeForge(
        _issue(693, after_body),
        [child_10],
        [pr_unrelated, pr_target],
        [],
    )

    snap1 = collect_replan_snapshot(
        forge,
        693,
        before_parent_body=before_body,
        claim_reader=_StaticClaimReader((claim_1,)),
    )
    assert (
        "open",
        {"limit": 2000, "include_files": True, "paginate_files": True},
    ) in forge.last_kwargs
    assert (
        "merged",
        {"limit": 2000, "include_files": True, "paginate_files": True},
    ) in forge.last_kwargs
    assert snap1.impact_evidence is not None
    assert snap1.impact_evidence.parent_before_requirements == ("- [x] Excel import",)
    assert snap1.impact_evidence.parent_after_requirements == (
        "- [x] Excel import",
        "- [ ] CSV import",
    )
    assert len(snap1.open_prs) == 1
    assert snap1.open_prs[0].head_sha == "sha-1"
    assert snap1.active_claims == (claim_1,)
    assert snap1.old_plan is not None
    assert snap1.old_plan.subtasks[0].id == "old-a"
    assert snap1.conflicts == ()

    # Unrelated PR change must NOT change state_fingerprint
    pr_unrelated_updated = PrRecord(
        99,
        "task/issue-999-other",
        ("other.py",),
        closes_issue_numbers=(999,),
        state="OPEN",
        head_sha="sha-other-2",
    )
    snap_unrelated = collect_replan_snapshot(
        EvidenceFakeForge(
            _issue(693, after_body), [child_10], [pr_target, pr_unrelated_updated], []
        ),
        693,
        before_parent_body=before_body,
        claim_reader=_StaticClaimReader((claim_1,)),
    )
    assert snap_unrelated.state_fingerprint() == snap1.state_fingerprint()

    # Target PR HEAD change MUST change state_fingerprint
    pr_target_updated = PrRecord(
        50,
        "task/issue-10-old-a",
        ("src/a.py",),
        closes_issue_numbers=(10,),
        state="OPEN",
        head_sha="sha-2",
    )
    snap_pr_changed = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, after_body), [child_10], [pr_target_updated], []),
        693,
        before_parent_body=before_body,
        claim_reader=_StaticClaimReader((claim_1,)),
    )
    assert snap_pr_changed.state_fingerprint() != snap1.state_fingerprint()

    # Claim owner change MUST change state_fingerprint
    claim_2 = ClaimObservation(10, "lease", "c-1", "worker-b", "claimed", 2)
    snap_claim_changed = collect_replan_snapshot(
        forge,
        693,
        before_parent_body=before_body,
        claim_reader=_StaticClaimReader((claim_2,)),
    )
    assert snap_claim_changed.state_fingerprint() != snap1.state_fingerprint()

    # Parent requirement change MUST change state_fingerprint
    after_body_2 = after_body.replace("- [ ] CSV import", "- [ ] JSON import")
    snap_req_changed = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, after_body_2), [child_10], [pr_target], []),
        693,
        before_parent_body=before_body,
        claim_reader=_StaticClaimReader((claim_1,)),
    )
    assert snap_req_changed.state_fingerprint() != snap1.state_fingerprint()


def test_missing_or_failing_claim_reader_and_missing_pr_head_fail_closed() -> None:
    body = (
        "## 受入条件\n- [ ] req\n\n"
        "<!-- orchestune:decomposition-plan -->\n```yaml\n"
        "parent_issue_number: 693\n"
        "subtasks:\n- id: old-a\n  issue_number: 10\n```\n"
    )
    pr_no_head = PrRecord(
        50,
        "task/issue-10-old-a",
        ("src/a.py",),
        closes_issue_numbers=(10,),
        state="OPEN",
        head_sha="",
    )
    forge = EvidenceFakeForge(
        _issue(693, body),
        [],
        [pr_no_head],
        [],
        extra_issues={
            10: _issue(10, "## Footprint\n```yaml\nsubtask_id: old-a\n```\n")
        },
    )

    # No claim_reader -> claims=None (NOT ()) and conflict recorded
    snap_missing = collect_replan_snapshot(forge, 693, before_parent_body=body)
    assert snap_missing.impact_evidence is not None
    assert snap_missing.impact_evidence.claims is None
    assert "claim_reader_missing" in snap_missing.impact_evidence.observation_errors
    assert any("missing head_sha" in c for c in snap_missing.conflicts)
    # Detached old issue #10 was fetched via get_issue
    assert [i.number for i in snap_missing.old_issues] == [10]

    # Failing claim_reader -> claims=None (NOT ()) and conflict recorded
    snap_failed = collect_replan_snapshot(
        forge, 693, before_parent_body=body, claim_reader=_FailingClaimReader()
    )
    assert snap_failed.impact_evidence is not None
    assert snap_failed.impact_evidence.claims is None
    assert any(
        err.startswith("claim_read_failed:")
        for err in snap_failed.impact_evidence.observation_errors
    )


def test_empty_claim_reader_distinguishes_confirmed_empty_from_missing() -> None:
    body = (
        "## Acceptance Criteria\n- [ ] req\n\n"
        "<!-- orchestune:decomposition-plan -->\n```yaml\n"
        "parent_issue_number: 693\n"
        "subtasks:\n- id: old-a\n  issue_number: 10\n```\n"
    )
    forge = EvidenceFakeForge(
        _issue(693, body),
        [_issue(10, "## Footprint\n```yaml\nsubtask_id: old-a\n```\n")],
        [],
        [],
    )
    snap = collect_replan_snapshot(
        forge, 693, before_parent_body=body, claim_reader=_StaticClaimReader(())
    )
    assert snap.impact_evidence is not None
    assert snap.impact_evidence.claims == ()
    assert snap.impact_evidence.prs == ()


def test_unparseable_child_body_preserves_missing_old_plan_reason() -> None:
    # Regression for PR #2593 P2: manifest omits acceptance_criteria and child body
    # cannot be parsed without a matching template/adoption marker.
    body = (
        "## Acceptance Criteria\n- [ ] req\n\n"
        "<!-- orchestune:decomposition-plan -->\n```yaml\n"
        "parent_issue_number: 693\n"
        "subtasks:\n- id: old-a\n  issue_number: 10\n```\n"
    )
    forge = EvidenceFakeForge(
        _issue(693, body),
        [
            _issue(
                10,
                "## Acceptance Criteria\n- [ ] keep this\n\n"
                "## Footprint\n```yaml\nsubtask_id: old-a\n```\n",
            )
        ],
        [],
        [],
    )
    snap = collect_replan_snapshot(
        forge, 693, before_parent_body=body, claim_reader=_StaticClaimReader(())
    )
    assert snap.old_plan is None
    assert snap.impact_evidence is not None
    assert (
        snap.impact_evidence.old_plan_missing_reason == "subtask_body_parse_failed:10"
    )
    assert "subtask_body_parse_failed:10" in snap.conflicts


def test_missing_old_child_marks_old_plan_incomplete() -> None:
    # Regression for PR #2593 Round 2 P2: manifest omits acceptance_criteria and
    # child #10 cannot be fetched.
    body = (
        "## Acceptance Criteria\n- [ ] req\n\n"
        "<!-- orchestune:decomposition-plan -->\n```yaml\n"
        "parent_issue_number: 693\n"
        "subtasks:\n- id: old-a\n  issue_number: 10\n```\n"
    )
    snap = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, body), [], [], []),
        693,
        before_parent_body=body,
        claim_reader=_StaticClaimReader(()),
    )
    assert snap.old_plan is None
    assert snap.impact_evidence is not None
    assert snap.impact_evidence.old_plan_missing_reason == "missing_old_issue:10"
    assert "missing_old_issue:10" in snap.conflicts


def test_additional_merged_pr_changes_state_fingerprint() -> None:
    # Regression for PR #2593 Round 2 P2: second merged PR for the same closed
    # old Issue must invalidate state_fingerprint even though merged_closing is unchanged.
    body = (
        "## Acceptance Criteria\n- [ ] req\n\n"
        "<!-- orchestune:decomposition-plan -->\n```yaml\n"
        "parent_issue_number: 693\n"
        "subtasks:\n- id: old-a\n  acceptance_criteria: [r]\n  issue_number: 10\n```\n"
    )
    child_10 = _issue(10, "## Footprint\n```yaml\nsubtask_id: old-a\n```\n")
    pr1 = PrRecord(
        101,
        "task/issue-10-a",
        ("a.py",),
        closes_issue_numbers=(10,),
        state="MERGED",
        merge_commit_oid="oid-1",
    )
    pr2 = PrRecord(
        102,
        "task/issue-10-b",
        ("b.py",),
        closes_issue_numbers=(10,),
        state="MERGED",
        merge_commit_oid="oid-2",
    )
    snap1 = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, body), [child_10], [], [pr1]),
        693,
        before_parent_body=body,
        claim_reader=_StaticClaimReader(()),
    )
    snap2 = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, body), [child_10], [], [pr1, pr2]),
        693,
        before_parent_body=body,
        claim_reader=_StaticClaimReader(()),
    )
    assert snap1.merged_closing_issue_numbers == snap2.merged_closing_issue_numbers
    assert snap1.state_fingerprint() != snap2.state_fingerprint()


def test_old_subtask_observation_preserves_blocked_by_dependencies() -> None:
    # Regression for PR #2593 Round 3 P2: native dependencies in IssueRecord.blocked_by
    # must be preserved in OldSubtaskObservation.dependency_issue_numbers.
    body = (
        "## Acceptance Criteria\n- [ ] req\n\n"
        "<!-- orchestune:decomposition-plan -->\n```yaml\n"
        "parent_issue_number: 693\n"
        "subtasks:\n- id: old-a\n  acceptance_criteria: [r]\n  issue_number: 10\n```\n"
    )
    child_10 = IssueRecord(
        10,
        "Issue 10",
        "## Footprint\n```yaml\nsubtask_id: old-a\n```\n",
        (),
        "2026-01-01",
        "OPEN",
        blocked_by=(8, 7),
    )
    snap = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, body), [child_10], [], []),
        693,
        before_parent_body=body,
        claim_reader=_StaticClaimReader(()),
    )
    assert snap.impact_evidence is not None
    assert snap.impact_evidence.old_subtasks[0].dependency_issue_numbers == (7, 8)


def test_diverged_before_manifest_reports_conflict_and_scopes_to_before_plan() -> None:
    # Regression for PR #2593 Round 3 P2: when before_parent_body lists old-a/#10
    # and current parent lists new-b/#11, snapshot must record conflict and keep
    # old-a/#10 in evidence scope (including PRs/claims for #10).
    before_body = (
        "## Acceptance Criteria\n- [ ] req\n\n"
        "<!-- orchestune:decomposition-plan -->\n```yaml\n"
        "parent_issue_number: 693\n"
        "subtasks:\n- id: old-a\n  acceptance_criteria: [r]\n  issue_number: 10\n```\n"
    )
    current_body = (
        "## Acceptance Criteria\n- [ ] req\n\n"
        "<!-- orchestune:decomposition-plan -->\n```yaml\n"
        "parent_issue_number: 693\n"
        "subtasks:\n- id: new-b\n  acceptance_criteria: [r]\n  issue_number: 11\n```\n"
    )
    pr_10 = PrRecord(
        50,
        "task/issue-10-old-a",
        ("a.py",),
        closes_issue_numbers=(10,),
        state="OPEN",
        head_sha="sha-10",
    )
    snap = collect_replan_snapshot(
        EvidenceFakeForge(
            _issue(693, current_body),
            [_issue(11, "## Footprint\n```yaml\nsubtask_id: new-b\n```\n")],
            [pr_10],
            [],
        ),
        693,
        before_parent_body=before_body,
        claim_reader=_StaticClaimReader(()),
    )
    assert "before_parent_manifest_mismatch" in snap.conflicts
    assert snap.impact_evidence is not None
    assert snap.impact_evidence.old_id_to_issue_number == (("old-a", 10),)
    assert [pr.pr_number for pr in snap.open_prs] == [50]


def test_merged_pr_with_100_files_is_marked_incomplete() -> None:
    # Regression for PR #2593 Round 4 P2: forge only paginates open PRs,
    # so merged PRs with >= 100 files must not be marked complete.
    body = (
        "## Acceptance Criteria\n- [ ] req\n\n"
        "<!-- orchestune:decomposition-plan -->\n```yaml\n"
        "parent_issue_number: 693\n"
        "subtasks:\n- id: old-a\n  acceptance_criteria: [r]\n  issue_number: 10\n```\n"
    )
    child_10 = _issue(10, "## Footprint\n```yaml\nsubtask_id: old-a\n```\n")
    big_merged = PrRecord(
        105,
        "task/issue-10-big",
        tuple(f"f{i}.py" for i in range(100)),
        closes_issue_numbers=(10,),
        state="MERGED",
        merge_commit_oid="oid-big",
        is_files_truncated=False,
    )
    snap = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, body), [child_10], [], [big_merged]),
        693,
        before_parent_body=body,
        claim_reader=_StaticClaimReader(()),
    )
    assert snap.impact_evidence is not None
    assert snap.impact_evidence.prs is not None
    assert snap.impact_evidence.prs[0].complete is False
    assert "PR #105 observation is incomplete" in snap.conflicts


def test_reconstructed_old_subtask_preserves_all_semantic_fields() -> None:
    # Regression for PR #2593 Round 4 P2: overview, proposed_changes,
    # verification_plan, and execution_profile must be preserved.
    body = (
        "## Acceptance Criteria\n- [ ] req\n\n"
        "<!-- orchestune:decomposition-plan -->\n```yaml\n"
        "parent_issue_number: 693\n"
        "subtasks:\n"
        "- id: old-a\n"
        "  description: desc\n"
        "  overview: ov\n"
        "  acceptance_criteria: [ac1]\n"
        "  proposed_changes: [ch1]\n"
        "  verification_plan: [vp1]\n"
        "  execution_profile: fast\n"
        "  issue_number: 10\n"
        "```\n"
    )
    child_10 = _issue(10, "## Footprint\n```yaml\nsubtask_id: old-a\n```\n")
    snap = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, body), [child_10], [], []),
        693,
        before_parent_body=body,
        claim_reader=_StaticClaimReader(()),
    )
    assert snap.old_plan is not None
    task = snap.old_plan.subtasks[0]
    assert task.overview == "ov"
    assert task.proposed_changes == ("ch1",)
    assert task.verification_plan == ("vp1",)
    assert task.execution_profile == "fast"


def test_snapshot_identity_conflict_propagates_to_impact_report_blockers() -> None:
    # Regression for PR #2595 Round 1 P2: snapshot identity conflicts must be
    # preserved as impact-report blockers so removing a conflicted subtask fails closed.
    body = (
        "## Acceptance Criteria\n- [ ] req\n\n"
        "<!-- orchestune:decomposition-plan -->\n```yaml\n"
        "parent_issue_number: 693\n"
        "subtasks:\n- id: a\n  acceptance_criteria: [r]\n  issue_number: 10\n```\n"
    )
    child_10 = _issue(10, "## Footprint\n```yaml\nsubtask_id: other\n```\n")
    snap = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, body), [child_10], [], []),
        693,
        before_parent_body=body,
        claim_reader=_StaticClaimReader(()),
    )
    assert any("declares subtask_id 'other'" in c for c in snap.conflicts)
    assert snap.impact_evidence is not None
    assert any(
        "declares subtask_id 'other'" in err
        for err in snap.impact_evidence.observation_errors
    )

    new_plan = ReplanPlan(
        title="remove-a",
        parent_issue_number=693,
        parent_issue_source="adopted",
        subtasks=(),
    )
    report = build_impact_report(new_plan, snap, old_plan=snap.old_plan)
    assert report.applicable is False
    assert any("declares subtask_id 'other'" in r for r in report.blocking_reasons)


def test_reconstructed_old_subtask_preserves_explicit_writes_shared_contract() -> None:
    # Regression for PR #2595 Round 1 P2: explicit writes_shared_contract: false on
    # a hotspot footprint must preserve writes_shared_contract_explicit=True so
    # unchanged tasks match dag.parsing.parse_subtask and stay KEEP.
    body = (
        "## Acceptance Criteria\n- [ ] req\n\n"
        "<!-- orchestune:decomposition-plan -->\n```yaml\n"
        "parent_issue_number: 693\n"
        "subtasks:\n"
        "- id: done-reader\n"
        "  description: read registry\n"
        "  footprint: [src/registry.py]\n"
        "  acceptance_criteria: [ac1]\n"
        "  shared_contract: api\n"
        "  writes_shared_contract: false\n"
        "  issue_number: 10\n"
        "- id: queued-reader\n"
        "  description: queued read registry\n"
        "  footprint: [src/registry.py]\n"
        "  acceptance_criteria: [ac2]\n"
        "  shared_contract: api\n"
        "  writes_shared_contract: false\n"
        "  issue_number: 11\n"
        "- id: consumer\n"
        "  description: consume api\n"
        "  footprint: [src/consumer.py]\n"
        "  depends_on: [queued-reader]\n"
        "  acceptance_criteria: [ac3]\n"
        "  shared_contract: api\n"
        "  issue_number: 12\n"
        "- id: inferred-writer\n"
        "  description: omitted flag on hotspot\n"
        "  footprint: [src/registry.py]\n"
        "  acceptance_criteria: [ac4]\n"
        "  shared_contract: api\n"
        "  issue_number: 13\n"
        "- id: explicit-writer\n"
        "  description: explicit true\n"
        "  footprint: [src/plain.py]\n"
        "  acceptance_criteria: [ac5]\n"
        "  shared_contract: api\n"
        "  writes_shared_contract: true\n"
        "  issue_number: 14\n"
        "```\n"
    )
    children = [
        IssueRecord(
            10,
            "Issue 10",
            "## Footprint\n```yaml\nsubtask_id: done-reader\n```\n",
            ("status:done",),
            "2026-01-01",
            "CLOSED",
        ),
        IssueRecord(
            11,
            "Issue 11",
            "## Footprint\n```yaml\nsubtask_id: queued-reader\n```\n",
            ("status:queued",),
            "2026-01-01",
            "OPEN",
        ),
        IssueRecord(
            12,
            "Issue 12",
            "## Footprint\n```yaml\nsubtask_id: consumer\n```\n",
            ("status:done",),
            "2026-01-01",
            "CLOSED",
        ),
        IssueRecord(
            13,
            "Issue 13",
            "## Footprint\n```yaml\nsubtask_id: inferred-writer\n```\n",
            ("status:queued",),
            "2026-01-01",
            "OPEN",
        ),
        IssueRecord(
            14,
            "Issue 14",
            "## Footprint\n```yaml\nsubtask_id: explicit-writer\n```\n",
            ("status:queued",),
            "2026-01-01",
            "OPEN",
        ),
    ]
    snap = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, body), children, [], []),
        693,
        before_parent_body=body,
        claim_reader=_StaticClaimReader(()),
    )
    assert snap.old_plan is not None
    old_by_id = {task.id: task for task in snap.old_plan.subtasks}
    assert old_by_id["done-reader"].writes_shared_contract is False
    assert old_by_id["done-reader"].writes_shared_contract_explicit is True
    assert is_contract_writer(old_by_id["done-reader"]) is False
    assert old_by_id["inferred-writer"].writes_shared_contract is False
    assert old_by_id["inferred-writer"].writes_shared_contract_explicit is False
    assert is_contract_writer(old_by_id["inferred-writer"]) is True
    assert old_by_id["explicit-writer"].writes_shared_contract is True
    assert old_by_id["explicit-writer"].writes_shared_contract_explicit is True
    assert is_contract_writer(old_by_id["explicit-writer"]) is True

    proposed_raw: list[dict[str, Any]] = [
        {
            "id": "done-reader",
            "description": "read registry",
            "footprint": ["src/registry.py"],
            "acceptance_criteria": ["ac1"],
            "shared_contract": "api",
            "writes_shared_contract": False,
        },
        {
            "id": "queued-reader",
            "description": "queued read registry",
            "footprint": ["src/registry.py"],
            "acceptance_criteria": ["ac2"],
            "shared_contract": "api",
            "writes_shared_contract": False,
        },
        {
            "id": "consumer",
            "description": "consume api",
            "footprint": ["src/consumer.py"],
            "depends_on": ["queued-reader"],
            "acceptance_criteria": ["ac3"],
            "shared_contract": "api",
        },
        {
            "id": "inferred-writer",
            "description": "omitted flag on hotspot",
            "footprint": ["src/registry.py"],
            "acceptance_criteria": ["ac4"],
            "shared_contract": "api",
        },
        {
            "id": "explicit-writer",
            "description": "explicit true",
            "footprint": ["src/plain.py"],
            "acceptance_criteria": ["ac5"],
            "shared_contract": "api",
            "writes_shared_contract": True,
        },
    ]
    new_plan = ReplanPlan(
        title="same",
        parent_issue_number=693,
        parent_issue_source="adopted",
        subtasks=tuple(parse_subtask(item) for item in proposed_raw),
    )
    report = build_impact_report(new_plan, snap, old_plan=snap.old_plan)
    assert report.applicable is True
    by_id = {item.new_id: item for item in report.items}
    assert by_id["done-reader"].classification is ImpactClassification.KEEP
    assert by_id["queued-reader"].classification is ImpactClassification.KEEP
    assert by_id["consumer"].classification is ImpactClassification.KEEP
    assert by_id["consumer"].propagated_from_ids == ()
    assert by_id["inferred-writer"].classification is ImpactClassification.KEEP
    assert by_id["explicit-writer"].classification is ImpactClassification.KEEP


def test_reconstructed_old_subtask_rejects_non_bool_writes_shared_contract() -> None:
    body = (
        "## Acceptance Criteria\n- [ ] req\n\n"
        "<!-- orchestune:decomposition-plan -->\n```yaml\n"
        "parent_issue_number: 693\n"
        "subtasks:\n"
        "- id: bad-flag\n"
        "  acceptance_criteria: [ac1]\n"
        "  writes_shared_contract: 'false'\n"
        "  issue_number: 10\n"
        "```\n"
    )
    child_10 = _issue(10, "## Footprint\n```yaml\nsubtask_id: bad-flag\n```\n")
    snap = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, body), [child_10], [], []),
        693,
        before_parent_body=body,
        claim_reader=_StaticClaimReader(()),
    )
    assert snap.old_plan is None
    assert snap.impact_evidence is not None
    assert (
        snap.impact_evidence.old_plan_missing_reason
        == "invalid_writes_shared_contract:bad-flag"
    )
    assert "invalid_writes_shared_contract:bad-flag" in snap.conflicts


def test_reconstructed_overview_placeholder_normalizes_to_empty() -> None:
    # Regression for PR #2595 Round 3 P2: rendered empty overview
    # placeholder must not invent an overview change.
    body = (
        "## Acceptance Criteria\n- [ ] req\n\n"
        "<!-- orchestune:decomposition-plan -->\n```yaml\n"
        "parent_issue_number: 693\n"
        "subtasks:\n- id: a\n  overview: 特になし\n"
        "  acceptance_criteria: [r]\n  issue_number: 10\n```\n"
    )
    child = _issue(10, "## Footprint\n```yaml\nsubtask_id: a\n```\n")
    snap = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, body), [child], [], []),
        693,
        before_parent_body=body,
        claim_reader=_StaticClaimReader(()),
    )
    assert snap.old_plan is not None
    assert snap.old_plan.subtasks[0].overview == ""


def test_reconstructed_depends_on_mismatch_fails_closed() -> None:
    # Regression for PR #2595 Round 3 P2: manifest vs child-body
    # depends_on disagreement must not be silently hidden.
    body = (
        "## Acceptance Criteria\n- [ ] req\n\n"
        "<!-- orchestune:decomposition-plan -->\n```yaml\n"
        "parent_issue_number: 693\n"
        "subtasks:\n"
        "- id: a\n  acceptance_criteria: [r]\n  issue_number: 10\n"
        "- id: b\n  depends_on: [a]\n  acceptance_criteria: [r]\n"
        "  issue_number: 11\n```\n"
    )
    child_a = _issue(10, "## Footprint\n```yaml\nsubtask_id: a\n```\n")
    child_b = _issue(11, "## Footprint\n```yaml\nsubtask_id: b\ndepends_on: [c]\n```\n")
    snap = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, body), [child_a, child_b], [], []),
        693,
        before_parent_body=body,
        claim_reader=_StaticClaimReader(()),
    )
    assert snap.old_plan is None
    assert snap.impact_evidence is not None
    assert snap.impact_evidence.old_plan_missing_reason is not None
    assert "depends_on" in snap.impact_evidence.old_plan_missing_reason


def test_closed_unmerged_pr_reaches_impact_evidence() -> None:
    # Regression for PR #2595 Round 3 P2: closed unmerged PRs must be
    # collected so completeness/footprint checks apply to them.
    body = (
        "## Acceptance Criteria\n- [ ] req\n\n"
        "<!-- orchestune:decomposition-plan -->\n```yaml\n"
        "parent_issue_number: 693\n"
        "subtasks:\n- id: a\n  footprint: [src/a.py]\n"
        "  acceptance_criteria: [r]\n  issue_number: 10\n```\n"
    )
    child = _issue(10, "## Footprint\n```yaml\nsubtask_id: a\n```\n")
    forge = EvidenceFakeForge(_issue(693, body), [child], [], [])
    forge.closed_prs = [  # type: ignore[attr-defined]
        PrRecord(
            99,
            "task/issue-10-a",
            ("src/elsewhere.py",),
            state="CLOSED",
            closes_issue_numbers=(10,),
        )
    ]
    snap = collect_replan_snapshot(
        forge,
        693,
        before_parent_body=body,
        claim_reader=_StaticClaimReader(()),
    )
    assert snap.impact_evidence is not None
    assert [pr.pr_number for pr in snap.impact_evidence.prs or ()] == [99]
    report = build_impact_report(
        ReplanPlan(
            title="remove-a",
            parent_issue_number=693,
            parent_issue_source="adopted",
            subtasks=(),
        ),
        snap,
        old_plan=snap.old_plan,
    )
    assert report.items[0].classification is ImpactClassification.NEEDS_REVIEW
    assert report.items[0].reason_code == "pr_changed_files_outside_footprint"


def test_closed_pr_with_100_files_is_incomplete_observation() -> None:
    # Regression for PR #2595 Round 4 P2: forge paginates files only for
    # open PRs, so a closed PR returning 100 paths may be truncated.
    body = (
        "## Acceptance Criteria\n- [ ] req\n\n"
        "<!-- orchestune:decomposition-plan -->\n```yaml\n"
        "parent_issue_number: 693\n"
        "subtasks:\n- id: a\n  footprint: [src/a.py]\n"
        "  acceptance_criteria: [r]\n  issue_number: 10\n```\n"
    )
    child = _issue(10, "## Footprint\n```yaml\nsubtask_id: a\n```\n")
    forge = EvidenceFakeForge(_issue(693, body), [child], [], [])
    forge.closed_prs = [  # type: ignore[attr-defined]
        PrRecord(
            99,
            "task/issue-10-a",
            tuple(f"src/f{i}.py" for i in range(100)),
            state="CLOSED",
            closes_issue_numbers=(10,),
        )
    ]
    snap = collect_replan_snapshot(
        forge,
        693,
        before_parent_body=body,
        claim_reader=_StaticClaimReader(()),
    )
    assert snap.impact_evidence is not None
    assert snap.impact_evidence.prs is not None
    assert snap.impact_evidence.prs[0].complete is False


class _LimitAwareFakeForge(EvidenceFakeForge):
    """Respects `limit` like GitHubForge.list_prs (default 1000)."""

    def __init__(
        self,
        parent: IssueRecord,
        children: list[IssueRecord],
        open_prs: list[PrRecord],
        merged_prs: list[PrRecord],
        closed_prs: list[PrRecord] | None = None,
    ) -> None:
        super().__init__(parent, children, open_prs, merged_prs)
        self.closed_prs = list(closed_prs or [])

    def list_prs(self, state: str = "open", **kwargs: object) -> list[PrRecord]:
        raw_limit = kwargs.get("limit", 1000)
        limit = raw_limit if isinstance(raw_limit, int) else 1000
        return super().list_prs(state=state, **kwargs)[:limit]


def _unrelated_prs(count: int, state: str, start: int = 1000) -> list[PrRecord]:
    return [
        PrRecord(
            number=start + i,
            head_ref=f"task/issue-{9000 + i}-other",
            changed_files=("other.py",),
            closes_issue_numbers=(9000 + i,),
            state=state.upper(),
            head_sha=f"sha-{start + i}",
        )
        for i in range(count)
    ]


def _simple_parent_and_child(
    parent_extra: str = "", child_extra: str = ""
) -> tuple[str, IssueRecord]:
    body = (
        "## Acceptance Criteria\n- [ ] req\n\n"
        "<!-- orchestune:decomposition-plan -->\n```yaml\n"
        "parent_issue_number: 693\n"
        "subtasks:\n"
        "- id: a\n"
        "  footprint: [src/a.py]\n"
        "  acceptance_criteria: [r]\n"
        f"{parent_extra}"
        "  issue_number: 10\n"
        "```\n"
    )
    child = _issue(10, f"## Footprint\n```yaml\nsubtask_id: a\n{child_extra}```\n")
    return body, child


def test_normal_snapshot_merged_pr_limit_fails_closed() -> None:
    from orchestune.replan.snapshot import REPLAN_PR_LIST_LIMIT

    body, child = _simple_parent_and_child()
    forge = _LimitAwareFakeForge(
        _issue(693, body),
        [child],
        [],
        _unrelated_prs(REPLAN_PR_LIST_LIMIT, "merged"),
    )
    snap = collect_replan_snapshot(forge, 693)
    assert f"pr_list_limit_reached:merged:{REPLAN_PR_LIST_LIMIT}" in snap.conflicts


@pytest.mark.parametrize("state", ["open", "merged", "closed"])
def test_impact_snapshot_pr_list_limit_propagates_to_blockers(state: str) -> None:
    from orchestune.replan.snapshot import REPLAN_PR_LIST_LIMIT

    body, child = _simple_parent_and_child()
    prs = _unrelated_prs(REPLAN_PR_LIST_LIMIT, state)
    forge = _LimitAwareFakeForge(
        _issue(693, body),
        [child],
        prs if state == "open" else [],
        prs if state == "merged" else [],
        prs if state == "closed" else [],
    )
    snap = collect_replan_snapshot(
        forge, 693, before_parent_body=body, claim_reader=_StaticClaimReader(())
    )
    expected = f"pr_list_limit_reached:{state}:{REPLAN_PR_LIST_LIMIT}"
    assert expected in snap.conflicts
    assert snap.impact_evidence is not None
    assert expected in snap.impact_evidence.observation_errors
    report = build_impact_report(
        ReplanPlan("same", 693, "adopted", ()), snap, old_plan=snap.old_plan
    )
    assert report.applicable is False
    assert any(expected in reason for reason in report.blocking_reasons)


def test_closed_pr_duplicate_still_reports_limit_before_dedup() -> None:
    from orchestune.replan.snapshot import REPLAN_PR_LIST_LIMIT

    body, child = _simple_parent_and_child()
    shared = _unrelated_prs(REPLAN_PR_LIST_LIMIT - 1, "merged")
    target = PrRecord(
        number=50,
        head_ref="task/issue-10-a",
        changed_files=("src/a.py",),
        closes_issue_numbers=(10,),
        state="MERGED",
    )
    closed_prs = [target, *shared]
    forge = _LimitAwareFakeForge(_issue(693, body), [child], [], [target], closed_prs)
    snap = collect_replan_snapshot(
        forge, 693, before_parent_body=body, claim_reader=_StaticClaimReader(())
    )
    assert f"pr_list_limit_reached:closed:{REPLAN_PR_LIST_LIMIT}" in snap.conflicts


def test_pr_past_1000_is_collected_for_merged_and_closed() -> None:
    body, child = _simple_parent_and_child()
    target_merged = PrRecord(
        50, "task/issue-10-a", ("src/a.py",), state="MERGED", closes_issue_numbers=(10,)
    )
    target_closed = PrRecord(
        51,
        "task/issue-10-a",
        ("src/elsewhere.py",),
        state="CLOSED",
        closes_issue_numbers=(10,),
    )
    forge = _LimitAwareFakeForge(
        _issue(693, body),
        [child],
        [],
        [*_unrelated_prs(1000, "merged", 1000), target_merged],
        [*_unrelated_prs(1000, "closed", 3000), target_closed],
    )
    snap = collect_replan_snapshot(
        forge, 693, before_parent_body=body, claim_reader=_StaticClaimReader(())
    )
    assert 10 in snap.merged_closing_issue_numbers
    assert snap.impact_evidence is not None
    assert {pr.pr_number for pr in snap.impact_evidence.prs or ()} == {50, 51}
    assert snap.conflicts == ()


def test_pr_list_one_below_limit_has_no_limit_conflict() -> None:
    from orchestune.replan.snapshot import REPLAN_PR_LIST_LIMIT

    body, child = _simple_parent_and_child()
    count = REPLAN_PR_LIST_LIMIT - 1
    forge = _LimitAwareFakeForge(
        _issue(693, body),
        [child],
        _unrelated_prs(count, "open", 1000),
        _unrelated_prs(count, "merged", 4000),
        _unrelated_prs(count, "closed", 7000),
    )
    snap = collect_replan_snapshot(
        forge, 693, before_parent_body=body, claim_reader=_StaticClaimReader(())
    )
    assert not any(c.startswith("pr_list_limit_reached:") for c in snap.conflicts)


def test_pr_list_exceeding_limit_fails_closed() -> None:
    from orchestune.replan.snapshot import REPLAN_PR_LIST_LIMIT

    body, child = _simple_parent_and_child()
    forge = EvidenceFakeForge(
        _issue(693, body),
        [child],
        [],
        _unrelated_prs(REPLAN_PR_LIST_LIMIT + 1, "merged"),
    )
    snap = collect_replan_snapshot(forge, 693)
    assert f"pr_list_limit_reached:merged:{REPLAN_PR_LIST_LIMIT}" in snap.conflicts


def test_lightweight_and_detailed_merged_limit_independently_fail_closed() -> None:
    from orchestune.replan.snapshot import REPLAN_PR_LIST_LIMIT

    body, child = _simple_parent_and_child()
    full_merged = _unrelated_prs(REPLAN_PR_LIST_LIMIT, "merged")

    class _SplitMergedForge(EvidenceFakeForge):
        def __init__(self, light_full: bool) -> None:
            super().__init__(_issue(693, body), [child], [], [])
            self.light_full = light_full

        def list_prs(self, state: str = "open", **kwargs: object) -> list[PrRecord]:
            if state != "merged":
                return []
            is_detailed = bool(kwargs.get("include_files"))
            return full_merged if (is_detailed != self.light_full) else []

    for light_full in (True, False):
        snap = collect_replan_snapshot(
            _SplitMergedForge(light_full),
            693,
            before_parent_body=body,
            claim_reader=_StaticClaimReader(()),
        )
        assert f"pr_list_limit_reached:merged:{REPLAN_PR_LIST_LIMIT}" in snap.conflicts


@pytest.mark.parametrize(
    ("parent_extra", "child_extra", "expected_reason"),
    [
        (
            "  writes_shared_contract: false\n",
            "writes_shared_contract: true\n",
            "writes_shared_contract_mismatch:a",
        ),
        (
            "  writes_shared_contract: true\n",
            "writes_shared_contract: false\n",
            "writes_shared_contract_mismatch:a",
        ),
        (
            "  shared_contract: api\n",
            "shared_contract: db\n",
            "shared_contract_mismatch:a",
        ),
        (
            "  execution_profile: fast\n",
            "execution_profile: slow\n",
            "execution_profile_mismatch:a",
        ),
        (
            "  execution_profile: null\n",
            "execution_profile: fast\n",
            "execution_profile_mismatch:a",
        ),
        (
            "  writes_shared_contract: true\n",
            "writes_shared_contract: 'false'\n",
            "invalid_writes_shared_contract:a",
        ),
        (
            "  writes_shared_contract: false\n",
            "writes_shared_contract: 0\n",
            "invalid_writes_shared_contract:a",
        ),
        (
            "  writes_shared_contract: false\n",
            "writes_shared_contract: 1\n",
            "invalid_writes_shared_contract:a",
        ),
        (
            "  writes_shared_contract: false\n",
            "writes_shared_contract: null\n",
            "invalid_writes_shared_contract:a",
        ),
        (
            "  shared_contract: api\n",
            "shared_contract: 123\n",
            "invalid_shared_contract:a",
        ),
        (
            "  execution_profile: fast\n",
            "execution_profile: [a]\n",
            "invalid_execution_profile:a",
        ),
    ],
)
def test_reconstructed_shared_metadata_conflicts_fail_closed(
    parent_extra: str, child_extra: str, expected_reason: str
) -> None:
    body, child = _simple_parent_and_child(parent_extra, child_extra)
    snap = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, body), [child], [], []),
        693,
        before_parent_body=body,
        claim_reader=_StaticClaimReader(()),
    )
    assert snap.old_plan is None
    assert snap.impact_evidence is not None
    assert snap.impact_evidence.old_plan_missing_reason == expected_reason
    assert expected_reason in snap.conflicts
    assert expected_reason in snap.impact_evidence.observation_errors
    report = build_impact_report(
        ReplanPlan("same", 693, "adopted", ()), snap, old_plan=snap.old_plan
    )
    assert report.applicable is False
    assert any(expected_reason in reason for reason in report.blocking_reasons)


def test_reconstructed_shared_metadata_preserves_child_only_and_explicitness() -> None:
    body, child = _simple_parent_and_child(
        "", "writes_shared_contract: true\nshared_contract: api\n"
    )
    snap = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, body), [child], [], []),
        693,
        before_parent_body=body,
        claim_reader=_StaticClaimReader(()),
    )
    assert snap.old_plan is not None
    task = snap.old_plan.subtasks[0]
    assert task.writes_shared_contract is True
    assert task.writes_shared_contract_explicit is True
    assert task.shared_contract == "api"

    body2, child2 = _simple_parent_and_child("", "writes_shared_contract: false\n")
    snap2 = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, body2), [child2], [], []),
        693,
        before_parent_body=body2,
        claim_reader=_StaticClaimReader(()),
    )
    assert snap2.old_plan is not None
    task2 = snap2.old_plan.subtasks[0]
    assert task2.writes_shared_contract is False
    assert task2.writes_shared_contract_explicit is False


def test_reconstructed_shared_metadata_canonical_template_checks(
    tmp_path: Path,
) -> None:
    from orchestune.provisioning.rendering import (
        build_subtask_issue_body,
        subtask_issue_title,
    )

    tpl = (
        "# {{overview}}\n\n"
        "## Proposed\n{{proposed_changes}}\n\n"
        "## Acceptance\n{{acceptance_criteria}}\n\n"
        "## Verification\n{{verification_plan}}\n\n"
        "## Footprint\n```yaml\n"
        "subtask_id: {{subtask_id}}\n"
        "footprint: {{footprint}}\n"
        "symbols: {{symbols}}\n"
        "depends_on: {{depends_on}}\n"
        "shared_contract: {{shared_contract}}\n"
        "writes_shared_contract: {{writes_shared_contract}}\n"
        "parent_issue_number: {{parent_issue_number}}\n"
        "execution_profile: {{execution_profile}}\n"
        "```\n"
    )
    task = parse_subtask(
        {
            "id": "a",
            "description": "d",
            "footprint": ["src/a.py"],
            "acceptance_criteria": ["r"],
            "shared_contract": "api",
            "writes_shared_contract": False,
        }
    )
    child_body = build_subtask_issue_body(
        task, tpl, Path(str(tmp_path)), parent_issue_number=693
    )
    child = IssueRecord(
        10,
        subtask_issue_title(task),
        child_body,
        ("status:queued",),
        "2026-01-01",
        "OPEN",
    )
    # MD-13 via canonical template: parent unspecified, child false -> explicit=False
    body_unspec, _ = _simple_parent_and_child("  shared_contract: api\n", "")
    snap_unspec = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, body_unspec), [child], [], []),
        693,
        before_parent_body=body_unspec,
        claim_reader=_StaticClaimReader(()),
        subtask_template=tpl,
    )
    assert snap_unspec.old_plan is not None
    assert snap_unspec.old_plan.subtasks[0].writes_shared_contract is False
    assert snap_unspec.old_plan.subtasks[0].writes_shared_contract_explicit is False

    # MD-01 via canonical template: parent false vs child true -> mismatch
    task_true = parse_subtask(
        {
            "id": "a",
            "description": "d",
            "footprint": ["src/a.py"],
            "acceptance_criteria": ["r"],
            "shared_contract": "api",
            "writes_shared_contract": True,
        }
    )
    child_true = IssueRecord(
        10,
        subtask_issue_title(task_true),
        build_subtask_issue_body(
            task_true, tpl, Path(str(tmp_path)), parent_issue_number=693
        ),
        ("status:queued",),
        "2026-01-01",
        "OPEN",
    )
    body_false, _ = _simple_parent_and_child(
        "  shared_contract: api\n  writes_shared_contract: false\n", ""
    )
    snap_mm = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, body_false), [child_true], [], []),
        693,
        before_parent_body=body_false,
        claim_reader=_StaticClaimReader(()),
        subtask_template=tpl,
    )
    assert snap_mm.old_plan is None
    assert snap_mm.impact_evidence is not None
    assert (
        snap_mm.impact_evidence.old_plan_missing_reason
        == "writes_shared_contract_mismatch:a"
    )


def test_adopted_child_yml_fence_extracts_raw_shared_metadata() -> None:
    from orchestune.provisioning.adoption import format_adopted_subtask_marker

    body, _ = _simple_parent_and_child()
    marker = format_adopted_subtask_marker(
        subtask_id="a",
        parent_issue_number=693,
        adopted_at="2026-01-01T00:00:00Z",
    )
    adopted_body = (
        "## Overview\nAdopted task\n\n"
        "## Footprint\n```yml\n"
        "subtask_id: a\n"
        "footprint: [src/a.py]\n"
        "symbols: []\n"
        "depends_on: []\n"
        "execution_profile: fast\n"
        "```\n"
        f"{marker}\n"
    )
    child = _issue(10, adopted_body)
    snap = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, body), [child], [], []),
        693,
        before_parent_body=body,
        claim_reader=_StaticClaimReader(()),
    )
    assert snap.old_plan is not None
    assert snap.old_plan.subtasks[0].execution_profile == "fast"

    mismatch_parent, _ = _simple_parent_and_child("  execution_profile: slow\n")
    snap_mm = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, mismatch_parent), [child], [], []),
        693,
        before_parent_body=mismatch_parent,
        claim_reader=_StaticClaimReader(()),
    )
    assert snap_mm.old_plan is None
    assert snap_mm.impact_evidence is not None
    assert (
        snap_mm.impact_evidence.old_plan_missing_reason
        == "execution_profile_mismatch:a"
    )
