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


_CANONICAL_TEMPLATE = (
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


def _adopted_child_body(
    *,
    subtask_id: str = "a",
    parent_issue_number: int = 693,
    fence: str = "yml",
    footprint: str = "[src/a.py]",
    depends_on: str = "[]",
    extra_fp: str = "",
    prose_prefix: str = "## Overview\nAdopted task\n\n",
    marker_override: str | None = None,
) -> str:
    from orchestune.provisioning.adoption import format_adopted_subtask_marker

    marker = (
        marker_override
        if marker_override is not None
        else format_adopted_subtask_marker(
            subtask_id=subtask_id,
            parent_issue_number=parent_issue_number,
            adopted_at="2026-01-01T00:00:00Z",
        )
    )
    return (
        f"{prose_prefix}"
        f"## Footprint\n```{fence}\n"
        f"subtask_id: {subtask_id}\n"
        f"parent_issue_number: {parent_issue_number}\n"
        f"footprint: {footprint}\n"
        "symbols: []\n"
        f"depends_on: {depends_on}\n"
        f"{extra_fp}"
        "```\n"
        f"{marker}\n"
    )


def _derived_child_record(
    tmp_path: Path,
    *,
    issue_number: int = 11,
    subtask_id: str = "b",
    parent_issue_number: int = 693,
    depends_on: list[str] | None = None,
) -> IssueRecord:
    from orchestune.provisioning.rendering import (
        build_subtask_issue_body,
        subtask_issue_title,
    )

    task = parse_subtask(
        {
            "id": subtask_id,
            "description": "derived task",
            "footprint": [f"src/{subtask_id}.py"],
            "acceptance_criteria": ["r"],
            "depends_on": depends_on or [],
        }
    )
    body = build_subtask_issue_body(
        task,
        _CANONICAL_TEMPLATE,
        Path(str(tmp_path)),
        parent_issue_number=parent_issue_number,
    )
    return IssueRecord(
        issue_number,
        subtask_issue_title(task),
        body,
        ("status:queued",),
        "2026-01-01",
        "OPEN",
    )


def _parent_body_with_entries(entries_yaml: str, *, parent_number: int = 693) -> str:
    return (
        "## Acceptance Criteria\n- [ ] req\n\n"
        "<!-- orchestune:decomposition-plan -->\n```yaml\n"
        f"parent_issue_number: {parent_number}\n"
        "subtasks:\n"
        f"{entries_yaml}"
        "```\n"
    )


def _assert_impact_blocked(
    snap: object, parent_body: str, expected_reason: str
) -> None:
    from orchestune.replan.snapshot import ReplanSnapshot

    assert isinstance(snap, ReplanSnapshot)
    assert snap.old_plan is None
    assert snap.impact_evidence is not None
    assert snap.impact_evidence.old_plan_missing_reason == expected_reason
    assert expected_reason in snap.conflicts
    report = build_impact_report(
        ReplanPlan("p", 693, None, ()), snap, old_plan=snap.old_plan
    )
    assert report.applicable is False
    assert any(expected_reason in r for r in report.blocking_reasons)


@pytest.mark.parametrize("use_template", [False, True])
def test_adopted_child_yml_fence_extracts_raw_shared_metadata(
    use_template: bool,
) -> None:
    body, _ = _simple_parent_and_child("  issue_source: adopted\n")
    child = _issue(10, _adopted_child_body(extra_fp="execution_profile: fast\n"))
    template = _CANONICAL_TEMPLATE if use_template else None
    snap = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, body), [child], [], []),
        693,
        before_parent_body=body,
        claim_reader=_StaticClaimReader(()),
        subtask_template=template,
    )
    assert snap.old_plan is not None
    assert snap.old_plan.subtasks[0].execution_profile == "fast"
    assert snap.old_plan.subtasks[0].issue_source == "adopted"

    mismatch_parent, _ = _simple_parent_and_child(
        "  issue_source: adopted\n  execution_profile: slow\n"
    )
    snap_mm = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, mismatch_parent), [child], [], []),
        693,
        before_parent_body=mismatch_parent,
        claim_reader=_StaticClaimReader(()),
        subtask_template=template,
    )
    _assert_impact_blocked(snap_mm, mismatch_parent, "execution_profile_mismatch:a")


def test_mixed_plan_with_template_restores_derived_and_adopted(tmp_path: Path) -> None:
    parent_body = _parent_body_with_entries(
        "- id: a\n"
        "  issue_source: adopted\n"
        "  footprint: [src/a.py]\n"
        "  issue_number: 10\n"
        "- id: b\n"
        "  issue_source: derived\n"
        "  footprint: [src/b.py]\n"
        "  depends_on: [a]\n"
        "  issue_number: 11\n"
    )
    adopted = _issue(10, _adopted_child_body(subtask_id="a", parent_issue_number=693))
    derived = _derived_child_record(
        tmp_path, issue_number=11, subtask_id="b", depends_on=["a"]
    )
    snap = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, parent_body), [adopted, derived], [], []),
        693,
        before_parent_body=parent_body,
        claim_reader=_StaticClaimReader(()),
        subtask_template=_CANONICAL_TEMPLATE,
    )
    assert snap.old_plan is not None
    by_id = {t.id: t for t in snap.old_plan.subtasks}
    assert by_id["a"].issue_source == "adopted"
    assert by_id["b"].issue_source == "derived"
    assert by_id["b"].depends_on == ("a",)


def test_adopted_only_with_template_and_no_parent_ac_succeeds() -> None:
    parent_body = _parent_body_with_entries(
        "- id: a\n"
        "  issue_source: adopted\n"
        "  footprint: [src/a.py]\n"
        "  issue_number: 10\n"
    )
    child = _issue(10, _adopted_child_body(prose_prefix="Freeform notes\n\n"))
    snap = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, parent_body), [child], [], []),
        693,
        before_parent_body=parent_body,
        claim_reader=_StaticClaimReader(()),
        subtask_template=_CANONICAL_TEMPLATE,
    )
    assert snap.old_plan is not None
    assert snap.old_plan.subtasks[0].issue_source == "adopted"


@pytest.mark.parametrize(
    "source_line", ["  issue_source: derived\n", "", "  issue_source: null\n"]
)
def test_derived_source_explicit_missing_or_null_uses_derived_parser(
    tmp_path: Path, source_line: str
) -> None:
    parent_body = _parent_body_with_entries(
        "- id: b\n" f"{source_line}" "  footprint: [src/b.py]\n" "  issue_number: 11\n"
    )
    derived = _derived_child_record(tmp_path, issue_number=11, subtask_id="b")
    snap = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, parent_body), [derived], [], []),
        693,
        before_parent_body=parent_body,
        claim_reader=_StaticClaimReader(()),
        subtask_template=_CANONICAL_TEMPLATE,
    )
    assert snap.old_plan is not None
    assert snap.old_plan.subtasks[0].issue_source == "derived"


def test_derived_without_template_and_without_ac_fails_closed() -> None:
    parent_body = _parent_body_with_entries(
        "- id: a\n" "  footprint: [src/a.py]\n" "  issue_number: 10\n"
    )
    child = _issue(10, "## Footprint\n```yaml\nsubtask_id: a\n```\n")
    snap = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, parent_body), [child], [], []),
        693,
        before_parent_body=parent_body,
        claim_reader=_StaticClaimReader(()),
    )
    _assert_impact_blocked(snap, parent_body, "subtask_body_parse_failed:10")


@pytest.mark.parametrize("use_template", [False, True])
def test_adopted_without_marker_rejected_even_with_parent_ac(
    use_template: bool,
) -> None:
    parent_body, _ = _simple_parent_and_child("  issue_source: adopted\n")
    child = _issue(
        10, "## Footprint\n```yaml\nsubtask_id: a\nparent_issue_number: 693\n```\n"
    )
    snap = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, parent_body), [child], [], []),
        693,
        before_parent_body=parent_body,
        claim_reader=_StaticClaimReader(()),
        subtask_template=_CANONICAL_TEMPLATE if use_template else None,
    )
    _assert_impact_blocked(snap, parent_body, "issue_source_marker_mismatch:10")


@pytest.mark.parametrize("use_template", [False, True])
@pytest.mark.parametrize("source_line", ["  issue_source: derived\n", ""])
def test_derived_with_adopted_marker_rejected_even_with_parent_ac(
    use_template: bool, source_line: str
) -> None:
    parent_body, _ = _simple_parent_and_child(source_line)
    child = _issue(10, _adopted_child_body())
    snap = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, parent_body), [child], [], []),
        693,
        before_parent_body=parent_body,
        claim_reader=_StaticClaimReader(()),
        subtask_template=_CANONICAL_TEMPLATE if use_template else None,
    )
    _assert_impact_blocked(snap, parent_body, "issue_source_marker_mismatch:10")


@pytest.mark.parametrize("bad_source", ['"unknown"', '""', "123", "[]", "{}"])
def test_invalid_issue_source_rejected_even_with_parent_ac(bad_source: str) -> None:
    parent_body, child = _simple_parent_and_child(f"  issue_source: {bad_source}\n")
    snap = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, parent_body), [child], [], []),
        693,
        before_parent_body=parent_body,
        claim_reader=_StaticClaimReader(()),
    )
    _assert_impact_blocked(snap, parent_body, "invalid_issue_source:a")


@pytest.mark.parametrize("use_template", [False, True])
def test_adopted_duplicate_or_corrupt_marker_rejected_with_parent_ac(
    use_template: bool,
) -> None:
    from orchestune.provisioning.adoption import format_adopted_subtask_marker

    parent_body, _ = _simple_parent_and_child("  issue_source: adopted\n")
    valid_marker = format_adopted_subtask_marker(
        subtask_id="a", parent_issue_number=693, adopted_at="2026-01-01T00:00:00Z"
    )
    for bad_marker in (
        f"{valid_marker}\n{valid_marker}",
        "<!-- orchestune:adopted-subtask-v1 {not-json} -->",
    ):
        child = _issue(10, _adopted_child_body(marker_override=bad_marker))
        snap = collect_replan_snapshot(
            EvidenceFakeForge(_issue(693, parent_body), [child], [], []),
            693,
            before_parent_body=parent_body,
            claim_reader=_StaticClaimReader(()),
            subtask_template=_CANONICAL_TEMPLATE if use_template else None,
        )
        _assert_impact_blocked(snap, parent_body, "subtask_body_parse_failed:10")


@pytest.mark.parametrize("use_template", [False, True])
def test_adopted_marker_footprint_mismatch_rejected_with_parent_ac(
    use_template: bool,
) -> None:
    from orchestune.provisioning.adoption import format_adopted_subtask_marker

    parent_body, _ = _simple_parent_and_child("  issue_source: adopted\n")
    for marker_sid, marker_parent in (("other", 693), ("a", 999)):
        bad_marker = format_adopted_subtask_marker(
            subtask_id=marker_sid,
            parent_issue_number=marker_parent,
            adopted_at="2026-01-01T00:00:00Z",
        )
        child = _issue(10, _adopted_child_body(marker_override=bad_marker))
        snap = collect_replan_snapshot(
            EvidenceFakeForge(_issue(693, parent_body), [child], [], []),
            693,
            before_parent_body=parent_body,
            claim_reader=_StaticClaimReader(()),
            subtask_template=_CANONICAL_TEMPLATE if use_template else None,
        )
        _assert_impact_blocked(snap, parent_body, "subtask_body_parse_failed:10")


def test_adopted_identity_mismatch_against_manifest_and_target_parent() -> None:
    parent_body, _ = _simple_parent_and_child("  issue_source: adopted\n")
    wrong_sid = _issue(
        10, _adopted_child_body(subtask_id="other", parent_issue_number=693)
    )
    snap_sid = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, parent_body), [wrong_sid], [], []),
        693,
        before_parent_body=parent_body,
        claim_reader=_StaticClaimReader(()),
        subtask_template=_CANONICAL_TEMPLATE,
    )
    _assert_impact_blocked(snap_sid, parent_body, "adopted_identity_mismatch:10")

    wrong_parent = _issue(
        10, _adopted_child_body(subtask_id="a", parent_issue_number=999)
    )
    snap_parent = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, parent_body), [wrong_parent], [], []),
        693,
        before_parent_body=parent_body,
        claim_reader=_StaticClaimReader(()),
        subtask_template=_CANONICAL_TEMPLATE,
    )
    _assert_impact_blocked(snap_parent, parent_body, "adopted_identity_mismatch:10")


def test_adopted_missing_issue_number_or_missing_child_rejected() -> None:
    no_num_parent = _parent_body_with_entries(
        "- id: a\n  issue_source: adopted\n  footprint: [src/a.py]\n  acceptance_criteria: [r]\n"
    )
    snap_no_num = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, no_num_parent), [], [], []),
        693,
        before_parent_body=no_num_parent,
        claim_reader=_StaticClaimReader(()),
    )
    _assert_impact_blocked(snap_no_num, no_num_parent, "missing_adopted_issue_number:a")

    missing_child_parent, _ = _simple_parent_and_child("  issue_source: adopted\n")
    snap_missing = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, missing_child_parent), [], [], []),
        693,
        before_parent_body=missing_child_parent,
        claim_reader=_StaticClaimReader(()),
    )
    _assert_impact_blocked(snap_missing, missing_child_parent, "missing_old_issue:10")


def test_adopted_malformed_dedicated_footprint_not_rescued_by_other_yaml() -> None:
    from orchestune.provisioning.adoption import format_adopted_subtask_marker

    parent_body, _ = _simple_parent_and_child("  issue_source: adopted\n")
    marker = format_adopted_subtask_marker(
        subtask_id="a", parent_issue_number=693, adopted_at="2026-01-01T00:00:00Z"
    )
    body = (
        "## Decoy\n```yaml\nsubtask_id: a\nparent_issue_number: 693\n"
        "footprint: [src/a.py]\nsymbols: []\ndepends_on: []\n```\n\n"
        "## Real\n```yml\nsubtask_id: a\nsubtask_id: a\n"
        "parent_issue_number: 693\nfootprint: [src/a.py]\n```\n"
        f"{marker}\n"
    )
    child = _issue(10, body)
    snap = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, parent_body), [child], [], []),
        693,
        before_parent_body=parent_body,
        claim_reader=_StaticClaimReader(()),
        subtask_template=_CANONICAL_TEMPLATE,
    )
    _assert_impact_blocked(snap, parent_body, "subtask_body_parse_failed:10")


def test_adopted_shared_metadata_reconciliation_with_template() -> None:
    base_parent, _ = _simple_parent_and_child("  issue_source: adopted\n")
    decoy = (
        "## Decoy\n```yaml\n"
        "subtask_id: a\n"
        "writes_shared_contract: true\n"
        "execution_profile: decoy\n"
        "```\n\n"
    )
    child_true = _issue(
        10,
        _adopted_child_body(
            prose_prefix=decoy,
            extra_fp="writes_shared_contract: true\nexecution_profile: fast\n",
        ),
    )
    snap_true = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, base_parent), [child_true], [], []),
        693,
        before_parent_body=base_parent,
        claim_reader=_StaticClaimReader(()),
        subtask_template=_CANONICAL_TEMPLATE,
    )
    assert snap_true.old_plan is not None
    task = snap_true.old_plan.subtasks[0]
    assert task.writes_shared_contract is True
    assert task.writes_shared_contract_explicit is True
    assert task.execution_profile == "fast"

    child_false = _issue(
        10,
        _adopted_child_body(
            prose_prefix=decoy,
            extra_fp="writes_shared_contract: false\n",
        ),
    )
    snap_false = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, base_parent), [child_false], [], []),
        693,
        before_parent_body=base_parent,
        claim_reader=_StaticClaimReader(()),
        subtask_template=_CANONICAL_TEMPLATE,
    )
    assert snap_false.old_plan is not None
    assert snap_false.old_plan.subtasks[0].writes_shared_contract is False
    assert snap_false.old_plan.subtasks[0].writes_shared_contract_explicit is False

    mismatch_parent, _ = _simple_parent_and_child(
        "  issue_source: adopted\n  writes_shared_contract: false\n"
    )
    snap_mm = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, mismatch_parent), [child_true], [], []),
        693,
        before_parent_body=mismatch_parent,
        claim_reader=_StaticClaimReader(()),
        subtask_template=_CANONICAL_TEMPLATE,
    )
    _assert_impact_blocked(
        snap_mm, mismatch_parent, "writes_shared_contract_mismatch:a"
    )

    child_bad_bool = _issue(
        10,
        _adopted_child_body(extra_fp='writes_shared_contract: "false"\n'),
    )
    snap_bad = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, base_parent), [child_bad_bool], [], []),
        693,
        before_parent_body=base_parent,
        claim_reader=_StaticClaimReader(()),
        subtask_template=_CANONICAL_TEMPLATE,
    )
    _assert_impact_blocked(snap_bad, base_parent, "invalid_writes_shared_contract:a")

    dep_parent, _ = _simple_parent_and_child(
        "  issue_source: adopted\n  depends_on: [x]\n"
    )
    child_dep = _issue(10, _adopted_child_body(depends_on="[y]"))
    snap_dep = collect_replan_snapshot(
        EvidenceFakeForge(_issue(693, dep_parent), [child_dep], [], []),
        693,
        before_parent_body=dep_parent,
        claim_reader=_StaticClaimReader(()),
        subtask_template=_CANONICAL_TEMPLATE,
    )
    _assert_impact_blocked(snap_dep, dep_parent, "depends_on_mismatch:a")
