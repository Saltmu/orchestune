"""Tests for ``orchestune maintenance stats`` aggregation (#2364)."""

from __future__ import annotations

import gzip
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from orchestune.models import IssueRecord, PrRecord

pytestmark = pytest.mark.unit


def _write_jsonl(path: Path, entries: list[dict[str, Any] | str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        entry if isinstance(entry, str) else json.dumps(entry, ensure_ascii=False)
        for entry in entries
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_jsonl_gz(path: Path, entries: list[dict[str, Any] | str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        entry if isinstance(entry, str) else json.dumps(entry, ensure_ascii=False)
        for entry in entries
    ]
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


@dataclass
class _FakeForge:
    slug: str = "Saltmu/orchestune"
    sub_issues: list[IssueRecord] | None = None
    comments_by_issue: dict[int, list[dict[str, Any]]] | None = None
    prs: list[PrRecord] | None = None

    def get_repository_slug(self) -> str:
        return self.slug

    def list_sub_issues(self, parent_issue_number: int | str) -> list[IssueRecord]:
        return list(self.sub_issues or [])

    def list_comments(self, issue_number: int | str) -> list[dict[str, Any]]:
        return list((self.comments_by_issue or {}).get(int(issue_number), []))

    def list_prs(
        self,
        *,
        state: str = "all",
        base: str | None = None,
        head: str | None = None,
        limit: int = 100,
    ) -> list[PrRecord]:
        return list(self.prs or [])


def test_collect_stats_aggregates_events_archives_and_reports(tmp_path: Path) -> None:
    from orchestune.maintenance.stats import (
        collect_maintenance_stats,
        format_stats_json,
        format_stats_markdown,
    )

    now = 1_800_000_000.0
    events_path = tmp_path / "events.jsonl"
    archive_dir = tmp_path / ".orchestune" / "archives"
    report_dir = tmp_path / ".orchestune" / "reports" / "dispatch"

    _write_jsonl_gz(
        archive_dir / "events-20261201T000000Z.jsonl.gz",
        [
            {"type": "compaction_checkpoint", "confirmed_promotion_intent_ids": ["i1"]},
            {
                "timestamp": now - 2 * 86400,
                "parent_issue": 2268,
                "blocked_escalations": [
                    {
                        "issue_number": 101,
                        "action": "completed_no_commits",
                        "reason_code": "empty_commits",
                    }
                ],
                "integrator_retries": [
                    {"reason_code": "cas_conflict", "raw_reason": "CAS conflict"}
                ],
                "timings": {
                    "collection_status": "complete",
                    "elapsed_seconds": 10.0,
                    "lock_hold_seconds": 4.0,
                    "phases": {"scheduling": {"seconds": 3.0, "count": 1}},
                    "gh": {"calls": 12, "seconds": 1.2},
                },
            },
        ],
    )
    _write_jsonl(
        events_path,
        [
            "{bad-json",
            {"type": "compaction_checkpoint", "confirmed_promotion_intent_ids": []},
            {
                "timestamp": now - 1 * 86400,
                "parent_issue": 2268,
                "blocked_escalations": [
                    {
                        "issue_number": 102,
                        "action": "completed_no_commits",
                        "reason_code": "empty_commits",
                    },
                    {
                        "issue_number": 103,
                        "action": "escalated_review_timeout",
                        "reason_code": "review_timeout",
                    },
                ],
                "integrator_retries": [
                    {"reason_code": "ci_timeout", "raw_reason": "CI timed out"},
                    {"reason_code": "cas_conflict", "raw_reason": "CAS conflict"},
                ],
                "completion_events": [
                    {"issue_number": 104, "action": "completed"},
                    {"issue_number": 101, "action": "completed_no_commits"},
                ],
                "timings": {
                    "collection_status": "complete",
                    "elapsed_seconds": 20.0,
                    "lock_hold_seconds": 8.0,
                    "phases": {
                        "scheduling": {"seconds": 5.0, "count": 1},
                        "reconciliation": {"seconds": 9.0, "count": 1},
                    },
                    "gh": {"calls": 24, "seconds": 2.4},
                },
            },
            # Outside 14-day window
            {
                "timestamp": now - 30 * 86400,
                "parent_issue": 2268,
                "blocked_escalations": [
                    {
                        "issue_number": 99,
                        "action": "completed_orphaned_pr",
                        "reason_code": "orphaned_pr",
                    }
                ],
            },
        ],
    )

    report_file = report_dir / "parent-2268" / "20261210T000000Z" / "result.json"
    report_file.parent.mkdir(parents=True)
    report_file.write_text(
        json.dumps(
            {
                "applied": True,
                "completion_events": [{"issue_number": 105, "action": "completed"}],
            }
        ),
        encoding="utf-8",
    )
    os.utime(report_file, (now - 60, now - 60))

    stats = collect_maintenance_stats(
        repo_root=tmp_path,
        events_log_path=events_path,
        archive_dir=archive_dir,
        report_dir=report_dir,
        days=14,
        parent_issue=2268,
        now=now,
    )

    assert stats.window["samples"]["events_cycles"] == 2
    assert stats.window["samples"]["archive_files"] == 1
    assert stats.window["samples"]["dispatch_reports"] == 1
    assert stats.window["samples"]["skipped_malformed"] == 1

    assert stats.blocked_human_review_top5[0]["category"] == "empty_commits"
    assert stats.blocked_human_review_top5[0]["count"] == 2
    assert stats.integrator_retry_breakdown[0]["reason_code"] == "cas_conflict"
    assert stats.integrator_retry_breakdown[0]["count"] == 2

    assert stats.cycle_latency["elapsed_seconds"]["p50"] == 15.0
    assert stats.cycle_latency["lock_hold_seconds"]["p50"] == 6.0
    assert stats.cycle_latency["gh_calls"]["p50"] == 18.0
    assert stats.cycle_latency["phase_ranking"][0]["phase"] == "reconciliation"

    assert stats.completion_metrics["avg_rebase_count"] is None
    assert stats.completion_metrics["notes"]

    payload = json.loads(format_stats_json(stats))
    assert set(payload.keys()) >= {
        "window",
        "blocked_human_review_top5",
        "integrator_retry_breakdown",
        "cycle_latency",
        "completion_metrics",
    }
    md = format_stats_markdown(stats)
    assert "## Blocked Human Review Top 5" in md
    assert "## Cycle Latency" in md
    assert "empty_commits" in md


def test_collect_stats_handles_legacy_and_partial_records_safely(
    tmp_path: Path,
) -> None:
    from orchestune.maintenance.stats import collect_maintenance_stats

    now = 1_800_000_000.0
    events_path = tmp_path / "events.jsonl"
    _write_jsonl(
        events_path,
        [
            # Legacy record without timings, parent_issue, or blocked_escalations
            {
                "timestamp": now - 100,
                "completion_events": [
                    {"issue_number": 50, "action": "completed_orphaned_pr"},
                ],
            },
            # Partial timings record with None fields
            {
                "timestamp": now - 50,
                "timings": {
                    "collection_status": "partial",
                    "elapsed_seconds": None,
                    "lock_hold_seconds": 2.5,
                    "phases": {"scheduling": {"seconds": 1.5, "count": 1}},
                    "gh": {"calls": None, "seconds": None},
                },
            },
        ],
    )

    stats = collect_maintenance_stats(
        repo_root=tmp_path,
        events_log_path=events_path,
        archive_dir=tmp_path / ".orchestune" / "archives",
        report_dir=tmp_path / ".orchestune" / "reports" / "dispatch",
        days=14,
        now=now,
    )

    assert stats.window["samples"]["events_cycles"] == 2
    assert stats.window["samples"]["legacy_without_timings"] == 1
    assert stats.window["samples"]["partial_timings"] == 1
    assert stats.blocked_human_review_top5 == [
        {"category": "orphaned_pr", "count": 1, "ratio": 1.0}
    ]
    assert stats.cycle_latency["elapsed_seconds"]["p50"] is None
    assert stats.cycle_latency["lock_hold_seconds"]["p50"] == 2.5
    assert any(
        "legacy" in note.lower() or "partial" in note.lower() for note in stats.notes
    )


def test_collect_stats_include_github_classifies_comments_and_prs(
    tmp_path: Path,
) -> None:
    from orchestune.maintenance.stats import collect_maintenance_stats

    forge = _FakeForge(
        slug="Saltmu/orchestune",
        sub_issues=[
            IssueRecord(
                number=10,
                title="A",
                body="",
                created_at="",
                state="CLOSED",
                labels=("status:done",),
            ),
            IssueRecord(
                number=11,
                title="B",
                body="",
                created_at="",
                state="OPEN",
                labels=("status:blocked-human-review",),
            ),
        ],
        comments_by_issue={
            11: [
                {
                    "body": "<!-- orchestune:semantic-review-state:v1 -->\nblocked",
                    "created_at": "2027-01-15T00:00:00Z",
                },
                {
                    "body": "plain note without marker",
                    "created_at": "2027-01-15T01:00:00Z",
                },
                {
                    "body": "<!-- orchestune:completion-token-limit -->\nold",
                    "created_at": "2020-01-01T00:00:00Z",
                },
            ]
        },
        prs=[
            PrRecord(
                number=200,
                head_ref="task/issue-10",
                changed_files=("a.py",),
                closes_issue_numbers=(10,),
                state="MERGED",
            )
        ],
    )

    stats = collect_maintenance_stats(
        repo_root=tmp_path,
        events_log_path=tmp_path / "events.jsonl",
        archive_dir=tmp_path / ".orchestune" / "archives",
        report_dir=tmp_path / ".orchestune" / "reports" / "dispatch",
        days=14,
        parent_issue=2268,
        include_github=True,
        forge=forge,
        now=1_800_000_000.0,
    )

    categories = {
        row["category"]: row["count"] for row in stats.blocked_human_review_top5
    }
    assert categories["semantic-review"] == 1
    assert categories["unrecognized"] == 1
    assert stats.completion_metrics["completed_issues"] == 1
    assert stats.completion_metrics["total_issues"] == 2
    assert stats.completion_metrics["completion_rate"] == 0.5
    assert stats.completion_metrics["pr_count"] == 1
    assert stats.window["samples"]["github_sub_issues"] == 2
    assert stats.window["samples"]["github_comments_classified"] == 2
    assert stats.window["samples"]["github_prs"] == 1


def test_collect_stats_deduplicates_archives_and_counts_already_merged(
    tmp_path: Path,
) -> None:
    from orchestune.maintenance.stats import collect_maintenance_stats

    now = 1_800_000_000.0
    events_path = tmp_path / "events.jsonl"
    archive_dir = tmp_path / ".orchestune" / "archives"
    shared_cycle = {
        "timestamp": now - 100,
        "parent_issue": 2268,
        "completion_events": [{"issue_number": 201, "action": "already_merged"}],
        "timings": {
            "collection_status": "complete",
            "elapsed_seconds": 6.0,
            "lock_hold_seconds": 2.0,
            "phases": {"scheduling": {"seconds": 1.0, "count": 1}},
            "gh": {"calls": 4, "seconds": 0.3},
        },
    }
    _write_jsonl_gz(archive_dir / "events-20261201T000000Z.jsonl.gz", [shared_cycle])
    _write_jsonl(events_path, [shared_cycle])

    stats = collect_maintenance_stats(
        repo_root=tmp_path,
        events_log_path=events_path,
        archive_dir=archive_dir,
        report_dir=tmp_path / ".orchestune" / "reports" / "dispatch",
        days=14,
        parent_issue=2268,
        now=now,
    )

    assert stats.window["samples"]["events_cycles"] == 1
    assert stats.completion_metrics["completed_issues"] == 1
    assert stats.completion_metrics["total_issues"] == 1
    assert stats.completion_metrics["completion_rate"] == 1.0


def test_collect_stats_excludes_preview_reports(tmp_path: Path) -> None:
    from orchestune.maintenance.stats import collect_maintenance_stats

    now = 1_800_000_000.0
    report_dir = tmp_path / ".orchestune" / "reports" / "dispatch"
    preview_report = report_dir / "parent-2268" / "20261210T000000Z" / "result.json"
    preview_report.parent.mkdir(parents=True)
    preview_report.write_text(
        json.dumps(
            {
                "applied": False,
                "completion_events": [
                    {"issue_number": 301, "action": "completed"},
                    {"issue_number": 302, "action": "completed_no_commits"},
                ],
            }
        ),
        encoding="utf-8",
    )
    os.utime(preview_report, (now - 60, now - 60))

    stats = collect_maintenance_stats(
        repo_root=tmp_path,
        events_log_path=tmp_path / "events.jsonl",
        archive_dir=tmp_path / ".orchestune" / "archives",
        report_dir=report_dir,
        days=14,
        parent_issue=2268,
        now=now,
    )

    assert stats.blocked_human_review_top5 == []
    assert stats.completion_metrics["total_issues"] == 0
    assert stats.completion_metrics["completion_rate"] is None
