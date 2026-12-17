"""L4 CLI entrypoint for read-only unified agent routing (`orchestune agent route`)."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from orchestune.routing.contracts import (
    VALID_INTENTS,
    VALID_ROUTE_BACKENDS,
    RouteConstraints,
    RouteDecision,
    RouteRequest,
)
from orchestune.routing.decide import decide_route
from orchestune.routing.observe import observe_route_state


def _add_constraint_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--no-changes",
        action="store_true",
        help="User explicitly forbade repository or GitHub changes",
    )
    parser.add_argument(
        "--design-only",
        action="store_true",
        help="User explicitly requested design/spec refinement only",
    )
    parser.add_argument(
        "--parallel",
        action="store_true",
        help="User explicitly requested parallel execution",
    )
    parser.add_argument(
        "--provision-only",
        action="store_true",
        help="User explicitly requested stopping after Issue provisioning",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="orchestune agent route",
        description="Read-only unified routing from user intent and observed state.",
    )
    parser.add_argument("--intent", required=True, choices=VALID_INTENTS)
    parser.add_argument(
        "--issue",
        dest="issue_ref",
        help="Issue number (`123`, `#123`), `owner/repo#123`, or GitHub Issue URL",
    )
    parser.add_argument("--repo", help="Explicit target repository slug (`owner/repo`)")
    parser.add_argument("--cwd", type=Path, help="Caller working directory")
    parser.add_argument("--session-dir", type=Path, help="Workflow session directory")
    parser.add_argument(
        "--backend",
        choices=VALID_ROUTE_BACKENDS,
        default="auto",
        help="Observation backend (`auto`, `gh`, or `connector`)",
    )
    parser.add_argument(
        "--connector-observation",
        type=Path,
        dest="connector_observation_path",
        help="Path to versioned GitHub connector observation JSON",
    )
    _add_constraint_flags(parser)
    parser.add_argument("--candidate", action="append", default=[])
    parser.add_argument("--conflict-reason")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    return parser


def _build_request(args: argparse.Namespace) -> RouteRequest:
    return RouteRequest(
        intent=args.intent,
        issue_ref=args.issue_ref,
        repo=args.repo,
        cwd=args.cwd,
        session_dir=args.session_dir,
        constraints=RouteConstraints(
            no_changes=args.no_changes,
            design_only=args.design_only,
            parallel=args.parallel,
            provision_only=args.provision_only,
        ),
        candidates=tuple(args.candidate),
        conflict_reason=args.conflict_reason,
        backend=args.backend,
        connector_observation_path=args.connector_observation_path,
    )


def format_human_decision(decision: RouteDecision) -> str:
    """Render a concise human-readable summary from a `RouteDecision`."""
    target_parts: list[str] = []
    if decision.target.repo:
        target_parts.append(decision.target.repo)
    if decision.target.issue is not None:
        target_parts.append(f"#{decision.target.issue}")
    target_label = "".join(target_parts) if target_parts else "(none)"

    lines = [
        f"Target: {target_label}",
        f"Intent: {decision.intent}",
        f"Route: {decision.route}",
        f"Reason: {decision.reason}",
        f"Requires Confirmation: {'yes' if decision.requires_confirmation else 'no'}",
    ]
    if decision.missing:
        lines.append(f"Missing: {', '.join(decision.missing)}")
    if decision.evidence:
        lines.append(f"Evidence: {', '.join(decision.evidence)}")
    action = decision.next_action
    lines.append(f"Next Action: {action.id} — {action.description}")
    if action.argv:
        lines.append(f"Command: {' '.join(action.argv)}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """Run read-only route decision and emit JSON or human summary."""
    args = _build_parser().parse_args(argv)
    try:
        request = _build_request(args)
        observation = observe_route_state(request)
        decision = decide_route(request, observation)
    except Exception as error:  # noqa: BLE001 - boundary: report unexpected route CLI failures cleanly
        print(f"agent route failed: {error}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(decision.to_dict(), ensure_ascii=False))
    else:
        print(format_human_decision(decision))
    return 0
