// Bounded state-machine model of `orchestune/integrator/` (#2264 / #2287).
//
// Models the integrator attempt lifecycle across:
// - `TaskBranchSource.resolve_and_fetch` (absent canonical branch + already-merged PR #2253,
//   reopen/non-reachable/TOCTOU fail-closed boundaries, ambiguous open PRs),
// - `ExecutionState` / `timeout_retry` (bounded timeout retries and unconfirmed rollback /
//   unknown side-effect holds without requeuing workers), and
// - `AutoMergeChildIntegrationStep` parent-branch CAS rejection & 2-cycle human escalation.
module integrator_attempt {
  pure val MAX_RETRIES = 2

  var phase: str               // "init" | "resolved" | "merged" | "done" | "blocked_human" | "stopped"
  var canonicalState: str      // "present" | "absent" | "indeterminate"
  var prEvidence: str          // "none" | "unique_open" | "ambiguous_open" | "verified_merged" | "uncertain_merged"
  var reopened: bool
  var reachable: bool
  var canonicalReappeared: bool
  var alreadyMerged: bool
  var resolvedOk: bool
  var parentCasRejected: bool
  var staleMarkerSet: bool
  var retryCount: int
  var stopConfirmed: bool
  var rollbackConfirmed: bool
  var sideEffectState: str     // "none" | "unknown"
  var childStatus: str         // "done" | "queued" | "closed"
  var parentBlockedHuman: bool
  var resultStatus: str        // "none" | "success" | "failure" | "parent_branch_advanced" | "execution_timed_out" | "execution_cleanup_failed" | "execution_retry_exhausted" | "execution_indeterminate"
  var mergedApplied: bool

  pure def canonicalFromBucket(b: int): str =
    if (b == 0) "indeterminate"
    else if (b <= 3) "present"
    else "absent"

  pure def prFromBucket(b: int): str =
    if (b == 0) "none"
    else if (b == 1) "unique_open"
    else if (b == 2) "ambiguous_open"
    else if (b == 3) "uncertain_merged"
    else "verified_merged"

  pure def ciOutcomeFromBucket(b: int): str =
    if (b <= 2) "ok"
    else if (b == 3) "ci_fail"
    else if (b == 4) "timeout_safe"
    else if (b == 5) "timeout_unconfirmed_rollback"
    else "timeout_unknown_side_effect"

  pure def casOutcomeFromBucket(b: int): str =
    if (b <= 1) "ok"
    else if (b <= 3) "cas_rejected"
    else "non_cas_error"

  action init = {
    nondet cBucket = oneOf(Set(0, 1, 2, 3, 4, 5, 6, 7))
    nondet pBucket = oneOf(Set(0, 1, 2, 3, 4, 5))
    nondet rBucket = oneOf(Set(0, 1, 2))
    nondet reachBucket = oneOf(Set(0, 1, 2))
    nondet toctouBucket = oneOf(Set(0, 1, 2, 3))
    all {
      phase' = "init",
      canonicalState' = canonicalFromBucket(cBucket),
      prEvidence' = prFromBucket(pBucket),
      reopened' = (rBucket == 0),
      reachable' = (reachBucket != 0),
      canonicalReappeared' = (toctouBucket == 0),
      alreadyMerged' = false,
      resolvedOk' = false,
      parentCasRejected' = false,
      staleMarkerSet' = false,
      retryCount' = 0,
      stopConfirmed' = true,
      rollbackConfirmed' = true,
      sideEffectState' = "none",
      childStatus' = "done",
      parentBlockedHuman' = false,
      resultStatus' = "none",
      mergedApplied' = false,
    }
  }

  action resolve_branch = all {
    phase == "init",
    if (canonicalState == "present") all {
      phase' = "resolved",
      resolvedOk' = true,
      alreadyMerged' = false,
      childStatus' = childStatus,
      resultStatus' = resultStatus,
    } else if (
      canonicalState == "absent"
      and prEvidence == "unique_open"
      and not(canonicalReappeared)
    ) all {
      phase' = "resolved",
      resolvedOk' = true,
      alreadyMerged' = false,
      childStatus' = childStatus,
      resultStatus' = resultStatus,
    } else if (
      canonicalState == "absent"
      and prEvidence == "verified_merged"
      and not(reopened)
      and reachable
      and not(canonicalReappeared)
    ) all {
      phase' = "done",
      resolvedOk' = true,
      alreadyMerged' = true,
      childStatus' = "closed",
      resultStatus' = "success",
    } else all {
      phase' = "stopped",
      resolvedOk' = false,
      alreadyMerged' = false,
      childStatus' = "queued",
      resultStatus' = "failure",
    },
    canonicalState' = canonicalState,
    prEvidence' = prEvidence,
    reopened' = reopened,
    reachable' = reachable,
    canonicalReappeared' = canonicalReappeared,
    parentCasRejected' = parentCasRejected,
    staleMarkerSet' = staleMarkerSet,
    retryCount' = retryCount,
    stopConfirmed' = stopConfirmed,
    rollbackConfirmed' = rollbackConfirmed,
    sideEffectState' = sideEffectState,
    parentBlockedHuman' = parentBlockedHuman,
    mergedApplied' = mergedApplied,
  }

  action run_merge_and_ci = {
    nondet bucket = oneOf(Set(0, 1, 2, 3, 4, 5, 6))
    val outcome = ciOutcomeFromBucket(bucket)
    val nextRetry = retryCount + 1
    all {
      phase == "resolved",
      if (outcome == "ok") all {
        phase' = "merged",
        mergedApplied' = true,
        retryCount' = retryCount,
        stopConfirmed' = true,
        rollbackConfirmed' = true,
        sideEffectState' = "none",
        childStatus' = childStatus,
        parentBlockedHuman' = parentBlockedHuman,
        resultStatus' = resultStatus,
      } else if (outcome == "ci_fail") all {
        phase' = "stopped",
        mergedApplied' = mergedApplied,
        retryCount' = retryCount,
        stopConfirmed' = true,
        rollbackConfirmed' = true,
        sideEffectState' = "none",
        childStatus' = "queued",
        parentBlockedHuman' = parentBlockedHuman,
        resultStatus' = "failure",
      } else if (outcome == "timeout_safe") all {
        retryCount' = nextRetry,
        mergedApplied' = mergedApplied,
        stopConfirmed' = true,
        rollbackConfirmed' = true,
        sideEffectState' = "none",
        childStatus' = childStatus,
        if (nextRetry > MAX_RETRIES) all {
          phase' = "blocked_human",
          parentBlockedHuman' = true,
          resultStatus' = "execution_retry_exhausted",
        } else all {
          phase' = "resolved",
          parentBlockedHuman' = parentBlockedHuman,
          resultStatus' = "execution_timed_out",
        },
      } else if (outcome == "timeout_unconfirmed_rollback") all {
        phase' = "blocked_human",
        mergedApplied' = mergedApplied,
        retryCount' = retryCount,
        stopConfirmed' = true,
        rollbackConfirmed' = false,
        sideEffectState' = "none",
        childStatus' = childStatus,
        parentBlockedHuman' = true,
        resultStatus' = "execution_cleanup_failed",
      } else all {
        phase' = "blocked_human",
        mergedApplied' = mergedApplied,
        retryCount' = retryCount,
        stopConfirmed' = true,
        rollbackConfirmed' = true,
        sideEffectState' = "unknown",
        childStatus' = childStatus,
        parentBlockedHuman' = true,
        resultStatus' = "execution_indeterminate",
      },
      canonicalState' = canonicalState,
      prEvidence' = prEvidence,
      reopened' = reopened,
      reachable' = reachable,
      canonicalReappeared' = canonicalReappeared,
      alreadyMerged' = alreadyMerged,
      resolvedOk' = resolvedOk,
      parentCasRejected' = parentCasRejected,
      staleMarkerSet' = staleMarkerSet,
    }
  }

  action push_parent_cas = {
    nondet bucket = oneOf(Set(0, 1, 2, 3, 4))
    val outcome = casOutcomeFromBucket(bucket)
    all {
      phase == "merged",
      if (outcome == "ok") all {
        phase' = "done",
        parentCasRejected' = false,
        staleMarkerSet' = false,
        childStatus' = "closed",
        parentBlockedHuman' = parentBlockedHuman,
        resultStatus' = "success",
      } else if (outcome == "cas_rejected") all {
        parentCasRejected' = true,
        childStatus' = childStatus,
        resultStatus' = "parent_branch_advanced",
        if (staleMarkerSet) all {
          phase' = "blocked_human",
          staleMarkerSet' = true,
          parentBlockedHuman' = true,
        } else all {
          phase' = "merged",
          staleMarkerSet' = true,
          parentBlockedHuman' = parentBlockedHuman,
        },
      } else all {
        phase' = "stopped",
        parentCasRejected' = false,
        staleMarkerSet' = false,
        childStatus' = childStatus,
        parentBlockedHuman' = parentBlockedHuman,
        resultStatus' = "parent_branch_advanced",
      },
      canonicalState' = canonicalState,
      prEvidence' = prEvidence,
      reopened' = reopened,
      reachable' = reachable,
      canonicalReappeared' = canonicalReappeared,
      alreadyMerged' = alreadyMerged,
      resolvedOk' = resolvedOk,
      retryCount' = retryCount,
      stopConfirmed' = stopConfirmed,
      rollbackConfirmed' = rollbackConfirmed,
      sideEffectState' = sideEffectState,
      mergedApplied' = mergedApplied,
    }
  }

  action stutter_terminal = all {
    phase == "done" or phase == "blocked_human" or phase == "stopped",
    phase' = phase,
    canonicalState' = canonicalState,
    prEvidence' = prEvidence,
    reopened' = reopened,
    reachable' = reachable,
    canonicalReappeared' = canonicalReappeared,
    alreadyMerged' = alreadyMerged,
    resolvedOk' = resolvedOk,
    parentCasRejected' = parentCasRejected,
    staleMarkerSet' = staleMarkerSet,
    retryCount' = retryCount,
    stopConfirmed' = stopConfirmed,
    rollbackConfirmed' = rollbackConfirmed,
    sideEffectState' = sideEffectState,
    childStatus' = childStatus,
    parentBlockedHuman' = parentBlockedHuman,
    resultStatus' = resultStatus,
    mergedApplied' = mergedApplied,
  }

  action step = any {
    resolve_branch,
    run_merge_and_ci,
    push_parent_cas,
    stutter_terminal,
  }

  // ---- Safety & Convergence Invariants ----

  val noMergeOnAmbiguousOrUncertain =
    (
      canonicalState == "indeterminate"
      or (
        canonicalState == "absent"
        and (prEvidence == "ambiguous_open" or prEvidence == "uncertain_merged")
      )
    ) implies (not(mergedApplied) and not(alreadyMerged))

  val alreadyMergedAbsentNeverRequeues =
    (
      canonicalState == "absent"
      and prEvidence == "verified_merged"
      and not(reopened)
      and reachable
      and not(canonicalReappeared)
    ) implies (childStatus != "queued")

  val absentMergedFailClosed =
    (
      canonicalState == "absent"
      and (reopened or not(reachable) or canonicalReappeared)
    ) implies not(alreadyMerged)

  val unconfirmedRollbackNeverRequeues =
    (
      not(stopConfirmed)
      or not(rollbackConfirmed)
      or sideEffectState == "unknown"
    ) implies (
      childStatus != "queued"
      and phase == "blocked_human"
      and parentBlockedHuman
      and (
        resultStatus == "execution_cleanup_failed"
        or resultStatus == "execution_indeterminate"
      )
    )

  val boundedTerminationOrHumanReview =
    (
      retryCount > MAX_RETRIES implies (
        phase == "blocked_human"
        and parentBlockedHuman
        and resultStatus == "execution_retry_exhausted"
      )
    ) and (
      phase == "blocked_human" implies (parentBlockedHuman and childStatus != "queued")
    )

  // ---- Reachability Witnesses ----

  val reachedAlreadyMergedAbsentNoRequeue =
    phase == "done" and canonicalState == "absent" and alreadyMerged and childStatus == "closed"

  val reachedAbsentMergedFailClosedOnReopenOrToctou =
    phase == "stopped"
    and canonicalState == "absent"
    and prEvidence == "verified_merged"
    and (reopened or not(reachable) or canonicalReappeared)
    and not(alreadyMerged)

  val reachedAmbiguousOpenPrRejected =
    phase == "stopped"
    and canonicalState == "absent"
    and prEvidence == "ambiguous_open"
    and not(mergedApplied)

  val reachedConsecutiveCasEscalatesToHuman =
    phase == "blocked_human"
    and parentCasRejected
    and staleMarkerSet
    and resultStatus == "parent_branch_advanced"

  val reachedUnconfirmedRollbackHold =
    phase == "blocked_human"
    and (not(rollbackConfirmed) or sideEffectState == "unknown")
    and childStatus != "queued"
}
