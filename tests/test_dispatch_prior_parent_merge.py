from __future__ import annotations

import dataclasses
from unittest.mock import MagicMock

import pytest

from orchestune.dispatch.prior_parent_merge import (
    PriorParentMergeStatus,
    evaluate_prior_parent_merge,
    reconcile_prior_parent_merges,
)
from orchestune.labels import StatusLabel
from orchestune.models import IssueRecord, PrRecord, Task


def _merged_pr(**changes: object) -> PrRecord:
    values: dict[str, object] = {
        "number": 300,
        "head_ref": "claude/issue-101-child-task",
        "changed_files": (),
        "state": "MERGED",
        "base_ref": "parent/issue-100",
        "is_cross_repository": False,
        "closes_issue_numbers": (101,),
        "merged_at": "2026-09-01T12:00:00Z",
        "merge_commit_oid": "a" * 40,
    }
    values.update(changes)
    return PrRecord(**values)  # type: ignore[arg-type]


def _evaluate(
    prs: list[PrRecord],
    *,
    reopened_at: str | None = None,
    reachable: bool | None = True,
):
    return evaluate_prior_parent_merge(
        issue_number=101,
        parent_issue_number=100,
        subtask_id="child-task",
        prs=prs,
        get_last_reopened_at=lambda: reopened_at,
        merge_commit_is_reachable=lambda _sha, _base: reachable,
    )


def test_accepts_merged_canonical_child_pr_with_reachable_parent_evidence():
    result = _evaluate([_merged_pr()])

    assert result.status is PriorParentMergeStatus.ALREADY_MERGED
    assert result.pr_number == 300
    assert result.base_ref == "parent/issue-100"
    assert result.merged_at == "2026-09-01T12:00:00Z"


def test_accepts_explicit_closing_reference_when_head_is_not_canonical():
    result = _evaluate([_merged_pr(head_ref="fix/manual-repair")])

    assert result.status is PriorParentMergeStatus.ALREADY_MERGED


def test_does_not_treat_title_or_body_mentions_as_completion_evidence():
    result = _evaluate(
        [
            _merged_pr(
                head_ref="fix/unrelated",
                closes_issue_numbers=(),
                title="follow-up for #101",
                body="mentions #101 only",
            )
        ]
    )

    assert result.status is PriorParentMergeStatus.NOT_FOUND


def test_rejects_other_parent_and_cross_repository_prs():
    wrong_parent = _evaluate([_merged_pr(base_ref="parent/issue-999")])
    cross_repository = _evaluate([_merged_pr(is_cross_repository=True)])

    assert wrong_parent.status is PriorParentMergeStatus.NOT_FOUND
    assert cross_repository.status is PriorParentMergeStatus.NOT_FOUND


def test_reopen_at_or_after_merge_prevents_reclosing_including_same_second():
    same_second = _evaluate([_merged_pr()], reopened_at="2026-09-01T12:00:00Z")
    later = _evaluate([_merged_pr()], reopened_at="2026-09-01T12:00:01Z")

    assert same_second.status is PriorParentMergeStatus.NOT_FOUND
    assert later.status is PriorParentMergeStatus.NOT_FOUND


def test_branch_recreation_or_new_parent_tip_invalidates_old_merge_record():
    result = _evaluate([_merged_pr()], reachable=False)

    assert result.status is PriorParentMergeStatus.NOT_FOUND


def test_missing_required_metadata_or_reachability_is_indeterminate():
    missing_timestamp = _evaluate([_merged_pr(merged_at="")])
    missing_reachability = _evaluate([_merged_pr()], reachable=None)

    assert missing_timestamp.status is PriorParentMergeStatus.INDETERMINATE
    assert missing_reachability.status is PriorParentMergeStatus.INDETERMINATE


def test_conflicting_canonical_head_and_closing_reference_is_indeterminate():
    result = _evaluate(
        [
            _merged_pr(
                head_ref="claude/issue-999-other-task",
                closes_issue_numbers=(101,),
            )
        ]
    )

    assert result.status is PriorParentMergeStatus.INDETERMINATE


def _task() -> Task:
    return Task(
        issue_number=101,
        subtask_id="child-task",
        footprint=(),
        symbols=(),
        risk=False,
        priority="medium",
        progress_partial=False,
        status_labels=(StatusLabel.QUEUED,),
        created_at="2026-09-01T00:00:00Z",
        parent_number=100,
    )


def _issue() -> IssueRecord:
    return IssueRecord(
        number=101,
        title="child",
        body="",
        labels=(StatusLabel.QUEUED,),
        created_at="2026-09-01T00:00:00Z",
        parent={"number": 100},
    )


def _forge_for_reconciliation(issue: IssueRecord) -> MagicMock:
    forge = MagicMock()
    forge.list_merged_prs_for_base.return_value = [_merged_pr()]
    forge.get_pull_request.return_value = _merged_pr()
    forge.get_issue_last_reopened_at.return_value = None
    forge.is_merge_commit_reachable_from.return_value = True
    forge.get_issue.return_value = issue
    forge.list_comments.return_value = []
    return forge


def test_reconciliation_repairs_verified_merge_and_excludes_same_cycle_launch():
    issue = _issue()
    forge = _forge_for_reconciliation(issue)

    result = reconcile_prior_parent_merges(
        forge, {101: _task()}, apply=True, issues_by_number={101: issue}
    )

    assert result.held_issue_numbers == {101}
    assert result.completed_issue_numbers == {101}
    assert result.events[0].to_dict()["action"] == "already_merged"
    forge.add_label.assert_called_once_with(101, StatusLabel.DONE)
    forge.remove_label.assert_called_once_with(101, StatusLabel.QUEUED)
    forge.close_issue.assert_called_once_with(101, "completed")
    assert forge.list_merged_prs_for_base.call_count == 1
    forge.get_pull_request.assert_called_once_with(300)


def test_reconciliation_dry_run_does_not_mutate_and_reports_the_repair():
    issue = _issue()
    forge = _forge_for_reconciliation(issue)

    result = reconcile_prior_parent_merges(
        forge, {101: _task()}, apply=False, issues_by_number={101: issue}
    )

    assert result.events[0].to_dict()["action"] == "already_merged_dry_run"
    forge.add_label.assert_not_called()
    forge.add_comment.assert_not_called()
    forge.close_issue.assert_not_called()


def test_dry_run_uses_initial_evidence_without_second_inspection():
    issue = _issue()
    forge = _forge_for_reconciliation(issue)

    result = reconcile_prior_parent_merges(
        forge, {101: _task()}, apply=False, issues_by_number={101: issue}
    )

    assert result.held_issue_numbers == {101}
    assert result.completed_issue_numbers == {101}
    assert result.events[0].to_dict()["action"] == "already_merged_dry_run"
    forge.get_issue.assert_not_called()
    forge.list_merged_prs_for_base.assert_called_once_with("parent/issue-100")
    forge.get_issue_last_reopened_at.assert_called_once_with(101)
    forge.is_merge_commit_reachable_from.assert_called_once_with(
        "a" * 40, "parent/issue-100"
    )
    forge.add_label.assert_not_called()
    forge.remove_label.assert_not_called()
    forge.add_comment.assert_not_called()
    forge.close_issue.assert_not_called()


@pytest.mark.parametrize(
    ("reachable", "expected_status"),
    [
        (True, PriorParentMergeStatus.ALREADY_MERGED),
        (False, PriorParentMergeStatus.NOT_FOUND),
        (None, PriorParentMergeStatus.INDETERMINATE),
        (
            RuntimeError("temporary reachability error"),
            PriorParentMergeStatus.INDETERMINATE,
        ),
    ],
)
def test_initial_scan_shares_reachability_result_for_duplicate_candidate_keys(
    reachable, expected_status
):
    issue = _issue()
    forge = _forge_for_reconciliation(issue)
    duplicate = _merged_pr(number=301)
    forge.list_merged_prs_for_base.return_value = [_merged_pr(), duplicate]
    if isinstance(reachable, Exception):
        forge.is_merge_commit_reachable_from.side_effect = reachable
    else:
        forge.is_merge_commit_reachable_from.return_value = reachable

    result = reconcile_prior_parent_merges(
        forge, {101: _task()}, apply=False, issues_by_number={101: issue}
    )

    assert result.evidence_by_issue[101].status is expected_status
    forge.is_merge_commit_reachable_from.assert_called_once_with(
        "a" * 40, "parent/issue-100"
    )


def test_apply_revalidation_uses_fresh_reachability_and_holds_if_merge_disappeared():
    issue = _issue()
    forge = _forge_for_reconciliation(issue)
    forge.is_merge_commit_reachable_from.side_effect = [True, False]

    result = reconcile_prior_parent_merges(
        forge, {101: _task()}, apply=True, issues_by_number={101: issue}
    )

    assert result.held_issue_numbers == {101}
    assert result.completed_issue_numbers == set()
    assert result.events[0].to_dict()["action"] == "prior_merge_changed_before_repair"
    assert forge.is_merge_commit_reachable_from.call_count == 2
    forge.add_label.assert_not_called()
    forge.close_issue.assert_not_called()


def test_initial_scan_shares_reachability_cache_between_sibling_tasks():
    first = _issue()
    second = dataclasses.replace(first, number=102)
    forge = _forge_for_reconciliation(first)
    shared_pr = _merged_pr(
        head_ref="fix/shared-child-work",
        closes_issue_numbers=(101, 102),
    )
    forge.list_merged_prs_for_base.return_value = [shared_pr]
    tasks = {
        101: _task(),
        102: dataclasses.replace(_task(), issue_number=102, subtask_id="second-child"),
    }

    result = reconcile_prior_parent_merges(
        forge,
        tasks,
        apply=False,
        issues_by_number={101: first, 102: second},
    )

    assert result.completed_issue_numbers == {101, 102}
    forge.is_merge_commit_reachable_from.assert_called_once_with(
        "a" * 40, "parent/issue-100"
    )


@pytest.mark.parametrize(
    "probe_failure",
    [None, RuntimeError("temporary reachability error")],
)
def test_initial_scan_holds_siblings_for_cached_reachability_failure(probe_failure):
    first = _issue()
    second = dataclasses.replace(first, number=102)
    forge = _forge_for_reconciliation(first)
    forge.list_merged_prs_for_base.return_value = [
        _merged_pr(head_ref="fix/shared-child-work", closes_issue_numbers=(101, 102))
    ]
    if isinstance(probe_failure, Exception):
        forge.is_merge_commit_reachable_from.side_effect = probe_failure
    else:
        forge.is_merge_commit_reachable_from.return_value = probe_failure
    tasks = {
        101: _task(),
        102: dataclasses.replace(_task(), issue_number=102, subtask_id="second-child"),
    }

    result = reconcile_prior_parent_merges(
        forge,
        tasks,
        apply=False,
        issues_by_number={101: first, 102: second},
    )

    assert result.held_issue_numbers == {101, 102}
    assert result.completed_issue_numbers == set()
    assert [event.to_dict()["action"] for event in result.events] == [
        "indeterminate",
        "indeterminate",
    ]
    forge.is_merge_commit_reachable_from.assert_called_once_with(
        "a" * 40, "parent/issue-100"
    )


def test_reachability_cache_does_not_survive_the_reconciliation_cycle():
    issue = _issue()
    forge = _forge_for_reconciliation(issue)

    for _ in range(2):
        result = reconcile_prior_parent_merges(
            forge, {101: _task()}, apply=False, issues_by_number={101: issue}
        )
        assert result.completed_issue_numbers == {101}

    assert forge.is_merge_commit_reachable_from.call_count == 2


def test_reachability_cache_key_separates_parent_bases():
    first = _issue()
    second = dataclasses.replace(first, number=102, parent={"number": 200})
    first_pr = _merged_pr()
    second_pr = _merged_pr(
        head_ref="fix/second-child-task",
        base_ref="parent/issue-200",
        closes_issue_numbers=(102,),
    )
    forge = _forge_for_reconciliation(first)
    forge.list_merged_prs_for_base.side_effect = lambda base: [
        pr for pr in (first_pr, second_pr) if pr.base_ref == base
    ]
    tasks = {
        101: _task(),
        102: dataclasses.replace(
            _task(), issue_number=102, subtask_id="second-child", parent_number=200
        ),
    }

    result = reconcile_prior_parent_merges(
        forge,
        tasks,
        apply=False,
        issues_by_number={101: first, 102: second},
    )

    assert result.completed_issue_numbers == {101, 102}
    assert forge.is_merge_commit_reachable_from.call_args_list == [
        (("a" * 40, "parent/issue-100"), {}),
        (("a" * 40, "parent/issue-200"), {}),
    ]


def test_apply_revalidations_use_independent_reachability_caches_per_issue():
    first = _issue()
    second = dataclasses.replace(first, number=102)
    forge = _forge_for_reconciliation(first)
    shared_pr = _merged_pr(
        head_ref="fix/shared-child-work",
        closes_issue_numbers=(101, 102),
    )
    forge.list_merged_prs_for_base.return_value = [shared_pr]
    forge.get_pull_request.return_value = shared_pr
    forge.get_issue.side_effect = lambda number: {101: first, 102: second}[number]
    tasks = {
        101: _task(),
        102: dataclasses.replace(_task(), issue_number=102, subtask_id="second-child"),
    }

    result = reconcile_prior_parent_merges(
        forge,
        tasks,
        apply=True,
        issues_by_number={101: first, 102: second},
    )

    assert result.completed_issue_numbers == {101, 102}
    assert forge.is_merge_commit_reachable_from.call_count == 3
    assert forge.get_issue.call_args_list == [((101,), {}), ((102,), {})]


def test_indeterminate_evidence_holds_only_its_own_task_without_mutation():
    issue = _issue()
    forge = _forge_for_reconciliation(issue)
    forge.list_merged_prs_for_base.side_effect = RuntimeError("temporary API failure")

    result = reconcile_prior_parent_merges(
        forge, {101: _task()}, apply=True, issues_by_number={101: issue}
    )

    assert result.held_issue_numbers == {101}
    assert result.completed_issue_numbers == set()
    assert result.events[0].to_dict()["action"] == "indeterminate"
    forge.add_label.assert_not_called()
    forge.close_issue.assert_not_called()


def test_partial_repair_failure_holds_without_marking_dependencies_completed():
    issue = _issue()
    forge = _forge_for_reconciliation(issue)
    forge.add_label.side_effect = RuntimeError("temporary label API failure")

    result = reconcile_prior_parent_merges(
        forge, {101: _task()}, apply=True, issues_by_number={101: issue}
    )

    assert result.held_issue_numbers == {101}
    assert result.completed_issue_numbers == set()
    assert result.events[0].to_dict()["action"] == "already_merged_repair_pending"


def test_closed_without_terminal_label_gets_label_normalized_without_reclose():
    """#862: an Issue closed externally between the initial scan and the

    fresh re-verification (but never labeled `status:done`/`status:not-needed`)
    must still have its label normalized in the same cycle, so live
    dependency-resolution precondition checks (which read current labels)
    recognize the completion — without re-closing or re-notifying.
    """
    issue = _issue()
    issue = dataclasses.replace(issue, state="CLOSED")
    forge = _forge_for_reconciliation(issue)

    result = reconcile_prior_parent_merges(
        forge, {101: _task()}, apply=True, issues_by_number={101: issue}
    )

    assert result.held_issue_numbers == {101}
    assert result.completed_issue_numbers == {101}
    forge.add_label.assert_called_once_with(101, StatusLabel.DONE)
    forge.remove_label.assert_called_once_with(101, StatusLabel.QUEUED)
    forge.close_issue.assert_not_called()
    forge.add_comment.assert_not_called()


def test_closed_with_terminal_label_already_present_is_a_no_op():
    issue = _issue()
    issue = dataclasses.replace(issue, state="CLOSED", labels=(StatusLabel.DONE,))
    forge = _forge_for_reconciliation(issue)

    result = reconcile_prior_parent_merges(
        forge, {101: _task()}, apply=True, issues_by_number={101: issue}
    )

    assert result.held_issue_numbers == {101}
    assert result.completed_issue_numbers == {101}
    forge.add_label.assert_not_called()
    forge.remove_label.assert_not_called()
    forge.close_issue.assert_not_called()
    forge.add_comment.assert_not_called()


def test_closed_with_terminal_label_but_stale_primary_finishes_cleanup_on_retry():
    """PR #863 review: a prior cycle may have added status:done but then

    failed to remove the stale status:queued label. That must not look like
    an already-normalized no-op forever; the leftover primary label needs to
    be cleaned up without re-adding status:done or re-closing/notifying.
    """
    issue = _issue()
    issue = dataclasses.replace(
        issue, state="CLOSED", labels=(StatusLabel.DONE, StatusLabel.QUEUED)
    )
    forge = _forge_for_reconciliation(issue)

    result = reconcile_prior_parent_merges(
        forge, {101: _task()}, apply=True, issues_by_number={101: issue}
    )

    assert result.held_issue_numbers == {101}
    assert result.completed_issue_numbers == {101}
    forge.add_label.assert_not_called()
    forge.remove_label.assert_called_once_with(101, StatusLabel.QUEUED)
    forge.close_issue.assert_not_called()
    forge.add_comment.assert_not_called()


def test_closed_label_normalization_failure_holds_without_marking_completed():
    issue = _issue()
    issue = dataclasses.replace(issue, state="CLOSED")
    forge = _forge_for_reconciliation(issue)
    forge.add_label.side_effect = RuntimeError("temporary label API failure")

    result = reconcile_prior_parent_merges(
        forge, {101: _task()}, apply=True, issues_by_number={101: issue}
    )

    assert result.held_issue_numbers == {101}
    assert result.completed_issue_numbers == set()
    assert result.events[0].to_dict()["action"] == "already_merged_repair_pending"
    forge.close_issue.assert_not_called()


def test_closed_stale_primary_cleanup_failure_holds_for_retry_next_cycle():
    issue = _issue()
    issue = dataclasses.replace(
        issue, state="CLOSED", labels=(StatusLabel.DONE, StatusLabel.QUEUED)
    )
    forge = _forge_for_reconciliation(issue)
    forge.remove_label.side_effect = RuntimeError("temporary label API failure")

    result = reconcile_prior_parent_merges(
        forge, {101: _task()}, apply=True, issues_by_number={101: issue}
    )

    assert result.held_issue_numbers == {101}
    assert result.completed_issue_numbers == set()
    assert result.events[0].to_dict()["action"] == "already_merged_repair_pending"
    forge.add_label.assert_not_called()
    forge.close_issue.assert_not_called()


def test_active_worktree_defers_repair_without_closing_or_marking_done():
    issue = _issue()
    forge = _forge_for_reconciliation(issue)

    result = reconcile_prior_parent_merges(
        forge,
        {101: _task()},
        apply=True,
        issues_by_number={101: issue},
        active_issue_numbers=frozenset({101}),
    )

    assert result.held_issue_numbers == set()
    assert result.completed_issue_numbers == set()
    assert result.events == ()
    forge.list_merged_prs_for_base.assert_not_called()
    forge.close_issue.assert_not_called()


def test_initial_scan_shares_empty_parent_history_between_sibling_tasks():
    first = _issue()
    second = dataclasses.replace(first, number=102)
    forge = _forge_for_reconciliation(first)
    forge.list_merged_prs_for_base.return_value = []
    tasks = {
        101: _task(),
        102: dataclasses.replace(_task(), issue_number=102, subtask_id="second-child"),
    }

    result = reconcile_prior_parent_merges(
        forge,
        tasks,
        apply=False,
        issues_by_number={101: first, 102: second},
    )

    assert result.held_issue_numbers == set()
    forge.list_merged_prs_for_base.assert_called_once_with("parent/issue-100")


def test_initial_scan_separates_parent_histories_and_refetches_next_cycle():
    first = _issue()
    second = dataclasses.replace(_issue(), number=102, parent={"number": 200})
    forge = _forge_for_reconciliation(first)
    forge.list_merged_prs_for_base.return_value = []
    tasks = {
        101: _task(),
        102: dataclasses.replace(
            _task(), issue_number=102, subtask_id="second-child", parent_number=200
        ),
    }

    for _ in range(2):
        reconcile_prior_parent_merges(
            forge,
            tasks,
            apply=False,
            issues_by_number={101: first, 102: second},
        )

    assert forge.list_merged_prs_for_base.call_args_list == [
        (("parent/issue-100",), {}),
        (("parent/issue-200",), {}),
        (("parent/issue-100",), {}),
        (("parent/issue-200",), {}),
    ]


def test_initial_scan_shares_parent_history_failure_and_holds_siblings():
    first = _issue()
    second = dataclasses.replace(first, number=102)
    forge = _forge_for_reconciliation(first)
    forge.list_merged_prs_for_base.side_effect = RuntimeError("temporary API failure")
    tasks = {
        101: _task(),
        102: dataclasses.replace(_task(), issue_number=102, subtask_id="second-child"),
    }

    result = reconcile_prior_parent_merges(
        forge,
        tasks,
        apply=True,
        issues_by_number={101: first, 102: second},
    )

    assert result.held_issue_numbers == {101, 102}
    assert [event.to_dict()["action"] for event in result.events] == [
        "indeterminate",
        "indeterminate",
    ]
    forge.list_merged_prs_for_base.assert_called_once_with("parent/issue-100")
    forge.add_label.assert_not_called()
    forge.close_issue.assert_not_called()


def test_lazy_reopen_provider_not_called_when_pr_list_is_empty():
    issue = _issue()
    forge = _forge_for_reconciliation(issue)
    forge.list_merged_prs_for_base.return_value = []

    result = reconcile_prior_parent_merges(
        forge, {101: _task()}, apply=True, issues_by_number={101: issue}
    )

    assert result.held_issue_numbers == set()
    forge.get_issue_last_reopened_at.assert_not_called()


def test_lazy_reopen_provider_not_called_when_prs_do_not_match_issue():
    issue = _issue()
    forge = _forge_for_reconciliation(issue)
    forge.list_merged_prs_for_base.return_value = [
        _merged_pr(head_ref="claude/issue-999-other", closes_issue_numbers=(999,))
    ]

    result = reconcile_prior_parent_merges(
        forge, {101: _task()}, apply=True, issues_by_number={101: issue}
    )

    assert result.held_issue_numbers == set()
    forge.get_issue_last_reopened_at.assert_not_called()


def test_lazy_reopen_provider_not_called_when_candidate_fails_earlier_validation():
    provider = MagicMock(return_value=None)
    # PR with cross_repository=True, missing merged_at, or conflicting head/closing
    prs = [
        _merged_pr(is_cross_repository=True),
        _merged_pr(merged_at=""),
        _merged_pr(
            head_ref="claude/issue-999-other",
            closes_issue_numbers=(101,),
        ),
    ]

    result = evaluate_prior_parent_merge(
        issue_number=101,
        parent_issue_number=100,
        subtask_id="child-task",
        prs=prs,
        get_last_reopened_at=provider,
        merge_commit_is_reachable=lambda _sha, _base: True,
    )

    provider.assert_not_called()
    assert result.status is PriorParentMergeStatus.INDETERMINATE


def test_lazy_reopen_provider_called_at_most_once_per_evaluation_with_multiple_candidates():
    provider = MagicMock(return_value="2026-08-01T00:00:00Z")
    prs = [
        _merged_pr(number=301, merged_at="2026-09-01T12:00:00Z"),
        _merged_pr(number=302, merged_at="2026-09-01T13:00:00Z"),
    ]

    result = evaluate_prior_parent_merge(
        issue_number=101,
        parent_issue_number=100,
        subtask_id="child-task",
        prs=prs,
        get_last_reopened_at=provider,
        merge_commit_is_reachable=lambda _sha, _base: True,
    )

    assert result.status is PriorParentMergeStatus.ALREADY_MERGED
    assert result.pr_number == 302
    assert provider.call_count == 1


def test_lazy_reopen_provider_failure_fails_closed_as_indeterminate_without_mutation():
    issue = _issue()
    forge = _forge_for_reconciliation(issue)
    forge.get_issue_last_reopened_at.side_effect = RuntimeError("API error on events")

    result = reconcile_prior_parent_merges(
        forge, {101: _task()}, apply=True, issues_by_number={101: issue}
    )

    assert result.held_issue_numbers == {101}
    assert result.completed_issue_numbers == set()
    assert result.events[0].to_dict()["action"] == "indeterminate"
    forge.add_label.assert_not_called()
    forge.close_issue.assert_not_called()


def test_repair_refetches_reopen_timestamp_on_pre_mutation_revalidation():
    issue = _issue()
    forge = _forge_for_reconciliation(issue)

    result = reconcile_prior_parent_merges(
        forge, {101: _task()}, apply=True, issues_by_number={101: issue}
    )

    assert result.held_issue_numbers == {101}
    assert result.completed_issue_numbers == {101}
    # First call during initial scan, second call during _apply_or_preview_verified_repair re-verification
    assert forge.get_issue_last_reopened_at.call_count == 2


# ---- #1300: the Issues whose repair writes were attempted this cycle ---------------


def _attempted(forge, *, apply=True, issue=None, **overrides):
    issue = issue or _issue()
    return reconcile_prior_parent_merges(
        forge,
        {101: _task()},
        apply=apply,
        issues_by_number={101: issue},
        **overrides,
    )


def test_a_repair_that_wrote_records_the_issue_as_attempted():
    result = _attempted(_forge_for_reconciliation(_issue()))

    assert result.completed_issue_numbers == {101}
    assert result.repair_attempted_issue_numbers == {101}


@pytest.mark.parametrize("failing", ["add_label", "remove_label", "close_issue"])
def test_a_repair_whose_write_failed_is_still_attempted(failing):
    forge = _forge_for_reconciliation(_issue())
    getattr(forge, failing).side_effect = RuntimeError("lost response")

    result = _attempted(forge)

    assert result.completed_issue_numbers == set()
    assert result.events[0].to_dict()["action"] == "already_merged_repair_pending"
    assert result.repair_attempted_issue_numbers == {101}


def test_a_closed_issue_label_normalization_is_attempted():
    issue = dataclasses.replace(_issue(), state="CLOSED")

    result = _attempted(_forge_for_reconciliation(issue), issue=issue)

    assert result.repair_attempted_issue_numbers == {101}


def test_a_failed_closed_issue_label_normalization_is_attempted():
    issue = dataclasses.replace(_issue(), state="CLOSED")
    forge = _forge_for_reconciliation(issue)
    forge.add_label.side_effect = RuntimeError("lost response")

    result = _attempted(forge, issue=issue)

    assert result.completed_issue_numbers == set()
    assert result.repair_attempted_issue_numbers == {101}


def test_a_dry_run_never_attempts_a_write():
    forge = _forge_for_reconciliation(_issue())

    result = _attempted(forge, apply=False)

    assert result.completed_issue_numbers == {101}
    assert result.repair_attempted_issue_numbers == frozenset()


def test_an_issue_without_prior_merge_evidence_is_not_attempted():
    forge = _forge_for_reconciliation(_issue())
    forge.list_merged_prs_for_base.return_value = []

    result = _attempted(forge)

    assert result.held_issue_numbers == set()
    assert result.repair_attempted_issue_numbers == frozenset()


def test_indeterminate_evidence_is_not_attempted():
    forge = _forge_for_reconciliation(_issue())
    forge.list_merged_prs_for_base.side_effect = RuntimeError("temporary API failure")

    result = _attempted(forge)

    assert result.held_issue_numbers == {101}
    assert result.repair_attempted_issue_numbers == frozenset()


def test_evidence_that_changed_before_the_repair_is_not_attempted():
    forge = _forge_for_reconciliation(_issue())
    forge.get_pull_request.return_value = None

    result = _attempted(forge)

    assert result.events[0].to_dict()["action"] == "prior_merge_changed_before_repair"
    forge.add_label.assert_not_called()
    assert result.repair_attempted_issue_numbers == frozenset()


def test_an_actively_executing_issue_is_not_attempted():
    forge = _forge_for_reconciliation(_issue())

    result = _attempted(forge, active_issue_numbers=frozenset({101}))

    assert result.repair_attempted_issue_numbers == frozenset()


def test_unknown_closing_references_are_indeterminate():
    """#1336: a REST-built record cannot confirm closing references, so even a
    canonical head must not count as a verified prior merge."""
    result = _evaluate(
        [_merged_pr(closing_references_known=False, closes_issue_numbers=())]
    )

    assert result.status is PriorParentMergeStatus.INDETERMINATE


def test_rest_verified_closing_reference_is_a_prior_merge():
    """#1341: a REST record that verified this Issue decides like a known list."""
    result = _evaluate([_merged_pr(closing_references_known=False)])

    assert result.status is PriorParentMergeStatus.ALREADY_MERGED


def test_reconciliation_defers_close_when_merged_notice_delivery_is_deferred():
    """#686: when merge notice delivery is deferred (e.g. write error or untrusted marker),

    the issue is transitioned to status:done but closing is deferred.
    """
    issue = _issue()
    forge = _forge_for_reconciliation(issue)
    forge.list_all_issue_comments.return_value = []
    forge.create_issue_comment.side_effect = RuntimeError("API unavailable")

    result = reconcile_prior_parent_merges(
        forge, {101: _task()}, apply=True, issues_by_number={101: issue}
    )

    forge.add_label.assert_called_once_with(101, StatusLabel.DONE)
    forge.remove_label.assert_called_once_with(101, StatusLabel.QUEUED)
    forge.close_issue.assert_not_called()
    assert result.held_issue_numbers == {101}


class TestSameCycleExternalLockSkip:
    """#2254: prior_parent_merge で同一サイクル完了した Issue へ external-lock を誤付与しない。"""

    @staticmethod
    def _build_cycle_context(
        tmp_path,
        *,
        task: Task,
        prs: list[PrRecord],
        prior_completed: frozenset[int],
        forge: MagicMock,
    ):
        from orchestune.dispatch.config.model import DispatcherConfig
        from orchestune.dispatch.cycle.actions import CycleActionAdapter
        from orchestune.dispatch.rules import CycleContext
        from orchestune.ledger.run_state import RunState

        run_state = RunState(active_worktrees={})
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            apply=True,
            forge=forge,
        )
        actions = CycleActionAdapter(run_state, config, now=0.0)
        ctx = CycleContext(
            run_state=run_state,
            tasks_by_issue={task.issue_number: task},
            dependency_resolution={},
            ci_passed_pr_issue_numbers=set(),
            changes_requested_issue_numbers=set(),
            branch_by_issue_number={},
            prs=prs,
            config=config,
            prior_parent_merge_completed_issue_numbers=prior_completed,
            actions=actions,
        )
        actions.bind_context(ctx)
        return ctx

    def test_same_cycle_completed_issue_skips_external_lock_and_comment(
        self, tmp_path, monkeypatch
    ):
        from orchestune.dispatch.phase import rebase as rebase_phase

        issue = _issue()
        forge = _forge_for_reconciliation(issue)
        forge.list_all_issue_comments.return_value = []
        stale_task = dataclasses.replace(_task(), footprint=("src/shared.py",))

        reconcile_result = reconcile_prior_parent_merges(
            forge, {101: stale_task}, apply=True, issues_by_number={101: issue}
        )
        assert reconcile_result.completed_issue_numbers == {101}
        forge.add_label.reset_mock()
        forge.create_issue_comment.reset_mock()

        conflicting_pr = PrRecord(
            number=2246,
            head_ref="claude/issue-999-other",
            changed_files=("src/shared.py",),
            state="OPEN",
            base_ref="parent/issue-100",
        )
        ctx = self._build_cycle_context(
            tmp_path,
            task=stale_task,
            prs=[conflicting_pr],
            prior_completed=frozenset(reconcile_result.completed_issue_numbers),
            forge=forge,
        )
        monkeypatch.setattr(rebase_phase, "list_remote_branches", lambda: [])
        lock_result = ctx.scan_external_locks()

        assert lock_result.to_lock == []
        assert lock_result.to_unlock == []
        assert lock_result.conflicts == {}
        forge.add_label.assert_not_called()
        forge.create_issue_comment.assert_not_called()

    def test_same_cycle_completed_issue_unlocks_existing_lock_without_requeue(
        self, tmp_path, monkeypatch
    ):
        from orchestune.dispatch.phase import rebase as rebase_phase

        issue = dataclasses.replace(
            _issue(), labels=(StatusLabel.QUEUED, StatusLabel.EXTERNAL_LOCK)
        )
        forge = _forge_for_reconciliation(issue)
        forge.list_all_issue_comments.return_value = []
        stale_locked_task = dataclasses.replace(
            _task(),
            footprint=("src/shared.py",),
            status_labels=(StatusLabel.QUEUED, StatusLabel.EXTERNAL_LOCK),
        )

        reconcile_result = reconcile_prior_parent_merges(
            forge, {101: stale_locked_task}, apply=True, issues_by_number={101: issue}
        )
        assert reconcile_result.completed_issue_numbers == {101}
        forge.add_label.reset_mock()
        forge.remove_label.reset_mock()

        conflicting_pr = PrRecord(
            number=2246,
            head_ref="claude/issue-999-other",
            changed_files=("src/shared.py",),
            state="OPEN",
            base_ref="parent/issue-100",
        )
        ctx = self._build_cycle_context(
            tmp_path,
            task=stale_locked_task,
            prs=[conflicting_pr],
            prior_completed=frozenset(reconcile_result.completed_issue_numbers),
            forge=forge,
        )
        monkeypatch.setattr(rebase_phase, "list_remote_branches", lambda: [])
        lock_result = ctx.scan_external_locks()

        assert lock_result.to_lock == []
        assert [t.issue_number for t in lock_result.to_unlock] == [101]
        assert lock_result.conflicts == {}
        forge.remove_label.assert_called_once_with(101, StatusLabel.EXTERNAL_LOCK)
        forge.add_label.assert_not_called()

    @pytest.mark.parametrize("mode", ["indeterminate", "repair_failed"])
    def test_non_completed_issue_is_not_excluded_from_external_lock(
        self, tmp_path, monkeypatch, mode
    ):
        from orchestune.dispatch.phase import rebase as rebase_phase

        issue = _issue()
        forge = _forge_for_reconciliation(issue)
        if mode == "indeterminate":
            forge.list_merged_prs_for_base.side_effect = RuntimeError("API failure")
        else:
            forge.close_issue.side_effect = RuntimeError("close failed")
        task = dataclasses.replace(_task(), footprint=("src/shared.py",))

        reconcile_result = reconcile_prior_parent_merges(
            forge, {101: task}, apply=True, issues_by_number={101: issue}
        )
        assert reconcile_result.completed_issue_numbers == set()
        forge.add_label.reset_mock()

        conflicting_pr = PrRecord(
            number=2246,
            head_ref="claude/issue-999-other",
            changed_files=("src/shared.py",),
            state="OPEN",
            base_ref="parent/issue-100",
        )
        ctx = self._build_cycle_context(
            tmp_path,
            task=task,
            prs=[conflicting_pr],
            prior_completed=frozenset(reconcile_result.completed_issue_numbers),
            forge=forge,
        )
        monkeypatch.setattr(rebase_phase, "list_remote_branches", lambda: [])
        lock_result = ctx.scan_external_locks()

        assert [t.issue_number for t in lock_result.to_lock] == [101]
        assert set(lock_result.conflicts) == {101}
        forge.add_label.assert_called_once_with(101, StatusLabel.EXTERNAL_LOCK)
