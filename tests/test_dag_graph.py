"""DAG構築・循環解消・footprint再計算・footprintパス正規化のテスト。

test_dag.py (1050行) からグラフ構築関連(#479)を分割。フロントマターパースは
test_dag_parsing.py、類似度計算は test_dag_similarity.py を参照。
"""

import json
import re
import textwrap

import pytest

from orchestune.dag.graph import (
    FootprintConflictChecker,
    build_dag,
    build_dag_from_plan,
    recompute_dag_for_footprint_change,
)
from orchestune.dag.models import (
    DagCycleError,
    SubTask,
    compile_extra_ignore_patterns,
)
from orchestune.dag.parsing import parse_decomposition_plan
from tests.dag_test_support import _subtask, _write_plan

pytestmark = pytest.mark.integration


class TestBuildDag:
    def test_separates_explicit_and_similarity_edges(self):
        subtasks = [
            _subtask("a", ["src/x.py"], ["x.foo"]),
            _subtask("b", ["src/x.py"], ["x.foo"], depends_on=[]),
            _subtask("c", ["src/z.py"], ["z.qux"], depends_on=["a"]),
        ]
        dag = build_dag(subtasks, threshold=0.2)
        reasons = {(e.source, e.target): e.reason for e in dag.edges}
        assert reasons[("a", "c")] == "explicit"
        assert ("a", "b") not in reasons
        assert dag.conflict_graph.has_conflict("a", "b")

    def test_threshold_changes_similarity_edge_outcome(self):
        subtasks = [
            _subtask("a", ["src/x.py", "src/1.py", "src/2.py", "src/3.py"], []),
            _subtask("b", ["src/x.py", "src/9.py", "src/8.py", "src/7.py"], []),
        ]
        dag_low_threshold = build_dag(subtasks, threshold=0.1)
        dag_high_threshold = build_dag(subtasks, threshold=0.9)
        assert len(dag_low_threshold.conflict_graph.edges) == 1
        assert len(dag_high_threshold.conflict_graph.edges) == 0

    def test_ignore_patterns_propagate_through_build_dag(self):
        subtasks = [
            _subtask("a", ["package.json", "src/a.py"], []),
            _subtask("b", ["package.json", "src/b.py"], []),
        ]
        extra_patterns = compile_extra_ignore_patterns([r"(^|/)package\.json$"])
        dag = build_dag(subtasks, threshold=0.1, ignore_patterns=extra_patterns)
        assert dag.conflict_graph.edges == ()

    def test_detects_cycle(self):
        subtasks = [
            _subtask("a", [], [], depends_on=["b"]),
            _subtask("b", [], [], depends_on=["a"]),
        ]
        with pytest.raises(DagCycleError):
            build_dag(subtasks)

    def test_topological_order_and_parallel_leaves(self):
        subtasks = [
            _subtask("a", [], []),
            _subtask("b", [], [], depends_on=["a"]),
            _subtask("c", [], []),
        ]
        dag = build_dag(subtasks)
        assert dag.topological_order.index("a") < dag.topological_order.index("b")
        assert set(dag.parallel_leaves) == {"a", "c"}

    def test_risky_subtask_ids_collected(self):
        risky = SubTask(
            id="r",
            description="",
            footprint=("credentials/token.json",),
            symbols=(),
            depends_on=(),
            risk=True,
            risk_reasons=("footprint:credentials/token.json",),
        )
        safe = _subtask("s", ["src/x.py"], [])
        dag = build_dag([risky, safe])
        assert dag.risky_subtask_ids == ["r"]

    def test_to_dict_is_json_serializable(self):
        subtasks = [
            _subtask("a", ["src/x.py"], []),
            _subtask("b", [], [], depends_on=["a"]),
        ]
        dag = build_dag(subtasks)
        serialized = json.dumps(dag.to_dict())
        assert "task" not in serialized or True  # just ensure no exception above
        data = json.loads(serialized)
        assert data["topological_order"] == ["a", "b"]


class TestRealProjectSymbolCollision:
    """実プロジェクト(manuscriptune)のシンボル衝突を想定した結合度テスト。"""

    def test_detect_bloat_shared_symbol_forces_dependency(self):
        plan = """\
        ---
        subtasks:
          - id: task-bloat-report
            description: "bloatレポート出力の改善"
            footprint: ["src/utils/detect_bloat.py"]
            symbols: ["scan_project", "check_file_bloat"]
          - id: task-bloat-cli
            description: "detect-bloat CLIオプション追加"
            footprint: ["src/utils/detect_bloat.py"]
            symbols: ["main", "scan_project"]
          - id: task-yaml-handler
            description: "YAMLハンドラの独立した改修"
            footprint: ["src/utils/yaml_handler.py"]
            symbols: ["load_yaml"]
        ---
        """
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "decomposition_plan.md"
            path.write_text(textwrap.dedent(plan), encoding="utf-8")
            dag_dict = build_dag_from_plan(path, threshold=0.2)

        reasons = {
            (e["left"], e["right"]): e["reason"] for e in dag_dict["conflict_edges"]
        }
        bloat_pair = ("task-bloat-cli", "task-bloat-report")
        alt_pair = ("task-bloat-report", "task-bloat-cli")
        assert (
            reasons.get(bloat_pair) == "similarity"
            or reasons.get(alt_pair) == "similarity"
        )

        # yaml_handler タスクは共有シンボル/ファイルが無いため独立のまま
        touching_yaml = [pair for pair in reasons if "task-yaml-handler" in pair]
        assert touching_yaml == []


class TestCommonUtilityPseudoCoupling:
    """#191: LoggerやConfigのような、多くのサブタスクが触れる共通ユーティリティを
    共有しているだけの疑似結合を、実質的な結合として誤検出しないことを確認する。"""

    def _common_utility_plan(self) -> str:
        # logger.Logger は5サブタスク全てが参照する「ありふれた共通ユーティリティ」。
        # task-one/task-two は logger.Logger 以外に固有のfootprint/symbolのみを持つ。
        return """\
        ---
        subtasks:
          - id: task-one
            description: "1番目の独立したタスク"
            footprint: ["src/one.py"]
            symbols: ["one.Foo", "shared.logger.Logger"]
          - id: task-two
            description: "2番目の独立したタスク"
            footprint: ["src/two.py"]
            symbols: ["two.Bar", "shared.logger.Logger"]
          - id: task-three
            description: "3番目の独立したタスク"
            footprint: ["src/three.py"]
            symbols: ["three.Baz", "shared.logger.Logger"]
          - id: task-four
            description: "4番目の独立したタスク"
            footprint: ["src/four.py"]
            symbols: ["four.Qux", "shared.logger.Logger"]
          - id: task-five
            description: "5番目の独立したタスク"
            footprint: ["src/five.py"]
            symbols: ["five.Quux", "shared.logger.Logger"]
        ---
        """

    def test_shared_common_utility_alone_does_not_create_edge(self, tmp_path):
        path = _write_plan(tmp_path, self._common_utility_plan())
        dag_dict = build_dag_from_plan(path, threshold=0.2)

        reasons = {
            (e["left"], e["right"]): e["reason"] for e in dag_dict["conflict_edges"]
        }
        pair = ("task-one", "task-two")
        alt_pair = ("task-two", "task-one")
        assert reasons.get(pair) is None and reasons.get(alt_pair) is None

    def test_genuine_shared_symbol_still_creates_edge(self, tmp_path):
        """logger.Logger のような共通ユーティリティのノイズがあっても、
        task-one/task-two だけが共有する固有シンボルがあれば結合は検出される。"""
        plan = """\
        ---
        subtasks:
          - id: task-one
            description: "1番目のタスク"
            footprint: ["src/one.py"]
            symbols: ["one.Foo", "shared.logger.Logger", "shared_helper.parse"]
          - id: task-two
            description: "2番目のタスク"
            footprint: ["src/two.py"]
            symbols: ["two.Bar", "shared.logger.Logger", "shared_helper.parse"]
          - id: task-three
            description: "3番目の独立したタスク"
            footprint: ["src/three.py"]
            symbols: ["three.Baz", "shared.logger.Logger"]
          - id: task-four
            description: "4番目の独立したタスク"
            footprint: ["src/four.py"]
            symbols: ["four.Qux", "shared.logger.Logger"]
          - id: task-five
            description: "5番目の独立したタスク"
            footprint: ["src/five.py"]
            symbols: ["five.Quux", "shared.logger.Logger"]
        ---
        """
        path = _write_plan(tmp_path, plan)
        dag_dict = build_dag_from_plan(path, threshold=0.2)

        reasons = {
            (e["left"], e["right"]): e["reason"] for e in dag_dict["conflict_edges"]
        }
        pair = ("task-one", "task-two")
        alt_pair = ("task-two", "task-one")
        assert (
            reasons.get(pair) == "similarity" or reasons.get(alt_pair) == "similarity"
        )


class TestRecomputeDagForFootprintChange:
    def test_detects_new_conflict_and_serializes(self):
        subtasks = {
            "a": _subtask("a", ["src/x.py"], ["x.foo"]),
            "b": _subtask("b", ["src/y.py"], ["y.bar"]),
        }
        # 実行中に task-a のfootprintが src/y.py にも及ぶことが判明したケース
        after, conflicts = recompute_dag_for_footprint_change(
            subtasks,
            subtask_id="a",
            updated_footprint=["src/x.py", "src/y.py"],
            updated_symbols=["x.foo", "y.bar"],
            threshold=0.2,
        )

        assert len(conflicts) == 1
        conflict = conflicts[0]
        assert conflict.subtask_id == "a"
        assert conflict.other_subtask_id == "b"
        assert conflict.blocked_subtask_id == "b"

        assert after.edges == []
        assert after.conflict_graph.has_conflict("a", "b")

    def test_no_conflict_when_already_explicit_dependency(self):
        subtasks = {
            "a": _subtask("a", ["src/x.py"], ["x.foo"]),
            "b": _subtask("b", ["src/y.py"], ["y.bar"], depends_on=["a"]),
        }
        after, conflicts = recompute_dag_for_footprint_change(
            subtasks,
            subtask_id="a",
            updated_footprint=["src/x.py", "src/y.py"],
            updated_symbols=["x.foo", "y.bar"],
            threshold=0.2,
        )
        assert conflicts == []
        assert after.topological_order.index("a") < after.topological_order.index("b")
        assert after.conflict_graph.has_conflict("a", "b")

    def test_risk_flag_is_monotonic_after_recompute(self):
        subtasks = {
            "a": SubTask(
                id="a",
                description="",
                footprint=("credentials/token.json",),
                symbols=(),
                depends_on=(),
                risk=True,
                risk_reasons=("footprint:credentials/token.json",),
            ),
        }
        after, _ = recompute_dag_for_footprint_change(
            subtasks,
            subtask_id="a",
            updated_footprint=["src/plain.py"],
            updated_symbols=[],
        )
        assert after.subtasks["a"].risk is True

    def test_unknown_subtask_id_raises(self):
        subtasks = {"a": _subtask("a", [], [])}
        with pytest.raises(KeyError):
            recompute_dag_for_footprint_change(
                subtasks, subtask_id="ghost", updated_footprint=[]
            )

    def test_ignore_patterns_generator_applies_to_both_internal_calls(self):
        # recompute_dag_for_footprint_changeは内部でbuild_similarity_edgesを
        # 2回呼ぶため、ジェネレータを渡しても2回目が空にならず、tuple指定時と
        # 同じ結果になること
        subtasks = {
            "a": _subtask("a", ["package.json"], []),
            "b": _subtask("b", ["package.json"], []),
        }
        pattern = re.compile(r"(^|/)package\.json$")

        def _pattern_generator():
            yield pattern

        after, conflicts = recompute_dag_for_footprint_change(
            subtasks,
            subtask_id="a",
            updated_footprint=["package.json", "src/only_a.py"],
            updated_symbols=[],
            threshold=0.1,
            ignore_patterns=_pattern_generator(),
        )
        assert conflicts == []
        assert after.edges == []
        assert after.conflict_graph.edges == ()


class TestConflictSymmetry:
    def test_priority_does_not_direct_a_conflict(self):
        subtasks = [
            SubTask("a", "", ("src/shared.py",), (), (), False, (), "medium"),
            SubTask("b", "", ("src/shared.py",), (), (), False, (), "high"),
        ]
        dag = build_dag(subtasks, threshold=0.1)
        assert dag.edges == []
        assert [(e.left, e.right) for e in dag.conflict_graph.edges] == [("a", "b")]

    def test_footprint_volume_does_not_direct_a_conflict(self):
        subtasks = [
            SubTask(
                "a", "", ("src/x.py", "src/shared.py"), (), (), False, (), "medium"
            ),
            SubTask("b", "", ("src/shared.py",), (), (), False, (), "medium"),
        ]
        dag = build_dag(subtasks, threshold=0.1)
        assert dag.edges == []
        assert dag.conflict_graph.has_conflict("a", "b")

    def test_id_order_only_canonicalizes_the_symmetric_representation(self):
        subtasks = [
            SubTask("a", "", ("src/shared.py",), (), (), False, (), "medium"),
            SubTask("b", "", ("src/shared.py",), (), (), False, (), "medium"),
        ]
        dag = build_dag(subtasks, threshold=0.1)
        edge = dag.conflict_graph.edges[0]
        assert (edge.left, edge.right) == ("a", "b")
        assert dag.conflict_graph.has_conflict("b", "a")


class TestCycleResolution:
    def _subtasks_with_precedence_and_conflicts(self):
        subtasks = [
            SubTask("a", "", ("src/a.py",), ("c_shared",), (), False, (), "medium"),
            SubTask(
                "b",
                "",
                ("src/b.py", "src/bc1.py", "src/bc2.py"),
                ("bc_shared",),
                ("a",),
                False,
                (),
                "high",
            ),
            SubTask(
                "c",
                "",
                ("src/c.py", "src/bc1.py", "src/bc2.py"),
                ("bc_shared", "c_shared"),
                (),
                False,
                (),
                "high",
            ),
        ]
        return subtasks

    def test_conflicts_do_not_create_or_require_cycle_resolution(self):
        dag = build_dag(self._subtasks_with_precedence_and_conflicts(), threshold=0.1)
        assert dag.topological_order.index("a") < dag.topological_order.index("b")
        assert not any("類似度エッジを自動解消" in warning for warning in dag.warnings)

    def test_conflicts_are_not_dropped_during_precedence_validation(self):
        dag = build_dag(self._subtasks_with_precedence_and_conflicts(), threshold=0.1)
        assert dag.conflict_graph.has_conflict("a", "c")
        assert dag.conflict_graph.has_conflict("b", "c")

    def test_does_not_resolve_explicit_only_cycles(self):
        # 明示的な依存関係のみで循環が発生した場合、自動解消できずに例外を投げること
        subtasks = [
            _subtask("a", [], [], depends_on=["b"]),
            _subtask("b", [], [], depends_on=["a"]),
        ]
        with pytest.raises(DagCycleError):
            build_dag(subtasks)


def test_subtask_post_init_normalizes_footprint():
    subtask = SubTask(
        id="task-1",
        description="Test subtask",
        footprint=("./src/core.py", "src\\utils.py"),
        symbols=(),
        depends_on=(),
        risk=False,
        risk_reasons=(),
    )
    assert subtask.footprint == ("src/core.py", "src/utils.py")
    assert subtask.touch_set() == frozenset({"src/core.py", "src/utils.py"})


def test_touch_set_ignore_patterns_generator_behaves_like_equivalent_tuple():
    # is_ignored_footprintは footprint の各パスに対して複数回呼ばれるため、
    # ジェネレータのような使い捨てiterableを渡しても、同じ内容のtupleを
    # 渡した場合と結果が一致すること
    subtask = _subtask("a", ["src/a.py", "package.json"], [])
    pattern = re.compile(r"(^|/)package\.json$")

    def _pattern_generator():
        yield pattern

    assert subtask.touch_set(_pattern_generator()) == subtask.touch_set((pattern,))
    assert subtask.touch_set((pattern,)) == frozenset({"src/a.py"})


def test_dag_conflict_edge_generated_for_unnormalized_equivalent_paths(tmp_path):
    plan_content = """\
    ---
    subtasks:
      - id: task-a
        description: "Task A"
        footprint:
          - ./src/core.py
        depends_on: []
      - id: task-b
        description: "Task B"
        footprint:
          - src/core.py
        depends_on: []
    ---
    """
    plan_path = _write_plan(tmp_path, plan_content)
    subtasks = parse_decomposition_plan(plan_path)

    res = build_dag(subtasks)

    # Footprints should be normalized to src/core.py
    assert res.subtasks["task-a"].footprint == ("src/core.py",)
    assert res.subtasks["task-b"].footprint == ("src/core.py",)

    # A symmetric conflict must exist due to the shared normalized footprint.
    assert res.edges == []
    assert len(res.conflict_graph.edges) == 1
    edge = res.conflict_graph.edges[0]
    assert edge.reason == "similarity"
    assert {edge.left, edge.right} == {"task-a", "task-b"}


class TestIgnoredFootprintLockfileSymmetry:
    """#844: uv移行後もpoetry.lockとuv.lockの組み込みfootprint除外が対称であること
    (両者だけを共有する2タスクが同じ競合結果になること)を固定する回帰テスト。"""

    @pytest.mark.parametrize("lockfile", ["poetry.lock", "uv.lock"])
    def test_touch_set_excludes_builtin_lockfiles(self, lockfile):
        subtask = _subtask("a", ["src/a.py", lockfile], [])
        assert subtask.touch_set() == frozenset({"src/a.py"})

    @pytest.mark.parametrize("lockfile", ["poetry.lock", "uv.lock"])
    def test_sharing_only_a_builtin_lockfile_creates_no_conflict_edge(self, lockfile):
        subtasks = [
            _subtask("a", [lockfile, "src/a.py"], []),
            _subtask("b", [lockfile, "src/b.py"], []),
        ]
        dag = build_dag(subtasks, threshold=0.1)
        assert dag.conflict_graph.edges == ()

    def test_explicit_shared_contract_writer_conflict_on_uv_lock_is_unaffected(self):
        # 組み込みfootprint除外はsimilarity/heuristicなshared-contract-hotspot
        # 検出にのみ作用し、明示的な shared_contract writer 競合
        # (build_shared_contract_conflicts) には影響しないこと。
        subtasks = [
            _subtask("a", ["uv.lock"], [], priority="medium"),
            _subtask("b", ["uv.lock"], [], priority="medium"),
        ]
        subtasks = [
            SubTask(
                id=s.id,
                description=s.description,
                footprint=s.footprint,
                symbols=s.symbols,
                depends_on=s.depends_on,
                risk=s.risk,
                risk_reasons=s.risk_reasons,
                shared_contract="deps",
                writes_shared_contract=True,
            )
            for s in subtasks
        ]
        dag = build_dag(subtasks, threshold=0.1)
        reasons = {(e.left, e.right): e.reason for e in dag.conflict_graph.edges}
        assert reasons.get(("a", "b")) == "shared-contract"


class TestConfigurableHotspotConfigAndPropagation:
    """#1963: ホットスポット設定のスキーマ検証・読み込み・グラフ伝播。"""

    def test_extract_and_compile_hotspot_patterns_with_hyphen_aliases(self):
        from orchestune.dag.models import (
            compile_hotspot_ignore_patterns,
            compile_hotspot_patterns,
            extract_dag_hotspot_ignore_patterns,
            extract_dag_hotspot_patterns,
        )

        assert extract_dag_hotspot_patterns({}) == []
        assert extract_dag_hotspot_ignore_patterns({}) == []

        cfg = {
            "dag-hotspot-patterns": [r"(^|/)mod\.rs$", r"(^|/)router\.py$"],
            "dag-hotspot-ignore-patterns": [r"(^|/)cli\.py$"],
        }
        added = compile_hotspot_patterns(extract_dag_hotspot_patterns(cfg))
        ignored = compile_hotspot_ignore_patterns(
            extract_dag_hotspot_ignore_patterns(cfg)
        )
        assert len(added) == 2
        assert len(ignored) == 1
        assert added[0].search("src/mod.rs")
        assert ignored[0].search("pkg/cli.py")

    @pytest.mark.parametrize(
        "bad_config",
        [
            {"dag_hotspot_patterns": "not-a-list"},
            {"dag_hotspot_patterns": [""]},
            {"dag_hotspot_patterns": [123]},
            {"dag-hotspot-patterns": ["[unclosed"]},
            {"dag_hotspot_ignore_patterns": "not-a-list"},
            {"dag_hotspot_ignore_patterns": [""]},
            {"dag-hotspot-ignore-patterns": ["(unclosed"]},
        ],
    )
    def test_validate_toml_config_rejects_invalid_hotspot_patterns(self, bad_config):
        from orchestune.config_contracts import ConfigError
        from orchestune.config_schema import validate_toml_config

        with pytest.raises(ConfigError):
            validate_toml_config(bad_config)

    def test_dispatcher_loader_populates_hotspot_patterns(self, tmp_path, fake_forge):
        from orchestune.dispatch.config.loader import load_and_resolve_config

        cfg = load_and_resolve_config(
            ["--parent-issue", "1"],
            cwd=tmp_path,
            forge=fake_forge,
            load_config_fn=lambda _: {
                "dag-hotspot-patterns": [r"(^|/)mod\.rs$"],
                "dag-hotspot-ignore-patterns": [r"(^|/)cli\.py$"],
            },
            build_target_fn=lambda _: None,
            resolve_paths_fn=lambda _a, _c: (
                tmp_path / "run_state.json",
                tmp_path / "worktrees",
            ),
        )
        assert len(cfg.dag_hotspot_patterns) == 1
        assert cfg.dag_hotspot_patterns[0].search("src/mod.rs")
        assert len(cfg.dag_hotspot_ignore_patterns) == 1
        assert cfg.dag_hotspot_ignore_patterns[0].search("pkg/cli.py")

    def test_build_dag_and_recompute_propagate_hotspot_patterns(self):
        from orchestune.dag.models import (
            compile_hotspot_ignore_patterns,
            compile_hotspot_patterns,
        )

        custom = compile_hotspot_patterns([r"(^|/)mod\.rs$", r"(^|/)router\.py$"])
        ignore = compile_hotspot_ignore_patterns([r"(^|/)cli\.py$"])

        subtasks = [
            _subtask("a", ["src/mod.rs"], []),
            _subtask("b", ["src/router.py"], []),
        ]
        dag_default = build_dag(subtasks, threshold=0.9)
        assert dag_default.conflict_graph.edges == ()

        dag_custom = build_dag(subtasks, threshold=0.9, hotspot_patterns=custom)
        assert [e.reason for e in dag_custom.conflict_graph.edges] == [
            "shared-contract-hotspot"
        ]
        assert len(dag_custom.contract_warnings) == 1

        cli_subtasks = [
            _subtask("a", ["pkg/cli.py"], []),
            _subtask("b", ["pkg/main.py"], []),
        ]
        dag_ignored = build_dag(
            cli_subtasks, threshold=0.9, hotspot_ignore_patterns=ignore
        )
        assert dag_ignored.conflict_graph.edges == ()
        assert dag_ignored.contract_warnings == ()

        recomputed, conflicts = recompute_dag_for_footprint_change(
            {
                "a": _subtask("a", ["src/a.py"], []),
                "b": _subtask("b", ["src/router.py"], []),
            },
            "a",
            updated_footprint=["src/mod.rs"],
            threshold=0.9,
            hotspot_patterns=custom,
        )
        assert recomputed.conflict_graph.has_conflict("a", "b")
        assert len(conflicts) == 1
        assert conflicts[0].reason == "shared-contract-hotspot"


class TestTopologySinglePass:
    """#2466: 正常DAGでの _detect_cycle 省略と反復DFSによる閉路診断。"""

    def test_valid_dag_skips_detect_cycle_and_preserves_order(self, monkeypatch):
        from orchestune.dag import graph

        calls: list[list[str]] = []
        original = graph._detect_cycle

        def spy_detect(node_ids, edges, **kwargs):
            calls.append(list(node_ids))
            return original(node_ids, edges, **kwargs)

        monkeypatch.setattr(graph, "_detect_cycle", spy_detect)

        subtasks = [
            _subtask("a", [], []),
            _subtask("z", [], []),
            _subtask("b", [], [], depends_on=["a"]),
        ]
        dag = build_dag(subtasks)
        assert dag.topological_order == ["a", "z", "b"]
        assert dag.parallel_leaves == ["a", "z"]
        assert calls == []

    def test_cycle_diagnostics_self_loop_downstream_and_disconnected(self):
        # 自己辺: a -> a
        with pytest.raises(DagCycleError, match=r"循環参照を検出しました: a -> a"):
            build_dag([_subtask("a", [], [], depends_on=["a"])])

        # a -> b -> a と下流 b -> c (c を診断に混ぜない)
        with pytest.raises(DagCycleError) as exc_info:
            build_dag(
                [
                    _subtask("a", [], [], depends_on=["b"]),
                    _subtask("b", [], [], depends_on=["a"]),
                    _subtask("c", [], [], depends_on=["b"]),
                ]
            )
        msg = str(exc_info.value)
        assert "a -> b -> a" in msg
        assert "c" not in msg

        # 非連結成分: x -> y と p -> q -> p
        with pytest.raises(DagCycleError) as exc_disconnected:
            build_dag(
                [
                    _subtask("x", [], []),
                    _subtask("y", [], [], depends_on=["x"]),
                    _subtask("p", [], [], depends_on=["q"]),
                    _subtask("q", [], [], depends_on=["p"]),
                ]
            )
        msg_disc = str(exc_disconnected.value)
        assert "p -> q -> p" in msg_disc
        assert "x" not in msg_disc and "y" not in msg_disc

    def test_deep_chain_and_deep_cycle_exceeding_recursion_limit(self):
        import sys

        from orchestune.dag.graph import _topological_sort
        from orchestune.dag.models import DagEdge

        limit_before = sys.getrecursionlimit()
        n = limit_before + 50
        node_ids = [f"n{i:04d}" for i in range(n)]
        chain_edges = [
            DagEdge(source=node_ids[i], target=node_ids[i + 1], reason="explicit")
            for i in range(n - 1)
        ]

        order = _topological_sort(node_ids, chain_edges)
        assert order == node_ids
        assert sys.getrecursionlimit() == limit_before

        # 末尾から直前への戻り辺を追加
        cyclic_edges = [
            *chain_edges,
            DagEdge(source=node_ids[-1], target=node_ids[-2], reason="explicit"),
        ]
        with pytest.raises(DagCycleError) as exc_info:
            _topological_sort(node_ids, cyclic_edges)
        assert f"{node_ids[-2]} -> {node_ids[-1]} -> {node_ids[-2]}" in str(
            exc_info.value
        )
        assert sys.getrecursionlimit() == limit_before

    def test_topological_sort_fallback_error_when_cycle_not_found(self, monkeypatch):
        from orchestune.dag import graph
        from orchestune.dag.models import DagEdge

        monkeypatch.setattr(graph, "_detect_cycle", lambda *args, **kwargs: None)
        with pytest.raises(
            DagCycleError,
            match="トポロジカルソートに失敗しました（循環参照が疑われます）",
        ):
            graph._topological_sort(
                ["a", "b"],
                [
                    DagEdge(source="a", target="b", reason="explicit"),
                    DagEdge(source="b", target="a", reason="explicit"),
                ],
            )


class TestFootprintConflictChecker:
    def _subtasks(self):
        return {
            "a": _subtask("a", ["src/a.py"], ["symbol.a"]),
            "b": _subtask("b", ["src/b.py"], ["symbol.b"]),
            "c": _subtask("c", ["src/c.py"], ["symbol.c"]),
        }

    def test_matches_full_recompute_for_each_change_without_accumulating(self):
        from orchestune.dag import graph

        subtasks = self._subtasks()
        calls = 0
        original_build = graph._build_conflicts
        changed_to_b = ("src/a.py", "src/b.py")
        expected_b = recompute_dag_for_footprint_change(
            subtasks, "a", updated_footprint=changed_to_b, threshold=0.2
        )[1]
        changed_to_c = ("src/a.py", "src/c.py")
        expected_c = recompute_dag_for_footprint_change(
            subtasks, "a", updated_footprint=changed_to_c, threshold=0.2
        )[1]

        def count_build(*args, **kwargs):
            nonlocal calls
            calls += 1
            return original_build(*args, **kwargs)

        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(graph, "_build_conflicts", count_build)
            checker = FootprintConflictChecker(subtasks, threshold=0.2)
            assert calls == 1
            assert checker.check("a", updated_footprint=("src/a.py",)) == []
            assert calls == 1

            assert checker.check("a", updated_footprint=changed_to_b) == expected_b
            assert calls == 2

            assert checker.check("a", updated_footprint=changed_to_c) == expected_c
            assert calls == 3

        assert subtasks == self._subtasks()

    def test_unknown_subtask_raises_key_error(self):
        checker = FootprintConflictChecker(self._subtasks())

        with pytest.raises(KeyError, match="unknown"):
            checker.check("unknown", updated_footprint=("src/new.py",))

    def test_invalid_baseline_cycle_is_not_skipped(self):
        subtasks = {
            "a": _subtask("a", [], [], depends_on=("b",)),
            "b": _subtask("b", [], [], depends_on=("a",)),
        }

        with pytest.raises(DagCycleError):
            FootprintConflictChecker(subtasks)

    def test_rebuilds_all_idf_weights_after_a_change(self, monkeypatch):
        from orchestune.dag import graph

        subtasks = {
            "a": _subtask("a", ["src/shared.py", "src/a.py"], []),
            "b": _subtask("b", ["src/shared.py", "src/b.py"], []),
            "c": _subtask("c", ["src/c.py"], []),
        }
        checker = FootprintConflictChecker(subtasks, threshold=0.1)
        expected_dag, expected_conflicts = recompute_dag_for_footprint_change(
            subtasks,
            "c",
            updated_footprint=("src/c.py", "src/shared.py"),
            threshold=0.1,
        )
        baseline_graph = graph.build_conflict_graph(
            list(subtasks.values()), threshold=0.1
        )
        baseline_ab = next(
            edge for edge in baseline_graph.edges if edge.pair == frozenset({"a", "b"})
        )
        original_build = graph._build_conflicts
        built_graphs = []

        def capture_build(*args, **kwargs):
            result = original_build(*args, **kwargs)
            built_graphs.append(result)
            return result

        monkeypatch.setattr(graph, "_build_conflicts", capture_build)
        conflicts = checker.check("c", updated_footprint=("src/c.py", "src/shared.py"))

        changed_ab = next(
            edge
            for edge in built_graphs[-1].edges
            if edge.pair == frozenset({"a", "b"})
        )
        assert built_graphs[-1].edges == expected_dag.conflict_graph.edges
        assert conflicts == expected_conflicts
        assert changed_ab.score != baseline_ab.score

    def test_shared_document_conflict_matches_full_recompute(self):
        subtasks = {
            "writer": SubTask(
                "writer",
                "",
                ("docs/writer.md",),
                (),
                (),
                False,
                (),
                shared_contract="registry",
                writes_shared_contract=True,
            ),
            "other-writer": SubTask(
                "other-writer",
                "",
                ("src/other.py",),
                (),
                (),
                False,
                (),
                shared_contract="registry",
                writes_shared_contract=True,
            ),
            "consumer": SubTask(
                "consumer",
                "",
                ("src/consumer.py",),
                (),
                (),
                False,
                (),
                shared_contract="registry",
            ),
        }
        checker = FootprintConflictChecker(subtasks)
        changed_footprint = ("src/consumer.py", "docs/writer.md")
        expected = recompute_dag_for_footprint_change(
            subtasks, "consumer", updated_footprint=changed_footprint
        )[1]

        conflicts = checker.check("consumer", updated_footprint=changed_footprint)

        assert conflicts == expected
        assert {item.other_subtask_id for item in conflicts} == {
            "writer",
            "other-writer",
        }

    def test_explicit_dependency_still_suppresses_new_conflict(self):
        subtasks = {
            "a": _subtask("a", ["src/a.py"], []),
            "b": _subtask("b", ["src/b.py"], [], depends_on=("a",)),
        }
        checker = FootprintConflictChecker(subtasks, threshold=0.1)

        assert (
            checker.check("a", updated_footprint=("src/a.py", "src/b.py"))
            == recompute_dag_for_footprint_change(
                subtasks,
                "a",
                updated_footprint=("src/a.py", "src/b.py"),
                threshold=0.1,
            )[1]
            == []
        )
