"""#2436: フェーズ期限到達後のCI観測（postcycle World経由）。"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from orchestune.review.semantic_gate import (
    SemanticCiConclusion,
    SemanticCiObservation,
    SemanticReviewStateV1,
)
from tests.dispatch.test_postcycle_semantic_review import P, World, _phases

pytestmark = pytest.mark.integration


class TestCiObserveBeforeTimeout:
    """#2436: フェーズ期限到達後でも、未観測なら1回だけCIを照会する。"""

    @pytest.mark.parametrize("green", [True, False])
    def test_remote_gap_resumes_once_and_requires_green(
        self, tmp_path: Path, green: bool
    ) -> None:
        world = World(tmp_path, ci_evidence_source="remote")
        state = self._enter_ci_verification(world)
        calls = self._stub_ci(
            world,
            SemanticCiConclusion.SUCCESS if green else SemanticCiConclusion.PENDING,
        )
        world.cycle(minutes=180)
        assert len(calls) == 1
        assert world.state.phase == (P.PASSED if green else P.CI_VERIFICATION)
        assert world.state.attempt_started_at == state.attempt_started_at
        assert world.state.fix_retries == state.fix_retries
        if not green:
            assert world.state.ci_verified_sha is None
            world.cycle(minutes=180)
            assert len(calls) == 1
            assert world.state.escalation_reason == "attempt_timeout"

    def test_expired_local_ci_does_not_restart(self, tmp_path: Path) -> None:
        world = World(tmp_path)
        self._enter_ci_verification(world)
        calls = self._stub_ci(world, SemanticCiConclusion.SUCCESS)
        world.cycle(minutes=180)
        assert not calls
        assert world.state.escalation_reason == "attempt_timeout"

    def test_offline_completed_review_resumes_without_duplicate_request(
        self, tmp_path: Path
    ) -> None:
        world = World(tmp_path, ci_evidence_source="remote")
        world.seed()
        world.cycle()
        world.review()
        world.cycle(minutes=180)
        assert world.state.phase == P.FIX_IN_PROGRESS
        assert world.state.round == 1

    def _enter_ci_verification(self, world: World) -> SemanticReviewStateV1:
        world.seed(ci_verified_sha=None)
        world.cycle()
        world.review()
        world.cycle()
        world.finish_job(output=None)
        report = world.cycle()
        assert _phases(report)[1] == "ci_verification"
        assert world.ci == []
        return world.state

    def _stub_ci(
        self,
        world: World,
        conclusion: SemanticCiConclusion | None,
        *,
        advance_seconds: float = 0,
    ) -> list[tuple[str, str]]:
        calls: list[tuple[str, str]] = []

        def verify(branch: str, sha: str) -> SemanticCiObservation | None:
            calls.append((branch, sha))
            world.clock += timedelta(seconds=advance_seconds)
            if conclusion is None:
                return None
            return SemanticCiObservation(sha, conclusion)

        world.verify_ci = verify  # type: ignore[method-assign]
        return calls

    def _at_phase_deadline(
        self, world: World, state: SemanticReviewStateV1, offset_seconds: float
    ) -> None:
        assert state.phase_started_at is not None
        started = datetime.fromisoformat(state.phase_started_at.replace("Z", "+00:00"))
        world.clock = started + timedelta(seconds=offset_seconds)

    @pytest.mark.parametrize("offset", [1799, 1800, 1801])
    def test_remote_success_at_phase_deadline_passes(
        self, tmp_path: Path, offset: float
    ) -> None:
        world = World(tmp_path, ci_evidence_source="remote")
        state = self._enter_ci_verification(world)
        calls = self._stub_ci(world, SemanticCiConclusion.SUCCESS)
        self._at_phase_deadline(world, state, offset)
        report = world.cycle(minutes=0)
        assert len(calls) == 1
        assert _phases(report) == ("ci_verification", "passed")
        assert world.escalations == []

    @pytest.mark.parametrize("offset", [1800, 1801])
    def test_remote_failure_at_phase_deadline_retries(
        self, tmp_path: Path, offset: float
    ) -> None:
        world = World(tmp_path, ci_evidence_source="remote")
        state = self._enter_ci_verification(world)
        calls = self._stub_ci(world, SemanticCiConclusion.FAILURE)
        self._at_phase_deadline(world, state, offset)
        report = world.cycle(minutes=0)
        assert len(calls) == 1
        assert _phases(report) == ("ci_verification", "fix_in_progress")
        assert world.escalations == []

    @pytest.mark.parametrize(
        ("offset", "expected_phase"),
        [(1799, "ci_verification"), (1800, "escalated"), (1801, "escalated")],
    )
    def test_remote_pending_at_phase_deadline_times_out(
        self, tmp_path: Path, offset: float, expected_phase: str
    ) -> None:
        world = World(tmp_path, ci_evidence_source="remote")
        state = self._enter_ci_verification(world)
        calls = self._stub_ci(world, SemanticCiConclusion.PENDING)
        self._at_phase_deadline(world, state, offset)
        report = world.cycle(minutes=0)
        assert len(calls) == 1
        assert _phases(report)[1] == expected_phase
        if expected_phase == "escalated":
            assert world.state.escalation_reason == "ci_verification_timeout"

    def test_local_at_phase_deadline_does_not_start_ci(self, tmp_path: Path) -> None:
        world = World(tmp_path)  # ci_evidence_source defaults to local
        state = self._enter_ci_verification(world)
        calls = self._stub_ci(world, SemanticCiConclusion.SUCCESS)
        self._at_phase_deadline(world, state, 1800)
        report = world.cycle(minutes=0)
        assert calls == []
        assert _phases(report)[1] == "escalated"
        assert world.state.escalation_reason == "ci_verification_timeout"

    def test_attempt_deadline_during_query_discards_success(
        self, tmp_path: Path
    ) -> None:
        world = World(tmp_path, ci_evidence_source="remote")
        state = self._enter_ci_verification(world)
        assert state.attempt_started_at is not None
        attempt_started = datetime.fromisoformat(
            state.attempt_started_at.replace("Z", "+00:00")
        )
        # 全体期限（7200秒）の1秒前に開始し、照会中に期限へ到達する。
        world.clock = attempt_started + timedelta(seconds=7199)
        calls = self._stub_ci(world, SemanticCiConclusion.SUCCESS, advance_seconds=1)
        report = world.cycle(minutes=0)
        assert len(calls) == 1
        assert _phases(report)[1] == "escalated"
        assert world.state.escalation_reason == "attempt_timeout"
        assert world.state.ci_verified_sha != world.state.head_sha

    def test_dry_run_plans_observation_without_querying(self, tmp_path: Path) -> None:
        world = World(tmp_path, ci_evidence_source="remote")
        state = self._enter_ci_verification(world)
        calls = self._stub_ci(world, SemanticCiConclusion.SUCCESS)
        self._at_phase_deadline(world, state, 1800)
        world.config.apply = False
        report = world.cycle(minutes=0)
        assert calls == []
        assert report["status"] == "planned"
        assert _phases(report) == ("ci_verification", "ci_verification")
        assert report["details"]["reason"] == "ci_observation_planned"
        assert world.state.phase is P.CI_VERIFICATION

    def test_head_change_during_query_discards_ci(self, tmp_path: Path) -> None:
        world = World(tmp_path, ci_evidence_source="remote")
        state = self._enter_ci_verification(world)
        calls = self._stub_ci(world, None)  # verify returns None: HEAD moved
        self._at_phase_deadline(world, state, 1800)
        report = world.cycle(minutes=0)
        assert len(calls) == 1
        assert report["status"] == "ci_discarded"
        assert world.state.phase is P.CI_VERIFICATION
        assert world.escalations == []

    def test_claim_loss_before_query_blocks_observation(self, tmp_path: Path) -> None:
        world = World(tmp_path, ci_evidence_source="remote")
        state = self._enter_ci_verification(world)
        calls = self._stub_ci(world, SemanticCiConclusion.SUCCESS)
        self._at_phase_deadline(world, state, 1800)
        world.lose_claim = True
        report = world.cycle(minutes=0)
        assert calls == []
        assert report["status"] != "advanced"
        assert world.state.phase is P.CI_VERIFICATION


class TestSkipCiDeadline:
    """#2434: SKIPPED_BY_HUMAN未検証の有限待機期限（runner経由）。"""

    def _seed_skipped(self, world: World) -> None:
        stamp = world.clock.isoformat().replace("+00:00", "Z")
        world.seed(
            phase=P.SKIPPED_BY_HUMAN,
            ci_verified_sha=None,
            attempt_started_at=stamp,
            phase_started_at=stamp,
        )

    def _stub_ci(
        self, world: World, conclusion: SemanticCiConclusion
    ) -> list[tuple[str, str]]:
        calls: list[tuple[str, str]] = []

        def verify(branch: str, sha: str) -> SemanticCiObservation:
            calls.append((branch, sha))
            return SemanticCiObservation(sha, conclusion)

        world.verify_ci = verify  # type: ignore[method-assign]
        return calls

    def test_pending_past_attempt_deadline_escalates_without_query(
        self, tmp_path: Path
    ) -> None:
        world = World(tmp_path, ci_evidence_source="remote")
        self._seed_skipped(world)
        calls = self._stub_ci(world, SemanticCiConclusion.PENDING)
        report = world.cycle(minutes=180)
        assert calls == []
        assert _phases(report)[1] == "escalated"
        assert world.state.escalation_reason == "attempt_timeout"
        assert world.state.escalated_from is P.SKIPPED_BY_HUMAN

    def test_remote_final_query_at_phase_deadline_success_verifies(
        self, tmp_path: Path
    ) -> None:
        world = World(tmp_path, ci_evidence_source="remote")
        self._seed_skipped(world)
        calls = self._stub_ci(world, SemanticCiConclusion.SUCCESS)
        report = world.cycle(minutes=30)
        assert len(calls) == 1
        assert _phases(report)[1] == "skipped_by_human"
        assert world.state.ci_verified_sha == world.state.head_sha
        assert world.cycle(minutes=0)["status"] == "no_pending_attempt"

    def test_remote_pending_at_phase_deadline_escalates_with_guidance(
        self, tmp_path: Path
    ) -> None:
        world = World(tmp_path, ci_evidence_source="remote")
        self._seed_skipped(world)
        calls = self._stub_ci(world, SemanticCiConclusion.PENDING)
        report = world.cycle(minutes=30)
        assert len(calls) == 1
        assert _phases(report)[1] == "escalated"
        assert world.state.escalation_reason == "skipped_by_human_timeout"
        bodies = [c["body"] for c in world.comments[1033]]
        notice = "\n".join(bodies)
        assert "Re-posting the same override does not resume" in notice
        assert "semantic-review-retry" in notice
        # 同じ停止通知を重複投稿しない: 次サイクルで通知が増えない。
        count = len(world.comments[1033])
        world.cycle(minutes=1)
        assert len(world.comments[1033]) == count

    def test_local_phase_deadline_escalates_without_starting_ci(
        self, tmp_path: Path
    ) -> None:
        world = World(tmp_path)
        self._seed_skipped(world)
        calls = self._stub_ci(world, SemanticCiConclusion.SUCCESS)
        report = world.cycle(minutes=30)
        assert calls == []
        assert _phases(report)[1] == "escalated"
        assert world.state.escalation_reason == "skipped_by_human_timeout"

    def test_pending_before_deadline_waits_without_state_change(
        self, tmp_path: Path
    ) -> None:
        world = World(tmp_path, ci_evidence_source="remote")
        self._seed_skipped(world)
        before = world.state
        calls = self._stub_ci(world, SemanticCiConclusion.PENDING)
        report = world.cycle(minutes=29)
        assert len(calls) == 1
        assert report["details"]["reason"] == "ci_pending"
        assert world.state == before
