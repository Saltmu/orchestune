// Bounded state-machine model of `orchestune/dispatch/loop.py` (#1993 Phase 1).
//
// Models `run_dispatch_loop` / `_run_cycles` / `_after_cycle` with a focus on
// lock acquisition & release, preflight parent validation, rate-limit cooldown
// waits (`usage_limit_cooldowns`), `_TIME_BASED_SKIP_REASONS`, `integrate_only`,
// deadline cutoffs, and interrupt handling.
module dispatch_loop {
  pure val INTERVAL = 60
  pure val MAX_DURATION = 240
  pure val MAX_CYCLES = 4
  pure val MAX_CONSECUTIVE_ERRORS = 3
  pure val START_MONO = 100
  pure val START_WALL = 1000

  pure val EXIT_CODES: str -> int = Map(
    "none" -> -1,
    "parent_completed" -> 0,
    "auth_error" -> 1,
    "consecutive_errors" -> 1,
    "invalid_parent" -> 2,
    "lock_contended" -> 2,
    "human_intervention_required" -> 3,
    "limit_reached" -> 4,
    "interrupted" -> 130
  )

  var phase: str                 // "init" | "preflight" | "running" | "stopped"
  var lockHeld: bool
  var lockContended: bool
  var integrateOnly: bool
  var parentState: str           // "valid" | "empty" | "child" | "missing" | "auth_error" | "transient_error"
  var now: int                   // monotonic clock
  var wallNow: int               // wall clock
  var deadline: int
  var cycles: int
  var consecutiveErrors: int
  var lastWait: int
  var waitedCount: int
  var activeWorktrees: int       // 0..2
  var activeAllHeld: bool
  var cooldownUntil: int         // wall clock timestamp (0 = none)
  var stateReadable: bool
  var interrupted: bool
  var cycleOutcome: str          // "none" | "normal" | "rate_limit" | "auth_error" | "transient_error" | "review_gate_blocked" | "review_gate_transient" | "parent_completed" | "parent_human_stop" | "all_children_blocked"
  var timeBasedSkip: bool
  var pendingIntegration: bool
  var stopReason: str
  var exitCode: int
  var sleptPastDeadline: bool

  pure def parentFromBucket(b: int): str =
    if (b == 0) "empty"
    else if (b == 1) "child"
    else if (b == 2) "missing"
    else if (b == 3) "auth_error"
    else if (b == 4) "transient_error"
    else "valid"

  pure def outcomeFromBucket(b: int): str =
    if (b == 0) "normal"
    else if (b == 1) "rate_limit"
    else if (b == 2) "auth_error"
    else if (b == 3) "transient_error"
    else if (b == 4) "review_gate_blocked"
    else if (b == 5) "review_gate_transient"
    else if (b == 6) "parent_completed"
    else if (b == 7) "parent_human_stop"
    else "all_children_blocked"

  pure def isErrorOutcome(outcome: str): bool =
    outcome == "auth_error" or outcome == "transient_error"

  pure def computeAfterStop(
    outcome: str,
    nextCycles: int,
    nextErrors: int,
    stateOk: bool,
    skipTime: bool,
    pending: bool,
    activeCount: int,
    allHeld: bool
  ): str =
    if (outcome == "auth_error") "auth_error"
    else if (nextErrors >= MAX_CONSECUTIVE_ERRORS) "consecutive_errors"
    else if (outcome == "parent_completed") "parent_completed"
    else if (outcome == "parent_human_stop") "human_intervention_required"
    else if (
      outcome == "review_gate_blocked"
      and stateOk
      and not(skipTime)
      and (activeCount == 0 or allHeld)
    ) "human_intervention_required"
    else if (
      outcome == "all_children_blocked"
      and not(pending)
      and stateOk
      and activeCount == 0
    ) "human_intervention_required"
    else if (nextCycles >= MAX_CYCLES) "limit_reached"
    else "none"

  pure def computeWaitSeconds(
    isIntegrateOnly: bool,
    stateOk: bool,
    activeCount: int,
    pending: bool,
    isErr: bool,
    cdUntil: int,
    wall: int
  ): int = {
    val canExtend =
      not(isIntegrateOnly) and stateOk and activeCount == 0 and not(pending) and not(isErr)
    val remaining = cdUntil - wall
    if (canExtend and remaining > INTERVAL) remaining else INTERVAL
  }

  action init = {
    nondet lockBucket = oneOf(Set(0, 1, 2, 3, 4))
    nondet parentBucket = oneOf(Set(0, 1, 2, 3, 4, 5, 6, 7, 8, 9))
    nondet modeBucket = oneOf(Set(0, 1, 2))
    all {
      phase' = "init",
      lockHeld' = false,
      lockContended' = (lockBucket == 0),
      integrateOnly' = (modeBucket == 0),
      parentState' = parentFromBucket(parentBucket),
      now' = START_MONO,
      wallNow' = START_WALL,
      deadline' = START_MONO + MAX_DURATION,
      cycles' = 0,
      consecutiveErrors' = 0,
      lastWait' = 0,
      waitedCount' = 0,
      activeWorktrees' = 0,
      activeAllHeld' = false,
      cooldownUntil' = 0,
      stateReadable' = true,
      interrupted' = false,
      cycleOutcome' = "none",
      timeBasedSkip' = false,
      pendingIntegration' = false,
      stopReason' = "none",
      exitCode' = -1,
      sleptPastDeadline' = false,
    }
  }

  action acquire_lock = all {
    phase == "init",
    if (lockContended) all {
      phase' = "stopped",
      lockHeld' = false,
      stopReason' = "lock_contended",
      exitCode' = EXIT_CODES.get("lock_contended"),
    } else all {
      phase' = "preflight",
      lockHeld' = true,
      stopReason' = stopReason,
      exitCode' = exitCode,
    },
    lockContended' = lockContended,
    integrateOnly' = integrateOnly,
    parentState' = parentState,
    now' = now,
    wallNow' = wallNow,
    deadline' = deadline,
    cycles' = cycles,
    consecutiveErrors' = consecutiveErrors,
    lastWait' = lastWait,
    waitedCount' = waitedCount,
    activeWorktrees' = activeWorktrees,
    activeAllHeld' = activeAllHeld,
    cooldownUntil' = cooldownUntil,
    stateReadable' = stateReadable,
    interrupted' = interrupted,
    cycleOutcome' = cycleOutcome,
    timeBasedSkip' = timeBasedSkip,
    pendingIntegration' = pendingIntegration,
    sleptPastDeadline' = sleptPastDeadline,
  }

  action validate_parent = all {
    phase == "preflight",
    if (parentState == "auth_error") all {
      phase' = "stopped",
      lockHeld' = false,
      stopReason' = "auth_error",
      exitCode' = EXIT_CODES.get("auth_error"),
    } else if (parentState.in(Set("empty", "child", "missing"))) all {
      phase' = "stopped",
      lockHeld' = false,
      stopReason' = "invalid_parent",
      exitCode' = EXIT_CODES.get("invalid_parent"),
    } else all {
      phase' = "running",
      lockHeld' = true,
      stopReason' = stopReason,
      exitCode' = exitCode,
    },
    lockContended' = lockContended,
    integrateOnly' = integrateOnly,
    parentState' = parentState,
    now' = now,
    wallNow' = wallNow,
    deadline' = deadline,
    cycles' = cycles,
    consecutiveErrors' = consecutiveErrors,
    lastWait' = lastWait,
    waitedCount' = waitedCount,
    activeWorktrees' = activeWorktrees,
    activeAllHeld' = activeAllHeld,
    cooldownUntil' = cooldownUntil,
    stateReadable' = stateReadable,
    interrupted' = interrupted,
    cycleOutcome' = cycleOutcome,
    timeBasedSkip' = timeBasedSkip,
    pendingIntegration' = pendingIntegration,
    sleptPastDeadline' = sleptPastDeadline,
  }

  action run_cycle_step = all {
    phase == "running",
    if (interrupted) all {
      phase' = "stopped",
      lockHeld' = false,
      stopReason' = "interrupted",
      exitCode' = EXIT_CODES.get("interrupted"),
      now' = now,
      wallNow' = wallNow,
      cycles' = cycles,
      consecutiveErrors' = consecutiveErrors,
      lastWait' = 0,
      waitedCount' = waitedCount,
      activeWorktrees' = activeWorktrees,
      activeAllHeld' = activeAllHeld,
      cooldownUntil' = cooldownUntil,
      stateReadable' = stateReadable,
      interrupted' = interrupted,
      cycleOutcome' = cycleOutcome,
      timeBasedSkip' = timeBasedSkip,
      pendingIntegration' = pendingIntegration,
      sleptPastDeadline' = sleptPastDeadline,
    } else if (now >= deadline) all {
      phase' = "stopped",
      lockHeld' = false,
      stopReason' = "limit_reached",
      exitCode' = EXIT_CODES.get("limit_reached"),
      now' = now,
      wallNow' = wallNow,
      cycles' = cycles,
      consecutiveErrors' = consecutiveErrors,
      lastWait' = 0,
      waitedCount' = waitedCount,
      activeWorktrees' = activeWorktrees,
      activeAllHeld' = activeAllHeld,
      cooldownUntil' = cooldownUntil,
      stateReadable' = stateReadable,
      interrupted' = interrupted,
      cycleOutcome' = cycleOutcome,
      timeBasedSkip' = timeBasedSkip,
      pendingIntegration' = pendingIntegration,
      sleptPastDeadline' = sleptPastDeadline,
    } else {
      nondet outcomeBucket = oneOf(Set(0, 1, 2, 3, 4, 5, 6, 7, 8))
      nondet skipTime = oneOf(Set(false, true))
      nondet pending = oneOf(Set(false, true))
      nondet activeCount = oneOf(Set(0, 1, 2))
      nondet allHeld = oneOf(Set(false, true))
      nondet stateOk = oneOf(Set(true, true, false))
      nondet cdOffset = oneOf(Set(0, 90, 150, 300))
      nondet intrCycleBucket = oneOf(Set(0, 1, 2, 3, 4, 5))
      nondet intrWaitBucket = oneOf(Set(0, 1, 2, 3, 4, 5))
      val outcome = outcomeFromBucket(outcomeBucket)
      val nextCycles = cycles + 1
      val isErr = isErrorOutcome(outcome)
      val nextErrors = if (isErr) consecutiveErrors + 1 else 0
      val effCdUntil = if (cdOffset > 0) wallNow + cdOffset else 0
      val intrCycle = (intrCycleBucket == 0)
      val intrWait = (intrWaitBucket == 0)
      val effPending =
        pending and not(outcome.in(Set("review_gate_blocked", "review_gate_transient", "auth_error", "transient_error")))
      val afterStop = computeAfterStop(
        outcome, nextCycles, nextErrors, stateOk, skipTime, effPending, activeCount, allHeld
      )
      val waitSec = computeWaitSeconds(
        integrateOnly, stateOk, activeCount, effPending, isErr, effCdUntil, wallNow
      )
      val exceedsDeadline = (now + waitSec > deadline)
      all {
        cycles' = nextCycles,
        consecutiveErrors' = nextErrors,
        activeWorktrees' = activeCount,
        activeAllHeld' = allHeld,
        cooldownUntil' = effCdUntil,
        stateReadable' = stateOk,
        cycleOutcome' = outcome,
        timeBasedSkip' = skipTime,
        pendingIntegration' = effPending,
        if (intrCycle) all {
          phase' = "stopped",
          lockHeld' = false,
          stopReason' = "interrupted",
          exitCode' = EXIT_CODES.get("interrupted"),
          interrupted' = true,
          lastWait' = 0,
          waitedCount' = waitedCount,
          now' = now,
          wallNow' = wallNow,
          sleptPastDeadline' = sleptPastDeadline,
        } else if (afterStop != "none") all {
          phase' = "stopped",
          lockHeld' = false,
          stopReason' = afterStop,
          exitCode' = EXIT_CODES.get(afterStop),
          interrupted' = interrupted,
          lastWait' = 0,
          waitedCount' = waitedCount,
          now' = now,
          wallNow' = wallNow,
          sleptPastDeadline' = sleptPastDeadline,
        } else if (exceedsDeadline) all {
          phase' = "stopped",
          lockHeld' = false,
          stopReason' = "limit_reached",
          exitCode' = EXIT_CODES.get("limit_reached"),
          interrupted' = interrupted,
          lastWait' = 0,
          waitedCount' = waitedCount,
          now' = now,
          wallNow' = wallNow,
          sleptPastDeadline' = sleptPastDeadline,
        } else if (intrWait) all {
          phase' = "stopped",
          lockHeld' = false,
          stopReason' = "interrupted",
          exitCode' = EXIT_CODES.get("interrupted"),
          interrupted' = true,
          lastWait' = waitSec,
          waitedCount' = waitedCount + 1,
          now' = now + 1,
          wallNow' = wallNow + 1,
          sleptPastDeadline' = (sleptPastDeadline or (now + waitSec > deadline)),
        } else all {
          phase' = "running",
          lockHeld' = true,
          stopReason' = "none",
          exitCode' = -1,
          interrupted' = interrupted,
          lastWait' = waitSec,
          waitedCount' = waitedCount + 1,
          now' = now + waitSec,
          wallNow' = wallNow + waitSec,
          sleptPastDeadline' = (sleptPastDeadline or (now + waitSec > deadline)),
        },
      }
    },
    lockContended' = lockContended,
    integrateOnly' = integrateOnly,
    parentState' = parentState,
    deadline' = deadline,
  }

  action stutter_stopped = all {
    phase == "stopped",
    phase' = phase,
    lockHeld' = lockHeld,
    lockContended' = lockContended,
    integrateOnly' = integrateOnly,
    parentState' = parentState,
    now' = now,
    wallNow' = wallNow,
    deadline' = deadline,
    cycles' = cycles,
    consecutiveErrors' = consecutiveErrors,
    lastWait' = lastWait,
    waitedCount' = waitedCount,
    activeWorktrees' = activeWorktrees,
    activeAllHeld' = activeAllHeld,
    cooldownUntil' = cooldownUntil,
    stateReadable' = stateReadable,
    interrupted' = interrupted,
    cycleOutcome' = cycleOutcome,
    timeBasedSkip' = timeBasedSkip,
    pendingIntegration' = pendingIntegration,
    stopReason' = stopReason,
    exitCode' = exitCode,
    sleptPastDeadline' = sleptPastDeadline,
  }

  action step = any {
    acquire_lock,
    validate_parent,
    run_cycle_step,
    stutter_stopped,
  }

  // ---- Invariants ---------------------------------------------------------------

  val noHumanStopDuringTimeBasedSkip: bool =
    (cycleOutcome == "review_gate_blocked" and (timeBasedSkip or not(stateReadable)))
      implies stopReason != "human_intervention_required"

  val activeWorktreesKeepInterval: bool =
    (lastWait > 0 and (activeWorktrees > 0 or integrateOnly or pendingIntegration))
      implies lastWait == INTERVAL

  val cooldownExceedingDeadlineStopsWithoutSleep: bool =
    not(sleptPastDeadline)

  val preflightFailuresRunZeroCycles: bool =
    (
      stopReason == "lock_contended"
      or stopReason == "invalid_parent"
      or (stopReason == "auth_error" and cycleOutcome == "none")
    ) implies (cycles == 0 and waitedCount == 0)

  val lockAlwaysReleasedOnStop: bool =
    phase == "stopped" implies not(lockHeld)

  val exitCodeMatchesStopReason: bool =
    exitCode == EXIT_CODES.get(stopReason)

  // ---- Witnesses ----------------------------------------------------------------

  val reachedCooldownExtendedWait: bool =
    lastWait > INTERVAL and not(integrateOnly) and activeWorktrees == 0

  val reachedActiveWorktreeIntervalPreserved: bool =
    lastWait == INTERVAL and activeWorktrees > 0 and cooldownUntil > wallNow

  val reachedCooldownDeadlineCutoff: bool =
    stopReason == "limit_reached"
      and cycles > 0
      and cycles < MAX_CYCLES
      and activeWorktrees == 0
      and not(integrateOnly)
      and cooldownUntil > wallNow

  val reachedTimeBasedSkipPreventsHumanStop: bool =
    cycleOutcome == "review_gate_blocked"
      and timeBasedSkip
      and stateReadable
      and activeWorktrees == 0
      and stopReason != "human_intervention_required"

  val reachedIntegrateOnlySkipsCooldownWait: bool =
    integrateOnly and activeWorktrees == 0 and cooldownUntil > wallNow and lastWait == INTERVAL

  val reachedPreflightLockContended: bool =
    stopReason == "lock_contended" and cycles == 0

  val reachedInterruptedAfterCycle: bool =
    stopReason == "interrupted" and cycles > 0
}
