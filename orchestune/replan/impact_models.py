"""Pure L0 DTO contracts for replan impact analysis and evidence (#2583)."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any

IMPACT_REPORT_SCHEMA_VERSION = "replan-impact-v1"


class ImpactClassification(str, Enum):
    """Disposition assigned to a subtask during replan impact analysis."""

    KEEP = "keep"
    MODIFY = "modify"
    ADD = "add"
    RETIRE_CANDIDATE = "retire_candidate"
    NEEDS_REVIEW = "needs_review"


def _require_non_empty_text(value: object, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"{field_name} must be a non-empty, trimmed string")
    return value


def _optional_non_empty_text(value: object, *, field_name: str) -> str | None:
    if value is None:
        return None
    return _require_non_empty_text(value, field_name=field_name)


def _require_positive_int(value: object, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field_name} must be a positive integer")
    return value


def _optional_positive_int(value: object, *, field_name: str) -> int | None:
    if value is None:
        return None
    return _require_positive_int(value, field_name=field_name)


def _normalize_issue_numbers(
    values: Iterable[int], *, field_name: str
) -> tuple[int, ...]:
    items = [
        _require_positive_int(value, field_name=field_name) for value in tuple(values)
    ]
    return tuple(sorted(set(items)))


def _normalize_unique_sorted_texts(
    values: Iterable[str], *, field_name: str
) -> tuple[str, ...]:
    items = [
        _require_non_empty_text(value, field_name=field_name) for value in tuple(values)
    ]
    return tuple(sorted(set(items)))


def _normalize_ordered_texts(
    values: Iterable[str], *, field_name: str
) -> tuple[str, ...]:
    raw = tuple(values)
    for item in raw:
        if not isinstance(item, str):
            raise ValueError(f"{field_name} must contain strings")
    return raw


def _normalize_edges(
    edges: Iterable[tuple[str, str]], *, field_name: str
) -> tuple[tuple[str, str], ...]:
    normalized: set[tuple[str, str]] = set()
    for edge in tuple(edges):
        if not isinstance(edge, tuple | list) or len(edge) != 2:
            raise ValueError(
                f"{field_name} entries must be (prerequisite_id, dependent_id) pairs"
            )
        src = _require_non_empty_text(edge[0], field_name=f"{field_name} prerequisite")
        dst = _require_non_empty_text(edge[1], field_name=f"{field_name} dependent")
        normalized.add((src, dst))
    return tuple(sorted(normalized))


def _validate_item_ids(
    classification: ImpactClassification,
    old_id: str | None,
    new_id: str | None,
) -> None:
    if old_id is None and new_id is None:
        raise ValueError("at least one of old_id or new_id must be provided")
    if classification is ImpactClassification.ADD and (
        old_id is not None or new_id is None
    ):
        raise ValueError("add items must have new_id only (old_id must be None)")
    if classification is ImpactClassification.KEEP and (
        old_id is None or new_id is None
    ):
        raise ValueError("keep items must have both old_id and new_id")
    if classification is ImpactClassification.RETIRE_CANDIDATE and (
        old_id is None or new_id is not None
    ):
        raise ValueError(
            "retire_candidate items must have old_id only (new_id must be None)"
        )


def _canonical_json(payload: object) -> str:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


@dataclass(frozen=True)
class PrObservation:
    """Immutable observation of a pull request relevant to impact analysis."""

    pr_number: int
    state: str
    linked_issue_numbers: tuple[int, ...] = ()
    head_sha: str | None = None
    merge_commit_oid: str | None = None
    changed_files: tuple[str, ...] = ()
    complete: bool = True

    def __post_init__(self) -> None:
        _require_positive_int(self.pr_number, field_name="pr_number")
        _require_non_empty_text(self.state, field_name="state")
        _optional_non_empty_text(self.head_sha, field_name="head_sha")
        _optional_non_empty_text(self.merge_commit_oid, field_name="merge_commit_oid")
        if not isinstance(self.complete, bool):
            raise TypeError("complete must be a bool")
        object.__setattr__(
            self,
            "linked_issue_numbers",
            _normalize_issue_numbers(
                self.linked_issue_numbers, field_name="linked_issue_numbers"
            ),
        )
        object.__setattr__(
            self,
            "changed_files",
            _normalize_unique_sorted_texts(
                self.changed_files, field_name="changed_files"
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "pr_number": self.pr_number,
            "state": self.state,
            "linked_issue_numbers": list(self.linked_issue_numbers),
            "head_sha": self.head_sha,
            "merge_commit_oid": self.merge_commit_oid,
            "changed_files": list(self.changed_files),
            "complete": self.complete,
        }


@dataclass(frozen=True)
class ClaimObservation:
    """Immutable observation of a claim or remote lease held on an Issue."""

    issue_number: int
    source: str
    claim_id: str | None
    owner_id: str | None
    stage: str
    lease_generation: int | None

    def __post_init__(self) -> None:
        _require_positive_int(self.issue_number, field_name="issue_number")
        _require_non_empty_text(self.source, field_name="source")
        _optional_non_empty_text(self.claim_id, field_name="claim_id")
        _optional_non_empty_text(self.owner_id, field_name="owner_id")
        _require_non_empty_text(self.stage, field_name="stage")
        if self.lease_generation is not None and (
            isinstance(self.lease_generation, bool)
            or not isinstance(self.lease_generation, int)
            or self.lease_generation < 0
        ):
            raise ValueError("lease_generation must be a non-negative integer or None")

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue_number": self.issue_number,
            "source": self.source,
            "claim_id": self.claim_id,
            "owner_id": self.owner_id,
            "stage": self.stage,
            "lease_generation": self.lease_generation,
        }


@dataclass(frozen=True)
class RequirementDiff:
    """Order-preserving requirement diff for a parent Issue or subtask."""

    subject_id: str
    before: tuple[str, ...]
    after: tuple[str, ...]
    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    has_evidence: bool = True

    def __post_init__(self) -> None:
        _require_non_empty_text(self.subject_id, field_name="subject_id")
        if not isinstance(self.has_evidence, bool):
            raise TypeError("has_evidence must be a bool")
        object.__setattr__(
            self, "before", _normalize_ordered_texts(self.before, field_name="before")
        )
        object.__setattr__(
            self, "after", _normalize_ordered_texts(self.after, field_name="after")
        )
        object.__setattr__(
            self, "added", _normalize_ordered_texts(self.added, field_name="added")
        )
        object.__setattr__(
            self,
            "removed",
            _normalize_ordered_texts(self.removed, field_name="removed"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "subject_id": self.subject_id,
            "before": list(self.before),
            "after": list(self.after),
            "added": list(self.added),
            "removed": list(self.removed),
            "has_evidence": self.has_evidence,
        }


@dataclass(frozen=True)
class EdgeDiff:
    """Dependency edge diff using canonical (prerequisite_id, dependent_id) pairs."""

    added: tuple[tuple[str, str], ...] = ()
    removed: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "added", _normalize_edges(self.added, field_name="added")
        )
        object.__setattr__(
            self, "removed", _normalize_edges(self.removed, field_name="removed")
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "added": [list(edge) for edge in self.added],
            "removed": [list(edge) for edge in self.removed],
        }


@dataclass(frozen=True)
class OldSubtaskObservation:
    """Immutable snapshot of an existing old-generation subtask Issue."""

    subtask_id: str
    issue_number: int
    state: str
    status_labels: tuple[str, ...] = ()
    dependency_issue_numbers: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        _require_non_empty_text(self.subtask_id, field_name="subtask_id")
        _require_positive_int(self.issue_number, field_name="issue_number")
        _require_non_empty_text(self.state, field_name="state")
        object.__setattr__(
            self,
            "status_labels",
            _normalize_unique_sorted_texts(
                self.status_labels, field_name="status_labels"
            ),
        )
        object.__setattr__(
            self,
            "dependency_issue_numbers",
            _normalize_issue_numbers(
                self.dependency_issue_numbers, field_name="dependency_issue_numbers"
            ),
        )


def _normalize_old_subtasks(
    values: Iterable[OldSubtaskObservation],
) -> tuple[OldSubtaskObservation, ...]:
    old_subtasks = tuple(values)
    if any(not isinstance(item, OldSubtaskObservation) for item in old_subtasks):
        raise TypeError("old_subtasks must contain OldSubtaskObservation values")
    return tuple(
        sorted(old_subtasks, key=lambda item: (item.subtask_id, item.issue_number))
    )


def _normalize_id_issue_mapping(
    values: Iterable[tuple[str, int]],
) -> tuple[tuple[str, int], ...]:
    return tuple(
        sorted(
            {
                (
                    _require_non_empty_text(
                        subtask_id, field_name="old_id_to_issue_number key"
                    ),
                    _require_positive_int(
                        issue_number, field_name="old_id_to_issue_number value"
                    ),
                )
                for subtask_id, issue_number in tuple(values)
            }
        )
    )


def _normalize_optional_prs(
    values: Iterable[PrObservation] | None,
) -> tuple[PrObservation, ...] | None:
    if values is None:
        return None
    prs = tuple(values)
    if any(not isinstance(item, PrObservation) for item in prs):
        raise TypeError("prs must contain PrObservation values or be None")
    return tuple(sorted(prs, key=lambda item: item.pr_number))


def _normalize_optional_claims(
    values: Iterable[ClaimObservation] | None,
) -> tuple[ClaimObservation, ...] | None:
    if values is None:
        return None
    claims = tuple(values)
    if any(not isinstance(item, ClaimObservation) for item in claims):
        raise TypeError("claims must contain ClaimObservation values or be None")
    return tuple(
        sorted(
            claims,
            key=lambda item: (item.issue_number, item.source, item.claim_id or ""),
        )
    )


@dataclass(frozen=True)
class ImpactEvidence:
    """Aggregated read-only observations supplied to replan impact analysis.

    `prs=None` and `claims=None` represent unobserved data, whereas `()` means
    the source was observed and confirmed empty.
    """

    parent_before_requirements: tuple[str, ...] = ()
    parent_after_requirements: tuple[str, ...] = ()
    old_subtasks: tuple[OldSubtaskObservation, ...] = ()
    old_id_to_issue_number: tuple[tuple[str, int], ...] = ()
    prs: tuple[PrObservation, ...] | None = None
    claims: tuple[ClaimObservation, ...] | None = None
    observation_errors: tuple[str, ...] = ()
    old_plan_missing_reason: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "parent_before_requirements",
            _normalize_ordered_texts(
                self.parent_before_requirements,
                field_name="parent_before_requirements",
            ),
        )
        object.__setattr__(
            self,
            "parent_after_requirements",
            _normalize_ordered_texts(
                self.parent_after_requirements,
                field_name="parent_after_requirements",
            ),
        )
        object.__setattr__(
            self, "old_subtasks", _normalize_old_subtasks(self.old_subtasks)
        )
        object.__setattr__(
            self,
            "old_id_to_issue_number",
            _normalize_id_issue_mapping(self.old_id_to_issue_number),
        )
        object.__setattr__(self, "prs", _normalize_optional_prs(self.prs))
        object.__setattr__(self, "claims", _normalize_optional_claims(self.claims))
        object.__setattr__(
            self,
            "observation_errors",
            _normalize_unique_sorted_texts(
                self.observation_errors, field_name="observation_errors"
            ),
        )
        _optional_non_empty_text(
            self.old_plan_missing_reason, field_name="old_plan_missing_reason"
        )


@dataclass(frozen=True)
class ImpactItem:
    """Impact classification and rationale for one old/new subtask pairing."""

    old_id: str | None
    new_id: str | None
    old_issue_number: int | None
    new_issue_number: int | None
    classification: ImpactClassification
    reason_code: str
    reason_message: str
    evidence_pr_numbers: tuple[int, ...] = ()
    requirement_diff: RequirementDiff | None = None
    propagated_from_ids: tuple[str, ...] = ()
    revalidate_targets: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.classification, ImpactClassification):
            object.__setattr__(
                self, "classification", ImpactClassification(self.classification)
            )
        old_id = _optional_non_empty_text(self.old_id, field_name="old_id")
        new_id = _optional_non_empty_text(self.new_id, field_name="new_id")
        _validate_item_ids(self.classification, old_id, new_id)
        old_num = _optional_positive_int(
            self.old_issue_number, field_name="old_issue_number"
        )
        new_num = _optional_positive_int(
            self.new_issue_number, field_name="new_issue_number"
        )
        if self.classification is ImpactClassification.KEEP and new_num is None:
            new_num = old_num
        _require_non_empty_text(self.reason_code, field_name="reason_code")
        _require_non_empty_text(self.reason_message, field_name="reason_message")
        if self.requirement_diff is not None and not isinstance(
            self.requirement_diff, RequirementDiff
        ):
            raise TypeError("requirement_diff must be a RequirementDiff or None")
        object.__setattr__(self, "new_issue_number", new_num)
        object.__setattr__(
            self,
            "evidence_pr_numbers",
            _normalize_issue_numbers(
                self.evidence_pr_numbers, field_name="evidence_pr_numbers"
            ),
        )
        object.__setattr__(
            self,
            "propagated_from_ids",
            _normalize_unique_sorted_texts(
                self.propagated_from_ids, field_name="propagated_from_ids"
            ),
        )
        object.__setattr__(
            self,
            "revalidate_targets",
            _normalize_unique_sorted_texts(
                self.revalidate_targets, field_name="revalidate_targets"
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "old_id": self.old_id,
            "new_id": self.new_id,
            "old_issue_number": self.old_issue_number,
            "new_issue_number": self.new_issue_number,
            "classification": self.classification.value,
            "reason_code": self.reason_code,
            "reason_message": self.reason_message,
            "evidence_pr_numbers": list(self.evidence_pr_numbers),
            "requirement_diff": (
                self.requirement_diff.to_dict()
                if self.requirement_diff is not None
                else None
            ),
            "propagated_from_ids": list(self.propagated_from_ids),
            "revalidate_targets": list(self.revalidate_targets),
        }


@dataclass(frozen=True)
class ImpactReport:
    """Versioned, deterministic impact-analysis report for a replan preview."""

    items: tuple[ImpactItem, ...]
    parent_requirement_diff: RequirementDiff
    edge_diff: EdgeDiff
    revalidate_targets: tuple[str, ...] = ()
    blocking_reasons: tuple[str, ...] = ()
    schema_version: str = IMPACT_REPORT_SCHEMA_VERSION

    def __post_init__(self) -> None:
        _require_non_empty_text(self.schema_version, field_name="schema_version")
        if not isinstance(self.parent_requirement_diff, RequirementDiff):
            raise TypeError("parent_requirement_diff must be a RequirementDiff")
        if not isinstance(self.edge_diff, EdgeDiff):
            raise TypeError("edge_diff must be an EdgeDiff")
        items = tuple(self.items)
        if any(not isinstance(item, ImpactItem) for item in items):
            raise TypeError("items must contain ImpactItem values")
        object.__setattr__(
            self,
            "items",
            tuple(
                sorted(
                    items,
                    key=lambda item: (
                        item.old_id or "",
                        item.new_id or "",
                        item.old_issue_number or 0,
                        item.new_issue_number or 0,
                        item.classification.value,
                    ),
                )
            ),
        )
        object.__setattr__(
            self,
            "revalidate_targets",
            _normalize_unique_sorted_texts(
                self.revalidate_targets, field_name="revalidate_targets"
            ),
        )
        object.__setattr__(
            self,
            "blocking_reasons",
            _normalize_unique_sorted_texts(
                self.blocking_reasons, field_name="blocking_reasons"
            ),
        )

    @property
    def applicable(self) -> bool:
        """Return False when any item needs review or any blocker is recorded."""
        if self.blocking_reasons:
            return False
        return not any(
            item.classification is ImpactClassification.NEEDS_REVIEW
            for item in self.items
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "applicable": self.applicable,
            "items": [item.to_dict() for item in self.items],
            "parent_requirement_diff": self.parent_requirement_diff.to_dict(),
            "edge_diff": self.edge_diff.to_dict(),
            "revalidate_targets": list(self.revalidate_targets),
            "blocking_reasons": list(self.blocking_reasons),
        }

    def to_canonical_json(self) -> str:
        return _canonical_json(self.to_dict())

    def canonical_hash(self) -> str:
        return hashlib.sha256(self.to_canonical_json().encode("utf-8")).hexdigest()


def propagate_impact_paths(
    seeds: Iterable[str],
    *,
    dag_edges: Iterable[tuple[str, str]] = (),
    seed_contracts: Mapping[str, Iterable[str]] | None = None,
    contract_consumers_by_contract: Mapping[str, Iterable[str]] | None = None,
    runtime_conflict_edges: Iterable[tuple[str, str]] = (),
) -> dict[str, tuple[tuple[str, ...], ...]]:
    """Compute deterministic, cycle-safe BFS propagation paths from seed nodes.

    Shared pure L0 helper reused by both #2539 replan impact analysis and #2616
    cross-EPIC runtime conflict propagation. Never mutates caller edge inputs.
    """
    adj: dict[str, set[str]] = defaultdict(set)
    for src, dst in dag_edges:
        adj[src].add(dst)
    for src, dst in runtime_conflict_edges:
        adj[src].add(dst)

    consumers_map: dict[str, set[str]] = {
        k: set(v) for k, v in (contract_consumers_by_contract or {}).items()
    }
    seed_contracts_map: dict[str, set[str]] = {
        k: set(v) for k, v in (seed_contracts or {}).items()
    }
    paths_by_target: dict[str, set[tuple[str, ...]]] = defaultdict(set)

    for seed in sorted(set(seeds)):
        visited: set[str] = {seed}
        queue: deque[tuple[str, tuple[str, ...]]] = deque()
        for contract in sorted(seed_contracts_map.get(seed, ())):
            for consumer in sorted(consumers_map.get(contract, ())):
                if consumer not in visited:
                    visited.add(consumer)
                    path: tuple[str, ...] = (seed, consumer)
                    paths_by_target[consumer].add(path)
                    queue.append((consumer, path))
        queue.appendleft((seed, (seed,)))
        while queue:
            current, path = queue.popleft()
            for nxt in sorted(adj.get(current, ())):
                if nxt not in visited:
                    visited.add(nxt)
                    nxt_path = (*path, nxt)
                    paths_by_target[nxt].add(nxt_path)
                    queue.append((nxt, nxt_path))

    return {
        node_id: tuple(sorted(paths))
        for node_id, paths in sorted(paths_by_target.items())
    }


__all__ = [
    "IMPACT_REPORT_SCHEMA_VERSION",
    "ClaimObservation",
    "EdgeDiff",
    "ImpactClassification",
    "ImpactEvidence",
    "ImpactItem",
    "ImpactReport",
    "OldSubtaskObservation",
    "PrObservation",
    "RequirementDiff",
    "propagate_impact_paths",
]
