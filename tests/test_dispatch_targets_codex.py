import json
import subprocess
from unittest.mock import call, patch

import pytest

from orchestune.dispatch import dispatcher, targets
from orchestune.dispatch.targets import (
    CodexCloudDispatchTarget,
    DispatchHandle,
)
from orchestune.models import PrRecord, Task
from orchestune.outcome_record import OutcomeRecord


def _task(issue_number=1, subtask_id="task-a", footprint=("src/foo.py",)):
    return Task(
        issue_number=issue_number,
        subtask_id=subtask_id,
        footprint=footprint,
        symbols=(),
        risk=False,
        priority="medium",
        progress_partial=False,
        status_labels=("status:queued",),
        created_at="2026-01-01T00:00:00+00:00",
    )


class TestCodexCloudDispatchTarget:
    @pytest.fixture(autouse=True)
    def _inject_forge(self, fake_forge):
        self.forge = fake_forge

    def test_launch_pushes_branch_and_submits_codex_cloud_task(self, tmp_path):
        target = CodexCloudDispatchTarget("env_123", log_dir=tmp_path / "logs")
        exec_output = "Task created: https://chatgpt.com/codex/tasks/task_e_6a8859c41f24832ab443a9db2294023d\n"
        push_result = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        submit_result = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=exec_output, stderr=""
        )
        with patch(
            "orchestune.dispatch.targets.subprocess.run",
            side_effect=[push_result, submit_result],
        ) as mock_run:
            handle = target.launch(_task(), "claude/issue-1-task-a", tmp_path / "wt")

        push_call, submit_call = mock_run.call_args_list
        assert push_call.args[0] == [
            "git",
            "push",
            "--set-upstream",
            "origin",
            "claude/issue-1-task-a",
        ]
        command = submit_call.args[0]
        assert command[:7] == [
            "codex",
            "cloud",
            "exec",
            "--env",
            "env_123",
            "--branch",
            "claude/issue-1-task-a",
        ]
        assert "#1" in command[-1]
        assert "非対話" in command[-1]
        assert handle.pid is None
        assert handle.external_id == "task_e_6a8859c41f24832ab443a9db2294023d"
        assert (
            handle.external_url
            == "https://chatgpt.com/codex/tasks/task_e_6a8859c41f24832ab443a9db2294023d"
        )
        assert handle.branch_name == "claude/issue-1-task-a"
        assert handle.issue_number == 1
        log_file = tmp_path / "logs" / "claude-issue-1-task-a.log"
        assert log_file.read_text(encoding="utf-8") == exec_output

    def test_launch_instructs_base_branch(self, tmp_path):
        target = CodexCloudDispatchTarget("env_123", log_dir=tmp_path / "logs")
        exec_output = "Task created: https://chatgpt.com/codex/tasks/task_e_6a8859c41f24832ab443a9db2294023d\n"
        push_result = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        submit_result = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=exec_output, stderr=""
        )
        with patch(
            "orchestune.dispatch.targets.subprocess.run",
            side_effect=[push_result, submit_result],
        ) as mock_run:
            target.launch(
                _task(),
                "claude/issue-1-task-a",
                tmp_path / "wt",
                base_branch="parent/issue-700",
            )

        _, submit_call = mock_run.call_args_list
        prompt = submit_call.args[0][-1]
        assert "parent/issue-700" in prompt
        assert "--base parent/issue-700" in prompt

    def test_launch_with_execution_selection_passes_model_and_reasoning_effort(
        self, tmp_path
    ):
        from orchestune.dispatch.execution_profiles import ExecutionSelection

        target = CodexCloudDispatchTarget("env_123", log_dir=tmp_path / "logs")
        push_result = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        submit_result = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="task_123\n", stderr=""
        )
        selection = ExecutionSelection(
            profile="deep",
            model="o3-mini",
            reasoning_effort="high",
            reason="test",
        )
        with patch(
            "orchestune.dispatch.targets.subprocess.run",
            side_effect=[push_result, submit_result],
        ) as mock_run:
            target.launch(
                _task(),
                "claude/issue-1-task-a",
                tmp_path / "wt",
                execution_selection=selection,
            )

        submit_call = mock_run.call_args_list[1]
        command = submit_call.args[0]
        assert "--model" in command
        model_idx = command.index("--model")
        assert command[model_idx + 1] == "o3-mini"
        assert "-c" in command
        c_idx = command.index("-c")
        assert command[c_idx + 1] == "model_reasoning_effort=high"

    def test_launch_fallback_when_output_has_no_task_id(self, tmp_path):
        target = CodexCloudDispatchTarget("env_123", log_dir=tmp_path / "logs")
        push_result = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        submit_result = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="Submitting task to cloud...\n", stderr=""
        )
        with patch(
            "orchestune.dispatch.targets.subprocess.run",
            side_effect=[push_result, submit_result],
        ):
            handle = target.launch(_task(), "claude/issue-1-task-a", tmp_path / "wt")

        assert handle.external_id == "codex-cloud:claude/issue-1-task-a"
        assert handle.external_url is None
        assert handle.branch_name == "claude/issue-1-task-a"
        assert handle.issue_number == 1

    def test_launch_force_pushes_after_rebase(self, tmp_path):
        """#384: 自動リベースによる再launchでは--force-with-leaseでpushする。"""
        target = CodexCloudDispatchTarget("env_123", log_dir=tmp_path / "logs")
        push_result = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        submit_result = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        with patch(
            "orchestune.dispatch.targets.subprocess.run",
            side_effect=[push_result, submit_result],
        ) as mock_run:
            target.launch(
                _task(), "claude/issue-1-task-a", tmp_path / "wt", force_push=True
            )

        push_call = mock_run.call_args_list[0]
        assert push_call.args[0] == [
            "git",
            "push",
            "--force-with-lease",
            "--set-upstream",
            "origin",
            "claude/issue-1-task-a",
        ]

    def test_launch_propagates_codex_cloud_submission_failure(self, tmp_path):
        target = CodexCloudDispatchTarget("env_123", log_dir=tmp_path / "logs")
        push_result = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        submission_result = subprocess.CompletedProcess(
            args=["codex", "cloud", "exec"],
            returncode=1,
            stdout="error: unauthorized\n",
            stderr="fatal error\n",
        )
        with patch(
            "orchestune.dispatch.targets.subprocess.run",
            side_effect=[push_result, submission_result],
        ):
            with pytest.raises(subprocess.CalledProcessError) as error:
                target.launch(_task(), "claude/issue-1-task-a", tmp_path / "wt")

        assert error.value.returncode == 1
        log_file = tmp_path / "logs" / "claude-issue-1-task-a.log"
        assert log_file.exists()
        assert "error: unauthorized\nfatal error\n" in log_file.read_text(
            encoding="utf-8"
        )

    def test_fetch_codex_cloud_task_status(self):
        target = CodexCloudDispatchTarget("env_123")
        payload = json.dumps(
            {
                "items": [
                    {"id": "task_1", "status": "running"},
                    {"id": "task_2", "status": "READY"},
                    {"id": "task_3", "status": None},
                    "not_a_dict",
                ],
                "cursor": None,
            }
        )
        with patch(
            "orchestune.dispatch.targets.subprocess.run",
            return_value=subprocess.CompletedProcess(
                args=[], returncode=0, stdout=payload, stderr=""
            ),
        ):
            assert target._fetch_task_status("task_1") == "running"
            assert target._fetch_task_status("task_2") == "ready"
            assert target._fetch_task_status("task_3") is None
            assert target._fetch_task_status("task_nonexistent") is None

    def test_fetch_codex_cloud_task_status_pagination(self):
        target = CodexCloudDispatchTarget("env_123")
        page1 = json.dumps(
            {
                "items": [{"id": "task_1", "status": "ready"}],
                "cursor": "cursor_page2",
            }
        )
        page2 = json.dumps(
            {
                "items": [{"id": "task_target", "status": "failed"}],
                "cursor": None,
            }
        )
        with patch(
            "orchestune.dispatch.targets.subprocess.run",
            side_effect=[
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=page1, stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=page2, stderr=""
                ),
            ],
        ) as mock_run:
            status = target._fetch_task_status("task_target")

        assert status == "failed"
        assert mock_run.call_count == 2
        first_call_cmd = mock_run.call_args_list[0].args[0]
        second_call_cmd = mock_run.call_args_list[1].args[0]
        assert "--cursor" not in first_call_cmd
        assert second_call_cmd[-2:] == ["--cursor", "cursor_page2"]

    def test_fetch_codex_cloud_task_status_handles_errors(self):
        target = CodexCloudDispatchTarget("env_123")
        with patch(
            "orchestune.dispatch.targets.subprocess.run",
            return_value=subprocess.CompletedProcess(
                args=[], returncode=1, stdout="", stderr="CLI error"
            ),
        ):
            assert target._fetch_task_status("task_1") is None

        with patch(
            "orchestune.dispatch.targets.subprocess.run",
            return_value=subprocess.CompletedProcess(
                args=[], returncode=0, stdout="not json", stderr=""
            ),
        ):
            assert target._fetch_task_status("task_1") is None

        with patch(
            "orchestune.dispatch.targets.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="codex", timeout=30),
        ):
            assert target._fetch_task_status("task_1") is None

    def test_launch_with_bare_task_id_in_output(self, tmp_path):
        target = CodexCloudDispatchTarget("env_123", log_dir=tmp_path / "logs")
        push_result = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        submit_result = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="Created task_bare_999 successfully\n",
            stderr="",
        )
        with patch(
            "orchestune.dispatch.targets.subprocess.run",
            side_effect=[push_result, submit_result],
        ):
            handle = target.launch(_task(), "claude/issue-1-task-a", tmp_path / "wt")

        assert handle.external_id == "task_bare_999"
        assert handle.external_url is None
        assert handle.branch_name == "claude/issue-1-task-a"

    def test_completion_status_when_cloud_task_failed(self):
        target = CodexCloudDispatchTarget("env_123")
        handle = DispatchHandle(
            external_id="task_fail_1",
            branch_name="claude/issue-1-task-a",
            issue_number=1,
        )
        with (
            patch.object(self.forge, "list_prs", return_value=[]),
            patch.object(
                target, "_fetch_task_status", autospec=True, return_value="failed"
            ),
        ):
            assert target.completion_status(handle, forge=self.forge) == "abandoned"
            assert target.is_complete(handle, forge=self.forge) is False

    def test_completion_status_when_cloud_task_cancelled(self):
        target = CodexCloudDispatchTarget("env_123")
        handle = DispatchHandle(
            external_id="task_cancel_1",
            branch_name="claude/issue-1-task-a",
            issue_number=1,
        )
        with (
            patch.object(self.forge, "list_prs", return_value=[]),
            patch.object(
                target, "_fetch_task_status", autospec=True, return_value="cancelled"
            ),
        ):
            assert target.completion_status(handle, forge=self.forge) == "abandoned"
            assert target.is_complete(handle, forge=self.forge) is False

    def test_completion_status_when_cloud_task_running(self):
        target = CodexCloudDispatchTarget("env_123")
        handle = DispatchHandle(
            external_id="task_run_1",
            branch_name="claude/issue-1-task-a",
            issue_number=1,
        )
        with (
            patch.object(self.forge, "list_prs", return_value=[]),
            patch.object(
                target, "_fetch_task_status", autospec=True, return_value="running"
            ),
        ):
            assert target.completion_status(handle, forge=self.forge) == "pending"
            assert target.is_complete(handle, forge=self.forge) is False

    def test_completion_status_when_forge_fails_returns_pending_and_does_not_abandon(
        self,
    ):
        target = CodexCloudDispatchTarget("env_123")
        handle = DispatchHandle(
            external_id="task_fail_1",
            branch_name="claude/issue-1-task-a",
            issue_number=1,
        )
        with (
            patch.object(
                self.forge,
                "list_prs",
                side_effect=RuntimeError("GitHub API outage"),
            ),
            patch.object(
                target, "_fetch_task_status", autospec=True, return_value="failed"
            ) as mock_fetch,
        ):
            assert target.completion_status(handle, forge=self.forge) == "pending"
            assert target.is_complete(handle, forge=self.forge) is False
            mock_fetch.assert_not_called()

    def test_completion_status_when_comments_lookup_fails_returns_pending_and_does_not_abandon(
        self,
    ):
        target = CodexCloudDispatchTarget("env_123")
        handle = DispatchHandle(
            external_id="task_fail_1",
            branch_name="claude/issue-1-task-a",
            issue_number=1,
        )
        with (
            patch.object(
                self.forge,
                "list_prs",
                return_value=[
                    PrRecord(
                        number=1,
                        head_ref="claude/issue-1-task-a",
                        changed_files=(),
                        state="OPEN",
                    )
                ],
            ),
            patch.object(
                self.forge,
                "list_comments",
                side_effect=RuntimeError("GitHub comments outage"),
            ),
            patch.object(
                target, "_fetch_task_status", autospec=True, return_value="failed"
            ) as mock_fetch,
        ):
            assert target.completion_status(handle, forge=self.forge) == "pending"
            assert target.is_complete(handle, forge=self.forge) is False
            mock_fetch.assert_not_called()

    def test_is_complete_when_pr_is_open_for_task_branch(self):
        """#998: `_check_open_prs_outcome`（`dispatch/targets.py`、共有ヘルパー）は
        PRコメントを読まずIssueコメントのみを正本とするよう変更された。
        `handle.issue_number`が未設定な場合でも、マッチしたPRの
        `closes_issue_numbers`から対象Issueを解決できるようにしたため、
        フィクスチャへ`closes_issue_numbers`を追加した。"""
        target = CodexCloudDispatchTarget("env_123")
        outcome = OutcomeRecord(result="done", issue=1, pr=1)
        with (
            patch.object(
                self.forge,
                "list_prs",
                return_value=[
                    PrRecord(
                        number=1,
                        head_ref="claude/issue-1-task-a",
                        changed_files=(),
                        closes_issue_numbers=(1,),
                    )
                ],
            ),
            patch.object(
                self.forge,
                "list_comments",
                return_value=[
                    {"body": outcome.render(), "created_at": "2026-01-01T00:00:00Z"}
                ],
            ),
        ):
            assert (
                target.is_complete(
                    DispatchHandle(branch_name="claude/issue-1-task-a"),
                    forge=self.forge,
                )
                is True
            )

    def test_is_complete_when_matching_issue_pr_was_already_merged(self):
        """#210: merged PRs remain completion signals for Codex Cloud."""
        target = CodexCloudDispatchTarget("env_123")
        merged_pr = PrRecord(
            number=210,
            head_ref="codex/unexpected-branch",
            changed_files=(),
            closes_issue_numbers=(210,),
            state="MERGED",
        )
        with patch.object(
            self.forge,
            "list_prs",
            return_value=[merged_pr],
        ) as mock_list_prs:
            handle = DispatchHandle(
                branch_name="codex/issue-210-task-a",
                issue_number=210,
            )
            assert target.is_complete(handle, forge=self.forge) is True
        mock_list_prs.assert_called_once_with(state="all")


class TestCodexExecutionStatus:
    """#1154: 外部実行の停止証拠。PR・成果物は参照しない。"""

    def _status(self, provider_status, external_id="task_1"):
        target = CodexCloudDispatchTarget("env_123")
        handle = DispatchHandle(external_id=external_id)
        with patch.object(target, "_fetch_task_status", return_value=provider_status):
            return target.execution_status(handle)

    @pytest.mark.parametrize("status", ["failed", "cancelled", "canceled", "error"])
    def test_terminal_failures_are_stopped(self, status):
        assert self._status(status) == "stopped"

    @pytest.mark.parametrize("status", ["ready", "applied"])
    def test_terminal_successes_are_stopped(self, status):
        assert self._status(status) == "stopped"

    @pytest.mark.parametrize("status", ["running", "pending"])
    def test_in_flight_states_are_running(self, status):
        assert self._status(status) == "running"

    @pytest.mark.parametrize("status", [None, "something-new"])
    def test_unverified_vocabulary_is_unknown(self, status):
        assert self._status(status) == "unknown"

    def test_fallback_branch_id_is_unknown_without_querying(self):
        target = CodexCloudDispatchTarget("env_123")
        with patch.object(target, "_fetch_task_status") as fetch:
            status = target.execution_status(
                DispatchHandle(external_id="codex-cloud:claude/issue-1")
            )
        assert status == "unknown"
        fetch.assert_not_called()

    def test_provider_exception_is_unknown(self):
        target = CodexCloudDispatchTarget("env_123")
        with patch.object(target, "_fetch_task_status", side_effect=OSError("x")):
            assert target.execution_status(DispatchHandle(external_id="t")) == "unknown"


def test_cloud_pages_shared_lazily_across_status_checks():
    target = CodexCloudDispatchTarget("env")
    a, b, c = (DispatchHandle(external_id=k) for k in "ABC")
    pages = [
        (
            [
                {"id": "A", "status": "FAILED"},
                {"id": "B", "status": "running"},
                {"id": "empty"},
            ],
            "p2",
            True,
        ),
        (
            [{"id": "A", "status": "running"}, {"id": "C", "status": "ready"}],
            "p3",
            True,
        ),
        ([{"id": "D", "status": "running"}], None, True),
    ]
    with (
        patch.object(
            targets,
            "task_pr_completion_status",
            return_value="pending",
        ),
        patch.object(targets, "_fetch_codex_cloud_page", side_effect=pages) as fetch,
    ):
        assert target.completion_status(a) == "abandoned"
        assert target.execution_status(b) == "running"
        assert target.execution_status(DispatchHandle(external_id="empty")) == "unknown"
        assert fetch.call_args_list == [call("env", None)]
        assert target.execution_status(c) == "stopped"
        assert target.completion_status(a) == "abandoned"
        assert target.execution_status(c) == "stopped"
        assert fetch.call_args_list == [call("env", None), call("env", "p2")]
        assert target.completion_status(DispatchHandle(external_id="X")) == "pending"
        assert target.execution_status(DispatchHandle(external_id="Y")) == "unknown"
        assert fetch.call_args_list == [
            call("env", None),
            call("env", "p2"),
            call("env", "p3"),
        ]


def test_cloud_retry_then_cursor_loop():
    target = CodexCloudDispatchTarget("env")
    c = DispatchHandle(external_id="C")
    pages = [
        ([{"id": "A", "status": "running"}], "next", True),
        ([], None, False),
        ([{"id": "C", "status": "ready"}], "next", True),
    ]
    with patch.object(targets, "_fetch_codex_cloud_page", side_effect=pages) as fetch:
        assert target.execution_status(c) == "unknown"
        assert target.execution_status(DispatchHandle(external_id="A")) == "running"
        assert target.execution_status(c) == "stopped"
        assert target.execution_status(DispatchHandle(external_id="X")) == "unknown"
        assert fetch.call_args_list == [
            call("env", None),
            call("env", "next"),
            call("env", "next"),
        ]


def test_cloud_search_isolated_by_environment_and_dispatch_cycle():
    from types import SimpleNamespace

    target = CodexCloudDispatchTarget("one")
    config = SimpleNamespace(apply=False, dispatch_target=target)

    def check(config, **kwargs):
        return config.dispatch_target._fetch_task_status("A")

    pages = [
        ([{"id": "A", "status": s}], None, True) for s in ("running", "failed", "ready")
    ]
    with (
        patch.object(dispatcher, "_run_dry_run_dispatcher", side_effect=check),
        patch.object(targets, "_fetch_codex_cloud_page", side_effect=pages) as fetch,
    ):
        assert dispatcher._run_dispatcher(config) == "running"
        target._environment_id = "two"
        assert target._fetch_task_status("A") == "failed"
        target._environment_id = "one"
        assert dispatcher._run_dispatcher(config) == "ready"
        assert fetch.call_args_list == [
            call("one", None),
            call("two", None),
            call("one", None),
        ]


@pytest.mark.parametrize(
    ("pr", "external", "expected"),
    [
        ("completed", "A", "completed"),
        ("unknown", "A", "pending"),
        ("pending", None, "pending"),
        ("pending", "", "pending"),
        ("pending", "codex-cloud:x", "pending"),
    ],
)
def test_cloud_skipped_without_real_id_or_pending_pr(pr, external, expected):
    target = CodexCloudDispatchTarget("env")
    handle = DispatchHandle(external_id=external)
    with (
        patch.object(targets, "task_pr_completion_status", return_value=pr),
        patch.object(targets, "_fetch_codex_cloud_page") as fetch,
    ):
        assert target.completion_status(handle) == expected
        if pr == "pending":
            assert target.execution_status(handle) == "unknown"
        fetch.assert_not_called()
