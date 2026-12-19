"""Architecture invariants kept visible while the package is refactored."""

from __future__ import annotations

import ast
import copy
import functools
import inspect
import re
import tomllib
from collections import defaultdict
from pathlib import Path
from typing import Any

from active_worktree_architecture_support import (
    production_active_worktree_violations,
    unused_active_worktree_exceptions,
)
from architecture_layer_table_support import layer_table_tokens, parse_layer_table
from architecture_layers_support import EXPECTED_LAYERS
from architecture_source_support import _source_ast, _source_text
from architecture_test_support import (
    _SUBPROCESS_CALLS,
    PACKAGE_NAME,
    PACKAGE_ROOT,
    _assigned_names,
    _cross_package_private_imports,
    _cycle_members,
    _import_graph,
    _layer_table_universe,
    _package_asts,
    _package_cycle_edges,
    _package_import_graph,
    _package_modules,
    _relative_import_name,
    _subprocess_command_modules,
    _top_level_package,
)
from dependency_boundary_test_support import (
    production_boundary_violations,
    unused_production_boundary_exceptions,
)

TESTS_ROOT = (Path(__file__).parent).resolve()
REPO_ROOT = (Path(__file__).parents[1]).resolve()
SKILLS_ROOT = (REPO_ROOT / "skills").resolve()
DOCS_ROOT = (REPO_ROOT / "docs").resolve()
DOC_LANGUAGES = ("en", "ja")
# Repository-only workflows rely on this checkout and are absent from the
# installer bundles and the wheel/sdist force-include tables.
PACKAGING_EXCLUDED_SKILLS = frozenset(
    {"local-ci-developer", "issue-design-review", "requirement-test-audit"}
)


def test_dispatch_dependency_boundary() -> None:
    assert production_boundary_violations(REPO_ROOT) == ()
    assert unused_production_boundary_exceptions(REPO_ROOT) == ()


def test_active_worktree_ownership_boundary() -> None:
    assert production_active_worktree_violations(REPO_ROOT) == ()
    assert unused_active_worktree_exceptions(REPO_ROOT) == ()


# The layer assignment is a design decision, so it lives here rather than being
# parsed back out of the architecture documents. `_module_layer()` reads this,
# which keeps `test_no_module_imports_a_strictly_higher_layer` independent of
# prose: moving a module to a lower layer in a document used to silence real
# violations instead of failing (#515). The documents are checked against this
# mapping by `test_documented_layers_match_the_expected_layers`.
L4_MODULES = EXPECTED_LAYERS[4]
ALLOWED_L4_DEPENDENTS = {
    "claim.cli": frozenset({"cli"}),
    "complete.cli": frozenset({"cli"}),
    "recovery.cli": frozenset({"cli"}),
    "dag.cli": frozenset({"cli"}),
    "dispatch.dispatcher": frozenset({"cli"}),
    "dispatch.doctor.cli": frozenset({"cli"}),
    "dispatch.review_cli": frozenset({"cli"}),
    "dispatch.gc_cli": frozenset({"cli"}),
    "monitor": frozenset({"cli"}),
    "provisioning.cli": frozenset({"cli"}),
    "replan.cli": frozenset({"cli"}),
    "remediation.cli": frozenset({"cli"}),
    "config_wizard.cli": frozenset({"cli"}),
    "context.cli": frozenset({"cli"}),
    "installer.cli": frozenset({"cli"}),
    "maintenance.cli": frozenset({"cli"}),
    "scratch.cli": frozenset({"cli"}),
    "workflow.cli": frozenset({"cli"}),
    "routing.cli": frozenset({"cli"}),
    "local.cli": frozenset({"cli"}),
}
EXPECTED_SUBPROCESS_COMMAND_MODULES = {
    "gh": {"forge.admin"},
    "git": {"infra.git_cli"},
}
_COMMAND_ROW = re.compile(r"^\s*\|\s*`(git|gh)`\s*\|")
# Dotted so a module under a subpackage can be documented as `sub.worker`,
# matching the name `_module_name()` produces for it.
_BACKTICKED = re.compile(r"`([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)`")
_BOUNDED_RECOVERY_LIMIT_NAME = re.compile(
    r"^(?:max_.*(?:retries|reclaims)|.*_timeout_seconds)$"
)
# #566: This is intentionally an allowlist rather than a control-flow guesser.
# It catches new finite retry/recovery limits by name, then makes the terminal
# behaviour they promise explicit and mechanically checked.  A limit that is
# not part of a retry/recovery loop (for example a throughput window) must not
# be added here; its boundedness is verified by its owning feature's tests.
BOUNDED_RECOVERY_TERMINALS = {
    "max_recompute_retries": ("dispatch/rebase.py", "forced_serial"),
    "max_task_reclaims": ("dispatch/gc/zombies.py", "apply_human_review_escalation"),
    "task_timeout_seconds": ("dispatch/gc/zombies.py", "apply_human_review_escalation"),
    "max_early_death_retries": (
        "dispatch/gc/completion.py",
        "apply_human_review_escalation",
    ),
    "max_review_timeout_retries": (
        "dispatch/gc/completion.py",
        "apply_human_review_escalation",
    ),
    # #1270: an exhausted session-limit budget escalates through the shared
    # completion escalation, not through the generic reclaim budget.
    "max_usage_limit_retries": (
        "dispatch/gc/completion.py",
        "apply_human_review_escalation",
    ),
    "not_needed_review_timeout_seconds": (
        "integrator/coordinator.py",
        "apply_human_review_escalation",
    ),
    # #820: every bound on Integrator execution ends in a confirmed-timeout retry
    # budget whose last timeout, or any unconfirmed stop/rollback/write, escalates
    # the parent Issue to human review (`ExecutionState.escalate`).
    "integration_dependency_timeout_seconds": (
        "integrator/execution.py",
        "apply_human_review_escalation",
    ),
    "integration_remote_ci_timeout_seconds": (
        "integrator/remote_ci_gate.py",
        "handle_merge_failure",
    ),
    "integration_ci_timeout_seconds": (
        "integrator/execution.py",
        "apply_human_review_escalation",
    ),
    "integration_cycle_timeout_seconds": (
        "integrator/execution.py",
        "apply_human_review_escalation",
    ),
    "integration_cleanup_timeout_seconds": (
        "integrator/execution.py",
        "apply_human_review_escalation",
    ),
    "integration_command_timeout_seconds": (
        "integrator/execution.py",
        "apply_human_review_escalation",
    ),
    "max_integration_timeout_retries": (
        "integrator/execution.py",
        "apply_human_review_escalation",
    ),
    "semantic_review_timeout_seconds": (
        "dispatch/semantic_review/adapters.py",
        "apply_human_review_escalation",
    ),
    # #1436: an unanswered review request stops at the ack deadline.
    "semantic_review_ack_timeout_seconds": (
        "dispatch/semantic_review/adapters.py",
        "apply_human_review_escalation",
    ),
    "semantic_fix_timeout_seconds": (
        "dispatch/semantic_review/adapters.py",
        "apply_human_review_escalation",
    ),
    "semantic_fix_idle_timeout_seconds": (
        "dispatch/semantic_review/adapters.py",
        "apply_human_review_escalation",
    ),
    "semantic_ci_timeout_seconds": (
        "dispatch/semantic_review/adapters.py",
        "apply_human_review_escalation",
    ),
    "semantic_attempt_timeout_seconds": (
        "dispatch/semantic_review/adapters.py",
        "apply_human_review_escalation",
    ),
    "max_semantic_fix_retries": (
        "dispatch/semantic_review/adapters.py",
        "apply_human_review_escalation",
    ),
}


def _l4_dependents(graph: dict[str, set[str]]) -> dict[str, set[str]]:
    dependents: dict[str, set[str]] = defaultdict(set)
    for module, dependencies in graph.items():
        for dependency in dependencies & L4_MODULES:
            dependents[dependency].add(module)
    return dict(dependents)


def test_package_import_graph_does_not_gain_cycles() -> None:
    assert _cycle_members(_import_graph()) == set()


def test_l4_modules_do_not_gain_new_dependents() -> None:
    unexpected = {
        module: dependents - ALLOWED_L4_DEPENDENTS.get(module, frozenset())
        for module, dependents in _l4_dependents(_import_graph()).items()
        if dependents - ALLOWED_L4_DEPENDENTS.get(module, frozenset())
    }
    assert unexpected == {}


def test_internal_imports_are_not_hidden_inside_functions() -> None:
    hidden_imports: list[str] = []
    modules = _package_modules()
    for module, tree in _package_asts().items():
        short_name = module.removeprefix(f"{PACKAGE_NAME}.")
        is_package = modules[module].name == "__init__.py"
        for function in (
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        ):
            for node in ast.walk(function):
                if isinstance(node, ast.Import):
                    names = [
                        alias.name
                        for alias in node.names
                        if alias.name == PACKAGE_NAME
                        or alias.name.startswith(f"{PACKAGE_NAME}.")
                    ]
                elif isinstance(node, ast.ImportFrom):
                    imported = _relative_import_name(
                        module, node, is_package=is_package
                    )
                    names = (
                        [imported]
                        if imported == PACKAGE_NAME
                        or (
                            imported is not None
                            and imported.startswith(f"{PACKAGE_NAME}.")
                        )
                        else []
                    )
                else:
                    names = []
                hidden_imports.extend(
                    f"{short_name}:{getattr(node, 'lineno', '?')}:{name}"
                    for name in names
                )
    assert hidden_imports == []


def _architecture_doc(lang: str) -> list[str]:
    text: str = _source_text(DOCS_ROOT / lang / "architecture.md")
    return list(text.splitlines())


def _determinism_section(lang: str) -> list[str]:
    """`<a id="determinism"></a>`直後の`###`見出しから、次の同位以上の見出しまたは
    水平線の直前までの行を返す。

    節タイトルは言語ごとに異なり、節番号は再構成で変わりうるため（#1316）、
    両言語で共通の明示アンカーで探す。`####`以下の小見出しは節の内容として
    取り込む（打ち切るのはL1-L3の見出しのみ）。
    """
    lines = _architecture_doc(lang)
    anchors = [i for i, line in enumerate(lines) if line == '<a id="determinism"></a>']
    if len(anchors) != 1:
        return []
    heading = next(
        (i for i in range(anchors[0] + 1, len(lines)) if lines[i].strip()), None
    )
    if heading is None or not lines[heading].startswith("### "):
        return []
    collected = [lines[heading]]
    for line in lines[heading + 1 :]:
        if re.match(r"#{1,3} ", line) or line.startswith("---"):
            break
        collected.append(line)
    return collected


def _row_cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _documented_layers(lang: str) -> dict[int, list[str]]:
    """The module-layer table of `lang`, wildcards expanded, as {layer: modules}.

    Layers are read from the rows the code spans sit in -- never from
    `EXPECTED_LAYERS` -- so a wrongly placed `pkg.*` or exception fails the
    doc-sync test by name (#515, #1322). Malformed tables raise `ValueError`.
    """
    modules, packages = _layer_table_universe()
    documented: dict[int, list[str]] = parse_layer_table(
        _architecture_doc(lang), modules, packages
    )
    return documented


def _documented_subprocess_partition(lang: str) -> dict[str, set[str]]:
    """The command/module rows of the '`git`/`gh` stay in L1' table."""
    return {
        _row_cells(line)[0].strip("`"): set(_BACKTICKED.findall(_row_cells(line)[-1]))
        for line in _architecture_doc(lang)
        if _COMMAND_ROW.match(line)
    }


def _module_layer() -> dict[str, int]:
    """Every layered module's layer, from `EXPECTED_LAYERS` — never from a doc."""
    return {
        module: layer
        for layer, modules in EXPECTED_LAYERS.items()
        for module in modules
    }


def test_git_and_gh_subprocess_modules_are_strictly_partitioned() -> None:
    assert _subprocess_command_modules() == EXPECTED_SUBPROCESS_COMMAND_MODULES


def test_expected_layers_cover_every_module_exactly_once() -> None:
    """`EXPECTED_LAYERS` is the layer map, so it is what must stay exhaustive.

    `orchestune/__init__.py` is the one file with no layer: it declares the
    boundary rather than living inside it. The exemption is stated in both
    architecture documents, and what the package root may import is asserted
    by `test_package_root_declares_a_public_api_without_entrypoints`.
    """
    package_modules = {
        module.removeprefix(f"{PACKAGE_NAME}.")
        for module in _package_modules()
        if module != PACKAGE_NAME
    }
    listed = [module for modules in EXPECTED_LAYERS.values() for module in modules]
    assert sorted(listed) == sorted(set(listed)), "module assigned to two layers"
    assert set(listed) == package_modules, "EXPECTED_LAYERS is out of date"


def test_infra_package_holds_only_l0_and_l1_modules() -> None:
    """`infra` is the domain-free foundation: only L0 helpers and L1 adapters.

    Package name and layer used to disagree (L2 modules lived in `infra`), so
    the table could not be read by package. A module that has a purpose of its
    own belongs to the feature that owns it, not to `infra` (#1319).
    """
    infra_modules = sorted(
        module.removeprefix(f"{PACKAGE_NAME}.")
        for module in _package_modules()
        if module == f"{PACKAGE_NAME}.infra"
        or module.startswith(f"{PACKAGE_NAME}.infra.")
    )
    assert infra_modules, "no infra modules found: the package scan is broken"
    layer_of = _module_layer()
    unlayered = [module for module in infra_modules if module not in layer_of]
    assert unlayered == [], f"infra modules missing from EXPECTED_LAYERS: {unlayered}"
    above_l1 = {
        module: layer_of[module] for module in infra_modules if layer_of[module] > 1
    }
    assert above_l1 == {}, f"infra must hold only L0/L1 modules, found: {above_l1}"


def test_documented_layers_match_the_expected_layers() -> None:
    """Both documents must reproduce `EXPECTED_LAYERS` — the one doc-sync check.

    This is the only place the layer tables are read. A document that drifts
    fails here by name; it can no longer change what the layering test enforces.
    """
    expected = {layer: set(modules) for layer, modules in EXPECTED_LAYERS.items()}
    for lang in DOC_LANGUAGES:
        documented = _documented_layers(lang)
        for layer, modules in documented.items():
            assert sorted(modules) == sorted(
                set(modules)
            ), f"{lang}: module listed twice in the L{layer} row"
        assert {
            layer: set(modules) for layer, modules in documented.items()
        } == expected, f"{lang}: layer table does not match EXPECTED_LAYERS"


def test_layer_table_tokens_match_between_languages() -> None:
    """ja and en must list the same code spans per layer, not just expand alike."""
    tokens = {
        lang: {
            layer: sorted(row)
            for layer, row in layer_table_tokens(_architecture_doc(lang)).items()
        }
        for lang in DOC_LANGUAGES
    }
    assert tokens["ja"] == tokens["en"]


def test_no_module_imports_a_strictly_higher_layer() -> None:
    layer = _module_layer()
    violations = [
        f"{module}(L{layer[module]}) -> {dependency}(L{layer[dependency]})"
        for module, dependencies in _import_graph().items()
        if module in layer
        for dependency in dependencies
        # The package root itself is the boundary declaration, not a layer member;
        # `from orchestune import <submodule>` records an edge to it.
        if dependency in layer and layer[dependency] > layer[module]
    ]
    assert sorted(violations) == []


def _pure_contract_violations(contract_modules: set[str]) -> list[str]:
    """Direct or transitive forge/process dependencies of dependency-free modules."""
    forbidden_roots = {
        "subprocess",
        "requests",
        "httpx",
        "urllib",
        "orchestune.forge",
    }
    violations: list[str] = []
    asts = _package_asts()
    import_graph = _import_graph()
    for module_name in contract_modules:
        tree = asts[f"{PACKAGE_NAME}.{module_name}"]
        imports = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        } | {
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module is not None
        }
        violations.extend(
            f"{module_name} imports {imported}"
            for imported in imports
            if any(
                imported == root or imported.startswith(f"{root}.")
                for root in forbidden_roots
            )
        )
        reachable: set[str] = set()
        pending = [module_name]
        while pending:
            current = pending.pop()
            for dependency in import_graph.get(current, ()):
                if dependency not in reachable:
                    reachable.add(dependency)
                    pending.append(dependency)
        violations.extend(
            f"{module_name} transitively imports {dependency}"
            for dependency in reachable
            if dependency == "forge"
            or dependency.startswith("forge.")
            or dependency == "infra.git_cli"
        )
    return violations


def test_replan_shared_contract_has_no_forge_or_process_dependencies() -> None:
    assert (
        _pure_contract_violations(
            {"replan.impact_models", "replan.models", "replan.plan"}
        )
        == []
    )


def test_status_machine_is_pure_and_independent_of_forge_and_process_code() -> None:
    """#1217: the role table and transition plan are Forge-independent values."""
    assert _pure_contract_violations({"ledger.status_machine"}) == []
    assert _import_graph()["ledger.status_machine"] == {"labels"}
    assert (
        _module_layer()["ledger.status_machine"]
        == _module_layer()["ledger.status_labels"]
    )


def test_status_events_is_pure_and_stays_beside_the_status_machine() -> None:
    """#1264: the Event model depends only on the status machine and L0."""
    assert _pure_contract_violations({"ledger.status_events"}) == []
    assert _import_graph()["ledger.status_events"] == {
        "bounded_limit",
        "labels",
        "ledger.status_machine",
    }
    assert (
        _module_layer()["ledger.status_events"]
        == _module_layer()["ledger.status_machine"]
    )


def test_documented_subprocess_partition_matches_the_enforced_one() -> None:
    expected = {
        command: set(modules)
        for command, modules in EXPECTED_SUBPROCESS_COMMAND_MODULES.items()
    }
    for lang in DOC_LANGUAGES:
        assert _documented_subprocess_partition(lang) == expected, lang


@functools.cache
def _cached_pyproject() -> dict[str, Any]:
    return tomllib.loads(_source_text(REPO_ROOT / "pyproject.toml"))


def _pyproject() -> dict[str, Any]:
    return copy.deepcopy(_cached_pyproject())


def _clear_architecture_test_caches() -> None:
    _cached_pyproject.cache_clear()


def _hatch_skill_force_includes(target: str) -> dict[str, str]:
    pyproject = _pyproject()
    return {
        source: destination
        for source, destination in pyproject["tool"]["hatch"]["build"]["targets"][
            target
        ]["force-include"].items()
        if source.startswith("skills/")
    }


def _distributable_skill_dirs() -> set[str]:
    return {
        f"skills/{d.name}"
        for d in SKILLS_ROOT.iterdir()
        if d.is_dir()
        and (d / "SKILL.md").is_file()
        and d.name not in PACKAGING_EXCLUDED_SKILLS
    }


def test_pyproject_uses_pep621_metadata_and_hatchling() -> None:
    pyproject = _pyproject()

    assert pyproject["project"] == {
        "name": "orchestune",
        "version": "0.5.0",
        "description": (
            "Multi-agent implementation orchestrator "
            "(DAG construction, dispatch cycles, self-healing)"
        ),
        "authors": [{"name": "Saltmu"}],
        "requires-python": ">=3.12,<4.0",
        "dependencies": [
            "pyyaml>=6.0.3,<7.0.0",
            "rich>=13.7.0,<16.0.0",
            "tomlkit>=0.13.0,<1.0.0",
            "tzdata>=2024.1; sys_platform == 'win32'",
            "tree-sitter>=0.22.0,<1.0.0",
            "tree-sitter-javascript>=0.23.0,<1.0.0",
            "tree-sitter-typescript>=0.23.0,<1.0.0",
            "tree-sitter-rust>=0.23.0,<1.0.0",
            "tree-sitter-go>=0.23.0,<1.0.0",
            "cryptography>=44,<51",
        ],
        "optional-dependencies": {
            "tui": ["textual>=1.0.0,<9.0.0"],
        },
        "scripts": {
            "orchestune": "orchestune.cli:main",
            "orchestune-dispatch": "orchestune.dispatch.dispatcher:main",
            "orchestune-dag": "orchestune.dag.cli:main",
        },
    }
    assert "poetry" not in pyproject.get("tool", {})
    assert pyproject["build-system"] == {
        "requires": ["hatchling>=1.27,<2"],
        "build-backend": "hatchling.build",
    }
    assert set(pyproject["dependency-groups"]["dev"]) == {
        "pytest>=8.2.2,<10.0.0",
        "pytest-cov>=5.0.0,<6.0.0",
        "ruff>=0.4.10,<0.5.0",
        "mypy>=1.10.1,<2.0.0",
        "types-pyyaml>=6.0.12.20240311,<7.0.0",
        "pytest-xdist>=3.8.0,<4.0.0",
        "hypothesis>=6.100.0,<7.0.0",
        "textual>=1.0.0,<9.0.0",
        # #2371: nightly report-only mutation testing for core modules.
        "mutmut>=3.10.0,<4.0.0",
    }


def test_hatch_targets_include_every_distributable_skill() -> None:
    """#408: a skill missing from Hatch's force-include is silently absent
    from the built wheel/sdist, so `setup_skills(with_workflow_skill=True)`
    finds no source to copy under a pipx-style install even though the repo
    checkout has it under `skills/`."""
    expected = _distributable_skill_dirs()
    expected_mappings = {path: path for path in expected}
    targets = _pyproject()["tool"]["hatch"]["build"]["targets"]

    assert _hatch_skill_force_includes("wheel") == expected_mappings
    assert _hatch_skill_force_includes("sdist") == expected_mappings
    assert targets["wheel"]["packages"] == ["orchestune"]
    assert targets["sdist"]["only-include"] == ["orchestune"]


def test_package_root_declares_a_public_api_without_entrypoints() -> None:
    import orchestune

    assert orchestune.__all__ == sorted(orchestune.__all__)
    assert len(orchestune.__all__) == len(set(orchestune.__all__))
    exported_modules = {
        getattr(getattr(orchestune, name), "__module__", "")
        for name in orchestune.__all__
    }
    reexported = {
        module.removeprefix(f"{PACKAGE_NAME}.")
        for module in exported_modules
        if module.startswith(f"{PACKAGE_NAME}.")
    }
    assert reexported & L4_MODULES == set()
    assert _import_graph()[PACKAGE_NAME] & L4_MODULES == set()


def test_architecture_docs_mention_dispatch_cycle_report() -> None:
    """#411: #396のディスパッチサイクルレポート（親Issueへのコメント投稿）
    機能がアーキテクチャ文書（#1316以降はarchitecture/dispatch-cycle.md）に
    反映されていること。
    見出し文字列は実装（`_format_event_log_comment`）のソースから直接抽出し、
    ハードコード複製によるドリフトを防ぐ。"""
    from orchestune.dispatch.postcycle import _format_event_log_comment

    source = inspect.getsource(_format_event_log_comment)
    match = re.search(r'lines = \["(## [^"]+)\\n"\]', source)
    assert match, (
        "_format_event_log_commentのソースからレポート見出し文字列を"
        "抽出できませんでした"
    )
    header = match.group(1)

    for lang in DOC_LANGUAGES:
        # #1316: サイクルレポートの仕様はarchitecture.mdから詳細文書へ移した。
        path = DOCS_ROOT / lang / "architecture" / "dispatch-cycle.md"
        doc_text = _source_text(path)
        assert header in doc_text, f"{lang}のdispatch-cycle.mdに'{header}'がありません"


def test_architecture_docs_document_the_determinism_principle() -> None:
    """#509: クオーター効率（第0章）を達成する手段としての決定論——LLMは判断のみを
    担い、状態遷移は決定論的なPython側が行う——が、ja/en両方のarchitecture.mdに
    設計原則として記載されていること。

    節の存在だけでなく、自動化が収束できなかった場合の終端状態（人間への
    エスカレーション）に言及していることも確認する。ラベル名は`_LABEL_PRIORITY`
    から抽出し、ハードコード複製によるドリフトを防ぐ。
    """
    from orchestune.status_snapshot import _LABEL_PRIORITY, MonitorState

    escalation_label = next(
        label
        for label, state in _LABEL_PRIORITY
        if state is MonitorState.BLOCKED_HUMAN_REVIEW
    )

    for lang in DOC_LANGUAGES:
        section = _determinism_section(lang)
        assert (
            section
        ), f"{lang}のarchitecture.mdに決定論の節（determinismアンカー）がありません"
        body = "\n".join(section)
        assert escalation_label in body, (
            f"{lang}のarchitecture.mdの決定論の節に、終端状態'{escalation_label}'への"
            "言及がありません"
        )


def _module_int_constants_ast(tree: ast.AST) -> dict[str, int]:
    """モジュール直下の`NAME = <int>`を集める（既定値の定数参照の解決用）。"""
    return {
        node.targets[0].id: node.value.value
        for node in getattr(tree, "body", ())
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, int)
    }


def _module_int_constants(source: str) -> dict[str, int]:
    return _module_int_constants_ast(ast.parse(source))


def _bounded_recovery_limits_ast(
    tree: ast.AST, constants: dict[str, int] | None = None
) -> set[str]:
    """有限なリトライ／回収設定だけを`DispatcherConfig`から抽出する。

    `0` と `None` は既定で無効なタイムアウトを表すため対象外にする。対象の
    命名規約を持つ正の整数の設定が追加された場合、下のregistry完全性テストに
    より対応する終端動作なしではCIを通せない。既定値は整数リテラル、または
    `constants`で解決できる定数名（#1189: 再試行既定値は`retry_policy`が所有）。
    """

    def default_value(value: ast.expr | None) -> object:
        if isinstance(value, ast.Constant):
            return value.value
        if isinstance(value, ast.Name):
            return (constants or {}).get(value.id)
        return None

    config = next(
        node
        for node in getattr(tree, "body", ())
        if isinstance(node, ast.ClassDef) and node.name == "DispatcherConfig"
    )
    return {
        node.target.id
        for node in config.body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and _BOUNDED_RECOVERY_LIMIT_NAME.fullmatch(node.target.id)
        and isinstance(default_value(node.value), int)
        and default_value(node.value) > 0  # type: ignore[operator]
    }


def _bounded_recovery_limits(
    config_source: str, constants: dict[str, int] | None = None
) -> set[str]:
    return _bounded_recovery_limits_ast(ast.parse(config_source), constants)


def _source_has_terminal_marker_ast(tree: ast.AST, marker: str) -> bool:
    """AST上で終端動作を表す関数名または文字列リテラルを検出する。"""
    return any(
        (isinstance(node, ast.Name) and node.id == marker)
        or (isinstance(node, ast.Constant) and node.value == marker)
        for node in ast.walk(tree)
    )


def _source_has_terminal_marker(source: str, marker: str) -> bool:
    return _source_has_terminal_marker_ast(ast.parse(source), marker)


def test_bounded_recovery_limit_registry_covers_every_finite_config_setting() -> None:
    """#566: 新たな有限リトライ／回収上限には終端動作を必ず宣言させる。"""
    config_tree = _source_ast(PACKAGE_ROOT / "dispatch" / "config" / "model.py")
    retry_tree = _source_ast(PACKAGE_ROOT / "dispatch" / "retry_policy.py")
    policy_tree = _source_ast(PACKAGE_ROOT / "integrator" / "timeout_policy.py")
    constants = _module_int_constants_ast(retry_tree) | _module_int_constants_ast(
        policy_tree
    )
    assert _bounded_recovery_limits_ast(config_tree, constants) == set(
        BOUNDED_RECOVERY_TERMINALS
    )


def test_bounded_recovery_limit_registry_points_at_terminal_behaviour() -> None:
    """#566: 登録済み上限が収束または人間エスカレーションへ実際に到達する。"""
    for limit, (module, marker) in BOUNDED_RECOVERY_TERMINALS.items():
        tree = _source_ast(PACKAGE_ROOT / module)
        assert _source_has_terminal_marker_ast(
            tree, marker
        ), f"{limit} has no terminal behaviour marker {marker!r} in {module}"


def test_bounded_recovery_limit_detection_rejects_an_unregistered_limit() -> None:
    """設定だけを追加してregistryを更新しない変更をRedにする検出器の例。"""
    source = """
class DispatcherConfig:
    max_recompute_retries: int = 2
    max_missing_retries: int = 1
    task_timeout_seconds: int = 0
"""
    limits = _bounded_recovery_limits(source)
    registry = {"max_recompute_retries"}
    assert limits == {
        "max_recompute_retries",
        "max_missing_retries",
    }
    assert limits - registry == {"max_missing_retries"}


def test_bounded_recovery_limit_detection_resolves_constant_defaults() -> None:
    """#1189: 既定値を定数参照にしても、有限上限の検出から漏れない。"""
    source = """
class DispatcherConfig:
    max_missing_retries: int = DEFAULT_MISSING
    max_unresolved_retries: int = SOMEWHERE_ELSE
    task_timeout_seconds: int = DEFAULT_ZERO
"""
    constants = _module_int_constants("DEFAULT_MISSING = 3\nDEFAULT_ZERO = 0\n")
    assert constants == {"DEFAULT_MISSING": 3, "DEFAULT_ZERO": 0}
    assert _bounded_recovery_limits(source, constants) == {"max_missing_retries"}


def test_bounded_recovery_limit_detection_rejects_a_missing_terminal_marker() -> None:
    """登録だけしても終端処理を消せばRedになる。"""
    assert not _source_has_terminal_marker("def retry(): pass", "forced_serial")


def _collect_dict_assignments(tree: ast.AST) -> dict[str, list[ast.Dict]]:
    dict_assignments: dict[str, list[ast.Dict]] = defaultdict(list)
    for node in ast.walk(tree):
        targets, value = _assigned_names(node)
        if isinstance(value, ast.Dict):
            for target in targets:
                if isinstance(target, ast.Name):
                    dict_assignments[target.id].append(value)
    return dict_assignments


def _is_subprocess_call(node: ast.Call) -> bool:
    if isinstance(node.func, ast.Attribute) and node.func.attr in _SUBPROCESS_CALLS:
        return (
            isinstance(node.func.value, ast.Name) and node.func.value.id == "subprocess"
        )
    if isinstance(node.func, ast.Name):
        return node.func.id in _SUBPROCESS_CALLS
    return False


def _call_text_and_encoding_flags(
    node: ast.Call, dict_assignments: dict[str, list[ast.Dict]]
) -> tuple[bool, bool]:
    keyword_names = {kw.arg for kw in node.keywords if kw.arg is not None}
    has_text = "text" in keyword_names or "universal_newlines" in keyword_names
    has_encoding = "encoding" in keyword_names

    for kw in node.keywords:
        if kw.arg is None and isinstance(kw.value, ast.Name):
            for d in dict_assignments.get(kw.value.id, []):
                d_keys = [
                    k.value
                    for k in d.keys
                    if isinstance(k, ast.Constant) and isinstance(k.value, str)
                ]
                if "text" in d_keys or "universal_newlines" in d_keys:
                    has_text = True
                if "encoding" in d_keys:
                    has_encoding = True

    return has_text, has_encoding


def _unencoded_text_subprocess_calls() -> list[str]:
    """subprocess呼び出しでtext/universal_newlinesが有効なのにencodingが未指定の箇所を返す。

    #531: 非UTF-8ロケール（Windows cp932等）でsubprocess.run(text=True)を
    呼ぶと、encoding未指定時にlocale.getpreferredencoding()が使われ、
    非ASCIIの入出力でデコード/エンコードエラーが発生する。これを防ぐため、
    textモードを有効にする呼び出しは必ず明示的なencoding（"utf-8"等）を
    伴わなければならない。
    """
    violations: list[str] = []
    for module, tree in _package_asts().items():
        short_name = module.removeprefix(f"{PACKAGE_NAME}.")
        dict_assignments = _collect_dict_assignments(tree)

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not _is_subprocess_call(node):
                continue

            has_text, has_encoding = _call_text_and_encoding_flags(
                node, dict_assignments
            )
            if has_text and not has_encoding:
                violations.append(
                    f"{short_name}:{node.lineno}:subprocess call with text=True missing encoding"
                )

    return sorted(violations)


def _unencoded_write_text_calls() -> list[str]:
    """Path.write_text呼び出しでencodingが未指定の箇所を返す。

    #531: write_textのencoding未指定はロケール依存のエンコーディングを使用するため、
    必ずencoding="utf-8"を明示しなければならない。
    """
    violations: list[str] = []
    for module, tree in _package_asts().items():
        short_name = module.removeprefix(f"{PACKAGE_NAME}.")
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Attribute) and node.func.attr == "write_text":
                keyword_names = {kw.arg for kw in node.keywords if kw.arg is not None}
                has_encoding = len(node.args) >= 2 or "encoding" in keyword_names
                if not has_encoding:
                    violations.append(
                        f"{short_name}:{node.lineno}:write_text missing encoding"
                    )
    return sorted(violations)


def test_subprocess_text_mode_requires_explicit_encoding() -> None:
    assert _unencoded_text_subprocess_calls() == []


def test_path_write_text_requires_explicit_encoding() -> None:
    assert _unencoded_write_text_calls() == []


def test_execution_profiles_boundary_documented_in_architecture_docs() -> None:
    """#670: Both architecture documents document Execution Profiles and its resolution API."""
    for lang in DOC_LANGUAGES:
        lines = _architecture_doc(lang)
        doc_text = "\n".join(lines)
        for token in (
            "Execution Profiles",
            "resolve_execution_profile",
            "ExecutionSelection",
        ):
            assert token in doc_text, f"{lang}: {token} reference missing"


KNOWN_PACKAGE_CYCLE_EDGES: dict[tuple[str, str], str] = {
    ("infra", "local"): (
        "#1743: infra.local_agent adapter imports L0 local.contracts/models DTOs"
    ),
    ("local", "infra"): (
        "#1743: local.state and workspace import infra utilities (process_utils, json_state, git_cli)"
    ),
}


def test_package_dependency_cycles_match_allowlist() -> None:
    actual_cycles = _package_cycle_edges(_package_import_graph())
    allowed_cycles = set(KNOWN_PACKAGE_CYCLE_EDGES.keys())

    unexpected = actual_cycles - allowed_cycles
    assert (
        unexpected == set()
    ), f"Unexpected package import cycle edges found: {sorted(unexpected)}"

    stale = allowed_cycles - actual_cycles
    assert (
        stale == set()
    ), f"Stale package import cycle edges in allowlist: {sorted(stale)}"

    for edge, reason in KNOWN_PACKAGE_CYCLE_EDGES.items():
        assert reason.strip(), f"Empty reason for allowed cycle edge: {edge}"


KNOWN_CROSS_PACKAGE_PRIVATE_IMPORTS: dict[tuple[str, str, str], str] = {}


def test_cross_package_private_imports_match_allowlist() -> None:
    """New cross-package private imports fail; resolved ones must leave the list (#1321)."""
    actual = _cross_package_private_imports()
    allowed = set(KNOWN_CROSS_PACKAGE_PRIVATE_IMPORTS)

    unexpected = actual - allowed
    assert (
        unexpected == set()
    ), f"Unexpected cross-package private imports: {sorted(unexpected)}"

    stale = allowed - actual
    assert (
        stale == set()
    ), f"Stale cross-package private import entries: {sorted(stale)}"

    for entry, reason in KNOWN_CROSS_PACKAGE_PRIVATE_IMPORTS.items():
        assert reason.strip(), f"Empty reason for allowed private import: {entry}"


def test_infra_does_not_import_dag() -> None:
    """L1 -> L0 is allowed by the layer check, so guard the dag dependency directly (#1321)."""
    infra_graph = {
        module: dependencies
        for module, dependencies in _import_graph().items()
        if _top_level_package(module) == "infra"
    }
    assert infra_graph, "No infra modules found"
    violations = sorted(
        f"{module} -> {dependency}"
        for module, dependencies in infra_graph.items()
        for dependency in dependencies
        if _top_level_package(dependency) == "dag"
    )
    assert violations == []


def test_architecture_docs_mention_package_cycle_guard() -> None:
    """#1052: Both architecture documents reference the package-cycle allowlist guard."""
    for lang in DOC_LANGUAGES:
        doc_text = "\n".join(_architecture_doc(lang))
        assert (
            "KNOWN_PACKAGE_CYCLE_EDGES" in doc_text
        ), f"{lang}: KNOWN_PACKAGE_CYCLE_EDGES missing in docs/{lang}/architecture.md"


def test_ownership_contracts_have_no_internal_dependencies() -> None:
    assert _import_graph()["ownership_contracts"] == set()


def test_ledger_dependencies_stay_within_boundary() -> None:
    """Ledger may use its own modules and only L0/L1 outside the package."""
    layers = _module_layer()
    ledger_modules = {
        module: dependencies
        for module, dependencies in _import_graph().items()
        if _top_level_package(module) == "ledger"
    }
    assert ledger_modules, "No ledger modules found"
    violations = [
        f"{module} -> {dependency}"
        for module, dependencies in ledger_modules.items()
        for dependency in dependencies
        if _top_level_package(dependency) != "ledger"
        and layers.get(dependency) not in {0, 1}
    ]
    assert not violations, f"Ledger boundary violations: {sorted(violations)}"


def test_ledger_does_not_import_dag() -> None:
    """`ledger` is a foundation of the domain layer; `dag` sits on top of it.

    The footprint helpers `ledger.run_state` needs live in `footprint_paths` (L0),
    so no `ledger` module has a reason to depend on the DAG package (#1320).
    """
    ledger_graph = {
        module: dependencies
        for module, dependencies in _import_graph().items()
        if _top_level_package(module) == "ledger"
    }
    assert ledger_graph, "No ledger modules found"
    violations = sorted(
        f"{module} -> {dependency}"
        for module, dependencies in ledger_graph.items()
        for dependency in dependencies
        if _top_level_package(dependency) == "dag"
    )
    assert violations == []


def test_ledger_run_state_does_not_import_claim() -> None:
    assert not any(
        dependency == "claim" or dependency.startswith("claim.")
        for dependency in _import_graph()["ledger.run_state"]
    )


def test_integrator_does_not_import_dispatch_escalation_or_worktree() -> None:
    forbidden = {"dispatch.escalation", "dispatch.worktree"}
    for module, dependencies in _import_graph().items():
        if module == "integrator" or module.startswith("integrator."):
            assert not dependencies & forbidden, module


def test_integrator_coordinator_uses_shared_routine_target() -> None:
    graph = _import_graph()
    assert "dispatch.targets" not in graph["integrator.coordinator"]
    assert {"targets.cloud_routine", "targets.contracts"} <= graph[
        "integrator.coordinator"
    ]


def test_shared_targets_have_no_workflow_imports() -> None:
    graph = _import_graph()
    for module, dependencies in graph.items():
        if module == "targets" or module.startswith("targets."):
            assert not any(
                dependency == package or dependency.startswith(package + ".")
                for dependency in dependencies
                for package in ("dispatch", "integrator")
            ), (module, dependencies)


def test_review_core_depends_only_on_itself() -> None:
    """Round, snapshot and offline evaluation stay pure: no Forge, workflow or I/O."""
    pure_read_contracts = {
        "read_dependencies.contracts",
        "read_dependencies.validation",
    }
    for module, dependencies in _import_graph().items():
        if module == "review" or module.startswith("review."):
            outside = {
                dependency
                for dependency in dependencies
                if dependency != "review"
                and not dependency.startswith("review.")
                and dependency not in pure_read_contracts
            }
            assert not outside, (module, outside)


KNOWN_DISPATCH_GLOBAL_MUTABLE_CACHES: dict[tuple[str, str], str] = {
    ("dispatch.phase.rebase", "_BRANCH_CHANGED_FILES_CACHE"): (
        "#2273: SHA-keyed immutable git diff LRU cache keyed by (branch, origin_main_sha, branch_sha)"
    ),
    ("dispatch.phase.rebase", "_EXTERNAL_LOCK_NOTICE_CACHE"): (
        "#2273: cross-cycle TTL deduplication cache for external lock notice comments"
    ),
}

_MUTABLE_DICT_CALL_NAMES = frozenset({"dict", "OrderedDict", "defaultdict"})


def _is_mutable_cache_dict_initializer(value: ast.expr | None) -> bool:
    if isinstance(value, ast.Dict | ast.DictComp):
        return True
    if not isinstance(value, ast.Call):
        return False
    if isinstance(value.func, ast.Name):
        return value.func.id in _MUTABLE_DICT_CALL_NAMES
    if isinstance(value.func, ast.Attribute):
        return value.func.attr in _MUTABLE_DICT_CALL_NAMES
    return False


def _dispatch_global_mutable_caches(
    trees: dict[str, ast.Module] | None = None,
) -> set[tuple[str, str]]:
    """Find top-level mutable dict/OrderedDict cache globals under `orchestune/dispatch/`."""
    found: set[tuple[str, str]] = set()
    for module, tree in (trees if trees is not None else _package_asts()).items():
        short_name = module.removeprefix(f"{PACKAGE_NAME}.")
        if short_name != "dispatch" and not short_name.startswith("dispatch."):
            continue
        for node in tree.body:
            value: ast.expr | None
            if isinstance(node, ast.Assign):
                names = [t.id for t in node.targets if isinstance(t, ast.Name)]
                value = node.value
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                names = [node.target.id]
                value = node.value
            else:
                continue
            if not _is_mutable_cache_dict_initializer(value):
                continue
            for name in names:
                if "CACHE" in name.upper():
                    found.add((short_name, name))
    return found


def test_dispatch_global_mutable_caches_match_allowlist() -> None:
    """New module-global mutable cache dicts under dispatch/ must live in CycleCache (#2273)."""
    actual = _dispatch_global_mutable_caches()
    allowed = set(KNOWN_DISPATCH_GLOBAL_MUTABLE_CACHES)

    unexpected = actual - allowed
    assert unexpected == set(), (
        "Unexpected module-global mutable cache dicts in orchestune/dispatch/: "
        f"{sorted(unexpected)}"
    )

    stale = allowed - actual
    assert stale == set(), (
        "Stale entries in KNOWN_DISPATCH_GLOBAL_MUTABLE_CACHES: " f"{sorted(stale)}"
    )

    for entry, reason in KNOWN_DISPATCH_GLOBAL_MUTABLE_CACHES.items():
        assert reason.strip(), f"Empty reason for allowed dispatch cache: {entry}"
