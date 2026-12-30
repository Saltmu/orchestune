"""#232: dispatch cycle後のベストエフォート後処理オーケストレーション。

`dispatch_cycle.run_dispatch_cycle`とは別の、`dispatcher.main()`から呼ばれる
ポストサイクルのワークフロー群（保留レビューのポーリング・意味的レビューを
含むIntegrator実行・親Issue完了処理）を集約する。いずれも失敗してもmain()の
続行を妨げないベストエフォート処理である。
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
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
    CompletionEvent,
    DeviationEvent,
    PromotionEvent,
)
from orchestune.dispatch.cycle.run import CycleReport
from orchestune.dispatch.reporting.summary import (
    InProgressTaskSummary,
    merge_skips,
    partition_completion_events,
    render_completions_markdown,
    render_deviations_markdown,
    render_diagnostic_events_markdown,
    render_forge_warnings_markdown,
    render_in_progress_markdown,
    render_promotions_markdown,
    render_skipped_markdown,
)
from orchestune.dispatch.result import PhaseResult, PhaseStatus
from orchestune.dispatch.reviewer import (
    ReviewerBotSetting,
    reviewer_for_installed_vendors,
)
from orchestune.forge import Forge, ForgeAuthError
from orchestune.integrator.parent_completion import (
    final_pr_merge_state_path,
    process_parent_completion,
)
from orchestune.integrator.types import IntegrationStatus
from orchestune.issue_notice import NoticeOutcome, post_notice_if_changed
from orchestune.issue_parsing import parse_task_from_issue
from orchestune.labels import StatusLabel
from orchestune.ledger.run_state import load_run_state_readonly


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


def _format_promotion_item(event: PromotionEvent) -> str:
    """#1296: a late report is not a promotion of this cycle; say so."""
    note = "（以前のcycleの昇格を検証）" if event.recovered else ""
    return f"`{event.to_dict()}`{note}"


def _active_worktrees_by_issue(run_state_path: Path | None) -> dict[int, Any]:
    if run_state_path is None or not run_state_path.exists():
        return {}
    try:
        state = load_run_state_readonly(run_state_path)
    except Exception:  # noqa: BLE001 - best-effort enrichment
        return {}
    return {
        active.core.issue_number: active for active in state.active_worktrees.values()
    }


def _in_progress_summary(
    issue_number: int, subtask_id: str | None, active: Any | None
) -> InProgressTaskSummary:
    claim = getattr(active, "claim", None)
    core = getattr(active, "core", None)
    return InProgressTaskSummary(
        issue_number=issue_number,
        subtask_id=subtask_id,
        owner_kind=getattr(claim, "owner_kind", None),
        branch=getattr(core, "branch", None),
    )


_FINISHED_IN_CYCLE_ACTIONS = frozenset(
    {
        "completed",
        "completed_no_commits",
        "completed_orphaned_pr",
        "completed_without_outcome",
        "already_merged",
        "blocked_base_branch_red",
        "escalated_base_branch_red",
        "blocked_review_timeout",
        "not_needed",
        "not_needed_review_dispatched",
        "abandoned_pr_requeued",
        "escalated_reclaim_limit_exceeded",
        "usage_limit_requeued",
        "usage_limit_escalated",
        "early_death_requeued",
        "gc_reclaimed",
        "stale_active_entry_discarded",
        "escalated_due_to_changes_requested",
        "gc_released_interactive_closed_target",
    }
)


def _collect_in_progress_tasks(
    report: CycleReport, run_state_path: Path | None = None
) -> list[InProgressTaskSummary]:
    """`discovered_children` と `selected` から重複なく進行中タスクを抽出する。"""
    active_by_issue = _active_worktrees_by_issue(run_state_path)
    selected_ids = {task.issue_number for task in report.selected}
    finished_in_cycle = {
        getattr(event, "issue_number", None)
        for event in report.completion_events
        if getattr(event, "action", None) in _FINISHED_IN_CYCLE_ACTIONS
    } - selected_ids
    by_issue: dict[int, InProgressTaskSummary] = {}

    for issue in report.discovered_children or ():
        if (
            issue.state.upper() != "OPEN"
            or StatusLabel.IN_PROGRESS not in issue.labels
            or issue.number in finished_in_cycle
        ):
            continue
        subtask_id: str | None = None
        try:
            subtask_id = parse_task_from_issue(issue).subtask_id or None
        except Exception:  # noqa: BLE001 - best-effort parsing
            subtask_id = None
        by_issue[issue.number] = _in_progress_summary(
            issue.number, subtask_id, active_by_issue.get(issue.number)
        )

    for task in report.selected:
        existing = by_issue.get(task.issue_number)
        if existing is not None:
            if existing.subtask_id is None and task.subtask_id:
                by_issue[task.issue_number] = replace(
                    existing, subtask_id=task.subtask_id
                )
            continue
        by_issue[task.issue_number] = _in_progress_summary(
            task.issue_number,
            task.subtask_id or None,
            active_by_issue.get(task.issue_number),
        )

    return [by_issue[num] for num in sorted(by_issue)]


_NORMAL_INTEGRATION_STATUSES = frozenset(
    {
        IntegrationStatus.SUCCESS.value,
        IntegrationStatus.NO_DONE_TASKS.value,
        IntegrationStatus.SEMANTIC_REVIEW_PENDING.value,
        IntegrationStatus.REMOTE_CI_PENDING.value,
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


def _scope_completion_events(
    report: CycleReport,
    parent_issue_number: int | None = None,
) -> list[CompletionEvent]:
    """親Issue配下のサブタスク情報がある場合は該当Issueの完了イベントのみ残す。"""
    if report.discovered_children is None:
        return list(report.completion_events)
    allowed_issues = {issue.number for issue in report.discovered_children} | {
        task.issue_number for task in report.selected
    }
    if (
        isinstance(parent_issue_number, int)
        and not isinstance(parent_issue_number, bool)
        and parent_issue_number > 0
    ):
        allowed_issues.add(parent_issue_number)
    scoped: list[CompletionEvent] = []
    for event in report.completion_events:
        issue_num = getattr(event, "issue_number", None)
        if (
            isinstance(issue_num, int)
            and not isinstance(issue_num, bool)
            and issue_num not in allowed_issues
        ):
            continue
        scoped.append(event)
    return scoped


def _bullet_section_lines(header: str, items: Sequence[str]) -> list[str]:
    if not items:
        return []
    return [f"### {header}", *(f"- {item}" for item in items), ""]


def _resolve_in_progress_tasks(
    report: CycleReport, in_progress_tasks: Sequence[InProgressTaskSummary] | None
) -> list[InProgressTaskSummary]:
    if in_progress_tasks is not None:
        return list(in_progress_tasks)
    return _collect_in_progress_tasks(report)


def _render_completion_sections(
    report: CycleReport, parent_issue_number: int | None
) -> list[str]:
    partitioned = partition_completion_events(
        _scope_completion_events(report, parent_issue_number)
    )
    return [
        *render_completions_markdown(partitioned.completions),
        *render_diagnostic_events_markdown(partitioned.diagnostics),
    ]


def _has_cycle_events(
    eff_report: CycleReport, deviation_events: list[DeviationEvent]
) -> bool:
    partitioned = partition_completion_events(eff_report.completion_events)
    return bool(
        eff_report.selected
        or deviation_events
        or partitioned.completions
        or eff_report.promotion_events
    )


def _format_event_log_comment(
    report: CycleReport,
    deviation_events: list[DeviationEvent],
    child_review_gate: str = "required",
    integrator_report: Any | None = None,
    parent_issue_number: int | None = None,
    in_progress_tasks: Sequence[InProgressTaskSummary] | None = None,
) -> str:
    lines = ["## 🤖 Orchestune Dispatch Cycle Report\n"]
    if child_review_gate == "off":
        lines.append(
            "> [!WARNING]\n"
            "> **Child Review Gate is OFF**: 子タスクのレビュー合格証跡の検証は行われません。\n"
        )
    lines.append(f"Quota slots available: **{report.quota_slots_available}**\n")
    lines.extend(
        render_in_progress_markdown(
            _resolve_in_progress_tasks(report, in_progress_tasks)
        )
    )
    lines.extend(
        _bullet_section_lines(
            "🚀 選定タスク（Selected）",
            [f"Issue #{t.issue_number}（`{t.subtask_id}`）" for t in report.selected],
        )
    )
    lines.extend(render_deviations_markdown(deviation_events))
    lines.extend(_render_completion_sections(report, parent_issue_number))
    lines.extend(render_promotions_markdown(report.promotion_events))
    lines.extend(
        _render_integration_status_markdown(
            integrator_report, parent_issue_number=parent_issue_number
        )
    )
    # #787: 未選定タスクの有無は`_post_event_log_comment`の投稿要否には算入しない。
    lines.extend(
        render_skipped_markdown(merge_skips(report.skips, report.scheduling_decisions))
    )
    lines.extend(render_forge_warnings_markdown(report.forge_warnings))
    return "\n".join(lines)


def _merge_cycle_reports_for_comment(
    report: CycleReport,
    pre_integration_report: CycleReport | None,
    parent_issue_number: int | None = None,
) -> CycleReport:
    if pre_integration_report is None:
        return replace(
            report,
            completion_events=_scope_completion_events(report, parent_issue_number),
        )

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
        completion_events=_scope_completion_events(
            replace(report, completion_events=combined_completions),
            parent_issue_number,
        ),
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


def _latest_cycle_report_body(forge: Forge, parent_issue_number: int) -> str | None:
    try:
        comments = forge.list_comments(parent_issue_number)
    except Exception:  # noqa: BLE001 - best-effort deduplication
        return None
    if not isinstance(comments, list):
        return None
    for comment in reversed(comments):
        if not isinstance(comment, dict):
            continue
        body = comment.get("body")
        if isinstance(body, str) and "## 🤖 Orchestune Dispatch Cycle Report" in body:
            return body
    return None


def _has_duplicate_integration_status_comment(
    forge: Forge, parent_issue_number: int, integration_block: str
) -> bool:
    if not integration_block:
        return False
    latest_body = _latest_cycle_report_body(forge, parent_issue_number)
    return latest_body is not None and integration_block in latest_body


def _empty_cycle_skip_reason(
    latest_body: str | None, integration_lines: list[str]
) -> str | None:
    if latest_body is not None and "### 🔄 進行中タスク（In-Progress）" in latest_body:
        return None
    if not integration_lines:
        return "no events in this cycle"
    integration_block = "\n".join(integration_lines).strip()
    if (
        latest_body is not None
        and integration_block
        and integration_block in latest_body
    ):
        return "duplicate integration status in this cycle"
    return None


def _post_event_log_comment_work(
    config: DispatcherConfig,
    report: CycleReport,
    pre_integration_report: CycleReport | None,
    integrator_report: Any | None,
    *,
    prev_cycle_idle: bool = False,
) -> dict:
    eff_report = _merge_cycle_reports_for_comment(
        report, pre_integration_report, config.parent_issue_number
    )
    deviation_events = _noteworthy_deviation_events(eff_report)
    has_cycle_events = _has_cycle_events(eff_report, deviation_events)
    in_progress_tasks = _collect_in_progress_tasks(
        eff_report, run_state_path=config.run_state_path
    )
    integration_lines = _render_integration_status_markdown(
        integrator_report, parent_issue_number=config.parent_issue_number
    )
    if (
        prev_cycle_idle
        and not has_cycle_events
        and not in_progress_tasks
        and not integration_lines
    ):
        return {"posted": False, "reason": "no events in this cycle"}
    latest_body = _latest_cycle_report_body(
        config.resolved_forge, config.parent_issue_number
    )
    if not has_cycle_events and not in_progress_tasks:
        skip_reason = _empty_cycle_skip_reason(latest_body, integration_lines)
        if skip_reason is not None:
            return {"posted": False, "reason": skip_reason}

    body = _format_event_log_comment(
        eff_report,
        deviation_events,
        child_review_gate=config.child_review_gate,
        integrator_report=integrator_report,
        parent_issue_number=config.parent_issue_number,
        in_progress_tasks=in_progress_tasks,
    )
    if latest_body is not None and latest_body.strip() == body.strip():
        return {"posted": False, "reason": "duplicate cycle report"}
    config.resolved_forge.add_comment(config.parent_issue_number, body)
    return {"posted": True, "issue_number": config.parent_issue_number}


def _post_event_log_comment(
    config: DispatcherConfig,
    report: CycleReport,
    auth_error: ForgeAuthError | None = None,
    pre_integration_report: CycleReport | None = None,
    integrator_report: Any | None = None,
    *,
    prev_cycle_idle: bool = False,
) -> PhaseResult:
    """#396: ディスパッチサイクルの意思決定ログを親Issueへコメント投稿する。"""
    return _run_best_effort_phase(
        phase_name="post_event_log_comment",
        report_label="Event Log Comment Report",
        work=lambda: _post_event_log_comment_work(
            config,
            report,
            pre_integration_report,
            integrator_report,
            prev_cycle_idle=prev_cycle_idle,
        ),
        auth_error=auth_error,
        auth_error_message="authentication failed while posting event log comment",
        failure_message="failed to post event log comment to parent issue",
    )


def _parent_completion_guard_kwargs(config: DispatcherConfig) -> dict[str, Any]:
    merge_state_path = final_pr_merge_state_path(
        config.run_state_path.parent, config.parent_issue_number
    )
    max_active = config.max_active_epics
    if (
        not isinstance(max_active, int)
        or isinstance(max_active, bool)
        or max_active < 1
    ):
        return {"merge_record_path": merge_state_path}
    try:
        has_merge_record = merge_state_path.exists()
    except OSError:
        return {"merge_record_path": merge_state_path}
    if max_active >= 2 or has_merge_record:
        return {"merge_record_path": merge_state_path}
    return {}


def _process_parent_completion(
    config: DispatcherConfig, auth_error: ForgeAuthError | None = None
) -> PhaseResult:
    """#170: 親Issue配下の全子Issue完了検知→最終PR用意、および最終PRの
    マージ検知→親Issueクローズを行う。ベストエフォート処理: 失敗しても警告を
    出すだけでmain()は続行する。
    """

    def work() -> dict:
        kwargs: dict[str, Any] = {
            "forge": config.forge,
            "final_acceptance_review": config.final_acceptance_review,
            "final_acceptance_reviewer": _final_acceptance_reviewer(config),
            **_parent_completion_guard_kwargs(config),
        }
        return process_parent_completion(
            config.parent_issue_number,
            config.apply,
            **kwargs,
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
