"""Tests for Integrator remote CI evidence mode and RemoteCiGateStep (#2221)."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import orchestune.integrator.git_ops as git_ops_mod
import orchestune.integrator.remote_ci_gate as remote_ci_gate_mod
from orchestune.config_contracts import ConfigError
from orchestune.config_schema import validate_toml_config
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.config.values import runtime_tuning_overrides
from orchestune.dispatch.pre_scheduling_integration import (
    _INTEGRATOR_SUCCESS_STATUSES,
    _build_integrator_config,
)
from orchestune.integrator import (
    IntegrationContext,
    IntegrationStatus,
    Integrator,
    IntegratorConfig,
    MergeAndTestStep,
)
from orchestune.integrator.timeout_policy import (
    DEFAULT_INTEGRATION_REMOTE_CI_TIMEOUT_SECONDS,
    IntegrationExecutionPolicy,
)
from orchestune.models import CommitCheck, IssueRecord, PrRecord, Task
from orchestune.remote_ci_checks import (
    CheckStatus,
    evaluate_required_checks,
    normalize_required_checks,
)
from orchestune.task_branch_resolution import ResolutionSource


def _make_task(
    issue_number: int = 101,
    subtask_id: str = "T1",
) -> Task:
    return Task(
        issue_number=issue_number,
        subtask_id=subtask_id,
        footprint=("src/a.py",),
        symbols=(),
        risk=False,
        priority="P1",
        progress_partial=False,
        status_labels=("status:done",),
        created_at="2026-12-06T00:00:00Z",
    )


class TestRemoteCiChecksL0:
    def test_normalize_deduplicates_and_strips(self) -> None:
        assert normalize_required_checks([" ci ", "", "lint", "ci"]) == ("ci", "lint")

    def test_evaluate_passed_pending_failed_missing(self) -> None:
        checks = (
            CommitCheck("ci", "check_run", True, "success", "https://example.com/ci"),
            CommitCheck("lint", "check_run", False, "", "https://example.com/lint"),
            CommitCheck("sec", "check_run", True, "failure", "https://example.com/sec"),
        )
        res_ok = evaluate_required_checks(["ci"], checks)
        assert res_ok.status == CheckStatus.PASSED
        assert len(res_ok.passed) == 1
        assert res_ok.passed[0].url == "https://example.com/ci"

        res_pending = evaluate_required_checks(["ci", "lint"], checks)
        assert res_pending.status == CheckStatus.PENDING
        assert [f.name for f in res_pending.pending] == ["lint"]

        res_failed = evaluate_required_checks(["ci", "lint", "sec"], checks)
        assert res_failed.status == CheckStatus.FAILED
        assert [f.name for f in res_failed.failed] == ["sec"]
        assert res_failed.failed[0].conclusion == "failure"
        assert res_failed.failed[0].url == "https://example.com/sec"

        res_missing = evaluate_required_checks(["ci", "other"], checks)
        assert res_missing.status == CheckStatus.MISSING
        assert res_missing.missing == ("other",)


class TestRemoteCiConfigWiring:
    def test_schema_and_dispatch_wiring(self, tmp_path: Path) -> None:
        validated = validate_toml_config(
            {
                "ci-evidence-source": "remote",
                "required-ci-checks": ["ci (ubuntu-latest)", "ci (windows-latest)"],
                "integration-remote-ci-timeout-seconds": 2400,
            }
        )
        assert validated["integration_remote_ci_timeout_seconds"] == 2400
        overrides = runtime_tuning_overrides(validated)
        assert overrides["ci_evidence_source"] == "remote"
        assert overrides["required_ci_checks"] == [
            "ci (ubuntu-latest)",
            "ci (windows-latest)",
        ]
        assert overrides["integration_remote_ci_timeout_seconds"] == 2400

        with pytest.raises(ConfigError):
            validate_toml_config({"integration-remote-ci-timeout-seconds": 0})

        cfg = DispatcherConfig(
            parent_issue_number=10,
            run_state_path=tmp_path / "run_state.json",
            worktree_root=tmp_path / "wt",
            log_dir=tmp_path / "logs",
            events_log_path=tmp_path / "events.jsonl",
            not_needed_review_state_path=tmp_path / "nn.json",
            report_dir=tmp_path / "reports",
            forge=MagicMock(),
            **overrides,
        )
        assert cfg.ci_evidence_source == "remote"
        assert cfg.required_ci_checks == (
            "ci (ubuntu-latest)",
            "ci (windows-latest)",
        )
        assert cfg.integration_remote_ci_timeout_seconds == 2400

        icfg = _build_integrator_config(cfg, semantic_review_enabled=True)
        assert icfg.ci_evidence_source == "remote"
        assert icfg.required_ci_checks == (
            "ci (ubuntu-latest)",
            "ci (windows-latest)",
        )
        assert icfg.integration_remote_ci_timeout_seconds == 2400
        assert icfg.execution_policy.integration_remote_ci_timeout_seconds == 2400

    def test_default_remote_ci_timeout_and_success_statuses(self) -> None:
        policy = IntegrationExecutionPolicy()
        assert (
            policy.integration_remote_ci_timeout_seconds
            == DEFAULT_INTEGRATION_REMOTE_CI_TIMEOUT_SECONDS
        )
        assert IntegrationStatus.REMOTE_CI_PENDING in _INTEGRATOR_SUCCESS_STATUSES

    def test_fail_closed_when_remote_without_required_checks(
        self, tmp_path: Path
    ) -> None:
        forge = MagicMock()
        cfg = IntegratorConfig(
            parent_issue_number=10,
            repository_root=tmp_path,
            apply=True,
            ci_evidence_source="remote",
            required_ci_checks=(),
            forge=forge,
        )
        ctx = IntegrationContext(
            config=cfg,
            repository_root=tmp_path,
            original_root=tmp_path,
            base_branch=cfg.base_branch,
            temp_branch=cfg.temp_branch,
            active_done_tasks=[_make_task()],
        )
        report = MergeAndTestStep().execute(ctx)
        assert report["status"] == IntegrationStatus.FAILURE
        assert "required_ci_checks" in report["error"]


@pytest.mark.integration
class TestRemoteCiIntegratorE2E:
    @staticmethod
    def _init_git_repo(tmp_path: Path) -> tuple[Path, Path]:
        remote = tmp_path / "remote.git"
        subprocess.run(["git", "init", "--bare", str(remote)], check=True)
        work = tmp_path / "work"
        subprocess.run(["git", "clone", str(remote), str(work)], check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=work, check=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=work,
            check=True,
        )
        (work / "README.md").write_text("init\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=work, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=work, check=True)
        subprocess.run(["git", "branch", "-M", "main"], cwd=work, check=True)
        subprocess.run(["git", "push", "-u", "origin", "main"], cwd=work, check=True)
        subprocess.run(
            ["git", "checkout", "-b", "parent/issue-10"], cwd=work, check=True
        )
        subprocess.run(
            ["git", "push", "-u", "origin", "parent/issue-10"],
            cwd=work,
            check=True,
        )
        return remote, work

    @staticmethod
    def _create_child_branch(
        work: Path,
        branch: str,
        filename: str,
        content: str,
        from_ref: str = "parent/issue-10",
    ) -> str:
        subprocess.run(
            ["git", "checkout", "-b", branch, from_ref], cwd=work, check=True
        )
        (work / filename).write_text(content, encoding="utf-8")
        subprocess.run(["git", "add", filename], cwd=work, check=True)
        subprocess.run(["git", "commit", "-m", f"add {filename}"], cwd=work, check=True)
        sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=work, text=True
        ).strip()
        subprocess.run(["git", "push", "-u", "origin", branch], cwd=work, check=True)
        subprocess.run(["git", "checkout", "parent/issue-10"], cwd=work, check=True)
        return sha

    def test_single_task_ff_short_circuit_skips_local_ci_and_pr_wait(
        self, tmp_path: Path
    ) -> None:
        _remote, work = self._init_git_repo(tmp_path)
        source_sha = self._create_child_branch(
            work, "task/issue-101-T1", "a.txt", "a\n"
        )

        forge = MagicMock()
        forge.supports_bounded_execution = True
        forge.with_timeout.return_value = forge
        forge.get_authenticated_user.return_value = "orchestune-bot"
        forge.get_trusted_collaborators.return_value = set()
        forge.get_actor_permission.return_value = "write"
        forge.list_open_prs.return_value = []
        forge.list_prs.return_value = []
        comments_1: dict[int, list[dict[str, object]]] = {}
        forge.get_actor_permission.return_value = "write"
        forge.add_comment.side_effect = lambda num, body: comments_1.setdefault(
            num, []
        ).append(
            {
                "id": len(comments_1.get(num, [])) + 1,
                "body": body,
                "author": "orchestune-bot",
                "user": {"login": "orchestune-bot"},
                "created_at": datetime.now(UTC).isoformat(),
            }
        )
        forge.create_issue_comment.side_effect = forge.add_comment.side_effect
        forge.list_comments.side_effect = lambda num: list(comments_1.get(num, []))
        forge.list_all_issue_comments.side_effect = lambda num: list(
            comments_1.get(num, [])
        )
        forge.get_issue_labels.return_value = ()
        forge.get_issue.return_value = IssueRecord(
            number=101,
            title="T1",
            body="```yaml\nsubtask_id: T1\nfootprint:\n  - a.txt\n```",
            labels=("status:done",),
            created_at="2026-12-06T00:00:00Z",
            state="OPEN",
            parent={"number": 10},
            blocked_by=(),
        )
        forge.list_issues_by_label.side_effect = (
            lambda label, state="open": [forge.get_issue.return_value]
            if label == "status:done"
            else []
        )
        forge.find_issues_by_parent.return_value = [forge.get_issue.return_value]
        forge.create_pull_request.return_value = 500
        forge.get_pull_request.return_value = PrRecord(
            number=500,
            head_ref="integration/temp-parent-issue-10-abc",
            changed_files=("a.txt",),
            base_ref="parent/issue-10",
            is_cross_repository=False,
            head_sha="deadbeef" * 5,
            created_at=datetime.now(UTC).isoformat(),
        )
        forge.list_commit_checks.return_value = (
            CommitCheck("ci", "check_run", True, "success", "https://example.com/1"),
        )
        forge.branch_exists.return_value = True

        cfg = IntegratorConfig(
            parent_issue_number=10,
            repository_root=work,
            apply=True,
            ci_evidence_source="remote",
            required_ci_checks=("ci",),
            child_review_gate="off",
            semantic_review_mode="off",
            enable_semantic_review=False,
            forge=forge,
        )

        with (
            patch.object(git_ops_mod, "run_ci_stages") as mock_local_ci,
            patch.object(git_ops_mod, "prepare_environment") as mock_prep_env,
        ):
            report = Integrator(cfg).run()

        mock_local_ci.assert_not_called()
        mock_prep_env.assert_not_called()
        assert report["status"] == IntegrationStatus.SUCCESS
        assert report["merged"] == ["T1"]
        forge.list_commit_checks.assert_called_with(source_sha)
        forge.delete_branch.assert_called()

    def test_pending_then_failed_or_timeout_cleans_up_temp_branch_and_pr(
        self, tmp_path: Path
    ) -> None:
        _remote, work = self._init_git_repo(tmp_path)
        sha1 = self._create_child_branch(work, "task/issue-101-T1", "a.txt", "a\n")
        sha2 = self._create_child_branch(work, "task/issue-102-T2", "b.txt", "b\n")

        issue1 = IssueRecord(
            number=101,
            title="T1",
            body="```yaml\nsubtask_id: T1\nfootprint:\n  - a.txt\n```",
            labels=("status:done",),
            created_at="2026-12-06T00:00:00Z",
            state="OPEN",
            parent={"number": 10},
            blocked_by=(),
        )
        issue2 = IssueRecord(
            number=102,
            title="T2",
            body="```yaml\nsubtask_id: T2\nfootprint:\n  - b.txt\n```",
            labels=("status:done",),
            created_at="2026-12-06T00:00:00Z",
            state="OPEN",
            parent={"number": 10},
            blocked_by=(),
        )

        comments_by_issue: dict[int, list[dict[str, object]]] = {}

        def _add_comment(num: int, body: str) -> None:
            comments_by_issue.setdefault(num, []).append(
                {
                    "id": len(comments_by_issue.get(num, [])) + 1,
                    "body": body,
                    "author": "orchestune-bot",
                    "user": {"login": "orchestune-bot"},
                    "created_at": datetime.now(UTC).isoformat(),
                }
            )

        def _list_comments(num: int) -> list[dict[str, object]]:
            return list(comments_by_issue.get(num, []))

        pr_head_holder: dict[str, str] = {}

        def _create_pr(head: str, base: str, title: str, body: str) -> int:
            pr_head_holder["head_ref"] = head
            pr_head_holder["base_ref"] = base
            pr_head_holder["head_sha"] = subprocess.check_output(
                ["git", "ls-remote", "origin", f"refs/heads/{head}"],
                cwd=work,
                text=True,
            ).split()[0]
            return 777

        def _get_pr(num: int) -> PrRecord:
            return PrRecord(
                number=777,
                head_ref=pr_head_holder["head_ref"],
                changed_files=("a.txt", "b.txt"),
                base_ref="parent/issue-10",
                is_cross_repository=False,
                head_sha=pr_head_holder["head_sha"],
                state="OPEN",
                created_at=datetime.now(UTC).isoformat(),
            )

        def _list_open_prs(*, include_files: bool = False) -> list[PrRecord]:
            if "head_ref" not in pr_head_holder:
                return []
            return [_get_pr(777)]

        forge = MagicMock()
        forge.supports_bounded_execution = True
        forge.with_timeout.return_value = forge
        forge.get_authenticated_user.return_value = "orchestune-bot"
        forge.get_trusted_collaborators.return_value = set()
        forge.get_actor_permission.return_value = "write"
        forge.add_comment.side_effect = _add_comment
        forge.create_issue_comment.side_effect = _add_comment
        forge.list_comments.side_effect = _list_comments
        forge.list_all_issue_comments.side_effect = _list_comments
        forge.create_pull_request.side_effect = _create_pr
        forge.get_pull_request.side_effect = _get_pr
        forge.list_open_prs.side_effect = _list_open_prs
        forge.list_issues_by_label.side_effect = (
            lambda label, state="open": [issue1, issue2]
            if label == "status:done"
            else []
        )
        forge.find_issues_by_parent.return_value = [issue1, issue2]
        forge.get_issue_labels.return_value = ()
        forge.branch_exists.return_value = True

        # Cycle 1: check is pending -> REMOTE_CI_PENDING, temp branch kept
        forge.list_commit_checks.return_value = (
            CommitCheck("ci", "check_run", False, "", "https://example.com/run/1"),
        )

        cfg = IntegratorConfig(
            parent_issue_number=10,
            repository_root=work,
            apply=True,
            ci_evidence_source="remote",
            required_ci_checks=("ci",),
            child_review_gate="off",
            semantic_review_mode="off",
            enable_semantic_review=False,
            forge=forge,
        )

        with patch.object(git_ops_mod, "run_ci_stages") as mock_local_ci:
            report1 = Integrator(cfg).run()

        mock_local_ci.assert_not_called()
        assert report1["status"] == IntegrationStatus.REMOTE_CI_PENDING
        assert report1["integration_pr_number"] == 777
        forge.close_pull_request.assert_not_called()
        forge.delete_branch.assert_not_called()

        # Cycle 2: check failed -> FAILURE, PR closed, temp branch deleted, child issues remanded
        forge.list_commit_checks.return_value = (
            CommitCheck(
                "ci", "check_run", True, "failure", "https://example.com/run/fail"
            ),
        )
        cfg2 = IntegratorConfig(
            parent_issue_number=10,
            repository_root=work,
            apply=True,
            ci_evidence_source="remote",
            required_ci_checks=("ci",),
            child_review_gate="off",
            semantic_review_mode="off",
            enable_semantic_review=False,
            forge=forge,
        )
        report2 = Integrator(cfg2).run()

        assert report2["status"] == IntegrationStatus.FAILURE
        assert "https://example.com/run/fail" in (report2.get("error") or "")
        forge.close_pull_request.assert_called_with(777)
        forge.delete_branch.assert_called_with(pr_head_holder["head_ref"])
        assert any(
            "https://example.com/run/fail" in str(c["body"])
            for c in comments_by_issue.get(101, [])
        )
        assert any(
            "https://example.com/run/fail" in str(c["body"])
            for c in comments_by_issue.get(102, [])
        )
        _ = sha1, sha2


class TestRemoteCiGateBoundaries:
    def test_dry_run_skips_remote_ci_gate(self, tmp_path: Path) -> None:
        from orchestune.integrator import RemoteCiGateStep

        forge = MagicMock()
        cfg = IntegratorConfig(
            parent_issue_number=10,
            repository_root=tmp_path,
            apply=False,
            ci_evidence_source="remote",
            required_ci_checks=("ci",),
            forge=forge,
        )
        ctx = IntegrationContext(
            config=cfg,
            repository_root=tmp_path,
            original_root=tmp_path,
            base_branch=cfg.base_branch,
            temp_branch=cfg.temp_branch,
            merged_tasks=["T1"],
        )
        report = RemoteCiGateStep().execute(ctx)
        assert report["status"] == IntegrationStatus.SUCCESS
        forge.list_commit_checks.assert_not_called()
        forge.get_pull_request.assert_not_called()

    def test_timeout_exceeded_fails_closed_and_cleans_up(self, tmp_path: Path) -> None:
        from orchestune.integrator import RemoteCiGateStep
        from orchestune.review.semantic_gate import (
            ChildSourceRef,
            IntegrationAttemptIdentity,
        )

        forge = MagicMock()
        forge.branch_exists.return_value = True
        old_created = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()
        forge.get_pull_request.return_value = PrRecord(
            number=888,
            head_ref="integration/temp-parent-issue-10-deadbeef",
            changed_files=("a.txt",),
            base_ref="parent/issue-10",
            is_cross_repository=False,
            head_sha="a" * 40,
            state="OPEN",
            created_at=old_created,
        )
        forge.list_commit_checks.return_value = (
            CommitCheck("ci", "check_run", False, "", "https://example.com/pending"),
        )
        cfg = IntegratorConfig(
            parent_issue_number=10,
            repository_root=tmp_path,
            apply=True,
            ci_evidence_source="remote",
            required_ci_checks=("ci", "lint"),
            integration_remote_ci_timeout_seconds=60,
            forge=forge,
        )
        task = _make_task()
        ctx = IntegrationContext(
            config=cfg,
            repository_root=tmp_path,
            original_root=tmp_path,
            base_branch=cfg.base_branch,
            temp_branch="integration/temp-parent-issue-10-deadbeef",
            active_done_tasks=[task],
            merged_tasks=["T1"],
            integration_pr_number=888,
            attempt_identity=IntegrationAttemptIdentity.create(
                10, "b" * 40, (ChildSourceRef(101, "T1", "c" * 40),)
            ),
        )
        report = RemoteCiGateStep().execute(ctx)
        assert report["status"] == IntegrationStatus.FAILURE
        assert "timed out after 60s" in (report.get("error") or "")
        assert "ci (in_progress)" in (report.get("error") or "")
        assert "lint (missing)" in (report.get("error") or "")
        forge.close_pull_request.assert_called_with(888)
        forge.delete_branch.assert_called_with(
            "integration/temp-parent-issue-10-deadbeef"
        )
        forge.add_label.assert_called_with(101, "status:queued")

    def test_short_circuit_falls_back_when_source_checks_not_passed(
        self, tmp_path: Path
    ) -> None:
        from orchestune.integrator import RemoteCiGateStep
        from orchestune.integrator.proofs import TaskIntegrationProof
        from orchestune.task_branch_resolution import (
            TaskBranchResolution,
        )

        forge = MagicMock()
        forge.get_pull_request.return_value = PrRecord(
            number=900,
            head_ref="integration/temp-parent-issue-10-abc",
            changed_files=("a.txt",),
            base_ref="parent/issue-10",
            is_cross_repository=False,
            head_sha="d" * 40,
            state="OPEN",
            created_at=datetime.now(UTC).isoformat(),
        )
        # source_sha has pending check -> must fall back to PR head_sha
        forge.list_commit_checks.side_effect = [
            (CommitCheck("ci", "check_run", False, "", "https://example.com/src"),),
            (
                CommitCheck(
                    "ci", "check_run", True, "success", "https://example.com/pr"
                ),
            ),
        ]
        cfg = IntegratorConfig(
            parent_issue_number=10,
            repository_root=tmp_path,
            apply=True,
            ci_evidence_source="remote",
            required_ci_checks=("ci",),
            forge=forge,
        )
        res = MagicMock(spec=TaskBranchResolution)
        ctx = IntegrationContext(
            config=cfg,
            repository_root=tmp_path,
            original_root=tmp_path,
            base_branch=cfg.base_branch,
            temp_branch=cfg.temp_branch,
            attempt_base_sha="b" * 40,
            merged_tasks=["T1"],
            merged_task_proofs={
                101: TaskIntegrationProof(
                    101,
                    "T1",
                    "task/issue-101-T1",
                    "c" * 40,
                    ResolutionSource.CANONICAL,
                    res,
                )
            },
            integration_pr_number=900,
        )
        with (
            patch.object(
                remote_ci_gate_mod, "check_fast_forward_identity", return_value=True
            ),
            patch.object(remote_ci_gate_mod, "run_git") as mock_git,
        ):
            mock_git.return_value = MagicMock(stdout="tree123\n")
            report = RemoteCiGateStep().execute(ctx)

        assert report["status"] == IntegrationStatus.SUCCESS
        assert forge.list_commit_checks.call_count == 2
        forge.list_commit_checks.assert_any_call("c" * 40)
        forge.list_commit_checks.assert_any_call("d" * 40)


@pytest.mark.integration
class TestRemoteCiMultiCyclePassAndNonFF:
    def test_pending_then_passed_advances_parent_and_cleans_temp(
        self, tmp_path: Path
    ) -> None:
        _remote, work = TestRemoteCiIntegratorE2E._init_git_repo(tmp_path)
        TestRemoteCiIntegratorE2E._create_child_branch(
            work, "task/issue-101-T1", "a.txt", "a\n"
        )
        # Advance parent/issue-10 so T1 is Non-FF (no short-circuit)
        subprocess.run(["git", "checkout", "parent/issue-10"], cwd=work, check=True)
        (work / "parent_only.txt").write_text("p\n", encoding="utf-8")
        subprocess.run(["git", "add", "parent_only.txt"], cwd=work, check=True)
        subprocess.run(["git", "commit", "-m", "parent advance"], cwd=work, check=True)
        subprocess.run(
            ["git", "push", "origin", "parent/issue-10"], cwd=work, check=True
        )

        issue1 = IssueRecord(
            number=101,
            title="T1",
            body="```yaml\nsubtask_id: T1\nfootprint:\n  - a.txt\n```",
            labels=("status:done",),
            created_at="2026-12-06T00:00:00Z",
            state="OPEN",
            parent={"number": 10},
            blocked_by=(),
        )
        comments: dict[int, list[dict[str, object]]] = {}

        def _add_comment(num: int, body: str) -> None:
            comments.setdefault(num, []).append(
                {
                    "id": len(comments.get(num, [])) + 1,
                    "body": body,
                    "author": "orchestune-bot",
                    "user": {"login": "orchestune-bot"},
                    "created_at": datetime.now(UTC).isoformat(),
                }
            )

        pr_holder: dict[str, str] = {}

        def _create_pr(head: str, base: str, title: str, body: str) -> int:
            pr_holder["head_ref"] = head
            pr_holder["head_sha"] = subprocess.check_output(
                ["git", "ls-remote", "origin", f"refs/heads/{head}"],
                cwd=work,
                text=True,
            ).split()[0]
            return 901

        def _get_pr(num: int) -> PrRecord:
            return PrRecord(
                number=901,
                head_ref=pr_holder["head_ref"],
                changed_files=("a.txt",),
                base_ref="parent/issue-10",
                is_cross_repository=False,
                head_sha=pr_holder["head_sha"],
                state="OPEN",
                created_at=datetime.now(UTC).isoformat(),
            )

        forge = MagicMock()
        forge.supports_bounded_execution = True
        forge.with_timeout.return_value = forge
        forge.get_authenticated_user.return_value = "orchestune-bot"
        forge.get_trusted_collaborators.return_value = set()
        forge.get_actor_permission.return_value = "write"
        forge.add_comment.side_effect = _add_comment
        forge.create_issue_comment.side_effect = _add_comment
        forge.list_comments.side_effect = lambda n: list(comments.get(n, []))
        forge.list_all_issue_comments.side_effect = lambda n: list(comments.get(n, []))
        forge.create_pull_request.side_effect = _create_pr
        forge.get_pull_request.side_effect = _get_pr
        forge.list_open_prs.side_effect = lambda **kw: (
            [_get_pr(901)] if "head_ref" in pr_holder else []
        )
        forge.list_issues_by_label.side_effect = (
            lambda label, state="open": [issue1] if label == "status:done" else []
        )
        forge.get_issue_labels.return_value = ()
        forge.branch_exists.return_value = True

        # Cycle 1: pending on PR
        forge.list_commit_checks.return_value = (
            CommitCheck("ci", "check_run", False, "", "https://example.com/pending"),
        )
        cfg1 = IntegratorConfig(
            parent_issue_number=10,
            repository_root=work,
            apply=True,
            ci_evidence_source="remote",
            required_ci_checks=("ci",),
            child_review_gate="off",
            semantic_review_mode="off",
            enable_semantic_review=False,
            forge=forge,
        )
        r1 = Integrator(cfg1).run()
        assert r1["status"] == IntegrationStatus.REMOTE_CI_PENDING

        # Cycle 2: passed on PR -> SUCCESS and temp branch deleted
        forge.list_commit_checks.return_value = (
            CommitCheck("ci", "check_run", True, "success", "https://example.com/ok"),
        )
        cfg2 = IntegratorConfig(
            parent_issue_number=10,
            repository_root=work,
            apply=True,
            ci_evidence_source="remote",
            required_ci_checks=("ci",),
            child_review_gate="off",
            semantic_review_mode="off",
            enable_semantic_review=False,
            forge=forge,
        )
        r2 = Integrator(cfg2).run()
        assert r2["status"] == IntegrationStatus.SUCCESS
        assert r2["merged"] == ["T1"]
        forge.delete_branch.assert_called_with(pr_holder["head_ref"])

    def test_transient_check_query_error_persists_resumable_state(
        self, tmp_path: Path
    ) -> None:
        from orchestune.integrator import RemoteCiGateStep
        from orchestune.review.semantic_gate import (
            ChildSourceRef,
            IntegrationAttemptIdentity,
        )

        forge = MagicMock()
        forge.get_pull_request.return_value = PrRecord(
            number=901,
            head_ref="integration/temp-parent-issue-10-abc",
            changed_files=("a.txt",),
            base_ref="parent/issue-10",
            is_cross_repository=False,
            head_sha="d" * 40,
            state="OPEN",
            created_at=datetime.now(UTC).isoformat(),
        )
        forge.list_commit_checks.side_effect = RuntimeError("transient 502")
        cfg = IntegratorConfig(
            parent_issue_number=10,
            repository_root=tmp_path,
            apply=True,
            ci_evidence_source="remote",
            required_ci_checks=("ci",),
            forge=forge,
        )
        ctx = IntegrationContext(
            config=cfg,
            repository_root=tmp_path,
            original_root=tmp_path,
            base_branch=cfg.base_branch,
            temp_branch="integration/temp-parent-issue-10-abc",
            merged_tasks=["T1"],
            integration_pr_number=901,
            attempt_identity=IntegrationAttemptIdentity.create(
                10, "b" * 40, (ChildSourceRef(101, "T1", "c" * 40),)
            ),
        )
        report = RemoteCiGateStep().execute(ctx)
        assert report["status"] == IntegrationStatus.FAILURE
        assert ctx.remote_ci_pending_recorded is True
        forge.add_comment.assert_called_once()
        assert "orchestune-remote-ci-state:v1" in forge.add_comment.call_args[0][1]

    def test_adopted_branch_checks_out_verified_pr_head(self, tmp_path: Path) -> None:
        from orchestune.integrator import RemoteCiGateStep
        from orchestune.review.semantic_gate import (
            ChildSourceRef,
            IntegrationAttemptIdentity,
        )

        forge = MagicMock()
        forge.get_pull_request.return_value = PrRecord(
            number=902,
            head_ref="integration/temp-parent-issue-10-abc",
            changed_files=("a.txt",),
            base_ref="parent/issue-10",
            is_cross_repository=False,
            head_sha="e" * 40,
            state="OPEN",
            created_at=datetime.now(UTC).isoformat(),
        )
        forge.list_commit_checks.return_value = (
            CommitCheck("ci", "check_run", True, "success", "https://example.com/ok"),
        )
        cfg = IntegratorConfig(
            parent_issue_number=10,
            repository_root=tmp_path,
            apply=True,
            ci_evidence_source="remote",
            required_ci_checks=("ci",),
            forge=forge,
        )
        ctx = IntegrationContext(
            config=cfg,
            repository_root=tmp_path,
            original_root=tmp_path,
            base_branch=cfg.base_branch,
            temp_branch="integration/temp-parent-issue-10-abc",
            attempt_base_sha="b" * 40,
            merged_tasks=["T1"],
            integration_pr_number=902,
            reuse_existing_temp_branch=False,
            attempt_identity=IntegrationAttemptIdentity.create(
                10, "b" * 40, (ChildSourceRef(101, "T1", "c" * 40),)
            ),
        )
        with (
            patch.object(remote_ci_gate_mod, "run_git") as mock_git,
            patch.object(
                remote_ci_gate_mod, "checkout_verified_attempt_head", return_value=True
            ) as mock_checkout,
        ):
            mock_git.return_value = MagicMock(stdout="f" * 40 + "\n")
            report = RemoteCiGateStep().execute(ctx)

        assert report["status"] == IntegrationStatus.SUCCESS
        mock_checkout.assert_called_once()
        assert mock_checkout.call_args[0][2] == "e" * 40

    def test_switching_to_local_mode_invalidates_remote_only_attempt(
        self, tmp_path: Path
    ) -> None:
        from orchestune.integrator.attempt import (
            RemoteCiAttemptStateV1,
            format_remote_ci_state_marker,
            prepare_attempt_context,
        )
        from orchestune.integrator.git_ops import IntegrationMerger

        _remote, work = TestRemoteCiIntegratorE2E._init_git_repo(tmp_path)
        sha1 = TestRemoteCiIntegratorE2E._create_child_branch(
            work, "task/issue-101-T1", "a.txt", "a\n"
        )
        base_sha = subprocess.check_output(
            ["git", "rev-parse", "parent/issue-10"], cwd=work, text=True
        ).strip()
        issue1 = IssueRecord(
            number=101,
            title="T1",
            body="```yaml\nsubtask_id: T1\nfootprint:\n  - a.txt\n```",
            labels=("status:done",),
            created_at="2026-12-06T00:00:00Z",
            state="OPEN",
            parent={"number": 10},
            blocked_by=(),
        )
        from orchestune.review.semantic_gate import (
            ChildSourceRef,
            IntegrationAttemptIdentity,
        )

        identity = IntegrationAttemptIdentity.create(
            10, base_sha, (ChildSourceRef(101, "T1", sha1),)
        )
        rstate = RemoteCiAttemptStateV1(
            attempt_id=identity.attempt_id,
            parent_issue_number=10,
            pr_number=905,
            base_sha=base_sha,
            head_sha=sha1,
            child_sources=identity.child_sources,
            started_at=datetime.now(UTC).isoformat(),
        )
        forge = MagicMock()
        forge.get_authenticated_user.return_value = "orchestune-bot"
        forge.get_trusted_collaborators.return_value = set()
        forge.get_actor_permission.return_value = "write"
        forge.list_open_prs.return_value = [
            PrRecord(
                number=905,
                head_ref=identity.temp_branch,
                changed_files=("a.txt",),
                base_ref="parent/issue-10",
                is_cross_repository=False,
                head_sha=sha1,
                state="OPEN",
            )
        ]
        forge.list_comments.return_value = [
            {
                "id": 1,
                "body": format_remote_ci_state_marker(rstate),
                "author": "orchestune-bot",
                "user": {"login": "orchestune-bot"},
                "created_at": datetime.now(UTC).isoformat(),
            }
        ]
        forge.branch_exists.return_value = True

        cfg = IntegratorConfig(
            parent_issue_number=10,
            repository_root=work,
            apply=True,
            ci_evidence_source="local",
            forge=forge,
        )
        ctx = IntegrationContext(
            config=cfg,
            repository_root=work,
            original_root=work,
            base_branch="origin/parent/issue-10",
            temp_branch=cfg.temp_branch,
            active_done_tasks=[_make_task(101, "T1")],
            task_branch_resolver=MagicMock(
                resolve=MagicMock(
                    return_value=MagicMock(
                        branch="task/issue-101-T1",
                        capability=MagicMock(can_integrate=True),
                    )
                )
            ),
        )
        _ = issue1
        merger = IntegrationMerger(work, work, ["true"], forge)
        status, error = prepare_attempt_context(ctx, merger)
        assert status is None and error is None
        forge.close_pull_request.assert_called_with(905)
        forge.delete_branch.assert_called_with(identity.temp_branch)


class TestRemoteCiStateMarkerSummary:
    def test_format_prepends_human_summary_and_roundtrips(self) -> None:
        from orchestune.integrator.attempt import (
            RemoteCiAttemptStateV1,
            format_remote_ci_state_marker,
            restore_latest_remote_ci_state,
        )
        from orchestune.review.semantic_gate import ChildSourceRef

        state = RemoteCiAttemptStateV1(
            attempt_id="att-1234567890ab",
            parent_issue_number=2270,
            pr_number=2280,
            base_sha="b" * 40,
            head_sha="abcdef1234567890" + "0" * 24,
            child_sources=(
                ChildSourceRef(2271, "sub-a", "1" * 40),
                ChildSourceRef(2272, "sub-b", "2" * 40),
            ),
            started_at="2026-12-06T00:00:00Z",
        )
        rendered = format_remote_ci_state_marker(state)
        lines = rendered.splitlines()
        assert len(lines) == 2
        assert lines[0].startswith("⏳ Orchestune remote CI state:")
        assert "parent=#2270" in lines[0]
        assert "head=abcdef123456" in lines[0]
        assert "tasks=sub-a, sub-b" in lines[0]
        assert lines[1].startswith("<!-- orchestune-remote-ci-state:v1 ")
        assert lines[1].endswith(" -->")
        assert restore_latest_remote_ci_state([rendered]) == state

    def test_format_sanitizes_html_markers_and_newlines_in_summary(self) -> None:
        from orchestune.integrator.attempt import (
            RemoteCiAttemptStateV1,
            format_remote_ci_state_marker,
            restore_latest_remote_ci_state,
        )
        from orchestune.review.semantic_gate import ChildSourceRef

        state = RemoteCiAttemptStateV1(
            attempt_id="att-1234567890ab",
            parent_issue_number=10,
            pr_number=20,
            base_sha="b" * 40,
            head_sha="c" * 40,
            child_sources=(ChildSourceRef(11, "bad\n<!-- fake -->\rtask", "1" * 40),),
            started_at="2026-12-06T00:00:00Z",
        )
        rendered = format_remote_ci_state_marker(state)
        lines = rendered.splitlines()
        assert len(lines) == 2
        assert "<!--" not in lines[0]
        assert "-->" not in lines[0]
        assert restore_latest_remote_ci_state([rendered]) == state

    def test_restore_accepts_legacy_marker_only_comment(self) -> None:
        import json

        from orchestune.integrator.attempt import (
            RemoteCiAttemptStateV1,
            restore_latest_remote_ci_state,
        )
        from orchestune.review.semantic_gate import ChildSourceRef

        state = RemoteCiAttemptStateV1(
            attempt_id="att-legacy",
            parent_issue_number=10,
            pr_number=20,
            base_sha="b" * 40,
            head_sha="c" * 40,
            child_sources=(ChildSourceRef(11, "T1", "1" * 40),),
            started_at="2026-12-06T00:00:00Z",
        )
        payload = json.dumps(state.to_dict(), sort_keys=True, separators=(",", ":"))
        legacy_body = f"<!-- orchestune-remote-ci-state:v1 {payload} -->"
        assert restore_latest_remote_ci_state([legacy_body]) == state

    def test_attempt_state_module_exports_and_attempt_reexports(self) -> None:
        from orchestune.integrator import attempt, attempt_state

        for symbol in (
            "RemoteCiAttemptStateV1",
            "format_remote_ci_state_marker",
            "restore_latest_remote_ci_state",
            "OpenAttempt",
            "AttemptSelection",
            "select_attempt_children",
            "_attempt_matches",
            "_reject_finalization_identity",
        ):
            assert getattr(attempt, symbol) is getattr(attempt_state, symbol)
