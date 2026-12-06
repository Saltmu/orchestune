"""Live preview, fail-closed rejection checks, and confirmation tokens for adopted subtasks."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from orchestune.claim.lease_contracts import parse_issue_number_from_lease_ref
from orchestune.claim.remote_lease import list_remote_leases
from orchestune.dag.models import ISSUE_SOURCE_ADOPTED, SubTask
from orchestune.footprint_paths import normalize_footprint_path
from orchestune.forge import IssueForge
from orchestune.issue_parsing import (
    FOOTPRINT_BLOCK_PATTERN,
    PARENT_MARKER,
    embed_decomposition_plan_in_parent_body,
    parent_issue_number_from_body,
    parse_footprint_block,
)
from orchestune.labels import StatusLabel
from orchestune.ledger.status_machine import lifecycle_labels
from orchestune.models import IssueRecord
from orchestune.provisioning.adoption import (
    GITHUB_ISSUE_BODY_LIMIT,
    extract_adopted_subtask_marker,
    format_adopted_metadata_block,
    is_adoptable_standalone_footprint,
    is_already_adopted,
    upsert_adopted_subtask_metadata,
)
from orchestune.provisioning.plan_manifest import (
    PROJECTED_ISSUE_NUMBER,
    project_plan_manifest,
)
from orchestune.provisioning.rendering import derive_subtask_labels

ADOPTION_PREVIEW_TOKEN_PREFIX = "provision-adopt-preview-v1:sha256:"
REMEDIATION_MARKER = "<!-- orchestune:remediation-v1 -->"
_PREVIEW_ADOPTED_AT = "1970-01-01T00:00:00Z"
_DISALLOWED_LIFECYCLE_LABELS = frozenset(
    {
        StatusLabel.IN_PROGRESS,
        StatusLabel.DONE,
        StatusLabel.NOT_NEEDED,
        StatusLabel.BLOCKED_HUMAN_REVIEW,
    }
)


@dataclass(frozen=True)
class AdoptionProblem:
    code: str
    issue_number: int | None
    subtask_id: str | None
    message: str


@dataclass(frozen=True)
class AdoptedIssueSnapshot:
    number: int
    state: str
    title: str
    body: str
    labels: tuple[str, ...]
    parent_issue_number: int | None
    blocked_by: tuple[int, ...]
    active_lease: bool


@dataclass(frozen=True)
class ParentSnapshot:
    number: int | None
    source: str
    state: str | None
    title: str | None
    body: str | None
    labels: tuple[str, ...]


@dataclass(frozen=True)
class AdoptedTargetPreview:
    subtask_id: str
    issue_number: int
    title: str
    already_adopted: bool
    appended_preview: str
    labels_to_add: tuple[str, ...]
    depends_on: tuple[str, ...]
    problems: tuple[AdoptionProblem, ...]


@dataclass(frozen=True)
class AdoptionPreviewResult:
    parent: ParentSnapshot
    targets: tuple[AdoptedTargetPreview, ...]
    problems: tuple[AdoptionProblem, ...]
    token: str | None

    @property
    def ok(self) -> bool:
        return not self.problems and self.token is not None


def _is_positive_int(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value > 0


def _native_parent_number(issue: IssueRecord) -> int | None:
    if not isinstance(issue.parent, dict):
        return None
    num = issue.parent.get("number")
    return num if _is_positive_int(num) else None


def _resolve_active_lease_issues(
    repo_root: Path | None,
    active_lease_issues: frozenset[int] | None,
) -> frozenset[int]:
    if active_lease_issues is not None:
        return active_lease_issues
    if repo_root is None:
        return frozenset()
    active: set[int] = set()
    for entry in list_remote_leases(repo_root):
        if entry.parse_error is not None:
            num = parse_issue_number_from_lease_ref(entry.ref)
            if num is not None:
                active.add(num)
        elif entry.record is not None and not entry.record.is_expired():
            active.add(entry.record.issue_number)
    return frozenset(active)


def _to_snapshot(
    issue: IssueRecord, active_leases: frozenset[int]
) -> AdoptedIssueSnapshot:
    return AdoptedIssueSnapshot(
        number=issue.number,
        state=issue.state,
        title=issue.title,
        body=issue.body,
        labels=tuple(issue.labels),
        parent_issue_number=_native_parent_number(issue),
        blocked_by=tuple(issue.blocked_by),
        active_lease=issue.number in active_leases,
    )


def collect_adoption_snapshots(
    forge: IssueForge,
    subtasks: Sequence[SubTask],
    parent_issue_number: int | None,
    *,
    parent_issue_source: str = "derived",
    repo_root: Path | None = None,
    active_lease_issues: frozenset[int] | None = None,
) -> tuple[ParentSnapshot, dict[int, AdoptedIssueSnapshot | None]]:
    """Read-only snapshot collection for parent and adopted target Issues."""
    if parent_issue_number is not None:
        p_issue = forge.get_issue(parent_issue_number)
        parent = (
            ParentSnapshot(
                number=parent_issue_number,
                source=parent_issue_source,
                state=p_issue.state,
                title=p_issue.title,
                body=p_issue.body,
                labels=tuple(p_issue.labels),
            )
            if p_issue is not None
            else ParentSnapshot(
                parent_issue_number, parent_issue_source, None, None, None, ()
            )
        )
    else:
        parent = ParentSnapshot(None, parent_issue_source, None, None, None, ())

    leases = _resolve_active_lease_issues(repo_root, active_lease_issues)
    snapshots: dict[int, AdoptedIssueSnapshot | None] = {}
    for subtask in subtasks:
        if subtask.issue_source != ISSUE_SOURCE_ADOPTED:
            continue
        num = subtask.issue_number
        if not _is_positive_int(num) or num in snapshots:
            continue
        assert num is not None
        fetched = forge.get_issue(num)
        snapshots[num] = _to_snapshot(fetched, leases) if fetched is not None else None
    return parent, snapshots


def _check_target_identity(
    subtask: SubTask,
    issue_num: int,
    parent_issue_number: int | None,
    issue_counts: Mapping[int, int],
    problems: list[AdoptionProblem],
) -> None:
    if issue_counts.get(issue_num, 0) > 1:
        problems.append(
            AdoptionProblem(
                "duplicate_issue_number",
                issue_num,
                subtask.id,
                f"issue #{issue_num} is referenced by multiple subtasks",
            )
        )
    if parent_issue_number is not None and issue_num == parent_issue_number:
        problems.append(
            AdoptionProblem(
                "parent_collision",
                issue_num,
                subtask.id,
                f"subtask {subtask.id!r} cannot adopt parent issue #{parent_issue_number}",
            )
        )


def _check_identity_and_existence(
    subtask: SubTask,
    issue_num: int,
    snapshot: AdoptedIssueSnapshot | None,
    parent_issue_number: int | None,
    issue_counts: Mapping[int, int],
    problems: list[AdoptionProblem],
) -> bool:
    _check_target_identity(
        subtask, issue_num, parent_issue_number, issue_counts, problems
    )
    if snapshot is None:
        problems.append(
            AdoptionProblem(
                "issue_not_found",
                issue_num,
                subtask.id,
                f"issue #{issue_num} was not found",
            )
        )
        return False
    if snapshot.state.upper() != "OPEN":
        problems.append(
            AdoptionProblem(
                "issue_closed",
                issue_num,
                subtask.id,
                f"issue #{issue_num} is {snapshot.state}, expected OPEN",
            )
        )
    if PARENT_MARKER in snapshot.body:
        problems.append(
            AdoptionProblem(
                "is_parent_issue",
                issue_num,
                subtask.id,
                f"issue #{issue_num} is already an Orchestune parent EPIC",
            )
        )
    return True


def _check_parent_and_lifecycle(
    subtask: SubTask,
    snapshot: AdoptedIssueSnapshot,
    parent_issue_number: int | None,
    problems: list[AdoptionProblem],
) -> None:
    body_parent = parent_issue_number_from_body(snapshot.body)
    for found_parent in (snapshot.parent_issue_number, body_parent):
        if found_parent is not None and found_parent != parent_issue_number:
            problems.append(
                AdoptionProblem(
                    "different_parent",
                    snapshot.number,
                    subtask.id,
                    f"issue #{snapshot.number} belongs to parent #{found_parent}",
                )
            )
            break

    lc = lifecycle_labels(snapshot.labels)
    disallowed = sorted(lbl.value for lbl in lc & _DISALLOWED_LIFECYCLE_LABELS)
    if disallowed:
        problems.append(
            AdoptionProblem(
                "disallowed_lifecycle_label",
                snapshot.number,
                subtask.id,
                f"issue #{snapshot.number} has disallowed lifecycle label(s): {', '.join(disallowed)}",
            )
        )
    if len(lc) > 1:
        names = ", ".join(sorted(lbl.value for lbl in lc))
        problems.append(
            AdoptionProblem(
                "multiple_lifecycle_labels",
                snapshot.number,
                subtask.id,
                f"issue #{snapshot.number} has conflicting lifecycle labels: {names}",
            )
        )


def _check_active_claim(
    subtask: SubTask,
    snapshot: AdoptedIssueSnapshot,
    problems: list[AdoptionProblem],
) -> None:
    try:
        fp_data = parse_footprint_block(snapshot.body)
    except (yaml.YAMLError, ValueError):
        fp_data = None
    has_active_meta = isinstance(fp_data, dict) and any(
        bool(fp_data.get(key)) for key in ("claim_id", "owner_kind")
    )
    if snapshot.active_lease or has_active_meta:
        problems.append(
            AdoptionProblem(
                "active_claim_or_lease",
                snapshot.number,
                subtask.id,
                f"issue #{snapshot.number} has an active claim or remote lease",
            )
        )


def _check_claim_and_markers(
    subtask: SubTask,
    snapshot: AdoptedIssueSnapshot,
    parent_issue_number: int | None,
    problems: list[AdoptionProblem],
) -> bool:
    _check_active_claim(subtask, snapshot, problems)
    if REMEDIATION_MARKER in snapshot.body:
        problems.append(
            AdoptionProblem(
                "marker_conflict",
                snapshot.number,
                subtask.id,
                f"issue #{snapshot.number} carries a remediation marker",
            )
        )

    marker_ok = True
    try:
        marker = extract_adopted_subtask_marker(snapshot.body)
    except ValueError as exc:
        marker_ok = False
        problems.append(
            AdoptionProblem("marker_conflict", snapshot.number, subtask.id, str(exc))
        )
    else:
        if marker is not None and (
            marker.subtask_id != subtask.id
            or marker.parent_issue_number != parent_issue_number
        ):
            marker_ok = False
            problems.append(
                AdoptionProblem(
                    "marker_conflict",
                    snapshot.number,
                    subtask.id,
                    f"issue #{snapshot.number} adoption marker targets subtask "
                    f"{marker.subtask_id!r} / parent #{marker.parent_issue_number}",
                )
            )
    return marker_ok


def _check_footprint_and_body_limit(
    subtask: SubTask,
    snapshot: AdoptedIssueSnapshot,
    parent_issue_number: int | None,
    marker_ok: bool,
    problems: list[AdoptionProblem],
) -> tuple[bool, str]:
    effective_parent = (
        parent_issue_number
        if parent_issue_number is not None
        else PROJECTED_ISSUE_NUMBER
    )
    has_fp = FOOTPRINT_BLOCK_PATTERN.search(snapshot.body) is not None
    if has_fp:
        already = False
        if marker_ok and parent_issue_number is not None:
            try:
                already = is_already_adopted(
                    snapshot.body, subtask, parent_issue_number
                )
            except (yaml.YAMLError, ValueError):
                already = False
        if already:
            return True, ""
        if not is_adoptable_standalone_footprint(snapshot.body):
            problems.append(
                AdoptionProblem(
                    "footprint_conflict",
                    snapshot.number,
                    subtask.id,
                    f"issue #{snapshot.number} already contains an incompatible Footprint block",
                )
            )
            return False, ""

    try:
        upsert_adopted_subtask_metadata(
            snapshot.body, subtask, effective_parent, adopted_at=_PREVIEW_ADOPTED_AT
        )
    except ValueError as exc:
        problems.append(
            AdoptionProblem(
                "body_limit_exceeded", snapshot.number, subtask.id, str(exc)
            )
        )
        return False, ""
    preview_block = format_adopted_metadata_block(
        subtask, effective_parent, adopted_at=_PREVIEW_ADOPTED_AT
    )
    return False, preview_block


def _check_external_blockers(
    forge: IssueForge,
    subtask: SubTask,
    snapshot: AdoptedIssueSnapshot,
    planned_dep_issues: frozenset[int],
    problems: list[AdoptionProblem],
) -> None:
    for blocker_num in snapshot.blocked_by:
        if blocker_num in planned_dep_issues:
            continue
        blocker = forge.get_issue(blocker_num)
        if blocker is None or blocker.state.upper() == "OPEN":
            problems.append(
                AdoptionProblem(
                    "unresolved_external_blocker",
                    snapshot.number,
                    subtask.id,
                    f"issue #{snapshot.number} has unresolved external blocker #{blocker_num}",
                )
            )


def _check_parent_body_limit(
    parent: ParentSnapshot,
    subtasks: Sequence[SubTask],
    raw_frontmatter: dict[str, Any] | None,
    problems: list[AdoptionProblem],
) -> None:
    if raw_frontmatter is None:
        return
    plan_copy = dict(raw_frontmatter)
    raw_subtasks = plan_copy.get("subtasks")
    if isinstance(raw_subtasks, list):
        by_id = {s.id: s for s in subtasks}
        projected_entries: list[dict[str, Any]] = []
        for entry in raw_subtasks:
            if not isinstance(entry, dict):
                continue
            updated = dict(entry)
            st = by_id.get(str(entry.get("id", "")))
            if updated.get("issue_number") is None:
                updated["issue_number"] = (
                    st.issue_number
                    if st and st.issue_number
                    else PROJECTED_ISSUE_NUMBER
                )
            projected_entries.append(updated)
        plan_copy["subtasks"] = projected_entries
    manifest = project_plan_manifest(plan_copy)
    projected_body = embed_decomposition_plan_in_parent_body(
        parent.body or "", manifest
    )
    if len(projected_body) > GITHUB_ISSUE_BODY_LIMIT:
        problems.append(
            AdoptionProblem(
                "body_limit_exceeded",
                parent.number,
                None,
                f"projected parent issue body exceeds {GITHUB_ISSUE_BODY_LIMIT} "
                f"character limit ({len(projected_body)} characters)",
            )
        )


def _evaluate_target(
    forge: IssueForge,
    subtask: SubTask,
    snapshot: AdoptedIssueSnapshot | None,
    parent_issue_number: int | None,
    issue_counts: Mapping[int, int],
    issue_by_subtask_id: Mapping[str, int],
) -> AdoptedTargetPreview:
    issue_num = subtask.issue_number or 0
    local_problems: list[AdoptionProblem] = []
    exists = _check_identity_and_existence(
        subtask, issue_num, snapshot, parent_issue_number, issue_counts, local_problems
    )
    already_adopted = False
    appended_preview = ""
    if exists and snapshot is not None:
        _check_parent_and_lifecycle(
            subtask, snapshot, parent_issue_number, local_problems
        )
        marker_ok = _check_claim_and_markers(
            subtask, snapshot, parent_issue_number, local_problems
        )
        already_adopted, appended_preview = _check_footprint_and_body_limit(
            subtask, snapshot, parent_issue_number, marker_ok, local_problems
        )
        planned_deps = frozenset(
            issue_by_subtask_id[dep]
            for dep in subtask.depends_on
            if dep in issue_by_subtask_id
        )
        _check_external_blockers(forge, subtask, snapshot, planned_deps, local_problems)

    return AdoptedTargetPreview(
        subtask_id=subtask.id,
        issue_number=issue_num,
        title=snapshot.title if snapshot is not None else "",
        already_adopted=already_adopted,
        appended_preview=appended_preview,
        labels_to_add=derive_subtask_labels(subtask, dependencies_done=False),
        depends_on=tuple(subtask.depends_on),
        problems=tuple(local_problems),
    )


def _stable_hash(payload: object) -> str:
    encoded = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _serialize_subtask_for_token(subtask: SubTask) -> dict[str, Any]:
    return {
        "id": subtask.id,
        "issue_source": subtask.issue_source,
        "issue_number": subtask.issue_number,
        "description": subtask.description,
        "overview": subtask.overview,
        "proposed_changes": list(subtask.proposed_changes),
        "acceptance_criteria": list(subtask.acceptance_criteria),
        "verification_plan": list(subtask.verification_plan),
        "footprint": [normalize_footprint_path(p) for p in subtask.footprint],
        "symbols": list(subtask.symbols),
        "depends_on": list(subtask.depends_on),
        "priority": subtask.priority,
        "risk": bool(subtask.risk),
        "shared_contract": subtask.shared_contract,
        "writes_shared_contract": bool(subtask.writes_shared_contract),
        "execution_profile": subtask.execution_profile,
    }


def compute_adoption_preview_token(
    parent: ParentSnapshot,
    subtasks: Sequence[SubTask],
    snapshots: Mapping[int, AdoptedIssueSnapshot | None],
) -> str:
    """Compute a deterministic confirmation token bound to full plan and snapshots."""
    ordered_subtasks = sorted(
        subtasks,
        key=lambda s: (s.id, s.issue_source, s.issue_number or 0),
    )
    payload = {
        "parent": {
            "number": parent.number,
            "source": parent.source,
            "state": parent.state,
            "title": parent.title,
            "body": parent.body,
            "labels": sorted(parent.labels),
        },
        "subtasks": [_serialize_subtask_for_token(s) for s in ordered_subtasks],
        "snapshot": [
            {
                "number": snap.number,
                "state": snap.state,
                "title": snap.title,
                "body": snap.body,
                "labels": sorted(snap.labels),
                "parent_issue_number": snap.parent_issue_number,
                "blocked_by": sorted(snap.blocked_by),
                "active_lease": snap.active_lease,
            }
            for _, snap in sorted(snapshots.items())
            if snap is not None
        ],
    }
    return f"{ADOPTION_PREVIEW_TOKEN_PREFIX}{_stable_hash(payload)}"


def verify_adoption_confirm_token(
    expected_token: str | None, provided_token: str | None
) -> None:
    """Verify that the operator-provided confirmation token matches the live snapshot."""
    if not provided_token or not provided_token.strip():
        raise ValueError("missing --confirm-preview token for adopted subtasks")
    if expected_token is None or not hmac.compare_digest(
        expected_token, provided_token.strip()
    ):
        raise ValueError(
            "confirmation token mismatch: live Issue state or plan changed since preview"
        )


def _evaluate_all_targets(
    forge: IssueForge,
    subtasks: Sequence[SubTask],
    snapshots: Mapping[int, AdoptedIssueSnapshot | None],
    parent_issue_number: int | None,
) -> tuple[list[AdoptedTargetPreview], list[AdoptionProblem]]:
    adopted = [s for s in subtasks if s.issue_source == ISSUE_SOURCE_ADOPTED]
    issue_counts = Counter(
        s.issue_number
        for s in adopted
        if _is_positive_int(s.issue_number) and s.issue_number is not None
    )
    issue_by_subtask_id = {
        s.id: s.issue_number
        for s in subtasks
        if _is_positive_int(s.issue_number) and s.issue_number is not None
    }
    target_previews: list[AdoptedTargetPreview] = []
    all_problems: list[AdoptionProblem] = []
    for subtask in adopted:
        num = subtask.issue_number
        snap = snapshots.get(num) if _is_positive_int(num) and num is not None else None
        preview = _evaluate_target(
            forge,
            subtask,
            snap,
            parent_issue_number,
            issue_counts,
            issue_by_subtask_id,
        )
        target_previews.append(preview)
        all_problems.extend(preview.problems)
    return target_previews, all_problems


def build_adoption_preview(
    forge: IssueForge,
    subtasks: Sequence[SubTask],
    parent_issue_number: int | None,
    *,
    parent_issue_source: str = "derived",
    raw_frontmatter: dict[str, Any] | None = None,
    repo_root: Path | None = None,
    active_lease_issues: frozenset[int] | None = None,
) -> AdoptionPreviewResult:
    """Collect live snapshots, validate all fail-closed checks, and issue a token."""
    parent, snapshots = collect_adoption_snapshots(
        forge,
        subtasks,
        parent_issue_number,
        parent_issue_source=parent_issue_source,
        repo_root=repo_root,
        active_lease_issues=active_lease_issues,
    )
    target_previews, all_problems = _evaluate_all_targets(
        forge, subtasks, snapshots, parent_issue_number
    )
    _check_parent_body_limit(parent, subtasks, raw_frontmatter, all_problems)
    token = (
        None
        if all_problems
        else compute_adoption_preview_token(parent, subtasks, snapshots)
    )
    return AdoptionPreviewResult(
        parent=parent,
        targets=tuple(target_previews),
        problems=tuple(all_problems),
        token=token,
    )


__all__ = [
    "ADOPTION_PREVIEW_TOKEN_PREFIX",
    "AdoptedIssueSnapshot",
    "AdoptedTargetPreview",
    "AdoptionPreviewResult",
    "AdoptionProblem",
    "ParentSnapshot",
    "REMEDIATION_MARKER",
    "build_adoption_preview",
    "collect_adoption_snapshots",
    "compute_adoption_preview_token",
    "verify_adoption_confirm_token",
]
