"""L3 workflow that turns a decomposition plan into GitHub Issues."""

from __future__ import annotations

import copy
import dataclasses
import sys
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Literal, cast

import yaml

from orchestune.dag.graph import build_dag
from orchestune.dag.models import (
    ISSUE_SOURCE_ADOPTED,
    DagResult,
    SubTask,
    compile_extra_ignore_patterns,
    extract_dag_ignore_patterns,
    extract_dag_similarity_threshold,
)
from orchestune.dag.parsing import extract_frontmatter_and_body
from orchestune.dag.similarity import DEFAULT_SIMILARITY_THRESHOLD
from orchestune.forge import GitHubForge, IssueForge, RelationshipUnavailableError
from orchestune.infra.repository_config import find_and_load_config_file
from orchestune.issue_parsing import (
    embed_decomposition_plan_in_parent_body,
)
from orchestune.models import IssueRecord
from orchestune.plan_writer import (
    validate_subtask_issue_number_targets,
    write_issue_numbers,
)
from orchestune.provisioning.adoption import (
    extract_adoptable_standalone_footprint,
    validate_adopted_subtask,
)
from orchestune.provisioning.adoption_preview import (
    AdoptionPreviewResult,
    ParentSnapshot,
    build_adoption_preview,
    collect_adoption_snapshots,
    compute_adoption_preview_token,
    verify_adoption_confirm_token,
)
from orchestune.provisioning.body_parsing import validate_reversible_subtask
from orchestune.provisioning.connector_envelope import ObservationEnvelope
from orchestune.provisioning.connector_plan import (
    ConnectorApprovalOptions,
    ConnectorPlanInputs,
    ConnectorPreviewResult,
    build_connector_provision_plan,
)
from orchestune.provisioning.parent import (
    _resolve_parent_issue,
    inspect_candidate_parent,
)
from orchestune.provisioning.plan import (
    GITHUB_ISSUE_BODY_LIMIT,
    PlanMetadata,
    _load_plan,
    parent_only_subtask_ids,
    sync_parent_decomposition_plan,
)
from orchestune.provisioning.plan_manifest import (
    PROJECTED_ISSUE_NUMBER,
    project_plan_manifest,
)
from orchestune.provisioning.rendering import (
    _build_subtask_issue_body,
    _derive_labels,
    _issue_title,
    validate_template_identity_marker,
)
from orchestune.provisioning.retry import ProvisionRetryForge
from orchestune.provisioning.subtasks import (
    _index_sub_issues_by_subtask_id,
    _link_subtask_relationships,
    _provision_subtask,
)
from orchestune.validation import validate_issue_number


@dataclass(frozen=True)
class ProvisionProgress:
    """Observed phase; callbacks must not raise or alter provisioning state."""

    step: Literal["parent", "index", "subtask", "retry-wait", "sync", "stopped"]
    subtask_id: str | None = None
    index: int | None = None
    total: int | None = None
    wait_seconds: float | None = None


ProvisionProgressHook = Callable[[ProvisionProgress], None]


def _notify(hook: ProvisionProgressHook | None, event: ProvisionProgress) -> None:
    if hook is not None:
        hook(event)


@dataclass(frozen=True)
class IssuePreview:
    subtask_id: str
    title: str
    body: str
    labels: tuple[str, ...]
    already_has_issue: bool


@dataclass(frozen=True)
class ProvisionResult:
    parent_issue_number: int | None
    applied: bool
    created: dict[str, int]
    reused: dict[str, int]
    previews: tuple[IssuePreview, ...] = ()
    degraded_subtask_ids: tuple[str, ...] = ()
    plan_synced: bool = True
    # #814: 親計画にだけある登録済みsubtask。空でなければ子Issueを作らずに止まる。
    parent_only_subtask_ids: tuple[str, ...] = ()
    adoption_preview: AdoptionPreviewResult | None = None


@dataclass(frozen=True)
class ProvisionContext:
    """Loop-external context for subtask provisioning and relationship linking."""

    resolved_forge: IssueForge
    template: str
    resolved_repo_root: Path
    plan_path: str | Path
    parent_issue_number: int
    existing_by_subtask_id: dict[str, IssueRecord]
    metadata_search_supported: bool

    @property
    def forge(self) -> IssueForge:
        return self.resolved_forge

    @property
    def repo_root(self) -> Path:
        return self.resolved_repo_root


def _build_provisioning_dag(subtasks: list[SubTask], repo_root: Path) -> DagResult:
    config = find_and_load_config_file(repo_root)
    threshold = extract_dag_similarity_threshold(config)
    return build_dag(
        subtasks,
        ignore_patterns=compile_extra_ignore_patterns(
            extract_dag_ignore_patterns(config)
        ),
        threshold=DEFAULT_SIMILARITY_THRESHOLD if threshold is None else threshold,
    )


def _preview_only(
    subtasks: list[SubTask],
    dag_order: list[str],
    template: str,
    repo_root: Path,
    parent_issue_number: int | None = None,
) -> ProvisionResult:
    by_id = {subtask.id: subtask for subtask in subtasks}
    previews = tuple(
        IssuePreview(
            subtask_id,
            _issue_title(by_id[subtask_id]),
            _build_subtask_issue_body(
                by_id[subtask_id], template, repo_root, parent_issue_number
            ),
            _derive_labels(by_id[subtask_id], dependencies_done=False),
            by_id[subtask_id].issue_number is not None,
        )
        for subtask_id in dag_order
    )
    return ProvisionResult(parent_issue_number, False, {}, {}, previews=previews)


def _provision_and_link_one_subtask(
    context: ProvisionContext,
    subtask: SubTask,
    dependencies_done: dict[str, bool],
    resolved_numbers: dict[str, int],
) -> tuple[int, bool, bool, bool]:
    subtask_id = subtask.id
    number, is_reused, is_done, has_parent_metadata = _provision_subtask(
        context.resolved_forge,
        subtask,
        context.template,
        context.resolved_repo_root,
        context.plan_path,
        context.existing_by_subtask_id,
        dependencies_done,
        context.parent_issue_number,
    )
    link_result = _link_subtask_relationships(
        context.resolved_forge,
        context.parent_issue_number,
        number,
        subtask.depends_on,
        resolved_numbers,
    )
    if (
        not (has_parent_metadata and context.metadata_search_supported)
        and not link_result.parent_linked
    ):
        raise RelationshipUnavailableError(
            f"#{number} ({subtask_id}) has neither a native parent link nor discoverable parent_issue_number body metadata; this forge cannot reliably link it to its parent Issue"
        )
    return (
        number,
        is_reused,
        is_done,
        link_result.degraded,
    )


def _with_progress_diagnostic(
    operation: Callable[[], tuple[int, bool, bool, bool]],
    created: dict[str, int],
    reused: dict[str, int],
    remaining: int,
    plan_path: str | Path,
    on_progress: ProvisionProgressHook | None = None,
) -> tuple[int, bool, bool, bool]:
    try:
        return operation()
    except Exception:  # noqa: BLE001 - boundary: report progress for a failed subtask operation, then preserve the original exception
        _notify(on_progress, ProvisionProgress("stopped"))
        print(
            f"Provision stopped: created={created}, reused={reused}, "
            f"unfinished={remaining}; check Issue numbers in {plan_path} "
            "and rerun the same provision command",
            file=sys.stderr,
        )
        raise


def _provision_subtasks_loop(
    resolved_forge: IssueForge,
    dag: DagResult,
    template: str,
    resolved_repo_root: Path,
    plan_path: str | Path,
    parent_issue_number: int,
    existing_by_subtask_id: dict[str, IssueRecord],
    metadata_search_supported: bool,
    on_progress: ProvisionProgressHook | None = None,
) -> tuple[dict[str, int], dict[str, int], list[str]]:
    resolved_numbers: dict[str, int] = {}
    dependencies_done: dict[str, bool] = {}
    created: dict[str, int] = {}
    reused: dict[str, int] = {}
    degraded: list[str] = []
    total = len(dag.topological_order)

    context = ProvisionContext(
        resolved_forge=resolved_forge,
        template=template,
        resolved_repo_root=resolved_repo_root,
        plan_path=plan_path,
        parent_issue_number=parent_issue_number,
        existing_by_subtask_id=existing_by_subtask_id,
        metadata_search_supported=metadata_search_supported,
    )

    for index, subtask_id in enumerate(dag.topological_order):
        event = ProvisionProgress("subtask", subtask_id, index + 1, total)
        _notify(on_progress, event)
        result = _with_progress_diagnostic(
            partial(
                _provision_and_link_one_subtask,
                context,
                dag.subtasks[subtask_id],
                dependencies_done,
                resolved_numbers,
            ),
            created,
            reused,
            total - index,
            plan_path,
            on_progress,
        )
        _record_subtask(subtask_id, result, created, reused, degraded, plan_path)
        resolved_numbers[subtask_id] = result[0]
        dependencies_done[subtask_id] = result[2]

    return created, reused, degraded


def _record_subtask(
    subtask_id: str,
    result: tuple[int, bool, bool, bool],
    created: dict[str, int],
    reused: dict[str, int],
    degraded: list[str],
    plan_path: str | Path,
) -> None:
    number, is_reused, _, is_degraded = result
    (reused if is_reused else created)[subtask_id] = number
    if is_degraded:
        degraded.append(subtask_id)
    # New Issues were already persisted before linking (#664).
    if is_reused:
        write_issue_numbers(plan_path, {subtask_id: number})


def _prepare_provisioning_context(
    plan_path: str | Path,
    template_path: str | Path,
    repo_root: str | Path | None,
    parent_issue: int | None,
) -> tuple[Path, list[SubTask], PlanMetadata, int | None, DagResult, str]:
    resolved_repo_root = Path(repo_root) if repo_root is not None else Path.cwd()
    subtasks, metadata = _load_plan(plan_path)
    if not metadata.title:
        raise ValueError(
            "decomposition_plan.md に必須の 'title' フィールドがありません"
        )
    for subtask in subtasks:
        if subtask.issue_source == ISSUE_SOURCE_ADOPTED:
            validate_adopted_subtask(subtask)
        else:
            validate_reversible_subtask(subtask)
    validated_parent = (
        validate_issue_number(parent_issue) if parent_issue is not None else None
    )
    dag = _build_provisioning_dag(subtasks, resolved_repo_root)
    template = Path(template_path).read_text(encoding="utf-8")
    validate_template_identity_marker(template, template_path)
    return resolved_repo_root, subtasks, metadata, validated_parent, dag, template


def _preflight_provisioning_fit(
    candidate_number: int | None,
    candidate_body: str,
    raw_frontmatter: dict,
) -> ProvisionResult | None:
    if candidate_number is None and len(candidate_body) > GITHUB_ISSUE_BODY_LIMIT:
        print(
            f"Warning: could not create parent issue: the parent template body is "
            f"{len(candidate_body)} characters, over GitHub's {GITHUB_ISSUE_BODY_LIMIT} character limit",
            file=sys.stderr,
        )
        return ProvisionResult(None, True, {}, {}, plan_synced=False)

    if candidate_number is not None:
        if parent_only := parent_only_subtask_ids(candidate_body, raw_frontmatter):
            return ProvisionResult(
                candidate_number,
                True,
                {},
                {},
                plan_synced=False,
                parent_only_subtask_ids=parent_only,
            )

    projected_plan = copy.deepcopy(raw_frontmatter)
    projected_plan["parent_issue_number"] = (
        candidate_number if candidate_number is not None else PROJECTED_ISSUE_NUMBER
    )
    for subtask in projected_plan.get("subtasks", []):
        if not isinstance(subtask, dict):
            continue
        num = subtask.get("issue_number")
        if num is None:
            subtask["issue_number"] = PROJECTED_ISSUE_NUMBER

    manifest_plan = project_plan_manifest(projected_plan)
    projected_body = embed_decomposition_plan_in_parent_body(
        candidate_body, manifest_plan
    )
    if len(projected_body) > GITHUB_ISSUE_BODY_LIMIT:
        target = f"#{candidate_number}" if candidate_number is not None else "parent"
        print(
            f"Warning: could not sync decomposition plan into {target}'s body: "
            f"the projected manifest body is {len(projected_body)} characters, "
            f"over GitHub's {GITHUB_ISSUE_BODY_LIMIT} character limit",
            file=sys.stderr,
        )
        return ProvisionResult(candidate_number, True, {}, {}, plan_synced=False)

    return None


def _resolve_provision_forge(
    forge: IssueForge | None, on_progress: ProvisionProgressHook | None = None
) -> IssueForge:
    base = forge or GitHubForge()
    interval = 0.2 if isinstance(base, GitHubForge) else 0
    on_wait = (
        (
            lambda seconds: on_progress(
                ProvisionProgress("retry-wait", wait_seconds=seconds)
            )
        )
        if on_progress is not None
        else None
    )
    return cast(
        IssueForge, ProvisionRetryForge(base, min_interval=interval, on_wait=on_wait)
    )


def _preflight_parent_fit(
    forge: IssueForge,
    metadata: PlanMetadata,
    plan_path: str | Path,
    validated_parent: int | None,
) -> ProvisionResult | None:
    raw_frontmatter, _ = extract_frontmatter_and_body(
        Path(plan_path).read_text(encoding="utf-8")
    )
    candidate_number, candidate_body = inspect_candidate_parent(
        forge, metadata, validated_parent
    )
    return _preflight_provisioning_fit(
        candidate_number, candidate_body, raw_frontmatter
    )


def _provision_after_preflight(
    resolved_forge: IssueForge,
    metadata: PlanMetadata,
    plan_path: str | Path,
    validated_parent: int | None,
    dag: DagResult,
    template: str,
    resolved_repo_root: Path,
    on_progress: ProvisionProgressHook | None = None,
) -> ProvisionResult:
    parent_issue_number, _ = _resolve_parent_issue(
        resolved_forge,
        metadata,
        plan_path,
        explicit_parent_issue=validated_parent,
        sync_plan=False,
    )
    _notify(on_progress, ProvisionProgress("index"))
    existing_by_subtask_id, metadata_search_supported = _index_sub_issues_by_subtask_id(
        resolved_forge, parent_issue_number
    )
    created, reused, degraded_subtask_ids = _provision_subtasks_loop(
        resolved_forge,
        dag,
        template,
        resolved_repo_root,
        plan_path,
        parent_issue_number,
        existing_by_subtask_id,
        metadata_search_supported,
        on_progress,
    )
    _notify(on_progress, ProvisionProgress("sync"))
    plan_synced = sync_parent_decomposition_plan(
        resolved_forge, parent_issue_number, plan_path
    )
    return ProvisionResult(
        parent_issue_number,
        True,
        created,
        reused,
        degraded_subtask_ids=tuple(degraded_subtask_ids),
        plan_synced=plan_synced,
    )


def _apply_provisioning(
    forge: IssueForge | None,
    metadata: PlanMetadata,
    plan_path: str | Path,
    validated_parent: int | None,
    dag: DagResult,
    template: str,
    resolved_repo_root: Path,
    on_progress: ProvisionProgressHook | None = None,
) -> ProvisionResult:
    resolved_forge = _resolve_provision_forge(forge, on_progress)
    _notify(on_progress, ProvisionProgress("parent"))
    if preflight_failed := _preflight_parent_fit(
        resolved_forge, metadata, plan_path, validated_parent
    ):
        return preflight_failed
    return _provision_after_preflight(
        resolved_forge,
        metadata,
        plan_path,
        validated_parent,
        dag,
        template,
        resolved_repo_root,
        on_progress,
    )


def _run_adoption_preview(
    forge: IssueForge | None,
    subtasks: list[SubTask],
    metadata: PlanMetadata,
    plan_path: str | Path,
    validated_parent: int | None,
    resolved_repo_root: Path,
    on_progress: ProvisionProgressHook | None,
) -> AdoptionPreviewResult:
    resolved_forge = _resolve_provision_forge(forge, on_progress)
    raw_frontmatter, _ = extract_frontmatter_and_body(
        Path(plan_path).read_text(encoding="utf-8")
    )
    candidate_number, candidate_body = inspect_candidate_parent(
        resolved_forge, metadata, validated_parent
    )
    parent_source = (
        "adopted"
        if validated_parent is not None
        else (metadata.parent_issue_source or "derived")
    )
    preview = build_adoption_preview(
        resolved_forge,
        subtasks,
        candidate_number,
        parent_issue_source=parent_source,
        raw_frontmatter=raw_frontmatter,
        repo_root=resolved_repo_root,
    )
    if candidate_number is None and preview.ok:
        _, snapshots = collect_adoption_snapshots(
            resolved_forge,
            subtasks,
            None,
            parent_issue_source=parent_source,
            repo_root=resolved_repo_root,
        )
        bound_parent = ParentSnapshot(
            None, parent_source, "OPEN", f"[EPIC] {metadata.title}", candidate_body, ()
        )
        token = compute_adoption_preview_token(bound_parent, subtasks, snapshots)
        return dataclasses.replace(preview, parent=bound_parent, token=token)
    return preview


def _validate_adoption_before_apply(
    forge: IssueForge | None,
    subtasks: list[SubTask],
    metadata: PlanMetadata,
    plan_path: str | Path,
    validated_parent: int | None,
    resolved_repo_root: Path,
    confirm_preview: str | None,
    on_progress: ProvisionProgressHook | None,
) -> None:
    preview = _run_adoption_preview(
        forge,
        subtasks,
        metadata,
        plan_path,
        validated_parent,
        resolved_repo_root,
        on_progress,
    )
    if not preview.ok:
        details = "; ".join(p.message for p in preview.problems)
        raise ValueError(f"adoption preview blocked: {details}")
    verify_adoption_confirm_token(preview.token, confirm_preview)


def _validate_init_issue_numbers(
    issue_numbers: Sequence[int], parent_issue: int | None
) -> tuple[list[int], int | None]:
    if not issue_numbers:
        raise ValueError("issue_numbers must not be empty")
    validated: list[int] = []
    seen: set[int] = set()
    for raw in issue_numbers:
        num = validate_issue_number(raw)
        if num in seen:
            raise ValueError(f"duplicate issue number #{num}")
        seen.add(num)
        validated.append(num)
    validated_parent = (
        validate_issue_number(parent_issue) if parent_issue is not None else None
    )
    if validated_parent is not None and validated_parent in seen:
        raise ValueError(
            f"parent_issue #{validated_parent} cannot also be in issue_numbers"
        )
    return validated, validated_parent


def _resolve_init_subtask_ids(
    validated_nums: Sequence[int],
    parsed_fps: Mapping[int, dict[str, Any] | None],
) -> dict[int, str]:
    candidates: dict[int, str | None] = {}
    for num in validated_nums:
        fp = parsed_fps.get(num)
        raw_id = fp.get("subtask_id") if fp is not None else None
        candidates[num] = (
            raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else None
        )
    while True:
        resolved = {num: candidates[num] or f"issue-{num}" for num in validated_nums}
        counts = Counter(resolved.values())
        changed = False
        for num, cid in list(candidates.items()):
            if cid is not None and counts[resolved[num]] > 1:
                candidates[num] = None
                changed = True
        if not changed:
            return resolved


def _build_unambiguous_id_owners(
    validated_nums: Sequence[int],
    parsed_fps: Mapping[int, dict[str, Any] | None],
) -> dict[str, int]:
    owners: dict[str, list[int]] = {}
    for num in validated_nums:
        fp = parsed_fps.get(num)
        raw_id = fp.get("subtask_id") if fp is not None else None
        key = (
            raw_id.strip()
            if isinstance(raw_id, str) and raw_id.strip()
            else f"issue-{num}"
        )
        owners.setdefault(key, []).append(num)
    return {key: nums[0] for key, nums in owners.items() if len(nums) == 1}


def _resolve_init_depends_on(
    raw_deps: object,
    self_id: str,
    id_by_issue_num: Mapping[int, str],
    unambiguous_id_owners: Mapping[str, int],
) -> list[str]:
    if not isinstance(raw_deps, list):
        return []
    resolved: list[str] = []
    seen: set[str] = set()
    for raw in raw_deps:
        if not isinstance(raw, str):
            continue
        token = raw.strip()
        target: str | None = None
        if token.startswith("#") and token[1:].isdigit():
            target = id_by_issue_num.get(int(token[1:]))
        elif token in unambiguous_id_owners:
            target = id_by_issue_num[unambiguous_id_owners[token]]
        if target is not None and target != self_id and target not in seen:
            seen.add(target)
            resolved.append(target)
    return resolved


def _build_init_subtask_entry(
    num: int,
    issue: IssueRecord,
    subtask_id: str,
    fp_data: dict[str, Any] | None,
    id_by_issue_num: Mapping[int, str],
    unambiguous_id_owners: Mapping[str, int],
) -> dict[str, object]:
    entry: dict[str, object] = {
        "id": subtask_id,
        "issue_source": ISSUE_SOURCE_ADOPTED,
        "issue_number": num,
        "description": issue.title,
        "footprint": list(fp_data.get("footprint") or []) if fp_data else [],
        "symbols": list(fp_data.get("symbols") or []) if fp_data else [],
        "depends_on": (
            _resolve_init_depends_on(
                fp_data.get("depends_on"),
                subtask_id,
                id_by_issue_num,
                unambiguous_id_owners,
            )
            if fp_data
            else []
        ),
        "priority": "medium",
        "risk": False,
    }
    if fp_data is not None:
        raw_sc = fp_data.get("shared_contract")
        if isinstance(raw_sc, str) and raw_sc.strip():
            entry["shared_contract"] = raw_sc.strip()
        raw_wsc = fp_data.get("writes_shared_contract")
        if isinstance(raw_wsc, bool):
            entry["writes_shared_contract"] = raw_wsc
        raw_prof = fp_data.get("execution_profile")
        if isinstance(raw_prof, str) and raw_prof.strip():
            entry["execution_profile"] = raw_prof.strip()
    return entry


def init_plan_from_issues(
    forge: IssueForge,
    issue_numbers: Sequence[int],
    plan_path: str | Path,
    *,
    parent_issue: int | None = None,
) -> Path:
    """Generate a read-only draft decomposition plan from existing OPEN Issues."""
    dest = Path(plan_path)
    if dest.exists():
        raise FileExistsError(f"plan file already exists: {dest}")
    validated_nums, validated_parent = _validate_init_issue_numbers(
        issue_numbers, parent_issue
    )
    fetched_issues: dict[int, IssueRecord] = {}
    parsed_fps: dict[int, dict[str, Any] | None] = {}
    for num in validated_nums:
        issue = forge.get_issue(num)
        if issue is None:
            raise ValueError(f"issue #{num} was not found")
        if issue.state.upper() != "OPEN":
            raise ValueError(f"issue #{num} is {issue.state}, expected OPEN")
        fetched_issues[num] = issue
        parsed_fps[num] = extract_adoptable_standalone_footprint(issue.body)
    id_by_issue_num = _resolve_init_subtask_ids(validated_nums, parsed_fps)
    unambiguous_id_owners = _build_unambiguous_id_owners(validated_nums, parsed_fps)
    subtask_entries = [
        _build_init_subtask_entry(
            num,
            fetched_issues[num],
            id_by_issue_num[num],
            parsed_fps[num],
            id_by_issue_num,
            unambiguous_id_owners,
        )
        for num in validated_nums
    ]
    frontmatter = {
        "title": f"Adopted issues ({', '.join(f'#{n}' for n in validated_nums)})",
        "parent_issue_number": validated_parent,
        "parent_issue_source": "adopted" if validated_parent is not None else "derived",
        "subtasks": subtask_entries,
    }
    dumped = yaml.safe_dump(frontmatter, allow_unicode=True, sort_keys=False).rstrip(
        "\n"
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(f"---\n{dumped}\n---\n\n# Decomposition Plan\n", encoding="utf-8")
    return dest


def _preview_provisioning(
    forge: IssueForge | None,
    subtasks: list[SubTask],
    metadata: PlanMetadata,
    plan_path: str | Path,
    validated_parent: int | None,
    dag: DagResult,
    template: str,
    resolved_repo_root: Path,
    on_progress: ProvisionProgressHook | None,
) -> ProvisionResult:
    effective_parent = (
        validated_parent
        if validated_parent is not None
        else metadata.parent_issue_number
    )
    result = _preview_only(
        subtasks, dag.topological_order, template, resolved_repo_root, effective_parent
    )
    if not any(s.issue_source == ISSUE_SOURCE_ADOPTED for s in subtasks):
        return result
    preview = _run_adoption_preview(
        forge,
        subtasks,
        metadata,
        plan_path,
        validated_parent,
        resolved_repo_root,
        on_progress,
    )
    return dataclasses.replace(result, adoption_preview=preview)


def provision_issues(
    plan_path: str | Path,
    forge: IssueForge | None = None,
    apply: bool = True,
    template_path: str | Path = ".github/issue_template.md",
    repo_root: str | Path | None = None,
    parent_issue: int | None = None,
    *,
    confirm_preview: str | None = None,
    on_progress: ProvisionProgressHook | None = None,
) -> ProvisionResult:
    """Provision plan subtasks idempotently, optionally under an adopted EPIC."""
    resolved_repo_root, subtasks, metadata, validated_parent, dag, template = (
        _prepare_provisioning_context(plan_path, template_path, repo_root, parent_issue)
    )
    if not apply:
        return _preview_provisioning(
            forge,
            subtasks,
            metadata,
            plan_path,
            validated_parent,
            dag,
            template,
            resolved_repo_root,
            on_progress,
        )
    if any(s.issue_source == ISSUE_SOURCE_ADOPTED for s in subtasks):
        _validate_adoption_before_apply(
            forge,
            subtasks,
            metadata,
            plan_path,
            validated_parent,
            resolved_repo_root,
            confirm_preview,
            on_progress,
        )
    validate_subtask_issue_number_targets(plan_path, (s.id for s in subtasks))
    return _apply_provisioning(
        forge,
        metadata,
        plan_path,
        validated_parent,
        dag,
        template,
        resolved_repo_root,
        on_progress,
    )


def build_connector_provision_preview(
    plan_path: str | Path,
    *,
    repo: str,
    template_path: str | Path = ".github/issue_template.md",
    repo_root: str | Path | None = None,
    parent_issue: int | None = None,
    observation: ObservationEnvelope | None = None,
    approval: ConnectorApprovalOptions | None = None,
) -> ConnectorPreviewResult:
    """Prepare context and build a pure v2 connector preview or frozen envelope."""
    resolved_repo_root, subtasks, metadata, validated_parent, dag, template = (
        _prepare_provisioning_context(plan_path, template_path, repo_root, parent_issue)
    )
    raw_frontmatter, _ = extract_frontmatter_and_body(
        Path(plan_path).read_text(encoding="utf-8")
    )
    return build_connector_provision_plan(
        repo=repo,
        inputs=ConnectorPlanInputs(
            subtasks=subtasks,
            metadata=metadata,
            dag=dag,
            template=template,
            repo_root=resolved_repo_root,
            validated_parent=validated_parent,
            raw_frontmatter=raw_frontmatter,
        ),
        observation=observation,
        approval=approval,
    )
