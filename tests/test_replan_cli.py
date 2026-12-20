from __future__ import annotations

import io
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestune.replan.apply import apply_replan
from orchestune.replan.cli import main
from tests.test_replan_apply import PARENT, TEMPLATE, FakeReplanForge, preview_token


@pytest.fixture
def replan_files(tmp_path: Path) -> tuple[Path, Path]:
    plan = tmp_path / "decomposition_plan.md"
    plan.write_text(
        """---
title: New plan
parent_issue_number: 693
parent_issue_source: adopted
subtasks:
  - id: task-a
    description: Prepare A
    footprint: [orchestune/a.py]
  - id: task-b
    description: Prepare B
    footprint: [orchestune/b.py]
    depends_on: [task-a]
---
""",
        encoding="utf-8",
    )
    template = tmp_path / "issue_template.md"
    template.write_text(TEMPLATE, encoding="utf-8")
    return plan, template


def test_preview_is_read_only_and_prints_token_and_target_issues(
    replan_files: tuple[Path, Path], capsys: pytest.CaptureFixture[str], monkeypatch
) -> None:
    plan, _ = replan_files
    forge = FakeReplanForge()

    monkeypatch.setattr("orchestune.replan.cli.GitHubForge", lambda: forge)
    assert main(["--plan", str(plan), "--parent-issue", str(PARENT)]) == 0

    output = capsys.readouterr().out
    assert "Preview token:" in output
    assert "create: task-a" in output
    assert "retire: old-a (#10)" in output
    assert forge.mutations == []


def test_unsafe_preview_returns_distinct_conflict_exit_code(
    replan_files: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch,
) -> None:
    plan, _ = replan_files
    forge = FakeReplanForge(old_status="status:in-progress")

    monkeypatch.setattr("orchestune.replan.cli.GitHubForge", lambda: forge)
    assert main(["--plan", str(plan), "--parent-issue", str(PARENT)]) == 6

    assert "manual-review: old-a (#10)" in capsys.readouterr().out
    assert forge.mutations == []


def test_apply_requires_current_confirmation_token_without_mutation(
    replan_files: tuple[Path, Path], capsys: pytest.CaptureFixture[str], monkeypatch
) -> None:
    plan, _ = replan_files
    forge = FakeReplanForge()

    monkeypatch.setattr("orchestune.replan.cli.GitHubForge", lambda: forge)
    assert main(["--plan", str(plan), "--parent-issue", str(PARENT), "--apply"]) == 3

    assert "--confirm-preview" in capsys.readouterr().err
    assert forge.mutations == []


def test_apply_unsafe_preview_returns_conflict_exit_code(
    replan_files: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch,
) -> None:
    plan, _ = replan_files
    forge = FakeReplanForge(old_status="status:in-progress")
    token = preview_token(forge, plan)

    monkeypatch.setattr("orchestune.replan.cli.GitHubForge", lambda: forge)
    assert (
        main(
            [
                "--plan",
                str(plan),
                "--parent-issue",
                str(PARENT),
                "--apply",
                "--confirm-preview",
                token,
            ]
        )
        == 6
    )

    assert "manual review" in capsys.readouterr().err
    assert forge.mutations == []


def test_apply_reports_partial_failure_with_distinct_exit_code(
    replan_files: tuple[Path, Path], capsys: pytest.CaptureFixture[str], monkeypatch
) -> None:
    plan, template = replan_files
    forge = FakeReplanForge()
    forge.fail_after = "create:100"
    token = preview_token(forge, plan)

    monkeypatch.setattr("orchestune.replan.cli.GitHubForge", lambda: forge)
    assert (
        main(
            [
                "--plan",
                str(plan),
                "--template",
                str(template),
                "--parent-issue",
                str(PARENT),
                "--apply",
                "--confirm-preview",
                token,
            ]
        )
        == 4
    )

    assert "did not complete" in capsys.readouterr().err


def test_apply_reports_noop_with_distinct_exit_code(
    replan_files: tuple[Path, Path], monkeypatch
) -> None:
    plan, template = replan_files
    forge = FakeReplanForge()
    apply_replan(plan, preview_token(forge, plan), forge=forge, template_path=template)
    token = preview_token(forge, plan)

    monkeypatch.setattr("orchestune.replan.cli.GitHubForge", lambda: forge)
    assert (
        main(
            [
                "--plan",
                str(plan),
                "--template",
                str(template),
                "--apply",
                "--confirm-preview",
                token,
            ]
        )
        == 5
    )


def test_invalid_plan_is_a_configuration_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan = tmp_path / "bad.md"
    plan.write_text("---\nsubtasks: []\n---\n", encoding="utf-8")

    assert main(["--plan", str(plan), "--parent-issue", str(PARENT)]) == 2
    assert "Error:" in capsys.readouterr().err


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


_PREVIEW_TEXT = (
    "Replan preview for parent Issue #693\n"
    "Plan revision: rev-1\n"
    "create: task-a — new\n"
    "retire: old-a (#10) — superseded\n"
    "Preview token: tok-1\n"
)


def _decision(action: str, subject: str, issue_number, reason: str):
    return SimpleNamespace(
        action=action, subject=subject, issue_number=issue_number, reason=reason
    )


def _stub_preview(monkeypatch: pytest.MonkeyPatch, decisions, token: str = "tok-1"):
    preview = SimpleNamespace(
        plan_revision="rev-1", decisions=tuple(decisions), preview_token=token
    )
    monkeypatch.setattr("orchestune.replan.cli.GitHubForge", lambda: None)
    monkeypatch.setattr(
        "orchestune.replan.cli.load_replan_plan",
        lambda path: SimpleNamespace(parent_issue_number=693),
    )
    monkeypatch.setattr(
        "orchestune.replan.cli.collect_replan_snapshot", lambda forge, parent: None
    )
    monkeypatch.setattr(
        "orchestune.replan.cli.build_replan_preview",
        lambda plan, snapshot: preview,
    )


_SAFE_DECISIONS = (
    _decision("create", "task-a", None, "new"),
    _decision("retire", "old-a", 10, "superseded"),
)


def test_plain_preview_stdout_is_unchanged(monkeypatch, capsys) -> None:
    _stub_preview(monkeypatch, _SAFE_DECISIONS)
    assert main(["--parent-issue", "693"]) == 0
    captured = capsys.readouterr()
    assert captured.out == _PREVIEW_TEXT
    assert captured.err == ""


def test_plain_unsafe_preview_reports_conflict_on_stderr(monkeypatch, capsys) -> None:
    _stub_preview(monkeypatch, [_decision("manual-review", "old-a", 10, "in use")])
    assert main(["--parent-issue", "693"]) == 6
    captured = capsys.readouterr()
    assert captured.out == (
        "Replan preview for parent Issue #693\n"
        "Plan revision: rev-1\n"
        "manual-review: old-a (#10) — in use\n"
        "Preview token: tok-1\n"
    )
    assert captured.err == "Error: preview contains conflicts requiring manual review\n"


def test_plain_apply_without_confirmation_keeps_preview_and_error(
    monkeypatch, capsys
) -> None:
    _stub_preview(monkeypatch, _SAFE_DECISIONS)
    assert main(["--parent-issue", "693", "--apply"]) == 3
    captured = capsys.readouterr()
    assert captured.out == _PREVIEW_TEXT
    assert captured.err == "Error: --apply requires --confirm-preview TOKEN\n"


def test_plain_apply_success_and_noop_messages_are_unchanged(
    monkeypatch, capsys
) -> None:
    _stub_preview(monkeypatch, _SAFE_DECISIONS)
    applied = SimpleNamespace(
        degraded=False,
        created_issue_numbers=(11,),
        reused_issue_numbers=(),
        retired_issue_numbers=(10,),
    )
    monkeypatch.setattr("orchestune.replan.cli.apply_replan", lambda *a, **k: applied)
    argv = ["--parent-issue", "693", "--apply", "--confirm-preview", "tok-1"]
    assert main(argv) == 0
    assert capsys.readouterr().out == (
        _PREVIEW_TEXT + "Applied replan: created=1, reused=0, retired=1\n"
    )

    noop = SimpleNamespace(
        degraded=False,
        created_issue_numbers=(),
        reused_issue_numbers=(),
        retired_issue_numbers=(),
    )
    monkeypatch.setattr("orchestune.replan.cli.apply_replan", lambda *a, **k: noop)
    assert main(argv) == 5
    assert capsys.readouterr().out == (
        _PREVIEW_TEXT + "No-op: this generation is already active.\n"
    )


def test_plain_apply_failure_and_config_error_stay_on_stderr(
    monkeypatch, capsys
) -> None:
    _stub_preview(monkeypatch, _SAFE_DECISIONS)

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("orchestune.replan.cli.apply_replan", boom)
    argv = ["--parent-issue", "693", "--apply", "--confirm-preview", "tok-1"]
    assert main(argv) == 4
    assert capsys.readouterr().err == (
        "Error: replan did not complete; run a new preview before retrying: boom\n"
    )

    def bad_plan(path):
        raise ValueError("bad plan")

    monkeypatch.setattr("orchestune.replan.cli.load_replan_plan", bad_plan)
    assert main(["--parent-issue", "693"]) == 2
    assert capsys.readouterr().err == "Error: bad plan\n"


def test_tty_preview_keeps_long_token_intact_on_narrow_width(monkeypatch) -> None:
    long_token = "tok-" + "0123456789abcdef" * 5
    _stub_preview(monkeypatch, _SAFE_DECISIONS, token=long_token)
    stream = _use_tty(monkeypatch, 30)
    assert main(["--parent-issue", "693"]) == 0
    assert stream.getvalue() == _PREVIEW_TEXT.replace("tok-1", long_token)


def test_cli_before_parent_renders_five_classifications_mappings_diffs_and_pending_decisions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from orchestune.models import PrRecord
    from orchestune.replan.impact_models import ClaimObservation
    from tests.test_replan_apply import StaticClaimReader, _setup_impact_case

    forge, plan_path, before_path, template = _setup_impact_case(tmp_path)
    # Put an open PR on retired #12 so it becomes needs_review while keep-a=keep, mod-b=modify, add-c=add
    # Also add another retired subtask ret-e (#13) so retire_candidate is simultaneously present (all 5 classifications!)
    from orchestune.dag.models import SubTask
    from orchestune.issue_parsing import (
        decomposition_plan_from_parent_body,
        embed_decomposition_plan_in_parent_body,
    )
    from orchestune.provisioning.rendering import (
        build_subtask_issue_body,
        subtask_issue_title,
    )

    ret_e = SubTask(
        id="ret-e",
        description="Old E",
        footprint=("orchestune/e.py",),
        symbols=("e.run",),
        depends_on=(),
        risk=False,
        risk_reasons=(),
        priority="low",
        overview="Overview E",
        acceptance_criteria=("E old",),
        proposed_changes=("Impl E",),
        verification_plan=("pytest e",),
        issue_number=13,
    )
    for body_holder in ("before", "after"):
        raw_text = (
            before_path.read_text(encoding="utf-8")
            if body_holder == "before"
            else str(forge.issues[PARENT]["body"])
        )
        manifest = decomposition_plan_from_parent_body(raw_text)
        assert manifest is not None
        manifest["subtasks"].append(
            {
                "id": "ret-e",
                "description": "Old E",
                "depends_on": [],
                "priority": "low",
                "risk": False,
                "execution_profile": None,
                "shared_contract": None,
                "writes_shared_contract": False,
                "issue_number": 13,
            }
        )
        updated = embed_decomposition_plan_in_parent_body(raw_text, manifest)
        if body_holder == "before":
            before_path.write_text(updated, encoding="utf-8")
        else:
            forge.issues[PARENT]["body"] = updated
    forge.issues[13] = {
        "title": subtask_issue_title(ret_e),
        "body": build_subtask_issue_body(
            ret_e, template.read_text(encoding="utf-8"), tmp_path, PARENT
        ),
        "labels": ["status:queued"],
        "state": "OPEN",
    }
    forge.parents[13] = PARENT
    forge.prs.append(
        PrRecord(
            number=77,
            state="open",
            head_ref="task/issue-12",
            head_sha="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            closes_issue_numbers=(12,),
            changed_files=("orchestune/ret-d.py",),
        )
    )

    import orchestune.replan.apply as replan_apply
    import orchestune.replan.cli as replan_cli

    reader = StaticClaimReader(
        (ClaimObservation(12, "run_state", "claim-12", "worker-d", "completed", None),)
    )
    monkeypatch.setattr(replan_cli, "GitHubForge", lambda: forge)
    monkeypatch.setattr(replan_apply, "build_repo_claim_reader", lambda *a, **k: reader)

    code = main(
        [
            "--plan",
            str(plan_path),
            "--before-parent",
            str(before_path),
            "--template",
            str(template),
            "--parent-issue",
            str(PARENT),
        ]
    )
    assert code == 6
    out = capsys.readouterr().out
    for classification in ("keep", "modify", "add", "retire_candidate", "needs_review"):
        assert classification in out
    assert "keep-a (#10)" in out
    assert "mod-b (#11)" in out
    assert "ret-d (#12)" in out and "#77" in out
    assert "ret-e (#13)" in out
    assert "keep-a->add-c" in out and "mod-b->add-c" in out
    assert "- CSV import works" in out
    assert "B updated for CSV" in out
    assert "Revalidation" in out
    assert "Preview token:" in out
    assert forge.mutations == []


def test_cli_before_parent_exit_codes_drift_and_audit_recovery(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import orchestune.replan.apply as replan_apply
    import orchestune.replan.cli as replan_cli
    from tests.test_replan_apply import StaticClaimReader, _setup_impact_case

    forge, plan_path, before_path, template = _setup_impact_case(tmp_path)
    reader = StaticClaimReader()
    monkeypatch.setattr(replan_cli, "GitHubForge", lambda: forge)
    monkeypatch.setattr(replan_apply, "build_repo_claim_reader", lambda *a, **k: reader)

    # Invalid --before-parent path -> EXIT_CONFIG (2), never falls back to legacy
    assert (
        main(
            [
                "--plan",
                str(plan_path),
                "--before-parent",
                str(tmp_path / "does-not-exist.md"),
                "--template",
                str(template),
            ]
        )
        == 2
    )
    capsys.readouterr()

    # Clean impact preview -> EXIT_SUCCESS (0)
    base_argv = [
        "--plan",
        str(plan_path),
        "--before-parent",
        str(before_path),
        "--template",
        str(template),
    ]
    assert main(base_argv) == 0
    out = capsys.readouterr().out
    token = next(
        line.split("Preview token: ", 1)[1].strip()
        for line in out.splitlines()
        if line.startswith("Preview token: ")
    )

    # Missing --confirm-preview -> EXIT_CONFIRMATION (3)
    assert main([*base_argv, "--apply"]) == 3
    capsys.readouterr()

    # Drift before apply -> EXIT_CONFIRMATION (3) with zero writes
    original_body = str(forge.issues[PARENT]["body"])
    forge.issues[PARENT]["body"] = original_body.replace(
        "- CSV import works", "- Drifted requirement"
    )
    assert main([*base_argv, "--apply", "--confirm-preview", token]) == 3
    assert forge.mutations == []
    forge.issues[PARENT]["body"] = original_body
    capsys.readouterr()

    # Crash right after parent-body -> EXIT_PARTIAL (4), then re-preview + apply recovers audit -> EXIT_NOOP (5)
    forge.fail_after = "parent-body"
    assert main([*base_argv, "--apply", "--confirm-preview", token]) == 4
    capsys.readouterr()

    assert main(base_argv) == 0
    retry_token = next(
        line.split("Preview token: ", 1)[1].strip()
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("Preview token: ")
    )
    assert main([*base_argv, "--apply", "--confirm-preview", retry_token]) == 5
    assert len(forge.comments[PARENT]) == 1


def test_impact_apply_rejects_oversized_parent_with_recovery_block_before_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import orchestune.replan.apply as replan_apply
    import orchestune.replan.cli as replan_cli
    from orchestune.provisioning.plan import GITHUB_ISSUE_BODY_LIMIT
    from tests.test_replan_apply import (
        StaticClaimReader,
        _impact_token,
        _setup_impact_case,
    )

    forge, plan_path, before_path, template = _setup_impact_case(tmp_path)
    reader = StaticClaimReader()
    base_body = str(forge.issues[PARENT]["body"])
    forge.issues[PARENT]["body"] = (
        base_body
        + "\n## Notes\n"
        + ("y" * (GITHUB_ISSUE_BODY_LIMIT - len(base_body) - 300))
    )
    token = _impact_token(forge, plan_path, before_path, template, reader)
    with pytest.raises(ValueError, match="over GitHub's 65536 character limit"):
        apply_replan(
            plan_path,
            token,
            forge=forge,
            template_path=template,
            repo_root=tmp_path,
            before_parent_path=before_path,
            claim_reader=reader,
        )
    monkeypatch.setattr(replan_cli, "GitHubForge", lambda: forge)
    monkeypatch.setattr(replan_apply, "build_repo_claim_reader", lambda *a, **k: reader)
    assert (
        main(
            [
                "--plan",
                str(plan_path),
                "--before-parent",
                str(before_path),
                "--template",
                str(template),
                "--apply",
                "--confirm-preview",
                token,
            ]
        )
        == 3
    )
    assert forge.mutations == []


@pytest.mark.parametrize(
    "mid_drift", ["retire_claim", "retire_pr", "retire_label", "parent_req"]
)
def test_impact_apply_aborts_on_mid_flight_drift(
    tmp_path: Path, mid_drift: str
) -> None:
    from orchestune.models import IssueRecord, PrRecord
    from orchestune.replan.impact_models import ClaimObservation
    from tests.test_replan_apply import _impact_token, _setup_impact_case

    forge, plan_path, before_path, template = _setup_impact_case(tmp_path)

    class DynamicClaimReader:
        def read_claims(
            self, issue_numbers: tuple[int, ...]
        ) -> tuple[ClaimObservation, ...]:
            if mid_drift == "retire_claim" and forge.mutations and 11 in issue_numbers:
                return (ClaimObservation(11, "lease", "c-11", "w-1", "leased", 1),)
            return ()

    orig_get_issue = forge.get_issue

    def drifting_get_issue(issue_number: int | str) -> IssueRecord | None:
        num = int(issue_number)
        if mid_drift == "retire_label" and num == 11 and forge.mutations:
            forge.issues[11]["labels"] = ["status:in-progress"]
        if mid_drift == "retire_pr" and num == 11 and forge.mutations and not forge.prs:
            forge.prs.append(
                PrRecord(
                    88,
                    "task/issue-11",
                    ("orchestune/mod-b.py",),
                    state="open",
                    head_sha="3" * 40,
                    closes_issue_numbers=(11,),
                )
            )
        if (
            mid_drift == "parent_req"
            and num == PARENT
            and any(m.startswith("close:") for m in forge.mutations)
        ):
            forge.issues[PARENT]["body"] = str(forge.issues[PARENT]["body"]).replace(
                "- CSV import works", "- Mid-flight external requirement"
            )
        return orig_get_issue(issue_number)

    forge.get_issue = drifting_get_issue  # type: ignore[method-assign]
    reader = DynamicClaimReader()
    token = _impact_token(forge, plan_path, before_path, template, reader)
    with pytest.raises(RuntimeError, match="new preview"):
        apply_replan(
            plan_path,
            token,
            forge=forge,
            template_path=template,
            repo_root=tmp_path,
            before_parent_path=before_path,
            claim_reader=reader,
        )
    assert (
        "parent-body" not in forge.mutations
        and f"comment:audit:{PARENT}" not in forge.mutations
    )


def test_impact_retry_idempotency_and_audit_only_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typing import Any

    import orchestune.replan.apply as replan_apply
    import orchestune.replan.cli as replan_cli
    from tests.test_replan_apply import (
        StaticClaimReader,
        _impact_token,
        _setup_impact_case,
    )

    forge, plan_path, before_path, template = _setup_impact_case(tmp_path)
    reader = StaticClaimReader()
    monkeypatch.setattr(replan_cli, "GitHubForge", lambda: forge)
    monkeypatch.setattr(replan_apply, "build_repo_claim_reader", lambda *a, **k: reader)
    kw: dict[str, Any] = {
        "forge": forge,
        "template_path": template,
        "repo_root": tmp_path,
        "before_parent_path": before_path,
        "claim_reader": reader,
    }
    for crash_op in ("create:100", "close:11", "detach:11"):
        tok = _impact_token(forge, plan_path, before_path, template, reader)
        forge.fail_after = crash_op
        with pytest.raises(RuntimeError, match="simulated crash"):
            apply_replan(plan_path, tok, **kw)
        with pytest.raises(ValueError, match="preview token"):
            apply_replan(plan_path, tok, **kw)
        # Re-preview via CLI must succeed (exit 0) for verified retirement recovery
        assert (
            main(
                [
                    "--plan",
                    str(plan_path),
                    "--before-parent",
                    str(before_path),
                    "--template",
                    str(template),
                ]
            )
            == 0
        )

    tok2 = _impact_token(forge, plan_path, before_path, template, reader)
    forge.fail_after = "parent-body"
    with pytest.raises(RuntimeError, match="simulated crash"):
        apply_replan(plan_path, tok2, **kw)
    assert PARENT not in forge.comments
    with pytest.raises(ValueError, match="preview token"):
        apply_replan(plan_path, tok2, **kw)

    tok3 = _impact_token(forge, plan_path, before_path, template, reader)
    forge.mutations.clear()
    recovered = apply_replan(plan_path, tok3, **kw)
    assert (recovered.created_issue_numbers, recovered.reused_issue_numbers) == (
        (),
        (10, 100, 101),
    )
    assert forge.mutations == [f"comment:audit:{PARENT}"]
    assert "### Impact traceability" in forge.comments[PARENT][0]

    forge.mutations.clear()
    apply_replan(
        plan_path, _impact_token(forge, plan_path, before_path, template, reader), **kw
    )
    assert forge.mutations == []

    forge.comments.pop(PARENT)
    body_without_recovery = str(forge.issues[PARENT]["body"]).split("```\n\n", 1)[1]
    forge.issues[PARENT]["body"] = body_without_recovery
    tok_broken = _impact_token(forge, plan_path, before_path, template, reader)
    with pytest.raises(ValueError, match="cannot be applied automatically"):
        apply_replan(plan_path, tok_broken, **kw)
    assert forge.mutations == []


def _init_observer_and_peer_repos(tmp_path: Path) -> tuple[Path, Path]:
    import subprocess

    from orchestune.infra.git_cli import get_clean_git_env

    env = get_clean_git_env()
    origin, observer, peer = (
        tmp_path / "origin.git",
        tmp_path / "observer",
        tmp_path / "peer",
    )
    for cmd in (
        ["git", "init", "--bare", str(origin)],
        ["git", "init", "-b", "main", str(observer)],
        ["git", "-C", str(observer), "config", "user.name", "Test"],
        ["git", "-C", str(observer), "config", "user.email", "test@example.com"],
        ["git", "-C", str(observer), "remote", "add", "origin", str(origin)],
    ):
        subprocess.run(cmd, env=env, check=True, capture_output=True, text=True)
    (observer / "README.md").write_text("hi\n", encoding="utf-8")
    for args in (
        ["add", "README.md"],
        ["commit", "-m", "init"],
        ["push", "-u", "origin", "main"],
    ):
        subprocess.run(
            ["git", "-C", str(observer), *args],
            env=env,
            check=True,
            capture_output=True,
        )
    subprocess.run(
        ["git", "clone", str(origin), str(peer)],
        env=env,
        check=True,
        capture_output=True,
    )
    return observer, peer


@pytest.mark.integration
def test_repo_claim_reader_observes_run_state_and_remote_lease_without_fetch(
    tmp_path: Path,
) -> None:
    import json
    import subprocess

    from orchestune.claim.lease_contracts import RemoteLeaseRecord
    from orchestune.claim.remote_lease import acquire_remote_lease, renew_remote_lease
    from orchestune.claim.workspace import resolve_claim_workspace
    from orchestune.infra.git_cli import find_missing_local_commits, get_clean_git_env
    from orchestune.replan.apply import RepoClaimReader
    from orchestune.worktree_ops.claim_marker import (
        claim_marker_path,
        remove_claim_marker,
        write_claim_marker,
    )

    observer, peer = _init_observer_and_peer_repos(tmp_path)
    ws = resolve_claim_workspace(observer)
    wt_dir = observer / "worktrees" / "task-10"
    subprocess.run(
        [
            "git",
            "-C",
            str(observer),
            "worktree",
            "add",
            "-b",
            "task/issue-10",
            str(wt_dir),
        ],
        env=get_clean_git_env(),
        check=True,
        capture_output=True,
    )
    write_claim_marker(
        wt_dir,
        claim_id="claim-local-10",
        branch="task/issue-10",
        base_sha="0" * 40,
        branch_created=True,
    )
    ws.run_state_path.parent.mkdir(parents=True, exist_ok=True)
    ws.run_state_path.write_text(
        json.dumps(
            {
                "active_worktrees": {
                    "10": {
                        "issue_number": 10,
                        "subtask_id": "keep-a",
                        "branch": "task/issue-10",
                        "worktree_path": str(wt_dir),
                        "declared_footprint": ["orchestune/a.py"],
                        "owner_kind": "interactive",
                        "claim_id": "claim-local-10",
                        "claim_stage": "completed",
                        "reservation_kind": "footprint",
                        "repository_id": ws.repository_identity,
                        "base_ref": "main",
                        "base_sha": "0" * 40,
                        "claimed_at": 1.0,
                        "owner_token_digest": "d" * 64,
                        "pid": None,
                        "started_at": 1.0,
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    acq = acquire_remote_lease(
        peer,
        RemoteLeaseRecord(
            1,
            11,
            PARENT,
            "interactive",
            "claim-r11",
            "peer",
            ("a.py",),
            None,
            "2026-12-20T00:00:00Z",
            "2026-12-20T04:00:00Z",
        ),
    )
    assert acq.commit_sha is not None
    # Peer also reads its own locally-present lease commit cleanly
    assert RepoClaimReader(peer).read_claims((11,))[0].claim_id == "claim-r11"

    reader = RepoClaimReader(observer)
    obs1 = reader.read_claims((10, 11, 12))
    assert {c.issue_number for c in obs1} == {10, 11}
    assert find_missing_local_commits(observer, [acq.commit_sha]) == {acq.commit_sha}

    ren = renew_remote_lease(
        peer,
        issue_number=11,
        claim_id="claim-r11",
        updated_record=RemoteLeaseRecord(
            1,
            11,
            PARENT,
            "interactive",
            "claim-r11",
            "peer",
            ("a.py",),
            None,
            "2026-12-20T01:00:00Z",
            "2026-12-20T05:00:00Z",
        ),
    )
    assert ren.commit_sha is not None and reader.read_claims((10, 11, 12)) != obs1
    assert find_missing_local_commits(observer, [ren.commit_sha]) == {ren.commit_sha}

    remove_claim_marker(wt_dir)
    with pytest.raises(ValueError, match="owner|marker"):
        reader.read_claims((10,))
    assert not claim_marker_path(wt_dir).exists()


def test_impact_apply_all_keep_checks_parent_manifest_and_unexplained_diff(
    tmp_path: Path,
) -> None:
    from orchestune.issue_parsing import decomposition_plan_from_parent_body
    from tests.test_replan_apply import (
        StaticClaimReader,
        _impact_token,
        _setup_impact_case,
    )

    forge, plan_path, before_path, template = _setup_impact_case(
        tmp_path, modify_b=False, include_add_c=False, retire_d=False
    )
    reader = StaticClaimReader()
    blocked_tok = _impact_token(forge, plan_path, before_path, template, reader)
    with pytest.raises(ValueError, match="unexplained_parent_requirement_diff"):
        apply_replan(
            plan_path,
            blocked_tok,
            forge=forge,
            template_path=template,
            repo_root=tmp_path,
            before_parent_path=before_path,
            claim_reader=reader,
        )
    assert forge.mutations == []

    forge2, plan2, before2, tpl2 = _setup_impact_case(
        tmp_path / "title_only",
        parent_after_reqs=("- Excel import works",),
        modify_b=False,
        include_add_c=False,
        retire_d=False,
        new_title="Renamed title only",
    )
    res = apply_replan(
        plan2,
        _impact_token(forge2, plan2, before2, tpl2, reader),
        forge=forge2,
        template_path=tpl2,
        repo_root=plan2.parent,
        before_parent_path=before2,
        claim_reader=reader,
    )
    assert (
        res.created_issue_numbers,
        res.reused_issue_numbers,
        res.retired_issue_numbers,
    ) == ((), (10, 11, 12), ())
    switched = decomposition_plan_from_parent_body(str(forge2.issues[PARENT]["body"]))
    assert switched is not None and switched["title"] == "Renamed title only"
