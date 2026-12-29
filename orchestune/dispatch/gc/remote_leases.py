"""Fail-Closed expired remote lease recovery and pending-recovery reconciliation."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from orchestune.claim.adopt_pr import duplicate_marker
from orchestune.claim.global_reservation import read_global_ledger
from orchestune.claim.global_reservation_contracts import ReservationState
from orchestune.claim.global_reservation_wiring import (
    is_release_obligation_settled,
    release_global_reservation_by_identity_if_enabled,
    release_global_reservation_for_claim_if_enabled,
    reservation_identity_from_dict,
    reservation_identity_from_record,
    reservation_identity_to_dict,
    resolve_global_reservation_target,
)
from orchestune.claim.lease_contracts import (
    LEASE_SCHEMA_VERSION,
    RemoteLeaseEntry,
    RemoteLeaseRecord,
    parse_issue_number_from_lease_ref,
)
from orchestune.infra.process_utils import file_lock
from orchestune.labels import StatusLabel
from orchestune.ledger.status_labels import (
    TERMINAL_ESCALATION_LABELS,
    transition_status_label,
)
from orchestune.models import IssueRecord, PrRecord
from orchestune.pr_link_notice import pr_matches_issue

_logger = logging.getLogger(__name__)


def build_recovery_plan(
    entry: RemoteLeaseEntry,
    issue: IssueRecord,
    prs: Sequence[PrRecord],
) -> tuple[str, str, str]:
    """Return (requeue_action, target_label, comment_body) for an expired in-progress lease."""
    assert entry.record is not None
    matching_prs = [pr for pr in prs if pr_matches_issue(pr, entry.record.issue_number)]
    if matching_prs:
        pr_ref = matching_prs[0]
        marker_line = f"{duplicate_marker(pr_ref)}\n" if pr_ref.head_sha else ""
        comment_body = (
            f"{marker_line}失効したリモートリースを回収しました（`claim_id={entry.record.claim_id}`, "
            f"`worker_id={entry.record.worker_id}`, `expires_at={entry.record.expires_at}`）。\n\n"
            f"未マージの open PR #{pr_ref.number} が存在するため、`status:blocked-human-review` へ遷移しました。"
            "引き継ぐ場合は内容を確認のうえ以下を実行してください:\n"
            f"`orchestune agent claim {issue.number} --apply --adopt-pr {pr_ref.number}`"
        )
        return (
            "blocked_human_review",
            StatusLabel.BLOCKED_HUMAN_REVIEW.value,
            comment_body,
        )
    comment_body = (
        f"失効したリモートリースを回収し、`status:queued` へ復帰しました（`claim_id={entry.record.claim_id}`, "
        f"`worker_id={entry.record.worker_id}`, `expires_at={entry.record.expires_at}`）。"
    )
    return ("requeued", StatusLabel.QUEUED.value, comment_body)


def _post_recovery_comment(
    entry: RemoteLeaseEntry,
    issue_number: int,
    forge: Any,
    *,
    target_action: str,
    comment_body: str,
    repo_root: Path | None,
) -> str:
    if not callable(getattr(forge, "add_comment", None)):
        return target_action
    try:
        forge.add_comment(issue_number, comment_body)
    except Exception as exc:  # noqa: BLE001 - labels succeeded; retain comment retry
        _logger.warning(
            "Failed to post recovery comment after label transition for issue #%s: %s",
            issue_number,
            exc,
        )
        if repo_root is not None:
            record_pending_comment_retry(
                repo_root,
                entry,
                requeue_action=target_action,
                comment_body=comment_body,
            )
        return "requeue_failed"
    return target_action


def _recover_in_progress_issue_after_release(
    entry: RemoteLeaseEntry,
    issue: IssueRecord,
    forge: Any,
    prs: Sequence[PrRecord],
    *,
    repo_root: Path | None = None,
) -> str | None:
    if entry.record is None:
        return None
    if (
        issue.state.upper() != "OPEN"
        or StatusLabel.IN_PROGRESS.value not in issue.labels
        or any(label in issue.labels for label in TERMINAL_ESCALATION_LABELS)
    ):
        return None
    if not (
        callable(getattr(forge, "add_label", None))
        and callable(getattr(forge, "remove_label", None))
    ):
        return None
    target_action, target_label, comment_body = build_recovery_plan(entry, issue, prs)
    try:
        transition_status_label(
            forge,
            issue.number,
            target_label,
            (StatusLabel.IN_PROGRESS.value,),
        )
    except Exception as exc:  # noqa: BLE001 - lease is already released; preserve auditability
        _logger.warning(
            "Failed to update labels after releasing expired lease for issue #%s: %s",
            issue.number,
            exc,
        )
        return "requeue_failed"
    return _post_recovery_comment(
        entry,
        issue.number,
        forge,
        target_action=target_action,
        comment_body=comment_body,
        repo_root=repo_root,
    )


def _resolve_git_common_dir(repo_root: Path) -> Path | None:
    dot_git = repo_root / ".git"
    if dot_git.is_dir():
        return dot_git
    if not dot_git.is_file():
        return None
    try:
        text = dot_git.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text.startswith("gitdir:"):
        return None
    raw_gitdir = text.split(":", 1)[1].strip()
    gitdir = Path(raw_gitdir)
    if not gitdir.is_absolute():
        gitdir = (repo_root / gitdir).resolve()
    commondir_file = gitdir / "commondir"
    if commondir_file.is_file():
        try:
            raw_common = commondir_file.read_text(encoding="utf-8").strip()
            common = Path(raw_common)
            return common if common.is_absolute() else (gitdir / common).resolve()
        except OSError:
            return gitdir
    return gitdir


def pending_lease_recoveries_path(repo_root: Path) -> Path:
    common_git_dir = _resolve_git_common_dir(repo_root)
    if common_git_dir is not None:
        return common_git_dir / "orchestune" / "pending_lease_recoveries.json"
    return repo_root / ".orchestune" / "pending_lease_recoveries.json"


def _legacy_worktree_recoveries_path(repo_root: Path) -> Path | None:
    if not (repo_root / ".git").is_file():
        return None
    legacy = repo_root / ".orchestune" / "pending_lease_recoveries.json"
    if legacy.resolve() == pending_lease_recoveries_path(repo_root).resolve():
        return None
    return legacy


def _read_recoveries_file(path: Path) -> dict[int, dict[str, Any]]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                int(k): v
                for k, v in data.items()
                if isinstance(v, dict) and isinstance(v.get("record"), dict)
            }
    except (OSError, ValueError, TypeError):
        return {}
    return {}


def load_pending_lease_recoveries(repo_root: Path) -> dict[int, dict[str, Any]]:
    mapping = _read_recoveries_file(pending_lease_recoveries_path(repo_root))
    legacy_path = _legacy_worktree_recoveries_path(repo_root)
    if legacy_path is not None and legacy_path.is_file():
        for issue_num, entry in _read_recoveries_file(legacy_path).items():
            mapping.setdefault(issue_num, entry)
    return mapping


def _pending_lease_recoveries_lock_path(repo_root: Path) -> Path:
    path = pending_lease_recoveries_path(repo_root)
    return path.with_suffix(".lock")


def save_pending_lease_recoveries(
    repo_root: Path, mapping: dict[int, dict[str, Any]]
) -> None:
    path = pending_lease_recoveries_path(repo_root)
    if not mapping:
        if path.is_file():
            try:
                path.unlink()
            except OSError:
                pass
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {str(k): v for k, v in sorted(mapping.items())}, sort_keys=True
    )
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _update_pending_lease_recoveries(
    repo_root: Path,
    updater: Callable[[dict[int, dict[str, Any]]], bool],
) -> None:
    lock_path = _pending_lease_recoveries_lock_path(repo_root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(lock_path, timeout=10.0):
        shared_path = pending_lease_recoveries_path(repo_root)
        mapping = _read_recoveries_file(shared_path)
        legacy_path = _legacy_worktree_recoveries_path(repo_root)
        migrated = False
        if legacy_path is not None and legacy_path.is_file():
            for issue_num, entry in _read_recoveries_file(legacy_path).items():
                if issue_num not in mapping:
                    mapping[issue_num] = entry
                    migrated = True
        updated = updater(mapping)
        if migrated or updated:
            save_pending_lease_recoveries(repo_root, mapping)
        if legacy_path is not None and legacy_path.is_file():
            try:
                legacy_path.unlink()
            except OSError:
                pass


def _carry_reservation_identity(
    mapping: dict[int, dict[str, Any]],
    issue_number: int,
    reservation_identity: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if reservation_identity is not None:
        return reservation_identity
    existing = mapping.get(issue_number)
    if isinstance(existing, dict) and isinstance(
        existing.get("reservation_identity"), dict
    ):
        return cast(dict[str, Any], existing["reservation_identity"])
    return None


def record_pending_lease_recovery(
    repo_root: Path,
    entry: RemoteLeaseEntry,
    *,
    reservation_identity: dict[str, Any] | None = None,
) -> None:
    if entry.record is None:
        return
    record = entry.record

    def _apply(mapping: dict[int, dict[str, Any]]) -> bool:
        identity = _carry_reservation_identity(
            mapping, record.issue_number, reservation_identity
        )
        payload: dict[str, Any] = {
            "phase": "labels",
            "ref": entry.ref,
            "commit_sha": entry.commit_sha,
            "record": record.to_json_dict(),
        }
        if identity is not None:
            payload["reservation_identity"] = identity
        mapping[record.issue_number] = payload
        return True

    _update_pending_lease_recoveries(repo_root, _apply)


def record_pending_comment_retry(
    repo_root: Path,
    entry: RemoteLeaseEntry,
    *,
    requeue_action: str,
    comment_body: str,
    reservation_identity: dict[str, Any] | None = None,
) -> None:
    if entry.record is None:
        return
    record = entry.record

    def _apply(mapping: dict[int, dict[str, Any]]) -> bool:
        identity = _carry_reservation_identity(
            mapping, record.issue_number, reservation_identity
        )
        payload: dict[str, Any] = {
            "phase": "comment",
            "requeue_action": requeue_action,
            "comment_body": comment_body,
            "ref": entry.ref,
            "commit_sha": entry.commit_sha,
            "record": record.to_json_dict(),
        }
        if identity is not None:
            payload["reservation_identity"] = identity
        mapping[record.issue_number] = payload
        return True

    _update_pending_lease_recoveries(repo_root, _apply)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def record_pending_global_release(
    repo_root: Path,
    entry: RemoteLeaseEntry,
    *,
    reservation_identity: dict[str, Any] | None = None,
    reason: str = "task_completed",
    recorded_at: str | None = None,
) -> None:
    if entry.record is None:
        return
    record = entry.record

    def _apply(mapping: dict[int, dict[str, Any]]) -> bool:
        existing = mapping.get(record.issue_number)
        identity = _carry_reservation_identity(
            mapping, record.issue_number, reservation_identity
        )
        effective_recorded_at = recorded_at
        if effective_recorded_at is None and isinstance(existing, dict):
            prev_ts = existing.get("recorded_at")
            if isinstance(prev_ts, str) and prev_ts:
                effective_recorded_at = prev_ts
        payload: dict[str, Any] = {
            "phase": "global_release",
            "reason": reason,
            "ref": entry.ref,
            "commit_sha": entry.commit_sha,
            "record": record.to_json_dict(),
        }
        if identity is not None:
            payload["reservation_identity"] = identity
        if effective_recorded_at is not None:
            payload["recorded_at"] = effective_recorded_at
        mapping[record.issue_number] = payload
        return True

    _update_pending_lease_recoveries(repo_root, _apply)


def record_pending_global_release_obligation(
    repo_root: Path,
    *,
    issue_number: int,
    claim_id: str,
    reservation_identity: dict[str, Any] | None = None,
    reason: str = "task_completed",
    recorded_at: str | None = None,
) -> None:
    """Persist a pending global reservation release obligation without a lease entry."""
    owner_id = (
        str(reservation_identity.get("owner_id") or "unknown")
        if isinstance(reservation_identity, dict)
        else "unknown"
    )
    synthetic = RemoteLeaseRecord(
        schema_version=LEASE_SCHEMA_VERSION,
        issue_number=issue_number,
        parent_issue_number=issue_number,
        owner_kind="interactive",
        claim_id=claim_id,
        worker_id=owner_id,
        footprint=(),
        shared_contract=None,
        acquired_at="1970-01-01T00:00:00Z",
        expires_at="1970-01-01T00:00:01Z",
    )
    entry = RemoteLeaseEntry(
        ref=f"refs/orchestune/leases/{issue_number}",
        commit_sha="",
        record=synthetic,
    )
    record_pending_global_release(
        repo_root,
        entry,
        reservation_identity=reservation_identity,
        reason=reason,
        recorded_at=(
            recorded_at
            if recorded_at is not None
            else (_utc_now_iso() if reservation_identity is None else None)
        ),
    )


def clear_pending_lease_recovery(repo_root: Path, issue_number: int) -> None:
    def _apply(mapping: dict[int, dict[str, Any]]) -> bool:
        if issue_number in mapping:
            mapping.pop(issue_number, None)
            return True
        return False

    _update_pending_lease_recoveries(repo_root, _apply)


def has_pending_lease_recoveries(repo_root: Path) -> bool:
    """Return True if any pending lease recovery records await reconciliation."""
    return bool(load_pending_lease_recoveries(repo_root))


def active_lease_issue_numbers(entries: Sequence[RemoteLeaseEntry]) -> set[int]:
    """Return issue numbers represented by live or unreadable lease refs."""
    active_issue_numbers: set[int] = set()
    for entry in entries:
        if entry.record is not None:
            active_issue_numbers.add(entry.record.issue_number)
        else:
            parsed_num = parse_issue_number_from_lease_ref(entry.ref)
            if parsed_num is not None:
                active_issue_numbers.add(parsed_num)
    return active_issue_numbers


def _needs_global_release_phase(raw: dict[str, Any]) -> bool:
    if isinstance(raw.get("reservation_identity"), dict):
        return True
    try:
        return resolve_global_reservation_target() is not None
    except ValueError:
        return True


def _finalize_pending_global_release(
    repo_root: Path,
    issue_number: int,
    entry: RemoteLeaseEntry,
    raw: dict[str, Any],
    *,
    apply: bool,
    recovered_item: dict[str, Any] | None,
) -> tuple[bool, bool, dict[str, Any] | None]:
    if not _needs_global_release_phase(raw):
        return (True, False, recovered_item)
    identity_raw = (
        cast(dict[str, Any], raw["reservation_identity"])
        if isinstance(raw.get("reservation_identity"), dict)
        else None
    )
    reason = str(raw.get("reason") or "task_completed")
    drop, reloaded, gr_item = _reconcile_pending_global_release_phase(
        repo_root,
        issue_number,
        entry,
        raw=raw,
        apply=apply,
    )
    if drop:
        return (True, False, recovered_item or gr_item)
    if not apply:
        return (False, False, gr_item)
    if not reloaded:
        record_pending_global_release(
            repo_root,
            entry,
            reservation_identity=identity_raw,
            reason=reason,
        )
    return (False, True, gr_item)


def _reconcile_pending_comment_phase(
    repo_root: Path,
    issue_number: int,
    entry: RemoteLeaseEntry,
    issue: IssueRecord | None,
    raw: dict[str, Any],
    forge: Any,
    *,
    apply: bool,
) -> tuple[bool, bool, dict[str, Any] | None]:
    if issue is None or issue.state.upper() != "OPEN":
        return _finalize_pending_global_release(
            repo_root, issue_number, entry, raw, apply=apply, recovered_item=None
        )
    if not apply:
        return (
            False,
            False,
            {
                "issue_number": issue_number,
                "ref": entry.ref,
                "action": "preview_pending_recovery",
            },
        )
    comment_body = str(raw.get("comment_body") or "")
    if comment_body and callable(getattr(forge, "add_comment", None)):
        try:
            forge.add_comment(issue_number, comment_body)
        except Exception as exc:  # noqa: BLE001 - retry on next run
            _logger.warning(
                "Failed to retry recovery comment for issue #%s: %s",
                issue_number,
                exc,
            )
            return (
                False,
                False,
                {
                    "issue_number": issue_number,
                    "ref": entry.ref,
                    "action": "requeue_failed",
                },
            )
    item: dict[str, Any] = {
        "issue_number": issue_number,
        "ref": entry.ref,
        "action": "recovered_pending",
    }
    if raw.get("requeue_action") is not None:
        item["requeue_action"] = str(raw["requeue_action"])
    return _finalize_pending_global_release(
        repo_root, issue_number, entry, raw, apply=apply, recovered_item=item
    )


def _reconcile_pending_labels_phase(
    repo_root: Path,
    issue_number: int,
    entry: RemoteLeaseEntry,
    issue: IssueRecord | None,
    raw: dict[str, Any],
    forge: Any,
    prs: Sequence[PrRecord],
    *,
    apply: bool,
) -> tuple[bool, bool, dict[str, Any] | None]:
    if (
        issue is None
        or issue.state.upper() != "OPEN"
        or StatusLabel.IN_PROGRESS.value not in issue.labels
    ):
        return _finalize_pending_global_release(
            repo_root, issue_number, entry, raw, apply=apply, recovered_item=None
        )
    if not apply:
        return (
            False,
            False,
            {
                "issue_number": issue_number,
                "ref": entry.ref,
                "action": "preview_pending_recovery",
            },
        )
    requeue_action = _recover_in_progress_issue_after_release(
        entry, issue, forge, prs, repo_root=repo_root
    )
    if requeue_action == "requeue_failed":
        return (
            False,
            True,
            {
                "issue_number": issue_number,
                "ref": entry.ref,
                "action": "requeue_failed",
            },
        )
    recovered_item: dict[str, Any] = {
        "issue_number": issue_number,
        "ref": entry.ref,
        "action": "recovered_pending",
    }
    if requeue_action is not None:
        recovered_item["requeue_action"] = requeue_action
    return _finalize_pending_global_release(
        repo_root, issue_number, entry, raw, apply=apply, recovered_item=recovered_item
    )


def _parse_utc_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _resolve_fenced_identity_if_missing(
    repo_root: Path,
    issue_number: int,
    claim_id: str,
    recorded_at_raw: Any,
) -> tuple[str, Any]:
    """Resolve an identity-less obligation only if the reservation predates recorded_at."""
    try:
        resolved = resolve_global_reservation_target()
    except ValueError as exc:
        return ("pending", str(exc))
    if resolved is None:
        return ("disabled", None)
    read_res = read_global_ledger(repo_root, resolved)
    if read_res.ledger is None:
        return ("pending", read_res.detail)
    rec = next(
        (
            r
            for r in read_res.ledger.reservations
            if r.issue_number == issue_number
            and r.claim_id == claim_id
            and r.state is not ReservationState.RELEASED
        ),
        None,
    )
    if rec is None:
        return ("settled", None)
    recorded_dt = _parse_utc_iso(recorded_at_raw)
    updated_dt = _parse_utc_iso(rec.updated_at)
    if recorded_dt is None or updated_dt is None or updated_dt > recorded_dt:
        return (
            "settled_stale",
            "reservation updated after identity-less obligation was recorded",
        )
    return ("identity", reservation_identity_from_record(rec))


def _persist_promoted_identity_if_present(
    repo_root: Path,
    entry: RemoteLeaseEntry,
    res: Any,
    *,
    reason: str,
    recorded_at: str | None,
) -> bool:
    if res.reservation is None:
        return False
    promoted = reservation_identity_from_record(res.reservation)
    if promoted is None:
        return False
    record_pending_global_release(
        repo_root,
        entry,
        reservation_identity=reservation_identity_to_dict(promoted),
        reason=reason,
        recorded_at=recorded_at,
    )
    return True


def _reconcile_pending_global_release_phase(
    repo_root: Path,
    issue_number: int,
    entry: RemoteLeaseEntry,
    *,
    raw: dict[str, Any] | None = None,
    apply: bool,
) -> tuple[bool, bool, dict[str, Any] | None]:
    if not apply:
        return (
            False,
            False,
            {
                "issue_number": issue_number,
                "ref": entry.ref,
                "action": "preview_pending_recovery",
            },
        )
    assert entry.record is not None
    raw_map = raw or {}
    reason = str(raw_map.get("reason") or "task_completed")
    recorded_at_raw = raw_map.get("recorded_at")
    recorded_at = recorded_at_raw if isinstance(recorded_at_raw, str) else None
    identity = reservation_identity_from_dict(raw_map.get("reservation_identity"))
    if identity is None and recorded_at is not None:
        kind, payload = _resolve_fenced_identity_if_missing(
            repo_root, issue_number, entry.record.claim_id, recorded_at
        )
        if kind == "disabled":
            return (True, False, None)
        if kind == "pending":
            return (
                False,
                False,
                {
                    "issue_number": issue_number,
                    "ref": entry.ref,
                    "action": "global_reservation_release_pending",
                    "error": payload,
                },
            )
        if kind in ("settled", "settled_stale"):
            return (
                True,
                False,
                {
                    "issue_number": issue_number,
                    "ref": entry.ref,
                    "action": "global_reservation_already_settled",
                },
            )
        identity = payload
    if identity is not None:
        res = release_global_reservation_by_identity_if_enabled(
            repo_root,
            identity,
            reason=reason,
        )
    else:
        res = release_global_reservation_for_claim_if_enabled(
            repo_root,
            issue_number,
            entry.record.claim_id,
            reason=reason,
        )
    if res is None:
        return (True, False, None)
    if not is_release_obligation_settled(res):
        reloaded = _persist_promoted_identity_if_present(
            repo_root,
            entry,
            res,
            reason=reason,
            recorded_at=recorded_at,
        )
        return (
            False,
            reloaded,
            {
                "issue_number": issue_number,
                "ref": entry.ref,
                "action": "global_reservation_release_pending",
                "error": res.reason,
            },
        )
    action = (
        "global_reservation_released"
        if res.ok
        else "global_reservation_already_settled"
    )
    return (
        True,
        False,
        {
            "issue_number": issue_number,
            "ref": entry.ref,
            "action": action,
        },
    )


def _reconcile_single_pending_recovery(
    repo_root: Path,
    issue_number: int,
    raw: dict[str, Any],
    forge: Any,
    prs: Sequence[PrRecord],
    *,
    apply: bool,
) -> tuple[bool, bool, dict[str, Any] | None]:
    """Return (drop_from_map, reload_map, event_item)."""
    try:
        record = RemoteLeaseRecord.from_json_text(json.dumps(raw.get("record") or {}))
        entry = RemoteLeaseEntry(
            ref=str(raw.get("ref") or f"refs/orchestune/leases/issue-{issue_number}"),
            commit_sha=str(raw.get("commit_sha") or ""),
            record=record,
        )
    except Exception:  # noqa: BLE001 - drop malformed pending entry
        return (True, False, None)
    phase = str(raw.get("phase") or "labels")
    if phase == "global_release":
        return _reconcile_pending_global_release_phase(
            repo_root, issue_number, entry, raw=raw, apply=apply
        )
    try:
        issue = cast(IssueRecord | None, forge.get_issue(issue_number))
    except Exception:  # noqa: BLE001 - fail-closed when Forge state cannot be verified
        return (False, False, None)
    if phase == "comment":
        return _reconcile_pending_comment_phase(
            repo_root, issue_number, entry, issue, raw, forge, apply=apply
        )
    return _reconcile_pending_labels_phase(
        repo_root, issue_number, entry, issue, raw, forge, prs, apply=apply
    )


def reconcile_pending_lease_recoveries(
    repo_root: Path,
    forge: Any,
    prs: Sequence[PrRecord],
    *,
    apply: bool,
    active_issue_numbers: set[int],
) -> list[dict[str, Any]]:
    mapping = load_pending_lease_recoveries(repo_root)
    if not mapping:
        return []
    results: list[dict[str, Any]] = []
    for issue_number in sorted(mapping):
        if issue_number in active_issue_numbers:
            continue
        drop, _reload_map, item = _reconcile_single_pending_recovery(
            repo_root, issue_number, mapping[issue_number], forge, prs, apply=apply
        )
        if drop:
            clear_pending_lease_recovery(repo_root, issue_number)
        if item is not None:
            results.append(item)
    return results
