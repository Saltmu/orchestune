#!/usr/bin/env python3
"""Report-only unique-kill and identical-kill cluster analysis (#2395)."""

from __future__ import annotations

import argparse
import concurrent.futures
import importlib.metadata
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mutmut.stats import status_by_exit_code
from mutmut.utils.format_utils import (
    get_module_from_key,
    get_mutant_name,
    mangled_name_from_mutant_name,
)

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from unique_kill_report import (  # noqa: E402
    ClusterEntry,
    ModuleJudgments,
    ModuleReport,
    TestMetric,
    UndeterminedEntry,
    build_report_payload,
    render_markdown,
    render_step_summary,
)

RUNNER_SNIPPET = r"""
import json, sys
from pathlib import Path
import pytest
from mutmut.mutation.trampoline import set_mutant_under_test

payload = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
mutants_root = str(Path(payload["mutants_dir"]).resolve())
project_root = str(Path(payload["project_root"]).resolve())
sys.path[:] = [
    p for p in sys.path
    if not p or str(Path(p).resolve()) != project_root
]
if mutants_root not in sys.path:
    sys.path.insert(0, mutants_root)
set_mutant_under_test(payload["mutant_id"])

class _Recorder:
    def __init__(self) -> None:
        self.collection_errors: list[str] = []
        self.setup_errors: list[str] = []
        self.teardown_errors: list[str] = []
        self.call_failed: list[str] = []
        self.call_passed: list[str] = []
        self.skipped: list[str] = []

    def pytest_collectreport(self, report: object) -> None:
        if getattr(report, "failed", False):
            self.collection_errors.append(str(getattr(report, "nodeid", "<collect>")))

    def pytest_runtest_logreport(self, report: object) -> None:
        raw_id = str(getattr(report, "nodeid", ""))
        path_part, sep, rest = raw_id.partition("::")
        nodeid = f"{path_part.replace(chr(92), chr(47))}{sep}{rest}"
        when = str(getattr(report, "when", ""))
        outcome = str(getattr(report, "outcome", ""))
        if when == "setup" and outcome == "failed":
            self.setup_errors.append(nodeid)
        elif when == "teardown" and outcome == "failed":
            self.teardown_errors.append(nodeid)
        elif when == "setup" and outcome == "skipped":
            self.skipped.append(nodeid)
        elif when == "call":
            if outcome == "failed":
                self.call_failed.append(nodeid)
            elif outcome == "passed":
                self.call_passed.append(nodeid)
            elif outcome == "skipped":
                self.skipped.append(nodeid)

rec = _Recorder()
args = ["--rootdir=.", *payload["pytest_args"], "--maxfail=0", *payload["node_ids"]]
exit_code = int(pytest.main(args, plugins=[rec]))
out = {
    "exit_code": exit_code,
    "collection_errors": sorted(set(rec.collection_errors)),
    "setup_errors": sorted(set(rec.setup_errors)),
    "teardown_errors": sorted(set(rec.teardown_errors)),
    "call_failed": sorted(set(rec.call_failed)),
    "call_passed": sorted(set(rec.call_passed)),
    "skipped": sorted(set(rec.skipped)),
}
Path(payload["result_path"]).write_text(
    json.dumps(out, sort_keys=True), encoding="utf-8"
)
"""


class CacheError(ValueError):
    """Raised when mutmut configuration or cache files are missing or invalid."""


@dataclass(frozen=True)
class MutmutConfig:
    only_mutate: tuple[str, ...]
    pytest_args: tuple[str, ...]


@dataclass(frozen=True)
class ModuleTarget:
    name: str
    dotted_name: str
    source_path: str


@dataclass(frozen=True)
class ModuleCacheData:
    covering_tests: tuple[str, ...]
    killed_mutants: tuple[str, ...]
    excluded_by_reason: dict[str, int]


@dataclass(frozen=True)
class RunOutcome:
    ok: bool
    reason: str | None = None
    detail: str = ""
    exit_code: int | None = None
    call_failed: tuple[str, ...] = ()
    call_passed: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()


@dataclass(frozen=True)
class RunSettings:
    project_root: Path
    mutants_dir: Path
    output_dir: Path
    budget_seconds: float
    per_mutant_timeout: float
    workers: int
    summary_file: Path | None = None
    target_sha: str | None = None
    selected_modules: tuple[str, ...] = ()


def load_mutmut_config(project_root: Path) -> MutmutConfig:
    pyproject_path = project_root / "pyproject.toml"
    if not pyproject_path.is_file():
        raise CacheError(f"pyproject.toml not found at {pyproject_path}")
    try:
        raw = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise CacheError(f"Failed to parse pyproject.toml: {exc}") from exc
    tool_cfg = raw.get("tool", {}).get("mutmut")
    if not isinstance(tool_cfg, dict):
        raise CacheError("[tool.mutmut] section is missing from pyproject.toml")
    only_mutate = tool_cfg.get("only_mutate")
    if not isinstance(only_mutate, list) or not all(
        isinstance(item, str) and item.strip() for item in only_mutate
    ):
        raise CacheError("[tool.mutmut].only_mutate must be a non-empty string list")
    pytest_args = tool_cfg.get("pytest_add_cli_args", [])
    if not isinstance(pytest_args, list) or not all(
        isinstance(item, str) for item in pytest_args
    ):
        raise CacheError("[tool.mutmut].pytest_add_cli_args must be a string list")
    return MutmutConfig(tuple(only_mutate), tuple(pytest_args))


def resolve_module_targets(
    only_mutate: Sequence[str], selected: Sequence[str] = ()
) -> list[ModuleTarget]:
    stems = [Path(p).stem for p in only_mutate]
    targets = [
        ModuleTarget(
            name=Path(p).stem
            if stems.count(Path(p).stem) == 1
            else get_mutant_name(Path(p), "").rstrip("."),
            dotted_name=get_mutant_name(Path(p), "").rstrip("."),
            source_path=p,
        )
        for p in only_mutate
    ]
    if selected:
        wanted = set(selected)
        matched = [
            t
            for t in targets
            if t.name in wanted or t.dotted_name in wanted or t.source_path in wanted
        ]
        unknown = sorted(
            w
            for w in wanted
            if not any(w in (t.name, t.dotted_name, t.source_path) for t in matched)
        )
        if unknown:
            raise CacheError(f"Unknown module selector(s): {', '.join(unknown)}")
        targets = matched
    return sorted(targets, key=lambda item: item.name)


def load_stats_tests_map(mutants_dir: Path) -> dict[str, list[str]]:
    stats_path = mutants_dir / "mutmut-stats.json"
    if not stats_path.is_file():
        raise CacheError(f"Missing mutmut stats cache: {stats_path}")
    try:
        data = json.loads(stats_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CacheError(f"Invalid mutmut-stats.json: {exc}") from exc
    raw_map = (
        data.get("tests_by_mangled_function_name") if isinstance(data, dict) else None
    )
    if not isinstance(raw_map, dict):
        raise CacheError(
            "mutmut-stats.json missing 'tests_by_mangled_function_name' mapping"
        )
    parsed: dict[str, list[str]] = {}
    for key, val in raw_map.items():
        if not isinstance(key, str) or not isinstance(val, list):
            raise CacheError("Invalid entry in 'tests_by_mangled_function_name'")
        parsed[key] = [item for item in val if isinstance(item, str)]
    return parsed


def read_module_cache(
    mutants_dir: Path,
    target: ModuleTarget,
    tests_map: Mapping[str, Sequence[str]],
) -> ModuleCacheData:
    meta_path = mutants_dir / f"{target.source_path}.meta"
    if not meta_path.is_file():
        raise CacheError(f"Missing module meta cache: {meta_path}")
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CacheError(f"Invalid meta cache {meta_path}: {exc}") from exc
    exit_codes = meta.get("exit_code_by_key") if isinstance(meta, dict) else None
    if not isinstance(exit_codes, dict):
        raise CacheError(f"Meta cache missing 'exit_code_by_key': {meta_path}")

    def _norm(nid: str) -> str:
        head, sep, tail = nid.partition("::")
        return f"{head.replace(chr(92), chr(47))}{sep}{tail}"

    covering: set[str] = {
        _norm(node_id)
        for mangled_key, node_ids in tests_map.items()
        if get_module_from_key(mangled_key).replace("\\", ".") == target.dotted_name
        for node_id in node_ids
    }
    killed: list[str] = []
    excluded: dict[str, int] = defaultdict(int)
    for mutant_key in sorted(exit_codes):
        code = exit_codes[mutant_key]
        if code is not None and (isinstance(code, bool) or not isinstance(code, int)):
            raise CacheError(f"Invalid exit code for {mutant_key}: {code!r}")
        if "__mutmut_" in mutant_key:
            covering.update(
                _norm(node_id)
                for node_id in tests_map.get(
                    mangled_name_from_mutant_name(mutant_key), ()
                )
            )
        status = status_by_exit_code[code]
        if status == "killed":
            killed.append(mutant_key)
        else:
            excluded[status] += 1
    return ModuleCacheData(
        covering_tests=tuple(sorted(covering)),
        killed_mutants=tuple(killed),
        excluded_by_reason=dict(sorted(excluded.items())),
    )


def _terminate_process_group(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
        proc.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
        proc.wait(timeout=3.0)
    except OSError:
        pass


def execute_pytest_isolated(
    *,
    settings: RunSettings,
    pytest_args: Sequence[str],
    node_ids: Sequence[str],
    mutant_id: str,
    worker_dir: Path,
    deadline: float,
) -> RunOutcome:
    worker_dir.mkdir(parents=True, exist_ok=True)
    tmp_sub = worker_dir / "tmp"
    tmp_sub.mkdir(parents=True, exist_ok=True)
    payload_path = worker_dir / "payload.json"
    result_path = worker_dir / "result.json"
    result_path.unlink(missing_ok=True)
    payload = {
        "mutants_dir": str(settings.mutants_dir.resolve()),
        "project_root": str(settings.project_root.resolve()),
        "mutant_id": mutant_id,
        "pytest_args": list(pytest_args),
        "node_ids": list(node_ids),
        "result_path": str(result_path.resolve()),
    }
    payload_path.write_text(json.dumps(payload), encoding="utf-8")
    env = dict(os.environ)
    env["MUTANT_UNDER_TEST"] = mutant_id
    tmp_resolved = str(tmp_sub.resolve())
    env["TMPDIR"] = tmp_resolved
    env["TEMP"] = tmp_resolved
    env["TMP"] = tmp_resolved
    env.pop("PYTHONPATH", None)
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("PYTEST_CURRENT_TEST", None)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return RunOutcome(
            ok=False, reason="budget_exceeded", detail="Analysis budget exhausted"
        )
    budget_limited = remaining < settings.per_mutant_timeout
    return _spawn_and_collect(
        cmd=[sys.executable, "-c", RUNNER_SNIPPET, str(payload_path.resolve())],
        cwd=settings.mutants_dir,
        env=env,
        timeout=remaining if budget_limited else settings.per_mutant_timeout,
        budget_limited=budget_limited,
        result_path=result_path,
        expected_nodes=set(node_ids),
    )


def _spawn_and_collect(
    *,
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    timeout: float,
    budget_limited: bool,
    result_path: Path,
    expected_nodes: set[str],
) -> RunOutcome:
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        start_new_session=(os.name == "posix"),
    )
    try:
        _, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _terminate_process_group(proc)
        reason = "budget_exceeded" if budget_limited else "timeout"
        return RunOutcome(
            ok=False, reason=reason, detail=f"Stopped after {timeout:.1f}s"
        )
    if not result_path.is_file():
        return RunOutcome(
            ok=False,
            reason="runner_error",
            detail=f"No structured output (rc={proc.returncode}): {stderr[-200:].strip()}",
        )
    try:
        data = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return RunOutcome(
            ok=False, reason="runner_error", detail=f"Corrupt result JSON: {exc}"
        )
    return _interpret_pytest_json(data, expected_nodes)


def _interpret_pytest_json(
    data: Mapping[str, Any], expected_nodes: set[str]
) -> RunOutcome:
    for field_name, reason in (
        ("collection_errors", "collection_error"),
        ("setup_errors", "setup_error"),
        ("teardown_errors", "teardown_error"),
    ):
        items = data.get(field_name)
        if items:
            return RunOutcome(ok=False, reason=reason, detail=", ".join(items))
    failed = tuple(sorted(set(data.get("call_failed", ()))))
    passed = tuple(sorted(set(data.get("call_passed", ()))))
    skipped = tuple(sorted(set(data.get("skipped", ()))))
    missing = sorted(expected_nodes - (set(failed) | set(passed) | set(skipped)))
    if missing:
        return RunOutcome(
            ok=False, reason="unexpected_unexecuted", detail=", ".join(missing)
        )
    return RunOutcome(
        ok=True,
        exit_code=int(data.get("exit_code", 0)),
        call_failed=failed,
        call_passed=passed,
        skipped=skipped,
    )


def compute_judgments(
    covering_tests: Sequence[str],
    kills_by_mutant: Mapping[str, Sequence[str]],
) -> ModuleJudgments:
    sorted_tests = sorted(set(covering_tests))
    detected_by_test: dict[str, set[str]] = {t: set() for t in sorted_tests}
    detectors_by_mutant: dict[str, set[str]] = {}
    for mutant_id in sorted(kills_by_mutant):
        detectors = {t for t in kills_by_mutant[mutant_id] if t in detected_by_test}
        detectors_by_mutant[mutant_id] = detectors
        for node_id in detectors:
            detected_by_test[node_id].add(mutant_id)
    metrics: list[TestMetric] = []
    groups: dict[tuple[str, ...], list[str]] = defaultdict(list)
    for node_id in sorted_tests:
        killed_ids = tuple(sorted(detected_by_test[node_id]))
        unique = sum(1 for m in killed_ids if len(detectors_by_mutant[m]) == 1)
        metrics.append(TestMetric(node_id, killed_ids, len(killed_ids), unique))
        if killed_ids:
            groups[killed_ids].append(node_id)
    clusters = sorted(
        (
            ClusterEntry(m_ids, len(m_ids), tuple(sorted(nodes)))
            for m_ids, nodes in groups.items()
            if len(nodes) >= 2
        ),
        key=lambda c: (-c.kill_count, c.tests[0], c.mutant_ids),
    )
    top_unique = tuple(
        {"node_id": m.node_id, "unique_kill": m.unique_kill, "total_kill": m.total_kill}
        for m in sorted(
            (item for item in metrics if item.unique_kill > 0),
            key=lambda item: (-item.unique_kill, item.node_id),
        )[:5]
    )
    return ModuleJudgments(
        tests=tuple(metrics),
        total_kill_zero=tuple(m.node_id for m in metrics if m.total_kill == 0),
        identical_kill_clusters=tuple(clusters),
        top_unique=top_unique,
        zero_unique_count=sum(1 for m in metrics if m.unique_kill == 0),
    )


def _error_report(
    target: ModuleTarget,
    elapsed: float,
    excluded: dict[str, int],
    reason: str,
) -> ModuleReport:
    return ModuleReport(
        module=target.name,
        source_path=target.source_path,
        status="error",
        elapsed_seconds=round(elapsed, 3),
        measured_count=0,
        target_count=0,
        covering_test_count=0,
        excluded_by_reason=excluded,
        error_reason=reason,
    )


def _check_baseline(
    target: ModuleTarget,
    cache: ModuleCacheData,
    settings: RunSettings,
    pytest_args: Sequence[str],
    scratch_root: Path,
    deadline: float,
) -> str | None:
    if not cache.covering_tests:
        return "No covering tests recorded for killed mutants"
    baseline = execute_pytest_isolated(
        settings=settings,
        pytest_args=pytest_args,
        node_ids=cache.covering_tests,
        mutant_id="",
        worker_dir=scratch_root / f"{target.name}-baseline",
        deadline=deadline,
    )
    if not baseline.ok or baseline.exit_code != 0 or baseline.call_failed:
        detail = baseline.detail or f"baseline exit_code={baseline.exit_code}"
        return f"Baseline failed ({baseline.reason or 'test_failure'}): {detail}"
    return None


def analyze_module(
    *,
    target: ModuleTarget,
    settings: RunSettings,
    pytest_args: Sequence[str],
    tests_map: Mapping[str, Sequence[str]] | None,
    cache_error: str | None,
    deadline: float,
    scratch_root: Path,
) -> ModuleReport:
    started = time.monotonic()
    if cache_error is not None or tests_map is None:
        return _error_report(target, 0.0, {}, cache_error or "Cache unavailable")
    try:
        cache = read_module_cache(settings.mutants_dir, target, tests_map)
    except CacheError as exc:
        return _error_report(target, time.monotonic() - started, {}, str(exc))
    if not cache.killed_mutants:
        return ModuleReport(
            target.name,
            target.source_path,
            "no_data",
            round(time.monotonic() - started, 3),
            0,
            0,
            len(cache.covering_tests),
            cache.excluded_by_reason,
        )
    base_err = _check_baseline(
        target, cache, settings, pytest_args, scratch_root, deadline
    )
    if base_err is not None:
        return _error_report(
            target, time.monotonic() - started, cache.excluded_by_reason, base_err
        )
    return _measure_module_mutants(
        target, cache, settings, pytest_args, deadline, scratch_root, started
    )


def _measure_single_mutant(
    mutant_id: str,
    cache: ModuleCacheData,
    settings: RunSettings,
    pytest_args: Sequence[str],
    worker_dir: Path,
    deadline: float,
) -> tuple[tuple[str, ...] | None, UndeterminedEntry | None]:
    if time.monotonic() >= deadline:
        return None, UndeterminedEntry(mutant_id, "budget_exceeded", "Deadline reached")
    outcome = execute_pytest_isolated(
        settings=settings,
        pytest_args=pytest_args,
        node_ids=cache.covering_tests,
        mutant_id=mutant_id,
        worker_dir=worker_dir,
        deadline=deadline,
    )
    if not outcome.ok:
        return None, UndeterminedEntry(
            mutant_id, outcome.reason or "runner_error", outcome.detail
        )
    if not outcome.call_failed:
        return None, UndeterminedEntry(
            mutant_id,
            "killed_not_reproduced",
            f"Expected failure but exit_code={outcome.exit_code}",
        )
    return outcome.call_failed, None


def _run_worker_slot(
    slot_dir: Path,
    mutants_iter: Any,
    lock: threading.Lock,
    ctx: tuple[ModuleCacheData, RunSettings, Sequence[str], float],
) -> tuple[dict[str, tuple[str, ...]], list[UndeterminedEntry]]:
    cache, settings, pytest_args, deadline = ctx
    kills: dict[str, tuple[str, ...]] = {}
    undet: list[UndeterminedEntry] = []
    while True:
        with lock:
            mutant_id = next(mutants_iter, None)
        if mutant_id is None:
            return kills, undet
        killed_by, err = _measure_single_mutant(
            mutant_id, cache, settings, pytest_args, slot_dir, deadline
        )
        if err is not None:
            undet.append(err)
        elif killed_by is not None:
            kills[mutant_id] = killed_by


def _measure_module_mutants(
    target: ModuleTarget,
    cache: ModuleCacheData,
    settings: RunSettings,
    pytest_args: Sequence[str],
    deadline: float,
    scratch_root: Path,
    started: float,
) -> ModuleReport:
    lock = threading.Lock()
    mutants_iter = iter(cache.killed_mutants)
    ctx = (cache, settings, pytest_args, deadline)
    slots = list(range(max(1, min(settings.workers, 2))))
    kills_by_mutant: dict[str, tuple[str, ...]] = {}
    undetermined: list[UndeterminedEntry] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(slots)) as pool:
        futs = [
            pool.submit(
                _run_worker_slot,
                scratch_root / f"{target.name}-worker-{slot}",
                mutants_iter,
                lock,
                ctx,
            )
            for slot in slots
        ]
        for fut in futs:
            k, u = fut.result()
            kills_by_mutant.update(k)
            undetermined.extend(u)
    undetermined.sort(key=lambda item: item.mutant_id)
    complete = not undetermined
    return ModuleReport(
        module=target.name,
        source_path=target.source_path,
        status="complete" if complete else "partial",
        elapsed_seconds=round(time.monotonic() - started, 3),
        measured_count=len(kills_by_mutant),
        target_count=len(cache.killed_mutants),
        covering_test_count=len(cache.covering_tests),
        excluded_by_reason=cache.excluded_by_reason,
        undetermined=tuple(undetermined),
        judgments=(
            compute_judgments(cache.covering_tests, kills_by_mutant)
            if complete
            else None
        ),
    )


def _resolve_target_sha(project_root: Path, explicit: str | None) -> str:
    if explicit:
        return explicit
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=project_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except OSError:
        pass
    return "unknown"


def _write_outputs(settings: RunSettings, payload: Mapping[str, Any]) -> None:
    settings.output_dir.mkdir(parents=True, exist_ok=True)
    (settings.output_dir / "unique-kill.json").write_text(
        json.dumps(payload, indent=2, sort_keys=False) + "\n", encoding="utf-8"
    )
    (settings.output_dir / "unique-kill.md").write_text(
        render_markdown(payload), encoding="utf-8"
    )
    if settings.summary_file is not None:
        settings.summary_file.parent.mkdir(parents=True, exist_ok=True)
        with settings.summary_file.open("a", encoding="utf-8") as fh:
            fh.write(render_step_summary(payload))


def run_analysis(settings: RunSettings) -> dict[str, Any]:
    cfg = load_mutmut_config(settings.project_root)
    targets = resolve_module_targets(cfg.only_mutate, settings.selected_modules)
    tests_map: dict[str, list[str]] | None = None
    cache_error: str | None = None
    try:
        tests_map = load_stats_tests_map(settings.mutants_dir)
    except CacheError as exc:
        cache_error = str(exc)
    deadline = time.monotonic() + settings.budget_seconds
    with tempfile.TemporaryDirectory(prefix="unique-kill-") as scratch:
        scratch_root = Path(scratch)
        reports = [
            analyze_module(
                target=target,
                settings=settings,
                pytest_args=cfg.pytest_args,
                tests_map=tests_map,
                cache_error=cache_error,
                deadline=deadline,
                scratch_root=scratch_root,
            )
            for target in targets
        ]
    payload: dict[str, Any] = build_report_payload(
        target_sha=_resolve_target_sha(settings.project_root, settings.target_sha),
        mutmut_version=importlib.metadata.version("mutmut"),
        modules=reports,
    )
    _write_outputs(settings, payload)
    return payload


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Analyze unique-kill coverage from mutmut cache."
    )
    parser.add_argument("--project-root", type=Path, default=Path("."))
    parser.add_argument("--mutants-dir", type=Path, default=None)
    parser.add_argument("--output-dir", type=Path, default=Path("mutants/unique-kill"))
    parser.add_argument("--module", action="append", default=[], dest="modules")
    parser.add_argument("--budget-minutes", type=float, default=60.0)
    parser.add_argument("--budget-seconds", type=float, default=None)
    parser.add_argument("--per-mutant-timeout", type=float, default=120.0)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--summary-file", type=Path, default=None)
    parser.add_argument("--target-sha", type=str, default=None)
    ns = parser.parse_args(argv)
    project_root = ns.project_root.resolve()
    mutants_dir = (ns.mutants_dir or (project_root / "mutants")).resolve()
    output_dir = (
        ns.output_dir if ns.output_dir.is_absolute() else project_root / ns.output_dir
    )
    budget_seconds = (
        ns.budget_seconds if ns.budget_seconds is not None else ns.budget_minutes * 60.0
    )
    settings = RunSettings(
        project_root=project_root,
        mutants_dir=mutants_dir,
        output_dir=output_dir,
        budget_seconds=max(0.0, budget_seconds),
        per_mutant_timeout=max(1.0, ns.per_mutant_timeout),
        workers=max(1, min(ns.workers, 2)),
        summary_file=ns.summary_file,
        target_sha=ns.target_sha,
        selected_modules=tuple(ns.modules),
    )
    try:
        run_analysis(settings)
    except CacheError as exc:
        print(f"unique_kill error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
