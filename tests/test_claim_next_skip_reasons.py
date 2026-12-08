"""Tests for `claim --next` skip reason distinction and detail formatting."""

from __future__ import annotations

from orchestune.claim.distributed_footprint import collect_distributed_occupancies
from orchestune.claim.lease_contracts import (
    LEASE_SCHEMA_VERSION,
    RemoteLeaseEntry,
    RemoteLeaseRecord,
    lease_ref_for_issue,
)
from orchestune.claim.next_selector import select_next_claim_candidate
from orchestune.labels import StatusLabel
from orchestune.ledger.run_state import RunState
from orchestune.models import Task
from orchestune.task_metadata import CycleTask, TaskMetadata


def _task(
    issue_number: int,
    footprint: tuple[str, ...] = ("a.py",),
    *,
    shared_contract: str | None = None,
    writes_shared_contract: bool = False,
) -> TaskMetadata:
    return CycleTask.from_task(
        Task(
            issue_number=issue_number,
            subtask_id=f"task-{issue_number}",
            footprint=footprint,
            symbols=(),
            depends_on=(),
            risk=False,
            priority="medium",
            progress_partial=False,
            shared_contract=shared_contract,
            writes_shared_contract=writes_shared_contract,
            status_labels=(StatusLabel.QUEUED,),
            created_at="2026-12-03T00:00:00Z",
            parent_number=1952,
        )
    )


def _lease_entry(
    issue_number: int,
    footprint: tuple[str, ...],
    *,
    worker_id: str = "other-vm",
    shared_contract: str | None = None,
) -> RemoteLeaseEntry:
    ref = lease_ref_for_issue(issue_number)
    rec = RemoteLeaseRecord(
        schema_version=LEASE_SCHEMA_VERSION,
        issue_number=issue_number,
        parent_issue_number=1952,
        owner_kind="interactive",
        claim_id=f"claim-{issue_number}",
        worker_id=worker_id,
        footprint=footprint,
        shared_contract=shared_contract,
        acquired_at="2026-12-03T00:00:00Z",
        expires_at="2026-12-03T04:00:00Z",
    )
    return RemoteLeaseEntry(ref=ref, commit_sha="a" * 40, record=rec)


def test_skip_reason_distinguishes_self_remote_lease_from_footprint_conflict() -> None:
    tasks = (
        _task(2299, ("a.py", ".orchestune/string-patch-baseline.json")),
        _task(2300, ("b.py", ".orchestune/string-patch-baseline.json")),
        _task(2301, ("c.py",)),
    )
    run_state = RunState()
    distributed = collect_distributed_occupancies(
        run_state=run_state,
        remote_leases=(
            _lease_entry(2299, ("a.py", ".orchestune/string-patch-baseline.json")),
        ),
    )

    selection = select_next_claim_candidate(
        tasks=tasks,
        run_state=run_state,
        distributed=distributed,
        parent_issue_number=1952,
    )

    assert selection.selected is not None
    assert selection.selected.issue_number == 2301
    skips = {s.issue_number: s for s in selection.skips}
    assert skips[2299].reason == "remote_lease_held"
    assert "#2299" in skips[2299].detail
    assert "other-vm" in skips[2299].detail
    assert "self lease" in skips[2299].detail

    assert skips[2300].reason == "remote_lease_footprint_conflict"
    assert "#2299" in skips[2300].detail
    assert "other-vm" in skips[2300].detail
    assert ".orchestune/string-patch-baseline.json" in skips[2300].detail


def test_skip_reason_remote_lease_shared_contract_and_repo_reservation_details() -> (
    None
):
    contract_holder = _task(
        801, ("x.py",), shared_contract="api-v1", writes_shared_contract=True
    )
    contract_candidate = _task(
        802, ("y.py",), shared_contract="api-v1", writes_shared_contract=True
    )
    lease_801 = _lease_entry(
        801, ("x.py",), worker_id="vm-contract", shared_contract="api-v1"
    )
    run_state = RunState()
    distributed = collect_distributed_occupancies(
        run_state=run_state,
        remote_leases=(lease_801,),
    )
    selection = select_next_claim_candidate(
        tasks=(contract_holder, contract_candidate),
        run_state=run_state,
        distributed=distributed,
        parent_issue_number=1952,
    )
    skips = {s.issue_number: s for s in selection.skips}
    assert skips[802].reason == "remote_lease_footprint_conflict"
    assert "#801" in skips[802].detail
    assert "vm-contract" in skips[802].detail
    assert "api-v1" in skips[802].detail

    # Repository reservation (empty footprint) from another issue
    distributed_repo = collect_distributed_occupancies(
        run_state=run_state,
        remote_leases=(_lease_entry(803, ()),),
    )
    selection_repo = select_next_claim_candidate(
        tasks=(_task(804, ("z.py",)),),
        run_state=run_state,
        distributed=distributed_repo,
        parent_issue_number=1952,
    )
    skip_804 = selection_repo.skips[0]
    assert skip_804.reason == "remote_lease_footprint_conflict"
    assert "#803" in skip_804.detail
    assert "repository reservation" in skip_804.detail

    # Unparseable remote lease remains remote_lease_held with descriptive detail
    unparseable = RemoteLeaseEntry(
        ref=lease_ref_for_issue(805),
        commit_sha="b" * 40,
        record=None,
        parse_error="invalid json",
    )
    distributed_bad = collect_distributed_occupancies(
        run_state=run_state,
        remote_leases=(unparseable,),
    )
    selection_bad = select_next_claim_candidate(
        tasks=(_task(806, ("w.py",)),),
        run_state=run_state,
        distributed=distributed_bad,
        parent_issue_number=1952,
    )
    skip_806 = selection_bad.skips[0]
    assert skip_806.reason == "remote_lease_held"
    assert "unparseable remote lease" in skip_806.detail
