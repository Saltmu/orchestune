"""Run a local CLI review, or record a separated subagent review (#1949).

Git commands go through ``infra.git_cli``. This module does not import
``dispatch`` (``complete`` must not depend on it). Reviewer auto-selection
matches ``dispatch.reviewer.resolve_reviewer_bot`` for the built-in targets.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchestune.infra.git_cli import resolve_commit_sha, run_git
from orchestune.review.local_evidence import (
    LocalReviewEvidence,
    LocalReviewFinding,
    build_local_review_evidence,
    compute_diff_digest,
)
from orchestune.targets.contracts import ReviewerBot, ReviewerBotSetting

SUPPORTED_LOCAL_CLI_REVIEWERS = frozenset({"claude", "codex", "agy", "grok"})
DEFAULT_LOCAL_REVIEW_TIMEOUT_SECONDS = 600
_JSON_FENCE = re.compile(r"```json\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
_SEVERITIES = frozenset({"required", "advisory"})
_AUTO_REVIEWER_BY_TARGET: dict[str, ReviewerBot] = {
    "claude-cli": "codex",
    "cloud-routine": "codex",
    "codex-cli": "claude",
    "codex-cloud": "claude",
    "agy-cli": "claude",
    "grok-cli": "claude",
}

CommandRunner = Callable[[Sequence[str], Path, int], subprocess.CompletedProcess[str]]


class LocalReviewRunnerError(RuntimeError):
    """Fail-closed local review error. Evidence is not written."""

    def __init__(
        self, message: str, *, reason_code: str = "local_review_failed"
    ) -> None:
        super().__init__(message)
        self.reason_code = reason_code


def build_local_review_cmd(reviewer: str, prompt: str) -> list[str]:
    """Build the read-only local CLI argv for one reviewer name."""
    name = reviewer.removesuffix("-cli").strip().lower()
    if name == "claude":
        return ["claude", "-p", prompt, "--output-format", "text"]
    if name == "codex":
        return ["codex", "exec", prompt, "--sandbox", "read-only"]
    if name == "agy":
        return ["agy", "-p", prompt]
    if name == "grok":
        return ["grok", "-p", prompt, "--no-plan", "--no-auto-update"]
    raise ValueError(f"Unsupported local CLI reviewer: {reviewer!r}")


def build_local_review_prompt(
    repository: str,
    pr_number: int,
    base_sha: str,
    head_sha: str,
    diff_text: str,
    *,
    acceptance_criteria: str | None = None,
) -> str:
    """Instruct a read-only reviewer to return a findings JSON object."""
    criteria = acceptance_criteria or ""
    return (
        "You are a read-only code reviewer. Review only the diff between "
        f"{base_sha} and {head_sha} in {repository} pull request #{pr_number}. "
        "Do not modify files. Respond with one JSON object of the form "
        '{"findings": [{"location": "path:line", "body": "...", '
        '"severity": "required|advisory"}]}. Use {"findings": []} when there '
        f"are no findings.\nAcceptance criteria:\n{criteria}\nDiff:\n{diff_text}"
    )


def parse_reviewer_findings_output(raw_output: str) -> tuple[LocalReviewFinding, ...]:
    """Parse a raw JSON object or a single ```json fence into findings."""
    fences = _JSON_FENCE.findall(raw_output)
    text = fences[0].strip() if fences else raw_output.strip()
    if len(fences) > 1:
        raise LocalReviewRunnerError("Invalid reviewer JSON output")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as error:
        raise LocalReviewRunnerError("Invalid reviewer JSON output") from error
    return _findings_from_payload(payload)


def _findings_from_payload(payload: object) -> tuple[LocalReviewFinding, ...]:
    if not isinstance(payload, dict) or not isinstance(payload.get("findings"), list):
        raise LocalReviewRunnerError("Invalid reviewer JSON output")
    findings: list[LocalReviewFinding] = []
    for index, item in enumerate(payload["findings"], start=1):
        if not isinstance(item, dict):
            raise LocalReviewRunnerError("Invalid reviewer JSON output")
        location = item.get("location")
        body = item.get("body")
        if not isinstance(location, str) or not location.strip():
            raise LocalReviewRunnerError("Invalid reviewer JSON output")
        if not isinstance(body, str) or not body.strip():
            raise LocalReviewRunnerError("Invalid reviewer JSON output")
        severity = item.get("severity")
        if severity is not None and severity not in _SEVERITIES:
            raise LocalReviewRunnerError("Invalid reviewer JSON output")
        findings.append(
            LocalReviewFinding(
                source=f"local_finding:{index}",
                location=location,
                body=body,
                severity=severity,
            )
        )
    return tuple(findings)


def _collect_git_diff_context(
    repo_root: Path, base_ref: str
) -> tuple[str, str, str, str]:
    base_sha = resolve_commit_sha(repo_root, base_ref)
    head_sha = resolve_commit_sha(repo_root, "HEAD")
    diff_result = run_git(
        ["diff", "--binary", f"{base_sha}..{head_sha}"],
        cwd=repo_root,
        check=True,
    )
    return (
        base_sha,
        head_sha,
        diff_result.stdout,
        compute_diff_digest(diff_result.stdout),
    )


def _write_evidence_json(output_path: Path, evidence: LocalReviewEvidence) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = output_path.with_name(f".{output_path.name}.tmp")
    payload = json.dumps(evidence.to_dict(), ensure_ascii=False, indent=2) + "\n"
    try:
        temporary.write_text(payload, encoding="utf-8")
        os.replace(temporary, output_path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _default_command_runner(
    cmd: Sequence[str], cwd: Path, timeout: int
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(cmd),
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        check=False,
    )


def _resolve_auto_reviewer(
    setting: ReviewerBotSetting,
    target_name: str,
    overrides: Mapping[str, ReviewerBot] | None,
) -> str | None:
    if setting in {"claude", "codex"}:
        return setting
    if setting != "auto":
        raise ValueError(f"unsupported reviewer bot: {setting}")
    if overrides and target_name in overrides:
        return overrides[target_name]
    return _AUTO_REVIEWER_BY_TARGET.get(target_name)


def _resolved_reviewer_name(
    reviewer: str | None,
    target_name: str | None,
    reviewer_setting: ReviewerBotSetting,
    reviewer_overrides: Mapping[str, ReviewerBot] | None,
) -> str:
    if reviewer is not None:
        name = reviewer.removesuffix("-cli").strip().lower()
    else:
        resolved = _resolve_auto_reviewer(
            reviewer_setting, target_name or "local", reviewer_overrides
        )
        if resolved is None:
            raise LocalReviewRunnerError("Local CLI reviewer is unresolved")
        name = resolved.removesuffix("-cli").strip().lower()
    if name not in SUPPORTED_LOCAL_CLI_REVIEWERS:
        raise LocalReviewRunnerError(f"Unsupported local CLI reviewer: {name!r}")
    return name


def _utc_now(now_fn: Callable[[], datetime] | None) -> str:
    moment = now_fn() if now_fn is not None else datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat()


def _evidence(  # noqa: PLR0913 - evidence fields are one digest-bound record
    *,
    backend: str,
    reviewer: str,
    reviewer_meta: Mapping[str, Any],
    repository: str,
    pr_number: int,
    round_number: int,
    base_sha: str,
    head_sha: str,
    diff_digest: str,
    findings: tuple[LocalReviewFinding, ...],
    started_at: str,
    completed_at: str,
) -> LocalReviewEvidence:
    return build_local_review_evidence(
        {
            "backend": backend,
            "reviewer": reviewer,
            "reviewer_meta": dict(reviewer_meta),
            "repository": repository,
            "pr_number": pr_number,
            "round": round_number,
            "base_sha": base_sha,
            "reviewed_head_sha": head_sha,
            "diff_digest": diff_digest,
            "findings": findings,
            "started_at": started_at,
            "completed_at": completed_at,
        }
    )


def _run_review_command(  # noqa: PLR0913 - one CLI invocation's inputs
    resolved: str,
    repository: str,
    pr_number: int,
    base_sha: str,
    head_before: str,
    diff_text: str,
    acceptance_criteria: str | None,
    root: Path,
    timeout_seconds: int,
    command_runner: CommandRunner | None,
) -> tuple[tuple[LocalReviewFinding, ...], str]:
    prompt = build_local_review_prompt(
        repository,
        pr_number,
        base_sha,
        head_before,
        diff_text,
        acceptance_criteria=acceptance_criteria,
    )
    cmd = build_local_review_cmd(resolved, prompt)
    runner = command_runner or _default_command_runner
    try:
        proc = runner(cmd, root, timeout_seconds)
    except (subprocess.TimeoutExpired, OSError) as error:
        raise LocalReviewRunnerError(f"Local CLI review failed: {error}") from error
    if proc.returncode != 0:
        raise LocalReviewRunnerError(
            f"Local CLI review exited {proc.returncode}: {proc.stderr}"
        )
    findings = parse_reviewer_findings_output(proc.stdout)
    head_after = resolve_commit_sha(root, "HEAD")
    if head_after != head_before:
        raise LocalReviewRunnerError(
            "HEAD changed during local CLI review",
            reason_code="review_head_mismatch",
        )
    return findings, head_after


def _reviewed_local_cli(  # noqa: PLR0913 - assembled local CLI review inputs
    resolved: str,
    repository: str,
    pr_number: int,
    base_ref: str,
    round_number: int,
    root: Path,
    acceptance_criteria: str | None,
    timeout_seconds: int,
    command_runner: CommandRunner | None,
    now_fn: Callable[[], datetime] | None,
) -> LocalReviewEvidence:
    started_at = _utc_now(now_fn)
    base_sha, head_before, diff_text, diff_digest = _collect_git_diff_context(
        root, base_ref
    )
    findings, head_after = _run_review_command(
        resolved,
        repository,
        pr_number,
        base_sha,
        head_before,
        diff_text,
        acceptance_criteria,
        root,
        timeout_seconds,
        command_runner,
    )
    return _evidence(
        backend="local-cli",
        reviewer=resolved,
        reviewer_meta={"command": resolved},
        repository=repository,
        pr_number=pr_number,
        round_number=round_number,
        base_sha=base_sha,
        head_sha=head_after,
        diff_digest=diff_digest,
        findings=findings,
        started_at=started_at,
        completed_at=_utc_now(now_fn),
    )


def run_local_cli_review(  # noqa: PLR0913 - Issue #1949 public signature
    *,
    repository: str,
    pr_number: int,
    base_ref: str,
    output_path: Path,
    reviewer: str | None = None,
    target_name: str | None = None,
    reviewer_setting: ReviewerBotSetting = "auto",
    reviewer_overrides: Mapping[str, ReviewerBot] | None = None,
    round_number: int = 1,
    repo_root: Path = Path("."),
    acceptance_criteria: str | None = None,
    timeout_seconds: int = DEFAULT_LOCAL_REVIEW_TIMEOUT_SECONDS,
    command_runner: CommandRunner | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> LocalReviewEvidence:
    """Launch one local CLI and store evidence only when HEAD is unchanged."""
    resolved = _resolved_reviewer_name(
        reviewer, target_name, reviewer_setting, reviewer_overrides
    )
    evidence = _reviewed_local_cli(
        resolved,
        repository,
        pr_number,
        base_ref,
        round_number,
        Path(repo_root),
        acceptance_criteria,
        timeout_seconds,
        command_runner,
        now_fn,
    )
    _write_evidence_json(output_path, evidence)
    return evidence


def _load_subagent_payload(input_path: Path) -> dict[str, Any]:
    try:
        raw = input_path.read_text(encoding="utf-8")
        payload = json.loads(raw)
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise LocalReviewRunnerError("Invalid subagent review input") from error
    if not isinstance(payload, dict):
        raise LocalReviewRunnerError("Invalid subagent review input")
    return payload


def _merged_meta(
    payload: Mapping[str, Any], reviewer_meta: Mapping[str, Any] | None
) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    incoming = payload.get("reviewer_meta")
    if isinstance(incoming, Mapping):
        merged.update(dict(incoming))
    if reviewer_meta:
        merged.update(dict(reviewer_meta))
    return merged


def _require_matching_head(
    head_sha: str, expected_head_sha: str | None, payload: Mapping[str, Any]
) -> None:
    declared = [
        candidate
        for candidate in (expected_head_sha, payload.get("reviewed_head_sha"))
        if candidate is not None
    ]
    if not declared:
        raise LocalReviewRunnerError(
            "Subagent review is missing reviewed_head_sha",
            reason_code="review_head_mismatch",
        )
    for candidate in declared:
        if not isinstance(candidate, str) or candidate != head_sha:
            raise LocalReviewRunnerError(
                "Subagent reviewed_head_sha does not match local HEAD",
                reason_code="review_head_mismatch",
            )


def record_subagent_review(  # noqa: PLR0913 - Issue #1949 public signature
    *,
    repository: str,
    pr_number: int,
    base_ref: str,
    input_path: Path,
    output_path: Path,
    reviewer: str = "subagent",
    reviewer_meta: Mapping[str, Any] | None = None,
    round_number: int = 1,
    expected_head_sha: str | None = None,
    repo_root: Path = Path("."),
    now_fn: Callable[[], datetime] | None = None,
) -> LocalReviewEvidence:
    """Validate subagent findings against the local diff and store evidence."""
    started_at = _utc_now(now_fn)
    payload = _load_subagent_payload(input_path)
    findings = parse_reviewer_findings_output(json.dumps(payload))
    base_sha, head_sha, _diff, diff_digest = _collect_git_diff_context(
        Path(repo_root), base_ref
    )
    _require_matching_head(head_sha, expected_head_sha, payload)
    evidence = _evidence(
        backend="subagent",
        reviewer=reviewer,
        reviewer_meta=_merged_meta(payload, reviewer_meta),
        repository=repository,
        pr_number=pr_number,
        round_number=round_number,
        base_sha=base_sha,
        head_sha=head_sha,
        diff_digest=diff_digest,
        findings=findings,
        started_at=started_at,
        completed_at=_utc_now(now_fn),
    )
    _write_evidence_json(output_path, evidence)
    return evidence
