"""Candidate checks shared by order planning and direct W/W validation."""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from enum import StrEnum

from orchestune.read_dependencies.detection import ConflictGraphV1


class StandaloneViability(StrEnum):
    """Whether an EPIC can merge cleanly onto the latest target main on its own."""

    VIABLE = "viable"
    NOT_VIABLE = "not_viable"
    UNKNOWN = "unknown"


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


class Eligibility(StrEnum):
    UNKNOWN = "unknown"
    INELIGIBLE = "ineligible"
    ELIGIBLE = "eligible"


@dataclass(frozen=True, slots=True)
class CandidateEligibility:
    state: Eligibility
    reason: str | None = None
    evidence_verified: bool = False


def evaluate_candidate_eligibility(
    facts: EpicCandidateFacts | None, graph: ConflictGraphV1, *, covered: bool
) -> CandidateEligibility:
    if facts is None or not facts.evidence_complete:
        return CandidateEligibility(
            Eligibility.UNKNOWN, "candidate_evidence_missing_or_incomplete"
        )
    if mismatch := _candidate_generation_mismatch(facts, graph):
        return CandidateEligibility(Eligibility.UNKNOWN, mismatch)
    if not covered:
        return CandidateEligibility(Eligibility.UNKNOWN, "node_missing_from_graph")
    viability = facts.effective_viability()
    if viability is StandaloneViability.UNKNOWN:
        return CandidateEligibility(
            Eligibility.UNKNOWN, "standalone_viability_unknown", evidence_verified=True
        )
    if not facts.preconditions_met():
        return CandidateEligibility(
            Eligibility.INELIGIBLE, "preconditions_not_met", evidence_verified=True
        )
    if viability is not StandaloneViability.VIABLE:
        return CandidateEligibility(
            Eligibility.INELIGIBLE, "standalone_not_viable", evidence_verified=True
        )
    return CandidateEligibility(Eligibility.ELIGIBLE, evidence_verified=True)


class EvaluatedCandidates:
    """Keep evaluation results bound to the graph and facts used for planning."""

    def __init__(
        self,
        graph: ConflictGraphV1,
        candidates: Mapping[int, EpicCandidateFacts],
        covered: Collection[int],
    ) -> None:
        self.graph = graph
        self.facts = dict(candidates)
        self.results = {
            p: evaluate_candidate_eligibility(
                self.facts.get(p), graph, covered=p in covered
            )
            for p in set(covered).union(self.facts)
        }

    def eligible(self, parent: int) -> bool:
        result = self.results.get(parent)
        return result is not None and result.state is Eligibility.ELIGIBLE
