"""TDD tests for C4b (#2652): order-plan revalidation against the latest generation."""

from __future__ import annotations

from orchestune.integrator.coordinator import evaluate_cross_epic_integration_order
from orchestune.integrator.merge_policy import (
    ConflictOrderAction,
    EpicCandidateFacts,
    StandaloneViability,
    invalidate_order_plan,
    plan_cross_epic_integration_order,
)
from orchestune.read_dependencies.contracts import ReadCoverage
from orchestune.read_dependencies.cross_epic_contracts import (
    CompletenessCheckResult,
    CompletenessStatus,
    CrossEpicTarget,
    WriteSet,
)
from orchestune.read_dependencies.detection import (
    ConflictTaskNode,
    build_cross_epic_conflict_graph,
)

TARGET = CrossEpicTarget(repository="Saltmu/orchestune", target_ref="refs/heads/main")
MAIN_SHA = "a" * 40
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

    def test_revalidation_rejects_tampered_top_level_views(self) -> None:
        from dataclasses import replace

        from orchestune.integrator.coordinator import revalidate_order_plan
        from orchestune.integrator.merge_policy import (
            ConflictOrderAction,
            order_plan_digest_matches,
        )

        graph, cands = self._ab_graph_and_candidates()
        base_gen = self._matching_gen(graph, cands)
        plan = evaluate_cross_epic_integration_order(
            graph=graph,
            candidates=cands,
            load_current=lambda: base_gen,
        )
        assert plan.independent_parents != (100, 200)

        tampered_decisions = tuple(
            replace(d, action=ConflictOrderAction.CONTINUE_INDEPENDENT)
            for d in plan.decisions
        )
        tampered = replace(
            plan,
            decisions=tampered_decisions,
            independent_parents=(100, 200),
            held_parents=(),
        )
        assert order_plan_digest_matches(tampered) is False
        res = revalidate_order_plan(tampered, lambda: base_gen)
        assert res.valid is False
        assert res.reason == "order_plan_digest_mismatch"
        assert res.plan.plan_invalidated is True
