"""CLI entrypoint for ``orchestune maintenance`` (#1997)."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from orchestune.claim.workspace import (
    resolve_checkout_roots,
    resolve_claim_workspace,
    resolve_relative_to,
)
from orchestune.config_contracts import ConfigError
from orchestune.config_schema import validate_toml_config
from orchestune.forge import ForgeError
from orchestune.infra.apply_mode import add_apply_switch
from orchestune.infra.process_utils import FileLockContentionError
from orchestune.infra.repository_config import find_and_load_config_file
from orchestune.ledger.events_compaction import (
    EventsCompactionError,
    EventsCompactionLockError,
    EventsCompactionResult,
    compact_events_log,
)
from orchestune.ledger.run_state_compaction import (
    RunStateCompactionError,
    RunStateCompactionLockError,
    RunStateCompactionResult,
    compact_run_state,
)
from orchestune.maintenance.prune import (
    MaintenanceLockError,
    MaintenancePruneError,
    PruneResult,
    PruneTarget,
    prune_runtime_artifacts,
)
from orchestune.maintenance.stats import (
    collect_maintenance_stats,
    format_stats_json,
    format_stats_markdown,
)
from orchestune.maintenance.sync import SyncTarget, TelemetrySync


@dataclass(frozen=True, slots=True)
class _MaintenancePaths:
    primary_root: Path
    run_state_path: Path
    events_log_path: Path
    log_dir: Path
    report_dir: Path
    archive_dir: Path
    config: dict[str, object]


def _optional_path(config: dict[str, object], key: str) -> str | Path | None:
    value = config.get(key)
    if value is None:
        return None
    if isinstance(value, Path):
        return value
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"config key {key!r} must be a non-empty string")
    return value


def _resolve_paths() -> _MaintenancePaths:
    try:
        primary_root, checkout_root = resolve_checkout_roots(Path.cwd())
        config = validate_toml_config(
            find_and_load_config_file(checkout_root, primary_root=primary_root)
        )
        run_state_raw = _optional_path(config, "run_state_path")
        worktree_raw = _optional_path(config, "worktree_root")
        workspace = resolve_claim_workspace(
            explicit_state_path=run_state_raw,
            explicit_worktree_root=worktree_raw,
        )
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        raise ConfigError(f"unable to resolve maintenance paths: {exc}") from exc

    return _MaintenancePaths(
        primary_root=primary_root,
        run_state_path=workspace.run_state_path,
        events_log_path=resolve_relative_to(
            primary_root, _optional_path(config, "events_log_path"), "events.jsonl"
        ),
        log_dir=resolve_relative_to(
            primary_root, _optional_path(config, "log_dir"), "logs"
        ),
        report_dir=resolve_relative_to(
            primary_root,
            _optional_path(config, "report_dir"),
            ".orchestune/reports/dispatch",
        ),
        archive_dir=primary_root / ".orchestune" / "archives",
        config=config,
    )


def _serialize_events_result(res: EventsCompactionResult) -> dict[str, object]:
    return {
        "applied": res.applied,
        "total_lines": res.total_lines,
        "kept_lines": res.kept_lines,
        "compacted_lines": res.compacted_lines,
        "preserved_intent_ids": res.preserved_intent_ids,
        "archive_path": str(res.archive_path) if res.archive_path else None,
        "reason": res.reason,
    }


def _serialize_run_state_result(res: RunStateCompactionResult) -> dict[str, object]:
    return {
        "applied": res.applied,
        "removed_counts": dict(res.removed_counts),
        "archive_path": str(res.archive_path) if res.archive_path else None,
        "reason": res.reason,
    }


def _serialize_prune_result(res: PruneResult, target: str) -> dict[str, object]:
    return {
        "target": target,
        "applied": res.applied,
        "candidates": [
            {"target": c.target, "path": str(c.path), "size_bytes": c.size_bytes}
            for c in res.candidates
        ],
        "skipped_protected": res.skipped_protected,
        "freed_bytes": res.freed_bytes,
    }


def _run_compact(args: argparse.Namespace) -> int:
    if args.keep_days < 0 or args.keep_lines < 0:
        raise ValueError("keep_days and keep_lines must be >= 0")
    paths = _resolve_paths()
    archive = not bool(args.no_archive)
    payload: dict[str, object] = {
        "target": args.target,
        "applied": bool(args.apply),
    }

    if args.target in {"all", "events"}:
        ev = compact_events_log(
            paths.events_log_path,
            paths.run_state_path,
            keep_days=args.keep_days,
            keep_lines=args.keep_lines,
            apply=bool(args.apply),
            archive=archive,
            archive_dir=paths.archive_dir,
        )
        payload["events"] = _serialize_events_result(ev)

    if args.target in {"all", "run-state"}:
        rs = compact_run_state(
            paths.run_state_path,
            keep_days=args.keep_days,
            apply=bool(args.apply),
            archive=archive,
            archive_dir=paths.archive_dir,
        )
        payload["run_state"] = _serialize_run_state_result(rs)

    if args.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        mode = "applied" if args.apply else "preview"
        print(f"maintenance compact ({mode}, target={args.target})")
    return 0


def _run_prune(args: argparse.Namespace) -> int:
    if args.keep_days < 0 or args.keep_latest < 1:
        raise ValueError("keep_days must be >= 0 and keep_latest must be >= 1")
    paths = _resolve_paths()
    target = cast(Literal["all", "reports", "tmp", "logs"], args.target)
    res = prune_runtime_artifacts(
        repo_root=paths.primary_root,
        run_state_path=paths.run_state_path,
        report_dir=paths.report_dir,
        log_dir=paths.log_dir,
        target=cast(PruneTarget, target),
        keep_days=args.keep_days,
        keep_latest=args.keep_latest,
        apply=bool(args.apply),
    )
    if args.json:
        print(json.dumps(_serialize_prune_result(res, target), ensure_ascii=False))
    else:
        mode = "applied" if res.applied else "preview"
        print(
            f"maintenance prune ({mode}, target={target}): "
            f"candidates={len(res.candidates)}, skipped_protected={res.skipped_protected}, "
            f"freed_bytes={res.freed_bytes}"
        )
    return 0


def _run_stats(args: argparse.Namespace) -> int:
    if args.days < 0:
        raise ValueError("days must be >= 0")
    paths = _resolve_paths()
    report = collect_maintenance_stats(
        repo_root=paths.primary_root,
        events_log_path=paths.events_log_path,
        archive_dir=paths.archive_dir,
        report_dir=paths.report_dir,
        days=args.days,
        parent_issue=args.parent,
        include_github=bool(args.include_github),
    )
    if args.format == "json":
        print(format_stats_json(report))
    else:
        print(format_stats_markdown(report))
    return 0


def _sync_setting(config: dict[str, object], key: str) -> str:
    value = os.environ.get(f"ORCHESTUNE_{key.upper()}", config.get(key, ""))
    return value.strip() if isinstance(value, str) else ""


def _run_sync(args: argparse.Namespace) -> int:
    paths = _resolve_paths()
    bucket = _sync_setting(paths.config, "telemetry_bucket_uri")
    key = _sync_setting(paths.config, "telemetry_key_path")
    if not bucket and not key:
        print("maintenance sync: telemetry is not configured")
        return 0
    if not bucket or not key:
        print(
            "maintenance sync warning: both a telemetry bucket URI and a service-account key path are required; no upload",
            file=sys.stderr,
        )
        return 0

    ci = (
        os.environ.get("CI", "").lower() in {"true", "1"}
        or os.environ.get("GITHUB_ACTIONS") == "true"
    )
    source = os.environ.get("ORCHESTUNE_TELEMETRY_SOURCE", "ci" if ci else "local")
    target = SyncTarget.resolve(
        paths.primary_root, bucket, source, paths.primary_root / Path(key).expanduser()
    )
    result = TelemetrySync(
        paths.primary_root,
        paths.events_log_path,
        paths.archive_dir,
        paths.report_dir,
        target,
    ).run(apply=args.apply)
    if result.malformed:
        print(
            f"maintenance sync warning: skipped {result.malformed} malformed inputs",
            file=sys.stderr,
        )
    mode = "applied" if args.apply else "preview"
    print(
        f"maintenance sync ({mode}): records={sum(count for _, count in result.objects)}"
    )
    for uri, count in result.objects:
        print(f"  {uri} (records={count})")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="orchestune maintenance",
        description="Compact runtime ledgers and prune old dispatch artifacts",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    compact_p = sub.add_parser(
        "compact", help="Compact events.jsonl and run_state.json"
    )
    compact_p.add_argument(
        "--target", choices=("all", "events", "run-state"), default="all"
    )
    compact_p.add_argument("--keep-days", type=int, default=14)
    compact_p.add_argument("--keep-lines", type=int, default=500)
    compact_p.add_argument("--no-archive", action="store_true", default=False)
    compact_p.add_argument("--json", action="store_true", default=False)
    add_apply_switch(compact_p, help="apply compaction (preview by default)")

    prune_p = sub.add_parser(
        "prune", help="Prune old dispatch reports, .orchestune/tmp/, and logs"
    )
    prune_p.add_argument(
        "--target", choices=("all", "reports", "tmp", "logs"), default="all"
    )
    prune_p.add_argument("--keep-days", type=int, default=14)
    prune_p.add_argument("--keep-latest", type=int, default=5)
    prune_p.add_argument("--json", action="store_true", default=False)
    add_apply_switch(prune_p, help="delete eligible artifacts (preview by default)")

    stats_p = sub.add_parser(
        "stats", help="Aggregate offline (and optional GitHub) telemetry stats"
    )
    stats_p.add_argument("-p", "--parent", type=int, default=None)
    stats_p.add_argument("--days", type=int, default=14)
    stats_p.add_argument("--format", choices=("markdown", "json"), default="markdown")
    stats_p.add_argument("--include-github", action="store_true", default=False)
    sync_p = sub.add_parser(
        "sync", help="Sync opt-in telemetry to Google Cloud Storage"
    )
    add_apply_switch(sync_p, help="upload telemetry (preview by default)")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Entrypoint for ``orchestune maintenance``."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.subcommand == "compact":
            return _run_compact(args)
        if args.subcommand == "prune":
            return _run_prune(args)
        if args.subcommand == "stats":
            return _run_stats(args)
        if args.subcommand == "sync":
            return _run_sync(args)
        return 2
    except (
        EventsCompactionLockError,
        RunStateCompactionLockError,
        MaintenanceLockError,
        FileLockContentionError,
        ConfigError,
        ValueError,
    ) as exc:
        print(f"maintenance error: {exc}", file=sys.stderr)
        return 2
    except (
        EventsCompactionError,
        RunStateCompactionError,
        MaintenancePruneError,
        ForgeError,
        OSError,
    ) as exc:
        print(f"maintenance failed: {exc}", file=sys.stderr)
        return 1
