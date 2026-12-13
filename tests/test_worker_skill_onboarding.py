"""Contract tests for #2390: orchestune-worker auto-patrol and Web AI onboarding docs."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKER_SKILL_PATH = REPO_ROOT / "skills" / "orchestune-worker" / "SKILL.md"
CLAUDE_WORKER_POINTER_PATH = (
    REPO_ROOT / ".claude" / "skills" / "orchestune-worker" / "SKILL.md"
)


def _parse_frontmatter(path: Path) -> dict[str, object]:
    text = path.read_text(encoding="utf-8")
    match = re.match(r"^---\n(.*?)\n---\n", text, flags=re.DOTALL)
    assert match is not None, f"Missing YAML frontmatter in {path}"
    loaded = yaml.safe_load(match.group(1))
    assert isinstance(loaded, dict)
    return loaded


def test_worker_skill_input_schema_supports_optional_parent_and_patrol_options() -> (
    None
):
    fm = _parse_frontmatter(WORKER_SKILL_PATH)
    input_schema = fm["input_schema"]
    assert isinstance(input_schema, dict)

    required = input_schema.get("required") or []
    assert "parent_issue_number" not in required

    props = input_schema["properties"]
    assert isinstance(props, dict)
    assert props["parent_issue_number"]["type"] == "integer"
    assert "optional" in props["parent_issue_number"]["description"].lower()

    assert props["parent_labels"]["type"] == "array"
    assert props["parent_labels"]["items"]["type"] == "string"

    assert props["ttl_seconds"]["type"] == "integer"
    assert props["max_tasks"]["type"] == "integer"

    pointer_fm = _parse_frontmatter(CLAUDE_WORKER_POINTER_PATH)
    assert pointer_fm["input_schema"] == fm["input_schema"]


def test_worker_skill_documents_auto_patrol_precheck_bootstrap_and_auth() -> None:
    text = WORKER_SKILL_PATH.read_text(encoding="utf-8")
    for token in (
        "--any-parent",
        "--parent-label",
        "--ttl 3600",
        "--filter=blob:none",
        "Exit `23`",
        "NO_ELIGIBLE_TASK",
        "gh auth status",
        "Contents",
        "Issues",
        "Pull requests",
        "Actions",
        "Checks",
        "parent_issue_number",
    ):
        assert token in text, f"Missing expected token {token!r} in {WORKER_SKILL_PATH}"
    assert "--any-parent --parent-label <label> --apply --ttl 3600 --json" in text


@pytest.mark.parametrize("lang", ["ja", "en"])
def test_claim_and_complete_docs_cover_any_parent_cli_and_precheck(lang: str) -> None:
    path = REPO_ROOT / "docs" / lang / "usage" / "claim-and-complete.md"
    text = path.read_text(encoding="utf-8")
    for token in (
        "--any-parent",
        "--parent-label",
        "--ttl",
        "parent_issue_number",
        "23",
        "3600",
    ):
        assert token in text, f"Missing {token!r} in {path}"


@pytest.mark.parametrize("lang", ["ja", "en"])
def test_operator_guide_covers_web_ai_onboarding_permissions_and_role_split(
    lang: str,
) -> None:
    path = REPO_ROOT / "docs" / lang / "operator-guide.md"
    text = path.read_text(encoding="utf-8")
    for token in (
        "orchestune skills install",
        "Fine-grained PAT",
        "Contents",
        "Issues",
        "Pull requests",
        "Actions",
        "Checks",
        "--any-parent",
        "--ttl 3600",
        "--filter=blob:none",
        "--integrate-only",
    ):
        assert token in text, f"Missing {token!r} in {path}"


def test_operator_guide_ja_and_en_have_symmetric_top_level_sections() -> None:
    ja_text = (REPO_ROOT / "docs" / "ja" / "operator-guide.md").read_text(
        encoding="utf-8"
    )
    en_text = (REPO_ROOT / "docs" / "en" / "operator-guide.md").read_text(
        encoding="utf-8"
    )
    ja_h2 = re.findall(r"^## \d+\.", ja_text, flags=re.MULTILINE)
    en_h2 = re.findall(r"^## \d+\.", en_text, flags=re.MULTILINE)
    assert ja_h2 == en_h2
    assert len(ja_h2) >= 5
