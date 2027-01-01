"""skills/**/*.md 内のコマンド参照が実在することを検証する。

detect-bloat・baseline-aware CI・quarantine 機構のIssue群と同じ形の腐敗
（文書やコメントが存在しない機構を前提に判断を委ねる状態）の再発を止める
ため、SKILL.md のフェンス付きコードブロックおよびインラインコードスパン
（`` `...` ``）内で `uv run` / `./scripts/` 形式で参照されている
コマンドが、実際に pyproject.toml のスクリプト定義・仮想環境に
インストールされた実行可能ファイル、またはリポジトリ内の実ファイルに
対応していることを機械的に検証する。
"""

from __future__ import annotations

import os
import re
import sys
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parents[1]
SKILLS_ROOT = REPO_ROOT / "skills"

_FENCED_CODE_BLOCK = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)
_INLINE_CODE_SPAN = re.compile(r"`([^`\n]+)`")
_SHELL_PROMPT_PREFIX = re.compile(r"^(?:\$\s+|PS[^>\n]*>\s*)")
_UV_RUN = re.compile(r"^uv run (.+)$")
_SCRIPT_PATH = re.compile(r"^(\.[\\/]scripts[\\/]\S+)")
_EXECUTABLE_SUFFIXES = frozenset({".exe", ".cmd", ".bat"})
# Pythonインタプリタのオプションのうち、次のトークンを自身のオペランドとして
# 消費するもの（そのオペランドはスクリプトパスではない）。
_PYTHON_OPTIONS_WITH_OPERAND = frozenset({"-W", "-X", "--check-hash-based-pycs"})
# それ単独でスクリプトパスを取らない（＝以降を検証対象としない）オプション。
_PYTHON_OPTIONS_WITHOUT_SCRIPT_TARGET = frozenset({"-m", "-c"})


def _project_script_names() -> frozenset[str]:
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return frozenset(data["project"].get("scripts", {}))


# `orchestune-dispatch --parent-issue ...` や `orchestune provision ...` の
# ように、`uv run` を付けずプロジェクトのエントリポイントを直接呼び出す
# 形式で書かれているSKILL.mdもある。この「素の先頭語」を認識する条件を
# `[project.scripts]` の現行内容そのものにしてしまうと、エントリ
# ポイントが誤字や削除でズレたときに「既知の名前ではない＝コマンド参照とは
# 認識しない」扱いになり、検証がすり抜けてしまう（レビュー指摘: リネーム/
# 削除されたエントリポイントが検出されない）。そのため認識自体は
# `pyproject.toml` の現状に依存しない命名規約（`orchestune` または
# `orchestune-<name>`）で行い、実在確認は `_command_exists` に委ねる。
_PROJECT_SCRIPT_NAMES = _project_script_names()
_BARE_ENTRY_POINT_PATTERN = re.compile(r"^orchestune(-[a-z0-9]+)*$")


def _known_uv_commands() -> set[str]:
    """`uv run <name>` で実行できる名前の集合を返す。

    `[project.scripts]` のエントリポイントに加え、`uv run ruff` /
    `uv run pytest` のように依存パッケージが提供するコマンドも正当な
    参照として扱う必要があるが、依存パッケージ名（例: `pyyaml`,
    `pytest-cov`）がそのまま実行可能コマンド名になるとは限らない
    （実行ファイルを一切インストールしない依存も多い）。そのため、実際に
    このテストを実行している仮想環境の `bin/`（Windowsでは
    `Scripts/`）ディレクトリを走査し、そこに存在する実行可能ファイルの
    名前を正とする。
    """
    names = set(_PROJECT_SCRIPT_NAMES)

    venv_bin = Path(sys.executable).parent
    for candidate in venv_bin.iterdir():
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            continue
        name = (
            candidate.stem
            if candidate.suffix.lower() in _EXECUTABLE_SUFFIXES
            else candidate.name
        )
        names.add(name)
    return names


def _python_script_target(argv: list[str]) -> str | None:
    """`uv run python <argv...>` のうち、検証すべきスクリプトパスを
    返す。`-m <module>` / `-c <code>`（モジュール実行・コード直接実行）や
    `--version` のような、実ファイルに対応しないインタプリタオプションのみ
    の呼び出しは検証対象外として None を返す。`-W`/`-X` のように自身の
    オペランドを取るオプションは、そのオペランドをスクリプトパス候補と
    誤認しないよう合わせて読み飛ばす。"""
    i = 0
    while i < len(argv):
        token = argv[i]
        if token in _PYTHON_OPTIONS_WITHOUT_SCRIPT_TARGET:
            return None
        if token in _PYTHON_OPTIONS_WITH_OPERAND:
            i += 2
            continue
        if token.startswith("-"):
            i += 1
            continue
        return token
    return None


def _extract_target(
    candidate: str, *, standalone_bare_command_allowed: bool
) -> str | None:
    """1行分のコマンド候補文字列から検証対象のスクリプト名/パスを抽出する。

    `uv run` / `./scripts/` / `.\\scripts\\` のいずれの形式にも
    一致しない場合や、workflow-template のプレースホルダ
    （`<CI_ENTRYPOINT>` 等）を含む場合は None を返す。`$ ` や `PS>` の
    ようなシェルプロンプトの接頭辞は、コマンド本体の前に取り除く。

    `standalone_bare_command_allowed` は、引数を伴わない素の
    `orchestune`系コマンド単独行（例: フェンス付きコードブロック内の
    `orchestune-dag` のみの1行）を「実行文脈が明確なので引数なしでも
    コマンド呼び出しとみなしてよいか」を制御する。フェンス付きコード
    ブロックはTrue、地の文中のインラインコードスパンはFalseを渡す
    ——インラインでは「`orchestune-provision`が起票する」のような、
    コマンド名ではなくスキル/コンポーネント名としての言及と区別が
    つかないため、引数を伴う場合のみコマンド呼び出しとみなす。
    """
    candidate = _SHELL_PROMPT_PREFIX.sub("", candidate.strip(), count=1).strip()
    if not candidate or candidate.startswith("#"):
        return None

    target: str | None = None
    uv_match = _UV_RUN.match(candidate)
    if uv_match:
        tokens = uv_match.group(1).split()
        if tokens and tokens[0] == "python":
            target = _python_script_target(tokens[1:])
        elif tokens:
            target = tokens[0]
    else:
        script_match = _SCRIPT_PATH.match(candidate)
        if script_match:
            target = script_match.group(1)
        else:
            parts = candidate.split(maxsplit=1)
            if parts and _BARE_ENTRY_POINT_PATTERN.match(parts[0]):
                if len(parts) == 2 or standalone_bare_command_allowed:
                    target = parts[0]

    if target is None or "<" in target or ">" in target:
        return None
    return target


def _iter_command_targets(markdown_text: str) -> list[tuple[str, str]]:
    """フェンス付きコードブロックおよびインラインコードスパンから
    `uv run` / `./scripts/` / `.\\scripts\\` / 既知のプロジェクト
    エントリポイントを素で呼び出す形式のコマンドを抽出する。

    戻り値は (表示用の生コマンド行, 検証対象のスクリプト名/パス) のタプル
    のリスト。
    """
    results: list[tuple[str, str]] = []

    for block_match in _FENCED_CODE_BLOCK.finditer(markdown_text):
        for raw_line in block_match.group(1).splitlines():
            target = _extract_target(raw_line, standalone_bare_command_allowed=True)
            if target is not None:
                results.append((raw_line.strip(), target))

    prose_only = _FENCED_CODE_BLOCK.sub("", markdown_text)
    for span_match in _INLINE_CODE_SPAN.finditer(prose_only):
        span = span_match.group(1)
        target = _extract_target(span, standalone_bare_command_allowed=False)
        if target is not None:
            results.append((span.strip(), target))

    return results


def _command_exists(target: str, known_commands: set[str]) -> bool:
    normalized = target.replace("\\", "/")
    if normalized.startswith("./") or normalized.startswith("scripts/"):
        return (REPO_ROOT / normalized).is_file()
    return target in known_commands


def _collect_all_command_references() -> list[tuple[str, str, str]]:
    references: list[tuple[str, str, str]] = []
    for skill_md in sorted(SKILLS_ROOT.glob("**/*.md")):
        text = skill_md.read_text(encoding="utf-8")
        for line, target in _iter_command_targets(text):
            references.append((str(skill_md.relative_to(REPO_ROOT)), line, target))
    return references


@pytest.mark.parametrize(
    "skill_path, line, target",
    _collect_all_command_references(),
    ids=[f"{r[0]}::{r[2]}" for r in _collect_all_command_references()],
)
def test_skill_command_reference_exists(skill_path, line, target):
    known_commands = _known_uv_commands()
    assert _command_exists(target, known_commands), (
        f"{skill_path} references a command that does not exist: {line!r} "
        f"(resolved target: {target!r})"
    )


def test_missing_uv_script_command_is_detected():
    text = "```bash\nuv run this-script-does-not-exist\n```\n"

    targets = _iter_command_targets(text)

    assert targets == [
        ("uv run this-script-does-not-exist", "this-script-does-not-exist")
    ]
    assert not _command_exists(targets[0][1], _known_uv_commands())


def test_missing_script_file_is_detected():
    text = "```bash\n./scripts/does-not-exist.sh\n```\n"

    targets = _iter_command_targets(text)

    assert targets == [("./scripts/does-not-exist.sh", "./scripts/does-not-exist.sh")]
    assert not _command_exists(targets[0][1], _known_uv_commands())


def test_powershell_script_path_is_recognized():
    text = "```powershell\n.\\scripts\\local-ci.ps1\n```\n"

    targets = _iter_command_targets(text)

    assert targets == [(".\\scripts\\local-ci.ps1", ".\\scripts\\local-ci.ps1")]
    assert _command_exists(targets[0][1], _known_uv_commands())


def test_missing_powershell_script_is_detected():
    text = "```powershell\n.\\scripts\\does-not-exist.ps1\n```\n"

    targets = _iter_command_targets(text)

    assert not _command_exists(targets[0][1], _known_uv_commands())


def test_workflow_template_placeholder_is_excluded():
    text = "```bash\nuv run <CI_ENTRYPOINT>\n```\n"

    assert _iter_command_targets(text) == []


def test_inline_code_span_is_extracted():
    """地の文中のインラインコードスパン（例:
    `` `uv run detect-bloat` ``）も抽出・検証対象に含める。
    フェンス付きコードブロックに書かれていなければ検証を逃れられる、
    という抜け穴を作らないため。"""
    text = "この警告は `uv run detect-bloat` 等で検知します。\n"

    targets = _iter_command_targets(text)

    assert targets == [("uv run detect-bloat", "detect-bloat")]
    assert not _command_exists(targets[0][1], _known_uv_commands())


def test_inline_code_span_inside_fenced_block_is_not_double_counted():
    text = "```bash\nuv run ruff format\n```\n"

    targets = _iter_command_targets(text)

    assert targets == [("uv run ruff format", "ruff")]


def test_python_script_target_resolves_to_script_path():
    text = "```bash\nuv run python scripts/wait_for_review.py --pr 1\n```\n"

    targets = _iter_command_targets(text)

    assert targets[0][1] == "scripts/wait_for_review.py"
    assert _command_exists(targets[0][1], _known_uv_commands())


def test_uv_dependency_command_is_accepted():
    """`ruff`/`pytest`/`mypy` のような、依存パッケージが提供するコマンドは
    `[project.scripts]` になくても正当な参照として扱う。"""
    text = "```bash\nuv run ruff format\n```\n"

    targets = _iter_command_targets(text)

    assert targets[0][1] == "ruff"
    assert _command_exists(targets[0][1], _known_uv_commands())


def test_bare_project_entry_point_is_extracted():
    """`orchestune-dispatch --parent-issue ...` のように `uv run` を
    付けず直接プロジェクトのエントリポイントを呼び出す形式
    （skills/orchestune-dispatch/SKILL.md, skills/orchestune-provision/
    SKILL.md の実際の記法）も抽出・検証対象に含める。"""
    text = "```bash\norchestune-dispatch --parent-issue 42\n```\n"

    targets = _iter_command_targets(text)

    assert targets == [("orchestune-dispatch --parent-issue 42", "orchestune-dispatch")]
    assert _command_exists(targets[0][1], _known_uv_commands())


def test_standalone_bare_mention_without_args_is_not_extracted():
    """`` `orchestune-provision` `` のように、引数を伴わず文中で
    スキル/コンポーネント名として言及しているだけの単語は、コマンド呼び出し
    として誤抽出しない（`orchestune-provision` は実在しない
    `[project.scripts]` エントリだが、これはコマンドではなく
    `skills/orchestune-provision/SKILL.md` を指すスキル名としての言及
    であり、壊れたコマンド参照ではない）。この「引数必須」の扱いは
    地の文中のインラインコードスパンに限る（下のフェンス付きコード
    ブロックのテストと対になる）。"""
    text = "起票は `orchestune-provision` が担当します。\n"

    assert _iter_command_targets(text) == []


def test_standalone_bare_command_in_fenced_block_is_validated():
    """インラインコードスパンとは異なり、フェンス付きコードブロック内に
    単独で書かれた `orchestune`系コマンドは実行文脈が明確なので、
    引数がなくても検証対象に含める（リネーム/削除されたエントリポイントが
    引数なしの単独行で書かれた場合の検出漏れを防ぐ）。"""
    text = "```bash\norchestune-not-a-real-entrypoint\n```\n"

    targets = _iter_command_targets(text)

    assert targets == [
        ("orchestune-not-a-real-entrypoint", "orchestune-not-a-real-entrypoint")
    ]
    assert not _command_exists(targets[0][1], _known_uv_commands())


def test_standalone_real_command_in_fenced_block_is_accepted():
    text = "```bash\norchestune-dag\n```\n"

    targets = _iter_command_targets(text)

    assert targets == [("orchestune-dag", "orchestune-dag")]
    assert _command_exists(targets[0][1], _known_uv_commands())


def test_bare_unknown_word_is_not_extracted():
    """既知のプロジェクトエントリポイント名と一致しない先頭語（例:
    `orchestune.toml` のような設定ファイル名）を誤ってコマンド参照として
    抽出しない。"""
    text = "```text\norchestune.toml\n```\n"

    assert _iter_command_targets(text) == []


def test_missing_bare_entry_point_is_detected():
    """`orchestune-<name>` 命名規約に合致する素のコマンドは、
    `[project.scripts]` に現在存在するかどうかに関わらず抽出対象と
    なり、実在しない名前であれば `_command_exists` で検出される
    （リネーム/削除されたエントリポイントの検出漏れ防止）。"""
    text = "```bash\norchestune-not-a-real-entrypoint --help\n```\n"

    targets = _iter_command_targets(text)

    assert targets == [
        ("orchestune-not-a-real-entrypoint --help", "orchestune-not-a-real-entrypoint")
    ]
    assert not _command_exists(targets[0][1], _known_uv_commands())


def test_python_dash_c_invocation_is_not_validated_as_file():
    """`uv run python -c "print(1)"` のようなコード直接実行は、
    コード文字列をファイルパスとして誤検証しない。"""
    text = '```bash\nuv run python -c "print(1)"\n```\n'

    assert _iter_command_targets(text) == []


def test_python_option_with_operand_before_script_path_is_skipped():
    """`-W`/`-X` のように自身のオペランドを取るオプションの引数を
    スクリプトパスと誤認しない。"""
    text = "```bash\nuv run python -W ignore scripts/wait_for_review.py\n```\n"

    targets = _iter_command_targets(text)

    assert targets[0][1] == "scripts/wait_for_review.py"
    assert _command_exists(targets[0][1], _known_uv_commands())


def test_shell_prompt_prefix_is_stripped_before_matching():
    """`$ uv run <cmd>` のようなシェルプロンプト表記でも、
    プロンプト記号に阻まれず本体のコマンドを抽出・検証できることを
    確認する。"""
    text = "```bash\n$ uv run this-script-does-not-exist\n```\n"

    targets = _iter_command_targets(text)

    assert targets == [
        ("$ uv run this-script-does-not-exist", "this-script-does-not-exist")
    ]
    assert not _command_exists(targets[0][1], _known_uv_commands())


def test_powershell_prompt_prefix_is_stripped_before_matching():
    text = "```powershell\nPS> .\\scripts\\does-not-exist.ps1\n```\n"

    targets = _iter_command_targets(text)

    assert targets[0][1] == ".\\scripts\\does-not-exist.ps1"
    assert not _command_exists(targets[0][1], _known_uv_commands())


def test_python_module_invocation_is_not_validated_as_file():
    """`uv run python -m pytest` のようなモジュール実行は、`-m` の
    引数がファイルパスではないため検証対象から除外する（誤検知防止）。"""
    text = "```bash\nuv run python -m pytest\n```\n"

    assert _iter_command_targets(text) == []


def test_python_interpreter_option_before_script_path_is_skipped():
    text = "```bash\nuv run python -u scripts/wait_for_review.py --pr 1\n```\n"

    targets = _iter_command_targets(text)

    assert targets[0][1] == "scripts/wait_for_review.py"
    assert _command_exists(targets[0][1], _known_uv_commands())


def test_python_version_flag_alone_yields_no_target():
    text = "```bash\nuv run python --version\n```\n"

    assert _iter_command_targets(text) == []


def test_dependency_without_executable_is_rejected():
    """`pyyaml`/`pytest-cov`/`types-pyyaml` のように、依存パッケージ名では
    あっても実行可能ファイルを一切インストールしない名前は、依存表に
    載っているというだけで正当なコマンドとして誤って通過させてはならない
    （`uv run pyyaml` はCommand not foundになる）。"""
    known_commands = _known_uv_commands()

    for non_executable_dependency in ("pyyaml", "pytest-cov", "types-pyyaml"):
        assert not _command_exists(non_executable_dependency, known_commands)


def test_local_ci_developer_structure():
    """local-ci-developer スキルの references 分割と薄いルータ構造を検証する。"""
    skill_dir = SKILLS_ROOT / "local-ci-developer"
    skill_md = skill_dir / "SKILL.md"
    assert skill_md.is_file()

    skill_lines = len(skill_md.read_text(encoding="utf-8").splitlines())
    assert skill_lines < 100, f"SKILL.md must be under 100 lines, got {skill_lines}"

    assert (skill_dir / "references" / "tdd.md").is_file()
    assert (skill_dir / "references" / "pr.md").is_file()
    assert (skill_dir / "references" / "review-loop.md").is_file()

    skill_content = skill_md.read_text(encoding="utf-8")
    for forbidden_label in (
        "status:in-progress",
        "status:not-needed",
        "status:blocked-human-review",
    ):
        assert (
            forbidden_label not in skill_content
        ), f"SKILL.md must not contain direct label string {forbidden_label}"

    md_files = sorted(skill_dir.rglob("*.md"))
    total_lines = sum(len(p.read_text(encoding="utf-8").splitlines()) for p in md_files)
    assert (
        total_lines <= 220
    ), f"local-ci-developer must stay at or below 220 lines, got {total_lines}"
    total_bytes = sum(len(p.read_bytes()) for p in md_files)
    assert (
        total_bytes <= 14000
    ), f"local-ci-developer must stay at or below 14000 bytes, got {total_bytes}"
    long_lines = [
        (str(p.relative_to(REPO_ROOT)), lineno, len(line))
        for p in md_files
        for lineno, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
        if len(line) > 400
    ]
    assert (
        not long_lines
    ), f"local-ci-developer lines must be <= 400 chars: {long_lines}"


def test_workflow_template_structure():
    """workflow-template スキルの references 分割と薄いルータ構造を検証する。"""
    skill_dir = SKILLS_ROOT / "workflow-template"
    skill_md = skill_dir / "SKILL.md"
    assert skill_md.is_file()

    skill_lines = len(skill_md.read_text(encoding="utf-8").splitlines())
    assert skill_lines < 100, f"SKILL.md must be under 100 lines, got {skill_lines}"

    assert (skill_dir / "references" / "tdd.md").is_file()
    assert (skill_dir / "references" / "pr.md").is_file()
    assert (skill_dir / "references" / "review-loop.md").is_file()
    assert (skill_dir / "references" / "review-protocols.md").is_file()

    skill_content = skill_md.read_text(encoding="utf-8")
    for forbidden_label in (
        "status:in-progress",
        "status:not-needed",
        "status:blocked-human-review",
    ):
        assert (
            forbidden_label not in skill_content
        ), f"SKILL.md must not contain direct label string {forbidden_label}"

    md_files = sorted(skill_dir.rglob("*.md"))
    total_lines = sum(len(p.read_text(encoding="utf-8").splitlines()) for p in md_files)
    assert (
        total_lines <= 320
    ), f"workflow-template total markdown lines must be <= 320, got {total_lines}"
    total_bytes = sum(len(p.read_bytes()) for p in md_files)
    assert (
        total_bytes <= 27000
    ), f"workflow-template total bytes must be <= 27000, got {total_bytes}"
    routine_bytes = sum(
        len(p.read_bytes()) for p in md_files if p.name != "review-protocols.md"
    )
    assert (
        routine_bytes <= 16000
    ), f"workflow-template routine-path bytes must be <= 16000, got {routine_bytes}"


@pytest.mark.parametrize("skill_name", ["local-ci-developer", "workflow-template"])
def test_worker_skills_forbid_direct_label_operations(skill_name: str):
    """Worker skills must avoid status:* label references and unconstrained label mutation flags."""
    skill_dir = SKILLS_ROOT / skill_name

    for md_file in skill_dir.rglob("*.md"):
        file_text = md_file.read_text(encoding="utf-8")
        status_labels = re.findall(r"\bstatus:[a-zA-Z0-9_-]+", file_text)
        # Review skip warns about the engine's gate; it never mutates labels.
        if md_file.name == "review-loop.md":
            status_labels = [
                label
                for label in status_labels
                if label != "status:blocked-human-review"
            ]
        assert (
            not status_labels
        ), f"{md_file} must not contain status label references: {status_labels}"

        for line in file_text.splitlines():
            line_lower = line.lower()
            if any(
                cmd in line_lower
                for cmd in (
                    "--add-label",
                    "--remove-label",
                    "add_label",
                    "remove_label",
                )
            ):
                assert any(
                    guard in line_lower
                    for guard in ("never", "no direct", "prohibit", "forbidden")
                ), f"{md_file} contains label mutation command outside prohibition admonition: {line}"


@pytest.mark.parametrize("skill_name", ["local-ci-developer", "workflow-template"])
def test_worker_skills_document_all_outcome_record_patterns(skill_name: str):
    """Worker skills route all outcomes through complete."""
    skill_dir = SKILLS_ROOT / skill_name
    skill_md = skill_dir / "SKILL.md"
    skill_text = skill_md.read_text(encoding="utf-8")

    assert (
        "orchestune agent complete --apply --issue <N> --result not-needed"
        in skill_text
    )
    assert (
        "orchestune agent complete --apply --issue <N> --pr <PR> --result done"
        in skill_text
    )
    assert (
        "orchestune agent complete --apply --issue <N> --result blocked --reason <REASON>"
        in skill_text
    )
    assert "<!-- orchestune:outcome -->" not in skill_text


@pytest.mark.parametrize("skill_name", ["local-ci-developer", "workflow-template"])
def test_workflow_skills_document_isolated_worktree_operations(skill_name: str):
    """変更作業はリポジトリ直下の隔離 worktree で完結させる。"""
    skill_dir = SKILLS_ROOT / skill_name
    skill_content = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    worktree_reference = skill_dir / "references" / "worktree.md"

    assert worktree_reference.is_file()
    assert "references/worktree.md" in skill_content

    worktree_content = worktree_reference.read_text(encoding="utf-8")

    if skill_name == "local-ci-developer":
        assert "orchestune agent claim" in worktree_content
        assert "uv sync" in worktree_content
    else:
        assert "orchestune agent claim" in worktree_content
        assert (
            "orchestune agent claim <issue_number> --apply --resume <claim_id>"
            in worktree_content
        )
        assert "<worktree_path>" in worktree_content
        assert "<INSTALL_COMMAND>" in worktree_content

    assert "git worktree remove" not in worktree_content
    assert "orchestune agent complete" in worktree_content


def test_all_skills_english_only():
    """All skill instructions and references must contain English prose only (no Japanese or CJK fullwidth characters)."""
    cjk_pattern = re.compile(
        r"[\u3000-\u303F\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FFF\uFF01-\uFF60\uFFE0-\uFFE6]"
    )
    for skill_md in sorted(SKILLS_ROOT.glob("**/*.md")):
        if "resources" in skill_md.parts:
            continue
        text = skill_md.read_text(encoding="utf-8")
        matches = cjk_pattern.findall(text)
        assert not matches, f"{skill_md.relative_to(REPO_ROOT)} contains {len(matches)} Japanese/CJK characters: {''.join(matches[:20])}..."


def test_local_ci_developer_preflight_and_backend_selection():
    """local-ci-developer defines execution environment preflight commands."""
    skill_dir = SKILLS_ROOT / "local-ci-developer"
    skill_md = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    tdd_md = (skill_dir / "references" / "tdd.md").read_text(encoding="utf-8")

    assert "uv --version" in skill_md
    assert "uv lock --check" in skill_md
    assert "gitleaks version" in skill_md
    assert "gh auth status" in skill_md
    assert "orchestune agent workflow next" in skill_md
    assert "orchestune agent workflow --help" in skill_md
    assert "uv lock --check" in tdd_md
    assert "uv sync" in tdd_md


def test_workflow_template_preflight_and_backend_selection():
    """workflow-template defines execution environment preflight placeholders."""
    skill_dir = SKILLS_ROOT / "workflow-template"
    skill_md = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    tdd_md = (skill_dir / "references" / "tdd.md").read_text(encoding="utf-8")

    assert "<PREFLIGHT_CHECK_COMMAND>" in skill_md
    assert "<INSTALL_COMMAND>" in tdd_md


@pytest.mark.parametrize("skill_name", ["local-ci-developer", "workflow-template"])
def test_worker_skills_plan_approval_and_reviewer_selection(skill_name: str):
    skill = (SKILLS_ROOT / skill_name / "SKILL.md").read_text(encoding="utf-8")
    plan = next(
        line for line in skill.splitlines() if "**Plan Approval (Step 1)**" in line
    )
    reviewer_target = skill if skill_name == "local-ci-developer" else plan
    review_target = (
        skill
        if skill_name == "local-ci-developer"
        else next(
            line
            for line in skill.splitlines()
            if "**Review Execution (Step 11)**" in line
        )
    )
    assert "orchestune review resolve-bot --target" in reviewer_target
    assert "reviewer-bot" in reviewer_target and "reviewer_by_target" in reviewer_target
    assert "orchestune.toml" in reviewer_target and "pyproject.toml" in reviewer_target
    assert (
        "claude-cli" in reviewer_target
        and "codex-cli" in reviewer_target
        and "agy-cli" in reviewer_target
        and "grok-cli" in reviewer_target
    )
    assert "--bot-name skip" in reviewer_target
    assert "--switch-reviewer" in review_target
    assert "--bot-name skip" in review_target
    loop = (SKILLS_ROOT / skill_name / "references/review-loop.md").read_text(
        encoding="utf-8"
    )
    assert "--switch-reviewer" in loop
    assert "--bot-name skip" in loop
    assert "review_target_sha" in loop and "orchestune-review-judgments" in loop
    assert "review_head_mismatch" in loop
    completion = next(
        line for line in skill.splitlines() if "**Outcome Declaration**" in line
    )
    assert "--reviewer" in completion and "--review-reply" in completion


@pytest.mark.parametrize("skill_name", ["local-ci-developer", "workflow-template"])
def test_worker_skills_require_posting_review_reply_as_pr_comment(skill_name: str):
    """指摘対応の返信は PR コメントへ一本化し、Step 12 の前提にする (#1197)。"""
    loop = (SKILLS_ROOT / skill_name / "references/review-loop.md").read_text(
        encoding="utf-8"
    )
    assert "review-results" not in loop
    assert "gh pr comment <PR_NUMBER> --body-file <session-dir>/review-reply.md" in loop
    assert "--body-file" in loop
    assert "--issue <N> --result blocked --reason review-round-limit" in loop

    skill = (SKILLS_ROOT / skill_name / "SKILL.md").read_text(encoding="utf-8")
    review_step = next(
        line for line in skill.splitlines() if "**Automated LLM PR Review**" in line
    )
    assert "review-reply" in review_step


_CI_ENTRYPOINT_LINE = "`./scripts/local-ci.sh` / `.\\\\scripts\\\\local-ci.ps1`"


_REVIEW_PROTOCOLS_PATH = REPO_ROOT / "docs" / "en" / "review-protocols.md"
_REVIEW_PROTOCOLS_LINK = "../../../docs/en/review-protocols.md"


def _review_protocol_source(skill_name: str) -> str:
    """Canonical source of the low-frequency review protocols for a skill.

    local-ci-developer externalizes them to docs/en/review-protocols.md;
    workflow-template stays self-contained via sibling references/review-protocols.md.
    """
    loop = (SKILLS_ROOT / skill_name / "references/review-loop.md").read_text(
        encoding="utf-8"
    )
    if skill_name == "local-ci-developer":
        assert (
            _REVIEW_PROTOCOLS_LINK in loop
        ), "local-ci-developer review-loop.md must link docs/en/review-protocols.md"
        return _REVIEW_PROTOCOLS_PATH.read_text(encoding="utf-8")
    assert (
        "review-protocols.md#" in loop
    ), "workflow-template review-loop.md must link sibling review-protocols.md"
    return (SKILLS_ROOT / skill_name / "references/review-protocols.md").read_text(
        encoding="utf-8"
    )


def _section_after_heading(text: str, heading_text: str) -> str:
    """Text between a heading (## or ### level) and the next heading."""
    lines = text.splitlines()
    start = next(
        (
            i
            for i, line in enumerate(lines)
            if line.startswith("#") and heading_text in line
        ),
        None,
    )
    assert start is not None, f"missing section heading: {heading_text}"
    body_lines = []
    for line in lines[start + 1 :]:
        if line.startswith("## ") or line.startswith("### "):
            break
        body_lines.append(line)
    return "\n".join(body_lines)


def _no_rereview_block(loop: str) -> str:
    """The No re-review paragraph, which may span several wrapped lines."""
    lines = loop.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("No re-review"))
    block = [lines[start]]
    for line in lines[start + 1 :]:
        if line.startswith("## ") or line.startswith("### "):
            break
        block.append(line)
    return "\n".join(block)


def _mcp_posting_section(skill_name: str) -> str:
    source = _review_protocol_source(skill_name)
    return _section_after_heading(source, "MCP posting (GitHub MCP / App)")


@pytest.mark.parametrize("skill_name", ["local-ci-developer", "workflow-template"])
def test_review_loop_defines_mcp_combined_rereview_posting(skill_name: str):
    """MCP 経路の結合コメント用マーカーおよび必須オプションを検証する (#1206)。"""
    section = _mcp_posting_section(skill_name)

    assert "`issue_comments`" in section
    assert "`@<bot> review`" in section
    for marker in (
        "<!-- orchestune:review-trigger bot=<bot> -->",
        "<!-- orchestune:review-round <n> -->",
        "<!-- orchestune:review-head <40-hex HEAD SHA> -->",
    ):
        assert marker in section, marker
    assert "--review-state-file" in section


@pytest.mark.parametrize("skill_name", ["local-ci-developer", "workflow-template"])
def test_review_loop_documents_snapshot_round_evidence_contract(skill_name: str):
    """MCP/オフライン経路の snapshot / receipt / reply_validation 契約キーを検証する (#1210)。"""
    section = _mcp_posting_section(skill_name)
    for token in (
        "`snapshot_version`",
        "`head_before`/`head_after`",
        "`--max-snapshot-age`",
        "--validate-request",
        "review-request.json",
        "`validation_status: valid`",
        "`already_posted`",
        "`--max-rounds`",
        "`--switch-reviewer`",
        "`trigger_body`",
        "`reply_validation`",
        "`trigger_head_verified`",
    ):
        assert token in section, token


_DOC_COMMAND = re.compile(
    r"uv(?: --cache-dir \S+)? run python scripts/wait_for_review\.py"
    r"(?P<args>[^`\n]*--review-state-file[^`\n]*)"
)


@pytest.mark.parametrize("skill_name", ["local-ci-developer", "workflow-template"])
def test_documented_offline_commands_are_accepted_by_the_real_parser(skill_name: str):
    """文書の例コマンドは実際の CLI 契約 (review_cli.parse_args) に通る (#1210)。"""
    import shlex

    from scripts.review_cli import parse_args

    source = _review_protocol_source(skill_name)
    commands = [m["args"] for m in _DOC_COMMAND.finditer(source)]
    assert len(commands) >= 2, "loop evaluation and --validate-request examples"
    for args in commands:
        text = (
            args.replace("<PR_NUMBER>", "1")
            .replace("<bot>", "claude")
            .replace("<n>", "2")
            .replace("<session-dir>", "/session")
            .replace("[", "")
            .replace("]", "")
        )
        namespace = parse_args(shlex.split(text), stall_grace_default=600)
        assert namespace.review_state_file == "/session/review-state.json"
    flags = {"--validate-request" in a for a in commands}
    assert flags == {True, False}


@pytest.mark.parametrize("skill_name", ["local-ci-developer", "workflow-template"])
def test_review_loop_keeps_cli_body_file_contract_separate_from_mcp(skill_name: str):
    loop = (SKILLS_ROOT / skill_name / "references/review-loop.md").read_text(
        encoding="utf-8"
    )
    assert "`--body-file`" in loop


def test_review_loop_sources_preserve_shared_judgment_example():
    paths = [
        SKILLS_ROOT / name / "references/review-loop.md"
        for name in ("local-ci-developer", "workflow-template")
    ]
    from orchestune.review.judgment import parse_judgments

    # Local repository procedures can evolve independently of the distributed
    # template; preserve their machine-readable judgment contract, not prose copies.
    examples = []
    for path in paths:
        text = path.read_text(encoding="utf-8")
        example = re.search(
            r"````markdown\n(<!-- orchestune:review-reply -->\n.*?)````", text, re.S
        )
        assert example
        examples.append(parse_judgments(example[1]))
    assert examples[0] == examples[1]


@pytest.mark.parametrize("skill_name", ["local-ci-developer", "workflow-template"])
def test_skill_markdown_total_lines_stay_within_bloat_limit(skill_name: str):
    total = sum(
        len(path.read_text(encoding="utf-8").splitlines())
        for path in (SKILLS_ROOT / skill_name).rglob("*.md")
    )
    assert total <= 500, f"{skill_name} skill markdown is {total} lines (limit 500)"


def test_agents_rules_allow_single_mcp_combined_post_only():
    """AGENTS.md と review-loop.md / review-protocols.md の参照整合を検証する。"""
    rules = (REPO_ROOT / ".agents/AGENTS.md").read_text(encoding="utf-8")
    canonical = "../skills/local-ci-developer/references/review-loop.md"
    assert canonical in rules
    loop = (REPO_ROOT / ".agents" / canonical).resolve().read_text(encoding="utf-8")
    assert _REVIEW_PROTOCOLS_LINK in loop
    assert _REVIEW_PROTOCOLS_PATH.is_file()
    assert "file:///" not in rules


@pytest.mark.parametrize("skill_name", ["local-ci-developer", "workflow-template"])
def test_issue_footprint_example_selects_file_reservation(skill_name: str):
    """起票例を claim/parser へ渡し、実ファイル単位の予約として解釈できる。"""
    from orchestune.claim.contracts import ReservationKind
    from orchestune.claim.preflight import _resolve_reservation_kind
    from orchestune.issue_parsing import FOOTPRINT_BLOCK_PATTERN, parse_task_from_issue
    from orchestune.models import IssueRecord

    text = (SKILLS_ROOT / skill_name / "references" / "worktree.md").read_text(
        encoding="utf-8"
    )
    match = FOOTPRINT_BLOCK_PATTERN.search(text)
    assert (
        match is not None
    ), f"{skill_name} 起票手順に機械可読な Footprint YAML の例が必要"
    issue = IssueRecord(1044, "Example", match.group(0), (), "2026-09-27")
    task = parse_task_from_issue(issue)
    assert not task.yaml_error
    assert task.footprint
    assert _resolve_reservation_kind(issue) == ReservationKind.FOOTPRINT
    for path in task.footprint:
        assert not Path(path).is_absolute()
        assert ".." not in Path(path).parts
        if skill_name == "local-ci-developer":
            assert (REPO_ROOT / path).is_file()
        else:
            assert path.startswith("<") and path.endswith(">")
            assert not any(
                p in path
                for p in ("skills/", "orchestune/", "tests/test_skill_commands.py")
            )


def test_workflow_template_declares_footprint_before_claim():
    """workflow-template が claim 前の footprint 宣言手順を含んでいることを検証する。"""
    skill_text = (SKILLS_ROOT / "workflow-template" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    worktree_text = (
        SKILLS_ROOT / "workflow-template" / "references" / "worktree.md"
    ).read_text(encoding="utf-8")

    # ## Initial Footprint が ## Development Steps より前にある
    assert "## Initial Footprint" in skill_text
    assert "## Development Steps" in skill_text
    assert skill_text.index("## Initial Footprint") < skill_text.index(
        "## Development Steps"
    )

    # Step 1/2/2.5 の各行が footprint に言及している
    lines_by_step = {}
    for line in skill_text.splitlines():
        for step in ("1", "2", "2.5"):
            if f"| **{step}** |" in line:
                lines_by_step[step] = line
    assert set(lines_by_step.keys()) == {"1", "2", "2.5"}
    for step, line in lines_by_step.items():
        assert (
            "footprint" in line.lower()
        ), f"Step {step} line must mention footprint: {line}"

    # worktree.md に ../SKILL.md#initial-footprint-before-issue-creation-or-claim へのリンクがある
    assert (
        "../SKILL.md#initial-footprint-before-issue-creation-or-claim" in worktree_text
    )
    assert "`footprint: []`" in worktree_text

    # Step 2.6 に言及していない
    assert "Step 2.6" not in skill_text
    assert "Step 2.6" not in worktree_text


@pytest.mark.parametrize("skill_name", ["local-ci-developer", "workflow-template"])
def test_review_loop_defines_review_reply_marker_contract(skill_name: str):
    """同一bot名義の返信を証跡から除外する返信マーカーの手順 (#1207)。"""
    from orchestune.review.judgment import parse_judgments
    from orchestune.review.markers import is_review_reply, review_reply_marker

    loop = (SKILLS_ROOT / skill_name / "references/review-loop.md").read_text(
        encoding="utf-8"
    )
    marker = review_reply_marker()
    no_rereview = _no_rereview_block(loop)
    assert marker in no_rereview
    assert "gh pr comment <PR_NUMBER> --body-file <session-dir>/review-reply.md" in (
        no_rereview
    )
    assert "complete --review-reply" in no_rereview
    assert "`@<bot> review`" in no_rereview
    assert "`wait_for_review.py --body-file`" in no_rereview

    # 例は正規マーカーを先頭に持ち、判断表がちょうど1つパースできる
    example = re.search(
        r"````markdown\n(<!-- orchestune:review-reply -->\n.*?)````", loop, re.S
    )
    assert example, "reply example with the canonical marker is missing"
    assert is_review_reply(example[1])
    assert "Round 5/5" in example[1]
    assert parse_judgments(example[1])["findings"][0]["judgment"] == "adopt"


def _terminal_posting_section(skill_name: str) -> str:
    source = _review_protocol_source(skill_name)
    return _section_after_heading(source, "Terminal judgment posting (round limit)")


@pytest.mark.parametrize("skill_name", ["local-ci-developer", "workflow-template"])
def test_review_loop_defines_terminal_judgment_posting_contract(skill_name: str):
    """上限到達時のフォローアップIssue形式・判断表契約・completeコマンドを検証する (#1215, #1277)。"""
    section = _terminal_posting_section(skill_name)
    loop = (SKILLS_ROOT / skill_name / "references/review-loop.md").read_text(
        encoding="utf-8"
    )

    for token in (
        "`MAX_REVIEW_ROUNDS`",
        "`judgment: adopt`",
        "`needs_information`",
        "`status: unresolved`",
        "`depends_on: []`",
        "`blocked-by #<source Issue>`",
        "`status: deferred`",
        "`evidence`",
        "--max-rounds",
        "orchestune agent complete --apply --issue <N> --pr <PR> --result done --reviewer <bot> --review-reply <session-dir>/review-reply.md",
        "orchestune agent complete --apply --issue <N> --result blocked --reason review-round-limit",
        "gh pr comment <PR_NUMBER> --body-file <session-dir>/review-reply.md",
        "`issue_comments`",
    ):
        assert token in section, token
    assert "`depends_on: [<source subtask_id>]`" not in section
    assert "Terminal judgment posting" in loop


@pytest.mark.parametrize("skill_name", ["local-ci-developer", "workflow-template"])
def test_review_loop_terminal_reply_example_contract(skill_name: str):
    """終端返信例の marker / schema / coverage / trigger-exclusion 検証 (#1215)。"""
    from orchestune.review.judgment import parse_judgments, validate_coverage
    from orchestune.review.markers import is_review_reply

    loop = (SKILLS_ROOT / skill_name / "references/review-loop.md").read_text(
        encoding="utf-8"
    )
    example_match = re.search(
        r"````markdown\n(<!-- orchestune:review-reply -->\n.*?)````", loop, re.S
    )
    assert example_match, "reply example with canonical marker is missing"
    example = example_match[1]

    # 先頭 reply marker
    assert is_review_reply(example)
    assert "Round 5/5" in example

    # 再レビュー誘発要素の排除
    assert "@" not in example
    assert "review-trigger" not in example
    assert "review-round" not in example
    assert "review-head" not in example
    assert "review-selection" not in example

    # 判断表パースと Round 5 検証
    judgments = parse_judgments(example)
    assert judgments["round"] == 5
    assert judgments["findings"][0]["judgment"] == "adopt"
    assert judgments["findings"][0]["status"] == "resolved"

    # 人工 review 結果との coverage 照合
    artificial_result = {
        "round": 5,
        "review_items": [],
        "inline_comments": [
            {
                "id": 123,
                "kind": "inline_comment",
                "provenance": "current",
                "body": "Fix regression in interface contract",
            }
        ],
    }
    validate_coverage(judgments, artificial_result)


@pytest.mark.parametrize("skill_name", ["local-ci-developer", "workflow-template"])
def test_review_loop_wait_process_guidance_and_anti_patterns(skill_name: str):
    """単一プロセス待機コマンドと禁止パターンを検証する (#1481)。"""
    loop = (
        (SKILLS_ROOT / skill_name / "references/review-loop.md").read_text(
            encoding="utf-8"
        )
        + "\n"
        + _review_protocol_source(skill_name)
    )

    assert "`pgrep -f`" in loop and "`pkill -f`" in loop
    assert "wait_for_review.py" in loop
    assert "--output-file" in loop
    assert "--no-post --round" in loop
    assert '`wait "$PID"`' in loop
    assert "`kill -0`" in loop


@pytest.mark.parametrize("skill_name", ["local-ci-developer", "workflow-template"])
def test_read_evidence_completion_command_is_documented(skill_name):
    skill = SKILLS_ROOT / skill_name
    combined = "\n".join(
        path.read_text(encoding="utf-8")
        for path in [skill / "SKILL.md", *sorted((skill / "references").glob("*.md"))]
    )
    assert "orchestune agent complete" in combined and "--read-evidence" in combined


def _github_heading_slug(heading: str) -> str:
    slug = heading.strip().lower()
    slug = re.sub(r"[^a-z0-9\s-]", "", slug)
    return re.sub(r"\s", "-", slug)


def test_review_loop_external_protocol_links_resolve_to_headings():
    """review-loop.md から docs/en/review-protocols.md へのアンカーリンク先見出しの存在を検証する。"""
    loop = (
        SKILLS_ROOT / "local-ci-developer" / "references" / "review-loop.md"
    ).read_text(encoding="utf-8")
    anchors = re.findall(
        r"\.\./\.\./\.\./docs/en/review-protocols\.md#([a-z0-9-]+)", loop
    )
    assert "local-cli-and-subagent-review-backends-without-github-app" in anchors
    assert "exit-codes-and-sha-verification" in anchors

    protocol_text = _REVIEW_PROTOCOLS_PATH.read_text(encoding="utf-8")
    heading_slugs = {
        _github_heading_slug(m.group(1))
        for m in re.finditer(r"^#{1,6}\s+(.+)$", protocol_text, re.MULTILINE)
    }
    missing = [anchor for anchor in anchors if anchor not in heading_slugs]
    assert not missing, f"Broken review-protocols.md anchors: {missing}"


def test_workflow_template_sibling_protocol_links_resolve_to_headings():
    """workflow-template review-loop.md から sibling review-protocols.md へのアンカー整合を検証する。"""
    refs = SKILLS_ROOT / "workflow-template" / "references"
    loop = (refs / "review-loop.md").read_text(encoding="utf-8")
    anchors = re.findall(r"review-protocols\.md#([a-z0-9-]+)", loop)
    assert "exit-codes-and-sha-verification" in anchors
    assert "terminal-judgment-posting-round-limit" in anchors
    assert "local-cli-and-subagent-review-backends-without-github-app" in anchors

    protocol_text = (refs / "review-protocols.md").read_text(encoding="utf-8")
    heading_slugs = {
        _github_heading_slug(m.group(1))
        for m in re.finditer(r"^#{1,6}\s+(.+)$", protocol_text, re.MULTILINE)
    }
    missing = [anchor for anchor in anchors if anchor not in heading_slugs]
    assert (
        not missing
    ), f"Broken workflow-template review-protocols.md anchors: {missing}"


@pytest.mark.parametrize("skill_name", ["local-ci-developer", "workflow-template"])
def test_review_loop_defines_local_cli_and_subagent_backends_contract(skill_name: str):
    """Local CLI / Subagent レビューバックエンドの機械可読コマンド契約を検証する。"""
    source = _review_protocol_source(skill_name)
    section = _section_after_heading(
        source, "Local CLI and Subagent Review Backends (without GitHub App)"
    )
    for token in (
        "orchestune review local",
        "orchestune review record-subagent",
        "--local-review-evidence",
        "local-review-evidence.json",
        "subagent-review-input.json",
        "orchestune-review-judgments",
    ):
        assert token in section, token

    if skill_name == "local-ci-developer":
        loop = (SKILLS_ROOT / skill_name / "references/review-loop.md").read_text(
            encoding="utf-8"
        )
        assert (
            "../../../docs/en/review-protocols.md"
            "#local-cli-and-subagent-review-backends-without-github-app"
        ) in loop
        assert "### Local CLI and Subagent Review Backends" not in loop


def test_round5_post_limit_followup_documented_in_skills_and_protocols() -> None:
    targets = (
        SKILLS_ROOT / "local-ci-developer" / "references" / "review-loop.md",
        SKILLS_ROOT / "workflow-template" / "references" / "review-loop.md",
        REPO_ROOT / "docs" / "en" / "review-protocols.md",
        REPO_ROOT / "docs" / "ja" / "review-protocols.md",
    )
    for path in targets:
        text = path.read_text(encoding="utf-8")
        assert (
            "--post-limit-followup" in text
        ), f"{path} must document --post-limit-followup"
        assert "review-round-limit" in text, f"{path} must keep blocked fallback"

    for protocol_path in (
        REPO_ROOT / "docs" / "en" / "review-protocols.md",
        REPO_ROOT / "docs" / "ja" / "review-protocols.md",
    ):
        protocol_text = protocol_path.read_text(encoding="utf-8")
        assert "Round 6+" in protocol_text, f"{protocol_path} must document Round 6+"
        assert (
            "review_head_mismatch" in protocol_text
        ), f"{protocol_path} must explain review_head_mismatch on manual Round 6+"
        assert (
            "commit_id" in protocol_text
        ), f"{protocol_path} must qualify commit-bound manual Round 6+ reviews"


def test_orchestune_provision_skill_splits_connector_v2_reference() -> None:
    """orchestune-provision keeps SKILL.md slim and delegates Connector v2 details."""
    skill_dir = SKILLS_ROOT / "orchestune-provision"
    skill_md = skill_dir / "SKILL.md"
    connector_ref = skill_dir / "references" / "connector-v2.md"

    assert skill_md.is_file()
    assert connector_ref.is_file()

    skill_text = skill_md.read_text(encoding="utf-8")
    skill_lines = len(skill_text.splitlines())
    assert (
        skill_lines <= 100
    ), f"orchestune-provision/SKILL.md must stay <= 100 lines, got {skill_lines}"
    assert "references/connector-v2.md" in skill_text

    connector_text = connector_ref.read_text(encoding="utf-8")
    for token in (
        "--connector-preview-json",
        "--connector-reconcile-json",
        "--connector-verify-json",
        "approval_digest",
        "--expected-digest",
        "ObservationEnvelope",
    ):
        assert token in connector_text, f"connector-v2.md missing {token!r}"


def test_orchestune_entrypoint_skill_stays_slim_and_delegates_references() -> None:
    """orchestune/SKILL.md stays concise and delegates details to references/."""
    skill_dir = SKILLS_ROOT / "orchestune"
    skill_md = skill_dir / "SKILL.md"
    routing_ref = skill_dir / "references" / "routing.md"
    decomposition_ref = skill_dir / "references" / "decomposition.md"

    assert skill_md.is_file()
    assert routing_ref.is_file()
    assert decomposition_ref.is_file()

    skill_text = skill_md.read_text(encoding="utf-8")
    skill_lines = len(skill_text.splitlines())
    assert (
        skill_lines <= 80
    ), f"orchestune/SKILL.md must stay <= 80 lines, got {skill_lines}"
    assert "references/routing.md" in skill_text
    assert "references/decomposition.md" in skill_text

    routing_text = routing_ref.read_text(encoding="utf-8")
    assert "Connector Observation Contract" in routing_text
    assert "claim_state" in routing_text

    decomposition_text = decomposition_ref.read_text(encoding="utf-8")
    assert "references/connector-v2.md" in decomposition_text
