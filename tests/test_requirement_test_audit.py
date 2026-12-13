"""Contract checks for the manual audit."""

import json
import urllib.error
from pathlib import Path

import pytest
import yaml

from scripts import requirement_test_audit as audit

ROOT = Path(__file__).resolve().parents[1]


def fake(path, payload, key, timeout):
    if path == "decisions":
        return {
            "answers": {i: {"type": "noul", "noul": 0.4} for i in payload["questions"]},
            "usage": {"total_input_tokens": 100, "total_output_tokens": 0},
        }
    text = payload["contents"][0]["parts"][0]["text"]
    assert "test_case" not in text
    cases = (
        [[1, 2, False], [2, 2, False], [3, 2, True]]
        if "exceeds_limit" in text
        else [[1, False, "NEW"], [2, False, "EXHAUSTED"], [2, True, "RESUME"]]
    )
    return {
        "candidates": [
            {
                "finishReason": "STOP",
                "content": {"parts": [{"text": json.dumps(cases)}]},
            }
        ],
        "usageMetadata": {"promptTokenCount": 100, "totalTokenCount": 170},
    }


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setattr(audit, "post", fake)
    monkeypatch.setattr(audit.time, "sleep", lambda _: None)

    def invoke(key="private", prior=0):
        return audit.run(ROOT, tmp_path, key, audit.head(ROOT), prior)

    return invoke


def test_reuse(run, monkeypatch):
    first = run()
    assert first["status"] == "complete"
    assert {r["direction"] for r in first["rows"]} == {"A", "B"}
    monkeypatch.setattr(audit, "post", lambda *args: pytest.fail("repeated billing"))
    assert run()["estimated_usd"] == 0


@pytest.mark.parametrize(
    "code,count", [(401, 1), (402, 1), (403, 1), (404, 1), (429, 4), (503, 4)]
)
def test_stop(run, monkeypatch, code, count):
    calls = []

    def fail(*args):
        calls.append(1)
        raise urllib.error.HTTPError("private", code, "private", {}, None)

    monkeypatch.setattr(audit, "post", fail)
    result = run()
    assert len(calls) == count and result["status"] == "partial"
    assert "private" not in json.dumps(result)


def test_limits(run):
    assert run("")["status"] == "partial"
    assert run(prior=1)["status"] == "partial"
    assert run(prior=0.3)["status"] == "complete"


def test_manual():
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/requirement-test-audit.yml").read_text(
            encoding="utf-8"
        )
    )
    assert list(workflow.get("on", workflow.get(True))) == ["workflow_dispatch"]
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["concurrency"]["cancel-in-progress"] is False
    assert workflow["jobs"]["audit"]["steps"][-1]["with"]["retention-days"] == 14


def test_resume(run, monkeypatch):
    def partial(path, payload, *args):
        result = fake(path, payload, *args)
        result["answers"].pop("L1")
        return result

    monkeypatch.setattr(audit, "post", partial)
    assert run()["bands"]["unmeasured"] == 10
    monkeypatch.setattr(audit, "post", fake)
    result = run()
    assert result["status"] == "complete"
    assert sum(r["reused"] for r in result["rows"]) == 2


@pytest.mark.parametrize("reply", [{}, {"answers": {}}, None])
def test_invalid(run, monkeypatch, reply):
    monkeypatch.setattr(audit, "post", lambda *_: reply)
    assert run()["bands"] == {"unmeasured": 12}


def test_lock(run, tmp_path):
    (tmp_path / "active").touch()
    assert run()["status"] == "blocked"


def test_changed_sha(tmp_path):
    result = audit.run(ROOT, tmp_path, "private", "bad", 0)
    assert result["reason"] == "changed_sha"


@pytest.mark.parametrize(
    "field,value", [("decision_model", "unknown"), ("targets", [])]
)
def test_manifest(field, value):
    manifest = json.loads((ROOT / audit.MANIFEST).read_text(encoding="utf-8"))
    manifest[field] = value
    with pytest.raises(audit.Stop):
        audit.validate(manifest)


@pytest.mark.parametrize(
    "field,value,reason",
    [("run_usd", 0.000001, "run_budget"), ("wall_seconds", 0.00000001, "time_limit")],
)
def test_limit(run, monkeypatch, field, value, reason):
    validate = audit.validate

    def adjust(manifest):
        validate(manifest)
        manifest["limits"][field] = value

    monkeypatch.setattr(audit, "validate", adjust)
    assert run()["reason"] == reason


@pytest.mark.parametrize("finish", ["STOP", "MAX_TOKENS"])
def test_generation_failure(run, monkeypatch, finish):
    def broken(path, *args):
        result = fake(path, *args)
        if path != "decisions":
            result["candidates"][0].update(
                finishReason=finish, content={"parts": [{"text": "{"}]}
            )
        return result

    monkeypatch.setattr(audit, "post", broken)
    assert run()["status"] == "partial"


def test_reconcile(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_RUN_NUMBER", "2")
    monkeypatch.setenv("PRIOR_USD", "")
    audit.prepare()
    path = tmp_path / "audit-output/checkpoint.json"
    assert not path.exists()
    monkeypatch.setenv("PRIOR_USD", "0.3")
    audit.prepare()
    assert json.loads(path.read_text(encoding="utf-8"))["spent"] == 0.4


def test_report_headroom():
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/requirement-test-audit.yml").read_text(
            encoding="utf-8"
        )
    )
    job = workflow["jobs"]["audit"]
    step = next(s for s in job["steps"] if "GEMINI_API_KEY" in s.get("env", {}))
    limits = json.loads((ROOT / audit.MANIFEST).read_text(encoding="utf-8"))["limits"]
    assert limits["wall_seconds"] + 120 <= step["timeout-minutes"] * 60
    assert step["timeout-minutes"] < job["timeout-minutes"] <= 20


def _case(**overrides):
    case = {
        "issue": 1,
        "pr": 2,
        "negative_commit": "a" * 40,
        "positive_commit": "b" * 40,
        "negative_files": ["tests/test_x.py"],
        "positive_files": ["tests/test_x.py"],
        "atoms": [
            {
                "id": "I1-1",
                "text": "Behavior holds.",
                "source": "issue acceptance criteria, written before the fix",
                "expected": {"negative": "low", "positive": "high"},
            }
        ],
    }
    case.update(overrides)
    return {"schema_version": 1, "cases": [case]}


def test_cases_file_registered():
    data = json.loads((ROOT / audit.CASES).read_text(encoding="utf-8"))
    audit.validate_cases_file(data)
    assert [c["issue"] for c in data["cases"][:3]] == [2435, 2436, 2434]
    assert len(data["cases"]) == 38
    assert sum(len(c["atoms"]) for c in data["cases"]) == 141


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(schema_version=2),
        lambda d: d["cases"][0].update(negative_commit="short"),
        lambda d: d["cases"][0].update(negative_files=["../outside.py"]),
        lambda d: d["cases"][0].update(positive_files=[]),
        lambda d: d["cases"][0]["atoms"][0].update(source=""),
        lambda d: d["cases"][0]["atoms"][0]["expected"].update(negative="middle"),
        lambda d: d["cases"][0]["atoms"].append(dict(d["cases"][0]["atoms"][0])),
    ],
)
def test_cases_file_invalid(mutate):
    data = _case()
    mutate(data)
    with pytest.raises(audit.Stop):
        audit.validate_cases_file(data)


def test_case_bundle_missing_file():
    sha = audit.head(ROOT)
    bundle = audit.case_bundle(
        ROOT, sha, ["tests/test_ci_workflow.py", "tests/test_absent.py"]
    )
    assert "# file: tests/test_ci_workflow.py" in bundle
    assert "# file: tests/test_absent.py" not in bundle
    assert audit.case_bundle(ROOT, sha, ["tests/test_absent.py"]) == (
        "(no test file existed)"
    )


def test_calibration_math():
    cases = _case()["cases"]
    rows = [
        {"target": "case-1", "direction": "neg", "id": "I1-1", "score": 0.1},
        {"target": "case-1", "direction": "pos", "id": "I1-1", "score": 0.95},
    ]
    result = audit.calibration(rows, cases)
    assert result["atoms"] == 1
    assert result["negative_agreement"] == 1.0
    assert result["positive_agreement"] == 1.0
    assert result["auc"] == 1.0
    assert result["mismatches"] == []
    rows[0]["score"] = 0.99
    result = audit.calibration(rows, cases)
    assert result["negative_agreement"] == 0.0
    assert result["auc"] == 0.0
    assert result["mismatches"][0]["id"] == "I1-1"


def test_run_cases_local(monkeypatch):
    monkeypatch.setattr(audit, "post", fake)
    result = audit.run_cases(ROOT, "private")
    assert len(result["rows"]) == 282
    assert result["calibration"]["atoms"] == 141
    assert result["input_tokens"] == 7600
    with pytest.raises(audit.Stop):
        audit.run_cases(ROOT, "")
