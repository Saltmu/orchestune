"""#548: ワーカーが作業終了時にPR/Issueコメントへ残す機械可読な完了宣言
（`orchestune:outcome`）のスキーマ定義とパーサ。以降のすべてのサブタスクが
この契約に依存するため、依存を持たないL0インフラ層に置く。

resultはdone/not-needed/blockedの3値。blockedはreasonを持つ
（初期実装ではbase-branch-redのみ）。
"""

from __future__ import annotations

import enum
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, cast

from orchestune.models import sanitize_marker_summary
from orchestune.not_needed_review_contract import NotNeededReview
from orchestune.read_dependencies.codec import (
    parse_read_evidence,
    read_evidence_to_dict,
)
from orchestune.read_dependencies.contracts import ReadEvidenceV1
from orchestune.review.rounds import MAX_REVIEW_ROUNDS

OUTCOME_MARKER = "<!-- orchestune:outcome -->"

RESULT_DONE = "done"
RESULT_NOT_NEEDED = "not-needed"
RESULT_BLOCKED = "blocked"
VALID_RESULTS = frozenset({RESULT_DONE, RESULT_NOT_NEEDED, RESULT_BLOCKED})

REASON_BASE_BRANCH_RED = "base-branch-red"
REASON_REVIEW_TIMEOUT = "review-timeout"
VALID_REASONS = frozenset({REASON_BASE_BRANCH_RED, REASON_REVIEW_TIMEOUT})

CHILD_REVIEW_GATE_REQUIRED = "required"
CHILD_REVIEW_GATE_OFF = "off"
VALID_CHILD_REVIEW_GATE_MODES = frozenset(
    {CHILD_REVIEW_GATE_REQUIRED, CHILD_REVIEW_GATE_OFF}
)

MAX_REASON_LENGTH = 100


def is_known_reason(reason: str | None) -> bool:
    """Return whether the given reason is a known, schema-defined reason."""
    return reason in VALID_REASONS


def _md_cell(value: object, *, max_length: int = 120) -> str:
    cleaned = sanitize_marker_summary(str(value), max_length=max_length)
    return cleaned.replace("|", "\\|").strip() or "-"


def _sanitize_reason(reason: str) -> str:
    """Replace control characters with space, strip leading/trailing whitespace, and cap length."""
    cleaned = "".join(" " if ord(c) < 32 or ord(c) == 127 else c for c in reason)
    cleaned = " ".join(cleaned.split())
    return cleaned[:MAX_REASON_LENGTH]


@dataclass(frozen=True)
class ReviewSummary:
    bot: str | None = None
    rounds: int | None = None
    verdict: str | None = None
    reviewed_head_sha: str | None = None
    review_target_sha_source: str | None = None
    judgment_digest: str | None = None
    judgment_counts: dict[str, int] = field(default_factory=dict)
    review_backend: str | None = None
    evidence_digest: str | None = None
    post_limit_followup_issue: int | None = None

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "bot": self.bot,
            "rounds": self.rounds,
            "verdict": self.verdict,
        }
        for name in (
            "reviewed_head_sha",
            "review_target_sha_source",
            "judgment_digest",
            "review_backend",
            "evidence_digest",
            "post_limit_followup_issue",
        ):
            value = getattr(self, name)
            if value is not None:
                result[name] = value
        if self.judgment_counts:
            result["judgment_counts"] = dict(self.judgment_counts)
        return result


def review_covers_head(review: ReviewSummary, head_sha: str | None) -> bool:
    """Return whether review evidence covers head_sha directly or via post-limit follow-up."""
    if not head_sha:
        return False
    if review.reviewed_head_sha == head_sha:
        return True
    return (
        review.verdict == "pass"
        and isinstance(review.rounds, int)
        and not isinstance(review.rounds, bool)
        and review.rounds >= MAX_REVIEW_ROUNDS
        and bool(review.reviewed_head_sha)
        and isinstance(review.post_limit_followup_issue, int)
        and not isinstance(review.post_limit_followup_issue, bool)
        and review.post_limit_followup_issue >= 1
    )


@dataclass(frozen=True)
class OutcomeRecord:
    result: str
    issue: int
    pr: int | None = None
    reason: str | None = None
    base_sha: str | None = None
    attempt: int | None = None
    review: ReviewSummary = field(default_factory=ReviewSummary)
    ci: str | None = None
    baseline_regressions: tuple[str, ...] = ()
    # #998: Issue正本の同一作業試行を識別する任意フィールド。旧形式（PR
    # コメント時代）のレコードはこれらを持たないため、いずれも省略可能とし、
    # 既存の呼び出し元（GCなど、本Issueのスコープ外）の構築を壊さない。
    claim_id: str | None = None
    head_sha: str | None = None
    completion_id: str | None = None
    not_needed_review: NotNeededReview | None = None
    read_evidence: ReadEvidenceV1 | None = None

    def __post_init__(self) -> None:
        if self.not_needed_review is not None and self.result != "not-needed":
            raise ValueError("review requirement is only valid for not-needed")
        if self.read_evidence is not None:
            if self.result != RESULT_DONE:
                raise ValueError("read evidence is only valid for done")
            if not isinstance(self.read_evidence, ReadEvidenceV1):
                raise TypeError("read_evidence must be ReadEvidenceV1")

    def render_legacy(self) -> str:
        """旧形式（先頭1行サマリなし）の正規コメント本文を生成する。"""
        payload: dict[str, Any] = {
            "result": self.result,
            "issue": self.issue,
            "pr": self.pr,
            "reason": self.reason,
            "base_sha": self.base_sha,
            "attempt": self.attempt,
            "review": self.review.to_dict(),
            "ci": self.ci,
            "baseline_regressions": list(self.baseline_regressions),
            "claim_id": self.claim_id,
            "head_sha": self.head_sha,
            "completion_id": self.completion_id,
        }
        if self.not_needed_review is not None:
            payload["not_needed_review"] = self.not_needed_review.to_dict()
        if self.read_evidence is not None:
            payload["read_evidence"] = read_evidence_to_dict(self.read_evidence)
        body = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False)
        return f"{OUTCOME_MARKER}\n```json\n{body}\n```\n"

    def render_summary_json_legacy(self) -> str:
        """旧形式（先頭1行サマリ＋露出JSON）の正規コメント本文を生成する。"""
        return f"{self._summary_line()}\n{self.render_legacy()}"

    def _payload_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "result": self.result,
            "issue": self.issue,
            "pr": self.pr,
            "reason": self.reason,
            "base_sha": self.base_sha,
            "attempt": self.attempt,
            "review": self.review.to_dict(),
            "ci": self.ci,
            "baseline_regressions": list(self.baseline_regressions),
            "claim_id": self.claim_id,
            "head_sha": self.head_sha,
            "completion_id": self.completion_id,
        }
        if self.not_needed_review is not None:
            payload["not_needed_review"] = self.not_needed_review.to_dict()
        if self.read_evidence is not None:
            payload["read_evidence"] = read_evidence_to_dict(self.read_evidence)
        return payload

    def _review_cell(self) -> str:
        parts: list[str] = []
        if self.review.bot:
            parts.append(_md_cell(self.review.bot))
        if self.review.verdict:
            parts.append(_md_cell(self.review.verdict))
        if self.review.rounds is not None:
            parts.append(f"r{self.review.rounds}")
        return " / ".join(parts) if parts else "-"

    def _table_markdown(self) -> str:
        pr_cell = f"#{self.pr}" if self.pr is not None else "-"
        att_cell = str(self.attempt) if self.attempt is not None else "-"
        sha_cell = f"`{_md_cell(self.head_sha[:12])}`" if self.head_sha else "-"
        ci_cell = f"`{_md_cell(self.ci)}`" if self.ci else "-"
        reason_cell = f"`{_md_cell(self.reason)}`" if self.reason else "-"
        return (
            "| result | issue | pr | attempt | head_sha | ci | review | reason |\n"
            "| --- | --- | --- | --- | --- | --- | --- | --- |\n"
            f"| `{_md_cell(self.result)}` | #{self.issue} | {pr_cell} | {att_cell} | "
            f"{sha_cell} | {ci_cell} | {self._review_cell()} | {reason_cell} |"
        )

    def render(self) -> str:
        """`parse_from_comments`で往復変換できるコメント本文を生成する。"""
        body = json.dumps(
            self._payload_dict(), ensure_ascii=False, indent=2, sort_keys=False
        )
        return (
            f"{self._summary_line()}\n{OUTCOME_MARKER}\n\n"
            f"{self._table_markdown()}\n\n"
            f"<details><summary>Machine-readable payload (JSON)</summary>\n\n"
            f"```json\n{body}\n```\n\n</details>\n"
        )

    def _summary_line(self) -> str:
        result = sanitize_marker_summary(self.result)
        details = [f"issue=#{self.issue}"]
        if self.head_sha:
            head = sanitize_marker_summary(self.head_sha[:12])
            if head:
                details.append(f"head={head}")
        if self.reason:
            reason = sanitize_marker_summary(self.reason)
            if reason:
                details.append(f"reason={reason}")
        return f"📋 Orchestune outcome: result={result} ({', '.join(details)})"


class OutcomeLookupState(enum.Enum):
    """#998: Issueコメント取得結果を表す共有契約。

    `ABSENT`は全ページの取得が完了した上でレコードが見つからなかった場合
    にのみ返してよい。取得が途中で失敗した場合は`UNKNOWN`とし、両者を
    呼び出し元が区別できるようにする（fail-closed）。
    """

    FOUND = "found"
    ABSENT = "absent"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class OutcomeLookupResult:
    """`OutcomeLookupState`と、`FOUND`時のみ設定される`OutcomeRecord`の組。"""

    state: OutcomeLookupState
    record: OutcomeRecord | None = None


def _normalize_int(value: Any) -> int | None:
    """Normalize a value to an integer if possible, rejecting booleans, floats, and non-digit strings."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        s = value.strip()
        if s.startswith("#"):
            s = s[1:].strip()
        if s.isdigit():
            try:
                return int(s)
            except ValueError:
                return None
    return None


_INVALID = object()


def _extract_optional_positive_int(raw: Any) -> int | None | object:
    if raw is None:
        return None
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        return raw
    return _INVALID


def _review_from_value(value: Any) -> ReviewSummary | object:
    """`value`が`None`（キー欠如相当）ならデフォルトの`ReviewSummary`を、有効な
    マッピングなら検証済みの`ReviewSummary`を返す。それ以外は`_INVALID`を返す
    （falsyだが存在する不正値をキー欠如と誤認しないよう、`or {}`は使わない）。"""
    if value is None:
        value = {}
    elif not isinstance(value, Mapping):
        return _INVALID
    bot = value.get("bot")
    if bot is not None and not isinstance(bot, str):
        return _INVALID
    rounds_raw = value.get("rounds")
    rounds: int | None = None
    if rounds_raw is not None:
        rounds = _normalize_int(rounds_raw)
        if rounds is None:
            return _INVALID
    verdict = value.get("verdict")
    if verdict is not None and not isinstance(verdict, str):
        return _INVALID
    evidence = {}
    for name in (
        "reviewed_head_sha",
        "review_target_sha_source",
        "judgment_digest",
        "review_backend",
        "evidence_digest",
    ):
        raw = value.get(name)
        if raw is not None and not isinstance(raw, str):
            return _INVALID
        evidence[name] = raw
    counts = value.get("judgment_counts", {})
    if not isinstance(counts, dict) or any(
        not isinstance(key, str)
        or not isinstance(count, int)
        or isinstance(count, bool)
        or count < 0
        for key, count in counts.items()
    ):
        return _INVALID
    followup = _extract_optional_positive_int(value.get("post_limit_followup_issue"))
    if followup is _INVALID:
        return _INVALID
    return ReviewSummary(
        bot=bot,
        rounds=rounds,
        verdict=verdict,
        judgment_counts=counts,
        post_limit_followup_issue=cast(int | None, followup),
        **evidence,
    )


def _baseline_regressions_from_value(value: Any) -> tuple[str, ...] | object:
    """`value`が`None`（キー欠如相当）なら空タプルを、有効な文字列リストなら
    タプル化したものを返す。それ以外は`_INVALID`を返す（`_review_from_value`と
    同じくfalsy-but-present値を誤って許容しないため）。"""
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return _INVALID
    return tuple(value)


def _extract_optional_int(raw: Any) -> int | None | object:
    if raw is None:
        return None
    val = _normalize_int(raw)
    return val if val is not None else _INVALID


def _extract_optional_str(raw: Any) -> str | None | object:
    if raw is None:
        return None
    return raw if isinstance(raw, str) else _INVALID


def _extract_reason(raw: Any, result: str) -> str | None | object:
    if raw is None:
        return None if result != RESULT_BLOCKED else _INVALID
    if not isinstance(raw, str):
        return _INVALID
    if result != RESULT_BLOCKED:
        return raw if raw in VALID_REASONS else _INVALID
    sanitized = _sanitize_reason(raw)
    return sanitized if sanitized else _INVALID


def _identity_fields_from_dict(
    data: Mapping[str, Any],
) -> tuple[str | None, str | None, str | None] | object:
    """#998: `claim_id`/`head_sha`/`completion_id`（同一作業試行の識別子）を
    まとめて検証する。いずれか一つでも不正なら`_INVALID`を返す。"""
    claim_id = _extract_optional_str(data.get("claim_id"))
    if claim_id is _INVALID:
        return _INVALID
    head_sha = _extract_optional_str(data.get("head_sha"))
    if head_sha is _INVALID:
        return _INVALID
    completion_id = _extract_optional_str(data.get("completion_id"))
    if completion_id is _INVALID:
        return _INVALID
    return (
        cast("str | None", claim_id),
        cast("str | None", head_sha),
        cast("str | None", completion_id),
    )


def _not_needed_review_from_dict(
    data: Mapping[str, Any],
) -> NotNeededReview | None | object:
    if data.get("result") not in VALID_RESULTS:
        return _INVALID
    requirement = None
    if "not_needed_review" in data:
        try:
            requirement = NotNeededReview.from_dict(data["not_needed_review"])
        except (ValueError, TypeError):
            return _INVALID
        if data.get("result") != "not-needed":
            return _INVALID
    return requirement


def _optional_outcome_fields(
    data: Mapping[str, Any], result: str
) -> dict[str, Any] | None:
    pr = _extract_optional_int(data.get("pr"))
    reason = _extract_reason(data.get("reason"), result)
    base_sha = _extract_optional_str(data.get("base_sha"))
    attempt = _extract_optional_int(data.get("attempt"))
    review = _review_from_value(data.get("review"))
    ci = _extract_optional_str(data.get("ci"))
    baseline_regressions = _baseline_regressions_from_value(
        data.get("baseline_regressions")
    )
    read_evidence: ReadEvidenceV1 | None = None
    if "read_evidence" in data:
        if result != RESULT_DONE:
            return None
        try:
            read_evidence = parse_read_evidence(data["read_evidence"])
        except (TypeError, ValueError):
            return None
    identity = _identity_fields_from_dict(data)
    if (
        pr is _INVALID
        or reason is _INVALID
        or base_sha is _INVALID
        or attempt is _INVALID
        or review is _INVALID
        or ci is _INVALID
        or baseline_regressions is _INVALID
        or identity is _INVALID
    ):
        return None
    claim_id, head_sha, completion_id = cast("tuple[str | None, ...]", identity)
    return {
        "pr": cast(int | None, pr),
        "reason": cast(str | None, reason),
        "base_sha": cast(str | None, base_sha),
        "attempt": cast(int | None, attempt),
        "review": cast(ReviewSummary, review),
        "ci": cast(str | None, ci),
        "baseline_regressions": cast("tuple[str, ...]", baseline_regressions),
        "claim_id": claim_id,
        "head_sha": head_sha,
        "completion_id": completion_id,
        "read_evidence": read_evidence,
    }


def _record_from_dict(data: Mapping[str, Any]) -> OutcomeRecord | None:
    result = cast(str, data.get("result"))
    requirement = _not_needed_review_from_dict(data)
    if requirement is _INVALID:
        return None

    issue = _normalize_int(data.get("issue"))
    if issue is None:
        return None

    fields = _optional_outcome_fields(data, result)
    if fields is None:
        return None

    return OutcomeRecord(
        result=result,
        issue=issue,
        not_needed_review=cast(NotNeededReview | None, requirement),
        **fields,
    )


def _extract_record(body: str) -> OutcomeRecord | None:
    marker_pos = body.find(OUTCOME_MARKER)
    if marker_pos == -1:
        return None
    rest = body[marker_pos + len(OUTCOME_MARKER) :]
    fence_start = rest.find("```json")
    if fence_start == -1:
        return None
    fence_body_start = fence_start + len("```json")
    fence_end = rest.find("```", fence_body_start)
    if fence_end == -1:
        return None
    raw_json = rest[fence_body_start:fence_end].strip()
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, Mapping):
        return None
    return _record_from_dict(data)


def _parse_comment_timestamp(value: str | None) -> float | None:
    if not value:
        return None
    try:
        normalized = value.replace("Z", "+00:00")
        return datetime.fromisoformat(normalized).timestamp()
    except ValueError:
        return None


def parse_from_comments(
    comments: Sequence[Mapping[str, Any]],
    since: float | None = None,
) -> OutcomeRecord | None:
    """コメント列からoutcomeレコードを復元する。

    複数のoutcomeコメントが存在する場合は`created_at`が最大（最新）のものを
    採用する。`since`が指定された場合、`since`（UNIXエポック秒）より前に投稿された
    古いコメントは除外する。マーカー不在・マーカー重複・不正JSON・スキーマ不一致の
    いずれの場合も例外を送出せず、該当コメントを無視するか全体としてNoneを返す。
    """
    latest_created_at: str | None = None
    latest_record: OutcomeRecord | None = None
    for comment in comments:
        body = comment.get("body")
        if not isinstance(body, str):
            continue
        created_at_raw = comment.get("created_at") or comment.get("createdAt")
        created_at = created_at_raw if isinstance(created_at_raw, str) else ""
        if since is not None and created_at:
            ts = _parse_comment_timestamp(created_at)
            if ts is not None and ts < math.floor(since):
                continue

        record = _extract_record(body)
        if record is None:
            continue
        if latest_created_at is None or created_at >= latest_created_at:
            latest_created_at = created_at
            latest_record = record
    return latest_record


def calculate_blocked_attempt(
    comments: Sequence[Mapping[str, Any]],
    *,
    issue_number: int,
    claim_id: str,
    head_sha: str,
) -> int:
    """Issueコメント履歴から、この`(claim_id, head_sha)`が投稿すべき
    base-branch-redのblocked attempt番号を算出する。

    対象は`result=blocked`・`reason=base-branch-red`・`issue`がこのIssue番号に
    一致し、かつ`claim_id`/`head_sha`の両方を持つレコードに限る（PRコメント
    時代・#998より前の旧形式レコードは識別子を持たないため対象外＝
    「旧形式レコードを...attempt計算から除外する」）。

    最新の対象レコードが呼び出し元と同じ`(claim_id, head_sha)`であれば、
    同一作業試行の再送（通信再送等）とみなしその`attempt`をそのまま返す
    （増加させない）。異なる場合は対象レコード中の最大`attempt`+1を返す
    （対象レコードが無ければ1）。
    """
    latest_created_at: str | None = None
    latest_qualifying: OutcomeRecord | None = None
    max_attempt = 0
    for comment in comments:
        body = comment.get("body")
        if not isinstance(body, str):
            continue
        record = _extract_record(body)
        if record is None:
            continue
        if (
            record.result != RESULT_BLOCKED
            or record.reason != REASON_BASE_BRANCH_RED
            or record.issue != issue_number
            or record.claim_id is None
            or record.head_sha is None
        ):
            continue
        if record.attempt is not None:
            max_attempt = max(max_attempt, record.attempt)
        created_at_raw = comment.get("created_at") or comment.get("createdAt")
        created_at = created_at_raw if isinstance(created_at_raw, str) else ""
        if latest_created_at is None or created_at >= latest_created_at:
            latest_created_at = created_at
            latest_qualifying = record

    if latest_qualifying is None:
        return 1

    if (
        latest_qualifying.claim_id == claim_id
        and latest_qualifying.head_sha == head_sha
    ):
        return latest_qualifying.attempt if latest_qualifying.attempt is not None else 1

    return max_attempt + 1


def identifies_child(
    record: OutcomeRecord, issue_number: int, pr_number: int | None = None
) -> bool:
    """そのレコードの識別フィールドが、指定された子タスクのものだと述べているかを確認する。

    pr_numberが指定された場合は、レコードのprが一致するか（またはレコードがprを省略しているか）を照合する。
    """
    if record.issue != issue_number:
        return False
    return pr_number is None or record.pr is None or record.pr == pr_number


def find_child_outcome_record(
    comments: Sequence[Mapping[str, Any]],
    issue_number: int,
    pr_number: int | None = None,
) -> OutcomeRecord | None:
    """コメント一覧から、指定した子タスク（issue_number, 任意のpr_number）に一致する最新のOutcomeRecordを抽出する純粋関数。

    parse_from_commentsの前に子Issue照合を掛けることで、最新が別タスクのレコードであっても
    対象子タスクの最新レコードを正しく選別する。
    """
    owned = [
        comment
        for comment in comments
        if (record := parse_from_comments([comment])) is not None
        and identifies_child(record, issue_number, pr_number)
    ]
    return parse_from_comments(owned)
