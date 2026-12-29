from io import StringIO
from unittest.mock import Mock

import pytest

from orchestune.dispatch import dispatcher
from orchestune.dispatch import loop as _loop
from orchestune.dispatch.loop import DispatchLoopOptions, run_dispatch_loop
from orchestune.dispatch.result import PhaseResult, PhaseStatus
from orchestune.issue_parsing import ChildDiscoveryResult
from orchestune.labels import StatusLabel
from tests.test_dispatch_loop import (
    ClockEvent,
    DispatcherConfig,
    RunState,
    child,
    outcome,
)


@pytest.fixture
def config(tmp_path):
    return DispatcherConfig(
        parent_issue_number=42,
        apply=True,
        forge=Mock(),
        ci_command="true",
        run_state_path=tmp_path / "state.json",
        events_log_path=tmp_path / "events.jsonl",
        report_dir=tmp_path / "reports",
        dispatch_remote_lock="off",
    )


@pytest.fixture
def runtime():
    clock = ClockEvent()
    return _loop._LoopRuntime(
        monotonic=lambda: clock.now,
        wall_clock=lambda: 100 + clock.now,
        event_factory=lambda: clock,
        stderr=StringIO(),
        load_run_state_readonly=Mock(return_value=RunState()),
        find_children_by_parent=Mock(
            return_value=ChildDiscoveryResult(
                [child(StatusLabel.QUEUED, number=101)], True
            )
        ),
    )


def test_default_loop_waits_past_final_pr_ready_until_parent_closed(config, runtime):
    run = Mock(
        side_effect=[
            outcome(
                phases=[
                    PhaseResult(
                        "process_parent_completion",
                        PhaseStatus.SUCCESS,
                        {"status": "final_pr_ready", "pr_number": 99},
                    )
                ]
            ),
            outcome(
                phases=[
                    PhaseResult(
                        "process_parent_completion",
                        PhaseStatus.SUCCESS,
                        {"status": "final_pr_ready", "pr_number": 99},
                    )
                ]
            ),
            outcome(
                phases=[
                    PhaseResult(
                        "process_parent_completion",
                        PhaseStatus.SUCCESS,
                        {"status": "parent_closed"},
                    )
                ]
            ),
        ]
    )
    assert (
        run_dispatch_loop(config, DispatchLoopOptions(), run_cycle=run, runtime=runtime)
        == 0
    )
    assert run.call_count == 3
    err = runtime.stderr.getvalue()
    assert err.count("final_pr_ready pr=#99") == 1


def test_final_pr_ready_announces_again_when_pr_number_changes(config, runtime):
    run = Mock(
        side_effect=[
            outcome(
                phases=[
                    PhaseResult(
                        "process_parent_completion",
                        PhaseStatus.SUCCESS,
                        {"status": "final_pr_ready", "pr_number": 99},
                    )
                ]
            ),
            outcome(
                phases=[
                    PhaseResult(
                        "process_parent_completion",
                        PhaseStatus.SUCCESS,
                        {"status": "final_pr_ready", "pr_number": 100},
                    )
                ]
            ),
            outcome(
                phases=[
                    PhaseResult(
                        "process_parent_completion",
                        PhaseStatus.SUCCESS,
                        {"status": "already_closed"},
                    )
                ]
            ),
        ]
    )
    assert (
        run_dispatch_loop(config, DispatchLoopOptions(), run_cycle=run, runtime=runtime)
        == 0
    )
    err = runtime.stderr.getvalue()
    assert err.count("final_pr_ready pr=#99") == 1
    assert err.count("final_pr_ready pr=#100") == 1


def test_stop_at_final_pr_exits_immediately_on_final_pr_ready(
    config, runtime, monkeypatch
):
    run = Mock(
        return_value=outcome(
            phases=[
                PhaseResult(
                    "process_parent_completion",
                    PhaseStatus.SUCCESS,
                    {"status": "final_pr_ready", "pr_number": 99},
                )
            ]
        )
    )
    assert (
        run_dispatch_loop(
            config,
            DispatchLoopOptions(stop_at_final_pr=True),
            run_cycle=run,
            runtime=runtime,
        )
        == 0
    )
    run.assert_called_once_with(config)

    monkeypatch.setattr(dispatcher, "load_and_resolve_config", lambda **_: config)
    monkeypatch.setattr(_loop, "_LoopRuntime", lambda: runtime)
    monkeypatch.setattr(dispatcher, "_run_loop_cycle", run)
    run.reset_mock()
    assert dispatcher.main(["-p", "42", "--apply", "--loop", "--stop-at-final-pr"]) == 0
    run.assert_called_once_with(config)


def test_final_pr_ready_respects_max_duration_seconds(config, runtime):
    run = Mock(
        return_value=outcome(
            phases=[
                PhaseResult(
                    "process_parent_completion",
                    PhaseStatus.SUCCESS,
                    {"status": "final_pr_ready", "pr_number": 99},
                )
            ]
        )
    )
    assert (
        run_dispatch_loop(
            config,
            DispatchLoopOptions(interval=1, max_duration_seconds=3),
            run_cycle=run,
            runtime=runtime,
        )
        == 4
    )


def test_final_pr_ready_respects_max_cycles(config, runtime):
    """#2456: final_pr_ready待機中でもmax_cycles到達でLIMIT_REACHEDになる。"""
    run = Mock(
        return_value=outcome(
            phases=[
                PhaseResult(
                    "process_parent_completion",
                    PhaseStatus.SUCCESS,
                    {"status": "final_pr_ready", "pr_number": 99},
                )
            ]
        )
    )
    assert (
        run_dispatch_loop(
            config,
            DispatchLoopOptions(interval=1, max_cycles=2),
            run_cycle=run,
            runtime=runtime,
        )
        == 4
    )
    assert run.call_count == 2
    assert "final_pr_ready pr=#99" in runtime.stderr.getvalue()


class TestPostcycleVerifiedMergeGate:
    """Issue #2677: postcycle enforces MERGED_VERIFIED for managed parents."""

    @staticmethod
    def _generation(pr_head_sha: str = "2" * 40):
        from orchestune.integrator.parent_completion import FinalPrValidationGeneration

        return FinalPrValidationGeneration(
            repo="Saltmu/orchestune",
            target_ref="refs/heads/main",
            main_sha="1" * 40,
            pr_head_sha=pr_head_sha,
            candidate_id="cand-2677",
            evidence_digest="a" * 64,
            expected_set_digest="b" * 64,
            publication_generation=1,
            mechanism="ruleset-strict+match-head+evidence-gate",
        )

    @staticmethod
    def _merged_pr(pr_head_sha: str = "2" * 40, merge_commit_oid: str = "3" * 40):
        from orchestune.models import PrRecord

        return PrRecord(
            number=55,
            head_ref="parent/issue-42",
            base_ref="main",
            head_sha=pr_head_sha,
            state="MERGED",
            merged_at="2026-12-29T10:01:00Z",
            merge_commit_oid=merge_commit_oid,
            changed_files=(),
            created_at="2026-12-29T09:00:00Z",
            closed_at="2026-12-29T10:01:00Z",
            closes_issue_numbers=(),
            review_decision="APPROVED",
            is_ci_passing=True,
        )

    @staticmethod
    def _configure_merged_forge(forge: Mock) -> None:
        from orchestune.models import IssueRecord

        forge.list_sub_issues.return_value = [
            IssueRecord(
                number=101,
                title="Child 101",
                body="",
                labels=(),
                created_at="2026-12-29T00:00:00Z",
                state="CLOSED",
            )
        ]
        forge.find_issues_by_parent_metadata.return_value = []
        forge.list_open_prs.return_value = []
        forge.get_merged_pr_timestamp.return_value = "2026-12-29T10:01:00Z"
        forge.get_issue_last_reopened_at.return_value = None
        forge.is_current_branch_tip_merged_into.return_value = True
        forge.get_issue_state.return_value = "OPEN"

    def test_managed_parent_manual_merge_without_record_is_held(
        self, config, monkeypatch
    ):
        from orchestune.dispatch.postcycle import _process_parent_completion

        self._configure_merged_forge(config.forge)
        monkeypatch.setattr(config, "max_active_epics", 2)

        phase = _process_parent_completion(config)

        config.forge.close_issue.assert_not_called()
        assert phase.report is not None
        assert phase.report["status"] == "merge_unverified"
        assert phase.report["parent_issue_number"] == 42

    def test_unmanaged_serial_parent_manual_merge_keeps_compat(self, config):
        from orchestune.dispatch.postcycle import _process_parent_completion

        self._configure_merged_forge(config.forge)
        assert config.max_active_epics == 1

        phase = _process_parent_completion(config)

        config.forge.close_issue.assert_called_once()
        assert phase.report is not None
        assert phase.report["status"] == "parent_closed"

    def test_evidence_pending_then_mismatch_then_verified_closes_once(
        self, config, monkeypatch
    ):
        from orchestune.dispatch.postcycle import _process_parent_completion
        from orchestune.integrator.parent_completion import (
            FinalPrMergeRecord,
            FinalPrMergeState,
            final_pr_merge_state_path,
            save_final_pr_merge_record,
        )

        self._configure_merged_forge(config.forge)
        monkeypatch.setattr(config, "max_active_epics", 2)
        gen = self._generation(pr_head_sha="2" * 40)
        path = final_pr_merge_state_path(config.run_state_path.parent, 42)

        # 1. Evidence pending blocks close
        save_final_pr_merge_record(
            path,
            FinalPrMergeRecord(
                pr_number=55,
                base_branch="main",
                state=FinalPrMergeState.MERGED_EVIDENCE_PENDING,
                generation=gen,
                operation_id="op-42-1",
            ),
        )
        config.forge.get_pull_request.return_value = self._merged_pr()
        config.forge.is_merge_commit_reachable_from.return_value = True
        phase1 = _process_parent_completion(config)
        assert phase1.report is not None
        assert phase1.report["status"] == "merge_evidence_pending"
        config.forge.close_issue.assert_not_called()

        # 2. MERGED_VERIFIED with evidence_verified=False blocks close
        save_final_pr_merge_record(
            path,
            FinalPrMergeRecord(
                pr_number=55,
                base_branch="main",
                state=FinalPrMergeState.MERGED_VERIFIED,
                generation=gen,
                operation_id="op-42-1",
                merged_sha="3" * 40,
                evidence_verified=False,
            ),
        )
        phase2 = _process_parent_completion(config)
        assert phase2.report is not None
        assert phase2.report["status"] == "merge_unverified"
        config.forge.close_issue.assert_not_called()

        # 3. MERGED_VERIFIED with mismatched PR head SHA blocks close
        save_final_pr_merge_record(
            path,
            FinalPrMergeRecord(
                pr_number=55,
                base_branch="main",
                state=FinalPrMergeState.MERGED_VERIFIED,
                generation=gen,
                operation_id="op-42-1",
                merged_sha="3" * 40,
                evidence_verified=True,
            ),
        )
        config.forge.get_pull_request.return_value = self._merged_pr(
            pr_head_sha="f" * 40
        )
        phase3 = _process_parent_completion(config)
        assert phase3.report is not None
        assert phase3.report["status"] == "merge_unverified"
        config.forge.close_issue.assert_not_called()

        # 4. Recovered MERGED_VERIFIED with matching PR/SHA/reachability closes once
        config.forge.get_pull_request.return_value = self._merged_pr(
            pr_head_sha="2" * 40, merge_commit_oid="3" * 40
        )
        phase4 = _process_parent_completion(config)
        assert phase4.report is not None
        assert phase4.report["status"] == "parent_closed"
        config.forge.close_issue.assert_called_once()

        # 5. Subsequent cycle sees CLOSED and never double-closes
        config.forge.get_issue_state.return_value = "CLOSED"
        phase5 = _process_parent_completion(config)
        assert phase5.report is not None
        assert phase5.report["status"] == "already_closed"
        config.forge.close_issue.assert_called_once()

    def test_unknown_management_state_fails_closed(self, config, monkeypatch):
        from orchestune.dispatch.postcycle import _process_parent_completion

        self._configure_merged_forge(config.forge)
        monkeypatch.setattr(config, "max_active_epics", None)

        phase = _process_parent_completion(config)

        config.forge.close_issue.assert_not_called()
        assert phase.report is not None
        assert phase.report["status"] == "merge_unverified"
