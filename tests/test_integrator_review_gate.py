"""Unit tests for pure child review gate decision logic and GitHub lookup."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from orchestune.integrator.review_gate import (
    ChildReviewGateFailure,
    ChildReviewGateInput,
    compute_review_gate_digest,
    decide_child_review_gate,
    fetch_child_review_gate_outcome,
    format_child_review_gate_escalation_comment,
    has_matching_review_gate_comment,
    parse_child_review_gate_digest,
)
from orchestune.outcome_record import (
    OutcomeLookupResult,
    OutcomeLookupState,
    OutcomeRecord,
    ReviewSummary,
)


def _make_pass_record(
    issue: int, sha: str = "a" * 40, bot: str = "claude", rounds: int = 1
) -> OutcomeRecord:
    return OutcomeRecord(
        result="done",
        issue=issue,
        pr=100 + issue,
        head_sha=sha,
        review=ReviewSummary(
            bot=bot,
            rounds=rounds,
            verdict="pass",
            reviewed_head_sha=sha,
        ),
    )


class TestDecideChildReviewGatePure:
    """decide_child_review_gate must evaluate all children and fail closed on any discrepancy."""

    def test_single_child_all_pass(self):
        sha = "1" * 40
        record = _make_pass_record(10, sha)
        inputs = [
            ChildReviewGateInput(
                issue_number=10,
                subtask_id="task-1",
                expected_commit_oid=sha,
                lookup_result=OutcomeLookupResult(OutcomeLookupState.FOUND, record),
            )
        ]
        decision = decide_child_review_gate(inputs)
        assert decision.passed is True
        assert decision.failures == ()
        assert decision.digest == ""

    def test_multiple_children_all_pass(self):
        sha1 = "1" * 40
        sha2 = "2" * 40
        inputs = [
            ChildReviewGateInput(
                issue_number=10,
                subtask_id="task-1",
                expected_commit_oid=sha1,
                lookup_result=OutcomeLookupResult(
                    OutcomeLookupState.FOUND, _make_pass_record(10, sha1)
                ),
            ),
            ChildReviewGateInput(
                issue_number=20,
                subtask_id="task-2",
                expected_commit_oid=sha2,
                lookup_result=OutcomeLookupResult(
                    OutcomeLookupState.FOUND, _make_pass_record(20, sha2)
                ),
            ),
        ]
        decision = decide_child_review_gate(inputs)
        assert decision.passed is True
        assert decision.failures == ()

    def test_failure_legacy(self):
        """ReviewSummary with verdict=None is classified as 'legacy'."""
        sha = "1" * 40
        record = OutcomeRecord(
            result="done",
            issue=10,
            head_sha=sha,
            review=ReviewSummary(bot="claude", verdict=None),
        )
        inputs = [
            ChildReviewGateInput(
                issue_number=10,
                subtask_id="task-1",
                expected_commit_oid=sha,
                lookup_result=OutcomeLookupResult(OutcomeLookupState.FOUND, record),
            )
        ]
        decision = decide_child_review_gate(inputs)
        assert decision.passed is False
        assert decision.failures == (
            ChildReviewGateFailure(
                issue_number=10,
                reason="legacy",
                subtask_id="task-1",
                expected_sha=sha,
                actual_sha=sha,
                actual_verdict=None,
            ),
        )
        assert decision.digest != ""

    def test_failure_skipped(self):
        """ReviewSummary with verdict='skipped' is classified as 'skipped'."""
        sha = "1" * 40
        record = OutcomeRecord(
            result="done",
            issue=10,
            head_sha=sha,
            review=ReviewSummary(bot="skip", verdict="skipped", reviewed_head_sha=sha),
        )
        inputs = [
            ChildReviewGateInput(
                issue_number=10,
                subtask_id="task-1",
                expected_commit_oid=sha,
                lookup_result=OutcomeLookupResult(OutcomeLookupState.FOUND, record),
            )
        ]
        decision = decide_child_review_gate(inputs)
        assert decision.passed is False
        assert decision.failures == (
            ChildReviewGateFailure(
                issue_number=10,
                reason="skipped",
                subtask_id="task-1",
                expected_sha=sha,
                actual_sha=sha,
                actual_verdict="skipped",
            ),
        )

    def test_failure_not_pass_verdict(self):
        """Verdict other than 'pass' or 'skipped' (e.g. 'fail', 'changes_requested') is classified as 'not_pass'."""
        sha = "1" * 40
        record = OutcomeRecord(
            result="done",
            issue=10,
            head_sha=sha,
            review=ReviewSummary(
                bot="claude", verdict="changes_requested", reviewed_head_sha=sha
            ),
        )
        inputs = [
            ChildReviewGateInput(
                issue_number=10,
                subtask_id="task-1",
                expected_commit_oid=sha,
                lookup_result=OutcomeLookupResult(OutcomeLookupState.FOUND, record),
            )
        ]
        decision = decide_child_review_gate(inputs)
        assert decision.passed is False
        assert decision.failures == (
            ChildReviewGateFailure(
                issue_number=10,
                reason="not_pass",
                subtask_id="task-1",
                expected_sha=sha,
                actual_sha=sha,
                actual_verdict="changes_requested",
            ),
        )

    def test_failure_not_pass_result_not_done(self):
        """result != 'done' is classified as 'not_pass'."""
        sha = "1" * 40
        record = OutcomeRecord(
            result="blocked",
            issue=10,
            head_sha=sha,
            reason="base-branch-red",
            review=ReviewSummary(bot="claude", verdict="pass", reviewed_head_sha=sha),
        )
        inputs = [
            ChildReviewGateInput(
                issue_number=10,
                subtask_id="task-1",
                expected_commit_oid=sha,
                lookup_result=OutcomeLookupResult(OutcomeLookupState.FOUND, record),
            )
        ]
        decision = decide_child_review_gate(inputs)
        assert decision.passed is False
        assert decision.failures == (
            ChildReviewGateFailure(
                issue_number=10,
                reason="not_pass",
                subtask_id="task-1",
                expected_sha=sha,
                actual_sha=sha,
                actual_verdict="pass",
            ),
        )

    def test_failure_sha_mismatch_reviewed_head_sha(self):
        """reviewed_head_sha does not match expected_commit_oid."""
        sha_expected = "1" * 40
        sha_reviewed = "2" * 40
        record = OutcomeRecord(
            result="done",
            issue=10,
            head_sha=sha_expected,
            review=ReviewSummary(
                bot="claude", verdict="pass", reviewed_head_sha=sha_reviewed
            ),
        )
        inputs = [
            ChildReviewGateInput(
                issue_number=10,
                subtask_id="task-1",
                expected_commit_oid=sha_expected,
                lookup_result=OutcomeLookupResult(OutcomeLookupState.FOUND, record),
            )
        ]
        decision = decide_child_review_gate(inputs)
        assert decision.passed is False
        assert decision.failures == (
            ChildReviewGateFailure(
                issue_number=10,
                reason="sha_mismatch",
                subtask_id="task-1",
                expected_sha=sha_expected,
                actual_sha=sha_reviewed,
                actual_verdict="pass",
            ),
        )

    def test_failure_sha_mismatch_head_sha(self):
        """head_sha does not match expected_commit_oid."""
        sha_expected = "1" * 40
        sha_head = "3" * 40
        record = OutcomeRecord(
            result="done",
            issue=10,
            head_sha=sha_head,
            review=ReviewSummary(
                bot="claude", verdict="pass", reviewed_head_sha=sha_expected
            ),
        )
        inputs = [
            ChildReviewGateInput(
                issue_number=10,
                subtask_id="task-1",
                expected_commit_oid=sha_expected,
                lookup_result=OutcomeLookupResult(OutcomeLookupState.FOUND, record),
            )
        ]
        decision = decide_child_review_gate(inputs)
        assert decision.passed is False
        assert decision.failures == (
            ChildReviewGateFailure(
                issue_number=10,
                reason="sha_mismatch",
                subtask_id="task-1",
                expected_sha=sha_expected,
                actual_sha=sha_head,
                actual_verdict="pass",
            ),
        )

    def test_failure_absent(self):
        """OutcomeLookupState.ABSENT is classified as 'absent'."""
        inputs = [
            ChildReviewGateInput(
                issue_number=10,
                subtask_id="task-1",
                expected_commit_oid="1" * 40,
                lookup_result=OutcomeLookupResult(OutcomeLookupState.ABSENT, None),
            )
        ]
        decision = decide_child_review_gate(inputs)
        assert decision.passed is False
        assert decision.failures == (
            ChildReviewGateFailure(
                issue_number=10,
                reason="absent",
                subtask_id="task-1",
                expected_sha="1" * 40,
            ),
        )

    def test_failure_lookup_unknown(self):
        """OutcomeLookupState.UNKNOWN is classified as 'lookup_unknown'."""
        inputs = [
            ChildReviewGateInput(
                issue_number=10,
                subtask_id="task-1",
                expected_commit_oid="1" * 40,
                lookup_result=OutcomeLookupResult(OutcomeLookupState.UNKNOWN, None),
            )
        ]
        decision = decide_child_review_gate(inputs)
        assert decision.passed is False
        assert decision.failures == (
            ChildReviewGateFailure(
                issue_number=10,
                reason="lookup_unknown",
                subtask_id="task-1",
                expected_sha="1" * 40,
            ),
        )

    def test_failure_found_state_without_record_is_absent(self):
        """FOUND with record=None must fail closed as 'absent', not crash."""
        inputs = [
            ChildReviewGateInput(
                issue_number=10,
                subtask_id="task-1",
                expected_commit_oid="1" * 40,
                lookup_result=OutcomeLookupResult(OutcomeLookupState.FOUND, None),
            )
        ]
        decision = decide_child_review_gate(inputs)
        assert decision.passed is False
        assert decision.failures == (
            ChildReviewGateFailure(
                issue_number=10,
                reason="absent",
                subtask_id="task-1",
                expected_sha="1" * 40,
            ),
        )


class TestDigestAndCommentFormatting:
    """Digest computation must be deterministic and comments must include restart instructions."""

    def test_digest_is_deterministic_and_order_independent(self):
        f1 = ChildReviewGateFailure(
            issue_number=10, reason="skipped", expected_sha="1" * 40
        )
        f2 = ChildReviewGateFailure(
            issue_number=20, reason="sha_mismatch", expected_sha="2" * 40
        )

        d1 = compute_review_gate_digest([f1, f2])
        d2 = compute_review_gate_digest([f2, f1])
        assert d1 == d2
        assert len(d1) == 64

    def test_digest_golden_value_pins_normalization(self):
        """The digest is persisted in GitHub comment markers; pin its format.

        Covers None issue/subtask/sha fallbacks and sort ordering. Any
        normalization change must update this value consciously (#2384).
        """
        failures = [
            ChildReviewGateFailure(
                issue_number=20,
                subtask_id="task-2",
                reason="sha_mismatch",
                expected_sha="2" * 40,
            ),
            ChildReviewGateFailure(
                issue_number=None, reason="integration_evidence_missing"
            ),
            ChildReviewGateFailure(
                issue_number=10, reason="skipped", expected_sha="1" * 40
            ),
            # issue 0 pins the None sort fallback below every real issue;
            # same-issue subtask pair pins the subtask sort fallback.
            ChildReviewGateFailure(
                issue_number=0, reason="absent", expected_sha="0" * 40
            ),
            ChildReviewGateFailure(
                issue_number=10,
                subtask_id="0-task",
                reason="absent",
                expected_sha="3" * 40,
            ),
        ]
        assert compute_review_gate_digest(failures) == (
            "1f73ee8c2b099964798d6002f4d28cc5da35a61c92970d383755685ad67dd8ce"
        )
        assert compute_review_gate_digest(list(reversed(failures))) == (
            "1f73ee8c2b099964798d6002f4d28cc5da35a61c92970d383755685ad67dd8ce"
        )

    def test_digest_differs_when_failure_set_differs(self):
        base = ChildReviewGateFailure(
            issue_number=10,
            subtask_id="task-1",
            reason="skipped",
            expected_sha="1" * 40,
        )
        digest = compute_review_gate_digest([base])
        variants = [
            ChildReviewGateFailure(
                issue_number=11,
                subtask_id="task-1",
                reason="skipped",
                expected_sha="1" * 40,
            ),
            ChildReviewGateFailure(
                issue_number=10,
                subtask_id="task-2",
                reason="skipped",
                expected_sha="1" * 40,
            ),
            ChildReviewGateFailure(
                issue_number=10,
                subtask_id="task-1",
                reason="not_pass",
                expected_sha="1" * 40,
            ),
            ChildReviewGateFailure(
                issue_number=10,
                subtask_id="task-1",
                reason="skipped",
                expected_sha="2" * 40,
            ),
            ChildReviewGateFailure(
                issue_number=10, reason="skipped", expected_sha="1" * 40
            ),
        ]
        for variant in variants:
            assert compute_review_gate_digest([variant]) != digest
        assert compute_review_gate_digest([base, variants[0]]) != digest

    def test_comment_formatting_contains_marker_and_digest(self):
        f1 = ChildReviewGateFailure(
            issue_number=10,
            subtask_id="task-a",
            reason="skipped",
            expected_sha="1" * 40,
        )
        f2 = ChildReviewGateFailure(
            issue_number=20,
            subtask_id="task-b",
            reason="sha_mismatch",
            expected_sha="2" * 40,
        )
        digest = compute_review_gate_digest([f1, f2])
        comment = format_child_review_gate_escalation_comment(
            failures=[f1, f2], digest=digest
        )

        assert f"<!-- orchestune:child-review-gate digest={digest} -->" in comment
        assert "#10" in comment
        assert "`task-a`" in comment
        assert "skipped" in comment
        assert "#20" in comment
        assert "`task-b`" in comment
        assert "sha_mismatch" in comment
        # Recovery guidance includes an explicit gate opt-out and pre-handoff review.
        assert "--child-review-gate off" in comment
        assert "再レビュー" in comment

    @pytest.mark.parametrize(
        "reason", ["legacy", "skipped", "not_pass", "sha_mismatch"]
    )
    def test_recovery_instruction_distinguishes_completion_handoff(self, reason):
        failure = ChildReviewGateFailure(issue_number=10, reason=reason)
        comment = format_child_review_gate_escalation_comment(
            [failure], compute_review_gate_digest([failure])
        )
        row = next(line for line in comment.splitlines() if line.startswith("| #10 |"))

        assert "handoff済み" in row
        assert "証跡の追加・差し替えはできません" in row
        assert "明示的に `--child-review-gate off`" in row
        assert "その実行のすべての子" in row
        assert "handoff前" in row
        assert "`complete` が拒否され、何も投稿されていない場合" in row
        assert "再レビュー・判断表の補完" in row
        assert "`orchestune agent complete --apply` を再実行" in row
        assert (
            "https://github.com/Saltmu/orchestune/blob/main/docs/ja/usage/dispatch-and-integration.md#25-子レビュー証跡ゲートと第2層セマンティックレビューゲート"
            in row
        )
        assert (
            "https://github.com/Saltmu/orchestune/blob/main/docs/en/usage/dispatch-and-integration.md#25-child-review-evidence-gate-and-layer-2-semantic-review-gate"
            in row
        )
        assert "§2.5" in row

    @pytest.mark.parametrize(
        ("reason", "instruction"),
        [
            (
                "absent",
                "子タスク完了時に `orchestune agent complete --apply` を実行してOutcome Recordを投稿してください。",
            ),
            (
                "lookup_unknown",
                "API障害等の一時的な問題の可能性があるため、ディスパッチまたは統合を再実行してください。",
            ),
            (
                "integration_evidence_missing",
                "統合証跡と子の対応を復旧して再実行してください。",
            ),
        ],
    )
    def test_other_recovery_instructions_are_preserved(self, reason, instruction):
        failure = ChildReviewGateFailure(issue_number=10, reason=reason)
        comment = format_child_review_gate_escalation_comment(
            [failure], compute_review_gate_digest([failure])
        )
        row = next(line for line in comment.splitlines() if line.startswith("| #10 |"))
        assert row.endswith(f"| {instruction} |")

    def test_digest_parsing_and_idempotency_detection(self):
        digest = "abcdef" * 10 + "1234"
        body = f"Some header\n<!-- orchestune:child-review-gate digest={digest} -->\nSome text"
        assert parse_child_review_gate_digest(body) == digest

        comments = [
            {"body": "Hello world"},
            {"body": body},
        ]
        assert has_matching_review_gate_comment(comments, digest) is True
        assert has_matching_review_gate_comment(comments, "differentdigest") is False

    def test_precomputed_failures_missing_integration_evidence(self):
        f = ChildReviewGateFailure(
            issue_number=None,
            subtask_id="task-orphan",
            reason="integration_evidence_missing",
        )
        decision = decide_child_review_gate([], precomputed_failures=[f])
        assert decision.passed is False
        assert len(decision.failures) == 1
        assert decision.failures[0].reason == "integration_evidence_missing"
        assert decision.failures[0].issue_number is None
        assert len(decision.digest) == 64

    def test_comment_formatting_with_none_issue(self):
        f = ChildReviewGateFailure(
            issue_number=None,
            subtask_id="task-orphan",
            reason="integration_evidence_missing",
        )
        digest = compute_review_gate_digest([f])
        comment = format_child_review_gate_escalation_comment([f], digest)
        assert "| — | `task-orphan` | `integration_evidence_missing` | — |" in comment
        assert "統合証跡と子の対応を復旧" in comment


class TestFetchChildReviewGateOutcome:
    """Integration of OutcomeLookup via Forge.list_comments and find_child_outcome_record."""

    def test_fetch_outcome_success(self):
        forge = MagicMock()
        record = _make_pass_record(10)
        forge.list_comments.return_value = [
            {"body": record.render(), "created_at": "2026-08-01T00:00:00Z"}
        ]

        result = fetch_child_review_gate_outcome(forge, 10)
        forge.list_comments.assert_called_once_with(10)
        assert result.state == OutcomeLookupState.FOUND
        assert result.record == record

    def test_fetch_outcome_absent(self):
        forge = MagicMock()
        forge.list_comments.return_value = [{"body": "no outcome here"}]

        result = fetch_child_review_gate_outcome(forge, 10)
        assert result.state == OutcomeLookupState.ABSENT
        assert result.record is None

    def test_fetch_outcome_unknown_on_forge_exception(self):
        forge = MagicMock()
        forge.list_comments.side_effect = RuntimeError("network error")

        result = fetch_child_review_gate_outcome(forge, 10)
        assert result.state == OutcomeLookupState.UNKNOWN
        assert result.record is None


def _review_gate_context(tmp_path, forge, *, pr_number):
    from orchestune.integrator.types import IntegrationContext, IntegratorConfig
    from orchestune.models import Task
    from orchestune.task_branch_resolution import ResolutionSource, TaskMergeReceipt

    config = IntegratorConfig(
        parent_issue_number=100,
        repository_root=tmp_path,
        apply=True,
        forge=forge,
        child_review_gate="required",
    )
    task = Task(
        issue_number=10,
        subtask_id="task-1",
        footprint=(),
        symbols=(),
        risk=False,
        priority="P0",
        progress_partial=False,
        status_labels=("status:done",),
        created_at="2026-01-01T00:00:00Z",
    )
    receipt = TaskMergeReceipt(
        issue_number=10,
        branch_name="claude/issue-10-review",
        fetched_commit_oid="a" * 40,
        source=ResolutionSource.CANONICAL,
    )
    return IntegrationContext(
        config=config,
        repository_root=tmp_path,
        original_root=tmp_path,
        base_branch=config.base_branch,
        temp_branch=config.temp_branch,
        merged_tasks=["task-1"],
        active_done_tasks=[task],
        task_merge_receipts={10: receipt},
        integration_pr_number=pr_number,
    )


class TestChildReviewProjection:
    def test_three_paths_store_the_same_known_failure(self, tmp_path):
        from orchestune.integrator.steps import (
            AutoMergeChildIntegrationStep,
            PushTempBranchStep,
            SemanticReviewStep,
        )
        from orchestune.integrator.types import IntegrationStatus

        forge = MagicMock()
        forge.list_comments.return_value = []
        forge.get_issue_labels.return_value = ()
        expected = {
            "reason": "absent",
            "issue_number": 10,
            "expected_sha": "a" * 40,
        }
        steps = (
            PushTempBranchStep(),
            SemanticReviewStep(),
            AutoMergeChildIntegrationStep(),
        )
        for step in steps:
            ctx = _review_gate_context(tmp_path, forge, pr_number=55)
            report = step.execute(ctx)
            assert report["status"] == IntegrationStatus.REVIEW_GATE_BLOCKED
            assert report["child_review_gate_failures"] == [expected]
            assert report["integration_pr_number"] == 55

    def test_omits_pr_and_issue_when_they_were_not_recorded(self, tmp_path):
        from orchestune.integrator.steps import PushTempBranchStep

        forge = MagicMock()
        forge.list_comments.return_value = []
        forge.get_issue_labels.return_value = ()
        ctx = _review_gate_context(tmp_path, forge, pr_number=None)
        ctx.merged_tasks = ["missing-task"]
        ctx.active_done_tasks = []
        ctx.task_merge_receipts = {}
        report = PushTempBranchStep().execute(ctx)
        assert report["child_review_gate_failures"] == [
            {"reason": "integration_evidence_missing"}
        ]
        assert "integration_pr_number" not in report
        assert "issue_number" not in report["child_review_gate_failures"][0]

    def test_stale_read_block_is_not_a_child_review_failure(self, tmp_path):
        from orchestune.integrator.steps import AutoMergeChildIntegrationStep
        from orchestune.integrator.types import IntegrationContext, IntegratorConfig

        forge = MagicMock()
        forge.list_comments.return_value = []
        forge.get_issue_labels.return_value = ()
        config = IntegratorConfig(
            parent_issue_number=100,
            repository_root=tmp_path,
            apply=True,
            forge=forge,
        )
        ctx = IntegrationContext(
            config=config,
            repository_root=tmp_path,
            original_root=tmp_path,
            base_branch=config.base_branch,
            temp_branch=config.temp_branch,
        )
        report = AutoMergeChildIntegrationStep().handle_read_gate_block(ctx, "stale")
        assert "child_review_gate_failures" not in report


class TestChildReviewGatePostLimitFollowup:
    def test_post_limit_followup_round5_passes_layer1_gate(self):
        r5_sha = "a" * 40
        new_sha = "b" * 40
        record = OutcomeRecord(
            result="done",
            issue=2252,
            pr=2260,
            head_sha=new_sha,
            review=ReviewSummary(
                bot="codex",
                rounds=5,
                verdict="pass",
                reviewed_head_sha=r5_sha,
                post_limit_followup_issue=2253,
            ),
        )
        decision = decide_child_review_gate(
            [
                ChildReviewGateInput(
                    issue_number=2252,
                    subtask_id="task-2252",
                    expected_commit_oid=new_sha,
                    lookup_result=OutcomeLookupResult(OutcomeLookupState.FOUND, record),
                )
            ]
        )
        assert decision.passed is True
        assert decision.failures == ()

    @pytest.mark.parametrize(
        "head_sha,rounds,verdict,followup,expected_reason",
        [
            ("c" * 40, 5, "pass", 2253, "sha_mismatch"),
            ("b" * 40, 4, "pass", 2253, "sha_mismatch"),
            ("b" * 40, 5, "pass", None, "sha_mismatch"),
            ("b" * 40, 5, "skipped", 2253, "skipped"),
            ("b" * 40, 5, "changes_requested", 2253, "not_pass"),
        ],
    )
    def test_post_limit_followup_invalid_cases_fail_closed(
        self, head_sha, rounds, verdict, followup, expected_reason
    ):
        record = OutcomeRecord(
            result="done",
            issue=2252,
            pr=2260,
            head_sha=head_sha,
            review=ReviewSummary(
                bot="codex",
                rounds=rounds,
                verdict=verdict,
                reviewed_head_sha="a" * 40,
                post_limit_followup_issue=followup,
            ),
        )
        decision = decide_child_review_gate(
            [
                ChildReviewGateInput(
                    issue_number=2252,
                    subtask_id="task-2252",
                    expected_commit_oid="b" * 40,
                    lookup_result=OutcomeLookupResult(OutcomeLookupState.FOUND, record),
                )
            ]
        )
        assert decision.passed is False
        assert decision.failures[0].reason == expected_reason

    def test_single_task_fast_path_still_requires_exact_reviewed_sha(self):
        from orchestune.review.semantic_gate import evaluate_single_task_fast_path

        decision = evaluate_single_task_fast_path(
            child_count=1,
            force_integration_review=False,
            base_sha_matches=True,
            tree_matches_without_conflict=True,
            layer1_verdict="pass",
            layer1_reviewed_sha="a" * 40,
            source_sha="b" * 40,
        )
        assert decision.eligible is False
        assert decision.reason == "layer1_evidence_insufficient"
