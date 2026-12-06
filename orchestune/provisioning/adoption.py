"""Non-destructive body metadata and marker helpers for adopted subtasks."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import yaml

from orchestune.dag.models import ISSUE_SOURCE_ADOPTED, SubTask
from orchestune.footprint_paths import normalize_footprint_path
from orchestune.issue_parsing import FOOTPRINT_BLOCK_PATTERN, normalize_newlines

GITHUB_ISSUE_BODY_LIMIT = 65536

ADOPTED_SUBTASK_MARKER_PREFIX = "<!-- orchestune:adopted-subtask-v1 "
ADOPTED_SUBTASK_MARKER_PATTERN = re.compile(
    r"<!--\s*orchestune:adopted-subtask-v1\s+(\{.*?\})\s*-->"
)
_ADOPTED_FOOTPRINT_SECTION_PATTERN = re.compile(
    r"(?:^|\n)## Footprint\n+```ya?ml[ \t]*\n(.*?)\n```",
    re.DOTALL,
)


@dataclass(frozen=True)
class AdoptedSubtaskMarker:
    """Parsed ``orchestune:adopted-subtask-v1`` marker payload."""

    schema: int
    subtask_id: str
    parent_issue_number: int
    adopted_at: str


def _is_positive_int(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value > 0


def expected_adopted_footprint(
    subtask: SubTask, parent_issue_number: int
) -> dict[str, Any]:
    """Build the canonical Footprint YAML mapping for an adopted subtask."""
    if not _is_positive_int(parent_issue_number):
        raise ValueError(
            f"parent_issue_number must be a positive int: {parent_issue_number!r}"
        )
    return {
        "subtask_id": subtask.id,
        "footprint": [normalize_footprint_path(p) for p in subtask.footprint],
        "symbols": list(subtask.symbols),
        "depends_on": list(subtask.depends_on),
        "shared_contract": subtask.shared_contract,
        "writes_shared_contract": bool(subtask.writes_shared_contract),
        "parent_issue_number": parent_issue_number,
        "execution_profile": subtask.execution_profile,
    }


def format_adopted_subtask_marker(
    subtask_id: str,
    parent_issue_number: int,
    *,
    adopted_at: str | None = None,
) -> str:
    """Format an ``orchestune:adopted-subtask-v1`` HTML comment marker."""
    if not isinstance(subtask_id, str) or not subtask_id.strip():
        raise ValueError(f"subtask_id must be a non-empty string: {subtask_id!r}")
    if not _is_positive_int(parent_issue_number):
        raise ValueError(
            f"parent_issue_number must be a positive int: {parent_issue_number!r}"
        )
    ts = adopted_at or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if not isinstance(ts, str) or not ts.strip():
        raise ValueError(f"adopted_at must be a non-empty string: {ts!r}")
    payload = json.dumps(
        {
            "schema": 1,
            "subtask_id": subtask_id.strip(),
            "parent_issue_number": parent_issue_number,
            "adopted_at": ts,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return f"{ADOPTED_SUBTASK_MARKER_PREFIX}{payload} -->"


def _parse_marker_payload(raw_json: str) -> AdoptedSubtaskMarker:
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ValueError(f"malformed adopted-subtask-v1 marker JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("adopted-subtask-v1 marker payload must be a JSON object")
    schema = data.get("schema")
    if isinstance(schema, bool) or schema != 1:
        raise ValueError(f"unsupported adopted-subtask-v1 schema: {schema!r}")
    subtask_id = data.get("subtask_id")
    if not isinstance(subtask_id, str) or not subtask_id.strip():
        raise ValueError(f"invalid subtask_id in marker: {subtask_id!r}")
    parent_num = data.get("parent_issue_number")
    if (
        isinstance(parent_num, bool)
        or not isinstance(parent_num, int)
        or parent_num <= 0
    ):
        raise ValueError(f"invalid parent_issue_number in marker: {parent_num!r}")
    adopted_at = data.get("adopted_at")
    if not isinstance(adopted_at, str) or not adopted_at.strip():
        raise ValueError(f"invalid adopted_at in marker: {adopted_at!r}")
    return AdoptedSubtaskMarker(
        schema=1,
        subtask_id=subtask_id.strip(),
        parent_issue_number=parent_num,
        adopted_at=adopted_at,
    )


def extract_adopted_subtask_marker(body: str) -> AdoptedSubtaskMarker | None:
    """Extract and validate a single ``orchestune:adopted-subtask-v1`` marker."""
    matches = ADOPTED_SUBTASK_MARKER_PATTERN.findall(normalize_newlines(body))
    if not matches:
        return None
    if len(matches) > 1:
        raise ValueError(f"multiple adopted-subtask-v1 markers found ({len(matches)})")
    return _parse_marker_payload(matches[0])


def validate_adopted_subtask(subtask: SubTask) -> None:
    """Validate that a SubTask is eligible for adopted issue provisioning."""
    if subtask.issue_source != ISSUE_SOURCE_ADOPTED:
        raise ValueError(
            f"subtask {subtask.id!r} must have issue_source='adopted', "
            f"got {subtask.issue_source!r}"
        )
    if not isinstance(subtask.id, str) or not subtask.id.strip():
        raise ValueError("adopted subtask id must be non-empty")
    if not _is_positive_int(subtask.issue_number):
        raise ValueError(
            f"adopted subtask {subtask.id!r} must have a positive int issue_number: "
            f"{subtask.issue_number!r}"
        )


def extract_adopted_footprint_yaml(body: str) -> str | None:
    """Extract the YAML text from the ``## Footprint`` block preceding the marker."""
    normalized = normalize_newlines(body)
    marker_match = ADOPTED_SUBTASK_MARKER_PATTERN.search(normalized)
    if marker_match is None:
        return None
    prefix = normalized[: marker_match.start()].rstrip()
    matches = list(_ADOPTED_FOOTPRINT_SECTION_PATTERN.finditer(prefix))
    if not matches or matches[-1].end() != len(prefix):
        return None
    return matches[-1].group(1)


def _normalized_footprint_from_body(body: str) -> dict[str, Any] | None:
    raw_yaml = extract_adopted_footprint_yaml(body)
    if raw_yaml is None:
        return None
    data = yaml.safe_load(raw_yaml)
    if not isinstance(data, dict):
        return None
    raw_fp = data.get("footprint")
    raw_sym = data.get("symbols")
    raw_dep = data.get("depends_on")
    if not (
        isinstance(raw_fp, list)
        and all(isinstance(p, str) for p in raw_fp)
        and isinstance(raw_sym, list)
        and all(isinstance(s, str) for s in raw_sym)
        and isinstance(raw_dep, list)
        and all(isinstance(d, str) for d in raw_dep)
    ):
        return None
    return {
        "subtask_id": data.get("subtask_id"),
        "footprint": [normalize_footprint_path(p) for p in raw_fp],
        "symbols": list(raw_sym),
        "depends_on": list(raw_dep),
        "shared_contract": data.get("shared_contract"),
        "writes_shared_contract": bool(data.get("writes_shared_contract", False)),
        "parent_issue_number": data.get("parent_issue_number"),
        "execution_profile": data.get("execution_profile"),
    }


def is_already_adopted(body: str, subtask: SubTask, parent_issue_number: int) -> bool:
    """Return True if body already contains matching adoption marker and Footprint."""
    marker = extract_adopted_subtask_marker(body)
    if marker is None:
        return False
    if (
        marker.subtask_id != subtask.id
        or marker.parent_issue_number != parent_issue_number
    ):
        return False
    actual = _normalized_footprint_from_body(body)
    if actual is None:
        return False
    return actual == expected_adopted_footprint(subtask, parent_issue_number)


_ACTIVE_CLAIM_TRACE_KEYS = ("claim_id", "owner_kind", "reservation_kind")
_FOOTPRINT_HEADING_PATTERN = re.compile(r"(?:^|\n)## Footprint(?:[ \t]+[^\n]*)?\n+")


def _skip_html_comments_and_space(text: str, pos: int) -> int:
    length = len(text)
    while pos < length:
        while pos < length and text[pos].isspace():
            pos += 1
        if not text.startswith("<!--", pos):
            break
        end_comment = text.find("-->", pos + 4)
        if end_comment == -1:
            return -1
        pos = end_comment + 3
    return pos


def _find_standalone_footprint_section(
    normalized: str,
) -> tuple[int, int, str, bool] | None:
    fp_matches = list(FOOTPRINT_BLOCK_PATTERN.finditer(normalized))
    if len(fp_matches) != 1:
        return None
    headings = list(_FOOTPRINT_HEADING_PATTERN.finditer(normalized))
    if len(headings) != 1:
        return None
    fp_match, heading = fp_matches[0], headings[0]
    pos = _skip_html_comments_and_space(normalized, heading.end())
    if pos != fp_match.start():
        return None
    return (
        heading.start(),
        fp_match.end(),
        fp_match.group(1),
        heading.group(0).startswith("\n"),
    )


def extract_adoptable_standalone_footprint(body: str) -> dict[str, Any] | None:
    """Parse and return a standalone unadopted Footprint dict, or None fail-closed."""
    try:
        marker = extract_adopted_subtask_marker(body)
    except ValueError:
        return None
    if marker is not None:
        return None
    section = _find_standalone_footprint_section(normalize_newlines(body))
    if section is None:
        return None
    try:
        data = yaml.safe_load(section[2])
    except yaml.YAMLError:
        return None
    if not isinstance(data, dict) or data.get("parent_issue_number") is not None:
        return None
    if any(data.get(key) is not None for key in _ACTIVE_CLAIM_TRACE_KEYS):
        return None
    for list_key in ("footprint", "symbols", "depends_on"):
        val = data.get(list_key)
        if val is not None and not (
            isinstance(val, list) and all(isinstance(item, str) for item in val)
        ):
            return None
    return data


def is_adoptable_standalone_footprint(body: str) -> bool:
    """Return True only when body has a single unadopted, adoptable Footprint block."""
    return extract_adoptable_standalone_footprint(body) is not None


def format_adopted_metadata_block(
    subtask: SubTask,
    parent_issue_number: int,
    *,
    adopted_at: str | None = None,
) -> str:
    """Render the canonical Footprint YAML block and adoption marker."""
    validate_adopted_subtask(subtask)
    expected = expected_adopted_footprint(subtask, parent_issue_number)
    fp_yaml = yaml.safe_dump(expected, allow_unicode=True, sort_keys=False).rstrip("\n")
    marker = format_adopted_subtask_marker(
        subtask.id, parent_issue_number, adopted_at=adopted_at
    )
    return f"## Footprint\n\n```yaml\n{fp_yaml}\n```\n\n{marker}\n"


def _verify_adopted_body(
    new_body: str, subtask: SubTask, parent_issue_number: int
) -> str:
    if len(new_body) > GITHUB_ISSUE_BODY_LIMIT:
        raise ValueError(
            f"adopted issue body exceeds {GITHUB_ISSUE_BODY_LIMIT} character limit "
            f"({len(new_body)} characters)"
        )
    if not is_already_adopted(new_body, subtask, parent_issue_number):
        raise ValueError("adopted metadata round-trip verification failed")
    return new_body


def append_adopted_subtask_metadata(
    existing_body: str,
    subtask: SubTask,
    parent_issue_number: int,
    *,
    adopted_at: str | None = None,
) -> str:
    """Non-destructively append Footprint YAML and adoption marker to an Issue body."""
    suffix = format_adopted_metadata_block(
        subtask, parent_issue_number, adopted_at=adopted_at
    )
    normalized = normalize_newlines(existing_body)
    new_body = (
        f"{normalized.rstrip(chr(10))}\n\n{suffix}" if normalized.strip() else suffix
    )
    return _verify_adopted_body(new_body, subtask, parent_issue_number)


def upsert_adopted_subtask_metadata(
    existing_body: str,
    subtask: SubTask,
    parent_issue_number: int,
    *,
    adopted_at: str | None = None,
) -> str:
    """Append or replace a standalone Footprint block in-place with adopted metadata."""
    normalized = normalize_newlines(existing_body)
    if FOOTPRINT_BLOCK_PATTERN.search(normalized) is None:
        return append_adopted_subtask_metadata(
            existing_body, subtask, parent_issue_number, adopted_at=adopted_at
        )
    if not is_adoptable_standalone_footprint(existing_body):
        raise ValueError(
            "existing Footprint block is not an adoptable standalone Footprint"
        )
    section = _find_standalone_footprint_section(normalized)
    assert section is not None
    sec_start, sec_end, _, has_leading_nl = section
    block = format_adopted_metadata_block(
        subtask, parent_issue_number, adopted_at=adopted_at
    ).rstrip("\n")
    leading = "\n" if has_leading_nl else ""
    before = normalized[:sec_start]
    after = normalized[sec_end:]
    trailing = after if after else "\n"
    new_body = f"{before}{leading}{block}{trailing}"
    return _verify_adopted_body(new_body, subtask, parent_issue_number)


__all__ = [
    "ADOPTED_SUBTASK_MARKER_PATTERN",
    "ADOPTED_SUBTASK_MARKER_PREFIX",
    "AdoptedSubtaskMarker",
    "append_adopted_subtask_metadata",
    "expected_adopted_footprint",
    "extract_adoptable_standalone_footprint",
    "extract_adopted_footprint_yaml",
    "extract_adopted_subtask_marker",
    "format_adopted_metadata_block",
    "format_adopted_subtask_marker",
    "is_adoptable_standalone_footprint",
    "is_already_adopted",
    "upsert_adopted_subtask_metadata",
    "validate_adopted_subtask",
]
