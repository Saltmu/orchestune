"""Fail-closed launch and recovery for cloud implementation workers (#818)."""

from __future__ import annotations

import inspect
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast
from uuid import uuid4

from orchestune.claim.ownership import with_claim
from orchestune.dispatch.attempt_record import (
    LaunchAttempt,
    read_attempt,
    write_attempt,
)
from orchestune.dispatch.execution_profiles import resolve_task_execution_selection
from orchestune.dispatch.launch.state import (
    build_launch_record,
    launch_info_with_selection,
)
from orchestune.dispatch.recovery.counters import launch_with_recovery_counters
from orchestune.dispatch.targets import DispatchHandle, DispatchTarget
from orchestune.labels import StatusLabel
from orchestune.ledger.active_records import (
    ActiveWorktreeCore,
    ClaimInfo,
    LaunchInfo,
)
from orchestune.ledger.escalation import apply_human_review_escalation
from orchestune.ledger.run_state import (
    ActiveWorktree,
    RunState,
    attempt_was_released,
    save_run_state,
)
from orchestune.ledger.status_labels import (
    PRIMARY_STATUS_LABELS,
    TERMINAL_ESCALATION_LABELS,
    transition_status_label,
)
from orchestune.task_metadata import TaskMetadata

if TYPE_CHECKING:
    from orchestune.dispatch.config.model import DispatcherConfig
    from orchestune.dispatch.execution_profiles import ExecutionSelection
    from orchestune.forge import Forge


class LaunchOutcomeUnknown(RuntimeError):
    """Do not clean up a worktree or release quota after a possible launch."""


class LaunchPlan(Protocol):
    @property
    def task(self) -> TaskMetadata: ...

    branch_name: str
    base_branch_for_state: str


def _recovery_allowed(task: TaskMetadata, config: DispatcherConfig) -> bool:
    issue = config.resolved_forge.get_issue(task.issue_number)
    terminal = (*TERMINAL_ESCALATION_LABELS, StatusLabel.DONE, StatusLabel.NOT_NEEDED)
    return (
        issue is not None
        and issue.state == "OPEN"
        and not any(label in issue.labels for label in terminal)
    )


def active_from_attempt(
    attempt: LaunchAttempt, task: TaskMetadata, config: DispatcherConfig
) -> ActiveWorktree:
    issue = config.resolved_forge.get_issue(task.issue_number)
    task_serial = StatusLabel.FORCE_SERIAL in task.status_labels
    launch = LaunchInfo(
        pid=None,
        started_at=attempt.started_at,
        forced_serial=task_serial,
        external_id=attempt.external_id,
        external_url=attempt.external_url,
        launch_attempt_id=attempt.attempt_id,
        launch_phase=attempt.phase,
        execution_origin=(
            "dispatch_external" if attempt.external_id is not None else None
        ),
    )
    if issue is not None:
        # #1280: the same max / OR rule as a normal launch and a run-state recovery.
        launch = launch_with_recovery_counters(
            launch, issue, task_forced_serial=task_serial
        )
    launch = launch_info_with_selection(
        launch, resolve_task_execution_selection(task, config)
    )
    return build_launch_record(
        core=ActiveWorktreeCore(
            issue_number=task.issue_number,
            branch=attempt.branch,
            worktree_path=str(
                Path(config.worktree_root) / attempt.branch.replace("/", "-")
            ),
            declared_footprint=tuple(task.footprint),
            base_branch=attempt.base_branch,
        ),
        launch=launch,
    )


def _completed_claim(
    *,
    owner_kind: str,
    claim_id: str,
    base_ref: str,
    reservation_kind: str,
    repository_id: str,
    claimed_at: float,
    owner_token_digest: str,
) -> ClaimInfo:
    """Claim identity of a recovered record: completed, without a base SHA."""
    return ClaimInfo(
        owner_kind=owner_kind,
        claim_id=claim_id,
        claim_stage="completed",
        base_ref=base_ref,
        base_sha=None,
        reservation_kind=reservation_kind,
        repository_id=repository_id,
        claimed_at=claimed_at,
        owner_token_digest=owner_token_digest,
    )


@dataclass(frozen=True)
class RestoredClaimIdentity:
    """復元済みワークツリーのclaim識別（#1666）。"""

    owner_kind: str
    claim_id: str
    reservation_kind: str
    repository_id: str
    owner_token_digest: str


def _resolve_restored_active_args(
    core: ActiveWorktreeCore | None,
    launch: LaunchInfo | None,
    claim: RestoredClaimIdentity | None,
    kwargs: dict[str, Any],
) -> tuple[ActiveWorktreeCore, LaunchInfo, RestoredClaimIdentity]:
    if core is None:
        core = ActiveWorktreeCore(
            issue_number=kwargs.pop("issue_number"),
            branch=kwargs.pop("branch"),
            worktree_path=kwargs.pop("worktree_path"),
            declared_footprint=tuple(kwargs.pop("footprint")),
            base_branch=kwargs.pop("base_branch"),
        )
    if launch is None:
        launch = LaunchInfo(
            recompute_count=kwargs.pop("recompute_count", 0),
            forced_serial=kwargs.pop("forced_serial", False),
            external_id=kwargs.pop("external_id", None),
            external_url=kwargs.pop("external_url", None),
            profile=kwargs.pop("profile", None),
            model=kwargs.pop("model", None),
            reasoning_effort=kwargs.pop("reasoning_effort", None),
            selection_reason=kwargs.pop("selection_reason", None),
            execution_origin=kwargs.pop("execution_origin", None),
            observed_pr_number=kwargs.pop("observed_pr_number", None),
        )
    if claim is None:
        claim = RestoredClaimIdentity(
            owner_kind=kwargs.pop("owner_kind"),
            claim_id=kwargs.pop("claim_id"),
            reservation_kind=kwargs.pop("reservation_kind"),
            repository_id=kwargs.pop("repository_id"),
            owner_token_digest=kwargs.pop("owner_token_digest"),
        )
    if kwargs:
        unexpected = ", ".join(sorted(kwargs))
        raise TypeError(
            f"restored_active_record() got unexpected keyword argument(s): {unexpected}"
        )
    return core, launch, claim


def restored_active_record(
    core: ActiveWorktreeCore | None = None,
    launch: LaunchInfo | None = None,
    claim: RestoredClaimIdentity | None = None,
    **kwargs: Any,
) -> ActiveWorktree:
    """Construct a non-resumable record recovered without an owner secret."""
    resolved_core, resolved_launch, resolved_claim = _resolve_restored_active_args(
        core, launch, claim, kwargs
    )
    return build_launch_record(
        core=resolved_core,
        launch=resolved_launch,
        claim=_completed_claim(
            owner_kind=resolved_claim.owner_kind,
            claim_id=resolved_claim.claim_id,
            base_ref=resolved_core.base_branch,
            reservation_kind=resolved_claim.reservation_kind,
            repository_id=resolved_claim.repository_id,
            claimed_at=0.0,
            owner_token_digest=resolved_claim.owner_token_digest,
        ),
    )


def _recovered_active_from_attempt(
    attempt: LaunchAttempt, task: TaskMetadata, config: DispatcherConfig
) -> ActiveWorktree:
    """Restore a cloud handle without granting ownership of an absent claim."""
    claim_id = f"recovered-{attempt.attempt_id}"
    return with_claim(
        active_from_attempt(attempt, task, config),
        _completed_claim(
            owner_kind="dispatch",
            claim_id=claim_id,
            base_ref=attempt.base_branch,
            reservation_kind="footprint",
            repository_id=str(config.run_state_path.resolve().parent),
            claimed_at=attempt.started_at,
            owner_token_digest=sha256(
                f"recovered-unverifiable:{claim_id}".encode()
            ).hexdigest(),
        ),
    )


def _hold(task: TaskMetadata, config: DispatcherConfig, reason: str) -> None:
    print(
        f"Holding cloud launch for issue #{task.issue_number}: {reason}",
        file=sys.stderr,
    )
    labels = config.resolved_forge.get_issue_labels(task.issue_number)
    if StatusLabel.BLOCKED_HUMAN_REVIEW not in labels:
        apply_human_review_escalation(
            task.issue_number,
            labels,
            f"クラウド起動試行を保留しました: {reason}。既存実行の照合・終了確認が必要です。"
            " queuedへの変更だけでは再起動しません。",
            forge=config.resolved_forge,
        )


def _lookup_attempt(
    attempt: LaunchAttempt, task: TaskMetadata, config: DispatcherConfig
) -> LaunchAttempt:
    target = config.dispatch_target
    assert target is not None
    if attempt.phase == "unknown" and target.launch_capabilities.lookup_by_attempt:
        handle = target.lookup_launch_attempt(attempt.attempt_id)
        if handle is not None and handle.external_id:
            resolved = replace(
                attempt,
                phase="launched",
                external_id=handle.external_id,
                external_url=handle.external_url,
            )
            write_attempt(
                config.resolved_forge, task.issue_number, resolved, expected=attempt
            )
            return resolved
    return attempt


def _adopt_confirmed_attempt(
    attempt: LaunchAttempt,
    task: TaskMetadata,
    config: DispatcherConfig,
    existing: ActiveWorktree,
) -> ActiveWorktree:
    """確認済みattemptから新規`ActiveWorktree`を組み立てる。

    #943レビュー対応(Codex P1, round3): `existing`（claim_task由来の
    プレースホルダー）がある場合、`active_from_attempt`は持たないclaim由来の
    所有権・予約範囲（`owner_kind`/`claim_id`/`reservation_kind`。footprintが
    空のissueは`reservation_kind="repository"`＝全面予約になり得る）を
    引き継ぐ。引き継がないと全面予約が既定の"footprint"へ黙って縮小し、
    以後の同時実行排他が緩んでしまう。
    """
    return with_claim(active_from_attempt(attempt, task, config), existing.claim)


def _load_or_recover_active(
    attempt: LaunchAttempt,
    task: TaskMetadata,
    state: RunState,
    config: DispatcherConfig,
) -> ActiveWorktree:
    key = str(task.issue_number)
    existing = state.active_worktrees.get(key)
    if existing is None:
        existing = _recovered_active_from_attempt(attempt, task, config)
        state.active_worktrees[key] = existing
    return existing


def reconcile_attempt(
    attempt: LaunchAttempt,
    task: TaskMetadata,
    state: RunState,
    config: DispatcherConfig,
) -> bool:
    """True means the journal consumed the task; never launch it as queued."""
    if attempt_was_released(state, task.issue_number, attempt.attempt_id):
        return True
    if not _recovery_allowed(task, config):
        return True
    target = config.dispatch_target
    if target is None or attempt.target != target.target_name:
        _hold(task, config, f"attempt {attempt.attempt_id}: provider changed")
        return True
    if attempt.phase == "prepared":
        return False
    try:
        attempt = _lookup_attempt(attempt, task, config)
    except Exception as exc:  # noqa: BLE001 - boundary: attempt lookup failure holds the task instead of guessing launch state
        _hold(task, config, f"attempt {attempt.attempt_id}: lookup failed ({exc})")
        return True
    if attempt.phase != "launched":
        _hold(
            task,
            config,
            f"attempt {attempt.attempt_id}: unknown launch result; provider cannot reconcile",
        )
        return True
    key = str(task.issue_number)
    existing = _load_or_recover_active(attempt, task, state, config)
    # #943: dispatchの起動がclaim_task経由になったことで、実際の起動より前に
    # claim自身の予約（`launch_attempt_id`未設定のプレースホルダー）が
    # `run_state.active_worktrees`へ同期されるようになった。このプレース
    # ホルダーは別の起動に属するものではないため、既存の「別attemptに属する」
    # 拒否と区別し、確認済みのattemptで採用できるようにする
    # （`_adopt_confirmed_attempt`参照）。
    if existing.launch.launch_attempt_id is None:
        state.active_worktrees[key] = _adopt_confirmed_attempt(
            attempt, task, config, existing
        )
    elif existing.launch.launch_attempt_id != attempt.attempt_id:
        _hold(task, config, "local state belongs to a different launch attempt")
        return True
    save_run_state(
        state, config.run_state_path, launch_window_seconds=config.window_seconds
    )
    labels = config.resolved_forge.get_issue_labels(task.issue_number)
    transition_status_label(
        config.resolved_forge,
        task.issue_number,
        StatusLabel.IN_PROGRESS,
        (label for label in PRIMARY_STATUS_LABELS if label in labels),
    )
    return True


class JournaledDispatchTarget(DispatchTarget):
    """Journal immediately around the provider boundary, after worktree setup."""

    def __init__(
        self,
        target: DispatchTarget,
        attempt: LaunchAttempt,
        forge: Forge,
        commit: Callable[[], None],
    ):
        self.target = target
        self.attempt = attempt
        self.forge = forge
        self.commit = commit

    def launch(
        self,
        task: TaskMetadata,
        branch_name: str,
        worktree_path: Path,
        *,
        force_push: bool = False,
        execution_selection: ExecutionSelection | None = None,
        base_branch: str | None = None,
        launch_context: object | None = None,
    ) -> DispatchHandle:
        # #2065: claim側で解決された実際のブランチ（保持された旧ワーク
        # スペースの再claim等）にジャーナルを揃える。providerはこの
        # ブランチで起動されるため、attemptの記録も同じでなければ
        # attempt経由の復元が誤ったワークスペースを指してしまう。
        attempt = self.attempt
        if attempt.branch != branch_name:
            attempt = replace(attempt, branch=branch_name)
        unknown = replace(attempt, phase="unknown", started_at=time.time())
        # A write may have committed even if its response was lost. Preserve quota.
        self.commit()
        try:
            write_attempt(self.forge, task.issue_number, unknown, expected=self.attempt)
            handle = _invoke_launch_attempt(
                self.target,
                unknown.attempt_id,
                task,
                branch_name,
                worktree_path,
                force_push=force_push,
                execution_selection=execution_selection,
                base_branch=base_branch,
                launch_context=launch_context,
            )
            if not handle.external_id:
                raise ValueError("provider returned no execution handle")
            launched = replace(
                unknown,
                phase="launched",
                external_id=handle.external_id,
                external_url=handle.external_url,
            )
            write_attempt(self.forge, task.issue_number, launched, expected=unknown)
        except Exception as exc:
            raise LaunchOutcomeUnknown(str(exc)) from exc
        return replace(handle, launch_attempt_id=launched.attempt_id)

    def is_complete(self, handle: DispatchHandle, forge: Forge | None = None) -> bool:
        return self.target.is_complete(handle, forge=forge)

    def completion_status(
        self, handle: DispatchHandle, forge: Forge | None = None
    ) -> Literal["pending", "completed", "abandoned"]:
        return self.target.completion_status(handle, forge=forge)

    def execution_status(
        self, handle: DispatchHandle
    ) -> Literal["running", "stopped", "unknown"]:
        return self.target.execution_status(handle)


def _invoke_launch_attempt(
    target: DispatchTarget,
    attempt_id: str,
    task: TaskMetadata,
    branch_name: str,
    worktree_path: Path,
    *,
    force_push: bool,
    execution_selection: ExecutionSelection | None,
    base_branch: str | None,
    launch_context: object | None,
) -> DispatchHandle:
    kwargs: dict[str, Any] = {
        "force_push": force_push,
        "execution_selection": execution_selection,
        "base_branch": base_branch,
    }
    if launch_context is not None and _attempt_accepts_launch_context(target):
        kwargs["launch_context"] = launch_context
    return target.launch_attempt(attempt_id, task, branch_name, worktree_path, **kwargs)


def _attempt_accepts_launch_context(target: DispatchTarget) -> bool:
    try:
        signature = inspect.signature(
            cast(Callable[..., object], target.launch_attempt)
        )
    except (TypeError, ValueError):
        return False
    parameter = signature.parameters.get("launch_context")
    return parameter is not None or any(
        item.kind is inspect.Parameter.VAR_KEYWORD
        for item in signature.parameters.values()
    )


def prepare_journaled_target(
    plan: LaunchPlan,
    state: RunState,
    now: float,
    config: DispatcherConfig,
    commit: Callable[[], None],
) -> DispatchTarget | None:
    target = config.dispatch_target
    assert target is not None
    if not target.launch_capabilities.durable_attempt:
        return target
    if not _recovery_allowed(plan.task, config):
        return None
    try:
        attempt = read_attempt(config.resolved_forge, plan.task.issue_number)
    except ValueError as exc:
        _hold(plan.task, config, str(exc))
        return None
    if attempt is not None:
        if reconcile_attempt(attempt, plan.task, state, config):
            return None
        if (
            attempt.branch != plan.branch_name
            or attempt.base_branch != plan.base_branch_for_state
        ):
            _hold(plan.task, config, "prepared attempt branch changed")
            return None
    else:
        attempt = LaunchAttempt(
            str(uuid4()),
            "prepared",
            target.target_name or "unknown",
            plan.branch_name,
            plan.base_branch_for_state,
            now,
        )
        write_attempt(
            config.resolved_forge, plan.task.issue_number, attempt, expected=None
        )
    return JournaledDispatchTarget(target, attempt, config.resolved_forge, commit)
