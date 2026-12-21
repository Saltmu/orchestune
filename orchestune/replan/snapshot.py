"""Read-only observation of the state required for a replan preview."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, replace
from typing import Literal, Protocol

import yaml

from orchestune.dag.models import (
    ISSUE_SOURCE_ADOPTED,
    ISSUE_SOURCE_DERIVED,
    SubTask,
)
from orchestune.dag.parsing import reject_retired_model_tier
from orchestune.issue_parsing import (
    decomposition_plan_from_parent_body,
    find_children_by_parent,
    parse_footprint_block,
)
from orchestune.labels import STATUS_LABEL_PREFIX
from orchestune.models import IssueRecord, PrRecord
from orchestune.pr_link_notice import extract_issue_numbers_from_pr
from orchestune.provisioning.adoption import extract_adopted_footprint_yaml
from orchestune.provisioning.body_parsing import (
    extract_adopted_subtask_marker,
    parse_adopted_subtask_issue_body,
    parse_subtask_issue_body,
)
from orchestune.replan.impact_models import (
    ClaimObservation,
    ImpactEvidence,
    OldSubtaskObservation,
    PrObservation,
)
from orchestune.replan.models import ReplanPlan, RetirementCandidate

_PLAN_MARKER_RE = re.compile(
    r"<!--\s*orchestune:decomposition-plan\s*-->\s*```yaml\s.*?```",
    re.DOTALL,
)
_ACCEPTANCE_HEADING_RE = re.compile(
    r"^(#{1,6})\s*(?:受入条件|受け入れ基準|Acceptance Criteria)\b.*$",
    re.IGNORECASE,
)
_HEADING_RE = re.compile(r"^(#{1,6})\s+")
REPLAN_PR_LIST_LIMIT = 2_000


class ReplanSnapshotForge(Protocol):
    """The deliberately read-only Forge surface used by preview collection."""

    def get_issue(self, issue_number: int) -> IssueRecord | None: ...

    def list_sub_issues(self, parent_issue_number: int) -> list[IssueRecord]: ...

    def list_prs(self, state: str = "open", **kwargs: object) -> list[PrRecord]: ...


class ClaimReader(Protocol):
    """Read-only claim/lease reader injected for impact-analysis snapshots."""

    def read_claims(
        self, issue_numbers: tuple[int, ...]
    ) -> tuple[ClaimObservation, ...]: ...


def _stable_fingerprint(value: object) -> str:
    payload = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _extract_parent_requirements(body: str) -> tuple[tuple[str, ...], bool]:
    """Extract requirement lines under acceptance-criteria headings, excluding plan YAML."""
    stripped = _PLAN_MARKER_RE.sub("", _normalize_newlines(body))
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
            text = following.strip()
            if text:
                collected.append(text)
        return tuple(collected), True
    return (), False


def _old_candidates(parent: IssueRecord) -> tuple[RetirementCandidate, ...]:
    plan = decomposition_plan_from_parent_body(parent.body)
    if plan is None or not isinstance(plan.get("subtasks"), list):
        raise ValueError("parent Issue does not contain a valid decomposition plan")
    candidates: list[RetirementCandidate] = []
    for entry in plan["subtasks"]:
        if isinstance(entry, dict):
            reject_retired_model_tier(entry.get("model_tier"))
        if not isinstance(entry, dict) or "issue_number" not in entry:
            continue
        try:
            subtask_id = entry["id"]
            if not isinstance(subtask_id, str):
                raise ValueError("subtask ID must be a string")
            candidates.append(RetirementCandidate(subtask_id, entry["issue_number"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(
                "parent decomposition plan has an invalid old subtask"
            ) from exc
    if len({item.issue_number for item in candidates}) != len(candidates):
        raise ValueError("parent decomposition plan duplicates an old Issue number")
    return tuple(sorted(candidates, key=lambda item: item.subtask_id))


def _body_subtask_id(issue: IssueRecord) -> str | None:
    """Read a Footprint subtask ID without treating malformed text as a match."""
    value = parse_footprint_block(issue.body)
    raw_id = value.get("subtask_id") if isinstance(value, dict) else None
    return raw_id if isinstance(raw_id, str) and raw_id.strip() else None


def _issue_fingerprint_record(issue: IssueRecord) -> dict[str, object]:
    return {
        "number": issue.number,
        "title": issue.title,
        "body": issue.body,
        "labels": sorted(issue.labels),
        "state": issue.state,
        "parent": issue.parent.get("number") if issue.parent is not None else None,
        "blocked_by": sorted(issue.blocked_by),
    }


@dataclass(frozen=True)
class ReplanSnapshot:
    """Immutable observation; it contains no mutation capability."""

    parent_issue: IssueRecord
    parent_plan_fingerprint: str
    retirement_candidates: tuple[RetirementCandidate, ...]
    old_issues: tuple[IssueRecord, ...]
    child_issues: tuple[IssueRecord, ...]
    merged_closing_issue_numbers: tuple[int, ...]
    conflicts: tuple[str, ...] = ()
    retirement_comments: tuple[tuple[int, tuple[str, ...]], ...] = ()
    parent_comments: tuple[str, ...] = ()
    parent_requirements_fingerprint: str = ""
    open_prs: tuple[PrObservation, ...] = ()
    active_claims: tuple[ClaimObservation, ...] = ()
    impact_evidence: ImpactEvidence | None = None
    old_plan: ReplanPlan | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "retirement_candidates",
            tuple(sorted(self.retirement_candidates, key=lambda item: item.subtask_id)),
        )
        object.__setattr__(
            self, "old_issues", tuple(sorted(self.old_issues, key=lambda i: i.number))
        )
        object.__setattr__(
            self,
            "child_issues",
            tuple(sorted(self.child_issues, key=lambda i: i.number)),
        )
        object.__setattr__(
            self,
            "merged_closing_issue_numbers",
            tuple(sorted(set(self.merged_closing_issue_numbers))),
        )
        object.__setattr__(self, "conflicts", tuple(sorted(set(self.conflicts))))
        object.__setattr__(
            self,
            "retirement_comments",
            tuple(
                sorted(
                    (number, tuple(sorted(set(comments))))
                    for number, comments in self.retirement_comments
                )
            ),
        )
        object.__setattr__(
            self, "parent_comments", tuple(sorted(set(self.parent_comments)))
        )
        object.__setattr__(
            self, "open_prs", tuple(sorted(self.open_prs, key=lambda p: p.pr_number))
        )
        object.__setattr__(
            self,
            "active_claims",
            tuple(
                sorted(
                    self.active_claims,
                    key=lambda c: (c.issue_number, c.source, c.claim_id or ""),
                )
            ),
        )

    def comments_for(self, issue_number: int) -> tuple[str, ...]:
        return dict(self.retirement_comments).get(issue_number, ())

    def state_fingerprint(self) -> dict[str, object]:
        """Return the complete normalized state that guards preview confirmation."""
        return {
            "parent_number": self.parent_issue.number,
            "parent_plan": self.parent_plan_fingerprint,
            "parent_requirements": self.parent_requirements_fingerprint,
            "old": [_issue_fingerprint_record(issue) for issue in self.old_issues],
            "children": [
                _issue_fingerprint_record(issue) for issue in self.child_issues
            ],
            "merged_closing": self.merged_closing_issue_numbers,
            "open_prs": [pr.to_dict() for pr in self.open_prs],
            "evidence_prs": (
                [pr.to_dict() for pr in self.impact_evidence.prs]
                if self.impact_evidence is not None
                and self.impact_evidence.prs is not None
                else []
            ),
            "active_claims": [claim.to_dict() for claim in self.active_claims],
            "conflicts": self.conflicts,
            "retirement_comments": self.retirement_comments,
            "parent_comments": tuple(
                c for c in self.parent_comments if "<!-- orchestune:replan" in c
            ),
        }


def _comment_bodies(forge: ReplanSnapshotForge, issue_number: int) -> tuple[str, ...]:
    list_comments = getattr(forge, "list_comments", None)
    if not callable(list_comments):
        return ()
    try:
        comments = list_comments(issue_number)
    except NotImplementedError:
        return ()
    return tuple(
        str(comment.get("body", ""))
        for comment in comments
        if isinstance(comment, dict)
    )


def _old_issues_and_conflicts(
    forge: ReplanSnapshotForge,
    candidates: tuple[RetirementCandidate, ...],
    children: tuple[IssueRecord, ...],
    *,
    fetch_detached: bool,
) -> tuple[tuple[IssueRecord, ...], tuple[str, ...]]:
    by_number = {issue.number: issue for issue in children}
    conflicts: list[str] = []
    old_list: list[IssueRecord] = []
    for candidate in candidates:
        issue = by_number.get(candidate.issue_number)
        if issue is None and fetch_detached:
            issue = forge.get_issue(candidate.issue_number)
            if issue is None:
                conflicts.append(
                    f"old Issue #{candidate.issue_number} could not be fetched"
                )
        if issue is None:
            continue
        old_list.append(issue)
        body_id = _body_subtask_id(issue)
        if body_id is not None and body_id != candidate.subtask_id:
            conflicts.append(
                f"old Issue #{issue.number} declares subtask_id {body_id!r}, expected {candidate.subtask_id!r}"
            )
    return tuple(old_list), tuple(conflicts)


def _to_pr_observation(
    pr: PrRecord, target_numbers: set[int]
) -> tuple[PrObservation | None, list[str]]:
    linked = tuple(
        sorted({n for n in extract_issue_numbers_from_pr(pr) if n in target_numbers})
    )
    if not linked:
        return None, []
    conflicts: list[str] = []
    is_open = pr.state.lower() == "open"
    head_sha = pr.head_sha.strip() or None
    if is_open and head_sha is None:
        conflicts.append(f"open PR #{pr.number} is missing head_sha")
    # Forge paginates changed files only for open PRs; a non-open PR
    # returning 100 paths may be truncated at the first page.
    maybe_truncated_merged = (
        pr.state.lower() in {"merged", "closed"} and len(pr.changed_files) >= 100
    )
    complete = (
        not pr.is_files_truncated
        and pr.closing_references_known
        and not maybe_truncated_merged
    )
    if not complete:
        conflicts.append(f"PR #{pr.number} observation is incomplete")
    obs = PrObservation(
        pr_number=pr.number,
        state=pr.state.lower(),
        linked_issue_numbers=linked,
        head_sha=head_sha,
        merge_commit_oid=pr.merge_commit_oid.strip() or None,
        changed_files=pr.changed_files,
        complete=complete,
    )
    return obs, conflicts


def _collect_claims(
    claim_reader: ClaimReader | None,
    target_numbers: tuple[int, ...],
) -> tuple[tuple[ClaimObservation, ...] | None, list[str], list[str]]:
    if claim_reader is None:
        return None, ["claim_reader_missing"], ["claim reader was not provided"]
    try:
        raw = tuple(claim_reader.read_claims(target_numbers))
    except Exception as exc:  # noqa: BLE001 - preserve read error without returning fake empty
        err = f"claim_read_failed:{type(exc).__name__}"
        return None, [err], [f"claim read failed: {exc}"]
    return raw, [], []


def _resolve_old_entry_issue_source(
    entry: dict[object, object],
) -> tuple[Literal["derived", "adopted"] | None, str | None]:
    raw_source = entry.get("issue_source")
    if raw_source is None:
        return ISSUE_SOURCE_DERIVED, None
    if raw_source == ISSUE_SOURCE_DERIVED:
        return ISSUE_SOURCE_DERIVED, None
    if raw_source == ISSUE_SOURCE_ADOPTED:
        return ISSUE_SOURCE_ADOPTED, None
    return None, f"invalid_issue_source:{entry['id']}"


def _raw_footprint_for_issue(body: str, *, adopted: bool) -> dict[object, object]:
    if adopted:
        raw_yaml = extract_adopted_footprint_yaml(body)
        if raw_yaml is None:
            return {}
        try:
            data = yaml.safe_load(raw_yaml)
        except yaml.YAMLError:
            return {}
        return dict(data) if isinstance(data, dict) else {}
    fp = parse_footprint_block(body)
    return dict(fp) if isinstance(fp, dict) else {}


def _parse_adopted_issue_override(
    issue: IssueRecord,
    expected_subtask_id: str,
    expected_parent_number: int | None,
) -> tuple[dict[str, object], dict[object, object], str | None]:
    try:
        parsed = parse_adopted_subtask_issue_body(issue.title, issue.body)
    except (ValueError, yaml.YAMLError):
        return {}, {}, f"subtask_body_parse_failed:{issue.number}"
    if parsed.get("subtask_id") != expected_subtask_id:
        return {}, {}, f"adopted_identity_mismatch:{issue.number}"
    if (
        expected_parent_number is not None
        and parsed.get("parent_issue_number") != expected_parent_number
    ):
        return {}, {}, f"adopted_identity_mismatch:{issue.number}"
    return dict(parsed), _raw_footprint_for_issue(issue.body, adopted=True), None


def _parse_issue_override(
    issue: IssueRecord | None,
    template: str | None,
    *,
    issue_source: str,
    expected_subtask_id: str,
    expected_parent_number: int | None,
) -> tuple[dict[str, object], dict[object, object], str | None, bool]:
    if issue is None:
        return {}, {}, None, False
    try:
        marker = extract_adopted_subtask_marker(issue.body)
    except ValueError:
        return {}, {}, f"subtask_body_parse_failed:{issue.number}", True
    if issue_source == ISSUE_SOURCE_ADOPTED:
        if marker is None:
            return {}, {}, f"issue_source_marker_mismatch:{issue.number}", True
        parsed, raw_fp, err = _parse_adopted_issue_override(
            issue, expected_subtask_id, expected_parent_number
        )
        return parsed, raw_fp, err, err is not None
    if marker is not None:
        return {}, {}, f"issue_source_marker_mismatch:{issue.number}", True
    raw_fp = _raw_footprint_for_issue(issue.body, adopted=False)
    fallback = ({str(k): v for k, v in raw_fp.items()}, raw_fp)
    if template is None:
        return (*fallback, f"subtask_body_parse_failed:{issue.number}", False)
    try:
        parsed_derived = parse_subtask_issue_body(template, issue.title, issue.body)
        return dict(parsed_derived), raw_fp, None, False
    except ValueError:
        return (*fallback, f"subtask_body_parse_failed:{issue.number}", False)


def _as_text_tuple(value: object) -> tuple[str, ...]:
    if isinstance(value, list | tuple):
        return tuple(str(item) for item in value)
    return ()


def _parse_old_writes_shared_contract(
    entry: dict[object, object],
    raw_fp: dict[object, object],
) -> tuple[bool, bool, str | None]:
    entry_id = entry["id"]
    raw_parent = entry.get("writes_shared_contract")
    if raw_parent is not None and not isinstance(raw_parent, bool):
        return False, False, f"invalid_writes_shared_contract:{entry_id}"
    has_child = "writes_shared_contract" in raw_fp
    raw_child = raw_fp.get("writes_shared_contract")
    if has_child and not isinstance(raw_child, bool):
        return False, False, f"invalid_writes_shared_contract:{entry_id}"
    if isinstance(raw_parent, bool) and has_child:
        if raw_parent is not raw_child:
            return False, False, f"writes_shared_contract_mismatch:{entry_id}"
        return raw_parent, True, None
    if isinstance(raw_parent, bool):
        return raw_parent, True, None
    if has_child:
        return bool(raw_child), bool(raw_child), None
    return False, False, None


def _reconcile_optional_str_field(
    entry: dict[object, object],
    raw_fp: dict[object, object],
    field_name: str,
) -> tuple[str | None, str | None]:
    entry_id = entry["id"]
    has_parent = field_name in entry
    parent_val = entry.get(field_name)
    has_child = field_name in raw_fp
    child_val = raw_fp.get(field_name)
    if (has_parent and parent_val is not None and not isinstance(parent_val, str)) or (
        has_child and child_val is not None and not isinstance(child_val, str)
    ):
        return None, f"invalid_{field_name}:{entry_id}"
    if has_parent and has_child:
        if parent_val != child_val:
            return None, f"{field_name}_mismatch:{entry_id}"
        return parent_val if isinstance(parent_val, str) else None, None
    selected = parent_val if has_parent else child_val
    return selected if isinstance(selected, str) else None, None


def _reconcile_old_entry(
    entry: dict[object, object],
    parsed: dict[str, object],
    raw_fp: dict[object, object],
) -> tuple[str, str | None, str | None, str | None]:
    error = None
    if "depends_on" in entry and "depends_on" in parsed:
        if set(_as_text_tuple(entry.get("depends_on"))) != set(
            _as_text_tuple(parsed.get("depends_on"))
        ):
            error = f"depends_on_mismatch:{entry['id']}"
    contract, contract_err = _reconcile_optional_str_field(
        entry, raw_fp, "shared_contract"
    )
    exec_profile, profile_err = _reconcile_optional_str_field(
        entry, raw_fp, "execution_profile"
    )
    overview = str(entry.get("overview") or parsed.get("overview", ""))
    if overview.strip() == "特になし":
        overview = ""
    return overview, contract, exec_profile, error or contract_err or profile_err


def _assemble_old_subtask(
    entry: dict[object, object],
    parsed: dict[str, object],
    *,
    overview: str,
    contract: str | None,
    exec_profile: str | None,
    writes_sc: bool,
    writes_sc_explicit: bool,
    issue_num: int | None,
    issue_source: Literal["derived", "adopted"],
) -> SubTask:
    return SubTask(
        id=str(entry["id"]),
        description=str(entry.get("description") or parsed.get("description", "")),
        footprint=_as_text_tuple(entry.get("footprint") or parsed.get("footprint")),
        symbols=_as_text_tuple(entry.get("symbols") or parsed.get("symbols")),
        depends_on=_as_text_tuple(entry.get("depends_on") or parsed.get("depends_on")),
        risk=bool(entry.get("risk", False)),
        risk_reasons=_as_text_tuple(entry.get("risk_reasons")),
        priority=str(entry.get("priority", "medium")),
        overview=overview,
        acceptance_criteria=_as_text_tuple(
            entry.get("acceptance_criteria") or parsed.get("acceptance_criteria")
        ),
        proposed_changes=_as_text_tuple(
            entry.get("proposed_changes") or parsed.get("proposed_changes")
        ),
        verification_plan=_as_text_tuple(
            entry.get("verification_plan") or parsed.get("verification_plan")
        ),
        shared_contract=str(contract) if contract is not None else None,
        writes_shared_contract=writes_sc,
        writes_shared_contract_explicit=writes_sc_explicit,
        issue_number=issue_num,
        execution_profile=str(exec_profile) if exec_profile is not None else None,
        issue_source=issue_source,
    )


def _resolve_old_subtask_target(
    entry: dict[object, object],
    by_number: dict[int, IssueRecord],
) -> tuple[
    Literal["derived", "adopted"] | None, int | None, IssueRecord | None, str | None
]:
    issue_source, source_err = _resolve_old_entry_issue_source(entry)
    if source_err is not None or issue_source is None:
        return None, None, None, source_err
    raw_num = entry.get("issue_number")
    issue_num = (
        raw_num if isinstance(raw_num, int) and not isinstance(raw_num, bool) else None
    )
    issue = by_number.get(issue_num) if issue_num is not None else None
    if issue_source == ISSUE_SOURCE_ADOPTED:
        if issue_num is None:
            return None, None, None, f"missing_adopted_issue_number:{entry['id']}"
        if issue is None:
            return None, issue_num, None, f"missing_old_issue:{issue_num}"
    return issue_source, issue_num, issue, None


def _build_old_subtask(
    entry: dict[object, object],
    by_number: dict[int, IssueRecord],
    template: str | None,
    *,
    expected_parent_number: int | None = None,
) -> tuple[SubTask | None, str | None]:
    issue_source, issue_num, issue, target_err = _resolve_old_subtask_target(
        entry, by_number
    )
    if target_err is not None or issue_source is None:
        return None, target_err
    parsed, raw_fp, parse_err, is_evidence_err = _parse_issue_override(
        issue,
        template,
        issue_source=issue_source,
        expected_subtask_id=str(entry["id"]),
        expected_parent_number=expected_parent_number,
    )
    if is_evidence_err:
        return None, parse_err
    if "acceptance_criteria" in entry:
        error: str | None = None
    elif issue is None and issue_num is not None:
        error = f"missing_old_issue:{issue_num}"
    else:
        error = parse_err
    writes_sc, writes_sc_explicit, wsc_err = _parse_old_writes_shared_contract(
        entry, raw_fp
    )
    overview, contract, exec_profile, reconcile_err = _reconcile_old_entry(
        entry, parsed, raw_fp
    )
    error = wsc_err or error or reconcile_err
    if error is not None:
        return None, error
    return (
        _assemble_old_subtask(
            entry,
            parsed,
            overview=overview,
            contract=contract,
            exec_profile=exec_profile,
            writes_sc=writes_sc,
            writes_sc_explicit=writes_sc_explicit,
            issue_num=issue_num,
            issue_source=issue_source,
        ),
        None,
    )


def _reconstruct_old_plan(
    before_body: str,
    old_issues: tuple[IssueRecord, ...],
    template: str | None,
    *,
    target_parent_number: int | None = None,
) -> tuple[ReplanPlan | None, str | None]:
    raw_plan = decomposition_plan_from_parent_body(before_body)
    if raw_plan is None or not isinstance(raw_plan.get("subtasks"), list):
        return None, "missing_before_parent_plan"
    parent_num = raw_plan.get("parent_issue_number")
    expected_parent = (
        target_parent_number
        if target_parent_number is not None
        else (
            parent_num
            if isinstance(parent_num, int) and not isinstance(parent_num, bool)
            else None
        )
    )
    by_number = {issue.number: issue for issue in old_issues}
    subtasks: list[SubTask] = []
    for entry in raw_plan["subtasks"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            return None, "invalid_before_parent_subtask"
        subtask, error = _build_old_subtask(
            entry, by_number, template, expected_parent_number=expected_parent
        )
        if subtask is None or error is not None:
            return None, error
        subtasks.append(subtask)
    parent_num = raw_plan.get("parent_issue_number")
    source = raw_plan.get("parent_issue_source")
    return (
        ReplanPlan(
            title=str(raw_plan.get("title", "")),
            parent_issue_number=parent_num if isinstance(parent_num, int) else None,
            parent_issue_source=str(source) if source is not None else None,
            subtasks=tuple(subtasks),
        ),
        None,
    )


def list_replan_prs(
    forge: ReplanSnapshotForge,
    state: str,
    *,
    include_files: bool = False,
    paginate_files: bool = False,
) -> tuple[list[PrRecord], str | None]:
    """Fetch PRs up to the replan limit and report a conflict if truncated."""
    kwargs: dict[str, object] = {"limit": REPLAN_PR_LIST_LIMIT}
    if include_files:
        kwargs["include_files"] = True
    if paginate_files:
        kwargs["paginate_files"] = True
    prs = forge.list_prs(state=state, **kwargs)
    conflict = (
        f"pr_list_limit_reached:{state}:{REPLAN_PR_LIST_LIMIT}"
        if len(prs) >= REPLAN_PR_LIST_LIMIT
        else None
    )
    return prs, conflict


def _collect_pr_observations(
    forge: ReplanSnapshotForge, merged_prs: list[PrRecord], target_set: set[int]
) -> tuple[tuple[PrObservation, ...], tuple[PrObservation, ...], list[str]]:
    del merged_prs
    open_obs: list[PrObservation] = []
    all_obs: list[PrObservation] = []
    conflicts: list[str] = []
    open_prs, open_limit = list_replan_prs(
        forge, "open", include_files=True, paginate_files=True
    )
    if open_limit is not None:
        conflicts.append(open_limit)
    for pr in open_prs:
        obs, pr_conflicts = _to_pr_observation(pr, target_set)
        if obs is not None:
            open_obs.append(obs)
            all_obs.append(obs)
            conflicts.extend(pr_conflicts)
    seen = {obs.pr_number for obs in all_obs}
    for state in ("merged", "closed"):
        prs, limit_conflict = list_replan_prs(
            forge, state, include_files=True, paginate_files=True
        )
        if limit_conflict is not None:
            conflicts.append(limit_conflict)
        for pr in prs:
            if pr.number in seen:
                continue
            obs, pr_conflicts = _to_pr_observation(pr, target_set)
            if obs is not None:
                seen.add(pr.number)
                all_obs.append(obs)
                conflicts.extend(pr_conflicts)
    return tuple(open_obs), tuple(all_obs), conflicts


def _build_old_subtask_observations(
    candidates: tuple[RetirementCandidate, ...],
    old_issues: tuple[IssueRecord, ...],
) -> tuple[OldSubtaskObservation, ...]:
    by_number = {i.number: i for i in old_issues}
    return tuple(
        OldSubtaskObservation(
            subtask_id=c.subtask_id,
            issue_number=c.issue_number,
            state=issue.state,
            status_labels=tuple(
                label for label in issue.labels if label.startswith(STATUS_LABEL_PREFIX)
            ),
            dependency_issue_numbers=tuple(sorted(set(issue.blocked_by))),
        )
        for c in candidates
        if (issue := by_number.get(c.issue_number)) is not None
    )


def _check_before_parent_number(
    old_plan: ReplanPlan | None, parent_number: int, missing_reason: str | None
) -> list[str]:
    result = [missing_reason] if missing_reason is not None else []
    if (
        old_plan is not None
        and old_plan.parent_issue_number is not None
        and old_plan.parent_issue_number != parent_number
    ):
        result.append(
            f"before_parent_issue_number {old_plan.parent_issue_number} != {parent_number}"
        )
    return result


def _before_manifest_candidates(before_body: str) -> tuple[RetirementCandidate, ...]:
    raw_plan = decomposition_plan_from_parent_body(before_body)
    if raw_plan is None or not isinstance(raw_plan.get("subtasks"), list):
        return ()
    found: list[RetirementCandidate] = []
    for entry in raw_plan["subtasks"]:
        if (
            isinstance(entry, dict)
            and isinstance(entry.get("id"), str)
            and isinstance(entry.get("issue_number"), int)
            and not isinstance(entry.get("issue_number"), bool)
            and entry["issue_number"] > 0
        ):
            found.append(RetirementCandidate(entry["id"], entry["issue_number"]))
    return tuple(sorted(found, key=lambda item: (item.subtask_id, item.issue_number)))


def _resolve_evidence_scope(
    before_parent_body: str,
    candidates: tuple[RetirementCandidate, ...],
    target_numbers: tuple[int, ...],
) -> tuple[tuple[RetirementCandidate, ...], tuple[int, ...], list[str]]:
    before_cands = _before_manifest_candidates(before_parent_body)
    conflicts: list[str] = []
    if before_cands and {(c.subtask_id, c.issue_number) for c in before_cands} != {
        (c.subtask_id, c.issue_number) for c in candidates
    }:
        conflicts.append("before_parent_manifest_mismatch")
    scope_cands = before_cands or candidates
    scope_numbers = tuple(
        sorted(set(target_numbers) | {c.issue_number for c in scope_cands})
    )
    return scope_cands, scope_numbers, conflicts


def _extract_both_requirements(
    before_parent_body: str, parent_body: str
) -> tuple[tuple[str, ...], tuple[str, ...], list[str]]:
    before_reqs, before_ok = _extract_parent_requirements(before_parent_body)
    after_reqs, after_ok = _extract_parent_requirements(parent_body)
    conflicts = [
        name
        for name, ok in (
            ("before_parent_requirements_heading_missing", before_ok),
            ("after_parent_requirements_heading_missing", after_ok),
        )
        if not ok
    ]
    return before_reqs, after_reqs, conflicts


def _collect_impact_evidence(
    forge: ReplanSnapshotForge,
    parent: IssueRecord,
    candidates: tuple[RetirementCandidate, ...],
    old_issues: tuple[IssueRecord, ...],
    merged_prs: list[PrRecord],
    target_numbers: tuple[int, ...],
    before_parent_body: str,
    claim_reader: ClaimReader | None,
    subtask_template: str | None,
) -> tuple[
    ImpactEvidence,
    ReplanPlan | None,
    tuple[PrObservation, ...],
    tuple[ClaimObservation, ...],
    list[str],
]:
    before_reqs, after_reqs, conflicts = _extract_both_requirements(
        before_parent_body, parent.body
    )
    scope_cands, scope_numbers, scope_conflicts = _resolve_evidence_scope(
        before_parent_body, candidates, target_numbers
    )
    conflicts.extend(scope_conflicts)
    open_obs, all_pr_obs, pr_conflicts = _collect_pr_observations(
        forge, merged_prs, set(scope_numbers)
    )
    claims, errors, claim_conflicts = _collect_claims(claim_reader, scope_numbers)
    old_plan, missing_reason = _reconstruct_old_plan(
        before_parent_body,
        old_issues,
        subtask_template,
        target_parent_number=parent.number,
    )
    conflicts.extend(
        pr_conflicts
        + claim_conflicts
        + _check_before_parent_number(old_plan, parent.number, missing_reason)
    )
    evidence = ImpactEvidence(
        before_reqs,
        after_reqs,
        _build_old_subtask_observations(scope_cands, old_issues),
        tuple((c.subtask_id, c.issue_number) for c in scope_cands),
        all_pr_obs,
        claims,
        tuple(errors),
        missing_reason,
    )
    return evidence, old_plan, open_obs, claims or (), conflicts


def _requirements_fingerprint(parent_body: str, before_parent_body: str | None) -> str:
    after_reqs, _ = _extract_parent_requirements(parent_body)
    if before_parent_body is None:
        return _stable_fingerprint(
            {"body_sha": _stable_fingerprint(parent_body), "reqs": after_reqs}
        )
    before_reqs, _ = _extract_parent_requirements(before_parent_body)
    return _stable_fingerprint(
        {
            "before_body_sha": _stable_fingerprint(before_parent_body),
            "after_body_sha": _stable_fingerprint(parent_body),
            "before_reqs": before_reqs,
            "after_reqs": after_reqs,
        }
    )


def _merged_closing_numbers(
    merged: list[PrRecord], old_numbers: set[int]
) -> tuple[int, ...]:
    return tuple(
        sorted(
            {
                n
                for pr in merged
                for n in extract_issue_numbers_from_pr(pr)
                if n in old_numbers
            }
        )
    )


def _collect_comments(
    forge: ReplanSnapshotForge,
    parent_issue_number: int,
    candidates: tuple[RetirementCandidate, ...],
) -> tuple[tuple[tuple[int, tuple[str, ...]], ...], tuple[str, ...]]:
    retirement = tuple(
        (c.issue_number, _comment_bodies(forge, c.issue_number)) for c in candidates
    )
    parent = tuple(
        c
        for c in _comment_bodies(forge, parent_issue_number)
        if "<!-- orchestune:replan" in c
    )
    return retirement, parent


def _optional_evidence(
    forge: ReplanSnapshotForge,
    parent: IssueRecord,
    candidates: tuple[RetirementCandidate, ...],
    old_issues: tuple[IssueRecord, ...],
    children: tuple[IssueRecord, ...],
    merged: list[PrRecord],
    before_parent_body: str | None,
    claim_reader: ClaimReader | None,
    subtask_template: str | None,
) -> tuple[
    ImpactEvidence | None,
    ReplanPlan | None,
    tuple[PrObservation, ...],
    tuple[ClaimObservation, ...],
    list[str],
]:
    if before_parent_body is None:
        return None, None, (), (), []
    target_nums = tuple(
        sorted({c.issue_number for c in candidates} | {c.number for c in children})
    )
    return _collect_impact_evidence(
        forge,
        parent,
        candidates,
        old_issues,
        merged,
        target_nums,
        before_parent_body,
        claim_reader,
        subtask_template,
    )


def _with_conflict_errors(
    evidence: ImpactEvidence | None, conflicts: tuple[str, ...]
) -> ImpactEvidence | None:
    if evidence is None or not conflicts:
        return evidence
    existing = set(evidence.observation_errors)
    trimmed = tuple(
        c.strip() for c in conflicts if c.strip() and c.strip() not in existing
    )
    if not trimmed:
        return evidence
    return replace(
        evidence, observation_errors=(*evidence.observation_errors, *trimmed)
    )


def _join_conflicts(
    base: tuple[str, ...], extra: list[str], limit_conflict: str | None
) -> tuple[str, ...]:
    return (*base, *extra, *((limit_conflict,) if limit_conflict else ()))


def collect_replan_snapshot(
    forge: ReplanSnapshotForge,
    parent_issue_number: int,
    *,
    before_parent_body: str | None = None,
    claim_reader: ClaimReader | None = None,
    subtask_template: str | None = None,
) -> ReplanSnapshot:
    """Collect replan inputs through read-only Forge calls, failing closed on drift."""
    parent = forge.get_issue(parent_issue_number)
    if parent is None:
        raise ValueError(f"parent Issue #{parent_issue_number} was not found")
    candidates = _old_candidates(parent)
    children = tuple(find_children_by_parent(forge, parent_issue_number).issues)  # type: ignore[arg-type]
    old_issues, base_conflicts = _old_issues_and_conflicts(
        forge, candidates, children, fetch_detached=before_parent_body is not None
    )
    merged, merged_limit = list_replan_prs(forge, "merged")
    ev, old_plan, open_prs, claims, ev_conflicts = _optional_evidence(
        forge,
        parent,
        candidates,
        old_issues,
        children,
        merged,
        before_parent_body,
        claim_reader,
        subtask_template,
    )
    all_conflicts = _join_conflicts(base_conflicts, ev_conflicts, merged_limit)
    ret_comments, parent_comments = _collect_comments(
        forge, parent_issue_number, candidates
    )
    return ReplanSnapshot(
        parent,
        _stable_fingerprint(decomposition_plan_from_parent_body(parent.body)),
        candidates,
        old_issues,
        children,
        _merged_closing_numbers(merged, {c.issue_number for c in candidates}),
        all_conflicts,
        ret_comments,
        parent_comments,
        parent_requirements_fingerprint=_requirements_fingerprint(
            parent.body, before_parent_body
        ),
        open_prs=open_prs,
        active_claims=claims,
        impact_evidence=_with_conflict_errors(ev, all_conflicts),
        old_plan=old_plan,
    )


__all__ = [
    "ClaimReader",
    "REPLAN_PR_LIST_LIMIT",
    "ReplanSnapshot",
    "ReplanSnapshotForge",
    "collect_replan_snapshot",
    "list_replan_prs",
]
