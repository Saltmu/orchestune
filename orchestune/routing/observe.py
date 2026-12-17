"""L2 read-only state observer for unified agent routing."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from orchestune.claim.local_identity import (
    caller_claim_id,
    registered_claim_path,
    validate_local_claim,
)
from orchestune.claim.workspace import (
    ClaimWorkspace,
    repository_identities_equal,
    resolve_claim_workspace,
)
from orchestune.forge import (
    ForgeAuthError,
    ForgeError,
    ForgeGraphQLUnavailableError,
    GitHubForge,
    RelationshipUnavailableError,
)
from orchestune.forge.issues import ForgeUnsupportedIssueFieldsError
from orchestune.infra.process_utils import is_process_alive
from orchestune.installer.workflow_detection import detect_project_workflow
from orchestune.issue_parsing import find_children_by_parent, is_epic_issue
from orchestune.labels import StatusLabel
from orchestune.ledger.run_state import ActiveWorktree, load_run_state_readonly
from orchestune.local import contracts as local_trial_contracts
from orchestune.models import IssueRecord
from orchestune.recovery import contracts as recovery_contracts
from orchestune.routing.connector_observation import (
    ConnectorObservationError,
    ValidatedConnectorObservation,
    load_connector_observation_file,
    validate_connector_observation,
)
from orchestune.routing.contracts import (
    ClaimState,
    ConnectorFallbackReason,
    ObservationCompleteness,
    ObservationSource,
    RouteObservation,
    RouteRequest,
    RouteTarget,
)
from orchestune.routing.target_resolution import resolve_target

_STOPPED_LABELS = frozenset({StatusLabel.BLOCKED, StatusLabel.BLOCKED_HUMAN_REVIEW})


@dataclass(frozen=True, slots=True)
class _ClaimObservation:
    state: ClaimState = "none"
    evidence: tuple[str, ...] = ()
    error: str | None = None
    worktree_path: str | None = None
    session_dir: str | None = None
    session_valid: bool | None = None
    session_error: str | None = None


@dataclass(frozen=True, slots=True)
class _WorkflowObservation:
    status: str | None = None
    targets: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    template_placeholders: bool = False


@dataclass(frozen=True, slots=True)
class _Capabilities:
    recovery_plan: bool
    trial_parallel: bool


@dataclass(frozen=True, slots=True)
class _ObservationMeta:
    source: ObservationSource = "none"
    completeness: ObservationCompleteness | None = None
    gaps: tuple[str, ...] = ()
    fallback_reason: ConnectorFallbackReason | None = None


_DEFAULT_META = _ObservationMeta()
_DEFAULT_GH_META = _ObservationMeta(source="gh", completeness="complete")


class _ConnectorReadOnlyForge:
    """Read-only adapter exposing validated connector children to parent detection."""

    def __init__(self, observation: ValidatedConnectorObservation) -> None:
        self._observation = observation

    def list_sub_issues(self, _parent_issue_number: int | str) -> list[IssueRecord]:
        return list(self._observation.sub_issues)

    def find_issues_by_parent_metadata(
        self, _parent_issue_number: int | str
    ) -> list[IssueRecord]:
        return list(self._observation.metadata_children)


def _allowlist_fallback_reason(error: Exception) -> ConnectorFallbackReason | None:
    if isinstance(error, ForgeAuthError):
        if error.reason == "gh_missing":
            return "gh_missing"
        if error.reason == "gh_unauthenticated":
            return "gh_unauthenticated"
        return None
    if isinstance(error, ForgeUnsupportedIssueFieldsError):
        return "gh_unsupported_issue_fields"
    return None


def _has_connector_input(
    request: RouteRequest, connector_observation: Mapping[str, Any] | None
) -> bool:
    return (
        connector_observation is not None
        or request.connector_observation_path is not None
    )


def _resolve_capabilities(
    recovery_plan_supported: bool | None,
    trial_parallel_supported: bool | None,
) -> _Capabilities:
    rec = (
        bool(
            getattr(recovery_contracts, "RECOVERY_PLAN_SUPPORTED", False)
            or importlib.util.find_spec("orchestune.recovery.plan_service") is not None
        )
        if recovery_plan_supported is None
        else recovery_plan_supported
    )
    trial_par = (
        bool(getattr(local_trial_contracts, "PARALLEL_TRIAL_SUPPORTED", False))
        if trial_parallel_supported is None
        else trial_parallel_supported
    )
    return _Capabilities(recovery_plan=rec, trial_parallel=trial_par)


def _observe_workflow(
    primary_root: str | None, extra_skills_roots: Sequence[Path]
) -> _WorkflowObservation:
    if primary_root is None:
        return _WorkflowObservation()
    detection = detect_project_workflow(
        Path(primary_root), extra_skills_roots=extra_skills_roots
    )
    return _WorkflowObservation(
        status=detection.status,
        targets=(
            *detection.discipline_files,
            *detection.custom_skills,
            *detection.workflow_templates,
        ),
        missing=detection.missing_procedures,
        template_placeholders=detection.template_has_placeholders,
    )


def _detect_parent_epic(
    issue: IssueRecord, forge: Any
) -> tuple[bool, tuple[str, ...], str | None]:
    evidence: list[str] = []
    if is_epic_issue(issue):
        evidence.append("parent_marker_and_epic_title")
    try:
        discovery = find_children_by_parent(forge, issue.number)
    except (
        RelationshipUnavailableError,
        ForgeGraphQLUnavailableError,
        ForgeError,
        subprocess.SubprocessError,
        OSError,
    ) as error:
        if evidence:
            return True, tuple(evidence), None
        return (
            False,
            (),
            f"failed to observe parent/sub-issue relationships for #{issue.number}: {error}",
        )
    if discovery.issues:
        evidence.append(f"sub_issues:{len(discovery.issues)}")
    return bool(evidence), tuple(evidence), None


def _validate_session_dir(
    explicit_session: Path | None,
    worktree_path: Path | None,
    issue_number: int,
) -> tuple[str | None, bool, str | None]:
    if explicit_session is not None:
        if not explicit_session.is_dir():
            return None, False, f"session directory not found: {explicit_session}"
        if not (explicit_session / "implementation-plan.md").is_file():
            return (
                explicit_session.as_posix(),
                False,
                f"implementation-plan.md missing in session dir: {explicit_session}",
            )
        return explicit_session.as_posix(), True, None

    if worktree_path is None:
        return None, False, "claim worktree path is absent"
    tmp_root = worktree_path / ".orchestune" / "tmp"
    if not tmp_root.is_dir():
        return None, False, "no .orchestune/tmp session directory in claimed worktree"
    candidates = sorted(
        p
        for p in tmp_root.glob(f"task-{issue_number}-*")
        if p.is_dir() and (p / "implementation-plan.md").is_file()
    )
    if len(candidates) == 1:
        return candidates[0].as_posix(), True, None
    if not candidates:
        return (
            None,
            False,
            f"no task-{issue_number} session directory with implementation-plan.md",
        )
    return None, False, f"multiple task-{issue_number} session directories found"


def _classify_process_or_label(
    active: ActiveWorktree, labels: set[str], wt_str: str | None
) -> _ClaimObservation | None:
    if active.completion.completion_handoff_ready or (
        StatusLabel.DONE in labels and active.completion.completion_id
    ):
        return _ClaimObservation(
            state="handed_off",
            evidence=("local_claim:handed_off",),
            worktree_path=wt_str,
        )
    if labels & _STOPPED_LABELS:
        return _ClaimObservation(
            state="stopped", evidence=("issue_label:blocked",), worktree_path=wt_str
        )
    if active.launch.pid is not None:
        if is_process_alive(active.launch.pid):
            return _ClaimObservation(
                state="other_active",
                evidence=(f"live_pid:{active.launch.pid}",),
                worktree_path=wt_str,
            )
        return _ClaimObservation(
            state="stopped",
            evidence=(f"dead_pid:{active.launch.pid}",),
            worktree_path=wt_str,
        )
    if active.launch.external_id:
        return _ClaimObservation(
            state="other_active",
            evidence=("external_execution:active",),
            worktree_path=wt_str,
        )
    return None


def _classify_active_claim(
    active: ActiveWorktree,
    workspace: ClaimWorkspace,
    issue: IssueRecord,
    explicit_session: Path | None,
) -> _ClaimObservation:
    wt_path = registered_claim_path(active, workspace.run_state_path)
    wt_str = wt_path.as_posix() if active.core.worktree_path else None
    early = _classify_process_or_label(active, set(issue.labels), wt_str)
    if early is not None:
        return early

    if active.claim.owner_kind == "interactive" and active.core.worktree_path:
        try:
            caller_id = caller_claim_id(workspace.repository_root)
            validate_local_claim(
                active,
                caller_id,
                cwd=workspace.repository_root,
                state_path=workspace.run_state_path,
            )
        except (ValueError, subprocess.CalledProcessError, OSError, RuntimeError):
            caller_owned = False
        else:
            caller_owned = True
        if caller_owned:
            sess_dir, sess_ok, sess_err = _validate_session_dir(
                explicit_session,
                wt_path,
                issue.number,
            )
            return _ClaimObservation(
                state="own_active",
                evidence=("owner_kind:interactive", "marker:verified"),
                worktree_path=wt_str,
                session_dir=sess_dir,
                session_valid=sess_ok,
                session_error=sess_err,
            )
    return _ClaimObservation(
        state="unknown_owner",
        evidence=("local_claim:unverified_owner",),
        worktree_path=wt_str,
    )


def _classify_remote_only_labels(issue: IssueRecord) -> _ClaimObservation:
    labels = set(issue.labels)
    if labels & _STOPPED_LABELS:
        return _ClaimObservation(state="stopped", evidence=("issue_label:blocked",))
    if StatusLabel.DONE in labels:
        return _ClaimObservation(state="handed_off", evidence=("issue_label:ready",))
    if StatusLabel.IN_PROGRESS in labels:
        return _ClaimObservation(
            state="unknown_owner", evidence=("issue_label:in_progress_no_local_claim",)
        )
    return _ClaimObservation(state="none")


def _observe_claim(
    cwd: Path,
    target: RouteTarget,
    issue: IssueRecord,
    explicit_session: Path | None,
) -> _ClaimObservation:
    same_repo = (
        target.local_repo is not None
        and target.repo is not None
        and target.local_repo.lower() == target.repo.lower()
    )
    if not same_repo or target.primary_root is None:
        return _classify_remote_only_labels(issue)
    try:
        workspace = resolve_claim_workspace(cwd)
    except (subprocess.CalledProcessError, OSError, ValueError, RuntimeError):
        return _classify_remote_only_labels(issue)
    if not workspace.run_state_path.exists():
        return _classify_remote_only_labels(issue)
    try:
        run_state = load_run_state_readonly(workspace.run_state_path)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        return _ClaimObservation(state="state_error", error=str(error))

    active = run_state.active_worktrees.get(str(issue.number))
    if active is None or not repository_identities_equal(
        workspace.repository_identity, active.claim.repository_id
    ):
        return _classify_remote_only_labels(issue)
    return _classify_active_claim(active, workspace, issue, explicit_session)


def _is_cross_repo(target: RouteTarget) -> bool:
    if target.explicit_repo is None:
        return False
    return (
        target.local_repo is None
        or target.explicit_repo.lower() != target.local_repo.lower()
    )


def _base_observation(
    target: RouteTarget,
    wf: _WorkflowObservation,
    caps: _Capabilities,
    *,
    auth_ok: bool | None = None,
    auth_error: str | None = None,
    issue_fetch_error: str | None = None,
    meta: _ObservationMeta = _DEFAULT_META,
) -> RouteObservation:
    return RouteObservation(
        target=target,
        auth_ok=auth_ok,
        auth_error=auth_error,
        issue_fetch_error=issue_fetch_error,
        workflow_status=wf.status,
        workflow_targets=wf.targets,
        workflow_missing=wf.missing,
        workflow_template_placeholders=wf.template_placeholders,
        recovery_plan_supported=caps.recovery_plan,
        trial_parallel_supported=caps.trial_parallel,
        observation_source=meta.source,
        observation_completeness=meta.completeness,
        observation_gaps=meta.gaps,
        fallback_reason=meta.fallback_reason,
    )


def _load_validated_connector(
    request: RouteRequest,
    target: RouteTarget,
    connector_observation: Mapping[str, Any] | None,
) -> ValidatedConnectorObservation:
    assert target.issue is not None
    if connector_observation is None and request.connector_observation_path is None:
        raise ConnectorObservationError(
            "connector observation input is missing",
            completeness="incomplete",
            gaps=("connector_observation_missing",),
        )
    raw = (
        connector_observation
        if connector_observation is not None
        else load_connector_observation_file(request.connector_observation_path)  # type: ignore[arg-type]
    )
    return validate_connector_observation(
        raw, expected_repo=target.repo, expected_issue=target.issue
    )


def _observe_via_connector(
    request: RouteRequest,
    cwd: Path,
    target: RouteTarget,
    wf: _WorkflowObservation,
    caps: _Capabilities,
    *,
    connector_observation: Mapping[str, Any] | None,
    fallback_reason: ConnectorFallbackReason | None = None,
) -> RouteObservation:
    try:
        validated = _load_validated_connector(request, target, connector_observation)
    except ConnectorObservationError as error:
        return _base_observation(
            target,
            wf,
            caps,
            issue_fetch_error=str(error),
            meta=_ObservationMeta(
                source="connector",
                completeness=error.completeness,
                gaps=error.gaps,
                fallback_reason=fallback_reason,
            ),
        )
    return _finalize_issue_observation(
        request,
        cwd,
        target,
        validated.issue,
        _ConnectorReadOnlyForge(validated),
        wf,
        caps,
        meta=_ObservationMeta(
            source="connector",
            completeness=validated.completeness,
            gaps=validated.gaps,
            fallback_reason=fallback_reason,
        ),
    )


def _finalize_issue_observation(
    request: RouteRequest,
    cwd: Path,
    target: RouteTarget,
    issue: IssueRecord,
    forge: Any,
    wf: _WorkflowObservation,
    caps: _Capabilities,
    *,
    meta: _ObservationMeta,
) -> RouteObservation:
    is_parent, parent_ev, parent_err = _detect_parent_epic(issue, forge)
    if parent_err is not None:
        return _base_observation(
            target,
            wf,
            caps,
            auth_ok=True,
            issue_fetch_error=parent_err,
            meta=_ObservationMeta(
                source=meta.source,
                completeness="failed",
                fallback_reason=meta.fallback_reason,
            ),
        )
    claim = _observe_claim(cwd, target, issue, request.session_dir)
    return _build_full_observation(
        target, issue, is_parent, parent_ev, claim, wf, caps, meta=meta
    )


def _gh_failure_observation(
    target: RouteTarget,
    wf: _WorkflowObservation,
    caps: _Capabilities,
    *,
    error: Exception,
    auth_ok: bool,
    reason: ConnectorFallbackReason | None,
) -> RouteObservation:
    comp: ObservationCompleteness = (
        "unsupported" if reason == "gh_unsupported_issue_fields" else "failed"
    )
    if not auth_ok:
        return _base_observation(
            target,
            wf,
            caps,
            auth_ok=False,
            auth_error=str(error),
            meta=_ObservationMeta(
                source="gh", completeness="failed", fallback_reason=reason
            ),
        )
    return _base_observation(
        target,
        wf,
        caps,
        auth_ok=True,
        issue_fetch_error=str(error),
        meta=_ObservationMeta(source="gh", completeness=comp, fallback_reason=reason),
    )


def _handle_gh_error(
    request: RouteRequest,
    cwd: Path,
    target: RouteTarget,
    wf: _WorkflowObservation,
    caps: _Capabilities,
    *,
    error: Exception,
    auth_ok: bool,
    allow_fallback: bool,
    connector_observation: Mapping[str, Any] | None,
) -> RouteObservation:
    reason = _allowlist_fallback_reason(error)
    if allow_fallback and reason is not None:
        return _observe_via_connector(
            request,
            cwd,
            target,
            wf,
            caps,
            connector_observation=connector_observation,
            fallback_reason=reason,
        )
    return _gh_failure_observation(
        target, wf, caps, error=error, auth_ok=auth_ok, reason=reason
    )


def _observe_issue_state(
    request: RouteRequest,
    cwd: Path,
    target: RouteTarget,
    wf: _WorkflowObservation,
    caps: _Capabilities,
    forge: Any,
    connector_observation: Mapping[str, Any] | None = None,
) -> RouteObservation:
    assert target.issue is not None
    if request.backend == "connector":
        return _observe_via_connector(
            request, cwd, target, wf, caps, connector_observation=connector_observation
        )
    allow_fb = request.backend == "auto" and _has_connector_input(
        request, connector_observation
    )
    active_forge = forge or GitHubForge(repo=target.repo, cwd=target.checkout_root)
    return _observe_via_gh(
        request, cwd, target, wf, caps, active_forge, allow_fb, connector_observation
    )


def _observe_via_gh(
    request: RouteRequest,
    cwd: Path,
    target: RouteTarget,
    wf: _WorkflowObservation,
    caps: _Capabilities,
    active_forge: Any,
    allow_fallback: bool,
    connector_observation: Mapping[str, Any] | None,
) -> RouteObservation:
    assert target.issue is not None
    auth_ok = False
    try:
        active_forge.check_auth()
        auth_ok = True
        issue: IssueRecord | None = active_forge.get_issue(target.issue)
    except (
        ForgeAuthError,
        ForgeError,
        subprocess.SubprocessError,
        OSError,
        ValueError,
    ) as error:
        return _handle_gh_error(
            request,
            cwd,
            target,
            wf,
            caps,
            error=error,
            auth_ok=auth_ok,
            allow_fallback=allow_fallback,
            connector_observation=connector_observation,
        )
    if issue is None:
        return _base_observation(
            target,
            wf,
            caps,
            auth_ok=True,
            issue_fetch_error=f"Issue #{target.issue} not found",
            meta=_ObservationMeta(source="gh", completeness="failed"),
        )
    return _finalize_issue_observation(
        request, cwd, target, issue, active_forge, wf, caps, meta=_DEFAULT_GH_META
    )


def _build_full_observation(
    target: RouteTarget,
    issue: IssueRecord,
    is_parent: bool,
    parent_ev: tuple[str, ...],
    claim: _ClaimObservation,
    wf: _WorkflowObservation,
    caps: _Capabilities,
    *,
    meta: _ObservationMeta = _DEFAULT_GH_META,
) -> RouteObservation:
    return RouteObservation(
        target=target,
        auth_ok=True,
        issue_state=issue.state,
        issue_labels=tuple(issue.labels),
        is_parent_epic=is_parent,
        parent_evidence=parent_ev,
        claim_state=claim.state,
        claim_evidence=claim.evidence,
        claim_error=claim.error,
        claim_worktree_path=claim.worktree_path,
        session_dir=claim.session_dir,
        session_valid=claim.session_valid,
        session_error=claim.session_error,
        workflow_status=wf.status,
        workflow_targets=wf.targets,
        workflow_missing=wf.missing,
        workflow_template_placeholders=wf.template_placeholders,
        recovery_plan_supported=caps.recovery_plan,
        trial_parallel_supported=caps.trial_parallel,
        observation_source=meta.source,
        observation_completeness=meta.completeness,
        observation_gaps=meta.gaps,
        fallback_reason=meta.fallback_reason,
    )


def _partial_observation(
    target: RouteTarget,
    caps: _Capabilities,
    *,
    wf: _WorkflowObservation | None = None,
    repo_error: str | None = None,
    repo_candidates: tuple[str, ...] = (),
) -> RouteObservation:
    return RouteObservation(
        target=target,
        repo_error=repo_error,
        repo_candidates=repo_candidates,
        workflow_status=wf.status if wf else "unknown",
        workflow_targets=wf.targets if wf else (),
        workflow_missing=wf.missing if wf else (),
        workflow_template_placeholders=wf.template_placeholders if wf else False,
        recovery_plan_supported=caps.recovery_plan,
        trial_parallel_supported=caps.trial_parallel,
    )


def observe_route_state(
    request: RouteRequest,
    *,
    forge: Any = None,
    connector_observation: Mapping[str, Any] | None = None,
    extra_skills_roots: Sequence[Path] = (),
    recovery_plan_supported: bool | None = None,
    trial_parallel_supported: bool | None = None,
) -> RouteObservation:
    """Collect read-only repository, GitHub, claim, and workflow observations."""
    cwd = (request.cwd or Path.cwd()).resolve()
    resolution = resolve_target(
        cwd=cwd, issue_ref=request.issue_ref, issue=request.issue, repo=request.repo
    )
    caps = _resolve_capabilities(recovery_plan_supported, trial_parallel_supported)
    if request.intent in {"local", "local_status", "local_resume", "local_result"}:
        return _partial_observation(resolution.target, caps)
    if resolution.error is not None:
        return _partial_observation(
            resolution.target,
            caps,
            repo_error=resolution.error,
            repo_candidates=resolution.candidates,
        )
    read_only = request.intent == "status" or request.constraints.no_changes
    if not read_only and _is_cross_repo(resolution.target):
        return _partial_observation(resolution.target, caps)
    checkout = resolution.target.checkout_root or resolution.target.primary_root
    wf = _observe_workflow(checkout, extra_skills_roots)
    if resolution.target.issue is None:
        return _partial_observation(resolution.target, caps, wf=wf)
    return _observe_issue_state(
        request,
        cwd,
        resolution.target,
        wf,
        caps,
        forge,
        connector_observation=connector_observation,
    )
