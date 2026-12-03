"""Unit tests for scripts/select_test_shard.py."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from scripts.select_test_shard import (
    HEAVY_TEST_MODULES,
    assign_test_shards,
    collect_test_files,
    select_test_shard,
)
from tests.suite_collection_support import _AST_SCAN_TEST_MODULES

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "select_test_shard.py"
QUINT_EXCLUDES = (
    "tests/test_quint_dependency_replay.py",
    "tests/test_quint_scenario_cache.py",
)


def _all_repo_test_files() -> set[str]:
    return {
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "tests").rglob("test_*.py")
        if path.is_file()
    }


def test_shards_cover_all_tests_without_overlap_on_real_repo() -> None:
    shards = [select_test_shard(ROOT, index, 3, QUINT_EXCLUDES) for index in (1, 2, 3)]
    expected = _all_repo_test_files() - set(QUINT_EXCLUDES)
    assert set().union(*(set(shard) for shard in shards)) == expected
    for left in range(3):
        for right in range(left + 1, 3):
            assert not set(shards[left]) & set(shards[right])
    for shard in shards:
        assert list(shard) == sorted(shard)


def test_collect_test_files_matches_rglob_and_applies_excludes(tmp_path: Path) -> None:
    tests_dir = tmp_path / "tests"
    (tests_dir / "e2e").mkdir(parents=True)
    for rel in ("test_a.py", "test_b.py", "e2e/test_c.py", "helper.py"):
        (tests_dir / rel).write_text("", encoding="utf-8")
    collected = collect_test_files(tmp_path, ("./tests/test_b.py",))
    assert collected == ("tests/e2e/test_c.py", "tests/test_a.py")


def test_ast_scan_modules_group_into_shard_one_and_heavy_tests_spread() -> None:
    shards = [select_test_shard(ROOT, index, 3, QUINT_EXCLUDES) for index in (1, 2, 3)]
    ast_existing = {m for m in _AST_SCAN_TEST_MODULES if m in _all_repo_test_files()}
    assert ast_existing
    assert ast_existing <= set(shards[0])
    heavy_existing = {m for m in HEAVY_TEST_MODULES if m in _all_repo_test_files()}
    assert heavy_existing
    heavy_shards = {
        index + 1 for index, shard in enumerate(shards) if heavy_existing & set(shard)
    }
    assert heavy_shards == {1, 2, 3}


def test_excluded_quint_tests_appear_in_no_shard() -> None:
    for index in (1, 2, 3):
        shard = select_test_shard(ROOT, index, 3, QUINT_EXCLUDES)
        for excluded in QUINT_EXCLUDES:
            assert excluded not in shard


def test_assign_test_shards_is_deterministic_and_balanced() -> None:
    files = tuple(sorted(_all_repo_test_files()))
    first = assign_test_shards(files, 3)
    second = assign_test_shards(files, 3)
    assert first == second
    sizes = [len(shard) for shard in first]
    assert max(sizes) - min(sizes) <= len(_AST_SCAN_TEST_MODULES)


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def test_cli_rejects_out_of_range_shard_arguments() -> None:
    for args in (
        ("--shard-index", "0", "--shard-count", "3"),
        ("--shard-index", "4", "--shard-count", "3"),
        ("--shard-index", "1", "--shard-count", "0"),
    ):
        result = _run_cli(*args)
        assert result.returncode == 2, args
        assert result.stderr.strip(), args


def test_cli_json_output_is_deterministic() -> None:
    args = (
        "--shard-index",
        "1",
        "--shard-count",
        "3",
        "--exclude",
        QUINT_EXCLUDES[0],
        "--exclude",
        QUINT_EXCLUDES[1],
        "--json",
    )
    first = _run_cli(*args)
    second = _run_cli(*args)
    assert first.returncode == 0
    assert first.stdout == second.stdout
    payload = json.loads(first.stdout)
    assert payload["shard_index"] == 1
    assert payload["shard_count"] == 3
    assert payload["excluded"] == sorted(QUINT_EXCLUDES)
    assert payload["tests"] == list(select_test_shard(ROOT, 1, 3, QUINT_EXCLUDES))


def test_collect_test_files_excludes_directory_prefix(tmp_path: Path) -> None:
    tests_dir = tmp_path / "tests"
    (tests_dir / "e2e").mkdir(parents=True)
    (tests_dir / "e2e_extra").mkdir(parents=True)
    for rel in ("test_a.py", "e2e/test_b.py", "e2e/test_c.py", "e2e_extra/test_d.py"):
        (tests_dir / rel).write_text("", encoding="utf-8")
    collected = collect_test_files(tmp_path, ("tests/e2e",))
    assert collected == ("tests/e2e_extra/test_d.py", "tests/test_a.py")
