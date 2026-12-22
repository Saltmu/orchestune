"""ローカルgit実行の単一の実行口。

`git`の`subprocess`呼び出しをこのモジュールに集約し、`text=True`・`encoding="utf-8"`・
`errors="replace"`統一・`cwd=`パラメータ統一（`-C <path>`引数との混在を解消）・一貫した
エラーハンドリング（`CalledProcessError`/`OSError`は握り潰さずそのまま
伝播させ、握り潰す/文字列化する判断は呼び出し側に委ねる）を提供する。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from orchestune.infra.execution_deadline import (
    command_timeout_signal,
    scoped_command_timeout,
)
from orchestune.validation import validate_ref_name

# git CLIのadapter境界でrefを検証し、不正な値をsubprocessへ渡さない。
_COMMIT_SHA_PATTERN = re.compile(r"^[0-9a-fA-F]{40}$")

# Git hooksや外部環境からリークして意図しないリポジトリを操作する危険な環境変数一覧 (Issue #507)
DANGEROUS_GIT_ENV_VARS: tuple[str, ...] = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
    "GIT_GRAFT_FILE",
    "GIT_SUPER_PREFIX",
)


def get_clean_git_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a copy of os.environ with all dangerous GIT_* environment variables removed."""
    env = {k: v for k, v in os.environ.items() if k not in DANGEROUS_GIT_ENV_VARS}
    if extra_env:
        env.update(extra_env)
    return env


@dataclass(frozen=True)
class GitResult:
    returncode: int
    stdout: str
    stderr: str


class ConditionalBranchDeletionResult(StrEnum):
    """Outcome of an explicit-SHA remote branch deletion attempt."""

    DELETED = "deleted"
    ALREADY_ABSENT = "already_absent"
    TIP_MISMATCH = "tip_mismatch"
    # The remote answered and refused the deletion by policy (ruleset, branch
    # protection, pre-receive hook, ``receive.denyDeletes``), as opposed to a
    # connection, authentication or otherwise unknown failure (#827).
    DENIED = "denied"
    FAILED = "failed"


class MergeProbeStatus(StrEnum):
    clean = "clean"
    conflict = "conflict"
    unknown = "unknown"


@dataclass(frozen=True)
class MergeProbeResult:
    status: MergeProbeStatus
    conflicting_files: tuple[str, ...]
    detail: str = ""


def _build_git_kwargs(
    *,
    cwd: str | Path | None,
    check: bool,
    env: dict[str, str] | None,
    isolate_git_env: bool,
    input_text: str | None,
    preserve_newlines: bool,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "cwd": cwd,
        "capture_output": True,
        "check": check,
    }
    if preserve_newlines:
        kwargs["text"] = False
        if input_text is not None:
            kwargs["input"] = input_text.encode("utf-8")
    else:
        kwargs["text"] = True
        kwargs["encoding"] = "utf-8"
        kwargs["errors"] = "replace"
        if input_text is not None:
            kwargs["input"] = input_text
    if env is not None:
        if isolate_git_env and any(var in env for var in DANGEROUS_GIT_ENV_VARS):
            kwargs["env"] = {
                k: v for k, v in env.items() if k not in DANGEROUS_GIT_ENV_VARS
            }
        else:
            kwargs["env"] = env
    elif isolate_git_env and any(var in os.environ for var in DANGEROUS_GIT_ENV_VARS):
        kwargs["env"] = get_clean_git_env()
    return kwargs


def _run_git_impl(
    args: list[str],
    *,
    cwd: str | Path | None,
    check: bool = True,
    env: dict[str, str] | None = None,
    isolate_git_env: bool = True,
    input_text: str | None = None,
    preserve_newlines: bool = False,
) -> GitResult:
    kwargs = _build_git_kwargs(
        cwd=cwd,
        check=check,
        env=env,
        isolate_git_env=isolate_git_env,
        input_text=input_text,
        preserve_newlines=preserve_newlines,
    )
    # #820: inside an Integrator execution scope every git call is bounded by the
    # remaining cycle time (or the cleanup budget during cleanup) and the per-call
    # limit; outside a scope nothing changes. An expired scope refuses to start.
    timeout = scoped_command_timeout(None, f"git {args[0] if args else ''}".strip())
    if timeout is not None:
        kwargs["timeout"] = timeout

    try:
        result = subprocess.run(["git", *args], **kwargs)
    except subprocess.TimeoutExpired as error:
        if timeout is None:
            raise
        raise command_timeout_signal(
            f"git {args[0] if args else ''}".strip(), timeout, error
        ) from error
    stdout = (
        result.stdout.decode("utf-8", errors="replace")
        if preserve_newlines and isinstance(result.stdout, bytes | bytearray)
        else result.stdout
    )
    stderr = (
        result.stderr.decode("utf-8", errors="replace")
        if preserve_newlines and isinstance(result.stderr, bytes | bytearray)
        else result.stderr
    )
    return GitResult(returncode=result.returncode, stdout=stdout, stderr=stderr)


def run_git(
    args: list[str],
    *,
    cwd: str | Path | None,
    check: bool = True,
    env: dict[str, str] | None = None,
    isolate_git_env: bool = True,
    input_text: str | None = None,
) -> GitResult:
    """`git`を呼び出す単一の実行口。

    `check=True`（既定）の場合、非ゼロ終了は`subprocess.CalledProcessError`
    としてそのまま伝播する。実行自体ができなかった場合は`OSError`が伝播する。
    握り潰す/文字列化するかどうかの判断は呼び出し側の責務とする。

    #531: 出力デコードには`encoding="utf-8"`および`errors="replace"`を使用する。
    リポジトリ内の不正なバイト列を含むファイル名等があってもプロセスを落とさず、
    置換文字(`\\ufffd`)へ縮退させて安全に処理を継続する。
    """
    return _run_git_impl(
        args,
        cwd=cwd,
        check=check,
        env=env,
        isolate_git_env=isolate_git_env,
        input_text=input_text,
        preserve_newlines=False,
    )


def run_git_raw(
    args: list[str],
    *,
    cwd: str | Path | None,
    check: bool = True,
    env: dict[str, str] | None = None,
    isolate_git_env: bool = True,
    input_text: str | None = None,
) -> GitResult:
    """Run ``git`` in binary mode and decode UTF-8 without newline translation."""
    return _run_git_impl(
        args,
        cwd=cwd,
        check=check,
        env=env,
        isolate_git_env=isolate_git_env,
        input_text=input_text,
        preserve_newlines=True,
    )


def list_remote_branches() -> list[str]:
    """#183: 単一ブランチcheckout等でローカルにremote-tracking refが存在しない
    ブランチも見落とさないよう、列挙前にoriginの全ブランチ参照を明示refspecで
    fetchして同期する。コマンドラインで渡すrefspecは`remote.origin.fetch`の
    制限（単一ブランチ設定等）より優先されるため、これで確実に同期できる。
    fetchが失敗した場合は警告を出し、それまでのローカル参照のみで続行する。"""
    try:
        run_git(
            ["fetch", "--prune", "origin", "+refs/heads/*:refs/remotes/origin/*"],
            cwd=None,
        )
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.strip() if exc.stderr else str(exc)
        print(
            f"Warning: failed to fetch remote branches before listing: {detail}",
            file=sys.stderr,
        )
    result = run_git(["branch", "-r", "--format=%(refname:short)"], cwd=None)
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _fetch_probe_refs(
    base: str, head: str, cwd: str | Path | None
) -> MergeProbeResult | None:
    try:
        run_git(
            [
                "fetch",
                "origin",
                f"+refs/heads/{base}:refs/remotes/origin/{base}",
                f"+refs/heads/{head}:refs/remotes/origin/{head}",
            ],
            cwd=cwd,
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.strip() if exc.stderr else str(exc)
        return MergeProbeResult(
            MergeProbeStatus.unknown,
            (),
            detail=f"failed to fetch refs for probe_merge_conflicts: {detail}",
        )
    except OSError as exc:
        return MergeProbeResult(
            MergeProbeStatus.unknown,
            (),
            detail=f"unable to fetch refs for probe_merge_conflicts: {exc}",
        )
    return None


def _parse_merge_tree_output(result: GitResult) -> MergeProbeResult:
    if result.returncode == 0:
        return MergeProbeResult(MergeProbeStatus.clean, (), detail="")
    if result.returncode == 1:
        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if not lines:
            detail = (
                result.stderr.strip()
                if result.stderr
                else "merge-tree failed with exit code 1 and no stdout"
            )
            return MergeProbeResult(MergeProbeStatus.unknown, (), detail=detail)
        return MergeProbeResult(
            MergeProbeStatus.conflict,
            tuple(lines[1:]),
            detail=result.stderr.strip(),
        )
    detail = (
        result.stderr.strip()
        if result.stderr
        else f"merge-tree exited with code {result.returncode}"
    )
    return MergeProbeResult(MergeProbeStatus.unknown, (), detail=detail)


def probe_merge_conflicts(
    base: str,
    head: str,
    *,
    cwd: str | Path | None = None,
) -> MergeProbeResult:
    """Probe whether `base` and `head` merge cleanly without conflicts.

    Uses `git fetch` to ensure remote tracking refs are up to date, then runs
    `git merge-tree --write-tree --name-only --no-messages origin/<base> origin/<head>`
    without touching index or working tree.
    """
    try:
        validate_ref_name(base)
        validate_ref_name(head)
    except ValueError as exc:
        return MergeProbeResult(
            MergeProbeStatus.unknown,
            (),
            detail=f"invalid ref name for probe_merge_conflicts: {exc}",
        )

    if fetch_error := _fetch_probe_refs(base, head, cwd):
        return fetch_error

    try:
        result = run_git(
            [
                "merge-tree",
                "--write-tree",
                "--name-only",
                "--no-messages",
                f"origin/{base}",
                f"origin/{head}",
            ],
            cwd=cwd,
            check=False,
        )
    except OSError as exc:
        return MergeProbeResult(
            MergeProbeStatus.unknown,
            (),
            detail=f"unable to run git merge-tree: {exc}",
        )

    return _parse_merge_tree_output(result)


def branch_changed_files(branch: str, base: str = "origin/main") -> list[str] | None:
    """`base`に対する`branch`の変更ファイル一覧を返す。

    #245: 「変更なし」と「差分取得不能」を戻り値の型で区別する。差分を取得
    できなかった場合は`None`を返し、呼び出し側（外部ロック同期）がfail closed
    （既存lock維持・新規taskを競合なしと判定しない）に振る舞えるようにする。
    失敗タイプ別の方針:

    - 不正なref名(ValueError): `[]`。バリデーション上diff自体を永遠に実行
      できず、`None`を返すとそのブランチが存在する限りディスパッチが恒久的に
      凍結されるため、従来通りロック対象外として扱う。
    - no merge base(#232): `[]`。`base`と共通の祖先を持たない(orphanな)
      ブランチとの3点diffは`fatal: no merge base`でexit 128になるが、
      共有履歴がなくfootprint比較対象として意味を持たないため差分なしと扱う。
    - その他のgit失敗(ref欠落・repository異常等のCalledProcessError): `None`。
    - git実行障害(OSError): `None`。
    """
    try:
        validate_ref_name(branch)
        validate_ref_name(base)
        result = run_git(["diff", "--name-only", f"{base}...{branch}"], cwd=None)
    except ValueError as exc:
        print(
            f"Warning: invalid ref name for branch_changed_files: {exc}",
            file=sys.stderr,
        )
        return []
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.strip() if exc.stderr else str(exc)
        print(
            f"Warning: failed to diff changed files for {branch!r} against "
            f"{base!r}: {detail}",
            file=sys.stderr,
        )
        if "no merge base" in detail:
            return []
        return None
    except OSError as exc:
        print(
            f"Warning: unable to inspect changed files for {branch!r} against "
            f"{base!r}: {exc}",
            file=sys.stderr,
        )
        return None
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def ensure_parent_branch(
    parent_issue_number: int,
    cwd: str | Path | None = None,
) -> None:
    parent_branch = f"parent/issue-{parent_issue_number}"
    tracking_ref = f"+refs/heads/{parent_branch}:refs/remotes/origin/{parent_branch}"
    try:
        fetch_res = run_git(
            ["fetch", "origin", tracking_ref],
            cwd=cwd,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as e:
        print(
            f"Warning: Failed to fetch parent branch '{parent_branch}': {e}",
            file=sys.stderr,
        )
        return

    if fetch_res.returncode == 0:
        return
    if "couldn't find remote ref" not in fetch_res.stderr.lower():
        print(
            f"Warning: Failed to fetch existing parent branch '{parent_branch}': "
            f"{fetch_res.stderr.strip()}",
            file=sys.stderr,
        )
        return

    print(f"Creating parent branch '{parent_branch}' from main...", file=sys.stderr)
    try:
        run_git(["fetch", "origin", "main"], cwd=cwd)
        run_git(
            ["push", "origin", f"FETCH_HEAD:refs/heads/{parent_branch}"],
            cwd=cwd,
        )
        run_git(["fetch", "origin", tracking_ref], cwd=cwd)
    except (OSError, subprocess.SubprocessError) as e:
        print(
            f"Warning: Failed to auto-create parent branch '{parent_branch}': {e}",
            file=sys.stderr,
        )


def resolve_local_or_remote_branch(
    worktree_path: str | Path, branch: str, *, prefer_remote: bool = False
) -> str:
    """指定されたブランチ名を解決して返す。
    prefer_remote=True の場合はリモート追跡ブランチを最優先し、
    False の場合はローカルブランチを最優先する。"""
    validate_ref_name(branch)
    worktree_path = Path(worktree_path)

    def check_remote() -> str | None:
        try:
            result = run_git(
                ["show-ref", "--verify", f"refs/remotes/origin/{branch}"],
                cwd=worktree_path,
                check=False,
            )
        except OSError:
            # worktree_pathが存在しない等でgitを起動できなかった場合も、
            # 「参照が見つからなかった」と同様にNoneへフォールバックする
            # （元の`git -C <path>`実装では、この失敗はgit自身の非ゼロ終了として
            # 現れ例外にならなかったため、同じ振る舞いを維持する）。
            return None
        if result.returncode == 0:
            return f"origin/{branch}"
        return None

    def check_local() -> str | None:
        try:
            result = run_git(
                ["show-ref", "--verify", f"refs/heads/{branch}"],
                cwd=worktree_path,
                check=False,
            )
        except OSError:
            return None
        if result.returncode == 0:
            return branch
        return None

    if prefer_remote:
        resolved = check_remote() or check_local()
    else:
        resolved = check_local() or check_remote()

    return resolved or branch


def fetch_remote_branch(repository_root: str | Path, branch: str) -> str:
    """指定ブランチのリモート追跡参照を最新化して、その参照名を返す。"""
    validate_ref_name(branch)
    run_git(
        ["fetch", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}"],
        cwd=repository_root,
    )
    return f"origin/{branch}"


def resolve_commit_sha(repository_root: str | Path, ref: str) -> str:
    """Resolve ``ref`` to a full commit SHA after it has been fetched."""
    validate_ref_name(ref)
    result = run_git(
        ["rev-parse", "--verify", f"{ref}^{{commit}}"], cwd=repository_root
    )
    sha = result.stdout.strip()
    if not _COMMIT_SHA_PATTERN.fullmatch(sha):
        raise ValueError(f"参照 {ref!r} を完全なcommit SHAへ解決できませんでした")
    return sha.lower()


def is_ancestor_commit(
    repository_root: str | Path, ancestor_sha: str, ref: str = "HEAD"
) -> bool:
    """Return whether ``ancestor_sha`` is already reachable from ``ref``.

    Used to detect a no-op ``git merge --no-ff`` before it runs: when the
    candidate tip already contributes nothing new to ``ref``, the merge
    would create no commit and re-running CI against it would only
    re-verify a tree state that already reached ``ref`` (and therefore
    already passed CI as part of a prior cycle) — Issue #827.
    """
    if not _COMMIT_SHA_PATTERN.fullmatch(ancestor_sha):
        raise ValueError(f"期待commit SHAが不正です: {ancestor_sha!r}")
    validate_ref_name(ref)
    result = run_git(
        ["merge-base", "--is-ancestor", ancestor_sha.lower(), ref],
        cwd=repository_root,
        check=False,
    )
    return result.returncode == 0


def delete_remote_branch_if_matches(
    repository_root: str | Path, branch: str, expected_sha: str
) -> ConditionalBranchDeletionResult:
    """Delete a remote branch only if its current tip still equals ``expected_sha``.

    ``git push --force-with-lease=<ref>:<sha>`` performs the compare-and-swap
    at the remote; an observation followed by an unconditional delete would
    leave a race window.  Callers must distinguish a moved tip from a deletion
    error and never finalize the related Issue after either result.
    """
    branch = validate_ref_name(branch)
    if not _COMMIT_SHA_PATTERN.fullmatch(expected_sha):
        raise ValueError(f"期待commit SHAが不正です: {expected_sha!r}")
    ref = f"refs/heads/{branch}"
    try:
        run_git(
            [
                "push",
                "--porcelain",
                f"--force-with-lease={ref}:{expected_sha.lower()}",
                "origin",
                f":{ref}",
            ],
            cwd=repository_root,
        )
    except (subprocess.CalledProcessError, OSError) as error:
        detail = _git_error_detail(error).lower()
        if any(marker in detail for marker in ("stale info", "[rejected]")):
            return _classify_lease_rejection(repository_root, ref)
        if "remote ref does not exist" in detail:
            return ConditionalBranchDeletionResult.ALREADY_ABSENT
        # ``[remote rejected]`` does not contain the lease marker ``[rejected]``
        # above; it is only printed once the remote has accepted the connection.
        if "[remote rejected]" in detail:
            return ConditionalBranchDeletionResult.DENIED
        return ConditionalBranchDeletionResult.FAILED
    return ConditionalBranchDeletionResult.DELETED


def _git_error_detail(error: subprocess.CalledProcessError | OSError) -> str:
    if isinstance(error, OSError):
        return str(error)
    values = (error.stdout, error.stderr, error.output)
    return " ".join(
        value.decode("utf-8", errors="replace")
        if isinstance(value, bytes)
        else str(value or "")
        for value in values
    )


def _classify_lease_rejection(
    repository_root: str | Path, ref: str
) -> ConditionalBranchDeletionResult:
    """Tell a moved tip from a ref already deleted before recovery resumed."""
    try:
        result = run_git(
            ["ls-remote", "--exit-code", "--heads", "origin", ref],
            cwd=repository_root,
            check=False,
        )
    except OSError:
        return ConditionalBranchDeletionResult.FAILED
    if result.returncode == 2:
        return ConditionalBranchDeletionResult.ALREADY_ABSENT
    if result.returncode == 0:
        return ConditionalBranchDeletionResult.TIP_MISMATCH
    return ConditionalBranchDeletionResult.FAILED


class RemoteBranchReadError(RuntimeError):
    """The remote branch tip could not be read (distinct from "absent")."""


def read_remote_branch_tip(repository_root: str | Path, branch: str) -> str | None:
    """Return the remote branch tip SHA, or ``None`` when the branch is absent.

    Read-only: used to watch a branch whose deletion the remote keeps denying
    without attempting another write (#827). A failed lookup raises
    ``RemoteBranchReadError`` so it is never mistaken for an absent branch.
    """
    ref = f"refs/heads/{validate_ref_name(branch)}"
    try:
        result = run_git(
            ["ls-remote", "--exit-code", "--heads", "origin", ref],
            cwd=repository_root,
            check=False,
        )
    except OSError as error:
        raise RemoteBranchReadError(str(error)) from error
    if result.returncode == 2:
        return None
    first_line = result.stdout.split("\n", 1)[0].split()
    if result.returncode != 0 or not first_line:
        raise RemoteBranchReadError(f"git ls-remote exited {result.returncode}")
    sha = first_line[0]
    if not _COMMIT_SHA_PATTERN.fullmatch(sha):
        raise RemoteBranchReadError(f"unexpected ls-remote output: {sha!r}")
    return sha.lower()


def normalize_remote_branch_name(branch: str) -> str:
    """`origin/` 接頭辞の有無を吸収し、リモートのブランチ名を返す。"""
    if branch.startswith("origin/"):
        branch = branch.removeprefix("origin/")
    return validate_ref_name(branch)


def get_git_repository_paths(cwd: str | Path | None = None) -> tuple[Path, Path]:
    """Return (show_toplevel, git_common_dir) for the repository containing cwd.

    Raises subprocess.CalledProcessError or OSError if cwd is not in a git repository.
    """
    res = run_git(["rev-parse", "--show-toplevel", "--git-common-dir"], cwd=cwd)
    lines = res.stdout.strip().splitlines()
    if len(lines) < 2:
        raise RuntimeError(f"Unexpected git rev-parse output: {res.stdout!r}")
    toplevel = Path(lines[0]).resolve()
    common_dir_raw = Path(lines[1])
    if common_dir_raw.is_absolute():
        common_dir = common_dir_raw.resolve()
    else:
        base_dir = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
        common_dir = (base_dir / common_dir_raw).resolve()
    return toplevel, common_dir


class WorktreeStatus(StrEnum):
    """Observed state of a completion worktree."""

    CLEAN = "clean"
    DIRTY = "dirty"
    UNKNOWN = "unknown"


def inspect_worktree_status(worktree_path: Path | str | None) -> WorktreeStatus:
    """Inspect a worktree and observe its status as CLEAN, DIRTY, or UNKNOWN.

    Failures to run git or non-existent directories return UNKNOWN and are
    never rounded to CLEAN.
    """
    if worktree_path is None:
        return WorktreeStatus.UNKNOWN
    path = Path(worktree_path)
    if not path.is_dir():
        return WorktreeStatus.UNKNOWN

    try:
        res = run_git(
            ["status", "--porcelain=v1", "--untracked-files=all"],
            cwd=path,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return WorktreeStatus.UNKNOWN

    if res.returncode != 0:
        return WorktreeStatus.UNKNOWN

    if not res.stdout.strip():
        return WorktreeStatus.CLEAN
    return WorktreeStatus.DIRTY


def is_git_ignored(cwd: Path | str, target_path: str) -> bool:
    """Return True if target_path is ignored by git in cwd, False otherwise.

    Note: Returns False both when the path is not ignored (exit code 1) and when
    cwd is not inside a git repository or git fails (e.g. exit code 128).
    """
    try:
        res = run_git(["check-ignore", "-q", target_path], cwd=cwd, check=False)
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class RemoteRefReadError(RemoteBranchReadError):
    """The remote ref could not be read (distinct from absent)."""


def _validate_blob_filename(filename: str) -> str:
    if (
        not isinstance(filename, str)
        or not filename
        or filename in (".", "..")
        or any(ch in filename for ch in ("/", "\\", "\n", "\r", "\t", "\0"))
    ):
        raise ValueError(f"Invalid blob filename: {filename!r}")
    return filename


def _validate_remote_name(remote: str) -> str:
    if (
        not isinstance(remote, str)
        or not remote
        or remote.startswith("-")
        or any(ch.isspace() for ch in remote)
    ):
        raise ValueError(f"Invalid remote name: {remote!r}")
    return remote


def _checked_sha(raw: str, label: str) -> str:
    sha = raw.strip().lower()
    if not _COMMIT_SHA_PATTERN.fullmatch(sha):
        raise RuntimeError(f"Unexpected {label} SHA: {sha!r}")
    return sha


def create_orphan_blob_commit(
    repository_root: str | Path,
    *,
    filename: str,
    content: str,
    message: str,
) -> str:
    """Create a parentless orphan commit containing a single blob without touching refs."""
    safe_filename = _validate_blob_filename(filename)
    blob_res = run_git(
        ["hash-object", "-w", "--stdin"], cwd=repository_root, input_text=content
    )
    blob_sha = _checked_sha(blob_res.stdout, "blob")
    tree_res = run_git(
        ["mktree", "-z"],
        cwd=repository_root,
        input_text=f"100644 blob {blob_sha}\t{safe_filename}\0",
    )
    tree_sha = _checked_sha(tree_res.stdout, "tree")
    commit_env = get_clean_git_env(
        {
            "GIT_AUTHOR_NAME": "orchestune",
            "GIT_AUTHOR_EMAIL": "orchestune@local",
            "GIT_COMMITTER_NAME": "orchestune",
            "GIT_COMMITTER_EMAIL": "orchestune@local",
        }
    )
    commit_res = run_git(
        ["commit-tree", tree_sha, "-m", message], cwd=repository_root, env=commit_env
    )
    return _checked_sha(commit_res.stdout, "commit")


def list_remote_refs(
    repository_root: str | Path,
    prefix: str,
    *,
    remote: str = "origin",
) -> dict[str, str]:
    """List remote refs matching `prefix*` as `{ref: commit_sha}`."""
    safe_remote = _validate_remote_name(remote)
    if not isinstance(prefix, str) or not prefix.startswith("refs/"):
        raise ValueError(f"Invalid ref prefix: {prefix!r}")
    validate_ref_name(prefix.rstrip("/") if prefix.endswith("/") else prefix)
    try:
        result = run_git(
            ["ls-remote", safe_remote, f"{prefix}*"],
            cwd=repository_root,
            check=False,
        )
    except OSError as error:
        raise RemoteRefReadError(str(error)) from error
    if result.returncode != 0:
        detail = result.stderr.strip() or f"git ls-remote exited {result.returncode}"
        raise RemoteRefReadError(detail)

    refs: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 1)
        if len(parts) != 2:
            raise RemoteRefReadError(f"Unexpected ls-remote line: {line!r}")
        sha, ref = parts[0].strip(), parts[1].strip()
        if not _COMMIT_SHA_PATTERN.fullmatch(sha):
            raise RemoteRefReadError(f"Unexpected ls-remote SHA: {sha!r}")
        refs[ref] = sha.lower()
    return refs


def list_remote_parent_branch_numbers(
    repository_root: str | Path, *, remote: str = "origin"
) -> frozenset[int]:
    """Read canonical parent heads, using local refs only without the remote."""
    prefix = "refs/heads/parent/issue-"
    try:
        remotes = run_git(
            ["remote"],
            cwd=repository_root,
            check=False,
            env=get_clean_git_env({"LC_ALL": "C"}),
        )
        if remotes.returncode:
            if remotes.stderr.startswith("fatal: not a git repository ("):
                return frozenset()
            raise RemoteRefReadError("Failed to list Git remotes")
        if remote in remotes.stdout.splitlines():
            refs: Sequence[str] = list(
                list_remote_refs(repository_root, prefix, remote=remote)
            )
        else:
            local = run_git(
                ["for-each-ref", "--format=%(refname)", prefix + "*"],
                cwd=repository_root,
                check=False,
            )
            if local.returncode:
                raise RemoteRefReadError("Failed to list local parent branches")
            refs = local.stdout.splitlines()
    except (OSError, subprocess.SubprocessError) as exc:
        raise RemoteRefReadError("Failed to inspect parent branches") from exc
    return frozenset(
        int(m[1])
        for ref in refs
        if (m := re.fullmatch(r"refs/heads/parent/issue-([1-9][0-9]*)", ref))
    )


def find_missing_local_commits(
    repository_root: str | Path,
    commit_shas: Sequence[str],
) -> set[str]:
    """Return the subset of `commit_shas` missing from the local object DB."""
    if not commit_shas:
        return set()
    normalized: list[str] = []
    for sha in commit_shas:
        if not _COMMIT_SHA_PATTERN.fullmatch(sha):
            raise ValueError(f"Invalid commit SHA: {sha!r}")
        normalized.append(sha.lower())
    unique_shas = list(dict.fromkeys(normalized))
    try:
        res = run_git(
            ["cat-file", "--batch-check=%(objectname) %(objecttype)"],
            cwd=repository_root,
            input_text="\n".join(unique_shas) + "\n",
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return set(unique_shas)
    if res.returncode != 0:
        return set(unique_shas)
    present = {
        parts[0].lower()
        for line in res.stdout.splitlines()
        if len(parts := line.split()) >= 2 and parts[1] != "missing"
    }
    return set(unique_shas) - present


def fetch_remote_refs_batch(
    repository_root: str | Path,
    refs: Sequence[str],
    *,
    remote: str = "origin",
) -> bool:
    """Fetch multiple refs in a single git invocation without writing FETCH_HEAD."""
    if not refs:
        return True
    safe_remote = _validate_remote_name(remote)
    safe_refs = [validate_ref_name(ref) for ref in refs]
    res = run_git(
        ["fetch", "--no-tags", "--no-write-fetch-head", safe_remote, *safe_refs],
        cwd=repository_root,
        check=False,
    )
    return res.returncode == 0


def read_commit_blob(
    repository_root: str | Path,
    commit_sha: str,
    filename: str,
) -> str:
    """Read `commit_sha:filename` from local git object storage."""
    safe_filename = _validate_blob_filename(filename)
    if not _COMMIT_SHA_PATTERN.fullmatch(commit_sha):
        raise ValueError(f"Invalid commit SHA: {commit_sha!r}")
    return run_git(
        ["show", f"{commit_sha.lower()}:{safe_filename}"],
        cwd=repository_root,
    ).stdout


def fetch_remote_ref_blob(
    repository_root: str | Path,
    ref: str,
    commit_sha: str,
    filename: str,
    *,
    remote: str = "origin",
) -> str:
    """Fetch `ref` without creating local branch refs and read `commit_sha:filename`."""
    safe_remote = _validate_remote_name(remote)
    safe_ref = validate_ref_name(ref)
    safe_filename = _validate_blob_filename(filename)
    if not _COMMIT_SHA_PATTERN.fullmatch(commit_sha):
        raise ValueError(f"Invalid commit SHA: {commit_sha!r}")
    run_git(
        ["fetch", "--no-tags", "--no-write-fetch-head", safe_remote, safe_ref],
        cwd=repository_root,
    )
    result = run_git(
        ["show", f"{commit_sha.lower()}:{safe_filename}"],
        cwd=repository_root,
    )
    return result.stdout


def _is_cas_conflict_detail(lower_detail: str) -> bool:
    return any(
        marker in lower_detail
        for marker in (
            "stale info",
            "[remote rejected] (incorrect old value provided)",
            "[rejected]",
            "cannot lock ref",
            "reference already exists",
            "failed to lock",
        )
    ) or ("is at " in lower_detail and "but expected" in lower_detail)


def push_remote_ref_cas(
    repository_root: str | Path,
    *,
    ref: str,
    commit_sha: str | None,
    expected_sha: str | None,
    remote: str = "origin",
) -> tuple[str, str]:
    """Atomically create, update, or delete a remote ref using `--force-with-lease`."""
    safe_remote = _validate_remote_name(remote)
    safe_ref = validate_ref_name(ref)
    if commit_sha is not None and not _COMMIT_SHA_PATTERN.fullmatch(commit_sha):
        raise ValueError(f"Invalid commit SHA: {commit_sha!r}")
    if expected_sha is not None and not _COMMIT_SHA_PATTERN.fullmatch(expected_sha):
        raise ValueError(f"Invalid expected SHA: {expected_sha!r}")

    expected_arg = "" if expected_sha is None else expected_sha.lower()
    refspec = (
        f":{safe_ref}" if commit_sha is None else f"{commit_sha.lower()}:{safe_ref}"
    )
    try:
        run_git(
            [
                "push",
                "--porcelain",
                f"--force-with-lease={safe_ref}:{expected_arg}",
                safe_remote,
                refspec,
            ],
            cwd=repository_root,
        )
    except (subprocess.CalledProcessError, OSError) as error:
        raw_detail = _git_error_detail(error)
        lower_detail = raw_detail.lower()
        if _is_cas_conflict_detail(lower_detail):
            return ("conflict", raw_detail)
        if "remote ref does not exist" in lower_detail:
            return ("already_absent", raw_detail)
        if "[remote rejected]" in lower_detail:
            return ("denied", raw_detail)
        return ("failed", raw_detail)
    return ("ok", "")
