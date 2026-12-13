"""Unit and integration tests for structured recovery plan preview and apply (#2442)."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import orchestune.parent_status as parent_status
import orchestune.recovery.plan_service as plan_service
from orchestune.infra.cli_output import make_output
from orchestune.issue_parsing import ChildDiscoveryResult
from orchestune.ledger.active_codec import encode_active_worktree
from orchestune.models import IssueRecord, PrRecord
from orchestune.monitor import main as monitor_main
from orchestune.ownership_contracts import CompleteStage
from orchestune.recovery.cli import main as recover_main
from orchestune.recovery.plan_builder import (
    build_recovery_plan,
    format_recovery_plan_human,
)
from orchestune.recovery.plan_contracts import (
    RecoveryPlanInput,
    RecoveryPlanOutcome,
    RecoveryPlanRequest,
)
from orchestune.recovery.plan_service import run_recovery_plan
from orchestune.worktree_ops.claim_marker import claim_marker_path, write_claim_marker

pytest_plugins = ["tests.test_local_claim_identity"]


def _base_obs(**overrides: object) -> RecoveryPlanInput:
    base = RecoveryPlanInput(
        repository_id="repo-1",
        requested_issue_number=7,
        target_issue_number=7,
        issue_state="OPEN",
        issue_labels=("status:blocked-human-review",),
        worktree_exists=True,
        repo_matches=True,
        marker_present=True,
        marker_matches_generation=True,
        observed_at="2026-12-13T09:00:00Z",
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


def test_digest_is_deterministic_and_ignores_display_timestamp() -> None:
    obs1 = _base_obs(
        claim_id="claim-gen-1",
        marker_present=False,
        marker_matches_generation=False,
        completion_id="comp-99",
        observed_at="2026-12-13T09:00:00Z",
    )
    obs2 = replace(obs1, observed_at="2026-12-13T12:34:56Z")
    plan1 = build_recovery_plan(obs1)
    plan2 = build_recovery_plan(obs2)
    assert plan1.digest == plan2.digest
    assert plan1.cause == "missing_claim_marker"
    assert plan1.steps[0].action == "restore_marker"
    assert plan1.steps[0].mode == "executable"
    assert "comp-99" in plan1.resume_point
    assert "comp-99" in plan1.steps[0].expected_result


def test_judgment_table_covers_all_cases() -> None:
    running = build_recovery_plan(_base_obs(claim_id="c1", pid=4321, worker_alive=True))
    assert running.cause == "worker_running"
    assert running.steps[0].mode == "waiting"

    ext_unconfirmed = build_recovery_plan(
        _base_obs(claim_id="c1", external_id="ext-7", external_stop_confirmed=False)
    )
    assert ext_unconfirmed.cause == "external_execution_unconfirmed"
    assert ext_unconfirmed.steps[0].mode == "waiting"

    pre_handoff_missing = build_recovery_plan(
        _base_obs(
            handoff_completed=False,
            marker_categories=("child-review-gate",),
            pr_number=101,
            pr_head_sha="aaaa111",
            review_state="missing",
        )
    )
    assert pre_handoff_missing.cause == "child_review_evidence_missing"
    assert pre_handoff_missing.steps[0].mode == "manual"
    assert "complete" in pre_handoff_missing.resume_point

    pre_handoff_waiting = build_recovery_plan(
        _base_obs(
            handoff_completed=False,
            marker_categories=("semantic-review",),
            pr_number=101,
            pr_head_sha="aaaa111",
            review_state="in_progress",
        )
    )
    assert pre_handoff_waiting.cause == "child_review_in_progress"
    assert pre_handoff_waiting.steps[0].mode == "waiting"

    post_handoff_mismatch = build_recovery_plan(
        _base_obs(
            handoff_completed=True,
            gate_reason="sha_mismatch",
            recorded_review_sha="1111111",
            pr_head_sha="2222222",
            pr_number=101,
            review_state="sha_mismatch",
        )
    )
    assert post_handoff_mismatch.cause == "post_handoff_sha_mismatch"
    assert post_handoff_mismatch.steps[0].mode == "manual"
    rendered = json.dumps(post_handoff_mismatch.to_dict(), ensure_ascii=False)
    assert "1111111" in rendered and "2222222" in rendered
    assert "--child-review-gate off" not in rendered
    assert "差し替えることはできません" in post_handoff_mismatch.steps[0].reason

    conflict = build_recovery_plan(
        _base_obs(
            parent_issue_number=50,
            gate_reason="final_pr_conflict",
            conflict_branch="parent/issue-50",
            conflict_files=("orchestune/a.py", "orchestune/b.py"),
        )
    )
    assert conflict.cause == "final_pr_conflict"
    assert conflict.steps[0].mode == "manual"
    assert conflict.evidence["conflict_files"] == ["orchestune/a.py", "orchestune/b.py"]
    assert "parent/issue-50" in conflict.steps[0].reason

    recovered = build_recovery_plan(_base_obs(claim_id="c1"))
    assert recovered.cause == "already_recovered"
    assert recovered.steps == ()


def test_human_and_json_share_same_decision_document() -> None:
    plan = build_recovery_plan(
        _base_obs(
            claim_id="claim-42",
            marker_present=False,
            marker_matches_generation=False,
            uncommitted_changes=True,
        )
    )
    outcome = RecoveryPlanOutcome(ok=True, status="planned", plan=plan)
    text = format_recovery_plan_human(outcome)
    assert plan.digest in text
    assert plan.cause in text
    assert plan.resume_point in text
    assert "uncommitted_changes" in text
    assert "restore_marker (executable)" in text


@pytest.mark.integration
def test_missing_marker_integration_preserves_state_and_is_idempotent(
    local_claim, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.conftest import FakeForge

    workspace, active, worktree = local_claim
    monkeypatch.chdir(workspace.repository_root)
    marker = claim_marker_path(worktree)
    if marker.exists():
        marker.unlink()

    dirty_file = worktree / "uncommitted.txt"
    dirty_file.write_text("keep my work\n", encoding="utf-8")

    raw = json.loads(workspace.run_state_path.read_text(encoding="utf-8"))
    other = replace(
        active,
        core=replace(
            active.core,
            issue_number=999,
            branch="task/issue-999-other",
            worktree_path="worktrees/task-issue-999-other",
        ),
        claim=replace(active.claim, claim_id="claim-other-999"),
    )
    raw["active_worktrees"]["issue-999"] = encode_active_worktree(other)
    journal_key = (
        f"{workspace.repository_identity}::7::"
        f"{active.claim.claim_id or 'claim-7'}::comp-keep-1"
    )
    raw.setdefault("completion_journal", {})[journal_key] = {
        "schema_version": 1,
        "repository_id": workspace.repository_identity,
        "issue_number": 7,
        "generation_id": active.claim.claim_id or "claim-7",
        "completion_id": "comp-keep-1",
        "result": "done",
        "stage": CompleteStage.HANDED_OFF.value,
    }
    workspace.run_state_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")
    before_bytes = workspace.run_state_path.read_bytes()

    forge = FakeForge()
    assert recover_main(["--issue", "7", "--plan", "--json"], forge=forge) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["cause"] == "missing_claim_marker"
    assert workspace.run_state_path.read_bytes() == before_bytes
    assert not marker.exists()

    digest = preview["digest"]
    assert (
        recover_main(
            ["--issue", "7", "--plan", "--approve-plan", digest, "--apply", "--json"],
            forge=forge,
        )
        == 0
    )
    applied = json.loads(capsys.readouterr().out)
    assert applied["status"] == "applied"
    assert marker.exists()
    assert dirty_file.read_text(encoding="utf-8") == "keep my work\n"
    after_raw = json.loads(workspace.run_state_path.read_text(encoding="utf-8"))
    assert "issue-999" in after_raw["active_worktrees"]
    assert journal_key in after_raw["completion_journal"]

    # Re-running the exact same approved plan is idempotent (no duplicate apply).
    assert (
        recover_main(
            ["--issue", "7", "--plan", "--approve-plan", digest, "--apply", "--json"],
            forge=forge,
        )
        == 0
    )
    rerun = json.loads(capsys.readouterr().out)
    assert rerun["status"] == "already_satisfied"
    assert rerun["execution_result"]["action"] == "no_op"


@pytest.mark.integration
def test_apply_rejects_digest_drift_worker_restart_api_failure_and_contradiction(
    local_claim, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.conftest import FakeForge

    workspace, active, worktree = local_claim
    monkeypatch.chdir(workspace.repository_root)
    marker = claim_marker_path(worktree)
    if marker.exists():
        marker.unlink()

    forge = FakeForge()
    preview = run_recovery_plan(
        RecoveryPlanRequest(issue_number=7), cwd=workspace.repository_root, forge=forge
    )
    assert preview.ok is True
    stale_digest = preview.plan.digest

    # 1. Worker restarted after preview
    raw = json.loads(workspace.run_state_path.read_text(encoding="utf-8"))
    key = next(
        k for k, v in raw["active_worktrees"].items() if v.get("issue_number") == 7
    )
    orig_pid = raw["active_worktrees"][key].get("pid")
    raw["active_worktrees"][key]["pid"] = os.getpid()
    workspace.run_state_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")
    restarted = run_recovery_plan(
        RecoveryPlanRequest(issue_number=7, apply=True, approve_plan=stale_digest),
        cwd=workspace.repository_root,
        forge=forge,
    )
    assert restarted.ok is False
    assert restarted.plan.cause == "worker_running"

    # 2. Generation / claim_id changed after preview
    raw["active_worktrees"][key]["pid"] = orig_pid
    raw["active_worktrees"][key]["claim_id"] = "claim-new-generation"
    workspace.run_state_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")
    rejected = run_recovery_plan(
        RecoveryPlanRequest(issue_number=7, apply=True, approve_plan=stale_digest),
        cwd=workspace.repository_root,
        forge=forge,
    )
    assert rejected.ok is False
    assert rejected.status == "held"
    assert not marker.exists()

    # 3. Contradictory marker from a different generation
    write_claim_marker(
        worktree,
        claim_id="claim-wrong-gen",
        branch=active.core.branch,
        base_sha=active.claim.base_sha,
        branch_created=False,
    )
    contradict = run_recovery_plan(
        RecoveryPlanRequest(issue_number=7),
        cwd=workspace.repository_root,
        forge=forge,
    )
    assert contradict.ok is False
    assert contradict.plan.cause == "contradictory_evidence"

    # 4. API failure refuses preview/apply
    broken_forge = MagicMock()
    broken_forge.list_all_issue_comments.side_effect = RuntimeError("api down")
    broken_forge.get_issue.return_value = IssueRecord(
        number=7,
        title="t",
        body="",
        labels=("status:blocked-human-review",),
        state="OPEN",
        created_at="",
    )
    broken_forge.list_open_prs.return_value = [
        PrRecord(number=1, head_ref="b", changed_files=(), head_sha="abc1234")
    ]
    api_err = run_recovery_plan(
        RecoveryPlanRequest(issue_number=7),
        cwd=workspace.repository_root,
        forge=broken_forge,
    )
    assert api_err.ok is False
    assert api_err.plan.cause == "observation_error"


def test_cli_rejects_legacy_flag_mixing_with_plan(
    capsys: pytest.CaptureFixture[str],
) -> None:
    invalid_invocations = [
        ["--issue", "7", "--plan", "--to", "queued"],
        ["--issue", "7", "--plan", "--confirm-external-stopped"],
        ["--issue", "7", "--plan", "--allow-repo-mismatch"],
        ["--issue", "7", "--approve-plan", "abc123"],
        ["--issue", "7", "--plan", "--apply"],
    ]
    for argv in invalid_invocations:
        with pytest.raises(SystemExit) as exc:
            recover_main(argv)
        assert exc.value.code == 2
    capsys.readouterr()


@pytest.mark.integration
def test_parent_multiple_blocked_children_blocks_apply_and_status_detail_guides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    children = ChildDiscoveryResult(
        issues=[
            IssueRecord(
                number=301,
                title="first blocked",
                body="",
                labels=("status:blocked-human-review",),
                state="OPEN",
                created_at="",
            ),
            IssueRecord(
                number=302,
                title="second blocked",
                body="",
                labels=("status:blocked-human-review",),
                state="OPEN",
                created_at="",
            ),
        ],
        metadata_search_supported=True,
    )
    forge = MagicMock()
    forge.list_all_issue_comments.return_value = [
        {"body": "<!-- orchestune:child-review-gate digest=abc -->"}
    ]
    monkeypatch.setattr(
        parent_status, "find_children_by_parent", lambda _f, _p: children
    )
    monkeypatch.setattr(parent_status, "find_open_attempts", lambda _f, _p: [])
    monkeypatch.setattr(
        plan_service, "find_children_by_parent", lambda _f, _p: children
    )
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    monkeypatch.chdir(tmp_path)

    buf = StringIO()
    out = make_output(buf, env={})
    assert (
        monitor_main(
            ["-p", "300", "--detail"], forge=forge, output=out, clock=lambda: 1.0
        )
        == 0
    )
    text = buf.getvalue()
    assert "orchestune recover --issue 301 --plan --json" in text
    assert "orchestune recover --issue 302 --plan --json" in text

    parent_outcome = run_recovery_plan(
        RecoveryPlanRequest(issue_number=300, state_path=tmp_path / "run_state.json"),
        cwd=tmp_path,
        forge=forge,
    )
    assert parent_outcome.plan.cause == "ambiguous_parent_children"
    assert parent_outcome.plan.target["candidate_children"] == [301, 302]
    refused = run_recovery_plan(
        RecoveryPlanRequest(
            issue_number=300,
            apply=True,
            approve_plan=parent_outcome.plan.digest,
            state_path=tmp_path / "run_state.json",
        ),
        cwd=tmp_path,
        forge=forge,
    )
    assert refused.ok is False
    assert refused.status == "held"


class TestPlanServiceHelpers:
    def test_extract_comment_facts_and_review_states(self) -> None:
        from orchestune.models import PrRecord
        from orchestune.recovery.plan_service import (
            _derive_review_and_ci,
            _extract_comment_facts,
        )

        bodies = [
            "gate=sha_mismatch reviewed_sha=aaaa1111",
            "final_pr_conflict on parent/issue-500\n- `orchestune/a.py`\n- `orchestune/b.py`",
        ]
        sha, reason, branch, files = _extract_comment_facts(bodies)
        assert sha == "aaaa1111"
        assert reason == "sha_mismatch"
        assert branch == "parent/issue-500"
        assert files == ("orchestune/a.py", "orchestune/b.py")

        pr = PrRecord(
            number=77,
            head_ref="task/issue-101",
            base_ref="main",
            title="t",
            body="b",
            head_sha="bbbb2222",
            changed_files=(),
            review_decision="",
            is_ci_passing=True,
        )
        assert _derive_review_and_ci(pr, "aaaa1111", None, ()) == (
            "sha_mismatch",
            "passed",
        )
        assert _derive_review_and_ci(pr, None, None, ("semantic-review",)) == (
            "in_progress",
            "passed",
        )
        assert _derive_review_and_ci(pr, None, None, ("child-review-gate",)) == (
            "missing",
            "passed",
        )
        approved = PrRecord(
            number=77,
            head_ref="task/issue-101",
            base_ref="main",
            title="t",
            body="b",
            head_sha="bbbb2222",
            changed_files=(),
            review_decision="APPROVED",
            is_ci_passing=False,
        )
        assert _derive_review_and_ci(approved, None, None, ()) == (
            "passed",
            "failed",
        )

    def test_single_blocked_child_resolves_automatically(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from types import SimpleNamespace

        from orchestune.labels import StatusLabel
        from orchestune.recovery import plan_service

        monkeypatch.setattr(
            plan_service,
            "find_children_by_parent",
            lambda _f, _p: SimpleNamespace(
                issues=[
                    SimpleNamespace(
                        number=301,
                        state="OPEN",
                        labels=[StatusLabel.BLOCKED_HUMAN_REVIEW.value],
                    ),
                    SimpleNamespace(number=302, state="CLOSED", labels=[]),
                ]
            ),
        )
        assert plan_service._resolve_target_issue(object(), 300) == (  # type: ignore[arg-type]
            301,
            300,
            (301,),
            (),
        )

    def test_select_pr_discovers_matching_pr_when_diag_open_prs_is_empty(
        self,
    ) -> None:
        from types import SimpleNamespace

        from orchestune.models import PrRecord
        from orchestune.recovery.plan_service import _select_pr_record

        matching_pr = PrRecord(
            number=88,
            head_ref="task/issue-101-stopped-claim",
            base_ref="main",
            title="fix (#101)",
            body="Closes #101",
            head_sha="deadbeef",
            changed_files=(),
            review_decision="APPROVED",
            is_ci_passing=True,
        )
        fake_forge = SimpleNamespace(list_open_prs=lambda: [matching_pr])
        diag = SimpleNamespace(open_prs=())
        found, errors = _select_pr_record(fake_forge, diag, [101])  # type: ignore[arg-type]
        assert errors == ()
        assert found == matching_pr

    def test_parent_escalation_comment_resolves_post_handoff_child_sha_mismatch(
        self,
    ) -> None:
        from types import SimpleNamespace

        from orchestune.integrator.review_gate import (
            ChildReviewGateFailure,
            format_child_review_gate_escalation_comment,
        )
        from orchestune.ledger.run_state import CompletionJournalRecord, RunState
        from orchestune.ownership_contracts import CompleteStage
        from orchestune.recovery.plan_builder import build_recovery_plan
        from orchestune.recovery.plan_contracts import RecoveryPlanInput
        from orchestune.recovery.plan_service import (
            _extract_comment_facts,
            _extract_gate_failure_rows,
            _issue_has_handoff_evidence,
        )

        comment = format_child_review_gate_escalation_comment(
            [
                ChildReviewGateFailure(
                    issue_number=101,
                    subtask_id="sub-1",
                    reason="sha_mismatch",
                    expected_sha="aaaa1111bbbb2222",
                )
            ],
            digest="d" * 64,
        )
        rows = _extract_gate_failure_rows([comment])
        assert rows == [(101, "sha_mismatch", "aaaa111")]
        sha, reason, _branch, _files = _extract_comment_facts([comment])
        assert reason == "sha_mismatch"
        assert sha is None

        state = RunState(
            completion_journal={
                "repo-1::101::g1::c1": CompletionJournalRecord(
                    repository_id="repo-1",
                    issue_number=101,
                    generation_id="g1",
                    completion_id="c1",
                    owner_token_digest="a" * 64,
                    request_fingerprint="b" * 64,
                    result="done",
                    target_label="status:done",
                    outcome_payload={"result": "done", "issue": 101},
                    stage=CompleteStage.HANDED_OFF_TO_GC,
                )
            }
        )
        fake_forge = SimpleNamespace(list_all_issue_comments=lambda _n: [])
        handoff = _issue_has_handoff_evidence(101, state, fake_forge)  # type: ignore[arg-type]
        assert handoff is True

        plan = build_recovery_plan(
            RecoveryPlanInput(
                repository_id="repo-1",
                requested_issue_number=100,
                target_issue_number=100,
                claim_id=None,
                handoff_completed=handoff,
                recorded_review_sha="aaaa1111bbbb2222",
                pr_head_sha="cccc333",
                gate_reason=reason,
            )
        )
        assert plan.cause == "post_handoff_sha_mismatch"
        assert plan.steps[0].mode == "manual"
        assert plan.steps[0].action == "manual_review_after_handoff"
        assert "--child-review-gate off" not in plan.steps[0].reason

    def test_resolved_conflict_notice_clears_prior_conflict_state(self) -> None:
        from orchestune.integrator.parent_completion import (
            render_final_pr_base_conflict_resolved_notice,
        )
        from orchestune.recovery.plan_service import _extract_comment_facts

        bodies = [
            "final-pr-base-conflict on parent/issue-500\n- `orchestune/conflict.py`",
            f"<!-- orchestune:notice kind=final-pr-base-conflict -->\n"
            f"{render_final_pr_base_conflict_resolved_notice(500)}",
        ]
        assert _extract_comment_facts(bodies) == (None, None, None, ())

    def test_non_mismatch_gate_row_does_not_treat_target_sha_as_reviewed_sha(
        self,
    ) -> None:
        from orchestune.integrator.review_gate import (
            ChildReviewGateFailure,
            format_child_review_gate_escalation_comment,
        )
        from orchestune.recovery.plan_service import _extract_comment_facts

        comment = format_child_review_gate_escalation_comment(
            [
                ChildReviewGateFailure(
                    issue_number=101,
                    subtask_id="sub-1",
                    reason="not_pass",
                    expected_sha="abcdef0123456789",
                )
            ],
            digest="e" * 64,
        )
        assert _extract_comment_facts([comment]) == (None, None, None, ())

    def test_post_handoff_non_mismatch_gate_failure_preserves_manual_stop(
        self,
    ) -> None:
        from orchestune.recovery.plan_builder import build_recovery_plan
        from orchestune.recovery.plan_contracts import RecoveryPlanInput

        plan = build_recovery_plan(
            RecoveryPlanInput(
                repository_id="repo-1",
                requested_issue_number=100,
                target_issue_number=100,
                marker_categories=("child-review-gate",),
                handoff_completed=True,
                review_state="missing",
                recorded_review_sha="deadbeef",
                pr_head_sha="deadbeef",
            )
        )
        assert plan.cause == "post_handoff_gate_failure"
        assert plan.steps[0].mode == "manual"
        assert plan.steps[0].action == "manual_review_after_handoff"

    def test_semantic_review_notice_is_observed_and_never_already_recovered(
        self,
    ) -> None:
        from types import SimpleNamespace

        from orchestune.recovery.plan_builder import build_recovery_plan
        from orchestune.recovery.plan_contracts import RecoveryPlanInput
        from orchestune.recovery.plan_service import _extract_pr_review_kwargs

        body = "<!-- orchestune:notice:semantic-review:1:key-1 -->\nEscalated to human."
        kw = _extract_pr_review_kwargs(
            SimpleNamespace(open_prs=()),  # type: ignore[arg-type]
            [body],
            None,
            False,
        )
        assert "semantic-review" in kw["marker_categories"]  # type: ignore[operator]
        plan = build_recovery_plan(
            RecoveryPlanInput(
                repository_id="repo-1",
                requested_issue_number=200,
                target_issue_number=200,
                marker_categories=kw["marker_categories"],  # type: ignore[arg-type]
                review_state=kw["review_state"],  # type: ignore[arg-type]
            )
        )
        assert plan.cause != "already_recovered"
        assert len(plan.steps) == 1
