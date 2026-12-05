"""Local CLI review execution and subagent evidence recording (#1949)."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import cast

import pytest

from orchestune.dispatch import review_cli
from orchestune.review.local_evidence import parse_local_review_evidence

pytestmark = pytest.mark.integration

REPO = "octo/example"
PR = 17


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return result.stdout.strip()


def _repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "a.txt").write_text("two\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-m", "head")
    return repo, base


def _ok(
    stdout: str,
) -> object:
    def run(
        cmd: Sequence[str], cwd: Path, timeout: int
    ) -> subprocess.CompletedProcess[str]:
        assert timeout > 0
        assert cmd[0] in {"claude", "codex", "agy", "grok"}
        return subprocess.CompletedProcess(list(cmd), 0, stdout=stdout, stderr="")

    return run


FINDINGS = json.dumps(
    {
        "findings": [
            {"location": "a.txt:1", "body": "check this", "severity": "required"}
        ]
    }
)


def test_run_local_cli_review_writes_evidence_for_each_cli(tmp_path: Path) -> None:
    from orchestune.complete.local_review_runner import run_local_cli_review

    repo, base = _repo(tmp_path)
    for reviewer, needle in (
        ("claude", "claude"),
        ("codex-cli", "codex"),
        ("agy", "agy"),
        ("grok", "grok"),
    ):
        seen: list[str] = []

        def run(
            cmd: Sequence[str], cwd: Path, timeout: int, *, _seen: list[str] = seen
        ) -> subprocess.CompletedProcess[str]:
            _seen.append(cmd[0])
            return subprocess.CompletedProcess(list(cmd), 0, stdout=FINDINGS, stderr="")

        output = tmp_path / f"{needle}.json"
        evidence = run_local_cli_review(
            repository=REPO,
            pr_number=PR,
            base_ref=base,
            output_path=output,
            reviewer=reviewer,
            repo_root=repo,
            command_runner=run,
        )
        assert seen == [needle]
        loaded = parse_local_review_evidence(
            json.loads(output.read_text(encoding="utf-8"))
        )
        assert loaded == evidence
        assert loaded.backend == "local-cli"
        assert loaded.reviewer == needle
        assert loaded.reviewer_meta == {"command": needle}
        assert loaded.diff_digest
        assert loaded.findings[0].source == "local_finding:1"


def test_run_local_cli_review_rejects_head_move(tmp_path: Path) -> None:
    from orchestune.complete.local_review_runner import (
        LocalReviewRunnerError,
        run_local_cli_review,
    )

    repo, base = _repo(tmp_path)
    output = tmp_path / "out.json"

    def run(
        cmd: Sequence[str], cwd: Path, timeout: int
    ) -> subprocess.CompletedProcess[str]:
        (repo / "a.txt").write_text("three\n", encoding="utf-8")
        _git(repo, "add", "a.txt")
        _git(repo, "commit", "-m", "moved")
        return subprocess.CompletedProcess(list(cmd), 0, stdout=FINDINGS, stderr="")

    with pytest.raises(LocalReviewRunnerError, match="HEAD changed") as raised:
        run_local_cli_review(
            repository=REPO,
            pr_number=PR,
            base_ref=base,
            output_path=output,
            reviewer="claude",
            repo_root=repo,
            command_runner=run,
        )
    assert raised.value.reason_code == "review_head_mismatch"
    assert not output.exists()


@pytest.mark.parametrize(
    "runner",
    [
        lambda cmd, cwd, timeout: subprocess.CompletedProcess(
            list(cmd), 2, stdout="", stderr="no"
        ),
        "timeout",
        "bad-json",
    ],
)
def test_run_local_cli_review_fail_closed(tmp_path: Path, runner: object) -> None:
    from orchestune.complete.local_review_runner import (
        LocalReviewRunnerError,
        run_local_cli_review,
    )

    repo, base = _repo(tmp_path)
    output = tmp_path / "missing.json"

    def run(
        cmd: Sequence[str], cwd: Path, timeout: int
    ) -> subprocess.CompletedProcess[str]:
        if runner == "timeout":
            raise subprocess.TimeoutExpired(cmd, timeout)
        if runner == "bad-json":
            return subprocess.CompletedProcess(list(cmd), 0, stdout="{nope", stderr="")
        assert callable(runner)
        command = cast(
            Callable[[Sequence[str], Path, int], subprocess.CompletedProcess[str]],
            runner,
        )
        return command(cmd, cwd, timeout)

    with pytest.raises(LocalReviewRunnerError):
        run_local_cli_review(
            repository=REPO,
            pr_number=PR,
            base_ref=base,
            output_path=output,
            reviewer="codex",
            repo_root=repo,
            command_runner=run,
        )
    assert not output.exists()


def test_record_subagent_review_writes_bound_evidence(tmp_path: Path) -> None:
    from orchestune.complete.local_review_runner import record_subagent_review

    repo, base = _repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    source = tmp_path / "in.json"
    source.write_text(
        json.dumps(
            {
                "findings": [{"location": "a.txt:2", "body": "note"}],
                "reviewed_head_sha": head,
                "reviewer_meta": {"agent_type": "reviewer"},
            }
        ),
        encoding="utf-8",
    )
    output = tmp_path / "sub.json"
    evidence = record_subagent_review(
        repository=REPO,
        pr_number=PR,
        base_ref=base,
        input_path=source,
        output_path=output,
        reviewer_meta={"model": "test"},
        repo_root=repo,
    )
    loaded = parse_local_review_evidence(json.loads(output.read_text(encoding="utf-8")))
    assert loaded == evidence
    assert loaded.backend == "subagent"
    assert loaded.reviewer_meta == {"agent_type": "reviewer", "model": "test"}
    assert loaded.diff_digest
    assert loaded.evidence_digest


def test_record_subagent_review_fail_closed(tmp_path: Path) -> None:
    from orchestune.complete.local_review_runner import (
        LocalReviewRunnerError,
        record_subagent_review,
    )

    repo, base = _repo(tmp_path)
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    output = tmp_path / "out.json"
    with pytest.raises(LocalReviewRunnerError):
        record_subagent_review(
            repository=REPO,
            pr_number=PR,
            base_ref=base,
            input_path=bad,
            output_path=output,
            repo_root=repo,
        )
    assert not output.exists()
    source = tmp_path / "in.json"
    source.write_text(FINDINGS, encoding="utf-8")
    with pytest.raises(LocalReviewRunnerError, match="HEAD") as raised:
        record_subagent_review(
            repository=REPO,
            pr_number=PR,
            base_ref=base,
            input_path=source,
            output_path=output,
            expected_head_sha="a" * 40,
            repo_root=repo,
        )
    assert raised.value.reason_code == "review_head_mismatch"
    assert not output.exists()
    unbound = tmp_path / "unbound.json"
    unbound.write_text(FINDINGS, encoding="utf-8")
    with pytest.raises(LocalReviewRunnerError, match="missing reviewed_head_sha"):
        record_subagent_review(
            repository=REPO,
            pr_number=PR,
            base_ref=base,
            input_path=unbound,
            output_path=output,
            repo_root=repo,
        )
    assert not output.exists()


def test_review_cli_local_skips_parent_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from orchestune.complete import local_review_runner

    repo, base = _repo(tmp_path)

    def boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("_parent_of must not run")

    def fake_run(
        cmd: Sequence[str], cwd: Path, timeout: int
    ) -> subprocess.CompletedProcess[str]:
        assert cmd[0] == "claude"
        assert cwd == repo
        assert timeout == 600
        return subprocess.CompletedProcess(list(cmd), 0, stdout=FINDINGS, stderr="")

    monkeypatch.setattr(review_cli, "_parent_of", boom)
    monkeypatch.setattr(local_review_runner, "_default_command_runner", fake_run)
    output = tmp_path / "cli.json"
    code = review_cli.main(
        [
            "local",
            "--pr",
            str(PR),
            "--base",
            base,
            "--reviewer",
            "claude",
            "--output",
            str(output),
            "--repo",
            REPO,
            "--json",
        ],
        repository_root=repo,
    )
    captured = capsys.readouterr()
    assert code == 0, captured.err
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["backend"] == "local-cli"
    assert json.loads(captured.out)["evidence_digest"] == payload["evidence_digest"]


def test_review_cli_record_subagent_and_preserves_status_parser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    source = tmp_path / "in.json"
    source.write_text(
        json.dumps(json.loads(FINDINGS) | {"reviewed_head_sha": head}),
        encoding="utf-8",
    )
    output = tmp_path / "out.json"

    def boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("_parent_of must not run")

    monkeypatch.setattr(review_cli, "_parent_of", boom)
    code = review_cli.main(
        [
            "record-subagent",
            "--pr",
            str(PR),
            "--base",
            base,
            "--input",
            str(source),
            "--output",
            str(output),
            "--repo",
            REPO,
            "--agent-type",
            "reviewer",
            "--model",
            "m",
            "--session-id",
            "s",
        ],
        repository_root=repo,
    )
    assert code == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["backend"] == "subagent"
    assert payload["reviewer_meta"]["agent_type"] == "reviewer"
    with pytest.raises(SystemExit):
        review_cli.main(["local"])
    parser = review_cli._parser()
    status = parser.parse_args(["status", "--pr", "3", "--json"])
    assert status.command == "status"
    retry = parser.parse_args(["retry", "--pr", "3", "--reason", "again"])
    assert retry.command == "retry" and retry.reason == "again"
    override = parser.parse_args(
        ["override", "--pr", "3", "--reason", "skip", "--apply"]
    )
    assert override.command == "override" and override.apply is True
