"""Similarity scoring and conflict inference for DAG subtasks.

サブタスク間の重なりから競合辺を推定する手法は、Co-Coder
(arXiv:2606.00953, "When Parallelism Pays Off: Cohesion-Aware Task
Partitioning for Multi-Agent Coding") を参考にしている。ただし目的が
異なるため、以下を変更している:

- グラフの由来: 既存リポジトリの構造ではなく、decomposition planで
  宣言されたfootprint/symbols（まだ存在しないファイルを含む）
- 出力: Infomapによるコミュニティ分割ではなく、閾値超過ペアへの
  対称な排他制約（実行順序そのものは明示的なdepends_onだけで決める）
- 重み付け: IDF（多くのサブタスクが触る項目の弁別力を下げる）と、
  footprint項目への1.5倍係数（マージを壊すのはファイル単位の衝突のため）
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable

from orchestune.dag.models import ConflictEdge, SubTask

DEFAULT_SIMILARITY_THRESHOLD = 0.2


def otsuka_ochiai(set_a: frozenset[str], set_b: frozenset[str]) -> float:
    """Return the Otsuka-Ochiai coefficient for two sets."""
    if not set_a or not set_b:
        return 0.0
    intersection = len(set_a & set_b)
    if intersection == 0:
        return 0.0
    return intersection / math.sqrt(len(set_a) * len(set_b))


def _document_frequencies(
    subtasks: list[SubTask], ignore_patterns: Iterable[re.Pattern[str]] = ()
) -> dict[str, int]:
    _, inverted_index = _prepare_touch_sets(subtasks, ignore_patterns)
    return {item: len(ids) for item, ids in inverted_index.items()}


def _prepare_touch_sets(
    subtasks: list[SubTask], ignore_patterns: Iterable[re.Pattern[str]]
) -> tuple[dict[str, frozenset[str]], dict[str, list[str]]]:
    """Build each filtered touch set once and index items by task id."""
    ignore_patterns = tuple(ignore_patterns)
    touch_sets: dict[str, frozenset[str]] = {}
    inverted_index: dict[str, list[str]] = {}
    for subtask in subtasks:
        items = subtask.touch_set(ignore_patterns)
        touch_sets[subtask.id] = items
        for item in items:
            inverted_index.setdefault(item, []).append(subtask.id)
    return touch_sets, inverted_index


def _candidate_pairs(inverted_index: dict[str, list[str]]) -> set[tuple[str, str]]:
    candidates: set[tuple[str, str]] = set()
    for ids_sharing_item in inverted_index.values():
        for index, first in enumerate(ids_sharing_item):
            for second in ids_sharing_item[index + 1 :]:
                if first != second:
                    low, high = sorted((first, second))
                    candidates.add((low, high))
    return candidates


def _idf_weights(
    subtasks: list[SubTask], ignore_patterns: Iterable[re.Pattern[str]] = ()
) -> dict[str, float]:
    count = len(subtasks)
    _, inverted_index = _prepare_touch_sets(subtasks, ignore_patterns)
    return {
        item: math.log((count + 1) / (len(ids) + 1)) + 1.0
        for item, ids in inverted_index.items()
    }


def _weighted_value(
    item: str, footprint: frozenset[str], weights: dict[str, float]
) -> float:
    multiplier = 1.5 if item in footprint else 1.0
    return weights.get(item, 1.0) * multiplier


def _weighted_otsuka_ochiai(
    set_a: frozenset[str],
    set_b: frozenset[str],
    values_a: dict[str, float],
    values_b: dict[str, float],
    norm_a: float,
    norm_b: float,
) -> float:
    shared = set_a & set_b
    if not shared or norm_a == 0.0 or norm_b == 0.0:
        return 0.0

    weighted_intersection = sum(values_a[item] * values_b[item] for item in shared)
    return weighted_intersection / (norm_a * norm_b)


def _prepare_weighted_vectors(
    subtasks: list[SubTask],
    touch_sets: dict[str, frozenset[str]],
    weights: dict[str, float],
    candidate_ids: set[str],
) -> tuple[dict[str, dict[str, float]], dict[str, float]]:
    weighted_values: dict[str, dict[str, float]] = {}
    norms: dict[str, float] = {}
    for subtask in subtasks:
        if subtask.id not in candidate_ids:
            continue
        footprint = frozenset(subtask.footprint)
        values = {
            item: _weighted_value(item, footprint, weights)
            for item in touch_sets[subtask.id]
        }
        weighted_values[subtask.id] = values
        norms[subtask.id] = math.sqrt(sum(value**2 for value in values.values()))
    return weighted_values, norms


def find_candidate_pairs(
    subtasks: list[SubTask], ignore_patterns: Iterable[re.Pattern[str]] = ()
) -> set[tuple[str, str]]:
    """Find only subtask pairs that share at least one touch-set item."""
    ignore_patterns = tuple(ignore_patterns)
    _, inverted_index = _prepare_touch_sets(subtasks, ignore_patterns)
    return _candidate_pairs(inverted_index)


def build_similarity_conflicts(
    subtasks: list[SubTask],
    threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
    ignore_patterns: Iterable[re.Pattern[str]] = (),
) -> list[ConflictEdge]:
    """Infer symmetric conflicts for pairs above the similarity threshold."""
    # ignore_patternsは複数回反復されるため、ジェネレータ等の使い捨てiterableが
    # 渡された場合に2回目以降の反復が空になる問題を避けてtupleへ実体化する。
    ignore_patterns = tuple(ignore_patterns)
    by_id = {subtask.id: subtask for subtask in subtasks}
    touch_sets, inverted_index = _prepare_touch_sets(subtasks, ignore_patterns)
    weights = {
        item: math.log((len(subtasks) + 1) / (len(ids) + 1)) + 1.0
        for item, ids in inverted_index.items()
    }
    candidates = sorted(_candidate_pairs(inverted_index))
    candidate_ids = {task_id for pair in candidates for task_id in pair}
    weighted_values, norms = _prepare_weighted_vectors(
        subtasks, touch_sets, weights, candidate_ids
    )
    conflicts: list[ConflictEdge] = []
    for first_id, second_id in candidates:
        first = by_id[first_id]
        second = by_id[second_id]
        shared = touch_sets[first_id] & touch_sets[second_id]
        score = _weighted_otsuka_ochiai(
            touch_sets[first_id],
            touch_sets[second_id],
            weighted_values[first_id],
            weighted_values[second_id],
            norms[first_id],
            norms[second_id],
        )
        if score > threshold:
            resources = tuple(sorted(shared))
            conflicts.append(
                ConflictEdge(
                    left=first.id,
                    right=second.id,
                    reason="similarity",
                    score=score,
                    resources=resources,
                )
            )
    return conflicts


def build_similarity_edges(
    subtasks: list[SubTask],
    threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
    ignore_patterns: Iterable[re.Pattern[str]] = (),
) -> list[ConflictEdge]:
    """Compatibility name for callers predating the graph-model split.

    Despite the historical name, returned values are symmetric
    :class:`ConflictEdge` objects and are never inserted into a precedence DAG.
    """
    return build_similarity_conflicts(subtasks, threshold, ignore_patterns)
