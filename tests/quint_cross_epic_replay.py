"""Runtime replay alignment for `specs/quint/cross_epic_integration.qnt` (#2648).

Drives real Python runtime APIs step by step from decoded Quint ITF traces:
- C7 (`orchestune.claim.global_reservation_rules`): atomic reserve, release,
  capacity limits (INV-01), duplicate ownership rejection (INV-02), and stale
  generation rejection (INV-03).
- C5b (`orchestune.integrator.attempt_state`): deterministic stale routing and
  validation-generation compatibility checks (INV-05, INV-08, INV-09).
- C6b (`orchestune.integrator.parent_completion`): guarded final-PR merge state
  machine under lock loss (INV-11), generation drift (INV-05/INV-08), and
  unknown merge outcome (INV-12).
- C8b (`orchestune.dispatch.queue_contracts`): shared worker budget checks
  (INV-01) and parent lifecycle state alignment.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

from orchestune.claim.global_reservation_contracts import (
    GLOBAL_RESERVATION_SCHEMA_VERSION,
    SUPPORTED_RESERVATION_PROTOCOL_GENERATION,
    GlobalReservationLedger,
    GlobalReservationOpStatus,
    GlobalReservationRecord,
    ParentParticipation,
    ReleaseConfirmation,
    ReservationRequest,
)
from orchestune.claim.global_reservation_rules import (
    evaluate_and_reserve,
    release_reservation,
)
from orchestune.dispatch.queue_contracts import SharedBudgetSnapshot
from orchestune.integrator.attempt_state import (
    CrossEpicValidationMetadata,
    PartialRecoveryAction,
    check_validation_generation_compat,
    route_stale_classification,
)
from orchestune.integrator.parent_completion import (
    FinalPrMergeRecord,
    FinalPrMergeState,
    FinalPrValidationGeneration,
    GuardedMergeContext,
    InvalidationBudget,
    advance_final_pr_merge_state,
)
from orchestune.read_dependencies.cross_epic_contracts import CrossEpicTarget
from orchestune.read_dependencies.validation import CrossEpicStaleClassification
from tests.verification_contract_test_support import require as _contract_require


def require(condition: object, detail: object = "") -> None:
    """Assert a C9-M3 cross-EPIC replay condition."""
    _contract_require("C9-M3", condition, detail)


MAX_SHARED_LAUNCHES = 8
MAX_INVALIDATIONS = 3
MAX_RETRIES = 2

_TARGET = CrossEpicTarget(repository="Saltmu/orchestune", target_ref="refs/heads/main")
_BASE_TIME = datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC)
_ISSUE_NUMBERS: dict[str, int] = {"A1": 2501, "B1": 2502, "C1": 2503}
_PARENT_NUMBERS: dict[str, int] = {"A": 2401, "B": 2402, "C": 2403}
_ISSUE_TO_EPIC: dict[str, str] = {"A1": "A", "B1": "B", "C1": "C"}
_VALID_CLASSES = frozenset(m.value for m in CrossEpicStaleClassification)


def _ts(seq: int) -> str:
    return (_BASE_TIME + timedelta(seconds=seq)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha(label: int) -> str:
    return f"{max(0, label):040x}"


def _ledger_mode(shared_mode: str) -> str:
    if shared_mode == "multi_epic":
        return "parallel"
    if shared_mode in {"serial", "migrating", "unknown"}:
        return shared_mode
    return "unknown"


def _make_initial_ledger(state: Mapping[str, Any]) -> GlobalReservationLedger:
    eligible = tuple(
        ParentParticipation(
            parent_issue_number=_PARENT_NUMBERS[epic],
            claimable=True,
            required_owner=f"owner-{epic}",
        )
        for epic in sorted(_PARENT_NUMBERS)
    )
    return GlobalReservationLedger(
        schema_version=GLOBAL_RESERVATION_SCHEMA_VERSION,
        target=_TARGET,
        mode=_ledger_mode(str(state["sharedMode"])),
        reservation_protocol_generation=SUPPORTED_RESERVATION_PROTOCOL_GENERATION,
        config_generation=max(1, int(state["configGen"])),
        participation_generation=max(1, int(state["participationGen"])),
        queue_ownership_generation=max(1, int(state["queueOwnerGen"])),
        ledger_generation=1,
        max_active_epics=max(1, int(state["maxActiveEpics"])),
        max_concurrent=max(0, int(state["maxConcurrentWorkers"])),
        pending_max_concurrent=None,
        max_launches_per_window=None,
        window_seconds=3600,
        eligible_parents=eligible,
        reservations=(),
        launch_history=(),
        updated_at=_ts(0),
    )


def _make_request(
    ledger: GlobalReservationLedger,
    issue_key: str,
    owner: str,
    *,
    seq: int,
    reservation_id: str,
    footprint: tuple[str, ...] | None = None,
    participation_gen: int | None = None,
    queue_owner_gen: int | None = None,
) -> ReservationRequest:
    epic = _ISSUE_TO_EPIC[issue_key]
    return ReservationRequest(
        reservation_id=reservation_id,
        issue_number=_ISSUE_NUMBERS[issue_key],
        parent_issue_number=_PARENT_NUMBERS[epic],
        claim_id=f"claim-{issue_key}-{seq}",
        attempt_id=f"attempt-{issue_key}-{seq}",
        owner_id=f"owner-{owner}",
        owner_kind="dispatch",
        worker_id=f"worker-{owner}",
        footprint=(
            (f"orchestune/area_{issue_key.lower()}.py",)
            if footprint is None
            else footprint
        ),
        expected_protocol_generation=ledger.reservation_protocol_generation,
        expected_config_generation=ledger.config_generation,
        expected_participation_generation=(
            ledger.participation_generation
            if participation_gen is None
            else participation_gen
        ),
        expected_queue_ownership_generation=(
            ledger.queue_ownership_generation
            if queue_owner_gen is None
            else queue_owner_gen
        ),
        requested_at=_ts(seq),
        parent_owner=f"owner-{epic}",
    )


def _check_merge_permitted_invariants(idx: int, state: Mapping[str, Any]) -> None:
    if not state["mergePermitted"]:
        return
    require(state["candidateGen"] > 0, f"state[{idx}] INV-05 candidateGen")
    require(state["validationPassed"], f"state[{idx}] INV-05 validationPassed")
    require(
        state["validatedBaseGen"] == state["mainGen"],
        f"state[{idx}] INV-05 validatedBaseGen",
    )
    require(
        state["validatedCandidateGen"] == state["candidateGen"],
        f"state[{idx}] INV-05 validatedCandidateGen",
    )
    require(
        state["validatedEvidenceGen"] == state["evidencePublishedGen"],
        f"state[{idx}] INV-05 validatedEvidenceGen",
    )
    require(not state["wwUnresolved"], f"state[{idx}] INV-06 wwUnresolved")
    require(state["expectedSetComplete"], f"state[{idx}] INV-06 expectedSetComplete")
    require(state["observedSetComplete"], f"state[{idx}] INV-06 observedSetComplete")
    require(not state["fixWritePendingEval"], f"state[{idx}] INV-06 fixWritePending")
    require(not state["mergeResultUnknown"], f"state[{idx}] INV-12 mergeResultUnknown")
    require(
        not state["mergeEvidencePending"],
        f"state[{idx}] INV-12 mergeEvidencePending",
    )


def check_trace_invariants(idx: int, state: Mapping[str, Any]) -> None:
    """Verify INV-01..INV-13 and auxiliary caps directly on one trace state."""
    cls_val = state["classification"]
    require(
        cls_val in _VALID_CLASSES,
        f"state[{idx}] classification {cls_val!r} not in CrossEpicStaleClassification",
    )
    owners: Mapping[str, str] = state["issueOwner"]
    active_count = sum(1 for owner in owners.values() if owner != "none")
    require(active_count <= state["maxConcurrentWorkers"], f"state[{idx}] INV-01")
    require(not state["concurrentMergeObserved"], f"state[{idx}] INV-04 concurrent")
    require(
        not (state["mergePermitted"] and state["mergeInFlight"]),
        f"state[{idx}] INV-04 permit+inflight",
    )
    _check_merge_permitted_invariants(idx, state)
    if state["validationPassed"]:
        require(
            state["validatedBaseGen"] == state["mainGen"],
            f"state[{idx}] INV-08 base",
        )
        require(
            state["validatedCandidateGen"] == state["candidateGen"],
            f"state[{idx}] INV-08 candidate",
        )
        require(
            state["validatedEvidenceGen"] == state["evidencePublishedGen"],
            f"state[{idx}] INV-08 evidence",
        )
    require(
        not (
            state["fixWritePendingEval"]
            and state["evidencePublishedGen"] > state["prevEvidencePublishedGen"]
        ),
        f"state[{idx}] INV-09",
    )
    if not state["queueLockHeld"]:
        require(
            state["evidencePublishedGen"] == state["prevEvidencePublishedGen"],
            f"state[{idx}] INV-11 evidence",
        )
        require(
            state["sharedLaunchCount"] == state["prevSharedLaunchCount"],
            f"state[{idx}] INV-11 launch",
        )
        require(
            state["participationGen"] == state["prevParticipationGen"],
            f"state[{idx}] INV-11 participation",
        )
        require(not state["mergePermitted"], f"state[{idx}] INV-11 mergePermitted")
    require(
        state["retryCount"] >= state["prevRetryCount"],
        f"state[{idx}] INV-13 monotonic",
    )
    require(state["retryCount"] <= MAX_RETRIES, f"state[{idx}] INV-13 cap")
    require(state["sharedLaunchCount"] <= MAX_SHARED_LAUNCHES, f"state[{idx}] launch")
    require(
        len(state["participating"]) <= state["maxActiveEpics"],
        f"state[{idx}] participation cap",
    )
    require(
        state["invalidationsUsed"] >= state["prevInvalidationsUsed"],
        f"state[{idx}] invalidation monotonic",
    )
    require(
        state["invalidationsUsed"] <= MAX_INVALIDATIONS,
        f"state[{idx}] invalidation cap",
    )
    participating = set(state["participating"])
    for epic, lifecycle in state["parentState"].items():
        if lifecycle in ("done", "quiesced"):
            require(
                epic not in participating,
                f"state[{idx}] {lifecycle} epic {epic} still participating",
            )


@dataclass(slots=True)
class CrossEpicReplayRuntime:
    """In-memory C5b/C6b/C7/C8b runtime synchronized against a Quint ITF trace."""

    ledger: GlobalReservationLedger
    active_reservations: dict[str, GlobalReservationRecord] = field(
        default_factory=dict
    )
    seq: int = 1

    def _next_seq(self) -> int:
        val = self.seq
        self.seq += 1
        return val

    def _sync_ledger_generations(self, state: Mapping[str, Any]) -> None:
        self.ledger = replace(
            self.ledger,
            mode=_ledger_mode(str(state["sharedMode"])),
            config_generation=max(1, int(state["configGen"])),
            participation_generation=max(1, int(state["participationGen"])),
            queue_ownership_generation=max(1, int(state["queueOwnerGen"])),
            max_active_epics=max(1, int(state["maxActiveEpics"])),
            max_concurrent=max(0, int(state["maxConcurrentWorkers"])),
            updated_at=_ts(self._next_seq()),
        )

    def _acquire_issue(
        self, idx: int, issue_key: str, owner: str, state: Mapping[str, Any]
    ) -> None:
        seq = self._next_seq()
        req = _make_request(
            self.ledger,
            issue_key,
            owner,
            seq=seq,
            reservation_id=f"res-{issue_key}-{seq}",
        )
        decision = evaluate_and_reserve(self.ledger, req)
        require(
            decision.ok
            and decision.ledger is not None
            and decision.reservation is not None,
            f"state[{idx}] C7 acquire {issue_key} failed: {decision.status}",
        )
        assert decision.ledger is not None and decision.reservation is not None
        self.ledger = decision.ledger
        self.active_reservations[issue_key] = decision.reservation

        # INV-02: acquiring the same issue again with a disjoint footprint must
        # fail specifically with ISSUE_ALREADY_RESERVED (not FOOTPRINT_CONFLICT).
        dup_seq = self._next_seq()
        dup = evaluate_and_reserve(
            self.ledger,
            _make_request(
                self.ledger,
                issue_key,
                owner,
                seq=dup_seq,
                reservation_id=f"res-dup-{issue_key}-{dup_seq}",
                footprint=(f"orchestune/dup_{issue_key.lower()}.py",),
            ),
        )
        require(
            not dup.ok
            and dup.status is GlobalReservationOpStatus.ISSUE_ALREADY_RESERVED,
            f"state[{idx}] INV-02 duplicate reserve accepted or wrong reason: "
            f"{dup.status}",
        )

        # INV-03: stale participation generation must be rejected.
        stale_seq = self._next_seq()
        stale = evaluate_and_reserve(
            self.ledger,
            _make_request(
                self.ledger,
                issue_key,
                owner,
                seq=stale_seq,
                reservation_id=f"res-stale-{issue_key}-{stale_seq}",
                participation_gen=self.ledger.participation_generation + 1,
            ),
        )
        require(
            not stale.ok
            and stale.status is GlobalReservationOpStatus.GENERATION_MISMATCH,
            f"state[{idx}] INV-03 stale participation gen accepted: {stale.status}",
        )

    def _release_issue(self, idx: int, issue_key: str) -> None:
        rec = self.active_reservations.pop(issue_key)
        seq = self._next_seq()
        decision = release_reservation(
            self.ledger,
            reservation_id=rec.reservation_id,
            owner_id=rec.owner_id,
            claim_id=rec.claim_id,
            attempt_id=rec.attempt_id,
            expected_reservation_generation=rec.reservation_generation,
            confirmation=ReleaseConfirmation(
                confirmed_by="replay-harness",
                confirmed_at=_ts(seq),
                reason="trace_release",
                reservation_generation=rec.reservation_generation,
            ),
            cancel_unlaunched=True,
        )
        require(
            decision.ok and decision.ledger is not None,
            f"state[{idx}] C7 release {issue_key} failed: {decision.status}",
        )
        assert decision.ledger is not None
        self.ledger = decision.ledger

    def sync_c7(
        self, idx: int, prev: Mapping[str, Any] | None, state: Mapping[str, Any]
    ) -> None:
        self._sync_ledger_generations(state)
        prev_owners: Mapping[str, str] = (
            prev["issueOwner"]
            if prev is not None
            else {k: "none" for k in _ISSUE_NUMBERS}
        )
        cur_owners: Mapping[str, str] = state["issueOwner"]
        for issue_key in sorted(_ISSUE_NUMBERS):
            old_owner = str(prev_owners[issue_key])
            new_owner = str(cur_owners[issue_key])
            if old_owner != "none" and new_owner == "none":
                if issue_key in self.active_reservations:
                    self._release_issue(idx, issue_key)
            elif old_owner == "none" and new_owner != "none":
                self._acquire_issue(idx, issue_key, new_owner, state)
        require(
            len(self.ledger.active_reservations)
            == sum(1 for v in cur_owners.values() if v != "none"),
            f"state[{idx}] C7 active reservation count mismatch",
        )
        # INV-01: when full, an extra reserve with spare parent capacity and a
        # disjoint footprint must fail specifically on global Worker slots.
        if (
            self.ledger.mode == "parallel"
            and len(self.ledger.active_reservations)
            >= self.ledger.effective_max_concurrent
        ):
            free = [k for k in sorted(_ISSUE_NUMBERS) if cur_owners[k] == "none"]
            if free:
                seq = self._next_seq()
                over_ledger = replace(
                    self.ledger,
                    max_active_epics=max(
                        self.ledger.max_active_epics,
                        len(self.ledger.active_reservations) + 1,
                    ),
                )
                extra = evaluate_and_reserve(
                    over_ledger,
                    _make_request(
                        over_ledger,
                        free[0],
                        _ISSUE_TO_EPIC[free[0]],
                        seq=seq,
                        reservation_id=f"res-over-{free[0]}-{seq}",
                        footprint=(f"orchestune/over_{free[0].lower()}.py",),
                    ),
                )
                require(
                    not extra.ok
                    and extra.status is GlobalReservationOpStatus.NO_SLOT_AVAILABLE
                    and extra.reason == "no global Worker slots available",
                    f"state[{idx}] INV-01 over-cap reserve accepted or wrong reason: "
                    f"{extra.status} ({extra.reason})",
                )

    def sync_c5b(self, idx: int, state: Mapping[str, Any]) -> None:
        cls_val = str(state["classification"])
        action = route_stale_classification(_ClassificationBox(cls_val))
        require(
            isinstance(action, PartialRecoveryAction),
            f"state[{idx}] C5b route returned non-action",
        )
        if state["validationPassed"]:
            meta = CrossEpicValidationMetadata(
                validation_generation=int(state["validatedEvidenceGen"]),
                stale_classification=cls_val,
                classification_reasons=(),
                expected_set_digest="a" * 64,
                comparison_input_digest="b" * 64,
                candidate_id=f"cand-{int(state['validatedCandidateGen'])}",
            )
            ok, reason = check_validation_generation_compat(
                meta,
                expected_generation=int(state["evidencePublishedGen"]),
                expected_candidate_id=f"cand-{int(state['candidateGen'])}",
                expected_set_digest="a" * 64,
                comparison_input_digest="b" * 64,
            )
            require(
                ok and reason is None,
                f"state[{idx}] C5b validation gen mismatch: {reason}",
            )
            drifted_ok, drifted_reason = check_validation_generation_compat(
                meta,
                expected_generation=int(state["evidencePublishedGen"]) + 1,
                expected_candidate_id=f"cand-{int(state['candidateGen'])}",
                expected_set_digest="a" * 64,
                comparison_input_digest="b" * 64,
            )
            require(
                not drifted_ok and drifted_reason == "validation_generation_mismatch",
                f"state[{idx}] INV-08 C5b drifted gen accepted: {drifted_reason}",
            )

    def sync_c6b(self, idx: int, state: Mapping[str, Any]) -> None:
        gen = FinalPrValidationGeneration(
            repo=_TARGET.repository,
            target_ref=_TARGET.target_ref,
            main_sha=_sha(int(state["mainGen"])),
            pr_head_sha=_sha(100 + int(state["candidateGen"])),
            candidate_id=f"cand-{int(state['candidateGen'])}",
            evidence_digest=_sha(200 + int(state["evidencePublishedGen"])),
            expected_set_digest="e" * 64,
            publication_generation=max(1, int(state["evidencePublishedGen"])),
            mechanism="ruleset-strict+match-head+evidence-gate",
        )
        rec = FinalPrMergeRecord(
            pr_number=2648,
            base_branch="main",
            state=FinalPrMergeState.VALIDATED,
            generation=gen,
            invalidation_budget=InvalidationBudget(
                lineage_key="pr-2648",
                count=int(state["invalidationsUsed"]),
                limit=MAX_INVALIDATIONS,
            ),
        )
        if not state["queueLockHeld"]:
            forge = MagicMock()
            held = advance_final_pr_merge_state(
                rec,
                GuardedMergeContext(
                    target_supported=True,
                    current_generation=gen,
                    expected_generation_fingerprint=gen.fingerprint(),
                    operation_id=f"op-lock-{idx}",
                    capabilities_ok=True,
                    required_checks_passed=True,
                    queue_lock_held=False,
                    evidence_generation_binding="commit_bound",
                    record_store=lambda _r: None,
                ),
                forge,
            )
            require(
                held.state is FinalPrMergeState.HELD
                and held.hold_reason == "queue_lock_lost",
                f"state[{idx}] INV-11 C6b did not hold for queue_lock_lost: "
                f"{held.state} ({held.hold_reason})",
            )
            require(
                forge.merge_pull_request.call_count == 0,
                f"state[{idx}] INV-11 C6b called merge without lock",
            )
        if state["mergePermitted"]:
            drifted_gen = replace(gen, main_sha=_sha(int(state["mainGen"]) + 1))
            forge = MagicMock()
            inv = advance_final_pr_merge_state(
                rec,
                GuardedMergeContext(
                    target_supported=True,
                    current_generation=drifted_gen,
                    expected_generation_fingerprint=gen.fingerprint(),
                    operation_id=f"op-drift-{idx}",
                    capabilities_ok=True,
                    required_checks_passed=True,
                    queue_lock_held=True,
                    evidence_generation_binding="commit_bound",
                    record_store=lambda _r: None,
                ),
                forge,
            )
            require(
                (inv.state is FinalPrMergeState.INVALIDATED and inv.hold_reason is None)
                or (
                    inv.state is FinalPrMergeState.HELD
                    and inv.hold_reason == "invalidation_budget_exhausted"
                ),
                f"state[{idx}] INV-05/08 C6b merged on drifted gen: "
                f"{inv.state} ({inv.hold_reason})",
            )
            require(
                forge.merge_pull_request.call_count == 0,
                f"state[{idx}] INV-05/08 C6b called merge on drifted gen",
            )
        if state["mergeResultUnknown"]:
            unknown_rec = replace(rec, state=FinalPrMergeState.MERGE_UNKNOWN)
            forge = MagicMock()
            res = advance_final_pr_merge_state(
                unknown_rec,
                GuardedMergeContext(
                    target_supported=True,
                    current_generation=gen,
                    expected_generation_fingerprint=gen.fingerprint(),
                    operation_id=f"op-unk-{idx}",
                    capabilities_ok=True,
                    required_checks_passed=True,
                    queue_lock_held=True,
                    reconcile_outcome="unknown",
                    record_store=lambda _r: None,
                ),
                forge,
            )
            require(
                res.state is FinalPrMergeState.MERGE_UNKNOWN,
                f"state[{idx}] INV-12 C6b left MERGE_UNKNOWN blindly: {res.state}",
            )
            require(
                forge.merge_pull_request.call_count == 0,
                f"state[{idx}] INV-12 C6b retried merge while unknown",
            )

    def sync_c8b(self, idx: int, state: Mapping[str, Any]) -> None:
        active_count = len(self.ledger.active_reservations)
        budget = SharedBudgetSnapshot(
            max_active_epics=max(1, int(state["maxActiveEpics"])),
            max_concurrent=max(0, int(state["maxConcurrentWorkers"])),
            active_worker_reservations=active_count,
        )
        ok, _reason = budget.can_allocate_worker()
        expected_ok = active_count < int(state["maxConcurrentWorkers"])
        require(
            ok is expected_ok,
            f"state[{idx}] INV-01 C8b budget mismatch: ok={ok}, expected={expected_ok}",
        )


@dataclass(frozen=True, slots=True)
class _ClassificationBox:
    primary: str


def replay_cross_epic_trace(states: Sequence[Mapping[str, Any]]) -> None:
    """Replay a decoded cross-EPIC Quint ITF trace against C5b/C6b/C7/C8b."""
    require(len(states) >= 2, "cross-EPIC trace must contain at least 2 states")
    runtime = CrossEpicReplayRuntime(ledger=_make_initial_ledger(states[0]))
    prev: Mapping[str, Any] | None = None
    for idx, state in enumerate(states):
        check_trace_invariants(idx, state)
        runtime.sync_c7(idx, prev, state)
        runtime.sync_c5b(idx, state)
        runtime.sync_c6b(idx, state)
        runtime.sync_c8b(idx, state)
        prev = state
