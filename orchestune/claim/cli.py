"""Command-line interface entry point for the orchestune agent claim command."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from orchestune.claim.amend import FootprintAmendOutcome, amend_claim_footprint
from orchestune.claim.contracts import (
    ClaimFailure,
    ClaimFailureReason,
    ClaimOutcome,
    ClaimOverlapWarning,
    ClaimRequest,
)
from orchestune.claim.epic_board import EpicBoardQuery
from orchestune.claim.lease_contracts import DEFAULT_REMOTE_LEASE_TTL_SECONDS
from orchestune.claim.next_selector import (
    claim_next_task,
    infer_parent_issue_from_branch,
)
from orchestune.claim.service import claim_task, resume_claim
from orchestune.claim.workspace import resolve_claim_workspace
from orchestune.forge import ForgeGraphQLUnavailableError
from orchestune.infra.apply_mode import add_apply_switch
from orchestune.infra.cli_output import CliOutput, make_output


def _add_next_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-p",
        "--parent-issue",
        type=int,
        default=None,
        help="parent issue number for --next (defaults to current parent/issue-<N> branch)",
    )
    parser.add_argument(
        "--any-parent",
        action="store_true",
        help="discover eligible tasks across all open EPIC issues (requires --next)",
    )
    parser.add_argument(
        "--parent-label",
        action="append",
        dest="parent_labels",
        default=[],
        metavar="LABEL",
        help="filter EPIC issues by label (repeatable; requires --any-parent)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="emit a single JSON object on stdout",
    )
    parser.add_argument(
        "--ttl",
        type=int,
        default=DEFAULT_REMOTE_LEASE_TTL_SECONDS,
        help="remote lease TTL in seconds (positive integer)",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="orchestune agent claim",
        description="Claim an Orchestune task issue.",
    )
    parser.add_argument(
        "issue_number", nargs="?", type=int, help="GitHub Issue number to claim"
    )
    add_apply_switch(
        parser, help="claim the task and update Git, GitHub, and local state"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--next",
        action="store_true",
        help="select and claim the next eligible queued task",
    )
    mode.add_argument(
        "--resume", metavar="CLAIM_ID", help="resume an interrupted claim"
    )
    mode.add_argument(
        "--amend-footprint",
        action="store_true",
        help="widen the held claim to the Issue footprint and files already changed",
    )
    mode.add_argument("--adopt-pr", type=int, metavar="PR", help="adopt an orphaned PR")
    _add_next_options(parser)
    parser.add_argument(
        "--add-path",
        action="append",
        dest="add_paths",
        default=[],
        metavar="PATH",
        help="path to add to the held claim footprint (repeatable; requires --amend-footprint)",
    )
    parser.add_argument("--state", type=Path, help="path to the local run_state.json")
    parser.add_argument(
        "--timeout", type=float, help="run-state lock timeout in seconds"
    )
    return parser


def _token_directory(state_path: Path | None) -> Path:
    workspace = resolve_claim_workspace(explicit_state_path=state_path)
    return workspace.run_state_path.parent / ".orchestune" / "claim-tokens"


def _stdout() -> CliOutput:
    return make_output(sys.stdout)


def _stderr() -> CliOutput:
    return make_output(sys.stderr)


def _write_lines(output: CliOutput, lines: Sequence[str]) -> None:
    """Write literal lines through the shared output layer (plain text is unchanged)."""
    for line in lines:
        output.emit(output.text_block(line))


def _print_success(outcome: ClaimOutcome, *, preview: bool) -> None:
    owner = outcome.owner_kind.value if outcome.owner_kind else "unavailable"
    extra_lines: list[str] = []
    if outcome.existing_pr_number is not None:
        pr_branch = outcome.existing_pr_branch or outcome.branch or "unavailable"
        extra_lines.append(
            f"Existing PR: #{outcome.existing_pr_number} (branch: {pr_branch})"
        )
        if outcome.existing_pr_rollback_reason:
            extra_lines.append(
                f"Rollback context: {outcome.existing_pr_rollback_reason}"
            )
    if preview:
        _write_lines(
            _stdout(),
            [
                "Dry run: validation succeeded; no Git, Forge, or state changes were made.",
                f"Issue: #{outcome.issue_number}",
                f"Claim ID: {outcome.claim_id or 'unavailable'}",
                f"Planned branch: {outcome.branch or 'unavailable'}",
                f"Planned worktree: {outcome.worktree_path or 'unavailable'}",
                f"Planned base: {outcome.base_ref or 'unavailable'}",
                f"Owner kind: {owner}",
                *extra_lines,
                "Unverified: Git fetch, worktree creation, state persistence, Forge metadata and label updates.",
            ],
        )
        return
    _write_lines(
        _stdout(),
        [
            f"Issue: #{outcome.issue_number}",
            f"Claim ID: {outcome.claim_id or 'unavailable'}",
            f"Branch: {outcome.branch or 'unavailable'}",
            f"Worktree: {outcome.worktree_path or 'unavailable'}",
            f"Base: {outcome.base_ref or 'unavailable'}",
            f"Owner kind: {owner}",
            *extra_lines,
        ],
    )


def _print_overlap_warnings(warnings: tuple[ClaimOverlapWarning, ...]) -> None:
    lines: list[str] = []
    for warning in warnings:
        lines.append(
            f"Warning: footprint overlaps issue #{warning.issue_number}: "
            f"{', '.join(warning.paths)}"
        )
        lines.append(
            f"  branch={warning.branch or 'unavailable'} "
            f"worktree={warning.worktree_path or 'unavailable'}"
        )
    if warnings:
        lines.append(
            "Warning: the claim is not blocked. Agree on the merge order with the "
            "overlapping tasks and resolve merge conflicts when rebasing."
        )
    _write_lines(_stderr(), lines)


def _print_failure(failure: ClaimFailure) -> None:
    lines = [
        f"Claim failed: reason={failure.reason.value}",
        f"Message: {failure.message}",
    ]
    if failure.conflicting_issue_number is not None:
        lines.append(f"conflicting_issue=#{failure.conflicting_issue_number}")
    if failure.conflicting_branch:
        lines.append(f"conflicting_branch={failure.conflicting_branch}")
    if failure.conflicting_path:
        lines.append(f"conflicting_path={failure.conflicting_path}")
    actions = failure.next_actions or (
        "Inspect the claim state and retry when the conflict is resolved.",
    )
    lines.extend(f"Next action: {action}" for action in actions)
    _write_lines(_stderr(), lines)


def _resume_or_preview(
    args: argparse.Namespace, token: str, observe_external=None
) -> ClaimOutcome:
    if not args.apply:
        request = ClaimRequest(
            issue_number=args.issue_number,
            resume_claim_id=args.resume,
            owner_token=token,
            dry_run=True,
            timeout_seconds=args.timeout,
            state_path=args.state,
        )
        if observe_external is not None:
            return claim_task(request, apply=False, observe_external=observe_external)
        return claim_task(request, apply=False)
    kwargs = {"state_path": args.state, "timeout_seconds": args.timeout}
    if observe_external is not None:
        kwargs["observe_external"] = observe_external
    return resume_claim(args.resume, token, **kwargs)


def _run_claim(
    args: argparse.Namespace, token_dir: Path, observe_external=None
) -> ClaimOutcome:
    if args.next:
        return claim_next_task(
            parent_issue_number=args.parent_issue,
            apply=args.apply,
            ttl_seconds=args.ttl,
            state_path=args.state,
            timeout_seconds=args.timeout,
            claim_task_fn=claim_task,
            board_query=EpicBoardQuery(
                any_parent=args.any_parent,
                parent_labels=tuple(args.parent_labels),
            ),
        )
    if args.resume:
        return _resume_or_preview(args, "", observe_external)
    request = ClaimRequest(
        issue_number=args.issue_number,
        adopt_pr=args.adopt_pr,
        dry_run=not args.apply,
        timeout_seconds=args.timeout,
        state_path=args.state,
    )
    if observe_external is not None:
        return claim_task(request, apply=args.apply, observe_external=observe_external)
    return claim_task(request, apply=args.apply)


def _run_amend(args: argparse.Namespace, token_dir: Path) -> FootprintAmendOutcome:
    return amend_claim_footprint(
        args.issue_number,
        apply=args.apply,
        add_paths=tuple(args.add_paths or ()),
        state_path=args.state,
        timeout_seconds=args.timeout,
    )


def _render_amend(outcome: FootprintAmendOutcome, *, preview: bool) -> int:
    if not outcome.success:
        assert outcome.failure is not None
        _print_failure(outcome.failure)
        return int(outcome.failure.exit_code)
    lines = []
    if preview:
        lines.append("Dry run: no Forge or state changes were made.")
    lines.extend(
        [
            f"Issue: #{outcome.issue_number}",
            f"Claim ID: {outcome.claim_id}",
            f"Worktree: {outcome.worktree_path}",
            f"Added: {', '.join(outcome.added) or 'none'}",
            f"Footprint: {', '.join(outcome.amended_footprint)}",
        ]
    )
    if not preview:
        lines.append(
            f"Issue footprint updated: {'yes' if outcome.issue_body_updated else 'no'}"
        )
    _write_lines(_stdout(), lines)
    _print_overlap_warnings(outcome.warnings)
    return 0


def _outcome_json_payload(outcome: ClaimOutcome, *, preview: bool) -> dict[str, Any]:
    exit_code = 0 if outcome.success else int(outcome.failure.exit_code)  # type: ignore[union-attr]
    return {
        "ok": outcome.success,
        "exit_code": exit_code,
        "mode": "preview" if preview else "apply",
        "issue_number": outcome.issue_number if outcome.issue_number > 0 else None,
        "parent_issue_number": outcome.parent_issue_number,
        "claim_id": outcome.claim_id,
        "branch": outcome.branch,
        "worktree_path": str(outcome.worktree_path) if outcome.worktree_path else None,
        "base_ref": outcome.base_ref,
        "lease_ref": outcome.lease_ref,
        "selection_reason": outcome.selection_reason,
        "skips": [
            {"issue_number": s.issue_number, "reason": s.reason, "detail": s.detail}
            for s in outcome.skips
        ],
        "existing_pr_number": outcome.existing_pr_number,
        "existing_pr_branch": outcome.existing_pr_branch,
        "existing_pr_head_sha": outcome.existing_pr_head_sha,
        "existing_pr_rollback_reason": outcome.existing_pr_rollback_reason,
        "failure_reason": outcome.failure.reason.value if outcome.failure else None,
        "message": outcome.failure.message if outcome.failure else None,
    }


def _render_outcome(
    outcome: ClaimOutcome,
    token_dir: Path,
    *,
    preview: bool,
    json_output: bool = False,
) -> int:
    if json_output:
        payload = _outcome_json_payload(outcome, preview=preview)
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        return int(payload["exit_code"])
    if not outcome.success:
        assert outcome.failure is not None
        _print_failure(outcome.failure)
        return int(outcome.failure.exit_code)
    _print_success(outcome, preview=preview)
    _print_overlap_warnings(outcome.warnings)
    return 0


def _report_forge_unavailable() -> int:
    """#1334: GitHub GraphQL failed and REST could not confirm the issue data."""
    failure = ClaimFailure(
        reason=ClaimFailureReason.FORGE_UNAVAILABLE,
        message=(
            "GitHub GraphQL is unavailable and the REST API could not confirm "
            "the issue's relationships."
        ),
        next_actions=(
            "Check the issue's parent and blocked-by dependencies on GitHub.",
            "Retry where GitHub GraphQL is available (gh api graphql succeeds).",
        ),
    )
    _print_failure(failure)
    return int(failure.exit_code)


def _validate_cli_args(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> None:
    if args.next and args.issue_number is not None:
        parser.error("cannot specify both issue_number and --next")
    if not args.next and args.issue_number is None:
        parser.error("issue_number is required unless --next is specified")
    if args.ttl <= 0:
        parser.error("--ttl must be a positive integer")
    if args.add_paths and not args.amend_footprint:
        parser.error("--add-path requires --amend-footprint")
    if args.any_parent and not args.next:
        parser.error("--any-parent requires --next")
    if args.parent_labels and not args.any_parent:
        parser.error("--parent-label requires --any-parent")
    if args.any_parent and args.parent_issue is not None:
        parser.error("cannot specify both --any-parent and --parent-issue (-p)")
    if args.next and not args.any_parent and args.parent_issue is None:
        inferred = infer_parent_issue_from_branch()
        if inferred is None:
            parser.error(
                "--parent-issue (-p) is required when not on a parent/issue-<N> branch"
            )
        args.parent_issue = inferred


def main(argv: Sequence[str] | None = None, *, observe_external=None) -> int:
    """Parse a claim request, invoke the service, and render safe diagnostics."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    _validate_cli_args(parser, args)
    if args.timeout is not None and args.timeout < 0:
        _print_failure(
            ClaimFailure(
                reason=ClaimFailureReason.STATE_LOCK_FAILED,
                message="--timeout must be greater than or equal to zero.",
            )
        )
        return 22
    try:
        token_dir = _token_directory(args.state)
        if args.amend_footprint:
            amended = _run_amend(args, token_dir)
        else:
            outcome = _run_claim(args, token_dir, observe_external)
    except ForgeGraphQLUnavailableError:
        return _report_forge_unavailable()
    except Exception as error:  # noqa: BLE001 boundary: render unexpected command failures safely
        # Only the class name is shown: messages may carry tokens or local paths.
        _write_lines(
            _stderr(),
            [
                "Claim failed: reason=generic_error",
                "Message: claim service invocation failed; inspect protected local records and retry.",
                f"error_type={type(error).__name__}",
            ],
        )
        return 1
    if args.amend_footprint:
        return _render_amend(amended, preview=not args.apply)
    return _render_outcome(
        outcome, token_dir, preview=not args.apply, json_output=bool(args.json_output)
    )


if __name__ == "__main__":
    raise SystemExit(main())
