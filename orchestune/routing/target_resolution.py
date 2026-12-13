"""L2 read-only target repository and issue reference resolution."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from orchestune.claim.workspace import resolve_primary_root
from orchestune.config_contracts import ConfigError
from orchestune.infra.git_cli import get_git_repository_paths, run_git
from orchestune.infra.repository_config import find_and_load_config_file
from orchestune.routing.contracts import RouteTarget

_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_ISSUE_NUM_RE = re.compile(r"^#?([1-9][0-9]*)$")
_OWNER_REPO_ISSUE_RE = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([1-9][0-9]*)$")
_GITHUB_ISSUE_URL_RE = re.compile(
    r"^https?://[^/\s]+/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/([1-9][0-9]*)"
    r"(?:[/?#].*)?$"
)
_REMOTE_HTTPS_RE = re.compile(
    r"^https?://(?:[^/@\s]+@)?[^/\s]+/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)
_REMOTE_SCP_RE = re.compile(
    r"^(?:[^@\s]+@)?[^:\s]+:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)
_REMOTE_SSH_RE = re.compile(
    r"^ssh://(?:[^/@\s]+@)?[^/\s]+/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)


@dataclass(frozen=True, slots=True)
class ParsedIssueRef:
    """Normalized explicit repository and issue number extracted from input."""

    repo: str | None
    issue: int | None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class TargetResolution:
    """Result of resolving target repository, issue, and checkout roots."""

    target: RouteTarget
    error: str | None = None
    candidates: tuple[str, ...] = ()


def normalize_repo_slug(raw: str | None) -> str | None:
    """Normalize an explicit `owner/repo` slug or return None if invalid."""
    if raw is None:
        return None
    cleaned = raw.strip().removesuffix(".git").strip("/")
    if not _REPO_SLUG_RE.fullmatch(cleaned):
        return None
    return cleaned


def parse_remote_url_to_repo(url: str) -> str | None:
    """Extract `owner/repo` from a GitHub HTTPS, SCP-like SSH, or ssh:// remote."""
    cleaned = url.strip()
    for pattern in (_REMOTE_HTTPS_RE, _REMOTE_SSH_RE, _REMOTE_SCP_RE):
        match = pattern.fullmatch(cleaned)
        if match:
            return normalize_repo_slug(match.group(1))
    return None


def parse_issue_reference(
    raw_ref: str | None,
    *,
    explicit_issue: int | None = None,
    explicit_repo: str | None = None,
) -> ParsedIssueRef:
    """Parse `#123`, `123`, `owner/repo#123`, or a GitHub Issue URL."""
    repo = normalize_repo_slug(explicit_repo) if explicit_repo is not None else None
    if explicit_repo is not None and repo is None:
        return ParsedIssueRef(None, None, f"invalid_repo:{explicit_repo}")

    if raw_ref is None:
        return ParsedIssueRef(repo, explicit_issue, None)

    cleaned = raw_ref.strip()
    if not cleaned:
        return ParsedIssueRef(repo, explicit_issue, None)

    parsed_repo, parsed_issue = _match_issue_ref(cleaned)
    if parsed_issue is None:
        return ParsedIssueRef(repo, None, f"invalid_issue_ref:{cleaned}")

    if (
        repo is not None
        and parsed_repo is not None
        and repo.lower() != parsed_repo.lower()
    ):
        return ParsedIssueRef(repo, parsed_issue, "conflicting_explicit_repo")
    if explicit_issue is not None and explicit_issue != parsed_issue:
        return ParsedIssueRef(
            repo or parsed_repo, parsed_issue, "conflicting_issue_number"
        )
    return ParsedIssueRef(parsed_repo or repo, parsed_issue, None)


def _match_issue_ref(cleaned: str) -> tuple[str | None, int | None]:
    for pattern in (_GITHUB_ISSUE_URL_RE, _OWNER_REPO_ISSUE_RE):
        match = pattern.fullmatch(cleaned)
        if match:
            return normalize_repo_slug(match.group(1)), int(match.group(2))
    num_match = _ISSUE_NUM_RE.fullmatch(cleaned)
    if num_match:
        return None, int(num_match.group(1))
    return None, None


def _read_git_remotes(checkout_root: Path) -> dict[str, str]:
    """Read fetch remote URLs from Git without mutating the repository."""
    try:
        res = run_git(["remote", "-v"], cwd=checkout_root, check=False)
    except (OSError, subprocess.SubprocessError):
        return {}
    if res.returncode != 0:
        return {}
    remotes: dict[str, str] = {}
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        name, url = parts[0], parts[1]
        kind = parts[2] if len(parts) >= 3 else "(fetch)"
        if kind == "(fetch)" or name not in remotes:
            remotes[name] = url
    return remotes


def _configured_repo(
    checkout_root: Path, primary_root: Path
) -> tuple[str | None, str | None]:
    """Read optional configured repository slug from host config if present."""
    try:
        config: Mapping[str, Any] = find_and_load_config_file(
            checkout_root, primary_root=primary_root
        )
    except ConfigError:
        return None, "invalid_config"
    for key in ("repository", "repo"):
        raw = config.get(key)
        if raw is None:
            continue
        if not isinstance(raw, str):
            return None, "invalid_config"
        slug = normalize_repo_slug(raw)
        if slug is None:
            return None, "invalid_config"
        return slug, None
    return None, None


def _resolve_local_repo_from_remotes(
    remotes: Mapping[str, str],
    configured_repo: str | None,
) -> tuple[str | None, str | None, tuple[str, ...]]:
    """Resolve canonical local `owner/repo` from Git remotes and optional config."""
    parsed_by_lower: dict[str, str] = {}
    for url in remotes.values():
        slug = parse_remote_url_to_repo(url)
        if slug is not None:
            parsed_by_lower.setdefault(slug.lower(), slug)
    unique_repos = tuple(sorted(parsed_by_lower.values(), key=str.lower))

    if configured_repo is not None:
        if unique_repos and configured_repo.lower() not in parsed_by_lower:
            return None, "config_remote_conflict", (configured_repo, *unique_repos)
        return configured_repo, None, unique_repos

    if not unique_repos:
        return None, "repo_unresolved", ()
    if len(unique_repos) > 1:
        return None, "ambiguous_remotes", unique_repos
    return unique_repos[0], None, unique_repos


def _detect_git_roots(cwd: Path) -> tuple[Path | None, Path | None, str | None]:
    """Resolve `(checkout_root, primary_root, error)` from caller `cwd`."""
    try:
        toplevel, common_dir = get_git_repository_paths(cwd)
    except (subprocess.CalledProcessError, OSError, RuntimeError):
        return None, None, "not_git_repo"
    try:
        primary_root = resolve_primary_root(toplevel, common_dir)
    except ValueError:
        return toplevel, None, "primary_root_unresolved"
    return toplevel, primary_root, None


def resolve_target(
    *,
    cwd: Path,
    issue_ref: str | None = None,
    issue: int | None = None,
    repo: str | None = None,
) -> TargetResolution:
    """Resolve target repository, issue, and worktree roots from caller `cwd`."""
    parsed = parse_issue_reference(issue_ref, explicit_issue=issue, explicit_repo=repo)
    checkout_root, primary_root, git_error = _detect_git_roots(cwd)
    local_repo: str | None = None
    repo_error: str | None = git_error
    candidates: tuple[str, ...] = ()

    if checkout_root is not None and primary_root is not None:
        configured, cfg_err = _configured_repo(checkout_root, primary_root)
        if cfg_err is not None:
            repo_error = cfg_err
        else:
            remotes = _read_git_remotes(checkout_root)
            local_repo, repo_error, candidates = _resolve_local_repo_from_remotes(
                remotes, configured
            )

    effective_repo = parsed.repo or local_repo
    target = RouteTarget(
        repo=effective_repo,
        issue=parsed.issue,
        explicit_repo=parsed.repo,
        local_repo=local_repo,
        worktree_root=checkout_root.as_posix() if checkout_root else None,
        primary_root=primary_root.as_posix() if primary_root else None,
        checkout_root=checkout_root.as_posix() if checkout_root else None,
    )
    if parsed.error is not None:
        return TargetResolution(
            target=target, error=parsed.error, candidates=candidates
        )
    if parsed.repo is not None:
        return TargetResolution(target=target, error=None, candidates=candidates)
    return TargetResolution(target=target, error=repo_error, candidates=candidates)
