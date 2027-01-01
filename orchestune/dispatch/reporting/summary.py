"""#787: 1サイクルで「起動しなかったタスクと、その理由」の要約整形。

`SchedulingDecision`は選定フェーズに到達した候補にしか付かない。外部ロック・
重複PR・強制直列化・footprint逸脱で候補集合から落ちたタスクは判定そのものが
作られず、レポートにも現れなかった。`SkipRecord`はその欠落を埋める。

レンダラをテキストとMarkdownに分けているのは、出力先ごとに許される文字が
違うため。テキストはstderrへ出す想定で、`scripts/local-ci.ps1`を使うWindows
（コンソールがcp932）でも壊れないようASCIIだけで組む。絵文字を含む装飾は
GitHub Step SummaryとIssueコメント向けのMarkdown側だけで使う。
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from orchestune.dispatch.cycle.events import (
    AbandonedExternalExecutionHeldCompletion,
    ActiveReservationHold,
    CompletingExcludedCompletion,
    CompletionEvent,
    ConfirmedExternalExecutionHeldCompletion,
    DeviationEvent,
    EarlyDeathRequeuedCompletion,
    ExternalExecutionHeldCompletion,
    ForgeFailureCompletion,
    HandoffCollectionCompletion,
    HandoffPreviewCompletion,
    InteractiveClaimInspectionRequired,
    InteractiveClosedTargetHeld,
    InteractiveExcludedCompletion,
    PolicyHoldCompletion,
    PolicyUnavailableCompletion,
    PriorMergeEvidenceCompletion,
    PromotionEvent,
    ReviewTimeoutRequeuedCompletion,
    TaskWorktreeCompletion,
    TokenHoldCompletion,
    UnclaimedReservationHold,
    UsageLimitCompletion,
    WorktreeCompletion,
    WorktreeCompletionHold,
)
from orchestune.dispatch.scoring import (
    REASON_ALREADY_ACTIVE,
    REASON_BLOCKED_RECOMPUTE,
    REASON_CONFLICT,
    REASON_EXTERNAL_LOCK,
    REASON_INVALID_FOOTPRINT,
    REASON_LAUNCH_FAILED,
    REASON_QUOTA_EXHAUSTED,
    REASON_TOKEN_BUDGET,
    REASON_YAML_ERROR,
    SchedulingDecision,
)
from orchestune.models import sanitize_marker_summary

#: 選定フェーズより前で候補から外れる理由。`scoring`が持つ理由コードとは
#: 名前空間を共有し、レポート上で同じ語彙として並べられるようにする。
REASON_DEPENDENCY = "dependency"
REASON_DUPLICATE_PR = "duplicate-pr"
REASON_FORCED_SERIAL = "forced-serial"
REASON_ACTOR_UNVERIFIED = "actor-unverified"
REASON_EARLY_DEATH_BACKOFF = "early-death-backoff"
REASON_REVIEW_TIMEOUT_BACKOFF = "review-timeout-backoff"
REASON_USAGE_LIMIT_BACKOFF = "usage-limit-backoff"
REASON_USAGE_LIMIT_COOLDOWN = "usage-limit-cooldown"
REASON_DEVIATION_BLOCKED = "deviation-blocked"

SUMMARY_PREFIX = "[orchestune:summary]"
WARN_PREFIX = "[orchestune:warn]"

#: 集約表示する理由と、集約時に列挙するIssue番号の上限。依存待ちは規模の
#: 大きい親Issueでは数十件になり、全件並べるとサマリーが本題を埋めてしまう。
_AGGREGATED_REASONS = (REASON_DEPENDENCY,)
MAX_AGGREGATED_ISSUES = 3
MAX_CONFLICT_DETAIL_TARGETS = 3
MAX_DETAIL_LENGTH = 120

_REASON_LABELS = {
    REASON_EXTERNAL_LOCK: "外部ロック中",
    REASON_DEPENDENCY: "依存タスク未完了",
    REASON_DUPLICATE_PR: "重複PR検出",
    REASON_FORCED_SERIAL: "強制直列化の待機中",
    REASON_ACTOR_UNVERIFIED: "ラベル付与者の権限が未確認",
    REASON_EARLY_DEATH_BACKOFF: "早期終了からの再投入待ち",
    REASON_REVIEW_TIMEOUT_BACKOFF: "レビュータイムアウト再試行の待機中",
    REASON_USAGE_LIMIT_BACKOFF: "セッション使用上限からの再投入待ち",
    REASON_USAGE_LIMIT_COOLDOWN: "セッション使用上限の解除待ち（targetのcooldown中）",
    REASON_DEVIATION_BLOCKED: "footprint逸脱によりブロック",
    REASON_QUOTA_EXHAUSTED: "クオータ枯渇",
    REASON_TOKEN_BUDGET: "トークン予算超過",
    REASON_CONFLICT: "競合するタスクが実行中",
    REASON_LAUNCH_FAILED: "起動に失敗",
    REASON_YAML_ERROR: "Footprint YAMLの解析に失敗",
    REASON_INVALID_FOOTPRINT: "Footprintの指定値が不正",
    REASON_BLOCKED_RECOMPUTE: "依存グラフ再計算によりブロック",
    REASON_ALREADY_ACTIVE: "既に実行中",
}


@dataclass(frozen=True)
class SkipRecord:
    """起動されなかったタスク1件と、その理由。

    `detail`は理由を裏づける最小の手掛かり（衝突相手、待っている依存、既存PR
    など）。テキストレンダラがそのまま出すため、ASCIIで組む。
    """

    issue_number: int
    subtask_id: str
    reason: str
    detail: str = ""


def ascii_safe(text: str) -> str:
    """テキスト経路へ出す文字列を、必ずASCIIで表現できる形へ落とす。

    PR#789レビュー対応(Codex P2): ブランチ名・ファイルパス・例外メッセージは
    外部由来で、非ASCII文字を含みうる。cp932のコンソールへそのまま書くと
    `UnicodeEncodeError`が送出され、「保守的に保留する」はずの判定がサイクル
    自体の失敗に化ける。原文はUTF-8で書かれるMarkdown経路とJSONレポートに残す。
    """
    return text.encode("ascii", "backslashreplace").decode("ascii")


def skip_record_to_dict(record: SkipRecord) -> dict:
    return dataclasses.asdict(record)


def merge_skips(
    skips: Iterable[SkipRecord], decisions: Iterable[SchedulingDecision] = ()
) -> list[SkipRecord]:
    """事前フィルタの記録と、選定フェーズの未選出判定を1つの並びにまとめる。

    同じIssueが複数回現れた場合は先に来たものを採る。候補から外れた理由の方が
    具体的で、運用者が次に取る行動に直結するため。

    PR#789レビュー対応(Codex P2): `skips`内での重複も先勝ちにする。dict内包表記
    による後勝ちだと、外部ロックの衝突詳細を持つ記録が、後段のフィルタが付けた
    詳細なしの記録で上書きされ、理由が失われる。
    """
    merged: dict[int, SkipRecord] = {}
    for record in skips:
        merged.setdefault(record.issue_number, record)
    for decision in decisions:
        if decision.selected or decision.issue_number in merged:
            continue
        merged[decision.issue_number] = SkipRecord(
            issue_number=decision.issue_number,
            subtask_id=decision.subtask_id,
            reason=decision.reason,
            detail=decision.detail,
        )
    return [merged[number] for number in sorted(merged)]


def _partition_aggregated(
    records: list[SkipRecord],
) -> tuple[list[SkipRecord], dict[str, list[SkipRecord]]]:
    listed = [r for r in records if r.reason not in _AGGREGATED_REASONS]
    aggregated: dict[str, list[SkipRecord]] = {}
    for record in records:
        if record.reason in _AGGREGATED_REASONS:
            aggregated.setdefault(record.reason, []).append(record)
    return listed, aggregated


def _aggregate_issue_list(records: list[SkipRecord]) -> str:
    shown = records[:MAX_AGGREGATED_ISSUES]
    numbers = ", ".join(f"#{record.issue_number}" for record in shown)
    remainder = len(records) - len(shown)
    return f"{numbers}, +{remainder}" if remainder else numbers


def _split_conflict_targets(body: str) -> list[str]:
    items: list[str] = []
    start = 0
    depth = 0
    index = 0
    while index < len(body):
        char = body[index]
        if char == "[":
            depth += 1
        elif char == "]" and depth > 0:
            depth -= 1
        elif depth == 0 and body[index : index + 2] == ", ":
            items.append(body[start:index])
            start = index + 2
            index += 2
            continue
        index += 1
    items.append(body[start:])
    return [item for item in items if item]


def format_skip_detail(detail: str) -> str:
    if not detail:
        return ""
    formatted = detail
    if formatted.startswith("conflict: "):
        targets = _split_conflict_targets(formatted[len("conflict: ") :])
        if len(targets) > MAX_CONFLICT_DETAIL_TARGETS:
            shown = ", ".join(targets[:MAX_CONFLICT_DETAIL_TARGETS])
            remainder = len(targets) - MAX_CONFLICT_DETAIL_TARGETS
            formatted = f"conflict: {shown}, +{remainder}"
    if len(formatted) > MAX_DETAIL_LENGTH:
        formatted = formatted[: MAX_DETAIL_LENGTH - 3].rstrip() + "..."
    return formatted


def render_skipped_text(records: list[SkipRecord]) -> list[str]:
    """stderr向けの要約。ASCIIのみで組む。"""
    if not records:
        return []
    listed, aggregated = _partition_aggregated(records)
    lines = [f"{SUMMARY_PREFIX} skipped tasks ({len(records)})"]
    for record in listed:
        formatted = format_skip_detail(record.detail)
        detail = f"  {formatted}" if formatted else ""
        lines.append(
            ascii_safe(
                f"{SUMMARY_PREFIX}   #{record.issue_number} "
                f"{record.subtask_id or '-'}  {record.reason}{detail}"
            )
        )
    for reason, group in aggregated.items():
        lines.append(
            ascii_safe(
                f"{SUMMARY_PREFIX}   {reason}: {len(group)} task(s) "
                f"({_aggregate_issue_list(group)})"
            )
        )
    return lines


def render_skipped_markdown(records: list[SkipRecord]) -> list[str]:
    if not records:
        return []
    listed, aggregated = _partition_aggregated(records)
    lines = ["### ⏸️ 未選定タスク（Skipped）", ""]
    if listed:
        lines.extend(
            ["| Issue | サブタスクID | 理由 | 詳細 |", "| --- | --- | --- | --- |"]
        )
        lines.extend(
            f"| #{record.issue_number} | `{record.subtask_id or '-'}` | "
            f"{_REASON_LABELS.get(record.reason, record.reason)} | "
            f"{format_skip_detail(record.detail) or '-'} |"
            for record in listed
        )
        lines.append("")
    for reason, group in aggregated.items():
        lines.append(
            f"- {_REASON_LABELS.get(reason, reason)}: {len(group)}件 "
            f"（{_aggregate_issue_list(group)}）"
        )
    if aggregated:
        lines.append("")
    return lines


def _warning_text(warning: ForgeFailureCompletion | WorktreeCompletionHold) -> str:
    issue_number = warning.issue_number
    subject = f"issue #{issue_number}" if issue_number else "the repository"
    operation = warning.operation if warning.operation is not None else "unknown"
    error = warning.error if warning.error is not None else "unknown error"
    return (
        f"forge API call '{operation}' failed for {subject}: {error} "
        "(will retry if transient; check gh auth status and GitHub API rate limit)"
    )


def render_forge_warnings_text(
    warnings: list[ForgeFailureCompletion | WorktreeCompletionHold],
) -> list[str]:
    """stderr向けのForge障害要約。ASCIIのみで組む。"""
    return [
        ascii_safe(f"{WARN_PREFIX} {_warning_text(warning)}") for warning in warnings
    ]


def render_raw_output_ref_line(ref: object) -> str:
    """Format a compact 1-line summary pointer for preserved raw output (#2671)."""
    formatter = getattr(ref, "format_pointer", None)
    pointer = formatter() if callable(formatter) else str(ref)
    return ascii_safe(f"{SUMMARY_PREFIX} raw_output: {pointer}")


def render_wait_aggregation_markdown(entries: Sequence[object]) -> list[str]:
    """Render aggregated waiting explanations preserving counts and subject IDs (#2671)."""
    if not entries:
        return []
    lines = [
        "### ⏳ 待機集約（Aggregated Waiting）",
        "| 理由コード | 待機先 | 件数 | 初回観測 | 最終観測 | 対象 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for entry in entries:
        reason_code = getattr(entry, "reason_code", "unknown")
        waiting_on = getattr(entry, "waiting_on", "unknown")
        waiting_val = getattr(waiting_on, "value", str(waiting_on))
        count = getattr(entry, "count", 1)
        first_seen = getattr(entry, "first_seen", "-")
        last_seen = getattr(entry, "last_seen", "-")
        subjects = getattr(entry, "subjects", ())
        subject_text = ", ".join(str(s) for s in subjects) if subjects else "-"
        lines.append(
            f"| `{reason_code}` | `{waiting_val}` | {count} | "
            f"`{first_seen}` | `{last_seen}` | {subject_text} |"
        )
    lines.append("")
    return lines


def render_forge_warnings_markdown(
    warnings: list[ForgeFailureCompletion | WorktreeCompletionHold],
) -> list[str]:
    if not warnings:
        return []
    lines = [
        "### ⚠️ Forge API 障害による判定保留",
        "",
        "| Issue | 操作 | エラー |",
        "| --- | --- | --- |",
    ]
    lines.extend(
        f"| {f'#{warning.issue_number}' if warning.issue_number else '-'} | "
        f"`{warning.operation if warning.operation is not None else 'unknown'}` | "
        f"{warning.error if warning.error is not None else 'unknown error'} |"
        for warning in warnings
    )
    lines.append("")
    return lines


@dataclass(frozen=True, slots=True)
class InProgressTaskSummary:
    """親Issueの進行中タスク表に描画する不変サマリー（揮発値を含めない）。"""

    issue_number: int
    subtask_id: str | None = None
    owner_kind: str | None = None
    branch: str | None = None


def _escape_markdown_cell(value: object) -> str:
    """Markdown表セルを壊す制御文字・マーカー断片・改行・パイプをサニタイズする。"""
    cleaned = sanitize_marker_summary(str(value), max_length=240)
    return cleaned.replace("|", "\\|").strip()


def _format_completion_usage(event: CompletionEvent) -> str | None:
    usage = getattr(event, "usage", None)
    if usage is not None:
        model = _escape_markdown_cell(getattr(usage, "model", None) or "不明")
        tokens = getattr(usage, "total_tokens", None)
        tokens_str = f"{tokens:,} tokens" if tokens is not None else "不明"
        return f"Model: `{model}`, Tokens: **{tokens_str}**"
    if isinstance(
        event,
        WorktreeCompletion
        | EarlyDeathRequeuedCompletion
        | ReviewTimeoutRequeuedCompletion,
    ):
        return "Model: `不明`, Tokens: **不明**"
    return None


def _format_completion_detail(event: CompletionEvent) -> str:
    parts: list[str] = []
    pr_number = getattr(event, "pr_number", None)
    base_ref = getattr(event, "base_ref", None)
    if pr_number is not None and base_ref:
        parts.append(f"PR #{pr_number} (base: `{_escape_markdown_cell(base_ref)}`)")
    elif pr_number is not None:
        parts.append(f"PR #{pr_number}")
    elif base_ref:
        parts.append(f"base: `{_escape_markdown_cell(base_ref)}`")

    usage_part = _format_completion_usage(event)
    if usage_part:
        parts.append(usage_part)

    action = getattr(event, "action", None)
    for attr in ("reason", "detail", "error", "message"):
        raw = getattr(event, attr, None)
        if isinstance(raw, str) and raw.strip() and raw != action:
            parts.append(_escape_markdown_cell(raw))
    recovery_command = getattr(event, "recovery_command", None)
    if isinstance(recovery_command, str) and recovery_command.strip():
        parts.append(f"command: `{_escape_markdown_cell(recovery_command)}`")
    return ", ".join(parts) if parts else "-"


_HIDDEN_COMPLETION_TYPES = (
    InteractiveExcludedCompletion,
    CompletingExcludedCompletion,
)

_DIAGNOSTIC_COMPLETION_TYPES = (
    InteractiveClaimInspectionRequired,
    ExternalExecutionHeldCompletion,
    ConfirmedExternalExecutionHeldCompletion,
    AbandonedExternalExecutionHeldCompletion,
    ActiveReservationHold,
    UnclaimedReservationHold,
    WorktreeCompletionHold,
    ForgeFailureCompletion,
    HandoffPreviewCompletion,
    PolicyHoldCompletion,
    PolicyUnavailableCompletion,
    TokenHoldCompletion,
    InteractiveClosedTargetHeld,
)


@dataclass(frozen=True, slots=True)
class PartitionedCompletionEvents:
    """レポート描画向けに分類された CompletionEvent 群。"""

    completions: list[CompletionEvent]
    diagnostics: list[CompletionEvent]
    hidden: list[CompletionEvent]


def _is_diagnostic_completion_event(event: CompletionEvent) -> bool:
    if isinstance(event, _DIAGNOSTIC_COMPLETION_TYPES):
        return True
    if isinstance(event, TaskWorktreeCompletion):
        return event.action == "completion_skipped_dirty_worktree"
    if isinstance(event, HandoffCollectionCompletion):
        return event.action == "completion_handoff_held"
    if isinstance(event, UsageLimitCompletion):
        return event.action == "usage_limit_held"
    if isinstance(event, PriorMergeEvidenceCompletion):
        return event.action in ("not_found", "indeterminate")
    return False


def partition_completion_events(
    events: Sequence[CompletionEvent],
) -> PartitionedCompletionEvents:
    """CompletionEvent を完了・診断/保留・非表示の3カテゴリへ分類する。"""
    completions: list[CompletionEvent] = []
    diagnostics: list[CompletionEvent] = []
    hidden: list[CompletionEvent] = []
    for event in events:
        if isinstance(event, _HIDDEN_COMPLETION_TYPES):
            hidden.append(event)
        elif _is_diagnostic_completion_event(event):
            diagnostics.append(event)
        else:
            completions.append(event)
    return PartitionedCompletionEvents(
        completions=completions,
        diagnostics=diagnostics,
        hidden=hidden,
    )


def _render_event_table_markdown(
    heading: str, events: Sequence[CompletionEvent]
) -> list[str]:
    if not events:
        return []
    lines = [
        heading,
        "",
        "| Issue | サブタスクID | アクション | 詳細 |",
        "| --- | --- | --- | --- |",
    ]
    for event in events:
        issue_num = getattr(event, "issue_number", None)
        issue_cell = (
            f"#{issue_num}"
            if isinstance(issue_num, int) and not isinstance(issue_num, bool)
            else "-"
        )
        subtask_id = getattr(event, "subtask_id", None)
        subtask_cell = f"`{_escape_markdown_cell(subtask_id)}`" if subtask_id else "`-`"
        action = getattr(event, "action", None)
        action_cell = f"`{_escape_markdown_cell(action)}`" if action else "`-`"
        detail_cell = _format_completion_detail(event)
        lines.append(
            f"| {issue_cell} | {subtask_cell} | {action_cell} | {detail_cell} |"
        )
    lines.append("")
    return lines


def render_completions_markdown(events: Sequence[CompletionEvent]) -> list[str]:
    """完了・状態遷移イベントをMarkdown表形式で描画する。"""
    partitioned = partition_completion_events(events)
    return _render_event_table_markdown(
        "### ✅ 完了イベント（Completion）", partitioned.completions
    )


def render_diagnostic_events_markdown(events: Sequence[CompletionEvent]) -> list[str]:
    """進行中タスクに関する診断・保留イベントをMarkdown表形式で描画する。"""
    partitioned = partition_completion_events(events)
    return _render_event_table_markdown(
        "### 🔍 進行中・保留イベント（Diagnostics / Holds）",
        partitioned.diagnostics,
    )


def render_in_progress_markdown(tasks: Sequence[InProgressTaskSummary]) -> list[str]:
    """進行中タスクをMarkdown表形式で描画する。"""
    if not tasks:
        return []
    lines = [
        "### 🔄 進行中タスク（In-Progress）",
        "",
        "| Issue | サブタスクID | 状態 / 詳細 |",
        "| --- | --- | --- |",
    ]
    for task in tasks:
        subtask_cell = (
            f"`{_escape_markdown_cell(task.subtask_id)}`" if task.subtask_id else "`-`"
        )
        if task.owner_kind and task.branch:
            detail_cell = (
                f"`{_escape_markdown_cell(task.owner_kind)}` "
                f"(`{_escape_markdown_cell(task.branch)}`)"
            )
        elif task.owner_kind:
            detail_cell = f"`{_escape_markdown_cell(task.owner_kind)}`"
        elif task.branch:
            detail_cell = f"`{_escape_markdown_cell(task.branch)}`"
        else:
            detail_cell = "`in-progress`"
        lines.append(f"| #{task.issue_number} | {subtask_cell} | {detail_cell} |")
    lines.append("")
    return lines


def render_promotions_markdown(events: Sequence[PromotionEvent]) -> list[str]:
    """昇格イベントをMarkdown表形式で描画する。"""
    if not events:
        return []
    lines = [
        "### ⬆️ 昇格イベント（Promotion）",
        "",
        "| Issue | サブタスクID | 詳細 |",
        "| --- | --- | --- |",
    ]
    for event in events:
        subtask = _escape_markdown_cell(event.subtask_id or "-") or "-"
        details: list[str] = []
        if event.intent_id:
            details.append(f"intent: `{_escape_markdown_cell(event.intent_id)}`")
        if event.recovered:
            details.append("以前のcycleの昇格を検証")
        detail_cell = " / ".join(details) if details else "-"
        lines.append(f"| #{event.issue_number} | `{subtask}` | {detail_cell} |")
    lines.append("")
    return lines


def _format_deviation_detail(event: DeviationEvent) -> str:
    parts: list[str] = []
    recompute_count = getattr(event, "recompute_count", None)
    if recompute_count is not None:
        parts.append(f"recompute_count: {recompute_count}")
    conflicts = getattr(event, "conflicts", None)
    if conflicts:
        items = [
            f"{_escape_markdown_cell(c.subtask_id)} vs "
            f"{_escape_markdown_cell(c.other_subtask_id)} "
            f"({c.similarity:.2f}, {_escape_markdown_cell(c.reason)})"
            for c in conflicts
        ]
        parts.append(f"conflicts: {', '.join(items)}")
    return " / ".join(parts) if parts else "-"


def render_deviations_markdown(events: Sequence[DeviationEvent]) -> list[str]:
    """footprint逸脱イベントをMarkdown表形式で描画する。"""
    if not events:
        return []
    lines = [
        "### ⚠️ footprint逸脱イベント（Deviation）",
        "",
        "| Issue | アクション | 逸脱ファイル | 詳細 |",
        "| --- | --- | --- | --- |",
    ]
    for event in events:
        action = _escape_markdown_cell(event.action or "-") or "-"
        files = (
            ", ".join(
                f"`{_escape_markdown_cell(path)}`" for path in event.deviated_files
            )
            or "-"
        )
        detail_cell = _format_deviation_detail(event)
        lines.append(
            f"| #{event.issue_number} | `{action}` | {files} | {detail_cell} |"
        )
    lines.append("")
    return lines
