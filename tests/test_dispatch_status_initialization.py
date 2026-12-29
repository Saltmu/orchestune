"""Decision-table, concurrency, and retry tests for status primary initialization (#2662)."""

from __future__ import annotations

from datetime import UTC, datetime

from orchestune.consistency.intents import IntentJournal
from orchestune.consistency.invariants.status import PRIMARY_STATUS_MISSING
from orchestune.consistency.models import (
    ConsistencyScope,
    DesiredFact,
    IntentStatus,
    TransitionIntent,
)
from orchestune.consistency.supervisor import ConsistencyMode
from orchestune.consistency.vocabulary import DESIRED_STATUS_LABEL
from orchestune.dispatch import reconciliation
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle import actions as cycle_actions
from orchestune.dispatch.cycle import run as cycle_run
from orchestune.dispatch.cycle.run import run_dispatch_cycle
from orchestune.dispatch.phase import gc as gc_phase
from orchestune.dispatch.phase import rebase as rebase_phase
from orchestune.dispatch.phase import scheduling as scheduling_phase
from orchestune.dispatch.status_repair import status_intent_journal_path
from orchestune.labels import StatusLabel
from orchestune.models import IssueRecord


def _patch_cycle_env(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(gc_phase, "resolve_dispatch_repo_root", lambda _p: tmp_path)
    monkeypatch.setattr(
        scheduling_phase, "resolve_dispatch_repo_root", lambda _p: tmp_path
    )
    monkeypatch.setattr(rebase_phase, "list_remote_branches", lambda: [])
    monkeypatch.setattr(
        reconciliation,
        "_resolve_recovery_base_sha",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        cycle_actions,
        "_filter_actor_permissions",
        lambda candidates, _cfg: (candidates, []),
    )
    monkeypatch.setattr(
        cycle_run,
        "ensure_parent_branch_ready",
        lambda *_args, **_kwargs: None,
    )


def _seed_parent(forge, number: int = 100) -> None:
    forge.seed_issue(
        IssueRecord(
            number=number,
            title=f"[EPIC] {number}",
            body="",
            labels=(),
            created_at="2026-12-01T00:00:00Z",
            state="OPEN",
        )
    )


def _unlabeled_issue(
    number: int,
    subtask_id: str | None = None,
    *,
    parent: int = 100,
    labels: tuple[str, ...] = (),
    state: str = "OPEN",
    blocked_by: tuple[int, ...] = (),
    body: str | None = None,
) -> IssueRecord:
    if body is None:
        if subtask_id is None:
            body = "No metadata block."
        else:
            body = (
                "## Footprint\n```yaml\n"
                f"subtask_id: {subtask_id}\n"
                f"footprint:\n  - src/f_{number}.py\n"
                "symbols: []\n"
                "depends_on: []\n"
                "```\n"
            )
    return IssueRecord(
        number=number,
        title=f"[TASK] {number}",
        body=body,
        labels=labels,
        created_at="2026-12-27T00:00:00Z",
        state=state,
        parent={"number": parent, "state": "OPEN"},
        blocked_by=blocked_by,
    )


def test_status_initialization_decision_table_and_guards(
    tmp_path, in_memory_forge, monkeypatch
):
    """Issue #2662: verify skip, queued, blocked, label preservation, and conflict independence."""
    _patch_cycle_env(monkeypatch, tmp_path)
    _seed_parent(in_memory_forge, 100)
    in_memory_forge.seed_issue(
        _unlabeled_issue(101, "no-deps", labels=("priority:high", "area:core"))
    )
    in_memory_forge.seed_issue(
        _unlabeled_issue(
            102,
            "unknown-dep",
            body=(
                "## Footprint\n```yaml\n"
                "subtask_id: unknown-dep\n"
                "footprint:\n  - src/f_102.py\n"
                "symbols: []\n"
                "depends_on:\n  - does-not-exist\n"
                "```\n"
            ),
        )
    )
    in_memory_forge.seed_issue(_unlabeled_issue(103, None))
    in_memory_forge.seed_issue(
        _unlabeled_issue(104, "held", labels=("ci:base-branch-red",))
    )
    in_memory_forge.seed_issue(_unlabeled_issue(105, "other-parent", parent=999))
    in_memory_forge.seed_issue(_unlabeled_issue(106, "closed", state="CLOSED"))
    in_memory_forge.seed_issue(
        _unlabeled_issue(107, "already-queued", labels=(StatusLabel.QUEUED,))
    )
    in_memory_forge.seed_issue(
        _unlabeled_issue(
            108,
            "conflict",
            labels=(StatusLabel.QUEUED, StatusLabel.BLOCKED),
        )
    )

    config = DispatcherConfig(
        parent_issue_number=100,
        forge=in_memory_forge,
        run_state_path=tmp_path / "run_state.json",
        events_log_path=tmp_path / "events.jsonl",
        worktree_root=tmp_path / "worktrees",
        consistency_mode=ConsistencyMode.OFF,
        apply=True,
        max_concurrent=0,
    )
    report = run_dispatch_cycle(config)
    by_issue = {e.issue_number: e for e in report.status_initializations}

    assert set(by_issue) == {101, 102, 103, 104}
    assert by_issue[101].result == "applied"
    assert by_issue[101].target_label == StatusLabel.QUEUED
    assert set(in_memory_forge.get_issue_labels(101)) == {
        "priority:high",
        "area:core",
        StatusLabel.QUEUED,
    }
    assert by_issue[102].result == "skipped"
    assert in_memory_forge.get_issue_labels(102) == ()
    assert by_issue[103].result == "skipped"
    assert in_memory_forge.get_issue_labels(103) == ()
    assert by_issue[104].result == "skipped"
    assert in_memory_forge.get_issue_labels(104) == ("ci:base-branch-red",)
    assert 108 not in by_issue
    assert in_memory_forge.get_issue_labels(108) == (StatusLabel.QUEUED,)


def test_status_initialization_concurrent_change_and_forge_failure(
    tmp_path, in_memory_forge, monkeypatch
):
    """Issue #2662: race, forge failure, and post-write unverified states never launch."""
    _patch_cycle_env(monkeypatch, tmp_path)
    _seed_parent(in_memory_forge, 100)
    in_memory_forge.seed_issue(_unlabeled_issue(201, "race-add"))
    in_memory_forge.seed_issue(_unlabeled_issue(202, "forge-fail"))
    in_memory_forge.seed_issue(_unlabeled_issue(203, "verify-fail"))

    orig_add = in_memory_forge.add_label
    orig_state_labels = in_memory_forge.get_issue_state_and_labels

    def patched_add(issue_number: int, label: str) -> None:
        if issue_number == 202:
            raise RuntimeError("boom write error")
        orig_add(issue_number, label)

    def patched_state_labels(issue_number: int):
        if issue_number == 203:
            return "OPEN", ()
        return orig_state_labels(issue_number)

    in_memory_forge.add_label = patched_add
    in_memory_forge.get_issue_state_and_labels = patched_state_labels

    config = DispatcherConfig(
        parent_issue_number=100,
        forge=in_memory_forge,
        run_state_path=tmp_path / "run_state.json",
        events_log_path=tmp_path / "events.jsonl",
        worktree_root=tmp_path / "worktrees",
        consistency_mode=ConsistencyMode.OFF,
        apply=True,
        max_concurrent=4,
    )
    orig_get_issue = in_memory_forge.get_issue

    def patched_get_issue(issue_number: int):
        if issue_number == 201:
            rec = orig_get_issue(201)
            assert rec is not None
            return type(rec)(
                number=rec.number,
                title=rec.title,
                body=rec.body,
                labels=(StatusLabel.BLOCKED,),
                created_at=rec.created_at,
                state=rec.state,
                parent=rec.parent,
                blocked_by=rec.blocked_by,
            )
        return orig_get_issue(issue_number)

    in_memory_forge.get_issue = patched_get_issue

    report = run_dispatch_cycle(config)
    by_issue = {e.issue_number: e for e in report.status_initializations}

    assert by_issue[201].result == "skipped"
    assert in_memory_forge.get_issue_labels(201) == ()
    assert by_issue[202].result == "failed"
    assert "boom write error" in by_issue[202].reason
    assert by_issue[203].result == "failed"
    assert report.selected == []


def test_status_initialization_repair_mode_does_not_double_execute(
    tmp_path, in_memory_forge, monkeypatch
):
    """Issue #2662: consistency-mode=repair does not re-execute PRIMARY_STATUS_MISSING."""
    _patch_cycle_env(monkeypatch, tmp_path)
    _seed_parent(in_memory_forge, 100)
    in_memory_forge.seed_issue(_unlabeled_issue(301, "single-pass"))

    add_calls: list[tuple[int, str]] = []
    orig_add = in_memory_forge.add_label

    def counting_add(issue_number: int, label: str) -> None:
        add_calls.append((issue_number, label))
        orig_add(issue_number, label)

    in_memory_forge.add_label = counting_add

    config = DispatcherConfig(
        parent_issue_number=100,
        forge=in_memory_forge,
        run_state_path=tmp_path / "run_state.json",
        events_log_path=tmp_path / "events.jsonl",
        worktree_root=tmp_path / "worktrees",
        consistency_mode=ConsistencyMode.REPAIR,
        consistency_repair_allowlist=frozenset({PRIMARY_STATUS_MISSING}),
        apply=True,
        max_concurrent=0,
    )
    report = run_dispatch_cycle(config)
    assert [c for c in add_calls if c[1] == StatusLabel.QUEUED] == [
        (301, StatusLabel.QUEUED)
    ]
    assert [e.result for e in report.status_initializations] == ["applied"]


def test_status_initialization_resumes_own_pending_intent_and_blocks_unrelated(
    tmp_path, in_memory_forge, monkeypatch
):
    """Codex P2: retry resumes matching initialization intent; unrelated intent stays skipped."""
    _patch_cycle_env(monkeypatch, tmp_path)
    _seed_parent(in_memory_forge, 100)
    in_memory_forge.seed_issue(_unlabeled_issue(401, "retry-init"))
    in_memory_forge.seed_issue(_unlabeled_issue(402, "unrelated-intent"))

    config = DispatcherConfig(
        parent_issue_number=100,
        forge=in_memory_forge,
        run_state_path=tmp_path / "run_state.json",
        events_log_path=tmp_path / "events.jsonl",
        worktree_root=tmp_path / "worktrees",
        consistency_mode=ConsistencyMode.OFF,
        apply=True,
        max_concurrent=0,
    )

    journal = IntentJournal(status_intent_journal_path(config))
    journal.plan(
        TransitionIntent(
            intent_id="unrelated-402",
            scope=ConsistencyScope.TASK,
            subject_id="402",
            operation="supervisor-status-repair:status.transition-label:status.blocked-with-resolved-dependencies",
            created_at=datetime.now(UTC),
            status=IntentStatus.PLANNED,
            expected_changes=(
                DesiredFact(
                    name=DESIRED_STATUS_LABEL,
                    value=StatusLabel.QUEUED,
                    scope=ConsistencyScope.TASK,
                    subject_id="402",
                    reason="unrelated",
                ),
            ),
        )
    )

    orig_add = in_memory_forge.add_label
    fail_once = {"flag": True}

    def flaky_add(issue_number: int, label: str) -> None:
        if issue_number == 401 and fail_once["flag"]:
            fail_once["flag"] = False
            raise RuntimeError("transient forge outage")
        orig_add(issue_number, label)

    in_memory_forge.add_label = flaky_add

    first = run_dispatch_cycle(config)
    first_by = {e.issue_number: e for e in first.status_initializations}
    assert first_by[401].result == "failed"
    assert in_memory_forge.get_issue_labels(401) == ()
    assert first_by[402].result == "skipped"
    assert "intent" in first_by[402].reason

    second = run_dispatch_cycle(config)
    second_by = {e.issue_number: e for e in second.status_initializations}
    assert second_by[401].result == "applied"
    assert in_memory_forge.get_issue_labels(401) == (StatusLabel.QUEUED,)
    assert second_by[402].result == "skipped"
    assert in_memory_forge.get_issue_labels(402) == ()
