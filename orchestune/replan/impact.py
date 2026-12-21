"""Pure L2 replan impact analyzer producing deterministic 5-way reports (#2584)."""

from __future__ import annotations

from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from typing import Protocol

from orchestune.dag.contracts import is_contract_writer
from orchestune.dag.models import SubTask
from orchestune.labels import LEGACY_REVIEW_READY_LABEL, StatusLabel
from orchestune.replan.impact_models import (
    ClaimObservation,
    EdgeDiff,
    ImpactClassification,
    ImpactEvidence,
    ImpactItem,
    ImpactReport,
    OldSubtaskObservation,
    PrObservation,
    RequirementDiff,
)
from orchestune.replan.models import ReplanPlan

# EXTERNAL_LOCK and MANUAL_MERGE_REQUIRED are intentionally protected for safety;
# LEGACY_REVIEW_READY_LABEL preserves protection for historical observations (#2592).
_PROTECTED_LABELS = frozenset(
    {
        StatusLabel.IN_PROGRESS,
        StatusLabel.DONE,
        StatusLabel.BLOCKED_HUMAN_REVIEW,
        StatusLabel.EXTERNAL_LOCK,
        StatusLabel.MANUAL_MERGE_REQUIRED,
        LEGACY_REVIEW_READY_LABEL,
    }
)


class ImpactEvidenceSnapshot(Protocol):
    """Read-only snapshot surface exposing aggregated ImpactEvidence."""

    @property
    def impact_evidence(self) -> ImpactEvidence | None: ...


@dataclass(frozen=True)
class _AnalysisContext:
    old_tasks: dict[str, SubTask]
    new_tasks: dict[str, SubTask]
    id_to_issue: dict[str, int]
    old_obs_by_id: dict[str, OldSubtaskObservation]
    has_old_plan: bool
    evidence_missing: bool
    contradictory_ids: set[str]
    prs_by_issue: dict[int, list[PrObservation]]
    claims_by_issue: dict[int, list[ClaimObservation]]
    propagated: dict[str, set[str]]
    changes_by_id: dict[str, list[tuple[str, str, str]]]


def _ordered_multiset_diff(
    before: tuple[str, ...], after: tuple[str, ...]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    before_counts, after_counts = Counter(before), Counter(after)
    added: list[str] = []
    for item in after:
        if before_counts[item] > 0:
            before_counts[item] -= 1
        else:
            added.append(item)
    removed: list[str] = []
    for item in before:
        if after_counts[item] > 0:
            after_counts[item] -= 1
        else:
            removed.append(item)
    return tuple(added), tuple(removed)


def _index_tasks(
    plan: ReplanPlan, *, generation: str, blockers: set[str]
) -> dict[str, SubTask]:
    indexed: dict[str, SubTask] = {}
    for task in plan.subtasks:
        if task.id in indexed:
            blockers.add(f"duplicate_subtask_id:{generation}:{task.id}")
            continue
        indexed[task.id] = task
    return indexed


def _index_id_mapping(
    evidence: ImpactEvidence,
    blockers: set[str],
    old_tasks: dict[str, SubTask] | None = None,
) -> tuple[dict[str, int], set[str]]:
    by_id: dict[str, set[int]] = defaultdict(set)
    by_issue: dict[int, set[str]] = defaultdict(set)
    # Reconcile with Issue numbers recorded in the old plan itself: a
    # provisioned task must not look unprovisioned just because its
    # mapping/observation is missing from the evidence.
    for task in (old_tasks or {}).values():
        if task.issue_number is not None:
            by_id[task.id].add(task.issue_number)
            by_issue[task.issue_number].add(task.id)
    for subtask_id, issue_number in evidence.old_id_to_issue_number:
        by_id[subtask_id].add(issue_number)
        by_issue[issue_number].add(subtask_id)
    for obs in evidence.old_subtasks:
        by_id[obs.subtask_id].add(obs.issue_number)
        by_issue[obs.issue_number].add(obs.subtask_id)

    contradictory: set[str] = set()
    resolved: dict[str, int] = {}
    for subtask_id, numbers in by_id.items():
        if len(numbers) > 1:
            blockers.add(f"contradictory_mapping:id:{subtask_id}")
            contradictory.add(subtask_id)
        else:
            resolved[subtask_id] = next(iter(numbers))
    for issue_number, ids in by_issue.items():
        if len(ids) > 1:
            blockers.add(f"contradictory_mapping:issue:{issue_number}")
            contradictory.update(ids)
    return resolved, contradictory


def _find_cycle_nodes(adjacency: dict[str, set[str]]) -> list[str]:
    state: dict[str, int] = {}
    stack: list[str] = []
    cycle_nodes: set[str] = set()

    def _visit(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for nxt in sorted(adjacency.get(node, ())):
            nxt_state = state.get(nxt, 0)
            if nxt_state == 0:
                _visit(nxt)
            elif nxt_state == 1:
                cycle_nodes.update(stack[stack.index(nxt) :])
        stack.pop()
        state[node] = 2

    for start in sorted(adjacency):
        if state.get(start, 0) == 0:
            _visit(start)
    return sorted(cycle_nodes)


def _collect_edges_and_validate(
    tasks: dict[str, SubTask], *, generation: str, blockers: set[str]
) -> set[tuple[str, str]]:
    edges: set[tuple[str, str]] = set()
    adjacency: dict[str, set[str]] = defaultdict(set)
    for task_id in sorted(tasks):
        for dep in sorted(set(tasks[task_id].depends_on)):
            if dep == task_id:
                blockers.add(f"self_dependency:{generation}:{task_id}")
            elif dep not in tasks:
                blockers.add(f"unknown_dependency:{generation}:{task_id}->{dep}")
            else:
                edges.add((dep, task_id))
                adjacency[dep].add(task_id)
    for node_id in _find_cycle_nodes(adjacency):
        blockers.add(f"cycle:{generation}:{node_id}")
    return edges


def _changed_fields(old: SubTask, new: SubTask) -> list[tuple[str, str, str]]:
    checks: list[tuple[str, object, object]] = [
        ("description", old.description, new.description),
        ("overview", old.overview, new.overview),
        ("acceptance_criteria", old.acceptance_criteria, new.acceptance_criteria),
        ("proposed_changes", old.proposed_changes, new.proposed_changes),
        ("verification_plan", old.verification_plan, new.verification_plan),
        (
            "footprint",
            tuple(sorted(set(old.footprint))),
            tuple(sorted(set(new.footprint))),
        ),
        ("symbols", tuple(sorted(set(old.symbols))), tuple(sorted(set(new.symbols)))),
        (
            "depends_on",
            tuple(sorted(set(old.depends_on))),
            tuple(sorted(set(new.depends_on))),
        ),
        ("shared_contract", old.shared_contract, new.shared_contract),
        (
            "writes_shared_contract",
            old.writes_shared_contract,
            new.writes_shared_contract,
        ),
        (
            "is_contract_writer",
            is_contract_writer(old),
            is_contract_writer(new),
        ),
        ("execution_profile", old.execution_profile, new.execution_profile),
        ("priority", old.priority, new.priority),
        ("risk", old.risk, new.risk),
        (
            "risk_reasons",
            tuple(sorted(set(old.risk_reasons))),
            tuple(sorted(set(new.risk_reasons))),
        ),
    ]
    return [(n, repr(b), repr(a)) for n, b, a in checks if b != a]


def _build_subtask_diff(
    subtask_id: str, old: SubTask, new: SubTask, changes: list[tuple[str, str, str]]
) -> RequirementDiff:
    if not changes:
        return RequirementDiff(
            subject_id=subtask_id,
            before=old.acceptance_criteria,
            after=new.acceptance_criteria,
        )
    before_lines = tuple(f"{name}={before}" for name, before, _ in changes)
    after_lines = tuple(f"{name}={after}" for name, _, after in changes)
    added, removed = _ordered_multiset_diff(before_lines, after_lines)
    return RequirementDiff(subtask_id, before_lines, after_lines, added, removed)


def _writer_change_seeds(
    old_tasks: dict[str, SubTask],
    new_tasks: dict[str, SubTask],
    changed_ids: set[str],
) -> dict[str, set[str]]:
    seed_contracts: dict[str, set[str]] = {}
    for task_id in set(old_tasks) | set(new_tasks):
        old, new = old_tasks.get(task_id), new_tasks.get(task_id)
        old_writer = old is not None and is_contract_writer(old)
        new_writer = new is not None and is_contract_writer(new)
        is_writer_changed = (
            (
                old is not None
                and new is not None
                and task_id in changed_ids
                and (old_writer or new_writer)
            )
            or (old is not None and new is None and old_writer)
            or (new is not None and old is None and new_writer)
        )
        if is_writer_changed:
            seed_contracts[task_id] = {
                task.shared_contract
                for task in (old, new)
                if task is not None and task.shared_contract
            }
    return seed_contracts


def _compute_propagation(
    old_tasks: dict[str, SubTask],
    new_tasks: dict[str, SubTask],
    changed_ids: set[str],
    union_edges: set[tuple[str, str]],
) -> dict[str, set[str]]:
    seed_contracts = _writer_change_seeds(old_tasks, new_tasks, changed_ids)
    downstream: dict[str, set[str]] = defaultdict(set)
    for src, dst in union_edges:
        downstream[src].add(dst)

    consumers_by_contract: dict[str, set[str]] = defaultdict(set)
    for task_id in (set(old_tasks) | set(new_tasks)) - set(seed_contracts):
        old, new = old_tasks.get(task_id), new_tasks.get(task_id)
        for task in (old, new):
            if task is not None and task.shared_contract:
                consumers_by_contract[task.shared_contract].add(task_id)

    propagated_from: dict[str, set[str]] = defaultdict(set)
    for seed in sorted(seed_contracts):
        contract_consumers: set[str] = set()
        for contract in seed_contracts[seed]:
            contract_consumers |= consumers_by_contract.get(contract, set())
        visited = {seed} | contract_consumers
        for consumer in contract_consumers:
            propagated_from[consumer].add(seed)
        queue = deque(sorted(visited))
        while queue:
            current = queue.popleft()
            for nxt in sorted(downstream.get(current, ())):
                propagated_from[nxt].add(seed)
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(nxt)
    return propagated_from


def _is_protected(
    issue_number: int | None,
    old_obs: OldSubtaskObservation | None,
    prs_by_issue: dict[int, list[PrObservation]],
    claims_by_issue: dict[int, list[ClaimObservation]],
) -> bool:
    if old_obs is not None and (
        old_obs.state.upper() == "CLOSED"
        or bool(set(old_obs.status_labels) & _PROTECTED_LABELS)
    ):
        return True
    return issue_number is not None and (
        bool(claims_by_issue.get(issue_number))
        or any(
            pr.state.lower() in {"open", "merged"}
            for pr in prs_by_issue.get(issue_number, ())
        )
    )


def _pr_review_reason(
    issue_number: int | None,
    old_task: SubTask | None,
    prs_by_issue: dict[int, list[PrObservation]],
) -> tuple[str, str] | None:
    if issue_number is None:
        return None
    linked = prs_by_issue.get(issue_number, ())
    for pr in linked:
        if not pr.complete:
            return (
                "incomplete_pr_observation",
                f"PR #{pr.pr_number} changed_files observation is incomplete",
            )
    if old_task is not None and old_task.footprint:
        allowed = set(old_task.footprint)
        for pr in linked:
            extras = sorted(set(pr.changed_files) - allowed)
            if extras:
                return (
                    "pr_changed_files_outside_footprint",
                    f"PR #{pr.pr_number} modified files outside declared footprint: {', '.join(extras)}",
                )
    return None


def _revalidate_targets_for(task: SubTask | None) -> tuple[str, ...]:
    if task is None:
        return ()
    return tuple(sorted(set(task.verification_plan or task.footprint)))


def _classify_added(
    task_id: str, new_task: SubTask, *, has_old_plan: bool
) -> ImpactItem:
    cls = (
        ImpactClassification.ADD if has_old_plan else ImpactClassification.NEEDS_REVIEW
    )
    code = "new_subtask" if has_old_plan else "missing_old_plan"
    msg = (
        "Subtask added in the proposed plan"
        if has_old_plan
        else "Old plan could not be restored to compare subtask"
    )
    return ImpactItem(
        None,
        task_id,
        None,
        None,
        cls,
        code,
        msg,
        revalidate_targets=_revalidate_targets_for(new_task),
    )


def _classify_removed(
    task_id: str,
    old_num: int | None,
    prs: tuple[int, ...],
    *,
    missing: bool,
    protected: bool,
    contradictory: bool,
) -> ImpactItem:
    if missing:
        return ImpactItem(
            task_id,
            None,
            old_num,
            None,
            ImpactClassification.NEEDS_REVIEW,
            "missing_observation_evidence",
            "PR or claim evidence is missing for retirement check",
            prs,
        )
    if protected or contradictory:
        return ImpactItem(
            task_id,
            None,
            old_num,
            None,
            ImpactClassification.NEEDS_REVIEW,
            "protected_work_would_be_discarded",
            "Removing subtask would discard active, merged, or ambiguous work",
            prs,
        )
    return ImpactItem(
        task_id,
        None,
        old_num,
        None,
        ImpactClassification.RETIRE_CANDIDATE,
        "removed_from_plan",
        "Unstarted subtask removed from proposed plan",
        prs,
    )


def _pair_item(
    task_id: str,
    old_num: int | None,
    classification: ImpactClassification,
    code: str,
    message: str,
    prs: tuple[int, ...],
    req_diff: RequirementDiff,
    prop: tuple[str, ...] = (),
    reval: tuple[str, ...] = (),
) -> ImpactItem:
    return ImpactItem(
        old_id=task_id,
        new_id=task_id,
        old_issue_number=old_num,
        new_issue_number=None,
        classification=classification,
        reason_code=code,
        reason_message=message,
        evidence_pr_numbers=prs,
        requirement_diff=req_diff,
        propagated_from_ids=prop,
        revalidate_targets=reval,
    )


def _classify_changed_existing(
    task_id: str,
    old_num: int | None,
    prs: tuple[int, ...],
    req_diff: RequirementDiff,
    changes: list[tuple[str, str, str]],
    prop: tuple[str, ...],
    reval: tuple[str, ...],
    ctx: _AnalysisContext,
) -> ImpactItem:
    old_obs = ctx.old_obs_by_id.get(task_id)
    review = ImpactClassification.NEEDS_REVIEW
    if ctx.evidence_missing or (old_num is not None and old_obs is None):
        return _pair_item(
            task_id,
            old_num,
            review,
            "missing_observation_evidence",
            "Issue, PR, or claim evidence is missing for modification check",
            prs,
            req_diff,
            reval=reval,
        )
    if _is_protected(old_num, old_obs, ctx.prs_by_issue, ctx.claims_by_issue):
        return _pair_item(
            task_id,
            old_num,
            review,
            "protected_work_would_be_modified",
            "Modifying subtask conflicts with active or merged work",
            prs,
            req_diff,
            reval=reval,
        )
    names = ", ".join(name for name, _, _ in changes)
    return _pair_item(
        task_id,
        old_num,
        ImpactClassification.MODIFY,
        "subtask_spec_changed",
        f"Subtask specification changed: {names}",
        prs,
        req_diff,
        prop,
        reval,
    )


def _existing_keep_item(
    task_id: str,
    old_num: int | None,
    prs: tuple[int, ...],
    req_diff: RequirementDiff,
    prop: tuple[str, ...],
    reval: tuple[str, ...],
) -> ImpactItem:
    if prop:
        return _pair_item(
            task_id,
            old_num,
            ImpactClassification.KEEP,
            "propagated_revalidation",
            "Subtask unchanged; revalidate due to upstream contract or dependency change",
            prs,
            req_diff,
            prop,
            reval,
        )
    return _pair_item(
        task_id,
        old_num,
        ImpactClassification.KEEP,
        "unchanged",
        "Subtask unchanged; existing outcome retained",
        prs,
        req_diff,
    )


def _identity_change_item(
    task_id: str,
    old_num: int | None,
    new_task: SubTask,
    prs: tuple[int, ...],
    req_diff: RequirementDiff,
    reval: tuple[str, ...],
) -> ImpactItem | None:
    if new_task.issue_number is None or new_task.issue_number == old_num:
        return None
    return _pair_item(
        task_id,
        old_num,
        ImpactClassification.NEEDS_REVIEW,
        "adopted_issue_identity_changed",
        "Proposed subtask points at a different Issue than the old "
        f"subtask (old={old_num}, new={new_task.issue_number}); "
        "identity change requires review",
        prs,
        req_diff,
        reval=reval,
    )


def _classify_existing(
    task_id: str,
    old_task: SubTask,
    new_task: SubTask,
    ctx: _AnalysisContext,
    prs: tuple[int, ...],
) -> ImpactItem:
    old_num = ctx.id_to_issue.get(task_id)
    changes = ctx.changes_by_id.get(task_id, [])
    prop = tuple(sorted(ctx.propagated.get(task_id, ())))
    req_diff = _build_subtask_diff(task_id, old_task, new_task, changes)
    reval = _revalidate_targets_for(new_task)
    review = ImpactClassification.NEEDS_REVIEW
    if task_id in ctx.contradictory_ids:
        return _pair_item(
            task_id,
            old_num,
            review,
            "contradictory_mapping",
            "Old subtask ID and Issue number mapping is contradictory",
            prs,
            req_diff,
        )
    pr_issue = _pr_review_reason(old_num, old_task, ctx.prs_by_issue)
    if pr_issue is not None:
        return _pair_item(
            task_id,
            old_num,
            review,
            pr_issue[0],
            pr_issue[1],
            prs,
            req_diff,
            reval=reval,
        )
    identity = _identity_change_item(task_id, old_num, new_task, prs, req_diff, reval)
    if identity is not None:
        return identity
    if changes:
        return _classify_changed_existing(
            task_id, old_num, prs, req_diff, changes, prop, reval, ctx
        )
    return _existing_keep_item(task_id, old_num, prs, req_diff, prop, reval)


def _classify_subtask(task_id: str, ctx: _AnalysisContext) -> ImpactItem:
    old_task, new_task = ctx.old_tasks.get(task_id), ctx.new_tasks.get(task_id)
    if old_task is None and new_task is not None:
        return _classify_added(task_id, new_task, has_old_plan=ctx.has_old_plan)
    assert old_task is not None
    old_num = ctx.id_to_issue.get(task_id)
    prs = tuple(
        sorted(
            {
                p.pr_number
                for p in (
                    ctx.prs_by_issue.get(old_num, ()) if old_num is not None else ()
                )
            }
        )
    )
    if new_task is None:
        old_obs = ctx.old_obs_by_id.get(task_id)
        pr_issue = _pr_review_reason(old_num, old_task, ctx.prs_by_issue)
        if pr_issue is not None:
            return ImpactItem(
                task_id,
                None,
                old_num,
                None,
                ImpactClassification.NEEDS_REVIEW,
                pr_issue[0],
                pr_issue[1],
                prs,
            )
        protected = _is_protected(
            old_num, old_obs, ctx.prs_by_issue, ctx.claims_by_issue
        )
        return _classify_removed(
            task_id,
            old_num,
            prs,
            missing=ctx.evidence_missing or (old_num is not None and old_obs is None),
            protected=protected,
            contradictory=task_id in ctx.contradictory_ids,
        )
    return _classify_existing(task_id, old_task, new_task, ctx, prs)


def _group_observations(
    evidence: ImpactEvidence,
) -> tuple[dict[int, list[PrObservation]], dict[int, list[ClaimObservation]]]:
    prs_by_issue: dict[int, list[PrObservation]] = defaultdict(list)
    for pr in evidence.prs or ():
        for num in pr.linked_issue_numbers:
            prs_by_issue[num].append(pr)
    claims_by_issue: dict[int, list[ClaimObservation]] = defaultdict(list)
    for claim in evidence.claims or ():
        claims_by_issue[claim.issue_number].append(claim)
    return prs_by_issue, claims_by_issue


def _build_parent_diff(
    new_plan: ReplanPlan, evidence: ImpactEvidence, *, has_old_plan: bool
) -> RequirementDiff:
    added, removed = _ordered_multiset_diff(
        evidence.parent_before_requirements, evidence.parent_after_requirements
    )
    subject = (
        f"parent:{new_plan.parent_issue_number}"
        if new_plan.parent_issue_number is not None
        else "parent:unknown"
    )
    return RequirementDiff(
        subject,
        evidence.parent_before_requirements,
        evidence.parent_after_requirements,
        added,
        removed,
        has_old_plan,
    )


def _prepare_analysis_context(
    new_plan: ReplanPlan,
    old_plan: ReplanPlan | None,
    evidence: ImpactEvidence,
    blockers: set[str],
) -> tuple[_AnalysisContext, EdgeDiff]:
    new_tasks = _index_tasks(new_plan, generation="new", blockers=blockers)
    old_tasks = (
        _index_tasks(old_plan, generation="old", blockers=blockers)
        if old_plan is not None
        else {}
    )
    id_to_issue, contradictory_ids = _index_id_mapping(evidence, blockers, old_tasks)
    new_edges = _collect_edges_and_validate(
        new_tasks, generation="new", blockers=blockers
    )
    old_edges = (
        _collect_edges_and_validate(old_tasks, generation="old", blockers=blockers)
        if old_plan is not None
        else set()
    )
    changes_by_id = {
        tid: d
        for tid in set(old_tasks) & set(new_tasks)
        if (d := _changed_fields(old_tasks[tid], new_tasks[tid]))
    }
    prs_by_issue, claims_by_issue = _group_observations(evidence)
    ctx = _AnalysisContext(
        old_tasks,
        new_tasks,
        id_to_issue,
        {o.subtask_id: o for o in evidence.old_subtasks},
        old_plan is not None,
        evidence.prs is None or evidence.claims is None,
        contradictory_ids,
        prs_by_issue,
        claims_by_issue,
        _compute_propagation(
            old_tasks, new_tasks, set(changes_by_id), old_edges | new_edges
        ),
        changes_by_id,
    )
    edge_diff = EdgeDiff(
        tuple(sorted(new_edges - old_edges)), tuple(sorted(old_edges - new_edges))
    )
    return ctx, edge_diff


def build_impact_report(
    new_plan: ReplanPlan,
    snapshot: ImpactEvidenceSnapshot,
    *,
    old_plan: ReplanPlan | None = None,
) -> ImpactReport:
    """Build a deterministic 5-way impact-analysis report for a proposed replan."""
    evidence = snapshot.impact_evidence
    if evidence is None:
        evidence = ImpactEvidence(observation_errors=("missing_impact_evidence",))
    raw_errors = set(evidence.observation_errors)
    blockers = {f"observation_error:{err}" for err in raw_errors}
    for conflict in getattr(snapshot, "conflicts", ()):
        if isinstance(conflict, str) and (trimmed := conflict.strip()):
            if trimmed not in raw_errors:
                blockers.add(f"snapshot_conflict:{trimmed}")
    if old_plan is None:
        blockers.add(evidence.old_plan_missing_reason or "missing_old_plan")
    ctx, edge_diff = _prepare_analysis_context(new_plan, old_plan, evidence, blockers)
    items = tuple(
        _classify_subtask(tid, ctx)
        for tid in sorted(set(ctx.old_tasks) | set(ctx.new_tasks))
    )
    parent_diff = _build_parent_diff(
        new_plan, evidence, has_old_plan=old_plan is not None
    )
    if (parent_diff.added or parent_diff.removed) and all(
        i.classification is ImpactClassification.KEEP for i in items
    ):
        blockers.add("unexplained_parent_requirement_diff")
    return ImpactReport(
        items=items,
        parent_requirement_diff=parent_diff,
        edge_diff=edge_diff,
        revalidate_targets=tuple(
            sorted({t for i in items for t in i.revalidate_targets})
        ),
        blocking_reasons=tuple(sorted(blockers)),
    )


__all__ = ["ImpactEvidenceSnapshot", "build_impact_report"]
