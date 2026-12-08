"""Close invalidated Layer-2 integration attempts and clean up their temp refs (#1440, #1597).

An attempt the runner saved as ``INVALIDATED`` is never reused, yet its PR stayed
open and its ``integration/temp-parent-issue-<N>-<id>`` branch stayed on the
remote. This cleans both up, one resumable step at a time:

1. a one-time notice on the old PR (reason, old/current base, old head),
2. closing the PR (idempotent; a merged PR stops all destructive cleanup),
3. a one-time announcement of the successor attempt, once exactly one exists,
4. deleting the remote branch with a lease on the head recorded in the trusted
   ``INVALIDATED`` state.

No progress is stored. Every step is derived again each cycle from what is
observable (notice marker comment, PR state, remote ref), so an interruption
anywhere resumes at the first step still missing. Writes happen under the #1370
semantic claim, which is re-proved before each of them.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchestune.forge import Forge, ForgeAuthError
from orchestune.infra.git_cli import (
    ConditionalBranchDeletionResult as Deletion,
)
from orchestune.infra.git_cli import (
    delete_remote_branch_if_matches,
    run_git,
)
from orchestune.integrator.attempt import (
    OpenAttempt,
    find_open_attempts,
    restore_attempt,
    trusted_state_authors,
)
from orchestune.integrator.attempt_cleanup_effects import AttemptCleanupEffects
from orchestune.integrator.attempt_cleanup_plan import (
    STEP_ANNOUNCE,
    STEP_CLOSE,
    STEP_DELETE,
    STEP_NOTIFY,
    AttemptCleanupPlan,
    _Hold,
    _invalidated_kind,
    _superseded_kind,
    _Target,
)
from orchestune.integrator.semantic_claim import (
    ClaimStatus,
    PushStatus,
    acquire_semantic_claim,
    release_semantic_claim,
    renew_semantic_claim,
)
from orchestune.pr_link_notice_trust import TrustContext
from orchestune.review.semantic_gate import (
    IN_FLIGHT_OPERATION_STATUSES,
    SemanticOperationStatus,
    SemanticReviewStateV1,
)
from orchestune.worktree_ops.temp_branches import load_holds

_CLAIM_TTL_SECONDS = 300
UNSETTLED_OPERATION_STATUSES = IN_FLIGHT_OPERATION_STATUSES | {
    SemanticOperationStatus.INDETERMINATE
}
_SHA = re.compile(r"[0-9a-fA-F]{40}")


@dataclass(frozen=True)
class AttemptCleanupReport:
    """Outcome for one invalidated attempt.

    ``cleaned``: nothing left to do. ``planned``: dry run. ``pending``: held or
    unconfirmed, retried next cycle. ``blocked``: unsafe to continue, kept for a
    human. ``failed``: a step errored, retried next cycle.
    """

    status: str
    pr_number: int
    attempt_id: str
    branch: str
    done: tuple[str, ...] = ()
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self) | {"done": list(self.done)}


def _remote_refs(root: Path, pattern: str) -> dict[str, str] | None:
    try:
        result = run_git(
            ["ls-remote", "--heads", "origin", f"refs/heads/{pattern}"],
            cwd=root,
            check=False,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    refs: dict[str, str] = {}
    for line in result.stdout.splitlines():
        sha, _, ref = line.strip().partition("\t")
        if ref.startswith("refs/heads/") and _SHA.fullmatch(sha):
            refs[ref.removeprefix("refs/heads/")] = sha.lower()
    return refs


def list_remote_attempt_refs(
    root: Path, parent_issue_number: int
) -> dict[str, str] | None:
    """Remote ``integration/temp-parent-issue-<N>-<12 hex>`` branches and their tips.

    ``None`` means the remote could not be read, which is not "no branches".
    """
    prefix = f"integration/temp-parent-issue-{parent_issue_number}-"
    found = _remote_refs(root, f"{prefix}*")
    if found is None:
        return None
    shape = re.compile(rf"{re.escape(prefix)}[0-9a-f]{{12}}")
    return {name: sha for name, sha in found.items() if shape.fullmatch(name)}


def _remote_parent_tip(root: Path, parent_issue_number: int) -> str | None:
    found = _remote_refs(root, f"parent/issue-{parent_issue_number}")
    return next(iter(found.values()), None) if found else None


@dataclass(frozen=True)
class RemoteRefPorts:
    """Remote git access (replaceable for tests)."""

    list_refs: Callable[[Path, int], dict[str, str] | None] = list_remote_attempt_refs
    parent_tip: Callable[[Path, int], str | None] = _remote_parent_tip
    delete_ref: Callable[[Path, str, str], Deletion] = delete_remote_branch_if_matches


@dataclass(frozen=True)
class CleanupClaims:
    """The #1370 claim API (replaceable for tests)."""

    acquire: Callable[..., Any] = acquire_semantic_claim
    renew: Callable[..., Any] = renew_semantic_claim
    release: Callable[..., Any] = release_semantic_claim


def _operation_settled(state: SemanticReviewStateV1, _pr_number: int) -> bool:
    return (
        state.operation_id is None
        or state.operation_status not in UNSETTLED_OPERATION_STATUSES
    )


@dataclass(frozen=True)
class AttemptCleanupPorts:
    """Grouped collaborator ports for AttemptCleaner."""

    refs: RemoteRefPorts = field(default_factory=RemoteRefPorts)
    claims: CleanupClaims = field(default_factory=CleanupClaims)
    operation_settled: Callable[[SemanticReviewStateV1, int], bool] = _operation_settled


class AttemptCleaner:
    """Close and clean up every invalidated attempt of one parent."""

    def __init__(
        self,
        forge: Forge,
        repository_root: Path,
        parent_issue_number: int,
        *,
        apply: bool,
        holder: str,
        clock: Callable[[], datetime],
        ports: AttemptCleanupPorts | None = None,
        **kwargs: Any,
    ) -> None:
        refs = kwargs.pop("refs", None)
        claims = kwargs.pop("claims", None)
        operation_settled = kwargs.pop("operation_settled", None)
        if kwargs:
            unexpected = ", ".join(sorted(kwargs.keys()))
            raise TypeError(
                f"AttemptCleaner() got unexpected keyword argument(s): {unexpected}"
            )
        resolved_ports = ports or AttemptCleanupPorts()
        self._forge = forge
        self._root = repository_root
        self._parent = parent_issue_number
        self._apply = apply
        self._holder = holder
        self._clock = clock
        self._refs = refs or resolved_ports.refs
        self._claims = claims or resolved_ports.claims
        self._settled = operation_settled or resolved_ports.operation_settled
        self._trust = TrustContext(forge)
        self._authors = trusted_state_authors(forge, self._trust)
        self._plan = AttemptCleanupPlan(
            forge, parent_issue_number, self._trust, self._authors
        )
        self._effects = AttemptCleanupEffects(
            forge,
            repository_root,
            parent_issue_number,
            self._plan,
            self._refs.parent_tip,
            self._refs.delete_ref,
        )

    # -- discovery ----------------------------------------------------------------

    def run(self) -> list[AttemptCleanupReport]:
        open_attempts = self._plan.open_attempts()
        refs = self._refs.list_refs(self._root, self._parent)
        successor = self._plan.successor(open_attempts)
        reports = []
        for target in self._plan.targets(open_attempts, refs, successor is not None):
            report = self._clean(target, refs, successor)
            if report is not None:
                reports.append(report)
        return reports

    # -- one attempt ----------------------------------------------------------------

    def _apply_cleanup_steps(
        self,
        target: _Target,
        steps: list[str],
        refs: dict[str, str] | None,
        successor: OpenAttempt | None,
        kept: str,
    ) -> tuple[bool, AttemptCleanupReport | None, str, dict[str, str] | None, bool]:
        state = target.state
        was_open = target.pr.state.upper() == "OPEN"
        try:
            if steps:
                if not self._settled(state, target.pr.number):
                    raise _Hold("pending", "the old fix operation may still be running")
                self._acquire(target)
                steps, kept, refs = self._replan(target, successor)
                was_open = target.pr.state.upper() == "OPEN"
                if not steps and not kept:
                    return True, None, kept, refs, was_open
            self._carry_out(target, steps, refs, successor)
            return False, None, kept, refs, was_open
        except _Hold as hold:
            return (
                True,
                self._report(target, hold.status, hold.detail),
                kept,
                refs,
                was_open,
            )
        except ForgeAuthError:
            raise
        except Exception as error:  # noqa: BLE001 - boundary: convert cleanup operation failures into a visible retryable report
            return (
                True,
                self._report(target, "failed", f"{type(error).__name__}: {error}"),
                kept,
                refs,
                was_open,
            )
        finally:
            self._release(target)

    def _clean(
        self,
        target: _Target,
        refs: dict[str, str] | None,
        successor: OpenAttempt | None,
    ) -> AttemptCleanupReport | None:
        pr = target.pr
        if pr.state.upper() == "MERGED" or pr.merged_at:
            return self._report(
                target, "blocked", "the PR was merged; no destructive cleanup"
            )
        target.comments = self._forge.list_all_issue_comments(pr.number)
        steps, kept = self._plan.plan(target, refs, successor)
        if not steps and not kept:
            return None
        if not self._apply:
            return self._report(target, "planned", kept, done=tuple(steps))
        finished, report, kept, refs, was_open = self._apply_cleanup_steps(
            target, steps, refs, successor, kept
        )
        if finished:
            return report
        if kept:
            return self._report(target, "blocked", kept)
        if refs is None and was_open:
            return self._report(
                target,
                "pending",
                "remote refs unavailable; the branch is not cleaned yet",
            )
        return self._report(target, "cleaned", "")

    def _replan(
        self, target: _Target, successor: OpenAttempt | None
    ) -> tuple[list[str], str, dict[str, str] | None]:
        """Plan again under the claim: another cycle may have finished meanwhile,
        and a stale plan would post its one-time comments a second time."""
        current = self._forge.get_pull_request(target.pr.number)
        if current.head_ref:
            target.pr = current
        if target.pr.state.upper() == "MERGED" or target.pr.merged_at:
            raise _Hold("blocked", "the PR was merged; no destructive cleanup")
        target.comments = self._forge.list_all_issue_comments(target.pr.number)
        refs = self._refs.list_refs(self._root, self._parent)
        return (*self._plan.plan(target, refs, successor), refs)

    def _report(
        self,
        target: _Target,
        status: str,
        detail: str,
        *,
        done: tuple[str, ...] | None = None,
    ) -> AttemptCleanupReport:
        return AttemptCleanupReport(
            status,
            target.pr.number,
            target.state.attempt_id,
            target.pr.head_ref,
            tuple(target.done) if done is None else done,
            detail,
        )

    # -- claim ------------------------------------------------------------------------

    def _acquire(self, target: _Target) -> None:
        result = self._claims.acquire(
            self._root,
            parent_issue_number=self._parent,
            attempt_id=target.state.attempt_id,
            holder=self._holder,
            now=self._clock(),
            ttl_seconds=_CLAIM_TTL_SECONDS,
        )
        if result.status is not ClaimStatus.ACQUIRED or result.claim is None:
            raise _Hold(
                "pending", f"claim unavailable: {result.detail or result.status.value}"
            )
        target.claim = result.claim

    def _renew(self, target: _Target) -> None:
        assert target.claim is not None
        result = self._claims.renew(
            self._root, target.claim, now=self._clock(), ttl_seconds=_CLAIM_TTL_SECONDS
        )
        if result.status is not PushStatus.PUSHED or result.claim is None:
            target.claim = None
            raise _Hold("pending", f"claim lost: {result.detail}")
        target.claim = result.claim

    def _release(self, target: _Target) -> None:
        if target.claim is None:
            return
        try:
            self._claims.release(self._root, target.claim, now=self._clock())
        except Exception as error:  # noqa: BLE001 - cleanup: a failed claim release expires later and must be reported
            print(
                "Warning: failed to release cleanup claim for "
                f"attempt {target.state.attempt_id}; it will expire: {error}",
                file=sys.stderr,
            )
        target.claim = None

    # -- steps -------------------------------------------------------------------------

    def _carry_out(
        self,
        target: _Target,
        steps: list[str],
        refs: dict[str, str] | None,
        successor: OpenAttempt | None,
    ) -> None:
        state = target.state
        if STEP_NOTIFY in steps:
            self._renew(target)
            self._effects.post(
                target,
                _invalidated_kind(state.attempt_id),
                self._effects.notice(state, successor),
            )
            target.done.append(STEP_NOTIFY)
        if STEP_CLOSE in steps:
            self._renew(target)
            self._effects.close(target)
            target.done.append(STEP_CLOSE)
        if STEP_ANNOUNCE in steps and successor is not None:
            self._renew(target)
            self._effects.post(
                target,
                _superseded_kind(state.attempt_id, successor.pr_number),
                self._effects.announcement(state, successor),
            )
            target.done.append(STEP_ANNOUNCE)
        if STEP_DELETE in steps:
            self._renew(target)
            self._effects.delete(target)
            target.done.append(STEP_DELETE)


def _orphaned_attempt_identity_and_sha(
    attempt: OpenAttempt,
    operation_settled: Callable[[SemanticReviewStateV1, int], bool],
) -> tuple[str, str, AttemptCleanupReport | None]:
    if attempt.state is not None:
        state = attempt.state
        if not operation_settled(state, attempt.pr_number):
            return (
                state.attempt_id,
                "",
                AttemptCleanupReport(
                    "pending",
                    attempt.pr_number,
                    state.attempt_id,
                    attempt.temp_branch,
                    detail="semantic review operation may still be running",
                ),
            )
        return state.attempt_id, (state.head_sha or attempt.head_sha), None
    if attempt.remote_ci_state is not None:
        rstate = attempt.remote_ci_state
        return rstate.attempt_id, (rstate.head_sha or attempt.head_sha), None
    if (
        attempt.state_error
        and attempt.state_error != "trusted semantic review state is missing"
    ):
        blocked = AttemptCleanupReport(
            "blocked",
            attempt.pr_number,
            "",
            attempt.temp_branch,
            detail=attempt.state_error,
        )
        return "", "", blocked
    return "", attempt.head_sha, None


def _classify_deletion_result(
    attempt: OpenAttempt, attempt_id: str, result: Deletion
) -> AttemptCleanupReport:
    if result in {Deletion.DELETED, Deletion.ALREADY_ABSENT}:
        return AttemptCleanupReport(
            "cleaned",
            attempt.pr_number,
            attempt_id,
            attempt.temp_branch,
            done=(STEP_CLOSE, STEP_DELETE),
        )
    detail = (
        "lease rejected: the branch tip moved; kept"
        if result is Deletion.TIP_MISMATCH
        else "deletion denied or failed by the remote"
    )
    status = "blocked" if result is Deletion.TIP_MISMATCH else "failed"
    return AttemptCleanupReport(
        status,
        attempt.pr_number,
        attempt_id,
        attempt.temp_branch,
        done=(STEP_CLOSE,),
        detail=detail,
    )


def _delete_orphaned_branch(
    repository_root: Path,
    attempt: OpenAttempt,
    attempt_id: str,
    expected_sha: str,
    delete_ref: Callable[[Path, str, str], Deletion],
) -> AttemptCleanupReport:
    if not expected_sha:
        return AttemptCleanupReport(
            "blocked",
            attempt.pr_number,
            attempt_id,
            attempt.temp_branch,
            done=(STEP_CLOSE,),
            detail="missing head SHA; remote branch kept",
        )
    try:
        result = delete_ref(repository_root, attempt.temp_branch, expected_sha)
    except ValueError as error:
        return AttemptCleanupReport(
            "blocked",
            attempt.pr_number,
            attempt_id,
            attempt.temp_branch,
            done=(STEP_CLOSE,),
            detail=f"the recorded head is not a commit: {error}",
        )
    return _classify_deletion_result(attempt, attempt_id, result)


def _verify_pr_closed_before_delete(
    forge: Forge,
    attempt: OpenAttempt,
    attempt_id: str,
    *,
    already_closed: bool,
) -> AttemptCleanupReport | None:
    after = forge.get_pull_request(attempt.pr_number)
    after_state = getattr(after, "state", None)
    after_merged_at = getattr(after, "merged_at", None)
    merged = (isinstance(after_merged_at, str) and bool(after_merged_at)) or (
        isinstance(after_state, str) and after_state.upper() == "MERGED"
    )
    if merged:
        return AttemptCleanupReport(
            "blocked",
            attempt.pr_number,
            attempt_id,
            attempt.temp_branch,
            detail="the PR was merged; no destructive cleanup",
        )
    if isinstance(after_state, str) and after_state.upper() != "CLOSED":
        detail = (
            "the PR is no longer closed"
            if already_closed
            else "close not confirmed by the read-back"
        )
        return AttemptCleanupReport(
            "pending",
            attempt.pr_number,
            attempt_id,
            attempt.temp_branch,
            detail=detail,
        )
    return None


def _close_orphaned_pr(
    forge: Forge,
    attempt: OpenAttempt,
    attempt_id: str,
    *,
    already_closed: bool = False,
) -> AttemptCleanupReport | None:
    if not already_closed:
        forge.close_pull_request(attempt.pr_number)
    hold = _verify_pr_closed_before_delete(
        forge, attempt, attempt_id, already_closed=already_closed
    )
    if hold is not None:
        return hold
    others = [
        pr
        for pr in forge.list_prs(state="open", head=attempt.temp_branch)
        if pr.number != attempt.pr_number
    ]
    if others:
        return AttemptCleanupReport(
            "blocked",
            attempt.pr_number,
            attempt_id,
            attempt.temp_branch,
            done=(STEP_CLOSE,),
            detail="the branch is used by another open PR; kept",
        )
    return None


def _acquire_orphaned_claim(
    repository_root: Path,
    state: SemanticReviewStateV1,
    claims: CleanupClaims,
    holder: str,
    clock: Callable[[], datetime],
) -> tuple[Any | None, AttemptCleanupReport | None]:
    result = claims.acquire(
        repository_root,
        parent_issue_number=state.parent_issue_number,
        attempt_id=state.attempt_id,
        holder=holder,
        now=clock(),
        ttl_seconds=_CLAIM_TTL_SECONDS,
    )
    if result.status is not ClaimStatus.ACQUIRED or result.claim is None:
        detail = f"claim unavailable: {result.detail or result.status.value}"
        return None, AttemptCleanupReport(
            "pending", state.pr_number, state.attempt_id, "", detail=detail
        )
    return result.claim, None


def _release_orphaned_claim(
    repository_root: Path,
    claim: Any | None,
    attempt_id: str,
    claims: CleanupClaims,
    clock: Callable[[], datetime],
) -> None:
    if claim is None:
        return
    try:
        claims.release(repository_root, claim, now=clock())
    except Exception as error:  # noqa: BLE001 - cleanup: a failed claim release expires later
        print(
            f"Warning: failed to release cleanup claim for attempt {attempt_id}; "
            f"it will expire: {error}",
            file=sys.stderr,
        )


def _revalidate_claimed_attempt(
    forge: Forge,
    attempt: OpenAttempt,
    state: SemanticReviewStateV1,
    operation_settled: Callable[[SemanticReviewStateV1, int], bool],
) -> tuple[str, AttemptCleanupReport | None]:
    current_pr = forge.get_pull_request(attempt.pr_number)
    if isinstance(getattr(current_pr, "head_ref", None), str) and current_pr.head_ref:
        reloaded = restore_attempt(
            forge, TrustContext(forge), state.parent_issue_number, current_pr
        )
        rstate = reloaded.state
        if rstate is None:
            return "", AttemptCleanupReport(
                "blocked",
                attempt.pr_number,
                state.attempt_id,
                attempt.temp_branch,
                detail=reloaded.state_error or "semantic review state disappeared",
            )
        if not operation_settled(rstate, attempt.pr_number):
            return "", AttemptCleanupReport(
                "pending",
                attempt.pr_number,
                rstate.attempt_id,
                attempt.temp_branch,
                detail="semantic review operation started before cleanup",
            )
        return (rstate.head_sha or reloaded.head_sha), None
    return (state.head_sha or attempt.head_sha), None


@dataclass(frozen=True)
class _OrphanedCleanupRuntime:
    held_branches: set[str]
    delete_ref: Callable[[Path, str, str], Deletion]
    operation_settled: Callable[[SemanticReviewStateV1, int], bool]
    claims: CleanupClaims
    holder: str
    clock: Callable[[], datetime]


@dataclass
class _ClaimBox:
    claim: Any | None = None


def _renew_orphaned_claim(
    repository_root: Path,
    claim_box: _ClaimBox,
    attempt: OpenAttempt,
    attempt_id: str,
    runtime: _OrphanedCleanupRuntime,
) -> AttemptCleanupReport | None:
    if claim_box.claim is None:
        return None
    result = runtime.claims.renew(
        repository_root,
        claim_box.claim,
        now=runtime.clock(),
        ttl_seconds=_CLAIM_TTL_SECONDS,
    )
    if result.status is not PushStatus.PUSHED or result.claim is None:
        claim_box.claim = None
        return AttemptCleanupReport(
            "pending",
            attempt.pr_number,
            attempt_id,
            attempt.temp_branch,
            detail=f"claim lost: {result.detail}",
        )
    claim_box.claim = result.claim
    return None


def _run_claimed_writes(
    forge: Forge,
    repository_root: Path,
    attempt: OpenAttempt,
    attempt_id: str,
    expected_sha: str,
    claim_box: _ClaimBox,
    runtime: _OrphanedCleanupRuntime,
    *,
    already_closed: bool,
) -> AttemptCleanupReport:
    hold = _renew_orphaned_claim(
        repository_root, claim_box, attempt, attempt_id, runtime
    )
    if hold is not None:
        return hold
    hold = _close_orphaned_pr(forge, attempt, attempt_id, already_closed=already_closed)
    if hold is not None:
        return hold
    hold = _renew_orphaned_claim(
        repository_root, claim_box, attempt, attempt_id, runtime
    )
    if hold is not None:
        return hold
    return _delete_orphaned_branch(
        repository_root, attempt, attempt_id, expected_sha, runtime.delete_ref
    )


def _cleanup_failure_report(
    attempt: OpenAttempt, attempt_id: str, error: Exception
) -> AttemptCleanupReport:
    print(
        f"Warning: Failed to clean up orphaned integration PR #{attempt.pr_number}: {error}",
        file=sys.stderr,
    )
    return AttemptCleanupReport(
        "failed",
        attempt.pr_number,
        attempt_id,
        attempt.temp_branch,
        detail=f"{type(error).__name__}: {error}",
    )


def _execute_orphaned_cleanup(
    forge: Forge,
    repository_root: Path,
    attempt: OpenAttempt,
    attempt_id: str,
    expected_sha: str,
    runtime: _OrphanedCleanupRuntime,
    *,
    already_closed: bool,
) -> AttemptCleanupReport:
    claim_box = _ClaimBox()
    try:
        if attempt.state is not None:
            claim_box.claim, hold = _acquire_orphaned_claim(
                repository_root,
                attempt.state,
                runtime.claims,
                runtime.holder,
                runtime.clock,
            )
            if hold is not None:
                return hold
            expected_sha, hold = _revalidate_claimed_attempt(
                forge, attempt, attempt.state, runtime.operation_settled
            )
            if hold is not None:
                return hold
        return _run_claimed_writes(
            forge,
            repository_root,
            attempt,
            attempt_id,
            expected_sha,
            claim_box,
            runtime,
            already_closed=already_closed,
        )
    except ForgeAuthError:
        raise
    except Exception as error:  # noqa: BLE001 - boundary: convert cleanup failure into a retryable report
        return _cleanup_failure_report(attempt, attempt_id, error)
    finally:
        _release_orphaned_claim(
            repository_root, claim_box.claim, attempt_id, runtime.claims, runtime.clock
        )


def _cleanup_one_orphaned_attempt(
    forge: Forge,
    repository_root: Path,
    attempt: OpenAttempt,
    runtime: _OrphanedCleanupRuntime,
    *,
    already_closed: bool = False,
) -> AttemptCleanupReport:
    if attempt.temp_branch in runtime.held_branches:
        return AttemptCleanupReport(
            "blocked",
            attempt.pr_number,
            "",
            attempt.temp_branch,
            detail="the branch is protected by an integration hold record; kept",
        )
    attempt_id, expected_sha, early = _orphaned_attempt_identity_and_sha(
        attempt, runtime.operation_settled
    )
    if early is not None:
        return early
    return _execute_orphaned_cleanup(
        forge,
        repository_root,
        attempt,
        attempt_id,
        expected_sha,
        runtime,
        already_closed=already_closed,
    )


def _discover_closed_incomplete_attempts(
    forge: Forge,
    repository_root: Path,
    parent_issue_number: int,
    open_branches: set[str],
    list_refs: Callable[[Path, int], dict[str, str] | None],
) -> list[OpenAttempt]:
    refs = list_refs(repository_root, parent_issue_number)
    if not refs:
        return []
    trust = TrustContext(forge)
    parent_branch = f"parent/issue-{parent_issue_number}"
    closed_attempts: list[OpenAttempt] = []
    for branch in sorted(refs):
        if branch in open_branches:
            continue
        matches = [
            pr
            for pr in forge.list_prs(state="all", head=branch)
            if pr.head_ref == branch
            and pr.base_ref == parent_branch
            and pr.is_cross_repository is False
        ]
        if (
            len(matches) == 1
            and matches[0].state.upper() == "CLOSED"
            and not matches[0].merged_at
        ):
            closed_attempts.append(
                restore_attempt(forge, trust, parent_issue_number, matches[0])
            )
    return closed_attempts


def cleanup_orphaned_open_attempts(
    forge: Forge,
    repository_root: Path,
    parent_issue_number: int,
    *,
    delete_ref: Callable[[Path, str, str], Deletion] | None = None,
    list_refs: Callable[[Path, int], dict[str, str] | None] | None = None,
    operation_settled: Callable[[SemanticReviewStateV1, int], bool] | None = None,
    claims: CleanupClaims | None = None,
    holder: str = "integrator:no-done-tasks",
    clock: Callable[[], datetime] | None = None,
) -> list[AttemptCleanupReport]:
    """Close and delete orphaned temp integration PRs/branches on NO_DONE_TASKS (#2331)."""
    holds = load_holds(repository_root)
    if holds is None:
        return []
    held_branches = {
        h["temp_branch"] for h in holds if isinstance(h.get("temp_branch"), str)
    }
    open_attempts = find_open_attempts(forge, parent_issue_number)
    open_branches = {a.temp_branch for a in open_attempts}
    resolved_list_refs = list_refs or list_remote_attempt_refs
    closed_attempts = _discover_closed_incomplete_attempts(
        forge, repository_root, parent_issue_number, open_branches, resolved_list_refs
    )
    if not open_attempts and not closed_attempts:
        return []
    runtime = _OrphanedCleanupRuntime(
        held_branches=held_branches,
        delete_ref=delete_ref or delete_remote_branch_if_matches,
        operation_settled=operation_settled or _operation_settled,
        claims=claims
        or CleanupClaims(
            acquire_semantic_claim, renew_semantic_claim, release_semantic_claim
        ),
        holder=holder,
        clock=clock or (lambda: datetime.now(UTC)),
    )
    work = [(a, False) for a in open_attempts] + [(a, True) for a in closed_attempts]
    return [
        _cleanup_one_orphaned_attempt(
            forge,
            repository_root,
            attempt,
            runtime,
            already_closed=already_closed,
        )
        for attempt, already_closed in work
    ]


__all__ = [
    "AttemptCleaner",
    "AttemptCleanupPorts",
    "AttemptCleanupReport",
    "CleanupClaims",
    "RemoteRefPorts",
    "UNSETTLED_OPERATION_STATUSES",
    "cleanup_orphaned_open_attempts",
    "list_remote_attempt_refs",
]
