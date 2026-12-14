#!/usr/bin/env python3
"""Measure DAG operations on deterministic in-memory task shapes.

The benchmark uses only the standard library, does not access GitHub or Git,
and emits one JSON object per case/operation pair. Timing is informational;
callers must not use wall-clock thresholds as a CI assertion.
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
import tracemalloc
from collections.abc import Callable
from typing import TypeVar

from orchestune.dag.contracts import find_unowned_shared_contract_hotspots
from orchestune.dag.graph import (
    build_dag,
    recompute_dag_for_footprint_change,
)
from orchestune.dag.models import SubTask
from orchestune.dag.similarity import build_similarity_conflicts

T = TypeVar("T")
Operation = Callable[[], int]
OPERATIONS = (
    "build_dag",
    "conflict_search",
    "similarity",
    "contract_warnings",
    "footprint_recompute",
)


def _task(index: int, *, shape: str) -> SubTask:
    task_id = f"t{index:04d}"
    if shape == "sparse":
        footprint = (f"src/{task_id}.py",)
        depends_on: tuple[str, ...] = ()
    elif shape == "dense":
        footprint = ("src/shared.py",)
        depends_on = ()
    elif shape == "chain":
        footprint = (f"src/{task_id}.py",)
        depends_on = (f"t{index - 1:04d}",) if index else ()
    elif shape == "diamond":
        footprint = (f"src/{task_id}.py",)
        if index % 4 == 0:
            depends_on = ()
        elif index % 4 == 1:
            depends_on = (f"t{index - 1:04d}",)
        elif index % 4 == 2:
            depends_on = (f"t{index - 2:04d}",)
        else:
            depends_on = (f"t{index - 1:04d}", f"t{index - 2:04d}")
    elif shape == "worktree":
        footprint = (f"worktrees/worker-{index % 4}/src/{task_id}.py",)
        depends_on = ()
    else:  # pragma: no cover - internal call contract
        raise ValueError(f"unknown benchmark shape: {shape}")
    return SubTask(
        id=task_id,
        description=f"Benchmark task {index}",
        footprint=footprint,
        symbols=(),
        depends_on=depends_on,
        risk=False,
        risk_reasons=(),
    )


def make_cases(size: int) -> dict[str, list[SubTask]]:
    """Build sparse, dense, chained, diamond, and worktree-like task lists."""
    if size < 1:
        raise ValueError("size must be positive")
    return {
        shape: [_task(index, shape=shape) for index in range(size)]
        for shape in ("sparse", "dense", "chain", "diamond", "worktree")
    }


def _operation(name: str, tasks: list[SubTask]) -> Operation:
    if name == "build_dag":

        def build_and_count_edges() -> int:
            dag = build_dag(tasks)
            return len(dag.edges) + len(dag.conflict_graph.edges)

        return build_and_count_edges
    if name == "similarity":
        return lambda: len(build_similarity_conflicts(tasks))

    dag = build_dag(tasks)
    if name == "conflict_search":
        graph = dag.conflict_graph
        return lambda: sum(
            graph.has_conflict(first.id, second.id)
            for index, first in enumerate(tasks)
            for second in tasks[index + 1 :]
        )
    if name == "contract_warnings":
        return lambda: len(
            find_unowned_shared_contract_hotspots(
                tasks, dag.edges, conflict_graph=dag.conflict_graph
            )
        )
    if name == "footprint_recompute":
        baseline = {task.id: task for task in tasks}
        changed = min(4, len(tasks))

        def recompute() -> int:
            return sum(
                len(
                    recompute_dag_for_footprint_change(
                        baseline,
                        tasks[index].id,
                        updated_footprint=(
                            *tasks[index].footprint,
                            f"src/changed/{tasks[index].id}.py",
                        ),
                    )[1]
                )
                for index in range(changed)
            )

        return recompute
    raise ValueError(f"unknown operation: {name}")


def measure(
    case: str, operation: str, tasks: list[SubTask], repeat: int
) -> dict[str, object]:
    """Warm up, time repeated calls, then measure peak memory separately."""
    if repeat < 1:
        raise ValueError("repeat must be positive")
    run = _operation(operation, tasks)
    result_count = run()
    timings: list[int] = []
    for _ in range(repeat):
        started = time.perf_counter_ns()
        result_count = run()
        timings.append(time.perf_counter_ns() - started)

    tracemalloc.start()
    try:
        result_count = run()
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return {
        "case": case,
        "operation": operation,
        "size": len(tasks),
        "repeat": repeat,
        "median_ns": int(statistics.median(timings)),
        "peak_bytes": peak_bytes,
        "result_count": result_count,
    }


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return parsed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=_positive_int, default=64)
    parser.add_argument("--repeat", type=_positive_int, default=5)
    args = parser.parse_args()
    for case, tasks in make_cases(args.size).items():
        for operation in OPERATIONS:
            print(json.dumps(measure(case, operation, tasks, args.repeat)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
