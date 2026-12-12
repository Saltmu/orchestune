"""Local run-state cleanup for handoff-ready task reservations."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from orchestune.claim.remote_lease import list_remote_leases
from orchestune.claim.workspace import ClaimWorkspace, resolve_claim_workspace
from orchestune.dispatch.cycle.events import TokenHoldCompletion
from orchestune.dispatch.cycle.records import CompletionReceipt
from orchestune.dispatch.gc.closed_target import (
    IssueStateReader,
    apply_closed_target_items,
    closed_target_candidates,
    preview_closed_target_items,
)
from orchestune.dispatch.gc.collection import GcItemResult as GcItemResult
from orchestune.dispatch.gc.collection import GcRunResult as GcRunResult
from orchestune.dispatch.gc.collection import (
    _apply_candidate,
    _inspect_or_hold,
    _make_item,
    _read_gc_state,
)
from orchestune.dispatch.gc.handoff import (
    GcRequest,
    HandoffForge,
)
from orchestune.dispatch.gc.local_cleanup import run_local_cleanup
from orchestune.dispatch.gc.outcome_decision import _is_handoff_ready
from orchestune.dispatch.gc.policies import standalone_policies
from orchestune.dispatch.gc.policy_discovery import (
    policy_candidates,
    reclaim_completed_tokens,
)
from orchestune.dispatch.gc.unclaimed import unclaimed_completion_events
from orchestune.dispatch.phase.gc import (
    collect_expired_remote_leases,
    has_origin_remote,
    has_pending_lease_recoveries,
)
from orchestune.forge import GitHubForge
from orchestune.infra.git_cli import RemoteRefReadError
from orchestune.infra.process_utils import (
    FileLockContentionError,
    run_state_lock,
)
from orchestune.ledger.completion_reservations import (
    completion_mutation_blocked,
)
from orchestune.ledger.run_state import (
    ActiveWorktree,
    RunState,
    load_run_state_readonly,
)

logger = logging.getLogger(__name__)


def _is_standalone_gc_candidate(active: ActiveWorktree) -> bool:
    """Limit this standalone command to interactive claims.

    Dispatch-owned worktrees need TaskMetadata to record their subtask id in
    CompletedWorktree; the dispatch cycle owns that lifecycle and KPI record.
    """
    return active.claim.owner_kind == "interactive" and _is_handoff_ready(active)


def _completion_gc_candidates(
    active: dict[str, ActiveWorktree], state_path: Path
) -> list[tuple[str, ActiveWorktree]]:
    state = load_run_state_readonly(state_path)
    return [
        (key, item)
        for key, item in active.items()
        if item.claim.owner_kind == "interactive"
        and (
            item.completion.completion_id
            or item.completion.completion_handoff_ready
            or completion_mutation_blocked(state, item.core.issue_number)
        )
    ]


def _policy_items(
    events: Sequence[dict[str, Any] | TokenHoldCompletion],
) -> list[GcItemResult]:
    return [
        GcItemResult(
            key=str(
                e.issue_number
                if isinstance(e, TokenHoldCompletion)
                else e["issue_number"]
            ),
            issue_number=e.issue_number
            if isinstance(e, TokenHoldCompletion)
            else e["issue_number"],
            result=None,
            action="held"
            if isinstance(e, TokenHoldCompletion)
            or e["action"] != "completion_policy_applied"
            else "policy_applied",
            reason=e.reason
            if isinstance(e, TokenHoldCompletion)
            else e.get("reason", e["action"]),
            worktree_path="",
            worktree_action="none",
        )
        for e in events
    ]


def _gc_forge(
    candidates: list[tuple[str, ActiveWorktree]],
    state: RunState,
    forge_factory: Callable[[], HandoffForge],
) -> HandoffForge | None:
    """Build the Forge only when a handoff, policy or closed target needs it."""
    if not (
        any(_is_handoff_ready(item) for _, item in candidates)
        or policy_candidates(state)
        or closed_target_candidates(state)
    ):
        return None
    try:
        return forge_factory()
    except Exception as error:  # noqa: BLE001 - boundary: fail closed when optional Forge/workspace setup or GC execution is unavailable
        logger.warning("swallowed broad exception: %s", error)
        return None


def _issue_state_reader(forge: HandoffForge | None) -> IssueStateReader | None:
    if forge is None or not callable(getattr(forge, "get_issue_state", None)):
        return None
    return cast(IssueStateReader, forge)


def _preview(
    workspace: ClaimWorkspace,
    forge_factory: Callable[[], HandoffForge],
) -> GcRunResult:
    try:
        _, active = _read_gc_state(workspace.run_state_path)
    except (OSError, ValueError):
        return GcRunResult((), 0, (), 1)
    candidates = _completion_gc_candidates(active, workspace.run_state_path)
    state = load_run_state_readonly(workspace.run_state_path)
    forge = _gc_forge(candidates, state, forge_factory)
    policy_events = _gc_policy_events(workspace, forge, apply=False)
    items = _policy_items(
        [e for e in policy_events if str(e["issue_number"]) not in active]
    )
    closed_items = preview_closed_target_items(
        state, workspace, _issue_state_reader(forge), Path.cwd()
    )
    items.extend(closed_items)
    skipped = len(active) - len(candidates) - len(closed_items)
    for key, item in sorted(candidates):
        plan = _inspect_or_hold(item, workspace, forge)
        action = "would_release" if plan.action == "release" else "held"
        items.append(
            _make_item(key, item, action, plan.reason, plan.worktree_action, workspace)
        )
    items.extend(_remote_lease_gc_items(workspace, forge, forge_factory, apply=False))
    released_keys = [i.key for i in items if i.action == "would_release"]
    released_issues = [i.issue_number for i in items if i.action == "would_release"]
    local_cleanups = tuple(
        run_local_cleanup(
            workspace,
            forge,
            forge_factory=forge_factory,
            cwd=Path.cwd(),
            apply=False,
            exclude_keys=released_keys,
            exclude_issues=released_issues,
        )
    )
    return GcRunResult(tuple(items), skipped, (), 0, local_cleanups=local_cleanups)


def _remote_lease_gc_items(
    workspace: ClaimWorkspace,
    forge: HandoffForge | None,
    forge_factory: Callable[[], HandoffForge],
    *,
    apply: bool,
) -> list[GcItemResult]:
    repo_root = getattr(workspace, "repository_root", None)
    if repo_root is None or not has_origin_remote(repo_root):
        return []
    try:
        leases = list_remote_leases(repo_root)
    except RemoteRefReadError:
        return []
    if not leases and not has_pending_lease_recoveries(repo_root):
        return []
    active_forge = forge if forge is not None else forge_factory()
    events = collect_expired_remote_leases(repo_root, active_forge, (), apply=apply)
    return [
        GcItemResult(
            key=str(ev.get("issue_number") or ev.get("ref") or "remote_lease"),
            issue_number=int(ev.get("issue_number") or 0),
            result=None,
            action=str(ev.get("requeue_action") or ev["action"]),
            reason=str(
                ev.get("error") or ev.get("requeue_action") or "expired_remote_lease"
            ),
            worktree_path="",
            worktree_action="none",
        )
        for ev in events
    ]


def _run_state_lock_error(exc: RuntimeError) -> bool:
    return isinstance(exc.__cause__, FileLockContentionError) or (
        "another process is currently holding the lock." in str(exc)
    )


def _apply_locked(
    request: GcRequest,
    workspace: ClaimWorkspace,
    forge_factory: Callable[[], HandoffForge],
) -> GcRunResult:
    try:
        _, active = _read_gc_state(workspace.run_state_path)
    except (OSError, ValueError):
        return GcRunResult((), 0, (), 1)
    candidates = _completion_gc_candidates(active, workspace.run_state_path)
    forge = _gc_forge(
        candidates, load_run_state_readonly(workspace.run_state_path), forge_factory
    )
    # #1526: closed-target interactive claims are disjoint from completion ones.
    closed_items = apply_closed_target_items(
        workspace, _issue_state_reader(forge), request.timeout_seconds, Path.cwd()
    )
    skipped = len(active) - len(candidates) - len(closed_items)
    policy_events = _gc_policy_events(workspace, forge, apply=True)
    held_issues = {
        e["issue_number"]
        for e in policy_events
        if e["action"] == "completion_policy_hold"
    }
    items = _policy_items(
        [e for e in policy_events if str(e["issue_number"]) not in active]
    )
    items.extend(closed_items)
    items.extend(_remote_lease_gc_items(workspace, forge, forge_factory, apply=True))
    receipts: list[CompletionReceipt] = []
    result = _run_candidates(
        candidates, held_issues, request, workspace, forge, items, receipts, skipped
    )
    return _finalize_apply_result(
        result, closed_items, request, workspace, forge, forge_factory
    )


def _finalize_apply_result(
    result: GcRunResult,
    closed_items: list[GcItemResult],
    request: GcRequest,
    workspace: ClaimWorkspace,
    forge: HandoffForge | None,
    forge_factory: Callable[[], HandoffForge],
) -> GcRunResult:
    if result.exit_code != 0:
        return result
    local_cleanups = tuple(
        run_local_cleanup(
            workspace,
            forge,
            forge_factory=forge_factory,
            cwd=Path.cwd(),
            timeout_seconds=request.timeout_seconds,
            apply=True,
        )
    )
    failed = any(i.action == "failed" for i in closed_items) or any(
        c.action == "failed" for c in local_cleanups
    )
    return replace(result, exit_code=1 if failed else 0, local_cleanups=local_cleanups)


def _run_candidates(
    candidates: list[tuple[str, ActiveWorktree]],
    held_issues: set[int],
    request: GcRequest,
    workspace: ClaimWorkspace,
    forge: HandoffForge | None,
    items: list[GcItemResult],
    receipts: list[CompletionReceipt],
    skipped: int,
) -> GcRunResult:
    for key, initial in sorted(candidates):
        if initial.core.issue_number in held_issues:
            items.append(
                _make_item(
                    key, initial, "held", "completion_policy_hold", "retain", workspace
                )
            )
            continue
        exit_code, new_skipped = _apply_candidate(
            key, initial, request, workspace, forge, items, receipts
        )
        skipped += new_skipped
        if exit_code is not None:
            return GcRunResult(tuple(items), skipped, tuple(receipts), exit_code)
    items.extend(
        _policy_items(
            reclaim_completed_tokens(
                load_run_state_readonly(workspace.run_state_path),
                workspace.run_state_path,
                workspace.repository_identity,
            )
        )
    )
    return GcRunResult(tuple(items), skipped, tuple(receipts), 0)


def run_handoff_gc(
    request: GcRequest,
    *,
    forge_factory: Callable[[], HandoffForge] = GitHubForge,
) -> GcRunResult:
    """Inspect or release handoff-ready reservations from the shared local state."""
    if not math.isfinite(request.timeout_seconds) or request.timeout_seconds < 0:
        return GcRunResult((), 0, (), 2)
    try:
        workspace = resolve_claim_workspace(explicit_state_path=request.state_path)
    except Exception:  # noqa: BLE001 - boundary: fail closed when optional Forge/workspace setup or GC execution is unavailable
        return GcRunResult((), 0, (), 1)
    if not request.apply:
        return _preview(workspace, forge_factory)
    try:
        with run_state_lock(workspace.lock_path, timeout=request.timeout_seconds):
            return _apply_locked(request, workspace, forge_factory)
    except RuntimeError as exc:
        if _run_state_lock_error(exc):
            return GcRunResult((), 0, (), 22)
        return GcRunResult((), 0, (), 1)
    except Exception:  # noqa: BLE001 - boundary: fail closed when optional Forge/workspace setup or GC execution is unavailable
        return GcRunResult((), 0, (), 1)


def _gc_policy_events(
    workspace: ClaimWorkspace, forge: HandoffForge | None, *, apply: bool
) -> list[dict[str, Any]]:
    state = load_run_state_readonly(workspace.run_state_path)
    if forge is not None:
        events = standalone_policies(workspace, forge, apply=apply)
    else:
        events = [
            {
                "issue_number": r.issue_number,
                "action": "completion_policy_hold",
                "reason": "outcome_unknown",
            }
            for r in policy_candidates(state)
        ]
    observed = {event["issue_number"] for event in events}
    events.extend(
        e.to_dict()
        for e in unclaimed_completion_events(state)
        if str(e.issue_number) not in observed
    )
    return events
