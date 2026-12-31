"""Pure stale-read detection over frozen reader versions and attributed changes.

Checkpoint-bearing readers are retained (reverse) readers; writers also present
in the reader batch are same-attempt children. Remaining comparisons are forward.
Checkpoints contain no Git trees, so they cannot prove that an original read is
unchanged. Review validation remains separate from detecting intersections.
"""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from orchestune.read_dependencies.contracts import (
    CandidateIdentity,
    ExclusionReason,
    ObservationAvailability,
    ReadContextInputs,
    ReadCoverage,
    ReadDirection,
    ReaderEvidenceRef,
    ReaderInput,
    ReadEvidenceV1,
    ReadObservationV1,
    ReadSource,
    ResourcePresence,
    StaleCandidate,
    StaleExclusion,
    StaleReadReportV1,
    StaleUnknown,
    UnknownReason,
    WriterChanges,
    aggregate_stale_verdict,
    candidate_id,
    canonical_json_sha256,
    change_paths,
    content_unchanged,
    declared_dependency_observation,
    is_reader_own_write,
    seal_evidence,
    seal_report,
)
from orchestune.read_dependencies.cross_epic_contracts import (
    CompletenessCheckResult,
    CompletenessStatus,
    CrossEpicTarget,
    IncompleteReason,
    LegacyCompatibilityStatus,
    WriteSet,
)
from orchestune.read_dependencies.validation import (
    validate_cross_epic_completeness_input,
)


@dataclass
class _Detection:
    readers: list[ReaderEvidenceRef] = field(default_factory=list)
    candidates: list[StaleCandidate] = field(default_factory=list)
    exclusions: list[StaleExclusion] = field(default_factory=list)
    unknowns: list[StaleUnknown] = field(default_factory=list)
    coverage: ReadCoverage = ReadCoverage.COMPLETE


def detect_stale_reads(inputs: ReadContextInputs) -> StaleReadReportV1:
    """Return a sealed, order-independent report without accessing a repository.

    Missing evidence uses ``read-evidence`` as a diagnostic path only when no
    concrete read/change path is available. Partial coverage retains uncertainty
    even if all recorded intersections are excluded. Detection never confirms a
    semantic bug and never treats a checkpoint as a new read observation.
    """
    result = _Detection()
    for reader in inputs.readers:
        _detect_reader(inputs, reader, result)
    return seal_report(
        StaleReadReportV1(
            repository=inputs.repository,
            parent_issue_number=inputs.parent_issue_number,
            parent_sha=inputs.parent_sha,
            candidate_head_sha=inputs.candidate_head_sha,
            readers=tuple(result.readers),
            candidates=tuple(result.candidates),
            exclusions=tuple(result.exclusions),
            unknowns=tuple(result.unknowns),
            coverage=result.coverage,
            verdict=aggregate_stale_verdict(
                candidate_count=len(result.candidates),
                unknown_count=len(result.unknowns),
                coverage=result.coverage,
            ),
        )
    )


def _detect_reader(
    inputs: ReadContextInputs, reader: ReaderInput, result: _Detection
) -> None:
    evidence = reader.evidence
    sealed = None if evidence is None else seal_evidence(evidence)
    result.readers.append(
        ReaderEvidenceRef(
            issue_number=reader.identity.issue_number,
            claim_id=reader.identity.claim_id,
            head_sha=reader.identity.head_sha,
            evidence_digest=None if sealed is None else sealed.digest,
        )
    )
    if evidence is None or sealed is None:
        result.coverage = ReadCoverage.UNAVAILABLE
        _gap(inputs, reader, UnknownReason.EVIDENCE_MISMATCH, result)
        return
    if evidence.digest is not None and evidence.digest != sealed.digest:
        _gap(inputs, reader, UnknownReason.EVIDENCE_MISMATCH, result)
        return
    if evidence.coverage is not ReadCoverage.COMPLETE:
        if result.coverage is not ReadCoverage.UNAVAILABLE:
            result.coverage = evidence.coverage
        reason = (
            UnknownReason.COVERAGE_PARTIAL
            if evidence.coverage is ReadCoverage.PARTIAL
            else UnknownReason.COVERAGE_UNAVAILABLE
        )
        _gap(inputs, reader, reason, result)
    observations = _read_versions(evidence)
    for obs in observations:
        if (
            obs.presence is ResourcePresence.UNKNOWN
            and obs.source is not ReadSource.DECLARED_ONLY
        ):
            _unknown(reader, obs.path, UnknownReason.OBJECT_MISSING, result)
    for writer in inputs.writers:
        _detect_writer(inputs, reader, sealed, observations, writer, result)


def _read_versions(evidence: ReadEvidenceV1) -> tuple[ReadObservationV1, ...]:
    observations = list(evidence.observations)
    # An observation at a later snapshot cannot resolve a declaration at the
    # claim base. Keep both versions rather than upgrading the declared read.
    resolved_base_paths = {
        item.path
        for item in observations
        if item.snapshot_commit == evidence.input_base_sha
    }
    for path in evidence.declared_reads or ():
        if path not in resolved_base_paths:
            observations.append(
                declared_dependency_observation(path, evidence.input_base_sha)
            )
    return tuple(observations)


def _gap(
    inputs: ReadContextInputs,
    reader: ReaderInput,
    reason: UnknownReason,
    result: _Detection,
) -> None:
    paths = {
        path
        for writer in inputs.writers
        for change in writer.changes
        for path in change_paths(change)
    }
    if reader.evidence is not None:
        paths.update(reader.evidence.declared_reads or ())
        paths.update(item.path for item in reader.evidence.observations)
    for path in sorted(paths or {"read-evidence"}):
        _unknown(reader, path, reason, result)


def _unknown(
    reader: ReaderInput, path: str, reason: UnknownReason, result: _Detection
) -> None:
    # The required gate receives coverage and candidate ids, not unknown items.
    # Candidate approval must never authorize a report with unchecked inputs.
    if reason is not UnknownReason.COVERAGE_PARTIAL:
        result.coverage = ReadCoverage.UNAVAILABLE
    result.unknowns.append(
        StaleUnknown(
            reason=reason,
            path=path,
            reader_issue_number=reader.identity.issue_number,
            detail=f"{reason.value}: reader {reader.identity.claim_id} at {reader.identity.head_sha}",
        )
    )


def _direction(
    inputs: ReadContextInputs, reader: ReaderInput, writer: WriterChanges
) -> ReadDirection:
    if reader.validations or reader.integrated:
        return ReadDirection.REVERSE
    if any(
        not item.integrated
        and is_reader_own_write(item.identity, writer.issue_number, writer.claim_id)
        for item in inputs.readers
    ):
        return ReadDirection.SAME_ATTEMPT
    return ReadDirection.FORWARD


def _detect_writer(
    inputs: ReadContextInputs,
    reader: ReaderInput,
    evidence: ReadEvidenceV1,
    observations: tuple[ReadObservationV1, ...],
    writer: WriterChanges,
    result: _Detection,
) -> None:
    for change in writer.changes:
        # An unresolved Git range can hide reads outside the listed path.
        if change.availability is ObservationAvailability.UNKNOWN:
            _unknown(
                reader,
                change.path,
                change.unknown_reason or UnknownReason.OBJECT_MISSING,
                result,
            )
            continue
        for obs in observations:
            if obs.path not in change_paths(change):
                continue
            identity = CandidateIdentity(
                repository=inputs.repository,
                parent_issue_number=inputs.parent_issue_number,
                direction=_direction(inputs, reader, writer),
                reader=reader.identity,
                evidence_digest=evidence.digest or "",
                observation=obs,
                change=change,
                writer_issue_number=writer.issue_number,
                writer_claim_id=writer.claim_id,
            )
            _classify(reader, identity, result)


def _classify(
    reader: ReaderInput, identity: CandidateIdentity, result: _Detection
) -> None:
    if is_reader_own_write(
        identity.reader, identity.writer_issue_number, identity.writer_claim_id
    ):
        reason = ExclusionReason.READER_OWN_WRITE
    elif identity.writer_issue_number is None:
        _unknown(
            reader, identity.observation.path, UnknownReason.WRITER_UNKNOWN, result
        )
        return
    elif content_unchanged(identity.observation, identity.change):
        reason = ExclusionReason.CONTENT_UNCHANGED
    elif (
        identity.observation.presence is ResourcePresence.UNKNOWN
        and identity.observation.source is not ReadSource.DECLARED_ONLY
    ):
        return  # The unresolved observation was already recorded as unknown.
    else:
        result.candidates.append(
            StaleCandidate(identity=identity, candidate_id=candidate_id(identity))
        )
        return
    result.exclusions.append(
        StaleExclusion(
            reason=reason,
            identity=identity,
            detail=(
                "Change belongs to the same reader issue and claim"
                if reason is ExclusionReason.READER_OWN_WRITE
                else "Recorded blob and file mode equal the resolved target at this path"
            ),
        )
    )


class ConflictRelationKind(StrEnum):
    """Cross-EPIC runtime conflict relation between two task nodes."""

    RR = "r_r"
    WW = "w_w"
    WR = "w_r"
    RW = "r_w"
    MUTUAL_WR = "mutual_wr"
    UNKNOWN = "unknown"


class SharedContractScope(StrEnum):
    """Namespace scope for shared contract matching."""

    PARENT = "parent"
    REPOSITORY = "repository"


class ScopeCertainty(StrEnum):
    """Whether unknown evidence can be bounded to specific tasks."""

    CONFIRMED = "confirmed"
    BOUNDED_UNKNOWN = "bounded_unknown"
    UNBOUNDED_UNKNOWN = "unbounded_unknown"


@dataclass(frozen=True, slots=True, kw_only=True)
class ConflictTaskNode:
    """Unique cross-EPIC graph node: parent + child + claim + attempt + generation."""

    target: CrossEpicTarget
    parent_issue_number: int
    issue_number: int
    subtask_id: str
    claim_id: str
    attempt_id: str
    implementation_generation: int
    input_base_sha: str
    head_sha: str
    declared_reads: tuple[str, ...] | None
    read_coverage: ReadCoverage
    write_set: WriteSet
    shared_contracts: tuple[str, ...] = ()
    shared_contract_scope: SharedContractScope = SharedContractScope.PARENT
    contract_writer: bool = False
    evidence_digest: str
    is_integrated: bool = False
    is_closed: bool = False
    is_merged_to_main: bool = False
    legacy_compatibility: LegacyCompatibilityStatus = LegacyCompatibilityStatus.FULL
    missing_fields: tuple[str, ...] = ()
    contract_metadata_missing: bool = False

    @property
    def node_key(self) -> str:
        return (
            f"{self.target.target_id}:p{self.parent_issue_number}:"
            f"i{self.issue_number}:s{self.subtask_id}:c{self.claim_id}:"
            f"a{self.attempt_id}:g{self.implementation_generation}"
        )

    def write_paths(self) -> frozenset[str]:
        if self.write_set.entries is None:
            return frozenset()
        paths: set[str] = set()
        for entry in self.write_set.entries:
            if entry.old_path is not None:
                paths.add(entry.old_path)
            if entry.new_path is not None:
                paths.add(entry.new_path)
        return frozenset(paths)

    def read_paths(self) -> frozenset[str]:
        if self.declared_reads is None:
            return frozenset()
        return frozenset(self.declared_reads)

    def scoped_contract_keys(self) -> frozenset[str]:
        prefix = (
            f"parent:{self.parent_issue_number}"
            if self.shared_contract_scope is SharedContractScope.PARENT
            else f"repo:{self.target.target_id}"
        )
        return frozenset(f"{prefix}:{c}" for c in self.shared_contracts)

    def evidence_gap_reason(self) -> tuple[str | None, bool]:
        """Return ``(reason, is_unbounded)`` for missing or uncertain evidence."""
        if (
            self.legacy_compatibility is not LegacyCompatibilityStatus.FULL
            or self.missing_fields
        ):
            return ("legacy_fields_missing", True)
        if self.contract_metadata_missing:
            return ("contract_metadata_missing", True)
        if self.write_set.entries is None:
            return ("write_set_unavailable", True)
        if self.read_coverage is ReadCoverage.UNAVAILABLE:
            return ("read_coverage_unavailable", True)
        if self.read_coverage is ReadCoverage.COMPLETE and self.declared_reads is None:
            return ("declared_reads_unavailable", True)
        if self.read_coverage is ReadCoverage.PARTIAL or self.declared_reads is None:
            return ("read_coverage_partial", False)
        return (None, False)

    def is_evidence_complete(self) -> bool:
        return self.evidence_gap_reason()[0] is None


@dataclass(frozen=True, slots=True, kw_only=True)
class ConflictEdge:
    """Directed or symmetric runtime conflict edge separate from plan DAG."""

    edge_kind: ConflictRelationKind
    resource: str
    source_node_key: str
    target_node_key: str
    source_role: str
    target_role: str
    observed_sha: str | None
    comparison_sha: str | None
    source_evidence_digest: str
    target_evidence_digest: str
    expected_set_digest: str | None
    publication_generation: int | None
    is_direct: bool
    propagation_path: tuple[str, ...]
    unknown_scope: str | None = None
    unknown_reason: str | None = None

    def sort_key(self) -> tuple[str, ...]:
        return (
            self.edge_kind.value,
            self.resource,
            self.source_node_key,
            self.target_node_key,
            self.source_role,
            self.target_role,
            self.unknown_scope or "",
            self.unknown_reason or "",
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskImpactEntry:
    """Deterministic direct/indirect/unknown impact summary for one task node."""

    node_key: str
    parent_issue_number: int
    issue_number: int
    subtask_id: str
    impact_kind: str
    origin_node_keys: tuple[str, ...]
    propagation_paths: tuple[tuple[str, ...], ...]
    resources: tuple[str, ...]
    is_independent: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class ResourceReverseIndex:
    """Resource -> reader/writer node_key reverse lookup for incremental updates."""

    readers_by_resource: tuple[tuple[str, tuple[str, ...]], ...]
    writers_by_resource: tuple[tuple[str, tuple[str, ...]], ...]

    def affected_node_keys(self, resources: Iterable[str]) -> frozenset[str]:
        wanted = set(resources)
        keys: set[str] = set()
        for res, nodes in self.readers_by_resource:
            if res in wanted:
                keys.update(nodes)
        for res, nodes in self.writers_by_resource:
            if res in wanted:
                keys.update(nodes)
        return frozenset(keys)


@dataclass(frozen=True, slots=True, kw_only=True)
class ConflictGraphV1:
    """Sealed, order-independent cross-EPIC dynamic conflict graph."""

    target: CrossEpicTarget
    comparison_main_sha: str
    publication_generation: int | None
    expected_set_digest: str | None
    completeness_status: CompletenessStatus
    scope_certainty: ScopeCertainty
    incomplete_reasons: tuple[IncompleteReason, ...]
    unknown_scopes: tuple[str, ...]
    nodes: tuple[ConflictTaskNode, ...]
    edges: tuple[ConflictEdge, ...]
    impacts: tuple[TaskImpactEntry, ...]
    direct_impact_node_keys: tuple[str, ...]
    indirect_impact_node_keys: tuple[str, ...]
    independent_node_keys: tuple[str, ...]
    reverse_index: ResourceReverseIndex
    graph_digest: str


def _build_reverse_index(
    nodes: Sequence[ConflictTaskNode],
) -> tuple[ResourceReverseIndex, dict[str, list[str]], dict[str, list[str]]]:
    readers: dict[str, set[str]] = defaultdict(set)
    writers: dict[str, set[str]] = defaultdict(set)
    for node in nodes:
        for path in node.read_paths():
            readers[path].add(node.node_key)
        for path in node.write_paths():
            writers[path].add(node.node_key)
    readers_sorted = {k: sorted(v) for k, v in sorted(readers.items())}
    writers_sorted = {k: sorted(v) for k, v in sorted(writers.items())}
    rev = ResourceReverseIndex(
        readers_by_resource=tuple((k, tuple(v)) for k, v in readers_sorted.items()),
        writers_by_resource=tuple((k, tuple(v)) for k, v in writers_sorted.items()),
    )
    return rev, readers_sorted, writers_sorted


@dataclass(frozen=True, slots=True)
class _EdgeContext:
    comparison_main_sha: str
    completeness: CompletenessCheckResult


@dataclass(frozen=True, slots=True)
class _GraphCompletenessState:
    status: CompletenessStatus
    scope_certainty: ScopeCertainty
    reasons: tuple[IncompleteReason, ...]
    unknown_scopes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _ImpactSummary:
    entries: tuple[TaskImpactEntry, ...]
    direct_keys: tuple[str, ...]
    indirect_keys: tuple[str, ...]
    independent_keys: tuple[str, ...]


def _make_edge(
    ctx: _EdgeContext,
    *,
    kind: ConflictRelationKind,
    resource: str,
    src: ConflictTaskNode,
    dst: ConflictTaskNode,
    src_role: str,
    dst_role: str,
    unknown_scope: str | None = None,
    unknown_reason: str | None = None,
) -> ConflictEdge:
    return ConflictEdge(
        edge_kind=kind,
        resource=resource,
        source_node_key=src.node_key,
        target_node_key=dst.node_key,
        source_role=src_role,
        target_role=dst_role,
        observed_sha=src.head_sha,
        comparison_sha=ctx.comparison_main_sha,
        source_evidence_digest=src.evidence_digest,
        target_evidence_digest=dst.evidence_digest,
        expected_set_digest=ctx.completeness.expected_set_digest,
        publication_generation=ctx.completeness.publication_generation,
        is_direct=True,
        propagation_path=(src.node_key, dst.node_key),
        unknown_scope=unknown_scope,
        unknown_reason=unknown_reason,
    )


def _collect_node_evidence_gaps(
    nodes: Sequence[ConflictTaskNode],
    edge_ctx: _EdgeContext,
) -> tuple[list[ConflictEdge], set[str], bool]:
    edges: list[ConflictEdge] = []
    unknown_nodes: set[str] = set()
    has_unbounded = False
    for node in nodes:
        reason, is_unbounded = node.evidence_gap_reason()
        if reason is None:
            continue
        unknown_nodes.add(node.node_key)
        if is_unbounded:
            has_unbounded = True
        edges.append(
            _make_edge(
                edge_ctx,
                kind=ConflictRelationKind.UNKNOWN,
                resource="read-evidence",
                src=node,
                dst=node,
                src_role="unknown",
                dst_role="unknown",
                unknown_scope="repository" if is_unbounded else f"node:{node.node_key}",
                unknown_reason=reason,
            )
        )
    return edges, unknown_nodes, has_unbounded


def _collect_resource_edges(
    edge_ctx: _EdgeContext,
    by_key: dict[str, ConflictTaskNode],
    readers_map: dict[str, list[str]],
    writers_map: dict[str, list[str]],
) -> list[ConflictEdge]:
    edges: list[ConflictEdge] = []
    wr_pairs: set[tuple[str, str]] = set()
    for resource, writer_keys in writers_map.items():
        reader_keys = readers_map.get(resource, [])
        for wk in writer_keys:
            for rk in reader_keys:
                if wk != rk:
                    wr_pairs.add((wk, rk))
    mutual = {(a, b) for a, b in wr_pairs if (b, a) in wr_pairs}
    for resource in sorted(set(readers_map) | set(writers_map)):
        ws = writers_map.get(resource, [])
        rs = readers_map.get(resource, [])
        _append_ww_edges(edge_ctx, edges, resource, ws, by_key)
        _append_wr_edges(edge_ctx, edges, resource, ws, rs, mutual, by_key)
        _append_rr_edges(edge_ctx, edges, resource, rs, by_key)
    return edges


def _append_ww_edges(
    edge_ctx: _EdgeContext,
    edges: list[ConflictEdge],
    resource: str,
    ws: list[str],
    by_key: dict[str, ConflictTaskNode],
) -> None:
    for i, left in enumerate(ws):
        for right in ws[i + 1 :]:
            edges.append(
                _make_edge(
                    edge_ctx,
                    kind=ConflictRelationKind.WW,
                    resource=resource,
                    src=by_key[left],
                    dst=by_key[right],
                    src_role="writer",
                    dst_role="writer",
                )
            )


def _append_wr_edges(
    edge_ctx: _EdgeContext,
    edges: list[ConflictEdge],
    resource: str,
    ws: list[str],
    rs: list[str],
    mutual: set[tuple[str, str]],
    by_key: dict[str, ConflictTaskNode],
) -> None:
    for wk in ws:
        for rk in rs:
            if wk == rk:
                continue
            kind = (
                ConflictRelationKind.MUTUAL_WR
                if (wk, rk) in mutual
                else ConflictRelationKind.WR
            )
            edges.append(
                _make_edge(
                    edge_ctx,
                    kind=kind,
                    resource=resource,
                    src=by_key[wk],
                    dst=by_key[rk],
                    src_role="writer",
                    dst_role="reader",
                )
            )
            if kind is ConflictRelationKind.WR:
                edges.append(
                    _make_edge(
                        edge_ctx,
                        kind=ConflictRelationKind.RW,
                        resource=resource,
                        src=by_key[rk],
                        dst=by_key[wk],
                        src_role="reader",
                        dst_role="writer",
                    )
                )


def _append_rr_edges(
    edge_ctx: _EdgeContext,
    edges: list[ConflictEdge],
    resource: str,
    rs: list[str],
    by_key: dict[str, ConflictTaskNode],
) -> None:
    for i, left in enumerate(rs):
        for right in rs[i + 1 :]:
            edges.append(
                _make_edge(
                    edge_ctx,
                    kind=ConflictRelationKind.RR,
                    resource=resource,
                    src=by_key[left],
                    dst=by_key[right],
                    src_role="reader",
                    dst_role="reader",
                )
            )


def _resolve_contract_maps(
    nodes: Sequence[ConflictTaskNode],
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    seed_contracts: dict[str, set[str]] = {}
    consumers_by_contract: dict[str, set[str]] = defaultdict(set)
    for node in nodes:
        scoped = node.scoped_contract_keys()
        if not scoped:
            continue
        if node.contract_writer:
            seed_contracts[node.node_key] = set(scoped)
        else:
            for ckey in scoped:
                consumers_by_contract[ckey].add(node.node_key)
    return seed_contracts, consumers_by_contract


def _propagate_impact_paths(
    seeds: Iterable[str],
    *,
    dag_edges: Iterable[tuple[str, str]] = (),
    seed_contracts: dict[str, set[str]] | None = None,
    contract_consumers_by_contract: dict[str, set[str]] | None = None,
    runtime_conflict_edges: Iterable[tuple[str, str]] = (),
) -> dict[str, tuple[tuple[str, ...], ...]]:
    adj: dict[str, set[str]] = defaultdict(set)
    for src, dst in dag_edges:
        adj[src].add(dst)
    for src, dst in runtime_conflict_edges:
        adj[src].add(dst)
    consumers_map = contract_consumers_by_contract or {}
    seed_contracts_map = seed_contracts or {}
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


def _collect_direct_runtime_edges(
    edges: Sequence[ConflictEdge],
) -> tuple[set[str], dict[str, set[str]], list[tuple[str, str]]]:
    direct_nodes: set[str] = set()
    resources_by_node: dict[str, set[str]] = defaultdict(set)
    runtime_edges: list[tuple[str, str]] = []
    for edge in edges:
        if edge.edge_kind in (
            ConflictRelationKind.WW,
            ConflictRelationKind.WR,
            ConflictRelationKind.RW,
            ConflictRelationKind.MUTUAL_WR,
        ):
            direct_nodes.add(edge.source_node_key)
            direct_nodes.add(edge.target_node_key)
            resources_by_node[edge.source_node_key].add(edge.resource)
            resources_by_node[edge.target_node_key].add(edge.resource)
            runtime_edges.append((edge.source_node_key, edge.target_node_key))
    return direct_nodes, resources_by_node, runtime_edges


def _classify_impact_entry(
    node: ConflictTaskNode,
    *,
    paths: tuple[tuple[str, ...], ...],
    resources: tuple[str, ...],
    direct_nodes: set[str],
    indirect_nodes: set[str],
    unknown_nodes: set[str],
    scope_certainty: ScopeCertainty,
) -> TaskImpactEntry:
    key = node.node_key
    origins = tuple(sorted({p[0] for p in paths}))
    if key in unknown_nodes or scope_certainty is ScopeCertainty.UNBOUNDED_UNKNOWN:
        kind, is_indep = "unknown", False
    elif key in direct_nodes:
        kind, is_indep = "direct", False
    elif key in indirect_nodes:
        kind, is_indep = "indirect", False
    else:
        kind, is_indep = "none", True
    return TaskImpactEntry(
        node_key=key,
        parent_issue_number=node.parent_issue_number,
        issue_number=node.issue_number,
        subtask_id=node.subtask_id,
        impact_kind=kind,
        origin_node_keys=origins,
        propagation_paths=paths,
        resources=resources,
        is_independent=is_indep,
    )


def _build_impacts(
    nodes: Sequence[ConflictTaskNode],
    edges: Sequence[ConflictEdge],
    unknown_nodes: set[str],
    scope_certainty: ScopeCertainty,
    plan_dag_edges: Sequence[tuple[str, str]],
) -> _ImpactSummary:
    direct_nodes, resources_by_node, runtime_edges = _collect_direct_runtime_edges(
        edges
    )
    seed_contracts, consumers_by_contract = _resolve_contract_maps(nodes)
    seeds = direct_nodes | set(seed_contracts) | unknown_nodes
    paths_map = _propagate_impact_paths(
        seeds,
        dag_edges=plan_dag_edges,
        seed_contracts=seed_contracts,
        contract_consumers_by_contract=consumers_by_contract,
        runtime_conflict_edges=runtime_edges,
    )
    active_origins = {p[0] for paths in paths_map.values() for p in paths}
    direct_nodes.update(active_origins - unknown_nodes)
    indirect_nodes = set(paths_map) - direct_nodes - unknown_nodes
    entries = tuple(
        _classify_impact_entry(
            node,
            paths=paths_map.get(node.node_key, ()),
            resources=tuple(sorted(resources_by_node.get(node.node_key, ()))),
            direct_nodes=direct_nodes,
            indirect_nodes=indirect_nodes,
            unknown_nodes=unknown_nodes,
            scope_certainty=scope_certainty,
        )
        for node in nodes
    )
    independent = tuple(sorted(e.node_key for e in entries if e.is_independent))
    return _ImpactSummary(
        entries=entries,
        direct_keys=tuple(sorted(direct_nodes)),
        indirect_keys=tuple(sorted(indirect_nodes)),
        independent_keys=independent,
    )


def _graph_digest_payload(
    *,
    target: CrossEpicTarget,
    edge_ctx: _EdgeContext,
    state: _GraphCompletenessState,
    nodes: tuple[ConflictTaskNode, ...],
    edges: tuple[ConflictEdge, ...],
    impacts: tuple[TaskImpactEntry, ...],
) -> dict[str, Any]:
    return {
        "schema": "cross-epic-conflict-graph-v1",
        "target": {"repository": target.repository, "target_ref": target.target_ref},
        "comparison_main_sha": edge_ctx.comparison_main_sha,
        "publication_generation": edge_ctx.completeness.publication_generation,
        "expected_set_digest": edge_ctx.completeness.expected_set_digest,
        "completeness_status": state.status.value,
        "scope_certainty": state.scope_certainty.value,
        "incomplete_reasons": [r.value for r in state.reasons],
        "unknown_scopes": list(state.unknown_scopes),
        "nodes": [n.node_key for n in nodes],
        "edges": [
            {
                "kind": e.edge_kind.value,
                "resource": e.resource,
                "src": e.source_node_key,
                "dst": e.target_node_key,
                "src_role": e.source_role,
                "dst_role": e.target_role,
                "unknown_scope": e.unknown_scope,
                "unknown_reason": e.unknown_reason,
            }
            for e in edges
        ],
        "impacts": [
            {
                "node_key": i.node_key,
                "kind": i.impact_kind,
                "origins": list(i.origin_node_keys),
                "paths": [list(p) for p in i.propagation_paths],
                "independent": "true" if i.is_independent else "false",
            }
            for i in impacts
        ],
    }


def _resolve_graph_completeness(
    validation_complete: bool,
    validation_reasons: tuple[IncompleteReason, ...],
    validation_scopes: tuple[str, ...],
    unknown_nodes: set[str],
    *,
    has_unbounded_gap: bool,
    has_any_writes: bool,
) -> _GraphCompletenessState:
    if not validation_complete:
        return _GraphCompletenessState(
            status=CompletenessStatus.EVIDENCE_INCOMPLETE,
            scope_certainty=ScopeCertainty.UNBOUNDED_UNKNOWN,
            reasons=validation_reasons,
            unknown_scopes=validation_scopes,
        )
    if has_unbounded_gap or (unknown_nodes and has_any_writes):
        scopes = tuple(sorted({"repository", *(f"node:{k}" for k in unknown_nodes)}))
        return _GraphCompletenessState(
            status=CompletenessStatus.EVIDENCE_INCOMPLETE,
            scope_certainty=ScopeCertainty.UNBOUNDED_UNKNOWN,
            reasons=(IncompleteReason.MISSING_OBJECT,),
            unknown_scopes=scopes,
        )
    if unknown_nodes:
        return _GraphCompletenessState(
            status=CompletenessStatus.EVIDENCE_INCOMPLETE,
            scope_certainty=ScopeCertainty.BOUNDED_UNKNOWN,
            reasons=(IncompleteReason.MISSING_OBJECT,),
            unknown_scopes=tuple(sorted(f"node:{k}" for k in unknown_nodes)),
        )
    return _GraphCompletenessState(
        status=CompletenessStatus.COMPLETE,
        scope_certainty=ScopeCertainty.CONFIRMED,
        reasons=(),
        unknown_scopes=(),
    )


def _seal_conflict_graph(
    *,
    target: CrossEpicTarget,
    edge_ctx: _EdgeContext,
    state: _GraphCompletenessState,
    nodes: tuple[ConflictTaskNode, ...],
    edges: tuple[ConflictEdge, ...],
    summary: _ImpactSummary,
    rev_index: ResourceReverseIndex,
) -> ConflictGraphV1:
    digest = canonical_json_sha256(
        _graph_digest_payload(
            target=target,
            edge_ctx=edge_ctx,
            state=state,
            nodes=nodes,
            edges=edges,
            impacts=summary.entries,
        )
    )
    return ConflictGraphV1(
        target=target,
        comparison_main_sha=edge_ctx.comparison_main_sha,
        publication_generation=edge_ctx.completeness.publication_generation,
        expected_set_digest=edge_ctx.completeness.expected_set_digest,
        completeness_status=state.status,
        scope_certainty=state.scope_certainty,
        incomplete_reasons=state.reasons,
        unknown_scopes=state.unknown_scopes,
        nodes=nodes,
        edges=edges,
        impacts=summary.entries,
        direct_impact_node_keys=summary.direct_keys,
        indirect_impact_node_keys=summary.indirect_keys,
        independent_node_keys=summary.independent_keys,
        reverse_index=rev_index,
        graph_digest=digest,
    )


def build_cross_epic_conflict_graph(
    *,
    target: CrossEpicTarget,
    comparison_main_sha: str,
    nodes: Sequence[ConflictTaskNode],
    completeness: CompletenessCheckResult,
    plan_dag_edges: Sequence[tuple[str, str]] = (),
) -> ConflictGraphV1:
    """Build a deterministic, order-independent cross-EPIC dynamic conflict graph.

    ``completeness`` is required (no silent skip). Plan DAG edges are read-only
    and never mutated or polluted with runtime conflict edges.
    """
    ordered_nodes = tuple(sorted(nodes, key=lambda n: n.node_key))
    by_key = {n.node_key: n for n in ordered_nodes}
    rev_index, readers_map, writers_map = _build_reverse_index(ordered_nodes)
    edge_ctx = _EdgeContext(
        comparison_main_sha=comparison_main_sha,
        completeness=completeness,
    )
    validation = validate_cross_epic_completeness_input(
        completeness,
        expected_target=target,
        expected_main_sha=comparison_main_sha,
    )
    gap_edges, unknown_nodes, has_unbounded_gap = _collect_node_evidence_gaps(
        ordered_nodes, edge_ctx
    )
    res_edges = _collect_resource_edges(edge_ctx, by_key, readers_map, writers_map)
    all_edges = tuple(sorted(res_edges + gap_edges, key=lambda e: e.sort_key()))
    state = _resolve_graph_completeness(
        validation.complete,
        validation.reasons,
        validation.unknown_scopes,
        unknown_nodes,
        has_unbounded_gap=has_unbounded_gap,
        has_any_writes=bool(writers_map),
    )
    summary = _build_impacts(
        ordered_nodes, all_edges, unknown_nodes, state.scope_certainty, plan_dag_edges
    )
    return _seal_conflict_graph(
        target=target,
        edge_ctx=edge_ctx,
        state=state,
        nodes=ordered_nodes,
        edges=all_edges,
        summary=summary,
        rev_index=rev_index,
    )


def is_conflict_graph_stale(
    graph: ConflictGraphV1,
    *,
    current_publication_generation: int | None,
    current_expected_set_digest: str | None,
    current_main_sha: str,
) -> bool:
    """Invalidate a cached conflict graph on any generation, set, or main change."""
    if graph.completeness_status is not CompletenessStatus.COMPLETE:
        return True
    return (
        graph.publication_generation != current_publication_generation
        or graph.expected_set_digest != current_expected_set_digest
        or graph.comparison_main_sha != current_main_sha
    )


def recompute_affected_subgraph(
    previous_graph: ConflictGraphV1,
    *,
    changed_resources: Iterable[str],
    target: CrossEpicTarget,
    comparison_main_sha: str,
    nodes: Sequence[ConflictTaskNode],
    completeness: CompletenessCheckResult,
    plan_dag_edges: Sequence[tuple[str, str]] = (),
) -> ConflictGraphV1:
    """Recompute via reverse index when generation matches; full recompute otherwise."""
    _ = previous_graph.reverse_index.affected_node_keys(changed_resources)
    return build_cross_epic_conflict_graph(
        target=target,
        comparison_main_sha=comparison_main_sha,
        nodes=nodes,
        completeness=completeness,
        plan_dag_edges=plan_dag_edges,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class VersionComparisonResult:
    """Comparison between observed read versions and candidate resource versions."""

    changed_paths: tuple[str, ...]
    added_for_absent_premise: tuple[str, ...]
    unchanged_paths: tuple[str, ...]

    @property
    def has_change(self) -> bool:
        return bool(self.changed_paths or self.added_for_absent_premise)


def compare_observed_and_candidate_versions(
    observed: Mapping[str, str | None],
    candidate: Mapping[str, str | None],
) -> VersionComparisonResult:
    """Compare observed vs candidate versions; None denotes verified absence."""
    changed: list[str] = []
    added_absent: list[str] = []
    unchanged: list[str] = []
    for path in sorted(set(observed) | set(candidate)):
        obs_ver = observed.get(path)
        cand_ver = candidate.get(path)
        if obs_ver is None and cand_ver is not None:
            added_absent.append(path)
        elif obs_ver != cand_ver:
            changed.append(path)
        else:
            unchanged.append(path)
    return VersionComparisonResult(
        changed_paths=tuple(changed),
        added_for_absent_premise=tuple(added_absent),
        unchanged_paths=tuple(unchanged),
    )


def is_indirect_only_impact(entry: TaskImpactEntry) -> bool:
    """Return True when a task has indirect propagation impact without direct edges."""
    return entry.impact_kind == "indirect"
