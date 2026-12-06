from __future__ import annotations

import copy
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime

import pytest

from orchestune.consistency import (
    ConsistencyScope,
    ObservationCertainty,
    ObservedRepositoryState,
)
from orchestune.consistency.observation import (
    EXECUTION_KIND_CLOUD,
    EXECUTION_KIND_LOCAL,
    EXECUTION_KIND_NONE,
    EXECUTION_KIND_UNKNOWN,
    FACT_BRANCH_EXISTS,
    FACT_BRANCH_NAME,
    FACT_EXECUTION_CLAIM_ID,
    FACT_EXECUTION_CLAIM_STAGE,
    FACT_EXECUTION_COUNT,
    FACT_EXECUTION_EXTERNAL_ID,
    FACT_EXECUTION_EXTERNAL_STATUS,
    FACT_EXECUTION_KIND,
    FACT_EXECUTION_LAUNCH_PHASE,
    FACT_EXECUTION_OWNER_KIND,
    FACT_EXECUTION_PID,
    FACT_EXECUTION_PROCESS_ALIVE,
    FACT_FORGE_REACHABLE,
    FACT_ISSUE_COUNT,
    FACT_ISSUE_LABELS,
    FACT_ISSUE_STATE,
    FACT_ISSUE_STATUS_LABELS,
    FACT_PULL_REQUEST_BASE_REF,
    FACT_PULL_REQUEST_HEAD_REF,
    FACT_PULL_REQUEST_NUMBER,
    FACT_PULL_REQUEST_STATE,
    FACT_WORKTREE_EXISTS,
    FACT_WORKTREE_PATH,
    ExecutionRecord,
    ForgeSnapshot,
    ObservationCollector,
    ObservationProbes,
    build_observed_repository_state,
)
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
# Partial retrieval must not become a false absence
# --------------------------------------------------------------------------


def test_issue_missing_from_the_reused_snapshot_is_unknown_not_absent() -> None:
    snapshot = ForgeSnapshot(issues=(_issue(704),), fetched_at=FETCHED_AT)

    state = _collector().collect(forge=snapshot, executions=(_execution(703),))

    issue_state = _task_fact(state, 703, FACT_ISSUE_STATE)
    assert issue_state.certainty is ObservationCertainty.UNKNOWN
    assert issue_state.value is None
    assert any("snapshot" in note for note in issue_state.diagnostics)


def test_execution_only_task_is_still_observed() -> None:
    state = _collector().collect(executions=(_execution(703),))

    assert _task_fact(state, 703, FACT_EXECUTION_KIND).value == EXECUTION_KIND_LOCAL
    assert (
        _task_fact(state, 703, FACT_ISSUE_STATE).certainty
        is ObservationCertainty.UNKNOWN
    )


def test_branch_supplied_without_issue_or_execution_is_observed() -> None:
    state = _collector().collect(branches_by_issue={703: "claude/issue-703"})

    assert _task_fact(state, 703, FACT_BRANCH_NAME).value == "claude/issue-703"
    assert _task_fact(state, 703, FACT_EXECUTION_KIND).value == EXECUTION_KIND_NONE


# --------------------------------------------------------------------------
# Ambiguous correspondences are retained as diagnostic evidence
# --------------------------------------------------------------------------


def test_multiple_pull_requests_on_one_branch_are_unknown_with_candidates() -> None:
    snapshot = ForgeSnapshot(
        issues=(_issue(703),),
        pull_requests=(
            _pr(721, "claude/issue-703"),
            _pr(720, "claude/issue-703", state="CLOSED"),
        ),
        fetched_at=FETCHED_AT,
    )

    state = _collector().collect(forge=snapshot, executions=(_execution(703),))

    pr_number = _task_fact(state, 703, FACT_PULL_REQUEST_NUMBER)
    assert pr_number.certainty is ObservationCertainty.UNKNOWN
    assert pr_number.value is None
    assert pr_number.diagnostics == (
        "ambiguous pull request correspondence for branch "
        "'claude/issue-703': candidates 720, 721",
    )
    assert (
        _task_fact(state, 703, FACT_PULL_REQUEST_STATE).certainty
        is ObservationCertainty.UNKNOWN
    )


def test_task_without_a_match_in_a_complete_snapshot_is_a_known_absence() -> None:
    snapshot = ForgeSnapshot(
        issues=(_issue(703),),
        pull_requests=(_pr(720, "claude/issue-999"),),
        fetched_at=FETCHED_AT,
        pull_requests_complete=True,
    )

    state = _collector().collect(forge=snapshot, executions=(_execution(703),))

    pr_number = _task_fact(state, 703, FACT_PULL_REQUEST_NUMBER)
    assert pr_number.certainty is ObservationCertainty.KNOWN
    assert pr_number.value is None


def test_task_without_a_match_in_an_open_only_snapshot_is_unknown() -> None:
    """`CycleContext.prs` holds open pull requests only, so a merged or closed
    one is simply absent — that must not read as "this task has none"."""
    snapshot = ForgeSnapshot(
        issues=(_issue(703),),
        pull_requests=(_pr(720, "claude/issue-999"),),
        fetched_at=FETCHED_AT,
    )

    state = _collector().collect(forge=snapshot, executions=(_execution(703),))

    pr_number = _task_fact(state, 703, FACT_PULL_REQUEST_NUMBER)
    assert pr_number.certainty is ObservationCertainty.UNKNOWN
    assert pr_number.value is None
    assert pr_number.diagnostics == (
        "the reused pull request snapshot is filtered, so finding no match "
        "does not prove that no pull request exists",
    )
    assert (
        _task_fact(state, 703, FACT_PULL_REQUEST_STATE).certainty
        is ObservationCertainty.UNKNOWN
    )


def test_pull_request_is_unknown_when_the_branch_itself_is_unknown() -> None:
    snapshot = ForgeSnapshot(issues=(_issue(703),), fetched_at=FETCHED_AT)

    state = _collector().collect(forge=snapshot)

    assert (
        _task_fact(state, 703, FACT_BRANCH_NAME).certainty
        is ObservationCertainty.UNKNOWN
    )
    assert (
        _task_fact(state, 703, FACT_PULL_REQUEST_NUMBER).certainty
        is ObservationCertainty.UNKNOWN
    )


def test_multiple_executions_for_one_issue_are_unknown_with_candidates() -> None:
    executions = (
        _execution(703, branch="claude/issue-703-b", pid=4_200_002),
        _execution(703, branch="claude/issue-703-a", pid=4_200_001),
    )

    state = _collector(process_probe=FakeProcessProbe({4_200_001, 4_200_002})).collect(
        executions=executions
    )

    kind = _task_fact(state, 703, FACT_EXECUTION_KIND)
    assert kind.certainty is ObservationCertainty.UNKNOWN
    assert kind.value is None
    assert kind.diagnostics == (
        "ambiguous execution correspondence for issue 703: "
        "branches 'claude/issue-703-a', 'claude/issue-703-b'",
    )
    for name in (FACT_EXECUTION_PID, FACT_EXECUTION_PROCESS_ALIVE, FACT_BRANCH_NAME):
        assert _task_fact(state, 703, name).certainty is ObservationCertainty.UNKNOWN


def test_conflicting_branch_records_are_unknown_with_both_candidates() -> None:
    state = _collector().collect(
        executions=(_execution(703, branch="claude/issue-703-old"),),
        branches_by_issue={703: "claude/issue-703-new"},
    )

    branch = _task_fact(state, 703, FACT_BRANCH_NAME)
    assert branch.certainty is ObservationCertainty.UNKNOWN
    assert branch.value is None
    assert branch.diagnostics == (
        "ambiguous branch correspondence for issue 703: "
        "declared 'claude/issue-703-new', execution 'claude/issue-703-old'",
    )


def test_ambiguous_execution_does_not_probe_a_process() -> None:
    process = FakeProcessProbe({4_200_001, 4_200_002})
    executions = (_execution(703, pid=4_200_001), _execution(703, pid=4_200_002))

    _collector(process_probe=process).collect(executions=executions)

    assert process.calls == []


# --------------------------------------------------------------------------
# Probe failures degrade to unknown, never to a false absence
# --------------------------------------------------------------------------


def test_forge_probe_failure_produces_unknown_repository_and_task_facts() -> None:
    forge = FakeForgeProbe(RuntimeError("gh: API rate limit exceeded"))

    state = _collector(forge_probe=forge).collect(executions=(_execution(703),))

    reachable = _fact(state, ConsistencyScope.REPOSITORY, None, FACT_FORGE_REACHABLE)
    assert reachable.certainty is ObservationCertainty.UNKNOWN
    assert reachable.value is None
    assert reachable.diagnostics == (
        "forge probe failed: RuntimeError: gh: API rate limit exceeded",
    )
    assert (
        _fact(state, ConsistencyScope.REPOSITORY, None, FACT_ISSUE_COUNT).certainty
        is ObservationCertainty.UNKNOWN
    )
    for name in (
        FACT_ISSUE_STATE,
        FACT_PULL_REQUEST_NUMBER,
        FACT_PULL_REQUEST_HEAD_REF,
        FACT_PULL_REQUEST_BASE_REF,
    ):
        fact = _task_fact(state, 703, name)
        assert fact.certainty is ObservationCertainty.UNKNOWN
        assert fact.value is None
    # A Forge outage must not erase the locally observable execution.
    assert _task_fact(state, 703, FACT_EXECUTION_KIND).value == EXECUTION_KIND_LOCAL


def test_git_probe_failure_produces_unknown_branch_existence() -> None:
    git = FakeGitProbe(OSError("fatal: not a git repository"))

    state = _collector(git_probe=git).collect(executions=(_execution(703),))

    exists = _task_fact(state, 703, FACT_BRANCH_EXISTS)
    assert exists.certainty is ObservationCertainty.UNKNOWN
    assert exists.value is None
    assert exists.diagnostics == (
        "git probe failed: OSError: fatal: not a git repository",
    )
    # The identifier itself is still known; only its existence is not.
    assert (
        _task_fact(state, 703, FACT_BRANCH_NAME).certainty is ObservationCertainty.KNOWN
    )


def test_worktree_probe_failure_produces_unknown_existence() -> None:
    worktree = FakeWorktreeProbe(PermissionError("access denied"))

    state = _collector(worktree_probe=worktree).collect(executions=(_execution(703),))

    exists = _task_fact(state, 703, FACT_WORKTREE_EXISTS)
    assert exists.certainty is ObservationCertainty.UNKNOWN
    assert exists.value is None
    assert exists.diagnostics == (
        "worktree probe failed: PermissionError: access denied",
    )


def test_process_probe_failure_produces_unknown_liveness() -> None:
    process = FakeProcessProbe(OSError("permission denied"))

    state = _collector(process_probe=process).collect(executions=(_execution(703),))

    alive = _task_fact(state, 703, FACT_EXECUTION_PROCESS_ALIVE)
    assert alive.certainty is ObservationCertainty.UNKNOWN
    assert alive.value is None
    assert alive.diagnostics == ("process probe failed: OSError: permission denied",)


def test_external_probe_failure_produces_unknown_execution_status() -> None:
    external = FakeExternalProbe(TimeoutError("cloud API timed out"))
    execution = _execution(703, pid=None, external_id="codex-cloud:abc")

    state = _collector(external_probe=external).collect(executions=(execution,))

    status = _task_fact(state, 703, FACT_EXECUTION_EXTERNAL_STATUS)
    assert status.certainty is ObservationCertainty.UNKNOWN
    assert status.value is None
    assert status.diagnostics == (
        "external execution probe failed: TimeoutError: cloud API timed out",
    )
    assert _task_fact(state, 703, FACT_EXECUTION_KIND).value == EXECUTION_KIND_CLOUD


def test_unconfigured_probes_produce_unknown_not_false_absence() -> None:
    execution = _execution(703, external_id="codex-cloud:abc", pid=None)

    state = _collector().collect(executions=(execution,))

    for name, probe in (
        (FACT_BRANCH_EXISTS, "git"),
        (FACT_WORKTREE_EXISTS, "worktree"),
        (FACT_EXECUTION_EXTERNAL_STATUS, "external execution"),
    ):
        fact = _task_fact(state, 703, name)
        assert fact.certainty is ObservationCertainty.UNKNOWN, name
        assert fact.value is None, name
        assert fact.diagnostics == (f"{probe} probe is not configured",), name


def test_repository_facts_are_unknown_without_any_forge_input() -> None:
    state = _collector().collect(executions=(_execution(703),))

    reachable = _fact(state, ConsistencyScope.REPOSITORY, None, FACT_FORGE_REACHABLE)
    assert reachable.certainty is ObservationCertainty.UNKNOWN
    assert reachable.diagnostics == ("forge probe is not configured",)
    # Executions come from run state, so their count stays known.
    assert (
        _fact(state, ConsistencyScope.REPOSITORY, None, FACT_EXECUTION_COUNT).value == 1
    )


# --------------------------------------------------------------------------
# Cloud (pid=None) vs missing vs dead local process
# --------------------------------------------------------------------------


def test_cloud_execution_without_pid_is_not_reported_as_a_dead_process() -> None:
    external = FakeExternalProbe({"codex-cloud:abc": "running"})
    execution = _execution(703, pid=None, external_id="codex-cloud:abc")

    state = _collector(
        process_probe=FakeProcessProbe(set()), external_probe=external
    ).collect(executions=(execution,))

    assert _task_fact(state, 703, FACT_EXECUTION_KIND).value == EXECUTION_KIND_CLOUD
    assert _task_fact(state, 703, FACT_EXECUTION_EXTERNAL_ID).value == "codex-cloud:abc"
    assert _task_fact(state, 703, FACT_EXECUTION_EXTERNAL_STATUS).value == "running"
    alive = _task_fact(state, 703, FACT_EXECUTION_PROCESS_ALIVE)
    assert alive.certainty is ObservationCertainty.UNKNOWN
    assert alive.value is None
    assert alive.diagnostics == ("cloud execution has no local process",)
    pid = _task_fact(state, 703, FACT_EXECUTION_PID)
    assert pid.certainty is ObservationCertainty.KNOWN
    assert pid.value is None


def test_cloud_execution_never_probes_the_local_process() -> None:
    process = FakeProcessProbe(set())
    execution = _execution(703, pid=None, external_id="codex-cloud:abc")

    _collector(process_probe=process).collect(executions=(execution,))

    assert process.calls == []


def test_dead_local_process_is_a_known_negative() -> None:
    state = _collector(process_probe=FakeProcessProbe(set())).collect(
        executions=(_execution(703, pid=4_204_242),)
    )

    alive = _task_fact(state, 703, FACT_EXECUTION_PROCESS_ALIVE)
    assert alive.certainty is ObservationCertainty.KNOWN
    assert alive.value is False
    assert _task_fact(state, 703, FACT_EXECUTION_KIND).value == EXECUTION_KIND_LOCAL


def test_local_execution_without_a_recorded_pid_is_unknown() -> None:
    execution = _execution(703, pid=None, external_id=None)

    state = _collector(process_probe=FakeProcessProbe({4_204_242})).collect(
        executions=(execution,)
    )

    kind = _task_fact(state, 703, FACT_EXECUTION_KIND)
    assert kind.certainty is ObservationCertainty.UNKNOWN
    assert kind.value == EXECUTION_KIND_UNKNOWN
    assert kind.diagnostics == (
        "execution records neither a local pid nor an external execution id",
    )
    alive = _task_fact(state, 703, FACT_EXECUTION_PROCESS_ALIVE)
    assert alive.certainty is ObservationCertainty.UNKNOWN
    assert alive.value is None


def test_missing_worktree_path_is_unknown_rather_than_absent() -> None:
    execution = _execution(703, worktree_path=None)

    state = _collector(worktree_probe=FakeWorktreeProbe(set())).collect(
        executions=(execution,)
    )

    path = _task_fact(state, 703, FACT_WORKTREE_PATH)
    assert path.certainty is ObservationCertainty.UNKNOWN
    assert path.value is None
    assert (
        _task_fact(state, 703, FACT_WORKTREE_EXISTS).certainty
        is ObservationCertainty.UNKNOWN
    )


def test_external_status_is_absent_for_a_purely_local_execution() -> None:
    external = FakeExternalProbe({})

    state = _collector(external_probe=external).collect(
        executions=(_execution(703, pid=4_204_242),)
    )

    status = _task_fact(state, 703, FACT_EXECUTION_EXTERNAL_STATUS)
    assert status.certainty is ObservationCertainty.KNOWN
    assert status.value is None
    assert external.calls == []


# --------------------------------------------------------------------------
# Determinism, immutability, and absence of repair side effects
# --------------------------------------------------------------------------


def test_repeated_collection_over_identical_inputs_is_equal() -> None:
    snapshot, executions = _full_inputs()

    def collect() -> ObservedRepositoryState:
        return _collector(
            git_probe=FakeGitProbe({"claude/issue-703"}),
            worktree_probe=FakeWorktreeProbe({"worktrees/703"}),
            process_probe=FakeProcessProbe({4_204_242}),
            external_probe=FakeExternalProbe({"codex-cloud:abc": "running"}),
        ).collect(forge=snapshot, executions=executions)

    assert collect() == collect()


def test_observations_are_ordered_deterministically() -> None:
    snapshot, executions = _full_inputs()

    state = _collector().collect(forge=snapshot, executions=executions)

    scopes = [(s.scope.value, s.subject_id) for s in state.observations]
    assert scopes == [
        ("repository", None),
        ("parent", "700"),
        ("task", "703"),
        ("task", "704"),
    ]
    for scoped in state.observations:
        names = [fact.name for fact in scoped.facts]
        assert names == sorted(names)


def test_input_order_does_not_change_the_snapshot() -> None:
    snapshot, executions = _full_inputs()
    reversed_snapshot = ForgeSnapshot(
        issues=tuple(reversed(snapshot.issues)),
        pull_requests=snapshot.pull_requests,
        fetched_at=snapshot.fetched_at,
    )

    first = _collector().collect(forge=snapshot, executions=executions)
    second = _collector().collect(
        forge=reversed_snapshot, executions=tuple(reversed(executions))
    )

    assert first == second


def test_collected_state_is_immutable() -> None:
    state = _collector().collect(executions=(_execution(703),))

    assert isinstance(state.observations, tuple)
    with pytest.raises(FrozenInstanceError):
        state.repository_id = "other"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        state.observations[0].facts[0].name = "other"  # type: ignore[misc]


def test_inputs_are_frozen_and_left_unmodified() -> None:
    snapshot, executions = _full_inputs()
    snapshot_before = copy.deepcopy(snapshot)
    executions_before = copy.deepcopy(executions)

    _collector(
        git_probe=FakeGitProbe({"claude/issue-703"}),
        worktree_probe=FakeWorktreeProbe(set()),
        process_probe=FakeProcessProbe({4_204_242}),
        external_probe=FakeExternalProbe({"codex-cloud:abc": "running"}),
    ).collect(forge=snapshot, executions=executions)

    assert snapshot == snapshot_before
    assert executions == executions_before
    with pytest.raises(FrozenInstanceError):
        executions[0].pid = 4_200_001  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        snapshot.fetched_at = NOW  # type: ignore[misc]


def test_collector_only_issues_read_probes() -> None:
    snapshot, executions = _full_inputs()
    git = FakeGitProbe({"claude/issue-703"})
    worktree = FakeWorktreeProbe({"worktrees/703"})
    process = FakeProcessProbe({4_204_242})
    external = FakeExternalProbe({"codex-cloud:abc": "running"})

    _collector(
        git_probe=git,
        worktree_probe=worktree,
        process_probe=process,
        external_probe=external,
    ).collect(forge=snapshot, executions=executions)

    assert {name for name, _ in git.calls} == {"branch_exists"}
    assert {name for name, _ in worktree.calls} == {"worktree_exists"}
    assert {name for name, _ in process.calls} == {"is_alive"}
    assert {name for name, _ in external.calls} == {"status"}


def test_a_supplied_snapshot_is_reused_without_calling_the_forge_probe() -> None:
    snapshot, executions = _full_inputs()
    forge = FakeForgeProbe(snapshot)

    state = _collector(forge_probe=forge).collect(forge=snapshot, executions=executions)

    assert forge.calls == []
    assert _task_fact(state, 703, FACT_ISSUE_STATE).value == "OPEN"


def test_the_forge_probe_is_used_once_when_no_snapshot_is_supplied() -> None:
    snapshot, executions = _full_inputs()
    forge = FakeForgeProbe(snapshot)

    state = _collector(forge_probe=forge).collect(executions=executions)

    assert forge.calls == [("fetch_snapshot", None)]
    assert _task_fact(state, 703, FACT_ISSUE_STATE).value == "OPEN"


def test_labels_are_normalised_into_sorted_deduplicated_tuples() -> None:
    issue = _issue(703, labels=("priority:high", "status:in-progress", "priority:high"))
    snapshot = ForgeSnapshot(issues=(issue,), fetched_at=FETCHED_AT)

    state = _collector().collect(forge=snapshot)

    assert _task_fact(state, 703, FACT_ISSUE_LABELS).value == (
        "priority:high",
        "status:in-progress",
    )
    assert _task_fact(state, 703, FACT_ISSUE_STATUS_LABELS).value == (
        "status:in-progress",
    )


# --------------------------------------------------------------------------
# Module-level convenience entry point
# --------------------------------------------------------------------------


def test_the_default_clock_stamps_the_snapshot_with_the_current_time() -> None:
    before = datetime.now(UTC)

    state = ObservationCollector(repository_id=REPOSITORY_ID).collect()

    assert before <= state.observed_at <= datetime.now(UTC)


def test_build_observed_repository_state_matches_the_collector() -> None:
    snapshot, executions = _full_inputs()

    built = build_observed_repository_state(
        repository_id=REPOSITORY_ID,
        forge=snapshot,
        executions=executions,
        process_probe=FakeProcessProbe({4_204_242}),
        clock=_clock,
    )
    collected = _collector(process_probe=FakeProcessProbe({4_204_242})).collect(
        forge=snapshot, executions=executions
    )

    assert built == collected


def test_execution_claim_and_launch_facts_are_observed_from_execution_record() -> None:
    execution = ExecutionRecord(
        issue_number=964,
        branch="claude/issue-964",
        worktree_path="worktree/964",
        owner_kind="dispatch",
        claim_id="claim-964",
        claim_stage="completed",
        launch_phase="failed",
    )
    state = _collector().collect(executions=(execution,))

    assert _task_fact(state, 964, FACT_EXECUTION_OWNER_KIND).value == "dispatch"
    assert _task_fact(state, 964, FACT_EXECUTION_CLAIM_ID).value == "claim-964"
    assert _task_fact(state, 964, FACT_EXECUTION_CLAIM_STAGE).value == "completed"
    assert _task_fact(state, 964, FACT_EXECUTION_LAUNCH_PHASE).value == "failed"


def test_observation_probes_construction_and_properties() -> None:
    process_probe = FakeProcessProbe({4_204_242})
    probes = ObservationProbes(process=process_probe)

    assert probes.process is process_probe
    assert probes.process_probe is process_probe
    assert probes.forge is None
    assert probes.forge_probe is None
    assert probes.git is None
    assert probes.git_probe is None
    assert probes.worktree is None
    assert probes.worktree_probe is None
    assert probes.external is None
    assert probes.external_probe is None


def test_build_observed_repository_state_with_observation_probes() -> None:
    snapshot, executions = _full_inputs()
    process_probe = FakeProcessProbe({4_204_242})
    probes = ObservationProbes(process=process_probe)

    built = build_observed_repository_state(
        repository_id=REPOSITORY_ID,
        forge=snapshot,
        executions=executions,
        probes=probes,
        clock=_clock,
    )
    collected = _collector(process_probe=process_probe).collect(
        forge=snapshot, executions=executions
    )

    assert built == collected


def test_build_observed_repository_state_rejects_unexpected_kwargs() -> None:
    with pytest.raises(TypeError, match="unexpected keyword argument"):
        build_observed_repository_state(
            repository_id=REPOSITORY_ID,
            invalid_kwarg=True,
        )


@pytest.mark.parametrize("kind", [None, EXECUTION_KIND_CLOUD])
@pytest.mark.parametrize(
    "owner_kind,external_id",
    [
        ("interactive", "2204"),
        (None, "recovered-pr:2204"),
    ],
)
def test_non_cloud_fallback_skips_external_probe_and_cloud_classification(
    kind: str | None,
    owner_kind: str | None,
    external_id: str,
) -> None:
    external = FakeExternalProbe({"2204": "running", "recovered-pr:2204": "running"})
    execution = ExecutionRecord(
        issue_number=703,
        branch="claude/issue-703",
        worktree_path="worktrees/703",
        pid=None,
        kind=kind,
        owner_kind=owner_kind,
        external_id=external_id,
    )

    state = _collector(external_probe=external).collect(executions=(execution,))

    assert _task_fact(state, 703, FACT_EXECUTION_KIND).value != EXECUTION_KIND_CLOUD
    assert external.calls == []
    ext_status = _task_fact(state, 703, FACT_EXECUTION_EXTERNAL_STATUS)
    assert ext_status.certainty is ObservationCertainty.KNOWN
    assert ext_status.value is None
    alive = _task_fact(state, 703, FACT_EXECUTION_PROCESS_ALIVE)
    assert alive.certainty is ObservationCertainty.UNKNOWN
    assert alive.diagnostics == ("execution records no local pid",)
