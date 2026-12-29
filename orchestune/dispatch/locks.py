"""外部ロック（Gitリモートブランチ・PRとの衝突）判定とfootprint逸脱検知。"""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Collection, Iterable, Mapping
from pathlib import Path
from typing import Protocol

from orchestune.branch_naming import build_task_branch_name
from orchestune.claim.distributed_footprint import (
    DistributedOccupancySnapshot,
    find_distributed_conflicts,
    remote_only_occupancies,
)
from orchestune.dependencies.assessment import (
    DependencyAssessment,
    DependencyState,
)
from orchestune.infra.git_cli import resolve_local_or_remote_branch, run_git
from orchestune.labels import StatusLabel
from orchestune.ledger.status_labels import TERMINAL_ESCALATION_LABELS
from orchestune.lock_contracts import (
    KIND_BRANCH,
    KIND_PR,
    CompletedDependencyBranchEvidence,
    ExternalLockConflict,
    ExternalLockScanResult,
    ParentManagedLockEvidence,
    is_valid_commit_sha,
)
from orchestune.models import PrRecord
from orchestune.pr_link_notice import pr_matches_issue
from orchestune.read_dependencies.git import (
    WriteCollectionResult,
    WriteCollectionStatus,
)
from orchestune.task_branch_resolution import (
    BranchCapability,
    TaskBranchResolution,
)
from orchestune.task_metadata import TaskMetadata

_HOTSPOT_PATTERNS = (
    re.compile(
        r"(^|/)(package\.json|poetry\.lock|uv\.lock|package-lock\.json|"
        r"yarn\.lock|pnpm-lock\.yaml)$"
    ),
    re.compile(r"(^|/)src/routes\.py$"),
    re.compile(r"(^|/)src/routes/.*"),
)


def _is_hotspot(path: str) -> bool:
    """ほぼ全タスクが触れうる「ホットスポットファイル」かどうかを判定する。

    footprint逸脱検知(check_footprint_deviation)・外部ロック判定
    (scan_external_locks)の双方で、これらのファイルだけの重複・変更は
    無視する(#200, #209)。"""
    return any(pattern.search(path) for pattern in _HOTSPOT_PATTERNS)


KIND_BRANCH_DIFF_UNKNOWN = "branch-diff-unknown"
KIND_PR_FILES_TRUNCATED = "pr-files-truncated"
KIND_REMOTE_LEASE = "remote-lease"


def _collect_branch_footprints(
    remote_branches: Iterable[tuple[str, tuple[str, ...] | None]],
    active_set: set[str],
) -> tuple[list[tuple[str, set[str]]], list[str]]:
    branch_footprints: list[tuple[str, set[str]]] = []
    unknown_branches: list[str] = []
    for branch, changed_files in list(remote_branches):
        if branch in active_set:
            continue
        if changed_files is None:
            unknown_branches.append(branch)
        else:
            branch_footprints.append((branch, set(changed_files)))
    return sorted(branch_footprints), sorted(unknown_branches)


class LockDependencyView(Protocol):
    """外部ロック除外判定(#869)が依存側を読むための最小限read-only view。

    `CycleContext`(#868)はこのProtocolを構造的に満たすため、実運用では
    `phase.rebase`がそのまま`CycleContext`をこの型として渡す。構造的部分型
    として使うため実装側に継承も`@runtime_checkable`も要求しない。
    """

    def task(self, issue_number: int) -> TaskMetadata | None: ...

    def assess_dependencies(self, issue_number: int) -> DependencyAssessment | None: ...

    def canonical_branch(self, issue_number: int) -> str | None: ...

    def branch_resolution(self, issue_number: int) -> TaskBranchResolution | None: ...


def _direct_dependency_canonical_branches(
    task: TaskMetadata,
    view: LockDependencyView,
) -> frozenset[str]:
    """taskの直接の`depends_on`が指す依存元タスクの正規ブランチ名の集合。

    #799: 依存元の同定は`view.assess_dependencies`が親Issueでスコープして
    解決したIssue番号で行う。未解決の依存（親不明・曖昧・依存先欠落）は
    どの依存元も指すか分からないため、ここでは含めない
    （＝そのぶん通常の衝突判定からは除外されず、fail closedのまま残る）。

    #796: スタッキング起動(`orchestune.dispatch.launch.service._get_stack_eligible_tasks`)
    は依存元ブランチをbaseに積むため、依存元のPR・ブランチとの重複は
    「Orchestune管理外の衝突」ではない。`_is_task_stack_eligible`はスタック時に
    baseへ入るのが直接依存1本だけであることを前提にしているため、除外もそれに
    揃えて直接依存に限る（祖先依存はここでは解決しない）。

    Codexレビュー対応(PR#797 P2): 既定prefixと食い違う任意の実行中branchは
    スタッキング取り込みの証拠にならないため除外しない。ただし#783の共通
    Resolverが正規branch不在と一意なupstream OPEN PRを検証し、FETCH_MERGE能力を
    与えたfallback branchは実際のstacking baseなので除外対象に含める。過去の
    LaunchFact branchと現在のresolutionが一致しなくなった場合（候補の曖昧化等）は
    証拠を再構築できないため、意図的に除外せず外部lockへ倒す。

    `depends_on`が指す依存が1件でも未解決（親不明・曖昧・候補集合に見つからない
    等）の場合は、他の依存が解決済みでも一切除外しない。fail closedのまま、
    従来通り衝突判定に残る。

    Codexレビュー対応(PR#797 P2, Finding 4): 依存元が実効完了
    (`DependencyState.COMPLETED`: DONE/NOT_NEEDED/同一サイクル完了/検証済み
    先行マージ)に到達している場合は除外しない。`_is_task_stack_eligible`は
    実効完了した依存を`stackable_deps`に加えない（＝スタックのbaseとして
    選ばれない）ため、依存元が実効完了した時点でこのタスクは（`status:queued`
    へ昇格した上で）通常のparent/mainからそのまま起動され得る。このときの
    依存元PR・ブランチとの重複は、Integratorのマージが未完了で実際にはbaseへ
    取り込まれていない変更を意味しうる、正真正銘の外部衝突であり除外しては
    ならない。完了依存の現在先端が通常起動baseへ取り込み済みの場合だけ、
    別経路の走査限定証拠で除外する（#1162）。本helperのスタッキング条件は維持する。

    Codexレビュー対応(PR#797 P2, Finding 5): タスク自身が`status:blocked`で
    ない場合は除外しない。`_get_stack_eligible_tasks`がbaseを割り当てるのは
    `issues.blocked`のみで、スタッキングはタスクが`status:blocked`の間しか
    起こらない。`status:queued`のタスクは通常、依存が解決済みだからqueuedに
    昇格しているはずだが、`orchestune.consistency.invariants.status`の
    `QUEUED_WITH_UNRESOLVED_DEPENDENCIES`が検知・修復する異常系として、
    依存未解決のまま`status:queued`になり得る（repair実行前の一時的な状態）。
    このとき`_filter_queued_candidates`はfootprintや`depends_on`を見ずに
    候補として扱うため、除外を適用すると依存元の変更が実際には入っていない
    baseから起動されてしまう。
    """
    if StatusLabel.BLOCKED not in task.status_labels:
        return frozenset()
    assessment = view.assess_dependencies(task.issue_number)
    # #799レビュー指摘(Codex P2): 依存の一部でも未解決（親不明・曖昧・依存先
    # 欠落）なら、他の依存が解決済みでも一切除外しない。`_is_task_stack_eligible`
    # は未解決が1件でもあればスタック不可と判定するため、このタスクは
    # スタックされず通常のparent/mainから起動され得る——その場合、解決済み
    # だった依存元ブランチとの重複も正真正銘の外部衝突であり、部分的に
    # 除外してしまうとfail closedの原則（本Issueの受け入れ基準）が崩れる。
    if assessment is None or assessment.unresolved:
        return frozenset()
    excluded: set[str] = set()
    for dep in assessment.resolved:
        if dep.state is DependencyState.COMPLETED:
            continue
        dep_task = view.task(dep.issue_number)
        actual_branch = view.canonical_branch(dep.issue_number)
        if dep_task is None or actual_branch is None:
            continue
        canonical_branch = build_task_branch_name(dep.issue_number, dep_task.subtask_id)
        if actual_branch == canonical_branch:
            excluded.add(actual_branch)
            continue
        resolution = view.branch_resolution(dep.issue_number)
        if (
            resolution is not None
            and resolution.branch_name == actual_branch
            and resolution.allows(BranchCapability.FETCH_MERGE)
        ):
            excluded.add(actual_branch)
    return frozenset(excluded)


def _is_dependency_pr(pr: PrRecord, dependency_branches: frozenset[str]) -> bool:
    """PRが依存元タスクの正規ブランチそのものだと確実に同定できる場合のみ`True`。

    Codexレビュー対応(PR#797): `pr_matches_issue`はPRのタイトル・本文中の
    `#N`言及だけでも一致するため、依存元のIssue番号を(意図的か偶然かを問わず)
    言及しているだけの無関係なPR――フォーク由来を含む――まで、その言及だけで
    ロック判定から除外できてしまう。除外は依存元の正規ブランチ名との完全一致
    (`_direct_dependency_canonical_branches`、`build_task_branch_name`)と、
    `is_cross_repository is False`（同一リポジトリ由来だと確認できる場合のみ。
    `None`＝不明もfail closedで除外しない）に限定する。
    """
    return pr.is_cross_repository is False and pr.head_ref in dependency_branches


def _is_dependency_branch(branch: str, dependency_branches: frozenset[str]) -> bool:
    return branch in dependency_branches


def _completed_dependency_candidates(
    task: TaskMetadata,
    view: LockDependencyView,
    parent_issue_number: int | None,
) -> dict[int, str]:
    """Identify completed direct dependencies whose canonical tip may be verified."""
    if (
        not {StatusLabel.BLOCKED, StatusLabel.QUEUED}.intersection(task.status_labels)
        or parent_issue_number is None
        or parent_issue_number <= 0
        or task.parent_number != parent_issue_number
    ):
        return {}
    assessment = view.assess_dependencies(task.issue_number)
    if assessment is None or assessment.unresolved:
        return {}
    candidates = {}
    for dep in assessment.resolved:
        if dep.state is not DependencyState.COMPLETED:
            continue
        dep_task = view.task(dep.issue_number)
        if (
            dep_task is None
            or dep_task.issue_number != dep.issue_number
            or dep_task.parent_number != parent_issue_number
            or not dep_task.subtask_id.strip()
        ):
            continue
        branch = build_task_branch_name(dep.issue_number, dep_task.subtask_id)
        if view.canonical_branch(dep.issue_number) == branch:
            candidates[dep.issue_number] = branch
    return candidates


def _validated_completed_dependency_evidence(
    task: TaskMetadata,
    view: LockDependencyView,
    evidence: Mapping[tuple[int, int], CompletedDependencyBranchEvidence],
) -> tuple[CompletedDependencyBranchEvidence, ...]:
    """Recheck identity, lifecycle, parent/base and SHA immediately before use."""
    if not evidence:
        return ()
    candidates = _completed_dependency_candidates(task, view, task.parent_number)
    return tuple(
        proof
        for dep_issue, branch in candidates.items()
        if (proof := evidence.get((task.issue_number, dep_issue))) is not None
        and proof.branch_name == branch
        and proof.base_ref == f"parent/issue-{task.parent_number}"
        and re.fullmatch(r"[0-9a-fA-F]{40}", proof.head_sha)
    )


def _is_completed_dependency_pr(
    pr: PrRecord, evidence: tuple[CompletedDependencyBranchEvidence, ...]
) -> bool:
    return (
        pr.state in {"OPEN", "MERGED"}
        and pr.is_cross_repository is False
        and any(
            pr.head_ref == proof.branch_name
            and pr.base_ref == proof.base_ref
            and pr.head_sha == proof.head_sha
            for proof in evidence
        )
    )


def _is_parent_managed_pr(
    task: TaskMetadata,
    pr: PrRecord,
    parent_managed_evidence: ParentManagedLockEvidence | None,
) -> bool:
    """Return True only when a PR matches verified same-repo parent evidence."""
    if parent_managed_evidence is None or pr.is_cross_repository is not False:
        return False
    if not is_valid_commit_sha(pr.head_sha):
        return False
    ev = parent_managed_evidence.pr_for(task.parent_number, pr.number)
    if ev is None:
        return False
    return (
        ev.ref_name == pr.head_ref
        and ev.head_sha.lower() == pr.head_sha.lower()
        and (ev.base_ref is None or ev.base_ref == pr.base_ref)
    )


def _is_parent_managed_branch(
    task: TaskMetadata,
    branch: str,
    parent_managed_evidence: ParentManagedLockEvidence | None,
) -> bool:
    """Return True only when a remote ref matches verified parent evidence and tip."""
    if parent_managed_evidence is None:
        return False
    ev = parent_managed_evidence.ref_for(task.parent_number, branch)
    if ev is None:
        return False
    observed_sha = parent_managed_evidence.observed_ref_sha(branch)
    return observed_sha is not None and observed_sha == ev.head_sha.lower()


def _external_prs(
    task: TaskMetadata,
    prs: list[PrRecord],
    active_set: set[str],
    dependency_branches: frozenset[str],
    completed_evidence: tuple[CompletedDependencyBranchEvidence, ...],
    parent_managed_evidence: ParentManagedLockEvidence | None = None,
) -> list[PrRecord]:
    return sorted(
        (
            pr
            for pr in prs
            if pr.head_ref not in active_set
            and not pr_matches_issue(pr, task.issue_number, task.subtask_id)
            and not _is_dependency_pr(pr, dependency_branches)
            and not _is_completed_dependency_pr(pr, completed_evidence)
            and not _is_parent_managed_pr(task, pr, parent_managed_evidence)
        ),
        key=lambda pr: pr.number,
    )


def _overlapping_files(
    task_footprint: set[str], other_files: Iterable[str]
) -> tuple[str, ...]:
    overlap = task_footprint & {path for path in other_files if not _is_hotspot(path)}
    return tuple(sorted(overlap))


def _collect_task_conflicts(
    task: TaskMetadata,
    active_set: set[str],
    prs: list[PrRecord],
    branch_footprints: list[tuple[str, set[str]]],
    unknown_branches: list[str],
    dependency_branches: frozenset[str],
    completed_evidence: tuple[CompletedDependencyBranchEvidence, ...],
    parent_managed_evidence: ParentManagedLockEvidence | None = None,
) -> tuple[ExternalLockConflict, ...]:
    """タスクが外部ロックされる理由をすべて集める。空タプルなら衝突なし。

    並びは決定的（ブランチ名昇順→PR番号昇順→fail closed種別）。Issueコメントの
    dedupは本文の完全一致で行うため、同じ衝突集合からは毎回同じ本文が要る。

    `dependency_branches`（#796）および`parent_managed_evidence`（#2691）に
    一致するPR・ブランチは、`branch-diff-unknown`/`pr-files-truncated`による
    fail closedも含めて衝突の母集団から除外する。
    """
    task_footprint = {path for path in task.footprint if not _is_hotspot(path)}
    if not task_footprint:
        return ()
    external_prs = _external_prs(
        task,
        prs,
        active_set,
        dependency_branches,
        completed_evidence,
        parent_managed_evidence,
    )
    excluded = dependency_branches | frozenset(
        proof.branch_name for proof in completed_evidence
    )
    is_excl = lambda b: _is_dependency_branch(b, excluded) or _is_parent_managed_branch(  # noqa: E731
        task, b, parent_managed_evidence
    )
    return (
        *(
            ExternalLockConflict(KIND_BRANCH, branch, files)
            for branch, footprint in branch_footprints
            if not is_excl(branch)
            and (files := _overlapping_files(task_footprint, footprint))
        ),
        *(
            ExternalLockConflict(KIND_PR, f"#{pr.number}", files)
            for pr in external_prs
            if (files := _overlapping_files(task_footprint, pr.changed_files))
        ),
        *(
            ExternalLockConflict(KIND_BRANCH_DIFF_UNKNOWN, branch)
            for branch in unknown_branches
            if not is_excl(branch)
        ),
        *(
            ExternalLockConflict(KIND_PR_FILES_TRUNCATED, f"#{pr.number}")
            for pr in external_prs
            if pr.is_files_truncated
        ),
    )


def _escalated_issue_numbers(tasks: Iterable[TaskMetadata]) -> frozenset[int]:
    """#1654: 人の確認待ち（ESCALATIONラベル付き）のIssue番号。done/not-neededも含む。"""
    return frozenset(
        task.issue_number
        for task in tasks
        if any(label in task.status_labels for label in TERMINAL_ESCALATION_LABELS)
    )


def _distributed_conflicts(
    task: TaskMetadata,
    distributed: DistributedOccupancySnapshot | None,
    *,
    ignore_patterns: tuple[re.Pattern[str], ...] = (),
) -> tuple[ExternalLockConflict, ...]:
    if distributed is None:
        return ()
    if distributed.read_error is not None:
        return (ExternalLockConflict(KIND_REMOTE_LEASE, "remote-lease(read-error)"),)
    remote_only = remote_only_occupancies(distributed)
    matched = find_distributed_conflicts(
        task,
        remote_only,
        candidate_owner_kind="dispatch",
        ignore_patterns=ignore_patterns,
    )
    task_footprint = {path for path in task.footprint if not _is_hotspot(path)}
    results: list[ExternalLockConflict] = []
    for occ in matched:
        source = (
            f"remote-lease(#{occ.issue_number})"
            if occ.issue_number > 0
            else "remote-lease(unparseable)"
        )
        files = (
            ()
            if occ.is_unparseable_lease or occ.is_repository_reservation
            else _overlapping_files(task_footprint, occ.footprint)
        )
        results.append(ExternalLockConflict(KIND_REMOTE_LEASE, source, files))
    results.sort(key=lambda c: (c.source, c.files))
    return tuple(results)


def _scan_single_task_conflicts(
    task: TaskMetadata,
    *,
    active_set: set[str],
    prs: list[PrRecord],
    branch_footprints: list[tuple[str, set[str]]],
    unknown_branches: list[str],
    view: LockDependencyView,
    completed_dependency_evidence: Mapping[
        tuple[int, int], CompletedDependencyBranchEvidence
    ],
    distributed_occupancies: DistributedOccupancySnapshot | None,
    parent_managed_evidence: ParentManagedLockEvidence | None = None,
) -> tuple[ExternalLockConflict, ...]:
    dependency_branches = _direct_dependency_canonical_branches(task, view)
    evidence = _validated_completed_dependency_evidence(
        task, view, completed_dependency_evidence
    )
    local_conflicts = _collect_task_conflicts(
        task,
        active_set,
        prs,
        branch_footprints,
        unknown_branches,
        dependency_branches,
        evidence,
        parent_managed_evidence,
    )
    ignore_patterns = tuple(
        getattr(getattr(view, "config", None), "dag_ignore_patterns", ())
    )
    return (
        *local_conflicts,
        *_distributed_conflicts(
            task, distributed_occupancies, ignore_patterns=ignore_patterns
        ),
    )


def _is_ineligible_for_external_lock(
    task: TaskMetadata,
    completed_issue_numbers: Collection[int],
) -> bool:
    return (
        StatusLabel.DONE in task.status_labels
        or StatusLabel.NOT_NEEDED in task.status_labels
        or StatusLabel.IN_PROGRESS in task.status_labels
        or task.issue_number in completed_issue_numbers
    )


def _record_task_scan_outcome(
    task: TaskMetadata,
    conflicts: tuple[ExternalLockConflict, ...],
    to_lock: list[TaskMetadata],
    to_unlock: list[TaskMetadata],
    conflicts_by_issue: dict[int, tuple[ExternalLockConflict, ...]],
) -> None:
    locked = StatusLabel.EXTERNAL_LOCK in task.status_labels
    if conflicts:
        conflicts_by_issue[task.issue_number] = conflicts
        if not locked:
            to_lock.append(task)
    elif locked:
        to_unlock.append(task)


def scan_external_locks(
    queued_tasks: list[TaskMetadata],
    remote_branches: Iterable[tuple[str, tuple[str, ...] | None]],
    prs: list[PrRecord],
    active_branches: Iterable[str],
    view: LockDependencyView,
    *,
    completed_dependency_evidence: Mapping[
        tuple[int, int], CompletedDependencyBranchEvidence
    ]
    | None = None,
    distributed_occupancies: DistributedOccupancySnapshot | None = None,
    completed_issue_numbers: Collection[int] = (),
    parent_managed_evidence: ParentManagedLockEvidence | None = None,
) -> ExternalLockScanResult:
    """`view`(#869)は`depends_on`の依存識別・実効状態(`DependencyAssessment`)・
    正規branchの参照に使う。実運用(`phase.rebase._decide_external_lock_sync`)
    は`CycleContext`自身を渡し、そこで既に構築済みの依存解決を再利用する。
    #1162: completed_dependency_evidenceは直接依存ごとの現在先端取り込み証拠。
    #2691: parent_managed_evidenceは親ごとの管理対象ref/PRの読み取り専用根拠。
    """
    active_set, completed_set = set(active_branches), frozenset(completed_issue_numbers)
    branch_footprints, unknown_branches = _collect_branch_footprints(
        remote_branches, active_set
    )
    dep_evidence = completed_dependency_evidence or {}
    to_lock: list[TaskMetadata] = []
    to_unlock: list[TaskMetadata] = []
    conflicts_by_issue: dict[int, tuple[ExternalLockConflict, ...]] = {}
    for task in queued_tasks:
        if _is_ineligible_for_external_lock(task, completed_set):
            if StatusLabel.EXTERNAL_LOCK in task.status_labels:
                to_unlock.append(task)
            continue
        conflicts = _scan_single_task_conflicts(
            task,
            active_set=active_set,
            prs=prs,
            branch_footprints=branch_footprints,
            unknown_branches=unknown_branches,
            view=view,
            completed_dependency_evidence=dep_evidence,
            distributed_occupancies=distributed_occupancies,
            parent_managed_evidence=parent_managed_evidence,
        )
        _record_task_scan_outcome(
            task, conflicts, to_lock, to_unlock, conflicts_by_issue
        )
    diags = parent_managed_evidence.diagnostics if parent_managed_evidence else ()
    return ExternalLockScanResult(
        to_lock,
        to_unlock,
        conflicts_by_issue,
        _escalated_issue_numbers(queued_tasks),
        diags,
    )


_CONFLICT_KIND_LABELS = {
    KIND_BRANCH: "リモートブランチ",
    KIND_PR: "PR",
    KIND_REMOTE_LEASE: "リモートリース",
}

NOTICE_KIND_EXTERNAL_LOCK = "external-lock"

_RELEASE_NOTICE = (
    "🔓 外部ロックを解除しました（`status:external-lock` を外しました）。\n\n"
    "衝突していた変更が解消されたため、次のディスパッチサイクルから"
    "起動候補に戻ります。"
)

# #1654: エスカレーション中のタスクには「起動候補に戻ります」が事実と違う。
# 本文に `status:blocked-human-review` や孤立PR/重複PRのmarkerを書かない。
# validate_escalation_reason がそれらを含むコメントを「エスカレーション通知」と
# みなし、孤立PRの通知より後にあると --adopt-pr が拒否されるため。
_ESCALATED_LOCK_NOTICE_NOTE = (
    "このタスクは人の確認待ち（エスカレーション）です。"
    "ロックが解除されても自動では起動しません。"
    "ロック中は孤立 PR の採用（`orchestune agent claim --apply --adopt-pr`）も受け付けられないため、"
    "解除を待ってから直前のエスカレーション通知の手順に従ってください。"
)

_ESCALATED_RELEASE_NOTICE = (
    "🔓 外部ロックを解除しました（`status:external-lock` を外しました）。\n\n"
    "ただし、このタスクは人の確認待ち（エスカレーション）のため、自動では起動しません。"
    "直前のエスカレーション通知の手順に従ってください"
    "（孤立 PR の案内がある場合は、ここから `orchestune agent claim --apply --adopt-pr` を実行できます）。"
)


def describe_conflict(conflict: ExternalLockConflict) -> str:
    """1行に収まる衝突の要約。

    サイクルサマリーのテキスト経路（stderr）にそのまま載るため、ASCIIだけで
    組む。`local-ci.ps1`を使うWindowsのコンソール（cp932）で壊れないため。
    """
    if conflict.kind == KIND_BRANCH_DIFF_UNKNOWN:
        return f"{conflict.source} (diff unavailable)"
    if conflict.kind == KIND_PR_FILES_TRUNCATED:
        return f"{conflict.source} (file list truncated)"
    if conflict.kind == KIND_REMOTE_LEASE and not conflict.files:
        return f"{conflict.source} (fail-closed)"
    return f"{conflict.source} [{', '.join(conflict.files)}]"


def _fail_closed_lines(conflicts: tuple[ExternalLockConflict, ...]) -> list[str]:
    """fail closed由来のロックは件数へ丸める。

    衝突ファイルを特定できない以上ブランチ名を並べても手掛かりにならず、
    一時的な取得失敗のたびに本文が変わるとIssueコメントが連投になる
    （通知の重複判定は本文の完全一致で行う）。"""
    lines = []
    unknown = sum(1 for c in conflicts if c.kind == KIND_BRANCH_DIFF_UNKNOWN)
    truncated = sum(1 for c in conflicts if c.kind == KIND_PR_FILES_TRUNCATED)
    if unknown:
        lines.append(
            f"- 差分を取得できないリモートブランチが {unknown} 件あるため、"
            "保守的にロックしています。"
        )
    if truncated:
        lines.append(
            f"- 変更ファイル一覧を完全に取得できないPRが {truncated} 件あるため、"
            "保守的にロックしています。"
        )
    return lines


_CONFLICT_KIND_ORDER = {
    KIND_BRANCH: 0,
    KIND_PR: 1,
    KIND_REMOTE_LEASE: 2,
}


def _notice_sort_key(
    conflict: ExternalLockConflict, sorted_files: tuple[str, ...]
) -> tuple[int, int, int, str, tuple[str, ...]]:
    kind_rank = _CONFLICT_KIND_ORDER.get(conflict.kind, 99)
    if (
        conflict.kind == KIND_PR
        and conflict.source.startswith("#")
        and conflict.source[1:].isdigit()
    ):
        return (kind_rank, 0, int(conflict.source[1:]), conflict.source, sorted_files)
    return (kind_rank, 1, 0, conflict.source, sorted_files)


def render_external_lock_notice(
    conflicts: tuple[ExternalLockConflict, ...], *, escalated: bool = False
) -> str:
    """ロック理由をIssueコメント本文（Markdown）へ整形する。"""
    lines = [
        "🔒 このタスクは外部ロック中です（`status:external-lock`）。",
        "",
        "他の変更とfootprintが重なっているため、衝突が解消されるまで自動起動しません。",
        "",
    ]
    identified = sorted(
        (
            (c, tuple(sorted(dict.fromkeys(c.files))))
            for c in conflicts
            if c.kind in _CONFLICT_KIND_LABELS
        ),
        key=lambda item: _notice_sort_key(item[0], item[1]),
    )
    if identified:
        lines.extend(
            [
                "| 衝突相手 | 種別 | 衝突ファイル |",
                "| --- | --- | --- |",
            ]
        )
        lines.extend(
            f"| `{conflict.source}` | {_CONFLICT_KIND_LABELS[conflict.kind]} | "
            f"{', '.join(f'`{path}`' for path in files)} |"
            for conflict, files in identified
        )
        lines.append("")
    lines.extend(_fail_closed_lines(conflicts))
    if not identified:
        lines.append("")
    lines.append(
        "衝突相手がマージ・削除されると、次のディスパッチサイクルで自動的に解除されます。"
    )
    if escalated:
        lines.extend(["", _ESCALATED_LOCK_NOTICE_NOTE])
    return "\n".join(lines)


def render_external_lock_release_notice(*, escalated: bool = False) -> str:
    return _ESCALATED_RELEASE_NOTICE if escalated else _RELEASE_NOTICE


def _parse_numstat_line(
    line: str, declared: set[str], min_changed_lines: int
) -> str | None:
    line = line.strip()
    if not line:
        return None
    parts = line.split("\t")
    if len(parts) != 3:
        return None
    added_str, deleted_str, path = parts
    if path in declared:
        return None
    if _is_hotspot(path):
        print(
            f"Warning: Footprint deviation detected on hotspot file '{path}', "
            "skipping Conflict Graph recompute.",
            file=sys.stderr,
        )
        return None
    if added_str == "-" or deleted_str == "-":
        changed_lines = min_changed_lines + 1
    else:
        changed_lines = int(added_str) + int(deleted_str)
    return path if changed_lines > min_changed_lines else None


def check_footprint_deviation(
    worktree_path: str | Path,
    declared_footprint: tuple[str, ...],
    base: str = "origin/main",
    min_changed_lines: int = 0,
) -> list[str] | None:
    resolved_base = resolve_local_or_remote_branch(
        worktree_path, base, prefer_remote=base.startswith("parent/")
    )
    try:
        result = run_git(
            ["diff", "--numstat", f"{resolved_base}...HEAD"],
            cwd=worktree_path,
            check=True,
        )
    except (subprocess.CalledProcessError, OSError):
        return None

    declared = set(declared_footprint)
    deviated: list[str] = []
    for line in result.stdout.splitlines():
        path = _parse_numstat_line(line, declared, min_changed_lines)
        if path is not None:
            deviated.append(path)
    return deviated


def _strip_remote_prefix(branch: str, remote: str = "origin") -> str:
    """#194: `git branch -r`由来のリモート名プレフィックスを剥がし、
    PRのheadRefName・ディスパッチャ自身のブランチ名と同じ名前空間に正規化する。"""
    prefix = f"{remote}/"
    return branch[len(prefix) :] if branch.startswith(prefix) else branch


def compute_footprint_deviations_from_write_set(
    write_set: object,
    declared_footprint: tuple[str, ...],
) -> tuple[str, ...] | None:
    """Return undeclared paths from a complete ``WriteCollectionResult``.

    Unlike ``check_footprint_deviation``, this function never filters out
    hotspots, single-line edits, DAG ignore patterns, or allowlisted paths.
    Returns ``None`` when the write set is incomplete/unavailable (fail-closed).
    """
    if (
        not isinstance(write_set, WriteCollectionResult)
        or write_set.status is not WriteCollectionStatus.COMPLETE
        or write_set.entries is None
    ):
        return None
    declared = set(declared_footprint)
    deviated: set[str] = set()
    for entry in write_set.entries:
        for path in (entry.old_path, entry.new_path):
            if path is not None and path not in declared:
                deviated.add(path)
    return tuple(sorted(deviated))
