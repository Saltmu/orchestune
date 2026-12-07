"""AST guard support for the dispatcher dependency/Context boundary."""

from __future__ import annotations

import ast
import functools
from dataclasses import dataclass
from pathlib import Path

from architecture_source_support import _source_ast

RAW_DEPENDENCY_ATTRIBUTES = frozenset({"depends_on", "native_depends_on"})
REMOVED_CONTEXT_ATTRIBUTES = frozenset(
    {
        "branch_by_issue_number",
        "changes_requested_issue_numbers",
        "ci_passed_pr_issue_numbers",
        "dependency_resolution",
        "done_issue_numbers",
        "issue_number_by_subtask_id",
        "pr_by_branch",
        "prior_parent_merge_completed_issue_numbers",
        "prior_parent_merge_hold_issue_numbers",
        "prior_parent_merge_repair_attempted_issue_numbers",
        "prs",
        "run_state",
        "tasks_by_issue",
    }
)
RAW_TASK_MODULES = frozenset({"orchestune.models", "orchestune.dispatch.scoring"})
RAW_TASK_EXPORT_MODULES = RAW_TASK_MODULES | {"orchestune"}


@dataclass(frozen=True, slots=True)
class BoundaryException:
    module: str
    function: str
    attribute: str
    reason: str

    def __post_init__(self) -> None:
        if not self.reason.strip():
            raise ValueError("boundary exception reason must not be empty")


@dataclass(frozen=True, slots=True)
class BoundaryViolation:
    module: str
    function: str
    attribute: str
    kind: str
    line: int


def _exception(
    module: str, function: str, attribute: str, reason: str
) -> BoundaryException:
    return BoundaryException(module, function, attribute, reason)


_IDENTITY = "Designated raw Task identity/declaration conversion boundary."
_LOW_LEVEL = "Private low-level action context below the CycleContext port."
_PRIVATE_VIEW = "Private typed adapter/snapshot, not the public CycleContext."
_COMPAT = "Explicit legacy raw-Task compatibility boundary."

PRODUCTION_EXCEPTIONS = frozenset(
    {
        _exception("orchestune.task_metadata", "<module>", "Task", _COMPAT),
        _exception("orchestune.dependencies.resolution", "<module>", "Task", _IDENTITY),
        _exception(
            "orchestune.dispatch.cycle.context_state", "<module>", "Task", _IDENTITY
        ),
        _exception(
            "orchestune.dispatch.cycle.task_view", "<module>", "Task", _IDENTITY
        ),
        _exception(
            "orchestune.dispatch.recovery.service", "<module>", "Task", _LOW_LEVEL
        ),
        _exception("orchestune.dispatch.rules", "<module>", "Task", _IDENTITY),
        _exception("orchestune.dispatch.scoring", "<module>", "Task", _COMPAT),
        _exception("orchestune.dispatch.status_repair", "<module>", "Task", _LOW_LEVEL),
        _exception(
            "orchestune.dispatch.status_repair_dependencies",
            "<module>",
            "Task",
            _LOW_LEVEL,
        ),
        _exception(
            "orchestune.dispatch.critical_path",
            "_successor_map_from_subtasks",
            "depends_on",
            "SubTask contains the derived semantic DAG edge.",
        ),
        _exception(
            "orchestune.dispatch.cycle.task_view",
            "_owned_task",
            "depends_on",
            _IDENTITY,
        ),
        _exception(
            "orchestune.dispatch.cycle.task_view",
            "_owned_task",
            "native_depends_on",
            _IDENTITY,
        ),
        *{
            _exception(
                "orchestune.dependencies.resolution",
                function,
                attribute,
                _IDENTITY,
            )
            for function, attribute in {
                ("_resolve_native", "native_depends_on"),
                ("_own_native_subtask_ids", "native_depends_on"),
                ("_resolve_body", "depends_on"),
                ("from_task", "depends_on"),
                ("from_task", "native_depends_on"),
            }
        },
        _exception(
            "orchestune.dispatch.cycle.consistency_adapters",
            "execute",
            "tasks_by_issue",
            _PRIVATE_VIEW,
        ),
        _exception(
            "orchestune.dispatch.cycle.consistency_adapters",
            "_promotion_events",
            "tasks_by_issue",
            _PRIVATE_VIEW,
        ),
        _exception(
            "orchestune.dispatch.cycle.actions",
            "_run_active_worktree_rules",
            "run_state",
            _LOW_LEVEL,
        ),
        *{
            _exception(
                "orchestune.dispatch.phase.gc", function, attribute, _PRIVATE_VIEW
            )
            for function, attribute in {
                ("observe", "run_state"),
                ("observe", "tasks_by_issue"),
                ("derive", "tasks_by_issue"),
            }
        },
        *{
            _exception(
                "orchestune.dispatch.recovery.service",
                function,
                "tasks_by_issue",
                _PRIVATE_VIEW,
            )
            for function in {
                "tasks_by_issue",
                "observe",
                "derive",
                "execute_recovery_requeue_command",
            }
        },
        _exception(
            "orchestune.dispatch.escalation",
            "_rule_changes_requested",
            "run_state",
            _LOW_LEVEL,
        ),
        _exception(
            "orchestune.dispatch.launch.service",
            "_launch_selected_tasks",
            "run_state",
            _LOW_LEVEL,
        ),
        *{
            _exception("orchestune.dispatch.rebase", function, attribute, _LOW_LEVEL)
            for function, attribute in {
                ("_prepare_wip_backup_for_rebase", "run_state"),
                ("_handle_rebase_failure", "run_state"),
                ("_apply_auto_rebase", "run_state"),
                ("_rule_auto_rebase", "run_state"),
            }
        },
        *{
            _exception(
                "orchestune.dispatch.gc.completion", function, "run_state", _LOW_LEVEL
            )
            for function in {"_handle_special_retry"}
        },
        *{
            _exception(
                "orchestune.dispatch.gc.rule_chain", function, attribute, _LOW_LEVEL
            )
            for function, attribute in {
                ("_rule_not_needed", "run_state"),
                ("_persist_run_state_best_effort", "run_state"),
                ("_persist_run_state_best_effort", "prs"),
                ("_update_hold_record", "run_state"),
                ("_persist_and_confirm_completion", "run_state"),
                ("_persist_and_confirm_completion", "prs"),
                ("_release_entry", "run_state"),
                ("_release_entry", "prs"),
                ("_record_completed_worktree", "run_state"),
                ("_reserve_reclaim", "run_state"),
                ("_reserve_reclaim", "prs"),
                ("_abandoned_worktree_outcome", "run_state"),
                ("_handle_completed_event_outcome", "run_state"),
                ("_rule_completed", "run_state"),
                ("_rule_completed", "prs"),
                ("_resolve_cloud_completion", "prs"),
                ("_resolve_cloud_completion", "run_state"),
                # #1270: classifies a dead claude-cli run before the shared path.
                ("_resolve_local_completion", "run_state"),
                ("_resolve_local_completion", "prs"),
            }
        },
    }
)


class _BoundaryVisitor(ast.NodeVisitor):
    def __init__(self, module: str, *, is_package: bool) -> None:
        self.module = module
        self.is_package = is_package
        self.functions = ["<module>"]
        self.raw_task_export_aliases: set[str] = set()
        self.violations: list[BoundaryViolation] = []

    def _record(self, attribute: str, kind: str, line: int) -> None:
        self.violations.append(
            BoundaryViolation(self.module, self.functions[-1], attribute, kind, line)
        )

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.functions.append(node.name)
        self.generic_visit(node)
        self.functions.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.functions.append(node.name)
        self.generic_visit(node)
        self.functions.pop()

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if (
            node.attr == "Task"
            and _attribute_root_name(node.value) in self.raw_task_export_aliases
        ):
            self._record("Task", "raw-task-import", node.lineno)
        elif node.attr in RAW_DEPENDENCY_ATTRIBUTES:
            self._record(node.attr, "raw-attribute", node.lineno)
        elif node.attr in REMOVED_CONTEXT_ATTRIBUTES:
            self._record(node.attr, "removed-context-attribute", node.lineno)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        attribute = _literal_getattr_attribute(node)
        if (
            attribute == "Task"
            and _attribute_root_name(node.args[0]) in self.raw_task_export_aliases
        ):
            self._record("Task", "raw-task-import", node.lineno)
        elif attribute is not None:
            if attribute in RAW_DEPENDENCY_ATTRIBUTES | REMOVED_CONTEXT_ATTRIBUTES:
                self._record(attribute, "literal-getattr", node.lineno)
        self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        self.raw_task_export_aliases.update(
            alias.asname or "orchestune"
            for alias in node.names
            if alias.name == "orchestune"
        )
        if any(alias.name in RAW_TASK_MODULES for alias in node.names):
            self._record("Task", "raw-task-import", node.lineno)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        source_module = _resolved_import_from(
            self.module, node, is_package=self.is_package
        )
        imports_task = source_module in RAW_TASK_EXPORT_MODULES and any(
            alias.name in {"Task", "*"} for alias in node.names
        )
        imports_raw_module = any(
            f"{source_module}.{alias.name}" in RAW_TASK_MODULES for alias in node.names
        )
        if imports_task or imports_raw_module:
            self._record("Task", "raw-task-import", node.lineno)


def _attribute_root_name(node: ast.expr) -> str | None:
    while isinstance(node, ast.Attribute):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


def _literal_getattr_attribute(node: ast.Call) -> str | None:
    if not (
        isinstance(node.func, ast.Name)
        and node.func.id == "getattr"
        and len(node.args) >= 2
    ):
        return None
    literal = node.args[1]
    if not isinstance(literal, ast.Constant) or not isinstance(literal.value, str):
        return None
    return literal.value


def _resolved_import_from(
    current_module: str, node: ast.ImportFrom, *, is_package: bool
) -> str:
    if node.level == 0:
        return node.module or ""
    module_parts = current_module.split(".")
    package = module_parts if is_package else module_parts[:-1]
    parent_hops = node.level - 1
    if parent_hops > len(package):
        return ""
    base = package[: len(package) - parent_hops] if parent_hops else package
    if node.module:
        base.extend(node.module.split("."))
    return ".".join(base)


def _boundary_violations_ast(
    tree: ast.AST,
    *,
    module: str,
    exceptions: frozenset[BoundaryException] = frozenset(),
    is_package: bool = False,
) -> tuple[BoundaryViolation, ...]:
    visitor = _BoundaryVisitor(module, is_package=is_package)
    visitor.visit(tree)
    allowed = {(item.module, item.function, item.attribute) for item in exceptions}
    return tuple(
        item
        for item in visitor.violations
        if item.kind == "literal-getattr"
        or (item.module, item.function, item.attribute) not in allowed
    )


def boundary_violations(
    source: str,
    *,
    module: str,
    exceptions: frozenset[BoundaryException] = frozenset(),
    is_package: bool = False,
) -> tuple[BoundaryViolation, ...]:
    return _boundary_violations_ast(
        ast.parse(source),
        module=module,
        exceptions=exceptions,
        is_package=is_package,
    )


def typing_escape_names(source: str) -> frozenset[str]:
    tree = ast.parse(source)
    typing_aliases = {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
        if alias.name == "typing"
    }
    direct = {
        escape
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "typing"
        for alias in node.names
        for escape in ({"Any", "cast"} if alias.name == "*" else {alias.name})
        if escape in {"Any", "cast"}
    }
    qualified = {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id in typing_aliases
        and node.attr in {"Any", "cast"}
    }
    return frozenset(direct | qualified)


def _module_name(package_root: Path, path: Path) -> str:
    parts = list(path.relative_to(package_root.parent).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


@functools.cache
def _cached_production_observations(
    resolved_repo_root: Path,
) -> tuple[BoundaryViolation, ...]:
    package_root = resolved_repo_root / "orchestune"
    paths = [package_root / "task_metadata.py"]
    paths.extend(sorted((package_root / "dependencies").rglob("*.py")))
    paths.extend(sorted((package_root / "dispatch").rglob("*.py")))
    observations = [
        violation
        for path in paths
        for violation in _boundary_violations_ast(
            _source_ast(path),
            module=_module_name(package_root, path),
            is_package=path.name == "__init__.py",
        )
    ]
    return tuple(
        sorted(observations, key=lambda item: (item.module, item.line, item.kind))
    )


def _production_observations(repo_root: Path) -> tuple[BoundaryViolation, ...]:
    return _cached_production_observations(Path(repo_root).resolve())


def _clear_dependency_boundary_observations() -> None:
    _cached_production_observations.cache_clear()


def production_boundary_violations(repo_root: Path) -> tuple[BoundaryViolation, ...]:
    allowed = {
        (item.module, item.function, item.attribute) for item in PRODUCTION_EXCEPTIONS
    }
    return tuple(
        item
        for item in _production_observations(repo_root)
        if item.kind == "literal-getattr"
        or (item.module, item.function, item.attribute) not in allowed
    )


def unused_production_boundary_exceptions(
    repo_root: Path,
) -> tuple[BoundaryException, ...]:
    observed = {
        (item.module, item.function, item.attribute)
        for item in _production_observations(repo_root)
    }
    return tuple(
        sorted(
            (
                item
                for item in PRODUCTION_EXCEPTIONS
                if (item.module, item.function, item.attribute) not in observed
            ),
            key=lambda item: (item.module, item.function, item.attribute),
        )
    )
