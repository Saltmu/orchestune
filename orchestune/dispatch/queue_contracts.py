"""L0 pure contracts and selection logic for the EPIC queue."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from orchestune.labels import StatusLabel
from orchestune.models import IssueRecord

_EPIC_TITLE_PREFIX = "[EPIC] "
_PARENT_MARKER = "<!-- orchestune:decomposition-plan-parent -->"
_BASE_PRIORITY: Mapping[str, float] = {"low": 1.0, "medium": 2.0, "high": 3.0}
_HOLD_LABELS: frozenset[str] = frozenset(
    {
        StatusLabel.BLOCKED_HUMAN_REVIEW,
        StatusLabel.EXTERNAL_LOCK,
        StatusLabel.MANUAL_MERGE_REQUIRED,
    }
)


class EpicQueueMode(StrEnum):
    """Execution mode for EPIC queue selection."""

    SINGLE = "single"
    EXPLICIT = "explicit"
    AUTO = "auto"


class EpicQueuePolicy(StrEnum):
    """Scheduling policy for choosing the next EPIC from the queue."""

    STRICT_SERIAL = "strict_serial"


class EpicSelectionStatus(StrEnum):
    """Outcome status of selecting the next EPIC candidate."""

    SELECTED = "selected"
    EMPTY = "empty"
    ALL_BLOCKED = "all_blocked"


class ParentRuntimeState(StrEnum):
    """Runtime lifecycle state for a parent EPIC under multi-EPIC orchestration."""

    RUNNABLE = "runnable"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    WAITING_CONFLICT = "waiting_conflict"
    WAITING_DECISION = "waiting_decision"
    SAFELY_PAUSED = "safely_paused"
    COMPLETED = "completed"


@dataclass(frozen=True)
class EpicSkippedCandidate:
    """A candidate issue excluded from EPIC selection with a machine-readable reason."""

    issue_number: int
    reason: str


@dataclass(frozen=True)
class EpicQueueSelection:
    """Result of evaluating candidate EPIC issues for queue execution."""

    status: EpicSelectionStatus
    selected: IssueRecord | None
    eligible: tuple[IssueRecord, ...]
    skipped: tuple[EpicSkippedCandidate, ...]
    in_progress_parents: frozenset[int] = frozenset()


@dataclass(frozen=True)
class SharedBudgetSnapshot:
    """Shared multi-EPIC budget snapshot checked before each parent/worker allocation."""

    max_active_epics: int = 1
    max_concurrent: int = 1
    max_launches_per_window: int | None = None
    remaining_launches: int | None = None
    remaining_cycles: int | None = None
    remaining_duration_seconds: int | None = None
    token_budget: int | None = None
    tokens_consumed: int | None = 0
    tokens_reserved: int = 0
    active_worker_reservations: int = 0

    def can_allocate_worker(self) -> tuple[bool, str | None]:
        """Return whether one additional worker allocation is permitted."""
        if self.active_worker_reservations >= self.max_concurrent:
            return False, "max_concurrent_reached"
        if self.remaining_launches is not None and self.remaining_launches <= 0:
            return False, "launch_budget_exhausted"
        if self.remaining_cycles is not None and self.remaining_cycles <= 0:
            return False, "cycle_budget_exhausted"
        if (
            self.remaining_duration_seconds is not None
            and self.remaining_duration_seconds <= 0
        ):
            return False, "duration_budget_exhausted"
        if self.token_budget is not None:
            if self.tokens_consumed is None:
                return False, "token_usage_unknown"
            if self.tokens_consumed + self.tokens_reserved >= self.token_budget:
                return False, "token_budget_exhausted"
        return True, None

    def can_add_parent(self, active_parent_count: int) -> tuple[bool, str | None]:
        """Return whether a new parent EPIC may enter the active participation set."""
        if active_parent_count >= self.max_active_epics:
            return False, "max_active_epics_reached"
        return True, None


@dataclass(frozen=True)
class BudgetOverrunRecord:
    """Audit record for time/token budget overruns observed on running workers."""

    budget_kind: str
    overrun_amount: int
    observed_at: str
    worker_id: str
    remaining_at_launch: int | None
    stopped_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "budget_kind": self.budget_kind,
            "overrun_amount": self.overrun_amount,
            "observed_at": self.observed_at,
            "worker_id": self.worker_id,
            "remaining_at_launch": self.remaining_at_launch,
            "stopped_at": self.stopped_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BudgetOverrunRecord:
        return cls(
            budget_kind=str(data["budget_kind"]),
            overrun_amount=int(data["overrun_amount"]),
            observed_at=str(data["observed_at"]),
            worker_id=str(data["worker_id"]),
            remaining_at_launch=(
                int(data["remaining_at_launch"])
                if data.get("remaining_at_launch") is not None
                else None
            ),
            stopped_at=str(data["stopped_at"]),
        )


@dataclass(frozen=True)
class SafePauseEvidence:
    """All five preconditions required before freeing an active parent slot."""

    stop_and_generation_bumped: bool
    no_active_or_pending_workers: bool
    completions_and_releases_reconciled: bool
    pending_publish_checked: bool
    evidence_preserved: bool

    def can_safely_pause(self) -> tuple[bool, tuple[str, ...]]:
        """Check whether all safe-pause conditions hold; returns unmet field names."""
        checks = (
            ("stop_and_generation_bumped", self.stop_and_generation_bumped),
            ("no_active_or_pending_workers", self.no_active_or_pending_workers),
            (
                "completions_and_releases_reconciled",
                self.completions_and_releases_reconciled,
            ),
            ("pending_publish_checked", self.pending_publish_checked),
            ("evidence_preserved", self.evidence_preserved),
        )
        missing = tuple(name for name, ok in checks if not ok)
        return not missing, missing


@dataclass(frozen=True)
class AllocationHistoryEntry:
    """Persisted allocation decision and launch outcome for crash reconciliation."""

    opportunity_id: int
    parent_issue_number: int
    tier_key: str
    reason: str
    reservation_id: str | None = None
    launch_status: str = "planned"
    participation_generation: int = 0
    candidate_set: tuple[int, ...] = ()
    recorded_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "opportunity_id": self.opportunity_id,
            "parent_issue_number": self.parent_issue_number,
            "tier_key": self.tier_key,
            "reason": self.reason,
            "reservation_id": self.reservation_id,
            "launch_status": self.launch_status,
            "participation_generation": self.participation_generation,
            "candidate_set": list(self.candidate_set),
            "recorded_at": self.recorded_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AllocationHistoryEntry:
        return cls(
            opportunity_id=int(data["opportunity_id"]),
            parent_issue_number=int(data["parent_issue_number"]),
            tier_key=str(data.get("tier_key", "")),
            reason=str(data.get("reason", "")),
            reservation_id=(
                str(data["reservation_id"])
                if data.get("reservation_id") is not None
                else None
            ),
            launch_status=str(data.get("launch_status", "planned")),
            participation_generation=int(data.get("participation_generation", 0)),
            candidate_set=tuple(int(x) for x in data.get("candidate_set", ())),
            recorded_at=str(data.get("recorded_at", "")),
        )


@dataclass(frozen=True)
class MultiEpicSchedulerState:
    """Persisted state shared across parent switches and Dispatcher restarts."""

    participation_generation: int = 1
    active_parents: tuple[int, ...] = ()
    paused_parents: tuple[int, ...] = ()
    completed_parents: tuple[int, ...] = ()
    parent_states: tuple[tuple[int, str], ...] = ()
    tier_cursors: tuple[tuple[str, int], ...] = ()
    opportunity_counter: int = 0
    cycles_consumed: int = 0
    consumed_cycle_ids: tuple[str, ...] = ()
    tokens_consumed: int | None = 0
    budget_overruns: tuple[BudgetOverrunRecord, ...] = ()
    allocation_history: tuple[AllocationHistoryEntry, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "participation_generation": self.participation_generation,
            "active_parents": list(self.active_parents),
            "paused_parents": list(self.paused_parents),
            "completed_parents": list(self.completed_parents),
            "parent_states": {str(k): v for k, v in self.parent_states},
            "tier_cursors": dict(self.tier_cursors),
            "opportunity_counter": self.opportunity_counter,
            "cycles_consumed": self.cycles_consumed,
            "consumed_cycle_ids": list(self.consumed_cycle_ids),
            "tokens_consumed": self.tokens_consumed,
            "budget_overruns": [r.to_dict() for r in self.budget_overruns],
            "allocation_history": [e.to_dict() for e in self.allocation_history],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MultiEpicSchedulerState:
        raw_states = data.get("parent_states", {})
        raw_cursors = data.get("tier_cursors", {})
        raw_tokens = data.get("tokens_consumed", 0)
        return cls(
            participation_generation=int(data.get("participation_generation", 1)),
            active_parents=tuple(int(x) for x in data.get("active_parents", ())),
            paused_parents=tuple(int(x) for x in data.get("paused_parents", ())),
            completed_parents=tuple(int(x) for x in data.get("completed_parents", ())),
            parent_states=tuple(
                sorted((int(k), str(v)) for k, v in raw_states.items())
            ),
            tier_cursors=tuple(
                sorted((str(k), int(v)) for k, v in raw_cursors.items())
            ),
            opportunity_counter=int(data.get("opportunity_counter", 0)),
            cycles_consumed=int(data.get("cycles_consumed", 0)),
            consumed_cycle_ids=tuple(
                str(x) for x in data.get("consumed_cycle_ids", ())
            ),
            tokens_consumed=int(raw_tokens) if raw_tokens is not None else None,
            budget_overruns=tuple(
                BudgetOverrunRecord.from_dict(item)
                for item in data.get("budget_overruns", ())
            ),
            allocation_history=tuple(
                AllocationHistoryEntry.from_dict(item)
                for item in data.get("allocation_history", ())
            ),
        )


@dataclass(frozen=True)
class EpicAllocationChoice:
    """Result of one bounded-fairness multi-EPIC allocation decision."""

    selected_parent: int | None
    reason: str
    tier_key: str | None
    next_cursors: dict[str, int]
    opportunity_id: int | None
    candidate_set: tuple[int, ...]
    skipped: tuple[EpicSkippedCandidate, ...]


def _is_epic_issue(issue: IssueRecord) -> bool:
    return issue.title.startswith(_EPIC_TITLE_PREFIX) and _PARENT_MARKER in issue.body


def _priority_score(labels: Sequence[str]) -> float:
    priority = "medium"
    has_unknown_priority = False
    for label in labels:
        if not label.startswith("priority:"):
            continue
        candidate = label.split(":", 1)[1]
        if candidate in _BASE_PRIORITY:
            priority = candidate
        else:
            has_unknown_priority = True
    if has_unknown_priority:
        priority = "medium"
    return _BASE_PRIORITY[priority]


def _has_open_blocker(
    blockers: Sequence[int],
    known_open_numbers: frozenset[int],
    resolve_blocker_state: Callable[[int], str | None],
    blocker_cache: dict[int, str | None],
) -> bool:
    for blocker in blockers:
        if blocker in known_open_numbers:
            return True
        if blocker not in blocker_cache:
            blocker_cache[blocker] = resolve_blocker_state(blocker)
        state = blocker_cache[blocker]
        if state is None or state.upper() != "CLOSED":
            return True
    return False


def _skip_reason(
    issue: IssueRecord,
    known_open_numbers: frozenset[int],
    resolve_blocker_state: Callable[[int], str | None],
    blocker_cache: dict[int, str | None],
) -> str | None:
    if issue.state.upper() != "OPEN" or not _is_epic_issue(issue):
        return "not_epic"
    if any(label in _HOLD_LABELS for label in issue.labels):
        return "hold_label"
    if _has_open_blocker(
        issue.blocked_by,
        known_open_numbers,
        resolve_blocker_state,
        blocker_cache,
    ):
        return "blocked_by_open"
    return None


def select_next_epic(
    candidates: Sequence[IssueRecord],
    *,
    resolve_blocker_state: Callable[[int], str | None],
    in_progress_parents: Collection[int] = (),
    policy: EpicQueuePolicy = EpicQueuePolicy.STRICT_SERIAL,
) -> EpicQueueSelection:
    """Select the highest-priority unblocked OPEN EPIC candidate without I/O."""
    if policy is not EpicQueuePolicy.STRICT_SERIAL:
        raise ValueError(f"Unsupported EpicQueuePolicy: {policy!r}")

    known_open_numbers = frozenset(
        issue.number for issue in candidates if issue.state.upper() == "OPEN"
    )
    blocker_cache: dict[int, str | None] = {}
    eligible_list: list[IssueRecord] = []
    skipped: list[EpicSkippedCandidate] = []
    valid_epic_count = 0

    for issue in candidates:
        reason = _skip_reason(
            issue, known_open_numbers, resolve_blocker_state, blocker_cache
        )
        if reason != "not_epic":
            valid_epic_count += 1
        if reason is not None:
            skipped.append(
                EpicSkippedCandidate(issue_number=issue.number, reason=reason)
            )
            continue
        eligible_list.append(issue)

    started = frozenset(in_progress_parents)

    def rank(i: IssueRecord) -> tuple[bool, float, int]:
        return i.number not in started, -_priority_score(i.labels), i.number

    eligible_sorted = tuple(sorted(eligible_list, key=rank))
    if eligible_sorted:
        return EpicQueueSelection(
            EpicSelectionStatus.SELECTED,
            eligible_sorted[0],
            eligible_sorted,
            tuple(skipped),
            started,
        )
    status = (
        EpicSelectionStatus.EMPTY
        if valid_epic_count == 0
        else EpicSelectionStatus.ALL_BLOCKED
    )
    return EpicQueueSelection(status, None, (), tuple(skipped), started)


def _rotate_after_cursor(numbers: Sequence[int], last_selected: int | None) -> int:
    if last_selected is None:
        return numbers[0]
    for num in numbers:
        if num > last_selected:
            return num
    return numbers[0]


def _tier_key(issue: IssueRecord, started: frozenset[int]) -> tuple[int, float]:
    return int(issue.number not in started), -_priority_score(issue.labels)


def _filter_allocatable(
    eligible: Sequence[IssueRecord],
    *,
    explicit_set: frozenset[int] | None,
    excluded: frozenset[int],
    active_set: frozenset[int],
    can_add_new: bool,
) -> tuple[list[IssueRecord], list[EpicSkippedCandidate], bool]:
    usable: list[IssueRecord] = []
    extra_skipped: list[EpicSkippedCandidate] = []
    hit_cap = False
    for issue in eligible:
        num = issue.number
        if explicit_set is not None and num not in explicit_set:
            extra_skipped.append(EpicSkippedCandidate(num, "outside_explicit_set"))
            continue
        if num in excluded:
            extra_skipped.append(EpicSkippedCandidate(num, "unavailable"))
            continue
        if num not in active_set and not can_add_new:
            hit_cap = True
            extra_skipped.append(EpicSkippedCandidate(num, "max_active_epics_reached"))
            continue
        usable.append(issue)
    return usable, extra_skipped, hit_cap


def _pick_from_best_tier(
    usable: Sequence[IssueRecord],
    started: frozenset[int],
    cursors: dict[str, int],
    opportunity_counter: int,
    all_skipped: tuple[EpicSkippedCandidate, ...],
) -> EpicAllocationChoice:
    best_tier = min(_tier_key(item, started) for item in usable)
    tier_label = f"{best_tier[0]}:{best_tier[1]}"
    tier_numbers = sorted(
        item.number for item in usable if _tier_key(item, started) == best_tier
    )
    chosen = _rotate_after_cursor(tier_numbers, cursors.get(tier_label))
    cursors[tier_label] = chosen
    return EpicAllocationChoice(
        selected_parent=chosen,
        reason="round_robin" if len(tier_numbers) > 1 else "highest_priority",
        tier_key=tier_label,
        next_cursors=cursors,
        opportunity_id=opportunity_counter + 1,
        candidate_set=tuple(tier_numbers),
        skipped=all_skipped,
    )


def _allocation_block_reason(
    free_slots: int, budget: SharedBudgetSnapshot | None
) -> str | None:
    if free_slots <= 0:
        return "no_free_slots"
    if budget is None:
        return None
    ok, reason = budget.can_allocate_worker()
    return None if ok else (reason or "budget_exhausted")


def select_next_epic_for_allocation(
    candidates: Sequence[IssueRecord],
    *,
    resolve_blocker_state: Callable[[int], str | None],
    in_progress_parents: Collection[int] = (),
    state: MultiEpicSchedulerState | None = None,
    unavailable_parents: Collection[int] = (),
    free_slots: int = 1,
    budget: SharedBudgetSnapshot | None = None,
    explicit_only_parents: Collection[int] | None = None,
) -> EpicAllocationChoice:
    """Choose the next parent EPIC for one worker slot with per-tier round-robin."""
    sched = state or MultiEpicSchedulerState()
    cursors = dict(sched.tier_cursors)
    block = _allocation_block_reason(free_slots, budget)
    if block is not None:
        return EpicAllocationChoice(None, block, None, cursors, None, (), ())
    base = select_next_epic(
        candidates,
        resolve_blocker_state=resolve_blocker_state,
        in_progress_parents=in_progress_parents,
    )
    active_set = frozenset(sched.active_parents)
    excluded = frozenset(
        (*sched.paused_parents, *sched.completed_parents, *unavailable_parents)
    )
    explicit_set = (
        frozenset(explicit_only_parents) if explicit_only_parents is not None else None
    )
    usable, extra_skipped, hit_cap = _filter_allocatable(
        base.eligible,
        explicit_set=explicit_set,
        excluded=excluded,
        active_set=active_set,
        can_add_new=budget.can_add_parent(len(active_set))[0] if budget else True,
    )
    all_skipped = (*base.skipped, *extra_skipped)
    if not usable:
        reason = "max_active_epics_reached" if hit_cap else "no_allocatable_parent"
        return EpicAllocationChoice(None, reason, None, cursors, None, (), all_skipped)
    return _pick_from_best_tier(
        usable,
        frozenset(in_progress_parents),
        cursors,
        sched.opportunity_counter,
        all_skipped,
    )


def reconcile_scheduler_state(
    state: MultiEpicSchedulerState,
) -> tuple[AllocationHistoryEntry, ...]:
    """Return allocation history entries whose launch result is still unknown."""
    return tuple(
        entry for entry in state.allocation_history if entry.launch_status == "unknown"
    )


def load_scheduler_state(path: Path) -> MultiEpicSchedulerState:
    """Load persisted multi-EPIC scheduler state, or return default if absent."""
    if not path.exists():
        return MultiEpicSchedulerState()
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError(f"Invalid scheduler state payload in {path}")
    return MultiEpicSchedulerState.from_dict(raw)


def save_scheduler_state(path: Path, state: MultiEpicSchedulerState) -> None:
    """Atomically persist multi-EPIC scheduler state to disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(f"{path.suffix}.tmp.{os.getpid()}")
    tmp_path.write_text(
        json.dumps(state.to_dict(), sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp_path, path)


__all__ = [
    "AllocationHistoryEntry",
    "BudgetOverrunRecord",
    "EpicAllocationChoice",
    "EpicQueueMode",
    "EpicQueuePolicy",
    "EpicQueueSelection",
    "EpicSelectionStatus",
    "EpicSkippedCandidate",
    "MultiEpicSchedulerState",
    "ParentRuntimeState",
    "SafePauseEvidence",
    "SharedBudgetSnapshot",
    "load_scheduler_state",
    "reconcile_scheduler_state",
    "save_scheduler_state",
    "select_next_epic",
    "select_next_epic_for_allocation",
]
