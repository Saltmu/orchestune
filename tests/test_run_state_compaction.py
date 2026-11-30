"""Tests for orchestune.ledger.run_state_compaction."""

from __future__ import annotations

import gzip
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from orchestune.infra.process_utils import FileLock, run_state_lock
from orchestune.ledger.active_codec import encode_active_worktree
from orchestune.ledger.active_records import (
    ActiveWorktree,
    ActiveWorktreeCore,
    ClaimInfo,
)
from orchestune.ledger.completion_records import (
    CompletionJournalRecord,
    CompletionReplayReceipt,
    CompletionReservation,
    InvalidLedgerRecord,
    LabelEvidence,
    PostingEvidence,
    reservation_key_for,
)
from orchestune.ledger.recovery_receipts import (
    GcReleaseReceipt,
    OrphanedPrReceipt,
    RecoveryActiveSnapshot,
)
from orchestune.ledger.run_state import (
    CompletedWorktree,
    RunState,
    TaskReclaimRecord,
    load_run_state_readonly,
    save_run_state,
)
from orchestune.ledger.run_state_compaction import (
    RunStateCompactionLockError,
    RunStateCompactionResult,
    compact_run_state,
)
from orchestune.ownership_contracts import CompleteStage

_DIGEST_A = "a" * 64
_DIGEST_B = "b" * 64
_REPO_ID = "Saltmu/orchestune"


def _make_journal(
    issue_number: int,
    *,
    generation_id: str,
    completion_id: str,
    stage: CompleteStage,
) -> CompletionJournalRecord:
    posting_evidence: PostingEvidence | None = (
        {"comment_id": "100", "comment_url": f"https://example.test/{issue_number}"}
        if stage
        in {
            CompleteStage.OUTCOME_POSTED,
            CompleteStage.LABEL_CONFIRMED,
            CompleteStage.HANDED_OFF,
        }
        else None
    )
    label_evidence: LabelEvidence | None = (
        {
            "status": "confirmed",
            "observed_labels": ["status:done"],
            "target_label": "status:done",
        }
        if stage in {CompleteStage.LABEL_CONFIRMED, CompleteStage.HANDED_OFF}
        else None
    )
    return CompletionJournalRecord(
        repository_id=_REPO_ID,
        issue_number=issue_number,
        generation_id=generation_id,
        completion_id=completion_id,
        owner_token_digest=_DIGEST_A,
        request_fingerprint=_DIGEST_B,
        result="done",
        target_label="status:done",
        outcome_payload={"issue": issue_number, "result": "done"},
        stage=stage,
        posting_evidence=posting_evidence,
        label_evidence=label_evidence,
    )


def _make_reservation(journal: CompletionJournalRecord) -> CompletionReservation:
    return CompletionReservation(
        repository_id=journal.repository_id,
        issue_number=journal.issue_number,
        generation_id=journal.generation_id,
        completion_id=journal.completion_id,
        owner_token_digest=journal.owner_token_digest,
        request_fingerprint=journal.request_fingerprint,
        result=journal.result,
        target_label=journal.target_label,
        outcome_payload=journal.outcome_payload,
    )


def _make_replay_receipt(
    journal: CompletionJournalRecord,
) -> CompletionReplayReceipt:
    return CompletionReplayReceipt(record=journal)


def _make_active_worktree(issue_number: int, claim_id: str) -> ActiveWorktree:
    return ActiveWorktree(
        core=ActiveWorktreeCore(
            issue_number=issue_number,
            branch=f"claude/issue-{issue_number}",
            worktree_path=f"/tmp/wt-{issue_number}",
            declared_footprint=(),
        ),
        claim=ClaimInfo(claim_id=claim_id),
    )


def _make_snapshot(issue_number: int, claim_id: str) -> RecoveryActiveSnapshot:
    aw = _make_active_worktree(issue_number, claim_id)
    return RecoveryActiveSnapshot.from_json(encode_active_worktree(aw))


def _make_gc_receipt(
    issue_number: int,
    claim_id: str,
    recorded_at: str,
) -> GcReleaseReceipt:
    return GcReleaseReceipt(
        schema_version=1,
        repository_id=_REPO_ID,
        issue_number=issue_number,
        claim_id=claim_id,
        operation="gc-release",
        branch=f"claude/issue-{issue_number}",
        worktree_path=f"/tmp/wt-{issue_number}",
        worktree_action="removed",
        stop_confirmed=True,
        recorded_at=recorded_at,
        active=_make_snapshot(issue_number, claim_id),
        completion_id=None,
        completion_result=None,
        base_sha=None,
    )


def _write_state(path: Path, state: RunState, *, now: float) -> None:
    with run_state_lock(path.with_suffix(".lock"), timeout=1.0):
        save_run_state(
            state,
            path,
            now=now,
            launch_window_seconds=365 * 86400.0,
            completed_retention_seconds=365 * 86400.0,
        )


def test_preview_does_not_modify_run_state(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    old_ts = now - 20 * 86400.0
    state_path = tmp_path / "run_state.json"

    state = RunState(
        launch_history=[old_ts, now - 86400.0],
        usage_limit_cooldowns={"claude-cli": now - 10.0, "codex-cli": now + 600.0},
    )
    _write_state(state_path, state, now=now)
    before_bytes = state_path.read_bytes()

    result = compact_run_state(state_path, keep_days=14, apply=False, now=now)

    assert isinstance(result, RunStateCompactionResult)
    assert result.applied is False
    assert result.reason == "preview"
    assert result.archive_path is None
    assert result.removed_counts["launch_history"] == 1
    assert result.removed_counts["usage_limit_cooldowns"] == 1
    assert state_path.read_bytes() == before_bytes


def test_keep_days_zero_protects_active_pending_invalid_and_future_cooldowns(
    tmp_path: Path,
) -> None:
    now = 1_700_000_000.0
    state_path = tmp_path / "run_state.json"

    active_aw = _make_active_worktree(101, "claim-active-101")
    active_journal = _make_journal(
        101,
        generation_id="claim-active-101",
        completion_id="comp-101",
        stage=CompleteStage.HANDED_OFF,
    )
    reserved_journal = _make_journal(
        102,
        generation_id="claim-102",
        completion_id="comp-102",
        stage=CompleteStage.RESERVED,
    )
    posted_journal = _make_journal(
        103,
        generation_id="claim-103",
        completion_id="comp-103",
        stage=CompleteStage.OUTCOME_POSTED,
    )
    confirmed_journal = _make_journal(
        104,
        generation_id="claim-104",
        completion_id="comp-104",
        stage=CompleteStage.LABEL_CONFIRMED,
    )
    invalid_journal = InvalidLedgerRecord(
        "completion_journal", "bad", {"schema_version": 1, "issue_number": 105}
    )
    invalid_res = InvalidLedgerRecord(
        "completion_reservations", "bad", {"schema_version": 1, "issue_number": 105}
    )
    invalid_receipt = InvalidLedgerRecord(
        "completion_replay_receipts", "bad", {"schema_version": 1, "issue_number": 105}
    )
    invalid_recovery = InvalidLedgerRecord(
        "recovery_receipts", "bad", {"schema_version": 1, "issue_number": 105}
    )
    orphan_receipt = OrphanedPrReceipt(
        schema_version=1,
        repository_id=_REPO_ID,
        issue_number=106,
        claim_id="claim-106",
        operation="orphaned-pr",
        pr_number=555,
        head_sha="deadbeef",
        active=_make_snapshot(106, "claim-106"),
    )

    state = RunState(
        active_worktrees={"101": active_aw},
        pending_lock_release_notices=[101, 102],
        last_reconciled_at=now - 100.0,
        usage_limit_cooldowns={"claude-cli": now + 300.0},
        completion_journal={
            active_journal.journal_key: active_journal,
            reserved_journal.journal_key: reserved_journal,
            posted_journal.journal_key: posted_journal,
            confirmed_journal.journal_key: confirmed_journal,
            "bad-j": invalid_journal,
        },
        completion_reservations={
            reservation_key_for(_REPO_ID, 101): _make_reservation(active_journal),
            reservation_key_for(_REPO_ID, 102): _make_reservation(reserved_journal),
            reservation_key_for(_REPO_ID, 103): _make_reservation(posted_journal),
            reservation_key_for(_REPO_ID, 104): _make_reservation(confirmed_journal),
            "bad-r": invalid_res,
        },
        completion_replay_receipts={
            active_journal.receipt_key: _make_replay_receipt(active_journal),
            "bad-rr": invalid_receipt,
        },
        recovery_receipts={
            "bad-rec": invalid_recovery,
            "orphan-106": orphan_receipt,
        },
    )
    _write_state(state_path, state, now=now)

    result = compact_run_state(
        state_path,
        keep_days=0,
        apply=True,
        closed_issue_numbers=[101, 102, 103, 104, 105, 106],
        now=now,
    )

    assert result.applied is False
    assert result.reason == "no-op"
    assert sum(result.removed_counts.values()) == 0

    after = load_run_state_readonly(state_path)
    assert "101" in after.active_worktrees
    assert after.pending_lock_release_notices == [101, 102]
    assert after.last_reconciled_at == now - 100.0
    assert after.usage_limit_cooldowns == {"claude-cli": now + 300.0}
    assert len(after.completion_journal) == 5
    assert len(after.completion_reservations) == 5
    assert len(after.completion_replay_receipts) == 2
    assert len(after.recovery_receipts) == 2


def test_apply_archives_and_compacts_handed_off_history(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    old_ts = now - 20 * 86400.0
    old_iso = datetime.fromtimestamp(old_ts, tz=UTC).isoformat()
    recent_iso = datetime.fromtimestamp(now - 2 * 86400.0, tz=UTC).isoformat()
    state_path = tmp_path / "run_state.json"

    handed_off_journal = _make_journal(
        201,
        generation_id="claim-201-old",
        completion_id="comp-201",
        stage=CompleteStage.HANDED_OFF,
    )
    old_cw = CompletedWorktree(
        issue_number=201,
        subtask_id="sub-201",
        branch="claude/issue-201",
        started_at=old_ts - 100.0,
        completed_at=old_ts,
    )
    recent_cw = CompletedWorktree(
        issue_number=202,
        subtask_id="sub-202",
        branch="claude/issue-202",
        started_at=now - 2 * 86400.0 - 100.0,
        completed_at=now - 2 * 86400.0,
    )
    old_rec = _make_gc_receipt(201, "claim-201-old", old_iso)
    recent_rec = _make_gc_receipt(202, "claim-202", recent_iso)

    state = RunState(
        launch_history=[old_ts, now - 86400.0],
        completed_worktrees=[old_cw, recent_cw],
        usage_limit_cooldowns={"claude-cli": now - 1.0, "codex-cli": now + 100.0},
        completion_journal={handed_off_journal.journal_key: handed_off_journal},
        completion_reservations={
            reservation_key_for(_REPO_ID, 201): _make_reservation(handed_off_journal)
        },
        completion_replay_receipts={
            handed_off_journal.receipt_key: _make_replay_receipt(handed_off_journal)
        },
        recovery_receipts={"gc-201": old_rec, "gc-202": recent_rec},
    )
    _write_state(state_path, state, now=now)

    result = compact_run_state(state_path, keep_days=14, apply=True, now=now)

    assert result.applied is True
    assert result.reason == "compacted"
    assert result.archive_path is not None
    assert result.archive_path.exists()
    assert result.archive_path.name.startswith("run_state-")
    assert result.archive_path.name.endswith(".json.gz")
    assert result.removed_counts == {
        "launch_history": 1,
        "completed_worktrees": 1,
        "usage_limit_cooldowns": 1,
        "completion_journal": 1,
        "completion_reservations": 1,
        "completion_replay_receipts": 1,
        "recovery_receipts": 1,
    }

    with gzip.open(result.archive_path, "rt", encoding="utf-8") as fh:
        archived = json.load(fh)
    assert archived["launch_history"] == [old_ts]
    assert len(archived["completed_worktrees"]) == 1
    assert handed_off_journal.journal_key in archived["completion_journal"]
    assert reservation_key_for(_REPO_ID, 201) in archived["completion_reservations"]
    assert handed_off_journal.receipt_key in archived["completion_replay_receipts"]
    assert "gc-201" in archived["recovery_receipts"]
    assert archived["usage_limit_cooldowns"] == {"claude-cli": now - 1.0}

    after = load_run_state_readonly(state_path)
    assert after.launch_history == [now - 86400.0]
    assert [cw.issue_number for cw in after.completed_worktrees] == [202]
    assert after.usage_limit_cooldowns == {"codex-cli": now + 100.0}
    assert after.completion_journal == {}
    assert after.completion_reservations == {}
    assert after.completion_replay_receipts == {}
    assert list(after.recovery_receipts.keys()) == ["gc-202"]


def test_closed_issue_numbers_and_fail_closed_without_timestamp(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    state_path = tmp_path / "run_state.json"

    j_301 = _make_journal(
        301,
        generation_id="claim-301",
        completion_id="comp-301",
        stage=CompleteStage.HANDED_OFF,
    )
    j_302 = _make_journal(
        302,
        generation_id="claim-302",
        completion_id="comp-302",
        stage=CompleteStage.HANDED_OFF,
    )

    state = RunState(
        completion_journal={j_301.journal_key: j_301, j_302.journal_key: j_302},
        completion_reservations={
            reservation_key_for(_REPO_ID, 301): _make_reservation(j_301),
            reservation_key_for(_REPO_ID, 302): _make_reservation(j_302),
        },
        completion_replay_receipts={
            j_301.receipt_key: _make_replay_receipt(j_301),
            j_302.receipt_key: _make_replay_receipt(j_302),
        },
    )
    _write_state(state_path, state, now=now)

    # Without closed_issue_numbers and keep_days > 0, both are fail-closed protected.
    preview = compact_run_state(state_path, keep_days=14, apply=False, now=now)
    assert preview.reason == "no-op"

    # With closed_issue_numbers=[301], only 301 is removed; 302 stays protected.
    applied = compact_run_state(
        state_path,
        keep_days=14,
        apply=True,
        closed_issue_numbers=[301],
        now=now,
    )
    assert applied.applied is True
    assert applied.removed_counts == {
        "completion_journal": 1,
        "completion_reservations": 1,
        "completion_replay_receipts": 1,
    }
    after = load_run_state_readonly(state_path)
    assert list(after.completion_journal.keys()) == [j_302.journal_key]
    assert list(after.completion_reservations.keys()) == [
        reservation_key_for(_REPO_ID, 302)
    ]
    assert list(after.completion_replay_receipts.keys()) == [j_302.receipt_key]


def test_task_reclaim_counts_cursor_clamped_and_pending_protected(
    tmp_path: Path,
) -> None:
    now = 1_700_000_000.0
    old_ts = now - 20 * 86400.0
    state_path = tmp_path / "run_state.json"

    state = RunState(
        task_reclaim_counts={
            401: TaskReclaimRecord(count=2, last_reclaimed_at=old_ts, pending=False),
            402: TaskReclaimRecord(count=1, last_reclaimed_at=old_ts, pending=True),
            403: TaskReclaimRecord(count=3, last_reclaimed_at=old_ts, pending=False),
            404: TaskReclaimRecord(count=1, last_reclaimed_at=0.0, pending=False),
        },
        task_reclaim_lookup_cursor=3,
    )
    _write_state(state_path, state, now=now)

    # 403 has old last_reclaimed_at but is NOT closed, so it must stay protected.
    # 401 and 402 are closed, but 402 has pending=True, so only 401 is removed.
    result = compact_run_state(
        state_path,
        keep_days=14,
        apply=True,
        closed_issue_numbers=[401, 402],
        now=now,
    )

    assert result.applied is True
    assert result.removed_counts == {"task_reclaim_counts": 1}

    after = load_run_state_readonly(state_path)
    assert set(after.task_reclaim_counts.keys()) == {402, 403, 404}
    assert after.task_reclaim_lookup_cursor == 2


def test_retained_worktree_release_receipt_preserved_for_open_issues(
    tmp_path: Path,
) -> None:
    now = 1_700_000_000.0
    old_iso = datetime.fromtimestamp(now - 20 * 86400.0, tz=UTC).isoformat()
    state_path = tmp_path / "run_state.json"

    retained_open = GcReleaseReceipt(
        schema_version=1,
        repository_id=_REPO_ID,
        issue_number=501,
        claim_id="claim-501",
        operation="gc-release",
        branch="claude/issue-501",
        worktree_path="/tmp/wt-501",
        worktree_action="retain",
        stop_confirmed=True,
        recorded_at=old_iso,
        active=_make_snapshot(501, "claim-501"),
        completion_id=None,
        completion_result=None,
        base_sha=None,
    )
    retained_closed = GcReleaseReceipt(
        schema_version=1,
        repository_id=_REPO_ID,
        issue_number=502,
        claim_id="claim-502",
        operation="gc-release",
        branch="claude/issue-502",
        worktree_path="/tmp/wt-502",
        worktree_action="retain",
        stop_confirmed=True,
        recorded_at=old_iso,
        active=_make_snapshot(502, "claim-502"),
        completion_id=None,
        completion_result=None,
        base_sha=None,
    )

    state = RunState(
        recovery_receipts={
            "retain-open": retained_open,
            "retain-closed": retained_closed,
        }
    )
    _write_state(state_path, state, now=now)

    result = compact_run_state(
        state_path,
        keep_days=14,
        apply=True,
        closed_issue_numbers=[502],
        now=now,
    )
    assert result.applied is True
    assert result.removed_counts == {"recovery_receipts": 1}

    after = load_run_state_readonly(state_path)
    assert list(after.recovery_receipts.keys()) == ["retain-open"]


def test_archive_filename_collision_preserves_both_archives(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    old_ts = now - 20 * 86400.0
    recent_ts = now - 2 * 86400.0
    state_path = tmp_path / "run_state.json"

    state = RunState(launch_history=[old_ts, recent_ts])
    _write_state(state_path, state, now=now)

    first = compact_run_state(state_path, keep_days=14, apply=True, now=now)
    second = compact_run_state(state_path, keep_days=0, apply=True, now=now)

    assert first.archive_path is not None and first.archive_path.exists()
    assert second.archive_path is not None and second.archive_path.exists()
    assert first.archive_path != second.archive_path

    with gzip.open(first.archive_path, "rt", encoding="utf-8") as fh1:
        assert json.load(fh1)["launch_history"] == [old_ts]
    with gzip.open(second.archive_path, "rt", encoding="utf-8") as fh2:
        assert json.load(fh2)["launch_history"] == [recent_ts]


def test_lock_contention_raises_run_state_compaction_lock_error(
    tmp_path: Path,
) -> None:
    now = 1_700_000_000.0
    state_path = tmp_path / "run_state.json"
    _write_state(state_path, RunState(), now=now)

    with FileLock(state_path.with_suffix(".dispatch-loop.lock")):
        with pytest.raises(RunStateCompactionLockError):
            compact_run_state(state_path, apply=False, now=now)

    with FileLock(state_path.with_suffix(".lock")):
        with pytest.raises(RunStateCompactionLockError):
            compact_run_state(state_path, apply=False, now=now)


def test_open_prs_protects_latest_completed_worktree(tmp_path: Path) -> None:
    from dataclasses import dataclass

    @dataclass
    class _OpenPr:
        closes_issue_numbers: tuple[int, ...]
        head_ref: str

    now = 1_700_000_000.0
    older_ts = now - 30 * 86400.0
    latest_ts = now - 20 * 86400.0
    state_path = tmp_path / "run_state.json"

    older_cw = CompletedWorktree(
        issue_number=601,
        subtask_id="sub-601",
        branch="claude/issue-601",
        started_at=older_ts - 10.0,
        completed_at=older_ts,
    )
    latest_cw = CompletedWorktree(
        issue_number=601,
        subtask_id="sub-601",
        branch="claude/issue-601",
        started_at=latest_ts - 10.0,
        completed_at=latest_ts,
    )
    unprotected_cw = CompletedWorktree(
        issue_number=602,
        subtask_id="sub-602",
        branch="claude/issue-602",
        started_at=older_ts - 10.0,
        completed_at=older_ts,
    )
    state = RunState(completed_worktrees=[older_cw, latest_cw, unprotected_cw])
    _write_state(state_path, state, now=now)

    result = compact_run_state(
        state_path,
        keep_days=14,
        apply=True,
        open_prs=[_OpenPr(closes_issue_numbers=(601,), head_ref="claude/issue-601")],
        now=now,
    )
    assert result.applied is True
    assert result.removed_counts == {"completed_worktrees": 2}

    after = load_run_state_readonly(state_path)
    assert len(after.completed_worktrees) == 1
    assert after.completed_worktrees[0].issue_number == 601
    assert after.completed_worktrees[0].completed_at == latest_ts


def test_pending_downstream_policy_protects_handed_off_records(
    tmp_path: Path,
) -> None:
    from orchestune.ownership_contracts import DownstreamPolicyRecord

    now = 1_700_000_000.0
    state_path = tmp_path / "run_state.json"

    pending_policy = DownstreamPolicyRecord(
        repository_id=_REPO_ID,
        issue_number=701,
        generation_id="claim-701",
        completion_id="comp-701",
        policy_kind="not-needed-review",
        status="pending",
    )
    base_journal = _make_journal(
        701,
        generation_id="claim-701",
        completion_id="comp-701",
        stage=CompleteStage.HANDED_OFF,
    )
    journal_with_policy = CompletionJournalRecord(
        repository_id=base_journal.repository_id,
        issue_number=base_journal.issue_number,
        generation_id=base_journal.generation_id,
        completion_id=base_journal.completion_id,
        owner_token_digest=base_journal.owner_token_digest,
        request_fingerprint=base_journal.request_fingerprint,
        result=base_journal.result,
        target_label=base_journal.target_label,
        outcome_payload=base_journal.outcome_payload,
        stage=CompleteStage.HANDED_OFF,
        posting_evidence=base_journal.posting_evidence,
        label_evidence=base_journal.label_evidence,
        downstream_policy_records=(pending_policy,),
    )
    state = RunState(
        completion_journal={journal_with_policy.journal_key: journal_with_policy},
        completion_reservations={
            reservation_key_for(_REPO_ID, 701): _make_reservation(journal_with_policy)
        },
        completion_replay_receipts={
            journal_with_policy.receipt_key: _make_replay_receipt(journal_with_policy)
        },
    )
    _write_state(state_path, state, now=now)

    result = compact_run_state(
        state_path,
        keep_days=0,
        apply=True,
        closed_issue_numbers=[701],
        now=now,
    )
    assert result.applied is False
    assert result.reason == "no-op"

    after = load_run_state_readonly(state_path)
    assert len(after.completion_journal) == 1
    assert len(after.completion_reservations) == 1
    assert len(after.completion_replay_receipts) == 1


def test_negative_keep_days_and_missing_run_state(tmp_path: Path) -> None:
    state_path = tmp_path / "missing_run_state.json"

    with pytest.raises(ValueError):
        compact_run_state(state_path, keep_days=-1)

    result = compact_run_state(state_path, keep_days=14, apply=False)
    assert result.applied is False
    assert result.reason == "run_state not found"
    assert result.removed_counts == {}
