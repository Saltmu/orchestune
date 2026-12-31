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
    forge.list_open_prs.return_value = []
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


def _legacy_final_pr(
    parent: int = 100,
    number: int = 55,
    *,
    body: str | None = None,
    head_sha: str = "2" * 40,
) -> PrRecord:
    return PrRecord(
        number=number,
        title=f"Integrate parent issue #{parent} into main",
        body=f"Closes #{parent}\n\nSummary\n" if body is None else body,
        head_ref=f"parent/issue-{parent}",
        base_ref="main",
        head_sha=head_sha,
        state="OPEN",
        merged_at="",
        merge_commit_oid="",
        changed_files=(),
        created_at="2026-12-29T09:00:00Z",
        closed_at="",
        closes_issue_numbers=(parent,),
        review_decision="APPROVED",
        is_ci_passing=True,
        is_cross_repository=False,
    )


def _safe_final_pr(
    parent: int = 100,
    number: int = 55,
    *,
    head_sha: str = "2" * 40,
) -> PrRecord:
    return PrRecord(
        number=number,
        title=f"Integrate parent issue #{parent} into main",
        body=f"Parent tracking issue: #{parent}\n\nAll children merged.\n",
        head_ref=f"parent/issue-{parent}",
        base_ref="main",
        head_sha=head_sha,
        state="OPEN",
        merged_at="",
        merge_commit_oid="",
        changed_files=(),
        created_at="2026-12-29T09:00:00Z",
        closed_at="",
        closes_issue_numbers=(),
        review_decision="APPROVED",
        is_ci_passing=True,
        is_cross_repository=False,
    )


def _valid_ctx(
    gen: parent_completion.FinalPrValidationGeneration,
) -> parent_completion.GuardedMergeContext:
    return parent_completion.GuardedMergeContext(
        target_supported=True,
        current_generation=gen,
        expected_generation_fingerprint=gen.fingerprint(),
        operation_id="op-55-migration-guard",
        capabilities_ok=True,
        required_checks_passed=True,
        queue_lock_held=True,
        evidence_generation_binding="commit_bound",
    )


def test_validated_guarded_merge_migrates_legacy_pr_before_authorizing_and_merging(
    fake_forge: MagicMock, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _attach_supported_caps(fake_forge)
    gen = _generation()
    path = parent_completion.final_pr_merge_state_path(tmp_path, 100)
    events: list[str] = []
    legacy_pr = _legacy_final_pr(100, 55, head_sha=gen.pr_head_sha)
    fake_forge.list_open_prs.return_value = [legacy_pr]
    fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]

    def _update_pr(pr_number: int, *, title: str, body: str) -> None:
        assert pr_number == 55
        assert "Closes #100" not in body
        events.append("update_pull_request")

    def _merge_pr(pr_number: int, **kwargs) -> None:
        events.append("merge_pull_request")

    orig_save = parent_completion.save_final_pr_merge_record

    def _save_spy(p, record) -> None:
        events.append(f"save:{record.state.value}")
        orig_save(p, record)

    fake_forge.update_pull_request.side_effect = _update_pr
    fake_forge.merge_pull_request.side_effect = _merge_pr
    monkeypatch.setattr(parent_completion, "save_final_pr_merge_record", _save_spy)

    res = process_parent_completion(
        100,
        apply=True,
        forge=fake_forge,
        merge_request=parent_completion.GuardedMergeRequest(
            record=_validated_record(gen),
            context=_valid_ctx(gen),
        ),
        merge_record_path=path,
    )

    assert res["status"] == "merge_in_flight_stopped"
    assert events == [
        "update_pull_request",
        "save:MERGE_AUTHORIZED",
        "save:MERGE_PENDING",
        "merge_pull_request",
    ]
    fake_forge.close_issue.assert_not_called()


@pytest.mark.parametrize("child_state", ["CLOSED", "OPEN"])
def test_validated_guarded_merge_stops_on_migration_failure_without_persisting_auth(
    fake_forge: MagicMock, tmp_path, child_state: str
) -> None:
    _attach_supported_caps(fake_forge)
    gen = _generation()
    path = parent_completion.final_pr_merge_state_path(tmp_path, 100)
    fake_forge.list_open_prs.return_value = [
        _legacy_final_pr(100, 55, head_sha=gen.pr_head_sha)
    ]
    fake_forge.list_sub_issues.return_value = [_issue(101, child_state)]
    fake_forge.update_pull_request.side_effect = RuntimeError("update failed")

    res = process_parent_completion(
        100,
        apply=True,
        forge=fake_forge,
        merge_request=parent_completion.GuardedMergeRequest(
            record=_validated_record(gen),
            context=_valid_ctx(gen),
        ),
        merge_record_path=path,
    )

    assert res["status"] == "unsafe_final_pr"
    fake_forge.list_sub_issues.assert_not_called()
    fake_forge.merge_pull_request.assert_not_called()
    assert parent_completion.load_final_pr_merge_record(path) is None


def test_validated_guarded_merge_with_open_child_migrates_once_then_marks_pending(
    fake_forge: MagicMock, tmp_path
) -> None:
    _attach_supported_caps(fake_forge)
    gen = _generation()
    path = parent_completion.final_pr_merge_state_path(tmp_path, 100)
    legacy_pr = _legacy_final_pr(100, 55, head_sha=gen.pr_head_sha)
    migrated_pr = _safe_final_pr(100, 55, head_sha=gen.pr_head_sha)
    fake_forge.list_open_prs.side_effect = [[legacy_pr], [migrated_pr]]
    fake_forge.list_sub_issues.return_value = [_issue(101, "OPEN")]

    res = process_parent_completion(
        100,
        apply=True,
        forge=fake_forge,
        merge_request=parent_completion.GuardedMergeRequest(
            record=_validated_record(gen),
            context=_valid_ctx(gen),
        ),
        merge_record_path=path,
    )

    assert res["status"] == "waiting_on_children"
    assert res["open_children"] == [101]
    assert fake_forge.list_open_prs.call_count == 2
    assert fake_forge.update_pull_request.call_count == 2
    first_body = fake_forge.update_pull_request.call_args_list[0].kwargs["body"]
    second_body = fake_forge.update_pull_request.call_args_list[1].kwargs["body"]
    assert "Closes #100" not in first_body
    assert "Closes #100" not in second_body
    fake_forge.merge_pull_request.assert_not_called()
    assert parent_completion.load_final_pr_merge_record(path) is None


def test_validated_guarded_merge_skips_body_write_when_pr_already_safe(
    fake_forge: MagicMock, tmp_path
) -> None:
    _attach_supported_caps(fake_forge)
    gen = _generation()
    path = parent_completion.final_pr_merge_state_path(tmp_path, 100)
    fake_forge.list_open_prs.return_value = [
        _safe_final_pr(100, 55, head_sha=gen.pr_head_sha)
    ]
    fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]

    res = process_parent_completion(
        100,
        apply=True,
        forge=fake_forge,
        merge_request=parent_completion.GuardedMergeRequest(
            record=_validated_record(gen),
            context=_valid_ctx(gen),
        ),
        merge_record_path=path,
    )

    assert res["status"] == "merge_in_flight_stopped"
    fake_forge.update_pull_request.assert_not_called()
    fake_forge.merge_pull_request.assert_called_once()


@pytest.mark.parametrize(
    "persisted_state",
    [
        parent_completion.FinalPrMergeState.HELD,
        parent_completion.FinalPrMergeState.MERGE_AUTHORIZED,
        parent_completion.FinalPrMergeState.MERGE_PENDING,
        parent_completion.FinalPrMergeState.MERGE_UNKNOWN,
        parent_completion.FinalPrMergeState.MERGED_EVIDENCE_PENDING,
    ],
)
def test_non_validated_persisted_records_do_not_migrate_or_check_children_on_new_request(
    fake_forge: MagicMock,
    tmp_path,
    persisted_state: parent_completion.FinalPrMergeState,
) -> None:
    _attach_supported_caps(fake_forge)
    gen = _generation()
    path = parent_completion.final_pr_merge_state_path(tmp_path, 100)
    parent_completion.save_final_pr_merge_record(
        path,
        parent_completion.FinalPrMergeRecord(
            pr_number=55,
            base_branch="main",
            state=persisted_state,
            generation=gen,
            operation_id="op-55-persisted",
            hold_reason="held"
            if persisted_state is parent_completion.FinalPrMergeState.HELD
            else None,
        ),
    )
    fake_forge.list_open_prs.return_value = [
        _legacy_final_pr(100, 55, head_sha=gen.pr_head_sha)
    ]
    fake_forge.list_sub_issues.return_value = [_issue(101, "OPEN")]
    fake_forge.get_pull_request.return_value = _legacy_final_pr(
        100, 55, head_sha=gen.pr_head_sha
    )

    process_parent_completion(
        100,
        apply=True,
        forge=fake_forge,
        merge_request=parent_completion.GuardedMergeRequest(
            record=_validated_record(gen),
            context=_valid_ctx(gen),
        ),
        merge_record_path=path,
    )

    fake_forge.update_pull_request.assert_not_called()
    fake_forge.list_sub_issues.assert_not_called()
    fake_forge.merge_pull_request.assert_not_called()
