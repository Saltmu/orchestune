"""Tests for scripts/unique_kill.py (#2395)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from mutmut.mutation.data import SourceFileMutationData

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "unique_kill.py"


def _load_unique_kill() -> Any:
    spec = importlib.util.spec_from_file_location("unique_kill_script", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["unique_kill_script"] = mod
    spec.loader.exec_module(mod)
    return mod


uk = _load_unique_kill()


def test_compute_judgments_abcd_fixture_and_empty_sets() -> None:
    covering = [
        "tests/t.py::test_a",
        "tests/t.py::test_b",
        "tests/t.py::test_c",
        "tests/t.py::test_d1",
        "tests/t.py::test_d2",
    ]
    kills = {
        "m1": ["tests/t.py::test_a", "tests/t.py::test_b"],
        "m2": [
            "tests/t.py::test_a",
            "tests/t.py::test_b",
            "tests/t.py::test_c",
        ],
        "m3": ["tests/t.py::test_c"],
    }
    judgments = uk.compute_judgments(covering, kills)

    assert judgments.total_kill_zero == (
        "tests/t.py::test_d1",
        "tests/t.py::test_d2",
    )
    assert len(judgments.identical_kill_clusters) == 1
    cluster = judgments.identical_kill_clusters[0]
    assert cluster.tests == ("tests/t.py::test_a", "tests/t.py::test_b")
    assert cluster.mutant_ids == ("m1", "m2")
    assert cluster.kill_count == 2
    assert judgments.top_unique == (
        {
            "node_id": "tests/t.py::test_c",
            "unique_kill": 1,
            "total_kill": 2,
        },
    )
    # A, B, D1, D2 all have unique_kill == 0 (includes total=0).
    assert judgments.zero_unique_count == 4


def test_top_unique_orders_by_desc_count_then_node_id_and_caps_at_five() -> None:
    covering = [f"tests/t.py::test_{ch}" for ch in "gfedcba"]
    kills = {
        "m_a": ["tests/t.py::test_a"],
        "m_b": ["tests/t.py::test_b"],
        "m_c1": ["tests/t.py::test_c"],
        "m_c2": ["tests/t.py::test_c"],
        "m_d": ["tests/t.py::test_d"],
        "m_e": ["tests/t.py::test_e"],
        "m_f": ["tests/t.py::test_f"],
    }
    judgments = uk.compute_judgments(covering, kills)
    assert [row["node_id"] for row in judgments.top_unique] == [
        "tests/t.py::test_c",
        "tests/t.py::test_a",
        "tests/t.py::test_b",
        "tests/t.py::test_d",
        "tests/t.py::test_e",
    ]
    assert judgments.zero_unique_count == 1


def _write_meta_with_mutmut(
    mutants_dir: Path, source_rel: str, exit_codes: dict[str, int | None]
) -> None:
    meta_path = mutants_dir / f"{source_rel}.meta"
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    # Build via the locked mutmut SourceFileMutationData schema.
    data = SourceFileMutationData(path=source_rel)
    data.meta_path = meta_path
    data.exit_code_by_key = exit_codes
    data.save()


def test_read_module_cache_uses_locked_mutmut_format(tmp_path: Path) -> None:
    mutants_dir = tmp_path / "mutants"
    mutants_dir.mkdir()
    stats = {
        "tests_by_mangled_function_name": {
            "pkg.alpha.x_decide": [
                "tests/test_alpha.py::test_case[ok]",
                "tests/test_alpha.py::test_case[ng]",
                "tests/test_alpha.py::test_prose",
            ],
            "pkg.other.x_helper": ["tests/test_other.py::test_other"],
        },
        "duration_by_test": {},
        "stats_time": 0.1,
    }
    (mutants_dir / "mutmut-stats.json").write_text(json.dumps(stats), encoding="utf-8")
    _write_meta_with_mutmut(
        mutants_dir,
        "pkg/alpha.py",
        {
            "pkg.alpha.x_decide__mutmut_2": 1,
            "pkg.alpha.x_decide__mutmut_1": 3,
            "pkg.alpha.x_decide__mutmut_3": 0,
            "pkg.alpha.x_decide__mutmut_4": 36,
            "pkg.alpha.x_decide__mutmut_5": None,
        },
    )
    tests_map = uk.load_stats_tests_map(mutants_dir)
    target = uk.ModuleTarget(
        name="alpha", dotted_name="pkg.alpha", source_path="pkg/alpha.py"
    )
    cache = uk.read_module_cache(mutants_dir, target, tests_map)
    assert cache.killed_mutants == (
        "pkg.alpha.x_decide__mutmut_1",
        "pkg.alpha.x_decide__mutmut_2",
    )
    assert cache.covering_tests == (
        "tests/test_alpha.py::test_case[ng]",
        "tests/test_alpha.py::test_case[ok]",
        "tests/test_alpha.py::test_prose",
    )
    assert cache.excluded_by_reason == {
        "not checked": 1,
        "survived": 1,
        "timeout": 1,
    }


def _create_toy_mutmut_project(tmp_path: Path) -> Path:
    import shutil

    from mutmut.mutation.file_mutation import mutate_file_contents

    alpha_src = "def decide(x: int) -> bool:\n    return x > 0\n"
    nodata_src = "def label() -> str:\n    return 'fixed'\n"
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pkg" / "alpha.py").write_text(alpha_src, encoding="utf-8")
    (tmp_path / "pkg" / "nodata.py").write_text(nodata_src, encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_alpha.py").write_text(
        "import pytest\n"
        "from pkg.alpha import decide\n\n"
        "@pytest.mark.parametrize('val', [pytest.param(1, id='first'), pytest.param(1, id='second')])\n"
        "def test_positive(val: int) -> None:\n"
        "    assert decide(val) is True\n\n"
        "def test_zero_kill() -> None:\n"
        "    assert isinstance(decide(1), bool)\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_nodata.py").write_text(
        "from pkg.nodata import label\n\n"
        "def test_label() -> None:\n"
        "    assert isinstance(label(), str)\n",
        encoding="utf-8",
    )
    pyproject = (
        "[tool.mutmut]\n"
        'source_paths = ["pkg"]\n'
        'only_mutate = ["pkg/alpha.py", "pkg/nodata.py"]\n'
        'also_copy = ["pyproject.toml", "tests"]\n'
        'pytest_add_cli_args = ["-o", "addopts=", "-p", "no:cacheprovider"]\n'
        'pytest_add_cli_args_test_selection = ["tests/test_alpha.py", "tests/test_nodata.py"]\n'
        "mutate_only_covered_lines = true\n"
        "timeout_constant = 15.0\n"
    )
    (tmp_path / "pyproject.toml").write_text(pyproject, encoding="utf-8")

    mutants_dir = tmp_path / "mutants"
    (mutants_dir / "pkg").mkdir(parents=True)
    (mutants_dir / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    shutil.copytree(tmp_path / "tests", mutants_dir / "tests")
    (mutants_dir / "pyproject.toml").write_text(pyproject, encoding="utf-8")

    alpha_mut = mutate_file_contents("pkg/alpha.py", alpha_src)
    nodata_mut = mutate_file_contents("pkg/nodata.py", nodata_src)
    (mutants_dir / "pkg" / "alpha.py").write_text(alpha_mut.code, encoding="utf-8")
    (mutants_dir / "pkg" / "nodata.py").write_text(nodata_mut.code, encoding="utf-8")
    (mutants_dir / "pkg" / "alpha.py.meta").write_text(
        json.dumps(
            {
                "exit_code_by_key": {
                    "pkg.alpha.x_decide__mutmut_1": 0,
                    "pkg.alpha.x_decide__mutmut_2": 1,
                }
            }
        ),
        encoding="utf-8",
    )
    (mutants_dir / "pkg" / "nodata.py.meta").write_text(
        json.dumps(
            {
                "exit_code_by_key": {
                    f"pkg.nodata.{name}": 0 for name in nodata_mut.mutant_names
                }
            }
        ),
        encoding="utf-8",
    )
    (mutants_dir / "mutmut-stats.json").write_text(
        json.dumps(
            {
                "tests_by_mangled_function_name": {
                    "pkg.alpha.x_decide": [
                        "tests/test_alpha.py::test_positive[first]",
                        "tests/test_alpha.py::test_positive[second]",
                        "tests/test_alpha.py::test_zero_kill",
                    ],
                    "pkg.nodata.x_label": ["tests/test_nodata.py::test_label"],
                }
            }
        ),
        encoding="utf-8",
    )
    return tmp_path


@pytest.mark.integration
def test_end_to_end_real_mutmut_cache_and_single_module_cli(tmp_path: Path) -> None:
    proj = _create_toy_mutmut_project(tmp_path)
    out_dir = proj / "mutants" / "unique-kill"
    summary_file = proj / "step-summary.md"

    rc = uk.main(
        [
            "--project-root",
            str(proj),
            "--output-dir",
            str(out_dir),
            "--summary-file",
            str(summary_file),
            "--target-sha",
            "deadbeef",
        ]
    )
    assert rc == 0

    payload_a = json.loads((out_dir / "unique-kill.json").read_text(encoding="utf-8"))
    md_a = (out_dir / "unique-kill.md").read_text(encoding="utf-8")
    assert payload_a["target_sha"] == "deadbeef"
    assert [m["module"] for m in payload_a["modules"]] == ["alpha", "nodata"]

    alpha = payload_a["modules"][0]
    assert alpha["status"] == "complete", alpha
    assert alpha["measured_count"] == alpha["target_count"] > 0
    assert alpha["total_kill_zero"] == ["tests/test_alpha.py::test_zero_kill"]
    assert any(
        c["tests"]
        == [
            "tests/test_alpha.py::test_positive[first]",
            "tests/test_alpha.py::test_positive[second]",
        ]
        for c in alpha["identical_kill_clusters"]
    )
    assert "unique-kill-report" in summary_file.read_text(encoding="utf-8")
    assert "## alpha (`complete`)" in md_a

    nodata = payload_a["modules"][1]
    assert nodata["status"] == "no_data"
    assert nodata["total_kill_zero"] is None
    assert nodata["identical_kill_clusters"] is None
    assert nodata["top_unique"] is None

    # Determinism check and single-module selection.
    single_out = proj / "single-out"
    assert (
        uk.main(
            [
                "--project-root",
                str(proj),
                "--module",
                "alpha",
                "--output-dir",
                str(single_out),
                "--target-sha",
                "deadbeef",
            ]
        )
        == 0
    )
    single_payload = json.loads(
        (single_out / "unique-kill.json").read_text(encoding="utf-8")
    )
    assert len(single_payload["modules"]) == 1
    assert single_payload["modules"][0]["tests"] == alpha["tests"]


def test_error_partial_and_completed_sibling_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[tool.mutmut]\n"
        'only_mutate = ["pkg/good.py", "pkg/bad_base.py", "pkg/non_repro.py", "pkg/timed_out.py"]\n',
        encoding="utf-8",
    )
    mutants_dir = tmp_path / "mutants"
    mutants_dir.mkdir()
    stats = {
        "tests_by_mangled_function_name": {
            "pkg.good.x_fn": ["tests/t.py::test_g"],
            "pkg.bad_base.x_fn": ["tests/t.py::test_b"],
            "pkg.non_repro.x_fn": ["tests/t.py::test_n"],
            "pkg.timed_out.x_fn": ["tests/t.py::test_to"],
        }
    }
    (mutants_dir / "mutmut-stats.json").write_text(json.dumps(stats), encoding="utf-8")
    for mod in ("good", "bad_base", "non_repro", "timed_out"):
        _write_meta_with_mutmut(
            mutants_dir, f"pkg/{mod}.py", {f"pkg.{mod}.x_fn__mutmut_1": 1}
        )

    def _fake_exec(**kwargs: Any) -> Any:
        mutant_id: str = kwargs["mutant_id"]
        node_ids = tuple(kwargs["node_ids"])
        if mutant_id == "":
            if node_ids == ("tests/t.py::test_b",):
                return uk.RunOutcome(ok=True, exit_code=1, call_failed=node_ids)
            return uk.RunOutcome(ok=True, exit_code=0, call_passed=node_ids)
        if mutant_id == "pkg.good.x_fn__mutmut_1":
            return uk.RunOutcome(ok=True, exit_code=1, call_failed=node_ids)
        if mutant_id == "pkg.non_repro.x_fn__mutmut_1":
            return uk.RunOutcome(ok=True, exit_code=0, call_passed=node_ids)
        return uk.RunOutcome(ok=False, reason="timeout", detail="Stopped after 1.0s")

    monkeypatch.setattr(uk, "execute_pytest_isolated", _fake_exec)
    out_dir = tmp_path / "out"
    payload = uk.run_analysis(
        uk.RunSettings(
            project_root=tmp_path,
            mutants_dir=mutants_dir,
            output_dir=out_dir,
            budget_seconds=60.0,
            per_mutant_timeout=5.0,
            workers=1,
            target_sha="abc123",
        )
    )
    by_name = {m["module"]: m for m in payload["modules"]}
    assert by_name["good"]["status"] == "complete"
    assert by_name["good"]["zero_unique_count"] == 0
    assert by_name["bad_base"]["status"] == "error"
    assert by_name["bad_base"]["total_kill_zero"] is None
    assert by_name["non_repro"]["status"] == "partial"
    assert by_name["non_repro"]["undetermined"][0]["reason"] == "killed_not_reproduced"
    assert by_name["non_repro"]["identical_kill_clusters"] is None
    assert by_name["timed_out"]["status"] == "partial"
    assert by_name["timed_out"]["undetermined"][0]["reason"] == "timeout"
    assert by_name["timed_out"]["top_unique"] is None


def test_missing_stats_cache_records_error_instead_of_empty_ok(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.mutmut]\nonly_mutate = ["pkg/alpha.py"]\n',
        encoding="utf-8",
    )
    out_dir = tmp_path / "out"
    assert (
        uk.main(
            [
                "--project-root",
                str(tmp_path),
                "--output-dir",
                str(out_dir),
                "--target-sha",
                "abc123",
            ]
        )
        == 0
    )
    payload = json.loads((out_dir / "unique-kill.json").read_text(encoding="utf-8"))
    mod = payload["modules"][0]
    assert mod["status"] == "error"
    assert "mutmut-stats.json" in mod["error_reason"]
    assert mod["total_kill_zero"] is None


def test_budget_exhaustion_marks_unmeasured_as_partial_without_judgments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.mutmut]\nonly_mutate = ["pkg/alpha.py"]\n',
        encoding="utf-8",
    )
    mutants_dir = tmp_path / "mutants"
    mutants_dir.mkdir()
    (mutants_dir / "mutmut-stats.json").write_text(
        json.dumps(
            {
                "tests_by_mangled_function_name": {
                    "pkg.alpha.x_fn": ["tests/t.py::test_a"]
                }
            }
        ),
        encoding="utf-8",
    )
    _write_meta_with_mutmut(
        mutants_dir,
        "pkg/alpha.py",
        {
            "pkg.alpha.x_fn__mutmut_1": 1,
            "pkg.alpha.x_fn__mutmut_2": 1,
        },
    )

    def _fake_exec(**kwargs: Any) -> Any:
        if kwargs["mutant_id"] == "":
            return uk.RunOutcome(
                ok=True, exit_code=0, call_passed=tuple(kwargs["node_ids"])
            )
        return uk.RunOutcome(
            ok=False, reason="budget_exceeded", detail="Deadline reached"
        )

    monkeypatch.setattr(uk, "execute_pytest_isolated", _fake_exec)
    payload = uk.run_analysis(
        uk.RunSettings(
            project_root=tmp_path,
            mutants_dir=mutants_dir,
            output_dir=tmp_path / "out",
            budget_seconds=0.0,
            per_mutant_timeout=5.0,
            workers=2,
            target_sha="abc123",
        )
    )
    mod = payload["modules"][0]
    assert mod["status"] == "partial"
    assert [u["reason"] for u in mod["undetermined"]] == [
        "budget_exceeded",
        "budget_exceeded",
    ]
    assert mod["total_kill_zero"] is None
    assert mod["identical_kill_clusters"] is None
    assert mod["top_unique"] is None
