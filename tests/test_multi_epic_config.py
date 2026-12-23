"""Contract tests for multi-EPIC configuration and serial backward compatibility (C8a / #2623)."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from orchestune.config_contracts import ConfigError
from orchestune.config_wizard.questions import ADVANCED_QUESTIONS, BASIC_QUESTIONS
from orchestune.config_wizard.validation import validate_candidate_document
from orchestune.dispatch.config.loader import load_and_resolve_config
from orchestune.dispatch.config.model import DispatcherConfig, ParentQueueConfig
from orchestune.dispatch.config.multi_epic import (
    DEFAULT_MAX_ACTIVE_EPICS,
    MULTI_EPIC_MODE_MIGRATING,
    MULTI_EPIC_MODE_PARALLEL,
    MULTI_EPIC_MODE_SERIAL,
    MULTI_EPIC_MODE_UNKNOWN,
    SUPPORTED_RESERVATION_PROTOCOL_GENERATION,
    MultiEpicCapabilities,
    PendingMultiEpicState,
    SharedMultiEpicState,
    check_multi_epic_activation,
    evaluate_serial_revert,
    evaluate_shared_state_access,
    validate_max_active_epics_value,
)
from orchestune.dispatch.config.schema import validate_toml_config
from orchestune.dispatch.config.values import (
    RUNTIME_TUNING_KEYS,
    runtime_tuning_overrides,
)
from orchestune.dispatch.loop import CycleExecutionOutcome, DispatchLoopExitCode
from orchestune.dispatch.queue import QueueRuntime, run_explicit_epic_queue
from orchestune.dispatch.queue_contracts import EpicQueueMode
from orchestune.dispatch_profiles import extract_dispatch_profiles

pytestmark = pytest.mark.integration

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _all_ready_capabilities() -> MultiEpicCapabilities:
    return MultiEpicCapabilities(
        c6a_supported=True,
        c6b_ready=True,
        c7_ready=True,
        c8b_ready=True,
        legacy_paths_excluded=True,
        existing_state_reconciled=True,
    )


def _parallel_shared_state(**overrides: object) -> SharedMultiEpicState:
    base: dict[str, object] = {
        "repository": "Saltmu/orchestune",
        "target_branch": "main",
        "mode": MULTI_EPIC_MODE_PARALLEL,
        "reservation_protocol_generation": SUPPORTED_RESERVATION_PROTOCOL_GENERATION,
        "config_generation": 2,
        "max_active_epics": 2,
        "max_concurrent": 2,
        "max_launches_per_window": 4,
        "window_seconds": 7200,
        "stale_read_gate": "required",
        "capabilities": _all_ready_capabilities(),
    }
    base.update(overrides)
    return SharedMultiEpicState(**base)  # type: ignore[arg-type]


def _load(
    tmp_path: Path, toml: dict[str, object], cli_args: list[str] | None = None
) -> DispatcherConfig:
    return load_and_resolve_config(
        cli_args or ["-p", "2623"],
        cwd=tmp_path,
        forge=MagicMock(),
        load_config_fn=lambda _: toml,
        build_target_fn=lambda _: SimpleNamespace(target_name="grok-cli"),
        resolve_paths_fn=lambda _args, _cwd: (
            tmp_path / "run_state.json",
            tmp_path / "worktrees",
        ),
    )


class TestMaxActiveEpicsValidation:
    @pytest.mark.parametrize("bad", [0, -1, -100, True, False, 1.5, "2", None, []])
    def test_rejects_invalid_values(self, bad: object) -> None:
        with pytest.raises(ValueError, match="max_active_epics"):
            validate_max_active_epics_value(bad)

    @pytest.mark.parametrize("bad", [0, -1, True, False, 1.5, "2", None])
    def test_toml_schema_rejects_invalid_values(self, bad: object) -> None:
        with pytest.raises(ConfigError, match="max-active-epics|max_active_epics"):
            validate_toml_config({"max-active-epics": bad})

    @pytest.mark.parametrize("bad", [0, -1, True, False, 1.5, "2", None])
    def test_dispatcher_config_rejects_invalid_values(
        self, tmp_path: Path, bad: object
    ) -> None:
        with pytest.raises(ValueError, match="max_active_epics"):
            DispatcherConfig(
                parent_issue_number=2623,
                forge=MagicMock(),
                events_log_path=tmp_path / "events.jsonl",
                max_active_epics=bad,  # type: ignore[arg-type]
            )

    def test_default_is_one_and_preserves_advisory_stale_read_gate(
        self, tmp_path: Path
    ) -> None:
        cfg = _load(tmp_path, {})
        assert DEFAULT_MAX_ACTIVE_EPICS == 1
        assert cfg.max_active_epics == 1
        assert cfg.max_concurrent == 2
        assert cfg.max_launches_per_window is None
        assert cfg.stale_read_gate == "advisory"
        assert "max_active_epics" in RUNTIME_TUNING_KEYS
        assert runtime_tuning_overrides({"max_active_epics": 2}) == {
            "max_active_epics": 2
        }

    def test_exceeding_max_concurrent_is_allowed_for_config(
        self, tmp_path: Path
    ) -> None:
        cfg = _load(
            tmp_path,
            {
                "max-active-epics": 3,
                "max-concurrent": 1,
                "stale-read-gate": "required",
                "semantic-review-mode": "required",
            },
        )
        assert cfg.max_active_epics == 3
        assert cfg.max_concurrent == 1

    @pytest.mark.parametrize("gate", ["advisory", "off"])
    def test_parallel_requires_stale_read_gate_required_across_toml_and_model(
        self, tmp_path: Path, gate: str
    ) -> None:
        with pytest.raises(ConfigError, match="stale_read_gate.*required"):
            validate_toml_config({"max-active-epics": 2, "stale-read-gate": gate})
        with pytest.raises(ValueError, match="stale_read_gate.*required"):
            DispatcherConfig(
                parent_issue_number=2623,
                forge=MagicMock(),
                events_log_path=tmp_path / "events.jsonl",
                max_active_epics=2,
                stale_read_gate=gate,
            )

    def test_parallel_without_explicit_stale_read_gate_fails_at_loader(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ORCHESTUNE_SEMANTIC_REVIEW", raising=False)
        with pytest.raises(ConfigError, match="stale_read_gate.*required"):
            _load(tmp_path, {"max-active-epics": 2})

    def test_parallel_rejects_disabled_legacy_semantic_review(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ORCHESTUNE_SEMANTIC_REVIEW", "0")
        with pytest.raises(ConfigError, match="stale_read_gate"):
            _load(
                tmp_path,
                {
                    "max-active-epics": 2,
                    "stale-read-gate": "required",
                    "semantic-review-mode": "required",
                },
            )

    def test_parallel_rejects_profile_override_attempt(self) -> None:
        with pytest.raises(ConfigError, match="unknown key"):
            extract_dispatch_profiles(
                {"dispatch_profiles": {"bad": {"max_active_epics": 2}}}
            )

    def test_wizard_exposes_question_and_rejects_unsafe_combination(self) -> None:
        all_questions = BASIC_QUESTIONS + [
            q for qs in ADVANCED_QUESTIONS.values() for q in qs
        ]
        spec = next((q for q in all_questions if q.key == "max-active-epics"), None)
        assert spec is not None
        assert spec.min_value == 1
        assert spec.get_code_default() == 1

        ok, errors = validate_candidate_document("max-active-epics = 2\n")
        assert ok is False
        assert any("stale_read_gate" in err for err in errors)

        ok_safe, errors_safe = validate_candidate_document(
            'max-active-epics = 2\nstale-read-gate = "required"\nsemantic-review-mode = "required"\n'
        )
        assert ok_safe is True
        assert errors_safe == []


class TestCapabilitiesAndSharedState:
    def test_activation_fails_closed_when_any_capability_missing(self) -> None:
        missing_c8b = _all_ready_capabilities()
        errors = check_multi_epic_activation(
            max_active_epics=2,
            stale_read_gate="required",
            semantic_review_mode="required",
            review_enabled=True,
            capabilities=MultiEpicCapabilities(
                c6a_supported=True,
                c6b_ready=True,
                c7_ready=True,
                c8b_ready=False,
                legacy_paths_excluded=True,
                existing_state_reconciled=True,
            ),
        )
        assert any("C8b" in err for err in errors)

        # Default capabilities reject everything (G24)
        all_missing = check_multi_epic_activation(
            max_active_epics=2,
            stale_read_gate="required",
            semantic_review_mode="required",
            review_enabled=True,
            capabilities=MultiEpicCapabilities(),
        )
        assert any("C6a" in err for err in all_missing)
        assert any("C6b" in err for err in all_missing)
        assert any("C7" in err for err in all_missing)
        assert any("C8b" in err for err in all_missing)
        assert missing_c8b.missing_requirements() == ()

    def test_shared_state_generation_advances_on_safety_change_and_roundtrips(
        self,
    ) -> None:
        state = _parallel_shared_state(config_generation=2)
        payload = state.to_dict()
        restored = SharedMultiEpicState.from_dict(payload)
        assert restored == state

        updated = state.advance_generation(max_concurrent=3)
        assert updated.config_generation == 3
        assert updated.max_concurrent == 3

        unchanged = state.advance_generation()
        assert unchanged.config_generation == 2

    def test_shared_state_access_truth_table_g35(self) -> None:
        shared = _parallel_shared_state(config_generation=3)

        # Serial unmanaged -> allowed serial (G30)
        unmanaged = evaluate_shared_state_access(
            shared_state=None,
            local_max_active_epics=1,
            local_max_concurrent=2,
            local_max_launches_per_window=None,
            local_stale_read_gate="advisory",
        )
        assert unmanaged.allowed is True
        assert unmanaged.status == "allowed_serial"

        # Old protocol -> denied
        old_proto = evaluate_shared_state_access(
            shared_state=shared,
            local_max_active_epics=2,
            local_max_concurrent=2,
            local_max_launches_per_window=4,
            local_stale_read_gate="required",
            local_protocol_generation=SUPPORTED_RESERVATION_PROTOCOL_GENERATION - 1,
            local_config_generation=3,
        )
        assert old_proto.allowed is False
        assert old_proto.status == "denied"
        assert "protocol" in old_proto.reason.lower()

        # Config generation mismatch -> denied
        gen_mismatch = evaluate_shared_state_access(
            shared_state=shared,
            local_max_active_epics=2,
            local_max_concurrent=2,
            local_max_launches_per_window=4,
            local_stale_read_gate="required",
            local_config_generation=2,
        )
        assert gen_mismatch.allowed is False
        assert "generation" in gen_mismatch.reason.lower()

        # Local relaxation of limits/stale_read_gate -> denied
        relaxed = evaluate_shared_state_access(
            shared_state=shared,
            local_max_active_epics=2,
            local_max_concurrent=5,
            local_max_launches_per_window=None,
            local_stale_read_gate="advisory",
            local_config_generation=3,
        )
        assert relaxed.allowed is False
        assert relaxed.status == "denied"

        # Unset/1 while parallel active: enforce shared when supported, deny otherwise
        enforced = evaluate_shared_state_access(
            shared_state=shared,
            local_max_active_epics=1,
            local_max_concurrent=2,
            local_max_launches_per_window=4,
            local_stale_read_gate="advisory",
            local_config_generation=3,
            can_enforce_shared_contract=True,
        )
        assert enforced.allowed is True
        assert enforced.status == "enforce_shared"

        cannot_enforce = evaluate_shared_state_access(
            shared_state=shared,
            local_max_active_epics=1,
            local_max_concurrent=2,
            local_max_launches_per_window=4,
            local_stale_read_gate="advisory",
            local_config_generation=3,
            can_enforce_shared_contract=False,
        )
        assert cannot_enforce.allowed is False
        assert cannot_enforce.status == "denied"

        # Migrating / unknown -> hold
        for mode in (MULTI_EPIC_MODE_MIGRATING, MULTI_EPIC_MODE_UNKNOWN):
            held = evaluate_shared_state_access(
                shared_state=_parallel_shared_state(
                    mode=mode,
                    max_active_epics=1,
                    stale_read_gate="advisory",
                ),
                local_max_active_epics=1,
                local_max_concurrent=2,
                local_max_launches_per_window=None,
                local_stale_read_gate="advisory",
            )
            assert held.allowed is False
            assert held.status == "hold"

    def test_serial_revert_preserves_pending_state(self) -> None:
        shared = _parallel_shared_state(config_generation=4)
        pending = PendingMultiEpicState(
            unconfirmed_reservations=1,
            pending_reflections=1,
            unresolved_conflicts=2,
        )
        held = evaluate_serial_revert(
            shared_state=shared,
            pending=pending,
            ownership_preserved=True,
        )
        assert held.allowed is False
        assert held.status == "hold"
        assert held.stop_new_allocation is True
        assert held.preserve_pending_state is True
        assert held.next_state is None
        assert len(held.blocking_reasons) >= 3

        ok = evaluate_serial_revert(
            shared_state=shared,
            pending=PendingMultiEpicState(),
            ownership_preserved=True,
        )
        assert ok.allowed is True
        assert ok.status == "reverted"
        assert ok.next_state is not None
        assert ok.next_state.mode == MULTI_EPIC_MODE_SERIAL
        assert ok.next_state.max_active_epics == 1
        assert ok.next_state.config_generation == 5


class TestQueueGuardAndSerialCompatibility:
    def test_queue_refuses_parallel_without_capabilities_before_lock(
        self, tmp_path: Path
    ) -> None:
        called = {"cycle": False, "lock": False}

        def fake_cycle(_cfg: DispatcherConfig) -> CycleExecutionOutcome:
            called["cycle"] = True
            return CycleExecutionOutcome(0)

        def fake_lock(_cfg: DispatcherConfig, _cwd: Path | None) -> MagicMock:
            called["lock"] = True
            return MagicMock()

        cfg = DispatcherConfig(
            parent_issue_number=100,
            parent_queue=ParentQueueConfig(
                mode=EpicQueueMode.EXPLICIT, explicit_parents=(100, 101)
            ),
            apply=True,
            max_active_epics=2,
            stale_read_gate="required",
            semantic_review_mode="required",
            forge=MagicMock(),
            events_log_path=tmp_path / "events.jsonl",
        )
        code = run_explicit_epic_queue(
            cfg,
            run_cycle=fake_cycle,
            cwd=tmp_path,
            runtime=QueueRuntime(open_queue_lock=fake_lock),
        )
        assert code == int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)
        assert called["lock"] is False
        assert called["cycle"] is False

    def test_queue_denies_old_protocol_under_parallel_shared_state(
        self, tmp_path: Path
    ) -> None:
        called = {"cycle": False}
        cfg = DispatcherConfig(
            parent_issue_number=100,
            parent_queue=ParentQueueConfig(
                mode=EpicQueueMode.EXPLICIT, explicit_parents=(100,)
            ),
            apply=False,
            max_active_epics=1,
            forge=MagicMock(),
            events_log_path=tmp_path / "events.jsonl",
        )

        def _fake_cycle(_c: DispatcherConfig) -> CycleExecutionOutcome:
            called["cycle"] = True
            return CycleExecutionOutcome(0)

        code = run_explicit_epic_queue(
            cfg,
            run_cycle=_fake_cycle,
            cwd=tmp_path,
            runtime=QueueRuntime(
                shared_state=_parallel_shared_state(),
                local_protocol_generation=SUPPORTED_RESERVATION_PROTOCOL_GENERATION - 1,
            ),
        )
        assert code == int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)
        assert called["cycle"] is False

    def test_example_documents_max_active_epics_commented_out(self) -> None:
        text = (_REPO_ROOT / "orchestune.toml.example").read_text(encoding="utf-8")
        assert re.search(r"(?m)^#\s*max-active-epics\s*=\s*1\b", text)
        assert "max-active-epics" not in tomllib.loads(text)

    def test_shorter_local_window_seconds_is_rejected_under_shared_launch_cap(
        self,
    ) -> None:
        shared = _parallel_shared_state(max_launches_per_window=4, window_seconds=7200)
        relaxed = evaluate_shared_state_access(
            shared_state=shared,
            local_max_active_epics=2,
            local_max_concurrent=2,
            local_max_launches_per_window=4,
            local_window_seconds=1,
            local_stale_read_gate="required",
            local_config_generation=2,
        )
        assert relaxed.allowed is False
        assert relaxed.status == "denied"
        assert "window_seconds" in relaxed.reason

    def test_enforce_shared_applies_shared_safety_settings_and_checks_capabilities(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ORCHESTUNE_SEMANTIC_REVIEW", raising=False)
        seen: dict[str, DispatcherConfig] = {}

        def _capture_cycle(c: DispatcherConfig) -> CycleExecutionOutcome:
            seen["cfg"] = c
            return CycleExecutionOutcome(0)

        forge = MagicMock()
        forge.get_issue_state.return_value = "OPEN"
        cfg = DispatcherConfig(
            parent_issue_number=100,
            parent_queue=ParentQueueConfig(
                mode=EpicQueueMode.EXPLICIT, explicit_parents=(100,)
            ),
            apply=False,
            max_active_epics=1,
            max_concurrent=2,
            max_launches_per_window=4,
            window_seconds=7200,
            stale_read_gate="advisory",
            semantic_review_mode="required",
            forge=forge,
            events_log_path=tmp_path / "events.jsonl",
        )
        # Ready capabilities -> enforced stale_read_gate='required' reaches run_cycle
        code_ok = run_explicit_epic_queue(
            cfg,
            run_cycle=_capture_cycle,
            cwd=tmp_path,
            runtime=QueueRuntime(shared_state=_parallel_shared_state()),
        )
        assert code_ok == 0
        assert seen["cfg"].stale_read_gate == "required"

        # Missing capabilities -> denied even for local serial client
        code_missing = run_explicit_epic_queue(
            cfg,
            run_cycle=_capture_cycle,
            cwd=tmp_path,
            runtime=QueueRuntime(
                shared_state=_parallel_shared_state(
                    capabilities=MultiEpicCapabilities()
                )
            ),
        )
        assert code_missing == int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)

        # Non-required semantic_review_mode -> cannot enforce stale_read_gate='required'
        cfg_bad_sem = DispatcherConfig(
            parent_issue_number=100,
            parent_queue=ParentQueueConfig(
                mode=EpicQueueMode.EXPLICIT, explicit_parents=(100,)
            ),
            apply=False,
            max_active_epics=1,
            max_concurrent=2,
            max_launches_per_window=4,
            window_seconds=7200,
            stale_read_gate="advisory",
            semantic_review_mode="advisory",
            forge=forge,
            events_log_path=tmp_path / "events.jsonl",
        )
        code_sem = run_explicit_epic_queue(
            cfg_bad_sem,
            run_cycle=_capture_cycle,
            cwd=tmp_path,
            runtime=QueueRuntime(shared_state=_parallel_shared_state()),
        )
        assert code_sem == int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)

    def test_single_parent_dispatch_rejects_parallel_without_capabilities(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from orchestune.dispatch.dispatcher import _dispatch_by_mode

        monkeypatch.delenv("ORCHESTUNE_SEMANTIC_REVIEW", raising=False)
        cfg = DispatcherConfig(
            parent_issue_number=2623,
            parent_queue=ParentQueueConfig(mode=EpicQueueMode.SINGLE),
            apply=False,
            max_active_epics=2,
            stale_read_gate="required",
            semantic_review_mode="required",
            forge=MagicMock(),
            events_log_path=tmp_path / "events.jsonl",
        )
        code = _dispatch_by_mode(tmp_path, cfg, MagicMock(), None, {})
        assert code == int(DispatchLoopExitCode.CONFIG_OR_LOCK_ERROR)
