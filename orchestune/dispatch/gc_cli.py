"""Command-line interface for local handoff-ready reservation cleanup."""

from __future__ import annotations

import argparse
import math
import sys
from collections.abc import Sequence
from pathlib import Path

from orchestune.dispatch.gc.handoff import GcRequest
from orchestune.dispatch.gc.local_cleanup import LocalCleanupItem
from orchestune.dispatch.gc_service import GcItemResult, run_handoff_gc
from orchestune.infra.apply_mode import add_apply_switch
from orchestune.infra.cli_output import Block, CliOutput, make_output

_TABLE_HEADERS = ("ISSUE", "RESULT", "ACTION", "REASON", "WORKTREE")
_LOCAL_HEADERS = ("KIND", "ISSUE", "ACTION", "REASON", "TARGET")


def _timeout_value(value: str) -> float:
    try:
        timeout = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("timeout must be a number") from exc
    if not math.isfinite(timeout) or timeout < 0:
        raise argparse.ArgumentTypeError(
            "timeout must be a finite number greater than or equal to zero"
        )
    return timeout


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="orchestune gc",
        description="Resume verified completion policies and collect interactive worktrees.",
    )
    add_apply_switch(parser, help="apply completion policies and collect worktrees")
    parser.add_argument(
        "--state",
        type=Path,
        help="run_state.json path (relative paths use the primary checkout)",
    )
    parser.add_argument(
        "--timeout",
        type=_timeout_value,
        default=0.0,
        help="lock wait in seconds (default: 0)",
    )
    return parser


def _worktree_action(item: GcItemResult, preview: bool) -> str:
    if not preview:
        return item.worktree_action
    return {
        "remove": "would_remove",
        "retain": "would_retain",
        "absent": "absent",
    }.get(item.worktree_action, item.worktree_action)


def _write_lines(output: CliOutput, lines: Sequence[str]) -> None:
    """Write literal lines through the shared output layer (plain text is unchanged)."""
    for line in lines:
        output.emit(output.text_block(line))


def _print_items(items: tuple[GcItemResult, ...], preview: bool) -> None:
    output = make_output(sys.stdout)
    # Plain mode keeps the fixed-width layout; the rich form is the shared table,
    # which is boxed when it fits and stacked (never truncated) when it does not.
    plain = ["ISSUE  RESULT      ACTION         REASON                    WORKTREE"]
    rows: list[tuple[str, str, str, str, str]] = []
    for item in items:
        result = item.result or "-"
        worktree = f"{_worktree_action(item, preview)}: {item.worktree_path}"
        plain.append(
            f"#{item.issue_number:<5} {result:<11} "
            f"{item.action:<14} {item.reason:<25} {worktree}"
        )
        rows.append(
            (f"#{item.issue_number}", result, item.action, item.reason, worktree)
        )
    table = output.table_block(_TABLE_HEADERS, rows)
    text = output.text_block("\n".join(plain))
    output.emit(Block(text.plain, table.rich, table.soft_wrap))


def _print_summary(
    items: tuple[GcItemResult, ...], skipped: int, exit_code: int, preview: bool
) -> None:
    lines = []
    if not items:
        if exit_code == 0:
            lines.append("No handoff-ready reservations found.")
        elif exit_code == 22:
            lines.append("GC stopped because it could not acquire a required lock.")
        else:
            lines.append("GC stopped because state could not be read or persisted.")
    action = "would release" if preview else "released"
    count = sum(1 for item in items if item.action in {"would_release", "released"})
    held = sum(1 for item in items if item.action == "held")
    failed = sum(1 for item in items if item.action == "failed")
    lines.append(
        f"Summary: {count} {action}, {held} held, {failed} failed, {skipped} skipped"
    )
    if exit_code:
        lines.append(f"GC exited with status {exit_code}.")
    _write_lines(make_output(sys.stdout), lines)


def _print_local_cleanups(items: Sequence[LocalCleanupItem], preview: bool) -> None:
    output = make_output(sys.stdout)
    output.emit(output.text_block("Local cleanup:"))
    plain = ["KIND      ISSUE   ACTION         REASON                    TARGET"]
    rows: list[tuple[str, str, str, str, str]] = []
    for item in items:
        issue = f"#{item.issue_number}" if item.issue_number is not None else "-"
        plain.append(
            f"{item.kind:<9} {issue:<7} {item.action:<14} {item.reason:<25} {item.name}"
        )
        rows.append((item.kind, issue, item.action, item.reason, item.name))
    table = output.table_block(_LOCAL_HEADERS, rows)
    text = output.text_block("\n".join(plain))
    output.emit(Block(text.plain, table.rich, table.soft_wrap))
    wt_verb = "would remove" if preview else "removed"
    br_verb = "would delete" if preview else "deleted"
    wt_count = sum(
        1
        for i in items
        if i.kind == "worktree"
        and i.action in {"would_remove", "removed", "would_prune", "pruned"}
    )
    br_count = sum(
        1
        for i in items
        if i.kind == "branch" and i.action in {"would_delete", "deleted"}
    )
    held = sum(1 for i in items if i.action == "held")
    failed = sum(1 for i in items if i.action == "failed")
    output.emit(
        output.text_block(
            f"Local cleanup summary: {wt_count} worktrees {wt_verb}, {br_count} branches {br_verb}, {held} held, {failed} failed"
        )
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    request = GcRequest(
        state_path=args.state,
        apply=args.apply,
        timeout_seconds=args.timeout,
    )
    result = run_handoff_gc(request)
    if not args.apply:
        _write_lines(
            make_output(sys.stdout),
            ["Preview only; no state, worktree, or GitHub changes were made."],
        )
    if result.items:
        _print_items(result.items, not args.apply)
    _print_summary(result.items, result.skipped, result.exit_code, not args.apply)
    try:
        local_cleanups = result.local_cleanups
    except AttributeError:
        local_cleanups = ()
    if local_cleanups:
        _print_local_cleanups(local_cleanups, not args.apply)
    return result.exit_code
