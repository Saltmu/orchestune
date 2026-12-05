"""Tests for `orchestune status --detail` and `--json` blocked-human-review triage."""

from __future__ import annotations

import json
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from orchestune.blocked_report import classify_comment
from orchestune.dispatch.external_execution import ExternalExecutionHold, _hold_notice
from orchestune.infra.cli_output import CliOutput, make_output
from orchestune.issue_parsing import ChildDiscoveryResult
from orchestune.models import IssueRecord
from orchestune.monitor import main


def _output() -> tuple[CliOutput, StringIO]:
    stream = StringIO()
    return make_output(stream, env={}), stream


def test_hold_notice_emits_external_execution_held_marker() -> None:
    hold = ExternalExecutionHold(
        issue_number=21,
        reason="stale",
        runtime_state="unknown",
        claim_id="c1",
        launch_attempt_id="a1",
        external_id="ext-1",
    )
    assert classify_comment(_hold_notice(hold)) == frozenset(
        {"external-execution-held"}
    )


def test_parent_status_detail_shows_blocked_triage_and_done_coexistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issues = ChildDiscoveryResult(
        issues=[
            IssueRecord(
                number=2076,
                title="external held done",
                body="",
                labels=("status:done", "status:blocked-human-review"),
                state="OPEN",
                created_at="",
            ),
            IssueRecord(
                number=2077,
                title="review gate blocked",
                body="",
                labels=("status:blocked-human-review",),
                state="OPEN",
                created_at="",
            ),
        ],
        metadata_search_supported=True,
    )
    forge = MagicMock()
    forge.list_all_issue_comments.side_effect = lambda num: (
        [{"body": "<!-- orchestune:notice:external-execution-held -->"}]
        if num == 2076
        else [{"body": "<!-- orchestune:child-review-gate digest=abc -->"}]
    )
    monkeypatch.setattr(
        "orchestune.parent_status.find_children_by_parent", lambda _f, _p: issues
    )
    monkeypatch.setattr(
        "orchestune.parent_status.find_open_attempts", lambda _f, _p: []
    )
    monkeypatch.chdir(tmp_path)
    out, stream = _output()

    code = main(
        ["-p", "1899", "--detail"], forge=forge, output=out, clock=lambda: 100.0
    )

    assert code == 0
    text = stream.getvalue()
    assert "blocked-human-review 詳細トリアージ" in text
    assert (
        "#2076 external held done [status:done 併存, external-execution-held 1]" in text
    )
    assert "gh issue edit 2076 --remove-label status:blocked-human-review" in text
    assert "#2077 review gate blocked [child-review-gate 1]" in text
    assert "gh issue view 2077 --comments" in text


def test_parent_status_json_outputs_triage_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issues = ChildDiscoveryResult(
        issues=[
            IssueRecord(
                number=55,
                title="held task",
                body="",
                labels=("status:blocked-human-review",),
                state="OPEN",
                created_at="",
            ),
        ],
        metadata_search_supported=True,
    )
    forge = MagicMock()
    forge.list_all_issue_comments.return_value = [
        {"body": "<!-- orchestune:notice:external-execution-held -->"}
    ]
    monkeypatch.setattr(
        "orchestune.parent_status.find_children_by_parent", lambda _f, _p: issues
    )
    monkeypatch.setattr(
        "orchestune.parent_status.find_open_attempts", lambda _f, _p: []
    )
    monkeypatch.chdir(tmp_path)
    out, stream = _output()

    code = main(["-p", "1899", "--json"], forge=forge, output=out, clock=lambda: 100.0)

    assert code == 0
    payload = json.loads(stream.getvalue())
    assert payload["totals"]["external-execution-held"] == 1
    assert payload["issues"][0]["issue_number"] == 55
    assert (
        payload["issues"][0]["recommended_command"] == "orchestune recover --issue 55"
    )


def test_cross_repo_status_detail_and_json(tmp_path: Path) -> None:
    forge = MagicMock()
    forge.list_issues_by_label.return_value = [
        IssueRecord(
            number=12,
            title="token limit hit",
            body="",
            labels=("status:blocked-human-review",),
            state="OPEN",
            created_at="",
        )
    ]
    forge.list_all_issue_comments.return_value = [
        {"body": "<!-- orchestune:completion-token-limit c1 -->"}
    ]
    run_state = tmp_path / "run_state.json"
    out_detail, stream_detail = _output()
    code_detail = main(
        ["--run-state-path", str(run_state), "-d"],
        forge=forge,
        output=out_detail,
        clock=lambda: 100.0,
    )
    assert code_detail == 0
    assert "#12 token limit hit [token-limit 1]" in stream_detail.getvalue()
    assert "orchestune recover --issue 12" in stream_detail.getvalue()

    out_json, stream_json = _output()
    code_json = main(
        ["--run-state-path", str(run_state), "--json"],
        forge=forge,
        output=out_json,
        clock=lambda: 100.0,
    )
    assert code_json == 0
    payload = json.loads(stream_json.getvalue())
    assert payload["totals"]["token-limit"] == 1
    assert payload["issues"][0]["issue_number"] == 12


def test_status_detail_rejects_watch_and_reports_forge_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--detail", "--watch"])
    assert exc.value.code == 2

    forge = MagicMock()
    forge.list_issues_by_label.side_effect = RuntimeError("gh down")
    out, _ = _output()
    code = main(["--json"], forge=forge, output=out)
    assert code == 1
    assert "failed to list blocked issues" in capsys.readouterr().err

    issues = ChildDiscoveryResult(
        issues=[
            IssueRecord(
                number=99,
                title="blocked",
                body="",
                labels=("status:blocked-human-review",),
                state="OPEN",
                created_at="",
            )
        ],
        metadata_search_supported=True,
    )
    parent_forge = MagicMock()
    parent_forge.list_all_issue_comments.side_effect = RuntimeError("comments down")
    monkeypatch.setattr(
        "orchestune.parent_status.find_children_by_parent", lambda _f, _p: issues
    )
    monkeypatch.setattr(
        "orchestune.parent_status.find_open_attempts", lambda _f, _p: []
    )
    monkeypatch.chdir(tmp_path)
    out_parent, _ = _output()
    parent_code = main(
        ["-p", "1899", "--detail"],
        forge=parent_forge,
        output=out_parent,
        clock=lambda: 100.0,
    )
    assert parent_code == 1
    assert "failed to read comments for issue 99" in capsys.readouterr().err
