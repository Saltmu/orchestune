"""Orphan PR adoption must reject ambiguous or untrusted PR identity."""

from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from orchestune.claim import service
from orchestune.claim.adopt_pr import (
    duplicate_marker,
    orphan_marker,
    validate_adoption_pr,
    validate_escalation_reason,
    validate_orphan_evidence,
)
from orchestune.claim.cli import _build_parser
from orchestune.claim.contracts import ClaimRequest
from orchestune.claim.resume_validation import _validate_issue_for_resume
from orchestune.claim.service import claim_task, resume_claim
from orchestune.claim.workspace import resolve_claim_workspace
from orchestune.complete.journal import CompletionJournalError
from orchestune.complete.service import _check_adopted_pr
from orchestune.dispatch.gc.orphaned_pr import orphan_receipt
from orchestune.infra.process_utils import run_state_lock
from orchestune.ledger.active_records import ClaimInfo
from orchestune.ledger.run_state import RunState, load_run_state, save_run_state
from orchestune.models import PrRecord
from orchestune.worktree_ops.preparation import WorktreePreparation
from tests.claim_helpers import MockForge, _make_issue
from tests.dispatch_gc_test_support import _active


@pytest.fixture
def pr():
    return PrRecord(
        number=12,
        head_ref="claude/issue-42-task",
        changed_files=(),
        base_ref="parent/issue-4",
        state="OPEN",
        is_cross_repository=False,
        head_sha="a" * 40,
    )


def test_valid_adoption_pr(pr):
    assert validate_adoption_pr([pr], 42, 12, pr.head_ref, pr.base_ref) == pr


@pytest.mark.parametrize(
    "changes",
    [
        {"state": "CLOSED"},
        {"state": "MERGED"},
        {"is_cross_repository": True},
        {"is_cross_repository": None},
        {"head_ref": "other/issue-42-task"},
        {"base_ref": "main"},
        {"head_sha": ""},
        {"head_sha": "bad"},
    ],
)
def test_invalid_pr_is_rejected(pr, changes):
    with pytest.raises(ValueError):
        validate_adoption_pr([replace(pr, **changes)], 42, 12, pr.head_ref, pr.base_ref)


def test_multiple_issue_prs_are_rejected(pr):
    other = replace(pr, number=13, head_ref="other/issue-42-extra")
    with pytest.raises(ValueError):
        validate_adoption_pr([pr, other], 42, 12, pr.head_ref, pr.base_ref)


def test_adoption_option_is_explicit_and_exclusive_with_resume():
    parser = _build_parser()
    assert parser.parse_args(["42", "--adopt-pr", "12"]).adopt_pr == 12
    with pytest.raises(SystemExit):
        parser.parse_args(["42", "--adopt-pr", "12", "--resume", "claim-id"])


@pytest.mark.integration
def test_adoption_does_not_fall_back_to_ordinary_claim(claim_env):
    forge = MockForge({42: _make_issue(number=42)})
    outcome = claim_task(
        ClaimRequest(issue_number=42, adopt_pr=12, state_path=claim_env["state_path"]),
        forge=forge,
        cwd=claim_env["repo_root"],
    )
    assert not outcome.success


def test_adopted_claim_rejects_changed_pr_or_head():
    claim = ClaimInfo(adopted_pr_number=12, adopted_pr_head_sha="a" * 40)
    _check_adopted_pr(claim, "done", 12, "a" * 40)
    with pytest.raises(CompletionJournalError):
        _check_adopted_pr(claim, "done", 13, "a" * 40)
    with pytest.raises(CompletionJournalError):
        _check_adopted_pr(claim, "done", 12, "b" * 40)
    _check_adopted_pr(claim, "blocked", None, "b" * 40)


@pytest.mark.integration
def test_adopted_claim_completes_with_matching_head_and_ci(tmp_path, monkeypatch):
    from complete_lifecycle_test_support import lifecycle_environment

    from orchestune.complete.journal import completion_journal_lock
    from orchestune.complete.service import complete_task

    request, forge, _ = lifecycle_environment(tmp_path, monkeypatch, "done")
    with completion_journal_lock(request.state_path):
        state = load_run_state(request.state_path)
        active = state.active_worktrees["1110"]
        active.claim = replace(
            active.claim, adopted_pr_number=42, adopted_pr_head_sha="a" * 40
        )
        save_run_state(state, request.state_path)
    result = complete_task(request, forge=forge)
    assert result.success, result.failure
    assert forge.labels == {"status:done"}


@pytest.mark.parametrize(
    "labels",
    [
        (),
        ("status:queued",),
        ("status:done",),
        ("status:blocked-human-review", "status:queued"),
    ],
)
def test_adopted_resume_rejects_missing_or_unexpected_status(labels):
    assert (
        _validate_issue_for_resume(_make_issue(number=42, labels=labels), adopted=True)
        is not None
    )


def test_orphan_evidence_requires_exact_generation_and_confirmed_stop(pr):
    old = _active(
        issue_number=42,
        branch=pr.head_ref,
        claim_id="old",
        repository_id="repo",
        pid=43210,
    )
    key, receipt = orphan_receipt(old, pr)
    state = RunState(recovery_receipts={key: receipt})
    assert (
        validate_orphan_evidence(state, "repo", 42, pr, lambda _: True).claim.claim_id
        == "old"
    )
    with pytest.raises(ValueError):
        validate_orphan_evidence(state, "repo", 42, pr, lambda _: False)
    with pytest.raises(ValueError):
        validate_orphan_evidence(
            state, "repo", 42, replace(pr, head_sha="b" * 40), lambda _: True
        )
    state.active_worktrees["42"] = old
    with pytest.raises(ValueError):
        validate_orphan_evidence(state, "repo", 42, pr, lambda _: True)


def test_orphan_evidence_rejects_tampered_snapshot_and_ambiguous_generation(pr):
    old = _active(
        issue_number=42,
        branch=pr.head_ref,
        claim_id="old",
        repository_id="repo",
        pid=43210,
    )
    key, receipt = orphan_receipt(old, pr)
    raw = receipt.to_dict()
    raw["active"]["pid"] = "invalid"
    from orchestune.ledger.recovery_receipts import decode_recovery_receipt

    receipt = decode_recovery_receipt(raw)
    state = RunState(recovery_receipts={key: receipt})
    with pytest.raises(ValueError):
        validate_orphan_evidence(state, "repo", 42, pr, lambda _: True)
    key, receipt = orphan_receipt(old, pr)
    state.recovery_receipts = {key: receipt, "other": receipt}
    with pytest.raises(ValueError):
        validate_orphan_evidence(state, "repo", 42, pr, lambda _: True)


def test_resume_rejects_duplicate_active_entries_for_same_claim(pr):
    old = _active(
        issue_number=42,
        branch=pr.head_ref,
        claim_id="old",
        repository_id="repo",
        pid=43210,
    )
    key, receipt = orphan_receipt(old, pr)
    current = _active(
        issue_number=42,
        branch=pr.head_ref,
        claim_id="new",
        repository_id="repo",
        pid=None,
    )
    state = RunState(
        active_worktrees={"42": current, "duplicate": current},
        recovery_receipts={key: receipt},
    )
    with pytest.raises(ValueError):
        validate_orphan_evidence(
            state, "repo", 42, pr, lambda _: True, allowed_claim_id="new"
        )


def test_escalation_must_be_latest_and_trusted(pr):
    marker = orphan_marker("old", pr)

    def trusted(_):
        return True

    validate_escalation_reason([{"body": marker}], marker, trusted)
    duplicate = duplicate_marker(pr)
    validate_escalation_reason(
        [{"body": marker}, {"body": duplicate}], marker, trusted, duplicate=duplicate
    )
    with pytest.raises(ValueError):
        validate_escalation_reason([{"body": marker}], marker, lambda _: False)
    with pytest.raises(ValueError):
        validate_escalation_reason(
            [{"body": marker}, {"body": "status:blocked-human-review: other failure"}],
            marker,
            trusted,
        )


@pytest.mark.integration
def test_adoption_preview_validates_before_side_effects(claim_env):
    root, state_path = claim_env["repo_root"], claim_env["state_path"]
    workspace = resolve_claim_workspace(root, explicit_state_path=state_path)
    issue = _make_issue(number=42, labels=("status:blocked-human-review",))
    pr = PrRecord(
        number=12,
        head_ref="claude/issue-42-test-task",
        changed_files=(),
        base_ref="main",
        state="OPEN",
        is_cross_repository=False,
        head_sha="a" * 40,
    )
    old = _active(
        issue_number=42,
        branch=pr.head_ref,
        claim_id="old",
        repository_id=workspace.repository_identity,
        pid=43210,
    )
    key, receipt = orphan_receipt(old, pr)
    with run_state_lock(workspace.lock_path):
        save_run_state(RunState(recovery_receipts={key: receipt}), state_path)
    forge = MockForge({42: issue})
    with (
        patch.object(forge, "list_prs", return_value=[pr]),
        patch.object(
            forge,
            "list_all_issue_comments",
            return_value=[{"body": orphan_marker("old", pr), "author": "operator"}],
        ),
        patch.object(forge, "get_authenticated_user", return_value="operator"),
        patch("orchestune.claim.service.is_process_alive", return_value=False),
        patch(
            "orchestune.claim.service.run_git",
            return_value=MagicMock(
                returncode=0, stdout=f"{pr.head_sha}\trefs/heads/{pr.head_ref}\n"
            ),
        ) as git,
        patch("orchestune.claim.service.prepare_task_worktree") as prepare,
    ):
        outcome = claim_task(
            ClaimRequest(
                issue_number=42, adopt_pr=12, state_path=state_path, dry_run=True
            ),
            forge=forge,
            cwd=root,
        )
    assert outcome.success, outcome.failure
    assert all("fetch" not in call.args[0] for call in git.call_args_list)
    prepare.assert_not_called()


@pytest.mark.integration
def test_duplicate_notice_adoption_without_orphan_receipt(claim_env):
    root, state_path = claim_env["repo_root"], claim_env["state_path"]
    workspace = resolve_claim_workspace(root, explicit_state_path=state_path)
    issue = _make_issue(number=42, labels=("status:blocked-human-review",))
    pr = PrRecord(
        number=12,
        head_ref="claude/issue-42-test-task",
        changed_files=(),
        base_ref="main",
        state="OPEN",
        is_cross_repository=False,
        head_sha="a" * 40,
    )
    forge = MockForge({42: issue})

    def git(args, **kwargs):
        output = (
            f"{pr.head_sha}\trefs/heads/{pr.head_ref}\n"
            if "ls-remote" in args
            else f"{pr.head_sha}\n"
        )
        return MagicMock(
            returncode=0,
            stdout=output,
        )

    prepare_calls = 0

    def prepare(branch, worktree_root, base, claim_id, **kwargs):
        nonlocal prepare_calls
        prepare_calls += 1
        path = worktree_root / branch.replace("/", "-")
        if prepare_calls == 1:
            path.mkdir(parents=True)
            raise OSError("interrupted after worktree creation")
        return WorktreePreparation(
            worktree_path=path,
            branch=branch,
            accepted=True,
            created=True,
            base_sha="b" * 40,
        )

    comments = [{"body": duplicate_marker(pr), "author": "operator"}]
    with (
        patch.object(forge, "list_prs", return_value=[pr]),
        patch.object(forge, "get_authenticated_user", return_value="operator"),
        patch.object(service, "is_process_alive", return_value=False),
        patch.object(service, "run_git", side_effect=git),
        patch.object(service, "prepare_task_worktree", side_effect=prepare),
    ):
        forge.event_comments.append({"issue_number": 42, **comments[0]})
        preview = claim_task(
            ClaimRequest(
                issue_number=42, adopt_pr=12, state_path=state_path, dry_run=True
            ),
            forge=forge,
            cwd=root,
        )
        assert preview.success, preview.failure
        assert not load_run_state(state_path).active_worktrees
        assert not forge.labels_added
        assert not (workspace.worktree_root / pr.head_ref.replace("/", "-")).exists()

        interrupted = claim_task(
            ClaimRequest(issue_number=42, adopt_pr=12, state_path=state_path),
            forge=forge,
            cwd=root,
        )

    active = load_run_state(state_path).active_worktrees["42"]
    assert not interrupted.success
    assert interrupted.claim_id == active.claim.claim_id
    assert interrupted.owner_token
    assert Path(active.core.worktree_path).is_dir()
    assert not forge.labels_added
    assert not load_run_state(state_path).recovery_receipts
    with (
        patch.object(forge, "list_prs", return_value=[pr]),
        patch.object(forge, "get_authenticated_user", return_value="operator"),
        patch.object(service, "is_process_alive", return_value=False),
        patch.object(service, "run_git", side_effect=git),
        patch.object(service, "_check_resume_identity", return_value=None),
        patch.object(service, "prepare_task_worktree", side_effect=prepare),
    ):
        resumed = resume_claim(
            active.claim.claim_id or "",
            interrupted.owner_token or "",
            forge=forge,
            cwd=root,
            state_path=state_path,
        )

    assert resumed.success, resumed.failure
    active = load_run_state(state_path).active_worktrees["42"]
    assert (active.claim.adopted_pr_number, active.claim.adopted_pr_head_sha) == (
        12,
        pr.head_sha,
    )
    assert not load_run_state(state_path).recovery_receipts
    assert prepare_calls == 2


@pytest.mark.parametrize("move_head", [False, True])
@pytest.mark.integration
def test_adoption_reserves_exact_pr_head_and_finalizes(claim_env, move_head):
    root, state_path = claim_env["repo_root"], claim_env["state_path"]
    workspace = resolve_claim_workspace(root, explicit_state_path=state_path)
    issue = _make_issue(number=42, labels=("status:blocked-human-review",))
    pr = PrRecord(
        number=12,
        head_ref="claude/issue-42-test-task",
        changed_files=(),
        base_ref="main",
        state="OPEN",
        is_cross_repository=False,
        head_sha="a" * 40,
    )
    old = _active(
        issue_number=42,
        branch=pr.head_ref,
        claim_id="old",
        repository_id=workspace.repository_identity,
        pid=43210,
    )
    key, receipt = orphan_receipt(old, pr)
    with run_state_lock(workspace.lock_path):
        save_run_state(RunState(recovery_receipts={key: receipt}), state_path)
    forge = MockForge({42: issue})

    def git(args, **kwargs):
        output = (
            f"{pr.head_sha}\trefs/heads/{pr.head_ref}\n"
            if "ls-remote" in args
            else pr.head_sha + "\n"
        )
        return MagicMock(returncode=0, stdout=output)

    def prepare(branch, worktree_root, base, claim_id, **kwargs):
        path = worktree_root / branch.replace("/", "-")
        path.mkdir(parents=True, exist_ok=True)
        return WorktreePreparation(
            worktree_path=path,
            branch=branch,
            accepted=True,
            created=True,
            base_sha="b" * 40,
        )

    with (
        patch.object(
            forge,
            "list_prs",
            side_effect=[
                [pr],
                [replace(pr, head_sha="c" * 40) if move_head else pr],
                [pr],
            ],
        ),
        patch.object(
            forge,
            "list_all_issue_comments",
            return_value=[{"body": orphan_marker("old", pr), "author": "operator"}],
        ),
        patch.object(forge, "get_authenticated_user", return_value="operator"),
        patch("orchestune.claim.service.is_process_alive", return_value=False),
        patch("orchestune.claim.service.run_git", side_effect=git),
        patch("orchestune.claim.service.prepare_task_worktree", side_effect=prepare),
    ):
        outcome = claim_task(
            ClaimRequest(issue_number=42, adopt_pr=12, state_path=state_path),
            forge=forge,
            cwd=root,
        )
    active = load_run_state(state_path).active_worktrees["42"]
    assert (active.claim.adopted_pr_number, active.claim.adopted_pr_head_sha) == (
        12,
        pr.head_sha,
    )
    if move_head:
        assert not outcome.success
        assert not forge.labels_added
        assert key in load_run_state(state_path).recovery_receipts
    else:
        assert outcome.success, outcome.failure
        assert key not in load_run_state(state_path).recovery_receipts


@pytest.mark.integration
def test_interrupted_adoption_revalidates_before_resume(claim_env):
    root, state_path = claim_env["repo_root"], claim_env["state_path"]
    workspace = resolve_claim_workspace(root, explicit_state_path=state_path)
    issue = _make_issue(number=42, labels=("status:blocked-human-review",))
    pr = PrRecord(
        number=12,
        head_ref="claude/issue-42-test-task",
        changed_files=(),
        base_ref="main",
        is_cross_repository=False,
        head_sha="a" * 40,
    )
    old = _active(
        issue_number=42,
        branch=pr.head_ref,
        claim_id="old",
        repository_id=workspace.repository_identity,
        pid=43210,
    )
    key, receipt = orphan_receipt(old, pr)
    with run_state_lock(workspace.lock_path):
        save_run_state(RunState(recovery_receipts={key: receipt}), state_path)
    forge = MockForge({42: issue})

    def git(args, **kwargs):
        output = (
            f"{pr.head_sha}\trefs/heads/{pr.head_ref}\n"
            if "ls-remote" in args
            else pr.head_sha + "\n"
        )
        return MagicMock(returncode=0, stdout=output)

    def prepare(branch, worktree_root, base, claim_id, **kwargs):
        path = worktree_root / branch.replace("/", "-")
        path.mkdir(parents=True, exist_ok=True)
        return WorktreePreparation(
            worktree_path=path,
            branch=branch,
            accepted=True,
            created=True,
            base_sha="b" * 40,
        )

    with (
        patch.object(forge, "list_prs", return_value=[pr]),
        patch.object(
            forge,
            "list_all_issue_comments",
            return_value=[{"body": orphan_marker("old", pr), "author": "operator"}],
        ),
        patch.object(forge, "get_authenticated_user", return_value="operator"),
        patch("orchestune.claim.service.is_process_alive", return_value=False),
        patch("orchestune.claim.service.run_git", side_effect=git),
        patch("orchestune.claim.service._check_resume_identity", return_value=None),
        patch(
            "orchestune.claim.service.prepare_task_worktree",
            side_effect=[
                OSError("interrupted"),
                prepare(
                    "claude/issue-42-test-task", workspace.worktree_root, "main", "new"
                ),
            ],
        ),
    ):
        first = claim_task(
            ClaimRequest(issue_number=42, adopt_pr=12, state_path=state_path),
            forge=forge,
            cwd=root,
        )
        assert not first.success and first.claim_id
        result = resume_claim(
            first.claim_id,
            first.owner_token or "",
            forge=forge,
            cwd=root,
            state_path=state_path,
        )
    assert result.success, result.failure


def test_escalated_lock_notices_do_not_break_orphan_adoption(pr):
    """#1654 の再現: 孤立PRの通知 → エスカレーション版のロック通知 → 解除通知の順でも
    --adopt-pr の検証が通る。ロック通知が marker 文字列を含むと、孤立PR通知より後の
    コメントとして拒否されてしまう。"""
    from orchestune.dispatch.locks import (
        render_external_lock_notice,
        render_external_lock_release_notice,
    )
    from orchestune.lock_contracts import ExternalLockConflict

    marker = orphan_marker("claim-1", pr)
    conflicts = (
        ExternalLockConflict(kind="pr", source="#1646", files=("orchestune/x.py",)),
    )
    comments = [
        {"body": f"{marker}\ncompleted_orphaned_pr: PR #{pr.number}"},
        {"body": render_external_lock_notice(conflicts, escalated=True)},
        {"body": render_external_lock_release_notice(escalated=True)},
    ]

    validate_escalation_reason(comments, marker, lambda _: True)


def test_claim_effects_parameter_object():
    """Verify ClaimEffects parameter object structure and re-export."""
    from orchestune.claim.adopt_pr import ClaimEffects as AdoptClaimEffects
    from orchestune.claim.service import ClaimEffects as ServiceClaimEffects

    assert AdoptClaimEffects is ServiceClaimEffects


@pytest.mark.integration
def test_queued_task_with_existing_pr_adopts_branch_without_locking_head_sha(
    claim_env, pr
):
    forge = MockForge(
        {
            42: _make_issue(
                number=42,
                labels=("status:queued",),
                body="```yaml\nsubtask_id: task\nfootprint: [a.py]\n```\n",
            )
        }
    )
    with (
        patch.object(
            forge, "list_open_prs", return_value=[replace(pr, base_ref="main")]
        ),
        patch.object(service, "_perform_git_fetch", return_value=None),
    ):
        outcome = claim_task(
            ClaimRequest(issue_number=42, state_path=claim_env["state_path"]),
            forge=forge,
            cwd=claim_env["repo_root"],
            default_base="main",
        )
    assert outcome.success, outcome.failure
    assert outcome.branch == pr.head_ref
    assert outcome.existing_pr_number == pr.number
    assert outcome.existing_pr_branch == pr.head_ref
    state = load_run_state(claim_env["state_path"])
    assert state.active_worktrees["42"].claim.adopted_pr_number is None


@pytest.mark.integration
def test_queued_task_with_multiple_open_prs_does_not_auto_adopt_ambiguous_branch(
    claim_env, pr
):
    forge = MockForge(
        {
            42: _make_issue(
                number=42,
                labels=("status:queued",),
                body="```yaml\nsubtask_id: task\nfootprint: [a.py]\n```\n",
            )
        }
    )
    pr1 = replace(pr, base_ref="main")
    pr2 = replace(
        pr,
        number=13,
        head_ref="claude/issue-42-other",
        closes_issue_numbers=(42,),
        base_ref="main",
    )
    with (
        patch.object(forge, "list_open_prs", return_value=[pr1, pr2]),
        patch.object(service, "_perform_git_fetch", return_value=None),
    ):
        outcome = claim_task(
            ClaimRequest(issue_number=42, state_path=claim_env["state_path"]),
            forge=forge,
            cwd=claim_env["repo_root"],
            default_base="main",
        )
    assert outcome.success, outcome.failure
    assert outcome.branch != pr.head_ref
    assert outcome.existing_pr_number is None


@pytest.mark.integration
def test_queued_task_with_noncanonical_pr_branch_preserves_exact_branch_in_reservation(
    claim_env,
):
    forge = MockForge(
        {
            42: _make_issue(
                number=42,
                labels=("status:queued",),
                body="```yaml\nsubtask_id: task\nfootprint: [a.py]\n```\n",
            )
        }
    )
    noncanonical_pr = PrRecord(
        number=14,
        head_ref="fix/resume-work",
        changed_files=(),
        base_ref="main",
        state="OPEN",
        is_cross_repository=False,
        closes_issue_numbers=(42,),
        head_sha="a" * 40,
    )
    with (
        patch.object(forge, "list_open_prs", return_value=[noncanonical_pr]),
        patch.object(service, "_perform_git_fetch", return_value=None),
    ):
        outcome = claim_task(
            ClaimRequest(issue_number=42, state_path=claim_env["state_path"]),
            forge=forge,
            cwd=claim_env["repo_root"],
            default_base="main",
        )
    assert outcome.success, outcome.failure
    assert outcome.branch == "fix/resume-work"
    assert outcome.existing_pr_number == 14
    state = load_run_state(claim_env["state_path"])
    assert state.active_worktrees["42"].core.branch == "fix/resume-work"


@pytest.mark.integration
def test_queued_task_with_mismatched_pr_base_fails_closed(claim_env, pr):
    from orchestune.claim.contracts import ClaimFailureReason

    forge = MockForge(
        {
            42: _make_issue(
                number=42,
                labels=("status:queued",),
                body="```yaml\nsubtask_id: task\nfootprint: [a.py]\n```\n",
            )
        }
    )
    mismatched_pr = replace(pr, base_ref="parent/issue-1952")
    with patch.object(forge, "list_open_prs", return_value=[mismatched_pr]):
        outcome = claim_task(
            ClaimRequest(issue_number=42, state_path=claim_env["state_path"]),
            forge=forge,
            cwd=claim_env["repo_root"],
            default_base="main",
        )
    assert outcome.success is False
    assert outcome.failure is not None
    assert outcome.failure.reason is ClaimFailureReason.CLAIM_CONFLICT
    assert "parent/issue-1952" in outcome.failure.message
    assert "Retarget PR #12" in outcome.failure.next_actions[0]


@pytest.mark.integration
def test_claim_next_missing_remote_pr_ref_fails_closed(tmp_path: Path) -> None:
    import subprocess
    from typing import Any, cast

    from orchestune.claim.contracts import ClaimFailureReason
    from orchestune.claim.service import claim_task
    from orchestune.labels import StatusLabel
    from orchestune.models import IssueRecord, PrRecord

    origin = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True
    )
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", str(origin)], check=True
    )
    subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "main"], check=True)

    issue = IssueRecord(
        number=783,
        title="Missing remote PR ref",
        body="```yaml\nsubtask_id: t-783\nfootprint: [a.py]\n```",
        state="OPEN",
        labels=(StatusLabel.QUEUED.value,),
        created_at="2026-12-03T00:00:00Z",
    )
    missing_pr = PrRecord(
        number=459,
        head_ref="claude/issue-783-t-783",
        changed_files=("a.py",),
        base_ref="main",
        state="OPEN",
        is_cross_repository=False,
        head_sha="f" * 40,
    )

    class _FakeForge:
        def get_issue(self, issue_number: int) -> IssueRecord | None:
            return issue if issue_number == 783 else None

        def list_open_prs(self) -> list[PrRecord]:
            return [missing_pr]

        def list_all_issue_comments(self, _issue_number: int) -> list[dict[str, Any]]:
            return []

    outcome = claim_task(
        ClaimRequest(
            issue_number=783, state_path=repo / ".orchestune" / "run_state.json"
        ),
        forge=cast(Any, _FakeForge()),
        cwd=repo,
    )
    assert outcome.success is False
    assert outcome.failure is not None
    assert outcome.failure.reason is ClaimFailureReason.CLAIM_CONFLICT
    assert "could not be resolved" in outcome.failure.message


def test_queued_task_does_not_adopt_unrelated_issue_substring_pr() -> None:
    from orchestune.claim.next_selector import find_existing_open_pr_for_issue

    unrelated_pr = PrRecord(
        number=99,
        head_ref="task/issue-142-task",
        changed_files=(),
        base_ref="main",
        state="OPEN",
        is_cross_repository=False,
        closes_issue_numbers=(142,),
        head_sha="a" * 40,
    )

    class _Forge:
        def list_open_prs(self) -> list[PrRecord]:
            return [unrelated_pr]

    assert find_existing_open_pr_for_issue(_Forge(), 42, subtask_id="task") is None


def test_existing_pr_lookup_preserves_rest_only_claims(tmp_path: Path) -> None:
    import json
    import subprocess
    from typing import Any

    from orchestune.claim.next_selector import find_existing_open_pr_for_issue
    from orchestune.forge import GitHubForge

    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> str:
        calls.append(cmd)
        if cmd[:3] == ["gh", "pr", "list"]:
            raise subprocess.CalledProcessError(
                1,
                cmd,
                stderr="GraphQL: HTTP 403 Forbidden (https://api.github.com/graphql)",
            )
        if "pulls?state=open&per_page=100" in cmd[-1]:
            return json.dumps(
                [
                    [
                        {
                            "number": 321,
                            "state": "open",
                            "title": "Existing PR",
                            "body": "",
                            "head": {
                                "ref": "task/issue-42-demo",
                                "sha": "c" * 40,
                                "repo": {"full_name": "Saltmu/orchestune"},
                            },
                            "base": {
                                "ref": "main",
                                "repo": {"full_name": "Saltmu/orchestune"},
                            },
                        }
                    ]
                ]
            )
        if "issues/42/comments" in cmd[-1]:
            return json.dumps([[]])
        raise AssertionError(f"Unexpected command: {cmd}")

    forge = GitHubForge()
    forge._graphql_unavailable = True

    with patch.object(forge, "_run", side_effect=fake_run):
        ctx = find_existing_open_pr_for_issue(forge, 42, subtask_id="demo")
        assert ctx is not None
        assert ctx.pr_number == 321
        assert ctx.branch == "task/issue-42-demo"
        assert ctx.head_sha == "c" * 40
        assert ctx.base_ref == "main"
        assert all(c[:3] != ["gh", "pr", "list"] for c in calls)

        forge._graphql_unavailable = False
        ctx_fallback = find_existing_open_pr_for_issue(forge, 42, subtask_id="demo")
        assert ctx_fallback is not None
        assert ctx_fallback.pr_number == 321


def test_existing_pr_lookup_handles_called_process_error_gracefully() -> None:
    import subprocess

    from orchestune.claim.next_selector import find_existing_open_pr_for_issue

    class _FailingForge:
        def list_open_prs(self) -> list[PrRecord]:
            raise subprocess.CalledProcessError(1, ["gh", "pr", "list"], stderr="boom")

    assert find_existing_open_pr_for_issue(_FailingForge(), 42) is None
