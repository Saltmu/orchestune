"""L2 pure, deterministic routing decision logic (zero side effects)."""

from __future__ import annotations

from orchestune.routing.contracts import (
    RouteAction,
    RouteDecision,
    RouteObservation,
    RouteRequest,
)


def _decision(
    request: RouteRequest,
    obs: RouteObservation,
    *,
    route: str,
    reason: str,
    action: RouteAction,
    evidence: tuple[str, ...] = (),
    missing: tuple[str, ...] = (),
    requires_confirmation: bool = False,
) -> RouteDecision:
    return RouteDecision(
        intent=request.intent,
        target=obs.target,
        route=route,
        reason=reason,
        evidence=evidence,
        missing=missing,
        requires_confirmation=requires_confirmation,
        next_action=action,
    )


def _stop_confirm(
    request: RouteRequest,
    obs: RouteObservation,
    *,
    route: str,
    reason: str,
    evidence: tuple[str, ...],
    missing: tuple[str, ...],
    action_id: str,
    description: str,
    argv: tuple[str, ...] = (),
) -> RouteDecision:
    return _decision(
        request,
        obs,
        route=route,
        reason=reason,
        evidence=evidence,
        missing=missing,
        requires_confirmation=True,
        action=RouteAction(
            id=action_id,
            argv=argv,
            description=description,
            requires_confirmation=True,
        ),
    )


def _check_ambiguity_or_conflict(
    request: RouteRequest, obs: RouteObservation
) -> RouteDecision | None:
    if request.conflict_reason:
        return _stop_confirm(
            request,
            obs,
            route="clarify_conflict",
            reason=f"Conflicting instructions: {request.conflict_reason}",
            evidence=(f"conflict:{request.conflict_reason}",),
            missing=("clarified_instruction",),
            action_id="ask_clarification",
            description="Ask one concise question to resolve the conflicting instruction.",
        )
    if len(request.candidates) > 1:
        return _stop_confirm(
            request,
            obs,
            route="clarify_target",
            reason="Multiple candidate targets matched the request.",
            evidence=tuple(f"candidate:{item}" for item in request.candidates),
            missing=("unique_target",),
            action_id="ask_clarification",
            description="Present candidate targets and ask which single target to act on.",
        )
    return None


_LOCAL_SUBCOMMANDS: dict[str, str] = {
    "local": "start",
    "local_status": "status",
    "local_resume": "resume",
    "local_result": "result",
}

_LOCAL_DESCRIPTIONS: dict[str, tuple[str, str]] = {
    "local": (
        "Local execution does not require GitHub authentication or repository remotes.",
        "Guide the user into `orchestune local start` without GitHub setup.",
    ),
    "local_status": (
        "Read-only local status check without GitHub or repository mutations.",
        "Inspect local job progress via `orchestune local status` without approving or adopting.",
    ),
    "local_resume": (
        "Local resume delegates job selection and approval to `orchestune local resume` without auto-filling an ID.",
        "Delegate local job selection, confirmation, and resume to `orchestune local resume`.",
    ),
    "local_result": (
        "Read-only local result/diff inspection without approving or adopting.",
        "Inspect local diff and results via `orchestune local result` without recording adoption.",
    ),
}


def _route_local(request: RouteRequest, obs: RouteObservation) -> RouteDecision:
    subcmd = _LOCAL_SUBCOMMANDS[request.intent]
    if request.intent == "local" and request.constraints.parallel:
        if obs.trial_parallel_supported:
            return _decision(
                request,
                obs,
                route="local",
                reason="Local parallel execution without GitHub is supported.",
                evidence=(
                    "intent:local",
                    "constraint:parallel",
                    "trial_parallel:supported",
                ),
                action=RouteAction(
                    id="run_local_parallel",
                    argv=("orchestune", "local", "start", "--parallel"),
                    description="Start parallel local execution without GitHub.",
                ),
            )
        return _stop_confirm(
            request,
            obs,
            route="local",
            reason="Parallel local execution (--parallel, #2441) is not implemented; confirm before running single local execution.",
            evidence=(
                "intent:local",
                "constraint:parallel",
                "trial_parallel:unavailable",
            ),
            missing=("trial_parallel_support",),
            action_id="run_local_start",
            argv=("orchestune", "local", "start"),
            description="Explain --parallel (#2441) is unavailable and ask confirmation before running `orchestune local start`.",
        )
    reason, description = _LOCAL_DESCRIPTIONS[request.intent]
    return _decision(
        request,
        obs,
        route="local",
        reason=reason,
        evidence=(f"intent:{request.intent}",),
        action=RouteAction(
            id=f"run_local_{subcmd}",
            argv=("orchestune", "local", subcmd),
            description=description,
        ),
    )


def _is_read_only_request(request: RouteRequest) -> bool:
    return (
        request.intent in {"status", "local_status", "local_result"}
        or request.constraints.no_changes
    )


def _is_cross_repo_mismatch(obs: RouteObservation) -> bool:
    explicit = obs.target.explicit_repo
    local = obs.target.local_repo
    if explicit is None:
        return False
    return local is None or explicit.lower() != local.lower()


def _check_scope_conflict(
    request: RouteRequest, obs: RouteObservation
) -> RouteDecision | None:
    if request.intent in _LOCAL_SUBCOMMANDS:
        if request.constraints.no_changes and request.intent in {
            "local",
            "local_resume",
        }:
            return _stop_confirm(
                request,
                obs,
                route="clarify_conflict",
                reason="Explicit no-changes constraint conflicts with starting or resuming local execution, which writes local state and workspace files.",
                evidence=(
                    "constraint:no_changes",
                    f"requested_intent:{request.intent}",
                ),
                missing=("clarified_scope",),
                action_id="ask_clarification",
                description="Clarify whether the user wants a read-only local check or to start/resume local execution.",
            )
        return _route_local(request, obs)
    if (
        request.constraints.no_changes
        and request.intent in {"implement", "refine", "resume"}
        and obs.target.issue is None
    ):
        return _stop_confirm(
            request,
            obs,
            route="clarify_conflict",
            reason="Explicit no-changes constraint conflicts with requested mutating intent.",
            evidence=("constraint:no_changes", f"requested_intent:{request.intent}"),
            missing=("clarified_scope",),
            action_id="ask_clarification",
            description="Clarify whether the user wants a read-only check or an actual change.",
        )
    return None


def _check_target_resolution(
    request: RouteRequest, obs: RouteObservation
) -> RouteDecision | None:
    issue_required = request.intent in {"status", "refine", "implement", "resume"}
    if issue_required and obs.target.issue is None:
        return _stop_confirm(
            request,
            obs,
            route="clarify_target",
            reason="Target issue number is missing.",
            evidence=(f"intent:{request.intent}",),
            missing=("issue_number",),
            action_id="ask_clarification",
            description="Ask which Issue number or repository target to operate on.",
        )
    if obs.repo_error is not None:
        candidates = tuple(f"repo_candidate:{c}" for c in obs.repo_candidates)
        return _stop_confirm(
            request,
            obs,
            route="stop_target_unresolved",
            reason=f"Target repository could not be resolved safely ({obs.repo_error}).",
            evidence=(f"repo_error:{obs.repo_error}", *candidates),
            missing=(obs.repo_error,),
            action_id="resolve_target_repo",
            description="Specify `owner/repo#<issue>` explicitly or switch to a checkout with an unambiguous remote.",
        )
    if not _is_read_only_request(request) and _is_cross_repo_mismatch(obs):
        return _stop_confirm(
            request,
            obs,
            route="stop_cross_repo_mismatch",
            reason=(
                f"Explicit target repository '{obs.target.explicit_repo}' differs from "
                f"current checkout '{obs.target.local_repo or 'none'}'."
            ),
            evidence=(
                f"explicit_repo:{obs.target.explicit_repo}",
                f"local_repo:{obs.target.local_repo or 'none'}",
            ),
            missing=("matching_checkout",),
            action_id="switch_checkout",
            description="Switch to a local checkout of the target repository before mutating operations.",
        )
    return None


def _check_auth_and_observation(
    request: RouteRequest, obs: RouteObservation
) -> RouteDecision | None:
    if obs.auth_ok is False:
        return _stop_confirm(
            request,
            obs,
            route="stop_auth_required",
            reason=obs.auth_error or "GitHub authentication is missing or invalid.",
            evidence=("auth:failed",),
            missing=("github_auth",),
            action_id="authenticate_github",
            argv=("gh", "auth", "status"),
            description="Authenticate with `gh auth login` and verify via `orchestune doctor --online`.",
        )
    if obs.issue_fetch_error is not None:
        return _stop_confirm(
            request,
            obs,
            route="stop_observation_failed",
            reason=f"Failed to observe target Issue: {obs.issue_fetch_error}",
            evidence=(f"issue_fetch_error:{obs.issue_fetch_error}",),
            missing=("issue_observation",),
            action_id="inspect_issue_access",
            description="Verify Issue existence, repository slug, and network/token access before retrying.",
        )
    if obs.claim_state == "state_error":
        return _stop_confirm(
            request,
            obs,
            route="stop_observation_failed",
            reason=f"Failed to read local claim state: {obs.claim_error or 'unknown error'}",
            evidence=("claim_state:state_error",),
            missing=("claim_state",),
            action_id="inspect_run_state",
            argv=("orchestune", "status", "--detail"),
            description="Inspect local run_state.json integrity before claiming or resuming.",
        )
    return None


def _route_read_only_status(
    request: RouteRequest, obs: RouteObservation
) -> RouteDecision:
    reason = (
        "Explicit no-changes constraint prevents mutating routes; staying read-only."
        if request.intent != "status"
        else "Read-only status check; no repository or GitHub mutations allowed."
    )
    evidence = [
        f"issue_state:{obs.issue_state or 'unknown'}",
        f"claim_state:{obs.claim_state}",
        *obs.claim_evidence,
    ]
    if request.constraints.no_changes:
        evidence.insert(0, "constraint:no_changes")
    return _decision(
        request,
        obs,
        route="show_status",
        reason=reason,
        evidence=tuple(evidence),
        action=RouteAction(
            id="inspect_status",
            argv=("orchestune", "status", "--detail"),
            description="Report current stage, wait reason, and next read-only or confirmed step.",
        ),
    )


def _route_refine(request: RouteRequest, obs: RouteObservation) -> RouteDecision:
    if obs.issue_state and obs.issue_state.upper() == "CLOSED":
        return _decision(
            request,
            obs,
            route="already_completed",
            reason="Target Issue is already closed.",
            evidence=("issue_state:CLOSED",),
            action=RouteAction(
                id="report_completed",
                description="Report that the Issue is already closed without modifying it.",
            ),
        )
    reason = (
        "Design-only constraint keeps this in refinement without claiming or implementing."
        if request.intent == "implement"
        else "Refinement updates Issue design and acceptance criteria without claiming or running CI/PR."
    )
    return _decision(
        request,
        obs,
        route="refine_issue",
        reason=reason,
        evidence=(
            f"intent:{request.intent}",
            f"issue_state:{obs.issue_state or 'OPEN'}",
        ),
        action=RouteAction(
            id="refine_issue_body",
            description="Inspect Issue body, comments, and related code, then update design and acceptance criteria without claiming.",
        ),
    )


def _route_status_or_refine(
    request: RouteRequest, obs: RouteObservation
) -> RouteDecision | None:
    if _is_read_only_request(request):
        return _route_read_only_status(request, obs)
    if request.intent == "refine" or (
        request.intent == "implement" and request.constraints.design_only
    ):
        return _route_refine(request, obs)
    return None


def _route_own_active_claim(
    request: RouteRequest, obs: RouteObservation
) -> RouteDecision:
    issue_num = obs.target.issue
    if (
        obs.session_valid is True
        and obs.session_dir is not None
        and issue_num is not None
    ):
        return _decision(
            request,
            obs,
            route="workflow_next",
            reason="Verified own active claim and session; resume from the first incomplete stage.",
            evidence=("claim_state:own_active", "session:valid", *obs.claim_evidence),
            action=RouteAction(
                id="workflow_next",
                argv=(
                    "orchestune",
                    "agent",
                    "workflow",
                    "next",
                    "--issue",
                    str(issue_num),
                    "--session-dir",
                    obs.session_dir,
                    "--json",
                ),
                description="Run `orchestune agent workflow next` inside the claimed worktree.",
            ),
        )
    return _stop_confirm(
        request,
        obs,
        route="stop_session_inconsistent",
        reason=obs.session_error
        or "Active claim exists, but its workflow session directory is missing or inconsistent.",
        evidence=("claim_state:own_active", "session:invalid", *obs.claim_evidence),
        missing=("valid_session_dir",),
        action_id="reconcile_session",
        description="Locate or pass `--session-dir` for the active claim worktree before resuming.",
    )


def _route_stopped_claim(request: RouteRequest, obs: RouteObservation) -> RouteDecision:
    issue_num = obs.target.issue
    argv = (
        ("orchestune", "recover", "--issue", str(issue_num), "--json")
        if issue_num is not None
        else ("orchestune", "status", "--detail")
    )
    if obs.recovery_plan_supported:
        plan_argv = (
            ("orchestune", "recover", "--issue", str(issue_num), "--plan", "--json")
            if issue_num is not None
            else ("orchestune", "status", "--detail")
        )
        return _stop_confirm(
            request,
            obs,
            route="recovery_plan_preview",
            reason="Work is stopped; preview the deterministic recovery plan (#2442) and confirm before applying.",
            evidence=(
                "claim_state:stopped",
                "recovery_plan:supported",
                *obs.claim_evidence,
            ),
            missing=(),
            action_id="preview_recovery_plan",
            argv=plan_argv,
            description="Show the recovery plan preview and confirm target and operations before applying.",
        )
    return _stop_confirm(
        request,
        obs,
        route="recovery_preview",
        reason="Work is stopped; inspect status and preview `orchestune recover` before applying.",
        evidence=("claim_state:stopped", "recovery_plan:fallback", *obs.claim_evidence),
        missing=(),
        action_id="preview_recovery",
        argv=argv,
        description="Inspect `orchestune status --detail` and preview `orchestune recover --issue <N>` before applying.",
    )


def _route_non_own_claim(
    request: RouteRequest, obs: RouteObservation
) -> RouteDecision | None:
    if obs.claim_state == "other_active":
        return _decision(
            request,
            obs,
            route="wait_other_worker",
            reason="Another worker holds an active claim on this Issue; do not double-claim.",
            evidence=("claim_state:other_active", *obs.claim_evidence),
            action=RouteAction(
                id="wait_other_worker",
                argv=("orchestune", "status", "--detail"),
                description="Wait for the active worker or inspect status without claiming.",
            ),
        )
    if obs.claim_state == "unknown_owner":
        return _stop_confirm(
            request,
            obs,
            route="confirm_owner",
            reason="An active claim exists, but ownership could not be verified.",
            evidence=("claim_state:unknown_owner", *obs.claim_evidence),
            missing=("verified_claim_owner",),
            action_id="confirm_claim_owner",
            argv=("orchestune", "status", "--detail"),
            description="Confirm claim ownership before resuming or recovering.",
        )
    if obs.claim_state == "stopped":
        return _route_stopped_claim(request, obs)
    return None


def _route_existing_state(
    request: RouteRequest, obs: RouteObservation
) -> RouteDecision | None:
    if obs.issue_state and obs.issue_state.upper() == "CLOSED":
        return _decision(
            request,
            obs,
            route="already_completed",
            reason="Target Issue is already closed; do not re-implement.",
            evidence=("issue_state:CLOSED",),
            action=RouteAction(
                id="report_completed",
                description="Report that the Issue is already closed.",
            ),
        )
    if obs.claim_state == "handed_off":
        return _decision(
            request,
            obs,
            route="already_handed_off",
            reason="Issue is already ready and handed off; do not re-implement or re-send complete.",
            evidence=("claim_state:handed_off", *obs.claim_evidence),
            action=RouteAction(
                id="report_handed_off",
                description="Report that the task is already handed off for integration/review.",
            ),
        )
    if obs.claim_state == "own_active":
        return _route_own_active_claim(request, obs)
    non_own = _route_non_own_claim(request, obs)
    if non_own is not None:
        return non_own
    if request.intent == "resume":
        return _stop_confirm(
            request,
            obs,
            route="stop_nothing_to_resume",
            reason="No active or stopped claim was found to resume.",
            evidence=("claim_state:none",),
            missing=("active_or_stopped_claim",),
            action_id="confirm_new_start",
            description="Confirm whether to start fresh implementation instead of resuming.",
        )
    return None


def _route_workflow_template(
    request: RouteRequest,
    obs: RouteObservation,
    claim_argv: tuple[str, ...],
    wf_evidence: tuple[str, ...],
) -> RouteDecision:
    if obs.workflow_template_placeholders:
        return _stop_confirm(
            request,
            obs,
            route="stop_workflow_incomplete",
            reason="Installed `workflow-template` still contains unfilled placeholders; fill them before claiming.",
            evidence=(
                "workflow:workflow_template",
                "template_placeholders:present",
                *wf_evidence,
            ),
            missing=("workflow_template_placeholders",),
            action_id="configure_workflow_template",
            description="Replace template placeholders (<CI_ENTRYPOINT>, <TEST_COMMAND>, etc.) in workflow-template before claiming.",
        )
    return _decision(
        request,
        obs,
        route="delegate_workflow_template",
        reason="No custom workflow defined; delegate to installed `workflow-template`.",
        evidence=("workflow:workflow_template", *wf_evidence),
        action=RouteAction(
            id="delegate_workflow_template",
            argv=claim_argv,
            skill="workflow-template",
            description="Follow the installed `workflow-template` skill and re-verify claim before mutating.",
        ),
    )


_INSTALL_WORKFLOW_ARGV = (
    "orchestune",
    "skills",
    "install",
    "--target",
    "all",
    "--scope",
    "project",
    "--with-workflow-skill",
)


def _route_workflow_missing_or_merge(
    request: RouteRequest, obs: RouteObservation, wf_evidence: tuple[str, ...]
) -> RouteDecision:
    if obs.workflow_status == "merge_recommended":
        return _decision(
            request,
            obs,
            route="stop_workflow_merge_required",
            reason="Host repository workflow is missing required Orchestune lifecycle steps; merge before claiming.",
            evidence=("workflow:merge_recommended", *wf_evidence),
            missing=obs.workflow_missing or ("orchestune agent complete",),
            requires_confirmation=True,
            action=RouteAction(
                id="merge_workflow_procedures",
                skill="orchestune-readiness",
                description="Merge missing claim/complete procedures into existing discipline docs without overwriting them.",
                requires_confirmation=True,
            ),
        )
    return _stop_confirm(
        request,
        obs,
        route="stop_workflow_missing",
        reason="No host development workflow or `workflow-template` is installed; stop before claiming.",
        evidence=("workflow:missing",),
        missing=("project_workflow_skill",),
        action_id="install_workflow_template",
        argv=_INSTALL_WORKFLOW_ARGV,
        description="Install `workflow-template` or define project workflow instructions before claiming.",
    )


def _route_workflow_delegation(
    request: RouteRequest, obs: RouteObservation
) -> RouteDecision:
    issue_num = obs.target.issue
    claim_argv = (
        ("orchestune", "agent", "claim", str(issue_num), "--json")
        if issue_num is not None
        else ()
    )
    wf_evidence = tuple(f"workflow_target:{t}" for t in obs.workflow_targets)
    if obs.workflow_status == "custom_complete":
        return _decision(
            request,
            obs,
            route="delegate_custom_workflow",
            reason="Host repository defines a complete custom development workflow; delegate to it.",
            evidence=("workflow:custom_complete", *wf_evidence),
            action=RouteAction(
                id="delegate_custom_workflow",
                argv=claim_argv,
                description="Follow the host repository's AGENTS.md / CLAUDE.md / custom workflow skill and re-verify claim before mutating.",
            ),
        )
    if obs.workflow_status == "workflow_template":
        return _route_workflow_template(request, obs, claim_argv, wf_evidence)
    return _route_workflow_missing_or_merge(request, obs, wf_evidence)


def _route_new_start(request: RouteRequest, obs: RouteObservation) -> RouteDecision:
    if request.intent == "plan":
        evidence = ["intent:plan"]
        if request.constraints.parallel:
            evidence.append("constraint:parallel")
        if request.constraints.provision_only:
            evidence.append("constraint:provision_only")
        return _decision(
            request,
            obs,
            route="decompose_plan",
            reason="Un-decomposed large request; draft decomposition plan and obtain structural approval before provision/dispatch.",
            evidence=tuple(evidence),
            requires_confirmation=True,
            action=RouteAction(
                id="run_decomposition",
                skill="orchestune",
                description="Load `references/decomposition.md`, propose subtasks/dependencies/footprints (~3+ independent tasks), and wait for structural approval.",
                requires_confirmation=True,
            ),
        )
    if obs.is_parent_epic and obs.target.issue is not None:
        return _decision(
            request,
            obs,
            route="delegate_worker_pull",
            reason="Target Issue is a parent EPIC; never claim the parent directly—select one eligible child via orchestune-worker.",
            evidence=("parent_epic:true", *obs.parent_evidence),
            action=RouteAction(
                id="claim_next_child_preview",
                argv=(
                    "orchestune",
                    "agent",
                    "claim",
                    "--next",
                    "-p",
                    str(obs.target.issue),
                    "--json",
                ),
                skill="orchestune-worker",
                description="Use `orchestune-worker` to dry-run and claim one eligible child issue, then delegate inside its worktree.",
            ),
        )
    return _route_workflow_delegation(request, obs)


def decide_route(request: RouteRequest, observation: RouteObservation) -> RouteDecision:
    """Pure, deterministic routing decision from structured input and observation."""
    for stage in (
        _check_ambiguity_or_conflict,
        _check_scope_conflict,
        _check_target_resolution,
        _check_auth_and_observation,
        _route_status_or_refine,
        _route_existing_state,
    ):
        decision = stage(request, observation)
        if decision is not None:
            return decision
    return _route_new_start(request, observation)
