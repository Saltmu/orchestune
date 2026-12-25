"""Tests for the C9-M1 cross-EPIC Quint model (#2625 / EPIC #2542)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tests.quint_replay import decode, quint_executable

ROOT = Path(__file__).resolve().parents[1]
MODEL_PATH = ROOT / "specs" / "quint" / "cross_epic_integration.qnt"

REQUIRED_INVARIANTS = (
    "inv01_worker_cap",
    "inv02_unique_issue_owner",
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
)

AUX_INVARIANTS = (
    "aux_shared_launch_cap",
    "aux_parent_participation_cap",
    "aux_invalidation_budget_monotonic",
    "aux_legacy_client_blocked",
)

C5A_CLASSIFICATIONS = (
    "EVIDENCE_INCOMPLETE",
    "INTEGRATION_FIX_REQUIRED",
    "REIMPLEMENTATION_REQUIRED",
    "REVALIDATION_REQUIRED",
    "REVALIDATED",
    "UNAFFECTED",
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


def test_cross_epic_model_exists_and_declares_contract() -> None:
    assert MODEL_PATH.is_file(), f"Missing model file: {MODEL_PATH}"
    text = MODEL_PATH.read_text(encoding="utf-8")
    for inv in (*REQUIRED_INVARIANTS, *AUX_INVARIANTS, "safety"):
        assert f"val {inv}" in text, f"Missing invariant definition: {inv}"
    for cls in C5A_CLASSIFICATIONS:
        assert cls in text, f"Missing C5a classification literal: {cls}"


def test_cross_epic_model_typechecks() -> None:
    proc = _run_quint("typecheck", str(MODEL_PATH.relative_to(ROOT)))
    assert (
        proc.returncode == 0
    ), f"quint typecheck failed:\n{proc.stdout}\n{proc.stderr}"


@pytest.mark.parametrize("seed", ["0x2542", "0x2625"])
def test_cross_epic_model_safety_holds(seed: str, tmp_path: Path) -> None:
    itf_path = tmp_path / f"cross_epic_{seed}.itf.json"
    proc = _run_quint(
        "run",
        str(MODEL_PATH.relative_to(ROOT)),
        "--backend=typescript",
        f"--seed={seed}",
        "--max-steps=20",
        "--max-samples=200",
        "--invariant=safety",
        f"--out-itf={itf_path}",
    )
    assert (
        proc.returncode == 0
    ), f"quint run failed (seed={seed}):\n{proc.stdout}\n{proc.stderr}"
    assert itf_path.is_file(), f"Expected ITF trace at {itf_path}"
    data = json.loads(itf_path.read_text(encoding="utf-8"))
    states = [
        decode({k: v for k, v in s.items() if k != "#meta"}) for s in data["states"]
    ]
    assert len(states) >= 2, "Expected non-trivial trace"
    assert states[0]["sharedMode"] == "multi_epic"
    assert states[0]["maxConcurrentWorkers"] in (1, 2)


@pytest.mark.parametrize("invariant", [*REQUIRED_INVARIANTS, *AUX_INVARIANTS])
def test_cross_epic_individual_invariant_holds(invariant: str) -> None:
    proc = _run_quint(
        "run",
        str(MODEL_PATH.relative_to(ROOT)),
        "--backend=typescript",
        "--seed=0x2625",
        "--max-steps=16",
        "--max-samples=60",
        f"--invariant={invariant}",
    )
    assert (
        proc.returncode == 0
    ), f"quint invariant {invariant} failed:\n{proc.stdout}\n{proc.stderr}"
