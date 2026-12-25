"""C9-M2 fault-injection counterexample and liveness checks for cross-EPIC Quint model (#2625)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tests.quint_replay import quint_executable

ROOT = Path(__file__).resolve().parents[1]
MODEL_PATH = ROOT / "specs" / "quint" / "cross_epic_integration_mutants.qnt"

# All 22 required fault models from Issue #2625 "誤実装モデルと必須反例".
FAULT_CASES: tuple[tuple[str, str], ...] = (
    ("non_atomic_reservation", "inv01_worker_cap"),
    ("stale_gen_acquire", "inv03_generation_fencing"),
    ("ttl_only_release", "inv07_no_cross_parent_gc"),
    ("no_main_merge_exclusion", "inv04_exclusive_main_merge"),
    ("skip_base_check", "inv05_candidate_freshness"),
    ("skip_evidence_gen_check", "inv05_candidate_freshness"),
    ("permit_on_request_only", "inv05_candidate_freshness"),
    ("skip_expected_set_check", "inv06_no_unresolved_ww_or_incomplete_evidence"),
    ("skip_ww_both_validation", "inv06_no_unresolved_ww_or_incomplete_evidence"),
    ("cross_parent_gc", "inv07_no_cross_parent_gc"),
    ("promote_stale_on_restart", "inv08_no_stale_validation_promotion_on_restart"),
    ("skip_fix_write_reeval", "inv09_no_publish_with_unevaluated_fix_write"),
    ("count_held_as_free", "inv10_held_parent_reservations_not_free"),
    ("mutate_after_lock_loss", "inv11_no_mutation_after_queue_lock_loss"),
    (
        "merge_before_evidence_confirm",
        "inv12_no_followup_merge_while_prior_unconfirmed",
    ),
    ("reset_retry_on_restart", "inv13_monotonic_retry_lineage"),
    ("legacy_client_bypass", "aux_legacy_client_blocked"),
    ("no_revalidation_progress", "liveness_revalidation_progress"),
    ("unfair_same_priority", "liveness_n_within_n_fairness"),
    ("unfair_after_fair_prefix", "liveness_n_within_n_fairness"),
    ("reset_invalidation_budget", "aux_invalidation_budget_monotonic"),
    ("per_terminal_launch_count", "aux_shared_launch_cap"),
    ("cycle_count_per_round", "aux_cycle_budget_cap"),
)

IMPORTED_INVARIANTS: tuple[str, ...] = (
    "inv01_worker_cap",
    "inv03_generation_fencing",
    "inv04_exclusive_main_merge",
    "inv05_candidate_freshness",
    "inv06_no_unresolved_ww_or_incomplete_evidence",
    "inv07_no_cross_parent_gc",
    "inv08_no_stale_validation_promotion_on_restart",
    "inv09_no_publish_with_unevaluated_fix_write",
    "inv10_held_parent_reservations_not_free",
    "inv11_no_mutation_after_queue_lock_loss",
    "inv12_no_followup_merge_while_prior_unconfirmed",
    "inv13_monotonic_retry_lineage",
    "aux_legacy_client_blocked",
    "aux_invalidation_budget_monotonic",
    "aux_shared_launch_cap",
)

pytestmark = pytest.mark.integration


def _run_quint(*args: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    cmd = [str(quint_executable()), *args]
    return subprocess.run(
        cmd,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def test_mutant_model_reuses_normal_model_and_windowed_fairness() -> None:
    assert MODEL_PATH.is_file(), f"Missing C9-M2 mutant model: {MODEL_PATH}"
    text = MODEL_PATH.read_text(encoding="utf-8")
    assert (
        'import cross_epic_integration.* from "./cross_epic_integration"' in text
    ), "Mutant model must import cross_epic_integration directly"
    for inv in IMPORTED_INVARIANTS:
        assert (
            f"val {inv} =" not in text
        ), f"Mutant model must reuse {inv} from cross_epic_integration instead of redefining it"
    assert (
        "sincePickA" in text and "sincePickB" in text
    ), "Fairness must track allocations since each parent's last selection across windows"
    assert (
        "pickedA" not in text and "pickedB" not in text
    ), "Latched pickedA/pickedB flags must be removed"
    normal_section = text.split("action normal_step =", 1)[1].split(
        "action m2_step =", 1
    )[0]
    assert (
        "revalWaitTicks' = 0," not in normal_section
    ), "normal_step must not unconditionally reset revalWaitTicks to 0"
    assert (
        "pickCount % 2 == 0" not in normal_section
    ), "normal_step must not use a synthetic alternating schedule"
    for expr in (
        'classification == "REVALIDATION_REQUIRED"',
        "queueLockHeld",
        "selectionCount > prevSelectionCount",
        'parentState.get("A") == "runnable"',
        'parentState.get("B") == "runnable"',
        'Set("A", "B").contains(lastSelectedEpic)',
        'lastSelectedEpic == "A"',
        'lastSelectedEpic == "B"',
    ):
        assert (
            expr in normal_section
        ), f"normal_step must drive liveness monitors from actual transition state: {expr}"


def test_mutant_model_exists_and_typechecks() -> None:
    assert MODEL_PATH.is_file(), f"Missing C9-M2 mutant model: {MODEL_PATH}"
    proc = _run_quint("typecheck", str(MODEL_PATH.relative_to(ROOT)))
    assert (
        proc.returncode == 0
    ), f"quint typecheck failed:\n{proc.stdout}\n{proc.stderr}"


def test_normal_model_satisfies_all_m2_invariants() -> None:
    proc = _run_quint(
        "run",
        str(MODEL_PATH.relative_to(ROOT)),
        "--backend=typescript",
        "--init=init_normal",
        "--step=m2_step",
        "--seed=0x2625",
        "--max-steps=16",
        "--max-samples=100",
        "--invariant=normal_safety",
    )
    assert (
        proc.returncode == 0
    ), f"Normal C9-M2 model failed normal_safety:\n{proc.stdout}\n{proc.stderr}"


def test_normal_fairness_ignores_ineligible_parents_seed_0x63ff() -> None:
    # Regression test for Codex P2 (inline_comment:5052525831):
    # On seed 0x63ff, C is allocated, A is held, then B is allocated.
    # Because A is ineligible (not runnable), liveness_n_within_n_fairness must hold.
    proc = _run_quint(
        "run",
        str(MODEL_PATH.relative_to(ROOT)),
        "--backend=typescript",
        "--init=init_normal",
        "--step=m2_step",
        "--seed=0x63ff",
        "--max-steps=16",
        "--max-samples=1",
        "--invariant=liveness_n_within_n_fairness",
    )
    assert proc.returncode == 0, (
        "Held/ineligible parent must not accumulate fairness wait on seed 0x63ff:\n"
        f"{proc.stdout}\n{proc.stderr}"
    )


def test_normal_liveness_monitors_detect_real_unfair_traces() -> None:
    # Unconstrained cross_epic_integration::step has no fairness scheduler, so
    # transition-driven liveness monitors must report a real violation rather than
    # passing via hardcoded resets or synthetic alternation.
    proc = _run_quint(
        "run",
        str(MODEL_PATH.relative_to(ROOT)),
        "--backend=typescript",
        "--init=init_normal",
        "--step=m2_step",
        "--seed=0x2625",
        "--max-steps=16",
        "--max-samples=100",
        "--invariant=m2_safety",
    )
    combined = (proc.stdout + "\n" + proc.stderr).lower()
    assert proc.returncode != 0 and "violation" in combined, (
        "Expected transition-driven liveness monitors to detect real unfairness/stall "
        f"on unconstrained step:\n{proc.stdout}\n{proc.stderr}"
    )


@pytest.mark.parametrize(("fault", "invariant"), FAULT_CASES)
def test_fault_mutant_produces_counterexample(fault: str, invariant: str) -> None:
    proc = _run_quint(
        "run",
        str(MODEL_PATH.relative_to(ROOT)),
        "--backend=typescript",
        f"--init=init_{fault}",
        "--step=m2_step",
        "--seed=0x2625",
        "--max-steps=10",
        "--max-samples=100",
        f"--invariant={invariant}",
    )
    combined = (proc.stdout + "\n" + proc.stderr).lower()
    assert "typechecking failed" not in combined, (
        f"Fault {fault} hit type error instead of counterexample:\n"
        f"{proc.stdout}\n{proc.stderr}"
    )
    assert (
        "not found" not in combined
    ), f"Fault {fault} / invariant {invariant} missing:\n{proc.stdout}\n{proc.stderr}"
    assert proc.returncode != 0 and "violation" in combined, (
        f"Expected invariant violation counterexample for fault={fault} "
        f"invariant={invariant}, got rc={proc.returncode}:\n{proc.stdout}\n{proc.stderr}"
    )


def test_ci_workflow_isolates_cross_epic_mutants_test() -> None:
    ci_yml = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    target = "tests/test_quint_cross_epic_mutants.py"
    assert (
        ci_yml.count(target) >= 3
    ), f"Expected {target} in ci-ubuntu-static and both Ubuntu/Windows shard excludes"
    assert f"--exclude {target}" in ci_yml
    local_ci = (ROOT / "scripts" / "local-ci.sh").read_text(encoding="utf-8")
    assert f"--ignore={target}" in local_ci
