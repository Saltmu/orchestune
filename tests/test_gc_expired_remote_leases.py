"""Tests for expired remote lease Fail-Closed requeue and PR-activity window."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from orchestune.claim.lease_contracts import (
    LeaseOperationResult,
    LeaseOpStatus,
    RemoteLeaseEntry,
    RemoteLeaseRecord,
    lease_ref_for_issue,
)
from orchestune.claim.workspace import ClaimWorkspace
from orchestune.dispatch import gc_service as gc_service_mod
from orchestune.dispatch.phase import gc as gc_phase_mod
from orchestune.labels import StatusLabel
from orchestune.ledger.status_labels import TERMINAL_ESCALATION_LABELS
from orchestune.models import IssueRecord, PrRecord


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _make_entry(
    issue_number: int,
    *,
    now_dt: datetime,
    lease_duration_seconds: int = 3600,
    expired_by_seconds: int = 120,
    claim_id: str = "claim-test-1",
    worker_id: str = "worker-ephemeral-1",
) -> RemoteLeaseEntry:
    expires_dt = now_dt - timedelta(seconds=expired_by_seconds)
    acquired_dt = expires_dt - timedelta(seconds=lease_duration_seconds)
    record = RemoteLeaseRecord(
        schema_version=1,
        issue_number=issue_number,
        parent_issue_number=2088,
        owner_kind="interactive",
        claim_id=claim_id,
        worker_id=worker_id,
        footprint=("a.py",),
        shared_contract=None,
        acquired_at=_iso(acquired_dt),
        expires_at=_iso(expires_dt),
    )
    return RemoteLeaseEntry(
        ref=lease_ref_for_issue(issue_number),
        commit_sha="a" * 40,
        record=record,
    )


class _RecordingForge:
    def __init__(
        self,
        issues: dict[int, IssueRecord],
        open_prs: tuple[PrRecord, ...] = (),
    ) -> None:
        self.issues = dict(issues)
        self.open_prs = list(open_prs)
        self.label_ops: list[tuple[str, int, str]] = []
        self.comments: list[tuple[int, str]] = []

    def get_issue(self, issue_number: int) -> IssueRecord | None:
        return self.issues.get(issue_number)

    def list_open_prs(self) -> list[PrRecord]:
        return list(self.open_prs)

    def add_label(self, issue_number: int | str, label: str) -> None:
        num = int(issue_number)
        self.label_ops.append(("add", num, label))
        issue = self.issues[num]
        if label not in issue.labels:
            self.issues[num] = IssueRecord(
                number=issue.number,
                title=issue.title,
                body=issue.body,
                state=issue.state,
                labels=(*issue.labels, label),
                created_at=issue.created_at,
            )

    def remove_label(self, issue_number: int | str, label: str) -> None:
        num = int(issue_number)
        self.label_ops.append(("remove", num, label))
        issue = self.issues[num]
        self.issues[num] = IssueRecord(
            number=issue.number,
            title=issue.title,
            body=issue.body,
            state=issue.state,
            labels=tuple(item for item in issue.labels if item != label),
            created_at=issue.created_at,
        )

    def add_comment(self, issue_number: int | str, body: str) -> None:
        self.comments.append((int(issue_number), body))


def test_expired_lease_without_open_pr_requeues_to_queued_with_audit_comment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    now_dt = datetime(2026, 12, 12, 3, 0, 0, tzinfo=UTC)
    entry = _make_entry(
        701,
        now_dt=now_dt,
        claim_id="claim-ephemeral-701",
        worker_id="web-ai-vm-701",
    )
    issue = IssueRecord(
        number=701,
        title="Task 701",
        body="",
        state="OPEN",
        labels=(StatusLabel.IN_PROGRESS.value, "priority:high"),
        created_at=_iso(now_dt - timedelta(hours=3)),
    )
    forge = _RecordingForge({701: issue})

    monkeypatch.setattr(gc_phase_mod, "has_origin_remote", lambda _r: True)
    monkeypatch.setattr(gc_phase_mod, "list_remote_leases", lambda _r: (entry,))
    monkeypatch.setattr(
        gc_phase_mod,
        "release_remote_lease",
        lambda _r, *, issue_number, **_kw: LeaseOperationResult(
            status=LeaseOpStatus.RELEASED, ref=lease_ref_for_issue(issue_number)
        ),
    )

    results = gc_phase_mod.collect_expired_remote_leases(
        tmp_path, forge, (), apply=True, now=now_dt.timestamp()
    )

    assert len(results) == 1
    assert results[0]["issue_number"] == 701
    assert results[0]["action"] == "released"
    assert results[0]["requeue_action"] == "requeued"
    assert StatusLabel.QUEUED.value in forge.issues[701].labels
    assert StatusLabel.IN_PROGRESS.value not in forge.issues[701].labels
    assert forge.label_ops == [
        ("add", 701, StatusLabel.QUEUED.value),
        ("remove", 701, StatusLabel.IN_PROGRESS.value),
    ]
    assert len(forge.comments) == 1
    comment_issue, comment_body = forge.comments[0]
    assert comment_issue == 701
    assert "claim-ephemeral-701" in comment_body
    assert "web-ai-vm-701" in comment_body
    assert entry.record is not None
    assert entry.record.expires_at in comment_body


@pytest.mark.parametrize("hold", TERMINAL_ESCALATION_LABELS)
@pytest.mark.parametrize("pending_recovery", [False, True])
def test_expired_lease_preserves_terminal_escalation_hold(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    hold: StatusLabel,
    pending_recovery: bool,
) -> None:
    now_dt = datetime(2026, 12, 12, 3, 0, 0, tzinfo=UTC)
    entry = _make_entry(701, now_dt=now_dt)
    issue = IssueRecord(
        number=701,
        title="Task 701",
        body="",
        state="OPEN",
        labels=(StatusLabel.IN_PROGRESS.value, hold.value),
        created_at=_iso(now_dt - timedelta(hours=3)),
    )
    forge = _RecordingForge({701: issue})
    leases = [] if pending_recovery else [entry]
    if pending_recovery:
        gc_phase_mod._record_pending_lease_recovery(tmp_path, entry)

    monkeypatch.setattr(gc_phase_mod, "has_origin_remote", lambda _r: True)
    monkeypatch.setattr(gc_phase_mod, "list_remote_leases", lambda _r: tuple(leases))

    def release(_r: Path, *, issue_number: int, **_kw: Any) -> LeaseOperationResult:
        leases.clear()
        return LeaseOperationResult(
            status=LeaseOpStatus.RELEASED, ref=lease_ref_for_issue(issue_number)
        )

    monkeypatch.setattr(gc_phase_mod, "release_remote_lease", release)

    results = gc_phase_mod.collect_expired_remote_leases(
        tmp_path, forge, (), apply=True, now=now_dt.timestamp()
    )

    assert [result["action"] for result in results] == [
        "recovered_pending" if pending_recovery else "released"
    ]
    assert forge.issues[701].labels == issue.labels
    assert forge.label_ops == []
    assert forge.comments == []
    assert not gc_phase_mod.has_pending_lease_recoveries(tmp_path)


def test_expired_lease_with_inactive_open_pr_escalates_to_blocked_human_review(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    now_dt = datetime(2026, 12, 12, 3, 0, 0, tzinfo=UTC)
    entry = _make_entry(702, now_dt=now_dt, lease_duration_seconds=3600)
    issue = IssueRecord(
        number=702,
        title="Task 702",
        body="",
        state="OPEN",
        labels=(StatusLabel.IN_PROGRESS.value,),
        created_at=_iso(now_dt - timedelta(hours=5)),
    )
    stale_pr = PrRecord(
        number=2702,
        head_ref="task/issue-702-x",
        changed_files=(),
        created_at=_iso(now_dt - timedelta(hours=5)),
        closes_issue_numbers=(702,),
        base_ref="parent/issue-2088",
        state="OPEN",
        title="WIP PR 702",
    )
    forge = _RecordingForge({702: issue}, open_prs=(stale_pr,))

    monkeypatch.setattr(gc_phase_mod, "has_origin_remote", lambda _r: True)
    monkeypatch.setattr(gc_phase_mod, "list_remote_leases", lambda _r: (entry,))
    monkeypatch.setattr(
        gc_phase_mod,
        "release_remote_lease",
        lambda _r, *, issue_number, **_kw: LeaseOperationResult(
            status=LeaseOpStatus.RELEASED, ref=lease_ref_for_issue(issue_number)
        ),
    )

    results = gc_phase_mod.collect_expired_remote_leases(
        tmp_path, forge, (stale_pr,), apply=True, now=now_dt.timestamp()
    )

    assert len(results) == 1
    assert results[0]["issue_number"] == 702
    assert results[0]["action"] == "released"
    assert results[0]["requeue_action"] == "blocked_human_review"
    assert StatusLabel.BLOCKED_HUMAN_REVIEW.value in forge.issues[702].labels
    assert StatusLabel.IN_PROGRESS.value not in forge.issues[702].labels
    assert len(forge.comments) == 1
    assert "--adopt-pr 2702" in forge.comments[0][1]


@pytest.mark.parametrize(
    "status",
    [LeaseOpStatus.CONFLICT, LeaseOpStatus.OWNER_MISMATCH],
)
def test_cas_conflict_or_owner_mismatch_leaves_labels_and_comments_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: LeaseOpStatus
) -> None:
    now_dt = datetime(2026, 12, 12, 3, 0, 0, tzinfo=UTC)
    entry = _make_entry(703, now_dt=now_dt)
    issue = IssueRecord(
        number=703,
        title="Task 703",
        body="",
        state="OPEN",
        labels=(StatusLabel.IN_PROGRESS.value,),
        created_at=_iso(now_dt - timedelta(hours=3)),
    )
    forge = _RecordingForge({703: issue})

    monkeypatch.setattr(gc_phase_mod, "has_origin_remote", lambda _r: True)
    monkeypatch.setattr(gc_phase_mod, "list_remote_leases", lambda _r: (entry,))
    monkeypatch.setattr(
        gc_phase_mod,
        "release_remote_lease",
        lambda _r, *, issue_number, **_kw: LeaseOperationResult(
            status=status,
            ref=lease_ref_for_issue(issue_number),
            detail=f"cas {status.value}",
        ),
    )

    results = gc_phase_mod.collect_expired_remote_leases(
        tmp_path, forge, (), apply=True, now=now_dt.timestamp()
    )

    assert len(results) == 1
    assert results[0]["issue_number"] == 703
    assert results[0]["action"] != "released"
    assert forge.issues[703].labels == (StatusLabel.IN_PROGRESS.value,)
    assert forge.label_ops == []
    assert forge.comments == []


def test_preview_mode_does_not_mutate_lease_labels_or_comments(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    now_dt = datetime(2026, 12, 12, 3, 0, 0, tzinfo=UTC)
    entry = _make_entry(704, now_dt=now_dt)
    issue = IssueRecord(
        number=704,
        title="Task 704",
        body="",
        state="OPEN",
        labels=(StatusLabel.IN_PROGRESS.value,),
        created_at=_iso(now_dt - timedelta(hours=3)),
    )
    forge = _RecordingForge({704: issue})
    release_calls: list[int] = []

    monkeypatch.setattr(gc_phase_mod, "has_origin_remote", lambda _r: True)
    monkeypatch.setattr(gc_phase_mod, "list_remote_leases", lambda _r: (entry,))

    def _fail_if_called(
        _r: Any, *, issue_number: int, **_kw: Any
    ) -> LeaseOperationResult:
        release_calls.append(issue_number)
        return LeaseOperationResult(
            status=LeaseOpStatus.RELEASED, ref=lease_ref_for_issue(issue_number)
        )

    monkeypatch.setattr(gc_phase_mod, "release_remote_lease", _fail_if_called)

    results = gc_phase_mod.collect_expired_remote_leases(
        tmp_path, forge, (), apply=False, now=now_dt.timestamp()
    )

    assert len(results) == 1
    assert results[0]["action"] == "preview_release"
    assert release_calls == []
    assert forge.issues[704].labels == (StatusLabel.IN_PROGRESS.value,)
    assert forge.label_ops == []
    assert forge.comments == []


def test_short_lease_duration_governs_pr_inactivity_window(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    now_dt = datetime(2026, 12, 12, 3, 0, 0, tzinfo=UTC)
    # Lease duration is 3600s, while default ttl_seconds=14400s.
    # PR created 4000s ago is older than 3600s -> inactive -> reclaimable.
    entry_stale = _make_entry(705, now_dt=now_dt, lease_duration_seconds=3600)
    # PR created 1800s ago is within 3600s -> active -> NOT reclaimable.
    entry_active = _make_entry(706, now_dt=now_dt, lease_duration_seconds=3600)

    issues = {
        705: IssueRecord(
            number=705,
            title="Task 705",
            body="",
            state="OPEN",
            labels=(StatusLabel.IN_PROGRESS.value,),
            created_at=_iso(now_dt - timedelta(seconds=5000)),
        ),
        706: IssueRecord(
            number=706,
            title="Task 706",
            body="",
            state="OPEN",
            labels=(StatusLabel.IN_PROGRESS.value,),
            created_at=_iso(now_dt - timedelta(seconds=5000)),
        ),
    }
    prs = (
        PrRecord(
            number=2705,
            head_ref="task/issue-705",
            changed_files=(),
            created_at=_iso(now_dt - timedelta(seconds=4000)),
            closes_issue_numbers=(705,),
            base_ref="parent/issue-2088",
            state="OPEN",
            title="PR 705",
        ),
        PrRecord(
            number=2706,
            head_ref="task/issue-706",
            changed_files=(),
            created_at=_iso(now_dt - timedelta(seconds=1800)),
            closes_issue_numbers=(706,),
            base_ref="parent/issue-2088",
            state="OPEN",
            title="PR 706",
        ),
    )
    forge = _RecordingForge(issues, open_prs=prs)

    monkeypatch.setattr(gc_phase_mod, "has_origin_remote", lambda _r: True)
    monkeypatch.setattr(
        gc_phase_mod, "list_remote_leases", lambda _r: (entry_stale, entry_active)
    )
    monkeypatch.setattr(
        gc_phase_mod,
        "release_remote_lease",
        lambda _r, *, issue_number, **_kw: LeaseOperationResult(
            status=LeaseOpStatus.RELEASED, ref=lease_ref_for_issue(issue_number)
        ),
    )

    results = gc_phase_mod.collect_expired_remote_leases(
        tmp_path, forge, prs, apply=True, ttl_seconds=14400, now=now_dt.timestamp()
    )

    assert [r["issue_number"] for r in results] == [705]
    assert results[0]["requeue_action"] == "blocked_human_review"
    assert StatusLabel.BLOCKED_HUMAN_REVIEW.value in forge.issues[705].labels
    assert forge.issues[706].labels == (StatusLabel.IN_PROGRESS.value,)


def test_gc_service_remote_lease_items_reflects_requeue_action(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ws = ClaimWorkspace(
        repository_root=tmp_path,
        run_state_path=tmp_path / "run_state.json",
        lock_path=tmp_path / "run_state.lock",
        worktree_root=tmp_path / "worktrees",
        common_dir=tmp_path / ".git",
        repository_identity="Saltmu/orchestune",
    )
    entry = _make_entry(707, now_dt=datetime(2026, 12, 12, 3, 0, 0, tzinfo=UTC))
    forge = _RecordingForge(
        {
            707: IssueRecord(
                number=707,
                title="Task 707",
                body="",
                state="OPEN",
                labels=(StatusLabel.IN_PROGRESS.value,),
                created_at="2026-12-12T00:00:00Z",
            )
        }
    )

    monkeypatch.setattr(gc_service_mod, "has_origin_remote", lambda _r: True)
    monkeypatch.setattr(gc_service_mod, "list_remote_leases", lambda _r: (entry,))
    monkeypatch.setattr(
        gc_service_mod,
        "collect_expired_remote_leases",
        lambda *_a, **_kw: [
            {
                "issue_number": 707,
                "ref": entry.ref,
                "action": "released",
                "requeue_action": "requeued",
            }
        ],
    )

    typed_forge: Any = forge
    items = gc_service_mod._remote_lease_gc_items(
        ws,
        typed_forge,
        lambda: typed_forge,
        apply=True,
    )
    assert len(items) == 1
    assert items[0].issue_number == 707
    assert items[0].action == "requeued"
    assert items[0].reason == "requeued"


def test_parent_targeted_open_pr_without_closes_refs_is_matched_for_activity_and_escalation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from orchestune.claim.adopt_pr import duplicate_marker

    now_dt = datetime(2026, 12, 12, 3, 0, 0, tzinfo=UTC)
    entry_active = _make_entry(708, now_dt=now_dt, lease_duration_seconds=3600)
    entry_stale = _make_entry(709, now_dt=now_dt, lease_duration_seconds=3600)
    issues = {
        708: IssueRecord(
            number=708,
            title="Task 708",
            body="",
            state="OPEN",
            labels=(StatusLabel.IN_PROGRESS.value,),
            created_at=_iso(now_dt - timedelta(hours=3)),
        ),
        709: IssueRecord(
            number=709,
            title="Task 709",
            body="",
            state="OPEN",
            labels=(StatusLabel.IN_PROGRESS.value,),
            created_at=_iso(now_dt - timedelta(hours=3)),
        ),
    }
    pr_active = PrRecord(
        number=2708,
        head_ref="task/issue-708-parent-pr",
        changed_files=(),
        created_at=_iso(now_dt - timedelta(seconds=600)),
        closes_issue_numbers=(),
        base_ref="parent/issue-2088",
        state="OPEN",
        title="Parent PR 708",
        head_sha="c" * 40,
    )
    pr_stale = PrRecord(
        number=2709,
        head_ref="task/issue-709-parent-pr",
        changed_files=(),
        created_at=_iso(now_dt - timedelta(seconds=5000)),
        closes_issue_numbers=(),
        base_ref="parent/issue-2088",
        state="OPEN",
        title="Parent PR 709",
        head_sha="d" * 40,
    )
    forge = _RecordingForge(issues, open_prs=(pr_active, pr_stale))

    monkeypatch.setattr(gc_phase_mod, "has_origin_remote", lambda _r: True)
    monkeypatch.setattr(
        gc_phase_mod, "list_remote_leases", lambda _r: (entry_active, entry_stale)
    )
    monkeypatch.setattr(
        gc_phase_mod,
        "_pr_activity_timestamp",
        lambda pr, _root: gc_phase_mod._parse_iso_utc(pr.created_at),
    )
    monkeypatch.setattr(
        gc_phase_mod,
        "release_remote_lease",
        lambda _r, *, issue_number, **_kw: LeaseOperationResult(
            status=LeaseOpStatus.RELEASED, ref=lease_ref_for_issue(issue_number)
        ),
    )

    results = gc_phase_mod.collect_expired_remote_leases(
        tmp_path, forge, (pr_active, pr_stale), apply=True, now=now_dt.timestamp()
    )

    assert [r["issue_number"] for r in results] == [709]
    assert results[0]["requeue_action"] == "blocked_human_review"
    assert StatusLabel.BLOCKED_HUMAN_REVIEW.value in forge.issues[709].labels
    assert forge.issues[708].labels == (StatusLabel.IN_PROGRESS.value,)
    assert len(forge.comments) == 1
    assert duplicate_marker(pr_stale) in forge.comments[0][1]
    assert "--adopt-pr 2709" in forge.comments[0][1]


def test_transient_forge_failure_retains_pending_recovery_and_retries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    now_dt = datetime(2026, 12, 12, 3, 0, 0, tzinfo=UTC)
    entry = _make_entry(
        710,
        now_dt=now_dt,
        claim_id="claim-transient-710",
        worker_id="web-ai-vm-710",
    )
    issue = IssueRecord(
        number=710,
        title="Task 710",
        body="",
        state="OPEN",
        labels=(StatusLabel.IN_PROGRESS.value,),
        created_at=_iso(now_dt - timedelta(hours=3)),
    )
    forge = _RecordingForge({710: issue})
    orig_add_label = forge.add_label
    fail_once = {"remaining": 1}

    def _flaky_add_label(issue_number: int | str, label: str) -> None:
        if fail_once["remaining"] > 0:
            fail_once["remaining"] -= 1
            raise RuntimeError("transient GitHub 502")
        orig_add_label(issue_number, label)

    monkeypatch.setattr(forge, "add_label", _flaky_add_label)
    monkeypatch.setattr(gc_phase_mod, "has_origin_remote", lambda _r: True)
    leases: list[RemoteLeaseEntry] = [entry]
    monkeypatch.setattr(gc_phase_mod, "list_remote_leases", lambda _r: tuple(leases))

    def _release(_r: Any, *, issue_number: int, **_kw: Any) -> LeaseOperationResult:
        leases.clear()
        return LeaseOperationResult(
            status=LeaseOpStatus.RELEASED, ref=lease_ref_for_issue(issue_number)
        )

    monkeypatch.setattr(gc_phase_mod, "release_remote_lease", _release)

    first = gc_phase_mod.collect_expired_remote_leases(
        tmp_path, forge, (), apply=True, now=now_dt.timestamp()
    )
    assert len(first) == 1
    assert first[0]["action"] == "released"
    assert first[0]["requeue_action"] == "requeue_failed"
    assert forge.issues[710].labels == (StatusLabel.IN_PROGRESS.value,)
    assert leases == []

    # Second run: remote lease is gone, Forge has recovered -> pending recovery completes.
    second = gc_phase_mod.collect_expired_remote_leases(
        tmp_path, forge, (), apply=True, now=now_dt.timestamp()
    )
    assert len(second) == 1
    assert second[0]["issue_number"] == 710
    assert second[0]["action"] == "recovered_pending"
    assert second[0]["requeue_action"] == "requeued"
    assert StatusLabel.QUEUED.value in forge.issues[710].labels
    assert StatusLabel.IN_PROGRESS.value not in forge.issues[710].labels
    assert len(forge.comments) == 1
    assert "claim-transient-710" in forge.comments[0][1]

    # Third run: pending recovery was cleared -> no duplicate actions.
    third = gc_phase_mod.collect_expired_remote_leases(
        tmp_path, forge, (), apply=True, now=now_dt.timestamp()
    )
    assert third == []


def test_pending_recovery_stops_fail_closed_on_remote_lease_enumeration_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from orchestune.infra.git_cli import RemoteRefReadError

    now_dt = datetime(2026, 12, 12, 3, 0, 0, tzinfo=UTC)
    entry = _make_entry(711, now_dt=now_dt)
    gc_phase_mod._record_pending_lease_recovery(tmp_path, entry)
    issue = IssueRecord(
        number=711,
        title="Task 711",
        body="",
        state="OPEN",
        labels=(StatusLabel.IN_PROGRESS.value,),
        created_at=_iso(now_dt - timedelta(hours=3)),
    )
    forge = _RecordingForge({711: issue})

    monkeypatch.setattr(gc_phase_mod, "has_origin_remote", lambda _r: True)

    def _raise_enum(_r: Any) -> tuple[RemoteLeaseEntry, ...]:
        raise RemoteRefReadError("git ls-remote failed")

    monkeypatch.setattr(gc_phase_mod, "list_remote_leases", _raise_enum)

    res = gc_phase_mod.collect_expired_remote_leases(
        tmp_path, forge, (), apply=True, now=now_dt.timestamp()
    )
    assert res == []
    assert forge.issues[711].labels == (StatusLabel.IN_PROGRESS.value,)
    assert forge.comments == []


def test_standalone_gc_reconciles_pending_only_recoveries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ws = ClaimWorkspace(
        repository_root=tmp_path,
        run_state_path=tmp_path / "run_state.json",
        lock_path=tmp_path / "run_state.lock",
        worktree_root=tmp_path / "worktrees",
        common_dir=tmp_path / ".git",
        repository_identity="Saltmu/orchestune",
    )
    now_dt = datetime(2026, 12, 12, 3, 0, 0, tzinfo=UTC)
    entry = _make_entry(712, now_dt=now_dt)
    gc_phase_mod._record_pending_lease_recovery(tmp_path, entry)
    forge = _RecordingForge(
        {
            712: IssueRecord(
                number=712,
                title="Task 712",
                body="",
                state="OPEN",
                labels=(StatusLabel.IN_PROGRESS.value,),
                created_at=_iso(now_dt - timedelta(hours=3)),
            )
        }
    )

    monkeypatch.setattr(gc_service_mod, "has_origin_remote", lambda _r: True)
    monkeypatch.setattr(gc_service_mod, "list_remote_leases", lambda _r: ())
    monkeypatch.setattr(gc_phase_mod, "has_origin_remote", lambda _r: True)
    monkeypatch.setattr(gc_phase_mod, "list_remote_leases", lambda _r: ())

    typed_forge: Any = forge
    items = gc_service_mod._remote_lease_gc_items(
        ws,
        typed_forge,
        lambda: typed_forge,
        apply=True,
    )
    assert len(items) == 1
    assert items[0].issue_number == 712
    assert items[0].action == "requeued"
    assert StatusLabel.QUEUED.value in forge.issues[712].labels


def test_unreadable_remote_lease_ref_blocks_pending_recovery_fail_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    now_dt = datetime(2026, 12, 12, 3, 0, 0, tzinfo=UTC)
    entry = _make_entry(713, now_dt=now_dt)
    gc_phase_mod._record_pending_lease_recovery(tmp_path, entry)
    unreadable = RemoteLeaseEntry(
        ref=lease_ref_for_issue(713),
        commit_sha="e" * 40,
        record=None,
        parse_error="corrupt_blob",
    )
    forge = _RecordingForge(
        {
            713: IssueRecord(
                number=713,
                title="Task 713",
                body="",
                state="OPEN",
                labels=(StatusLabel.IN_PROGRESS.value,),
                created_at=_iso(now_dt - timedelta(hours=3)),
            )
        }
    )

    monkeypatch.setattr(gc_phase_mod, "has_origin_remote", lambda _r: True)
    monkeypatch.setattr(gc_phase_mod, "list_remote_leases", lambda _r: (unreadable,))

    results = gc_phase_mod.collect_expired_remote_leases(
        tmp_path, forge, (), apply=True, now=now_dt.timestamp()
    )
    assert [r["action"] for r in results] == ["corrupt_lease_warning"]
    assert forge.issues[713].labels == (StatusLabel.IN_PROGRESS.value,)
    assert forge.comments == []


def test_comment_failure_after_label_transition_retries_comment_on_next_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from orchestune.claim.adopt_pr import duplicate_marker

    now_dt = datetime(2026, 12, 12, 3, 0, 0, tzinfo=UTC)
    entry = _make_entry(714, now_dt=now_dt, lease_duration_seconds=3600)
    pr_stale = PrRecord(
        number=2714,
        head_ref="task/issue-714-x",
        changed_files=(),
        created_at=_iso(now_dt - timedelta(hours=5)),
        closes_issue_numbers=(714,),
        base_ref="parent/issue-2088",
        state="OPEN",
        title="WIP PR 714",
        head_sha="f" * 40,
    )
    forge = _RecordingForge(
        {
            714: IssueRecord(
                number=714,
                title="Task 714",
                body="",
                state="OPEN",
                labels=(StatusLabel.IN_PROGRESS.value,),
                created_at=_iso(now_dt - timedelta(hours=5)),
            )
        },
        open_prs=(pr_stale,),
    )
    orig_add_comment = forge.add_comment
    fail_once = {"remaining": 1}

    def _flaky_add_comment(issue_number: int | str, body: str) -> None:
        if fail_once["remaining"] > 0:
            fail_once["remaining"] -= 1
            raise RuntimeError("transient comment failure")
        orig_add_comment(issue_number, body)

    monkeypatch.setattr(forge, "add_comment", _flaky_add_comment)
    monkeypatch.setattr(gc_phase_mod, "has_origin_remote", lambda _r: True)
    leases: list[RemoteLeaseEntry] = [entry]
    monkeypatch.setattr(gc_phase_mod, "list_remote_leases", lambda _r: tuple(leases))
    monkeypatch.setattr(
        gc_phase_mod,
        "_pr_activity_timestamp",
        lambda pr, _root: gc_phase_mod._parse_iso_utc(pr.created_at),
    )

    def _release(_r: Any, *, issue_number: int, **_kw: Any) -> LeaseOperationResult:
        leases.clear()
        return LeaseOperationResult(
            status=LeaseOpStatus.RELEASED, ref=lease_ref_for_issue(issue_number)
        )

    monkeypatch.setattr(gc_phase_mod, "release_remote_lease", _release)

    first = gc_phase_mod.collect_expired_remote_leases(
        tmp_path, forge, (pr_stale,), apply=True, now=now_dt.timestamp()
    )
    assert len(first) == 1
    assert first[0]["action"] == "released"
    assert first[0]["requeue_action"] == "requeue_failed"
    assert StatusLabel.BLOCKED_HUMAN_REVIEW.value in forge.issues[714].labels
    assert forge.comments == []

    second = gc_phase_mod.collect_expired_remote_leases(
        tmp_path, forge, (pr_stale,), apply=True, now=now_dt.timestamp()
    )
    assert len(second) == 1
    assert second[0]["action"] == "recovered_pending"
    assert second[0]["requeue_action"] == "blocked_human_review"
    assert len(forge.comments) == 1
    assert duplicate_marker(pr_stale) in forge.comments[0][1]
    assert "--adopt-pr 2714" in forge.comments[0][1]

    third = gc_phase_mod.collect_expired_remote_leases(
        tmp_path, forge, (pr_stale,), apply=True, now=now_dt.timestamp()
    )
    assert third == []


def test_reconcile_pending_drop_before_comment_phase_reload_does_not_resurrect(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from orchestune.dispatch.gc.remote_leases import (
        load_pending_lease_recoveries,
        reconcile_pending_lease_recoveries,
        record_pending_lease_recovery,
    )

    now_dt = datetime(2026, 12, 12, 3, 0, 0, tzinfo=UTC)
    entry_715 = _make_entry(715, now_dt=now_dt)
    entry_716 = _make_entry(716, now_dt=now_dt)
    record_pending_lease_recovery(tmp_path, entry_715)
    record_pending_lease_recovery(tmp_path, entry_716)

    forge = _RecordingForge(
        {
            715: IssueRecord(
                number=715,
                title="Task 715",
                body="",
                state="CLOSED",
                labels=(StatusLabel.IN_PROGRESS.value,),
                created_at=_iso(now_dt - timedelta(hours=3)),
            ),
            716: IssueRecord(
                number=716,
                title="Task 716",
                body="",
                state="OPEN",
                labels=(StatusLabel.IN_PROGRESS.value,),
                created_at=_iso(now_dt - timedelta(hours=3)),
            ),
        }
    )

    def _fail_comment(_issue_number: int | str, _body: str) -> None:
        raise RuntimeError("transient comment failure")

    monkeypatch.setattr(forge, "add_comment", _fail_comment)

    results = reconcile_pending_lease_recoveries(
        tmp_path, forge, (), apply=True, active_issue_numbers=set()
    )

    assert [r["issue_number"] for r in results] == [716]
    assert results[0]["action"] == "requeue_failed"
    pending = load_pending_lease_recoveries(tmp_path)
    assert 715 not in pending
    assert 716 in pending
    assert pending[716]["phase"] == "comment"


@pytest.mark.parametrize("available", [None, True, False])
def test_standalone_origin_probe(tmp_path, available):
    from unittest.mock import patch

    from orchestune.ledger.run_state import RunState

    kwargs = {} if available is None else {"origin_available": available}
    with (
        patch.object(gc_phase_mod, "has_origin_remote", return_value=True) as probe,
        patch.object(gc_phase_mod, "list_remote_leases", return_value=[]) as leases,
        patch.object(gc_phase_mod, "_load_push_leases", return_value={}) as retired,
    ):
        gc_phase_mod.collect_expired_remote_leases(
            tmp_path, None, (), apply=True, **kwargs
        )
        assert probe.call_count == int(available is None)
        probe.reset_mock()
        gc_phase_mod._release_retired_dispatch_leases(
            tmp_path, set(), RunState(active_worktrees={}), tmp_path / "state", **kwargs
        )
        assert probe.call_count == int(available is None)
        assert leases.call_count == retired.call_count == int(available is not False)
