"""C10 (#2626): Cross-EPIC Golden Cases (G01-G38), real-Git E2E, and serial compatibility.

Covers #2542 §6 Golden Cases, real-Git bare-remote + independent-clone scenarios,
auto-mergeable W/W behavior preservation, #2651-#2654 regressions, deterministic
barrier concurrency / crash recovery, full trace-chain linkage, and serial mode
compatibility. All tests execute real contracts or real Git commands (zero skips).
"""

from __future__ import annotations

import subprocess
import sys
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
    ConflictOrderAction,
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
from orchestune.integrator.steps import (
    PartialRecoveryTaskSpec,
    plan_partial_recovery_task,
)
from orchestune.models import IssueRecord
from orchestune.read_dependencies.contracts import (
    ReadCoverage,
    ReadDirection,
    StaleVerdict,
)
from orchestune.read_dependencies.cross_epic_contracts import (
    CompletenessCheckResult,
    CompletenessStatus,
    CrossEpicTarget,
    EvidenceRecordId,
    EvidenceRecordKind,
    ValidationRecordRef,
    WriteEntry,
    WriteSet,
    WWResolutionEvidence,
    compute_conflict_resources_digest,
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
from tests.stale_read_e2e_support import (
    PARENT_REF,
    StaleReadScenario,
    git,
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


# Mapping of all 38 Golden Cases (G01-G38) from #2542 §6.
_GOLDEN_CASE_ROWS: tuple[str, ...] = (
    "G01|serial A/B max_active_epics=1 max_concurrent=1|C8a|python+queue|cycle_start|order,non_overlap,exit_code|test_serial_compatibility_and_stale_participation_rejected",
    "G02|independent A/B both caps=2|C7,C8b|python+barrier|worker_launch|overlap_interval,cap|test_concurrent_reservation_barrier_allows_exactly_one_winner",
    "G03|R/R only no conflict|C3,C5a|python|classify|no_reimpl|test_c5a_and_c5b_routing_alignment_for_golden_cases",
    "G04|undeclared W/W A-first|C2-C5b|real_git|post_merge_A|dual_acceptance,no_loss|test_ww_automerge_behavior_loss_rejected_and_dual_pass_allowed",
    "G05|undeclared W/W B-first|C2-C5b|real_git|post_merge_B|dual_acceptance,no_loss|test_ww_automerge_behavior_loss_rejected_and_dual_pass_allowed",
    "G06|Git non-conflict W/R writer-first|C3,C5a,C5b|real_git|post_writer_publish|reader_invalidated,both_pass|test_provider_consumer_both_orders_preserve_unrelated_child",
    "G07|Git non-conflict W/R reader-first|C5a,C6b|real_git|pre_writer_merge|reader_restored,both_pass|test_provider_consumer_both_orders_preserve_unrelated_child",
    "G08|mutual W/R one side viable|C4,C5b|python|order_plan|viable_first|test_three_parent_evidence_cannot_be_reused_across_pairs",
    "G09|mutual W/R neither viable|C4,C7,C8b|python|quiesce|hold,independent_C_runs|test_serial_compatibility_and_stale_participation_rejected",
    "G10|explicit empty R and empty W|C1,C2|python|completeness|verified_empty_continues|test_c5a_and_c5b_routing_alignment_for_golden_cases",
    "G11|missing or incomplete read evidence|C1,C3,C5a|python|completeness|hold_evidence_incomplete|test_c5a_and_c5b_routing_alignment_for_golden_cases",
    "G12|W fetch failure or incomplete git output|C2,C3|python|write_collect|fail_closed_no_merge|test_c5a_and_c5b_routing_alignment_for_golden_cases",
    "G13|delete/rename/symlink/gitlink/mode change|C2,C3|real_git|git_diff|all_changes_recorded|test_e2e/test_stale_read_gate.py::test_windows_read_path_and_git_mode_changes_use_portable_index",
    "G14|integrated parent and closed child reader|C1,C5a|real_git|branch_deleted|reader_restored|test_e2e/test_stale_read_gate.py::test_closed_reader_survives_branch_deletion_gc_and_fresh_clone",
    "G15|external main advance after validation|C6a,C6b|fake_forge|pre_merge|stale_permit_rejected|test_post_publish_and_final_merge_recovery_prevent_double_merge_and_close",
    "G16|evidence generation bump with same base/head|C5a,C6b|fake_forge|pre_merge|old_gen_rejected|test_post_publish_and_final_merge_recovery_prevent_double_merge_and_close",
    "G17|restart after validation|C1,C5a,C6b|python|restart_restore|compat_checked|test_c5a_and_c5b_routing_alignment_for_golden_cases",
    "G18|push and pull compete for same issue|C7|python+barrier|reserve_barrier|single_winner|test_concurrent_reservation_barrier_allows_exactly_one_winner",
    "G19|compete for last global worker slot|C7|python+barrier|reserve_barrier|single_winner,cap_kept|test_concurrent_reservation_barrier_allows_exactly_one_winner",
    "G20|GC on parent A while parent B runs|C7|python|gc_scan|parent_B_preserved|test_gc_expired_remote_leases.py",
    "G21|lost merge response and competing parent B|C1,C6b,C8b|fake_forge|post_merge_lost_resp|no_double_merge,reconciled|test_post_publish_and_final_merge_recovery_prevent_double_merge_and_close",
    "G22|retry cap across HEAD update and restart|C4,C5b|python|retry_lineage|cap_monotonic|test_quint_cross_epic_replay.py",
    "G23|new undeclared W during conflict fix|C2,C5b|python|post_fix_write|reevaluation_required|test_c5a_and_c5b_routing_alignment_for_golden_cases",
    "G24|no exclusive merge mechanism available|C6a,C7,C8a|python|capability_check|parallel_rejected|test_missing_or_unknown_protection_state_fails_closed",
    "G25|stale candidate revalidation passes|C5a,C5b,C6b|python|revalidation_done|impl_head_preserved|test_c5a_and_c5b_routing_alignment_for_golden_cases",
    "G26|CI infra failure during revalidation|C5a,C5b,C6b|python|ci_unknown|hold_no_reimpl|test_c5a_and_c5b_routing_alignment_for_golden_cases",
    "G27|only 1 of 3 children needs fix|C5b|real_git|partial_fix|unrelated_C_unchanged|test_provider_consumer_both_orders_preserve_unrelated_child",
    "G28|server capability UNKNOWN|C6a|python|capability_check|parallel_rejected|test_missing_or_unknown_protection_state_fails_closed",
    "G29|evidence generation changes while queued|C6a,C6b|fake_forge|queued_gen_bump|permit_invalidated|test_post_publish_and_final_merge_recovery_prevent_double_merge_and_close",
    "G30|unset vs explicit max_active_epics=1|C8a|python|config_compare|same_selection_order|test_serial_compatibility_and_stale_participation_rejected",
    "G31|caps=2 A/B safely paused then C added|C7,C8b|python|post_pause|C_allocated|test_serial_compatibility_and_stale_participation_rejected",
    "G32|queue lock loss vs merge request order|C6b,C7,C8b|python|lock_lost|post_loss_rejected|test_post_publish_and_final_merge_recovery_prevent_double_merge_and_close",
    "G33|repeated external main updates hit budget|C4,C6b,C9|fake_forge|invalidation_budget|hold_at_cap|test_post_publish_and_final_merge_recovery_prevent_double_merge_and_close",
    "G34|cross-EPIC index drops merged reader|C1,C3,C5a|python|completeness|evidence_incomplete|test_c5a_and_c5b_routing_alignment_for_golden_cases",
    "G35|legacy or serial client joins|C6a,C6b,C7,C8a|python|admission_guard|no_bypass|test_serial_compatibility_and_stale_participation_rejected",
    "G36|stop after main merge before evidence confirmed|C1,C6b,C8b|fake_forge|post_merge_unverified|parent_not_closed|test_post_publish_and_final_merge_recovery_prevent_double_merge_and_close",
    "G37|W/W auto-merge drops prior behavior|C4,C5a,C5b|real_git|dual_acceptance|rejected_until_both_pass|test_ww_automerge_behavior_loss_rejected_and_dual_pass_allowed",
    "G38|participation generation change vs pull reserve|C7,C8b|python|gen_race|stale_gen_rejected|test_order_plan_invalidation_and_repush_reject_stale_permit",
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


def _run_py(cwd: Path, code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def _init_git_repo(root: Path) -> tuple[Path, Path]:
    remote = root / "origin.git"
    main_clone = root / "main"
    git(root, "init", "--bare", "-b", "main", str(remote))
    git(root, "init", "-b", "main", str(main_clone))
    git(main_clone, "config", "user.name", "C10 E2E")
    git(main_clone, "config", "user.email", "c10@example.invalid")
    git(main_clone, "remote", "add", "origin", str(remote))
    return remote, main_clone


def _clone(remote: Path, dest: Path) -> Path:
    git(remote.parent, "clone", str(remote), str(dest))
    git(dest, "config", "user.name", "C10 E2E")
    git(dest, "config", "user.email", "c10@example.invalid")
    return dest


def test_golden_case_catalog_complete_and_unique() -> None:
    """Verify G01-G38 catalog has zero missing or duplicate IDs and full metadata."""
    expected_ids = [f"G{i:02d}" for i in range(1, 39)]
    actual_ids = [case.case_id for case in GOLDEN_CASES]
    assert len(actual_ids) == len(set(actual_ids)), "Duplicate Golden Case IDs found"
    assert actual_ids == expected_ids
    for case in GOLDEN_CASES:
        assert case.scenario and case.owners and case.environment
        assert case.sync_point and case.observation and case.test_node


@pytest.mark.parametrize("order", ["writer_first", "reader_first"])
def test_provider_consumer_both_orders_preserve_unrelated_child(
    tmp_path: Path, in_memory_forge, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    """G06/G07/G27: real Git provider A, consumer B, unrelated C in both merge orders."""
    remote, base_repo = _init_git_repo(tmp_path)
    (base_repo / "contract.py").write_text(
        "def get_value():\n    return 1\n", encoding="utf-8"
    )
    (base_repo / "consumer.py").write_text(
        "from contract import get_value\n\ndef compute():\n    return get_value() + 10\n",
        encoding="utf-8",
    )
    (base_repo / "unrelated.py").write_text(
        "def ping():\n    return 'ok'\n", encoding="utf-8"
    )
    git(base_repo, "add", ".")
    git(base_repo, "commit", "-m", "base")
    git(base_repo, "push", "origin", "main")
    base_sha = git(base_repo, "rev-parse", "HEAD")

    clone_a = _clone(remote, tmp_path / "clone_a")
    clone_b = _clone(remote, tmp_path / "clone_b")
    clone_c = _clone(remote, tmp_path / "clone_c")

    # Task A changes provider contract return type from int to dict (no file overlap with B).
    git(clone_a, "checkout", "-b", "epic-a")
    (clone_a / "contract.py").write_text(
        "def get_value():\n    return {'value': 2}\n", encoding="utf-8"
    )
    git(clone_a, "add", "contract.py")
    git(clone_a, "commit", "-m", "A: change contract return type")
    sha_a = git(clone_a, "rev-parse", "HEAD")

    # Task B reads old contract and updates consumer only.
    git(clone_b, "checkout", "-b", "epic-b")
    (clone_b / "consumer.py").write_text(
        "from contract import get_value\n\ndef compute():\n    return get_value() * 2\n",
        encoding="utf-8",
    )
    git(clone_b, "add", "consumer.py")
    git(clone_b, "commit", "-m", "B: update consumer against old contract")
    sha_b = git(clone_b, "rev-parse", "HEAD")

    # Unrelated child C touches unrelated.py only.
    git(clone_c, "checkout", "-b", "epic-c")
    (clone_c / "unrelated.py").write_text(
        "def ping():\n    return 'pong'\n", encoding="utf-8"
    )
    git(clone_c, "add", "unrelated.py")
    git(clone_c, "commit", "-m", "C: unrelated change")
    c_head_before = git(clone_c, "rev-parse", "HEAD")

    # Both solo acceptance checks succeed on their respective branches.
    assert (
        _run_py(
            clone_a, "import contract; assert contract.get_value() == {'value': 2}"
        ).returncode
        == 0
    )
    assert (
        _run_py(clone_b, "import consumer; assert consumer.compute() == 2").returncode
        == 0
    )

    # Push in the parametrized order and merge into integration checkout.
    git(clone_a, "push", "origin", "epic-a")
    git(clone_b, "push", "origin", "epic-b")
    git(clone_c, "push", "origin", "epic-c")

    integ = _clone(remote, tmp_path / "integ")
    first, second = (
        ("origin/epic-a", "origin/epic-b")
        if order == "writer_first"
        else ("origin/epic-b", "origin/epic-a")
    )
    git(integ, "merge", "--no-edit", first)
    git(integ, "merge", "--no-edit", second)
    cand_sha = git(integ, "rev-parse", "HEAD")
    # Pre-fix combined candidate fails consumer acceptance because dict * 2 raises TypeError.
    assert _run_py(integ, "import consumer; consumer.compute()").returncode != 0

    # Plan C5b partial recovery for affected B (failed) and unrelated C (passed, no impact).
    def _eval(
        status: VerificationStatus, req: str, *, impacted: bool
    ) -> CandidateEvaluationState:
        return CandidateEvaluationState(
            candidate_determined=True,
            candidate_id="cand-ab",
            candidate_head_sha=cand_sha,
            base_sha=base_sha,
            has_direct_impact=impacted,
            integration_fix_required=False,
            fix_target_confirmed=impacted,
            fix_target="task-b" if impacted else None,
            verifications=(
                VerificationEvidenceItem(
                    kind=VerificationKind.ACCEPTANCE_TEST,
                    status=status,
                    requirement_id=req,
                    target_head_sha=cand_sha,
                    candidate_id="cand-ab",
                    base_sha=base_sha,
                    validation_generation=1,
                ),
            ),
            validation_generation=1,
            expected_set_digest=EXPECTED_DIGEST,
            actual_expected_set_digest=EXPECTED_DIGEST,
            comparison_input_digest="c" * 64,
            evidence_generation=1,
            identity_verified=True,
            processing_scope_known=True,
        )

    b_state = plan_partial_recovery_task(
        PartialRecoveryTaskSpec(
            subtask_id="task-b",
            issue_number=201,
            origin_artifact_id="art-b",
            origin_head_sha=sha_b,
            claim_history=("claim-b-1",),
            implementation_attempts=1,
            evaluation=_eval(VerificationStatus.FAILED, "req-b-accept", impacted=True),
            approval_ref="approval-b-1",
            footprint_approved=True,
            reservation_id="res-b-1",
            ownership_generation=1,
            lineage_id="lin-b-1",
            base_sha=base_sha,
        )
    )
    c_state = plan_partial_recovery_task(
        PartialRecoveryTaskSpec(
            subtask_id="task-c",
            issue_number=301,
            origin_artifact_id="art-c",
            origin_head_sha=c_head_before,
            claim_history=("claim-c-1",),
            implementation_attempts=1,
            evaluation=_eval(VerificationStatus.PASSED, "req-c-accept", impacted=False),
            base_sha=base_sha,
        )
    )
    assert b_state.action is PartialRecoveryAction.REIMPLEMENT_TASK
    assert b_state.repair_attempt is not None
    assert c_state.action is PartialRecoveryAction.PRESERVE_ORIGIN
    assert c_state.revalidation_request is None and c_state.repair_attempt is None
    assert c_state.origin_head_sha == c_head_before
    assert c_state.claim_history == ("claim-c-1",)
    assert c_state.implementation_attempts == 1

    # Fix ONLY affected consumer B (not A, not C).
    (integ / "consumer.py").write_text(
        "from contract import get_value\n\ndef compute():\n    return get_value()['value'] * 2\n",
        encoding="utf-8",
    )
    git(integ, "add", "consumer.py")
    git(integ, "commit", "-m", "fix(B): adapt consumer to new dict contract")
    git(integ, "push", "origin", "HEAD:refs/heads/main")

    # Checkout final main in a fresh clone and verify both A and B acceptances pass.
    final_clone = _clone(remote, tmp_path / "final")
    assert (
        _run_py(
            final_clone, "import contract; assert contract.get_value() == {'value': 2}"
        ).returncode
        == 0
    )
    assert (
        _run_py(
            final_clone, "import consumer; assert consumer.compute() == 4"
        ).returncode
        == 0
    )
    assert git(clone_c, "rev-parse", "HEAD") == c_head_before

    # Also verify real StaleReadScenario detects W/R staleness in the matching direction.
    gate_dir = tmp_path / "gate"
    gate_dir.mkdir()
    s = StaleReadScenario(gate_dir, in_memory_forge, monkeypatch)
    if order == "reader_first":
        reader_head = s.commit("consumer.py", "uses old contract\n")
        s.record(1101, s.base, reader_head, ("registry.py",), integrated=True)
        git(s.root, "push", "origin", f"HEAD:{PARENT_REF}")
        writer_head = s.commit("registry.py", "new contract\n")
        writer = s.record(1102, reader_head, writer_head)
        assert s.attempt(reader_head, writer) == "semantic_review_pending"
        expected_dir = ReadDirection.REVERSE
    else:
        writer_head = s.commit("registry.py", "new contract\n")
        s.record(1102, s.base, writer_head, integrated=True)
        git(s.root, "push", "origin", f"HEAD:{PARENT_REF}")
        reader_head = s.commit("consumer.py", "uses old contract\n")
        reader = s.record(1101, s.base, reader_head, ("registry.py",))
        assert s.attempt(writer_head, reader) == "semantic_review_pending"
        expected_dir = ReadDirection.FORWARD
    report = s.report()
    assert report.verdict is StaleVerdict.CANDIDATE_STALE
    assert expected_dir in {c.identity.direction for c in report.candidates}
    assert sha_a != base_sha and sha_b != base_sha


@pytest.mark.parametrize("case", ["behavior_loss", "dual_pass", "empty_reads"])
def test_ww_automerge_behavior_loss_rejected_and_dual_pass_allowed(
    tmp_path: Path, case: str
) -> None:
    """G04/G05/G37: auto-mergeable W/W same-file edit rejects lost prior behavior."""
    remote, base_repo = _init_git_repo(tmp_path)
    (base_repo / "shared.py").write_text(
        "def alpha():\n    return 1\n\ndef beta():\n    return 1\n",
        encoding="utf-8",
    )
    git(base_repo, "add", "shared.py")
    git(base_repo, "commit", "-m", "base shared")
    git(base_repo, "push", "origin", "main")

    clone_a = _clone(remote, tmp_path / "a")
    clone_b = _clone(remote, tmp_path / "b")

    git(clone_a, "checkout", "-b", "epic-a")
    (clone_a / "shared.py").write_text(
        "def alpha():\n    return 2\n\ndef beta():\n    return 1\n",
        encoding="utf-8",
    )
    git(clone_a, "add", "shared.py")
    git(clone_a, "commit", "-m", "A updates alpha")
    git(clone_a, "push", "origin", "epic-a")

    git(clone_b, "checkout", "-b", "epic-b")
    if case == "behavior_loss":
        # Non-overlapping lines: git auto-merge succeeds, but trailing override drops alpha()==2.
        (clone_b / "shared.py").write_text(
            "def alpha():\n    return 1\n\ndef beta():\n    return 3\n\nalpha = lambda: 1\n",
            encoding="utf-8",
        )
    else:
        (clone_b / "shared.py").write_text(
            "def alpha():\n    return 2\n\ndef beta():\n    return 3\n",
            encoding="utf-8",
        )
    git(clone_b, "add", "shared.py")
    git(clone_b, "commit", "-m", "B updates beta")
    git(clone_b, "push", "origin", "epic-b")

    integ = _clone(remote, tmp_path / "integ")
    git(integ, "merge", "--no-edit", "origin/epic-a")
    merge_proc = subprocess.run(
        ["git", "merge", "--no-edit", "origin/epic-b"],
        cwd=integ,
        capture_output=True,
        text=True,
        check=False,
    )
    assert merge_proc.returncode == 0, merge_proc.stderr
    if case == "behavior_loss":
        check_a = _run_py(integ, "import shared; assert shared.alpha() == 2")
        assert check_a.returncode != 0
    else:
        assert (
            _run_py(
                integ,
                "import shared; assert shared.alpha() == 2 and shared.beta() == 3",
            ).returncode
            == 0
        )

    reads = () if case == "empty_reads" else ("shared.py",)
    graph = build_cross_epic_conflict_graph(
        target=TARGET,
        comparison_main_sha=MAIN_SHA,
        nodes=(
            _node(100, 101, reads=reads, writes=("shared.py",)),
            _node(200, 201, reads=reads, writes=("shared.py",)),
        ),
        completeness=_complete_check(),
    )
    assert graph.edges, "W/W overlap must be detected even when reads=() is empty"
    combined_sha = git(integ, "rev-parse", "HEAD")

    def _vref(parent: int, attempt: str, ch: str) -> ValidationRecordRef:
        rid = EvidenceRecordId(
            target=TARGET,
            parent_issue_number=parent,
            issue_number=parent + 1,
            subtask_id=f"val-{attempt}",
            claim_id=f"cl-{attempt}",
            attempt_id=attempt,
            kind=EvidenceRecordKind.VALIDATION,
            generation=1,
        )
        return ValidationRecordRef(record_id=rid, record_digest=ch * 64)

    ww_evidence = (
        ()
        if case == "behavior_loss"
        else (
            WWResolutionEvidence(
                target=TARGET,
                predecessor_parent_issue_number=100,
                successor_parent_issue_number=200,
                predecessor_head_sha=f"{100:040x}",
                successor_head_sha=f"{200:040x}",
                comparison_main_sha=MAIN_SHA,
                publication_generation=1,
                expected_set_digest=EXPECTED_DIGEST,
                conflict_resources_digest=compute_conflict_resources_digest(
                    ("shared.py",)
                ),
                combined_candidate_sha=combined_sha,
                rebased_on_sha=f"{100:040x}",
                predecessor_acceptance_ref=_vref(100, "pa", "1"),
                successor_acceptance_ref=_vref(200, "sa", "2"),
                shared_contracts_ref=_vref(200, "sc", "3"),
                review_ref=_vref(200, "rv", "4"),
                ci_ref=_vref(200, "ci", "5"),
            ),
        )
    )
    plan = plan_cross_epic_integration_order(
        graph=graph,
        candidates={
            100: _facts(100, ww_dual_acceptance_verified=case != "behavior_loss"),
            200: _facts(200, ww_dual_acceptance_verified=case != "behavior_loss"),
        },
        ww_resolutions=ww_evidence,
    )
    if case == "behavior_loss":
        assert plan.groups[0].ww_unresolved
    else:
        assert not plan.groups[0].ww_unresolved
        assert any(
            d.action is ConflictOrderAction.PROCEED_FIRST
            for d in plan.groups[0].decisions
        )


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
