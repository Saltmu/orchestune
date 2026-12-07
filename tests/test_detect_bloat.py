from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "detect_bloat.py"


def _load_script() -> Any:
    spec = importlib.util.spec_from_file_location(
        "detect_bloat_under_test", SCRIPT_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _write_config(root: Path) -> None:
    (root / "pyproject.toml").write_text(
        """
[tool.detect-bloat]
code_paths = ["orchestune"]
test_paths = ["tests"]
skills_path = "skills"
code_file_lines = 100
test_file_lines = 100
skill_directory_lines = 50
function_lines = 10
""".lstrip(),
        encoding="utf-8",
    )


def test_large_function_is_reported_even_when_its_file_is_small(tmp_path: Path) -> None:
    detect_bloat = _load_script()
    _write_config(tmp_path)
    source_dir = tmp_path / "orchestune"
    source_dir.mkdir()
    source_dir.joinpath("small.py").write_text(
        "def too_long():\n" + "    pass\n" * 11,
        encoding="utf-8",
    )

    reports = detect_bloat.scan_project(tmp_path)

    assert [(report.category, report.symbol, report.lines) for report in reports] == [
        ("function", "too_long", 12)
    ]


def test_function_sloc_excludes_docstrings_comments_and_blank_lines(
    tmp_path: Path,
) -> None:
    detect_bloat = _load_script()
    _write_config(tmp_path)
    source_dir = tmp_path / "orchestune"
    source_dir.mkdir()
    # 18 lines total, but only 4 executable lines (def + 3 pass)
    code = (
        "def with_doc_and_comments():\n"
        '    """This is a docstring.\n'
        "    It spans multiple lines.\n"
        "    Explaining the architecture.\n"
        '    """\n'
        "    # Line 1 comment\n"
        "    # Line 2 comment\n"
        "    # Line 3 comment\n"
        "\n"
        "    pass\n"
        "\n"
        "    # Another comment\n"
        "    pass\n"
        "\n"
        "    pass\n"
    )
    source_dir.joinpath("documented.py").write_text(code, encoding="utf-8")

    reports = detect_bloat.scan_project(tmp_path)

    # Function has 4 SLOC (limit is 10), so no function warning should be emitted
    assert [report for report in reports if report.category == "function"] == []


def test_function_sloc_reports_when_executable_lines_exceed_limit(
    tmp_path: Path,
) -> None:
    detect_bloat = _load_script()
    _write_config(tmp_path)
    source_dir = tmp_path / "orchestune"
    source_dir.mkdir()
    # 25 lines total, 12 executable lines (def + 11 pass) with docstring and comments
    code = (
        "def large_with_doc():\n"
        '    """Long docstring.\n'
        "    Line 2.\n"
        '    """\n'
        "    # Some comment\n"
        "\n" + "    pass\n" * 11
    )
    source_dir.joinpath("large_doc.py").write_text(code, encoding="utf-8")

    reports = detect_bloat.scan_project(tmp_path)

    assert [(report.category, report.symbol, report.lines) for report in reports] == [
        ("function", "large_with_doc", 12)
    ]


def test_skill_directory_counts_all_markdown_including_references(
    tmp_path: Path,
) -> None:
    detect_bloat = _load_script()
    _write_config(tmp_path)
    reference_dir = tmp_path / "skills" / "sample" / "references"
    reference_dir.mkdir(parents=True)
    reference_dir.parent.joinpath("SKILL.md").write_text(
        "base\n" * 30, encoding="utf-8"
    )
    reference_dir.joinpath("details.md").write_text("detail\n" * 21, encoding="utf-8")

    reports = detect_bloat.scan_project(tmp_path)

    report_summary = [
        (report.category, report.path.name, report.lines) for report in reports
    ]
    assert report_summary == [("skill", "sample", 51)]


def test_tests_are_reported_as_warnings(tmp_path: Path) -> None:
    detect_bloat = _load_script()
    _write_config(tmp_path)
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    tests_dir.joinpath("test_large.py").write_text("pass\n" * 101, encoding="utf-8")

    reports = detect_bloat.scan_project(tmp_path)

    report_summary = [
        (report.category, report.path.name, report.lines) for report in reports
    ]
    assert report_summary == [("test", "test_large.py", 101)]


def test_code_file_sloc_excludes_docstrings_comments_and_blank_lines(
    tmp_path: Path,
) -> None:
    detect_bloat = _load_script()
    _write_config(tmp_path)
    source_dir = tmp_path / "orchestune"
    source_dir.mkdir()
    # 150 total lines, but only 20 executable lines (limit is 100)
    code = (
        '"""Module docstring.\n'
        + "Docstring line.\n" * 50
        + '"""\n'
        + "# Comment line\n" * 50
        + "\n" * 30
        + "pass\n" * 20
    )
    source_dir.joinpath("module_with_docs.py").write_text(code, encoding="utf-8")

    reports = detect_bloat.scan_project(tmp_path)

    assert [report for report in reports if report.category == "code"] == []


def test_test_file_sloc_excludes_docstrings_comments_and_blank_lines(
    tmp_path: Path,
) -> None:
    detect_bloat = _load_script()
    _write_config(tmp_path)
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    # 150 total lines, but only 20 executable lines (limit is 100)
    code = (
        '"""Test module docstring.\n'
        + "Docstring line.\n" * 50
        + '"""\n'
        + "# Comment line\n" * 50
        + "\n" * 30
        + "def test_something():\n"
        + "    pass\n" * 19
    )
    tests_dir.joinpath("test_with_docs.py").write_text(code, encoding="utf-8")

    reports = detect_bloat.scan_project(tmp_path)

    assert [report for report in reports if report.category == "test"] == []


def test_warn_only_returns_zero_when_bloat_is_detected(tmp_path: Path) -> None:
    detect_bloat = _load_script()
    _write_config(tmp_path)
    source_dir = tmp_path / "orchestune"
    source_dir.mkdir()
    source_dir.joinpath("large.py").write_text("pass\n" * 101, encoding="utf-8")

    assert detect_bloat.main(["--root", str(tmp_path), "--warn-only"]) == 0
    assert detect_bloat.main(["--root", str(tmp_path)]) == 1


def test_warn_only_tolerates_non_utf8_files(tmp_path: Path) -> None:
    detect_bloat = _load_script()
    _write_config(tmp_path)
    source_dir = tmp_path / "orchestune"
    source_dir.mkdir()
    source_dir.joinpath("invalid.py").write_bytes(b"\xff")

    assert detect_bloat.main(["--root", str(tmp_path), "--warn-only"]) == 0


def test_recorded_baseline_allows_unchanged_warnings(tmp_path: Path) -> None:
    detect_bloat = _load_script()
    _write_config(tmp_path)
    source_dir = tmp_path / "orchestune"
    source_dir.mkdir()
    source_dir.joinpath("large.py").write_text("pass\n" * 101, encoding="utf-8")
    baseline = tmp_path / "bloat-baseline.json"

    assert (
        detect_bloat.main(["--root", str(tmp_path), "--record-baseline", str(baseline)])
        == 0
    )
    assert (
        detect_bloat.main(["--root", str(tmp_path), "--baseline", str(baseline)]) == 0
    )

    snapshot = json.loads(baseline.read_text(encoding="utf-8"))
    assert snapshot == {
        "version": 1,
        "warnings": [
            {
                "category": "code",
                "limit": 100,
                "lines": 101,
                "path": "orchestune/large.py",
                "symbol": None,
            }
        ],
    }


def test_baseline_comparison_fails_for_new_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    detect_bloat = _load_script()
    _write_config(tmp_path)
    source_dir = tmp_path / "orchestune"
    source_dir.mkdir()
    baseline = tmp_path / "bloat-baseline.json"
    assert (
        detect_bloat.main(["--root", str(tmp_path), "--record-baseline", str(baseline)])
        == 0
    )
    source_dir.joinpath("large.py").write_text("pass\n" * 101, encoding="utf-8")

    assert (
        detect_bloat.main(["--root", str(tmp_path), "--baseline", str(baseline)]) == 1
    )
    assert (
        "[new] [code] orchestune/large.py has 101 lines (limit: 100)"
        in capsys.readouterr().out
    )


def test_baseline_comparison_fails_when_warning_grows(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    detect_bloat = _load_script()
    _write_config(tmp_path)
    source_dir = tmp_path / "orchestune"
    source_dir.mkdir()
    source = source_dir / "large.py"
    source.write_text("pass\n" * 101, encoding="utf-8")
    baseline = tmp_path / "bloat-baseline.json"
    assert (
        detect_bloat.main(["--root", str(tmp_path), "--record-baseline", str(baseline)])
        == 0
    )
    source.write_text("pass\n" * 102, encoding="utf-8")

    assert (
        detect_bloat.main(["--root", str(tmp_path), "--baseline", str(baseline)]) == 1
    )
    assert (
        "[worsened] [code] orchestune/large.py has 102 lines (was 101; limit: 100)"
        in capsys.readouterr().out
    )


def test_record_baseline_creates_parent_directory(tmp_path: Path) -> None:
    detect_bloat = _load_script()
    _write_config(tmp_path)
    baseline = tmp_path / ".orchestune" / "bloat-baseline.json"

    assert (
        detect_bloat.main(["--root", str(tmp_path), "--record-baseline", str(baseline)])
        == 0
    )
    assert json.loads(baseline.read_text(encoding="utf-8")) == {
        "version": 1,
        "warnings": [],
    }


def test_duplicate_warning_identities_are_compared_individually(tmp_path: Path) -> None:
    detect_bloat = _load_script()
    source = tmp_path / "orchestune" / "conditional.py"
    source.parent.mkdir()
    baseline_reports = [
        detect_bloat.BloatReport("function", source, 11, 10, "too_long"),
        detect_bloat.BloatReport("function", source, 12, 10, "too_long"),
    ]
    baseline = tmp_path / "bloat-baseline.json"
    detect_bloat.write_baseline(baseline, baseline_reports, tmp_path)

    regressions = detect_bloat.find_regressions(
        [
            detect_bloat.BloatReport("function", source, 11, 10, "too_long"),
            detect_bloat.BloatReport("function", source, 13, 10, "too_long"),
        ],
        detect_bloat.load_baseline(baseline),
        tmp_path,
    )

    assert [(item.report.lines, item.previous_lines) for item in regressions] == [
        (13, 12)
    ]


def test_duplicate_warning_comparison_is_independent_of_report_order(
    tmp_path: Path,
) -> None:
    detect_bloat = _load_script()
    source = tmp_path / "orchestune" / "conditional.py"
    source.parent.mkdir()
    baseline = tmp_path / "bloat-baseline.json"
    detect_bloat.write_baseline(
        baseline,
        [
            detect_bloat.BloatReport("function", source, 5, 4, "too_long"),
            detect_bloat.BloatReport("function", source, 6, 4, "too_long"),
        ],
        tmp_path,
    )

    regressions = detect_bloat.find_regressions(
        [
            detect_bloat.BloatReport("function", source, 7, 4, "too_long"),
            detect_bloat.BloatReport("function", source, 6, 4, "too_long"),
        ],
        detect_bloat.load_baseline(baseline),
        tmp_path,
    )

    assert [(item.report.lines, item.previous_lines) for item in regressions] == [
        (7, 5)
    ]


@pytest.mark.parametrize(
    ("config", "error"),
    [
        ("[tool]\n", "missing [tool.detect-bloat]"),
        (
            """
[tool.detect-bloat]
code_paths = []
test_paths = ["tests"]
skills_path = "skills"
code_file_lines = 100
test_file_lines = 100
skill_directory_lines = 50
function_lines = 10
""",
            "code_paths must be a non-empty string list",
        ),
        (
            """
[tool.detect-bloat]
code_paths = ["orchestune"]
test_paths = ["tests"]
skills_path = "skills"
code_file_lines = 0
test_file_lines = 100
skill_directory_lines = 50
function_lines = 10
""",
            "code_file_lines must be a positive integer",
        ),
    ],
)
def test_load_config_rejects_invalid_values(
    tmp_path: Path, config: str, error: str
) -> None:
    detect_bloat = _load_script()
    tmp_path.joinpath("pyproject.toml").write_text(config.lstrip(), encoding="utf-8")

    with pytest.raises(ValueError) as exc_info:
        detect_bloat.load_config(tmp_path)
    assert error in str(exc_info.value)


def test_detect_bloat_scans_nested_subpackages(tmp_path: Path) -> None:
    """#614: サブパッケージ配下のコードおよびテストファイルが再帰的に検出されること。"""
    detect_bloat = _load_script()
    _write_config(tmp_path)
    nested_dir = tmp_path / "orchestune" / "forge" / "nested"
    nested_dir.mkdir(parents=True)
    nested_dir.joinpath("large.py").write_text("pass\n" * 101, encoding="utf-8")

    nested_test_dir = tmp_path / "tests" / "unit" / "sub"
    nested_test_dir.mkdir(parents=True)
    nested_test_dir.joinpath("test_nested.py").write_text(
        "pass\n" * 101, encoding="utf-8"
    )

    reports = detect_bloat.scan_project(tmp_path)

    report_summary = [
        (report.category, report.path.relative_to(tmp_path).as_posix(), report.lines)
        for report in reports
    ]
    assert ("code", "orchestune/forge/nested/large.py", 101) in report_summary
    assert ("test", "tests/unit/sub/test_nested.py", 101) in report_summary


def test_skill_directory_bytes_exceeded_is_reported(tmp_path: Path) -> None:
    detect_bloat = _load_script()
    (tmp_path / "pyproject.toml").write_text(
        """
[tool.detect-bloat]
code_paths = ["orchestune"]
test_paths = ["tests"]
skills_path = "skills"
code_file_lines = 100
test_file_lines = 100
skill_directory_lines = 500
skill_directory_bytes = 50
function_lines = 10
""".lstrip(),
        encoding="utf-8",
    )
    skill_dir = tmp_path / "skills" / "sample"
    skill_dir.mkdir(parents=True)
    skill_dir.joinpath("SKILL.md").write_text("a" * 60 + "\n", encoding="utf-8")

    reports = detect_bloat.scan_project(tmp_path)

    assert [(r.category, r.path.name, r.lines, r.limit) for r in reports] == [
        ("skill_bytes", "sample", 61, 50)
    ]


def test_skill_long_lines_excludes_code_fences(tmp_path: Path) -> None:
    detect_bloat = _load_script()
    (tmp_path / "pyproject.toml").write_text(
        """
[tool.detect-bloat]
code_paths = ["orchestune"]
test_paths = ["tests"]
skills_path = "skills"
code_file_lines = 100
test_file_lines = 100
skill_directory_lines = 500
skill_line_max_chars = 20
function_lines = 10
""".lstrip(),
        encoding="utf-8",
    )
    skill_dir = tmp_path / "skills" / "sample"
    skill_dir.mkdir(parents=True)
    content = "\n".join(
        [
            "short line",
            "x" * 21,
            "```python",
            "y" * 50,
            "```",
            "````markdown",
            "```",
            "z" * 50,
            "````",
            "~~~bash",
            "t" * 50,
            "~~~",
            "w" * 25,
        ]
    )
    skill_dir.joinpath("SKILL.md").write_text(content + "\n", encoding="utf-8")

    reports = detect_bloat.scan_project(tmp_path)

    assert [(r.category, r.path.name, r.lines, r.limit) for r in reports] == [
        ("skill_long_lines", "SKILL.md", 2, 20)
    ]


@pytest.mark.parametrize("category_mode", ["bytes", "long_lines"])
def test_baseline_fails_when_skill_bytes_or_long_lines_worsen(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], category_mode: str
) -> None:
    detect_bloat = _load_script()
    (tmp_path / "pyproject.toml").write_text(
        """
[tool.detect-bloat]
code_paths = ["orchestune"]
test_paths = ["tests"]
skills_path = "skills"
code_file_lines = 100
test_file_lines = 100
skill_directory_lines = 500
skill_directory_bytes = 50
skill_line_max_chars = 20
function_lines = 10
""".lstrip(),
        encoding="utf-8",
    )
    skill_dir = tmp_path / "skills" / "sample"
    skill_dir.mkdir(parents=True)
    skill_md = skill_dir / "SKILL.md"
    if category_mode == "bytes":
        skill_md.write_text("a\n" * 30, encoding="utf-8")
    else:
        skill_md.write_text("x" * 21 + "\n", encoding="utf-8")

    baseline = tmp_path / "bloat-baseline.json"
    assert (
        detect_bloat.main(["--root", str(tmp_path), "--record-baseline", str(baseline)])
        == 0
    )

    if category_mode == "bytes":
        skill_md.write_text("a\n" * 35, encoding="utf-8")
        expected_tag = "[worsened] [skill_bytes]"
    else:
        skill_md.write_text(("x" * 21 + "\n") * 2, encoding="utf-8")
        expected_tag = "[worsened] [skill_long_lines]"

    assert (
        detect_bloat.main(["--root", str(tmp_path), "--baseline", str(baseline)]) == 1
    )
    assert expected_tag in capsys.readouterr().out


@pytest.mark.parametrize(
    ("key", "bad_value"),
    [
        ("skill_directory_bytes", "0"),
        ("skill_directory_bytes", "-1"),
        ("skill_directory_bytes", "true"),
        ("skill_line_max_chars", "0"),
        ("skill_line_max_chars", "-5"),
        ("skill_line_max_chars", "true"),
    ],
)
def test_load_config_rejects_invalid_optional_skill_limits(
    tmp_path: Path, key: str, bad_value: str
) -> None:
    detect_bloat = _load_script()
    (tmp_path / "pyproject.toml").write_text(
        f"""
[tool.detect-bloat]
code_paths = ["orchestune"]
test_paths = ["tests"]
skills_path = "skills"
code_file_lines = 100
test_file_lines = 100
skill_directory_lines = 50
function_lines = 10
{key} = {bad_value}
""".lstrip(),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match=f"{key} must be a positive integer"):
        detect_bloat.load_config(tmp_path)


def test_skill_directory_bytes_normalizes_crlf_line_endings(tmp_path: Path) -> None:
    detect_bloat = _load_script()
    (tmp_path / "pyproject.toml").write_text(
        """
[tool.detect-bloat]
code_paths = ["orchestune"]
test_paths = ["tests"]
skills_path = "skills"
code_file_lines = 100
test_file_lines = 100
skill_directory_lines = 500
skill_directory_bytes = 20
function_lines = 10
""".lstrip(),
        encoding="utf-8",
    )
    skill_dir = tmp_path / "skills" / "sample"
    skill_dir.mkdir(parents=True)
    # 5 lines x 5 bytes (4 chars + \n) = 25 normalized bytes, 30 raw CRLF bytes
    (skill_dir / "SKILL.md").write_bytes(b"abcd\r\n" * 5)

    reports = detect_bloat.scan_project(tmp_path)

    assert [(r.category, r.path.name, r.lines, r.limit) for r in reports] == [
        ("skill_bytes", "sample", 25, 20)
    ]


def _write_governance_config(root: Path) -> None:
    (root / "pyproject.toml").write_text(
        """
[tool.detect-bloat]
code_paths = ["orchestune"]
test_paths = ["tests"]
skills_path = "skills"
code_file_lines = 1000
test_file_lines = 1000
skill_directory_lines = 500
function_lines = 50
new_code_file_warn_lines = 600
new_code_file_lines = 800
existing_large_file_growth_lines = 20
""".lstrip(),
        encoding="utf-8",
    )


def _git(root: Path, *args: str) -> None:
    import subprocess

    subprocess.run(
        ["git", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_git_repo(root: Path) -> None:
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Test User")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "initial")


def test_new_code_file_over_warn_limit_emits_advisory_warning_without_failing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    detect_bloat = _load_script()
    _write_governance_config(tmp_path)
    (tmp_path / "orchestune").mkdir()
    (tmp_path / "orchestune" / "__init__.py").write_text("", encoding="utf-8")
    _init_git_repo(tmp_path)
    _git(tmp_path, "checkout", "-b", "feat/new-mod")

    (tmp_path / "orchestune" / "medium.py").write_text(
        "x = 1\n" * 601, encoding="utf-8"
    )
    _git(tmp_path, "add", "orchestune/medium.py")
    _git(tmp_path, "commit", "-m", "add medium module")

    baseline = tmp_path / "bloat-baseline.json"
    detect_bloat.write_baseline(baseline, [], tmp_path)

    assert (
        detect_bloat.main(["--root", str(tmp_path), "--baseline", str(baseline)]) == 0
    )
    out = capsys.readouterr().out
    assert (
        "[warn] [new_code_warn] orchestune/medium.py has 601 lines (limit: 600)" in out
    )


def test_new_code_file_over_hard_limit_is_detected_and_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    detect_bloat = _load_script()
    _write_governance_config(tmp_path)
    (tmp_path / "orchestune").mkdir()
    (tmp_path / "orchestune" / "__init__.py").write_text("", encoding="utf-8")
    _init_git_repo(tmp_path)
    _git(tmp_path, "checkout", "-b", "feat/huge-mod")

    (tmp_path / "orchestune" / "huge.py").write_text("x = 1\n" * 801, encoding="utf-8")
    _git(tmp_path, "add", "orchestune/huge.py")
    _git(tmp_path, "commit", "-m", "add huge module")

    baseline = tmp_path / "bloat-baseline.json"
    detect_bloat.write_baseline(baseline, [], tmp_path)

    assert (
        detect_bloat.main(["--root", str(tmp_path), "--baseline", str(baseline)]) == 1
    )
    out = capsys.readouterr().out
    assert "[new] [new_code] orchestune/huge.py has 801 lines (limit: 800)" in out


def test_untracked_new_code_file_is_checked(tmp_path: Path) -> None:
    detect_bloat = _load_script()
    _write_governance_config(tmp_path)
    (tmp_path / "orchestune").mkdir()
    (tmp_path / "orchestune" / "__init__.py").write_text("", encoding="utf-8")
    _init_git_repo(tmp_path)

    (tmp_path / "orchestune" / "untracked_huge.py").write_text(
        "x = 1\n" * 805, encoding="utf-8"
    )

    reports = detect_bloat.scan_project(tmp_path)
    assert [
        (r.category, r.path.name, r.lines, r.limit, r.severity) for r in reports
    ] == [("new_code", "untracked_huge.py", 805, 800, "error")]


def test_existing_large_file_ratchet_warns_when_growth_exceeds_limit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    detect_bloat = _load_script()
    _write_governance_config(tmp_path)
    (tmp_path / "orchestune").mkdir()
    large = tmp_path / "orchestune" / "legacy.py"
    large.write_text("x = 1\n" * 850, encoding="utf-8")
    _init_git_repo(tmp_path)
    _git(tmp_path, "checkout", "-b", "feat/grow-legacy")

    large.write_text("x = 1\n" * 871, encoding="utf-8")
    _git(tmp_path, "add", "orchestune/legacy.py")
    _git(tmp_path, "commit", "-m", "grow legacy")

    baseline = tmp_path / "bloat-baseline.json"
    detect_bloat.write_baseline(baseline, [], tmp_path)

    assert (
        detect_bloat.main(["--root", str(tmp_path), "--baseline", str(baseline)]) == 0
    )
    out = capsys.readouterr().out
    assert (
        "[warn] [large_code_growth] orchestune/legacy.py has 871 lines (limit: 870)"
        in out
    )


def test_existing_large_file_ratchet_ignores_unchanged_and_within_limit(
    tmp_path: Path,
) -> None:
    detect_bloat = _load_script()
    _write_governance_config(tmp_path)
    (tmp_path / "orchestune").mkdir()
    unchanged = tmp_path / "orchestune" / "unchanged_legacy.py"
    unchanged.write_text("x = 1\n" * 850, encoding="utf-8")
    within_limit = tmp_path / "orchestune" / "within_legacy.py"
    within_limit.write_text("x = 1\n" * 850, encoding="utf-8")
    _init_git_repo(tmp_path)
    _git(tmp_path, "checkout", "-b", "feat/small-edit")

    within_limit.write_text("x = 1\n" * 870, encoding="utf-8")

    reports = detect_bloat.scan_project(tmp_path)
    assert reports == []


def test_load_config_rejects_warn_limit_exceeding_hard_limit(tmp_path: Path) -> None:
    detect_bloat = _load_script()
    (tmp_path / "pyproject.toml").write_text(
        """
[tool.detect-bloat]
code_paths = ["orchestune"]
test_paths = ["tests"]
skills_path = "skills"
code_file_lines = 1000
test_file_lines = 1000
skill_directory_lines = 500
function_lines = 50
new_code_file_warn_lines = 900
new_code_file_lines = 800
""".lstrip(),
        encoding="utf-8",
    )

    with pytest.raises(
        ValueError,
        match="new_code_file_warn_lines must not exceed new_code_file_lines",
    ):
        detect_bloat.load_config(tmp_path)


def test_new_test_file_is_not_flagged_by_new_code_file_limits(tmp_path: Path) -> None:
    detect_bloat = _load_script()
    _write_governance_config(tmp_path)
    (tmp_path / "orchestune").mkdir()
    (tmp_path / "orchestune" / "__init__.py").write_text("", encoding="utf-8")
    _init_git_repo(tmp_path)
    _git(tmp_path, "checkout", "-b", "feat/new-test")

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_big.py").write_text("x = 1\n" * 850, encoding="utf-8")

    reports = detect_bloat.scan_project(tmp_path)
    assert reports == []


def test_renamed_large_file_uses_ratchet_not_new_code_limit(tmp_path: Path) -> None:
    detect_bloat = _load_script()
    _write_governance_config(tmp_path)
    (tmp_path / "orchestune").mkdir()
    old_path = tmp_path / "orchestune" / "old_legacy.py"
    old_path.write_text("x = 1\n" * 850, encoding="utf-8")
    _init_git_repo(tmp_path)
    _git(tmp_path, "checkout", "-b", "feat/rename-legacy")

    new_path = tmp_path / "orchestune" / "renamed_legacy.py"
    _git(tmp_path, "mv", "orchestune/old_legacy.py", "orchestune/renamed_legacy.py")
    new_path.write_text("x = 1\n" * 875, encoding="utf-8")
    _git(tmp_path, "add", "orchestune/renamed_legacy.py")
    _git(tmp_path, "commit", "-m", "rename and grow legacy")

    reports = detect_bloat.scan_project(tmp_path, base_ref="main")
    assert [
        (r.category, r.path.name, r.lines, r.limit, r.severity) for r in reports
    ] == [("large_code_growth", "renamed_legacy.py", 875, 870, "warn")]
