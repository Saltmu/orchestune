"""Data models shared by DAG parsing and graph operations."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Literal

import orchestune.config_contracts as config_contracts
import orchestune.footprint_paths as footprint_paths

_IGNORED_FOOTPRINT_PATTERNS = (
    re.compile(r"(^|/)pyproject\.toml$"),
    re.compile(r"(^|/)poetry\.lock$"),
    # #844: uv移行後もPoetry時代のfootprint除外挙動と対称にするため、
    # poetry.lockと同様にuv.lockも組み込み除外へ含める。
    re.compile(r"(^|/)uv\.lock$"),
    re.compile(r"(^|/)logging\.py$"),
    re.compile(r"(^|/)logger\.py$"),
    re.compile(r"(^|/)config\.py$"),
    re.compile(r"(^|/)settings\.py$"),
)

# orchestune.toml / pyproject.toml の [tool.orchestune] のキーのうち、
# DAG計算ツール（orchestune-dag/orchestune-provision）専用でdispatcher
# 自身の引数ではないもの（#398/#404/#407）。dispatcher.pyの未知キー検知が
# これらをtypoと誤判定してクラッシュしないよう、ここで一元管理する
# （#415レビュー指摘: `dag_`prefixによる無条件許可は`dag_ignore_pattern`
# のようなtypoまで黙って見逃してしまうため、完全一致リストのまま
# 定義場所だけを一元化し、新しい共有DAGキーを追加するextract_*関数の
# すぐ側に追記させることで手動追記漏れを防ぐ）。
#
# #415レビュー再指摘: dispatcher.pyはこのセットを、他の設定キーのような
# ハイフン→アンダースコア正規化を経た後の名前とではなく、config_dataの
# 生のキー文字列と直接比較する（正規化後に比較すると、`dag_similarity-
# threshold`のような区切り文字混在のtypoまで正規のスペリングへ丸め込まれて
# "unknown key"検知をすり抜けてしまい、しかもextract_*関数は生のキーでしか
# 値を読まないため気づかれないまま黙って無視されてしまう）。そのため
# ここには、extract_*関数が実際に受け付ける2つの正規のスペリング
# （全部アンダースコア／全部ハイフン）を両方とも列挙する。
DAG_TOOL_CONFIG_KEYS = frozenset(
    {
        "dag_ignore_patterns",
        "dag-ignore-patterns",
        "dag_hotspot_patterns",
        "dag-hotspot-patterns",
        "dag_hotspot_ignore_patterns",
        "dag-hotspot-ignore-patterns",
        "dag_similarity_threshold",
        "dag-similarity-threshold",
    }
)


def _compile_regex_patterns(
    patterns: Iterable[str], key_name: str
) -> tuple[re.Pattern[str], ...]:
    # A malicious/pathological pattern doesn't only fail with `re.error`:
    # an oversized repetition count (`a{9999...}`) raises `OverflowError`,
    # and ~500+ nested groups raise `RecursionError` (Codex review, #441).
    # `re.compile` is the only operation here, so any failure compiling
    # user-supplied config data is a config problem, not an internal bug —
    # The regex compiler exposes implementation-specific exception types, so
    # this boundary translates any compile failure into a config diagnostic.
    try:
        return tuple(re.compile(pattern) for pattern in patterns)
    except Exception as e:  # noqa: BLE001 - boundary: convert regex compiler failures into ConfigError
        raise config_contracts.ConfigError(f"invalid {key_name!r} regex: {e}") from e


def _extract_regex_pattern_list(
    config: dict[str, Any], underscore_key: str, hyphen_key: str
) -> list[str]:
    patterns = config.get(underscore_key)
    if patterns is None:
        patterns = config.get(hyphen_key, [])
    # 空文字列はre.compile("")で有効な正規表現になり、あらゆるパスに
    # マッチしてしまうため、文字列であることに加えて空でないことも検証する（#404レビュー指摘）。
    if not isinstance(patterns, list) or not all(
        isinstance(p, str) and p for p in patterns
    ):
        raise config_contracts.ConfigError(
            f"{underscore_key!r} (or {hyphen_key!r}) must be a list of "
            "non-empty strings"
        )
    return patterns


def compile_extra_ignore_patterns(
    patterns: Iterable[str],
) -> tuple[re.Pattern[str], ...]:
    """Compile user-supplied regex strings for use as extra ignore patterns.

    Raises ConfigError if any pattern is not a valid regular expression.
    """
    return _compile_regex_patterns(patterns, "dag_ignore_patterns")


def extract_dag_ignore_patterns(config: dict[str, Any]) -> list[str]:
    """Validate and return the `dag_ignore_patterns` list from a loaded config dict.

    Shared by orchestune-dag (dag_cli.py) and orchestune-dispatch
    (dispatcher.py), which may both read this setting from the same
    orchestune.toml / pyproject.toml `[tool.orchestune]` table.

    Every other dispatcher setting in that file is written with hyphens
    (e.g. `max-concurrent`) and normalized internally, so `dag-ignore-patterns`
    is accepted as an alias for `dag_ignore_patterns` to avoid a silently
    no-op config for users following that convention (#404 review).
    """
    return _extract_regex_pattern_list(
        config, "dag_ignore_patterns", "dag-ignore-patterns"
    )


def compile_hotspot_patterns(
    patterns: Iterable[str],
) -> tuple[re.Pattern[str], ...]:
    """Compile user-supplied regex strings for extra shared-contract hotspots."""
    return _compile_regex_patterns(patterns, "dag_hotspot_patterns")


def extract_dag_hotspot_patterns(config: dict[str, Any]) -> list[str]:
    """Validate and return the `dag_hotspot_patterns` list from a loaded config dict."""
    return _extract_regex_pattern_list(
        config, "dag_hotspot_patterns", "dag-hotspot-patterns"
    )


def compile_hotspot_ignore_patterns(
    patterns: Iterable[str],
) -> tuple[re.Pattern[str], ...]:
    """Compile user-supplied regex strings for excluded shared-contract hotspots."""
    return _compile_regex_patterns(patterns, "dag_hotspot_ignore_patterns")


def extract_dag_hotspot_ignore_patterns(config: dict[str, Any]) -> list[str]:
    """Validate and return `dag_hotspot_ignore_patterns` from a loaded config dict."""
    return _extract_regex_pattern_list(
        config, "dag_hotspot_ignore_patterns", "dag-hotspot-ignore-patterns"
    )


def extract_dag_similarity_threshold(config: dict[str, Any]) -> float | None:
    """Validate and return the `dag_similarity_threshold` value from a loaded config dict.

    Shared by orchestune-dag (dag_cli.py) and orchestune-provision
    (provisioning.py, #407) so a threshold chosen via `orchestune-dag
    --threshold` and persisted here is also honored by
    `orchestune-provision`'s own conflict-graph computation, instead of that tool
    silently falling back to `DEFAULT_SIMILARITY_THRESHOLD` and producing a
    a different conflict-edge set than what was validated.

    Follows the same hyphen-alias convention as `dag_ignore_patterns`:
    `dag-similarity-threshold` is accepted as an alias, and the
    underscore form takes precedence when both are present.

    Returns `None` when the key is absent, so callers fall back to their own
    default (typically `DEFAULT_SIMILARITY_THRESHOLD`, or a `--threshold`
    CLI flag when one takes precedence). Raises `ValueError` if present but
    not a number, or outside the [0, 1] similarity-score range.
    """
    value = config.get("dag_similarity_threshold")
    if value is None:
        value = config.get("dag-similarity-threshold")
    if value is None:
        return None
    # bool is an int subclass, so isinstance(value, int) alone would let
    # True/False silently pass through as 1.0/0.0 (#404's dag_ignore_patterns
    # review raised the same concern for its own type check).
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise config_contracts.ConfigError(
            "'dag_similarity_threshold' (or 'dag-similarity-threshold') must be a number"
        )
    try:
        threshold = float(value)
    except OverflowError as e:
        # A TOML integer too large for `float` (e.g. a 500-digit integer,
        # which tomllib accepts as-is) raises OverflowError here rather
        # than reaching the range check below (Codex review, #441).
        raise config_contracts.ConfigError(
            "'dag_similarity_threshold' (or 'dag-similarity-threshold') must be "
            f"within [0, 1] (a similarity score): {e}"
        ) from e
    if not (0 <= threshold <= 1):
        raise config_contracts.ConfigError(
            "'dag_similarity_threshold' (or 'dag-similarity-threshold') must be "
            f"within [0, 1] (a similarity score), got {threshold}"
        )
    return threshold


def is_ignored_footprint(
    path: str, extra_patterns: Iterable[re.Pattern[str]] = ()
) -> bool:
    normalized = footprint_paths.normalize_footprint_path(path)
    return any(
        pattern.search(normalized)
        for pattern in (*_IGNORED_FOOTPRINT_PATTERNS, *extra_patterns)
    )


IssueSource = Literal["derived", "adopted"]
ISSUE_SOURCE_DERIVED: IssueSource = "derived"
ISSUE_SOURCE_ADOPTED: IssueSource = "adopted"


class DagCycleError(ValueError):
    """Raised when a dependency graph contains an unresolvable cycle."""


@dataclass(frozen=True)
class SubTask:
    id: str
    description: str
    footprint: tuple[str, ...]
    symbols: tuple[str, ...]
    depends_on: tuple[str, ...]
    risk: bool
    risk_reasons: tuple[str, ...]
    priority: str = "medium"
    overview: str = ""
    acceptance_criteria: tuple[str, ...] = ()
    proposed_changes: tuple[str, ...] = ()
    verification_plan: tuple[str, ...] = ()
    shared_contract: str | None = None
    writes_shared_contract: bool = False
    writes_shared_contract_explicit: bool = False
    issue_number: int | None = None
    execution_profile: str | None = None
    issue_source: IssueSource = ISSUE_SOURCE_DERIVED

    def __post_init__(self) -> None:
        normalized = tuple(
            footprint_paths.normalize_footprint_path(p) for p in self.footprint
        )
        object.__setattr__(self, "footprint", normalized)

    def touch_set(
        self, extra_ignored_patterns: Iterable[re.Pattern[str]] = ()
    ) -> frozenset[str]:
        # is_ignored_footprintをself.footprintの各パスに対して複数回呼ぶため、
        # ジェネレータ等の使い捨てiterableが渡されると2件目以降が空になる問題を
        # 避けてtupleへ実体化する。
        extra_ignored_patterns = tuple(extra_ignored_patterns)
        footprint = frozenset(
            path
            for path in self.footprint
            if not is_ignored_footprint(path, extra_ignored_patterns)
        )
        return footprint | frozenset(self.symbols)


@dataclass(frozen=True)
class DagEdge:
    source: str
    target: str
    reason: str
    score: float | None = None


@dataclass(frozen=True)
class ConflictEdge:
    """A symmetric exclusion constraint between two subtasks.

    Endpoints and resources are canonicalized so the same relationship has one
    stable representation regardless of discovery or input order.
    """

    left: str
    right: str
    reason: str
    score: float | None = None
    resources: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.left == self.right:
            raise ValueError("a conflict edge must connect two distinct subtasks")
        left, right = sorted((self.left, self.right))
        object.__setattr__(self, "left", left)
        object.__setattr__(self, "right", right)
        object.__setattr__(self, "resources", tuple(sorted(set(self.resources))))

    @property
    def pair(self) -> frozenset[str]:
        return frozenset((self.left, self.right))


@dataclass(frozen=True)
class ConflictGraph:
    """Deterministically ordered collection of symmetric conflict edges."""

    edges: tuple[ConflictEdge, ...] = ()
    _neighbors: dict[str, frozenset[str]] = field(
        init=False, repr=False, compare=False, hash=False
    )

    def __post_init__(self) -> None:
        unique = set(self.edges)
        ordered = tuple(
            sorted(
                unique,
                key=lambda edge: (
                    edge.left,
                    edge.right,
                    edge.reason,
                    edge.score is None,
                    edge.score or 0.0,
                    edge.resources,
                ),
            )
        )
        object.__setattr__(self, "edges", ordered)
        neighbors: dict[str, set[str]] = {}
        for edge in ordered:
            neighbors.setdefault(edge.left, set()).add(edge.right)
            neighbors.setdefault(edge.right, set()).add(edge.left)
        object.__setattr__(
            self,
            "_neighbors",
            {
                subtask_id: frozenset(adjacent)
                for subtask_id, adjacent in neighbors.items()
            },
        )

    def has_conflict(self, first: str, second: str) -> bool:
        return first != second and second in self._neighbors.get(first, frozenset())

    def neighbors(self, subtask_id: str) -> frozenset[str]:
        return self._neighbors.get(subtask_id, frozenset())


@dataclass(frozen=True)
class DagResult:
    subtasks: dict[str, SubTask]
    edges: list[DagEdge]
    topological_order: list[str]
    parallel_leaves: list[str]
    risky_subtask_ids: list[str]
    conflict_graph: ConflictGraph = field(default_factory=ConflictGraph)
    warnings: tuple[str, ...] = ()
    contract_warnings: tuple[str, ...] = ()
    existence_warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        precedence_edges = [
            {
                "source": edge.source,
                "target": edge.target,
                "reason": edge.reason,
                "score": edge.score,
            }
            for edge in self.edges
        ]
        conflict_edges = [
            {
                "left": edge.left,
                "right": edge.right,
                "reason": edge.reason,
                "score": edge.score,
                "resources": list(edge.resources),
            }
            for edge in self.conflict_graph.edges
        ]
        return {
            "subtasks": {
                subtask_id: {
                    "description": subtask.description,
                    "footprint": list(subtask.footprint),
                    "symbols": list(subtask.symbols),
                    "depends_on": list(subtask.depends_on),
                    "risk": subtask.risk,
                    "risk_reasons": list(subtask.risk_reasons),
                    "overview": subtask.overview,
                    "acceptance_criteria": list(subtask.acceptance_criteria),
                    "proposed_changes": list(subtask.proposed_changes),
                    "verification_plan": list(subtask.verification_plan),
                    "shared_contract": subtask.shared_contract,
                    "writes_shared_contract": subtask.writes_shared_contract,
                    "execution_profile": subtask.execution_profile,
                }
                for subtask_id, subtask in self.subtasks.items()
            },
            # `edges` remains as a compatibility alias, but now has the only
            # semantically valid meaning for a DAG: causal precedence edges.
            "edges": precedence_edges,
            "precedence_edges": precedence_edges,
            "conflict_edges": conflict_edges,
            "topological_order": list(self.topological_order),
            "parallel_leaves": list(self.parallel_leaves),
            "risky_subtask_ids": list(self.risky_subtask_ids),
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class FootprintConflict:
    subtask_id: str
    other_subtask_id: str
    similarity: float
    blocked_subtask_id: str
    reason: str = "similarity"
    resources: tuple[str, ...] = ()
