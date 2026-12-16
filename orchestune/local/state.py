"""State storage, serialization, and locking for local trial (#1734, #1736, #2510)."""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from orchestune.infra.json_state import write_json_atomic
from orchestune.infra.process_utils import FileLock, FileLockContentionError
from orchestune.local.contracts import (
    TrialError,
    TrialStore,
    canonical_digest,
    decode_attempt,
    decode_state,
    encode_attempt,
    encode_state,
)
from orchestune.local.models import (
    AttemptResult,
    Checkpoint,
    JobSummary,
    TrialPhase,
    TrialState,
)

_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def _invalid_summary(trial_id: str, message: str) -> JobSummary:
    return JobSummary(
        trial_id=trial_id,
        request_summary="",
        phase=None,
        reason="state_invalid",
        updated_at=None,
        revision=None,
        error_code="state_invalid",
        error_message=message,
    )


class LocalTrialStore(TrialStore):
    """FileLock-based atomic storage for local trials."""

    def __init__(
        self,
        common_dir: str | Path,
        primary_root: str | Path,
    ) -> None:
        self.common_dir = Path(common_dir).resolve()
        self.primary_root = Path(primary_root).resolve()
        self.lock_path = self.common_dir / "orchestune" / "local.lock"
        self._is_locked = False
        self._owner_thread: int | None = None
        self._thread_lock = threading.Lock()

    def _validate_id(self, name: str, value: str) -> str:
        if not isinstance(value, str) or not _ID_RE.fullmatch(value):
            raise TrialError(
                "invalid_input", f"{name} must be a 32-character lowercase hex string"
            )
        return value

    def _jobs_root(self) -> Path:
        return self.primary_root / ".orchestune" / "local" / "jobs"

    def _state_path(self, trial_id: str) -> Path:
        self._validate_id("trial_id", trial_id)
        jobs_raw = self._jobs_root()
        if jobs_raw.is_symlink():
            raise TrialError("state_invalid", "Jobs directory cannot be a symlink")
        trials_dir = jobs_raw.resolve()
        raw_trial_dir = jobs_raw / trial_id
        if raw_trial_dir.is_symlink():
            raise TrialError("state_invalid", "Trial directory cannot be a symlink")
        trial_dir = raw_trial_dir.resolve()
        try:
            trial_dir.relative_to(trials_dir)
            trial_dir.relative_to(self.primary_root)
        except ValueError:
            raise TrialError(
                "invalid_input", "trial_id escapes root directory"
            ) from None
        state_file = trial_dir / "state.json"
        if state_file.is_symlink():
            raise TrialError("state_invalid", "State file cannot be a symlink")
        return state_file

    def _attempt_path(self, trial_id: str, attempt_id: str) -> Path:
        self._validate_id("trial_id", trial_id)
        self._validate_id("attempt_id", attempt_id)
        state_file = self._state_path(trial_id)
        attempts_raw = state_file.parent / "attempts"
        if attempts_raw.is_symlink():
            raise TrialError("state_invalid", "Attempts directory cannot be a symlink")
        attempts_dir = attempts_raw.resolve()
        raw_target = attempts_raw / f"{attempt_id}.json"
        if raw_target.is_symlink():
            raise TrialError("state_invalid", "Attempt file cannot be a symlink")
        target = raw_target.resolve()
        try:
            target.relative_to(attempts_dir)
            target.relative_to(self.primary_root)
        except ValueError:
            raise TrialError(
                "invalid_input", "attempt_id escapes root directory"
            ) from None
        return target

    def _require_writer_lock(self) -> None:
        current_thread = threading.get_ident()
        if not self._is_locked or self._owner_thread != current_thread:
            raise TrialError(
                "already_active", "Lock must be held by the current thread for writing"
            )

    @contextmanager
    def lock(self) -> Iterator[None]:
        current_thread = threading.get_ident()
        with self._thread_lock:
            if self._is_locked:
                raise TrialError("already_active", "Trial lock is already held")
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        file_lock = FileLock(self.lock_path, timeout=0)
        try:
            file_lock.acquire()
        except FileLockContentionError as exc:
            raise TrialError("already_active", "Trial file lock contention") from exc
        with self._thread_lock:
            self._is_locked = True
            self._owner_thread = current_thread
        try:
            yield
        finally:
            with self._thread_lock:
                self._is_locked = False
                self._owner_thread = None
            file_lock.release()

    def _summarize_job_dir(self, entry: Path, resolved_jobs: Path) -> JobSummary | None:
        tid = entry.name
        if not _ID_RE.fullmatch(tid):
            return None
        if entry.is_symlink() or not entry.is_dir():
            return _invalid_summary(tid, "Job entry is a symlink or not a directory")
        try:
            resolved_entry = entry.resolve()
            resolved_entry.relative_to(resolved_jobs)
            resolved_entry.relative_to(self.primary_root)
        except ValueError:
            return _invalid_summary(tid, "Job path escapes repository root")
        state_file = entry / "state.json"
        if state_file.is_symlink() or not state_file.is_file():
            return _invalid_summary(tid, "Missing or symlinked state.json")
        try:
            raw = json.loads(state_file.read_text(encoding="utf-8"))
            loaded = decode_state(raw)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, TrialError) as exc:
            return _invalid_summary(tid, f"Failed to read job state: {exc}")
        if loaded.trial_id != tid:
            return _invalid_summary(
                tid, f"trial_id mismatch: {loaded.trial_id} != {tid}"
            )
        if (
            Path(loaded.repository.primary_root).resolve() != self.primary_root
            or Path(loaded.repository.common_dir).resolve() != self.common_dir
        ):
            return _invalid_summary(tid, "Repository identity mismatch")
        summary_text = " ".join(loaded.request.text.split())
        return JobSummary(
            trial_id=loaded.trial_id,
            request_summary=summary_text,
            phase=loaded.phase,
            reason=loaded.reason,
            updated_at=loaded.observation.updated_at,
            revision=loaded.revision,
        )

    def list_jobs(self) -> tuple[JobSummary, ...]:
        jobs_dir = self._jobs_root()
        if not jobs_dir.exists() or jobs_dir.is_symlink() or not jobs_dir.is_dir():
            return ()
        resolved_jobs = jobs_dir.resolve()
        items: list[JobSummary] = []
        for entry in jobs_dir.iterdir():
            summary = self._summarize_job_dir(entry, resolved_jobs)
            if summary is not None:
                items.append(summary)
        items.sort(key=lambda s: s.trial_id)
        items.sort(
            key=lambda s: (s.updated_at is not None, s.updated_at or ""),
            reverse=True,
        )
        return tuple(items)

    def load(self, trial_id: str) -> TrialState:
        self._validate_id("trial_id", trial_id)
        state_path = self._state_path(trial_id)
        if not state_path.exists():
            raise TrialError("not_found", f"Trial {trial_id} not found")
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise TrialError(
                "state_invalid", f"Failed to parse state JSON: {exc}"
            ) from exc
        loaded = decode_state(raw)
        if loaded.trial_id != trial_id:
            raise TrialError(
                "identity_mismatch",
                f"State trial_id {loaded.trial_id} != requested {trial_id}",
            )
        return loaded

    def save(self, state: TrialState, *, expected_revision: int | None) -> None:
        self._require_writer_lock()
        self._validate_id("trial_id", state.trial_id)
        state_path = self._state_path(state.trial_id)
        if expected_revision is None:
            self._save_initial(state, state_path)
        else:
            self._save_revision(state, state_path, expected_revision)

    def _save_initial(self, state: TrialState, state_path: Path) -> None:
        if state.revision != 0:
            raise TrialError(
                "stale_revision",
                f"Initial save requires revision=0, got {state.revision}",
            )
        if state_path.exists():
            existing = self.load(state.trial_id)
            if canonical_digest(encode_state(existing)) == canonical_digest(
                encode_state(state)
            ):
                return
            raise TrialError(
                "stale_revision", "Initial state exists with differing content"
            )
        write_json_atomic(state_path, encode_state(state))

    def _save_revision(
        self, state: TrialState, state_path: Path, expected_rev: int
    ) -> None:
        if not state_path.exists():
            raise TrialError(
                "not_found", f"State file not found for trial {state.trial_id}"
            )
        existing = self.load(state.trial_id)
        if existing.revision != expected_rev or state.revision != expected_rev + 1:
            raise TrialError(
                "stale_revision",
                f"Revision mismatch: expected {expected_rev}, current {existing.revision}, new {state.revision}",
            )
        write_json_atomic(state_path, encode_state(state))

    def record_attempt(self, result: AttemptResult) -> None:
        self._require_writer_lock()
        trial_id = result.input.trial_id
        attempt_id = result.input.attempt_id
        current_state = self.load(trial_id)
        if (
            not current_state.pending_attempt
            or current_state.pending_attempt.attempt_id != attempt_id
        ):
            raise TrialError(
                "state_invalid", f"No matching pending attempt for {attempt_id}"
            )
        attempt_path = self._attempt_path(trial_id, attempt_id)
        if attempt_path.exists():
            existing = self.load_attempt(trial_id, attempt_id)
            if existing and canonical_digest(
                encode_attempt(existing)
            ) == canonical_digest(encode_attempt(result)):
                return
            raise TrialError(
                "state_invalid",
                f"Attempt {attempt_id} already exists with different content",
            )
        write_json_atomic(attempt_path, encode_attempt(result))

    def load_attempt(self, trial_id: str, attempt_id: str) -> AttemptResult | None:
        self._validate_id("trial_id", trial_id)
        self._validate_id("attempt_id", attempt_id)
        target = self._attempt_path(trial_id, attempt_id)
        if not target.exists():
            return None
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except Exception as exc:
            raise TrialError(
                "state_invalid", f"Failed to parse attempt JSON: {exc}"
            ) from exc
        return decode_attempt(raw)

    def close(self, state: TrialState) -> None:
        self._require_writer_lock()
        self._validate_id("trial_id", state.trial_id)
        if (
            state.decision is None
            or state.pending_attempt is not None
            or state.phase != TrialPhase.CLOSED
            or state.checkpoint != Checkpoint.CLOSED
        ):
            raise TrialError(
                "invalid_input",
                "State must be closed with decision and without pending attempts",
            )
        state_path = self._state_path(state.trial_id)
        if not state_path.exists():
            raise TrialError("not_found", f"Trial {state.trial_id} not found")
        self._persist_final_state(state, state_path)

    def _persist_final_state(self, state: TrialState, state_path: Path) -> None:
        existing = self.load(state.trial_id)
        if canonical_digest(encode_state(existing)) != canonical_digest(
            encode_state(state)
        ):
            if state.revision != existing.revision + 1:
                raise TrialError(
                    "stale_revision",
                    f"Final state revision mismatch: expected {existing.revision + 1}, got {state.revision}",
                )
            write_json_atomic(state_path, encode_state(state))
