"""TDD tests for C4 (#2617): cross-EPIC merge ordering, SCC cycle resolution, and retry budget."""

from __future__ import annotations

import pytest

from orchestune.integrator.coordinator import evaluate_cross_epic_integration_order
from orchestune.integrator.merge_policy import (
    ConflictOrderAction,
    EpicCandidateFacts,
    StandaloneViability,
    decide_pairwise_viability,
    invalidate_order_plan,
    is_order_plan_stale,
    plan_cross_epic_integration_order,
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
    SharedContractScope,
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
        from orchestune.integrator.merge_policy import OrderSelectionGeneration

        plan = evaluate_cross_epic_integration_order(
            graph=graph,
            candidates={100: stale_100, 200: _make_facts(200)},
            load_current=lambda: OrderSelectionGeneration(
                comparison_main_sha=MAIN_SHA,
                publication_generation=1,
                expected_set_digest=EXPECTED_DIGEST,
                graph_digest=graph.graph_digest,
                parent_head_shas=(
                    (100, stale_100.parent_head_sha),
                    (200, f"{200:040x}"),
                ),
            ),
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
        from orchestune.integrator.merge_policy import OrderSelectionGeneration

        plan = evaluate_cross_epic_integration_order(
            graph=graph,
            candidates={300: _make_facts(300)},
            load_current=lambda: OrderSelectionGeneration(
                comparison_main_sha="f" * 40,
                publication_generation=1,
                expected_set_digest=EXPECTED_DIGEST,
                graph_digest=graph.graph_digest,
                parent_head_shas=((300, f"{300:040x}"),),
            ),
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
        from orchestune.integrator.merge_policy import OrderSelectionGeneration

        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[_make_node(300, 3, reads=("c.py",), writes=("d.py",))],
            completeness=_complete_check(),
        )
        plan = evaluate_cross_epic_integration_order(
            graph=graph,
            candidates={300: _make_facts(300)},
            load_current=lambda: OrderSelectionGeneration(
                comparison_main_sha=MAIN_SHA,
                publication_generation=2,
                expected_set_digest=EXPECTED_DIGEST,
                graph_digest=graph.graph_digest,
                parent_head_shas=((300, f"{300:040x}"),),
            ),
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

    def test_ww_conflict_stays_unresolved_when_ci_or_review_fails(self) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[
                _make_node(100, 1, reads=(), writes=("shared.py",)),
                _make_node(200, 2, reads=(), writes=("shared.py",)),
            ],
            completeness=_complete_check(),
        )
        for ci_ok, review_ok in ((False, True), (True, False)):
            plan = plan_cross_epic_integration_order(
                graph=graph,
                candidates={
                    100: _make_facts(100, ww_dual_acceptance_verified=True),
                    200: _make_facts(
                        200,
                        ww_dual_acceptance_verified=True,
                        required_ci_passed=ci_ok,
                        required_review_passed=review_ok,
                    ),
                },
            )
            assert plan.groups[0].ww_unresolved is True
            assert all(d.ww_unresolved for d in plan.decisions)

    def test_ww_conflict_requires_full_section_4_4_gates(self) -> None:
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[
                _make_node(100, 1, reads=(), writes=("shared.py",)),
                _make_node(200, 2, reads=(), writes=("shared.py",)),
            ],
            completeness=_complete_check(),
        )

        def _full_facts(p: int) -> EpicCandidateFacts:
            return EpicCandidateFacts(
                parent_issue_number=p,
                target_main_sha=MAIN_SHA,
                parent_head_sha=f"{p:040x}",
                publication_generation=1,
                expected_set_digest=EXPECTED_DIGEST,
                evidence_complete=True,
                plan_dag_ready=True,
                approved=True,
                required_review_passed=True,
                required_ci_passed=True,
                viability=StandaloneViability.VIABLE,
                is_started=False,
                priority=p,
                ww_dual_acceptance_verified=True,
                ww_shared_contracts_verified=True,
                ww_successor_rebased_on_predecessor=True,
            )

        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={100: _full_facts(100), 200: _full_facts(200)},
        )
        assert plan.groups[0].ww_unresolved is True
        assert all(d.ww_unresolved is True for d in plan.decisions)

    def test_same_parent_wr_conflict_is_independent_at_parent_scope(self) -> None:
        writer = _make_node(100, 101, reads=(), writes=("shared.py",))
        reader = _make_node(100, 102, reads=("shared.py",), writes=())
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[writer, reader],
            completeness=_complete_check(),
        )
        assert writer.node_key not in graph.independent_node_keys
        assert reader.node_key not in graph.independent_node_keys

        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={100: _make_facts(100)},
        )
        assert plan.independent_parents == (100,)
        assert plan.held_parents == ()
        assert plan.decisions[0].action is ConflictOrderAction.CONTINUE_INDEPENDENT
        assert plan.decisions[0].reason == "provably_independent"

    def test_same_parent_ww_conflict_is_independent_at_parent_scope(self) -> None:
        writer_a = _make_node(100, 101, reads=(), writes=("shared.py",))
        writer_b = _make_node(100, 102, reads=(), writes=("shared.py",))
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[writer_a, writer_b],
            completeness=_complete_check(),
        )
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={100: _make_facts(100)},
        )
        assert plan.independent_parents == (100,)
        assert plan.held_parents == ()
        assert plan.decisions[0].action is ConflictOrderAction.CONTINUE_INDEPENDENT

    def test_cross_parent_conflict_with_internal_wr_is_not_independent(self) -> None:
        p1_w = _make_node(100, 101, reads=(), writes=("shared.py",))
        p1_r = _make_node(100, 102, reads=("shared.py",), writes=())
        p2_r = _make_node(200, 201, reads=("shared.py",), writes=())
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[p1_w, p1_r, p2_r],
            completeness=_complete_check(),
        )
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={100: _make_facts(100), 200: _make_facts(200)},
        )
        assert plan.independent_parents == ()
        by_parent = {d.parent_issue_number: d for d in plan.decisions}
        assert by_parent[100].action is ConflictOrderAction.PROCEED_FIRST
        assert by_parent[200].action is ConflictOrderAction.WAIT_FOR_PREDECESSOR

    def test_propagated_contract_dep_prevents_consumer_preceding_producer(
        self,
    ) -> None:
        from dataclasses import replace

        producer = replace(
            _make_node(100, 101, reads=(), writes=("contract.py",)),
            shared_contracts=("api-v1",),
            shared_contract_scope=SharedContractScope.REPOSITORY,
            contract_writer=True,
        )
        consumer_ww = replace(
            _make_node(200, 201, reads=(), writes=("shared.py",)),
            shared_contracts=("api-v1",),
            shared_contract_scope=SharedContractScope.REPOSITORY,
            contract_writer=False,
        )
        other_ww = _make_node(300, 301, reads=(), writes=("shared.py",))
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[producer, consumer_ww, other_ww],
            completeness=_complete_check(),
        )
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={
                100: _make_facts(100, priority=10),
                200: _make_facts(200, priority=1),
                300: _make_facts(300, priority=5),
            },
        )
        by_parent = {d.parent_issue_number: d for d in plan.decisions}
        assert by_parent[200].action is not ConflictOrderAction.PROCEED_FIRST
        ordered = plan.groups[0].ordered_parents
        assert ordered.index(100) < ordered.index(200)
        assert by_parent[300].action is ConflictOrderAction.PROCEED_FIRST

        plan_p100 = plan_cross_epic_integration_order(
            graph=graph,
            candidates={
                100: _make_facts(100, priority=2),
                200: _make_facts(200, priority=1),
                300: _make_facts(300, priority=5),
            },
        )
        by_p100 = {d.parent_issue_number: d for d in plan_p100.decisions}
        assert by_p100[100].action is ConflictOrderAction.PROCEED_FIRST
        assert by_p100[200].action is ConflictOrderAction.WAIT_FOR_PREDECESSOR
        assert by_p100[200].predecessor_parent_issue_numbers == (100,)

    def test_propagated_contract_dep_holds_consumer_when_producer_unknown(
        self,
    ) -> None:
        from dataclasses import replace

        producer = replace(
            _make_node(100, 101, reads=(), writes=("contract.py",)),
            shared_contracts=("api-v1",),
            shared_contract_scope=SharedContractScope.REPOSITORY,
            contract_writer=True,
        )
        consumer_ww = replace(
            _make_node(200, 201, reads=(), writes=("shared.py",)),
            shared_contracts=("api-v1",),
            shared_contract_scope=SharedContractScope.REPOSITORY,
            contract_writer=False,
        )
        other_ww = _make_node(300, 301, reads=(), writes=("shared.py",))
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[producer, consumer_ww, other_ww],
            completeness=_complete_check(),
        )
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={
                100: _make_facts(100, viability=StandaloneViability.UNKNOWN),
                200: _make_facts(200, priority=1),
                300: _make_facts(300, priority=2),
            },
        )
        by_parent = {d.parent_issue_number: d for d in plan.decisions}
        assert by_parent[100].action is ConflictOrderAction.HOLD_UNKNOWN
        assert by_parent[200].action is ConflictOrderAction.HOLD_UNKNOWN

    def test_same_parent_contract_propagation_without_resource_edges_is_independent(
        self,
    ) -> None:
        from dataclasses import replace

        producer = replace(
            _make_node(100, 101, reads=(), writes=("contract.py",)),
            shared_contracts=("api-v1",),
            shared_contract_scope=SharedContractScope.REPOSITORY,
            contract_writer=True,
        )
        consumer = replace(
            _make_node(100, 102, reads=(), writes=("consumer.py",)),
            shared_contracts=("api-v1",),
            shared_contract_scope=SharedContractScope.REPOSITORY,
            contract_writer=False,
        )
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[producer, consumer],
            completeness=_complete_check(),
        )
        assert graph.edges == ()
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={100: _make_facts(100)},
        )
        by_parent = {d.parent_issue_number: d for d in plan.decisions}
        assert by_parent[100].action is ConflictOrderAction.CONTINUE_INDEPENDENT
        assert 100 in plan.independent_parents

    def test_cross_parent_contract_propagation_without_resource_edges_is_not_independent(
        self,
    ) -> None:
        from dataclasses import replace

        producer = replace(
            _make_node(100, 101, reads=(), writes=("contract.py",)),
            shared_contracts=("api-v1",),
            shared_contract_scope=SharedContractScope.REPOSITORY,
            contract_writer=True,
        )
        consumer = replace(
            _make_node(200, 201, reads=(), writes=("consumer.py",)),
            shared_contracts=("api-v1",),
            shared_contract_scope=SharedContractScope.REPOSITORY,
            contract_writer=False,
        )
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[producer, consumer],
            completeness=_complete_check(),
        )
        assert graph.edges == ()
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={100: _make_facts(100), 200: _make_facts(200)},
        )
        assert 100 not in plan.independent_parents
        assert 200 not in plan.independent_parents

    def test_mutual_contract_dependencies_preserve_cycle_and_break_by_viability(
        self,
    ) -> None:
        from dataclasses import replace

        from orchestune.integrator.merge_policy import ConflictGroupKind

        p100_pub_a = replace(
            _make_node(100, 101, reads=(), writes=("a_pub.py",)),
            shared_contracts=("api-a",),
            shared_contract_scope=SharedContractScope.REPOSITORY,
            contract_writer=True,
        )
        p200_sub_a = replace(
            _make_node(200, 201, reads=(), writes=("a_sub.py",)),
            shared_contracts=("api-a",),
            shared_contract_scope=SharedContractScope.REPOSITORY,
            contract_writer=False,
        )
        p200_pub_b = replace(
            _make_node(200, 202, reads=(), writes=("b_pub.py",)),
            shared_contracts=("api-b",),
            shared_contract_scope=SharedContractScope.REPOSITORY,
            contract_writer=True,
        )
        p100_sub_b = replace(
            _make_node(100, 102, reads=(), writes=("b_sub.py",)),
            shared_contracts=("api-b",),
            shared_contract_scope=SharedContractScope.REPOSITORY,
            contract_writer=False,
        )
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[p100_pub_a, p200_sub_a, p200_pub_b, p100_sub_b],
            completeness=_complete_check(),
        )
        assert graph.edges == ()

        plan_both_viable = plan_cross_epic_integration_order(
            graph=graph,
            candidates={
                100: _make_facts(100, priority=2),
                200: _make_facts(200, priority=1),
            },
        )
        assert plan_both_viable.groups[0].kind is ConflictGroupKind.MUTUAL_DEPENDENCY
        assert plan_both_viable.groups[0].sccs == ((100, 200),)

        plan_one_viable = plan_cross_epic_integration_order(
            graph=graph,
            candidates={
                100: _make_facts(100, viability=StandaloneViability.VIABLE, priority=9),
                200: _make_facts(
                    200, viability=StandaloneViability.NOT_VIABLE, priority=1
                ),
            },
        )
        by_parent = {d.parent_issue_number: d for d in plan_one_viable.decisions}
        assert by_parent[100].action is ConflictOrderAction.PROCEED_FIRST
        assert by_parent[200].action is ConflictOrderAction.WAIT_FOR_PREDECESSOR

    def test_resource_wr_and_reverse_contract_dep_preserve_cycle(
        self,
    ) -> None:
        from dataclasses import replace

        from orchestune.integrator.merge_policy import ConflictGroupKind

        p200_writer = _make_node(200, 201, reads=(), writes=("shared.py",))
        p100_reader = _make_node(100, 101, reads=("shared.py",), writes=())
        p100_pub = replace(
            _make_node(100, 102, reads=(), writes=("api_pub.py",)),
            shared_contracts=("api-x",),
            shared_contract_scope=SharedContractScope.REPOSITORY,
            contract_writer=True,
        )
        p200_sub = replace(
            _make_node(200, 202, reads=(), writes=("api_sub.py",)),
            shared_contracts=("api-x",),
            shared_contract_scope=SharedContractScope.REPOSITORY,
            contract_writer=False,
        )
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[p200_writer, p100_reader, p100_pub, p200_sub],
            completeness=_complete_check(),
        )
        assert len(graph.edges) == 2

        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={
                100: _make_facts(100, viability=StandaloneViability.VIABLE, priority=9),
                200: _make_facts(
                    200, viability=StandaloneViability.NOT_VIABLE, priority=1
                ),
            },
        )
        assert plan.groups[0].kind is ConflictGroupKind.MUTUAL_DEPENDENCY
        assert plan.groups[0].sccs == ((100, 200),)
        by_parent = {d.parent_issue_number: d for d in plan.decisions}
        assert by_parent[100].action is ConflictOrderAction.PROCEED_FIRST
        assert by_parent[200].action is ConflictOrderAction.WAIT_FOR_PREDECESSOR

    def test_ww_conflict_preserves_explicit_contract_ordering(
        self,
    ) -> None:
        from dataclasses import replace

        p100_pub = replace(
            _make_node(100, 101, reads=(), writes=("shared.py",)),
            shared_contracts=("api-x",),
            shared_contract_scope=SharedContractScope.REPOSITORY,
            contract_writer=True,
        )
        p200_sub = replace(
            _make_node(200, 201, reads=(), writes=("shared.py",)),
            shared_contracts=("api-x",),
            shared_contract_scope=SharedContractScope.REPOSITORY,
            contract_writer=False,
        )
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[p100_pub, p200_sub],
            completeness=_complete_check(),
        )
        plan = plan_cross_epic_integration_order(
            graph=graph,
            candidates={
                100: _make_facts(100, priority=10),
                200: _make_facts(200, priority=1),
            },
        )
        assert plan.groups[0].ordered_parents == (100, 200)
        by_parent = {d.parent_issue_number: d for d in plan.decisions}
        assert by_parent[100].action is ConflictOrderAction.PROCEED_FIRST
        assert by_parent[200].action is ConflictOrderAction.WAIT_FOR_PREDECESSOR

    def test_ww_three_parents_legacy_flags_and_partial_evidence_stay_unresolved(
        self,
    ) -> None:
        from orchestune.read_dependencies.cross_epic_contracts import (
            WWResolutionEvidence,
            compute_conflict_resources_digest,
        )

        nodes = [
            _make_node(10, 11, writes=("x",)),
            _make_node(20, 21, writes=("x",)),
            _make_node(30, 31, writes=("x",)),
        ]
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=nodes,
            completeness=_complete_check(),
        )
        cands = {
            p: EpicCandidateFacts(
                parent_issue_number=p,
                target_main_sha=MAIN_SHA,
                parent_head_sha=f"{p:040x}",
                publication_generation=1,
                expected_set_digest=EXPECTED_DIGEST,
                evidence_complete=True,
                plan_dag_ready=True,
                approved=True,
                required_review_passed=True,
                required_ci_passed=True,
                viability=StandaloneViability.VIABLE,
                is_started=False,
                priority=p,
                ww_dual_acceptance_verified=True,
                ww_shared_contracts_verified=True,
                ww_successor_rebased_on_predecessor=True,
            )
            for p in (10, 20, 30)
        }
        only_ab = WWResolutionEvidence(
            target=TARGET,
            predecessor_parent_issue_number=10,
            successor_parent_issue_number=20,
            predecessor_head_sha=f"{10:040x}",
            successor_head_sha=f"{20:040x}",
            comparison_main_sha=MAIN_SHA,
            publication_generation=1,
            expected_set_digest=EXPECTED_DIGEST,
            conflict_resources_digest=compute_conflict_resources_digest(("x",)),
            combined_candidate_sha="d" * 40,
            rebased_on_sha=f"{10:040x}",
        )
        plan = plan_cross_epic_integration_order(
            graph=graph, candidates=cands, ww_resolutions=(only_ab,)
        )
        assert plan.groups[0].ww_unresolved is True


class TestCrossEpicOrderRevalidationC4b:
    def _ab_graph_and_candidates(self):
        graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[
                _make_node(100, 1, writes=("shared.py",)),
                _make_node(200, 2, reads=("shared.py",)),
            ],
            completeness=_complete_check(),
        )
        cands = {100: _make_facts(100, priority=1), 200: _make_facts(200, priority=2)}
        return graph, cands

    def _matching_gen(self, graph, cands):
        from orchestune.integrator.merge_policy import OrderSelectionGeneration

        return OrderSelectionGeneration(
            comparison_main_sha=MAIN_SHA,
            publication_generation=1,
            expected_set_digest=EXPECTED_DIGEST,
            graph_digest=graph.graph_digest,
            parent_head_shas=tuple(
                sorted((p, f.parent_head_sha) for p, f in cands.items())
            ),
        )

    def test_revalidation_invalidates_when_second_read_changes_b_head_and_skips_exec(
        self,
    ) -> None:
        from dataclasses import replace

        from orchestune.integrator.coordinator import revalidate_order_plan

        graph, cands = self._ab_graph_and_candidates()
        base_gen = self._matching_gen(graph, cands)
        plan = evaluate_cross_epic_integration_order(
            graph=graph,
            candidates=cands,
            load_current=lambda: base_gen,
        )
        assert plan.plan_invalidated is False

        drifted = replace(
            base_gen,
            parent_head_shas=((100, f"{100:040x}"), (200, "e" * 40)),
        )
        executed = 0

        def _execute() -> None:
            nonlocal executed
            executed += 1

        result = revalidate_order_plan(plan, lambda: drifted)
        if result.valid:
            _execute()

        assert result.valid is False
        assert result.verified_generation is None
        assert result.reason == "parent_head_sha_changed"
        assert result.plan.plan_invalidated is True
        assert result.plan.invalidation_reason == "parent_head_sha_changed"
        assert result.plan.independent_parents == ()
        assert all(g.ordered_parents == () for g in result.plan.groups)
        assert all(
            d.action is ConflictOrderAction.INVALIDATED_RE_EVALUATE
            and d.predecessor_parent_issue_numbers == ()
            for d in result.plan.decisions
        )
        assert executed == 0

    def test_generation_compare_priority_and_parent_add_remove(self) -> None:
        from dataclasses import replace

        graph, cands = self._ab_graph_and_candidates()
        expected = self._matching_gen(graph, cands)

        assert expected.compare(expected) == (False, None)
        # Insertion order difference must not cause staleness
        reordered = replace(
            expected,
            parent_head_shas=((200, f"{200:040x}"), (100, f"{100:040x}")),
        )
        assert expected.compare(reordered) == (False, None)

        # Single-field drifts
        assert expected.compare(replace(expected, comparison_main_sha="f" * 40)) == (
            True,
            "main_sha_changed",
        )
        assert expected.compare(replace(expected, publication_generation=2)) == (
            True,
            "publication_generation_changed",
        )
        assert expected.compare(replace(expected, expected_set_digest="d" * 64)) == (
            True,
            "expected_set_digest_changed",
        )
        assert expected.compare(replace(expected, graph_digest="9" * 64)) == (
            True,
            "graph_digest_changed",
        )
        assert expected.compare(
            replace(
                expected,
                parent_head_shas=(
                    (100, f"{100:040x}"),
                    (200, f"{200:040x}"),
                    (300, f"{300:040x}"),
                ),
            )
        ) == (True, "parent_head_sha_changed")
        assert expected.compare(
            replace(expected, parent_head_shas=((100, f"{100:040x}"),))
        ) == (True, "parent_head_sha_changed")

        # Priority order: main -> pub_gen -> expected_set -> graph -> heads
        all_changed = replace(
            expected,
            comparison_main_sha="f" * 40,
            publication_generation=2,
            expected_set_digest="d" * 64,
            graph_digest="9" * 64,
            parent_head_shas=((100, "a" * 40),),
        )
        assert expected.compare(all_changed) == (True, "main_sha_changed")

    def test_revalidation_handles_loader_exception_and_missing_fields(self) -> None:
        from dataclasses import replace

        from orchestune.integrator.coordinator import revalidate_order_plan
        from orchestune.integrator.merge_policy import OrderSelectionGeneration

        graph, cands = self._ab_graph_and_candidates()
        base_gen = self._matching_gen(graph, cands)
        plan = evaluate_cross_epic_integration_order(
            graph=graph,
            candidates=cands,
            load_current=lambda: base_gen,
        )

        def _boom():
            raise RuntimeError("network down")

        res_exc = revalidate_order_plan(plan, _boom)
        assert res_exc.valid is False
        assert res_exc.reason == "current_generation_unavailable"
        assert res_exc.plan.plan_invalidated is True

        res_none = revalidate_order_plan(plan, lambda: None)  # type: ignore[arg-type,return-value]
        assert res_none.valid is False
        assert res_none.reason == "current_generation_unavailable"

        bad_cases = [
            (replace(base_gen, comparison_main_sha=""), "current_main_sha_missing"),
            (
                replace(base_gen, publication_generation=None),
                "current_publication_generation_missing",
            ),
            (
                replace(base_gen, expected_set_digest=None),
                "current_expected_set_digest_missing",
            ),
            (replace(base_gen, graph_digest=""), "current_graph_digest_missing"),
            (
                replace(
                    base_gen,
                    parent_head_shas=((100, f"{100:040x}"), (200, "")),
                ),
                "current_parent_head_sha_missing",
            ),
            (
                replace(
                    base_gen,
                    parent_head_shas=((100, f"{100:040x}"), (100, "a" * 40)),
                ),
                "current_parent_head_shas_duplicate",
            ),
        ]
        for bad_gen, expected_reason in bad_cases:

            def _load_bad(
                bad: OrderSelectionGeneration = bad_gen,
            ) -> OrderSelectionGeneration:
                return bad

            res = revalidate_order_plan(plan, _load_bad)
            assert res.valid is False
            assert res.reason == expected_reason
            assert res.plan.plan_invalidated is True
            assert res.verified_generation is None

    def test_revalidation_always_calls_load_current_and_rejects_old_digest(
        self,
    ) -> None:
        from dataclasses import replace

        from orchestune.integrator.coordinator import revalidate_order_plan

        graph, cands = self._ab_graph_and_candidates()
        base_gen = self._matching_gen(graph, cands)
        calls = 0

        def _load():
            nonlocal calls
            calls += 1
            return base_gen

        plan = evaluate_cross_epic_integration_order(
            graph=graph, candidates=cands, load_current=_load
        )
        assert calls == 1
        res = revalidate_order_plan(plan, _load)
        assert calls == 2
        assert res.valid is True
        assert res.verified_generation == base_gen

        # Already invalidated plan must not be reused
        inv = invalidate_order_plan(plan, reason="first_reason")
        res_inv = revalidate_order_plan(inv, _load)
        assert res_inv.valid is False
        assert res_inv.reason == "first_reason"
        assert calls == 2

        # Double invalidation preserves root cause and digest
        inv2 = invalidate_order_plan(inv, reason="second_reason")
        assert inv2.invalidation_reason == "first_reason"
        assert inv2.selection_digest == inv.selection_digest

        # Legacy digest version must be rejected
        legacy = replace(plan, digest_version=1)
        res_legacy = revalidate_order_plan(legacy, _load)
        assert res_legacy.valid is False
        assert res_legacy.reason == "order_plan_digest_version_mismatch"
        assert res_legacy.plan.plan_invalidated is True

        # Tampered digest must be rejected
        tampered = replace(plan, selection_digest="0" * 64)
        res_tampered = revalidate_order_plan(tampered, _load)
        assert res_tampered.valid is False
        assert res_tampered.reason == "order_plan_digest_mismatch"
        assert res_tampered.plan.plan_invalidated is True

    def test_empty_held_plan_invalidation_changes_digest_and_reason_sensitivity(
        self,
    ) -> None:
        from dataclasses import replace

        from orchestune.integrator.merge_policy import (
            ORDER_PLAN_DIGEST_VERSION,
            _order_digest_payload,
        )
        from orchestune.read_dependencies.contracts import canonical_json_sha256

        empty_graph = build_cross_epic_conflict_graph(
            target=TARGET,
            comparison_main_sha=MAIN_SHA,
            nodes=[],
            completeness=_complete_check(),
        )
        empty_plan = plan_cross_epic_integration_order(graph=empty_graph, candidates={})
        assert empty_plan.groups == ()
        assert empty_plan.digest_version == ORDER_PLAN_DIGEST_VERSION
        empty_inv = invalidate_order_plan(empty_plan, reason="main_sha_changed")
        assert empty_inv.selection_digest != empty_plan.selection_digest

        # Order identical, only reason differs -> digest differs
        graph, cands = self._ab_graph_and_candidates()
        plan = plan_cross_epic_integration_order(graph=graph, candidates=cands)
        g0 = plan.groups[0]
        changed_reason_group = replace(
            g0,
            decisions=tuple(replace(d, reason=f"{d.reason}_alt") for d in g0.decisions),
        )
        d1 = canonical_json_sha256(
            _order_digest_payload(plan.selection_generation, (g0,))
        )
        d2 = canonical_json_sha256(
            _order_digest_payload(plan.selection_generation, (changed_reason_group,))
        )
        assert d1 != d2

        # Dict insertion order difference produces identical digest
        cands_rev = {200: cands[200], 100: cands[100]}
        plan_rev = plan_cross_epic_integration_order(graph=graph, candidates=cands_rev)
        assert plan.selection_digest == plan_rev.selection_digest

        # Execution order change produces different digest
        reversed_order_group = replace(
            g0, ordered_parents=tuple(reversed(g0.ordered_parents))
        )
        d3 = canonical_json_sha256(
            _order_digest_payload(plan.selection_generation, (reversed_order_group,))
        )
        assert d1 != d3
