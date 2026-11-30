"""#1961: Dispatch Cycle Report および integration-execution:v1 finished のブロック理由出力テスト。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.events import WorktreeCompletion
from orchestune.dispatch.cycle.run import CycleReport
from orchestune.dispatch.dispatcher import _run_post_cycle_phases
from orchestune.dispatch.postcycle import _post_event_log_comment
from orchestune.dispatch.result import PhaseResult, PhaseStatus
from orchestune.integrator import SingleIssueIntegrator
from orchestune.integrator.execution import ExecutionState
from orchestune.integrator.timeout_policy import IntegrationExecutionPolicy
from orchestune.integrator.timeout_retry import Target
from orchestune.integrator.types import (
    IntegrationContext,
    IntegrationReport,
    IntegrationStatus,
    IntegratorConfig,
)


class TestPostEventLogCommentIntegrationBlockReason:
    """#1961: Dispatch Cycle Report に統合ブロック・失敗理由を明記する。"""

    def _config(self, tmp_path: Path) -> tuple[DispatcherConfig, MagicMock]:
        forge = MagicMock()
        config = DispatcherConfig(
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "worktrees",
            parent_issue_number=1946,
            apply=True,
            forge=forge,
        )
        return config, forge

    def _report_with_completion(self) -> CycleReport:
        return CycleReport(
            selected=[],
            quota_slots_available=1,
            lock_changes={"to_lock": [], "to_unlock": []},
            deviation_events=[],
            completion_events=[
                WorktreeCompletion(
                    issue_number=1947,
                    worktree_path="worktree-1947",
                    action="completed",
                    subtask_id="task-1947",
                )
            ],
            promotion_events=[],
            applied=True,
        )

    def test_renders_review_gate_blocked_details_and_guidance(
        self, tmp_path: Path
    ) -> None:
        config, forge = self._config(tmp_path)
        integrator_report = {
            "status": IntegrationStatus.REVIEW_GATE_BLOCKED,
            "child_review_gate_failures": [
                {
                    "issue_number": 1947,
                    "reason": "skipped",
                    "expected_sha": "abc1234567890def",
                }
            ],
        }

        result = _post_event_log_comment(
            config,
            self._report_with_completion(),
            integrator_report=integrator_report,
        )

        assert result.status == PhaseStatus.SUCCESS
        body = forge.add_comment.call_args.args[1]
        assert "review_gate_blocked" in body
        assert "#1947" in body
        assert "skipped" in body
        assert "abc12345" in body
        assert "orchestune status -p 1946" in body

    def test_renders_review_gate_blocked_from_composite_integrator_report(
        self, tmp_path: Path
    ) -> None:
        config, forge = self._config(tmp_path)
        integrator_report = {
            "status": IntegrationStatus.COMPOSITE_FAILURE,
            "details": {
                "issue_1946": {
                    "status": IntegrationStatus.REVIEW_GATE_BLOCKED,
                    "child_review_gate_failures": [
                        {"issue_number": 1947, "reason": "skipped"}
                    ],
                }
            },
        }

        _post_event_log_comment(
            config,
            self._report_with_completion(),
            integrator_report=integrator_report,
        )

        body = forge.add_comment.call_args.args[1]
        assert "review_gate_blocked" in body
        assert "#1947" in body
        assert "skipped" in body

    def test_renders_other_integration_failure_status_and_error(
        self, tmp_path: Path
    ) -> None:
        config, forge = self._config(tmp_path)
        integrator_report = {
            "status": IntegrationStatus.FAILURE,
            "error": "CI verification failed on temp branch",
            "failed": ["task-1947"],
            "failed_reasons": {"task-1947": "pytest failed"},
            "execution_failures": [{"cause": "ci_timeout", "stage": "ci"}],
        }

        _post_event_log_comment(
            config,
            self._report_with_completion(),
            integrator_report=integrator_report,
        )

        body = forge.add_comment.call_args.args[1]
        assert "failure" in body
        assert "CI verification failed on temp branch" in body
        assert "task-1947" in body
        assert "ci_timeout" in body
        assert "orchestune status -p 1946" in body

    @pytest.mark.parametrize(
        "integrator_report",
        [
            None,
            {"status": "success"},
            {"status": "no_done_tasks"},
            {"status": "semantic_review_pending"},
            {
                "status": "composite_failure",
                "details": {"issue_9999": {"status": "review_gate_blocked"}},
            },
        ],
    )
    def test_preserves_existing_format_when_normal_or_none(
        self, tmp_path: Path, integrator_report: dict | None
    ) -> None:
        config, forge = self._config(tmp_path)

        _post_event_log_comment(
            config,
            self._report_with_completion(),
            integrator_report=integrator_report,
        )

        body = forge.add_comment.call_args.args[1]
        assert "統合状態" not in body
        assert "review_gate_blocked" not in body

    def test_run_post_cycle_phases_forwards_integrator_report(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from orchestune.dispatch import dispatcher

        config, _ = self._config(tmp_path)
        report = self._report_with_completion()
        integrator_report = {
            "status": IntegrationStatus.REVIEW_GATE_BLOCKED,
            "child_review_gate_failures": [{"issue_number": 1947, "reason": "skipped"}],
        }
        mock_post = MagicMock(
            return_value=PhaseResult("post_event_log_comment", PhaseStatus.SUCCESS)
        )
        monkeypatch.setattr(
            dispatcher,
            "_process_parent_completion",
            lambda *_a, **_k: PhaseResult(
                "process_parent_completion", PhaseStatus.SUCCESS
            ),
        )
        monkeypatch.setattr(
            dispatcher,
            "_post_finding_notices",
            lambda *_a, **_k: PhaseResult("post_finding_notices", PhaseStatus.SUCCESS),
        )
        monkeypatch.setattr(dispatcher, "_post_event_log_comment", mock_post)

        _run_post_cycle_phases(
            config,
            report,
            semantic_review_enabled=False,
            auth_error=None,
            pre_integration_report=None,
            post_stopped=False,
            integrator_report=integrator_report,
        )

        mock_post.assert_called_once()
        assert mock_post.call_args.kwargs["integrator_report"] == integrator_report

    def _empty_report(self) -> CycleReport:
        return CycleReport(
            selected=[],
            quota_slots_available=1,
            lock_changes={"to_lock": [], "to_unlock": []},
            deviation_events=[],
            completion_events=[],
            promotion_events=[],
            applied=True,
        )

    def test_posts_comment_when_only_integration_block_exists(
        self, tmp_path: Path
    ) -> None:
        config, forge = self._config(tmp_path)
        forge.list_comments.return_value = []
        integrator_report = {
            "status": IntegrationStatus.REVIEW_GATE_BLOCKED,
            "child_review_gate_failures": [{"issue_number": 1947, "reason": "skipped"}],
        }

        result = _post_event_log_comment(
            config,
            self._empty_report(),
            integrator_report=integrator_report,
        )

        assert result.status == PhaseStatus.SUCCESS
        assert result.report == {"posted": True, "issue_number": 1946}
        body = forge.add_comment.call_args.args[1]
        assert "review_gate_blocked" in body
        assert "#1947" in body
        assert "skipped" in body

    def test_skips_duplicate_integration_only_comment_when_unchanged(
        self, tmp_path: Path
    ) -> None:
        config, forge = self._config(tmp_path)
        integrator_report = {
            "status": IntegrationStatus.REVIEW_GATE_BLOCKED,
            "child_review_gate_failures": [{"issue_number": 1947, "reason": "skipped"}],
        }
        forge.list_comments.return_value = []
        first = _post_event_log_comment(
            config, self._empty_report(), integrator_report=integrator_report
        )
        assert first.report == {"posted": True, "issue_number": 1946}
        posted_body = forge.add_comment.call_args.args[1]

        forge.add_comment.reset_mock()
        forge.list_comments.return_value = [{"body": posted_body}]
        second = _post_event_log_comment(
            config, self._empty_report(), integrator_report=integrator_report
        )

        assert second.status == PhaseStatus.SUCCESS
        assert second.report == {
            "posted": False,
            "reason": "duplicate integration status in this cycle",
        }
        forge.add_comment.assert_not_called()

    def test_renders_dependency_blocked_reasons_in_integration_details(
        self, tmp_path: Path
    ) -> None:
        config, forge = self._config(tmp_path)
        integrator_report = {
            "status": IntegrationStatus.FAILURE,
            "failed_reasons": {},
            "blocked_reasons": {
                "task-1948": "blocked by unmerged dependency task-1947"
            },
        }

        _post_event_log_comment(
            config,
            self._report_with_completion(),
            integrator_report=integrator_report,
        )

        body = forge.add_comment.call_args.args[1]
        assert "task-1948" in body
        assert "blocked by unmerged dependency task-1947" in body


class TestExecutionFinishedReason:
    """#1961: integration-execution:v1 の finished コメントに具体的な reason を記録する。"""

    def _state(self, fake_forge: MagicMock, tmp_path: Path) -> ExecutionState:
        policy = IntegrationExecutionPolicy()
        state = ExecutionState.create(
            parent_issue_number=1946,
            policy=policy,
            forge=fake_forge,
            original_root=tmp_path,
            temp_branch="integration/temp-1946",
        )
        state.begin_attempt(Target(1947, "task-1947", "abc12345"), "ci")
        return state

    def _ctx(self, fake_forge: MagicMock, tmp_path: Path) -> IntegrationContext:
        cfg = IntegratorConfig(
            parent_issue_number=1946,
            repository_root=tmp_path,
            apply=True,
            forge=fake_forge,
        )
        ctx = IntegrationContext(
            config=cfg,
            repository_root=tmp_path,
            original_root=tmp_path,
            base_branch=cfg.base_branch,
            temp_branch=cfg.temp_branch,
        )
        ctx.merged_tasks.append("task-1947")
        return ctx

    def test_records_review_gate_blocked_reason_on_finished_event(
        self, fake_forge: MagicMock, tmp_path: Path
    ) -> None:
        state = self._state(fake_forge, tmp_path)
        ctx = self._ctx(fake_forge, tmp_path)
        report: IntegrationReport = {
            "status": IntegrationStatus.REVIEW_GATE_BLOCKED,
            "child_review_gate_failures": [{"issue_number": 1947, "reason": "skipped"}],
        }

        SingleIssueIntegrator._finalize(ctx, state, report)

        events = state.store.read_events()
        finished = [e for e in events if e.event == "finished"]
        assert len(finished) == 1
        assert finished[0].outcome == "failed"
        assert finished[0].reason == "review_gate_blocked: #1947 (skipped)"

    def test_records_failure_error_reason_on_finished_event(
        self, fake_forge: MagicMock, tmp_path: Path
    ) -> None:
        state = self._state(fake_forge, tmp_path)
        ctx = self._ctx(fake_forge, tmp_path)
        report: IntegrationReport = {
            "status": IntegrationStatus.FAILURE,
            "error": "merge conflict on app.py\ndetails",
        }

        SingleIssueIntegrator._finalize(ctx, state, report)

        events = state.store.read_events()
        finished = [e for e in events if e.event == "finished"]
        assert len(finished) == 1
        assert finished[0].outcome == "failed"
        assert finished[0].reason == "failure: merge conflict on app.py"

    def test_records_failed_reasons_when_no_error_field(
        self, fake_forge: MagicMock, tmp_path: Path
    ) -> None:
        state = self._state(fake_forge, tmp_path)
        ctx = self._ctx(fake_forge, tmp_path)
        report: IntegrationReport = {
            "status": IntegrationStatus.PARTIAL_SUCCESS,
            "failed_reasons": {"task-1947": "ci failed\nmore"},
        }

        SingleIssueIntegrator._finalize(ctx, state, report)

        events = state.store.read_events()
        finished = [e for e in events if e.event == "finished"]
        assert len(finished) == 1
        assert finished[0].outcome == "failed"
        assert finished[0].reason == "partial_success: task-1947 (ci failed)"

    def test_keeps_reason_none_on_normal_success(
        self, fake_forge: MagicMock, tmp_path: Path
    ) -> None:
        state = self._state(fake_forge, tmp_path)
        ctx = self._ctx(fake_forge, tmp_path)
        report: IntegrationReport = {"status": IntegrationStatus.SUCCESS}

        SingleIssueIntegrator._finalize(ctx, state, report)

        events = state.store.read_events()
        finished = [e for e in events if e.event == "finished"]
        assert len(finished) == 1
        assert finished[0].outcome == "success"
        assert finished[0].reason is None

    def test_records_blocked_reasons_when_no_failed_reasons(
        self, fake_forge: MagicMock, tmp_path: Path
    ) -> None:
        state = self._state(fake_forge, tmp_path)
        ctx = self._ctx(fake_forge, tmp_path)
        report: IntegrationReport = {
            "status": IntegrationStatus.FAILURE,
            "failed_reasons": {},
            "blocked_reasons": {"task-1948": "waiting on task-1947"},
        }

        SingleIssueIntegrator._finalize(ctx, state, report)

        events = state.store.read_events()
        finished = [e for e in events if e.event == "finished"]
        assert len(finished) == 1
        assert finished[0].outcome == "failed"
        assert finished[0].reason == "failure: task-1948 (waiting on task-1947)"
