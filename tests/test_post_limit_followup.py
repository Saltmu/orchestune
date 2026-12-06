"""Tests for Round 5 post-limit follow-up completion and integrator read gates (#2252)."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from test_complete_review_evidence import (
    HEAD,
    LATER,
    rewrite,
)
from test_complete_review_evidence import (
    evidence as _evidence_fixture,
)

from orchestune.complete.contracts import CompleteFailureReason, CompleteRequest
from orchestune.complete.journal import CompletionJournalError
from orchestune.complete.review_evidence import verify_review_evidence
from orchestune.integrator.read_context import ReaderSourceProof, _source_reader
from orchestune.integrator.read_publish import _completed_entry
from orchestune.integrator.types import TaskIntegrationProof
from orchestune.outcome_record import OutcomeRecord, ReviewSummary
from orchestune.read_dependencies.codec import seal_evidence
from orchestune.read_dependencies.contracts import (
    CheckpointAvailability,
    ReadCheckpointV1,
    ReadCoverage,
    ReaderIdentity,
    ReadEvidenceV1,
    ReadSource,
)

evidence = _evidence_fixture


def _setup_post_limit_round5(
    ev,
    *,
    reviewer: str = "codex",
    comment_only: bool = False,
    codex_receipt: bool = False,
):
    req, forge, pr, table = ev
    forge.comments = [
        {
            "id": 1,
            "user": {"login": "dev"},
            "body": (
                f"<!-- orchestune:review-trigger bot={reviewer} -->\n"
                "<!-- orchestune:review-round 5 -->\n"
                f"<!-- orchestune:review-head {HEAD} -->"
            ),
            "created_at": "2026-04-01T00:00:00Z",
        }
    ]
    forge.reviews = []
    forge.inlines = []
    if codex_receipt:
        forge.comments.extend(
            [
                {
                    "id": 2,
                    "user": {"login": "chatgpt-codex-connector[bot]"},
                    "body": (
                        "<!-- codex-pull-request-review-summary -->\n"
                        f'<!-- codex-review-state:v1 {{"code_review":{{"commit_sha":"{HEAD}","status":"completed"}}}} -->'
                    ),
                    "created_at": "2026-04-01T00:00:10Z",
                },
                {
                    "id": 3,
                    "user": {"login": "chatgpt-codex-connector[bot]"},
                    "body": (
                        "<!-- codex-review-receipt:v1 -->\n\n"
                        "Codex Review: Didn't find any major issues.\n\n"
                        f"**Reviewed commit:** `{HEAD[:10]}`"
                    ),
                    "created_at": "2026-04-01T00:01:00Z",
                },
            ]
        )
        source_id = "issue_comment:3"
    elif comment_only:
        forge.comments.append(
            {
                "id": 2,
                "user": {"login": "claude[bot]"},
                "body": "LGTM, no findings.",
                "created_at": "2026-04-01T00:01:00Z",
            }
        )
        source_id = "issue_comment:2"
    else:
        forge.reviews.append(
            {
                "id": 20,
                "user": {"login": "chatgpt-codex-connector[bot]"},
                "body": "Clean review",
                "commit_id": HEAD,
                "submitted_at": "2026-04-01T00:01:00Z",
            }
        )
        source_id = "review:20"
    table["round"] = 5
    table["findings"] = [
        {
            "source": source_id,
            "location": "summary",
            "judgment": "already_addressed",
            "status": "resolved",
            "basis": "Clean summary",
            "evidence": "Round 5 clean pass",
        }
    ]
    rewrite(ev)
    forge.issues[2253] = SimpleNamespace(state="OPEN", is_pull_request=False)
    pr.head_sha = LATER
    updated_req = replace(
        req,
        payload=replace(req.payload, reviewer=reviewer, post_limit_followup=2253),
    )
    return updated_req, forge, pr


def test_post_limit_followup_passes_for_review_codex_receipt_and_comment_only(
    evidence, monkeypatch
):
    from orchestune.complete import review_evidence as re_mod

    monkeypatch.setattr(
        re_mod,
        "run_git",
        lambda args, cwd=None, check=False: SimpleNamespace(
            returncode=0, stdout="", stderr=""
        ),
    )
    for kwargs in (
        {"reviewer": "codex", "codex_receipt": False, "comment_only": False},
        {"reviewer": "codex", "codex_receipt": True, "comment_only": False},
        {"reviewer": "claude", "codex_receipt": False, "comment_only": True},
    ):
        req, forge, pr = _setup_post_limit_round5(evidence, **kwargs)
        snap = {}
        summary = verify_review_evidence(req, forge, pr, LATER, snapshot=snap)
        assert summary.verdict == "pass"
        assert summary.rounds == 5
        assert summary.reviewed_head_sha == HEAD
        assert summary.post_limit_followup_issue == 2253
        assert snap["verified_head_sha"] == LATER


def test_post_limit_followup_rejects_non_ancestor_and_git_errors(evidence, monkeypatch):
    from orchestune.complete import review_evidence as re_mod

    req, forge, pr = _setup_post_limit_round5(
        evidence, reviewer="codex", codex_receipt=True
    )
    monkeypatch.setattr(
        re_mod,
        "run_git",
        lambda args, cwd=None, check=False: SimpleNamespace(
            returncode=1, stdout="", stderr=""
        ),
    )
    with pytest.raises(CompletionJournalError) as exc:
        verify_review_evidence(req, forge, pr, LATER)
    assert exc.value.reason == CompleteFailureReason.REVIEW_HEAD_MISMATCH

    monkeypatch.setattr(
        re_mod,
        "run_git",
        lambda args, cwd=None, check=False: SimpleNamespace(
            returncode=128, stdout="", stderr="fatal"
        ),
    )
    with pytest.raises(CompletionJournalError) as exc:
        verify_review_evidence(req, forge, pr, LATER)
    assert exc.value.reason == CompleteFailureReason.EVIDENCE_MISSING


def test_post_limit_followup_rejects_round_below_5_unchanged_head_and_bad_issues(
    evidence, monkeypatch
):
    from orchestune.complete import review_evidence as re_mod
    from orchestune.forge import ForgeError

    monkeypatch.setattr(
        re_mod,
        "run_git",
        lambda args, cwd=None, check=False: SimpleNamespace(
            returncode=0, stdout="", stderr=""
        ),
    )
    req, forge, pr = _setup_post_limit_round5(evidence, reviewer="codex")
    forge.comments[0]["body"] = forge.comments[0]["body"].replace("round 5", "round 4")
    with pytest.raises(CompletionJournalError) as exc:
        verify_review_evidence(req, forge, pr, LATER)
    assert exc.value.reason == CompleteFailureReason.REVIEW_EVIDENCE_INVALID

    req, forge, pr = _setup_post_limit_round5(evidence, reviewer="codex")
    pr.head_sha = HEAD
    with pytest.raises(CompletionJournalError) as exc:
        verify_review_evidence(req, forge, pr, HEAD)
    assert exc.value.reason == CompleteFailureReason.REVIEW_EVIDENCE_INVALID

    for bad_num, ref in (
        (2253, SimpleNamespace(state="CLOSED", is_pull_request=False)),
        (2253, SimpleNamespace(state="OPEN", is_pull_request=True)),
        (req.issue_number, SimpleNamespace(state="OPEN", is_pull_request=False)),
        (req.payload.pr, SimpleNamespace(state="OPEN", is_pull_request=False)),
    ):
        req, forge, pr = _setup_post_limit_round5(evidence, reviewer="codex")
        forge.issues[bad_num] = ref
        bad_req = replace(
            req, payload=replace(req.payload, post_limit_followup=bad_num)
        )
        with pytest.raises(CompletionJournalError) as exc:
            verify_review_evidence(bad_req, forge, pr, LATER)
        assert exc.value.reason == CompleteFailureReason.REVIEW_EVIDENCE_INVALID

    req, forge, pr = _setup_post_limit_round5(evidence, reviewer="codex")
    forge.get_issue_reference = lambda number: (_ for _ in ()).throw(
        ForgeError("api down")
    )
    with pytest.raises(CompletionJournalError) as exc:
        verify_review_evidence(req, forge, pr, LATER)
    assert exc.value.reason == CompleteFailureReason.EVIDENCE_MISSING


def test_post_limit_followup_rejects_conflicting_codex_receipt_commit(
    evidence, monkeypatch
):
    from orchestune.complete import review_evidence as re_mod

    monkeypatch.setattr(
        re_mod,
        "run_git",
        lambda args, cwd=None, check=False: SimpleNamespace(
            returncode=0, stdout="", stderr=""
        ),
    )
    req, forge, pr = _setup_post_limit_round5(
        evidence, reviewer="codex", codex_receipt=True
    )
    other = "c" * 40
    forge.comments[1]["body"] = forge.comments[1]["body"].replace(HEAD, other)
    forge.comments[2]["body"] = forge.comments[2]["body"].replace(HEAD[:10], other[:10])
    with pytest.raises(CompletionJournalError) as exc:
        verify_review_evidence(req, forge, pr, LATER)
    assert exc.value.reason == CompleteFailureReason.REVIEW_HEAD_MISMATCH


def test_reviewed_outcome_rejects_head_drift_after_post_limit_verification():
    from orchestune.complete.service import _reviewed_outcome

    req = CompleteRequest.done(2252, 2260, reviewer="codex", post_limit_followup=2253)
    policy = {
        "validation": {
            "review": {
                "summary": {
                    "bot": "codex",
                    "rounds": 5,
                    "verdict": "pass",
                    "reviewed_head_sha": HEAD,
                    "post_limit_followup_issue": 2253,
                },
                "verified_head_sha": LATER,
            }
        }
    }
    ok_outcome = OutcomeRecord(result="done", issue=2252, pr=2260, head_sha=LATER)
    res = _reviewed_outcome(ok_outcome, req, policy)
    assert res.review.reviewed_head_sha == HEAD
    assert res.review.post_limit_followup_issue == 2253

    drifted = OutcomeRecord(result="done", issue=2252, pr=2260, head_sha="c" * 40)
    with pytest.raises(CompletionJournalError) as exc:
        _reviewed_outcome(drifted, req, policy)
    assert exc.value.reason == CompleteFailureReason.REVIEW_HEAD_MISMATCH


def test_read_context_and_publish_accept_post_limit_followup_outcome():
    r5_sha = "a" * 40
    new_sha = "b" * 40
    ev = seal_evidence(
        ReadEvidenceV1(
            repository="Saltmu/orchestune",
            issue_number=2252,
            claim_id="claim-1",
            input_base_sha="0" * 40,
            head_sha=new_sha,
            declared_reads=(),
            observations=(),
            source=ReadSource.AGENT_REPORTED,
            coverage=ReadCoverage.COMPLETE,
        )
    )
    outcome = OutcomeRecord(
        result="done",
        issue=2252,
        pr=2260,
        claim_id="claim-1",
        completion_id="completion-1",
        head_sha=new_sha,
        review=ReviewSummary(
            bot="codex",
            rounds=5,
            verdict="pass",
            reviewed_head_sha=r5_sha,
            post_limit_followup_issue=2253,
        ),
        read_evidence=ev,
    )
    proof = TaskIntegrationProof(2252, "task-2252", "branch-2252", new_sha)
    checkpoint = ReadCheckpointV1(
        availability=CheckpointAvailability.RECORDED,
        repository="Saltmu/orchestune",
        issue_number=2252,
        claim_id="claim-1",
        input_base_sha="0" * 40,
    )
    entry, _ = _source_reader(
        ReaderSourceProof(
            proof=proof,
            claim_id="claim-1",
            completion_id="completion-1",
            outcome=outcome,
            checkpoint=checkpoint,
            validations=(),
        ),
        "Saltmu/orchestune",
    )
    assert entry.source_sha == new_sha

    forge = MagicMock()
    forge.get_authenticated_user.return_value = "Saltmu"
    forge.list_all_issue_comments.return_value = [
        {
            "user": {"login": "Saltmu"},
            "body": outcome.render(),
            "created_at": "2026-04-01T00:00:00Z",
        }
    ]
    reader = SimpleNamespace(
        identity=ReaderIdentity(
            repository="Saltmu/orchestune",
            issue_number=2252,
            claim_id="claim-1",
            head_sha=new_sha,
        ),
        evidence=ev,
        validations=(),
    )
    published = _completed_entry(SimpleNamespace(forge=forge), reader)
    assert published.source_sha == new_sha
