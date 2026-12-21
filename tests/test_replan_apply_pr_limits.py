"""PR list limit tests for replan apply retire re-checks."""

from __future__ import annotations

from pathlib import Path

import pytest

from orchestune.models import PrRecord
from orchestune.replan.apply import ReplanMidFlightDriftError, apply_replan
from orchestune.replan.snapshot import REPLAN_PR_LIST_LIMIT
from tests.test_replan_apply import (
    StaticClaimReader,
    _impact_token,
    _setup_impact_case,
)


def _dummy_prs(count: int, state: str, start: int = 5000) -> list[PrRecord]:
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


@pytest.mark.parametrize("limit_state", ["merged", "open"])
def test_impact_apply_aborts_retire_when_pr_list_limit_reached_mid_flight(
    tmp_path: Path, limit_state: str
) -> None:
    from orchestune.replan.snapshot import REPLAN_PR_LIST_LIMIT

    forge, plan_path, before_path, template = _setup_impact_case(tmp_path)
    reader = StaticClaimReader()
    token = _impact_token(forge, plan_path, before_path, template, reader)
    orig_list_prs = forge.list_prs
    calls = 0

    def flaky_list_prs(state: str = "open", **kwargs: object) -> list[PrRecord]:
        nonlocal calls
        calls += 1
        # Initial snapshot re-collection runs 4 list_prs calls; trip on retire re-check.
        if calls > 4 and state == limit_state:
            return _dummy_prs(REPLAN_PR_LIST_LIMIT, state)
        return orig_list_prs(state=state, **kwargs)

    forge.list_prs = flaky_list_prs  # type: ignore[method-assign]
    with pytest.raises(ReplanMidFlightDriftError, match="pr_list_limit_reached"):
        apply_replan(
            plan_path,
            token,
            forge=forge,
            template_path=template,
            repo_root=tmp_path,
            before_parent_path=before_path,
            claim_reader=reader,
        )
    assert forge.issues[12]["state"].upper() == "OPEN"


def test_impact_apply_rejects_initial_pr_limit_with_zero_writes(
    tmp_path: Path,
) -> None:
    forge, plan_path, before_path, template = _setup_impact_case(tmp_path)
    reader = StaticClaimReader()
    token = _impact_token(forge, plan_path, before_path, template, reader)
    forge.prs.extend(_dummy_prs(REPLAN_PR_LIST_LIMIT, "merged"))
    with pytest.raises(ValueError, match="pr_list_limit_reached|preview|conflict"):
        apply_replan(
            plan_path,
            token,
            forge=forge,
            template_path=template,
            repo_root=tmp_path,
            before_parent_path=before_path,
            claim_reader=reader,
        )
    assert len(forge.mutations) == 0


def test_impact_apply_rejects_merged_pr_past_1000_during_retire_recheck(
    tmp_path: Path,
) -> None:
    forge, plan_path, before_path, template = _setup_impact_case(tmp_path)
    reader = StaticClaimReader()
    token = _impact_token(forge, plan_path, before_path, template, reader)
    orig_list_prs = forge.list_prs
    calls = 0

    def delayed_merged(state: str = "open", **kwargs: object) -> list[PrRecord]:
        nonlocal calls
        calls += 1
        if calls > 4 and state == "merged":
            target = PrRecord(
                8888,
                "task/issue-12-ret-d",
                ("orchestune/ret-d.py",),
                closes_issue_numbers=(12,),
                state="MERGED",
            )
            return [*_dummy_prs(1000, "merged"), target]
        return orig_list_prs(state=state, **kwargs)

    forge.list_prs = delayed_merged  # type: ignore[method-assign]
    with pytest.raises(ReplanMidFlightDriftError, match="merged PR detected for #12"):
        apply_replan(
            plan_path,
            token,
            forge=forge,
            template_path=template,
            repo_root=tmp_path,
            before_parent_path=before_path,
            claim_reader=reader,
        )
    assert forge.issues[12]["state"].upper() == "OPEN"
