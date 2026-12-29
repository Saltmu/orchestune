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
    candidate_id: str | None = None,
    evidence_digest: str = "a" * 64,
    expected_set_digest: str = "b" * 64,
    publication_generation: int = 1,
) -> parent_completion.FinalPrValidationGeneration:
    return parent_completion.FinalPrValidationGeneration(
        repo="Saltmu/orchestune",
        target_ref="refs/heads/main",
        main_sha=main_sha,
        pr_head_sha=pr_head_sha,
        candidate_id=candidate_id or f"cand-{main_sha[:8]}-{pr_head_sha[:8]}",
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
        ]
        assert updated.state == parent_completion.FinalPrMergeState.MERGE_PENDING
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


class TestC6bEntrypointWiringAndPersistence:
    """Issue #2676: connect C6b guarded merge, persistence, and recovery to entrypoint."""

    @staticmethod
    def _attach_supported_caps(forge: MagicMock) -> None:
        from orchestune.forge.pr_merge_state import (
            MergeProtectionCapabilities,
            RulesetObservation,
        )

        forge.inspect_merge_protection_capabilities = MagicMock(
            return_value=MergeProtectionCapabilities(
                branch="main",
                source="ruleset",
                required_status_checks=(
                    "ci (ubuntu-latest)",
                    "orchestune/evidence-gate",
                ),
                strict_required_status_checks=True,
                requires_pull_request=True,
                non_fast_forward_blocked=True,
                deletion_blocked=True,
                bypass_actors_count=0,
                current_user_can_bypass="never",
                ruleset_ids=(18755948,),
                ruleset_observations=(
                    RulesetObservation(
                        ruleset_id=18755948,
                        bypass_actors_count=0,
                        current_user_can_bypass="never",
                    ),
                ),
            )
        )

    def test_record_persistence_round_trip_and_corrupt_file_fails_closed(
        self, tmp_path
    ) -> None:
        gen = _generation()
        budget = parent_completion.InvalidationBudget(
            lineage_key="pr-55-main",
            count=1,
            limit=3,
            last_reason="validation_generation_changed",
            previous_generation="old",
            current_generation="new",
            updated_at="2026-12-29T10:00:00+00:00",
        )
        record = parent_completion.FinalPrMergeRecord(
            pr_number=55,
            base_branch="main",
            state=parent_completion.FinalPrMergeState.MERGE_UNKNOWN,
            generation=gen,
            operation_id="op-55-rt",
            merged_sha=None,
            evidence_verified=False,
            hold_reason=None,
            invalidation_budget=budget,
        )
        path = parent_completion.final_pr_merge_state_path(tmp_path, 100)
        parent_completion.save_final_pr_merge_record(path, record)

        loaded = parent_completion.load_final_pr_merge_record(path)
        assert loaded == record

        path.write_text("{corrupt", encoding="utf-8")
        with pytest.raises(ValueError):
            parent_completion.load_final_pr_merge_record(path)

    def test_entrypoint_blocks_on_corrupt_merge_record_without_sending(
        self, fake_forge: MagicMock, tmp_path
    ) -> None:
        path = parent_completion.final_pr_merge_state_path(tmp_path, 100)
        path.write_text("{corrupt", encoding="utf-8")

        res = process_parent_completion(
            100,
            apply=True,
            forge=fake_forge,
            merge_record_path=path,
        )

        fake_forge.merge_pull_request.assert_not_called()
        fake_forge.close_issue.assert_not_called()
        assert res["status"] == "merge_held"
        assert res["hold_reason"] == "merge_record_load_failed"

    @pytest.mark.parametrize(
        "change",
        [
            {"main_sha": "9" * 40},
            {"pr_head_sha": "8" * 40},
            {"candidate_id": "cand-changed"},
            {"evidence_digest": "f" * 64},
            {"publication_generation": 2},
        ],
    )
    def test_entrypoint_generation_change_sends_zero_merges_and_persists(
        self, fake_forge: MagicMock, tmp_path, change: dict
    ) -> None:
        self._attach_supported_caps(fake_forge)
        gen1 = _generation()
        gen2 = _generation(**change)
        path = parent_completion.final_pr_merge_state_path(tmp_path, 100)
        ctx = parent_completion.GuardedMergeContext(
            target_supported=True,
            current_generation=gen2,
            expected_generation_fingerprint=gen1.fingerprint(),
            operation_id="op-55-gen",
            capabilities_ok=True,
            required_checks_passed=True,
            queue_lock_held=True,
        )

        res = process_parent_completion(
            100,
            apply=True,
            forge=fake_forge,
            merge_request=parent_completion.GuardedMergeRequest(
                record=_validated_record(gen1),
                context=ctx,
            ),
            merge_record_path=path,
        )

        fake_forge.merge_pull_request.assert_not_called()
        assert res["status"] == "merge_invalidated"
        persisted = parent_completion.load_final_pr_merge_record(path)
        assert persisted is not None
        assert persisted.state == parent_completion.FinalPrMergeState.INVALIDATED

    def test_entrypoint_capability_loss_sends_zero_merges(
        self, fake_forge: MagicMock, tmp_path
    ) -> None:
        from orchestune.forge.pr_merge_state import MergeProtectionCapabilities

        fake_forge.inspect_merge_protection_capabilities = MagicMock(
            return_value=MergeProtectionCapabilities(
                branch="main",
                source="ruleset",
                required_status_checks=("ci (ubuntu-latest)",),
                strict_required_status_checks=False,
                requires_pull_request=True,
                non_fast_forward_blocked=True,
                deletion_blocked=True,
                bypass_actors_count=0,
                current_user_can_bypass="never",
            )
        )
        gen = _generation()
        path = parent_completion.final_pr_merge_state_path(tmp_path, 100)
        ctx = parent_completion.GuardedMergeContext(
            target_supported=True,
            current_generation=gen,
            expected_generation_fingerprint=gen.fingerprint(),
            operation_id="op-55-cap",
            capabilities_ok=True,
            required_checks_passed=True,
            queue_lock_held=True,
        )

        res = process_parent_completion(
            100,
            apply=True,
            forge=fake_forge,
            merge_request=parent_completion.GuardedMergeRequest(
                record=_validated_record(gen),
                context=ctx,
            ),
            merge_record_path=path,
        )

        fake_forge.merge_pull_request.assert_not_called()
        assert res["status"] == "merge_held"
        assert res["hold_reason"] == "merge_capabilities_unavailable"
        persisted = parent_completion.load_final_pr_merge_record(path)
        assert persisted is not None
        assert persisted.state == parent_completion.FinalPrMergeState.HELD

    def test_entrypoint_save_failure_sends_zero_merges(
        self, fake_forge: MagicMock, tmp_path
    ) -> None:
        self._attach_supported_caps(fake_forge)
        gen = _generation()
        path = parent_completion.final_pr_merge_state_path(tmp_path, 100)

        def _failing_store(_record: parent_completion.FinalPrMergeRecord) -> None:
            raise OSError("disk full")

        ctx = parent_completion.GuardedMergeContext(
            target_supported=True,
            current_generation=gen,
            expected_generation_fingerprint=gen.fingerprint(),
            operation_id="op-55-disk",
            capabilities_ok=True,
            required_checks_passed=True,
            queue_lock_held=True,
            record_store=_failing_store,
        )

        res = process_parent_completion(
            100,
            apply=True,
            forge=fake_forge,
            merge_request=parent_completion.GuardedMergeRequest(
                record=_validated_record(gen),
                context=ctx,
            ),
            merge_record_path=path,
        )

        fake_forge.merge_pull_request.assert_not_called()
        assert res["status"] == "merge_held"
        assert res["hold_reason"] == "record_store_failed"

    def test_entrypoint_lost_response_reconciles_first_with_zero_double_send(
        self, fake_forge: MagicMock, tmp_path
    ) -> None:
        from orchestune.models import PrRecord

        self._attach_supported_caps(fake_forge)
        fake_forge.merge_pull_request.side_effect = TimeoutError("lost response")
        gen = _generation()
        path = parent_completion.final_pr_merge_state_path(tmp_path, 100)
        ctx = parent_completion.GuardedMergeContext(
            target_supported=True,
            current_generation=gen,
            expected_generation_fingerprint=gen.fingerprint(),
            operation_id="op-55-lost",
            capabilities_ok=True,
            required_checks_passed=True,
            queue_lock_held=True,
        )

        first = process_parent_completion(
            100,
            apply=True,
            forge=fake_forge,
            merge_request=parent_completion.GuardedMergeRequest(
                record=_validated_record(gen),
                context=ctx,
            ),
            merge_record_path=path,
        )
        assert first["status"] == "merge_in_flight_stopped"
        assert first["merge_state"] == "MERGE_UNKNOWN"
        assert fake_forge.merge_pull_request.call_count == 1

        # Second call with a fresh VALIDATED record must still reconcile persisted
        # MERGE_UNKNOWN first and MUST NOT resend merge_pull_request.
        fake_forge.get_pull_request.return_value = PrRecord(
            number=55,
            head_ref="parent/issue-100",
            base_ref="main",
            head_sha=gen.pr_head_sha,
            state="MERGED",
            merged_at="2026-12-29T10:01:00Z",
            merge_commit_oid="3" * 40,
            changed_files=(),
            created_at="2026-12-29T09:00:00Z",
            closed_at="2026-12-29T10:01:00Z",
            closes_issue_numbers=(),
            review_decision="APPROVED",
            is_ci_passing=True,
        )
        fake_forge.is_merge_commit_reachable_from.return_value = True

        second = process_parent_completion(
            100,
            apply=True,
            forge=fake_forge,
            merge_request=parent_completion.GuardedMergeRequest(
                record=_validated_record(gen),
                context=ctx,
            ),
            merge_record_path=path,
        )
        assert fake_forge.merge_pull_request.call_count == 1
        fake_forge.get_pull_request.assert_called_once_with(55)
        fake_forge.close_issue.assert_not_called()
        assert second["status"] == "merge_evidence_pending"
        persisted = parent_completion.load_final_pr_merge_record(path)
        assert persisted is not None
        assert (
            persisted.state
            == parent_completion.FinalPrMergeState.MERGED_EVIDENCE_PENDING
        )

    def test_entrypoint_pending_record_blocks_subsequent_operations_via_postcycle(
        self, fake_forge: MagicMock, tmp_path
    ) -> None:
        from orchestune.dispatch.postcycle import _process_parent_completion
        from tests.dispatch_test_factories import make_dispatcher_config

        gen = _generation()
        config = make_dispatcher_config(tmp_path, apply=True, forge=fake_forge)
        path = parent_completion.final_pr_merge_state_path(
            config.run_state_path.parent, config.parent_issue_number
        )
        parent_completion.save_final_pr_merge_record(
            path,
            parent_completion.FinalPrMergeRecord(
                pr_number=55,
                base_branch="main",
                state=parent_completion.FinalPrMergeState.MERGE_PENDING,
                generation=gen,
                operation_id="op-55-pending",
            ),
        )
        fake_forge.get_pull_request.side_effect = TimeoutError("still unreachable")

        phase = _process_parent_completion(config)

        fake_forge.merge_pull_request.assert_not_called()
        fake_forge.create_pull_request.assert_not_called()
        fake_forge.close_issue.assert_not_called()
        assert phase.report is not None
        assert phase.report["status"] == "merge_in_flight_stopped"
        assert phase.report["merge_state"] == "MERGE_UNKNOWN"

    def test_merged_verified_record_still_respects_open_child_gate(
        self, fake_forge: MagicMock, tmp_path
    ) -> None:
        gen = _generation()
        path = parent_completion.final_pr_merge_state_path(tmp_path, 100)
        parent_completion.save_final_pr_merge_record(
            path,
            parent_completion.FinalPrMergeRecord(
                pr_number=55,
                base_branch="main",
                state=parent_completion.FinalPrMergeState.MERGED_VERIFIED,
                generation=gen,
                operation_id="op-55-done",
                evidence_verified=True,
            ),
        )
        fake_forge.list_sub_issues.return_value = [_issue(101, "OPEN")]

        res = process_parent_completion(
            100,
            apply=True,
            forge=fake_forge,
            merge_record_path=path,
        )

        fake_forge.close_issue.assert_not_called()
        assert res["status"] == "waiting_on_children"
        assert res["open_children"] == [101]

    def test_path_only_recovery_keeps_evidence_pending_without_evidence_verifier(
        self, fake_forge: MagicMock, tmp_path
    ) -> None:
        from orchestune.models import PrRecord

        gen = _generation()
        path = parent_completion.final_pr_merge_state_path(tmp_path, 100)
        parent_completion.save_final_pr_merge_record(
            path,
            parent_completion.FinalPrMergeRecord(
                pr_number=55,
                base_branch="main",
                state=parent_completion.FinalPrMergeState.MERGED_EVIDENCE_PENDING,
                generation=gen,
                operation_id="op-55-ev",
            ),
        )
        fake_forge.get_pull_request.return_value = PrRecord(
            number=55,
            head_ref="parent/issue-100",
            base_ref="main",
            head_sha=gen.pr_head_sha,
            state="MERGED",
            merged_at="2026-12-29T10:01:00Z",
            merge_commit_oid="3" * 40,
            changed_files=(),
            created_at="2026-12-29T09:00:00Z",
            closed_at="2026-12-29T10:01:00Z",
            closes_issue_numbers=(),
            review_decision="APPROVED",
            is_ci_passing=True,
        )
        fake_forge.is_merge_commit_reachable_from.return_value = True
        fake_forge.get_merged_pr_timestamp.return_value = "2026-12-29T10:01:00Z"
        fake_forge.get_issue_last_reopened_at.return_value = None
        fake_forge.is_current_branch_tip_merged_into.return_value = True
        fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
        fake_forge.get_issue_state.return_value = "OPEN"

        res = process_parent_completion(
            100,
            apply=True,
            forge=fake_forge,
            merge_record_path=path,
        )

        fake_forge.merge_pull_request.assert_not_called()
        fake_forge.close_issue.assert_not_called()
        assert res["status"] == "merge_evidence_pending"
        persisted = parent_completion.load_final_pr_merge_record(path)
        assert persisted is not None
        assert (
            persisted.state
            == parent_completion.FinalPrMergeState.MERGED_EVIDENCE_PENDING
        )
        assert persisted.evidence_verified is False

    def test_recheck_c6a_capabilities_rejects_missing_evidence_gate(
        self, fake_forge: MagicMock
    ) -> None:
        from orchestune.forge.pr_merge_state import (
            MergeProtectionCapabilities,
            RulesetObservation,
        )

        fake_forge.inspect_merge_protection_capabilities = MagicMock(
            return_value=MergeProtectionCapabilities(
                branch="main",
                source="ruleset",
                required_status_checks=("ci (ubuntu-latest)",),
                strict_required_status_checks=True,
                requires_pull_request=True,
                non_fast_forward_blocked=True,
                deletion_blocked=True,
                bypass_actors_count=0,
                current_user_can_bypass="never",
                ruleset_ids=(18755948,),
                ruleset_observations=(
                    RulesetObservation(
                        ruleset_id=18755948,
                        bypass_actors_count=0,
                        current_user_can_bypass="never",
                    ),
                ),
            )
        )

        ok, reason = parent_completion.recheck_c6a_capabilities(
            fake_forge,
            "main",
            mechanism="ruleset-strict+match-head+evidence-gate",
        )

        assert ok is False
        assert reason == "required_evidence_gate_missing"

    def test_stale_merged_verified_checkpoint_never_authorizes_newer_generation(
        self, fake_forge: MagicMock, tmp_path
    ) -> None:
        gen_old = _generation(main_sha="1" * 40)
        gen_new = _generation(main_sha="9" * 40)
        path = parent_completion.final_pr_merge_state_path(tmp_path, 100)
        parent_completion.save_final_pr_merge_record(
            path,
            parent_completion.FinalPrMergeRecord(
                pr_number=55,
                base_branch="main",
                state=parent_completion.FinalPrMergeState.MERGED_VERIFIED,
                generation=gen_old,
                operation_id="op-55-old",
                evidence_verified=True,
            ),
        )
        stale_ctx = parent_completion.GuardedMergeContext(
            target_supported=True,
            current_generation=gen_new,
            expected_generation_fingerprint=gen_new.fingerprint(),
            operation_id="op-56-new",
            capabilities_ok=True,
            required_checks_passed=True,
            queue_lock_held=True,
        )

        # Even if a request references the newer PR/generation with a mismatched record,
        # the old PR #55 MERGED_VERIFIED checkpoint must never close the parent.
        res = process_parent_completion(
            100,
            apply=True,
            forge=fake_forge,
            merge_request=parent_completion.GuardedMergeRequest(
                record=parent_completion.FinalPrMergeRecord(
                    pr_number=56,
                    base_branch="main",
                    state=parent_completion.FinalPrMergeState.PR_PREPARED,
                    generation=gen_new,
                ),
                context=stale_ctx,
            ),
            merge_record_path=path,
        )

        fake_forge.close_issue.assert_not_called()
        assert res["status"] == "merge_unverified"
        assert res["expected_generation"] == gen_new.fingerprint()

    def test_foreign_generation_evidence_context_never_promotes_evidence_pending(
        self, fake_forge: MagicMock, tmp_path
    ) -> None:
        gen_g1 = _generation(main_sha="1" * 40)
        gen_g2 = _generation(main_sha="9" * 40)
        path = parent_completion.final_pr_merge_state_path(tmp_path, 100)
        parent_completion.save_final_pr_merge_record(
            path,
            parent_completion.FinalPrMergeRecord(
                pr_number=55,
                base_branch="main",
                state=parent_completion.FinalPrMergeState.MERGED_EVIDENCE_PENDING,
                generation=gen_g1,
                operation_id="op-55-g1",
            ),
        )
        g2_ctx = parent_completion.GuardedMergeContext(
            target_supported=True,
            current_generation=gen_g2,
            expected_generation_fingerprint=gen_g2.fingerprint(),
            operation_id="op-55-g2",
            capabilities_ok=True,
            required_checks_passed=True,
            queue_lock_held=True,
            evidence_complete=True,
        )

        res = process_parent_completion(
            100,
            apply=True,
            forge=fake_forge,
            merge_request=parent_completion.GuardedMergeRequest(
                record=parent_completion.FinalPrMergeRecord(
                    pr_number=55,
                    base_branch="main",
                    state=parent_completion.FinalPrMergeState.MERGED_EVIDENCE_PENDING,
                    generation=gen_g2,
                ),
                context=g2_ctx,
            ),
            merge_record_path=path,
        )

        fake_forge.merge_pull_request.assert_not_called()
        fake_forge.close_issue.assert_not_called()
        assert res["status"] == "merge_evidence_pending"
        persisted = parent_completion.load_final_pr_merge_record(path)
        assert persisted is not None
        assert (
            persisted.state
            == parent_completion.FinalPrMergeState.MERGED_EVIDENCE_PENDING
        )
        assert persisted.evidence_verified is False

    def test_revalidated_candidate_replaces_invalidated_checkpoint_and_keeps_budget(
        self, fake_forge: MagicMock, tmp_path
    ) -> None:
        self._attach_supported_caps(fake_forge)
        gen1 = _generation(main_sha="1" * 40)
        gen2 = _generation(main_sha="9" * 40)
        path = parent_completion.final_pr_merge_state_path(tmp_path, 100)
        budget = parent_completion.InvalidationBudget(
            lineage_key="pr-55-main",
            count=1,
            limit=3,
            last_reason="validation_generation_changed",
            previous_generation=gen1.fingerprint(),
            current_generation=gen2.fingerprint(),
        )
        parent_completion.save_final_pr_merge_record(
            path,
            parent_completion.FinalPrMergeRecord(
                pr_number=55,
                base_branch="main",
                state=parent_completion.FinalPrMergeState.INVALIDATED,
                generation=gen1,
                invalidation_budget=budget,
            ),
        )
        ctx = parent_completion.GuardedMergeContext(
            target_supported=True,
            current_generation=gen2,
            expected_generation_fingerprint=gen2.fingerprint(),
            operation_id="op-55-reval",
            capabilities_ok=True,
            required_checks_passed=True,
            queue_lock_held=True,
        )

        res = process_parent_completion(
            100,
            apply=True,
            forge=fake_forge,
            merge_request=parent_completion.GuardedMergeRequest(
                record=_validated_record(gen2),
                context=ctx,
            ),
            merge_record_path=path,
        )

        fake_forge.merge_pull_request.assert_called_once_with(
            55, match_head_commit=gen2.pr_head_sha
        )
        assert res["status"] == "merge_in_flight_stopped"
        assert res["merge_state"] == "MERGE_PENDING"
        persisted = parent_completion.load_final_pr_merge_record(path)
        assert persisted is not None
        assert persisted.invalidation_budget is not None
        assert persisted.invalidation_budget.count == 1

    def test_validated_guarded_merge_blocks_when_child_open_or_reopened(
        self, fake_forge: MagicMock, tmp_path
    ) -> None:
        self._attach_supported_caps(fake_forge)
        gen = _generation()
        path = parent_completion.final_pr_merge_state_path(tmp_path, 100)
        fake_forge.list_sub_issues.return_value = [_issue(101, "OPEN")]
        ctx = parent_completion.GuardedMergeContext(
            target_supported=True,
            current_generation=gen,
            expected_generation_fingerprint=gen.fingerprint(),
            operation_id="op-55-open-child",
            capabilities_ok=True,
            required_checks_passed=True,
            queue_lock_held=True,
        )

        res = process_parent_completion(
            100,
            apply=True,
            forge=fake_forge,
            merge_request=parent_completion.GuardedMergeRequest(
                record=_validated_record(gen),
                context=ctx,
            ),
            merge_record_path=path,
        )

        fake_forge.merge_pull_request.assert_not_called()
        assert res["status"] == "waiting_on_children"
        assert res["open_children"] == [101]
        assert parent_completion.load_final_pr_merge_record(path) is None

    def test_inflight_guarded_merge_still_reconciles_with_open_child(
        self, fake_forge: MagicMock, tmp_path
    ) -> None:
        from orchestune.models import PrRecord

        gen = _generation()
        path = parent_completion.final_pr_merge_state_path(tmp_path, 100)
        parent_completion.save_final_pr_merge_record(
            path,
            parent_completion.FinalPrMergeRecord(
                pr_number=55,
                base_branch="main",
                state=parent_completion.FinalPrMergeState.MERGE_PENDING,
                generation=gen,
                operation_id="op-55-inflight-open-child",
            ),
        )
        fake_forge.list_sub_issues.return_value = [_issue(101, "OPEN")]
        fake_forge.get_pull_request.return_value = PrRecord(
            number=55,
            head_ref="parent/issue-100",
            base_ref="main",
            head_sha=gen.pr_head_sha,
            state="MERGED",
            merged_at="2026-12-29T10:01:00Z",
            merge_commit_oid="3" * 40,
            changed_files=(),
            created_at="2026-12-29T09:00:00Z",
            closed_at="2026-12-29T10:01:00Z",
            closes_issue_numbers=(),
            review_decision="APPROVED",
            is_ci_passing=True,
        )
        fake_forge.is_merge_commit_reachable_from.return_value = True

        res = process_parent_completion(
            100,
            apply=True,
            forge=fake_forge,
            merge_record_path=path,
        )

        fake_forge.merge_pull_request.assert_not_called()
        fake_forge.get_pull_request.assert_called_once_with(55)
        fake_forge.close_issue.assert_not_called()
        assert res["status"] == "merge_evidence_pending"

    def test_missing_checkpoint_with_merge_record_path_refuses_unverified_close(
        self, fake_forge: MagicMock, tmp_path
    ) -> None:
        path = parent_completion.final_pr_merge_state_path(tmp_path, 100)
        assert not path.exists()
        fake_forge.list_sub_issues.return_value = [_issue(101, "CLOSED")]
        fake_forge.get_merged_pr_timestamp.return_value = "2026-12-29T10:01:00Z"
        fake_forge.get_issue_last_reopened_at.return_value = None
        fake_forge.is_current_branch_tip_merged_into.return_value = True
        fake_forge.get_issue_state.return_value = "OPEN"

        res = process_parent_completion(
            100,
            apply=True,
            forge=fake_forge,
            merge_record_path=path,
        )

        fake_forge.close_issue.assert_not_called()
        assert res["status"] == "merge_unverified"
        assert res["expected_generation"] is None
        assert res["merge_state"] is None
