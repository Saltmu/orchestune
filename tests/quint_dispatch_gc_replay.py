"""Quint dispatch/gc traces replayed on production GC, cache, and lock logic (#2288).

``specs/quint/dispatch_gc.qnt`` models bounded executions of:
- ``_fetch_outcome_for_active`` + ``CycleCache`` epoch invalidation (#2269),
- ``scan_external_locks`` + ``_apply_external_lock_sync`` with same-cycle
  ``completed_issue_numbers`` (#2254),
- ``_rule_not_needed`` / ``_finalize_completed_worktree`` /
  ``_handle_completed_event_outcome`` reservation, external, and dirty-worktree holds, and
- bounded reclaim limits (``_apply_dirty_worktree_hold`` / ``exceeds_limit``)
  escalating to ``status:blocked-human-review``.

All replay checks run purely in memory (zero git/subprocess/disk I/O) to keep CI fast.
"""

from __future__ import annotations

import contextlib
import json
import time
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

from orchestune.dispatch.cycle.cache import CycleCache
from orchestune.dispatch.external_execution import ExternalExecutionHold
from orchestune.dispatch.gc import completion as gc_completion
from orchestune.dispatch.gc import external_guard as gc_external_guard
from orchestune.dispatch.gc import rule_chain as gc_rule_chain
from orchestune.dispatch.gc.completion import (
    ForgeFailure,
    _finalize_completed_worktree,
    failed_operations,
    failure_descriptions,
)
from orchestune.dispatch.gc.completion_status import (
    _fetch_outcome_for_active,
    _local_pr_completion_status,
)
from orchestune.dispatch.gc.rule_chain import (
    _completion_forge_error_hold,
    _handle_completed_event_outcome,
    _rule_not_needed,
)
from orchestune.dispatch.locks import LockDependencyView, scan_external_locks
from orchestune.dispatch.phase.rebase import (
    _EXTERNAL_LOCK_NOTICE_CACHE,
    _apply_external_lock_sync,
)
from orchestune.dispatch.rules import ActiveWorktreeRuleOutcome, _RuleExecutionContext
from orchestune.forge import Forge
from orchestune.labels import StatusLabel
from orchestune.ledger.active_records import (
    ActiveCompletionJournal,
    ActiveWorktree,
    ActiveWorktreeCore,
    ClaimInfo,
    LaunchInfo,
)
from orchestune.ledger.run_state import RunState
from orchestune.models import PrRecord, Task
from orchestune.outcome_record import (
    RESULT_DONE,
    RESULT_NOT_NEEDED,
    OutcomeLookupState,
    OutcomeRecord,
)
from orchestune.task_metadata import TaskMetadata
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
MODEL = ROOT / "specs" / "quint" / "dispatch_gc.qnt"

ISSUE_NUMBER = 950
SUBTASK_ID = "subtask-gc"
BRANCH_NAME = f"task/issue-{ISSUE_NUMBER}-{SUBTASK_ID}"
WORKTREE_KEY = f"wt-{ISSUE_NUMBER}"
STARTED_AT = 1_700_000_000.0
CONFLICT_FILE = "orchestune/shared.py"
MAX_RECLAIMS = 2

INVARIANTS: tuple[str, ...] = (
    "noExternalLockOnSameCycleCompleted",
    "noExternalLockOnInProgress",
    "unknownOutcomeNeverCachedOrEscalated",
    "staleAbsentDroppedAfterExit",
    "reclaimBudgetBoundedAndHoldsRespected",
)

WITNESSES: tuple[str, ...] = (
    "reachedPriorMergeSkipsExternalLock",
    "reachedInProgressSkipsExternalLock",
    "reachedPriorMergeUnlocksWithoutRequeue",
    "reachedCacheEpochDropsStaleAbsent",
    "reachedUnknownOutcomeHoldsWithoutCaching",
    "reachedReclaimLimitEscalatesToHuman",
    "reachedExternalHoldPreservesActive",
)

REQUIRED_VARS: frozenset[str] = frozenset(
    {
        "phase",
        "execMode",
        "issueStatus",
        "activePresent",
        "completionReserved",
        "handoffMatches",
        "priorParentMerged",
        "recordedCompletion",
        "outcomeLive",
        "cacheEpoch",
        "cachedOutcome",
        "cachedEpoch",
        "externalHold",
        "dirtyWorktree",
        "reclaimCount",
        "hasFootprintConflict",
        "externalLockLabel",
        "externalLockCommented",
        "unlockedExistingLock",
        "requeuedOnUnlock",
        "lockSynced",
        "lastActionHeld",
        "unknownReadOccurred",
        "mbt::actionTaken",
        "mbt::nondetPicks",
    }
)

KNOWN_ACTIONS: frozenset[str] = frozenset(
    {
        "init",
        "prime_outcome_cache",
        "reconcile_prior_merge",
        "worker_exit_and_cache",
        "gc_step",
        "sync_external_locks",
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


def run_dispatch_gc_model(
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


def parse_gc_trace(document: Mapping[str, Any]) -> Trace:
    if not isinstance(document, Mapping):
        raise ReplayFormatError("ITF document must be a JSON object")
    raw_vars = document.get("vars")
    if not isinstance(raw_vars, list) or not REQUIRED_VARS.issubset(set(raw_vars)):
        raise ReplayFormatError("ITF vars missing required dispatch_gc fields")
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
    return parse_gc_trace(json.loads(path.read_text(encoding="utf-8")))


@dataclass
class _InMemoryGcForge:
    outcome_live: str = "absent"
    labels: set[str] = field(default_factory=lambda: {StatusLabel.IN_PROGRESS})
    comments: list[dict[str, Any]] = field(default_factory=list)
    added_labels: list[str] = field(default_factory=list)
    posted_comments: list[str] = field(default_factory=list)
    lock_sync_mode: bool = False

    def list_comments(self, issue_number: int) -> list[dict[str, Any]]:
        del issue_number
        if self.lock_sync_mode:
            return [{"body": b} for b in self.posted_comments]
        if self.outcome_live == "unknown":
            raise RuntimeError("transient forge outage")
        if self.outcome_live in {"done", "not_needed"}:
            result = RESULT_DONE if self.outcome_live == "done" else RESULT_NOT_NEEDED
            record = OutcomeRecord(
                result=result,
                issue=ISSUE_NUMBER,
                pr=500 if result == RESULT_DONE else None,
                head_sha="a" * 40 if result == RESULT_DONE else None,
            )
            return [
                {
                    "body": record.render(),
                    "createdAt": "2026-12-01T12:00:00Z",
                }
            ]
        return list(self.comments)

    def list_prs(
        self, *, state: str = "open", limit: int | None = None
    ) -> list[PrRecord]:
        del state, limit
        if self.outcome_live == "unknown":
            raise RuntimeError("transient forge outage")
        return []

    def add_label(self, issue_number: int, label: str) -> None:
        del issue_number
        self.labels.add(label)
        self.added_labels.append(label)

    def remove_label(self, issue_number: int, label: str) -> None:
        del issue_number
        self.labels.discard(label)

    def add_comment(self, issue_number: int, body: str) -> None:
        del issue_number
        self.posted_comments.append(body)


@dataclass
class _InMemoryQueries:
    cache: CycleCache
    completed_issues: set[int]

    def record_completion(self, issue_number: int) -> None:
        self.completed_issues.add(issue_number)
        self.cache.on_record_applied("completion", issue_number)

    def notify_execution_exited(self, issue_number: int) -> None:
        self.cache.notify_execution_exited(issue_number)


class _EmptyLockView:
    def task(self, issue_number: int) -> TaskMetadata | None:
        del issue_number
        return None

    def assess_dependencies(self, issue_number: int) -> None:
        del issue_number
        return None

    def canonical_branch(self, issue_number: int) -> str | None:
        del issue_number
        return None

    def branch_resolution(self, issue_number: int) -> None:
        del issue_number
        return None


def _make_active(state: Mapping[str, Any]) -> ActiveWorktree:
    reserved = bool(state["completionReserved"])
    completion = (
        ActiveCompletionJournal(
            completion_id="comp-reserved", completion_stage="reserved"
        )
        if reserved
        else ActiveCompletionJournal()
    )
    return ActiveWorktree(
        core=ActiveWorktreeCore(
            issue_number=ISSUE_NUMBER,
            branch=BRANCH_NAME,
            worktree_path=f"worktrees/{WORKTREE_KEY}",
            declared_footprint=(CONFLICT_FILE,),
        ),
        claim=ClaimInfo(owner_kind="dispatch"),
        launch=LaunchInfo(
            started_at=STARTED_AT,
            external_id="cloud-1" if state["execMode"] == "cloud" else None,
        ),
        completion=completion,
    )


def _make_task(status_labels: tuple[str, ...]) -> Task:
    return Task(
        issue_number=ISSUE_NUMBER,
        subtask_id=SUBTASK_ID,
        footprint=(CONFLICT_FILE,),
        symbols=(),
        risk=False,
        priority="high",
        progress_partial=False,
        created_at="2026-12-01T00:00:00Z",
        status_labels=status_labels,
    )


def _make_gc_context(
    run_state: RunState,
    forge: _InMemoryGcForge,
    cache: CycleCache,
    completed_issues: set[int],
) -> _RuleExecutionContext:
    cfg = SimpleNamespace(
        apply=True,
        resolved_forge=forge,
        max_task_reclaims=MAX_RECLAIMS,
        max_review_timeout_retries=2,
        max_tokens_per_task=None,
        worktree_root=None,
        dispatch_target=None,
        run_state_path=Path("/nonexistent/orchestune-replay-run-state.json"),
        window_seconds=3600,
    )
    return _RuleExecutionContext(
        run_state=run_state,
        queries=cast(Any, _InMemoryQueries(cache, completed_issues)),
        config=cast(Any, cfg),
    )


@contextlib.contextmanager
def _gc_io_sandbox(
    active: ActiveWorktree, *, dirty: bool, external_hold: bool
) -> Iterator[None]:
    """Patch only git/disk/external-runtime I/O boundaries for in-memory GC replay."""
    hold = (
        ExternalExecutionHold(
            ISSUE_NUMBER,
            "completion",
            "running",
            active.claim.claim_id,
            active.launch.launch_attempt_id,
            active.launch.external_id,
        )
        if external_hold
        else None
    )

    def _hold_fn(*_args: Any, **_kwargs: Any) -> ExternalExecutionHold | None:
        return hold

    with contextlib.ExitStack() as stack:
        stack.enter_context(
            patch.object(gc_rule_chain, "save_run_state", return_value=None)
        )
        stack.enter_context(
            patch.object(
                gc_completion, "worktree_has_uncommitted_changes", return_value=dirty
            )
        )
        stack.enter_context(
            patch.object(gc_completion, "remove_worktree", return_value=None)
        )
        stack.enter_context(
            patch.object(
                gc_completion, "_detect_worktree_commits", return_value=(True, "a" * 40)
            )
        )
        stack.enter_context(
            patch.object(gc_completion, "confirm_not_needed_close", return_value=None)
        )
        stack.enter_context(
            patch.object(
                gc_completion,
                "run_git",
                return_value=SimpleNamespace(stdout="a" * 40 + "\n"),
            )
        )
        stack.enter_context(
            patch.object(
                gc_rule_chain, "is_external_execution", return_value=external_hold
            )
        )
        stack.enter_context(
            patch.object(gc_rule_chain, "fresh_external_hold", _hold_fn)
        )
        stack.enter_context(
            patch.object(gc_completion, "fresh_external_hold", _hold_fn)
        )
        stack.enter_context(
            patch.object(gc_external_guard, "fresh_external_hold", _hold_fn)
        )
        yield


def _run_production_gc_step(
    ctx: _RuleExecutionContext,
    active: ActiveWorktree,
    active_task: TaskMetadata,
) -> ActiveWorktreeRuleOutcome | None:
    """Invoke the production GC rule-chain & completion decision path."""
    outcome = _rule_not_needed(ctx, WORKTREE_KEY, active, active_task)
    if outcome is not None:
        return outcome
    failures: list[ForgeFailure] = []
    pr_status = _local_pr_completion_status(
        active, ctx.config, failures, cache=ctx.cache
    )
    if pr_status == "unknown":
        return _completion_forge_error_hold(
            active,
            failed_operations(failures) or "list_prs",
            failure_descriptions(failures),
        )
    event = _finalize_completed_worktree(
        active,
        active_task,
        ctx.config,
        run_state=ctx.run_state,
        gc_cache=ctx.cache,
    )
    return _handle_completed_event_outcome(
        ctx, WORKTREE_KEY, active, active_task, event
    )


def _replay_prime_cache(
    cur: Mapping[str, Any],
    active: ActiveWorktree,
    forge: _InMemoryGcForge,
    cache: CycleCache,
) -> None:
    forge.outcome_live = str(cur["outcomeLive"])
    lookup = _fetch_outcome_for_active(active, cast(Forge, forge), cache=cache)
    cached = cache.get_outcome_lookup(ISSUE_NUMBER, STARTED_AT)
    if cur["outcomeLive"] == "unknown":
        require(
            "quint-dispatch-gc",
            lookup.state is OutcomeLookupState.UNKNOWN,
            f"expected UNKNOWN lookup on forge error, got {lookup.state}",
        )
        require(
            "quint-dispatch-gc",
            cached is None,
            "UNKNOWN outcome lookup must never be cached in CycleCache",
        )
    else:
        require(
            "quint-dispatch-gc",
            lookup.state is OutcomeLookupState.ABSENT,
            f"expected ABSENT lookup, got {lookup.state}",
        )
        require(
            "quint-dispatch-gc",
            cached is not None and cached.state is OutcomeLookupState.ABSENT,
            "ABSENT outcome lookup must be cached at current epoch",
        )


def _replay_worker_exit(
    cur: Mapping[str, Any],
    forge: _InMemoryGcForge,
    cache: CycleCache,
) -> None:
    forge.outcome_live = str(cur["outcomeLive"])
    cache.notify_execution_exited(ISSUE_NUMBER)
    require(
        "quint-dispatch-gc",
        cache.issue_epoch(ISSUE_NUMBER) == int(cur["cacheEpoch"]),
        f"cacheEpoch mismatch after exit: prod={cache.issue_epoch(ISSUE_NUMBER)} model={cur['cacheEpoch']}",
    )
    require(
        "quint-dispatch-gc",
        cache.get_outcome_lookup(ISSUE_NUMBER, STARTED_AT) is None,
        "stale ABSENT outcome cache must be dropped after notify_execution_exited",
    )


def _assert_gc_postconditions(
    cur: Mapping[str, Any],
    run_state: RunState,
    forge: _InMemoryGcForge,
    cache: CycleCache,
    completed_issues: set[int],
) -> None:
    active_present = WORKTREE_KEY in run_state.active_worktrees
    require(
        "quint-dispatch-gc",
        active_present == bool(cur["activePresent"]),
        f"activePresent mismatch: prod={active_present} model={cur['activePresent']}",
    )
    rec = run_state.task_reclaim_counts.get(ISSUE_NUMBER)
    prod_reclaims = rec.count if rec is not None else 0
    require(
        "quint-dispatch-gc",
        prod_reclaims == int(cur["reclaimCount"]),
        f"reclaimCount mismatch: prod={prod_reclaims} model={cur['reclaimCount']}",
    )
    require(
        "quint-dispatch-gc",
        cache.issue_epoch(ISSUE_NUMBER) == int(cur["cacheEpoch"]),
        f"cacheEpoch mismatch: prod={cache.issue_epoch(ISSUE_NUMBER)} model={cur['cacheEpoch']}",
    )
    if cur["outcomeLive"] == "unknown":
        require(
            "quint-dispatch-gc",
            cache.get_outcome_lookup(ISSUE_NUMBER, STARTED_AT) is None,
            "UNKNOWN outcome in gc_step must not be cached",
        )
    if cur["phase"] == "done":
        require(
            "quint-dispatch-gc",
            ISSUE_NUMBER in completed_issues and StatusLabel.DONE in forge.labels,
            "done phase must record completion and apply status:done",
        )
    elif cur["phase"] == "not_needed":
        require(
            "quint-dispatch-gc",
            ISSUE_NUMBER in completed_issues and StatusLabel.NOT_NEEDED in forge.labels,
            "not_needed phase must record completion and apply status:not-needed",
        )
    elif cur["phase"] == "blocked_human":
        require(
            "quint-dispatch-gc",
            StatusLabel.BLOCKED_HUMAN_REVIEW in forge.labels,
            "blocked_human phase must apply status:blocked-human-review",
        )
    elif not bool(cur["recordedCompletion"]) and not bool(cur["priorParentMerged"]):
        require(
            "quint-dispatch-gc",
            ISSUE_NUMBER not in completed_issues,
            "held GC step must not record completion",
        )


def _replay_gc_step(
    cur: Mapping[str, Any],
    active: ActiveWorktree,
    run_state: RunState,
    forge: _InMemoryGcForge,
    cache: CycleCache,
    completed_issues: set[int],
) -> None:
    forge.outcome_live = str(cur["outcomeLive"])
    ctx = _make_gc_context(run_state, forge, cache, completed_issues)
    active_task = _make_task((StatusLabel.IN_PROGRESS,))
    with _gc_io_sandbox(
        active,
        dirty=bool(cur["dirtyWorktree"]),
        external_hold=bool(cur["externalHold"]),
    ):
        _run_production_gc_step(ctx, active, active_task)
    _assert_gc_postconditions(cur, run_state, forge, cache, completed_issues)


def _replay_sync_external_locks(
    prev: Mapping[str, Any],
    cur: Mapping[str, Any],
    forge: _InMemoryGcForge,
    run_state: RunState,
    completed_issues: set[int],
) -> None:
    status_map = {
        "queued": StatusLabel.QUEUED,
        "done": StatusLabel.DONE,
        "not_needed": StatusLabel.NOT_NEEDED,
        "blocked_human": StatusLabel.BLOCKED_HUMAN_REVIEW,
    }
    status_labels = [status_map.get(str(prev["issueStatus"]), StatusLabel.IN_PROGRESS)]
    if bool(prev["externalLockLabel"]):
        status_labels.append(StatusLabel.EXTERNAL_LOCK)
    task = _make_task(tuple(status_labels))
    prs = (
        [
            PrRecord(
                number=888,
                title="External PR",
                body="external change",
                state="OPEN",
                head_ref="ext/feature",
                base_ref="main",
                changed_files=(CONFLICT_FILE,),
            )
        ]
        if bool(cur["hasFootprintConflict"])
        else []
    )
    forge.labels = set(status_labels)
    forge.added_labels.clear()
    comments_before = len(forge.posted_comments)
    lock_result = scan_external_locks(
        [task],
        (),
        prs,
        (),
        cast(LockDependencyView, _EmptyLockView()),
        completed_issue_numbers=completed_issues,
    )
    cfg = SimpleNamespace(apply=True, resolved_forge=forge)
    forge.lock_sync_mode = True
    try:
        _apply_external_lock_sync(
            lock_result,
            cast(Any, cfg),
            run_state,
            completed_issue_numbers=completed_issues,
        )
    finally:
        forge.lock_sync_mode = False
    _assert_lock_sync_postconditions(cur, forge, comments_before)


def _assert_lock_sync_postconditions(
    cur: Mapping[str, Any], forge: _InMemoryGcForge, comments_before: int
) -> None:
    has_lock = StatusLabel.EXTERNAL_LOCK in forge.labels
    require(
        "quint-dispatch-gc",
        has_lock == bool(cur["externalLockLabel"]),
        f"externalLockLabel mismatch: prod={has_lock} model={cur['externalLockLabel']}",
    )
    new_lock_notices = [
        body for body in forge.posted_comments[comments_before:] if "🔒" in body
    ]
    all_lock_notices = [body for body in forge.posted_comments if "🔒" in body]
    if bool(cur["externalLockCommented"]):
        require(
            "quint-dispatch-gc",
            bool(all_lock_notices),
            "externalLockCommented=True requires an external-lock notice comment",
        )
    else:
        require(
            "quint-dispatch-gc",
            not new_lock_notices,
            "completed or non-conflicting task must not post a new external-lock notice",
        )
    requeued = StatusLabel.QUEUED in forge.added_labels
    require(
        "quint-dispatch-gc",
        requeued == bool(cur["requeuedOnUnlock"]),
        f"requeuedOnUnlock mismatch: prod={requeued} model={cur['requeuedOnUnlock']}",
    )


def replay_dispatch_gc_trace(trace: Trace) -> None:
    """Replay one ITF trace on production GC, CycleCache, and external-lock logic."""
    _EXTERNAL_LOCK_NOTICE_CACHE.pop(ISSUE_NUMBER, None)
    init = trace.steps[0].state
    active = _make_active(init)
    run_state = RunState(active_worktrees={WORKTREE_KEY: active})
    forge = _InMemoryGcForge()
    cache = CycleCache()
    completed_issues: set[int] = set()

    for prev, cur in zip(trace.steps[:-1], trace.steps[1:], strict=True):
        if cur.action == "prime_outcome_cache":
            _replay_prime_cache(cur.state, active, forge, cache)
        elif cur.action == "reconcile_prior_merge":
            completed_issues.add(ISSUE_NUMBER)
        elif cur.action == "worker_exit_and_cache":
            _replay_worker_exit(cur.state, forge, cache)
        elif cur.action == "gc_step":
            _replay_gc_step(
                cur.state, active, run_state, forge, cache, completed_issues
            )
        elif cur.action == "sync_external_locks":
            _replay_sync_external_locks(
                prev.state, cur.state, forge, run_state, completed_issues
            )
        elif cur.action == "stutter_terminal":
            require(
                "quint-dispatch-gc",
                cur.state["phase"] == prev.state["phase"],
                "stutter_terminal must preserve phase",
            )
        else:
            raise ReplayFormatError(f"unsupported transition action {cur.action!r}")
