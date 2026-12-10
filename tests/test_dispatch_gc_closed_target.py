"""#1526: closed-target interactive claims leave the ledger with a release receipt."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.gc import closed_target
from orchestune.dispatch.gc.closed_target import (
    closed_target_candidates,
    decide_closed_target,
    release_closed_target_claims,
    release_in_state,
)
from orchestune.dispatch.gc.collection import _gc_release_receipt
from orchestune.infra.process_utils import run_state_lock
from orchestune.ledger.active_codec import encode_active_worktree
from orchestune.ledger.run_state import (
    claim_was_released,
    load_run_state_readonly,
    save_run_state,
)
from orchestune.worktree_ops.claim_marker import claim_marker_path, write_claim_marker
from tests.dispatch_test_support import replace_flat

pytestmark = pytest.mark.integration

pytest_plugins = ["tests.test_local_claim_identity"]


@pytest.fixture(autouse=True)
def _run_from_the_primary_checkout(local_claim, monkeypatch):
    """The Dispatcher resolves its workspace from the checkout it runs in."""
    monkeypatch.chdir(local_claim[0].repository_root)


class _StateForge:
    def __init__(self, state: str | Exception) -> None:
        self.state = state
        self.calls: list[int] = []

    def get_issue_state(self, issue_number: int | str) -> str:
        self.calls.append(int(issue_number))
        if isinstance(self.state, Exception):
            raise self.state
        return self.state


def _save(workspace: Any, state: Any) -> None:
    with run_state_lock(workspace.lock_path):
        save_run_state(state, workspace.run_state_path)


def _replace_active(workspace: Any, **values: Any) -> Any:
    state = load_run_state_readonly(workspace.run_state_path)
    state.active_worktrees["7"] = replace_flat(state.active_worktrees["7"], **values)
    _save(workspace, state)
    return state.active_worktrees["7"]


def _decide(workspace: Any, forge: Any) -> Any:
    state = load_run_state_readonly(workspace.run_state_path)
    return decide_closed_target(
        "7", state.active_worktrees["7"], state, workspace, forge
    )


def _config(workspace: Any, forge: Any, *, apply: bool = True) -> DispatcherConfig:
    return cast(
        DispatcherConfig,
        SimpleNamespace(
            worktree_root=workspace.worktree_root,
            run_state_path=workspace.run_state_path,
            resolved_forge=forge,
            apply=apply,
            window_seconds=3600.0,
        ),
    )


@pytest.mark.parametrize("target_state", ["CLOSED", "MERGED", "closed"])
def test_closed_or_merged_target_is_released(local_claim, target_state):
    workspace, _, _ = local_claim
    decision = _decide(workspace, _StateForge(target_state))
    assert decision.action == "release"
    assert decision.reason == "closed_target"
    assert decision.receipt_reason == f"closed-target:{target_state.upper()}"


def test_open_target_is_not_released(local_claim):
    workspace, _, _ = local_claim
    decision = _decide(workspace, _StateForge("OPEN"))
    assert (decision.action, decision.reason) == ("skip", "target_open")


@pytest.mark.parametrize(
    ("target_state", "target_exists", "preview_action", "apply_action"),
    [
        ("CLOSED", False, "would_release", "released"),
        ("MERGED", False, "would_release", "released"),
        ("MERGED", True, "held", "held"),
    ],
)
def test_gc_cross_vm_claim(
    local_claim, target_state, target_exists, preview_action, apply_action
):
    workspace, active, worktree = local_claim
    target = worktree if target_exists else worktree / "missing-parent" / "worktree"
    _replace_active(
        workspace,
        repository_id="/previous-vm/repository/.git",
        worktree_path=str(target),
    )
    forge = _StateForge(target_state)
    state = load_run_state_readonly(workspace.run_state_path)
    preview = closed_target.preview_closed_target_items(state, workspace, forge)
    assert [item.action for item in preview] == [preview_action]
    with run_state_lock(workspace.lock_path):
        applied = closed_target.apply_closed_target_items(workspace, forge, 0)
    assert [item.action for item in applied] == [apply_action]
    persisted = load_run_state_readonly(workspace.run_state_path)
    if target_exists:
        assert "7" in persisted.active_worktrees
        assert target.is_dir()
    else:
        assert "7" not in persisted.active_worktrees
        assert claim_was_released(persisted, 7, active.claim.claim_id)
        assert not target.parent.exists()


def test_forge_failure_or_absence_holds(local_claim):
    workspace, _, _ = local_claim
    failed = _decide(workspace, _StateForge(RuntimeError("gh down")))
    assert failed.action == "hold" and failed.reason == "forge_error: gh down"
    assert _decide(workspace, None).reason == "forge_unavailable"


@pytest.mark.parametrize(
    "values",
    [
        {"completion_id": "c-1"},
        {"completion_stage": "publishing"},
        {"completion_handoff_ready": True},
        {"owner_kind": "dispatch"},
    ],
)
def test_completion_owned_or_dispatch_claims_are_not_candidates(local_claim, values):
    workspace, _, _ = local_claim
    _replace_active(workspace, **values)
    state = load_run_state_readonly(workspace.run_state_path)
    forge = _StateForge("MERGED")
    assert closed_target_candidates(state) == []
    assert _decide(workspace, forge).action == "skip"
    assert forge.calls == []


def test_pending_completion_reservation_is_not_a_candidate(local_claim, monkeypatch):
    workspace, _, _ = local_claim
    monkeypatch.setattr(
        closed_target, "completion_reservation_status", lambda *_: "pending"
    )
    state = load_run_state_readonly(workspace.run_state_path)
    assert closed_target_candidates(state) == []


def test_marker_of_another_generation_holds(local_claim):
    workspace, active, worktree = local_claim
    write_claim_marker(
        worktree,
        claim_id="other-generation",
        branch=active.core.branch,
        base_sha=active.claim.base_sha,
        branch_created=True,
    )
    decision = _decide(workspace, _StateForge("MERGED"))
    assert decision.action == "hold"
    assert decision.reason == "claim marker belongs to another generation"


def test_release_in_state_records_a_release_receipt(local_claim):
    workspace, active, _ = local_claim
    state = load_run_state_readonly(workspace.run_state_path)
    decision = _decide(workspace, _StateForge("MERGED"))
    release_in_state(state, decision, workspace.repository_identity)

    assert "7" not in state.active_worktrees
    (key, receipt), *_ = state.recovery_receipts.items()
    assert key == (
        f"{workspace.repository_identity}::7::{active.claim.claim_id}::release"
    )
    assert receipt.operation == "release"
    assert receipt.reason == "closed-target:MERGED"
    assert receipt.worktree_action == "retain"
    assert receipt.claim_id == active.claim.claim_id
    assert receipt.active.value.core.issue_number == 7
    assert claim_was_released(state, 7, active.claim.claim_id)


def test_dispatcher_release_persists_and_retains_the_worktree(local_claim):
    workspace, active, worktree = local_claim
    (worktree / "file").write_text("uncommitted work")
    config = _config(workspace, _StateForge("MERGED"))
    state = load_run_state_readonly(workspace.run_state_path)

    with run_state_lock(workspace.lock_path):
        events = release_closed_target_claims(state, config)

    assert [event.to_dict() for event in events] == [
        {
            "issue_number": 7,
            "claim_id": active.claim.claim_id,
            "action": "gc_released_interactive_closed_target",
            "target_state": "MERGED",
            "reason": "closed-target:MERGED",
        }
    ]
    assert "7" not in state.active_worktrees
    persisted = load_run_state_readonly(workspace.run_state_path)
    assert persisted.active_worktrees == {}
    assert claim_was_released(persisted, 7, active.claim.claim_id)
    assert (worktree / "file").read_text() == "uncommitted work"
    assert claim_marker_path(worktree).exists()


def test_gc_release_receipt_rejects_missing_claim_identity(local_claim):
    workspace, active, _ = local_claim
    malformed = replace(active, claim=replace(active.claim, claim_id=None))

    with pytest.raises(ValueError, match="claim_id"):
        _gc_release_receipt(malformed, encode_active_worktree(malformed), workspace)


def test_dispatcher_preview_only_reports(local_claim):
    workspace, _, _ = local_claim
    before = workspace.run_state_path.read_bytes()
    state = load_run_state_readonly(workspace.run_state_path)

    events = release_closed_target_claims(
        state, _config(workspace, _StateForge("CLOSED"), apply=False)
    )

    assert [event.action for event in events] == [
        "gc_would_release_interactive_closed_target"
    ]
    assert "7" in state.active_worktrees
    assert workspace.run_state_path.read_bytes() == before


def test_dispatcher_forge_failure_is_a_hold_event(local_claim):
    workspace, _, _ = local_claim
    before = workspace.run_state_path.read_bytes()
    state = load_run_state_readonly(workspace.run_state_path)

    events = release_closed_target_claims(
        state, _config(workspace, _StateForge(RuntimeError("rate limited")))
    )

    assert [event.to_dict()["action"] for event in events] == [
        "gc_release_held_interactive_closed_target"
    ]
    assert "7" in state.active_worktrees
    assert workspace.run_state_path.read_bytes() == before


def test_dispatcher_persistence_failure_keeps_the_claim(local_claim, monkeypatch):
    workspace, _, _ = local_claim
    state = load_run_state_readonly(workspace.run_state_path)

    def fail(*_: Any, **__: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(closed_target, "save_run_state", fail)
    events = release_closed_target_claims(
        state, _config(workspace, _StateForge("MERGED"))
    )

    assert events[0].to_dict()["reason"] == "persistence_failed: disk full"
    assert "7" in state.active_worktrees
    assert state.recovery_receipts == {}


def test_dispatcher_without_candidates_does_not_touch_forge(local_claim):
    workspace, _, _ = local_claim
    _replace_active(workspace, owner_kind="dispatch")
    forge = _StateForge("MERGED")
    state = load_run_state_readonly(workspace.run_state_path)
    assert release_closed_target_claims(state, _config(workspace, forge)) == []
    assert forge.calls == []


def test_recovery_receipt_matches_operator_release_shape(local_claim):
    """GC and ``orchestune recover`` write the same receipt fields."""
    from orchestune.recovery.contracts import RecoveryRequest
    from orchestune.recovery.service import recover_claim

    workspace, active, _ = local_claim
    state = load_run_state_readonly(workspace.run_state_path)
    release_in_state(
        state, _decide(workspace, _StateForge("CLOSED")), workspace.repository_identity
    )
    (gc_receipt,) = state.recovery_receipts.values()

    result = recover_claim(
        RecoveryRequest(7, to="queued", reason="operator", apply=True),
        cwd=workspace.repository_root,
    )
    assert result.action == "released"
    raw = json.loads(Path(workspace.run_state_path).read_text())
    (operator_receipt,) = raw["recovery_receipts"].values()
    gc_json = gc_receipt.to_dict()
    assert set(gc_json) == set(operator_receipt)
    assert gc_json["active"] == operator_receipt["active"]


def test_gc_phase_releases_merged_pr_claim_before_an_overlapping_launch(local_claim):
    """#1497 reproduction: GC runs before launch in the same Dispatcher cycle.

    ``tests/test_dispatch_cycle.py`` stubs workspace resolution, so this test runs
    the real GC phase and ``claim_task`` against a real Git repository instead.
    """
    import time

    from orchestune.claim.contracts import (
        ClaimFailureReason,
        ClaimRequest,
        OwnerKind,
    )
    from orchestune.claim.service import claim_task
    from orchestune.dispatch.phase.gc import run_gc_phase
    from tests.claim_helpers import MockForge, _make_issue

    workspace, active, worktree = local_claim
    _replace_active(workspace, declared_footprint=("orchestune/foo.py",))
    forge = MockForge({8: _make_issue(number=8)})
    forge.issue_states[7] = "MERGED"
    config = DispatcherConfig(
        parent_issue_number=100,
        run_state_path=workspace.run_state_path,
        worktree_root=workspace.worktree_root,
        events_log_path=workspace.repository_root / "events.jsonl",
        forge=forge,
        apply=True,
    )
    request = ClaimRequest(
        issue_number=8,
        owner_kind=OwnerKind.DISPATCH,
        state_path=workspace.run_state_path,
        worktree_root=workspace.worktree_root,
        dry_run=True,
    )

    blocked = claim_task(request, forge=forge, cwd=workspace.repository_root)
    assert blocked.failure is not None
    assert blocked.failure.reason == ClaimFailureReason.CLAIM_CONFLICT
    assert blocked.failure.conflicting_issue_number == 7

    with run_state_lock(workspace.lock_path):
        run_state = load_run_state_readonly(workspace.run_state_path)
        result = run_gc_phase(run_state, {}, config, [], [], now=time.time())

    assert [event.action for event in result.completion_events] == [
        "gc_released_interactive_closed_target"
    ]
    claimed = claim_task(request, forge=forge, cwd=workspace.repository_root)
    assert claimed.success, claimed.failure
    persisted = load_run_state_readonly(workspace.run_state_path)
    assert claim_was_released(persisted, 7, active.claim.claim_id)
    assert worktree.exists()


_OLDER_GENERATION = "claim-older-generation"


def _install_older_completion(
    state,
    active,
    *,
    stage,
    posting_evidence=None,
    label_evidence=None,
    with_receipt=True,
):
    """Record another claim generation's completion for the same Issue."""
    from orchestune.ledger.completion_records import (
        CompletionJournalRecord,
        CompletionReplayReceipt,
        CompletionReservation,
    )

    payload = {
        "schema_version": 1,
        "repository_id": active.claim.repository_id,
        "issue_number": active.core.issue_number,
        "generation_id": _OLDER_GENERATION,
        "completion_id": "completion-older-generation",
        "owner_token_digest": "c" * 64,
        "request_fingerprint": "d" * 64,
        "result": "blocked",
        "target_label": "status:done",
        "outcome_payload": {
            "result": "blocked",
            "issue": active.core.issue_number,
        },
        "stage": stage,
    }
    if posting_evidence is not None:
        payload["posting_evidence"] = posting_evidence
    if label_evidence is not None:
        payload["label_evidence"] = label_evidence
    record = CompletionJournalRecord.from_dict(payload)
    state.completion_journal[record.journal_key] = record
    state.completion_reservations[record.reservation_key] = (
        CompletionReservation.from_journal(record)
    )
    if stage == "handed_off" and with_receipt:
        state.completion_replay_receipts[record.receipt_key] = CompletionReplayReceipt(
            record
        )
    return record


def _install_handed_off_older_completion(state, active):
    return _install_older_completion(
        state,
        active,
        stage="handed_off",
        posting_evidence={
            "comment_id": "1",
            "comment_url": "https://example.test/1",
        },
        label_evidence={
            "status": "confirmed",
            "target_label": "status:done",
            "observed_labels": ["status:done"],
        },
    )


@pytest.mark.parametrize("target_state", ["CLOSED", "MERGED"])
def test_handed_off_older_generation_reservation_is_released(local_claim, target_state):
    """#1972: a handed_off reservation belongs to the older generation that
    completed; it must not strand a newer interactive claim on a closed
    target."""
    from orchestune.ledger.completion_reservations import (
        completion_reservation_status,
    )

    workspace, active, _ = local_claim
    _replace_active(workspace, claim_stage="reserved")
    state = load_run_state_readonly(workspace.run_state_path)
    current = state.active_worktrees["7"]
    record = _install_handed_off_older_completion(state, current)
    assert completion_reservation_status(state, 7) == "handed_off"
    assert [key for key, _ in closed_target_candidates(state)] == ["7"]

    config = _config(workspace, _StateForge(target_state))
    with run_state_lock(workspace.lock_path):
        events = release_closed_target_claims(state, config)

    assert [event.action for event in events] == [
        "gc_released_interactive_closed_target"
    ]
    assert "7" not in state.active_worktrees
    persisted = load_run_state_readonly(workspace.run_state_path)
    assert claim_was_released(persisted, 7, active.claim.claim_id)
    # The release leaves the older generation's completion records untouched.
    assert persisted.completion_journal[record.journal_key] == record
    assert (
        persisted.completion_reservations[record.reservation_key].generation_id
        == _OLDER_GENERATION
    )
    assert completion_reservation_status(persisted, 7) == "handed_off"


def test_pending_older_generation_reservation_is_not_a_candidate(local_claim):
    from orchestune.ledger.completion_reservations import (
        completion_reservation_status,
    )

    workspace, _, _ = local_claim
    state = load_run_state_readonly(workspace.run_state_path)
    _install_older_completion(state, state.active_worktrees["7"], stage="reserved")
    assert completion_reservation_status(state, 7) == "pending"
    assert closed_target_candidates(state) == []


def test_handed_off_without_replay_receipt_is_not_a_candidate(local_claim):
    """A handed_off record whose replay receipt is missing proves nothing:
    the reservation status is invalid and stays fail-closed."""
    from orchestune.ledger.completion_reservations import (
        completion_reservation_status,
    )

    workspace, _, _ = local_claim
    state = load_run_state_readonly(workspace.run_state_path)
    _install_older_completion(
        state,
        state.active_worktrees["7"],
        stage="handed_off",
        posting_evidence={
            "comment_id": "1",
            "comment_url": "https://example.test/1",
        },
        label_evidence={
            "status": "confirmed",
            "target_label": "status:done",
            "observed_labels": ["status:done"],
        },
        with_receipt=False,
    )
    assert completion_reservation_status(state, 7) == "invalid"
    assert closed_target_candidates(state) == []


def test_dispatcher_release_with_a_worktree_root_outside_the_repository(
    local_claim, tmp_path
):
    """Codex review: identity comes from the checkout, not worktree_root.parent."""
    workspace, active, _ = local_claim
    external_root = tmp_path / "elsewhere" / "worktrees"
    external_root.mkdir(parents=True)
    config = cast(
        DispatcherConfig,
        SimpleNamespace(
            worktree_root=external_root,
            run_state_path=workspace.run_state_path,
            resolved_forge=_StateForge("MERGED"),
            apply=True,
            window_seconds=3600.0,
        ),
    )
    state = load_run_state_readonly(workspace.run_state_path)

    with run_state_lock(workspace.lock_path):
        events = release_closed_target_claims(state, config)

    assert [event.action for event in events] == [
        "gc_released_interactive_closed_target"
    ]
    persisted = load_run_state_readonly(workspace.run_state_path)
    assert claim_was_released(persisted, 7, active.claim.claim_id)


class _DoneEvidenceForge(_StateForge):
    def __init__(
        self,
        state: str | Exception,
        *,
        labels: tuple[str, ...] = (),
        prs: list[Any] | None = None,
        comments: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(state)
        self.labels = labels
        self.prs = prs or []
        self.comments = comments or []

    def get_issue_labels(self, issue_number: int | str) -> tuple[str, ...]:
        return self.labels

    def list_prs(self, state: str = "all") -> list[Any]:
        return self.prs

    def list_all_issue_comments(self, issue_number: int | str) -> list[dict[str, Any]]:
        return self.comments


def test_open_done_with_open_pr_releases_and_retains_worktree(local_claim):
    from orchestune.models import PrRecord

    workspace, active, worktree = local_claim
    (worktree / "dirty.txt").write_text("keep me")
    forge = _DoneEvidenceForge("OPEN", labels=("status:done",))
    open_prs = [
        PrRecord(
            number=99,
            title="feat: done",
            head_ref=active.core.branch,
            base_ref="main",
            state="OPEN",
            changed_files=(),
        )
    ]
    config = _config(workspace, forge)
    state = load_run_state_readonly(workspace.run_state_path)

    with run_state_lock(workspace.lock_path):
        events = release_closed_target_claims(state, config, open_prs=open_prs)

    assert [event.to_dict() for event in events] == [
        {
            "issue_number": 7,
            "claim_id": active.claim.claim_id,
            "action": "gc_released_interactive_closed_target",
            "target_state": "DONE",
            "reason": "closed-target:DONE",
        }
    ]
    assert "7" not in state.active_worktrees
    persisted = load_run_state_readonly(workspace.run_state_path)
    assert claim_was_released(persisted, 7, active.claim.claim_id)
    assert (worktree / "dirty.txt").read_text() == "keep me"
    assert claim_marker_path(worktree).exists()


def test_open_done_with_outcome_comment_and_empty_prs_releases(local_claim):
    from orchestune.outcome_record import OutcomeRecord

    workspace, _, _ = local_claim
    forge = _DoneEvidenceForge(
        "OPEN",
        labels=("status:done",),
        prs=[],
        comments=[{"body": OutcomeRecord(result="done", issue=7).render()}],
    )
    decision = _decide(workspace, forge)
    assert decision.action == "release"
    assert decision.target_state == "DONE"
    assert decision.receipt_reason == "closed-target:DONE"


def test_open_done_without_pr_or_outcome_holds_fail_closed(local_claim):
    workspace, _, _ = local_claim
    forge = _DoneEvidenceForge("OPEN", labels=("status:done",), prs=[], comments=[])
    decision = _decide(workspace, forge)
    assert decision.action == "hold"
    assert decision.reason == "done_evidence_missing"


def test_open_in_progress_with_labels_is_skipped(local_claim):
    workspace, _, _ = local_claim
    forge = _DoneEvidenceForge("OPEN", labels=("status:in-progress",))
    decision = _decide(workspace, forge)
    assert (decision.action, decision.reason) == ("skip", "target_open")


def test_release_closed_target_claims_evaluates_cached_open_done_issue(local_claim):
    from orchestune.models import IssueRecord, PrRecord

    workspace, active, _ = local_claim
    forge = _DoneEvidenceForge("OPEN", labels=("status:done",))
    open_prs = [
        PrRecord(
            number=99,
            title="feat: done",
            head_ref=active.core.branch,
            base_ref="main",
            state="OPEN",
            changed_files=(),
        )
    ]
    cached_issues = {
        7: IssueRecord(
            number=7,
            title="open done issue",
            body="",
            state="OPEN",
            labels=("status:done",),
            created_at="2026-12-01T00:00:00Z",
        )
    }
    config = _config(workspace, forge)
    state = load_run_state_readonly(workspace.run_state_path)

    with run_state_lock(workspace.lock_path):
        events = release_closed_target_claims(
            state,
            config,
            open_prs=open_prs,
            issues_by_number=cached_issues,
        )

    assert [event.action for event in events] == [
        "gc_released_interactive_closed_target"
    ]


def test_open_done_ignores_stale_outcome_comment_before_claimed_at(local_claim):
    from orchestune.outcome_record import OutcomeRecord

    workspace, _, _ = local_claim
    _replace_active(workspace, claimed_at=1_787_270_400.0)
    forge = _DoneEvidenceForge(
        "OPEN",
        labels=("status:done",),
        prs=[],
        comments=[
            {
                "body": OutcomeRecord(result="done", issue=7).render(),
                "created_at": "2026-08-20T00:00:00Z",
            }
        ],
    )
    decision = _decide(workspace, forge)
    assert decision.action == "hold"
    assert decision.reason == "done_evidence_missing"


def test_open_done_ignores_outcome_comment_from_other_claim_id(local_claim):
    from orchestune.outcome_record import OutcomeRecord

    workspace, _, _ = local_claim
    forge = _DoneEvidenceForge(
        "OPEN",
        labels=("status:done",),
        prs=[],
        comments=[
            {
                "body": OutcomeRecord(
                    result="done", issue=7, claim_id="claim-other-generation"
                ).render(),
            }
        ],
    )
    decision = _decide(workspace, forge)
    assert decision.action == "hold"
    assert decision.reason == "done_evidence_missing"


def test_open_done_ignores_historical_merged_pr_before_claimed_at(local_claim):
    from orchestune.models import PrRecord

    workspace, active, _ = local_claim
    _replace_active(workspace, claimed_at=1_787_270_400.0)
    historical_pr = PrRecord(
        number=12,
        title="old merged PR",
        head_ref=active.core.branch,
        base_ref="main",
        state="MERGED",
        created_at="2026-08-19T00:00:00Z",
        merged_at="2026-08-20T00:00:00Z",
        changed_files=(),
    )
    forge = _DoneEvidenceForge(
        "OPEN",
        labels=("status:done",),
        prs=[historical_pr],
        comments=[],
    )
    decision = _decide(workspace, forge)
    assert decision.action == "hold"
    assert decision.reason == "done_evidence_missing"


def test_completed_stage_interactive_claim_is_candidate_and_released(local_claim):
    """#2358 (A1): an interactive claim with claim_stage='completed' is a GC candidate."""
    workspace, active, _ = local_claim
    _replace_active(workspace, claim_stage="completed")
    state = load_run_state_readonly(workspace.run_state_path)

    assert [key for key, _ in closed_target_candidates(state)] == ["7"]

    config = _config(workspace, _StateForge("MERGED"), apply=True)
    with run_state_lock(workspace.lock_path):
        events = release_closed_target_claims(state, config)

    assert [event.action for event in events] == [
        "gc_released_interactive_closed_target"
    ]
    assert "7" not in state.active_worktrees
    persisted = load_run_state_readonly(workspace.run_state_path)
    assert claim_was_released(persisted, 7, active.claim.claim_id)


def test_closed_target_candidates_filters_mixed_claims_and_sorts_by_key(local_claim):
    """#2358 (A2): closed_target_candidates returns only eligible entries with keys."""
    workspace, active, _ = local_claim
    state = load_run_state_readonly(workspace.run_state_path)
    base_claim = state.active_worktrees["7"]

    state.active_worktrees["1"] = replace_flat(
        base_claim,
        issue_number=1,
        branch="task-1",
        claim_id="claim-1",
        owner_kind="dispatch",
    )
    state.active_worktrees["2"] = replace_flat(
        base_claim,
        issue_number=2,
        branch="task-2",
        claim_id="claim-2",
        claim_stage="reserved",
    )
    state.active_worktrees["3"] = replace_flat(
        base_claim,
        issue_number=3,
        branch="task-3",
        claim_id="claim-3",
        completion_id="c-3",
    )
    state.active_worktrees["4"] = replace_flat(
        base_claim,
        issue_number=4,
        branch="task-4",
        claim_id="claim-4",
        completion_stage="publishing",
    )
    state.active_worktrees["5"] = replace_flat(
        base_claim,
        issue_number=5,
        branch="task-5",
        claim_id="claim-5",
        completion_handoff_ready=True,
    )
    claim_9 = replace_flat(
        base_claim,
        issue_number=9,
        branch="task-9",
        claim_id="claim-9",
    )
    state.active_worktrees["9"] = claim_9
    _install_older_completion(state, claim_9, stage="reserved")

    candidates = closed_target_candidates(state)
    assert [(key, item.core.issue_number) for key, item in candidates] == [
        ("2", 2),
        ("7", active.core.issue_number),
    ]


def test_dispatcher_apply_keeps_open_target_claim(local_claim):
    """#2358 (A4): release_closed_target_claims(apply=True) skips OPEN targets."""
    workspace, active, _ = local_claim
    before = workspace.run_state_path.read_bytes()
    state = load_run_state_readonly(workspace.run_state_path)

    with run_state_lock(workspace.lock_path):
        events = release_closed_target_claims(
            state, _config(workspace, _StateForge("OPEN"), apply=True)
        )

    assert events == []
    assert "7" in state.active_worktrees
    assert state.recovery_receipts == {}
    assert workspace.run_state_path.read_bytes() == before
    persisted = load_run_state_readonly(workspace.run_state_path)
    assert not claim_was_released(persisted, 7, active.claim.claim_id)
