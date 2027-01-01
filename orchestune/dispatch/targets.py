"""#181/#215: タスクの実ディスパッチ先を切り替え可能にするStrategyクラス群。

`DispatchTarget`を実装するクラスを差し替えるだけで、ディスパッチャーが
「何に対してタスクを実行させるか」（ローカルsubprocess・Claude Codeクラウドルーチン等）
を変更できる。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from orchestune.context.compose import (
    append_cloud_context,
    fit_local_context,
    local_context_document,
    local_prompt_reference,
)
from orchestune.context.contracts import LaunchContext
from orchestune.dispatch.local_semantic_fix import launch_local_semantic_fix
from orchestune.dispatch.reviewer import (
    ReviewerBot,
    ReviewerBotSetting,
    resolve_reviewer_bot,
    reviewer_for_installed_vendors,
)
from orchestune.forge import Forge
from orchestune.infra.detached_process import (
    DetachedProcessStarter,
    start_detached_process,
)
from orchestune.infra.git_cli import run_git
from orchestune.infra.process_utils import is_process_alive
from orchestune.session_dirs import create_session_dir
from orchestune.targets.cloud_routine import (
    ROUTINE_ID_ENV_VAR as ROUTINE_ID_ENV_VAR,
)
from orchestune.targets.cloud_routine import (
    ROUTINE_TOKEN_ENV_VAR as ROUTINE_TOKEN_ENV_VAR,
)
from orchestune.targets.cloud_routine import (
    ClaudeCodeCloudRoutineDispatchTarget as ClaudeCodeCloudRoutineDispatchTarget,
)
from orchestune.targets.contracts import (
    DispatchHandle as DispatchHandle,
)
from orchestune.targets.contracts import (
    DispatchTarget as DispatchTarget,
)
from orchestune.targets.contracts import (
    ExecutionSelection,
)
from orchestune.targets.contracts import (
    LaunchCapabilities as LaunchCapabilities,
)
from orchestune.targets.support import (
    NONINTERACTIVE_DISPATCH_INSTRUCTION as NONINTERACTIVE_DISPATCH_INSTRUCTION,
)
from orchestune.targets.support import (
    BranchReachabilityError as BranchReachabilityError,
)
from orchestune.targets.support import (
    noninteractive_instruction,
    resolve_base_branch_val,
    task_pr_completion_status,
)
from orchestune.targets.usage import LocalUsageProvider
from orchestune.task_metadata import TaskMetadata

logger = logging.getLogger(__name__)


CODEX_CLOUD_ENV_VAR = "ORCHESTUNE_CODEX_CLOUD_ENV"


_CLAUDE_CLI_LOCAL_CMD_BASE = (
    'claude -p "GitHub Issue #{issue_number} を、'
    "必ず作業ブランチ `{branch_name}` で、"
    "標準開発ワークフローに従って実装してください。"
    "PR作成時は必ずベースブランチに `{base_branch}` を指定してください（`gh pr create --base {base_branch}`）。"
    f'{NONINTERACTIVE_DISPATCH_INSTRUCTION}" '
    "--permission-mode bypassPermissions "
    "--output-format stream-json "
    "--verbose"
)

_AGY_CLI_LOCAL_CMD_BASE = (
    'agy -p "GitHub Issue #{issue_number} を、'
    "必ず作業ブランチ `{branch_name}` で、"
    "標準開発ワークフローに従って実装してください。"
    "PR作成時は必ずベースブランチに `{base_branch}` を指定してください（`gh pr create --base {base_branch}`）。"
    f'{NONINTERACTIVE_DISPATCH_INSTRUCTION}" '
    "--add-dir . --dangerously-skip-permissions"
)

_CODEX_CLI_LOCAL_CMD_BASE = (
    'codex exec "GitHub Issue #{issue_number} を、'
    "必ず作業ブランチ `{branch_name}` で、"
    "標準開発ワークフローに従って実装してください。"
    "PR作成時は必ずベースブランチに `{base_branch}` を指定してください（`gh pr create --base {base_branch}`）。"
    f'{NONINTERACTIVE_DISPATCH_INSTRUCTION}" '
    "--dangerously-bypass-approvals-and-sandbox"
)

_GROK_CLI_LOCAL_CMD_BASE = (
    'grok -p "GitHub Issue #{issue_number} を、'
    "必ず作業ブランチ `{branch_name}` で、"
    "標準開発ワークフローに従って実装してください。"
    "PR作成時は必ずベースブランチに `{base_branch}` を指定してください（`gh pr create --base {base_branch}`）。"
    f'{NONINTERACTIVE_DISPATCH_INSTRUCTION}" '
    "--always-approve --no-plan --no-auto-update --output-format streaming-json"
)

_LOCAL_CMD_BASE_BY_TARGET = {
    "claude-cli": _CLAUDE_CLI_LOCAL_CMD_BASE,
    "agy-cli": _AGY_CLI_LOCAL_CMD_BASE,
    "codex-cli": _CODEX_CLI_LOCAL_CMD_BASE,
    "grok-cli": _GROK_CLI_LOCAL_CMD_BASE,
}


def _default_local_cmd_template(
    target_name: str, reviewer_bot: ReviewerBot | None
) -> str:
    return _LOCAL_CMD_BASE_BY_TARGET[target_name].replace(
        NONINTERACTIVE_DISPATCH_INSTRUCTION,
        noninteractive_instruction(reviewer_bot),
    )


CLAUDE_CLI_LOCAL_CMD_TEMPLATE = _default_local_cmd_template(
    "claude-cli", resolve_reviewer_bot("auto", "claude-cli")
)
AGY_CLI_LOCAL_CMD_TEMPLATE = _default_local_cmd_template(
    "agy-cli", resolve_reviewer_bot("auto", "agy-cli")
)
CODEX_CLI_LOCAL_CMD_TEMPLATE = _default_local_cmd_template(
    "codex-cli", resolve_reviewer_bot("auto", "codex-cli")
)
GROK_CLI_LOCAL_CMD_TEMPLATE = _default_local_cmd_template(
    "grok-cli", resolve_reviewer_bot("auto", "grok-cli")
)
_BUILTIN_LOCAL_TEMPLATES = frozenset(
    {
        CLAUDE_CLI_LOCAL_CMD_TEMPLATE,
        AGY_CLI_LOCAL_CMD_TEMPLATE,
        CODEX_CLI_LOCAL_CMD_TEMPLATE,
        GROK_CLI_LOCAL_CMD_TEMPLATE,
    }
)

LOCAL_CLI_CANDIDATES: tuple[str, ...] = ("claude", "agy", "codex", "grok")


def detect_installed_local_cli(
    *, which_fn: Callable[[str], str | None] | None = None
) -> str | None:
    """PATH上にインストールされているローカルCLIを検出する（`auto`モード用）。

    `claude`を優先し、無ければ`agy`、`codex`、`grok`の順にフォールバックする。
    いずれも見つからない場合は`None`を返す。
    """
    which = which_fn if which_fn is not None else shutil.which
    for candidate in LOCAL_CLI_CANDIDATES:
        if which(candidate) is not None:
            return candidate
    return None


def resolve_default_dispatch_target_name(env: Mapping[str, str]) -> str:
    """`--dispatch-target`未指定時、実行環境から実ディスパッチ先を自動選択する。

    GitHub Actions実行環境（`GITHUB_ACTIONS=true`）ではクラウドルーチンへ、
    それ以外（ローカル/対話実行）では`auto`（PATH上のローカルCLI自動検出。
    `claude`優先、次点`agy`、`codex`、`grok`）へディスパッチする。
    CLI未検出時・資格情報未設定時のフォールバックは`build_dispatch_target`側の
    既存ロジックに委ねる。
    """
    if env.get("GITHUB_ACTIONS") == "true":
        return "cloud-routine"
    return "auto"


def default_dry_run_command_builder(
    task: TaskMetadata, worktree_path: Path
) -> list[str]:
    return ["true"]


def _is_pid_alive(pid: int | None) -> bool:
    return is_process_alive(pid)


def _local_cli_name(command: list[str]) -> str | None:
    """Return the supported CLI executable without inspecting prompt text."""
    if not command:
        return None
    executable = Path(command[0]).name.lower().removesuffix(".exe")
    if executable in LOCAL_CLI_CANDIDATES:
        return executable
    return None


def _format_local_cmd(
    local_cmd: str,
    task: TaskMetadata,
    branch_name: str,
    worktree_path: Path,
    model: str | None,
    reasoning_effort: str | None,
    profile_name: str,
    reviewer_bot: ReviewerBot | None = None,
    base_branch: str | None = None,
) -> list[str]:
    base_branch_val = resolve_base_branch_val(base_branch)
    formatted_cmd = local_cmd.format(
        issue_number=task.issue_number,
        subtask_id=task.subtask_id or "",
        branch_name=branch_name,
        worktree_path=str(worktree_path).replace("\\", "\\\\"),
        model=model or "",
        reasoning_effort=reasoning_effort or "",
        profile=profile_name,
        reviewer_bot=reviewer_bot or "",
        base_branch=base_branch_val,
    )
    cmd = shlex.split(formatted_cmd)
    cli_name = _local_cli_name(cmd)

    if "{model}" not in local_cmd and model:
        if cli_name is not None:
            cmd.extend(["--model", model])

    if "{reasoning_effort}" not in local_cmd and reasoning_effort:
        if cli_name == "codex":
            cmd.extend(["-c", f"model_reasoning_effort={reasoning_effort}"])
        elif cli_name == "claude":
            cmd.extend(["--effort", reasoning_effort])
        elif cli_name == "grok":
            # 受理値が非公開のため列挙検証せず、そのままGrok CLIへ渡す。
            cmd.extend(["--effort", reasoning_effort])
        elif cli_name == "agy":
            logger.warning(
                "Target %r does not support reasoning_effort %r; skipping setting",
                f"{cli_name}-cli",
                reasoning_effort,
            )
    return cmd


def _is_builtin_local_cmd(
    local_cmd: str | None,
    target_name: str | None,
    reviewer_bot: ReviewerBot | None,
) -> bool:
    if not isinstance(local_cmd, str):
        return False
    if local_cmd in _BUILTIN_LOCAL_TEMPLATES:
        return True
    if isinstance(target_name, str) and target_name in _LOCAL_CMD_BASE_BY_TARGET:
        return local_cmd == _default_local_cmd_template(target_name, reviewer_bot)
    return False


def _write_context_file(
    worktree_path: Path,
    issue_number: int,
    launch_context: object | None,
    *,
    include_intro: bool = False,
) -> str | None:
    if not isinstance(launch_context, LaunchContext):
        return None
    if launch_context.context_status == "unavailable" or launch_context.tier1 is None:
        return None
    session_dir = create_session_dir(
        "context", str(issue_number), project_dir=worktree_path
    )
    path = session_dir / "context.json"
    relative = path.relative_to(worktree_path).as_posix()
    intro_bytes = (
        len(local_prompt_reference(relative).encode("utf-8")) if include_intro else 0
    )
    fitted = fit_local_context(launch_context, intro_bytes=intro_bytes)
    path.write_text(
        json.dumps(local_context_document(fitted), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return relative


def _append_context_reference(cmd: list[str], relative: str) -> list[str]:
    note = local_prompt_reference(relative)
    updated = list(cmd)
    for index, arg in enumerate(updated):
        if "GitHub Issue #" in arg:
            updated[index] = f"{arg}{note}"
            return updated
    return updated


class LocalLaunchRefusedError(RuntimeError):
    """Raised before spawning any process when local launch preconditions are unmet."""


class LocalProcessDispatchTarget(LocalUsageProvider, DispatchTarget):
    """ローカルマシン上のサブプロセスとしてエージェントを起動する戦略。

    デフォルト（dry runモード）では何も実行しない`default_dry_run_command_builder`を使う。
    `local_cmd`が指定された場合は、テンプレート文字列からコマンドを生成して実行する。
    """

    def __init__(
        self,
        command_builder: Callable[
            [TaskMetadata, Path], list[str]
        ] = default_dry_run_command_builder,
        log_dir: str | Path = Path("logs"),
        local_cmd: str | None = None,
        reviewer_bot: ReviewerBot | None = None,
        target_name: str | None = None,
        *,
        start_process: DetachedProcessStarter = start_detached_process,
        preview: bool = False,
        requires_unsafe_opt_in: bool = False,
    ):
        super().__init__(log_dir=log_dir)
        self._command_builder = command_builder
        self._local_cmd = local_cmd
        self._reviewer_bot = reviewer_bot
        self.target_name = target_name
        self._start_process = start_process
        self.preview = preview
        self.requires_unsafe_opt_in = requires_unsafe_opt_in

    @property
    def local_cmd(self) -> str | None:
        return self._local_cmd

    @property
    def reviewer_bot(self) -> ReviewerBot | None:
        return self._reviewer_bot

    def _refuse_preview_launch(self) -> None:
        if self.preview:
            raise LocalLaunchRefusedError("preview does not launch local CLI agents")

    def _refuse_unsafe_opt_in_launch(self) -> None:
        if self.requires_unsafe_opt_in:
            raise LocalLaunchRefusedError(
                "--allow-unsafe-agent-execution is required to launch local CLI agents"
            )

    @property
    def semantic_fix_custom_local_cmd(self) -> str | None:
        """Return a user command, or None when this target uses a built-in preset."""
        local_cmd = self._local_cmd
        target_name = self.target_name
        if (
            isinstance(target_name, str)
            and target_name in _LOCAL_CMD_BASE_BY_TARGET
            and (
                local_cmd is None
                or local_cmd
                == _default_local_cmd_template(target_name, self._reviewer_bot)
            )
        ):
            return None
        return local_cmd

    @property
    def start_process(self) -> DetachedProcessStarter:
        return self._start_process

    def _resolve_command(
        self,
        task: TaskMetadata,
        branch_name: str,
        worktree_path: Path,
        execution_selection: ExecutionSelection | None,
        base_branch: str | None,
        launch_context: object | None = None,
    ) -> list[str]:
        if not self._local_cmd:
            return self._command_builder(task, worktree_path)
        append_intro = (
            "{context_json}" not in self._local_cmd
            and _is_builtin_local_cmd(
                self._local_cmd, self.target_name, self._reviewer_bot
            )
        )
        relative = _write_context_file(
            worktree_path,
            task.issue_number,
            launch_context,
            include_intro=append_intro,
        )
        template = self._local_cmd
        if "{context_json}" in template:
            template = template.replace("{context_json}", relative or "")
        cmd = _format_local_cmd(
            template,
            task,
            branch_name,
            worktree_path,
            execution_selection.model if execution_selection else None,
            execution_selection.reasoning_effort if execution_selection else None,
            execution_selection.profile
            if execution_selection
            else (task.execution_profile or ""),
            self._reviewer_bot,
            base_branch=base_branch,
        )
        if relative and append_intro:
            return _append_context_reference(cmd, relative)
        return cmd

    def launch(
        self,
        task: TaskMetadata,
        branch_name: str,
        worktree_path: Path,
        *,
        force_push: bool = False,
        execution_selection: ExecutionSelection | None = None,
        base_branch: str | None = None,
        launch_context: object | None = None,
    ) -> DispatchHandle:
        self._refuse_preview_launch()
        self.log_dir.mkdir(parents=True, exist_ok=True)
        cmd = self._resolve_command(
            task,
            branch_name,
            worktree_path,
            execution_selection,
            base_branch,
            launch_context,
        )
        slug = branch_name.replace("/", "-")
        log_path = self.log_dir / f"{slug}.log"
        proc = self._start_process(
            cmd,
            cwd=worktree_path,
            log_path=log_path,
        )
        return DispatchHandle(
            pid=proc.pid,
            branch_name=branch_name,
            target_name=self.target_name,
            log_path=str(proc.log_path),
            log_offset=proc.log_offset,
        )

    def is_complete(self, handle: DispatchHandle, forge: Forge | None = None) -> bool:
        return not _is_pid_alive(handle.pid)

    def launch_semantic_fix(
        self,
        operation_id: str,
        prompt: str,
        expected_head_sha: str | None = None,
        worktree_root: Path | None = None,
        repo_root: Path | None = None,
        *,
        parent_issue_number: int | None = None,
        pr_number: int | None = None,
        attempt_id: str | None = None,
    ) -> DispatchHandle | None:
        self._refuse_preview_launch()
        self._refuse_unsafe_opt_in_launch()
        extra: dict[str, Any] = {}
        if parent_issue_number is not None:
            extra["parent_issue_number"] = parent_issue_number
        if pr_number is not None:
            extra["pr_number"] = pr_number
        if attempt_id is not None:
            extra["attempt_id"] = attempt_id
        return launch_local_semantic_fix(
            target=self,
            operation_id=operation_id,
            prompt=prompt,
            expected_head_sha=expected_head_sha,
            worktree_root=worktree_root,
            repo_root=repo_root,
            **extra,
        )


_CODEX_TASK_URL_RE = re.compile(r"https?://[^\s]+/tasks/([a-zA-Z0-9_-]+)")
_CODEX_TASK_ID_RE = re.compile(r"\b(task_[a-zA-Z0-9_-]+)\b")
_CODEX_CLOUD_TERMINAL_FAILED_STATUSES: frozenset[str] = frozenset(
    {"failed", "cancelled", "canceled", "error"}
)
# 成功した終端状態。codex CLI（rust-v0.159.3, codex-rs/cloud-tasks-client
# `map_status`）はbackendのturn状態`completed`を`ready`へ、`failed`/`cancelled`を
# `error`へ写し、未知の状態は`pending`へ倒す。`applied`は`ready`の差分を
# ローカルへ適用した後の状態で、クラウド側の実行は終わっている。
_CODEX_CLOUD_TERMINAL_SUCCESS_STATUSES: frozenset[str] = frozenset({"ready", "applied"})
# 今後コードを実行し得る状態。未確認の語彙は推測で分類せず
# `unknown`として枠を保持する。
_CODEX_CLOUD_RUNNING_STATUSES: frozenset[str] = frozenset(
    {"pending", "queued", "running", "in_progress", "in-progress"}
)


def _parse_codex_cloud_exec_output(output: str) -> tuple[str | None, str | None]:
    """codex cloud exec の出力から実タスク ID / URL を抽出する。"""
    url_match = _CODEX_TASK_URL_RE.search(output)
    if url_match:
        return url_match.group(1), url_match.group(0)
    id_match = _CODEX_TASK_ID_RE.search(output)
    if id_match:
        return id_match.group(1), None
    return None, None


def _fetch_codex_cloud_page(
    environment_id: str, cursor: str | None
) -> tuple[list[Any], str | None, bool]:
    cmd = ["codex", "cloud", "list", "--env", environment_id, "--json"]
    if cursor:
        cmd.extend(["--cursor", cursor])
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=30,
        )
        if proc.returncode != 0:
            return [], None, False
        data = json.loads(proc.stdout)
        items: list[Any] = []
        next_cursor: str | None = None
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            raw_items = data.get("items") or data.get("tasks")
            if isinstance(raw_items, list):
                items = raw_items
            raw_cursor = data.get("cursor")
            if isinstance(raw_cursor, str) and raw_cursor.strip():
                next_cursor = raw_cursor.strip()
        return items, next_cursor, True
    except Exception:  # noqa: BLE001 - boundary: cloud API failures return unknown status, never inferred completion
        return [], None, False


@dataclass
class _CloudStatusSearch:
    statuses: dict[str, str | None] = field(default_factory=dict)
    cursor: str | None = None
    fetched: set[str | None] = field(default_factory=set)

    def lookup(self, environment_id: str, task_id: str) -> str | None:
        # None is both the first cursor and the end marker after page one.
        while task_id not in self.statuses and self.cursor not in self.fetched:
            items, next_cursor, success = _fetch_codex_cloud_page(
                environment_id, self.cursor
            )
            if not success:
                return None
            self.fetched.add(self.cursor)
            self.cursor = next_cursor
            for item in items:
                if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                    continue
                status = item.get("status")
                self.statuses.setdefault(
                    item["id"], str(status).lower() if status is not None else None
                )
        return self.statuses.get(task_id)


def _run_codex_cloud_exec(
    command: list[str],
    worktree_path: Path,
    log_path: Path,
) -> str:
    proc = subprocess.run(
        command,
        cwd=str(worktree_path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    combined_output = f"{proc.stdout or ''}{proc.stderr or ''}"
    with open(log_path, "a", encoding="utf-8") as log_fh:
        log_fh.write(combined_output)
    if proc.returncode != 0:
        raise subprocess.CalledProcessError(
            proc.returncode,
            command,
            output=proc.stdout,
            stderr=proc.stderr,
        )
    return combined_output


class CodexCloudDispatchTarget(DispatchTarget):
    """Codex Cloud CLIへサブタスクを非対話で投入するターゲット。

    Codex Cloudはリモートブランチをチェックアウトするため、投入前にworktreeの
    タスクブランチをoriginへpushする。投入時に実タスクID/URLを抽出し、
    Cloud実タスク状態照合とPR状態を組み合わせて完了判定を行う。
    """

    target_name = "codex-cloud"
    launch_capabilities = LaunchCapabilities(durable_attempt=True)

    def __init__(
        self,
        environment_id: str,
        log_dir: str | Path = Path("logs"),
        reviewer_bot: ReviewerBot | None = None,
    ):
        self._environment_id = environment_id
        self._searches: dict[str, _CloudStatusSearch] = defaultdict(_CloudStatusSearch)
        self._log_dir = Path(log_dir)
        self._reviewer_bot = reviewer_bot

    def _build_prompt(
        self,
        task: TaskMetadata,
        branch_name: str,
        base_branch: str | None = None,
        *,
        launch_context: object | None = None,
    ) -> str:
        footprint = ", ".join(task.footprint) if task.footprint else "(未指定)"
        base_branch_val = resolve_base_branch_val(base_branch)
        text = (
            f"GitHub Issue #{task.issue_number}"
            f"（サブタスク: {task.subtask_id or '不明'}）を"
            "標準開発ワークフローに従って実装してください。\n"
            f"作業ブランチ名は必ず `{branch_name}` としてください。\n"
            f"想定footprint: {footprint}\n"
            f"PR作成時は必ずベースブランチに `{base_branch_val}` を指定してください（`gh pr create --base {base_branch_val}`）。\n"
            f"{noninteractive_instruction(self._reviewer_bot)}\n"
        )
        return append_cloud_context(text, launch_context)

    def begin_cycle(self) -> None:
        self._searches.clear()

    def _fetch_task_status(self, task_id: str) -> str | None:
        """テスト容易性のための内部委任フック。"""
        search = self._searches[self._environment_id]
        return search.lookup(self._environment_id, task_id)

    def launch(
        self,
        task: TaskMetadata,
        branch_name: str,
        worktree_path: Path,
        *,
        force_push: bool = False,
        execution_selection: ExecutionSelection | None = None,
        base_branch: str | None = None,
        launch_context: object | None = None,
    ) -> DispatchHandle:
        push_args = ["push", "--set-upstream", "origin", branch_name]
        if force_push:
            push_args.insert(1, "--force-with-lease")
        run_git(push_args, cwd=worktree_path, check=True)
        self._log_dir.mkdir(parents=True, exist_ok=True)
        slug = branch_name.replace("/", "-")
        log_path = self._log_dir / f"{slug}.log"

        model = execution_selection.model if execution_selection else None
        reasoning_effort = (
            execution_selection.reasoning_effort if execution_selection else None
        )

        command = [
            "codex",
            "cloud",
            "exec",
            "--env",
            self._environment_id,
            "--branch",
            branch_name,
        ]
        if model:
            command.extend(["--model", model])
        if reasoning_effort:
            command.extend(["-c", f"model_reasoning_effort={reasoning_effort}"])
        prompt = self._build_prompt(
            task, branch_name, base_branch=base_branch, launch_context=launch_context
        )
        command.append(prompt)

        combined_output = _run_codex_cloud_exec(command, worktree_path, log_path)
        task_id, task_url = _parse_codex_cloud_exec_output(combined_output)
        external_id = task_id or f"codex-cloud:{branch_name}"
        return DispatchHandle(
            external_id=external_id,
            external_url=task_url,
            branch_name=branch_name,
            issue_number=task.issue_number,
        )

    def completion_status(
        self, handle: DispatchHandle, forge: Forge | None = None
    ) -> Literal["pending", "completed", "abandoned"]:
        pr_status = task_pr_completion_status(handle, forge=forge)
        if pr_status == "unknown":
            # PRの取得失敗時はCloud障害を誤ってabandoned扱いにしない
            return "pending"
        if pr_status != "pending":
            return pr_status
        if handle.external_id and not handle.external_id.startswith("codex-cloud:"):
            cloud_status = self._fetch_task_status(handle.external_id)
            if cloud_status in _CODEX_CLOUD_TERMINAL_FAILED_STATUSES:
                return "abandoned"
        return "pending"

    def execution_status(
        self, handle: DispatchHandle
    ) -> Literal["running", "stopped", "unknown"]:
        """実タスクIDでprovider状態を照合する。代替ID・照合不能は`unknown`。"""
        external_id = handle.external_id
        if not external_id or external_id.startswith("codex-cloud:"):
            return "unknown"
        try:
            cloud_status = self._fetch_task_status(external_id)
        except Exception:  # noqa: BLE001 - boundary: cloud API failures return unknown status, never inferred completion
            return "unknown"
        if cloud_status is None:
            return "unknown"
        if cloud_status in (
            _CODEX_CLOUD_TERMINAL_FAILED_STATUSES
            | _CODEX_CLOUD_TERMINAL_SUCCESS_STATUSES
        ):
            return "stopped"
        if cloud_status in _CODEX_CLOUD_RUNNING_STATUSES:
            return "running"
        return "unknown"

    def is_complete(self, handle: DispatchHandle, forge: Forge | None = None) -> bool:
        return self.completion_status(handle, forge=forge) == "completed"


@dataclass(frozen=True)
class TargetBuildConfig:
    """#476: `build_dispatch_target`の入力を集約するDTO。"""

    dispatch_target_name: str
    routine_id: str | None
    routine_token: str | None
    log_dir: str | Path
    local_cmd: str | None = None
    codex_cloud_env: str | None = None
    allow_unsafe_agent_execution: bool = False
    reviewer_bot: ReviewerBotSetting = "auto"
    # #1560: `[reviewer_by_target]` overrides of the `auto` reviewer.
    reviewer_by_target: Mapping[str, ReviewerBot] = field(default_factory=dict)
    installed_review_vendors: frozenset[str] | None = None
    preview_only: bool = field(default=False, kw_only=True)
    integrate_only: bool = field(default=False, kw_only=True)


def _unsafe_execution_error(target_name: str, auto_detected: bool) -> ValueError:
    lines = [
        f"設定エラー: `{target_name}` によるローカル無人実行は、承認やサンドボックスのバイパスを伴う完全権限実行となります。",
        "この実行を許可するには、信頼できる実行環境であることを確認の上、明示的に `--allow-unsafe-agent-execution` オプションを指定してください。",
    ]
    if auto_detected:
        cli_name = target_name.removesuffix("-cli")
        order_str = " → ".join(LOCAL_CLI_CANDIDATES)
        if cli_name in LOCAL_CLI_CANDIDATES:
            idx = LOCAL_CLI_CANDIDATES.index(cli_name)
            earlier = LOCAL_CLI_CANDIDATES[:idx]
            if earlier:
                missing_str = ", ".join(earlier)
                reason = (
                    f"`auto` は PATH 上の CLI を {order_str} の順に探し、"
                    f"`{cli_name}` を選択しました（{missing_str} は PATH にありません）。"
                )
            else:
                reason = (
                    f"`auto` は PATH 上の CLI を {order_str} の順に探し、"
                    f"`{cli_name}` を選択しました。"
                )
        else:
            reason = f"`auto` は PATH 上の CLI を検出して `{cli_name}` を選択しました。"
        lines.append(reason)
    else:
        lines.append(
            f"実行ターゲット `{target_name}` は `--dispatch-target` または `orchestune.toml` の `dispatch_target` で指定されています。"
        )
    lines.append(
        "完全権限実行を避ける場合は `--dispatch-target cloud-routine` または `codex-cloud` を、"
        "エージェントを起動しない確認のみの場合は `--dispatch-target local` を指定してください。"
    )
    return ValueError("\n".join(lines))


def _resolve_target_name(
    dispatch_target_name: str,
    allow_unsafe: bool,
    *,
    preview_only: bool = False,
    integrate_only: bool = False,
) -> str:
    is_unsafe = dispatch_target_name in {
        "claude-cli",
        "agy-cli",
        "codex-cli",
        "grok-cli",
    }
    auto_detected = False
    if dispatch_target_name == "auto":
        detected = detect_installed_local_cli()
        if detected is not None:
            dispatch_target_name = f"{detected}-cli"
            is_unsafe = True
            auto_detected = True
        else:
            print(
                "警告: PATH上にclaude/agy/codex/grokのいずれのCLIも見つかりませんでした。"
                "ローカルのダミー起動にフォールバックします。"
                "対策: 対象CLIを導入するか、--dispatch-target または orchestune.toml でターゲットを指定してください。",
                file=sys.stderr,
            )
            dispatch_target_name = "local"

    if is_unsafe and not allow_unsafe and not preview_only and not integrate_only:
        raise _unsafe_execution_error(dispatch_target_name, auto_detected=auto_detected)
    return dispatch_target_name


def _build_cloud_routine_target(
    routine_id: str | None,
    routine_token: str | None,
    reviewer_bot: ReviewerBot | None,
) -> ClaudeCodeCloudRoutineDispatchTarget | None:
    resolved_id = os.environ.get(ROUTINE_ID_ENV_VAR) or routine_id
    resolved_token = os.environ.get(ROUTINE_TOKEN_ENV_VAR) or routine_token
    if resolved_id and resolved_token:
        return ClaudeCodeCloudRoutineDispatchTarget(
            resolved_id, resolved_token, reviewer_bot=reviewer_bot
        )
    print(
        f"警告: {ROUTINE_ID_ENV_VAR}/{ROUTINE_TOKEN_ENV_VAR}"
        "が未設定のため、クラウドルーチンへのディスパッチはできません。"
        "ローカルのダミー起動にフォールバックします。"
        "対策: 環境変数または orchestune.toml を設定するか、--dispatch-target で別ターゲットを指定してください。",
        file=sys.stderr,
    )
    return None


def _build_codex_cloud_target(
    codex_cloud_env: str | None,
    log_dir: str | Path,
    reviewer_bot: ReviewerBot | None,
) -> CodexCloudDispatchTarget | None:
    resolved_env = os.environ.get(CODEX_CLOUD_ENV_VAR) or codex_cloud_env
    if resolved_env:
        return CodexCloudDispatchTarget(
            resolved_env, log_dir=log_dir, reviewer_bot=reviewer_bot
        )
    print(
        f"警告: {CODEX_CLOUD_ENV_VAR}が未設定のため、Codex Cloudへの"
        "ディスパッチはできません。ローカルのダミー起動にフォールバックします。"
        "対策: 環境変数または orchestune.toml に codex-cloud-env を設定するか、--dispatch-target で別ターゲットを指定してください。",
        file=sys.stderr,
    )
    return None


def _warn_unresolved_auto_reviewer(resolved_target_name: str) -> None:
    print(
        f"警告: 実行ターゲット `{resolved_target_name}` からレビュアーボットを"
        "自動選択できません。決定論的なレビュー担当が必要な場合は "
        '設定ファイルで `reviewer_bot = "claude"` または `reviewer_bot = "codex"` を指定してください。',
        file=sys.stderr,
    )


def _resolve_local_fallback_reviewer(config: TargetBuildConfig) -> ReviewerBot | None:
    reviewer_bot = reviewer_for_installed_vendors(
        config.reviewer_bot,
        "local",
        config.reviewer_by_target,
        config.installed_review_vendors,
    )
    if reviewer_bot is None and config.local_cmd is not None:
        _warn_unresolved_auto_reviewer("local")
    return reviewer_bot


def _configured_reviewer(
    config: TargetBuildConfig, target_name: str, *, announce: bool = False
) -> ReviewerBot | None:
    reviewer_bot = reviewer_for_installed_vendors(
        config.reviewer_bot,
        target_name,
        config.reviewer_by_target,
        config.installed_review_vendors,
    )
    if announce and reviewer_bot != resolve_reviewer_bot(
        config.reviewer_bot, target_name, config.reviewer_by_target
    ):
        print(
            f"Reviewer auto selected {reviewer_bot}: only that review CLI is on PATH.",
            file=sys.stderr,
        )
    return reviewer_bot


def _build_dispatch_target(config: TargetBuildConfig) -> DispatchTarget:
    target_name = _resolve_target_name(
        config.dispatch_target_name,
        config.allow_unsafe_agent_execution,
        preview_only=config.preview_only,
        integrate_only=config.integrate_only,
    )
    reviewer_bot = _configured_reviewer(config, target_name)
    auto_dummy_fallback = (
        config.dispatch_target_name == "auto"
        and target_name == "local"
        and config.local_cmd is None
    )
    if reviewer_bot is None and not auto_dummy_fallback:
        _warn_unresolved_auto_reviewer(target_name)
    if target_name == "cloud-routine":
        cloud_target = _build_cloud_routine_target(
            config.routine_id, config.routine_token, reviewer_bot
        )
        if cloud_target is not None:
            return cloud_target
        reviewer_bot = _resolve_local_fallback_reviewer(config)
    elif target_name == "codex-cloud":
        codex_target = _build_codex_cloud_target(
            config.codex_cloud_env, config.log_dir, reviewer_bot
        )
        if codex_target is not None:
            return codex_target
        reviewer_bot = _resolve_local_fallback_reviewer(config)

    elif target_name in _LOCAL_CMD_BASE_BY_TARGET:
        return LocalProcessDispatchTarget(
            log_dir=config.log_dir,
            local_cmd=config.local_cmd
            or _default_local_cmd_template(target_name, reviewer_bot),
            reviewer_bot=reviewer_bot,
            target_name=target_name,
            preview=config.preview_only,
            requires_unsafe_opt_in=not config.allow_unsafe_agent_execution,
        )
    return LocalProcessDispatchTarget(
        log_dir=config.log_dir,
        local_cmd=config.local_cmd,
        reviewer_bot=reviewer_bot,
        target_name="local",
    )


def build_dispatch_target(config: TargetBuildConfig) -> DispatchTarget:
    target = _build_dispatch_target(config)
    _configured_reviewer(config, target.target_name or "local", announce=True)
    return target
