"""Tests for EPIC queue discovery foundation (#2373)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from orchestune.forge import (
    BootstrapResult,
    ForgeError,
    GitHubForge,
    IssueForge,
    LabelSpec,
)
from orchestune.issue_parsing import BASE_PRIORITY, PARENT_MARKER
from orchestune.labels import ALL_STATUS_LABELS, EPIC_LABEL, StatusLabel
from orchestune.models import IssueRecord
from orchestune.provisioning.parent import _resolve_parent_issue
from orchestune.provisioning.plan import PlanMetadata, _parent_body
from tests.test_provisioning_support import FakeForge


def _epic(
    number: int,
    *,
    title: str | None = None,
    body: str | None = None,
    labels: tuple[str, ...] = (EPIC_LABEL,),
    state: str = "OPEN",
    blocked_by: tuple[int, ...] = (),
) -> IssueRecord:
    return IssueRecord(
        number=number,
        title=title if title is not None else f"[EPIC] Epic #{number}",
        body=body if body is not None else f"Overview\n\n{PARENT_MARKER}\n",
        labels=labels,
        created_at="2026-12-01T00:00:00Z",
        state=state,
        blocked_by=blocked_by,
    )


class TestEpicLabelContract:
    def test_epic_label_constant_and_isolation_from_status_labels(self) -> None:
        import orchestune.labels as labels_mod

        assert EPIC_LABEL == "orchestune:epic"
        assert "EPIC_LABEL" in labels_mod.__all__
        assert EPIC_LABEL not in ALL_STATUS_LABELS
        assert EPIC_LABEL not in {member.value for member in StatusLabel}


class TestProvisionParentEpicLabel:
    def test_derived_new_parent_receives_epic_label(self, tmp_path: Path) -> None:
        plan_path = tmp_path / "plan.md"
        plan_path.write_text(
            "---\ntitle: 'New Epic'\nparent_issue_number: null\nsubtasks: []\n---\n",
            encoding="utf-8",
        )
        forge = FakeForge()
        metadata = PlanMetadata(
            title="New Epic", parent_issue_number=None, description=""
        )

        number, _ = _resolve_parent_issue(forge, metadata, plan_path)

        assert EPIC_LABEL in forge.issues[number]["labels"]

    def test_derived_reused_parent_receives_missing_epic_label(
        self, tmp_path: Path
    ) -> None:
        plan_path = tmp_path / "plan.md"
        plan_path.write_text(
            "---\ntitle: 'Existing Epic'\nparent_issue_number: null\nsubtasks: []\n---\n",
            encoding="utf-8",
        )
        forge = FakeForge()
        existing = forge.create_issue(
            "[EPIC] Existing Epic", _parent_body("Existing Epic")
        )
        metadata = PlanMetadata(
            title="Existing Epic", parent_issue_number=None, description=""
        )

        number, _ = _resolve_parent_issue(forge, metadata, plan_path)

        assert number == existing
        assert EPIC_LABEL in forge.issues[existing]["labels"]

    def test_derived_reused_parent_skips_add_label_when_already_present(
        self, tmp_path: Path
    ) -> None:
        plan_path = tmp_path / "plan.md"
        plan_path.write_text(
            "---\ntitle: 'Labeled Epic'\nparent_issue_number: null\nsubtasks: []\n---\n",
            encoding="utf-8",
        )

        class TrackingForge(FakeForge):
            def __init__(self) -> None:
                super().__init__()
                self.add_label_calls: list[tuple[int, str]] = []

            def add_label(self, issue_number: int | str, label: str) -> None:
                self.add_label_calls.append((int(issue_number), label))
                super().add_label(issue_number, label)

        forge = TrackingForge()
        existing = forge.create_issue(
            "[EPIC] Labeled Epic",
            _parent_body("Labeled Epic"),
            labels=(EPIC_LABEL,),
        )
        metadata = PlanMetadata(
            title="Labeled Epic", parent_issue_number=None, description=""
        )

        number, _ = _resolve_parent_issue(forge, metadata, plan_path)

        assert number == existing
        assert forge.add_label_calls == []

    def test_explicit_adopted_parent_receives_epic_label(self, tmp_path: Path) -> None:
        plan_path = tmp_path / "plan.md"
        plan_path.write_text(
            "---\ntitle: 'Adopted Epic'\nparent_issue_number: null\nsubtasks: []\n---\n",
            encoding="utf-8",
        )
        forge = FakeForge()
        existing = forge.create_issue("Human-filed epic", "Description.")
        metadata = PlanMetadata(
            title="Adopted Epic", parent_issue_number=None, description=""
        )

        number, _ = _resolve_parent_issue(
            forge, metadata, plan_path, explicit_parent_issue=existing
        )

        assert number == existing
        assert EPIC_LABEL in forge.issues[existing]["labels"]

    def test_explicit_adopted_parent_skips_add_label_when_already_present(
        self, tmp_path: Path
    ) -> None:
        plan_path = tmp_path / "plan.md"
        plan_path.write_text(
            "---\ntitle: 'Adopted Epic'\nparent_issue_number: null\nsubtasks: []\n---\n",
            encoding="utf-8",
        )

        class TrackingForge(FakeForge):
            def __init__(self) -> None:
                super().__init__()
                self.add_label_calls: list[tuple[int, str]] = []

            def add_label(self, issue_number: int | str, label: str) -> None:
                self.add_label_calls.append((int(issue_number), label))
                super().add_label(issue_number, label)

        forge = TrackingForge()
        existing = forge.create_issue(
            "[EPIC] Adopted Epic",
            _parent_body("Adopted Epic"),
            labels=(EPIC_LABEL,),
        )
        metadata = PlanMetadata(
            title="Adopted Epic", parent_issue_number=None, description=""
        )

        number, _ = _resolve_parent_issue(
            forge, metadata, plan_path, explicit_parent_issue=existing
        )

        assert number == existing
        assert forge.add_label_calls == []

    def test_missing_repo_label_ensures_label_and_retries_add_label(
        self, tmp_path: Path
    ) -> None:
        plan_path = tmp_path / "plan.md"
        plan_path.write_text(
            "---\ntitle: 'Ensure Label Epic'\nparent_issue_number: null\nsubtasks: []\n---\n",
            encoding="utf-8",
        )

        class MissingLabelForge(FakeForge):
            def __init__(self) -> None:
                super().__init__()
                self.label_exists = False
                self.ensured_specs: list[tuple[LabelSpec, ...]] = []
                self.add_attempts = 0

            def ensure_labels(self, labels: tuple[LabelSpec, ...]) -> BootstrapResult:
                self.ensured_specs.append(labels)
                self.label_exists = True
                return BootstrapResult(
                    created_labels=tuple(spec.name for spec in labels),
                    existing_labels=(),
                )

            def add_label(self, issue_number: int | str, label: str) -> None:
                self.add_attempts += 1
                if not self.label_exists:
                    raise subprocess.CalledProcessError(
                        1,
                        ["gh", "issue", "edit"],
                        stderr=f"could not add label: '{label}' not found",
                    )
                super().add_label(issue_number, label)

        forge = MissingLabelForge()
        metadata = PlanMetadata(
            title="Ensure Label Epic", parent_issue_number=None, description=""
        )

        number, _ = _resolve_parent_issue(forge, metadata, plan_path)

        assert forge.add_attempts == 2
        assert len(forge.ensured_specs) == 1
        assert forge.ensured_specs[0][0].name == EPIC_LABEL
        assert EPIC_LABEL in forge.issues[number]["labels"]

    def test_add_label_error_propagates_when_ensure_labels_unavailable(
        self, tmp_path: Path
    ) -> None:
        plan_path = tmp_path / "plan.md"
        plan_path.write_text(
            "---\ntitle: 'No Admin Forge'\nparent_issue_number: null\nsubtasks: []\n---\n",
            encoding="utf-8",
        )

        class FailingAddLabelForge(FakeForge):
            def add_label(self, issue_number: int | str, label: str) -> None:
                raise ForgeError("label add failed")

        forge = FailingAddLabelForge()
        metadata = PlanMetadata(
            title="No Admin Forge", parent_issue_number=None, description=""
        )

        with pytest.raises(ForgeError, match="label add failed"):
            _resolve_parent_issue(forge, metadata, plan_path)


class TestFindOpenEpicIssues:
    def test_calls_gh_issue_list_once_and_parses_blocked_by(self) -> None:
        payload = [
            {
                "number": 2100,
                "title": "[EPIC] Queue Foundation",
                "body": f"Details\n\n{PARENT_MARKER}\n",
                "labels": [{"name": EPIC_LABEL}, {"name": "priority:high"}],
                "createdAt": "2026-12-01T10:00:00Z",
                "parent": None,
                "blockedBy": {"nodes": [{"number": 2099}, {"number": 2050}]},
                "state": "OPEN",
            },
            {
                "number": 2101,
                "title": "[EPIC] Followup",
                "body": f"Body\n\n{PARENT_MARKER}",
                "labels": [],
                "createdAt": "2026-12-02T10:00:00Z",
                "parent": {"number": 2000},
                "blockedBy": None,
                "state": "OPEN",
            },
        ]
        forge = GitHubForge()
        assert isinstance(forge, IssueForge)

        with patch.object(forge, "_run", return_value=json.dumps(payload)) as mock_run:
            issues = forge.find_open_epic_issues(limit=50)

        mock_run.assert_called_once_with(
            [
                "gh",
                "issue",
                "list",
                "--state",
                "open",
                "--limit",
                "50",
                "--search",
                '"orchestune:decomposition-plan-parent" in:body',
                "--json",
                "number,title,body,labels,createdAt,parent,blockedBy,state",
            ]
        )
        assert len(issues) == 2
        assert issues[0].number == 2100
        assert issues[0].labels == (EPIC_LABEL, "priority:high")
        assert issues[0].blocked_by == (2099, 2050)
        assert issues[0].state == "OPEN"
        assert issues[1].number == 2101
        assert issues[1].parent == {"number": 2000}
        assert issues[1].blocked_by == ()

    @pytest.mark.parametrize("bad_limit", [0, -5, True])
    def test_rejects_invalid_limit(self, bad_limit: int) -> None:
        forge = GitHubForge()
        with pytest.raises(ValueError, match="limit"):
            forge.find_open_epic_issues(limit=bad_limit)


class TestSelectNextEpic:
    def test_enums_and_parity_with_issue_parsing(self) -> None:
        from orchestune.dispatch.queue_contracts import (
            _BASE_PRIORITY,
            _PARENT_MARKER,
            EpicQueueMode,
            EpicQueuePolicy,
            EpicSelectionStatus,
        )

        assert EpicQueueMode.SINGLE == "single"
        assert EpicQueueMode.EXPLICIT == "explicit"
        assert EpicQueueMode.AUTO == "auto"
        assert EpicQueuePolicy.STRICT_SERIAL == "strict_serial"
        assert EpicSelectionStatus.SELECTED == "selected"
        assert EpicSelectionStatus.EMPTY == "empty"
        assert EpicSelectionStatus.ALL_BLOCKED == "all_blocked"
        assert dict(_BASE_PRIORITY) == BASE_PRIORITY
        assert _PARENT_MARKER == PARENT_MARKER

    def test_sorts_by_priority_desc_then_issue_number_asc(self) -> None:
        from orchestune.dispatch.queue_contracts import (
            EpicSelectionStatus,
            select_next_epic,
        )

        candidates = [
            _epic(30, labels=(EPIC_LABEL, "priority:low")),
            _epic(20, labels=(EPIC_LABEL,)),
            _epic(15, labels=(EPIC_LABEL, "priority:medium")),
            _epic(25, labels=(EPIC_LABEL, "priority:high")),
            _epic(10, labels=(EPIC_LABEL, "priority:high")),
        ]

        result = select_next_epic(candidates, resolve_blocker_state=lambda _: "CLOSED")

        assert result.status is EpicSelectionStatus.SELECTED
        assert result.selected is not None
        assert result.selected.number == 10
        assert [item.number for item in result.eligible] == [10, 25, 15, 20, 30]
        assert result.skipped == ()

    def test_unknown_priority_falls_back_to_medium(self) -> None:
        from orchestune.dispatch.queue_contracts import (
            EpicSelectionStatus,
            select_next_epic,
        )

        candidates = [
            _epic(10, labels=(EPIC_LABEL, "priority:low")),
            _epic(20, labels=(EPIC_LABEL, "priority:urgent")),
            _epic(30, labels=(EPIC_LABEL, "priority:high")),
            _epic(15, labels=(EPIC_LABEL, "priority:high", "priority:unknown")),
        ]

        result = select_next_epic(candidates, resolve_blocker_state=lambda _: "CLOSED")

        assert result.status is EpicSelectionStatus.SELECTED
        assert result.selected is not None
        assert result.selected.number == 30
        # 15 and 20 both fall back to medium (2.0), ordered by issue number 15 < 20, ahead of low (10)
        assert [item.number for item in result.eligible] == [30, 15, 20, 10]

    def test_excludes_non_epic_and_closed_issues(self) -> None:
        from orchestune.dispatch.queue_contracts import (
            EpicSelectionStatus,
            EpicSkippedCandidate,
            select_next_epic,
        )

        candidates = [
            _epic(1, state="CLOSED"),
            _epic(2, title="[FEAT] Not an epic"),
            _epic(3, body="Missing parent marker"),
            _epic(4),
        ]

        result = select_next_epic(candidates, resolve_blocker_state=lambda _: "CLOSED")

        assert result.status is EpicSelectionStatus.SELECTED
        assert result.selected is not None
        assert result.selected.number == 4
        assert result.skipped == (
            EpicSkippedCandidate(issue_number=1, reason="not_epic"),
            EpicSkippedCandidate(issue_number=2, reason="not_epic"),
            EpicSkippedCandidate(issue_number=3, reason="not_epic"),
        )

    @pytest.mark.parametrize(
        "hold_label",
        [
            StatusLabel.BLOCKED_HUMAN_REVIEW,
            StatusLabel.EXTERNAL_LOCK,
            StatusLabel.MANUAL_MERGE_REQUIRED,
        ],
    )
    def test_excludes_hold_labels(self, hold_label: StatusLabel) -> None:
        from orchestune.dispatch.queue_contracts import (
            EpicSelectionStatus,
            EpicSkippedCandidate,
            select_next_epic,
        )

        candidates = [
            _epic(10, labels=(EPIC_LABEL, "priority:high", hold_label)),
            _epic(20, labels=(EPIC_LABEL, "priority:low")),
        ]

        result = select_next_epic(candidates, resolve_blocker_state=lambda _: "CLOSED")

        assert result.status is EpicSelectionStatus.SELECTED
        assert result.selected is not None
        assert result.selected.number == 20
        assert result.skipped == (
            EpicSkippedCandidate(issue_number=10, reason="hold_label"),
        )

    def test_in_list_open_blocker_skips_without_calling_resolver(self) -> None:
        from orchestune.dispatch.queue_contracts import (
            EpicSelectionStatus,
            EpicSkippedCandidate,
            select_next_epic,
        )

        calls: list[int] = []

        def resolver(issue_number: int) -> str | None:
            calls.append(issue_number)
            return "CLOSED"

        candidates = [
            _epic(10, labels=(EPIC_LABEL, "priority:low")),
            _epic(20, labels=(EPIC_LABEL, "priority:high"), blocked_by=(10,)),
        ]

        result = select_next_epic(candidates, resolve_blocker_state=resolver)

        assert calls == []
        assert result.status is EpicSelectionStatus.SELECTED
        assert result.selected is not None
        assert result.selected.number == 10
        assert result.skipped == (
            EpicSkippedCandidate(issue_number=20, reason="blocked_by_open"),
        )

    def test_external_blocker_open_closed_and_none_fail_closed(self) -> None:
        from orchestune.dispatch.queue_contracts import (
            EpicSelectionStatus,
            EpicSkippedCandidate,
            select_next_epic,
        )

        states: dict[int, str | None] = {
            901: "CLOSED",
            902: "OPEN",
            903: None,
        }
        calls: list[int] = []

        def resolver(issue_number: int) -> str | None:
            calls.append(issue_number)
            return states.get(issue_number)

        candidates = [
            _epic(10, blocked_by=(901,)),
            _epic(11, blocked_by=(902,)),
            _epic(12, blocked_by=(903,)),
            _epic(13, blocked_by=(901, 902)),
        ]

        result = select_next_epic(candidates, resolve_blocker_state=resolver)

        assert result.status is EpicSelectionStatus.SELECTED
        assert result.selected is not None
        assert result.selected.number == 10
        assert result.skipped == (
            EpicSkippedCandidate(issue_number=11, reason="blocked_by_open"),
            EpicSkippedCandidate(issue_number=12, reason="blocked_by_open"),
            EpicSkippedCandidate(issue_number=13, reason="blocked_by_open"),
        )
        # Memoized within select_next_epic: each unique external blocker queried once
        assert calls == [901, 902, 903]

    def test_empty_vs_all_blocked_status(self) -> None:
        from orchestune.dispatch.queue_contracts import (
            EpicSelectionStatus,
            EpicSkippedCandidate,
            select_next_epic,
        )

        empty_zero = select_next_epic([], resolve_blocker_state=lambda _: "CLOSED")
        assert empty_zero.status is EpicSelectionStatus.EMPTY
        assert empty_zero.selected is None
        assert empty_zero.eligible == ()
        assert empty_zero.skipped == ()

        empty_non_epic = select_next_epic(
            [_epic(1, state="CLOSED"), _epic(2, title="Plain issue")],
            resolve_blocker_state=lambda _: "CLOSED",
        )
        assert empty_non_epic.status is EpicSelectionStatus.EMPTY
        assert empty_non_epic.selected is None
        assert len(empty_non_epic.skipped) == 2

        all_blocked = select_next_epic(
            [
                _epic(10, labels=(EPIC_LABEL, StatusLabel.EXTERNAL_LOCK)),
                _epic(20, blocked_by=(999,)),
            ],
            resolve_blocker_state=lambda _: "OPEN",
        )
        assert all_blocked.status is EpicSelectionStatus.ALL_BLOCKED
        assert all_blocked.selected is None
        assert all_blocked.eligible == ()
        assert all_blocked.skipped == (
            EpicSkippedCandidate(issue_number=10, reason="hold_label"),
            EpicSkippedCandidate(issue_number=20, reason="blocked_by_open"),
        )

    def test_unsupported_policy_raises_value_error(self) -> None:
        from orchestune.dispatch.queue_contracts import select_next_epic

        with pytest.raises(ValueError, match="Unsupported EpicQueuePolicy"):
            select_next_epic(
                [_epic(10)],
                resolve_blocker_state=lambda _: "CLOSED",
                policy="unknown_policy",  # type: ignore[arg-type]
            )


def test_started_epic_order_and_filters() -> None:
    from orchestune.dispatch.queue_contracts import select_next_epic

    candidates = [
        _epic(n, labels=("priority:" + p,))
        for n, p in enumerate(["high", "low", "medium", "medium", "high"], 1)
    ]
    candidates.extend(
        [_epic(6, blocked_by=(99,)), _epic(7, labels=(StatusLabel.EXTERNAL_LOCK,))]
    )
    result = select_next_epic(
        candidates,
        resolve_blocker_state=lambda _: None,
        in_progress_parents=range(2, 8),
    )
    assert [e.number for e in result.eligible] == [5, 3, 4, 2, 1]
