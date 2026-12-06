from __future__ import annotations

from itertools import permutations

import pytest

from orchestune.models import PrRecord
from orchestune.task_branch_resolution import (
    BranchCapability,
    CanonicalBranchState,
    ResolutionSource,
    TaskBranchResolver,
    TaskMergeReceipt,
)


def _pr(
    number: int,
    head: str,
    *,
    issue: int = 42,
    state: str = "OPEN",
    cross_repository: bool | None = False,
    closes: tuple[int, ...] | None = None,
) -> PrRecord:
    return PrRecord(
        number=number,
        head_ref=head,
        changed_files=(),
        state=state,
        is_cross_repository=cross_repository,
        closes_issue_numbers=(issue,) if closes is None else closes,
    )


def test_canonical_present_always_wins_and_returns_verified_canonical_pr() -> None:
    canonical = _pr(10, "task/issue-42-task-a")
    fallback = _pr(11, "feat/issue-42-task-a")
    resolution = TaskBranchResolver((fallback, canonical)).resolve(
        42, "task-a", CanonicalBranchState.PRESENT
    )

    assert resolution.branch_name == canonical.head_ref
    assert resolution.source is ResolutionSource.CANONICAL
    assert resolution.canonical_state is CanonicalBranchState.PRESENT
    assert resolution.pr is canonical
    assert resolution.allows(BranchCapability.FETCH_MERGE)
    assert resolution.allows(BranchCapability.LINK_PR)
    assert resolution.allows(BranchCapability.DELETE)
    assert not resolution.allows(BranchCapability.VERIFY_MERGED)


def test_confirmed_absence_selects_one_exact_upstream_open_pr() -> None:
    fallback = _pr(11, "feat/issue-42-task-a")
    resolution = TaskBranchResolver((fallback,)).resolve(
        42, "task-a", CanonicalBranchState.ABSENT
    )

    assert resolution.branch_name == fallback.head_ref
    assert resolution.source is ResolutionSource.PR_FALLBACK
    assert resolution.pr is fallback
    assert resolution.allows(BranchCapability.FETCH_MERGE)
    assert resolution.allows(BranchCapability.LINK_PR)
    assert not resolution.allows(BranchCapability.DELETE)
    assert not resolution.allows(BranchCapability.VERIFY_MERGED)


def test_confirmed_absence_resolves_legacy_claude_prefixed_pr() -> None:
    """#2065: 既定プレフィックスが`task/`へ変わった後も、既存の
    `claude/issue-*` PRはPR_FALLBACKで解決される（移行中のopen PRを
    取りこぼさない）。"""
    legacy = _pr(11, "claude/issue-42-task-a")
    resolution = TaskBranchResolver((legacy,)).resolve(
        42, "task-a", CanonicalBranchState.ABSENT
    )

    assert resolution.branch_name == legacy.head_ref
    assert resolution.source is ResolutionSource.PR_FALLBACK
    assert resolution.pr is legacy


@pytest.mark.parametrize(
    "candidate",
    [
        _pr(1, "feat/issue-42-task-a", state="CLOSED"),
        _pr(2, "feat/issue-42-task-a", cross_repository=True),
        _pr(3, "feat/issue-42-task-a", cross_repository=None),
        _pr(4, "feat/issue-42-other"),
        _pr(5, "feat/issue-99-task-a", issue=99),
        _pr(6, "feat/issue-42-task-a", closes=(999,)),
        _pr(7, "manual-branch", closes=(42,)),
    ],
)
def test_unsafe_fallback_candidates_are_rejected(candidate: PrRecord) -> None:
    resolution = TaskBranchResolver((candidate,)).resolve(
        42, "task-a", CanonicalBranchState.ABSENT
    )

    assert resolution.branch_name == "task/issue-42-task-a"
    assert resolution.source is ResolutionSource.CANONICAL
    assert resolution.pr is None
    assert not resolution.allows(BranchCapability.FETCH_MERGE)
    assert not resolution.allows(BranchCapability.LINK_PR)
    assert not resolution.allows(BranchCapability.DELETE)


def test_empty_closing_metadata_is_allowed_when_branch_identity_is_exact() -> None:
    fallback = _pr(11, "fix/issue-42-task-a", closes=())
    resolution = TaskBranchResolver((fallback,)).resolve(
        42, "task-a", CanonicalBranchState.ABSENT
    )

    assert resolution.source is ResolutionSource.PR_FALLBACK
    assert resolution.pr is fallback


def test_multiple_distinct_fallback_prs_fail_closed_regardless_of_order() -> None:
    candidates = (
        _pr(10, "feat/issue-42-task-a"),
        _pr(11, "fix/issue-42-task-a"),
    )

    for ordered in permutations(candidates):
        resolution = TaskBranchResolver(ordered).resolve(
            42, "task-a", CanonicalBranchState.ABSENT
        )
        assert resolution.source is ResolutionSource.CANONICAL
        assert resolution.pr is None
        assert not resolution.allows(BranchCapability.FETCH_MERGE)


def test_duplicate_fetch_records_do_not_create_ambiguity() -> None:
    fallback = _pr(11, "feat/issue-42-task-a")
    resolution = TaskBranchResolver((fallback, fallback)).resolve(
        42, "task-a", CanonicalBranchState.ABSENT
    )

    assert resolution.source is ResolutionSource.PR_FALLBACK
    assert resolution.pr is fallback


def test_conflicting_duplicate_metadata_fails_closed_regardless_of_order() -> None:
    upstream = _pr(11, "feat/issue-42-task-a")
    conflicting = _pr(
        11,
        "feat/issue-42-task-a",
        cross_repository=None,
    )

    for ordered in permutations((upstream, conflicting)):
        resolution = TaskBranchResolver(ordered).resolve(
            42, "task-a", CanonicalBranchState.ABSENT
        )
        assert resolution.source is ResolutionSource.CANONICAL
        assert resolution.pr is None
        assert not resolution.allows(BranchCapability.FETCH_MERGE)


def test_indeterminate_canonical_state_never_enables_operational_capability() -> None:
    fallback = _pr(11, "feat/issue-42-task-a")
    resolution = TaskBranchResolver((fallback,)).resolve(
        42, "task-a", CanonicalBranchState.INDETERMINATE
    )

    assert resolution.branch_name == "task/issue-42-task-a"
    assert resolution.source is ResolutionSource.CANONICAL
    assert resolution.pr is None
    assert not resolution.allows(BranchCapability.FETCH_MERGE)
    assert not resolution.allows(BranchCapability.LINK_PR)
    assert not resolution.allows(BranchCapability.DELETE)
    assert not resolution.allows(BranchCapability.VERIFY_MERGED)


def test_canonical_pr_metadata_is_not_reselected_from_same_head_fork() -> None:
    upstream = _pr(10, "task/issue-42-task-a")
    fork = _pr(
        99,
        "task/issue-42-task-a",
        cross_repository=True,
    )

    for ordered in permutations((fork, upstream)):
        resolution = TaskBranchResolver(ordered).resolve(
            42, "task-a", CanonicalBranchState.PRESENT
        )
        assert resolution.pr is upstream


def test_merge_receipt_uses_issue_identity_and_immutable_fetched_oid() -> None:
    resolution = TaskBranchResolver((_pr(11, "feat/issue-42-task-a"),)).resolve(
        42, "task-a", CanonicalBranchState.ABSENT
    )

    receipt = TaskMergeReceipt.from_resolution(resolution, "a" * 40)

    assert receipt.issue_number == 42
    assert receipt.branch_name == "feat/issue-42-task-a"
    assert receipt.fetched_commit_oid == "a" * 40
    assert receipt.source is ResolutionSource.PR_FALLBACK
    assert receipt.allows(BranchCapability.VERIFY_MERGED)
    assert not receipt.allows(BranchCapability.DELETE)


def test_merge_receipt_rejects_invalid_oid_on_every_construction_path() -> None:
    with pytest.raises(ValueError, match="invalid fetched commit OID"):
        TaskMergeReceipt(
            issue_number=42,
            branch_name="feat/issue-42-task-a",
            fetched_commit_oid="not-an-oid",
            source=ResolutionSource.PR_FALLBACK,
        )


def _source(fake_forge, open_prs: tuple[PrRecord, ...] = (), tmp_path=None):
    from pathlib import Path

    from orchestune.integrator.task_branch_source import TaskBranchSource

    root = tmp_path if tmp_path is not None else Path(".")
    return TaskBranchSource(root, fake_forge, TaskBranchResolver(open_prs))


def _task(issue_number: int = 42, subtask_id: str = "task-a"):
    from orchestune.models import Task

    return Task(
        issue_number=issue_number,
        subtask_id=subtask_id,
        footprint=(),
        symbols=(),
        risk=False,
        priority="normal",
        progress_partial=False,
        status_labels=(),
        created_at="2026-12-01T00:00:00Z",
    )


def _merged_pr(
    number: int = 200,
    head_ref: str = "task/issue-42-task-a",
    *,
    base_ref: str = "parent/issue-100",
    merged_at: str = "2026-12-01T12:00:00Z",
    merge_commit_oid: str = "b" * 40,
    cross_repository: bool | None = False,
    closes: tuple[int, ...] = (42,),
    closing_known: bool = True,
) -> PrRecord:
    return PrRecord(
        number=number,
        head_ref=head_ref,
        changed_files=(),
        state="MERGED",
        base_ref=base_ref,
        merged_at=merged_at,
        merge_commit_oid=merge_commit_oid,
        is_cross_repository=cross_repository,
        closes_issue_numbers=closes,
        closing_references_known=closing_known,
    )


def _parent_issue(issue_number: int = 42, parent_number: int | None = 100):
    from orchestune.models import IssueRecord

    return IssueRecord(
        number=issue_number,
        title="child",
        body="",
        state="OPEN",
        labels=("status:done",),
        created_at="2026-12-01T00:00:00Z",
        parent={"number": parent_number} if parent_number is not None else None,
    )


def test_resolve_and_fetch_absent_branch_with_verified_merged_pr(
    tmp_path, fake_forge
) -> None:
    import subprocess
    from unittest.mock import patch

    from orchestune.integrator import task_branch_source

    fake_forge.branch_exists.return_value = False
    fake_forge.get_issue.return_value = _parent_issue(42, 100)
    merged = _merged_pr()
    fake_forge.list_merged_prs_for_base.return_value = [merged]
    fake_forge.get_issue_last_reopened_at.return_value = None
    fake_forge.is_merge_commit_reachable_from.return_value = True

    src = _source(fake_forge, (), tmp_path)
    with patch.object(
        task_branch_source,
        "fetch_remote_branch",
        autospec=True,
        side_effect=subprocess.CalledProcessError(1, ["fetch"], stderr=b"missing"),
    ):
        resolution, already_merged, source_sha, error = src.resolve_and_fetch(
            _task(), "origin/parent/issue-100"
        )

    assert resolution is not None
    assert resolution.source is ResolutionSource.PR_FALLBACK
    assert resolution.canonical_state is CanonicalBranchState.ABSENT
    assert resolution.pr is merged
    assert resolution.allows(BranchCapability.FETCH_MERGE)
    assert not resolution.allows(BranchCapability.DELETE)
    assert already_merged is True
    assert source_sha == "b" * 40
    assert error == ""


def test_resolve_and_fetch_absent_branch_selects_latest_post_reopen_reachable_pr(
    tmp_path, fake_forge
) -> None:
    import subprocess
    from unittest.mock import patch

    from orchestune.integrator import task_branch_source

    fake_forge.branch_exists.return_value = False
    fake_forge.get_issue.return_value = _parent_issue(42, 100)
    fake_forge.get_issue_last_reopened_at.return_value = "2026-12-01T10:00:00Z"
    pre_reopen = _merged_pr(
        198, merged_at="2026-12-01T09:00:00Z", merge_commit_oid="1" * 40
    )
    earlier = _merged_pr(
        199, merged_at="2026-12-01T11:00:00Z", merge_commit_oid="2" * 40
    )
    latest = _merged_pr(
        200, merged_at="2026-12-01T12:00:00Z", merge_commit_oid="3" * 40
    )
    fake_forge.list_merged_prs_for_base.return_value = [pre_reopen, latest, earlier]
    fake_forge.is_merge_commit_reachable_from.return_value = True

    src = _source(fake_forge, (), tmp_path)
    with patch.object(
        task_branch_source,
        "fetch_remote_branch",
        autospec=True,
        side_effect=subprocess.CalledProcessError(1, ["fetch"], stderr=b"missing"),
    ):
        resolution, already_merged, source_sha, error = src.resolve_and_fetch(
            _task(), "parent/issue-100"
        )

    assert resolution is not None
    assert resolution.pr is latest
    assert already_merged is True
    assert source_sha == "3" * 40
    assert error == ""


@pytest.mark.parametrize(
    ("merged_at", "reopened_at"),
    [
        ("2026-12-01T09:00:00Z", "2026-12-01T10:00:00Z"),
        ("2026-12-01T10:00:00Z", "2026-12-01T10:00:00Z"),
        ("not-a-timestamp", None),
        ("2026-12-01T12:00:00Z", "invalid-reopen"),
    ],
)
def test_resolve_and_fetch_absent_branch_fails_closed_on_reopen_or_bad_timestamp(
    tmp_path, fake_forge, merged_at: str, reopened_at: str | None
) -> None:
    import subprocess
    from unittest.mock import patch

    from orchestune.integrator import task_branch_source

    fake_forge.branch_exists.return_value = False
    fake_forge.get_issue.return_value = _parent_issue(42, 100)
    fake_forge.get_issue_last_reopened_at.return_value = reopened_at
    fake_forge.list_merged_prs_for_base.return_value = [_merged_pr(merged_at=merged_at)]
    fake_forge.is_merge_commit_reachable_from.return_value = True

    src = _source(fake_forge, (), tmp_path)
    with patch.object(
        task_branch_source,
        "fetch_remote_branch",
        autospec=True,
        side_effect=subprocess.CalledProcessError(1, ["fetch"], stderr=b"missing"),
    ):
        resolution, already_merged, source_sha, _error = src.resolve_and_fetch(
            _task(), "parent/issue-100"
        )

    assert resolution is None
    assert already_merged is False
    assert source_sha is None


def test_resolve_and_fetch_absent_branch_fails_closed_when_not_reachable(
    tmp_path, fake_forge
) -> None:
    import subprocess
    from unittest.mock import patch

    from orchestune.integrator import task_branch_source

    fake_forge.branch_exists.return_value = False
    fake_forge.get_issue.return_value = _parent_issue(42, 100)
    fake_forge.list_merged_prs_for_base.return_value = [_merged_pr()]
    fake_forge.is_merge_commit_reachable_from.return_value = False

    src = _source(fake_forge, (), tmp_path)
    with patch.object(
        task_branch_source,
        "fetch_remote_branch",
        autospec=True,
        side_effect=subprocess.CalledProcessError(1, ["fetch"], stderr=b"missing"),
    ):
        resolution, already_merged, source_sha, _error = src.resolve_and_fetch(
            _task(), "parent/issue-100"
        )

    assert resolution is None
    assert already_merged is False
    assert source_sha is None


@pytest.mark.parametrize(
    "failing_method",
    [
        "get_issue",
        "list_merged_prs_for_base",
        "get_issue_last_reopened_at",
        "is_merge_commit_reachable_from",
    ],
)
def test_resolve_and_fetch_absent_branch_fails_closed_on_forge_errors(
    tmp_path, fake_forge, failing_method: str
) -> None:
    import subprocess
    from unittest.mock import patch

    from orchestune.integrator import task_branch_source

    fake_forge.branch_exists.return_value = False
    fake_forge.get_issue.return_value = _parent_issue(42, 100)
    fake_forge.list_merged_prs_for_base.return_value = [_merged_pr()]
    fake_forge.get_issue_last_reopened_at.return_value = None
    fake_forge.is_merge_commit_reachable_from.return_value = True
    getattr(fake_forge, failing_method).side_effect = RuntimeError("forge down")

    src = _source(fake_forge, (), tmp_path)
    with patch.object(
        task_branch_source,
        "fetch_remote_branch",
        autospec=True,
        side_effect=subprocess.CalledProcessError(1, ["fetch"], stderr=b"missing"),
    ):
        resolution, already_merged, source_sha, _error = src.resolve_and_fetch(
            _task(), "parent/issue-100"
        )

    assert resolution is None
    assert already_merged is False
    assert source_sha is None


@pytest.mark.parametrize(
    ("parent_number", "base_branch"),
    [
        (None, "parent/issue-100"),
        (999, "parent/issue-100"),
        (100, "main"),
    ],
)
def test_resolve_and_fetch_absent_branch_fails_closed_on_reparent_or_base_mismatch(
    tmp_path, fake_forge, parent_number: int | None, base_branch: str
) -> None:
    import subprocess
    from unittest.mock import patch

    from orchestune.integrator import task_branch_source

    fake_forge.branch_exists.return_value = False
    fake_forge.get_issue.return_value = _parent_issue(42, parent_number)

    src = _source(fake_forge, (), tmp_path)
    with patch.object(
        task_branch_source,
        "fetch_remote_branch",
        autospec=True,
        side_effect=subprocess.CalledProcessError(1, ["fetch"], stderr=b"missing"),
    ):
        resolution, already_merged, source_sha, _error = src.resolve_and_fetch(
            _task(), base_branch
        )

    assert resolution is None
    assert already_merged is False
    assert source_sha is None
    fake_forge.list_merged_prs_for_base.assert_not_called()


@pytest.mark.parametrize(
    "bad_pr",
    [
        _merged_pr(merge_commit_oid=""),
        _merged_pr(merge_commit_oid="not-an-oid"),
        _merged_pr(cross_repository=None),
        _merged_pr(cross_repository=True),
        _merged_pr(closes=(999,)),
        _merged_pr(closes=(), closing_known=False),
    ],
)
def test_resolve_and_fetch_absent_branch_fails_closed_on_metadata_defects(
    tmp_path, fake_forge, bad_pr: PrRecord
) -> None:
    import subprocess
    from unittest.mock import patch

    from orchestune.integrator import task_branch_source

    fake_forge.branch_exists.return_value = False
    fake_forge.get_issue.return_value = _parent_issue(42, 100)
    fake_forge.list_merged_prs_for_base.return_value = [bad_pr]
    fake_forge.is_merge_commit_reachable_from.return_value = True

    src = _source(fake_forge, (), tmp_path)
    with patch.object(
        task_branch_source,
        "fetch_remote_branch",
        autospec=True,
        side_effect=subprocess.CalledProcessError(1, ["fetch"], stderr=b"missing"),
    ):
        resolution, already_merged, source_sha, _error = src.resolve_and_fetch(
            _task(), "parent/issue-100"
        )

    assert resolution is None
    assert already_merged is False
    assert source_sha is None


def test_resolve_and_fetch_absent_branch_fails_closed_when_uncertain_coexists(
    tmp_path, fake_forge
) -> None:
    import subprocess
    from unittest.mock import patch

    from orchestune.integrator import task_branch_source

    fake_forge.branch_exists.return_value = False
    fake_forge.get_issue.return_value = _parent_issue(42, 100)
    valid = _merged_pr(200)
    uncertain = _merged_pr(201, closes=(999,))
    fake_forge.list_merged_prs_for_base.return_value = [valid, uncertain]
    fake_forge.is_merge_commit_reachable_from.return_value = True

    src = _source(fake_forge, (), tmp_path)
    with patch.object(
        task_branch_source,
        "fetch_remote_branch",
        autospec=True,
        side_effect=subprocess.CalledProcessError(1, ["fetch"], stderr=b"missing"),
    ):
        resolution, already_merged, source_sha, _error = src.resolve_and_fetch(
            _task(), "parent/issue-100"
        )

    assert resolution is None
    assert already_merged is False
    assert source_sha is None


@pytest.mark.parametrize("recheck", [True, RuntimeError("indeterminate")])
def test_resolve_and_fetch_absent_branch_fails_closed_on_toctou_reappear(
    tmp_path, fake_forge, recheck: bool | Exception
) -> None:
    import subprocess
    from unittest.mock import patch

    from orchestune.integrator import task_branch_source

    fake_forge.branch_exists.side_effect = [False, False, recheck]
    fake_forge.get_issue.return_value = _parent_issue(42, 100)
    fake_forge.list_merged_prs_for_base.return_value = [_merged_pr()]
    fake_forge.is_merge_commit_reachable_from.return_value = True

    src = _source(fake_forge, (), tmp_path)
    with patch.object(
        task_branch_source,
        "fetch_remote_branch",
        autospec=True,
        side_effect=subprocess.CalledProcessError(1, ["fetch"], stderr=b"missing"),
    ):
        resolution, already_merged, source_sha, _error = src.resolve_and_fetch(
            _task(), "parent/issue-100"
        )

    assert resolution is None
    assert already_merged is False
    assert source_sha is None


@pytest.mark.parametrize("legacy_state", [True, RuntimeError("indeterminate")])
def test_resolve_and_fetch_absent_branch_fails_closed_when_legacy_not_absent(
    tmp_path, fake_forge, legacy_state: bool | Exception
) -> None:
    import subprocess
    from unittest.mock import patch

    from orchestune.integrator import task_branch_source

    fake_forge.branch_exists.side_effect = [False, legacy_state]
    fake_forge.get_issue.return_value = _parent_issue(42, 100)
    fake_forge.list_merged_prs_for_base.return_value = [_merged_pr()]
    fake_forge.is_merge_commit_reachable_from.return_value = True

    src = _source(fake_forge, (), tmp_path)
    with patch.object(
        task_branch_source,
        "fetch_remote_branch",
        autospec=True,
        side_effect=subprocess.CalledProcessError(1, ["fetch"], stderr=b"missing"),
    ):
        resolution, already_merged, source_sha, _error = src.resolve_and_fetch(
            _task(), "parent/issue-100"
        )

    assert resolution is None
    assert already_merged is False
    assert source_sha is None
    fake_forge.list_merged_prs_for_base.assert_not_called()


@pytest.mark.parametrize(
    ("head_state", "expect_merged"),
    [
        (False, True),
        (True, False),
        (RuntimeError("indeterminate"), False),
    ],
)
def test_resolve_and_fetch_absent_branch_checks_noncanonical_pr_head_absence(
    tmp_path, fake_forge, head_state: bool | Exception, expect_merged: bool
) -> None:
    import subprocess
    from unittest.mock import patch

    from orchestune.integrator import task_branch_source

    fake_forge.branch_exists.side_effect = [False, False, False, head_state]
    fake_forge.get_issue.return_value = _parent_issue(42, 100)
    fake_forge.list_merged_prs_for_base.return_value = [
        _merged_pr(head_ref="codex/issue-42-task-a")
    ]
    fake_forge.is_merge_commit_reachable_from.return_value = True

    src = _source(fake_forge, (), tmp_path)
    with patch.object(
        task_branch_source,
        "fetch_remote_branch",
        autospec=True,
        side_effect=subprocess.CalledProcessError(1, ["fetch"], stderr=b"missing"),
    ):
        resolution, already_merged, source_sha, _error = src.resolve_and_fetch(
            _task(), "parent/issue-100"
        )

    if expect_merged:
        assert resolution is not None
        assert already_merged is True
        assert source_sha == "b" * 40
    else:
        assert resolution is None
        assert already_merged is False
        assert source_sha is None


def test_resolve_and_fetch_absent_branch_fails_closed_when_ambiguous_open_prs_exist(
    tmp_path, fake_forge
) -> None:
    import subprocess
    from unittest.mock import patch

    from orchestune.integrator import task_branch_source

    open_prs = (
        _pr(10, "feat/issue-42-task-a"),
        _pr(11, "fix/issue-42-task-a"),
    )
    fake_forge.branch_exists.return_value = False
    fake_forge.get_issue.return_value = _parent_issue(42, 100)
    fake_forge.list_merged_prs_for_base.return_value = [_merged_pr()]
    fake_forge.is_merge_commit_reachable_from.return_value = True

    src = _source(fake_forge, open_prs, tmp_path)
    with patch.object(
        task_branch_source,
        "fetch_remote_branch",
        autospec=True,
        side_effect=subprocess.CalledProcessError(1, ["fetch"], stderr=b"missing"),
    ):
        resolution, already_merged, source_sha, _error = src.resolve_and_fetch(
            _task(), "parent/issue-100"
        )

    assert resolution is None
    assert already_merged is False
    assert source_sha is None
    fake_forge.list_merged_prs_for_base.assert_not_called()


def test_resolve_and_fetch_present_branch_does_not_list_merged_prs(
    tmp_path, fake_forge
) -> None:
    import subprocess
    from unittest.mock import patch

    from orchestune.integrator import task_branch_source

    fake_forge.branch_exists.return_value = True
    fake_forge.get_current_branch_tip_sha_if_merged_into.return_value = "a" * 40

    src = _source(fake_forge, (), tmp_path)
    with patch.object(
        task_branch_source,
        "fetch_remote_branch",
        autospec=True,
        side_effect=subprocess.CalledProcessError(1, ["fetch"], stderr=b"missing"),
    ):
        resolution, already_merged, source_sha, error = src.resolve_and_fetch(
            _task(), "parent/issue-100"
        )

    assert resolution is not None
    assert already_merged is True
    assert source_sha == "a" * 40
    assert error == ""
    fake_forge.list_merged_prs_for_base.assert_not_called()


def test_resolve_and_fetch_prefers_open_fallback_pr_over_merged_prs(
    tmp_path, fake_forge
) -> None:
    import subprocess
    from unittest.mock import patch

    from orchestune.integrator import task_branch_source

    open_fallback = _pr(11, "feat/issue-42-task-a")
    fake_forge.branch_exists.return_value = False

    def fetch(_root, branch: str) -> str:
        if branch == open_fallback.head_ref:
            return f"origin/{branch}"
        raise subprocess.CalledProcessError(1, ["fetch"], stderr=b"missing")

    src = _source(fake_forge, (open_fallback,), tmp_path)
    with (
        patch.object(
            task_branch_source,
            "fetch_remote_branch",
            autospec=True,
            side_effect=fetch,
        ),
        patch.object(
            task_branch_source,
            "resolve_commit_sha",
            autospec=True,
            return_value="c" * 40,
        ),
    ):
        resolution, already_merged, source_sha, error = src.resolve_and_fetch(
            _task(), "parent/issue-100"
        )

    assert resolution is not None
    assert resolution.pr is open_fallback
    assert already_merged is False
    assert source_sha == "c" * 40
    assert error == ""
    fake_forge.list_merged_prs_for_base.assert_not_called()


def test_merge_task_if_needed_skips_rollback_when_absent_branch_already_merged(
    tmp_path, fake_forge
) -> None:
    import subprocess
    from unittest.mock import patch

    from orchestune.integrator import pr as integrator_pr
    from orchestune.integrator import task_branch_source
    from orchestune.integrator.git_ops import IntegrationMerger

    merger = IntegrationMerger(
        tmp_path,
        tmp_path,
        ["echo", "1"],
        fake_forge,
        branch_resolver=TaskBranchResolver(()),
    )
    fake_forge.branch_exists.return_value = False
    fake_forge.get_issue.return_value = _parent_issue(42, 100)
    fake_forge.list_merged_prs_for_base.return_value = [_merged_pr()]
    fake_forge.get_issue_last_reopened_at.return_value = None
    fake_forge.is_merge_commit_reachable_from.return_value = True

    merged: list[str] = []
    failed: list[str] = []
    failed_reasons: dict[str, str] = {}
    unavailable: set[str] = set()
    task = _task(issue_number=42, subtask_id="task-a")
    with (
        patch.object(
            task_branch_source,
            "fetch_remote_branch",
            autospec=True,
            side_effect=subprocess.CalledProcessError(1, ["fetch"], stderr=b"missing"),
        ),
        patch.object(integrator_pr, "handle_merge_failure") as handle_failure,
    ):
        merger._merge_task_if_needed(
            task,
            "origin/parent/issue-100",
            True,
            merged,
            failed,
            failed_reasons,
            unavailable,
        )

    assert merged == ["task-a"]
    assert failed == []
    assert 42 in merger.merged_task_proofs
    assert merger.merged_task_proofs[42].source_sha == "b" * 40
    handle_failure.assert_not_called()
