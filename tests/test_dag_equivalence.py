"""Independent semantic fixtures for DAG performance work (#2461)."""

import json
import subprocess
import sys

from orchestune.dag.graph import build_dag
from tests.dag_test_support import _subtask


def test_diamond_dag_has_fixed_edges_order_and_start_candidates():
    tasks = [
        _subtask("a", [], []),
        _subtask("b", [], [], depends_on=["a"]),
        _subtask("c", [], [], depends_on=["a"]),
        _subtask("d", [], [], depends_on=["b", "c"]),
    ]

    result = build_dag(tasks)

    assert {(edge.source, edge.target) for edge in result.edges} == {
        ("a", "b"),
        ("a", "c"),
        ("b", "d"),
        ("c", "d"),
    }
    assert result.topological_order == ["a", "b", "c", "d"]
    assert result.parallel_leaves == ["a"]


def test_same_file_conflict_is_separate_from_dependencies():
    result = build_dag(
        [
            _subtask("first", ["src/shared.py"], []),
            _subtask("second", ["src/shared.py"], []),
        ],
        threshold=0.5,
    )

    assert result.edges == []
    assert len(result.conflict_graph.edges) == 1
    conflict = result.conflict_graph.edges[0]
    assert (conflict.left, conflict.right) == ("first", "second")
    assert conflict.resources == ("src/shared.py",)
    assert result.parallel_leaves == ["first", "second"]


def test_benchmark_cases_and_measure_emit_stable_rows():
    from scripts.benchmark_dag import make_cases, measure

    cases = make_cases(8)

    assert set(cases) == {"sparse", "dense", "chain", "diamond", "worktree"}
    assert all(len(tasks) == 8 for tasks in cases.values())
    assert all(
        task.id == f"t{index:04d}"
        for tasks in cases.values()
        for index, task in enumerate(tasks)
    )
    diamond_edges = {
        (dependency, task.id)
        for task in make_cases(4)["diamond"]
        for dependency in task.depends_on
    }
    assert diamond_edges == {
        ("t0000", "t0001"),
        ("t0000", "t0002"),
        ("t0001", "t0003"),
        ("t0002", "t0003"),
    }
    row = measure("sparse", "build_dag", cases["sparse"], repeat=2)
    assert row["case"] == "sparse"
    assert row["operation"] == "build_dag"
    assert row["size"] == 8
    assert row["repeat"] == 2
    assert row["median_ns"] >= 0
    assert row["peak_bytes"] >= 0
    assert row["result_count"] == 0


def test_benchmark_cli_emits_json_lines():
    completed = subprocess.run(
        [sys.executable, "scripts/benchmark_dag.py", "--size", "8", "--repeat", "2"],
        check=True,
        capture_output=True,
        text=True,
    )
    rows = [json.loads(line) for line in completed.stdout.splitlines()]

    assert len(rows) == 25
    assert all(row["size"] == 8 and row["repeat"] == 2 for row in rows)
    assert all(row["median_ns"] >= 0 and row["peak_bytes"] >= 0 for row in rows)


def test_equal_conflicting_candidates_choose_smaller_issue_number():
    from orchestune.dag.models import ConflictEdge, ConflictGraph
    from orchestune.dispatch.scoring import select_tasks_with_decisions
    from orchestune.ledger.run_state import RunState
    from tests.dispatch_test_support import make_test_task

    first = make_test_task(
        issue_number=11,
        subtask_id="first",
        footprint=("src/shared.py",),
        created_at="2026-01-01T00:00:00+00:00",
    )
    second = make_test_task(
        issue_number=10,
        subtask_id="second",
        footprint=("src/shared.py",),
        created_at="2026-01-01T00:00:00+00:00",
    )
    conflicts = ConflictGraph(
        (
            ConflictEdge(
                "first", "second", reason="similarity", resources=("src/shared.py",)
            ),
        )
    )

    result = select_tasks_with_decisions(
        [first, second],
        RunState(),
        now=1_700_000_000.0,
        max_concurrent=1,
        max_launches_per_window=1,
        window_seconds=3600,
        conflict_graph=conflicts,
    )

    assert [task.issue_number for task in result.selected] == [10]
