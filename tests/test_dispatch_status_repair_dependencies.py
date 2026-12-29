"""Issue #872: fresh status-repair dependency evaluation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from orchestune.consistency.invariants.status import (
    BLOCKED_WITH_RESOLVED_DEPENDENCIES,
)
from orchestune.consistency.models import (
    ConsistencyReport,
    ConsistencyScope,
    RepairCommand,
    RepairStatus,
)
from orchestune.consistency.repairs.status import COMMAND_TRANSITION_LABEL
from orchestune.consistency.supervisor import (
    ConsistencyCycleReport,
    ConsistencyMode,
    ConsistencyScanResult,
    ScanKind,
)
from orchestune.dependencies.assessment import DependencyState
from orchestune.dependencies.resolution import REASON_MISSING
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.cycle.run import _status_repair_commands
from orchestune.dispatch.status_dependency_policy import dependencies_completed
from orchestune.dispatch.status_repair import (
    _inspect_blocked_outcome,
    _precondition_holds,
    execute_status_repair_command,
)
from orchestune.dispatch.status_repair_dependencies import (
    evaluate_fresh_dependencies,
)
from orchestune.labels import StatusLabel
from orchestune.ledger.run_state import RunState
from orchestune.outcome_record import OutcomeRecord
from tests.conftest import make_issue, make_task


@dataclass(frozen=True)
class _CompletionEvidence:
    confirmed: frozenset[int] = frozenset()

    def is_completion_confirmed(self, issue_number: int) -> bool:
        return issue_number in self.confirmed


def _evaluate(subject, population, forge, *, confirmed=()):
    return evaluate_fresh_dependencies(
        subject,
        population,
        completion_evidence=_CompletionEvidence(frozenset(confirmed)),
        forge=forge,
    )


def test_missing_fresh_subject_fails_closed(in_memory_forge):
    stale = make_task(1, depends_on=())

    assert _evaluate(stale, {1: stale}, in_memory_forge) is None


def test_closed_fresh_subject_skips_before_dependency_label_io(in_memory_forge):
    stale = make_task(1, subtask_id="subject")
    dependency = make_task(2, subtask_id="dep")
    in_memory_forge.seed_issue(
        make_issue(
            1,
            subtask_id="subject",
            depends_on=("dep",),
            labels=(StatusLabel.BLOCKED,),
            state="CLOSED",
        )
    )

    with patch.object(
        in_memory_forge,
        "get_issue_labels",
        side_effect=RuntimeError("dependency labels must not be fetched"),
    ) as get_labels:
        result = _evaluate(stale, {1: stale, 2: dependency}, in_memory_forge)

    assert result is None
    get_labels.assert_not_called()


def test_reparses_subject_and_uses_changed_dependency_declaration(in_memory_forge):
    stale = make_task(1, subtask_id="subject", depends_on=())
    dependency = make_task(2, subtask_id="dep", status_labels=(StatusLabel.DONE,))
    in_memory_forge.seed_issue(
        make_issue(
            1,
            subtask_id="subject",
            depends_on=("dep",),
            labels=(StatusLabel.BLOCKED,),
        )
    )
    in_memory_forge.seed_issue(
        make_issue(2, subtask_id="dep", labels=(StatusLabel.DONE,), state="CLOSED")
    )

    result = _evaluate(stale, {1: stale, 2: dependency}, in_memory_forge)

    assert result is not None
    assert result.task.depends_on == ("dep",)
    assert result.dependencies.resolved == (2,)
    assert dependencies_completed(result.assessment)


def test_missing_dependency_in_fresh_population_stays_unresolved(in_memory_forge):
    stale = make_task(1, subtask_id="subject")
    in_memory_forge.seed_issue(
        make_issue(
            1,
            subtask_id="subject",
            depends_on=("missing",),
            labels=(StatusLabel.BLOCKED,),
        )
    )

    result = _evaluate(stale, {1: stale}, in_memory_forge)

    assert result is not None
    assert result.dependencies.resolved == ()
    assert result.dependencies.unresolved[0].reason == REASON_MISSING
    assert not dependencies_completed(result.assessment)


def test_native_dependency_is_resolved_from_the_fresh_subject(in_memory_forge):
    stale = make_task(1, subtask_id="subject")
    dependency = make_task(2, subtask_id="dep")
    in_memory_forge.seed_issue(
        make_issue(
            1,
            subtask_id="subject",
            blocked_by=(2,),
            labels=(StatusLabel.BLOCKED,),
        )
    )
    in_memory_forge.seed_issue(
        make_issue(2, subtask_id="dep", labels=(StatusLabel.NOT_NEEDED,))
    )

    result = _evaluate(stale, {1: stale, 2: dependency}, in_memory_forge)

    assert result is not None
    assert result.dependencies.resolved == (2,)
    assert dependencies_completed(result.assessment)


def test_body_dependency_does_not_resolve_to_same_name_in_another_epic(
    in_memory_forge,
):
    stale = make_task(1, subtask_id="subject", parent_number=100)
    other_epic = make_task(2, subtask_id="dep", parent_number=200)
    in_memory_forge.seed_issue(
        make_issue(
            1,
            subtask_id="subject",
            depends_on=("dep",),
            labels=(StatusLabel.BLOCKED,),
            parent={"number": 100},
        )
    )

    result = _evaluate(stale, {1: stale, 2: other_epic}, in_memory_forge)

    assert result is not None
    assert result.dependencies.resolved == ()
    assert not dependencies_completed(result.assessment)


def test_live_lifecycle_truth_table(in_memory_forge):
    stale = make_task(1, subtask_id="subject")
    dependency = make_task(2, subtask_id="dep")
    in_memory_forge.seed_issue(
        make_issue(
            1,
            subtask_id="subject",
            depends_on=("dep",),
            labels=(StatusLabel.BLOCKED,),
        )
    )
    in_memory_forge.seed_issue(
        make_issue(2, subtask_id="dep", labels=(StatusLabel.DONE,))
    )

    for labels, state, expected in (
        ((StatusLabel.DONE,), "CLOSED", True),
        ((StatusLabel.DONE,), "OPEN", False),
        ((StatusLabel.NOT_NEEDED,), "OPEN", True),
        ((StatusLabel.DONE, StatusLabel.QUEUED), "OPEN", False),
        ((StatusLabel.QUEUED,), "OPEN", False),
    ):
        in_memory_forge.seed_issue(
            make_issue(2, subtask_id="dep", labels=labels, state=state)
        )
        result = _evaluate(stale, {1: stale, 2: dependency}, in_memory_forge)
        assert result is not None
        assert dependencies_completed(result.assessment) is expected


def test_confirmed_completion_still_checks_live_labels(in_memory_forge):
    stale = make_task(1, subtask_id="subject")
    dependency = make_task(2, subtask_id="dep")
    in_memory_forge.seed_issue(
        make_issue(
            1,
            subtask_id="subject",
            depends_on=("dep",),
            labels=(StatusLabel.BLOCKED,),
        )
    )

    with patch.object(
        in_memory_forge,
        "get_issue_labels",
        wraps=in_memory_forge.get_issue_labels,
    ) as get_labels:
        result = _evaluate(
            stale,
            {1: stale, 2: dependency},
            in_memory_forge,
            confirmed={2},
        )

    assert result is not None
    assert result.assessment.resolved[0].state is DependencyState.COMPLETED
    get_labels.assert_called_once_with(2)


def test_late_remote_pending_blocks_confirmed_snapshot(in_memory_forge):
    stale = make_task(1, subtask_id="subject")
    dependency = make_task(2, subtask_id="dep", status_labels=(StatusLabel.DONE,))
    in_memory_forge.seed_issue(
        make_issue(
            1, subtask_id="subject", depends_on=("dep",), labels=(StatusLabel.BLOCKED,)
        )
    )
    in_memory_forge.seed_issue(
        make_issue(2, labels=(StatusLabel.DONE, "not-needed-review:pending"))
    )
    result = _evaluate(stale, {1: stale, 2: dependency}, in_memory_forge, confirmed={2})
    assert result.assessment.resolved[0].state is DependencyState.WAITING


def test_confirmed_dependency_label_failure_is_not_absence(in_memory_forge):
    stale = make_task(1, subtask_id="subject")
    dependency = make_task(2, subtask_id="dep")
    in_memory_forge.seed_issue(
        make_issue(
            1, subtask_id="subject", depends_on=("dep",), labels=(StatusLabel.BLOCKED,)
        )
    )
    with (
        patch.object(
            in_memory_forge, "get_issue_labels", side_effect=OSError("unavailable")
        ),
        pytest.raises(OSError),
    ):
        _evaluate(stale, {1: stale, 2: dependency}, in_memory_forge, confirmed={2})


def test_forge_label_error_is_not_converted_to_unresolved(in_memory_forge):
    stale = make_task(1, subtask_id="subject")
    dependency = make_task(2, subtask_id="dep")
    in_memory_forge.seed_issue(
        make_issue(
            1,
            subtask_id="subject",
            depends_on=("dep",),
            labels=(StatusLabel.BLOCKED,),
        )
    )

    with patch.object(
        in_memory_forge,
        "get_issue_labels",
        side_effect=RuntimeError("Forge down"),
    ):
        with pytest.raises(RuntimeError, match="Forge down"):
            _evaluate(stale, {1: stale, 2: dependency}, in_memory_forge)


def test_no_declared_dependencies_is_distinguishable_from_unresolved(in_memory_forge):
    stale = make_task(1, subtask_id="subject", depends_on=("stale",))
    in_memory_forge.seed_issue(
        make_issue(
            1, subtask_id="subject", depends_on=(), labels=(StatusLabel.BLOCKED,)
        )
    )

    result = _evaluate(stale, {1: stale}, in_memory_forge)

    assert result is not None
    assert result.dependencies.is_empty
    assert dependencies_completed(result.assessment)


def test_dry_run_promotion_preview_suppressed_for_self_reserved_target():
    """Issue #1283: dry run promotion preview suppresses candidate when target has unreleased reservation."""
    cmd = RepairCommand(
        code=COMMAND_TRANSITION_LABEL,
        scope=ConsistencyScope.TASK,
        idempotency_key="test-key",
        subject_id="10",
        parameters=(("finding_code", BLOCKED_WITH_RESOLVED_DEPENDENCIES),),
    )
    scan = ConsistencyScanResult(
        boundary="status:blocked_with_resolved_dependencies",
        kind=ScanKind.FULL,
        report=ConsistencyReport(repository_id="test-repo"),
        repair_candidates=(cmd,),
    )
    report = ConsistencyCycleReport(mode=ConsistencyMode.REPAIR)

    # With pending/reserved stage: suppressed
    reserved_state = RunState(
        completion_reservations={"repo::10": {"issue_number": 10, "stage": "reserved"}}
    )
    assert (
        _status_repair_commands(
            report,
            scan,
            BLOCKED_WITH_RESOLVED_DEPENDENCIES,
            applied=False,
            run_state=reserved_state,
        )
        == ()
    )

    # With invalid stage: also suppressed
    invalid_state = RunState(
        completion_reservations={"repo::10": {"issue_number": 10, "stage": "invalid"}}
    )
    assert (
        _status_repair_commands(
            report,
            scan,
            BLOCKED_WITH_RESOLVED_DEPENDENCIES,
            applied=False,
            run_state=invalid_state,
        )
        == ()
    )

    # With reservation for an unrelated issue (e.g. 99): not suppressed
    unrelated_state = RunState(
        completion_reservations={"repo::99": {"issue_number": 99, "stage": "reserved"}}
    )
    assert _status_repair_commands(
        report,
        scan,
        BLOCKED_WITH_RESOLVED_DEPENDENCIES,
        applied=False,
        run_state=unrelated_state,
    ) == (cmd,)

    # Without reservation: not suppressed
    empty_state = RunState()
    assert _status_repair_commands(
        report,
        scan,
        BLOCKED_WITH_RESOLVED_DEPENDENCIES,
        applied=False,
        run_state=empty_state,
    ) == (cmd,)


def test_precondition_holds_no_current_blocked_outcome():
    assert _precondition_holds(
        "no-current-blocked-outcome",
        labels=("status:blocked",),
        dependencies_declared=True,
        dependencies_resolved=True,
        has_current_blocked_outcome=False,
    )
    assert not _precondition_holds(
        "no-current-blocked-outcome",
        labels=("status:blocked",),
        dependencies_declared=True,
        dependencies_resolved=True,
        has_current_blocked_outcome=True,
    )
    assert not _precondition_holds(
        "no-current-blocked-outcome",
        labels=("status:blocked",),
        dependencies_declared=True,
        dependencies_resolved=True,
    )


def test_inspect_blocked_outcome_scenarios(tmp_path):
    task = make_task(2, subtask_id="task-b")
    claim_id = "claim-current"
    blocked_issue = make_issue(
        2,
        subtask_id="task-b",
        labels=("status:blocked",),
        body=(
            "## Footprint\n```yaml\nsubtask_id: task-b\nfootprint:\n  - src/foo.py\n"
            f"claim_id: {claim_id}\n```\n"
        ),
    )

    # 1. Matching blocked outcome -> holds = True, diagnostic present
    forge = MagicMock()
    forge.list_all_issue_comments.return_value = [
        {
            "body": OutcomeRecord(
                result="blocked",
                issue=2,
                reason="footprint-expansion-required",
                claim_id=claim_id,
            ).render(),
            "created_at": "2026-01-01T00:00:00Z",
        }
    ]
    forge.get_issue.return_value = blocked_issue
    config = DispatcherConfig(
        parent_issue_number=100,
        forge=forge,
        events_log_path=tmp_path / "events.jsonl",
    )

    has_blocked, diag = _inspect_blocked_outcome(task, config)
    assert has_blocked is True
    assert (
        diag
        == f"current blocked Outcome: reason=footprint-expansion-required, claim_id={claim_id}"
    )

    # 2. No outcome comment -> holds = False, no diagnostic
    forge.list_all_issue_comments.return_value = []
    has_blocked, diag = _inspect_blocked_outcome(task, config)
    assert has_blocked is False
    assert diag is None

    # 3. Outcome is "done" -> holds = False
    forge.list_all_issue_comments.return_value = [
        {
            "body": OutcomeRecord(result="done", issue=2).render(),
            "created_at": "2026-01-01T00:00:00Z",
        }
    ]
    has_blocked, diag = _inspect_blocked_outcome(task, config)
    assert has_blocked is False
    assert diag is None

    # 4. Outcome is blocked from an old claim generation -> holds = False
    forge.list_all_issue_comments.return_value = [
        {
            "body": OutcomeRecord(
                result="blocked",
                issue=2,
                reason="footprint-expansion-required",
                claim_id="claim-old",
            ).render(),
            "created_at": "2026-01-01T00:00:00Z",
        }
    ]
    has_blocked, diag = _inspect_blocked_outcome(task, config)
    assert has_blocked is False
    assert diag is None

    # 5. Comment fetching fails -> fail closed: holds = True, error diagnostic
    forge.list_all_issue_comments.side_effect = RuntimeError("network outage")
    has_blocked, diag = _inspect_blocked_outcome(task, config)
    assert has_blocked is True
    assert "network outage" in str(diag)

    # 6. Issue fetching fails -> fail closed
    forge.list_all_issue_comments.side_effect = None
    forge.list_all_issue_comments.return_value = [
        {
            "body": OutcomeRecord(
                result="blocked",
                issue=2,
                reason="footprint-expansion-required",
                claim_id=claim_id,
            ).render(),
            "created_at": "2026-01-01T00:00:00Z",
        }
    ]
    forge.get_issue.side_effect = RuntimeError("issue fetch error")
    has_blocked, diag = _inspect_blocked_outcome(task, config)
    assert has_blocked is True
    assert "issue fetch error" in str(diag)

    # 7. Footprint has no claim_id -> fail closed: holds = True, diagnostic
    forge.get_issue.side_effect = None
    forge.get_issue.return_value = make_issue(
        2,
        subtask_id="task-b",
        labels=("status:blocked",),
        body="## Footprint\n```yaml\nsubtask_id: task-b\nfootprint:\n  - src/foo.py\n```\n",
    )
    has_blocked, diag = _inspect_blocked_outcome(task, config)
    assert has_blocked is True
    assert "no claim_id" in str(diag)

    # 8. Footprint missing entirely -> fail closed: holds = True
    forge.get_issue.return_value = make_issue(
        2,
        subtask_id="task-b",
        labels=("status:blocked",),
        body="No footprint here at all",
    )
    has_blocked, diag = _inspect_blocked_outcome(task, config)
    assert has_blocked is True
    assert "footprint block missing" in str(diag)

    # 9. Footprint invalid YAML -> fail closed: holds = True
    forge.get_issue.return_value = make_issue(
        2,
        subtask_id="task-b",
        labels=("status:blocked",),
        body="## Footprint\n```yaml\n: invalid: [yaml\n```\n",
    )
    has_blocked, diag = _inspect_blocked_outcome(task, config)
    assert has_blocked is True
    assert "YAML parsing failed" in str(diag)

    # 10. Outcome has no claim_id -> fail closed: holds = True
    forge.list_all_issue_comments.return_value = [
        {
            "body": OutcomeRecord(
                result="blocked",
                issue=2,
                reason="footprint-expansion-required",
                claim_id=None,
            ).render(),
            "created_at": "2026-01-01T00:00:00Z",
        }
    ]
    forge.get_issue.return_value = blocked_issue
    has_blocked, diag = _inspect_blocked_outcome(task, config)
    assert has_blocked is True
    assert "it has no claim_id" in str(diag)


def _make_transition_command(subject_id: str = "2") -> RepairCommand:
    return RepairCommand(
        code=COMMAND_TRANSITION_LABEL,
        scope=ConsistencyScope.TASK,
        subject_id=subject_id,
        idempotency_key=f"status:{subject_id}:transition:status:queued",
        parameters=(
            ("new_label", StatusLabel.QUEUED),
            ("old_labels", (StatusLabel.BLOCKED,)),
            ("finding_code", BLOCKED_WITH_RESOLVED_DEPENDENCIES),
        ),
        preconditions=(
            "finding-certainty:known",
            "issue-open",
            "holds-primary-status:status:blocked",
            "dependencies-declared",
            "dependencies-resolved",
            "no-promotion-hold",
            "no-current-blocked-outcome",
        ),
    )


def test_does_not_promote_blocked_task_when_it_reported_blocked_outcome(
    tmp_path, in_memory_forge
):
    """Issue #1548: Task reporting blocked outcome stays in status:blocked."""
    claim_id = "claim-current"
    dep = make_task(1, subtask_id="dep", status_labels=("status:done",))
    blocked = make_task(
        2,
        subtask_id="task-b",
        status_labels=("status:blocked",),
        depends_on=("dep",),
    )
    in_memory_forge.seed_issue(
        make_issue(1, subtask_id="dep", labels=("status:done",), state="CLOSED")
    )
    in_memory_forge.seed_issue(
        make_issue(
            2,
            subtask_id="task-b",
            labels=("status:blocked",),
            depends_on=("dep",),
            body=(
                "## Footprint\n```yaml\nsubtask_id: task-b\nfootprint:\n  - src/foo.py\n"
                f"depends_on:\n  - dep\nclaim_id: {claim_id}\n```\n"
            ),
        )
    )
    in_memory_forge.create_issue_comment(
        2,
        OutcomeRecord(
            result="blocked",
            issue=2,
            reason="footprint-expansion-required",
            claim_id=claim_id,
        ).render(),
    )
    config = DispatcherConfig(
        parent_issue_number=100,
        run_state_path=tmp_path / "run_state.json",
        events_log_path=tmp_path / "events.jsonl",
        worktree_root=tmp_path / "worktrees",
        forge=in_memory_forge,
        apply=True,
    )
    now = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    result = execute_status_repair_command(
        _make_transition_command("2"),
        {1: dep, 2: blocked},
        completion_evidence=_CompletionEvidence(),
        config=config,
        now=now,
    )
    assert result.status is RepairStatus.SKIPPED
    assert any("current blocked Outcome" in diag for diag in result.diagnostics)
    assert in_memory_forge.get_issue_labels(2) == ("status:blocked",)


def test_promotes_blocked_task_when_latest_blocked_outcome_is_from_older_generation(
    tmp_path, in_memory_forge
):
    """Issue #1548: Task with blocked outcome from older generation promotes."""
    dep = make_task(1, subtask_id="dep", status_labels=("status:done",))
    blocked = make_task(
        2,
        subtask_id="task-b",
        status_labels=("status:blocked",),
        depends_on=("dep",),
    )
    in_memory_forge.seed_issue(
        make_issue(1, subtask_id="dep", labels=("status:done",), state="CLOSED")
    )
    in_memory_forge.seed_issue(
        make_issue(
            2,
            subtask_id="task-b",
            labels=("status:blocked",),
            depends_on=("dep",),
            body=(
                "## Footprint\n```yaml\nsubtask_id: task-b\nfootprint:\n  - src/foo.py\n"
                "depends_on:\n  - dep\nclaim_id: claim-new\n```\n"
            ),
        )
    )
    in_memory_forge.create_issue_comment(
        2,
        OutcomeRecord(
            result="blocked",
            issue=2,
            reason="footprint-expansion-required",
            claim_id="claim-old",
        ).render(),
    )
    config = DispatcherConfig(
        parent_issue_number=100,
        run_state_path=tmp_path / "run_state.json",
        events_log_path=tmp_path / "events.jsonl",
        worktree_root=tmp_path / "worktrees",
        forge=in_memory_forge,
        apply=True,
    )
    now = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    result = execute_status_repair_command(
        _make_transition_command("2"),
        {1: dep, 2: blocked},
        completion_evidence=_CompletionEvidence(),
        config=config,
        now=now,
    )
    assert result.status is RepairStatus.APPLIED
    assert in_memory_forge.get_issue_labels(2) == ("status:queued",)


def test_does_not_promote_blocked_task_when_comment_fetching_fails(
    tmp_path, in_memory_forge
):
    """Issue #1548: Failure to retrieve comments fails closed."""
    dep = make_task(1, subtask_id="dep", status_labels=("status:done",))
    blocked = make_task(
        2,
        subtask_id="task-b",
        status_labels=("status:blocked",),
        depends_on=("dep",),
    )
    in_memory_forge.seed_issue(
        make_issue(1, subtask_id="dep", labels=("status:done",), state="CLOSED")
    )
    in_memory_forge.seed_issue(
        make_issue(
            2,
            subtask_id="task-b",
            labels=("status:blocked",),
            depends_on=("dep",),
            body=(
                "## Footprint\n```yaml\nsubtask_id: task-b\nfootprint:\n  - src/foo.py\n"
                "depends_on:\n  - dep\nclaim_id: claim-current\n```\n"
            ),
        )
    )
    config = DispatcherConfig(
        parent_issue_number=100,
        run_state_path=tmp_path / "run_state.json",
        events_log_path=tmp_path / "events.jsonl",
        worktree_root=tmp_path / "worktrees",
        forge=in_memory_forge,
        apply=True,
    )
    with patch.object(
        in_memory_forge,
        "list_all_issue_comments",
        side_effect=RuntimeError("comment fetch failed"),
    ):
        now = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
        result = execute_status_repair_command(
            _make_transition_command("2"),
            {1: dep, 2: blocked},
            completion_evidence=_CompletionEvidence(),
            config=config,
            now=now,
        )
    assert result.status is RepairStatus.SKIPPED
    assert any("comment fetch failed" in diag for diag in result.diagnostics)
    assert in_memory_forge.get_issue_labels(2) == ("status:blocked",)


def _seed_parent(forge, number: int = 100) -> None:
    from orchestune.models import IssueRecord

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
):
    from orchestune.models import IssueRecord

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
    from orchestune.consistency.supervisor import ConsistencyMode
    from orchestune.dispatch import reconciliation
    from orchestune.dispatch.cycle import actions as cycle_actions
    from orchestune.dispatch.cycle import run as cycle_run
    from orchestune.dispatch.cycle.run import run_dispatch_cycle
    from orchestune.dispatch.phase import gc as gc_phase
    from orchestune.dispatch.phase import rebase as rebase_phase
    from orchestune.dispatch.phase import scheduling as scheduling_phase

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

    _seed_parent(in_memory_forge, 100)
    # 101: no deps, non-status label preserved -> queued
    in_memory_forge.seed_issue(
        _unlabeled_issue(101, "no-deps", labels=("priority:high", "area:core"))
    )
    # 102: unresolved/unknown dep target -> skipped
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
    # 103: missing subtask_id -> skipped
    in_memory_forge.seed_issue(_unlabeled_issue(103, None))
    # 104: promotion hold label -> skipped (cannot add queued)
    in_memory_forge.seed_issue(
        _unlabeled_issue(104, "held", labels=("ci:base-branch-red",))
    )
    # 105: different parent -> excluded
    in_memory_forge.seed_issue(_unlabeled_issue(105, "other-parent", parent=999))
    # 106: closed -> excluded
    in_memory_forge.seed_issue(_unlabeled_issue(106, "closed", state="CLOSED"))
    # 107: already single primary -> excluded
    in_memory_forge.seed_issue(
        _unlabeled_issue(107, "already-queued", labels=(StatusLabel.QUEUED,))
    )
    # 108: conflicting primaries -> conflict repair runs independently, not initialized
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
    # Conflict issue resolved independently by primary reconciliation, not initialized
    assert 108 not in by_issue
    assert in_memory_forge.get_issue_labels(108) == (StatusLabel.QUEUED,)


def test_status_initialization_concurrent_change_and_forge_failure(
    tmp_path, in_memory_forge, monkeypatch
):
    """Issue #2662: race, forge failure, and post-write unverified states never launch."""
    from orchestune.consistency.supervisor import ConsistencyMode
    from orchestune.dispatch import reconciliation
    from orchestune.dispatch.cycle import actions as cycle_actions
    from orchestune.dispatch.cycle import run as cycle_run
    from orchestune.dispatch.cycle.run import run_dispatch_cycle
    from orchestune.dispatch.phase import gc as gc_phase
    from orchestune.dispatch.phase import rebase as rebase_phase
    from orchestune.dispatch.phase import scheduling as scheduling_phase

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

    # Simulate another actor adding status:blocked to #201 right before apply writes.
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
    from orchestune.consistency.invariants.status import PRIMARY_STATUS_MISSING
    from orchestune.consistency.supervisor import ConsistencyMode
    from orchestune.dispatch import reconciliation
    from orchestune.dispatch.cycle import actions as cycle_actions
    from orchestune.dispatch.cycle import run as cycle_run
    from orchestune.dispatch.cycle.run import run_dispatch_cycle
    from orchestune.dispatch.phase import gc as gc_phase
    from orchestune.dispatch.phase import rebase as rebase_phase
    from orchestune.dispatch.phase import scheduling as scheduling_phase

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
    from orchestune.consistency.intents import IntentJournal
    from orchestune.consistency.models import (
        DesiredFact,
        IntentStatus,
        TransitionIntent,
    )
    from orchestune.consistency.supervisor import ConsistencyMode
    from orchestune.consistency.vocabulary import DESIRED_STATUS_LABEL
    from orchestune.dispatch import reconciliation
    from orchestune.dispatch.cycle import actions as cycle_actions
    from orchestune.dispatch.cycle import run as cycle_run
    from orchestune.dispatch.cycle.run import run_dispatch_cycle
    from orchestune.dispatch.phase import gc as gc_phase
    from orchestune.dispatch.phase import rebase as rebase_phase
    from orchestune.dispatch.phase import scheduling as scheduling_phase
    from orchestune.dispatch.status_repair import status_intent_journal_path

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

    # Seed an unrelated live intent for #402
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

    # Cycle 1: transient Forge failure leaves #401's own PLANNED intent live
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

    # Cycle 2: Forge recovered -> #401 resumes its own intent; #402 stays skipped
    second = run_dispatch_cycle(config)
    second_by = {e.issue_number: e for e in second.status_initializations}
    assert second_by[401].result == "applied"
    assert in_memory_forge.get_issue_labels(401) == (StatusLabel.QUEUED,)
    assert second_by[402].result == "skipped"
    assert in_memory_forge.get_issue_labels(402) == ()
