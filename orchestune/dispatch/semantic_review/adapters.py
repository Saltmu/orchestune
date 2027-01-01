"""Layer-2 semantic-review I/O adapters.

The pure state machine lives in :mod:`orchestune.review.semantic_gate`.  This
module binds it to configured targets, GitHub comments, remote refs and the
shared human-escalation terminal without owning orchestration state.
"""

from __future__ import annotations

import hashlib
import inspect
import os
import re
import shutil
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.local_semantic_fix import (
    parse_local_fix_launch_id,
    verify_local_fix_exit,
)
from orchestune.dispatch.reviewer import reviewer_for_installed_vendors
from orchestune.dispatch.targets import LocalLaunchRefusedError
from orchestune.forge import Forge
from orchestune.infra.git_cli import (
    fetch_remote_branch,
    is_ancestor_commit,
    resolve_commit_sha,
    run_git,
)
from orchestune.integrator.semantic_claim import probe_claim_backend
from orchestune.issue_notice import post_notice_if_changed
from orchestune.ledger.escalation import apply_human_review_escalation
from orchestune.pr_link_notice_trust import NoticePresence, TrustContext
from orchestune.review.markers import (
    build_trigger_body,
    review_head_marker,
    review_round_marker,
    review_trigger_marker,
)
from orchestune.review.rounds import effective_lines
from orchestune.review.semantic_gate import (
    SemanticOperationStatus,
    restore_latest_fix_result,
    semantic_fix_output_branch,
)
from orchestune.review.semantic_records import is_operation_confirmed_settled
from orchestune.targets.cloud_routine import ROUTINE_TOKEN_ENV_VAR

_LOCAL_FIX_BINARIES = {
    "claude-cli": "claude",
    "codex-cli": "codex",
    "agy-cli": "agy",
    "grok-cli": "grok",
    "codex-cloud": "codex",
}
_LOCAL_UNSAFE_FIX_PROVIDERS = frozenset(
    {"claude-cli", "codex-cli", "agy-cli", "grok-cli"}
)
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(authorization)\s*[:=]\s*(?:(?:bearer|basic)\s+)?\S+|\b(token|secret|password)\s*[:=]\s*\S+"
)


@dataclass(frozen=True)
class SemanticReviewPreflightResult:
    ok: bool
    resolved_reviewer: str | None
    resolved_trigger: str
    error_code: str | None = None
    error_message: str | None = None
    notice_key: str | None = None


@dataclass(frozen=True)
class SemanticOperationResult:
    operation_id: str
    status: SemanticOperationStatus
    provider_handle: str | None = None
    trigger_comment_id: int | None = None
    input_sha: str | None = None
    output_sha: str | None = None
    completed: bool = False
    error_code: str | None = None
    progress_supported: bool = False
    progress_kind: str | None = None
    progress_token: str | None = None
    progress_error: str | None = None
    confirmed_stopped: bool = False
    stop_evidence_reason: str | None = None
    stop_evidence_launch_id: str | None = None
    stop_evidence_exited_at: str | None = None


def is_operation_stop_confirmed(result: Any) -> bool:
    """Return True when a job is confirmed stopped (terminal result or exit evidence).

    Invalid result markers are never treated as confirmed stopped.
    """
    if getattr(result, "error_code", None) == "result_marker_invalid":
        return False
    if is_operation_confirmed_settled(getattr(result, "status", None)):
        return True
    return getattr(result, "confirmed_stopped", False) is True


def _redact(value: object) -> str:
    text = _SECRET_ASSIGNMENT.sub(
        lambda m: f"{m.group(1) or m.group(2)}=<redacted>", str(value)
    )
    for key, secret in os.environ.items():
        if len(secret) >= 8 and any(
            word in key.upper() for word in ("TOKEN", "SECRET", "PASSWORD")
        ):
            text = text.replace(secret, "<redacted>")
    return text


def _preflight_error(
    code: str, reviewer: str | None, trigger: str, message: object
) -> SemanticReviewPreflightResult:
    notice = hashlib.sha256(f"{code}:{reviewer}:{trigger}".encode()).hexdigest()[:16]
    return SemanticReviewPreflightResult(
        False, reviewer, trigger, code, _redact(message), notice
    )


def _target_name(config: DispatcherConfig) -> str:
    name = getattr(config.dispatch_target, "target_name", None)
    return name if isinstance(name, str) else "local"


def _fix_provider_error(
    config: DispatcherConfig,
    provider: str,
    which_fn: Callable[[str], str | None],
) -> str | None:
    binary = _LOCAL_FIX_BINARIES.get(provider)
    if binary is not None and which_fn(binary) is None:
        return f"semantic fix provider {provider!r} requires executable {binary!r}"
    if provider in _LOCAL_UNSAFE_FIX_PROVIDERS and getattr(
        config.dispatch_target, "requires_unsafe_opt_in", False
    ):
        return f"semantic fix provider {provider!r} requires --allow-unsafe-agent-execution"
    if provider == "cloud-routine":
        token = os.environ.get(ROUTINE_TOKEN_ENV_VAR) or getattr(
            config.dispatch_target, "_routine_token", None
        )
        if not token:
            return f"semantic fix provider 'cloud-routine' requires {ROUTINE_TOKEN_ENV_VAR}=<redacted>"
    if provider == "codex-cloud":
        environment = os.environ.get("ORCHESTUNE_CODEX_CLOUD_ENV") or getattr(
            config.dispatch_target, "_environment_id", None
        )
        if not environment:
            return (
                "semantic fix provider 'codex-cloud' requires a configured environment"
            )
    if provider == "local" and config.dispatch_target is None:
        return "semantic fix provider 'local' requires a configured dispatch target"
    return None


def _backend_preflight_error(
    config: DispatcherConfig,
    target_name: str,
    which_fn: Callable[[str], str | None],
    repository_root: Path,
    reviewer: str,
    trigger: str,
) -> SemanticReviewPreflightResult | None:
    fix_provider = (
        target_name
        if config.semantic_fix_provider == "auto"
        else config.semantic_fix_provider
    )
    provider_error = _fix_provider_error(config, fix_provider, which_fn)
    if provider_error is not None:
        return _preflight_error(
            "fix_provider_unavailable", reviewer, trigger, provider_error
        )
    try:
        claim_error = probe_claim_backend(repository_root)
    except Exception as error:  # transport failure is not capability evidence  # noqa: BLE001 - boundary: transport/launch/Git uncertainty remains indeterminate and cannot duplicate work
        return _preflight_error("claim_backend_probe_failed", reviewer, trigger, error)
    if claim_error is not None:
        return _preflight_error(
            "claim_backend_unsupported", reviewer, trigger, claim_error
        )
    return None


def validate_semantic_review_preflight(
    config: DispatcherConfig,
    *,
    repository_root: Path,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> SemanticReviewPreflightResult:
    """Validate providers, trigger support and the atomic claim backend."""
    trigger = config.semantic_review_trigger
    if config.semantic_review_mode not in {"required", "advisory"}:
        return SemanticReviewPreflightResult(True, None, trigger)
    target_name = _target_name(config)
    provider = config.semantic_review_provider
    if provider not in {"auto", "claude", "codex"}:
        return _preflight_error(
            "reviewer_unresolved", None, trigger, "reviewer could not be resolved"
        )
    reviewer = reviewer_for_installed_vendors(
        cast(Literal["auto", "claude", "codex"], provider),
        target_name,
        config.reviewer_by_target,
        config.installed_review_vendors,
    )
    if reviewer is None:
        return _preflight_error(
            "reviewer_unresolved", reviewer, trigger, "reviewer could not be resolved"
        )
    if trigger == "dispatch-target":
        return _preflight_error(
            "trigger_unsupported",
            reviewer,
            trigger,
            "dispatch-target cannot correlate a launch by operation id",
        )
    backend_error = _backend_preflight_error(
        config, target_name, which_fn, repository_root, reviewer, trigger
    )
    if backend_error is not None:
        return backend_error
    return SemanticReviewPreflightResult(True, reviewer, trigger)


def _comment_id(comment: dict[str, Any]) -> int | None:
    value = comment.get("id")
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _matching_trigger_comments(
    comments: Sequence[dict[str, Any]], reviewer: str, round_number: int, head_sha: str
) -> list[dict[str, Any]]:
    required = {
        review_trigger_marker(reviewer),
        review_round_marker(round_number),
        review_head_marker(head_sha),
    }
    return [
        comment
        for comment in comments
        if isinstance(comment.get("body"), str)
        and required <= set(effective_lines(str(comment["body"])))
    ]


def trigger_semantic_review_round(
    forge: Forge,
    *,
    pr_number: int,
    attempt_id: str,
    round_number: int,
    head_sha: str,
    reviewer: str,
    reply_body: str,
) -> SemanticOperationResult:
    operation_id = f"{attempt_id[:12]}-review-{round_number}"
    matches = _matching_trigger_comments(
        forge.list_comments(pr_number), reviewer, round_number, head_sha
    )
    trust = TrustContext(forge)
    has_unknown = False
    for comment in reversed(matches):
        presence, _ = trust.evaluate_candidate_markers([comment])
        if presence is NoticePresence.PRESENT:
            return SemanticOperationResult(
                operation_id,
                SemanticOperationStatus.DISPATCHING,
                trigger_comment_id=_comment_id(comment),
                input_sha=head_sha,
            )
        if presence is NoticePresence.UNKNOWN:
            has_unknown = True
    if has_unknown:
        return SemanticOperationResult(
            operation_id,
            SemanticOperationStatus.INDETERMINATE,
            input_sha=head_sha,
            error_code="trigger_author_unknown",
        )
    created = forge.create_issue_comment(
        pr_number, build_trigger_body(reply_body, reviewer, round_number, head_sha)
    )
    return SemanticOperationResult(
        operation_id,
        SemanticOperationStatus.DISPATCHING,
        trigger_comment_id=_comment_id(created),
        input_sha=head_sha,
    )


def _fix_prompt(
    *,
    pr_number: int,
    attempt_id: str,
    operation_id: str,
    temp_branch: str,
    expected_head_sha: str,
    round_number: int,
    read_context: str = "",
) -> str:
    output_branch = semantic_fix_output_branch(operation_id)
    return (
        f"Handle semantic review round {round_number} for integration PR #{pr_number}.\n"
        f"Operation: {operation_id}; attempt: {attempt_id}; input SHA: {expected_head_sha}.\n"
        "Read every current-round finding and post one complete "
        "`orchestune-review-judgments` table to the integration PR, even with zero findings.\n"
        f"If code changes are required, push them to `{output_branch}`. "
        f"Do not push to `{temp_branch}`; Orchestune alone promotes the result.\n"
        "Prohibited operations: do not run `orchestune agent claim` or `orchestune agent complete`, "
        "do not create a pull request (gh pr create), do not push to temp branches, "
        "and do not post review trigger comments.\n"
        "Finally post the SemanticFixResultV1 marker with operation_id, input_sha, "
        "output_sha (null when unchanged), judgment_comment_id, and status, "
        "preceded by a concise one-line human summary so GitHub renders it visibly."
        + (f"\n\n{read_context}" if read_context else "")
    )


def _provider_handle(handle: object) -> str | None:
    for name in ("external_id", "external_url", "pid"):
        value = getattr(handle, name, None)
        if isinstance(value, str | int) and not isinstance(value, bool):
            return str(value)
    return None


def _launch_fix(  # noqa: PLR0913 - internal target dispatch bridge passing full binding context
    target: Any,
    prompt: str,
    operation_id: str,
    branch: str,
    pr: int,
    *,
    expected_head_sha: str | None = None,
    worktree_root: Path | None = None,
    repo_root: Path | None = None,
    parent_issue_number: int | None = None,
    attempt_id: str | None = None,
) -> Any:
    if callable(getattr(target, "fire_text_once", None)):
        return target.fire_text_once(prompt)
    if callable(getattr(target, "fire_text", None)):
        return target.fire_text(prompt)
    if callable(getattr(target, "launch_semantic_fix", None)):
        launch_fn = target.launch_semantic_fix
        params = inspect.signature(launch_fn).parameters
        kwargs: dict[str, Any] = {"operation_id": operation_id, "prompt": prompt}
        if "expected_head_sha" in params:
            kwargs["expected_head_sha"] = expected_head_sha
        if "worktree_root" in params and worktree_root is not None:
            kwargs["worktree_root"] = worktree_root
        if "repo_root" in params and repo_root is not None:
            kwargs["repo_root"] = repo_root
        if "parent_issue_number" in params and parent_issue_number is not None:
            kwargs["parent_issue_number"] = parent_issue_number
        if "pr_number" in params and pr is not None:
            kwargs["pr_number"] = pr
        if "attempt_id" in params and attempt_id is not None:
            kwargs["attempt_id"] = attempt_id
        return launch_fn(**kwargs)
    return None


def _make_fix_op_result(
    operation_id: str,
    status: SemanticOperationStatus,
    input_sha: str | None = None,
    *,
    error_code: str | None = None,
    handle: Any = None,
) -> SemanticOperationResult:
    return SemanticOperationResult(
        operation_id,
        status,
        provider_handle=_provider_handle(handle) if handle is not None else None,
        input_sha=input_sha,
        error_code=error_code,
    )


def _build_fix_prompt(
    pr: int,
    attempt: str,
    op: str,
    branch: str,
    sha: str,
    rnd: int,
    read_context: str = "",
) -> str:
    return _fix_prompt(
        pr_number=pr,
        attempt_id=attempt,
        operation_id=op,
        temp_branch=branch,
        expected_head_sha=sha,
        round_number=rnd,
        read_context=read_context,
    )


def _launch_fix_agent(  # noqa: PLR0913 - internal launch wrapper passing full binding context
    target: Any,
    prompt: str,
    operation_id: str,
    output_branch: str,
    pr_number: int,
    expected_head_sha: str,
    worktree_root: Path | None,
    repo_root: Path | None,
    parent_issue_number: int | None = None,
    attempt_id: str | None = None,
) -> SemanticOperationResult:
    try:
        handle = _launch_fix(
            target,
            prompt,
            operation_id,
            output_branch,
            pr_number,
            expected_head_sha=expected_head_sha,
            worktree_root=worktree_root,
            repo_root=repo_root,
            parent_issue_number=parent_issue_number,
            attempt_id=attempt_id,
        )
    except LocalLaunchRefusedError:
        return _make_fix_op_result(
            operation_id,
            SemanticOperationStatus.FAILED,
            expected_head_sha,
            error_code="launch_refused",
        )
    except Exception:  # an unknown launch response must never cause a second launch  # noqa: BLE001 - boundary: transport/launch/Git uncertainty remains indeterminate and cannot duplicate work
        return _make_fix_op_result(
            operation_id,
            SemanticOperationStatus.INDETERMINATE,
            expected_head_sha,
            error_code="launch_indeterminate",
        )
    if handle is None:
        return _make_fix_op_result(
            operation_id,
            SemanticOperationStatus.FAILED,
            expected_head_sha,
            error_code="fix_launch_unsupported",
        )
    return _make_fix_op_result(
        operation_id,
        SemanticOperationStatus.DISPATCHING,
        expected_head_sha,
        handle=handle,
    )


@dataclass(frozen=True)
class SemanticFixLaunchContext:
    """Repository paths and binding metadata of a local semantic-fix launch."""

    worktree_root: Path | None = None
    repo_root: Path | None = None
    parent_issue_number: int | None = None


def dispatch_semantic_fix_agent(
    target: Any,
    *,
    pr_number: int,
    attempt_id: str,
    operation_id: str,
    temp_branch: str,
    expected_head_sha: str,
    round_number: int,
    launch_context: SemanticFixLaunchContext | None = None,
    read_context: str = "",
) -> SemanticOperationResult:
    paths = launch_context or SemanticFixLaunchContext()
    output_branch = semantic_fix_output_branch(operation_id)
    prompt = _build_fix_prompt(
        pr_number,
        attempt_id,
        operation_id,
        temp_branch,
        expected_head_sha,
        round_number,
        read_context,
    )
    return _launch_fix_agent(
        target,
        prompt,
        operation_id,
        output_branch,
        pr_number,
        expected_head_sha,
        paths.worktree_root,
        paths.repo_root,
        parent_issue_number=paths.parent_issue_number,
        attempt_id=attempt_id,
    )


def _trusted_comment_bodies(
    forge: Forge, comments: Sequence[dict[str, Any]]
) -> list[str]:
    trust = TrustContext(forge)
    bodies: list[str] = []
    for comment in comments:
        body = comment.get("body")
        if not isinstance(body, str):
            continue
        presence, _ = trust.evaluate_candidate_markers([comment])
        if presence is NoticePresence.PRESENT:
            bodies.append(body)
    return bodies


def _verify_remote_fix_artifact(
    repository_root: str | Path,
    operation_id: str,
    result: Any,
) -> SemanticOperationResult:
    branch = semantic_fix_output_branch(operation_id)
    try:
        ref = fetch_remote_branch(repository_root, branch)
        tip = resolve_commit_sha(repository_root, ref)
        descends = is_ancestor_commit(repository_root, result.input_sha, ref)
    except Exception:  # noqa: BLE001 - boundary: transport/launch/Git uncertainty remains indeterminate and cannot duplicate work
        return SemanticOperationResult(
            operation_id,
            SemanticOperationStatus.RUNNING,
            input_sha=result.input_sha,
            output_sha=result.output_sha,
            error_code="artifact_pending",
        )
    if tip != result.output_sha or not descends:
        return SemanticOperationResult(
            operation_id,
            SemanticOperationStatus.INDETERMINATE,
            input_sha=result.input_sha,
            output_sha=result.output_sha,
            error_code="artifact_mismatch",
        )
    return SemanticOperationResult(
        operation_id,
        SemanticOperationStatus.COMPLETED,
        input_sha=result.input_sha,
        output_sha=result.output_sha,
        completed=True,
    )


def _worktree_fingerprint(wt_path: Path) -> str | None:
    status_res = run_git(["status", "--porcelain"], cwd=wt_path, check=False)
    head_res = run_git(["rev-parse", "HEAD"], cwd=wt_path, check=False)
    if status_res.returncode != 0 or head_res.returncode != 0:
        return None
    diff_res = run_git(["diff", "--no-ext-diff"], cwd=wt_path, check=False)
    cached_res = run_git(
        ["diff", "--cached", "--no-ext-diff"], cwd=wt_path, check=False
    )
    hasher = hashlib.sha256()
    for part in (
        head_res.stdout.strip(),
        status_res.stdout,
        diff_res.stdout,
        cached_res.stdout,
    ):
        hasher.update(part.encode())
        hasher.update(b"\0")
    for line in status_res.stdout.splitlines():
        if line.startswith("?? "):
            rel = line[3:].strip().strip('"')
            target = wt_path / rel
            if target.is_file():
                hasher.update(rel.encode() + b"\0" + target.read_bytes() + b"\0")
    return hasher.hexdigest()[:16]


def _probe_local_fix_progress(
    repository_root: str | Path,
    operation_id: str,
    *,
    worktree_root: Path | None,
    log_dir: Path | None,
) -> tuple[bool, str | None, str | None, str | None]:
    """Observe local fix progress without storing raw logs.

    Returns ``(progress_supported, progress_kind, progress_token, progress_error)``.
    """
    if worktree_root is None and log_dir is None:
        return False, None, None, None
    parts: list[str] = []
    kinds: list[str] = []
    try:
        if log_dir is not None:
            log_path = log_dir / f"semantic-fix-{operation_id}.log"
            if log_path.exists():
                size = log_path.stat().st_size
                if size > 0:
                    kinds.append("log_output")
                    parts.append(f"log:{size}")
        if worktree_root is not None:
            wt_path = worktree_root / f"semantic-fix-{operation_id}"
            if wt_path.exists():
                digest = _worktree_fingerprint(wt_path)
                if digest is not None:
                    kinds.append("worktree_diff")
                    parts.append(f"diff:{digest}")
        branch = semantic_fix_output_branch(operation_id)
        ls_res = run_git(
            ["ls-remote", "origin", f"refs/heads/{branch}"],
            cwd=Path(repository_root),
            check=False,
        )
        if ls_res.returncode == 0 and ls_res.stdout.strip():
            ref_sha = ls_res.stdout.strip().split()[0].lower()
            kinds.append("fix_ref")
            parts.append(f"ref:{ref_sha}")
    except Exception as error:  # noqa: BLE001 - boundary: fail closed on probe error
        return True, None, None, f"progress_probe_failed:{type(error).__name__}"
    if not parts:
        return True, None, None, None
    return True, "+".join(kinds), "|".join(parts), None


@dataclass(frozen=True)
class SemanticFixProgressContext:
    """Optional local paths for probing semantic-fix progress."""

    worktree_root: Path | None = None
    log_dir: Path | None = None


def _check_poll_deadline(
    operation_id: str,
    started_at: datetime | None,
    timeout_seconds: int | None,
    now: datetime | None,
) -> SemanticOperationResult | None:
    if started_at is None or timeout_seconds is None:
        return None
    current_time = now if now is not None else datetime.now(UTC)
    if current_time >= started_at + timedelta(seconds=timeout_seconds):
        return SemanticOperationResult(
            operation_id,
            SemanticOperationStatus.INDETERMINATE,
            error_code="operation_timed_out",
        )
    return None


def _running_fix_result(
    repository_root: str | Path,
    operation_id: str,
    progress_context: SemanticFixProgressContext | None,
    *,
    provider_handle: str | None = None,
    input_sha: str | None = None,
    parent_issue_number: int | None = None,
    pr_number: int | None = None,
    attempt_id: str | None = None,
) -> SemanticOperationResult:
    ctx = progress_context or SemanticFixProgressContext()
    supported, kind, token, p_err = _probe_local_fix_progress(
        repository_root,
        operation_id,
        worktree_root=ctx.worktree_root,
        log_dir=ctx.log_dir,
    )
    confirmed_stopped = False
    stop_reason: str | None = None
    stop_launch_id: str | None = None
    stop_exited_at: str | None = None
    error_code: str | None = None
    if parse_local_fix_launch_id(provider_handle) is not None:
        verification = verify_local_fix_exit(
            Path(repository_root),
            provider_handle=provider_handle,
            operation_id=operation_id,
            input_sha=input_sha,
            parent_issue_number=parent_issue_number,
            pr_number=pr_number,
            attempt_id=attempt_id,
        )
        confirmed_stopped = verification.confirmed_stopped
        stop_reason = verification.reason
        stop_launch_id = verification.launch_id
        stop_exited_at = verification.exited_at
        if confirmed_stopped:
            error_code = "exit_confirmed_without_result"
    return SemanticOperationResult(
        operation_id,
        SemanticOperationStatus.RUNNING,
        error_code=error_code,
        progress_supported=supported,
        progress_kind=kind,
        progress_token=token,
        progress_error=p_err,
        confirmed_stopped=confirmed_stopped,
        stop_evidence_reason=stop_reason,
        stop_evidence_launch_id=stop_launch_id,
        stop_evidence_exited_at=stop_exited_at,
    )


def _completed_fix_result(
    repository_root: str | Path,
    operation_id: str,
    result: Any,
    supported: bool,
) -> SemanticOperationResult:
    if result.status == "failed":
        return SemanticOperationResult(
            operation_id,
            SemanticOperationStatus.FAILED,
            input_sha=result.input_sha,
            error_code="fix_failed",
            progress_supported=supported,
        )
    if result.output_sha is None:
        return SemanticOperationResult(
            operation_id,
            SemanticOperationStatus.COMPLETED,
            input_sha=result.input_sha,
            completed=True,
            progress_supported=supported,
        )
    verified = _verify_remote_fix_artifact(repository_root, operation_id, result)
    if not supported:
        return verified
    return SemanticOperationResult(
        verified.operation_id,
        verified.status,
        provider_handle=verified.provider_handle,
        trigger_comment_id=verified.trigger_comment_id,
        input_sha=verified.input_sha,
        output_sha=verified.output_sha,
        completed=verified.completed,
        error_code=verified.error_code,
        progress_supported=True,
    )


def poll_semantic_operation(  # noqa: PLR0913 - optional exit-evidence binding kwargs kept backwards compatible
    forge: Forge,
    repository_root: str | Path,
    *,
    pr_number: int,
    attempt_id: str,
    operation_id: str,
    started_at: datetime | None = None,
    timeout_seconds: int | None = None,
    now: datetime | None = None,
    progress_context: SemanticFixProgressContext | None = None,
    provider_handle: str | None = None,
    input_sha: str | None = None,
    parent_issue_number: int | None = None,
) -> SemanticOperationResult:
    expired = _check_poll_deadline(operation_id, started_at, timeout_seconds, now)
    if expired is not None:
        return expired
    supported = progress_context is not None
    try:
        bodies = _trusted_comment_bodies(forge, forge.list_comments(pr_number))
        result = restore_latest_fix_result(
            bodies, attempt_id=attempt_id, operation_id=operation_id
        )
    except ValueError:
        return SemanticOperationResult(
            operation_id,
            SemanticOperationStatus.INDETERMINATE,
            error_code="result_marker_invalid",
            progress_supported=supported,
        )
    if result is None:
        return _running_fix_result(
            repository_root,
            operation_id,
            progress_context,
            provider_handle=provider_handle,
            input_sha=input_sha,
            parent_issue_number=parent_issue_number,
            pr_number=pr_number,
            attempt_id=attempt_id,
        )
    return _completed_fix_result(repository_root, operation_id, result, supported)


def escalate_semantic_review_to_human(
    forge: Forge,
    *,
    parent_issue_number: int,
    pr_number: int | None,
    attempt_id: str,
    reason: str,
    details: str,
) -> None:
    safe_reason = _redact(reason)
    safe_details = _redact(details)
    key = hashlib.sha256(f"{attempt_id}:{safe_reason}".encode()).hexdigest()[:16]
    kind = f"semantic-review:{attempt_id}:{key}"
    summary = (
        "## Layer-2 semantic review escalation\n\n"
        f"- Attempt: `{attempt_id}`\n"
        f"- Reason: `{safe_reason}`\n"
        f"- Details: {safe_details}"
    )
    if pr_number is not None:
        post_notice_if_changed(forge, pr_number, kind, summary)
    post_notice_if_changed(forge, parent_issue_number, kind, summary)
    labels = tuple(forge.get_issue_labels(parent_issue_number))
    apply_human_review_escalation(parent_issue_number, labels, summary, forge=forge)
