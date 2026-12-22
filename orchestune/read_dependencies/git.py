"""Read Git snapshots and report resource changes for stale-read checks.

All commands use the shared Git adapter. Git output is NUL-delimited so spaces
and other allowed path characters remain distinct; undecodable or incomplete
output is reported as unknown instead of being treated as no change.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from orchestune.infra.git_cli import run_git, run_git_raw
from orchestune.read_dependencies.contracts import (
    ChangedResource,
    ChangeKind,
    ObservationAvailability,
    ReadObservationV1,
    ReadSource,
    ResourcePresence,
    UnknownReason,
    normalize_read_path,
)
from orchestune.read_dependencies.cross_epic_contracts import WriteEntry, WriteSet

_SHA = re.compile(r"^[0-9a-fA-F]{40}$")
_REPLACEMENT_CHARACTER = "\ufffd"

WRITE_SET_RECOVERY_PROCEDURES: dict[UnknownReason, str] = {
    UnknownReason.SHALLOW_HISTORY: (
        "Fetch complete commit history before retrying: "
        "`git fetch --unshallow` or `git fetch origin <base-sha> <head-sha>`."
    ),
    UnknownReason.OBJECT_MISSING: (
        "Fetch missing commit/tree objects before retrying: "
        "`git fetch origin <base-sha> <head-sha>`."
    ),
    UnknownReason.FETCH_FAILED: (
        "Verify repository access and Git availability, then rerun fetch and diff."
    ),
    UnknownReason.EVIDENCE_MISMATCH: (
        "Discard the incomplete/malformed diff output and re-collect from committed SHAs."
    ),
}


class WriteDiffKind(StrEnum):
    """Independent diff purpose stored and restored separately (EPIC #2542 C2)."""

    IMPLEMENTATION = "implementation"
    PARENT_INTEGRATION = "parent_integration"
    INTEGRATION_FIX = "integration_fix"
    MAIN_PROMOTION = "main_promotion"


class WriteCollectionStatus(StrEnum):
    """Whether a full-tree write set was collected completely."""

    COMPLETE = "complete"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True, kw_only=True)
class CollectedWriteEntry:
    """One NUL-delimited raw Git diff entry without path loss or filtering."""

    old_path: str | None
    new_path: str | None
    status: str
    change_kind: str
    old_mode: str | None
    new_mode: str | None
    old_oid: str | None
    new_oid: str | None


@dataclass(frozen=True, slots=True, kw_only=True)
class WriteCollectionResult:
    """Result of full-tree diff collection distinguishing empty W from unknown."""

    base_sha: str | None
    head_sha: str | None
    diff_kind: WriteDiffKind
    status: WriteCollectionStatus
    entries: tuple[CollectedWriteEntry, ...] | None
    failure_reason: UnknownReason | None = None
    detail: str | None = None
    recovery_hint: str | None = None

    def __post_init__(self) -> None:
        if self.status is WriteCollectionStatus.COMPLETE:
            if self.entries is None:
                raise ValueError("complete write collection must include entries")
            if self.failure_reason is not None:
                raise ValueError("complete write collection cannot have failure_reason")
        else:
            if self.entries is not None:
                raise ValueError("unknown write collection must keep entries=None")
            if self.failure_reason is None:
                raise ValueError("unknown write collection requires failure_reason")

    @property
    def is_complete(self) -> bool:
        return (
            self.status is WriteCollectionStatus.COMPLETE and self.entries is not None
        )

    @property
    def is_confirmed_empty(self) -> bool:
        return self.status is WriteCollectionStatus.COMPLETE and self.entries == ()

    def to_write_set(self) -> WriteSet:
        """Convert to C1 ``WriteSet`` without silently dropping or collapsing paths."""
        if self.status is not WriteCollectionStatus.COMPLETE or self.entries is None:
            return WriteSet(entries=None)
        converted: list[WriteEntry] = []
        for entry in self.entries:
            item = WriteEntry(
                old_path=entry.old_path,
                new_path=entry.new_path,
                change_kind=entry.change_kind,
                old_oid=entry.old_oid,
                new_oid=entry.new_oid,
                old_mode=entry.old_mode,
                new_mode=entry.new_mode,
            )
            if item.old_path != entry.old_path or item.new_path != entry.new_path:
                raise ValueError(
                    "lossy path normalization during write-set conversion: "
                    f"({entry.old_path!r}, {entry.new_path!r}) -> "
                    f"({item.old_path!r}, {item.new_path!r})"
                )
            converted.append(item)
        result = WriteSet(entries=tuple(converted))
        if result.entries is None or len(result.entries) != len(self.entries):
            raise ValueError(
                "lossy path collision during write-set conversion: "
                "entry count changed after normalization"
            )
        return result


def lookup_resource(
    snapshot_sha: str,
    path: str,
    *,
    cwd: str | Path,
) -> ReadObservationV1:
    """Look up one concrete file at ``snapshot_sha``.

    A missing path is known absent only after its commit tree was read
    successfully. Directories, ambiguous output, missing Git objects, and
    command failures are unknown; malformed path syntax is rejected.
    """
    normalized_path = normalize_read_path(path)
    sha = _normalize_sha(snapshot_sha)
    if sha is None or _REPLACEMENT_CHARACTER in normalized_path:
        return _unknown_observation(normalized_path)

    if not _commit_exists(sha, cwd):
        return _unknown_observation(normalized_path)
    records = _lookup_tree_records(sha, normalized_path, cwd)
    if records is None:
        return _unknown_observation(normalized_path)
    if not records:
        return ReadObservationV1(
            path=normalized_path,
            snapshot_commit=sha,
            presence=ResourcePresence.ABSENT,
            blob_oid=None,
            file_mode=None,
            source=ReadSource.ADAPTER_OBSERVED,
        )
    if len(records) != 1:
        return _unknown_observation(normalized_path)

    mode, object_type, oid, observed_path = records[0]
    if (
        observed_path != normalized_path
        or _REPLACEMENT_CHARACTER in observed_path
        or object_type not in {"blob", "commit"}
    ):
        return _unknown_observation(normalized_path)
    return ReadObservationV1(
        path=normalized_path,
        snapshot_commit=sha,
        presence=ResourcePresence.PRESENT,
        blob_oid=oid,
        file_mode=mode,
        source=ReadSource.ADAPTER_OBSERVED,
    )


def observe_changed_resources(
    old_sha: str,
    new_sha: str,
    paths: Iterable[str],
    *,
    cwd: str | Path,
) -> tuple[ChangedResource, ...]:
    """Return Git changes between two recorded snapshots for concrete paths.

    ``paths`` is a file allowlist, not a glob or directory walk. A failed,
    incomplete, or ambiguous comparison returns an unknown resource for every
    requested path so callers cannot mistake missing evidence for a clean diff.
    """
    old = _normalize_sha(old_sha)
    new = _normalize_sha(new_sha)
    normalized_paths = _normalize_paths(paths)
    if not normalized_paths:
        return ()
    if old is None or new is None:
        return _unknown_changes(
            normalized_paths, old, new, UnknownReason.OBJECT_MISSING
        )
    if any(_REPLACEMENT_CHARACTER in path for path in normalized_paths):
        return _unknown_changes(
            normalized_paths, old, new, UnknownReason.EVIDENCE_MISMATCH
        )

    shallow = _is_shallow(cwd)
    if shallow is None:
        return _unknown_changes(normalized_paths, old, new, UnknownReason.FETCH_FAILED)
    diff_output = _run_diff(old, new, normalized_paths, cwd)
    if diff_output is None:
        reason = (
            UnknownReason.SHALLOW_HISTORY if shallow else _missing_object_reason(cwd)
        )
        return _unknown_changes(
            normalized_paths,
            old,
            new,
            reason,
        )
    evidence_commits = tuple(sorted({old, new}))
    parsed = _parse_raw_diff(diff_output, evidence_commits)
    if parsed is None:
        return _unknown_changes(
            normalized_paths, old, new, UnknownReason.EVIDENCE_MISMATCH
        )
    selected = set(normalized_paths)
    changes = tuple(
        change
        for change in parsed
        if change.path in selected or change.old_path in selected
    )
    return tuple(
        sorted(changes, key=lambda change: (change.path, change.old_path or ""))
    )


def collect_write_set(
    base_sha: str,
    head_sha: str,
    *,
    diff_kind: WriteDiffKind,
    cwd: str | Path,
) -> WriteCollectionResult:
    """Collect the complete committed-tree diff between ``base_sha`` and ``head_sha``.

    Unlike ``observe_changed_resources``, no path allowlist, declaration, line
    threshold, hotspot rule, or reader set filters the output. Commit/tree
    verification and Git config isolation are always enforced (no bypass flags).
    """
    base = _normalize_sha(base_sha)
    head = _normalize_sha(head_sha)
    if base is None or head is None:
        return _unknown_write_set(
            base,
            head,
            diff_kind,
            UnknownReason.OBJECT_MISSING,
            "base_sha and head_sha must be 40-hex commit SHAs",
        )
    shallow = _is_shallow(cwd)
    if shallow is None:
        return _unknown_write_set(
            base,
            head,
            diff_kind,
            UnknownReason.FETCH_FAILED,
            "failed to query repository shallow state",
        )
    missing_reason = _verify_commit_and_tree(base, head, cwd, shallow=shallow)
    if missing_reason is not None:
        reason, detail = missing_reason
        return _unknown_write_set(base, head, diff_kind, reason, detail)
    return _collect_verified_write_set(base, head, diff_kind, cwd, shallow=shallow)


def _collect_verified_write_set(
    base: str,
    head: str,
    diff_kind: WriteDiffKind,
    cwd: str | Path,
    *,
    shallow: bool,
) -> WriteCollectionResult:
    raw_output = _run_full_write_diff(base, head, cwd)
    if raw_output is None:
        reason = (
            UnknownReason.SHALLOW_HISTORY if shallow else UnknownReason.FETCH_FAILED
        )
        return _unknown_write_set(
            base,
            head,
            diff_kind,
            reason,
            "git diff failed while collecting complete write set",
        )
    parsed = _parse_raw_write_diff(raw_output)
    if parsed is None:
        return _unknown_write_set(
            base,
            head,
            diff_kind,
            UnknownReason.EVIDENCE_MISMATCH,
            "git diff produced malformed, undecodable, or truncated raw output",
        )
    ordered = tuple(
        sorted(
            parsed,
            key=lambda e: (
                e.old_path or "",
                e.new_path or "",
                e.status,
                e.old_oid or "",
                e.new_oid or "",
            ),
        )
    )
    return WriteCollectionResult(
        base_sha=base,
        head_sha=head,
        diff_kind=diff_kind,
        status=WriteCollectionStatus.COMPLETE,
        entries=ordered,
    )


def _normalize_sha(value: str) -> str | None:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        return None
    return value.lower()


def _normalize_paths(paths: Iterable[str]) -> tuple[str, ...]:
    return tuple(sorted({normalize_read_path(path) for path in paths}))


def _commit_exists(sha: str, cwd: str | Path) -> bool:
    try:
        result = run_git(
            ["rev-parse", "--verify", f"{sha}^{{commit}}"], cwd=cwd, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and result.stdout.strip().lower() == sha


def _tree_exists(sha: str, cwd: str | Path) -> bool:
    try:
        result = run_git(
            ["rev-parse", "--verify", f"{sha}^{{tree}}"], cwd=cwd, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and _SHA.fullmatch(result.stdout.strip()) is not None


def _verify_commit_and_tree(
    base: str,
    head: str,
    cwd: str | Path,
    *,
    shallow: bool,
) -> tuple[UnknownReason, str] | None:
    for label, sha in (("base_sha", base), ("head_sha", head)):
        if not _commit_exists(sha, cwd):
            reason = (
                UnknownReason.SHALLOW_HISTORY
                if shallow
                else UnknownReason.OBJECT_MISSING
            )
            return reason, f"{label} commit object is missing: {sha}"
        if not _tree_exists(sha, cwd):
            reason = (
                UnknownReason.SHALLOW_HISTORY
                if shallow
                else UnknownReason.OBJECT_MISSING
            )
            return reason, f"{label} tree object is missing: {sha}"
    return None


def _unknown_write_set(
    base_sha: str | None,
    head_sha: str | None,
    diff_kind: WriteDiffKind,
    reason: UnknownReason,
    detail: str,
) -> WriteCollectionResult:
    return WriteCollectionResult(
        base_sha=base_sha,
        head_sha=head_sha,
        diff_kind=diff_kind,
        status=WriteCollectionStatus.UNKNOWN,
        entries=None,
        failure_reason=reason,
        detail=detail,
        recovery_hint=WRITE_SET_RECOVERY_PROCEDURES.get(reason),
    )


def _lookup_tree_records(
    sha: str, path: str, cwd: str | Path
) -> list[tuple[str, str, str, str]] | None:
    try:
        result = run_git(
            ["ls-tree", "-z", "--full-tree", sha, "--", f":(literal){path}"],
            cwd=cwd,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode:
        return None
    return _parse_tree_records(result.stdout)


def _is_shallow(cwd: str | Path) -> bool | None:
    try:
        result = run_git(["rev-parse", "--is-shallow-repository"], cwd=cwd, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode:
        return None
    return result.stdout.strip().lower() == "true"


_FULL_WRITE_DIFF_CONFIG_ARGS = (
    "--no-pager",
    "-c",
    "diff.relative=false",
    "-c",
    "diff.ignoreSubmodules=none",
    "-c",
    "diff.external=",
    "-c",
    "diff.noprefix=false",
    "-c",
    "diff.mnemonicPrefix=false",
    "-c",
    f"diff.orderFile={os.devnull}",
    "-c",
    "diff.renames=true",
    "-c",
    "diff.submodule=short",
    "-c",
    "core.quotepath=false",
)


def _run_full_write_diff(
    old_sha: str,
    new_sha: str,
    cwd: str | Path,
) -> str | None:
    try:
        result = run_git_raw(
            [
                *_FULL_WRITE_DIFF_CONFIG_ARGS,
                "diff",
                "--no-relative",
                "--raw",
                "--no-abbrev",
                "--find-renames",
                "-z",
                "--no-ext-diff",
                "--no-textconv",
                "--ignore-submodules=none",
                old_sha,
                new_sha,
                "--",
            ],
            cwd=cwd,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def _run_diff(
    old_sha: str,
    new_sha: str,
    paths: tuple[str, ...],
    cwd: str | Path,
) -> str | None:
    try:
        result = run_git_raw(
            [
                "diff",
                "--no-relative",
                "--raw",
                "--no-abbrev",
                "--find-renames",
                "-z",
                "--no-ext-diff",
                "--no-textconv",
                "--ignore-submodules=none",
                old_sha,
                new_sha,
                "--",
                *(f":(literal){path}" for path in paths),
            ],
            cwd=cwd,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def _unknown_observation(path: str) -> ReadObservationV1:
    return ReadObservationV1(
        path=path,
        snapshot_commit=None,
        presence=ResourcePresence.UNKNOWN,
        blob_oid=None,
        file_mode=None,
        source=ReadSource.ADAPTER_OBSERVED,
    )


def _unknown_changes(
    paths: tuple[str, ...],
    old_sha: str | None,
    new_sha: str | None,
    reason: UnknownReason,
) -> tuple[ChangedResource, ...]:
    commits = tuple(sha for sha in (old_sha, new_sha) if sha is not None)
    return tuple(
        ChangedResource(
            path=path,
            old_path=None,
            kind=ChangeKind.MODIFY,
            old_blob_oid=None,
            new_blob_oid=None,
            old_file_mode=None,
            new_file_mode=None,
            evidence_commits=commits,
            availability=ObservationAvailability.UNKNOWN,
            unknown_reason=reason,
        )
        for path in paths
    )


def _parse_tree_records(output: str) -> list[tuple[str, str, str, str]] | None:
    if not output:
        return []
    if not output.endswith("\0"):
        return None
    records: list[tuple[str, str, str, str]] = []
    for record in output[:-1].split("\0"):
        if not record:
            return None
        try:
            metadata, path = record.split("\t", 1)
            mode, object_type, oid = metadata.split(" ")
        except ValueError:
            return None
        if not re.fullmatch(r"[0-7]{6}", mode) or not _SHA.fullmatch(oid):
            return None
        records.append((mode, object_type, oid.lower(), path))
    return records


def _parse_raw_diff(
    output: str, evidence_commits: tuple[str, ...]
) -> tuple[ChangedResource, ...] | None:
    if not output:
        return ()
    if not output.endswith("\0"):
        return None
    fields = output[:-1].split("\0")
    changes: list[ChangedResource] = []
    index = 0
    while index < len(fields):
        parsed = _parse_raw_record(fields, index, evidence_commits)
        if parsed is None:
            return None
        change, index = parsed
        changes.append(change)
    return tuple(changes)


def _parse_raw_record(
    fields: list[str], index: int, evidence_commits: tuple[str, ...]
) -> tuple[ChangedResource, int] | None:
    header = fields[index]
    if not header.startswith(":"):
        return None
    try:
        old_mode, new_mode, old_oid, new_oid, status = header[1:].split()
    except ValueError:
        return None
    index += 1
    if index >= len(fields) or _REPLACEMENT_CHARACTER in fields[index]:
        return None
    old_path: str | None = None
    new_path = fields[index]
    index += 1
    if status.startswith(("R", "C")):
        if index >= len(fields) or _REPLACEMENT_CHARACTER in fields[index]:
            return None
        old_path, new_path = new_path, fields[index]
        index += 1
    kind = _change_kind(status, old_oid, new_oid, old_mode, new_mode)
    if kind is None:
        return None
    try:
        change = ChangedResource(
            path=new_path,
            old_path=old_path if kind is ChangeKind.RENAME else None,
            kind=kind,
            old_blob_oid=None if old_oid == "0" * 40 else old_oid.lower(),
            new_blob_oid=None if new_oid == "0" * 40 else new_oid.lower(),
            old_file_mode=None if old_mode == "000000" else old_mode,
            new_file_mode=None if new_mode == "000000" else new_mode,
            evidence_commits=evidence_commits,
            availability=ObservationAvailability.RESOLVED,
        )
    except ValueError:
        return None
    return change, index


def _change_kind(
    status: str,
    old_oid: str,
    new_oid: str,
    old_mode: str,
    new_mode: str,
) -> ChangeKind | None:
    if status == "A":
        return ChangeKind.ADD
    if status == "D":
        return ChangeKind.DELETE
    if status.startswith("R"):
        return ChangeKind.RENAME
    if status != "M" and not status.startswith("T"):
        return None
    if old_oid == new_oid and old_mode != new_mode:
        return ChangeKind.MODE
    if old_oid != new_oid:
        return ChangeKind.MODIFY
    return None


def _missing_object_reason(cwd: str | Path) -> UnknownReason:
    shallow = _is_shallow(cwd)
    if shallow is None:
        return UnknownReason.FETCH_FAILED
    if shallow:
        return UnknownReason.SHALLOW_HISTORY
    return UnknownReason.OBJECT_MISSING


_MODE = re.compile(r"^[0-7]{6}$")


def _parse_raw_write_diff(output: str) -> tuple[CollectedWriteEntry, ...] | None:
    if not output:
        return ()
    if not output.endswith("\0"):
        return None
    fields = output[:-1].split("\0")
    entries: list[CollectedWriteEntry] = []
    index = 0
    while index < len(fields):
        parsed = _parse_raw_write_record(fields, index)
        if parsed is None:
            return None
        entry, index = parsed
        entries.append(entry)
    return tuple(entries)


def _parse_raw_write_record(
    fields: list[str], index: int
) -> tuple[CollectedWriteEntry, int] | None:
    header = fields[index]
    if not header.startswith(":"):
        return None
    try:
        old_mode, new_mode, old_oid, new_oid, status = header[1:].split()
    except ValueError:
        return None
    if (
        _MODE.fullmatch(old_mode) is None
        or _MODE.fullmatch(new_mode) is None
        or _SHA.fullmatch(old_oid) is None
        or _SHA.fullmatch(new_oid) is None
        or not status
    ):
        return None
    index += 1
    if index >= len(fields) or _REPLACEMENT_CHARACTER in fields[index]:
        return None
    first_path = fields[index]
    index += 1
    if not first_path:
        return None
    old_path, new_path, next_index = _resolve_write_paths(
        status, first_path, fields, index
    )
    if next_index is None:
        return None
    kind = _write_change_kind(status, old_oid, new_oid, old_mode, new_mode)
    if kind is None:
        return None
    return (
        CollectedWriteEntry(
            old_path=old_path,
            new_path=new_path,
            status=status,
            change_kind=kind,
            old_mode=None if old_mode == "000000" else old_mode,
            new_mode=None if new_mode == "000000" else new_mode,
            old_oid=None if old_oid == "0" * 40 else old_oid.lower(),
            new_oid=None if new_oid == "0" * 40 else new_oid.lower(),
        ),
        next_index,
    )


def _resolve_write_paths(
    status: str, first_path: str, fields: list[str], index: int
) -> tuple[str | None, str | None, int | None]:
    if status.startswith(("R", "C")):
        if index >= len(fields) or _REPLACEMENT_CHARACTER in fields[index]:
            return None, None, None
        second_path = fields[index]
        if not second_path:
            return None, None, None
        return first_path, second_path, index + 1
    if status == "A":
        return None, first_path, index
    if status == "D":
        return first_path, None, index
    return first_path, first_path, index


def _write_change_kind(
    status: str,
    old_oid: str,
    new_oid: str,
    old_mode: str,
    new_mode: str,
) -> str | None:
    if status == "A":
        return "add"
    if status == "D":
        return "delete"
    if status.startswith("R"):
        return "rename"
    if status.startswith("C"):
        return "copy"
    if status.startswith("T"):
        return "type_change"
    if status == "M":
        if old_oid == new_oid and old_mode != new_mode:
            return "mode"
        return "modify"
    return None
