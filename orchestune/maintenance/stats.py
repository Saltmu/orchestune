"""Offline and optional GitHub telemetry aggregation for ``orchestune maintenance stats`` (#2364)."""

from __future__ import annotations

import gzip
import json
import math
import re
import time
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from orchestune.blocked_report import classify_comments
from orchestune.forge import GitHubForge
from orchestune.labels import StatusLabel
from orchestune.ledger.events_compaction import COMPACTION_CHECKPOINT_EVENT_TYPE

_LEGACY_ACTION_REASON_CODES: dict[str, str] = {
    "completed_no_commits": "empty_commits",
    "completed_orphaned_pr": "orphaned_pr",
    "completed_without_outcome": "missing_outcome",
    "dirty_worktree_escalated": "dirty_worktree",
    "escalated_base_branch_red": "base_branch_red",
    "escalated_review_timeout": "review_timeout",
    "escalated_token_limit_exceeded": "token_limit",
    "usage_limit_escalated": "usage_limit",
    "escalated_reclaim_limit_exceeded": "reclaim_limit_exceeded",
    "abandoned_external_execution_held": "external_execution_abandoned",
    "escalated_due_to_changes_requested": "dependency_changes_requested",
}
_TERMINAL_COMPLETION_ACTIONS = frozenset({"completed", "merged", "already_merged"})
_REMOTE_SLUG_RE = re.compile(r"[:/]([^/:]+/[^/]+?)(?:\.git)?$")


@dataclass(frozen=True, slots=True)
class StatsReport:
    """Aggregated maintenance telemetry report."""

    window: dict[str, Any]
    blocked_human_review_top5: list[dict[str, Any]]
    integrator_retry_breakdown: list[dict[str, Any]]
    cycle_latency: dict[str, Any]
    completion_metrics: dict[str, Any]
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "window": self.window,
            "blocked_human_review_top5": self.blocked_human_review_top5,
            "integrator_retry_breakdown": self.integrator_retry_breakdown,
            "cycle_latency": self.cycle_latency,
            "completion_metrics": self.completion_metrics,
            "notes": self.notes,
        }


def _find_git_config(repo_root: Path) -> Path | None:
    dot_git = repo_root / ".git"
    if dot_git.is_dir():
        cfg = dot_git / "config"
        return cfg if cfg.is_file() else None
    if dot_git.is_file():
        try:
            line = dot_git.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if line.startswith("gitdir:"):
            gitdir = Path(line[7:].strip())
            if not gitdir.is_absolute():
                gitdir = (repo_root / gitdir).resolve()
            commondir_file = gitdir / "commondir"
            if commondir_file.is_file():
                try:
                    common = Path(commondir_file.read_text(encoding="utf-8").strip())
                    gitdir = (
                        common if common.is_absolute() else (gitdir / common).resolve()
                    )
                except OSError:
                    pass
            cfg = gitdir / "config"
            return cfg if cfg.is_file() else None
    return None


def resolve_repo_slug(repo_root: Path) -> str:
    """Read the repository identity from origin without an API call."""
    cfg = _find_git_config(repo_root)
    if cfg is not None:
        try:
            in_origin = False
            for raw in cfg.read_text(encoding="utf-8").splitlines():
                stripped = raw.strip()
                if stripped.startswith("["):
                    in_origin = stripped.lower() == '[remote "origin"]'
                elif in_origin and stripped.startswith("url"):
                    _, _, url = stripped.partition("=")
                    remote = url.strip()
                    # URL authority may include credentials or a port. Only its
                    # path can contribute to a repository identifier.
                    candidate = urlsplit(remote).path if "://" in remote else remote
                    match = _REMOTE_SLUG_RE.search(candidate)
                    if match:
                        return match.group(1)
        except (OSError, ValueError):
            pass
    return repo_root.name


def _parse_timestamp(raw: object) -> float | None:
    if isinstance(raw, int | float) and not isinstance(raw, bool):
        val = float(raw)
        return val if math.isfinite(val) else None
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.strip())
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    return None


def _read_jsonl_lines(path: Path, *, gzipped: bool) -> tuple[list[dict[str, Any]], int]:
    entries: list[dict[str, Any]] = []
    malformed = 0
    try:
        opener = (
            gzip.open(path, "rt", encoding="utf-8")
            if gzipped
            else path.open(encoding="utf-8")
        )
        with opener as handle:
            for raw_line in handle:
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    parsed = json.loads(stripped)
                except (ValueError, RecursionError):
                    malformed += 1
                    continue
                if not isinstance(parsed, dict):
                    malformed += 1
                    continue
                if parsed.get("type") == COMPACTION_CHECKPOINT_EVENT_TYPE:
                    continue
                entries.append(parsed)
    except (OSError, UnicodeDecodeError, EOFError):
        malformed += 1
    return entries, malformed


def _append_unique_entries(
    entries: list[dict[str, Any]],
    seen: set[str],
    chunk: list[dict[str, Any]],
) -> None:
    for entry in chunk:
        key = json.dumps(entry, sort_keys=True, ensure_ascii=False)
        if key not in seen:
            seen.add(key)
            entries.append(entry)


def load_all_events(
    events_log_path: Path, archive_dir: Path
) -> tuple[list[dict[str, Any]], int, int]:
    """Read and deduplicate live and archived ledger entries."""
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    malformed = 0
    archive_files = 0
    if archive_dir.is_dir():
        for gz_path in sorted(archive_dir.glob("*.jsonl.gz")):
            if gz_path.is_symlink():
                continue
            chunk, bad = _read_jsonl_lines(gz_path, gzipped=True)
            _append_unique_entries(entries, seen, chunk)
            malformed += bad
            archive_files += 1
    if events_log_path.is_file() and not events_log_path.is_symlink():
        chunk, bad = _read_jsonl_lines(events_log_path, gzipped=False)
        _append_unique_entries(entries, seen, chunk)
        malformed += bad
    return entries, archive_files, malformed


def _load_dispatch_reports(
    report_dir: Path, *, parent_issue: int | None, cutoff: float | None
) -> tuple[list[dict[str, Any]], int]:
    reports: list[dict[str, Any]] = []
    malformed = 0
    if not report_dir.is_dir():
        return reports, malformed
    pattern = (
        f"parent-{parent_issue}/**/result.json"
        if parent_issue is not None
        else "parent-*/**/result.json"
    )
    for path in sorted(report_dir.glob(pattern)):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            if cutoff is not None and path.stat().st_mtime < cutoff:
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            malformed += 1
            continue
        if isinstance(data, dict):
            reports.append(data)
        else:
            malformed += 1
    return reports, malformed


def _finite_number(raw: object) -> float | None:
    if isinstance(raw, int | float) and not isinstance(raw, bool):
        val = float(raw)
        return val if math.isfinite(val) else None
    return None


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 4)
    pos = (pct / 100.0) * (len(ordered) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac, 4)


def _metric_summary(values: list[float]) -> dict[str, Any]:
    return {
        "count": len(values),
        "p50": _percentile(values, 50.0),
        "p95": _percentile(values, 95.0),
    }


def _ranked_breakdown(
    counts: Counter[str], *, key_name: str, limit: int | None = None
) -> list[dict[str, Any]]:
    total = sum(counts.values())
    if total <= 0:
        return []
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    if limit is not None:
        ordered = ordered[:limit]
    return [
        {key_name: name, "count": count, "ratio": round(count / total, 4)}
        for name, count in ordered
    ]


BLOCKED_REASON_CODES = frozenset(_LEGACY_ACTION_REASON_CODES.values())


def extract_blocked_from_entry(entry: Mapping[str, Any]) -> list[str]:
    """Read explicit escalation codes, with the legacy completion-action fallback."""
    escalations = entry.get("blocked_escalations")
    if isinstance(escalations, list):
        reasons: list[str] = []
        for item in escalations:
            if isinstance(item, Mapping):
                code = item.get("reason_code") or item.get("action")
                if isinstance(code, str) and code:
                    reasons.append(code)
        return reasons
    completion_events = entry.get("completion_events")
    if not isinstance(completion_events, list):
        return []
    reasons = []
    for item in completion_events:
        if isinstance(item, Mapping):
            action = item.get("action")
            if isinstance(action, str):
                mapped = _LEGACY_ACTION_REASON_CODES.get(action)
                if mapped:
                    reasons.append(mapped)
    return reasons


def _extract_retries_from_entry(entry: Mapping[str, Any]) -> list[str]:
    retries = entry.get("integrator_retries")
    if not isinstance(retries, list):
        return []
    codes: list[str] = []
    for item in retries:
        if isinstance(item, Mapping):
            code = item.get("reason_code") or item.get("raw_reason") or "unknown"
            codes.append(str(code))
    return codes


@dataclass
class _Accumulator:
    events_cycles: int = 0
    legacy_without_timings: int = 0
    partial_timings: int = 0
    legacy_without_parent: int = 0
    blocked_counts: Counter[str] = field(default_factory=Counter)
    retry_counts: Counter[str] = field(default_factory=Counter)
    elapsed_values: list[float] = field(default_factory=list)
    lock_hold_values: list[float] = field(default_factory=list)
    gh_calls_values: list[float] = field(default_factory=list)
    phase_totals: dict[str, list[float | int]] = field(default_factory=dict)
    completed_issues: set[int] = field(default_factory=set)
    observed_issues: set[int] = field(default_factory=set)


def _record_timings(acc: _Accumulator, entry: Mapping[str, Any]) -> None:
    timings = entry.get("timings")
    if not isinstance(timings, Mapping):
        acc.legacy_without_timings += 1
        return
    if timings.get("collection_status") == "partial":
        acc.partial_timings += 1
    for key, target in (
        ("elapsed_seconds", acc.elapsed_values),
        ("lock_hold_seconds", acc.lock_hold_values),
    ):
        val = _finite_number(timings.get(key))
        if val is not None:
            target.append(val)
    gh_raw = (
        timings.get("gh") if isinstance(timings.get("gh"), Mapping) else entry.get("gh")
    )
    if isinstance(gh_raw, Mapping):
        calls = _finite_number(gh_raw.get("calls"))
        if calls is not None:
            acc.gh_calls_values.append(calls)
    phases = timings.get("phases")
    if isinstance(phases, Mapping):
        for phase, info in phases.items():
            if not isinstance(info, Mapping):
                continue
            secs = _finite_number(info.get("seconds"))
            cnt = info.get("count", 0)
            if secs is not None and isinstance(cnt, int) and not isinstance(cnt, bool):
                bucket = acc.phase_totals.setdefault(str(phase), [0.0, 0])
                bucket[0] = float(bucket[0]) + secs
                bucket[1] = int(bucket[1]) + cnt


def _record_completion_issues(acc: _Accumulator, items: Iterable[object]) -> None:
    for item in items:
        if not isinstance(item, Mapping):
            continue
        issue_num = item.get("issue_number")
        action = item.get("action")
        if not isinstance(issue_num, int) or isinstance(issue_num, bool):
            continue
        acc.observed_issues.add(issue_num)
        if action in _TERMINAL_COMPLETION_ACTIONS:
            acc.completed_issues.add(issue_num)


def _process_events(
    acc: _Accumulator,
    entries: list[dict[str, Any]],
    *,
    cutoff: float | None,
    parent_issue: int | None,
) -> None:
    for entry in entries:
        ts = _parse_timestamp(entry.get("timestamp"))
        if cutoff is not None and (ts is None or ts < cutoff):
            continue
        entry_parent = entry.get("parent_issue")
        if parent_issue is not None:
            if entry_parent is None:
                acc.legacy_without_parent += 1
                continue
            if entry_parent != parent_issue:
                continue
        acc.events_cycles += 1
        acc.blocked_counts.update(extract_blocked_from_entry(entry))
        acc.retry_counts.update(_extract_retries_from_entry(entry))
        _record_timings(acc, entry)
        completion_events = entry.get("completion_events")
        if isinstance(completion_events, list):
            _record_completion_issues(acc, completion_events)


def _filter_recent_bodies(
    comments: Iterable[object], cutoff: float | None
) -> list[str]:
    bodies: list[str] = []
    for c in comments:
        if not isinstance(c, Mapping) or not c.get("body"):
            continue
        if cutoff is not None:
            ts = _parse_timestamp(c.get("created_at"))
            if ts is None or ts < cutoff:
                continue
        bodies.append(str(c["body"]))
    return bodies


def _collect_github_enrichment(
    acc: _Accumulator,
    *,
    forge: Any,
    parent_issue: int | None,
    cutoff: float | None = None,
) -> tuple[str | None, dict[str, Any]]:
    gh_samples = {
        "github_sub_issues": 0,
        "github_comments_classified": 0,
        "github_prs": 0,
    }
    slug: str | None = None
    try:
        slug = forge.get_repository_slug()
    except Exception:  # noqa: BLE001 - optional metadata lookup
        slug = None
    if parent_issue is None:
        return slug, gh_samples

    sub_issues = forge.list_sub_issues(parent_issue)
    gh_samples["github_sub_issues"] = len(sub_issues)
    sub_numbers = {issue.number for issue in sub_issues}
    blocked_bodies: list[str] = []
    done_count = 0
    for issue in sub_issues:
        if StatusLabel.DONE.value in issue.labels or issue.state == "CLOSED":
            done_count += 1
        if StatusLabel.BLOCKED_HUMAN_REVIEW.value in issue.labels:
            blocked_bodies.extend(
                _filter_recent_bodies(forge.list_comments(issue.number), cutoff)
            )
    if blocked_bodies:
        gh_samples["github_comments_classified"] = len(blocked_bodies)
        classified = classify_comments(blocked_bodies)
        for category, count in classified.items():
            if count > 0:
                acc.blocked_counts[category] += count

    prs = forge.list_prs(state="all", limit=100)
    matched_prs = [pr for pr in prs if set(pr.closes_issue_numbers) & sub_numbers]
    gh_samples["github_prs"] = len(matched_prs)
    return slug, {
        **gh_samples,
        "completed_issues": done_count,
        "total_issues": len(sub_issues),
        "pr_count": len(matched_prs),
    }


def _build_completion_metrics(
    acc: _Accumulator,
    *,
    include_github: bool,
    gh_info: dict[str, Any],
) -> dict[str, Any]:
    notes: list[str] = []
    if include_github and gh_info.get("total_issues", 0) > 0:
        completed = int(gh_info["completed_issues"])
        total = int(gh_info["total_issues"])
        pr_count = int(gh_info.get("pr_count", 0))
        notes.append("PR rebase count is unavailable from GitHub PrRecord metadata.")
        return {
            "completion_rate": round(completed / total, 4),
            "avg_rebase_count": None,
            "completed_issues": completed,
            "total_issues": total,
            "pr_count": pr_count,
            "notes": notes,
        }
    total = len(acc.observed_issues)
    completed = len(acc.completed_issues)
    rate = round(completed / total, 4) if total > 0 else None
    if rate is None:
        notes.append("Insufficient local completion_events to compute completion_rate.")
    notes.append("Offline mode: pass --include-github to inspect PR history.")
    return {
        "completion_rate": rate,
        "avg_rebase_count": None,
        "completed_issues": completed,
        "total_issues": total,
        "pr_count": 0,
        "notes": notes,
    }


def _build_notes(acc: _Accumulator) -> list[str]:
    notes: list[str] = []
    if acc.legacy_without_timings > 0:
        notes.append(
            f"Skipped timings for {acc.legacy_without_timings} legacy cycle(s) without timings."
        )
    if acc.partial_timings > 0:
        notes.append(f"Included {acc.partial_timings} cycle(s) with partial timings.")
    if acc.legacy_without_parent > 0:
        notes.append(
            f"Skipped {acc.legacy_without_parent} legacy cycle(s) missing parent_issue during -p filter."
        )
    return notes


def _build_phase_ranking(acc: _Accumulator) -> list[dict[str, Any]]:
    return [
        {
            "phase": phase,
            "total_seconds": round(float(vals[0]), 4),
            "count": int(vals[1]),
            "avg_seconds": round(float(vals[0]) / int(vals[1]), 4)
            if int(vals[1]) > 0
            else 0.0,
        }
        for phase, vals in sorted(
            acc.phase_totals.items(),
            key=lambda item: (-float(item[1][0]), item[0]),
        )
    ]


def _build_window(
    *,
    days: int,
    cutoff: float | None,
    current_epoch: float,
    repo_slug: str,
    parent_issue: int | None,
    include_github: bool,
    samples: dict[str, int],
) -> dict[str, Any]:
    return {
        "days": days,
        "since": datetime.fromtimestamp(cutoff, tz=UTC).isoformat()
        if cutoff is not None
        else None,
        "until": datetime.fromtimestamp(current_epoch, tz=UTC).isoformat(),
        "repository": repo_slug,
        "parent_issue": parent_issue,
        "include_github": include_github,
        "samples": samples,
    }


def _process_reports(acc: _Accumulator, reports: list[dict[str, Any]]) -> None:
    for rep in reports:
        if rep.get("applied") is False:
            continue
        ce = rep.get("completion_events")
        if isinstance(ce, list):
            _record_completion_issues(acc, ce)
            if acc.events_cycles == 0:
                acc.blocked_counts.update(extract_blocked_from_entry(rep))


def _assemble_stats_report(
    acc: _Accumulator,
    *,
    window: dict[str, Any],
    include_github: bool,
    gh_info: dict[str, Any],
) -> StatsReport:
    return StatsReport(
        window=window,
        blocked_human_review_top5=_ranked_breakdown(
            acc.blocked_counts, key_name="category", limit=5
        ),
        integrator_retry_breakdown=_ranked_breakdown(
            acc.retry_counts, key_name="reason_code"
        ),
        cycle_latency={
            "elapsed_seconds": _metric_summary(acc.elapsed_values),
            "lock_hold_seconds": _metric_summary(acc.lock_hold_values),
            "gh_calls": _metric_summary(acc.gh_calls_values),
            "phase_ranking": _build_phase_ranking(acc),
        },
        completion_metrics=_build_completion_metrics(
            acc, include_github=include_github, gh_info=gh_info
        ),
        notes=_build_notes(acc),
    )


def _collect_local_accumulator(
    *,
    events_log_path: Path,
    archive_dir: Path,
    report_dir: Path,
    parent_issue: int | None,
    cutoff: float | None,
) -> tuple[_Accumulator, dict[str, int]]:
    entries, archive_files, bad_events = load_all_events(events_log_path, archive_dir)
    reports, bad_reports = _load_dispatch_reports(
        report_dir, parent_issue=parent_issue, cutoff=cutoff
    )
    acc = _Accumulator()
    _process_events(acc, entries, cutoff=cutoff, parent_issue=parent_issue)
    _process_reports(acc, reports)
    samples = {
        "events_cycles": acc.events_cycles,
        "archive_files": archive_files,
        "dispatch_reports": len(reports),
        "skipped_malformed": bad_events + bad_reports,
        "legacy_without_timings": acc.legacy_without_timings,
        "partial_timings": acc.partial_timings,
    }
    return acc, samples


def collect_maintenance_stats(
    *,
    repo_root: Path,
    events_log_path: Path,
    archive_dir: Path,
    report_dir: Path,
    days: int = 14,
    parent_issue: int | None = None,
    include_github: bool = False,
    forge: Any | None = None,
    now: float | None = None,
) -> StatsReport:
    """Aggregate local logs, dispatch reports, and optional GitHub telemetry."""
    if days < 0:
        raise ValueError("days must be >= 0")
    current_epoch = time.time() if now is None else float(now)
    cutoff = current_epoch - days * 86400 if days > 0 else None
    acc, samples = _collect_local_accumulator(
        events_log_path=events_log_path,
        archive_dir=archive_dir,
        report_dir=report_dir,
        parent_issue=parent_issue,
        cutoff=cutoff,
    )
    gh_info: dict[str, Any] = {}
    repo_slug = resolve_repo_slug(repo_root)
    if include_github:
        gh_slug, gh_info = _collect_github_enrichment(
            acc,
            forge=forge if forge is not None else GitHubForge(),
            parent_issue=parent_issue,
            cutoff=cutoff,
        )
        repo_slug = gh_slug or repo_slug
        for key in ("github_sub_issues", "github_comments_classified", "github_prs"):
            if key in gh_info:
                samples[key] = int(gh_info[key])
    window = _build_window(
        days=days,
        cutoff=cutoff,
        current_epoch=current_epoch,
        repo_slug=repo_slug,
        parent_issue=parent_issue,
        include_github=include_github,
        samples=samples,
    )
    return _assemble_stats_report(
        acc, window=window, include_github=include_github, gh_info=gh_info
    )


def format_stats_json(report: StatsReport) -> str:
    """Serialize a ``StatsReport`` as indented JSON."""
    return json.dumps(report.to_dict(), ensure_ascii=False, indent=2)


def _format_ratio_table(
    rows: list[dict[str, Any]], key_col: str, header: str
) -> list[str]:
    if not rows:
        return ["_No data_"]
    lines = [f"| {header} | Count | Ratio |", "| :--- | ---: | ---: |"]
    for row in rows:
        pct = f"{float(row['ratio']) * 100:.1f}%"
        lines.append(f"| `{row[key_col]}` | {row['count']} | {pct} |")
    return lines


def _format_latency_section(cycle_latency: Mapping[str, Any]) -> list[str]:
    lines = [
        "## Cycle Latency",
        "| Metric | Count | p50 | p95 |",
        "| :--- | ---: | ---: | ---: |",
    ]
    for metric in ("elapsed_seconds", "lock_hold_seconds", "gh_calls"):
        m = cycle_latency[metric]
        lines.append(f"| `{metric}` | {m['count']} | {m['p50']} | {m['p95']} |")
    phases = cycle_latency["phase_ranking"]
    if phases:
        lines.extend(
            [
                "",
                "### Phase Duration Ranking",
                "| Phase | Count | Total (s) | Avg (s) |",
                "| :--- | ---: | ---: | ---: |",
            ]
        )
        for p in phases:
            lines.append(
                f"| `{p['phase']}` | {p['count']} | {p['total_seconds']} | {p['avg_seconds']} |"
            )
    return lines


def format_stats_markdown(report: StatsReport) -> str:
    """Render a ``StatsReport`` as a human-readable Markdown report."""
    w, s, cm = report.window, report.window["samples"], report.completion_metrics
    lines = [
        "# Orchestune Maintenance Stats",
        "",
        "## Window",
        f"- Repository: `{w['repository']}`",
        f"- Days: `{w['days']}` (`{w['since'] or 'all'}` .. `{w['until']}`)",
        f"- Parent Issue: `{w['parent_issue'] if w['parent_issue'] is not None else 'all'}`",
        f"- Mode: `{'online (--include-github)' if w['include_github'] else 'offline'}`",
        f"- Samples: cycles={s['events_cycles']}, archives={s['archive_files']}, reports={s['dispatch_reports']}, skipped_malformed={s['skipped_malformed']}",
        "",
        "## Blocked Human Review Top 5",
        *_format_ratio_table(report.blocked_human_review_top5, "category", "Category"),
        "",
        "## Integrator Retry Breakdown",
        *_format_ratio_table(
            report.integrator_retry_breakdown, "reason_code", "Reason"
        ),
        "",
        *_format_latency_section(report.cycle_latency),
        "",
        "## Completion Metrics",
        f"- Completion Rate: `{cm['completion_rate']}` ({cm['completed_issues']}/{cm['total_issues']})",
        f"- Avg Rebase Count: `{cm['avg_rebase_count']}` (PRs: {cm['pr_count']})",
        *[f"- Note: {note}" for note in cm.get("notes", ())],
    ]
    if report.notes:
        lines.extend(["", "## Notes", *[f"- {n}" for n in report.notes]])
    return "\n".join(lines)
