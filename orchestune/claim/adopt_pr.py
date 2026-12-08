"""Fail-closed identity checks for explicitly adopted orphaned pull requests."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from orchestune.branch_naming import branch_matches_task
from orchestune.claim.contracts import ClaimFailure, ClaimFailureReason
from orchestune.claim.workspace import ClaimWorkspace
from orchestune.forge import Forge, ForgeError
from orchestune.forge.graphql_fallback import error_detail
from orchestune.forge.issues_rest import is_graphql_unavailable
from orchestune.infra.git_cli import run_git
from orchestune.infra.process_utils import is_process_alive
from orchestune.labels import StatusLabel
from orchestune.ledger.active_codec import (
    encode_active_worktree,
)
from orchestune.ledger.active_records import ActiveWorktree
from orchestune.ledger.external_stop_receipts import matching_confirmation
from orchestune.ledger.recovery_receipts import (
    ORPHANED_PR_OPERATION,
    OrphanedPrReceipt,
    RecoveryActiveSnapshot,
    invalid_recovery_receipt_identity,
)
from orchestune.ledger.run_state import RunState
from orchestune.models import PrRecord
from orchestune.pr_link_notice import pr_matches_issue
from orchestune.pr_link_notice_trust import NoticePresence, TrustContext


def orphan_marker(claim_id: str, pr: PrRecord) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", claim_id):
        raise ValueError("Invalid claim identity")
    return f"<!-- orchestune:orphaned-pr:{claim_id}:{pr.number}:{pr.head_sha} -->"


def duplicate_marker(pr: PrRecord) -> str:
    return f"<!-- orchestune:duplicate-pr:{pr.number}:{pr.head_sha} -->"


def _adoption_reason(
    comments: Sequence[dict[str, Any]],
    marker: str | None,
    duplicate: str | None,
    trusted: Callable[[dict[str, Any]], bool],
) -> str:
    relevant = [
        comment
        for comment in comments
        if StatusLabel.BLOCKED_HUMAN_REVIEW.value in str(comment.get("body", ""))
        or "<!-- orchestune:orphaned-pr:" in str(comment.get("body", ""))
        or "<!-- orchestune:duplicate-pr:" in str(comment.get("body", ""))
    ]
    if not relevant:
        raise ValueError("Latest escalation is not a trusted matching PR notice")
    latest = relevant[-1]
    body = str(latest.get("body", ""))
    reasons = [
        reason
        for reason, value in (("orphaned-pr", marker), ("duplicate-pr", duplicate))
        if value and value in body
    ]
    if len(reasons) != 1 or not trusted(latest):
        raise ValueError("Latest escalation is not a trusted matching PR notice")
    return reasons[0]


def validate_escalation_reason(
    comments: Sequence[dict[str, Any]],
    marker: str,
    trusted: Callable[[dict[str, Any]], bool],
    *,
    duplicate: str | None = None,
) -> None:
    _adoption_reason(comments, marker, duplicate, trusted)


def validate_adoption_pr(
    prs: Sequence[PrRecord],
    issue_number: int,
    pr_number: int,
    canonical_branch: str,
    base_branch: str,
) -> PrRecord:
    """Return the unique same-repository open PR with the expected identity."""
    candidates = [
        pr
        for pr in prs
        if pr.state.upper() == "OPEN"
        and (pr.head_ref == canonical_branch or pr_matches_issue(pr, issue_number))
    ]
    if len(candidates) != 1:
        raise ValueError("Expected exactly one open PR associated with the issue")
    pr = candidates[0]
    if (
        pr.number != pr_number
        or pr.is_cross_repository is not False
        or pr.head_ref != canonical_branch
        or pr.base_ref != base_branch
        or not re.fullmatch(r"[0-9a-f]{40}", pr.head_sha)
    ):
        raise ValueError("PR identity, repository, base, or head does not match")
    return pr


@dataclass(frozen=True)
class ClaimEffects:
    """Side-effect dependencies and execution context for task claiming and adoption."""

    workspace: ClaimWorkspace
    run_state: RunState
    forge: Forge
    raw_token: str = ""
    view: Any = None
    default_base: str = "origin/main"
    observe_external: (
        Callable[[ActiveWorktree, ClaimWorkspace], tuple[str, str]] | None
    ) = None
    alive: Callable[[int | None], bool] | None = None
    git: Callable[..., Any] | None = None


def inspect_adoption(
    issue: Any,
    preflight: Any,
    number: int | None,
    effects: ClaimEffects,
) -> tuple[str, str, PrRecord]:
    if {label for label in issue.labels if label.startswith("status:")} != {
        StatusLabel.BLOCKED_HUMAN_REVIEW
    }:
        raise ValueError("Adoption requires only status:blocked-human-review")
    if number is None:
        raise ValueError("PR number is required")
    # #2065: 採用対象PRのブランチ同一性は新しい既定名で合成せず、検証済みPR
    # 自身のheadから解決する。既定prefix変更前に作られた`claude/issue-*`や
    # cloud-routineが作る`claude/`のPRも、対象Issueのタスクブランチである
    # ことをprefix非依存に確認できれば採用できる。
    prs = effects.forge.list_prs(state="open")
    target = next((pr for pr in prs if pr.number == number), None)
    if target is None or not branch_matches_task(
        target.head_ref, issue.number, preflight.subtask_id
    ):
        raise ValueError("Adopted PR head is not a task branch for this issue")
    branch = target.head_ref
    base = preflight.base_ref or effects.default_base
    base_name = base.removeprefix("refs/remotes/origin/").removeprefix("origin/")
    pr = validate_adoption_pr(prs, issue.number, number, branch, base_name)
    alive = effects.alive or is_process_alive
    git = effects.git or run_git
    validate_adoption_evidence(
        pr,
        issue.number,
        effects.workspace,
        effects.run_state,
        effects.forge,
        effects.observe_external,
        alive,
        git,
    )
    return branch, base, pr


def validate_orphan_evidence(
    state: RunState,
    repository: str,
    issue_number: int,
    pr: PrRecord,
    is_stopped: Callable[[ActiveWorktree], bool],
    *,
    allowed_claim_id: str | None = None,
) -> ActiveWorktree:
    """Validate a unique retained execution identity and freshly prove it stopped."""
    _check_active_claims(state, issue_number, allowed_claim_id)
    records = _orphan_records(state, repository, issue_number)
    if len(records) != 1:
        raise ValueError("Orphan execution evidence is missing or ambiguous")
    key, record = records[0]
    return _validate_orphan_receipt(
        key, record, repository, issue_number, pr, is_stopped
    )


def _orphan_records(
    state: RunState, repository: str, issue_number: int
) -> list[tuple[str, object]]:
    return [
        (key, record)
        for key, record in state.recovery_receipts.items()
        if (
            isinstance(record, OrphanedPrReceipt)
            and record.repository_id == repository
            and record.issue_number == issue_number
        )
        or invalid_recovery_receipt_identity(
            record,
            operation=ORPHANED_PR_OPERATION,
            repository_id=repository,
            issue_number=issue_number,
        )
    ]


def _validate_orphan_receipt(
    key: str,
    record: object,
    repository: str,
    issue_number: int,
    pr: PrRecord,
    is_stopped: Callable[[ActiveWorktree], bool],
) -> ActiveWorktree:
    try:
        if not isinstance(record, OrphanedPrReceipt):
            raise ValueError("Orphan execution evidence is invalid")
        old = record.active.value
        old.claim.validate()
        old.launch.validate()
        claim_id = old.claim.claim_id
        expected_key = f"orphaned-pr::{repository}::{issue_number}::{claim_id}"
        if (
            record.schema_version != 1
            or not claim_id
            or key != expected_key
            or old.claim.repository_id != repository
            or old.core.issue_number != issue_number
            or old.core.branch != pr.head_ref
            or record.claim_id != claim_id
            or record.pr_number != pr.number
            or record.head_sha != pr.head_sha
        ):
            raise ValueError("Orphan execution evidence does not match the PR")
        if not is_stopped(old):
            raise ValueError("Previous execution is not confirmed stopped")
    except (KeyError, TypeError) as error:
        raise ValueError("Orphan execution evidence is invalid") from error
    return old


def _check_active_claims(
    state: RunState, issue_number: int, allowed_claim_id: str | None
) -> None:
    active = [
        a
        for a in state.active_worktrees.values()
        if a.core.issue_number == issue_number
    ]
    if active and (
        len(active) != 1
        or allowed_claim_id is None
        or active[0].claim.claim_id != allowed_claim_id
    ):
        raise ValueError("An active claim still exists for the issue")


def _validate_adoption_notice_and_receipt(
    state: RunState,
    repository: str,
    issue_number: int,
    pr: PrRecord,
    forge: Forge,
    stopped: Callable[[ActiveWorktree], bool],
    allowed_claim_id: str | None,
) -> None:
    _check_active_claims(state, issue_number, allowed_claim_id)
    records = _orphan_records(state, repository, issue_number)
    old_claim_id = None
    if len(records) == 1 and isinstance(records[0][1], OrphanedPrReceipt):
        old_claim_id = records[0][1].active.value.claim.claim_id
    trust = TrustContext(forge)
    reason = _adoption_reason(
        forge.list_all_issue_comments(issue_number),
        orphan_marker(old_claim_id, pr) if old_claim_id else None,
        duplicate_marker(pr),
        lambda comment: trust.evaluate_candidate_markers([comment])[0]
        is NoticePresence.PRESENT,
    )
    if reason == "orphaned-pr" or records:
        old = validate_orphan_evidence(
            state,
            repository,
            issue_number,
            pr,
            stopped,
            allowed_claim_id=allowed_claim_id,
        )
        if reason == "orphaned-pr" and old.claim.claim_id != old_claim_id:
            raise ValueError("Orphan execution evidence does not match the notice")


def validate_adoption_evidence(
    pr: PrRecord,
    issue_number: int,
    workspace: ClaimWorkspace,
    state: RunState,
    forge: Forge,
    observe_external: Callable[[ActiveWorktree, ClaimWorkspace], tuple[str, str]]
    | None,
    alive: Callable[[int | None], bool],
    git: Callable[..., Any],
    allowed_claim_id: str | None = None,
) -> None:
    def stopped(old: ActiveWorktree) -> bool:
        if old.launch.pid is not None and alive(old.launch.pid):
            return False
        if old.launch.external_id is not None:
            status, _ = (
                observe_external(old, workspace)
                if observe_external
                else ("unknown", "unavailable")
            )
            return status == "stopped" or (
                status == "unknown"
                and matching_confirmation(state, old, workspace.repository_identity)
            )
        return old.launch.pid is not None and old.launch.started_at is not None

    _validate_adoption_notice_and_receipt(
        state,
        workspace.repository_identity,
        issue_number,
        pr,
        forge,
        stopped,
        allowed_claim_id,
    )
    tip = git(
        ["ls-remote", "--heads", "origin", f"refs/heads/{pr.head_ref}"],
        cwd=workspace.repository_root,
        check=True,
    )
    if tip.stdout.strip().split() != [pr.head_sha, f"refs/heads/{pr.head_ref}"]:
        raise ValueError("Remote branch tip does not match PR head")


def revalidate_adoption(
    active: ActiveWorktree,
    workspace: ClaimWorkspace,
    state: RunState,
    forge: Forge,
    observe_external: Callable[[ActiveWorktree, ClaimWorkspace], tuple[str, str]]
    | None,
    alive: Callable[[int | None], bool],
    git: Callable[..., Any],
) -> ClaimFailure | None:
    try:
        number, sha = active.claim.adopted_pr_number, active.claim.adopted_pr_head_sha
        if number is None or sha is None:
            raise ValueError("Adopted PR identity is missing")
        base = (
            (active.claim.base_ref or active.core.base_branch)
            .removeprefix("refs/remotes/origin/")
            .removeprefix("origin/")
        )
        pr = validate_adoption_pr(
            forge.list_prs(state="open"),
            active.core.issue_number,
            number,
            active.core.branch,
            base,
        )
        if pr.head_sha != sha:
            raise ValueError("PR head changed after adoption")
        validate_adoption_evidence(
            pr,
            active.core.issue_number,
            workspace,
            state,
            forge,
            observe_external,
            alive,
            git,
            active.claim.claim_id,
        )
    except Exception as error:  # noqa: BLE001 boundary: keep adoption revalidation fail-closed
        return ClaimFailure(
            reason=ClaimFailureReason.INVALID_RESUME,
            message=f"Adopted PR revalidation failed: {error}",
        )
    return None


def consume_adoption_receipt(
    state: RunState, reservation: ActiveWorktree
) -> dict[str, OrphanedPrReceipt]:
    """Consume only the evidence revalidated for this finalized adoption."""
    if reservation.claim.adopted_pr_number is None:
        return {}
    matching = {
        key: record
        for key, record in state.recovery_receipts.items()
        if isinstance(record, OrphanedPrReceipt)
        and record.repository_id == reservation.claim.repository_id
        and record.issue_number == reservation.core.issue_number
        and record.pr_number == reservation.claim.adopted_pr_number
        and record.head_sha == reservation.claim.adopted_pr_head_sha
    }
    for key in matching:
        del state.recovery_receipts[key]
    return matching


def revalidate_if_adopted(
    active: ActiveWorktree,
    workspace: ClaimWorkspace,
    state: RunState,
    forge: Forge,
    observe_external: Callable[[ActiveWorktree, ClaimWorkspace], tuple[str, str]]
    | None,
    alive: Callable[[int | None], bool],
    git: Callable[..., Any],
) -> ClaimFailure | None:
    if (
        active.claim.adopted_pr_number is None
        or active.claim.claim_stage == "completed"
    ):
        return None
    return revalidate_adoption(
        active, workspace, state, forge, observe_external, alive, git
    )


def verify_adopted_head(
    active: ActiveWorktree, forge: Forge, git: Callable[..., Any]
) -> None:
    number, sha = active.claim.adopted_pr_number, active.claim.adopted_pr_head_sha
    if number is None or sha is None or not active.core.worktree_path:
        raise ValueError("Adopted PR identity or worktree is missing")
    base = (
        (active.claim.base_ref or active.core.base_branch)
        .removeprefix("refs/remotes/origin/")
        .removeprefix("origin/")
    )
    pr = validate_adoption_pr(
        forge.list_prs(state="open"),
        active.core.issue_number,
        number,
        active.core.branch,
        base,
    )
    if pr.head_sha != sha:
        raise ValueError("PR head changed after adoption")
    worktree = Path(active.core.worktree_path)
    remote = git(
        ["ls-remote", "--heads", "origin", f"refs/heads/{active.core.branch}"],
        cwd=worktree,
        check=True,
    )
    if remote.stdout.strip().split() != [sha, f"refs/heads/{active.core.branch}"]:
        raise ValueError("Remote branch head changed after adoption")
    local = git(["rev-parse", "--verify", "HEAD"], cwd=worktree, check=True)
    if local.stdout.strip() != sha:
        raise ValueError("Worktree head does not match the adopted PR")


def orphan_receipt(
    active: ActiveWorktree, pr: PrRecord
) -> tuple[str, OrphanedPrReceipt]:
    """Capture the retired execution; consumers must independently check it stopped."""
    repository = active.claim.repository_id
    claim = active.claim.claim_id
    if not repository or not claim:
        raise ValueError("orphaned execution has no repository or claim identity")
    if pr.head_ref != active.core.branch or not pr.head_sha or pr.number <= 0:
        raise ValueError("orphaned PR does not match the execution")
    key = f"orphaned-pr::{repository}::{active.core.issue_number}::{claim}"
    return key, OrphanedPrReceipt(
        schema_version=1,
        operation=ORPHANED_PR_OPERATION,
        repository_id=repository,
        issue_number=active.core.issue_number,
        claim_id=claim,
        pr_number=pr.number,
        head_sha=pr.head_sha,
        active=RecoveryActiveSnapshot.from_json(encode_active_worktree(active)),
    )


_ROLLBACK_MARKERS = ("仮マージ", "差し戻", "rollback", "rolled back")
_MAX_ROLLBACK_REASON_CHARS = 240


@dataclass(frozen=True, slots=True)
class ExistingOpenPrContext:
    """Metadata for a single same-repository open PR linked to a queued issue."""

    pr_number: int
    branch: str
    head_sha: str | None = None
    rollback_reason: str | None = None
    base_ref: str = ""


def _extract_rollback_reason(forge: Any, issue_number: int) -> str | None:
    list_comments = getattr(forge, "list_all_issue_comments", None)
    if not callable(list_comments):
        return None
    try:
        comments = list_comments(issue_number)
    except (
        ForgeError,
        NotImplementedError,
        OSError,
        RuntimeError,
        ValueError,
        subprocess.SubprocessError,
    ):
        return None
    for comment in reversed(list(comments)):
        body = str(comment.get("body", "")).strip()
        if not body or not any(marker in body.lower() for marker in _ROLLBACK_MARKERS):
            continue
        lines = [line.strip() for line in body.splitlines() if line.strip()]
        reason_line = next(
            (
                ln
                for ln in lines
                if ln.startswith("理由:") or ln.lower().startswith("reason:")
            ),
            lines[0],
        )
        return reason_line[:_MAX_ROLLBACK_REASON_CHARS]
    return None


def _parse_rest_pr_record(item: dict[str, Any]) -> PrRecord | None:
    num = item.get("number")
    if not isinstance(num, int) or isinstance(num, bool):
        return None
    raw_head, raw_base = item.get("head"), item.get("base")
    head = raw_head if isinstance(raw_head, dict) else {}
    base = raw_base if isinstance(raw_base, dict) else {}
    head_repo, base_repo = head.get("repo"), base.get("repo")
    is_cross: bool | None = None
    if head_repo is None and isinstance(base_repo, dict):
        is_cross = True
    elif isinstance(head_repo, dict) and isinstance(base_repo, dict):
        is_cross = head_repo.get("full_name") != base_repo.get("full_name")
    return PrRecord(
        number=num,
        head_ref=str(head.get("ref") or ""),
        changed_files=(),
        state=str(item.get("state") or "open").upper(),
        base_ref=str(base.get("ref") or ""),
        is_cross_repository=is_cross,
        title=str(item.get("title") or ""),
        body=str(item.get("body") or ""),
        head_sha=str(head.get("sha") or ""),
        closing_references_known=False,
    )


def _list_open_prs_rest(forge: Any) -> list[PrRecord] | None:
    run = getattr(forge, "_run", None)
    if not callable(run):
        return None
    payload = run(
        [
            "gh",
            "api",
            "--paginate",
            "--slurp",
            "repos/{owner}/{repo}/pulls?state=open&per_page=100",
        ]
    )
    if not isinstance(payload, str | bytes | bytearray):
        return None
    raw = json.loads(payload)
    if not isinstance(raw, list):
        return None
    items = (
        [item for page in raw for item in page if isinstance(item, dict)]
        if all(isinstance(page, list) for page in raw)
        else [item for item in raw if isinstance(item, dict)]
    )
    return [rec for item in items if (rec := _parse_rest_pr_record(item)) is not None]


def _fetch_open_prs_for_claim(forge: Any) -> Sequence[Any] | None:
    graphql_unavailable = getattr(forge, "_graphql_unavailable", False) is True
    list_open_prs = getattr(forge, "list_open_prs", None)
    list_prs = getattr(forge, "list_prs", None)
    prs: Sequence[Any] | None = None
    if not graphql_unavailable:
        try:
            if callable(list_open_prs):
                prs = list_open_prs()
            elif callable(list_prs):
                prs = list_prs(state="open")
            else:
                return None
        except subprocess.CalledProcessError as exc:
            if not is_graphql_unavailable(error_detail(exc)):
                return None
            graphql_unavailable = True
        except (
            ForgeError,
            NotImplementedError,
            OSError,
            RuntimeError,
            ValueError,
            subprocess.SubprocessError,
        ):
            return None
    if graphql_unavailable:
        try:
            return _list_open_prs_rest(forge)
        except (
            ForgeError,
            NotImplementedError,
            OSError,
            RuntimeError,
            ValueError,
            subprocess.SubprocessError,
            json.JSONDecodeError,
        ):
            return None
    return prs


def find_existing_open_pr_for_issue(
    forge: Any,
    issue_number: int,
    *,
    subtask_id: str | None = None,
) -> ExistingOpenPrContext | None:
    """Return unique same-repo open PR metadata for `issue_number`, or None."""
    prs = _fetch_open_prs_for_claim(forge)
    if prs is None:
        return None
    matches = [
        pr
        for pr in prs
        if getattr(pr, "state", "OPEN").upper() == "OPEN"
        and getattr(pr, "is_cross_repository", None) is not True
        and getattr(pr, "head_ref", "")
        and (
            issue_number in getattr(pr, "closes_issue_numbers", ())
            or branch_matches_task(pr.head_ref, issue_number, subtask_id)
        )
    ]
    if len(matches) != 1:
        return None
    pr = matches[0]
    head_sha = getattr(pr, "head_sha", None) or None
    return ExistingOpenPrContext(
        pr_number=pr.number,
        branch=pr.head_ref,
        head_sha=head_sha,
        rollback_reason=_extract_rollback_reason(forge, issue_number),
        base_ref=getattr(pr, "base_ref", "") or "",
    )
