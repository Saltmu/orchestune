from pathlib import Path

import pytest

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.forge import GitHubForge
from orchestune.integrator import coordinator as integrator_coordinator
from orchestune.integrator import steps as integrator_steps
from orchestune.ledger import run_state as ledger_run_state


def test_no_tmp_path_created_when_not_requested(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """Tests outside _CLAIM_WORKSPACE_STUB_TESTS that do not request tmp_path must not create one."""
    assert "tmp_path" not in request.fixturenames
    basetemp = tmp_path_factory.getbasetemp()
    matching = [
        p for p in basetemp.iterdir() if p.name.startswith("test_no_tmp_path_created")
    ]
    assert matching == []


def test_file_lock_stubbed_by_default(tmp_path: Path) -> None:
    """Without uses_real_file_lock, integrator file_lock is a no-op stub."""
    lock_file = tmp_path / "stubbed.lock"
    with integrator_coordinator.file_lock(lock_file):
        pass
    assert not lock_file.exists()

    with integrator_steps.file_lock(lock_file):
        pass
    assert not lock_file.exists()


@pytest.mark.uses_real_file_lock
def test_file_lock_real_with_marker(tmp_path: Path) -> None:
    """With uses_real_file_lock, integrator file_lock delegates to real file_lock."""
    lock_file = tmp_path / "real.lock"
    with integrator_coordinator.file_lock(lock_file):
        assert lock_file.exists()


def test_run_state_lock_assertion_stubbed_by_default(tmp_path: Path) -> None:
    """Without uses_run_state_lock_assertion, assert_run_state_lock_held is stubbed."""
    ledger_run_state.assert_run_state_lock_held(tmp_path / "run_state.json")


@pytest.mark.uses_run_state_lock_assertion
def test_run_state_lock_assertion_real_with_marker(tmp_path: Path) -> None:
    """With uses_run_state_lock_assertion, assert_run_state_lock_held delegates to real impl."""
    with pytest.raises(RuntimeError):
        ledger_run_state.assert_run_state_lock_held(tmp_path / "run_state.json")


def test_events_log_path_guard_active() -> None:
    """DispatcherConfig with default events.jsonl still fails immediately."""
    with pytest.raises(pytest.fail.Exception, match="default events_log_path"):
        DispatcherConfig(parent_issue_number=100)


def test_forge_fallback_guarded_by_default(tmp_path: Path) -> None:
    """Without uses_real_forge, real GitHubForge fallback still fails."""
    with pytest.raises(pytest.fail.Exception, match="real GitHubForge"):
        DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
        )


@pytest.mark.uses_real_forge
def test_forge_fallback_allowed_with_marker(tmp_path: Path) -> None:
    """With uses_real_forge, real GitHubForge construction is allowed."""
    cfg = DispatcherConfig(
        parent_issue_number=100,
        events_log_path=tmp_path / "events.jsonl",
    )
    assert type(cfg.forge) is GitHubForge
