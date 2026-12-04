"""Tests for interactive configuration wizard flow and PromptPort interaction."""

from pathlib import Path

import pytest

from orchestune.config_wizard import wizard
from orchestune.config_wizard.wizard import (
    PromptPort,
    run_config_wizard,
)


@pytest.mark.parametrize(
    "target, vendor, expected",
    [
        ("auto", "claude", "claude"),
        ("auto", "codex", "codex"),
        ("auto", "agy", None),
        ("auto", "grok", None),
        ("claude-cli", "claude", "claude"),
        (None, "claude", "claude"),
    ],
)
def test_wizard_suggestions_and_user_choice(
    tmp_path, monkeypatch, target, vendor, expected
):
    from orchestune.config_wizard.document import ConfigDocument
    from orchestune.config_wizard.questions import BASIC_QUESTIONS
    from orchestune.config_wizard.wizard import _run_basic_questions

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(
        wizard.shutil,
        "which",
        lambda name: "/bin/" + name if name == vendor else None,
    )
    doc = ConfigDocument.load(tmp_path, mode="init")
    if target is not None:
        doc.set_value("dispatch-target", target)
    (tmp_path / "Makefile").write_text("ci:\n")
    defaults = {}

    class Prompt(MockPromptPort):
        def prompt_choice(self, message, choices, default=None, allow_empty=True):
            if "reviewer-bot" in message:
                defaults["reviewer"] = default
                return "codex"
            return default

        def prompt_text(self, message, default=None, allow_empty=True):
            defaults["ci"] = default
            return "my-ci"

    prompt = Prompt()
    _run_basic_questions(doc, prompt)
    assert len(BASIC_QUESTIONS) == 6
    assert defaults == {"ci": "make ci", "reviewer": expected}
    assert doc.get_value("ci-command") == "my-ci"
    assert doc.get_value("reviewer-bot") == "codex"


class MockPromptPort(PromptPort):
    """Test helper that returns scripted responses."""

    def __init__(
        self,
        text_responses: list[str | None] | None = None,
        choice_responses: list[str | None] | None = None,
        integer_responses: list[int | None] | None = None,
        confirm_responses: list[bool] | None = None,
    ):
        self.text_responses = list(text_responses or [])
        self.choice_responses = list(choice_responses or [])
        self.integer_responses = list(integer_responses or [])
        self.confirm_responses = list(confirm_responses or [])
        self.messages: list[str] = []
        self.diffs: list[str] = []

    def prompt_text(
        self, message: str, default: str | None = None, allow_empty: bool = True
    ) -> str | None:
        if self.text_responses:
            return self.text_responses.pop(0)
        return default

    def prompt_choice(
        self,
        message: str,
        choices: list[str],
        default: str | None = None,
        allow_empty: bool = True,
    ) -> str | None:
        if self.choice_responses:
            return self.choice_responses.pop(0)
        return default

    def prompt_integer(
        self,
        message: str,
        default: int | None = None,
        min_val: int | None = None,
        max_val: int | None = None,
        allow_empty: bool = True,
    ) -> int | None:
        if self.integer_responses:
            return self.integer_responses.pop(0)
        return default

    def prompt_array(
        self, message: str, current: list[str] | None = None
    ) -> list[str] | None:
        return current

    def prompt_confirm(self, message: str, default: bool = False) -> bool:
        if self.confirm_responses:
            return self.confirm_responses.pop(0)
        return default

    def display_message(self, msg: str) -> None:
        self.messages.append(msg)

    def display_diff(self, diff_str: str) -> None:
        self.diffs.append(diff_str)


class TestConfigWizardFlow:
    def test_init_basic_answers_and_save(self, tmp_path: Path):
        prompt = MockPromptPort(
            # Basic questions:
            # dispatch-target
            choice_responses=["auto", "preview", "save"],
            # ci-command
            text_responses=["pytest -v"],
            # max-concurrent, max-launches, window-seconds
            integer_responses=[2, None, 3600],
            # reviewer-bot choice (handled by choice_responses or separate)
        )
        # We need to script responses matching wizard's flow:
        # 1. dispatch-target -> 'auto'
        # 2. ci-command -> 'pytest -v'
        # 3. max-concurrent -> 2
        # 4. max-launches-per-window -> None
        # 5. window-seconds -> 3600
        # 6. reviewer-bot -> 'claude'
        # 7. main menu -> 'preview'
        # 8. confirm action -> 'save'
        prompt.choice_responses = ["auto", "claude", "preview", "save"]
        prompt.text_responses = ["pytest -v"]
        prompt.integer_responses = [2, None, 3600]

        result = run_config_wizard(mode="init", project_dir=tmp_path, prompt=prompt)
        assert result.status == "saved"
        assert (tmp_path / "orchestune.toml").exists()
        saved_text = (tmp_path / "orchestune.toml").read_text(encoding="utf-8")
        assert 'dispatch-target = "auto"' in saved_text
        assert 'ci-command = "pytest -v"' in saved_text
        assert "max-concurrent = 2" in saved_text

    def test_init_cancel_at_confirmation(self, tmp_path: Path):
        prompt = MockPromptPort(
            choice_responses=["auto", "claude", "preview", "cancel"],
            text_responses=["pytest"],
            integer_responses=[2, None, 3600],
        )
        result = run_config_wizard(mode="init", project_dir=tmp_path, prompt=prompt)
        assert result.status == "cancelled"
        assert not (tmp_path / "orchestune.toml").exists()

    def test_edit_unchanged_detected(self, tmp_path: Path):
        target = tmp_path / "orchestune.toml"
        content = 'dispatch-target = "auto"\nci-command = "pytest"\nmax-concurrent = 2\nwindow-seconds = 3600\n'
        target.write_text(content, encoding="utf-8")

        prompt = MockPromptPort(
            # Press enter / keep existing for all
            choice_responses=["auto", None, "preview"],
            text_responses=["pytest"],
            integer_responses=[2, None, 3600],
        )
        result = run_config_wizard(mode="edit", project_dir=tmp_path, prompt=prompt)
        assert result.status == "unchanged"

    def test_ctrl_c_handled_as_cancelled(self, tmp_path: Path):
        class InterruptPrompt(MockPromptPort):
            def prompt_choice(self, *args, **kwargs):
                raise KeyboardInterrupt()

        prompt = InterruptPrompt()
        result = run_config_wizard(mode="init", project_dir=tmp_path, prompt=prompt)
        assert result.status == "cancelled"
        assert not (tmp_path / "orchestune.toml").exists()

    def test_eof_handled_as_cancelled(self, tmp_path: Path):
        class EofPrompt(MockPromptPort):
            def prompt_choice(self, *args, **kwargs):
                raise EOFError()

        prompt = EofPrompt()
        result = run_config_wizard(mode="init", project_dir=tmp_path, prompt=prompt)
        assert result.status == "cancelled"
        assert not (tmp_path / "orchestune.toml").exists()


def test_dispatch_target_question_offers_grok_cli():
    from orchestune.config_wizard.questions import BASIC_QUESTIONS

    question = next(q for q in BASIC_QUESTIONS if q.key == "dispatch-target")
    assert question.choices is not None
    assert "grok-cli" in question.choices
    assert "grok-cli" in question.help_text


@pytest.mark.parametrize(
    "reviewer, override", [("codex", None), ("auto", None), (None, "codex")]
)
def test_existing_ci_and_reviewer_defaults_are_preserved(
    tmp_path, monkeypatch, reviewer, override
):
    from orchestune.config_wizard.document import ConfigDocument
    from orchestune.config_wizard.wizard import _run_basic_questions

    monkeypatch.setattr(
        wizard.shutil, "which", lambda name: name if name == "claude" else None
    )
    doc = ConfigDocument.load(tmp_path, mode="init")
    doc.set_value("dispatch-target", "claude-cli")
    doc.set_value("ci-command", ["python", "check with spaces.py"])
    if reviewer:
        doc.set_value("reviewer-bot", reviewer)
    if override:
        doc.set_value("reviewer_by_target", {"claude-cli": override})
    defaults = {}

    class Prompt(MockPromptPort):
        def prompt_text(self, message, default=None, allow_empty=True):
            defaults["ci"] = default
            return default

        def prompt_choice(self, message, choices, default=None, allow_empty=True):
            if "reviewer-bot" in message:
                defaults["reviewer"] = default
            return default

    _run_basic_questions(doc, Prompt())
    assert defaults["ci"] == "python 'check with spaces.py'"
    assert defaults["reviewer"] == reviewer
    assert doc.get_value("ci-command") == ["python", "check with spaces.py"]


def test_skip_readiness_check_in_advanced_questions():
    from orchestune.config_wizard.questions import ADVANCED_QUESTIONS, BASIC_QUESTIONS

    assert len(BASIC_QUESTIONS) == 6
    assert "readiness" in ADVANCED_QUESTIONS
    q = next(
        q for q in ADVANCED_QUESTIONS["readiness"] if q.key == "skip-readiness-check"
    )
    assert q.input_kind == "boolean"
    assert q.category == "readiness"


def test_stale_read_gate_question_uses_the_advisory_default():
    from orchestune.config_wizard.questions import ADVANCED_QUESTIONS

    question = next(
        item
        for item in ADVANCED_QUESTIONS["integration"]
        if item.key == "stale-read-gate"
    )
    assert question.input_kind == "choice"
    assert question.choices == ["advisory", "required", "off"]
    assert question.get_code_default() == "advisory"


def test_wizard_saves_stale_read_gate(tmp_path: Path):
    prompt = MockPromptPort(
        choice_responses=[
            "auto",
            "claude",
            "advanced",
            "integration",
            "advisory",
            "back",
            "preview",
            "save",
        ],
        text_responses=["pytest -v"],
        integer_responses=[2, None, 3600],
    )

    result = run_config_wizard(mode="init", project_dir=tmp_path, prompt=prompt)

    assert result.status == "saved"
    saved = (tmp_path / "orchestune.toml").read_text(encoding="utf-8")
    assert 'stale-read-gate = "advisory"' in saved


def test_wizard_refuses_required_gate_when_semantic_review_is_off(tmp_path: Path):
    original = 'semantic-review-mode = "off"\n'
    (tmp_path / "orchestune.toml").write_text(original, encoding="utf-8")
    prompt = MockPromptPort(
        choice_responses=[
            "auto",
            "claude",
            "advanced",
            "integration",
            "required",
            "back",
            "preview",
            "cancel",
        ],
        text_responses=["pytest -v"],
        integer_responses=[2, None, 3600],
    )

    result = run_config_wizard(mode="edit", project_dir=tmp_path, prompt=prompt)

    assert result.status == "cancelled"
    assert (tmp_path / "orchestune.toml").read_text(encoding="utf-8") == original
    assert any("stale_read_gate" in message for message in prompt.messages)


def test_wizard_advanced_menu_edit_skip_readiness_check(tmp_path: Path):
    from orchestune.config_wizard.wizard import run_config_wizard

    prompt = MockPromptPort(
        choice_responses=[
            "auto",  # dispatch-target
            "claude",  # reviewer-bot
            "advanced",  # main menu -> advanced
            "readiness",  # advanced category
            "back",  # advanced menu -> back
            "preview",  # main menu -> preview
            "save",  # confirm action -> save
        ],
        text_responses=["pytest -v"],  # ci-command
        integer_responses=[
            2,
            None,
            3600,
        ],  # max-concurrent, max-launches, window-seconds
        confirm_responses=[True],  # prompt_confirm for skip-readiness-check
    )

    result = run_config_wizard(mode="init", project_dir=tmp_path, prompt=prompt)
    assert result.status == "saved"
    saved_text = (tmp_path / "orchestune.toml").read_text(encoding="utf-8")
    assert "skip-readiness-check = true" in saved_text


def test_init_fresh_repo_writes_recommended_runtime_paths(tmp_path: Path):
    from orchestune.config_wizard.questions import RECOMMENDED_RUNTIME_PATHS

    prompt = MockPromptPort(
        choice_responses=["auto", "claude", "preview", "save"],
        text_responses=["pytest -v"],
        integer_responses=[2, None, 3600],
    )
    result = run_config_wizard(mode="init", project_dir=tmp_path, prompt=prompt)
    assert result.status == "saved"
    saved_text = (tmp_path / "orchestune.toml").read_text(encoding="utf-8")
    for key, val in RECOMMENDED_RUNTIME_PATHS.items():
        assert f'{key} = "{val}"' in saved_text


def test_init_with_legacy_run_state_preserves_paths_and_guides_migration(
    tmp_path: Path,
):
    (tmp_path / "run_state.json").write_text("{}", encoding="utf-8")
    prompt = MockPromptPort(
        choice_responses=["auto", "claude", "preview", "save"],
        text_responses=["pytest -v"],
        integer_responses=[2, None, 3600],
    )
    result = run_config_wizard(mode="init", project_dir=tmp_path, prompt=prompt)
    assert result.status == "saved"
    saved_text = (tmp_path / "orchestune.toml").read_text(encoding="utf-8")
    assert ".orchestune/runtime/" not in saved_text
    joined_messages = "\n".join(prompt.messages)
    assert ".orchestune/runtime/" in joined_messages
    assert "orchestune doctor" in joined_messages


def test_init_from_pyproject_explains_per_key_merge_semantics(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.orchestune]\nci-command = "pytest -q"\n',
        encoding="utf-8",
    )
    prompt = MockPromptPort(
        choice_responses=["auto", "claude", "preview", "cancel"],
        text_responses=["pytest -q"],
        integer_responses=[2, None, 3600],
    )

    result = run_config_wizard(mode="init", project_dir=tmp_path, prompt=prompt)

    assert result.status == "cancelled"
    joined = "\n".join(prompt.messages)
    assert "設定全体に優先します" not in joined
    assert "継承" in joined


def test_edit_shows_and_preserves_inherited_pyproject_values_without_diff(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[tool.orchestune]\n"
        'dispatch-target = "codex-cli"\n'
        'ci-command = "pytest -q"\n'
        'reviewer-bot = "codex"\n'
        "max-concurrent = 4\n"
        "window-seconds = 1800\n",
        encoding="utf-8",
    )
    local_content = '# local only\nlog-dir = ".orchestune/logs"\n'
    (tmp_path / "orchestune.toml").write_text(local_content, encoding="utf-8")

    seen_prompts: list[tuple[str, object]] = []

    class RecordingPrompt(MockPromptPort):
        def prompt_text(self, message, default=None, allow_empty=True):
            seen_prompts.append((message, default))
            return super().prompt_text(
                message, default=default, allow_empty=allow_empty
            )

        def prompt_choice(self, message, choices, default=None, allow_empty=True):
            seen_prompts.append((message, default))
            return super().prompt_choice(
                message, choices, default=default, allow_empty=allow_empty
            )

        def prompt_integer(
            self, message, default=None, min_val=None, max_val=None, allow_empty=True
        ):
            seen_prompts.append((message, default))
            return super().prompt_integer(
                message,
                default=default,
                min_val=min_val,
                max_val=max_val,
                allow_empty=allow_empty,
            )

    prompt = RecordingPrompt(
        choice_responses=["codex-cli", "codex", "preview"],
        text_responses=["pytest -q"],
        integer_responses=[4, None, 1800],
    )

    result = run_config_wizard(mode="edit", project_dir=tmp_path, prompt=prompt)

    assert result.status == "unchanged"
    assert (tmp_path / "orchestune.toml").read_text(encoding="utf-8") == local_content
    assert any("pyproject.toml" in msg and "継承" in msg for msg in prompt.messages)
    ci_prompt = next(p for p in seen_prompts if "ci-command" in p[0])
    assert ci_prompt[1] == "pytest -q"
    assert "継承値(pyproject.toml)" in ci_prompt[0]


def test_edit_validates_merged_effective_config_against_pyproject(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.orchestune]\nsemantic-review-mode = "off"\n',
        encoding="utf-8",
    )
    original = 'dispatch-target = "auto"\n'
    (tmp_path / "orchestune.toml").write_text(original, encoding="utf-8")
    prompt = MockPromptPort(
        choice_responses=[
            "auto",
            "claude",
            "advanced",
            "integration",
            "required",
            "back",
            "preview",
            "cancel",
        ],
        text_responses=["pytest -v"],
        integer_responses=[2, None, 3600],
    )

    result = run_config_wizard(mode="edit", project_dir=tmp_path, prompt=prompt)

    assert result.status == "cancelled"
    assert (tmp_path / "orchestune.toml").read_text(encoding="utf-8") == original
    assert any("stale_read_gate" in message for message in prompt.messages)


def test_edit_writes_only_overridden_key_while_keeping_other_inherited_keys(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[tool.orchestune]\n"
        'dispatch-target = "codex-cli"\n'
        'ci-command = ["pytest", "-q"]\n'
        'reviewer-bot = "codex"\n'
        "max-concurrent = 4\n"
        "window-seconds = 1800\n",
        encoding="utf-8",
    )
    (tmp_path / "orchestune.toml").write_text(
        'log-dir = ".orchestune/logs"\n',
        encoding="utf-8",
    )

    prompt = MockPromptPort(
        choice_responses=["codex-cli", "claude", "preview", "save"],
        text_responses=["pytest -q"],
        integer_responses=[4, None, 1800],
    )

    result = run_config_wizard(mode="edit", project_dir=tmp_path, prompt=prompt)

    assert result.status == "saved"
    saved = (tmp_path / "orchestune.toml").read_text(encoding="utf-8")
    assert 'reviewer-bot = "claude"' in saved
    assert "ci-command" not in saved
    assert "dispatch-target" not in saved
    assert "max-concurrent" not in saved


def test_reviewer_suggestion_uses_merged_reviewer_by_target_in_edit_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from orchestune.config_wizard.document import ConfigDocument
    from orchestune.config_wizard.wizard import _reviewer_suggestion

    monkeypatch.setattr(
        wizard.shutil, "which", lambda name: "/bin/claude" if name == "claude" else None
    )
    (tmp_path / "pyproject.toml").write_text(
        '[tool.orchestune]\ndispatch-target = "codex-cli"\n\n'
        '[tool.orchestune.reviewer-by-target]\ncodex-cli = "codex"\n',
        encoding="utf-8",
    )
    (tmp_path / "orchestune.toml").write_text(
        '[reviewer_by_target]\nclaude-cli = "codex"\n',
        encoding="utf-8",
    )

    doc = ConfigDocument.load(tmp_path, mode="edit")
    prompt = MockPromptPort()
    assert _reviewer_suggestion(doc, prompt) is None
