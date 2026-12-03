"""Unit and integration tests for orchestune.claim.service."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from orchestune.claim import service as claim_service
from orchestune.claim.contracts import (
    ClaimConflictReason,
    ClaimExitCode,
    ClaimFailureReason,
    ClaimOverlapWarning,
    ClaimRequest,
    ClaimStage,
    OwnerKind,
    ReservationKind,
)
from orchestune.claim.ownership import new_claim_id, new_owner_token, owner_token_digest
from orchestune.claim.service import _perform_git_fetch, claim_task, resume_claim
from orchestune.infra.process_utils import run_state_lock
from orchestune.labels import StatusLabel
from orchestune.ledger.run_state import (
    RunState,
    load_run_state,
    save_run_state,
)
from orchestune.worktree_ops.preparation import WorktreePreparation
from tests.claim_helpers import MockForge, _make_issue
from tests.dispatch_test_support import make_test_active_worktree


def test_preclaim_fetch_avoids_fetch_head_write(tmp_path: Path) -> None:
    result = MagicMock(returncode=0, stdout="", stderr="")
    with patch.object(claim_service, "run_git", return_value=result) as run_git:
        assert _perform_git_fetch(tmp_path, 1719) is None

    run_git.assert_called_once_with(
        ["fetch", "--no-write-fetch-head", "origin"], cwd=tmp_path, check=False
    )


@pytest.mark.parametrize(
    ("stderr", "stdout", "expected"),
    [
        ("remote denied", "ignored output", "remote denied"),
        ("", "remote output", "remote output"),
        ("", "", "unknown fetch failure"),
    ],
)
def test_preclaim_fetch_failure_preserves_process_detail(
    tmp_path: Path, stderr: str, stdout: str, expected: str
) -> None:
    result = MagicMock(returncode=1, stderr=stderr, stdout=stdout)
    with patch.object(claim_service, "run_git", return_value=result):
        failure = _perform_git_fetch(tmp_path, 1719)

    assert failure is not None
    assert failure.reason == ClaimFailureReason.GIT_FETCH_FAILED
    assert expected in failure.message
    assert failure.next_actions
    assert any("git-common-dir" in action for action in failure.next_actions)
    assert any("claim 1719" in action for action in failure.next_actions)


@pytest.mark.parametrize(
    "error",
    [
        PermissionError("cannot open .git/FETCH_HEAD: Read-only file system"),
        PermissionError(
            "cannot update .git/refs/remotes/origin/main: Read-only file system"
        ),
        OSError("cannot write .git/objects/aa/bb: Read-only file system"),
        OSError("unable to access origin: connection reset"),
    ],
)
def test_preclaim_fetch_oserror_keeps_detail_and_recovery(
    tmp_path: Path, error: OSError
) -> None:
    with patch.object(claim_service, "run_git", side_effect=error):
        failure = _perform_git_fetch(tmp_path, 1719)

    assert failure is not None
    assert failure.reason == ClaimFailureReason.GIT_FETCH_FAILED
    assert str(error) in failure.message
    assert failure.next_actions


class TestClaimLifecycleOrderAndSuccess:
    """Verifies §5 side-effect progression and output invariants."""

    def test_claim_task_full_lifecycle_success(
        self, claim_env: dict[str, Path]
    ) -> None:
        repo_root = claim_env["repo_root"]
        state_path = claim_env["state_path"]
        issue = _make_issue(number=101)
        forge = MockForge({101: issue})

        call_order: list[str] = []

        def mock_run_git(args, **kwargs):
            if "fetch" in args:
                call_order.append("git_fetch")
            return MagicMock(returncode=0, stdout="abc1234")

        def mock_prepare_worktree(
            branch, worktree_root, base_branch, claim_id, **kwargs
        ):
            call_order.append("prepare_worktree")
            target_path = Path(worktree_root) / branch.replace("/", "-")
            target_path.mkdir(parents=True, exist_ok=True)
            return WorktreePreparation(
                worktree_path=target_path,
                branch=branch,
                accepted=True,
                created=True,
                base_sha="base_sha_123",
            )

        original_save = save_run_state

        def tracked_save(state, path, **kwargs):
            active = state.active_worktrees.get("101")
            if active is not None:
                call_order.append(f"save_state:{active.claim.claim_stage}")
            return original_save(state, path, **kwargs)

        with (
            patch("orchestune.claim.service.run_git", side_effect=mock_run_git),
            patch(
                "orchestune.claim.service.prepare_task_worktree",
                side_effect=mock_prepare_worktree,
            ),
            patch("orchestune.claim.service.save_run_state", side_effect=tracked_save),
        ):
            request = ClaimRequest(issue_number=101, state_path=state_path)
            outcome = claim_task(request, forge=forge, cwd=repo_root)

        assert outcome.success is True
        assert outcome.issue_number == 101
        assert outcome.claim_id is not None
        assert outcome.stage == ClaimStage.COMPLETED
        assert outcome.branch == "task/issue-101-test-task"
        assert outcome.worktree_path is not None
        assert outcome.owner_token is not None

        # Verify side-effect order: fetch -> save:reserved -> prepare_worktree -> save:active_saved -> save:completed
        assert call_order == [
            "git_fetch",
            "save_state:reserved",
            "prepare_worktree",
            "save_state:active_saved",
            "save_state:completed",
        ]

        # Verify label updated
        assert (101, StatusLabel.IN_PROGRESS) in forge.labels_added
        assert (101, StatusLabel.QUEUED) in forge.labels_removed

        # Verify persisted state
        persisted = load_run_state(state_path)
        assert "101" in persisted.active_worktrees
        active = persisted.active_worktrees["101"]
        assert active.claim.claim_id == outcome.claim_id
        assert active.claim.claim_stage == ClaimStage.COMPLETED.value
        assert active.claim.owner_token_digest == owner_token_digest(
            outcome.owner_token
        )

    def test_claim_task_honors_branch_prefix_from_request(
        self, claim_env: dict[str, Path]
    ) -> None:
        """#2065レビュー対応(Codex P1): dispatchの起動計画が解決したprefix
        （cloud-routine時は`claude`）をclaimがそのまま使い、計画・ジャーナルと
        実際に作成されるブランチを一致させる。"""
        repo_root = claim_env["repo_root"]
        state_path = claim_env["state_path"]
        issue = _make_issue(number=101)
        forge = MockForge({101: issue})

        def mock_run_git(args, **kwargs):
            return MagicMock(returncode=0, stdout="abc1234")

        def mock_prepare_worktree(
            branch, worktree_root, base_branch, claim_id, **kwargs
        ):
            target_path = Path(worktree_root) / branch.replace("/", "-")
            target_path.mkdir(parents=True, exist_ok=True)
            return WorktreePreparation(
                worktree_path=target_path,
                branch=branch,
                accepted=True,
                created=True,
                base_sha="base_sha_123",
            )

        with (
            patch.object(claim_service, "run_git", side_effect=mock_run_git),
            patch.object(
                claim_service,
                "prepare_task_worktree",
                side_effect=mock_prepare_worktree,
            ),
        ):
            request = ClaimRequest(
                issue_number=101, state_path=state_path, branch_prefix="claude"
            )
            outcome = claim_task(request, forge=forge, cwd=repo_root)

        assert outcome.success is True
        assert outcome.branch == "claude/issue-101-test-task"
        assert outcome.worktree_path is not None
        assert outcome.worktree_path.name == "claude-issue-101-test-task"

    def test_claim_task_dry_run_no_side_effects(
        self, claim_env: dict[str, Path]
    ) -> None:
        repo_root = claim_env["repo_root"]
        state_path = claim_env["state_path"]
        issue = _make_issue(number=102)
        forge = MockForge({102: issue})

        with (
            patch("orchestune.claim.service.run_git") as mock_git,
            patch("orchestune.claim.service.prepare_task_worktree") as mock_prep,
            patch("orchestune.claim.service.save_run_state") as mock_save,
        ):
            request = ClaimRequest(
                issue_number=102, state_path=state_path, dry_run=True
            )
            outcome = claim_task(request, apply=True, forge=forge, cwd=repo_root)

        assert outcome.success is True
        assert outcome.issue_number == 102
        assert outcome.stage == ClaimStage.VALIDATING
        mock_git.assert_not_called()
        mock_prep.assert_not_called()
        mock_save.assert_not_called()
        assert len(forge.labels_added) == 0
        assert len(forge.labels_removed) == 0

        # State file remains unmodified
        persisted = load_run_state(state_path)
        assert "102" not in persisted.active_worktrees


class TestClaimPreflightAndConflictRejections:
    """Verifies preflight and conflict failure behaviors."""

    def test_issue_not_found(self, claim_env: dict[str, Path]) -> None:
        repo_root = claim_env["repo_root"]
        state_path = claim_env["state_path"]
        forge = MockForge({})

        request = ClaimRequest(issue_number=999, state_path=state_path)
        outcome = claim_task(request, forge=forge, cwd=repo_root)

        assert outcome.success is False
        assert outcome.failure is not None
        assert outcome.failure.reason == ClaimFailureReason.ISSUE_NOT_FOUND
        assert outcome.failure.exit_code == ClaimExitCode.ISSUE_NOT_FOUND

    def test_issue_already_in_progress(self, claim_env: dict[str, Path]) -> None:
        repo_root = claim_env["repo_root"]
        state_path = claim_env["state_path"]
        issue = _make_issue(number=103, labels=(StatusLabel.IN_PROGRESS,))
        forge = MockForge({103: issue})

        request = ClaimRequest(issue_number=103, state_path=state_path)
        outcome = claim_task(request, forge=forge, cwd=repo_root)

        assert outcome.success is False
        assert outcome.failure is not None
        assert outcome.failure.reason == ClaimFailureReason.ALREADY_IN_PROGRESS
        assert outcome.failure.next_actions == (
            'orchestune recover --issue 103 --release-abandoned-in-progress --reason "<reason>"',
        )

    def test_issue_already_in_progress_pr_lookup_failure_keeps_guidance(
        self, claim_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # GitHubForge propagates subprocess.CalledProcessError from gh calls;
        # the optional guidance lookup must degrade to the recover suggestion
        # instead of discarding the ALREADY_IN_PROGRESS outcome.
        import subprocess

        repo_root = claim_env["repo_root"]
        state_path = claim_env["state_path"]
        issue = _make_issue(number=103, labels=(StatusLabel.IN_PROGRESS,))
        forge = MockForge({103: issue})

        def boom_prs():
            raise subprocess.CalledProcessError(1, "gh")

        monkeypatch.setattr(forge, "list_open_prs", boom_prs)
        request = ClaimRequest(issue_number=103, state_path=state_path)
        outcome = claim_task(request, forge=forge, cwd=repo_root)

        assert outcome.success is False
        assert outcome.failure is not None
        assert outcome.failure.reason == ClaimFailureReason.ALREADY_IN_PROGRESS
        assert outcome.failure.next_actions == (
            'orchestune recover --issue 103 --release-abandoned-in-progress --reason "<reason>"',
        )

    def test_issue_already_in_progress_with_open_pr_suggests_adopt(
        self, claim_env: dict[str, Path]
    ) -> None:
        from orchestune.models import PrRecord

        repo_root = claim_env["repo_root"]
        state_path = claim_env["state_path"]
        issue = _make_issue(number=103, labels=(StatusLabel.IN_PROGRESS,))
        forge = MockForge({103: issue})
        forge.prs[55] = PrRecord(
            number=55,
            title="Work #103",
            body="",
            head_ref="claude/issue-103-task",
            base_ref="main",
            state="OPEN",
            changed_files=(),
        )

        outcome = claim_task(
            ClaimRequest(issue_number=103, state_path=state_path),
            forge=forge,
            cwd=repo_root,
        )
        assert outcome.success is False
        assert outcome.failure is not None
        assert outcome.failure.reason == ClaimFailureReason.ALREADY_IN_PROGRESS
        assert outcome.failure.next_actions == (
            "orchestune claim 103 --adopt-pr 55 --apply",
        )

    def test_issue_already_in_progress_with_local_claim_suggests_resume_and_release(
        self, claim_env: dict[str, Path]
    ) -> None:
        repo_root = claim_env["repo_root"]
        state_path = claim_env["state_path"]
        issue = _make_issue(number=103, labels=(StatusLabel.IN_PROGRESS,))
        forge = MockForge({103: issue})
        existing = make_test_active_worktree(
            issue_number=103,
            branch="claude/issue-103-task",
            worktree_path="/tmp/worktree",
            claim_id="claim-103",
        )
        save_run_state(RunState(active_worktrees={"103": existing}), state_path)

        outcome = claim_task(
            ClaimRequest(issue_number=103, state_path=state_path),
            forge=forge,
            cwd=repo_root,
        )
        assert outcome.success is False
        assert outcome.failure is not None
        assert outcome.failure.reason == ClaimFailureReason.ALREADY_IN_PROGRESS
        assert outcome.failure.next_actions == (
            "orchestune claim 103 --apply --resume claim-103",
            'orchestune recover --issue 103 --claim-id claim-103 --release-to-review --reason "<reason>"',
        )

    def test_conflict_with_existing_active_reservation(
        self, claim_env: dict[str, Path]
    ) -> None:
        repo_root = claim_env["repo_root"]
        state_path = claim_env["state_path"]
        issue = _make_issue(number=104)
        forge = MockForge({104: issue})

        # Inject existing active worktree for issue 104
        existing = make_test_active_worktree(
            issue_number=104,
            branch="claude/issue-104-task",
            worktree_path="/tmp/worktree",
            pid=None,
            started_at=None,
            declared_footprint=("orchestune/foo.py",),
            claim_id="claim-existing-104",
            claim_stage=ClaimStage.COMPLETED.value,
        )
        with run_state_lock(state_path.with_suffix(".lock")):
            save_run_state(RunState(active_worktrees={"104": existing}), state_path)

        request = ClaimRequest(issue_number=104, state_path=state_path)
        outcome = claim_task(request, forge=forge, cwd=repo_root)

        assert outcome.success is False
        assert outcome.failure is not None
        assert outcome.failure.conflict_reason == ClaimConflictReason.SAME_ISSUE
        assert outcome.failure.reason in (
            ClaimFailureReason.CLAIM_CONFLICT,
            ClaimFailureReason.EXISTING_CLAIM_UNRECOVERED,
        )


class TestInterruptionAndPreservation:
    """Verifies that failures retain reservations and worktrees without requeuing."""

    def test_fetch_failure_causes_no_state_change(
        self, claim_env: dict[str, Path]
    ) -> None:
        repo_root = claim_env["repo_root"]
        state_path = claim_env["state_path"]
        issue = _make_issue(number=105)
        forge = MockForge({105: issue})

        def mock_run_git(args, **kwargs):
            if "fetch" in args:
                raise OSError("Network failure during fetch")
            return MagicMock(returncode=0)

        with patch("orchestune.claim.service.run_git", side_effect=mock_run_git):
            request = ClaimRequest(issue_number=105, state_path=state_path)
            outcome = claim_task(request, forge=forge, cwd=repo_root)

        assert outcome.success is False
        assert outcome.failure is not None
        assert outcome.failure.reason == ClaimFailureReason.GIT_FETCH_FAILED
        assert "Network failure during fetch" in outcome.failure.message
        assert any(
            "git-common-dir" in action for action in outcome.failure.next_actions
        )

        # Verify nothing was written to run_state or labels
        persisted = load_run_state(state_path)
        assert "105" not in persisted.active_worktrees
        assert len(forge.labels_added) == 0

    def test_worktree_failure_preserves_reservation(
        self, claim_env: dict[str, Path]
    ) -> None:
        repo_root = claim_env["repo_root"]
        state_path = claim_env["state_path"]
        issue = _make_issue(number=106)
        forge = MockForge({106: issue})

        def mock_prepare_worktree(*args, **kwargs):
            return WorktreePreparation(
                worktree_path=Path("/tmp/invalid"),
                branch="claude/issue-106-test-task",
                accepted=False,
                rejection_reason="unclaimed_existing_worktree",
            )

        with (
            patch(
                "orchestune.claim.service.run_git", return_value=MagicMock(returncode=0)
            ),
            patch(
                "orchestune.claim.service.prepare_task_worktree",
                side_effect=mock_prepare_worktree,
            ),
        ):
            request = ClaimRequest(issue_number=106, state_path=state_path)
            outcome = claim_task(request, forge=forge, cwd=repo_root)

        assert outcome.success is False
        assert outcome.failure is not None
        assert outcome.failure.reason == ClaimFailureReason.WORKTREE_CREATION_FAILED
        assert outcome.stage == ClaimStage.RESERVED
        assert outcome.owner_token is not None

        # Acceptance Criteria: 予約は保持され、queued に戻されない
        persisted = load_run_state(state_path)
        assert "106" in persisted.active_worktrees
        assert (
            persisted.active_worktrees["106"].claim.claim_stage
            == ClaimStage.RESERVED.value
        )
        assert len(forge.labels_added) == 0
        assert len(forge.labels_removed) == 0

    def test_worktree_exception_converted_to_claim_failure(
        self, claim_env: dict[str, Path]
    ) -> None:
        repo_root = claim_env["repo_root"]
        state_path = claim_env["state_path"]
        issue = _make_issue(number=120)
        forge = MockForge({120: issue})

        with (
            patch(
                "orchestune.claim.service.run_git", return_value=MagicMock(returncode=0)
            ),
            patch(
                "orchestune.claim.service.prepare_task_worktree",
                side_effect=RuntimeError("disk full or git fatal"),
            ),
        ):
            request = ClaimRequest(issue_number=120, state_path=state_path)
            outcome = claim_task(request, forge=forge, cwd=repo_root)

        assert outcome.success is False
        assert outcome.failure is not None
        assert outcome.failure.reason == ClaimFailureReason.WORKTREE_CREATION_FAILED
        assert outcome.stage == ClaimStage.VALIDATING
        assert outcome.claim_id is None
        assert outcome.owner_token is not None
        state = load_run_state(state_path)
        assert "120" not in state.active_worktrees

    def test_invalid_branch_name_is_distinguished_from_infra_failure(
        self, claim_env: dict[str, Path]
    ) -> None:
        """#943レビュー対応(Codex P2): 不正なbranch/subtask_id名（恒久的な
        入力不備、人手の修正が必要）は、OSError/gitエラーのような一時的な
        インフラ障害（`WORKTREE_CREATION_FAILED`のまま）とは異なる理由
        （`INVALID_BRANCH_NAME`）で報告され、呼び出し側が
        `status:blocked-human-review`と再試行可能な`status:blocked`とを
        正しく区別できるようにする。"""
        repo_root = claim_env["repo_root"]
        state_path = claim_env["state_path"]
        issue = _make_issue(number=121)
        forge = MockForge({121: issue})

        with (
            patch(
                "orchestune.claim.service.run_git", return_value=MagicMock(returncode=0)
            ),
            patch(
                "orchestune.claim.service.prepare_task_worktree",
                side_effect=ValueError("branch name is invalid"),
            ),
        ):
            request = ClaimRequest(issue_number=121, state_path=state_path)
            outcome = claim_task(request, forge=forge, cwd=repo_root)

        assert outcome.success is False
        assert outcome.failure is not None
        assert outcome.failure.reason == ClaimFailureReason.INVALID_BRANCH_NAME
        assert outcome.stage == ClaimStage.VALIDATING
        assert outcome.claim_id is None
        state = load_run_state(state_path)
        assert "121" not in state.active_worktrees

    def test_label_update_failure_preserves_reservation_and_worktree(
        self, claim_env: dict[str, Path]
    ) -> None:
        repo_root = claim_env["repo_root"]
        state_path = claim_env["state_path"]
        issue = _make_issue(number=107)
        forge = MockForge({107: issue})
        forge.fail_add_label = True  # Simulate GitHub API failure

        worktree_path = claim_env["worktrees_dir"] / "claude-issue-107-test-task"

        def mock_prepare_worktree(
            branch, worktree_root, base_branch, claim_id, **kwargs
        ):
            worktree_path.mkdir(parents=True, exist_ok=True)
            return WorktreePreparation(
                worktree_path=worktree_path,
                branch=branch,
                accepted=True,
                created=True,
                base_sha="sha107",
            )

        with (
            patch(
                "orchestune.claim.service.run_git", return_value=MagicMock(returncode=0)
            ),
            patch(
                "orchestune.claim.service.prepare_task_worktree",
                side_effect=mock_prepare_worktree,
            ),
        ):
            request = ClaimRequest(issue_number=107, state_path=state_path)
            outcome = claim_task(request, forge=forge, cwd=repo_root)

        assert outcome.success is False
        assert outcome.failure is not None
        assert outcome.failure.reason == ClaimFailureReason.LABEL_UPDATE_FAILED
        assert outcome.stage == ClaimStage.ACTIVE_SAVED
        assert outcome.owner_token is not None

        # Acceptance Criteria: 予約と worktree は保持され、queued に戻されない
        persisted = load_run_state(state_path)
        assert "107" in persisted.active_worktrees
        active = persisted.active_worktrees["107"]
        assert active.claim.claim_stage == ClaimStage.ACTIVE_SAVED.value
        assert active.core.worktree_path == str(worktree_path)
        assert worktree_path.exists()


class TestResumeClaim:
    """Verifies resume_claim idempotency and authorization."""

    @pytest.mark.parametrize("state_key", ["108", "held-108"])
    def test_resume_claim_from_reserved_stage(
        self, claim_env: dict[str, Path], state_key: str
    ) -> None:
        repo_root = claim_env["repo_root"]
        state_path = claim_env["state_path"]
        issue = _make_issue(number=108)
        forge = MockForge({108: issue})

        token = new_owner_token()
        claim_id = new_claim_id()

        reserved_active = make_test_active_worktree(
            issue_number=108,
            branch="claude/issue-108-test-task",
            worktree_path="",
            pid=None,
            started_at=None,
            declared_footprint=("orchestune/foo.py",),
            owner_kind=OwnerKind.INTERACTIVE.value,
            claim_id=claim_id,
            claim_stage=ClaimStage.RESERVED.value,
            reservation_kind=ReservationKind.FOOTPRINT.value,
            base_ref="origin/main",
            base_sha=None,
            repository_id=(repo_root / ".git").as_posix(),
            claimed_at=0.0,
            owner_token_digest=owner_token_digest(token),
        )
        with run_state_lock(state_path.with_suffix(".lock")):
            save_run_state(
                RunState(active_worktrees={state_key: reserved_active}), state_path
            )

        worktree_path = claim_env["worktrees_dir"] / "claude-issue-108-test-task"

        def mock_prepare_worktree(
            branch, worktree_root, base_branch, claim_id, **kwargs
        ):
            worktree_path.mkdir(parents=True, exist_ok=True)
            return WorktreePreparation(
                worktree_path=worktree_path,
                branch=branch,
                accepted=True,
                created=True,
                base_sha="sha108",
            )

        with (
            patch(
                "orchestune.claim.service.run_git", return_value=MagicMock(returncode=0)
            ),
            patch(
                "orchestune.claim.service.prepare_task_worktree",
                side_effect=mock_prepare_worktree,
            ),
        ):
            outcome = resume_claim(
                claim_id=claim_id,
                owner_token=token.value,
                forge=forge,
                cwd=repo_root,
                state_path=state_path,
            )

        assert outcome.success is True
        assert outcome.claim_id == claim_id
        assert outcome.stage == ClaimStage.COMPLETED
        assert (108, StatusLabel.IN_PROGRESS) in forge.labels_added

        persisted = load_run_state(state_path)
        assert set(persisted.active_worktrees) == {state_key}
        assert (
            persisted.active_worktrees[state_key].claim.claim_stage
            == ClaimStage.COMPLETED.value
        )

    def test_resume_claim_generation_mismatch_rejected(
        self, claim_env: dict[str, Path]
    ) -> None:
        repo_root = claim_env["repo_root"]
        state_path = claim_env["state_path"]
        token = new_owner_token()
        claim_id = new_claim_id()

        reserved_active = make_test_active_worktree(
            issue_number=109,
            branch="claude/issue-109-test-task",
            worktree_path="",
            pid=None,
            started_at=None,
            declared_footprint=(),
            owner_kind=OwnerKind.INTERACTIVE.value,
            claim_id=claim_id,
            claim_stage=ClaimStage.RESERVED.value,
            reservation_kind=ReservationKind.REPOSITORY.value,
            owner_token_digest=owner_token_digest(token),
        )
        with run_state_lock(state_path.with_suffix(".lock")):
            save_run_state(
                RunState(active_worktrees={"109": reserved_active}), state_path
            )

        outcome = resume_claim(
            claim_id="old-generation",
            owner_token="",
            cwd=repo_root,
            state_path=state_path,
        )

        assert outcome.success is False
        assert outcome.failure is not None
        assert outcome.failure.reason == ClaimFailureReason.INVALID_RESUME
        assert outcome.failure.exit_code == ClaimExitCode.INVALID_RESUME

    def test_resume_claim_already_completed_is_idempotent(
        self, claim_env: dict[str, Path]
    ) -> None:
        repo_root = claim_env["repo_root"]
        state_path = claim_env["state_path"]
        token = new_owner_token()
        claim_id = new_claim_id()
        worktree_path = claim_env["worktrees_dir"] / "claude-issue-110-test-task"

        from orchestune.infra.git_cli import run_git
        from orchestune.worktree_ops.claim_marker import write_claim_marker

        run_git(
            ["worktree", "add", "-b", "claude/issue-110-test-task", str(worktree_path)],
            cwd=repo_root,
        )
        write_claim_marker(
            worktree_path,
            claim_id=claim_id,
            branch="claude/issue-110-test-task",
            base_sha=None,
            branch_created=True,
        )
        completed_active = make_test_active_worktree(
            issue_number=110,
            branch="claude/issue-110-test-task",
            worktree_path=str(worktree_path),
            pid=None,
            started_at=None,
            declared_footprint=(),
            owner_kind=OwnerKind.INTERACTIVE.value,
            claim_id=claim_id,
            claim_stage=ClaimStage.COMPLETED.value,
            reservation_kind=ReservationKind.REPOSITORY.value,
            base_ref="origin/main",
            base_sha=None,
            repository_id=(repo_root / ".git").as_posix(),
            claimed_at=0.0,
            owner_token_digest=owner_token_digest(token),
        )
        with run_state_lock(state_path.with_suffix(".lock")):
            save_run_state(
                RunState(active_worktrees={"110": completed_active}), state_path
            )

        outcome = resume_claim(
            claim_id=claim_id,
            owner_token=token.value,
            cwd=repo_root,
            state_path=state_path,
        )

        assert outcome.success is True
        assert outcome.stage == ClaimStage.COMPLETED
        assert outcome.claim_id == claim_id


class TestLockReentrancy:
    """Verifies dispatch internal call does not deadlock under existing run_state_lock."""

    def test_claim_task_under_held_lock(self, claim_env: dict[str, Path]) -> None:
        repo_root = claim_env["repo_root"]
        state_path = claim_env["state_path"]
        lock_path = state_path.with_suffix(".lock")
        issue = _make_issue(number=111)
        forge = MockForge({111: issue})

        with (
            run_state_lock(lock_path),
            patch(
                "orchestune.claim.service.run_git", return_value=MagicMock(returncode=0)
            ),
            patch(
                "orchestune.claim.service.prepare_task_worktree",
                return_value=WorktreePreparation(
                    worktree_path=Path("/tmp/wt111"),
                    branch="claude/issue-111-test-task",
                    accepted=True,
                    created=True,
                    base_sha="sha111",
                ),
            ),
        ):
            request = ClaimRequest(
                issue_number=111,
                state_path=state_path,
                owner_kind=OwnerKind.DISPATCH,
            )
            outcome = claim_task(request, forge=forge, cwd=repo_root)

        assert outcome.success is True
        assert outcome.owner_kind == OwnerKind.DISPATCH

    def test_claim_task_resolves_parent_issue_base_without_view(
        self, claim_env: dict[str, Path]
    ) -> None:
        repo_root = claim_env["repo_root"]
        state_path = claim_env["state_path"]
        footprint_with_parent = (
            "## Footprint\n\n"
            "```yaml\n"
            "subtask_id: test-task\n"
            "footprint: [orchestune/foo.py]\n"
            "parent_issue_number: 894\n"
            "```\n"
        )
        issue = _make_issue(number=101, body=footprint_with_parent)
        forge = MockForge({101: issue})

        captured_base_branch: list[str | None] = []

        def mock_prepare_worktree(
            branch, worktree_root, base_branch, claim_id, **kwargs
        ):
            captured_base_branch.append(base_branch)
            target_path = Path(worktree_root) / branch.replace("/", "-")
            target_path.mkdir(parents=True, exist_ok=True)
            return WorktreePreparation(
                worktree_path=target_path,
                branch=branch,
                accepted=True,
                created=True,
                base_sha="base_sha_894",
            )

        with (
            patch(
                "orchestune.claim.service.run_git", return_value=MagicMock(returncode=0)
            ),
            patch(
                "orchestune.claim.service.prepare_task_worktree",
                side_effect=mock_prepare_worktree,
            ),
        ):
            request = ClaimRequest(issue_number=101, state_path=state_path)
            outcome = claim_task(request, forge=forge, cwd=repo_root)

        assert outcome.success is True
        assert outcome.base_ref == "parent/issue-894"
        assert captured_base_branch == ["parent/issue-894"]

        saved_state = load_run_state(state_path)
        active = saved_state.active_worktrees.get("101")
        assert active is not None
        assert active.claim.base_ref == "parent/issue-894"
        assert active.core.base_branch == "parent/issue-894"


def _held_overlap(owner_kind: str) -> RunState:
    return RunState(
        active_worktrees={
            "90": make_test_active_worktree(
                issue_number=90,
                branch="claude/issue-90-held",
                worktree_path="/tmp/wt90",
                pid=None,
                started_at=None,
                declared_footprint=("orchestune/foo.py",),
                owner_kind=owner_kind,
                claim_id="claim-held-90",
                claim_stage=ClaimStage.COMPLETED.value,
                reservation_kind=ReservationKind.FOOTPRINT.value,
            )
        }
    )


def _prepared(branch, worktree_root, base_branch, claim_id, **kwargs):
    target_path = Path(worktree_root) / branch.replace("/", "-")
    target_path.mkdir(parents=True, exist_ok=True)
    return WorktreePreparation(
        worktree_path=target_path,
        branch=branch,
        accepted=True,
        created=True,
        base_sha="base_sha_123",
    )


class TestInteractiveFootprintOverlapWarning:
    """#1190: interactive同士のfootprint重複は警告に留め、dispatchとの重複は拒否する。"""

    _EXPECTED = ClaimOverlapWarning(
        issue_number=90,
        paths=("orchestune/foo.py",),
        branch="claude/issue-90-held",
        worktree_path=Path("/tmp/wt90"),
    )

    def test_claim_succeeds_with_warning_and_both_reservations_are_held(
        self, claim_env: dict[str, Path]
    ) -> None:
        state_path = claim_env["state_path"]
        with run_state_lock(state_path.with_suffix(".lock")):
            save_run_state(_held_overlap(OwnerKind.INTERACTIVE.value), state_path)
        forge = MockForge({101: _make_issue(number=101), 90: _make_issue(number=90)})

        with (
            patch(
                "orchestune.claim.service.run_git",
                return_value=MagicMock(returncode=0, stdout="abc1234"),
            ),
            patch(
                "orchestune.claim.service.prepare_task_worktree",
                side_effect=_prepared,
            ),
        ):
            outcome = claim_task(
                ClaimRequest(issue_number=101, state_path=state_path),
                forge=forge,
                cwd=claim_env["repo_root"],
            )

        assert outcome.success is True, outcome.failure
        assert outcome.warnings == (self._EXPECTED,)
        assert set(load_run_state(state_path).active_worktrees) == {"90", "101"}
        assert (101, StatusLabel.IN_PROGRESS) in forge.labels_added

    def test_dry_run_reports_warning_without_reserving(
        self, claim_env: dict[str, Path]
    ) -> None:
        state_path = claim_env["state_path"]
        with run_state_lock(state_path.with_suffix(".lock")):
            save_run_state(_held_overlap(OwnerKind.INTERACTIVE.value), state_path)
        forge = MockForge({101: _make_issue(number=101), 90: _make_issue(number=90)})

        outcome = claim_task(
            ClaimRequest(issue_number=101, state_path=state_path, dry_run=True),
            apply=False,
            forge=forge,
            cwd=claim_env["repo_root"],
        )

        assert outcome.success is True, outcome.failure
        assert outcome.stage == ClaimStage.VALIDATING
        assert outcome.warnings == (self._EXPECTED,)
        assert set(load_run_state(state_path).active_worktrees) == {"90"}
        assert forge.labels_added == []

    def test_overlap_with_dispatch_reservation_is_still_rejected(
        self, claim_env: dict[str, Path]
    ) -> None:
        state_path = claim_env["state_path"]
        with run_state_lock(state_path.with_suffix(".lock")):
            save_run_state(_held_overlap(OwnerKind.DISPATCH.value), state_path)
        forge = MockForge({101: _make_issue(number=101), 90: _make_issue(number=90)})

        outcome = claim_task(
            ClaimRequest(issue_number=101, state_path=state_path),
            forge=forge,
            cwd=claim_env["repo_root"],
        )

        assert outcome.success is False
        assert outcome.failure is not None
        assert outcome.failure.reason == ClaimFailureReason.CLAIM_CONFLICT
        assert outcome.failure.conflict_reason == ClaimConflictReason.FOOTPRINT_OVERLAP
        assert outcome.failure.conflicting_issue_number == 90
        assert "footprint_overlap" in outcome.failure.message
        assert outcome.warnings == ()
        assert set(load_run_state(state_path).active_worktrees) == {"90"}

    def test_claim_provisions_missing_parent_base_branch_for_epic(
        self, claim_env: dict[str, Path]
    ) -> None:
        repo_root = claim_env["repo_root"]
        state_path = claim_env["state_path"]
        child_body = (
            "## Footprint\n\n"
            "```yaml\n"
            "subtask_id: child-task\n"
            "footprint: [orchestune/foo.py]\n"
            "parent_issue_number: 50\n"
            "```\n"
        )
        child_issue = _make_issue(number=102, body=child_body)
        parent_issue = _make_issue(
            number=50,
            title="[EPIC] Parent Epic",
            body="<!-- orchestune:decomposition-plan-parent -->\nPlan",
        )
        forge = MockForge({102: child_issue, 50: parent_issue})

        state = {"branch_exists": False, "ensured": False}

        def fake_git_runner(cmd: list[str], **kwargs: object) -> MagicMock:
            if "show-ref" in cmd:
                if state["branch_exists"]:
                    return MagicMock(returncode=0, stdout="abc1234")
                return MagicMock(returncode=1, stdout="")
            return MagicMock(returncode=0, stdout="abc1234")

        def fake_ensure(parent_issue_number: int, *, cwd: object = None) -> None:
            assert parent_issue_number == 50
            state["branch_exists"] = True
            state["ensured"] = True

        worktree_path = claim_env["worktrees_dir"] / "claude-issue-102-child-task"

        def mock_prepare_worktree(
            branch, worktree_root, base_branch, claim_id, **kwargs
        ):
            assert base_branch == "parent/issue-50"
            worktree_path.mkdir(parents=True, exist_ok=True)
            return WorktreePreparation(
                worktree_path=worktree_path,
                branch=branch,
                accepted=True,
                created=True,
                base_sha="abc1234",
            )

        import orchestune.claim.base_branch as base_branch
        import orchestune.claim.service as claim_service

        with (
            patch.object(claim_service, "run_git", side_effect=fake_git_runner),
            patch.object(
                base_branch,
                "ensure_parent_branch",
                side_effect=fake_ensure,
            ),
            patch.object(
                claim_service,
                "prepare_task_worktree",
                side_effect=mock_prepare_worktree,
            ),
        ):
            outcome = claim_task(
                ClaimRequest(issue_number=102, state_path=state_path),
                forge=forge,
                cwd=repo_root,
            )

        assert outcome.success is True, outcome.failure
        assert state["ensured"] is True
        assert (102, StatusLabel.IN_PROGRESS) in forge.labels_added

    def test_claim_fails_when_parent_base_branch_missing_and_parent_not_epic(
        self, claim_env: dict[str, Path]
    ) -> None:
        repo_root = claim_env["repo_root"]
        state_path = claim_env["state_path"]
        child_body = (
            "## Footprint\n\n"
            "```yaml\n"
            "subtask_id: child-task\n"
            "footprint: [orchestune/foo.py]\n"
            "parent_issue_number: 51\n"
            "```\n"
        )
        child_issue = _make_issue(number=103, body=child_body)
        parent_issue = _make_issue(
            number=51,
            title="Non-epic Task",
            body="No marker",
        )
        forge = MockForge({103: child_issue, 51: parent_issue})

        def fake_git_runner(cmd: list[str], **kwargs: object) -> MagicMock:
            if "show-ref" in cmd:
                return MagicMock(returncode=1, stdout="")
            return MagicMock(returncode=0, stdout="abc1234")

        import orchestune.claim.base_branch as base_branch
        import orchestune.claim.service as claim_service

        with (
            patch.object(claim_service, "run_git", side_effect=fake_git_runner),
            patch.object(base_branch, "ensure_parent_branch") as mock_ensure,
        ):
            outcome = claim_task(
                ClaimRequest(issue_number=103, state_path=state_path),
                forge=forge,
                cwd=repo_root,
            )

        assert outcome.success is False
        assert outcome.failure is not None
        assert outcome.failure.reason == ClaimFailureReason.BASE_RESOLUTION_FAILED
        mock_ensure.assert_not_called()
        state = load_run_state(state_path)
        assert "103" not in state.active_worktrees
        assert (103, StatusLabel.IN_PROGRESS) not in forge.labels_added

    def test_resume_worktree_exception_preserves_reservation(
        self, claim_env: dict[str, Path]
    ) -> None:
        repo_root = claim_env["repo_root"]
        state_path = claim_env["state_path"]
        issue = _make_issue(number=104)
        forge = MockForge({104: issue})

        token = new_owner_token().value
        active = make_test_active_worktree(
            issue_number=104,
            claim_id="claim-resume-104",
            claim_stage="reserved",
            branch="claude/issue-104-test-task",
            base_ref="origin/main",
            owner_token_digest=owner_token_digest(token),
            repository_id=(repo_root / ".git").as_posix(),
        )
        with run_state_lock(state_path.with_suffix(".lock")):
            run_state = load_run_state(state_path)
            run_state.active_worktrees["104"] = active
            save_run_state(run_state, state_path)

        import orchestune.claim.service as claim_service

        with (
            patch.object(
                claim_service, "run_git", return_value=MagicMock(returncode=0)
            ),
            patch.object(
                claim_service,
                "prepare_task_worktree",
                side_effect=RuntimeError("transient disk error"),
            ),
        ):
            outcome = claim_task(
                ClaimRequest(
                    issue_number=104,
                    resume_claim_id="claim-resume-104",
                    owner_token=token,
                    state_path=state_path,
                ),
                forge=forge,
                cwd=repo_root,
            )

        assert outcome.success is False
        assert outcome.failure is not None
        assert outcome.stage == ClaimStage.RESERVED, (
            f"stage={outcome.stage!r} reason={outcome.failure.reason!r} "
            f"message={outcome.failure.message!r}"
        )
        assert outcome.claim_id == "claim-resume-104"
        state = load_run_state(state_path)
        assert "104" in state.active_worktrees
