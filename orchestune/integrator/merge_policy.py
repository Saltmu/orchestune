"""Pure policy decisions for auto-merging child integrations into the parent branch."""

from __future__ import annotations

import subprocess
from collections import defaultdict, deque
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from enum import Enum, StrEnum

from orchestune.infra.git_cli import ConditionalBranchDeletionResult
from orchestune.integrator.ww_resolution import (
    group_ww_unresolved as _group_ww_unresolved,
)
from orchestune.integrator.ww_resolution import (
    is_ww_conflict_resolved,
)
from orchestune.read_dependencies.contracts import canonical_json_sha256
from orchestune.read_dependencies.cross_epic_contracts import (
    CompletenessStatus,
    WWResolutionEvidence,
)
from orchestune.read_dependencies.detection import (
    ConflictGraphV1,
    ConflictRelationKind,
    ScopeCertainty,
    TaskImpactEntry,
)

#: pushが拒否されたことを示すgitの標準的な文言。認証エラーやネットワーク障害等の
#: 他のpush失敗と区別し、実際のnon-fast-forward（CAS拒否）だけを陳腐化として
#: 検知するために使う。"fetch first"は、fetchしていない状態で先に別のpushが
#: 入った場合にgitが出すバリエーション。
CAS_REJECTION_MARKERS = ("non-fast-forward", "[rejected]", "fetch first")

#: 親Issueに付与し、直前サイクルでも親branch pushがnon-fast-forward拒否されて
#: いたことを示すマーカーラベル。#437レビュー対応: このカウントをローカルの
#: state fileへ永続化すると、GitHub Actionsのスケジュール実行ではジョブごとに
#: 新しいランナー（`actions/checkout`）を使うため、ファイルがサイクルをまたいで
#: 残らずリトライ判定が機能しない。GitHub上のラベルという、ランナーをまたいでも
#: 失われない場所に状態を置くことで、この問題自体を発生させない。
PARENT_BRANCH_STALE_LABEL = "integration:parent-branch-stale"


class AutoMergePrecheckOutcome(Enum):
    DRY_RUN_SUCCESS = "dry_run_success"
    PRESERVE_STATUS = "preserve_status"
    PROCEED = "proceed"


class ParentBranchStalenessAction(Enum):
    UNKNOWN = "unknown"
    MARK_STALE = "mark_stale"
    ESCALATE_CONSECUTIVE = "escalate_consecutive"


def evaluate_automerge_preconditions(
    *,
    apply: bool,
    has_failed_tasks: bool,
    has_merged_tasks: bool,
) -> AutoMergePrecheckOutcome:
    """Determine whether auto-merge should proceed, succeed as dry-run, or defer."""
    if not apply:
        return AutoMergePrecheckOutcome.DRY_RUN_SUCCESS
    if has_failed_tasks or not has_merged_tasks:
        return AutoMergePrecheckOutcome.PRESERVE_STATUS
    return AutoMergePrecheckOutcome.PROCEED


def should_skip_child_review_gate(child_review_gate: str) -> bool:
    """Return True when child review gate verification is disabled."""
    return child_review_gate == "off"


def should_escalate_stale_read_gate(
    stale_read_gate: str,
    read_gate_error: str | None,
    detail: str | None,
) -> bool:
    """Return True when a required stale-read gate failure must block auto-merge."""
    return (
        stale_read_gate == "required"
        and bool(read_gate_error)
        and detail == read_gate_error
    )


def is_parent_branch_cas_rejection(error: Exception) -> bool:
    """#437レビュー対応: `error`が実際のnon-fast-forward（CAS）拒否によるpush
    失敗かどうかを判定する。認証エラー・ネットワーク障害・ブランチ保護拒否等の
    他の失敗要因まで陳腐化としてカウント・エスカレーションしてしまうと、一時
    障害が解消してもエスカレーション済みの子Issueが自己修復できなくなるため、
    ここで厳密に絞り込む。"""
    if not isinstance(error, subprocess.CalledProcessError):
        return False
    stderr = error.stderr
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    text = stderr or ""
    return any(marker in text for marker in CAS_REJECTION_MARKERS)


def should_clear_parent_branch_stale_marker(
    known_parent_labels: Collection[str] | None,
) -> bool:
    """Return True when stale marker cleanup should be attempted on the parent issue."""
    if (
        known_parent_labels is not None
        and PARENT_BRANCH_STALE_LABEL not in known_parent_labels
    ):
        return False
    return True


def decide_parent_branch_staleness_action(
    already_stale: bool | None,
) -> ParentBranchStalenessAction:
    """Select whether to mark parent stale, escalate consecutive CAS, or skip."""
    if already_stale is None:
        return ParentBranchStalenessAction.UNKNOWN
    if not already_stale:
        return ParentBranchStalenessAction.MARK_STALE
    return ParentBranchStalenessAction.ESCALATE_CONSECUTIVE


def should_finalize_child_from_deletion_result(
    result: ConditionalBranchDeletionResult,
) -> bool:
    """Return True when branch deletion result permits finalizing the child task."""
    return result in {
        ConditionalBranchDeletionResult.DELETED,
        ConditionalBranchDeletionResult.ALREADY_ABSENT,
    }


def should_notify_denied_child_deletion(
    result: ConditionalBranchDeletionResult,
) -> bool:
    """Return True when branch deletion was denied and requires child notification."""
    return result is ConditionalBranchDeletionResult.DENIED


def should_send_pr_merged_notice(integration_pr_number: int | None) -> bool:
    """Return True when child issue closure should post a PR-merged notice."""
    return integration_pr_number is not None


class StandaloneViability(StrEnum):
    """Whether an EPIC can merge cleanly onto the latest target main on its own."""

    VIABLE = "viable"
    NOT_VIABLE = "not_viable"
    UNKNOWN = "unknown"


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
class EpicCandidateFacts:
    """Verified preconditions and viability metadata for one parent EPIC."""

    parent_issue_number: int
    target_main_sha: str
    parent_head_sha: str
    publication_generation: int | None
    expected_set_digest: str | None
    evidence_complete: bool
    plan_dag_ready: bool
    approved: bool
    required_review_passed: bool
    required_ci_passed: bool
    viability: StandaloneViability
    is_started: bool
    priority: int
    ww_dual_acceptance_verified: bool = False
    ww_shared_contracts_verified: bool = False
    ww_successor_rebased_on_predecessor: bool = False

    def preconditions_met(self) -> bool:
        return (
            self.evidence_complete
            and self.plan_dag_ready
            and self.approved
            and self.required_review_passed
            and self.required_ci_passed
        )

    def effective_viability(self) -> StandaloneViability:
        """Fail-closed: incomplete evidence always degrades viability to UNKNOWN."""
        if not self.evidence_complete:
            return StandaloneViability.UNKNOWN
        return self.viability


ORDER_PLAN_DIGEST_VERSION = 2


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


def _priority_key(facts: EpicCandidateFacts) -> tuple[bool, int, int]:
    """Deterministic tie-breaker: started first, lower priority number, lower parent."""
    return (not facts.is_started, facts.priority, facts.parent_issue_number)


def _effective_pair_viability(
    viability: StandaloneViability, facts: EpicCandidateFacts
) -> StandaloneViability:
    if not facts.evidence_complete:
        return StandaloneViability.UNKNOWN
    if viability is StandaloneViability.VIABLE and not facts.preconditions_met():
        return StandaloneViability.NOT_VIABLE
    return viability


def decide_pairwise_viability(
    a_viability: StandaloneViability,
    b_viability: StandaloneViability,
    *,
    a_facts: EpicCandidateFacts,
    b_facts: EpicCandidateFacts,
) -> tuple[ConflictOrderAction, ConflictOrderAction, str]:
    """Apply the C4 standalone-viability decision table to a conflicting pair."""
    va = _effective_pair_viability(a_viability, a_facts)
    vb = _effective_pair_viability(b_viability, b_facts)
    if va is StandaloneViability.UNKNOWN or vb is StandaloneViability.UNKNOWN:
        return (
            ConflictOrderAction.HOLD_UNKNOWN,
            ConflictOrderAction.HOLD_UNKNOWN,
            "viability_unknown_hold_both",
        )
    if va is StandaloneViability.NOT_VIABLE and vb is StandaloneViability.NOT_VIABLE:
        return (
            ConflictOrderAction.HOLD_HUMAN_REVIEW,
            ConflictOrderAction.HOLD_HUMAN_REVIEW,
            "both_not_viable_human_review",
        )
    if va is StandaloneViability.VIABLE and vb is StandaloneViability.NOT_VIABLE:
        return (
            ConflictOrderAction.PROCEED_FIRST,
            ConflictOrderAction.WAIT_FOR_PREDECESSOR,
            "a_viable_only",
        )
    if va is StandaloneViability.NOT_VIABLE and vb is StandaloneViability.VIABLE:
        return (
            ConflictOrderAction.WAIT_FOR_PREDECESSOR,
            ConflictOrderAction.PROCEED_FIRST,
            "b_viable_only",
        )
    if _priority_key(a_facts) <= _priority_key(b_facts):
        return (
            ConflictOrderAction.PROCEED_FIRST,
            ConflictOrderAction.WAIT_FOR_PREDECESSOR,
            "both_viable_deterministic_priority",
        )
    return (
        ConflictOrderAction.WAIT_FOR_PREDECESSOR,
        ConflictOrderAction.PROCEED_FIRST,
        "both_viable_deterministic_priority",
    )


def tarjan_sccs(
    nodes: Collection[int],
    directed_edges: Collection[tuple[int, int]],
) -> tuple[tuple[int, ...], ...]:
    """Compute strongly connected components deterministically using Tarjan's algorithm."""
    adj: dict[int, list[int]] = defaultdict(list)
    for src, dst in sorted(set(directed_edges)):
        if src in nodes and dst in nodes:
            adj[src].append(dst)
    index = 0
    indices: dict[int, int] = {}
    lowlinks: dict[int, int] = {}
    stack: list[int] = []
    on_stack: set[int] = set()
    sccs: list[tuple[int, ...]] = []

    def strongconnect(node: int) -> None:
        nonlocal index
        indices[node] = lowlinks[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)
        for nxt in adj.get(node, ()):
            if nxt not in indices:
                strongconnect(nxt)
                lowlinks[node] = min(lowlinks[node], lowlinks[nxt])
            elif nxt in on_stack:
                lowlinks[node] = min(lowlinks[node], indices[nxt])
        if lowlinks[node] == indices[node]:
            comp: list[int] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == node:
                    break
            sccs.append(tuple(sorted(comp)))

    for n in sorted(set(nodes)):
        if n not in indices:
            strongconnect(n)
    return tuple(sorted(sccs, key=lambda c: c[0]))


def _extract_parent_relations(
    graph: ConflictGraphV1,
) -> tuple[
    dict[int, set[int]],
    set[tuple[int, int]],
    set[tuple[int, int]],
    set[int],
]:
    parent_by_node = {n.node_key: n.parent_issue_number for n in graph.nodes}
    undirected: dict[int, set[int]] = defaultdict(set)
    directed: set[tuple[int, int]] = set()
    ww_pairs: set[tuple[int, int]] = set()
    unknown_parents: set[int] = set()
    for edge in graph.edges:
        src_p = parent_by_node.get(edge.source_node_key)
        dst_p = parent_by_node.get(edge.target_node_key)
        if edge.edge_kind is ConflictRelationKind.UNKNOWN:
            unknown_parents.update(p for p in (src_p, dst_p) if p is not None)
            continue
        if (
            src_p is None
            or dst_p is None
            or src_p == dst_p
            or edge.edge_kind is ConflictRelationKind.RR
        ):
            continue
        undirected[src_p].add(dst_p)
        undirected[dst_p].add(src_p)
        if edge.edge_kind is ConflictRelationKind.WW:
            ww_pairs.add((min(src_p, dst_p), max(src_p, dst_p)))
        elif edge.edge_kind is ConflictRelationKind.WR:
            directed.add((src_p, dst_p))
        elif edge.edge_kind is ConflictRelationKind.MUTUAL_WR:
            directed.add((src_p, dst_p))
            directed.add((dst_p, src_p))
    relations = _ParentRelations(undirected, directed, ww_pairs, unknown_parents)
    _project_impact_propagations(graph, parent_by_node, relations)
    return undirected, directed, ww_pairs, unknown_parents


@dataclass(frozen=True, slots=True)
class _ParentRelations:
    undirected: dict[int, set[int]]
    directed: set[tuple[int, int]]
    ww_pairs: set[tuple[int, int]]
    unknown_parents: set[int]


def _project_impact_propagations(
    graph: ConflictGraphV1,
    parent_by_node: Mapping[str, int],
    relations: _ParentRelations,
) -> None:
    """Project cross-parent impact propagation paths (e.g. shared contracts)."""
    c_pairs = {
        (p.node_key, s.node_key)
        for p in graph.nodes
        if p.contract_writer and (pk := set(p.scoped_contract_keys()))
        for s in graph.nodes
        if not s.contract_writer and pk & set(s.scoped_contract_keys())
    }
    wr_ww = (ConflictRelationKind.WR, ConflictRelationKind.WW)
    skip_nodes = (
        {
            (e.target_node_key, e.source_node_key)
            for e in graph.edges
            if e.edge_kind in wr_ww
        }
        | {
            (e.source_node_key, e.target_node_key)
            for e in graph.edges
            if e.edge_kind is ConflictRelationKind.WW
        }
    ) - c_pairs
    for entry in graph.impacts:
        dst_p = parent_by_node.get(entry.node_key)
        if entry.impact_kind == "unknown" and dst_p is not None:
            relations.unknown_parents.add(dst_p)
        node_pairs = (
            (
                (a, b)
                for p in entry.propagation_paths
                for a, b in zip(p, p[1:], strict=False)
            )
            if entry.propagation_paths
            else ((o, entry.node_key) for o in entry.origin_node_keys)
        )
        for sk, tk in node_pairs:
            sp, tp = parent_by_node.get(sk), parent_by_node.get(tk)
            if sp is None or tp is None:
                relations.unknown_parents.update(p for p in (sp, tp) if p is not None)
            elif (
                sp != tp
                and (sk, tk) not in skip_nodes
                and (sp, tp) not in relations.directed
            ):
                relations.undirected[sp].add(tp)
                relations.undirected[tp].add(sp)
                relations.directed.add((sp, tp))


def _connected_parent_groups(
    parents: Collection[int],
    undirected: Mapping[int, set[int]],
) -> list[tuple[int, ...]]:
    visited: set[int] = set()
    groups: list[tuple[int, ...]] = []
    for p in sorted(set(parents)):
        if p in visited:
            continue
        queue: deque[int] = deque([p])
        visited.add(p)
        comp: list[int] = []
        while queue:
            cur = queue.popleft()
            comp.append(cur)
            for nxt in sorted(undirected.get(cur, ())):
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(nxt)
        groups.append(tuple(sorted(comp)))
    return groups


def _group_id(kind: ConflictGroupKind, members: tuple[int, ...]) -> str:
    return canonical_json_sha256({"kind": kind.value, "parents": list(members)})


def _single_parent_plan(
    parent: int,
    *,
    kind: ConflictGroupKind,
    action: ConflictOrderAction,
    reason: str,
    ordered_parents: tuple[int, ...],
) -> ConflictGroupPlan:
    dec = EpicOrderDecision(
        parent_issue_number=parent,
        action=action,
        reason=reason,
        group_kind=kind,
        predecessor_parent_issue_numbers=(),
        ww_unresolved=False,
    )
    return ConflictGroupPlan(
        group_id=_group_id(kind, (parent,)),
        kind=kind,
        parent_issue_numbers=(parent,),
        sccs=((parent,),),
        ordered_parents=ordered_parents,
        ww_pairs=(),
        ww_unresolved=False,
        decisions=(dec,),
        reason=reason,
    )


def _candidate_generation_mismatch(
    facts: EpicCandidateFacts, graph: ConflictGraphV1
) -> str | None:
    if facts.target_main_sha != graph.comparison_main_sha:
        return "candidate_main_sha_mismatch"
    if facts.publication_generation != graph.publication_generation:
        return "candidate_publication_generation_mismatch"
    if facts.expected_set_digest != graph.expected_set_digest:
        return "candidate_expected_set_digest_mismatch"
    return None


def _same_parent_impact_ok(
    key: str,
    parent: int,
    p_by_n: Mapping[str, int],
    impacts: Mapping[str, TaskImpactEntry],
    same_edges: frozenset[str],
) -> bool:
    entry = impacts.get(key)
    if entry is None or entry.impact_kind == "unknown":
        return False
    refs = (*entry.origin_node_keys, *(k for p in entry.propagation_paths for k in p))
    if any(p_by_n.get(r) != parent for r in refs):
        return False
    return key in same_edges if entry.impact_kind == "direct" else bool(refs)


def _independent_hold_reason(
    parent: int,
    facts: EpicCandidateFacts | None,
    graph: ConflictGraphV1,
    independent_nodes: frozenset[str],
) -> str | None:
    if facts is None or not facts.evidence_complete:
        return "candidate_evidence_missing_or_incomplete"
    if (mismatch := _candidate_generation_mismatch(facts, graph)) is not None:
        return mismatch
    parent_nodes = [n.node_key for n in graph.nodes if n.parent_issue_number == parent]
    if not parent_nodes:
        return "node_missing_from_graph"
    p_by_n = {n.node_key: n.parent_issue_number for n in graph.nodes}
    same_e, cross_e = set[str](), set[str]()
    for e in graph.edges:
        if e.edge_kind is ConflictRelationKind.RR:
            continue
        sp, dp = p_by_n.get(e.source_node_key), p_by_n.get(e.target_node_key)
        bad = e.edge_kind is ConflictRelationKind.UNKNOWN or sp is None or sp != dp
        (cross_e if bad else same_e).update((e.source_node_key, e.target_node_key))
    impacts = {e.node_key: e for e in graph.impacts}
    same_p, cross_p = set[str](), set[str]()
    for entry in graph.impacts:
        refs = (
            entry.node_key,
            *entry.origin_node_keys,
            *(k for p in entry.propagation_paths for k in p),
        )
        if len(refs) == 1 and entry.impact_kind != "unknown":
            continue
        if entry.impact_kind == "unknown" or any(p_by_n.get(r) != parent for r in refs):
            cross_p.update(r for r in refs if p_by_n.get(r) == parent)
        else:
            same_p.update(refs)
    unknown_scopes = frozenset(graph.unknown_scopes)
    same_all = frozenset(same_e | same_p)
    for key in parent_nodes:
        if f"node:{key}" in unknown_scopes or key in cross_e or key in cross_p:
            return "node_not_confirmed_independent"
        if key not in independent_nodes and not _same_parent_impact_ok(
            key, parent, p_by_n, impacts, same_all
        ):
            return "node_not_confirmed_independent"
    if facts.effective_viability() is StandaloneViability.UNKNOWN:
        return "standalone_viability_unknown"
    return None


def _resolve_independent_group(
    parent: int,
    facts: EpicCandidateFacts | None,
    *,
    graph: ConflictGraphV1,
    independent_nodes: frozenset[str],
) -> ConflictGroupPlan:
    hold_reason = _independent_hold_reason(parent, facts, graph, independent_nodes)
    indep, ordered = ConflictGroupKind.INDEPENDENT, tuple[int, ...]()
    if hold_reason is not None or facts is None:
        kind, action = ConflictGroupKind.UNKNOWN_SCOPE, ConflictOrderAction.HOLD_UNKNOWN
        reason = hold_reason or "candidate_evidence_missing_or_incomplete"
    elif not facts.preconditions_met():
        kind, action = indep, ConflictOrderAction.HOLD_HUMAN_REVIEW
        reason = "preconditions_not_met"
    elif facts.effective_viability() is not StandaloneViability.VIABLE:
        kind, action = indep, ConflictOrderAction.HOLD_HUMAN_REVIEW
        reason = "standalone_not_viable"
    else:
        kind, action = indep, ConflictOrderAction.CONTINUE_INDEPENDENT
        reason, ordered = "provably_independent", (parent,)
    return _single_parent_plan(
        parent, kind=kind, action=action, reason=reason, ordered_parents=ordered
    )


def _hold_group_plan(
    members: tuple[int, ...],
    *,
    action: ConflictOrderAction,
    kind: ConflictGroupKind,
    sccs: tuple[tuple[int, ...], ...],
    ww_pairs: tuple[tuple[int, int], ...],
    ww_unresolved: bool,
    reason: str,
) -> ConflictGroupPlan:
    decs = tuple(
        EpicOrderDecision(
            parent_issue_number=p,
            action=action,
            reason=reason,
            group_kind=kind,
            predecessor_parent_issue_numbers=(),
            ww_unresolved=ww_unresolved,
        )
        for p in members
    )
    return ConflictGroupPlan(
        group_id=_group_id(kind, members),
        kind=kind,
        parent_issue_numbers=members,
        sccs=sccs,
        ordered_parents=(),
        ww_pairs=ww_pairs,
        ww_unresolved=ww_unresolved,
        decisions=decs,
        reason=reason,
    )


def _classify_conflict_group(
    sccs: tuple[tuple[int, ...], ...],
    group_ww: tuple[tuple[int, int], ...],
    group_dir: set[tuple[int, int]],
) -> ConflictGroupKind:
    if any(len(c) >= 2 for c in sccs):
        return ConflictGroupKind.MUTUAL_DEPENDENCY
    if group_dir:
        return ConflictGroupKind.DIRECTED_DEPENDENCY
    if group_ww:
        return ConflictGroupKind.WW_CONFLICT
    return ConflictGroupKind.UNKNOWN_SCOPE


def _condense_scc_dag(
    sccs: tuple[tuple[int, ...], ...],
    group_dir: set[tuple[int, int]],
) -> tuple[dict[int, int], dict[int, set[int]]]:
    """Condense SCCs into a DAG keyed by SCC index."""
    scc_of = {p: idx for idx, comp in enumerate(sccs) for p in comp}
    indegree = dict.fromkeys(range(len(sccs)), 0)
    adj: dict[int, set[int]] = defaultdict(set)
    for src, dst in sorted(group_dir):
        src_scc = scc_of.get(src)
        dst_scc = scc_of.get(dst)
        if src_scc is None or dst_scc is None or src_scc == dst_scc:
            continue
        if dst_scc not in adj[src_scc]:
            adj[src_scc].add(dst_scc)
            indegree[dst_scc] += 1
    return indegree, adj


def _order_scc_members(
    comp: tuple[int, ...],
    viable_set: set[int],
    candidates: Mapping[int, EpicCandidateFacts],
) -> list[int]:
    return sorted(
        comp,
        key=lambda p: (p not in viable_set, _priority_key(candidates[p])),
    )


def _compute_group_order(
    sccs: tuple[tuple[int, ...], ...],
    viable: list[int],
    group_dir: set[tuple[int, int]],
    candidates: Mapping[int, EpicCandidateFacts],
) -> tuple[int, ...] | None:
    """Order members respecting the SCC condensation DAG; pick winner from a source SCC."""
    viable_set = set(viable)
    indegree, adj = _condense_scc_dag(sccs, group_dir)
    eligible_source = [
        p
        for idx, deg in indegree.items()
        if deg == 0
        for p in sccs[idx]
        if p in viable_set
    ]
    if not eligible_source:
        return None
    winner = min(eligible_source, key=lambda p: _priority_key(candidates[p]))
    ready = sorted(
        (idx for idx, deg in indegree.items() if deg == 0),
        key=lambda idx: (
            winner not in sccs[idx],
            min(_priority_key(candidates[p]) for p in sccs[idx]),
        ),
    )
    order: list[int] = []
    while ready:
        cur = ready.pop(0)
        order.extend(_order_scc_members(sccs[cur], viable_set, candidates))
        for nxt in sorted(adj.get(cur, ())):
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                ready.append(nxt)
                ready.sort(
                    key=lambda idx: min(_priority_key(candidates[p]) for p in sccs[idx])
                )
    return (winner, *(p for p in order if p != winner))


def _build_ordered_group_plan(
    members: tuple[int, ...],
    *,
    kind: ConflictGroupKind,
    sccs: tuple[tuple[int, ...], ...],
    ordered: tuple[int, ...],
    ww_pairs: tuple[tuple[int, int], ...],
    ww_unresolved: bool,
) -> ConflictGroupPlan:
    winner = ordered[0]
    decs = tuple(
        EpicOrderDecision(
            parent_issue_number=p,
            action=(
                ConflictOrderAction.PROCEED_FIRST
                if p == winner
                else ConflictOrderAction.WAIT_FOR_PREDECESSOR
            ),
            reason=(
                "selected_first_by_viability_and_priority"
                if p == winner
                else f"wait_for_parent_{winner}_then_reevaluate"
            ),
            group_kind=kind,
            predecessor_parent_issue_numbers=() if p == winner else (winner,),
            ww_unresolved=ww_unresolved,
        )
        for p in members
    )
    return ConflictGroupPlan(
        group_id=_group_id(kind, members),
        kind=kind,
        parent_issue_numbers=members,
        sccs=sccs,
        ordered_parents=ordered,
        ww_pairs=ww_pairs,
        ww_unresolved=ww_unresolved,
        decisions=decs,
        reason=f"ordered_first_{winner}",
    )


def _viable_group_members(
    members: tuple[int, ...],
    unknown_parents: set[int],
    candidates: Mapping[int, EpicCandidateFacts],
    graph: ConflictGraphV1,
) -> list[int] | None:
    """Return viable precondition-met members, or ``None`` on unknown/stale evidence."""
    covered_parents = {n.parent_issue_number for n in graph.nodes}
    if set(members) & unknown_parents or any(p not in covered_parents for p in members):
        return None
    for p in members:
        facts = candidates.get(p)
        if facts is None or facts.effective_viability() is StandaloneViability.UNKNOWN:
            return None
        if _candidate_generation_mismatch(facts, graph) is not None:
            return None
    return [
        p
        for p in members
        if candidates[p].preconditions_met()
        and candidates[p].effective_viability() is StandaloneViability.VIABLE
    ]


def _hold_group_for_reason(
    members: tuple[int, ...],
    *,
    viable: list[int] | None,
    kind: ConflictGroupKind,
    sccs: tuple[tuple[int, ...], ...],
    group_ww: tuple[tuple[int, int], ...],
) -> ConflictGroupPlan:
    if viable is None:
        return _hold_group_plan(
            members,
            action=ConflictOrderAction.HOLD_UNKNOWN,
            kind=ConflictGroupKind.UNKNOWN_SCOPE,
            sccs=sccs,
            ww_pairs=group_ww,
            ww_unresolved=bool(group_ww),
            reason="unknown_viability_or_incomplete_evidence",
        )
    reason = (
        "no_viable_candidate_or_preconditions_unmet"
        if not viable
        else "eligible_candidate_blocked_by_predecessor"
    )
    return _hold_group_plan(
        members,
        action=ConflictOrderAction.HOLD_HUMAN_REVIEW,
        kind=kind,
        sccs=sccs,
        ww_pairs=group_ww,
        ww_unresolved=bool(group_ww),
        reason=reason,
    )


def _hold_or_order_group(
    members: tuple[int, ...],
    *,
    kind: ConflictGroupKind,
    sccs: tuple[tuple[int, ...], ...],
    group_dir: set[tuple[int, int]],
    group_ww: tuple[tuple[int, int], ...],
    viable: list[int] | None,
    candidates: Mapping[int, EpicCandidateFacts],
    graph: ConflictGraphV1,
    ww_resolutions: Collection[WWResolutionEvidence],
) -> ConflictGroupPlan:
    ordered = (
        _compute_group_order(sccs, viable, group_dir, candidates) if viable else None
    )
    if viable is None or ordered is None:
        return _hold_group_for_reason(
            members, viable=viable, kind=kind, sccs=sccs, group_ww=group_ww
        )
    unresolved = _group_ww_unresolved(
        group_ww,
        ordered,
        candidates,
        graph,
        ww_resolutions,
        viable_value=StandaloneViability.VIABLE,
    )
    return _build_ordered_group_plan(
        members,
        kind=kind,
        sccs=sccs,
        ordered=ordered,
        ww_pairs=group_ww,
        ww_unresolved=unresolved,
    )


def _resolve_conflict_group(
    members: tuple[int, ...],
    *,
    directed: set[tuple[int, int]],
    ww_pairs: set[tuple[int, int]],
    unknown_parents: set[int],
    candidates: Mapping[int, EpicCandidateFacts],
    graph: ConflictGraphV1,
    ww_resolutions: Collection[WWResolutionEvidence],
) -> ConflictGroupPlan:
    member_set = set(members)
    group_dir = {(a, b) for a, b in directed if a in member_set and b in member_set}
    group_ww = tuple(
        sorted((a, b) for a, b in ww_pairs if a in member_set and b in member_set)
    )
    sccs = tarjan_sccs(members, group_dir)
    kind = _classify_conflict_group(sccs, group_ww, group_dir)
    return _hold_or_order_group(
        members,
        kind=kind,
        sccs=sccs,
        group_dir=group_dir,
        group_ww=group_ww,
        viable=_viable_group_members(members, unknown_parents, candidates, graph),
        candidates=candidates,
        graph=graph,
        ww_resolutions=ww_resolutions,
    )


def _order_digest_payload(
    selection_gen: OrderSelectionGeneration,
    ordered_groups: tuple[ConflictGroupPlan, ...],
    *,
    plan_invalidated: bool = False,
    invalidation_reason: str | None = None,
) -> dict[str, object]:
    return {
        "digest_version": ORDER_PLAN_DIGEST_VERSION,
        "main_sha": selection_gen.comparison_main_sha,
        "publication_generation": selection_gen.publication_generation,
        "expected_set_digest": selection_gen.expected_set_digest,
        "graph_digest": selection_gen.graph_digest,
        "parent_head_shas": [
            [p, sha] for p, sha in sorted(selection_gen.parent_head_shas)
        ],
        "plan_invalidated": "true" if plan_invalidated else "false",
        "invalidation_reason": invalidation_reason,
        "groups": [
            {
                "group_id": g.group_id,
                "kind": g.kind.value,
                "reason": g.reason,
                "parents": sorted(g.parent_issue_numbers),
                "ordered": list(g.ordered_parents),
                "ww_pairs": [
                    [a, b]
                    for a, b in sorted((min(x, y), max(x, y)) for x, y in g.ww_pairs)
                ],
                "ww_unresolved": "true" if g.ww_unresolved else "false",
                "decisions": [
                    {
                        "parent_issue_number": d.parent_issue_number,
                        "action": d.action.value,
                        "reason": d.reason,
                        "group_kind": d.group_kind.value,
                        "predecessor_parent_issue_numbers": sorted(
                            d.predecessor_parent_issue_numbers
                        ),
                        "ww_unresolved": "true" if d.ww_unresolved else "false",
                    }
                    for d in sorted(g.decisions, key=lambda d: d.parent_issue_number)
                ],
            }
            for g in ordered_groups
        ],
    }


def _seal_order_plan(
    selection_gen: OrderSelectionGeneration,
    groups: list[ConflictGroupPlan],
    *,
    plan_invalidated: bool = False,
    invalidation_reason: str | None = None,
) -> CrossEpicOrderPlan:
    normalized_gen = selection_gen.normalized()
    ordered_groups = tuple(sorted(groups, key=lambda g: g.parent_issue_numbers))
    decisions = tuple(
        sorted(
            (d for g in ordered_groups for d in g.decisions),
            key=lambda d: d.parent_issue_number,
        )
    )
    independent = tuple(
        d.parent_issue_number
        for d in decisions
        if d.action is ConflictOrderAction.CONTINUE_INDEPENDENT
    )
    held = tuple(
        d.parent_issue_number
        for d in decisions
        if d.action
        in (ConflictOrderAction.HOLD_HUMAN_REVIEW, ConflictOrderAction.HOLD_UNKNOWN)
    )
    return CrossEpicOrderPlan(
        selection_generation=normalized_gen,
        groups=ordered_groups,
        decisions=decisions,
        independent_parents=independent,
        held_parents=held,
        selection_digest=canonical_json_sha256(
            _order_digest_payload(
                normalized_gen,
                ordered_groups,
                plan_invalidated=plan_invalidated,
                invalidation_reason=invalidation_reason,
            )
        ),
        plan_invalidated=plan_invalidated,
        invalidation_reason=invalidation_reason,
        digest_version=ORDER_PLAN_DIGEST_VERSION,
    )


def order_plan_digest_matches(plan: CrossEpicOrderPlan) -> bool:
    """Return True when ``plan.selection_digest`` matches the current v2 payload."""
    if plan.digest_version != ORDER_PLAN_DIGEST_VERSION:
        return False
    expected = canonical_json_sha256(
        _order_digest_payload(
            plan.selection_generation,
            plan.groups,
            plan_invalidated=plan.plan_invalidated,
            invalidation_reason=plan.invalidation_reason,
        )
    )
    return plan.selection_digest == expected


def _build_selection_generation(
    graph: ConflictGraphV1,
    all_parents: tuple[int, ...],
    candidates: Mapping[int, EpicCandidateFacts],
) -> OrderSelectionGeneration:
    head_shas = tuple(
        sorted(
            (p, candidates[p].parent_head_sha) for p in all_parents if p in candidates
        )
    )
    return OrderSelectionGeneration(
        comparison_main_sha=graph.comparison_main_sha,
        publication_generation=graph.publication_generation,
        expected_set_digest=graph.expected_set_digest,
        graph_digest=graph.graph_digest,
        parent_head_shas=head_shas,
    )


def plan_cross_epic_integration_order(
    *,
    graph: ConflictGraphV1,
    candidates: Mapping[int, EpicCandidateFacts],
    ww_resolutions: Collection[WWResolutionEvidence] = (),
) -> CrossEpicOrderPlan:
    """Compute a deterministic, fail-closed cross-EPIC integration order plan."""
    all_parents = tuple(
        sorted({n.parent_issue_number for n in graph.nodes} | set(candidates.keys()))
    )
    selection_gen = _build_selection_generation(graph, all_parents, candidates)
    is_unbounded = graph.scope_certainty is ScopeCertainty.UNBOUNDED_UNKNOWN or (
        graph.completeness_status is not CompletenessStatus.COMPLETE
        and graph.scope_certainty is not ScopeCertainty.BOUNDED_UNKNOWN
    )
    if is_unbounded:
        group = _hold_group_plan(
            all_parents,
            action=ConflictOrderAction.HOLD_UNKNOWN,
            kind=ConflictGroupKind.UNKNOWN_SCOPE,
            sccs=(all_parents,) if all_parents else (),
            ww_pairs=(),
            ww_unresolved=True,
            reason="evidence_incomplete_unbounded",
        )
        return _seal_order_plan(selection_gen, [group] if all_parents else [])
    undirected, directed, ww_pairs, unknown_parents = _extract_parent_relations(graph)
    indep_nodes = frozenset(graph.independent_node_keys)
    groups = [
        _resolve_independent_group(
            members[0],
            candidates.get(members[0]),
            graph=graph,
            independent_nodes=indep_nodes,
        )
        if len(members) == 1 and members[0] not in unknown_parents
        else _resolve_conflict_group(
            members,
            directed=directed,
            ww_pairs=ww_pairs,
            unknown_parents=unknown_parents,
            candidates=candidates,
            graph=graph,
            ww_resolutions=ww_resolutions,
        )
        for members in _connected_parent_groups(all_parents, undirected)
    ]
    return _seal_order_plan(selection_gen, groups)


def is_order_plan_stale(
    plan: CrossEpicOrderPlan,
    *,
    current_main_sha: str,
    current_publication_generation: int | None,
    current_expected_set_digest: str | None,
    current_graph_digest: str,
    current_parent_head_shas: Mapping[int, str],
) -> tuple[bool, str | None]:
    """Return ``(True, reason)`` if any generation field changed since selection."""
    current = OrderSelectionGeneration(
        comparison_main_sha=current_main_sha,
        publication_generation=current_publication_generation,
        expected_set_digest=current_expected_set_digest,
        graph_digest=current_graph_digest,
        parent_head_shas=tuple(sorted(current_parent_head_shas.items())),
    )
    return plan.selection_generation.compare(current)


def invalidate_order_plan(
    plan: CrossEpicOrderPlan, *, reason: str
) -> CrossEpicOrderPlan:
    """Invalidate a previously chosen order plan so callers must re-evaluate."""
    effective_reason = (
        plan.invalidation_reason
        if plan.plan_invalidated and plan.invalidation_reason
        else reason
    )
    updated_groups = tuple(
        replace(
            g,
            ordered_parents=(),
            decisions=tuple(
                replace(
                    d,
                    action=ConflictOrderAction.INVALIDATED_RE_EVALUATE,
                    reason=f"invalidated:{effective_reason}",
                    predecessor_parent_issue_numbers=(),
                )
                for d in g.decisions
            ),
            reason=f"invalidated:{effective_reason}",
        )
        for g in plan.groups
    )
    return _seal_order_plan(
        plan.selection_generation,
        list(updated_groups),
        plan_invalidated=True,
        invalidation_reason=effective_reason,
    )


__all__ = [
    "AutoMergePrecheckOutcome",
    "CAS_REJECTION_MARKERS",
    "ConflictGroupKind",
    "ConflictGroupPlan",
    "ConflictOrderAction",
    "CrossEpicOrderPlan",
    "EpicCandidateFacts",
    "EpicOrderDecision",
    "ORDER_PLAN_DIGEST_VERSION",
    "OrderSelectionGeneration",
    "PARENT_BRANCH_STALE_LABEL",
    "ParentBranchStalenessAction",
    "StandaloneViability",
    "decide_pairwise_viability",
    "decide_parent_branch_staleness_action",
    "evaluate_automerge_preconditions",
    "invalidate_order_plan",
    "is_order_plan_stale",
    "is_parent_branch_cas_rejection",
    "is_ww_conflict_resolved",
    "order_plan_digest_matches",
    "plan_cross_epic_integration_order",
    "should_clear_parent_branch_stale_marker",
    "should_escalate_stale_read_gate",
    "should_finalize_child_from_deletion_result",
    "should_notify_denied_child_deletion",
    "should_send_pr_merged_notice",
    "should_skip_child_review_gate",
    "tarjan_sccs",
]
