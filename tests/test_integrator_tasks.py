"""#291: `mock.patch`によるグローバルなクラスメソッド差し替えではなく、
`forge`引数への注入だけでテストが書けることを示す。"""

from __future__ import annotations

import re
from dataclasses import replace
from unittest.mock import MagicMock, patch

import pytest

from orchestune.integrator.tasks import (
    build_issue_to_subtask_id_map,
    get_sorted_done_tasks,
)
from orchestune.models import IssueRecord


def _done_issue(
    number: int, subtask_id: str, *, parent: dict | None = None, parent_in_body=None
) -> IssueRecord:
    body_lines = ["```yaml", f"subtask_id: {subtask_id}", "footprint: []"]
    if parent_in_body is not None:
        body_lines.append(f"parent_issue_number: {parent_in_body}")
    body_lines.append("```\n")
    return IssueRecord(
        number=number,
        title=f"Issue {number}",
        body="\n".join(body_lines),
        labels=("status:done",),
        created_at="2026-07-13T00:00:00Z",
        parent=parent,
    )


PARENT = 100


def _labeled_issue(
    number: int, subtask_id: str, label: str, depends_on: tuple[str, ...] = ()
) -> IssueRecord:
    body_lines = ["```yaml", f"subtask_id: {subtask_id}", "footprint: []"]
    body_lines.append(f"depends_on: [{', '.join(depends_on)}]")
    body_lines.append("```\n")
    return IssueRecord(
        number=number,
        title=f"Issue {number}",
        body="\n".join(body_lines),
        labels=(label,),
        created_at="2026-07-13T00:00:00Z",
        parent={"number": PARENT},
    )


def _forge_listing(issues_by_label: dict[tuple[str, str], list[IssueRecord]]):
    fake_forge = MagicMock()
    fake_forge.list_issues_by_label.side_effect = lambda label, state="open": (
        issues_by_label.get((label, state), [])
    )
    return fake_forge


def test_returns_empty_when_no_done_issues_using_injected_fake_forge():
    fake_forge = MagicMock()
    fake_forge.list_issues_by_label.return_value = []

    sorted_done, unparsable = get_sorted_done_tasks(None, forge=fake_forge)

    assert sorted_done == []
    assert unparsable == []
    fake_forge.list_issues_by_label.assert_called_once_with("status:done", state="all")


def test_invalid_footprint_yaml_is_ignored_as_a_named_boundary():
    issue = _done_issue(12, "broken")
    issue = replace(issue, body="## Footprint\n```yaml\nsubtask_id: [\n```")

    assert build_issue_to_subtask_id_map([issue]) == {}


def test_footprint_map_does_not_swallow_unexpected_parser_failures(monkeypatch):
    import yaml

    issue = _done_issue(13, "broken")

    def fail_unexpectedly(_body):
        raise RuntimeError("unexpected parser failure")

    monkeypatch.setattr(yaml, "safe_load", fail_unexpectedly)

    with pytest.raises(RuntimeError, match="unexpected parser failure"):
        build_issue_to_subtask_id_map([issue])


def test_load_integration_tasks_classifies_dependency_states():
    from dataclasses import replace

    from orchestune.integrator.tasks import load_integration_tasks

    candidate = _done_issue(1, "candidate", parent={"number": PARENT})
    included = replace(
        _done_issue(2, "included", parent={"number": PARENT}),
        labels=("status:done", "integration:included"),
    )
    closed_done = replace(
        _done_issue(3, "closed", parent={"number": PARENT}), state="CLOSED"
    )
    not_needed = replace(
        _labeled_issue(4, "unneeded", "status:not-needed"), state="CLOSED"
    )
    queued = _labeled_issue(5, "queued", "status:queued")
    in_progress = _labeled_issue(6, "in-progress", "status:in-progress")
    blocked = _labeled_issue(7, "blocked", "status:blocked")
    human_review = _labeled_issue(8, "human-review", "status:blocked-human-review")
    manual_merge = _labeled_issue(9, "manual-merge", "status:manual-merge-required")
    fake_forge = _forge_listing(
        {
            ("status:done", "all"): [candidate, included, closed_done],
            ("status:queued", "open"): [queued],
            ("status:in-progress", "open"): [in_progress],
            ("status:blocked", "open"): [blocked],
            ("status:blocked-human-review", "open"): [human_review],
            ("status:manual-merge-required", "open"): [manual_merge],
            ("status:not-needed", "all"): [not_needed],
        }
    )

    sorted_done, unparsable, states = load_integration_tasks(PARENT, forge=fake_forge)

    assert unparsable == []
    assert {task.subtask_id for task in sorted_done} == {
        "candidate",
        "included",
        "closed",
    }
    assert states.integrated == frozenset({"included", "closed", "unneeded"})
    assert states.not_integrated == {
        "queued": "status:queued",
        "in-progress": "status:in-progress",
        "blocked": "status:blocked",
        "human-review": "status:blocked-human-review",
        "manual-merge": "status:manual-merge-required",
    }
    assert "candidate" not in states.integrated
    assert "candidate" not in states.not_integrated


def test_pending_done_subject_is_not_an_integration_candidate():
    from dataclasses import replace

    from orchestune.integrator.tasks import load_integration_tasks

    pending = replace(
        _done_issue(11, "pending", parent={"number": PARENT}),
        labels=("status:done", "not-needed-review:pending"),
    )
    dependent = _labeled_issue(12, "dependent", "status:done", depends_on=("pending",))
    forge = _forge_listing({("status:done", "all"): [pending, dependent]})
    candidates, unparsable, states = load_integration_tasks(PARENT, forge=forge)
    assert [task.subtask_id for task in candidates] == ["dependent"]
    assert not unparsable
    assert states.not_integrated["pending"] == "not-needed-review:pending"


def test_sorts_done_tasks_using_injected_fake_forge():
    done_issue = _done_issue(1, "task-1")
    fake_forge = MagicMock()
    fake_forge.list_issues_by_label.side_effect = lambda label, state="open": (
        [done_issue] if label == "status:done" else []
    )

    sorted_done, unparsable = get_sorted_done_tasks(None, forge=fake_forge)

    assert unparsable == []
    assert [task.subtask_id for task in sorted_done] == ["task-1"]


def test_topological_order_respects_native_only_dependency():
    """#799レビュー指摘(Codex P1): `Task.depends_on`は本文由来の文字列のみを
    保持するようになった（ネイティブ`blocked_by`は`native_depends_on`）。
    ネイティブ依存しか宣言していないタスクを、依存なしとして扱ってはならない
    （統合順序を誤り、失敗・エスカレーション済みの依存元をブロック伝播から
    取りこぼす）。

    subtask_idはあえて辞書順が依存関係と逆になるよう選んでいる
    （"aaa-downstream" < "zzz-upstream"）。ネイティブ依存が消えて無エッジに
    なると、トポロジカルソートの同着タイブレークが辞書順になり、依存元より
    先に依存先が並んでしまう。
    """
    upstream = _done_issue(1, "zzz-upstream")
    downstream = IssueRecord(
        number=2,
        title="Issue 2",
        body="```yaml\nsubtask_id: aaa-downstream\nfootprint: []\n```\n",
        labels=("status:done",),
        created_at="2026-07-13T00:00:00Z",
        blocked_by=(1,),
    )
    fake_forge = MagicMock()
    fake_forge.list_issues_by_label.side_effect = lambda label, state="open": (
        [downstream, upstream] if label == "status:done" else []
    )

    sorted_done, unparsable = get_sorted_done_tasks(None, forge=fake_forge)

    assert unparsable == []
    assert [task.subtask_id for task in sorted_done] == [
        "zzz-upstream",
        "aaa-downstream",
    ]


def test_parent_scoped_filter_includes_metadata_only_children():
    """#485 review (P1): a child created while native sub-issue linking was
    unavailable has no `IssueRecord.parent`, only the body's
    `parent_issue_number`. It must still be scoped into
    `get_sorted_done_tasks(parent_issue_number=...)`, or the integrator
    never merges/closes it and `process_parent_completion` waits forever."""
    metadata_only_done = _done_issue(1, "task-1", parent=None, parent_in_body=100)
    fake_forge = MagicMock()
    fake_forge.list_issues_by_label.side_effect = lambda label, state="open": (
        [metadata_only_done] if label == "status:done" else []
    )

    sorted_done, unparsable = get_sorted_done_tasks(100, forge=fake_forge)

    assert unparsable == []
    assert [task.subtask_id for task in sorted_done] == ["task-1"]


def test_parent_scoped_filter_prefers_native_parent_over_stale_body_metadata():
    """#485 review (P2): once natively reparented, `issue.parent` is
    authoritative even if the body's `parent_issue_number` is stale (never
    rewritten) — otherwise the issue could indefinitely block the old
    parent's completion under the wrong scope."""
    reparented_done = _done_issue(
        1, "task-1", parent={"number": 200}, parent_in_body=100
    )
    fake_forge = MagicMock()
    fake_forge.list_issues_by_label.side_effect = lambda label, state="open": (
        [reparented_done] if label == "status:done" else []
    )

    sorted_done, _ = get_sorted_done_tasks(100, forge=fake_forge)
    assert sorted_done == []

    sorted_done, _ = get_sorted_done_tasks(200, forge=fake_forge)
    assert [task.subtask_id for task in sorted_done] == ["task-1"]


def test_ignore_patterns_default_to_empty_tuple_when_unspecified():
    """#407: `ignore_patterns`省略時は`build_dag`が空タプルで呼ばれる
    （既定の挙動を変えない）。"""
    done_issue = _done_issue(1, "task-1")
    fake_forge = MagicMock()
    fake_forge.list_issues_by_label.side_effect = lambda label, state="open": (
        [done_issue] if label == "status:done" else []
    )

    with patch(
        "orchestune.integrator.tasks.build_dag",
        autospec=True,
        wraps=lambda *a, **kw: MagicMock(),
    ) as mock_build_dag:
        get_sorted_done_tasks(None, forge=fake_forge)

    mock_build_dag.assert_called_once()
    assert mock_build_dag.call_args.kwargs.get("ignore_patterns", ()) == ()


def test_ignore_patterns_are_forwarded_to_build_dag():
    """#407: `orchestune-dag`向けの`dag_ignore_patterns`と同じく、
    `get_sorted_done_tasks`に渡された`ignore_patterns`が`build_dag`へ
    そのまま伝搬されること。#659以降、統合順序は明示依存だけで決まるが、
    Conflict Graph設定の再現性とAPI互換は維持する。"""
    done_issue = _done_issue(1, "task-1")
    fake_forge = MagicMock()
    fake_forge.list_issues_by_label.side_effect = lambda label, state="open": (
        [done_issue] if label == "status:done" else []
    )
    patterns = (re.compile(r"(^|/)package\.json$"),)

    with patch(
        "orchestune.integrator.tasks.build_dag",
        autospec=True,
        wraps=lambda *a, **kw: MagicMock(),
    ) as mock_build_dag:
        get_sorted_done_tasks(None, forge=fake_forge, ignore_patterns=patterns)

    mock_build_dag.assert_called_once()
    assert mock_build_dag.call_args.kwargs.get("ignore_patterns") == patterns


def test_threshold_defaults_to_default_similarity_threshold_when_unspecified():
    """#407/#415レビュー指摘: `threshold`省略時は
    `DEFAULT_SIMILARITY_THRESHOLD`が`build_dag`へ渡る（既定挙動を変えない）。"""
    from orchestune.dag.similarity import DEFAULT_SIMILARITY_THRESHOLD

    done_issue = _done_issue(1, "task-1")
    fake_forge = MagicMock()
    fake_forge.list_issues_by_label.side_effect = lambda label, state="open": (
        [done_issue] if label == "status:done" else []
    )

    with patch(
        "orchestune.integrator.tasks.build_dag",
        autospec=True,
        wraps=lambda *a, **kw: MagicMock(),
    ) as mock_build_dag:
        get_sorted_done_tasks(None, forge=fake_forge)

    mock_build_dag.assert_called_once()
    assert (
        mock_build_dag.call_args.kwargs.get("threshold") == DEFAULT_SIMILARITY_THRESHOLD
    )


def test_threshold_is_forwarded_to_build_dag():
    """#407/#415レビュー指摘: `orchestune-dag --threshold`向けの
    `dag_similarity_threshold`と同じく、`get_sorted_done_tasks`に渡された
    `threshold`が`build_dag`へそのまま伝搬されること。#659以降はConflict
    Graphだけに影響し、Precedence DAGの統合順序は変えない。"""
    done_issue = _done_issue(1, "task-1")
    fake_forge = MagicMock()
    fake_forge.list_issues_by_label.side_effect = lambda label, state="open": (
        [done_issue] if label == "status:done" else []
    )

    with patch(
        "orchestune.integrator.tasks.build_dag",
        autospec=True,
        wraps=lambda *a, **kw: MagicMock(),
    ) as mock_build_dag:
        get_sorted_done_tasks(None, forge=fake_forge, threshold=0.1)

    mock_build_dag.assert_called_once()
    assert mock_build_dag.call_args.kwargs.get("threshold") == 0.1


@pytest.mark.parametrize(
    ("label", "state"),
    [
        ("status:blocked-human-review", "open"),
        ("status:manual-merge-required", "open"),
        ("status:not-needed", "all"),
    ],
)
def test_dependency_in_escalation_or_not_needed_state_keeps_dag_order(
    label: str, state: str, capsys: pytest.CaptureFixture[str]
):
    """#1251: an escalated or not-needed dependency must be a DAG node.

    Before the fix it was never loaded, `build_dag` raised `KeyError` on B's
    reference, and the whole EPIC fell back to load order (D before C).
    """
    upstream = _labeled_issue(1, "task-a", label)
    dependent = _labeled_issue(2, "task-b", "status:done", ("task-a",))
    late = _labeled_issue(3, "aaa-task-d", "status:done", ("zzz-task-c",))
    early = _labeled_issue(4, "zzz-task-c", "status:done")
    fake_forge = _forge_listing(
        {
            (label, state): [upstream],
            ("status:done", "all"): [late, dependent, early],
        }
    )

    sorted_done, unparsable = get_sorted_done_tasks(PARENT, forge=fake_forge)

    assert unparsable == []
    order = [task.subtask_id for task in sorted_done]
    assert sorted(order) == ["aaa-task-d", "task-b", "zzz-task-c"]
    assert order.index("zzz-task-c") < order.index("aaa-task-d")
    assert "Failed to build DAG" not in capsys.readouterr().err


def test_loads_every_lifecycle_label_into_the_dag_node_set():
    """#1251: open ACTIVE/ESCALATION labels plus closed-on-completion not-needed."""
    fake_forge = _forge_listing(
        {("status:done", "all"): [_labeled_issue(1, "task-1", "status:done")]}
    )

    get_sorted_done_tasks(PARENT, forge=fake_forge)

    calls = {
        (call.args[0], call.kwargs.get("state", "open"))
        for call in fake_forge.list_issues_by_label.call_args_list
    }
    assert calls == {
        ("status:in-progress", "open"),
        ("status:queued", "open"),
        ("status:blocked", "open"),
        ("status:blocked-human-review", "open"),
        ("status:manual-merge-required", "open"),
        ("status:external-lock", "open"),
        ("status:done", "all"),
        ("status:not-needed", "all"),
    }


def test_unknown_dependency_is_ignored_without_losing_topological_order(
    capsys: pytest.CaptureFixture[str],
):
    """#1251: one dangling reference must not drop the EPIC to load order."""
    dangling = _labeled_issue(1, "task-b", "status:done", ("missing-task",))
    late = _labeled_issue(2, "aaa-task-d", "status:done", ("zzz-task-c",))
    early = _labeled_issue(3, "zzz-task-c", "status:done")
    fake_forge = _forge_listing({("status:done", "all"): [late, dangling, early]})

    sorted_done, _ = get_sorted_done_tasks(PARENT, forge=fake_forge)

    order = [task.subtask_id for task in sorted_done]
    assert order.index("zzz-task-c") < order.index("aaa-task-d")
    assert "task-b" in order
    err = capsys.readouterr().err
    assert "Failed to build DAG" not in err
    warnings = [line for line in err.splitlines() if "unknown dependencies" in line]
    assert warnings == [
        "Warning: Ignoring unknown dependencies while ordering integration: "
        "task-b -> missing-task"
    ]


def test_retired_replan_generation_does_not_duplicate_its_replacement(
    capsys: pytest.CaptureFixture[str],
):
    """#1251 review: replan retires an old generation as not-needed, removes its
    native parent link but keeps the body's `parent_issue_number`, and the
    replacement reuses the `subtask_id`. Only the current generation is a node.
    """
    retired = IssueRecord(
        number=1,
        title="Issue 1",
        body=(
            "```yaml\nsubtask_id: task-a\nfootprint: []\n"
            f"parent_issue_number: {PARENT}\n```\n"
        ),
        labels=("status:not-needed",),
        created_at="2026-07-13T00:00:00Z",
    )
    # Duplicate node IDs with different `depends_on` make `build_dag` raise.
    replacement = _labeled_issue(5, "task-a", "status:done", ("zzz-task-c",))
    late = _labeled_issue(2, "aaa-task-d", "status:done", ("zzz-task-c",))
    early = _labeled_issue(3, "zzz-task-c", "status:done")
    fake_forge = _forge_listing(
        {
            ("status:not-needed", "all"): [retired],
            ("status:done", "all"): [late, replacement, early],
        }
    )

    sorted_done, _ = get_sorted_done_tasks(PARENT, forge=fake_forge)

    order = [task.subtask_id for task in sorted_done]
    assert sorted(order) == ["aaa-task-d", "task-a", "zzz-task-c"]
    assert order.index("zzz-task-c") < order.index("aaa-task-d")
    assert order.index("zzz-task-c") < order.index("task-a")
    assert "Failed to build DAG" not in capsys.readouterr().err


def test_load_integration_tasks_skips_other_labels_when_parent_has_no_open_done():
    from orchestune.integrator.tasks import load_integration_tasks

    other_parent_done = _done_issue(1, "other-task", parent={"number": 999})
    closed_done = replace(
        _done_issue(2, "closed-task", parent={"number": PARENT}), state="CLOSED"
    )
    fake_forge = _forge_listing(
        {
            ("status:done", "all"): [other_parent_done, closed_done],
        }
    )

    sorted_done, unparsable, states = load_integration_tasks(PARENT, forge=fake_forge)

    assert sorted_done == []
    assert unparsable == []
    assert states.integrated == frozenset()
    assert states.not_integrated == {}
    fake_forge.list_issues_by_label.assert_called_once_with("status:done", state="all")


def test_load_integration_tasks_keeps_unparsable_open_done_for_warning():
    from orchestune.integrator.tasks import load_integration_tasks

    broken_open = IssueRecord(
        number=42,
        title="Broken footprint",
        body="No footprint block here",
        labels=("status:done",),
        created_at="2026-07-13T00:00:00Z",
        parent={"number": PARENT},
    )
    fake_forge = _forge_listing({("status:done", "all"): [broken_open]})

    sorted_done, unparsable, _states = load_integration_tasks(PARENT, forge=fake_forge)

    assert sorted_done == []
    assert [task.issue_number for task in unparsable] == [42]
