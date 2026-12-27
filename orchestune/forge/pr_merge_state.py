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
from .prs_rest import _pages as _fetch_paginated_list

_BRANCH_PRESENCE_CHUNK = 50
_BYPASS_PRECEDENCE = {"never": 0, "pull_requests_only": 1, "always": 2}
_AMBIGUOUS_NOT_FOUND_MARKERS = (
    "401",
    "403",
    "429",
    "500",
    "502",
    "503",
    "forbidden",
    "unauthorized",
    "permission",
    "rate limit",
    "command not found",
)
ProtectionSource = Literal["ruleset", "classic_protection", "none", "unknown"]


@dataclass(frozen=True)
class RulesetObservation:
    """Per-ruleset metadata observation kept without hiding mixed values."""

    ruleset_id: int
    bypass_actors_count: int | None = None
    current_user_can_bypass: str | None = None
    error: str | None = None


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
    ruleset_observations: tuple[RulesetObservation, ...] = ()
    errors: tuple[str, ...] = ()

    @property
    def is_unbypassable(self) -> bool:
        """True only when every ruleset confirms 0 bypass actors and 'never'."""
        if self.errors or self.source != "ruleset" or not self.ruleset_observations:
            return False
        return all(
            obs.error is None
            and obs.bypass_actors_count == 0
            and obs.current_user_can_bypass == "never"
            for obs in self.ruleset_observations
        )


def _format_error(
    stage: str,
    detail: str,
    *,
    ruleset_id: int | None = None,
    field: str | None = None,
    index: int | None = None,
) -> str:
    parts = [f"stage={stage}"]
    if index is not None:
        parts.append(f"index={index}")
    if ruleset_id is not None:
        parts.append(f"ruleset_id={ruleset_id}")
    if field is not None:
        parts.append(f"field={field}")
    parts.append(f"reason={detail}")
    return " ".join(parts)


def _summarize_exception(exc: Exception) -> str:
    if isinstance(exc, subprocess.CalledProcessError):
        detail = exc.stderr or ""
        http_match = re.search(r"\bHTTP\s+(\d{3})\b", detail, re.IGNORECASE)
        if http_match:
            return f"HTTP {http_match.group(1)}"
        return f"command failed (exit_code={exc.returncode})"
    if isinstance(exc, json.JSONDecodeError):
        return "invalid JSON payload"
    return type(exc).__name__


def _unknown_capabilities(branch: str, message: str) -> MergeProtectionCapabilities:
    return MergeProtectionCapabilities(
        branch=branch,
        source="unknown",
        errors=(message,),
    )


def _is_positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _extract_context_strings(
    raw_contexts: object, *, stage: str, ruleset_id: int | None
) -> tuple[list[str], str | None]:
    if not isinstance(raw_contexts, list):
        return [], _format_error(
            stage, "contexts must be a list", ruleset_id=ruleset_id, field="contexts"
        )
    names: list[str] = []
    for item in raw_contexts:
        if not isinstance(item, str) or not item.strip():
            return [], _format_error(
                stage,
                "context must be a non-empty string",
                ruleset_id=ruleset_id,
                field="contexts",
            )
        names.append(item.strip())
    return names, None


def _extract_check_object_entries(
    entries: object, *, stage: str, key: str, ruleset_id: int | None
) -> tuple[list[str], str | None]:
    if not isinstance(entries, list):
        return [], _format_error(
            stage, f"{key} must be a list", ruleset_id=ruleset_id, field=key
        )
    names: list[str] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            return [], _format_error(
                stage, "check entry must be an object", ruleset_id=ruleset_id, field=key
            )
        ctx = entry.get("context")
        if not isinstance(ctx, str) or not ctx.strip():
            return [], _format_error(
                stage,
                "check context missing or invalid",
                ruleset_id=ruleset_id,
                field=f"{key}.context",
            )
        integration_id = entry.get("integration_id")
        if integration_id is not None and not _is_positive_int(integration_id):
            return [], _format_error(
                stage,
                "integration_id must be a positive integer",
                ruleset_id=ruleset_id,
                field=f"{key}.integration_id",
            )
        names.append(ctx.strip())
    return names, None


def _extract_check_entries(
    raw: Mapping[str, Any],
    *,
    stage: str,
    ruleset_id: int | None = None,
    require_any: bool = False,
) -> tuple[tuple[str, ...], str | None]:
    names: list[str] = []
    saw_list = False
    if "contexts" in raw and raw.get("contexts") is not None:
        saw_list = True
        ctx_names, err = _extract_context_strings(
            raw.get("contexts"), stage=stage, ruleset_id=ruleset_id
        )
        if err is not None:
            return (), err
        names.extend(ctx_names)
    for key in ("checks", "required_status_checks"):
        if key not in raw or raw.get(key) is None:
            continue
        saw_list = True
        obj_names, err = _extract_check_object_entries(
            raw.get(key), stage=stage, key=key, ruleset_id=ruleset_id
        )
        if err is not None:
            return (), err
        names.extend(obj_names)
    if require_any and not saw_list:
        return (), _format_error(
            stage,
            "missing required status checks list",
            ruleset_id=ruleset_id,
            field="required_status_checks",
        )
    return tuple(dict.fromkeys(names)), None


def _is_not_found_error(exc: subprocess.CalledProcessError) -> bool:
    detail = (exc.stderr or "").lower()
    if any(marker in detail for marker in _AMBIGUOUS_NOT_FOUND_MARKERS):
        return False
    return bool(
        re.search(r"\bhttp\s+404\b", detail)
        or re.search(r"\bbranch not protected\b", detail)
    )


def _parse_classic_protection(
    branch: str, payload: object
) -> MergeProtectionCapabilities:
    if not isinstance(payload, Mapping):
        return _unknown_capabilities(
            branch,
            _format_error("classic_protection", "payload must be an object"),
        )
    status_checks = payload.get("required_status_checks")
    checks: tuple[str, ...] = ()
    strict = False
    if status_checks is not None:
        if not isinstance(status_checks, Mapping):
            return _unknown_capabilities(
                branch,
                _format_error(
                    "classic_protection",
                    "required_status_checks must be an object",
                    field="required_status_checks",
                ),
            )
        strict_raw = status_checks.get("strict")
        if not isinstance(strict_raw, bool):
            return _unknown_capabilities(
                branch,
                _format_error(
                    "classic_protection",
                    "strict must be a boolean",
                    field="required_status_checks.strict",
                ),
            )
        strict = strict_raw
        checks, err = _extract_check_entries(status_checks, stage="classic_protection")
        if err is not None:
            return _unknown_capabilities(branch, err)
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


def _parse_ruleset_metadata_fields(
    meta: Mapping[str, Any], ruleset_id: int
) -> tuple[RulesetObservation, tuple[str, ...]]:
    errors: list[str] = []
    actors = meta.get("bypass_actors")
    if isinstance(actors, list):
        bypass_count: int | None = len(actors)
    else:
        bypass_count = None
        errors.append(
            _format_error(
                "ruleset_metadata",
                "missing or invalid bypass_actors list",
                ruleset_id=ruleset_id,
                field="bypass_actors",
            )
        )
    can_bypass_raw = meta.get("current_user_can_bypass")
    if isinstance(can_bypass_raw, str) and can_bypass_raw in _BYPASS_PRECEDENCE:
        can_bypass: str | None = can_bypass_raw
    else:
        can_bypass = None
        errors.append(
            _format_error(
                "ruleset_metadata",
                "missing or unknown current_user_can_bypass",
                ruleset_id=ruleset_id,
                field="current_user_can_bypass",
            )
        )
    obs_error = "; ".join(errors) if errors else None
    return (
        RulesetObservation(
            ruleset_id=ruleset_id,
            bypass_actors_count=bypass_count,
            current_user_can_bypass=can_bypass,
            error=obs_error,
        ),
        tuple(errors),
    )


def _inspect_single_ruleset_metadata(
    run: GhRunner, ruleset_id: int
) -> tuple[RulesetObservation, tuple[str, ...]]:
    try:
        stdout = run(["gh", "api", f"repos/{{owner}}/{{repo}}/rulesets/{ruleset_id}"])
        meta = json.loads(stdout)
        if not isinstance(meta, Mapping):
            err = _format_error(
                "ruleset_metadata",
                "metadata must be an object",
                ruleset_id=ruleset_id,
            )
            return RulesetObservation(ruleset_id=ruleset_id, error=err), (err,)
    except (subprocess.CalledProcessError, json.JSONDecodeError, ValueError) as exc:
        err = _format_error(
            "ruleset_metadata",
            _summarize_exception(exc),
            ruleset_id=ruleset_id,
        )
        return RulesetObservation(ruleset_id=ruleset_id, error=err), (err,)
    return _parse_ruleset_metadata_fields(meta, ruleset_id)


def _collect_ruleset_metadata(
    run: GhRunner, ruleset_ids: Sequence[int]
) -> tuple[int | None, str | None, tuple[RulesetObservation, ...], tuple[str, ...]]:
    observations: list[RulesetObservation] = []
    errors: list[str] = []
    total_bypass: int | None = 0
    highest_bypass: str | None = None
    bypass_unknown = False
    for ruleset_id in ruleset_ids:
        obs, obs_errors = _inspect_single_ruleset_metadata(run, ruleset_id)
        observations.append(obs)
        errors.extend(obs_errors)
        if obs.bypass_actors_count is None:
            total_bypass = None
        elif total_bypass is not None:
            total_bypass += obs.bypass_actors_count
        if obs.current_user_can_bypass is None:
            bypass_unknown = True
            highest_bypass = None
        elif not bypass_unknown and (
            highest_bypass is None
            or _BYPASS_PRECEDENCE[obs.current_user_can_bypass]
            > _BYPASS_PRECEDENCE[highest_bypass]
        ):
            highest_bypass = obs.current_user_can_bypass
    return total_bypass, highest_bypass, tuple(observations), tuple(errors)


def _parse_required_status_checks_params(
    entry: Mapping[str, Any], ruleset_id: int
) -> tuple[tuple[str, ...], bool, str | None]:
    params = entry.get("parameters")
    if not isinstance(params, Mapping):
        return (
            (),
            False,
            _format_error(
                "ruleset_rules",
                "parameters must be an object",
                ruleset_id=ruleset_id,
                field="parameters",
            ),
        )
    strict_raw = params.get("strict_required_status_checks_policy")
    if not isinstance(strict_raw, bool):
        return (
            (),
            False,
            _format_error(
                "ruleset_rules",
                "strict_required_status_checks_policy must be a boolean",
                ruleset_id=ruleset_id,
                field="parameters.strict_required_status_checks_policy",
            ),
        )
    checks, err = _extract_check_entries(
        params,
        stage="ruleset_rules",
        ruleset_id=ruleset_id,
        require_any=True,
    )
    if err is not None:
        return (), False, err
    return checks, strict_raw, None


def _validate_rule_entry(
    entry: object, index: int
) -> tuple[str, int, Mapping[str, Any]] | str:
    if not isinstance(entry, Mapping):
        return _format_error(
            "ruleset_rules", "rule entry must be an object", index=index
        )
    rule_type = entry.get("type")
    if not isinstance(rule_type, str) or not rule_type.strip():
        return _format_error(
            "ruleset_rules",
            "missing or invalid rule type",
            index=index,
            field="type",
        )
    rid = entry.get("ruleset_id")
    if not _is_positive_int(rid):
        return _format_error(
            "ruleset_rules",
            "missing or invalid positive integer ruleset_id",
            index=index,
            field="ruleset_id",
        )
    assert isinstance(rid, int)
    return rule_type, rid, entry


_RULE_FLAG_MAP = {
    "pull_request": "requires_pr",
    "merge_queue": "merge_queue",
    "non_fast_forward": "non_ff_blocked",
    "deletion": "deletion_blocked",
}


def _parse_ruleset_capabilities(
    branch: str, rules: Sequence[object], run: GhRunner
) -> MergeProtectionCapabilities:
    checks: list[str] = []
    ruleset_ids: list[int] = []
    flags: dict[str, bool] = {
        "strict": False,
        "requires_pr": False,
        "merge_queue": False,
        "non_ff_blocked": False,
        "deletion_blocked": False,
    }
    for index, raw_entry in enumerate(rules):
        validated = _validate_rule_entry(raw_entry, index)
        if isinstance(validated, str):
            return _unknown_capabilities(branch, validated)
        rule_type, rid, entry = validated
        if rid not in ruleset_ids:
            ruleset_ids.append(rid)
        if rule_type == "required_status_checks":
            rule_checks, rule_strict, err = _parse_required_status_checks_params(
                entry, rid
            )
            if err is not None:
                return _unknown_capabilities(branch, err)
            checks.extend(rule_checks)
            flags["strict"] = flags["strict"] or rule_strict
        elif rule_type in _RULE_FLAG_MAP:
            flags[_RULE_FLAG_MAP[rule_type]] = True
    bypass_count, can_bypass, observations, errors = _collect_ruleset_metadata(
        run, ruleset_ids
    )
    return MergeProtectionCapabilities(
        branch=branch,
        source="ruleset",
        required_status_checks=tuple(dict.fromkeys(checks)),
        strict_required_status_checks=flags["strict"],
        requires_pull_request=flags["requires_pr"],
        merge_queue_enabled=flags["merge_queue"],
        non_fast_forward_blocked=flags["non_ff_blocked"],
        deletion_blocked=flags["deletion_blocked"],
        bypass_actors_count=bypass_count,
        current_user_can_bypass=can_bypass,
        ruleset_ids=tuple(ruleset_ids),
        ruleset_observations=observations,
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
            rules = _fetch_paginated_list(
                self._run,
                f"repos/{{owner}}/{{repo}}/rules/branches/{encoded_branch}",
            )
        except (subprocess.CalledProcessError, json.JSONDecodeError, ValueError) as exc:
            return _unknown_capabilities(
                branch,
                _format_error("ruleset_rules", _summarize_exception(exc)),
            )
        if rules:
            return _parse_ruleset_capabilities(branch, rules, self._run)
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
                branch,
                _format_error("classic_protection", _summarize_exception(exc)),
            )
        except json.JSONDecodeError as exc:
            return _unknown_capabilities(
                branch,
                _format_error("classic_protection", _summarize_exception(exc)),
            )
        return _parse_classic_protection(branch, classic)
