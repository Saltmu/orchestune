"""Read gates cover both review shortcuts and the final parent publication."""

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from orchestune.claim.read_checkpoint import checkpoint_marker
from orchestune.integrator import attempt as attempt_module
from orchestune.integrator import read_gate as read_gate_module
from orchestune.integrator import steps as steps_module
from orchestune.integrator.attempt import start_required_review
from orchestune.integrator.finalization import render_integration_receipt
from orchestune.integrator.proofs import TaskIntegrationProof
from orchestune.integrator.read_gate import (
    build_integration_read_report,
    evaluate_report_gate,
    prepare_read_gate,
    validate_read_finalization,
)
from orchestune.models import IssueRecord
from orchestune.outcome_record import OutcomeRecord, ReviewSummary
from orchestune.read_dependencies.contracts import (
    CheckpointAvailability,
    ReadCheckpointV1,
    ReadCoverage,
    ReadDirection,
    ReadEvidenceV1,
    ReadSource,
    StaleReadGate,
    StaleVerdict,
    seal_evidence,
    seal_report,
)
from orchestune.read_dependencies.git import lookup_resource
from orchestune.review.semantic_gate import (
    ChildSourceRef,
    IntegrationAttemptIdentity,
    SemanticFixResultV1,
    SemanticReviewPhase,
    SemanticReviewStateV1,
    format_semantic_fix_result_marker,
)
from tests.test_read_dependency_git import _commit, _git
from tests.test_read_report_codec import sample_report
from tests.test_read_report_transport import FakeForge

pytestmark = pytest.mark.integration


def report(*, fresh=False):
    return seal_report(
        replace(
            sample_report(),
            coverage=ReadCoverage.COMPLETE,
            unknowns=(),
            candidates=() if fresh else sample_report().candidates,
            verdict=StaleVerdict.FRESH if fresh else StaleVerdict.CANDIDATE_STALE,
            digest=None,
        )
    )


class Forge(FakeForge):
    def add_comment(self, number, body):
        return self.create_issue_comment(number, body)

    def get_repository_slug(self):
        return report().repository


def context(mode="required"):
    current = report()
    child = ChildSourceRef(11, "writer", current.candidate_head_sha)
    identity = IntegrationAttemptIdentity.create(1230, current.parent_sha, (child,))
    state = SemanticReviewStateV1(
        identity.attempt_id,
        1230,
        42,
        SemanticReviewPhase.PASSED,
        1,
        current.candidate_head_sha,
        current.parent_sha,
        (child,),
        ci_verified_sha=current.candidate_head_sha,
        read_report_digest=current.digest,
        reviewed_read_report_digest=current.digest,
    )
    return SimpleNamespace(
        config=SimpleNamespace(stale_read_gate=mode, force_integration_review=False),
        forge=Forge(),
        repository_root=Path("."),
        attempt_identity=identity,
        integration_pr_number=42,
        semantic_review_state=state,
        read_report=None,
        read_gate_error=None,
        read_gate_decision=None,
    )


@pytest.mark.parametrize("mode", list(StaleReadGate))
def test_modes_distinguish_candidate_and_unknown_from_fresh(mode):
    current = report()
    decision = evaluate_report_gate(current, mode, head_sha=current.candidate_head_sha)
    assert decision.allow_fast_path == (mode is not StaleReadGate.REQUIRED)
    assert decision.allow_parent_update == (mode is not StaleReadGate.REQUIRED)
    unknown = evaluate_report_gate(None, mode, head_sha=current.candidate_head_sha)
    assert unknown.allow_parent_update == (mode is not StaleReadGate.REQUIRED)
    assert evaluate_report_gate(
        report(fresh=True), mode, head_sha=current.candidate_head_sha
    ).allow_fast_path


def test_report_digest_tampering_cannot_allow_a_required_fast_path():
    changed = replace(report(fresh=True), digest="0" * 64)
    assert not evaluate_report_gate(
        changed, "required", head_sha=changed.candidate_head_sha
    ).allow_fast_path


def test_single_fast_forward_candidate_keeps_the_existing_patch_path_but_skips_it():
    ctx = context()
    ctx.semantic_review_state = None
    with (
        patch.object(
            read_gate_module,
            "build_integration_read_report",
            return_value=report(),
        ),
        patch.object(attempt_module, "run_git") as git,
        patch.object(attempt_module, "_single_fast_path") as fast,
    ):
        git.return_value.stdout = report().candidate_head_sha
        assert start_required_review(ctx, MagicMock()) == "semantic_review_pending"
    fast.assert_not_called()
    assert ctx.semantic_review_state.phase is SemanticReviewPhase.NOT_STARTED
    assert ctx.semantic_review_state.read_report_digest == report().digest


def test_fresh_single_child_can_use_existing_fast_path_and_binds_report():
    ctx = context()
    ctx.semantic_review_state = None
    with (
        patch.object(
            read_gate_module,
            "build_integration_read_report",
            return_value=report(fresh=True),
        ),
        patch.object(attempt_module, "run_git") as git,
        patch.object(attempt_module, "_single_fast_path") as fast,
    ):
        git.return_value.stdout = report().candidate_head_sha
        fast.return_value.phase = SemanticReviewPhase.FAST_PATH_PASSED
        assert start_required_review(ctx, MagicMock()) == "success"
    fast.assert_called_once()
    assert (
        ctx.semantic_review_state.reviewed_read_report_digest
        == report(fresh=True).digest
    )


def test_report_is_durable_before_state_is_created_and_reused_by_runner():
    from orchestune.dispatch.semantic_review.read_context import SemanticReadContext

    ctx = context()
    current = report()
    with patch.object(
        read_gate_module,
        "build_integration_read_report",
        return_value=current,
    ):
        prepare_read_gate(ctx, current.candidate_head_sha)
    restored = SemanticReadContext(ctx.forge, "required").restore(
        ctx.semantic_review_state
    )
    assert restored.report == current
    assert restored.digest == current.digest


@pytest.mark.parametrize(
    "change", ["digest", "head", "ci", "unknown", "missing_validation"]
)
def test_restored_passed_attempt_rejects_changed_or_unverified_inputs(change):
    ctx = context()
    current = report(fresh=change != "missing_validation")
    ctx.semantic_review_state = replace(
        ctx.semantic_review_state,
        read_report_digest=current.digest,
        reviewed_read_report_digest=current.digest,
    )
    if change == "digest":
        ctx.semantic_review_state = replace(
            ctx.semantic_review_state, reviewed_read_report_digest="0" * 64
        )
    elif change == "head":
        current = seal_report(
            replace(current, candidate_head_sha="e" * 40, digest=None)
        )
    elif change == "ci":
        ctx.semantic_review_state = replace(
            ctx.semantic_review_state, ci_verified_sha="e" * 40
        )
    elif change == "unknown":
        current = sample_report()
    with (
        patch.object(
            read_gate_module,
            "build_integration_read_report",
            return_value=current,
        ),
        patch.object(read_gate_module, "run_git") as git,
    ):
        git.return_value.stdout = report().candidate_head_sha
        assert validate_read_finalization(ctx) is not None


@pytest.mark.parametrize("mode", ["advisory", "off"])
def test_non_required_modes_report_diagnostics_without_blocking(mode):
    ctx = context(mode)
    with patch.object(
        read_gate_module,
        "build_integration_read_report",
        side_effect=OSError("unavailable"),
    ):
        assert validate_read_finalization(ctx) is None
    assert ctx.read_gate_decision.mode.value == mode


def test_fresh_passed_attempt_requires_exact_report_and_ci():
    ctx = context()
    current = report(fresh=True)
    ctx.semantic_review_state = replace(
        ctx.semantic_review_state,
        phase=SemanticReviewPhase.FAST_PATH_PASSED,
        read_report_digest=current.digest,
        reviewed_read_report_digest=current.digest,
    )
    with (
        patch.object(
            read_gate_module,
            "build_integration_read_report",
            return_value=current,
        ),
        patch.object(read_gate_module, "run_git") as git,
    ):
        git.return_value.stdout = current.candidate_head_sha
        assert validate_read_finalization(ctx) is None


def _judged_context(**changes):
    ctx = context()
    current = report()
    operation = ctx.semantic_review_state.attempt_id[:12] + "-fix-1"
    ctx.semantic_review_state = replace(
        ctx.semantic_review_state, operation_id=operation
    )
    payload = {
        "version": 1,
        "round_number": 1,
        "head_sha": current.candidate_head_sha,
        "report_digest": current.digest,
        "decisions": [
            {
                "candidate_id": c.candidate_id,
                "conclusion": "compatible",
                "rationale": "verified consumer",
            }
            for c in current.candidates
        ],
    } | changes
    ctx.forge.comments = [
        {
            "id": 5,
            "user": {"login": "reviewer"},
            "body": "```orchestune-read-validation\n" + json.dumps(payload) + "\n```",
        },
        {
            "id": 6,
            "user": {"login": "reviewer"},
            "body": format_semantic_fix_result_marker(
                SemanticFixResultV1(
                    ctx.semantic_review_state.attempt_id,
                    operation,
                    current.candidate_head_sha,
                    None,
                    5,
                    "completed",
                )
            ),
        },
    ]
    return ctx


@pytest.mark.parametrize(
    "change", [{}, {"round_number": 2}, {"decisions": []}, {"report_digest": "0" * 64}]
)
def test_candidate_publish_requires_the_trusted_jobs_exact_validation(change):
    ctx = _judged_context(**change)
    with (
        patch.object(
            read_gate_module,
            "build_integration_read_report",
            return_value=report(),
        ),
        patch.object(read_gate_module, "run_git") as git,
    ):
        git.return_value.stdout = report().candidate_head_sha
        error = validate_read_finalization(ctx)
    assert (error is None) == (not change)


class HistoryForge(Forge):
    def __init__(self):
        super().__init__()
        self.issues = []
        self.issue_comments = {}

    def list_sub_issues(self, _parent):
        return self.issues

    def find_issues_by_parent_metadata(self, _parent):
        return self.issues

    def list_all_issue_comments(self, number):
        return self.issue_comments.get(number, [])


def _store_reader(forge, repo, issue, base, head, reads, *, integrated=False):
    claim = f"claim-{issue}"
    value = seal_evidence(
        ReadEvidenceV1(
            repository=forge.get_repository_slug(),
            issue_number=issue,
            claim_id=claim,
            input_base_sha=base,
            head_sha=head,
            declared_reads=reads,
            observations=tuple(lookup_resource(base, p, cwd=repo) for p in reads),
            source=ReadSource.ADAPTER_OBSERVED,
            coverage=ReadCoverage.COMPLETE,
        )
    )
    outcome = OutcomeRecord(
        result="done",
        issue=issue,
        claim_id=claim,
        completion_id=f"completion-{issue}",
        head_sha=head,
        read_evidence=value,
        review=ReviewSummary(bot="codex", verdict="pass", reviewed_head_sha=head),
    )
    proof = TaskIntegrationProof(issue, f"child-{issue}", "deleted/child", head)
    bodies = [
        outcome.render(),
        checkpoint_marker(
            ReadCheckpointV1(
                repository=value.repository,
                issue_number=issue,
                claim_id=claim,
                input_base_sha=base,
                availability=CheckpointAvailability.RECORDED,
            )
        ),
    ]
    if integrated:
        bodies.append(render_integration_receipt(proof, "parent/issue-1230"))
    forge.issue_comments[issue] = [
        {"body": b, "user": {"login": "reviewer"}} for b in bodies
    ]
    forge.issues.append(
        IssueRecord(
            issue,
            "child",
            f"## Footprint\n```yaml\nsubtask_id: child-{issue}\nparent_issue_number: 1230\n```",
            (),
            "2026-01-01",
            state="CLOSED" if integrated else "OPEN",
        )
    )
    return ChildSourceRef(issue, f"child-{issue}", head)


@pytest.fixture
def git_world(tmp_path):
    _git(tmp_path, "init", "--quiet")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "user.email", "test@example.invalid")
    (tmp_path / "registry.py").write_text("v1\n", encoding="utf-8")
    base = _commit(tmp_path, "original")
    ctx = context()
    ctx.repository_root = tmp_path
    ctx.forge = HistoryForge()
    return ctx, tmp_path, base


def _set_attempt(ctx, base, *children):
    ctx.attempt_identity = IntegrationAttemptIdentity.create(1230, base, children)


def test_real_git_single_fast_forward_detects_closed_reverse_reader(git_world):
    ctx, repo, base = git_world
    (repo / "adapter.py").write_text("reads v1\n", encoding="utf-8")
    parent = _commit(repo, "integrated reader B")
    _store_reader(ctx.forge, repo, 10, base, parent, ("registry.py",), integrated=True)
    (repo / "registry.py").write_text("v2\n", encoding="utf-8")
    head = _commit(repo, "writer A fast-forward")
    child = _store_reader(ctx.forge, repo, 11, parent, head, ())
    _set_attempt(ctx, parent, child)
    current = build_integration_read_report(ctx, head)
    assert current.coverage is ReadCoverage.COMPLETE
    assert ReadDirection.REVERSE in {c.identity.direction for c in current.candidates}
    assert not evaluate_report_gate(current, "required", head_sha=head).allow_fast_path


def test_real_git_clean_rebase_keeps_the_original_read_base(git_world):
    ctx, repo, base = git_world
    (repo / "registry.py").write_text("v2\n", encoding="utf-8")
    parent = _commit(repo, "parent advanced")
    _store_reader(ctx.forge, repo, 11, base, parent, (), integrated=True)
    (repo / "adapter.py").write_text("implemented against v1\n", encoding="utf-8")
    head = _commit(repo, "reader rebased cleanly")
    child = _store_reader(ctx.forge, repo, 10, base, head, ("registry.py",))
    _set_attempt(ctx, parent, child)
    current = build_integration_read_report(ctx, head)
    assert ReadDirection.FORWARD in {c.identity.direction for c in current.candidates}
    assert current.verdict is StaleVerdict.CANDIDATE_STALE


def test_real_git_same_attempt_child_detected_before_fast_path(git_world):
    ctx, repo, base = git_world
    (repo / "adapter.py").write_text("reads registry v1\n", encoding="utf-8")
    reader_head = _commit(repo, "reader B")
    reader = _store_reader(ctx.forge, repo, 10, base, reader_head, ("registry.py",))
    _git(repo, "checkout", "--detach", base)
    (repo / "registry.py").write_text("v2\n", encoding="utf-8")
    writer_head = _commit(repo, "writer A")
    writer = _store_reader(ctx.forge, repo, 11, base, writer_head, ())
    _git(repo, "merge", "--no-edit", reader_head)
    head = _git(repo, "rev-parse", "HEAD")
    _set_attempt(ctx, base, reader, writer)
    current = build_integration_read_report(ctx, head)
    assert ReadDirection.SAME_ATTEMPT in {
        c.identity.direction for c in current.candidates
    }


def test_history_failure_and_untrusted_generation_are_unknown(git_world):
    ctx, repo, base = git_world
    child = _store_reader(ctx.forge, repo, 10, base, base, ())
    _set_attempt(ctx, base, child)
    ctx.forge.issue_comments[10][0]["user"]["login"] = "untrusted"
    decision = prepare_read_gate(ctx, base)
    assert not decision.allow_parent_update
    assert "generation" in ctx.read_gate_error


def test_parent_push_crash_window_cannot_drop_an_open_historical_reader(git_world):
    ctx, repo, base = git_world
    _store_reader(ctx.forge, repo, 10, base, base, ("registry.py",))
    child = _store_reader(ctx.forge, repo, 11, base, base, ())
    _set_attempt(ctx, base, child)
    # Child 10 already reached P, but receipt/label/close were not delivered.
    decision = prepare_read_gate(ctx, base)
    assert not decision.allow_parent_update
    assert "receipt" in ctx.read_gate_error


@pytest.mark.parametrize("current", [None, sample_report(), report()])
def test_unknown_and_unresolved_candidates_stop_before_any_parent_push(current):
    from orchestune.integrator.steps import AutoMergeChildIntegrationStep

    ctx = context()
    step = AutoMergeChildIntegrationStep()
    with (
        patch.object(
            read_gate_module,
            "build_integration_read_report",
            return_value=current,
        ),
        patch.object(read_gate_module, "run_git") as git,
        patch.object(steps_module, "publish_parent_under_claim") as publish,
        patch.object(step, "handle_review_gate_block") as escalation,
    ):
        git.return_value.stdout = report().candidate_head_sha
        result = step._update_parent_branch(ctx)
    assert result["status"] == "review_gate_blocked"
    publish.assert_not_called()
    escalation.assert_called_once()


def test_final_parent_push_revalidates_after_acquiring_the_claim():
    from orchestune.integrator.attempt import publish_parent_under_claim
    from orchestune.integrator.semantic_claim import ClaimStatus

    ctx = context()
    acquired = SimpleNamespace(status=ClaimStatus.ACQUIRED, claim=object())
    with (
        patch.object(
            attempt_module,
            "acquire_semantic_claim",
            return_value=acquired,
        ),
        patch.object(
            attempt_module,
            "validate_finalization_context",
            return_value="report changed",
        ) as validate,
        patch.object(attempt_module, "push_refs_under_claim") as push,
    ):
        result = publish_parent_under_claim(ctx)
    assert result.handled and not result.pushed
    assert result.detail == "report changed"
    validate.assert_called_once_with(ctx)
    push.assert_not_called()


def test_writers_includes_observation_snapshots(tmp_path: Path):
    from orchestune.infra.git_cli import run_git
    from orchestune.integrator.proofs import TaskIntegrationProof
    from orchestune.integrator.read_context import ReaderSourceProof
    from orchestune.integrator.read_gate import _writers
    from orchestune.outcome_record import OutcomeRecord
    from tests.read_dependency_test_support import evidence, observation

    repo = tmp_path / "repo"
    run_git(["init", "-b", "main", str(repo)], cwd=tmp_path)
    (repo / "doc.txt").write_text("v1\n")
    run_git(["add", "."], cwd=repo)
    run_git(["commit", "-m", "v1"], cwd=repo)
    c1 = run_git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()

    (repo / "doc.txt").write_text("v2\n")
    run_git(["commit", "-am", "v2"], cwd=repo)
    c2 = run_git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()

    # Revert back to v1 at HEAD
    (repo / "doc.txt").write_text("v1\n")
    run_git(["commit", "-am", "revert to v1"], cwd=repo)
    head = run_git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()

    # c1 and head have identical doc.txt ("v1\n"), but observation was at c2 ("v2\n")
    source = ReaderSourceProof(
        proof=TaskIntegrationProof(1, "t1", c1, "parent"),
        claim_id="c1",
        completion_id="m1",
        checkpoint=None,
        outcome=OutcomeRecord(
            result="done",
            issue=1,
            claim_id="c1",
            completion_id="m1",
            head_sha=c1,
            read_evidence=evidence(
                declared=(),
                observations=(observation("doc.txt", "deadbeef" * 5, snapshot=c2),),
            ),
        ),
    )
    ctx = SimpleNamespace(
        repository_root=repo,
        attempt_identity=SimpleNamespace(base_sha=c1, child_sources=()),
    )
    writers = _writers(ctx, [source], head)
    assert any(
        any(c.path == "doc.txt" for c in w.changes) for w in writers
    ), "change between c2 and head must be detected"


def test_update_parent_branch_advisory_retains_publication_error_without_escalation():
    from orchestune.integrator import steps as steps_module
    from orchestune.integrator.attempt import ParentPublishResult
    from orchestune.integrator.steps import AutoMergeChildIntegrationStep
    from orchestune.integrator.types import IntegrationStatus

    ctx = context()
    ctx.config.stale_read_gate = "advisory"
    ctx.integration_pr_number = 123
    ctx.read_gate_error = "advisory read evidence missing"
    step = AutoMergeChildIntegrationStep()

    with (
        patch.object(step, "handle_read_gate_block") as escalation,
        patch.object(
            steps_module,
            "validate_read_finalization",
            return_value=None,
        ),
        patch.object(
            steps_module,
            "publish_parent_under_claim",
            return_value=ParentPublishResult(True, False, "semantic claim conflict"),
        ),
    ):
        result = step._update_parent_branch(ctx)
    escalation.assert_not_called()
    assert result == {
        "status": IntegrationStatus.PARENT_BRANCH_ADVANCED,
        "error": "semantic claim conflict",
        "auto_merged": False,
    }


def test_make_default_read_context_builder_wires_recomputation(tmp_path: Path):
    from unittest.mock import MagicMock

    from orchestune.claim.read_checkpoint import checkpoint_marker
    from orchestune.infra.git_cli import run_git
    from orchestune.integrator.proofs import TaskIntegrationProof
    from orchestune.integrator.read_gate import make_default_read_context_builder
    from orchestune.outcome_record import OutcomeRecord, ReviewSummary
    from orchestune.read_dependencies.contracts import (
        CheckpointAvailability,
        ReadCheckpointV1,
        ReadCoverage,
        ReadEvidenceV1,
        ReadSource,
        seal_evidence,
    )
    from orchestune.review.semantic_gate import SemanticReviewStateV1
    from tests.read_dependency_test_support import observation

    repo = tmp_path / "repo"
    run_git(["init", "-b", "main", str(repo)], cwd=tmp_path)
    run_git(["config", "user.name", "Tester"], cwd=repo)
    run_git(["config", "user.email", "tester@example.com"], cwd=repo)
    (repo / "file.txt").write_text("initial\n")
    run_git(["add", "."], cwd=repo)
    run_git(["commit", "-m", "initial"], cwd=repo)
    base_sha = run_git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()

    (repo / "file.txt").write_text("updated\n")
    run_git(["commit", "-am", "new head"], cwd=repo)
    new_head = run_git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()

    ev = seal_evidence(
        ReadEvidenceV1(
            repository="owner/repo",
            issue_number=10,
            claim_id="claim-10",
            input_base_sha=base_sha,
            head_sha=base_sha,
            declared_reads=("file.txt",),
            observations=(observation("file.txt", "deadbeef" * 5, snapshot=base_sha),),
            source=ReadSource.ADAPTER_OBSERVED,
            coverage=ReadCoverage.COMPLETE,
        )
    )

    outcome = OutcomeRecord(
        result="done",
        issue=10,
        claim_id="claim-10",
        completion_id="comp-10",
        head_sha=base_sha,
        review=ReviewSummary(reviewed_head_sha=base_sha),
        read_evidence=ev,
    )

    chk = ReadCheckpointV1(
        repository="owner/repo",
        issue_number=10,
        claim_id="claim-10",
        availability=CheckpointAvailability.RECORDED,
        input_base_sha=base_sha,
    )

    forge = MagicMock()
    forge.get_repository_slug.return_value = "owner/repo"
    forge.get_authenticated_user.return_value = "bot"
    from orchestune.review.semantic_records import (
        SemanticFixResultV1,
        format_semantic_fix_result_marker,
    )

    fix_marker = format_semantic_fix_result_marker(
        SemanticFixResultV1(
            attempt_id="attempt-1230-1",
            operation_id="attempt-1230-1-fix",
            input_sha=base_sha,
            output_sha=new_head,
            judgment_comment_id=1,
            status="completed",
        )
    )

    forge.list_all_issue_comments.return_value = [
        {"user": {"login": "bot"}, "body": checkpoint_marker(chk)},
        {"user": {"login": "bot"}, "body": outcome.render()},
        {"user": {"login": "bot"}, "body": fix_marker},
    ]
    forge.find_issues_by_parent_metadata.return_value = []
    forge.list_sub_issues.return_value = []

    state = MagicMock(spec=SemanticReviewStateV1)
    state.parent_issue_number = 1230
    state.pr_number = 1813
    state.base_sha = base_sha
    state.head_sha = base_sha
    state.attempt_id = "attempt-1230-1"
    state.operation_id = "attempt-1230-1-fix"
    state.fix_output_sha = new_head
    state.child_sources = (TaskIntegrationProof(10, "task-10", base_sha, base_sha),)

    builder = make_default_read_context_builder(forge, repo)
    result = builder(state, new_head)
    assert result.inputs is not None
    assert result.inputs.candidate_head_sha == new_head
    assert result.coverage == ReadCoverage.COMPLETE

    from orchestune.read_dependencies.detection import detect_stale_reads

    report = detect_stale_reads(result.inputs)
    assert report.coverage == ReadCoverage.COMPLETE
    assert not report.unknowns
    assert len(report.candidates) == 1
    assert report.candidates[0].identity.writer_issue_number == 1230
    assert report.candidates[0].identity.writer_claim_id == "attempt-1230-1"

    # Verify that SemanticReadContext restores an intact report for the fix head
    from orchestune.dispatch.semantic_review.read_context import SemanticReadContext
    from orchestune.read_dependencies.contracts import StaleReadGate

    read_ctx = SemanticReadContext(forge, StaleReadGate.REQUIRED, builder=builder)
    restored = read_ctx.restore(state, new_head)
    assert restored.required is True
    assert restored.digest is not None
    assert restored.report is not None
    assert restored.report.coverage == ReadCoverage.COMPLETE
    assert not restored.error


def test_semantic_review_runner_wires_default_builder_and_restores_fix_writes(
    tmp_path: Path,
):
    from datetime import UTC, datetime
    from unittest.mock import MagicMock

    from orchestune.claim.read_checkpoint import checkpoint_marker
    from orchestune.dispatch.config.model import DispatcherConfig
    from orchestune.dispatch.semantic_review.effects import SemanticReviewOperations
    from orchestune.dispatch.semantic_review.postcycle import (
        SemanticReviewCycleRunner,
        SemanticReviewPorts,
    )
    from orchestune.infra.git_cli import run_git
    from orchestune.integrator.proofs import TaskIntegrationProof
    from orchestune.outcome_record import OutcomeRecord, ReviewSummary
    from orchestune.read_dependencies.contracts import (
        CheckpointAvailability,
        ReadCheckpointV1,
        ReadCoverage,
        ReadEvidenceV1,
        ReadSource,
        seal_evidence,
    )
    from orchestune.review.semantic_gate import SemanticReviewStateV1
    from tests.read_dependency_test_support import observation

    repo = tmp_path / "repo"
    run_git(["init", "-b", "main", str(repo)], cwd=tmp_path)
    run_git(["config", "user.name", "Tester"], cwd=repo)
    run_git(["config", "user.email", "tester@example.com"], cwd=repo)
    (repo / "file.txt").write_text("initial\n")
    run_git(["add", "."], cwd=repo)
    run_git(["commit", "-m", "initial"], cwd=repo)
    base_sha = run_git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()

    (repo / "file.txt").write_text("fixed\n")
    run_git(["commit", "-am", "fix write"], cwd=repo)
    fix_head = run_git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()

    ev = seal_evidence(
        ReadEvidenceV1(
            repository="owner/repo",
            issue_number=10,
            claim_id="claim-10",
            input_base_sha=base_sha,
            head_sha=base_sha,
            declared_reads=("file.txt",),
            observations=(observation("file.txt", "deadbeef" * 5, snapshot=base_sha),),
            source=ReadSource.ADAPTER_OBSERVED,
            coverage=ReadCoverage.COMPLETE,
        )
    )
    outcome = OutcomeRecord(
        result="done",
        issue=10,
        claim_id="claim-10",
        completion_id="comp-10",
        head_sha=base_sha,
        review=ReviewSummary(reviewed_head_sha=base_sha),
        read_evidence=ev,
    )
    chk = ReadCheckpointV1(
        repository="owner/repo",
        issue_number=10,
        claim_id="claim-10",
        availability=CheckpointAvailability.RECORDED,
        input_base_sha=base_sha,
    )
    forge = MagicMock()
    forge.get_repository_slug.return_value = "owner/repo"
    forge.get_authenticated_user.return_value = "bot"
    from orchestune.review.semantic_records import (
        SemanticFixResultV1,
        format_semantic_fix_result_marker,
    )

    fix_marker = format_semantic_fix_result_marker(
        SemanticFixResultV1(
            attempt_id="attempt-1230-1",
            operation_id="attempt-1230-1-fix",
            input_sha=base_sha,
            output_sha=fix_head,
            judgment_comment_id=1,
            status="completed",
        )
    )

    forge.list_all_issue_comments.return_value = [
        {"user": {"login": "bot"}, "body": checkpoint_marker(chk)},
        {"user": {"login": "bot"}, "body": outcome.render()},
        {"user": {"login": "bot"}, "body": fix_marker},
    ]
    forge.find_issues_by_parent_metadata.return_value = []
    forge.list_sub_issues.return_value = []

    config = MagicMock(spec=DispatcherConfig)
    config.semantic_review_mode = "required"
    config.stale_read_gate = "required"
    config.parent_issue_number = 1230

    runner = SemanticReviewCycleRunner(
        config,
        ports=SemanticReviewPorts(
            forge=forge,
            verify_ci_fn=MagicMock(),
            operations=SemanticReviewOperations(),
        ),
        repository_root=repo,
        now=datetime.now(UTC),
        worker_id="test-worker",
    )
    assert runner._read_context._builder is not None

    state = MagicMock(spec=SemanticReviewStateV1)
    state.parent_issue_number = 1230
    state.pr_number = 1813
    state.base_sha = base_sha
    state.head_sha = base_sha
    state.attempt_id = "attempt-1230-1"
    state.operation_id = "attempt-1230-1-fix"
    state.fix_output_sha = fix_head
    state.read_report_digest = None
    state.child_sources = (TaskIntegrationProof(10, "task-10", base_sha, base_sha),)

    read_ctx = runner._read_context.restore(state, fix_head)
    assert read_ctx.required is True
    assert read_ctx.digest is not None
    assert not read_ctx.error
    assert read_ctx.report is not None
    assert read_ctx.report.coverage == ReadCoverage.COMPLETE
    assert len(read_ctx.report.candidates) == 1
    assert read_ctx.report.candidates[0].identity.writer_issue_number == 1230

    # Step.reserve() starts round 2: clears fix_output_sha and replaces operation_id
    state.head_sha = fix_head
    state.fix_output_sha = None
    state.operation_id = "attempt-1230-2-review"

    read_ctx2 = runner._read_context.restore(state, fix_head)
    assert read_ctx2.required is True
    assert read_ctx2.digest is not None
    assert not read_ctx2.error
    assert read_ctx2.report is not None
    assert read_ctx2.report.coverage == ReadCoverage.COMPLETE
    assert len(read_ctx2.report.candidates) == 1
    assert read_ctx2.report.candidates[0].identity.writer_issue_number == 1230


def test_historical_fix_provenance_retained_across_integration_attempts(
    tmp_path: Path,
):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from orchestune.claim.read_checkpoint import checkpoint_marker
    from orchestune.infra.git_cli import run_git
    from orchestune.integrator.finalization import (
        render_integration_receipt,
    )
    from orchestune.integrator.proofs import TaskIntegrationProof
    from orchestune.integrator.read_gate import build_integration_read_report
    from orchestune.outcome_record import OutcomeRecord, ReviewSummary
    from orchestune.read_dependencies.contracts import (
        CheckpointAvailability,
        ReadCheckpointV1,
        ReadCoverage,
        ReadEvidenceV1,
        ReadSource,
        seal_evidence,
    )
    from orchestune.review.semantic_records import (
        SemanticFixResultV1,
        format_semantic_fix_result_marker,
    )
    from tests.read_dependency_test_support import observation

    repo = tmp_path / "repo"
    run_git(["init", "-b", "main", str(repo)], cwd=tmp_path)
    run_git(["config", "user.name", "Tester"], cwd=repo)
    run_git(["config", "user.email", "tester@example.com"], cwd=repo)

    (repo / "file.txt").write_text("initial\n")
    run_git(["add", "."], cwd=repo)
    run_git(["commit", "-m", "initial base"], cwd=repo)
    base_sha = run_git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()

    # Semantic fix from attempt 1 modifies file.txt
    (repo / "file.txt").write_text("fixed by attempt 1\n")
    run_git(["commit", "-am", "fix commit"], cwd=repo)
    fix_head = run_git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()

    # Child 2 commit on top of fix_head
    (repo / "other.txt").write_text("child 2 work\n")
    run_git(["add", "."], cwd=repo)
    run_git(["commit", "-m", "child 2 commit"], cwd=repo)
    child2_head = run_git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()

    # Historical child 1 recorded a read on file.txt at snapshot base_sha
    ev1 = seal_evidence(
        ReadEvidenceV1(
            repository="owner/repo",
            issue_number=10,
            claim_id="claim-10",
            input_base_sha=base_sha,
            head_sha=base_sha,
            declared_reads=("file.txt",),
            observations=(observation("file.txt", "deadbeef" * 5, snapshot=base_sha),),
            source=ReadSource.ADAPTER_OBSERVED,
            coverage=ReadCoverage.COMPLETE,
        )
    )
    outcome1 = OutcomeRecord(
        result="done",
        issue=10,
        claim_id="claim-10",
        completion_id="comp-10",
        head_sha=base_sha,
        review=ReviewSummary(reviewed_head_sha=base_sha),
        read_evidence=ev1,
    )
    chk1 = ReadCheckpointV1(
        repository="owner/repo",
        issue_number=10,
        claim_id="claim-10",
        availability=CheckpointAvailability.RECORDED,
        input_base_sha=base_sha,
    )

    proof1 = TaskIntegrationProof(10, "task-10", "branch-10", base_sha)
    receipt1_body = render_integration_receipt(
        proof1,
        "parent/issue-1230",
        integration_pr_number=1800,
        notice_base_branch="parent/issue-1230",
    )

    # Historical PR 1800 contains the fix result marker
    fix_marker = format_semantic_fix_result_marker(
        SemanticFixResultV1(
            attempt_id="attempt-1230-1",
            operation_id="attempt-1230-1-fix",
            input_sha=base_sha,
            output_sha=fix_head,
            judgment_comment_id=1,
            status="completed",
        )
    )

    # Current child 2
    ev2 = seal_evidence(
        ReadEvidenceV1(
            repository="owner/repo",
            issue_number=20,
            claim_id="claim-20",
            input_base_sha=fix_head,
            head_sha=child2_head,
            declared_reads=("other.txt",),
            observations=(observation("other.txt", "cafebeef" * 5, snapshot=fix_head),),
            source=ReadSource.ADAPTER_OBSERVED,
            coverage=ReadCoverage.COMPLETE,
        )
    )
    outcome2 = OutcomeRecord(
        result="done",
        issue=20,
        claim_id="claim-20",
        completion_id="comp-20",
        head_sha=child2_head,
        review=ReviewSummary(reviewed_head_sha=child2_head),
        read_evidence=ev2,
    )
    chk2 = ReadCheckpointV1(
        repository="owner/repo",
        issue_number=20,
        claim_id="claim-20",
        availability=CheckpointAvailability.RECORDED,
        input_base_sha=fix_head,
    )

    forge = MagicMock()
    forge.get_repository_slug.return_value = "owner/repo"
    forge.get_authenticated_user.return_value = "bot"

    def mock_list_comments(number: int):
        if number == 10:
            return [
                {
                    "user": {"login": "bot"},
                    "author": "bot",
                    "body": checkpoint_marker(chk1),
                },
                {"user": {"login": "bot"}, "author": "bot", "body": outcome1.render()},
                {"user": {"login": "bot"}, "author": "bot", "body": receipt1_body},
            ]
        if number == 20:
            return [
                {
                    "user": {"login": "bot"},
                    "author": "bot",
                    "body": checkpoint_marker(chk2),
                },
                {"user": {"login": "bot"}, "author": "bot", "body": outcome2.render()},
            ]
        if number == 1800:
            return [
                {"user": {"login": "bot"}, "author": "bot", "body": fix_marker},
            ]
        return []

    forge.list_all_issue_comments.side_effect = mock_list_comments

    issue10 = MagicMock()
    issue10.number = 10
    issue10.state = "closed"
    issue10.labels = []
    issue10.parent = {"number": 1230}
    issue10.body = "```yaml\nsubtask_id: task-10\nparent_issue_number: 1230\n```"

    issue20 = MagicMock()
    issue20.number = 20
    issue20.state = "open"
    issue20.labels = []
    issue20.parent = {"number": 1230}
    issue20.body = "```yaml\nsubtask_id: task-20\nparent_issue_number: 1230\n```"

    forge.find_issues_by_parent_metadata.return_value = [issue10, issue20]
    forge.list_sub_issues.return_value = []

    identity = SimpleNamespace(
        parent_issue_number=1230,
        base_sha=fix_head,
        attempt_id="attempt-1230-2",
        child_sources=(TaskIntegrationProof(20, "task-20", "branch-20", child2_head),),
        pr_number=1815,
        operation_id="attempt-1230-2-review",
    )

    ctx = SimpleNamespace(
        forge=forge,
        repository_root=repo,
        attempt_identity=identity,
        semantic_review_state=None,
        integration_pr_number=1815,
    )

    report = build_integration_read_report(ctx, child2_head)
    assert report.coverage == ReadCoverage.COMPLETE
    assert not report.unknowns
    # Historical reader Child 1's read on file.txt was modified by attempt 1 fix
    candidates = [
        c for c in report.candidates if c.identity.writer_issue_number == 1230
    ]
    assert len(candidates) == 1
    assert candidates[0].identity.writer_claim_id == "attempt-1230-1"


def _make_read_report_for_test(
    head: str,
    *,
    base_sha: str = "base" * 10,
    repository: str = "owner/repo",
    parent_issue_number: int = 1230,
    coverage: ReadCoverage = ReadCoverage.COMPLETE,
    unknowns=(),
):
    from orchestune.read_dependencies.contracts import (
        StaleReadReportV1,
        aggregate_stale_verdict,
        seal_report,
    )

    return seal_report(
        StaleReadReportV1(
            repository=repository,
            parent_issue_number=parent_issue_number,
            parent_sha=base_sha,
            candidate_head_sha=head,
            readers=(),
            candidates=(),
            verdict=aggregate_stale_verdict(
                candidate_count=0,
                unknown_count=len(unknowns),
                coverage=coverage,
            ),
            coverage=coverage,
            unknowns=unknowns,
        )
    )


def _make_semantic_state(
    *,
    phase: str = "review_pending",
    head_sha: str = "head" * 10,
    base_sha: str = "base" * 10,
    digest: str = "sha256:dummy",
    child_sources=(),
):
    from orchestune.review.semantic_gate import (
        SemanticReviewPhase,
        SemanticReviewStateV1,
    )

    return SemanticReviewStateV1(
        attempt_id="attempt-1230-1",
        parent_issue_number=1230,
        pr_number=1813,
        phase=SemanticReviewPhase(phase),
        round=1,
        head_sha=head_sha,
        base_sha=base_sha,
        child_sources=child_sources,
        read_report_digest=digest,
    )


def test_semantic_read_context_trust_restored_reuses_and_validates(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from orchestune.dispatch.semantic_review import read_context as read_context_mod
    from orchestune.dispatch.semantic_review.read_context import SemanticReadContext
    from orchestune.read_dependencies.contracts import (
        ReadCoverage,
        StaleReadGate,
        StaleUnknown,
        UnknownReason,
    )

    head = "a" * 40
    base = "b" * 40
    saved_report = _make_read_report_for_test(head, base_sha=base)
    recomputed_report = _make_read_report_for_test(
        head,
        base_sha=base,
        unknowns=(
            StaleUnknown(
                reason=UnknownReason.COVERAGE_PARTIAL,
                path="a.py",
                reader_issue_number=10,
                detail="changed",
            ),
        ),
    )
    state = _make_semantic_state(
        head_sha=head, base_sha=base, digest=saved_report.digest
    )

    forge = MagicMock()
    forge.get_repository_slug.return_value = "owner/repo"
    forge.get_authenticated_user.return_value = "bot"

    monkeypatch.setattr(
        read_context_mod,
        "restore_read_report",
        lambda *a, **kw: SimpleNamespace(report=saved_report, reason=""),
    )
    monkeypatch.setattr(
        read_context_mod,
        "detect_stale_reads",
        lambda _inputs: recomputed_report,
    )

    calls = 0

    def builder(_state, _head):
        nonlocal calls
        calls += 1
        return SimpleNamespace(inputs=SimpleNamespace(), unknowns=())

    reader = SemanticReadContext(forge, StaleReadGate.REQUIRED, builder=builder)

    # 1. trust_restored=True skips builder and returns restored report
    ctx = reader.restore(state, head, trust_restored=True)
    assert calls == 0
    assert not ctx.error
    assert ctx.report == saved_report
    assert ctx.digest == saved_report.digest

    # 2. trust_restored=False (default) still calls builder and detects drift
    ctx_default = reader.restore(state, head)
    assert calls == 1
    assert ctx_default.report == recomputed_report
    assert ctx_default.error == "read report coverage is unknown"

    # 3. head != state.head_sha ignores trust_restored=True and recomputes
    other_head = "c" * 40
    monkeypatch.setattr(
        read_context_mod,
        "detect_stale_reads",
        lambda _inputs: _make_read_report_for_test(other_head, base_sha=base),
    )
    ctx_head_changed = reader.restore(state, other_head, trust_restored=True)
    assert calls == 2
    assert not ctx_head_changed.error
    assert ctx_head_changed.report is not None
    assert ctx_head_changed.report.candidate_head_sha == other_head

    # 4. Invalid restored report fails closed even when trust_restored=True
    for bad_report in (
        _make_read_report_for_test(head, base_sha=base, repository="other/repo"),
        _make_read_report_for_test(head, base_sha="d" * 40),
        _make_read_report_for_test(head, base_sha=base, coverage=ReadCoverage.PARTIAL),
        _make_read_report_for_test(
            head,
            base_sha=base,
            unknowns=(
                StaleUnknown(
                    reason=UnknownReason.COVERAGE_PARTIAL,
                    path="a.py",
                    reader_issue_number=10,
                    detail="gap",
                ),
            ),
        ),
    ):
        monkeypatch.setattr(
            read_context_mod,
            "restore_read_report",
            lambda *a, r=bad_report, **kw: SimpleNamespace(report=r, reason=""),
        )
        bad_ctx = reader.restore(state, head, trust_restored=True)
        assert bad_ctx.error
        assert calls == 2


def test_observe_reuses_restored_read_report_only_when_unchanged(
    tmp_path: Path, monkeypatch
):
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from orchestune.dispatch.config.model import DispatcherConfig
    from orchestune.dispatch.semantic_review.effects import SemanticReviewOperations
    from orchestune.dispatch.semantic_review.postcycle import (
        SemanticReviewCycleRunner,
        SemanticReviewPorts,
    )
    from orchestune.integrator.attempt import OpenAttempt
    from orchestune.review.semantic_records import ChildSourceRef

    head = "a" * 40
    base = "b" * 40
    child_sha = "c" * 40
    child = ChildSourceRef(10, "task-10", child_sha)
    saved_report = _make_read_report_for_test(head, base_sha=base)

    forge = MagicMock()
    forge.get_repository_slug.return_value = "owner/repo"
    forge.get_authenticated_user.return_value = "bot"
    forge.list_sub_issues.return_value = [
        SimpleNamespace(number=10, labels=["status:done"])
    ]
    forge.list_all_pr_comments.return_value = []
    forge.list_pr_reviews.return_value = []
    forge.list_pr_review_comments.return_value = []

    from orchestune.dispatch.semantic_review import read_context as read_context_mod

    monkeypatch.setattr(
        read_context_mod,
        "restore_read_report",
        lambda *a, **kw: SimpleNamespace(report=saved_report, reason=""),
    )
    monkeypatch.setattr(
        read_context_mod,
        "detect_stale_reads",
        lambda _inputs: saved_report,
    )

    builder_calls = 0

    def builder(_state, _head):
        nonlocal builder_calls
        builder_calls += 1
        return SimpleNamespace(inputs=SimpleNamespace(), unknowns=())

    config = DispatcherConfig(
        parent_issue_number=1230,
        forge=forge,
        stale_read_gate="required",
        events_log_path=tmp_path / "events.jsonl",
    )
    current_base = base

    def remote_head(branch: str) -> str | None:
        if branch == "parent/issue-1230":
            return current_base
        return child_sha

    runner = SemanticReviewCycleRunner(
        config,
        ports=SemanticReviewPorts(
            forge=forge,
            verify_ci_fn=lambda *_: None,
            operations=SemanticReviewOperations(read_context_builder=builder),
            remote_head_fn=remote_head,
        ),
        repository_root=tmp_path,
        now=datetime(2026, 1, 1, tzinfo=UTC),
        worker_id="w1",
    )

    def make_attempt(phase: str, pr_head: str = head):
        st = _make_semantic_state(
            phase=phase,
            head_sha=head,
            base_sha=base,
            digest=saved_report.digest,
            child_sources=(child,),
        )
        pr = OpenAttempt(
            pr_number=1813,
            temp_branch="integrator/parent-1230/attempt-1",
            base_branch="parent/issue-1230",
            head_sha=pr_head,
            state=st,
        )
        return SimpleNamespace(
            pr=pr,
            state=st,
            comments=(),
            override=None,
            review=SimpleNamespace(requests=(), acknowledged=(), complete=False),
            read_context=None,
        )

    # REVIEW_PENDING & FIX_IN_PROGRESS unchanged -> builder not called
    runner._observe(make_attempt("review_pending"))
    runner._observe(make_attempt("fix_in_progress"))
    assert builder_calls == 0

    # NOT_STARTED & CI_VERIFICATION -> builder IS called
    runner._observe(make_attempt("not_started"))
    runner._observe(make_attempt("ci_verification"))
    assert builder_calls == 2

    # Head changed -> builder IS called
    runner._observe(make_attempt("review_pending", pr_head="d" * 40))
    assert builder_calls == 3

    # Base SHA changed -> builder IS called
    current_base = "e" * 40
    runner._observe(make_attempt("review_pending"))
    assert builder_calls == 4


def test_current_identity_batch_ls_remote_and_sub_issues(tmp_path: Path, monkeypatch):
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from orchestune.branch_naming import (
        CLOUD_ROUTINE_TASK_BRANCH_PREFIX,
        build_task_branch_name,
    )
    from orchestune.dispatch.config.model import DispatcherConfig
    from orchestune.dispatch.semantic_review.evidence import _Stop
    from orchestune.dispatch.semantic_review.postcycle import (
        SemanticReviewCycleRunner,
        SemanticReviewPorts,
    )
    from orchestune.forge import (
        ForgeGraphQLUnavailableError,
        RelationshipUnavailableError,
    )
    from orchestune.review.semantic_records import ChildSourceRef

    base_sha = "1" * 40
    sha1 = "2" * 40
    sha2 = "3" * 40
    sha3 = "4" * 40
    b1 = build_task_branch_name(10, "t-10")
    b2 = build_task_branch_name(20, "t-20")
    b3_legacy = build_task_branch_name(
        30, "t-30", prefix=CLOUD_ROUTINE_TASK_BRANCH_PREFIX
    )

    state = _make_semantic_state(
        base_sha=base_sha,
        child_sources=(
            ChildSourceRef(10, "t-10", sha1),
            ChildSourceRef(20, "t-20", sha2),
            ChildSourceRef(30, "t-30", sha3),
        ),
    )

    git_calls: list[list[str]] = []

    def fake_run_git(args, **_kwargs):
        git_calls.append(list(args))
        stdout = "\n".join(
            [
                f"{base_sha}\trefs/heads/parent/issue-1230",
                f"{sha1}\trefs/heads/{b1}",
                f"{sha2}\trefs/heads/{b2}",
                f"{sha3}\trefs/heads/{b3_legacy}",
            ]
        )
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    from orchestune.dispatch.semantic_review import postcycle as postcycle_mod

    monkeypatch.setattr(postcycle_mod, "run_git", fake_run_git)

    forge = MagicMock()
    forge.list_sub_issues.return_value = [
        SimpleNamespace(number=10, labels=["status:done"]),
        SimpleNamespace(number=20, labels=["status:done"]),
        SimpleNamespace(number=30, labels=["status:done"]),
    ]

    runner = SemanticReviewCycleRunner(
        DispatcherConfig(
            parent_issue_number=1230,
            forge=forge,
            events_log_path=tmp_path / "events.jsonl",
        ),
        ports=SemanticReviewPorts(forge=forge, verify_ci_fn=lambda *_: None),
        repository_root=tmp_path,
        now=datetime(2026, 1, 1, tzinfo=UTC),
        worker_id="w1",
    )
    ident = runner._current_identity(state)
    assert len(git_calls) == 1
    assert git_calls[0][:2] == ["ls-remote", "origin"]
    assert forge.get_issue_labels.call_count == 0
    assert ident.base_sha == base_sha
    assert [c.source_sha for c in ident.child_sources] == [sha1, sha2, sha3]

    # Fallback when list_sub_issues raises RelationshipUnavailableError or ForgeGraphQLUnavailableError
    for exc in (
        RelationshipUnavailableError("unavailable"),
        ForgeGraphQLUnavailableError("graphql unavailable"),
    ):
        forge2 = MagicMock()
        forge2.list_sub_issues.side_effect = exc
        forge2.get_issue_labels.return_value = ["status:done"]
        runner2 = SemanticReviewCycleRunner(
            DispatcherConfig(
                parent_issue_number=1230,
                forge=forge2,
                events_log_path=tmp_path / "events.jsonl",
            ),
            ports=SemanticReviewPorts(forge=forge2, verify_ci_fn=lambda *_: None),
            repository_root=tmp_path,
            now=datetime(2026, 1, 1, tzinfo=UTC),
            worker_id="w1",
        )
        runner2._current_identity(state)
        assert forge2.get_issue_labels.call_count == 3

    # Non-zero git ls-remote fails closed with _Stop("inputs_unknown")
    monkeypatch.setattr(
        postcycle_mod,
        "run_git",
        lambda *_a, **_kw: SimpleNamespace(returncode=128, stdout="", stderr="fatal"),
    )
    try:
        runner._current_identity(state)
        raise AssertionError("expected _Stop")
    except _Stop as stop:
        assert stop.status == "inputs_unknown"

    # Custom remote_head_fn preserves per-branch calls
    seen_branches: list[str] = []

    def custom_remote_head(branch: str) -> str | None:
        seen_branches.append(branch)
        return {
            "parent/issue-1230": base_sha,
            b1: sha1,
            b2: sha2,
            b3_legacy: sha3,
        }.get(branch)

    runner_custom = SemanticReviewCycleRunner(
        DispatcherConfig(
            parent_issue_number=1230,
            forge=forge,
            events_log_path=tmp_path / "events.jsonl",
        ),
        ports=SemanticReviewPorts(
            forge=forge,
            verify_ci_fn=lambda *_: None,
            remote_head_fn=custom_remote_head,
        ),
        repository_root=tmp_path,
        now=datetime(2026, 1, 1, tzinfo=UTC),
        worker_id="w1",
    )
    ident_custom = runner_custom._current_identity(state)
    assert len(seen_branches) >= 4
    assert ident_custom.base_sha == base_sha


def test_run_attempt_cleanup_early_return_and_fail_closed(tmp_path: Path, monkeypatch):
    from unittest.mock import MagicMock

    from orchestune.dispatch.config.model import DispatcherConfig
    from orchestune.dispatch.semantic_review import cleanup as cleanup_mod
    from orchestune.dispatch.semantic_review.cleanup import run_attempt_cleanup
    from orchestune.integrator.attempt import OpenAttempt
    from orchestune.integrator.attempt_cleanup import RemoteRefPorts

    cleaner_calls = 0

    class FakeCleaner:
        def __init__(self, *args, **kwargs):
            pass

        def run(self):
            nonlocal cleaner_calls
            cleaner_calls += 1
            return []

    monkeypatch.setattr(cleanup_mod, "AttemptCleaner", FakeCleaner)

    forge = MagicMock()
    cfg = DispatcherConfig(
        parent_issue_number=1230,
        forge=forge,
        events_log_path=tmp_path / "events.jsonl",
    )

    # 1. open_attempts=[] and refs={} -> early return
    res = run_attempt_cleanup(
        cfg,
        forge=forge,
        repository_root=tmp_path,
        worker_id="w1",
        refs=RemoteRefPorts(list_refs=lambda _r, _p: {}),
        open_attempts=[],
    )
    assert res == []
    assert cleaner_calls == 0
    assert forge.list_notice_trusted_authors.call_count == 0

    # 2. Single healthy REVIEW_PENDING attempt runs AttemptCleaner (successor announcement safety)
    healthy = OpenAttempt(
        pr_number=1813,
        temp_branch="integrator/parent-1230/attempt-1",
        base_branch="parent/issue-1230",
        head_sha="a" * 40,
        state=_make_semantic_state(phase="review_pending"),
    )
    res2 = run_attempt_cleanup(
        cfg,
        forge=forge,
        repository_root=tmp_path,
        worker_id="w1",
        refs=RemoteRefPorts(list_refs=lambda _r, _p: {healthy.temp_branch: "a" * 40}),
        open_attempts=[healthy],
    )
    assert res2 == []
    assert cleaner_calls == 1

    # 3. Fail-closed cases: INVALIDATED, >1 attempts, orphaned ref, list_refs=None, open_attempts=None
    invalidated = OpenAttempt(
        pr_number=1814,
        temp_branch="integrator/parent-1230/attempt-2",
        base_branch="parent/issue-1230",
        head_sha="b" * 40,
        state=_make_semantic_state(phase="invalidated"),
    )
    for kwargs in (
        {
            "refs": RemoteRefPorts(
                list_refs=lambda _r, _p: {invalidated.temp_branch: "b" * 40}
            ),
            "open_attempts": [invalidated],
        },
        {
            "refs": RemoteRefPorts(list_refs=lambda _r, _p: {}),
            "open_attempts": [healthy, healthy],
        },
        {
            "refs": RemoteRefPorts(
                list_refs=lambda _r, _p: {"integrator/parent-1230/orphan": "c" * 40}
            ),
            "open_attempts": [],
        },
        {
            "refs": RemoteRefPorts(list_refs=lambda _r, _p: None),
            "open_attempts": [],
        },
        {
            "refs": RemoteRefPorts(list_refs=lambda _r, _p: {}),
            "open_attempts": None,
        },
    ):
        before = cleaner_calls
        run_attempt_cleanup(
            cfg,
            forge=forge,
            repository_root=tmp_path,
            worker_id="w1",
            **kwargs,
        )
        assert cleaner_calls == before + 1
