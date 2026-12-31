"""GitHub Step Summary / JSONレポートの整形（読み取り専用、副作用はファイル出力のみ）。"""

from __future__ import annotations

import dataclasses
import os
import sys

from orchestune.consistency.supervisor import consistency_cycle_to_dict
from orchestune.decision_explanation import (
    DecisionOutcome,
    WaitingOn,
    aggregate_waiting_explanations,
)
from orchestune.dispatch.cycle.report import LocalCliPreview, build_cycle_explanations
from orchestune.dispatch.cycle.run import CycleReport
from orchestune.dispatch.reporting.summary import (
    REASON_EXTERNAL_LOCK,
    format_skip_detail,
    merge_skips,
    partition_completion_events,
    render_forge_warnings_markdown,
    render_raw_output_ref_line,
    render_skipped_markdown,
    render_wait_aggregation_markdown,
    skip_record_to_dict,
)
from orchestune.dispatch.result import PhaseResult, PhaseStatus
from orchestune.dispatch.scoring import decision_to_dict
from orchestune.task_metadata import task_metadata_to_dict


def _format_post_cycle_summary(
    post_cycle_results: list[PhaseResult],
) -> list[str]:
    lines = [
        "### 🔄 後処理フェーズ結果（Post-Cycle Phases）",
        "| フェーズ名 | ステータス | 再試行要否 | 詳細 / エラー |",
        "| --- | --- | --- | --- |",
    ]
    for res in post_cycle_results:
        status_emoji = {
            PhaseStatus.SUCCESS: "✅ 成功",
            PhaseStatus.WARNING: "⚠️ 警告",
            PhaseStatus.RETRYABLE_FAILURE: "❌ 失敗（再試行可能）",
            PhaseStatus.FATAL_FAILURE: "🚨 致命的失敗",
        }.get(res.status, res.status.value)
        retry_text = "🔄 必要" if res.retryable else "-"
        detail = res.error_message if res.error_message else "-"
        lines.append(
            f"| `{res.phase_name}` | {status_emoji} | {retry_text} | {detail} |"
        )
    lines.append("")
    return lines


def _format_integrator_summary(integrator_report: dict) -> list[str]:
    lines = [
        "### 🔍 仮マージ検証（Integrator）結果",
        f"全体ステータス: **{integrator_report.get('status', 'unknown')}**\n",
    ]
    merged = integrator_report.get("merged", [])
    failed = integrator_report.get("failed", [])
    failed_reasons = integrator_report.get("failed_reasons", {})
    integration_pr_number = integrator_report.get("integration_pr_number")

    if not merged and not failed:
        lines.append("検証対象の完了タスク（`status:done`）はありませんでした。\n")
    else:
        lines.append("| サブタスクID | 結果 | 詳細 / 理由 |")
        lines.append("| --- | --- | --- |")
        for task_id in merged:
            lines.append(
                f"| `{task_id}` | ✅ 成功 | 仮マージCI通過またはマージ済みスキップ |"
            )
        for task_id in failed:
            reason = failed_reasons.get(task_id, "不明なエラー")
            lines.append(f"| `{task_id}` | ❌ 失敗 | {reason.split(chr(10))[0]} |")
        lines.append("")

    lines.extend(_format_execution_failures(integrator_report))

    if integration_pr_number:
        repo_slug = os.environ.get("GITHUB_REPOSITORY")
        pr_ref = (
            f"https://github.com/{repo_slug}/pull/{integration_pr_number}"
            if repo_slug
            else f"#{integration_pr_number}"
        )
        lines.append(
            f"➡️ **統合PR #{integration_pr_number}** が作成/検出されました。"
            f"最終マージには人間によるレビューが必要です: {pr_ref}\n"
        )
    return lines


def _format_execution_failures(integrator_report: dict) -> list[str]:
    """#820: show why an integration attempt stopped, not just that it failed."""
    failures = list(integrator_report.get("execution_failures", []))
    for detail in integrator_report.get("details", {}).values():
        failures.extend(detail.get("execution_failures", []))
    if not failures:
        return []
    lines = [
        "#### ⏱️ 実行期限・停止の失敗（Execution failures）",
        "| 原因 | 段階 | 対象 | 上限 (設定/有効 秒) | 試行 | 次回可能日時 | 停止 / rollback / 書き込み |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for failure in failures:
        target = (
            f"#{failure.get('issue_number')} `{failure.get('subtask_id')}`"
            if failure.get("issue_number") is not None
            else "-"
        )
        limits = (
            f"{failure.get('configured_limit_seconds')} / "
            f"{failure.get('effective_limit_seconds')}"
        )
        attempt = f"{failure.get('attempt')}/{failure.get('max_attempts')}"
        confirmations = (
            f"stop={failure.get('stop_confirmed')} "
            f"rollback={failure.get('rollback_confirmed')} "
            f"write={failure.get('side_effect_state')}"
        )
        lines.append(
            f"| `{failure.get('cause')}` | `{failure.get('stage')}` | {target} | "
            f"{limits} | {attempt} | {failure.get('next_retry_at') or '-'} | "
            f"{confirmations} |"
        )
    lines.append("")
    return lines


def _format_scheduling_decisions(cycle_report: CycleReport) -> list[str]:
    """#660: 全候補の選定理由・rank・推定costを表として出す。

    起動されなかった候補こそ「なぜ選ばれなかったか」が運用上の関心事なので、
    選出分だけでなく候補全件を載せる。
    """
    if not cycle_report.scheduling_decisions:
        return []
    lines = [
        "### 🧮 スケジューリング判定（Scheduling Decisions）",
        f"モード: `{cycle_report.scheduling_decisions[0].mode}`\n",
        "| サブタスクID | Issue番号 | スコア | bottom level | 解放数 | rank精度 | 推定トークン | 結果 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for decision in cycle_report.scheduling_decisions:
        tokens = "-" if decision.estimated_tokens is None else decision.estimated_tokens
        rank_accuracy = (
            "cyclic-fallback"
            if not decision.exact_bottom_level
            else "downstream-fallback"
            if not decision.exact_downstream
            else "exact"
        )
        if decision.selected:
            outcome = "✅ 起動"
        elif decision.detail:
            outcome = (
                f"⏸️ 見送り (`{decision.reason}`: "
                f"{format_skip_detail(decision.detail)})"
            )
        else:
            outcome = f"⏸️ 見送り (`{decision.reason}`)"
        lines.append(
            f"| `{decision.subtask_id}` | #{decision.issue_number} | "
            f"{decision.score:.3f} | {decision.bottom_level:.0f} | "
            f"{decision.downstream_count} | {rank_accuracy} | {tokens} | {outcome} |"
        )
    lines.append("")
    return lines


def _describe_lock_conflict_entry(entry: dict) -> str:
    kind = str(entry.get("kind", ""))
    source = str(entry.get("source", ""))
    files = entry.get("files") or []
    if kind == "branch-diff-unavailable":
        return f"{source} (diff unavailable)"
    if kind == "pr-files-truncated":
        return f"{source} (file list truncated)"
    if files:
        return f"{source} [{', '.join(str(f) for f in files)}]"
    return source


def _lock_conflict_detail(cycle_report: CycleReport, issue_number: int) -> str:
    conflicts = cycle_report.external_lock_conflicts.get(issue_number, [])
    if conflicts:
        head = _describe_lock_conflict_entry(conflicts[0])
        raw = head if len(conflicts) == 1 else f"{head}, +{len(conflicts) - 1}"
        return format_skip_detail(raw) or "-"
    for skip in cycle_report.skips:
        if (
            skip.issue_number == issue_number
            and skip.reason == REASON_EXTERNAL_LOCK
            and skip.detail
        ):
            return format_skip_detail(skip.detail) or "-"
    return "-"


def _format_lock_changes(cycle_report: CycleReport) -> list[str]:
    lines = ["### 🔒 外部ロック（External Lock）変更"]
    to_lock = cycle_report.lock_changes.get("to_lock", [])
    to_unlock = cycle_report.lock_changes.get("to_unlock", [])
    if not to_lock and not to_unlock:
        lines.append("外部ロックの変更はありませんでした。\n")
        return lines
    lines.append("| サブタスクID | Issue番号 | アクション | 詳細（衝突先） |")
    lines.append("| --- | --- | --- | --- |")
    lines.extend(
        f"| `{task.subtask_id}` | #{task.issue_number} | "
        "🔒 ロック付与 (`status:external-lock`) | "
        f"{_lock_conflict_detail(cycle_report, task.issue_number)} |"
        for task in to_lock
    )
    lines.extend(
        f"| `{task.subtask_id}` | #{task.issue_number} | 🔓 ロック解除 | - |"
        for task in to_unlock
    )
    lines.append("")
    return lines


_LOCAL_CLI_NAMES = frozenset({"claude-cli", "agy-cli", "codex-cli", "grok-cli"})
_LOCAL_CLI_APPLY_WARNING = (
    "Local CLI launch with --apply requires explicit --allow-unsafe-agent-execution."
)


def local_cli_preview_from_target(target: object) -> LocalCliPreview | None:
    """Build the preview plan from an already constructed target."""
    if not getattr(target, "preview", False):
        return None
    name = getattr(target, "target_name", None)
    if name not in _LOCAL_CLI_NAMES:
        return None
    requires_opt_in = bool(getattr(target, "requires_unsafe_opt_in", False))
    custom_command = getattr(target, "semantic_fix_custom_local_cmd", None)
    reviewer = getattr(target, "reviewer_bot", None)
    return LocalCliPreview(
        target=str(name),
        reviewer=reviewer if isinstance(reviewer, str) else None,
        command_source="custom" if custom_command else "builtin",
        requires_unsafe_opt_in=requires_opt_in,
        warning_code=(
            "unsafe_agent_execution_opt_in_required" if requires_opt_in else None
        ),
    )


def render_local_cli_preview_lines(plan: LocalCliPreview) -> list[str]:
    reviewer = plan.reviewer if plan.reviewer is not None else "null"
    lines = [
        (
            "[orchestune:preview] local CLI "
            f"target={plan.target} reviewer={reviewer} "
            f"command_source={plan.command_source}"
        )
    ]
    if plan.command_source == "builtin":
        lines.append(
            "[orchestune:preview] builtin CLI=" + plan.target.removesuffix("-cli")
        )
    else:
        lines.append("[orchestune:preview] custom command configured")
    if plan.requires_unsafe_opt_in:
        lines.append(_LOCAL_CLI_APPLY_WARNING)
    return lines


def _format_status_initializations(cycle_report: CycleReport) -> list[str]:
    events = getattr(cycle_report, "status_initializations", None) or []
    if not events:
        return []
    lines = [
        "### 🏷️ 初期ステータス補完（Status Initializations）",
        "| Issue番号 | 付与予定/対象ラベル | 結果 | 理由 |",
        "| --- | --- | --- | --- |",
    ]
    for event in events:
        label = f"`{event.target_label}`" if event.target_label else "-"
        lines.append(
            f"| #{event.issue_number} | {label} | `{event.result}` | {event.reason} |"
        )
    lines.append("")
    return lines


def _format_reconciliation_and_explanations(cycle_report: CycleReport) -> list[str]:
    explanations, reconciliation = build_cycle_explanations(cycle_report)
    lines: list[str] = []
    if reconciliation.degraded:
        lines.append(
            f"⚠️ **完全性チェック finding ({len(reconciliation.findings)}件)**: "
            f"input={reconciliation.input_count}, output={reconciliation.output_count}"
        )
        for finding in reconciliation.findings:
            lines.append(f"- `{finding.code}` ({finding.subject}): {finding.message}")
        lines.append("")
    else:
        lines.append(
            f"照合結果: input={reconciliation.input_count} / "
            f"output={reconciliation.output_count} / "
            f"outcomes={reconciliation.outcome_counts}"
        )
        lines.append("")
    actionable = [
        exp
        for exp in explanations
        if exp.outcome in {DecisionOutcome.EXCLUDED, DecisionOutcome.FAILED}
        or exp.waiting_on is WaitingOn.USER
    ]
    if actionable:
        lines.extend(
            [
                "### 🔎 除外・要判断の対象（Excluded / Action Required）",
                "| 対象 | 結果 | 理由コード | 待機先 | 詳細 | 次の一手 |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
        )
        for exp in actionable:
            lines.append(
                f"| `{exp.subject}` | `{exp.outcome.value}` | `{exp.reason_code}` | "
                f"`{exp.waiting_on.value}` | {exp.detail or '-'} | {exp.next_action or '-'} |"
            )
        lines.append("")
    wait_entries = aggregate_waiting_explanations(explanations)
    if wait_entries:
        lines.extend(render_wait_aggregation_markdown(wait_entries))
    raw_ref = getattr(cycle_report, "raw_output_ref", None)
    if raw_ref is not None:
        lines.append(render_raw_output_ref_line(raw_ref))
        lines.append("")
    return lines


def _format_cycle_report_summary(cycle_report: CycleReport) -> list[str]:
    lines = ["### 🚀 新規起動タスク"]
    if not cycle_report.selected:
        lines.append("今回新たに起動されたタスクはありません。\n")
    else:
        has_profiles = any(
            t.issue_number in cycle_report.execution_selections or t.execution_profile
            for t in cycle_report.selected
        )
        if has_profiles or cycle_report.execution_selections:
            lines.append(
                "| サブタスクID | Issue番号 | 優先度 | プロファイル | モデル |"
            )
            lines.append("| --- | --- | --- | --- | --- |")
            for task in cycle_report.selected:
                sel = cycle_report.execution_selections.get(task.issue_number)
                prof = sel.profile if sel else (task.execution_profile or "-")
                mdl = sel.model if (sel and sel.model) else "-"
                lines.append(
                    f"| `{task.subtask_id}` | #{task.issue_number} | {task.priority} | `{prof}` | `{mdl}` |"
                )
        else:
            lines.append("| サブタスクID | Issue番号 | 優先度 |")
            lines.append("| --- | --- | --- |")
            for task in cycle_report.selected:
                lines.append(
                    f"| `{task.subtask_id}` | #{task.issue_number} | {task.priority} |"
                )
        lines.append("")

    lines.extend(_format_lock_changes(cycle_report))
    lines.extend(_format_status_initializations(cycle_report))
    lines.extend(_format_reconciliation_and_explanations(cycle_report))
    if cycle_report.local_cli_preview is not None:
        lines.extend(render_local_cli_preview_lines(cycle_report.local_cli_preview))
    return (
        lines
        + render_skipped_markdown(
            merge_skips(cycle_report.skips, cycle_report.scheduling_decisions)
        )
        + render_forge_warnings_markdown(cycle_report.forge_warnings)
        + _format_scheduling_decisions(cycle_report)
    )


def write_github_step_summary(
    cycle_report: CycleReport | None,
    integrator_report: dict | None,
    summary_path: str,
    post_cycle_results: list[PhaseResult] | None = None,
    pre_integration_report: CycleReport | None = None,
) -> None:
    lines = ["## 🤖 Orchestune Dispatch Summary\n"]
    pre_completions = (
        partition_completion_events(
            pre_integration_report.completion_events
        ).completions
        if pre_integration_report
        else []
    )
    if pre_completions:
        lines.append("### 🏁 統合前サイクル完了検知（Pre-integration Completions）")
        lines.append("| サブタスクID | Issue番号 | アクション |")
        lines.append("| --- | --- | --- |")
        for event in pre_completions:
            lines.append(
                f"| `{getattr(event, 'subtask_id', '-')}` | #{getattr(event, 'issue_number', '-')} | `{getattr(event, 'action', 'completed')}` |"
            )
        lines.append("")
    if post_cycle_results:
        lines.extend(_format_post_cycle_summary(post_cycle_results))
    if integrator_report:
        lines.extend(_format_integrator_summary(integrator_report))
    if cycle_report:
        if getattr(cycle_report, "scheduling_deferred_reason", None):
            lines.append(
                f"⚠️ **スケジューリング保留**: `{cycle_report.scheduling_deferred_reason}`\n"
            )
        lines.extend(_format_cycle_report_summary(cycle_report))

    try:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception as e:  # noqa: BLE001 - boundary: optional CI summary output failure does not change dispatch result
        print(f"Warning: Failed to write to GITHUB_STEP_SUMMARY: {e}", file=sys.stderr)


def _report_to_dict(report: CycleReport) -> dict:
    d = {
        "applied": report.applied,
        "quota_slots_available": report.quota_slots_available,
        "selected": [task_metadata_to_dict(t) for t in report.selected],
        "lock_changes": {
            "to_lock": [
                task_metadata_to_dict(t) for t in report.lock_changes["to_lock"]
            ],
            "to_unlock": [
                task_metadata_to_dict(t) for t in report.lock_changes["to_unlock"]
            ],
        },
        "deviation_events": [event.to_dict() for event in report.deviation_events],
        "completion_events": [event.to_dict() for event in report.completion_events],
        "promotion_events": [event.to_dict() for event in report.promotion_events],
        "status_initializations": [
            event.to_dict()
            for event in (getattr(report, "status_initializations", None) or [])
        ],
        "scheduling_decisions": [
            decision_to_dict(decision) for decision in report.scheduling_decisions
        ],
        "skips": [skip_record_to_dict(record) for record in report.skips],
        "external_lock_conflicts": report.external_lock_conflicts,
        "forge_warnings": [event.to_dict() for event in report.forge_warnings],
        "execution_selections": {
            str(issue): dataclasses.asdict(sel)
            for issue, sel in report.execution_selections.items()
        }
        if report.execution_selections
        else {},
        "consistency": consistency_cycle_to_dict(report.consistency),
        "stage": getattr(report, "stage", "scheduling"),
    }
    explanations, reconciliation = build_cycle_explanations(report)
    d["decision_explanations"] = [exp.to_dict() for exp in explanations]
    d["reconciliation"] = reconciliation.to_dict()
    d["degraded"] = reconciliation.degraded
    raw_ref = getattr(report, "raw_output_ref", None)
    if raw_ref is not None:
        d["raw_output_ref"] = raw_ref.to_dict()
    if getattr(report, "scheduling_deferred_reason", None) is not None:
        d["scheduling_deferred_reason"] = report.scheduling_deferred_reason
    preview = getattr(report, "local_cli_preview", None)
    if preview is not None:
        d["local_cli_preview"] = preview.to_dict()
    return d
