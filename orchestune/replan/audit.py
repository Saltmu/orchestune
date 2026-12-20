"""Deterministic audit markers, impact traceability, and recovery records for replan."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from orchestune.models import IssueRecord
from orchestune.replan.impact_models import (
    IMPACT_REPORT_SCHEMA_VERSION,
    EdgeDiff,
    ImpactClassification,
    ImpactItem,
    ImpactReport,
    PrObservation,
    RequirementDiff,
)
from orchestune.replan.models import PlanGeneration, PlanRevision, ReplacementResult

REPLAN_RECOVERY_SCHEMA_VERSION = "replan-recovery-v1"
REPLAN_RECOVERY_MARKER = "<!-- orchestune:replan-recovery -->"
_RECOVERY_OPEN_RE = re.compile(
    r"<!--\s*orchestune:replan-recovery\s*-->\s*```json\s*",
)
_RECOVERY_CLOSE_RE = re.compile(r"\s*\n```(?:\s|$)")
_NA = "該当なし"


class AuditCommentForge(Protocol):
    def list_comments(self, issue_number: int | str) -> list[dict[str, Any]]: ...


def retirement_marker(plan_revision: PlanRevision | str) -> str:
    """Return the unique marker for retiring one old generation."""

    revision = PlanRevision(str(plan_revision))
    return f"<!-- orchestune:replan-retirement plan_revision={revision} -->"


def replan_audit_marker(plan_revision: PlanRevision | str) -> str:
    """Return the unique parent audit marker for one replacement revision."""

    revision = PlanRevision(str(plan_revision))
    return f"<!-- orchestune:replan-audit plan_revision={revision} -->"


def _numbers(values: Sequence[int]) -> str:
    return ", ".join(f"#{number}" for number in values) if values else "none"


def _escape_cell(value: str) -> str:
    """Escape body-derived text so Markdown tables and HTML markers cannot break."""

    flattened = value.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    return flattened.replace("|", r"\|").replace("<", "&lt;").replace(">", "&gt;")


def _format_id_issue(subtask_id: str | None, issue_number: int | None) -> str:
    if subtask_id is None and issue_number is None:
        return _NA
    if subtask_id is None:
        return f"#{issue_number}"
    safe_id = _escape_cell(subtask_id)
    return f"{safe_id} (#{issue_number})" if issue_number is not None else safe_id


def _format_pr_evidence(
    pr_numbers: Sequence[int], pr_by_number: Mapping[int, PrObservation]
) -> str:
    if not pr_numbers:
        return _NA
    parts: list[str] = []
    for number in sorted(set(pr_numbers)):
        pr = pr_by_number.get(number)
        if pr is not None and pr.merge_commit_oid:
            parts.append(f"#{number} (`{_escape_cell(pr.merge_commit_oid)}`)")
        else:
            parts.append(f"#{number}")
    return ", ".join(parts)


def _resolved_new_number(item: ImpactItem, resolved: Mapping[str, int]) -> int | None:
    if item.new_id is not None and item.new_id in resolved:
        return resolved[item.new_id]
    return item.new_issue_number


def _render_traceability_rows(
    impact_report: ImpactReport,
    resolved: Mapping[str, int],
    pr_by_number: Mapping[int, PrObservation],
) -> list[str]:
    ordered = sorted(
        impact_report.items,
        key=lambda item: (
            item.old_id or "",
            item.new_id or "",
            item.old_issue_number or 0,
            _resolved_new_number(item, resolved) or 0,
            item.classification.value,
        ),
    )
    rows = [
        "### Impact traceability",
        "| Classification | Old | PR / Merge Commit | New | Reason | Revalidate |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for item in ordered:
        new_num = _resolved_new_number(item, resolved)
        old_col = _format_id_issue(item.old_id, item.old_issue_number)
        new_col = _format_id_issue(item.new_id, new_num)
        pr_col = _format_pr_evidence(item.evidence_pr_numbers, pr_by_number)
        reason_col = _escape_cell(f"{item.reason_code}: {item.reason_message}")
        reval_col = (
            ", ".join(_escape_cell(t) for t in item.revalidate_targets)
            if item.revalidate_targets
            else _NA
        )
        rows.append(
            f"| {item.classification.value} | {old_col} | {pr_col} | "
            f"{new_col} | {reason_col} | {reval_col} |"
        )
    return rows


def _render_diff_lines(impact_report: ImpactReport) -> list[str]:
    lines = ["### Requirement diff"]
    parent_diff = impact_report.parent_requirement_diff
    lines.append(
        f"- Parent added: {_join_escaped(parent_diff.added)} / "
        f"removed: {_join_escaped(parent_diff.removed)}"
    )
    for item in impact_report.items:
        req = item.requirement_diff
        if req is None or (not req.added and not req.removed):
            continue
        lines.append(
            f"- `{_escape_cell(req.subject_id)}` added: {_join_escaped(req.added)} / "
            f"removed: {_join_escaped(req.removed)}"
        )
    lines.append("### Dependency edge diff")
    edge = impact_report.edge_diff
    added_edges = [
        f"{_escape_cell(src)}->{_escape_cell(dst)}" for src, dst in edge.added
    ]
    removed_edges = [
        f"{_escape_cell(src)}->{_escape_cell(dst)}" for src, dst in edge.removed
    ]
    lines.append(f"- Added edges: {', '.join(added_edges) if added_edges else _NA}")
    lines.append(
        f"- Removed edges: {', '.join(removed_edges) if removed_edges else _NA}"
    )
    lines.append("### Revalidation scope")
    targets = [_escape_cell(t) for t in impact_report.revalidate_targets]
    lines.append(f"- Targets: {', '.join(targets) if targets else _NA}")
    if impact_report.blocking_reasons:
        lines.append("### Blocking reasons")
        for reason in impact_report.blocking_reasons:
            lines.append(f"- {_escape_cell(reason)}")
    return lines


def _join_escaped(values: Sequence[str]) -> str:
    return ", ".join(_escape_cell(value) for value in values) if values else _NA


def render_retirement_audit(
    plan_revision: PlanRevision | str, *, replacement_issue_numbers: Sequence[int]
) -> str:
    """Render the stable reason comment placed on every retired Issue."""

    revision = PlanRevision(str(plan_revision))
    return (
        f"{retirement_marker(revision)}\n"
        "This unstarted Issue belongs to the superseded decomposition generation. "
        f"It was retired after replacement Issues {_numbers(replacement_issue_numbers)} "
        "were prepared; its original title, body, and Footprint remain unchanged."
    )


def render_replan_audit(
    result: ReplacementResult,
    *,
    impact_report: ImpactReport | None = None,
    resolved: Mapping[str, int] | None = None,
    prs: Sequence[PrObservation] | None = None,
) -> str:
    """Render a deterministic parent summary for a completed replacement."""

    lines = [
        replan_audit_marker(result.plan_revision),
        "## Replan generation replacement",
        f"- Plan revision: `{result.plan_revision}`",
        f"- Created new-generation Issues: {_numbers(result.created_issue_numbers)}",
        f"- Reused new-generation Issues: {_numbers(result.reused_issue_numbers)}",
        f"- Retired old-generation Issues: {_numbers(result.retired_issue_numbers)}",
        f"- Native relationship result: {'degraded' if result.degraded else 'complete'}",
    ]
    if impact_report is not None:
        pr_by_number = {pr.pr_number: pr for pr in (prs or ())}
        lines.extend(
            _render_traceability_rows(impact_report, resolved or {}, pr_by_number)
        )
        lines.extend(_render_diff_lines(impact_report))
    return "\n".join(lines)


def comments_contain_marker(
    comments: Sequence[Mapping[str, object]], marker: str
) -> bool:
    return any(marker in str(comment.get("body", "")) for comment in comments)


def find_existing_replan_audit(
    forge: AuditCommentForge,
    parent_issue_number: int,
    plan_revision: PlanRevision | str,
) -> bool:
    """Return whether the parent already holds this revision's audit comment."""

    return comments_contain_marker(
        forge.list_comments(parent_issue_number), replan_audit_marker(plan_revision)
    )


def _requirement_diff_from_dict(raw: object) -> RequirementDiff:
    if not isinstance(raw, dict):
        raise ValueError("recovery requirement_diff must be an object")
    return RequirementDiff(
        subject_id=str(raw["subject_id"]),
        before=tuple(raw.get("before", ())),
        after=tuple(raw.get("after", ())),
        added=tuple(raw.get("added", ())),
        removed=tuple(raw.get("removed", ())),
        has_evidence=bool(raw.get("has_evidence", True)),
    )


def _impact_item_from_dict(raw: object) -> ImpactItem:
    if not isinstance(raw, dict):
        raise ValueError("recovery impact item must be an object")
    req_raw = raw.get("requirement_diff")
    return ImpactItem(
        old_id=raw.get("old_id"),
        new_id=raw.get("new_id"),
        old_issue_number=raw.get("old_issue_number"),
        new_issue_number=raw.get("new_issue_number"),
        classification=ImpactClassification(raw["classification"]),
        reason_code=str(raw["reason_code"]),
        reason_message=str(raw["reason_message"]),
        evidence_pr_numbers=tuple(raw.get("evidence_pr_numbers", ())),
        requirement_diff=_requirement_diff_from_dict(req_raw)
        if req_raw is not None
        else None,
        propagated_from_ids=tuple(raw.get("propagated_from_ids", ())),
        revalidate_targets=tuple(raw.get("revalidate_targets", ())),
    )


def _impact_report_from_dict(raw: object) -> ImpactReport:
    if not isinstance(raw, dict):
        raise ValueError("recovery impact_report must be an object")
    version = raw.get("schema_version")
    if version != IMPACT_REPORT_SCHEMA_VERSION:
        raise ValueError(f"unsupported recovery impact schema_version: {version!r}")
    edge_raw = raw.get("edge_diff")
    if not isinstance(edge_raw, dict):
        raise ValueError("recovery edge_diff must be an object")
    return ImpactReport(
        items=tuple(_impact_item_from_dict(item) for item in raw.get("items", ())),
        parent_requirement_diff=_requirement_diff_from_dict(
            raw["parent_requirement_diff"]
        ),
        edge_diff=EdgeDiff(
            added=tuple(tuple(e) for e in edge_raw.get("added", ())),
            removed=tuple(tuple(e) for e in edge_raw.get("removed", ())),
        ),
        revalidate_targets=tuple(raw.get("revalidate_targets", ())),
        blocking_reasons=tuple(raw.get("blocking_reasons", ())),
        schema_version=str(version),
    )


def _pr_obs_from_dict(raw: object) -> PrObservation:
    if not isinstance(raw, dict):
        raise ValueError("recovery pr_observations entry must be an object")
    return PrObservation(
        pr_number=raw["pr_number"],
        state=str(raw["state"]),
        linked_issue_numbers=tuple(raw.get("linked_issue_numbers", ())),
        head_sha=raw.get("head_sha"),
        merge_commit_oid=raw.get("merge_commit_oid"),
        complete=bool(raw.get("complete", True)),
    )


@dataclass(frozen=True)
class ReplanRecoveryRecord:
    """Versioned minimal traceability record persisted with the parent plan."""

    old_plan_fingerprint: str
    new_plan_revision: PlanRevision
    resolved_issue_numbers: tuple[tuple[str, int], ...]
    impact_report: ImpactReport
    pr_observations: tuple[PrObservation, ...] = ()
    schema_version: str = REPLAN_RECOVERY_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if not isinstance(self.new_plan_revision, PlanRevision):
            object.__setattr__(
                self, "new_plan_revision", PlanRevision(str(self.new_plan_revision))
            )
        if (
            not isinstance(self.old_plan_fingerprint, str)
            or not self.old_plan_fingerprint.strip()
        ):
            raise ValueError("old_plan_fingerprint must be a non-empty string")
        normalized = tuple(
            sorted(
                (str(subtask_id), int(issue_number))
                for subtask_id, issue_number in self.resolved_issue_numbers
            )
        )
        if len({sid for sid, _ in normalized}) != len(normalized):
            raise ValueError("resolved_issue_numbers must not duplicate subtask IDs")
        object.__setattr__(self, "resolved_issue_numbers", normalized)
        object.__setattr__(
            self,
            "pr_observations",
            tuple(sorted(self.pr_observations, key=lambda pr: pr.pr_number)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "old_plan_fingerprint": self.old_plan_fingerprint,
            "new_plan_revision": str(self.new_plan_revision),
            "resolved_issue_numbers": [
                [subtask_id, number]
                for subtask_id, number in self.resolved_issue_numbers
            ],
            "impact_report": self.impact_report.to_dict(),
            "pr_observations": [
                {
                    "pr_number": pr.pr_number,
                    "state": pr.state,
                    "linked_issue_numbers": list(pr.linked_issue_numbers),
                    "head_sha": pr.head_sha,
                    "merge_commit_oid": pr.merge_commit_oid,
                    "complete": pr.complete,
                }
                for pr in self.pr_observations
            ],
        }

    @classmethod
    def from_dict(cls, data: object) -> ReplanRecoveryRecord:
        if not isinstance(data, dict):
            raise ValueError("recovery record must be a JSON object")
        version = data.get("schema_version")
        if version != REPLAN_RECOVERY_SCHEMA_VERSION:
            raise ValueError(f"unsupported recovery schema_version: {version!r}")
        raw_resolved = data.get("resolved_issue_numbers")
        if not isinstance(raw_resolved, list):
            raise ValueError("recovery resolved_issue_numbers must be a list")
        resolved_pairs: list[tuple[str, int]] = []
        for entry in raw_resolved:
            if not isinstance(entry, list) or len(entry) != 2:
                raise ValueError("recovery resolved_issue_numbers entry must be a pair")
            resolved_pairs.append((str(entry[0]), entry[1]))
        return cls(
            old_plan_fingerprint=str(data["old_plan_fingerprint"]),
            new_plan_revision=PlanRevision(str(data["new_plan_revision"])),
            resolved_issue_numbers=tuple(resolved_pairs),
            impact_report=_impact_report_from_dict(data["impact_report"]),
            pr_observations=tuple(
                _pr_obs_from_dict(pr) for pr in data.get("pr_observations", ())
            ),
            schema_version=str(version),
        )


def build_replan_recovery_record(
    *,
    old_plan_fingerprint: str,
    new_plan_revision: PlanRevision | str,
    resolved: Mapping[str, int],
    impact_report: ImpactReport,
    prs: Sequence[PrObservation] = (),
) -> ReplanRecoveryRecord:
    """Create a versioned recovery record containing only audit-required fields."""

    referenced = {
        pr_num for item in impact_report.items for pr_num in item.evidence_pr_numbers
    }
    minimal_prs = tuple(
        PrObservation(
            pr_number=pr.pr_number,
            state=pr.state,
            linked_issue_numbers=pr.linked_issue_numbers,
            head_sha=pr.head_sha,
            merge_commit_oid=pr.merge_commit_oid,
            complete=pr.complete,
        )
        for pr in prs
        if pr.pr_number in referenced
    )
    return ReplanRecoveryRecord(
        old_plan_fingerprint=old_plan_fingerprint,
        new_plan_revision=PlanRevision(str(new_plan_revision)),
        resolved_issue_numbers=tuple(sorted(resolved.items())),
        impact_report=impact_report,
        pr_observations=minimal_prs,
    )


def render_replan_recovery_block(record: ReplanRecoveryRecord) -> str:
    """Render the recovery record as a versioned JSON block marker."""

    encoded = json.dumps(
        record.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return f"{REPLAN_RECOVERY_MARKER}\n```json\n{encoded}\n```"


def parse_replan_recovery_block(body: str) -> ReplanRecoveryRecord | None:
    """Read a recovery record block from a parent Issue body, or return None."""

    if REPLAN_RECOVERY_MARKER not in body:
        return None
    match = _RECOVERY_OPEN_RE.search(body)
    if match is None:
        raise ValueError("replan recovery marker is present without a valid JSON block")
    try:
        payload, end_idx = json.JSONDecoder().raw_decode(body, match.end())
    except json.JSONDecodeError as exc:
        raise ValueError("replan recovery JSON block is invalid") from exc
    if _RECOVERY_CLOSE_RE.match(body, end_idx) is None:
        raise ValueError("replan recovery JSON block is missing its closing fence")
    return ReplanRecoveryRecord.from_dict(payload)


def _verify_recovery_child(
    subtask_id: str,
    issue_number: int,
    expected_rev: PlanRevision,
    preserved_subtask_ids: set[str] | frozenset[str],
    keep_by_id: Mapping[str, int | None],
    child_issues: Sequence[IssueRecord],
    child_numbers: set[int],
) -> None:
    if subtask_id in preserved_subtask_ids:
        if keep_by_id.get(subtask_id) != issue_number:
            raise ValueError(
                f"preserved subtask '{subtask_id}' Issue #{issue_number} "
                "does not match KEEP item in impact report"
            )
        if issue_number not in child_numbers:
            raise ValueError(
                f"preserved subtask '{subtask_id}' Issue #{issue_number} "
                "is absent from child_issues"
            )
        return
    generation = PlanGeneration(expected_rev, subtask_id)
    matches = [issue for issue in child_issues if generation.matches_body(issue.body)]
    if len(matches) != 1 or matches[0].number != issue_number:
        raise ValueError(
            f"generation marker mismatch for subtask '{subtask_id}' "
            f"(expected #{issue_number})"
        )


def verify_replan_recovery(
    record: ReplanRecoveryRecord,
    *,
    expected_old_plan_fingerprint: str,
    expected_new_plan_revision: PlanRevision | str,
    current_manifest: Mapping[str, int],
    preserved_subtask_ids: set[str] | frozenset[str],
    child_issues: Sequence[IssueRecord],
) -> None:
    """Validate recovery metadata, preserved identities, and generation markers."""

    if record.schema_version != REPLAN_RECOVERY_SCHEMA_VERSION:
        raise ValueError("recovery schema_version mismatch")
    if record.old_plan_fingerprint != expected_old_plan_fingerprint:
        raise ValueError("recovery old_plan_fingerprint mismatch")
    expected_rev = PlanRevision(str(expected_new_plan_revision))
    if record.new_plan_revision != expected_rev:
        raise ValueError("recovery new_plan_revision mismatch")
    recorded_map = dict(record.resolved_issue_numbers)
    if dict(current_manifest) != recorded_map:
        raise ValueError(
            "recovery resolved_issue_numbers do not match current manifest"
        )
    expected_new_ids = {
        item.new_id for item in record.impact_report.items if item.new_id is not None
    }
    if set(recorded_map) != expected_new_ids:
        raise ValueError(
            "recovery resolved_issue_numbers do not cover impact report new_id values"
        )
    keep_by_id = {
        item.new_id: item.old_issue_number
        for item in record.impact_report.items
        if item.classification is ImpactClassification.KEEP and item.new_id is not None
    }
    child_numbers = {issue.number for issue in child_issues}
    for subtask_id, issue_number in sorted(recorded_map.items()):
        _verify_recovery_child(
            subtask_id,
            issue_number,
            expected_rev,
            preserved_subtask_ids,
            keep_by_id,
            child_issues,
            child_numbers,
        )


__all__ = [
    "REPLAN_RECOVERY_MARKER",
    "REPLAN_RECOVERY_SCHEMA_VERSION",
    "ReplanRecoveryRecord",
    "build_replan_recovery_record",
    "find_existing_replan_audit",
    "parse_replan_recovery_block",
    "render_replan_audit",
    "render_replan_recovery_block",
    "replan_audit_marker",
    "retirement_marker",
    "verify_replan_recovery",
]
