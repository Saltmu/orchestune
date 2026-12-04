"""Verify documentation file symmetry, relative Markdown links, and anchor slugs."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from urllib.parse import unquote

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_HTML_ANCHOR_RE = re.compile(r"""<a\s+(?:id|name)=["']([^"']+)["']""", re.IGNORECASE)
_INLINE_CODE_RE = re.compile(r"`[^`]*`")
_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
_MD_INLINE_LINK_TEXT_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_RUNTIME_DOC_REF_RE = re.compile(
    r"(?:https://github\.com/Saltmu/orchestune/blob/main/|(?<![A-Za-z0-9_./:-]))"
    r"(docs/(?:ja|en)/[a-zA-Z0-9_./-]+\.md(?:#[a-zA-Z0-9_%\u3000-\u9fff\u3040-\u30ff-]+)?)"
)
_REQUIRED_LAYER_DOCS = frozenset(
    {"quickstart.md", "operator-guide.md", "setup.md", "usage.md"}
)
_EN_ONLY_INTERNAL_DOCS = frozenset({"review-protocols.md"})
# Pre-existing broken links outside #2087's footprint; tracked explicitly so no
# new broken links can be introduced and entries can be removed once fixed.
_KNOWN_LEGACY_BROKEN_LINKS = frozenset(
    {
        (
            "docs/en/review-protocols.md",
            "../skills/local-ci-developer/references/review-loop.md",
        ),
        (
            "skills/workflow-template/references/review-loop.md",
            "measurement.md",
        ),
    }
)


def _github_heading_slug(heading: str) -> str:
    """Convert a Markdown heading into its GitHub anchor slug."""
    cleaned = _MD_INLINE_LINK_TEXT_RE.sub(r"\1", heading.strip())
    cleaned = cleaned.replace("`", "")
    cleaned = cleaned.lower()
    chars: list[str] = []
    for ch in cleaned:
        if ch.isalnum() or ch in {" ", "-", "_"}:
            chars.append(ch)
    return "".join(chars).replace(" ", "-")


def _extract_heading_anchors(markdown_text: str) -> frozenset[str]:
    """Extract GitHub heading and explicit HTML anchors, ignoring fenced code."""
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    in_fence: str | None = None

    for line in markdown_text.splitlines():
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            token = fence_match.group(1)[0]
            in_fence = (
                token if in_fence is None else (None if in_fence == token else in_fence)
            )
            continue
        if in_fence is not None:
            continue
        for html_match in _HTML_ANCHOR_RE.finditer(line):
            anchors.add(html_match.group(1).strip())
        heading_match = _HEADING_RE.match(line)
        if not heading_match:
            continue
        base = _github_heading_slug(heading_match.group(1))
        if not base:
            continue
        seen = counts.get(base, 0)
        anchors.add(base if seen == 0 else f"{base}-{seen}")
        counts[base] = seen + 1

    return frozenset(anchors)


def _iter_target_markdown_files(repo_root: Path) -> list[Path]:
    files: list[Path] = []
    for name in ("README.md", "README.ja.md", "CONTRIBUTING.md", "CONTRIBUTING.ja.md"):
        candidate = repo_root / name
        if candidate.is_file():
            files.append(candidate)
    for rel_dir in ("docs/ja", "docs/en", "skills"):
        base = repo_root / rel_dir
        if base.is_dir():
            files.extend(sorted(base.rglob("*.md")))
    return files


def _iter_relative_doc_links(markdown_text: str) -> list[tuple[int, str]]:
    """Extract (1-based line, link target) for relative .md links outside code."""
    results: list[tuple[int, str]] = []
    in_fence: str | None = None

    for lineno, line in enumerate(markdown_text.splitlines(), start=1):
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            token = fence_match.group(1)[0]
            in_fence = (
                token if in_fence is None else (None if in_fence == token else in_fence)
            )
            continue
        if in_fence is not None:
            continue
        stripped = _INLINE_CODE_RE.sub("", line)
        for match in _MD_LINK_RE.finditer(stripped):
            raw_target = match.group(1).strip()
            target = raw_target.split()[0].strip("<>")
            if target.startswith(("http://", "https://", "mailto:")):
                continue
            path_part = target.split("#", 1)[0]
            if path_part.endswith(".md"):
                results.append((lineno, target))
    return results


def _resolve_doc_reference(
    source_file: Path,
    lineno: int,
    target: str,
    repo_root: Path,
    anchor_cache: dict[Path, frozenset[str]],
    *,
    relative_to_repo: bool = False,
) -> str | None:
    """Return an error message if target file or #anchor does not exist."""
    path_part, _, raw_anchor = target.partition("#")
    base_dir = repo_root if relative_to_repo else source_file.parent
    resolved = (base_dir / path_part).resolve()
    rel_src = source_file.relative_to(repo_root).as_posix()
    if not resolved.is_file():
        return f"{rel_src}:{lineno} -> {target} (missing file)"
    if raw_anchor:
        anchor = unquote(raw_anchor)
        anchors = anchor_cache.get(resolved)
        if anchors is None:
            anchors = _extract_heading_anchors(resolved.read_text(encoding="utf-8"))
            anchor_cache[resolved] = anchors
        if anchor not in anchors:
            return f"{rel_src}:{lineno} -> {target} (missing anchor #{anchor})"
    return None


def _find_broken_markdown_links(
    repo_root: Path,
    *,
    allowed_legacy: frozenset[tuple[str, str]] = frozenset(),
) -> list[str]:
    anchor_cache: dict[Path, frozenset[str]] = {}
    errors: list[str] = []
    for md_file in _iter_target_markdown_files(repo_root):
        rel_src = md_file.relative_to(repo_root).as_posix()
        text = md_file.read_text(encoding="utf-8")
        for lineno, target in _iter_relative_doc_links(text):
            if (rel_src, target) in allowed_legacy:
                continue
            err = _resolve_doc_reference(
                md_file, lineno, target, repo_root, anchor_cache
            )
            if err is not None:
                errors.append(err)
    return errors


def _collect_docstring_nodes(tree: ast.AST) -> set[int]:
    docstring_ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(
            node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
        ):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                docstring_ids.add(id(node.body[0].value))
    return docstring_ids


def _find_broken_runtime_doc_refs(repo_root: Path) -> list[str]:
    anchor_cache: dict[Path, frozenset[str]] = {}
    errors: list[str] = []
    pkg_dir = repo_root / "orchestune"
    if not pkg_dir.is_dir():
        return errors
    for py_file in sorted(pkg_dir.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        docstrings = _collect_docstring_nodes(tree)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docstrings
            ):
                for match in _RUNTIME_DOC_REF_RE.finditer(node.value):
                    err = _resolve_doc_reference(
                        py_file,
                        getattr(node, "lineno", 1),
                        match.group(1),
                        repo_root,
                        anchor_cache,
                        relative_to_repo=True,
                    )
                    if err is not None:
                        errors.append(err)
    return errors


def test_docs_ja_and_en_file_trees_are_symmetric() -> None:
    ja_root = REPO_ROOT / "docs" / "ja"
    en_root = REPO_ROOT / "docs" / "en"
    ja_files = {p.relative_to(ja_root).as_posix() for p in ja_root.rglob("*.md")}
    en_files = {p.relative_to(en_root).as_posix() for p in en_root.rglob("*.md")}
    assert _EN_ONLY_INTERNAL_DOCS <= en_files
    assert ja_files == (en_files - _EN_ONLY_INTERNAL_DOCS), (
        f"JA/EN docs tree mismatch: ja_only={sorted(ja_files - en_files)}, "
        f"en_only={sorted(en_files - _EN_ONLY_INTERNAL_DOCS - ja_files)}"
    )
    assert _REQUIRED_LAYER_DOCS <= ja_files
    assert _REQUIRED_LAYER_DOCS <= en_files


def test_markdown_relative_doc_links_and_anchors_resolve() -> None:
    errors = _find_broken_markdown_links(
        REPO_ROOT, allowed_legacy=_KNOWN_LEGACY_BROKEN_LINKS
    )
    assert not errors, "Broken documentation links:\n" + "\n".join(errors)


def test_runtime_python_doc_anchor_references_resolve() -> None:
    errors = _find_broken_runtime_doc_refs(REPO_ROOT)
    assert not errors, "Broken runtime doc references:\n" + "\n".join(errors)


def test_heading_slug_and_duplicate_suffix_rules() -> None:
    md = "\n".join(
        [
            "# Title",
            '<a id="explicit-anchor"></a>',
            "## 4.5 子レビュー証跡ゲート (`child-review-gate`)",
            "## Section One",
            "```markdown",
            "## Ignored Inside Fence",
            "```",
            "## Section One",
        ]
    )
    anchors = _extract_heading_anchors(md)
    assert "title" in anchors
    assert "explicit-anchor" in anchors
    assert "45-子レビュー証跡ゲート-child-review-gate" in anchors
    assert "section-one" in anchors
    assert "section-one-1" in anchors
    assert "ignored-inside-fence" not in anchors


def test_broken_link_and_missing_anchor_are_detected(tmp_path: Path) -> None:
    docs_en = tmp_path / "docs" / "en"
    docs_en.mkdir(parents=True)
    (docs_en / "target.md").write_text(
        "# Target\n\n## Valid Heading\n", encoding="utf-8"
    )
    (docs_en / "index.md").write_text(
        "[ok](target.md#valid-heading)\n"
        "[bad-file](missing.md)\n"
        "[bad-anchor](target.md#nonexistent)\n",
        encoding="utf-8",
    )
    pkg = tmp_path / "orchestune"
    pkg.mkdir()
    (pkg / "sample.py").write_text(
        'HELP = "See docs/en/target.md#bad-runtime-anchor and docs/en/nope.md"\n'
        'EXTERNAL = "https://example.com/docs/en/external.md"\n',
        encoding="utf-8",
    )

    md_errors = _find_broken_markdown_links(tmp_path)
    assert len(md_errors) == 2
    assert any("missing.md" in err for err in md_errors)
    assert any("#nonexistent" in err for err in md_errors)

    py_errors = _find_broken_runtime_doc_refs(tmp_path)
    assert len(py_errors) == 2
    assert any("#bad-runtime-anchor" in err for err in py_errors)
    assert any("docs/en/nope.md" in err for err in py_errors)


@pytest.mark.parametrize(
    ("heading", "expected"),
    [
        ("0. 導入要件（Prerequisites）", "0-導入要件prerequisites"),
        ("4. Setting Up Codex Cloud", "4-setting-up-codex-cloud"),
        (
            "7. タスクの着手とワークツリー準備（`orchestune claim`）",
            "7-タスクの着手とワークツリー準備orchestune-claim",
        ),
    ],
)
def test_github_heading_slug_examples(heading: str, expected: str) -> None:
    assert _github_heading_slug(heading) == expected
