"""Pure deterministic recovery plan builder, digest, and renderer (#2442)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

from orchestune.recovery.plan_contracts import (
    RECOVERY_PLAN_SCHEMA_VERSION,
    RecoveryPlanDocument,
    RecoveryPlanInput,
    RecoveryPlanOutcome,
    RecoveryPlanStep,
)


def compute_recovery_plan_digest(
    obs: RecoveryPlanInput,
    target: Mapping[str, Any],
    cause: str,
    steps: Sequence[RecoveryPlanStep],
) -> str:
    """Compute a canonical SHA-256 digest excluding display timestamps and prose."""
    canonical = {
        "schema_version": RECOVERY_PLAN_SCHEMA_VERSION,
        "repository_id": obs.repository_id,
        "target": {
            "requested_issue_number": target.get("requested_issue_number"),
            "issue_number": target.get("issue_number"),
            "parent_issue_number": target.get("parent_issue_number"),
            "candidate_children": sorted(target.get("candidate_children") or ()),
            "claim_id": target.get("claim_id"),
            "claim_generation": target.get("claim_generation"),
            "completion_id": target.get("completion_id"),
            "external_id": target.get("external_id"),
            "pr_number": target.get("pr_number"),
        },
        "cause": cause,
        "facts": _canonical_facts(obs),
        "steps": [
            {
                "action": step.action,
                "mode": step.mode,
                "preconditions": list(step.preconditions),
            }
            for step in steps
        ],
    }
    encoded = json.dumps(
        canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _canonical_facts(obs: RecoveryPlanInput) -> dict[str, Any]:
    return {
        "issue_state": obs.issue_state,
        "issue_labels": sorted(obs.issue_labels),
        "marker_categories": sorted(obs.marker_categories),
        "owner_kind": obs.owner_kind,
        "worker_alive": obs.worker_alive,
        "external_stop_confirmed": obs.external_stop_confirmed,
        "worktree_exists": obs.worktree_exists,
        "repo_matches": obs.repo_matches,
        "marker_present": obs.marker_present,
        "marker_matches_generation": obs.marker_matches_generation,
        "completion_stage": obs.completion_stage,
        "handoff_completed": obs.handoff_completed,
        "pr_head_sha": obs.pr_head_sha,
        "pr_base_sha": obs.pr_base_sha,
        "recorded_review_sha": obs.recorded_review_sha,
        "review_state": obs.review_state,
        "ci_state": obs.ci_state,
        "pre_complete_satisfied": obs.pre_complete_satisfied,
        "gate_reason": obs.gate_reason,
        "conflict_branch": obs.conflict_branch,
        "conflict_files": sorted(obs.conflict_files),
        "observation_errors": sorted(obs.observation_errors),
        "contradictions": sorted(obs.contradictions),
        "missing_evidence": sorted(obs.missing_evidence),
    }


def _preserved_artifacts(obs: RecoveryPlanInput) -> tuple[str, ...]:
    items: list[str] = []
    if obs.claim_id:
        items.append(f"claim:{obs.claim_id}")
    if obs.worktree_exists:
        items.append("worktree")
    if obs.uncommitted_changes:
        items.append("uncommitted_changes")
    if obs.completion_id:
        items.append(f"completion:{obs.completion_id}")
    if obs.other_reservations_count > 0:
        items.append(f"other_reservations:{obs.other_reservations_count}")
    if obs.pr_number is not None:
        items.append(f"pr:{obs.pr_number}")
    return tuple(items)


def _target_dict(obs: RecoveryPlanInput) -> dict[str, Any]:
    return {
        "requested_issue_number": obs.requested_issue_number,
        "issue_number": obs.target_issue_number,
        "parent_issue_number": obs.parent_issue_number,
        "candidate_children": list(sorted(obs.candidate_children)),
        "claim_id": obs.claim_id,
        "claim_generation": obs.claim_generation or obs.claim_id,
        "completion_id": obs.completion_id,
        "external_id": obs.external_id,
        "pr_number": obs.pr_number,
    }


def _evidence_dict(obs: RecoveryPlanInput) -> dict[str, Any]:
    return {
        "repository_id": obs.repository_id,
        "issue_state": obs.issue_state,
        "issue_labels": list(sorted(obs.issue_labels)),
        "marker_categories": list(sorted(obs.marker_categories)),
        "owner_kind": obs.owner_kind,
        "worker_alive": obs.worker_alive,
        "external_stop_confirmed": obs.external_stop_confirmed,
        "worktree_exists": obs.worktree_exists,
        "repo_matches": obs.repo_matches,
        "marker_present": obs.marker_present,
        "marker_matches_generation": obs.marker_matches_generation,
        "completion_id": obs.completion_id,
        "completion_stage": obs.completion_stage,
        "handoff_completed": obs.handoff_completed,
        "pr_head_sha": obs.pr_head_sha,
        "pr_base_sha": obs.pr_base_sha,
        "recorded_review_sha": obs.recorded_review_sha,
        "review_state": obs.review_state,
        "ci_state": obs.ci_state,
        "pre_complete_satisfied": obs.pre_complete_satisfied,
        "gate_reason": obs.gate_reason,
        "conflict_branch": obs.conflict_branch,
        "conflict_files": list(sorted(obs.conflict_files)),
        "observation_errors": list(sorted(obs.observation_errors)),
        "contradictions": list(sorted(obs.contradictions)),
        "missing_evidence": list(sorted(obs.missing_evidence)),
    }


def _has_post_handoff_sha_mismatch(obs: RecoveryPlanInput) -> bool:
    if not obs.handoff_completed:
        return False
    if obs.gate_reason == "sha_mismatch" or obs.review_state == "sha_mismatch":
        return True
    return bool(
        obs.recorded_review_sha
        and obs.pr_head_sha
        and obs.recorded_review_sha != obs.pr_head_sha
    )


def _has_pre_handoff_review_gap(obs: RecoveryPlanInput) -> bool:
    if obs.handoff_completed:
        return False
    if obs.review_state in {"missing", "in_progress", "sha_mismatch"}:
        return True
    return any(
        category in obs.marker_categories
        for category in ("child-review-gate", "semantic-review")
    )


def _decide_error_or_ambiguity(
    obs: RecoveryPlanInput,
) -> tuple[str, str, tuple[RecoveryPlanStep, ...]] | None:
    if obs.observation_errors:
        step = RecoveryPlanStep(
            action="inspect_observation_error",
            mode="manual",
            preconditions=("resolve_observation_error",),
            expected_result="API やローカル状態の取得エラー解消後に再計画できる。",
            reason="; ".join(sorted(obs.observation_errors)),
        )
        return "observation_error", "観測エラー解消後の再計画", (step,)
    if obs.contradictions:
        step = RecoveryPlanStep(
            action="resolve_contradictory_evidence",
            mode="manual",
            preconditions=("verify_generation_and_evidence",),
            expected_result="世代・マーカー・完了証跡の矛盾を解消した状態で再計画できる。",
            reason="; ".join(sorted(obs.contradictions)),
        )
        return "contradictory_evidence", "根拠の矛盾確認後に再計画", (step,)
    if obs.missing_evidence:
        step = RecoveryPlanStep(
            action="collect_missing_evidence",
            mode="manual",
            preconditions=("gather_required_evidence",),
            expected_result="不足している観測情報を補完して再計画できる。",
            reason="; ".join(sorted(obs.missing_evidence)),
        )
        return "insufficient_evidence", "不足証跡の確認後に再計画", (step,)
    if len(obs.candidate_children) > 1 and obs.target_issue_number is None:
        children = ", ".join(f"#{n}" for n in sorted(obs.candidate_children))
        step = RecoveryPlanStep(
            action="select_child_issue",
            mode="manual",
            preconditions=("explicit_child_issue_selection",),
            expected_result=f"対象の子 Issue ({children}) を指定して計画を再生成する。",
            reason=f"親 #{obs.requested_issue_number} 配下に複数の停止候補 ({children}) があります。",
        )
        return "ambiguous_parent_children", "子 Issue の個別指定", (step,)
    return None


def _decide_execution_or_marker(
    obs: RecoveryPlanInput,
) -> tuple[str, str, tuple[RecoveryPlanStep, ...]] | None:
    if obs.worker_alive:
        step = RecoveryPlanStep(
            action="wait_for_worker_stop",
            mode="waiting",
            preconditions=("worker_stopped", "ownership_verified"),
            expected_result="稼働中 worker の停止と所有関係を再確認できる。",
            reason=f"worker (pid={obs.pid}) が稼働中のため予約を解放しません。",
        )
        return "worker_running", "worker の停止と所有関係の再確認", (step,)
    if obs.external_id and not obs.external_stop_confirmed:
        step = RecoveryPlanStep(
            action="confirm_external_stop",
            mode="waiting",
            preconditions=("external_execution_stopped", "ownership_verified"),
            expected_result="外部実行の停止確認と所有関係の再確認が完了する。",
            reason=f"外部実行 ({obs.external_id}) の停止が未確認のため予約を保持します。",
        )
        return (
            "external_execution_unconfirmed",
            "外部実行の停止確認と所有関係の再確認",
            (step,),
        )
    if (
        obs.claim_id
        and obs.worktree_exists
        and obs.repo_matches
        and not obs.marker_present
    ):
        resume = (
            f"元の completion ID ({obs.completion_id}) で再開確認"
            if obs.completion_id
            else "同一世代 claim の作業再開"
        )
        step = RecoveryPlanStep(
            action="restore_marker",
            mode="executable",
            preconditions=(
                "worker_stopped",
                "worktree_exists",
                "repo_matches",
                "marker_missing",
            ),
            expected_result=f"同一世代 ({obs.claim_generation or obs.claim_id}) の marker を復元し、{resume}できる。",
            reason="ローカル worker 停止確認済み・worktree あり・marker 欠損のため安全に復元できます。",
        )
        return "missing_claim_marker", resume, (step,)
    return None


def _decide_pre_handoff_review(
    obs: RecoveryPlanInput,
) -> tuple[str, str, tuple[RecoveryPlanStep, ...]]:
    head = obs.pr_head_sha or "current HEAD"
    if obs.review_state == "in_progress":
        step = RecoveryPlanStep(
            action="wait_for_child_review",
            mode="waiting",
            preconditions=("review_evidence_present", "pre_complete_satisfied"),
            expected_result=f"現 HEAD ({head}) のレビュー完了と pre-complete 充足後に complete へ進める。",
            reason=f"未 handoff で現 HEAD ({head}) のレビューが進行中です。",
        )
        return (
            "child_review_in_progress",
            "現 HEAD のレビュー完了待機後に complete",
            (step,),
        )
    step = RecoveryPlanStep(
        action="run_child_review",
        mode="manual",
        preconditions=("review_evidence_present", "pre_complete_satisfied"),
        expected_result=f"現 HEAD ({head}) の既存レビュー手順完了と pre-complete 充足後に complete へ進める。",
        reason=f"未 handoff で現 HEAD ({head}) の子レビュー証跡が不足しています。",
    )
    return (
        "child_review_evidence_missing",
        "既存レビュー手順で証跡取得後に complete",
        (step,),
    )


def _decide_final_pr_conflict(
    obs: RecoveryPlanInput,
) -> tuple[str, str, tuple[RecoveryPlanStep, ...]]:
    branch = obs.conflict_branch or (
        f"parent/issue-{obs.parent_issue_number}"
        if obs.parent_issue_number is not None
        else "target branch"
    )
    files = ", ".join(sorted(obs.conflict_files)) or "競合ファイルを確認"
    step = RecoveryPlanStep(
        action="resolve_final_pr_conflict",
        mode="manual",
        preconditions=("manual_conflict_resolved_and_pushed",),
        expected_result=f"{branch} への解消 push と試しマージ成功後、既存の次サイクルへ委ねる。",
        reason=f"final_pr_conflict: 対象ブランチ {branch}、競合ファイル: {files}。",
    )
    return (
        "final_pr_conflict",
        f"{branch} の競合解消 push 後に次サイクルへ委譲",
        (step,),
    )


def _decide_review_or_conflict(
    obs: RecoveryPlanInput,
) -> tuple[str, str, tuple[RecoveryPlanStep, ...]] | None:
    if _has_post_handoff_sha_mismatch(obs):
        old_sha = obs.recorded_review_sha or "unknown"
        new_sha = obs.pr_head_sha or "unknown"
        step = RecoveryPlanStep(
            action="manual_review_after_handoff",
            mode="manual",
            preconditions=("canonical_gate_passed",),
            expected_result="正規のゲート通過を確認するまで統合せず停止する。",
            reason=(
                f"handoff 後の SHA 不一致 (recorded={old_sha}, head={new_sha})。"
                "同じ claim の complete 再実行で証跡を差し替えることはできません。"
            ),
        )
        return (
            "post_handoff_sha_mismatch",
            "人手判断（正規ゲート通過まで統合停止）",
            (step,),
        )
    if _has_pre_handoff_review_gap(obs):
        return _decide_pre_handoff_review(obs)
    if obs.handoff_completed and (
        obs.review_state in {"missing", "in_progress"}
        or any(
            category in obs.marker_categories
            for category in ("child-review-gate", "semantic-review")
        )
    ):
        step = RecoveryPlanStep(
            action="manual_review_after_handoff",
            mode="manual",
            preconditions=("canonical_gate_passed",),
            expected_result="正規のゲート通過を確認するまで統合せず停止する。",
            reason="handoff 後に未解消のレビューゲート停止が残っています。同じ claim の complete 再実行やゲート無効化では解消できません。",
        )
        return (
            "post_handoff_gate_failure",
            "人手判断（正規ゲート通過まで統合停止）",
            (step,),
        )
    if obs.gate_reason == "final_pr_conflict" or obs.conflict_files:
        return _decide_final_pr_conflict(obs)
    return None


def build_recovery_plan(obs: RecoveryPlanInput) -> RecoveryPlanDocument:
    """Build a deterministic RecoveryPlanDocument with canonical digest."""
    decision = (
        _decide_error_or_ambiguity(obs)
        or _decide_execution_or_marker(obs)
        or _decide_review_or_conflict(obs)
    )
    steps: tuple[RecoveryPlanStep, ...]
    if decision is None:
        cause, resume_point, steps = (
            "already_recovered",
            "変更不要（現在の工程を維持）",
            (),
        )
    else:
        cause, resume_point, steps = decision
    target = _target_dict(obs)
    digest = compute_recovery_plan_digest(obs, target, cause, steps)
    return RecoveryPlanDocument(
        schema_version=RECOVERY_PLAN_SCHEMA_VERSION,
        target=target,
        cause=cause,
        evidence=_evidence_dict(obs),
        resume_point=resume_point,
        preserved_artifacts=_preserved_artifacts(obs),
        steps=steps,
        digest=digest,
    )


def format_recovery_plan_human(outcome: RecoveryPlanOutcome) -> str:
    """Render human-readable output from the exact same plan document as JSON."""
    plan = outcome.plan
    next_op = (
        f"{plan.steps[0].action} ({plan.steps[0].mode})"
        if plan.steps
        else "none (no action required)"
    )
    preserved = (
        ", ".join(plan.preserved_artifacts) if plan.preserved_artifacts else "none"
    )
    issue = plan.target.get("issue_number")
    requested = plan.target.get("requested_issue_number")
    target_label = (
        f"#{issue} (parent #{requested})"
        if issue is not None and issue != requested
        else (f"#{issue}" if issue is not None else f"parent #{requested}")
    )
    lines = [
        f"対象: {target_label} | status={outcome.status} | digest={plan.digest}",
        f"原因: {plan.cause}",
        f"根拠: claim={plan.target.get('claim_id') or '-'}, pr={plan.target.get('pr_number') or '-'}, completion={plan.target.get('completion_id') or '-'}",
        f"再開位置: {plan.resume_point}",
        f"維持される成果: {preserved}",
        f"次の操作: {next_op}",
    ]
    if outcome.message:
        lines.append(f"詳細: {outcome.message}")
    for index, step in enumerate(plan.steps, start=1):
        lines.append(
            f"  {index}. [{step.mode}] {step.action}: {step.reason} -> {step.expected_result}"
        )
    return "\n".join(lines)
