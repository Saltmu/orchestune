"""Order-plan value types for cross-EPIC merge ordering (C4 / C4b)."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum


class ConflictOrderAction(StrEnum):
    """Resolution action assigned to a parent EPIC by C4 ordering rules."""

    PROCEED_FIRST = "proceed_first"
    WAIT_FOR_PREDECESSOR = "wait_for_predecessor"
    HOLD_HUMAN_REVIEW = "hold_human_review"
    HOLD_UNKNOWN = "hold_unknown"
    CONTINUE_INDEPENDENT = "continue_independent"
    INVALIDATED_RE_EVALUATE = "invalidated_re_evaluate"


class ConflictGroupKind(StrEnum):
    """Structural classification of a connected parent conflict group."""

    INDEPENDENT = "independent"
    WW_CONFLICT = "w_w_conflict"
    DIRECTED_DEPENDENCY = "directed_dependency"
    MUTUAL_DEPENDENCY = "mutual_dependency"
    UNKNOWN_SCOPE = "unknown_scope"


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderSelectionGeneration:
    """Pinned generation snapshot under which an order plan was computed."""

    comparison_main_sha: str
    publication_generation: int | None
    expected_set_digest: str | None
    graph_digest: str
    parent_head_shas: tuple[tuple[int, str], ...]

    def normalized(self) -> OrderSelectionGeneration:
        """Return a copy with ``parent_head_shas`` sorted by parent issue number."""
        return replace(
            self,
            parent_head_shas=tuple(sorted(self.parent_head_shas)),
        )

    def missing_required_reason(self, *, prefix: str = "current") -> str | None:
        """Return a machine-readable reason if any required generation field is missing."""
        if not self.comparison_main_sha or not self.comparison_main_sha.strip():
            return f"{prefix}_main_sha_missing"
        if self.publication_generation is None:
            return f"{prefix}_publication_generation_missing"
        if not self.expected_set_digest or not self.expected_set_digest.strip():
            return f"{prefix}_expected_set_digest_missing"
        if not self.graph_digest or not self.graph_digest.strip():
            return f"{prefix}_graph_digest_missing"
        seen_parents: set[int] = set()
        for parent_issue, head_sha in self.parent_head_shas:
            if not head_sha or not head_sha.strip():
                return f"{prefix}_parent_head_sha_missing"
            if parent_issue in seen_parents:
                return f"{prefix}_parent_head_shas_duplicate"
            seen_parents.add(parent_issue)
        return None

    def compare(self, current: OrderSelectionGeneration) -> tuple[bool, str | None]:
        """Compare this pinned generation against ``current`` with fixed precedence."""
        if self.comparison_main_sha != current.comparison_main_sha:
            return (True, "main_sha_changed")
        if self.publication_generation != current.publication_generation:
            return (True, "publication_generation_changed")
        if self.expected_set_digest != current.expected_set_digest:
            return (True, "expected_set_digest_changed")
        if self.graph_digest != current.graph_digest:
            return (True, "graph_digest_changed")
        if tuple(sorted(self.parent_head_shas)) != tuple(
            sorted(current.parent_head_shas)
        ):
            return (True, "parent_head_sha_changed")
        return (False, None)


ORDER_PLAN_DIGEST_VERSION = 2


@dataclass(frozen=True, slots=True, kw_only=True)
class EpicOrderDecision:
    """Order decision and rationale for one parent EPIC."""

    parent_issue_number: int
    action: ConflictOrderAction
    reason: str
    group_kind: ConflictGroupKind
    predecessor_parent_issue_numbers: tuple[int, ...]
    ww_unresolved: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class ConflictGroupPlan:
    """Ordering result for one connected conflict group."""

    group_id: str
    kind: ConflictGroupKind
    parent_issue_numbers: tuple[int, ...]
    sccs: tuple[tuple[int, ...], ...]
    ordered_parents: tuple[int, ...]
    ww_pairs: tuple[tuple[int, int], ...]
    ww_unresolved: bool
    decisions: tuple[EpicOrderDecision, ...]
    reason: str


@dataclass(frozen=True, slots=True, kw_only=True)
class CrossEpicOrderPlan:
    """Sealed, deterministic cross-EPIC merge ordering plan (C4)."""

    selection_generation: OrderSelectionGeneration
    groups: tuple[ConflictGroupPlan, ...]
    decisions: tuple[EpicOrderDecision, ...]
    independent_parents: tuple[int, ...]
    held_parents: tuple[int, ...]
    selection_digest: str
    plan_invalidated: bool = False
    invalidation_reason: str | None = None
    digest_version: int = ORDER_PLAN_DIGEST_VERSION
