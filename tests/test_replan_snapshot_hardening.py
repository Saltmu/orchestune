"""PR list limit and shared-metadata reconciliation tests for replan snapshots."""

from __future__ import annotations

from pathlib import Path

import pytest

from orchestune.dag.parsing import parse_subtask
from orchestune.models import IssueRecord, PrRecord
from orchestune.replan.impact import build_impact_report
from orchestune.replan.models import ReplanPlan
from orchestune.replan.snapshot import REPLAN_PR_LIST_LIMIT, collect_replan_snapshot
from tests.test_replan_snapshot import EvidenceFakeForge, _issue, _StaticClaimReader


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
