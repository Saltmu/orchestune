"""Quint integrator-attempt traces replayed on production integrator logic (#2287).

``specs/quint/integrator_attempt.qnt`` models bounded executions of:
- ``TaskBranchSource.resolve_and_fetch`` (absent canonical branch + merged PR #2253,
  reopen/non-reachable/TOCTOU fail-closed boundaries, ambiguous open PRs),
- ``ExecutionFailure`` / ``evaluate_history`` / ``planned_retry`` (bounded timeout
  retries and unconfirmed rollback / unknown side-effect holds without requeue), and
- ``AutoMergeChildIntegrationStep`` parent-branch CAS rejection & 2-cycle escalation.

All replay checks run purely in memory (zero git subprocess I/O) to keep CI fast.
"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from orchestune.branch_naming import build_task_branch_name
from orchestune.forge import Forge
from orchestune.integrator.execution import ExecutionFailure
from orchestune.integrator.steps import (
    _PARENT_BRANCH_STALE_LABEL,
    AutoMergeChildIntegrationStep,
    _is_parent_branch_cas_rejection,
    clear_parent_branch_stale_marker,
)
from orchestune.integrator.task_branch_source import TaskBranchSource
from orchestune.integrator.timeout_policy import (
    ExecutionFailureCause,
    IntegrationExecutionPolicy,
)
from orchestune.integrator.timeout_retry import (
    BudgetVerdict,
    ExecutionEvent,
    Target,
    evaluate_history,
    planned_retry,
)
from orchestune.labels import StatusLabel
from orchestune.models import IssueRecord, PrRecord, Task
from orchestune.task_branch_resolution import TaskBranchResolver
from tests.quint_replay import (
    BACKEND,
    TRACE_NAME,
    Exploration,
    ModelRun,
    ReplayFormatError,
    Step,
    Trace,
    _run_bounded,
    classify_run,
    decode,
    quint_executable,
)
from tests.verification_contract_test_support import require

ROOT = Path(__file__).resolve().parent.parent
MODEL = ROOT / "specs" / "quint" / "integrator_attempt.qnt"

PARENT_ISSUE = 900
CHILD_ISSUE = 901
SUBTASK_ID = "subtask-alpha"
BASE_BRANCH_NAME = f"parent/issue-{PARENT_ISSUE}"
BASE_BRANCH = f"origin/{BASE_BRANCH_NAME}"
CANONICAL_BRANCH = build_task_branch_name(CHILD_ISSUE, SUBTASK_ID)
VALID_SHA = "a" * 40
FALLBACK_SHA = "b" * 40
MERGED_OID = "c" * 40
MERGED_AT = "2026-12-01T10:00:00Z"
REOPENED_AFTER = "2026-12-01T11:00:00Z"

INVARIANTS: tuple[str, ...] = (
    "noMergeOnAmbiguousOrUncertain",
    "alreadyMergedAbsentNeverRequeues",
    "absentMergedFailClosed",
    "unconfirmedRollbackNeverRequeues",
    "boundedTerminationOrHumanReview",
)

WITNESSES: tuple[str, ...] = (
    "reachedAlreadyMergedAbsentNoRequeue",
    "reachedAbsentMergedFailClosedOnReopenOrToctou",
    "reachedAmbiguousOpenPrRejected",
    "reachedConsecutiveCasEscalatesToHuman",
    "reachedUnconfirmedRollbackHold",
)

REQUIRED_VARS: frozenset[str] = frozenset(
    {
        "phase",
        "canonicalState",
        "prEvidence",
        "reopened",
        "reachable",
        "canonicalReappeared",
        "alreadyMerged",
        "resolvedOk",
        "parentCasRejected",
        "staleMarkerSet",
        "retryCount",
        "stopConfirmed",
        "rollbackConfirmed",
        "sideEffectState",
        "childStatus",
        "parentBlockedHuman",
        "resultStatus",
        "mergedApplied",
        "mbt::actionTaken",
        "mbt::nondetPicks",
    }
)

KNOWN_ACTIONS: frozenset[str] = frozenset(
    {
        "init",
        "resolve_branch",
        "run_merge_and_ci",
        "push_parent_cas",
        "stutter_terminal",
    }
)


def command_line(
    bounds: Exploration,
    *,
    out_dir: Path | None,
    model: str,
    executable: str,
    witnesses: Iterable[str] = (),
) -> list[str]:
    command = [
        executable,
        "run",
        model,
        f"--backend={BACKEND}",
        f"--seed={bounds.seed}",
        f"--max-samples={bounds.max_samples}",
        f"--max-steps={bounds.max_steps}",
        "--verbosity=1",
    ]
    if out_dir is not None:
        command += [
            "--mbt",
            f"--out-itf={(out_dir / TRACE_NAME).as_posix()}",
            f"--n-traces={bounds.n_traces}",
        ]
    command += ["--invariants", *INVARIANTS]
    if witness_tuple := tuple(witnesses):
        command += ["--witnesses", *witness_tuple]
    return command


def run_integrator_attempt_model(
    bounds: Exploration,
    *,
    out_dir: Path | None = None,
    model: Path = MODEL,
    witnesses: Iterable[str] = (),
) -> ModelRun:
    command = command_line(
        bounds,
        out_dir=out_dir,
        model=str(model),
        executable=str(quint_executable()),
        witnesses=witnesses,
    )
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    done = _run_bounded(command, timeout=bounds.timeout)
    seconds = time.monotonic() - started
    outcome, violated = classify_run(done.returncode, done.stdout)
    traces = tuple(sorted(out_dir.glob("trace_*.itf.json"))) if out_dir else ()
    return ModelRun(
        outcome,
        done.returncode,
        violated,
        tuple(command),
        seconds,
        done.stdout,
        done.stderr,
        traces,
    )


def parse_attempt_trace(document: Mapping[str, Any]) -> Trace:
    if not isinstance(document, Mapping):
        raise ReplayFormatError("ITF document must be a JSON object")
    raw_vars = document.get("vars")
    if not isinstance(raw_vars, list) or not REQUIRED_VARS.issubset(set(raw_vars)):
        raise ReplayFormatError("ITF vars missing required integrator_attempt fields")
    raw_states = document.get("states")
    if not isinstance(raw_states, list) or len(raw_states) < 2:
        raise ReplayFormatError("ITF trace must contain at least 2 states")
    steps: list[Step] = []
    for expected_index, raw in enumerate(raw_states):
        if not isinstance(raw, Mapping):
            raise ReplayFormatError(f"state {expected_index} is not an object")
        action = decode(raw.get("mbt::actionTaken"))
        if not isinstance(action, str) or action not in KNOWN_ACTIONS:
            raise ReplayFormatError(
                f"unknown action {action!r} at step {expected_index}"
            )
        state = {
            k: decode(v)
            for k, v in raw.items()
            if k not in {"#meta", "mbt::actionTaken", "mbt::nondetPicks"}
        }
        steps.append(Step(index=expected_index, action=action, picks={}, state=state))
    return Trace(tuple(steps))


def load_trace_file(path: Path) -> Trace:
    return parse_attempt_trace(json.loads(path.read_text(encoding="utf-8")))


@dataclass
class _InMemoryForge:
    canonical_state: str
    pr_evidence: str
    reopened: bool
    reachable: bool
    canonical_reappeared: bool
    canonical_probes: int = 0
    labels: dict[int, set[str]] = field(
        default_factory=lambda: {
            PARENT_ISSUE: set(),
            CHILD_ISSUE: {StatusLabel.DONE},
        }
    )
    comments: dict[int, list[str]] = field(default_factory=dict)

    def branch_exists(self, branch_name: str) -> bool:
        if branch_name == CANONICAL_BRANCH:
            self.canonical_probes += 1
            if self.canonical_state == "indeterminate":
                raise RuntimeError("branch probe failed")
            if self.canonical_state == "present":
                return True
            return self.canonical_reappeared and self.canonical_probes >= 2
        return False

    def get_issue(self, issue_number: int) -> IssueRecord:
        body = (
            f"## Footprint\n```yaml\nsubtask_id: {SUBTASK_ID}\n"
            f"parent_issue_number: {PARENT_ISSUE}\n```\n"
        )
        return IssueRecord(
            number=issue_number,
            title=f"Issue #{issue_number}",
            body=body,
            state="OPEN",
            created_at="2026-12-01T00:00:00Z",
            labels=tuple(sorted(self.labels.get(issue_number, set()))),
        )

    def list_merged_prs_for_base(self, base_branch: str) -> list[PrRecord]:
        if base_branch != BASE_BRANCH_NAME:
            return []
        if self.pr_evidence == "verified_merged":
            return [
                PrRecord(
                    number=701,
                    title=f"fix: #{CHILD_ISSUE}",
                    body=f"Closes #{CHILD_ISSUE}",
                    state="MERGED",
                    head_ref=CANONICAL_BRANCH,
                    base_ref=BASE_BRANCH_NAME,
                    merged_at=MERGED_AT,
                    merge_commit_oid=MERGED_OID,
                    changed_files=(),
                    is_cross_repository=False,
                )
            ]
        if self.pr_evidence == "uncertain_merged":
            return [
                PrRecord(
                    number=702,
                    title=f"fix: #{CHILD_ISSUE}",
                    body=f"Closes #{CHILD_ISSUE}",
                    state="MERGED",
                    head_ref=CANONICAL_BRANCH,
                    base_ref=BASE_BRANCH_NAME,
                    merged_at=MERGED_AT,
                    merge_commit_oid=MERGED_OID,
                    changed_files=(),
                    is_cross_repository=None,
                )
            ]
        return []

    def get_issue_last_reopened_at(self, issue_number: int) -> str | None:
        del issue_number
        return REOPENED_AFTER if self.reopened else None

    def is_merge_commit_reachable_from(self, commit_oid: str, base_branch: str) -> bool:
        del commit_oid, base_branch
        return self.reachable

    def get_issue_labels(self, issue_number: int) -> tuple[str, ...]:
        return tuple(sorted(self.labels.get(issue_number, set())))

    def add_label(self, issue_number: int, label: str) -> None:
        self.labels.setdefault(issue_number, set()).add(label)

    def remove_label(self, issue_number: int, label: str) -> None:
        self.labels.setdefault(issue_number, set()).discard(label)

    def ensure_labels(self, specs: Iterable[Any]) -> None:
        del specs

    def add_comment(self, issue_number: int, body: str) -> None:
        self.comments.setdefault(issue_number, []).append(body)


def _open_prs_for(pr_evidence: str) -> tuple[PrRecord, ...]:
    if pr_evidence == "unique_open":
        return (
            PrRecord(
                number=601,
                title=f"feat: #{CHILD_ISSUE}",
                body=f"Closes #{CHILD_ISSUE}",
                state="OPEN",
                head_ref=f"claude/issue-{CHILD_ISSUE}-{SUBTASK_ID}",
                closes_issue_numbers=(CHILD_ISSUE,),
                base_ref=BASE_BRANCH_NAME,
                changed_files=(),
                is_cross_repository=False,
            ),
        )
    if pr_evidence == "ambiguous_open":
        return (
            PrRecord(
                number=601,
                title=f"feat: #{CHILD_ISSUE} a",
                body=f"Closes #{CHILD_ISSUE}",
                state="OPEN",
                head_ref=f"claude/issue-{CHILD_ISSUE}-{SUBTASK_ID}-a",
                closes_issue_numbers=(CHILD_ISSUE,),
                base_ref=BASE_BRANCH_NAME,
                changed_files=(),
                is_cross_repository=False,
            ),
            PrRecord(
                number=602,
                title=f"feat: #{CHILD_ISSUE} b",
                body=f"Closes #{CHILD_ISSUE}",
                state="OPEN",
                head_ref=f"claude/issue-{CHILD_ISSUE}-{SUBTASK_ID}-b",
                closes_issue_numbers=(CHILD_ISSUE,),
                base_ref=BASE_BRANCH_NAME,
                changed_files=(),
                is_cross_repository=False,
            ),
        )
    return ()


class _InMemoryBranchSource(TaskBranchSource):
    """TaskBranchSource with in-memory git tip responses (zero subprocess I/O)."""

    def __init__(
        self,
        forge: _InMemoryForge,
        resolver: TaskBranchResolver,
        *,
        present_tips: Mapping[str, str],
    ) -> None:
        super().__init__(Path("."), cast(Forge, forge), resolver)
        self._present_tips = dict(present_tips)

    def fetch_branch_tip(self, branch_name: str) -> tuple[str | None, str]:
        sha = self._present_tips.get(branch_name)
        if sha is not None:
            return sha, ""
        return None, f"Failed to fetch branch: {branch_name}"


def _build_branch_source(
    state: Mapping[str, Any], forge: _InMemoryForge
) -> TaskBranchSource:
    tips: dict[str, str] = {}
    if state["canonicalState"] == "present":
        tips[CANONICAL_BRANCH] = VALID_SHA
    elif state["prEvidence"] == "unique_open":
        tips[f"claude/issue-{CHILD_ISSUE}-{SUBTASK_ID}"] = FALLBACK_SHA
    resolver = TaskBranchResolver(_open_prs_for(str(state["prEvidence"])))
    return _InMemoryBranchSource(forge, resolver, present_tips=tips)


def _replay_resolve_branch(
    state: Mapping[str, Any],
    forge: _InMemoryForge,
    task: Task,
) -> tuple[bool, bool, str]:
    source = _build_branch_source(state, forge)
    resolution, already_merged, source_sha, _err = source.resolve_and_fetch(
        task, BASE_BRANCH
    )
    resolved_ok = resolution is not None and source_sha is not None
    if resolved_ok and already_merged:
        child_status = "closed"
    elif not resolved_ok:
        child_status = "queued"
    else:
        child_status = "done"
    require(
        "quint-integrator-attempt",
        resolved_ok == bool(state["resolvedOk"]),
        "resolve_and_fetch resolvedOk mismatch: "
        f"prod={resolved_ok} model={state['resolvedOk']}",
    )
    require(
        "quint-integrator-attempt",
        already_merged == bool(state["alreadyMerged"]),
        "resolve_and_fetch alreadyMerged mismatch: "
        f"prod={already_merged} model={state['alreadyMerged']}",
    )
    require(
        "quint-integrator-attempt",
        child_status == str(state["childStatus"]),
        f"childStatus mismatch after resolve_branch: prod={child_status} model={state['childStatus']}",
    )
    return resolved_ok, already_merged, child_status


def _replay_timeout_step(
    prev: Mapping[str, Any],
    cur: Mapping[str, Any],
    policy: IntegrationExecutionPolicy,
    events: list[ExecutionEvent],
    step_idx: int,
) -> None:
    if cur["phase"] == "merged":
        return
    result = str(cur["resultStatus"])
    timed_out = int(cur["retryCount"]) > int(prev["retryCount"])
    unconfirmed = result in {"execution_cleanup_failed", "execution_indeterminate"}
    if not timed_out and not unconfirmed:
        return
    failure = ExecutionFailure(
        cause=ExecutionFailureCause.CI_TIMEOUT,
        stage="ci",
        parent_issue_number=PARENT_ISSUE,
        issue_number=CHILD_ISSUE,
        stop_confirmed=bool(cur["stopConfirmed"]),
        rollback_confirmed=bool(cur["rollbackConfirmed"]),
        side_effect_state=str(cur["sideEffectState"]),
    )
    attempt_id = f"att-{step_idx}"
    events.append(
        ExecutionEvent(
            parent_issue_number=PARENT_ISSUE,
            generation=1,
            attempt_id=attempt_id,
            event="reserved",
            executed_at="2026-12-01T12:00:00Z",
            targets=(Target(CHILD_ISSUE, SUBTASK_ID, VALID_SHA),),
        )
    )
    events.append(
        ExecutionEvent(
            parent_issue_number=PARENT_ISSUE,
            generation=1,
            attempt_id=attempt_id,
            event="finished",
            executed_at="2026-12-01T12:00:05Z",
            targets=(Target(CHILD_ISSUE, SUBTASK_ID, VALID_SHA),),
            outcome=ExecutionFailureCause.CI_TIMEOUT.value,
            stage="ci",
            stop_confirmed=bool(cur["stopConfirmed"]),
            rollback_confirmed=bool(cur["rollbackConfirmed"]),
            side_effect_state=str(cur["sideEffectState"]),
        )
    )
    verdict = evaluate_history(
        events, PARENT_ISSUE, policy, now=1_900_000_000.0
    ).verdict
    if result in {"execution_cleanup_failed", "execution_indeterminate"}:
        require(
            "quint-integrator-attempt",
            not failure.confirmed_safe,
            "unconfirmed rollback/write must not be safe",
        )
        require(
            "quint-integrator-attempt",
            verdict is BudgetVerdict.HOLD,
            f"expected BudgetVerdict.HOLD for unconfirmed failure, got {verdict}",
        )
        require(
            "quint-integrator-attempt",
            cur["childStatus"] != "queued",
            "unconfirmed failure must not requeue worker",
        )
        return
    require(
        "quint-integrator-attempt",
        failure.confirmed_safe,
        "safe timeout must have confirmed_safe=True",
    )
    allowed, _next_at = planned_retry(
        policy, int(prev["retryCount"]), now=1_900_000_000.0
    )
    expected_allowed = result == "execution_timed_out"
    require(
        "quint-integrator-attempt",
        allowed == expected_allowed,
        f"planned_retry mismatch: prod={allowed} model={expected_allowed}",
    )
    if result == "execution_retry_exhausted":
        require(
            "quint-integrator-attempt",
            verdict is BudgetVerdict.EXHAUSTED,
            f"expected BudgetVerdict.EXHAUSTED on retry exhaustion, got {verdict}",
        )


def _replay_parent_cas_step(
    cur: Mapping[str, Any],
    forge: _InMemoryForge,
    task: Task,
) -> None:
    ctx = SimpleNamespace(
        config=SimpleNamespace(parent_issue_number=PARENT_ISSUE),
        forge=forge,
        active_done_tasks=[task],
        merged_tasks=[SUBTASK_ID],
        integration_pr_number=800,
        base_branch=BASE_BRANCH,
    )
    step = AutoMergeChildIntegrationStep()
    if cur["resultStatus"] == "success":
        clear_parent_branch_stale_marker(cast(Any, ctx))
        require(
            "quint-integrator-attempt",
            _PARENT_BRANCH_STALE_LABEL not in forge.get_issue_labels(PARENT_ISSUE),
            "stale marker must be cleared on push success",
        )
        return
    if bool(cur["parentCasRejected"]):
        err = subprocess.CalledProcessError(
            1,
            ["git", "push"],
            stderr="! [rejected] HEAD -> parent/issue-900 (fetch first)",
        )
        require(
            "quint-integrator-attempt",
            _is_parent_branch_cas_rejection(err),
            "CAS stderr must classify as CAS rejection",
        )
        step._handle_parent_branch_staleness(cast(Any, ctx), err)
        child_labels = forge.get_issue_labels(CHILD_ISSUE)
        escalated = StatusLabel.BLOCKED_HUMAN_REVIEW in child_labels
        require(
            "quint-integrator-attempt",
            escalated == bool(cur["parentBlockedHuman"]),
            f"CAS human escalation mismatch: prod={escalated} model={cur['parentBlockedHuman']}",
        )
        marker_present = _PARENT_BRANCH_STALE_LABEL in forge.get_issue_labels(
            PARENT_ISSUE
        )
        require(
            "quint-integrator-attempt",
            marker_present == bool(cur["staleMarkerSet"]),
            f"CAS stale marker mismatch: prod={marker_present} model={cur['staleMarkerSet']}",
        )
        return
    non_cas = subprocess.CalledProcessError(
        1, ["git", "push"], stderr="fatal: network error"
    )
    require(
        "quint-integrator-attempt",
        not _is_parent_branch_cas_rejection(non_cas),
        "non-CAS error must not classify as CAS rejection",
    )
    clear_parent_branch_stale_marker(cast(Any, ctx))


def replay_integrator_attempt_trace(trace: Trace) -> None:
    """Replay one ITF trace on production integrator components in memory."""
    init = trace.steps[0].state
    forge = _InMemoryForge(
        canonical_state=str(init["canonicalState"]),
        pr_evidence=str(init["prEvidence"]),
        reopened=bool(init["reopened"]),
        reachable=bool(init["reachable"]),
        canonical_reappeared=bool(init["canonicalReappeared"]),
    )
    task = Task(
        issue_number=CHILD_ISSUE,
        subtask_id=SUBTASK_ID,
        footprint=(),
        symbols=(),
        risk=False,
        priority="medium",
        progress_partial=False,
        created_at="2026-12-01T00:00:00Z",
        status_labels=(StatusLabel.DONE,),
    )
    policy = IntegrationExecutionPolicy(max_integration_timeout_retries=2)
    events: list[ExecutionEvent] = []

    for prev, cur in zip(trace.steps[:-1], trace.steps[1:], strict=True):
        if cur.action == "resolve_branch":
            _replay_resolve_branch(cur.state, forge, task)
        elif cur.action == "run_merge_and_ci":
            _replay_timeout_step(prev.state, cur.state, policy, events, cur.index)
        elif cur.action == "push_parent_cas":
            _replay_parent_cas_step(cur.state, forge, task)
        elif cur.action == "stutter_terminal":
            require(
                "quint-integrator-attempt",
                cur.state["phase"] == prev.state["phase"],
                "stutter_terminal must preserve terminal phase",
            )
        else:
            raise ReplayFormatError(f"unsupported transition action {cur.action!r}")
