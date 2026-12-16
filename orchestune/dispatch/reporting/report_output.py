"""Reserve a per-execution result without changing shared atomic-write behavior."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.reporting.progress import safe_stderr
from orchestune.forge import ForgeAuthError
from orchestune.infra.json_state import write_json_atomic
from orchestune.infra.process_utils import file_lock
from orchestune.integrator.failure_diagnostics import (
    extract_failure_diagnostics,
    format_failure_summary,
)


def _business_paths(config: DispatcherConfig) -> set[Path]:
    state = Path(config.run_state_path)
    paths = {
        state,
        Path(config.events_log_path),
        Path(config.not_needed_review_state_path),
        state.with_suffix(".status-intents.json"),
        state.with_suffix(".lock"),
        state.with_suffix(".dispatch-loop.lock"),
    }
    return {p.resolve() for p in paths | {p.with_suffix(".lock") for p in paths}}


def _check_target(path: Path, config: DispatcherConfig) -> None:
    if path.is_symlink():
        raise ValueError(f"report target is a symlink: {path}")
    normalized = path.resolve()
    lock = normalized.with_name(normalized.name + ".report.lock").resolve()
    if normalized.with_name(normalized.name + ".report.lock").is_symlink():
        raise ValueError(f"report lock is a symlink: {path}")
    if normalized in _business_paths(config) or lock in _business_paths(config):
        raise ValueError(f"report target overlaps business state or lock: {path}")
    if path.is_dir():
        raise ValueError(f"report target is a directory: {path}")


def _auto_target(config: DispatcherConfig, run_id: str) -> Path:
    root = Path(config.report_dir) / f"parent-{config.parent_issue_number}"
    root.mkdir(parents=True, exist_ok=True)
    for attempt in range(3):
        identity = run_id if attempt == 0 else f"{run_id}-{uuid4()}"
        directory = root / identity
        try:
            directory.mkdir()
        except FileExistsError:
            continue
        return directory / "result.json"
    raise RuntimeError("could not allocate a unique report directory")


def new_run_id() -> str:
    return f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid4()}"


@dataclass(frozen=True)
class ReportOutput:
    path: Path

    @property
    def failure_path(self) -> Path:
        return self.path.with_name(f"{self.path.stem}.failure{self.path.suffix}")

    def save(self, data: dict) -> None:
        if self.path.exists() or self.path.is_symlink():
            raise ValueError(f"report target already exists: {self.path}")
        write_json_atomic(self.path, data)

    def save_failure_evidence(self, data: dict) -> Path:
        target = self.failure_path
        if target.exists() or target.is_symlink():
            raise ValueError(f"failure report target already exists: {target}")
        write_json_atomic(target, data)
        return target


@contextmanager
def reserve_report(config: DispatcherConfig, run_id: str) -> Iterator[ReportOutput]:
    path = (
        Path(config.report_path)
        if config.report_path is not None
        else _auto_target(config, run_id)
    )
    _check_target(path, config)
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(path.with_name(path.name + ".report.lock"), timeout=0):
        if path.exists() or path.is_symlink():
            raise ValueError(f"report target already exists: {path}")
        fd, probe = tempfile.mkstemp(dir=path.parent, prefix=".report-probe-")
        os.close(fd)
        Path(probe).unlink()
        yield ReportOutput(path)


def record_failed_cycle_evidence(
    config: DispatcherConfig,
    output: ReportOutput,
    exc: Exception,
    *,
    lock_contended: bool = False,
) -> str:
    if lock_contended:
        summary = str(exc)
        suffix = ""
    else:
        diag = extract_failure_diagnostics(exc)
        summary = format_failure_summary(diag)
        try:
            saved = output.save_failure_evidence(
                {
                    "status": "failed",
                    "parent_issue": config.parent_issue_number,
                    "apply": config.apply,
                    "auth_error": isinstance(exc, ForgeAuthError),
                    "error": summary,
                    "failure_diagnostics": diag,
                }
            )
            suffix = f"; failure evidence saved: {saved}"
        except Exception as save_exc:  # noqa: BLE001 - boundary: never mask the original cycle exception if failure evidence cannot be written
            safe_stderr(
                f"failure evidence save failed: {output.failure_path}: {save_exc}"
            )
            suffix = ""
    config.progress.emit(
        "report", "skipped", reason=f"report not created: {output.path}"
    )
    safe_stderr(f"Error: {summary}; report not created: {output.path}{suffix}")
    return summary
