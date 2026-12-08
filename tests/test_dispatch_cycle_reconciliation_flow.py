"""dispatch_cycle内の状態調整・整合性修復（dispatch_reconciliation.py関連）テスト。

`tests/test_dispatch_cycle.py`の肥大化解消のため、二重ステータス整合・
blocked昇格・自己修復・footprint逸脱recompute後の自動復帰系を分割している
（#343）。
"""

import subprocess
from dataclasses import replace
from unittest.mock import ANY, patch

import pytest

import orchestune.dispatch.phase.rebase as phase_rebase
from orchestune.consistency.invariants.status import (
    BLOCKED_WITH_RESOLVED_DEPENDENCIES,
    PRIMARY_STATUS_CONFLICT,
)
from orchestune.consistency.repairs.status import (
    COMMAND_REMOVE_LABEL,
    COMMAND_TRANSITION_LABEL,
)
from orchestune.consistency.supervisor import ConsistencyMode
from orchestune.dispatch.cycle.run import (
    run_dispatch_cycle,
)
from orchestune.dispatch.locks import ExternalLockScanResult
from orchestune.dispatch.status_repair import (
    execute_status_repair_command as execute_status_repair_command_real,
)
from orchestune.ledger.run_state import (
    RunState,
)
from orchestune.models import IssueRecord, PrRecord
from orchestune.outcome_record import OutcomeRecord
from tests.dispatch_io_ports_support import FakeGitBranchPort
from tests.dispatch_test_factories import make_dispatcher_config
from tests.dispatch_test_support import (
    flat_active_worktree,
    stub_label_actor_permission,
)
from tests.dispatch_test_support import make_footprint_issue as _full_issue
from tests.dispatch_test_support import (
    patch_gc_process_alive as _patch_gc_process_alive,
)
from tests.dispatch_test_support import save_locked_run_state as save_run_state


def _track_forge_labels(fake_forge, *issues: IssueRecord) -> None:
    """Make label mutation mocks observable by fresh status precondition probes."""
    labels = {issue.number: list(issue.labels) for issue in issues}
    states = {issue.number: issue.state for issue in issues}
    issues_by_number = {issue.number: issue for issue in issues}

    def add_label(issue_number, label):
        current = labels.setdefault(int(issue_number), [])
        if label not in current:
            current.append(label)

    def remove_label(issue_number, label):
        current = labels.setdefault(int(issue_number), [])
        labels[int(issue_number)] = [item for item in current if item != label]

    fake_forge.add_label.side_effect = add_label
    fake_forge.remove_label.side_effect = remove_label
    fake_forge.get_issue_labels.side_effect = lambda issue_number: tuple(
        labels.get(int(issue_number), ())
    )
    fake_forge.get_issue_state.side_effect = lambda issue_number: states.get(
        int(issue_number), "OPEN"
    )
    fake_forge.get_issue_state_and_labels.side_effect = lambda issue_number: (
        states.get(int(issue_number), "OPEN"),
        tuple(labels.get(int(issue_number), ())),
    )
    fake_forge.get_issue.side_effect = lambda issue_number: replace(
        issues_by_number[int(issue_number)],
        labels=tuple(labels[int(issue_number)]),
        state=states[int(issue_number)],
    )


def _install_mutable_issue_snapshot(fake_forge, specs):
    labels_by_issue = {
        issue_number: list(labels) for issue_number, _, labels, _ in specs
    }

    def _issue_state(issue_number: int) -> str:
        return (
            "CLOSED"
            if tuple(labels_by_issue[issue_number]) == ("status:done",)
            else "OPEN"
        )

    def current_issues(label, **_):
        return [
            replace(
                _full_issue(
                    issue_number,
                    labels=tuple(labels_by_issue[issue_number]),
                    subtask_id=subtask_id,
                    depends_on=depends_on,
                    # #799: 依存解決は`(parent_number, subtask_id)`でスコープする
                    # ため、依存し合うIssue同士は同じ親を持つ必要がある。
                    parent_number=100,
                ),
                state=_issue_state(issue_number),
            )
            for issue_number, subtask_id, _, depends_on in specs
            if label in labels_by_issue[issue_number]
        ]

    def add_label(issue_number, label):
        if label not in labels_by_issue[issue_number]:
            labels_by_issue[issue_number].append(label)

    def remove_label(issue_number, label):
        labels_by_issue[issue_number].remove(label)

    fake_forge.list_issues_by_label.side_effect = current_issues
    fake_forge.get_issue_labels.side_effect = lambda issue_number: tuple(
        labels_by_issue[issue_number]
    )
    fake_forge.get_issue_state.side_effect = lambda issue_number: _issue_state(
        int(issue_number)
    )
    fake_forge.get_issue_state_and_labels.side_effect = lambda issue_number: (
        _issue_state(int(issue_number)),
        tuple(labels_by_issue[int(issue_number)]),
    )
    fake_forge.get_issue.side_effect = lambda issue_number: replace(
        _full_issue(
            int(issue_number),
            labels=tuple(labels_by_issue[int(issue_number)]),
            subtask_id=next(
                subtask_id
                for number, subtask_id, _, _ in specs
                if number == int(issue_number)
            ),
            depends_on=next(
                depends_on
                for number, _, _, depends_on in specs
                if number == int(issue_number)
            ),
            parent_number=100,
        ),
        state=_issue_state(int(issue_number)),
    )
    fake_forge.add_label.side_effect = add_label
    fake_forge.remove_label.side_effect = remove_label
    fake_forge.list_open_prs.return_value = []
    return labels_by_issue


@pytest.fixture(autouse=True)
def _stub_label_actor_permission_by_default(fake_forge):
    """#119のactor権限検証が実際の`gh api`を叩かないようスタブする。"""
    stub_label_actor_permission(fake_forge)


class TestRunDispatchCycleBlockedPromotion:
    """#193: 依存解決によるstatus:blocked → status:queued昇格。"""

    def _config(self, tmp_path, **overrides):
        defaults = dict(
            max_concurrent=2,
            max_launches_per_window=2,
            window_seconds=3600,
            log_dir=tmp_path / "logs",
            apply=True,
        )
        defaults.update(overrides)
        return make_dispatcher_config(tmp_path, **defaults)

    def test_promotes_blocked_task_when_dependency_already_done(
        self, tmp_path, fake_forge
    ):
        config = self._config(tmp_path)
        done_issue = replace(
            _full_issue(1, labels=("status:done",), subtask_id="task-a"), state="CLOSED"
        )
        blocked_issue = _full_issue(
            2,
            labels=("status:blocked",),
            subtask_id="task-b",
            depends_on=("task-a",),
        )
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        mock_list = fake_forge.list_issues_by_label
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        mock_remove_label = fake_forge.remove_label
        _track_forge_labels(fake_forge, done_issue, blocked_issue)
        with (
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
        ):

            def _list(label, **_):
                if label == "status:done":
                    return [done_issue]
                if label == "status:blocked":
                    return [blocked_issue]
                return []

            mock_list.side_effect = _list
            report = run_dispatch_cycle(config)

        mock_remove_label.assert_any_call(2, "status:blocked")
        mock_add_label.assert_any_call(2, "status:queued")
        assert [event.to_dict() for event in report.promotion_events] == [
            {"issue_number": 2, "subtask_id": "task-b", "intent_id": ANY}
        ]

    def test_resolves_depends_on_from_blocked_by(self, tmp_path, fake_forge):
        config = self._config(tmp_path)
        done_issue = replace(
            _full_issue(1, labels=("status:done",), subtask_id="task-a"), state="CLOSED"
        )
        blocked = _full_issue(
            2, labels=("status:blocked",), subtask_id="task-b", depends_on=()
        )
        blocked_issue = IssueRecord(
            number=blocked.number,
            title=blocked.title,
            body=blocked.body,
            labels=blocked.labels,
            created_at=blocked.created_at,
            parent=blocked.parent,
            blocked_by=(1,),
        )
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        mock_list = fake_forge.list_issues_by_label
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        mock_remove_label = fake_forge.remove_label
        _track_forge_labels(fake_forge, done_issue, blocked_issue)
        with patch.object(
            phase_rebase,
            "list_remote_branches",
            FakeGitBranchPort().list_remote_branches,
        ):

            def _list(label, **_):
                if label == "status:done":
                    return [done_issue]
                if label == "status:blocked":
                    return [blocked_issue]
                return []

            mock_list.side_effect = _list
            report = run_dispatch_cycle(config)

        mock_remove_label.assert_any_call(2, "status:blocked")
        mock_add_label.assert_any_call(2, "status:queued")
        assert [event.to_dict() for event in report.promotion_events] == [
            {"issue_number": 2, "subtask_id": "task-b", "intent_id": ANY}
        ]

    def test_promotes_blocked_task_when_dependency_done_and_closed(
        self, tmp_path, fake_forge
    ):
        """#236: 完了Issueが通常のGitHub運用でCloseされていても、
        status:done検索がstate="all"で呼ばれる限り依存解決できる。"""
        config = self._config(tmp_path)
        done_issue = replace(
            _full_issue(1, labels=("status:done",), subtask_id="task-a"), state="CLOSED"
        )
        blocked_issue = _full_issue(
            2,
            labels=("status:blocked",),
            subtask_id="task-b",
            depends_on=("task-a",),
        )
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        mock_list = fake_forge.list_issues_by_label
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        mock_remove_label = fake_forge.remove_label
        _track_forge_labels(fake_forge, done_issue, blocked_issue)
        with (
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
        ):

            def _list(label, state="open"):
                # closedなIssueもstatus:done検索に含まれるのはstate="all"の
                # 呼び出しのみ（実際のgh issue list --state open/allの挙動を模す）。
                if label == "status:done" and state == "all":
                    return [done_issue]
                if label == "status:blocked":
                    return [blocked_issue]
                return []

            mock_list.side_effect = _list
            report = run_dispatch_cycle(config)

        mock_remove_label.assert_any_call(2, "status:blocked")
        mock_add_label.assert_any_call(2, "status:queued")
        assert [event.to_dict() for event in report.promotion_events] == [
            {"issue_number": 2, "subtask_id": "task-b", "intent_id": ANY}
        ]

    def test_does_not_promote_when_dependency_unresolved(self, tmp_path, fake_forge):
        config = self._config(tmp_path)
        blocked_issue = _full_issue(
            2,
            labels=("status:blocked",),
            subtask_id="task-b",
            depends_on=("task-a",),
        )
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        mock_list = fake_forge.list_issues_by_label
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        mock_remove_label = fake_forge.remove_label
        with (
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
        ):
            mock_list.side_effect = lambda label, **_: (
                [blocked_issue] if label == "status:blocked" else []
            )
            report = run_dispatch_cycle(config)

        mock_add_label.assert_not_called()
        mock_remove_label.assert_not_called()
        assert [event.to_dict() for event in report.promotion_events] == []

    @pytest.mark.integration
    def test_promotes_when_dependency_completes_in_same_cycle(
        self, tmp_path, fake_forge
    ):
        """依存先が同一サイクル内で完了検知された場合も即座に昇格させる。"""
        run_state_path = tmp_path / "run_state.json"
        save_run_state(
            RunState(
                active_worktrees={
                    "1": flat_active_worktree(
                        issue_number=1,
                        branch="claude/issue-1-task-a",
                        worktree_path=str(tmp_path / "w1"),
                        pid=4_200_111,
                        started_at=1_699_999_000.0,
                        declared_footprint=("src/foo.py",),
                    )
                },
                launch_history=[],
            ),
            run_state_path,
        )
        config = self._config(tmp_path, run_state_path=run_state_path)
        in_progress_issue = _full_issue(
            1, labels=("status:in-progress",), subtask_id="task-a"
        )
        blocked_issue = _full_issue(
            2,
            labels=("status:blocked",),
            subtask_id="task-b",
            depends_on=("task-a",),
        )
        outcome = OutcomeRecord(result="done", issue=1)
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        mock_list = fake_forge.list_issues_by_label
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        merged_pr = PrRecord(
            number=10,
            head_ref="claude/issue-1-task-a",
            changed_files=(),
            state="MERGED",
            base_ref="parent/issue-100",
            is_cross_repository=False,
            closes_issue_numbers=(1,),
            merged_at="2026-09-01T12:00:00Z",
            merge_commit_oid="a" * 40,
        )
        fake_forge.list_prs.reset_mock(side_effect=True)
        fake_forge.list_prs.return_value = [merged_pr]
        fake_forge.list_merged_prs_for_base.reset_mock(side_effect=True)
        fake_forge.list_merged_prs_for_base.side_effect = (
            lambda base, **_: [merged_pr] if base == "parent/issue-100" else []
        )
        fake_forge.get_pull_request.reset_mock(side_effect=True)
        fake_forge.get_pull_request.return_value = merged_pr
        fake_forge.list_comments.reset_mock(side_effect=True)
        fake_forge.list_comments.return_value = [
            {"body": outcome.render(), "created_at": "2026-01-01T00:00:00Z"}
        ]
        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        mock_remove_label = fake_forge.remove_label
        _track_forge_labels(fake_forge, in_progress_issue, blocked_issue)
        with (
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
            _patch_gc_process_alive(return_value=False),
            patch(
                "orchestune.dispatch.gc.completion.worktree_has_uncommitted_changes",
                autospec=True,
                return_value=False,
            ),
            patch(
                "orchestune.dispatch.gc.completion.worktree_has_new_commits",
                autospec=True,
                return_value=True,
            ),
            patch("orchestune.dispatch.gc.completion.remove_worktree", autospec=True),
        ):

            def _list(label, **_):
                if label == "status:in-progress":
                    return [in_progress_issue]
                if label == "status:blocked":
                    return [blocked_issue]
                return []

            mock_list.side_effect = _list
            report = run_dispatch_cycle(config)

        mock_remove_label.assert_any_call(2, "status:blocked")
        mock_add_label.assert_any_call(2, "status:queued")
        assert {"issue_number": 2, "subtask_id": "task-b", "intent_id": ANY} in [
            event.to_dict() for event in report.promotion_events
        ]

    def test_promotes_when_dependency_completes_via_prior_parent_merge(
        self, tmp_path, fake_forge
    ):
        """依存先が検証済み先行マージで完了確定した場合も同一サイクルで昇格させる。

        #859: 先行マージ完了は`ctx.done_issue_numbers`へ事前合流されるだけで、
        `status_repair`系が組み立て直す完了集合（`_completed_issue_numbers`）
        には入っていなかった。`ctx.tasks_by_issue`は先行マージが`status:done`を
        付与する前のIssueから構築されるためラベル経由でも観測できず、依存元は
        次サイクルまで`status:blocked`のまま据え置かれていた。
        """
        config = self._config(tmp_path)
        dependency_issue = _full_issue(
            1, labels=("status:blocked",), subtask_id="task-a", parent_number=100
        )
        blocked_issue = _full_issue(
            2,
            labels=("status:blocked",),
            subtask_id="task-b",
            depends_on=("task-a",),
            parent_number=100,
        )
        merged_pr = PrRecord(
            number=300,
            head_ref="claude/issue-1-task-a",
            changed_files=(),
            state="MERGED",
            base_ref="parent/issue-100",
            is_cross_repository=False,
            closes_issue_numbers=(1,),
            merged_at="2026-09-01T12:00:00Z",
            merge_commit_oid="a" * 40,
        )
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        mock_list = fake_forge.list_issues_by_label
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.list_merged_prs_for_base.reset_mock(side_effect=True)
        fake_forge.list_merged_prs_for_base.side_effect = (
            lambda base, **_: [merged_pr] if base == "parent/issue-100" else []
        )
        fake_forge.get_pull_request.reset_mock(side_effect=True)
        fake_forge.get_pull_request.return_value = merged_pr
        fake_forge.get_issue.reset_mock(side_effect=True)
        fake_forge.get_issue.side_effect = lambda number: {
            1: dependency_issue,
            2: blocked_issue,
        }.get(int(number))
        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        mock_remove_label = fake_forge.remove_label
        _track_forge_labels(fake_forge, dependency_issue, blocked_issue)
        with (
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
        ):

            def _list(label, **_):
                if label == "status:blocked":
                    return [dependency_issue, blocked_issue]
                return []

            mock_list.side_effect = _list
            report = run_dispatch_cycle(config)

        # 先行マージの検証済み修復自体は従来どおり成立している。
        mock_add_label.assert_any_call(1, "status:done")
        # #859: その完了が同一サイクル内の依存判定へ届き、依存元が昇格する。
        mock_remove_label.assert_any_call(2, "status:blocked")
        mock_add_label.assert_any_call(2, "status:queued")
        assert {"issue_number": 2, "subtask_id": "task-b", "intent_id": ANY} in [
            event.to_dict() for event in report.promotion_events
        ]

    def test_dry_run_promotion_does_not_call_github(self, tmp_path, fake_forge):
        config = self._config(tmp_path, apply=False)
        done_issue = replace(
            _full_issue(1, labels=("status:done",), subtask_id="task-a"), state="CLOSED"
        )
        blocked_issue = _full_issue(
            2,
            labels=("status:blocked",),
            subtask_id="task-b",
            depends_on=("task-a",),
        )
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        mock_list = fake_forge.list_issues_by_label
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        mock_remove_label = fake_forge.remove_label
        with (
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
        ):

            def _list(label, **_):
                if label == "status:done":
                    return [done_issue]
                if label == "status:blocked":
                    return [blocked_issue]
                return []

            mock_list.side_effect = _list
            report = run_dispatch_cycle(config)

        mock_add_label.assert_not_called()
        mock_remove_label.assert_not_called()
        assert [event.to_dict() for event in report.promotion_events] == [
            {"issue_number": 2, "subtask_id": "task-b"}
        ]

    def test_prior_parent_merge_promotion_is_previewed_without_github_writes(
        self, tmp_path, fake_forge
    ):
        """#859: `dry run`では先行マージ由来の昇格も予告に留める。

        ドライランでは先行マージの修復自体が適用されないため、昇格を実施済みと
        してGitHubへ書き込んではならない。予告として`promotion_events`へ現れる
        のは`status:done`依存の既存ドライラン挙動と同じである。
        """
        config = self._config(tmp_path, apply=False)
        dependency_issue = _full_issue(
            1, labels=("status:blocked",), subtask_id="task-a", parent_number=100
        )
        blocked_issue = _full_issue(
            2,
            labels=("status:blocked",),
            subtask_id="task-b",
            depends_on=("task-a",),
            parent_number=100,
        )
        merged_pr = PrRecord(
            number=300,
            head_ref="claude/issue-1-task-a",
            changed_files=(),
            state="MERGED",
            base_ref="parent/issue-100",
            is_cross_repository=False,
            closes_issue_numbers=(1,),
            merged_at="2026-09-01T12:00:00Z",
            merge_commit_oid="a" * 40,
        )
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        mock_list = fake_forge.list_issues_by_label
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.list_merged_prs_for_base.reset_mock(side_effect=True)
        fake_forge.list_merged_prs_for_base.side_effect = (
            lambda base, **_: [merged_pr] if base == "parent/issue-100" else []
        )
        fake_forge.get_pull_request.reset_mock(side_effect=True)
        fake_forge.get_pull_request.return_value = merged_pr
        fake_forge.get_issue.reset_mock(side_effect=True)
        fake_forge.get_issue.side_effect = lambda number: {
            1: dependency_issue,
            2: blocked_issue,
        }.get(int(number))
        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        mock_remove_label = fake_forge.remove_label
        fake_forge.close_issue.reset_mock(side_effect=True)
        mock_close_issue = fake_forge.close_issue
        with (
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
        ):

            def _list(label, **_):
                if label == "status:blocked":
                    return [dependency_issue, blocked_issue]
                return []

            mock_list.side_effect = _list
            report = run_dispatch_cycle(config)

        mock_add_label.assert_not_called()
        mock_remove_label.assert_not_called()
        mock_close_issue.assert_not_called()
        assert {"issue_number": 2, "subtask_id": "task-b"} in [
            event.to_dict() for event in report.promotion_events
        ]

    def test_status_repairs_use_typed_executor_once_at_ordered_boundaries(
        self, tmp_path, fake_forge
    ):
        labels = _install_mutable_issue_snapshot(
            fake_forge,
            (
                (1, "task-a", ("status:done",), ()),
                (2, "task-b", ("status:blocked",), ("task-a",)),
                (3, "task-c", ("status:done", "status:queued"), ()),
            ),
        )
        config = self._config(
            tmp_path,
            max_concurrent=0,
            consistency_mode=ConsistencyMode.REPAIR,
            consistency_repair_allowlist=frozenset(
                {
                    BLOCKED_WITH_RESOLVED_DEPENDENCIES,
                    PRIMARY_STATUS_CONFLICT,
                }
            ),
        )
        order = []

        def execute(command, *args, **kwargs):
            order.append(command.code)
            return execute_status_repair_command_real(command, *args, **kwargs)

        def sync_locks(*_args, **_kwargs):
            order.append("external-lock-sync")
            return ExternalLockScanResult(to_lock=[], to_unlock=[])

        with (
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
            patch(
                "orchestune.dispatch.cycle.actions.execute_status_repair_command",
                autospec=True,
                side_effect=execute,
            ),
            patch(
                "orchestune.dispatch.cycle.actions._sync_external_locks",
                autospec=True,
                side_effect=sync_locks,
            ),
        ):
            report = run_dispatch_cycle(config)

        assert order == [
            COMMAND_TRANSITION_LABEL,
            "external-lock-sync",
            COMMAND_REMOVE_LABEL,
        ]
        assert labels[2] == ["status:queued"]
        assert labels[3] == ["status:queued"]
        assert [event.to_dict() for event in report.promotion_events] == [
            {"issue_number": 2, "subtask_id": "task-b", "intent_id": ANY}
        ]

    def test_yaml_error_transitions_to_blocked_human_review(self, tmp_path, fake_forge):
        config = make_dispatcher_config(tmp_path, apply=True)
        body = (
            "## Footprint\n"
            "```yaml\n"
            "subtask_id: task-invalid\n"
            "footprint:\n"
            "  - [invalid-yaml-structure:\n"
            "```\n"
        )
        issue = IssueRecord(
            number=9,
            title="t",
            body=body,
            labels=("status:queued",),
            created_at="2026-01-01T00:00:00+00:00",
        )
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        mock_list = fake_forge.list_issues_by_label
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        mock_remove_label = fake_forge.remove_label
        fake_forge.add_comment.reset_mock(side_effect=True)
        mock_add_comment = fake_forge.add_comment
        with (
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
        ):
            mock_list.side_effect = lambda label, **_: (
                [issue] if label == "status:queued" else []
            )

            report = run_dispatch_cycle(config)

            assert report.selected == []
            mock_remove_label.assert_any_call(9, "status:queued")
            mock_add_label.assert_any_call(9, "status:blocked-human-review")
            mock_add_comment.assert_called_once_with(9, ANY)

    def test_worktree_launch_failure_transitions_to_blocked_human_review(
        self, tmp_path, fake_forge
    ):
        config = make_dispatcher_config(tmp_path, apply=True)
        issue = _full_issue(1)
        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        mock_list = fake_forge.list_issues_by_label
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        mock_remove_label = fake_forge.remove_label
        fake_forge.add_comment.reset_mock(side_effect=True)
        mock_add_comment = fake_forge.add_comment
        with (
            patch(
                "orchestune.dispatch.worktree._branch_exists",
                autospec=True,
                return_value=False,
            ),
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
            patch("orchestune.dispatch.worktree.subprocess.run") as mock_run,
        ):
            mock_list.side_effect = lambda label, **_: (
                [issue] if label == "status:queued" else []
            )
            mock_run.side_effect = subprocess.CalledProcessError(
                returncode=128,
                cmd="git worktree add",
            )
            report = run_dispatch_cycle(config)

            assert report.selected == []
            mock_remove_label.assert_any_call(1, "status:queued")
            mock_add_label.assert_any_call(1, "status:blocked-human-review")
            mock_add_comment.assert_called_once_with(1, ANY)

    @staticmethod
    def _reserve_completion(config, issue_number):
        """`orchestune agent complete`の途中: 完了予約が未解放のままラベルだけ`done`。"""
        state = RunState()
        state.completion_reservations[f"repo::{issue_number}"] = {
            "schema_version": 1,
            "repository_id": "repo",
            "issue_number": issue_number,
            "generation_id": f"generation-{issue_number}",
            "completion_id": f"completion-{issue_number}",
            "stage": "reserved",
        }
        save_run_state(state, config.run_state_path)

    @staticmethod
    def _assert_no_promotion_finding_or_candidate(report):
        """初回scanがfindingも修復候補も出さなければ、境界reportは記録されない。"""
        assert report.promotion_events == []
        assert report.consistency.repair_passes == ()
        for scan in report.consistency.scans:
            assert scan.boundary != "status-blocked-promotion"
            assert BLOCKED_WITH_RESOLVED_DEPENDENCIES not in [
                finding.code for finding in scan.report.findings
            ]
            assert COMMAND_TRANSITION_LABEL not in [
                command.code for command in scan.repair_candidates
            ]

    @pytest.mark.parametrize("apply", (False, True))
    def test_unreleased_dependency_reservation_holds_promotion_in_scan_and_preview(
        self, tmp_path, fake_forge, apply
    ):
        """#1267: 依存先がstatus:doneでも完了予約が未解放なら昇格しない。

        dry runでもapplyと同じく、プレビュー・finding・修復候補のいずれも
        出さず、依存先自身のdesired statusも巻き戻さない。
        """
        labels = _install_mutable_issue_snapshot(
            fake_forge,
            (
                (1, "task-a", ("status:done",), ()),
                (2, "task-b", ("status:blocked",), ("task-a",)),
            ),
        )
        config = self._config(
            tmp_path,
            apply=apply,
            max_concurrent=0,
            consistency_mode=ConsistencyMode.REPAIR,
        )
        self._reserve_completion(config, 1)
        with patch.object(
            phase_rebase,
            "list_remote_branches",
            FakeGitBranchPort().list_remote_branches,
        ):
            report = run_dispatch_cycle(config)
            second = run_dispatch_cycle(config)

        for cycle_report in (report, second):
            self._assert_no_promotion_finding_or_candidate(cycle_report)
        assert labels == {1: ["status:done"], 2: ["status:blocked"]}

    def test_promotes_once_dependency_reservation_is_released(
        self, tmp_path, fake_forge
    ):
        """#1267: 予約解放後は、通常どおり次サイクルで一度だけ昇格する。"""
        labels = _install_mutable_issue_snapshot(
            fake_forge,
            (
                (1, "task-a", ("status:done",), ()),
                (2, "task-b", ("status:blocked",), ("task-a",)),
            ),
        )
        preview = self._config(tmp_path, apply=False, max_concurrent=0)
        applied = self._config(tmp_path, apply=True, max_concurrent=0)
        self._reserve_completion(preview, 1)
        with patch.object(
            phase_rebase,
            "list_remote_branches",
            FakeGitBranchPort().list_remote_branches,
        ):
            assert run_dispatch_cycle(preview).promotion_events == []
            save_run_state(RunState(), preview.run_state_path)
            released_preview = run_dispatch_cycle(preview)
            released_apply = run_dispatch_cycle(applied)

        expected = [{"issue_number": 2, "subtask_id": "task-b"}]
        assert [e.to_dict() for e in released_preview.promotion_events] == expected
        assert [e.to_dict() for e in released_apply.promotion_events] == [
            {**expected[0], "intent_id": ANY}
        ]
        assert labels[2] == ["status:queued"]

    def test_any_incomplete_dependency_keeps_dependent_blocked(
        self, tmp_path, fake_forge
    ):
        """#1267: 複数依存のうち一つでも保留中なら昇格しない。"""
        labels = _install_mutable_issue_snapshot(
            fake_forge,
            (
                (1, "task-a", ("status:done",), ()),
                (2, "task-b", ("status:done",), ()),
                (3, "task-c", ("status:blocked",), ("task-a", "task-b")),
            ),
        )
        config = self._config(tmp_path, apply=False, max_concurrent=0)
        self._reserve_completion(config, 2)
        with patch.object(
            phase_rebase,
            "list_remote_branches",
            FakeGitBranchPort().list_remote_branches,
        ):
            assert run_dispatch_cycle(config).promotion_events == []
            save_run_state(RunState(), config.run_state_path)
            report = run_dispatch_cycle(config)

        assert [e.to_dict() for e in report.promotion_events] == [
            {"issue_number": 3, "subtask_id": "task-c"}
        ]
        assert labels[3] == ["status:blocked"]


class TestBaseBranchRedCycleReconciliation:
    def test_base_branch_red_requeued_when_base_sha_advances(
        self, tmp_path, fake_forge
    ):
        config = make_dispatcher_config(tmp_path, apply=True)
        issue = _full_issue(
            1, labels=("status:blocked", "ci:base-branch-red"), parent_number=100
        )
        outcome = OutcomeRecord(
            result="blocked",
            issue=1,
            reason="base-branch-red",
            base_sha="1111111111111111111111111111111111111111",
            attempt=1,
        )
        comments = [{"body": outcome.render(), "created_at": "2026-01-01T00:00:10Z"}]

        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        mock_list = fake_forge.list_issues_by_label
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.list_comments.reset_mock(side_effect=True)
        fake_forge.list_comments.return_value = comments
        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        mock_remove_label = fake_forge.remove_label
        fake_forge.add_comment.reset_mock(side_effect=True)
        mock_add_comment = fake_forge.add_comment
        with (
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
            patch(
                "orchestune.dispatch.reconciliation._get_branch_commit_sha",
                autospec=True,
                return_value="2222222222222222222222222222222222222222",
            ),
        ):
            mock_list.side_effect = lambda label, **_: (
                [issue] if label == "status:blocked" else []
            )
            report = run_dispatch_cycle(config)

            assert [event.to_dict() for event in report.promotion_events] == [
                {"issue_number": 1, "subtask_id": "task-a"}
            ]
            mock_remove_label.assert_any_call(1, "ci:base-branch-red")
            mock_remove_label.assert_any_call(1, "status:blocked")
            mock_add_label.assert_any_call(1, "status:queued")
            mock_add_comment.assert_called_once()

    def test_base_branch_red_escalated_when_3_attempts_reached(
        self, tmp_path, fake_forge
    ):
        config = make_dispatcher_config(tmp_path, apply=True)
        issue = _full_issue(
            1, labels=("status:blocked", "ci:base-branch-red"), parent_number=100
        )
        outcome = OutcomeRecord(
            result="blocked",
            issue=1,
            reason="base-branch-red",
            base_sha="1111111111111111111111111111111111111111",
            attempt=3,
        )
        comments = [{"body": outcome.render(), "created_at": "2026-01-01T00:00:10Z"}]

        fake_forge.list_issues_by_label.reset_mock(side_effect=True)
        mock_list = fake_forge.list_issues_by_label
        fake_forge.list_open_prs.reset_mock(side_effect=True)
        fake_forge.list_open_prs.return_value = []
        fake_forge.list_comments.reset_mock(side_effect=True)
        fake_forge.list_comments.return_value = comments
        fake_forge.add_label.reset_mock(side_effect=True)
        mock_add_label = fake_forge.add_label
        fake_forge.remove_label.reset_mock(side_effect=True)
        mock_remove_label = fake_forge.remove_label
        fake_forge.add_comment.reset_mock(side_effect=True)
        mock_add_comment = fake_forge.add_comment
        with (
            patch.object(
                phase_rebase,
                "list_remote_branches",
                FakeGitBranchPort().list_remote_branches,
            ),
            patch(
                "orchestune.dispatch.reconciliation._get_branch_commit_sha",
                autospec=True,
                return_value="2222222222222222222222222222222222222222",
            ),
        ):
            mock_list.side_effect = lambda label, **_: (
                [issue] if label == "status:blocked" else []
            )
            report = run_dispatch_cycle(config)

            assert [event.to_dict() for event in report.promotion_events] == []
            mock_remove_label.assert_any_call(1, "ci:base-branch-red")
            mock_add_label.assert_any_call(1, "status:blocked-human-review")
            mock_add_comment.assert_called_once()
