// Bounded state-machine model of `orchestune/dispatch/gc` & cycle cache (#2264 / #2288).
//
// Models:
// - Outcome lookup (`done` / `not_needed` / `absent` / `unknown`) with `CycleCache`
//   epoch tracking and invalidation on execution exit (#2269),
// - Same-cycle prior-parent-merge / recorded completion vs external lock sync (#2254),
// - Dirty-worktree / reclaim budget bounds (`max_task_reclaims`), and
// - External execution / completion reservation holds preserving active ledger entries.
module dispatch_gc {
  pure val MAX_RECLAIMS = 2

  var phase: str                 // "running" | "exited" | "done" | "not_needed" | "blocked_human"
  var execMode: str              // "local" | "cloud"
  var issueStatus: str           // "in_progress" | "queued" | "done" | "not_needed" | "blocked_human"
  var activePresent: bool
  var completionReserved: bool
  var handoffMatches: bool
  var priorParentMerged: bool
  var recordedCompletion: bool
  var outcomeLive: str           // "absent" | "done" | "not_needed" | "unknown"
  var cacheEpoch: int
  var cachedOutcome: str         // "none" | "found" | "absent"
  var cachedEpoch: int
  var externalHold: bool
  var dirtyWorktree: bool
  var reclaimCount: int
  var hasFootprintConflict: bool
  var externalLockLabel: bool
  var externalLockCommented: bool
  var unlockedExistingLock: bool
  var requeuedOnUnlock: bool
  var lockSynced: bool
  var lastActionHeld: bool
  var unknownReadOccurred: bool

  pure def outcomeFromBucket(b: int): str =
    if (b <= 1) "done"
    else if (b == 2) "not_needed"
    else if (b == 3) "unknown"
    else "absent"

  action init = {
    nondet modeBucket = oneOf(Set(0, 1))
    nondet resBucket = oneOf(Set(0, 1, 2, 3))
    nondet holdBucket = oneOf(Set(0, 1, 2, 3))
    nondet dirtyBucket = oneOf(Set(0, 1, 2))
    nondet conflictBucket = oneOf(Set(0, 1))
    nondet lockBucket = oneOf(Set(0, 1, 2))
    all {
      phase' = "running",
      execMode' = if (modeBucket == 0) "local" else "cloud",
      issueStatus' = "in_progress",
      activePresent' = true,
      completionReserved' = (resBucket == 0),
      handoffMatches' = false,
      priorParentMerged' = false,
      recordedCompletion' = false,
      outcomeLive' = "absent",
      cacheEpoch' = 0,
      cachedOutcome' = "none",
      cachedEpoch' = 0,
      externalHold' = (holdBucket == 0),
      dirtyWorktree' = (dirtyBucket == 0),
      reclaimCount' = 0,
      hasFootprintConflict' = (conflictBucket == 0),
      externalLockLabel' = (lockBucket == 0),
      externalLockCommented' = false,
      unlockedExistingLock' = false,
      requeuedOnUnlock' = false,
      lockSynced' = false,
      lastActionHeld' = false,
      unknownReadOccurred' = false,
    }
  }

  action prime_outcome_cache = {
    nondet probeBucket = oneOf(Set(0, 1))
    val live = if (probeBucket == 0) "absent" else "unknown"
    all {
      phase == "running",
      cachedOutcome == "none",
      outcomeLive' = live,
      // CycleCache.set_outcome_lookup never caches UNKNOWN; only ABSENT is cached at current epoch.
      if (live == "absent") all {
        cachedOutcome' = "absent",
        cachedEpoch' = cacheEpoch,
        unknownReadOccurred' = unknownReadOccurred,
      } else all {
        cachedOutcome' = "none",
        cachedEpoch' = cachedEpoch,
        unknownReadOccurred' = true,
      },
      phase' = phase,
      execMode' = execMode,
      issueStatus' = issueStatus,
      activePresent' = activePresent,
      completionReserved' = completionReserved,
      handoffMatches' = handoffMatches,
      priorParentMerged' = priorParentMerged,
      recordedCompletion' = recordedCompletion,
      cacheEpoch' = cacheEpoch,
      externalHold' = externalHold,
      dirtyWorktree' = dirtyWorktree,
      reclaimCount' = reclaimCount,
      hasFootprintConflict' = hasFootprintConflict,
      externalLockLabel' = externalLockLabel,
      externalLockCommented' = externalLockCommented,
      unlockedExistingLock' = unlockedExistingLock,
      requeuedOnUnlock' = requeuedOnUnlock,
      lockSynced' = lockSynced,
      lastActionHeld' = lastActionHeld,
    }
  }

  action reconcile_prior_merge = all {
    phase == "running",
    not(lockSynced),
    not(priorParentMerged),
    not(completionReserved),
    not(externalHold),
    priorParentMerged' = true,
    // Stale snapshot may still show queued before lock sync (#2254).
    issueStatus' = "queued",
    phase' = phase,
    execMode' = execMode,
    activePresent' = activePresent,
    completionReserved' = completionReserved,
    handoffMatches' = handoffMatches,
    recordedCompletion' = recordedCompletion,
    outcomeLive' = outcomeLive,
    cacheEpoch' = cacheEpoch,
    cachedOutcome' = cachedOutcome,
    cachedEpoch' = cachedEpoch,
    externalHold' = externalHold,
    dirtyWorktree' = dirtyWorktree,
    reclaimCount' = reclaimCount,
    hasFootprintConflict' = hasFootprintConflict,
    externalLockLabel' = externalLockLabel,
    externalLockCommented' = externalLockCommented,
    unlockedExistingLock' = unlockedExistingLock,
    requeuedOnUnlock' = requeuedOnUnlock,
    lockSynced' = lockSynced,
    lastActionHeld' = lastActionHeld,
    unknownReadOccurred' = unknownReadOccurred,
  }

  action worker_exit_and_cache = {
    nondet outBucket = oneOf(Set(0, 1, 2, 3, 4))
    val nextOutcome = outcomeFromBucket(outBucket)
    all {
      phase == "running",
      phase' = "exited",
      outcomeLive' = nextOutcome,
      // notify_execution_exited bumps issue epoch and drops stale ABSENT cache (#2269).
      cacheEpoch' = cacheEpoch + 1,
      cachedOutcome' = "none",
      cachedEpoch' = cachedEpoch,
      execMode' = execMode,
      issueStatus' = issueStatus,
      activePresent' = activePresent,
      completionReserved' = completionReserved,
      handoffMatches' = handoffMatches,
      priorParentMerged' = priorParentMerged,
      recordedCompletion' = recordedCompletion,
      externalHold' = externalHold,
      dirtyWorktree' = dirtyWorktree,
      reclaimCount' = reclaimCount,
      hasFootprintConflict' = hasFootprintConflict,
      externalLockLabel' = externalLockLabel,
      externalLockCommented' = externalLockCommented,
      unlockedExistingLock' = unlockedExistingLock,
      requeuedOnUnlock' = requeuedOnUnlock,
      lockSynced' = lockSynced,
      lastActionHeld' = false,
      unknownReadOccurred' = (unknownReadOccurred or (nextOutcome == "unknown")),
    }
  }

  action gc_step = {
    val nextReclaim = reclaimCount + 1
    all {
      phase == "exited",
      activePresent,
      if (completionReserved and not(handoffMatches)) all {
        phase' = phase,
        issueStatus' = issueStatus,
        activePresent' = true,
        recordedCompletion' = recordedCompletion,
        cacheEpoch' = cacheEpoch,
        cachedOutcome' = cachedOutcome,
        cachedEpoch' = cachedEpoch,
        reclaimCount' = reclaimCount,
        lastActionHeld' = true,
      } else if (externalHold) all {
        phase' = phase,
        issueStatus' = issueStatus,
        activePresent' = true,
        recordedCompletion' = recordedCompletion,
        cacheEpoch' = cacheEpoch,
        cachedOutcome' = cachedOutcome,
        cachedEpoch' = cachedEpoch,
        reclaimCount' = reclaimCount,
        lastActionHeld' = true,
      } else if (outcomeLive == "unknown") all {
        // Forge lookup failure holds without caching UNKNOWN or spending reclaim budget.
        phase' = phase,
        issueStatus' = issueStatus,
        activePresent' = true,
        recordedCompletion' = recordedCompletion,
        cacheEpoch' = cacheEpoch,
        cachedOutcome' = "none",
        cachedEpoch' = cachedEpoch,
        reclaimCount' = reclaimCount,
        lastActionHeld' = true,
      } else if (outcomeLive == "not_needed" and dirtyWorktree) all {
        // Production `_finalize_not_needed_worktree` returns
        // `TaskWorktreeCompletion(action="completion_skipped_dirty_worktree")`,
        // routed to KEEP (active preserved, no completion recorded, no reclaim spent).
        phase' = phase,
        issueStatus' = issueStatus,
        activePresent' = true,
        recordedCompletion' = recordedCompletion,
        cacheEpoch' = cacheEpoch,
        cachedOutcome' = cachedOutcome,
        cachedEpoch' = cachedEpoch,
        reclaimCount' = reclaimCount,
        lastActionHeld' = true,
      } else if (outcomeLive == "not_needed") all {
        phase' = "not_needed",
        issueStatus' = "not_needed",
        activePresent' = false,
        recordedCompletion' = true,
        cacheEpoch' = cacheEpoch + 1,
        cachedOutcome' = "none",
        cachedEpoch' = cachedEpoch,
        reclaimCount' = reclaimCount,
        lastActionHeld' = false,
      } else if (outcomeLive == "done" and not(dirtyWorktree)) all {
        phase' = "done",
        issueStatus' = "done",
        activePresent' = false,
        recordedCompletion' = true,
        cacheEpoch' = cacheEpoch + 1,
        cachedOutcome' = "none",
        cachedEpoch' = cachedEpoch,
        reclaimCount' = reclaimCount,
        lastActionHeld' = false,
      } else if (outcomeLive == "absent" and not(dirtyWorktree)) all {
        // Production `_decide_action_from_outcome(None, has_new_commits=True)` returns
        // `completed_without_outcome`, escalating to human review and retiring active.
        phase' = "blocked_human",
        issueStatus' = "blocked_human",
        activePresent' = false,
        recordedCompletion' = false,
        cacheEpoch' = cacheEpoch,
        cachedOutcome' = "absent",
        cachedEpoch' = cacheEpoch,
        reclaimCount' = reclaimCount,
        lastActionHeld' = false,
      } else all {
        // Dirty worktree hold (done/absent) spends bounded reclaim budget.
        reclaimCount' = nextReclaim,
        recordedCompletion' = recordedCompletion,
        cacheEpoch' = cacheEpoch,
        cachedOutcome' = if (outcomeLive == "absent") "absent" else cachedOutcome,
        cachedEpoch' = if (outcomeLive == "absent") cacheEpoch else cachedEpoch,
        if (nextReclaim > MAX_RECLAIMS) all {
          phase' = "blocked_human",
          issueStatus' = "blocked_human",
          activePresent' = false,
          lastActionHeld' = false,
        } else all {
          phase' = phase,
          issueStatus' = issueStatus,
          activePresent' = true,
          lastActionHeld' = true,
        },
      },
      execMode' = execMode,
      completionReserved' = completionReserved,
      handoffMatches' = handoffMatches,
      priorParentMerged' = priorParentMerged,
      outcomeLive' = outcomeLive,
      externalHold' = externalHold,
      dirtyWorktree' = dirtyWorktree,
      hasFootprintConflict' = hasFootprintConflict,
      externalLockLabel' = externalLockLabel,
      externalLockCommented' = externalLockCommented,
      unlockedExistingLock' = unlockedExistingLock,
      requeuedOnUnlock' = requeuedOnUnlock,
      lockSynced' = false,
      unknownReadOccurred' = unknownReadOccurred,
    }
  }

  action sync_external_locks = {
    val skipLock =
      priorParentMerged
      or recordedCompletion
      or issueStatus == "done"
      or issueStatus == "not_needed"
      or issueStatus == "in_progress"
    all {
      not(lockSynced),
      lockSynced' = true,
      if (skipLock) all {
        externalLockLabel' = false,
        externalLockCommented' = false,
        unlockedExistingLock' = externalLockLabel,
        requeuedOnUnlock' = false,
      } else if (hasFootprintConflict) all {
        externalLockLabel' = true,
        externalLockCommented' = true,
        unlockedExistingLock' = false,
        requeuedOnUnlock' = false,
      } else all {
        externalLockLabel' = false,
        externalLockCommented' = false,
        unlockedExistingLock' = externalLockLabel,
        requeuedOnUnlock' = (externalLockLabel and issueStatus == "queued"),
      },
      phase' = phase,
      execMode' = execMode,
      issueStatus' = issueStatus,
      activePresent' = activePresent,
      completionReserved' = completionReserved,
      handoffMatches' = handoffMatches,
      priorParentMerged' = priorParentMerged,
      recordedCompletion' = recordedCompletion,
      outcomeLive' = outcomeLive,
      cacheEpoch' = cacheEpoch,
      cachedOutcome' = cachedOutcome,
      cachedEpoch' = cachedEpoch,
      externalHold' = externalHold,
      dirtyWorktree' = dirtyWorktree,
      reclaimCount' = reclaimCount,
      hasFootprintConflict' = hasFootprintConflict,
      lastActionHeld' = lastActionHeld,
      unknownReadOccurred' = unknownReadOccurred,
    }
  }

  action stutter_terminal = all {
    (
      phase == "done"
      or phase == "not_needed"
      or phase == "blocked_human"
      or lastActionHeld
    ),
    phase' = phase,
    execMode' = execMode,
    issueStatus' = issueStatus,
    activePresent' = activePresent,
    completionReserved' = completionReserved,
    handoffMatches' = handoffMatches,
    priorParentMerged' = priorParentMerged,
    recordedCompletion' = recordedCompletion,
    outcomeLive' = outcomeLive,
    cacheEpoch' = cacheEpoch,
    cachedOutcome' = cachedOutcome,
    cachedEpoch' = cachedEpoch,
    externalHold' = externalHold,
    dirtyWorktree' = dirtyWorktree,
    reclaimCount' = reclaimCount,
    hasFootprintConflict' = hasFootprintConflict,
    externalLockLabel' = externalLockLabel,
    externalLockCommented' = externalLockCommented,
    unlockedExistingLock' = unlockedExistingLock,
    requeuedOnUnlock' = requeuedOnUnlock,
    lockSynced' = lockSynced,
    lastActionHeld' = lastActionHeld,
    unknownReadOccurred' = unknownReadOccurred,
  }

  action step = any {
    prime_outcome_cache,
    reconcile_prior_merge,
    worker_exit_and_cache,
    gc_step,
    sync_external_locks,
    stutter_terminal,
  }

  // ---- Safety & Consistency Invariants ----

  val noExternalLockOnSameCycleCompleted =
    (lockSynced and (priorParentMerged or recordedCompletion)) implies (
      not(externalLockLabel)
      and not(externalLockCommented)
      and not(requeuedOnUnlock)
    )

  val noExternalLockOnInProgress =
    (lockSynced and issueStatus == "in_progress") implies (
      not(externalLockLabel)
      and not(externalLockCommented)
      and not(requeuedOnUnlock)
    )

  val unknownOutcomeNeverCachedOrEscalated =
    (outcomeLive == "unknown") implies (
      cachedOutcome == "none"
      and phase != "blocked_human"
      and reclaimCount == 0
    )

  val staleAbsentDroppedAfterExit =
    (cachedOutcome == "absent") implies (cachedEpoch == cacheEpoch)

  val reclaimBudgetBoundedAndHoldsRespected =
    (
      reclaimCount > MAX_RECLAIMS implies (
        phase == "blocked_human" and issueStatus == "blocked_human" and not(activePresent)
      )
    ) and (
      (externalHold or (completionReserved and not(handoffMatches))) implies activePresent
    )

  // ---- Reachability Witnesses ----

  val reachedPriorMergeSkipsExternalLock =
    priorParentMerged
    and lockSynced
    and hasFootprintConflict
    and not(externalLockLabel)
    and not(externalLockCommented)

  val reachedInProgressSkipsExternalLock =
    issueStatus == "in_progress"
    and lockSynced
    and hasFootprintConflict
    and not(externalLockLabel)
    and not(externalLockCommented)

  val reachedPriorMergeUnlocksWithoutRequeue =
    priorParentMerged
    and lockSynced
    and unlockedExistingLock
    and not(externalLockLabel)
    and not(requeuedOnUnlock)

  val reachedCacheEpochDropsStaleAbsent =
    phase == "exited" and cacheEpoch > 0 and cachedOutcome == "none"

  val reachedUnknownOutcomeHoldsWithoutCaching =
    outcomeLive == "unknown" and lastActionHeld and cachedOutcome == "none" and activePresent

  val reachedReclaimLimitEscalatesToHuman =
    reclaimCount > MAX_RECLAIMS and phase == "blocked_human" and issueStatus == "blocked_human"

  val reachedExternalHoldPreservesActive =
    externalHold and lastActionHeld and activePresent
}
