"""TDD tests for C4 (#2617): cross-EPIC merge ordering, SCC cycle resolution, and retry budget."""

from __future__ import annotations

import pytest

from orchestune.dispatch.retry_policy import (
    DEFAULT_CONFLICT_RESOLUTION_MAX_ATTEMPTS,
    ConflictResolutionBudgetState,
    RetryDisposition,
    compute_conflict_lineage_id,
    consume_conflict_retry_attempt,
    effective_conflict_retry_limit,
    evaluate_conflict_retry_budget,
    merge_persisted_conflict_budget,
)
from orchestune.integrator.coordinator import evaluate_cross_epic_integration_order
from orchestune.integrator.merge_policy import (
    ConflictGroupKind,
    ConflictOrderAction,
    EpicCandidateFacts,
    StandaloneViability,
    decide_pairwise_viability,
    invalidate_order_plan,
    is_order_plan_stale,
    is_ww_conflict_resolved,
    plan_cross_epic_integration_order,
    tarjan_sccs,
)
from orchestune.read_dependencies.contracts import ReadCoverage
from orchestune.read_dependencies.cross_epic_contracts import (
    CompletenessCheckResult,
    CompletenessStatus,
    CrossEpicTarget,
    IncompleteReason,
    WriteSet,
)
from orchestune.read_dependencies.detection import (
    ConflictTaskNode,
    build_cross_epic_conflict_graph,
)

TARGET = CrossEpicTarget(repository="Saltmu/orchestune", target_ref="refs/heads/main")
MAIN_SHA = "a" * 40
OTHER_MAIN_SHA = "b" * 40
EXPECTED_DIGEST = "c" * 64


def _complete_check(
    *,
    generation: int = 1,
    expected_digest: str = EXPECTED_DIGEST,
) -> CompletenessCheckResult:
    return CompletenessCheckResult(
        status=CompletenessStatus.COMPLETE,
        reasons=(),
        detail="ok",
        publication_generation=generation,
        expected_set_digest=expected_digest,
        verified_records=(),
        allow_downstream_comparison=True,
        blocks_subsequent_merge=False,
    )


def _incomplete_check() -> CompletenessCheckResult:
    return CompletenessCheckResult(
        status=CompletenessStatus.EVIDENCE_INCOMPLETE,
        reasons=(IncompleteReason.MISSING_OBJECT,),
        detail="missing object",
        publication_generation=1,
        expected_set_digest=EXPECTED_DIGEST,
        verified_records=(),
        allow_downstream_comparison=False,
        blocks_subsequent_merge=True,
    )


def _make_node(
    parent: int,
    issue: int,
    *,
    reads: tuple[str, ...] | None = (),
    writes: tuple[str, ...] = (),
    coverage: ReadCoverage = ReadCoverage.COMPLETE,
) -> ConflictTaskNode:
    from orchestune.read_dependencies.cross_epic_contracts import WriteEntry

    entries = tuple(
        WriteEntry(
            change_kind="M",
            old_path=path,
            new_path=path,
            old_mode="100644",
            new_mode="100644",
            old_oid="1" * 40,
            new_oid="2" * 40,
        )
        for path in writes
    )
    return ConflictTaskNode(
        target=TARGET,
        parent_issue_number=parent,
        issue_number=issue,
        subtask_id=f"task-{issue}",
        claim_id=f"claim-{issue}",
        attempt_id=f"attempt-{issue}",
        implementation_generation=1,
        input_base_sha=MAIN_SHA,
        head_sha=f"{issue:040x}",
        declared_reads=reads,
        read_coverage=coverage,
        write_set=WriteSet(entries=entries),
        evidence_digest=f"{parent:032x}{issue:032x}",
    )


def _make_facts(  # noqa: PLR0913
    parent: int,
    *,
    viability: StandaloneViability = StandaloneViability.VIABLE,
    is_started: bool = False,
    priority: int = 10,
    evidence_complete: bool = True,
    plan_dag_ready: bool = True,
    approved: bool = True,
    required_review_passed: bool = True,
    required_ci_passed: bool = True,
    head_sha: str | None = None,
    ww_dual_acceptance_verified: bool = False,
) -> EpicCandidateFacts:
    return EpicCandidateFacts(
        parent_issue_number=parent,
        target_main_sha=MAIN_SHA,
        parent_head_sha=head_sha or f"{parent:040x}",
        publication_generation=1,
        expected_set_digest=EXPECTED_DIGEST,
        evidence_complete=evidence_complete,
        plan_dag_ready=plan_dag_ready,
        approved=approved,
        required_review_passed=required_review_passed,
        required_ci_passed=required_ci_passed,
        viability=viability,
        is_started=is_started,
        priority=priority,
        ww_dual_acceptance_verified=ww_dual_acceptance_verified,
    )


class TestPairwiseViabilityDecisionTable:
    """All 9 cells of the C4 standalone-viability decision table."""

    def test_viable_and_viable_uses_started_then_priority_then_parent_number(
        self,
    ) -> None:
        a = _make_facts(100, is_started=False, priority=1)
        b = _make_facts(200, is_started=True, priority=99)
        act_a, act_b, reason = decide_pairwise_viability(
            a.effective_viability(), b.effective_viability(), a_facts=a, b_facts=b
        )
        assert (act_a, act_b) == (
            ConflictOrderAction.WAIT_FOR_PREDECESSOR,
            ConflictOrderAction.PROCEED_FIRST,
        )
        assert "priority" in reason

        c = _make_facts(300, is_started=True, priority=5)
        d = _make_facts(200, is_started=True, priority=5)
        act_c, act_d, _ = decide_pairwise_viability(
            c.effective_viability(), d.effective_viability(), a_facts=c, b_facts=d
        )
        assert (act_c, act_d) == (
            ConflictOrderAction.WAIT_FOR_PREDECESSOR,
            ConflictOrderAction.PROCEED_FIRST,
        )

    def test_viable_vs_not_viable_picks_viable_first(self) -> None:
        a = _make_facts(200, viability=StandaloneViability.VIABLE, priority=99)
        b = _make_facts(
            100, viability=StandaloneViability.NOT_VIABLE, is_started=True, priority=1
        )
        act_a, act_b, _ = decide_pairwise_viability(
            a.effective_viability(), b.effective_viability(), a_facts=a, b_facts=b
        )
        assert (act_a, act_b) == (
            ConflictOrderAction.PROCEED_FIRST,
            ConflictOrderAction.WAIT_FOR_PREDECESSOR,
        )
        act_b2, act_a2, _ = decide_pairwise_viability(
            b.effective_viability(), a.effective_viability(), a_facts=b, b_facts=a
        )
        assert (act_b2, act_a2) == (
            ConflictOrderAction.WAIT_FOR_PREDECESSOR,
            ConflictOrderAction.PROCEED_FIRST,
        )

    def test_both_not_viable_holds_both_for_human_review(self) -> None:
        a = _make_facts(100, viability=StandaloneViability.NOT_VIABLE)
        b = _make_facts(200, viability=StandaloneViability.NOT_VIABLE)
        act_a, act_b, reason = decide_pairwise_viability(
            a.effective_viability(), b.effective_viability(), a_facts=a, b_facts=b
        )
        assert act_a is ConflictOrderAction.HOLD_HUMAN_REVIEW
        assert act_b is ConflictOrderAction.HOLD_HUMAN_REVIEW
        assert "not_viable" in reason

    @pytest.mark.parametrize(
        ("va", "vb"),
        [
            (StandaloneViability.UNKNOWN, StandaloneViability.VIABLE),
            (StandaloneViability.UNKNOWN, StandaloneViability.NOT_VIABLE),
            (StandaloneViability.UNKNOWN, StandaloneViability.UNKNOWN),
            (StandaloneViability.VIABLE, StandaloneViability.UNKNOWN),
            (StandaloneViability.NOT_VIABLE, StandaloneViability.UNKNOWN),
        ],
    )
    def test_any_unknown_holds_both_in_conflict_pair(
        self, va: StandaloneViability, vb: StandaloneViability
    ) -> None:
        a = _make_facts(100, viability=va)
        b = _make_facts(200, viability=vb)
        act_a, act_b, reason = decide_pairwise_viability(va, vb, a_facts=a, b_facts=b)
        assert act_a is ConflictOrderAction.HOLD_UNKNOWN
        assert act_b is ConflictOrderAction.HOLD_UNKNOWN
        assert "unknown" in reason

    def test_incomplete_evidence_forces_unknown_viability(self) -> None:
        a = _make_facts(
            100, viability=StandaloneViability.VIABLE, evidence_complete=False
        )
        assert a.effective_viability() is StandaloneViability.UNKNOWN


class TestTarjanSccs:
    def test_three_way_cycle_detected_deterministically(self) -> None:
        sccs = tarjan_sccs({30, 10, 20, 40}, [(10, 20), (20, 30), (30, 10), (30, 40)])
        assert sccs == ((10, 20, 30), (40,))


class TestCrossEpicOrderPlan:
    def test_one_way_wr_is_not_misclassified_as_mutual_cycle(self) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[
                _make_node(100, 1, writes=("shared.py",)),
                _make_node(200, 2, reads=("shared.py",)),
            ],
            completeness=_complete_check(),
        )
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={100: _make_facts(100), 200: _make_facts(200)},
        )
        assert len(plan.groups) == 1
        assert plan.groups[0].kind is ConflictGroupKind.DIRECTED_DEPENDENCY
        assert plan.groups[0].ordered_parents == (100, 200)

    def test_mutual_wr_with_one_viable_picks_viable_and_waits_other(self) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[
                _make_node(100, 1, reads=("b.py",), writes=("a.py",)),
                _make_node(200, 2, reads=("a.py",), writes=("b.py",)),
            ],
            completeness=_complete_check(),
        )
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={
                100: _make_facts(100, viability=StandaloneViability.NOT_VIABLE),
                200: _make_facts(200, viability=StandaloneViability.VIABLE),
            },
        )
        group = plan.groups[0]
        assert group.kind is ConflictGroupKind.MUTUAL_DEPENDENCY
        assert group.sccs == ((100, 200),)
        decisions = {d.parent_issue_number: d.action for d in plan.decisions}
        assert decisions[200] is ConflictOrderAction.PROCEED_FIRST
        assert decisions[100] is ConflictOrderAction.WAIT_FOR_PREDECESSOR

    def test_mutual_wr_both_not_viable_holds_both_while_independent_c_continues(
        self,
    ) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[
                _make_node(100, 1, reads=("b.py",), writes=("a.py",)),
                _make_node(200, 2, reads=("a.py",), writes=("b.py",)),
                _make_node(300, 3, reads=("c_in.py",), writes=("c_out.py",)),
            ],
            completeness=_complete_check(),
        )
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={
                100: _make_facts(100, viability=StandaloneViability.NOT_VIABLE),
                200: _make_facts(200, viability=StandaloneViability.NOT_VIABLE),
                300: _make_facts(300, viability=StandaloneViability.VIABLE),
            },
        )
        decisions = {d.parent_issue_number: d.action for d in plan.decisions}
        assert decisions[100] is ConflictOrderAction.HOLD_HUMAN_REVIEW
        assert decisions[200] is ConflictOrderAction.HOLD_HUMAN_REVIEW
        assert decisions[300] is ConflictOrderAction.CONTINUE_INDEPENDENT
        assert plan.independent_parents == (300,)
        assert plan.held_parents == (100, 200)

    def test_three_way_cycle_order_independent_of_input_order(self) -> None:
        nodes_fwd = [
            _make_node(100, 1, reads=("z.py",), writes=("x.py",)),
            _make_node(200, 2, reads=("x.py",), writes=("y.py",)),
            _make_node(300, 3, reads=("y.py",), writes=("z.py",)),
        ]
        nodes_rev = list(reversed(nodes_fwd))
        cands = {
            300: _make_facts(300, priority=1),
            100: _make_facts(100, priority=2),
            200: _make_facts(200, priority=3),
        }
        g1 = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=nodes_fwd,
            completeness=_complete_check(),
        )
        g2 = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=nodes_rev,
            completeness=_complete_check(),
        )
        p1 = plan_cross_epic_integration_order(graph=g1, candidates=cands)
        p2 = plan_cross_epic_integration_order(
            graph=g2, candidates=dict(reversed(list(cands.items())))
        )
        assert p1.selection_digest == p2.selection_digest
        assert p1.groups[0].sccs == ((100, 200, 300),)
        assert p1.groups[0].ordered_parents == (300, 100, 200)

    def test_ww_conflict_remains_unresolved_even_after_order_and_automerge(
        self,
    ) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[
                _make_node(100, 1, writes=("common.py",)),
                _make_node(200, 2, writes=("common.py",)),
            ],
            completeness=_complete_check(),
        )
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={100: _make_facts(100), 200: _make_facts(200)},
        )
        group = plan.groups[0]
        assert group.kind is ConflictGroupKind.WW_CONFLICT
        assert group.ww_unresolved is True
        assert all(d.ww_unresolved for d in group.decisions)
        assert not is_ww_conflict_resolved(
            order_decided=True,
            git_automerge_succeeded=True,
            successor_rebased_on_predecessor=False,
            predecessor_acceptance_verified=False,
            successor_acceptance_verified=False,
            shared_contracts_verified=False,
            required_review_passed=False,
            required_ci_passed=False,
        )
        assert not is_ww_conflict_resolved(
            order_decided=True,
            git_automerge_succeeded=True,
            successor_rebased_on_predecessor=True,
            predecessor_acceptance_verified=False,
            successor_acceptance_verified=True,
            shared_contracts_verified=True,
            required_review_passed=True,
            required_ci_passed=True,
        )
        assert is_ww_conflict_resolved(
            order_decided=True,
            git_automerge_succeeded=True,
            successor_rebased_on_predecessor=True,
            predecessor_acceptance_verified=True,
            successor_acceptance_verified=True,
            shared_contracts_verified=True,
            required_review_passed=True,
            required_ci_passed=True,
        )

    def test_unbounded_incomplete_graph_holds_every_parent(self) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[
                _make_node(100, 1, writes=("a.py",)),
                _make_node(300, 3, writes=("c.py",)),
            ],
            completeness=_incomplete_check(),
        )
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={100: _make_facts(100), 300: _make_facts(300)},
        )
        assert plan.independent_parents == ()
        assert plan.held_parents == (100, 300)
        assert all(d.action is ConflictOrderAction.HOLD_UNKNOWN for d in plan.decisions)

    def test_missing_candidate_facts_holds_conflict_group(self) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[
                _make_node(100, 1, writes=("shared.py",)),
                _make_node(200, 2, reads=("shared.py",)),
            ],
            completeness=_complete_check(),
        )
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={100: _make_facts(100)},
        )
        decisions = {d.parent_issue_number: d.action for d in plan.decisions}
        assert decisions[100] is ConflictOrderAction.HOLD_UNKNOWN
        assert decisions[200] is ConflictOrderAction.HOLD_UNKNOWN

    def test_precondition_failure_blocks_proceed_first(self) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[
                _make_node(100, 1, writes=("shared.py",)),
                _make_node(200, 2, reads=("shared.py",)),
            ],
            completeness=_complete_check(),
        )
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={
                100: _make_facts(100, approved=False),
                200: _make_facts(200, required_ci_passed=False),
            },
        )
        assert all(
            d.action is ConflictOrderAction.HOLD_HUMAN_REVIEW for d in plan.decisions
        )

    def test_order_plan_staleness_and_invalidation_on_generation_change(self) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[
                _make_node(100, 1, writes=("shared.py",)),
                _make_node(200, 2, reads=("shared.py",)),
            ],
            completeness=_complete_check(),
        )
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={100: _make_facts(100), 200: _make_facts(200)},
        )
        heads = {100: f"{100:040x}", 200: f"{200:040x}"}
        assert is_order_plan_stale(
            plan,
            current_main_sha=MAIN_SHA,
            current_publication_generation=1,
            current_expected_set_digest=EXPECTED_DIGEST,
            current_graph_digest=graph.graph_digest,
            current_parent_head_shas=heads,
        ) == (False, None)
        stale, reason = is_order_plan_stale(
            plan,
            current_main_sha=OTHER_MAIN_SHA,
            current_publication_generation=1,
            current_expected_set_digest=EXPECTED_DIGEST,
            current_graph_digest=graph.graph_digest,
            current_parent_head_shas=heads,
        )
        assert stale is True
        assert reason == "main_sha_changed"
        invalidated = invalidate_order_plan(plan, reason=reason)
        assert invalidated.plan_invalidated is True
        assert all(
            d.action is ConflictOrderAction.INVALIDATED_RE_EVALUATE
            for d in invalidated.decisions
        )

    def test_fail_closed_required_args_cannot_be_omitted(self) -> None:
        with pytest.raises(TypeError):
            plan_cross_epic_integration_order()  # type: ignore[call-arg]
        with pytest.raises(TypeError):
            is_ww_conflict_resolved(order_decided=True, git_automerge_succeeded=True)  # type: ignore[call-arg]


class TestConflictResolutionRetryBudget:
    def test_initial_limit_is_two_and_tighter_purpose_limit_wins(self) -> None:
        assert DEFAULT_CONFLICT_RESOLUTION_MAX_ATTEMPTS == 2
        assert effective_conflict_retry_limit(5, existing_purpose_limit=None) == 2
        assert effective_conflict_retry_limit(2, existing_purpose_limit=1) == 1
        assert effective_conflict_retry_limit(1, existing_purpose_limit=3) == 1

    def test_budget_is_monotonic_across_head_update_reclaim_and_restart(self) -> None:
        lineage = compute_conflict_lineage_id("w_w", ["p200:i2", "p100:i1"], "gen-1")
        state = ConflictResolutionBudgetState(
            lineage_id=lineage,
            conflict_cause="w_w",
            related_tasks=("p100:i1", "p200:i2"),
            origin_artifact_generation="gen-1",
            attempts_used=0,
            max_attempts=DEFAULT_CONFLICT_RESOLUTION_MAX_ATTEMPTS,
            external_invalidation_budget_id="c6b-pr-2542",
        )
        disp1, s1 = consume_conflict_retry_attempt(
            state,
            reason="fix_attempt_1",
            head_sha="1" * 40,
            claim_id="claim-1",
            max_attempts=2,
            existing_purpose_limit=None,
        )
        assert disp1 is RetryDisposition.NEW
        assert s1.attempts_used == 1

        # Simulate restart + HEAD update + re-claim with stale copy having attempts_used=0
        reloaded = ConflictResolutionBudgetState.from_dict(s1.to_dict())
        merged = merge_persisted_conflict_budget(state, reloaded)
        assert merged.attempts_used == 1
        assert merged.external_invalidation_budget_id == "c6b-pr-2542"

        disp2, s2 = consume_conflict_retry_attempt(
            merged,
            reason="fix_attempt_2_after_reclaim",
            head_sha="2" * 40,
            claim_id="claim-2",
            max_attempts=2,
            existing_purpose_limit=None,
        )
        assert disp2 is RetryDisposition.NEW
        assert s2.attempts_used == 2

        disp3, s3 = consume_conflict_retry_attempt(
            s2,
            reason="attempt_3_must_exhaust",
            head_sha="3" * 40,
            claim_id="claim-3",
            max_attempts=2,
            existing_purpose_limit=None,
        )
        assert disp3 is RetryDisposition.EXHAUSTED
        assert s3.attempts_used == 2
        assert (
            evaluate_conflict_retry_budget(
                s3, max_attempts=2, existing_purpose_limit=None
            )
            is RetryDisposition.EXHAUSTED
        )

    def test_corrupt_or_mismatched_budget_state_fails_closed(self) -> None:
        with pytest.raises(ValueError, match="related_tasks"):
            ConflictResolutionBudgetState.from_dict({"attempts_used": 0})
        with pytest.raises(ValueError, match="lineage_id"):
            ConflictResolutionBudgetState.from_dict(
                {"attempts_used": 0, "related_tasks": ["t1"]}
            )
        a = ConflictResolutionBudgetState(
            lineage_id="id-a",
            conflict_cause="w_w",
            related_tasks=("t1",),
            origin_artifact_generation="g1",
            attempts_used=1,
            max_attempts=2,
        )
        b = ConflictResolutionBudgetState(
            lineage_id="id-b",
            conflict_cause="w_w",
            related_tasks=("t2",),
            origin_artifact_generation="g1",
            attempts_used=0,
            max_attempts=2,
        )
        with pytest.raises(ValueError, match="lineage_id"):
            merge_persisted_conflict_budget(a, b)


class TestCoordinatorCrossEpicHelpers:
    def test_evaluate_and_record_retry_via_coordinator(self) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[
                _make_node(100, 1, reads=("b.py",), writes=("a.py",)),
                _make_node(200, 2, reads=("a.py",), writes=("b.py",)),
            ],
            completeness=_complete_check(),
        )
        plan = evaluate_cross_epic_integration_order(
            graph=graph,
            candidates={100: _make_facts(100), 200: _make_facts(200)},
            current_main_sha=MAIN_SHA,
            current_publication_generation=1,
            current_expected_set_digest=EXPECTED_DIGEST,
        )
        assert not plan.plan_invalidated
        lineage = compute_conflict_lineage_id("mutual_wr", ("p100:i1", "p200:i2"), "g1")
        state = ConflictResolutionBudgetState(
            lineage_id=lineage,
            conflict_cause="mutual_wr",
            related_tasks=("p100:i1", "p200:i2"),
            origin_artifact_generation="g1",
            attempts_used=0,
            max_attempts=2,
        )
        disp, updated = consume_conflict_retry_attempt(
            state,
            reason="retry_mutual_wr",
            head_sha="4" * 40,
            claim_id="claim-9",
            max_attempts=2,
            existing_purpose_limit=None,
        )
        assert disp is RetryDisposition.NEW
        assert updated.attempts_used == 1


class TestCodexReviewFixes:
    """Regression tests for PR #2634 @codex review findings and same-pattern audit."""

    def test_ww_conflict_selects_eligible_candidate_over_higher_priority_ineligible(
        self,
    ) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[
                _make_node(100, 1, writes=("common.py",)),
                _make_node(200, 2, writes=("common.py",)),
            ],
            completeness=_complete_check(),
        )
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={
                100: _make_facts(
                    100,
                    viability=StandaloneViability.NOT_VIABLE,
                    priority=1,
                    approved=False,
                ),
                200: _make_facts(
                    200,
                    viability=StandaloneViability.VIABLE,
                    priority=99,
                    approved=True,
                ),
            },
        )
        decisions = {d.parent_issue_number: d.action for d in plan.decisions}
        assert decisions[200] is ConflictOrderAction.PROCEED_FIRST
        assert decisions[100] is ConflictOrderAction.WAIT_FOR_PREDECESSOR
        assert plan.groups[0].ordered_parents[0] == 200
        assert plan.groups[0].ww_unresolved is True

    def test_acyclic_wr_holds_group_when_predecessor_is_ineligible(self) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[
                _make_node(100, 1, writes=("shared.py",)),
                _make_node(200, 2, reads=("shared.py",)),
            ],
            completeness=_complete_check(),
        )
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={
                100: _make_facts(
                    100,
                    viability=StandaloneViability.NOT_VIABLE,
                    approved=False,
                ),
                200: _make_facts(200, viability=StandaloneViability.VIABLE),
            },
        )
        decisions = {d.parent_issue_number: d.action for d in plan.decisions}
        assert decisions[100] is ConflictOrderAction.HOLD_HUMAN_REVIEW
        assert decisions[200] is ConflictOrderAction.HOLD_HUMAN_REVIEW
        assert plan.groups[0].ordered_parents == ()

    def test_pairwise_viability_respects_preconditions_met(self) -> None:
        a = _make_facts(100, viability=StandaloneViability.VIABLE, approved=False)
        b = _make_facts(200, viability=StandaloneViability.VIABLE, approved=True)
        act_a, act_b, _ = decide_pairwise_viability(
            a.effective_viability(), b.effective_viability(), a_facts=a, b_facts=b
        )
        assert (act_a, act_b) == (
            ConflictOrderAction.WAIT_FOR_PREDECESSOR,
            ConflictOrderAction.PROCEED_FIRST,
        )
        c = _make_facts(
            300, viability=StandaloneViability.VIABLE, required_ci_passed=False
        )
        act_a2, act_c2, _ = decide_pairwise_viability(
            a.effective_viability(), c.effective_viability(), a_facts=a, b_facts=c
        )
        assert act_a2 is ConflictOrderAction.HOLD_HUMAN_REVIEW
        assert act_c2 is ConflictOrderAction.HOLD_HUMAN_REVIEW

    @pytest.mark.parametrize(
        "override",
        [
            {"target_main_sha": OTHER_MAIN_SHA},
            {"publication_generation": 99},
            {"expected_set_digest": "f" * 64},
        ],
    )
    def test_candidate_generation_mismatch_holds_conflict_group(
        self, override: dict[str, object]
    ) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[
                _make_node(100, 1, writes=("shared.py",)),
                _make_node(200, 2, reads=("shared.py",)),
            ],
            completeness=_complete_check(),
        )
        stale_100 = EpicCandidateFacts(
            parent_issue_number=100,
            target_main_sha=str(override.get("target_main_sha", MAIN_SHA)),
            parent_head_sha=f"{100:040x}",
            publication_generation=override.get("publication_generation", 1),  # type: ignore[arg-type]
            expected_set_digest=str(
                override.get("expected_set_digest", EXPECTED_DIGEST)
            ),
            evidence_complete=True,
            plan_dag_ready=True,
            approved=True,
            required_review_passed=True,
            required_ci_passed=True,
            viability=StandaloneViability.VIABLE,
            is_started=False,
            priority=1,
        )
        plan = evaluate_cross_epic_integration_order(
            graph=graph,
            candidates={100: stale_100, 200: _make_facts(200)},
            current_main_sha=MAIN_SHA,
            current_publication_generation=1,
            current_expected_set_digest=EXPECTED_DIGEST,
        )
        assert all(d.action is ConflictOrderAction.HOLD_UNKNOWN for d in plan.decisions)

    def test_independent_parent_with_stale_generation_is_held(self) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[_make_node(300, 3, reads=("c.py",), writes=("d.py",))],
            completeness=_complete_check(),
        )
        stale_c = EpicCandidateFacts(
            parent_issue_number=300,
            target_main_sha=MAIN_SHA,
            parent_head_sha=f"{300:040x}",
            publication_generation=2,
            expected_set_digest=EXPECTED_DIGEST,
            evidence_complete=True,
            plan_dag_ready=True,
            approved=True,
            required_review_passed=True,
            required_ci_passed=True,
            viability=StandaloneViability.VIABLE,
            is_started=False,
            priority=1,
        )
        plan = plan_cross_epic_integration_order(graph=graph, candidates={300: stale_c})
        assert plan.independent_parents == ()
        assert plan.held_parents == (300,)
        assert plan.decisions[0].action is ConflictOrderAction.HOLD_UNKNOWN

    def test_bounded_unknown_holds_only_unknown_parent_keeps_independent_c(
        self,
    ) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[
                _make_node(
                    10, 101, reads=None, writes=(), coverage=ReadCoverage.PARTIAL
                ),
                _make_node(
                    30, 301, reads=(), writes=(), coverage=ReadCoverage.COMPLETE
                ),
            ],
            completeness=_complete_check(),
        )
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={10: _make_facts(10), 30: _make_facts(30)},
        )
        decisions = {d.parent_issue_number: d.action for d in plan.decisions}
        assert decisions[10] is ConflictOrderAction.HOLD_UNKNOWN
        assert decisions[30] is ConflictOrderAction.CONTINUE_INDEPENDENT
        assert plan.independent_parents == (30,)
        assert plan.held_parents == (10,)

    def test_mixed_scc_and_downstream_selects_from_source_scc(self) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[
                _make_node(100, 1, reads=("b.py",), writes=("a.py",)),
                _make_node(200, 2, reads=("a.py",), writes=("b.py",)),
                _make_node(300, 3, reads=("b.py",), writes=("c.py",)),
            ],
            completeness=_complete_check(),
        )
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={
                100: _make_facts(100, priority=1),
                200: _make_facts(200, priority=2),
                300: _make_facts(300, priority=0),
            },
        )
        decisions = {d.parent_issue_number: d.action for d in plan.decisions}
        assert decisions[100] is ConflictOrderAction.PROCEED_FIRST
        assert decisions[200] is ConflictOrderAction.WAIT_FOR_PREDECESSOR
        assert decisions[300] is ConflictOrderAction.WAIT_FOR_PREDECESSOR
        assert plan.groups[0].ordered_parents == (100, 200, 300)

    def test_mixed_scc_and_downstream_holds_when_source_scc_ineligible(self) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[
                _make_node(100, 1, reads=("b.py",), writes=("a.py",)),
                _make_node(200, 2, reads=("a.py",), writes=("b.py",)),
                _make_node(300, 3, reads=("b.py",), writes=("c.py",)),
            ],
            completeness=_complete_check(),
        )
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={
                100: _make_facts(100, viability=StandaloneViability.NOT_VIABLE),
                200: _make_facts(200, viability=StandaloneViability.NOT_VIABLE),
                300: _make_facts(300, priority=0),
            },
        )
        assert all(
            d.action is ConflictOrderAction.HOLD_HUMAN_REVIEW for d in plan.decisions
        )
        assert plan.groups[0].reason == "eligible_candidate_blocked_by_predecessor"

    def test_mixed_scc_selects_eligible_member_inside_source_scc(self) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[
                _make_node(100, 1, reads=("b.py",), writes=("a.py",)),
                _make_node(200, 2, reads=("a.py",), writes=("b.py",)),
                _make_node(300, 3, reads=("b.py",), writes=("c.py",)),
            ],
            completeness=_complete_check(),
        )
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={
                100: _make_facts(
                    100, viability=StandaloneViability.NOT_VIABLE, priority=0
                ),
                200: _make_facts(200, priority=2),
                300: _make_facts(300, priority=0),
            },
        )
        decisions = {d.parent_issue_number: d.action for d in plan.decisions}
        assert decisions[200] is ConflictOrderAction.PROCEED_FIRST
        assert decisions[100] is ConflictOrderAction.WAIT_FOR_PREDECESSOR
        assert decisions[300] is ConflictOrderAction.WAIT_FOR_PREDECESSOR
        assert plan.groups[0].ordered_parents == (200, 100, 300)

    def test_candidate_without_graph_nodes_is_held_unknown(self) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[_make_node(100, 1, reads=("a.py",), writes=("b.py",))],
            completeness=_complete_check(),
        )
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={100: _make_facts(100), 200: _make_facts(200)},
        )
        decisions = {d.parent_issue_number: d.action for d in plan.decisions}
        assert decisions[100] is ConflictOrderAction.CONTINUE_INDEPENDENT
        assert decisions[200] is ConflictOrderAction.HOLD_UNKNOWN
        assert plan.independent_parents == (100,)
        assert plan.held_parents == (200,)

    def test_evaluate_invalidates_independent_decision_on_main_sha_drift(self) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[_make_node(300, 3, reads=("c.py",), writes=("d.py",))],
            completeness=_complete_check(),
        )
        plan = evaluate_cross_epic_integration_order(
            graph=graph,
            candidates={300: _make_facts(300)},
            current_main_sha="f" * 40,
            current_publication_generation=1,
            current_expected_set_digest=EXPECTED_DIGEST,
        )
        assert plan.plan_invalidated is True
        assert plan.independent_parents == ()
        assert all(
            d.action is ConflictOrderAction.INVALIDATED_RE_EVALUATE
            for d in plan.decisions
        )

    def test_evaluate_invalidates_independent_decision_on_publication_drift(
        self,
    ) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[_make_node(300, 3, reads=("c.py",), writes=("d.py",))],
            completeness=_complete_check(),
        )
        plan = evaluate_cross_epic_integration_order(
            graph=graph,
            candidates={300: _make_facts(300)},
            current_main_sha=MAIN_SHA,
            current_publication_generation=2,
            current_expected_set_digest=EXPECTED_DIGEST,
        )
        assert plan.plan_invalidated is True
        assert plan.independent_parents == ()
        assert all(
            d.action is ConflictOrderAction.INVALIDATED_RE_EVALUATE
            for d in plan.decisions
        )

    def test_invalidate_order_plan_on_parent_head_drift_invalidates_independent(
        self,
    ) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[_make_node(300, 3, reads=("c.py",), writes=("d.py",))],
            completeness=_complete_check(),
        )
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={300: _make_facts(300)},
        )
        assert plan.independent_parents == (300,)
        stale, reason = is_order_plan_stale(
            plan,
            current_main_sha=MAIN_SHA,
            current_publication_generation=1,
            current_expected_set_digest=EXPECTED_DIGEST,
            current_graph_digest=graph.graph_digest,
            current_parent_head_shas={300: "e" * 40},
        )
        assert stale is True
        invalidated = invalidate_order_plan(plan, reason=reason or "changed")
        assert invalidated.plan_invalidated is True
        assert invalidated.independent_parents == ()
        assert all(
            d.action is ConflictOrderAction.INVALIDATED_RE_EVALUATE
            for d in invalidated.decisions
        )

    def test_invalidate_order_plan_clears_all_old_actions_in_mixed_plan(self) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[
                _make_node(100, 1, reads=(), writes=("shared.py",)),
                _make_node(200, 2, reads=(), writes=("shared.py",)),
                _make_node(300, 3, reads=("c.py",), writes=("d.py",)),
            ],
            completeness=_complete_check(),
        )
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={
                100: _make_facts(100, priority=1),
                200: _make_facts(200, priority=2),
                300: _make_facts(300, priority=1),
            },
        )
        invalidated = invalidate_order_plan(plan, reason="main_sha_changed")
        assert invalidated.plan_invalidated is True
        assert invalidated.independent_parents == ()
        assert all(g.ordered_parents == () for g in invalidated.groups)
        assert all(
            d.action is ConflictOrderAction.INVALIDATED_RE_EVALUATE
            and d.predecessor_parent_issue_numbers == ()
            for d in invalidated.decisions
        )

    def test_independent_parent_not_viable_is_held_human_review(self) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[_make_node(300, 3, reads=("c.py",), writes=("d.py",))],
            completeness=_complete_check(),
        )
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={
                300: _make_facts(300, viability=StandaloneViability.NOT_VIABLE)
            },
        )
        assert plan.independent_parents == ()
        assert plan.held_parents == (300,)
        assert plan.decisions[0].action is ConflictOrderAction.HOLD_HUMAN_REVIEW

    def test_independent_parent_unknown_viability_is_held_unknown(self) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[_make_node(300, 3, reads=("c.py",), writes=("d.py",))],
            completeness=_complete_check(),
        )
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={300: _make_facts(300, viability=StandaloneViability.UNKNOWN)},
        )
        assert plan.independent_parents == ()
        assert plan.held_parents == (300,)
        assert plan.decisions[0].action is ConflictOrderAction.HOLD_UNKNOWN
