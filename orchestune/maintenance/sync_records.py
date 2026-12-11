"""Project existing dispatch artifacts onto the exported telemetry schema."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path

from orchestune.integrator.types import IntegrationStatus
from orchestune.maintenance.stats import (
    BLOCKED_REASON_CODES,
    extract_blocked_from_entry,
    load_all_events,
)

_RETRY_CODES = frozenset(
    {"cas_conflict", "ci_timeout", "branch_diverged", "review_unconverged"}
)
_PHASES = frozenset(
    {
        "active_worktrees",
        "consistency",
        "consistency_postprocessing",
        "context_build",
        "cycle",
        "deferred_auto_rebase",
        "events_record",
        "gc_reclaim",
        "issues_fetch",
        "parent_branch",
        "pre_integration_cycle",
        "prior_parent_merges",
        "readonly_prefetch",
        "reconciliation",
        "reconciliation_external_locks",
        "recovery",
        "scheduling",
        "state_load",
        "state_lock",
        "status_intents",
    }
)
_INTEGRATION_STATUSES = frozenset(status.value for status in IntegrationStatus)
_COMPLETION_ACTIONS = frozenset({"completed", "already_merged", "merged"})

type Record = dict[str, object]


def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, dict) else {}


def _items(value: object) -> Iterator[Mapping[str, object]]:
    if isinstance(value, list):
        yield from (item for item in value if isinstance(item, dict))


def _issue(value: object) -> int | None:
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and 0 < value < 2**53
        else None
    )


def _timestamp(value: object) -> datetime | None:
    try:
        if isinstance(value, int | float) and not isinstance(value, bool):
            return datetime.fromtimestamp(value, UTC)
        if isinstance(value, str):
            dt = datetime.fromisoformat(value)
            return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).astimezone(UTC)
    except (ValueError, OverflowError, OSError):
        return None
    return None


def _number(value: object) -> int | float | None:
    # JSON may accept NaN/Infinity, which are not valid exported metrics.
    if (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 0 <= value <= 2**53 - 1
    ):
        return value
    if isinstance(value, float) and math.isfinite(value) and value >= 0:
        return value
    return None


def _code(value: object, allowed: frozenset[str]) -> str:
    return value if isinstance(value, str) and value in allowed else "unknown"


def _timings(entry: Mapping[str, object]) -> Record:
    timings = _mapping(entry.get("timings"))
    gh = _mapping(timings.get("gh")) or _mapping(entry.get("gh"))
    metrics = {
        "elapsed_seconds": _number(timings.get("elapsed_seconds")),
        "lock_hold_seconds": _number(timings.get("lock_hold_seconds")),
        "gh_calls": _number(gh.get("calls")),
        "gh_seconds": _number(gh.get("seconds")),
    }
    phases = {
        name: seconds
        for name, value in _mapping(timings.get("phases")).items()
        if name in _PHASES
        and (seconds := _number(_mapping(value).get("seconds"))) is not None
    }
    result: Record = {
        name: value for name, value in metrics.items() if value is not None
    }
    if phases:
        result["phases"] = phases
    return result


def _event_metrics(entry: Record) -> Iterator[Record]:
    if (
        not {
            "stage",
            "timings",
            "blocked_escalations",
            "integrator_retries",
            "completion_events",
        }
        & entry.keys()
    ):
        return
    summary: Record = {"event_type": "cycle_summary"}
    if timings := _timings(entry):
        summary["timings"] = timings
    yield summary
    for reason in extract_blocked_from_entry(entry):
        yield {
            "event_type": "blocked_escalation",
            "reason_code": _code(reason, BLOCKED_REASON_CODES),
        }
    for retry in _items(entry.get("integrator_retries")):
        yield {
            "event_type": "integrator_retry",
            "reason_code": _code(retry.get("reason_code"), _RETRY_CODES),
        }


def _completed_issues(report: Mapping[str, object]) -> set[int]:
    issues: set[int] = set()
    for event in _items(report.get("completion_events")):
        action = event.get("action")
        issue = _issue(event.get("issue_number"))
        if (
            isinstance(action, str)
            and action in _COMPLETION_ACTIONS
            and issue is not None
        ):
            issues.add(issue)
    return issues


def _report_metrics(report: Record, integration: Mapping[str, object]) -> Record:
    pre_integration = _mapping(report.get("pre_integration_cycle"))
    completed = _completed_issues(report) | _completed_issues(pre_integration)
    result: Record = {
        "event_type": "dispatch_summary",
        "completed_tasks": len(completed),
    }
    status = integration.get("status")
    if integration.get("executed") is True or isinstance(status, str):
        result["integration_status"] = _code(status, _INTEGRATION_STATUSES)
        result["integration_failures"] = sum(
            1 for _ in _items(integration.get("failures"))
        )
    return result


def _report_timestamp(report: Record, path: Path) -> datetime | None:
    observed = _timestamp(_mapping(report.get("parent_integration")).get("observed_at"))
    if observed is None:
        observed = _timestamp(report.get("timestamp"))
    if observed is not None:
        return observed
    try:
        return datetime.strptime(
            path.parent.name.split("-", 1)[0], "%Y%m%dT%H%M%SZ"
        ).replace(tzinfo=UTC)
    except ValueError:
        return _timestamp(path.stat().st_mtime)


def _read_report(
    path: Path, report_dir: Path
) -> tuple[datetime | None, int | None, Record | None]:
    report = json.loads(path.read_bytes())
    if not isinstance(report, dict):
        raise ValueError("dispatch report must be an object")
    if report.get("applied") is not True:
        return None, None, None
    integration = _mapping(report.get("parent_integration"))
    parent_issue = _issue(integration.get("parent_issue")) or _issue(
        report.get("parent_issue")
    )
    parent_dir = path.relative_to(report_dir).parts[0].removeprefix("parent-")
    if (
        parent_issue is None
        and parent_dir.isascii()
        and parent_dir.isdecimal()
        and len(parent_dir) <= 15
    ):
        parent_issue = _issue(int(parent_dir))
    return (
        _report_timestamp(report, path),
        parent_issue,
        _report_metrics(report, integration),
    )


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()


def _envelope(repo: str, source: str, ts: datetime, parent: int | None) -> Record:
    return {
        "schema_version": 1,
        "repo": repo,
        "source": source,
        "recorded_at": ts.isoformat().replace("+00:00", "Z"),
        "parent_issue": parent,
    }


def collect_sync_records(
    events_log: Path,
    archive_dir: Path,
    report_dir: Path,
    *,
    repo: str,
    source: str,
) -> tuple[dict[str, Record], int]:
    """Return stable local record IDs, allowlisted records, and a malformed count."""
    records: dict[str, Record] = {}
    events, _, malformed = load_all_events(events_log, archive_dir)
    for entry in events:
        ts = _timestamp(entry.get("timestamp"))
        if ts is None:
            malformed += 1
            continue
        base = _envelope(repo, source, ts, _issue(entry.get("parent_issue")))
        identity = _digest(json.dumps(entry, sort_keys=True))
        for index, metric in enumerate(_event_metrics(entry)):
            records[f"event-{identity}-{index}"] = base | metric

    for path in sorted(report_dir.glob("parent-*/**/result.json")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            ts, parent_issue, report_metric = _read_report(path, report_dir)
        except FileNotFoundError:
            # The maintainer may prune an old report as we scan.
            continue
        except (OSError, ValueError, RecursionError):
            malformed += 1
            continue
        if ts is not None and report_metric is not None:
            identity = _digest(path.relative_to(report_dir).as_posix())
            records[f"report-{identity}"] = (
                _envelope(repo, source, ts, parent_issue) | report_metric
            )
    return records, malformed
