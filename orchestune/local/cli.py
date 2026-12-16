"""CLI entrypoints and argument parsing for local trial (#1734, #1738, #2511)."""

from __future__ import annotations

import argparse
import importlib
import io
import json
import os
import re
import shlex
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from orchestune.infra.cli_guidance import render_guidance
from orchestune.local.contracts import (
    TrialError,
    _encode_plan,
    encode_attempt,
    encode_state,
    state_plan_digest,
)
from orchestune.local.guidance import guidance_from_trial
from orchestune.local.models import (
    DisciplineStatus,
    JobSummary,
    TrialPhase,
    TrialState,
    TrialView,
)
from orchestune.local.service import (
    ResumeRequest,
    StartRequest,
    TrialDependencies,
    inspect_trial,
    list_jobs,
    make_dependencies,
    record_decision,
    resolve_job_id,
    resume_trial,
    start_trial,
)

_ID_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_DIGEST_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_MAX_REQUEST_BYTES = 1024 * 1024


def _validate_hex_id(name: str, val: str) -> str:
    if not _ID_RE.fullmatch(val):
        raise TrialError("invalid_input", f"{name} must be a 32-character hex string")
    return val.lower()


def _validate_hex_digest(name: str, val: str) -> str:
    if not _DIGEST_RE.fullmatch(val):
        raise TrialError("invalid_input", f"{name} must be a 64-character hex string")
    return val.lower()


def _validate_request_text(text: str, *, label: str = "Request text") -> str:
    try:
        encoded = text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise TrialError("invalid_input", f"{label} is not valid UTF-8") from exc
    if len(encoded) > _MAX_REQUEST_BYTES:
        raise TrialError("invalid_input", f"{label} exceeds 1MiB: {len(encoded)} bytes")
    if not text.strip():
        raise TrialError("invalid_input", f"{label} is empty")
    return text


def _read_request_file(path_str: str) -> str:
    path = Path(path_str)
    if not path.exists():
        raise TrialError("invalid_input", f"Request file does not exist: {path_str}")
    if path.is_dir():
        raise TrialError(
            "invalid_input", f"Request file cannot be a directory: {path_str}"
        )
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise TrialError("invalid_input", f"Cannot stat request file: {exc}") from exc
    if size > _MAX_REQUEST_BYTES:
        raise TrialError("invalid_input", f"Request file exceeds 1MiB: {size} bytes")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise TrialError("invalid_input", f"Cannot read request file: {exc}") from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TrialError(
            "invalid_input", f"Request file is not valid UTF-8: {exc}"
        ) from exc
    return _validate_request_text(text, label="Request file")


def _read_request_interactive() -> str:
    try:
        line = input("依頼を入力してください (1行): ")
    except EOFError:
        raise TrialError("invalid_input", "Request input aborted") from None
    return _validate_request_text(line)


def _resolve_request_text(args: argparse.Namespace, is_interactive: bool) -> str:
    if args.request is not None:
        return _validate_request_text(args.request)
    if args.request_file is not None:
        return _read_request_file(args.request_file)
    if not is_interactive:
        raise TrialError(
            "invalid_input",
            "No request provided: use --request TEXT or --request-file FILE",
        )
    return _read_request_interactive()


def _prompt_job_selection(
    valid: list[JobSummary], corrupt: list[JobSummary]
) -> tuple[str, int | None]:
    print("対象のローカル作業を選択してください:")
    for idx, job in enumerate(valid, 1):
        phase_str = job.phase.value if job.phase else "unknown"
        reason_part = f" ({job.reason})" if job.reason else ""
        print(
            f"  {idx}. {job.trial_id[:8]} [{phase_str}{reason_part}] {job.request_summary}"
        )
    for c in corrupt:
        print(f"  [破損] {c.trial_id[:8]}: {c.error_message or c.error_code}")
    while True:
        try:
            choice = input(f"番号を選択してください [1-{len(valid)}]: ").strip()
        except EOFError:
            raise TrialError("invalid_input", "Trial selection aborted") from None
        if choice.isdigit() and 1 <= int(choice) <= len(valid):
            selected = valid[int(choice) - 1]
            return selected.trial_id, selected.revision
        print("有効な番号を入力してください。")


def _resolve_trial_id(
    raw_id: str | None,
    deps: TrialDependencies,
    *,
    include_closed: bool,
    is_interactive: bool,
) -> tuple[str, int | None]:
    if raw_id is not None:
        return _validate_hex_id("trial_id", raw_id), None
    if not is_interactive:
        tid = resolve_job_id(
            None, deps, include_closed=include_closed, allow_auto_select=False
        )
        return tid, None
    jobs = list_jobs(deps)
    corrupt = [j for j in jobs if j.error_code is not None]
    valid = [
        j
        for j in jobs
        if j.error_code is None and (include_closed or j.phase != TrialPhase.CLOSED)
    ]
    if not valid:
        if corrupt:
            err = corrupt[0]
            raise TrialError(
                err.error_code or "state_invalid",
                err.error_message or f"Corrupt state for trial {err.trial_id}",
            )
        raise TrialError("not_found", "No matching local trial found")
    if len(valid) == 1 and not corrupt:
        return valid[0].trial_id, valid[0].revision
    return _prompt_job_selection(valid, corrupt)


def _parse_ci_override(ci_str: str | None) -> tuple[str, ...] | None:
    if ci_str is None:
        return None
    try:
        mod = importlib.import_module("orchestune.config_schema")
        parse_fn = mod.parse_ci_command
        parsed = parse_fn(ci_str)
    except Exception as exc:  # noqa: BLE001 - boundary: wrap parse error
        raise TrialError("invalid_input", f"Invalid CI command: {exc}") from exc
    return tuple(parsed)


def _add_start_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    start_p = sub.add_parser("start", help="Start a new local trial")
    req_group = start_p.add_mutually_exclusive_group()
    req_group.add_argument(
        "--request", default=None, help="Request text (inline, one string)"
    )
    req_group.add_argument(
        "--request-file", default=None, help="Path to request text file"
    )
    start_p.add_argument("--repo", default=None, help="Repository root path")
    start_p.add_argument(
        "--agent", choices=["claude", "codex"], default=None, help="Trial agent"
    )
    start_p.add_argument(
        "--ci-command", default=None, help="Preferred CI command string"
    )
    start_p.add_argument("--json", action="store_true", help="Output JSON format")


def _add_resume_parser(
    sub: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    res_p = sub.add_parser("resume", help="Resume or confirm a local trial")
    res_p.add_argument("id", nargs="?", default=None, help="Trial ID (optional)")
    res_p.add_argument("--repo", default=None, help="Repository root path")
    res_p.add_argument(
        "--approve-plan", default=None, help="64-char plan digest to approve"
    )
    res_p.add_argument(
        "--confirm-stopped", default=None, help="Confirm stopped attempt ID"
    )
    res_p.add_argument(
        "--confirm-worktree", default=None, help="Confirm dirty worktree digest"
    )
    res_p.add_argument(
        "--request-file", default=None, help="Path to new request text file"
    )
    res_p.add_argument("--ci-command", default=None, help="New CI command string")
    res_p.add_argument("--json", action="store_true", help="Output JSON format")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="orchestune local",
        description="Local autonomous execution without GitHub setup",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)
    _add_start_parser(sub)
    status_p = sub.add_parser("status", help="Show status of local trial")
    status_p.add_argument("id", nargs="?", default=None, help="Trial ID (optional)")
    status_p.add_argument("--repo", default=None, help="Repository root path")
    status_p.add_argument("--verbose", action="store_true", help="Show detailed state")
    status_p.add_argument("--json", action="store_true", help="Output JSON format")
    _add_resume_parser(sub)
    ret_p = sub.add_parser("result", help="Inspect result or record adoption decision")
    ret_p.add_argument("id", nargs="?", default=None, help="Trial ID (optional)")
    ret_p.add_argument(
        "--decision", choices=["keep", "adopted"], default=None, help="Decision"
    )
    ret_p.add_argument("--repo", default=None, help="Repository root path")
    ret_p.add_argument("--json", action="store_true", help="Output JSON format")
    return parser


def _exit_code_for_view(view: TrialView) -> int:
    if view.reason == "interrupted":
        return 130
    if view.effective_phase == TrialPhase.READY:
        return 0
    if view.effective_phase == TrialPhase.PLANNED and view.reason in (
        "approval_required",
        None,
    ):
        return 0
    return 1


def _next_action_summary(view: TrialView, repo_arg: str) -> str | None:
    if view.next_actions:
        return view.next_actions[0]
    guidance = guidance_from_trial(view, repo_arg)
    if guidance.actions:
        act = guidance.actions[0]
        if act.argv:
            return shlex.join(act.argv)
        return act.description
    return guidance.explanation


def _render_json(view: TrialView, trial_id: str, *, repo_arg: str = "") -> None:
    phase_str = (
        view.effective_phase.value
        if hasattr(view.effective_phase, "value")
        else str(view.effective_phase)
    )
    st = view.state
    p_dig = state_plan_digest(st) if st is not None and st.plan is not None else None
    plan_obj = _encode_plan(st.plan) if st is not None and st.plan is not None else None
    data: dict[str, Any] = {
        "schema_version": 1,
        "id": trial_id,
        "trial_id": trial_id,
        "phase": phase_str,
        "effective_phase": phase_str,
        "reason": view.reason,
        "next_action": _next_action_summary(view, repo_arg),
        "next_actions": list(view.next_actions),
        "plan_digest": p_dig,
        "revision": st.revision if st is not None else None,
        "plan": plan_obj,
        "state": encode_state(st) if st is not None else None,
        "ready_is_current": view.ready_is_current,
        "worktree_digest": view.worktree_digest,
        "ci_candidates": [list(c) for c in view.ci_candidates],
        "attempts": [encode_attempt(att) for att in view.attempts],
        "diff": view.diff,
        "commits": [{"sha": c.sha, "subject": c.subject} for c in view.commits],
    }
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _summary_next_action(job: JobSummary) -> str:
    if job.error_code:
        return "状態ファイルを確認してください"
    phase = job.phase
    if phase == TrialPhase.PLANNED:
        return f"orchestune local resume {job.trial_id}"
    if phase == TrialPhase.READY:
        return f"orchestune local result {job.trial_id}"
    if phase == TrialPhase.CLOSED:
        return f"orchestune local result {job.trial_id}"
    if phase == TrialPhase.NEEDS_ATTENTION:
        return f"orchestune local status {job.trial_id} --verbose"
    return f"orchestune local resume {job.trial_id}"


def _render_status_list_json(jobs: tuple[JobSummary, ...]) -> None:
    items = [
        {
            "id": j.trial_id,
            "trial_id": j.trial_id,
            "phase": j.phase.value if j.phase is not None else None,
            "reason": j.reason,
            "next_action": _summary_next_action(j),
            "request_summary": j.request_summary,
            "updated_at": j.updated_at,
            "revision": j.revision,
            "error_code": j.error_code,
            "error_message": j.error_message,
        }
        for j in jobs
    ]
    print(
        json.dumps({"schema_version": 1, "items": items}, ensure_ascii=False, indent=2)
    )


def _render_status_list_text(
    jobs: tuple[JobSummary, ...], deps: TrialDependencies, repo_arg: str, verbose: bool
) -> None:
    if not jobs:
        print("ローカル作業はまだありません。")
        print('開始例: orchestune local start --request "変更内容"')
        return
    for job in jobs:
        if job.error_code is not None:
            print(
                f"{job.trial_id[:8]} | phase=error | reason={job.error_code} | "
                f"next={_summary_next_action(job)} | {job.error_message}"
            )
            continue
        if not verbose:
            phase_str = job.phase.value if job.phase is not None else "unknown"
            print(
                f"{job.trial_id[:8]} | phase={phase_str} | reason={job.reason or '-'} | "
                f"next={_summary_next_action(job)} | {job.request_summary}"
            )
            continue
        view = inspect_trial(job.trial_id, deps)
        _render_text(view, is_result=False, repo_arg=repo_arg, verbose=True)
        print("")


def _render_text_plan(
    state: TrialState, view: TrialView, lines: list[str]
) -> str | None:
    lines.append(f"root: {state.repository.primary_root}")
    lines.append(f"base_branch: {state.repository.base_ref}")
    lines.append(f"base_sha: {state.repository.base_sha}")
    lines.append(f"request: {state.request.text}")
    if state.plan is None:
        return None
    plan = state.plan
    lines.append(f"goal: {plan.goal}")
    if plan.acceptance_criteria:
        lines.append("acceptance_criteria:")
        for ac in plan.acceptance_criteria:
            lines.append(f"  - {ac}")
    if plan.write_paths:
        lines.append("write_paths:")
        for wp in plan.write_paths:
            lines.append(f"  - {wp}")
    ci_disp = shlex.join(plan.ci_argv) if plan.ci_argv else "(none)"
    lines.append(f"ci_argv: {ci_disp}")
    lines.append(f"discipline_status: {plan.discipline_status}")
    if plan.discipline_notes or view.ci_candidates:
        lines.append("unconfirmed_items:")
        for note in plan.discipline_notes:
            lines.append(f"  - {note}")
        if plan.ci_argv is None and view.ci_candidates:
            lines.append("  - CIコマンド未確定")
    p_dig = state_plan_digest(state)
    lines.append(f"plan_digest: {p_dig}")
    return p_dig


def _render_text_evidence(state: TrialState, lines: list[str]) -> None:
    lines.append(
        f"budget: cycles={state.budget.cycles_started}/3, reviews={state.budget.reviews_started}/3"
    )
    if state.ci_evidence:
        status_word = "passed" if state.ci_evidence.passed else "failed"
        lines.append(f"ci_evidence: {status_word} (head={state.ci_evidence.head_sha})")
    if state.review_evidence:
        status_word = "passed" if state.review_evidence.passed else "failed"
        lines.append(
            f"review_evidence: 同一製品の別セッションレビュー {status_word} "
            f"(head={state.review_evidence.head_sha})"
        )
    if state.findings:
        lines.append(f"findings ({len(state.findings)}):")
        for f in state.findings:
            lines.append(f"  - [{f.severity}] {f.path}:{f.line}: {f.reason}")
    if state.responses:
        lines.append(f"responses ({len(state.responses)}):")
        for r in state.responses:
            lines.append(f"  - [{r.action}] {r.finding_id}: {r.explanation}")


def _render_text_guidance(view: TrialView, repo_arg: str, lines: list[str]) -> None:
    lines.append(render_guidance(guidance_from_trial(view, repo_arg)))


def _render_text(
    view: TrialView, *, is_result: bool, repo_arg: str, verbose: bool = True
) -> None:
    lines: list[str] = []
    tid = view.state.trial_id if view.state else "(unknown)"
    lines.append(f"trial_id: {tid if verbose else tid[:8]}")
    phase_val = (
        view.effective_phase.value
        if hasattr(view.effective_phase, "value")
        else str(view.effective_phase)
    )
    if view.effective_phase == TrialPhase.READY and view.ready_is_current:
        lines.append("effective_phase: ready (ローカルの採用候補)")
    else:
        lines.append(f"effective_phase: {phase_val}")
    if view.reason:
        lines.append(f"reason: {view.reason}")
    if view.state is None:
        _render_text_guidance(view, repo_arg, lines)
        print("\n".join(lines))
        return

    st = view.state
    if verbose:
        lines.append(f"revision: {st.revision}")
        lines.append(f"checkpoint: {st.checkpoint.value}")
        lines.append(f"head_sha: {st.head_sha}")
        lines.append(f"branch: {st.workspace.branch}")
        lines.append(f"implementation_path: {st.workspace.implementation_path}")
        lines.append(f"review_path: {st.workspace.review_path}")
    _render_text_plan(st, view, lines)
    if st.approved_plan_digest and verbose:
        lines.append(f"approved_plan_digest: {st.approved_plan_digest}")
    _render_text_evidence(st, lines)
    if is_result and view.commits:
        lines.append("commits:")
        for c in view.commits:
            lines.append(f"  - {c.sha[:12]} {c.subject}")
    if is_result and view.diff:
        lines.append("\ndiff:\n" + view.diff)
    if is_result and st.decision:
        lines.append(
            f"decision: {st.decision.value} (recorded_at={st.decision.recorded_at})"
        )
    _render_text_guidance(view, repo_arg, lines)
    print("\n".join(lines))


def _select_agent(
    deps: TrialDependencies, explicit_agent: str | None, is_interactive: bool
) -> str:
    detected = deps.agents.detect()
    if explicit_agent is not None:
        matches = [a for a in detected if a.name == explicit_agent]
        if not matches:
            raise TrialError(
                "agent_unavailable",
                f"Specified agent '{explicit_agent}' is unavailable",
            )
        return explicit_agent
    if not detected:
        raise TrialError(
            "agent_unavailable",
            "No trial agent available. Install claude or codex CLI and authenticate before running.",
        )
    if len(detected) == 1:
        return detected[0].name
    if not is_interactive:
        names = ", ".join(a.name for a in detected)
        example = f'orchestune local start --agent {detected[0].name} --request "..."'
        raise TrialError(
            "invalid_input",
            f"Multiple agents available ({names}); specify --agent (e.g.: {example})",
        )
    print("利用可能なエージェントが複数見つかりました:")
    for idx, a in enumerate(detected, 1):
        print(f"  {idx}. {a.name}")
    while True:
        try:
            choice = input(
                f"エージェントを選択してください [1-{len(detected)}]: "
            ).strip()
        except EOFError:
            raise TrialError("invalid_input", "Agent selection aborted") from None
        if choice.isdigit() and 1 <= int(choice) <= len(detected):
            return detected[int(choice) - 1].name
        print("有効な番号を入力してください。")


def _verify_unchanged_revision(
    deps: TrialDependencies, trial_id: str, expected_revision: int | None
) -> TrialView | None:
    if expected_revision is None:
        return None
    try:
        current = deps.store.load(trial_id)
    except TrialError:
        return None
    if current.trial_id != trial_id or current.revision != expected_revision:
        return inspect_trial(trial_id, deps)
    return None


def _interactive_ci_selection(
    view: TrialView, deps: TrialDependencies
) -> tuple[TrialView, bool]:
    if not (
        view.reason == "ci_missing" and view.ci_candidates and view.state is not None
    ):
        return view, False
    expected_rev = view.state.revision
    print("\nCIコマンドが未設定です。候補:")
    for idx, cand in enumerate(view.ci_candidates, 1):
        print(f"  {idx}. {' '.join(cand)}")
    try:
        sel = input("CI候補番号を選択するか、CIコマンドを入力してください: ").strip()
    except EOFError:
        return view, False
    if not sel:
        return view, False
    if changed := _verify_unchanged_revision(deps, view.state.trial_id, expected_rev):
        return changed, True
    if sel.isdigit() and 1 <= int(sel) <= len(view.ci_candidates):
        ci_override = view.ci_candidates[int(sel) - 1]
    else:
        mod = importlib.import_module("orchestune.config_schema")
        parse_fn = mod.parse_ci_command
        ci_override = tuple(parse_fn(sel))
    res_req = ResumeRequest(trial_id=view.state.trial_id, ci_argv_override=ci_override)
    new_view = resume_trial(res_req, deps)
    return new_view, True


def _interactive_plan_approval(
    view: TrialView, deps: TrialDependencies
) -> tuple[TrialView, bool]:
    if not (
        view.effective_phase == TrialPhase.PLANNED
        and view.reason in ("approval_required", None)
        and view.state is not None
        and view.state.plan is not None
        and view.state.plan.discipline_status == DisciplineStatus.COMPATIBLE
    ):
        return view, False
    expected_rev = view.state.revision
    p_dig = state_plan_digest(view.state)
    try:
        ans = input("\nこの計画で実装しますか？ [y/N]: ").strip().lower()
    except EOFError:
        return view, False
    if ans not in ("y", "yes"):
        return view, False
    if changed := _verify_unchanged_revision(deps, view.state.trial_id, expected_rev):
        print("\n作業状態が更新されたため、最新の内容を再表示します。")
        return changed, True
    res_req = ResumeRequest(trial_id=view.state.trial_id, approve_plan=p_dig)
    new_view = resume_trial(res_req, deps)
    return new_view, True


def _handle_interactive_start(
    view: TrialView, deps: TrialDependencies, repo_arg: str
) -> TrialView:
    view, ci_changed = _interactive_ci_selection(view, deps)
    if ci_changed:
        _render_text(view, is_result=False, repo_arg=repo_arg)
    view, approved = _interactive_plan_approval(view, deps)
    if approved:
        is_ready = view.effective_phase == TrialPhase.READY
        _render_text(view, is_result=is_ready, repo_arg=repo_arg)
    return view


def _cmd_start(args: argparse.Namespace, is_interactive: bool) -> int:
    req_text = _resolve_request_text(args, is_interactive)
    ci_argv = _parse_ci_override(args.ci_command)
    repo = os.path.abspath(args.repo) if args.repo else os.getcwd()
    deps = make_dependencies(repo)
    agent = _select_agent(deps, args.agent, is_interactive)

    start_req = StartRequest(
        repo=repo,
        request_text=req_text,
        agent_name=agent,
        ci_argv_override=ci_argv,
    )
    view = start_trial(start_req, deps)
    if args.json:
        tid = view.state.trial_id if view.state else ""
        _render_json(view, tid, repo_arg=repo)
        return _exit_code_for_view(view)

    _render_text(view, is_result=False, repo_arg=repo)
    if is_interactive and view.effective_phase == TrialPhase.PLANNED:
        view = _handle_interactive_start(view, deps, repo)
    return _exit_code_for_view(view)


def _validate_resume_flags(args: argparse.Namespace) -> None:
    if args.confirm_stopped is not None:
        if any(
            (
                args.approve_plan,
                args.confirm_worktree,
                args.request_file,
                args.ci_command,
            )
        ):
            raise TrialError(
                "invalid_input",
                "--confirm-stopped cannot be combined with other resume flags",
            )
    if (args.request_file is not None or args.ci_command is not None) and (
        args.approve_plan is not None or args.confirm_worktree is not None
    ):
        raise TrialError(
            "invalid_input",
            "Cannot specify --approve-plan or --confirm-worktree with --request-file or --ci-command",
        )


def _build_resume_request(args: argparse.Namespace, trial_id: str) -> ResumeRequest:
    return ResumeRequest(
        trial_id=trial_id,
        approve_plan=_validate_hex_digest("approve-plan", args.approve_plan)
        if args.approve_plan
        else None,
        confirm_stopped=_validate_hex_id("confirm-stopped", args.confirm_stopped)
        if args.confirm_stopped
        else None,
        confirm_worktree=_validate_hex_digest("confirm-worktree", args.confirm_worktree)
        if args.confirm_worktree
        else None,
        request_text=_read_request_file(args.request_file)
        if args.request_file
        else None,
        ci_argv_override=_parse_ci_override(args.ci_command),
    )


def _cmd_resume(args: argparse.Namespace, is_interactive: bool) -> int:
    _validate_resume_flags(args)
    repo = os.path.abspath(args.repo) if args.repo else os.getcwd()
    deps = make_dependencies(repo)
    trial_id, selected_rev = _resolve_trial_id(
        args.id, deps, include_closed=False, is_interactive=is_interactive
    )
    if selected_rev is not None and (
        changed := _verify_unchanged_revision(deps, trial_id, selected_rev)
    ):
        if args.json:
            _render_json(changed, trial_id, repo_arg=repo)
        else:
            print("\n作業状態が更新されたため、最新の内容を表示します。")
            _render_text(
                changed,
                is_result=(changed.effective_phase == TrialPhase.READY),
                repo_arg=repo,
            )
        return _exit_code_for_view(changed)
    res_req = _build_resume_request(args, trial_id)
    view = resume_trial(res_req, deps)
    if args.json:
        _render_json(view, trial_id, repo_arg=repo)
        return _exit_code_for_view(view)

    _render_text(
        view, is_result=(view.effective_phase == TrialPhase.READY), repo_arg=repo
    )
    if is_interactive and view.effective_phase == TrialPhase.PLANNED:
        view = _handle_interactive_start(view, deps, repo)
    return _exit_code_for_view(view)


def _cmd_status(args: argparse.Namespace) -> int:
    repo = os.path.abspath(args.repo) if args.repo else os.getcwd()
    deps = make_dependencies(repo)
    if args.id is None:
        jobs = list_jobs(deps)
        if args.json:
            _render_status_list_json(jobs)
        else:
            _render_status_list_text(jobs, deps, repo, args.verbose)
        return 0

    trial_id = _validate_hex_id("trial_id", args.id)
    view = inspect_trial(trial_id, deps)
    if view.state is None:
        raise TrialError("not_found", f"Trial {trial_id} not found")
    if args.json:
        _render_json(view, trial_id, repo_arg=repo)
    else:
        _render_text(view, is_result=False, repo_arg=repo, verbose=args.verbose)
    return 0


def _cmd_result(args: argparse.Namespace, is_interactive: bool) -> int:
    repo = os.path.abspath(args.repo) if args.repo else os.getcwd()
    deps = make_dependencies(repo)
    trial_id, selected_rev = _resolve_trial_id(
        args.id, deps, include_closed=True, is_interactive=is_interactive
    )
    if selected_rev is not None:
        if changed := _verify_unchanged_revision(deps, trial_id, selected_rev):
            if not args.json:
                print("\n作業状態が更新されたため、最新の内容を表示します。")
                _render_text(changed, is_result=True, repo_arg=repo)
            else:
                _render_json(changed, trial_id, repo_arg=repo)
            return 0

    if args.decision is not None:
        view = record_decision(trial_id, args.decision, deps)
    else:
        view = inspect_trial(trial_id, deps)
        if view.state is None:
            raise TrialError("not_found", f"Trial {trial_id} not found")

    if args.json:
        _render_json(view, trial_id, repo_arg=repo)
    else:
        _render_text(view, is_result=True, repo_arg=repo)
    return 0


def _dispatch_command(args: argparse.Namespace, is_interactive: bool) -> int:
    if args.subcommand == "start":
        return _cmd_start(args, is_interactive)
    if args.subcommand == "resume":
        return _cmd_resume(args, is_interactive)
    if args.subcommand == "status":
        return _cmd_status(args)
    if args.subcommand == "result":
        return _cmd_result(args, is_interactive)
    raise TrialError("invalid_input", f"Unknown subcommand: {args.subcommand}")


def _render_error(code: str, message: str, *, json_mode: bool) -> None:
    if json_mode:
        print(
            json.dumps(
                {
                    "schema_version": 1,
                    "ok": False,
                    "error_code": code,
                    "error_message": message,
                },
                ensure_ascii=False,
            )
        )
    else:
        print(f"Error ({code}): {message}", file=sys.stderr)


def main(argv: Sequence[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="replace")
            except (AttributeError, io.UnsupportedOperation):
                pass
    parser = _build_parser()
    if argv is None:
        argv = sys.argv[1:]
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2

    json_mode = bool(getattr(args, "json", False))
    is_interactive = sys.stdin.isatty() and sys.stdout.isatty() and not json_mode
    try:
        return _dispatch_command(args, is_interactive)
    except KeyboardInterrupt:
        return 130
    except TrialError as exc:
        _render_error(exc.code, exc.message, json_mode=json_mode)
        return 130 if exc.code == "interrupted" else 1
    except Exception as exc:  # noqa: BLE001 - boundary: render unexpected trial failures safely
        _render_error("internal_error", str(exc), json_mode=json_mode)
        return 1
