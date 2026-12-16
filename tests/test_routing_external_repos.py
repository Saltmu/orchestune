"""External-repository integration tests for unified routing and skill portability."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from orchestune.installer.cli import main as skills_cli_main
from orchestune.models import IssueRecord
from orchestune.routing.contracts import RouteRequest
from orchestune.routing.decide import decide_route
from orchestune.routing.observe import observe_route_state

_REPO_ROOT = Path(__file__).resolve().parent.parent


class _ReadOnlyForge:
    def __init__(self, issues: dict[int, IssueRecord]) -> None:
        self.issues = issues

    def check_auth(self) -> None:
        return None

    def get_issue(self, number: int) -> IssueRecord:
        return self.issues[number]

    def list_sub_issues(self, number: int) -> list[IssueRecord]:
        return []

    def find_issues_by_parent_metadata(self, number: int) -> list[IssueRecord]:
        return []

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"Mutating forge call forbidden during routing: {name}")


def _init_external_repo(path: Path, slug: str) -> Path:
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
    (path / "README.md").write_text(f"# {slug}\n", encoding="utf-8")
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


def test_orchestune_skill_package_has_no_external_relative_links() -> None:
    """Installed skills (`--scope project` / `--scope user`) must be self-contained."""
    skill_dir = _REPO_ROOT / "skills" / "orchestune"
    link_re = re.compile(r"\]\(([^)]+)\)")
    for md in sorted(skill_dir.rglob("*.md")):
        text = md.read_text(encoding="utf-8")
        for target in link_re.findall(text):
            if target.startswith(("http://", "https://", "#")):
                continue
            assert not target.startswith(
                ".."
            ), f"External relative link in {md}: {target}"
            resolved = (md.parent / target).resolve()
            assert (
                skill_dir.resolve() in resolved.parents
            ), f"Escapes skill package: {md} -> {target}"


@pytest.mark.integration
def test_external_repo_a_custom_vs_repo_b_workflow_template_and_cross_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Repo A: has its own complete custom workflow (AGENTS.md with claim + complete)
    repo_a = _init_external_repo(tmp_path / "repo-a", "acme/repo-a")
    agents_a = repo_a / "AGENTS.md"
    original_agents_a = (
        "# Repo A Discipline\n"
        "Run `orchestune agent claim <N> --apply` and `orchestune agent complete --apply`.\n"
    )
    agents_a.write_text(original_agents_a, encoding="utf-8")

    # Repo B: empty external repo where `orchestune skills install --target all --scope project`
    # installs standard skills + workflow-template
    repo_b = _init_external_repo(tmp_path / "repo-b", "acme/repo-b")
    monkeypatch.chdir(repo_b)
    rc = skills_cli_main(
        [
            "install",
            "--target",
            "all",
            "--scope",
            "project",
            "--source-dir",
            str(_REPO_ROOT),
        ]
    )
    assert rc == 0
    assert (repo_b / ".claude" / "skills" / "orchestune" / "SKILL.md").is_file()
    assert (
        repo_b / ".claude" / "skills" / "orchestune" / "references" / "decomposition.md"
    ).is_file()
    assert (
        repo_b / ".claude" / "skills" / "orchestune" / "references" / "routing.md"
    ).is_file()

    forge = _ReadOnlyForge(
        {
            5: IssueRecord(
                number=5,
                title="Feature",
                body="spec",
                labels=(),
                state="OPEN",
                created_at="2026-01-01T00:00:00Z",
            )
        }
    )

    # Repo A delegates to custom workflow without overwriting AGENTS.md
    sub_a = repo_a / "pkg"
    sub_a.mkdir()
    obs_a = observe_route_state(
        RouteRequest(intent="implement", issue_ref="#5", cwd=sub_a), forge=forge
    )
    dec_a = decide_route(RouteRequest(intent="implement", issue=5), obs_a)
    assert dec_a.route == "delegate_custom_workflow"
    assert dec_a.target.repo == "acme/repo-a"
    assert agents_a.read_text(encoding="utf-8") == original_agents_a

    # Repo B freshly installed workflow-template has unfilled placeholders -> stops before claim
    obs_b_unfilled = observe_route_state(
        RouteRequest(intent="implement", issue_ref="#5", cwd=repo_b), forge=forge
    )
    dec_b_unfilled = decide_route(
        RouteRequest(intent="implement", issue=5), obs_b_unfilled
    )
    assert dec_b_unfilled.route == "stop_workflow_incomplete"
    assert dec_b_unfilled.requires_confirmation is True

    # Once Repo B fills workflow-template placeholders, routing delegates to workflow-template
    for wt_dir in repo_b.rglob("workflow-template"):
        if wt_dir.is_dir():
            for md_file in wt_dir.rglob("*.md"):
                md_file.write_text(
                    "# Repo B Workflow\nRun `pytest`, `orchestune agent claim`, `orchestune agent complete`.\n",
                    encoding="utf-8",
                )
    obs_b_ready = observe_route_state(
        RouteRequest(intent="implement", issue_ref="#5", cwd=repo_b), forge=forge
    )
    dec_b_ready = decide_route(RouteRequest(intent="implement", issue=5), obs_b_ready)
    assert dec_b_ready.route == "delegate_workflow_template"
    assert dec_b_ready.target.repo == "acme/repo-b"

    # Cross-repo from Repo A targeting Repo B: status allowed, implement stopped
    obs_cross = observe_route_state(
        RouteRequest(intent="status", issue_ref="acme/repo-b#5", cwd=repo_a),
        forge=forge,
    )
    assert (
        decide_route(RouteRequest(intent="status", issue=5), obs_cross).route
        == "show_status"
    )
    assert (
        decide_route(RouteRequest(intent="status", issue=5), obs_cross).target.repo
        == "acme/repo-b"
    )
    assert (
        decide_route(RouteRequest(intent="implement", issue=5), obs_cross).route
        == "stop_cross_repo_mismatch"
    )


@pytest.mark.integration
def test_external_repo_missing_workflow_stops_without_creating_files(
    tmp_path: Path,
) -> None:
    repo = _init_external_repo(tmp_path / "repo-empty", "acme/empty")
    forge = _ReadOnlyForge(
        {
            9: IssueRecord(
                number=9,
                title="Fix",
                body="details",
                labels=(),
                state="OPEN",
                created_at="2026-01-01T00:00:00Z",
            )
        }
    )
    before = sorted(
        p.relative_to(repo).as_posix() for p in repo.rglob("*") if ".git" not in p.parts
    )
    obs = observe_route_state(
        RouteRequest(intent="implement", issue_ref="#9", cwd=repo), forge=forge
    )
    dec = decide_route(RouteRequest(intent="implement", issue=9), obs)
    after = sorted(
        p.relative_to(repo).as_posix() for p in repo.rglob("*") if ".git" not in p.parts
    )

    assert dec.route == "stop_workflow_missing"
    assert dec.requires_confirmation is True
    assert before == after


@pytest.mark.integration
def test_external_repo_without_remote_routes_local_before_gh_invocation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    from orchestune.routing import cli as routing_cli
    from orchestune.routing import observe as routing_observe

    repo = tmp_path / "external-no-remote"
    repo.mkdir(parents=True)
    subprocess.run(
        ["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "t@e.com"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True
    )
    (repo / "README.md").write_text("# local only\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "README.md"], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True
    )
    sub = repo / "src" / "pkg"
    sub.mkdir(parents=True)

    def _raise_on_gh(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("gh must not be invoked for local routing")

    monkeypatch.setattr(routing_observe, "GitHubForge", _raise_on_gh)

    before = sorted(
        p.relative_to(repo).as_posix() for p in repo.rglob("*") if ".git" not in p.parts
    )

    for intent, expected_op in (
        ("local", "start"),
        ("local_status", "status"),
        ("local_result", "result"),
        ("local_resume", "resume"),
    ):
        rc = routing_cli.main(["--intent", intent, "--cwd", str(sub), "--json"])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["route"] == "local"
        assert payload["target"]["checkout_root"] == repo.resolve().as_posix()
        assert payload["target"]["repo"] is None
        assert payload["next_action"]["argv"] == ["orchestune", "local", expected_op]
        assert "trial" not in payload["next_action"]["argv"]
        assert payload["requires_confirmation"] is False

    # Multiple candidates for local_resume -> waits for selection without auto-filling latest ID
    rc_multi = routing_cli.main(
        [
            "--intent",
            "local_resume",
            "--cwd",
            str(sub),
            "--candidate",
            "job-1",
            "--candidate",
            "job-2",
            "--json",
        ]
    )
    assert rc_multi == 0
    multi_payload = json.loads(capsys.readouterr().out)
    assert multi_payload["route"] == "clarify_target"
    assert multi_payload["requires_confirmation"] is True
    assert multi_payload["next_action"]["argv"] == []

    # Mixed local + GitHub write conflict -> waits for confirmation without executing either
    rc_conflict = routing_cli.main(
        [
            "--intent",
            "local",
            "--cwd",
            str(sub),
            "--conflict-reason",
            "local vs GitHub write",
            "--json",
        ]
    )
    assert rc_conflict == 0
    conflict_payload = json.loads(capsys.readouterr().out)
    assert conflict_payload["route"] == "clarify_conflict"
    assert conflict_payload["requires_confirmation"] is True
    assert conflict_payload["next_action"]["argv"] == []

    after = sorted(
        p.relative_to(repo).as_posix() for p in repo.rglob("*") if ".git" not in p.parts
    )
    assert before == after
