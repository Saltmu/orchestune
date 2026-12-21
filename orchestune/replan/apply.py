"""L3 workflow for atomically ordered decomposition-generation replacement."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast

from orchestune import STATUS_LABEL_PREFIX, StatusLabel
from orchestune.claim.lease_contracts import (
    LEASE_BLOB_FILENAME,
    LEASE_REF_PREFIX,
    RemoteLeaseRecord,
    parse_issue_number_from_lease_ref,
)
from orchestune.claim.local_identity import registered_claim_path
from orchestune.claim.workspace import (
    ClaimWorkspace,
    repository_identities_equal,
    resolve_claim_workspace,
)
from orchestune.dag.parsing import extract_frontmatter_and_body
from orchestune.forge import GitHubForge, RelationshipUnavailableError
from orchestune.infra.git_cli import (
    RemoteRefReadError,
    find_missing_local_commits,
    get_clean_git_env,
    list_remote_refs,
    read_commit_blob,
    run_git,
)
from orchestune.issue_parsing import (
    decomposition_plan_from_parent_body,
    embed_decomposition_plan_in_parent_body,
)
from orchestune.ledger.run_state import ActiveWorktree, load_run_state_readonly
from orchestune.plan_writer import (
    validate_subtask_issue_number_targets,
    write_issue_numbers,
)
from orchestune.pr_link_notice import extract_issue_numbers_from_pr
from orchestune.provisioning.body_parsing import validate_reversible_subtask
from orchestune.provisioning.plan import GITHUB_ISSUE_BODY_LIMIT
from orchestune.provisioning.plan_manifest import (
    PROJECTED_ISSUE_NUMBER,
    project_plan_manifest,
)
from orchestune.provisioning.rendering import validate_template_identity_marker
from orchestune.replan.audit import (
    REPLAN_RECOVERY_MARKER,
    ReplanRecoveryRecord,
    build_replan_recovery_record,
    comments_contain_marker,
    find_existing_replan_audit,
    parse_replan_recovery_block,
    render_replan_audit,
    render_replan_recovery_block,
    retirement_marker,
    verify_replan_recovery,
)
from orchestune.replan.impact_models import (
    ClaimObservation,
    ImpactClassification,
    ImpactReport,
    PrObservation,
)
from orchestune.replan.models import ReplacementResult, ReplanPlan, RetirementCandidate
from orchestune.replan.operations import (
    ReplanOperationForge,
    create_replan_generation,
    link_replan_generation,
    retire_replan_generation,
)
from orchestune.replan.plan import load_replan_plan
from orchestune.replan.preview import (
    PreviewDecision,
    ReplanPreview,
    build_replan_preview,
    compute_preview_token,
)
from orchestune.replan.snapshot import (
    ClaimReader,
    ReplanSnapshot,
    ReplanSnapshotForge,
    _stable_fingerprint,
    collect_replan_snapshot,
    list_replan_prs,
)
from orchestune.validation import validate_issue_number
from orchestune.worktree_ops.claim_marker import claim_marker_path, read_claim_marker

_PLAN_BLOCK_RE = re.compile(
    r"<!--\s*orchestune:decomposition-plan\s*-->\s*```yaml\s.*?```",
    re.DOTALL,
)
_RECOVERY_SPAN_RE = re.compile(
    r"<!--\s*orchestune:replan-recovery\s*-->\s*```json\s*.*?\n```[ \t]*\n*",
    re.DOTALL,
)
_ACCEPTANCE_HEADING_RE = re.compile(
    r"^(#{1,6})\s*(?:受入条件|受け入れ基準|Acceptance Criteria)\b.*$",
    re.IGNORECASE,
)
_HEADING_RE = re.compile(r"^(#{1,6})\s+")
_RELATIONSHIP_ERRORS = (
    RelationshipUnavailableError,
    AttributeError,
    NotImplementedError,
)


class ReplanApplyForge(ReplanOperationForge, ReplanSnapshotForge, Protocol):
    def update_issue_body(self, issue_number: int | str, body: str) -> None: ...


class ReplanMidFlightDriftError(RuntimeError):
    """Raised when external GitHub or claim state changes mid-apply."""


@dataclass(frozen=True)
class ObservedReplan:
    """Shared read-only observation bundle used by both CLI preview and apply."""

    plan: ReplanPlan
    parent: int
    snapshot: ReplanSnapshot
    preview: ReplanPreview
    before_parent_body: str | None = None
    template_text: str | None = None
    claim_reader: ClaimReader | None = None
    switched_recovery: ReplanRecoveryRecord | None = None


@contextmanager
def _readonly_git_env() -> Iterator[None]:
    prev = os.environ.get("GIT_OPTIONAL_LOCKS")
    os.environ["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        yield
    finally:
        if prev is None:
            os.environ.pop("GIT_OPTIONAL_LOCKS", None)
        else:
            os.environ["GIT_OPTIONAL_LOCKS"] = prev


def _extract_requirements(body: str) -> tuple[tuple[str, ...], bool]:
    stripped = _PLAN_BLOCK_RE.sub("", body.replace("\r\n", "\n").replace("\r", "\n"))
    stripped = _RECOVERY_SPAN_RE.sub("", stripped)
    lines = stripped.splitlines()
    for idx, line in enumerate(lines):
        match = _ACCEPTANCE_HEADING_RE.match(line.strip())
        if match is None:
            continue
        level = len(match.group(1))
        collected: list[str] = []
        for following in lines[idx + 1 :]:
            h_match = _HEADING_RE.match(following.strip())
            if h_match is not None and len(h_match.group(1)) <= level:
                break
            if following.strip():
                collected.append(following.strip())
        return tuple(collected), True
    return (), False


def _verify_local_claim_owner(active: ActiveWorktree, state_path: Path) -> str:
    num = active.core.issue_number
    if not active.claim.claim_id or not active.claim.owner_kind:
        raise ValueError(f"active claim for #{num} has unknown owner")
    target = registered_claim_path(active, state_path)
    if active.core.worktree_path and claim_marker_path(target).is_symlink():
        raise ValueError(f"claim marker for #{num} is a symlink")
    marker = read_claim_marker(target) if active.core.worktree_path else None
    if marker is not None:
        if (
            marker.get("claim_id") != active.claim.claim_id
            or marker.get("branch") != active.core.branch
        ):
            raise ValueError(f"claim marker for #{num} mismatches active generation")
    elif active.claim.owner_kind == "interactive" or not (
        active.launch.pid or active.launch.external_id
    ):
        raise ValueError(f"active claim for #{num} is missing a verified claim marker")
    suffix = (
        active.launch.external_id
        or (f"pid:{active.launch.pid}" if active.launch.pid is not None else None)
        or active.claim.claim_id
    )
    return f"{active.claim.owner_kind}:{suffix}"


def _read_local_run_state_claims(
    workspace: ClaimWorkspace, target_set: set[int]
) -> list[ClaimObservation]:
    if not workspace.run_state_path.exists():
        return []
    run_state = load_run_state_readonly(workspace.run_state_path)
    found: list[ClaimObservation] = []
    for key, active in sorted(run_state.active_worktrees.items()):
        num = active.core.issue_number
        if key != str(num):
            raise ValueError(f"run_state key {key!r} mismatches Issue #{num}")
        if num not in target_set:
            continue
        if not active.claim.repository_id or not repository_identities_equal(
            workspace.repository_identity, active.claim.repository_id
        ):
            raise ValueError(f"active claim for #{num} has unverified repository owner")
        found.append(
            ClaimObservation(
                issue_number=num,
                source="run_state",
                claim_id=active.claim.claim_id,
                owner_id=_verify_local_claim_owner(active, workspace.run_state_path),
                stage=active.claim.claim_stage or "active",
                lease_generation=None,
            )
        )
    return found


def _remote_lease_observation(
    repo_root: Path,
    issue_num: int,
    sha: str,
    missing_shas: set[str] | frozenset[str],
    remote: str,
) -> ClaimObservation:
    if sha not in missing_shas:
        rec = RemoteLeaseRecord.from_json_text(
            read_commit_blob(repo_root, sha, LEASE_BLOB_FILENAME)
        )
        if rec.issue_number != issue_num:
            raise ValueError(
                f"remote lease ref for #{issue_num} contains record for #{rec.issue_number}"
            )
        claim_id, owner_id = rec.claim_id, f"{rec.owner_kind}:{rec.worker_id}"
    else:
        claim_id, owner_id = f"remote-ref:{sha}", f"remote_lease:{remote}"
    return ClaimObservation(
        issue_number=issue_num,
        source="remote_lease",
        claim_id=claim_id,
        owner_id=owner_id,
        stage=f"leased:{sha}",
        lease_generation=int(sha[:15], 16),
    )


def _read_remote_lease_claims(
    repo_root: Path, target_set: set[int], *, remote: str
) -> list[ClaimObservation]:
    remotes = run_git(
        ["remote"], cwd=repo_root, check=False, env=get_clean_git_env({"LC_ALL": "C"})
    )
    if remotes.returncode != 0:
        raise RemoteRefReadError(
            remotes.stderr.strip() or "failed to inspect git remotes"
        )
    if remote not in remotes.stdout.splitlines():
        return []
    refs = list_remote_refs(repo_root, LEASE_REF_PREFIX, remote=remote)
    targets: list[tuple[int, str]] = []
    for ref, sha in sorted(refs.items()):
        parsed = parse_issue_number_from_lease_ref(ref)
        if parsed is None:
            raise ValueError(f"unparseable remote lease ref: {ref}")
        if parsed in target_set:
            targets.append((parsed, sha))
    if not targets:
        return []
    missing = find_missing_local_commits(repo_root, [sha for _, sha in targets])
    return [
        _remote_lease_observation(repo_root, num, sha, missing, remote)
        for num, sha in targets
    ]


class RepoClaimReader:
    """Read-only claim and remote-lease observer with zero fetch or marker writes."""

    def __init__(self, repo_root: str | Path, *, remote: str = "origin") -> None:
        self._repo_root, self._remote = Path(repo_root), remote

    def read_claims(
        self, issue_numbers: tuple[int, ...]
    ) -> tuple[ClaimObservation, ...]:
        target_set = {int(n) for n in issue_numbers}
        with _readonly_git_env():
            workspace = resolve_claim_workspace(self._repo_root)
            local = _read_local_run_state_claims(workspace, target_set)
            remote = _read_remote_lease_claims(
                workspace.repository_root, target_set, remote=self._remote
            )
        return (*local, *remote)


def build_repo_claim_reader(
    repo_root: str | Path | None = None, *, remote: str = "origin"
) -> ClaimReader:
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    return RepoClaimReader(root, remote=remote)


def _parent_number(plan_parent: int | None, explicit_parent: int | None) -> int:
    if plan_parent is None and explicit_parent is None:
        raise ValueError("replan requires a parent Issue number")
    if (
        plan_parent is not None
        and explicit_parent is not None
        and plan_parent != explicit_parent
    ):
        raise ValueError("plan and explicit parent Issue numbers do not match")
    return validate_issue_number(
        explicit_parent if explicit_parent is not None else plan_parent  # type: ignore[arg-type]
    )


def _read_strict_text(path: str | Path, *, label: str) -> str:
    if not str(path).strip():
        raise ValueError(f"{label} path must not be empty")
    target = Path(path)
    if target.is_dir():
        raise IsADirectoryError(f"{label} path is a directory: {target}")
    return target.read_text(encoding="utf-8")


def _resolve_template_text(template_path: str | Path, repo_root: Path) -> str:
    target = Path(template_path)
    if (
        not target.is_absolute()
        and not target.exists()
        and (repo_root / target).exists()
    ):
        target = repo_root / target
    text = _read_strict_text(target, label="template")
    validate_template_identity_marker(text, template_path)
    return text


def _decision_maps(preview: ReplanPreview) -> dict[str, int | None]:
    generations = {generation.subtask_id for generation in preview.generations}
    mapped: dict[str, int | None] = {}
    seen_numbers: set[int] = set()
    for decision in preview.decisions:
        if decision.subject not in generations or decision.action not in {
            "create",
            "reuse",
            "preserve",
        }:
            continue
        if decision.subject in mapped:
            raise ValueError(f"duplicate replan decision for {decision.subject!r}")
        if decision.action in {"reuse", "preserve"} and decision.issue_number is None:
            raise ValueError(
                f"{decision.action} decision for {decision.subject!r} lacks Issue number"
            )
        if decision.issue_number is not None:
            if decision.issue_number in seen_numbers:
                raise ValueError(f"duplicate target Issue #{decision.issue_number}")
            seen_numbers.add(decision.issue_number)
        mapped[decision.subject] = decision.issue_number
    return mapped


def _preserved_subtask_ids(preview: ReplanPreview) -> set[str]:
    generations = {generation.subtask_id for generation in preview.generations}
    return {
        d.subject
        for d in preview.decisions
        if d.subject in generations and d.action == "preserve"
    }


def _projected_plan_data(
    plan_path: str | Path, resolved: Mapping[str, int | None]
) -> dict[str, Any]:
    projected, _ = extract_frontmatter_and_body(
        Path(plan_path).read_text(encoding="utf-8")
    )
    seen_ids: set[str] = set()
    for subtask in projected.get("subtasks") or ():
        if not isinstance(subtask, dict):
            continue
        subtask_id = str(subtask.get("id")).strip()
        if not subtask_id or subtask_id in seen_ids:
            raise ValueError(f"invalid or duplicate subtask id {subtask_id!r}")
        seen_ids.add(subtask_id)
        if subtask_id not in resolved:
            raise ValueError(f"missing replan decision for subtask {subtask_id!r}")
        number = resolved[subtask_id]
        subtask["issue_number"] = PROJECTED_ISSUE_NUMBER if number is None else number
    return projected


def _compose_parent_body(
    parent_body: str,
    manifest_data: dict[str, Any],
    recovery_record: ReplanRecoveryRecord | None,
) -> str:
    if REPLAN_RECOVERY_MARKER in parent_body:
        parse_replan_recovery_block(parent_body)
        parent_body = _RECOVERY_SPAN_RE.sub("", parent_body, count=1)
    embedded = embed_decomposition_plan_in_parent_body(parent_body, manifest_data)
    if recovery_record is None:
        return embedded
    return f"{render_replan_recovery_block(recovery_record)}\n\n{embedded}"


def _switched_manifest_map(
    plan_path: str | Path, plan: ReplanPlan, snapshot: ReplanSnapshot
) -> dict[str, int] | None:
    current_plan = decomposition_plan_from_parent_body(snapshot.parent_issue.body)
    current_map = {c.subtask_id: c.issue_number for c in snapshot.retirement_candidates}
    plan_ids = {s.id for s in plan.subtasks}
    if (
        current_plan is None
        or set(current_map) != plan_ids
        or len(current_map) != len(plan.subtasks)
    ):
        return None
    try:
        expected = project_plan_manifest(_projected_plan_data(plan_path, current_map))
    except (OSError, ValueError):
        return None
    return current_map if current_plan == expected else None


def _verified_switched_recovery(
    plan_path: str | Path,
    plan: ReplanPlan,
    snapshot: ReplanSnapshot,
    preview: ReplanPreview,
    before_parent_body: str,
) -> ReplanRecoveryRecord | None:
    current_map = _switched_manifest_map(plan_path, plan, snapshot)
    before_plan = decomposition_plan_from_parent_body(before_parent_body)
    if current_map is None or before_plan is None:
        return None
    try:
        record = parse_replan_recovery_block(snapshot.parent_issue.body)
    except ValueError:
        return None
    if record is None or not _recovery_report_safe(record.impact_report):
        return None
    preserved = {
        i.new_id
        for i in record.impact_report.items
        if i.classification is ImpactClassification.KEEP and i.new_id is not None
    }
    try:
        verify_replan_recovery(
            record,
            expected_old_plan_fingerprint=_stable_fingerprint(before_plan),
            expected_new_plan_revision=preview.plan_revision,
            current_manifest=current_map,
            preserved_subtask_ids=preserved,
            child_issues=snapshot.child_issues,
        )
    except ValueError:
        return None
    if _extract_requirements(snapshot.parent_issue.body) != (
        record.impact_report.parent_requirement_diff.after,
        True,
    ):
        return None
    allowed = {"before_parent_manifest_mismatch"} | {
        f"missing_old_issue:{i.old_issue_number}"
        for i in record.impact_report.items
        if i.old_issue_number is not None
        and i.classification is not ImpactClassification.KEEP
    }
    return None if (set(snapshot.conflicts) - allowed) else record


def _verified_retirement_noops(
    snapshot: ReplanSnapshot,
    record: ReplanRecoveryRecord,
    resolved_numbers: set[int],
) -> tuple[PreviewDecision, ...]:
    # Restore verified retirement no-ops so unrecovered_impact_issues()
    # reconciles stored needs_review items the same way in CLI and
    # service paths after the parent switch.
    old_by_number = {
        issue.number: issue for issue in (*snapshot.old_issues, *snapshot.child_issues)
    }
    decisions: list[PreviewDecision] = []
    seen: set[int] = set()
    for item in record.impact_report.items:
        number = item.old_issue_number
        if number is None or number in resolved_numbers or number in seen:
            continue
        issue = old_by_number.get(number)
        if issue is None or issue.state.upper() == "OPEN":
            continue
        labels = {
            label for label in issue.labels if label.startswith(STATUS_LABEL_PREFIX)
        }
        if labels != {StatusLabel.NOT_NEEDED}:
            continue
        seen.add(number)
        decisions.append(
            PreviewDecision(
                "no-op",
                item.old_id or item.new_id or "unknown",
                "old Issue is already retired by this replacement",
                number,
            )
        )
    return tuple(decisions)


def _build_recovered_preview(
    snapshot: ReplanSnapshot,
    base_preview: ReplanPreview,
    record: ReplanRecoveryRecord,
) -> ReplanPreview:
    preserved = {
        i.new_id
        for i in record.impact_report.items
        if i.classification is ImpactClassification.KEEP and i.new_id is not None
    }
    resolved_numbers = {num for _, num in record.resolved_issue_numbers}
    decisions = tuple(
        PreviewDecision(
            "preserve" if sid in preserved else "reuse",
            sid,
            "already active in switched parent plan",
            num,
        )
        for sid, num in record.resolved_issue_numbers
    ) + _verified_retirement_noops(snapshot, record, resolved_numbers)
    token = compute_preview_token(
        base_preview.plan_revision,
        snapshot,
        impact_report=record.impact_report,
        decisions=decisions,
    )
    return ReplanPreview(
        base_preview.plan_revision,
        base_preview.generations,
        decisions,
        token,
        impact_report=record.impact_report,
    )


def observe_replan(
    forge: ReplanSnapshotForge,
    plan_path: str | Path,
    *,
    parent_issue_number: int | None = None,
    template_path: str | Path = ".github/issue_template.md",
    repo_root: str | Path | None = None,
    before_parent_path: str | Path | None = None,
    claim_reader: ClaimReader | None = None,
) -> ObservedReplan:
    """Collect read-only preview inputs identically for CLI preview and apply."""

    plan = load_replan_plan(plan_path)
    parent = _parent_number(plan.parent_issue_number, parent_issue_number)
    if before_parent_path is None:
        snapshot = collect_replan_snapshot(forge, parent)
        return ObservedReplan(
            plan, parent, snapshot, build_replan_preview(plan, snapshot)
        )
    before_body = _read_strict_text(before_parent_path, label="--before-parent")
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    template_text = _resolve_template_text(template_path, root)
    reader = claim_reader if claim_reader is not None else build_repo_claim_reader(root)
    snapshot = collect_replan_snapshot(
        forge,
        parent,
        before_parent_body=before_body,
        claim_reader=reader,
        subtask_template=template_text,
    )
    preview = build_replan_preview(plan, snapshot)
    recovered = _verified_switched_recovery(
        plan_path, plan, snapshot, preview, before_body
    )
    if recovered is not None:
        preview = _build_recovered_preview(snapshot, preview, recovered)
    return ObservedReplan(
        plan, parent, snapshot, preview, before_body, template_text, reader, recovered
    )


def observe_replan_preview(
    forge: ReplanSnapshotForge,
    plan_path: str | Path,
    *,
    parent_issue_number: int | None = None,
    template_path: str | Path = ".github/issue_template.md",
    repo_root: str | Path | None = None,
    before_parent_path: str | Path | None = None,
    claim_reader: ClaimReader | None = None,
) -> tuple[ReplanPlan, int, ReplanSnapshot, ReplanPreview]:
    obs = observe_replan(
        forge,
        plan_path,
        parent_issue_number=parent_issue_number,
        template_path=template_path,
        repo_root=repo_root,
        before_parent_path=before_parent_path,
        claim_reader=claim_reader,
    )
    return obs.plan, obs.parent, obs.snapshot, obs.preview


def _already_active_generation(
    plan_path: str | Path,
    plan: ReplanPlan,
    preview: ReplanPreview,
    snapshot: ReplanSnapshot,
) -> bool:
    if (
        preview.impact_report is not None
        or snapshot.conflicts
        or any(d.action in {"manual-review", "conflict"} for d in preview.decisions)
    ):
        return False
    decisions = _decision_maps(preview)
    plan_ids = {s.id for s in plan.subtasks}
    reuse_ids = {d.subject for d in preview.decisions if d.action == "reuse"}
    if reuse_ids != plan_ids or any(v is None for v in decisions.values()):
        return False
    current = {c.subtask_id: c.issue_number for c in snapshot.retirement_candidates}
    if not current or current != decisions:
        return False
    return decomposition_plan_from_parent_body(
        snapshot.parent_issue.body
    ) == project_plan_manifest(_projected_plan_data(plan_path, decisions))


_RECOVERABLE_RETIREMENT_CODES = frozenset(
    {"protected_work_would_be_discarded", "protected_work_would_be_modified"}
)


def _recovery_report_safe(report: ImpactReport) -> bool:
    if report.blocking_reasons:
        return False
    return all(
        item.classification is not ImpactClassification.NEEDS_REVIEW
        or item.reason_code in _RECOVERABLE_RETIREMENT_CODES
        for item in report.items
    )


def unrecovered_impact_issues(preview: ReplanPreview) -> list[str]:
    """Return blocking impact-report issues not reconciled as verified retirement no-ops."""

    report = getattr(preview, "impact_report", None)
    if report is None or report.applicable:
        return []
    issues = [f"impact: {reason}" for reason in report.blocking_reasons]
    for item in report.items:
        if item.classification is not ImpactClassification.NEEDS_REVIEW:
            continue
        subject = item.old_id or item.new_id or "unknown"
        if item.reason_code in _RECOVERABLE_RETIREMENT_CODES and any(
            d.action == "no-op"
            and d.subject == subject
            and (
                item.old_issue_number is None or d.issue_number == item.old_issue_number
            )
            for d in preview.decisions
        ):
            continue
        issues.append(
            f"{item.new_id or item.old_id or 'unknown'}: {item.reason_message}"
        )
    return issues


def _assert_safe(preview: ReplanPreview) -> None:
    unsafe = [
        f"{d.subject}: {d.reason}"
        for d in preview.decisions
        if d.action in {"manual-review", "conflict"}
    ]
    unsafe.extend(unrecovered_impact_issues(preview))
    if unsafe:
        detail = "; ".join(dict.fromkeys(unsafe))
        raise ValueError(f"replan cannot be applied automatically: {detail}")


def _assert_plan_writable(plan_path: str | Path, plan: ReplanPlan) -> None:
    target = Path(plan_path)
    if len({s.id for s in plan.subtasks}) != len(plan.subtasks):
        raise ValueError("plan contains duplicate subtask IDs")
    validate_subtask_issue_number_targets(target, (s.id for s in plan.subtasks))
    if not os.access(target, os.W_OK) or not os.access(target.parent, os.W_OK):
        raise ValueError(f"plan file is not writable: {target}")


def _build_recovery_if_impact(
    snapshot: ReplanSnapshot,
    preview: ReplanPreview,
    resolved: Mapping[str, int | None],
) -> tuple[ReplanRecoveryRecord | None, tuple[PrObservation, ...]]:
    ev_prs = (
        snapshot.impact_evidence.prs or ()
        if snapshot.impact_evidence is not None
        else ()
    )
    if preview.impact_report is None:
        return None, ev_prs
    concrete = {
        sid: (PROJECTED_ISSUE_NUMBER if num is None else num)
        for sid, num in resolved.items()
    }
    rec = build_replan_recovery_record(
        old_plan_fingerprint=snapshot.parent_plan_fingerprint,
        new_plan_revision=preview.plan_revision,
        resolved=concrete,
        impact_report=preview.impact_report,
        prs=ev_prs,
    )
    return rec, ev_prs


def _assert_parent_plan_fits(
    snapshot: ReplanSnapshot,
    preview: ReplanPreview,
    plan_path: str | Path,
    resolved: Mapping[str, int | None],
) -> None:
    manifest_data = project_plan_manifest(_projected_plan_data(plan_path, resolved))
    recovery, _ = _build_recovery_if_impact(snapshot, preview, resolved)
    projected = _compose_parent_body(
        snapshot.parent_issue.body, manifest_data, recovery
    )
    if len(projected) > GITHUB_ISSUE_BODY_LIMIT:
        raise ValueError(
            f"replan cannot be applied: embedding this plan would grow "
            f"#{snapshot.parent_issue.number}'s body to {len(projected)} characters, "
            f"over GitHub's {GITHUB_ISSUE_BODY_LIMIT} character limit; shorten the "
            f"parent Issue body or the plan before retrying"
        )


def _switch_parent_plan(
    forge: ReplanApplyForge,
    parent_issue_number: int,
    plan_path: str | Path,
    snapshot: ReplanSnapshot,
    recovery_record: ReplanRecoveryRecord | None,
) -> bool:
    parent = forge.get_issue(parent_issue_number)
    if parent is None:
        raise ValueError(f"parent Issue #{parent_issue_number} was not found")
    if _stable_fingerprint(
        decomposition_plan_from_parent_body(parent.body)
    ) != snapshot.parent_plan_fingerprint or _extract_requirements(
        parent.body
    ) != _extract_requirements(snapshot.parent_issue.body):
        raise ReplanMidFlightDriftError(
            "parent Issue requirements or plan generation changed during apply; "
            "run a new preview before retrying"
        )
    plan_data, _ = extract_frontmatter_and_body(
        Path(plan_path).read_text(encoding="utf-8")
    )
    updated = _compose_parent_body(
        parent.body, project_plan_manifest(plan_data), recovery_record
    )
    if len(updated) > GITHUB_ISSUE_BODY_LIMIT:
        print(
            f"Warning: could not sync decomposition plan into #{parent_issue_number}'s body: "
            f"the resulting body is {len(updated)} characters, over GitHub's "
            f"{GITHUB_ISSUE_BODY_LIMIT} character limit",
            file=sys.stderr,
        )
        return False
    if updated != parent.body:
        forge.update_issue_body(parent_issue_number, updated)
    return True


def _audit_once(
    forge: ReplanApplyForge,
    parent_issue_number: int,
    result: ReplacementResult,
    *,
    impact_report: ImpactReport | None = None,
    resolved: Mapping[str, int] | None = None,
    prs: Sequence[PrObservation] | None = None,
) -> None:
    if not find_existing_replan_audit(forge, parent_issue_number, result.plan_revision):
        forge.add_comment(
            parent_issue_number,
            render_replan_audit(
                result, impact_report=impact_report, resolved=resolved, prs=prs
            ),
        )


def _prepare_generations(
    forge: ReplanApplyForge,
    preview: ReplanPreview,
    plan_path: str | Path,
    template: str,
    repo_root: Path,
    parent_issue_number: int,
) -> tuple[dict[str, int], list[int], list[int], set[str]]:
    plan = load_replan_plan(plan_path)
    decisions = _decision_maps(preview)
    preserved = _preserved_subtask_ids(preview)
    generations = {item.subtask_id: item for item in preview.generations}
    resolved: dict[str, int] = {}
    created: list[int] = []
    reused: list[int] = []
    for subtask in sorted(plan.subtasks, key=lambda item: item.id):
        if subtask.id in preserved:
            num = decisions[subtask.id]
            assert num is not None
            write_issue_numbers(plan_path, {subtask.id: num})
            resolved[subtask.id] = num
            reused.append(num)
            continue
        op = create_replan_generation(
            forge,
            subtask,
            generations[subtask.id],
            template=template,
            repo_root=repo_root,
            plan_path=plan_path,
            parent_issue_number=parent_issue_number,
            existing_issue_number=decisions[subtask.id],
        )
        resolved[subtask.id] = op.issue_number
        (created if op.created else reused).append(op.issue_number)
    return resolved, created, reused, preserved


def _link_generations(
    forge: ReplanApplyForge,
    plan_path: str | Path,
    parent_issue_number: int,
    resolved: dict[str, int],
    preserved_ids: set[str],
) -> bool:
    degraded = False
    for subtask in sorted(load_replan_plan(plan_path).subtasks, key=lambda s: s.id):
        if subtask.id in preserved_ids:
            continue
        degraded |= link_replan_generation(
            forge,
            parent_issue_number,
            resolved[subtask.id],
            tuple(resolved[dep] for dep in subtask.depends_on),
        )
    return degraded


def _explicit_retire_targets(
    snapshot: ReplanSnapshot, preview: ReplanPreview
) -> tuple[RetirementCandidate, ...]:
    known = {(c.subtask_id, c.issue_number): c for c in snapshot.retirement_candidates}
    targets: list[RetirementCandidate] = []
    for d in preview.decisions:
        if d.action != "retire":
            continue
        if d.issue_number is None or (d.subject, d.issue_number) not in known:
            raise ValueError(f"invalid retire target {d.subject!r} (#{d.issue_number})")
        targets.append(known[(d.subject, d.issue_number)])
    return tuple(sorted(targets, key=lambda c: (c.subtask_id, c.issue_number)))


def _assert_retire_issue_unstarted(
    forge: ReplanApplyForge, candidate: RetirementCandidate, preview: ReplanPreview
) -> None:
    issue = forge.get_issue(candidate.issue_number)
    if issue is None or issue.state.upper() != "OPEN":
        raise ReplanMidFlightDriftError(
            f"Issue #{candidate.issue_number} state changed; run a new preview before retrying"
        )
    labels = {lbl for lbl in issue.labels if lbl.startswith(STATUS_LABEL_PREFIX)}
    recoverable = labels <= {
        StatusLabel.QUEUED,
        StatusLabel.BLOCKED,
        StatusLabel.NOT_NEEDED,
    } and comments_contain_marker(
        forge.list_comments(candidate.issue_number),
        retirement_marker(preview.plan_revision),
    )
    if labels not in ({StatusLabel.QUEUED}, {StatusLabel.BLOCKED}) and not recoverable:
        raise ReplanMidFlightDriftError(
            f"Issue #{candidate.issue_number} labels changed; run a new preview before retrying"
        )


def _assert_retire_unprotected(
    forge: ReplanApplyForge,
    candidate: RetirementCandidate,
    claim_reader: ClaimReader | None,
    *,
    check_open_prs: bool,
) -> None:
    num = candidate.issue_number
    if claim_reader is not None:
        try:
            claims = claim_reader.read_claims((num,))
        except Exception as exc:
            raise ReplanMidFlightDriftError(
                f"claim re-check failed for #{num} ({exc}); run a new preview before retrying"
            ) from exc
        if any(c.issue_number == num for c in claims):
            raise ReplanMidFlightDriftError(
                f"active claim appeared on #{num}; run a new preview before retrying"
            )
    for pr_state in ("merged", "open") if check_open_prs else ("merged",):
        prs, limit_conflict = list_replan_prs(
            forge,
            pr_state,
            include_files=pr_state == "open",
            paginate_files=pr_state == "open",
        )
        if limit_conflict is not None:
            raise ReplanMidFlightDriftError(
                f"{limit_conflict}; run a new preview before retrying"
            )
        if any(num in extract_issue_numbers_from_pr(pr) for pr in prs):
            raise ReplanMidFlightDriftError(
                f"{pr_state} PR detected for #{num}; run a new preview before retrying"
            )


def _finish_pending_noop_detachments(
    forge: ReplanApplyForge,
    parent: int,
    snapshot: ReplanSnapshot,
    preview: ReplanPreview,
) -> bool:
    attached = {
        c.number
        for c in snapshot.child_issues
        if c.parent is not None and c.parent.get("number") == parent
    }
    degraded = False
    for d in preview.decisions:
        if d.action == "no-op" and d.issue_number in attached:
            try:
                forge.remove_sub_issue(parent, d.issue_number)
            except _RELATIONSHIP_ERRORS:
                degraded = True
    return degraded


def _retire_candidates(
    forge: ReplanApplyForge,
    parent: int,
    snapshot: ReplanSnapshot,
    preview: ReplanPreview,
    replacement_numbers: tuple[int, ...],
    claim_reader: ClaimReader | None,
) -> tuple[tuple[int, ...], bool]:
    retired: list[int] = []
    degraded = _finish_pending_noop_detachments(forge, parent, snapshot, preview)
    check_open = preview.impact_report is not None
    for candidate in _explicit_retire_targets(snapshot, preview):
        _assert_retire_issue_unstarted(forge, candidate, preview)
        _assert_retire_unprotected(
            forge, candidate, claim_reader, check_open_prs=check_open
        )
        res = retire_replan_generation(
            forge,
            parent,
            candidate,
            preview.plan_revision,
            replacement_issue_numbers=replacement_numbers,
        )
        retired.append(res.issue_number)
        degraded |= res.degraded
    return tuple(retired), degraded


def _retry_pending_detachments(
    forge: ReplanApplyForge,
    obs: ObservedReplan,
    rec: ReplanRecoveryRecord,
    resolved_map: dict[str, int],
) -> bool:
    # Retirement/replacement detachments degraded in the first apply
    # leave old generations attached to the parent; repair them here.
    attached = {
        c.number
        for c in obs.snapshot.child_issues
        if c.parent is not None and c.parent.get("number") == obs.parent
    }
    stale = {
        item.old_issue_number
        for item in rec.impact_report.items
        if item.old_issue_number is not None
        and item.classification is not ImpactClassification.KEEP
    } - set(resolved_map.values())
    degraded = False
    for number in sorted(stale & attached):
        try:
            forge.remove_sub_issue(obs.parent, number)
        except _RELATIONSHIP_ERRORS:
            degraded = True
    return degraded


def _complete_switched_recovery(
    forge: ReplanApplyForge, plan_path: str | Path, obs: ObservedReplan
) -> ReplacementResult:
    assert obs.switched_recovery is not None
    rec = obs.switched_recovery
    resolved_map = dict(rec.resolved_issue_numbers)
    plan = load_replan_plan(plan_path)
    loaded = {s.id: s.issue_number for s in plan.subtasks}
    if loaded != resolved_map:
        write_issue_numbers(plan_path, resolved_map)
    # The first apply may have switched the parent plan while a
    # relationship operation was degraded; re-ensure every native
    # parent/dependency edge so a retry repairs missing edges instead
    # of reporting success with ordering still unenforced.
    degraded = _retry_pending_detachments(forge, obs, rec, resolved_map)
    for subtask in sorted(plan.subtasks, key=lambda item: item.id):
        degraded |= link_replan_generation(
            forge,
            obs.parent,
            resolved_map[subtask.id],
            tuple(resolved_map[dep] for dep in subtask.depends_on),
        )
    result = ReplacementResult(
        obs.preview.plan_revision,
        reused_issue_numbers=tuple(resolved_map.values()),
        degraded=degraded,
    )
    _audit_once(
        forge,
        obs.parent,
        result,
        impact_report=rec.impact_report,
        resolved=resolved_map,
        prs=rec.pr_observations,
    )
    return result


def _execute_replan_mutations(
    forge: ReplanApplyForge,
    plan_path: str | Path,
    template_path: str | Path,
    root: Path,
    obs: ObservedReplan,
) -> ReplacementResult:
    template = obs.template_text or _resolve_template_text(template_path, root)
    resolved, created, reused, preserved = _prepare_generations(
        forge, obs.preview, plan_path, template, root, obs.parent
    )
    degraded = _link_generations(forge, plan_path, obs.parent, resolved, preserved)
    retired, ret_degraded = _retire_candidates(
        forge,
        obs.parent,
        obs.snapshot,
        obs.preview,
        tuple(resolved.values()),
        obs.claim_reader,
    )
    degraded |= ret_degraded
    recovery, ev_prs = _build_recovery_if_impact(obs.snapshot, obs.preview, resolved)
    if not _switch_parent_plan(forge, obs.parent, plan_path, obs.snapshot, recovery):
        degraded = True
    result = ReplacementResult(
        obs.preview.plan_revision, tuple(created), tuple(reused), retired, degraded
    )
    _audit_once(
        forge,
        obs.parent,
        result,
        impact_report=obs.preview.impact_report,
        resolved=resolved,
        prs=ev_prs,
    )
    return result


def apply_replan(
    plan_path: str | Path,
    confirm_token: str,
    *,
    forge: ReplanApplyForge | None = None,
    template_path: str | Path = ".github/issue_template.md",
    repo_root: str | Path | None = None,
    parent_issue_number: int | None = None,
    before_parent_path: str | Path | None = None,
    claim_reader: ClaimReader | None = None,
) -> ReplacementResult:
    """Apply a freshly confirmed preview in recoverable, fail-closed phases."""

    resolved_forge = cast(ReplanApplyForge, forge or GitHubForge())
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    pre_plan = load_replan_plan(plan_path)
    _assert_plan_writable(plan_path, pre_plan)
    for subtask in pre_plan.subtasks:
        validate_reversible_subtask(subtask)
    obs = observe_replan(
        resolved_forge,
        plan_path,
        parent_issue_number=parent_issue_number,
        template_path=template_path,
        repo_root=root,
        before_parent_path=before_parent_path,
        claim_reader=claim_reader,
    )
    if confirm_token != obs.preview.preview_token:
        raise ValueError("confirmed preview token does not match the current snapshot")
    if obs.switched_recovery is not None:
        return _complete_switched_recovery(resolved_forge, plan_path, obs)
    if _already_active_generation(plan_path, obs.plan, obs.preview, obs.snapshot):
        reused = tuple(
            num for num in _decision_maps(obs.preview).values() if num is not None
        )
        result = ReplacementResult(
            obs.preview.plan_revision, reused_issue_numbers=reused
        )
        _audit_once(resolved_forge, obs.parent, result)
        return result
    _assert_safe(obs.preview)
    _assert_parent_plan_fits(
        obs.snapshot, obs.preview, plan_path, _decision_maps(obs.preview)
    )
    return _execute_replan_mutations(
        resolved_forge, plan_path, template_path, root, obs
    )


__all__ = [
    "ObservedReplan",
    "ReplanApplyForge",
    "ReplanMidFlightDriftError",
    "RepoClaimReader",
    "apply_replan",
    "build_repo_claim_reader",
    "observe_replan",
    "observe_replan_preview",
]
