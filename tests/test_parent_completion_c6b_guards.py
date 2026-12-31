"""Guard tests for C6b validated merges and missing checkpoints."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

import orchestune.integrator.parent_completion as parent_completion
from orchestune.infra.git_cli import MergeProbeResult, MergeProbeStatus
from orchestune.integrator.parent_completion import process_parent_completion
from orchestune.models import IssueRecord, PrRecord


@pytest.fixture(autouse=True)
def _stub_probe_merge_conflicts_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        parent_completion,
        "probe_merge_conflicts",
        lambda base, head, **kwargs: MergeProbeResult(MergeProbeStatus.clean, (), ""),
    )


def _issue(number: int, state: str) -> IssueRecord:
    return IssueRecord(
        number=number,
        title=f"Issue {number}",
        body="",
        labels=(),
        created_at="2026-07-13T00:00:00Z",
        state=state,
    )


def _generation() -> parent_completion.FinalPrValidationGeneration:
    main_sha = "1" * 40
    pr_head_sha = "2" * 40
    return parent_completion.FinalPrValidationGeneration(
        repo="Saltmu/orchestune",
        target_ref="refs/heads/main",
        main_sha=main_sha,
        pr_head_sha=pr_head_sha,
        candidate_id=f"cand-{main_sha[:8]}-{pr_head_sha[:8]}",
        evidence_digest="a" * 64,
        expected_set_digest="b" * 64,
        publication_generation=1,
        mechanism="ruleset-strict+match-head+evidence-gate",
    )


def _validated_record(
    gen: parent_completion.FinalPrValidationGeneration,
) -> parent_completion.FinalPrMergeRecord:
    return parent_completion.FinalPrMergeRecord(
        pr_number=55,
        base_branch="main",
        state=parent_completion.FinalPrMergeState.VALIDATED,
        generation=gen,
    )


def _attach_supported_caps(fake_forge: MagicMock) -> None:
    fake_forge.inspect_merge_protection_capabilities.return_value = MagicMock(
        source="ruleset",
        errors=(),
        requires_pull_request=True,
        non_fast_forward_blocked=True,
        deletion_blocked=True,
        strict_required_status_checks=True,
        required_status_checks=(parent_completion.EVIDENCE_GATE_CHECK_NAME,),
        is_unbypassable=True,
    )


@pytest.fixture
def fake_forge() -> MagicMock:
    forge = MagicMock()
    forge.list_open_pull_requests.return_value = []
    forge.search_issues.return_value = []
    forge.get_issue_comments.return_value = []
    return forge


def test_validated_guarded_merge_blocks_when_child_open_or_reopened(
    fake_forge: MagicMock, tmp_path
) -> None:
    _attach_supported_caps(fake_forge)
    gen = _generation()
    path = parent_completion.final_pr_merge_state_path(tmp_path, 100)
    fake_forge.list_sub_issues.return_value = [_issue(101, "OPEN")]
    ctx = parent_completion.GuardedMergeContext(
        target_supported=True,
        current_generation=gen,
        expected_generation_fingerprint=gen.fingerprint(),
        operation_id="op-55-open-child",
        capabilities_ok=True,
        required_checks_passed=True,
        queue_lock_held=True,
    )

    res = process_parent_completion(
        100,
        apply=True,
        forge=fake_forge,
        merge_request=parent_completion.GuardedMergeRequest(
            record=_validated_record(gen),
            context=ctx,
        ),
        merge_record_path=path,
    )

    fake_forge.merge_pull_request.assert_not_called()
    assert res["status"] == "waiting_on_children"
    assert res["open_children"] == [101]
    assert parent_completion.load_final_pr_merge_record(path) is None


def test_inflight_guarded_merge_still_reconciles_with_open_child(
    fake_forge: MagicMock, tmp_path
) -> None:
    gen = _generation()
    path = parent_completion.final_pr_merge_state_path(tmp_path, 100)
    parent_completion.save_final_pr_merge_record(
        path,
        parent_completion.FinalPrMergeRecord(
            pr_number=55,
            base_branch="main",
            state=parent_completion.FinalPrMergeState.MERGE_PENDING,
            generation=gen,
            operation_id="op-55-inflight-open-child",
        ),
    )
    fake_forge.list_sub_issues.return_value = [_issue(101, "OPEN")]
    fake_forge.get_pull_request.return_value = PrRecord(
        number=55,
        head_ref="parent/issue-100",
        base_ref="main",
        head_sha=gen.pr_head_sha,
        state="MERGED",
        merged_at="2026-12-29T10:01:00Z",
        merge_commit_oid="3" * 40,
        changed_files=(),
        created_at="2026-12-29T09:00:00Z",
        closed_at="2026-12-29T10:01:00Z",
        closes_issue_numbers=(),
        review_decision="APPROVED",
        is_ci_passing=True,
    )
    fake_forge.is_merge_commit_reachable_from.return_value = True

    res = process_parent_completion(
        100,
        apply=True,
        forge=fake_forge,
        merge_record_path=path,
    )

    fake_forge.merge_pull_request.assert_not_called()
    fake_forge.get_pull_request.assert_called_once_with(55)
    fake_forge.close_issue.assert_not_called()
    assert res["status"] == "merge_evidence_pending"


def test_missing_checkpoint_with_merge_record_path_refuses_unverified_close(
    fake_forge: MagicMock, tmp_path
) -> None:
    path = parent_completion.final_pr_merge_state_path(tmp_path, 100)
    assert not path.exists()
    fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
    fake_forge.get_merged_pr_timestamp.return_value = "2026-12-29T10:01:00Z"
    fake_forge.get_issue_last_reopened_at.return_value = None
    fake_forge.is_current_branch_tip_merged_into.return_value = True
    fake_forge.get_issue_state.return_value = "OPEN"

    res = process_parent_completion(
        100,
        apply=True,
        forge=fake_forge,
        merge_record_path=path,
    )

    fake_forge.close_issue.assert_not_called()
    assert res["status"] == "merge_unverified"
    assert res["expected_generation"] is None
    assert res["merge_state"] is None
