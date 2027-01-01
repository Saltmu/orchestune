"""Characterize the pre-refactor order digest across all eligibility paths."""

import hashlib
from dataclasses import replace

import pytest
from test_cross_epic_merge_order_regressions import (
    MAIN_SHA,
    TARGET,
    _complete_check,
    _make_facts,
    _make_node,
)

from orchestune.integrator.merge_policy import (
    StandaloneViability,
    plan_cross_epic_integration_order,
)
from orchestune.read_dependencies.detection import (
    ConflictGraphV1,
    build_cross_epic_conflict_graph,
)


def _graph(path: str) -> ConflictGraphV1:
    nodes = [_make_node(10, 11, writes=("x",), reads=("y",) if path == "cycle" else ())]
    if path != "single":
        nodes.append(
            _make_node(
                20,
                21,
                writes=("x",) if path == "ww" else ("y",),
                reads=() if path == "ww" else ("x",),
            )
        )
    return build_cross_epic_conflict_graph(
        target=TARGET,
        comparison_main_sha=MAIN_SHA,
        nodes=nodes,
        completeness=_complete_check(),
    )


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("single", "cb6ce59a25052e99741b90ecb3c1d2c033f4cc6eae8294487caccdb59d5abdae"),
        ("ww", "95e174707514412ef993dc7c4970e35841203418c5f8b5a35e16595c7d46f991"),
        ("wr", "e2d9d379995b0424b2e62887876f442c0b0275bfb846416c2c75775621f77465"),
        ("cycle", "f28cdab6c5c9631c82bb09233bbecf690534ae8e20465a6e80ff6dfd7bf6d2a5"),
    ],
)
def test_order_matrix(path: str, expected: str) -> None:
    graph = _graph(path)
    f = _make_facts(10)
    bad = replace(f, target_main_sha="d" * 40)
    cases = (
        f,
        None,
        replace(f, evidence_complete=False),
        bad,
        replace(f, publication_generation=2),
        replace(f, expected_set_digest="e" * 64),
        replace(f, viability=StandaloneViability.UNKNOWN),
        replace(f, viability=StandaloneViability.NOT_VIABLE),
        replace(f, approved=False),
        replace(f, plan_dag_ready=False),
        replace(f, required_review_passed=False),
        replace(f, required_ci_passed=False),
        replace(bad, evidence_complete=False),
        replace(bad, approved=False),
        replace(f, approved=False, viability=StandaloneViability.NOT_VIABLE),
        replace(f, approved=False, viability=StandaloneViability.UNKNOWN),
    )
    digests = []
    for facts in cases:
        candidates = {} if path == "single" else {20: _make_facts(20)}
        if facts is not None:
            candidates[10] = facts
        plan = plan_cross_epic_integration_order(graph=graph, candidates=candidates)
        digests.append(plan.selection_digest)
    assert hashlib.sha256("".join(digests).encode()).hexdigest() == expected


def test_direct_ww_rejects_stale_candidate() -> None:
    from test_cross_epic_merge_order_ww_evidence import _ww_ev

    from orchestune.integrator.ww_resolution import group_ww_unresolved

    graph = _graph("ww")
    for candidate, expected in [
        (_make_facts(10), False),
        (replace(_make_facts(10), publication_generation=2), True),
    ]:
        assert (
            group_ww_unresolved(
                ((10, 20),),
                (10, 20),
                {10: candidate, 20: _make_facts(20)},
                graph,
                (_ww_ev(10, 20),),
                viable_value=StandaloneViability.VIABLE,
            )
            is expected
        )
