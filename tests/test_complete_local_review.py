"""Local CLI and subagent review evidence on orchestune agent complete."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest
import yaml

from orchestune.complete import cli as complete_cli
from orchestune.complete import review_evidence as review_evidence_module
from orchestune.complete.contracts import (
    CompleteFailureReason,
    CompleteRequest,
    CompletionEvidence,
)
from orchestune.complete.journal import CompletionJournalError
from orchestune.complete.posting import (
    post_local_review_audit_comment,
    render_local_review_audit_comment,
)
from orchestune.complete.review_evidence import (
    ReviewEvidenceForge,
    verify_review_evidence,
)
from orchestune.infra.git_cli import GitResult
from orchestune.integrator.review_gate import (
    ChildReviewGateInput,
    decide_child_review_gate,
)
from orchestune.outcome_record import (
    OutcomeLookupResult,
    OutcomeLookupState,
    OutcomeRecord,
    parse_from_comments,
)
from orchestune.review.local_evidence import (
    LocalReviewEvidence,
    LocalReviewFinding,
    build_local_review_evidence,
    compute_diff_digest,
)

HEAD = "a" * 40
OTHER = "b" * 40
BASE = "c" * 40
DIFF = "diff --git a/f b/f\n"
SLUG = "Saltmu/orchestune"
STARTED = "2026-11-29T00:00:00Z"
COMPLETED = "2026-11-29T00:01:00Z"


class _Forge:
    def __init__(self) -> None:
        self.issues: dict[int, SimpleNamespace] = {}
        self.comments: list[dict[str, Any]] = []
        self.created: list[str] = []
        self.slug = SLUG
        self.slug_error = False

    def get_repository_slug(self) -> str:
        if self.slug_error:
            raise OSError("gh unavailable")
        return self.slug

    def get_issue_reference(self, number: int) -> SimpleNamespace | None:
        return self.issues.get(number)

    def list_all_issue_comments(self, issue_number: int | str) -> list[dict[str, Any]]:
        return list(self.comments)

    def list_pull_request_reviews(self, pr_number: int | str) -> list[dict[str, Any]]:
        return []

    def list_pull_request_review_comments(
        self, pr_number: int | str
    ) -> list[dict[str, Any]]:
        return []

    def create_issue_comment(
        self, issue_number: int | str, body: str
    ) -> dict[str, Any]:
        self.created.append(body)
        comment = {
            "id": len(self.comments) + 1,
            "html_url": "https://example/c",
            "body": body,
        }
        self.comments.append(comment)
        return comment


def _forge() -> ReviewEvidenceForge:
    return cast(ReviewEvidenceForge, _Forge())


def _evidence(
    *,
    backend: str = "local-cli",
    reviewer: str = "codex",
    head: str = HEAD,
    pr_number: int = 42,
    round_num: int = 1,
    diff: str = DIFF,
    findings: list[LocalReviewFinding] | None = None,
) -> LocalReviewEvidence:
    if findings is None:
        findings = [
            LocalReviewFinding(
                source="local_finding:1",
                location="orchestune/complete/review_evidence.py:1",
                body="No required findings.",
            )
        ]
    return build_local_review_evidence(
        {
            "backend": backend,
            "reviewer": reviewer,
            "reviewer_meta": {"model": "test"},
            "repository": SLUG,
            "pr_number": pr_number,
            "round": round_num,
            "base_sha": BASE,
            "reviewed_head_sha": head,
            "diff_digest": compute_diff_digest(diff),
            "findings": findings,
            "started_at": STARTED,
            "completed_at": COMPLETED,
        }
    )


def _reply(
    source: str,
    *,
    round_num: int = 1,
    judgment: str = "already_addressed",
    status: str = "resolved",
    evidence: str = "current source",
) -> str:
    rows = [
        {
            "source": source,
            "location": "summary",
            "judgment": judgment,
            "status": status,
            "basis": "judgment basis",
            "evidence": evidence,
        }
    ]
    return (
        "```orchestune-review-judgments\n"
        + yaml.safe_dump({"round": round_num, "findings": rows})
        + "```\n"
    )


def _request(
    tmp_path: Path,
    evidence: LocalReviewEvidence,
    reply: str,
    reviewer: str = "codex",
) -> CompleteRequest:
    evidence_path = tmp_path / "evidence.json"
    reply_path = tmp_path / "review-reply.md"
    evidence_path.write_text(evidence.to_json(), encoding="utf-8")
    reply_path.write_text(reply, encoding="utf-8")
    return CompleteRequest.done(
        1948,
        42,
        reviewer=reviewer,
        review_reply=reply_path,
        local_review_evidence=evidence_path,
        worktree_root=tmp_path,
    )


def _patch_diff(monkeypatch: pytest.MonkeyPatch, text: str = DIFF) -> None:
    def _run(*_args: object, **_kwargs: object) -> GitResult:
        return GitResult(returncode=0, stdout=text, stderr="")

    monkeypatch.setattr(review_evidence_module, "run_git", _run)


def _pass_and_gate(summary: Any, head: str = HEAD) -> None:
    record = OutcomeRecord(
        result="done",
        issue=1948,
        pr=42,
        head_sha=head,
        review=summary,
    )
    restored = parse_from_comments([{"body": record.render()}])
    assert restored is not None
    decision = decide_child_review_gate(
        [
            ChildReviewGateInput(
                issue_number=1948,
                subtask_id="complete-local-review-gate",
                expected_commit_oid=head,
                lookup_result=OutcomeLookupResult(OutcomeLookupState.FOUND, restored),
            )
        ]
    )
    assert decision.passed is True


def test_local_cli_evidence_passes_child_review_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_diff(monkeypatch)
    evidence = _evidence()
    request = _request(tmp_path, evidence, _reply("local_finding:1"))
    summary = verify_review_evidence(
        request, _forge(), SimpleNamespace(head_sha=HEAD), HEAD
    )
    assert summary.verdict == "pass"
    assert summary.review_target_sha_source == "local_cli_diff"
    assert summary.review_backend == "local-cli"
    assert summary.evidence_digest == evidence.evidence_digest
    _pass_and_gate(summary)


def test_subagent_evidence_passes_child_review_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_diff(monkeypatch)
    evidence = _evidence(backend="subagent", reviewer="agy", findings=[])
    request = _request(
        tmp_path,
        evidence,
        _reply("unused")
        if False
        else "```orchestune-review-judgments\n"
        + yaml.safe_dump({"round": 1, "findings": []})
        + "```\n",
        reviewer="agy",
    )
    summary = verify_review_evidence(
        request, _forge(), SimpleNamespace(head_sha=HEAD), HEAD
    )
    assert summary.review_target_sha_source == "subagent_diff"
    assert summary.review_backend == "subagent"
    assert summary.verdict == "pass"
    _pass_and_gate(summary)


def test_head_mismatch_is_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_diff(monkeypatch)
    evidence = _evidence(head=OTHER)
    request = _request(tmp_path, evidence, _reply("local_finding:1"))
    with pytest.raises(CompletionJournalError) as exc:
        verify_review_evidence(request, _forge(), SimpleNamespace(head_sha=HEAD), HEAD)
    assert exc.value.reason is CompleteFailureReason.REVIEW_HEAD_MISMATCH


def test_diff_digest_mismatch_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_diff(monkeypatch, text="different\n")
    evidence = _evidence()
    request = _request(tmp_path, evidence, _reply("local_finding:1"))
    with pytest.raises(CompletionJournalError) as exc:
        verify_review_evidence(request, _forge(), SimpleNamespace(head_sha=HEAD), HEAD)
    assert exc.value.reason is CompleteFailureReason.REVIEW_EVIDENCE_INVALID
    assert "diff_digest" in str(exc.value)


def test_missing_finding_coverage_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_diff(monkeypatch)
    evidence = _evidence()
    request = _request(
        tmp_path,
        evidence,
        "```orchestune-review-judgments\n"
        + yaml.safe_dump({"round": 1, "findings": []})
        + "```\n",
    )
    with pytest.raises(CompletionJournalError) as exc:
        verify_review_evidence(request, _forge(), SimpleNamespace(head_sha=HEAD), HEAD)
    assert exc.value.reason is CompleteFailureReason.REVIEW_EVIDENCE_INVALID


def test_unresolved_required_finding_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_diff(monkeypatch)
    evidence = _evidence()
    request = _request(
        tmp_path,
        evidence,
        _reply("local_finding:1", judgment="adopt", status="unresolved"),
    )
    with pytest.raises(CompletionJournalError) as exc:
        verify_review_evidence(request, _forge(), SimpleNamespace(head_sha=HEAD), HEAD)
    assert exc.value.reason is CompleteFailureReason.REVIEW_EVIDENCE_INVALID


def test_required_deferred_only_passes_on_final_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_diff(monkeypatch)
    early = _evidence(round_num=2)
    early_request = _request(
        tmp_path,
        early,
        _reply(
            "local_finding:1",
            round_num=2,
            judgment="adopt",
            status="deferred",
            evidence="#77",
        ),
    )
    with pytest.raises(CompletionJournalError) as exc:
        verify_review_evidence(
            early_request, _forge(), SimpleNamespace(head_sha=HEAD), HEAD
        )
    assert exc.value.reason is CompleteFailureReason.REVIEW_EVIDENCE_INVALID

    final = _evidence(round_num=5)
    final_dir = tmp_path / "final"
    final_dir.mkdir()
    raw_forge = _Forge()
    raw_forge.issues[77] = SimpleNamespace(state="OPEN", is_pull_request=False)
    forge = cast(ReviewEvidenceForge, raw_forge)
    request = _request(
        final_dir,
        final,
        _reply(
            "local_finding:1",
            round_num=5,
            judgment="adopt",
            status="deferred",
            evidence="#77",
        ),
    )
    summary = verify_review_evidence(
        request, forge, SimpleNamespace(head_sha=HEAD), HEAD
    )
    assert summary.verdict == "pass"
    assert summary.rounds == 5


def test_audit_comment_is_reused_for_the_same_digest() -> None:
    from orchestune.outcome_record import ReviewSummary

    evidence = _evidence()
    review = ReviewSummary(
        bot="codex",
        rounds=1,
        verdict="pass",
        judgment_digest="d" * 64,
        review_backend="local-cli",
        evidence_digest=evidence.evidence_digest,
    )
    forge = _Forge()
    first = post_local_review_audit_comment(42, evidence, review, forge=forge)
    second = post_local_review_audit_comment(42, evidence, review, forge=forge)
    assert first.reused is False
    assert second.reused is True
    assert len(forge.created) == 1
    rendered = render_local_review_audit_comment(evidence, review)
    assert f"digest={evidence.evidence_digest}" in rendered


def test_cli_local_review_rules_and_fingerprint(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    evidence = tmp_path / "evidence.json"
    reply = tmp_path / "reply.md"
    evidence.write_text("{}", encoding="utf-8")
    reply.write_text("reply", encoding="utf-8")
    with patch.object(complete_cli, "_credentials", return_value=(None, None, None)):
        assert (
            complete_cli.main(
                [
                    "--issue",
                    "1948",
                    "--result",
                    "blocked",
                    "--reason",
                    "x",
                    "--local-review-evidence",
                    str(evidence),
                ]
            )
            == 40
        )
        assert (
            complete_cli.main(
                [
                    "--issue",
                    "1948",
                    "--pr",
                    "42",
                    "--result",
                    "done",
                    "--reviewer",
                    "agy",
                ]
            )
            == 40
        )
        assert (
            complete_cli.main(
                [
                    "--issue",
                    "1948",
                    "--pr",
                    "42",
                    "--result",
                    "done",
                    "--reviewer",
                    "skip",
                    "--local-review-evidence",
                    str(evidence),
                    "--review-reply",
                    str(reply),
                ]
            )
            == 40
        )
        with patch.object(complete_cli, "complete_task") as service:
            assert (
                complete_cli.main(
                    [
                        "--apply",
                        "--issue",
                        "1948",
                        "--pr",
                        "42",
                        "--result",
                        "done",
                        "--reviewer",
                        "agy",
                        "--review-reply",
                        str(reply),
                        "--local-review-evidence",
                        str(evidence),
                    ]
                )
                == 0
            )
    payload = service.call_args.args[0].payload
    assert payload.local_review_evidence == evidence
    assert payload.reviewer == "agy"
    bare = CompleteRequest.done(1948, 42, reviewer="codex", review_reply=reply)
    with_path = CompleteRequest.done(
        1948,
        42,
        reviewer="codex",
        review_reply=reply,
        local_review_evidence=evidence,
    )
    assert bare.request_fingerprint != with_path.request_fingerprint
    assert (
        bare.request_fingerprint
        == CompleteRequest.done(
            1948, 42, reviewer="codex", review_reply=reply
        ).request_fingerprint
    )
    with pytest.raises(TypeError, match="local_review_evidence must be Path or None"):
        CompletionEvidence(local_review_evidence=cast(Any, "nope"))
    captured = capsys.readouterr()
    assert "--local-review-evidence is only valid when --result=done" in captured.out
    assert "unless --local-review-evidence is provided" in captured.out
