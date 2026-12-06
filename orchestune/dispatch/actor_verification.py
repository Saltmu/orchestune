"""#119: status:queuedラベルを付与したactorのGitHub権限を検証する（decide/act）。"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING

from orchestune.forge import Forge, GitHubForge
from orchestune.labels import StatusLabel
from orchestune.ledger.escalation import apply_human_review_escalation
from orchestune.task_metadata import TaskMetadata

if TYPE_CHECKING:
    from orchestune.dispatch.config.model import DispatcherConfig

_AUTHORIZED_PERMISSIONS = frozenset({"admin", "maintain", "write", "triage"})


@dataclass
class ActorVerificationDecision:
    task: TaskMetadata
    actor: str
    permission: str
    is_authorized: bool


def _decide_actor_verification(
    candidate_tasks: list[TaskMetadata],
    forge: Forge | None = None,
) -> list[ActorVerificationDecision]:
    """`status:queued`を付与したactorのリポジトリ権限を判定する（読み取りのみ）。

    #208: actorを特定できない・権限判定でエラーが発生したタスクは、サイクル全体を
    停止させず、安全側（未認可）として扱い次のタスクの判定を継続する。
    """
    forge = forge or GitHubForge()
    decisions = []
    for task in candidate_tasks:
        actor = ""
        try:
            actor = forge.get_label_actor(task.issue_number, StatusLabel.QUEUED)
            permission = forge.get_actor_permission(actor)
        except Exception as exc:  # noqa: BLE001 - boundary: provider permission lookup failures deny authorization
            print(
                f"Warning: actor検証に失敗しました (issue #{task.issue_number}, "
                f"actor={actor!r}): {exc}. 未認可として扱います。",
                file=sys.stderr,
            )
            permission = "none"
        decisions.append(
            ActorVerificationDecision(
                task=task,
                actor=actor,
                permission=permission,
                is_authorized=permission in _AUTHORIZED_PERMISSIONS,
            )
        )
    return decisions


def _apply_actor_verification(
    decisions: list[ActorVerificationDecision],
    config: DispatcherConfig,
) -> list[TaskMetadata]:
    """権限不足のタスクを起動候補から除外し、`config.apply`時のみ
    `status:blocked-human-review`へエスカレーションする。"""
    authorized_tasks = []
    for decision in decisions:
        if decision.is_authorized:
            authorized_tasks.append(decision.task)
            continue
        if config.apply:
            apply_human_review_escalation(
                decision.task.issue_number,
                decision.task.status_labels,
                f"actor権限検証: `status:queued`ラベルを付与したユーザー "
                f"`{decision.actor}` のリポジトリ権限は `{decision.permission}` であり、"
                f"必要な権限（triage以上）を満たしていません。\n"
                f"自動起動をスキップし、`status:blocked-human-review` に変更しました。"
                f"意図した操作であれば、権限を持つユーザーが再度 `status:queued` を"
                f"付与してください。",
                forge=config.resolved_forge,
            )
    return authorized_tasks


def format_actor_unverified_detail(actor: str, permission: str) -> str:
    """未認可 actor 判定の診断詳細文字列を生成する（API 呼び出しなし）。"""
    if actor:
        return f"actor={actor} (permission={permission}, required=triage+)"
    return "status:queued actor unverified (required=triage+)"
