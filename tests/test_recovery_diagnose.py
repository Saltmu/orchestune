"""TDD tests for unified auto-diagnosing recovery (#2169)."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import cast

import pytest

from orchestune.forge import Forge
from orchestune.labels import StatusLabel
from orchestune.models import IssueRecord, PrRecord
from orchestune.recovery.cli import main
from orchestune.recovery.contracts import RecoveryRequest
from orchestune.recovery.diagnose import RecoveryObservation, plan_recovery
from orchestune.recovery.service import recover_claim

pytestmark = pytest.mark.integration

pytest_plugins = ["tests.test_local_claim_identity"]


class _FakeForge:
    def __init__(
        self,
        *,
        state: str = "OPEN",
        labels: tuple[str, ...] = (),
        open_prs: list[PrRecord] | None = None,
        all_prs: list[PrRecord] | None = None,
    ) -> None:
        self.state = state
        self.labels = list(labels)
        self.open_prs = open_prs or []
        self.all_prs = all_prs if all_prs is not None else list(self.open_prs)
        self.removed_labels: list[tuple[int, str]] = []
        self.added_labels: list[tuple[int, str]] = []
        self.comments: list[tuple[int, str]] = []
        self.body_updates: list[tuple[int, str]] = []

    def get_issue(self, issue_number: int | str) -> IssueRecord | None:
        return IssueRecord(
            number=int(issue_number),
            title="Test issue",
            body="",
            labels=tuple(self.labels),
            created_at="",
            state=self.state,
        )

    def get_issue_state(self, issue_number: int | str) -> str:
        return self.state

    def get_issue_labels(self, issue_number: int | str) -> tuple[str, ...]:
        return tuple(self.labels)

    def add_label(self, issue_number: int | str, label: str) -> None:
        if label not in self.labels:
            self.labels.append(label)
        self.added_labels.append((int(issue_number), label))

    def remove_label(self, issue_number: int | str, label: str) -> None:
        if label in self.labels:
            self.labels.remove(label)
        self.removed_labels.append((int(issue_number), label))

    def add_comment(self, issue_number: int | str, body: str) -> None:
        self.comments.append((int(issue_number), body))

    def update_issue_body(self, issue_number: int | str, body: str) -> None:
        self.body_updates.append((int(issue_number), body))

    def list_open_prs(self, **_kwargs) -> list[PrRecord]:
        return list(self.open_prs)

    def list_prs(self, state: str = "open", **_kwargs) -> list[PrRecord]:
        if state == "open":
            return list(self.open_prs)
        return list(self.all_prs)


def _obs(**overrides) -> RecoveryObservation:
    base = RecoveryObservation(
        issue_number=7,
        has_active_claim=False,
        ambiguous_active=False,
        claim_id=None,
        owner_kind=None,
        pid=None,
        process_alive=False,
        external_id=None,
        launch_attempt_id=None,
        launch_phase=None,
        completion_stage=None,
        completion_id=None,
        completion_handoff_ready=False,
        blocked_handoff_ready=False,
        done_handoff_ready=False,
        completion_pending=False,
        existing_release_receipt_key=None,
        worktree_path=None,
        worktree_exists=False,
        repo_matches=True,
        marker_present=False,
        marker_matches_generation=True,
        worktree_status="absent",
        inside_target_worktree=False,
        local_task_branches=(),
        remote_task_branches=(),
        issue_state=None,
        issue_labels=(),
        open_prs=(),
        has_passed_pr=False,
        forge_available=True,
    )
    return replace(base, **overrides)


def test_plan_priority_1_refuses_active_process_or_completion():
    req = RecoveryRequest(issue_number=7)
    plan_proc = plan_recovery(
        _obs(has_active_claim=True, process_alive=True, pid=123), req
    )
    assert plan_proc.action == "refuse_active"

    plan_comp = plan_recovery(
        _obs(
            has_active_claim=True,
            completion_pending=True,
            completion_stage="committing",
        ),
        req,
    )
    assert plan_comp.action == "refuse_active"


def _done_handoff_obs(**overrides):
    """Handed-off done completion whose GC finalization is stuck (#2381)."""
    base = dict(
        has_active_claim=True,
        claim_id="claim-1",
        owner_kind="interactive",
        completion_stage="handed_off",
        completion_id="completion-1",
        completion_handoff_ready=True,
        done_handoff_ready=True,
        completion_pending=True,
        worktree_exists=False,
        issue_state="CLOSED",
        issue_labels=(StatusLabel.DONE.value,),
    )
    base.update(overrides)
    return _obs(**base)


def test_done_handoff_release_requires_confirm_flag():
    plan = plan_recovery(_done_handoff_obs(), RecoveryRequest(issue_number=7))
    assert plan.action == "confirm_external_stopped"
    assert plan.requires_confirm_external_stopped
    assert "--confirm-external-stopped" in (plan.next_command or "")


def test_done_handoff_release_with_confirm_flag():
    plan = plan_recovery(
        _done_handoff_obs(),
        RecoveryRequest(issue_number=7, confirm_external_stopped=True),
    )
    assert plan.action == "release_claim"
    assert plan.target_status is None


def test_done_handoff_release_accepts_done_label_on_open_issue():
    plan = plan_recovery(
        _done_handoff_obs(issue_state="OPEN"),
        RecoveryRequest(issue_number=7, confirm_external_stopped=True),
    )
    assert plan.action == "release_claim"


def test_done_handoff_refused_when_issue_not_terminal():
    plan = plan_recovery(
        _done_handoff_obs(issue_state="OPEN", issue_labels=()),
        RecoveryRequest(issue_number=7, confirm_external_stopped=True),
    )
    assert plan.action == "refuse_active"


def test_done_handoff_refused_when_worktree_exists():
    plan = plan_recovery(
        _done_handoff_obs(
            worktree_exists=True, worktree_status="clean", marker_present=True
        ),
        RecoveryRequest(issue_number=7, confirm_external_stopped=True),
    )
    assert plan.action == "refuse_active"


def test_done_handoff_refused_for_explicit_target():
    plan = plan_recovery(
        _done_handoff_obs(),
        RecoveryRequest(issue_number=7, to="queued", confirm_external_stopped=True),
    )
    assert plan.action == "refuse_active"


def test_completion_pending_without_done_handoff_still_refused():
    plan = plan_recovery(
        _done_handoff_obs(done_handoff_ready=False, completion_stage="committing"),
        RecoveryRequest(issue_number=7, confirm_external_stopped=True),
    )
    assert plan.action == "refuse_active"


def test_confirmed_retry_after_local_release_is_already_released():
    # Rerunning the documented #2381 command after it succeeded must stay
    # idempotent instead of routing to external recovery and failing.
    plan = plan_recovery(
        _obs(existing_release_receipt_key="repo::7::claim-1::release"),
        RecoveryRequest(issue_number=7, confirm_external_stopped=True),
    )
    assert plan.action == "already_released"
    assert plan.receipt_key == "repo::7::claim-1::release"


def test_confirmed_retry_after_external_release_stays_external():
    plan = plan_recovery(
        _obs(
            existing_release_receipt_key="repo::7::claim-1::release",
            existing_release_receipt_external_linked=True,
        ),
        RecoveryRequest(issue_number=7, confirm_external_stopped=True),
    )
    assert plan.action == "recover_external"


def test_plan_priority_2_external_requires_confirm_flag():
    obs = _obs(
        has_active_claim=True,
        claim_id="claim-1",
        external_id="ext-1",
        launch_attempt_id="att-1",
    )
    plan_wait = plan_recovery(obs, RecoveryRequest(issue_number=7))
    assert plan_wait.action == "confirm_external_stopped"
    assert plan_wait.requires_confirm_external_stopped is True

    plan_ok = plan_recovery(
        obs, RecoveryRequest(issue_number=7, confirm_external_stopped=True)
    )
    assert plan_ok.action == "recover_external"


def test_plan_priority_3_clears_coexisting_done_and_human_review():
    obs = _obs(
        issue_state="OPEN",
        issue_labels=(StatusLabel.DONE.value, StatusLabel.BLOCKED_HUMAN_REVIEW.value),
        has_passed_pr=True,
    )
    plan = plan_recovery(obs, RecoveryRequest(issue_number=7))
    assert plan.action == "clear_human_review"


def test_plan_priority_4_restarts_blocked_and_allows_override():
    obs = _obs(
        has_active_claim=True,
        claim_id="claim-1",
        owner_kind="interactive",
        blocked_handoff_ready=True,
        worktree_exists=True,
        marker_present=True,
    )
    assert (
        plan_recovery(obs, RecoveryRequest(issue_number=7)).action == "restart_blocked"
    )
    plan_q = plan_recovery(obs, RecoveryRequest(issue_number=7, to="queued"))
    assert plan_q.action == "release_claim"
    assert plan_q.target_status == "queued"


def test_plan_priority_5_restores_missing_marker():
    obs = _obs(
        has_active_claim=True,
        claim_id="claim-1",
        owner_kind="dispatch",
        worktree_exists=True,
        marker_present=False,
    )
    assert (
        plan_recovery(obs, RecoveryRequest(issue_number=7)).action == "restore_marker"
    )


def test_plan_priority_6_interactive_unknown_pid_releases_to_review():
    obs = _obs(
        has_active_claim=True,
        claim_id="claim-1",
        owner_kind="interactive",
        pid=None,
        worktree_exists=True,
        marker_present=True,
    )
    plan = plan_recovery(obs, RecoveryRequest(issue_number=7))
    assert plan.action == "release_to_review"
    assert plan.target_status == "blocked-human-review"


def test_plan_priority_7_dispatch_releases_claim_and_guards_mismatch():
    obs_ok = _obs(
        has_active_claim=True,
        claim_id="claim-1",
        owner_kind="dispatch",
        worktree_exists=True,
        marker_present=True,
    )
    assert (
        plan_recovery(obs_ok, RecoveryRequest(issue_number=7)).action == "release_claim"
    )

    obs_absent = _obs(
        has_active_claim=True,
        claim_id="claim-1",
        owner_kind="dispatch",
        worktree_exists=False,
        repo_matches=False,
    )
    plan_fail = plan_recovery(obs_absent, RecoveryRequest(issue_number=7))
    assert plan_fail.requires_allow_repo_mismatch is True
    plan_allow = plan_recovery(
        obs_absent, RecoveryRequest(issue_number=7, allow_repo_mismatch=True)
    )
    assert plan_allow.action == "release_claim"


def test_plan_priority_8_abandoned_in_progress():
    obs = _obs(
        issue_state="OPEN",
        issue_labels=(StatusLabel.IN_PROGRESS.value,),
    )
    plan_q = plan_recovery(obs, RecoveryRequest(issue_number=7))
    assert plan_q.action == "release_abandoned_in_progress"
    assert plan_q.target_status == "queued"

    plan_r = plan_recovery(
        obs, RecoveryRequest(issue_number=7, to="blocked-human-review")
    )
    assert plan_r.action == "release_abandoned_in_progress"
    assert plan_r.target_status == "blocked-human-review"


def test_plan_priority_9_and_10_already_released_and_no_action():
    obs_rel = _obs(existing_release_receipt_key="repo::7::claim-1::release")
    assert (
        plan_recovery(obs_rel, RecoveryRequest(issue_number=7)).action
        == "already_released"
    )

    assert plan_recovery(_obs(), RecoveryRequest(issue_number=7)).action == "no_action"


def test_clear_human_review_preview_and_apply(local_claim, monkeypatch, capsys):
    workspace, active, _worktree = local_claim
    # Remove active claim so issue labels govern recovery (no active claim).
    raw = json.loads(workspace.run_state_path.read_text(encoding="utf-8"))
    raw["active_worktrees"].clear()
    workspace.run_state_path.write_text(json.dumps(raw), encoding="utf-8")

    forge = _FakeForge(
        state="OPEN",
        labels=(StatusLabel.DONE.value, StatusLabel.BLOCKED_HUMAN_REVIEW.value),
        all_prs=[
            PrRecord(
                number=99,
                head_ref="task/issue-7-test",
                changed_files=(),
                closes_issue_numbers=(7,),
                state="MERGED",
                merged_at="2026-12-01T00:00:00Z",
            )
        ],
    )
    monkeypatch.chdir(workspace.repository_root)
    assert main(["--issue", "7"], forge=forge) == 0
    out_preview = capsys.readouterr().out
    assert "clear_human_review" in out_preview
    assert StatusLabel.BLOCKED_HUMAN_REVIEW.value in forge.labels

    assert main(["--issue", "7", "--apply", "--json"], forge=forge) == 0
    out_apply = json.loads(capsys.readouterr().out)
    assert out_apply["success"] is True
    assert out_apply["action"] == "cleared_human_review"
    assert StatusLabel.BLOCKED_HUMAN_REVIEW.value not in forge.labels
    assert StatusLabel.DONE.value in forge.labels


def test_cli_human_summary_default_and_json_flag(local_claim, monkeypatch, capsys):
    workspace, active, _worktree = local_claim
    monkeypatch.chdir(workspace.repository_root)
    forge = _FakeForge()

    assert main(["--issue", "7"], forge=forge) == 0
    human_out = capsys.readouterr().out
    assert not human_out.lstrip().startswith("{")
    assert "orchestune recover --issue 7 --apply" in human_out

    assert main(["--issue", "7", "--json"], forge=forge) == 0
    json_out = json.loads(capsys.readouterr().out)
    assert json_out["issue_number"] == 7
    assert json_out["diagnostics"]["claim_id"] == active.claim.claim_id


def test_toctou_aborts_when_state_changes_before_lock(local_claim, monkeypatch):
    from orchestune.recovery import service

    workspace, active, _worktree = local_claim
    orig_observe = service.observe_recovery
    calls = 0

    def changing_observe(*args, **kwargs):
        nonlocal calls
        calls += 1
        obs = orig_observe(*args, **kwargs)
        if calls == 2:
            return replace(obs, claim_id="claim-changed-under-lock")
        return obs

    monkeypatch.setattr(service, "observe_recovery", changing_observe)
    res = recover_claim(
        RecoveryRequest(issue_number=7, to="queued", apply=True),
        cwd=workspace.repository_root,
    )
    assert not res.success
    assert res.action == "held"
    assert "TOCTOU" in res.reason


def test_restart_receipt_routes_retry_to_restart_blocked():
    obs = _obs(
        has_active_claim=True,
        claim_id="claim-new",
        owner_kind="interactive",
        pid=None,
        worktree_exists=True,
        marker_present=True,
        has_restart_receipt=True,
    )
    plan = plan_recovery(obs, RecoveryRequest(issue_number=7))
    assert plan.action == "restart_blocked"


def test_marker_restore_allowed_when_completion_pending():
    obs = _obs(
        has_active_claim=True,
        claim_id="claim-1",
        owner_kind="interactive",
        completion_pending=True,
        completion_stage="outcome_posted",
        worktree_exists=True,
        marker_present=False,
        repo_matches=True,
    )
    assert (
        plan_recovery(obs, RecoveryRequest(issue_number=7)).action == "restore_marker"
    )
    assert (
        plan_recovery(obs, RecoveryRequest(issue_number=7, to="restore-marker")).action
        == "restore_marker"
    )
    assert (
        plan_recovery(obs, RecoveryRequest(issue_number=7, to="queued")).action
        == "refuse_active"
    )


def test_clear_human_review_runs_with_release_receipt_via_forge_factory(
    local_claim, monkeypatch
):
    from orchestune.ledger.recovery_receipts import (
        RELEASE_OPERATION,
        build_recovery_receipt,
    )
    from orchestune.ledger.run_state import RunState, save_run_state

    workspace, active, _worktree = local_claim
    key, receipt = build_recovery_receipt(
        active=active,
        repository_id=workspace.repository_identity,
        issue_number=7,
        operation=RELEASE_OPERATION,
        reason="earlier release",
    )
    save_run_state(
        RunState(active_worktrees={}, recovery_receipts={key: receipt}),
        workspace.run_state_path,
    )
    forge = _FakeForge(
        state="OPEN",
        labels=(StatusLabel.DONE.value, StatusLabel.BLOCKED_HUMAN_REVIEW.value),
        all_prs=[
            PrRecord(
                number=99,
                head_ref="task/issue-7-test",
                changed_files=(),
                closes_issue_numbers=(7,),
                state="MERGED",
                merged_at="2026-12-01T00:00:00Z",
            )
        ],
    )
    res = recover_claim(
        RecoveryRequest(issue_number=7, apply=True),
        cwd=workspace.repository_root,
        forge_factory=lambda: forge,
    )
    assert res.success
    assert res.action == "cleared_human_review"
    assert StatusLabel.BLOCKED_HUMAN_REVIEW.value not in forge.labels


def test_second_blocked_completion_after_restart_is_not_treated_as_replay(
    local_claim,
):
    from orchestune.ledger.recovery_receipts import (
        RESTART_BLOCKED_OPERATION,
        RecoveryActiveSnapshot,
        RestartBlockedReceipt,
    )
    from orchestune.ledger.run_state import RunState, save_run_state
    from orchestune.recovery.blocked_restart import _find_restart_receipt

    workspace, active, _worktree = local_claim
    snap = RecoveryActiveSnapshot.from_json(
        json.loads(workspace.run_state_path.read_text(encoding="utf-8"))[
            "active_worktrees"
        ]["7"]
    )
    receipt = RestartBlockedReceipt(
        schema_version=1,
        repository_id=workspace.repository_identity,
        issue_number=7,
        claim_id="claim-prev",
        operation=RESTART_BLOCKED_OPERATION,
        phase="restarted",
        reason="first restart",
        new_claim_id=active.claim.claim_id or "claim-original",
        recorded_at="2026-12-01T00:00:00Z",
        worktree_action="retain",
        active=snap,
        replacement=snap,
    )
    reblocked = replace(
        active,
        completion=replace(
            active.completion,
            completion_id="comp-2",
            completion_result="blocked",
        ),
    )
    state = RunState(
        active_worktrees={"7": reblocked},
        recovery_receipts={
            f"{workspace.repository_identity}::7::claim-prev::restart-blocked": receipt
        },
    )
    save_run_state(state, workspace.run_state_path)
    assert (
        _find_restart_receipt(7, active.claim.claim_id or "", state, workspace) is None
    )


def test_clear_human_review_runs_for_stopped_dispatch_claim_via_forge_factory(
    local_claim,
):
    from orchestune.ledger.run_state import RunState, save_run_state
    from tests.dispatch_test_support import replace_flat

    workspace, active, _worktree = local_claim
    dispatch_active = replace_flat(active, owner_kind="dispatch")
    save_run_state(
        RunState(active_worktrees={"7": dispatch_active}), workspace.run_state_path
    )
    forge = _FakeForge(
        state="OPEN",
        labels=(StatusLabel.DONE.value, StatusLabel.BLOCKED_HUMAN_REVIEW.value),
        all_prs=[
            PrRecord(
                number=99,
                head_ref="task/issue-7-test",
                changed_files=(),
                closes_issue_numbers=(7,),
                state="MERGED",
                merged_at="2026-12-01T00:00:00Z",
            )
        ],
    )
    res = recover_claim(
        RecoveryRequest(issue_number=7, apply=True),
        cwd=workspace.repository_root,
        forge_factory=lambda: forge,
    )
    assert res.success
    assert res.action == "cleared_human_review"
    assert StatusLabel.BLOCKED_HUMAN_REVIEW.value not in forge.labels


def test_reconcile_release_to_review_with_existing_release_receipt(local_claim):
    from orchestune.ledger.recovery_receipts import (
        RELEASE_OPERATION,
        build_recovery_receipt,
    )
    from orchestune.ledger.run_state import RunState, save_run_state

    workspace, active, _worktree = local_claim
    key, receipt = build_recovery_receipt(
        active=active,
        repository_id=workspace.repository_identity,
        issue_number=7,
        operation=RELEASE_OPERATION,
        reason="earlier release",
    )
    save_run_state(
        RunState(active_worktrees={}, recovery_receipts={key: receipt}),
        workspace.run_state_path,
    )
    forge = _FakeForge(
        state="OPEN",
        labels=(StatusLabel.IN_PROGRESS.value,),
        open_prs=[
            PrRecord(
                number=42,
                head_ref="task/issue-7-test",
                changed_files=(),
                closes_issue_numbers=(7,),
                state="OPEN",
            )
        ],
    )
    res = recover_claim(
        RecoveryRequest(issue_number=7, to="blocked-human-review", apply=True),
        cwd=workspace.repository_root,
        forge=forge,
    )
    assert res.success
    assert res.action == "released_to_review"
    assert StatusLabel.BLOCKED_HUMAN_REVIEW.value in forge.labels


@pytest.mark.parametrize("target", ["restore-marker", "restart"])
def test_orphaned_in_progress_rejects_incompatible_targets(local_claim, target: str):
    import subprocess

    workspace, _active, _worktree = local_claim
    subprocess.run(
        [
            "git",
            "-C",
            str(workspace.repository_root),
            "remote",
            "add",
            "origin",
            str(workspace.repository_root),
        ],
        check=True,
    )
    forge = _FakeForge(
        state="OPEN",
        labels=(StatusLabel.IN_PROGRESS.value,),
    )
    for apply_flag in (False, True):
        res = recover_claim(
            RecoveryRequest(issue_number=99, to=target, apply=apply_flag),
            cwd=workspace.repository_root,
            forge=cast(Forge, forge),
        )
        assert not res.success
        assert res.action == "held"
        assert target in res.reason
        assert forge.labels == [StatusLabel.IN_PROGRESS.value]


def test_external_claim_rejects_restore_marker():
    with pytest.raises(ValueError, match="restore-marker"):
        RecoveryRequest(
            issue_number=7,
            to="restore-marker",
            confirm_external_stopped=True,
            reason="stopped",
        ).validate()

    obs = _obs(
        has_active_claim=True,
        claim_id="claim-ext-1",
        external_id="exec-1",
    )
    plan = plan_recovery(obs, RecoveryRequest(issue_number=7, to="restore-marker"))
    assert plan.action == "refuse_incompatible"
    assert "restore-marker" in plan.reason


def test_observe_recovery_finds_release_receipt_with_root_repository_id(local_claim):
    from orchestune.ledger.recovery_receipts import ReleaseReceipt
    from orchestune.ledger.run_state import RunState
    from orchestune.recovery.diagnose import observe_recovery

    workspace, active, _worktree = local_claim
    root_repo_id = workspace.repository_root.as_posix()
    key = f"{root_repo_id}::7::{active.claim.claim_id}::release"
    receipt = ReleaseReceipt(
        schema_version=1,
        repository_id=root_repo_id,
        issue_number=7,
        claim_id=active.claim.claim_id,
        operation="release",
        reason="released",
        recorded_at="2026-12-06T00:00:00+00:00",
        worktree_action="retain",
        active=None,
    )
    state = RunState(recovery_receipts={key: receipt})
    obs = observe_recovery(7, state, workspace, workspace.repository_root)
    assert obs.existing_release_receipt_key == key
    plan = plan_recovery(obs, RecoveryRequest(issue_number=7))
    assert plan.action == "already_released"
