// C9-M2 fault-injection mutant suite for cross-EPIC integration (#2625 / EPIC #2542).
//
// Exercises all 22 required misimplementation models from #2625 and verifies that:
//   - `init_normal` satisfies every safety, auxiliary, and bounded-liveness invariant.
//   - Each `init_<fault>` yields a concrete counterexample for its target invariant.
//
// Note: Finite bounded exploration is not an exhaustive proof.
module cross_epic_integration_mutants {
  pure val MAX_WORKERS = 1
  pure val MAX_SHARED_LAUNCHES = 2
  pure val MAX_CYCLES = 2
  pure val MAX_INVALIDATIONS = 2
  pure val MAX_RETRIES = 2
  pure val REVAL_BOUND = 3

  var fault: str
  var ticks: int

  // Safety / reservation / merge state
  var activeWorkers: int
  var staleGenMutation: bool
  var crossParentGc: bool
  var heldResDropped: bool
  var concurrentMerge: bool
  var candidateGen: int
  var mainGen: int
  var evidencePublishedGen: int
  var prevEvidencePublishedGen: int
  var validatedBaseGen: int
  var validatedCandidateGen: int
  var validatedEvidenceGen: int
  var validationPassed: bool
  var expectedSetComplete: bool
  var wwUnresolved: bool
  var fixWritePendingEval: bool
  var mergePermitted: bool
  var mergeInFlight: bool
  var mergeEvidencePending: bool
  var queueLockHeld: bool
  var postLockMutation: bool
  var legacyBypass: bool

  // Budgets & liveness state
  var retryCount: int
  var prevRetryCount: int
  var invalidationsUsed: int
  var prevInvalidationsUsed: int
  var sharedLaunches: int
  var cycleCount: int
  var revalPending: bool
  var revalWaitTicks: int
  var pickCount: int
  var pickedA: bool
  var pickedB: bool

  action init_with_fault(f: str): bool = all {
    fault' = f,
    ticks' = 0,
    activeWorkers' = 0,
    staleGenMutation' = false,
    crossParentGc' = false,
    heldResDropped' = false,
    concurrentMerge' = false,
    candidateGen' = 0,
    mainGen' = 1,
    evidencePublishedGen' = 1,
    prevEvidencePublishedGen' = 1,
    validatedBaseGen' = 1,
    validatedCandidateGen' = 0,
    validatedEvidenceGen' = 1,
    validationPassed' = false,
    expectedSetComplete' = true,
    wwUnresolved' = false,
    fixWritePendingEval' = false,
    mergePermitted' = false,
    mergeInFlight' = false,
    mergeEvidencePending' = false,
    queueLockHeld' = true,
    postLockMutation' = false,
    legacyBypass' = false,
    retryCount' = 1,
    prevRetryCount' = 0,
    invalidationsUsed' = 1,
    prevInvalidationsUsed' = 0,
    sharedLaunches' = 0,
    cycleCount' = 0,
    revalPending' = true,
    revalWaitTicks' = 0,
    pickCount' = 0,
    pickedA' = false,
    pickedB' = false,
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
  action init_reset_invalidation_budget = init_with_fault("reset_invalidation_budget")
  action init_per_terminal_launch_count = init_with_fault("per_terminal_launch_count")
  action init_cycle_count_per_round = init_with_fault("cycle_count_per_round")

  action init = init_normal

  action step = {
    val nextTick = ticks + 1
    val nextRetry = if (fault == "reset_retry_on_restart") 0 else retryCount
    val nextInv = if (fault == "reset_invalidation_budget") 0 else invalidationsUsed
    val nextRevalPending =
      if (fault == "no_revalidation_progress") true else false
    val nextPickCount = pickCount + 1
    val chooseA = (fault == "unfair_same_priority") or (pickCount % 2 == 0)
    val nextLaunches =
      if (fault == "per_terminal_launch_count") sharedLaunches + 2
      else if (sharedLaunches < MAX_SHARED_LAUNCHES) sharedLaunches + 1
      else sharedLaunches
    val nextCycles =
      if (fault == "cycle_count_per_round") cycleCount + 2
      else if (cycleCount < MAX_CYCLES) cycleCount + 1
      else cycleCount
    val nextMain =
      if (fault == "skip_base_check" or fault == "promote_stale_on_restart") mainGen + 1
      else mainGen
    val nextEv =
      if (fault == "skip_evidence_gen_check" or fault == "skip_fix_write_reeval" or fault == "mutate_after_lock_loss")
        evidencePublishedGen + 1
      else evidencePublishedGen
    val nextCand = if (fault == "permit_on_request_only") 0 else 1
    all {
      fault' = fault,
      ticks' = nextTick,
      activeWorkers' =
        if (fault == "non_atomic_reservation") MAX_WORKERS + 1
        else if (activeWorkers < MAX_WORKERS) activeWorkers + 1
        else activeWorkers,
      staleGenMutation' = (fault == "stale_gen_acquire"),
      crossParentGc' = (fault == "ttl_only_release" or fault == "cross_parent_gc"),
      heldResDropped' = (fault == "count_held_as_free"),
      concurrentMerge' = (fault == "no_main_merge_exclusion"),
      candidateGen' = nextCand,
      mainGen' = nextMain,
      evidencePublishedGen' = nextEv,
      prevEvidencePublishedGen' = evidencePublishedGen,
      validatedBaseGen' = 1,
      validatedCandidateGen' = nextCand,
      validatedEvidenceGen' = 1,
      validationPassed' = (fault == "promote_stale_on_restart"),
      expectedSetComplete' = (fault != "skip_expected_set_check"),
      wwUnresolved' = (fault == "skip_ww_both_validation"),
      fixWritePendingEval' = (fault == "skip_fix_write_reeval"),
      mergePermitted' = Set(
        "skip_base_check",
        "skip_evidence_gen_check",
        "permit_on_request_only",
        "skip_expected_set_check",
        "skip_ww_both_validation",
        "merge_before_evidence_confirm"
      ).contains(fault),
      mergeInFlight' = (fault == "no_main_merge_exclusion"),
      mergeEvidencePending' = (fault == "merge_before_evidence_confirm"),
      queueLockHeld' = (fault != "mutate_after_lock_loss"),
      postLockMutation' = (fault == "mutate_after_lock_loss"),
      legacyBypass' = (fault == "legacy_client_bypass"),
      prevRetryCount' = retryCount,
      retryCount' = nextRetry,
      prevInvalidationsUsed' = invalidationsUsed,
      invalidationsUsed' = nextInv,
      sharedLaunches' = nextLaunches,
      cycleCount' = nextCycles,
      revalPending' = nextRevalPending,
      revalWaitTicks' = if (nextRevalPending) revalWaitTicks + 1 else 0,
      pickCount' = nextPickCount,
      pickedA' = (pickedA or chooseA),
      pickedB' = (pickedB or not(chooseA)),
    }
  }

  val inv01_worker_cap = activeWorkers <= MAX_WORKERS
  val inv03_generation_fencing = not(staleGenMutation)
  val inv04_exclusive_main_merge = not(concurrentMerge) and not(mergePermitted and mergeInFlight)
  val inv05_candidate_freshness =
    not(mergePermitted) or (
      candidateGen > 0
      and validatedBaseGen == mainGen
      and validatedCandidateGen == candidateGen
      and validatedEvidenceGen == evidencePublishedGen
    )
  val inv06_no_unresolved_ww_or_incomplete_evidence =
    not(mergePermitted) or (expectedSetComplete and not(wwUnresolved))
  val inv07_no_cross_parent_gc = not(crossParentGc)
  val inv08_no_stale_validation_promotion_on_restart =
    not(validationPassed) or (
      validatedBaseGen == mainGen and validatedEvidenceGen == evidencePublishedGen
    )
  val inv09_no_publish_with_unevaluated_fix_write =
    not(fixWritePendingEval and evidencePublishedGen > prevEvidencePublishedGen)
  val inv10_held_parent_reservations_not_free = not(heldResDropped)
  val inv11_no_mutation_after_queue_lock_loss =
    not(postLockMutation) and (
      queueLockHeld or evidencePublishedGen == prevEvidencePublishedGen
    )
  val inv12_no_followup_merge_while_prior_unconfirmed =
    not(mergePermitted) or not(mergeEvidencePending)
  val inv13_monotonic_retry_lineage =
    retryCount >= prevRetryCount and retryCount <= MAX_RETRIES

  val aux_legacy_client_blocked = not(legacyBypass)
  val aux_invalidation_budget_monotonic =
    invalidationsUsed >= prevInvalidationsUsed and invalidationsUsed <= MAX_INVALIDATIONS
  val aux_shared_launch_cap = sharedLaunches <= MAX_SHARED_LAUNCHES
  val aux_cycle_budget_cap = cycleCount <= MAX_CYCLES

  // Bounded liveness checks for C9-M2
  val liveness_revalidation_progress =
    not(revalPending) or revalWaitTicks < REVAL_BOUND
  val liveness_n_within_n_fairness =
    pickCount < 2 or (pickedA and pickedB)

  val safety = all {
    inv01_worker_cap,
    inv03_generation_fencing,
    inv04_exclusive_main_merge,
    inv05_candidate_freshness,
    inv06_no_unresolved_ww_or_incomplete_evidence,
    inv07_no_cross_parent_gc,
    inv08_no_stale_validation_promotion_on_restart,
    inv09_no_publish_with_unevaluated_fix_write,
    inv10_held_parent_reservations_not_free,
    inv11_no_mutation_after_queue_lock_loss,
    inv12_no_followup_merge_while_prior_unconfirmed,
    inv13_monotonic_retry_lineage,
    aux_legacy_client_blocked,
    aux_invalidation_budget_monotonic,
    aux_shared_launch_cap,
    aux_cycle_budget_cap,
    liveness_revalidation_progress,
    liveness_n_within_n_fairness,
  }
}
