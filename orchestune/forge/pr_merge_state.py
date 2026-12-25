"""GitHub PR and branch merge status inspection mixed into :class:`GitHubForge`."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote

from orchestune.validation import validate_ref_name

from .graphql_fallback import GhRunner
from .graphql_fallback import error_detail as _error_detail
from .issues_rest import is_graphql_unavailable

_BRANCH_PRESENCE_CHUNK = 50
_BYPASS_PRECEDENCE = {"never": 0, "pull_requests_only": 1, "always": 2}
ProtectionSource = Literal["ruleset", "classic_protection", "none", "unknown"]


@dataclass(frozen=True)
class MergeProtectionCapabilities:
    """Read-only snapshot of branch merge protection capabilities (C6a / CAP-11)."""

    branch: str
    source: ProtectionSource
    required_status_checks: tuple[str, ...] = ()
    strict_required_status_checks: bool = False
    requires_pull_request: bool = False
    merge_queue_enabled: bool = False
    non_fast_forward_blocked: bool = False
    deletion_blocked: bool = False
    bypass_actors_count: int | None = None
    current_user_can_bypass: str | None = None
    ruleset_ids: tuple[int, ...] = ()
    errors: tuple[str, ...] = ()


def _unknown_capabilities(branch: str, message: str) -> MergeProtectionCapabilities:
    return MergeProtectionCapabilities(
        branch=branch,
        source="unknown",
        errors=(message,),
    )


def _extract_check_names(raw: Mapping[str, Any]) -> tuple[str, ...]:
    names: list[str] = []
    raw_contexts = raw.get("contexts")
    if isinstance(raw_contexts, list):
        names.extend(
            c.strip() for c in raw_contexts if isinstance(c, str) and c.strip()
        )
    for key in ("checks", "required_status_checks"):
        entries = raw.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, Mapping):
                ctx = entry.get("context")
                if isinstance(ctx, str) and ctx.strip():
                    names.append(ctx.strip())
    return tuple(dict.fromkeys(names))


def _is_not_found_error(exc: subprocess.CalledProcessError) -> bool:
    detail = (exc.stderr or "").lower()
    return "404" in detail or "not found" in detail


def _parse_classic_protection(
    branch: str, payload: object
) -> MergeProtectionCapabilities:
    if not isinstance(payload, Mapping):
        return _unknown_capabilities(
            branch, "GitHub returned invalid branch protection payload"
        )
    status_checks = payload.get("required_status_checks")
    checks: tuple[str, ...] = ()
    strict = False
    if isinstance(status_checks, Mapping):
        checks = _extract_check_names(status_checks)
        strict = bool(status_checks.get("strict"))
    force_pushes = payload.get("allow_force_pushes")
    deletions = payload.get("allow_deletions")
    return MergeProtectionCapabilities(
        branch=branch,
        source="classic_protection",
        required_status_checks=checks,
        strict_required_status_checks=strict,
        requires_pull_request=payload.get("required_pull_request_reviews") is not None,
        non_fast_forward_blocked=(
            isinstance(force_pushes, Mapping) and force_pushes.get("enabled") is False
        ),
        deletion_blocked=(
            isinstance(deletions, Mapping) and deletions.get("enabled") is False
        ),
    )


def _collect_ruleset_metadata(
    run: GhRunner, ruleset_ids: Sequence[int]
) -> tuple[int | None, str | None, tuple[str, ...]]:
    total_bypass: int | None = 0
    highest_bypass: str | None = None
    errors: list[str] = []
    for ruleset_id in ruleset_ids:
        try:
            stdout = run(
                ["gh", "api", f"repos/{{owner}}/{{repo}}/rulesets/{ruleset_id}"]
            )
            meta = json.loads(stdout)
            if not isinstance(meta, Mapping):
                raise ValueError("ruleset metadata must be an object")
        except (subprocess.CalledProcessError, json.JSONDecodeError, ValueError) as exc:
            total_bypass = None
            highest_bypass = None
            errors.append(f"ruleset {ruleset_id} metadata unreadable: {exc}")
            continue
        actors = meta.get("bypass_actors")
        if total_bypass is not None and isinstance(actors, list):
            total_bypass += len(actors)
        else:
            total_bypass = None
        can_bypass = meta.get("current_user_can_bypass")
        if (
            not errors
            and isinstance(can_bypass, str)
            and can_bypass in _BYPASS_PRECEDENCE
        ):
            if (
                highest_bypass is None
                or _BYPASS_PRECEDENCE[can_bypass] > _BYPASS_PRECEDENCE[highest_bypass]
            ):
                highest_bypass = can_bypass
    return total_bypass, highest_bypass, tuple(errors)


def _parse_ruleset_capabilities(
    branch: str, rules: Sequence[object], run: GhRunner
) -> MergeProtectionCapabilities:
    checks: list[str] = []
    ruleset_ids: list[int] = []
    strict = False
    requires_pr = False
    merge_queue = False
    non_ff_blocked = False
    deletion_blocked = False
    for entry in rules:
        if not isinstance(entry, Mapping):
            return _unknown_capabilities(branch, "GitHub returned invalid rule entry")
        rule_type = entry.get("type")
        rid = entry.get("ruleset_id")
        if (
            isinstance(rid, int)
            and not isinstance(rid, bool)
            and rid not in ruleset_ids
        ):
            ruleset_ids.append(rid)
        if rule_type == "required_status_checks":
            params = entry.get("parameters")
            if isinstance(params, Mapping):
                checks.extend(_extract_check_names(params))
                if params.get("strict_required_status_checks_policy") is True:
                    strict = True
        elif rule_type == "pull_request":
            requires_pr = True
        elif rule_type == "merge_queue":
            merge_queue = True
        elif rule_type == "non_fast_forward":
            non_ff_blocked = True
        elif rule_type == "deletion":
            deletion_blocked = True
    bypass_count, can_bypass, errors = _collect_ruleset_metadata(run, ruleset_ids)
    return MergeProtectionCapabilities(
        branch=branch,
        source="ruleset",
        required_status_checks=tuple(dict.fromkeys(checks)),
        strict_required_status_checks=strict,
        requires_pull_request=requires_pr,
        merge_queue_enabled=merge_queue,
        non_fast_forward_blocked=non_ff_blocked,
        deletion_blocked=deletion_blocked,
        bypass_actors_count=bypass_count,
        current_user_can_bypass=can_bypass,
        ruleset_ids=tuple(ruleset_ids),
        errors=errors,
    )


def _partition_branch_names(
    names: Iterable[str],
) -> tuple[list[str], dict[str, bool | None]]:
    valid: list[str] = []
    invalid: dict[str, bool | None] = {}
    seen: set[str] = set()
    for name in names:
        if not isinstance(name, str) or name in seen:
            continue
        seen.add(name)
        try:
            validate_ref_name(name)
        except ValueError:
            invalid[name] = None
        else:
            valid.append(name)
    return valid, invalid


def _chunks(names: Sequence[str], size: int) -> Iterable[Sequence[str]]:
    for start in range(0, len(names), size):
        yield names[start : start + size]


def _branch_presence_query(count: int) -> str:
    variables = ", ".join(f"$q{index}: String!" for index in range(count))
    fields = "\n".join(
        f"    b{index}: ref(qualifiedName: $q{index}) {{ name prefix }}"
        for index in range(count)
    )
    return (
        f"query($owner: String!, $name: String!, {variables}) {{\n"
        "  repository(owner: $owner, name: $name) {\n"
        f"{fields}\n"
        "  }\n"
        "}"
    )


def _branch_presence_args(names: Sequence[str]) -> list[str]:
    args = [
        "gh",
        "api",
        "graphql",
        "-F",
        "owner={owner}",
        "-F",
        "name={repo}",
        "-f",
        f"query={_branch_presence_query(len(names))}",
    ]
    for index, name in enumerate(names):
        args.extend(["-f", f"q{index}=refs/heads/{name}"])
    return args


def _confirmed_ref(ref: object, name: str) -> bool:
    return (
        isinstance(ref, Mapping)
        and ref.get("name") == name
        and ref.get("prefix") == "refs/heads/"
    )


def _parse_branch_presence(
    payload: str, names: Sequence[str]
) -> dict[str, bool | None] | None:
    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict) or parsed.get("errors"):
        return None
    data = parsed.get("data")
    repository = data.get("repository") if isinstance(data, dict) else None
    if not isinstance(repository, dict):
        return None
    result: dict[str, bool | None] = {}
    for index, name in enumerate(names):
        alias = f"b{index}"
        if alias not in repository:
            return None
        ref = repository[alias]
        if ref is None:
            result[name] = False
        elif _confirmed_ref(ref, name):
            result[name] = True
        else:
            return None
    return result


def _rest_branch_presence(
    forge: GitHubPullRequestMergeStateMixin, names: Sequence[str]
) -> dict[str, bool | None]:
    found: dict[str, bool | None] = {}
    for name in names:
        try:
            found[name] = forge.branch_exists(name)
        except Exception:  # noqa: BLE001 - boundary: one REST miss stays indeterminate
            found[name] = None
    return found


class GitHubPullRequestMergeStateMixin:
    """PR and branch merge state inspection mixed into :class:`GitHubForge`."""

    _run: GhRunner

    def is_branch_merged_into(self, head: str, base: str) -> bool:
        validate_ref_name(head)
        validate_ref_name(base)
        stdout = self._run(
            [
                "gh",
                "pr",
                "list",
                "--state",
                "merged",
                "--head",
                head,
                "--base",
                base,
                "--json",
                "number",
                "--limit",
                "1",
            ]
        )
        return bool(json.loads(stdout))

    def get_merged_pr_timestamp(self, head: str, base: str) -> str | None:
        validate_ref_name(head)
        validate_ref_name(base)
        stdout = self._run(
            [
                "gh",
                "pr",
                "list",
                "--state",
                "merged",
                "--head",
                head,
                "--base",
                base,
                "--json",
                "mergedAt",
                "--limit",
                "1000",
            ]
        )
        timestamps = [
            result.get("mergedAt")
            for result in json.loads(stdout)
            if result.get("mergedAt")
        ]
        return str(max(timestamps)) if timestamps else None

    def branch_exists(self, branch: str) -> bool:
        validate_ref_name(branch)
        encoded_branch = quote(branch, safe="")
        try:
            self._run(
                ["gh", "api", f"repos/{{owner}}/{{repo}}/branches/{encoded_branch}"]
            )
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or "").lower()
            if "404" in detail or "not found" in detail:
                return False
            raise
        return True

    def _query_branch_chunk(
        self, names: Sequence[str]
    ) -> tuple[str, dict[str, bool | None]]:
        try:
            stdout = self._run(_branch_presence_args(names))
        except subprocess.CalledProcessError as exc:
            if is_graphql_unavailable(_error_detail(exc)):
                return "down", {}
            return "unknown", {}
        except Exception:  # noqa: BLE001 - boundary: one chunk stays indeterminate
            return "unknown", {}
        parsed = _parse_branch_presence(stdout, names)
        if parsed is None:
            return "unknown", {}
        return "ok", parsed

    def _record_branch_chunk(
        self,
        result: dict[str, bool | None],
        names: Sequence[str],
        *,
        graphql_down: bool,
    ) -> bool:
        if graphql_down:
            result.update(_rest_branch_presence(self, names))
            return True
        status, parsed = self._query_branch_chunk(names)
        if status == "down":
            result.update(_rest_branch_presence(self, names))
            return True
        if status != "ok":
            result.update(dict.fromkeys(names, None))
            return False
        result.update(parsed)
        return False

    def branches_present(self, names: Iterable[str]) -> dict[str, bool | None]:
        """Return presence for each branch name. ``None`` means indeterminate."""
        valid, result = _partition_branch_names(names)
        graphql_down = False
        for chunk in _chunks(valid, _BRANCH_PRESENCE_CHUNK):
            graphql_down = self._record_branch_chunk(
                result, chunk, graphql_down=graphql_down
            )
        return result

    def is_current_branch_tip_merged_into(self, head: str, base: str) -> bool:
        return self.get_current_branch_tip_sha_if_merged_into(head, base) is not None

    def get_current_branch_tip_sha_if_merged_into(
        self, head: str, base: str
    ) -> str | None:
        """Return the observed tip only when that exact commit is in ``base``."""
        validate_ref_name(head)
        validate_ref_name(base)
        encoded_head = quote(head, safe="")
        tip_sha = self._run(
            [
                "gh",
                "api",
                f"repos/{{owner}}/{{repo}}/branches/{encoded_head}",
                "--jq",
                ".commit.sha",
            ]
        ).strip()
        if not re.fullmatch(r"[0-9a-fA-F]{40}", tip_sha):
            raise ValueError(f"GitHub returned an invalid branch tip SHA: {tip_sha!r}")
        status = self._run(
            [
                "gh",
                "api",
                f"repos/{{owner}}/{{repo}}/compare/{tip_sha}...{base}",
                "--jq",
                ".status",
            ]
        ).strip()
        return tip_sha if status in {"ahead", "identical"} else None

    def is_merge_commit_reachable_from(self, commit_oid: str, base: str) -> bool:
        """Whether a historical PR merge commit remains in the current base tip."""
        if not re.fullmatch(r"[0-9a-fA-F]{40}", commit_oid):
            raise ValueError(f"invalid merge commit SHA: {commit_oid!r}")
        validate_ref_name(base)
        status = self._run(
            [
                "gh",
                "api",
                f"repos/{{owner}}/{{repo}}/compare/{commit_oid}...{base}",
                "--jq",
                ".status",
            ]
        ).strip()
        return status in {"ahead", "identical"}

    def list_required_status_checks(self, branch: str) -> tuple[str, ...]:
        """Return branch-protection required status check names, or () when unset (404)."""
        validate_ref_name(branch)
        encoded_branch = quote(branch, safe="")
        try:
            stdout = self._run(
                [
                    "gh",
                    "api",
                    f"repos/{{owner}}/{{repo}}/branches/{encoded_branch}/protection/required_status_checks",
                ]
            )
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or "").lower()
            if "404" in detail or "not found" in detail:
                return ()
            raise
        parsed = json.loads(stdout)
        if not isinstance(parsed, dict):
            raise ValueError("GitHub returned invalid required_status_checks payload")
        names: list[str] = []
        raw_contexts = parsed.get("contexts")
        if isinstance(raw_contexts, list):
            names.extend(
                c.strip() for c in raw_contexts if isinstance(c, str) and c.strip()
            )
        raw_checks = parsed.get("checks")
        if isinstance(raw_checks, list):
            for entry in raw_checks:
                if isinstance(entry, dict):
                    ctx = entry.get("context")
                    if isinstance(ctx, str) and ctx.strip():
                        names.append(ctx.strip())
        return tuple(dict.fromkeys(names))

    def inspect_merge_protection_capabilities(
        self, branch: str
    ) -> MergeProtectionCapabilities:
        """Inspect active rulesets (or classic protection) for ``branch`` fail-closed."""
        validate_ref_name(branch)
        encoded_branch = quote(branch, safe="")
        try:
            stdout = self._run(
                [
                    "gh",
                    "api",
                    f"repos/{{owner}}/{{repo}}/rules/branches/{encoded_branch}",
                ]
            )
            parsed = json.loads(stdout)
        except (subprocess.CalledProcessError, json.JSONDecodeError) as exc:
            return _unknown_capabilities(branch, f"rules lookup failed: {exc}")
        if not isinstance(parsed, list):
            return _unknown_capabilities(
                branch, "GitHub returned invalid branch rules payload"
            )
        if parsed:
            return _parse_ruleset_capabilities(branch, parsed, self._run)
        try:
            stdout = self._run(
                [
                    "gh",
                    "api",
                    f"repos/{{owner}}/{{repo}}/branches/{encoded_branch}/protection",
                ]
            )
            classic = json.loads(stdout)
        except subprocess.CalledProcessError as exc:
            if _is_not_found_error(exc):
                return MergeProtectionCapabilities(branch=branch, source="none")
            return _unknown_capabilities(
                branch, f"branch protection lookup failed: {exc}"
            )
        except json.JSONDecodeError as exc:
            return _unknown_capabilities(
                branch, f"branch protection payload invalid: {exc}"
            )
        return _parse_classic_protection(branch, classic)
