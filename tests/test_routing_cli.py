"""CLI tests for `orchestune agent route` and top-level CLI routing registration."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from orchestune import cli as root_cli
from orchestune.routing import cli as routing_cli
from orchestune.routing.contracts import RouteObservation, RouteTarget


def _fake_observation() -> RouteObservation:
    return RouteObservation(
        target=RouteTarget(
            repo="acme/alpha",
            issue=42,
            local_repo="acme/alpha",
            worktree_root="/repo",
            primary_root="/repo",
            checkout_root="/repo",
        ),
        auth_ok=True,
        issue_state="OPEN",
        claim_state="none",
        workflow_status="custom_complete",
        workflow_targets=("AGENTS.md",),
    )


def test_agent_route_json_schema_and_determinism(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    obs = _fake_observation()
    monkeypatch.setattr(routing_cli, "observe_route_state", lambda *_, **__: obs)
    rc1 = routing_cli.main(["--intent", "implement", "--issue", "#42", "--json"])
    out1 = capsys.readouterr().out
    rc2 = routing_cli.main(["--intent", "implement", "--issue", "#42", "--json"])
    out2 = capsys.readouterr().out

    assert rc1 == 0
    assert rc2 == 0
    assert out1 == out2

    payload = json.loads(out1)
    assert set(payload.keys()) == {
        "intent",
        "target",
        "route",
        "reason",
        "evidence",
        "missing",
        "requires_confirmation",
        "next_action",
    }
    assert payload["intent"] == "implement"
    assert payload["route"] == "delegate_custom_workflow"
    assert payload["target"]["repo"] == "acme/alpha"
    assert payload["target"]["issue"] == 42
    assert payload["requires_confirmation"] is False
    assert payload["next_action"]["id"] == "delegate_custom_workflow"


def test_agent_route_human_output_shares_same_decision(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    obs = _fake_observation()
    monkeypatch.setattr(routing_cli, "observe_route_state", lambda *_, **__: obs)
    rc = routing_cli.main(["--intent", "status", "--issue", "#42"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Target: acme/alpha#42" in out
    assert "Route: show_status" in out
    assert "Requires Confirmation: no" in out
    assert "orchestune status --detail" in out


@pytest.mark.parametrize(
    ("intent", "expected_subcommand"),
    [
        ("local", "start"),
        ("local_status", "status"),
        ("local_resume", "resume"),
        ("local_result", "result"),
    ],
)
def test_agent_route_local_intents_emit_local_cli_argv(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    intent: str,
    expected_subcommand: str,
) -> None:
    obs = RouteObservation(
        target=RouteTarget(
            worktree_root="/repo",
            primary_root="/repo",
            checkout_root="/repo",
        )
    )
    monkeypatch.setattr(routing_cli, "observe_route_state", lambda *_, **__: obs)
    rc = routing_cli.main(["--intent", intent, "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["intent"] == intent
    assert payload["route"] == "local"
    assert payload["requires_confirmation"] is False
    assert payload["next_action"]["argv"] == [
        "orchestune",
        "local",
        expected_subcommand,
    ]


def test_agent_route_rejects_removed_trial_intent() -> None:
    with pytest.raises(SystemExit) as exc:
        routing_cli.main(["--intent", "trial", "--json"])
    assert exc.value.code == 2


def test_root_cli_dispatches_agent_route_and_preserves_existing_subcommands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec_names = {spec.name for spec in root_cli._AGENT_COMMAND_SPECS}
    assert {"claim", "complete", "workflow", "scratch", "route"}.issubset(spec_names)

    mock_main = MagicMock(return_value=0)
    monkeypatch.setattr(routing_cli, "main", mock_main)
    monkeypatch.setattr(
        "sys.argv",
        ["orchestune", "agent", "route", "--intent", "local", "--json"],
    )
    with pytest.raises(SystemExit) as exc:
        root_cli.main()
    assert exc.value.code == 0
    mock_main.assert_called_once()
