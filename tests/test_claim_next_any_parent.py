"""Tests for eligible EPIC board discovery and cross-EPIC ranking (`--any-parent` core)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from orchestune.claim import next_selector as next_selector_mod
from orchestune.claim.contracts import (
    ClaimFailureReason,
    ClaimOutcome,
    ClaimRequest,
    ClaimStage,
    OwnerKind,
)
from orchestune.claim.epic_board import (
    EPIC_HOLD_LABELS,
    discover_eligible_epics,
)
from orchestune.claim.lease_contracts import (
    LEASE_SCHEMA_VERSION,
    LeaseOperationResult,
    LeaseOpStatus,
    RemoteLeaseEntry,
    RemoteLeaseRecord,
    lease_ref_for_issue,
)
from orchestune.claim.next_selector import (
    run_claim_next_for_workspace,
    select_next_claim_candidate,
)
from orchestune.exit_codes import TaskExitCode
from orchestune.forge import ForgeError
from orchestune.infra.git_cli import RemoteRefReadError
from orchestune.issue_parsing import PARENT_MARKER
from orchestune.labels import EPIC_LABEL, StatusLabel
from orchestune.ledger.run_state import RunState
from orchestune.models import IssueRecord


def _epic(
    number: int,
    *,
    priority: str = "medium",
    extra_labels: tuple[str, ...] = (),
    blocked_by: tuple[int, ...] = (),
    state: str = "OPEN",
    title: str | None = None,
    body: str | None = None,
) -> IssueRecord:
    labels = (EPIC_LABEL, f"priority:{priority}", *extra_labels)
    return IssueRecord(
        number=number,
        title=title if title is not None else f"[EPIC] Board {number}",
        body=body if body is not None else f"Epic body\n\n{PARENT_MARKER}\n",
        labels=labels,
        created_at="2026-01-01T00:00:00Z",
        state=state,
        blocked_by=blocked_by,
    )


def _child(
    number: int,
    parent_number: int,
    *,
    priority: str = "medium",
    risk: bool = False,
    status: str = StatusLabel.QUEUED,
    footprint: tuple[str, ...] = ("orchestune/a.py",),
    depends_on: tuple[str, ...] = (),
    title: str | None = None,
    body_extra: str = "",
) -> IssueRecord:
    labels: list[str] = [status, f"priority:{priority}"]
    if risk:
        labels.append("risk:flagged")
    fp_yaml = ", ".join(footprint)
    deps_yaml = ", ".join(depends_on)
    body = (
        "## Footprint\n"
        "```yaml\n"
        f"subtask_id: task-{number}\n"
        f"footprint: [{fp_yaml}]\n"
        f"depends_on: [{deps_yaml}]\n"
        f"parent_issue_number: {parent_number}\n"
        "```\n"
        f"{body_extra}"
    )
    return IssueRecord(
        number=number,
        title=title if title is not None else f"[FEAT] Task {number}",
        body=body,
        labels=tuple(labels),
        created_at="2026-01-01T00:00:00Z",
        parent={"number": parent_number},
    )


class _FakeForge:
    def __init__(
        self,
        *,
        epics: list[IssueRecord] | None = None,
        sub_issues: dict[int, list[IssueRecord]] | None = None,
        issues_by_number: dict[int, IssueRecord] | None = None,
        in_progress: list[IssueRecord] | None = None,
        raise_on_label: Exception | None = None,
        raise_on_sub_issues: dict[int, Exception] | None = None,
        raise_on_get_issue: dict[int, Exception] | None = None,
    ) -> None:
        self._epics = list(epics or [])
        self._sub_issues = dict(sub_issues or {})
        self._issues_by_number = dict(issues_by_number or {})
        for ep in self._epics:
            self._issues_by_number.setdefault(ep.number, ep)
        for children in self._sub_issues.values():
            for ch in children:
                self._issues_by_number.setdefault(ch.number, ch)
        self._in_progress = list(in_progress or [])
        self._raise_on_label = raise_on_label
        self._raise_on_sub_issues = dict(raise_on_sub_issues or {})
        self._raise_on_get_issue = dict(raise_on_get_issue or {})

    def list_issues_by_label(
        self, label: str, state: str = "open", limit: int = 1000
    ) -> list[IssueRecord]:
        del state, limit
        if self._raise_on_label is not None:
            raise self._raise_on_label
        if label == EPIC_LABEL:
            return list(self._epics)
        if label == StatusLabel.IN_PROGRESS:
            return list(self._in_progress)
        return []

    def list_sub_issues(self, parent_issue_number: int | str) -> list[IssueRecord]:
        num = int(parent_issue_number)
        if num in self._raise_on_sub_issues:
            raise self._raise_on_sub_issues[num]
        return list(self._sub_issues.get(num, []))

    def get_issue(self, issue_number: int | str) -> IssueRecord | None:
        num = int(issue_number)
        if num in self._raise_on_get_issue:
            raise self._raise_on_get_issue[num]
        return self._issues_by_number.get(num)

    def list_open_prs(self) -> list[Any]:
        return []


@pytest.fixture(autouse=True)
def empty_parent_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    from orchestune.infra import git_cli

    monkeypatch.setattr(
        git_cli,
        "list_remote_parent_branch_numbers",
        lambda _: frozenset(),
    )


def _patch_no_remote_leases(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(next_selector_mod, "has_origin_remote", lambda _root: False)


def _dummy_claim_fn(req: ClaimRequest) -> ClaimOutcome:
    return ClaimOutcome(
        success=True,
        issue_number=req.issue_number,
        claim_id=req.claim_id,
        branch=f"task/issue-{req.issue_number}",
        worktree_path=Path(f"/tmp/wt-{req.issue_number}"),
        base_ref="parent/issue-100",
        owner_kind=OwnerKind.INTERACTIVE,
        stage=ClaimStage.COMPLETED,
    )


def test_discover_eligible_epics_filters_and_ranks_deterministically() -> None:
    blocker_open = IssueRecord(
        number=50,
        title="Open blocker",
        body="",
        labels=(),
        created_at="2026-01-01T00:00:00Z",
        state="OPEN",
    )
    blocker_closed = IssueRecord(
        number=51,
        title="Closed blocker",
        body="",
        labels=(),
        created_at="2026-01-01T00:00:00Z",
        state="CLOSED",
    )
    forge = _FakeForge(
        epics=[
            _epic(300, priority="low", extra_labels=("board:open",)),
            _epic(102, priority="high", extra_labels=("board:open",), blocked_by=(51,)),
            _epic(101, priority="high", extra_labels=("board:open",)),
            _epic(103, priority="high", title="Not an epic title", body="plain"),
            _epic(
                104,
                priority="high",
                extra_labels=(StatusLabel.BLOCKED_HUMAN_REVIEW, "board:open"),
            ),
            _epic(
                105,
                priority="high",
                extra_labels=("board:open",),
                blocked_by=(50,),
            ),
            _epic(
                106,
                priority="high",
                extra_labels=("board:open",),
                blocked_by=(999,),
            ),  # unresolvable -> fail-closed
            _epic(107, priority="high", extra_labels=("board:other",)),
        ],
        issues_by_number={50: blocker_open, 51: blocker_closed},
    )

    result = discover_eligible_epics(forge, parent_labels=("board:open",))

    assert [e.number for e in result.epics] == [101, 102, 300]
    skip_by_issue = {s.issue_number: s.reason for s in result.skips}
    assert skip_by_issue[103] == "not_epic_issue"
    assert skip_by_issue[104] == "epic_held"
    assert skip_by_issue[105] == "epic_blocked"
    assert skip_by_issue[106] == "epic_blocked"
    assert skip_by_issue[107] == "parent_label_mismatch"
    started = discover_eligible_epics(
        forge,
        parent_labels=("board:open",),
        in_progress_parents={300, 104, 105, 106, 107},
    )
    assert [e.number for e in started.epics] == [300, 101, 102]
    assert started.skips == result.skips


@pytest.mark.parametrize("hold_label", sorted(EPIC_HOLD_LABELS))
def test_discover_eligible_epics_excludes_all_hold_labels(hold_label: str) -> None:
    forge = _FakeForge(epics=[_epic(200, extra_labels=(hold_label,))])
    result = discover_eligible_epics(forge)
    assert result.epics == ()
    assert len(result.skips) == 1
    assert result.skips[0].issue_number == 200
    assert result.skips[0].reason == "epic_held"


def test_discover_eligible_epics_fail_closed_on_blocker_forge_error() -> None:
    forge = _FakeForge(
        epics=[_epic(201, blocked_by=(777,))],
        raise_on_get_issue={777: ForgeError("api error")},
    )
    result = discover_eligible_epics(forge)
    assert result.epics == ()
    assert result.skips[0].issue_number == 201
    assert result.skips[0].reason == "epic_blocked"


def test_any_parent_cross_epic_deterministic_ranking(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_no_remote_leases(monkeypatch)
    epic_high_1 = _epic(100, priority="high")
    epic_high_2 = _epic(110, priority="high")
    epic_med = _epic(90, priority="medium")

    # Even though epic 90 has lower issue number and a high-priority child,
    # epic 100 (priority=high) beats epic 90 (priority=medium).
    # Between epic 100 and epic 110 (both priority=high), epic 100 (smaller number) wins.
    # Inside epic 100, child 1002 (priority=high, risk=True) beats 1001 (priority=low).
    forge = _FakeForge(
        epics=[epic_med, epic_high_2, epic_high_1],
        sub_issues={
            90: [_child(901, 90, priority="high")],
            110: [_child(1101, 110, priority="high")],
            100: [
                _child(1001, 100, priority="low", footprint=("a.py",)),
                _child(1002, 100, priority="high", risk=True, footprint=("b.py",)),
                _child(1003, 100, priority="high", risk=False, footprint=("c.py",)),
            ],
        },
    )

    outcome = run_claim_next_for_workspace(
        repository_root=tmp_path,
        run_state=RunState(),
        forge=forge,
        parent_issue_number=None,
        any_parent=True,
        apply=False,
        ttl_seconds=3600,
        claim_fn=_dummy_claim_fn,
    )

    assert outcome.success is True
    assert outcome.issue_number == 1002
    assert outcome.parent_issue_number == 100
    assert outcome.selection_reason is not None
    assert "100" in outcome.selection_reason


def test_any_parent_falls_back_to_next_epic_when_top_epic_children_skipped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(next_selector_mod, "has_origin_remote", lambda _root: True)
    lease_1001 = RemoteLeaseEntry(
        ref=lease_ref_for_issue(1001),
        commit_sha="deadbeef",
        record=RemoteLeaseRecord(
            schema_version=LEASE_SCHEMA_VERSION,
            issue_number=1001,
            parent_issue_number=100,
            owner_kind=OwnerKind.INTERACTIVE.value,
            claim_id="claim-other",
            worker_id="other-worker",
            footprint=("shared.py",),
            shared_contract=None,
            acquired_at="2026-01-01T00:00:00Z",
            expires_at="2099-01-01T00:00:00Z",
        ),
    )
    monkeypatch.setattr(
        next_selector_mod, "list_remote_leases", lambda _root: (lease_1001,)
    )

    epic_100 = _epic(100, priority="high")
    epic_200 = _epic(200, priority="medium")
    forge = _FakeForge(
        epics=[epic_100, epic_200],
        sub_issues={
            100: [
                # 1001 has active remote lease; 1002 has footprint conflict with 1001;
                # 1003 depends on 1001 (unresolved).
                _child(1001, 100, footprint=("shared.py",)),
                _child(1002, 100, footprint=("shared.py",)),
                _child(1003, 100, footprint=("other.py",), depends_on=("task-1001",)),
            ],
            200: [
                _child(2001, 200, footprint=("clean.py",)),
            ],
        },
    )

    outcome = run_claim_next_for_workspace(
        repository_root=tmp_path,
        run_state=RunState(),
        forge=forge,
        parent_issue_number=None,
        any_parent=True,
        apply=False,
        ttl_seconds=3600,
        claim_fn=_dummy_claim_fn,
    )

    assert outcome.success is True
    assert outcome.issue_number == 2001
    assert outcome.parent_issue_number == 200
    skip_reasons = {s.issue_number: s.reason for s in outcome.skips}
    assert skip_reasons[1001] == "remote_lease_held"
    assert skip_reasons[1002] == "remote_lease_footprint_conflict"
    assert skip_reasons[1003] == "dependency_unresolved"


def test_any_parent_returns_no_eligible_task_when_zero_epics(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_no_remote_leases(monkeypatch)
    forge = _FakeForge(epics=[])

    outcome = run_claim_next_for_workspace(
        repository_root=tmp_path,
        run_state=RunState(),
        forge=forge,
        parent_issue_number=None,
        any_parent=True,
        apply=False,
        ttl_seconds=3600,
        claim_fn=_dummy_claim_fn,
    )

    assert outcome.success is False
    assert outcome.failure is not None
    assert outcome.failure.reason is ClaimFailureReason.NO_ELIGIBLE_TASK
    assert int(outcome.failure.exit_code) == int(TaskExitCode.NO_ELIGIBLE_TASK)


def test_any_parent_skips_child_that_is_also_a_parent_issue(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_no_remote_leases(monkeypatch)
    epic_100 = _epic(100, priority="high")
    nested_epic_child = _child(
        1001,
        100,
        priority="high",
        title="[EPIC] Nested Epic",
        body_extra=f"\n{PARENT_MARKER}\n",
    )
    normal_child = _child(1002, 100, priority="low", footprint=("leaf.py",))
    forge = _FakeForge(
        epics=[epic_100],
        sub_issues={100: [nested_epic_child, normal_child]},
    )

    outcome = run_claim_next_for_workspace(
        repository_root=tmp_path,
        run_state=RunState(),
        forge=forge,
        parent_issue_number=None,
        any_parent=True,
        apply=False,
        ttl_seconds=3600,
        claim_fn=_dummy_claim_fn,
    )

    assert outcome.success is True
    assert outcome.issue_number == 1002
    assert any(
        s.issue_number == 1001 and s.reason == "parent_issue_not_claimable"
        for s in outcome.skips
    )


def test_any_parent_fail_closed_on_forge_and_lease_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_no_remote_leases(monkeypatch)
    forge_err = _FakeForge(raise_on_label=ForgeError("network down"))
    outcome_forge = run_claim_next_for_workspace(
        repository_root=tmp_path,
        run_state=RunState(),
        forge=forge_err,
        parent_issue_number=None,
        any_parent=True,
        apply=False,
        ttl_seconds=3600,
        claim_fn=_dummy_claim_fn,
    )
    assert outcome_forge.success is False
    assert outcome_forge.failure is not None
    assert outcome_forge.failure.reason is ClaimFailureReason.FORGE_UNAVAILABLE

    monkeypatch.setattr(next_selector_mod, "has_origin_remote", lambda _root: True)
    monkeypatch.setattr(
        next_selector_mod,
        "list_remote_leases",
        lambda _root: (_ for _ in ()).throw(RemoteRefReadError("502")),
    )
    forge_ok = _FakeForge(
        epics=[_epic(100)],
        sub_issues={100: [_child(1001, 100)]},
    )
    outcome_lease = run_claim_next_for_workspace(
        repository_root=tmp_path,
        run_state=RunState(),
        forge=forge_ok,
        parent_issue_number=None,
        any_parent=True,
        apply=False,
        ttl_seconds=3600,
        claim_fn=_dummy_claim_fn,
    )
    assert outcome_lease.success is False
    assert outcome_lease.failure is not None
    assert outcome_lease.failure.reason is ClaimFailureReason.GIT_FETCH_FAILED


def test_any_parent_apply_sets_parent_issue_number_and_selection_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(next_selector_mod, "has_origin_remote", lambda _root: True)
    monkeypatch.setattr(next_selector_mod, "list_remote_leases", lambda _root: ())
    monkeypatch.setattr(
        next_selector_mod,
        "acquire_remote_lease",
        lambda _root, rec: LeaseOperationResult(
            status=LeaseOpStatus.ACQUIRED,
            ref=lease_ref_for_issue(rec.issue_number),
            commit_sha="abc123",
        ),
    )
    forge = _FakeForge(
        epics=[_epic(100, priority="high")],
        sub_issues={100: [_child(1001, 100, priority="high")]},
    )

    outcome = run_claim_next_for_workspace(
        repository_root=tmp_path,
        run_state=RunState(),
        forge=forge,
        parent_issue_number=None,
        any_parent=True,
        apply=True,
        ttl_seconds=3600,
        claim_fn=_dummy_claim_fn,
    )

    assert outcome.success is True
    assert outcome.issue_number == 1001
    assert outcome.parent_issue_number == 100
    assert outcome.selection_reason is not None
    assert "100" in outcome.selection_reason
    assert select_next_claim_candidate is not None


def test_discover_eligible_epics_excludes_blocker_called_process_error_without_aborting() -> (
    None
):
    forge = _FakeForge(
        epics=[
            _epic(201, priority="high", blocked_by=(777,)),
            _epic(202, priority="medium"),
        ],
        raise_on_get_issue={
            777: subprocess.CalledProcessError(1, ["gh", "issue", "view", "777"])
        },
    )
    result = discover_eligible_epics(forge)
    assert [e.number for e in result.epics] == [202]
    assert len(result.skips) == 1
    assert result.skips[0].issue_number == 201
    assert result.skips[0].reason == "epic_blocked"


@pytest.mark.parametrize(
    ("apply", "conflict"), [(False, False), (True, False), (True, True)]
)
def test_started_parent_selection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, apply: bool, conflict: bool
) -> None:
    from unittest.mock import Mock

    from orchestune.infra import git_cli

    probe = Mock(return_value=frozenset({200}))
    monkeypatch.setattr(git_cli, "list_remote_parent_branch_numbers", probe)
    monkeypatch.setattr(next_selector_mod, "has_origin_remote", lambda _: True)
    monkeypatch.setattr(next_selector_mod, "list_remote_leases", lambda _: ())

    def acquire(root: Path, rec: Any) -> LeaseOperationResult:
        status = (
            LeaseOpStatus.CONFLICT
            if conflict and rec.issue_number == 201
            else LeaseOpStatus.ACQUIRED
        )
        return LeaseOperationResult(
            status=status,
            ref=lease_ref_for_issue(rec.issue_number),
            commit_sha="abc123",
        )

    monkeypatch.setattr(next_selector_mod, "acquire_remote_lease", acquire)
    forge = _FakeForge(
        epics=[_epic(100, priority="high"), _epic(200, priority="low")],
        sub_issues={n: [_child(n + 1, n, priority="low")] for n in (100, 200)},
    )
    outcome = run_claim_next_for_workspace(
        repository_root=tmp_path,
        run_state=RunState(),
        forge=forge,
        parent_issue_number=None,
        any_parent=True,
        apply=apply,
        ttl_seconds=3600,
        claim_fn=_dummy_claim_fn,
    )
    assert outcome.issue_number == (101 if conflict else 201)
    assert ("in_progress=true" in (outcome.selection_reason or "")) is (not conflict)
    probe.assert_called_once_with(tmp_path)


def test_parent_probe_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from unittest.mock import Mock

    from orchestune.infra import git_cli

    probe = Mock(side_effect=git_cli.RemoteRefReadError("secret"))
    monkeypatch.setattr(git_cli, "list_remote_parent_branch_numbers", probe)
    outcome = run_claim_next_for_workspace(
        repository_root=tmp_path,
        run_state=RunState(),
        forge=_FakeForge(epics=[]),
        parent_issue_number=None,
        any_parent=True,
        apply=False,
        ttl_seconds=3600,
        claim_fn=_dummy_claim_fn,
    )
    assert (
        outcome.failure
        and outcome.failure.reason == ClaimFailureReason.GIT_FETCH_FAILED
    )
    assert "secret" not in str(outcome.failure)


@pytest.mark.parametrize("parent", [None, 100])
def test_non_any_parent_skips_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parent: int | None
) -> None:
    from unittest.mock import Mock

    from orchestune.claim.epic_board import resolve_workspace_candidates
    from orchestune.infra import git_cli

    probe = Mock(side_effect=AssertionError)
    monkeypatch.setattr(git_cli, "list_remote_parent_branch_numbers", probe)
    resolve_workspace_candidates(
        _FakeForge(), parent, False, (), repository_root=tmp_path
    )
    probe.assert_not_called()
