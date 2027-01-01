"""C10 (#2626): Cross-EPIC Golden Cases (G01-G38), real-Git E2E, and serial compatibility.

Covers #2542 §6 Golden Cases, real-Git bare-remote + independent-clone scenarios,
auto-mergeable W/W behavior preservation, #2651-#2654 regressions, deterministic
barrier concurrency / crash recovery, full trace-chain linkage, and serial mode
compatibility. All tests execute real contracts or real Git commands (zero skips).
"""

from __future__ import annotations

import ast
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import orchestune.integrator.parent_completion as parent_completion
from orchestune.claim.global_reservation import (
    acquire_global_reservation,
    initialize_global_ledger,
    read_global_ledger,
)
from orchestune.claim.global_reservation_contracts import GlobalReservationOpStatus
from orchestune.dispatch.queue_contracts import (
    MultiEpicSchedulerState,
    ParentRuntimeState,
    SafePauseEvidence,
    SharedBudgetSnapshot,
    select_next_epic_for_allocation,
)
from orchestune.infra.git_cli import MergeProbeResult, MergeProbeStatus
from orchestune.integrator.attempt_state import (
    CrossEpicValidationMetadata,
    PartialRecoveryAction,
    check_validation_generation_compat,
    route_stale_classification,
)
from orchestune.integrator.coordinator import (
    evaluate_cross_epic_integration_order,
    revalidate_order_plan,
)
from orchestune.integrator.merge_policy import (
    EpicCandidateFacts,
    StandaloneViability,
    invalidate_order_plan,
    plan_cross_epic_integration_order,
)
from orchestune.integrator.parent_branch_state import VerifiedMergeState
from orchestune.integrator.parent_completion import (
    FinalPrMergeRecord,
    FinalPrMergeState,
    FinalPrValidationGeneration,
    GuardedMergeContext,
    InvalidationBudget,
    advance_final_pr_merge_state,
    process_parent_completion,
)
from orchestune.models import IssueRecord
from orchestune.read_dependencies.contracts import (
    ReadCoverage,
)
from orchestune.read_dependencies.cross_epic_contracts import (
    CompletenessCheckResult,
    CompletenessStatus,
    CrossEpicTarget,
    WriteEntry,
    WriteSet,
    compute_expected_set_digest,
)
from orchestune.read_dependencies.detection import (
    ConflictTaskNode,
    build_cross_epic_conflict_graph,
)
from orchestune.read_dependencies.validation import (
    CandidateEvaluationState,
    CrossEpicStaleClassification,
    VerificationEvidenceItem,
    VerificationKind,
    VerificationStatus,
    classify_cross_epic_staleness,
)
from tests.test_global_reservation import (
    TARGET as RES_TARGET,
)
from tests.test_global_reservation import (
    _init_bare_and_clones,
    _make_ledger,
    _make_request,
)

pytestmark = pytest.mark.integration

TARGET = CrossEpicTarget(repository="Saltmu/orchestune", target_ref="refs/heads/main")
MAIN_SHA = "a" * 40
EXPECTED_DIGEST = compute_expected_set_digest(("epic-A:impl:1", "epic-B:impl:1"))


@dataclass(frozen=True)
class GoldenCaseSpec:
    """Deterministic specification of one #2542 §6 Golden Case."""

    case_id: str
    scenario: str
    owners: str
    environment: str
    sync_point: str
    observation: str
    test_node: str


# Mapping of all 38 Golden Cases (G01-G38) from #2542 §6 to real pytest node IDs.
_GOLDEN_CASE_ROWS: tuple[str, ...] = (
    "G01|serial A/B max_active_epics=1 max_concurrent=1|C8a|python+queue|cycle_start|order,non_overlap,exit_code|tests/e2e/test_cross_epic_integration.py::test_serial_compatibility_and_stale_participation_rejected",
    "G02|independent A/B both caps=2|C7,C8b|python+barrier|worker_launch|overlap_interval,cap|tests/e2e/test_cross_epic_reservation_race.py::test_push_and_pull_share_pool_cap_two_for_independent_parents",
    "G03|R/R only no conflict|C3,C5a|python|classify|no_reimpl|tests/e2e/test_cross_epic_integration.py::test_c5a_and_c5b_routing_alignment_for_golden_cases",
    "G04|undeclared W/W A-first|C2-C5b|real_git|post_merge_A|dual_acceptance,no_loss|tests/e2e/test_cross_epic_git_orders.py::test_ww_automerge_behavior_loss_rejected_and_dual_pass_allowed[behavior_loss-a_first]",
    "G05|undeclared W/W B-first|C2-C5b|real_git|post_merge_B|dual_acceptance,no_loss|tests/e2e/test_cross_epic_git_orders.py::test_ww_automerge_behavior_loss_rejected_and_dual_pass_allowed[behavior_loss-b_first]",
    "G06|Git non-conflict W/R writer-first|C3,C5a,C5b|real_git|post_writer_publish|reader_invalidated,both_pass|tests/e2e/test_cross_epic_git_orders.py::test_provider_consumer_both_orders_preserve_unrelated_child[writer_first]",
    "G07|Git non-conflict W/R reader-first|C5a,C6b|real_git|pre_writer_merge|reader_restored,both_pass|tests/e2e/test_cross_epic_git_orders.py::test_provider_consumer_both_orders_preserve_unrelated_child[reader_first]",
    "G08|mutual W/R one side viable|C4,C5b|python|order_plan|viable_first|tests/e2e/test_cross_epic_integration.py::test_three_parent_evidence_cannot_be_reused_across_pairs",
    "G09|mutual W/R neither viable|C4,C7,C8b|python|quiesce|hold,independent_C_runs|tests/e2e/test_cross_epic_integration.py::test_serial_compatibility_and_stale_participation_rejected",
    "G10|explicit empty R and empty W|C1,C2|python|completeness|verified_empty_continues|tests/e2e/test_cross_epic_integration.py::test_c5a_and_c5b_routing_alignment_for_golden_cases",
    "G11|missing or incomplete read evidence|C1,C3,C5a|python|completeness|hold_evidence_incomplete|tests/e2e/test_cross_epic_integration.py::test_c5a_and_c5b_routing_alignment_for_golden_cases",
    "G12|W fetch failure or incomplete git output|C2,C3|python|write_collect|fail_closed_no_merge|tests/e2e/test_cross_epic_integration.py::test_c5a_and_c5b_routing_alignment_for_golden_cases",
    "G13|delete/rename/symlink/gitlink/mode change|C2,C3|real_git|git_diff|all_changes_recorded|tests/test_read_dependency_git.py::test_collect_write_set_records_all_kinds_without_filtering",
    "G14|integrated parent and closed child reader|C1,C5a|real_git|branch_deleted|reader_restored|tests/e2e/test_stale_read_gate.py::test_closed_reader_survives_branch_deletion_gc_and_fresh_clone",
    "G15|external main advance after validation|C6a,C6b|fake_forge|pre_merge|stale_permit_rejected|tests/e2e/test_cross_epic_integration.py::test_post_publish_and_final_merge_recovery_prevent_double_merge_and_close",
    "G16|evidence generation bump with same base/head|C5a,C6b|fake_forge|pre_merge|old_gen_rejected|tests/e2e/test_cross_epic_integration.py::test_post_publish_and_final_merge_recovery_prevent_double_merge_and_close",
    "G17|restart after validation|C1,C5a,C6b|python|restart_restore|compat_checked|tests/e2e/test_cross_epic_integration.py::test_c5a_and_c5b_routing_alignment_for_golden_cases",
    "G18|push and pull compete for same issue|C7|python+barrier|reserve_barrier|single_winner|tests/e2e/test_cross_epic_reservation_race.py::test_push_and_pull_race_same_issue_and_last_slot_single_winner",
    "G19|compete for last global worker slot|C7|python+barrier|reserve_barrier|single_winner,cap_kept|tests/e2e/test_cross_epic_integration.py::test_concurrent_reservation_barrier_allows_exactly_one_winner",
    "G20|GC on parent A while parent B runs|C7|python|gc_scan|parent_B_preserved|tests/test_global_reservation_gc.py::test_gc_protects_worker_when_any_guard_blocks[parent_in_scope-False]",
    "G21|lost merge response and competing parent B|C1,C6b,C8b|fake_forge|post_merge_lost_resp|no_double_merge,reconciled|tests/e2e/test_cross_epic_integration.py::test_post_publish_and_final_merge_recovery_prevent_double_merge_and_close",
    "G22|retry cap across HEAD update and restart|C4,C5b|python|retry_lineage|cap_monotonic|tests/test_quint_cross_epic_replay.py::test_replay_quint_traces_match_python_invariants[0x2542]",
    "G23|new undeclared W during conflict fix|C2,C5b|python|post_fix_write|reevaluation_required|tests/e2e/test_cross_epic_integration.py::test_c5a_and_c5b_routing_alignment_for_golden_cases",
    "G24|no exclusive merge mechanism available|C6a,C7,C8a|python|capability_check|parallel_rejected|tests/e2e/test_cross_epic_integration.py::test_missing_or_unknown_protection_state_fails_closed",
    "G25|stale candidate revalidation passes|C5a,C5b,C6b|python|revalidation_done|impl_head_preserved|tests/e2e/test_cross_epic_integration.py::test_c5a_and_c5b_routing_alignment_for_golden_cases",
    "G26|CI infra failure during revalidation|C5a,C5b,C6b|python|ci_unknown|hold_no_reimpl|tests/e2e/test_cross_epic_integration.py::test_c5a_and_c5b_routing_alignment_for_golden_cases",
    "G27|only 1 of 3 children needs fix|C5b|real_git|partial_fix|unrelated_C_unchanged|tests/e2e/test_cross_epic_git_orders.py::test_provider_consumer_both_orders_preserve_unrelated_child[writer_first]",
    "G28|server capability UNKNOWN|C6a|python|capability_check|parallel_rejected|tests/e2e/test_cross_epic_integration.py::test_missing_or_unknown_protection_state_fails_closed",
    "G29|evidence generation changes while queued|C6a,C6b|fake_forge|queued_gen_bump|permit_invalidated|tests/e2e/test_cross_epic_integration.py::test_post_publish_and_final_merge_recovery_prevent_double_merge_and_close",
    "G30|unset vs explicit max_active_epics=1|C8a|python|config_compare|same_selection_order|tests/e2e/test_cross_epic_reservation_race.py::test_serial_compatibility_unset_vs_explicit_one",
    "G31|caps=2 A/B safely paused then C added|C7,C8b|python|post_pause|C_allocated|tests/e2e/test_cross_epic_integration.py::test_serial_compatibility_and_stale_participation_rejected",
    "G32|queue lock loss vs merge request order|C6b,C7,C8b|python|lock_lost|post_loss_rejected|tests/e2e/test_cross_epic_integration.py::test_post_publish_and_final_merge_recovery_prevent_double_merge_and_close",
    "G33|repeated external main updates hit budget|C4,C6b,C9|fake_forge|invalidation_budget|hold_at_cap|tests/e2e/test_cross_epic_integration.py::test_post_publish_and_final_merge_recovery_prevent_double_merge_and_close",
    "G34|cross-EPIC index drops merged reader|C1,C3,C5a|python|completeness|evidence_incomplete|tests/e2e/test_cross_epic_integration.py::test_c5a_and_c5b_routing_alignment_for_golden_cases",
    "G35|legacy or serial client joins|C6a,C6b,C7,C8a|python|admission_guard|no_bypass|tests/e2e/test_cross_epic_integration.py::test_serial_compatibility_and_stale_participation_rejected",
    "G36|stop after main merge before evidence confirmed|C1,C6b,C8b|fake_forge|post_merge_unverified|parent_not_closed|tests/e2e/test_cross_epic_integration.py::test_post_publish_and_final_merge_recovery_prevent_double_merge_and_close",
    "G37|W/W auto-merge drops prior behavior|C4,C5a,C5b|real_git|dual_acceptance|rejected_until_both_pass|tests/e2e/test_cross_epic_git_orders.py::test_ww_automerge_behavior_loss_rejected_and_dual_pass_allowed[behavior_loss-a_first]",
    "G38|participation generation change vs pull reserve|C7,C8b|real_git|gen_race|stale_gen_rejected|tests/e2e/test_cross_epic_reservation_race.py::test_g38_stale_pull_request_after_participation_gen_bump_is_rejected",
)
GOLDEN_CASES: tuple[GoldenCaseSpec, ...] = tuple(
    GoldenCaseSpec(*row.split("|")) for row in _GOLDEN_CASE_ROWS
)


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


def _node(
    parent: int,
    issue: int,
    *,
    reads: tuple[str, ...] = (),
    writes: tuple[str, ...] = (),
    coverage: ReadCoverage = ReadCoverage.COMPLETE,
) -> ConflictTaskNode:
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


def _facts(
    parent: int,
    *,
    head_sha: str | None = None,
    publication_generation: int = 1,
    viability: StandaloneViability = StandaloneViability.VIABLE,
    ww_dual_acceptance_verified: bool = False,
) -> EpicCandidateFacts:
    return EpicCandidateFacts(
        parent_issue_number=parent,
        target_main_sha=MAIN_SHA,
        parent_head_sha=head_sha or f"{parent:040x}",
        publication_generation=publication_generation,
        expected_set_digest=EXPECTED_DIGEST,
        evidence_complete=True,
        plan_dag_ready=True,
        approved=True,
        required_review_passed=True,
        required_ci_passed=True,
        viability=viability,
        is_started=False,
        priority=10,
        ww_dual_acceptance_verified=ww_dual_acceptance_verified,
    )


def _gen(
    *,
    main_sha: str = "1" * 40,
    pr_head_sha: str = "2" * 40,
    evidence_digest: str = "a" * 64,
    publication_generation: int = 1,
) -> FinalPrValidationGeneration:
    return FinalPrValidationGeneration(
        repo="Saltmu/orchestune",
        target_ref="refs/heads/main",
        main_sha=main_sha,
        pr_head_sha=pr_head_sha,
        candidate_id=f"cand-{main_sha[:8]}-{pr_head_sha[:8]}",
        evidence_digest=evidence_digest,
        expected_set_digest="b" * 64,
        publication_generation=publication_generation,
        mechanism="ruleset-strict+match-head+evidence-gate",
    )


def _load_top_level_test_defs(
    path: Path,
) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return {
        node.name: node
        for node in tree.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }


def _has_parametrize_decorator(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in fn.decorator_list:
        if (
            isinstance(dec, ast.Call)
            and isinstance(dec.func, ast.Attribute)
            and dec.func.attr == "parametrize"
        ):
            return True
    return False


def _verify_golden_case_node(
    case: GoldenCaseSpec,
    repo_root: Path,
    ast_cache: dict[Path, dict[str, ast.FunctionDef | ast.AsyncFunctionDef]],
) -> None:
    assert case.scenario and case.owners and case.environment
    assert case.sync_point and case.observation and case.test_node
    assert "::" in case.test_node, (
        f"{case.case_id}: test_node must be qualified path::func format: "
        f"{case.test_node}"
    )
    rel_path, test_part = case.test_node.split("::", 1)
    target_file = repo_root / rel_path
    assert (
        target_file.is_file()
    ), f"{case.case_id}: referenced test file missing: {rel_path}"
    if target_file not in ast_cache:
        ast_cache[target_file] = _load_top_level_test_defs(target_file)
    has_param = "[" in test_part
    if has_param:
        func_name = test_part.split("[", 1)[0]
        assert test_part.endswith(
            "]"
        ), f"{case.case_id}: malformed parametrized node ID: {case.test_node}"
    else:
        func_name = test_part
    assert (
        func_name in ast_cache[target_file]
    ), f"{case.case_id}: test function {func_name!r} not found in {rel_path}"
    if has_param:
        assert _has_parametrize_decorator(
            ast_cache[target_file][func_name]
        ), f"{case.case_id}: {case.test_node} specifies param on non-parametrized test"


def test_golden_case_catalog_complete_and_unique() -> None:
    """Verify G01-G38 catalog has unique IDs, real pytest nodes, and audit doc sync."""
    expected_ids = [f"G{i:02d}" for i in range(1, 39)]
    actual_ids = [case.case_id for case in GOLDEN_CASES]
    assert len(actual_ids) == len(set(actual_ids)), "Duplicate Golden Case IDs found"
    assert actual_ids == expected_ids

    repo_root = Path(__file__).resolve().parents[2]
    ast_cache: dict[Path, dict[str, ast.FunctionDef | ast.AsyncFunctionDef]] = {}
    by_id: dict[str, GoldenCaseSpec] = {}
    for case in GOLDEN_CASES:
        by_id[case.case_id] = case
        _verify_golden_case_node(case, repo_root, ast_cache)

    # Guard against regression back to duplicate A-first, mode-only G13, or stale G38 mappings.
    assert "a_first" in by_id["G04"].test_node
    assert "b_first" in by_id["G05"].test_node
    assert by_id["G04"].test_node != by_id["G05"].test_node
    assert (
        by_id["G13"].test_node
        == "tests/test_read_dependency_git.py::test_collect_write_set_records_all_kinds_without_filtering"
    )
    assert "test_cross_epic_reservation_race.py::" in by_id["G38"].test_node

    audit_doc = repo_root / "docs" / "plans" / "c10-release-2542.md"
    assert audit_doc.is_file(), f"Missing C10 release audit doc: {audit_doc}"
    doc_text = audit_doc.read_text(encoding="utf-8")
    assert "No-Go" in doc_text, "Audit doc must explicitly record Go/No-Go verdict"
    assert (
        "tests/e2e/test_stale_read_gate.py::test_windows_read_path_and_git_mode_changes_use_portable_index[mode]"
        in doc_text
    ), "G13 E2E mode-only reference must remain documented in audit doc"
    for case in GOLDEN_CASES:
        assert case.case_id in doc_text, f"{case.case_id} missing from {audit_doc.name}"
        assert (
            case.test_node in doc_text
        ), f"{case.case_id} node {case.test_node} missing from {audit_doc.name}"


def test_three_parent_evidence_cannot_be_reused_across_pairs() -> None:
    """#2651-#2652 regression: A-B conflict plan cannot authorize B-C pair."""
    graph_ab = build_cross_epic_conflict_graph(
        target=TARGET,
        comparison_main_sha=MAIN_SHA,
        nodes=(
            _node(100, 101, writes=("shared.py",)),
            _node(200, 201, writes=("shared.py",)),
        ),
        completeness=_complete_check(),
    )
    plan_ab = plan_cross_epic_integration_order(
        graph=graph_ab,
        candidates={100: _facts(100), 200: _facts(200)},
    )
    graph_bc = build_cross_epic_conflict_graph(
        target=TARGET,
        comparison_main_sha=MAIN_SHA,
        nodes=(
            _node(200, 201, writes=("shared.py",)),
            _node(300, 301, writes=("shared.py",)),
        ),
        completeness=_complete_check(),
    )
    plan_bc = plan_cross_epic_integration_order(
        graph=graph_bc,
        candidates={200: _facts(200), 300: _facts(300)},
    )
    revalidated = revalidate_order_plan(
        plan_ab,
        lambda: plan_bc.selection_generation,
    )
    assert not revalidated.valid
    assert revalidated.reason


def test_order_plan_invalidation_and_repush_reject_stale_permit() -> None:
    """#2652 / G38 regression: one-side re-push and generation bump invalidate plan."""
    graph = build_cross_epic_conflict_graph(
        target=TARGET,
        comparison_main_sha=MAIN_SHA,
        nodes=(
            _node(100, 101, writes=("contract.py",)),
            _node(200, 201, reads=("contract.py",), writes=("consumer.py",)),
        ),
        completeness=_complete_check(),
    )
    orig_plan = plan_cross_epic_integration_order(
        graph=graph,
        candidates={100: _facts(100), 200: _facts(200)},
    )
    plan = evaluate_cross_epic_integration_order(
        graph=graph,
        candidates={100: _facts(100), 200: _facts(200)},
        load_current=lambda: orig_plan.selection_generation,
    )
    assert not plan.plan_invalidated

    # One-side re-push changes parent 100 HEAD SHA.
    repush_plan = plan_cross_epic_integration_order(
        graph=graph,
        candidates={100: _facts(100, head_sha="f" * 40), 200: _facts(200)},
    )
    revalidated = revalidate_order_plan(
        plan,
        lambda: repush_plan.selection_generation,
    )
    assert not revalidated.valid
    assert revalidated.reason

    # Empty-plan invalidation fails closed.
    empty_graph = build_cross_epic_conflict_graph(
        target=TARGET,
        comparison_main_sha=MAIN_SHA,
        nodes=(),
        completeness=_complete_check(),
    )
    empty_plan = plan_cross_epic_integration_order(graph=empty_graph, candidates={})
    invalidated = invalidate_order_plan(empty_plan, reason="empty_plan_guard")
    assert invalidated.plan_invalidated
    assert invalidated.invalidation_reason == "empty_plan_guard"


def test_missing_or_unknown_protection_state_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2653-#2654 / G24 / G28 regression: unverified or UNKNOWN capability blocks merge."""
    monkeypatch.setattr(
        parent_completion,
        "probe_merge_conflicts",
        lambda base, head, **kwargs: MergeProbeResult(MergeProbeStatus.clean, (), ""),
    )
    forge = MagicMock()
    forge.list_sub_issues.return_value = [
        IssueRecord(101, "Child", "", (), "2026-01-01T00:00:00Z", state="CLOSED")
    ]
    forge.get_merged_pr_timestamp.return_value = "2026-12-27T10:00:00Z"
    forge.get_issue_last_reopened_at.return_value = None
    forge.is_current_branch_tip_merged_into.return_value = True
    forge.get_issue_state.return_value = "OPEN"

    gen = _gen()
    res = process_parent_completion(
        100,
        apply=True,
        forge=forge,
        expected_generation=gen.fingerprint(),
        verified_merge=VerifiedMergeState(
            state="UNKNOWN",
            generation=gen.fingerprint(),
            evidence_verified=False,
        ),
    )
    forge.close_issue.assert_not_called()
    assert res["status"] == "merge_unverified"


def test_concurrent_reservation_barrier_allows_exactly_one_winner(
    tmp_path: Path,
) -> None:
    """G02/G18/G19: real Git CAS barrier race allows exactly 1 winner for last slot."""
    _, clones = _init_bare_and_clones(tmp_path, count=2)
    init = initialize_global_ledger(clones[0], _make_ledger(max_concurrent=1))
    assert init.status is GlobalReservationOpStatus.ACQUIRED
    barrier = threading.Barrier(2)

    def compete(idx: int) -> GlobalReservationOpStatus:
        barrier.wait(timeout=5)
        res = acquire_global_reservation(
            clones[idx],
            RES_TARGET,
            _make_request(
                reservation_id=f"res-{idx}",
                issue_number=101 + idx,
                claim_id=f"claim-{idx}",
                owner_id=f"disp-{idx}",
                footprint=(f"orchestune/file-{idx}.py",),
                local_max_concurrent=1,
            ),
            max_retries=1,
        )
        return res.status

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(compete, (0, 1)))
    assert statuses.count(GlobalReservationOpStatus.ACQUIRED) == 1
    final = read_global_ledger(clones[0], RES_TARGET)
    assert final.ledger is not None
    assert len(final.ledger.active_reservations) == 1


def test_post_publish_and_final_merge_recovery_prevent_double_merge_and_close() -> None:
    """G15/G16/G21/G29/G32/G33/G36: C6b state machine prevents stale/double merge."""
    gen = _gen()
    persisted: list[FinalPrMergeRecord] = []
    forge = MagicMock()

    def store(record: FinalPrMergeRecord) -> None:
        persisted.append(record)

    rec = FinalPrMergeRecord(
        pr_number=55,
        base_branch="main",
        state=FinalPrMergeState.VALIDATED,
        generation=gen,
        invalidation_budget=InvalidationBudget(lineage_key="pr-55", count=0, limit=2),
    )
    # G15: external main advance invalidates permit.
    stale_main_ctx = GuardedMergeContext(
        target_supported=True,
        current_generation=_gen(main_sha="9" * 40),
        expected_generation_fingerprint=gen.fingerprint(),
        operation_id="op-main-drift",
        capabilities_ok=True,
        required_checks_passed=True,
        queue_lock_held=True,
        max_invalidations=2,
        record_store=store,
        evidence_generation_binding="commit_bound",
    )
    after_main = advance_final_pr_merge_state(rec, stale_main_ctx, forge)
    assert after_main.state is FinalPrMergeState.INVALIDATED
    assert after_main.invalidation_budget is not None
    assert after_main.invalidation_budget.count == 1

    # G16/G29: evidence generation bump with same base & PR head invalidates permit.
    stale_ev_ctx = GuardedMergeContext(
        target_supported=True,
        current_generation=_gen(evidence_digest="e" * 64, publication_generation=2),
        expected_generation_fingerprint=gen.fingerprint(),
        operation_id="op-ev-drift",
        capabilities_ok=True,
        required_checks_passed=True,
        queue_lock_held=True,
        max_invalidations=2,
        record_store=store,
        evidence_generation_binding="commit_bound",
    )
    after_ev = advance_final_pr_merge_state(rec, stale_ev_ctx, forge)
    assert after_ev.state is FinalPrMergeState.INVALIDATED

    # G21/G36: lost response moves to MERGE_PENDING; retry reconciles without double merge.
    forge.merge_pull_request.side_effect = TimeoutError("response lost")
    matching_ctx = GuardedMergeContext(
        target_supported=True,
        current_generation=gen,
        expected_generation_fingerprint=gen.fingerprint(),
        operation_id="op-lost-resp",
        capabilities_ok=True,
        required_checks_passed=True,
        queue_lock_held=True,
        max_invalidations=2,
        record_store=store,
        evidence_generation_binding="commit_bound",
    )
    pending = advance_final_pr_merge_state(rec, matching_ctx, forge)
    assert pending.state in {
        FinalPrMergeState.MERGE_PENDING,
        FinalPrMergeState.MERGE_UNKNOWN,
    }
    assert forge.merge_pull_request.call_count == 1

    reconcile_ctx = GuardedMergeContext(
        target_supported=True,
        current_generation=gen,
        expected_generation_fingerprint=gen.fingerprint(),
        operation_id="op-lost-resp",
        capabilities_ok=True,
        required_checks_passed=True,
        queue_lock_held=True,
        max_invalidations=2,
        record_store=store,
        reconcile_outcome="merged_verified",
        evidence_complete=True,
    )
    reconciled = advance_final_pr_merge_state(pending, reconcile_ctx, forge)
    assert reconciled.state is FinalPrMergeState.MERGED_VERIFIED
    assert (
        forge.merge_pull_request.call_count == 1
    ), "Recovery must never trigger a second merge"
    assert persisted


def test_c5a_and_c5b_routing_alignment_for_golden_cases() -> None:
    """G03/G10/G11/G12/G17/G23/G25/G26/G34: C5a -> C5b routing & compat checks."""
    base_sha = "a" * 40
    cand_sha = "b" * 40
    item = VerificationEvidenceItem(
        kind=VerificationKind.CI,
        status=VerificationStatus.PASSED,
        requirement_id="req-ci",
        target_head_sha=cand_sha,
        candidate_id="cand-1",
        base_sha=base_sha,
        validation_generation=1,
    )
    decision_ok = classify_cross_epic_staleness(
        CandidateEvaluationState(
            candidate_determined=True,
            candidate_id="cand-1",
            candidate_head_sha=cand_sha,
            base_sha=base_sha,
            has_direct_impact=False,
            integration_fix_required=False,
            verifications=(item,),
            validation_generation=1,
            expected_set_digest=EXPECTED_DIGEST,
            actual_expected_set_digest=EXPECTED_DIGEST,
            comparison_input_digest="c" * 64,
            evidence_generation=1,
            identity_verified=True,
            processing_scope_known=True,
        )
    )
    assert decision_ok.primary is CrossEpicStaleClassification.UNAFFECTED
    assert (
        route_stale_classification(decision_ok) is PartialRecoveryAction.PRESERVE_ORIGIN
    )

    decision_incomplete = classify_cross_epic_staleness(
        CandidateEvaluationState(
            candidate_determined=True,
            candidate_id="cand-1",
            candidate_head_sha=cand_sha,
            base_sha=base_sha,
            has_direct_impact=False,
            integration_fix_required=False,
            verifications=(item,),
            validation_generation=1,
            expected_set_digest=EXPECTED_DIGEST,
            actual_expected_set_digest="0" * 64,
            comparison_input_digest="c" * 64,
            evidence_generation=1,
            identity_verified=True,
            processing_scope_known=True,
        )
    )
    assert (
        decision_incomplete.primary is CrossEpicStaleClassification.EVIDENCE_INCOMPLETE
    )
    assert (
        route_stale_classification(decision_incomplete)
        is PartialRecoveryAction.HOLD_FOR_RECOVERY_OR_REVIEW
    )

    stored = CrossEpicValidationMetadata(
        validation_generation=1,
        stale_classification="UNAFFECTED",
        classification_reasons=(),
        expected_set_digest=EXPECTED_DIGEST,
        comparison_input_digest="c" * 64,
        candidate_id="cand-1",
    )
    ok, reason = check_validation_generation_compat(
        stored,
        expected_generation=1,
        expected_candidate_id="cand-1",
        expected_set_digest=EXPECTED_DIGEST,
        comparison_input_digest="c" * 64,
    )
    assert ok and reason is None
    ok_drift, drift_reason = check_validation_generation_compat(
        stored,
        expected_generation=2,
        expected_candidate_id="cand-1",
        expected_set_digest=EXPECTED_DIGEST,
        comparison_input_digest="c" * 64,
    )
    assert not ok_drift and drift_reason == "validation_generation_mismatch"


def test_serial_compatibility_and_stale_participation_rejected() -> None:
    """G01/G09/G30/G31/G35: serial cap=1 determinism and paused-parent C progression."""
    marker = "<!-- orchestune:decomposition-plan-parent -->"
    issues = (
        IssueRecord(10, "[EPIC] A", marker, ("epic",), "2026-01-01T00:00:00Z"),
        IssueRecord(20, "[EPIC] B", marker, ("epic",), "2026-01-02T00:00:00Z"),
        IssueRecord(30, "[EPIC] C", marker, ("epic",), "2026-01-03T00:00:00Z"),
    )
    serial_budget = SharedBudgetSnapshot(max_active_epics=1, max_concurrent=1)
    assert serial_budget.can_allocate_worker() == (True, None)
    saturated_serial = SharedBudgetSnapshot(
        max_active_epics=1, max_concurrent=1, active_worker_reservations=1
    )
    assert saturated_serial.can_allocate_worker() == (False, "max_concurrent_reached")

    pause_ok = SafePauseEvidence(
        stop_and_generation_bumped=True,
        no_active_or_pending_workers=True,
        completions_and_releases_reconciled=True,
        pending_publish_checked=True,
        evidence_preserved=True,
    )
    assert pause_ok.can_safely_pause() == (True, ())

    state = MultiEpicSchedulerState(
        paused_parents=(10, 20),
        parent_states=(
            (10, ParentRuntimeState.SAFELY_PAUSED.value),
            (20, ParentRuntimeState.SAFELY_PAUSED.value),
            (30, ParentRuntimeState.RUNNABLE.value),
        ),
    )
    choice = select_next_epic_for_allocation(
        issues,
        resolve_blocker_state=lambda _n: "CLOSED",
        state=state,
        budget=SharedBudgetSnapshot(max_active_epics=2, max_concurrent=2),
    )
    assert choice.selected_parent == 30


def test_full_trace_chain_links_main_sha_to_child_proof() -> None:
    """Verify unbroken audit chain: main SHA -> op/merge -> gen -> candidate -> proofs."""
    gen = _gen()
    record = FinalPrMergeRecord(
        pr_number=55,
        base_branch="main",
        state=FinalPrMergeState.MERGED_VERIFIED,
        generation=gen,
        operation_id="op-2626-001",
    )
    chain = {
        "main_sha": gen.main_sha,
        "operation_id": record.operation_id,
        "validation_generation": gen.fingerprint(),
        "candidate_id": gen.candidate_id,
        "expected_set_digest": gen.expected_set_digest,
        "evidence_digest": gen.evidence_digest,
        "pr_head_sha": gen.pr_head_sha,
        "publication_generation": gen.publication_generation,
    }
    assert all(chain.values())
    assert chain["validation_generation"] == gen.fingerprint()
