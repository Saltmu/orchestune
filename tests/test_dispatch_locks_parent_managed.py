"""#2691: parent-scoped managed internal evidence for external-lock exclusion."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from typing import Any

import pytest

from orchestune.branch_naming import build_task_branch_name
from orchestune.claim.distributed_footprint import (
    ActiveOccupancy,
    DistributedOccupancySnapshot,
    OccupancySource,
)
from orchestune.dispatch.locks import (
    KIND_BRANCH_DIFF_UNKNOWN,
    KIND_PR_FILES_TRUNCATED,
    KIND_REMOTE_LEASE,
    render_external_lock_notice,
    scan_external_locks,
)
from orchestune.dispatch.parent_lock_evidence import (
    collect_parent_managed_lock_evidence,
)
from orchestune.dispatch.phase.rebase import _decide_external_lock_sync
from orchestune.integrator.attempt_state import (
    RemoteCiAttemptStateV1,
    format_remote_ci_state_marker,
)
from orchestune.ledger.run_state import RunState
from orchestune.lock_contracts import (
    KIND_BRANCH,
    KIND_PR,
    MANAGED_REF_KIND_INTEGRATION_TEMP,
    MANAGED_REF_KIND_PARENT_FINAL,
    MANAGED_REF_KIND_SIBLING_TASK,
    ExternalLockConflict,
    ParentManagedLockEvidence,
    ParentManagedRefEvidence,
)
from orchestune.models import IssueRecord, PrRecord
from orchestune.review.semantic_records import (
    ChildSourceRef,
    IntegrationAttemptIdentity,
    SemanticFixResultV1,
    SemanticOperationKind,
    SemanticOperationStatus,
    SemanticReviewPhase,
    SemanticReviewStateV1,
    format_semantic_fix_result_marker,
    format_semantic_review_state_marker,
    semantic_fix_output_branch,
)
from tests.dispatch_io_ports_support import FakeGitBranchPort
from tests.dispatch_lock_test_support import LockDependencyTestView
from tests.dispatch_test_support import make_test_task as _task

# Live #2542 evidence fixtures recorded on 2026-12-29.
REPO_ID = "Saltmu/orchestune"
PARENT_2542 = 2542
PARENT_2542_BRANCH = f"parent/issue-{PARENT_2542}"
PARENT_2542_SHA = "651db1440ba85f8de321f7cc4f5905080f753947"
BASE_2542_SHA = "ed63acf5382f13254705bc5814034b57799ea087"
SIB_2674_SHA = "8e2b74d35015fb9bdd3c497eb9c9c42d8de02f41"
SIB_2678_SHA = "8226f19273bd549149be199d0bae01c292605005"
ATTEMPT_2690_INITIAL_SHA = "e1403c9e1e8b97c9a7950be43250a141197d2cc2"
FIX_R1_OUTPUT_SHA = "e47acc128a6fbfc8c8a7a1343045b3f9bc31967e"
FIX_R2_OUTPUT_SHA = "22057ce8d824d18a6e87be48071594e9b3bf5277"
DRIFTED_SHA = "f" * 40

SIB_2674_BRANCH = build_task_branch_name(2674, "fix2542-release")
SIB_2678_BRANCH = build_task_branch_name(2678, "fix2542-git")
ATTEMPT_2690 = IntegrationAttemptIdentity.create(
    PARENT_2542,
    BASE_2542_SHA,
    (
        ChildSourceRef(2674, "fix2542-release", SIB_2674_SHA),
        ChildSourceRef(2678, "fix2542-git", SIB_2678_SHA),
    ),
)
TEMP_2690_BRANCH = ATTEMPT_2690.temp_branch
FIX_R1_OP = f"{ATTEMPT_2690.attempt_id[:12]}-g0-r1-fix-0"
FIX_R2_OP = f"{ATTEMPT_2690.attempt_id[:12]}-g0-r2-fix-0"
FIX_R1_BRANCH = semantic_fix_output_branch(FIX_R1_OP)
FIX_R2_BRANCH = semantic_fix_output_branch(FIX_R2_OP)

FOOTPRINT_2675 = (
    "docs/plans/c6a-merge-queue-feasibility-2620.md",
    "orchestune/forge/pr_merge_state.py",
    "tests/e2e/test_c6a_merge_queue.py",
    "tests/test_c6a_capability_verdict.py",
)
FOOTPRINT_2676 = (
    "orchestune/forge/prs.py",
    "orchestune/integrator/parent_branch_state.py",
)
FOOTPRINT_2679 = (
    "orchestune/claim/global_reservation.py",
    "orchestune/claim/next_selection.py",
)
ALL_2542_FILES = FOOTPRINT_2675 + FOOTPRINT_2676 + FOOTPRINT_2679


def _pr(number: int, head: str, files: tuple[str, ...] = (), **kw: Any) -> PrRecord:
    defaults: dict[str, Any] = {
        "base_ref": PARENT_2542_BRANCH,
        "is_cross_repository": False,
    }
    defaults.update(kw)
    return PrRecord(number, head, files, **defaults)


def _ev(parent: int, ref: str, kind: str, sha: str, **kw) -> ParentManagedRefEvidence:
    return ParentManagedRefEvidence(REPO_ID, parent, ref, kind, sha, **kw)


def _diag_pairs(ev: ParentManagedLockEvidence) -> set[tuple[str, str]]:
    return {(d.target, d.reason) for d in ev.diagnostics}


def _collect(
    forge: Any,
    *,
    tasks: Any = (),
    prs: Any = (),
    shas: dict[str, str] | None = None,
) -> ParentManagedLockEvidence:
    sha_map = shas or {}
    return collect_parent_managed_lock_evidence(
        tasks, prs, list(sha_map), sha_map, forge, parent_issue_number=PARENT_2542
    )


def _bot_comment(body: str) -> dict[str, Any]:
    return {"author": {"login": "bot"}, "body": body}


def make_2542_tasks():
    """Return tasks reproducing the live #2542 state (2 closed + 5 open)."""
    specs = [
        (2674, "fix2542-release", FOOTPRINT_2679, (), ("status:done",), "CLOSED"),
        (2678, "fix2542-git", FOOTPRINT_2675, (), ("status:done",), "CLOSED"),
        (
            2675,
            "fix2542-cap",
            FOOTPRINT_2675,
            (),
            ("status:blocked", "status:external-lock"),
            "OPEN",
        ),
        (
            2676,
            "fix2542-merge",
            FOOTPRINT_2676,
            (),
            ("status:blocked", "status:external-lock"),
            "OPEN",
        ),
        (
            2679,
            "fix2542-race",
            FOOTPRINT_2679,
            (),
            ("status:queued", "status:external-lock"),
            "OPEN",
        ),
        (
            2677,
            "fix2542-close",
            FOOTPRINT_2676,
            ("fix2542-merge",),
            ("status:blocked", "status:external-lock"),
            "OPEN",
        ),
        (
            2680,
            "fix2542-audit",
            FOOTPRINT_2675,
            ("fix2542-cap", "fix2542-merge", "fix2542-close", "fix2542-race"),
            ("status:blocked", "status:external-lock"),
            "OPEN",
        ),
    ]
    return [
        _task(
            num,
            subtask_id=sid,
            parent_number=PARENT_2542,
            footprint=fp,
            depends_on=deps,
            status_labels=lbls,
            issue_state=st,
        )
        for num, sid, fp, deps, lbls, st in specs
    ]


def make_2690_trusted_comments(*, author: str = "bot"):
    """Build trusted PR #2690 comments matching the real 2026-12-29 history."""
    remote_ci = RemoteCiAttemptStateV1(
        ATTEMPT_2690.attempt_id,
        PARENT_2542,
        2690,
        BASE_2542_SHA,
        ATTEMPT_2690_INITIAL_SHA,
        ATTEMPT_2690.child_sources,
        "2026-12-29T05:03:47+00:00",
    )
    state_r1 = SemanticReviewStateV1(
        attempt_id=ATTEMPT_2690.attempt_id,
        parent_issue_number=PARENT_2542,
        pr_number=2690,
        phase=SemanticReviewPhase.CI_VERIFICATION,
        round=1,
        head_sha=FIX_R1_OUTPUT_SHA,
        base_sha=BASE_2542_SHA,
        child_sources=ATTEMPT_2690.child_sources,
        operation_id=FIX_R1_OP,
        fix_input_sha=ATTEMPT_2690_INITIAL_SHA,
        fix_output_sha=FIX_R1_OUTPUT_SHA,
        state_revision=1,
    )
    fix_r1 = SemanticFixResultV1(
        ATTEMPT_2690.attempt_id,
        FIX_R1_OP,
        ATTEMPT_2690_INITIAL_SHA,
        FIX_R1_OUTPUT_SHA,
        101,
        "completed",
    )
    fix_r2 = SemanticFixResultV1(
        ATTEMPT_2690.attempt_id,
        FIX_R2_OP,
        FIX_R1_OUTPUT_SHA,
        FIX_R2_OUTPUT_SHA,
        None,
        "completed",
    )
    state_final = replace(
        state_r1,
        phase=SemanticReviewPhase.INVALIDATED,
        round=2,
        operation_id=FIX_R2_OP,
        fix_input_sha=FIX_R1_OUTPUT_SHA,
        fix_output_sha=None,
        state_revision=2,
    )
    bodies = [
        format_remote_ci_state_marker(remote_ci),
        format_semantic_review_state_marker(state_r1),
        format_semantic_fix_result_marker(fix_r1),
        format_semantic_fix_result_marker(fix_r2),
        format_semantic_review_state_marker(state_final),
    ]
    return [{"author": {"login": author}, "body": b} for b in bodies]


def build_2542_cycle_scenario(fake_forge, scenario: str):
    """Build (tasks, open_prs, branch_port) for the #2542 cycle scenarios."""
    fake_forge.get_authenticated_user.return_value = "bot"
    is_open = scenario == "open_2673_and_semantic_fix"
    pr_2690_sha = FIX_R1_OUTPUT_SHA if is_open else FIX_R2_OUTPUT_SHA
    pr_2690 = _pr(
        2690,
        TEMP_2690_BRANCH,
        state="OPEN" if is_open else "MERGED",
        head_sha=pr_2690_sha,
    )
    fake_forge.list_prs.side_effect = (
        lambda state="open", head=None, **kw: [pr_2690]
        if head == TEMP_2690_BRANCH or state in {"all", "closed"}
        else []
    )
    fake_forge.list_pr_comments.side_effect = (
        lambda num: make_2690_trusted_comments() if num == 2690 else []
    )
    merged_map = {
        (SIB_2674_BRANCH, PARENT_2542_BRANCH): SIB_2674_SHA,
        (SIB_2678_BRANCH, PARENT_2542_BRANCH): SIB_2678_SHA,
        (TEMP_2690_BRANCH, PARENT_2542_BRANCH): pr_2690_sha,
    }
    fake_forge.get_current_branch_tip_sha_if_merged_into.side_effect = (
        lambda branch, base: merged_map.get((branch, base))
    )
    pr_2673 = _pr(
        2673,
        PARENT_2542_BRANCH,
        ALL_2542_FILES,
        base_ref="main",
        head_sha=PARENT_2542_SHA,
    )
    if is_open:
        open_prs = [pr_2673, pr_2690]
        ref_shas = {
            f"origin/{PARENT_2542_BRANCH}": PARENT_2542_SHA,
            f"origin/{TEMP_2690_BRANCH}": FIX_R1_OUTPUT_SHA,
            f"origin/{FIX_R1_BRANCH}": FIX_R1_OUTPUT_SHA,
            f"origin/{FIX_R2_BRANCH}": FIX_R2_OUTPUT_SHA,
        }
    else:
        open_prs = []
        ref_shas = {
            f"origin/{PARENT_2542_BRANCH}": PARENT_2542_SHA,
            f"origin/{TEMP_2690_BRANCH}": FIX_R2_OUTPUT_SHA,
            f"origin/{SIB_2674_BRANCH}": SIB_2674_SHA,
            f"origin/{SIB_2678_BRANCH}": SIB_2678_SHA,
        }
    branches = list(ref_shas)
    port = FakeGitBranchPort(
        remote_branches=branches,
        changed_files={(b, "origin/main"): list(ALL_2542_FILES) for b in branches},
        ref_shas=ref_shas,
    )
    return make_2542_tasks(), open_prs, port


def _make_evidence(
    *items: ParentManagedRefEvidence, observed_ref_shas=None
) -> ParentManagedLockEvidence:
    refs = {
        (e.repository_id, e.parent_issue_number, e.ref_name): e
        for e in items
        if e.kind != MANAGED_REF_KIND_PARENT_FINAL
    }
    prs = {
        (e.repository_id, e.parent_issue_number, e.pr_number): e
        for e in items
        if e.pr_number is not None
    }
    return ParentManagedLockEvidence(
        REPO_ID, refs=refs, prs=prs, observed_ref_shas=observed_ref_shas or {}
    )


class TestParentManagedScanExternalLocks:
    def test_excludes_only_matching_parent_and_keeps_other_parent_locked(self):
        t_2542 = _task(
            2675,
            subtask_id="fix2542-cap",
            parent_number=PARENT_2542,
            footprint=FOOTPRINT_2675,
            status_labels=("status:queued", "status:external-lock"),
        )
        t_other = _task(
            3001,
            subtask_id="other-task",
            parent_number=3000,
            footprint=FOOTPRINT_2675,
            status_labels=("status:queued",),
        )
        ev = _make_evidence(
            _ev(
                PARENT_2542,
                TEMP_2690_BRANCH,
                MANAGED_REF_KIND_INTEGRATION_TEMP,
                FIX_R2_OUTPUT_SHA,
                attempt_id=ATTEMPT_2690.attempt_id,
                pr_number=2690,
                base_ref=PARENT_2542_BRANCH,
            ),
            _ev(
                PARENT_2542,
                PARENT_2542_BRANCH,
                MANAGED_REF_KIND_PARENT_FINAL,
                PARENT_2542_SHA,
                pr_number=2673,
                base_ref="main",
            ),
            observed_ref_shas={TEMP_2690_BRANCH: FIX_R2_OUTPUT_SHA},
        )
        pr_2673 = _pr(
            2673,
            PARENT_2542_BRANCH,
            FOOTPRINT_2675,
            base_ref="main",
            head_sha=PARENT_2542_SHA,
        )
        res = scan_external_locks(
            [t_2542, t_other],
            [(TEMP_2690_BRANCH, FOOTPRINT_2675)],
            [pr_2673],
            [],
            LockDependencyTestView.from_tasks([t_2542, t_other]),
            parent_managed_evidence=ev,
        )
        assert res.to_unlock == [t_2542] and 2675 not in res.conflicts
        assert [t.issue_number for t in res.to_lock] == [3001]
        assert {c.source for c in res.conflicts[3001]} == {TEMP_2690_BRANCH, "#2673"}

    @pytest.mark.parametrize("cross_repo", [True, None])
    @pytest.mark.parametrize("truncated", [False, True])
    def test_same_name_fork_or_unknown_repo_pr_still_locks(self, cross_repo, truncated):
        task = _task(
            2675,
            parent_number=PARENT_2542,
            footprint=FOOTPRINT_2675,
            status_labels=("status:queued",),
        )
        ev = _make_evidence(
            _ev(
                PARENT_2542,
                PARENT_2542_BRANCH,
                MANAGED_REF_KIND_PARENT_FINAL,
                PARENT_2542_SHA,
                pr_number=2673,
                base_ref="main",
            )
        )
        fork_pr = _pr(
            2673,
            PARENT_2542_BRANCH,
            () if truncated else FOOTPRINT_2675,
            base_ref="main",
            head_sha=PARENT_2542_SHA,
            is_cross_repository=cross_repo,
            is_files_truncated=truncated,
        )
        res = scan_external_locks(
            [task],
            [],
            [fork_pr],
            [],
            LockDependencyTestView.from_tasks([task]),
            parent_managed_evidence=ev,
        )
        assert [t.issue_number for t in res.to_lock] == [2675]
        assert res.conflicts[2675][0].kind == (
            KIND_PR_FILES_TRUNCATED if truncated else KIND_PR
        )

    def test_tip_update_validates_pr_and_ref_independently(self):
        task = _task(
            2675,
            parent_number=PARENT_2542,
            footprint=FOOTPRINT_2675,
            status_labels=("status:queued", "status:external-lock"),
        )
        ev_temp = _ev(
            PARENT_2542,
            TEMP_2690_BRANCH,
            MANAGED_REF_KIND_INTEGRATION_TEMP,
            FIX_R1_OUTPUT_SHA,
            attempt_id=ATTEMPT_2690.attempt_id,
            pr_number=2690,
            base_ref=PARENT_2542_BRANCH,
        )
        valid_pr = _pr(
            2690, TEMP_2690_BRANCH, FOOTPRINT_2675, head_sha=FIX_R1_OUTPUT_SHA
        )
        view = LockDependencyTestView.from_tasks([task])
        res_ref = scan_external_locks(
            [task],
            [(TEMP_2690_BRANCH, FOOTPRINT_2675)],
            [valid_pr],
            [],
            view,
            parent_managed_evidence=_make_evidence(
                ev_temp, observed_ref_shas={TEMP_2690_BRANCH: DRIFTED_SHA}
            ),
        )
        assert res_ref.to_unlock == [] and [
            (c.kind, c.source) for c in res_ref.conflicts[2675]
        ] == [(KIND_BRANCH, TEMP_2690_BRANCH)]
        res_pr = scan_external_locks(
            [task],
            [(TEMP_2690_BRANCH, FOOTPRINT_2675)],
            [replace(valid_pr, head_sha=DRIFTED_SHA)],
            [],
            view,
            parent_managed_evidence=_make_evidence(
                ev_temp, observed_ref_shas={TEMP_2690_BRANCH: FIX_R1_OUTPUT_SHA}
            ),
        )
        assert res_pr.to_unlock == [] and [
            (c.kind, c.source) for c in res_pr.conflicts[2675]
        ] == [(KIND_PR, "#2690")]

    def test_mixed_internal_and_external_leaves_only_external_and_remote_lease(self):
        task = _task(
            2675,
            parent_number=PARENT_2542,
            footprint=FOOTPRINT_2675,
            status_labels=("status:queued", "status:external-lock"),
        )
        ev = _make_evidence(
            _ev(
                PARENT_2542,
                TEMP_2690_BRANCH,
                MANAGED_REF_KIND_INTEGRATION_TEMP,
                FIX_R2_OUTPUT_SHA,
                attempt_id=ATTEMPT_2690.attempt_id,
                base_ref=PARENT_2542_BRANCH,
            ),
            _ev(
                PARENT_2542,
                PARENT_2542_BRANCH,
                MANAGED_REF_KIND_PARENT_FINAL,
                PARENT_2542_SHA,
                pr_number=2673,
                base_ref="main",
            ),
            observed_ref_shas={TEMP_2690_BRANCH: FIX_R2_OUTPUT_SHA},
        )
        occ = ActiveOccupancy(
            999,
            "interactive",
            ("orchestune/forge/pr_merge_state.py",),
            None,
            source=OccupancySource.REMOTE_LEASE,
            has_remote_backing=True,
            remote_footprint=("orchestune/forge/pr_merge_state.py",),
        )
        pr_2673 = _pr(
            2673,
            PARENT_2542_BRANCH,
            (),
            base_ref="main",
            head_sha=PARENT_2542_SHA,
            is_files_truncated=True,
        )
        ext_pr = _pr(
            9999,
            "feat/external-change",
            ("orchestune/forge/pr_merge_state.py",),
            base_ref="main",
            head_sha="b" * 40,
        )
        res = scan_external_locks(
            [task],
            [
                (TEMP_2690_BRANCH, None),
                ("feat/unknown-ext", None),
                ("feat/ext-branch", ("orchestune/forge/pr_merge_state.py",)),
            ],
            [pr_2673, ext_pr],
            [],
            LockDependencyTestView.from_tasks([task]),
            distributed_occupancies=DistributedOccupancySnapshot(occupancies=(occ,)),
            parent_managed_evidence=ev,
        )
        assert res.to_unlock == []
        assert [(c.kind, c.source) for c in res.conflicts[2675]] == [
            (KIND_BRANCH, "feat/ext-branch"),
            (KIND_PR, "#9999"),
            (KIND_BRANCH_DIFF_UNKNOWN, "feat/unknown-ext"),
            (KIND_REMOTE_LEASE, "remote-lease(#999)"),
        ]

    def test_multi_parent_simultaneous_scan_isolates_exclusions_per_parent(self):
        t_a = _task(
            2675,
            subtask_id="fix2542-cap",
            parent_number=PARENT_2542,
            footprint=FOOTPRINT_2675,
            status_labels=("status:queued", "status:external-lock"),
        )
        t_b = _task(
            3001,
            subtask_id="p3000-task",
            parent_number=3000,
            footprint=FOOTPRINT_2675,
            status_labels=("status:queued", "status:external-lock"),
        )
        branch_b, sha_b = build_task_branch_name(3002, "p3000-done"), "c" * 40
        ev = _make_evidence(
            _ev(
                PARENT_2542,
                SIB_2678_BRANCH,
                MANAGED_REF_KIND_SIBLING_TASK,
                SIB_2678_SHA,
                source_issue_number=2678,
                base_ref=PARENT_2542_BRANCH,
            ),
            _ev(
                3000,
                branch_b,
                MANAGED_REF_KIND_SIBLING_TASK,
                sha_b,
                source_issue_number=3002,
                base_ref="parent/issue-3000",
            ),
            observed_ref_shas={SIB_2678_BRANCH: SIB_2678_SHA, branch_b: sha_b},
        )
        res = scan_external_locks(
            [t_a, t_b],
            [(SIB_2678_BRANCH, FOOTPRINT_2675), (branch_b, FOOTPRINT_2675)],
            [],
            [],
            LockDependencyTestView.from_tasks([t_a, t_b]),
            parent_managed_evidence=ev,
        )
        assert res.to_unlock == []
        assert [c.source for c in res.conflicts[2675]] == [branch_b]
        assert [c.source for c in res.conflicts[3001]] == [SIB_2678_BRANCH]


class TestCollectParentManagedLockEvidence:
    def test_collector_rejects_spoof_unmerged_sibling_unmanaged_sibling_and_ambiguity(
        self, fake_forge
    ):
        fake_forge.get_authenticated_user.return_value = "bot"
        tasks = [
            _task(
                2674,
                subtask_id="fix2542-release",
                parent_number=PARENT_2542,
                footprint=FOOTPRINT_2679,
                status_labels=("status:done",),
                issue_state="CLOSED",
            ),
            _task(
                2676,
                subtask_id="fix2542-merge",
                parent_number=PARENT_2542,
                footprint=FOOTPRINT_2676,
                status_labels=("status:in-progress",),
            ),
            _task(
                2675,
                subtask_id="fix2542-cap",
                parent_number=PARENT_2542,
                footprint=FOOTPRINT_2675,
                status_labels=("status:queued",),
            ),
        ]
        spoof_fix = f"integration/semantic-fix/{ATTEMPT_2690.attempt_id[:12]}-spoofed"
        orphan_temp = f"integration/temp-parent-issue-{PARENT_2542}-deadbeef1234"
        unmanaged = build_task_branch_name(2676, "fix2542-merge")
        pr_2690 = _pr(
            2690, TEMP_2690_BRANCH, state="MERGED", head_sha=FIX_R2_OUTPUT_SHA
        )
        finals = [
            _pr(
                2673,
                PARENT_2542_BRANCH,
                FOOTPRINT_2675,
                base_ref="main",
                head_sha=PARENT_2542_SHA,
            ),
            _pr(
                2699,
                PARENT_2542_BRANCH,
                FOOTPRINT_2675,
                base_ref="main",
                head_sha=PARENT_2542_SHA,
            ),
        ]
        fake_forge.list_prs.side_effect = (
            lambda state="open", head=None, **kw: [pr_2690]
            if head == TEMP_2690_BRANCH or state in {"all", "closed"}
            else []
        )
        fake_forge.list_pr_comments.side_effect = (
            lambda num: make_2690_trusted_comments() if num == 2690 else []
        )
        fake_forge.get_current_branch_tip_sha_if_merged_into.side_effect = (
            lambda b, base: FIX_R2_OUTPUT_SHA
            if b == TEMP_2690_BRANCH and base == PARENT_2542_BRANCH
            else None
        )
        ref_shas = {
            PARENT_2542_BRANCH: PARENT_2542_SHA,
            TEMP_2690_BRANCH: FIX_R2_OUTPUT_SHA,
            orphan_temp: "d" * 40,
            FIX_R1_BRANCH: FIX_R1_OUTPUT_SHA,
            spoof_fix: "e" * 40,
            SIB_2674_BRANCH: SIB_2674_SHA,
            unmanaged: "1" * 40,
        }
        ev = collect_parent_managed_lock_evidence(
            tasks,
            finals,
            list(ref_shas),
            ref_shas,
            fake_forge,
            parent_issue_number=PARENT_2542,
        )
        assert (
            ev.ref_for(PARENT_2542, TEMP_2690_BRANCH) is not None
            and ev.ref_for(PARENT_2542, FIX_R1_BRANCH) is not None
        )
        for rejected in (spoof_fix, orphan_temp, SIB_2674_BRANCH, unmanaged):
            assert ev.ref_for(PARENT_2542, rejected) is None
        assert (
            ev.pr_for(PARENT_2542, 2673) is None
            and ev.pr_for(PARENT_2542, 2699) is None
        )
        assert {
            (spoof_fix, "unverified_owner"),
            (orphan_temp, "unverified_owner"),
            (SIB_2674_BRANCH, "unmerged_completed_sibling"),
            (unmanaged, "unmanaged_unmerged_sibling"),
            ("#2673", "ambiguous_owner"),
        } <= _diag_pairs(ev)

    def test_collector_rejects_untrusted_author_and_post_merge_tip_drift(
        self, fake_forge
    ):
        fake_forge.get_authenticated_user.return_value = "bot"
        pr_2690 = _pr(
            2690, TEMP_2690_BRANCH, state="MERGED", head_sha=FIX_R2_OUTPUT_SHA
        )
        fake_forge.list_prs.side_effect = (
            lambda state="open", head=None, **kw: [pr_2690]
            if head == TEMP_2690_BRANCH or state in {"all", "closed"}
            else []
        )
        fake_forge.list_pr_comments.return_value = make_2690_trusted_comments(
            author="attacker"
        )
        ev_bad = _collect(fake_forge, shas={TEMP_2690_BRANCH: FIX_R2_OUTPUT_SHA})
        assert ev_bad.ref_for(PARENT_2542, TEMP_2690_BRANCH) is None and (
            "#2690",
            "unverified_owner",
        ) in _diag_pairs(ev_bad)

        fake_forge.list_pr_comments.return_value = make_2690_trusted_comments(
            author="bot"
        )
        fake_forge.get_current_branch_tip_sha_if_merged_into.return_value = (
            FIX_R2_OUTPUT_SHA
        )
        ev_drift = _collect(fake_forge, shas={TEMP_2690_BRANCH: DRIFTED_SHA})
        assert ev_drift.ref_for(PARENT_2542, TEMP_2690_BRANCH) is None and (
            TEMP_2690_BRANCH,
            "head_sha_mismatch",
        ) in _diag_pairs(ev_drift)

    def test_collector_accepts_in_flight_semantic_fix_for_open_attempt(
        self, fake_forge
    ):
        fake_forge.get_authenticated_user.return_value = "bot"
        st = SemanticReviewStateV1(
            attempt_id=ATTEMPT_2690.attempt_id,
            parent_issue_number=PARENT_2542,
            pr_number=2690,
            phase=SemanticReviewPhase.FIX_IN_PROGRESS,
            round=1,
            head_sha=ATTEMPT_2690_INITIAL_SHA,
            base_sha=BASE_2542_SHA,
            child_sources=ATTEMPT_2690.child_sources,
            operation_id=FIX_R1_OP,
            operation_kind=SemanticOperationKind.FIX,
            operation_status=SemanticOperationStatus.RUNNING,
            state_revision=1,
        )
        pr_open = _pr(
            2690,
            TEMP_2690_BRANCH,
            ALL_2542_FILES,
            state="OPEN",
            head_sha=ATTEMPT_2690_INITIAL_SHA,
        )
        shas = {
            TEMP_2690_BRANCH: ATTEMPT_2690_INITIAL_SHA,
            FIX_R1_BRANCH: FIX_R1_OUTPUT_SHA,
        }
        fake_forge.list_pr_comments.return_value = [
            _bot_comment(format_semantic_review_state_marker(st))
        ]
        ev = _collect(fake_forge, prs=[pr_open], shas=shas)
        assert ev.pr_for(PARENT_2542, 2690) and ev.ref_for(PARENT_2542, FIX_R1_BRANCH)
        # Conflicted output SHAs must remain fail-closed even while op is in flight.
        fix_a = SemanticFixResultV1(
            ATTEMPT_2690.attempt_id,
            FIX_R1_OP,
            ATTEMPT_2690_INITIAL_SHA,
            FIX_R1_OUTPUT_SHA,
            101,
            "completed",
        )
        fix_b = replace(fix_a, output_sha="9" * 40, judgment_comment_id=102)
        fake_forge.list_pr_comments.return_value = [
            _bot_comment(format_semantic_fix_result_marker(fix_a)),
            _bot_comment(format_semantic_fix_result_marker(fix_b)),
            _bot_comment(format_semantic_review_state_marker(st)),
        ]
        ev_conflict = _collect(fake_forge, prs=[pr_open], shas=shas)
        assert ev_conflict.ref_for(PARENT_2542, FIX_R1_BRANCH) is None
        assert (FIX_R1_BRANCH, "ambiguous_owner") in _diag_pairs(ev_conflict)

    def test_collector_discovers_closed_sibling_via_forge_when_not_in_tasks(
        self, fake_forge
    ):
        target = _task(
            2675,
            subtask_id="fix2542-cap",
            parent_number=PARENT_2542,
            footprint=FOOTPRINT_2675,
            status_labels=("status:queued", "status:external-lock"),
        )
        body = "## Footprint\n```yaml\nsubtask_id: fix2542-git\nparent_issue_number: 2542\nfootprint:\n  - docs/plans/c6a-merge-queue-feasibility-2620.md\n```\n"
        fake_forge.get_issue.side_effect = (
            lambda num: IssueRecord(
                2678, "fix2542-git", body, ("status:done",), "", state="CLOSED"
            )
            if int(num) == 2678
            else None
        )
        fake_forge.get_current_branch_tip_sha_if_merged_into.side_effect = (
            lambda b, base: SIB_2678_SHA
            if b == SIB_2678_BRANCH and base == PARENT_2542_BRANCH
            else None
        )
        port = FakeGitBranchPort(
            remote_branches=[f"origin/{SIB_2678_BRANCH}"],
            changed_files={
                (f"origin/{SIB_2678_BRANCH}", "origin/main"): list(FOOTPRINT_2675)
            },
            ref_shas={f"origin/{SIB_2678_BRANCH}": SIB_2678_SHA},
        )
        res = _decide_external_lock_sync(
            {2675: target},
            [],
            RunState(),
            view=LockDependencyTestView.from_tasks([target]),
            forge=fake_forge,
            parent_issue_number=None,
            branch_port=port,
        )
        assert res.to_unlock == [target] and res.conflicts == {}


class TestParentManagedBoundaryAndErrorPaths:
    def test_parent_final_pr_rejects_cross_repo_missing_sha_and_tip_mismatch(
        self, fake_forge
    ):
        base = _pr(
            2673,
            PARENT_2542_BRANCH,
            FOOTPRINT_2675,
            base_ref="main",
            head_sha=PARENT_2542_SHA,
        )
        for pr, obs, reason in [
            (
                replace(base, is_cross_repository=True),
                PARENT_2542_SHA,
                "cross_repository_pr",
            ),
            (replace(base, head_sha=""), PARENT_2542_SHA, "missing_head_sha"),
            (base, DRIFTED_SHA, "head_sha_mismatch"),
        ]:
            ev = collect_parent_managed_lock_evidence(
                [],
                [pr],
                [PARENT_2542_BRANCH],
                {PARENT_2542_BRANCH: obs},
                fake_forge,
                parent_issue_number=PARENT_2542,
            )
            assert ev.pr_for(PARENT_2542, 2673) is None and (
                "#2673",
                reason,
            ) in _diag_pairs(ev)

    def test_attempt_pr_rejects_cross_repo_open_head_drift_and_conflicting_fix_shas(
        self, fake_forge
    ):
        fake_forge.get_authenticated_user.return_value = "bot"
        cross = _pr(
            2690,
            TEMP_2690_BRANCH,
            state="OPEN",
            head_sha=FIX_R1_OUTPUT_SHA,
            is_cross_repository=True,
        )
        assert ("#2690", "cross_repository_pr") in _diag_pairs(
            _collect(fake_forge, prs=[cross])
        )
        open_drifted = replace(cross, is_cross_repository=False, head_sha=DRIFTED_SHA)
        conflict = SemanticFixResultV1(
            ATTEMPT_2690.attempt_id,
            FIX_R1_OP,
            ATTEMPT_2690_INITIAL_SHA,
            "9" * 40,
            102,
            "completed",
        )
        fake_forge.list_pr_comments.return_value = [
            *make_2690_trusted_comments(),
            _bot_comment(format_semantic_fix_result_marker(conflict)),
        ]
        ev = _collect(
            fake_forge,
            prs=[open_drifted],
            shas={
                TEMP_2690_BRANCH: DRIFTED_SHA,
                FIX_R1_BRANCH: FIX_R1_OUTPUT_SHA,
                FIX_R2_BRANCH: DRIFTED_SHA,
            },
        )
        assert {
            ("#2690", "head_sha_mismatch"),
            (FIX_R1_BRANCH, "ambiguous_owner"),
            (FIX_R2_BRANCH, "head_sha_mismatch"),
        } <= _diag_pairs(ev)

    def test_sibling_pr_matching_and_fail_closed_on_forge_errors(self, fake_forge):
        sib = _task(
            2678,
            subtask_id="fix2542-git",
            parent_number=PARENT_2542,
            footprint=FOOTPRINT_2675,
            status_labels=("status:done",),
            issue_state="CLOSED",
        )
        pr_ok = _pr(2681, SIB_2678_BRANCH, FOOTPRINT_2675, head_sha=SIB_2678_SHA)
        fake_forge.get_current_branch_tip_sha_if_merged_into.return_value = SIB_2678_SHA
        ev = collect_parent_managed_lock_evidence(
            [sib],
            [
                pr_ok,
                replace(pr_ok, number=2682, is_cross_repository=True),
                replace(pr_ok, number=2683, head_sha=DRIFTED_SHA),
            ],
            [SIB_2678_BRANCH],
            {SIB_2678_BRANCH: SIB_2678_SHA},
            fake_forge,
            parent_issue_number=PARENT_2542,
        )
        assert (
            ev.pr_for(PARENT_2542, 2681) is not None
            and ev.pr_for(PARENT_2542, 2682) is None
            and ev.pr_for(PARENT_2542, 2683) is None
        )
        assert {
            ("#2682", "cross_repository_pr"),
            ("#2683", "head_sha_mismatch"),
        } <= _diag_pairs(ev)

        for attr in (
            "list_prs",
            "list_pr_comments",
            "get_current_branch_tip_sha_if_merged_into",
            "get_issue",
        ):
            getattr(fake_forge, attr).side_effect = RuntimeError("api down")
        ev_err = collect_parent_managed_lock_evidence(
            [sib],
            [pr_ok],
            [TEMP_2690_BRANCH, FIX_R1_BRANCH, SIB_2674_BRANCH, SIB_2678_BRANCH],
            {
                TEMP_2690_BRANCH: FIX_R2_OUTPUT_SHA,
                FIX_R1_BRANCH: FIX_R1_OUTPUT_SHA,
                SIB_2674_BRANCH: SIB_2674_SHA,
                SIB_2678_BRANCH: SIB_2678_SHA,
            },
            fake_forge,
            parent_issue_number=PARENT_2542,
        )
        assert ev_err.refs == {} and ev_err.prs == {}

    def test_fork_pr_does_not_suppress_scanning_same_name_remote_branch(
        self, fake_forge
    ):
        task = _task(
            2675,
            subtask_id="fix2542-cap",
            parent_number=PARENT_2542,
            footprint=FOOTPRINT_2675,
            status_labels=("status:queued",),
        )
        fork_pr = _pr(
            7777,
            "feat/same-name",
            (),
            base_ref="main",
            head_sha="a" * 40,
            is_cross_repository=True,
        )
        port = FakeGitBranchPort(
            remote_branches=["origin/feat/same-name"],
            changed_files={
                ("origin/feat/same-name", "origin/main"): list(FOOTPRINT_2675)
            },
            ref_shas={"origin/feat/same-name": "b" * 40},
        )
        res = _decide_external_lock_sync(
            {2675: task},
            [fork_pr],
            RunState(),
            view=LockDependencyTestView.from_tasks([task]),
            forge=fake_forge,
            parent_issue_number=PARENT_2542,
            branch_port=port,
        )
        assert [t.issue_number for t in res.to_lock] == [2675] and [
            (c.kind, c.source) for c in res.conflicts[2675]
        ] == [(KIND_BRANCH, "feat/same-name")]

    def test_evidence_rejects_invalid_parent_or_repo_mismatch(self):
        bad_ev = ParentManagedRefEvidence(
            "other/repo",
            PARENT_2542,
            TEMP_2690_BRANCH,
            MANAGED_REF_KIND_INTEGRATION_TEMP,
            FIX_R2_OUTPUT_SHA,
            pr_number=2690,
        )
        evidence = ParentManagedLockEvidence(
            REPO_ID,
            refs={(REPO_ID, PARENT_2542, TEMP_2690_BRANCH): bad_ev},
            prs={(REPO_ID, PARENT_2542, 2690): bad_ev},
            observed_ref_shas={TEMP_2690_BRANCH: FIX_R2_OUTPUT_SHA},
        )
        assert (
            evidence.ref_for(None, TEMP_2690_BRANCH) is None
            and evidence.ref_for(PARENT_2542, TEMP_2690_BRANCH) is None
        )
        assert (
            evidence.pr_for(None, 2690) is None
            and evidence.pr_for(PARENT_2542, 2690) is None
        )


def test_render_external_lock_notice_is_invariant_to_input_order():
    c1 = ExternalLockConflict(KIND_PR, "#10", ("z.py", "a.py"))
    c2 = ExternalLockConflict(KIND_PR, "#2", ("b.py", "a.py"))
    c3 = ExternalLockConflict(KIND_BRANCH, "feat/b", ("c.py", "a.py"))
    c4 = ExternalLockConflict(KIND_BRANCH, "feat/a", ("b.py",))
    body_a = render_external_lock_notice((c1, c2, c3, c4))
    body_b = render_external_lock_notice((c4, c2, c1, c3))
    assert body_a == body_b
    assert (
        body_a.index("`feat/a`")
        < body_a.index("`feat/b`")
        < body_a.index("`#2`")
        < body_a.index("`#10`")
    )
    assert "`a.py`, `z.py`" in body_a


@pytest.mark.parametrize(
    "error",
    [subprocess.CalledProcessError(1, "gh"), json.JSONDecodeError("invalid", "", 0)],
)
def test_pr_comment_failure_leaves_owner_unverified(fake_forge, error):
    fake_forge.get_authenticated_user.return_value = "bot"
    pr = _pr(2690, TEMP_2690_BRANCH, state="MERGED", head_sha=FIX_R2_OUTPUT_SHA)
    fake_forge.list_prs.return_value = [pr]
    fake_forge.list_pr_comments.side_effect = error
    fake_forge.list_comments.return_value = make_2690_trusted_comments()
    ev = _collect(fake_forge, shas={TEMP_2690_BRANCH: FIX_R2_OUTPUT_SHA})
    fake_forge.list_pr_comments.assert_called_once_with(2690)
    fake_forge.list_comments.assert_not_called()
    assert ev.ref_for(PARENT_2542, TEMP_2690_BRANCH) is None
    assert ("#2690", "unverified_owner") in _diag_pairs(ev)
