"""Read-only by default operator recovery command."""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path

from orchestune.forge import Forge, GitHubForge
from orchestune.infra.cli_output import make_output
from orchestune.recovery.contracts import RecoveryRequest, RecoveryResult
from orchestune.recovery.service import recover_claim


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="orchestune recover",
        description="Inspect or recover one stopped local claim",
    )
    parser.add_argument("--issue", type=int, required=True)
    parser.add_argument("--claim-id")
    parser.add_argument("--reason")
    parser.add_argument("--external-id")
    parser.add_argument("--launch-attempt-id")
    parser.add_argument("--confirm-external-stopped", action="store_true")
    parser.add_argument(
        "--allow-repo-mismatch",
        action="store_true",
        help="allow ledger-only release of a stopped local claim with an absent worktree",
    )
    parser.add_argument(
        "--restart-blocked",
        action="store_true",
        help="restart a handed-off blocked local claim with a new generation",
    )
    parser.add_argument(
        "--takeover-dispatch",
        action="store_true",
        help="allow --restart-blocked to take over a stopped local dispatch claim as interactive",
    )
    parser.add_argument(
        "--release-to-review",
        action="store_true",
        help="release an abandoned interactive claim to human review and update status label",
    )
    _add_abandoned_in_progress_args(parser)
    parser.add_argument(
        "--apply", action="store_true", help="apply the previewed recovery"
    )
    parser.add_argument(
        "--restore-marker",
        action="store_true",
        help="restore ownership marker instead of releasing",
    )
    parser.add_argument("--state", type=Path)
    parser.add_argument("--timeout", type=float, default=0)
    return parser


def _add_abandoned_in_progress_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--release-abandoned-in-progress",
        action="store_true",
        help="safely release an orphaned status:in-progress issue with no local claim, worktree, remote branch, or open PR",
    )
    parser.add_argument(
        "--target-status",
        default="queued",
        choices=("queued", "blocked-human-review"),
        help="target status for --release-abandoned-in-progress (default: queued)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit JSON output (default)",
    )


def _build_request(args: argparse.Namespace) -> RecoveryRequest:
    return RecoveryRequest(
        args.issue,
        args.claim_id,
        args.reason,
        args.apply,
        args.restore_marker,
        args.state,
        args.timeout,
        external_id=args.external_id,
        launch_attempt_id=args.launch_attempt_id,
        confirm_external_stopped=args.confirm_external_stopped,
        restart_blocked=args.restart_blocked,
        takeover_dispatch=args.takeover_dispatch,
        release_to_review=args.release_to_review,
        release_abandoned_in_progress=args.release_abandoned_in_progress,
        target_status=args.target_status,
        allow_repo_mismatch=args.allow_repo_mismatch,
    )


def _requires_validation(args: argparse.Namespace) -> bool:
    return bool(
        args.allow_repo_mismatch
        or args.confirm_external_stopped
        or args.restart_blocked
        or args.takeover_dispatch
        or args.release_to_review
        or args.release_abandoned_in_progress
        or args.target_status != "queued"
        or args.external_id is not None
        or args.launch_attempt_id is not None
    )


def _emit_result(result: RecoveryResult) -> int:
    # The default output is JSON even without --json, and the failure note joins
    # that same stream. A machine stream never goes through Rich, so the bytes are
    # identical on a TTY and in a pipe.
    output = make_output(machine=True)
    output.payload(json.dumps(asdict(result), ensure_ascii=False, indent=2))
    if not result.success:
        next_action = result.diagnostics.get("next_action")
        if isinstance(next_action, str) and next_action.strip():
            output.payload(f"Next: {next_action}")
        else:
            output.payload(
                "Next: stop/reconcile the agent, or restore the marker and resume complete with its saved ID."
            )
    return 0 if result.success else 43


def main(argv: Sequence[str] | None = None, *, forge: Forge | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    request = _build_request(args)
    if _requires_validation(args):
        try:
            request.validate()
        except ValueError as error:
            parser.error(str(error))
    active_forge = forge
    if (
        request.release_to_review or request.release_abandoned_in_progress
    ) and active_forge is None:
        active_forge = GitHubForge()
    if active_forge is not None:
        result = recover_claim(request, forge=active_forge)
    else:
        result = recover_claim(request)
    return _emit_result(result)
