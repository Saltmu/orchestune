"""Unified auto-diagnosing operator recovery CLI (#2169, #2442)."""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path

from orchestune.forge import Forge, GitHubForge
from orchestune.infra.cli_output import make_output
from orchestune.recovery.contracts import (
    VALID_RECOVERY_TARGETS,
    RecoveryRequest,
    RecoveryResult,
)
from orchestune.recovery.plan_builder import format_recovery_plan_human
from orchestune.recovery.plan_contracts import RecoveryPlanRequest
from orchestune.recovery.plan_service import run_recovery_plan
from orchestune.recovery.service import recover_claim


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="orchestune recover",
        description="Auto-diagnose and recover an issue or local claim (preview by default, --apply to execute)",
    )
    parser.add_argument("--issue", type=int, required=True)
    parser.add_argument(
        "--apply", action="store_true", help="apply the diagnosed recovery plan"
    )
    parser.add_argument(
        "--plan",
        action="store_true",
        help="generate a structured recovery plan from stop cause and live state",
    )
    parser.add_argument(
        "--approve-plan",
        default=None,
        metavar="DIGEST",
        help="approve and apply only the recovery plan matching DIGEST",
    )
    parser.add_argument(
        "--to",
        default=None,
        choices=sorted(VALID_RECOVERY_TARGETS),
        help="explicit recovery target override (default: auto)",
    )
    parser.add_argument(
        "--confirm-external-stopped",
        action="store_true",
        help="confirm that an external execution has stopped",
    )
    parser.add_argument(
        "--allow-repo-mismatch",
        action="store_true",
        help="allow ledger-only release when worktree is absent or repository identity differs",
    )
    parser.add_argument(
        "--reason",
        help="audit reason (auto-filled from diagnosis when omitted)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit machine-readable JSON output",
    )
    parser.add_argument("--state", type=Path)
    parser.add_argument("--timeout", type=float, default=0)
    return parser


def _build_request(args: argparse.Namespace) -> RecoveryRequest:
    return RecoveryRequest(
        issue_number=args.issue,
        to="auto" if args.to is None else args.to,
        apply=args.apply,
        confirm_external_stopped=args.confirm_external_stopped,
        allow_repo_mismatch=args.allow_repo_mismatch,
        reason=args.reason,
        state_path=args.state,
        timeout_seconds=args.timeout,
    )


def _format_human_summary(result: RecoveryResult, *, applied: bool) -> str:
    diag = result.diagnostics
    lines = [
        f"Issue #{result.issue_number} | action={result.action} | success={result.success}",
    ]
    detected_parts: list[str] = []
    if diag.get("claim_id"):
        detected_parts.append(f"claim_id={diag['claim_id']}")
    if diag.get("owner_kind"):
        detected_parts.append(f"owner={diag['owner_kind']}")
    if diag.get("worktree_status"):
        detected_parts.append(f"worktree={diag['worktree_status']}")
    if diag.get("marker"):
        detected_parts.append(f"marker={diag['marker']}")
    if diag.get("issue_labels"):
        detected_parts.append(f"labels={','.join(diag['issue_labels'])}")
    if detected_parts:
        lines.append(f"Detected: {', '.join(detected_parts)}")

    summary = diag.get("plan_summary") or result.reason
    lines.append(f"Plan: {summary}")
    if result.reason and result.reason != summary:
        lines.append(f"Reason: {result.reason}")

    next_action = diag.get("next_action")
    if isinstance(next_action, str) and next_action.strip():
        if not applied or not result.success:
            lines.append(f"Next: {next_action}")
    elif not result.success:
        lines.append(
            "Next: inspect status with `orchestune status` or wait for active execution to finish."
        )
    return "\n".join(lines)


def _emit_result(result: RecoveryResult, *, json_output: bool, applied: bool) -> int:
    if json_output:
        output = make_output(machine=True)
        output.payload(json.dumps(asdict(result), ensure_ascii=False, indent=2))
        if not result.success:
            next_action = result.diagnostics.get("next_action")
            if isinstance(next_action, str) and next_action.strip():
                output.payload(f"Next: {next_action}")
    else:
        output = make_output(machine=False)
        output.payload(_format_human_summary(result, applied=applied))
    return 0 if result.success else 43


def _run_plan_mode(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    *,
    forge: Forge | None,
) -> int:
    if args.to is not None:
        parser.error("--plan cannot be combined with --to")
    if args.confirm_external_stopped:
        parser.error("--plan cannot be combined with --confirm-external-stopped")
    if args.allow_repo_mismatch:
        parser.error("--plan cannot be combined with --allow-repo-mismatch")
    if args.reason is not None:
        parser.error("--plan cannot be combined with --reason")
    plan_request = RecoveryPlanRequest(
        issue_number=args.issue,
        apply=bool(args.apply),
        approve_plan=args.approve_plan,
        state_path=args.state,
        timeout_seconds=args.timeout,
    )
    try:
        plan_request.validate()
    except ValueError as error:
        parser.error(str(error))
    outcome = run_recovery_plan(
        plan_request,
        forge=forge,
        forge_factory=GitHubForge if forge is None else None,
    )
    output = make_output(machine=bool(args.json))
    if args.json:
        output.payload(json.dumps(outcome.to_dict(), ensure_ascii=False, indent=2))
    else:
        output.payload(format_recovery_plan_human(outcome))
    return 0 if outcome.ok else 43


def main(argv: Sequence[str] | None = None, *, forge: Forge | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.plan or args.approve_plan is not None:
        if not args.plan:
            parser.error("--approve-plan requires --plan")
        return _run_plan_mode(parser, args, forge=forge)
    request = _build_request(args)
    try:
        request.validate()
    except ValueError as error:
        parser.error(str(error))
    result = recover_claim(
        request,
        forge=forge,
        forge_factory=GitHubForge if forge is None else None,
    )
    return _emit_result(result, json_output=bool(args.json), applied=bool(args.apply))
