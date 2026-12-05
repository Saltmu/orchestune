"""Real CLI diagnosis and unified recovery tests (#2169)."""

import json

import pytest

from orchestune.recovery.cli import main
from tests.cli_tty_support import patch_tty_stdout

pytestmark = pytest.mark.integration

pytest_plugins = ["tests.test_local_claim_identity"]


@pytest.mark.parametrize(
    "legacy_flag",
    [
        ["--restore-marker"],
        ["--restart-blocked"],
        ["--release-to-review"],
        ["--release-abandoned-in-progress"],
        ["--takeover-dispatch"],
        ["--target-status", "queued"],
        ["--claim-id", "claim-1"],
        ["--external-id", "ext-1"],
        ["--launch-attempt-id", "att-1"],
    ],
)
def test_legacy_mode_flags_are_removed(legacy_flag, capsys):
    with pytest.raises(SystemExit) as error:
        main(["--issue", "7", *legacy_flag])
    assert error.value.code == 2
    assert "unrecognized arguments" in capsys.readouterr().err


def test_preview_and_apply_json_without_claim_id_or_reason(
    local_claim, monkeypatch, capsys
):
    from tests.conftest import FakeForge

    workspace, active, worktree = local_claim
    assert active.claim.claim_id
    monkeypatch.chdir(workspace.repository_root)
    before = workspace.run_state_path.read_bytes()
    forge = FakeForge()

    assert main(["--issue", "7", "--json"], forge=forge) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["diagnostics"]["claim_id"] == active.claim.claim_id
    assert "owner_token" not in json.dumps(preview)
    assert workspace.run_state_path.read_bytes() == before

    assert (
        main(["--issue", "7", "--to", "queued", "--apply", "--json"], forge=forge) == 0
    )
    applied = json.loads(capsys.readouterr().out)
    assert applied["success"] is True
    assert applied["action"] == "released"
    assert worktree.exists()


@pytest.mark.parametrize(
    "args",
    [
        ["--to", "invalid"],
        ["--reason", "   "],
        ["--timeout", "-1"],
    ],
)
def test_unified_cli_validation_errors(args):
    with pytest.raises(SystemExit) as error:
        main(["--issue", "7", *args])
    assert error.value.code == 2


def test_to_override_passes_through_to_service(monkeypatch, capsys):
    from orchestune.recovery import cli
    from orchestune.recovery.contracts import RecoveryResult

    requests = []

    def capture(request, forge=None, forge_factory=None):
        requests.append(request)
        return RecoveryResult(
            True, request.issue_number, "would_release_to_review", "preview"
        )

    monkeypatch.setattr(cli, "recover_claim", capture)
    assert (
        cli.main(
            [
                "--issue",
                "7",
                "--to",
                "blocked-human-review",
                "--reason",
                "resolved",
                "--json",
            ]
        )
        == 0
    )
    assert requests[0].to == "blocked-human-review"
    assert requests[0].reason == "resolved"
    assert not requests[0].apply
    capsys.readouterr()


def test_recovery_json_output_is_identical_on_tty(local_claim, monkeypatch, capsys):
    from tests.conftest import FakeForge

    workspace, _active, _worktree = local_claim
    monkeypatch.chdir(workspace.repository_root)
    forge = FakeForge()
    assert main(["--issue", "7", "--json"], forge=forge) == 0
    preview_plain = capsys.readouterr().out

    stream = patch_tty_stdout(monkeypatch)
    assert main(["--issue", "7", "--json"], forge=forge) == 0
    assert stream.getvalue() == preview_plain


def test_abandoned_in_progress_cli_preview_and_held_next_action(monkeypatch, capsys):
    from orchestune.recovery import cli
    from orchestune.recovery.contracts import RecoveryResult

    requests = []

    def capture_preview(request, forge=None, forge_factory=None):
        requests.append(request)
        return RecoveryResult(
            True,
            request.issue_number,
            "would_release_abandoned_in_progress",
            "preview",
            diagnostics={"target_label": "status:queued"},
        )

    monkeypatch.setattr(cli, "recover_claim", capture_preview)
    monkeypatch.setattr(cli, "GitHubForge", lambda: object())
    assert cli.main(["--issue", "2025", "--json"]) == 0
    assert requests[0].to == "auto"
    assert requests[0].apply is False
    out = json.loads(capsys.readouterr().out)
    assert out["action"] == "would_release_abandoned_in_progress"

    def capture_held(request, forge=None, forge_factory=None):
        return RecoveryResult(
            False,
            request.issue_number,
            "held",
            "open PR exists",
            diagnostics={
                "next_action": "orchestune agent claim 2025 --adopt-pr 99 --apply"
            },
        )

    monkeypatch.setattr(cli, "recover_claim", capture_held)
    assert cli.main(["--issue", "2025", "--to", "blocked-human-review", "--json"]) == 43
    failure_out = capsys.readouterr().out
    assert (
        failure_out.rstrip("\n").splitlines()[-1]
        == "Next: orchestune agent claim 2025 --adopt-pr 99 --apply"
    )
