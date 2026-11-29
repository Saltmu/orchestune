"""#787: サイクル終了時の「未選定タスクとその理由」要約の整形。"""

from __future__ import annotations

from orchestune.dispatch.cycle.events import ForgeFailureCompletion
from orchestune.dispatch.reporting.summary import (
    REASON_DEPENDENCY,
    REASON_EXTERNAL_LOCK,
    SUMMARY_PREFIX,
    SkipRecord,
    merge_skips,
    render_forge_warnings_markdown,
    render_forge_warnings_text,
    render_skipped_markdown,
    render_skipped_text,
    skip_record_to_dict,
)
from orchestune.dispatch.scoring import (
    REASON_INVALID_FOOTPRINT,
    REASON_QUOTA_EXHAUSTED,
    REASON_SELECTED,
    SchedulingDecision,
    ScoreComponents,
)


def _decision(issue_number, reason, selected=False):
    return SchedulingDecision(
        issue_number=issue_number,
        subtask_id=f"task-{issue_number}",
        mode="critical-path",
        score=0.0,
        components=ScoreComponents(),
        selected=selected,
        reason=reason,
    )


def _skip(issue_number, reason=REASON_EXTERNAL_LOCK, detail=""):
    return SkipRecord(
        issue_number=issue_number,
        subtask_id=f"task-{issue_number}",
        reason=reason,
        detail=detail,
    )


class TestMergeSkips:
    def test_adds_unselected_scheduling_decisions(self):
        merged = merge_skips([], [_decision(1, REASON_QUOTA_EXHAUSTED)])
        assert merged == [_skip(1, REASON_QUOTA_EXHAUSTED)]

    def test_omits_selected_decisions(self):
        assert merge_skips([], [_decision(1, REASON_SELECTED, selected=True)]) == []

    def test_orders_by_issue_number(self):
        merged = merge_skips([_skip(9)], [_decision(2, REASON_QUOTA_EXHAUSTED)])
        assert [record.issue_number for record in merged] == [2, 9]

    def test_prefilter_skip_wins_over_decision_for_same_issue(self):
        """事前フィルタで落ちた理由の方が具体的なので、そちらを残す。"""
        merged = merge_skips(
            [_skip(1, REASON_EXTERNAL_LOCK, "feat/x [a.py]")],
            [_decision(1, REASON_QUOTA_EXHAUSTED)],
        )
        assert merged == [_skip(1, REASON_EXTERNAL_LOCK, "feat/x [a.py]")]


class TestRenderSkippedText:
    def test_returns_nothing_when_no_task_was_skipped(self):
        assert render_skipped_text([]) == []

    def test_lists_each_skipped_task_with_reason_and_detail(self):
        lines = render_skipped_text(
            [_skip(695, REASON_EXTERNAL_LOCK, "fix/issue-777 [tests/conftest.py]")]
        )
        assert all(line.startswith(SUMMARY_PREFIX) for line in lines)
        body = "\n".join(lines)
        assert "#695" in body
        assert REASON_EXTERNAL_LOCK in body
        assert "fix/issue-777 [tests/conftest.py]" in body

    def test_aggregates_dependency_waits(self):
        """依存待ちは規模の大きい親Issueで数十件になりうるため集約する。"""
        records = [
            _skip(n, REASON_DEPENDENCY, f"waiting: #{n - 1}") for n in range(2, 8)
        ]
        body = "\n".join(render_skipped_text(records))
        assert "6" in body
        assert "#2" in body
        assert "#7" not in body

    def test_is_ascii_only(self):
        """stderr経路はWindows(cp932)でも出力されるため非ASCIIを混ぜない。"""
        records = [
            _skip(1, REASON_EXTERNAL_LOCK, "feat/x [a.py]"),
            _skip(2, REASON_DEPENDENCY, "waiting: #1"),
            _skip(3, REASON_QUOTA_EXHAUSTED),
        ]
        "\n".join(render_skipped_text(records)).encode("ascii")


class TestRenderSkippedMarkdown:
    def test_returns_nothing_when_no_task_was_skipped(self):
        assert render_skipped_markdown([]) == []

    def test_renders_a_table_row_per_skipped_task(self):
        body = "\n".join(
            render_skipped_markdown(
                [_skip(695, REASON_EXTERNAL_LOCK, "fix/issue-777 [tests/conftest.py]")]
            )
        )
        assert "未選定タスク" in body
        assert "#695" in body
        assert "外部ロック" in body
        assert "fix/issue-777 [tests/conftest.py]" in body

    def test_aggregates_dependency_waits(self):
        records = [
            _skip(n, REASON_DEPENDENCY, f"waiting: #{n - 1}") for n in range(2, 8)
        ]
        body = "\n".join(render_skipped_markdown(records))
        assert "6" in body
        assert "#7" not in body

    def test_falls_back_to_the_raw_reason_code_when_unmapped(self):
        body = "\n".join(render_skipped_markdown([_skip(1, "brand-new-reason")]))
        assert "brand-new-reason" in body

    def test_renders_invalid_footprint_reason(self):
        body = "\n".join(render_skipped_markdown([_skip(1, REASON_INVALID_FOOTPRINT)]))
        assert "Footprintの指定値が不正" in body


class TestRenderForgeWarnings:
    def test_returns_nothing_without_warnings(self):
        assert render_forge_warnings_text([]) == []
        assert render_forge_warnings_markdown([]) == []

    def test_reports_operation_and_error(self):
        warnings = [
            ForgeFailureCompletion(
                issue_number=702,
                worktree_path="",
                operation="list_prs",
                error="HTTPError: 504",
            )
        ]
        text = "\n".join(render_forge_warnings_text(warnings))
        assert "#702" in text
        assert "list_prs" in text
        assert "504" in text
        assert "Forge" in "\n".join(render_forge_warnings_markdown(warnings))

    def test_text_is_ascii_only(self):
        warnings = [
            ForgeFailureCompletion(
                issue_number=702,
                worktree_path="",
                operation="list_prs",
                error="HTTPError: 504",
            )
        ]
        "\n".join(render_forge_warnings_text(warnings)).encode("ascii")


class TestSkipRecordToDict:
    def test_is_json_serializable(self):
        assert skip_record_to_dict(_skip(1, REASON_EXTERNAL_LOCK, "feat/x")) == {
            "issue_number": 1,
            "subtask_id": "task-1",
            "reason": REASON_EXTERNAL_LOCK,
            "detail": "feat/x",
        }


class TestMergeSkipsPrecedence:
    """PR#789レビュー(Codex P2): 同一Issueに複数の記録が来たときの優先順。"""

    def test_keeps_the_first_record_for_an_issue(self):
        """並びの先頭ほど具体的な理由（外部ロックの衝突詳細など）が来る。
        後勝ちにすると、詳細を持つ記録が詳細なしの記録で潰される。"""
        detailed = _skip(1, REASON_EXTERNAL_LOCK, "feat/x [a.py]")
        vague = SkipRecord(
            issue_number=1, subtask_id="task-1", reason="actor-unverified"
        )
        assert merge_skips([detailed, vague]) == [detailed]


class TestAsciiSafety:
    """PR#789レビュー(Codex P2): テキスト経路のASCII契約を、補間される外部由来の
    文字列（例外メッセージ・ブランチ名・ファイルパス）にも適用する。

    cp932のコンソールへ表現できない文字を書くと`UnicodeEncodeError`になり、
    「保守的に保留する」はずの判定がサイクルの失敗に化ける。"""

    def test_skip_detail_with_non_ascii_paths_is_escaped(self):
        record = _skip(1, REASON_EXTERNAL_LOCK, "feat/日本語 [tests/テスト.py]")
        rendered = "\n".join(render_skipped_text([record]))
        rendered.encode("ascii")
        assert "\\u" in rendered

    def test_forge_warning_with_non_ascii_error_is_escaped(self):
        warnings = [
            ForgeFailureCompletion(
                issue_number=1,
                worktree_path="",
                operation="list_prs",
                error="RuntimeError: 接続に失敗しました",
            )
        ]
        "\n".join(render_forge_warnings_text(warnings)).encode("ascii")

    def test_markdown_keeps_the_original_text(self):
        """Markdown経路はUTF-8で書かれるため、原文を保つ。"""
        record = _skip(1, REASON_EXTERNAL_LOCK, "feat/日本語 [tests/テスト.py]")
        assert "feat/日本語" in "\n".join(render_skipped_markdown([record]))


class TestConflictDetailSummary:
    """#1962: REASON_CONFLICT の競合先詳細を SkipRecord と Markdown/Text へ出力する。"""

    def test_merge_skips_propagates_decision_detail(self):
        from orchestune.dispatch.scoring import REASON_CONFLICT

        decision = SchedulingDecision(
            issue_number=1948,
            subtask_id="complete-local-review-gate",
            mode="critical-path",
            score=0.0,
            components=ScoreComponents(),
            selected=False,
            reason=REASON_CONFLICT,
            detail="conflict: #1947 (local-review-evidence-contract)",
        )
        merged = merge_skips([], [decision])
        assert merged == [
            SkipRecord(
                issue_number=1948,
                subtask_id="complete-local-review-gate",
                reason=REASON_CONFLICT,
                detail="conflict: #1947 (local-review-evidence-contract)",
            )
        ]

    def test_renders_conflict_detail_in_markdown_table(self):
        from orchestune.dispatch.scoring import REASON_CONFLICT

        decision = SchedulingDecision(
            issue_number=1948,
            subtask_id="complete-local-review-gate",
            mode="critical-path",
            score=0.0,
            components=ScoreComponents(),
            selected=False,
            reason=REASON_CONFLICT,
            detail="conflict: #1947 (local-review-evidence-contract)",
        )
        body = "\n".join(render_skipped_markdown(merge_skips([], [decision])))
        assert (
            "| #1948 | `complete-local-review-gate` | 競合するタスクが実行中 |" in body
        )
        assert "conflict: #1947 (local-review-evidence-contract)" in body
        assert "| 競合するタスクが実行中 | - |" not in body

    def test_truncates_many_conflict_targets_in_markdown(self):
        from orchestune.dispatch.scoring import REASON_CONFLICT

        record = _skip(
            1948,
            REASON_CONFLICT,
            "conflict: task-1, task-2, task-3, task-4, task-5",
        )
        body = "\n".join(render_skipped_markdown([record]))
        assert "conflict: task-1, task-2, task-3, +2" in body
        assert "task-4" not in body
        assert "task-5" not in body

    def test_truncates_conflict_targets_without_splitting_bracketed_resources(self):
        from orchestune.dispatch.scoring import REASON_CONFLICT

        record = _skip(
            1948,
            REASON_CONFLICT,
            "conflict: t1 [a.py, b.py], t2 [c.py], t3 [d.py], t4 [e.py]",
        )
        body = "\n".join(render_skipped_markdown([record]))
        assert "conflict: t1 [a.py, b.py], t2 [c.py], t3 [d.py], +1" in body
        assert "t4" not in body

    def test_truncates_overly_long_detail_with_ellipsis(self):
        from orchestune.dispatch.scoring import REASON_CONFLICT

        long_detail = "conflict: " + "very-long-subtask-identifier-" * 6
        record = _skip(1948, REASON_CONFLICT, long_detail)
        body = "\n".join(render_skipped_markdown([record]))
        assert "..." in body
        assert long_detail not in body

    def test_renders_conflict_detail_in_text_summary_ascii_safe(self):
        from orchestune.dispatch.scoring import REASON_CONFLICT

        record = _skip(
            1948,
            REASON_CONFLICT,
            "conflict: #1947 (local-review-evidence-contract)",
        )
        rendered = "\n".join(render_skipped_text([record]))
        rendered.encode("ascii")
        assert "conflict: #1947 (local-review-evidence-contract)" in rendered


class TestRemainingSkipDetailSummary:
    """#1966: スケジューリング系スキップの詳細が SkipRecord・Markdown・Text に表示される。"""

    def test_merge_and_render_remaining_scheduling_details(self):
        from orchestune.dispatch.scoring import (
            REASON_LAUNCH_FAILED,
            REASON_TOKEN_BUDGET,
            REASON_YAML_ERROR,
        )

        decisions = [
            SchedulingDecision(
                issue_number=10,
                subtask_id="t10",
                mode="critical-path",
                score=0.0,
                components=ScoreComponents(),
                selected=False,
                reason=REASON_YAML_ERROR,
                detail="invalid footprint YAML block",
            ),
            SchedulingDecision(
                issue_number=11,
                subtask_id="t11",
                mode="critical-path",
                score=0.0,
                components=ScoreComponents(),
                selected=False,
                reason=REASON_INVALID_FOOTPRINT,
                detail="path traversal not allowed: ../x.py",
            ),
            SchedulingDecision(
                issue_number=12,
                subtask_id="t12",
                mode="critical-path",
                score=1.0,
                components=ScoreComponents(),
                selected=False,
                reason=REASON_LAUNCH_FAILED,
                detail="worktree creation failed",
            ),
            SchedulingDecision(
                issue_number=13,
                subtask_id="t13",
                mode="critical-path",
                score=1.0,
                components=ScoreComponents(),
                selected=False,
                reason=REASON_TOKEN_BUDGET,
                detail="est=600 > rem=300",
            ),
            SchedulingDecision(
                issue_number=14,
                subtask_id="t14",
                mode="critical-path",
                score=1.0,
                components=ScoreComponents(),
                selected=False,
                reason=REASON_QUOTA_EXHAUSTED,
                detail="concurrency limit (2/2)",
            ),
        ]
        records = merge_skips([], decisions)
        md = "\n".join(render_skipped_markdown(records))
        txt = "\n".join(render_skipped_text(records))
        txt.encode("ascii")

        for expected in (
            "invalid footprint YAML block",
            "path traversal not allowed: ../x.py",
            "worktree creation failed",
            "est=600 > rem=300",
            "concurrency limit (2/2)",
        ):
            assert expected in md
            assert expected in txt
