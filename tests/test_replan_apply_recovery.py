"""Switched recovery regression tests split from test_replan_apply.py."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from orchestune.replan.apply import apply_replan
from tests.test_replan_apply import (
    PARENT,
    StaticClaimReader,
    _impact_token,
    _setup_impact_case,
)


def test_switched_recovery_reapplies_missing_dependency_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Regression for PR #2604 final-review P1: a one-time
    # RelationshipUnavailableError during apply switches the parent plan
    # with degraded=True; the retry must repair the missing blocked-by
    # edges instead of reporting degraded=False with edges still absent.
    from orchestune.forge import RelationshipUnavailableError

    forge, plan_path, before_path, template = _setup_impact_case(tmp_path)
    reader = StaticClaimReader()
    original_set_blocked_by = forge.set_blocked_by
    failures = {"remaining": 1}

    def flaky_set_blocked_by(issue_number: Any, blocking: Any) -> None:
        if failures["remaining"]:
            failures["remaining"] -= 1
            raise RelationshipUnavailableError("simulated one-time failure")
        original_set_blocked_by(issue_number, blocking)

    monkeypatch.setattr(forge, "set_blocked_by", flaky_set_blocked_by)
    first = apply_replan(
        plan_path,
        _impact_token(forge, plan_path, before_path, template, reader),
        forge=forge,
        template_path=template,
        repo_root=tmp_path,
        before_parent_path=before_path,
        claim_reader=reader,
    )
    assert first.degraded is True
    assert forge.blockers.get(100, set()) != {10, 101} or forge.blockers.get(
        101, set()
    ) != {10}

    second = apply_replan(
        plan_path,
        _impact_token(forge, plan_path, before_path, template, reader),
        forge=forge,
        template_path=template,
        repo_root=tmp_path,
        before_parent_path=before_path,
        claim_reader=reader,
    )
    assert second.degraded is False
    assert forge.blockers[100] == {10, 101}
    assert forge.blockers[101] == {10}


def test_switched_recovery_retries_pending_retirement_detachments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Regression for PR #2604 re-review P2: a one-time detachment
    # failure during retirement must be repaired by the switched
    # recovery retry, not left attached with degraded=False.
    from orchestune.forge import RelationshipUnavailableError

    forge, plan_path, before_path, template = _setup_impact_case(tmp_path)
    reader = StaticClaimReader()
    original_remove = forge.remove_sub_issue
    failures = {"remaining": 1}

    def flaky_remove(parent: Any, child: Any) -> None:
        if failures["remaining"]:
            failures["remaining"] -= 1
            raise RelationshipUnavailableError("simulated one-time failure")
        original_remove(parent, child)

    monkeypatch.setattr(forge, "remove_sub_issue", flaky_remove)
    first = apply_replan(
        plan_path,
        _impact_token(forge, plan_path, before_path, template, reader),
        forge=forge,
        template_path=template,
        repo_root=tmp_path,
        before_parent_path=before_path,
        claim_reader=reader,
    )
    assert first.degraded is True
    still_attached = {n for n, p in forge.parents.items() if p == PARENT}
    assert still_attached - {10, 100, 101}

    second = apply_replan(
        plan_path,
        _impact_token(forge, plan_path, before_path, template, reader),
        forge=forge,
        template_path=template,
        repo_root=tmp_path,
        before_parent_path=before_path,
        claim_reader=reader,
    )
    assert second.degraded is False
    assert {n for n, p in forge.parents.items() if p == PARENT} == {10, 100, 101}


def test_recovered_preview_keeps_verified_retirement_noop_decisions(
    tmp_path: Path,
) -> None:
    # Regression for PR #2604 final-review P2: the switched-recovery
    # preview must keep verified retirement no-op decisions, or CLI
    # preview/apply reject the completed plan (exit 6) while the
    # service API accepts it.
    from orchestune.replan.apply import observe_replan_preview

    forge, plan_path, before_path, template = _setup_impact_case(tmp_path)
    reader = StaticClaimReader()
    apply_replan(
        plan_path,
        _impact_token(forge, plan_path, before_path, template, reader),
        forge=forge,
        template_path=template,
        repo_root=tmp_path,
        before_parent_path=before_path,
        claim_reader=reader,
    )
    _, _, _, preview = observe_replan_preview(
        forge,
        plan_path,
        template_path=template,
        before_parent_path=before_path,
        claim_reader=reader,
    )
    noop_numbers = {d.issue_number for d in preview.decisions if d.action == "no-op"}
    assert {11, 12} <= noop_numbers
