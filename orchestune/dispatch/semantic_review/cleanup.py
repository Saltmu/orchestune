"""Post-cycle wiring of the invalidated-attempt cleanup (#1440).

Kept out of :mod:`orchestune.dispatch.semantic_review.postcycle`: the cleanup is
its own diagnostic, so a failure here is reported next to the review pass and
never changes how an attempt's review is judged.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.semantic_review.adapters import (
    SemanticFixProgressContext,
    is_operation_stop_confirmed,
    poll_semantic_operation,
)
from orchestune.forge import Forge, ForgeAuthError
from orchestune.integrator.attempt import OpenAttempt
from orchestune.integrator.attempt_cleanup import (
    UNSETTLED_OPERATION_STATUSES,
    AttemptCleaner,
    AttemptCleanupPorts,
    CleanupClaims,
    RemoteRefPorts,
)
from orchestune.review.semantic_gate import SemanticReviewStateV1
from orchestune.review.semantic_records import is_operation_confirmed_settled

#: Poll answer for a finished job whose output branch can no longer be fetched.
_ARTIFACT_GONE = "artifact_pending"


def cleanup_invalidated_fix_artifacts(
    effects: Any,
    claims: Any,
    root: Path,
    last_polls: dict[tuple[str, str], Any],
    ctx: Any,
    nxt: SemanticReviewStateV1,
    reason: str,
) -> None:
    """Post stop-evidence notice if applicable, then remove fix branches and worktree."""
    polled = (
        last_polls.get((nxt.attempt_id, nxt.operation_id))
        if nxt.operation_id is not None
        else None
    )
    if polled is not None and getattr(polled, "confirmed_stopped", False):
        effects.note_invalidation_stop_evidence(ctx, nxt, reason, polled)
    claims.delete_fix_branches(root, nxt.attempt_id)
    cleanup_params = inspect.signature(effects.cleanup_fix_worktree).parameters
    if "state" in cleanup_params:
        extra: dict[str, Any] = {"state": nxt}
        if "trusted_terminal" in cleanup_params:
            extra["trusted_terminal"] = is_operation_confirmed_settled(
                nxt.operation_status
            )
        effects.cleanup_fix_worktree(nxt.operation_id, nxt.provider_handle, **extra)
    else:
        effects.cleanup_fix_worktree(nxt.operation_id, nxt.provider_handle)


def _settler(
    forge: Forge, repository_root: Path, poll: Callable[..., Any]
) -> Callable[[SemanticReviewStateV1, int], bool]:
    def settled(state: SemanticReviewStateV1, pr_number: int) -> bool:
        """The old job has stopped writing (polled; unknown is not settled)."""
        if state.operation_id is None or (
            state.operation_status not in UNSETTLED_OPERATION_STATUSES
        ):
            return True
        poll_kwargs: dict[str, Any] = {
            "pr_number": pr_number,
            "attempt_id": state.attempt_id,
            "operation_id": state.operation_id,
        }
        try:
            params = set(inspect.signature(poll).parameters)
        except (TypeError, ValueError):
            params = set()
        if "progress_context" in params and state.provider_handle:
            poll_kwargs["progress_context"] = SemanticFixProgressContext(
                provider_handle=state.provider_handle,
                input_sha=state.fix_input_sha or state.head_sha,
                parent_issue_number=state.parent_issue_number,
            )
        try:
            result = poll(forge, repository_root, **poll_kwargs)
        except ForgeAuthError:
            raise
        except Exception:  # noqa: BLE001 - boundary: an unknown poll result is not settled
            return False
        if is_operation_stop_confirmed(result):
            return True
        # A trusted terminal result marker with its output branch already gone
        # (the runner deletes fix branches when it saves INVALIDATED) polls as
        # RUNNING/artifact_pending: the job posted its result, so it has stopped.
        return bool(result.error_code == _ARTIFACT_GONE)

    return settled


def _can_skip_attempt_cleanup(
    open_attempts: Sequence[OpenAttempt] | None,
    ref_ports: RemoteRefPorts,
    repository_root: Path,
    parent_issue_number: int,
) -> bool:
    if open_attempts is None or len(open_attempts) != 0:
        return False
    remote_refs = ref_ports.list_refs(repository_root, parent_issue_number)
    if remote_refs is None:
        return False
    return len(remote_refs) == 0


def run_attempt_cleanup(
    config: DispatcherConfig,
    *,
    forge: Forge,
    repository_root: Path,
    worker_id: str,
    claims: Any | None = None,
    poll: Callable[..., Any] | None = None,
    refs: RemoteRefPorts | None = None,
    clock: Callable[[], datetime] | None = None,
    open_attempts: Sequence[OpenAttempt] | None = None,
) -> list[dict[str, Any]]:
    """Close invalidated attempts of ``config``'s parent; never raises (but auth).

    ``claims`` (acquire/renew/release) and ``poll`` default to the real ones.
    """
    ref_ports = refs or RemoteRefPorts()
    if _can_skip_attempt_cleanup(
        open_attempts, ref_ports, repository_root, config.parent_issue_number
    ):
        return []
    cleanup_claims = (
        CleanupClaims()
        if claims is None
        else CleanupClaims(claims.acquire, claims.renew, claims.release)
    )
    ports = AttemptCleanupPorts(
        refs=ref_ports,
        claims=cleanup_claims,
        operation_settled=_settler(
            forge, repository_root, poll or poll_semantic_operation
        ),
    )
    try:
        reports = AttemptCleaner(
            forge,
            repository_root,
            config.parent_issue_number,
            apply=config.apply,
            holder=worker_id,
            clock=clock or (lambda: datetime.now(UTC)),
            ports=ports,
        ).run()
    except ForgeAuthError:
        raise
    except Exception as error:  # noqa: BLE001 - a separate diagnostic
        return [{"status": "failed", "detail": f"{type(error).__name__}: {error}"}]
    return [report.to_dict() for report in reports]
