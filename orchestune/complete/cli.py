"""Command-line entry point for idempotent task completion."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from orchestune.claim.local_identity import caller_claim_id
from orchestune.claim.workspace import resolve_claim_workspace
from orchestune.complete.contracts import (
    CompleteRequest,
    CompleteResult,
    CompleteStage,
    CompletionEvidence,
)
from orchestune.complete.read_evidence import load_read_evidence
from orchestune.complete.service import complete_task
from orchestune.infra.apply_mode import add_apply_switch
from orchestune.infra.cli_output import CliOutput, make_output


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="orchestune agent complete",
        description="Complete an Orchestune task",
    )
    parser.add_argument("--issue", required=True, type=int)
    parser.add_argument("--pr", type=int)
    parser.add_argument(
        "--result", required=True, choices=("done", "not-needed", "blocked")
    )
    parser.add_argument("--reason")
    parser.add_argument(
        "--reviewer",
        choices=("claude", "codex", "agy", "grok", "subagent", "skip"),
    )
    parser.add_argument("--review-reply", type=Path)
    parser.add_argument(
        "--local-review-evidence",
        type=Path,
        help="LocalReviewEvidence JSON artifact for local-cli or subagent review",
    )
    parser.add_argument(
        "--read-evidence", type=Path, help="read-evidence-v1 JSON artifact"
    )
    parser.add_argument(
        "--post-limit-followup",
        type=int,
        help="OPEN follow-up Issue number covering unreviewed post-Round-5 commits",
    )
    parser.add_argument("--state", type=Path, help="shared run_state.json path")
    parser.add_argument(
        "--completion-id", help="resume or read an immutable completion result"
    )
    add_apply_switch(parser, help="record completion in local state and GitHub")
    return parser


def _credentials(
    issue_number: int, state_path: Path | None = None
) -> tuple[str | None, str | None, Path]:
    workspace = (
        resolve_claim_workspace(explicit_state_path=state_path)
        if state_path is not None
        else resolve_claim_workspace()
    )
    return None, caller_claim_id(), workspace.run_state_path


def _validate_done_reviewer(args: argparse.Namespace) -> None:
    if args.post_limit_followup is not None:
        if args.post_limit_followup < 1:
            raise ValueError("--post-limit-followup must be a positive integer")
        if args.reviewer == "skip":
            raise ValueError(
                "--post-limit-followup cannot be combined with --reviewer skip"
            )
        if args.local_review_evidence is not None:
            raise ValueError(
                "--post-limit-followup cannot be combined with --local-review-evidence"
            )
    if args.local_review_evidence is not None:
        if args.reviewer == "skip":
            raise ValueError(
                "--local-review-evidence cannot be combined with --reviewer skip"
            )
        if args.review_reply is None:
            raise ValueError(
                "--review-reply is required when --local-review-evidence is specified"
            )
        if args.reviewer is None:
            raise ValueError("--reviewer is required when --result=done")
        return
    if args.reviewer not in {"claude", "codex", "skip"}:
        raise ValueError(
            "--reviewer must be claude, codex, or skip unless --local-review-evidence is provided"
        )
    if args.reviewer != "skip" and args.review_reply is None:
        raise ValueError("--review-reply is required for claude/codex")


def _validate_done_only_options(args: argparse.Namespace) -> None:
    if args.result == "done":
        return
    for attr, flag in (
        ("read_evidence", "--read-evidence"),
        ("local_review_evidence", "--local-review-evidence"),
        ("post_limit_followup", "--post-limit-followup"),
    ):
        if getattr(args, attr) is not None:
            raise ValueError(f"{flag} is only valid when --result=done")


def _request_from_args(args: argparse.Namespace) -> CompleteRequest:
    _validate_done_only_options(args)
    token, claim_id, state_path = _credentials(args.issue, args.state)
    common = {
        "completion_id": args.completion_id,
        "owner_token": token,
        "claim_id": claim_id,
        "dry_run": not args.apply,
        "state_path": state_path,
        "worktree_root": Path.cwd(),
    }
    if args.result == "done":
        if args.pr is None:
            raise ValueError("--pr is required when --result=done")
        if args.reason is not None:
            raise ValueError("--reason is only valid when --result=blocked")
        _validate_done_reviewer(args)
        evidence = CompletionEvidence(
            reviewer=args.reviewer,
            review_reply=args.review_reply,
            read_evidence=load_read_evidence(args.read_evidence)
            if args.read_evidence
            else None,
            local_review_evidence=args.local_review_evidence,
            post_limit_followup=args.post_limit_followup,
        )
        return CompleteRequest.done(
            args.issue,
            args.pr,
            evidence=evidence,
            **common,
        )
    if args.reviewer is not None or args.review_reply is not None:
        raise ValueError(
            "--reviewer and --review-reply are only valid when --result=done"
        )
    if args.result == "blocked":
        if args.pr is not None:
            raise ValueError("--pr is only valid when --result=done")
        if not args.reason:
            raise ValueError("--reason is required when --result=blocked")
        return CompleteRequest.blocked(args.issue, args.reason, **common)
    if args.pr is not None or args.reason is not None:
        raise ValueError("--pr and --reason are not valid when --result=not-needed")
    return CompleteRequest.not_needed(args.issue, **common)


def _stdout() -> CliOutput:
    return make_output(sys.stdout)


def _write_lines(output: CliOutput, lines: Sequence[str]) -> None:
    """Write literal lines through the shared output layer (plain text is unchanged)."""
    for line in lines:
        output.emit(output.text_block(line))


def _print_progress(completion_id: str, stage: CompleteStage) -> None:
    output = _stdout()
    _write_lines(
        output,
        [f"Completion ID: {completion_id}", f"Reached stage: {stage.value}"],
    )
    output.policy.stream.flush()


def _result_lines(result: CompleteResult) -> list[str]:
    lines = []
    if result.completion_id is not None:
        lines.append(f"Completion ID: {result.completion_id}")
    lines.append(f"Reached stage: {result.stage.value}")
    if result.success:
        if result.preview:
            lines.append(
                f"Completion preview validated for Issue #{result.issue_number}."
            )
        else:
            lines.append(
                f"Completion handed off to GC for Issue #{result.issue_number}."
            )
        return lines
    assert result.failure is not None
    lines.append(
        f"Complete failed: {result.failure.reason.value}: {result.failure.message}"
    )
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
        request = _request_from_args(args)
    except ValueError as exc:
        _write_lines(_stdout(), [f"Error: {exc}"])
        return 40

    result = complete_task(request, on_progress=_print_progress)
    _write_lines(_stdout(), _result_lines(result))
    if result.success:
        return 0
    assert result.failure is not None
    return int(result.failure.exit_code)
