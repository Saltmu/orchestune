"""Unit tests for pure, deterministic routing decisions (`orchestune.routing.decide`)."""

from __future__ import annotations

import json

import pytest

from orchestune.routing.contracts import (
    RouteConstraints,
    RouteObservation,
    RouteRequest,
    RouteTarget,
)
from orchestune.routing.decide import decide_route


def _target(
    *,
    repo: str | None = "org/repo",
    issue: int | None = 123,
    explicit_repo: str | None = None,
    local_repo: str | None = "org/repo",
) -> RouteTarget:
    return RouteTarget(
        repo=repo,
        issue=issue,
        explicit_repo=explicit_repo,
        local_repo=local_repo,
        worktree_root="/repo",
        primary_root="/repo",
        checkout_root="/repo",
    )


def _obs(**kwargs: object) -> RouteObservation:
    defaults: dict[str, object] = {
        "target": _target(),
        "auth_ok": True,
        "issue_state": "OPEN",
        "claim_state": "none",
        "workflow_status": "custom_complete",
        "workflow_targets": ("AGENTS.md",),
    }
    defaults.update(kwargs)
    return RouteObservation(**defaults)  # type: ignore[arg-type]


class TestUsageExamplesMatrix:
    """All usage-example rows (including JA/EN paraphrases and constraints)."""

    def test_status_read_only_never_mutates_or_claims(self) -> None:
        req = RouteRequest(intent="status", issue=123)
        dec = decide_route(req, _obs())
        assert dec.route == "show_status"
        assert dec.requires_confirmation is False
        assert dec.next_action.id == "inspect_status"
        assert "claim" not in " ".join(dec.next_action.argv)

    def test_refine_updates_design_only_without_claim_or_pr(self) -> None:
        req = RouteRequest(intent="refine", issue=123)
        dec = decide_route(req, _obs())
        assert dec.route == "refine_issue"
        assert dec.requires_confirmation is False
        assert dec.next_action.id == "refine_issue_body"
        assert dec.next_action.argv == ()

    def test_implement_with_design_only_stays_in_refine(self) -> None:
        # Covers paraphrases like "#123 を設計のみで進めて" / "#123 まだ実装しないで"
        req = RouteRequest(
            intent="implement",
            issue=123,
            constraints=RouteConstraints(design_only=True),
        )
        dec = decide_route(req, _obs())
        assert dec.route == "refine_issue"
        assert dec.next_action.id == "refine_issue_body"

    def test_implement_with_no_changes_stays_read_only(self) -> None:
        req = RouteRequest(
            intent="implement",
            issue=123,
            constraints=RouteConstraints(no_changes=True),
        )
        dec = decide_route(req, _obs())
        assert dec.route == "show_status"
        assert "constraint:no_changes" in dec.evidence

    def test_same_issue_distinct_routes_for_status_refine_implement(self) -> None:
        obs = _obs()
        d_status = decide_route(RouteRequest(intent="status", issue=123), obs)
        d_refine = decide_route(RouteRequest(intent="refine", issue=123), obs)
        d_impl = decide_route(RouteRequest(intent="implement", issue=123), obs)
        assert {d_status.route, d_refine.route, d_impl.route} == {
            "show_status",
            "refine_issue",
            "delegate_custom_workflow",
        }

    def test_implement_parent_epic_delegates_to_worker_pull(self) -> None:
        req = RouteRequest(intent="implement", issue=123)
        obs = _obs(is_parent_epic=True, parent_evidence=("epic_title_and_marker",))
        dec = decide_route(req, obs)
        assert dec.route == "delegate_worker_pull"
        assert dec.next_action.skill == "orchestune-worker"
        assert dec.next_action.argv == (
            "orchestune",
            "agent",
            "claim",
            "--next",
            "-p",
            "123",
            "--json",
        )

    def test_plan_parallel_requires_confirmation_before_provision_dispatch(
        self,
    ) -> None:
        req = RouteRequest(
            intent="plan",
            constraints=RouteConstraints(parallel=True),
        )
        obs = _obs(target=_target(issue=None))
        dec = decide_route(req, obs)
        assert dec.route == "decompose_plan"
        assert dec.requires_confirmation is True
        assert dec.next_action.skill == "orchestune"
        assert "constraint:parallel" in dec.evidence

    def test_plan_provision_only_records_constraint(self) -> None:
        req = RouteRequest(
            intent="plan",
            constraints=RouteConstraints(provision_only=True),
        )
        obs = _obs(target=_target(issue=None))
        dec = decide_route(req, obs)
        assert dec.route == "decompose_plan"
        assert dec.requires_confirmation is True
        assert "constraint:provision_only" in dec.evidence

    def test_resume_own_active_with_valid_session_routes_to_workflow_next(self) -> None:
        req = RouteRequest(intent="resume", issue=123)
        obs = _obs(
            claim_state="own_active",
            claim_evidence=("owner_kind:interactive", "marker:verified"),
            session_dir="/repo/.orchestune/tmp/task-123-abc",
            session_valid=True,
        )
        dec = decide_route(req, obs)
        assert dec.route == "workflow_next"
        assert dec.requires_confirmation is False
        assert dec.next_action.argv == (
            "orchestune",
            "agent",
            "workflow",
            "next",
            "--issue",
            "123",
            "--session-dir",
            "/repo/.orchestune/tmp/task-123-abc",
            "--json",
        )

    def test_resume_stopped_uses_recovery_plan_when_supported_else_fallback(
        self,
    ) -> None:
        req = RouteRequest(intent="resume", issue=123)
        dec_plan = decide_route(
            req, _obs(claim_state="stopped", recovery_plan_supported=True)
        )
        assert dec_plan.route == "recovery_plan_preview"
        assert dec_plan.requires_confirmation is True
        assert dec_plan.next_action.argv == (
            "orchestune",
            "recover",
            "--issue",
            "123",
            "--plan",
            "--json",
        )

        dec_fb = decide_route(
            req, _obs(claim_state="stopped", recovery_plan_supported=False)
        )
        assert dec_fb.route == "recovery_preview"
        assert dec_fb.requires_confirmation is True
        assert dec_fb.next_action.argv == (
            "orchestune",
            "recover",
            "--issue",
            "123",
            "--json",
        )

    def test_local_does_not_require_github_or_repo(self) -> None:
        obs = RouteObservation(
            target=RouteTarget(),
            repo_error="not_a_git_repository",
            auth_ok=False,
            trial_parallel_supported=False,
        )
        dec = decide_route(RouteRequest(intent="local"), obs)
        assert dec.route == "local"
        assert dec.requires_confirmation is False
        assert dec.next_action.argv == ("orchestune", "local", "start")

    def test_local_parallel_supported_vs_degraded(self) -> None:
        req = RouteRequest(intent="local", constraints=RouteConstraints(parallel=True))
        dec_ok = decide_route(
            req, RouteObservation(target=RouteTarget(), trial_parallel_supported=True)
        )
        assert dec_ok.route == "local"
        assert dec_ok.requires_confirmation is False
        assert dec_ok.next_action.argv == ("orchestune", "local", "start", "--parallel")

        dec_no = decide_route(
            req, RouteObservation(target=RouteTarget(), trial_parallel_supported=False)
        )
        assert dec_no.route == "local"
        assert dec_no.requires_confirmation is True
        assert "trial_parallel_support" in dec_no.missing
        assert dec_no.next_action.argv == ("orchestune", "local", "start")

    @pytest.mark.parametrize(
        ("intent", "expected_subcommand"),
        [
            ("local_status", "status"),
            ("local_result", "result"),
        ],
    )
    def test_local_read_only_intents_never_adopt_or_approve(
        self, intent: str, expected_subcommand: str
    ) -> None:
        obs = RouteObservation(target=RouteTarget(), auth_ok=False)
        for no_changes in (False, True):
            req = RouteRequest(
                intent=intent,  # type: ignore[arg-type]
                constraints=RouteConstraints(no_changes=no_changes),
            )
            dec = decide_route(req, obs)
            assert dec.route == "local"
            assert dec.requires_confirmation is False
            assert dec.next_action.argv == ("orchestune", "local", expected_subcommand)
            assert "--decision" not in dec.next_action.argv
            assert "--approve-plan" not in dec.next_action.argv

    def test_local_resume_delegates_selection_without_autofilling_id(self) -> None:
        dec = decide_route(
            RouteRequest(intent="local_resume"),
            RouteObservation(target=RouteTarget(), auth_ok=False),
        )
        assert dec.route == "local"
        assert dec.requires_confirmation is False
        assert dec.next_action.argv == ("orchestune", "local", "resume")

        dec_multi = decide_route(
            RouteRequest(intent="local_resume", candidates=("job-1", "job-2")),
            RouteObservation(target=RouteTarget(), auth_ok=False),
        )
        assert dec_multi.route == "clarify_target"
        assert dec_multi.requires_confirmation is True
        assert "unique_target" in dec_multi.missing
        assert dec_multi.next_action.argv == ()


class TestSafetyGuardsAndPrecedence:
    def test_determinism_identical_inputs_yield_identical_json(self) -> None:
        req = RouteRequest(intent="implement", issue=123)
        obs = _obs()
        first = json.dumps(decide_route(req, obs).to_dict(), sort_keys=True)
        second = json.dumps(decide_route(req, obs).to_dict(), sort_keys=True)
        assert first == second

    def test_prevents_reimplementation_for_closed_and_handed_off(self) -> None:
        req = RouteRequest(intent="implement", issue=123)
        assert (
            decide_route(req, _obs(issue_state="CLOSED")).route == "already_completed"
        )
        assert (
            decide_route(req, _obs(claim_state="handed_off")).route
            == "already_handed_off"
        )

    def test_prevents_double_claim_against_other_worker(self) -> None:
        dec = decide_route(
            RouteRequest(intent="implement", issue=123),
            _obs(claim_state="other_active", claim_evidence=("live_pid:999",)),
        )
        assert dec.route == "wait_other_worker"
        assert dec.requires_confirmation is False

    def test_conflict_and_multi_candidate_stop_first(self) -> None:
        dec_conflict = decide_route(
            RouteRequest(
                intent="implement", issue=123, conflict_reason="deploy vs no_changes"
            ),
            _obs(),
        )
        assert dec_conflict.route == "clarify_conflict"
        assert dec_conflict.requires_confirmation is True

        dec_multi = decide_route(
            RouteRequest(intent="implement", candidates=("#10", "#11")),
            _obs(target=_target(issue=None)),
        )
        assert dec_multi.route == "clarify_target"
        assert "unique_target" in dec_multi.missing

    def test_auth_observation_session_and_owner_errors_stop_with_missing(self) -> None:
        req = RouteRequest(intent="implement", issue=123)
        d_auth = decide_route(req, _obs(auth_ok=False, auth_error="not logged in"))
        assert d_auth.route == "stop_auth_required"
        assert "github_auth" in d_auth.missing

        d_fetch = decide_route(req, _obs(issue_fetch_error="HTTP 404"))
        assert d_fetch.route == "stop_observation_failed"
        assert "issue_observation" in d_fetch.missing

        d_state = decide_route(
            req, _obs(claim_state="state_error", claim_error="corrupt")
        )
        assert d_state.route == "stop_observation_failed"
        assert "claim_state" in d_state.missing

        d_owner = decide_route(req, _obs(claim_state="unknown_owner"))
        assert d_owner.route == "confirm_owner"
        assert "verified_claim_owner" in d_owner.missing

        d_sess = decide_route(
            req,
            _obs(
                claim_state="own_active", session_valid=False, session_error="missing"
            ),
        )
        assert d_sess.route == "stop_session_inconsistent"
        assert "valid_session_dir" in d_sess.missing

    @pytest.mark.parametrize(
        ("wf_status", "placeholders", "expected_route", "expected_confirm"),
        [
            ("custom_complete", False, "delegate_custom_workflow", False),
            ("workflow_template", False, "delegate_workflow_template", False),
            ("workflow_template", True, "stop_workflow_incomplete", True),
            ("merge_recommended", False, "stop_workflow_merge_required", True),
            ("missing", False, "stop_workflow_missing", True),
        ],
    )
    def test_host_workflow_delegation_states(
        self,
        wf_status: str,
        placeholders: bool,
        expected_route: str,
        expected_confirm: bool,
    ) -> None:
        dec = decide_route(
            RouteRequest(intent="implement", issue=123),
            _obs(
                workflow_status=wf_status, workflow_template_placeholders=placeholders
            ),
        )
        assert dec.route == expected_route
        assert dec.requires_confirmation is expected_confirm


@pytest.mark.parametrize("intent", ["local", "local_resume"])
def test_mutating_local_with_no_changes_constraint_stops_for_clarification(
    intent: str,
) -> None:
    req = RouteRequest(
        intent=intent,  # type: ignore[arg-type]
        constraints=RouteConstraints(no_changes=True),
    )
    decision = decide_route(
        req, _obs(target=_target(issue=None, repo=None, local_repo=None))
    )
    assert decision.route == "clarify_conflict"
    assert decision.requires_confirmation is True
    assert "constraint:no_changes" in decision.evidence
    assert f"requested_intent:{intent}" in decision.evidence


def test_mixed_explicit_local_and_github_write_stops_without_executing() -> None:
    req = RouteRequest(
        intent="local",
        conflict_reason="explicit local execution mixed with GitHub write request",
    )
    decision = decide_route(
        req, _obs(target=_target(issue=None, repo=None, local_repo=None))
    )
    assert decision.route == "clarify_conflict"
    assert decision.requires_confirmation is True
    assert decision.next_action.argv == ()
