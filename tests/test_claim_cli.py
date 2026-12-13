"""Tests for the public ``orchestune agent claim`` command boundary."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from orchestune.claim.contracts import (
    ClaimFailure,
    ClaimFailureReason,
    ClaimOutcome,
    ClaimOverlapWarning,
    ClaimStage,
    OwnerKind,
    ReservationKind,
)

pytestmark = pytest.mark.integration


def _success(*, owner_token: str = "owner-token-should-not-be-printed") -> ClaimOutcome:
    return ClaimOutcome(
        success=True,
        issue_number=123,
        claim_id="claim-123",
        branch="codex/issue-123-example",
        worktree_path=Path("/tmp/worktrees/claim-123"),
        base_ref="origin/main",
        owner_kind=OwnerKind.INTERACTIVE,
        reservation_kind=ReservationKind.FOOTPRINT,
        stage=ClaimStage.COMPLETED,
        owner_token=owner_token,
    )


def test_no_apply_passes_read_only_request_and_renders_preview(capsys):
    from orchestune.claim.cli import main

    with patch("orchestune.claim.cli.claim_task", return_value=_success()) as claim:
        assert main(["123", "--state", "state.json", "--timeout", "2.5"]) == 0

    request = claim.call_args.args[0]
    assert request.issue_number == 123
    assert request.dry_run is True
    assert request.state_path == Path("state.json")
    assert request.timeout_seconds == 2.5
    assert claim.call_args.kwargs["apply"] is False
    output = capsys.readouterr().out
    assert "Dry run" in output
    assert "Issue: #123" in output
    assert "Planned branch: codex/issue-123-example" in output
    assert "Unverified:" in output
    assert "owner-token-should-not-be-printed" not in output


def test_success_renders_claim_details_and_persists_token(tmp_path, capsys):
    from orchestune.claim.cli import main

    with (
        patch("orchestune.claim.cli.claim_task", return_value=_success()) as claim,
        patch("orchestune.claim.cli._token_directory", return_value=tmp_path),
    ):
        assert main(["--apply", "123"]) == 0

    output = capsys.readouterr().out
    assert "Issue: #123" in output
    assert "Claim ID: claim-123" in output
    assert "Branch: codex/issue-123-example" in output
    assert f"Worktree: {_success().worktree_path}" in output
    assert "Base: origin/main" in output
    assert "Owner kind: interactive" in output
    assert "owner-token-should-not-be-printed" not in output
    assert claim.call_args.kwargs["apply"] is True
    assert not (tmp_path / "claim-123.token").exists()


def test_failure_uses_reason_exit_code_and_recovery_diagnostic(capsys):
    from orchestune.claim.cli import main

    failure = ClaimFailure(
        reason=ClaimFailureReason.CLAIM_CONFLICT,
        message="Claim conflict with issue #99",
        conflicting_issue_number=99,
        conflicting_branch="codex/issue-99-active",
        conflicting_path=Path("/tmp/worktrees/active"),
        next_actions=("Resume the existing claim or select another issue.",),
    )
    outcome = ClaimOutcome(success=False, issue_number=123, failure=failure)
    with patch("orchestune.claim.cli.claim_task", return_value=outcome):
        assert main(["--apply", "123"]) == 20

    stderr = capsys.readouterr().err
    assert "reason=claim_conflict" in stderr
    assert "conflicting_issue=#99" in stderr
    assert "conflicting_branch=codex/issue-99-active" in stderr
    assert f"conflicting_path={failure.conflicting_path}" in stderr
    assert "Next action: Resume the existing claim" in stderr


def test_git_fetch_failure_renders_detail_and_recovery_actions(capsys):
    from orchestune.claim import cli as claim_cli
    from orchestune.claim.cli import main

    failure = ClaimFailure(
        reason=ClaimFailureReason.GIT_FETCH_FAILED,
        message="git fetch --no-write-fetch-head origin failed: Read-only file system",
        next_actions=(
            "Check the Git error above and resolve any connection, authentication, or origin configuration problem.",
            "For permission or read-only errors, check checkout and shared Git directory mount permissions; fetch, refs, objects, and later worktree creation require Git metadata write access.",
            "Retry the original `orchestune agent claim 1719` command in an environment authorized to write the Git directory.",
        ),
    )
    with patch.object(
        claim_cli,
        "claim_task",
        return_value=ClaimOutcome(success=False, issue_number=1719, failure=failure),
    ):
        assert main(["--apply", "1719"]) == 30

    stderr = capsys.readouterr().err
    assert "reason=git_fetch_failed" in stderr
    assert "Read-only file system" in stderr
    assert "Git metadata write access" in stderr
    assert "Retry the original `orchestune agent claim 1719`" in stderr


def test_unexpected_service_error_is_redacted_without_a_traceback(capsys):
    from orchestune.claim.cli import main

    with patch(
        "orchestune.claim.cli.claim_task",
        side_effect=RuntimeError("owner-token-should-not-be-printed"),
    ):
        assert main(["123"]) == 1

    stderr = capsys.readouterr().err
    assert "reason=generic_error" in stderr
    assert "error_type=RuntimeError" in stderr
    assert "owner-token-should-not-be-printed" not in stderr


def test_unavailable_github_graphql_is_reported_as_forge_unavailable(capsys):
    """#1334: GraphQL 403 without a complete REST answer names the cause."""
    from orchestune.claim.cli import main
    from orchestune.forge import ForgeGraphQLUnavailableError

    with patch(
        "orchestune.claim.cli.claim_task",
        side_effect=ForgeGraphQLUnavailableError("owner-token-should-not-be-printed"),
    ):
        assert main(["--apply", "123"]) == 35

    stderr = capsys.readouterr().err
    assert "reason=forge_unavailable" in stderr
    assert "GraphQL" in stderr
    assert "Next action:" in stderr
    assert "generic_error" not in stderr
    assert "owner-token-should-not-be-printed" not in stderr


def test_amend_footprint_reports_unavailable_github_graphql(capsys):
    from orchestune.claim.cli import main
    from orchestune.forge import ForgeGraphQLUnavailableError

    with patch(
        "orchestune.claim.cli.amend_claim_footprint",
        side_effect=ForgeGraphQLUnavailableError("detail"),
    ):
        assert main(["--apply", "123", "--amend-footprint"]) == 35

    assert "reason=forge_unavailable" in capsys.readouterr().err


def test_resume_previews_through_claim_service(capsys):
    from orchestune.claim import cli

    with (
        patch.object(cli, "_token_directory", return_value=Path(".")),
        patch.object(cli, "claim_task", return_value=_success()) as claim,
        patch.object(cli, "resume_claim") as resume,
    ):
        assert cli.main(["123", "--resume", "claim-123"]) == 0
    request = claim.call_args.args[0]
    assert request.resume_claim_id == "claim-123"
    assert request.dry_run is True
    assert claim.call_args.kwargs["apply"] is False
    resume.assert_not_called()
    assert "Dry run" in capsys.readouterr().out


@pytest.mark.parametrize("apply", [False, True])
def test_adopt_pr_respects_apply_flag(apply):
    from orchestune.claim import cli

    argv = ["123", "--adopt-pr", "42"]
    if apply:
        argv.append("--apply")
    with (
        patch.object(cli, "_token_directory", return_value=Path(".")),
        patch.object(cli, "claim_task", return_value=_success()) as claim,
    ):
        assert cli.main(argv) == 0
    request = claim.call_args.args[0]
    assert request.adopt_pr == 42
    assert request.dry_run is not apply
    assert claim.call_args.kwargs["apply"] is apply


def test_resume_uses_protected_token_record(tmp_path, capsys):
    from orchestune.claim.cli import main

    token_record = tmp_path / "claim-123.token"
    token_record.write_text("stored-owner-token\n", encoding="utf-8")
    token_record.chmod(0o600)
    with (
        patch("orchestune.claim.cli._token_directory", return_value=tmp_path),
        patch("orchestune.claim.cli.resume_claim", return_value=_success()) as resume,
    ):
        assert main(["--apply", "123", "--resume", "claim-123", "--timeout", "3"]) == 0

    assert resume.call_args.args == ("claim-123", "")
    assert resume.call_args.kwargs["timeout_seconds"] == 3.0
    assert "stored-owner-token" not in capsys.readouterr().out


def test_read_owner_token_uses_windows_acl_instead_of_posix_mode_bits(tmp_path):
    from orchestune.infra.private_tokens import read_owner_token

    token_record = tmp_path / "claim-123.token"
    token_record.write_text("stored-owner-token\n", encoding="utf-8")
    token_record.chmod(0o644)

    with patch("orchestune.infra.private_tokens.os.name", "nt"):
        assert read_owner_token(tmp_path, "claim-123") == "stored-owner-token"


def test_success_renders_parent_base_when_present(tmp_path, capsys):
    from orchestune.claim.cli import main

    parent_outcome = ClaimOutcome(
        success=True,
        issue_number=998,
        claim_id="claim-998",
        branch="claude/issue-998-test",
        worktree_path=Path("/tmp/worktrees/claim-998"),
        base_ref="parent/issue-894",
        owner_kind=OwnerKind.INTERACTIVE,
        reservation_kind=ReservationKind.FOOTPRINT,
        stage=ClaimStage.COMPLETED,
        owner_token="tok",
    )
    with (
        patch("orchestune.claim.cli.claim_task", return_value=parent_outcome),
        patch("orchestune.claim.cli._token_directory", return_value=tmp_path),
    ):
        assert main(["--apply", "998"]) == 0

    output = capsys.readouterr().out
    assert "Base: parent/issue-894" in output


def _amended(**overrides):
    from orchestune.claim.amend import FootprintAmendOutcome

    fields = dict(
        success=True,
        issue_number=123,
        claim_id="claim-123",
        worktree_path=Path("/tmp/worktrees/claim-123"),
        previous_footprint=("orchestune/foo.py",),
        amended_footprint=("orchestune/foo.py", "docs/plan.md"),
        added=("docs/plan.md",),
        issue_body_updated=True,
    )
    fields.update(overrides)
    return FootprintAmendOutcome(**fields)


def test_amend_footprint_reads_token_by_claim_id_and_renders_added_files(
    tmp_path, capsys
):
    from orchestune.claim.cli import main

    token_record = tmp_path / "claim-123.token"
    token_record.write_text("stored-owner-token\n", encoding="utf-8")
    token_record.chmod(0o600)
    with (
        patch("orchestune.claim.cli._token_directory", return_value=tmp_path),
        patch(
            "orchestune.claim.cli.amend_claim_footprint", return_value=_amended()
        ) as amend,
        patch("orchestune.claim.cli.claim_task") as claim,
    ):
        assert main(["--apply", "123", "--amend-footprint", "--timeout", "2"]) == 0

    claim.assert_not_called()
    assert amend.call_args.args == (123,)
    kwargs = amend.call_args.kwargs
    assert kwargs["apply"] is True
    assert kwargs["timeout_seconds"] == 2.0
    assert "read_owner_token" not in kwargs
    output = capsys.readouterr().out
    assert "Claim ID: claim-123" in output
    assert "Added: docs/plan.md" in output
    assert "Issue footprint updated: yes" in output
    assert "stored-owner-token" not in output
    assert not (tmp_path / "claim-123.token.tmp").exists()


def test_amend_footprint_no_apply_is_read_only_preview(tmp_path, capsys):
    from orchestune.claim.cli import main

    with (
        patch("orchestune.claim.cli._token_directory", return_value=tmp_path),
        patch(
            "orchestune.claim.cli.amend_claim_footprint",
            return_value=_amended(issue_body_updated=False),
        ) as amend,
    ):
        assert main(["123", "--amend-footprint"]) == 0

    assert amend.call_args.kwargs["apply"] is False
    output = capsys.readouterr().out
    assert "Dry run" in output
    assert "Added: docs/plan.md" in output


def test_amend_footprint_failure_uses_reason_exit_code(tmp_path, capsys):
    from orchestune.claim.cli import main

    failure = ClaimFailure(
        reason=ClaimFailureReason.CLAIM_CONFLICT,
        message="Footprint overlaps issue #99",
        conflicting_issue_number=99,
    )
    with (
        patch("orchestune.claim.cli._token_directory", return_value=tmp_path),
        patch(
            "orchestune.claim.cli.amend_claim_footprint",
            return_value=_amended(success=False, failure=failure),
        ),
    ):
        assert main(["--apply", "123", "--amend-footprint"]) == 20

    stderr = capsys.readouterr().err
    assert "reason=claim_conflict" in stderr
    assert "conflicting_issue=#99" in stderr


def test_amend_footprint_and_resume_are_mutually_exclusive(capsys):
    import pytest

    from orchestune.claim.cli import main

    with pytest.raises(SystemExit) as exc:
        main(["--apply", "123", "--amend-footprint", "--resume", "claim-123"])
    assert exc.value.code == 2


_OVERLAP = ClaimOverlapWarning(
    issue_number=90,
    paths=("docs/ja/architecture.md", "tests/test_architecture.py"),
    branch="claude/issue-90-held",
    worktree_path=Path("/tmp/worktrees/issue-90"),
)


def _assert_overlap_warning(stderr: str) -> None:
    assert (
        "Warning: footprint overlaps issue #90: "
        "docs/ja/architecture.md, tests/test_architecture.py"
    ) in stderr
    assert "branch=claude/issue-90-held" in stderr
    assert f"worktree={_OVERLAP.worktree_path}" in stderr
    assert "merge" in stderr


def test_claim_success_and_preview_print_overlap_warnings_to_stderr(tmp_path, capsys):
    from dataclasses import replace

    from orchestune.claim.cli import main

    outcome = replace(_success(), warnings=(_OVERLAP,))
    for argv in (["123", "--apply"], ["123"]):
        with (
            patch("orchestune.claim.cli.claim_task", return_value=outcome),
            patch("orchestune.claim.cli._token_directory", return_value=tmp_path),
        ):
            assert main(argv) == 0
        captured = capsys.readouterr()
        _assert_overlap_warning(captured.err)
        assert "Warning:" not in captured.out


def test_claim_without_overlap_prints_no_warning(tmp_path, capsys):
    from orchestune.claim.cli import main

    with (
        patch("orchestune.claim.cli.claim_task", return_value=_success()),
        patch("orchestune.claim.cli._token_directory", return_value=tmp_path),
    ):
        assert main(["--apply", "123"]) == 0
    assert "Warning:" not in capsys.readouterr().err


def test_amend_success_prints_overlap_warnings_to_stderr(tmp_path, capsys):
    from orchestune.claim.amend import FootprintAmendOutcome
    from orchestune.claim.cli import main

    outcome = FootprintAmendOutcome(
        success=True,
        issue_number=123,
        claim_id="claim-123",
        worktree_path=Path("/tmp/worktrees/claim-123"),
        amended_footprint=("docs/ja/architecture.md",),
        warnings=(_OVERLAP,),
    )
    with (
        patch("orchestune.claim.cli.amend_claim_footprint", return_value=outcome),
        patch("orchestune.claim.cli._token_directory", return_value=tmp_path),
    ):
        assert main(["--apply", "123", "--amend-footprint"]) == 0
    _assert_overlap_warning(capsys.readouterr().err)


def test_amend_with_add_paths_passes_paths_to_amend_claim_footprint(tmp_path):
    from unittest.mock import patch

    from orchestune.claim.amend import FootprintAmendOutcome
    from orchestune.claim.cli import main

    outcome = FootprintAmendOutcome(
        success=True,
        issue_number=123,
        claim_id="claim-123",
        worktree_path=Path("/tmp/worktrees/claim-123"),
        amended_footprint=("docs/ja/architecture.md", "src/foo.py", "src/bar.py"),
    )
    with (
        patch(
            "orchestune.claim.cli.amend_claim_footprint", return_value=outcome
        ) as mock_amend,
        patch("orchestune.claim.cli._token_directory", return_value=tmp_path),
    ):
        assert (
            main(
                [
                    "--apply",
                    "123",
                    "--amend-footprint",
                    "--add-path",
                    "src/foo.py",
                    "--add-path",
                    "src/bar.py",
                ]
            )
            == 0
        )
        mock_amend.assert_called_once_with(
            123,
            apply=True,
            add_paths=("src/foo.py", "src/bar.py"),
            state_path=None,
            timeout_seconds=None,
        )


def test_add_path_without_amend_footprint_is_rejected():
    import pytest

    from orchestune.claim.cli import main

    with pytest.raises(SystemExit) as exc:
        main(["--apply", "123", "--add-path", "src/foo.py"])
    assert exc.value.code == 2


_PREVIEW_STDOUT = (
    "Dry run: validation succeeded; no Git, Forge, or state changes were made.\n"
    "Issue: #123\n"
    "Claim ID: claim-123\n"
    "Planned branch: codex/issue-123-example\n"
    f"Planned worktree: {Path('/tmp/worktrees/claim-123')}\n"
    "Planned base: origin/main\n"
    "Owner kind: interactive\n"
    "Unverified: Git fetch, worktree creation, state persistence, Forge metadata "
    "and label updates.\n"
)
_SUCCESS_STDOUT = (
    "Issue: #123\n"
    "Claim ID: claim-123\n"
    "Branch: codex/issue-123-example\n"
    f"Worktree: {Path('/tmp/worktrees/claim-123')}\n"
    "Base: origin/main\n"
    "Owner kind: interactive\n"
)
_CONFLICT_STDERR = (
    "Claim failed: reason=claim_conflict\n"
    "Message: Claim conflict with issue #99\n"
    "conflicting_issue=#99\n"
    "conflicting_branch=codex/issue-99-active\n"
    f"conflicting_path={Path('/tmp/worktrees/active')}\n"
    "Next action: Resume the existing claim or select another issue.\n"
)


class _TtyStream(io.StringIO):
    """A stand-in for an interactive UTF-8 terminal stream."""

    @property
    def encoding(self) -> str:  # type: ignore[override]
        return "utf-8"

    def isatty(self) -> bool:
        return True


def _use_tty(monkeypatch: pytest.MonkeyPatch, columns: int) -> _TtyStream:
    stream = _TtyStream()
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(sys, "stderr", stream)
    for name in ("CI", "ORCHESTUNE_CLI_PLAIN", "NO_COLOR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("COLUMNS", str(columns))
    return stream


def _failure_outcome() -> ClaimOutcome:
    failure = ClaimFailure(
        reason=ClaimFailureReason.CLAIM_CONFLICT,
        message="Claim conflict with issue #99",
        conflicting_issue_number=99,
        conflicting_branch="codex/issue-99-active",
        conflicting_path=Path("/tmp/worktrees/active"),
        next_actions=("Resume the existing claim or select another issue.",),
    )
    return ClaimOutcome(success=False, issue_number=123, failure=failure)


def test_plain_success_stdout_is_unchanged(tmp_path, capsys):
    from orchestune.claim.cli import main

    with (
        patch("orchestune.claim.cli.claim_task", return_value=_success()),
        patch("orchestune.claim.cli._token_directory", return_value=tmp_path),
    ):
        assert main(["--apply", "123"]) == 0
    captured = capsys.readouterr()
    assert captured.out == _SUCCESS_STDOUT
    assert captured.err == ""


def test_plain_preview_stdout_is_unchanged(tmp_path, capsys):
    from orchestune.claim.cli import main

    with (
        patch("orchestune.claim.cli.claim_task", return_value=_success()),
        patch("orchestune.claim.cli._token_directory", return_value=tmp_path),
    ):
        assert main(["123"]) == 0
    captured = capsys.readouterr()
    assert captured.out == _PREVIEW_STDOUT
    assert captured.err == ""


def test_plain_failure_stays_on_stderr_and_keeps_exit_code(capsys):
    from orchestune.claim.cli import main

    with patch("orchestune.claim.cli.claim_task", return_value=_failure_outcome()):
        assert main(["--apply", "123"]) == 20
    captured = capsys.readouterr()
    assert captured.err == _CONFLICT_STDERR
    assert captured.out == ""


@pytest.mark.parametrize("columns", [30, 200])
def test_tty_success_and_preview_keep_every_value_intact(
    tmp_path, monkeypatch, columns
):
    from orchestune.claim.cli import main

    with (
        patch("orchestune.claim.cli.claim_task", return_value=_success()),
        patch("orchestune.claim.cli._token_directory", return_value=tmp_path),
    ):
        stream = _use_tty(monkeypatch, columns)
        assert main(["--apply", "123"]) == 0
        assert main(["123"]) == 0
    assert stream.getvalue() == _SUCCESS_STDOUT + _PREVIEW_STDOUT


def test_tty_failure_keeps_conflicting_values_intact_on_narrow_width(monkeypatch):
    from orchestune.claim.cli import main

    with patch("orchestune.claim.cli.claim_task", return_value=_failure_outcome()):
        stream = _use_tty(monkeypatch, 30)
        assert main(["--apply", "123"]) == 20
    assert stream.getvalue() == _CONFLICT_STDERR


@pytest.mark.parametrize(
    "argv",
    [
        ["123", "--any-parent"],
        ["--next", "-p", "2088", "--parent-label", "board:open"],
        ["--next", "--any-parent", "-p", "2088"],
        ["--next", "--any-parent", "--parent-issue", "2088"],
    ],
)
def test_any_parent_and_parent_label_reject_invalid_combinations(argv):
    from orchestune.claim.cli import main

    with pytest.raises(SystemExit) as exc_info:
        main(argv)
    assert exc_info.value.code == 2


def test_next_without_any_parent_still_requires_parent_or_branch(monkeypatch):
    from orchestune.claim import cli as claim_cli_mod

    monkeypatch.setattr(claim_cli_mod, "infer_parent_issue_from_branch", lambda: None)
    with pytest.raises(SystemExit) as exc_info:
        claim_cli_mod.main(["--next"])
    assert exc_info.value.code == 2


def test_next_any_parent_forwards_board_query_and_emits_parent_issue_number(
    tmp_path, capsys, monkeypatch
):
    from unittest.mock import MagicMock

    from orchestune.claim import cli as claim_cli_mod
    from orchestune.claim.epic_board import EpicBoardQuery

    outcome = ClaimOutcome(
        success=True,
        issue_number=2389,
        parent_issue_number=2088,
        claim_id="claim-2389",
        branch="task/issue-2389",
        worktree_path=tmp_path / "wt-2389",
        base_ref="parent/issue-2088",
        lease_ref="refs/orchestune/leases/issue-2389",
        owner_kind=OwnerKind.INTERACTIVE,
        selection_reason="priority=high",
    )
    mock_next = MagicMock(return_value=outcome)

    def _fail_infer():
        raise AssertionError("should not infer branch when --any-parent")

    monkeypatch.setattr(claim_cli_mod, "_token_directory", lambda _s: tmp_path)
    monkeypatch.setattr(claim_cli_mod, "infer_parent_issue_from_branch", _fail_infer)
    monkeypatch.setattr(claim_cli_mod, "claim_next_task", mock_next)

    rc = claim_cli_mod.main(
        [
            "--next",
            "--any-parent",
            "--parent-label",
            "board:open",
            "--parent-label",
            "team:core",
            "--json",
        ]
    )

    assert rc == 0
    _, kwargs = mock_next.call_args
    assert kwargs["parent_issue_number"] is None
    assert kwargs["board_query"] == EpicBoardQuery(
        any_parent=True,
        parent_labels=("board:open", "team:core"),
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["mode"] == "preview"
    assert payload["issue_number"] == 2389
    assert payload["parent_issue_number"] == 2088
    assert payload["base_ref"] == "parent/issue-2088"
    assert payload["selection_reason"] == "priority=high"


def test_next_any_parent_dry_run_returns_exit_23_when_no_eligible_task(
    tmp_path, capsys, monkeypatch
):
    from unittest.mock import MagicMock

    from orchestune.claim import cli as claim_cli_mod

    empty_outcome = ClaimOutcome(
        success=False,
        issue_number=0,
        failure=ClaimFailure(
            reason=ClaimFailureReason.NO_ELIGIBLE_TASK,
            message="No eligible queued task found.",
        ),
    )
    mock_next = MagicMock(return_value=empty_outcome)
    monkeypatch.setattr(claim_cli_mod, "_token_directory", lambda _s: tmp_path)
    monkeypatch.setattr(claim_cli_mod, "claim_next_task", mock_next)

    rc = claim_cli_mod.main(["--next", "--any-parent", "--json"])

    assert rc == 23
    assert mock_next.call_args.kwargs["apply"] is False
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["exit_code"] == 23
    assert payload["mode"] == "preview"
    assert payload["issue_number"] is None
    assert payload["parent_issue_number"] is None
    assert payload["failure_reason"] == "no_eligible_task"
