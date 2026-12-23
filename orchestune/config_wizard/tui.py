"""Textual TUI for ``orchestune config init`` and ``orchestune config edit``."""

from __future__ import annotations

import os
import shlex
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

try:
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import Horizontal, Vertical, VerticalScroll
    from textual.screen import ModalScreen
    from textual.widgets import (
        Button,
        ContentSwitcher,
        Footer,
        Header,
        Input,
        Label,
        ListItem,
        ListView,
        Select,
        Static,
        Switch,
    )

    _TEXTUAL_AVAILABLE = True
except ImportError:  # pragma: no cover - optional dependency boundary
    _TEXTUAL_AVAILABLE = False

from orchestune.config_wizard.ci_candidates import suggest_ci_commands
from orchestune.config_wizard.document import ConfigDocument
from orchestune.config_wizard.questions import (
    ADVANCED_CATEGORIES,
    ADVANCED_QUESTIONS,
    BASIC_QUESTIONS,
    RECOMMENDED_RUNTIME_PATHS,
    QuestionSpec,
)
from orchestune.config_wizard.storage import save_config_document
from orchestune.config_wizard.validation import (
    diagnose_existing_document,
    validate_candidate_document,
)
from orchestune.config_wizard.wizard import WizardResult
from orchestune.dispatch.reviewer import (
    resolve_reviewer_bot,
    reviewer_for_installed_vendors,
)
from orchestune.dispatch.targets import (
    detect_installed_local_cli,
    resolve_default_dispatch_target_name,
)
from orchestune.tui.i18n import Lang, toggle_lang
from orchestune.tui.theme import (
    CONCERT_HALL_THEME_NAME,
    build_concert_hall_theme,
    next_theme,
)

_CATEGORY_LABELS: dict[str, dict[Lang, str]] = {
    "basic": {"ja": "基本設定", "en": "Basic"},
    "timeouts": {"ja": "タイムアウト・回収", "en": "Timeouts & Reclaim"},
    "integration": {"ja": "統合処理の上限", "en": "Integration Limits"},
    "tokens": {"ja": "トークン上限", "en": "Token Limits"},
    "paths": {"ja": "保存先パス", "en": "Runtime Paths"},
    "readiness": {"ja": "事前診断設定", "en": "Readiness"},
}

_TEXT: dict[str, dict[Lang, str]] = {
    "title_init": {
        "ja": "Orchestune 設定ウィザード (init)",
        "en": "Orchestune Config Wizard (init)",
    },
    "title_edit": {
        "ja": "Orchestune 設定ウィザード (edit)",
        "en": "Orchestune Config Wizard (edit)",
    },
    "categories": {"ja": "カテゴリ", "en": "Categories"},
    "preview_save": {
        "ja": "プレビュー＆保存 (Ctrl+S)",
        "en": "Preview & Save (Ctrl+S)",
    },
    "cancel": {"ja": "キャンセル (Ctrl+Q)", "en": "Cancel (Ctrl+Q)"},
    "save": {"ja": "保存する", "en": "Save"},
    "back": {"ja": "編集に戻る", "en": "Back to Edit"},
    "discard": {"ja": "破棄して終了", "en": "Discard & Quit"},
    "preview_title": {
        "ja": "設定差分プレビュー＆保存",
        "en": "Configuration Diff Preview & Save",
    },
    "discard_title": {
        "ja": "未保存の変更があります",
        "en": "Unsaved Changes",
    },
    "discard_body": {
        "ja": "変更を保存せずに終了しますか？",
        "en": "Quit without saving your changes?",
    },
    "no_changes": {
        "ja": "変更はありません。",
        "en": "No changes detected.",
    },
    "new_file": {"ja": "(新規作成)", "en": "(New file)"},
    "validation_failed": {
        "ja": "設定検証エラー（修正してから保存してください）:",
        "en": "Validation errors (fix before saving):",
    },
    "status_ok": {"ja": "検証: OK", "en": "Validation: OK"},
    "status_errors": {"ja": "検証エラー: {n}件", "en": "Validation errors: {n}"},
    "modified_count": {"ja": "変更: {n}件", "en": "Modified: {n}"},
    "theme_switched": {"ja": "テーマ切替: {name}", "en": "Theme: {name}"},
    "lang_switched": {"ja": "言語切替: 日本語", "en": "Language: English"},
    "unset_label": {"ja": "(未設定)", "en": "(unset)"},
    "default_hint": {"ja": "既定値: {val}", "en": "Default: {val}"},
    "suggest_hint": {"ja": "候補: {val}", "en": "Suggested: {val}"},
    "err_required": {"ja": "値を入力してください。", "en": "Value is required."},
    "err_int": {"ja": "整数を入力してください。", "en": "Enter a valid integer."},
    "err_min": {
        "ja": "{val} 以上の整数を入力してください。",
        "en": "Must be >= {val}.",
    },
    "err_max": {
        "ja": "{val} 以下の整数を入力してください。",
        "en": "Must be <= {val}.",
    },
}

_APP_CSS = """
Screen {
    background: $background;
    color: $foreground;
}

#notice-banner {
    background: $panel;
    color: $warning;
    border: round $warning;
    padding: 0 1;
    margin: 0 1 1 1;
    height: auto;
}

#main-body {
    height: 1fr;
    margin: 0 1;
}

#category-pane {
    width: 30;
    background: $surface;
    border: round $panel;
    padding: 0 1;
    margin-right: 1;
}

#category-pane:focus-within {
    border: round $primary;
}

#category-title {
    color: $primary;
    text-style: bold;
    padding: 0 1;
    margin-bottom: 1;
}

#category-list {
    background: $surface;
    height: 1fr;
}

#category-list > ListItem.--highlight {
    background: $panel;
    color: $primary;
    text-style: bold;
}

#form-pane {
    width: 1fr;
    background: $surface;
    border: round $panel;
    padding: 0 1;
}

#form-pane:focus-within {
    border: round $primary;
}

.category-scroll {
    height: 1fr;
    padding: 0 1;
}

.field-card {
    background: $panel;
    border: round $surface;
    padding: 1;
    margin-bottom: 1;
    height: auto;
}

.field-card:focus-within {
    border: round $primary;
}

.field-label {
    color: $foreground;
    text-style: bold;
}

.field-help {
    color: $text-muted;
    margin-bottom: 1;
}

.field-error {
    color: $error;
    margin-top: 1;
    display: none;
}

.field-error.visible {
    display: block;
}

#action-bar {
    height: 3;
    background: $surface;
    border-top: solid $panel;
    padding: 0 2;
    align: left middle;
}

#status-summary {
    width: 1fr;
    color: $secondary;
    content-align: left middle;
}

#status-summary.has-error {
    color: $error;
}

#action-bar Button {
    margin-left: 1;
}

#modal-dialog {
    width: 84;
    max-width: 95%;
    height: auto;
    max-height: 85%;
    background: $surface;
    border: round $primary;
    padding: 1 2;
}

#modal-title {
    color: $primary;
    text-style: bold;
    margin-bottom: 1;
}

#modal-errors {
    color: $error;
    background: $panel;
    padding: 1;
    margin-bottom: 1;
    height: auto;
}

#modal-diff-scroll {
    height: 18;
    background: $panel;
    border: round $surface;
    padding: 1;
    margin-bottom: 1;
}

#modal-buttons {
    height: 3;
    align: right middle;
}

#modal-buttons Button {
    margin-left: 1;
}
"""


@dataclass(frozen=True)
class _CategoryDef:
    code: str
    questions: tuple[QuestionSpec, ...]


@dataclass
class _TuiSession:
    mode: Literal["init", "edit"]
    project_dir: Path
    doc: ConfigDocument
    notices: list[str]
    suggestions: dict[str, str]
    original_lists: dict[str, list[str]]
    initial_values: dict[str, Any]


def _t(key: str, lang: Lang, **kwargs: Any) -> str:
    template = _TEXT[key][lang]
    return template.format(**kwargs) if kwargs else template


def _category_label(code: str, lang: Lang) -> str:
    labels = _CATEGORY_LABELS.get(code)
    if labels:
        return labels[lang]
    return code


_FIELD_EN: dict[str, tuple[str, str]] = {
    "dispatch-target": (
        "Dispatch Target (dispatch-target)",
        "Execution target for agents. Auto-selected when unset (auto, local, claude-cli, agy-cli, codex-cli, grok-cli, cloud-routine, codex-cloud).",
    ),
    "ci-command": (
        "CI Command (ci-command)",
        "CI command run before task completion (e.g. pytest, ./scripts/local-ci.sh).",
    ),
    "max-concurrent": (
        "Max Concurrent Tasks (max-concurrent)",
        "Maximum concurrent tasks (integer >= 0; 0 means unlimited / scheduler default).",
    ),
    "max-launches-per-window": (
        "Max Launches per Window (max-launches-per-window)",
        "Maximum new launches per window (unset = unlimited, 0 = block new launches).",
    ),
    "window-seconds": (
        "Launch Window Seconds (window-seconds)",
        "Window duration in seconds for launch limits (integer >= 1).",
    ),
    "reviewer-bot": (
        "Reviewer Bot (reviewer-bot)",
        "Bot responsible for automatic PR reviews (unset / auto / claude / codex).",
    ),
    "skip-readiness-check": (
        "Skip Readiness Check (skip-readiness-check)",
        "Skip orchestune-readiness preflight checks for rules and CI config (default: false).",
    ),
    "task-timeout-seconds": (
        "Task Timeout Seconds",
        "Per-task timeout in seconds (integer >= 0).",
    ),
    "max-task-reclaims": (
        "Max Task Reclaims",
        "Maximum automatic reclaims after timeout (integer >= 0).",
    ),
    "early-death-window-seconds": (
        "Early Death Window Seconds",
        "Window in seconds to detect early process crashes (integer >= 0).",
    ),
    "max-early-death-retries": (
        "Max Early Death Retries",
        "Maximum retry attempts on early death (integer >= 0).",
    ),
    "early-death-backoff-seconds": (
        "Early Death Backoff Seconds",
        "Backoff wait in seconds before early-death retry (integer >= 0).",
    ),
    "not-needed-review-timeout-seconds": (
        "Not-Needed Review Timeout Seconds",
        "Timeout in seconds for not-needed review verdicts (integer >= 0).",
    ),
    "integration-dependency-timeout-seconds": (
        "Integration Dependency Timeout Seconds",
        "Timeout in seconds for integration dependency resolution (integer >= 1).",
    ),
    "integration-ci-timeout-seconds": (
        "Integration CI Timeout Seconds",
        "Timeout in seconds for integration CI execution (integer >= 1).",
    ),
    "integration-cycle-timeout-seconds": (
        "Integration Cycle Timeout Seconds",
        "Overall timeout in seconds for an integration cycle (integer >= 1).",
    ),
    "integration-cleanup-timeout-seconds": (
        "Integration Cleanup Timeout Seconds",
        "Timeout in seconds for post-integration cleanup (integer >= 1).",
    ),
    "integration-command-timeout-seconds": (
        "Integration Command Timeout Seconds",
        "Timeout in seconds for individual integration commands (integer >= 1).",
    ),
    "max-integration-timeout-retries": (
        "Max Integration Timeout Retries",
        "Maximum retries after integration timeout (integer >= 0; 0 stops on first timeout).",
    ),
    "integration-timeout-backoff-seconds": (
        "Integration Timeout Backoff Seconds",
        "Backoff wait in seconds before integration timeout retry (integer >= 1).",
    ),
    "stale-read-gate": (
        "Stale Read Gate (stale-read-gate)",
        "Stale-read gate mode: advisory (default) / required / off.",
    ),
    "max-active-epics": (
        "Max Active EPICs (max-active-epics)",
        "Maximum concurrently active EPICs (integer >= 1, default: 1). Values >= 2 require stale-read-gate='required' and all multi-EPIC capabilities.",
    ),
    "max-tokens-per-window": (
        "Max Tokens per Window",
        "Total token budget per window (integer >= 0; unset = unlimited).",
    ),
    "max-tokens-per-task": (
        "Max Tokens per Task",
        "Per-task token budget (integer >= 0; unset = unlimited).",
    ),
    "run-state-path": (
        "Run State Path (run-state-path)",
        "Path to Orchestune run-state ledger file (relative path recommended).",
    ),
    "worktree-root": (
        "Worktree Root (worktree-root)",
        "Root directory for task worktrees (relative path recommended).",
    ),
    "log-dir": (
        "Log Directory (log-dir)",
        "Directory for agent execution logs (relative path recommended).",
    ),
    "events-log-path": (
        "Events Log Path (events-log-path)",
        "Path to events log file (relative path recommended).",
    ),
    "report-dir": (
        "Report Directory (report-dir)",
        "Directory for dispatch reports (relative path recommended).",
    ),
    "not-needed-review-state-path": (
        "Not-Needed Review State Path",
        "Path to not-needed review state ledger (relative path recommended).",
    ),
}


def _field_label(q: QuestionSpec, lang: Lang) -> str:
    if lang == "en" and q.key in _FIELD_EN:
        return _FIELD_EN[q.key][0]
    return q.label


def _field_help(q: QuestionSpec, lang: Lang, suggestion: str | None) -> str:
    base = _FIELD_EN[q.key][1] if (lang == "en" and q.key in _FIELD_EN) else q.help_text
    default_code = q.get_code_default()
    hints: list[str] = []
    if default_code is not None:
        hints.append(_t("default_hint", lang, val=default_code))
    if suggestion is not None:
        hints.append(_t("suggest_hint", lang, val=suggestion))
    return f"{base}\n({' / '.join(hints)})" if hints else base


def _label_id(key: str) -> str:
    return f"label-{key.replace('-', '_')}"


def _help_id(key: str) -> str:
    return f"help-{key.replace('-', '_')}"


def _widget_id(key: str) -> str:
    return f"field-{key.replace('-', '_')}"


def _error_id(key: str) -> str:
    return f"error-{key.replace('-', '_')}"


def _build_categories() -> tuple[_CategoryDef, ...]:
    cats = [_CategoryDef("basic", tuple(BASIC_QUESTIONS))]
    for code, _label in ADVANCED_CATEGORIES:
        qs = ADVANCED_QUESTIONS.get(code, [])
        if qs:
            cats.append(_CategoryDef(code, tuple(qs)))
    return tuple(cats)


def _suggest_reviewer(doc: ConfigDocument) -> str | None:
    target = doc.get_value("dispatch-target")
    if target is None:
        target = resolve_default_dispatch_target_name(os.environ)
    if target == "auto":
        cli = detect_installed_local_cli(which_fn=shutil.which)
        target = f"{cli}-cli" if cli else "local"
    installed = frozenset(name for name in ("claude", "codex") if shutil.which(name))
    overrides = doc.get_value("reviewer_by_target") or {}
    reviewer = reviewer_for_installed_vendors("auto", target, overrides, installed)
    if reviewer != resolve_reviewer_bot("auto", target, overrides):
        return reviewer
    return None


def _prepare_session(mode: Literal["init", "edit"], project_dir: Path) -> _TuiSession:
    doc = ConfigDocument.load(project_dir, mode=mode)
    notices: list[str] = []
    if doc.source_type == "pyproject.toml":
        notices.append(
            "pyproject.toml の [tool.orchestune] を初期値として読み込みました（保存後は orchestune.toml が優先）。"
        )

    has_toml = (project_dir / "orchestune.toml").exists()
    has_legacy = (project_dir / "run_state.json").exists()
    if mode == "init" and not has_toml and not has_legacy:
        doc.apply_default_values(RECOMMENDED_RUNTIME_PATHS)
    elif has_toml or has_legacy:
        notices.append("既存環境のためランタイムパスは自動変更せず維持します。")

    diagnostics = diagnose_existing_document(doc.doc.unwrap())
    for diag in diagnostics:
        notices.append(f"警告: {diag}")

    suggestions: dict[str, str] = {}
    ci_candidates = suggest_ci_commands(doc.target_path.parent)
    if ci_candidates:
        suggestions["ci-command"] = ci_candidates[0]
    reviewer_hint = _suggest_reviewer(doc)
    if reviewer_hint:
        suggestions["reviewer-bot"] = reviewer_hint

    original_lists: dict[str, list[str]] = {}
    initial_values: dict[str, Any] = {}
    for cat in _build_categories():
        for q in cat.questions:
            val = doc.get_value(q.key)
            if q.key == "ci-command" and isinstance(val, list):
                original_lists[q.key] = list(val)
                initial_values[q.key] = shlex.join(val)
            else:
                initial_values[q.key] = val

    return _TuiSession(
        mode=mode,
        project_dir=project_dir,
        doc=doc,
        notices=notices,
        suggestions=suggestions,
        original_lists=original_lists,
        initial_values=initial_values,
    )


def _validate_field_input(
    q: QuestionSpec, raw: Any, lang: Lang
) -> tuple[Any, str | None]:
    if q.input_kind == "boolean":
        return bool(raw), None
    if q.input_kind == "choice":
        if (_TEXTUAL_AVAILABLE and raw is Select.NULL) or raw is None or raw == "":
            if q.allow_unset:
                return None, None
            return None, _t("err_required", lang)
        return str(raw), None
    text = str(raw).strip() if raw is not None else ""
    if not text:
        if q.allow_unset:
            return None, None
        return None, _t("err_required", lang)
    if q.input_kind == "integer":
        try:
            num = int(text)
        except ValueError:
            return None, _t("err_int", lang)
        if q.min_value is not None and num < q.min_value:
            return None, _t("err_min", lang, val=q.min_value)
        if q.max_value is not None and num > q.max_value:
            return None, _t("err_max", lang, val=q.max_value)
        return num, None
    return text, None


if _TEXTUAL_AVAILABLE:

    class _PreviewSaveScreen(ModalScreen[Literal["save", "edit", "discard"]]):
        BINDINGS = [
            Binding("escape", "back", "Back"),
        ]

        def __init__(
            self,
            *,
            lang: Lang,
            diff_text: str,
            errors: list[str],
            unchanged: bool,
            is_new: bool,
        ) -> None:
            super().__init__()
            self._lang = lang
            self._diff_text = diff_text
            self._errors = errors
            self._unchanged = unchanged
            self._is_new = is_new

        def compose(self) -> ComposeResult:
            with Vertical(id="modal-dialog"):
                yield Static(_t("preview_title", self._lang), id="modal-title")
                if self._errors:
                    header = _t("validation_failed", self._lang)
                    body = "\n".join(f"• {err}" for err in self._errors)
                    yield Static(f"{header}\n{body}", id="modal-errors", markup=False)
                with VerticalScroll(id="modal-diff-scroll"):
                    if self._unchanged:
                        yield Static(_t("no_changes", self._lang))
                    else:
                        prefix = (
                            f"{_t('new_file', self._lang)}\n" if self._is_new else ""
                        )
                        yield Static(
                            f"{prefix}{self._diff_text}", id="modal-diff", markup=False
                        )
                with Horizontal(id="modal-buttons"):
                    yield Button(_t("back", self._lang), id="btn-back")
                    yield Button(
                        _t("discard", self._lang), id="btn-discard", variant="error"
                    )
                    save_disabled = bool(self._errors)
                    yield Button(
                        _t("save", self._lang),
                        id="btn-save",
                        variant="success",
                        disabled=save_disabled,
                    )

        def action_back(self) -> None:
            self.dismiss("edit")

        def on_button_pressed(self, event: Button.Pressed) -> None:
            if event.button.id == "btn-save":
                self.dismiss("save")
            elif event.button.id == "btn-discard":
                self.dismiss("discard")
            else:
                self.dismiss("edit")

    class _ConfirmDiscardScreen(ModalScreen[bool]):
        BINDINGS = [Binding("escape", "stay", "Stay")]

        def __init__(self, lang: Lang) -> None:
            super().__init__()
            self._lang = lang

        def compose(self) -> ComposeResult:
            with Vertical(id="modal-dialog"):
                yield Static(_t("discard_title", self._lang), id="modal-title")
                yield Static(_t("discard_body", self._lang))
                with Horizontal(id="modal-buttons"):
                    yield Button(_t("back", self._lang), id="btn-stay")
                    yield Button(
                        _t("discard", self._lang),
                        id="btn-confirm-discard",
                        variant="error",
                    )

        def action_stay(self) -> None:
            self.dismiss(False)

        def on_button_pressed(self, event: Button.Pressed) -> None:
            self.dismiss(event.button.id == "btn-confirm-discard")

    class ConfigWizardApp(App[WizardResult]):
        """Two-pane Textual TUI for editing orchestune.toml."""

        CSS = _APP_CSS
        BINDINGS = [
            Binding("ctrl+s", "preview_save", "Save", priority=True),
            Binding("f2", "toggle_lang", "Lang", priority=True),
            Binding("l", "toggle_lang", "Lang", show=False),
            Binding("f3", "cycle_theme", "Theme", priority=True),
            Binding("t", "cycle_theme", "Theme", show=False),
            Binding("ctrl+q", "request_quit", "Quit", priority=True),
            Binding("q", "request_quit", "Quit", show=False),
        ]

        def __init__(
            self,
            session: _TuiSession,
            *,
            lang: Lang = "ja",
            theme_name: str = CONCERT_HALL_THEME_NAME,
        ) -> None:
            super().__init__()
            self._session = session
            self._lang: Lang = lang
            self._initial_theme = theme_name
            self._categories = _build_categories()
            self._question_by_key: dict[str, QuestionSpec] = {
                q.key: q for cat in self._categories for q in cat.questions
            }
            self._values: dict[str, Any] = dict(session.initial_values)
            self._field_errors: dict[str, str] = {}
            self.fatal_error: BaseException | None = None

        def on_mount(self) -> None:
            self.register_theme(build_concert_hall_theme())
            self.theme = self._initial_theme
            self._refresh_chrome()

        def compose(self) -> ComposeResult:
            yield Header(show_clock=False)
            if self._session.notices:
                yield Static(
                    "\n".join(self._session.notices), id="notice-banner", markup=False
                )
            with Horizontal(id="main-body"):
                with Vertical(id="category-pane"):
                    yield Static(_t("categories", self._lang), id="category-title")
                    items = [
                        ListItem(
                            Label(
                                self._format_cat_item(cat), id=f"cat-label-{cat.code}"
                            ),
                            id=f"cat-{cat.code}",
                        )
                        for cat in self._categories
                    ]
                    yield ListView(*items, id="category-list")
                with Vertical(id="form-pane"):
                    with ContentSwitcher(initial="basic", id="category-switcher"):
                        for cat in self._categories:
                            with VerticalScroll(id=cat.code, classes="category-scroll"):
                                for q in cat.questions:
                                    yield from self._compose_field(q)
            with Horizontal(id="action-bar"):
                yield Static("", id="status-summary")
                yield Button(
                    _t("preview_save", self._lang), id="btn-preview", variant="primary"
                )
                yield Button(_t("cancel", self._lang), id="btn-cancel")
            yield Footer()

        def _compose_field(self, q: QuestionSpec) -> ComposeResult:
            val = self._values.get(q.key)
            default_code = q.get_code_default()
            suggestion = self._session.suggestions.get(q.key)
            help_line = _field_help(q, self._lang, suggestion)

            with Vertical(classes="field-card"):
                yield Static(
                    _field_label(q, self._lang),
                    id=_label_id(q.key),
                    classes="field-label",
                )
                yield Static(help_line, id=_help_id(q.key), classes="field-help")
                if q.input_kind == "choice":
                    choices = q.choices or []
                    options = [(c, c) for c in choices]
                    initial = str(val) if val in choices else Select.NULL
                    yield Select(
                        options,
                        value=initial,
                        allow_blank=q.allow_unset,
                        prompt=_t("unset_label", self._lang),
                        id=_widget_id(q.key),
                    )
                elif q.input_kind == "boolean":
                    initial_bool = (
                        bool(val)
                        if val is not None
                        else (bool(default_code) if default_code is not None else False)
                    )
                    yield Switch(value=initial_bool, id=_widget_id(q.key))
                else:
                    text_val = "" if val is None else str(val)
                    placeholder = (
                        str(suggestion)
                        if suggestion is not None
                        else (str(default_code) if default_code is not None else "")
                    )
                    yield Input(
                        value=text_val,
                        placeholder=placeholder,
                        id=_widget_id(q.key),
                    )
                yield Static("", id=_error_id(q.key), classes="field-error")

        def _modified_keys_in(self, cat: _CategoryDef) -> int:
            return sum(
                1
                for q in cat.questions
                if q.key in self._field_errors
                or self._values.get(q.key) != self._session.initial_values.get(q.key)
            )

        def _total_modified(self) -> int:
            return sum(self._modified_keys_in(cat) for cat in self._categories)

        def _format_cat_item(self, cat: _CategoryDef) -> str:
            name = _category_label(cat.code, self._lang)
            mod = self._modified_keys_in(cat)
            return f"{name} ({mod})" if mod else name

        def _refresh_chrome(self) -> None:
            title_key = "title_init" if self._session.mode == "init" else "title_edit"
            self.title = _t(title_key, self._lang)
            self.sub_title = f"{self._session.doc.target_path.name} [{self.theme}]"
            self.query_one("#category-title", Static).update(
                _t("categories", self._lang)
            )
            for cat in self._categories:
                self.query_one(f"#cat-label-{cat.code}", Label).update(
                    self._format_cat_item(cat)
                )
            self._refresh_field_texts()
            self.query_one("#btn-preview", Button).label = _t(
                "preview_save", self._lang
            )
            self.query_one("#btn-cancel", Button).label = _t("cancel", self._lang)
            self._refresh_status_bar()

        def _refresh_field_texts(self) -> None:
            for key, q in self._question_by_key.items():
                self.query_one(f"#{_label_id(key)}", Static).update(
                    _field_label(q, self._lang)
                )
                self.query_one(f"#{_help_id(key)}", Static).update(
                    _field_help(q, self._lang, self._session.suggestions.get(key))
                )

        def _refresh_status_bar(self) -> None:
            err_count = len(self._field_errors)
            mod_count = self._total_modified()
            mod_part = _t("modified_count", self._lang, n=mod_count)
            if err_count:
                val_part = _t("status_errors", self._lang, n=err_count)
            else:
                val_part = _t("status_ok", self._lang)
            summary = self.query_one("#status-summary", Static)
            summary.update(f"{mod_part}  |  {val_part}")
            summary.set_class(bool(err_count), "has-error")

        def _record_field_change(self, key: str, raw: Any) -> None:
            q = self._question_by_key.get(key)
            if q is None:
                return
            parsed, err = _validate_field_input(q, raw, self._lang)
            err_widget = self.query_one(f"#{_error_id(key)}", Static)
            if err is not None:
                self._field_errors[key] = err
                err_widget.update(err)
                err_widget.add_class("visible")
            else:
                self._field_errors.pop(key, None)
                self._values[key] = parsed
                err_widget.update("")
                err_widget.remove_class("visible")
            self._refresh_chrome()

        def _key_from_widget_id(self, widget_id: str | None) -> str | None:
            if not widget_id or not widget_id.startswith("field-"):
                return None
            return widget_id.removeprefix("field-").replace("_", "-")

        def _select_category_item(self, item: ListItem | None) -> None:
            if item is None or not item.id:
                return
            cat_code = item.id.removeprefix("cat-")
            self.query_one("#category-switcher", ContentSwitcher).current = cat_code

        def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
            self._select_category_item(event.item)

        def on_list_view_selected(self, event: ListView.Selected) -> None:
            self._select_category_item(event.item)

        def on_input_changed(self, event: Input.Changed) -> None:
            key = self._key_from_widget_id(event.input.id)
            if key is not None:
                self._record_field_change(key, event.value)

        def on_select_changed(self, event: Select.Changed) -> None:
            key = self._key_from_widget_id(event.select.id)
            if key is not None:
                self._record_field_change(key, event.value)

        def on_switch_changed(self, event: Switch.Changed) -> None:
            key = self._key_from_widget_id(event.switch.id)
            if key is not None:
                self._record_field_change(key, event.value)

        def on_button_pressed(self, event: Button.Pressed) -> None:
            if event.button.id == "btn-preview":
                self.action_preview_save()
            elif event.button.id == "btn-cancel":
                self.action_request_quit()

        def action_toggle_lang(self) -> None:
            self._lang = toggle_lang(self._lang)
            self._refresh_chrome()
            self.notify(_t("lang_switched", self._lang))

        def action_cycle_theme(self) -> None:
            self.theme = next_theme(self.theme)
            self._refresh_chrome()
            self.notify(_t("theme_switched", self._lang, name=self.theme))

        def _build_candidate_toml(self) -> tuple[str, list[str]]:
            doc = self._session.doc
            for key, q in self._question_by_key.items():
                if key in self._field_errors:
                    continue
                val = self._values.get(key)
                orig_list = self._session.original_lists.get(key)
                if orig_list is not None and val == self._session.initial_values.get(
                    key
                ):
                    val = orig_list
                if val is not None:
                    doc.set_value(key, val)
                elif q.allow_unset:
                    doc.delete_value(key)

            candidate = doc.to_toml_string()
            errors = [f"{k}: {msg}" for k, msg in sorted(self._field_errors.items())]
            ok, schema_errors = validate_candidate_document(candidate)
            if not ok:
                errors.extend(schema_errors)
            return candidate, errors

        def action_preview_save(self) -> None:
            candidate, errors = self._build_candidate_toml()
            doc = self._session.doc
            unchanged = (
                self._session.mode == "edit"
                and doc.snapshot.raw_bytes is not None
                and candidate.encode("utf-8") == doc.snapshot.raw_bytes
            )
            diff = doc.generate_diff(candidate)
            is_new = not diff and not unchanged
            diff_text = diff if diff else candidate

            def _after_preview(
                choice: Literal["save", "edit", "discard"] | None,
            ) -> None:
                if choice == "discard":
                    self.exit(WizardResult(status="cancelled"))
                    return
                if choice != "save":
                    return
                if unchanged:
                    self.exit(WizardResult(status="unchanged"))
                    return
                try:
                    receipt = save_config_document(
                        doc.target_path,
                        doc.snapshot,
                        candidate.encode("utf-8"),
                        mode=self._session.mode,
                    )
                except Exception as exc:  # noqa: BLE001 - boundary: propagate storage/conflict errors to CLI exit handler
                    self.fatal_error = exc
                    self.exit(WizardResult(status="cancelled", message=str(exc)))
                    return
                self.exit(WizardResult(status="saved", receipt=receipt))

            self.push_screen(
                _PreviewSaveScreen(
                    lang=self._lang,
                    diff_text=diff_text,
                    errors=errors,
                    unchanged=unchanged,
                    is_new=is_new,
                ),
                _after_preview,
            )

        def action_request_quit(self) -> None:
            if self._total_modified() == 0:
                self.exit(WizardResult(status="cancelled"))
                return

            def _after_confirm(confirmed: bool | None) -> None:
                if confirmed:
                    self.exit(WizardResult(status="cancelled"))

            self.push_screen(_ConfirmDiscardScreen(self._lang), _after_confirm)


def run_config_tui(
    mode: Literal["init", "edit"],
    project_dir: Path,
    *,
    lang: Lang = "ja",
    theme_name: str = CONCERT_HALL_THEME_NAME,
) -> WizardResult:
    """Launch the interactive Textual TUI config wizard."""
    if not _TEXTUAL_AVAILABLE:
        raise ImportError("textual is required to run orchestune config TUI")
    session = _prepare_session(mode, project_dir)
    app = ConfigWizardApp(session, lang=lang, theme_name=theme_name)
    result = app.run()
    if app.fatal_error is not None:
        raise app.fatal_error
    return result or WizardResult(status="cancelled")
