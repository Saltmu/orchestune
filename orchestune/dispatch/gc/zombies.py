"""Zombie and timeout reclamation for active dispatcher worktrees."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

from orchestune.bounded_limit import exceeds_limit
from orchestune.consistency.invariants.execution import (
    DISPATCH_PRELAUNCH_ORPHAN,
    EXECUTION_TIMED_OUT,
    HANDLELESS_EXECUTION_ORPHAN,
    LOCAL_PROCESS_DEAD,
    RUN_STATE_STALE,
)
from orchestune.consistency.models import RepairCommand, RepairResult, RepairStatus
from orchestune.consistency.repairs.execution import COMMAND_RECLAIM
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.events import (
    CompletingExcludedCompletion,
    CompletionEvent,
    ExternalExecutionHeldCompletion,
    InteractiveExcludedCompletion,
    ReclaimedCompletion,
)
from orchestune.dispatch.execution_repair import (
    ReclaimPrecondition,
    command_finding_codes,
    revalidate_reclaim_preconditions,
)
from orchestune.dispatch.external_execution import (
    send_hold_to_human_review,
)
from orchestune.dispatch.gc.external_guard import fresh_external_hold
from orchestune.dispatch.gc.git import (
    backup_wip_commit,
    remove_worktree,
)
from orchestune.dispatch.launch.state import with_launch
from orchestune.infra.process_utils import is_process_alive
from orchestune.labels import StatusLabel
from orchestune.ledger.active_lifecycle import ActiveWorktreeLifecycle, lifecycle
from orchestune.ledger.escalation import apply_human_review_escalation
from orchestune.ledger.run_state import (
    ActiveWorktree,
    RunState,
    TaskReclaimRecord,
    save_run_state,
)
from orchestune.ledger.status_labels import (
    TERMINAL_ESCALATION_LABELS,
    transition_status_label,
)
from orchestune.models import PrRecord
from orchestune.task_metadata import TaskMetadata

if TYPE_CHECKING:
    from orchestune.dispatch.io_ports import GcRuntimePorts

logger = logging.getLogger(__name__)


@dataclass
class ZombieOrTimeoutReclaim:
    key: str
    active: ActiveWorktree
    subtask_id: str
    reason: str
    is_timeout: bool
    process_alive: bool
    status_labels: tuple[str, ...] = (StatusLabel.IN_PROGRESS,)
    # #512: この回収を含めた累計回収回数（1始まり）と、上限超過の判定結果。
    reclaim_count: int = 1
    escalate: bool = False
    now: float = 0.0
    finding_codes: tuple[str, ...] = ()


def _resolve_reclaim_count(run_state: RunState, issue_number: int) -> int:
    """台帳から累計回収回数（または予約分）を解決する。"""
    previous_record = run_state.task_reclaim_counts.get(issue_number)
    if previous_record is None:
        return 1
    if previous_record.pending:
        return previous_record.count
    return previous_record.count + 1


def _is_completing_or_handoff(active: ActiveWorktree) -> bool:
    """completionまたはhandoff状態（未確定の古いhandoffを含む）か判定する。"""
    return lifecycle(active) in {
        ActiveWorktreeLifecycle.COMPLETING,
        ActiveWorktreeLifecycle.HANDOFF_READY,
    }


def build_interactive_exclusion_event(
    active: ActiveWorktree,
    task: TaskMetadata | None = None,
    reason: str = "interactive claim ownership is excluded from automatic GC reclaim",
    *,
    subtask_id: str | None = None,
) -> InteractiveExcludedCompletion:
    """owner_kind=interactive の active が GC 回収から除外された診断イベントを構築する。"""
    resolved_subtask_id = subtask_id or (task.subtask_id if task else "")
    return InteractiveExcludedCompletion(
        issue_number=active.core.issue_number,
        subtask_id=resolved_subtask_id,
        reason=reason,
        owner_kind=active.claim.owner_kind,
    )


def list_unattended_interactive_claims(
    run_state: RunState,
    tasks_by_issue: Mapping[int, TaskMetadata] | None = None,
) -> list[dict]:
    """レポート・診断向けに、放置された（activeに存在する）interactive claimを列挙する。"""
    results: list[dict] = []
    for key, active in sorted(
        run_state.active_worktrees.items(), key=lambda item: item[1].core.issue_number
    ):
        if active.claim.owner_kind == "interactive":
            task = (
                tasks_by_issue.get(active.core.issue_number) if tasks_by_issue else None
            )
            results.append(
                {
                    "key": key,
                    "issue_number": active.core.issue_number,
                    "subtask_id": task.subtask_id if task else "",
                    "worktree_path": active.core.worktree_path,
                    "branch": active.core.branch,
                    "claim_id": active.claim.claim_id,
                    "reservation_kind": active.claim.reservation_kind,
                    "started_at": active.launch.started_at,
                    "reason": "interactive claim requires manual completion or inspection",
                }
            )
    return results


def _resolve_reclaim_reason(
    finding_codes: tuple[str, ...],
    *,
    timed_out: bool = False,
) -> str:
    """finding_codes とタイムアウト判定から適切な回収理由文字列を導出する。"""
    if timed_out or EXECUTION_TIMED_OUT in finding_codes:
        return "timeout exceeded"
    if (
        LOCAL_PROCESS_DEAD in finding_codes
        or HANDLELESS_EXECUTION_ORPHAN in finding_codes
    ):
        return "process disappeared"
    if DISPATCH_PRELAUNCH_ORPHAN in finding_codes:
        return "claimed but never launched"
    raise ValueError(f"unsupported reclaim findings: {finding_codes!r}")


def _build_reclaim_candidate(
    key: str,
    active: ActiveWorktree,
    active_task: TaskMetadata | None,
    finding_codes: tuple[str, ...],
    process_alive: bool,
    reclaim_count: int,
    max_task_reclaims: int,
    now: float,
) -> ZombieOrTimeoutReclaim | None:
    """判定結果からZombieOrTimeoutReclaimインスタンスを構築する。
    owner_kind=interactive の場合および完了進行中・handoff状態の場合は回収候補から除外し None を返す。
    """
    if active.claim.owner_kind == "interactive":
        return None
    if _is_completing_or_handoff(active):
        return None
    if active.launch.launch_phase == "rebasing":
        return None
    is_timeout = EXECUTION_TIMED_OUT in finding_codes
    reason = _resolve_reclaim_reason(finding_codes, timed_out=is_timeout)
    return ZombieOrTimeoutReclaim(
        key=key,
        active=active,
        subtask_id=active_task.subtask_id if active_task else "",
        reason=reason,
        is_timeout=is_timeout,
        process_alive=process_alive,
        status_labels=(
            active_task.status_labels
            if active_task is not None
            else (StatusLabel.IN_PROGRESS,)
        ),
        reclaim_count=reclaim_count,
        escalate=exceeds_limit(reclaim_count, max_task_reclaims),
        now=now,
        finding_codes=finding_codes,
    )


def _reclaim_candidate_from_command(
    command: RepairCommand,
    active_by_subject: dict[str, tuple[str, ActiveWorktree]],
    tasks_by_issue: Mapping[int, TaskMetadata],
    run_state: RunState,
    max_task_reclaims: int,
    now: float,
) -> ZombieOrTimeoutReclaim | None:
    if command.code != COMMAND_RECLAIM or command.subject_id is None:
        return None
    resolved = active_by_subject.get(command.subject_id)
    if resolved is None:
        return None
    key, active = resolved
    finding_codes = command_finding_codes(command)
    reclaim_codes = {
        DISPATCH_PRELAUNCH_ORPHAN,
        EXECUTION_TIMED_OUT,
        HANDLELESS_EXECUTION_ORPHAN,
        LOCAL_PROCESS_DEAD,
    }
    if RUN_STATE_STALE in finding_codes or not reclaim_codes.intersection(
        finding_codes
    ):
        return None
    return _build_reclaim_candidate(
        key=key,
        active=active,
        active_task=tasks_by_issue.get(active.core.issue_number),
        finding_codes=finding_codes,
        process_alive=(
            active.launch.pid is not None and LOCAL_PROCESS_DEAD not in finding_codes
        ),
        reclaim_count=_resolve_reclaim_count(run_state, active.core.issue_number),
        max_task_reclaims=max_task_reclaims,
        now=now,
    )


def _record_reclaim(
    run_state: RunState,
    reclaim: ZombieOrTimeoutReclaim,
    config: DispatcherConfig,
    open_prs: Sequence[PrRecord] | None,
    *,
    ports: GcRuntimePorts | None = None,
) -> bool:
    """#512: 回収回数の台帳（`RunState.task_reclaim_counts`）を更新し永続化する。

    PR#520レビュー2巡目対応(Codex P2): 「使う前に予約する」順序で、GitHub側の
    ラベル遷移より**先**にディスクへ書く。サイクル終端の`save_run_state`任せに
    すると、`status:queued`の露出後・保存前に落ちた場合（後続のforge呼び出しの
    例外を含む）、`run_state.json`には古い回数と古いactiveエントリだけが残る。
    次サイクルではSupervisorのstale reclaimがそのactiveエントリを破棄して
    再起動を許すため、回収が1回も数えられないまま再投入が繰り返され、断続的な障害下では
    上限を超えて起動し続けてしまう。

    永続化に失敗した場合は`False`を返し、呼び出し側は今回の回収自体を見送る
    （fail-closed。ラベルだけ`status:queued`にして回数を失うより、次サイクルで
    回収をやり直す方が安全）。逆に、書き込み成功直後・ラベル遷移前に落ちた場合は
    「回数は数えられているがIssueはstatus:in-progressのまま」となり、次サイクルで
    同じタスクが再度タイムアウト回収される（上限に対して厳しくなる方向の非対称）。

    刈り込みパラメータはサイクル終端の保存と揃える（`launch_window_seconds`を
    渡さないと既定の24時間窓で起動履歴を削り、`open_prs`を渡さないと重複起動
    判定に必要な完了履歴の保護が外れる）。
    """
    previous = run_state.task_reclaim_counts.get(reclaim.active.core.issue_number)
    # #1279: early-death・review-timeout・usage-limitの予算は回収とは別枠なので、
    # 既存エントリを更新し、置き換えて0へ戻さない（previousは復元用に無傷で残る）。
    run_state.task_reclaim_counts[reclaim.active.core.issue_number] = replace(
        previous or TaskReclaimRecord(),
        count=reclaim.reclaim_count,
        last_reclaimed_at=reclaim.now,
        pending=True,
    )
    save_fn = ports.save_run_state if ports is not None else save_run_state
    try:
        save_fn(
            run_state,
            config.run_state_path,
            now=reclaim.now,
            launch_window_seconds=config.window_seconds,
            open_prs=open_prs,
        )
    except Exception as e:  # noqa: BLE001 - 保存失敗時は回収を見送る
        if previous is None:
            run_state.task_reclaim_counts.pop(reclaim.active.core.issue_number, None)
        else:
            run_state.task_reclaim_counts[reclaim.active.core.issue_number] = previous
        print(
            f"Warning: skipping GC reclaim of issue #{reclaim.active.core.issue_number}: "
            f"failed to persist the reclaim count to {config.run_state_path}: {e} "
            "(will retry next cycle; check write access to run_state.json)",
            file=sys.stderr,
        )
        return False
    return True


def _reclaim_event(
    reclaim: ZombieOrTimeoutReclaim,
    action: Literal["gc_reclaimed", "escalated_reclaim_limit_exceeded"],
    counted: bool,
) -> ReclaimedCompletion:
    """回収結果イベントを組み立てる（`_apply_zombie_or_timeout_reclaim`の戻り値）。"""
    return ReclaimedCompletion(
        issue_number=reclaim.active.core.issue_number,
        subtask_id=reclaim.subtask_id,
        action=action,
        reason=reclaim.reason,
        # 数えない分岐（既に人間の確認待ち）では、台帳が保持している既存の
        # 回数（今回分を含まない値）をそのまま報告する。
        reclaim_count=reclaim.reclaim_count if counted else reclaim.reclaim_count - 1,
    )


def _preview_reclaim_event(reclaim: ZombieOrTimeoutReclaim) -> ReclaimedCompletion:
    already_escalated = any(
        label in reclaim.status_labels for label in TERMINAL_ESCALATION_LABELS
    )
    escalating = not already_escalated and reclaim.escalate
    return _reclaim_event(
        reclaim,
        "escalated_reclaim_limit_exceeded" if escalating else "gc_reclaimed",
        not already_escalated,
    )


def _escalate_backup_failure(
    run_state: RunState,
    reclaim: ZombieOrTimeoutReclaim,
    config: DispatcherConfig,
    backup_error: str,
    open_prs: Sequence[PrRecord] | None,
    *,
    ports: GcRuntimePorts | None = None,
) -> ReclaimedCompletion | None:
    released = False

    def _release_entry() -> None:
        nonlocal released
        released = True
        _settle_reclaim(
            run_state, reclaim, config, open_prs, release_entry=True, ports=ports
        )

    try:
        apply_human_review_escalation(
            reclaim.active.core.issue_number,
            reclaim.status_labels,
            f"タスク実行が {reclaim.reason} のためGCによる回収を試みましたが、"
            "WIPバックアップコミットの作成に失敗しました。\n"
            f"回収の累計回数が上限（max_task_reclaims={config.max_task_reclaims}）"
            f"を超えた（今回で{reclaim.reclaim_count}回目）ため、自動回収を打ち切り、"
            "status:blocked-human-reviewへ遷移しました。\n"
            "未コミットの作業データを保全するため、worktreeは削除せずに残しています: "
            f"{reclaim.active.core.worktree_path}\n"
            f"エラー詳細:\n```\n{backup_error}\n```",
            forge=config.resolved_forge,
            on_label_applied=_release_entry,
        )
    except Exception as e:  # noqa: BLE001 - 1タスクの失敗でサイクルを止めない
        print(
            f"Warning: failed to escalate the GC reclaim of issue "
            f"#{reclaim.active.core.issue_number} after a WIP backup failure: {e} "
            f"(manual action: back up worktree changes or run orchestune recover --issue {reclaim.active.core.issue_number})",
            file=sys.stderr,
        )
        if not released:
            _settle_reclaim(
                run_state, reclaim, config, open_prs, release_entry=False, ports=ports
            )
            return None
    return _reclaim_event(reclaim, "escalated_reclaim_limit_exceeded", True)


def _skip_backup_failure(
    run_state: RunState,
    reclaim: ZombieOrTimeoutReclaim,
    config: DispatcherConfig,
    backup_error: str,
    open_prs: Sequence[PrRecord] | None,
    *,
    ports: GcRuntimePorts | None = None,
) -> None:
    _settle_reclaim(
        run_state, reclaim, config, open_prs, release_entry=False, ports=ports
    )
    try:
        config.resolved_forge.add_comment(
            reclaim.active.core.issue_number,
            f"タスク実行が {reclaim.reason} のためGCによる回収を試みましたが、"
            "WIPバックアップコミットの作成に失敗しました。\n"
            "未コミットの作業データ消失を防ぐため、今回のGC回収およびworktree削除処理を"
            "一時スキップしました。\n"
            f"エラー詳細:\n```\n{backup_error}\n```",
        )
    except Exception as e:  # noqa: BLE001 - 通知の失敗で確定を巻き戻さない
        print(
            f"Warning: skipped the GC reclaim of issue "
            f"#{reclaim.active.core.issue_number} but failed to post the reason: {e}",
            file=sys.stderr,
        )


def _apply_backup_failure(
    run_state: RunState,
    reclaim: ZombieOrTimeoutReclaim,
    config: DispatcherConfig,
    escalating: bool,
    backup_error: str,
    open_prs: Sequence[PrRecord] | None = None,
    *,
    ports: GcRuntimePorts | None = None,
) -> ReclaimedCompletion | None:
    """WIPバックアップコミットの作成に失敗した場合の後始末。"""
    if escalating:
        return _escalate_backup_failure(
            run_state, reclaim, config, backup_error, open_prs, ports=ports
        )
    _skip_backup_failure(
        run_state, reclaim, config, backup_error, open_prs, ports=ports
    )
    return None


def _notify_escalated_reclaim(
    reclaim: ZombieOrTimeoutReclaim,
    config: DispatcherConfig,
    worktree_note: str,
    settle: Callable[[], None],
) -> None:
    active = reclaim.active
    reason = reclaim.reason
    apply_human_review_escalation(
        active.core.issue_number,
        reclaim.status_labels,
        f"タスク実行が {reason} のため、GCにより{worktree_note}"
        "後始末しました。\n"
        f"回収・再投入の累計回数が上限（max_task_reclaims="
        f"{config.max_task_reclaims}）を超えた"
        f"（今回で{reclaim.reclaim_count}回目）ため、"
        "status:queuedへの再投入を打ち切り、"
        "status:blocked-human-reviewへ遷移しました。\n"
        f"最後の回収理由: {reason}\n"
        "タイムアウト設定やサブタスクの粒度、実行環境を確認してください。",
        forge=config.resolved_forge,
        on_label_applied=settle,
    )


def _notify_requeued_reclaim(
    reclaim: ZombieOrTimeoutReclaim,
    config: DispatcherConfig,
    worktree_note: str,
    settle: Callable[[], None],
) -> None:
    active = reclaim.active
    reason = reclaim.reason
    stale_labels = tuple(
        label
        for label in (StatusLabel.IN_PROGRESS, StatusLabel.BLOCKED)
        if label in reclaim.status_labels
    )
    transition_status_label(
        config.resolved_forge,
        active.core.issue_number,
        StatusLabel.QUEUED,
        stale_labels,
    )
    settle()
    try:
        config.resolved_forge.add_comment(
            active.core.issue_number,
            f"タスク実行が {reason} のため、GCにより{worktree_note}"
            "タスクを再キューイング（status:queued）しました"
            f"（回収{reclaim.reclaim_count}回目 / 上限{config.max_task_reclaims}回）。",
        )
    except Exception as e:  # noqa: BLE001 - 通知の失敗で回収をやり直さない
        print(
            f"Warning: requeued issue #{active.core.issue_number} but failed to post "
            f"the GC reclaim comment: {e}",
            file=sys.stderr,
        )


def _notify_reclaim(
    reclaim: ZombieOrTimeoutReclaim,
    config: DispatcherConfig,
    worktree_note: str,
    already_escalated: bool,
    escalating: bool,
    settle: Callable[[], None],
) -> None:
    """回収結果をGitHubへ反映する（ラベル遷移とコメント）。"""
    active = reclaim.active
    reason = reclaim.reason
    if already_escalated:
        config.resolved_forge.add_comment(
            active.core.issue_number,
            f"タスク実行が {reason} のため、GCにより{worktree_note}"
            "後始末しました。既に人間の確認が必要な状態のため、"
            "status:*ラベルは変更していません。",
        )
        settle()
        return
    if escalating:
        _notify_escalated_reclaim(reclaim, config, worktree_note, settle)
        return
    _notify_requeued_reclaim(reclaim, config, worktree_note, settle)


def _mark_reclaim_for_retry(
    run_state: RunState,
    reclaim: ZombieOrTimeoutReclaim,
    config: DispatcherConfig,
    open_prs: Sequence[PrRecord] | None,
    error: BaseException,
    *,
    ports: GcRuntimePorts | None = None,
) -> None:
    """#512/PR#520レビュー7巡目対応(Codex P1): GitHubへの反映に失敗した回収を、
    次サイクルで必ず拾い直せる状態にして残す。
    """
    print(
        f"Warning: failed to apply the GC reclaim of issue "
        f"#{reclaim.active.core.issue_number} on GitHub: {error} "
        "(will retry next cycle; run gh auth status if it persists)",
        file=sys.stderr,
    )
    active = run_state.active_worktrees.get(reclaim.key)
    alive_fn = ports.is_process_alive if ports is not None else is_process_alive
    if (
        active is None
        or active.launch.started_at is None
        or alive_fn(active.launch.pid)
    ):
        return
    run_state.active_worktrees[reclaim.key] = with_launch(
        active, replace(active.launch, started_at=None)
    )
    save_fn = ports.save_run_state if ports is not None else save_run_state
    try:
        save_fn(
            run_state,
            config.run_state_path,
            now=reclaim.now,
            launch_window_seconds=config.window_seconds,
            open_prs=open_prs,
        )
    except Exception as e:  # noqa: BLE001 - ベストエフォートの後始末
        print(
            f"Warning: failed to persist the retry marker for issue "
            f"#{reclaim.active.core.issue_number}: {e}",
            file=sys.stderr,
        )


def _settle_reclaim(
    run_state: RunState,
    reclaim: ZombieOrTimeoutReclaim,
    config: DispatcherConfig,
    open_prs: Sequence[PrRecord] | None,
    *,
    release_entry: bool,
    ports: GcRuntimePorts | None = None,
) -> bool:
    """今サイクル分の回収を確定させ、その場でディスクへ書く。"""
    if (
        fresh_external_hold(
            reclaim.active,
            config,
            "timeout" if reclaim.is_timeout else "stale",
            run_state,
        )
        is not None
    ):
        return False
    record = run_state.task_reclaim_counts.get(reclaim.active.core.issue_number)
    if record is not None and record.pending:
        record.pending = False
    if release_entry:
        run_state.active_worktrees.pop(reclaim.key, None)
    save_fn = ports.save_run_state if ports is not None else save_run_state
    try:
        save_fn(
            run_state,
            config.run_state_path,
            now=reclaim.now,
            launch_window_seconds=config.window_seconds,
            open_prs=open_prs,
        )
    except Exception as e:  # noqa: BLE001 - サイクル終端の保存に委ねる
        print(
            f"Warning: failed to persist the settled GC reclaim of issue "
            f"#{reclaim.active.core.issue_number}: {e}",
            file=sys.stderr,
        )
    return True


def _stop_reclaimed_process(reclaim: ZombieOrTimeoutReclaim) -> None:
    if reclaim.active.launch.pid and reclaim.process_alive:
        try:
            os.kill(reclaim.active.launch.pid, 9)
        except Exception as error:  # noqa: BLE001 - boundary: cleanup tolerates a process that exited during the liveness check
            logger.warning("swallowed broad exception: %s", error)
            pass


def _cleanup_reclaimed_worktree(
    reclaim: ZombieOrTimeoutReclaim,
    config: DispatcherConfig | None = None,
    run_state: RunState | None = None,
    *,
    ports: GcRuntimePorts | None = None,
) -> tuple[bool, str | None]:
    """物理worktreeが存在すればWIPバックアップコミットを作成して削除する。"""
    active = reclaim.active
    if not os.path.exists(active.core.worktree_path):
        return False, None
    backup_fn = ports.backup_wip_commit if ports is not None else backup_wip_commit
    backup_error = backup_fn(
        active.core.worktree_path,
        f"WIP: backup by Orchestune GC ({reclaim.reason})",
    )
    if backup_error is not None:
        return True, backup_error
    if (
        config is not None
        and _external_hold_event(reclaim, config, run_state) is not None
    ):
        return True, "external_execution_held"
    remove_fn = ports.remove_worktree if ports is not None else remove_worktree
    remove_fn(active.core.worktree_path)
    return True, None


def _handle_reclaim_lifecycle_error(
    run_state: RunState,
    reclaim: ZombieOrTimeoutReclaim,
    config: DispatcherConfig,
    open_prs: Sequence[PrRecord] | None,
    error: BaseException,
    is_settled: Callable[[], bool],
    *,
    ports: GcRuntimePorts | None = None,
) -> bool:
    if not is_settled():
        _mark_reclaim_for_retry(
            run_state, reclaim, config, open_prs, error, ports=ports
        )
        return False
    issue_number = reclaim.active.core.issue_number
    print(
        f"Warning: applied the GC reclaim of issue "
        f"#{issue_number} but a later step failed: {error} "
        f"(run orchestune gc or orchestune recover --issue {issue_number} to inspect)",
        file=sys.stderr,
    )
    return True


def _execute_reclaim_lifecycle(
    run_state: RunState,
    reclaim: ZombieOrTimeoutReclaim,
    config: DispatcherConfig,
    open_prs: Sequence[PrRecord] | None,
    escalating: bool,
    already_escalated: bool,
    settle_once: Callable[[], None],
    is_settled: Callable[[], bool],
    *,
    ports: GcRuntimePorts | None = None,
) -> CompletionEvent | None:
    try:
        if held := _external_hold_event(reclaim, config, run_state):
            return held
        worktree_exists, backup_error = _cleanup_reclaimed_worktree(
            reclaim, config, run_state, ports=ports
        )
        if backup_error == "external_execution_held":
            return _external_hold_event(reclaim, config, run_state)
        if backup_error is not None:
            return _apply_backup_failure(
                *(run_state, reclaim, config, escalating, backup_error, open_prs),
                ports=ports,
            )
        _notify_reclaim(
            reclaim,
            config,
            _reclaimed_worktree_note(worktree_exists),
            already_escalated,
            escalating,
            settle_once,
        )
    except Exception as e:  # noqa: BLE001 - 次サイクルでの再回収へ委ねる
        if not _handle_reclaim_lifecycle_error(
            run_state, reclaim, config, open_prs, e, is_settled, ports=ports
        ):
            return None
    settle_once()
    if not is_settled():
        return _external_hold_event(reclaim, config, run_state)
    return _reclaim_event(
        reclaim,
        "escalated_reclaim_limit_exceeded" if escalating else "gc_reclaimed",
        not already_escalated,
    )


def _reclaimed_worktree_note(exists: bool) -> str:
    return (
        "作業ブランチにWIPコミットを退避した上で、"
        if exists
        else "物理worktreeが見つからなかったため、"
    )


def _external_hold_event(
    reclaim: ZombieOrTimeoutReclaim,
    config: DispatcherConfig,
    run_state: RunState | None = None,
) -> ExternalExecutionHeldCompletion | None:
    """#1154: 外部実行の停止未確認なら人間確認へ送り、保持イベントを返す。"""
    hold = fresh_external_hold(
        reclaim.active, config, "timeout" if reclaim.is_timeout else "stale", run_state
    )
    if hold is None:
        return None
    if config.apply:
        send_hold_to_human_review(hold, reclaim.status_labels, config)
    return hold.event(subtask_id=reclaim.subtask_id or "")


def _apply_zombie_or_timeout_reclaim(
    run_state: RunState,
    reclaim: ZombieOrTimeoutReclaim,
    config: DispatcherConfig,
    open_prs: Sequence[PrRecord] | None = None,
    *,
    ports: GcRuntimePorts | None = None,
) -> CompletionEvent | None:
    """decide層が判定した回収対象に基づき、安全に副作用を適用する。"""
    if _is_completing_or_handoff(reclaim.active):
        return CompletingExcludedCompletion(
            issue_number=reclaim.active.core.issue_number,
            subtask_id=reclaim.subtask_id,
            reason="task is currently completing and is excluded from automatic GC reclaim",
            owner_kind=reclaim.active.claim.owner_kind,
            completion_id=reclaim.active.completion.completion_id or "",
            completion_stage=reclaim.active.completion.completion_stage or "",
        )
    if reclaim.active.claim.owner_kind == "interactive":
        return build_interactive_exclusion_event(
            reclaim.active,
            subtask_id=reclaim.subtask_id,
        )
    return _reclaim_external_or_local(run_state, reclaim, config, open_prs, ports=ports)


def _reclaim_external_or_local(
    run_state: RunState,
    reclaim: ZombieOrTimeoutReclaim,
    config: DispatcherConfig,
    open_prs: Sequence[PrRecord] | None,
    *,
    ports: GcRuntimePorts | None = None,
) -> CompletionEvent | None:
    held_event = _external_hold_event(reclaim, config, run_state)
    if held_event is not None:
        return held_event
    already_escalated = any(
        label in reclaim.status_labels for label in TERMINAL_ESCALATION_LABELS
    )
    counted = not already_escalated
    escalating = counted and reclaim.escalate
    if not config.apply:
        return _preview_reclaim_event(reclaim)

    if counted and not _record_reclaim(
        run_state, reclaim, config, open_prs, ports=ports
    ):
        return None
    _stop_reclaimed_process(reclaim)

    settled = False

    def _settle_once() -> None:
        nonlocal settled
        if not settled:
            settled = _settle_reclaim(
                run_state, reclaim, config, open_prs, release_entry=True, ports=ports
            )

    return _execute_reclaim_lifecycle(
        run_state,
        reclaim,
        config,
        open_prs,
        escalating,
        already_escalated,
        _settle_once,
        lambda: settled,
        ports=ports,
    )


def _refresh_status_labels(
    issue_number: int,
    fallback: tuple[str, ...],
    config: DispatcherConfig,
) -> tuple[str, ...]:
    """回収適用直前に最新のstatus:*ラベルを再取得する。失敗時はfallbackを維持する。"""
    try:
        live_labels = tuple(config.resolved_forge.get_issue_labels(issue_number))
    except Exception as exc:  # noqa: BLE001 - 取得失敗時は既存スナップショットを維持し、外部保持側はfail-closed検証する
        logger.warning(
            "failed to refresh live status labels for issue #%s: %s",
            issue_number,
            exc,
        )
        return fallback
    live_status = tuple(label for label in live_labels if label.startswith("status:"))
    return live_status if live_status else fallback


def _refresh_reclaim(
    run_state: RunState,
    reclaim: ZombieOrTimeoutReclaim,
    config: DispatcherConfig,
    precondition: ReclaimPrecondition,
) -> ZombieOrTimeoutReclaim:
    issue_number = precondition.active.core.issue_number
    reclaim_count = _resolve_reclaim_count(run_state, issue_number)
    status_labels = _refresh_status_labels(issue_number, reclaim.status_labels, config)
    return ZombieOrTimeoutReclaim(
        key=reclaim.key,
        active=precondition.active,
        subtask_id=reclaim.subtask_id,
        reason=_resolve_reclaim_reason(
            reclaim.finding_codes,
            timed_out=precondition.timed_out,
        ),
        is_timeout=precondition.timed_out,
        process_alive=precondition.process_alive,
        status_labels=status_labels,
        reclaim_count=reclaim_count,
        escalate=exceeds_limit(reclaim_count, config.max_task_reclaims),
        now=precondition.observed_at,
        finding_codes=reclaim.finding_codes,
    )


def _skipped_reclaim(command: RepairCommand, diagnostic: str) -> RepairResult:
    return RepairResult(
        command=command,
        status=RepairStatus.SKIPPED,
        diagnostics=(diagnostic,),
    )


def _handle_interactive_reclaim_exclusion(
    command: RepairCommand,
    reclaim: ZombieOrTimeoutReclaim,
    event_sink: Callable[[CompletionEvent], None] | None,
) -> RepairResult:
    exclusion_event = build_interactive_exclusion_event(
        reclaim.active,
        subtask_id=reclaim.subtask_id,
    )
    if event_sink is not None:
        event_sink(exclusion_event)
    return RepairResult(
        command=command,
        status=RepairStatus.SKIPPED,
        diagnostics=(
            "interactive claim ownership is excluded from automatic GC reclaim",
        ),
    )


def _apply_validated_reclaim(
    command: RepairCommand,
    run_state: RunState,
    reclaim: ZombieOrTimeoutReclaim,
    precondition: ReclaimPrecondition,
    config: DispatcherConfig,
    open_prs: Sequence[PrRecord] | None,
    event_sink: Callable[[CompletionEvent], None] | None,
    *,
    ports: GcRuntimePorts | None = None,
) -> RepairResult:
    refreshed = _refresh_reclaim(run_state, reclaim, config, precondition)
    event = _apply_zombie_or_timeout_reclaim(
        run_state, refreshed, config, open_prs, ports=ports
    )
    if event is not None and event_sink is not None:
        event_sink(event)
    if isinstance(event, ExternalExecutionHeldCompletion):
        return RepairResult(
            command=command,
            status=RepairStatus.SKIPPED,
            diagnostics=("external execution is not confirmed stopped; slot held",),
        )
    return RepairResult(
        command=command,
        status=RepairStatus.APPLIED if event is not None else RepairStatus.SKIPPED,
        diagnostics=(
            ()
            if event is not None
            else ("reclaim deferred by existing safety boundary",)
        ),
    )


def _handle_completing_reclaim_exclusion(
    command: RepairCommand,
    reclaim: ZombieOrTimeoutReclaim,
    event_sink: Callable[[CompletionEvent], None] | None,
) -> RepairResult:
    if event_sink is not None:
        event_sink(
            CompletingExcludedCompletion(
                issue_number=reclaim.active.core.issue_number,
                subtask_id=reclaim.subtask_id,
                reason="task is currently completing and is excluded from automatic GC reclaim",
                owner_kind=reclaim.active.claim.owner_kind,
                completion_id=reclaim.active.completion.completion_id or "",
                completion_stage=reclaim.active.completion.completion_stage or "",
            )
        )
    return RepairResult(
        command=command,
        status=RepairStatus.SKIPPED,
        diagnostics=("completing task is excluded from automatic GC reclaim",),
    )


def execute_reclaim_repair_command(
    command: RepairCommand,
    run_state: RunState,
    reclaim: ZombieOrTimeoutReclaim,
    config: DispatcherConfig,
    open_prs: Sequence[PrRecord] | None = None,
    *,
    held_worktree_paths: frozenset[str] = frozenset(),
    now: float | None = None,
    event_sink: Callable[[CompletionEvent], None] | None = None,
    ports: GcRuntimePorts | None = None,
) -> RepairResult:
    """Revalidate and apply one typed reclaim through the safe lifecycle."""
    if command.code != COMMAND_RECLAIM:
        return RepairResult(
            command=command,
            status=RepairStatus.FAILED,
            diagnostics=(f"unsupported GC repair command: {command.code}",),
        )
    if not config.apply:
        return RepairResult(command=command, status=RepairStatus.SKIPPED)
    if _is_completing_or_handoff(reclaim.active):
        return _handle_completing_reclaim_exclusion(command, reclaim, event_sink)
    if reclaim.active.claim.owner_kind == "interactive":
        return _handle_interactive_reclaim_exclusion(command, reclaim, event_sink)
    precondition = revalidate_reclaim_preconditions(
        command,
        run_state,
        key=reclaim.key,
        expected_active=reclaim.active,
        expected_finding_codes=reclaim.finding_codes,
        config=config,
        held_worktree_paths=held_worktree_paths,
        now=now,
    )
    if precondition is None:
        return _skipped_reclaim(
            command,
            f"reclaim precondition no longer holds for subject {command.subject_id}",
        )
    return _apply_validated_reclaim(
        command,
        run_state,
        reclaim,
        precondition,
        config,
        open_prs,
        event_sink,
        ports=ports,
    )
