#!/usr/bin/env python3
"""JSON, Markdown, and step-summary rendering for unique-kill analysis (#2395)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class UndeterminedEntry:
    mutant_id: str
    reason: str
    detail: str = ""


@dataclass(frozen=True)
class ClusterEntry:
    mutant_ids: tuple[str, ...]
    kill_count: int
    tests: tuple[str, ...]


@dataclass(frozen=True)
class TestMetric:
    node_id: str
    killed_mutant_ids: tuple[str, ...]
    total_kill: int
    unique_kill: int


@dataclass(frozen=True)
class ModuleJudgments:
    tests: tuple[TestMetric, ...]
    total_kill_zero: tuple[str, ...]
    identical_kill_clusters: tuple[ClusterEntry, ...]
    top_unique: tuple[dict[str, Any], ...]
    zero_unique_count: int


@dataclass(frozen=True)
class ModuleReport:
    module: str
    source_path: str
    status: str
    elapsed_seconds: float
    measured_count: int
    target_count: int
    covering_test_count: int
    excluded_by_reason: dict[str, int]
    undetermined: tuple[UndeterminedEntry, ...] = ()
    error_reason: str | None = None
    judgments: ModuleJudgments | None = None


def _serialize_module(mod: ModuleReport) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "module": mod.module,
        "source_path": mod.source_path,
        "status": mod.status,
        "elapsed_seconds": mod.elapsed_seconds,
        "measured_count": mod.measured_count,
        "target_count": mod.target_count,
        "covering_test_count": mod.covering_test_count,
        "excluded_by_reason": dict(sorted(mod.excluded_by_reason.items())),
        "error_reason": mod.error_reason,
        "undetermined": [
            {"mutant_id": u.mutant_id, "reason": u.reason, "detail": u.detail}
            for u in sorted(mod.undetermined, key=lambda item: item.mutant_id)
        ],
        "tests": None,
        "total_kill_zero": None,
        "identical_kill_clusters": None,
        "top_unique": None,
        "zero_unique_count": None,
    }
    if mod.status == "complete" and mod.judgments is not None:
        j = mod.judgments
        entry["tests"] = [
            {
                "node_id": t.node_id,
                "killed_mutant_ids": list(t.killed_mutant_ids),
                "total_kill": t.total_kill,
                "unique_kill": t.unique_kill,
            }
            for t in j.tests
        ]
        entry["total_kill_zero"] = list(j.total_kill_zero)
        entry["identical_kill_clusters"] = [
            {
                "mutant_ids": list(c.mutant_ids),
                "kill_count": c.kill_count,
                "tests": list(c.tests),
            }
            for c in j.identical_kill_clusters
        ]
        entry["top_unique"] = list(j.top_unique)
        entry["zero_unique_count"] = j.zero_unique_count
    return entry


def build_report_payload(
    *,
    target_sha: str,
    mutmut_version: str,
    modules: Sequence[ModuleReport],
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "target_sha": target_sha,
        "mutmut_version": mutmut_version,
        "modules": [
            _serialize_module(mod)
            for mod in sorted(modules, key=lambda item: item.module)
        ],
    }


def render_markdown(payload: Mapping[str, Any]) -> str:
    lines = [
        "# Unique-Kill Report",
        "",
        f"- target_sha: `{payload['target_sha']}`",
        f"- mutmut_version: `{payload['mutmut_version']}`",
        "",
    ]
    for mod in payload["modules"]:
        lines.extend(_render_module_md(mod))
    return "\n".join(lines).rstrip() + "\n"


def _render_module_md(mod: Mapping[str, Any]) -> list[str]:
    lines = [
        f"## {mod['module']} (`{mod['status']}`)",
        "",
        f"- source: `{mod['source_path']}`",
        f"- measured: `{mod['measured_count']}/{mod['target_count']}`",
        f"- elapsed_seconds: `{mod['elapsed_seconds']}`",
    ]
    if mod["excluded_by_reason"]:
        excl = ", ".join(f"{k}={v}" for k, v in mod["excluded_by_reason"].items())
        lines.append(f"- excluded: {excl}")
    if mod["error_reason"]:
        lines.append(f"- error_reason: {mod['error_reason']}")
    if mod["undetermined"]:
        lines.extend(["", "### Undetermined mutants"])
        for item in mod["undetermined"]:
            lines.append(
                f"- `{item['mutant_id']}`: `{item['reason']}` ({item['detail']})"
            )
    if mod["status"] == "complete":
        lines.extend(_render_complete_details(mod))
    lines.append("")
    return lines


def _render_complete_details(mod: Mapping[str, Any]) -> list[str]:
    lines = [
        f"- total_kill_zero: `{len(mod['total_kill_zero'])}`",
        f"- identical_kill_clusters: `{len(mod['identical_kill_clusters'])}`",
        f"- zero_unique_count: `{mod['zero_unique_count']}`",
    ]
    if mod["top_unique"]:
        lines.append("- top_unique:")
        for row in mod["top_unique"]:
            lines.append(
                f"  - `{row['node_id']}`: unique={row['unique_kill']}, total={row['total_kill']}"
            )
    if mod["total_kill_zero"]:
        lines.append("- total_kill_zero_tests:")
        for node_id in mod["total_kill_zero"]:
            lines.append(f"  - `{node_id}`")
    if mod["identical_kill_clusters"]:
        lines.append("- clusters:")
        for cluster in mod["identical_kill_clusters"]:
            tests = ", ".join(f"`{t}`" for t in cluster["tests"])
            lines.append(f"  - kill_count={cluster['kill_count']}: {tests}")
    return lines


def render_step_summary(
    payload: Mapping[str, Any], artifact_name: str = "unique-kill-report"
) -> str:
    lines = [
        "## Unique-kill analysis (report-only)",
        "",
        f"Artifact: `{artifact_name}` (`unique-kill.json`, `unique-kill.md`)",
        "",
        "| Module | Status | Measured | total=0 | Clusters | unique=0 | Top unique |",
        "| :--- | :--- | :--- | ---: | ---: | ---: | :--- |",
    ]
    for mod in payload["modules"]:
        measured = f"{mod['measured_count']}/{mod['target_count']}"
        if mod["status"] == "complete":
            t0 = str(len(mod["total_kill_zero"]))
            cl = str(len(mod["identical_kill_clusters"]))
            u0 = str(mod["zero_unique_count"])
            top = (
                ", ".join(
                    f"`{r['node_id']}` ({r['unique_kill']})" for r in mod["top_unique"]
                )
                if mod["top_unique"]
                else "-"
            )
        else:
            t0 = cl = u0 = top = "-"
        lines.append(
            f"| `{mod['module']}` | `{mod['status']}` | {measured} | {t0} | {cl} | {u0} | {top} |"
        )
    lines.append("")
    return "\n".join(lines)
