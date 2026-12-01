"""Safe pruning of old dispatch reports, .orchestune/tmp/, and logs (#1997)."""

from __future__ import annotations

import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypedDict, Unpack

from orchestune.complete.contracts import CompleteStage
from orchestune.infra.process_utils import FileLock, FileLockContentionError
from orchestune.ledger.completion_records import InvalidLedgerRecord
from orchestune.ledger.run_state import RunState, load_run_state_readonly

PruneTarget = Literal["all", "reports", "tmp", "logs"]
_VALID_TARGETS = frozenset({"all", "reports", "tmp", "logs"})


class MaintenancePruneError(RuntimeError):
    """Raised when runtime artifact pruning fails validation or I/O."""


class MaintenanceLockError(MaintenancePruneError):
    """Raised when runtime locks are held during pruning."""


@dataclass(frozen=True, slots=True)
class PruneCandidate:
    """Single file or directory eligible for pruning."""

    target: str
    path: Path
    size_bytes: int


@dataclass(frozen=True, slots=True)
class PruneResult:
    """Summary of a prune preview or apply execution."""

    applied: bool
    candidates: tuple[PruneCandidate, ...]
    skipped_protected: int
    freed_bytes: int


@dataclass(frozen=True, slots=True)
class _ProtectionSet:
    paths: frozenset[Path]
    tokens: frozenset[str]
    issue_patterns: tuple[re.Pattern[str], ...]


def _add_path(paths: set[Path], raw: str | None) -> None:
    if isinstance(raw, str) and raw.strip():
        paths.add(Path(raw).resolve(strict=False))


def _record_incomplete_completion(
    key: str,
    rec: object,
    tokens: set[str],
    issues: set[int],
) -> None:
    if isinstance(rec, InvalidLedgerRecord):
        tokens.add(key)
        if isinstance(rec.raw_json, dict):
            raw_cid = rec.raw_json.get("completion_id")
            if isinstance(raw_cid, str) and raw_cid.strip():
                tokens.add(raw_cid)
            raw_issue = rec.raw_json.get("issue_number")
            if isinstance(raw_issue, int) and not isinstance(raw_issue, bool):
                issues.add(raw_issue)
        return
    if getattr(rec, "stage", None) == CompleteStage.HANDED_OFF:
        return
    tokens.add(key)
    cid = getattr(rec, "completion_id", None)
    if isinstance(cid, str) and cid.strip():
        tokens.add(cid)
    issue_no = getattr(rec, "issue_number", None)
    if isinstance(issue_no, int) and not isinstance(issue_no, bool):
        issues.add(issue_no)


def _build_protection_set(state: RunState) -> _ProtectionSet:
    paths: set[Path] = set()
    tokens: set[str] = set()
    issues: set[int] = set()

    for claim_key, active in state.active_worktrees.items():
        tokens.add(claim_key)
        if active.claim.claim_id:
            tokens.add(active.claim.claim_id)
        issues.add(active.core.issue_number)
        _add_path(paths, active.launch.launch_log_path)
        _add_path(paths, active.core.worktree_path)

    for key, journal_rec in state.completion_journal.items():
        _record_incomplete_completion(key, journal_rec, tokens, issues)
    for key, res_rec in state.completion_reservations.items():
        _record_incomplete_completion(key, res_rec, tokens, issues)

    patterns = tuple(re.compile(rf"(?<!\d){num}(?!\d)") for num in sorted(issues))
    return _ProtectionSet(
        paths=frozenset(paths),
        tokens=frozenset(t for t in tokens if t),
        issue_patterns=patterns,
    )


def _is_active_lock_file(path: Path) -> bool:
    name = path.name
    if name.endswith(".report.lock"):
        try:
            with FileLock(path, timeout=0.0):
                return False
        except FileLockContentionError:
            return True
    return name.endswith(".lock")


def _matches_protected_text(rel_text: str, protected: _ProtectionSet) -> bool:
    if any(token in rel_text for token in protected.tokens):
        return True
    return any(pattern.search(rel_text) for pattern in protected.issue_patterns)


def _path_overlaps_protected(resolved: Path, protected: _ProtectionSet) -> bool:
    for item in protected.paths:
        if (
            resolved == item
            or resolved.is_relative_to(item)
            or item.is_relative_to(resolved)
        ):
            return True
    return False


def _dir_contains_protected(
    directory: Path, root_resolved: Path, protected: _ProtectionSet
) -> bool:
    for current, dirnames, filenames in os.walk(directory, followlinks=False):
        current_path = Path(current)
        for name in [*dirnames, *filenames]:
            child = current_path / name
            if child.is_symlink() or _is_active_lock_file(child):
                return True
            resolved = child.resolve(strict=False)
            if not resolved.is_relative_to(root_resolved):
                return True
            if _path_overlaps_protected(resolved, protected):
                return True
    return False


def _is_protected(entry: Path, root_resolved: Path, protected: _ProtectionSet) -> bool:
    if entry.is_symlink() or _is_active_lock_file(entry):
        return True
    resolved = entry.resolve(strict=False)
    if not resolved.is_relative_to(root_resolved):
        return True
    if _path_overlaps_protected(resolved, protected):
        return True
    rel_text = resolved.relative_to(root_resolved).as_posix()
    if _matches_protected_text(rel_text, protected):
        return True
    if entry.is_dir():
        return _dir_contains_protected(entry, root_resolved, protected)
    return False


def _entry_size_bytes(entry: Path) -> int:
    if entry.is_symlink():
        return 0
    if entry.is_file():
        return entry.stat().st_size
    total = 0
    for current, _dirnames, filenames in os.walk(entry, followlinks=False):
        current_path = Path(current)
        for name in filenames:
            child = current_path / name
            if not child.is_symlink() and child.is_file():
                total += child.stat().st_size
    return total


def _entry_mtime(entry: Path) -> float:
    return entry.lstat().st_mtime


def _scan_flat_dir(
    target_name: str,
    root: Path,
    cutoff: float,
    protected: _ProtectionSet,
) -> tuple[list[PruneCandidate], int]:
    if not root.exists() or root.is_symlink() or not root.is_dir():
        return [], 0
    root_resolved = root.resolve(strict=False)
    candidates: list[PruneCandidate] = []
    skipped = 0
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if _is_protected(entry, root_resolved, protected):
            skipped += 1
            continue
        if _entry_mtime(entry) <= cutoff:
            candidates.append(
                PruneCandidate(target_name, entry, _entry_size_bytes(entry))
            )
    return candidates, skipped


def _prune_report_group(
    entries: list[Path],
    root_resolved: Path,
    cutoff: float,
    keep_latest: int,
    protected: _ProtectionSet,
) -> tuple[list[PruneCandidate], int]:
    ordered = sorted(entries, key=_entry_mtime, reverse=True)
    candidates: list[PruneCandidate] = []
    skipped = 0
    for index, entry in enumerate(ordered):
        if index < keep_latest:
            skipped += 1
            continue
        if _is_protected(entry, root_resolved, protected):
            skipped += 1
            continue
        if _entry_mtime(entry) <= cutoff:
            candidates.append(
                PruneCandidate("reports", entry, _entry_size_bytes(entry))
            )
    return candidates, skipped


def _scan_reports_dir(
    report_dir: Path,
    cutoff: float,
    keep_latest: int,
    protected: _ProtectionSet,
) -> tuple[list[PruneCandidate], int]:
    if not report_dir.exists() or report_dir.is_symlink() or not report_dir.is_dir():
        return [], 0
    root_resolved = report_dir.resolve(strict=False)
    candidates: list[PruneCandidate] = []
    skipped = 0
    direct_entries: list[Path] = []
    for entry in sorted(report_dir.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.resolve(strict=False).is_relative_to(
            root_resolved
        ):
            skipped += 1
            continue
        if entry.is_dir() and entry.name.startswith("parent-"):
            children = sorted(entry.iterdir(), key=lambda p: p.name)
            group_cands, group_skip = _prune_report_group(
                children, root_resolved, cutoff, keep_latest, protected
            )
            candidates.extend(group_cands)
            skipped += group_skip
        else:
            direct_entries.append(entry)
    if direct_entries:
        flat_cands, flat_skip = _prune_report_group(
            direct_entries, root_resolved, cutoff, keep_latest, protected
        )
        candidates.extend(flat_cands)
        skipped += flat_skip
    return candidates, skipped


def _delete_candidate(candidate: PruneCandidate) -> int:
    if candidate.path.is_symlink():
        raise MaintenancePruneError(f"Refusing to delete symlink: {candidate.path}")
    if candidate.path.is_dir():
        shutil.rmtree(candidate.path)
    elif candidate.path.exists():
        candidate.path.unlink()
    return candidate.size_bytes


def _load_protection_locked(run_state_path: Path) -> _ProtectionSet:
    if not run_state_path.exists():
        return _build_protection_set(RunState())
    try:
        state = load_run_state_readonly(run_state_path)
    except (OSError, ValueError, RuntimeError) as exc:
        raise MaintenancePruneError(
            f"Failed to load run_state at {run_state_path}: {exc}"
        ) from exc
    return _build_protection_set(state)


def _prune_locked(
    *,
    run_state_path: Path,
    report_dir: Path,
    log_dir: Path,
    resolved_tmp_dir: Path,
    target: PruneTarget,
    cutoff: float,
    keep_latest: int,
    apply: bool,
) -> PruneResult:
    protected = _load_protection_locked(run_state_path)
    candidates: list[PruneCandidate] = []
    skipped = 0
    if target in {"all", "reports"}:
        c, s = _scan_reports_dir(report_dir, cutoff, keep_latest, protected)
        candidates.extend(c)
        skipped += s
    if target in {"all", "tmp"}:
        c, s = _scan_flat_dir("tmp", resolved_tmp_dir, cutoff, protected)
        candidates.extend(c)
        skipped += s
    if target in {"all", "logs"}:
        c, s = _scan_flat_dir("logs", log_dir, cutoff, protected)
        candidates.extend(c)
        skipped += s

    if not apply:
        return PruneResult(
            applied=False,
            candidates=tuple(candidates),
            skipped_protected=skipped,
            freed_bytes=0,
        )

    freed = 0
    try:
        for item in candidates:
            freed += _delete_candidate(item)
    except OSError as exc:
        raise MaintenancePruneError(
            f"Failed to prune runtime artifacts: {exc}"
        ) from exc
    return PruneResult(
        applied=True,
        candidates=tuple(candidates),
        skipped_protected=skipped,
        freed_bytes=freed,
    )


class _PruneOptions(TypedDict, total=False):
    tmp_dir: Path | None
    target: PruneTarget
    keep_days: int
    keep_latest: int
    apply: bool
    now: float | None


def prune_runtime_artifacts(
    *,
    repo_root: Path,
    run_state_path: Path,
    report_dir: Path,
    log_dir: Path,
    **options: Unpack[_PruneOptions],
) -> PruneResult:
    """Preview or prune old dispatch reports, .orchestune/tmp/, and logs."""
    tmp_dir = options.get("tmp_dir")
    target: PruneTarget = options.get("target", "all")
    keep_days = options.get("keep_days", 14)
    keep_latest = options.get("keep_latest", 5)
    apply = options.get("apply", False)
    now = options.get("now")

    if isinstance(keep_days, bool) or keep_days < 0:
        raise ValueError("keep_days must be >= 0")
    if isinstance(keep_latest, bool) or keep_latest < 1:
        raise ValueError("keep_latest must be >= 1")
    if target not in _VALID_TARGETS:
        raise ValueError(f"invalid prune target: {target}")

    now_epoch = time.time() if now is None else float(now)
    cutoff = now_epoch - keep_days * 86400
    resolved_tmp_dir = (
        tmp_dir if tmp_dir is not None else repo_root / ".orchestune" / "tmp"
    )
    dispatch_lock_path = run_state_path.with_suffix(".dispatch-loop.lock")
    state_lock_path = run_state_path.with_suffix(".lock")

    try:
        with FileLock(dispatch_lock_path, timeout=0.0):
            with FileLock(state_lock_path, timeout=0.0):
                return _prune_locked(
                    run_state_path=run_state_path,
                    report_dir=report_dir,
                    log_dir=log_dir,
                    resolved_tmp_dir=resolved_tmp_dir,
                    target=target,
                    cutoff=cutoff,
                    keep_latest=keep_latest,
                    apply=apply,
                )
    except FileLockContentionError as exc:
        raise MaintenanceLockError(str(exc)) from exc
