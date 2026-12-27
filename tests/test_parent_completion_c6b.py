"""Issue #2621 (C6b): fail-closed final PR conditional merge state machine tests."""

from __future__ import annotations

import subprocess
from unittest.mock import ANY, MagicMock

import pytest

import orchestune.integrator.parent_completion as parent_completion
from orchestune.infra.git_cli import MergeProbeResult, MergeProbeStatus
from orchestune.integrator.parent_branch_state import VerifiedMergeState
from orchestune.integrator.parent_completion import process_parent_completion
from orchestune.models import IssueRecord


@pytest.fixture(autouse=True)
def _stub_probe_merge_conflicts_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        parent_completion,
        "probe_merge_conflicts",
        lambda base, head, **kwargs: MergeProbeResult(MergeProbeStatus.clean, (), ""),
    )


def _issue(number: int, state: str) -> IssueRecord:
    return IssueRecord(
        number=number,
        title=f"Issue {number}",
        body="",
        labels=(),
        created_at="2026-07-13T00:00:00Z",
        state=state,
    )


def _noop_store(_record: parent_completion.FinalPrMergeRecord) -> None:
    return None


def _generation(
    *,
    main_sha: str = "1" * 40,
    pr_head_sha: str = "2" * 40,
    evidence_digest: str = "a" * 64,
    expected_set_digest: str = "b" * 64,
    publication_generation: int = 1,
) -> parent_completion.FinalPrValidationGeneration:
    return parent_completion.FinalPrValidationGeneration(
        repo="Saltmu/orchestune",
        target_ref="refs/heads/main",
        main_sha=main_sha,
        pr_head_sha=pr_head_sha,
        candidate_id=f"cand-{main_sha[:8]}-{pr_head_sha[:8]}",
        evidence_digest=evidence_digest,
        expected_set_digest=expected_set_digest,
        publication_generation=publication_generation,
        mechanism="ruleset-strict+match-head+evidence-gate",
    )


def _validated_record(
    gen: parent_completion.FinalPrValidationGeneration,
    *,
    budget: parent_completion.InvalidationBudget | None = None,
) -> parent_completion.FinalPrMergeRecord:
    return parent_completion.FinalPrMergeRecord(
        pr_number=55,
        base_branch="main",
        state=parent_completion.FinalPrMergeState.VALIDATED,
        generation=gen,
        invalidation_budget=budget,
    )


class TestC6bGuardedFinalPrMerge:
    def test_merged_pr_without_verified_evidence_never_closes_parent(
        self, fake_forge: MagicMock
    ) -> None:
        fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
        fake_forge.get_merged_pr_timestamp.return_value = "2026-12-27T10:00:00Z"
        fake_forge.get_issue_last_reopened_at.return_value = None
        fake_forge.is_current_branch_tip_merged_into.return_value = True
        fake_forge.get_issue_state.return_value = "OPEN"

        gen = _generation()
        unverified = VerifiedMergeState(
            state="MERGED_EVIDENCE_PENDING",
            generation=gen.fingerprint(),
            evidence_verified=False,
        )

        res = process_parent_completion(
            100,
            apply=True,
            forge=fake_forge,
            expected_generation=gen.fingerprint(),
            verified_merge=unverified,
        )

        fake_forge.close_issue.assert_not_called()
        assert res["status"] == "merge_unverified"

    def test_merged_pr_with_generation_mismatch_never_closes_parent(
        self, fake_forge: MagicMock
    ) -> None:
        fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
        fake_forge.get_merged_pr_timestamp.return_value = "2026-12-27T10:00:00Z"
        fake_forge.get_issue_last_reopened_at.return_value = None
        fake_forge.is_current_branch_tip_merged_into.return_value = True
        fake_forge.get_issue_state.return_value = "OPEN"

        gen_old = _generation(evidence_digest="a" * 64)
        gen_new = _generation(evidence_digest="c" * 64)
        mismatched = VerifiedMergeState(
            state="MERGED_VERIFIED",
            generation=gen_old.fingerprint(),
            evidence_verified=True,
        )

        res = process_parent_completion(
            100,
            apply=True,
            forge=fake_forge,
            expected_generation=gen_new.fingerprint(),
            verified_merge=mismatched,
        )

        fake_forge.close_issue.assert_not_called()
        assert res["status"] == "merge_unverified"

    def test_merged_pr_with_verified_evidence_and_matching_generation_closes_once(
        self, fake_forge: MagicMock
    ) -> None:
        fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
        fake_forge.get_merged_pr_timestamp.return_value = "2026-12-27T10:00:00Z"
        fake_forge.get_issue_last_reopened_at.return_value = None
        fake_forge.is_current_branch_tip_merged_into.return_value = True
        fake_forge.get_issue_state.return_value = "OPEN"

        gen = _generation()
        verified = VerifiedMergeState(
            state="MERGED_VERIFIED",
            generation=gen.fingerprint(),
            evidence_verified=True,
        )

        res = process_parent_completion(
            100,
            apply=True,
            forge=fake_forge,
            expected_generation=gen.fingerprint(),
            verified_merge=verified,
        )

        fake_forge.close_issue.assert_called_once_with(100, "completed", comment=ANY)
        assert res["status"] == "parent_closed"

    @pytest.mark.parametrize(
        ("override", "expected_reason"),
        [
            ({"record_store": None}, "record_store_missing"),
            ({"target_supported": False}, "target_environment_not_supported"),
            ({"capabilities_ok": False}, "merge_capabilities_unavailable"),
            ({"queue_lock_held": False}, "queue_lock_lost"),
            ({"required_checks_passed": False}, "required_checks_not_passed"),
        ],
    )
    def test_fail_closed_gates_block_merge(
        self, fake_forge: MagicMock, override: dict, expected_reason: str
    ) -> None:
        gen = _generation()
        ctx_kwargs: dict = {
            "target_supported": True,
            "current_generation": gen,
            "expected_generation_fingerprint": gen.fingerprint(),
            "operation_id": "op-55-1",
            "capabilities_ok": True,
            "required_checks_passed": True,
            "queue_lock_held": True,
            "record_store": _noop_store,
        }
        ctx_kwargs.update(override)
        ctx = parent_completion.GuardedMergeContext(**ctx_kwargs)

        updated = parent_completion.advance_final_pr_merge_state(
            _validated_record(gen), ctx, fake_forge
        )

        fake_forge.merge_pull_request.assert_not_called()
        assert updated.state == parent_completion.FinalPrMergeState.HELD
        assert updated.hold_reason == expected_reason

    @pytest.mark.parametrize(
        "change",
        [
            {"main_sha": "9" * 40},
            {"pr_head_sha": "8" * 40},
            {"evidence_digest": "f" * 64},
            {"publication_generation": 2},
        ],
    )
    def test_generation_change_invalidates_and_consumes_budget(
        self, fake_forge: MagicMock, change: dict
    ) -> None:
        gen1 = _generation()
        gen2 = _generation(**change)
        budget = parent_completion.InvalidationBudget(
            lineage_key="pr-55-main", count=0, limit=2
        )
        ctx = parent_completion.GuardedMergeContext(
            target_supported=True,
            current_generation=gen2,
            expected_generation_fingerprint=gen1.fingerprint(),
            operation_id="op-55-1",
            capabilities_ok=True,
            required_checks_passed=True,
            queue_lock_held=True,
            record_store=_noop_store,
        )

        updated = parent_completion.advance_final_pr_merge_state(
            _validated_record(gen1, budget=budget), ctx, fake_forge
        )

        fake_forge.merge_pull_request.assert_not_called()
        assert updated.state == parent_completion.FinalPrMergeState.INVALIDATED
        assert updated.invalidation_budget is not None
        assert updated.invalidation_budget.count == 1
        assert updated.invalidation_budget.previous_generation == gen1.fingerprint()
        assert updated.invalidation_budget.current_generation == gen2.fingerprint()

    def test_invalidation_budget_exhaustion_holds_without_reset(
        self, fake_forge: MagicMock
    ) -> None:
        gen1 = _generation()
        gen2 = _generation(main_sha="9" * 40)
        budget = parent_completion.InvalidationBudget(
            lineage_key="pr-55-main", count=1, limit=2
        )
        ctx = parent_completion.GuardedMergeContext(
            target_supported=True,
            current_generation=gen2,
            expected_generation_fingerprint=gen1.fingerprint(),
            operation_id="op-55-2",
            capabilities_ok=True,
            required_checks_passed=True,
            queue_lock_held=True,
            record_store=_noop_store,
        )

        updated = parent_completion.advance_final_pr_merge_state(
            _validated_record(gen1, budget=budget), ctx, fake_forge
        )

        fake_forge.merge_pull_request.assert_not_called()
        assert updated.state == parent_completion.FinalPrMergeState.HELD
        assert updated.hold_reason == "invalidation_budget_exhausted"
        assert updated.invalidation_budget is not None
        assert updated.invalidation_budget.count == 2

    def test_validated_merge_persists_checkpoints_before_calling_merge_with_match_head(
        self, fake_forge: MagicMock
    ) -> None:
        persisted: list[parent_completion.FinalPrMergeState] = []

        def _store(rec: parent_completion.FinalPrMergeRecord) -> None:
            persisted.append(rec.state)

        gen = _generation()
        ctx = parent_completion.GuardedMergeContext(
            target_supported=True,
            current_generation=gen,
            expected_generation_fingerprint=gen.fingerprint(),
            operation_id="op-55-ok",
            capabilities_ok=True,
            required_checks_passed=True,
            queue_lock_held=True,
            record_store=_store,
        )

        updated = parent_completion.advance_final_pr_merge_state(
            _validated_record(gen), ctx, fake_forge
        )

        fake_forge.merge_pull_request.assert_called_once_with(
            55, match_head_commit=gen.pr_head_sha
        )
        assert persisted == [
            parent_completion.FinalPrMergeState.MERGE_AUTHORIZED,
            parent_completion.FinalPrMergeState.MERGE_PENDING,
            parent_completion.FinalPrMergeState.MERGED_EVIDENCE_PENDING,
        ]
        assert (
            updated.state == parent_completion.FinalPrMergeState.MERGED_EVIDENCE_PENDING
        )
        assert updated.operation_id == "op-55-ok"

    @pytest.mark.parametrize(
        "exc",
        [
            TimeoutError("lost response"),
            OSError("network reset"),
            subprocess.TimeoutExpired(cmd=["gh", "pr", "merge"], timeout=30),
            subprocess.CalledProcessError(
                1, ["gh", "pr", "merge"], stderr="connection"
            ),
        ],
    )
    def test_merge_transport_errors_transition_to_merge_unknown_without_retry(
        self, fake_forge: MagicMock, exc: Exception
    ) -> None:
        fake_forge.merge_pull_request.side_effect = exc
        gen = _generation()
        ctx = parent_completion.GuardedMergeContext(
            target_supported=True,
            current_generation=gen,
            expected_generation_fingerprint=gen.fingerprint(),
            operation_id="op-55-timeout",
            capabilities_ok=True,
            required_checks_passed=True,
            queue_lock_held=True,
            record_store=_noop_store,
        )

        updated = parent_completion.advance_final_pr_merge_state(
            _validated_record(gen), ctx, fake_forge
        )

        assert fake_forge.merge_pull_request.call_count == 1
        assert updated.state == parent_completion.FinalPrMergeState.MERGE_UNKNOWN
        assert updated.operation_id == "op-55-timeout"

    @pytest.mark.parametrize(
        "initial_state",
        [
            parent_completion.FinalPrMergeState.MERGE_UNKNOWN,
            parent_completion.FinalPrMergeState.MERGE_AUTHORIZED,
            parent_completion.FinalPrMergeState.MERGE_PENDING,
        ],
    )
    @pytest.mark.parametrize(
        ("outcome", "expected_state", "expected_verified"),
        [
            (
                "merged_evidence_pending",
                parent_completion.FinalPrMergeState.MERGED_EVIDENCE_PENDING,
                False,
            ),
            (
                "merged_verified",
                parent_completion.FinalPrMergeState.MERGED_VERIFIED,
                True,
            ),
            (
                "unmerged_invalidated",
                parent_completion.FinalPrMergeState.INVALIDATED,
                False,
            ),
            (
                "unknown",
                parent_completion.FinalPrMergeState.MERGE_UNKNOWN,
                False,
            ),
            (
                None,
                parent_completion.FinalPrMergeState.MERGE_UNKNOWN,
                False,
            ),
            (
                "mismatch",
                parent_completion.FinalPrMergeState.HELD,
                False,
            ),
        ],
    )
    def test_inflight_checkpoints_reconcile_without_remerging(
        self,
        fake_forge: MagicMock,
        initial_state: parent_completion.FinalPrMergeState,
        outcome: str | None,
        expected_state: parent_completion.FinalPrMergeState,
        expected_verified: bool,
    ) -> None:
        gen = _generation()
        record = parent_completion.FinalPrMergeRecord(
            pr_number=55,
            base_branch="main",
            state=initial_state,
            generation=gen,
            operation_id="op-55-timeout",
        )
        ctx = parent_completion.GuardedMergeContext(
            target_supported=True,
            current_generation=gen,
            expected_generation_fingerprint=gen.fingerprint(),
            operation_id="op-55-timeout",
            capabilities_ok=True,
            required_checks_passed=True,
            queue_lock_held=True,
            record_store=_noop_store,
            reconcile_outcome=outcome,
        )

        updated = parent_completion.advance_final_pr_merge_state(
            record, ctx, fake_forge
        )

        fake_forge.merge_pull_request.assert_not_called()
        assert updated.state == expected_state
        assert updated.evidence_verified is expected_verified

    def test_merged_evidence_pending_promotes_to_verified_without_remerge(
        self, fake_forge: MagicMock
    ) -> None:
        gen = _generation()
        record = parent_completion.FinalPrMergeRecord(
            pr_number=55,
            base_branch="main",
            state=parent_completion.FinalPrMergeState.MERGED_EVIDENCE_PENDING,
            generation=gen,
            operation_id="op-55-ok",
        )
        ctx = parent_completion.GuardedMergeContext(
            target_supported=True,
            current_generation=gen,
            expected_generation_fingerprint=gen.fingerprint(),
            operation_id="op-55-ok",
            capabilities_ok=True,
            required_checks_passed=True,
            queue_lock_held=True,
            record_store=_noop_store,
            evidence_complete=True,
        )

        updated = parent_completion.advance_final_pr_merge_state(
            record, ctx, fake_forge
        )

        fake_forge.merge_pull_request.assert_not_called()
        assert updated.state == parent_completion.FinalPrMergeState.MERGED_VERIFIED
        assert updated.evidence_verified is True

    def test_reconciled_unmerged_invalidated_consumes_budget_and_holds_at_limit(
        self, fake_forge: MagicMock
    ) -> None:
        gen = _generation()
        budget = parent_completion.InvalidationBudget(
            lineage_key="pr-55-main", count=2, limit=3
        )
        record = parent_completion.FinalPrMergeRecord(
            pr_number=55,
            base_branch="main",
            state=parent_completion.FinalPrMergeState.MERGE_UNKNOWN,
            generation=gen,
            operation_id="op-55-recon",
            invalidation_budget=budget,
        )
        ctx = parent_completion.GuardedMergeContext(
            target_supported=True,
            current_generation=gen,
            expected_generation_fingerprint=gen.fingerprint(),
            operation_id="op-55-recon",
            capabilities_ok=True,
            required_checks_passed=True,
            queue_lock_held=True,
            record_store=_noop_store,
            reconcile_outcome="unmerged_invalidated",
        )

        updated = parent_completion.advance_final_pr_merge_state(
            record, ctx, fake_forge
        )

        fake_forge.merge_pull_request.assert_not_called()
        assert updated.state == parent_completion.FinalPrMergeState.HELD
        assert updated.hold_reason == "invalidation_budget_exhausted"
        assert updated.invalidation_budget is not None
        assert updated.invalidation_budget.count == 3
        assert updated.invalidation_budget.last_reason == "reconciled_merge_invalidated"
