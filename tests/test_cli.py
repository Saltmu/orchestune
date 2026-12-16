import importlib
import io
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest


class _TTYStringIO(io.StringIO):
    def isatty(self) -> bool:
        return True


def test_cli_command_specs_resolve_to_callable_entrypoints():
    from orchestune.cli import _AGENT_COMMAND_SPECS, _COMMAND_SPECS

    for spec in (*_COMMAND_SPECS, *_AGENT_COMMAND_SPECS):
        if spec.module is not None:
            assert callable(
                getattr(importlib.import_module(spec.module), spec.function)
            )

    assert callable(
        importlib.import_module("orchestune.dispatch.runtime_reader").read_runtime
    )


@pytest.mark.integration
def test_cli_help_does_not_import_command_modules():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.argv=['orchestune', '--help']; "
            "from orchestune.cli import main; main(); "
            "assert not any(name in sys.modules for name in ("
            "'orchestune.dag.cli', 'orchestune.dispatch.dispatcher', "
            "'orchestune.claim.cli', 'orchestune.complete.cli'))",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "argv,expected_kwargs",
    [
        (["orchestune", "123"], {}),
        (["orchestune", "123", "--adopt-pr", "42"], {"observe_external": True}),
        (["orchestune", "123", "--adopt-pr=42"], {"observe_external": True}),
        (["orchestune", "123", "--resume", "claim-id"], {"observe_external": True}),
        (["orchestune", "123", "--resume=claim-id"], {"observe_external": True}),
    ],
)
def test_claim_runtime_reader_is_loaded_only_for_adoption_or_resume(
    argv, expected_kwargs
):
    from orchestune import cli

    requested_modules = []
    reader = object()

    def import_module(name):
        requested_modules.append(name)
        if name == "orchestune.claim.cli":
            return SimpleNamespace(main=lambda **kwargs: kwargs)
        if name == "orchestune.dispatch.runtime_reader":
            return SimpleNamespace(read_runtime=reader)
        raise AssertionError(f"Unexpected import: {name}")

    with (
        patch("sys.argv", argv),
        patch.object(cli.importlib, "import_module", side_effect=import_module),
        patch.object(cli.sys, "exit", side_effect=SystemExit) as exit_call,
        pytest.raises(SystemExit),
    ):
        cli._run_agent(["claim", *argv[2:]])

    expected_runtime = bool(expected_kwargs)
    assert (
        "orchestune.dispatch.runtime_reader" in requested_modules
    ) is expected_runtime
    if expected_runtime:
        exit_call.assert_called_once_with({"observe_external": reader})
    else:
        exit_call.assert_called_once_with({})


def test_cli_delegates_to_dag():
    from orchestune.cli import main

    test_args = ["orchestune", "dag", "--plan", "plan.md"]
    with (
        patch("sys.argv", test_args),
        patch("orchestune.dag.cli.main", autospec=True) as mock_dag_main,
    ):
        main()
        mock_dag_main.assert_called_once()
        assert sys.argv == ["orchestune", "--plan", "plan.md"]


@pytest.mark.parametrize("code", [0, 1, 2, 3, 4, 130])
def test_cli_delegates_to_dispatch(code):
    from orchestune.cli import main

    test_args = ["orchestune", "dispatch", "--apply"]
    with (
        patch("sys.argv", test_args),
        patch(
            "orchestune.dispatch.dispatcher.main", autospec=True
        ) as mock_dispatch_main,
    ):
        mock_dispatch_main.return_value = code
        with pytest.raises(SystemExit) as exited:
            main()
        assert exited.value.code == code
        mock_dispatch_main.assert_called_once()
        assert sys.argv == ["orchestune", "--apply"]


def test_cli_delegates_to_remediate():
    from orchestune.cli import main

    with (
        patch("sys.argv", ["orchestune", "remediate", "--spec", "fix.md"]),
        patch("orchestune.remediation.cli.main", autospec=True, return_value=7) as run,
        pytest.raises(SystemExit) as exit_info,
    ):
        main()
    assert exit_info.value.code == 7
    run.assert_called_once()


def test_cli_delegates_to_replan():
    from orchestune.cli import main

    with (
        patch("sys.argv", ["orchestune", "replan", "--plan", "plan.md"]),
        patch(
            "orchestune.replan.cli.main", autospec=True, return_value=0
        ) as mock_replan_main,
        pytest.raises(SystemExit) as exc_info,
    ):
        main()

    assert exc_info.value.code == 0
    mock_replan_main.assert_called_once()


def test_cli_delegates_to_claim():
    from orchestune.cli import main

    captured_argv: list[list[str]] = []
    with (
        patch("sys.argv", ["orchestune", "agent", "claim", "123", "--apply"]),
        patch(
            "orchestune.claim.cli.main",
            autospec=True,
            side_effect=lambda: captured_argv.append(list(sys.argv)) or 0,
        ) as mock_claim_main,
        pytest.raises(SystemExit) as exc_info,
    ):
        main()

    assert exc_info.value.code == 0
    mock_claim_main.assert_called_once()
    assert captured_argv == [["orchestune", "123", "--apply"]]


def test_cli_delegates_to_complete_with_its_exit_code():
    from orchestune.cli import main

    with (
        patch("sys.argv", ["orchestune", "agent", "complete", "123"]),
        patch(
            "orchestune.complete.cli.main", autospec=True, return_value=32
        ) as mock_complete_main,
        pytest.raises(SystemExit) as exc_info,
    ):
        main()

    assert exc_info.value.code == 32
    mock_complete_main.assert_called_once()


def test_cli_delegates_to_gc_with_its_exit_code():
    from orchestune.cli import main

    with (
        patch("sys.argv", ["orchestune", "gc", "--apply"]),
        patch(
            "orchestune.dispatch.gc_cli.main", autospec=True, return_value=22
        ) as mock_gc_main,
        pytest.raises(SystemExit) as exc_info,
    ):
        main()
        assert sys.argv == ["orchestune", "--apply"]

    assert exc_info.value.code == 22
    mock_gc_main.assert_called_once()


def test_cli_delegates_to_config_with_its_exit_code():
    from orchestune.cli import main

    with (
        patch("sys.argv", ["orchestune", "config", "init"]),
        patch(
            "orchestune.config_wizard.cli.main", autospec=True, return_value=0
        ) as mock_config_main,
        pytest.raises(SystemExit) as exc_info,
    ):
        main()

    assert exc_info.value.code == 0
    mock_config_main.assert_called_once()


def test_cli_delegates_to_status():
    from orchestune.cli import main

    test_args = ["orchestune", "status", "--watch"]
    with (
        patch("sys.argv", test_args),
        patch("orchestune.monitor.main", autospec=True) as mock_monitor_main,
    ):
        main()
        mock_monitor_main.assert_called_once()
        assert sys.argv == ["orchestune", "--watch"]


def test_cli_delegates_to_skills_with_its_exit_code():
    from orchestune.cli import main

    with (
        patch(
            "sys.argv",
            ["orchestune", "skills", "install", "--target", "codex", "--scope", "user"],
        ),
        patch(
            "orchestune.installer.cli.main", autospec=True, return_value=0
        ) as mock_skills_main,
        pytest.raises(SystemExit) as exc_info,
    ):
        main()

    assert exc_info.value.code == 0
    mock_skills_main.assert_called_once()


def test_cli_delegates_to_scratch_with_its_exit_code():
    from orchestune.cli import main

    with (
        patch("sys.argv", ["orchestune", "agent", "scratch", "create", "plan", "123"]),
        patch(
            "orchestune.scratch.cli.main", autospec=True, return_value=0
        ) as mock_scratch_main,
        pytest.raises(SystemExit) as exc_info,
    ):
        main()

    assert exc_info.value.code == 0
    mock_scratch_main.assert_called_once()


def test_cli_no_args_exits(capsys):
    from orchestune.cli import main

    with patch("sys.argv", ["orchestune"]), pytest.raises(SystemExit) as exc_info:
        main()

    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == _PLAIN_COMMAND_LIST


def test_cli_no_args_renders_command_table_on_tty():
    from orchestune.cli import main

    stream = _TTYStringIO()
    with (
        patch("sys.argv", ["orchestune"]),
        patch("sys.stdout", stream),
        patch.dict(
            "os.environ",
            {
                "CI": "",
                "COLUMNS": "120",
                "TERM": "xterm-256color",
                "ORCHESTUNE_CLI_PLAIN": "",
            },
        ),
        pytest.raises(SystemExit) as exc_info,
    ):
        main()

    assert exc_info.value.code == 1
    rendered = stream.getvalue()
    assert "Usage: orchestune <command> [<args>]" in rendered
    assert "Available commands" in rendered
    assert "Description" in rendered
    assert "DAG validation tool" in rendered
    assert "scratch" in rendered
    assert "╭" in rendered or "┌" in rendered
    headings = (
        "Getting started",
        "Run and monitor",
        "Recovery and maintenance",
    )
    positions = [rendered.index(heading) for heading in headings]
    assert positions == sorted(positions)
    assert rendered.index("local") < rendered.index("dag")
    assert "Deprecated" not in rendered


def test_cli_invalid_command_exits(capsys):
    from orchestune.cli import main

    with (
        patch("sys.argv", ["orchestune", "invalid_cmd"]),
        pytest.raises(SystemExit) as exc_info,
    ):
        main()

    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert "Unknown command: invalid_cmd" in captured.out


def test_cli_delegates_to_workflow():
    from orchestune.cli import main

    with (
        patch("sys.argv", ["orchestune", "agent", "workflow", "check", "pre-pr"]),
        patch("orchestune.workflow.cli.main", return_value=2) as run,
        pytest.raises(SystemExit) as error,
    ):
        main()
        assert sys.argv == ["orchestune", "check", "pre-pr"]
    assert error.value.code == 2
    run.assert_called_once_with()


@pytest.mark.parametrize("flag", ["--version", "-V"])
def test_cli_prints_version(flag, capsys):
    from orchestune.cli import main

    with patch("sys.argv", ["orchestune", flag]):
        main()

    captured = capsys.readouterr()
    assert captured.out == "orchestune 0.5.0\n"


def test_cli_delegates_to_doctor_with_its_exit_code():
    from orchestune.cli import main

    with (
        patch("sys.argv", ["orchestune", "doctor", "--execution-mode", "local"]),
        patch(
            "orchestune.dispatch.doctor.cli.main", autospec=True, return_value=1
        ) as mock_doctor_main,
        pytest.raises(SystemExit) as exc_info,
    ):
        main()

    assert exc_info.value.code == 1
    mock_doctor_main.assert_called_once()


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_cli_help_flag_lists_commands_and_exits_zero(flag, capsys):
    """#1563: `orchestune --help` shows the same list as no arguments, but succeeds."""
    from orchestune.cli import main

    with patch("sys.argv", ["orchestune"]), pytest.raises(SystemExit):
        main()
    no_args_output = capsys.readouterr().out

    with patch("sys.argv", ["orchestune", flag]):
        main()  # returns normally: exit status 0

    assert capsys.readouterr().out == no_args_output


def test_cli_help_flag_does_not_delegate_to_a_command():
    from orchestune.cli import main

    with (
        patch("sys.argv", ["orchestune", "--help"]),
        patch("orchestune.cli._dispatch_command") as dispatch,
    ):
        main()

    dispatch.assert_not_called()


def test_cli_help_flag_after_a_command_still_reaches_that_command():
    """Only the top-level flag lists commands; `claim --help` stays with claim."""
    from orchestune.cli import main

    with (
        patch("sys.argv", ["orchestune", "agent", "claim", "--help"]),
        patch("orchestune.claim.cli.main", return_value=0) as run,
        pytest.raises(SystemExit),
    ):
        main()

    run.assert_called_once_with()


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_cli_unknown_command_still_fails_after_help_flag_support(flag, capsys):
    from orchestune.cli import main

    with (
        patch("sys.argv", ["orchestune", "invalid_cmd", flag]),
        pytest.raises(SystemExit) as exc_info,
    ):
        main()

    assert exc_info.value.code == 1
    assert "Unknown command: invalid_cmd" in capsys.readouterr().out


_PLAIN_COMMAND_LIST = """\
Usage: orchestune <command> [<args>]
Available commands:
Getting started
  local        Local autonomous execution without GitHub setup
  config       Create or edit orchestune.toml interactively
  skills       Install and manage Orchestune skills for AI assistants
  doctor       Diagnose dispatch single-executor setup (offline, read-only)
Run and monitor
  dag          DAG validation tool
  provision    Provision GitHub Issues from decomposition_plan.md
  dispatch     Dispatcher/scheduler tool
  status       Monitor dispatched agent sessions (--watch for live view)
  review       Inspect, retry or override a Layer-2 semantic review
  agent        Agent and skill internal commands (claim, complete, scratch, workflow, context, route)
Recovery and maintenance
  replan       Preview or replace an unstarted decomposition generation
  remediate    Preview parent-scope remediation tasks
  recover      Inspect or recover one stopped claim (preview by default)
  gc           Release handoff-ready task reservations (--apply to release)
  maintenance  Compact runtime ledgers and prune old dispatch artifacts
"""


def test_commands_list_each_registered_name_once_in_group_order():
    from orchestune.cli import _COMMAND_SPECS, COMMANDS

    names = [name for name, _description in COMMANDS]
    assert names[0] == "local"
    assert names[-1] == "maintenance"
    assert "agent" in names
    assert not {"claim", "complete", "scratch", "workflow", "context"} & set(names)
    assert "setup" not in names
    assert "bootstrap" not in names
    assert len(names) == len(set(names)) == len(_COMMAND_SPECS)


def _help_output(argv: list[str], capsys: pytest.CaptureFixture[str]) -> str:
    from orchestune.cli import main

    with (
        patch("sys.argv", ["orchestune", *argv]),
        pytest.raises(SystemExit) as exc_info,
    ):
        main()
    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    return captured.out


def test_registered_command_help_names_the_command(capsys: pytest.CaptureFixture[str]):
    from orchestune.cli import _COMMAND_SPECS

    for spec in _COMMAND_SPECS:
        output = _help_output([spec.name, "--help"], capsys)
        if spec.name == "agent":
            assert "orchestune agent <command>" in output
            continue
        assert f"usage: orchestune {spec.name}" in output
        assert "#215" not in output
        assert "#163" not in output


@pytest.mark.parametrize("subcommand", ["init", "edit"])
def test_config_subcommand_help_names_the_command(
    subcommand: str, capsys: pytest.CaptureFixture[str]
):
    output = _help_output(["config", subcommand, "--help"], capsys)
    assert f"usage: orchestune config {subcommand}" in output


def test_dispatch_help_states_target_resolution_in_english(
    capsys: pytest.CaptureFixture[str],
):
    output = " ".join(_help_output(["dispatch", "--help"], capsys).split())
    assert "orchestune.toml" in output
    assert "environment default" in output


def test_translated_help_uses_english_phrases(capsys: pytest.CaptureFixture[str]):
    status = _help_output(["status", "--help"], capsys)
    assert "active_worktrees" in status
    provision = _help_output(["provision", "--help"], capsys)
    assert "decomposition_plan.md" in provision
    config = _help_output(["config", "--help"], capsys)
    assert "Create or edit orchestune.toml interactively." in config


@pytest.mark.parametrize("removed", ["setup", "bootstrap", "trial"])
def test_removed_onboarding_commands_are_unknown(
    removed: str, capsys: pytest.CaptureFixture[str]
):
    from orchestune.cli import main

    with (
        patch("sys.argv", ["orchestune", removed]),
        pytest.raises(SystemExit) as exc_info,
    ):
        main()

    assert exc_info.value.code == 1
    assert f"Unknown command: {removed}" in capsys.readouterr().out


@pytest.mark.parametrize(
    "command", ["claim", "complete", "scratch", "workflow", "context"]
)
def test_agent_commands_are_not_top_level(command: str, capsys) -> None:
    from orchestune.cli import main

    with (
        patch("sys.argv", ["orchestune", command]),
        pytest.raises(SystemExit) as exc_info,
    ):
        main()

    assert exc_info.value.code == 1
    assert f"Unknown command: {command}" in capsys.readouterr().out


def test_unknown_agent_command_exits(capsys) -> None:
    from orchestune.cli import main

    with (
        patch("sys.argv", ["orchestune", "agent", "unknown"]),
        pytest.raises(SystemExit) as exc_info,
    ):
        main()

    assert exc_info.value.code == 1
    assert "Unknown agent command: unknown" in capsys.readouterr().out
