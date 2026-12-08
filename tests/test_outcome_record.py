"""#548: `orchestune:outcome`完了宣言レコードのrender/parse往復変換テスト。"""

from __future__ import annotations

import json

import pytest
from read_dependency_test_support import EMPTY_DECLARATION

from orchestune.outcome_record import (
    OUTCOME_MARKER,
    OutcomeLookupResult,
    OutcomeLookupState,
    OutcomeRecord,
    ReviewSummary,
    calculate_blocked_attempt,
    find_child_outcome_record,
    identifies_child,
    parse_from_comments,
    review_covers_head,
)
from orchestune.read_dependencies.codec import read_evidence_to_dict


class TestRenderParseRoundTrip:
    def test_review_evidence_round_trips(self):
        summary = ReviewSummary(
            bot="claude",
            rounds=2,
            verdict="pass",
            reviewed_head_sha="a" * 40,
            review_target_sha_source="review_commit",
            judgment_digest="b" * 64,
            judgment_counts={"adopt": 2, "resolved": 2},
        )
        record = OutcomeRecord(result="done", issue=1029, pr=42, review=summary)
        assert parse_from_comments([{"body": record.render()}]) == record

    def test_legacy_review_has_unconfirmed_evidence(self):
        record = OutcomeRecord(
            result="done", issue=1029, review=ReviewSummary(bot="claude")
        )
        parsed = parse_from_comments([{"body": record.render()}])
        assert parsed.review.verdict is None
        assert parsed.review.reviewed_head_sha is None

    def test_minimal_done_record_round_trips(self):
        record = OutcomeRecord(result="done", issue=548, pr=560)
        body = record.render()
        comments = [{"body": body, "created_at": "2026-08-21T00:00:00Z"}]
        assert parse_from_comments(comments) == record

    def test_not_needed_record_round_trips(self):
        record = OutcomeRecord(result="not-needed", issue=548, pr=None)
        body = record.render()
        comments = [{"body": body, "created_at": "2026-08-21T00:00:00Z"}]
        assert parse_from_comments(comments) == record

    def test_blocked_record_with_reason_round_trips(self):
        record = OutcomeRecord(
            result="blocked",
            issue=548,
            pr=None,
            reason="base-branch-red",
            base_sha="abc1234",
            attempt=2,
        )
        body = record.render()
        comments = [{"body": body, "created_at": "2026-08-21T00:00:00Z"}]
        assert parse_from_comments(comments) == record

    def test_full_record_with_review_and_regressions_round_trips(self):
        record = OutcomeRecord(
            result="done",
            issue=548,
            pr=560,
            review=ReviewSummary(bot="claude", rounds=2, verdict="lgtm"),
            ci="passing",
            baseline_regressions=("tests/test_flaky.py::test_x",),
        )
        body = record.render()
        comments = [{"body": body, "created_at": "2026-08-21T00:00:00Z"}]
        assert parse_from_comments(comments) == record

    def test_rendered_body_contains_marker(self):
        record = OutcomeRecord(result="done", issue=1, pr=2)
        assert OUTCOME_MARKER in record.render()

    def test_legacy_record_without_read_evidence_parses_as_unavailable(self):
        body = f"{OUTCOME_MARKER}\n```json\n" '{"result": "done", "issue": 1}\n```\n'
        record = parse_from_comments([{"body": body}])
        assert record is not None
        assert record.read_evidence is None

    def test_explicit_empty_read_evidence_round_trips(self):
        evidence_payload = read_evidence_to_dict(EMPTY_DECLARATION)
        record = OutcomeRecord(result="done", issue=10, read_evidence=EMPTY_DECLARATION)
        body = record.render()
        assert (
            json.loads(
                body.split("```json\n", maxsplit=1)[1].split("\n```", maxsplit=1)[0]
            )["read_evidence"]
            == evidence_payload
        )
        assert parse_from_comments([{"body": body}]) == record
        assert record.read_evidence.declared_reads == ()

    @pytest.mark.parametrize("read_evidence", [None, [], {}, {"schema": "invalid"}])
    def test_invalid_read_evidence_payload_is_rejected(self, read_evidence):
        payload = {
            "result": "done",
            "issue": 1,
            "read_evidence": read_evidence,
        }
        body = f"{OUTCOME_MARKER}\n```json\n{json.dumps(payload)}\n```\n"
        assert parse_from_comments([{"body": body}]) is None

    def test_non_done_outcome_cannot_contain_read_evidence(self):
        for result, reason in (("not-needed", None), ("blocked", "base-branch-red")):
            with pytest.raises(ValueError, match="only valid for done"):
                OutcomeRecord(
                    result=result,
                    issue=1,
                    reason=reason,
                    read_evidence=EMPTY_DECLARATION,
                )

    def test_missing_read_evidence_is_omitted_when_rendered(self):
        record = OutcomeRecord(result="not-needed", issue=1)
        assert '"read_evidence"' not in record.render()


class TestParseFromCommentsLatestWins:
    def test_picks_comment_with_max_created_at(self):
        older = OutcomeRecord(result="blocked", issue=1, reason="base-branch-red")
        newer = OutcomeRecord(result="done", issue=1, pr=2)
        comments = [
            {"body": older.render(), "created_at": "2026-08-20T00:00:00Z"},
            {"body": newer.render(), "created_at": "2026-08-21T00:00:00Z"},
        ]
        assert parse_from_comments(comments) == newer

    def test_order_in_list_does_not_matter(self):
        older = OutcomeRecord(result="blocked", issue=1, reason="base-branch-red")
        newer = OutcomeRecord(result="done", issue=1, pr=2)
        comments = [
            {"body": newer.render(), "created_at": "2026-08-21T00:00:00Z"},
            {"body": older.render(), "created_at": "2026-08-20T00:00:00Z"},
        ]
        assert parse_from_comments(comments) == newer

    def test_latest_record_keeps_its_read_evidence(self):
        older = OutcomeRecord(result="done", issue=1, pr=2)
        newer = OutcomeRecord(
            result="done", issue=1, pr=2, read_evidence=EMPTY_DECLARATION
        )
        comments = [
            {"body": older.render(), "created_at": "2026-08-20T00:00:00Z"},
            {"body": newer.render(), "created_at": "2026-08-21T00:00:00Z"},
        ]
        assert parse_from_comments(comments) == newer


class TestParseFromCommentsFailClosed:
    def test_no_comments_returns_none(self):
        assert parse_from_comments([]) is None

    def test_no_marker_returns_none(self):
        comments = [{"body": "just a regular comment", "created_at": "x"}]
        assert parse_from_comments(comments) is None

    def test_marker_without_fence_returns_none(self):
        comments = [{"body": f"{OUTCOME_MARKER}\nno json here", "created_at": "x"}]
        assert parse_from_comments(comments) is None

    def test_malformed_json_returns_none(self):
        body = f'{OUTCOME_MARKER}\n```json\n{{"result": "done",\n```\n'
        comments = [{"body": body, "created_at": "x"}]
        assert parse_from_comments(comments) is None

    def test_unclosed_fence_returns_none(self):
        body = f'{OUTCOME_MARKER}\n```json\n{{"result": "done", "issue": 1}}\n'
        comments = [{"body": body, "created_at": "x"}]
        assert parse_from_comments(comments) is None

    def test_json_array_instead_of_object_returns_none(self):
        body = f"{OUTCOME_MARKER}\n```json\n[1, 2, 3]\n```\n"
        comments = [{"body": body, "created_at": "x"}]
        assert parse_from_comments(comments) is None

    def test_invalid_result_value_returns_none(self):
        body = f'{OUTCOME_MARKER}\n```json\n{{"result": "maybe", "issue": 1}}\n```\n'
        comments = [{"body": body, "created_at": "x"}]
        assert parse_from_comments(comments) is None

    def test_missing_issue_returns_none(self):
        body = f'{OUTCOME_MARKER}\n```json\n{{"result": "done"}}\n```\n'
        comments = [{"body": body, "created_at": "x"}]
        assert parse_from_comments(comments) is None

    def test_blocked_without_reason_returns_none(self):
        body = f'{OUTCOME_MARKER}\n```json\n{{"result": "blocked", "issue": 1}}\n```\n'
        comments = [{"body": body, "created_at": "x"}]
        assert parse_from_comments(comments) is None

    def test_blocked_with_unknown_reason_preserves_original_reason(self):
        body = (
            f"{OUTCOME_MARKER}\n```json\n"
            '{"result": "blocked", "issue": 1, "reason": "flaky-network"}\n```\n'
        )
        comments = [{"body": body, "created_at": "x"}]
        record = parse_from_comments(comments)
        assert record is not None
        assert record.result == "blocked"
        assert record.reason == "flaky-network"

    def test_blocked_with_review_timeout_round_trips(self):
        record = OutcomeRecord(
            result="blocked",
            issue=1,
            pr=456,
            reason="review-timeout",
            review=ReviewSummary(bot="claude", rounds=1, verdict="timeout"),
            attempt=1,
        )
        parsed = parse_from_comments([{"body": record.render(), "created_at": "x"}])
        assert parsed == record

    def test_non_blocked_with_unknown_reason_returns_none(self):
        body_done = (
            f"{OUTCOME_MARKER}\n```json\n"
            '{"result": "done", "issue": 1, "pr": 2, "reason": "unknown-reason"}\n```\n'
        )
        assert parse_from_comments([{"body": body_done, "created_at": "x"}]) is None
        body_not_needed = (
            f"{OUTCOME_MARKER}\n```json\n"
            '{"result": "not-needed", "issue": 1, "reason": "unknown-reason"}\n```\n'
        )
        assert (
            parse_from_comments([{"body": body_not_needed, "created_at": "x"}]) is None
        )

    def test_non_blocked_with_valid_reason_is_accepted(self):
        body = (
            f"{OUTCOME_MARKER}\n```json\n"
            '{"result": "not-needed", "issue": 1, "reason": "review-timeout"}\n```\n'
        )
        record = parse_from_comments([{"body": body, "created_at": "x"}])
        assert record is not None
        assert record.result == "not-needed"
        assert record.reason == "review-timeout"

    def test_is_known_reason(self):
        from orchestune.outcome_record import (
            REASON_BASE_BRANCH_RED,
            REASON_REVIEW_TIMEOUT,
            is_known_reason,
        )

        assert is_known_reason(REASON_BASE_BRANCH_RED) is True
        assert is_known_reason(REASON_REVIEW_TIMEOUT) is True
        assert is_known_reason("flaky-network") is False
        assert is_known_reason(None) is False

    def test_reason_sanitization_and_length_limit(self):
        long_reason = "a" * 150
        body = (
            f"{OUTCOME_MARKER}\n```json\n"
            f'{{"result": "blocked", "issue": 1, "reason": "bad\\n\\rcontrol\\t  {long_reason}"}}\n```\n'
        )
        comments = [{"body": body, "created_at": "x"}]
        record = parse_from_comments(comments)
        assert record is not None
        assert "\n" not in record.reason
        assert "\r" not in record.reason
        assert "\t" not in record.reason
        assert len(record.reason) <= 100

    def test_bool_issue_value_rejected(self):
        """`bool`はPythonでは`int`のサブクラスであり、issue=Trueがissue=1として
        誤って受理されるのを防ぐ。"""
        body = f'{OUTCOME_MARKER}\n```json\n{{"result": "done", "issue": true}}\n```\n'
        comments = [{"body": body, "created_at": "x"}]
        assert parse_from_comments(comments) is None

    def test_non_string_comment_body_is_skipped_not_raised(self):
        comments = [{"body": None, "created_at": "x"}]
        assert parse_from_comments(comments) is None

    def test_comment_missing_body_key_is_skipped_not_raised(self):
        comments = [{"created_at": "x"}]
        assert parse_from_comments(comments) is None

    def test_duplicate_marker_in_single_comment_does_not_raise(self):
        record = OutcomeRecord(result="done", issue=1, pr=2)
        body = record.render() + "\n" + record.render()
        comments = [{"body": body, "created_at": "x"}]
        # 例外を送出しないことが主な要件。マーカー重複時にどちらのレコードが
        # 採用されるかは規定しない。
        result = parse_from_comments(comments)
        assert result is None or result == record

    def test_falsy_review_value_is_rejected_not_treated_as_missing(self):
        """`data.get('review') or {}`のような書き方は、`review: false`のような
        falsyだが存在する不正値を「キー欠如」と誤認してしまう。それを防ぐ回帰
        テスト。"""
        body = f'{OUTCOME_MARKER}\n```json\n{{"result": "done", "issue": 1, "review": false}}\n```\n'
        comments = [{"body": body, "created_at": "x"}]
        assert parse_from_comments(comments) is None

    def test_falsy_baseline_regressions_value_is_rejected_not_treated_as_missing(
        self,
    ):
        body = (
            f"{OUTCOME_MARKER}\n```json\n"
            '{"result": "done", "issue": 1, "baseline_regressions": 0}\n```\n'
        )
        comments = [{"body": body, "created_at": "x"}]
        assert parse_from_comments(comments) is None

    def test_invalid_comment_among_valid_ones_is_ignored(self):
        valid = OutcomeRecord(result="done", issue=1, pr=2)
        comments = [
            {"body": "no marker here", "created_at": "2026-08-21T00:00:00Z"},
            {"body": valid.render(), "created_at": "2026-08-20T00:00:00Z"},
        ]
        assert parse_from_comments(comments) == valid


class TestParseFromCommentsSinceFilter:
    def test_ignores_comments_before_since_timestamp(self):
        # 2026-08-20T00:00:00Z is timestamp 1787184000.0
        # 2026-08-21T00:00:00Z is timestamp 1787270400.0
        # 2026-08-22T00:00:00Z is timestamp 1787356800.0
        stale_record = OutcomeRecord(result="not-needed", issue=1)
        fresh_record = OutcomeRecord(result="done", issue=1, pr=2)
        comments = [
            {"body": stale_record.render(), "created_at": "2026-08-20T00:00:00Z"},
            {"body": fresh_record.render(), "created_at": "2026-08-22T00:00:00Z"},
        ]
        # since = 2026-08-21T00:00:00Z -> excludes stale_record
        since_ts = 1787270400.0
        assert parse_from_comments(comments, since=since_ts) == fresh_record

    def test_returns_none_if_all_comments_are_stale(self):
        stale_record = OutcomeRecord(result="done", issue=1, pr=2)
        comments = [
            {"body": stale_record.render(), "created_at": "2026-08-20T00:00:00Z"}
        ]
        since_ts = 1787270400.0  # 2026-08-21T00:00:00Z
        assert parse_from_comments(comments, since=since_ts) is None

    def test_unparseable_timestamp_is_not_filtered(self):
        record = OutcomeRecord(result="done", issue=1, pr=2)
        comments = [{"body": record.render(), "created_at": "invalid-timestamp"}]
        since_ts = 1787270400.0
        assert parse_from_comments(comments, since=since_ts) == record


class TestParseFromCommentsTypeNormalization:
    def test_string_integer_issue_and_pr_normalized(self):
        body = f'{OUTCOME_MARKER}\n```json\n{{"result": "done", "issue": "548", "pr": "560"}}\n```\n'
        comments = [{"body": body, "created_at": "2026-08-21T00:00:00Z"}]
        record = parse_from_comments(comments)
        assert record == OutcomeRecord(result="done", issue=548, pr=560)

    def test_hash_prefixed_issue_and_pr_normalized(self):
        body = f'{OUTCOME_MARKER}\n```json\n{{"result": "done", "issue": "#548", "pr": "#560"}}\n```\n'
        comments = [{"body": body, "created_at": "2026-08-21T00:00:00Z"}]
        record = parse_from_comments(comments)
        assert record == OutcomeRecord(result="done", issue=548, pr=560)

    def test_whitespace_around_issue_and_pr_normalized(self):
        body = f'{OUTCOME_MARKER}\n```json\n{{"result": "done", "issue": " #548 ", "pr": " 560 "}}\n```\n'
        comments = [{"body": body, "created_at": "2026-08-21T00:00:00Z"}]
        record = parse_from_comments(comments)
        assert record == OutcomeRecord(result="done", issue=548, pr=560)

    def test_string_attempt_and_rounds_normalized(self):
        body = (
            f"{OUTCOME_MARKER}\n```json\n"
            '{"result": "done", "issue": 548, "pr": 560, "attempt": "2", "review": {"rounds": "3", "verdict": "lgtm"}}\n```\n'
        )
        comments = [{"body": body, "created_at": "2026-08-21T00:00:00Z"}]
        record = parse_from_comments(comments)
        assert record == OutcomeRecord(
            result="done",
            issue=548,
            pr=560,
            attempt=2,
            review=ReviewSummary(rounds=3, verdict="lgtm"),
        )

    def test_invalid_string_integers_fail_closed(self):
        for invalid_issue in ("abc", "#abc", "12a", "", " ", "#", "-1", "12.34"):
            body = f'{OUTCOME_MARKER}\n```json\n{{"result": "done", "issue": "{invalid_issue}", "pr": 1}}\n```\n'
            comments = [{"body": body, "created_at": "2026-08-21T00:00:00Z"}]
            assert (
                parse_from_comments(comments) is None
            ), f"Expected {invalid_issue} to be rejected"

    def test_float_issue_fails_closed(self):
        body = f'{OUTCOME_MARKER}\n```json\n{{"result": "done", "issue": 12.34, "pr": 1}}\n```\n'
        comments = [{"body": body, "created_at": "2026-08-21T00:00:00Z"}]
        assert parse_from_comments(comments) is None


class TestIdentityFieldsRoundTrip:
    """#998: `claim_id`/`head_sha`/`completion_id`はIssue正本の同一作業試行識別子。"""

    def test_full_identity_fields_round_trip(self):
        record = OutcomeRecord(
            result="blocked",
            issue=548,
            reason="base-branch-red",
            attempt=2,
            claim_id="claim-abc123",
            head_sha="deadbeef",
            completion_id="completion-xyz",
        )
        body = record.render()
        comments = [{"body": body, "created_at": "2026-08-21T00:00:00Z"}]
        assert parse_from_comments(comments) == record

    def test_identity_fields_default_to_none_and_omitting_them_is_valid(self):
        body = f'{OUTCOME_MARKER}\n```json\n{{"result": "done", "issue": 1}}\n```\n'
        comments = [{"body": body, "created_at": "x"}]
        record = parse_from_comments(comments)
        assert record is not None
        assert record.claim_id is None
        assert record.head_sha is None
        assert record.completion_id is None

    def test_non_string_identity_fields_are_rejected(self):
        for field_name in ("claim_id", "head_sha", "completion_id"):
            body = (
                f"{OUTCOME_MARKER}\n```json\n"
                f'{{"result": "done", "issue": 1, "{field_name}": 123}}\n```\n'
            )
            comments = [{"body": body, "created_at": "x"}]
            assert (
                parse_from_comments(comments) is None
            ), f"Expected non-string {field_name} to be rejected"


class TestOutcomeLookupResult:
    def test_found_state_carries_the_record(self):
        record = OutcomeRecord(result="done", issue=1, pr=2)
        result = OutcomeLookupResult(state=OutcomeLookupState.FOUND, record=record)
        assert result.state is OutcomeLookupState.FOUND
        assert result.record == record

    def test_absent_and_unknown_states_carry_no_record(self):
        absent = OutcomeLookupResult(state=OutcomeLookupState.ABSENT)
        unknown = OutcomeLookupResult(state=OutcomeLookupState.UNKNOWN)
        assert absent.record is None
        assert unknown.record is None
        assert absent.state is not unknown.state


class TestCalculateBlockedAttempt:
    """#998: Issueコメント履歴からbase-branch-redの連続attemptを算出する。
    旧PRコメント・旧形式（identityフィールド欠如）レコードは対象外。
    """

    def _blocked_comment(
        self,
        *,
        attempt: int,
        claim_id: str,
        head_sha: str,
        created_at: str,
        issue: int = 1,
    ) -> dict:
        record = OutcomeRecord(
            result="blocked",
            issue=issue,
            reason="base-branch-red",
            attempt=attempt,
            claim_id=claim_id,
            head_sha=head_sha,
        )
        return {"body": record.render(), "created_at": created_at}

    def test_first_attempt_with_no_history_is_one(self):
        assert (
            calculate_blocked_attempt(
                [], issue_number=1, claim_id="claim-a", head_sha="sha-a"
            )
            == 1
        )

    def test_new_claim_and_head_sha_increments_prior_attempt(self):
        comments = [
            self._blocked_comment(
                attempt=1,
                claim_id="claim-a",
                head_sha="sha-a",
                created_at="2026-08-20T00:00:00Z",
            )
        ]
        assert (
            calculate_blocked_attempt(
                comments, issue_number=1, claim_id="claim-b", head_sha="sha-b"
            )
            == 2
        )

    def test_retransmission_of_same_claim_and_head_sha_does_not_increment(self):
        comments = [
            self._blocked_comment(
                attempt=2,
                claim_id="claim-a",
                head_sha="sha-a",
                created_at="2026-08-20T00:00:00Z",
            )
        ]
        assert (
            calculate_blocked_attempt(
                comments, issue_number=1, claim_id="claim-a", head_sha="sha-a"
            )
            == 2
        )

    def test_legacy_record_without_identity_fields_is_excluded(self):
        legacy = OutcomeRecord(
            result="blocked", issue=1, reason="base-branch-red", attempt=5
        )
        comments = [{"body": legacy.render(), "created_at": "2026-08-20T00:00:00Z"}]
        assert (
            calculate_blocked_attempt(
                comments, issue_number=1, claim_id="claim-a", head_sha="sha-a"
            )
            == 1
        )

    def test_records_for_other_issues_are_excluded(self):
        comments = [
            self._blocked_comment(
                attempt=7,
                claim_id="claim-a",
                head_sha="sha-a",
                created_at="2026-08-20T00:00:00Z",
                issue=999,
            )
        ]
        assert (
            calculate_blocked_attempt(
                comments, issue_number=1, claim_id="claim-b", head_sha="sha-b"
            )
            == 1
        )

    def test_non_blocked_or_non_base_branch_red_records_are_excluded(self):
        done = OutcomeRecord(
            result="done", issue=1, claim_id="claim-a", head_sha="sha-a"
        )
        review_timeout = OutcomeRecord(
            result="blocked",
            issue=1,
            reason="review-timeout",
            attempt=9,
            claim_id="claim-a",
            head_sha="sha-a",
        )
        comments = [
            {"body": done.render(), "created_at": "2026-08-20T00:00:00Z"},
            {"body": review_timeout.render(), "created_at": "2026-08-20T00:00:01Z"},
        ]
        assert (
            calculate_blocked_attempt(
                comments, issue_number=1, claim_id="claim-b", head_sha="sha-b"
            )
            == 1
        )

    def test_uses_the_highest_qualifying_attempt_regardless_of_comment_order(self):
        comments = [
            self._blocked_comment(
                attempt=1,
                claim_id="claim-a",
                head_sha="sha-a",
                created_at="2026-08-20T00:00:00Z",
            ),
            self._blocked_comment(
                attempt=2,
                claim_id="claim-b",
                head_sha="sha-b",
                created_at="2026-08-21T00:00:00Z",
            ),
        ]
        assert (
            calculate_blocked_attempt(
                comments, issue_number=1, claim_id="claim-c", head_sha="sha-c"
            )
            == 3
        )

    def test_delayed_retry_of_a_superseded_attempt_is_not_treated_as_retransmission(
        self,
    ):
        """Codexレビュー(#1015 round3 P2) Reproducer: 「再送は最新の対象
        レコードとだけ比較する」契約を、`qualifying`の中の任意の過去レコード
        と比較する実装にしてしまうと、遅延到着した古い試行の再送が最新扱い
        されてしまう。(claim-a, sha-1, attempt=1)の後に(claim-a, sha-2,
        attempt=2)へ進んだ状態で、sha-1への遅延再送は「再送」ではなく
        「新しい試行」として扱われ、次のattemptは3になるべき。"""
        comments = [
            self._blocked_comment(
                attempt=1,
                claim_id="claim-a",
                head_sha="sha-1",
                created_at="2026-08-20T00:00:00Z",
            ),
            self._blocked_comment(
                attempt=2,
                claim_id="claim-a",
                head_sha="sha-2",
                created_at="2026-08-21T00:00:00Z",
            ),
        ]
        assert (
            calculate_blocked_attempt(
                comments, issue_number=1, claim_id="claim-a", head_sha="sha-1"
            )
            == 3
        )


class TestFindChildOutcomeRecord:
    def test_identifies_child_by_issue_and_optional_pr(self):
        rec_no_pr = OutcomeRecord(result="done", issue=10)
        rec_pr = OutcomeRecord(result="done", issue=10, pr=20)

        assert identifies_child(rec_no_pr, 10) is True
        assert identifies_child(rec_no_pr, 99) is False
        assert identifies_child(rec_no_pr, 10, pr_number=20) is True

        assert identifies_child(rec_pr, 10, pr_number=20) is True
        assert identifies_child(rec_pr, 10, pr_number=99) is False
        assert identifies_child(rec_pr, 10, pr_number=None) is True

    def test_find_child_outcome_record_picks_latest_matching(self):
        r1 = OutcomeRecord(result="done", issue=10, head_sha="sha-1")
        r_other = OutcomeRecord(result="done", issue=99, head_sha="sha-other")
        r2 = OutcomeRecord(result="done", issue=10, head_sha="sha-2")

        comments = [
            {"body": r1.render(), "created_at": "2026-08-01T00:00:00Z"},
            {"body": r_other.render(), "created_at": "2026-08-02T00:00:00Z"},
            {"body": r2.render(), "created_at": "2026-08-03T00:00:00Z"},
        ]

        found = find_child_outcome_record(comments, 10)
        assert found == r2

    def test_find_child_outcome_record_returns_none_when_no_match(self):
        r = OutcomeRecord(result="done", issue=99)
        comments = [{"body": r.render(), "created_at": "2026-08-01T00:00:00Z"}]
        assert find_child_outcome_record(comments, 10) is None


class TestPostLimitFollowupAndReviewCoversHead:
    def test_post_limit_followup_roundtrip_and_none_omission(self):
        plain = ReviewSummary(
            bot="codex", rounds=5, verdict="pass", reviewed_head_sha="a" * 40
        )
        assert "post_limit_followup_issue" not in plain.to_dict()

        with_followup = ReviewSummary(
            bot="codex",
            rounds=5,
            verdict="pass",
            reviewed_head_sha="a" * 40,
            post_limit_followup_issue=2253,
        )
        assert with_followup.to_dict()["post_limit_followup_issue"] == 2253
        record = OutcomeRecord(
            result="done", issue=2252, pr=2260, head_sha="b" * 40, review=with_followup
        )
        parsed = parse_from_comments([{"body": record.render()}])
        assert parsed == record
        assert parsed is not None
        assert parsed.review.post_limit_followup_issue == 2253

    @pytest.mark.parametrize(
        "bad_value", [True, False, 0, -1, 1.5, "2253", "#2253", [], {}]
    )
    def test_post_limit_followup_rejects_invalid_values(self, bad_value):
        payload = {
            "result": "done",
            "issue": 2252,
            "review": {
                "bot": "codex",
                "rounds": 5,
                "verdict": "pass",
                "reviewed_head_sha": "a" * 40,
                "post_limit_followup_issue": bad_value,
            },
        }
        body = f"<!-- orchestune:outcome -->\n```json\n{json.dumps(payload)}\n```"
        assert parse_from_comments([{"body": body}]) is None

    def test_review_covers_head_boundaries(self):
        r5_sha = "a" * 40
        new_sha = "b" * 40
        assert (
            review_covers_head(ReviewSummary(reviewed_head_sha=r5_sha), r5_sha) is True
        )
        assert (
            review_covers_head(ReviewSummary(reviewed_head_sha=r5_sha), None) is False
        )
        assert review_covers_head(ReviewSummary(reviewed_head_sha=""), "") is False

        valid_post_limit = ReviewSummary(
            bot="codex",
            rounds=5,
            verdict="pass",
            reviewed_head_sha=r5_sha,
            post_limit_followup_issue=2253,
        )
        assert review_covers_head(valid_post_limit, new_sha) is True
        assert (
            review_covers_head(
                ReviewSummary(
                    bot="codex",
                    rounds=4,
                    verdict="pass",
                    reviewed_head_sha=r5_sha,
                    post_limit_followup_issue=2253,
                ),
                new_sha,
            )
            is False
        )
        assert (
            review_covers_head(
                ReviewSummary(
                    bot="codex",
                    rounds=5,
                    verdict="skipped",
                    reviewed_head_sha=r5_sha,
                    post_limit_followup_issue=2253,
                ),
                new_sha,
            )
            is False
        )
        assert (
            review_covers_head(
                ReviewSummary(
                    bot="codex",
                    rounds=5,
                    verdict=None,
                    reviewed_head_sha=r5_sha,
                    post_limit_followup_issue=2253,
                ),
                new_sha,
            )
            is False
        )
        assert (
            review_covers_head(
                ReviewSummary(
                    bot="codex",
                    rounds=5,
                    verdict="pass",
                    reviewed_head_sha=None,
                    post_limit_followup_issue=2253,
                ),
                new_sha,
            )
            is False
        )
        assert (
            review_covers_head(
                ReviewSummary(
                    bot="codex",
                    rounds=5,
                    verdict="pass",
                    reviewed_head_sha="",
                    post_limit_followup_issue=2253,
                ),
                new_sha,
            )
            is False
        )
        assert (
            review_covers_head(
                ReviewSummary(
                    bot="codex",
                    rounds=5,
                    verdict="pass",
                    reviewed_head_sha=r5_sha,
                    post_limit_followup_issue=None,
                ),
                new_sha,
            )
            is False
        )
        assert (
            review_covers_head(
                ReviewSummary(
                    bot="codex",
                    rounds=5,
                    verdict="pass",
                    reviewed_head_sha=r5_sha,
                    post_limit_followup_issue=0,
                ),
                new_sha,
            )
            is False
        )
        assert (
            review_covers_head(
                ReviewSummary(
                    bot="codex",
                    rounds=True,
                    verdict="pass",
                    reviewed_head_sha=r5_sha,
                    post_limit_followup_issue=2253,
                ),
                new_sha,
            )
            is False
        )


class TestOutcomeSummaryLine:
    def test_render_prepends_human_summary_with_head_and_reason(self):
        done_rec = OutcomeRecord(
            result="done",
            issue=2272,
            pr=2275,
            head_sha="abcdef1234567890" + "0" * 24,
        )
        done_body = done_rec.render()
        done_lines = done_body.splitlines()
        assert done_lines[0] == (
            "📋 Orchestune outcome: result=done (issue=#2272, head=abcdef123456)"
        )
        assert done_lines[1] == OUTCOME_MARKER
        assert parse_from_comments([{"body": done_body}]) == done_rec

        blocked_rec = OutcomeRecord(
            result="blocked",
            issue=2272,
            reason="base-branch-red",
        )
        blocked_lines = blocked_rec.render().splitlines()
        assert blocked_lines[0] == (
            "📋 Orchestune outcome: result=blocked "
            "(issue=#2272, reason=base-branch-red)"
        )
        assert blocked_lines[1] == OUTCOME_MARKER
        assert parse_from_comments([{"body": blocked_rec.render()}]) == blocked_rec

        not_needed_rec = OutcomeRecord(result="not-needed", issue=2272)
        assert not_needed_rec.render().splitlines()[0] == (
            "📋 Orchestune outcome: result=not-needed (issue=#2272)"
        )

    def test_render_sanitizes_html_markers_and_newlines_in_summary(self):
        rec = OutcomeRecord(
            result="blocked",
            issue=2272,
            reason="bad\n<!-- orchestune:outcome -->\r-->reason",
            head_sha="abc\n<!--x-->123456",
        )
        rendered = rec.render()
        first_line = rendered.splitlines()[0]
        assert "<!--" not in first_line
        assert "-->" not in first_line
        assert "\n" not in first_line
        assert "\r" not in first_line
        assert rendered.splitlines()[1] == OUTCOME_MARKER
        parsed = parse_from_comments([{"body": rendered}])
        assert parsed is not None
        assert parsed.result == "blocked"
        assert parsed.issue == 2272

    def test_parse_accepts_legacy_marker_only_comment(self):
        payload = {"result": "done", "issue": 2272, "head_sha": "a" * 40}
        legacy_body = f"{OUTCOME_MARKER}\n```json\n{json.dumps(payload)}\n```\n"
        parsed = parse_from_comments([{"body": legacy_body}])
        assert parsed is not None
        assert parsed.result == "done"
        assert parsed.issue == 2272
        assert parsed.head_sha == "a" * 40

    def test_render_outputs_table_and_folded_json_and_roundtrips(self):
        rec = OutcomeRecord(
            result="done",
            issue=2303,
            pr=99,
            attempt=2,
            head_sha="b" * 40,
            ci="pass",
            review=ReviewSummary(bot="codex", rounds=1, verdict="pass"),
        )
        rendered = rec.render()
        assert (
            "| result | issue | pr | attempt | head_sha | ci | review | reason |"
            in rendered
        )
        assert "<details><summary>Machine-readable payload (JSON)</summary>" in rendered
        parsed = parse_from_comments([{"body": rendered}])
        assert parsed == rec
        assert parse_from_comments([{"body": rec.render_legacy()}]) == rec
