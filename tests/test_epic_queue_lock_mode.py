"""Regression tests for queue remote-lock mode selection (#2396)."""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from orchestune.dispatch import queue as queue_mod
from orchestune.dispatch import remote_lock
from orchestune.dispatch.loop import CycleExecutionOutcome, DispatchLoopOptions
from orchestune.dispatch.queue import (
    QueueRuntime,
    _create_queue_lock,
    run_auto_epic_queue,
    run_explicit_epic_queue,
)
from orchestune.dispatch.remote_lock_contracts import (
    DispatchLockRecord,
    DispatchLockResult,
    DispatchLockStatus,
    format_utc_iso8601,
)
from tests.test_epic_queue import (
    _auto_cfg,
    _AutoDiscoveryFakeForge,
    _base_config,
)


def test_create_queue_lock_and_queue_runners_use_valid_dispatch_lock_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _auto_cfg(tmp_path, _AutoDiscoveryFakeForge(labeled_epics=[]), lock="auto")
    seen_modes: list[tuple[str, str]] = []

    monkeypatch.setattr(queue_mod, "resolve_lock_repo_root", lambda _p: tmp_path)
    monkeypatch.setattr(remote_lock, "has_git_remote", lambda *_a, **_kw: True)

    def fake_acquire(
        _repo_root: Path,
        *,
        parent_issue_number: int | None = None,
        scope: str = "parent",
        mode: str = "single",
        ttl_seconds: int = 900,
        now: Any = None,
        remote: str = "origin",
    ) -> DispatchLockResult:
        seen_modes.append((scope, mode))
        ts = now or datetime.now(UTC)
        rec = DispatchLockRecord(
            schema_version=1,
            lock_id="lock-1",
            parent_issue_number=parent_issue_number,
            holder_id="holder-1",
            mode=mode,
            acquired_at=format_utc_iso8601(ts),
            renewed_at=format_utc_iso8601(ts),
            expires_at=format_utc_iso8601(ts + timedelta(seconds=ttl_seconds)),
            ttl_seconds=ttl_seconds,
            scope=scope,
        )
        return DispatchLockResult(
            status=DispatchLockStatus.ACQUIRED,
            ref="refs/orchestune/dispatch-locks/queue",
            record=rec,
            commit_sha="0" * 40,
        )

    def fake_release(*_a: Any, **_kw: Any) -> DispatchLockResult:
        return DispatchLockResult(
            status=DispatchLockStatus.RELEASED,
            ref="refs/orchestune/dispatch-locks/queue",
        )

    monkeypatch.setattr(remote_lock, "acquire_dispatch_lock", fake_acquire)
    monkeypatch.setattr(remote_lock, "release_dispatch_lock", fake_release)

    assert _create_queue_lock(cfg, tmp_path, QueueRuntime()).mode == "single"
    assert _create_queue_lock(cfg, tmp_path, QueueRuntime(), mode="loop").mode == "loop"

    err_loop = io.StringIO()
    code_loop = run_auto_epic_queue(
        cfg,
        loop_options=DispatchLoopOptions(max_cycles=1),
        run_cycle=lambda _c: CycleExecutionOutcome(0),
        cwd=tmp_path,
        runtime=QueueRuntime(stderr=err_loop, list_in_progress_parents=lambda _: ()),
    )
    assert code_loop == 0

    err_single = io.StringIO()
    code_single = run_auto_epic_queue(
        cfg,
        loop_options=None,
        run_cycle=lambda _c: CycleExecutionOutcome(0),
        cwd=tmp_path,
        runtime=QueueRuntime(stderr=err_single, list_in_progress_parents=lambda _: ()),
    )
    assert code_single == 0

    explicit_cfg = _base_config(
        tmp_path, (101,), {101: "CLOSED"}, dispatch_remote_lock="auto"
    )
    err_explicit = io.StringIO()
    code_explicit = run_explicit_epic_queue(
        explicit_cfg,
        loop_options=DispatchLoopOptions(max_cycles=1),
        run_cycle=lambda _c: CycleExecutionOutcome(0),
        cwd=tmp_path,
        runtime=QueueRuntime(stderr=err_explicit),
    )
    assert code_explicit == 0
    assert seen_modes == [("queue", "loop"), ("queue", "single"), ("queue", "loop")]
