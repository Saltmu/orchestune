#!/usr/bin/env python3
"""Deterministic test-file sharding for parallel CI execution.

Splits the test suite into ``shard_count`` deterministic shards so the
Windows GitHub Actions job can run the suite in parallel. The AST-scan
modules stay together in shard 1 (one AST cache build), heavy modules are
spread round-robin, and the remaining files fill the least-full shard.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tests.suite_collection_support import _AST_SCAN_TEST_MODULES  # noqa: E402

HEAVY_TEST_MODULES: tuple[str, ...] = (
    "tests/e2e/test_local_trial.py",
    "tests/e2e/test_stale_read_gate.py",
    "tests/e2e/test_layer2_semantic_review_gate.py",
    "tests/test_closed_loop.py",
    "tests/test_read_snapshot_publish.py",
    "tests/test_setup_git_hooks.py",
    "tests/test_local_ci_env_isolation.py",
    "tests/test_dependency_liveness_stateful.py",
    "tests/test_status_reconciliation_stateful.py",
    "tests/test_status_events_stateful.py",
    "tests/test_status_machine_stateful.py",
    "tests/test_verification_contracts.py",
    "tests/test_git_cli.py",
    "tests/test_dispatch_gc_git_primitives.py",
    "tests/test_dispatch_worktree_claim.py",
    "tests/test_wheel_skills_packaging.py",
    "tests/test_workflow_readers.py",
)


def _normalize_rel_path(raw: str) -> str:
    path = raw.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path.strip("/")


def _is_excluded(rel: str, excluded: set[str]) -> bool:
    return rel in excluded or any(rel.startswith(f"{entry}/") for entry in excluded)


def _file_weight(module: str, worktree_root: Path | None) -> int:
    if worktree_root is None:
        return 1
    try:
        return max(1, (worktree_root / module).stat().st_size)
    except OSError:
        return 1


def collect_test_files(worktree_root: Path, excludes: Sequence[str]) -> tuple[str, ...]:
    """Collect all tests/**/test_*.py as sorted POSIX rel paths minus excludes."""
    tests_dir = worktree_root / "tests"
    if not tests_dir.is_dir():
        return ()
    excluded = {norm for entry in excludes if (norm := _normalize_rel_path(entry))}
    collected = []
    for path in tests_dir.rglob("test_*.py"):
        if not path.is_file():
            continue
        rel = path.relative_to(worktree_root).as_posix()
        if not _is_excluded(rel, excluded):
            collected.append(rel)
    return tuple(sorted(collected))


def assign_test_shards(
    test_files: Sequence[str],
    shard_count: int,
    worktree_root: Path | None = None,
) -> tuple[tuple[str, ...], ...]:
    """Assign test files to shards deterministically using LPT by file size."""
    available = set(test_files)
    shards: list[list[str]] = [[] for _ in range(shard_count)]
    weights: list[int] = [0] * shard_count
    ast_group = [m for m in _AST_SCAN_TEST_MODULES if m in available]
    shards[0].extend(ast_group)
    weights[0] += sum(_file_weight(m, worktree_root) for m in ast_group)
    assigned = set(ast_group)
    heavy = [m for m in HEAVY_TEST_MODULES if m in available and m not in assigned]
    for offset, module in enumerate(heavy):
        idx = offset % shard_count
        shards[idx].append(module)
        weights[idx] += _file_weight(module, worktree_root)
        assigned.add(module)
    remaining = sorted(
        (m for m in test_files if m not in assigned),
        key=lambda m: (-_file_weight(m, worktree_root), m),
    )
    for module in remaining:
        target = min(range(shard_count), key=lambda i: (weights[i], len(shards[i]), i))
        shards[target].append(module)
        weights[target] += _file_weight(module, worktree_root)
        assigned.add(module)
    return tuple(tuple(sorted(shard)) for shard in shards)


def select_test_shard(
    worktree_root: Path,
    shard_index: int,
    shard_count: int,
    excludes: Sequence[str],
) -> tuple[str, ...]:
    """Return the sorted test files for one 1-based shard."""
    test_files = collect_test_files(worktree_root, excludes)
    return assign_test_shards(test_files, shard_count, worktree_root=worktree_root)[
        shard_index - 1
    ]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Select one deterministic shard of the test suite."
    )
    parser.add_argument("--shard-index", type=int, required=True, help="1..N")
    parser.add_argument("--shard-count", type=int, required=True, help="N >= 1")
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="Repository-relative test path to exclude (repeatable)",
    )
    parser.add_argument(
        "--worktree",
        type=Path,
        default=Path.cwd(),
        help="Target worktree root (default: cwd)",
    )
    parser.add_argument(
        "--json", action="store_true", help="Emit the selection as JSON"
    )
    args = parser.parse_args(argv)
    if args.shard_count < 1 or not 1 <= args.shard_index <= args.shard_count:
        print(
            "error: require 1 <= --shard-index <= --shard-count "
            f"(got index={args.shard_index}, count={args.shard_count})",
            file=sys.stderr,
        )
        return 2
    excluded = sorted({_normalize_rel_path(entry) for entry in args.exclude})
    tests = select_test_shard(
        args.worktree, args.shard_index, args.shard_count, excluded
    )
    if args.json:
        payload = {
            "shard_index": args.shard_index,
            "shard_count": args.shard_count,
            "excluded": excluded,
            "tests": list(tests),
        }
        print(json.dumps(payload, sort_keys=True))
    else:
        for test_path in tests:
            print(test_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
