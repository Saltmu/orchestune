#!/usr/bin/env python3
"""Deterministic change-impacted test selector and Quint trigger detector."""

from __future__ import annotations

import argparse
import ast
import fnmatch
import hashlib
import json
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tests.suite_collection_support import _AST_SCAN_TEST_MODULES  # noqa: E402

CONTRACT_CORE_TESTS: tuple[str, ...] = tuple(
    sorted(
        {
            *_AST_SCAN_TEST_MODULES,
            "tests/test_docs_spec_sync.py",
            "tests/test_ci_workflow.py",
            "tests/test_complete_ci_evidence.py",
        }
    )
)

FULL_FALLBACK_FILES: frozenset[str] = frozenset(
    {
        "pyproject.toml",
        "uv.lock",
        "tests/conftest.py",
        "tests/suite_collection_support.py",
        "scripts/local-ci.sh",
        "scripts/local-ci.ps1",
        ".github/workflows/ci.yml",
        "scripts/select_impacted_tests.py",
    }
)

QUINT_DEPENDENCY_TESTS: tuple[str, ...] = (
    "tests/test_quint_dependency_replay.py",
    "tests/test_dependency_liveness_stateful.py",
    "tests/test_status_reconciliation_stateful.py",
    "tests/test_status_events_stateful.py",
    "tests/test_status_machine_stateful.py",
)

QUINT_DISPATCH_LOOP_TESTS: tuple[str, ...] = (
    "tests/test_quint_dispatch_loop_replay.py",
)

QUINT_INTEGRATOR_TESTS: tuple[str, ...] = (
    "tests/test_quint_integrator_attempt_replay.py",
    "tests/test_quint_workflow_liveness_replay.py",
)

QUINT_DISPATCH_GC_TESTS: tuple[str, ...] = ("tests/test_quint_dispatch_gc_replay.py",)

QUINT_REQUIRED_TESTS: tuple[str, ...] = (
    "tests/test_quint_dependency_replay.py",
    "tests/test_quint_dispatch_loop_replay.py",
    "tests/test_quint_integrator_attempt_replay.py",
    "tests/test_quint_workflow_liveness_replay.py",
    "tests/test_quint_dispatch_gc_replay.py",
    "tests/test_dependency_liveness_stateful.py",
    "tests/test_status_reconciliation_stateful.py",
    "tests/test_status_events_stateful.py",
    "tests/test_status_machine_stateful.py",
)

# Evaluated in order per changed file; place specific file/subdir rules before broader prefixes.
QUINT_DOMAIN_RULES: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (
        (
            "orchestune/claim/",
            "orchestune/complete/",
            "specs/quint/workflow_liveness.qnt",
            "tests/quint_workflow_liveness_replay.py",
        ),
        ("tests/test_quint_workflow_liveness_replay.py",),
    ),
    (
        ("specs/quint/integrator_attempt.qnt", "orchestune/integrator/"),
        QUINT_INTEGRATOR_TESTS,
    ),
    (
        ("specs/quint/dispatch_loop.qnt", "orchestune/dispatch/loop.py"),
        QUINT_DISPATCH_LOOP_TESTS,
    ),
    (
        (
            "specs/quint/dependency_liveness.qnt",
            "tests/fixtures/quint/",
            "orchestune/dag/",
            "orchestune/dependencies/",
            "orchestune/ledger/",
        ),
        QUINT_DEPENDENCY_TESTS,
    ),
    (
        (
            "specs/quint/dispatch_gc.qnt",
            "orchestune/dispatch/gc/",
            "orchestune/dispatch/cycle/cache.py",
            "orchestune/dispatch/locks.py",
        ),
        QUINT_DISPATCH_GC_TESTS,
    ),
    (("orchestune/dispatch/",), QUINT_REQUIRED_TESTS),
    (("specs/",), QUINT_REQUIRED_TESTS),
)

QUINT_TRIGGER_PREFIXES: tuple[str, ...] = (
    "orchestune/claim/",
    "orchestune/complete/",
    "tests/quint_workflow_liveness_replay.py",
    "specs/",
    "orchestune/dag/",
    "orchestune/dependencies/",
    "orchestune/dispatch/",
    "orchestune/integrator/",
    "orchestune/ledger/",
)

QUINT_TRIGGER_EXACT: frozenset[str] = frozenset(
    {
        "scripts/quint-check.sh",
        "scripts/quint-check.ps1",
        "package.json",
        "package-lock.json",
    }
)

QUINT_TRIGGER_TEST_GLOBS: tuple[str, ...] = (
    "tests/test_quint*.py",
    "tests/*stateful*.py",
)

SCRIPT_SKILL_TEST_GLOB_MAP: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        ".github/workflows/ci.yml",
        ("tests/test_ci_workflow.py", "tests/test_select_test_shard.py"),
    ),
    (
        "scripts/local-ci.",
        (
            "tests/test_ci_workflow.py",
            "tests/test_local_ci_env_isolation.py",
            "tests/test_complete_ci_evidence.py",
        ),
    ),
    (
        "scripts/select_impacted_tests.py",
        ("tests/test_select_impacted_tests.py", "tests/test_ci_workflow.py"),
    ),
    (
        "scripts/select_test_shard.py",
        ("tests/test_select_test_shard.py", "tests/test_ci_workflow.py"),
    ),
    (
        "tests/suite_collection_support.py",
        ("tests/test_suite_markers.py", "tests/test_select_test_shard.py"),
    ),
    (
        "orchestune.toml.example",
        ("tests/test_setup_vm_env.py", "tests/test_config_document.py"),
    ),
    ("scripts/detect_bloat.py", ("tests/test_detect_bloat*.py",)),
    ("scripts/ci_baseline.py", ("tests/test_ci_baseline.py",)),
    ("scripts/setup-git-hooks.", ("tests/test_setup_git_hooks.py",)),
    ("scripts/jev_", ("tests/test_jev_*.py",)),
    ("scripts/review_", ("tests/test_review_*.py",)),
    (
        "scripts/wait_for_review.py",
        ("tests/test_wait_for_review*.py", "tests/test_review_*.py"),
    ),
    ("scripts/muse_bridge.py", ("tests/test_muse_bridge*.py",)),
    ("scripts/planning_history_poc.py", ("tests/test_planning_history*.py",)),
    ("orchestune/workflow/stages.toml", ("tests/test_workflow*.py",)),
    ("tests/fixtures/ledger_state/", ("tests/test_ledger_state_compatibility.py",)),
    ("tests/fixtures/active_worktree_compat/", ("tests/test_*worktree*compat*.py",)),
    ("tests/fixtures/quint/", ("tests/test_quint*.py",)),
    (
        "tests/fixtures/planning_history_poc_cases.json",
        ("tests/test_planning_history*.py",),
    ),
    (
        "skills/",
        (
            "tests/test_skill*.py",
            "tests/test_workflow*.py",
            "tests/test_wheel_skills_packaging.py",
        ),
    ),
)


@dataclass(frozen=True)
class SelectionResult:
    base_sha: str
    changed_files: tuple[str, ...]
    changed_files_digest: str
    fallback_to_full: bool
    fallback_reasons: tuple[str, ...]
    quint_required: bool
    contract_tests: tuple[str, ...]
    selected_tests: tuple[str, ...]
    all_tests: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "base_sha": self.base_sha,
            "changed_files": list(self.changed_files),
            "changed_files_digest": self.changed_files_digest,
            "fallback_to_full": self.fallback_to_full,
            "fallback_reasons": list(self.fallback_reasons),
            "quint_required": self.quint_required,
            "contract_tests": list(self.contract_tests),
            "selected_tests": list(self.selected_tests),
            "all_tests": list(self.all_tests),
        }


def _normalize_rel_path(raw: str) -> str:
    path = raw.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


def collect_changed_files(
    worktree_root: Path, base_sha: str
) -> tuple[tuple[str, ...], str | None]:
    """Collect union of committed diff, unstaged, staged, and untracked files."""
    commands = (
        ["git", "diff", "--name-only", f"{base_sha}...HEAD"],
        ["git", "diff", "--name-only"],
        ["git", "diff", "--cached", "--name-only"],
        ["git", "ls-files", "--others", "--exclude-standard"],
    )
    collected: set[str] = set()
    for cmd in commands:
        try:
            proc = subprocess.run(
                cmd,
                cwd=worktree_root,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
        except OSError as exc:
            return (), f"git command failed ({' '.join(cmd)}): {exc}"
        if proc.returncode != 0:
            detail = proc.stderr.strip() or f"exit {proc.returncode}"
            return (), f"git command failed ({' '.join(cmd)}): {detail}"
        for line in proc.stdout.splitlines():
            normalized = _normalize_rel_path(line)
            if normalized:
                collected.add(normalized)
    return tuple(sorted(collected)), None


def compute_changed_files_digest(changed_files: Sequence[str]) -> str:
    """Compute deterministic SHA-256 digest for the changed file set."""
    payload = "\n".join(sorted(set(changed_files))).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _path_to_module(rel_path: str) -> str:
    stripped = rel_path.removesuffix(".py")
    parts = stripped.split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _resolve_import_from(
    node: ast.ImportFrom, current_module: str, is_package: bool
) -> list[str]:
    if node.level == 0:
        base = node.module or ""
    else:
        parts = current_module.split(".")
        pkg_parts = parts if is_package else parts[:-1]
        up = node.level - 1
        if up > len(pkg_parts):
            return []
        base_parts = pkg_parts[: len(pkg_parts) - up]
        if node.module:
            base_parts = [*base_parts, node.module]
        base = ".".join(base_parts)
    if not base:
        return []
    targets = [base]
    for alias in node.names:
        if alias.name != "*":
            targets.append(f"{base}.{alias.name}")
    return targets


def _parse_python_imports(py_path: Path, current_module: str) -> frozenset[str]:
    """Parse module imports from a Python file using AST."""
    try:
        source = py_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py_path))
    except (SyntaxError, OSError, UnicodeDecodeError):
        return frozenset()

    is_package = py_path.name == "__init__.py"
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            imports.update(_resolve_import_from(node, current_module, is_package))
        elif isinstance(node, ast.Call):
            func = node.func
            is_import_mod = (
                isinstance(func, ast.Name) and func.id == "import_module"
            ) or (isinstance(func, ast.Attribute) and func.attr == "import_module")
            if (
                is_import_mod
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and node.args[0].value.strip()
            ):
                imports.add(node.args[0].value.strip())
    return frozenset(imports)


def _scan_dir_imports(
    base_dir: Path, worktree_root: Path, pattern: str
) -> dict[str, set[str]]:
    graph: dict[str, set[str]] = {}
    if not base_dir.is_dir():
        return graph
    for py_path in sorted(base_dir.rglob(pattern)):
        rel = py_path.relative_to(worktree_root).as_posix()
        mod = _path_to_module(rel)
        for imported in _parse_python_imports(py_path, mod):
            graph.setdefault(imported, set()).add(rel)
    return graph


def _build_reverse_import_graph(
    worktree_root: Path, *, scan_orchestune: bool = True
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Build 1-hop reverse dependency graph and module-to-tests map."""
    reverse_graph: dict[str, set[str]] = {}
    roots = (
        (worktree_root / "orchestune", worktree_root / "tests")
        if scan_orchestune
        else (worktree_root / "tests",)
    )
    for py_root in roots:
        if not py_root.is_dir():
            continue
        for py_path in sorted(py_root.rglob("*.py")):
            rel = py_path.relative_to(worktree_root).as_posix()
            mod = _path_to_module(rel)
            for imported in _parse_python_imports(py_path, mod):
                reverse_graph.setdefault(imported, set()).add(mod)

    test_graph = _scan_dir_imports(worktree_root / "tests", worktree_root, "test_*.py")
    return reverse_graph, test_graph


def _expand_impacted_modules(
    changed_files: Sequence[str], reverse_graph: Mapping[str, set[str]]
) -> set[str]:
    """Map changed Python modules to direct and 1-hop reverse modules."""
    impacted: set[str] = set()
    for rel in changed_files:
        if not rel.endswith(".py"):
            continue
        if rel.startswith("orchestune/"):
            mod = _path_to_module(rel)
            impacted.add(mod)
            impacted.update(reverse_graph.get(mod, ()))
        elif rel.startswith("tests/"):
            mod = _path_to_module(rel)
            for candidate in (mod, mod.removeprefix("tests.")):
                impacted.add(candidate)
                impacted.update(reverse_graph.get(candidate, ()))
    expanded: set[str] = set()
    for mod in impacted:
        expanded.add(mod)
        if mod.startswith("tests."):
            expanded.add(mod.removeprefix("tests."))
    return expanded


def _matches_quint_trigger(rel: str, trigger: str) -> bool:
    return rel.startswith(trigger) if trigger.endswith("/") else rel == trigger


def _select_quint_tests(changed_files: Sequence[str]) -> tuple[bool, tuple[str, ...]]:
    """Return (quint_required, domain_selected_tests) for changed files."""
    triggered = False
    matched: set[str] = set()
    for rel in changed_files:
        if rel in QUINT_TRIGGER_EXACT:
            triggered = True
            matched.update(QUINT_REQUIRED_TESTS)
            continue
        if any(fnmatch.fnmatch(rel, pat) for pat in QUINT_TRIGGER_TEST_GLOBS):
            triggered = True
            continue
        for triggers, tests in QUINT_DOMAIN_RULES:
            if any(_matches_quint_trigger(rel, trig) for trig in triggers):
                triggered = True
                matched.update(tests)
                break
    return triggered, tuple(sorted(matched))


def _is_quint_triggered(changed_files: Sequence[str]) -> bool:
    """Return True if any changed file triggers Quint replay."""
    return _select_quint_tests(changed_files)[0]


def _collect_script_skill_tests(
    worktree_root: Path, changed_files: Sequence[str]
) -> set[str]:
    matched: set[str] = set()
    for rel in changed_files:
        patterns: list[str] = []
        for prefix, mapped in SCRIPT_SKILL_TEST_GLOB_MAP:
            if rel.startswith(prefix):
                patterns.extend(mapped)
        if rel.startswith("scripts/"):
            stem = Path(rel).stem.replace("-", "_")
            patterns.append(f"tests/test_{stem}*.py")
        for pat in patterns:
            for path in worktree_root.glob(pat):
                if path.is_file():
                    matched.add(path.relative_to(worktree_root).as_posix())
    return matched


def _conftest_plugin_files(worktree_root: Path) -> frozenset[str]:
    """Return repository-relative paths for modules listed in tests/conftest.py pytest_plugins."""
    conftest = worktree_root / "tests" / "conftest.py"
    if not conftest.is_file():
        return frozenset()
    try:
        tree = ast.parse(conftest.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return frozenset()
    plugins: set[str] = set()
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(
            isinstance(t, ast.Name) and t.id == "pytest_plugins" for t in node.targets
        ):
            continue
        if not isinstance(node.value, ast.List | ast.Tuple):
            continue
        for elt in node.value.elts:
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                rel = elt.value.replace(".", "/") + ".py"
                plugins.add(rel)
    return frozenset(plugins)


def _collect_fallback_reasons(
    worktree_root: Path, changed_files: Sequence[str], git_error: str | None
) -> tuple[str, ...]:
    reasons: list[str] = []
    if git_error is not None:
        reasons.append(f"git diff failed: {git_error}")
    plugin_files = _conftest_plugin_files(worktree_root)
    for rel in changed_files:
        if rel in FULL_FALLBACK_FILES or rel in plugin_files:
            reasons.append(f"fallback file modified: {rel}")
        elif (
            rel.startswith("tests/fixtures/")
            and not rel.endswith(".md")
            and not _collect_script_skill_tests(worktree_root, (rel,))
        ):
            reasons.append(f"unmapped test fixture modified: {rel}")
    return tuple(reasons)


def _needs_ast_scan(changed_files: Sequence[str]) -> tuple[bool, bool]:
    has_pkg = any(
        rel.startswith("orchestune/") and rel.endswith(".py") for rel in changed_files
    )
    has_tests = any(
        rel.startswith("tests/") and rel.endswith(".py") for rel in changed_files
    )
    return has_pkg or has_tests, has_pkg


def select_impacted_tests(worktree_root: Path, base_sha: str) -> SelectionResult:
    """Select deterministic impacted tests and Quint/full-fallback flags."""
    contract_tests = tuple(
        p for p in CONTRACT_CORE_TESTS if (worktree_root / p).is_file()
    )
    changed_files, git_error = collect_changed_files(worktree_root, base_sha)
    digest = compute_changed_files_digest(changed_files)
    fallback_reasons = _collect_fallback_reasons(
        worktree_root, changed_files, git_error
    )
    fallback_to_full = bool(fallback_reasons)
    quint_required, quint_tests = _select_quint_tests(changed_files)

    selected: set[str] = _collect_script_skill_tests(worktree_root, changed_files)
    needs_scan, scan_orchestune = _needs_ast_scan(changed_files)
    if needs_scan:
        reverse_graph, test_graph = _build_reverse_import_graph(
            worktree_root, scan_orchestune=scan_orchestune
        )
        for mod in _expand_impacted_modules(changed_files, reverse_graph):
            selected.update(test_graph.get(mod, ()))
    for rel in changed_files:
        if (
            rel.startswith("tests/")
            and Path(rel).name.startswith("test_")
            and rel.endswith(".py")
            and (worktree_root / rel).is_file()
        ):
            selected.add(rel)
    for q_test in quint_tests:
        if (worktree_root / q_test).is_file():
            selected.add(q_test)

    selected_tests = tuple(sorted(selected))
    all_tests = tuple(sorted(set(contract_tests) | selected))
    return SelectionResult(
        base_sha=base_sha,
        changed_files=changed_files,
        changed_files_digest=digest,
        fallback_to_full=fallback_to_full,
        fallback_reasons=fallback_reasons,
        quint_required=quint_required,
        contract_tests=contract_tests,
        selected_tests=selected_tests,
        all_tests=all_tests,
    )


def _all_repo_tests(worktree_root: Path) -> tuple[str, ...]:
    tests_dir = worktree_root / "tests"
    if not tests_dir.is_dir():
        return ()
    return tuple(
        sorted(
            p.relative_to(worktree_root).as_posix()
            for p in tests_dir.rglob("test_*.py")
            if p.is_file()
        )
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Select impacted tests from git diff and AST import graph."
    )
    parser.add_argument("--base-sha", required=True, help="Base git revision")
    parser.add_argument(
        "--worktree",
        type=Path,
        default=Path.cwd(),
        help="Target worktree root (default: cwd)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit full SelectionResult as deterministic JSON",
    )
    args = parser.parse_args(argv)
    result = select_impacted_tests(args.worktree, args.base_sha)
    if args.json:
        print(json.dumps(result.to_dict(), sort_keys=True))
    else:
        paths = (
            _all_repo_tests(args.worktree)
            if result.fallback_to_full
            else result.all_tests
        )
        for test_path in paths:
            print(test_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
