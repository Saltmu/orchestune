"""L2 distributed footprint occupancy snapshot and conflict detection."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from orchestune.claim.contracts import ReservationKind
from orchestune.claim.lease_contracts import (
    RemoteLeaseEntry,
    parse_issue_number_from_lease_ref,
)
from orchestune.dag.contracts import is_contract_writer
from orchestune.dag.models import is_ignored_footprint
from orchestune.footprint_paths import canonicalize_footprint
from orchestune.ledger.run_state import ActiveWorktree, RunState
from orchestune.task_metadata import TaskMetadata


class OccupancySource(StrEnum):
    """Origin layer of an active occupancy entry."""

    LOCAL_ACTIVE = "local_active"
    REMOTE_LEASE = "remote_lease"
    GITHUB_IN_PROGRESS = "github_in_progress"


@dataclass(frozen=True, slots=True)
class ActiveOccupancy:
    """Merged occupancy record for a single issue or unparseable remote lease."""

    issue_number: int
    owner_kind: str
    footprint: tuple[str, ...]
    shared_contract: str | None
    source: OccupancySource
    claim_id: str | None = None
    worker_id: str | None = None
    is_repository_reservation: bool = False
    is_unparseable_lease: bool = False
    writes_shared_contract: bool = True
    has_remote_backing: bool = False
    remote_footprint: tuple[str, ...] = ()
    remote_repository_reservation: bool = False
    remote_shared_contract: str | None = None
    remote_writes_shared_contract: bool = False
    shared_contracts: tuple[str, ...] = ()
    remote_shared_contracts: tuple[str, ...] = ()

    def all_shared_contracts(self) -> tuple[str, ...]:
        """Return all contract names reserved by this occupancy."""
        if self.shared_contracts:
            return self.shared_contracts
        return (self.shared_contract,) if self.shared_contract is not None else ()


@dataclass(frozen=True, slots=True)
class DistributedOccupancySnapshot:
    """Immutable 3-layer view of active local, remote-lease, and GitHub occupancies."""

    occupancies: tuple[ActiveOccupancy, ...]
    read_error: str | None = None


@dataclass(slots=True)
class _MergedIssueBuilder:
    issue_number: int
    owner_kind: str = "unknown"
    source: OccupancySource = OccupancySource.GITHUB_IN_PROGRESS
    claim_id: str | None = None
    worker_id: str | None = None
    writes_shared_contract: bool = False
    force_repo_reservation: bool = False
    has_remote_backing: bool = False
    remote_repo_reservation: bool = False
    remote_writes_shared_contract: bool = False
    local_paths: list[str] = field(default_factory=list)
    remote_paths: list[str] = field(default_factory=list)
    contracts: list[str] = field(default_factory=list)
    remote_contracts: list[str] = field(default_factory=list)

    def add_local(self, active: ActiveWorktree) -> None:
        self.source = OccupancySource.LOCAL_ACTIVE
        self.owner_kind = active.claim.owner_kind or "unknown"
        self.claim_id = active.claim.claim_id or None
        if active.claim.reservation_kind == ReservationKind.REPOSITORY.value:
            self.force_repo_reservation = True
        self.local_paths.extend(active.core.declared_footprint)

    def add_remote_lease(self, entry: RemoteLeaseEntry) -> None:
        if entry.record is None:
            return
        rec = entry.record
        self.has_remote_backing = True
        if self.source is OccupancySource.GITHUB_IN_PROGRESS:
            self.source = OccupancySource.REMOTE_LEASE
            self.owner_kind = rec.owner_kind
            self.claim_id = rec.claim_id
        if self.worker_id is None:
            self.worker_id = rec.worker_id
        if rec.shared_contract is not None:
            self.writes_shared_contract = True
            self.remote_writes_shared_contract = True
            self.contracts.append(rec.shared_contract)
            self.remote_contracts.append(rec.shared_contract)
        if not rec.footprint:
            self.force_repo_reservation = True
            self.remote_repo_reservation = True
        self.remote_paths.extend(rec.footprint)

    def add_in_progress_task(self, task: TaskMetadata) -> None:
        self.has_remote_backing = True
        if task.shared_contract is not None and is_contract_writer(task):
            self.writes_shared_contract = True
            self.remote_writes_shared_contract = True
            self.contracts.append(task.shared_contract)
            self.remote_contracts.append(task.shared_contract)
        if not task.footprint:
            self.force_repo_reservation = True
            self.remote_repo_reservation = True
        self.remote_paths.extend(task.footprint)

    def build(self) -> ActiveOccupancy:
        local_norm = canonicalize_footprint(self.local_paths)
        remote_norm = canonicalize_footprint(self.remote_paths)
        normalized = canonicalize_footprint([*local_norm, *remote_norm])
        local_set = set(local_norm)
        remote_additions = tuple(p for p in remote_norm if p not in local_set)
        all_contracts = tuple(dict.fromkeys(self.contracts))
        rem_contracts = tuple(dict.fromkeys(self.remote_contracts))
        return ActiveOccupancy(
            issue_number=self.issue_number,
            owner_kind=self.owner_kind,
            footprint=normalized,
            shared_contract=all_contracts[0] if all_contracts else None,
            source=self.source,
            claim_id=self.claim_id,
            worker_id=self.worker_id,
            is_repository_reservation=self.force_repo_reservation or not normalized,
            is_unparseable_lease=False,
            writes_shared_contract=self.writes_shared_contract,
            has_remote_backing=self.has_remote_backing,
            remote_footprint=remote_additions,
            remote_repository_reservation=self.remote_repo_reservation,
            remote_shared_contract=rem_contracts[0] if rem_contracts else None,
            remote_writes_shared_contract=self.remote_writes_shared_contract,
            shared_contracts=all_contracts,
            remote_shared_contracts=rem_contracts,
        )


def _unparseable_occupancy(entry: RemoteLeaseEntry) -> ActiveOccupancy:
    issue_num = parse_issue_number_from_lease_ref(entry.ref) or 0
    return ActiveOccupancy(
        issue_number=issue_num,
        owner_kind="unknown",
        footprint=(),
        shared_contract=None,
        source=OccupancySource.REMOTE_LEASE,
        is_repository_reservation=True,
        is_unparseable_lease=True,
        writes_shared_contract=False,
    )


def collect_distributed_occupancies(
    *,
    run_state: RunState,
    remote_leases: Sequence[RemoteLeaseEntry] = (),
    in_progress_tasks: Sequence[TaskMetadata] = (),
    now: datetime | None = None,
    read_error: str | None = None,
) -> DistributedOccupancySnapshot:
    """Merge local active worktrees, remote leases, and GitHub in-progress issues."""
    del now  # Fail-Closed: un-released remote leases stay occupying past TTL.
    builders: dict[int, _MergedIssueBuilder] = {}
    unparseable: list[ActiveOccupancy] = []

    for active in run_state.active_worktrees.values():
        issue_num = active.core.issue_number
        builders.setdefault(issue_num, _MergedIssueBuilder(issue_num)).add_local(active)

    for entry in remote_leases:
        if entry.parse_error is not None or entry.record is None:
            unparseable.append(_unparseable_occupancy(entry))
            continue
        issue_num = entry.record.issue_number
        builders.setdefault(issue_num, _MergedIssueBuilder(issue_num)).add_remote_lease(
            entry
        )

    for task in in_progress_tasks:
        issue_num = task.issue_number
        builders.setdefault(
            issue_num, _MergedIssueBuilder(issue_num)
        ).add_in_progress_task(task)

    merged = [builders[k].build() for k in sorted(builders)]
    return DistributedOccupancySnapshot(
        occupancies=tuple([*merged, *unparseable]),
        read_error=read_error,
    )


def _occupancy_conflicts_with_candidate(
    candidate: TaskMetadata,
    occ: ActiveOccupancy,
    *,
    candidate_owner_kind: str,
    candidate_footprint: set[str],
    candidate_is_writer: bool,
    ignore_patterns: tuple[re.Pattern[str], ...] = (),
) -> bool:
    if occ.is_unparseable_lease:
        return True
    if occ.issue_number > 0 and occ.issue_number == candidate.issue_number:
        return True
    if occ.is_repository_reservation or not candidate_footprint:
        return True
    if (
        candidate_is_writer
        and occ.writes_shared_contract
        and candidate.shared_contract is not None
        and candidate.shared_contract in occ.all_shared_contracts()
    ):
        return True
    effective_candidate = {
        p for p in candidate_footprint if not is_ignored_footprint(p, ignore_patterns)
    }
    effective_occ = {
        p for p in occ.footprint if not is_ignored_footprint(p, ignore_patterns)
    }
    if not (effective_candidate & effective_occ):
        return False
    return not (
        occ.source is OccupancySource.LOCAL_ACTIVE
        and candidate_owner_kind == "interactive"
        and occ.owner_kind == "interactive"
    )


def find_distributed_conflicts(
    candidate: TaskMetadata,
    snapshot: DistributedOccupancySnapshot,
    *,
    candidate_owner_kind: str,
    ignore_issue_numbers: frozenset[int] = frozenset(),
    ignore_patterns: Iterable[re.Pattern[str]] = (),
) -> tuple[ActiveOccupancy, ...]:
    """Return all occupancies in `snapshot` that conflict with `candidate`."""
    candidate_footprint = set(canonicalize_footprint(candidate.footprint))
    candidate_is_writer = is_contract_writer(candidate)
    patterns = tuple(ignore_patterns)
    conflicts: list[ActiveOccupancy] = []
    for occ in snapshot.occupancies:
        if not occ.is_unparseable_lease and occ.issue_number in ignore_issue_numbers:
            continue
        if _occupancy_conflicts_with_candidate(
            candidate,
            occ,
            candidate_owner_kind=candidate_owner_kind,
            candidate_footprint=candidate_footprint,
            candidate_is_writer=candidate_is_writer,
            ignore_patterns=patterns,
        ):
            conflicts.append(occ)
    return tuple(conflicts)


def remote_only_occupancies(
    snapshot: DistributedOccupancySnapshot,
) -> DistributedOccupancySnapshot:
    """Return remote-backed occupancies, retaining remote additions on local issues."""
    items: list[ActiveOccupancy] = []
    for occ in snapshot.occupancies:
        if occ.is_unparseable_lease or occ.source is not OccupancySource.LOCAL_ACTIVE:
            items.append(occ)
            continue
        if not occ.has_remote_backing:
            continue
        if (
            not occ.remote_footprint
            and not occ.remote_repository_reservation
            and not occ.remote_shared_contracts
            and occ.remote_shared_contract is None
        ):
            continue
        items.append(
            ActiveOccupancy(
                issue_number=occ.issue_number,
                owner_kind=occ.owner_kind,
                footprint=occ.remote_footprint,
                shared_contract=occ.remote_shared_contract,
                source=OccupancySource.REMOTE_LEASE,
                claim_id=occ.claim_id,
                worker_id=occ.worker_id,
                is_repository_reservation=occ.remote_repository_reservation,
                is_unparseable_lease=False,
                writes_shared_contract=occ.remote_writes_shared_contract,
                shared_contracts=occ.remote_shared_contracts,
            )
        )
    return DistributedOccupancySnapshot(
        occupancies=tuple(items), read_error=snapshot.read_error
    )
