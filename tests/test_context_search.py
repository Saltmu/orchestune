"""BM25 ranking stays pure Python and independent of SQLite FTS5."""

from __future__ import annotations

import math
import sqlite3
from collections import Counter
from types import SimpleNamespace
from typing import Any, cast

import pytest

from orchestune.context import search as search_module
from orchestune.context.budget import (
    DEFAULT_CLOUD_PROMPT_MAX_BYTES,
    DEFAULT_LOCAL_CONTEXT_MAX_BYTES,
    DEFAULT_TIER2_LIMIT,
    DEFAULT_TIER2_MIN_SCORE,
    DEFAULT_TIER2_MIN_SCORE_RATIO,
    fit_context_budget,
)
from orchestune.context.search import (
    BM25_B,
    BM25_K1,
    BM25_PARAMS_VERSION,
    TOKENIZER_VERSION,
    search_artifacts,
)


def _doc(
    issue: int,
    comment: str,
    *,
    title: str = "",
    description: str = "",
    footprint: tuple[str, ...] = (),
    symbols: tuple[str, ...] = (),
    summary: str = "",
    task_kind: str = "unspecified",
    completion_id: str | None = "completion",
) -> SimpleNamespace:
    return SimpleNamespace(
        issue_number=issue,
        source_comment_id=comment,
        completion_id=completion_id,
        title=title,
        description=description,
        footprint=footprint,
        symbols=symbols,
        summary=summary,
        task_kind=task_kind,
    )


def test_versions_are_fixed() -> None:
    assert TOKENIZER_VERSION == "char-bigram-v1"
    assert BM25_PARAMS_VERSION == "bm25-v1"
    assert BM25_K1 == 1.2
    assert BM25_B == 0.75


def test_japanese_query_uses_normalized_character_bigrams() -> None:
    hits = search_artifacts(
        (
            _doc(2, "c2", title="索引検索"),
            _doc(1, "c1", title="天気"),
            _doc(3, "c3", title="ＡＢＣ検索"),
        ),
        "検索",
    )

    assert [hit.issue_number for hit in hits] == [2, 3]


def test_one_character_token_is_a_unigram() -> None:
    hits = search_artifacts((_doc(4, "c4", title="索"),), "索")

    assert [hit.issue_number for hit in hits] == [4]


def test_symbols_and_paths_split_on_delimiters() -> None:
    hits = search_artifacts(
        (
            _doc(
                8,
                "c8",
                footprint=("orchestune/context/search.py",),
                symbols=("GitHubIssueMixin.list_issues_by_label",),
            ),
        ),
        "list_issues",
    )

    assert [hit.issue_number for hit in hits] == [8]


def test_ties_use_stable_identity_order() -> None:
    docs = (
        _doc(2, "b", title="索引検索", completion_id="m"),
        _doc(2, "a", title="索引検索", completion_id="z"),
        _doc(2, "a", title="索引検索", completion_id="a"),
        _doc(1, "z", title="索引検索", completion_id=None),
    )

    hits = search_artifacts(docs, "検索")

    assert [
        (hit.issue_number, hit.source_comment_id, hit.completion_id) for hit in hits
    ] == [
        (1, "z", None),
        (2, "a", "a"),
        (2, "a", "z"),
        (2, "b", "m"),
    ]


def test_zero_hits_and_empty_query_return_nothing() -> None:
    docs = (_doc(1, "c1", title="索引検索"),)

    assert search_artifacts(docs, "存在しない語") == ()
    assert search_artifacts(docs, "") == ()
    assert search_artifacts((), "検索") == ()


def test_default_limit_keeps_five_stable_hits() -> None:
    docs = tuple(_doc(issue, "c", title="索引検索") for issue in range(1, 7))

    hits = search_artifacts(docs, "検索")

    assert [hit.issue_number for hit in hits] == [1, 2, 3, 4, 5]


def test_limit_rejects_negative_values() -> None:
    with pytest.raises(ValueError):
        search_artifacts((), "検索", limit=-1)


def test_score_bounds_keep_the_stronger_hit() -> None:
    query = "索引検索の予算を注入する"
    strong = _doc(1, "c1", title=query * 4)
    weak = _doc(2, "c2", title="引検")

    assert [hit.issue_number for hit in search_artifacts((strong, weak), query)] == [
        1,
        2,
    ]
    floored = search_artifacts((strong, weak), query, min_score=1.0)
    ratio = search_artifacts((strong, weak), query, min_score_ratio=0.5)

    assert [hit.issue_number for hit in floored] == [1]
    assert [hit.issue_number for hit in ratio] == [1]


@pytest.mark.parametrize(
    "value",
    [-0.1, True, float("nan"), float("inf")],
)
def test_min_score_rejects_invalid_values(value: object) -> None:
    with pytest.raises(ValueError):
        search_artifacts((), "検索", min_score=cast(float, value))


@pytest.mark.parametrize(
    "value",
    [-0.1, 1.1, True, float("nan"), float("-inf")],
)
def test_min_score_ratio_rejects_invalid_values(value: object) -> None:
    with pytest.raises(ValueError):
        search_artifacts((), "検索", min_score_ratio=cast(float, value))


def test_fts5_availability_does_not_change_rank() -> None:
    docs = (
        _doc(2, "c2", title="索引検索"),
        _doc(1, "c1", summary="検索の予算"),
    )
    before = search_artifacts(docs, "検索")
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("CREATE VIRTUAL TABLE docs USING fts5(body)")
        connection.execute("INSERT INTO docs VALUES ('索引検索')")
    except sqlite3.OperationalError:
        pass

    assert search_artifacts(docs, "検索") == before


def test_budget_measures_utf8_bytes_without_a_tokenizer_cap() -> None:
    assert DEFAULT_TIER2_LIMIT == 3
    assert DEFAULT_TIER2_MIN_SCORE == 1.0
    assert DEFAULT_TIER2_MIN_SCORE_RATIO == 0.5
    assert DEFAULT_LOCAL_CONTEXT_MAX_BYTES == 32768
    assert DEFAULT_CLOUD_PROMPT_MAX_BYTES == 8192
    local = fit_context_budget("あ")
    assert local.size_bytes == 3
    assert local.fits is True
    assert fit_context_budget("あ", max_bytes=2).fits is False
    payload = fit_context_budget(
        {"text": "あ"}, max_bytes=DEFAULT_CLOUD_PROMPT_MAX_BYTES
    )
    assert payload.size_bytes == len('{"text":"あ"}'.encode())
    assert payload.fits is True


def _reference_scored(
    documents: tuple[Any, ...], query: str
) -> list[tuple[Any, float]]:
    """Unoptimized reference implementation matching the original BM25 semantics."""
    query_counts = search_module._token_counts(query)
    if not documents or not query_counts:
        return []
    doc_counts: list[Counter[str]] = []
    for document in documents:
        counts: Counter[str] = Counter()
        for name in (*search_module._TEXT_FIELDS, *search_module._IDENTIFIER_FIELDS):
            for text in search_module._texts(getattr(document, name, None)):
                counts.update(search_module._token_counts(text))
        doc_counts.append(counts)
    lengths = tuple(sum(count.values()) for count in doc_counts)
    if sum(lengths) == 0:
        return []
    average = sum(lengths) / len(documents)
    frequencies: dict[str, int] = {}
    for count in doc_counts:
        for term in count:
            frequencies[term] = frequencies.get(term, 0) + 1
    scored: list[tuple[Any, float]] = []
    for document, count, length in zip(documents, doc_counts, lengths, strict=True):
        score = 0.0
        for term in query_counts:
            frequency = count.get(term, 0)
            if frequency == 0:
                continue
            contained = frequencies.get(term, 0)
            idf = math.log(1 + (len(documents) - contained + 0.5) / (contained + 0.5))
            normal = 1 - BM25_B + BM25_B * length / average
            denominator = frequency + BM25_K1 * normal
            score += idf * (frequency * (BM25_K1 + 1)) / denominator
        if score > 0:
            scored.append((document, score))
    return scored


def test_optimized_search_matches_reference_across_edge_cases() -> None:
    repeated = "索引検索 orchestune/context/search.py ＡＢＣ"
    oversized = ("長大テキスト 索引検索 " * 300).strip()
    docs = (
        _doc(1, "c1", title="", description="", summary="", task_kind=""),
        _doc(2, "c2", title="索", description="検索 検索 検索"),
        _doc(
            3,
            "c3",
            title=repeated,
            description=repeated,
            summary=repeated,
            footprint=("orchestune/context/search.py", "orchestune/context/search.py"),
            symbols=("search_artifacts", "GitHubIssueMixin.list_issues"),
        ),
        _doc(4, "c4", title="ＡＢＣ検索", description=oversized),
        _doc(5, "c5", title="ＡＢＣ検索", description=oversized, completion_id=None),
        *tuple(
            _doc(
                100 + i,
                f"c{100 + i}",
                title=f"固有タイトル-{i}",
                description=f"共通説明 検索 {i % 7}",
                summary=repeated if i in (0, 270) else f"サマリ-{i}",
            )
            for i in range(275)
        ),
    )
    query = "検索 検索 search.py ＡＢＣ 存在しない語"
    query_counts = search_module._token_counts(query)

    expected_scored = _reference_scored(docs, query)
    actual_scored = search_module._scored(docs, query_counts)

    assert len(actual_scored) == len(expected_scored)
    for (act_doc, act_score), (exp_doc, exp_score) in zip(
        actual_scored, expected_scored, strict=True
    ):
        assert act_doc is exp_doc
        assert act_score == pytest.approx(exp_score, rel=1e-12, abs=1e-12)

    # Verify exact threshold boundaries and tie ordering match reference.
    sorted_scores = sorted(
        (score for _doc_item, score in expected_scored), reverse=True
    )
    mid_score = sorted_scores[len(sorted_scores) // 2]
    expected_filtered = search_module._apply_score_bounds(
        expected_scored, mid_score, 0.5
    )
    expected_ranked = tuple(
        item[0] for item in sorted(expected_filtered, key=search_module._tie_key)[:10]
    )
    actual_ranked = search_artifacts(
        docs, query, limit=10, min_score=mid_score, min_score_ratio=0.5
    )
    assert actual_ranked == expected_ranked


def test_all_empty_documents_return_empty_result() -> None:
    docs = (
        _doc(1, "c1", task_kind=""),
        _doc(2, "c2", task_kind=""),
    )
    assert search_artifacts(docs, "検索") == ()


def test_per_search_cache_reuses_token_counts_without_mutating_cached_counter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    original = search_module._token_counts

    def spy(text: str) -> Counter[str]:
        calls.append(text)
        return original(text)

    monkeypatch.setattr(search_module, "_token_counts", spy)

    shared = "共通説明 索引検索 orchestune/context/search.py"
    docs = (
        _doc(1, "c1", title=shared, description=shared, summary=shared, task_kind=""),
        _doc(2, "c2", title=shared, description=shared, task_kind=""),
        _doc(3, "c3", title=shared, task_kind=""),
    )

    hits = search_artifacts(docs, "索引検索")
    # 1 has 3 copies of `shared`, 2 has 2 copies, 3 has 1 copy.
    # Cached counter must not be mutated; `shared` should be tokenized only once.
    assert [hit.issue_number for hit in hits] == [1, 2, 3]
    assert calls.count(shared) == 1

    # Verify exact scores against reference (confirms repeated fields accumulate properly).
    expected = _reference_scored(docs, "索引検索")
    actual = search_module._scored(docs, original("索引検索"))
    assert [score for _, score in actual] == pytest.approx(
        [score for _, score in expected], rel=1e-12, abs=1e-12
    )


def test_per_search_cache_evicts_entries_beyond_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    original = search_module._token_counts

    def spy(text: str) -> Counter[str]:
        calls.append(text)
        return original(text)

    monkeypatch.setattr(search_module, "_token_counts", spy)

    first = "固有テキスト-0 検索"
    docs = (
        _doc(0, "c0", title=first, task_kind=""),
        *tuple(
            _doc(i, f"c{i}", title=f"固有テキスト-{i} 検索", task_kind="")
            for i in range(1, 260)
        ),
        _doc(999, "c999", title=first, task_kind=""),
    )

    hits = search_artifacts(docs, "検索", limit=10)
    assert len(hits) == 10
    # `first` was evicted after >256 distinct entries, so it must be tokenized again.
    assert calls.count(first) == 2

    # Within 256 distinct entries, the entry remains cached.
    calls.clear()
    within_capacity = (
        _doc(0, "c0", title=first, task_kind=""),
        *tuple(
            _doc(i, f"c{i}", title=f"固有テキスト-{i} 検索", task_kind="")
            for i in range(1, 256)
        ),
        _doc(999, "c999", title=first, task_kind=""),
    )
    search_artifacts(within_capacity, "検索", limit=10)
    assert calls.count(first) == 1


def test_arbitrary_record_objects_with_missing_or_non_string_fields() -> None:
    record = SimpleNamespace(issue_number=7, title="索引検索", footprint=None)
    hits = search_artifacts((record,), "検索")
    assert hits == (record,)


def test_per_search_cache_skips_oversized_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    original = search_module._token_counts

    def spy(text: str) -> Counter[str]:
        calls.append(text)
        return original(text)

    monkeypatch.setattr(search_module, "_token_counts", spy)

    huge = "長大入力 検索 " * 1000
    docs = (
        _doc(1, "c1", description=huge, task_kind=""),
        _doc(2, "c2", description=huge, task_kind=""),
    )

    hits = search_artifacts(docs, "検索")
    assert [hit.issue_number for hit in hits] == [1, 2]
    assert calls.count(huge) == 2


def test_bm25_evaluates_log_once_per_matched_unique_query_term(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_calls = 0
    original_log = search_module.math.log

    def spy_log(value: float) -> float:
        nonlocal log_calls
        log_calls += 1
        return original_log(value)

    monkeypatch.setattr(search_module.math, "log", spy_log)

    docs = tuple(
        _doc(i, f"c{i}", title="索引検索", description="search.py 確認")
        for i in range(1, 11)
    )
    query = "検索 検索 search.py 未出現語"
    query_counts = search_module._token_counts(query)
    matched_unique_terms = {
        term
        for term in query_counts
        if any(
            term in search_module._token_counts(text)
            for doc in docs
            for text in (doc.title, doc.description, doc.task_kind)
            if text
        )
    }

    hits = search_artifacts(docs, query, limit=10)
    assert len(hits) == 10
    assert log_calls == len(matched_unique_terms)


def test_cache_is_not_shared_across_searches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    original = search_module._token_counts

    def spy(text: str) -> Counter[str]:
        calls.append(text)
        return original(text)

    monkeypatch.setattr(search_module, "_token_counts", spy)

    shared = "検索対象の共通テキスト"
    docs = (
        _doc(1, "c1", title=shared, task_kind=""),
        _doc(2, "c2", title=shared, task_kind=""),
    )

    search_artifacts(docs, "検索")
    first_count = calls.count(shared)
    search_artifacts(docs, "検索")
    second_count = calls.count(shared)

    assert first_count == 1
    assert second_count == 2


def test_df_isolation_when_unrelated_records_are_excluded_before_search() -> None:
    target_docs = (
        _doc(1, "c1", title="索引検索 アルファ"),
        _doc(2, "c2", title="索引検索 ベータ"),
    )
    excluded_docs = tuple(
        _doc(100 + i, f"x{i}", title="索引検索 アルファ") for i in range(20)
    )
    query = "索引検索 アルファ"
    query_counts = search_module._token_counts(query)

    isolated = search_module._scored(target_docs, query_counts)
    mixed = search_module._scored(target_docs + excluded_docs, query_counts)
    mixed_for_doc1 = next(score for doc, score in mixed if doc.issue_number == 1)
    isolated_for_doc1 = next(score for doc, score in isolated if doc.issue_number == 1)

    assert isolated_for_doc1 != pytest.approx(mixed_for_doc1)
    assert isolated == _reference_scored(target_docs, query)
