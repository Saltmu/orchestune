"""GCプロセスおよび完了時のGit・Worktree操作に関連するヘルパー関数群。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from orchestune.infra.git_cli import (
    fetch_remote_branch,
    normalize_remote_branch_name,
    resolve_local_or_remote_branch,
    run_git,
)
from orchestune.infra.process_utils import FileLockContentionError, file_lock
from orchestune.worktree_ops.claim_marker import read_claim_marker, remove_claim_marker

if TYPE_CHECKING:
    from orchestune.ledger.run_state import ActiveWorktree


@dataclass(frozen=True)
class VerifiedWorktreeRemovalRequest:
    """安全条件の検証を通過した物理worktree削除要求。"""

    worktree_path: Path
    branch: str | None = None
    claim_id: str | None = None
    reason: str | None = None


WORKTREE_REMOVALS_LOG = "worktree-removals.jsonl"
WORKTREE_REMOVALS_LOG_MAX_BYTES = 1024 * 1024
WORKTREE_REMOVALS_LOG_LOCK_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class WorktreeRemovalEvaluation:
    """worktree削除安全条件の評価結果。"""

    can_remove: bool
    rejection_reason: str | None = None
    request: VerifiedWorktreeRemovalRequest | None = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class WorktreeRemovalResult:
    """検証済みworktree削除の実行結果。"""

    success: bool
    removed: bool
    rejection_reason: str | None = None
    error: str | None = None


def worktree_has_uncommitted_changes(worktree_path: str | Path) -> bool:
    """#193: worktree削除前の未コミット変更確認。

    `git status`自体が失敗する場合（worktreeが既に手動削除済み等）は、
    クオータ解放を優先し安全側でクリーン（変更なし）として扱う。
    """
    try:
        result = run_git(["status", "--porcelain"], cwd=worktree_path, check=True)
    except (subprocess.CalledProcessError, OSError):
        return False
    return bool(result.stdout.strip())


def _describe_git_error(e: subprocess.CalledProcessError | OSError) -> str:
    stderr = getattr(e, "stderr", None)
    return stderr.strip() if stderr else str(e)


def backup_wip_commit(worktree_path: str | Path, commit_message: str) -> str | None:
    """#213: worktreeを指定のコミットメッセージでWIP退避する
    （ゾンビGCと自動リベース/worktree再作成で共通化）。

    削除・rebase等の破壊的操作の直前に呼ばれる想定のため、fail-closedとする:
    - `git status`で確認できてcleanな場合のみ、退避不要としてNoneを返す。
    - dirty判定でadd/commitが成功した場合もNoneを返す。
    - `git status`自体が失敗し安全性が確認できない場合、およびadd/commit自体が
      失敗した場合は、いずれもエラー詳細の文字列を返す（`worktree_has_uncommitted_changes`
      と異なり、確認不能を「clean」とはみなさない。呼び出し側は非Noneが返った場合、
      削除・rebaseを中止して退避未完了として扱うこと）。
    """
    try:
        status = run_git(["status", "--porcelain"], cwd=worktree_path, check=True)
    except (subprocess.CalledProcessError, OSError) as e:
        return _describe_git_error(e)

    if not status.stdout.strip():
        return None

    try:
        run_git(["add", "-A"], cwd=worktree_path, check=True)
        run_git(["commit", "-m", commit_message], cwd=worktree_path, check=True)
    except (subprocess.CalledProcessError, OSError) as e:
        return _describe_git_error(e)
    return None


def worktree_has_new_commits(
    worktree_path: str | Path, base_branch: str
) -> bool | None:
    """#74: base_branchに対して実コミットが積まれているかの確認。

    プロセス終了+cleanなworktreeというだけでは、権限拒否等で何も実装されずに
    終了したケースと本当に完了したケースを区別できない。比較できない場合は
    None を返し、コミットがない場合の False と区別する。
    """
    try:
        # #172: 親ブランチがリモート追跡ブランチとしてのみ存在する場合に対応するため、
        # 比較前に解決を試みる（デフォルトでローカル優先、なければリモートにフォールバック）。
        resolved_base = resolve_local_or_remote_branch(
            worktree_path,
            base_branch,
        )
        result = run_git(
            ["rev-list", "--count", f"{resolved_base}..HEAD"],
            cwd=worktree_path,
            check=True,
        )
        return int(result.stdout.strip() or "0") > 0
    except (subprocess.CalledProcessError, OSError, ValueError) as exc:
        print(
            f"Warning: failed to check new commits for {worktree_path!r} against "
            f"{base_branch!r}: {exc}",
            file=sys.stderr,
        )
        return None


def remote_branch_commit_sha_if_ahead(
    repository_root: str | Path, branch: str, base_branch: str
) -> str | None:
    """#177: 外部実行ブランチがベースより進んでいれば、そのhead SHAを返す。

    クラウドルーチンは起動時に作成したローカルworktreeを更新しないため、完了時は
    作業・ベース両ブランチのリモート追跡参照を fetch して比較する。fetch・比較・
    SHA取得のいずれかに失敗した場合、または差分がない場合は、実コミットを証明でき
    ないため安全側の ``None`` を返す。
    """
    try:
        remote_branch = fetch_remote_branch(repository_root, branch)
        remote_base = fetch_remote_branch(
            repository_root,
            normalize_remote_branch_name(base_branch),
        )
        result = run_git(
            ["rev-list", "--count", f"{remote_base}..{remote_branch}"],
            cwd=repository_root,
            check=True,
        )
        if int(result.stdout.strip() or "0") == 0:
            return None
        sha_result = run_git(
            ["rev-parse", remote_branch], cwd=repository_root, check=True
        )
        return sha_result.stdout.strip() or None
    except (subprocess.CalledProcessError, OSError, ValueError) as exc:
        print(
            f"Warning: failed to check remote branch {branch!r} against "
            f"{base_branch!r}: {exc}",
            file=sys.stderr,
        )
        return None


def _parse_worktree_list_porcelain(output: str) -> list[dict[str, str]]:
    worktrees: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in output.splitlines():
        line = line.strip()
        if not line:
            if current:
                worktrees.append(current)
                current = {}
            continue
        parts = line.split(maxsplit=1)
        key = parts[0]
        val = parts[1] if len(parts) > 1 else ""
        current[key] = val
    if current:
        worktrees.append(current)
    return worktrees


def _is_primary_worktree(
    resolved_target: Path,
    repo_root: str | Path | None,
) -> bool:
    if repo_root is not None:
        return resolved_target == Path(repo_root).resolve()
    try:
        toplevel_res = run_git(["rev-parse", "--show-toplevel"], cwd=None, check=True)
        return resolved_target == Path(toplevel_res.stdout.strip()).resolve()
    except (subprocess.CalledProcessError, OSError):
        return False


def _find_registered_entry(
    target_path: Path,
    resolved_target: Path,
    entries: list[dict[str, str]],
) -> dict[str, str] | None:
    for entry in entries:
        raw = entry.get("worktree")
        if not raw:
            continue
        if raw == str(target_path) or Path(raw).resolve() == resolved_target:
            return entry
    return None


def _check_branch_and_owner_mismatch(
    branch: str | None,
    claim_id: str | None,
    matched_entry: dict[str, str],
    marker: dict[str, Any] | None,
) -> str | None:
    registered_ref = matched_entry.get("branch", "")
    registered_branch = (
        registered_ref.removeprefix("refs/heads/") if registered_ref else None
    )
    if (
        branch is not None
        and registered_branch is not None
        and registered_branch != branch
    ):
        return "branch_mismatch"

    if marker is not None:
        marker_branch = marker.get("branch")
        if branch is not None and marker_branch is not None and marker_branch != branch:
            return "branch_mismatch"
        if (
            registered_branch is not None
            and marker_branch is not None
            and registered_branch != marker_branch
        ):
            return "branch_mismatch"

        marker_claim_id = marker.get("claim_id")
        if (
            claim_id is not None
            and marker_claim_id is not None
            and marker_claim_id != claim_id
        ):
            return "owner_mismatch"

    return None


def _check_worktree_dirty(
    target_path: Path,
) -> tuple[bool, str | None, dict[str, Any] | None]:
    if not target_path.exists():
        return True, None, None
    try:
        status_res = run_git(["status", "--porcelain"], cwd=target_path, check=True)
    except (subprocess.CalledProcessError, OSError) as exc:
        return False, "git_status_failed", {"error": str(exc)}
    if status_res.stdout.strip():
        return False, "dirty_worktree", None
    return True, None, None


def _resolve_target_info(
    active: ActiveWorktree | None,
    worktree_path: str | Path | None,
    expected_branch: str | None,
    expected_claim_id: str | None,
) -> tuple[Path, str | None, str | None]:
    branch: str | None
    claim_id: str | None
    if active is not None:
        target_path = Path(active.core.worktree_path)
        branch = active.core.branch if expected_branch is None else expected_branch
        claim_id = (
            active.claim.claim_id if expected_claim_id is None else expected_claim_id
        )
    elif worktree_path is not None:
        target_path = Path(worktree_path)
        branch = expected_branch
        claim_id = expected_claim_id
    else:
        raise ValueError("Either active or worktree_path must be provided")
    return target_path, branch, claim_id


def _validate_worktree_registration(
    target_path: Path,
    resolved_target: Path,
    repo_root: str | Path | None,
) -> tuple[dict[str, str] | None, WorktreeRemovalEvaluation | None]:
    if _is_primary_worktree(resolved_target, repo_root):
        return None, WorktreeRemovalEvaluation(
            can_remove=False,
            rejection_reason="primary_worktree",
        )
    try:
        list_res = run_git(["worktree", "list", "--porcelain"], cwd=None, check=True)
    except (subprocess.CalledProcessError, OSError) as exc:
        return None, WorktreeRemovalEvaluation(
            can_remove=False,
            rejection_reason="git_worktree_list_failed",
            details={"error": str(exc)},
        )

    entries = _parse_worktree_list_porcelain(list_res.stdout)
    if entries and resolved_target == Path(entries[0].get("worktree", "")).resolve():
        return None, WorktreeRemovalEvaluation(
            can_remove=False,
            rejection_reason="primary_worktree",
        )

    matched_entry = _find_registered_entry(target_path, resolved_target, entries)
    if matched_entry is None:
        return None, WorktreeRemovalEvaluation(
            can_remove=False,
            rejection_reason="unregistered_worktree",
        )

    registered_raw = matched_entry.get("worktree", "")
    if (
        target_path.is_symlink()
        or Path(registered_raw).is_symlink()
        or resolved_target != Path(registered_raw).resolve()
    ):
        return None, WorktreeRemovalEvaluation(
            can_remove=False,
            rejection_reason="symlink_mismatch",
        )

    return matched_entry, None


def evaluate_worktree_removal(
    active: ActiveWorktree | None = None,
    *,
    worktree_path: str | Path | None = None,
    expected_branch: str | None = None,
    expected_claim_id: str | None = None,
    repo_root: str | Path | None = None,
) -> WorktreeRemovalEvaluation:
    """#1004: worktree 削除前の安全条件（primary, 未登録, symlink不一致, branch不一致, dirty, owner不一致）を検証する。"""
    target_path, branch, claim_id = _resolve_target_info(
        active, worktree_path, expected_branch, expected_claim_id
    )
    resolved_target = target_path.resolve()

    matched_entry, eval_err = _validate_worktree_registration(
        target_path, resolved_target, repo_root
    )
    if eval_err is not None or matched_entry is None:
        assert eval_err is not None
        return eval_err

    marker = read_claim_marker(target_path)
    if mismatch_reason := _check_branch_and_owner_mismatch(
        branch, claim_id, matched_entry, marker
    ):
        return WorktreeRemovalEvaluation(
            can_remove=False,
            rejection_reason=mismatch_reason,
        )

    is_clean, dirty_reason, dirty_details = _check_worktree_dirty(target_path)
    if not is_clean:
        return WorktreeRemovalEvaluation(
            can_remove=False,
            rejection_reason=dirty_reason,
            details=dirty_details or {},
        )

    return WorktreeRemovalEvaluation(
        can_remove=True,
        rejection_reason=None,
        request=VerifiedWorktreeRemovalRequest(
            worktree_path=target_path,
            branch=branch,
            claim_id=claim_id,
        ),
    )


def _append_worktree_removal_line(
    log_path: Path, log_size: int | None, line_bytes: bytes
) -> None:
    with open(log_path, "a+b") as log_file:
        prefix = b""
        if log_size is not None and log_size > 0:
            log_file.seek(-1, os.SEEK_END)
            if log_file.read(1) != b"\n":
                prefix = b"\n"
            log_file.seek(0, os.SEEK_END)
        log_file.write(prefix + line_bytes)


def _compact_worktree_removal_log(log_path: Path, line_text: str) -> None:
    lines = log_path.read_text(encoding="utf-8").splitlines()
    kept = lines[len(lines) // 2 :]
    kept.append(line_text)
    payload = ("\n".join(kept) + "\n").encode("utf-8")
    tmp_path: Path | None = None
    try:
        fd, raw_tmp_path = tempfile.mkstemp(
            dir=log_path.parent,
            prefix=f".{log_path.name}.",
            suffix=".tmp",
        )
        tmp_path = Path(raw_tmp_path)
        with os.fdopen(fd, "wb") as tmp_file:
            tmp_file.write(payload)
        os.replace(tmp_path, log_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _append_worktree_removal_log(request: VerifiedWorktreeRemovalRequest) -> None:
    """#1655: keep a pre-removal audit line; any failure warns and never blocks removal."""
    path = request.worktree_path
    log_path = path.parent / WORKTREE_REMOVALS_LOG
    lock_path = log_path.with_name(f"{log_path.name}.lock")
    try:
        ignored_dir = path / ".orchestune" / "tmp"
        record = {
            "removed_at": datetime.now(UTC).isoformat(),
            "worktree_path": str(path),
            "branch": request.branch,
            "claim_id": request.claim_id,
            "reason": request.reason,
            "pid": os.getpid(),
            "argv0": Path(sys.argv[0]).name if sys.argv else None,
            "ignored_entries": (
                len(list(ignored_dir.iterdir())) if ignored_dir.is_dir() else 0
            ),
        }
        line_text = json.dumps(record, ensure_ascii=False, sort_keys=True)
        line_bytes = f"{line_text}\n".encode()
        with file_lock(lock_path, timeout=WORKTREE_REMOVALS_LOG_LOCK_TIMEOUT_SECONDS):
            try:
                log_size: int | None = log_path.stat().st_size
            except FileNotFoundError:
                log_size = None
            if log_size is not None and log_size > WORKTREE_REMOVALS_LOG_MAX_BYTES:
                _compact_worktree_removal_log(log_path, line_text)
            else:
                _append_worktree_removal_line(log_path, log_size, line_bytes)
    except (OSError, ValueError, FileLockContentionError) as exc:
        print(
            f"Warning: failed to record worktree removal in {log_path}: {exc}",
            file=sys.stderr,
        )


def remove_verified_worktree(
    request: VerifiedWorktreeRemovalRequest,
) -> WorktreeRemovalResult:
    """#1004 / #943: 検証済みworktree削除要求に基づき物理削除を実行する。

    git worktree remove が例外を送出しても（すでに別経路で削除済みなど）、
    ディスク上からディレクトリが消えていれば所有権マーカーを片付けて
    後日の再claimを妨げないようにする。削除前に監査行を残す（#1655）。
    """
    path = request.worktree_path
    _append_worktree_removal_log(request)
    removal_error: str | None = None
    try:
        run_git(["worktree", "remove", str(path)], cwd=None, check=True)
    except (subprocess.CalledProcessError, OSError) as exc:
        removal_error = str(exc)
    if path.exists():
        return WorktreeRemovalResult(
            success=False,
            removed=False,
            error=removal_error
            or "Worktree directory still exists after git worktree remove",
        )
    remove_claim_marker(path)
    return WorktreeRemovalResult(
        success=True,
        removed=True,
        error=removal_error,
    )


def remove_worktree(
    worktree_path: str | Path,
    *,
    active: ActiveWorktree | None = None,
    expected_branch: str | None = None,
    expected_claim_id: str | None = None,
    repo_root: str | Path | None = None,
    reason: str | None = None,
) -> WorktreeRemovalResult:
    """#193 / #1004: 完了したworktreeを検証した上で安全に撤去する。"""
    path = Path(worktree_path)
    eval_res = evaluate_worktree_removal(
        active=active,
        worktree_path=path,
        expected_branch=expected_branch,
        expected_claim_id=expected_claim_id,
        repo_root=repo_root,
    )
    if not eval_res.can_remove or eval_res.request is None:
        return WorktreeRemovalResult(
            success=False,
            removed=False,
            rejection_reason=eval_res.rejection_reason,
            error=str(eval_res.details) if eval_res.details else None,
        )
    return remove_verified_worktree(replace(eval_res.request, reason=reason))
