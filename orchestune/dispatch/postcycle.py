"""#232: dispatch cycle後のベストエフォート後処理オーケストレーション。

`dispatch_cycle.run_dispatch_cycle`とは別の、`dispatcher.main()`から呼ばれる
ポストサイクルのワークフロー群（保留レビューのポーリング・意味的レビューを
含むIntegrator実行・親Issue完了処理）を集約する。いずれも失敗してもmain()の
続行を妨げないベストエフォート処理である。
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from dataclasses import replace
from typing import Any, cast

from orchestune.consistency.models import (
    ConsistencyFinding,
    ConsistencyScope,
    FindingSeverity,
)
from orchestune.consistency.supervisor import (
    ConsistencyCycleReport,
    ConsistencyMode,
    EvaluatedFinding,
    RepairDisposition,
    extract_evaluated_findings,
)
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.events import (
    AbandonedExternalExecutionHeldCompletion,
    AbandonmentPersistenceFailureCompletion,
    ChangesRequestedEscalationCompletion,
    CompletingExcludedCompletion,
    CompletionEvent,
    ConfirmedExternalExecutionHeldCompletion,
    DeviationEvent,
    EarlyDeathRequeuedCompletion,
    ExternalExecutionHeldCompletion,
    InteractiveExcludedCompletion,
    PromotionEvent,
    ReclaimedCompletion,
    ReviewTimeoutRequeuedCompletion,
    StaleEntryDiscardedCompletion,
    TaskWorktreeCompletion,
    UsageLimitCompletion,
    WorktreeCompletion,
)
from orchestune.dispatch.cycle.run import CycleReport
from orchestune.dispatch.reporting.summary import (
    merge_skips,
    render_forge_warnings_markdown,
    render_skipped_markdown,
)
from orchestune.dispatch.result import PhaseResult, PhaseStatus
from orchestune.dispatch.reviewer import (
    ReviewerBotSetting,
    reviewer_for_installed_vendors,
)
from orchestune.forge import Forge, ForgeAuthError
from orchestune.integrator.parent_completion import process_parent_completion
from orchestune.integrator.types import IntegrationStatus
from orchestune.issue_notice import NoticeOutcome, post_notice_if_changed
from orchestune.models import Usage


def _run_best_effort_phase(
    *,
    phase_name: str,
    report_label: str,
    work: Callable[[], dict],
    auth_error: ForgeAuthError | None,
    auth_error_message: str,
    failure_message: str,
    evaluate_report: Callable[[dict], tuple[PhaseStatus, bool]] | None = None,
) -> PhaseResult:
    """#232: main()から呼ばれるベストエフォート後処理フェーズの共通実行部。

    `_process_parent_completion`などのtry/exceptボイラープレートを集約する。
    失敗してもここでは例外を投げず、`PhaseResult`として返すだけでmain()の続行を妨げない。
    """
    try:
        if auth_error is not None:
            raise auth_error

        report = work()
        print(f"{report_label}:", file=sys.stderr)
        print(json.dumps(report, ensure_ascii=False, indent=2), file=sys.stderr)

        if evaluate_report is not None:
            status, retryable = evaluate_report(report)
        else:
            status, retryable = PhaseStatus.SUCCESS, False

        return PhaseResult(
            phase_name=phase_name,
            status=status,
            report=report,
            retryable=retryable,
            stage="post_cycle",
        )
    except ForgeAuthError as e:
        print(f"Error: {auth_error_message}: {e}", file=sys.stderr)
        return PhaseResult(
            phase_name=phase_name,
            status=PhaseStatus.FATAL_FAILURE,
            error_message=str(e),
            retryable=False,
            stage="post_cycle",
        )
    except Exception as e:  # noqa: BLE001 - boundary: normalize hook failures into the existing retryable/fatal phase result
        print(f"Warning: {failure_message}: {e}", file=sys.stderr)
        return PhaseResult(
            phase_name=phase_name,
            status=PhaseStatus.RETRYABLE_FAILURE,
            error_message=str(e),
            retryable=True,
            stage="post_cycle",
        )


# footprint逸脱の判定（dispatch_rebase.py の _decide_footprint_deviation_outcome）が
# 返しうる`action`のうち、この2つは「何も新しく判断・遷移しなかった」ことを示す
# だけの結果である。`already_forced_serial`は、対象active worktreeが既に強制直列化
# 済みである限り、状態が変わらなくても毎サイクル同じイベントとして再生成され続ける
# （チャーン防止のための早期returnがそのままイベントにもなってしまうため）。
# これをそのまま「イベントあり」の判定材料にすると、空サイクルスキップのガードが
# 実質的に無力化され、force-serial状態が解消するまで毎サイクル同じ内容のコメントを
# 親Issueへ投稿し続けてしまう（#402レビュー指摘）。
_STEADY_STATE_DEVIATION_ACTIONS = frozenset(
    {"already_forced_serial", "skipped_unknown_subtask"}
)


def _noteworthy_deviation_events(report: CycleReport) -> list[DeviationEvent]:
    """`report.deviation_events`のうち、定常状態の再通知ではないものだけを返す。"""
    return [
        event
        for event in report.deviation_events
        if event.action not in _STEADY_STATE_DEVIATION_ACTIONS
    ]


def _completion_item_fields(
    event: CompletionEvent,
) -> tuple[int, str | None, str, Usage | None]:
    if isinstance(
        event,
        WorktreeCompletion
        | EarlyDeathRequeuedCompletion
        | ReviewTimeoutRequeuedCompletion,
    ):
        return event.issue_number, event.subtask_id, event.action, event.usage
    if isinstance(
        event,
        TaskWorktreeCompletion
        | ExternalExecutionHeldCompletion
        | ConfirmedExternalExecutionHeldCompletion
        | AbandonedExternalExecutionHeldCompletion
        | InteractiveExcludedCompletion
        | CompletingExcludedCompletion
        | ReclaimedCompletion
        | StaleEntryDiscardedCompletion
        | AbandonmentPersistenceFailureCompletion
        | UsageLimitCompletion,
    ):
        return event.issue_number, event.subtask_id, event.action, None
    if isinstance(event, ChangesRequestedEscalationCompletion):
        return event.issue_number, event.subtask_id, event.action, None
    return event.issue_number, None, event.action, None


def _format_promotion_item(event: PromotionEvent) -> str:
    """#1296: a late report is not a promotion of this cycle; say so."""
    note = "（以前のcycleの昇格を検証）" if event.recovered else ""
    return f"`{event.to_dict()}`{note}"


def _format_completion_item(event: CompletionEvent) -> str:
    issue_num, subtask_id, action, usage = _completion_item_fields(event)

    if not (issue_num and subtask_id):
        return f"`{event.to_dict()}`"

    prefix = f"Issue #{issue_num}（`{subtask_id}`）"
    if usage is not None:
        model = usage.model or "不明"
        tokens = usage.total_tokens
        tokens_str = f"{tokens:,} tokens" if tokens is not None else "不明"
        return f"{prefix}: `{action}` [Model: `{model}`, Tokens: **{tokens_str}**]"
    return f"{prefix}: `{action}` [Model: `不明`, Tokens: **不明**]"


_NORMAL_INTEGRATION_STATUSES = frozenset(
    {
        IntegrationStatus.SUCCESS.value,
        IntegrationStatus.NO_DONE_TASKS.value,
        IntegrationStatus.SEMANTIC_REVIEW_PENDING.value,
    }
)
_COMPOSITE_INTEGRATION_STATUSES = frozenset(
    {
        IntegrationStatus.COMPOSITE_SUCCESS.value,
        IntegrationStatus.COMPOSITE_PARTIAL_SUCCESS.value,
        IntegrationStatus.COMPOSITE_FAILURE.value,
    }
)


def _select_parent_integration_report(
    integrator_report: Any, parent_issue_number: int | None
) -> dict[str, Any] | None:
    if not isinstance(integrator_report, dict):
        return None
    raw_status = integrator_report.get("status")
    status_val = getattr(raw_status, "value", raw_status)
    if status_val not in _COMPOSITE_INTEGRATION_STATUSES:
        return integrator_report
    details = integrator_report.get("details")
    if (
        not isinstance(parent_issue_number, int)
        or isinstance(parent_issue_number, bool)
        or not isinstance(details, dict)
    ):
        return None
    chosen = details.get(f"issue_{parent_issue_number}")
    return chosen if isinstance(chosen, dict) else None


def _format_child_review_gate_failure_line(raw: dict[str, Any]) -> str:
    issue = raw.get("issue_number")
    reason = raw.get("reason") or "unknown"
    sha = raw.get("expected_sha")
    target = f"Issue #{issue}" if isinstance(issue, int) else "対象子 Issue 不明"
    sha_suffix = f" (SHA: `{sha[:8]}`)" if isinstance(sha, str) and sha else ""
    return f"- 対象子 Issue: {target} — 理由: `{reason}`{sha_suffix}"


def _integration_detail_lines(parent_report: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    gate_failures = parent_report.get("child_review_gate_failures")
    if isinstance(gate_failures, list):
        for item in gate_failures:
            if isinstance(item, dict):
                lines.append(_format_child_review_gate_failure_line(item))
    error = parent_report.get("error")
    if isinstance(error, str) and error.strip():
        lines.append(f"- 詳細: {error.strip().splitlines()[0]}")
    failed_reasons = parent_report.get("failed_reasons")
    if isinstance(failed_reasons, dict):
        for task_id, msg in failed_reasons.items():
            summary = str(msg).strip().splitlines()[0] if str(msg).strip() else "不明"
            lines.append(f"- 失敗タスク: `{task_id}` — {summary}")
    blocked_reasons = parent_report.get("blocked_reasons")
    if isinstance(blocked_reasons, dict):
        for task_id, msg in blocked_reasons.items():
            summary = str(msg).strip().splitlines()[0] if str(msg).strip() else "不明"
            lines.append(f"- ブロックタスク: `{task_id}` — {summary}")
    exec_failures = parent_report.get("execution_failures")
    if isinstance(exec_failures, list):
        for item in exec_failures:
            if isinstance(item, dict):
                cause = item.get("cause") or "unknown"
                stage = item.get("stage") or "unknown"
                lines.append(f"- 実行エラー: `{cause}` (`{stage}`)")
    return lines


def _render_integration_status_markdown(
    integrator_report: Any, parent_issue_number: int | None = None
) -> list[str]:
    parent_report = _select_parent_integration_report(
        integrator_report, parent_issue_number
    )
    if parent_report is None:
        return []
    raw_status = parent_report.get("status")
    status = getattr(raw_status, "value", raw_status)
    if (
        not isinstance(status, str)
        or not status
        or status in _NORMAL_INTEGRATION_STATUSES
    ):
        return []

    lines = ["### 🛑 統合状態（Integration）", f"- ステータス: `{status}`"]
    lines.extend(_integration_detail_lines(parent_report))
    status_cmd = (
        f"orchestune status -p {parent_issue_number}"
        if isinstance(parent_issue_number, int) and parent_issue_number > 0
        else "orchestune status"
    )
    if status == IntegrationStatus.REVIEW_GATE_BLOCKED.value:
        lines.append(
            "- 次の対応: 対象子 Issue のレビュー証跡を確認するか手動マージ後に"
            f"状態を確認してください（`{status_cmd}`）"
        )
    else:
        lines.append(f"- 次の対応: 統合状態の詳細を確認してください（`{status_cmd}`）")
    lines.append("")
    return lines


def _format_event_log_comment(
    report: CycleReport,
    deviation_events: list[DeviationEvent],
    child_review_gate: str = "required",
    integrator_report: Any | None = None,
    parent_issue_number: int | None = None,
) -> str:
    lines = ["## 🤖 Orchestune Dispatch Cycle Report\n"]
    if child_review_gate == "off":
        lines.append(
            "> [!WARNING]\n"
            "> **Child Review Gate is OFF**: 子タスクのレビュー合格証跡の検証は行われません。\n"
        )
    lines.append(f"Quota slots available: **{report.quota_slots_available}**\n")

    sections = [
        (
            "🚀 選定タスク（Selected）",
            [f"Issue #{t.issue_number}（`{t.subtask_id}`）" for t in report.selected],
        ),
        (
            "⚠️ footprint逸脱イベント（Deviation）",
            [f"`{event.to_dict()}`" for event in deviation_events],
        ),
        (
            "✅ 完了イベント（Completion）",
            [_format_completion_item(event) for event in report.completion_events],
        ),
        (
            "⬆️ 昇格イベント（Promotion）",
            [_format_promotion_item(event) for event in report.promotion_events],
        ),
    ]
    for header, items in sections:
        if not items:
            continue
        lines.append(f"### {header}")
        lines.extend(f"- {item}" for item in items)
        lines.append("")

    lines.extend(
        _render_integration_status_markdown(
            integrator_report, parent_issue_number=parent_issue_number
        )
    )

    # #787: 未選定タスクの有無は`_post_event_log_comment`の投稿要否
    # (`has_events`)には算入しない。未選定は毎サイクル起こりうるため、算入すると
    # 何も動いていないサイクルでも親Issueにコメントが積み上がる。
    lines.extend(
        render_skipped_markdown(merge_skips(report.skips, report.scheduling_decisions))
    )
    lines.extend(render_forge_warnings_markdown(report.forge_warnings))
    return "\n".join(lines)


def _merge_cycle_reports_for_comment(
    report: CycleReport, pre_integration_report: CycleReport | None
) -> CycleReport:
    if pre_integration_report is None:
        return report

    combined_completions = list(report.completion_events)
    seen = {getattr(e, "issue_number", None) for e in combined_completions}
    for e in pre_integration_report.completion_events:
        if getattr(e, "issue_number", None) not in seen:
            combined_completions.append(e)

    def _merge_unique[T](first: list[T], second: list[T]) -> list[T]:
        res = list(first)
        for item in second:
            if item not in res:
                res.append(item)
        return res

    return replace(
        report,
        completion_events=combined_completions,
        deviation_events=_merge_unique(
            report.deviation_events, pre_integration_report.deviation_events
        ),
        promotion_events=_merge_unique(
            report.promotion_events, pre_integration_report.promotion_events
        ),
        skips=_merge_unique(report.skips, pre_integration_report.skips),
        forge_warnings=_merge_unique(
            report.forge_warnings, pre_integration_report.forge_warnings
        ),
    )


def _has_duplicate_integration_status_comment(
    forge: Forge, parent_issue_number: int, integration_block: str
) -> bool:
    if not integration_block:
        return False
    try:
        comments = forge.list_comments(parent_issue_number)
    except Exception:  # noqa: BLE001 - best-effort deduplication
        return False
    if not isinstance(comments, list):
        return False
    for comment in reversed(comments):
        if not isinstance(comment, dict):
            continue
        body = comment.get("body")
        if isinstance(body, str) and "## 🤖 Orchestune Dispatch Cycle Report" in body:
            return integration_block in body
    return False


def _post_event_log_comment(
    config: DispatcherConfig,
    report: CycleReport,
    auth_error: ForgeAuthError | None = None,
    pre_integration_report: CycleReport | None = None,
    integrator_report: Any | None = None,
) -> PhaseResult:
    """#396: ディスパッチサイクルの意思決定ログを親Issueへコメント投稿する。

    `events.jsonl`はgitignore対象でCI環境では実行のたびに揮発するため、
    恒久的なトレーサビリティを補完する。GitHub Actions artifactは
    Actions固有機能でありローカル実行・Codex Cloud等では成立しないため、
    Orchestuneが全実行環境で共通して前提にできる`gh`（`Forge.add_comment`）
    経由で親Issueへ投稿する方式を採る（#396のコメント参照）。
    ベストエフォート処理: 失敗しても警告を出すだけでmain()は続行する。

    頻繁なディスパッチサイクルで親Issueが空コメントに埋め尽くされるのを
    防ぐため、選定・逸脱・完了・昇格のいずれのイベントも無いサイクルでは
    投稿をスキップする。footprint逸脱のうち、状態が変わらず定常的に再生成
    され続ける種類のイベント（`_noteworthy_deviation_events`参照）は、この
    判定・投稿内容のいずれからも除外する。
    """

    def work() -> dict:
        eff_report = _merge_cycle_reports_for_comment(report, pre_integration_report)
        deviation_events = _noteworthy_deviation_events(eff_report)
        has_cycle_events = bool(
            eff_report.selected
            or deviation_events
            or eff_report.completion_events
            or eff_report.promotion_events
        )
        integration_lines = _render_integration_status_markdown(
            integrator_report, parent_issue_number=config.parent_issue_number
        )
        if not has_cycle_events:
            if not integration_lines:
                return {"posted": False, "reason": "no events in this cycle"}
            if _has_duplicate_integration_status_comment(
                config.resolved_forge,
                config.parent_issue_number,
                "\n".join(integration_lines).strip(),
            ):
                return {
                    "posted": False,
                    "reason": "duplicate integration status in this cycle",
                }

        body = _format_event_log_comment(
            eff_report,
            deviation_events,
            child_review_gate=config.child_review_gate,
            integrator_report=integrator_report,
            parent_issue_number=config.parent_issue_number,
        )
        config.resolved_forge.add_comment(config.parent_issue_number, body)
        return {"posted": True, "issue_number": config.parent_issue_number}

    return _run_best_effort_phase(
        phase_name="post_event_log_comment",
        report_label="Event Log Comment Report",
        work=work,
        auth_error=auth_error,
        auth_error_message="authentication failed while posting event log comment",
        failure_message="failed to post event log comment to parent issue",
    )


def _process_parent_completion(
    config: DispatcherConfig, auth_error: ForgeAuthError | None = None
) -> PhaseResult:
    """#170: 親Issue配下の全子Issue完了検知→最終PR用意、および最終PRの
    マージ検知→親Issueクローズを行う。ベストエフォート処理: 失敗しても警告を
    出すだけでmain()は続行する。
    """

    def work() -> dict:
        return process_parent_completion(
            config.parent_issue_number,
            config.apply,
            forge=config.forge,
            final_acceptance_review=config.final_acceptance_review,
            final_acceptance_reviewer=_final_acceptance_reviewer(config),
        )

    return _run_best_effort_phase(
        phase_name="process_parent_completion",
        report_label="Parent Completion Report",
        work=work,
        auth_error=auth_error,
        auth_error_message="authentication failed while processing parent completion",
        failure_message="failed to process parent completion",
    )


def _final_acceptance_reviewer(config: DispatcherConfig) -> str | None:
    if config.final_acceptance_review == "off":
        return None
    target = getattr(config.dispatch_target, "target_name", None)
    return reviewer_for_installed_vendors(
        cast(ReviewerBotSetting, config.semantic_review_provider),
        target if isinstance(target, str) else "local",
        config.reviewer_by_target,
        config.installed_review_vendors,
    )


_SEVERITY_ORDER: dict[FindingSeverity, int] = {
    FindingSeverity.INFO: 0,
    FindingSeverity.WARNING: 1,
    FindingSeverity.ERROR: 2,
    FindingSeverity.CRITICAL: 3,
}

_EXCLUDED_FINDING_PREFIXES: tuple[str, ...] = (
    "observation.",
    "supervisor.",
)

_EXCLUDED_FINDING_CODES: frozenset[str] = frozenset(
    {
        "execution.observation-unknown",
        "execution.forge-observation-unknown",
        "status.observation-unknown",
        "status.forge-observation-unknown",
    }
)


def _should_skip_finding_notice(finding: ConsistencyFinding) -> bool:
    if finding.code in _EXCLUDED_FINDING_CODES or "observation-unknown" in finding.code:
        return True
    if any(finding.code.startswith(prefix) for prefix in _EXCLUDED_FINDING_PREFIXES):
        return True
    severity_order = _SEVERITY_ORDER.get(finding.severity, 0)
    if severity_order < _SEVERITY_ORDER[FindingSeverity.WARNING]:
        return True
    return False


def render_finding_notice(
    finding: ConsistencyFinding,
    disposition: RepairDisposition | None = None,
) -> str:
    """整合性チェックで検出された未解決 finding の通知本文を生成する。"""
    lines = [
        f"### ⚠️ 整合性チェック警告: `{finding.code}`",
        "",
        f"- **重大度**: `{finding.severity.value}`",
        f"- **スコープ**: `{finding.scope.value}`",
        f"- **概要**: {finding.observed.summary}",
    ]
    if disposition is not None:
        lines.append(f"- **修復状況**: `{disposition.value}`")
    if finding.observed.details:
        lines.append("")
        lines.append("#### 詳細")
        for detail in finding.observed.details:
            lines.append(f"- {detail}")
    return "\n".join(lines)


def render_finding_resolved_notice(finding_code: str) -> str:
    """整合性チェック警告の解消通知本文を生成する。"""
    return (
        f"### ✅ 整合性チェック警告の解消: `{finding_code}`\n\n"
        f"検出されていた整合性チェック警告 `{finding_code}` は解消されました。"
    )


def post_finding_notices(
    forge: Forge,
    report: ConsistencyCycleReport,
    *,
    parent_issue_number: int | None = None,
) -> tuple[NoticeOutcome, ...]:
    """#790: ConsistencyCycleReport の findings を判定し、対象 Issue へ通知を投稿する。"""
    evaluated_findings = extract_evaluated_findings(report)
    outcomes: list[NoticeOutcome] = []

    for item in evaluated_findings:
        finding = item.finding
        if _should_skip_finding_notice(finding):
            continue

        target_issue_number: int | None = None
        if finding.scope is ConsistencyScope.TASK:
            if finding.subject_id is not None:
                try:
                    candidate = int(finding.subject_id)
                except ValueError:
                    candidate = None
                if candidate is not None and candidate > 0:
                    target_issue_number = candidate
        elif finding.scope in (ConsistencyScope.REPOSITORY, ConsistencyScope.PARENT):
            if parent_issue_number is not None and parent_issue_number > 0:
                target_issue_number = parent_issue_number

        if target_issue_number is None:
            continue

        kind = f"finding:{finding.code}"
        if item.disposition is RepairDisposition.RESOLVED:
            body = render_finding_resolved_notice(finding.code)
            outcome = post_notice_if_changed(
                forge,
                target_issue_number,
                kind=kind,
                body=body,
                update_only=True,
            )
        else:
            body = render_finding_notice(finding, disposition=item.disposition)
            outcome = post_notice_if_changed(
                forge,
                target_issue_number,
                kind=kind,
                body=body,
                update_only=False,
            )
        outcomes.append(outcome)

    return tuple(outcomes)


def _post_finding_notices(
    config: DispatcherConfig,
    report: CycleReport,
    auth_error: ForgeAuthError | None = None,
    pre_integration_report: CycleReport | None = None,
) -> PhaseResult:
    """#790: 整合性スーパーバイザの finding を issue_notice 経由で Issue に通知する。

    ベストエフォート処理: 失敗しても警告を出すだけで main() は続行する。
    """

    def work() -> dict:
        if config.consistency_mode is ConsistencyMode.OFF:
            return {
                "total_evaluated": 0,
                "outcomes": [],
                "skipped": "consistency_mode is off",
            }
        evaluated_findings: list[EvaluatedFinding] = []
        outcomes: list[NoticeOutcome] = []
        if pre_integration_report is not None:
            evaluated_findings.extend(
                extract_evaluated_findings(pre_integration_report.consistency)
            )
            outcomes.extend(
                post_finding_notices(
                    config.resolved_forge,
                    pre_integration_report.consistency,
                    parent_issue_number=config.parent_issue_number,
                )
            )
        evaluated_findings.extend(extract_evaluated_findings(report.consistency))
        outcomes.extend(
            post_finding_notices(
                config.resolved_forge,
                report.consistency,
                parent_issue_number=config.parent_issue_number,
            )
        )
        return {
            "total_evaluated": len(evaluated_findings),
            "outcomes": [outcome.value for outcome in outcomes],
        }

    return _run_best_effort_phase(
        phase_name="post_finding_notices",
        report_label="Consistency Finding Notices Report",
        work=work,
        auth_error=auth_error,
        auth_error_message="authentication failed while posting finding notices",
        failure_message="failed to post finding notices",
    )
