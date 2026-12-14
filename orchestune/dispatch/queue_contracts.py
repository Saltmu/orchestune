"""L0 pure contracts and selection logic for the EPIC queue."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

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


__all__ = [
    "EpicQueueMode",
    "EpicQueuePolicy",
    "EpicQueueSelection",
    "EpicSelectionStatus",
    "EpicSkippedCandidate",
    "select_next_epic",
]
