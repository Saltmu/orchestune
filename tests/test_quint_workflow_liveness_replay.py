"""A fixed trace for each workflow plus an independently seeded exploration."""

import json
from pathlib import Path

import pytest

from tests.quint_scenarios import REPLAY_DIR
from tests.quint_workflow_liveness_replay import CASES, replay, trace, validate

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("case", [*CASES, "sample"])
def test_workflow(case, tmp_path, claim_env, monkeypatch, integrator_env, fake_forge):
    root = Path(REPLAY_DIR or tmp_path) / "workflow"
    root.mkdir(parents=True, exist_ok=True)
    states = trace(root, case)
    try:
        replay(states, claim_env, monkeypatch, integrator_env, fake_forge)
    except Exception as exc:
        exc.add_note(f"case={case} seed=0x2445 steps=9 ITF={root}/{case}.itf.json")
        raise
    terminal = states[-1]["phase"]
    summary = {
        "case": case,
        "executed": 1,
        "completed": int(terminal == "ready"),
        "stopped": int(terminal != "ready"),
        "undetermined": 0,
    }
    (root / f"{case}.summary.json").write_text(json.dumps(summary), encoding="utf-8")


@pytest.mark.parametrize(
    ("case", "fault", "reason"),
    [
        ("single", "reject", "gate"),
        ("single", "base", "base branch mismatch"),
        ("single", "spin", "progress"),
        ("stale", "accept", "gate"),
    ],
)
def test_detect_fault(
    case, fault, reason, tmp_path, claim_env, monkeypatch, integrator_env, fake_forge
):
    states = trace(tmp_path, case)
    with pytest.raises(AssertionError, match=reason):
        replay(states, claim_env, monkeypatch, integrator_env, fake_forge, fault)


def test_missing_observations_fail(tmp_path):
    states = trace(tmp_path, "single")
    for bad in ([], states[:-1]):
        with pytest.raises(AssertionError, match="truncated"):
            validate(bad)
    del states[2]["turns"]
    with pytest.raises(KeyError):
        validate(states)
