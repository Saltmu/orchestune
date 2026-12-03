"""#940: Tests for interactive claim ownership preservation in recovery and self-healing."""

from unittest.mock import MagicMock, patch

from orchestune.consistency.invariants.execution import RUN_STATE_MISSING
from orchestune.consistency.models import ConsistencyScope, RepairCommand, RepairStatus
from orchestune.consistency.repairs.execution import (
    COMMAND_BOOKKEEPING,
    COMMAND_REQUEUE,
)
from orchestune.dependencies.resolution import EMPTY_DEPENDENCIES
from orchestune.dispatch.attempt_record import LaunchAttempt
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.recovery.service import (
    RecoveryBookkeepingSnapshot,
    _build_restored_active_worktree,
    _parse_subtask_info_from_issue,
    _restorable,
    _restoration_candidates,
    execute_bookkeeping_repair_command,
    execute_recovery_requeue_command,
)
from orchestune.ledger.run_state import RunState
from orchestune.models import IssueRecord
from orchestune.task_branch_resolution import TaskBranchResolver
from orchestune.worktree_ops.claim_marker import write_claim_marker
from tests.dispatch_gc_test_support import _task
from tests.dispatch_test_support import make_test_active_worktree


def _snapshot(*restorations):
    return RecoveryBookkeepingSnapshot(
        tasks_by_issue={},
        open_prs=(),
        restorations=tuple(restorations),
        counter_targets=(),
        launch_history=(),
    )


def _bookkeeping_command(subject_id: str) -> RepairCommand:
    return RepairCommand(
        code=COMMAND_BOOKKEEPING,
        scope=ConsistencyScope.TASK,
        subject_id=subject_id,
        idempotency_key=f"execution:{subject_id}:bookkeeping",
        parameters=(("finding_codes", (RUN_STATE_MISSING,)),),
    )


class TestRestorationPreservesClaimOwnership:
    """#940: recovery による active 再構築で owner_kind / claim_id / reservation_kind を保持し、
    欠落時は dispatch として扱う。"""

    def test_restored_active_worktree_preserves_claim_ownership(
        self, tmp_path, fake_forge
    ):
        body = (
            "## Footprint\n```yaml\n"
            "subtask_id: interactive-task\n"
            "footprint:\n"
            "  - src/interactive.py\n"
            "owner_kind: interactive\n"
            "claim_id: claim-recovery-999\n"
            "reservation_kind: repository\n"
            "```\n"
        )
        issue = IssueRecord(
            number=940,
            title="Interactive Task",
            body=body,
            labels=("status:in-progress",),
            created_at="2026-01-01T00:00:00+00:00",
        )
        resolver = TaskBranchResolver([])
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=str(tmp_path / "worktrees"),
            forge=fake_forge,
        )

        active = _build_restored_active_worktree(
            issue=issue,
            subtask_id="interactive-task",
            declared_footprint=("src/interactive.py",),
            resolver=resolver,
            resolutions={},
            issue_to_subtask_id={940: "interactive-task"},
            dependency_resolution={940: EMPTY_DEPENDENCIES},
            config=config,
        )

        assert active.claim.owner_kind == "interactive"
        assert active.claim.claim_id == "claim-recovery-999"
        assert active.claim.reservation_kind == "repository"

    def test_restored_active_worktree_defaults_missing_to_dispatch(
        self, tmp_path, fake_forge
    ):
        body = (
            "## Footprint\n```yaml\n"
            "subtask_id: ordinary-task\n"
            "footprint:\n"
            "  - src/ordinary.py\n"
            "```\n"
        )
        issue = IssueRecord(
            number=941,
            title="Ordinary Task",
            body=body,
            labels=("status:in-progress",),
            created_at="2026-01-01T00:00:00+00:00",
        )
        resolver = TaskBranchResolver([])
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=str(tmp_path / "worktrees"),
            forge=fake_forge,
        )

        active = _build_restored_active_worktree(
            issue=issue,
            subtask_id="ordinary-task",
            declared_footprint=("src/ordinary.py",),
            resolver=resolver,
            resolutions={},
            issue_to_subtask_id={941: "ordinary-task"},
            dependency_resolution={941: EMPTY_DEPENDENCIES},
            config=config,
        )

        assert active.claim.owner_kind == "dispatch"
        assert active.claim.claim_id == "recovered-941"
        assert active.claim.owner_token_digest is not None
        assert active.claim.reservation_kind == "footprint"

    def test_restored_active_worktree_with_launched_attempt_preserves_interactive_claim(
        self, tmp_path, fake_forge
    ):
        body = (
            "## Footprint\n```yaml\n"
            "subtask_id: interactive-task\n"
            "owner_kind: interactive\n"
            "claim_id: claim-recovery-launched-123\n"
            "reservation_kind: footprint\n"
            "footprint:\n"
            "  - src/interactive.py\n"
            "```\n\n"
            "<!-- orchestune:launch-attempt -->\n"
            "```json\n"
            "{\n"
            '  "attempt_id": "attempt-old-cloud-999",\n'
            '  "phase": "launched",\n'
            '  "target": "claude",\n'
            '  "branch": "task/subtask-942",\n'
            '  "base_branch": "main",\n'
            '  "external_id": "ext-job-12345",\n'
            '  "external_url": "https://example.com/job/12345",\n'
            '  "started_at": 1000.0\n'
            "}\n"
            "```\n"
        )
        issue = IssueRecord(
            number=942,
            title="Interactive Task with Prior Cloud Attempt",
            body=body,
            labels=("status:in-progress",),
            created_at="2026-01-01T00:00:00+00:00",
        )
        resolver = TaskBranchResolver([])
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=str(tmp_path / "worktrees"),
            forge=fake_forge,
        )

        active = _build_restored_active_worktree(
            issue=issue,
            subtask_id="interactive-task",
            declared_footprint=("src/interactive.py",),
            resolver=resolver,
            resolutions={},
            issue_to_subtask_id={942: "interactive-task"},
            dependency_resolution={942: EMPTY_DEPENDENCIES},
            config=config,
        )

        assert active.claim.owner_kind == "interactive"
        assert active.claim.claim_id == "claim-recovery-launched-123"
        assert active.claim.reservation_kind == "footprint"
        assert active.core.branch == "task/issue-942-interactive-task"
        assert active.core.worktree_path == str(
            tmp_path / "worktrees" / "task-issue-942-interactive-task"
        )
        assert active.launch.external_id is None
        assert active.launch.launch_attempt_id is None
        assert active.launch.launch_phase is None

    def test_restored_active_worktree_with_launched_attempt_and_omitted_subtask_id_restores_claim_workspace(
        self, tmp_path, fake_forge
    ):
        body = (
            "## Footprint\n```yaml\n"
            "owner_kind: interactive\n"
            "claim_id: claim-recovery-launched-943\n"
            "reservation_kind: footprint\n"
            "footprint:\n"
            "  - src/interactive.py\n"
            "```\n\n"
            "<!-- orchestune:launch-attempt -->\n"
            "```json\n"
            "{\n"
            '  "attempt_id": "attempt-old-cloud-888",\n'
            '  "phase": "launched",\n'
            '  "target": "claude",\n'
            '  "branch": "task/old-cloud-branch",\n'
            '  "base_branch": "main",\n'
            '  "external_id": "ext-job-88888",\n'
            '  "external_url": "https://example.com/job/88888",\n'
            '  "started_at": 1000.0\n'
            "}\n"
            "```\n"
        )
        issue = IssueRecord(
            number=943,
            title="Interactive Task with Prior Cloud Attempt and No Subtask ID",
            body=body,
            labels=("status:in-progress",),
            created_at="2026-01-01T00:00:00+00:00",
        )
        resolver = TaskBranchResolver([])
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=str(tmp_path / "worktrees"),
            forge=fake_forge,
        )

        active = _build_restored_active_worktree(
            issue=issue,
            subtask_id="issue-943",
            declared_footprint=("src/interactive.py",),
            resolver=resolver,
            resolutions={},
            issue_to_subtask_id={},
            dependency_resolution={},
            config=config,
        )

        assert active.claim.owner_kind == "interactive"
        assert active.claim.claim_id == "claim-recovery-launched-943"
        assert active.claim.reservation_kind == "footprint"
        assert active.core.branch == "task/issue-943-task-943"
        assert active.core.worktree_path == str(
            tmp_path / "worktrees" / "task-issue-943-task-943"
        )
        assert active.launch.external_id is None
        assert active.launch.launch_attempt_id is None
        assert active.launch.launch_phase is None

    def test_restored_active_worktree_with_launched_attempt_defaults_to_dispatch(
        self, tmp_path, fake_forge
    ):
        body = (
            "## Footprint\n```yaml\n"
            "subtask_id: dispatch-task\n"
            "footprint:\n"
            "  - src/dispatch.py\n"
            "```\n\n"
            "<!-- orchestune:launch-attempt -->\n"
            "```json\n"
            "{\n"
            '  "attempt_id": "attempt-cloud-888",\n'
            '  "phase": "launched",\n'
            '  "target": "claude",\n'
            '  "branch": "task/subtask-943",\n'
            '  "base_branch": "main",\n'
            '  "external_id": "ext-job-88888",\n'
            '  "external_url": "https://example.com/job/88888",\n'
            '  "started_at": 2000.0\n'
            "}\n"
            "```\n"
        )
        issue = IssueRecord(
            number=943,
            title="Dispatch Task with Cloud Attempt",
            body=body,
            labels=("status:in-progress",),
            created_at="2026-01-01T00:00:00+00:00",
        )
        resolver = TaskBranchResolver([])
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            worktree_root=str(tmp_path / "worktrees"),
            forge=fake_forge,
        )
        fake_forge.get_issue.return_value = issue

        active = _build_restored_active_worktree(
            issue=issue,
            subtask_id="dispatch-task",
            declared_footprint=("src/dispatch.py",),
            resolver=resolver,
            resolutions={},
            issue_to_subtask_id={943: "dispatch-task"},
            dependency_resolution={943: EMPTY_DEPENDENCIES},
            config=config,
        )

        assert active.claim.owner_kind == "dispatch"
        assert active.claim.claim_id == "recovered-943"
        assert active.claim.owner_token_digest is not None
        assert active.claim.reservation_kind == "footprint"
        assert active.launch.external_id == "ext-job-88888"
        assert active.launch.launch_attempt_id == "attempt-cloud-888"
        assert active.launch.launch_phase == "launched"
        fake_forge.get_issue.assert_called_once_with(943)

    def test_interactive_candidate_without_external_id_is_restorable_and_persisted(
        self, tmp_path, fake_forge
    ):
        active = make_test_active_worktree(
            issue_number=105,
            branch="codex/issue-105-task",
            worktree_path=str(tmp_path / "worktrees" / "issue-105"),
            pid=None,
            started_at=None,
            declared_footprint=(),
            external_id=None,
            owner_kind="interactive",
            claim_id="claim-interactive-105",
        )
        assert _restorable(active) is True

        run_state = RunState(active_worktrees={})
        command = _bookkeeping_command("105")
        config = DispatcherConfig(
            parent_issue_number=100,
            apply=True,
            run_state_path=tmp_path / "run_state.json",
            events_log_path=tmp_path / "events.jsonl",
            worktree_root=tmp_path / "worktrees",
            forge=fake_forge,
        )
        fake_forge.get_issue_labels.return_value = ("status:in-progress",)

        result = execute_bookkeeping_repair_command(
            command,
            run_state,
            _snapshot(("105", "task-105", active)),
            config,
        )
        assert result.status is RepairStatus.APPLIED
        assert run_state.active_worktrees["105"].claim.owner_kind == "interactive"

        run_state_empty = RunState(active_worktrees={})
        requeue_cmd = RepairCommand(
            code=COMMAND_REQUEUE,
            scope=ConsistencyScope.TASK,
            subject_id="105",
            idempotency_key="execution:105:requeue",
            parameters=(),
        )
        requeue_res = execute_recovery_requeue_command(
            requeue_cmd,
            run_state_empty,
            _snapshot(("105", "task-105", active)),
            config,
        )
        assert requeue_res.status is RepairStatus.SKIPPED
        assert (
            "a resumable execution resource is available" in requeue_res.diagnostics[0]
        )

    def test_interactive_issue_with_launched_attempt_skips_reconcile_attempt_override(
        self, tmp_path, fake_forge
    ):
        active = make_test_active_worktree(
            issue_number=106,
            branch="codex/issue-106-task",
            worktree_path=str(tmp_path / "worktrees" / "issue-106"),
            pid=None,
            started_at=None,
            declared_footprint=(),
            external_id=None,
            owner_kind="interactive",
            claim_id="claim-interactive-106",
        )
        task = _task(
            issue_number=106,
            subtask_id="task-106",
            status_labels=("status:in-progress",),
        )
        run_state = RunState(active_worktrees={})
        command = _bookkeeping_command("106")
        target = MagicMock()
        target.launch_capabilities.durable_attempt = True
        config = DispatcherConfig(
            parent_issue_number=100,
            apply=True,
            run_state_path=tmp_path / "run_state.json",
            events_log_path=tmp_path / "events.jsonl",
            worktree_root=tmp_path / "worktrees",
            forge=fake_forge,
            dispatch_target=target,
        )
        fake_forge.get_issue_labels.return_value = ("status:in-progress",)

        attempt = LaunchAttempt(
            attempt_id="old-attempt-106",
            phase="launched",
            target="claude",
            branch="task/106",
            base_branch="main",
            started_at=100.0,
            external_id="old-ext-106",
        )

        with (
            patch(
                "orchestune.dispatch.recovery.service.read_attempt",
                return_value=attempt,
            ),
            patch(
                "orchestune.dispatch.recovery.service.reconcile_attempt"
            ) as mock_reconcile,
        ):
            result = execute_bookkeeping_repair_command(
                command,
                run_state,
                RecoveryBookkeepingSnapshot(
                    tasks_by_issue={106: task},
                    open_prs=(),
                    restorations=(("106", "task-106", active),),
                    counter_targets=(),
                    launch_history=(),
                    attempt_tasks=(task,),
                ),
                config,
            )
            mock_reconcile.assert_not_called()
            assert result.status is RepairStatus.APPLIED
            assert run_state.active_worktrees["106"].claim.owner_kind == "interactive"


class TestInteractiveClaimSubtaskIdAlignment:
    """#940: Footprint YAML で subtask_id が省略された interactive claim は、
    claim preflight の resolve_claim_subtask_id と同じフォールバック (task-<issue>)
    を使ってブランチ名・worktreeパスを復元する。"""

    def test_parse_subtask_info_from_issue_uses_claim_resolver_for_interactive_when_omitted(
        self,
    ):
        body = (
            "## Footprint\n```yaml\n"
            "owner_kind: interactive\n"
            "claim_id: claim-recovery-subtask-test\n"
            "reservation_kind: footprint\n"
            "footprint:\n"
            "  - src/interactive.py\n"
            "```\n"
        )
        issue = IssueRecord(
            number=940,
            title="Interactive Task Without Subtask ID",
            body=body,
            labels=("status:in-progress",),
            created_at="2026-01-01T00:00:00+00:00",
        )
        subtask_id, footprint = _parse_subtask_info_from_issue(issue)
        assert subtask_id == "task-940"
        assert footprint == ("src/interactive.py",)

    def test_parse_subtask_info_from_issue_preserves_explicit_subtask_id_for_interactive(
        self,
    ):
        body = (
            "## Footprint\n```yaml\n"
            "subtask_id: custom-subtask-940\n"
            "owner_kind: interactive\n"
            "claim_id: claim-recovery-subtask-test\n"
            "footprint:\n"
            "  - src/interactive.py\n"
            "```\n"
        )
        issue = IssueRecord(
            number=940,
            title="Interactive Task With Explicit Subtask ID",
            body=body,
            labels=("status:in-progress",),
            created_at="2026-01-01T00:00:00+00:00",
        )
        subtask_id, footprint = _parse_subtask_info_from_issue(issue)
        assert subtask_id == "custom-subtask-940"
        assert footprint == ("src/interactive.py",)

    def test_parse_subtask_info_from_issue_uses_synthetic_fallback_for_dispatch_when_omitted(
        self,
    ):
        body = (
            "## Footprint\n```yaml\n"
            "owner_kind: dispatch\n"
            "footprint:\n"
            "  - src/dispatch.py\n"
            "```\n"
        )
        issue = IssueRecord(
            number=941,
            title="Dispatch Task Without Subtask ID",
            body=body,
            labels=("status:in-progress",),
            created_at="2026-01-01T00:00:00+00:00",
        )
        subtask_id, footprint = _parse_subtask_info_from_issue(issue)
        assert subtask_id == "issue-941"
        assert footprint == ("src/dispatch.py",)

    def test_restoration_candidates_for_interactive_without_subtask_id_uses_claim_workspace(
        self, tmp_path, fake_forge
    ):
        body = (
            "## Footprint\n```yaml\n"
            "owner_kind: interactive\n"
            "claim_id: claim-recovery-candidate-940\n"
            "reservation_kind: footprint\n"
            "footprint:\n"
            "  - src/interactive.py\n"
            "```\n"
        )
        issue = IssueRecord(
            number=940,
            title="Interactive Task Without Subtask ID",
            body=body,
            labels=("status:in-progress",),
            created_at="2026-01-01T00:00:00+00:00",
        )
        config = DispatcherConfig(
            parent_issue_number=100,
            worktree_root=str(tmp_path / "worktrees"),
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            forge=fake_forge,
        )

        candidates = _restoration_candidates([issue], open_prs=(), config=config)
        assert len(candidates) == 1
        subject_id, subtask_id, active = candidates[0]
        assert subject_id == "940"
        assert subtask_id == "task-940"
        assert active.core.branch == "task/issue-940-task-940"
        assert active.core.worktree_path == str(
            tmp_path / "worktrees" / "task-issue-940-task-940"
        )
        assert active.claim.owner_kind == "interactive"
        assert active.claim.claim_id == "claim-recovery-candidate-940"

    def test_build_restored_active_worktree_aligns_subtask_id_for_interactive(
        self, tmp_path, fake_forge
    ):
        body = (
            "## Footprint\n```yaml\n"
            "owner_kind: interactive\n"
            "claim_id: claim-recovery-active-940\n"
            "reservation_kind: footprint\n"
            "footprint:\n"
            "  - src/interactive.py\n"
            "```\n"
        )
        issue = IssueRecord(
            number=940,
            title="Interactive Task Without Subtask ID",
            body=body,
            labels=("status:in-progress",),
            created_at="2026-01-01T00:00:00+00:00",
        )
        resolver = TaskBranchResolver([])
        config = DispatcherConfig(
            parent_issue_number=100,
            worktree_root=str(tmp_path / "worktrees"),
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            forge=fake_forge,
        )

        active = _build_restored_active_worktree(
            issue=issue,
            subtask_id="issue-940",
            declared_footprint=("src/interactive.py",),
            resolver=resolver,
            resolutions={},
            issue_to_subtask_id={},
            dependency_resolution={},
            config=config,
        )
        assert active.core.branch == "task/issue-940-task-940"
        assert active.core.worktree_path == str(
            tmp_path / "worktrees" / "task-issue-940-task-940"
        )

    def test_restoration_prefers_existing_legacy_claude_workspace(
        self, tmp_path, fake_forge
    ):
        """#2065レビュー対応(Codex P2): 既定prefix変更前にclaimされた
        ワークスペースがディスク上に残っている場合、PRが無くても新しい
        既定名を合成せず、実在する旧（`claude/`）ワークスペースを復元する。
        旧ワークスペースの同一性はclaim markerで裏付ける（Round 4指摘）。"""
        body = (
            "## Footprint\n```yaml\n"
            "owner_kind: interactive\n"
            "claim_id: claim-recovery-legacy-944\n"
            "reservation_kind: footprint\n"
            "footprint:\n"
            "  - src/interactive.py\n"
            "```\n"
        )
        issue = IssueRecord(
            number=944,
            title="Interactive Task Claimed Before Prefix Change",
            body=body,
            labels=("status:in-progress",),
            created_at="2026-01-01T00:00:00+00:00",
        )
        legacy_dir = tmp_path / "worktrees" / "claude-issue-944-legacy-task"
        legacy_dir.mkdir(parents=True)
        write_claim_marker(
            legacy_dir,
            claim_id="claim-recovery-legacy-944",
            branch="claude/issue-944-legacy-task",
            base_sha=None,
            branch_created=True,
        )
        resolver = TaskBranchResolver([])
        config = DispatcherConfig(
            parent_issue_number=100,
            worktree_root=str(tmp_path / "worktrees"),
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            forge=fake_forge,
        )

        active = _build_restored_active_worktree(
            issue=issue,
            subtask_id="legacy-task",
            declared_footprint=("src/interactive.py",),
            resolver=resolver,
            resolutions={},
            issue_to_subtask_id={944: "legacy-task"},
            dependency_resolution={944: EMPTY_DEPENDENCIES},
            config=config,
        )
        assert active.core.branch == "claude/issue-944-legacy-task"
        assert active.core.worktree_path == str(legacy_dir)

    def test_restoration_keeps_canonical_workspace_over_legacy_leftover(
        self, tmp_path, fake_forge
    ):
        """#2065 Round 4 (Codex P2): canonicalワークスペースがclaim marker
        付きで実在する場合、旧（`claude/`）ワークスペースの残骸があって
        もそちらへ乗り換えず、検証済みの現行ワークスペースを復元する。"""
        body = (
            "## Footprint\n```yaml\n"
            "owner_kind: interactive\n"
            "claim_id: claim-recovery-canonical-945\n"
            "reservation_kind: footprint\n"
            "footprint:\n"
            "  - src/interactive.py\n"
            "```\n"
        )
        issue = IssueRecord(
            number=945,
            title="Interactive Task On Canonical Workspace",
            body=body,
            labels=("status:in-progress",),
            created_at="2026-01-01T00:00:00+00:00",
        )
        canonical_dir = tmp_path / "worktrees" / "task-issue-945-current-task"
        canonical_dir.mkdir(parents=True)
        write_claim_marker(
            canonical_dir,
            claim_id="claim-recovery-canonical-945",
            branch="task/issue-945-current-task",
            base_sha=None,
            branch_created=True,
        )
        legacy_dir = tmp_path / "worktrees" / "claude-issue-945-current-task"
        legacy_dir.mkdir(parents=True)
        write_claim_marker(
            legacy_dir,
            claim_id="claim-recovery-canonical-945",
            branch="claude/issue-945-current-task",
            base_sha=None,
            branch_created=True,
        )
        resolver = TaskBranchResolver([])
        config = DispatcherConfig(
            parent_issue_number=100,
            worktree_root=str(tmp_path / "worktrees"),
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            forge=fake_forge,
        )

        active = _build_restored_active_worktree(
            issue=issue,
            subtask_id="current-task",
            declared_footprint=("src/interactive.py",),
            resolver=resolver,
            resolutions={},
            issue_to_subtask_id={945: "current-task"},
            dependency_resolution={945: EMPTY_DEPENDENCIES},
            config=config,
        )
        assert active.core.branch == "task/issue-945-current-task"
        assert active.core.worktree_path == str(canonical_dir)

    def test_restoration_ignores_legacy_workspace_without_claim_marker(
        self, tmp_path, fake_forge
    ):
        """#2065 Round 4 (Codex P2): 旧ワークスペースのディレクトリだけが
        残っていても、claim markerによる裏付けが無ければclaimとの結び
        つきを認めず、新しい既定名（canonical）を復元する。"""
        body = (
            "## Footprint\n```yaml\n"
            "owner_kind: interactive\n"
            "claim_id: claim-recovery-unmarked-946\n"
            "reservation_kind: footprint\n"
            "footprint:\n"
            "  - src/interactive.py\n"
            "```\n"
        )
        issue = IssueRecord(
            number=946,
            title="Interactive Task With Unmarked Legacy Directory",
            body=body,
            labels=("status:in-progress",),
            created_at="2026-01-01T00:00:00+00:00",
        )
        legacy_dir = tmp_path / "worktrees" / "claude-issue-946-unmarked-task"
        legacy_dir.mkdir(parents=True)
        resolver = TaskBranchResolver([])
        config = DispatcherConfig(
            parent_issue_number=100,
            worktree_root=str(tmp_path / "worktrees"),
            events_log_path=tmp_path / "events.jsonl",
            run_state_path=tmp_path / "run_state.json",
            forge=fake_forge,
        )

        active = _build_restored_active_worktree(
            issue=issue,
            subtask_id="unmarked-task",
            declared_footprint=("src/interactive.py",),
            resolver=resolver,
            resolutions={},
            issue_to_subtask_id={946: "unmarked-task"},
            dependency_resolution={946: EMPTY_DEPENDENCIES},
            config=config,
        )
        assert active.core.branch == "task/issue-946-unmarked-task"
        assert active.core.worktree_path == str(
            tmp_path / "worktrees" / "task-issue-946-unmarked-task"
        )
