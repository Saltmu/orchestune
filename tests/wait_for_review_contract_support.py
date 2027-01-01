"""Shared fixtures for wait_for_review contract tests."""

from __future__ import annotations

import pytest


def stub_no_network_sha_lookups(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep wait_for_review SHA/repo lookups hermetic unless overridden."""
    monkeypatch.setattr(
        "scripts.wait_for_review._fetch_pr_head_sha", lambda pr_number: None
    )
    monkeypatch.setattr("scripts.wait_for_review._fetch_repository_slug", lambda: None)


def _offline_inline_state():
    sha = "a" * 40
    return {
        "issue_comments": [],
        "reviews": [
            {
                "id": 1,
                "body": "blocking bug",
                "submitted_at": "2026-09-27T00:01:00Z",
                "user": {"login": "claude"},
            }
        ],
        "inline_comments": [
            {
                "id": 2,
                "body": "Only future external callers could trigger this defect",
                "path": "scripts/a.py",
                "line": 2,
                "side": "RIGHT",
                "commit_id": sha,
                "user": {"login": "claude"},
                "created_at": "2026-09-27T00:01:00Z",
            }
        ],
    }
