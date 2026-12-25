// C9-M1 bounded state-machine model of cross-EPIC integration (#2625 / EPIC #2542).
//
// Scope: C9-M1 milestone from #2542 §3.1, §4, §6.
// Models state, normal operations, safety invariants INV-01..INV-13, auxiliary
// invariants (shared launch cap, participation cap, invalidation budget, legacy
// client blocking), and liveness assumptions/predicates.
//
// Deferred to later milestones:
//   - C9-M2: 22 fault-injection mutant models & counterexamples, temporal liveness
//            checks (revalidation progress, N-within-N fairness, finite invalidation stop).
//   - C9-M3: Python replay alignment (`tests/quint_replay.py` and existing replays).
//   - C10:   Final integrated replay including C8b.
//
// Liveness assumptions (documentary contract for C9-M2):
//   1. Runnable infrastructure transitions receive fair scheduling opportunities.
//   2. In completion scenarios, external main updates converge in finitely many steps
//      and required human decisions are eventually provided.
//   3. Required evidence, Git objects, and external services eventually become available.
//   4. Resolvable conflicts admit a passing fix or revalidation within MAX_RETRIES.
//   5. For same-priority fairness, a fixed N-element eligible set receives repeated
//      allocation opportunities at that priority tier.
//   Parent selection success itself is NOT assumed fair.
//
// Note: Bounded simulation checks finite traces only; it is not an exhaustive proof.
module cross_epic_integration {
  pure val EPICS = Set("A", "B", "C")
  pure val ISSUES = Set("A1", "B1", "C1")

  pure val MAX_SHARED_LAUNCHES = 8
  pure val MAX_INVALIDATIONS = 3
  pure val MAX_RETRIES = 2

  pure val C5A_CLASSES = Set(
    "EVIDENCE_INCOMPLETE",
    "INTEGRATION_FIX_REQUIRED",
    "REIMPLEMENTATION_REQUIRED",
    "REVALIDATION_REQUIRED",
    "REVALIDATED",
    "UNAFFECTED"
  )

  pure def epicForIssue(issue: str): str =
    if (issue == "A1") "A"
    else if (issue == "B1") "B"
    else "C"

  // Mode, limits, and fencing generations
  var sharedMode: str                // "multi_epic" | "serial" | "migrating" | "unknown"
  var maxActiveEpics: int            // 1 or 2
  var maxConcurrentWorkers: int      // 1 or 2
  var protocolGen: int
  var configGen: int
  var participationGen: int
  var prevParticipationGen: int
  var queueOwnerGen: int
  var queueLockHeld: bool
  var queueLockLost: bool

  // EPIC participation and lifecycle
  var parentState: str -> str        // "runnable" | "held" | "quiesced" | "done"
  var participating: Set[str]

  // Worker reservations and ownership
  var issueOwner: str -> str         // "none" | "A" | "B" | "C"
  var issueResGen: str -> int
  var issueParentGen: str -> int
  var issueQueueOwnerGen: str -> int
  var sharedLaunchCount: int
  var prevSharedLaunchCount: int

  // Evidence, conflict state, and C5a classification
  var mainGen: int
  var evidencePublishedGen: int
  var prevEvidencePublishedGen: int
  var expectedSetComplete: bool
  var observedSetComplete: bool
  var wwUnresolved: bool
  var classification: str            // one of C5A_CLASSES
  var fixWritePendingEval: bool

  // Candidate generation, validation, and final main merge fence
  var candidateRequested: bool
  var candidateOwner: str            // "none" | "A" | "B" | "C"
  var candidateGen: int
  var candidateBaseGen: int
  var candidateEvidenceGen: int
  var validationGen: int
  var validatedBaseGen: int
  var validatedCandidateGen: int
  var validatedEvidenceGen: int
  var validationPassed: bool
  var mergePermitted: bool
  var mergePermitOwner: str
  var mergeInFlight: bool
  var mergeInFlightOwner: str
  var mergeResultUnknown: bool
  var mergeEvidencePending: bool
  var lastAppliedMainGen: int
  var lastAppliedOwner: str

  // Budgets, retry lineage, and fairness counters
  var invalidationsUsed: int
  var prevInvalidationsUsed: int
  var retryCount: int
  var prevRetryCount: int
  var selectionCount: int
  var lastSelectedEpic: str

  // Transition-level violation witnesses (remain false in normal model;
  // used by C9-M2 fault-injection mutants to catch illegal transitions)
  var doubleOwnerObserved: bool
  var staleGenMutationObserved: bool
  var crossParentGcObserved: bool
  var heldReservationDroppedObserved: bool
  var postLockMutationObserved: bool
  var publishedUnevaluatedFixObserved: bool
  var stalePromotionObserved: bool
  var concurrentMergeObserved: bool
  var followupWhileUnconfirmedObserved: bool
  var legacyBypassObserved: bool

  pure def countActive(owners: str -> str): int =
    ISSUES.filter(i => owners.get(i) != "none").size()

  pure def countForParent(owners: str -> str, e: str): int =
    ISSUES.filter(i => owners.get(i) == e).size()

  pure def hasActiveMergeFence(
    inFlight: bool,
    resultUnknown: bool,
    evidencePending: bool
  ): bool =
    inFlight or resultUnknown or evidencePending

  // Initial state: multi-epic mode with bounded worker limit (1 or 2)
  action init = {
    nondet wCap = oneOf(Set(1, 2))
    nondet pCap = oneOf(Set(1, 2))
    all {
      sharedMode' = "multi_epic",
      maxActiveEpics' = pCap,
      maxConcurrentWorkers' = wCap,
      protocolGen' = 1,
      configGen' = 1,
      participationGen' = 1,
      prevParticipationGen' = 1,
      queueOwnerGen' = 1,
      queueLockHeld' = true,
      queueLockLost' = false,
      parentState' = Map("A" -> "runnable", "B" -> "runnable", "C" -> "runnable"),
      participating' = Set(),
      issueOwner' = Map("A1" -> "none", "B1" -> "none", "C1" -> "none"),
      issueResGen' = Map("A1" -> 0, "B1" -> 0, "C1" -> 0),
      issueParentGen' = Map("A1" -> 0, "B1" -> 0, "C1" -> 0),
      issueQueueOwnerGen' = Map("A1" -> 0, "B1" -> 0, "C1" -> 0),
      sharedLaunchCount' = 0,
      prevSharedLaunchCount' = 0,
      mainGen' = 1,
      evidencePublishedGen' = 1,
      prevEvidencePublishedGen' = 1,
      expectedSetComplete' = true,
      observedSetComplete' = true,
      wwUnresolved' = false,
      classification' = "UNAFFECTED",
      fixWritePendingEval' = false,
      candidateRequested' = false,
      candidateOwner' = "none",
      candidateGen' = 0,
      candidateBaseGen' = 0,
      candidateEvidenceGen' = 0,
      validationGen' = 0,
      validatedBaseGen' = 0,
      validatedCandidateGen' = 0,
      validatedEvidenceGen' = 0,
      validationPassed' = false,
      mergePermitted' = false,
      mergePermitOwner' = "none",
      mergeInFlight' = false,
      mergeInFlightOwner' = "none",
      mergeResultUnknown' = false,
      mergeEvidencePending' = false,
      lastAppliedMainGen' = 0,
      lastAppliedOwner' = "none",
      invalidationsUsed' = 0,
      prevInvalidationsUsed' = 0,
      retryCount' = 0,
      prevRetryCount' = 0,
      selectionCount' = 0,
      lastSelectedEpic' = "none",
      doubleOwnerObserved' = false,
      staleGenMutationObserved' = false,
      crossParentGcObserved' = false,
      heldReservationDroppedObserved' = false,
      postLockMutationObserved' = false,
      publishedUnevaluatedFixObserved' = false,
      stalePromotionObserved' = false,
      concurrentMergeObserved' = false,
      followupWhileUnconfirmedObserved' = false,
      legacyBypassObserved' = false,
    }
  }

  // Acquire a worker reservation atomically under active queue lock and caps.
  action acquire_worker = {
    nondet issue = oneOf(ISSUES)
    val e = epicForIssue(issue)
    val canJoin = participating.contains(e) or participating.size() < maxActiveEpics
    all {
      queueLockHeld,
      sharedMode == "multi_epic",
      parentState.get(e) == "runnable",
      canJoin,
      issueOwner.get(issue) == "none",
      countActive(issueOwner) < maxConcurrentWorkers,
      sharedLaunchCount < MAX_SHARED_LAUNCHES,
      participating' = participating.union(Set(e)),
      issueOwner' = issueOwner.set(issue, e),
      issueResGen' = issueResGen.set(issue, issueResGen.get(issue) + 1),
      issueParentGen' = issueParentGen.set(issue, participationGen),
      issueQueueOwnerGen' = issueQueueOwnerGen.set(issue, queueOwnerGen),
      sharedLaunchCount' = sharedLaunchCount + 1,
      prevSharedLaunchCount' = sharedLaunchCount,
      selectionCount' = selectionCount + 1,
      lastSelectedEpic' = e,
      sharedMode' = sharedMode,
      maxActiveEpics' = maxActiveEpics,
      maxConcurrentWorkers' = maxConcurrentWorkers,
      protocolGen' = protocolGen,
      configGen' = configGen,
      participationGen' = participationGen,
      prevParticipationGen' = participationGen,
      queueOwnerGen' = queueOwnerGen,
      queueLockHeld' = queueLockHeld,
      queueLockLost' = queueLockLost,
      parentState' = parentState,
      mainGen' = mainGen,
      evidencePublishedGen' = evidencePublishedGen,
      prevEvidencePublishedGen' = evidencePublishedGen,
      expectedSetComplete' = expectedSetComplete,
      observedSetComplete' = observedSetComplete,
      wwUnresolved' = wwUnresolved,
      classification' = classification,
      fixWritePendingEval' = fixWritePendingEval,
      candidateRequested' = candidateRequested,
      candidateOwner' = candidateOwner,
      candidateGen' = candidateGen,
      candidateBaseGen' = candidateBaseGen,
      candidateEvidenceGen' = candidateEvidenceGen,
      validationGen' = validationGen,
      validatedBaseGen' = validatedBaseGen,
      validatedCandidateGen' = validatedCandidateGen,
      validatedEvidenceGen' = validatedEvidenceGen,
      validationPassed' = validationPassed,
      mergePermitted' = mergePermitted,
      mergePermitOwner' = mergePermitOwner,
      mergeInFlight' = mergeInFlight,
      mergeInFlightOwner' = mergeInFlightOwner,
      mergeResultUnknown' = mergeResultUnknown,
      mergeEvidencePending' = mergeEvidencePending,
      lastAppliedMainGen' = lastAppliedMainGen,
      lastAppliedOwner' = lastAppliedOwner,
      invalidationsUsed' = invalidationsUsed,
      prevInvalidationsUsed' = prevInvalidationsUsed,
      retryCount' = retryCount,
      prevRetryCount' = prevRetryCount,
      doubleOwnerObserved' = doubleOwnerObserved,
      staleGenMutationObserved' = staleGenMutationObserved,
      crossParentGcObserved' = crossParentGcObserved,
      heldReservationDroppedObserved' = heldReservationDroppedObserved,
      postLockMutationObserved' = postLockMutationObserved,
      publishedUnevaluatedFixObserved' = publishedUnevaluatedFixObserved,
      stalePromotionObserved' = stalePromotionObserved,
      concurrentMergeObserved' = concurrentMergeObserved,
      followupWhileUnconfirmedObserved' = followupWhileUnconfirmedObserved,
      legacyBypassObserved' = legacyBypassObserved,
    }
  }

  // Release a held worker reservation owned by the matching parent.
  action release_worker = {
    nondet issue = oneOf(ISSUES)
    val e = epicForIssue(issue)
    val nextOwners = issueOwner.set(issue, "none")
    val nextParticipating =
      if (countForParent(nextOwners, e) == 0 and parentState.get(e) != "runnable")
        participating.exclude(Set(e))
      else participating
    all {
      queueLockHeld,
      issueOwner.get(issue) == e,
      issueOwner' = nextOwners,
      participating' = nextParticipating,
      sharedMode' = sharedMode,
      maxActiveEpics' = maxActiveEpics,
      maxConcurrentWorkers' = maxConcurrentWorkers,
      protocolGen' = protocolGen,
      configGen' = configGen,
      participationGen' = participationGen,
      prevParticipationGen' = participationGen,
      queueOwnerGen' = queueOwnerGen,
      queueLockHeld' = queueLockHeld,
      queueLockLost' = queueLockLost,
      parentState' = parentState,
      issueResGen' = issueResGen,
      issueParentGen' = issueParentGen,
      issueQueueOwnerGen' = issueQueueOwnerGen,
      sharedLaunchCount' = sharedLaunchCount,
      prevSharedLaunchCount' = sharedLaunchCount,
      mainGen' = mainGen,
      evidencePublishedGen' = evidencePublishedGen,
      prevEvidencePublishedGen' = evidencePublishedGen,
      expectedSetComplete' = expectedSetComplete,
      observedSetComplete' = observedSetComplete,
      wwUnresolved' = wwUnresolved,
      classification' = classification,
      fixWritePendingEval' = fixWritePendingEval,
      candidateRequested' = candidateRequested,
      candidateOwner' = candidateOwner,
      candidateGen' = candidateGen,
      candidateBaseGen' = candidateBaseGen,
      candidateEvidenceGen' = candidateEvidenceGen,
      validationGen' = validationGen,
      validatedBaseGen' = validatedBaseGen,
      validatedCandidateGen' = validatedCandidateGen,
      validatedEvidenceGen' = validatedEvidenceGen,
      validationPassed' = validationPassed,
      mergePermitted' = mergePermitted,
      mergePermitOwner' = mergePermitOwner,
      mergeInFlight' = mergeInFlight,
      mergeInFlightOwner' = mergeInFlightOwner,
      mergeResultUnknown' = mergeResultUnknown,
      mergeEvidencePending' = mergeEvidencePending,
      lastAppliedMainGen' = lastAppliedMainGen,
      lastAppliedOwner' = lastAppliedOwner,
      invalidationsUsed' = invalidationsUsed,
      prevInvalidationsUsed' = prevInvalidationsUsed,
      retryCount' = retryCount,
      prevRetryCount' = prevRetryCount,
      selectionCount' = selectionCount,
      lastSelectedEpic' = lastSelectedEpic,
      doubleOwnerObserved' = doubleOwnerObserved,
      staleGenMutationObserved' = staleGenMutationObserved,
      crossParentGcObserved' = crossParentGcObserved,
      heldReservationDroppedObserved' = heldReservationDroppedObserved,
      postLockMutationObserved' = postLockMutationObserved,
      publishedUnevaluatedFixObserved' = publishedUnevaluatedFixObserved,
      stalePromotionObserved' = stalePromotionObserved,
      concurrentMergeObserved' = concurrentMergeObserved,
      followupWhileUnconfirmedObserved' = followupWhileUnconfirmedObserved,
      legacyBypassObserved' = legacyBypassObserved,
    }
  }

  // Hold a runnable parent without dropping its active reservations (INV-10).
  action hold_parent = {
    nondet e = oneOf(EPICS)
    all {
      queueLockHeld,
      parentState.get(e) == "runnable",
      parentState' = parentState.set(e, "held"),
      sharedMode' = sharedMode,
      maxActiveEpics' = maxActiveEpics,
      maxConcurrentWorkers' = maxConcurrentWorkers,
      protocolGen' = protocolGen,
      configGen' = configGen,
      participationGen' = participationGen,
      prevParticipationGen' = participationGen,
      queueOwnerGen' = queueOwnerGen,
      queueLockHeld' = queueLockHeld,
      queueLockLost' = queueLockLost,
      participating' = participating,
      issueOwner' = issueOwner,
      issueResGen' = issueResGen,
      issueParentGen' = issueParentGen,
      issueQueueOwnerGen' = issueQueueOwnerGen,
      sharedLaunchCount' = sharedLaunchCount,
      prevSharedLaunchCount' = sharedLaunchCount,
      mainGen' = mainGen,
      evidencePublishedGen' = evidencePublishedGen,
      prevEvidencePublishedGen' = evidencePublishedGen,
      expectedSetComplete' = expectedSetComplete,
      observedSetComplete' = observedSetComplete,
      wwUnresolved' = wwUnresolved,
      classification' = classification,
      fixWritePendingEval' = fixWritePendingEval,
      candidateRequested' = candidateRequested,
      candidateOwner' = candidateOwner,
      candidateGen' = candidateGen,
      candidateBaseGen' = candidateBaseGen,
      candidateEvidenceGen' = candidateEvidenceGen,
      validationGen' = validationGen,
      validatedBaseGen' = validatedBaseGen,
      validatedCandidateGen' = validatedCandidateGen,
      validatedEvidenceGen' = validatedEvidenceGen,
      validationPassed' = validationPassed,
      mergePermitted' = mergePermitted,
      mergePermitOwner' = mergePermitOwner,
      mergeInFlight' = mergeInFlight,
      mergeInFlightOwner' = mergeInFlightOwner,
      mergeResultUnknown' = mergeResultUnknown,
      mergeEvidencePending' = mergeEvidencePending,
      lastAppliedMainGen' = lastAppliedMainGen,
      lastAppliedOwner' = lastAppliedOwner,
      invalidationsUsed' = invalidationsUsed,
      prevInvalidationsUsed' = prevInvalidationsUsed,
      retryCount' = retryCount,
      prevRetryCount' = prevRetryCount,
      selectionCount' = selectionCount,
      lastSelectedEpic' = lastSelectedEpic,
      doubleOwnerObserved' = doubleOwnerObserved,
      staleGenMutationObserved' = staleGenMutationObserved,
      crossParentGcObserved' = crossParentGcObserved,
      heldReservationDroppedObserved' = heldReservationDroppedObserved,
      postLockMutationObserved' = postLockMutationObserved,
      publishedUnevaluatedFixObserved' = publishedUnevaluatedFixObserved,
      stalePromotionObserved' = stalePromotionObserved,
      concurrentMergeObserved' = concurrentMergeObserved,
      followupWhileUnconfirmedObserved' = followupWhileUnconfirmedObserved,
      legacyBypassObserved' = legacyBypassObserved,
    }
  }

  // Quiesce a held parent only after all of its reservations are released.
  action quiesce_parent = {
    nondet e = oneOf(EPICS)
    all {
      queueLockHeld,
      parentState.get(e) == "held",
      countForParent(issueOwner, e) == 0,
      parentState' = parentState.set(e, "quiesced"),
      participating' = participating.exclude(Set(e)),
      participationGen' = participationGen + 1,
      prevParticipationGen' = participationGen,
      sharedMode' = sharedMode,
      maxActiveEpics' = maxActiveEpics,
      maxConcurrentWorkers' = maxConcurrentWorkers,
      protocolGen' = protocolGen,
      configGen' = configGen,
      queueOwnerGen' = queueOwnerGen,
      queueLockHeld' = queueLockHeld,
      queueLockLost' = queueLockLost,
      issueOwner' = issueOwner,
      issueResGen' = issueResGen,
      issueParentGen' = issueParentGen,
      issueQueueOwnerGen' = issueQueueOwnerGen,
      sharedLaunchCount' = sharedLaunchCount,
      prevSharedLaunchCount' = sharedLaunchCount,
      mainGen' = mainGen,
      evidencePublishedGen' = evidencePublishedGen,
      prevEvidencePublishedGen' = evidencePublishedGen,
      expectedSetComplete' = expectedSetComplete,
      observedSetComplete' = observedSetComplete,
      wwUnresolved' = wwUnresolved,
      classification' = classification,
      fixWritePendingEval' = fixWritePendingEval,
      candidateRequested' = candidateRequested,
      candidateOwner' = candidateOwner,
      candidateGen' = candidateGen,
      candidateBaseGen' = candidateBaseGen,
      candidateEvidenceGen' = candidateEvidenceGen,
      validationGen' = validationGen,
      validatedBaseGen' = validatedBaseGen,
      validatedCandidateGen' = validatedCandidateGen,
      validatedEvidenceGen' = validatedEvidenceGen,
      validationPassed' = validationPassed,
      mergePermitted' = mergePermitted,
      mergePermitOwner' = mergePermitOwner,
      mergeInFlight' = mergeInFlight,
      mergeInFlightOwner' = mergeInFlightOwner,
      mergeResultUnknown' = mergeResultUnknown,
      mergeEvidencePending' = mergeEvidencePending,
      lastAppliedMainGen' = lastAppliedMainGen,
      lastAppliedOwner' = lastAppliedOwner,
      invalidationsUsed' = invalidationsUsed,
      prevInvalidationsUsed' = prevInvalidationsUsed,
      retryCount' = retryCount,
      prevRetryCount' = prevRetryCount,
      selectionCount' = selectionCount,
      lastSelectedEpic' = lastSelectedEpic,
      doubleOwnerObserved' = doubleOwnerObserved,
      staleGenMutationObserved' = staleGenMutationObserved,
      crossParentGcObserved' = crossParentGcObserved,
      heldReservationDroppedObserved' = heldReservationDroppedObserved,
      postLockMutationObserved' = postLockMutationObserved,
      publishedUnevaluatedFixObserved' = publishedUnevaluatedFixObserved,
      stalePromotionObserved' = stalePromotionObserved,
      concurrentMergeObserved' = concurrentMergeObserved,
      followupWhileUnconfirmedObserved' = followupWhileUnconfirmedObserved,
      legacyBypassObserved' = legacyBypassObserved,
    }
  }

  // Record a conflict-fix write that requires re-evaluation before publishing (INV-09, INV-13).
  action record_fix_write = all {
    queueLockHeld,
    not(hasActiveMergeFence(mergeInFlight, mergeResultUnknown, mergeEvidencePending)),
    retryCount < MAX_RETRIES,
    wwUnresolved' = true,
    fixWritePendingEval' = true,
    classification' = "INTEGRATION_FIX_REQUIRED",
    prevRetryCount' = retryCount,
    retryCount' = retryCount + 1,
    validationPassed' = false,
    mergePermitted' = false,
    mergePermitOwner' = "none",
    sharedMode' = sharedMode,
    maxActiveEpics' = maxActiveEpics,
    maxConcurrentWorkers' = maxConcurrentWorkers,
    protocolGen' = protocolGen,
    configGen' = configGen,
    participationGen' = participationGen,
    prevParticipationGen' = participationGen,
    queueOwnerGen' = queueOwnerGen,
    queueLockHeld' = queueLockHeld,
    queueLockLost' = queueLockLost,
    parentState' = parentState,
    participating' = participating,
    issueOwner' = issueOwner,
    issueResGen' = issueResGen,
    issueParentGen' = issueParentGen,
    issueQueueOwnerGen' = issueQueueOwnerGen,
    sharedLaunchCount' = sharedLaunchCount,
    prevSharedLaunchCount' = sharedLaunchCount,
    mainGen' = mainGen,
    evidencePublishedGen' = evidencePublishedGen,
    prevEvidencePublishedGen' = evidencePublishedGen,
    expectedSetComplete' = expectedSetComplete,
    observedSetComplete' = observedSetComplete,
    candidateRequested' = candidateRequested,
    candidateOwner' = candidateOwner,
    candidateGen' = candidateGen,
    candidateBaseGen' = candidateBaseGen,
    candidateEvidenceGen' = candidateEvidenceGen,
    validationGen' = validationGen,
    validatedBaseGen' = validatedBaseGen,
    validatedCandidateGen' = validatedCandidateGen,
    validatedEvidenceGen' = validatedEvidenceGen,
    mergeInFlight' = mergeInFlight,
    mergeInFlightOwner' = mergeInFlightOwner,
    mergeResultUnknown' = mergeResultUnknown,
    mergeEvidencePending' = mergeEvidencePending,
    lastAppliedMainGen' = lastAppliedMainGen,
    lastAppliedOwner' = lastAppliedOwner,
    invalidationsUsed' = invalidationsUsed,
    prevInvalidationsUsed' = prevInvalidationsUsed,
    selectionCount' = selectionCount,
    lastSelectedEpic' = lastSelectedEpic,
    doubleOwnerObserved' = doubleOwnerObserved,
    staleGenMutationObserved' = staleGenMutationObserved,
    crossParentGcObserved' = crossParentGcObserved,
    heldReservationDroppedObserved' = heldReservationDroppedObserved,
    postLockMutationObserved' = postLockMutationObserved,
    publishedUnevaluatedFixObserved' = publishedUnevaluatedFixObserved,
    stalePromotionObserved' = stalePromotionObserved,
    concurrentMergeObserved' = concurrentMergeObserved,
    followupWhileUnconfirmedObserved' = followupWhileUnconfirmedObserved,
    legacyBypassObserved' = legacyBypassObserved,
  }

  // Re-evaluate a pending fix write and publish updated evidence generation.
  action reevaluate_fix_write = all {
    queueLockHeld,
    fixWritePendingEval,
    fixWritePendingEval' = false,
    wwUnresolved' = false,
    classification' = "REVALIDATED",
    evidencePublishedGen' = evidencePublishedGen + 1,
    prevEvidencePublishedGen' = evidencePublishedGen,
    expectedSetComplete' = true,
    observedSetComplete' = true,
    sharedMode' = sharedMode,
    maxActiveEpics' = maxActiveEpics,
    maxConcurrentWorkers' = maxConcurrentWorkers,
    protocolGen' = protocolGen,
    configGen' = configGen,
    participationGen' = participationGen,
    prevParticipationGen' = participationGen,
    queueOwnerGen' = queueOwnerGen,
    queueLockHeld' = queueLockHeld,
    queueLockLost' = queueLockLost,
    parentState' = parentState,
    participating' = participating,
    issueOwner' = issueOwner,
    issueResGen' = issueResGen,
    issueParentGen' = issueParentGen,
    issueQueueOwnerGen' = issueQueueOwnerGen,
    sharedLaunchCount' = sharedLaunchCount,
    prevSharedLaunchCount' = sharedLaunchCount,
    mainGen' = mainGen,
    candidateRequested' = candidateRequested,
    candidateOwner' = candidateOwner,
    candidateGen' = candidateGen,
    candidateBaseGen' = candidateBaseGen,
    candidateEvidenceGen' = candidateEvidenceGen,
    validationGen' = validationGen,
    validatedBaseGen' = validatedBaseGen,
    validatedCandidateGen' = validatedCandidateGen,
    validatedEvidenceGen' = validatedEvidenceGen,
    validationPassed' = false,
    mergePermitted' = false,
    mergePermitOwner' = "none",
    mergeInFlight' = mergeInFlight,
    mergeInFlightOwner' = mergeInFlightOwner,
    mergeResultUnknown' = mergeResultUnknown,
    mergeEvidencePending' = mergeEvidencePending,
    lastAppliedMainGen' = lastAppliedMainGen,
    lastAppliedOwner' = lastAppliedOwner,
    invalidationsUsed' = invalidationsUsed,
    prevInvalidationsUsed' = prevInvalidationsUsed,
    retryCount' = retryCount,
    prevRetryCount' = prevRetryCount,
    selectionCount' = selectionCount,
    lastSelectedEpic' = lastSelectedEpic,
    doubleOwnerObserved' = doubleOwnerObserved,
    staleGenMutationObserved' = staleGenMutationObserved,
    crossParentGcObserved' = crossParentGcObserved,
    heldReservationDroppedObserved' = heldReservationDroppedObserved,
    postLockMutationObserved' = postLockMutationObserved,
    publishedUnevaluatedFixObserved' = publishedUnevaluatedFixObserved,
    stalePromotionObserved' = stalePromotionObserved,
    concurrentMergeObserved' = concurrentMergeObserved,
    followupWhileUnconfirmedObserved' = followupWhileUnconfirmedObserved,
    legacyBypassObserved' = legacyBypassObserved,
  }

  // Request candidate generation (does NOT permit or apply merge; INV-05).
  action request_candidate = {
    nondet e = oneOf(EPICS)
    all {
      queueLockHeld,
      parentState.get(e) == "runnable",
      not(hasActiveMergeFence(mergeInFlight, mergeResultUnknown, mergeEvidencePending)),
      not(candidateRequested),
      candidateRequested' = true,
      candidateOwner' = e,
      validationPassed' = false,
      mergePermitted' = false,
      mergePermitOwner' = "none",
      sharedMode' = sharedMode,
      maxActiveEpics' = maxActiveEpics,
      maxConcurrentWorkers' = maxConcurrentWorkers,
      protocolGen' = protocolGen,
      configGen' = configGen,
      participationGen' = participationGen,
      prevParticipationGen' = participationGen,
      queueOwnerGen' = queueOwnerGen,
      queueLockHeld' = queueLockHeld,
      queueLockLost' = queueLockLost,
      parentState' = parentState,
      participating' = participating,
      issueOwner' = issueOwner,
      issueResGen' = issueResGen,
      issueParentGen' = issueParentGen,
      issueQueueOwnerGen' = issueQueueOwnerGen,
      sharedLaunchCount' = sharedLaunchCount,
      prevSharedLaunchCount' = sharedLaunchCount,
      mainGen' = mainGen,
      evidencePublishedGen' = evidencePublishedGen,
      prevEvidencePublishedGen' = evidencePublishedGen,
      expectedSetComplete' = expectedSetComplete,
      observedSetComplete' = observedSetComplete,
      wwUnresolved' = wwUnresolved,
      classification' = classification,
      fixWritePendingEval' = fixWritePendingEval,
      candidateGen' = candidateGen,
      candidateBaseGen' = candidateBaseGen,
      candidateEvidenceGen' = candidateEvidenceGen,
      validationGen' = validationGen,
      validatedBaseGen' = validatedBaseGen,
      validatedCandidateGen' = validatedCandidateGen,
      validatedEvidenceGen' = validatedEvidenceGen,
      mergeInFlight' = mergeInFlight,
      mergeInFlightOwner' = mergeInFlightOwner,
      mergeResultUnknown' = mergeResultUnknown,
      mergeEvidencePending' = mergeEvidencePending,
      lastAppliedMainGen' = lastAppliedMainGen,
      lastAppliedOwner' = lastAppliedOwner,
      invalidationsUsed' = invalidationsUsed,
      prevInvalidationsUsed' = prevInvalidationsUsed,
      retryCount' = retryCount,
      prevRetryCount' = prevRetryCount,
      selectionCount' = selectionCount,
      lastSelectedEpic' = lastSelectedEpic,
      doubleOwnerObserved' = doubleOwnerObserved,
      staleGenMutationObserved' = staleGenMutationObserved,
      crossParentGcObserved' = crossParentGcObserved,
      heldReservationDroppedObserved' = heldReservationDroppedObserved,
      postLockMutationObserved' = postLockMutationObserved,
      publishedUnevaluatedFixObserved' = publishedUnevaluatedFixObserved,
      stalePromotionObserved' = stalePromotionObserved,
      concurrentMergeObserved' = concurrentMergeObserved,
      followupWhileUnconfirmedObserved' = followupWhileUnconfirmedObserved,
      legacyBypassObserved' = legacyBypassObserved,
    }
  }

  // Generate a concrete candidate pinned to current mainGen and evidencePublishedGen.
  action generate_candidate = all {
    queueLockHeld,
    candidateRequested,
    not(hasActiveMergeFence(mergeInFlight, mergeResultUnknown, mergeEvidencePending)),
    candidateGen' = candidateGen + 1,
    candidateBaseGen' = mainGen,
    candidateEvidenceGen' = evidencePublishedGen,
    validationPassed' = false,
    mergePermitted' = false,
    mergePermitOwner' = "none",
    classification' = "REVALIDATION_REQUIRED",
    sharedMode' = sharedMode,
    maxActiveEpics' = maxActiveEpics,
    maxConcurrentWorkers' = maxConcurrentWorkers,
    protocolGen' = protocolGen,
    configGen' = configGen,
    participationGen' = participationGen,
    prevParticipationGen' = participationGen,
    queueOwnerGen' = queueOwnerGen,
    queueLockHeld' = queueLockHeld,
    queueLockLost' = queueLockLost,
    parentState' = parentState,
    participating' = participating,
    issueOwner' = issueOwner,
    issueResGen' = issueResGen,
    issueParentGen' = issueParentGen,
    issueQueueOwnerGen' = issueQueueOwnerGen,
    sharedLaunchCount' = sharedLaunchCount,
    prevSharedLaunchCount' = sharedLaunchCount,
    mainGen' = mainGen,
    evidencePublishedGen' = evidencePublishedGen,
    prevEvidencePublishedGen' = evidencePublishedGen,
    expectedSetComplete' = expectedSetComplete,
    observedSetComplete' = observedSetComplete,
    wwUnresolved' = wwUnresolved,
    fixWritePendingEval' = fixWritePendingEval,
    candidateRequested' = candidateRequested,
    candidateOwner' = candidateOwner,
    validationGen' = validationGen,
    validatedBaseGen' = validatedBaseGen,
    validatedCandidateGen' = validatedCandidateGen,
    validatedEvidenceGen' = validatedEvidenceGen,
    mergeInFlight' = mergeInFlight,
    mergeInFlightOwner' = mergeInFlightOwner,
    mergeResultUnknown' = mergeResultUnknown,
    mergeEvidencePending' = mergeEvidencePending,
    lastAppliedMainGen' = lastAppliedMainGen,
    lastAppliedOwner' = lastAppliedOwner,
    invalidationsUsed' = invalidationsUsed,
    prevInvalidationsUsed' = prevInvalidationsUsed,
    retryCount' = retryCount,
    prevRetryCount' = prevRetryCount,
    selectionCount' = selectionCount,
    lastSelectedEpic' = lastSelectedEpic,
    doubleOwnerObserved' = doubleOwnerObserved,
    staleGenMutationObserved' = staleGenMutationObserved,
    crossParentGcObserved' = crossParentGcObserved,
    heldReservationDroppedObserved' = heldReservationDroppedObserved,
    postLockMutationObserved' = postLockMutationObserved,
    publishedUnevaluatedFixObserved' = publishedUnevaluatedFixObserved,
    stalePromotionObserved' = stalePromotionObserved,
    concurrentMergeObserved' = concurrentMergeObserved,
    followupWhileUnconfirmedObserved' = followupWhileUnconfirmedObserved,
    legacyBypassObserved' = legacyBypassObserved,
  }

  // Validate the generated candidate for the exact base, candidate, and evidence gens.
  action validate_candidate = all {
    queueLockHeld,
    candidateGen > 0,
    not(hasActiveMergeFence(mergeInFlight, mergeResultUnknown, mergeEvidencePending)),
    candidateBaseGen == mainGen,
    candidateEvidenceGen == evidencePublishedGen,
    expectedSetComplete,
    observedSetComplete,
    not(wwUnresolved),
    not(fixWritePendingEval),
    validationGen' = validationGen + 1,
    validatedBaseGen' = candidateBaseGen,
    validatedCandidateGen' = candidateGen,
    validatedEvidenceGen' = candidateEvidenceGen,
    validationPassed' = true,
    classification' = "REVALIDATED",
    sharedMode' = sharedMode,
    maxActiveEpics' = maxActiveEpics,
    maxConcurrentWorkers' = maxConcurrentWorkers,
    protocolGen' = protocolGen,
    configGen' = configGen,
    participationGen' = participationGen,
    prevParticipationGen' = participationGen,
    queueOwnerGen' = queueOwnerGen,
    queueLockHeld' = queueLockHeld,
    queueLockLost' = queueLockLost,
    parentState' = parentState,
    participating' = participating,
    issueOwner' = issueOwner,
    issueResGen' = issueResGen,
    issueParentGen' = issueParentGen,
    issueQueueOwnerGen' = issueQueueOwnerGen,
    sharedLaunchCount' = sharedLaunchCount,
    prevSharedLaunchCount' = sharedLaunchCount,
    mainGen' = mainGen,
    evidencePublishedGen' = evidencePublishedGen,
    prevEvidencePublishedGen' = evidencePublishedGen,
    expectedSetComplete' = expectedSetComplete,
    observedSetComplete' = observedSetComplete,
    wwUnresolved' = wwUnresolved,
    fixWritePendingEval' = fixWritePendingEval,
    candidateRequested' = candidateRequested,
    candidateOwner' = candidateOwner,
    candidateGen' = candidateGen,
    candidateBaseGen' = candidateBaseGen,
    candidateEvidenceGen' = candidateEvidenceGen,
    mergePermitted' = mergePermitted,
    mergePermitOwner' = mergePermitOwner,
    mergeInFlight' = mergeInFlight,
    mergeInFlightOwner' = mergeInFlightOwner,
    mergeResultUnknown' = mergeResultUnknown,
    mergeEvidencePending' = mergeEvidencePending,
    lastAppliedMainGen' = lastAppliedMainGen,
    lastAppliedOwner' = lastAppliedOwner,
    invalidationsUsed' = invalidationsUsed,
    prevInvalidationsUsed' = prevInvalidationsUsed,
    retryCount' = retryCount,
    prevRetryCount' = prevRetryCount,
    selectionCount' = selectionCount,
    lastSelectedEpic' = lastSelectedEpic,
    doubleOwnerObserved' = doubleOwnerObserved,
    staleGenMutationObserved' = staleGenMutationObserved,
    crossParentGcObserved' = crossParentGcObserved,
    heldReservationDroppedObserved' = heldReservationDroppedObserved,
    postLockMutationObserved' = postLockMutationObserved,
    publishedUnevaluatedFixObserved' = publishedUnevaluatedFixObserved,
    stalePromotionObserved' = stalePromotionObserved,
    concurrentMergeObserved' = concurrentMergeObserved,
    followupWhileUnconfirmedObserved' = followupWhileUnconfirmedObserved,
    legacyBypassObserved' = legacyBypassObserved,
  }

  // Grant merge permission only when validation matches current generations and no fence is active.
  action permit_merge = all {
    queueLockHeld,
    validationPassed,
    not(mergePermitted),
    not(hasActiveMergeFence(mergeInFlight, mergeResultUnknown, mergeEvidencePending)),
    validatedBaseGen == mainGen,
    validatedCandidateGen == candidateGen,
    validatedEvidenceGen == evidencePublishedGen,
    expectedSetComplete,
    observedSetComplete,
    not(wwUnresolved),
    not(fixWritePendingEval),
    mergePermitted' = true,
    mergePermitOwner' = candidateOwner,
    sharedMode' = sharedMode,
    maxActiveEpics' = maxActiveEpics,
    maxConcurrentWorkers' = maxConcurrentWorkers,
    protocolGen' = protocolGen,
    configGen' = configGen,
    participationGen' = participationGen,
    prevParticipationGen' = participationGen,
    queueOwnerGen' = queueOwnerGen,
    queueLockHeld' = queueLockHeld,
    queueLockLost' = queueLockLost,
    parentState' = parentState,
    participating' = participating,
    issueOwner' = issueOwner,
    issueResGen' = issueResGen,
    issueParentGen' = issueParentGen,
    issueQueueOwnerGen' = issueQueueOwnerGen,
    sharedLaunchCount' = sharedLaunchCount,
    prevSharedLaunchCount' = sharedLaunchCount,
    mainGen' = mainGen,
    evidencePublishedGen' = evidencePublishedGen,
    prevEvidencePublishedGen' = evidencePublishedGen,
    expectedSetComplete' = expectedSetComplete,
    observedSetComplete' = observedSetComplete,
    wwUnresolved' = wwUnresolved,
    classification' = classification,
    fixWritePendingEval' = fixWritePendingEval,
    candidateRequested' = candidateRequested,
    candidateOwner' = candidateOwner,
    candidateGen' = candidateGen,
    candidateBaseGen' = candidateBaseGen,
    candidateEvidenceGen' = candidateEvidenceGen,
    validationGen' = validationGen,
    validatedBaseGen' = validatedBaseGen,
    validatedCandidateGen' = validatedCandidateGen,
    validatedEvidenceGen' = validatedEvidenceGen,
    validationPassed' = validationPassed,
    mergeInFlight' = mergeInFlight,
    mergeInFlightOwner' = mergeInFlightOwner,
    mergeResultUnknown' = mergeResultUnknown,
    mergeEvidencePending' = mergeEvidencePending,
    lastAppliedMainGen' = lastAppliedMainGen,
    lastAppliedOwner' = lastAppliedOwner,
    invalidationsUsed' = invalidationsUsed,
    prevInvalidationsUsed' = prevInvalidationsUsed,
    retryCount' = retryCount,
    prevRetryCount' = prevRetryCount,
    selectionCount' = selectionCount,
    lastSelectedEpic' = lastSelectedEpic,
    doubleOwnerObserved' = doubleOwnerObserved,
    staleGenMutationObserved' = staleGenMutationObserved,
    crossParentGcObserved' = crossParentGcObserved,
    heldReservationDroppedObserved' = heldReservationDroppedObserved,
    postLockMutationObserved' = postLockMutationObserved,
    publishedUnevaluatedFixObserved' = publishedUnevaluatedFixObserved,
    stalePromotionObserved' = stalePromotionObserved,
    concurrentMergeObserved' = concurrentMergeObserved,
    followupWhileUnconfirmedObserved' = followupWhileUnconfirmedObserved,
    legacyBypassObserved' = legacyBypassObserved,
  }

  // Start conditional merge into main; result may become unknown before confirmation.
  action apply_merge = {
    nondet resultKnown = oneOf(Set(true, false))
    all {
      queueLockHeld,
      mergePermitted,
      not(hasActiveMergeFence(mergeInFlight, mergeResultUnknown, mergeEvidencePending)),
      validatedBaseGen == mainGen,
      validatedCandidateGen == candidateGen,
      validatedEvidenceGen == evidencePublishedGen,
      mergePermitted' = false,
      mergePermitOwner' = "none",
      mergeInFlight' = true,
      mergeInFlightOwner' = mergePermitOwner,
      mergeResultUnknown' = not(resultKnown),
      mergeEvidencePending' = resultKnown,
      mainGen' = mainGen + 1,
      lastAppliedMainGen' = mainGen + 1,
      lastAppliedOwner' = mergePermitOwner,
      sharedMode' = sharedMode,
      maxActiveEpics' = maxActiveEpics,
      maxConcurrentWorkers' = maxConcurrentWorkers,
      protocolGen' = protocolGen,
      configGen' = configGen,
      participationGen' = participationGen,
      prevParticipationGen' = participationGen,
      queueOwnerGen' = queueOwnerGen,
      queueLockHeld' = queueLockHeld,
      queueLockLost' = queueLockLost,
      parentState' = parentState,
      participating' = participating,
      issueOwner' = issueOwner,
      issueResGen' = issueResGen,
      issueParentGen' = issueParentGen,
      issueQueueOwnerGen' = issueQueueOwnerGen,
      sharedLaunchCount' = sharedLaunchCount,
      prevSharedLaunchCount' = sharedLaunchCount,
      evidencePublishedGen' = evidencePublishedGen,
      prevEvidencePublishedGen' = evidencePublishedGen,
      expectedSetComplete' = expectedSetComplete,
      observedSetComplete' = observedSetComplete,
      wwUnresolved' = wwUnresolved,
      classification' = classification,
      fixWritePendingEval' = fixWritePendingEval,
      candidateRequested' = false,
      candidateOwner' = "none",
      candidateGen' = candidateGen,
      candidateBaseGen' = candidateBaseGen,
      candidateEvidenceGen' = candidateEvidenceGen,
      validationGen' = validationGen,
      validatedBaseGen' = validatedBaseGen,
      validatedCandidateGen' = validatedCandidateGen,
      validatedEvidenceGen' = validatedEvidenceGen,
      validationPassed' = false,
      invalidationsUsed' = invalidationsUsed,
      prevInvalidationsUsed' = prevInvalidationsUsed,
      retryCount' = retryCount,
      prevRetryCount' = prevRetryCount,
      selectionCount' = selectionCount,
      lastSelectedEpic' = lastSelectedEpic,
      doubleOwnerObserved' = doubleOwnerObserved,
      staleGenMutationObserved' = staleGenMutationObserved,
      crossParentGcObserved' = crossParentGcObserved,
      heldReservationDroppedObserved' = heldReservationDroppedObserved,
      postLockMutationObserved' = postLockMutationObserved,
      publishedUnevaluatedFixObserved' = publishedUnevaluatedFixObserved,
      stalePromotionObserved' = stalePromotionObserved,
      concurrentMergeObserved' = concurrentMergeObserved,
      followupWhileUnconfirmedObserved' = followupWhileUnconfirmedObserved,
      legacyBypassObserved' = legacyBypassObserved,
    }
  }

  // Reconcile an unknown merge outcome before evidence confirmation.
  action confirm_merge_result = all {
    mergeResultUnknown,
    mergeResultUnknown' = false,
    mergeEvidencePending' = true,
    sharedMode' = sharedMode,
    maxActiveEpics' = maxActiveEpics,
    maxConcurrentWorkers' = maxConcurrentWorkers,
    protocolGen' = protocolGen,
    configGen' = configGen,
    participationGen' = participationGen,
    prevParticipationGen' = participationGen,
    queueOwnerGen' = queueOwnerGen,
    queueLockHeld' = queueLockHeld,
    queueLockLost' = queueLockLost,
    parentState' = parentState,
    participating' = participating,
    issueOwner' = issueOwner,
    issueResGen' = issueResGen,
    issueParentGen' = issueParentGen,
    issueQueueOwnerGen' = issueQueueOwnerGen,
    sharedLaunchCount' = sharedLaunchCount,
    prevSharedLaunchCount' = sharedLaunchCount,
    mainGen' = mainGen,
    evidencePublishedGen' = evidencePublishedGen,
    prevEvidencePublishedGen' = evidencePublishedGen,
    expectedSetComplete' = expectedSetComplete,
    observedSetComplete' = observedSetComplete,
    wwUnresolved' = wwUnresolved,
    classification' = classification,
    fixWritePendingEval' = fixWritePendingEval,
    candidateRequested' = candidateRequested,
    candidateOwner' = candidateOwner,
    candidateGen' = candidateGen,
    candidateBaseGen' = candidateBaseGen,
    candidateEvidenceGen' = candidateEvidenceGen,
    validationGen' = validationGen,
    validatedBaseGen' = validatedBaseGen,
    validatedCandidateGen' = validatedCandidateGen,
    validatedEvidenceGen' = validatedEvidenceGen,
    validationPassed' = validationPassed,
    mergePermitted' = mergePermitted,
    mergePermitOwner' = mergePermitOwner,
    mergeInFlight' = mergeInFlight,
    mergeInFlightOwner' = mergeInFlightOwner,
    lastAppliedMainGen' = lastAppliedMainGen,
    lastAppliedOwner' = lastAppliedOwner,
    invalidationsUsed' = invalidationsUsed,
    prevInvalidationsUsed' = prevInvalidationsUsed,
    retryCount' = retryCount,
    prevRetryCount' = prevRetryCount,
    selectionCount' = selectionCount,
    lastSelectedEpic' = lastSelectedEpic,
    doubleOwnerObserved' = doubleOwnerObserved,
    staleGenMutationObserved' = staleGenMutationObserved,
    crossParentGcObserved' = crossParentGcObserved,
    heldReservationDroppedObserved' = heldReservationDroppedObserved,
    postLockMutationObserved' = postLockMutationObserved,
    publishedUnevaluatedFixObserved' = publishedUnevaluatedFixObserved,
    stalePromotionObserved' = stalePromotionObserved,
    concurrentMergeObserved' = concurrentMergeObserved,
    followupWhileUnconfirmedObserved' = followupWhileUnconfirmedObserved,
    legacyBypassObserved' = legacyBypassObserved,
  }

  // Finalize merge evidence and index confirmation, releasing the merge fence.
  action confirm_merge_evidence = {
    val markingDone =
      lastAppliedOwner != "none" and countForParent(issueOwner, lastAppliedOwner) == 0
    all {
      queueLockHeld,
      mergeEvidencePending,
      not(mergeResultUnknown),
      not(fixWritePendingEval),
      mergeEvidencePending' = false,
      mergeInFlight' = false,
      mergeInFlightOwner' = "none",
      evidencePublishedGen' = evidencePublishedGen + 1,
      prevEvidencePublishedGen' = evidencePublishedGen,
      parentState' =
        if (markingDone) parentState.set(lastAppliedOwner, "done")
        else parentState,
      participating' =
        if (markingDone) participating.exclude(Set(lastAppliedOwner))
        else participating,
      participationGen' =
        if (markingDone) participationGen + 1
        else participationGen,
      prevParticipationGen' = participationGen,
      sharedMode' = sharedMode,
      maxActiveEpics' = maxActiveEpics,
      maxConcurrentWorkers' = maxConcurrentWorkers,
      protocolGen' = protocolGen,
      configGen' = configGen,
      queueOwnerGen' = queueOwnerGen,
      queueLockHeld' = queueLockHeld,
      queueLockLost' = queueLockLost,
      issueOwner' = issueOwner,
      issueResGen' = issueResGen,
      issueParentGen' = issueParentGen,
      issueQueueOwnerGen' = issueQueueOwnerGen,
      sharedLaunchCount' = sharedLaunchCount,
      prevSharedLaunchCount' = sharedLaunchCount,
      mainGen' = mainGen,
      expectedSetComplete' = expectedSetComplete,
      observedSetComplete' = observedSetComplete,
      wwUnresolved' = wwUnresolved,
      classification' = classification,
      fixWritePendingEval' = fixWritePendingEval,
      candidateRequested' = candidateRequested,
      candidateOwner' = candidateOwner,
      candidateGen' = candidateGen,
      candidateBaseGen' = candidateBaseGen,
      candidateEvidenceGen' = candidateEvidenceGen,
      validationGen' = validationGen,
      validatedBaseGen' = validatedBaseGen,
      validatedCandidateGen' = validatedCandidateGen,
      validatedEvidenceGen' = validatedEvidenceGen,
      validationPassed' = validationPassed,
      mergePermitted' = mergePermitted,
      mergePermitOwner' = mergePermitOwner,
      mergeResultUnknown' = mergeResultUnknown,
      lastAppliedMainGen' = lastAppliedMainGen,
      lastAppliedOwner' = lastAppliedOwner,
      invalidationsUsed' = invalidationsUsed,
      prevInvalidationsUsed' = prevInvalidationsUsed,
      retryCount' = retryCount,
      prevRetryCount' = prevRetryCount,
      selectionCount' = selectionCount,
      lastSelectedEpic' = lastSelectedEpic,
      doubleOwnerObserved' = doubleOwnerObserved,
      staleGenMutationObserved' = staleGenMutationObserved,
      crossParentGcObserved' = crossParentGcObserved,
      heldReservationDroppedObserved' = heldReservationDroppedObserved,
      postLockMutationObserved' =
        (postLockMutationObserved or not(queueLockHeld)),
      publishedUnevaluatedFixObserved' =
        (publishedUnevaluatedFixObserved or fixWritePendingEval),
      stalePromotionObserved' = stalePromotionObserved,
      concurrentMergeObserved' = concurrentMergeObserved,
      followupWhileUnconfirmedObserved' = followupWhileUnconfirmedObserved,
      legacyBypassObserved' = legacyBypassObserved,
    }
  }

  // External main advance invalidates existing validation & consumes invalidation budget.
  action external_main_update = all {
    invalidationsUsed < MAX_INVALIDATIONS,
    mainGen' = mainGen + 1,
    validationPassed' = false,
    mergePermitted' = false,
    mergePermitOwner' = "none",
    prevInvalidationsUsed' = invalidationsUsed,
    invalidationsUsed' = invalidationsUsed + 1,
    sharedMode' = sharedMode,
    maxActiveEpics' = maxActiveEpics,
    maxConcurrentWorkers' = maxConcurrentWorkers,
    protocolGen' = protocolGen,
    configGen' = configGen,
    participationGen' = participationGen,
    prevParticipationGen' = participationGen,
    queueOwnerGen' = queueOwnerGen,
    queueLockHeld' = queueLockHeld,
    queueLockLost' = queueLockLost,
    parentState' = parentState,
    participating' = participating,
    issueOwner' = issueOwner,
    issueResGen' = issueResGen,
    issueParentGen' = issueParentGen,
    issueQueueOwnerGen' = issueQueueOwnerGen,
    sharedLaunchCount' = sharedLaunchCount,
    prevSharedLaunchCount' = sharedLaunchCount,
    evidencePublishedGen' = evidencePublishedGen,
    prevEvidencePublishedGen' = evidencePublishedGen,
    expectedSetComplete' = expectedSetComplete,
    observedSetComplete' = observedSetComplete,
    wwUnresolved' = wwUnresolved,
    classification' = classification,
    fixWritePendingEval' = fixWritePendingEval,
    candidateRequested' = candidateRequested,
    candidateOwner' = candidateOwner,
    candidateGen' = candidateGen,
    candidateBaseGen' = candidateBaseGen,
    candidateEvidenceGen' = candidateEvidenceGen,
    validationGen' = validationGen,
    validatedBaseGen' = validatedBaseGen,
    validatedCandidateGen' = validatedCandidateGen,
    validatedEvidenceGen' = validatedEvidenceGen,
    mergeInFlight' = mergeInFlight,
    mergeInFlightOwner' = mergeInFlightOwner,
    mergeResultUnknown' = mergeResultUnknown,
    mergeEvidencePending' = mergeEvidencePending,
    lastAppliedMainGen' = lastAppliedMainGen,
    lastAppliedOwner' = lastAppliedOwner,
    retryCount' = retryCount,
    prevRetryCount' = prevRetryCount,
    selectionCount' = selectionCount,
    lastSelectedEpic' = lastSelectedEpic,
    doubleOwnerObserved' = doubleOwnerObserved,
    staleGenMutationObserved' = staleGenMutationObserved,
    crossParentGcObserved' = crossParentGcObserved,
    heldReservationDroppedObserved' = heldReservationDroppedObserved,
    postLockMutationObserved' = postLockMutationObserved,
    publishedUnevaluatedFixObserved' = publishedUnevaluatedFixObserved,
    stalePromotionObserved' = stalePromotionObserved,
    concurrentMergeObserved' = concurrentMergeObserved,
    followupWhileUnconfirmedObserved' = followupWhileUnconfirmedObserved,
    legacyBypassObserved' = legacyBypassObserved,
  }

  // Queue lock loss prevents subsequent launches, integrations, and merge requests (INV-11).
  action lose_queue_lock = all {
    queueLockHeld,
    queueLockHeld' = false,
    queueLockLost' = true,
    queueOwnerGen' = queueOwnerGen + 1,
    sharedMode' = sharedMode,
    maxActiveEpics' = maxActiveEpics,
    maxConcurrentWorkers' = maxConcurrentWorkers,
    protocolGen' = protocolGen,
    configGen' = configGen,
    participationGen' = participationGen,
    prevParticipationGen' = participationGen,
    parentState' = parentState,
    participating' = participating,
    issueOwner' = issueOwner,
    issueResGen' = issueResGen,
    issueParentGen' = issueParentGen,
    issueQueueOwnerGen' = issueQueueOwnerGen,
    sharedLaunchCount' = sharedLaunchCount,
    prevSharedLaunchCount' = sharedLaunchCount,
    mainGen' = mainGen,
    evidencePublishedGen' = evidencePublishedGen,
    prevEvidencePublishedGen' = evidencePublishedGen,
    expectedSetComplete' = expectedSetComplete,
    observedSetComplete' = observedSetComplete,
    wwUnresolved' = wwUnresolved,
    classification' = classification,
    fixWritePendingEval' = fixWritePendingEval,
    candidateRequested' = candidateRequested,
    candidateOwner' = candidateOwner,
    candidateGen' = candidateGen,
    candidateBaseGen' = candidateBaseGen,
    candidateEvidenceGen' = candidateEvidenceGen,
    validationGen' = validationGen,
    validatedBaseGen' = validatedBaseGen,
    validatedCandidateGen' = validatedCandidateGen,
    validatedEvidenceGen' = validatedEvidenceGen,
    validationPassed' = validationPassed,
    mergePermitted' = false,
    mergePermitOwner' = "none",
    mergeInFlight' = mergeInFlight,
    mergeInFlightOwner' = mergeInFlightOwner,
    mergeResultUnknown' = mergeResultUnknown,
    mergeEvidencePending' = mergeEvidencePending,
    lastAppliedMainGen' = lastAppliedMainGen,
    lastAppliedOwner' = lastAppliedOwner,
    invalidationsUsed' = invalidationsUsed,
    prevInvalidationsUsed' = prevInvalidationsUsed,
    retryCount' = retryCount,
    prevRetryCount' = prevRetryCount,
    selectionCount' = selectionCount,
    lastSelectedEpic' = lastSelectedEpic,
    doubleOwnerObserved' = doubleOwnerObserved,
    staleGenMutationObserved' = staleGenMutationObserved,
    crossParentGcObserved' = crossParentGcObserved,
    heldReservationDroppedObserved' = heldReservationDroppedObserved,
    postLockMutationObserved' = postLockMutationObserved,
    publishedUnevaluatedFixObserved' = publishedUnevaluatedFixObserved,
    stalePromotionObserved' = stalePromotionObserved,
    concurrentMergeObserved' = concurrentMergeObserved,
    followupWhileUnconfirmedObserved' = followupWhileUnconfirmedObserved,
    legacyBypassObserved' = legacyBypassObserved,
  }

  // Restart preserves retry lineage and invalidation budgets, and clears stale merge permits (INV-08, INV-13).
  action restart = all {
    mergePermitted' = false,
    mergePermitOwner' = "none",
    validationPassed' =
      if (validatedBaseGen == mainGen
        and validatedCandidateGen == candidateGen
        and validatedEvidenceGen == evidencePublishedGen)
      validationPassed
      else false,
    prevRetryCount' = retryCount,
    retryCount' = retryCount,
    prevInvalidationsUsed' = invalidationsUsed,
    invalidationsUsed' = invalidationsUsed,
    sharedMode' = sharedMode,
    maxActiveEpics' = maxActiveEpics,
    maxConcurrentWorkers' = maxConcurrentWorkers,
    protocolGen' = protocolGen,
    configGen' = configGen,
    participationGen' = participationGen,
    prevParticipationGen' = participationGen,
    queueOwnerGen' = queueOwnerGen,
    queueLockHeld' = queueLockHeld,
    queueLockLost' = queueLockLost,
    parentState' = parentState,
    participating' = participating,
    issueOwner' = issueOwner,
    issueResGen' = issueResGen,
    issueParentGen' = issueParentGen,
    issueQueueOwnerGen' = issueQueueOwnerGen,
    sharedLaunchCount' = sharedLaunchCount,
    prevSharedLaunchCount' = sharedLaunchCount,
    mainGen' = mainGen,
    evidencePublishedGen' = evidencePublishedGen,
    prevEvidencePublishedGen' = evidencePublishedGen,
    expectedSetComplete' = expectedSetComplete,
    observedSetComplete' = observedSetComplete,
    wwUnresolved' = wwUnresolved,
    classification' = classification,
    fixWritePendingEval' = fixWritePendingEval,
    candidateRequested' = candidateRequested,
    candidateOwner' = candidateOwner,
    candidateGen' = candidateGen,
    candidateBaseGen' = candidateBaseGen,
    candidateEvidenceGen' = candidateEvidenceGen,
    validationGen' = validationGen,
    validatedBaseGen' = validatedBaseGen,
    validatedCandidateGen' = validatedCandidateGen,
    validatedEvidenceGen' = validatedEvidenceGen,
    mergeInFlight' = mergeInFlight,
    mergeInFlightOwner' = mergeInFlightOwner,
    mergeResultUnknown' = mergeResultUnknown,
    mergeEvidencePending' = mergeEvidencePending,
    lastAppliedMainGen' = lastAppliedMainGen,
    lastAppliedOwner' = lastAppliedOwner,
    selectionCount' = selectionCount,
    lastSelectedEpic' = lastSelectedEpic,
    doubleOwnerObserved' = doubleOwnerObserved,
    staleGenMutationObserved' = staleGenMutationObserved,
    crossParentGcObserved' = crossParentGcObserved,
    heldReservationDroppedObserved' = heldReservationDroppedObserved,
    postLockMutationObserved' = postLockMutationObserved,
    publishedUnevaluatedFixObserved' = publishedUnevaluatedFixObserved,
    stalePromotionObserved' = stalePromotionObserved,
    concurrentMergeObserved' = concurrentMergeObserved,
    followupWhileUnconfirmedObserved' = followupWhileUnconfirmedObserved,
    legacyBypassObserved' = legacyBypassObserved,
  }

  // Legacy client attempt is rejected while multi_epic mode is active.
  action legacy_client_rejected = all {
    sharedMode == "multi_epic",
    sharedMode' = sharedMode,
    maxActiveEpics' = maxActiveEpics,
    maxConcurrentWorkers' = maxConcurrentWorkers,
    protocolGen' = protocolGen,
    configGen' = configGen,
    participationGen' = participationGen,
    prevParticipationGen' = participationGen,
    queueOwnerGen' = queueOwnerGen,
    queueLockHeld' = queueLockHeld,
    queueLockLost' = queueLockLost,
    parentState' = parentState,
    participating' = participating,
    issueOwner' = issueOwner,
    issueResGen' = issueResGen,
    issueParentGen' = issueParentGen,
    issueQueueOwnerGen' = issueQueueOwnerGen,
    sharedLaunchCount' = sharedLaunchCount,
    prevSharedLaunchCount' = sharedLaunchCount,
    mainGen' = mainGen,
    evidencePublishedGen' = evidencePublishedGen,
    prevEvidencePublishedGen' = evidencePublishedGen,
    expectedSetComplete' = expectedSetComplete,
    observedSetComplete' = observedSetComplete,
    wwUnresolved' = wwUnresolved,
    classification' = classification,
    fixWritePendingEval' = fixWritePendingEval,
    candidateRequested' = candidateRequested,
    candidateOwner' = candidateOwner,
    candidateGen' = candidateGen,
    candidateBaseGen' = candidateBaseGen,
    candidateEvidenceGen' = candidateEvidenceGen,
    validationGen' = validationGen,
    validatedBaseGen' = validatedBaseGen,
    validatedCandidateGen' = validatedCandidateGen,
    validatedEvidenceGen' = validatedEvidenceGen,
    validationPassed' = validationPassed,
    mergePermitted' = mergePermitted,
    mergePermitOwner' = mergePermitOwner,
    mergeInFlight' = mergeInFlight,
    mergeInFlightOwner' = mergeInFlightOwner,
    mergeResultUnknown' = mergeResultUnknown,
    mergeEvidencePending' = mergeEvidencePending,
    lastAppliedMainGen' = lastAppliedMainGen,
    lastAppliedOwner' = lastAppliedOwner,
    invalidationsUsed' = invalidationsUsed,
    prevInvalidationsUsed' = prevInvalidationsUsed,
    retryCount' = retryCount,
    prevRetryCount' = prevRetryCount,
    selectionCount' = selectionCount,
    lastSelectedEpic' = lastSelectedEpic,
    doubleOwnerObserved' = doubleOwnerObserved,
    staleGenMutationObserved' = staleGenMutationObserved,
    crossParentGcObserved' = crossParentGcObserved,
    heldReservationDroppedObserved' = heldReservationDroppedObserved,
    postLockMutationObserved' = postLockMutationObserved,
    publishedUnevaluatedFixObserved' = publishedUnevaluatedFixObserved,
    stalePromotionObserved' = stalePromotionObserved,
    concurrentMergeObserved' = concurrentMergeObserved,
    followupWhileUnconfirmedObserved' = followupWhileUnconfirmedObserved,
    legacyBypassObserved' = legacyBypassObserved,
  }

  action step = any {
    acquire_worker,
    release_worker,
    hold_parent,
    quiesce_parent,
    record_fix_write,
    reevaluate_fix_write,
    request_candidate,
    generate_candidate,
    validate_candidate,
    permit_merge,
    apply_merge,
    confirm_merge_result,
    confirm_merge_evidence,
    external_main_update,
    lose_queue_lock,
    restart,
    legacy_client_rejected,
  }

  // ---- Safety invariants (INV-01..INV-13) ----

  val inv01_worker_cap =
    countActive(issueOwner) <= maxConcurrentWorkers

  val inv02_unique_issue_owner =
    not(doubleOwnerObserved)

  val inv03_generation_fencing =
    not(staleGenMutationObserved)

  val inv04_exclusive_main_merge =
    not(concurrentMergeObserved) and not(mergePermitted and mergeInFlight)

  val inv05_candidate_freshness =
    not(mergePermitted) or (
      candidateGen > 0
      and validationPassed
      and validatedBaseGen == mainGen
      and validatedCandidateGen == candidateGen
      and validatedEvidenceGen == evidencePublishedGen
    )

  val inv06_no_unresolved_ww_or_incomplete_evidence =
    not(mergePermitted) or (
      not(wwUnresolved)
      and expectedSetComplete
      and observedSetComplete
      and not(fixWritePendingEval)
    )

  val inv07_no_cross_parent_gc =
    not(crossParentGcObserved)

  val inv08_no_stale_validation_promotion_on_restart =
    not(stalePromotionObserved) and (
      not(validationPassed) or (
        validatedBaseGen == mainGen
        and validatedCandidateGen == candidateGen
        and validatedEvidenceGen == evidencePublishedGen
      )
    )

  val inv09_no_publish_with_unevaluated_fix_write =
    not(publishedUnevaluatedFixObserved)
    and not(fixWritePendingEval and evidencePublishedGen > prevEvidencePublishedGen)

  val inv10_held_parent_reservations_not_free =
    not(heldReservationDroppedObserved)

  val inv11_no_mutation_after_queue_lock_loss =
    not(postLockMutationObserved) and (
      queueLockHeld or (
        evidencePublishedGen == prevEvidencePublishedGen
        and sharedLaunchCount == prevSharedLaunchCount
        and participationGen == prevParticipationGen
        and not(mergePermitted)
      )
    )

  val inv12_no_followup_merge_while_prior_unconfirmed =
    not(followupWhileUnconfirmedObserved) and (
      not(mergePermitted) or (not(mergeResultUnknown) and not(mergeEvidencePending))
    )

  val inv13_monotonic_retry_lineage =
    retryCount >= prevRetryCount and retryCount <= MAX_RETRIES

  // ---- Auxiliary safety invariants ----

  val aux_shared_launch_cap =
    sharedLaunchCount <= MAX_SHARED_LAUNCHES

  val aux_parent_participation_cap =
    participating.size() <= maxActiveEpics

  val aux_invalidation_budget_monotonic =
    invalidationsUsed >= prevInvalidationsUsed and invalidationsUsed <= MAX_INVALIDATIONS

  val aux_legacy_client_blocked =
    not(legacyBypassObserved)

  val aux_done_or_quiesced_not_participating =
    EPICS.forall(e =>
      (parentState.get(e) != "done" and parentState.get(e) != "quiesced")
      or not(participating.contains(e))
    )

  // ---- Progress / liveness helper predicates (for C9-M2 temporal checks) ----

  val progress_ab_done =
    parentState.get("A") == "done" and parentState.get("B") == "done"

  val progress_independent_c_active =
    parentState.get("A") == "quiesced"
    and parentState.get("B") == "quiesced"
    and (issueOwner.get("C1") == "C" or parentState.get("C") == "done")

  val progress_merge_reconciled =
    not(mergeResultUnknown) and not(mergeEvidencePending)

  val safety = all {
    inv01_worker_cap,
    inv02_unique_issue_owner,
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
    aux_shared_launch_cap,
    aux_parent_participation_cap,
    aux_invalidation_budget_monotonic,
    aux_legacy_client_blocked,
    aux_done_or_quiesced_not_participating,
  }
}
