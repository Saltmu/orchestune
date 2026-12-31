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
    "aux_done_or_quiesced_not_participating",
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


def _run_quint_repl(
    script: str, timeout: int = 120
) -> subprocess.CompletedProcess[str]:
    cmd = [
        str(quint_executable()),
        "--backend=typescript",
        "-r",
        f"{MODEL_PATH.relative_to(ROOT)}::cross_epic_integration",
    ]
    proc = subprocess.run(
        cmd,
        cwd=ROOT,
        input=script,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    assert proc.returncode == 0, f"quint repl failed:\n{proc.stdout}\n{proc.stderr}"
    assert not proc.stderr.strip(), f"quint repl emitted stderr:\n{proc.stderr}"
    combined = proc.stdout.lower()
    for marker in (
        "static analysis error",
        "error [qnt",
        "runtime error",
        "typechecking failed",
    ):
        assert (
            marker not in combined
        ), f"quint repl emitted diagnostic ({marker}):\n{proc.stdout}"
    return proc


def test_ci_workflow_isolates_cross_epic_quint_test() -> None:
    ci_yml = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    target = "tests/test_quint_cross_epic_model.py"
    assert (
        ci_yml.count(target) >= 3
    ), f"Expected {target} in ci-ubuntu-static and both Ubuntu/Windows shard excludes"
    assert f"--exclude {target}" in ci_yml
    local_ci = (ROOT / "scripts" / "local-ci.sh").read_text(encoding="utf-8")
    assert f"--ignore={target}" in local_ci


def test_fix_write_cannot_interleave_with_merge_evidence_publication() -> None:
    model_text = MODEL_PATH.read_text(encoding="utf-8")
    assert (
        "prevEvidencePublishedGen" in model_text
    ), "INV-09 should track prevEvidencePublishedGen to detect prohibited publications"
    # Replay sequence from Codex P2 #1: apply_merge -> record_fix_write -> confirm_merge_evidence.
    # apply_merge always sets mergeInFlight = true regardless of nondet resultKnown,
    # so record_fix_write must return false and leave fixWritePendingEval == false.
    repl_script = """init
request_candidate
generate_candidate
validate_candidate
permit_merge
apply_merge
mergeInFlight
record_fix_write
fixWritePendingEval
.exit
"""
    proc = _run_quint_repl(repl_script)
    tokens = [line.strip().lstrip(">").strip() for line in proc.stdout.splitlines()]
    bool_outputs = [t for t in tokens if t in ("true", "false")]
    assert bool_outputs[-3:] == [
        "true",
        "false",
        "false",
    ], f"Expected mergeInFlight=true and record_fix_write blocked:\n{proc.stdout}"


def test_parent_done_releases_participation_for_max_active_one() -> None:
    model_text = MODEL_PATH.read_text(encoding="utf-8")
    assert (
        "participating.exclude(Set(lastAppliedOwner))" in model_text
    ), "confirm_merge_evidence must remove lastAppliedOwner from participating when marking done"
    proc = _run_quint(
        "run",
        str(MODEL_PATH.relative_to(ROOT)),
        "--backend=typescript",
        "--seed=0x2542",
        "--max-steps=30",
        "--max-samples=200",
        "--invariant=aux_done_or_quiesced_not_participating",
    )
    assert (
        proc.returncode == 0
    ), f"aux_done_or_quiesced_not_participating failed:\n{proc.stdout}\n{proc.stderr}"


def test_confirm_merge_evidence_and_queue_mutations_fenced_after_lock_loss() -> None:
    model_text = MODEL_PATH.read_text(encoding="utf-8")
    for marker in (
        "prevSharedLaunchCount",
        "prevParticipationGen",
        "evidencePublishedGen == prevEvidencePublishedGen",
    ):
        assert (
            marker in model_text
        ), f"INV-11 missing post-lock mutation check: {marker}"

    # 1) Codex Round 2 P2 replay: merge -> reconcile -> lose_queue_lock -> confirm_merge_evidence
    # Calling confirm_merge_result directly reconciles when mergeResultUnknown is true and
    # is a clean no-op (false) when already known; explicitly verify all preconditions
    # before lose_queue_lock so confirm_merge_evidence can only be blocked by queueLockHeld.
    repl_script = """init
request_candidate
generate_candidate
validate_candidate
permit_merge
apply_merge
confirm_merge_result
mergeResultUnknown
mergeEvidencePending
fixWritePendingEval
lose_queue_lock
confirm_merge_evidence
hold_parent
evidencePublishedGen
queueLockHeld
.exit
"""
    proc = _run_quint_repl(repl_script)
    lines = [line.strip().lstrip(">").strip() for line in proc.stdout.splitlines()]
    values = [t for t in lines if t in ("true", "false", "1", "2")]
    # Last 8 outputs correspond to:
    # mergeResultUnknown, mergeEvidencePending, fixWritePendingEval,
    # lose_queue_lock, confirm_merge_evidence, hold_parent, evidencePublishedGen, queueLockHeld
    assert values[-8:] == [
        "false",
        "true",
        "false",
        "true",
        "false",
        "false",
        "1",
        "false",
    ], f"Expected reconciled preconditions and post-lock-loss fencing:\n{proc.stdout}"

    # 2) Same-class check: lose_queue_lock must clear any previously granted mergePermitted.
    permit_script = """init
request_candidate
generate_candidate
validate_candidate
permit_merge
mergePermitted
lose_queue_lock
mergePermitted
.exit
"""
    proc2 = _run_quint_repl(permit_script)
    lines2 = [line.strip().lstrip(">").strip() for line in proc2.stdout.splitlines()]
    bools2 = [t for t in lines2 if t in ("true", "false")]
    assert bools2[-3:] == [
        "true",
        "true",
        "false",
    ], f"Expected mergePermitted=true before lock loss and false after:\n{proc2.stdout}"
