"""Parsing and risk classification for decomposition plans."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import yaml

from orchestune.config_contracts import retired_model_tier_message
from orchestune.dag.models import (
    ISSUE_SOURCE_ADOPTED,
    ISSUE_SOURCE_DERIVED,
    IssueSource,
    SubTask,
)
from orchestune.footprint_paths import (
    FootprintValidationError,
    normalize_footprint_path,
    parse_footprint_value,
)

logger = logging.getLogger(__name__)

_RISK_PATH_PATTERNS = (
    re.compile(r"(^|/)data/sources/"),
    re.compile(r"(^|/)credentials/"),
    re.compile(r"(^|/)auth", re.IGNORECASE),
)
_RISK_KEYWORDS = ("subprocess", "auth", "credential")
_FRONTMATTER_PATTERN = re.compile(r"^---[ \t]*\n(.*?)\n---[ \t]*\n?", re.DOTALL)
_LEADING_BLANK_LINES_PATTERN = re.compile(r"\A(?:[ \t]*\n)+")
_VALID_PRIORITIES = frozenset(("high", "medium", "low"))
_EXECUTION_PROFILE_PATTERN = re.compile(r"^[a-z0-9_-]+$")
_MAX_EXECUTION_PROFILE_LENGTH = 32


def detect_risk_from_values(
    footprint: Iterable[str],
    symbols: Iterable[str],
    description: str,
    explicit: bool = False,
) -> tuple[bool, tuple[str, ...]]:
    footprint = tuple(normalize_footprint_path(path) for path in footprint)
    symbols = tuple(symbols)
    reasons: list[str] = []

    for path in footprint:
        if any(pattern.search(path) for pattern in _RISK_PATH_PATTERNS):
            reasons.append(f"footprint:{path}")

    haystack = " ".join([*footprint, *symbols, description]).lower()
    reasons.extend(
        f"keyword:{keyword}" for keyword in _RISK_KEYWORDS if keyword in haystack
    )
    if explicit:
        reasons.append("explicit")

    unique_reasons = tuple(dict.fromkeys(reasons))
    return bool(unique_reasons), unique_reasons


def extract_frontmatter_and_body(text: str) -> tuple[dict[str, Any], str]:
    match = _FRONTMATTER_PATTERN.match(text)
    if not match:
        raise ValueError(
            "decomposition_plan.md にYAMLフロントマター（--- ... ---）が見つかりません"
        )
    data = yaml.safe_load(match.group(1))
    if not isinstance(data, dict):
        raise ValueError("フロントマターの内容がマッピング形式ではありません")
    body = _LEADING_BLANK_LINES_PATTERN.sub("", text[match.end() :]).rstrip()
    return data, body


def extract_frontmatter(text: str) -> dict[str, Any]:
    return extract_frontmatter_and_body(text)[0]


def _parse_subtask_id(raw: dict[str, Any]) -> str:
    """#272: `id`は分解計画で唯一の必須フィールド。欠落時は文脈の無いKeyErrorではなく、
    どのサブタスクが不正かを示すValueErrorで失敗させる。

    #279レビュー対応: `str()`による暗黙の強制変換は、YAMLのnull・数値・リスト
    （`id:` / `id: 123` / `id: []`）をそれぞれ`"None"`/`"123"`/`"[]"`という
    Issueタイトル・ブランチ名の識別子へ黙って昇格させてしまう。文書上の契約どおり
    文字列であることを検証し、非文字列は引用符での明示を促して拒否する。
    """
    if "id" not in raw:
        raise ValueError(f"サブタスクに必須フィールド 'id' がありません: {sorted(raw)}")
    raw_id = raw["id"]
    if not isinstance(raw_id, str):
        raise ValueError(
            f"サブタスクの 'id' は文字列である必要があります: {raw_id!r} "
            f"({type(raw_id).__name__})。引用符で囲んで文字列として指定してください"
        )
    subtask_id = raw_id.strip()
    if not subtask_id:
        raise ValueError("サブタスクの 'id' が空です")
    return subtask_id


def _warn_on_degraded_fields(
    subtask_id: str, description: str, footprint: tuple[str, ...]
) -> None:
    """#272: `description`/`footprint`はパーサー上は任意（既定値へフォールバック）だが、
    欠落するとリスク検知・コンフリクト検知の入力が失われる。サイレントに劣化させず警告する。"""
    missing = []
    if not description:
        missing.append("description")
    if not footprint:
        missing.append("footprint")
    if missing:
        logger.warning(
            "サブタスク '%s' に %s がありません。既定値で続行しますが、"
            "リスク検知・フットプリント競合検知の精度が低下します。",
            subtask_id,
            "/".join(missing),
        )


def _parse_sequence_field(
    val: object, field_name: str, subtask_id: str
) -> tuple[str, ...]:
    if val is None:
        return ()
    if isinstance(val, str) or not isinstance(val, list | tuple):
        raise ValueError(
            f"サブタスク '{subtask_id}' の '{field_name}' はリストである必要があります: {val!r}"
        )
    return tuple(str(x) for x in val if x is not None)


def _parse_footprint(val: object, subtask_id: str) -> tuple[str, ...]:
    try:
        return parse_footprint_value(val)
    except FootprintValidationError as e:
        if isinstance(val, str) or not isinstance(val, list | tuple):
            raise ValueError(
                f"サブタスク '{subtask_id}' の 'footprint' はリストである必要があります: {val!r}"
            ) from e
        raise ValueError(
            f"サブタスク '{subtask_id}' の 'footprint' が不正です: {e}"
        ) from e


def _parse_execution_profile(raw_profile: object, subtask_id: str) -> str | None:
    if raw_profile is None:
        return None
    if not isinstance(raw_profile, str):
        raise ValueError(
            f"サブタスク '{subtask_id}' の 'execution_profile' は文字列である必要があります: {raw_profile!r}"
        )
    if (
        not _EXECUTION_PROFILE_PATTERN.fullmatch(raw_profile)
        or len(raw_profile) > _MAX_EXECUTION_PROFILE_LENGTH
    ):
        raise ValueError(
            f"サブタスク '{subtask_id}' の 'execution_profile' が不正です: {raw_profile!r} "
            "(英小文字・数字・ハイフン・アンダースコアで32文字以内)"
        )
    return raw_profile


def _parse_writes_shared_contract(
    raw_value: object, subtask_id: str
) -> tuple[bool, bool]:
    if raw_value is None:
        return False, False
    if not isinstance(raw_value, bool):
        raise ValueError(
            f"サブタスク '{subtask_id}' の 'writes_shared_contract' は真偽値である必要があります: {raw_value!r}"
        )
    return raw_value, True


def reject_retired_model_tier(value: object) -> None:
    """Allow absent/null legacy keys, but reject every configured tier."""
    if value is not None:
        raise ValueError(retired_model_tier_message())


def _parse_issue_source_and_number(
    raw: dict[str, Any], subtask_id: str
) -> tuple[IssueSource, int | None]:
    raw_source = raw.get("issue_source")
    if raw_source is None or raw_source == ISSUE_SOURCE_DERIVED:
        issue_source: IssueSource = ISSUE_SOURCE_DERIVED
    elif raw_source == ISSUE_SOURCE_ADOPTED:
        issue_source = ISSUE_SOURCE_ADOPTED
    else:
        raise ValueError(
            f"サブタスク '{subtask_id}' の 'issue_source' は "
            f"'derived' または 'adopted' である必要があります: {raw_source!r}"
        )

    raw_number = raw.get("issue_number")
    if raw_number == "":
        raw_number = None
    if raw_number is not None and (
        isinstance(raw_number, bool)
        or not isinstance(raw_number, int)
        or raw_number <= 0
    ):
        raise ValueError(
            f"サブタスク '{subtask_id}' の 'issue_number' は正の整数である必要があります: {raw_number!r}"
        )
    if issue_source == ISSUE_SOURCE_ADOPTED and raw_number is None:
        raise ValueError(
            f"サブタスク '{subtask_id}' は 'issue_source: adopted' ですが "
            "'issue_number' が指定されていません"
        )
    return issue_source, raw_number


def _validate_adopted_issue_numbers(
    subtasks: list[SubTask], parent_issue_number: object
) -> None:
    seen_numbers: dict[int, str] = {}
    valid_parent = (
        not isinstance(parent_issue_number, bool)
        and isinstance(parent_issue_number, int)
        and parent_issue_number > 0
    )
    for subtask in subtasks:
        if subtask.issue_source != ISSUE_SOURCE_ADOPTED or subtask.issue_number is None:
            continue
        if valid_parent and subtask.issue_number == parent_issue_number:
            raise ValueError(
                f"サブタスク '{subtask.id}' の issue_number={subtask.issue_number} が "
                "parent_issue_number と衝突しています"
            )
        if subtask.issue_number in seen_numbers:
            other_id = seen_numbers[subtask.issue_number]
            raise ValueError(
                f"adopted サブタスク間で issue_number={subtask.issue_number} が重複しています: "
                f"{other_id!r}, {subtask.id!r}"
            )
        seen_numbers[subtask.issue_number] = subtask.id


def parse_subtask(raw: dict[str, Any]) -> SubTask:
    subtask_id = _parse_subtask_id(raw)
    footprint = _parse_footprint(raw.get("footprint"), subtask_id)
    symbols = _parse_sequence_field(raw.get("symbols"), "symbols", subtask_id)
    description = str(raw.get("description", ""))
    raw_p = str(raw.get("priority", "medium")).lower()
    writes_shared_contract, writes_shared_contract_explicit = (
        _parse_writes_shared_contract(raw.get("writes_shared_contract"), subtask_id)
    )
    issue_source, issue_number = _parse_issue_source_and_number(raw, subtask_id)
    reject_retired_model_tier(raw.get("model_tier"))
    _warn_on_degraded_fields(subtask_id, description, footprint)
    risk, risk_reasons = detect_risk_from_values(
        footprint, symbols, description, explicit=bool(raw.get("risk", False))
    )
    return SubTask(
        id=subtask_id,
        description=description,
        footprint=footprint,
        symbols=symbols,
        depends_on=_parse_sequence_field(
            raw.get("depends_on"), "depends_on", subtask_id
        ),
        risk=risk,
        risk_reasons=risk_reasons,
        priority=raw_p if raw_p in _VALID_PRIORITIES else "medium",
        overview=str(raw.get("overview", "")),
        acceptance_criteria=_parse_sequence_field(
            raw.get("acceptance_criteria"), "acceptance_criteria", subtask_id
        ),
        proposed_changes=_parse_sequence_field(
            raw.get("proposed_changes"), "proposed_changes", subtask_id
        ),
        verification_plan=_parse_sequence_field(
            raw.get("verification_plan"), "verification_plan", subtask_id
        ),
        shared_contract=str(raw["shared_contract"])
        if raw.get("shared_contract")
        else None,
        writes_shared_contract=writes_shared_contract,
        writes_shared_contract_explicit=writes_shared_contract_explicit,
        issue_number=issue_number,
        execution_profile=_parse_execution_profile(
            raw.get("execution_profile"), subtask_id
        ),
        issue_source=issue_source,
    )


def parse_decomposition_plan(path: str | Path) -> list[SubTask]:
    """Parse decomposition plan YAML frontmatter into validated subtasks."""
    data = extract_frontmatter(Path(path).read_text(encoding="utf-8"))
    raw_subtasks = data.get("subtasks")
    if not isinstance(raw_subtasks, list) or not raw_subtasks:
        raise ValueError("subtasks が定義されていないか、空です")

    subtasks: list[SubTask] = []
    seen_ids: set[str] = set()
    for raw in raw_subtasks:
        subtask = parse_subtask(raw)
        if subtask.id in seen_ids:
            raise ValueError(f"サブタスクIDが重複しています: {subtask.id}")
        seen_ids.add(subtask.id)
        subtasks.append(subtask)

    _validate_adopted_issue_numbers(subtasks, data.get("parent_issue_number"))

    for subtask in subtasks:
        unknown = [item for item in subtask.depends_on if item not in seen_ids]
        if unknown:
            raise ValueError(
                f"未知のdepends_onが指定されています: {subtask.id} -> {unknown}"
            )
    return subtasks
