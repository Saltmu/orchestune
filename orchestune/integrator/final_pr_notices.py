"""Final PR base-conflict notice templates and unsafe-PR error formatting."""

from __future__ import annotations

import sys
from collections.abc import Sequence
from typing import Any

from orchestune.integrator.pr import ParentFinalPrMigrationError

NOTICE_KIND_FINAL_PR_BASE_CONFLICT = "final-pr-base-conflict"


def render_final_pr_base_conflict_notice(
    parent: int, conflicting_files: Sequence[str]
) -> str:
    files_list = "\n".join(f"- `{f}`" for f in conflicting_files)
    return (
        f"親ブランチ `parent/issue-{parent}` と `main` の間にマージ競合が検出されたため、"
        "最終統合PRの作成を保留しました。\n\n"
        f"**競合ファイル:**\n{files_list}\n\n"
        "`main` の最新の変更を親ブランチへマージして競合を解消してください。"
    )


def render_final_pr_base_conflict_resolved_notice(parent: int) -> str:
    return (
        f"親ブランチ `parent/issue-{parent}` と `main` の間のマージ競合が解消されたことを確認しました。"
        "最終統合PRの作成を再開します。"
    )


def _unsafe_parent_final_pr_result(
    parent_issue_number: int, error: ParentFinalPrMigrationError
) -> dict:
    print(
        f"Error: Parent issue #{parent_issue_number} remains unsafe until final "
        f"PR #{error.pr_number} is migrated: {error.error}",
        file=sys.stderr,
    )
    return {
        "status": "unsafe_final_pr",
        "pr_number": error.pr_number,
        "reason": str(error.error),
    }


def _hold_payload(
    parent: int,
    reason: str,
    *,
    pr_number: int | None = None,
    merge_state: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": "merge_held",
        "parent_issue_number": parent,
        "hold_reason": reason,
    }
    if pr_number is not None:
        payload["pr_number"] = pr_number
    if merge_state is not None:
        payload["merge_state"] = merge_state
    if error is not None:
        payload["error"] = error
    return payload
