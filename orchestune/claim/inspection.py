"""Read-only checks shared by recovery preview and locked application."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from orchestune.claim.local_identity import (
    registered_claim_path,
    validate_claim_worktree,
)
from orchestune.claim.workspace import ClaimWorkspace, repository_identities_equal
from orchestune.infra.git_cli import inspect_worktree_status
from orchestune.infra.process_utils import is_process_alive
from orchestune.ledger.completion_reservations import completion_reservation_status
from orchestune.ledger.run_state import ActiveWorktree, RunState
from orchestune.worktree_ops.claim_marker import claim_marker_path, read_claim_marker


def inspect_claim(
    active: ActiveWorktree,
    state: RunState,
    workspace: ClaimWorkspace,
    cwd: Path,
    *,
    restore_marker: bool,
    external: bool = False,
    allow_repo_mismatch: bool = False,
) -> tuple[dict[str, Any], str | None]:
    target = registered_claim_path(active, workspace.run_state_path)
    mismatch = not repository_identities_equal(
        workspace.repository_identity, active.claim.repository_id
    )
    marker = read_claim_marker(target) if active.core.worktree_path else None
    running = bool(active.launch.pid and is_process_alive(active.launch.pid))
    diagnostics = {
        "claim_id": active.claim.claim_id,
        "owner_kind": active.claim.owner_kind,
        "claim_stage": active.claim.claim_stage,
        "worktree": active.core.worktree_path,
        "branch": active.core.branch,
        "pid": active.launch.pid,
        "running": running,
        "launch_phase": active.launch.launch_phase,
        "completion_id": active.completion.completion_id,
        "completion_stage": active.completion.completion_stage,
        "worktree_status": _worktree_status(
            target, bool(active.core.worktree_path), mismatch and allow_repo_mismatch
        ),
        "marker": "missing" if marker is None else "present",
        "worktree_action": "retain",
    }
    if mismatch and allow_repo_mismatch:
        diagnostics.update(
            repository_identity_mismatch=True,
            recorded_repository_id=active.claim.repository_id,
        )
    problem = _worktree_problem(
        active,
        workspace,
        cwd,
        restore_marker,
        external=external,
        allow_repo_mismatch=allow_repo_mismatch,
    )
    if problem is None and not restore_marker and not external:
        problem = _completion_problem(active, state)
    return diagnostics, problem


def _worktree_status(target: Path, has_path: bool, mismatch: bool) -> str:
    if not has_path or not target.exists():
        return "absent"
    if mismatch:
        return "unknown"
    return inspect_worktree_status(target).value


def _worktree_path_present(target: Path) -> bool:
    # A dangling symlink is present. Inaccessible paths must fail closed.
    try:
        target.lstat()
    except FileNotFoundError:
        return False
    return True


def _worktree_problem(
    active: ActiveWorktree,
    workspace: ClaimWorkspace,
    cwd: Path,
    restore_marker: bool,
    *,
    external: bool = False,
    allow_repo_mismatch: bool = False,
) -> str | None:
    target = registered_claim_path(active, workspace.run_state_path)
    mismatch = not repository_identities_equal(
        workspace.repository_identity, active.claim.repository_id
    )
    if mismatch and (not allow_repo_mismatch or restore_marker or external):
        return "repository identity differs"
    if external and target.is_symlink():
        return "claim worktree is a symlink"
    if active.core.worktree_path and target.resolve() in (cwd, *cwd.parents):
        return "run recovery from the primary checkout, outside the target worktree"
    if active.launch.pid and is_process_alive(active.launch.pid):
        return "agent is still running; stop it before recovery"
    if (active.launch.external_id and not external) or active.launch.launch_phase in {
        "launching",
        "unknown",
        "prepared",
    }:
        return "launch status is uncertain or external; reconcile it with the Dispatcher first"
    if mismatch:
        if active.core.worktree_path and _worktree_path_present(target):
            return (
                "repository identity differs and worktree exists; refusing to release"
            )
    elif active.core.worktree_path and target.exists():
        try:
            validate_claim_worktree(
                active, workspace.run_state_path, require_marker=False
            )
        except ValueError as error:
            return str(error)
    elif restore_marker:
        return "cannot restore a marker without a verified worktree"
    if claim_marker_path(target).is_symlink():
        return "claim marker is a symlink"
    marker = read_claim_marker(target) if active.core.worktree_path else None
    if marker and (
        marker.get("claim_id") != active.claim.claim_id
        or marker.get("branch") != active.core.branch
    ):
        return "claim marker belongs to another generation"
    return None


def _completion_problem(active: ActiveWorktree, state: RunState) -> str | None:
    try:
        status = completion_reservation_status(state, active.core.issue_number)
    except ValueError:
        return "completion state is invalid; inspect and resume completion"
    if (
        active.completion.completion_id
        and not active.completion.completion_handoff_ready
    ):
        return (
            "completion publication is unfinished; restore marker and resume complete"
        )
    if status not in {"legacy", "handed_off"}:
        return "completion reservation is unfinished; resume complete"
    return None
