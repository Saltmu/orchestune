"""Create, reuse, and connect the subtask Issues of a provisioned plan."""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from orchestune.dag.models import ISSUE_SOURCE_ADOPTED, SubTask
from orchestune.forge import IssueForge, RelationshipUnavailableError
from orchestune.issue_parsing import (
    backfill_parent_issue_number,
    effective_parent_number,
    find_children_by_parent,
)
from orchestune.labels import StatusLabel
from orchestune.ledger.status_machine import lifecycle_labels
from orchestune.models import IssueRecord
from orchestune.plan_writer import write_issue_numbers
from orchestune.provisioning.adoption import (
    is_already_adopted,
    upsert_adopted_subtask_metadata,
)
from orchestune.provisioning.rendering import (
    _build_subtask_issue_body,
    _derive_labels,
    _issue_title,
    _subtask_id_from_body,
)


def index_sub_issues_by_subtask_id(
    records: Sequence[IssueRecord],
) -> dict[str, IssueRecord]:
    """Build a pure ``subtask_id -> IssueRecord`` index from observed child records."""
    index: dict[str, IssueRecord] = {}
    for record in records:
        subtask_id = _subtask_id_from_body(record.body)
        if subtask_id:
            index.setdefault(subtask_id, record)
    return index


def _index_sub_issues_by_subtask_id(
    forge: IssueForge, parent_issue_number: int
) -> tuple[dict[str, IssueRecord], bool]:
    result = find_children_by_parent(forge, parent_issue_number)
    return index_sub_issues_by_subtask_id(
        result.issues
    ), result.metadata_search_supported


def _ensure_reused_issue_is_discoverable(
    forge: IssueForge, candidate: IssueRecord, parent_issue_number: int
) -> bool:
    """Ensure a reused Issue remains findable by its provisioning parent.

    A native parent is authoritative over body metadata. When it names a
    different parent, backfilling the body cannot repair discovery, so only a
    later native re-link may correct that state.
    """
    if effective_parent_number(candidate) == parent_issue_number:
        return True
    if candidate.parent and candidate.parent.get("number") is not None:
        return False
    new_body = backfill_parent_issue_number(candidate.body, parent_issue_number)
    if new_body is None:
        return True
    try:
        forge.update_issue_body(candidate.number, new_body)
        return True
    except (RelationshipUnavailableError, AttributeError, NotImplementedError) as error:
        print(
            f"Warning: could not backfill parent_issue_number into #{candidate.number}'s body: {error}",
            file=sys.stderr,
        )
        return False


def _add_missing_adopted_labels(
    forge: IssueForge,
    number: int,
    desired_labels: tuple[str, ...],
    existing_labels: set[str],
    has_lifecycle: bool,
) -> None:
    for label in desired_labels:
        if has_lifecycle and label in (StatusLabel.QUEUED, StatusLabel.BLOCKED):
            continue
        if label not in existing_labels:
            forge.add_label(number, label)


def _adopt_subtask(
    forge: IssueForge,
    subtask: SubTask,
    plan_path: str | Path,
    dependencies_done: dict[str, bool],
    parent_issue_number: int,
) -> tuple[int, bool, bool, bool]:
    number = subtask.issue_number
    if number is None:
        raise ValueError(f"adopted subtask {subtask.id!r} requires issue_number")
    fetched = forge.get_issue(number)
    if fetched is None:
        raise ValueError(f"adopted issue #{number} for {subtask.id!r} was not found")
    all_deps_done = all(dependencies_done.get(dep, False) for dep in subtask.depends_on)
    desired_labels = _derive_labels(subtask, dependencies_done=all_deps_done)
    existing_lifecycle = lifecycle_labels(fetched.labels)
    desired_status = (
        StatusLabel.BLOCKED
        if subtask.depends_on and not all_deps_done
        else StatusLabel.QUEUED
    )
    already = is_already_adopted(fetched.body, subtask, parent_issue_number)
    if not already and existing_lifecycle and desired_status not in existing_lifecycle:
        names = ", ".join(sorted(lbl.value for lbl in existing_lifecycle))
        raise ValueError(
            f"adopted issue #{number} has conflicting lifecycle label(s) ({names}) "
            f"for desired status {desired_status.value}"
        )
    if already:
        _add_missing_adopted_labels(
            forge, number, desired_labels, set(fetched.labels), bool(existing_lifecycle)
        )
        return number, True, StatusLabel.DONE in forge.get_issue_labels(number), True
    new_body = upsert_adopted_subtask_metadata(
        fetched.body, subtask, parent_issue_number
    )
    forge.update_issue_body(number, new_body)
    _add_missing_adopted_labels(
        forge, number, desired_labels, set(fetched.labels), bool(existing_lifecycle)
    )
    write_issue_numbers(plan_path, {subtask.id: number})
    return number, False, False, True


def _provision_subtask(
    forge: IssueForge,
    subtask: SubTask,
    template: str,
    repo_root: Path,
    plan_path: str | Path,
    existing_by_subtask_id: dict[str, IssueRecord],
    dependencies_done: dict[str, bool],
    parent_issue_number: int,
) -> tuple[int, bool, bool, bool]:
    if subtask.issue_source == ISSUE_SOURCE_ADOPTED:
        return _adopt_subtask(
            forge, subtask, plan_path, dependencies_done, parent_issue_number
        )
    number = None
    candidate: IssueRecord | None = None
    if subtask.issue_number is not None:
        fetched = forge.get_issue(subtask.issue_number)
        if fetched is not None and _subtask_id_from_body(fetched.body) == subtask.id:
            number, candidate = subtask.issue_number, fetched
    if (
        number is None
        and (existing := existing_by_subtask_id.get(subtask.id)) is not None
    ):
        number, candidate = existing.number, existing
    if number is not None:
        has_parent_metadata = (
            _ensure_reused_issue_is_discoverable(forge, candidate, parent_issue_number)
            if candidate is not None
            else True
        )
        return (
            number,
            True,
            StatusLabel.DONE in forge.get_issue_labels(number),
            has_parent_metadata,
        )

    all_deps_done = all(dependencies_done.get(dep, False) for dep in subtask.depends_on)
    number = forge.create_issue(
        _issue_title(subtask),
        _build_subtask_issue_body(subtask, template, repo_root, parent_issue_number),
        labels=_derive_labels(subtask, dependencies_done=all_deps_done),
    )
    # Persist before relationship writes: a failed link must be retryable by
    # this stable issue number rather than creating an orphaned duplicate.
    write_issue_numbers(plan_path, {subtask.id: number})
    return number, False, False, True


@dataclass(frozen=True)
class SubtaskLinkPlan:
    """Pure plan for linking a subtask to its parent and dependency Issues."""

    parent_issue_number: int | None
    subtask_id: str
    depends_on: tuple[str, ...]
    resolved_dependencies: tuple[tuple[str, int], ...]
    unresolved_dependencies: tuple[str, ...]


def plan_subtask_relationship_links(
    parent_issue_number: int | None,
    subtask_id: str,
    depends_on: Sequence[str],
    resolved_numbers: Mapping[str, int] | None = None,
) -> SubtaskLinkPlan:
    """Compute parent/dependency relationship link targets without writes."""
    lookup = resolved_numbers or {}
    resolved: list[tuple[str, int]] = []
    unresolved: list[str] = []
    for dependency_id in depends_on:
        dep_num = lookup.get(dependency_id)
        if dep_num is not None:
            resolved.append((dependency_id, dep_num))
        else:
            unresolved.append(dependency_id)
    return SubtaskLinkPlan(
        parent_issue_number=parent_issue_number,
        subtask_id=subtask_id,
        depends_on=tuple(depends_on),
        resolved_dependencies=tuple(resolved),
        unresolved_dependencies=tuple(unresolved),
    )


@dataclass(frozen=True)
class RelationshipLinkResult:
    parent_linked: bool
    unresolved_dependencies: tuple[str, ...]

    @property
    def degraded(self) -> bool:
        return not self.parent_linked or bool(self.unresolved_dependencies)


def _link_subtask_relationships(
    forge: IssueForge,
    parent_issue_number: int,
    issue_number: int,
    depends_on: Sequence[str],
    resolved_numbers: dict[str, int],
) -> RelationshipLinkResult:
    unavailable_errors = (
        RelationshipUnavailableError,
        AttributeError,
        NotImplementedError,
    )
    parent_linked = True
    try:
        forge.add_sub_issue(parent_issue_number, issue_number)
    except unavailable_errors as error:
        parent_linked = False
        print(
            f"Warning: this forge does not support native sub-issue linking; #{issue_number} relies on body metadata for parent #{parent_issue_number} instead: {error}",
            file=sys.stderr,
        )
    except ValueError as error:
        parent_linked = False
        print(
            f"Warning: failed to link parent #{parent_issue_number} for #{issue_number}; relying on body metadata instead: {error}",
            file=sys.stderr,
        )
    link_plan = plan_subtask_relationship_links(
        parent_issue_number, "", depends_on, resolved_numbers
    )
    unresolved: list[str] = list(link_plan.unresolved_dependencies)
    for dependency_id, dep_issue_number in link_plan.resolved_dependencies:
        try:
            forge.set_blocked_by(issue_number, dep_issue_number)
        except unavailable_errors as error:
            unresolved.append(dependency_id)
            print(
                f"Warning: this forge does not support native blocked_by linking; #{issue_number} relies on body depends_on for {dependency_id} (#{dep_issue_number}) instead: {error}",
                file=sys.stderr,
            )
        except ValueError as error:
            unresolved.append(dependency_id)
            print(
                f"Warning: failed to set blocker {dependency_id} (#{dep_issue_number}) for #{issue_number}; relying on body depends_on instead: {error}",
                file=sys.stderr,
            )
    return RelationshipLinkResult(parent_linked, tuple(unresolved))
