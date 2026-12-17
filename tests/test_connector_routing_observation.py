"""Contract tests for connector-backed routing observation and allowlist fallback."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from orchestune.forge import ForgeAuthError, ForgeError, GitHubForge
from orchestune.forge import admin as forge_admin
from orchestune.forge.issues import ForgeUnsupportedIssueFieldsError
from orchestune.models import IssueRecord
from orchestune.routing import cli as routing_cli
from orchestune.routing.connector_observation import (
    CONNECTOR_OBSERVATION_SCHEMA_VERSION,
    ConnectorObservationError,
    validate_connector_observation,
)
from orchestune.routing.contracts import RouteRequest
from orchestune.routing.decide import decide_route
from orchestune.routing.observe import observe_route_state

pytestmark = pytest.mark.integration


def _init_git_repo(path: Path, slug: str = "acme/alpha") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "t@e.com"],
        cwd=path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "T"], cwd=path, check=True, capture_output=True
    )
    (path / "README.md").write_text("# test\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "README.md"], cwd=path, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "remote", "add", "origin", f"https://github.com/{slug}.git"],
        cwd=path,
        check=True,
        capture_output=True,
    )
    return path


def _valid_payload(
    *,
    repo: str = "acme/alpha",
    issue_number: int = 42,
    completeness: str = "complete",
    sub_issues: dict[str, Any] | None = None,
    metadata_children: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": CONNECTOR_OBSERVATION_SCHEMA_VERSION,
        "source": "connector",
        "repo": repo,
        "issue_number": issue_number,
        "completeness": completeness,
        "issue": {
            "state": "OPEN",
            "title": "Sample issue",
            "body": "Body text",
            "labels": ["status:queued"],
            "created_at": "2026-01-01T00:00:00Z",
        },
        "sub_issues": (
            {"status": "complete", "items": []} if sub_issues is None else sub_issues
        ),
        "metadata_children": (
            {"status": "complete", "items": []}
            if metadata_children is None
            else metadata_children
        ),
    }


class _ScriptedForge:
    def __init__(
        self,
        *,
        auth_error: Exception | None = None,
        issue_error: Exception | None = None,
        issue: IssueRecord | None = None,
        return_none: bool = False,
    ) -> None:
        self.auth_error = auth_error
        self.issue_error = issue_error
        self.issue = issue
        self.return_none = return_none
        self.calls: list[str] = []

    def check_auth(self) -> None:
        self.calls.append("check_auth")
        if self.auth_error is not None:
            raise self.auth_error

    def get_issue(self, number: int) -> IssueRecord | None:
        self.calls.append(f"get_issue:{number}")
        if self.issue_error is not None:
            raise self.issue_error
        if self.return_none:
            return None
        return self.issue or IssueRecord(
            number=number,
            title="GH issue",
            body="",
            labels=(),
            state="OPEN",
            created_at="2026-01-01T00:00:00Z",
        )

    def list_sub_issues(self, _number: int) -> list[IssueRecord]:
        return []

    def find_issues_by_parent_metadata(self, _number: int) -> list[IssueRecord]:
        return []


def test_check_auth_distinguishes_missing_unauthenticated_and_other_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    forge = GitHubForge()

    monkeypatch.setattr(forge_admin.shutil, "which", lambda _name: None)
    with pytest.raises(ForgeAuthError) as exc_missing:
        forge.check_auth()
    assert exc_missing.value.reason == "gh_missing"

    monkeypatch.setattr(forge_admin.shutil, "which", lambda _name: "/usr/bin/gh")

    def _run_unauth(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            ["gh", "auth", "status"],
            1,
            stdout="",
            stderr="You are not logged into any GitHub hosts. To log in, run: gh auth login",
        )

    monkeypatch.setattr(forge_admin.subprocess, "run", _run_unauth)
    with pytest.raises(ForgeAuthError) as exc_unauth:
        forge.check_auth()
    assert exc_unauth.value.reason == "gh_unauthenticated"

    for stderr in (
        "HTTP 403: API rate limit exceeded",
        "error connecting to api.github.com: network unreachable",
        "HTTP 502 Bad Gateway",
        "totally unknown failure message",
    ):

        def _run_other(
            *_args: Any, _stderr: str = stderr, **_kwargs: Any
        ) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                ["gh", "auth", "status"], 1, stdout="", stderr=_stderr
            )

        monkeypatch.setattr(forge_admin.subprocess, "run", _run_other)
        with pytest.raises(ForgeAuthError) as exc_other:
            forge.check_auth()
        assert exc_other.value.reason == "auth_check_failed"


def test_get_issue_raises_unsupported_fields_error_when_rest_cannot_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    forge = GitHubForge()

    def _fake_run(args: list[str], input_text: str | None = None) -> str:
        _ = input_text
        if args[:3] == ["gh", "issue", "view"]:
            raise subprocess.CalledProcessError(
                1, args, stderr="Unknown JSON field: parent"
            )
        if args[:2] == ["gh", "api"]:
            return json.dumps({"number": 42, "title": "Old gh", "state": "open"})
        raise AssertionError(f"Unexpected call: {args}")

    monkeypatch.setattr(forge, "_run", _fake_run)
    with pytest.raises(ForgeUnsupportedIssueFieldsError):
        forge.get_issue(42)


def test_get_issue_rest_fallback_still_succeeds_when_rest_reports_relationships(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    forge = GitHubForge()

    def _fake_run(args: list[str], input_text: str | None = None) -> str:
        _ = input_text
        if args[:3] == ["gh", "issue", "view"]:
            raise subprocess.CalledProcessError(
                1, args, stderr="Unknown JSON field: blockedBy"
            )
        if args[:2] == ["gh", "api"]:
            return json.dumps(
                {
                    "number": 42,
                    "title": "Old gh with REST summary",
                    "body": "",
                    "state": "open",
                    "labels": [],
                    "created_at": "2026-01-01T00:00:00Z",
                    "sub_issues_summary": {"total": 0},
                    "issue_dependencies_summary": {"total_blocked_by": 0},
                }
            )
        raise AssertionError(f"Unexpected call: {args}")

    monkeypatch.setattr(forge, "_run", _fake_run)
    rec = forge.get_issue(42)
    assert rec is not None
    assert rec.number == 42


def test_connector_observation_rejects_schema_mismatch_forbidden_and_unknown_keys() -> (
    None
):
    bad_version = _valid_payload()
    bad_version["schema_version"] = 2
    with pytest.raises(ConnectorObservationError):
        validate_connector_observation(
            bad_version, expected_repo="acme/alpha", expected_issue=42
        )

    for forbidden_key in ("claim_state", "is_parent_epic", "approval", "token"):
        payload = _valid_payload()
        payload[forbidden_key] = "injected"
        with pytest.raises(ConnectorObservationError) as exc:
            validate_connector_observation(
                payload, expected_repo="acme/alpha", expected_issue=42
            )
        assert f"forbidden:{forbidden_key}" in exc.value.gaps

    unknown = _valid_payload()
    unknown["extra"] = 1
    with pytest.raises(ConnectorObservationError):
        validate_connector_observation(
            unknown, expected_repo="acme/alpha", expected_issue=42
        )

    with pytest.raises(ConnectorObservationError):
        validate_connector_observation(
            _valid_payload(repo="other/repo"),
            expected_repo="acme/alpha",
            expected_issue=42,
        )


def test_connector_observation_distinguishes_unobserved_from_empty_and_4_states() -> (
    None
):
    empty_ok = validate_connector_observation(
        _valid_payload(
            sub_issues={"status": "complete", "items": []},
            metadata_children={"status": "complete", "items": []},
        ),
        expected_repo="acme/alpha",
        expected_issue=42,
    )
    assert empty_ok.sub_issues == ()
    assert empty_ok.metadata_children == ()

    missing_sub = _valid_payload()
    del missing_sub["sub_issues"]
    with pytest.raises(ConnectorObservationError) as exc_missing:
        validate_connector_observation(
            missing_sub, expected_repo="acme/alpha", expected_issue=42
        )
    assert exc_missing.value.completeness == "incomplete"

    for state in ("unsupported", "incomplete", "failed"):
        with pytest.raises(ConnectorObservationError) as exc_state:
            validate_connector_observation(
                _valid_payload(completeness=state),
                expected_repo="acme/alpha",
                expected_issue=42,
            )
        assert exc_state.value.completeness == state


@pytest.mark.parametrize(
    ("raw_msg", "secret"),
    [
        ("leaked ghp_secretTokenValue123456", "ghp_secretTokenValue123456"),
        ("Authorization: token supersecret987", "supersecret987"),
        ("password=mySuperPassword42", "mySuperPassword42"),
    ],
)
def test_connector_observation_redacts_secrets_in_error_messages(
    raw_msg: str, secret: str
) -> None:
    payload = _valid_payload(completeness="failed")
    payload["error"] = {"code": "auth", "message": raw_msg}
    with pytest.raises(ConnectorObservationError) as exc:
        validate_connector_observation(
            payload, expected_repo="acme/alpha", expected_issue=42
        )
    assert secret not in str(exc.value)


@pytest.mark.parametrize("bad_state", ["CLOSED ", " OPEN", "MERGED", "pending"])
def test_connector_observation_rejects_unsupported_issue_states(bad_state: str) -> None:
    payload = _valid_payload()
    payload["issue"]["state"] = bad_state
    with pytest.raises(ConnectorObservationError) as exc:
        validate_connector_observation(
            payload, expected_repo="acme/alpha", expected_issue=42
        )
    assert exc.value.completeness == "incomplete"


@pytest.mark.parametrize(
    ("forge_kwargs", "expected_reason"),
    [
        (
            {"auth_error": ForgeAuthError("missing", reason="gh_missing")},
            "gh_missing",
        ),
        (
            {"auth_error": ForgeAuthError("unauth", reason="gh_unauthenticated")},
            "gh_unauthenticated",
        ),
        (
            {"issue_error": ForgeUnsupportedIssueFieldsError("unsupported parent")},
            "gh_unsupported_issue_fields",
        ),
    ],
)
def test_auto_backend_switches_only_on_allowlist_reasons(
    tmp_path: Path,
    forge_kwargs: dict[str, Any],
    expected_reason: str,
) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    obs = observe_route_state(
        RouteRequest(intent="status", issue_ref="#42", cwd=repo, backend="auto"),
        forge=_ScriptedForge(**forge_kwargs),
        connector_observation=_valid_payload(),
    )
    assert obs.observation_source == "connector"
    assert obs.observation_completeness == "complete"
    assert obs.fallback_reason == expected_reason
    assert obs.issue_state == "OPEN"


@pytest.mark.parametrize(
    "forge_kwargs",
    [
        {"auth_error": ForgeAuthError("403 forbidden", reason="auth_check_failed")},
        {"auth_error": ForgeAuthError("unknown error")},
        {"issue_error": ForgeError("HTTP 403 permission denied")},
        {"issue_error": ForgeError("HTTP 429 rate limit exceeded")},
        {"issue_error": OSError("network unreachable")},
        {"issue_error": ForgeError("HTTP 503 service unavailable")},
        {"issue_error": ValueError("corrupted json")},
        {"return_none": True},
    ],
)
def test_auto_backend_never_switches_on_non_allowlist_failures(
    tmp_path: Path,
    forge_kwargs: dict[str, Any],
) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    obs = observe_route_state(
        RouteRequest(intent="status", issue_ref="#42", cwd=repo, backend="auto"),
        forge=_ScriptedForge(**forge_kwargs),
        connector_observation=_valid_payload(),
    )
    assert obs.observation_source == "gh"
    assert obs.fallback_reason is None
    decision = decide_route(RouteRequest(intent="status", issue=42), obs)
    assert decision.route in {"stop_auth_required", "stop_observation_failed"}
    assert decision.requires_confirmation is True


def test_explicit_gh_never_switches_and_explicit_connector_skips_gh(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    gh_missing = _ScriptedForge(
        auth_error=ForgeAuthError("missing", reason="gh_missing")
    )
    obs_gh = observe_route_state(
        RouteRequest(intent="status", issue_ref="#42", cwd=repo, backend="gh"),
        forge=gh_missing,
        connector_observation=_valid_payload(),
    )
    assert obs_gh.observation_source == "gh"
    assert obs_gh.auth_ok is False
    assert gh_missing.calls == ["check_auth"]

    never_call = _ScriptedForge()
    obs_conn = observe_route_state(
        RouteRequest(intent="status", issue_ref="#42", cwd=repo, backend="connector"),
        forge=never_call,
        connector_observation=_valid_payload(),
    )
    assert obs_conn.observation_source == "connector"
    assert obs_conn.issue_state == "OPEN"
    assert never_call.calls == []


def test_cli_supports_explicit_connector_observation_file_read_only(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    obs_file = tmp_path / "connector_obs.json"
    obs_file.write_text(json.dumps(_valid_payload()), encoding="utf-8")

    rc = routing_cli.main(
        [
            "--intent",
            "status",
            "--issue",
            "#42",
            "--cwd",
            str(repo),
            "--backend",
            "connector",
            "--connector-observation",
            str(obs_file),
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["route"] == "show_status"
    assert payload["target"]["issue"] == 42
    assert not (repo / "run_state.json").exists()


def test_get_issue_preserves_rest_dependency_failure_instead_of_relabeling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from orchestune.forge import ForgeGraphQLUnavailableError

    forge = GitHubForge()

    def _fake_run(args: list[str], input_text: str | None = None) -> str:
        _ = input_text
        if args[:3] == ["gh", "issue", "view"]:
            raise subprocess.CalledProcessError(
                1, args, stderr="Unknown JSON field: parent"
            )
        if args[:2] == ["gh", "api"] and "dependencies/blocked_by" in args[-1]:
            raise subprocess.CalledProcessError(
                1, args, stderr="HTTP 403: API rate limit exceeded"
            )
        if args[:2] == ["gh", "api"]:
            return json.dumps(
                {
                    "number": 42,
                    "title": "Old gh",
                    "body": "",
                    "state": "open",
                    "labels": [],
                    "created_at": "2026-01-01T00:00:00Z",
                    "sub_issues_summary": {"total": 0},
                    "issue_dependencies_summary": {"total_blocked_by": 1},
                }
            )
        raise AssertionError(f"Unexpected call: {args}")

    monkeypatch.setattr(forge, "_run", _fake_run)
    with pytest.raises(ForgeGraphQLUnavailableError) as exc_info:
        forge.get_issue(42)
    assert not isinstance(exc_info.value, ForgeUnsupportedIssueFieldsError)


def test_connector_observation_preserves_native_parent_for_reparented_metadata_child(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    payload = _valid_payload(
        metadata_children={
            "status": "complete",
            "items": [
                {
                    "number": 99,
                    "state": "OPEN",
                    "title": "Reparented child",
                    "body": "```yaml\nparent_issue_number: 42\n```\n",
                    "labels": [],
                    "created_at": "2026-01-01T00:00:00Z",
                    "parent": {"number": 777},
                }
            ],
        }
    )
    obs = observe_route_state(
        RouteRequest(
            intent="implement", issue_ref="#42", cwd=repo, backend="connector"
        ),
        connector_observation=payload,
    )
    assert obs.is_parent_epic is False

    bad_parent = _valid_payload(
        metadata_children={
            "status": "complete",
            "items": [
                {
                    "number": 99,
                    "state": "OPEN",
                    "title": "Bad parent",
                    "body": "",
                    "labels": [],
                    "created_at": "2026-01-01T00:00:00Z",
                    "parent": {"number": "invalid"},
                }
            ],
        }
    )
    with pytest.raises(ConnectorObservationError):
        validate_connector_observation(
            bad_parent, expected_repo="acme/alpha", expected_issue=42
        )
