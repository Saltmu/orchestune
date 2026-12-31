"""Configuration loading, schema validation, and precedence resolution for orchestune-dispatch."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Protocol, TypedDict, cast

import orchestune.claim.workspace as claim_workspace
import orchestune.config_contracts as config_contracts
from orchestune.claim.workspace import resolve_claim_workspace
from orchestune.config_schema import stale_read_gate_conflict
from orchestune.consistency.supervisor import ConsistencyMode
from orchestune.dag.models import (
    compile_extra_ignore_patterns,
    compile_hotspot_ignore_patterns,
    compile_hotspot_patterns,
    extract_dag_hotspot_ignore_patterns,
    extract_dag_hotspot_patterns,
    extract_dag_ignore_patterns,
    extract_dag_similarity_threshold,
)
from orchestune.dag.similarity import DEFAULT_SIMILARITY_THRESHOLD
from orchestune.dispatch.config.model import (
    VALID_FINAL_ACCEPTANCE_REVIEW_MODES,
    DispatcherConfig,
    ParentQueueConfig,
)
from orchestune.dispatch.config.schema import (
    extract_reviewer_by_target,
    parse_ci_command,
    validate_toml_config,
)
from orchestune.dispatch.config.values import runtime_tuning_overrides
from orchestune.dispatch.execution_profiles import (
    ExecutionProfileConfig,
    extract_execution_profile_config,
    extract_target_name,
    validate_profile_for_target,
)
from orchestune.dispatch.queue_contracts import EpicQueueMode
from orchestune.dispatch.reporting.report_output import _check_target
from orchestune.dispatch.targets import (
    ROUTINE_ID_ENV_VAR,
    ROUTINE_TOKEN_ENV_VAR,
    DispatchTarget,
    TargetBuildConfig,
    build_dispatch_target,
    resolve_default_dispatch_target_name,
)
from orchestune.dispatch_profiles import (
    DispatchProfile,
    extract_dispatch_profiles,
    select_dispatch_profile,
)
from orchestune.forge import Forge
from orchestune.infra.apply_mode import add_apply_switch
from orchestune.infra.git_cli import run_git
from orchestune.infra.repository_config import (
    find_and_load_config_file as find_and_load_config_file,
)
from orchestune.outcome_record import VALID_CHILD_REVIEW_GATE_MODES
from orchestune.review.semantic_gate import VALID_SEMANTIC_REVIEW_MODES
from orchestune.targets.contracts import ReviewerBot, ReviewerBotSetting

# The only Any in this module: TOML values are heterogeneous until a known table is read.
TomlTable = dict[str, Any]


class DispatchCliArgs(Protocol):
    """CLI attributes this loader reads. Missing attributes stay optional."""

    parent_issue: int | None
    apply: bool
    dispatch_target: str | None
    max_concurrent: int | None
    allow_unsafe_agent_execution: bool
    profile: str | None
    dispatch_profile: str | None
    child_review_gate: str | None
    semantic_review_mode: str | None
    final_acceptance_review: str | None
    force_integration_review: bool | None


class PathOverrides(Protocol):
    run_state_path: str | Path | None
    worktree_root: str | Path | None


class ResolvedPaths(TypedDict):
    run_state_path: Path
    worktree_root: Path
    log_dir: Path
    events_log_path: Path
    not_needed_review_state_path: Path
    report_dir: Path


class SemanticConfigInputs(TypedDict, total=False):
    semantic_review_mode: str
    stale_read_gate: str
    force_integration_review: bool
    semantic_review_provider: str
    semantic_fix_provider: str
    semantic_review_trigger: str
    max_semantic_review_rounds: int
    max_semantic_fix_retries: int
    semantic_review_timeout_seconds: int
    semantic_review_ack_timeout_seconds: int
    semantic_review_auto_retry: bool
    semantic_review_retry_backoff_seconds: int
    semantic_fix_timeout_seconds: int
    semantic_fix_idle_timeout_seconds: int
    semantic_ci_timeout_seconds: int
    semantic_attempt_timeout_seconds: int


class DispatcherConfigInputs(TypedDict):
    parent_issue_number: int
    parent_queue: ParentQueueConfig
    apply: bool
    run_state_path: Path
    worktree_root: Path
    log_dir: Path
    events_log_path: Path
    not_needed_review_state_path: Path
    report_dir: Path
    dispatch_target: DispatchTarget | None
    profile: str | None
    child_review_gate: str
    final_acceptance_review: str
    ci_command: list[str] | None
    dag_ignore_patterns: tuple[re.Pattern[str], ...]
    dag_hotspot_patterns: tuple[re.Pattern[str], ...]
    dag_hotspot_ignore_patterns: tuple[re.Pattern[str], ...]
    dag_similarity_threshold: float
    execution_profile_config: ExecutionProfileConfig
    reviewer_by_target: dict[str, ReviewerBot]
    consistency_mode: ConsistencyMode
    consistency_repair_allowlist: frozenset[str]
    semantic_review_mode: str
    stale_read_gate: str
    force_integration_review: bool


def _optional_text(value: object) -> str | None:
    if value is None or isinstance(value, str):
        return value
    return cast(str, value)


_DISPATCH_TARGET_HELP = (
    "Agent dispatch target. Resolved from the CLI flag, then orchestune.toml, "
    "then the environment default (GitHub Actions uses 'cloud-routine'; "
    "otherwise 'auto'). 'auto' detects a local CLI on PATH (claude, then agy, "
    "codex, grok) and dispatches to it. If none is found, it warns and falls "
    "back to a dummy launch. 'local' is a dummy launch (no-op). "
    "'cloud-routine' dispatches to a Claude Code cloud routine. "
    "'codex-cloud' dispatches to the Codex Cloud CLI. "
    "'claude-cli', 'agy-cli', 'codex-cli', and 'grok-cli' dispatch to that local CLI."
)


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError(f"must be greater than 0 (got {parsed})")
    return parsed


def _non_negative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError(
            f"0以上の整数を指定してください (got {parsed})"
        )
    return parsed


def _add_core_cli_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-p",
        "--parent-issue",
        type=_positive_int,
        default=None,
        help=(
            "Parent GitHub Issue that groups the work "
            "(inferred from the current branch when omitted)."
        ),
    )
    parser.add_argument(
        "--parents",
        type=str,
        default=None,
        help=(
            "Comma-separated parent GitHub Issue numbers to run sequentially "
            "(cannot be combined with -p/--parent-issue)."
        ),
    )
    add_apply_switch(parser, help="Update labels, create worktrees, and launch agents.")
    parser.add_argument(
        "--dispatch-target",
        choices=[
            "local",
            "cloud-routine",
            "codex-cloud",
            "claude-cli",
            "agy-cli",
            "codex-cli",
            "grok-cli",
            "auto",
        ],
        default=None,
        help=_DISPATCH_TARGET_HELP,
    )
    parser.add_argument(
        "--max-concurrent",
        type=_non_negative_int,
        default=None,
        help=(
            "Maximum number of subtask agents to run at once "
            "(TOML value, or 2 when omitted)."
        ),
    )


def _add_dispatch_profile_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--dispatch-profile",
        type=str,
        default=None,
        help=(
            "Operational dispatch profile name from [dispatch_profiles.<name>] "
            "(built-ins: integrate-loop, integrate-once, worker-loop)."
        ),
    )


def _add_execution_cli_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--profile",
        type=str,
        default=None,
        help=(
            "Model and reasoning profile for this whole run "
            "(overrides the task setting)."
        ),
    )
    parser.add_argument(
        "--child-review-gate",
        choices=["required", "off"],
        default=None,
        help=(
            "Gate that checks a child task's passing review evidence "
            "(verdict=pass and matching SHA). Default: required. off skips the check."
        ),
    )
    parser.add_argument(
        "--semantic-review-mode",
        choices=["required", "advisory", "off"],
        default=None,
        help="Layer-2 semantic review of the integration PR (default: required).",
    )
    parser.add_argument(
        "--final-acceptance-review",
        choices=["advisory", "off"],
        default=None,
        help=(
            "Request an acceptance-criteria review on the final integration PR "
            "(default: advisory)."
        ),
    )
    parser.add_argument(
        "--force-integration-review",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Force an integration PR review even on the single-task fast path.",
    )
    parser.add_argument(
        "--allow-unsafe-agent-execution",
        action="store_true",
        default=False,
        help=(
            "Explicitly allow approval and sandbox bypass (full permissions) "
            "for local CLIs (claude, agy, codex, grok) when launching with "
            "--apply. Preview succeeds without this flag and does not launch."
        ),
    )


def _add_integrate_only_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--integrate-only",
        action="store_true",
        default=False,
        help=(
            "Run only dependency promotion, integration, rebase, and GC without "
            "launching new Push tasks (does not require --allow-unsafe-agent-execution)."
        ),
    )


def _add_loop_cli_arguments(parser: argparse.ArgumentParser) -> None:
    _add_integrate_only_argument(parser)
    group = parser.add_argument_group("Continuous dispatch")
    group.add_argument(
        "--loop",
        action="store_true",
        help="Repeat apply cycles until a stop condition is reached.",
    )
    for option, help_text in (
        ("--interval", "Seconds between cycles (default: 180)."),
        ("--max-cycles", "Maximum number of cycles."),
        ("--max-duration-seconds", "Maximum runtime in seconds (default: 28800)."),
        (
            "--max-consecutive-errors",
            "Stop after this many consecutive errors (default: 3).",
        ),
    ):
        group.add_argument(option, type=_positive_int, help=help_text)
    group.add_argument(
        "--bell",
        action="store_true",
        help="Ring the terminal bell when the loop stops.",
    )
    group.add_argument(
        "--stop-at-final-pr",
        action="store_true",
        help="Stop as soon as the final integration PR is ready instead of waiting for parent close.",
    )


def _add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    _add_core_cli_arguments(parser)
    _add_dispatch_profile_argument(parser)
    _add_execution_cli_arguments(parser)
    _add_loop_cli_arguments(parser)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="orchestune dispatch",
        description=(
            "Scheduler-driven dispatcher: select and dispatch one cycle "
            "(preview by default; pass --apply to apply)."
        ),
    )
    _add_cli_arguments(parser)
    return parser


def _get_current_git_branch(cwd: Path | None = None) -> str:
    try:
        result = run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd, check=False)
        if result.returncode == 0:
            return result.stdout.strip()
    except OSError:
        pass
    return ""


def _parse_parents_arg(raw: str) -> tuple[int, ...]:
    stripped = raw.strip()
    if not stripped:
        raise config_contracts.ConfigError(
            "--parents must be a comma-separated list of positive integers"
        )
    parts = [part.strip() for part in stripped.split(",")]
    if any(not part for part in parts):
        raise config_contracts.ConfigError(
            "--parents must be a comma-separated list of positive integers"
        )
    parsed: list[int] = []
    seen: set[int] = set()
    for part in parts:
        try:
            num = int(part)
        except ValueError as exc:
            raise config_contracts.ConfigError(
                f"--parents contains non-integer value: {part!r}"
            ) from exc
        if num <= 0:
            raise config_contracts.ConfigError(
                f"--parents values must be positive integers (got {num})"
            )
        if num in seen:
            raise config_contracts.ConfigError(
                f"--parents contains duplicate issue number: {num}"
            )
        seen.add(num)
        parsed.append(num)
    return tuple(parsed)


def resolve_parent_issue(cli_parent_issue: int | None, cwd: Path | None = None) -> int:
    """Resolve parent issue number: CLI flag -> branch inference -> ConfigError."""
    if cli_parent_issue is not None:
        if cli_parent_issue <= 0:
            raise config_contracts.ConfigError(
                "parent issue must be a positive integer"
            )
        return cli_parent_issue

    branch = _get_current_git_branch(cwd)
    match = re.match(r"^parent/issue-([1-9][0-9]*)$", branch)
    if match:
        return int(match.group(1))

    raise config_contracts.ConfigError(
        "the following argument is required: -p / --parent-issue "
        "(or infer from parent/issue-<int> branch)"
    )


class _PathArgs:
    def __init__(
        self,
        run_state_path: str | Path | None = None,
        worktree_root: str | Path | None = None,
    ):
        self.run_state_path = run_state_path
        self.worktree_root = worktree_root


def _default_resolve_dispatch_shared_paths(
    args: PathOverrides,
    cwd: Path | None,
) -> tuple[Path, Path]:
    target_cwd = cwd or Path.cwd()
    try:
        workspace = resolve_claim_workspace(
            target_cwd,
            explicit_state_path=getattr(args, "run_state_path", None),
            explicit_worktree_root=getattr(args, "worktree_root", None),
        )
        return workspace.run_state_path, workspace.worktree_root
    except (subprocess.CalledProcessError, OSError, RuntimeError):
        state_path = getattr(args, "run_state_path", None)
        state = (
            Path(state_path)
            if state_path is not None
            else target_cwd / "run_state.json"
        )
        wt_path = getattr(args, "worktree_root", None)
        wt = Path(wt_path) if wt_path is not None else target_cwd / "worktrees"
        return state.resolve(), wt.resolve()


def _toml_path(table: TomlTable, key: str) -> str | Path | None:
    value = table.get(key)
    if value is None or isinstance(value, str | Path):
        return value
    return cast(str, value)


def _resolve_paths(
    toml_data: TomlTable,
    primary_root: Path,
    target_cwd: Path | None = None,
    resolve_paths_fn: Callable[[PathOverrides, Path | None], tuple[Path, Path]]
    | None = None,
) -> ResolvedPaths:
    if resolve_paths_fn is None:
        resolve_paths_fn = _default_resolve_dispatch_shared_paths
    try:
        run_state_path, worktree_root = resolve_paths_fn(
            _PathArgs(
                _toml_path(toml_data, "run_state_path"),
                _toml_path(toml_data, "worktree_root"),
            ),
            target_cwd,
        )
    except (OSError, RuntimeError, subprocess.CalledProcessError) as e:
        raise config_contracts.ConfigError(
            f"unable to resolve repository workspace: {e}"
        ) from e

    def relative(key: str, default: str) -> Path:
        return claim_workspace.resolve_relative_to(
            primary_root, _toml_path(toml_data, key), default
        )

    return {
        "run_state_path": run_state_path,
        "worktree_root": worktree_root,
        "log_dir": relative("log_dir", "logs"),
        "events_log_path": relative("events_log_path", "events.jsonl"),
        "not_needed_review_state_path": relative(
            "not_needed_review_state_path", "not_needed_review_state.json"
        ),
        "report_dir": relative("report_dir", ".orchestune/reports/dispatch"),
    }


def _resolve_cloud_settings(
    toml_data: TomlTable,
) -> tuple[str | None, str | None, str | None]:
    routine_id = _optional_text(
        os.environ.get(ROUTINE_ID_ENV_VAR) or toml_data.get("routine_id")
    )
    routine_token = os.environ.get(ROUTINE_TOKEN_ENV_VAR)
    codex_cloud_env = _optional_text(
        os.environ.get("ORCHESTUNE_CODEX_CLOUD_ENV") or toml_data.get("codex_cloud_env")
    )
    return routine_id, routine_token, codex_cloud_env


def _resolve_integrate_only(
    args: DispatchCliArgs,
    toml_data: TomlTable,
    dispatch_profile: DispatchProfile | None,
) -> bool:
    toml_integrate_only = bool(toml_data.get("integrate_only"))
    profile_integrate_only = (
        dispatch_profile.integrate_only if dispatch_profile is not None else None
    )
    if toml_integrate_only and profile_integrate_only is False:
        raise config_contracts.ConfigError(
            "dispatch profile cannot set integrate_only=false when top-level integrate_only=true"
        )
    cli_integrate_only = bool(getattr(args, "integrate_only", False))
    return cli_integrate_only or (profile_integrate_only is True) or toml_integrate_only


def format_dispatch_profile_log(
    profile_name: str,
    config: DispatcherConfig,
    loop_options: Any,
) -> str:
    """Format resolved allowed fields of a selected dispatch profile for stderr."""
    target_name = extract_target_name(config.dispatch_target)
    parts = [
        f"integrate_only={config.integrate_only}",
        f"dispatch_target={target_name}",
        f"loop={loop_options is not None}",
    ]
    if loop_options is not None:
        parts.extend(
            [
                f"interval={loop_options.interval}",
                f"max_cycles={loop_options.max_cycles}",
                f"max_duration_seconds={loop_options.max_duration_seconds}",
                f"max_consecutive_errors={loop_options.max_consecutive_errors}",
                f"bell={loop_options.bell}",
                f"stop_at_final_pr={loop_options.stop_at_final_pr}",
            ]
        )
    return f"dispatch_profile={profile_name!r} resolved: {' '.join(parts)}"


def _select_dispatch_profile(
    args: DispatchCliArgs, toml_data: TomlTable
) -> tuple[str | None, DispatchProfile | None, bool]:
    name = _optional_text(getattr(args, "dispatch_profile", None))
    profiles = extract_dispatch_profiles(toml_data)
    selected = select_dispatch_profile(profiles, name)
    return name, selected, _resolve_integrate_only(args, toml_data, selected)


def resolve_loop_cli_args(
    args: DispatchCliArgs,
    dispatch_profile: DispatchProfile | None,
) -> argparse.Namespace:
    """Merge CLI loop flags with the selected dispatch profile (CLI > profile)."""
    profile_loop = dispatch_profile.loop if dispatch_profile is not None else None
    profile_bell = dispatch_profile.bell if dispatch_profile is not None else None
    profile_stop = (
        dispatch_profile.stop_at_final_pr if dispatch_profile is not None else None
    )

    def _pick_int(name: str) -> int | None:
        cli_val = getattr(args, name, None)
        if cli_val is not None:
            return cast(int, cli_val)
        return (
            cast(int | None, getattr(dispatch_profile, name, None))
            if dispatch_profile is not None
            else None
        )

    return argparse.Namespace(
        loop=bool(getattr(args, "loop", False)) or (profile_loop is True),
        interval=_pick_int("interval"),
        max_cycles=_pick_int("max_cycles"),
        max_duration_seconds=_pick_int("max_duration_seconds"),
        max_consecutive_errors=_pick_int("max_consecutive_errors"),
        bell=bool(getattr(args, "bell", False)) or (profile_bell is True),
        stop_at_final_pr=bool(getattr(args, "stop_at_final_pr", False))
        or (profile_stop is True),
    )


def _resolve_and_build_target(
    args: DispatchCliArgs,
    toml_data: TomlTable,
    paths: ResolvedPaths,
    cloud_settings: tuple[str | None, str | None, str | None],
    execution_profile_config: ExecutionProfileConfig,
    build_target_fn: Callable[[TargetBuildConfig], object] | None = None,
    installed_review_vendors: frozenset[str] | None = None,
    *,
    dispatch_profile: DispatchProfile | None = None,
    integrate_only: bool | None = None,
) -> DispatchTarget | None:
    profile_target = dispatch_profile.dispatch_target if dispatch_profile else None
    configured_target = (
        args.dispatch_target
        or profile_target
        or _optional_text(toml_data.get("dispatch_target"))
    )
    target_name = configured_target or resolve_default_dispatch_target_name(os.environ)
    eff_integrate = (
        _resolve_integrate_only(args, toml_data, dispatch_profile)
        if integrate_only is None
        else integrate_only
    )
    target = cast(
        DispatchTarget | None,
        (build_target_fn or build_dispatch_target)(
            TargetBuildConfig(
                dispatch_target_name=target_name,
                routine_id=cloud_settings[0],
                routine_token=cloud_settings[1],
                log_dir=paths["log_dir"],
                local_cmd=_optional_text(toml_data.get("local_cmd")),
                codex_cloud_env=cloud_settings[2],
                allow_unsafe_agent_execution=bool(args.allow_unsafe_agent_execution),
                preview_only=not bool(args.apply),
                integrate_only=eff_integrate,
                reviewer_bot=cast(
                    ReviewerBotSetting, toml_data.get("reviewer_bot", "auto")
                ),
                reviewer_by_target=extract_reviewer_by_target(toml_data),
                installed_review_vendors=installed_review_vendors,
            )
        ),
    )
    if args.profile:
        validate_profile_for_target(
            args.profile, extract_target_name(target), execution_profile_config
        )
    return target


def _resolve_child_review_gate(args: DispatchCliArgs, toml_data: TomlTable) -> str:
    env_gate: str | None = None
    if "ORCHESTUNE_CHILD_REVIEW_GATE" in os.environ:
        raw_env = os.environ["ORCHESTUNE_CHILD_REVIEW_GATE"].strip()
        # Per design specification (#1031 section 160), invalid values across all sources
        # (including env var) are rejected as ConfigError even if shadowed by higher precedence.
        if raw_env not in VALID_CHILD_REVIEW_GATE_MODES:
            choices = ", ".join(repr(c) for c in sorted(VALID_CHILD_REVIEW_GATE_MODES))
            raise config_contracts.ConfigError(
                f"environment variable 'ORCHESTUNE_CHILD_REVIEW_GATE' must be one of: {choices}"
            )
        env_gate = raw_env

    cli_gate = getattr(args, "child_review_gate", None)
    if cli_gate is not None:
        return str(cli_gate)
    toml_gate = toml_data.get("child_review_gate")
    if toml_gate is not None:
        return str(toml_gate)
    return env_gate or "required"


def _resolve_semantic_review_mode(args: DispatchCliArgs, toml_data: TomlTable) -> str:
    env_mode: str | None = None
    if "ORCHESTUNE_SEMANTIC_REVIEW_MODE" in os.environ:
        raw_env = os.environ["ORCHESTUNE_SEMANTIC_REVIEW_MODE"].strip()
        if raw_env not in VALID_SEMANTIC_REVIEW_MODES:
            choices = ", ".join(repr(c) for c in sorted(VALID_SEMANTIC_REVIEW_MODES))
            raise config_contracts.ConfigError(
                "environment variable 'ORCHESTUNE_SEMANTIC_REVIEW_MODE' "
                f"must be one of: {choices}"
            )
        env_mode = raw_env
    cli_mode = getattr(args, "semantic_review_mode", None)
    if cli_mode is not None:
        return str(cli_mode)
    toml_mode = toml_data.get("semantic_review_mode")
    if toml_mode is not None:
        return str(toml_mode)
    if env_mode is not None:
        return env_mode
    return "off" if os.environ.get("ORCHESTUNE_SEMANTIC_REVIEW") == "0" else "required"


def _resolve_final_acceptance_review(
    args: DispatchCliArgs, toml_data: TomlTable
) -> str:
    key = "ORCHESTUNE_FINAL_ACCEPTANCE_REVIEW"
    env_mode = os.environ[key].strip() if key in os.environ else None
    if env_mode is not None and env_mode not in VALID_FINAL_ACCEPTANCE_REVIEW_MODES:
        raise config_contracts.ConfigError(
            f"environment variable {key!r} must be 'advisory' or 'off'"
        )
    cli_mode = getattr(args, "final_acceptance_review", None)
    return str(
        cli_mode
        if cli_mode is not None
        else toml_data.get("final_acceptance_review", env_mode or "advisory")
    )


def _extract_semantic_config_kwargs(
    args: DispatchCliArgs,
    toml_data: TomlTable,
) -> SemanticConfigInputs:
    semantic_keys = (
        "semantic_review_provider",
        "semantic_fix_provider",
        "semantic_review_trigger",
        "max_semantic_review_rounds",
        "max_semantic_fix_retries",
        "semantic_review_timeout_seconds",
        "semantic_review_ack_timeout_seconds",
        "semantic_review_auto_retry",
        "semantic_review_retry_backoff_seconds",
        "semantic_fix_timeout_seconds",
        "semantic_fix_idle_timeout_seconds",
        "semantic_ci_timeout_seconds",
        "semantic_attempt_timeout_seconds",
    )
    force_rev = getattr(args, "force_integration_review", None)
    mode = _resolve_semantic_review_mode(args, toml_data)
    selected: SemanticConfigInputs = {
        "semantic_review_mode": mode,
        "stale_read_gate": _resolved_stale_read_gate(toml_data, mode),
        "force_integration_review": cast(
            bool,
            force_rev
            if force_rev is not None
            else toml_data.get("force_integration_review", False),
        ),
    }
    extras = {key: toml_data[key] for key in semantic_keys if key in toml_data}
    return cast(SemanticConfigInputs, {**selected, **extras})


def _resolved_stale_read_gate(toml_data: TomlTable, mode: str) -> str:
    """TOML value or the advisory default. No dedicated env var or CLI flag."""
    gate = str(toml_data.get("stale_read_gate", "advisory"))
    message = stale_read_gate_conflict(
        gate,
        mode,
        review_enabled=os.environ.get("ORCHESTUNE_SEMANTIC_REVIEW", "1") != "0",
    )
    if message is not None:
        raise config_contracts.ConfigError(message)
    return gate


def _extract_dag_config_kwargs(toml_data: TomlTable) -> dict[str, object]:
    extracted_similarity = extract_dag_similarity_threshold(toml_data)
    return {
        "dag_ignore_patterns": compile_extra_ignore_patterns(
            extract_dag_ignore_patterns(toml_data)
        ),
        "dag_hotspot_patterns": compile_hotspot_patterns(
            extract_dag_hotspot_patterns(toml_data)
        ),
        "dag_hotspot_ignore_patterns": compile_hotspot_ignore_patterns(
            extract_dag_hotspot_ignore_patterns(toml_data)
        ),
        "dag_similarity_threshold": (
            extracted_similarity
            if extracted_similarity is not None
            else DEFAULT_SIMILARITY_THRESHOLD
        ),
    }


def _assemble_dispatcher_config(
    args: DispatchCliArgs,
    toml_data: TomlTable,
    paths: Mapping[str, Path] | ResolvedPaths,
    parent_issue: int,
    dispatch_target: DispatchTarget | None,
    execution_profile_config: ExecutionProfileConfig,
    forge: Forge | None = None,
    *,
    parent_queue: ParentQueueConfig | None = None,
    integrate_only: bool | None = None,
) -> DispatcherConfig:
    ci_raw = toml_data.get("ci_command")
    ci_cmd = parse_ci_command(ci_raw) if ci_raw is not None else None
    repair_codes = list(toml_data.get("consistency_repair_code", []))
    config_kwargs: dict[str, object] = {
        "parent_issue_number": parent_issue,
        "parent_queue": parent_queue or ParentQueueConfig(mode=EpicQueueMode.SINGLE),
        "apply": args.apply,
        **cast(ResolvedPaths, paths),
        "dispatch_target": dispatch_target,
        "profile": args.profile,
        "child_review_gate": _resolve_child_review_gate(args, toml_data),
        "final_acceptance_review": _resolve_final_acceptance_review(args, toml_data),
        "ci_command": ci_cmd,
        **_extract_dag_config_kwargs(toml_data),
        "execution_profile_config": execution_profile_config,
        "reviewer_by_target": extract_reviewer_by_target(toml_data),
        "consistency_mode": ConsistencyMode(
            cast(str, toml_data.get("consistency_mode", "off"))
        ),
        "consistency_repair_allowlist": frozenset(cast(list[str], repair_codes)),
        **runtime_tuning_overrides(toml_data),
        **_extract_semantic_config_kwargs(args, toml_data),
    }
    if args.max_concurrent is not None:
        config_kwargs["max_concurrent"] = args.max_concurrent
    effective_integrate_only = (
        bool(getattr(args, "integrate_only", False))
        if integrate_only is None
        else integrate_only
    )
    if effective_integrate_only:
        config_kwargs["integrate_only"] = True
    return _build_dispatcher_config(config_kwargs, forge)


def _build_dispatcher_config(
    config_kwargs: dict[str, object], forge: Forge | None
) -> DispatcherConfig:
    typed = cast(DispatcherConfigInputs, config_kwargs)
    try:
        if forge is None:
            return DispatcherConfig(**typed)
        return DispatcherConfig(**typed, forge=forge)
    except ValueError as exc:
        if "max_active_epics" in str(exc):
            raise config_contracts.ConfigError(str(exc)) from exc
        raise


def _dispatch_cli_args(
    cli_args: list[str] | None, parsed_args: DispatchCliArgs | None
) -> DispatchCliArgs:
    """Use a completed parse when the caller already has one."""
    if parsed_args is None:
        return cast(DispatchCliArgs, build_arg_parser().parse_args(cli_args))
    return parsed_args


def resolve_parent_target(
    args: DispatchCliArgs, cwd: Path | None = None
) -> tuple[int, ParentQueueConfig]:
    """Resolve parent target and EPIC queue mode in priority order."""
    raw_parents = getattr(args, "parents", None)
    parent_issue = getattr(args, "parent_issue", None)
    if parent_issue is not None and raw_parents is not None:
        raise config_contracts.ConfigError(
            "--parents cannot be combined with -p / --parent-issue"
        )
    if parent_issue is not None:
        if parent_issue <= 0:
            raise config_contracts.ConfigError(
                "parent issue must be a positive integer"
            )
        return parent_issue, ParentQueueConfig(mode=EpicQueueMode.SINGLE)
    if raw_parents is not None:
        explicit_parents = _parse_parents_arg(raw_parents)
        return explicit_parents[0], ParentQueueConfig(
            mode=EpicQueueMode.EXPLICIT,
            explicit_parents=explicit_parents,
        )
    branch = _get_current_git_branch(cwd)
    match = re.match(r"^parent/issue-([1-9][0-9]*)$", branch)
    if match:
        return int(match.group(1)), ParentQueueConfig(mode=EpicQueueMode.SINGLE)
    return 0, ParentQueueConfig(mode=EpicQueueMode.AUTO)


def _resolve_parent_and_queue(
    args: DispatchCliArgs, target_cwd: Path
) -> tuple[int, ParentQueueConfig]:
    return resolve_parent_target(args, target_cwd)


def _load_validated_toml(
    target_cwd: Path, load_config_fn: Callable[[Path], TomlTable] | None
) -> tuple[Path, TomlTable]:
    primary_root, checkout_root = claim_workspace.resolve_checkout_roots(target_cwd)
    raw_toml = (
        find_and_load_config_file(checkout_root, primary_root=primary_root)
        if load_config_fn is None
        else load_config_fn(checkout_root)
    )
    return primary_root, validate_toml_config(raw_toml) if raw_toml else {}


def _resolve_target_and_config(
    args: DispatchCliArgs,
    toml_data: TomlTable,
    target_cwd: Path,
    primary_root: Path,
    *,
    forge: Forge | None,
    build_target_fn: Callable[[TargetBuildConfig], object] | None,
    resolve_paths_fn: Callable[[PathOverrides, Path | None], tuple[Path, Path]] | None,
    selected_profile: DispatchProfile | None,
    integrate_only: bool,
) -> DispatcherConfig:
    parent_issue, parent_queue = _resolve_parent_and_queue(args, target_cwd)
    paths = _resolve_paths(
        toml_data, primary_root, target_cwd, resolve_paths_fn=resolve_paths_fn
    )
    exec_cfg = extract_execution_profile_config(toml_data)
    vendors = frozenset(n for n in ("claude", "codex") if shutil.which(n))
    target = _resolve_and_build_target(
        args,
        toml_data,
        paths,
        _resolve_cloud_settings(toml_data),
        exec_cfg,
        build_target_fn=build_target_fn,
        installed_review_vendors=vendors,
        dispatch_profile=selected_profile,
        integrate_only=integrate_only,
    )
    config = _assemble_dispatcher_config(
        args,
        toml_data,
        paths,
        parent_issue,
        target,
        exec_cfg,
        forge=forge,
        parent_queue=parent_queue,
        integrate_only=integrate_only,
    )
    _finalize_loaded_config(config, target_cwd, vendors)
    return config


def load_and_resolve_config(
    cli_args: list[str] | None = None,
    cwd: Path | None = None,
    forge: Forge | None = None,
    *,
    load_config_fn: Callable[[Path], TomlTable] | None = None,
    build_target_fn: Callable[[TargetBuildConfig], object] | None = None,
    resolve_paths_fn: Callable[[PathOverrides, Path | None], tuple[Path, Path]]
    | None = None,
    parsed_args: DispatchCliArgs | None = None,
    on_dispatch_profile_resolved: Callable[
        [str | None, DispatchProfile | None, argparse.Namespace], None
    ]
    | None = None,
) -> DispatcherConfig:
    """End-to-end config resolution: CLI parsing -> TOML validation -> DispatcherConfig."""
    args = _dispatch_cli_args(cli_args, parsed_args)
    target_cwd = cwd or Path.cwd()
    primary_root, toml_data = _load_validated_toml(target_cwd, load_config_fn)
    profile_name, selected_profile, integrate_only = _select_dispatch_profile(
        args, toml_data
    )
    config = _resolve_target_and_config(
        args,
        toml_data,
        target_cwd,
        primary_root,
        forge=forge,
        build_target_fn=build_target_fn,
        resolve_paths_fn=resolve_paths_fn,
        selected_profile=selected_profile,
        integrate_only=integrate_only,
    )
    if on_dispatch_profile_resolved is not None:
        on_dispatch_profile_resolved(
            profile_name,
            selected_profile,
            resolve_loop_cli_args(args, selected_profile),
        )
    return config


def _finalize_loaded_config(
    config: DispatcherConfig,
    target_cwd: Path,
    installed_review_vendors: frozenset[str],
) -> None:
    config.installed_review_vendors = installed_review_vendors
    _resolve_report_override(config, target_cwd)
    _warn_integrate_only_unsafe_semantic_fix(config)


def _resolve_report_override(config: DispatcherConfig, target_cwd: Path) -> None:
    if "ORCHESTUNE_DISPATCH_REPORT_PATH" in os.environ:
        value = os.environ["ORCHESTUNE_DISPATCH_REPORT_PATH"]
        if not value.strip():
            raise config_contracts.ConfigError(
                "ORCHESTUNE_DISPATCH_REPORT_PATH must not be empty"
            )
        candidate = Path(value)
        config.report_path = (
            candidate if candidate.is_absolute() else target_cwd / candidate
        )
        try:
            _check_target(config.report_path, config)
        except ValueError as exc:
            raise config_contracts.ConfigError(str(exc)) from exc


_LOCAL_UNSAFE_FIX_PROVIDERS = frozenset(
    {"claude-cli", "codex-cli", "agy-cli", "grok-cli"}
)


def _warn_integrate_only_unsafe_semantic_fix(config: DispatcherConfig) -> None:
    """Warn immediately on startup when --integrate-only lacks unsafe opt-in for Layer-2 fix."""
    if not config.apply or not config.integrate_only:
        return
    if config.semantic_review_mode not in {"required", "advisory"}:
        return
    target = config.dispatch_target
    if not getattr(target, "requires_unsafe_opt_in", False):
        return
    target_name = getattr(target, "target_name", None)
    resolved_target = target_name if isinstance(target_name, str) else "local"
    fix_provider = (
        resolved_target
        if config.semantic_fix_provider == "auto"
        else config.semantic_fix_provider
    )
    if fix_provider not in _LOCAL_UNSAFE_FIX_PROVIDERS:
        return
    print(
        "Warning: --integrate-only is running without --allow-unsafe-agent-execution "
        f"for local semantic fix provider {fix_provider!r}; Layer-2 semantic review "
        "auto-fix cannot launch and will stop with 'fix_provider_unavailable' if "
        "required. Re-run with --allow-unsafe-agent-execution to enable auto-fix "
        "(or --semantic-review-mode off to skip Layer-2 review).",
        file=sys.stderr,
    )
