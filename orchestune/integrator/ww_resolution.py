"""Ordered-pair W/W conflict resolution evidence matching for merge_policy."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Protocol

from orchestune.read_dependencies.cross_epic_contracts import (
    WWPairScopeKey,
    WWResolutionEvidence,
    compute_conflict_resources_digest,
)
from orchestune.read_dependencies.detection import (
    ConflictGraphV1,
    ConflictRelationKind,
)


class _WWCandidateLike(Protocol):
    @property
    def parent_head_sha(self) -> str: ...

    @property
    def required_review_passed(self) -> bool: ...

    @property
    def required_ci_passed(self) -> bool: ...

    def preconditions_met(self) -> bool: ...

    def effective_viability(self) -> object: ...


def is_ww_conflict_resolved(
    *,
    order_decided: bool,
    git_automerge_succeeded: bool,
    successor_rebased_on_predecessor: bool,
    predecessor_acceptance_verified: bool,
    successor_acceptance_verified: bool,
    shared_contracts_verified: bool,
    required_review_passed: bool,
    required_ci_passed: bool,
) -> bool:
    """§4.4: W/W is resolved only when dual acceptance & gates pass on combined head."""
    _ = git_automerge_succeeded  # Never sufficient on its own.
    return (
        order_decided
        and successor_rebased_on_predecessor
        and predecessor_acceptance_verified
        and successor_acceptance_verified
        and shared_contracts_verified
        and required_review_passed
        and required_ci_passed
    )


def _ww_pair_resources_digest(pred: int, succ: int, graph: ConflictGraphV1) -> str:
    parent_by_node = {n.node_key: n.parent_issue_number for n in graph.nodes}
    pair = {pred, succ}
    resources = [
        edge.resource
        for edge in graph.edges
        if edge.edge_kind is ConflictRelationKind.WW
        and {
            parent_by_node.get(edge.source_node_key),
            parent_by_node.get(edge.target_node_key),
        }
        == pair
    ]
    return compute_conflict_resources_digest(resources)


def _match_ww_resolution(
    scope_key: WWPairScopeKey,
    ww_resolutions: Collection[WWResolutionEvidence],
) -> WWResolutionEvidence | None:
    matches = list(
        dict.fromkeys(ev for ev in ww_resolutions if ev.pair_scope_key() == scope_key)
    )
    return matches[0] if len(matches) == 1 else None


def _is_ww_pair_resolved(
    pred: int,
    succ: int,
    candidates: Mapping[int, _WWCandidateLike],
    graph: ConflictGraphV1,
    ww_resolutions: Collection[WWResolutionEvidence],
    viable_value: object,
) -> bool:
    fa, fb = candidates.get(pred), candidates.get(succ)
    if (
        fa is None
        or fb is None
        or graph.publication_generation is None
        or graph.expected_set_digest is None
        or not (fa.preconditions_met() and fb.preconditions_met())
        or fa.effective_viability() is not viable_value
        or fb.effective_viability() is not viable_value
    ):
        return False
    scope_key: WWPairScopeKey = (
        graph.target.repository,
        graph.target.target_ref,
        pred,
        succ,
        fa.parent_head_sha,
        fb.parent_head_sha,
        graph.comparison_main_sha,
        graph.publication_generation,
        graph.expected_set_digest,
        _ww_pair_resources_digest(pred, succ, graph),
    )
    ev = _match_ww_resolution(scope_key, ww_resolutions)
    if ev is None:
        return False
    return is_ww_conflict_resolved(
        order_decided=True,
        git_automerge_succeeded=False,
        successor_rebased_on_predecessor=(ev.rebased_on_sha == fa.parent_head_sha),
        predecessor_acceptance_verified=ev.predecessor_acceptance_ref is not None,
        successor_acceptance_verified=ev.successor_acceptance_ref is not None,
        shared_contracts_verified=ev.shared_contracts_ref is not None,
        required_review_passed=(
            ev.review_ref is not None
            and fa.required_review_passed
            and fb.required_review_passed
        ),
        required_ci_passed=(
            ev.ci_ref is not None and fa.required_ci_passed and fb.required_ci_passed
        ),
    )


def group_ww_unresolved(
    group_ww: tuple[tuple[int, int], ...],
    ordered: tuple[int, ...],
    candidates: Mapping[int, _WWCandidateLike],
    graph: ConflictGraphV1,
    ww_resolutions: Collection[WWResolutionEvidence],
    *,
    viable_value: object,
) -> bool:
    """Return True if any ordered W/W pair lacks matching, non-conflicting evidence."""
    if not group_ww:
        return False
    order_index = {p: idx for idx, p in enumerate(ordered)}
    for a, b in group_ww:
        if a not in order_index or b not in order_index:
            return True
        pred, succ = (a, b) if order_index[a] < order_index[b] else (b, a)
        if not _is_ww_pair_resolved(
            pred, succ, candidates, graph, ww_resolutions, viable_value
        ):
            return True
    return False
