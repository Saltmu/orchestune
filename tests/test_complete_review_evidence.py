"""Completion derives evidence from fresh PR content, never a claimed verdict."""

from dataclasses import replace
from types import SimpleNamespace

import pytest
import yaml

from orchestune.complete.contracts import CompleteFailureReason, CompleteRequest
from orchestune.complete.journal import CompletionJournalError
from orchestune.complete.review_evidence import verify_review_evidence
from orchestune.review.markers import (
    review_head_marker,
    review_reply_marker,
    review_round_marker,
    review_selection_marker,
    review_trigger_marker,
)

pytestmark = pytest.mark.integration

HEAD = "a" * 40
LATER = "b" * 40
SLUG = "Saltmu/orchestune"


class ReviewForge:
    def __init__(self):
        self.comments = [
            dict(
                id=1,
                body="\n".join(
                    (
                        review_trigger_marker("claude"),
                        review_round_marker(1),
                        review_head_marker(HEAD),
                    )
                ),
                created_at="2026-10-03T00:00:00Z",
                user={"login": "worker"},
            ),
            dict(
                id=2,
                body="No required findings.",
                created_at="2026-10-03T00:01:00Z",
                user={"login": "claude[bot]"},
            ),
        ]
        self.reviews = []
        self.inlines = []
        self.issues = {}
        self.issue_errors = set()
        self.slug_error = False
        self.fetched = []

    def get_repository_slug(self):
        if self.slug_error:
            raise OSError("gh unavailable")
        return SLUG

    def get_issue_reference(self, number):
        self.fetched.append(number)
        if number in self.issue_errors:
            raise OSError("forge unavailable")
        return self.issues.get(number)

    def list_all_issue_comments(self, pr):
        return self.comments

    def list_pull_request_reviews(self, pr):
        return self.reviews

    def list_pull_request_review_comments(self, pr):
        return self.inlines


@pytest.fixture
def evidence(tmp_path):
    path = tmp_path / "review-reply.md"
    judgments = {
        "round": 1,
        "findings": [
            dict(
                source="issue_comment:2",
                location="summary",
                judgment="already_addressed",
                status="resolved",
                basis="No required findings in the acquired summary",
                evidence="current source",
            )
        ],
    }
    path.write_text(
        "```orchestune-review-judgments\n" + yaml.safe_dump(judgments) + "```\n"
    )
    request = CompleteRequest.done(1029, 42, reviewer="claude", review_reply=path)
    return request, ReviewForge(), SimpleNamespace(head_sha=HEAD), judgments


def verify(evidence, head=HEAD):
    request, forge, pr, _ = evidence
    return verify_review_evidence(request, forge, pr, head)


def rewrite(evidence):
    request, _, _, judgments = evidence
    request.payload.review_reply.write_text(
        "```orchestune-review-judgments\n" + yaml.safe_dump(judgments) + "```\n"
    )


def test_pass_is_bound_to_current_sources_and_head(evidence):
    summary = verify(evidence)
    assert (summary.bot, summary.rounds, summary.verdict) == ("claude", 1, "pass")
    assert summary.reviewed_head_sha == HEAD
    assert summary.review_target_sha_source == "trigger_head_verified"
    assert len(summary.judgment_digest) == 64
    assert summary.judgment_counts == {"already_addressed": 1, "resolved": 1}


def test_completion_accepts_unique_replacement_and_commit_bound_result(evidence):
    _, forge, _, judgments = evidence
    from orchestune.review.rounds import build_restorable_trigger_body

    forge.comments[0]["body"] = build_restorable_trigger_body("", "claude", 1, LATER)
    forge.comments.append(
        dict(
            id=3,
            body=build_restorable_trigger_body("", "claude", 1, HEAD, replaces=1),
            created_at="2026-10-03T00:02:00Z",
            user={"login": "worker"},
        )
    )
    forge.reviews = [
        dict(
            id=4,
            body="No required findings",
            submitted_at="2026-10-03T00:03:00Z",
            commit_id=HEAD,
            user={"login": "claude[bot]"},
        )
    ]
    judgments["findings"][0]["source"] = "review:4"
    rewrite(evidence)
    assert verify(evidence).reviewed_head_sha == HEAD
    forge.reviews[0]["commit_id"] = LATER
    with pytest.raises(CompletionJournalError):
        verify(evidence)


def test_completion_rejects_timestamp_only_result_after_replacement(evidence):
    _, forge, _, _ = evidence
    from orchestune.review.rounds import build_restorable_trigger_body

    old = forge.comments[0]
    old["body"] = build_restorable_trigger_body("", "claude", 1, LATER)
    forge.comments.append(
        dict(
            id=3,
            body=build_restorable_trigger_body("", "claude", 1, HEAD, replaces=1),
            created_at="2026-10-03T00:00:30Z",
            user={"login": "worker"},
        )
    )
    with pytest.raises(CompletionJournalError):
        verify(evidence)


@pytest.mark.parametrize(
    "mutation",
    [
        "remote_push",
        "local_rebase",
        "old_trigger",
        "trigger_push",
        "review_commit_mismatch",
    ],
)
def test_head_changes_reject_before_outcome(evidence, mutation):
    _, forge, pr, _ = evidence
    head = HEAD
    if mutation == "remote_push":
        pr.head_sha = LATER
    elif mutation == "local_rebase":
        head = LATER
    elif mutation == "old_trigger":
        forge.comments[0]["body"] = (
            review_trigger_marker("claude") + "\n" + review_round_marker(1)
        )
    elif mutation == "trigger_push":
        pr.head_sha = head = LATER
    else:
        forge.reviews = [
            dict(
                id=3,
                body="Review",
                submitted_at="2026-10-03T00:02:00Z",
                commit_id=LATER,
                user={"login": "claude[bot]"},
            )
        ]
    with pytest.raises(CompletionJournalError) as exc:
        verify(evidence, head)
    assert exc.value.reason == CompleteFailureReason.REVIEW_HEAD_MISMATCH
    assert "Step 11" in str(exc.value)


@pytest.mark.parametrize(
    "mutation",
    [
        "reviewer",
        "round",
        "coverage",
        "unresolved",
        "needs_information",
        "unavailable",
        "in_progress",
        "malformed",
    ],
)
def test_invalid_review_and_judgments_fail_closed(evidence, mutation):
    request, forge, _, judgments = evidence
    if mutation == "reviewer":
        forge.comments[0]["body"] = forge.comments[0]["body"].replace("claude", "codex")
    elif mutation == "round":
        judgments["round"] = 2
    elif mutation == "coverage":
        judgments["findings"] = []
    elif mutation == "unresolved":
        judgments["findings"][0]["status"] = "unresolved"
    elif mutation == "needs_information":
        judgments["findings"][0]["judgment"] = "needs_information"
    elif mutation == "unavailable":
        forge.comments.pop()
    elif mutation == "in_progress":
        forge.comments.append(
            dict(
                id=4,
                body="Review in progress",
                created_at="2026-10-03T00:02:00Z",
                user={"login": "claude[bot]"},
            )
        )
    else:
        request.payload.review_reply.write_text("invalid")
    if mutation != "malformed":
        rewrite(evidence)
    with pytest.raises(CompletionJournalError) as exc:
        verify(evidence)
    assert exc.value.reason == CompleteFailureReason.REVIEW_EVIDENCE_INVALID


def test_fetch_failure_is_evidence_missing(evidence, monkeypatch):
    def fail(_):
        raise OSError("unavailable")

    monkeypatch.setattr(evidence[1], "list_pull_request_reviews", fail)
    with pytest.raises(CompletionJournalError) as exc:
        verify(evidence)
    assert exc.value.reason == CompleteFailureReason.EVIDENCE_MISSING


def test_skip_requires_selection_for_current_head(evidence):
    request, forge, pr, _ = evidence
    request = replace(
        request, payload=replace(request.payload, reviewer="skip", review_reply=None)
    )
    with pytest.raises(CompletionJournalError):
        verify_review_evidence(request, forge, pr, HEAD)
    forge.comments.append(dict(body=review_selection_marker("skip", HEAD)))
    summary = verify_review_evidence(request, forge, pr, HEAD)
    assert summary.verdict == "skipped"
    assert summary.bot == "skip"


def test_judgment_digest_is_stable_across_yaml_formatting(evidence):
    before = verify(evidence).judgment_digest
    rewrite(evidence)
    assert verify(evidence).judgment_digest == before


def test_incomplete_snapshot_is_rejected(evidence, monkeypatch):
    from orchestune.complete import review_evidence

    fetch = review_evidence._fetch

    def incomplete(*args):
        state = fetch(*args)
        state["completeness"]["inline_comments"] = "unknown"
        return state

    monkeypatch.setattr(review_evidence, "_fetch", incomplete)
    with pytest.raises(CompletionJournalError) as exc:
        verify(evidence)
    assert exc.value.reason == CompleteFailureReason.REVIEW_EVIDENCE_INVALID


def test_deferred_requires_basis_and_cannot_be_required(evidence):
    row = evidence[3]["findings"][0]
    row.update(
        judgment="decline",
        status="deferred",
        basis="Follow-up is outside acceptance criteria",
    )
    rewrite(evidence)
    assert verify(evidence).judgment_counts["deferred"] == 1
    row["basis"] = ""
    rewrite(evidence)
    with pytest.raises(CompletionJournalError):
        verify(evidence)


def test_codex_review_commit_and_inline_coverage(evidence):
    request, forge, pr, table = evidence
    request = replace(request, payload=replace(request.payload, reviewer="codex"))
    forge.comments = forge.comments[:1]
    forge.comments[0]["body"] = forge.comments[0]["body"].replace("claude", "codex")
    forge.reviews = [
        dict(
            id=5,
            body="Reviewed",
            commit_id=HEAD,
            submitted_at="2026-10-03T00:01:00Z",
            user={"login": "chatgpt-codex-connector[bot]"},
        )
    ]
    forge.inlines = [
        dict(
            id=6,
            body="Finding",
            pull_request_review_id=5,
            created_at="2026-10-03T00:01:00Z",
            user={"login": "chatgpt-codex-connector[bot]"},
        )
    ]
    table["findings"][0]["source"] = "review:5"
    table["findings"].append({**table["findings"][0], "source": "inline_comment:6"})
    rewrite(evidence)
    summary = verify_review_evidence(request, forge, pr, HEAD)
    assert summary.review_target_sha_source == "review_commit"
    assert summary.bot == "codex"


def publication_with_evidence(tmp_path, monkeypatch, evidence):
    from complete_lifecycle_test_support import lifecycle_environment

    request, forge, _ = lifecycle_environment(tmp_path, monkeypatch, "done")
    evidence_request, remote, _, _ = evidence
    request = replace(
        request,
        payload=replace(
            request.payload,
            reviewer="claude",
            review_reply=evidence_request.payload.review_reply,
        ),
    )
    existing_comments = forge.list_all_issue_comments
    forge.list_all_issue_comments = (
        lambda number: remote.comments if number == 42 else existing_comments(number)
    )
    forge.list_pull_request_reviews = remote.list_pull_request_reviews
    forge.list_pull_request_review_comments = remote.list_pull_request_review_comments
    return request, forge


def test_publication_persists_verified_summary(tmp_path, monkeypatch, evidence):
    from orchestune.complete.service import complete_task

    request, forge = publication_with_evidence(tmp_path, monkeypatch, evidence)
    result = complete_task(request, forge=forge)
    assert result.success, result.failure
    assert result.outcome_record.review.verdict == "pass"
    assert (
        result.outcome_record.review.reviewed_head_sha == result.outcome_record.head_sha
    )
    assert len(forge.comments) == 1


def test_invalid_review_never_reserves_or_posts(tmp_path, monkeypatch, evidence):
    from orchestune.complete.service import complete_task
    from orchestune.ledger.run_state import load_run_state_readonly

    request, forge = publication_with_evidence(tmp_path, monkeypatch, evidence)
    evidence[3]["findings"] = []
    rewrite(evidence)
    result = complete_task(request, forge=forge)
    assert result.failure.reason == CompleteFailureReason.REVIEW_EVIDENCE_INVALID
    assert not forge.comments
    assert not load_run_state_readonly(request.state_path).completion_journal


def test_reserved_judgment_change_is_fingerprint_mismatch(
    tmp_path, monkeypatch, evidence
):
    from orchestune.complete.service import complete_task

    request, forge = publication_with_evidence(tmp_path, monkeypatch, evidence)
    forge.inject = (
        lambda op, after: (_ for _ in ()).throw(OSError("offline"))
        if op == "post"
        else None
    )
    first = complete_task(request, forge=forge)
    assert first.completion_id
    forge.inject = lambda *_: None
    evidence[3]["findings"][0]["basis"] = "Changed judgment justification"
    rewrite(evidence)
    result = complete_task(request, forge=forge)
    assert result.failure.reason == CompleteFailureReason.REQUEST_FINGERPRINT_MISMATCH
    assert not forge.comments


def test_unrelated_pr_comment_does_not_break_pending_resume(
    tmp_path, monkeypatch, evidence
):
    from orchestune.complete.service import complete_task

    request, forge = publication_with_evidence(tmp_path, monkeypatch, evidence)
    forge.inject = (
        lambda op, after: (_ for _ in ()).throw(OSError("offline"))
        if op == "post"
        else None
    )
    first = complete_task(request, forge=forge)
    assert first.completion_id
    forge.inject = lambda *_: None
    evidence[1].comments.append(
        dict(
            id=99,
            body="Thanks! CI finished.",
            user={"login": "worker"},
            created_at="2026-10-03T00:03:00Z",
        )
    )
    resumed = complete_task(request, forge=forge)
    assert resumed.success, resumed.failure
    assert len(forge.comments) == 1


def test_changed_review_body_breaks_pending_resume(tmp_path, monkeypatch, evidence):
    from orchestune.complete.service import complete_task

    request, forge = publication_with_evidence(tmp_path, monkeypatch, evidence)
    forge.inject = (
        lambda op, after: (_ for _ in ()).throw(OSError("offline"))
        if op == "post"
        else None
    )
    first = complete_task(request, forge=forge)
    assert first.completion_id
    forge.inject = lambda *_: None
    evidence[1].comments[1]["body"] = "Updated review content on the same source"
    resumed = complete_task(request, forge=forge)
    assert resumed.failure.reason == CompleteFailureReason.REQUEST_FINGERPRINT_MISMATCH
    assert not forge.comments


def test_legacy_reserved_journal_can_resume_without_new_review(tmp_path, monkeypatch):
    from complete_lifecycle_test_support import lifecycle_environment

    from orchestune.complete.journal import completion_journal_lock
    from orchestune.complete.service import complete_task
    from orchestune.ledger.completion_records import (
        CompletionJournalRecord,
        CompletionReservation,
    )
    from orchestune.ledger.run_state import load_run_state_readonly, save_run_state

    request, forge, _ = lifecycle_environment(tmp_path, monkeypatch, "done")
    forge.inject = (
        lambda op, after: (_ for _ in ()).throw(OSError("offline"))
        if op == "post"
        else None
    )
    assert not complete_task(request, forge=forge).success
    request = replace(request, payload=replace(request.payload, reviewer=None))
    with completion_journal_lock(request.state_path):
        state = load_run_state_readonly(request.state_path)
        raw = next(iter(state.completion_journal.values()))
        assert isinstance(raw, CompletionJournalRecord)
        validation = dict(raw.prepublication_policy_evidence["validation"])
        validation.pop("review")
        prepublication = dict(raw.prepublication_policy_evidence)
        prepublication["validation"] = validation
        updated = replace(
            raw,
            prepublication_policy_evidence=prepublication,
            request_fingerprint=request.request_fingerprint,
        )
        state.completion_journal[updated.journal_key] = updated
        reservation = state.completion_reservations[updated.reservation_key]
        assert isinstance(reservation, CompletionReservation)
        state.completion_reservations[updated.reservation_key] = replace(
            reservation,
            request_fingerprint=updated.request_fingerprint,
        )
        save_run_state(state, request.state_path)
    forge.inject = lambda *_: None
    assert complete_task(request, forge=forge).success


def test_remote_push_during_acquisition_is_rejected(tmp_path, monkeypatch, evidence):
    from orchestune.complete.service import complete_task

    request, forge = publication_with_evidence(tmp_path, monkeypatch, evidence)
    real = forge.list_pull_request_reviews

    def push(number):
        forge.pr = replace(forge.pr, head_sha=LATER)
        return real(number)

    forge.list_pull_request_reviews = push
    result = complete_task(request, forge=forge)
    assert result.failure.reason == CompleteFailureReason.REVIEW_HEAD_MISMATCH
    assert not forge.comments


def test_legacy_journal_validation_ignores_only_absent_review():
    from orchestune.complete.service import _same_validation

    old = {"validation": {"pr": {}, "ci": {"head_sha": HEAD}}}
    new = {
        "validation": {
            "pr": {},
            "ci": {"head_sha": HEAD},
            "review": {"verdict": "pass"},
        }
    }
    assert _same_validation(old, new)
    assert not _same_validation(
        new, {"validation": {**new["validation"], "review": {"verdict": "skipped"}}}
    )


def test_read_digest_is_immutable_and_not_added_to_legacy_validation():
    from orchestune.complete.service import _same_validation

    legacy = {"validation": {"pr": {}, "ci": {"head_sha": HEAD}}}
    bound = {"validation": {**legacy["validation"], "read_evidence_digest": "a" * 64}}
    changed = {"validation": {**bound["validation"], "read_evidence_digest": "b" * 64}}
    assert _same_validation(legacy, legacy)
    assert _same_validation(bound, bound)
    assert not _same_validation(legacy, bound)
    assert not _same_validation(bound, legacy)
    assert not _same_validation(bound, changed)


# --- #1207: same-bot review replies are not evidence ---------------------------


def _reply(id_=9, body=None, login="claude[bot]"):
    return dict(
        id=id_,
        body=body or f"{review_reply_marker()}\nRound 1 judgments",
        user={"login": login},
        created_at="2026-10-03T00:05:00Z",
    )


def test_same_bot_marked_reply_is_not_a_required_source(evidence):
    _, forge, _, _ = evidence
    forge.comments.append(_reply())
    summary = verify(evidence)
    assert summary.verdict == "pass"
    assert summary.reviewed_head_sha == HEAD


def test_same_bot_unmarked_reply_still_requires_judgment(evidence):
    _, forge, _, _ = evidence
    forge.comments.append(_reply(body="Round 1 judgments (no marker)"))
    with pytest.raises(CompletionJournalError):
        verify(evidence)


def test_marked_reply_in_review_body_does_not_hide_source(evidence):
    _, forge, _, table = evidence
    forge.reviews = [
        dict(
            id=3,
            body=f"{review_reply_marker()}\nA real finding",
            submitted_at="2026-10-03T00:02:00Z",
            commit_id=HEAD,
            user={"login": "claude[bot]"},
        )
    ]
    with pytest.raises(CompletionJournalError):
        verify(evidence)
    table["findings"].append({**table["findings"][0], "source": "review:3"})
    rewrite(evidence)
    assert verify(evidence).verdict == "pass"


def test_codex_marked_reply_is_not_a_required_source(evidence):
    request, forge, pr, table = evidence
    request = replace(request, payload=replace(request.payload, reviewer="codex"))
    forge.comments = forge.comments[:1]
    forge.comments[0]["body"] = forge.comments[0]["body"].replace("claude", "codex")
    forge.reviews = [
        dict(
            id=5,
            body="Reviewed",
            commit_id=HEAD,
            submitted_at="2026-10-03T00:01:00Z",
            user={"login": "chatgpt-codex-connector[bot]"},
        )
    ]
    forge.comments.append(_reply(login="chatgpt-codex-connector[bot]"))
    table["findings"][0]["source"] = "review:5"
    rewrite(evidence)
    summary = verify_review_evidence(request, forge, pr, HEAD)
    assert (summary.bot, summary.review_target_sha_source) == ("codex", "review_commit")


def test_marked_reply_changes_do_not_break_pending_resume(
    tmp_path, monkeypatch, evidence
):
    from orchestune.complete.service import complete_task

    request, forge = publication_with_evidence(tmp_path, monkeypatch, evidence)
    forge.inject = (
        lambda op, after: (_ for _ in ()).throw(OSError("offline"))
        if op == "post"
        else None
    )
    first = complete_task(request, forge=forge)
    assert first.completion_id
    forge.inject = lambda *_: None
    reply = _reply()
    evidence[1].comments.append(reply)
    reply["body"] += "\nedited after the first attempt"
    resumed = complete_task(request, forge=forge)
    assert resumed.success, resumed.failure
    assert len(forge.comments) == 1


# --- #1210: completion shares the strict trigger/round restoration -------------


def _trigger(id_, round_num, at, bot="claude", head=HEAD):
    return dict(
        id=id_,
        body="\n".join(
            (
                f"@{bot} review",
                review_trigger_marker(bot),
                review_round_marker(round_num),
                review_head_marker(head),
            )
        ),
        created_at=at,
        user={"login": "worker"},
    )


def _rejects(evidence, reason=CompleteFailureReason.REVIEW_EVIDENCE_INVALID):
    with pytest.raises(CompletionJournalError) as exc:
        verify(evidence)
    assert exc.value.reason == reason
    return str(exc.value)


def test_two_triggers_for_the_latest_round_are_rejected_not_chosen(evidence):
    _, forge, _, _ = evidence
    forge.comments.append(_trigger(9, 1, "2026-10-03T00:00:30Z"))
    assert "ambiguous" in _rejects(evidence)


def test_one_trigger_id_with_two_bodies_is_rejected(evidence):
    _, forge, _, _ = evidence
    forge.comments.append(_trigger(1, 2, "2026-10-03T00:05:00Z"))
    assert "different content" in _rejects(evidence)


def test_round_order_contradicting_creation_time_is_rejected(evidence):
    _, forge, _, _ = evidence
    forge.comments.append(_trigger(9, 2, "2026-10-02T00:00:00Z"))
    assert "contradicts" in _rejects(evidence)


def test_trigger_markers_inside_a_code_fence_are_not_a_trigger(evidence):
    _, forge, _, _ = evidence
    forge.comments[0]["body"] = "```\n" + forge.comments[0]["body"] + "\n```"
    assert "trigger is missing" in _rejects(evidence)


def test_a_newer_round_without_a_result_is_not_final_even_with_old_review(evidence):
    _, forge, _, _ = evidence
    forge.comments.append(_trigger(9, 2, "2026-10-03T00:10:00Z"))
    assert "not final" in _rejects(evidence)


def test_review_id_equal_to_a_trigger_id_is_still_review_evidence(evidence):
    request, forge, pr, judgments = evidence
    forge.reviews = [
        dict(
            id=1,  # same number as the trigger comment, a different id namespace
            body="Review body",
            submitted_at="2026-10-03T00:02:00Z",
            commit_id=HEAD,
            user={"login": "claude[bot]"},
        )
    ]
    assert "review:1" in _rejects(evidence)
    judgments["findings"].append({**judgments["findings"][0], "source": "review:1"})
    rewrite(evidence)
    summary = verify(evidence)
    assert summary.review_target_sha_source == "review_commit"


def test_the_pr_wide_latest_trigger_decides_the_reviewer(evidence):
    _, forge, _, _ = evidence
    forge.comments.append(_trigger(9, 2, "2026-10-03T00:10:00Z", bot="codex"))
    assert "differs from --reviewer" in _rejects(evidence)


# --- #1274: a Codex tracker reused across rounds ---------------------------------


def _codex_with_reused_tracker(evidence, *, status, commit):
    """Round-1 review for HEAD plus the PR's single tracker, edited after the trigger."""
    request, forge, pr, table = evidence
    request = replace(request, payload=replace(request.payload, reviewer="codex"))
    forge.comments = forge.comments[:1]
    forge.comments[0]["body"] = forge.comments[0]["body"].replace("claude", "codex")
    forge.comments.append(
        dict(
            id=3,
            body=(
                "<!-- codex-pull-request-review-summary -->\n"
                "| Review | Status | Commit | Review trigger |\n"
                "| --- | --- | --- | --- |\n"
                f"| 📝 **Code Review** | 🔄 **{status}** since "
                '<relative-time datetime="2026-10-03T00:01:30.5Z">x</relative-time>'
                f" | `{commit}` | Manual request |\n"
            ),
            created_at="2026-10-02T00:00:00Z",
            updated_at="2026-10-03T00:01:30Z",
            user={"login": "chatgpt-codex-connector[bot]"},
        )
    )
    forge.reviews = [
        dict(
            id=5,
            body="Reviewed",
            commit_id=HEAD,
            submitted_at="2026-10-03T00:01:00Z",
            user={"login": "chatgpt-codex-connector[bot]"},
        )
    ]
    table["findings"][0]["source"] = "review:5"
    rewrite(evidence)
    return request, forge, pr


@pytest.mark.parametrize("commit", ["aaaaaaa", HEAD])
def test_done_is_rejected_while_a_matching_reused_tracker_is_running(evidence, commit):
    request, forge, pr = _codex_with_reused_tracker(
        evidence, status="Running", commit=commit
    )
    with pytest.raises(CompletionJournalError) as exc:
        verify_review_evidence(request, forge, pr, HEAD)
    assert exc.value.reason == CompleteFailureReason.REVIEW_EVIDENCE_INVALID


def test_done_ignores_a_reused_tracker_that_names_another_commit(evidence):
    request, forge, pr = _codex_with_reused_tracker(
        evidence, status="Running", commit="bbbbbbb"
    )
    assert verify_review_evidence(request, forge, pr, HEAD).bot == "codex"


def test_done_accepts_a_completed_reused_tracker_with_a_real_review(evidence):
    request, forge, pr = _codex_with_reused_tracker(
        evidence, status="Completed", commit="aaaaaaa"
    )
    assert verify_review_evidence(request, forge, pr, HEAD).bot == "codex"


def open_issue():
    return SimpleNamespace(state="OPEN", is_pull_request=False)


def final_round(evidence, reference, *, round_=5, judgment="adopt", status="deferred"):
    """Judge `round_` with one required row pointing at `reference`."""
    _, forge, _, table = evidence
    forge.comments[0]["body"] = forge.comments[0]["body"].replace(
        review_round_marker(1), review_round_marker(round_)
    )
    table["round"] = round_
    table["findings"][0].update(judgment=judgment, status=status, evidence=reference)
    rewrite(evidence)


@pytest.mark.parametrize("judgment", ["adopt", "needs_information"])
@pytest.mark.parametrize("round_", [5, 7])
def test_final_round_allows_required_deferred_with_open_followup(
    evidence, judgment, round_
):
    final_round(evidence, "Follow-up #2000", judgment=judgment, round_=round_)
    evidence[1].issues[2000] = open_issue()
    summary = verify(evidence)
    assert summary.verdict == "pass"
    assert summary.judgment_counts == {
        judgment: 1,
        "deferred": 1,
        "required_deferred": 1,
    }


def test_required_deferred_count_round_trips_through_the_outcome_record(evidence):
    from orchestune.outcome_record import OutcomeRecord, parse_from_comments

    final_round(evidence, "#2000")
    evidence[1].issues[2000] = open_issue()
    record = OutcomeRecord(result="done", issue=1029, pr=42, review=verify(evidence))
    parsed = parse_from_comments([{"body": record.render()}])
    assert parsed == record
    assert parsed.review.judgment_counts["required_deferred"] == 1


def test_zero_case_has_no_required_deferred(evidence):
    assert "required_deferred" not in verify(evidence).judgment_counts


@pytest.mark.parametrize(
    "template",
    [
        "{url}",
        "{url}#issuecomment-1",
        "Tracked in {url}.",
        "**{url}**",
        "see ({url}).",
        "{url}, then merge",
        "`{url}`",
    ],
)
def test_followup_url_survives_prose_punctuation(evidence, template):
    final_round(evidence, template.format(url=f"https://github.com/{SLUG}/issues/2000"))
    evidence[1].issues[2000] = open_issue()
    assert verify(evidence).judgment_counts["required_deferred"] == 1


def _closed(issues):
    issues[2000] = SimpleNamespace(state="CLOSED", is_pull_request=False)


def _pull_request(issues):
    issues[2000] = SimpleNamespace(state="OPEN", is_pull_request=True)


def _missing(issues):
    issues.pop(2000)


INVALID_REQUIRED_DEFERRED = {
    "below_limit": ("#2000", dict(round_=4), None),
    "no_reference": ("Commit abc123", {}, None),
    "missing_issue": ("#2000", {}, _missing),
    "closed_issue": ("#2000", {}, _closed),
    "pull_request": ("#2000", {}, _pull_request),
    "self_issue": ("#1029", {}, None),
    "self_pr": ("#42", {}, None),
    "other_repository": ("https://github.com/other/repo/issues/2000", {}, None),
    "pull_url": (f"https://github.com/{SLUG}/pull/2000", {}, None),
    "host_spoof": (f"https://github.com.evil.example/{SLUG}/issues/2000", {}, None),
    "malformed_port": (f"https://github.com:bad/{SLUG}/issues/2000", {}, None),
    "fragment_of_pull_url": (f"https://github.com/{SLUG}/pull/9#2001", {}, None),
    "fragment_of_other_repository": (
        "https://github.com/other/repo/issues/9#2001",
        {},
        None,
    ),
    "cross_repository_shorthand": ("other/repo#2000", {}, None),
    "needs_information_resolved": (
        "#2000",
        dict(judgment="needs_information", status="resolved"),
        None,
    ),
    "unresolved": ("#2000", dict(status="unresolved"), None),
}


@pytest.mark.parametrize("case", INVALID_REQUIRED_DEFERRED)
def test_invalid_required_deferred_is_rejected(evidence, case):
    forge = evidence[1]
    forge.issues.update({2000: open_issue(), 2001: open_issue(), 1029: open_issue()})
    reference, kwargs, mutate = INVALID_REQUIRED_DEFERRED[case]
    if mutate:
        mutate(forge.issues)
    final_round(evidence, reference, **kwargs)
    snapshot = {}
    with pytest.raises(CompletionJournalError) as exc:
        verify_review_evidence(evidence[0], forge, evidence[2], HEAD, snapshot=snapshot)
    assert exc.value.reason == CompleteFailureReason.REVIEW_EVIDENCE_INVALID
    assert not snapshot
    assert 42 not in forge.fetched and 1029 not in forge.fetched


@pytest.mark.parametrize("failure", ["issue", "slug"])
def test_followup_lookup_failure_is_evidence_missing(evidence, failure):
    forge = evidence[1]
    reference = "#2000"
    if failure == "issue":
        forge.issue_errors.add(2000)
    else:
        forge.slug_error = True
        reference = f"https://github.com/{SLUG}/issues/2000"
    forge.issues[2000] = open_issue()
    final_round(evidence, reference)
    snapshot = {}
    with pytest.raises(CompletionJournalError) as exc:
        verify_review_evidence(evidence[0], forge, evidence[2], HEAD, snapshot=snapshot)
    assert exc.value.reason == CompleteFailureReason.EVIDENCE_MISSING
    assert not snapshot


def test_one_valid_candidate_satisfies_a_row_and_unknown_one_does_not(evidence):
    forge = evidence[1]
    forge.issues[2000] = SimpleNamespace(state="CLOSED", is_pull_request=False)
    forge.issues[2001] = open_issue()
    final_round(evidence, "Superseded #2000, tracked in #2001")
    assert verify(evidence).judgment_counts["required_deferred"] == 1
    forge.issue_errors.add(2001)
    with pytest.raises(CompletionJournalError) as exc:
        verify(evidence)
    assert exc.value.reason == CompleteFailureReason.EVIDENCE_MISSING


def test_rows_sharing_a_followup_fetch_it_once_and_count_each_row(evidence):
    forge = evidence[1]
    forge.issues[2000] = open_issue()
    final_round(evidence, "#2000")
    table = evidence[3]
    forge.reviews = [
        dict(
            id=3,
            body="Review",
            submitted_at="2026-10-03T00:02:00Z",
            commit_id=HEAD,
            user={"login": "claude[bot]"},
        )
    ]
    table["findings"].append({**table["findings"][0], "source": "review:3"})
    rewrite(evidence)
    summary = verify(evidence)
    assert forge.fetched == [2000]
    assert summary.judgment_counts["required_deferred"] == 2


def test_error_messages_identify_unresolved_sources_and_non_final_deferred(evidence):
    _, forge, _, table = evidence
    forge.reviews = [
        dict(
            id=i,
            body=f"R{i}",
            submitted_at="2026-10-03T00:02:00Z",
            commit_id=HEAD,
            user={"login": "claude[bot]"},
        )
        for i in (3, 4, 5)
    ]
    table["findings"] = [
        {**table["findings"][0], "source": src, "status": "unresolved"}
        for src in ("issue_comment:2", "review:3", "review:4", "review:5")
    ]
    rewrite(evidence)
    with pytest.raises(CompletionJournalError) as exc:
        verify(evidence)
    assert exc.value.reason == CompleteFailureReason.REVIEW_EVIDENCE_INVALID
    assert "issue_comment:2" in str(exc.value)
    assert "(+1)" in str(exc.value)

    table["findings"] = [
        {
            **table["findings"][0],
            "source": "issue_comment:2",
            "judgment": "adopt",
            "status": "deferred",
        },
        *[
            {**table["findings"][0], "source": f"review:{i}", "status": "resolved"}
            for i in (3, 4, 5)
        ],
    ]
    rewrite(evidence)
    with pytest.raises(CompletionJournalError) as exc:
        verify(evidence)
    assert exc.value.reason == CompleteFailureReason.REVIEW_EVIDENCE_INVALID
    assert "issue_comment:2" in str(exc.value)
    assert "round 1/" in str(exc.value)


def test_error_messages_identify_followup_head_and_reviewer_targets(evidence):
    req, forge, pr, _ = evidence
    forge.issues[2000] = SimpleNamespace(state="CLOSED", is_pull_request=False)
    final_round(evidence, "Tracked in #2000")
    with pytest.raises(CompletionJournalError) as exc:
        verify(evidence)
    assert exc.value.reason == CompleteFailureReason.REVIEW_EVIDENCE_INVALID
    assert "issue_comment:2" in str(exc.value)
    assert "#2000" in str(exc.value)

    final_round(evidence, "No reference here")
    with pytest.raises(CompletionJournalError) as exc:
        verify(evidence)
    assert "no issue reference" in str(exc.value)

    other_head = "b" * 40
    with pytest.raises(CompletionJournalError) as exc:
        verify_review_evidence(req, forge, pr, other_head)
    assert exc.value.reason == CompleteFailureReason.REVIEW_HEAD_MISMATCH
    assert f"pr_head={HEAD[:12]}" in str(exc.value)
    assert f"local_head={other_head[:12]}" in str(exc.value)

    codex_req = replace(req, payload=replace(req.payload, reviewer="codex"))
    with pytest.raises(CompletionJournalError) as exc:
        verify_review_evidence(codex_req, forge, pr, HEAD)
    assert exc.value.reason == CompleteFailureReason.REVIEW_EVIDENCE_INVALID
    assert "trigger=claude" in str(exc.value)
    assert "--reviewer=codex" in str(exc.value)


def _setup_post_limit_round5(
    evidence, *, reviewer="codex", comment_only=False, codex_receipt=False
):
    req, forge, pr, table = evidence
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
    rewrite(evidence)
    forge.issues[2253] = SimpleNamespace(state="OPEN", is_pull_request=False)
    pr.head_sha = LATER
    updated_req = replace(
        req,
        payload=replace(
            req.payload,
            reviewer=reviewer,
            post_limit_followup=2253,
        ),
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
    # Round 4 rejected
    req, forge, pr = _setup_post_limit_round5(evidence, reviewer="codex")
    forge.comments[0]["body"] = forge.comments[0]["body"].replace("round 5", "round 4")
    with pytest.raises(CompletionJournalError) as exc:
        verify_review_evidence(req, forge, pr, LATER)
    assert exc.value.reason == CompleteFailureReason.REVIEW_EVIDENCE_INVALID

    # Unchanged HEAD rejected
    req, forge, pr = _setup_post_limit_round5(evidence, reviewer="codex")
    pr.head_sha = HEAD
    with pytest.raises(CompletionJournalError) as exc:
        verify_review_evidence(req, forge, pr, HEAD)
    assert exc.value.reason == CompleteFailureReason.REVIEW_EVIDENCE_INVALID

    # Closed / PR / self Issue rejected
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

    # Lookup error -> EVIDENCE_MISSING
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
    from orchestune.outcome_record import OutcomeRecord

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
