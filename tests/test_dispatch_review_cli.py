"""`orchestune review status|retry|override` (#1436)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from orchestune.dispatch import review_cli
from orchestune.models import PrRecord
from orchestune.review.semantic_gate import (
    SemanticOperationKind,
    SemanticOperationStatus,
    SemanticReviewPhase,
    parse_semantic_review_override_marker,
    parse_semantic_review_retry_marker,
)
from tests.dispatch.test_postcycle_semantic_review import (
    ATTEMPT,
    FIXED,
    HEAD,
    IDENTITY,
    PARENT,
    PR,
    World,
)

ALICE = "alice"


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def _forge(world: World) -> MagicMock:
    forge = cast(MagicMock, world.config.resolved_forge)
    forge.get_pull_request.side_effect = lambda n: PrRecord(
        number=int(n),
        head_ref=IDENTITY.temp_branch if int(n) == PR else "feature/other",
        changed_files=(),
        base_ref=f"parent/issue-{PARENT}",
        is_cross_repository=False,
        head_sha=world.pr_head,
    )
    forge.get_authenticated_user.return_value = ALICE
    return forge


def _run(
    world: World, *argv: str, capsys: pytest.CaptureFixture[str]
) -> tuple[int, str, str]:
    code = review_cli.main(
        list(argv),
        forge=_forge(world),
        config=world.config,
        now=world.clock,
        repository_root=Path("."),
    )
    out = capsys.readouterr()
    return code, out.out, out.err


def _stopped(world: World) -> World:
    """An attempt that stopped because the reviewer never answered."""
    world.seed()
    world.cycle()
    world.cycle(minutes=11)
    assert world.state.escalation_reason == "review_not_acknowledged"
    return world


def _markers(world: World, parse: Any) -> list[Any]:
    found = []
    for comment in world.comments[PR]:
        try:
            parsed = parse(comment["body"])
        except ValueError:
            continue
        if parsed is not None:
            found.append(parsed)
    return found


class TestStatus:
    def test_reports_the_facts_without_writing(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _stopped(world)
        written = {n: len(c) for n, c in world.comments.items()}
        code, out, _ = _run(world, "status", "--pr", str(PR), capsys=capsys)
        assert code == 0
        for expected in (
            f"#{PARENT}",
            f"#{PR}",
            ATTEMPT,
            HEAD,
            "escalated",
            "codex",
            "auto",
            "claude-cli",
            "review_not_acknowledged",
            "reviewer activity: no",
            f"orchestune review retry --pr {PR}",
        ):
            assert expected in out
        assert {n: len(c) for n, c in world.comments.items()} == written

    def test_json_is_machine_readable(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _stopped(world)
        code, out, _ = _run(world, "status", "--pr", str(PR), "--json", capsys=capsys)
        data = json.loads(out)
        assert code == 0
        assert data["attempt_id"] == ATTEMPT and data["reviewer"] == "codex"
        assert data["acknowledged"] is False and data["requests_on_record"] == 1

    def test_explicit_provider_is_named_as_such(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        world = _stopped(World(tmp_path, semantic_review_provider="claude"))
        _, out, _ = _run(world, "status", "--pr", str(PR), capsys=capsys)
        assert "explicit" in out and "claude" in out

    def test_rejects_a_pr_that_is_not_an_integration_attempt(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _stopped(world)
        code, _, err = _run(world, "status", "--pr", "77", capsys=capsys)
        assert code == 1 and "integration" in err


class TestRetryAndOverride:
    def test_retry_previews_by_default(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _stopped(world)
        before = len(world.comments[PR])
        code, out, _ = _run(
            world, "retry", "--pr", str(PR), "--reason", "app fixed", capsys=capsys
        )
        assert code == 0 and "--apply" in out and "semantic-review-retry" in out
        assert len(world.comments[PR]) == before

    def test_retry_apply_posts_one_marker_and_the_gate_resumes(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _stopped(world)
        args = ("retry", "--pr", str(PR), "--reason", "app fixed", "--apply")
        code, _, _ = _run(world, *args, capsys=capsys)
        assert code == 0
        requests = _markers(world, parse_semantic_review_retry_marker)
        assert len(requests) == 1
        assert (requests[0].attempt_id, requests[0].head_sha) == (ATTEMPT, HEAD)
        assert requests[0].kind == "retry" and requests[0].actor == ALICE
        world.post(PR, world.comments[PR].pop()["body"], ALICE)  # as a person
        report = world.cycle()
        assert report["next_phase"] == "review_pending"
        assert len(world.triggers()) == 2

    def test_applying_twice_posts_once(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _stopped(world)
        args = ("retry", "--pr", str(PR), "--reason", "app fixed", "--apply")
        assert _run(world, *args, capsys=capsys)[0] == 0
        code, out, _ = _run(world, *args, capsys=capsys)
        assert code == 0 and "already posted" in out
        assert len(_markers(world, parse_semantic_review_retry_marker)) == 1

    def test_retry_apply_deduplicates_legacy_html_only_marker_but_ignores_quotes(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _stopped(world)
        args = ("retry", "--pr", str(PR), "--reason", "app fixed", "--apply")
        assert _run(world, *args, capsys=capsys)[0] == 0
        posted_body = world.comments[PR].pop()["body"]
        lines = posted_body.splitlines()
        assert len(lines) == 2 and not lines[0].startswith("<!--")
        html_only = lines[1]

        # Quoted legacy marker must not block posting.
        world.post(PR, f"> {html_only}", ALICE)
        assert _run(world, *args, capsys=capsys)[0] == 0
        assert len(_markers(world, parse_semantic_review_retry_marker)) == 1

        # Replace posted comment with legacy HTML-only marker; re-applying must deduplicate.
        world.comments[PR].pop()
        world.post(PR, html_only, ALICE)
        code, out, _ = _run(world, *args, capsys=capsys)
        assert code == 0 and "already posted" in out
        assert len(_markers(world, parse_semantic_review_retry_marker)) == 1

    def test_override_apply_posts_the_bound_marker_and_the_gate_skips(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _stopped(world)
        args = ("override", "--pr", str(PR), "--reason", "owner reviewed")
        assert _run(world, *args, capsys=capsys)[0] == 0
        assert _markers(world, parse_semantic_review_override_marker) == []
        assert _run(world, *args, "--apply", capsys=capsys)[0] == 0
        [override] = _markers(world, parse_semantic_review_override_marker)
        assert (override.attempt_id, override.head_sha) == (ATTEMPT, HEAD)
        assert override.reason == "owner reviewed"
        world.post(PR, world.comments[PR].pop()["body"], ALICE)
        assert world.cycle()["next_phase"] == "skipped_by_human"

    @pytest.mark.parametrize("command", ["retry", "override"])
    @pytest.mark.parametrize("reason", ["", "   "])
    def test_empty_reason_is_refused(
        self,
        world: World,
        capsys: pytest.CaptureFixture[str],
        command: str,
        reason: str,
    ) -> None:
        _stopped(world)
        code, _, err = _run(
            world,
            command,
            "--pr",
            str(PR),
            "--reason",
            reason,
            "--apply",
            capsys=capsys,
        )
        assert code == 1 and "reason" in err
        assert len(_markers(world, parse_semantic_review_retry_marker)) == 0

    @pytest.mark.parametrize("actor", ["bob", "orchestune[bot]"])
    def test_actor_without_write_access_or_a_bot_is_refused(
        self, world: World, capsys: pytest.CaptureFixture[str], actor: str
    ) -> None:
        _stopped(world)
        before = len(world.comments[PR])
        forge = _forge(world)
        forge.get_authenticated_user.return_value = actor
        code = review_cli.main(
            ["override", "--pr", str(PR), "--reason", "x", "--apply"],
            forge=forge,
            config=world.config,
            now=world.clock,
            repository_root=Path("."),
        )
        assert code == 1 and "write access" in capsys.readouterr().err
        assert len(world.comments[PR]) == before

    def test_retry_needs_an_escalated_attempt(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        world.seed()
        world.cycle()
        code, _, err = _run(
            world, "retry", "--pr", str(PR), "--reason", "x", "--apply", capsys=capsys
        )
        assert code == 1 and "escalated" in err

    def test_invalidated_attempt_is_refused(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _stopped(world)
        world.refs[f"parent/issue-{PARENT}"] = "e" * 40  # the base moved on
        world.cycle()
        assert world.state.phase.value == "invalidated"
        for command in ("retry", "override"):
            code, _, err = _run(
                world,
                command,
                "--pr",
                str(PR),
                "--reason",
                "x",
                "--apply",
                capsys=capsys,
            )
            assert code == 1 and "invalidated" in err

    def test_state_that_cannot_be_read_is_refused(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _stopped(world)
        world.comments[PR].clear()
        code, _, err = _run(
            world, "retry", "--pr", str(PR), "--reason", "x", "--apply", capsys=capsys
        )
        assert code == 1 and "state" in err

    def test_head_that_moved_is_refused(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _stopped(world)
        world.pr_head = FIXED
        code, _, err = _run(
            world,
            "override",
            "--pr",
            str(PR),
            "--reason",
            "x",
            "--apply",
            capsys=capsys,
        )
        assert code == 1 and "head" in err
        assert _markers(world, parse_semantic_review_override_marker) == []

    def test_two_active_attempts_are_ambiguous(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _stopped(world)
        forge = _forge(world)
        record = forge.list_open_prs.side_effect()[0]
        other = PrRecord(
            number=PR + 1,
            head_ref=IDENTITY.temp_branch,
            changed_files=(),
            base_ref=record.base_ref,
            is_cross_repository=False,
            head_sha=record.head_sha,
        )
        forge.list_open_prs.side_effect = lambda *a, **k: [record, other]
        world.comments[PR + 1] = [dict(c) for c in world.comments[PR]]
        code, _, err = _run(
            world, "retry", "--pr", str(PR), "--reason", "x", "--apply", capsys=capsys
        )
        assert code == 1 and "multiple" in err

    def test_apply_revalidates_right_before_posting(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _stopped(world)
        forge = _forge(world)
        calls = {"n": 0}

        def permission(user: str) -> str:
            calls["n"] += 1
            if calls["n"] > 1:  # the head moves after the first validation
                world.pr_head = FIXED
            return "write"

        forge.get_actor_permission.side_effect = permission
        before = len(world.comments[PR])
        code = review_cli.main(
            ["override", "--pr", str(PR), "--reason", "x", "--apply"],
            forge=forge,
            config=world.config,
            now=world.clock,
            repository_root=Path("."),
        )
        assert code == 1 and "head" in capsys.readouterr().err
        assert len(world.comments[PR]) == before


def test_root_cli_lists_and_routes_the_review_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from orchestune import cli

    seen: list[list[str]] = []

    def fake_main(argv: list[str] | None = None, **_: object) -> int:
        seen.append(sys.argv[1:])
        return 0

    monkeypatch.setattr(review_cli, "main", fake_main)
    monkeypatch.setattr("sys.argv", ["orchestune", "review", "status", "--pr", "3"])
    with pytest.raises(SystemExit) as stop:
        cli.main()
    assert stop.value.code == 0 and seen == [["status", "--pr", "3"]]
    monkeypatch.setattr("sys.argv", ["orchestune"])
    with pytest.raises(SystemExit):
        cli.main()
    assert "review" in capsys.readouterr().out


def _unsettled_invalidation(
    world: World,
    *,
    operation_id: str | None = f"{ATTEMPT[:12]}-g0-r1-fix-0",
    operation_kind: SemanticOperationKind | None = SemanticOperationKind.FIX,
    operation_status: SemanticOperationStatus | None = SemanticOperationStatus.RUNNING,
    fix_input_sha: str | None = HEAD,
    moved_head: str | None = None,
) -> World:
    world.seed(
        phase=SemanticReviewPhase.ESCALATED,
        escalated_from=SemanticReviewPhase.FIX_IN_PROGRESS,
        escalation_reason="invalidation_unconfirmed",
        round=1,
        operation_id=operation_id,
        operation_kind=operation_kind,
        operation_status=operation_status,
        fix_input_sha=fix_input_sha,
    )
    if moved_head is not None:
        world.pr_head = moved_head
    return world


class TestInvalidationUnconfirmedStatus:
    def test_text_and_json_report_recovery_guidance_without_resume_commands(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        op_id = f"{ATTEMPT[:12]}-g0-r1-fix-0"
        _unsettled_invalidation(world, operation_id=op_id)
        written = {n: len(c) for n, c in world.comments.items()}

        code, out, _ = _run(world, "status", "--pr", str(PR), capsys=capsys)
        assert code == 0
        for expected in (
            op_id,
            HEAD,
            f"integration/semantic-fix/{op_id}",
            "orchestune:semantic-fix-result:v1",
            "Confirm the previous fix process",
            "failed",
            "completed",
        ):
            assert expected in out
        assert "resume: orchestune review retry" not in out
        assert "resume: orchestune review override" not in out

        jcode, jout, _ = _run(world, "status", "--pr", str(PR), "--json", capsys=capsys)
        assert jcode == 0
        data = json.loads(jout)
        assert data["operation_id"] == op_id
        assert data["operation_status"] == "running"
        assert data["operation_kind"] == "fix"
        assert data["fix_input_sha"] == HEAD
        assert data["fix_output_branch"] == f"integration/semantic-fix/{op_id}"
        assert data["recovery_guidance"]
        # Read-only across multiple invocations
        assert {n: len(c) for n, c in world.comments.items()} == written
        assert world.deleted == []
        assert world.cleaned_worktrees == []

    def test_status_works_when_pr_head_moved(
        self, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        op_id = f"{ATTEMPT[:12]}-g0-r1-fix-0"
        _unsettled_invalidation(world, operation_id=op_id, moved_head=FIXED)
        code, out, _ = _run(world, "status", "--pr", str(PR), capsys=capsys)
        assert code == 0
        assert f"integration/semantic-fix/{op_id}" in out
        assert HEAD in out

    @pytest.mark.parametrize(
        ("op_id", "input_sha"),
        [
            (None, HEAD),
            ("bad/../branch", HEAD),
            (f"{ATTEMPT[:12]}-g0-r1-fix-0", "not-a-sha"),
        ],
    )
    def test_incomplete_operation_info_avoids_guessing_branch_or_sha(
        self,
        world: World,
        capsys: pytest.CaptureFixture[str],
        op_id: str | None,
        input_sha: str | None,
    ) -> None:
        _unsettled_invalidation(world, operation_id=op_id, fix_input_sha=input_sha)
        code, out, _ = _run(world, "status", "--pr", str(PR), capsys=capsys)
        assert code == 0
        assert "operation details are incomplete" in out
        assert "integration/semantic-fix/" not in out
        assert "resume: orchestune review retry" not in out


@pytest.mark.parametrize("moves_again", [False, True])
def test_override_rereads_stale_marker_only_for_same_head(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    moves_again: bool,
) -> None:
    from dataclasses import replace

    _stopped(world)
    current = review_cli._attempt(_forge(world), PARENT, PR)
    stale = replace(
        current,
        state=None,
        head_sha=FIXED if moves_again else HEAD,
        state_error=review_cli._HEAD_MOVED,
    )
    read = MagicMock(side_effect=[stale, current, current])
    monkeypatch.setattr(review_cli, "_attempt", read)
    code, _, _ = _run(
        world,
        "override",
        "--pr",
        str(PR),
        "--reason",
        "verified",
        "--apply",
        capsys=capsys,
    )
    assert code == int(moves_again)
    assert read.call_count == (2 if moves_again else 3)
    assert len(_markers(world, parse_semantic_review_override_marker)) == int(
        not moves_again
    )
