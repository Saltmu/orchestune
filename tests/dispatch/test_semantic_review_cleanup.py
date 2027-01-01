"""Cleanup of invalidated Layer-2 attempts in the Dispatcher post-cycle (#1440)."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest

from orchestune.dispatch.pre_scheduling_integration import (
    _advance_pending_semantic_reviews,
)
from orchestune.dispatch.result import PhaseStatus
from orchestune.dispatch.semantic_review.adapters import (
    SemanticOperationResult,
    poll_semantic_operation,
)
from orchestune.dispatch.semantic_review.postcycle import (
    advance_pending_semantic_reviews,
)
from orchestune.forge import ForgeAuthError
from orchestune.infra.git_cli import ConditionalBranchDeletionResult as Deletion
from orchestune.integrator.attempt_cleanup import RemoteRefPorts
from orchestune.models import PrRecord
from orchestune.review.semantic_gate import (
    SemanticFixResultV1,
    SemanticOperationStatus,
    format_semantic_fix_result_marker,
)
from tests.dispatch.test_postcycle_semantic_review import (
    ATTEMPT,
    HEAD,
    IDENTITY,
    PARENT,
    PR,
    T0,
    P,
    World,
)

BRANCH = IDENTITY.temp_branch
JOB = f"{ATTEMPT[:12]}-fix-0"


class CleanupWorld(World):
    """`World` whose PR can be closed, with a remote that holds the temp branch."""

    def __init__(self, tmp_path: Path, **config: Any) -> None:
        self.pr_state = "OPEN"
        self.remote = {BRANCH: HEAD}
        self.lease_calls: list[tuple[str, str]] = []
        self.fail_listing_after: int | None = None
        super().__init__(tmp_path, **config)

    def record(self) -> PrRecord:
        return PrRecord(
            number=PR,
            head_ref=BRANCH,
            changed_files=(),
            base_ref=f"parent/issue-{PARENT}",
            is_cross_repository=False,
            head_sha=self.pr_head,
            state=self.pr_state,
        )

    def forge(self) -> MagicMock:
        forge = super().forge()

        def list_open(*_: Any, **__: Any) -> list[PrRecord]:
            if self.fail_listing_after is not None:
                if self.fail_listing_after == 0:
                    raise RuntimeError("listing failed")
                self.fail_listing_after -= 1
            return [self.record()] if self.pr_state == "OPEN" else []

        def list_prs(
            state: str = "open", head: str | None = None, **_: Any
        ) -> list[PrRecord]:
            record = self.record()
            wanted = state == "all" or record.state.casefold() == state
            return [record] if wanted and head in {None, BRANCH} else []

        forge.list_open_prs.side_effect = list_open
        forge.list_prs.side_effect = list_prs
        forge.get_pull_request.side_effect = lambda _n: self.record()
        forge.close_pull_request.side_effect = lambda _n: setattr(
            self, "pr_state", "CLOSED"
        )
        return forge

    def refs_port(self) -> RemoteRefPorts:
        def delete(_root: Any, branch: str, expected: str) -> Deletion:
            self.lease_calls.append((branch, expected))
            self.remote.pop(branch, None)
            return Deletion.DELETED

        return RemoteRefPorts(
            list_refs=lambda _r, _p: dict(self.remote),
            parent_tip=lambda _r, _p: "c" * 40,
            delete_ref=delete,
        )

    def advance(self, *, minutes: float = 1, real_poll: bool = False) -> dict[str, Any]:
        self.clock += timedelta(minutes=minutes)
        operations = self.operations()
        if real_poll:
            operations = replace(operations, poll=poll_semantic_operation)
        return advance_pending_semantic_reviews(
            self.config,
            now=self.clock,
            repository_root=Path("."),
            worker_id="w1",
            verify_ci_fn=self.verify_ci,
            operations=operations,
            claims=self.claims(),
            remote_head_fn=self.refs.get,
            cleanup_refs=self.refs_port(),
        )


@pytest.fixture
def world(tmp_path: Path) -> CleanupWorld:
    return CleanupWorld(tmp_path)


def _notices(world: CleanupWorld) -> list[str]:
    return [c["body"] for c in world.comments[PR] if "orchestune:notice:" in c["body"]]


class TestCleanupInThePostCycle:
    def test_an_invalidated_attempt_is_closed_and_its_branch_deleted(
        self, world: CleanupWorld
    ) -> None:
        world.seed(phase=P.INVALIDATED)

        result = world.advance()

        assert [a["status"] for a in result["attempts"]] == ["no_pending_attempt"]
        (cleanup,) = result["cleanup"]
        assert cleanup["status"] == "cleaned" and cleanup["pr_number"] == PR
        assert cleanup["attempt_id"] == ATTEMPT
        assert world.pr_state == "CLOSED" and world.remote == {}
        assert world.lease_calls == [(BRANCH, HEAD)]
        assert len(_notices(world)) == 1

    def test_the_second_cycle_has_nothing_to_do(self, world: CleanupWorld) -> None:
        world.seed(phase=P.INVALIDATED)
        world.advance()
        notices = len(world.comments[PR])

        assert world.advance()["cleanup"] == []
        assert len(world.comments[PR]) == notices

    def test_the_cleanup_runs_alongside_a_pending_review_pass(
        self, world: CleanupWorld
    ) -> None:
        world.seed(phase=P.REVIEW_PENDING, round=1, round_started_at=T0.isoformat())

        result = world.advance()

        assert result["cleanup"] == []
        assert world.pr_state == "OPEN" and world.lease_calls == []

    def test_dry_run_only_reports_the_plan(self, tmp_path: Path) -> None:
        world = CleanupWorld(tmp_path, apply=False)
        world.seed(phase=P.INVALIDATED)

        (cleanup,) = world.advance()["cleanup"]

        assert cleanup["status"] == "planned"
        assert cleanup["done"] == ["notify", "close", "delete_ref"]
        assert world.pr_state == "OPEN" and world.lease_calls == []
        assert _notices(world) == []

    def test_a_still_running_old_job_holds_the_cleanup(
        self, world: CleanupWorld
    ) -> None:
        world.seed(
            phase=P.INVALIDATED,
            operation_id="op-1",
            operation_status=SemanticOperationStatus.RUNNING,
        )

        (cleanup,) = world.advance()["cleanup"]

        assert cleanup["status"] == "pending"
        assert world.pr_state == "OPEN" and world.lease_calls == []

    def test_a_stopped_old_job_lets_the_cleanup_proceed(
        self, world: CleanupWorld
    ) -> None:
        world.seed(
            phase=P.INVALIDATED,
            operation_id="op-1",
            operation_status=SemanticOperationStatus.RUNNING,
        )
        world.polls["op-1"] = SemanticOperationResult(
            "op-1", SemanticOperationStatus.FAILED
        )

        (cleanup,) = world.advance()["cleanup"]

        assert cleanup["status"] == "cleaned" and world.pr_state == "CLOSED"

    def _running_job(self, world: CleanupWorld, *, result_posted: bool) -> None:
        world.seed(
            phase=P.INVALIDATED,
            operation_id=JOB,
            operation_status=SemanticOperationStatus.RUNNING,
        )
        if result_posted:
            marker = SemanticFixResultV1(ATTEMPT, JOB, HEAD, "2" * 40, 1, "completed")
            world.post(PR, format_semantic_fix_result_marker(marker))

    def test_a_finished_job_whose_output_branch_was_already_deleted_is_settled(
        self, world: CleanupWorld
    ) -> None:
        """The runner deletes the fix branches when it saves INVALIDATED, so the
        real poll answers RUNNING/artifact_pending for a job that has finished."""
        self._running_job(world, result_posted=True)
        with patch(
            "orchestune.dispatch.semantic_review.adapters.fetch_remote_branch",
            side_effect=RuntimeError("no such branch"),
        ):
            (cleanup,) = world.advance(real_poll=True)["cleanup"]

        assert cleanup["status"] == "cleaned" and world.pr_state == "CLOSED"

    def test_a_job_without_a_result_marker_is_still_running(
        self, world: CleanupWorld
    ) -> None:
        self._running_job(world, result_posted=False)

        (cleanup,) = world.advance(real_poll=True)["cleanup"]

        assert cleanup["status"] == "pending" and world.pr_state == "OPEN"

    def test_a_job_without_result_marker_settles_with_confirmed_exit_evidence(
        self, world: CleanupWorld
    ) -> None:
        world.seed(
            phase=P.INVALIDATED,
            operation_id=JOB,
            operation_status=SemanticOperationStatus.DISPATCHING,
        )
        world.polls[JOB] = SemanticOperationResult(
            JOB,
            SemanticOperationStatus.RUNNING,
            error_code="exit_confirmed_without_result",
            confirmed_stopped=True,
            stop_evidence_reason="exit_confirmed",
        )

        (cleanup,) = world.advance()["cleanup"]

        assert cleanup["status"] == "cleaned" and world.pr_state == "CLOSED"
        assert world.remote == {}

    def test_stale_attempt_invalidates_on_confirmed_exit_without_result_marker(
        self, world: CleanupWorld
    ) -> None:
        from orchestune.branch_naming import build_task_branch_name
        from orchestune.review.semantic_gate import SemanticOperationKind

        op_id = f"{ATTEMPT[:12]}-g0-r1-fix-0"
        launch_id = "0123456789abcdef0123456789abcdef"
        world.seed(
            phase=P.FIX_IN_PROGRESS,
            round=1,
            operation_id=op_id,
            operation_kind=SemanticOperationKind.FIX,
            operation_status=SemanticOperationStatus.DISPATCHING,
            provider_handle=f"local-fix:{launch_id}",
            fix_input_sha=HEAD,
            attempt_started_at=T0.isoformat(),
            phase_started_at=T0.isoformat(),
        )
        world.refs[build_task_branch_name(1101, "task-a")] = "8" * 40

        world.polls[op_id] = SemanticOperationResult(
            op_id,
            SemanticOperationStatus.RUNNING,
            confirmed_stopped=False,
            stop_evidence_reason="still_running",
        )
        assert world.cycle()["next_phase"] == "escalated"
        assert world.state.escalation_reason == "invalidation_unconfirmed"
        assert world.deleted == []

        world.polls[op_id] = SemanticOperationResult(
            op_id,
            SemanticOperationStatus.RUNNING,
            error_code="exit_confirmed_without_result",
            confirmed_stopped=True,
            stop_evidence_reason="exit_confirmed",
            stop_evidence_launch_id=launch_id,
            stop_evidence_exited_at="2026-12-23T00:00:00Z",
        )
        report = world.cycle()
        assert report["next_phase"] == "invalidated"
        assert world.deleted == [ATTEMPT]
        evidence_notices = [
            c["body"]
            for c in world.comments[PR]
            if "semantic-review-invalidation-evidence:" in c["body"]
        ]
        assert len(evidence_notices) == 1
        assert op_id in evidence_notices[0]
        assert launch_id in evidence_notices[0]
        assert "8" * 40 in evidence_notices[0]

    def test_stale_attempt_holds_when_result_marker_invalid_even_if_stopped(
        self, world: CleanupWorld
    ) -> None:
        from orchestune.branch_naming import build_task_branch_name
        from orchestune.review.semantic_gate import SemanticOperationKind

        op_id = f"{ATTEMPT[:12]}-g0-r1-fix-0"
        world.seed(
            phase=P.FIX_IN_PROGRESS,
            round=1,
            operation_id=op_id,
            operation_kind=SemanticOperationKind.FIX,
            operation_status=SemanticOperationStatus.DISPATCHING,
            fix_input_sha=HEAD,
            attempt_started_at=T0.isoformat(),
            phase_started_at=T0.isoformat(),
        )
        world.refs[build_task_branch_name(1101, "task-a")] = "8" * 40
        world.polls[op_id] = SemanticOperationResult(
            op_id,
            SemanticOperationStatus.INDETERMINATE,
            error_code="result_marker_invalid",
            confirmed_stopped=True,
        )
        report = world.cycle()
        assert report["next_phase"] == "escalated"
        assert world.state.escalation_reason == "invalidation_unconfirmed"
        assert world.deleted == []

    def test_invalidation_recheck_under_claim_aborts_if_child_sha_changes(
        self, world: CleanupWorld
    ) -> None:
        from orchestune.branch_naming import build_task_branch_name
        from orchestune.review.semantic_gate import SemanticOperationKind

        op_id = f"{ATTEMPT[:12]}-g0-r1-fix-0"
        world.seed(
            phase=P.FIX_IN_PROGRESS,
            round=1,
            operation_id=op_id,
            operation_kind=SemanticOperationKind.FIX,
            operation_status=SemanticOperationStatus.DISPATCHING,
            fix_input_sha=HEAD,
            attempt_started_at=T0.isoformat(),
            phase_started_at=T0.isoformat(),
        )
        world.refs[build_task_branch_name(1101, "task-a")] = "8" * 40
        world.polls[op_id] = SemanticOperationResult(
            op_id,
            SemanticOperationStatus.RUNNING,
            error_code="exit_confirmed_without_result",
            confirmed_stopped=True,
            stop_evidence_reason="exit_confirmed",
        )
        orig_acquire = world.claims().acquire

        def racing_acquire(*args: Any, **kwargs: Any) -> Any:
            world.refs[build_task_branch_name(1101, "task-a")] = "9" * 40
            return orig_acquire(*args, **kwargs)

        world.claim_overrides["acquire"] = racing_acquire
        report = world.cycle()
        assert report["status"] == "state_changed"
        assert world.deleted == []

    def test_windows_trusted_terminal_cleanup_uses_recorded_pid_fallback(
        self, world: CleanupWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import json

        from orchestune.dispatch.local_semantic_fix import (
            _write_signed_record,
            make_local_fix_handle,
            write_local_fix_launch_record,
        )
        from orchestune.dispatch.semantic_review import effects as effects_mod
        from orchestune.dispatch.semantic_review.effects import (
            SemanticReviewEffects,
            SemanticReviewOperations,
        )
        from orchestune.dispatch.semantic_review.evidence import SemanticReviewEvidence
        from orchestune.dispatch.semantic_review.lease import SemanticReviewLease

        repo_root = tmp_path / "repo"
        wt_root = repo_root / world.config.worktree_root
        wt = wt_root / f"semantic-fix-{JOB}"
        wt.mkdir(parents=True)
        launch_id = "aaaa1111bbbb2222cccc3333dddd4444"
        rec_path = write_local_fix_launch_record(
            repo_root,
            launch_id=launch_id,
            operation_id=JOB,
            input_sha=HEAD,
            parent_issue_number=PARENT,
            pr_number=PR,
            attempt_id=ATTEMPT,
        )
        data = json.loads(rec_path.read_text(encoding="utf-8"))
        data["status"] = "exited"
        data["returncode"] = 0
        data["exited_at"] = "2026-12-23T00:00:00Z"
        data["descendants_confirmed_gone"] = False
        data["pid"] = 9876
        _write_signed_record(rec_path, data)

        world.seed(
            phase=P.CI_VERIFICATION,
            operation_id=JOB,
            operation_status=SemanticOperationStatus.COMPLETED,
            provider_handle=make_local_fix_handle(launch_id),
            fix_input_sha=HEAD,
        )
        calls: list[int | None] = []

        def _record_cleanup(_wt: Path, **kw: Any) -> bool:
            calls.append(kw.get("pid"))
            return True

        ops = SemanticReviewOperations(cleanup_fix_worktree=_record_cleanup)
        fx = SemanticReviewEffects(
            world.config.resolved_forge,
            repo_root,
            world.config,
            ops,
            SemanticReviewEvidence(world.config.resolved_forge),
            SemanticReviewLease(
                world.config.resolved_forge, repo_root, world.claims(), "w1", lambda: T0
            ),
            lambda: "codex",
            lambda: T0.isoformat(),
        )

        # POSIX or non-terminal must still block when descendants are unconfirmed
        monkeypatch.setattr(effects_mod.sys, "platform", "linux")
        fx.cleanup_fix_worktree(
            JOB,
            make_local_fix_handle(launch_id),
            state=world.state,
            trusted_terminal=True,
        )
        assert calls == []

        monkeypatch.setattr(effects_mod.sys, "platform", "win32")
        fx.cleanup_fix_worktree(
            JOB,
            make_local_fix_handle(launch_id),
            state=world.state,
            trusted_terminal=False,
        )
        assert calls == []

        # Windows + trusted terminal falls back to PID-guarded cleanup
        fx.cleanup_fix_worktree(
            JOB,
            make_local_fix_handle(launch_id),
            state=world.state,
            trusted_terminal=True,
        )
        assert calls == [9876]

    def test_an_unreadable_poll_is_not_settled(self, world: CleanupWorld) -> None:
        world.seed(
            phase=P.INVALIDATED,
            operation_id="op-1",
            operation_status=SemanticOperationStatus.RUNNING,
        )
        with patch(
            "orchestune.dispatch.semantic_review.cleanup.poll_semantic_operation",
            side_effect=RuntimeError("provider down"),
        ):
            (cleanup,) = world.advance()["cleanup"]

        assert cleanup["status"] == "pending" and world.pr_state == "OPEN"

    def test_a_cleanup_crash_is_reported_without_touching_the_review_result(
        self, world: CleanupWorld
    ) -> None:
        world.seed(phase=P.INVALIDATED)
        world.fail_listing_after = 1  # the review pass lists once, the cleanup next

        result = world.advance()

        assert [a["status"] for a in result["attempts"]] == ["no_pending_attempt"]
        (cleanup,) = result["cleanup"]
        assert cleanup["status"] == "failed" and "listing failed" in cleanup["detail"]

    def test_an_authentication_failure_still_propagates(
        self, world: CleanupWorld
    ) -> None:
        world.seed(phase=P.INVALIDATED)
        cast(Any, world.config.resolved_forge).list_prs.side_effect = ForgeAuthError(
            "bad token"
        )

        with pytest.raises(ForgeAuthError):
            world.advance()


class TestPhaseStatus:
    @pytest.mark.parametrize(
        ("cleanup", "expected"),
        [
            ([], PhaseStatus.SUCCESS),
            ([{"status": "cleaned"}], PhaseStatus.SUCCESS),
            ([{"status": "planned"}], PhaseStatus.SUCCESS),
            ([{"status": "pending"}], PhaseStatus.SUCCESS),
            ([{"status": "blocked"}], PhaseStatus.SUCCESS),
            ([{"status": "failed"}], PhaseStatus.WARNING),
            ([{"status": "cleaned"}, {"status": "failed"}], PhaseStatus.WARNING),
        ],
    )
    def test_only_a_failed_cleanup_warns(
        self, cleanup: list[dict[str, str]], expected: PhaseStatus
    ) -> None:
        report = {"attempts": [{"status": "held"}], "cleanup": cleanup}
        with patch(
            "orchestune.dispatch.pre_scheduling_integration.advance_pending_semantic_reviews",
            return_value=report,
        ):
            assert _advance_pending_semantic_reviews(MagicMock()).status is expected

    def test_a_report_without_cleanup_keeps_working(self) -> None:
        with patch(
            "orchestune.dispatch.pre_scheduling_integration.advance_pending_semantic_reviews",
            return_value={"attempts": [{"status": "held"}]},
        ):
            result = _advance_pending_semantic_reviews(MagicMock())

        assert result.status is PhaseStatus.SUCCESS
