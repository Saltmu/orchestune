"""Interactive wizard state machine and prompt loop."""

from __future__ import annotations

import os
import shlex
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from orchestune.config_wizard.ci_candidates import suggest_ci_commands
from orchestune.config_wizard.document import ConfigDocument
from orchestune.config_wizard.questions import (
    ADVANCED_CATEGORIES,
    ADVANCED_QUESTIONS,
    BASIC_QUESTIONS,
    RECOMMENDED_RUNTIME_PATHS,
    QuestionSpec,
)
from orchestune.config_wizard.storage import (
    SaveReceipt,
    save_config_document,
)
from orchestune.config_wizard.validation import (
    diagnose_existing_document,
    validate_candidate_document,
)
from orchestune.dispatch.reviewer import (
    resolve_reviewer_bot,
    reviewer_for_installed_vendors,
)
from orchestune.dispatch.targets import (
    detect_installed_local_cli,
    resolve_default_dispatch_target_name,
)
from orchestune.infra.process_utils import platform_ci_script_relative


class PromptPort:
    """Protocol / base interface for interacting with the user."""

    def prompt_text(
        self, message: str, default: str | None = None, allow_empty: bool = True
    ) -> str | None:
        raise NotImplementedError

    def prompt_choice(
        self,
        message: str,
        choices: list[str],
        default: str | None = None,
        allow_empty: bool = True,
    ) -> str | None:
        raise NotImplementedError

    def prompt_integer(
        self,
        message: str,
        default: int | None = None,
        min_val: int | None = None,
        max_val: int | None = None,
        allow_empty: bool = True,
    ) -> int | None:
        raise NotImplementedError

    def prompt_array(
        self, message: str, current: list[str] | None = None
    ) -> list[str] | None:
        raise NotImplementedError

    def prompt_confirm(self, message: str, default: bool = False) -> bool:
        raise NotImplementedError

    def display_message(self, msg: str) -> None:
        raise NotImplementedError

    def display_diff(self, diff_str: str) -> None:
        raise NotImplementedError


@dataclass(frozen=True)
class WizardResult:
    status: Literal["saved", "cancelled", "unchanged"]
    receipt: SaveReceipt | None = None
    message: str = ""


def _ask_single_question(
    q: QuestionSpec,
    current_val: Any,
    prompt: PromptPort,
    *,
    inherited_val: Any = None,
) -> Any:
    """Ask a single question and return the new value, or current_val if kept."""
    default_code = q.get_code_default()
    effective_val = current_val if current_val is not None else inherited_val
    if current_val is not None:
        hint = f" [現在値: {current_val}]"
    elif inherited_val is not None:
        hint = f" [継承値(pyproject.toml): {inherited_val}]"
    elif default_code is not None:
        hint = f" [既定値: {default_code}]"
    else:
        hint = ""

    msg = f"{q.label}{hint}\n  {q.help_text}"

    if q.input_kind == "choice":
        assert q.choices is not None
        dflt_str = str(effective_val) if effective_val is not None else None
        return prompt.prompt_choice(
            msg, q.choices, default=dflt_str, allow_empty=q.allow_unset
        )

    if q.input_kind == "integer":
        dflt_int = (
            int(effective_val)
            if effective_val is not None
            else (default_code if not q.allow_unset else None)
        )
        return prompt.prompt_integer(
            msg,
            default=dflt_int,
            min_val=q.min_value,
            max_val=q.max_value,
            allow_empty=q.allow_unset,
        )

    if q.input_kind == "text":
        dflt_str = str(effective_val) if effective_val is not None else None
        return prompt.prompt_text(msg, default=dflt_str, allow_empty=q.allow_unset)

    if q.input_kind == "boolean":
        dflt_bool = (
            bool(effective_val)
            if effective_val is not None
            else (bool(default_code) if default_code is not None else False)
        )
        return prompt.prompt_confirm(msg, default=dflt_bool)

    return effective_val


def _apply_question_answer(
    doc: ConfigDocument,
    q: QuestionSpec,
    curr: Any,
    inherited: Any,
    new_val: Any,
    *,
    inherited_display: Any = None,
) -> None:
    if curr is None and inherited is not None:
        expected = inherited_display if inherited_display is not None else inherited
        if new_val == expected:
            return
        if new_val is not None:
            doc.set_value(q.key, new_val)
        return
    if new_val is not None:
        doc.set_value(q.key, new_val)
    elif curr is not None and new_val is None and q.allow_unset:
        doc.delete_value(q.key)


def _reviewer_suggestion(doc: ConfigDocument, prompt: PromptPort) -> str | None:
    target = doc.get_effective_value("dispatch-target")
    if target is None:
        target = resolve_default_dispatch_target_name(os.environ)
    if target == "auto":
        cli = detect_installed_local_cli(which_fn=shutil.which)
        target = f"{cli}-cli" if cli else "local"
    installed = frozenset(name for name in ("claude", "codex") if shutil.which(name))
    overrides = doc.get_effective_value("reviewer_by_target") or {}
    reviewer = reviewer_for_installed_vendors("auto", target, overrides, installed)
    if reviewer != resolve_reviewer_bot("auto", target, overrides):
        prompt.display_message(
            f"PATH 上のレビュー用 CLI は {reviewer} のみのため、auto は {reviewer} を選びます。"
        )
        return reviewer
    return None


def _run_basic_questions(doc: ConfigDocument, prompt: PromptPort) -> None:
    for q in BASIC_QUESTIONS:
        curr = doc.get_value(q.key)
        inherited = doc.get_inherited_value(q.key)
        suggested = curr
        inherited_display = inherited
        if q.key == "ci-command":
            if isinstance(curr, list):
                suggested = shlex.join(curr)
            if isinstance(inherited, list):
                inherited_display = shlex.join(inherited)
            candidates = suggest_ci_commands(doc.target_path.parent)
            if curr is None and inherited is None and candidates:
                suggested = candidates[0]
            if not (doc.target_path.parent / platform_ci_script_relative()).is_file():
                prompt.display_message(
                    "ci-command が空のままだと、apply の dispatch は終了コード 2 で停止します。"
                )
        if q.key == "reviewer-bot":
            reviewer = _reviewer_suggestion(doc, prompt)
            if curr is None and inherited is None:
                suggested = reviewer
        new_val = _ask_single_question(
            q, suggested, prompt, inherited_val=inherited_display
        )
        if q.key == "ci-command" and isinstance(curr, list) and new_val == suggested:
            new_val = curr
        _apply_question_answer(
            doc, q, curr, inherited, new_val, inherited_display=inherited_display
        )


def _handle_preview_and_save(
    doc: ConfigDocument, prompt: PromptPort, mode: Literal["init", "edit"]
) -> WizardResult | None:
    candidate_str = doc.to_toml_string()
    ok, errors = validate_candidate_document(
        candidate_str,
        base_data=doc.inherited_values or None,
    )
    if not ok:
        prompt.display_message("\n[エラー] 設定検証に失敗しました。修正が必要です:")
        for err in errors:
            prompt.display_message(f" - {err}")
        return None

    if (
        mode == "edit"
        and doc.snapshot.raw_bytes is not None
        and candidate_str.encode("utf-8") == doc.snapshot.raw_bytes
    ):
        prompt.display_message("変更はありませんでした。")
        return WizardResult(status="unchanged")

    prompt.display_message("\n--- 設定差分プレビュー ---")
    diff = doc.generate_diff(candidate_str)
    if diff:
        prompt.display_diff(diff)
    else:
        prompt.display_message("(新規作成)")
        prompt.display_diff(candidate_str)

    confirm_choice = prompt.prompt_choice(
        "保存しますか？",
        choices=["save", "edit", "cancel"],
        default="cancel",
    )

    if confirm_choice == "save":
        receipt = save_config_document(
            doc.target_path,
            doc.snapshot,
            candidate_str.encode("utf-8"),
            mode=mode,
        )
        prompt.display_message("設定を保存しました。")
        if receipt.backup_path:
            prompt.display_message(f"バックアップ: {receipt.backup_path}")
        return WizardResult(status="saved", receipt=receipt)
    if confirm_choice == "edit":
        return None

    prompt.display_message("取消。設定は保存していません")
    return WizardResult(status="cancelled")


def _wizard_action_loop(
    doc: ConfigDocument,
    prompt: PromptPort,
    mode: Literal["init", "edit"],
) -> WizardResult:
    while True:
        prompt.display_message("\n--- メインメニュー ---")
        action = prompt.prompt_choice(
            "次の操作を選択してください:",
            choices=["preview", "advanced", "basic", "cancel"],
            default="preview",
        )
        if action in ("cancel", None):
            prompt.display_message("取消。設定は保存していません")
            return WizardResult(status="cancelled")

        if action == "basic":
            prompt.display_message("\n--- 基本設定の再編集 ---")
            _run_basic_questions(doc, prompt)
        elif action == "advanced":
            _run_advanced_menu(doc, prompt)
        elif action == "preview":
            res = _handle_preview_and_save(doc, prompt, mode)
            if res is not None:
                return res


def _display_wizard_intro(
    doc: ConfigDocument,
    project_dir: Path,
    mode: Literal["init", "edit"],
    prompt: PromptPort,
) -> None:
    prompt.display_message("=== Orchestune 設定ウィザード ===")
    prompt.display_message(f"対象プロジェクト: {project_dir}")
    prompt.display_message(f"保存先: {doc.target_path}")

    if doc.source_type == "pyproject.toml":
        prompt.display_message(
            "pyproject.toml の [tool.orchestune] を初期値として読み込みました。\n"
            "保存後、orchestune.toml に記載したキーが pyproject.toml 側の設定を上書きし、未記載のキーは pyproject.toml 側から継承されます。"
        )
    elif doc.source_type == "orchestune.toml":
        prompt.display_message("既存の orchestune.toml を編集します。")
        if doc.has_inherited_config:
            prompt.display_message(
                "pyproject.toml の [tool.orchestune] から継承される設定も実効値として表示・考慮します。\n"
                "orchestune.toml に未記載のキーは pyproject.toml 側の値がそのまま継承されます。"
            )

    _apply_runtime_path_defaults_or_notice(doc, mode, project_dir, prompt)


def run_config_wizard(
    mode: Literal["init", "edit"],
    project_dir: Path,
    prompt: PromptPort,
    *,
    runner: Callable[[Literal["init", "edit"], Path], WizardResult] | None = None,
) -> WizardResult:
    """Run the interactive configuration wizard."""
    if runner is not None:
        return runner(mode, project_dir)
    try:
        doc = ConfigDocument.load(project_dir, mode=mode)
    except Exception as exc:  # noqa: BLE001 - boundary: display the load failure before preserving its original exception
        prompt.display_message(f"設定の読み込みに失敗しました: {exc}")
        raise

    try:
        _display_wizard_intro(doc, project_dir, mode, prompt)

        diagnostics = diagnose_existing_document(doc.effective_data())
        if diagnostics:
            prompt.display_message("\n[警告] 既存設定に診断メッセージがあります:")
            for d in diagnostics:
                prompt.display_message(f" - {d}")

        prompt.display_message("\n--- 基本設定 ---")
        _run_basic_questions(doc, prompt)
        return _wizard_action_loop(doc, prompt, mode)
    except (KeyboardInterrupt, EOFError):
        prompt.display_message("\n取消。設定は保存していません")
        return WizardResult(status="cancelled")


def _run_advanced_menu(doc: ConfigDocument, prompt: PromptPort) -> None:
    """Sub-menu loop for advanced configuration categories."""
    while True:
        cat_choices = [cat[0] for cat in ADVANCED_CATEGORIES] + ["back"]
        prompt.display_message("\n--- 詳細設定メニュー ---")
        for code, label in ADVANCED_CATEGORIES:
            prompt.display_message(f" - {code}: {label}")

        selected = prompt.prompt_choice(
            "編集するカテゴリを選択してください:", choices=cat_choices, default="back"
        )
        if selected is None or selected == "back":
            break

        questions = ADVANCED_QUESTIONS.get(selected, [])
        for q in questions:
            curr = doc.get_value(q.key)
<<<<<<< HEAD
            new_val = _ask_single_question(q, curr, prompt)
            if new_val is not None:
                doc.set_value(q.key, new_val)
            elif curr is not None and new_val is None and q.allow_unset:
                doc.delete_value(q.key)


def _apply_runtime_path_defaults_or_notice(
    doc: ConfigDocument,
    mode: Literal["init", "edit"],
    project_dir: Path,
    prompt: PromptPort,
) -> None:
    has_existing_orchestune_toml = (project_dir / "orchestune.toml").exists()
    has_legacy_run_state = (project_dir / "run_state.json").exists()
    if mode == "init" and not has_existing_orchestune_toml and not has_legacy_run_state:
        doc.apply_default_values(RECOMMENDED_RUNTIME_PATHS)
    elif has_existing_orchestune_toml or has_legacy_run_state:
        prompt.display_message(
            "\n[案内] 既存環境のためランタイムパス設定は変更せず維持します（暗黙マイグレーションは行いません）。\n"
            ".orchestune/runtime/ 配下へ移行する場合は、以下の手順で手動移行してください:\n"
            "  1. 稼働中の dispatcher / エージェント等の制御実行者を停止する\n"
            "  2. 既存ファイル（run_state.json, events.jsonl, not_needed_review_state.json, logs/, worktrees/）を .orchestune/runtime/ 配下へ移動する\n"
            "  3. orchestune.toml の run-state-path / worktree-root / log-dir / events-log-path / not-needed-review-state-path を更新する\n"
            "  4. orchestune doctor を実行して設定と .gitignore 除外を確認する"
        )
=======
            inherited = doc.get_inherited_value(q.key)
            new_val = _ask_single_question(q, curr, prompt, inherited_val=inherited)
            _apply_question_answer(doc, q, curr, inherited, new_val)
>>>>>>> af1aa112 (fix(config): align source attribution and config_wizard with per-key merge (#2131))
