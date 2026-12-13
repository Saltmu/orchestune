"""#2435: マージ済み子PRのブランチ削除後、レビュー照合は子HEADで行う。

親への到達性検証はマージコミットOID、Outcome/レビュー照合は同じPRの
head_sha、という2種類のSHAを分ける。事前ゲート（steps）と最終ゲート
（step_preflight）の両方で同じ判定になることを固定する。
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from orchestune.integrator import steps as steps_mod
from orchestune.integrator.proofs import TaskIntegrationProof
from orchestune.integrator.review_gate import (
    REASON_INTEGRATION_EVIDENCE_MISSING,
    REASON_LOOKUP_UNKNOWN,
    REASON_SHA_MISMATCH,
    ChildReviewGateFailure,
    ChildReviewGateInput,
    decide_child_review_gate,
)
from orchestune.integrator.step_preflight import (
    build_child_review_gate_input,
    build_child_review_gate_inputs,
    verify_already_integrated,
)
from orchestune.integrator.steps import MergeAndTestStep
from orchestune.integrator.types import (
    IntegrationContext,
    IntegrationStatus,
    IntegratorConfig,
)
from orchestune.models import IssueRecord, PrRecord, Task
from orchestune.outcome_record import (
    OutcomeLookupResult,
    OutcomeLookupState,
    OutcomeRecord,
    ReviewSummary,
)
from orchestune.task_branch_resolution import (
    CanonicalBranchState,
    ResolutionSource,
    TaskBranchResolution,
)

CHILD_HEAD = "a" * 40
MERGE_OID = "b" * 40
OTHER_OID = "c" * 40
BRANCH = "task/issue-42-task-a"
BASE = "parent/issue-100"


def _task() -> Task:
    return Task(
        issue_number=42,
        subtask_id="task-a",
        footprint=(),
        symbols=(),
        risk=False,
        priority="normal",
        progress_partial=False,
        status_labels=("status:done",),
        created_at="2026-12-01T00:00:00Z",
    )


def _outcome(head_sha: str = CHILD_HEAD, pr: int | None = 200) -> OutcomeLookupResult:
    record = OutcomeRecord(
        result="done",
        issue=42,
        pr=pr,
        head_sha=head_sha,
        review=ReviewSummary(
            bot="codex", rounds=1, verdict="pass", reviewed_head_sha=head_sha
        ),
    )
    return OutcomeLookupResult(state=OutcomeLookupState.FOUND, record=record)


def _merged_pr(
    number: int = 200,
    *,
    head_sha: str = CHILD_HEAD,
    merge_commit_oid: str = MERGE_OID,
    merged_at: str = "2026-12-01T12:00:00Z",
) -> PrRecord:
    return PrRecord(
        number=number,
        head_ref=BRANCH,
        changed_files=(),
        state="MERGED",
        base_ref=BASE,
        merged_at=merged_at,
        merge_commit_oid=merge_commit_oid,
        head_sha=head_sha,
        is_cross_repository=False,
        closes_issue_numbers=(42,),
    )


def _recovery_resolution(pr: PrRecord | None = None) -> TaskBranchResolution:
    return TaskBranchResolution(
        issue_number=42,
        canonical_branch=BRANCH,
        branch_name=BRANCH,
        source=ResolutionSource.PR_FALLBACK,
        canonical_state=CanonicalBranchState.ABSENT,
        pr=_merged_pr() if pr is None else pr,
    )


class TestBuildChildReviewGateInput:
    def test_recovery_uses_child_head_not_merge_oid(self) -> None:
        built = build_child_review_gate_input(
            _task(), MERGE_OID, _recovery_resolution(), _outcome()
        )
        assert isinstance(built, ChildReviewGateInput)
        assert built.expected_commit_oid == CHILD_HEAD
        assert decide_child_review_gate([built]).passed

    def test_recovery_squash_merge_oid_also_uses_child_head(self) -> None:
        squash_oid = "d" * 40
        built = build_child_review_gate_input(
            _task(),
            squash_oid,
            _recovery_resolution(_merged_pr(merge_commit_oid=squash_oid)),
            _outcome(),
        )
        assert isinstance(built, ChildReviewGateInput)
        assert built.expected_commit_oid == CHILD_HEAD
        assert decide_child_review_gate([built]).passed

    def test_unmerged_fallback_uses_fetched_oid(self) -> None:
        open_pr = PrRecord(
            number=200,
            head_ref="feat/issue-42-task-a",
            changed_files=(),
            state="OPEN",
            head_sha=OTHER_OID,
            is_cross_repository=False,
            closes_issue_numbers=(42,),
        )
        resolution = TaskBranchResolution(
            issue_number=42,
            canonical_branch=BRANCH,
            branch_name="feat/issue-42-task-a",
            source=ResolutionSource.PR_FALLBACK,
            canonical_state=CanonicalBranchState.ABSENT,
            pr=open_pr,
        )
        built = build_child_review_gate_input(
            _task(), CHILD_HEAD, resolution, _outcome()
        )
        assert isinstance(built, ChildReviewGateInput)
        assert built.expected_commit_oid == CHILD_HEAD

    def test_canonical_present_uses_fetched_oid(self) -> None:
        resolution = TaskBranchResolution(
            issue_number=42,
            canonical_branch=BRANCH,
            branch_name=BRANCH,
            source=ResolutionSource.CANONICAL,
            canonical_state=CanonicalBranchState.PRESENT,
            pr=None,
        )
        built = build_child_review_gate_input(
            _task(), CHILD_HEAD, resolution, _outcome()
        )
        assert isinstance(built, ChildReviewGateInput)
        assert built.expected_commit_oid == CHILD_HEAD

    def test_recovery_outcome_pr_mismatch_fails_closed(self) -> None:
        built = build_child_review_gate_input(
            _task(), MERGE_OID, _recovery_resolution(), _outcome(pr=999)
        )
        assert isinstance(built, ChildReviewGateFailure)
        assert built.reason == REASON_INTEGRATION_EVIDENCE_MISSING

    def test_recovery_without_outcome_pr_number_is_allowed(self) -> None:
        built = build_child_review_gate_input(
            _task(), MERGE_OID, _recovery_resolution(), _outcome(pr=None)
        )
        assert isinstance(built, ChildReviewGateInput)
        assert built.expected_commit_oid == CHILD_HEAD

    def test_recovery_invalid_head_sha_fails_closed(self) -> None:
        built = build_child_review_gate_input(
            _task(),
            MERGE_OID,
            _recovery_resolution(_merged_pr(head_sha="")),
            _outcome(),
        )
        assert isinstance(built, ChildReviewGateFailure)
        assert built.reason == REASON_INTEGRATION_EVIDENCE_MISSING

    def test_recovery_pair_mismatch_fails_closed(self) -> None:
        """統合対象OIDとマージOIDが食い違う証跡の組は通さない。"""
        built = build_child_review_gate_input(
            _task(), OTHER_OID, _recovery_resolution(), _outcome()
        )
        assert isinstance(built, ChildReviewGateFailure)
        assert built.reason == REASON_INTEGRATION_EVIDENCE_MISSING

    def test_recovery_swapped_child_head_is_sha_mismatch(self) -> None:
        built = build_child_review_gate_input(
            _task(),
            MERGE_OID,
            _recovery_resolution(),
            _outcome(head_sha=OTHER_OID),
        )
        assert isinstance(built, ChildReviewGateInput)
        decision = decide_child_review_gate([built])
        assert not decision.passed
        assert decision.failures[0].reason == REASON_SHA_MISMATCH


def _context(tmp_path: Path, forge: MagicMock) -> IntegrationContext:
    config = IntegratorConfig(
        parent_issue_number=100,
        repository_root=tmp_path,
        forge=forge,
        apply=True,
        child_review_gate="required",
    )
    return IntegrationContext(
        config=config,
        repository_root=tmp_path,
        original_root=tmp_path,
        base_branch=f"origin/{BASE}",
        temp_branch="integration/temp",
        active_done_tasks=[_task()],
        merged_tasks=["task-a"],
    )


def _forge_for_recovery() -> MagicMock:
    forge = MagicMock()
    forge.get_issue.return_value = IssueRecord(
        number=42,
        title="child",
        body="",
        state="OPEN",
        labels=("status:done",),
        created_at="2026-12-01T00:00:00Z",
        parent={"number": 100},
    )
    forge.get_issue_last_reopened_at.return_value = None
    forge.is_merge_commit_reachable_from.return_value = True
    forge.list_merged_prs_for_base.return_value = [_merged_pr()]
    return forge


class TestFinalGate:
    def test_proof_with_resolution_passes_and_verify_uses_merge_oid(
        self, tmp_path: Path
    ) -> None:
        forge = _forge_for_recovery()
        ctx = _context(tmp_path, forge)
        proof = TaskIntegrationProof(
            issue_number=42,
            subtask_id="task-a",
            branch_name=BRANCH,
            source_sha=MERGE_OID,
            source=ResolutionSource.PR_FALLBACK,
            resolution=_recovery_resolution(),
        )
        ctx.merged_task_proofs[42] = proof
        ctx.task_merge_receipts[42] = proof.merge_receipt

        inputs, failures = build_child_review_gate_inputs(
            ctx, fetch_outcome=lambda _forge, _issue: _outcome()
        )
        assert failures == []
        assert inputs[0].expected_commit_oid == CHILD_HEAD
        assert decide_child_review_gate(inputs).passed

        assert verify_already_integrated(ctx)
        forge.is_merge_commit_reachable_from.assert_called_with(MERGE_OID, BASE)

    def _restart_ctx(self, tmp_path: Path, forge: MagicMock) -> IntegrationContext:
        ctx = _context(tmp_path, forge)
        proof = TaskIntegrationProof(
            issue_number=42,
            subtask_id="task-a",
            branch_name=BRANCH,
            source_sha=MERGE_OID,
            source=ResolutionSource.PR_FALLBACK,
            resolution=None,
        )
        ctx.merged_task_proofs[42] = proof
        ctx.task_merge_receipts[42] = proof.merge_receipt
        return ctx

    def test_restart_requeries_merged_pr_and_passes(self, tmp_path: Path) -> None:
        forge = _forge_for_recovery()
        ctx = self._restart_ctx(tmp_path, forge)
        inputs, failures = build_child_review_gate_inputs(
            ctx, fetch_outcome=lambda _forge, _issue: _outcome()
        )
        assert failures == []
        assert inputs[0].expected_commit_oid == CHILD_HEAD
        assert decide_child_review_gate(inputs).passed
        forge.list_merged_prs_for_base.assert_called_once_with(BASE)

    def test_restart_fetched_head_proof_skips_requery(self, tmp_path: Path) -> None:
        """Outcome HEADと統合OIDが一致する通常証明では再照会しない。"""
        forge = _forge_for_recovery()
        ctx = self._restart_ctx(tmp_path, forge)
        inputs, failures = build_child_review_gate_inputs(
            ctx,
            fetch_outcome=lambda _forge, _issue: _outcome(head_sha=MERGE_OID),
        )
        assert failures == []
        assert inputs[0].expected_commit_oid == MERGE_OID
        forge.list_merged_prs_for_base.assert_not_called()

    def test_restart_ambiguous_match_fails_closed(self, tmp_path: Path) -> None:
        forge = _forge_for_recovery()
        forge.list_merged_prs_for_base.return_value = [
            _merged_pr(200),
            _merged_pr(201),
        ]
        ctx = self._restart_ctx(tmp_path, forge)
        inputs, failures = build_child_review_gate_inputs(
            ctx, fetch_outcome=lambda _forge, _issue: _outcome()
        )
        assert inputs == []
        assert failures[0].reason == REASON_INTEGRATION_EVIDENCE_MISSING

    def test_restart_missing_match_fails_closed(self, tmp_path: Path) -> None:
        forge = _forge_for_recovery()
        forge.list_merged_prs_for_base.return_value = []
        ctx = self._restart_ctx(tmp_path, forge)
        inputs, failures = build_child_review_gate_inputs(
            ctx, fetch_outcome=lambda _forge, _issue: _outcome()
        )
        assert inputs == []
        assert failures[0].reason == REASON_INTEGRATION_EVIDENCE_MISSING

    def test_restart_unreachable_merge_fails_closed(self, tmp_path: Path) -> None:
        forge = _forge_for_recovery()
        forge.is_merge_commit_reachable_from.return_value = False
        ctx = self._restart_ctx(tmp_path, forge)
        inputs, failures = build_child_review_gate_inputs(
            ctx, fetch_outcome=lambda _forge, _issue: _outcome()
        )
        assert inputs == []
        assert failures[0].reason == REASON_INTEGRATION_EVIDENCE_MISSING

    def test_restart_pre_reopen_merge_fails_closed(self, tmp_path: Path) -> None:
        forge = _forge_for_recovery()
        forge.get_issue_last_reopened_at.return_value = "2026-12-02T00:00:00Z"
        ctx = self._restart_ctx(tmp_path, forge)
        inputs, failures = build_child_review_gate_inputs(
            ctx, fetch_outcome=lambda _forge, _issue: _outcome()
        )
        assert inputs == []
        assert failures[0].reason == REASON_INTEGRATION_EVIDENCE_MISSING

    def test_restart_lookup_error_is_lookup_unknown(self, tmp_path: Path) -> None:
        forge = _forge_for_recovery()
        forge.list_merged_prs_for_base.side_effect = RuntimeError("api down")
        ctx = self._restart_ctx(tmp_path, forge)
        inputs, failures = build_child_review_gate_inputs(
            ctx, fetch_outcome=lambda _forge, _issue: _outcome()
        )
        assert inputs == []
        assert failures[0].reason == REASON_LOOKUP_UNKNOWN


class TestPreflightGate:
    def _merger(self, resolution: TaskBranchResolution, source_sha: str):
        merger = MagicMock()
        merger._check_task_blocking.return_value = None
        merger._resolve_and_fetch_task_branch.return_value = (
            resolution,
            True,
            source_sha,
            "",
        )
        return merger

    def test_preflight_recovery_passes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        forge = _forge_for_recovery()
        ctx = _context(tmp_path, forge)
        ctx.merged_tasks = []
        monkeypatch.setattr(
            steps_mod,
            "fetch_child_review_gate_outcome",
            lambda _forge, _issue: _outcome(),
        )
        report = MergeAndTestStep._preflight_child_review_gate(
            ctx, self._merger(_recovery_resolution(), MERGE_OID)
        )
        assert report is None

    def test_preflight_failure_only_still_blocks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """入力が空でもbuilder失敗があれば成功にしない。"""
        forge = _forge_for_recovery()
        forge.get_issue_labels.return_value = ()
        ctx = _context(tmp_path, forge)
        ctx.merged_tasks = []
        monkeypatch.setattr(
            steps_mod,
            "fetch_child_review_gate_outcome",
            lambda _forge, _issue: _outcome(pr=999),
        )
        report = MergeAndTestStep._preflight_child_review_gate(
            ctx, self._merger(_recovery_resolution(), MERGE_OID)
        )
        assert report is not None
        assert report["status"] == IntegrationStatus.REVIEW_GATE_BLOCKED
