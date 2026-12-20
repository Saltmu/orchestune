"""Command-line interface for safe decomposition-generation replacement."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from typing import cast

from orchestune.forge import GitHubForge
from orchestune.infra.cli_output import CliOutput, make_output
from orchestune.replan.apply import (
    ReplanApplyForge,
    _parent_number,
    apply_replan,
    observe_replan,
)
from orchestune.replan.impact_models import (
    ImpactClassification,
    ImpactItem,
    ImpactReport,
)
from orchestune.replan.plan import load_replan_plan
from orchestune.replan.preview import ReplanPreview, build_replan_preview
from orchestune.replan.snapshot import collect_replan_snapshot

EXIT_SUCCESS = 0
EXIT_CONFIG = 2
EXIT_CONFIRMATION = 3
EXIT_PARTIAL = 4
EXIT_NOOP = 5
EXIT_CONFLICT = 6


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="orchestune replan",
        description="Preview or apply a safe replacement of unstarted Issue generations.",
    )
    parser.add_argument("--plan", default="decomposition_plan.md")
    parser.add_argument("--parent-issue", type=int)
    parser.add_argument("--template", default=".github/issue_template.md")
    parser.add_argument(
        "--before-parent",
        metavar="PATH",
        help="path to the parent Issue body before requirement changes",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="apply the preview after explicit confirmation",
    )
    parser.add_argument(
        "--confirm-preview", metavar="TOKEN", help="token printed by a fresh preview"
    )
    return parser


def _stdout() -> CliOutput:
    return make_output(sys.stdout)


def _stderr() -> CliOutput:
    return make_output(sys.stderr)


def _write_lines(output: CliOutput, lines: Sequence[str]) -> None:
    """Write literal lines through the shared output layer (plain text is unchanged)."""
    for line in lines:
        output.emit(output.text_block(line))


def _format_endpoint(subtask_id: str | None, issue_number: int | None) -> str:
    if subtask_id is None and issue_number is None:
        return "none"
    if subtask_id is None:
        return f"#{issue_number}"
    return f"{subtask_id} (#{issue_number})" if issue_number is not None else subtask_id


def _format_impact_item(item: ImpactItem) -> str:
    old_side = _format_endpoint(item.old_id, item.old_issue_number)
    new_side = _format_endpoint(item.new_id, item.new_issue_number)
    prs = (
        f" [PR {', '.join(f'#{n}' for n in item.evidence_pr_numbers)}]"
        if item.evidence_pr_numbers
        else ""
    )
    reval = (
        f" (revalidate: {', '.join(item.revalidate_targets)})"
        if item.revalidate_targets
        else ""
    )
    return (
        f"  [{item.classification.value}] {old_side}{prs} -> {new_side}: "
        f"{item.reason_code} — {item.reason_message}{reval}"
    )


def _render_impact_diff_lines(report: ImpactReport) -> list[str]:
    lines = ["Requirement / acceptance-criteria diff:"]
    parent_diff = report.parent_requirement_diff
    lines.append(
        f"  parent added: {', '.join(parent_diff.added) if parent_diff.added else 'none'}"
    )
    lines.append(
        f"  parent removed: {', '.join(parent_diff.removed) if parent_diff.removed else 'none'}"
    )
    for item in report.items:
        req = item.requirement_diff
        if req is None or (not req.added and not req.removed):
            continue
        lines.append(
            f"  {req.subject_id} added: {', '.join(req.added) or 'none'} | "
            f"removed: {', '.join(req.removed) or 'none'}"
        )
    added_edges = [f"{src}->{dst}" for src, dst in report.edge_diff.added]
    removed_edges = [f"{src}->{dst}" for src, dst in report.edge_diff.removed]
    lines.append("Dependency edge diff:")
    lines.append(f"  added: {', '.join(added_edges) if added_edges else 'none'}")
    lines.append(f"  removed: {', '.join(removed_edges) if removed_edges else 'none'}")
    lines.append(
        "Revalidation scope: "
        + (
            ", ".join(report.revalidate_targets)
            if report.revalidate_targets
            else "none"
        )
    )
    return lines


def _render_impact_section(preview: ReplanPreview, report: ImpactReport) -> list[str]:
    counts = {
        cls.value: sum(1 for item in report.items if item.classification is cls)
        for cls in ImpactClassification
    }
    summary = ", ".join(f"{name}={count}" for name, count in counts.items())
    lines = [
        f"Impact summary: {summary}",
        "Impact classifications & old-to-new mapping:",
        *(_format_impact_item(item) for item in report.items),
        *_render_impact_diff_lines(report),
    ]
    pending = [f"blocker: {reason}" for reason in report.blocking_reasons]
    pending.extend(
        f"{d.action}: {_format_endpoint(d.subject, d.issue_number)} — {d.reason}"
        for d in preview.decisions
        if d.action in {"manual-review", "conflict"}
    )
    if pending:
        lines.append("Pending operator decisions / holds:")
        lines.extend(f"  - {entry}" for entry in dict.fromkeys(pending))
    return lines


def _print_preview(preview: ReplanPreview, parent_issue: int) -> None:
    lines = [
        f"Replan preview for parent Issue #{parent_issue}",
        f"Plan revision: {preview.plan_revision}",
    ]
    report = getattr(preview, "impact_report", None)
    if report is not None:
        lines.extend(_render_impact_section(preview, report))
    for decision in preview.decisions:
        target = (
            f"{decision.subject} (#{decision.issue_number})"
            if decision.issue_number is not None
            else decision.subject
        )
        lines.append(f"{decision.action}: {target} — {decision.reason}")
    lines.append(f"Preview token: {preview.preview_token}")
    _write_lines(_stdout(), lines)


def _is_unsafe(preview: ReplanPreview) -> bool:
    if any(item.action in {"manual-review", "conflict"} for item in preview.decisions):
        return True
    report = getattr(preview, "impact_report", None)
    return bool(report is not None and not report.applicable)


def _refusal(args: argparse.Namespace, preview: ReplanPreview) -> int | None:
    """Return the exit code that refuses ``--apply``, or ``None`` to proceed."""
    if args.confirm_preview is None:
        _write_lines(_stderr(), ["Error: --apply requires --confirm-preview TOKEN"])
        return EXIT_CONFIRMATION
    if args.confirm_preview != preview.preview_token:
        _write_lines(
            _stderr(),
            ["Error: preview requires a fresh, conflict-free confirmation"],
        )
        return EXIT_CONFIRMATION
    if _is_unsafe(preview):
        _write_lines(
            _stderr(),
            ["Error: preview contains conflicts requiring manual review"],
        )
        return EXIT_CONFLICT
    return None


def _apply(
    args: argparse.Namespace, preview: ReplanPreview, forge: ReplanApplyForge
) -> int:
    refusal = _refusal(args, preview)
    if refusal is not None:
        return refusal
    try:
        result = apply_replan(
            args.plan,
            args.confirm_preview,
            forge=forge,
            template_path=args.template,
            parent_issue_number=args.parent_issue,
            before_parent_path=args.before_parent,
        )
    except ValueError as error:
        _write_lines(_stderr(), [f"Error: {error}"])
        return EXIT_CONFIRMATION
    except Exception as error:  # noqa: BLE001 - boundary: convert unexpected replan failures to the existing partial-result exit
        _write_lines(
            _stderr(),
            [
                "Error: replan did not complete; run a new preview before retrying: "
                f"{error}"
            ],
        )
        return EXIT_PARTIAL
    if result.degraded:
        _write_lines(
            _stderr(),
            ["Warning: replan partially applied; run a new preview before retrying."],
        )
        return EXIT_PARTIAL
    if not result.created_issue_numbers and not result.retired_issue_numbers:
        _write_lines(_stdout(), ["No-op: this generation is already active."])
        return EXIT_NOOP
    _write_lines(
        _stdout(),
        [
            f"Applied replan: created={len(result.created_issue_numbers)}, "
            f"reused={len(result.reused_issue_numbers)}, "
            f"retired={len(result.retired_issue_numbers)}"
        ],
    )
    return EXIT_SUCCESS


def main(argv: Sequence[str] | None = None) -> int:
    """Run a read-only preview by default and require its exact token for apply."""

    args = _build_arg_parser().parse_args(argv)
    try:
        forge = cast(ReplanApplyForge, GitHubForge())
        if args.before_parent is None:
            plan = load_replan_plan(args.plan)
            parent = _parent_number(plan.parent_issue_number, args.parent_issue)
            preview = build_replan_preview(plan, collect_replan_snapshot(forge, parent))
        else:
            observed = observe_replan(
                forge,
                args.plan,
                parent_issue_number=args.parent_issue,
                template_path=args.template,
                before_parent_path=args.before_parent,
            )
            parent, preview = observed.parent, observed.preview
    except (OSError, ValueError) as error:
        _write_lines(_stderr(), [f"Error: {error}"])
        return EXIT_CONFIG

    _print_preview(preview, parent)
    if not args.apply:
        if _is_unsafe(preview):
            _write_lines(
                _stderr(),
                ["Error: preview contains conflicts requiring manual review"],
            )
            return EXIT_CONFLICT
        return EXIT_SUCCESS
    return _apply(args, preview, forge)


if __name__ == "__main__":
    raise SystemExit(main())
