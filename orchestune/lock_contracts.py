"""claim.preflight と dispatch.locks が共有する外部ロック契約(DTO・定数)。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from orchestune.task_metadata import TaskMetadata

KIND_BRANCH = "branch"
KIND_PR = "pr"

MANAGED_REF_KIND_INTEGRATION_TEMP = "integration-temp"
MANAGED_REF_KIND_SEMANTIC_FIX = "semantic-fix"
MANAGED_REF_KIND_SIBLING_TASK = "sibling-task"
MANAGED_REF_KIND_PARENT_FINAL = "parent-final"

_HEX_SHA_RE = re.compile(r"[0-9a-fA-F]{40}")


def is_valid_commit_sha(value: object) -> bool:
    """Return True only for a full 40-character hexadecimal Git SHA."""
    return isinstance(value, str) and _HEX_SHA_RE.fullmatch(value) is not None


@dataclass(frozen=True)
class CompletedDependencyBranchEvidence:
    """One scan's observed canonical tip contained in the dependent launch base.

    This is neither a completion label nor historical merged-PR evidence. It is
    passed per (dependent issue, dependency issue), never persisted across scans.
    """

    branch_name: str
    base_ref: str
    head_sha: str


@dataclass(frozen=True)
class ParentManagedRefEvidence:
    """Read-only per-scan proof that one ref or PR is managed by a parent EPIC."""

    repository_id: str
    parent_issue_number: int
    ref_name: str
    kind: str
    head_sha: str
    attempt_id: str | None = None
    operation_id: str | None = None
    source_issue_number: int | None = None
    pr_number: int | None = None
    base_ref: str | None = None


@dataclass(frozen=True)
class ParentManagedRefDiagnostic:
    """Why a candidate parent-scoped ref or PR stayed in normal external-lock scan."""

    repository_id: str
    parent_issue_number: int
    target: str
    kind: str
    reason: str
    detail: str = ""


@dataclass(frozen=True)
class ParentManagedLockEvidence:
    """Read-only per-cycle lookup of verified parent-managed refs and PRs."""

    repository_id: str
    refs: Mapping[tuple[str, int, str], ParentManagedRefEvidence] = field(
        default_factory=dict
    )
    prs: Mapping[tuple[str, int, int], ParentManagedRefEvidence] = field(
        default_factory=dict
    )
    observed_ref_shas: Mapping[str, str] = field(default_factory=dict)
    diagnostics: tuple[ParentManagedRefDiagnostic, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "refs", MappingProxyType(dict(self.refs)))
        object.__setattr__(self, "prs", MappingProxyType(dict(self.prs)))
        object.__setattr__(
            self,
            "observed_ref_shas",
            MappingProxyType({k: v.lower() for k, v in self.observed_ref_shas.items()}),
        )
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))

    def observed_ref_sha(self, ref_name: str) -> str | None:
        sha = self.observed_ref_shas.get(ref_name)
        return sha if is_valid_commit_sha(sha) else None

    def ref_for(
        self, parent_issue_number: int | None, ref_name: str
    ) -> ParentManagedRefEvidence | None:
        if (
            not self.repository_id
            or parent_issue_number is None
            or parent_issue_number <= 0
        ):
            return None
        ev = self.refs.get((self.repository_id, parent_issue_number, ref_name))
        if ev is None:
            return None
        if (
            ev.repository_id != self.repository_id
            or ev.parent_issue_number != parent_issue_number
            or ev.ref_name != ref_name
            or not is_valid_commit_sha(ev.head_sha)
        ):
            return None
        return ev

    def pr_for(
        self, parent_issue_number: int | None, pr_number: int
    ) -> ParentManagedRefEvidence | None:
        if (
            not self.repository_id
            or parent_issue_number is None
            or parent_issue_number <= 0
        ):
            return None
        ev = self.prs.get((self.repository_id, parent_issue_number, pr_number))
        if ev is None:
            return None
        if (
            ev.repository_id != self.repository_id
            or ev.parent_issue_number != parent_issue_number
            or ev.pr_number != pr_number
            or not is_valid_commit_sha(ev.head_sha)
        ):
            return None
        return ev


@dataclass(frozen=True)
class ExternalLockConflict:
    """#787: 外部ロック1件分の理由。運用者が「なぜ起動しないのか」を追える最小単位。

    `files`は`branch`/`pr`種別でのみ埋まる。差分を取得できなかったブランチや
    changed filesが打ち切られたPRはfail closedでロックするため衝突ファイルを
    特定できず、種別だけで理由を表す。"""

    kind: str
    source: str
    files: tuple[str, ...] = ()


@dataclass
class ExternalLockScanResult:
    to_lock: list[TaskMetadata]
    to_unlock: list[TaskMetadata]
    # #787: 新規ロック(to_lock)だけでなく「前サイクルから継続してロック中の
    # タスク」も収録する。継続ロックはto_lock/to_unlockのどちらにも現れず、
    # 理由を引ける場所が他に無いため(#695の実例)。
    conflicts: dict[int, tuple[ExternalLockConflict, ...]] = field(default_factory=dict)
    # #1654: 人の確認待ち（ESCALATIONラベル付き）のタスク。ロック・解除の通知文を
    # 「解除されても自動起動しない」版へ切り替えるために使う。既定値付きなので
    # 既存の生成箇所（本体・テスト）は変更不要。
    escalated_issues: frozenset[int] = field(default_factory=frozenset)
    # #2691: 親配下の管理対象候補のうち通常照合に残した理由の診断一覧。
    diagnostics: tuple[ParentManagedRefDiagnostic, ...] = ()
