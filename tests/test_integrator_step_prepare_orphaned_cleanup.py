"""#2331: NO_DONE_TASKS 時の孤立一時統合 PR クリーンアップの回帰テスト。"""

from __future__ import annotations

import pytest

from orchestune.integrator import Integrator, IntegratorConfig
from tests.conftest import IntegratorEnv, make_done_issue

pytestmark = pytest.mark.integration


class TestOrphanedAttemptCleanupOnNoDoneTasks:
    """#2331: NO_DONE_TASKS 時にも取り残された一時統合 PR を安全にクリーンアップする。"""

    def test_closes_and_deletes_orphaned_fast_path_passed_attempt(
        self, integrator_env: IntegratorEnv, fake_forge, monkeypatch, tmp_path
    ):
        from orchestune.infra.git_cli import ConditionalBranchDeletionResult
        from orchestune.integrator import attempt_cleanup
        from orchestune.integrator.attempt import build_attempt_identity
        from orchestune.models import PrRecord
        from orchestune.review.semantic_gate import (
            ChildSourceRef,
            SemanticReviewPhase,
            SemanticReviewStateV1,
            format_semantic_review_state_marker,
        )

        base_sha = "a" * 40
        head_sha = "b" * 40
        source_sha = "c" * 40
        child = ChildSourceRef(1, "task-1", source_sha)
        identity = build_attempt_identity(100, base_sha, (child,))
        state = SemanticReviewStateV1(
            attempt_id=identity.attempt_id,
            parent_issue_number=100,
            base_sha=base_sha,
            head_sha=head_sha,
            ci_verified_sha=head_sha,
            phase=SemanticReviewPhase.FAST_PATH_PASSED,
            round=0,
            pr_number=2330,
            child_sources=(child,),
        )
        pr = PrRecord(
            number=2330,
            head_ref=identity.temp_branch,
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="OPEN",
            head_sha=head_sha,
            changed_files=(),
        )
        closed_pr = PrRecord(
            number=2330,
            head_ref=identity.temp_branch,
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="CLOSED",
            head_sha=head_sha,
            changed_files=(),
        )
        fake_forge.list_open_prs.return_value = [pr]
        fake_forge.list_comments.return_value = [
            {
                "body": format_semantic_review_state_marker(state),
                "user": {"login": "bot"},
            }
        ]
        fake_forge.get_pull_request.return_value = closed_pr

        deleted: list[tuple[object, str, str]] = []

        def _delete(root, branch, sha):
            deleted.append((root, branch, sha))
            return ConditionalBranchDeletionResult.DELETED

        from datetime import UTC, datetime, timedelta

        from orchestune.integrator.semantic_claim import (
            ClaimResult,
            ClaimStatus,
            PushResult,
            PushStatus,
            SemanticClaim,
        )

        claim_obj = SemanticClaim(
            100,
            "attempt-id",
            "h",
            1,
            datetime.now(UTC) + timedelta(minutes=5),
            "0" * 40,
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "acquire_semantic_claim",
            lambda *a, **kw: ClaimResult(ClaimStatus.ACQUIRED, claim_obj),
        )

        monkeypatch.setattr(
            attempt_cleanup,
            "renew_semantic_claim",
            lambda *a, **kw: PushResult(PushStatus.PUSHED, claim_obj),
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "release_semantic_claim",
            lambda *a, **kw: None,
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "delete_remote_branch_if_matches",
            _delete,
        )
        integrator_env.set_done_issues(
            make_done_issue(1, subtask_id="task-1", state="CLOSED")
        )

        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()

        assert res["status"] == "no_done_tasks"
        fake_forge.close_pull_request.assert_called_once_with(2330)
        assert deleted == [(tmp_path, identity.temp_branch, head_sha)]

    def test_skips_cleanup_when_semantic_operation_is_in_flight(
        self, integrator_env: IntegratorEnv, fake_forge, monkeypatch, tmp_path
    ):
        from orchestune.infra.git_cli import ConditionalBranchDeletionResult
        from orchestune.integrator import attempt_cleanup
        from orchestune.integrator.attempt import build_attempt_identity
        from orchestune.models import PrRecord
        from orchestune.review.semantic_gate import (
            ChildSourceRef,
            SemanticOperationStatus,
            SemanticReviewPhase,
            SemanticReviewStateV1,
            format_semantic_review_state_marker,
        )

        base_sha = "a" * 40
        head_sha = "b" * 40
        child = ChildSourceRef(1, "task-1", "c" * 40)
        identity = build_attempt_identity(100, base_sha, (child,))
        state = SemanticReviewStateV1(
            attempt_id=identity.attempt_id,
            parent_issue_number=100,
            base_sha=base_sha,
            head_sha=head_sha,
            ci_verified_sha=head_sha,
            phase=SemanticReviewPhase.FIX_IN_PROGRESS,
            round=1,
            pr_number=2330,
            child_sources=(child,),
            operation_id="op-1",
            operation_status=SemanticOperationStatus.RUNNING,
        )
        pr = PrRecord(
            number=2330,
            head_ref=identity.temp_branch,
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="OPEN",
            head_sha=head_sha,
            changed_files=(),
        )
        fake_forge.list_open_prs.return_value = [pr]
        fake_forge.list_comments.return_value = [
            {
                "body": format_semantic_review_state_marker(state),
                "user": {"login": "bot"},
            }
        ]
        deleted: list[tuple[object, str, str]] = []

        def _delete(root, branch, sha):
            deleted.append((root, branch, sha))
            return ConditionalBranchDeletionResult.DELETED

        from datetime import UTC, datetime, timedelta

        from orchestune.integrator.semantic_claim import (
            ClaimResult,
            ClaimStatus,
            PushResult,
            PushStatus,
            SemanticClaim,
        )

        claim_obj = SemanticClaim(
            100,
            "attempt-id",
            "h",
            1,
            datetime.now(UTC) + timedelta(minutes=5),
            "0" * 40,
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "acquire_semantic_claim",
            lambda *a, **kw: ClaimResult(ClaimStatus.ACQUIRED, claim_obj),
        )

        monkeypatch.setattr(
            attempt_cleanup,
            "renew_semantic_claim",
            lambda *a, **kw: PushResult(PushStatus.PUSHED, claim_obj),
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "release_semantic_claim",
            lambda *a, **kw: None,
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "delete_remote_branch_if_matches",
            _delete,
        )

        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()

        assert res["status"] == "no_done_tasks"
        fake_forge.close_pull_request.assert_not_called()
        assert deleted == []

    def test_dry_run_does_not_close_or_delete_orphaned_attempt(
        self, integrator_env: IntegratorEnv, fake_forge, monkeypatch, tmp_path
    ):
        from orchestune.integrator import attempt_cleanup
        from orchestune.models import PrRecord

        pr = PrRecord(
            number=2330,
            head_ref="integration/temp-parent-issue-100-abcdef012345",
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="OPEN",
            head_sha="b" * 40,
            changed_files=(),
        )
        fake_forge.list_open_prs.return_value = [pr]
        monkeypatch.setattr(
            attempt_cleanup,
            "delete_remote_branch_if_matches",
            lambda *a: pytest.fail("dry-run must not delete remote branch"),
        )

        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=False, repository_root=tmp_path
            )
        ).run()

        assert res["status"] == "no_done_tasks"
        fake_forge.close_pull_request.assert_not_called()

    def test_cleans_up_orphaned_remote_ci_and_unmarked_attempts_but_holds_corrupt_state(
        self, integrator_env: IntegratorEnv, fake_forge, monkeypatch, tmp_path
    ):
        from orchestune.infra.git_cli import ConditionalBranchDeletionResult
        from orchestune.integrator import attempt_cleanup
        from orchestune.integrator.attempt import (
            RemoteCiAttemptStateV1,
            build_attempt_identity,
            format_remote_ci_state_marker,
        )
        from orchestune.models import PrRecord
        from orchestune.review.semantic_gate import ChildSourceRef

        base_sha = "a" * 40
        head_sha = "b" * 40
        child = ChildSourceRef(1, "task-1", "c" * 40)
        identity_ci = build_attempt_identity(100, base_sha, (child,))
        rstate = RemoteCiAttemptStateV1(
            attempt_id=identity_ci.attempt_id,
            parent_issue_number=100,
            base_sha=base_sha,
            head_sha=head_sha,
            pr_number=2331,
            child_sources=(child,),
            started_at="2026-12-07T00:00:00Z",
        )
        pr_ci = PrRecord(
            number=2331,
            head_ref=identity_ci.temp_branch,
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="OPEN",
            head_sha=head_sha,
            changed_files=(),
        )
        pr_unmarked = PrRecord(
            number=2332,
            head_ref="integration/temp-parent-issue-100-111122223333",
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="OPEN",
            head_sha=head_sha,
            changed_files=(),
        )
        pr_corrupt = PrRecord(
            number=2333,
            head_ref="integration/temp-parent-issue-100-444455556666",
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="OPEN",
            head_sha=head_sha,
            changed_files=(),
        )
        fake_forge.list_open_prs.return_value = [pr_ci, pr_unmarked, pr_corrupt]

        def _comments(pr_num: int):
            if pr_num == 2331:
                return [
                    {
                        "body": format_remote_ci_state_marker(rstate),
                        "user": {"login": "bot"},
                    }
                ]
            if pr_num == 2333:
                return [
                    {
                        "body": "<!-- orchestune:semantic-review-state:v1 {not-json -->",
                        "user": {"login": "bot"},
                    }
                ]
            return []

        fake_forge.list_comments.side_effect = _comments
        fake_forge.get_pull_request.side_effect = lambda num: PrRecord(
            number=num,
            head_ref=f"integration/temp-parent-issue-100-{num}",
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="CLOSED",
            head_sha=head_sha,
            changed_files=(),
        )
        deleted: list[str] = []

        def _delete(_root, branch, _sha):
            deleted.append(branch)
            return ConditionalBranchDeletionResult.DELETED

        from datetime import UTC, datetime, timedelta

        from orchestune.integrator.semantic_claim import (
            ClaimResult,
            ClaimStatus,
            PushResult,
            PushStatus,
            SemanticClaim,
        )

        claim_obj = SemanticClaim(
            100,
            "attempt-id",
            "h",
            1,
            datetime.now(UTC) + timedelta(minutes=5),
            "0" * 40,
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "acquire_semantic_claim",
            lambda *a, **kw: ClaimResult(ClaimStatus.ACQUIRED, claim_obj),
        )

        monkeypatch.setattr(
            attempt_cleanup,
            "renew_semantic_claim",
            lambda *a, **kw: PushResult(PushStatus.PUSHED, claim_obj),
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "release_semantic_claim",
            lambda *a, **kw: None,
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "delete_remote_branch_if_matches",
            _delete,
        )

        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()

        assert res["status"] == "no_done_tasks"
        closed_prs = [
            call.args[0] for call in fake_forge.close_pull_request.call_args_list
        ]
        assert closed_prs == [2331, 2332]
        assert deleted == [identity_ci.temp_branch, pr_unmarked.head_ref]

    def test_merged_pr_or_shared_branch_skips_branch_deletion(
        self, integrator_env: IntegratorEnv, fake_forge, monkeypatch, tmp_path
    ):
        from orchestune.integrator import attempt_cleanup
        from orchestune.models import PrRecord

        head_sha = "b" * 40
        pr_merged = PrRecord(
            number=2334,
            head_ref="integration/temp-parent-issue-100-aaaa11112222",
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="OPEN",
            head_sha=head_sha,
            changed_files=(),
        )
        pr_shared = PrRecord(
            number=2335,
            head_ref="integration/temp-parent-issue-100-bbbb11112222",
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="OPEN",
            head_sha=head_sha,
            changed_files=(),
        )
        other_open = PrRecord(
            number=9999,
            head_ref=pr_shared.head_ref,
            base_ref="main",
            is_cross_repository=False,
            state="OPEN",
            head_sha=head_sha,
            changed_files=(),
        )
        fake_forge.list_open_prs.return_value = [pr_merged, pr_shared]
        fake_forge.get_pull_request.side_effect = lambda num: PrRecord(
            number=num,
            head_ref=pr_merged.head_ref if num == 2334 else pr_shared.head_ref,
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="MERGED" if num == 2334 else "CLOSED",
            head_sha=head_sha,
            changed_files=(),
        )
        fake_forge.list_prs.side_effect = lambda **kw: (
            [other_open] if kw.get("head") == pr_shared.head_ref else []
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "delete_remote_branch_if_matches",
            lambda *a: pytest.fail("must not delete merged or shared branch"),
        )

        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()

        assert res["status"] == "no_done_tasks"

    def test_transient_cleanup_error_keeps_no_done_tasks_while_auth_error_propagates(
        self, integrator_env: IntegratorEnv, fake_forge, tmp_path
    ):
        from orchestune.forge import ForgeAuthError

        fake_forge.list_open_prs.side_effect = RuntimeError("transient API outage")
        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()
        assert res["status"] == "no_done_tasks"

        fake_forge.list_open_prs.side_effect = ForgeAuthError("bad token")
        with pytest.raises(ForgeAuthError):
            Integrator(
                IntegratorConfig(
                    parent_issue_number=100, apply=True, repository_root=tmp_path
                )
            ).run()

    def test_preserves_branches_protected_by_hold_records(
        self, integrator_env: IntegratorEnv, fake_forge, monkeypatch, tmp_path
    ):
        import json

        from orchestune.integrator import attempt_cleanup
        from orchestune.models import PrRecord

        head_sha = "b" * 40
        pr = PrRecord(
            number=2336,
            head_ref="integration/temp-parent-issue-100-cccc11112222",
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="OPEN",
            head_sha=head_sha,
            changed_files=(),
        )
        fake_forge.list_open_prs.return_value = [pr]
        monkeypatch.setattr(
            attempt_cleanup,
            "delete_remote_branch_if_matches",
            lambda *a: pytest.fail("must not delete held branch"),
        )

        holds_dir = tmp_path / "worktrees" / ".holds"
        holds_dir.mkdir(parents=True)
        hold_file = holds_dir / "hold.json"
        hold_file.write_text(json.dumps({"temp_branch": pr.head_ref}), encoding="utf-8")

        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()
        assert res["status"] == "no_done_tasks"
        fake_forge.close_pull_request.assert_not_called()

        # Corrupt hold record also fails closed.
        hold_file.write_text("{not-json", encoding="utf-8")
        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()
        assert res["status"] == "no_done_tasks"
        fake_forge.close_pull_request.assert_not_called()

    def test_rediscovers_closed_attempt_whose_branch_cleanup_was_incomplete(
        self, integrator_env: IntegratorEnv, fake_forge, monkeypatch, tmp_path
    ):
        from orchestune.infra.git_cli import ConditionalBranchDeletionResult
        from orchestune.integrator import attempt_cleanup
        from orchestune.integrator.attempt import build_attempt_identity
        from orchestune.models import PrRecord
        from orchestune.review.semantic_gate import (
            ChildSourceRef,
            SemanticReviewPhase,
            SemanticReviewStateV1,
            format_semantic_review_state_marker,
        )

        base_sha = "a" * 40
        head_sha = "b" * 40
        child = ChildSourceRef(1, "task-1", "c" * 40)
        identity = build_attempt_identity(100, base_sha, (child,))
        state = SemanticReviewStateV1(
            attempt_id=identity.attempt_id,
            parent_issue_number=100,
            base_sha=base_sha,
            head_sha=head_sha,
            ci_verified_sha=head_sha,
            phase=SemanticReviewPhase.FAST_PATH_PASSED,
            round=0,
            pr_number=2337,
            child_sources=(child,),
        )
        closed_pr = PrRecord(
            number=2337,
            head_ref=identity.temp_branch,
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="CLOSED",
            head_sha=head_sha,
            changed_files=(),
        )
        fake_forge.list_open_prs.return_value = []
        fake_forge.list_prs.side_effect = lambda **kw: (
            [closed_pr]
            if kw.get("state") == "all" and kw.get("head") == identity.temp_branch
            else []
        )
        fake_forge.list_comments.return_value = [
            {
                "body": format_semantic_review_state_marker(state),
                "user": {"login": "bot"},
            }
        ]
        monkeypatch.setattr(
            attempt_cleanup,
            "list_remote_attempt_refs",
            lambda _root, _parent: {identity.temp_branch: head_sha},
        )
        deleted: list[tuple[object, str, str]] = []

        def _delete(root, branch, sha):
            deleted.append((root, branch, sha))
            return ConditionalBranchDeletionResult.DELETED

        from datetime import UTC, datetime, timedelta

        from orchestune.integrator.semantic_claim import (
            ClaimResult,
            ClaimStatus,
            PushResult,
            PushStatus,
            SemanticClaim,
        )

        claim_obj = SemanticClaim(
            100,
            "attempt-id",
            "h",
            1,
            datetime.now(UTC) + timedelta(minutes=5),
            "0" * 40,
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "acquire_semantic_claim",
            lambda *a, **kw: ClaimResult(ClaimStatus.ACQUIRED, claim_obj),
        )

        monkeypatch.setattr(
            attempt_cleanup,
            "renew_semantic_claim",
            lambda *a, **kw: PushResult(PushStatus.PUSHED, claim_obj),
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "release_semantic_claim",
            lambda *a, **kw: None,
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "delete_remote_branch_if_matches",
            _delete,
        )

        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()

        assert res["status"] == "no_done_tasks"
        fake_forge.close_pull_request.assert_not_called()
        assert deleted == [(tmp_path, identity.temp_branch, head_sha)]

    def test_acquires_claim_and_revalidates_state_before_closing(
        self, integrator_env: IntegratorEnv, fake_forge, monkeypatch, tmp_path
    ):
        from datetime import UTC, datetime, timedelta

        from orchestune.integrator import attempt_cleanup
        from orchestune.integrator.attempt import build_attempt_identity
        from orchestune.integrator.semantic_claim import (
            ClaimResult,
            ClaimStatus,
            PushResult,
            PushStatus,
            SemanticClaim,
        )
        from orchestune.models import PrRecord
        from orchestune.review.semantic_gate import (
            ChildSourceRef,
            SemanticOperationStatus,
            SemanticReviewPhase,
            SemanticReviewStateV1,
            format_semantic_review_state_marker,
        )

        base_sha = "a" * 40
        head_sha = "b" * 40
        child = ChildSourceRef(1, "task-1", "c" * 40)
        identity = build_attempt_identity(100, base_sha, (child,))
        settled_state = SemanticReviewStateV1(
            attempt_id=identity.attempt_id,
            parent_issue_number=100,
            base_sha=base_sha,
            head_sha=head_sha,
            ci_verified_sha=head_sha,
            phase=SemanticReviewPhase.FAST_PATH_PASSED,
            round=0,
            pr_number=2338,
            child_sources=(child,),
        )
        in_flight_state = SemanticReviewStateV1(
            attempt_id=identity.attempt_id,
            parent_issue_number=100,
            base_sha=base_sha,
            head_sha=head_sha,
            ci_verified_sha=head_sha,
            phase=SemanticReviewPhase.FIX_IN_PROGRESS,
            round=1,
            pr_number=2338,
            child_sources=(child,),
            operation_id="op-2",
            operation_status=SemanticOperationStatus.RUNNING,
        )
        pr = PrRecord(
            number=2338,
            head_ref=identity.temp_branch,
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="OPEN",
            head_sha=head_sha,
            changed_files=(),
        )
        fake_forge.list_open_prs.return_value = [pr]
        fake_forge.get_pull_request.return_value = pr
        monkeypatch.setattr(
            attempt_cleanup,
            "delete_remote_branch_if_matches",
            lambda *a: pytest.fail(
                "must not delete branch when claim held or unsettled"
            ),
        )

        # 1. Claim held by another worker -> skip without closing.
        fake_forge.list_comments.return_value = [
            {
                "body": format_semantic_review_state_marker(settled_state),
                "user": {"login": "bot"},
            }
        ]
        monkeypatch.setattr(
            attempt_cleanup,
            "acquire_semantic_claim",
            lambda *a, **kw: ClaimResult(ClaimStatus.HELD_BY_OTHER, None, "held"),
        )
        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()
        assert res["status"] == "no_done_tasks"
        fake_forge.close_pull_request.assert_not_called()

        # 2. Claim acquired, but state became unsettled before revalidation -> skip and release claim.
        claim_obj = SemanticClaim(
            100,
            identity.attempt_id,
            "h",
            1,
            datetime.now(UTC) + timedelta(minutes=5),
            "0" * 40,
        )
        released: list[str] = []
        monkeypatch.setattr(
            attempt_cleanup,
            "acquire_semantic_claim",
            lambda *a, **kw: ClaimResult(ClaimStatus.ACQUIRED, claim_obj),
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "release_semantic_claim",
            lambda _root, claim, **kw: released.append(claim.attempt_id),
        )
        fake_forge.list_comments.side_effect = [
            [
                {
                    "body": format_semantic_review_state_marker(settled_state),
                    "user": {"login": "bot"},
                }
            ],
            [
                {
                    "body": format_semantic_review_state_marker(in_flight_state),
                    "user": {"login": "bot"},
                }
            ],
        ]
        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()
        assert res["status"] == "no_done_tasks"
        fake_forge.close_pull_request.assert_not_called()
        assert released == [identity.attempt_id]

        # 3. Revalidation raises -> claim is still released in finally.
        fake_forge.list_comments.side_effect = None
        fake_forge.list_comments.return_value = [
            {
                "body": format_semantic_review_state_marker(settled_state),
                "user": {"login": "bot"},
            }
        ]
        fake_forge.get_pull_request.side_effect = RuntimeError("transient read error")
        released.clear()
        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()
        assert res["status"] == "no_done_tasks"
        assert released == [identity.attempt_id]

        # 4. Claim lost on renew before close -> stops without closing.
        fake_forge.get_pull_request.side_effect = None
        fake_forge.get_pull_request.return_value = pr
        monkeypatch.setattr(
            attempt_cleanup,
            "renew_semantic_claim",
            lambda *a, **kw: PushResult(PushStatus.REJECTED, None, "lost"),
        )
        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()
        assert res["status"] == "no_done_tasks"
        fake_forge.close_pull_request.assert_not_called()

        # 5. Renewed claim is retained and released even if close_pull_request raises.
        renewed_claim = SemanticClaim(
            100,
            identity.attempt_id,
            "h",
            2,
            datetime.now(UTC) + timedelta(minutes=5),
            "1" * 40,
        )
        released_claims: list[SemanticClaim] = []
        monkeypatch.setattr(
            attempt_cleanup,
            "renew_semantic_claim",
            lambda *a, **kw: PushResult(PushStatus.PUSHED, renewed_claim),
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "release_semantic_claim",
            lambda _root, claim, **kw: released_claims.append(claim),
        )
        fake_forge.close_pull_request.side_effect = RuntimeError("close failed")
        res = Integrator(
            IntegratorConfig(
                parent_issue_number=100, apply=True, repository_root=tmp_path
            )
        ).run()
        assert res["status"] == "no_done_tasks"
        assert released_claims == [renewed_claim]

    def test_recovered_closed_attempt_revalidates_pr_state_before_branch_delete(
        self, integrator_env: IntegratorEnv, fake_forge, monkeypatch, tmp_path
    ):
        from datetime import UTC, datetime, timedelta

        from orchestune.infra.git_cli import ConditionalBranchDeletionResult
        from orchestune.integrator import attempt_cleanup
        from orchestune.integrator.attempt import build_attempt_identity
        from orchestune.integrator.semantic_claim import (
            ClaimResult,
            ClaimStatus,
            PushResult,
            PushStatus,
            SemanticClaim,
        )
        from orchestune.models import PrRecord
        from orchestune.review.semantic_gate import (
            ChildSourceRef,
            SemanticReviewPhase,
            SemanticReviewStateV1,
            format_semantic_review_state_marker,
        )

        base_sha = "a" * 40
        head_sha = "b" * 40
        child = ChildSourceRef(1, "task-1", "c" * 40)
        identity = build_attempt_identity(100, base_sha, (child,))
        state = SemanticReviewStateV1(
            attempt_id=identity.attempt_id,
            parent_issue_number=100,
            base_sha=base_sha,
            head_sha=head_sha,
            ci_verified_sha=head_sha,
            phase=SemanticReviewPhase.FAST_PATH_PASSED,
            round=0,
            pr_number=2340,
            child_sources=(child,),
        )
        closed_pr = PrRecord(
            number=2340,
            head_ref=identity.temp_branch,
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="CLOSED",
            head_sha=head_sha,
            changed_files=(),
        )
        reopened_pr = PrRecord(
            number=2340,
            head_ref=identity.temp_branch,
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="OPEN",
            head_sha=head_sha,
            changed_files=(),
        )
        merged_pr = PrRecord(
            number=2340,
            head_ref=identity.temp_branch,
            base_ref="parent/issue-100",
            is_cross_repository=False,
            state="MERGED",
            merged_at="2026-12-08T00:00:00Z",
            head_sha=head_sha,
            changed_files=(),
        )
        fake_forge.list_open_prs.return_value = []
        fake_forge.list_prs.side_effect = lambda **kw: (
            [closed_pr]
            if kw.get("state") == "all" and kw.get("head") == identity.temp_branch
            else []
        )
        fake_forge.list_comments.return_value = [
            {
                "body": format_semantic_review_state_marker(state),
                "user": {"login": "bot"},
            }
        ]
        monkeypatch.setattr(
            attempt_cleanup,
            "list_remote_attempt_refs",
            lambda _root, _parent: {identity.temp_branch: head_sha},
        )
        claim_obj = SemanticClaim(
            100,
            identity.attempt_id,
            "h",
            1,
            datetime.now(UTC) + timedelta(minutes=5),
            "0" * 40,
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "acquire_semantic_claim",
            lambda *a, **kw: ClaimResult(ClaimStatus.ACQUIRED, claim_obj),
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "renew_semantic_claim",
            lambda *a, **kw: PushResult(PushStatus.PUSHED, claim_obj),
        )
        monkeypatch.setattr(
            attempt_cleanup,
            "release_semantic_claim",
            lambda *a, **kw: None,
        )
        deleted: list[tuple[object, str, str]] = []

        def _delete(root, branch, sha):
            deleted.append((root, branch, sha))
            return ConditionalBranchDeletionResult.DELETED

        monkeypatch.setattr(
            attempt_cleanup,
            "delete_remote_branch_if_matches",
            _delete,
        )

        # 1. Reopened (OPEN) before branch delete -> keep branch, do not call close.
        fake_forge.get_pull_request.return_value = reopened_pr
        reports_open = attempt_cleanup.cleanup_orphaned_open_attempts(
            fake_forge, tmp_path, 100
        )
        assert len(reports_open) == 1
        assert reports_open[0].status == "pending"
        assert deleted == []
        fake_forge.close_pull_request.assert_not_called()

        # 2. Merged (MERGED) before branch delete -> block, keep branch.
        fake_forge.get_pull_request.return_value = merged_pr
        reports_merged = attempt_cleanup.cleanup_orphaned_open_attempts(
            fake_forge, tmp_path, 100
        )
        assert len(reports_merged) == 1
        assert reports_merged[0].status == "blocked"
        assert deleted == []
        fake_forge.close_pull_request.assert_not_called()

        # 3. Confirmed CLOSED -> delete branch without calling close_pull_request.
        fake_forge.get_pull_request.return_value = closed_pr
        reports_closed = attempt_cleanup.cleanup_orphaned_open_attempts(
            fake_forge, tmp_path, 100
        )
        assert len(reports_closed) == 1
        assert reports_closed[0].status == "cleaned"
        assert deleted == [(tmp_path, identity.temp_branch, head_sha)]
        fake_forge.close_pull_request.assert_not_called()
