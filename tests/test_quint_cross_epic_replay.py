"""C9-M3 / C10 Python replay alignment for cross-EPIC Quint traces (#2625 / #2626 / EPIC #2542).

Replays real ITF traces emitted by `specs/quint/cross_epic_integration.qnt` against:
- C1 evidence contracts (`orchestune/read_dependencies/cross_epic_contracts.py`)
- C5a stale classification (`orchestune/read_dependencies/validation.py`)
- C5b partial recovery routing (`orchestune/integrator/attempt_state.py`)
- C6b guarded final-PR merge state machine (`orchestune/integrator/parent_completion.py`)
- C8b shared budget & scheduler contracts (`orchestune/dispatch/queue_contracts.py`)
- Independent Python checks for INV-01, INV-04..INV-06, INV-08, INV-09, INV-11..INV-13,
  and auxiliary invariants across every decoded trace state.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from orchestune.read_dependencies.cross_epic_contracts import (
    EvidenceRecordKind,
    compute_expected_set_digest,
)
from orchestune.read_dependencies.validation import (
    CandidateEvaluationState,
    CrossEpicStaleClassification,
    RevalidationRequestSpec,
    VerificationEvidenceItem,
    VerificationKind,
    VerificationStatus,
    build_revalidation_request,
    classify_cross_epic_staleness,
    verify_collected_verification_result,
)
from tests.quint_cross_epic_replay import replay_cross_epic_trace
from tests.quint_replay import decode, quint_executable
from tests.verification_contract_test_support import ContractViolation

ROOT = Path(__file__).resolve().parents[1]
MODEL_PATH = ROOT / "specs" / "quint" / "cross_epic_integration.qnt"
MAX_SHARED_LAUNCHES = 8
MAX_INVALIDATIONS = 3
MAX_RETRIES = 2

pytestmark = pytest.mark.integration


def _generate_itf_trace(root: Path, seed: str) -> list[dict[str, Any]]:
    itf_path = root / f"cross_epic_replay_{seed}.itf.json"
    cmd = [
        str(quint_executable()),
        "run",
        str(MODEL_PATH.relative_to(ROOT)),
        "--backend=typescript",
        f"--seed={seed}",
        "--max-steps=24",
        "--max-samples=1",
        "--invariant=safety",
        f"--out-itf={itf_path}",
    ]
    proc = subprocess.run(
        cmd,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, f"quint run failed:\n{proc.stdout}\n{proc.stderr}"
    raw = json.loads(itf_path.read_text(encoding="utf-8"))
    return [decode({k: v for k, v in s.items() if k != "#meta"}) for s in raw["states"]]


def _base_trace_state(**overrides: Any) -> dict[str, Any]:
    state: dict[str, Any] = {
        "sharedMode": "multi_epic",
        "maxActiveEpics": 2,
        "maxConcurrentWorkers": 2,
        "configGen": 1,
        "participationGen": 1,
        "prevParticipationGen": 1,
        "queueOwnerGen": 1,
        "queueLockHeld": True,
        "parentState": {"A": "runnable", "B": "runnable", "C": "runnable"},
        "participating": ["A", "B"],
        "issueOwner": {"A1": "none", "B1": "none", "C1": "none"},
        "sharedLaunchCount": 0,
        "prevSharedLaunchCount": 0,
        "mainGen": 1,
        "evidencePublishedGen": 1,
        "prevEvidencePublishedGen": 1,
        "expectedSetComplete": True,
        "observedSetComplete": True,
        "wwUnresolved": False,
        "classification": CrossEpicStaleClassification.UNAFFECTED.value,
        "fixWritePendingEval": False,
        "candidateGen": 1,
        "validatedBaseGen": 1,
        "validatedCandidateGen": 1,
        "validatedEvidenceGen": 1,
        "validationPassed": False,
        "mergePermitted": False,
        "mergeInFlight": False,
        "mergeResultUnknown": False,
        "mergeEvidencePending": False,
        "concurrentMergeObserved": False,
        "invalidationsUsed": 0,
        "prevInvalidationsUsed": 0,
        "retryCount": 0,
        "prevRetryCount": 0,
    }
    state.update(overrides)
    return state


def _synthetic_runtime_trace() -> list[dict[str, Any]]:
    return [
        _base_trace_state(),
        _base_trace_state(
            issueOwner={"A1": "A", "B1": "none", "C1": "none"},
            sharedLaunchCount=1,
        ),
        _base_trace_state(
            issueOwner={"A1": "A", "B1": "B", "C1": "none"},
            sharedLaunchCount=2,
            prevSharedLaunchCount=1,
            validationPassed=True,
            mergePermitted=True,
        ),
        _base_trace_state(
            issueOwner={"A1": "none", "B1": "B", "C1": "none"},
            sharedLaunchCount=2,
            prevSharedLaunchCount=2,
            queueLockHeld=False,
            mergePermitted=False,
            mergeResultUnknown=True,
            classification=CrossEpicStaleClassification.REVALIDATION_REQUIRED.value,
        ),
    ]


def _eval_c5a_scenario(
    *,
    expected_digest: str,
    actual_digest: str,
    status: VerificationStatus,
    base_sha: str,
    candidate_head_sha: str,
    evidence_generation: int,
    validation_generation: int,
    has_direct_impact: bool = False,
    integration_fix_required: bool = False,
) -> CrossEpicStaleClassification:
    item = VerificationEvidenceItem(
        kind=VerificationKind.CI,
        status=status,
        requirement_id="req-ci",
        target_head_sha=candidate_head_sha,
        candidate_id="cand-1",
        base_sha=base_sha,
        validation_generation=validation_generation,
    )
    state = CandidateEvaluationState(
        candidate_determined=True,
        candidate_id="cand-1",
        candidate_head_sha=candidate_head_sha,
        base_sha=base_sha,
        has_direct_impact=has_direct_impact,
        integration_fix_required=integration_fix_required,
        verifications=(item,),
        validation_generation=validation_generation,
        expected_set_digest=expected_digest,
        actual_expected_set_digest=actual_digest,
        comparison_input_digest="c" * 64,
        evidence_generation=evidence_generation,
        identity_verified=True,
        processing_scope_known=True,
    )
    return classify_cross_epic_staleness(state).primary


@pytest.mark.parametrize("seed", ["0x2542", "0x2625", "0x9001"])
def test_replay_quint_traces_match_python_invariants(seed: str, tmp_path: Path) -> None:
    states = _generate_itf_trace(tmp_path, seed)
    assert len(states) >= 2
    replay_cross_epic_trace(states)


def test_c1_and_c5a_contracts_align_with_quint_classifications() -> None:
    digest = compute_expected_set_digest(("epic-A:impl:1", "epic-B:impl:1"))
    # C1 record kinds remain defined for evidence stages modeled in Quint.
    assert EvidenceRecordKind.IMPLEMENTATION.value
    assert EvidenceRecordKind.MERGE_RESULT.value

    base_sha = "a" * 40
    cand_sha = "b" * 40
    assert (
        _eval_c5a_scenario(
            expected_digest=digest,
            actual_digest="0" * 64,
            status=VerificationStatus.PASSED,
            base_sha=base_sha,
            candidate_head_sha=cand_sha,
            evidence_generation=1,
            validation_generation=1,
        )
        is CrossEpicStaleClassification.EVIDENCE_INCOMPLETE
    )
    assert (
        _eval_c5a_scenario(
            expected_digest=digest,
            actual_digest=digest,
            status=VerificationStatus.PENDING,
            base_sha=base_sha,
            candidate_head_sha=cand_sha,
            evidence_generation=1,
            validation_generation=1,
            has_direct_impact=True,
        )
        is CrossEpicStaleClassification.REVALIDATION_REQUIRED
    )
    assert (
        _eval_c5a_scenario(
            expected_digest=digest,
            actual_digest=digest,
            status=VerificationStatus.PASSED,
            base_sha=base_sha,
            candidate_head_sha=cand_sha,
            evidence_generation=2,
            validation_generation=2,
            has_direct_impact=True,
        )
        is CrossEpicStaleClassification.REVALIDATED
    )
    assert (
        _eval_c5a_scenario(
            expected_digest=digest,
            actual_digest=digest,
            status=VerificationStatus.PASSED,
            base_sha=base_sha,
            candidate_head_sha=cand_sha,
            evidence_generation=2,
            validation_generation=2,
            has_direct_impact=False,
        )
        is CrossEpicStaleClassification.UNAFFECTED
    )
    assert (
        _eval_c5a_scenario(
            expected_digest=digest,
            actual_digest=digest,
            status=VerificationStatus.PASSED,
            base_sha=base_sha,
            candidate_head_sha=cand_sha,
            evidence_generation=2,
            validation_generation=2,
            integration_fix_required=True,
        )
        is CrossEpicStaleClassification.INTEGRATION_FIX_REQUIRED
    )

    req = build_revalidation_request(
        RevalidationRequestSpec(
            parent_issue_number=2542,
            issue_number=2625,
            subtask_id="task-2625",
            attempt_id="attempt-1",
            attempt_generation=1,
            origin_resources=("orchestune/x.py",),
            observed_versions=(("orchestune/x.py", "v1"),),
            candidate_versions=(("orchestune/x.py", "v2"),),
            propagation_paths=(("orchestune/x.py",),),
            required_kinds=(VerificationKind.CI,),
            base_sha=base_sha,
            implementation_head_sha=cand_sha,
            candidate_head_sha=cand_sha,
            candidate_id="cand-1",
            expected_set_digest=digest,
            comparison_input_digest="c" * 64,
            evidence_generation=2,
        )
    )
    stale_item = VerificationEvidenceItem(
        kind=VerificationKind.CI,
        status=VerificationStatus.PASSED,
        requirement_id="req-ci",
        target_head_sha=cand_sha,
        candidate_id="cand-1",
        base_sha="d" * 40,
        validation_generation=1,
    )
    ok, mismatch_reasons = verify_collected_verification_result(
        req,
        (stale_item,),
        expected_validation_generation=2,
        expected_evidence_digest=digest,
    )
    assert (
        not ok and mismatch_reasons
    ), "INV-05/INV-08: stale base/gen binding must be rejected"


def test_ci_workflow_isolates_cross_epic_replay_test() -> None:
    ci_yml = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    target = "tests/test_quint_cross_epic_replay.py"
    assert (
        ci_yml.count(target) >= 3
    ), f"Expected {target} in ci-ubuntu-static and both Ubuntu/Windows shard excludes"
    assert f"--exclude {target}" in ci_yml
    local_ci = (ROOT / "scripts" / "local-ci.sh").read_text(encoding="utf-8")
    assert f"--ignore={target}" in local_ci


def test_c5b_c6b_c8b_runtime_contracts_align_with_quint_model() -> None:
    """C10 (#2626): align C5b routing, C6b lock/gen guards, and C8b caps with Quint."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from orchestune.dispatch.queue_contracts import (
        ParentRuntimeState,
        SharedBudgetSnapshot,
    )
    from orchestune.integrator.attempt_state import (
        PartialRecoveryAction,
        route_stale_classification,
    )
    from orchestune.integrator.parent_completion import (
        FinalPrMergeRecord,
        FinalPrMergeState,
        FinalPrValidationGeneration,
        GuardedMergeContext,
        InvalidationBudget,
        advance_final_pr_merge_state,
    )

    # C5b: all 6 Quint/C5a classifications map deterministically to a recovery action.
    for cls_member in CrossEpicStaleClassification:
        action = route_stale_classification(SimpleNamespace(primary=cls_member.value))
        assert isinstance(action, PartialRecoveryAction)
    assert (
        route_stale_classification(
            SimpleNamespace(primary=CrossEpicStaleClassification.UNAFFECTED.value)
        )
        is PartialRecoveryAction.PRESERVE_ORIGIN
    )

    # C6b: INV-11 (queue lock not held) and INV-05/INV-08 (gen mismatch) never merge.
    gen = FinalPrValidationGeneration(
        repo="Saltmu/orchestune",
        target_ref="refs/heads/main",
        main_sha="1" * 40,
        pr_head_sha="2" * 40,
        candidate_id="cand-replay",
        evidence_digest="a" * 64,
        expected_set_digest="b" * 64,
        publication_generation=1,
        mechanism="ruleset-strict+match-head+evidence-gate",
    )
    rec = FinalPrMergeRecord(
        pr_number=99,
        base_branch="main",
        state=FinalPrMergeState.VALIDATED,
        generation=gen,
        invalidation_budget=InvalidationBudget(lineage_key="pr-99", count=0, limit=3),
    )
    forge = MagicMock()
    stored: list[FinalPrMergeRecord] = []
    no_lock_ctx = GuardedMergeContext(
        target_supported=True,
        current_generation=gen,
        expected_generation_fingerprint=gen.fingerprint(),
        operation_id="op-no-lock",
        capabilities_ok=True,
        required_checks_passed=True,
        queue_lock_held=False,
        record_store=stored.append,
    )
    held = advance_final_pr_merge_state(rec, no_lock_ctx, forge)
    assert held.state is FinalPrMergeState.HELD
    forge.merge_pull_request.assert_not_called()

    # C8b: INV-01 worker cap and parent lifecycle names align with Quint model.
    budget = SharedBudgetSnapshot(
        max_active_epics=2, max_concurrent=2, active_worker_reservations=2
    )
    assert budget.can_allocate_worker() == (False, "max_concurrent_reached")
    assert ParentRuntimeState.SAFELY_PAUSED.value == "safely_paused"
    assert ParentRuntimeState.COMPLETED.value == "completed"


def test_synthetic_cross_epic_trace_replays_c5b_c6b_c7_c8b() -> None:
    """Exercise full C5b/C6b/C7/C8b runtime replay without requiring Quint binary."""
    replay_cross_epic_trace(_synthetic_runtime_trace())


def test_fault_control_detects_c6b_lock_loss_bypass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fault injection (INV-11): skipping C6b lock-loss hold must fail replay."""
    from dataclasses import replace

    import tests.quint_cross_epic_replay as replay_mod
    from orchestune.integrator.parent_completion import (
        FinalPrMergeState,
        advance_final_pr_merge_state,
    )

    def _bad_advance(rec: Any, ctx: Any, forge: Any) -> Any:
        if not ctx.queue_lock_held:
            return replace(rec, state=FinalPrMergeState.MERGED_VERIFIED)
        return advance_final_pr_merge_state(rec, ctx, forge)

    monkeypatch.setattr(replay_mod, "advance_final_pr_merge_state", _bad_advance)
    with pytest.raises(ContractViolation, match="INV-11 C6b"):
        replay_cross_epic_trace(_synthetic_runtime_trace())


def test_fault_control_detects_c5b_stale_gen_acceptance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fault injection (INV-08): accepting drifted validation gen must fail replay."""
    import tests.quint_cross_epic_replay as replay_mod

    monkeypatch.setattr(
        replay_mod,
        "check_validation_generation_compat",
        lambda *args, **kwargs: (True, None),
    )
    with pytest.raises(ContractViolation, match="INV-08 C5b"):
        replay_cross_epic_trace(_synthetic_runtime_trace())


def test_fault_control_detects_c7_duplicate_owner_acceptance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fault injection (INV-02): accepting duplicate issue reserve must fail replay."""
    import tests.quint_cross_epic_replay as replay_mod
    from orchestune.claim.global_reservation_contracts import (
        GlobalReservationOpStatus,
        ReservationTransitionDecision,
    )
    from orchestune.claim.global_reservation_rules import evaluate_and_reserve

    calls = {"n": 0}

    def _leaky_reserve(ledger: Any, request: Any) -> Any:
        calls["n"] += 1
        if request.reservation_id.startswith("res-dup-"):
            return ReservationTransitionDecision(
                ok=True,
                status=GlobalReservationOpStatus.ACQUIRED,
                ledger=ledger,
                reservation=None,
            )
        return evaluate_and_reserve(ledger, request)

    monkeypatch.setattr(replay_mod, "evaluate_and_reserve", _leaky_reserve)
    with pytest.raises(ContractViolation, match="INV-02 duplicate reserve"):
        replay_cross_epic_trace(_synthetic_runtime_trace())
