"""Rank passed artifact records with character bigrams and BM25.

The score is computed in Python from the records the caller already holds.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Sequence
from functools import lru_cache
from typing import Any

TOKENIZER_VERSION = "char-bigram-v1"
BM25_PARAMS_VERSION = "bm25-v1"
BM25_K1 = 1.2
BM25_B = 0.75
_DEFAULT_LIMIT = 5
_TOKEN_CACHE_MAXSIZE = 256
_TOKEN_CACHE_MAX_CHARS = 4096
_TEXT_FIELDS = ("title", "description", "summary", "task_kind")
_IDENTIFIER_FIELDS = ("footprint", "symbols")
_IDENTIFIER_SPLIT = re.compile(r"[/._\-:\s]+")


def search_artifacts(
    artifacts: Sequence[Any],
    query: str,
    *,
    limit: int = _DEFAULT_LIMIT,
    min_score: float = 0.0,
    min_score_ratio: float = 0.0,
) -> tuple[Any, ...]:
    """Return up to ``limit`` records with a positive BM25 score.

    Equal scores keep issue number, source comment id, then completion id.
    A missing completion id sorts before any stored id. A negative limit is
    rejected. An empty query or an empty collection returns no hits.
    ``min_score`` drops hits below an absolute floor. ``min_score_ratio``
    drops hits below that fraction of the highest remaining score. Defaults
    keep every positive hit, up to ``limit``.
    """
    if limit < 0:
        raise ValueError("limit must be zero or greater")
    _validate_score_bound("min_score", min_score, upper=None)
    _validate_score_bound("min_score_ratio", min_score_ratio, upper=1.0)
    documents = tuple(artifacts)
    query_counts = _token_counts(query)
    if not documents or not query_counts or limit == 0:
        return ()
    scored = _apply_score_bounds(
        _scored(documents, query_counts), min_score, min_score_ratio
    )
    ranked = sorted(scored, key=_tie_key)
    return tuple(document for document, _score in ranked[:limit])


def _validate_score_bound(name: str, value: float, *, upper: float | None) -> None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{name} must be a finite number")
    if not math.isfinite(float(value)):
        raise ValueError(f"{name} must be a finite number")
    if value < 0 or (upper is not None and value > upper):
        raise ValueError(f"{name} is out of range")


def _apply_score_bounds(
    scored: list[tuple[Any, float]], min_score: float, min_score_ratio: float
) -> list[tuple[Any, float]]:
    if min_score > 0:
        scored = [item for item in scored if item[1] >= min_score]
    if scored and min_score_ratio > 0:
        top_score = max(score for _document, score in scored)
        floor = top_score * min_score_ratio
        scored = [item for item in scored if item[1] >= floor]
    return scored


def _tie_key(item: tuple[Any, float]) -> tuple[float, int, str, str]:
    document, score = item
    completion = getattr(document, "completion_id", None)
    completion_id = "" if completion is None else str(completion)
    return (
        -score,
        int(getattr(document, "issue_number", 0)),
        str(getattr(document, "source_comment_id", "")),
        completion_id,
    )


def _make_token_counter() -> Callable[[str], tuple[Counter[str], int]]:
    @lru_cache(maxsize=_TOKEN_CACHE_MAXSIZE)
    def _cached(text: str) -> tuple[Counter[str], int]:
        counts = _token_counts(text)
        return counts, sum(counts.values())

    def _lookup(text: str) -> tuple[Counter[str], int]:
        if len(text) > _TOKEN_CACHE_MAX_CHARS:
            counts = _token_counts(text)
            return counts, sum(counts.values())
        return _cached(text)

    return _lookup


def _scored(
    documents: tuple[Any, ...], query_counts: Counter[str]
) -> list[tuple[Any, float]]:
    lookup = _make_token_counter()
    doc_stats = tuple(
        _document_counts(document, query_counts, lookup) for document in documents
    )
    counts = tuple(matched for matched, _length in doc_stats)
    lengths = tuple(length for _matched, length in doc_stats)
    total_length = sum(lengths)
    if total_length == 0:
        return []
    average = total_length / len(documents)
    frequencies = _document_frequencies(counts)
    idfs = _idf_by_term(query_counts, len(documents), frequencies)
    if not idfs:
        return []
    scored: list[tuple[Any, float]] = []
    for document, count, length in zip(documents, counts, lengths, strict=True):
        score = _bm25(query_counts, count, length, average, idfs)
        if score > 0:
            scored.append((document, score))
    return scored


def _idf_by_term(
    query_counts: Counter[str],
    total_documents: int,
    frequencies: dict[str, int],
) -> dict[str, float]:
    idfs: dict[str, float] = {}
    for term in query_counts:
        contained = frequencies.get(term, 0)
        if contained == 0:
            continue
        idfs[term] = math.log(
            1 + (total_documents - contained + 0.5) / (contained + 0.5)
        )
    return idfs


def _bm25(
    query_counts: Counter[str],
    document_counts: dict[str, int],
    length: int,
    average: float,
    idfs: dict[str, float],
) -> float:
    if not document_counts:
        return 0.0
    score = 0.0
    normal = 1 - BM25_B + BM25_B * length / average
    k1_normal = BM25_K1 * normal
    for term in query_counts:
        frequency = document_counts.get(term, 0)
        if frequency == 0:
            continue
        idf = idfs[term]
        denominator = frequency + k1_normal
        score += idf * (frequency * (BM25_K1 + 1)) / denominator
    return score


def _document_frequencies(counts: tuple[dict[str, int], ...]) -> dict[str, int]:
    frequencies: dict[str, int] = {}
    for count in counts:
        for term in count:
            frequencies[term] = frequencies.get(term, 0) + 1
    return frequencies


def _document_counts(
    document: Any,
    query_counts: Counter[str],
    lookup: Callable[[str], tuple[Counter[str], int]],
) -> tuple[dict[str, int], int]:
    matched: dict[str, int] = {}
    length = 0
    for name in (*_TEXT_FIELDS, *_IDENTIFIER_FIELDS):
        for text in _texts(getattr(document, name, None)):
            if not text:
                continue
            token_counts, token_total = lookup(text)
            length += token_total
            if len(query_counts) <= len(token_counts):
                for term in query_counts:
                    frequency = token_counts.get(term, 0)
                    if frequency:
                        matched[term] = matched.get(term, 0) + frequency
            else:
                for term, frequency in token_counts.items():
                    if term in query_counts:
                        matched[term] = matched.get(term, 0) + frequency
    return matched, length


def _token_counts(text: str) -> Counter[str]:
    normalized = unicodedata.normalize("NFKC", text).lower()
    counts: Counter[str] = Counter()
    counts.update(_char_tokens_normalized(normalized))
    counts.update(_identifier_tokens_normalized(normalized))
    return counts


def _texts(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if isinstance(value, tuple | list):
        return tuple(item for item in value if isinstance(item, str))
    return ()


def _char_tokens_normalized(normalized: str) -> tuple[str, ...]:
    if len(normalized) == 1:
        return (normalized,)
    return tuple(normalized[index : index + 2] for index in range(len(normalized) - 1))


def _identifier_tokens_normalized(normalized: str) -> tuple[str, ...]:
    return tuple(part for part in _IDENTIFIER_SPLIT.split(normalized) if part)
