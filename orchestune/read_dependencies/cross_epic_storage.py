"""Durable Git ref storage, CAS/atomic multi-ref publish, and completeness checks (C1)."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from orchestune.infra.git_cli import run_git
from orchestune.read_dependencies.cross_epic_codec import (
    check_idempotent_resend,
    cross_epic_index_to_dict,
    evidence_record_to_dict,
    history_entry_to_dict,
    parse_cross_epic_index,
    parse_evidence_record,
    parse_history_entry,
)
from orchestune.read_dependencies.cross_epic_contracts import (
    CompletenessCheckResult,
    CompletenessStatus,
    ConfirmedHistoryEntry,
    CrossEpicIndexV2,
    CrossEpicRecord,
    CrossEpicTarget,
    EvidenceRecordId,
    EvidenceRecordKind,
    ImplementationEvidenceV2,
    IncompleteReason,
    MergeRequestEvidenceV2,
    MergeResultEvidenceV2,
    ParentIntegrationEvidenceV2,
    ReaderRetentionRecord,
    RetentionStatus,
    ValidationEvidenceV2,
    ValidationRecordRef,
    WWPairScopeKey,
    WWResolutionEvidence,
    compute_expected_set_digest,
    evidence_record_ref,
    history_generation_ref,
    history_head_ref,
    index_ref,
    seal_cross_epic_record,
    seal_history_entry,
    seal_index,
)

_SHA = re.compile(r"^[0-9a-f]{40}$")
_ZERO_OID = "0" * 40


class CrossEpicStorageError(ValueError):
    """Fail-closed storage error for cross-EPIC evidence refs."""


@dataclass(frozen=True)
class AtomicRefUpdate:
    """One CAS ref update inside an atomic multi-ref transaction."""

    ref: str
    new_oid: str
    expected_oid: str | None


@dataclass(frozen=True)
class PreparedIndexWrite:
    """Prepared cross-EPIC index commit awaiting atomic CAS publication."""

    ref: str
    expected_oid: str | None
    new_commit_oid: str
    publication_generation: int
    index_digest: str


def _git(args: list[str], cwd: str | Path, *, input_text: str | None = None) -> str:
    try:
        return run_git(args, cwd=cwd, input_text=input_text).stdout
    except (OSError, subprocess.SubprocessError) as error:
        detail = ""
        if isinstance(error, subprocess.CalledProcessError) and error.stderr:
            detail = f": {error.stderr.strip()}"
        raise CrossEpicStorageError(
            f"Git operation failed: {args[0]}{detail}"
        ) from error


def _resolve_ref(ref: str, cwd: str | Path) -> str | None:
    res = run_git(["rev-parse", "--verify", ref], cwd=cwd, check=False)
    if res.returncode != 0:
        return None
    oid = res.stdout.strip()
    return oid if _SHA.fullmatch(oid) else None


def _require_commit(oid: str, cwd: str | Path) -> None:
    res = run_git(["rev-parse", "--verify", f"{oid}^{{commit}}"], cwd=cwd, check=False)
    if res.returncode != 0 or res.stdout.strip() != oid:
        raise CrossEpicStorageError(f"required commit object is missing: {oid}")


def _write_json_commit(
    filename: str,
    payload: dict[str, Any],
    parents: Sequence[str],
    message: str,
    cwd: str | Path,
) -> str:
    scratch = Path(cwd).resolve() / ".orchestune" / "tmp"
    scratch.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="c1-ev-", dir=scratch) as directory:
        path = Path(directory)
        data_file = path / filename
        data_file.write_text(
            json.dumps(
                payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
            ),
            encoding="utf-8",
        )
        blob_oid = _git(
            ["hash-object", "-w", "--no-filters", str(data_file)], cwd
        ).strip()
        tree_bytes = (
            b"100644 " + filename.encode("ascii") + b"\0" + bytes.fromhex(blob_oid)
        )
        tree_file = path / "tree"
        tree_file.write_bytes(tree_bytes)
        tree_oid = _git(
            ["hash-object", "-w", "-t", "tree", "--no-filters", str(tree_file)], cwd
        ).strip()
        msg_file = path / "msg"
        msg_file.write_text(message, encoding="utf-8")
        args = ["commit-tree", tree_oid, "-F", str(msg_file)]
        for parent in sorted(set(parents)):
            _require_commit(parent, cwd)
            args.extend(("-p", parent))
        oid = _git(args, cwd).strip()
        if not _SHA.fullmatch(oid):
            raise CrossEpicStorageError("invalid commit OID produced")
        return oid


def _read_json_blob(commit_oid: str, filename: str, cwd: str | Path) -> object:
    try:
        return json.loads(_git(["cat-file", "blob", f"{commit_oid}:{filename}"], cwd))
    except json.JSONDecodeError as error:
        raise CrossEpicStorageError(f"corrupt JSON blob: {filename}") from error


def _referenced_commits(record: CrossEpicRecord) -> set[str]:
    if isinstance(record, ImplementationEvidenceV2):
        return {
            record.parent_target_sha,
            record.input_base_sha,
            record.head_sha,
            *record.snapshot_commits,
        }
    if isinstance(record, ParentIntegrationEvidenceV2):
        commits = {record.pre_integration_parent_sha, record.candidate_head_sha}
        if record.integration_fix_sha:
            commits.add(record.integration_fix_sha)
        return commits
    if isinstance(record, ValidationEvidenceV2):
        commits = {record.base_sha, record.candidate_head_sha}
        if record.ww_resolution is not None:
            ww = record.ww_resolution
            commits.update(
                (
                    ww.predecessor_head_sha,
                    ww.successor_head_sha,
                    ww.comparison_main_sha,
                    ww.combined_candidate_sha,
                    ww.rebased_on_sha,
                )
            )
        return commits
    if isinstance(record, MergeRequestEvidenceV2):
        return {record.candidate_head_sha}
    if isinstance(record, MergeResultEvidenceV2):
        return {record.candidate_head_sha, record.merged_sha}
    return set()


def publish_atomic_ref_updates(
    updates: Sequence[AtomicRefUpdate], *, cwd: str | Path
) -> None:
    """Apply multiple CAS ref updates in a single atomic Git transaction."""
    if not updates:
        return
    commands = ["start\0"]
    for upd in updates:
        old = _ZERO_OID if upd.expected_oid is None else upd.expected_oid
        if not _SHA.fullmatch(upd.new_oid) or not _SHA.fullmatch(old):
            raise CrossEpicStorageError("invalid OID in atomic ref update")
        commands.append(f"update {upd.ref}\0{upd.new_oid}\0{old}\0")
    commands.extend(("prepare\0", "commit\0"))
    _git(["update-ref", "--stdin", "-z"], cwd, input_text="".join(commands))


def write_immutable_evidence_ref(record: CrossEpicRecord, *, cwd: str | Path) -> str:
    """Persist an immutable stage record with commit-parent reachability & CAS."""
    sealed = seal_cross_epic_record(record)
    ref = evidence_record_ref(sealed.record_id)
    existing_oid = _resolve_ref(ref, cwd)
    if existing_oid is not None:
        existing = read_evidence_record(sealed.record_id, cwd=cwd)
        try:
            check_idempotent_resend(existing, sealed)
        except ValueError as error:
            raise CrossEpicStorageError(str(error)) from error
        return existing_oid
    parents = sorted(_referenced_commits(sealed))
    payload = evidence_record_to_dict(sealed)
    commit_oid = _write_json_commit(
        "record.json",
        payload,
        parents,
        f"orchestune evidence {sealed.record_id.kind.value} gen-{sealed.record_id.generation}\n",
        cwd,
    )
    publish_atomic_ref_updates(
        [AtomicRefUpdate(ref=ref, new_oid=commit_oid, expected_oid=None)], cwd=cwd
    )
    return commit_oid


def read_evidence_record(
    record_id: EvidenceRecordId, *, cwd: str | Path
) -> CrossEpicRecord:
    """Read and verify one immutable stage record by identity."""
    ref = evidence_record_ref(record_id)
    oid = _resolve_ref(ref, cwd)
    if oid is None:
        raise CrossEpicStorageError(f"evidence ref missing: {ref}")
    _require_commit(oid, cwd)
    try:
        record = parse_evidence_record(_read_json_blob(oid, "record.json", cwd))
    except (TypeError, ValueError) as error:
        raise CrossEpicStorageError(f"invalid evidence record: {error}") from error
    if record.record_id != record_id:
        raise CrossEpicStorageError("evidence record identity mismatch")
    for commit in sorted(_referenced_commits(record)):
        _require_commit(commit, cwd)
    return record


def append_confirmed_history(
    entry: ConfirmedHistoryEntry,
    *,
    expected_head_oid: str | None,
    cwd: str | Path,
) -> str:
    """Append a confirmed history generation and CAS-advance head."""
    sealed = seal_history_entry(entry)
    gen_ref = history_generation_ref(sealed.target, sealed.publication_generation)
    head_ref = history_head_ref(sealed.target)
    current_head_oid = _resolve_ref(head_ref, cwd)
    if current_head_oid != expected_head_oid:
        raise CrossEpicStorageError("history head OID mismatch (CAS conflict)")
    parents: list[str] = []
    if current_head_oid is not None:
        prev_entries = read_confirmed_history(sealed.target, cwd=cwd)
        prev = prev_entries[-1]
        if sealed.publication_generation <= prev.publication_generation:
            raise CrossEpicStorageError(
                "history publication generation rewind rejected"
            )
        if sealed.previous_history_digest != prev.digest:
            raise CrossEpicStorageError("history chain digest mismatch")
        parents.append(current_head_oid)
    if sealed.parent_sha is not None:
        parents.append(sealed.parent_sha)
    parents.append(sealed.main_sha)
    commit_oid = _write_json_commit(
        "history.json",
        history_entry_to_dict(sealed),
        parents,
        f"orchestune history gen-{sealed.publication_generation}\n",
        cwd,
    )
    publish_atomic_ref_updates(
        [
            AtomicRefUpdate(ref=gen_ref, new_oid=commit_oid, expected_oid=None),
            AtomicRefUpdate(
                ref=head_ref, new_oid=commit_oid, expected_oid=expected_head_oid
            ),
        ],
        cwd=cwd,
    )
    return commit_oid


def read_confirmed_history(
    target: CrossEpicTarget, *, cwd: str | Path
) -> tuple[ConfirmedHistoryEntry, ...]:
    """Read the full append-only confirmed history chain for ``target``."""
    head_oid = _resolve_ref(history_head_ref(target), cwd)
    if head_oid is None:
        return ()
    entries: list[ConfirmedHistoryEntry] = []
    current: str | None = head_oid
    seen: set[str] = set()
    while current is not None and current not in seen:
        seen.add(current)
        entry = parse_history_entry(_read_json_blob(current, "history.json", cwd))
        if entry.target != target:
            raise CrossEpicStorageError("history target mismatch")
        entries.append(entry)
        if entry.previous_history_digest is None:
            break
        prev_oid = _find_prev_history_commit(
            current, entry.previous_history_digest, cwd
        )
        if prev_oid is None:
            raise CrossEpicStorageError("missing previous confirmed history commit")
        current = prev_oid
    entries.reverse()
    return tuple(entries)


def _find_prev_history_commit(
    commit_oid: str, expected_digest: str, cwd: str | Path
) -> str | None:
    parents_out = _git(["rev-list", "--parents", "-n", "1", commit_oid], cwd).strip()
    parts = parents_out.split()
    for parent in parts[1:]:
        check = run_git(
            ["cat-file", "-e", f"{parent}:history.json"], cwd=cwd, check=False
        )
        if check.returncode != 0:
            continue
        candidate = parse_history_entry(_read_json_blob(parent, "history.json", cwd))
        if candidate.digest == expected_digest:
            return parent
    return None


def prepare_index_write(
    index: CrossEpicIndexV2, *, expected_oid: str | None, cwd: str | Path
) -> PreparedIndexWrite:
    """Write a candidate cross-EPIC index commit without updating the ref."""
    sealed = seal_index(index)
    assert sealed.digest is not None
    commit_oid = _write_json_commit(
        "index.json",
        cross_epic_index_to_dict(sealed),
        [sealed.main_sha, *(sha for _p, sha in sealed.parent_shas)],
        f"orchestune index gen-{sealed.publication_generation}\n",
        cwd,
    )
    return PreparedIndexWrite(
        ref=index_ref(sealed.target),
        expected_oid=expected_oid,
        new_commit_oid=commit_oid,
        publication_generation=sealed.publication_generation,
        index_digest=sealed.digest,
    )


def _incomplete(
    reasons: Iterable[IncompleteReason],
    detail: str,
    *,
    generation: int | None = None,
    expected_digest: str | None = None,
) -> CompletenessCheckResult:
    uniq = tuple(dict.fromkeys(reasons))
    return CompletenessCheckResult(
        status=CompletenessStatus.EVIDENCE_INCOMPLETE,
        reasons=uniq,
        detail=detail,
        publication_generation=generation,
        expected_set_digest=expected_digest,
        verified_records=(),
        allow_downstream_comparison=False,
        blocks_subsequent_merge=True,
    )


def _verify_index_entries(
    idx: CrossEpicIndexV2,
    expected_keys: set[str],
    target: CrossEpicTarget,
    cwd: str | Path,
) -> tuple[list[IncompleteReason], list[CrossEpicRecord]]:
    reasons: list[IncompleteReason] = []
    verified: list[CrossEpicRecord] = []
    seen_keys: set[str] = set()
    if expected_keys and not idx.entries:
        reasons.append(IncompleteReason.INDEX_EMPTY_UNEXPECTED)
        return reasons, verified
    for entry in idx.entries:
        key = entry.record_id.key
        if key in seen_keys:
            reasons.append(IncompleteReason.DUPLICATE_RECORD)
            continue
        seen_keys.add(key)
        if entry.record_id.target != target or entry.ref_name != evidence_record_ref(
            entry.record_id
        ):
            reasons.append(IncompleteReason.IDENTITY_MISMATCH)
            continue
        try:
            rec = read_evidence_record(entry.record_id, cwd=cwd)
        except CrossEpicStorageError:
            reasons.append(IncompleteReason.MISSING_OBJECT)
            continue
        if rec.digest != entry.record_digest:
            reasons.append(IncompleteReason.DIGEST_MISMATCH)
            continue
        verified.append(rec)
    if seen_keys != expected_keys:
        reasons.append(IncompleteReason.MISSING_RECORD)
    return reasons, verified


def _same_operation_identity(
    request_id: EvidenceRecordId, result_id: EvidenceRecordId
) -> bool:
    return (
        request_id.target == result_id.target
        and request_id.parent_issue_number == result_id.parent_issue_number
        and request_id.issue_number == result_id.issue_number
        and request_id.subtask_id == result_id.subtask_id
        and request_id.claim_id == result_id.claim_id
        and request_id.attempt_id == result_id.attempt_id
        and request_id.generation == result_id.generation
    )


def _result_matches_request(
    request: MergeRequestEvidenceV2, result: MergeResultEvidenceV2
) -> bool:
    return (
        request.operation_id == result.operation_id
        and _same_operation_identity(request.record_id, result.record_id)
        and request.candidate_head_sha == result.candidate_head_sha
        and request.digest is not None
        and request.digest in result.prior_digests
        and result.reconciliation_status == "matched"
    )


def _is_ancestor(ancestor: str, descendant: str, cwd: str | Path) -> bool:
    return (
        run_git(
            ["merge-base", "--is-ancestor", ancestor, descendant],
            cwd=cwd,
            check=False,
        ).returncode
        == 0
    )


def _check_merge_reconciliation(
    verified: Sequence[CrossEpicRecord],
    expected_main_sha: str,
    cwd: str | Path,
) -> list[IncompleteReason]:
    reasons: list[IncompleteReason] = []
    requests = [r for r in verified if isinstance(r, MergeRequestEvidenceV2)]
    results = [r for r in verified if isinstance(r, MergeResultEvidenceV2)]
    for req in requests:
        if not any(_result_matches_request(req, res) for res in results):
            reasons.append(IncompleteReason.UNRESOLVED_MERGE_REQUEST)
            break
    for res in results:
        if not _is_ancestor(
            res.candidate_head_sha, res.merged_sha, cwd
        ) or not _is_ancestor(res.merged_sha, expected_main_sha, cwd):
            reasons.append(IncompleteReason.MAIN_HISTORY_MISMATCH)
    return reasons


def _max_stored_history_generation(target: CrossEpicTarget, cwd: str | Path) -> int:
    dir_prefix = f"refs/orchestune/history/{target.target_id}/"
    gen_prefix = f"{dir_prefix}gen-"
    out = _git(["for-each-ref", "--format=%(refname)", dir_prefix], cwd)
    max_gen = 0
    for line in out.splitlines():
        name = line.strip()
        if not name.startswith(gen_prefix):
            continue
        suffix = name.removeprefix(gen_prefix)
        if suffix.isdigit():
            max_gen = max(max_gen, int(suffix))
    return max_gen


def _history_parent_shas(history: Sequence[ConfirmedHistoryEntry]) -> dict[int, str]:
    parents: dict[int, str] = {}
    for entry in history:
        if entry.parent_issue_number is not None and entry.parent_sha is not None:
            parents[entry.parent_issue_number] = entry.parent_sha
    return parents


def _load_history_chain(
    target: CrossEpicTarget,
    known_min_generation: int | None,
    cwd: str | Path,
) -> tuple[ConfirmedHistoryEntry, ...] | CompletenessCheckResult:
    try:
        history = read_confirmed_history(target, cwd=cwd)
    except (CrossEpicStorageError, TypeError, ValueError) as error:
        return _incomplete([IncompleteReason.MISSING_HISTORY], str(error))
    if not history:
        return _incomplete(
            [IncompleteReason.MISSING_HISTORY], "confirmed history absent"
        )
    for prev, curr in zip(history, history[1:], strict=False):
        if (
            curr.publication_generation <= prev.publication_generation
            or curr.sequence <= prev.sequence
        ):
            return _incomplete(
                [IncompleteReason.HISTORY_REWIND],
                "confirmed history generation or sequence is not strictly increasing",
                generation=curr.publication_generation,
                expected_digest=curr.expected_set_digest,
            )
    latest = history[-1]
    min_gen = max(
        known_min_generation or 0, _max_stored_history_generation(target, cwd)
    )
    if latest.publication_generation < min_gen:
        return _incomplete(
            [IncompleteReason.HISTORY_REWIND],
            "confirmed history rewound below known generation",
            generation=latest.publication_generation,
            expected_digest=latest.expected_set_digest,
        )
    if (
        compute_expected_set_digest(latest.expected_record_keys)
        != latest.expected_set_digest
    ):
        return _incomplete(
            [IncompleteReason.DIGEST_MISMATCH],
            "expected set digest mismatch in confirmed history",
            generation=latest.publication_generation,
            expected_digest=latest.expected_set_digest,
        )
    return history


def _check_history_record_digests(
    history: Sequence[ConfirmedHistoryEntry],
    verified: Sequence[CrossEpicRecord],
) -> list[IncompleteReason]:
    verified_digests = {rec.digest for rec in verified if rec.digest is not None}
    latest_keys = set(history[-1].expected_record_keys)
    expected_digests = {
        entry.record_digest
        for entry in history
        if entry.record_digest is not None
        and entry.expected_record_keys
        and set(entry.expected_record_keys).issubset(latest_keys)
    }
    if not expected_digests.issubset(verified_digests):
        return [IncompleteReason.DIGEST_MISMATCH]
    return []


def _check_index_header(
    idx: CrossEpicIndexV2,
    latest: ConfirmedHistoryEntry,
    history_parents: dict[int, str],
    effective_main_sha: str,
    expected_parent_shas: dict[int, str] | None,
) -> list[IncompleteReason]:
    reasons: list[IncompleteReason] = []
    if idx.target != latest.target:
        reasons.append(IncompleteReason.IDENTITY_MISMATCH)
    if (
        idx.publication_generation != latest.publication_generation
        or idx.history_digest != latest.digest
    ):
        reasons.append(IncompleteReason.INDEX_STALE_GENERATION)
    if idx.expected_set_digest != latest.expected_set_digest:
        reasons.append(IncompleteReason.DIGEST_MISMATCH)
    if idx.main_sha != latest.main_sha or idx.main_sha != effective_main_sha:
        reasons.append(IncompleteReason.MAIN_HISTORY_MISMATCH)
    idx_parents = dict(idx.parent_shas)
    if any(idx_parents.get(p) != sha for p, sha in history_parents.items()):
        reasons.append(IncompleteReason.IDENTITY_MISMATCH)
    if expected_parent_shas is not None and any(
        idx_parents.get(p) != sha for p, sha in expected_parent_shas.items()
    ):
        reasons.append(IncompleteReason.IDENTITY_MISMATCH)
    return reasons


def _load_index(
    target: CrossEpicTarget,
    latest: ConfirmedHistoryEntry,
    cwd: str | Path,
) -> CrossEpicIndexV2 | CompletenessCheckResult:
    idx_oid = _resolve_ref(index_ref(target), cwd)
    if idx_oid is None:
        return _incomplete(
            [IncompleteReason.MISSING_INDEX],
            "cross-EPIC index ref is absent",
            generation=latest.publication_generation,
            expected_digest=latest.expected_set_digest,
        )
    try:
        return parse_cross_epic_index(_read_json_blob(idx_oid, "index.json", cwd))
    except (CrossEpicStorageError, TypeError, ValueError) as error:
        return _incomplete([IncompleteReason.DIGEST_MISMATCH], str(error))


def verify_evidence_completeness(
    target: CrossEpicTarget,
    *,
    cwd: str | Path,
    expected_main_sha: str | None = None,
    known_min_generation: int | None = None,
    expected_parent_shas: dict[int, str] | None = None,
) -> CompletenessCheckResult:
    """Execute the 7-step fail-closed completeness verification procedure."""
    history = _load_history_chain(target, known_min_generation, cwd)
    if isinstance(history, CompletenessCheckResult):
        return history
    latest = history[-1]
    idx = _load_index(target, latest, cwd)
    if isinstance(idx, CompletenessCheckResult):
        return idx
    effective_main_sha = expected_main_sha or (
        _resolve_ref(target.target_ref, cwd) or latest.main_sha
    )
    reasons = _check_index_header(
        idx,
        latest,
        _history_parent_shas(history),
        effective_main_sha,
        expected_parent_shas,
    )
    entry_reasons, verified = _verify_index_entries(
        idx, set(latest.expected_record_keys), target, cwd
    )
    reasons.extend(entry_reasons)
    reasons.extend(_check_history_record_digests(history, verified))
    reasons.extend(_check_merge_reconciliation(verified, effective_main_sha, cwd))
    if reasons:
        return _incomplete(
            reasons,
            "completeness verification failed",
            generation=latest.publication_generation,
            expected_digest=latest.expected_set_digest,
        )
    return CompletenessCheckResult(
        status=CompletenessStatus.COMPLETE,
        reasons=(),
        detail="all completeness checks passed",
        publication_generation=latest.publication_generation,
        expected_set_digest=latest.expected_set_digest,
        verified_records=tuple(verified),
        allow_downstream_comparison=True,
        blocks_subsequent_merge=False,
    )


def _resolve_merge_commit(
    candidate_head_sha: str, target_main_sha: str, cwd: str | Path
) -> str:
    first_parent = _git(
        ["rev-list", "--first-parent", target_main_sha], cwd
    ).splitlines()
    if candidate_head_sha in first_parent:
        return candidate_head_sha
    merge_commits = _git(
        [
            "rev-list",
            "--ancestry-path",
            "--first-parent",
            "--reverse",
            f"{candidate_head_sha}..{target_main_sha}",
        ],
        cwd,
    ).splitlines()
    if merge_commits:
        return merge_commits[0].strip()
    return target_main_sha


def reconcile_merge_from_main_history(
    request: MergeRequestEvidenceV2,
    *,
    target_main_sha: str,
    cwd: str | Path,
) -> MergeResultEvidenceV2 | None:
    """Reconcile a split merge operation from actual main Git history."""
    _require_commit(target_main_sha, cwd)
    if not _is_ancestor(request.candidate_head_sha, target_main_sha, cwd):
        return None
    assert request.digest is not None
    result_id = EvidenceRecordId(
        target=request.record_id.target,
        parent_issue_number=request.record_id.parent_issue_number,
        issue_number=request.record_id.issue_number,
        subtask_id=request.record_id.subtask_id,
        claim_id=request.record_id.claim_id,
        attempt_id=request.record_id.attempt_id,
        kind=EvidenceRecordKind.MERGE_RESULT,
        generation=request.record_id.generation,
    )
    existing_oid = _resolve_ref(evidence_record_ref(result_id), cwd)
    if existing_oid is not None:
        existing = read_evidence_record(result_id, cwd=cwd)
        if (
            isinstance(existing, MergeResultEvidenceV2)
            and _result_matches_request(request, existing)
            and _is_ancestor(existing.merged_sha, target_main_sha, cwd)
        ):
            return existing
        raise CrossEpicStorageError(
            "existing merge result conflicts with merge request reconciliation"
        )
    merged_sha = _resolve_merge_commit(request.candidate_head_sha, target_main_sha, cwd)
    return seal_cross_epic_record(
        MergeResultEvidenceV2(
            record_id=result_id,
            operation_id=request.operation_id,
            candidate_head_sha=request.candidate_head_sha,
            merged_sha=merged_sha,
            reconciliation_status="matched",
            retained_reader_digests=request.prior_digests,
            prior_digests=(request.digest,),
        )
    )


def is_evidence_protected(
    record: CrossEpicRecord,
    *,
    retention: ReaderRetentionRecord | None,
    has_pending_merge: bool,
    has_unresolved_related_parent: bool,
) -> bool:
    """Enforce §4.4 retention protection: protect unless explicitly excluded."""
    if has_pending_merge or has_unresolved_related_parent:
        return True
    if retention is None:
        return True
    if (
        record.digest is None
        or retention.reader_record_id != record.record_id
        or retention.reader_digest != record.digest
    ):
        return True
    if retention.status is RetentionStatus.RETAINED or retention.protected:
        return True
    return bool(retention.unresolved_related_parents)


def _check_ww_ref(
    name: str,
    ref: ValidationRecordRef | None,
    ww: WWResolutionEvidence,
    cwd: str | Path,
) -> bool:
    if ref is None:
        return False
    try:
        rec = read_evidence_record(ref.record_id, cwd=cwd)
    except CrossEpicStorageError:
        return False
    if not isinstance(rec, ValidationEvidenceV2) or rec.digest != ref.record_digest:
        return False
    if (
        rec.record_id.target != ww.target
        or rec.base_sha != ww.comparison_main_sha
        or rec.candidate_head_sha != ww.combined_candidate_sha
        or rec.evidence_set_digest != ww.expected_set_digest
    ):
        return False
    if (
        name == "predecessor_acceptance_ref"
        and rec.record_id.parent_issue_number != ww.predecessor_parent_issue_number
    ):
        return False
    if (
        name == "successor_acceptance_ref"
        and rec.record_id.parent_issue_number != ww.successor_parent_issue_number
    ):
        return False
    if name == "ci_ref":
        return rec.ci_result == "passed"
    if name == "review_ref":
        return rec.review_result == "passed"
    return rec.acceptance_result == "passed"


def verify_ww_resolutions_from_storage(
    records: Sequence[CrossEpicRecord],
    *,
    cwd: str | Path,
) -> tuple[WWResolutionEvidence, ...]:
    """Restore WW resolution entries and keep only non-conflicting verified refs.

    Entries whose referenced validation record is missing, mismatched in
    generation/candidate/target/digest, or failing have the invalid ref cleared
    so downstream policy fails closed. Conflicting entries sharing the same
    ordered ``pair_scope_key`` are all dropped so the group stays held.
    """
    by_scope: dict[WWPairScopeKey, list[WWResolutionEvidence]] = {}
    for record in records:
        if not isinstance(record, ValidationEvidenceV2) or record.ww_resolution is None:
            continue
        ww = record.ww_resolution
        checked = {
            name: ref if _check_ww_ref(name, ref, ww, cwd) else None
            for name, ref in ww.all_refs()
        }
        verified = WWResolutionEvidence(
            target=ww.target,
            predecessor_parent_issue_number=ww.predecessor_parent_issue_number,
            successor_parent_issue_number=ww.successor_parent_issue_number,
            predecessor_head_sha=ww.predecessor_head_sha,
            successor_head_sha=ww.successor_head_sha,
            comparison_main_sha=ww.comparison_main_sha,
            publication_generation=ww.publication_generation,
            expected_set_digest=ww.expected_set_digest,
            conflict_resources_digest=ww.conflict_resources_digest,
            combined_candidate_sha=ww.combined_candidate_sha,
            rebased_on_sha=ww.rebased_on_sha,
            predecessor_acceptance_ref=checked["predecessor_acceptance_ref"],
            successor_acceptance_ref=checked["successor_acceptance_ref"],
            shared_contracts_ref=checked["shared_contracts_ref"],
            review_ref=checked["review_ref"],
            ci_ref=checked["ci_ref"],
        )
        by_scope.setdefault(verified.pair_scope_key(), []).append(verified)
    result: list[WWResolutionEvidence] = []
    for entries in by_scope.values():
        unique = list(dict.fromkeys(entries))
        if len(unique) == 1:
            result.append(unique[0])
    return tuple(result)
