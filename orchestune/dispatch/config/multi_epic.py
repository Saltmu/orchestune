"""Configuration contract and shared-state guards for multi-EPIC execution (C8a / #2623).

Serial execution (`max_active_epics == 1`, unmanaged) keeps its existing contract and
defaults (`stale_read_gate = "advisory"`). Enabling `max_active_epics >= 2` is
fail-closed: safety settings, prerequisite capabilities (C6a/C6b/C7/C8b), legacy
path exclusion, and state reconciliation must all be verified before Workers start.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

DEFAULT_MAX_ACTIVE_EPICS: int = 1
SUPPORTED_RESERVATION_PROTOCOL_GENERATION: int = 1

MULTI_EPIC_MODE_SERIAL = "serial"
MULTI_EPIC_MODE_PARALLEL = "parallel"
MULTI_EPIC_MODE_MIGRATING = "migrating"
MULTI_EPIC_MODE_UNKNOWN = "unknown"

VALID_SHARED_EXECUTION_MODES = frozenset(
    {
        MULTI_EPIC_MODE_SERIAL,
        MULTI_EPIC_MODE_PARALLEL,
        MULTI_EPIC_MODE_MIGRATING,
        MULTI_EPIC_MODE_UNKNOWN,
    }
)


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_max_active_epics_value(
    value: object, *, key_name: str = "max_active_epics"
) -> int:
    """Validate that `max_active_epics` is a strict integer >= 1."""
    if not _is_strict_int(value):
        raise ValueError(
            f"{key_name} must be an integer >= 1 (got {value!r}); "
            f"set {key_name} = 1 for serial mode or an integer >= 2 with "
            "stale_read_gate = 'required'"
        )
    assert isinstance(value, int)
    if value < 1:
        raise ValueError(
            f"{key_name} must be an integer >= 1 (got {value!r}); "
            f"set {key_name} = 1 for serial mode or an integer >= 2 with "
            "stale_read_gate = 'required'"
        )
    return value


def validate_multi_epic_config_rules(
    *,
    max_active_epics: int,
    stale_read_gate: str,
    semantic_review_mode: str | None = None,
    review_enabled: bool | None = None,
    key_prefix: str = "max_active_epics",
) -> str | None:
    """Return an actionable error message when multi-EPIC safety rules fail, else None."""
    if max_active_epics <= 1:
        return None
    if stale_read_gate != "required":
        return (
            f"{key_prefix}={max_active_epics} requires stale_read_gate = 'required' "
            f"(got {stale_read_gate!r}); set stale-read-gate = 'required' and "
            "semantic-review-mode = 'required' with Layer-2 semantic review enabled, "
            f"or set {key_prefix} = 1 for serial mode"
        )
    if semantic_review_mode is not None and semantic_review_mode != "required":
        return (
            f"{key_prefix}={max_active_epics} requires semantic_review_mode = 'required' "
            f"(got {semantic_review_mode!r}); set semantic-review-mode = 'required' "
            f"with stale-read-gate = 'required', or set {key_prefix} = 1 for serial mode"
        )
    if review_enabled is False:
        return (
            f"{key_prefix}={max_active_epics} requires enabled Layer-2 semantic review "
            "(ORCHESTUNE_SEMANTIC_REVIEW != '0') because stale_read_gate = 'required'; "
            f"enable semantic review or set {key_prefix} = 1 for serial mode"
        )
    return None


@dataclass(frozen=True)
class MultiEpicCapabilities:
    """Readiness flags for prerequisites required before enabling parallel EPICs."""

    c6a_supported: bool = False
    c6b_ready: bool = False
    c7_ready: bool = False
    c8b_ready: bool = False
    legacy_paths_excluded: bool = False
    existing_state_reconciled: bool = False

    def missing_requirements(self) -> tuple[str, ...]:
        """List unmet prerequisites with remediation guidance."""
        checks = (
            (
                self.c6a_supported,
                "C6a capability not confirmed SUPPORTED (verify atomic final reflection backend)",
            ),
            (
                self.c6b_ready,
                "C6b final PR verification-generation pinning and atomic reflection not ready",
            ),
            (
                self.c7_ready,
                "C7 shared global Worker reservation, lease, GC, and restart consistency not ready",
            ),
            (
                self.c8b_ready,
                "C8b multi-EPIC scheduler/allocator not completed; parallel execution is disabled",
            ),
            (
                self.legacy_paths_excluded,
                "legacy/serial client paths are not verified excluded (§4.6 bypass prevention)",
            ),
            (
                self.existing_state_reconciled,
                "existing leases, active Workers, and pending reflection states are not reconciled",
            ),
        )
        return tuple(msg for ready, msg in checks if not ready)


DEFAULT_MULTI_EPIC_CAPABILITIES = MultiEpicCapabilities()


def check_multi_epic_activation(
    *,
    max_active_epics: int,
    stale_read_gate: str,
    semantic_review_mode: str,
    review_enabled: bool,
    capabilities: MultiEpicCapabilities | None = None,
) -> list[str]:
    """Return all blocking errors preventing `max_active_epics >= 2` activation."""
    errors: list[str] = []
    if max_active_epics <= 1:
        return errors
    rule_err = validate_multi_epic_config_rules(
        max_active_epics=max_active_epics,
        stale_read_gate=stale_read_gate,
        semantic_review_mode=semantic_review_mode,
        review_enabled=review_enabled,
    )
    if rule_err is not None:
        errors.append(rule_err)
    caps = capabilities if capabilities is not None else DEFAULT_MULTI_EPIC_CAPABILITIES
    errors.extend(caps.missing_requirements())
    return errors


@dataclass(frozen=True)
class SharedMultiEpicState:
    """Repository/target-scoped shared control state for multi-EPIC execution (§4.6)."""

    repository: str
    target_branch: str
    mode: str
    reservation_protocol_generation: int
    config_generation: int
    max_active_epics: int
    max_concurrent: int
    max_launches_per_window: int | None
    window_seconds: int
    stale_read_gate: str
    capabilities: MultiEpicCapabilities = field(default_factory=MultiEpicCapabilities)

    def __post_init__(self) -> None:
        if not self.repository or not isinstance(self.repository, str):
            raise ValueError(
                "SharedMultiEpicState.repository must be a non-empty string"
            )
        if not self.target_branch or not isinstance(self.target_branch, str):
            raise ValueError(
                "SharedMultiEpicState.target_branch must be a non-empty string"
            )
        if self.mode not in VALID_SHARED_EXECUTION_MODES:
            raise ValueError(f"invalid shared execution mode: {self.mode!r}")
        for name in (
            "reservation_protocol_generation",
            "config_generation",
            "window_seconds",
        ):
            val = getattr(self, name)
            if not _is_strict_int(val) or val < 1:
                raise ValueError(f"SharedMultiEpicState.{name} must be an integer >= 1")
        validate_max_active_epics_value(self.max_active_epics)
        if not _is_strict_int(self.max_concurrent) or self.max_concurrent < 0:
            raise ValueError(
                "SharedMultiEpicState.max_concurrent must be an integer >= 0"
            )
        if self.max_launches_per_window is not None and (
            not _is_strict_int(self.max_launches_per_window)
            or self.max_launches_per_window < 0
        ):
            raise ValueError(
                "SharedMultiEpicState.max_launches_per_window must be None or an integer >= 0"
            )
        if self.mode == MULTI_EPIC_MODE_PARALLEL:
            if self.max_active_epics < 2:
                raise ValueError("parallel shared state requires max_active_epics >= 2")
            if self.stale_read_gate != "required":
                raise ValueError(
                    "parallel shared state requires stale_read_gate = 'required'"
                )

    def safety_signature(self) -> tuple[object, ...]:
        """Tuple of safety-critical fields whose change requires a new config generation."""
        return (
            self.mode,
            self.reservation_protocol_generation,
            self.max_active_epics,
            self.max_concurrent,
            self.max_launches_per_window,
            self.window_seconds,
            self.stale_read_gate,
        )

    def advance_generation(self, **changes: Any) -> SharedMultiEpicState:
        """Return updated state, incrementing `config_generation` if safety conditions changed."""
        if not changes:
            return self
        candidate = replace(self, **changes)
        if candidate.safety_signature() != self.safety_signature():
            return replace(candidate, config_generation=self.config_generation + 1)
        return candidate

    def to_dict(self) -> dict[str, Any]:
        return {
            "repository": self.repository,
            "target_branch": self.target_branch,
            "mode": self.mode,
            "reservation_protocol_generation": self.reservation_protocol_generation,
            "config_generation": self.config_generation,
            "max_active_epics": self.max_active_epics,
            "max_concurrent": self.max_concurrent,
            "max_launches_per_window": self.max_launches_per_window,
            "window_seconds": self.window_seconds,
            "stale_read_gate": self.stale_read_gate,
            "capabilities": {
                "c6a_supported": self.capabilities.c6a_supported,
                "c6b_ready": self.capabilities.c6b_ready,
                "c7_ready": self.capabilities.c7_ready,
                "c8b_ready": self.capabilities.c8b_ready,
                "legacy_paths_excluded": self.capabilities.legacy_paths_excluded,
                "existing_state_reconciled": self.capabilities.existing_state_reconciled,
            },
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SharedMultiEpicState:
        raw_caps = data.get("capabilities")
        caps = (
            MultiEpicCapabilities(
                c6a_supported=bool(raw_caps.get("c6a_supported", False)),
                c6b_ready=bool(raw_caps.get("c6b_ready", False)),
                c7_ready=bool(raw_caps.get("c7_ready", False)),
                c8b_ready=bool(raw_caps.get("c8b_ready", False)),
                legacy_paths_excluded=bool(
                    raw_caps.get("legacy_paths_excluded", False)
                ),
                existing_state_reconciled=bool(
                    raw_caps.get("existing_state_reconciled", False)
                ),
            )
            if isinstance(raw_caps, Mapping)
            else MultiEpicCapabilities()
        )
        return cls(
            repository=data["repository"],
            target_branch=data["target_branch"],
            mode=data["mode"],
            reservation_protocol_generation=data["reservation_protocol_generation"],
            config_generation=data["config_generation"],
            max_active_epics=data["max_active_epics"],
            max_concurrent=data["max_concurrent"],
            max_launches_per_window=data.get("max_launches_per_window"),
            window_seconds=data["window_seconds"],
            stale_read_gate=data["stale_read_gate"],
            capabilities=caps,
        )


@dataclass(frozen=True)
class SharedStateDecision:
    """Decision from evaluating a local request against shared multi-EPIC state (§4.6)."""

    allowed: bool
    status: str  # allowed_serial | requires_activation | allowed_parallel | enforce_shared | hold | denied
    reason: str
    remediation: str = ""


def _detect_local_relaxation(
    shared: SharedMultiEpicState,
    *,
    local_max_active_epics: int,
    local_max_concurrent: int,
    local_max_launches_per_window: int | None,
    local_window_seconds: int,
    local_stale_read_gate: str,
) -> list[str]:
    issues: list[str] = []
    if local_max_active_epics > shared.max_active_epics:
        issues.append(
            f"local max_active_epics={local_max_active_epics} exceeds shared limit {shared.max_active_epics}"
        )
    if local_max_concurrent > shared.max_concurrent:
        issues.append(
            f"local max_concurrent={local_max_concurrent} exceeds shared limit {shared.max_concurrent}"
        )
    if shared.max_launches_per_window is not None:
        if local_max_launches_per_window is None:
            issues.append(
                f"local max_launches_per_window=None relaxes shared limit {shared.max_launches_per_window}"
            )
        elif local_max_launches_per_window > shared.max_launches_per_window:
            issues.append(
                f"local max_launches_per_window={local_max_launches_per_window} "
                f"exceeds shared limit {shared.max_launches_per_window}"
            )
        if local_window_seconds < shared.window_seconds:
            issues.append(
                f"local window_seconds={local_window_seconds} relaxes shared window {shared.window_seconds}"
            )
    if local_max_active_epics >= 2 and local_stale_read_gate != "required":
        issues.append(
            f"local stale_read_gate={local_stale_read_gate!r} relaxes shared requirement 'required'"
        )
    return issues


def _check_generation_mismatch(
    shared_state: SharedMultiEpicState,
    local_protocol_generation: int,
    local_config_generation: int | None,
) -> SharedStateDecision | None:
    if local_protocol_generation != shared_state.reservation_protocol_generation:
        return SharedStateDecision(
            allowed=False,
            status="denied",
            reason=(
                f"reservation protocol generation mismatch: local={local_protocol_generation}, "
                f"shared={shared_state.reservation_protocol_generation}"
            ),
            remediation="upgrade client to the shared reservation protocol generation before running",
        )
    if (
        local_config_generation is not None
        and local_config_generation != shared_state.config_generation
    ):
        return SharedStateDecision(
            allowed=False,
            status="denied",
            reason=(
                f"shared config generation mismatch: local={local_config_generation}, "
                f"shared={shared_state.config_generation}"
            ),
            remediation="reload the latest shared multi-EPIC configuration generation",
        )
    return None


def _evaluate_parallel_shared_access(
    shared_state: SharedMultiEpicState,
    *,
    local_max_active_epics: int,
    local_max_concurrent: int,
    local_max_launches_per_window: int | None,
    local_window_seconds: int,
    local_stale_read_gate: str,
    local_protocol_generation: int,
    local_config_generation: int | None,
    can_enforce_shared_contract: bool,
) -> SharedStateDecision:
    mismatch = _check_generation_mismatch(
        shared_state, local_protocol_generation, local_config_generation
    )
    if mismatch is not None:
        return mismatch
    relaxations = _detect_local_relaxation(
        shared_state,
        local_max_active_epics=local_max_active_epics,
        local_max_concurrent=local_max_concurrent,
        local_max_launches_per_window=local_max_launches_per_window,
        local_window_seconds=local_window_seconds,
        local_stale_read_gate=local_stale_read_gate,
    )
    if relaxations:
        return SharedStateDecision(
            allowed=False,
            status="denied",
            reason="local configuration relaxes shared safety limits: "
            + "; ".join(relaxations),
            remediation="align local limits and stale_read_gate with the shared control state",
        )
    if local_max_active_epics <= 1:
        if can_enforce_shared_contract:
            return SharedStateDecision(
                allowed=True,
                status="enforce_shared",
                reason="parallel mode is active; enforcing shared multi-EPIC contract on local serial setting",
            )
        return SharedStateDecision(
            allowed=False,
            status="denied",
            reason="parallel mode is active and client cannot enforce the shared contract",
            remediation="upgrade client or wait for a safe revert to serial mode",
        )
    return SharedStateDecision(
        allowed=True,
        status="allowed_parallel",
        reason="client matches shared protocol and config generation",
    )


def evaluate_shared_state_access(
    *,
    shared_state: SharedMultiEpicState | None,
    local_max_active_epics: int,
    local_max_concurrent: int,
    local_max_launches_per_window: int | None,
    local_stale_read_gate: str,
    local_window_seconds: int = 7200,
    local_protocol_generation: int = SUPPORTED_RESERVATION_PROTOCOL_GENERATION,
    local_config_generation: int | None = None,
    can_enforce_shared_contract: bool = True,
) -> SharedStateDecision:
    """Evaluate a local client request against the §4.6 shared-state truth table."""
    if shared_state is None or shared_state.mode == MULTI_EPIC_MODE_SERIAL:
        if local_max_active_epics <= 1:
            return SharedStateDecision(
                allowed=True,
                status="allowed_serial",
                reason="unmanaged or serial shared state with max_active_epics=1",
            )
        return SharedStateDecision(
            allowed=False,
            status="requires_activation",
            reason="parallel mode requested from serial/unmanaged state",
            remediation="verify all activation prerequisites (C6a/C6b/C7/C8b, legacy exclusion, reconciliation) before switching shared state",
        )
    if shared_state.mode in {MULTI_EPIC_MODE_MIGRATING, MULTI_EPIC_MODE_UNKNOWN}:
        return SharedStateDecision(
            allowed=False,
            status="hold",
            reason=f"shared state mode is {shared_state.mode!r}; holding dispatch until reconciled",
            remediation="reconcile shared multi-EPIC control state before resuming claim/integration/reflection",
        )
    return _evaluate_parallel_shared_access(
        shared_state,
        local_max_active_epics=local_max_active_epics,
        local_max_concurrent=local_max_concurrent,
        local_max_launches_per_window=local_max_launches_per_window,
        local_window_seconds=local_window_seconds,
        local_stale_read_gate=local_stale_read_gate,
        local_protocol_generation=local_protocol_generation,
        local_config_generation=local_config_generation,
        can_enforce_shared_contract=can_enforce_shared_contract,
    )


@dataclass(frozen=True)
class PendingMultiEpicState:
    """Counts of in-flight/unconfirmed items that must be preserved on serial revert."""

    unconfirmed_reservations: int = 0
    pending_reflections: int = 0
    unknown_reflection_results: int = 0
    unconfirmed_evidence: int = 0
    unresolved_conflicts: int = 0
    active_ownership_records: int = 0


@dataclass(frozen=True)
class SerialRevertDecision:
    """Outcome of attempting to revert shared state from parallel back to serial."""

    allowed: bool
    status: str  # reverted | hold
    stop_new_allocation: bool
    preserve_pending_state: bool
    blocking_reasons: tuple[str, ...] = ()
    next_state: SharedMultiEpicState | None = None
    remediation: str = ""


def evaluate_serial_revert(
    *,
    shared_state: SharedMultiEpicState,
    pending: PendingMultiEpicState,
    ownership_preserved: bool,
) -> SerialRevertDecision:
    """Guard transitioning shared state back to serial without losing pending state (§4.6)."""
    reasons: list[str] = []
    if pending.unconfirmed_reservations > 0:
        reasons.append(f"{pending.unconfirmed_reservations} unconfirmed reservation(s)")
    if pending.pending_reflections > 0:
        reasons.append(f"{pending.pending_reflections} pending reflection(s)")
    if pending.unknown_reflection_results > 0:
        reasons.append(
            f"{pending.unknown_reflection_results} unknown reflection result(s)"
        )
    if pending.unconfirmed_evidence > 0:
        reasons.append(f"{pending.unconfirmed_evidence} unconfirmed evidence record(s)")
    if pending.unresolved_conflicts > 0:
        reasons.append(f"{pending.unresolved_conflicts} unresolved conflict(s)")
    if pending.active_ownership_records > 0:
        reasons.append(f"{pending.active_ownership_records} active ownership record(s)")
    if not ownership_preserved:
        reasons.append("ownership preservation is not confirmed")

    if reasons:
        return SerialRevertDecision(
            allowed=False,
            status="hold",
            stop_new_allocation=True,
            preserve_pending_state=True,
            blocking_reasons=tuple(reasons),
            next_state=None,
            remediation="stop new allocations, reconcile/preserve all pending items, and retry revert",
        )

    reverted = shared_state.advance_generation(
        mode=MULTI_EPIC_MODE_SERIAL,
        max_active_epics=DEFAULT_MAX_ACTIVE_EPICS,
    )
    return SerialRevertDecision(
        allowed=True,
        status="reverted",
        stop_new_allocation=True,
        preserve_pending_state=True,
        blocking_reasons=(),
        next_state=reverted,
    )
