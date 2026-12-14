"""L2 eligible EPIC board discovery and ranking for `claim --next --any-parent`."""

from __future__ import annotations

import subprocess
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from orchestune.claim.contracts import (
    ClaimFailure,
    ClaimFailureReason,
    ClaimOutcome,
    SkipSummaryEntry,
)
from orchestune.claim.distributed_footprint import (
    ActiveOccupancy,
    DistributedOccupancySnapshot,
    OccupancySource,
    find_distributed_conflicts,
)
from orchestune.dag.contracts import is_contract_writer
from orchestune.dependencies.assessment import (
    DependencyAssessment,
    assess_dependencies,
)
from orchestune.dependencies.policy import has_pending_dependencies
from orchestune.dependencies.resolution import resolve_task_dependencies
from orchestune.footprint_paths import canonicalize_footprint
from orchestune.forge import ForgeError
from orchestune.infra import git_cli
from orchestune.issue_parsing import (
    BASE_PRIORITY,
    is_epic_issue,
    parse_task_from_issue,
)
from orchestune.labels import EPIC_LABEL, NOT_NEEDED_REVIEW_PENDING, StatusLabel
from orchestune.models import IssueRecord, Task
from orchestune.task_metadata import TaskMetadata

EPIC_HOLD_LABELS: frozenset[str] = frozenset(
    {
        StatusLabel.BLOCKED_HUMAN_REVIEW,
        StatusLabel.EXTERNAL_LOCK,
        StatusLabel.MANUAL_MERGE_REQUIRED,
        StatusLabel.BLOCKED,
    }
)

_PRIORITY_ORDER: dict[str, int] = {"high": 0, "medium": 1, "low": 2}


@dataclass(frozen=True, slots=True)
class EpicCandidate:
    """An eligible parent EPIC issue discovered on the repository board."""

    issue: IssueRecord
    number: int
    priority: str
    labels: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class EpicDiscoveryResult:
    """Result of Fail-Closed EPIC board discovery and deterministic ranking."""

    epics: tuple[EpicCandidate, ...]
    skips: tuple[SkipSummaryEntry, ...]


@dataclass(frozen=True, slots=True)
class EpicBoardQuery:
    """Options for `--any-parent` EPIC board discovery in `claim_next_task`."""

    any_parent: bool = False
    parent_labels: Sequence[str] = ()


def extract_epic_priority(labels: Sequence[str]) -> str:
    """Extract canonical priority (`high|medium|low`, default `medium`) from labels."""
    priority = "medium"
    for label in labels:
        if label.startswith("priority:"):
            candidate = label.split(":", 1)[1]
            if candidate in BASE_PRIORITY:
                priority = candidate
            else:
                return "medium"
    return priority


def epic_priority_order(priority: str) -> int:
    """Return deterministic sort key for an EPIC priority string."""
    return _PRIORITY_ORDER.get(priority.lower(), 1)


def _has_open_or_unresolvable_blocker(
    issue: IssueRecord,
    forge: Any,
    blocker_cache: dict[int, IssueRecord | None],
) -> str | None:
    for blocker_num in issue.blocked_by:
        if blocker_num not in blocker_cache:
            try:
                blocker_cache[blocker_num] = forge.get_issue(blocker_num)
            except (ForgeError, subprocess.SubprocessError, OSError):
                return f"unresolvable blocker #{blocker_num}"
        blocker = blocker_cache[blocker_num]
        if blocker is None:
            return f"unresolvable blocker #{blocker_num}"
        if blocker.state.upper() == "OPEN":
            return f"blocked by open #{blocker_num}"
    return None


@dataclass(frozen=True)
class AnyParentRankingContext:
    epic_priority_by_parent: Mapping[int, str]
    in_progress_parents: frozenset[int]

    @property
    def extra_known_parents(self) -> frozenset[int]:
        return frozenset(self.epic_priority_by_parent)


def discover_eligible_epics(
    forge: Any,
    *,
    parent_labels: Sequence[str] = (),
    in_progress_parents: Collection[int] = (),
) -> EpicDiscoveryResult:
    """Discover open, unblocked, unheld EPIC issues and rank them deterministically."""
    raw_epics = forge.list_issues_by_label(EPIC_LABEL, state="open")
    required_labels = tuple(lbl for lbl in parent_labels if lbl)
    blocker_cache: dict[int, IssueRecord | None] = {}
    eligible: list[EpicCandidate] = []
    skips: list[SkipSummaryEntry] = []

    for issue in raw_epics:
        if issue.state.upper() != "OPEN":
            skips.append(SkipSummaryEntry(issue.number, "epic_not_open"))
            continue
        if not is_epic_issue(issue):
            skips.append(SkipSummaryEntry(issue.number, "not_epic_issue"))
            continue
        held = sorted(set(issue.labels) & EPIC_HOLD_LABELS)
        if held:
            skips.append(SkipSummaryEntry(issue.number, "epic_held", ", ".join(held)))
            continue
        if required_labels:
            missing = [lbl for lbl in required_labels if lbl not in issue.labels]
            if missing:
                skips.append(
                    SkipSummaryEntry(
                        issue.number, "parent_label_mismatch", ", ".join(missing)
                    )
                )
                continue
        blocker_reason = _has_open_or_unresolvable_blocker(issue, forge, blocker_cache)
        if blocker_reason is not None:
            skips.append(SkipSummaryEntry(issue.number, "epic_blocked", blocker_reason))
            continue
        eligible.append(
            EpicCandidate(
                issue=issue,
                number=issue.number,
                priority=extract_epic_priority(issue.labels),
                labels=tuple(issue.labels),
            )
        )

    eligible.sort(key=lambda e: _parent_rank(e.number, e.priority, in_progress_parents))
    return EpicDiscoveryResult(epics=tuple(eligible), skips=tuple(skips))


def _parent_rank(
    number: int, priority: str, started: Collection[int]
) -> tuple[int, int, int]:
    return int(number not in started), epic_priority_order(priority), number


def any_parent_rank_key(
    task: TaskMetadata,
    epic_priority_by_parent: Mapping[int, str] | None,
    in_progress_parents: Collection[int] = (),
) -> tuple[int, int, int, int, int, str, int]:
    """Deterministic cross-EPIC rank key: started -> parent prio -> parent # -> child prio -> risk -> created_at -> #."""
    parent_num = task.parent_number or 0
    parent_priority = (epic_priority_by_parent or {}).get(parent_num, "medium")
    prio = _PRIORITY_ORDER.get(task.priority.lower(), 1)
    risk_order = 0 if task.risk else 1
    return (
        *_parent_rank(parent_num, parent_priority, in_progress_parents),
        prio,
        risk_order,
        task.created_at,
        task.issue_number,
    )


def _forge_unavailable(message: str) -> ClaimOutcome:
    return ClaimOutcome(
        success=False,
        issue_number=0,
        failure=ClaimFailure(ClaimFailureReason.FORGE_UNAVAILABLE, message),
    )


def _gather_epic_sub_issues(
    forge: Any,
    epics: tuple[EpicCandidate, ...],
    skips: tuple[SkipSummaryEntry, ...],
) -> tuple[list[Any], dict[int, int], ClaimOutcome | None]:
    candidate_issues: list[Any] = []
    seen_numbers: set[int] = set()
    sub_issue_parent_map: dict[int, int] = {}
    for epic in epics:
        try:
            children = forge.list_sub_issues(epic.number)
        except (ForgeError, subprocess.SubprocessError, OSError) as exc:
            return (
                [],
                {},
                _forge_unavailable(
                    f"Failed to list sub-issues for EPIC #{epic.number}: {exc}"
                ),
            )
        for child in children:
            if child.number == epic.number or child.number in seen_numbers:
                continue
            seen_numbers.add(child.number)
            sub_issue_parent_map[child.number] = epic.number
            candidate_issues.append(child)
    del skips
    return candidate_issues, sub_issue_parent_map, None


def _started_parents(repository_root: Path | None) -> frozenset[int] | ClaimOutcome:
    if repository_root is None:
        return frozenset()
    try:
        return git_cli.list_remote_parent_branch_numbers(repository_root)
    except (git_cli.RemoteRefReadError, OSError):
        return ClaimOutcome(
            success=False,
            issue_number=0,
            failure=ClaimFailure(
                ClaimFailureReason.GIT_FETCH_FAILED,
                "Failed to read remote parent branches",
            ),
        )


def collect_any_parent_candidates(
    forge: Any,
    parent_labels: Sequence[str],
    *,
    repository_root: Path | None = None,
) -> tuple[
    list[Any],
    dict[int, int],
    AnyParentRankingContext | None,
    tuple[SkipSummaryEntry, ...],
    ClaimOutcome | None,
]:
    """Discover eligible EPICs and gather their sub-issues Fail-Closed."""
    started = _started_parents(repository_root)
    if isinstance(started, ClaimOutcome):
        return [], {}, None, (), started
    try:
        discovery = discover_eligible_epics(
            forge, parent_labels=parent_labels, in_progress_parents=started
        )
    except (ForgeError, subprocess.SubprocessError, OSError) as exc:
        err = _forge_unavailable(f"Failed to discover eligible EPICs: {exc}")
        return [], {}, None, (), err
    if not discovery.epics:
        no_epic = ClaimOutcome(
            success=False,
            issue_number=0,
            skips=discovery.skips,
            failure=ClaimFailure(
                ClaimFailureReason.NO_ELIGIBLE_TASK, "No eligible EPICs found."
            ),
        )
        return [], {}, None, discovery.skips, no_epic
    epic_priority_by_parent = {epic.number: epic.priority for epic in discovery.epics}
    candidate_issues, sub_issue_parent_map, gather_err = _gather_epic_sub_issues(
        forge, discovery.epics, discovery.skips
    )
    if gather_err is not None:
        return [], {}, None, discovery.skips, gather_err
    return (
        candidate_issues,
        sub_issue_parent_map,
        AnyParentRankingContext(MappingProxyType(epic_priority_by_parent), started),
        discovery.skips,
        None,
    )


def rank_any_parent_candidates(
    eligible: Sequence[TaskMetadata],
    epic_priority_by_parent: Mapping[int, str] | None,
    in_progress_parents: Collection[int] = (),
) -> tuple[tuple[TaskMetadata, ...], str]:
    """Sort eligible tasks across EPICs and format the selection reason."""
    prio_map = epic_priority_by_parent or {}
    ranked = tuple(
        sorted(
            eligible,
            key=lambda t: any_parent_rank_key(t, prio_map, in_progress_parents),
        )
    )
    selected = ranked[0]
    parent_prio = prio_map.get(selected.parent_number or 0)
    parent_tag = (
        f"parent=#{selected.parent_number} ({parent_prio})"
        if parent_prio is not None
        else f"parent=#{selected.parent_number}"
    )
    if selected.parent_number in in_progress_parents:
        parent_tag += ", in_progress=true"
    return ranked, f"{parent_tag}, priority={selected.priority}"


def _format_occupancy_conflict(
    task: TaskMetadata,
    occ: ActiveOccupancy,
    candidate_footprint: set[str],
    candidate_is_writer: bool,
) -> str:
    if occ.is_unparseable_lease:
        return (
            f"unparseable remote lease (#{occ.issue_number})"
            if occ.issue_number > 0
            else "unparseable remote lease"
        )
    holder = f"#{occ.issue_number}"
    if occ.worker_id:
        holder += f" (worker={occ.worker_id})"
    if (
        occ.issue_number == task.issue_number
        and occ.source is OccupancySource.REMOTE_LEASE
    ):
        return f"{holder}: self lease"
    reasons: list[str] = []
    if occ.is_repository_reservation or not candidate_footprint:
        reasons.append("repository reservation")
    else:
        overlap_paths = sorted(candidate_footprint & set(occ.footprint))
        if overlap_paths:
            reasons.append(", ".join(overlap_paths))
        if (
            candidate_is_writer
            and occ.writes_shared_contract
            and task.shared_contract is not None
            and task.shared_contract in occ.all_shared_contracts()
        ):
            reasons.append(f"shared_contract={task.shared_contract}")
    return f"{holder}: {'; '.join(reasons)}" if reasons else holder


def _conflict_detail(task: TaskMetadata, conflicts: Sequence[ActiveOccupancy]) -> str:
    candidate_footprint = set(canonicalize_footprint(task.footprint))
    candidate_is_writer = is_contract_writer(task)
    return "; ".join(
        _format_occupancy_conflict(task, occ, candidate_footprint, candidate_is_writer)
        for occ in conflicts
    )


def skip_reason_for_task(
    task: TaskMetadata,
    *,
    distributed: DistributedOccupancySnapshot,
    excluded_issue_numbers: frozenset[int],
    dependency_assessments: Mapping[int, DependencyAssessment] | None,
    known_parents: frozenset[int] = frozenset(),
) -> SkipSummaryEntry | None:
    """Return a SkipSummaryEntry if `task` is currently ineligible, else None."""
    if task.issue_number in excluded_issue_numbers:
        return SkipSummaryEntry(task.issue_number, "excluded")
    if task.issue_number in known_parents:
        return SkipSummaryEntry(task.issue_number, "parent_issue_not_claimable")
    if StatusLabel.IN_PROGRESS in task.status_labels:
        return SkipSummaryEntry(task.issue_number, "already_in_progress")
    if StatusLabel.EXTERNAL_LOCK in task.status_labels:
        return SkipSummaryEntry(task.issue_number, "external_lock")
    if StatusLabel.BLOCKED in task.status_labels:
        return SkipSummaryEntry(task.issue_number, "blocked")
    if StatusLabel.QUEUED not in task.status_labels:
        return SkipSummaryEntry(task.issue_number, "not_queued")
    if dependency_assessments is not None:
        assessment = dependency_assessments.get(task.issue_number)
        if assessment is not None and has_pending_dependencies(assessment):
            return SkipSummaryEntry(task.issue_number, "dependency_unresolved")
    conflicts = find_distributed_conflicts(
        task, distributed, candidate_owner_kind="interactive"
    )
    if conflicts:
        has_direct_remote = any(
            c.source is OccupancySource.REMOTE_LEASE
            and (c.is_unparseable_lease or c.issue_number == task.issue_number)
            for c in conflicts
        )
        has_remote = any(c.source is OccupancySource.REMOTE_LEASE for c in conflicts)
        reason = (
            "remote_lease_held"
            if has_direct_remote
            else (
                "remote_lease_footprint_conflict"
                if has_remote
                else "footprint_conflict"
            )
        )
        return SkipSummaryEntry(
            task.issue_number, reason, _conflict_detail(task, conflicts)
        )
    return None


def resolve_workspace_candidates(
    forge: Any,
    parent_issue_number: int | None,
    any_parent: bool,
    parent_labels: Sequence[str],
    *,
    repository_root: Path | None = None,
) -> tuple[
    list[Any],
    dict[int, int],
    AnyParentRankingContext | None,
    tuple[SkipSummaryEntry, ...],
    ClaimOutcome | None,
]:
    """Resolve candidate issues for single-parent, any-parent, or flat queued mode."""
    if any_parent:
        return collect_any_parent_candidates(
            forge, parent_labels, repository_root=repository_root
        )
    candidates = (
        forge.list_sub_issues(parent_issue_number)
        if parent_issue_number is not None
        else forge.list_issues_by_label(StatusLabel.QUEUED)
    )
    return list(candidates), {}, None, (), None


class _LocalDependencyStateView:
    def __init__(self, tasks_by_issue: Mapping[int, Task]) -> None:
        self._tasks = tasks_by_issue

    def is_effectively_done(self, issue_number: int) -> bool:
        task = self._tasks.get(issue_number)
        if task is None:
            return False
        if NOT_NEEDED_REVIEW_PENDING in task.status_labels:
            return False
        if (
            StatusLabel.NOT_NEEDED in task.status_labels
            or task.issue_state.upper() == "CLOSED"
        ):
            return True
        if task.parent_number is not None:
            return False
        return StatusLabel.DONE in task.status_labels

    def has_changes_requested(self, issue_number: int) -> bool:
        del issue_number
        return False

    def is_ci_passed(self, issue_number: int) -> bool:
        del issue_number
        return False


def build_dependency_assessments(
    raw_tasks_by_issue: Mapping[int, Task],
) -> dict[int, DependencyAssessment]:
    """Assess dependencies for all tasks in `raw_tasks_by_issue`."""
    state_view = _LocalDependencyStateView(raw_tasks_by_issue)
    assessments: dict[int, DependencyAssessment] = {}
    for issue_num, raw_task in raw_tasks_by_issue.items():
        if not raw_task.depends_on and not raw_task.native_depends_on:
            continue
        deps = resolve_task_dependencies(raw_task, raw_tasks_by_issue)
        assessments[issue_num] = assess_dependencies(deps, state_view)
    return assessments


def fetch_missing_native_dependencies(
    raw_by_issue: dict[int, Task],
    forge: Any,
) -> None:
    """Fetch any native `blocked_by` issues not yet present in `raw_by_issue`."""
    for raw_task in list(raw_by_issue.values()):
        for dep_issue in raw_task.native_depends_on:
            if dep_issue not in raw_by_issue:
                raw_by_issue[dep_issue] = parse_task_from_issue(
                    forge.get_issue(dep_issue)
                )
