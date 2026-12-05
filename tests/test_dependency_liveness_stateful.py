"""Dependency-resolution bounded liveness on production code (#1265, #1219 §4).

Replay: pytest -n0 this file --hypothesis-seed=<seed>. Hypothesis prints the
shrunk initialize/rule sequence; retain it as a deterministic regression.
"""

import os
import sys
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

import pytest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, rule

from orchestune.dispatch.cycle.task_view import CycleTaskView
from orchestune.dispatch.rules import CycleContext
from tests.dependency_liveness_test_support import (
    ACTIVE_PATHS,
    BASE_RED,
    CASE_TABLE,
    DEPENDENT,
    ISSUE_BY_SUBTASK,
    LIVENESS_BOUND,
    RECOMPUTE,
    CompletionPath,
    CycleObservation,
    FaultPlan,
    LivenessTopology,
    LivenessWorld,
    OracleView,
    StatusLabel,
    assert_case,
    recompute_ledger_hold,
    run_case,
)
from tests.verification_contract_test_support import (
    ContractViolation,
    expect_violation,
    require,
)

pytestmark = pytest.mark.integration

CASES = {case.name: case for case in CASE_TABLE}


@pytest.mark.parametrize("case", CASE_TABLE, ids=lambda case: case.name)
def test_each_completion_path_promotes_at_the_case_table_cycle(tmp_path, case):
    assert_case(run_case(tmp_path, case), case)


def test_case_table_matches_the_design_and_explains_every_deviation():
    assert set(CASES) == {
        "label",
        "record_completion",
        "dry_run",
        "dry_run_record_completion",
        "outcome_not_needed",
        "prior_merge",
        "status_repair",
        "recompute_release",
        "multiple_dependencies",
    }
    assert LIVENESS_BOUND == 1
    for case in CASE_TABLE:
        assert case.expected_delay in (0, None)
        assert case.expected_delay is not None or case.reason


def test_not_needed_save_failure_holds_cycle_and_retries(tmp_path):
    world = LivenessWorld(tmp_path)
    world.cycle()
    world.complete(11, CompletionPath.OUTCOME_NOT_NEEDED)

    with patch(
        "orchestune.dispatch.gc.rule_chain.save_run_state",
        side_effect=OSError("disk full"),
    ):
        failed = world.cycle()

    assert isinstance(failed.error, OSError)
    assert not failed.promoted
    assert StatusLabel.NOT_NEEDED.value in world.labels(11)
    assert "11" in world._ledger().active_worktrees
    assert world._ledger().completed_worktrees == []

    retried = world.cycle()
    assert retried.promoted
    assert retried.propagated() == {11}
    assert "11" not in world._ledger().active_worktrees


@pytest.mark.parametrize(
    ("case_name", "faults"),
    [
        ("record_completion", FaultPlan(empty_completion_set=True)),
        ("prior_merge", FaultPlan(empty_completion_set=True)),
        ("recompute_release", FaultPlan(empty_completion_set=True)),
        ("status_repair", FaultPlan(throwaway_repair_context=True)),
    ],
    ids=["round4-record", "round4-prior-merge", "round4-recovery", "round5-context"],
)
def test_injected_miswiring_is_detected(tmp_path, case_name, faults):
    """#902 Round 4/5: an empty completion set or a throwaway context must fail."""
    case = CASES[case_name]
    with expect_violation("P3C-CASE-DELAY"):
        assert_case(run_case(tmp_path, case, faults), case)


def test_miswiring_faults_do_not_affect_label_evidence(tmp_path):
    """The control faults target only context-carried evidence."""
    case = CASES["label"]
    faults = FaultPlan(empty_completion_set=True, throwaway_repair_context=True)
    assert_case(run_case(tmp_path, case, faults), case)


@pytest.mark.parametrize("apply", [True, False], ids=["apply", "dry-run"])
def test_base_branch_red_hold_prevents_promotion(tmp_path, apply):
    world = LivenessWorld(tmp_path)
    world.complete(11, CompletionPath.LABEL)
    world.set_t_label(BASE_RED, True)
    for _ in range(LIVENESS_BOUND + 1):
        observation = world.cycle(apply=apply)
        assert not observation.promoted and not observation.previewed


def test_unreleased_completion_reservation_prevents_promotion(tmp_path):
    world = LivenessWorld(tmp_path)
    world.complete(11, CompletionPath.LABEL)
    world.set_reservation(11, True)
    for _ in range(LIVENESS_BOUND + 1):
        observation = world.cycle()
        assert not observation.promoted and not observation.previewed
    world.set_reservation(11, False)
    assert world.cycle().promoted


def scenario_dry_run_respects_dependency_reservation(*, intermediate: bool) -> None:
    """P3C-DRYRUN-DEPENDENCY-RESERVATION: the preview of T (or of an intermediate
    node) is blocked by the unreleased reservation of its dependency."""
    import tempfile

    topology = (
        LivenessTopology((11, 12), ("dep-a",), {11: ("dep-b",)}, (11,))
        if intermediate
        else None
    )
    dependency, subject = (12, 11) if intermediate else (11, DEPENDENT)
    with tempfile.TemporaryDirectory() as root:
        world = LivenessWorld(Path(root), topology=topology)
        world.complete(dependency, CompletionPath.LABEL)
        world.set_reservation(dependency, True)
        observation = world.cycle(apply=False)
    require(
        "P3C-DRYRUN-DEPENDENCY-RESERVATION",
        subject not in observation.promotion_issue_numbers,
        f"previewed {subject} under its dependency's unreleased reservation: "
        f"{observation}",
    )


@pytest.mark.parametrize("intermediate", [False, True], ids=["target", "intermediate"])
def test_dry_run_preview_respects_unreleased_completion_reservation(intermediate):
    scenario_dry_run_respects_dependency_reservation(intermediate=intermediate)


def test_recompute_release_respects_base_branch_red_hold(tmp_path):
    world = LivenessWorld(tmp_path, t_labels=("status:blocked", RECOMPUTE, BASE_RED))
    world.complete(11, CompletionPath.LABEL)
    assert not world.cycle().promoted


def test_recompute_release_revalidates_dependency_evidence(tmp_path):
    world = LivenessWorld(tmp_path, t_labels=("status:blocked", RECOMPUTE))
    world.complete(11, CompletionPath.LABEL)
    assert not world.cycle(before_promotion=lambda w: w.revoke(11)).promoted


def test_stale_snapshot_hold_added_before_promotion_is_respected(tmp_path):
    world = LivenessWorld(tmp_path)
    world.complete(11, CompletionPath.LABEL)
    observation = world.cycle(before_promotion=lambda w: w.set_t_label(BASE_RED, True))
    assert not observation.promoted


def test_stale_snapshot_revoked_dependency_is_not_promoted(tmp_path):
    world = LivenessWorld(tmp_path)
    world.complete(11, CompletionPath.LABEL)
    observation = world.cycle(before_promotion=lambda w: w.revoke(11))
    assert not observation.promoted


def assert_safe(
    observation: CycleObservation, dependencies: tuple[int, ...] | None
) -> None:
    """No new promotion (or dry-run preview) without fixture-valid evidence.

    Apply re-reads Forge before mutating, so it is judged at the promotion
    point (after stale-snapshot changes).  A dry run never re-reads; its preview
    is defined over the context snapshot and is judged at cycle start. Under
    listing lag, the executor's fresh reads of dependencies return the initial
    context snapshot, so it is judged at cycle start.
    """
    if observation.apply:
        view = (
            replace(
                observation.at_start,
                base_red=observation.at_promotion.base_red,
            )
            if observation.listing_lag
            else observation.at_promotion
        )
    else:
        view = observation.at_start
    if view.promotable(dependencies, apply=observation.apply):
        return
    if not observation.apply:
        require(
            "P3C-SAFETY",
            not observation.previewed,
            f"unsafe preview: {observation}",
        )
    else:
        require(
            "P3C-SAFETY",
            not observation.promoted,
            f"unsafe promotion: {observation}",
        )


def assert_intermediate_safety(
    world: LivenessWorld, observation: CycleObservation
) -> None:
    if world.topology is None:
        return
    for number, deps in world.topology.issue_depends_on.items():
        if not deps:
            continue
        required = tuple(ISSUE_BY_SUBTASK[d] for d in deps if d in ISSUE_BY_SUBTASK)
        if len(required) < len(deps):
            deps_satisfied = False
        else:
            req_set = set(required)

            def _satisfied(
                view: OracleView,
                req_set: set[int] = req_set,
                number: int = number,
            ) -> bool:
                evidence = view.valid if observation.apply else view.preview_visible
                return (
                    req_set <= evidence
                    and not (req_set & view.reserved)
                    and number not in view.reserved
                )

            view = (
                observation.at_start
                if not observation.apply or observation.listing_lag
                else observation.at_promotion
            )
            deps_satisfied = _satisfied(view)
        if not deps_satisfied:
            require(
                "P3C-INTERMEDIATE-SAFETY",
                number not in observation.promotion_issue_numbers,
                f"unsafe intermediate promotion event for {number}: {observation}",
            )
            if observation.apply:
                before = observation.labels_before.get(number, frozenset())
                after = observation.labels_after.get(number, frozenset())
                if (
                    StatusLabel.BLOCKED.value in before
                    and StatusLabel.QUEUED.value not in before
                ):
                    require(
                        "P3C-INTERMEDIATE-SAFETY",
                        StatusLabel.QUEUED.value not in after,
                        f"unsafe live transition of intermediate {number} to queued: "
                        f"{observation}",
                    )


@st.composite
def dependency_topologies(draw: st.DrawFn) -> LivenessTopology:
    kind = draw(
        st.sampled_from(
            (
                "simple_one",
                "simple_two",
                "fan_in_three",
                "fan_in_four",
                "transitive_chain",
                "branching_diamond",
                "intermediate_cycle",
                "dependent_cycle",
                "unresolved_direct",
                "unresolved_transitive",
            )
        )
    )
    if kind == "simple_one":
        return LivenessTopology(
            dep_issues=(11,),
            t_depends_on=("dep-a",),
            issue_depends_on={},
            required_to_promote=(11,),
        )
    if kind == "simple_two":
        return LivenessTopology(
            dep_issues=(11, 12),
            t_depends_on=("dep-a", "dep-b"),
            issue_depends_on={},
            required_to_promote=(11, 12),
        )
    if kind == "fan_in_three":
        return LivenessTopology(
            dep_issues=(11, 12, 13),
            t_depends_on=("dep-a", "dep-b", "dep-c"),
            issue_depends_on={},
            required_to_promote=(11, 12, 13),
        )
    if kind == "fan_in_four":
        return LivenessTopology(
            dep_issues=(11, 12, 13, 14),
            t_depends_on=("dep-a", "dep-b", "dep-c", "dep-d"),
            issue_depends_on={},
            required_to_promote=(11, 12, 13, 14),
        )
    if kind == "transitive_chain":
        # T -> 11 -> 12 -> 13
        return LivenessTopology(
            dep_issues=(11, 12, 13),
            t_depends_on=("dep-a",),
            issue_depends_on={11: ("dep-b",), 12: ("dep-c",)},
            required_to_promote=(11,),
        )
    if kind == "branching_diamond":
        # T -> (11, 12); 11 -> 13; 12 -> 13
        return LivenessTopology(
            dep_issues=(11, 12, 13),
            t_depends_on=("dep-a", "dep-b"),
            issue_depends_on={11: ("dep-c",), 12: ("dep-c",)},
            required_to_promote=(11, 12),
        )
    if kind == "intermediate_cycle":
        # 11 -> 12, 12 -> 11; T -> 11
        return LivenessTopology(
            dep_issues=(11, 12),
            t_depends_on=("dep-a",),
            issue_depends_on={11: ("dep-b",), 12: ("dep-a",)},
            required_to_promote=(11,),
        )
    if kind == "dependent_cycle":
        # T -> 11, 11 -> dependent
        return LivenessTopology(
            dep_issues=(11,),
            t_depends_on=("dep-a",),
            issue_depends_on={11: ("dependent",)},
            required_to_promote=(11,),
        )
    if kind == "unresolved_direct":
        # T -> ("dep-a", "unresolved-missing")
        return LivenessTopology(
            dep_issues=(11,),
            t_depends_on=("dep-a", "unresolved-missing"),
            issue_depends_on={},
            required_to_promote=None,
        )
    # unresolved_transitive: T -> 11, 11 -> "unresolved-missing"
    return LivenessTopology(
        dep_issues=(11,),
        t_depends_on=("dep-a",),
        issue_depends_on={11: ("unresolved-missing",)},
        required_to_promote=(11,),
    )


class DependencyLivenessMachine(RuleBasedStateMachine):
    """Random completion, restart, fault, hold and snapshot sequences."""

    def __init__(self):
        super().__init__()
        root = Path(".orchestune/tmp")
        root.mkdir(parents=True, exist_ok=True)
        self.directory = TemporaryDirectory(prefix="liveness-1265-", dir=root)
        self.fair_streak = 0
        self.intermediate_fair_streaks: dict[int, int] = {}
        self.stale: str | None = None

    @initialize(topology=dependency_topologies(), recompute=st.booleans())
    def start(self, topology: LivenessTopology, recompute: bool):
        labels = ("status:blocked", RECOMPUTE) if recompute else ("status:blocked",)
        self.world = LivenessWorld(
            Path(self.directory.name), t_labels=labels, topology=topology
        )
        self.intermediate_fair_streaks = {
            n: 0 for n in topology.issue_depends_on if topology.issue_depends_on[n]
        }

    def _completable(self) -> list[int]:
        return [
            n
            for n in self.world.all_dep_issues
            if n not in self.world.evidence
            and StatusLabel.QUEUED.value in self.world.labels(n)
        ]

    @rule(
        data=st.data(),
        path=st.sampled_from(
            (
                CompletionPath.LABEL,
                CompletionPath.RECORD_COMPLETION,
                CompletionPath.PRIOR_MERGE,
            )
        ),
    )
    def complete_dependency(self, data, path):
        completable = self._completable()
        if completable:
            self.world.complete(data.draw(st.sampled_from(completable)), path)

    @rule(data=st.data())
    def duplicate_completion(self, data):
        if self.world.evidence:
            number = data.draw(st.sampled_from(sorted(self.world.evidence)))
            self.world.duplicate(number)

    @rule(apply=st.booleans(), lag=st.booleans())
    def cycle(self, apply, lag):
        self.world.faults.listing_lag = lag
        stale, self.stale = self.stale, None
        observation = self.world.cycle(
            apply=apply, before_promotion=_STALE_CHANGES.get(stale)
        )
        assert_safe(observation, self.world.required)
        assert_intermediate_safety(self.world, observation)
        # Eligibility at both boundaries determines fairness. A stale callback
        # that changes nothing (or only unrelated state) cannot reset liveness.
        fair = (
            observation.error is None
            and not observation.fault_injected
            and self.world.faults.forge_operation is None
            and not recompute_ledger_hold(observation)
            and all(
                view.promotable(self.world.required, apply=apply)
                for view in (observation.at_start, observation.at_promotion)
            )
        )
        self.fair_streak = self.fair_streak + 1 if fair else 0
        if self.fair_streak >= LIVENESS_BOUND:
            # An apply cycle is judged on the real label.  A dry run never
            # changes labels: T is either already queued or shows this cycle's
            # own preview.
            queued = StatusLabel.QUEUED.value in observation.t_after
            shown = queued if apply else queued or observation.previewed
            require(
                "P3C-LIVENESS-BOUND",
                shown,
                f"T not promoted after {self.fair_streak} fair cycle(s): {observation}",
            )

        if self.world.topology is not None:
            for number, deps in self.world.topology.issue_depends_on.items():
                if not deps:
                    continue
                before_labels = observation.labels_before.get(number, frozenset())
                if (
                    StatusLabel.BLOCKED.value not in before_labels
                    or StatusLabel.QUEUED.value in before_labels
                ):
                    self.intermediate_fair_streaks[number] = 0
                    continue
                required_for_number = tuple(
                    ISSUE_BY_SUBTASK[d] for d in deps if d in ISSUE_BY_SUBTASK
                )
                if len(required_for_number) < len(deps):
                    self.intermediate_fair_streaks[number] = 0
                    continue
                fair_for_number = (
                    observation.error is None
                    and not observation.fault_injected
                    and self.world.faults.forge_operation is None
                    and all(
                        set(required_for_number)
                        <= (view.valid if apply else view.preview_visible)
                        and not (set(required_for_number) & view.reserved)
                        and number not in view.reserved
                        for view in (observation.at_start, observation.at_promotion)
                    )
                )
                self.intermediate_fair_streaks[number] = (
                    self.intermediate_fair_streaks.get(number, 0) + 1
                    if fair_for_number
                    else 0
                )
                if self.intermediate_fair_streaks[number] >= LIVENESS_BOUND:
                    if apply:
                        after_labels = observation.labels_after.get(number, frozenset())
                        require(
                            "P3C-INTERMEDIATE-LIVENESS",
                            StatusLabel.QUEUED.value in after_labels,
                            f"intermediate {number} not promoted to queued despite "
                            f"fair streak: {observation}",
                        )
                    else:
                        require(
                            "P3C-INTERMEDIATE-LIVENESS",
                            number in observation.promotion_issue_numbers,
                            f"intermediate {number} not previewed despite fair "
                            f"streak: {observation}",
                        )

    @rule(ledger_loss=st.booleans())
    def restart(self, ledger_loss):
        if ledger_loss:
            self.world.lose_ledger()

    @rule(
        op=st.sampled_from(("add", "remove")), mode=st.sampled_from(("before", "after"))
    )
    def fail_next(self, op, mode):
        self.world.faults.forge_operation = (op, mode)

    @rule(
        kind=st.sampled_from(("base_red", "recompute", "reservation")),
        data=st.data(),
    )
    def toggle_hold(self, kind, data):
        if kind == "reservation":
            candidates = (DEPENDENT, *self.world.all_dep_issues)
            target = data.draw(st.sampled_from(candidates))
            present = target in self.world.oracle().reserved
            self.world.set_reservation(target, not present)
        else:
            label = BASE_RED if kind == "base_red" else RECOMPUTE
            self.world.set_t_label(label, label not in self.world.labels())

    @rule(kind=st.sampled_from(("add_hold", "revoke", "complete")))
    def stale_snapshot(self, kind):
        self.stale = kind

    def teardown(self):
        self.directory.cleanup()


def _stale_complete(world: LivenessWorld) -> None:
    completable = [
        n
        for n in world.all_dep_issues
        if n not in world.evidence and StatusLabel.QUEUED.value in world.labels(n)
    ]
    if completable:
        world.complete(completable[0], CompletionPath.LABEL)


def _stale_revoke(world: LivenessWorld) -> None:
    # Active completions and verified prior merges are collected before this
    # callback; the bound context legitimately retains their confirmed receipt.
    collected_paths = ACTIVE_PATHS | {CompletionPath.PRIOR_MERGE}
    revocable = [n for n, path in world.evidence.items() if path not in collected_paths]
    if revocable:
        world.revoke(revocable[0])


_STALE_CHANGES = {
    "add_hold": lambda world: world.set_t_label(BASE_RED, True),
    "revoke": _stale_revoke,
    "complete": _stale_complete,
}


TestDependencyLivenessMachine = DependencyLivenessMachine.TestCase


@pytest.mark.parametrize("intermediate", [False, True])
@pytest.mark.parametrize("kind", ["complete", "revoke"])
@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("lag", [False, True])
@pytest.mark.parametrize("suppress_promotion", [False, True])
def test_noop_stale_callback_counts_toward_liveness(
    monkeypatch, intermediate, kind, apply, lag, suppress_promotion
):
    from tests.dependency_liveness_test_support import cycle_module

    topology = LivenessTopology(
        dep_issues=(11, 12) if intermediate else (11,),
        t_depends_on=("dep-a",),
        issue_depends_on={11: ("dep-b",)} if intermediate else {},
        required_to_promote=(11,),
    )
    machine = DependencyLivenessMachine()
    try:
        machine.start(topology=topology, recompute=False)
        dependency = 12 if intermediate else 11
        subject = 11 if intermediate else DEPENDENT
        # Collect a receipt first: evidence is visible to dry-run and cannot be
        # revoked by the stale callback, while complete also has no eligible D.
        machine.world.complete(dependency, CompletionPath.RECORD_COMPLETION)
        machine.world.cycle()
        machine.world.relabel(subject, (StatusLabel.BLOCKED.value,))
        if suppress_promotion:
            real_boundary = cycle_module._run_status_repair_boundary

            def skip_promotion(boundary, finding_code, **kwargs):
                if boundary == "status-blocked-promotion":
                    return []
                return real_boundary(boundary, finding_code, **kwargs)

            monkeypatch.setattr(
                cycle_module, "_run_status_repair_boundary", skip_promotion
            )
        machine.stale_snapshot(kind)
        if suppress_promotion:
            with expect_violation(
                "P3C-INTERMEDIATE-LIVENESS" if intermediate else "P3C-LIVENESS-BOUND"
            ):
                machine.cycle(apply=apply, lag=lag)
        else:
            machine.cycle(apply=apply, lag=lag)
            streak = (
                machine.intermediate_fair_streaks[subject]
                if intermediate
                else machine.fair_streak
            )
            assert streak >= LIVENESS_BOUND
    finally:
        machine.teardown()


def test_configured_profile_applies_to_liveness_machine():
    applied: Any = TestDependencyLivenessMachine.settings
    profile = os.environ.get("HYPOTHESIS_PROFILE", "ci")
    assert settings.get_current_profile_name() == profile
    if profile == "ci":
        assert applied.deadline is None and applied.print_blob


@pytest.mark.parametrize("intermediate", [False, True])
def test_stale_revoke_preserves_collected_prior_merge_receipt(intermediate):
    machine = DependencyLivenessMachine()
    topology = LivenessTopology(
        dep_issues=(11, 12, 13) if intermediate else (11,),
        t_depends_on=("dep-a",),
        issue_depends_on={11: ("dep-b",), 12: ("dep-c",)} if intermediate else {},
        required_to_promote=(11,),
    )
    try:
        machine.start(topology=topology, recompute=False)
        dependency = 13 if intermediate else 11
        machine.stale_snapshot("revoke")
        machine.world.complete(dependency, CompletionPath.PRIOR_MERGE)
        machine.cycle(apply=True, lag=False)
        observation = machine.world.observations[-1]
        subject = 12 if intermediate else DEPENDENT
        assert subject in observation.promotion_issue_numbers
        assert dependency in observation.at_promotion.valid
    finally:
        machine.teardown()


# ---- controls: one injected production fault each (#1275) -----------------------
#
# Every control runs the same deterministic scenario twice: unfaulted (it must
# pass) and with exactly one fault installed by ``monkeypatch`` (it must violate
# the expected contract id).  The faults live in this test only.

_SIMPLE = LivenessTopology((11,), ("dep-a",), {}, (11,))
_INTERMEDIATE = LivenessTopology((11, 12), ("dep-a",), {11: ("dep-b",)}, (11,))


def scenario_completion(
    path: CompletionPath,
    *,
    apply: bool = True,
    topology: LivenessTopology = _SIMPLE,
    dependency: int = 11,
    before: Any = None,
    cycles: int = LIVENESS_BOUND + 1,
) -> None:
    """Evidence arrives, then ``cycles`` machine cycles run (fair, no faults)."""
    machine = DependencyLivenessMachine()
    try:
        machine.start(topology=topology, recompute=False)
        if before is not None:
            before(machine.world)
        machine.world.complete(dependency, path)
        for _ in range(cycles):
            machine.cycle(apply=apply, lag=False)
    finally:
        machine.teardown()


def scenario_revoked_evidence_is_not_adopted(apply: bool) -> None:
    machine = DependencyLivenessMachine()
    try:
        machine.start(topology=_SIMPLE, recompute=False)
        machine.world.complete(11, CompletionPath.LABEL)
        machine.world.revoke(11)
        machine.cycle(apply=apply, lag=False)
    finally:
        machine.teardown()


def _skip_promotion_calls(monkeypatch, calls: frozenset[int] | None) -> None:
    """Skip the promotion boundary in the n-th cycle of the run (None = always)."""
    from tests.dependency_liveness_test_support import cycle_module

    real = cycle_module._run_status_repair_boundary
    seen = {"n": -1}

    def boundary(name, finding_code, **kwargs):
        if name == "status-blocked-promotion":
            seen["n"] += 1
            if calls is None or seen["n"] in calls:
                return []
        return real(name, finding_code, **kwargs)

    monkeypatch.setattr(cycle_module, "_run_status_repair_boundary", boundary)


_PROMOTING_PATHS = [
    (CompletionPath.LABEL, True),
    (CompletionPath.LABEL, False),
    (CompletionPath.RECORD_COMPLETION, True),
    (CompletionPath.PRIOR_MERGE, True),
    (CompletionPath.PRIOR_MERGE, False),
]


@pytest.mark.parametrize(("path", "apply"), _PROMOTING_PATHS)
@pytest.mark.parametrize("fault", ["promotion-suppressed", "promotion-delayed"])
def test_control_machine_detects_missing_or_late_promotion(
    monkeypatch, path, apply, fault
):
    scenario_completion(path, apply=apply)
    _skip_promotion_calls(monkeypatch, None if fault == "promotion-suppressed" else {0})
    with expect_violation("P3C-LIVENESS-BOUND"):
        scenario_completion(path, apply=apply)


@pytest.mark.parametrize(
    "case", [c for c in CASE_TABLE if c.expected_delay == 0], ids=lambda c: c.name
)
@pytest.mark.parametrize("fault", ["promotion-suppressed", "promotion-delayed"])
def test_control_case_table_detects_missing_or_late_promotion(
    tmp_path, monkeypatch, case, fault
):
    """The case table pins d = 0 exactly: a one-cycle delay is a violation too."""
    assert_case(run_case(tmp_path / "normal", case), case)
    last_evidence_cycle = len(case.paths)
    _skip_promotion_calls(
        monkeypatch, None if fault == "promotion-suppressed" else {last_evidence_cycle}
    )
    with expect_violation("P3C-CASE-DELAY"):
        assert_case(run_case(tmp_path / "fault", case), case)


def test_control_dry_run_record_completion_has_nothing_to_detect(monkeypatch):
    """No observable exists for it (#882), so neither side can see a delay."""
    scenario_completion(CompletionPath.RECORD_COMPLETION, apply=False)
    _skip_promotion_calls(monkeypatch, {0})
    scenario_completion(CompletionPath.RECORD_COMPLETION, apply=False)


@pytest.mark.parametrize("apply", [True, False], ids=["apply", "dry-run"])
def test_control_intermediate_ignored_is_detected(monkeypatch, apply):
    kwargs: dict[str, Any] = {
        "topology": _INTERMEDIATE,
        "dependency": 12,
        "apply": apply,
    }
    scenario_completion(CompletionPath.LABEL, **kwargs)
    real = CycleContext.assess_dependencies

    def only_the_target(self, number):
        return real(self, number) if number == DEPENDENT else None

    monkeypatch.setattr(CycleContext, "assess_dependencies", only_the_target)
    with expect_violation("P3C-INTERMEDIATE-LIVENESS"):
        scenario_completion(CompletionPath.LABEL, **kwargs)


@pytest.mark.parametrize("apply", [True, False], ids=["apply", "dry-run"])
def test_control_hold_guard_bypass_is_detected(monkeypatch, apply):
    from orchestune.consistency.invariants import status as invariants
    from orchestune.dispatch import reconciliation, status_repair

    def hold(world):
        world.set_t_label(BASE_RED, True)

    scenario_completion(CompletionPath.LABEL, apply=apply, before=hold)
    for module in (status_repair, invariants, reconciliation):
        monkeypatch.setattr(module, "PROMOTION_HOLD_LABELS", ())
    with expect_violation("P3C-SAFETY"):
        scenario_completion(CompletionPath.LABEL, apply=apply, before=hold)


@pytest.mark.parametrize("side", ["dependency", "target"])
def test_control_reservation_guard_bypass_is_detected(monkeypatch, side):
    """Apply cycles only: bypassing the mutation guard causes an unsafe promotion."""
    from orchestune.dispatch import status_repair

    reserved = 11 if side == "dependency" else DEPENDENT

    def reserve(world):
        world.set_reservation(reserved, True)

    scenario_completion(CompletionPath.LABEL, before=reserve)
    if side == "dependency":
        monkeypatch.setattr(CycleContext, "is_completion_blocked", lambda s, n: False)
    else:
        monkeypatch.setattr(
            status_repair, "completion_mutation_blocked_fresh", lambda *a, **k: False
        )
    with expect_violation("P3C-SAFETY"):
        scenario_completion(CompletionPath.LABEL, before=reserve)


@pytest.mark.parametrize("apply", [True, False], ids=["apply", "dry-run"])
def test_control_stale_evidence_is_detected(monkeypatch, apply):
    scenario_revoked_evidence_is_not_adopted(apply)
    monkeypatch.setattr(CycleTaskView, "is_effectively_done", lambda s, n: True)
    monkeypatch.setattr(CycleTaskView, "is_completion_confirmed", lambda s, n: True)
    with expect_violation("P3C-SAFETY"):
        scenario_revoked_evidence_is_not_adopted(apply)


def test_control_event_only_promotion_is_detected(monkeypatch):
    """An event without the label change must not satisfy an apply cycle."""
    from orchestune.dispatch import status_repair

    scenario_completion(CompletionPath.LABEL)
    monkeypatch.setattr(status_repair, "_apply_command", lambda *a, **k: None)
    monkeypatch.setattr(
        status_repair, "_verified_status_labels", lambda number, label, config: (label,)
    )
    with expect_violation("P3C-LIVENESS-BOUND"):
        scenario_completion(CompletionPath.LABEL)


def test_control_intermediate_reservation_guard_bypass_is_detected(monkeypatch):
    """Apply cycles only: bypassing the intermediate reservation guard causes an unsafe promotion."""

    def reserve(world):
        world.set_reservation(12, True)

    kwargs: dict[str, Any] = {
        "topology": _INTERMEDIATE,
        "dependency": 12,
        "before": reserve,
    }
    scenario_completion(CompletionPath.LABEL, **kwargs)
    monkeypatch.setattr(CycleContext, "is_completion_blocked", lambda s, n: False)
    with expect_violation("P3C-INTERMEDIATE-SAFETY"):
        scenario_completion(CompletionPath.LABEL, **kwargs)


@pytest.mark.parametrize("intermediate", [False, True], ids=["target", "intermediate"])
def test_control_dry_run_dependency_reservation_bypass_is_detected(
    monkeypatch, intermediate
):
    """The dependency side is fixed (#1267), so a dry run is checked here
    deterministically; the random machine excuses T's dry-run reservation previews."""
    scenario_dry_run_respects_dependency_reservation(intermediate=intermediate)
    monkeypatch.setattr(CycleContext, "is_completion_blocked", lambda s, n: False)
    with expect_violation("P3C-DRYRUN-DEPENDENCY-RESERVATION"):
        scenario_dry_run_respects_dependency_reservation(intermediate=intermediate)


def _dry_run_preview_of(topology, dependency, reserved, subject) -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as root:
        world = LivenessWorld(Path(root), topology=topology)
        world.complete(dependency, CompletionPath.LABEL)
        world.set_reservation(reserved, True)
        observation = world.cycle(apply=False)
    require(
        "P3C-DRYRUN-RESERVATION",
        subject not in observation.promotion_issue_numbers,
        f"previewed {subject} under its own unreleased reservation: {observation}",
    )


@pytest.mark.parametrize("intermediate", [False, True], ids=["target", "intermediate"])
def test_control_dry_run_own_reservation_bypass_is_detected(monkeypatch, intermediate):
    from orchestune.dispatch.cycle import run as cycle_module

    topology = _INTERMEDIATE if intermediate else None
    dependency = 12 if intermediate else 11
    reserved = 11 if intermediate else DEPENDENT
    subject = 11 if intermediate else DEPENDENT

    _dry_run_preview_of(topology, dependency, reserved, subject)
    monkeypatch.setattr(
        cycle_module, "completion_mutation_blocked", lambda *a, **k: False
    )
    with expect_violation("P3C-DRYRUN-RESERVATION"):
        _dry_run_preview_of(topology, dependency, reserved, subject)


def test_dry_run_respects_target_own_reservation():
    _dry_run_preview_of(None, 11, DEPENDENT, DEPENDENT)


def test_dry_run_respects_intermediate_own_reservation():
    _dry_run_preview_of(_INTERMEDIATE, 12, 11, 11)


def scenario_recompute_target_waits_for_the_ledger_entry_of_a_completed_dependency():
    """#1281 counterexample 2b: a faulted apply cycle leaves 13 in the ledger.

    The fixture never creates a worktree, so the deviation of that entry cannot
    be evaluated and production holds the blocked-recompute T fail-closed.  The
    cycle with the entry is not fair; the next apply cycle collects it and T is
    queued within N = 1.
    """
    topology = LivenessTopology(
        (11, 12, 13), ("dep-a", "dep-b", "dep-c"), {}, (11, 12, 13)
    )
    machine = DependencyLivenessMachine()
    try:
        machine.start(topology=topology, recompute=True)
        machine.world.complete(11, CompletionPath.LABEL)
        machine.world.complete(12, CompletionPath.LABEL)
        machine.world.complete(13, CompletionPath.RECORD_COMPLETION)
        machine.fail_next(mode="before", op="remove")
        machine.cycle(apply=True, lag=False)
        require(
            "P3C-LIVENESS-BOUND",
            machine.world.oracle().active_entries == {13},
            "the faulted apply cycle must leave 13 in the ledger",
        )
        machine.cycle(apply=False, lag=False)
        held = machine.world.observations[-1]
        require(
            "P3C-LIVENESS-BOUND",
            not held.previewed and machine.fair_streak == 0,
            f"T is held while 13 stays in the ledger: {held}",
        )
        machine.cycle(apply=True, lag=False)
        promoted = machine.world.observations[-1]
        require(
            "P3C-LIVENESS-BOUND",
            promoted.promoted
            and machine.fair_streak == LIVENESS_BOUND
            and not machine.world.oracle().active_entries,
            f"the next apply cycle collects 13 and promotes T: {promoted}",
        )
    finally:
        machine.teardown()


def test_recompute_target_waits_for_the_ledger_entry_of_a_completed_dependency():
    scenario_recompute_target_waits_for_the_ledger_entry_of_a_completed_dependency()


def test_control_recompute_ledger_premise_removal_is_detected(monkeypatch):
    """Without the premise the held dry run is judged fair and must have promoted T."""
    monkeypatch.setattr(
        sys.modules[__name__], "recompute_ledger_hold", lambda observation: False
    )
    with expect_violation("P3C-LIVENESS-BOUND"):
        scenario_recompute_target_waits_for_the_ledger_entry_of_a_completed_dependency()


def test_recompute_ledger_premise_does_not_excuse_a_target_without_the_label():
    """The premise is scoped to blocked-recompute T (status repair has no such hold).

    Same series as the recompute scenario, but T has no recompute label: the
    entry of 13 stays in the ledger at the promotion point, the preview still
    shows T and the cycle counts toward the fair streak.
    """
    topology = LivenessTopology(
        (11, 12, 13), ("dep-a", "dep-b", "dep-c"), {}, (11, 12, 13)
    )
    machine = DependencyLivenessMachine()
    try:
        machine.start(topology=topology, recompute=False)
        machine.world.complete(11, CompletionPath.LABEL)
        machine.world.complete(12, CompletionPath.LABEL)
        machine.world.complete(13, CompletionPath.RECORD_COMPLETION)
        machine.fail_next(mode="before", op="remove")
        machine.cycle(apply=True, lag=False)
        machine.cycle(apply=False, lag=False)
        observation = machine.world.observations[-1]
        assert observation.at_promotion.active_entries == {13}
        assert not recompute_ledger_hold(observation)
        assert observation.previewed
        assert machine.fair_streak >= LIVENESS_BOUND
    finally:
        machine.teardown()


def scenario_prior_merge_dependency_keeps_its_label_after_faulted_apply_cycles():
    """#1281 counterexample 2 (fixed in #1300): lag must not strip 12's last label.

    The prior-merge repair writes 12 in both faulted cycles.  The same cycle's
    status repair used to act on the listing taken before that write and removed
    ``status:done`` under lag, so 12 left the listing and T never resolved.
    """
    topology = LivenessTopology((11, 12), ("dep-a", "dep-b"), {}, (11, 12))
    machine = DependencyLivenessMachine()
    try:
        machine.start(topology=topology, recompute=False)
        machine.world.complete(11, CompletionPath.LABEL)
        machine.world.complete(12, CompletionPath.PRIOR_MERGE)
        machine.fail_next(mode="after", op="add")
        machine.cycle(apply=True, lag=False)
        machine.fail_next(mode="after", op="remove")
        machine.cycle(apply=True, lag=True)
        # Violations of the cycles above are general failures.  From here on
        # the contract is judged: the cause boundary, then the dry run.
        require(
            "P3C-LIVENESS-PRIOR-MERGE-DRYRUN",
            machine.world.labels(12),
            "the status repair of the lagged cycle left 12 without a lifecycle label",
        )
        try:
            machine.cycle(apply=False, lag=False)
        except ContractViolation as violation:
            if violation.contract_id != "P3C-LIVENESS-BOUND":
                raise
            raise ContractViolation(
                "P3C-LIVENESS-PRIOR-MERGE-DRYRUN", violation.detail
            ) from violation
        machine.cycle(apply=True, lag=False)
        require(
            "P3C-LIVENESS-PRIOR-MERGE-DRYRUN",
            StatusLabel.QUEUED.value in machine.world.labels(),
            "the apply cycle after the preview promotes T",
        )
    finally:
        machine.teardown()


def test_prior_merge_dependency_keeps_its_label_after_faulted_apply_cycles():
    scenario_prior_merge_dependency_keeps_its_label_after_faulted_apply_cycles()


def test_control_prior_merge_repair_exclusion_removal_is_detected(monkeypatch):
    """The old behavior (no exclusion) strips 12's last label and T is not previewed."""
    monkeypatch.setattr(
        CycleContext, "is_prior_merge_repair_attempted", lambda self, number: False
    )
    with expect_violation("P3C-LIVENESS-PRIOR-MERGE-DRYRUN"):
        scenario_prior_merge_dependency_keeps_its_label_after_faulted_apply_cycles()


class _Drawn:
    """A fixed ``st.data()`` stand-in that replays one recorded draw."""

    def __init__(self, value: int) -> None:
        self.value = value

    def draw(self, strategy: object) -> int:
        del strategy
        return self.value


def test_late_finished_intermediate_promotion_is_reported_as_recovered():
    """#1343: the shrunk Hypothesis counterexample, replayed step by step.

    Cycle 0 adds ``queued`` to 11 but the removal of ``blocked`` fails. Cycle 1
    finishes that transition through the primary-status conflict repair, after
    the cycle's reports were delivered. Cycle 2 delivers it while dependency 13
    is revoked: the report is a late one, so it must not count as cycle 2's own
    promotion of 11.
    """
    machine = DependencyLivenessMachine()
    try:
        machine.start(
            topology=LivenessTopology(
                dep_issues=(11, 12, 13),
                t_depends_on=("dep-a", "dep-b"),
                issue_depends_on={11: ("dep-c",), 12: ("dep-c",)},
                required_to_promote=(11, 12),
            ),
            recompute=False,
        )
        machine.complete_dependency(data=_Drawn(13), path=CompletionPath.LABEL)
        machine.fail_next(op="remove", mode="before")
        machine.duplicate_completion(data=_Drawn(13))
        machine.duplicate_completion(data=_Drawn(13))
        machine.cycle(apply=True, lag=False)
        machine.cycle(apply=True, lag=False)
        machine.stale_snapshot(kind="revoke")
        machine.cycle(apply=True, lag=False)
        late = machine.world.observations[-1].reported_events
        assert [(e.issue_number, e.recovered) for e in late] == [(11, True)]
    finally:
        machine.teardown()
