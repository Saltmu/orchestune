"""Quint dispatch/gc traces replayed on production GC, cache, and lock logic (#2288).

``specs/quint/dispatch_gc.qnt`` models bounded executions of:
- ``_fetch_outcome_for_active`` + ``CycleCache`` epoch invalidation (#2269),
- ``scan_external_locks`` + ``_apply_external_lock_sync`` with same-cycle
  ``completed_issue_numbers`` (#2254),
- ``has_completion_reservation`` / ``completion_handoff_matches_active`` holds, and
- bounded reclaim limits (``exceeds_limit``) escalating to ``status:blocked-human-review``.

All replay checks run purely in memory (zero git/subprocess I/O) to keep CI fast.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from orchestune.bounded_limit import exceeds_limit
from orchestune.dispatch.cycle.cache import CycleCache
from orchestune.dispatch.gc.completion_status import _fetch_outcome_for_active
from orchestune.dispatch.locks import LockDependencyView, scan_external_locks
from orchestune.dispatch.phase.rebase import (
    _EXTERNAL_LOCK_NOTICE_CACHE,
    _apply_external_lock_sync,
)
from orchestune.forge import Forge
from orchestune.labels import StatusLabel
from orchestune.ledger.active_lifecycle import has_completion_reservation
from orchestune.ledger.active_records import (
    ActiveCompletionJournal,
    ActiveWorktree,
    ActiveWorktreeCore,
    ClaimInfo,
    LaunchInfo,
)
from orchestune.ledger.completion_reservations import completion_handoff_matches_active
from orchestune.ledger.run_state import RunState, TaskReclaimRecord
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
    "unknownOutcomeNeverCachedOrEscalated",
    "staleAbsentDroppedAfterExit",
    "reclaimBudgetBoundedAndHoldsRespected",
)

WITNESSES: tuple[str, ...] = (
    "reachedPriorMergeSkipsExternalLock",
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


def _replay_gc_step(
    cur: Mapping[str, Any],
    active: ActiveWorktree,
    run_state: RunState,
    forge: _InMemoryGcForge,
    cache: CycleCache,
    completed_issues: set[int],
) -> None:
    if bool(cur["completionReserved"]) and not bool(cur["handoffMatches"]):
        require(
            "quint-dispatch-gc",
            has_completion_reservation(active)
            and not completion_handoff_matches_active(run_state, active),
            "unmatched completion reservation must hold active entry",
        )
        require(
            "quint-dispatch-gc",
            WORKTREE_KEY in run_state.active_worktrees,
            "active must stay",
        )
        return
    if bool(cur["externalHold"]):
        require(
            "quint-dispatch-gc",
            WORKTREE_KEY in run_state.active_worktrees,
            "externalHold must keep active",
        )
        return
    forge.outcome_live = str(cur["outcomeLive"])
    lookup = _fetch_outcome_for_active(active, cast(Forge, forge), cache=cache)
    if lookup.state is OutcomeLookupState.UNKNOWN:
        require(
            "quint-dispatch-gc",
            cache.get_outcome_lookup(ISSUE_NUMBER, STARTED_AT) is None,
            "UNKNOWN outcome in gc_step must not be cached",
        )
        require(
            "quint-dispatch-gc",
            WORKTREE_KEY in run_state.active_worktrees,
            "UNKNOWN must hold active",
        )
        return
    if cur["phase"] in {"done", "not_needed"}:
        expected_res = RESULT_DONE if cur["phase"] == "done" else RESULT_NOT_NEEDED
        require(
            "quint-dispatch-gc",
            lookup.state is OutcomeLookupState.FOUND
            and lookup.record is not None
            and lookup.record.result == expected_res,
            f"expected FOUND({expected_res}), got {lookup}",
        )
        run_state.active_worktrees.pop(WORKTREE_KEY, None)
        completed_issues.add(ISSUE_NUMBER)
        cache.on_record_applied("completion", ISSUE_NUMBER)
        require(
            "quint-dispatch-gc",
            cache.issue_epoch(ISSUE_NUMBER) == int(cur["cacheEpoch"]),
            "cacheEpoch must advance on completion record",
        )
        return
    prev_rec = run_state.task_reclaim_counts.get(ISSUE_NUMBER)
    next_count = (prev_rec.count if prev_rec else 0) + 1
    run_state.task_reclaim_counts[ISSUE_NUMBER] = TaskReclaimRecord(count=next_count)
    exhausted = exceeds_limit(next_count, MAX_RECLAIMS)
    require(
        "quint-dispatch-gc",
        exhausted == (cur["phase"] == "blocked_human"),
        f"reclaim exhaustion mismatch: prod={exhausted} model={cur['phase']}",
    )
    if exhausted:
        run_state.active_worktrees.pop(WORKTREE_KEY, None)


def _replay_sync_external_locks(
    prev: Mapping[str, Any],
    cur: Mapping[str, Any],
    forge: _InMemoryGcForge,
    run_state: RunState,
    completed_issues: set[int],
) -> None:
    status_labels: list[str] = []
    if prev["issueStatus"] == "queued":
        status_labels.append(StatusLabel.QUEUED)
    elif prev["issueStatus"] == "done":
        status_labels.append(StatusLabel.DONE)
    elif prev["issueStatus"] == "not_needed":
        status_labels.append(StatusLabel.NOT_NEEDED)
    elif prev["issueStatus"] == "blocked_human":
        status_labels.append(StatusLabel.BLOCKED_HUMAN_REVIEW)
    else:
        status_labels.append(StatusLabel.IN_PROGRESS)
    if bool(prev["externalLockLabel"]):
        status_labels.append(StatusLabel.EXTERNAL_LOCK)
    task = Task(
        issue_number=ISSUE_NUMBER,
        subtask_id=SUBTASK_ID,
        footprint=(CONFLICT_FILE,),
        symbols=(),
        risk=False,
        priority="high",
        progress_partial=False,
        created_at="2026-12-01T00:00:00Z",
        status_labels=tuple(status_labels),
    )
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
