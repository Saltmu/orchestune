from __future__ import annotations

import re
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace

from orchestune.dag.graph import build_dag
from orchestune.dag.models import SubTask
from orchestune.dag.similarity import DEFAULT_SIMILARITY_THRESHOLD
from orchestune.dependencies.resolution import legacy_merged_depends_on
from orchestune.forge import Forge, GitHubForge
from orchestune.issue_parsing import (
    FOOTPRINT_BLOCK_PATTERN,
    effective_parent_number,
    parse_task_from_issue,
)
from orchestune.labels import StatusLabel
from orchestune.ledger.status_labels import (
    PRIMARY_STATUS_LABELS,
    TERMINAL_ESCALATION_LABELS,
)
from orchestune.models import IssueRecord, Task

#: #1251: every open lifecycle state of a child task is a DAG node, so a
#: dependency that escalated still orders its dependents. Derived from the role
#: table so a new ACTIVE/ESCALATION label is picked up; EXTERNAL_LOCK is kept
#: for compatibility although it always coexists with a lifecycle label.
_OPEN_INTEGRATION_LABELS = (
    *PRIMARY_STATUS_LABELS,
    *TERMINAL_ESCALATION_LABELS,
    StatusLabel.EXTERNAL_LOCK,
)


@dataclass(frozen=True)
class DependencyIntegrationStates:
    """Parent-scoped dependency states needed by the merge blocking check."""

    integrated: frozenset[str]
    not_integrated: Mapping[str, str]


def build_issue_to_subtask_id_map(issues: list[IssueRecord]) -> dict[int, str]:
    import yaml

    issue_to_subtask_id = {}
    for issue in issues:
        match = FOOTPRINT_BLOCK_PATTERN.search(issue.body)
        if match:
            try:
                data = yaml.safe_load(match.group(1))
                if isinstance(data, dict):
                    sub_id = data.get("subtask_id")
                    if sub_id:
                        issue_to_subtask_id[issue.number] = str(sub_id)
            except yaml.YAMLError:
                pass
    return issue_to_subtask_id


def _with_merged_depends_on(task: Task, issue_to_subtask_id: dict[int, str]) -> Task:
    """#799: `Task.depends_on`は本文由来の文字列のみを保持するようになった
    （ネイティブ`blocked_by`は`Task.native_depends_on`にIssue番号のまま残る）。

    このモジュールの`_topological_order`/`_check_task_blocking`はいずれも
    `task.depends_on`のsubtask_id文字列だけを見て統合順序・ブロック伝播を
    決めており、この統合(integrator)処理は`parent_issue_number`で常に単一
    EPICへスコープされる（`_load_integration_issues`参照）ため、
    `legacy_merged_depends_on`で従来通りネイティブ依存をsubtask_id文字列へ
    変換して合成してよい（`dependency_resolution`が防ぐ別EPIC横断の衝突は
    そもそも起こらない）。
    """
    merged = legacy_merged_depends_on(task, issue_to_subtask_id)
    return replace(task, depends_on=merged) if merged != task.depends_on else task


def get_sorted_done_tasks(
    parent_issue_number: int,
    forge: Forge | None = None,
    ignore_patterns: Iterable[re.Pattern[str]] = (),
    threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
) -> tuple[list[Task], list[Task]]:
    """`status:done`タスクを依存関係のトポロジカル順に並べる。

    戻り値は`(sorted_done_tasks, unparsable_done_tasks)`。後者はFootprint YAMLから
    `subtask_id`を抽出できなかった`status:done`タスクで、マージ対象のIDに紐付けられない
    ため統合できない。

    `ignore_patterns`と`threshold`は既存呼び出しとの互換性を維持し、
    `orchestune-dag`/`orchestune-dispatch`と同じConflict Graphを構築するために
    `build_dag`へ渡す。統合順序（`topological_order`）自体は明示的な
    `depends_on`だけで決まり、類似度設定には左右されない。
    """
    sorted_done, unparsable, _ = load_integration_tasks(
        parent_issue_number,
        forge=forge,
        ignore_patterns=ignore_patterns,
        threshold=threshold,
    )
    return sorted_done, unparsable


def load_integration_tasks(
    parent_issue_number: int,
    forge: Forge | None = None,
    ignore_patterns: Iterable[re.Pattern[str]] = (),
    threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
) -> tuple[list[Task], list[Task], DependencyIntegrationStates]:
    """Load ordered done tasks and classify the parent's dependency states."""
    forge = forge or GitHubForge()
    done_issues = forge.list_issues_by_label(StatusLabel.DONE, state="all")
    if not done_issues:
        return [], [], DependencyIntegrationStates(frozenset(), {})
    parent_done = _filter_parent_done_issues(done_issues, parent_issue_number)
    if not _has_actionable_done_issue(parent_done):
        return [], [], DependencyIntegrationStates(frozenset(), {})
    done_issues, all_issues = _load_integration_issues(
        forge, parent_done, parent_issue_number
    )
    issue_to_subtask_id = build_issue_to_subtask_id_map(
        _unique_issues(all_issues) + done_issues
    )
    tasks = [
        _with_merged_depends_on(
            parse_task_from_issue(issue, issue_to_subtask_id), issue_to_subtask_id
        )
        for issue in _unique_issues(all_issues)
    ]
    order = _topological_order(tasks, threshold, ignore_patterns)
    candidates = [
        issue
        for issue in done_issues
        if "not-needed-review:pending" not in issue.labels
    ]
    sorted_done, unparsable = _order_done_tasks(candidates, issue_to_subtask_id, order)
    states = _dependency_integration_states(all_issues, issue_to_subtask_id)
    return sorted_done, unparsable, states


def _filter_parent_done_issues(
    done_issues: list[IssueRecord], parent_issue_number: int
) -> list[IssueRecord]:
    return [
        issue
        for issue in done_issues
        if effective_parent_number(issue) == parent_issue_number
    ]


def _has_actionable_done_issue(issues: list[IssueRecord]) -> bool:
    return any(
        issue.state != "CLOSED"
        and (issue.parent is None or issue.parent.get("state") != "CLOSED")
        and "not-needed-review:pending" not in issue.labels
        for issue in issues
    )


def _dependency_integration_states(
    issues: list[IssueRecord], issue_to_subtask_id: dict[int, str]
) -> DependencyIntegrationStates:
    integrated: set[str] = set()
    not_integrated: dict[str, str] = {}
    lifecycle_labels = (*PRIMARY_STATUS_LABELS, *TERMINAL_ESCALATION_LABELS)

    for issue in issues:
        subtask_id = issue_to_subtask_id.get(issue.number)
        if subtask_id is None:
            continue

        labels = set(issue.labels)
        if "not-needed-review:pending" in labels:
            not_integrated[subtask_id] = "not-needed-review:pending"
            continue
        if StatusLabel.NOT_NEEDED in labels or (
            StatusLabel.DONE in labels
            and (issue.state == "CLOSED" or "integration:included" in labels)
        ):
            integrated.add(subtask_id)
            continue

        # Open done tasks are candidates in this merge run. Their final state
        # is decided by `merged` or `unavailable_ids` inside the merger.
        if StatusLabel.DONE in labels and issue.state != "CLOSED":
            continue

        lifecycle_label = next(
            (str(label) for label in lifecycle_labels if label in labels),
            "unknown lifecycle state",
        )
        not_integrated[subtask_id] = lifecycle_label

    return DependencyIntegrationStates(
        integrated=frozenset(integrated), not_integrated=not_integrated
    )


def _load_integration_issues(
    forge: Forge, done: list[IssueRecord], parent_number: int
) -> tuple[list[IssueRecord], list[IssueRecord]]:
    issues = [
        issue
        for label in _OPEN_INTEGRATION_LABELS
        for issue in forge.list_issues_by_label(label, state="open")
    ]
    # not-needed is closed on completion yet still satisfies its dependents.
    issues.extend(forge.list_issues_by_label(StatusLabel.NOT_NEEDED, state="all"))
    issues.extend(done)
    return (
        [issue for issue in done if effective_parent_number(issue) == parent_number],
        _without_superseded_generations(
            [
                issue
                for issue in issues
                if effective_parent_number(issue) == parent_number
            ]
        ),
    )


def _without_superseded_generations(issues: list[IssueRecord]) -> list[IssueRecord]:
    """Keep one node per `subtask_id` when a not-needed generation was replaced.

    Replan retires the old generation as not-needed and keeps its body (and so
    its `parent_issue_number`) while the replacement reuses the `subtask_id`.
    A not-needed Issue is dropped when a live Issue or a newer Issue shares it.
    """
    identifiers = build_issue_to_subtask_id_map(issues)
    current: dict[str, tuple[bool, int]] = {}
    for issue in issues:
        subtask_id = identifiers.get(issue.number)
        if subtask_id is not None:
            rank = (StatusLabel.NOT_NEEDED not in issue.labels, issue.number)
            current[subtask_id] = max(current.get(subtask_id, rank), rank)
    return [
        issue
        for issue in issues
        if StatusLabel.NOT_NEEDED not in issue.labels
        or (subtask_id := identifiers.get(issue.number)) is None
        or current[subtask_id] == (False, issue.number)
    ]


def _unique_issues(issues: list[IssueRecord]) -> list[IssueRecord]:
    seen: set[int] = set()
    unique: list[IssueRecord] = []
    for issue in issues:
        if issue.number not in seen:
            seen.add(issue.number)
            unique.append(issue)
    return unique


def _topological_order(
    tasks: list[Task], threshold: float, ignore_patterns: Iterable[re.Pattern[str]]
) -> list[str]:
    known = {task.subtask_id for task in tasks if task.subtask_id}
    ignored: list[str] = []
    subtasks: list[SubTask] = []
    for task in tasks:
        if not task.subtask_id:
            continue
        # #1251: a reference outside the node set (unlabeled issue, other
        # EPIC, typo) loses only its own edge, not the whole EPIC's order.
        depends_on = tuple(dep for dep in task.depends_on if dep in known)
        ignored.extend(
            f"{task.subtask_id} -> {dep}" for dep in task.depends_on if dep not in known
        )
        subtasks.append(
            SubTask(
                id=task.subtask_id,
                description="",
                footprint=task.footprint,
                symbols=task.symbols,
                depends_on=depends_on,
                risk=task.risk,
                risk_reasons=(),
            )
        )
    if ignored:
        print(
            "Warning: Ignoring unknown dependencies while ordering integration: "
            + ", ".join(ignored),
            file=sys.stderr,
        )
    try:
        return build_dag(
            subtasks, threshold=threshold, ignore_patterns=ignore_patterns
        ).topological_order
    except Exception as error:  # noqa: BLE001 - boundary: report DAG ordering failure and retain the stable input order
        print(f"Warning: Failed to build DAG: {error}", file=sys.stderr)
        return [task.id for task in subtasks]


def _order_done_tasks(
    done_issues: list[IssueRecord], identifiers: dict[int, str], order: list[str]
) -> tuple[list[Task], list[Task]]:
    done = [
        _with_merged_depends_on(parse_task_from_issue(issue, identifiers), identifiers)
        for issue in done_issues
    ]
    unparsable = [task for task in done if not task.subtask_id]
    by_id = {task.subtask_id: task for task in done if task.subtask_id}
    sorted_done = [by_id.pop(task_id) for task_id in order if task_id in by_id]
    return sorted_done + list(by_id.values()), unparsable
