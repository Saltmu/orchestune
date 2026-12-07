"""dispatch_report.py のレポート整形に関する境界値・エラーハンドリングテスト (#338)。

`write_github_step_summary`は既存の`tests/test_dispatch_locks.py`にも数件あるが、
`post_cycle_results`ブロック、各セクションの「変更なし」表示、`to_unlock`側の
ロック解除表示、およびファイル書き込み失敗時のフォールバックは未検証だったため、
本ファイルで単体テストとして完結させる。
"""

import json

from orchestune.dispatch.cycle.events import (
    ForgeFailureCompletion,
    InteractiveClaimInspectionRequired,
    InteractiveExcludedCompletion,
    WorktreeCompletion,
)
from orchestune.dispatch.cycle.run import CycleReport
from orchestune.dispatch.reporting.report import (
    _report_to_dict,
    write_github_step_summary,
)
from orchestune.dispatch.reporting.summary import REASON_EXTERNAL_LOCK, SkipRecord
from orchestune.dispatch.result import PhaseResult, PhaseStatus
from orchestune.dispatch.scoring import SchedulingDecision, ScoreComponents, Task


def _task(**overrides):
    defaults = dict(
        issue_number=1,
        subtask_id="task-a",
        footprint=(),
        symbols=(),
        risk=False,
        priority="medium",
        progress_partial=False,
        status_labels=(),
        created_at="2026-01-01T00:00:00+00:00",
    )
    defaults.update(overrides)
    return Task(**defaults)


def _cycle_report(**overrides):
    defaults = dict(
        selected=[],
        quota_slots_available=1,
        lock_changes={"to_lock": [], "to_unlock": []},
        deviation_events=[],
        completion_events=[],
        promotion_events=[],
        applied=True,
    )
    defaults.update(overrides)
    return CycleReport(**defaults)


class TestPostCycleResultsSection:
    def test_renders_all_status_kinds_with_retry_and_detail(self, tmp_path):
        summary_file = tmp_path / "step_summary.md"
        post_cycle_results = [
            PhaseResult(
                phase_name="phase-success",
                status=PhaseStatus.SUCCESS,
                retryable=False,
                error_message=None,
            ),
            PhaseResult(
                phase_name="phase-warning",
                status=PhaseStatus.WARNING,
                retryable=False,
                error_message="警告メッセージ",
            ),
            PhaseResult(
                phase_name="phase-retryable",
                status=PhaseStatus.RETRYABLE_FAILURE,
                retryable=True,
                error_message="一時的な失敗",
            ),
            PhaseResult(
                phase_name="phase-fatal",
                status=PhaseStatus.FATAL_FAILURE,
                retryable=False,
                error_message="致命的な失敗",
            ),
        ]

        write_github_step_summary(
            cycle_report=None,
            integrator_report=None,
            summary_path=str(summary_file),
            post_cycle_results=post_cycle_results,
        )

        content = summary_file.read_text(encoding="utf-8")
        assert "### 🔄 後処理フェーズ結果（Post-Cycle Phases）" in content
        assert "| `phase-success` | ✅ 成功 | - | - |" in content
        assert "| `phase-warning` | ⚠️ 警告 | - | 警告メッセージ |" in content
        assert (
            "| `phase-retryable` | ❌ 失敗（再試行可能） | 🔄 必要 | 一時的な失敗 |"
            in content
        )
        assert "| `phase-fatal` | 🚨 致命的失敗 | - | 致命的な失敗 |" in content

    def test_omitted_when_no_post_cycle_results(self, tmp_path):
        summary_file = tmp_path / "step_summary.md"

        write_github_step_summary(
            cycle_report=None,
            integrator_report=None,
            summary_path=str(summary_file),
            post_cycle_results=None,
        )

        content = summary_file.read_text(encoding="utf-8")
        assert "後処理フェーズ結果" not in content


class TestIntegratorReportSection:
    def test_omitted_when_integrator_report_is_none(self, tmp_path):
        summary_file = tmp_path / "step_summary.md"

        write_github_step_summary(
            cycle_report=None,
            integrator_report=None,
            summary_path=str(summary_file),
        )

        content = summary_file.read_text(encoding="utf-8")
        assert "仮マージ検証" not in content

    def test_omitted_when_integrator_report_is_empty_dict(self, tmp_path):
        summary_file = tmp_path / "step_summary.md"

        write_github_step_summary(
            cycle_report=None,
            integrator_report={},
            summary_path=str(summary_file),
        )

        content = summary_file.read_text(encoding="utf-8")
        assert "仮マージ検証" not in content

    def test_shows_no_target_message_when_merged_and_failed_are_empty(self, tmp_path):
        summary_file = tmp_path / "step_summary.md"

        write_github_step_summary(
            cycle_report=None,
            integrator_report={"status": "success", "merged": [], "failed": []},
            summary_path=str(summary_file),
        )

        content = summary_file.read_text(encoding="utf-8")
        assert "検証対象の完了タスク（`status:done`）はありませんでした。" in content


class TestCycleReportSection:
    def test_shows_no_launch_message_when_selected_is_empty(self, tmp_path):
        summary_file = tmp_path / "step_summary.md"
        cycle_report = _cycle_report(selected=[])

        write_github_step_summary(
            cycle_report=cycle_report,
            integrator_report=None,
            summary_path=str(summary_file),
        )

        content = summary_file.read_text(encoding="utf-8")
        assert "今回新たに起動されたタスクはありません。" in content

    def test_shows_no_lock_change_message_when_both_empty(self, tmp_path):
        summary_file = tmp_path / "step_summary.md"
        cycle_report = _cycle_report(
            lock_changes={"to_lock": [], "to_unlock": []},
        )

        write_github_step_summary(
            cycle_report=cycle_report,
            integrator_report=None,
            summary_path=str(summary_file),
        )

        content = summary_file.read_text(encoding="utf-8")
        assert "外部ロックの変更はありませんでした。" in content

    def test_report_json_lock_changes_omit_retired_model_tier(self):
        lock_task = _task(issue_number=41, subtask_id="task-lock-41")
        unlock_task = _task(issue_number=42, subtask_id="task-unlock-42")
        report_dict = _report_to_dict(
            _cycle_report(
                lock_changes={"to_lock": [lock_task], "to_unlock": [unlock_task]},
            )
        )
        for key in ("to_lock", "to_unlock"):
            entry = report_dict["lock_changes"][key][0]
            assert "execution_profile" in entry
            assert "model_tier" not in entry

    def test_renders_unlock_rows(self, tmp_path):
        summary_file = tmp_path / "step_summary.md"
        unlock_task = _task(issue_number=42, subtask_id="task-unlock-42")
        cycle_report = _cycle_report(
            lock_changes={"to_lock": [], "to_unlock": [unlock_task]},
        )

        write_github_step_summary(
            cycle_report=cycle_report,
            integrator_report=None,
            summary_path=str(summary_file),
        )

        content = summary_file.read_text(encoding="utf-8")
        assert "| `task-unlock-42` | #42 | 🔓 ロック解除 |" in content

    def test_renders_selected_tasks_with_execution_profile_and_model(self, tmp_path):
        from orchestune.dispatch.cycle.report import build_event_log_entry
        from orchestune.dispatch.execution_profiles import ExecutionSelection
        from orchestune.dispatch.reporting.report import _report_to_dict

        summary_file = tmp_path / "step_summary.md"
        task = _task(
            issue_number=10,
            subtask_id="task-profile-10",
            priority="high",
            execution_profile="deep",
        )
        selection = ExecutionSelection(
            profile="deep",
            model="claude-3-7-sonnet-20250219",
            reasoning_effort="high",
            reason="test",
        )
        cycle_report = _cycle_report(
            selected=[task],
            execution_selections={10: selection},
        )

        write_github_step_summary(
            cycle_report=cycle_report,
            integrator_report=None,
            summary_path=str(summary_file),
        )

        content = summary_file.read_text(encoding="utf-8")
        assert "### 🚀 新規起動タスク" in content
        assert (
            "| `task-profile-10` | #10 | high | `deep` | `claude-3-7-sonnet-20250219` |"
            in content
        )

        event_log = build_event_log_entry(cycle_report, 1000.0)
        assert event_log["selected"][0]["issue_number"] == 10
        assert event_log["selected"][0]["execution_profile"] == "deep"
        assert event_log["selected"][0]["model"] == "claude-3-7-sonnet-20250219"
        assert event_log["selected"][0]["reasoning_effort"] == "high"

        report_dict = _report_to_dict(cycle_report)
        assert report_dict["selected"][0]["execution_profile"] == "deep"
        assert "model_tier" not in report_dict["selected"][0]
        assert "10" in report_dict["execution_selections"]
        assert (
            report_dict["execution_selections"]["10"]["model"]
            == "claude-3-7-sonnet-20250219"
        )


class TestWriteFailureFallback:
    def test_warns_on_stderr_when_summary_path_is_unwritable(self, tmp_path, capsys):
        unwritable_path = tmp_path / "no-such-dir" / "step_summary.md"

        write_github_step_summary(
            cycle_report=None,
            integrator_report=None,
            summary_path=str(unwritable_path),
        )

        captured = capsys.readouterr()
        assert "Warning: Failed to write to GITHUB_STEP_SUMMARY" in captured.err
        assert not unwritable_path.exists()


class TestSchedulingDecisionsSection:
    """#660: 全候補の選定理由・rank・推定costがStep Summaryへ出ること。"""

    def _decision(self, **overrides):
        defaults = dict(
            issue_number=1,
            subtask_id="task-a",
            mode="critical-path",
            score=2.5,
            components=ScoreComponents(base_priority=2.0, critical_path=0.5),
            bottom_level=3600.0,
            unlocked_count=1,
            downstream_count=2,
            estimated_tokens=1200,
            estimated_duration_seconds=1800.0,
            estimate_source="task-history",
            exact_bottom_level=True,
            exact_downstream=False,
            selected=True,
            reason="selected",
        )
        defaults.update(overrides)
        return SchedulingDecision(**defaults)

    def test_renders_selected_and_skipped_candidates_with_reasons(self, tmp_path):
        summary_file = tmp_path / "step_summary.md"
        report = _cycle_report(
            scheduling_decisions=[
                self._decision(),
                self._decision(
                    issue_number=2,
                    subtask_id="task-b",
                    estimated_tokens=None,
                    selected=False,
                    reason="token-budget",
                ),
            ]
        )

        write_github_step_summary(report, None, str(summary_file))

        content = summary_file.read_text(encoding="utf-8")
        assert "スケジューリング判定" in content
        assert "`critical-path`" in content
        assert (
            "| `task-a` | #1 | 2.500 | 3600 | 2 | downstream-fallback | 1200 | ✅ 起動 |"
            in content
        )
        assert (
            "| `task-b` | #2 | 2.500 | 3600 | 2 | downstream-fallback | - | ⏸️ 見送り (`token-budget`) |"
            in content
        )

    def test_section_is_omitted_when_there_were_no_candidates(self, tmp_path):
        summary_file = tmp_path / "step_summary.md"

        write_github_step_summary(_cycle_report(), None, str(summary_file))

        assert "スケジューリング判定" not in summary_file.read_text(encoding="utf-8")


class TestSkippedTasksSection:
    """#787: 未選定タスクとその理由をStep Summaryへ出す。"""

    def _write(self, tmp_path, cycle_report):
        summary_file = tmp_path / "step_summary.md"
        write_github_step_summary(
            cycle_report=cycle_report,
            integrator_report=None,
            summary_path=str(summary_file),
        )
        return summary_file.read_text(encoding="utf-8")

    def test_renders_prefilter_skips_with_their_detail(self, tmp_path):
        content = self._write(
            tmp_path,
            _cycle_report(
                skips=[
                    SkipRecord(
                        issue_number=695,
                        subtask_id="task-695",
                        reason=REASON_EXTERNAL_LOCK,
                        detail="fix/issue-777 [tests/conftest.py]",
                    )
                ]
            ),
        )
        assert "未選定タスク" in content
        assert "#695" in content
        assert "fix/issue-777 [tests/conftest.py]" in content

    def test_renders_unselected_scheduling_decisions(self, tmp_path):
        decision = SchedulingDecision(
            issue_number=701,
            subtask_id="task-701",
            mode="critical-path",
            score=0.0,
            components=ScoreComponents(),
            selected=False,
            reason="quota-exhausted",
        )
        content = self._write(tmp_path, _cycle_report(scheduling_decisions=[decision]))
        assert "#701" in content
        assert "クオータ枯渇" in content

    def test_omitted_when_nothing_was_skipped(self, tmp_path):
        assert "未選定タスク" not in self._write(tmp_path, _cycle_report())

    def test_renders_forge_warnings(self, tmp_path):
        content = self._write(
            tmp_path,
            _cycle_report(
                forge_warnings=[
                    ForgeFailureCompletion(
                        issue_number=702,
                        worktree_path="",
                        operation="list_prs",
                        error="RuntimeError: 504",
                    )
                ]
            ),
        )
        assert "Forge API" in content
        assert "list_prs" in content


class TestReportToDict:
    def test_carries_the_new_observability_fields(self):
        report = _cycle_report(
            skips=[
                SkipRecord(
                    issue_number=1,
                    subtask_id="task-a",
                    reason=REASON_EXTERNAL_LOCK,
                    detail="feat/x [a.py]",
                )
            ],
            external_lock_conflicts={
                1: [{"kind": "branch", "source": "feat/x", "files": ["a.py"]}]
            },
            forge_warnings=[
                ForgeFailureCompletion(
                    issue_number=2, worktree_path="", operation="list_prs"
                )
            ],
        )
        as_dict = _report_to_dict(report)
        assert as_dict["skips"] == [
            {
                "issue_number": 1,
                "subtask_id": "task-a",
                "reason": REASON_EXTERNAL_LOCK,
                "detail": "feat/x [a.py]",
            }
        ]
        assert as_dict["external_lock_conflicts"][1][0]["source"] == "feat/x"
        assert as_dict["forge_warnings"][0]["operation"] == "list_prs"
        json.dumps(as_dict, ensure_ascii=False)


class TestLockChangesAndSchedulingDecisionDetails:
    """#1966: 外部ロック変更表の衝突先表示とスケジューリング判定表の詳細併記。"""

    def test_lock_changes_renders_conflict_targets_from_external_lock_conflicts(
        self, tmp_path
    ):
        summary_file = tmp_path / "step_summary.md"
        lock_task = _task(issue_number=51, subtask_id="task-lock-51")
        multi_task = _task(issue_number=52, subtask_id="task-lock-52")
        unlock_task = _task(issue_number=53, subtask_id="task-unlock-53")
        report = _cycle_report(
            lock_changes={
                "to_lock": [lock_task, multi_task],
                "to_unlock": [unlock_task],
            },
            external_lock_conflicts={
                51: [{"kind": "pr", "source": "PR #99", "files": ["a.py", "b.py"]}],
                52: [
                    {"kind": "branch", "source": "feat/x", "files": ["c.py"]},
                    {"kind": "branch", "source": "feat/y", "files": ["d.py"]},
                ],
            },
        )

        write_github_step_summary(report, None, str(summary_file))
        content = summary_file.read_text(encoding="utf-8")

        assert "| サブタスクID | Issue番号 | アクション | 詳細（衝突先） |" in content
        assert (
            "| `task-lock-51` | #51 | 🔒 ロック付与 (`status:external-lock`) | PR #99 [a.py, b.py] |"
            in content
        )
        assert (
            "| `task-lock-52` | #52 | 🔒 ロック付与 (`status:external-lock`) | feat/x [c.py], +1 |"
            in content
        )
        assert "| `task-unlock-53` | #53 | 🔓 ロック解除 | - |" in content

    def test_lock_changes_falls_back_to_external_lock_skip_detail(self, tmp_path):
        summary_file = tmp_path / "step_summary.md"
        lock_task = _task(issue_number=54, subtask_id="task-lock-54")
        report = _cycle_report(
            lock_changes={"to_lock": [lock_task], "to_unlock": []},
            skips=[
                SkipRecord(
                    issue_number=54,
                    subtask_id="task-lock-54",
                    reason=REASON_EXTERNAL_LOCK,
                    detail="fix/other [src/app.py]",
                )
            ],
        )

        write_github_step_summary(report, None, str(summary_file))
        content = summary_file.read_text(encoding="utf-8")
        assert (
            "| `task-lock-54` | #54 | 🔒 ロック付与 (`status:external-lock`) | fix/other [src/app.py] |"
            in content
        )

    def test_scheduling_decisions_appends_detail_when_present(self, tmp_path):
        summary_file = tmp_path / "step_summary.md"
        report = _cycle_report(
            scheduling_decisions=[
                SchedulingDecision(
                    issue_number=2,
                    subtask_id="task-b",
                    mode="critical-path",
                    score=2.5,
                    components=ScoreComponents(base_priority=2.0, critical_path=0.5),
                    bottom_level=3600.0,
                    unlocked_count=1,
                    downstream_count=2,
                    estimated_tokens=600,
                    estimated_duration_seconds=1800.0,
                    estimate_source="task-history",
                    exact_bottom_level=True,
                    exact_downstream=True,
                    selected=False,
                    reason="token-budget",
                    detail="est=600 > rem=300",
                )
            ]
        )

        write_github_step_summary(report, None, str(summary_file))
        content = summary_file.read_text(encoding="utf-8")
        assert "⏸️ 見送り (`token-budget`: est=600 > rem=300)" in content


class TestPreIntegrationCompletionsSection:
    def test_excludes_non_completion_events_from_pre_integration_completions(
        self, tmp_path
    ):
        summary_file = tmp_path / "step_summary.md"
        pre_report = _cycle_report(
            completion_events=[
                InteractiveExcludedCompletion(
                    issue_number=2293,
                    subtask_id="interactive-subtask",
                    owner_kind="interactive",
                    reason="interactive claim ownership is excluded",
                ),
                InteractiveClaimInspectionRequired(
                    issue_number=2293,
                    claim_id="c-2293",
                    branch="task/issue-2293",
                    worktree="wt-2293",
                    pid=None,
                    process_state="unknown",
                    reason="PID not recorded",
                    recovery_command="orchestune recover --issue 2293",
                ),
            ]
        )

        write_github_step_summary(
            cycle_report=None,
            integrator_report=None,
            summary_path=str(summary_file),
            pre_integration_report=pre_report,
        )

        content = summary_file.read_text(encoding="utf-8")
        assert (
            "### 🏁 統合前サイクル完了検知（Pre-integration Completions）"
            not in content
        )
        assert "gc_reclaim_excluded_interactive" not in content
        assert "interactive_claim_inspection_required" not in content

    def test_renders_actual_completion_events_in_pre_integration_completions(
        self, tmp_path
    ):
        summary_file = tmp_path / "step_summary.md"
        pre_report = _cycle_report(
            completion_events=[
                InteractiveExcludedCompletion(
                    issue_number=2293,
                    subtask_id="interactive-subtask",
                    owner_kind="interactive",
                    reason="interactive claim ownership is excluded",
                ),
                WorktreeCompletion(
                    issue_number=2299,
                    worktree_path="wt-2299",
                    action="completed",
                    subtask_id="done-subtask",
                ),
            ]
        )

        write_github_step_summary(
            cycle_report=None,
            integrator_report=None,
            summary_path=str(summary_file),
            pre_integration_report=pre_report,
        )

        content = summary_file.read_text(encoding="utf-8")
        assert "### 🏁 統合前サイクル完了検知（Pre-integration Completions）" in content
        assert "| `done-subtask` | #2299 | `completed` |" in content
        assert "gc_reclaim_excluded_interactive" not in content
