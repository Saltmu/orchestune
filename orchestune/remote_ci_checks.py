"""Pure required-check evaluation for remote CI evidence (L0)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from orchestune.models import CommitCheck


class CheckStatus(StrEnum):
    """Status of a single required check or aggregate check evaluation."""

    PASSED = "passed"
    PENDING = "pending"
    FAILED = "failed"
    MISSING = "missing"


@dataclass(frozen=True)
class RemoteCheckFinding:
    """Structured evaluation result for one required check name."""

    name: str
    status: CheckStatus
    reason: str | None = None
    conclusion: str = ""
    url: str = ""


@dataclass(frozen=True)
class RemoteChecksEvaluation:
    """Aggregate evaluation of required checks against observed commit checks."""

    status: CheckStatus
    required: tuple[str, ...]
    findings: tuple[RemoteCheckFinding, ...]
    passed: tuple[RemoteCheckFinding, ...]
    pending: tuple[RemoteCheckFinding, ...]
    failed: tuple[RemoteCheckFinding, ...]
    missing: tuple[str, ...]


def normalize_required_checks(required_checks: Sequence[str]) -> tuple[str, ...]:
    """Strip whitespace and deduplicate required check names while preserving order."""
    return tuple(
        dict.fromkeys(
            c.strip() for c in required_checks if isinstance(c, str) and c.strip()
        )
    )


def _evaluate_single_check(
    name: str, matches: Sequence[CommitCheck]
) -> RemoteCheckFinding:
    if not matches:
        return RemoteCheckFinding(
            name=name, status=CheckStatus.MISSING, reason="missing"
        )
    for check in matches:
        if not check.completed:
            return RemoteCheckFinding(
                name=name,
                status=CheckStatus.PENDING,
                reason="in_progress",
                conclusion=check.conclusion,
                url=check.url,
            )
        if check.conclusion != "success":
            conclusion = check.conclusion or "unknown"
            return RemoteCheckFinding(
                name=name,
                status=CheckStatus.FAILED,
                reason=f"conclusion={conclusion}",
                conclusion=conclusion,
                url=check.url,
            )
    return RemoteCheckFinding(
        name=name,
        status=CheckStatus.PASSED,
        reason=None,
        conclusion="success",
        url=matches[0].url,
    )


def evaluate_required_checks(
    required_checks: Sequence[str], commit_checks: Sequence[CommitCheck]
) -> RemoteChecksEvaluation:
    """Evaluate observed commit checks against required check names."""
    required = normalize_required_checks(required_checks)
    checks_by_name: dict[str, list[CommitCheck]] = {}
    for check in commit_checks:
        checks_by_name.setdefault(check.name, []).append(check)

    findings: list[RemoteCheckFinding] = []
    passed: list[RemoteCheckFinding] = []
    pending: list[RemoteCheckFinding] = []
    failed: list[RemoteCheckFinding] = []
    missing: list[str] = []

    for name in required:
        finding = _evaluate_single_check(name, checks_by_name.get(name, ()))
        findings.append(finding)
        if finding.status is CheckStatus.PASSED:
            passed.append(finding)
        elif finding.status is CheckStatus.PENDING:
            pending.append(finding)
        elif finding.status is CheckStatus.FAILED:
            failed.append(finding)
        else:
            missing.append(name)

    if failed:
        overall = CheckStatus.FAILED
    elif pending:
        overall = CheckStatus.PENDING
    elif missing:
        overall = CheckStatus.MISSING
    else:
        overall = CheckStatus.PASSED

    return RemoteChecksEvaluation(
        status=overall,
        required=required,
        findings=tuple(findings),
        passed=tuple(passed),
        pending=tuple(pending),
        failed=tuple(failed),
        missing=tuple(missing),
    )


__all__ = [
    "CheckStatus",
    "RemoteCheckFinding",
    "RemoteChecksEvaluation",
    "evaluate_required_checks",
    "normalize_required_checks",
]
