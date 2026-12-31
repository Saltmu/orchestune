"""#2712: regression tests for parent-final PR head_sha_mismatch skew recovery."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import patch

import pytest

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.parent_lock_evidence import (
    collect_parent_managed_lock_evidence,
)
from orchestune.dispatch.phase.rebase import _sync_external_locks
from orchestune.ledger.run_state import RunState
from orchestune.models import PrRecord
from tests.dispatch_lock_test_support import LockDependencyTestView
from tests.dispatch_test_support import make_test_task as _task
from tests.test_dispatch_locks_parent_managed import (
    DRIFTED_SHA,
    FOOTPRINT_2675,
    PARENT_2542,
    PARENT_2542_BRANCH,
    PARENT_2542_SHA,
    _diag_pairs,
    _pr,
    build_2542_cycle_scenario,
)

pytestmark = pytest.mark.integration

OLD_SHA = "dd6de95d" + "0" * 32
NEW_SHA = "a9376770" + "0" * 32
CONFLICT_FILES = (
    ".github/workflows/ci.yml",
    "tests/e2e/test_cross_epic_integration.py",
    "tests/test_quint_cross_epic_model.py",
    "tests/test_quint_cross_epic_mutants.py",
    "tests/test_quint_cross_epic_replay.py",
)


def _config(tmp_path, fake_forge, *, apply: bool = True) -> DispatcherConfig:
    return DispatcherConfig(
        parent_issue_number=PARENT_2542,
        apply=apply,
        forge=fake_forge,
        events_log_path=tmp_path / "events.jsonl",
    )


def _setup_2680_and_2673(fake_forge, *, extra_tasks=()):
    tasks, open_prs, port = build_2542_cycle_scenario(
        fake_forge, "open_2673_and_semantic_fix"
    )
    task_2680 = _task(
        2680,
        subtask_id="fix2542-audit",
        parent_number=PARENT_2542,
        footprint=CONFLICT_FILES,
        depends_on=("fix2542-cap", "fix2542-merge", "fix2542-close", "fix2542-race"),
        status_labels=("status:blocked", "status:external-lock"),
        issue_state="OPEN",
    )
    replaced = [task_2680 if t.issue_number == 2680 else t for t in tasks] + list(
        extra_tasks
    )
    stale_pr_2673 = PrRecord(
        2673,
        PARENT_2542_BRANCH,
        CONFLICT_FILES,
        base_ref="main",
        head_sha=OLD_SHA,
        is_cross_repository=False,
    )
    fresh_pr_2673 = PrRecord(
        2673,
        PARENT_2542_BRANCH,
        CONFLICT_FILES,
        base_ref="main",
        head_sha=NEW_SHA,
        is_cross_repository=False,
    )
    stale_prs = [stale_pr_2673 if pr.number == 2673 else pr for pr in open_prs]
    fresh_prs = [fresh_pr_2673 if pr.number == 2673 else pr for pr in open_prs]
    port.ref_shas[f"origin/{PARENT_2542_BRANCH}"] = NEW_SHA
    return replaced, stale_prs, fresh_prs, port


def test_parent_final_pr_diagnostic_includes_both_shas(fake_forge):
    base = _pr(
        2673,
        PARENT_2542_BRANCH,
        FOOTPRINT_2675,
        base_ref="main",
        head_sha=PARENT_2542_SHA,
    )
    ev = collect_parent_managed_lock_evidence(
        [],
        [base],
        [PARENT_2542_BRANCH],
        {PARENT_2542_BRANCH: DRIFTED_SHA},
        fake_forge,
        parent_issue_number=PARENT_2542,
    )
    assert ev.pr_for(PARENT_2542, 2673) is None
    diag = next(
        d
        for d in ev.diagnostics
        if d.target == "#2673" and d.reason == "head_sha_mismatch"
    )
    assert diag.parent_issue_number == PARENT_2542
    assert (
        diag.detail == f"pr_sha={PARENT_2542_SHA.lower()} ref_sha={DRIFTED_SHA.lower()}"
    )


def test_parent_final_pr_rejects_unknown_repo_and_duplicate_candidates(fake_forge):
    base = _pr(
        2673,
        PARENT_2542_BRANCH,
        FOOTPRINT_2675,
        base_ref="main",
        head_sha=PARENT_2542_SHA,
    )
    unknown_repo_ev = collect_parent_managed_lock_evidence(
        [],
        [replace(base, is_cross_repository=None)],
        [PARENT_2542_BRANCH],
        {PARENT_2542_BRANCH: PARENT_2542_SHA},
        fake_forge,
        parent_issue_number=PARENT_2542,
    )
    assert unknown_repo_ev.pr_for(PARENT_2542, 2673) is None
    assert ("#2673", "cross_repository_pr") in _diag_pairs(unknown_repo_ev)

    dup_ev = collect_parent_managed_lock_evidence(
        [],
        [base, replace(base, number=2699)],
        [PARENT_2542_BRANCH],
        {PARENT_2542_BRANCH: PARENT_2542_SHA},
        fake_forge,
        parent_issue_number=PARENT_2542,
    )
    assert dup_ev.pr_for(PARENT_2542, 2673) is None
    assert dup_ev.pr_for(PARENT_2542, 2699) is None
    assert {("#2673", "ambiguous_owner"), ("#2699", "ambiguous_owner")} <= _diag_pairs(
        dup_ev
    )


def test_old_new_to_new_new_refetches_once_unlocks_and_posts_no_lock_notice(
    tmp_path, fake_forge, caplog
):
    tasks, stale_prs, fresh_prs, port = _setup_2680_and_2673(fake_forge)
    fake_forge.list_open_prs.return_value = fresh_prs
    posted: list[str] = []
    fake_forge.add_comment.side_effect = lambda _n, body: posted.append(body)
    config = _config(tmp_path, fake_forge, apply=True)

    with (
        patch.object(
            port, "list_remote_branches", wraps=port.list_remote_branches
        ) as mock_list_branches,
        caplog.at_level("INFO", logger="orchestune.dispatch.phase.rebase"),
    ):
        res1 = _sync_external_locks(
            {t.issue_number: t for t in tasks},
            stale_prs,
            RunState(),
            config,
            view=LockDependencyTestView.from_tasks(tasks),
            branch_port=port,
        )

    assert fake_forge.list_open_prs.call_count == 1
    fake_forge.list_open_prs.assert_called_once_with(paginate_files=True)
    assert mock_list_branches.call_count == 2
    assert 2680 in {t.issue_number for t in res1.to_unlock}
    assert 2680 not in res1.conflicts
    assert all("外部ロック中です" not in body for body in posted)
    assert any(
        "retry=resolved" in rec.message
        and "parent=2542" in rec.message
        and "target=#2673" in rec.message
        and f"pr_sha={OLD_SHA}" in rec.message
        and f"ref_sha={NEW_SHA}" in rec.message
        for rec in caplog.records
    )

    unlocked_tasks = [
        _task(
            t.issue_number,
            subtask_id=t.subtask_id,
            parent_number=t.parent_number,
            footprint=t.footprint,
            depends_on=t.depends_on,
            status_labels=tuple(
                lbl for lbl in t.status_labels if lbl != "status:external-lock"
            ),
            issue_state=t.issue_state,
        )
        for t in tasks
    ]
    fake_forge.list_open_prs.reset_mock()
    with patch.object(
        port, "list_remote_branches", wraps=port.list_remote_branches
    ) as mock_list_branches_2:
        res2 = _sync_external_locks(
            {t.issue_number: t for t in unlocked_tasks},
            fresh_prs,
            RunState(),
            config,
            view=LockDependencyTestView.from_tasks(unlocked_tasks),
            branch_port=port,
        )
    fake_forge.list_open_prs.assert_not_called()
    assert mock_list_branches_2.call_count == 1
    assert (res2.to_lock, res2.to_unlock, res2.conflicts) == ([], [], {})
    t_2680 = next(t for t in unlocked_tasks if t.issue_number == 2680)
    assert "status:blocked" in t_2680.status_labels


def test_unrelated_external_pr_kept_and_other_parent_not_excluded(tmp_path, fake_forge):
    other_parent_task = _task(
        3001,
        subtask_id="other-task",
        parent_number=3000,
        footprint=CONFLICT_FILES,
        status_labels=("status:queued",),
    )
    tasks, stale_prs, fresh_prs, port = _setup_2680_and_2673(
        fake_forge, extra_tasks=(other_parent_task,)
    )
    ext_pr = PrRecord(
        9999,
        "feat/unrelated",
        (CONFLICT_FILES[0],),
        base_ref="main",
        head_sha="b" * 40,
        is_cross_repository=False,
    )
    fake_forge.list_open_prs.return_value = [*fresh_prs, ext_pr]
    config = _config(tmp_path, fake_forge, apply=False)

    res = _sync_external_locks(
        {t.issue_number: t for t in tasks},
        [*stale_prs, ext_pr],
        RunState(),
        config,
        view=LockDependencyTestView.from_tasks(tasks),
        branch_port=port,
    )
    assert 2680 not in {t.issue_number for t in res.to_unlock}
    assert [(c.kind, c.source) for c in res.conflicts[2680]] == [("pr", "#9999")]
    assert 3001 in {t.issue_number for t in res.to_lock}
    assert ("pr", "#2673") in [(c.kind, c.source) for c in res.conflicts[3001]]


@pytest.mark.parametrize(
    "failure_mode", ["prs_error", "refs_error", "ref_shas_empty", "persisted"]
)
def test_refetch_failure_or_persistent_mismatch_fails_closed_without_looping(
    tmp_path, fake_forge, caplog, failure_mode
):
    tasks, stale_prs, _fresh_prs, port = _setup_2680_and_2673(fake_forge)
    orig_list_branches = port.list_remote_branches
    orig_resolve_ref_shas = port.resolve_ref_shas
    branch_calls = 0
    sha_calls = 0

    def _list_branches_side_effect():
        nonlocal branch_calls
        branch_calls += 1
        if failure_mode == "refs_error" and branch_calls == 2:
            raise RuntimeError("git fetch failed")
        return orig_list_branches()

    def _resolve_ref_shas_side_effect(refs):
        nonlocal sha_calls
        sha_calls += 1
        if failure_mode == "ref_shas_empty" and sha_calls == 2:
            return {}
        return orig_resolve_ref_shas(refs)

    if failure_mode == "prs_error":
        fake_forge.list_open_prs.side_effect = RuntimeError("github 502")
    else:
        fake_forge.list_open_prs.return_value = stale_prs

    config = _config(tmp_path, fake_forge, apply=False)
    with (
        patch.object(
            port, "list_remote_branches", side_effect=_list_branches_side_effect
        ),
        patch.object(
            port, "resolve_ref_shas", side_effect=_resolve_ref_shas_side_effect
        ),
        caplog.at_level("INFO", logger="orchestune.dispatch.phase.rebase"),
    ):
        res = _sync_external_locks(
            {t.issue_number: t for t in tasks},
            stale_prs,
            RunState(),
            config,
            view=LockDependencyTestView.from_tasks(tasks),
            branch_port=port,
        )

    assert fake_forge.list_open_prs.call_count == 1
    assert branch_calls == (1 if failure_mode == "prs_error" else 2)
    assert 2680 not in {t.issue_number for t in res.to_unlock}
    assert ("pr", "#2673") in [(c.kind, c.source) for c in res.conflicts[2680]]
    expected_retry_tag = (
        "retry=mismatch_persisted"
        if failure_mode == "persisted"
        else "retry=refetch_failed"
    )
    assert any(expected_retry_tag in rec.message for rec in caplog.records)
