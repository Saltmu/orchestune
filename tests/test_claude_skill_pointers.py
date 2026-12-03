import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
CLAUDE_SKILLS_ROOT = REPO_ROOT / ".claude" / "skills"
CANONICAL_SKILLS_ROOT = REPO_ROOT / "skills"
CJK_PATTERN = re.compile(
    r"[\u3000-\u303F\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FFF\uFF01-\uFF60\uFFE0-\uFFE6]"
)
EXPECTED_CLAUDE_POINTERS = (
    "orchestune",
    "orchestune-provision",
    "orchestune-dispatch",
    "orchestune-worker",
    "local-ci-developer",
    "issue-design-review",
)
FRONTMATTER_KEYS = (
    "name",
    "description",
    "version",
    "category",
    "input_schema",
    "output_schema",
)


def _parse_frontmatter(path: Path) -> dict[str, object]:
    text = path.read_text(encoding="utf-8")
    match = re.match(r"^---\n(.*?)\n---\n", text, flags=re.DOTALL)
    assert match is not None, f"Missing YAML frontmatter in {path}"
    loaded = yaml.safe_load(match.group(1))
    assert isinstance(loaded, dict), f"Frontmatter must be a mapping in {path}"
    return loaded


def test_claude_orchestune_worker_pointer_and_frontmatter() -> None:
    pointer_path = CLAUDE_SKILLS_ROOT / "orchestune-worker" / "SKILL.md"
    canonical_path = CANONICAL_SKILLS_ROOT / "orchestune-worker" / "SKILL.md"
    assert pointer_path.is_file()
    assert canonical_path.is_file()

    pointer_text = pointer_path.read_text(encoding="utf-8")
    assert not CJK_PATTERN.search(pointer_text), f"Non-English text in {pointer_path}"
    link_match = re.search(
        r"\[skills/orchestune-worker/SKILL\.md\]\(([^)]+)\)", pointer_text
    )
    assert (
        link_match is not None
    ), "Missing markdown link to skills/orchestune-worker/SKILL.md"
    resolved_target = (pointer_path.parent / link_match.group(1)).resolve()
    assert resolved_target == canonical_path.resolve()

    pointer_fm = _parse_frontmatter(pointer_path)
    canonical_fm = _parse_frontmatter(canonical_path)
    for key in FRONTMATTER_KEYS:
        assert key in pointer_fm, f"Missing {key} in pointer frontmatter"
        assert pointer_fm[key] == canonical_fm.get(key)


def test_all_claude_skill_pointers_match_canonical_and_english_only() -> None:
    for skill_name in EXPECTED_CLAUDE_POINTERS:
        pointer_path = CLAUDE_SKILLS_ROOT / skill_name / "SKILL.md"
        canonical_path = CANONICAL_SKILLS_ROOT / skill_name / "SKILL.md"
        assert pointer_path.is_file(), f"Missing pointer skill: {pointer_path}"
        assert canonical_path.is_file(), f"Missing canonical skill: {canonical_path}"

        pointer_text = pointer_path.read_text(encoding="utf-8")
        body = re.sub(r"^---\n.*?\n---\n", "", pointer_text, count=1, flags=re.DOTALL)
        assert not CJK_PATTERN.search(body), f"Non-English body text in {pointer_path}"

        pointer_fm = _parse_frontmatter(pointer_path)
        canonical_fm = _parse_frontmatter(canonical_path)
        assert pointer_fm.get("name") == skill_name
        assert pointer_fm.get("name") == canonical_fm.get("name")


def test_agents_md_routes_parent_issue_to_orchestune_worker() -> None:
    agents_md = REPO_ROOT / ".agents" / "AGENTS.md"
    text = agents_md.read_text(encoding="utf-8")
    assert "../skills/orchestune-worker/SKILL.md" in text
    assert "../skills/local-ci-developer/SKILL.md" in text
    assert "claim --next" in text
    assert "impl #xxxx" in text


def test_orchestune_worker_handoff_boundary_documented() -> None:
    worker_skill = CANONICAL_SKILLS_ROOT / "orchestune-worker" / "SKILL.md"
    text = worker_skill.read_text(encoding="utf-8")
    assert "Step 2" in text
    assert "Step 2.5" in text
    assert "local-ci-developer" in text
