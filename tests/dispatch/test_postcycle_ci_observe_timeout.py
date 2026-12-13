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
