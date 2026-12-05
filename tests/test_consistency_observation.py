from __future__ import annotations

from datetime import timedelta

from orchestune.consistency import (
    ConsistencyScope,
    ObservationCertainty,
)
from orchestune.consistency.observation import (
    EXECUTION_KIND_LOCAL,
    EXECUTION_KIND_NONE,
    FACT_BRANCH_EXISTS,
    FACT_BRANCH_NAME,
    FACT_CHILD_ISSUE_NUMBERS,
    FACT_EXECUTION_COUNT,
    FACT_EXECUTION_KIND,
    FACT_EXECUTION_PID,
    FACT_EXECUTION_PROCESS_ALIVE,
    FACT_FORGE_REACHABLE,
    FACT_ISSUE_COUNT,
    FACT_ISSUE_LABELS,
    FACT_ISSUE_NUMBER,
    FACT_ISSUE_STATE,
    FACT_ISSUE_STATUS_LABELS,
    FACT_PARENT_ISSUE_NUMBER,
    FACT_PARENT_STATE,
    FACT_PULL_REQUEST_BASE_REF,
    FACT_PULL_REQUEST_COUNT,
    FACT_PULL_REQUEST_HEAD_REF,
    FACT_PULL_REQUEST_NUMBER,
    FACT_PULL_REQUEST_STATE,
    FACT_WORKTREE_EXISTS,
    FACT_WORKTREE_PATH,
    ForgeSnapshot,
)
from orchestune.models import IssueRecord
from tests.consistency_observation_support import (  # noqa: F401
    FETCHED_AT,
    NOW,
    REPOSITORY_ID,
    FakeExternalProbe,
    FakeForgeProbe,
    FakeGitProbe,
    FakeProcessProbe,
    FakeWorktreeProbe,
    RecordingProbe,
    _clock,
    _collector,
    _execution,
    _fact,
    _full_inputs,
    _issue,
    _pr,
    _scoped,
    _task_fact,
)

# --------------------------------------------------------------------------
# Happy path: explicit identifiers link issue, execution, branch/worktree, PR
# --------------------------------------------------------------------------


def test_task_observation_links_issue_execution_branch_worktree_and_pr() -> None:
    snapshot = ForgeSnapshot(
        issues=(_issue(703),),
        pull_requests=(_pr(720, "claude/issue-703"),),
        fetched_at=FETCHED_AT,
    )
    collector = _collector(
        git_probe=FakeGitProbe({"claude/issue-703"}),
        worktree_probe=FakeWorktreeProbe({"worktrees/703"}),
        process_probe=FakeProcessProbe({4_204_242}),
    )

    state = collector.collect(forge=snapshot, executions=(_execution(703),))

    assert state.repository_id == REPOSITORY_ID
    assert state.observed_at == NOW
    assert _task_fact(state, 703, FACT_ISSUE_NUMBER).value == 703
    assert _task_fact(state, 703, FACT_ISSUE_STATE).value == "OPEN"
    assert _task_fact(state, 703, FACT_ISSUE_STATUS_LABELS).value == (
        "status:in-progress",
    )
    assert _task_fact(state, 703, FACT_EXECUTION_KIND).value == EXECUTION_KIND_LOCAL
    assert _task_fact(state, 703, FACT_EXECUTION_PID).value == 4_204_242
    assert _task_fact(state, 703, FACT_EXECUTION_PROCESS_ALIVE).value is True
    assert _task_fact(state, 703, FACT_BRANCH_NAME).value == "claude/issue-703"
    assert _task_fact(state, 703, FACT_BRANCH_EXISTS).value is True
    assert _task_fact(state, 703, FACT_WORKTREE_PATH).value == "worktrees/703"
    assert _task_fact(state, 703, FACT_WORKTREE_EXISTS).value is True
    assert _task_fact(state, 703, FACT_PULL_REQUEST_NUMBER).value == 720
    assert _task_fact(state, 703, FACT_PULL_REQUEST_STATE).value == "OPEN"
    assert _task_fact(state, 703, FACT_PULL_REQUEST_HEAD_REF).value == (
        "claude/issue-703"
    )
    assert _task_fact(state, 703, FACT_PULL_REQUEST_BASE_REF).value == (
        "parent/issue-700"
    )
    for name in (
        FACT_ISSUE_STATE,
        FACT_EXECUTION_PROCESS_ALIVE,
        FACT_BRANCH_EXISTS,
        FACT_PULL_REQUEST_NUMBER,
    ):
        assert (
            _task_fact(state, 703, name).certainty is ObservationCertainty.KNOWN
        ), name


def test_repository_scope_summarises_the_reused_snapshot() -> None:
    snapshot = ForgeSnapshot(
        issues=(_issue(703), _issue(704)),
        pull_requests=(_pr(720, "claude/issue-703"),),
        fetched_at=FETCHED_AT,
        issues_complete=True,
        pull_requests_complete=True,
    )
    state = _collector().collect(forge=snapshot, executions=(_execution(703),))

    repo = ConsistencyScope.REPOSITORY
    assert _fact(state, repo, None, FACT_FORGE_REACHABLE).value is True
    for name, value in ((FACT_ISSUE_COUNT, 2), (FACT_PULL_REQUEST_COUNT, 1)):
        count = _fact(state, repo, None, name)
        assert count.value == value
        assert count.certainty is ObservationCertainty.KNOWN
    assert _fact(state, repo, None, FACT_EXECUTION_COUNT).value == 1


def test_parent_scope_groups_children_by_explicit_parent_identifier() -> None:
    parent = {"number": 700, "state": "OPEN"}
    snapshot = ForgeSnapshot(
        issues=(_issue(703, parent=parent), _issue(704, parent=parent)),
        fetched_at=FETCHED_AT,
        issues_complete=True,
    )
    state = _collector().collect(forge=snapshot)

    children = _fact(state, ConsistencyScope.PARENT, "700", FACT_CHILD_ISSUE_NUMBERS)
    assert children.value == (703, 704)
    assert children.certainty is ObservationCertainty.KNOWN
    assert (
        _fact(state, ConsistencyScope.PARENT, "700", FACT_PARENT_STATE).value == "OPEN"
    )
    assert _task_fact(state, 703, FACT_PARENT_ISSUE_NUMBER).value == 700


def test_children_from_a_label_filtered_snapshot_stay_uncertain() -> None:
    """`IssuesByStatus.all()` covers six status labels, so a child that is (say)
    `status:blocked-human-review` is simply not in it. The observed children are
    kept as evidence, but must not read as the parent's complete child list."""
    parent = {"number": 700, "state": "OPEN"}
    snapshot = ForgeSnapshot(
        issues=(_issue(703, parent=parent),), fetched_at=FETCHED_AT
    )

    state = _collector().collect(forge=snapshot)

    children = _fact(state, ConsistencyScope.PARENT, "700", FACT_CHILD_ISSUE_NUMBERS)
    assert children.certainty is ObservationCertainty.UNKNOWN
    assert children.value == (703,)
    assert children.diagnostics == (
        "the reused Issue snapshot is filtered, so these are the children "
        "observed in it, not necessarily every child",
    )


def test_conflicting_versions_of_one_issue_are_unknown_per_field() -> None:
    """`IssuesByStatus.all()` concatenates six separately fetched label lists,
    so an Issue that transitions between those requests appears twice."""
    snapshot = ForgeSnapshot(
        issues=(
            _issue(703, labels=("priority:high", "status:in-progress")),
            _issue(703, labels=("priority:high", "status:done"), state="CLOSED"),
        ),
        fetched_at=FETCHED_AT,
    )

    state = _collector().collect(forge=snapshot)

    for name in (FACT_ISSUE_STATE, FACT_ISSUE_LABELS, FACT_ISSUE_STATUS_LABELS):
        fact = _task_fact(state, 703, name)
        assert fact.certainty is ObservationCertainty.UNKNOWN, name
        assert fact.value is None, name
        assert fact.diagnostics == (
            "the reused Forge snapshot holds 2 versions of issue #703 that "
            "disagree on labels, state",
        ), name
    # A field the versions agree on is still known — the conflict clouds only
    # what actually conflicts.
    parent = _task_fact(state, 703, FACT_PARENT_ISSUE_NUMBER)
    assert parent.certainty is ObservationCertainty.KNOWN
    assert _task_fact(state, 703, FACT_ISSUE_NUMBER).value == 703


def test_repeated_identical_issue_records_stay_known() -> None:
    """An Issue carrying two of the queried labels is fetched twice unchanged;
    that is a repeat, not a conflict."""
    issue = _issue(703, labels=("status:done", "status:not-needed"), state="CLOSED")
    snapshot = ForgeSnapshot(issues=(issue, issue), fetched_at=FETCHED_AT)

    state = _collector().collect(forge=snapshot)

    issue_state = _task_fact(state, 703, FACT_ISSUE_STATE)
    assert issue_state.certainty is ObservationCertainty.KNOWN
    assert issue_state.value == "CLOSED"
    assert _fact(state, ConsistencyScope.REPOSITORY, None, FACT_ISSUE_COUNT).value == 1


def test_conflicting_versions_do_not_depend_on_input_order() -> None:
    versions = (
        _issue(703, parent={"number": 700, "state": "OPEN"}),
        _issue(703, parent={"number": 701, "state": "OPEN"}, state="CLOSED"),
    )
    first = _collector().collect(
        forge=ForgeSnapshot(issues=versions, fetched_at=FETCHED_AT)
    )
    second = _collector().collect(
        forge=ForgeSnapshot(issues=tuple(reversed(versions)), fetched_at=FETCHED_AT)
    )

    assert first == second
    # A child that disagrees with itself about its parent contributes no link.
    assert [s.scope for s in first.observations] == [
        ConsistencyScope.REPOSITORY,
        ConsistencyScope.TASK,
    ]


def test_conflicting_child_declared_parent_states_are_unknown() -> None:
    """Children are read over several requests, so a parent that transitions
    mid-fetch is declared twice; picking one silently would be a guess."""
    snapshot = ForgeSnapshot(
        issues=(
            _issue(703, parent={"number": 700, "state": "OPEN"}),
            _issue(704, parent={"number": 700, "state": "CLOSED"}),
        ),
        fetched_at=FETCHED_AT,
        issues_complete=True,
    )

    state = _collector().collect(forge=snapshot)

    parent_state = _fact(state, ConsistencyScope.PARENT, "700", FACT_PARENT_STATE)
    assert parent_state.certainty is ObservationCertainty.UNKNOWN
    assert parent_state.value is None
    assert parent_state.diagnostics == (
        "ambiguous parent state for issue 700: children declare 'CLOSED', 'OPEN'",
    )


def test_one_child_seeing_two_parent_states_keeps_the_parent_link() -> None:
    """A parent transitioning between the sequential Issue queries leaves two
    versions of one child naming the same parent. The link is not in doubt —
    only the state is, and both states it saw are kept."""
    snapshot = ForgeSnapshot(
        issues=(
            _issue(703, parent={"number": 700, "state": "OPEN"}),
            _issue(703, parent={"number": 700, "state": "CLOSED"}),
        ),
        fetched_at=FETCHED_AT,
        issues_complete=True,
    )

    state = _collector().collect(forge=snapshot)

    parent_number = _task_fact(state, 703, FACT_PARENT_ISSUE_NUMBER)
    assert parent_number.certainty is ObservationCertainty.KNOWN
    assert parent_number.value == 700
    children = _fact(state, ConsistencyScope.PARENT, "700", FACT_CHILD_ISSUE_NUMBERS)
    assert children.value == (703,)
    parent_state = _fact(state, ConsistencyScope.PARENT, "700", FACT_PARENT_STATE)
    assert parent_state.certainty is ObservationCertainty.UNKNOWN
    assert parent_state.diagnostics == (
        "ambiguous parent state for issue 700: children declare 'CLOSED', 'OPEN'",
    )


def test_versions_disagreeing_on_which_issue_is_the_parent_drop_the_link() -> None:
    snapshot = ForgeSnapshot(
        issues=(
            _issue(703, parent={"number": 700, "state": "OPEN"}),
            _issue(703, parent={"number": 701, "state": "OPEN"}),
        ),
        fetched_at=FETCHED_AT,
        issues_complete=True,
    )

    state = _collector().collect(forge=snapshot)

    parent_number = _task_fact(state, 703, FACT_PARENT_ISSUE_NUMBER)
    assert parent_number.certainty is ObservationCertainty.UNKNOWN
    assert parent_number.value is None
    assert [s.scope for s in state.observations] == [
        ConsistencyScope.REPOSITORY,
        ConsistencyScope.TASK,
    ]


def test_conflicting_versions_of_the_parents_own_record_are_unknown() -> None:
    snapshot = ForgeSnapshot(
        issues=(
            _issue(703, parent={"number": 700, "state": "OPEN"}),
            _issue(700, labels=(), state="OPEN"),
            _issue(700, labels=(), state="CLOSED"),
        ),
        fetched_at=FETCHED_AT,
        issues_complete=True,
    )

    state = _collector().collect(forge=snapshot)

    parent_state = _fact(state, ConsistencyScope.PARENT, "700", FACT_PARENT_STATE)
    assert parent_state.certainty is ObservationCertainty.UNKNOWN
    assert parent_state.value is None
    assert parent_state.diagnostics == (
        "the reused Forge snapshot holds 2 versions of issue #700 that "
        "disagree on state",
    )


def test_children_agreeing_on_the_parent_state_stay_known() -> None:
    parent = {"number": 700, "state": "OPEN"}
    snapshot = ForgeSnapshot(
        issues=(_issue(703, parent=parent), _issue(704, parent=parent)),
        fetched_at=FETCHED_AT,
        issues_complete=True,
    )

    state = _collector().collect(forge=snapshot)

    parent_state = _fact(state, ConsistencyScope.PARENT, "700", FACT_PARENT_STATE)
    assert parent_state.certainty is ObservationCertainty.KNOWN
    assert parent_state.value == "OPEN"


def test_parent_state_prefers_the_parents_own_issue_record() -> None:
    snapshot = ForgeSnapshot(
        issues=(
            _issue(703, parent={"number": 700, "state": "OPEN"}),
            _issue(700, labels=(), state="CLOSED"),
        ),
        fetched_at=FETCHED_AT,
    )

    state = _collector().collect(forge=snapshot)

    parent_state = _fact(state, ConsistencyScope.PARENT, "700", FACT_PARENT_STATE)
    assert parent_state.value == "CLOSED"
    assert parent_state.certainty is ObservationCertainty.KNOWN


def test_a_parent_issue_record_is_not_also_observed_as_a_task() -> None:
    """A parent has no branch, worktree, or pull request of its own; observing
    it as a task would hand task invariants four invented divergences."""
    snapshot = ForgeSnapshot(
        issues=(
            _issue(703, parent={"number": 700, "state": "OPEN"}),
            _issue(700, labels=(), state="OPEN"),
        ),
        fetched_at=FETCHED_AT,
    )

    state = _collector().collect(forge=snapshot)

    assert [(s.scope.value, s.subject_id) for s in state.observations] == [
        ("repository", None),
        ("parent", "700"),
        ("task", "703"),
    ]


def test_a_parent_with_its_own_execution_is_still_observed_as_a_task() -> None:
    snapshot = ForgeSnapshot(
        issues=(
            _issue(703, parent={"number": 700, "state": "OPEN"}),
            _issue(700, labels=(), state="OPEN"),
        ),
        fetched_at=FETCHED_AT,
    )

    state = _collector().collect(forge=snapshot, executions=(_execution(700),))

    assert _task_fact(state, 700, FACT_EXECUTION_KIND).value == EXECUTION_KIND_LOCAL


def test_a_legacy_child_declaring_its_parent_in_the_body_is_linked() -> None:
    """Forges without a relationship API keep the link in the Footprint fence;
    reading only `issue.parent` there would invent "this task has no parent"."""
    body = "## Footprint\n```yaml\nsubtask_id: observed-state\nparent_issue_number: 700\n```\n"
    issue = IssueRecord(
        number=703,
        title="task 703",
        body=body,
        labels=("status:in-progress",),
        created_at="2026-08-28T00:00:00Z",
    )
    snapshot = ForgeSnapshot(issues=(issue,), fetched_at=FETCHED_AT)

    state = _collector().collect(forge=snapshot)

    assert _task_fact(state, 703, FACT_PARENT_ISSUE_NUMBER).value == 700
    assert _fact(
        state, ConsistencyScope.PARENT, "700", FACT_CHILD_ISSUE_NUMBERS
    ).value == (703,)


def test_parent_state_is_unknown_when_no_record_declares_it() -> None:
    snapshot = ForgeSnapshot(
        issues=(_issue(703, parent={"number": 700}),), fetched_at=FETCHED_AT
    )

    state = _collector().collect(forge=snapshot)

    parent_state = _fact(state, ConsistencyScope.PARENT, "700", FACT_PARENT_STATE)
    assert parent_state.certainty is ObservationCertainty.UNKNOWN
    assert parent_state.value is None
    assert parent_state.diagnostics == (
        "issue #700 is not present in the reused Forge snapshot",
    )


def test_a_parent_payload_without_a_usable_number_is_ignored() -> None:
    snapshot = ForgeSnapshot(
        issues=(_issue(703, parent={"number": "700", "state": "OPEN"}),),
        fetched_at=FETCHED_AT,
    )

    state = _collector().collect(forge=snapshot)

    assert [s.scope for s in state.observations] == [
        ConsistencyScope.REPOSITORY,
        ConsistencyScope.TASK,
    ]
    parent = _task_fact(state, 703, FACT_PARENT_ISSUE_NUMBER)
    assert parent.value is None
    assert parent.certainty is ObservationCertainty.KNOWN


def test_task_without_execution_reports_a_known_absence() -> None:
    snapshot = ForgeSnapshot(issues=(_issue(703),), fetched_at=FETCHED_AT)
    state = _collector().collect(forge=snapshot)

    kind = _task_fact(state, 703, FACT_EXECUTION_KIND)
    assert kind.value == EXECUTION_KIND_NONE
    assert kind.certainty is ObservationCertainty.KNOWN


# --------------------------------------------------------------------------
# Freshness
# --------------------------------------------------------------------------


def test_stale_snapshot_degrades_certainty_and_preserves_fetch_time() -> None:
    snapshot = ForgeSnapshot(
        issues=(_issue(703),),
        pull_requests=(_pr(720, "claude/issue-703"),),
        fetched_at=NOW - timedelta(minutes=30),
    )
    collector = _collector(freshness_budget=timedelta(minutes=5))

    state = collector.collect(forge=snapshot, executions=(_execution(703),))

    issue_state = _task_fact(state, 703, FACT_ISSUE_STATE)
    assert issue_state.certainty is ObservationCertainty.STALE
    assert issue_state.observed_at == NOW - timedelta(minutes=30)
    assert issue_state.value == "OPEN"
    assert (
        _task_fact(state, 703, FACT_PULL_REQUEST_NUMBER).certainty
        is ObservationCertainty.STALE
    )
    # Freshness applies to Forge-derived facts only; run-state facts stay known.
    assert (
        _task_fact(state, 703, FACT_EXECUTION_PID).certainty
        is ObservationCertainty.KNOWN
    )


def test_fresh_snapshot_within_budget_stays_known() -> None:
    snapshot = ForgeSnapshot(issues=(_issue(703),), fetched_at=FETCHED_AT)
    collector = _collector(freshness_budget=timedelta(minutes=5))

    state = collector.collect(forge=snapshot)

    issue_state = _task_fact(state, 703, FACT_ISSUE_STATE)
    assert issue_state.certainty is ObservationCertainty.KNOWN
    assert issue_state.observed_at == FETCHED_AT


def test_snapshot_without_fetch_time_is_not_treated_as_stale() -> None:
    snapshot = ForgeSnapshot(issues=(_issue(703),))
    collector = _collector(freshness_budget=timedelta(minutes=5))

    state = collector.collect(forge=snapshot)

    assert (
        _task_fact(state, 703, FACT_ISSUE_STATE).certainty is ObservationCertainty.KNOWN
    )
