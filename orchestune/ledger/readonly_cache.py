"""Stat-based in-memory readonly cache for ``run_state.json``."""

from __future__ import annotations

import copy
import dataclasses
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol, TypeVar, cast

from orchestune.infra import json_state
from orchestune.ledger.recovery_receipts import (
    RecoveryActiveSnapshot,
    RecoveryReceiptBase,
    RecoveryReceiptValue,
)

RawJson = dict[str, Any]
_ReadonlyStatKey = tuple[int, int, int]  # (st_ino, st_mtime_ns, st_size)
READONLY_CACHE_MAX_ENTRIES = 16
READONLY_CACHE_LOCK = threading.Lock()
READONLY_CACHE: dict[str, tuple[_ReadonlyStatKey, Any]] = {}


class _RunStateLike(Protocol):
    active_worktrees: dict[str, Any]
    launch_history: list[float]
    completed_worktrees: list[Any]
    task_reclaim_counts: dict[int, Any]
    pending_lock_release_notices: list[int]
    completion_journal: dict[str, Any]
    completion_reservations: dict[str, Any]
    completion_replay_receipts: dict[str, Any]
    recovery_receipts: dict[str, RecoveryReceiptValue]
    usage_limit_cooldowns: dict[str, float]


_StateT = TypeVar("_StateT", bound=_RunStateLike)


def evict_readonly_cache(path_or_key: str | Path) -> None:
    if isinstance(path_or_key, Path):
        try:
            key = str(path_or_key.resolve())
        except OSError:
            return
    else:
        key = path_or_key
    with READONLY_CACHE_LOCK:
        READONLY_CACHE.pop(key, None)


def stat_readonly_target(
    path: Path,
) -> tuple[str | None, _ReadonlyStatKey | None, bool]:
    resolved_key: str | None = None
    try:
        resolved = path.resolve()
        resolved_key = str(resolved)
        st = os.stat(resolved)
        return resolved_key, (st.st_ino, st.st_mtime_ns, st.st_size), True
    except FileNotFoundError:
        if resolved_key is not None:
            evict_readonly_cache(resolved_key)
        return resolved_key, None, False
    except OSError:
        return None, None, True


def clone_recovery_receipt(receipt: RecoveryReceiptValue) -> RecoveryReceiptValue:
    if not isinstance(receipt, RecoveryReceiptBase):
        return copy.deepcopy(receipt)
    updates: dict[str, object] = {}
    for f in dataclasses.fields(receipt):
        val = getattr(receipt, f.name)
        if isinstance(val, RecoveryActiveSnapshot):
            updates[f.name] = RecoveryActiveSnapshot.from_json(val.to_json())
        elif isinstance(val, list | dict) or dataclasses.is_dataclass(val):
            updates[f.name] = copy.deepcopy(val)
    return cast(
        RecoveryReceiptValue, dataclasses.replace(cast(Any, receipt), **updates)
    )


def clone_run_state(state: _StateT) -> _StateT:
    return cast(
        _StateT,
        dataclasses.replace(
            cast(Any, state),
            active_worktrees={
                key: dataclasses.replace(value)
                for key, value in state.active_worktrees.items()
            },
            launch_history=list(state.launch_history),
            completed_worktrees=[
                copy.deepcopy(value) for value in state.completed_worktrees
            ],
            task_reclaim_counts={
                key: dataclasses.replace(value)
                for key, value in state.task_reclaim_counts.items()
            },
            pending_lock_release_notices=list(state.pending_lock_release_notices),
            completion_journal={
                key: copy.deepcopy(value)
                for key, value in state.completion_journal.items()
            },
            completion_reservations={
                key: copy.deepcopy(value)
                for key, value in state.completion_reservations.items()
            },
            completion_replay_receipts={
                key: copy.deepcopy(value)
                for key, value in state.completion_replay_receipts.items()
            },
            recovery_receipts={
                key: clone_recovery_receipt(value)
                for key, value in state.recovery_receipts.items()
            },
            usage_limit_cooldowns=dict(state.usage_limit_cooldowns),
        ),
    )


def get_cached_readonly_state(
    resolved_key: str, stat_key: _ReadonlyStatKey
) -> Any | None:
    with READONLY_CACHE_LOCK:
        entry = READONLY_CACHE.get(resolved_key)
        if entry is not None and entry[0] == stat_key:
            return clone_run_state(entry[1])
    return None


def store_cached_readonly_state(
    resolved_key: str, stat_key: _ReadonlyStatKey, state: Any
) -> None:
    with READONLY_CACHE_LOCK:
        if (
            len(READONLY_CACHE) >= READONLY_CACHE_MAX_ENTRIES
            and resolved_key not in READONLY_CACHE
        ):
            oldest_key = next(iter(READONLY_CACHE))
            READONLY_CACHE.pop(oldest_key, None)
        READONLY_CACHE[resolved_key] = (stat_key, state)


def load_cached_readonly(
    path: str | Path,
    parse_fn: Callable[[RawJson], _StateT],
    empty_factory: Callable[[], _StateT],
) -> _StateT:
    """Read run_state.json without recovery or writes, using stat-based caching."""
    path = Path(path)
    resolved_key, stat_key, exists = stat_readonly_target(path)
    if not exists:
        return empty_factory()
    if resolved_key is not None and stat_key is not None:
        cached = get_cached_readonly_state(resolved_key, stat_key)
        if cached is not None:
            return cast(_StateT, cached)
    try:
        data = json_state.read_json_readonly(path)
    except (OSError, ValueError) as error:
        if resolved_key is not None:
            evict_readonly_cache(resolved_key)
        raise ValueError("run_state.json could not be read without recovery") from error
    if data is None and not path.exists():
        if resolved_key is not None:
            evict_readonly_cache(resolved_key)
        return empty_factory()
    if not isinstance(data, dict):
        if resolved_key is not None:
            evict_readonly_cache(resolved_key)
        raise ValueError("run_state.json root must be an object")
    try:
        state = parse_fn(data)
    except Exception:
        if resolved_key is not None:
            evict_readonly_cache(resolved_key)
        raise
    if resolved_key is not None and stat_key is not None:
        store_cached_readonly_state(resolved_key, stat_key, state)
        return clone_run_state(state)
    return state
