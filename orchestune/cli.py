import importlib
import sys
from collections.abc import Callable
from dataclasses import dataclass

from rich.console import Group
from rich.text import Text

from orchestune.infra.cli_output import Block, make_output
from orchestune.version import get_version


def _dispatch_command(cmd: str) -> None:
    spec = _COMMAND_SPEC_BY_NAME.get(cmd)
    if spec is None:
        print(f"Unknown command: {cmd}")
        sys.exit(1)
    if spec.handler is not None:
        spec.handler()
        return
    assert spec.module is not None
    function = getattr(importlib.import_module(spec.module), spec.function)
    kwargs = spec.kwargs(sys.argv) if spec.kwargs is not None else {}
    result = function(**kwargs)
    if spec.exit_with_return:
        sys.exit(result)


def _claim_kwargs(argv: list[str]) -> dict[str, object]:
    if any(
        arg in {"--adopt-pr", "--resume"}
        or arg.startswith(("--adopt-pr=", "--resume="))
        for arg in argv
    ):
        reader = importlib.import_module(
            "orchestune.dispatch.runtime_reader"
        ).read_runtime
        return {"observe_external": reader}
    return {}


@dataclass(frozen=True)
class _Command:
    name: str
    description: str
    group: str
    module: str | None = None
    function: str = "main"
    exit_with_return: bool = False
    handler: Callable[[], None] | None = None
    kwargs: Callable[[list[str]], dict[str, object]] | None = None


_GROUP_ORDER = (
    "Getting started",
    "Run and monitor",
    "Recovery and maintenance",
)

_COMMAND_SPECS: tuple[_Command, ...] = (
    _Command(
        "trial",
        "Local autonomous trial without GitHub setup",
        "Getting started",
        "orchestune.local_trial.cli",
        exit_with_return=True,
    ),
    _Command(
        "config",
        "Create or edit orchestune.toml interactively",
        "Getting started",
        "orchestune.config_wizard.cli",
        exit_with_return=True,
    ),
    _Command(
        "skills",
        "Install and manage Orchestune skills for AI assistants",
        "Getting started",
        "orchestune.installer.cli",
        exit_with_return=True,
    ),
    _Command(
        "doctor",
        "Diagnose dispatch single-executor setup (offline, read-only)",
        "Getting started",
        "orchestune.dispatch.doctor.cli",
        exit_with_return=True,
    ),
    _Command(
        "dag",
        "DAG validation tool",
        "Run and monitor",
        "orchestune.dag.cli",
    ),
    _Command(
        "provision",
        "Provision GitHub Issues from decomposition_plan.md",
        "Run and monitor",
        "orchestune.provisioning.cli",
    ),
    _Command(
        "dispatch",
        "Dispatcher/scheduler tool",
        "Run and monitor",
        "orchestune.dispatch.dispatcher",
        exit_with_return=True,
    ),
    _Command(
        "status",
        "Monitor dispatched agent sessions (--watch for live view)",
        "Run and monitor",
        "orchestune.monitor",
    ),
    _Command(
        "review",
        "Inspect, retry or override a Layer-2 semantic review",
        "Run and monitor",
        "orchestune.dispatch.review_cli",
        exit_with_return=True,
    ),
    _Command(
        "replan",
        "Preview or replace an unstarted decomposition generation",
        "Recovery and maintenance",
        "orchestune.replan.cli",
        exit_with_return=True,
    ),
    _Command(
        "remediate",
        "Preview parent-scope remediation tasks",
        "Recovery and maintenance",
        "orchestune.remediation.cli",
        exit_with_return=True,
    ),
    _Command(
        "recover",
        "Inspect or recover one stopped claim (preview by default)",
        "Recovery and maintenance",
        "orchestune.recovery.cli",
        exit_with_return=True,
    ),
    _Command(
        "gc",
        "Release handoff-ready task reservations (--apply to release)",
        "Recovery and maintenance",
        "orchestune.dispatch.gc_cli",
        exit_with_return=True,
    ),
    _Command(
        "maintenance",
        "Compact runtime ledgers and prune old dispatch artifacts",
        "Recovery and maintenance",
        "orchestune.maintenance.cli",
        exit_with_return=True,
    ),
    _Command(
        "agent",
        "Agent and skill internal commands (claim, complete, scratch, workflow, context, route)",
        "Run and monitor",
        handler=None,
    ),
)

_COMMAND_SPEC_BY_NAME = {spec.name: spec for spec in _COMMAND_SPECS}

_AGENT_COMMAND_SPECS = (
    _Command(
        "claim",
        "Claim a task issue (--apply to claim)",
        "",
        "orchestune.claim.cli",
        exit_with_return=True,
        kwargs=_claim_kwargs,
    ),
    _Command(
        "complete",
        "Complete a claimed task issue",
        "",
        "orchestune.complete.cli",
        exit_with_return=True,
    ),
    _Command(
        "scratch",
        "Create scratch session directories for task artifacts",
        "",
        "orchestune.scratch.cli",
        exit_with_return=True,
    ),
    _Command(
        "workflow",
        "Check read-only advisory workflow gates",
        "",
        "orchestune.workflow.cli",
        exit_with_return=True,
    ),
    _Command(
        "context",
        "Rebuild and export the local context index",
        "",
        "orchestune.context.cli",
        exit_with_return=True,
    ),
    _Command(
        "route",
        "Read-only unified routing from user intent and observed state",
        "",
        "orchestune.routing.cli",
        exit_with_return=True,
    ),
)


def _run_agent(argv: list[str]) -> None:
    if not argv or argv[0] in {"--help", "-h"}:
        print("Usage: orchestune agent <command> [<args>]\nAgent commands:")
        for command_spec in _AGENT_COMMAND_SPECS:
            print(f"  {command_spec.name:<10}{command_spec.description}")
        sys.exit(0 if argv else 1)
    found_spec = next(
        (item for item in _AGENT_COMMAND_SPECS if item.name == argv[0]), None
    )
    if found_spec is None:
        print(f"Unknown agent command: {argv[0]}")
        sys.exit(1)
    assert found_spec.module is not None
    sys.argv = [sys.argv[0]] + argv[1:]
    function = getattr(importlib.import_module(found_spec.module), found_spec.function)
    kwargs = found_spec.kwargs(sys.argv) if found_spec.kwargs is not None else {}
    sys.exit(function(**kwargs))


def _grouped_commands() -> tuple[tuple[str, tuple[tuple[str, str], ...]], ...]:
    grouped: dict[str, list[tuple[str, str]]] = {name: [] for name in _GROUP_ORDER}
    for spec in _COMMAND_SPECS:
        grouped[spec.group].append((spec.name, spec.description))
    return tuple((name, tuple(grouped[name])) for name in _GROUP_ORDER)


COMMANDS: tuple[tuple[str, str], ...] = tuple(
    row for _heading, rows in _grouped_commands() for row in rows
)
_NAME_WIDTH = max(len(name) for name, _description in COMMANDS) + 2


def _print_command_list() -> None:
    output = make_output()
    output.emit(output.text_block("Usage: orchestune <command> [<args>]"))
    lines = ["Available commands:"]
    tables = []
    for heading, rows in _grouped_commands():
        lines.append(heading)
        lines.extend(
            f"  {name:<{_NAME_WIDTH}}{description}" for name, description in rows
        )
        tables.append(
            output.table_block(("Command", "Description"), rows, title=heading).rich
        )
    plain = "\n".join(lines)
    output.emit(
        Block(plain, Group(Text("Available commands"), *tables), soft_wrap=False)
    )


def main() -> None:
    if len(sys.argv) < 2:
        _print_command_list()
        sys.exit(1)

    cmd = sys.argv[1]

    if cmd == "agent":
        _run_agent(sys.argv[2:])
        return

    if cmd in {"--help", "-h"}:
        _print_command_list()
        return

    if cmd in {"--version", "-V"}:
        print(f"orchestune {get_version()}")
        return

    sys.argv = [sys.argv[0]] + sys.argv[2:]
    _dispatch_command(cmd)


if __name__ == "__main__":
    main()
