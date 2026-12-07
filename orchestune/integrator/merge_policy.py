"""Pure policy decisions for auto-merging child integrations into the parent branch."""

from __future__ import annotations

import subprocess
from collections.abc import Collection
from enum import Enum

from orchestune.infra.git_cli import ConditionalBranchDeletionResult

#: pushが拒否されたことを示すgitの標準的な文言。認証エラーやネットワーク障害等の
#: 他のpush失敗と区別し、実際のnon-fast-forward（CAS拒否）だけを陳腐化として
#: 検知するために使う。"fetch first"は、fetchしていない状態で先に別のpushが
#: 入った場合にgitが出すバリエーション。
CAS_REJECTION_MARKERS = ("non-fast-forward", "[rejected]", "fetch first")

#: 親Issueに付与し、直前サイクルでも親branch pushがnon-fast-forward拒否されて
#: いたことを示すマーカーラベル。#437レビュー対応: このカウントをローカルの
#: state fileへ永続化すると、GitHub Actionsのスケジュール実行ではジョブごとに
#: 新しいランナー（`actions/checkout`）を使うため、ファイルがサイクルをまたいで
#: 残らずリトライ判定が機能しない。GitHub上のラベルという、ランナーをまたいでも
#: 失われない場所に状態を置くことで、この問題自体を発生させない。
PARENT_BRANCH_STALE_LABEL = "integration:parent-branch-stale"


class AutoMergePrecheckOutcome(Enum):
    DRY_RUN_SUCCESS = "dry_run_success"
    PRESERVE_STATUS = "preserve_status"
    PROCEED = "proceed"


class ParentBranchStalenessAction(Enum):
    UNKNOWN = "unknown"
    MARK_STALE = "mark_stale"
    ESCALATE_CONSECUTIVE = "escalate_consecutive"


def evaluate_automerge_preconditions(
    *,
    apply: bool,
    has_failed_tasks: bool,
    has_merged_tasks: bool,
) -> AutoMergePrecheckOutcome:
    """Determine whether auto-merge should proceed, succeed as dry-run, or defer."""
    if not apply:
        return AutoMergePrecheckOutcome.DRY_RUN_SUCCESS
    if has_failed_tasks or not has_merged_tasks:
        return AutoMergePrecheckOutcome.PRESERVE_STATUS
    return AutoMergePrecheckOutcome.PROCEED


def should_skip_child_review_gate(child_review_gate: str) -> bool:
    """Return True when child review gate verification is disabled."""
    return child_review_gate == "off"


def should_escalate_stale_read_gate(
    stale_read_gate: str,
    read_gate_error: str | None,
    detail: str | None,
) -> bool:
    """Return True when a required stale-read gate failure must block auto-merge."""
    return (
        stale_read_gate == "required"
        and bool(read_gate_error)
        and detail == read_gate_error
    )


def is_parent_branch_cas_rejection(error: Exception) -> bool:
    """#437レビュー対応: `error`が実際のnon-fast-forward（CAS）拒否によるpush
    失敗かどうかを判定する。認証エラー・ネットワーク障害・ブランチ保護拒否等の
    他の失敗要因まで陳腐化としてカウント・エスカレーションしてしまうと、一時
    障害が解消してもエスカレーション済みの子Issueが自己修復できなくなるため、
    ここで厳密に絞り込む。"""
    if not isinstance(error, subprocess.CalledProcessError):
        return False
    stderr = error.stderr
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    text = stderr or ""
    return any(marker in text for marker in CAS_REJECTION_MARKERS)


def should_clear_parent_branch_stale_marker(
    known_parent_labels: Collection[str] | None,
) -> bool:
    """Return True when stale marker cleanup should be attempted on the parent issue."""
    if (
        known_parent_labels is not None
        and PARENT_BRANCH_STALE_LABEL not in known_parent_labels
    ):
        return False
    return True


def decide_parent_branch_staleness_action(
    already_stale: bool | None,
) -> ParentBranchStalenessAction:
    """Select whether to mark parent stale, escalate consecutive CAS, or skip."""
    if already_stale is None:
        return ParentBranchStalenessAction.UNKNOWN
    if not already_stale:
        return ParentBranchStalenessAction.MARK_STALE
    return ParentBranchStalenessAction.ESCALATE_CONSECUTIVE


def should_finalize_child_from_deletion_result(
    result: ConditionalBranchDeletionResult,
) -> bool:
    """Return True when branch deletion result permits finalizing the child task."""
    return result in {
        ConditionalBranchDeletionResult.DELETED,
        ConditionalBranchDeletionResult.ALREADY_ABSENT,
    }


def should_notify_denied_child_deletion(
    result: ConditionalBranchDeletionResult,
) -> bool:
    """Return True when branch deletion was denied and requires child notification."""
    return result is ConditionalBranchDeletionResult.DENIED


def should_send_pr_merged_notice(integration_pr_number: int | None) -> bool:
    """Return True when child issue closure should post a PR-merged notice."""
    return integration_pr_number is not None


__all__ = [
    "AutoMergePrecheckOutcome",
    "CAS_REJECTION_MARKERS",
    "PARENT_BRANCH_STALE_LABEL",
    "ParentBranchStalenessAction",
    "decide_parent_branch_staleness_action",
    "evaluate_automerge_preconditions",
    "is_parent_branch_cas_rejection",
    "should_clear_parent_branch_stale_marker",
    "should_escalate_stale_read_gate",
    "should_finalize_child_from_deletion_result",
    "should_notify_denied_child_deletion",
    "should_send_pr_merged_notice",
    "should_skip_child_review_gate",
]
