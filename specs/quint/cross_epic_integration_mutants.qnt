// C9-M2 fault-injection mutant suite for cross-EPIC integration (#2625 / EPIC #2542).
//
// Imports `cross_epic_integration` directly and reuses its state variables, normal
// `init` / `step` transitions, and INV-01..INV-13 / aux_* invariant definitions
// without redefining them.
//
// Adds bounded suite-level tracking for:
//   - repeated N-within-N fairness windows (`sincePickA`, `sincePickB`, no latching)
//   - revalidation wait bound (`revalWaitTicks`)
//   - multi-parent cycle budget (`cycleCount`)
//
// Note: Finite bounded exploration is not an exhaustive proof.
module cross_epic_integration_mutants {
  import cross_epic_integration.* from "./cross_epic_integration"

  pure val MAX_CYCLES = 2
  pure val REVAL_BOUND = 3

  var fault: str
  var cycleCount: int
  var revalWaitTicks: int
  var pickCount: int
  var prevSelectionCount: int
  var sincePickA: int
  var sincePickB: int

  action init_with_fault(f: str): bool = all {
    init,
    fault' = f,
    cycleCount' = 0,
    revalWaitTicks' = 0,
    pickCount' = 0,
    prevSelectionCount' = 0,
    sincePickA' = 0,
    sincePickB' = 0,
  }

  action init_normal = init_with_fault("none")
  action init_non_atomic_reservation = init_with_fault("non_atomic_reservation")
  action init_stale_gen_acquire = init_with_fault("stale_gen_acquire")
  action init_ttl_only_release = init_with_fault("ttl_only_release")
  action init_no_main_merge_exclusion = init_with_fault("no_main_merge_exclusion")
  action init_skip_base_check = init_with_fault("skip_base_check")
  action init_skip_evidence_gen_check = init_with_fault("skip_evidence_gen_check")
  action init_permit_on_request_only = init_with_fault("permit_on_request_only")
  action init_skip_expected_set_check = init_with_fault("skip_expected_set_check")
  action init_skip_ww_both_validation = init_with_fault("skip_ww_both_validation")
  action init_cross_parent_gc = init_with_fault("cross_parent_gc")
  action init_promote_stale_on_restart = init_with_fault("promote_stale_on_restart")
  action init_skip_fix_write_reeval = init_with_fault("skip_fix_write_reeval")
  action init_count_held_as_free = init_with_fault("count_held_as_free")
  action init_mutate_after_lock_loss = init_with_fault("mutate_after_lock_loss")
  action init_merge_before_evidence_confirm = init_with_fault("merge_before_evidence_confirm")
  action init_reset_retry_on_restart = init_with_fault("reset_retry_on_restart")
  action init_legacy_client_bypass = init_with_fault("legacy_client_bypass")
  action init_no_revalidation_progress = init_with_fault("no_revalidation_progress")
  action init_unfair_same_priority = init_with_fault("unfair_same_priority")
  action init_unfair_after_fair_prefix = init_with_fault("unfair_after_fair_prefix")
  action init_reset_invalidation_budget = init_with_fault("reset_invalidation_budget")
  action init_per_terminal_launch_count = init_with_fault("per_terminal_launch_count")
  action init_cycle_count_per_round = init_with_fault("cycle_count_per_round")

  // Mutates only the imported `cross_epic_integration` state for the active fault mode,
  // allowing the imported invariants from `cross_epic_integration` to detect violations.
  action fault_step = {
    val nextPickCount = pickCount + 1
    // Repeated window selection:
    // - normal: alternates A, B, A, B, ...
    // - unfair_same_priority: always picks A
    // - unfair_after_fair_prefix: picks A, B (fair prefix), then A forever
    val chooseA =
      if (fault == "unfair_same_priority") true
      else if (fault == "unfair_after_fair_prefix") pickCount != 1
      else (pickCount % 2 == 0)
    val nextSinceA = if (chooseA) 0 else sincePickA + 1
    val nextSinceB = if (chooseA) sincePickB + 1 else 0
    val nextRevalTicks =
      if (fault == "no_revalidation_progress") revalWaitTicks + 1
      else 0
    val nextCycleCount =
      if (fault == "cycle_count_per_round") cycleCount + 2
      else if (cycleCount < MAX_CYCLES) cycleCount + 1
      else cycleCount
    val permFault = Set(
      "skip_base_check",
      "skip_evidence_gen_check",
      "permit_on_request_only",
      "skip_expected_set_check",
      "skip_ww_both_validation",
      "merge_before_evidence_confirm"
    ).contains(fault)
    // Bind a validated candidate to the pre-fault snapshot. Only one
    // published generation advances, isolating its INV-05 comparison.
    val freshness = Set("skip_base_check", "skip_evidence_gen_check").contains(fault)
    val bumpMain = (fault == "skip_base_check" or fault == "promote_stale_on_restart")
    val bumpEvidence = (
      fault == "skip_evidence_gen_check"
      or fault == "skip_fix_write_reeval"
      or fault == "mutate_after_lock_loss"
    )
    all {
      fault' = fault,
      cycleCount' = nextCycleCount,
      revalWaitTicks' = nextRevalTicks,
      pickCount' = nextPickCount,
      prevSelectionCount' = selectionCount,
      sincePickA' = nextSinceA,
      sincePickB' = nextSinceB,
      // Imported cross_epic_integration state variables
      sharedMode' = sharedMode,
      maxActiveEpics' = maxActiveEpics,
      maxConcurrentWorkers' = maxConcurrentWorkers,
      protocolGen' = protocolGen,
      configGen' = configGen,
      participationGen' = participationGen,
      prevParticipationGen' = participationGen,
      queueOwnerGen' = queueOwnerGen,
      queueLockHeld' = (fault != "mutate_after_lock_loss"),
      queueLockLost' = (fault == "mutate_after_lock_loss"),
      parentState' = parentState,
      participating' = participating,
      issueOwner' =
        if (fault == "non_atomic_reservation")
          Map("A1" -> "A", "B1" -> "B", "C1" -> "C")
        else issueOwner,
      issueResGen' = issueResGen,
      issueParentGen' = issueParentGen,
      issueQueueOwnerGen' = issueQueueOwnerGen,
      sharedLaunchCount' =
        if (fault == "per_terminal_launch_count") MAX_SHARED_LAUNCHES + 1
        else sharedLaunchCount,
      prevSharedLaunchCount' = sharedLaunchCount,
      mainGen' = if (bumpMain) mainGen + 1 else mainGen,
      evidencePublishedGen' = if (bumpEvidence) evidencePublishedGen + 1 else evidencePublishedGen,
      prevEvidencePublishedGen' = evidencePublishedGen,
      expectedSetComplete' = (fault != "skip_expected_set_check"),
      observedSetComplete' = observedSetComplete,
      wwUnresolved' = (fault == "skip_ww_both_validation"),
      classification' =
        if (fault == "no_revalidation_progress") "REVALIDATION_REQUIRED"
        else if (freshness) "REVALIDATED"
        else classification,
      fixWritePendingEval' = (fault == "skip_fix_write_reeval"),
      candidateRequested' = if (freshness) true else candidateRequested,
      candidateOwner' = if (freshness) "A" else candidateOwner,
      candidateGen' = if (freshness) 1 else if (fault == "permit_on_request_only") 0 else candidateGen,
      candidateBaseGen' = if (freshness) mainGen else candidateBaseGen,
      candidateEvidenceGen' = if (freshness) evidencePublishedGen else candidateEvidenceGen,
      validationGen' = if (freshness) 1 else validationGen,
      validatedBaseGen' = if (freshness) mainGen else validatedBaseGen,
      validatedCandidateGen' = if (freshness) 1 else validatedCandidateGen,
      validatedEvidenceGen' = if (freshness) evidencePublishedGen else validatedEvidenceGen,
      validationPassed' = (freshness or fault == "promote_stale_on_restart"),
      mergePermitted' = permFault,
      mergePermitOwner' = if (permFault) "A" else "none",
      mergeInFlight' = (fault == "no_main_merge_exclusion"),
      mergeInFlightOwner' = if (fault == "no_main_merge_exclusion") "B" else "none",
      mergeResultUnknown' = mergeResultUnknown,
      mergeEvidencePending' = (fault == "merge_before_evidence_confirm"),
      lastAppliedMainGen' = lastAppliedMainGen,
      lastAppliedOwner' = lastAppliedOwner,
      invalidationsUsed' = if (fault == "reset_invalidation_budget") 0 else invalidationsUsed,
      prevInvalidationsUsed' = if (fault == "reset_invalidation_budget") 1 else invalidationsUsed,
      retryCount' = if (fault == "reset_retry_on_restart") 0 else retryCount,
      prevRetryCount' = if (fault == "reset_retry_on_restart") 1 else retryCount,
      selectionCount' = selectionCount,
      lastSelectedEpic' = if (chooseA) "A" else "B",
      doubleOwnerObserved' = doubleOwnerObserved,
      staleGenMutationObserved' = (fault == "stale_gen_acquire"),
      crossParentGcObserved' = (fault == "ttl_only_release" or fault == "cross_parent_gc"),
      heldReservationDroppedObserved' = (fault == "count_held_as_free"),
      postLockMutationObserved' = (fault == "mutate_after_lock_loss"),
      publishedUnevaluatedFixObserved' = publishedUnevaluatedFixObserved,
      stalePromotionObserved' = stalePromotionObserved,
      concurrentMergeObserved' = (fault == "no_main_merge_exclusion"),
      followupWhileUnconfirmedObserved' = followupWhileUnconfirmedObserved,
      legacyBypassObserved' = (fault == "legacy_client_bypass"),
    }
  }

  action normal_step = {
    val didAllocate = selectionCount > prevSelectionCount
    val eligibleAB = (
      parentState.get("A") == "runnable"
      and parentState.get("B") == "runnable"
    )
    val allocInAB = (didAllocate and Set("A", "B").contains(lastSelectedEpic))
    val nextSinceA =
      if (not(eligibleAB)) 0
      else if (not(allocInAB)) sincePickA
      else if (lastSelectedEpic == "A") 0
      else sincePickA + 1
    val nextSinceB =
      if (not(eligibleAB)) 0
      else if (not(allocInAB)) sincePickB
      else if (lastSelectedEpic == "B") 0
      else sincePickB + 1
    all {
      step,
      fault' = fault,
      cycleCount' = if (cycleCount < MAX_CYCLES) cycleCount + 1 else cycleCount,
      revalWaitTicks' =
        if (classification == "REVALIDATION_REQUIRED" and queueLockHeld)
          revalWaitTicks + 1
        else 0,
      pickCount' = if (allocInAB) pickCount + 1 else pickCount,
      prevSelectionCount' = selectionCount,
      sincePickA' = nextSinceA,
      sincePickB' = nextSinceB,
    }
  }

  action m2_step =
    if (fault == "none") normal_step
    else fault_step

  // Suite-level invariants not present in single-run cross_epic_integration.qnt
  val aux_cycle_budget_cap =
    cycleCount <= MAX_CYCLES

  val liveness_revalidation_progress =
    classification != "REVALIDATION_REQUIRED" or revalWaitTicks < REVAL_BOUND

  // Repeated N-within-N fairness (N=2): neither eligible parent may wait >= 2 allocations
  // since its last selection on ANY window (no permanent latching).
  val liveness_n_within_n_fairness =
    sincePickA < 2 and sincePickB < 2

  // Safety properties that hold without fairness assumptions on unconstrained `step`.
  val normal_safety = all {
    safety,
    aux_cycle_budget_cap,
  }

  // Reuses imported cross_epic_integration `safety` directly plus suite-level invariants
  // (requires fair scheduling for the liveness monitors).
  val m2_safety = all {
    normal_safety,
    liveness_revalidation_progress,
    liveness_n_within_n_fairness,
  }
}
