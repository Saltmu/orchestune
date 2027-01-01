"""Multi-EPIC shared-state and capability guard helpers for EPIC queues."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import replace
from typing import Any, Protocol, TypeVar

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.config.multi_epic import (
    MultiEpicCapabilities,
    SharedMultiEpicState,
    check_multi_epic_activation,
    evaluate_shared_state_access,
)


class _MultiEpicRuntime(Protocol):
    @property
    def shared_state(self) -> SharedMultiEpicState | None: ...
    @property
    def capabilities(self) -> MultiEpicCapabilities | None: ...
    @property
    def local_protocol_generation(self) -> int: ...
    @property
    def local_config_generation(self) -> int | None: ...
    @property
    def can_enforce_shared_contract(self) -> bool: ...
    @property
    def get_shared_state(
        self,
    ) -> Callable[[], SharedMultiEpicState | None] | None: ...
    @property
    def get_capabilities(
        self,
    ) -> Callable[[], MultiEpicCapabilities | None] | None: ...


_RT = TypeVar("_RT", bound=_MultiEpicRuntime)


def apply_shared_cycle_config(
    epic_cfg: DispatcherConfig, shared_cfg: DispatcherConfig
) -> DispatcherConfig:
    if (
        epic_cfg.stale_read_gate == shared_cfg.stale_read_gate
        and epic_cfg.window_seconds == shared_cfg.window_seconds
    ):
        return epic_cfg
    return replace(
        epic_cfg,
        stale_read_gate=shared_cfg.stale_read_gate,
        window_seconds=shared_cfg.window_seconds,
    )


def _activation_block_detail(
    config: DispatcherConfig, rt: _MultiEpicRuntime, fallback: str
) -> str:
    caps = (
        rt.capabilities
        if rt.capabilities is not None
        else (rt.shared_state.capabilities if rt.shared_state is not None else None)
    )
    errors = check_multi_epic_activation(
        max_active_epics=config.max_active_epics,
        stale_read_gate=config.stale_read_gate,
        semantic_review_mode=config.semantic_review_mode,
        review_enabled=os.environ.get("ORCHESTUNE_SEMANTIC_REVIEW", "1") != "0",
        capabilities=caps,
    )
    return "; ".join(errors) if errors else fallback


def _enforce_shared_config(
    config: DispatcherConfig,
    rt: _MultiEpicRuntime,
    on_block: Callable[[str], int],
) -> tuple[DispatcherConfig | None, int | None]:
    shared = rt.shared_state
    if shared is None:
        return config, None
    caps = rt.capabilities if rt.capabilities is not None else shared.capabilities
    missing = caps.missing_requirements()
    if missing:
        return None, on_block("; ".join(missing))
    review_enabled = os.environ.get("ORCHESTUNE_SEMANTIC_REVIEW", "1") != "0"
    if config.semantic_review_mode != "required" or not review_enabled:
        detail = (
            "shared parallel state requires semantic_review_mode='required' "
            "and enabled Layer-2 semantic review to enforce stale_read_gate='required'"
        )
        return None, on_block(detail)
    effective_window = (
        max(config.window_seconds, shared.window_seconds)
        if shared.max_launches_per_window is not None
        else config.window_seconds
    )
    enforced = replace(
        config,
        stale_read_gate=shared.stale_read_gate,
        window_seconds=effective_window,
    )
    return enforced, None


def _check_multi_epic_guard(
    config: DispatcherConfig,
    rt: _MultiEpicRuntime,
    on_block: Callable[[str], int],
) -> tuple[DispatcherConfig | None, int | None]:
    if rt.shared_state is None and config.max_active_epics <= 1:
        return config, None
    decision = evaluate_shared_state_access(
        shared_state=rt.shared_state,
        local_max_active_epics=config.max_active_epics,
        local_max_concurrent=config.max_concurrent,
        local_max_launches_per_window=config.max_launches_per_window,
        local_window_seconds=config.window_seconds,
        local_stale_read_gate=config.stale_read_gate,
        local_protocol_generation=rt.local_protocol_generation,
        local_config_generation=rt.local_config_generation,
        can_enforce_shared_contract=rt.can_enforce_shared_contract,
    )
    if not decision.allowed:
        if decision.status == "requires_activation":
            detail = _activation_block_detail(config, rt, decision.reason)
        else:
            detail = (
                f"{decision.reason} ({decision.remediation})"
                if decision.remediation
                else decision.reason
            )
        return None, on_block(detail)
    if decision.status == "enforce_shared":
        return _enforce_shared_config(config, rt, on_block)
    if decision.status == "allowed_parallel":
        detail = _activation_block_detail(config, rt, "")
        if detail:
            return None, on_block(detail)
    return config, None


def _fetch_multi_epic_probe(
    label: str,
    getter: Callable[[], Any] | None,
    current: Any,
    require_present: bool,
    on_block: Callable[[str], int],
    *,
    missing_message: str | None = None,
) -> tuple[Any, int | None]:
    if getter is None:
        return current, None
    try:
        value = getter()
    except Exception as exc:  # noqa: BLE001 - fail closed on state fetch errors
        return None, on_block(f"{label} fetch failed: {exc}")
    if value is None and require_present:
        return None, on_block(missing_message or f"{label} unavailable")
    return value, None


def _merge_rechecked_runtime(
    rt: _RT,
    shared: SharedMultiEpicState | None,
    caps: MultiEpicCapabilities | None,
) -> _RT:
    pinned = rt.local_config_generation
    if pinned is None:
        prev = rt.shared_state if rt.shared_state is not None else shared
        pinned = prev.config_generation if prev is not None else None
    if (
        shared is rt.shared_state
        and caps is rt.capabilities
        and pinned == rt.local_config_generation
    ):
        return rt
    return replace(
        rt,  # type: ignore[type-var]
        shared_state=shared,
        capabilities=caps,
        local_config_generation=pinned,
    )


def recheck_multi_epic(
    config: DispatcherConfig,
    rt: _RT,
    on_block: Callable[[str], int],
) -> tuple[_RT | None, DispatcherConfig | None, int | None]:
    was_managed = rt.shared_state is not None or config.max_active_epics >= 2
    shared, err = _fetch_multi_epic_probe(
        "shared state",
        rt.get_shared_state,
        rt.shared_state,
        was_managed,
        on_block,
    )
    if err is not None:
        return None, None, err
    caps = (
        shared.capabilities
        if rt.get_shared_state is not None
        and rt.get_capabilities is None
        and shared is not None
        else rt.capabilities
    )
    caps, err = _fetch_multi_epic_probe(
        "capability",
        rt.get_capabilities,
        caps,
        was_managed or shared is not None or rt.capabilities is not None,
        on_block,
        missing_message="capability state unavailable",
    )
    if err is not None:
        return None, None, err
    checked = _merge_rechecked_runtime(rt, shared, caps)
    eff_cfg, guard_err = _check_multi_epic_guard(config, checked, on_block)
    if guard_err is not None or eff_cfg is None:
        return None, None, guard_err
    return checked, eff_cfg, None
