"""Fault injection across the remote launch / local state boundary (#818)."""

from unittest.mock import patch

import pytest

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.launch.service import TaskLaunchPlan, _apply_task_launches
from orchestune.dispatch.targets import CodexCloudDispatchTarget, DispatchHandle
from orchestune.forge import ForgeError
from orchestune.ledger.run_state import RunState, load_run_state, save_run_state
from tests.conftest import FakeForge, make_issue, make_task, real_claim_fn

pytestmark = pytest.mark.integration


def _reap_stuck_claim_reservations(config: DispatcherConfig) -> None:
    """#943: dispatch launchはclaim_task経由の実予約(claim_id付き)を作るように
    なった。着手途中（agent起動未確認）でクラッシュした予約は、実サイクルでは
    次回起動選定の前に走るzombie/reclaim GCが（pidを持たない=起動未確認として）
    回収してから、初めて同issueへの再claimが許される。ここではその直前のGC
    フェーズを簡略にシミュレートし、この一連のfault-injectionテストが元々
    検証していた「クラッシュ後も次サイクルで正常に再起動できる」という不変
    条件を、新しい予約セマンティクスの下でも検証できるようにする。
    """
    persisted = load_run_state(config.run_state_path)
    persisted.active_worktrees.clear()
    save_run_state(persisted, config.run_state_path)
    # claimの所有権マーカー（`<worktree>.claim.json`)はrun_state.jsonとは別の
    # サイドカーファイルなので、実GCがworktree自体も回収する体で併せて消す。
    if config.worktree_root.exists():
        for marker in config.worktree_root.glob("*.claim.json"):
            marker.unlink()


@pytest.fixture
def launch_env(tmp_path):
    forge = FakeForge()
    forge.issues[100] = make_issue(100, body="Parent")
    forge.issues[1] = make_issue(1, parent={"number": 100})
    target = CodexCloudDispatchTarget("env-test")
    config = DispatcherConfig(
        parent_issue_number=100,
        forge=forge,
        dispatch_target=target,
        apply=True,
        events_log_path=tmp_path / "events.jsonl",
        run_state_path=tmp_path / "state.json",
        worktree_root=tmp_path / "worktrees",
    )
    plan = TaskLaunchPlan(
        make_task(1, parent_number=100),
        "claude/issue-1-task-1",
        None,
        "parent/issue-100",
    )
    with (
        patch.object(target, "completion_status", return_value="pending"),
        # Recovery observes runtime status as well as completion. Keep the fake
        # provider unknown without launching the real Codex Cloud CLI.
        patch.object(target, "_fetch_task_status", return_value=None),
        patch("orchestune.worktree_ops.preparation.create_worktree", autospec=True),
        patch(
            "orchestune.dispatch.worktree._cleanup_existing_worktree",
            autospec=True,
            return_value=None,
        ),
        # #943: dispatch launchはclaim_task経由の安全なworktree準備
        # (`prepare_task_worktree`)を通るようになり、新規
        # worktreeでは常に`_resolve_worktree_head_sha`（実`git rev-parse HEAD`）
        # でbase_shaを取得する。`_create_worktree`を上でno-opにモックしている
        # ため実ディレクトリが存在せず、これも併せてモックしないと
        # `FileNotFoundError`になる。
        patch(
            "orchestune.worktree_ops.preparation.resolve_worktree_head_sha",
            autospec=True,
            return_value="0" * 40,
        ),
        patch.object(
            target,
            "launch",
            return_value=DispatchHandle(
                external_id="task_remote",
                external_url="https://example.test/task_remote",
            ),
        ) as launch,
    ):
        yield forge, config, plan, launch


@pytest.mark.parametrize("stop", ["local-save", "label-transition"])
def test_saved_handle_restored_after_crash_without_pr(launch_env, stop):
    forge, config, plan, launch = launch_env
    if stop == "local-save":
        # dispatch自身の`save_run_state`（`_apply_task_launches`末尾、
        # claim_task成功・agent起動成功の"後"）が壊れるケース。
        original_save = save_run_state

        def fail_after_launch(rs, path, **kwargs):
            active = rs.active_worktrees.get("1")
            if active is not None and active.launch.launch_phase == "launched":
                raise OSError("crash")
            return original_save(rs, path, **kwargs)

        with (
            patch(
                "orchestune.dispatch.launch.service.save_run_state",
                side_effect=fail_after_launch,
            ),
            pytest.raises(OSError, match="crash"),
        ):
            _apply_task_launches(
                [plan], RunState(), 100.0, config, claim_fn=real_claim_fn(config)
            )
    else:
        # #943: ラベルAPI失敗はclaim_task自身が`ClaimFailure(LABEL_UPDATE_FAILED)`
        # として`stage=ACTIVE_SAVED`で捕捉し、生の例外を外へ伝播させない
        # （dispatch側が古いラベルスナップショットを基に二重に遷移を試みて
        # ラベル状態を壊すのを避けるため——`_resolve_claim_failure_launch_result`
        # 参照）。dispatch側はこれを「保留・次サイクルで再試行」として扱う。
        with patch.object(forge, "add_label", side_effect=ForgeError("crash")):
            _apply_task_launches(
                [plan], RunState(), 100.0, config, claim_fn=real_claim_fn(config)
            )
        _reap_stuck_claim_reservations(config)
    fresh = RunState()
    _apply_task_launches([plan], fresh, 110.0, config, claim_fn=real_claim_fn(config))
    assert launch.call_count == 1
    active = fresh.active_worktrees["1"]
    assert active.launch.external_id == "task_remote"
    assert active.launch.launch_attempt_id
    assert active.launch.launch_phase == "launched"
    assert load_run_state(config.run_state_path).active_worktrees["1"] == active


def test_reconcile_attempt_adopts_confirmed_launch_over_claim_placeholder(launch_env):
    """#943レビュー対応(Codex P1): dispatchの起動がclaim_task経由になったことで、
    実際の起動より前にclaim自身の予約（`launch_attempt_id`未設定のプレース
    ホルダー）が`run_state.active_worktrees`へ同期されるようになった
    （`_sync_claim_reservation_into_run_state`）。このプレースホルダーが
    残ったまま次サイクルでjournalが確認済みの`launched`フェーズを報告した
    場合、既存の「別attemptに属する」拒否ロジックがこれを誤って別attempt
    扱いし、実際には成功しているagent実行をhuman-reviewへエスカレーション
    してはならない——プレースホルダーは採用してよい。"""
    from orchestune.dispatch.attempt_record import LaunchAttempt
    from orchestune.dispatch.launch.attempts import reconcile_attempt
    from orchestune.ledger.run_state import RunState
    from tests.dispatch_test_support import make_test_active_worktree

    forge, config, plan, launch = launch_env
    task = plan.task
    key = str(task.issue_number)
    state = RunState(
        active_worktrees={
            key: make_test_active_worktree(
                issue_number=task.issue_number,
                branch=plan.branch_name,
                worktree_path="worktrees/w1",
                pid=None,
                started_at=None,
                declared_footprint=task.footprint,
                launch_attempt_id=None,
                # #943レビュー対応(Codex P1, round3): footprintの無いissueは
                # claim_taskがreservation_kind="repository"（全面予約）で
                # 予約する。採用後もこれが保たれるべき。
                reservation_kind="repository",
                claim_id="claim-xyz",
            )
        }
    )
    attempt = LaunchAttempt(
        attempt_id="confirmed-attempt-1",
        phase="launched",
        target=config.dispatch_target.target_name,
        branch=plan.branch_name,
        base_branch=plan.base_branch_for_state,
        started_at=100.0,
        external_id="ext-1",
    )

    consumed = reconcile_attempt(attempt, task, state, config)

    assert consumed is True
    adopted = state.active_worktrees[key]
    assert adopted.launch.launch_attempt_id == "confirmed-attempt-1"
    assert adopted.launch.external_id == "ext-1"
    # 全面予約が黙って"footprint"へ縮小し、以後の同時実行排他が緩んでは
    # ならない。
    assert adopted.claim.reservation_kind == "repository"
    assert adopted.claim.claim_id == "claim-xyz"


def test_reconcile_attempt_uses_validated_in_memory_state(launch_env):
    """An unrelated corrupt ledger entry must not affect attempt reconciliation."""
    from orchestune.dispatch.attempt_record import LaunchAttempt
    from orchestune.dispatch.launch.attempts import reconcile_attempt

    _forge, config, plan, _launch = launch_env
    config.run_state_path.write_text('{"active_worktrees": {"other": {}}}')
    attempt = LaunchAttempt(
        attempt_id="confirmed-attempt-2",
        phase="launched",
        target=config.dispatch_target.target_name,
        branch=plan.branch_name,
        base_branch=plan.base_branch_for_state,
        started_at=100.0,
        external_id="ext-2",
    )
    state = RunState()

    assert reconcile_attempt(attempt, plan.task, state, config) is True
    assert state.active_worktrees["1"].launch.external_id == "ext-2"


def test_unknown_launch_is_not_retried_after_state_loss(launch_env):
    forge, config, plan, launch = launch_env
    launch.side_effect = OSError("response lost after acceptance")
    assert (
        _apply_task_launches(
            [plan], RunState(), 100.0, config, claim_fn=real_claim_fn(config)
        )
        == []
    )
    _apply_task_launches(
        [plan], RunState(), 110.0, config, claim_fn=real_claim_fn(config)
    )
    assert launch.call_count == 1
    assert "status:blocked-human-review" in forge.get_issue_labels(1)
    assert "unknown" in forge.issues[1].body


def test_failed_prelaunch_persistence_never_calls_provider(launch_env):
    forge, config, plan, launch = launch_env
    update = forge.update_issue_body

    def fail_child_write(number, body):
        if number == 1:
            raise OSError("write failed")
        update(number, body)

    with patch.object(forge, "update_issue_body", side_effect=fail_child_write):
        with pytest.raises(OSError, match="write failed"):
            _apply_task_launches(
                [plan], RunState(), 100.0, config, claim_fn=real_claim_fn(config)
            )
    launch.assert_not_called()


@pytest.mark.parametrize("phase", ["prepared", "unknown", "launched"])
def test_remote_write_response_loss_is_safe(launch_env, phase):
    from orchestune.dispatch.attempt_record import attempt_from_body

    forge, config, plan, launch = launch_env
    update = forge.update_issue_body

    def lose_response(number, body):
        update(number, body)
        attempt = attempt_from_body(body)
        if number == 1 and attempt and attempt.phase == phase:
            raise OSError("journal response lost")

    with patch.object(forge, "update_issue_body", side_effect=lose_response):
        if phase == "prepared":
            with pytest.raises(OSError, match="journal response lost"):
                _apply_task_launches(
                    [plan], RunState(), 100.0, config, claim_fn=real_claim_fn(config)
                )
        else:
            assert (
                _apply_task_launches(
                    [plan], RunState(), 100.0, config, claim_fn=real_claim_fn(config)
                )
                == []
            )
    original = attempt_from_body(forge.issues[1].body)
    _apply_task_launches(
        [plan], RunState(), 110.0, config, claim_fn=real_claim_fn(config)
    )
    assert launch.call_count == (0 if phase == "unknown" else 1)
    assert attempt_from_body(forge.issues[1].body).attempt_id == original.attempt_id


def test_handle_save_failure_holds_and_preserves_quota_and_worktree(launch_env):
    from orchestune.dispatch.attempt_record import attempt_from_body
    from orchestune.issue_parsing import launch_history_from_body

    forge, config, plan, launch = launch_env
    config.parent_issue_number = 100
    forge.issues[100] = make_issue(100, body="Parent")
    update = forge.update_issue_body

    def fail_handle_write(number, body):
        attempt = attempt_from_body(body)
        if attempt and attempt.phase == "launched":
            raise OSError("handle write failed")
        update(number, body)

    with (
        patch.object(forge, "update_issue_body", side_effect=fail_handle_write),
        patch(
            "orchestune.dispatch.worktree._cleanup_failed_worktree", autospec=True
        ) as cleanup,
    ):
        _apply_task_launches(
            [plan], RunState(), 100.0, config, claim_fn=real_claim_fn(config)
        )
    cleanup.assert_not_called()
    assert launch_history_from_body(forge.issues[100].body) == [100.0]
    _apply_task_launches(
        [plan], RunState(), 110.0, config, claim_fn=real_claim_fn(config)
    )
    assert launch.call_count == 1


@pytest.mark.parametrize("known", [True, False])
@pytest.mark.parametrize("status", ["status:queued", "status:in-progress"])
def test_startup_recovery_without_pr_never_requeues_a_possible_launch(
    launch_env, known, status
):
    from orchestune.dispatch.cycle.run import _run_recovery_bookkeeping_boundary

    forge, config, plan, launch = launch_env
    if known:
        _apply_task_launches(
            [plan], RunState(), 100.0, config, claim_fn=real_claim_fn(config)
        )
    else:
        launch.side_effect = OSError("response lost")
        _apply_task_launches(
            [plan], RunState(), 100.0, config, claim_fn=real_claim_fn(config)
        )
    forge.remove_label(1, "status:in-progress")
    forge.remove_label(1, "status:queued")
    forge.add_label(1, status)
    fresh = RunState()
    with patch(
        "orchestune.dispatch.targets._fetch_codex_cloud_page",
        side_effect=lambda *_: pytest.fail(
            "Unit test attempted a live Codex Cloud status lookup. "
            "Mock the provider's _fetch_task_status in launch_env; "
            "startup recovery also probes execution_status."
        ),
    ) as provider_fetch:
        _run_recovery_bookkeeping_boundary(fresh, config, now=110.0)
    provider_fetch.assert_not_called()
    assert "status:queued" not in forge.get_issue_labels(1)
    assert launch.call_count == 1
    if known:
        assert fresh.active_worktrees["1"].launch.external_id == "task_remote"
    else:
        assert "status:blocked-human-review" in forge.get_issue_labels(1)


@pytest.mark.parametrize("result", ["matched", "missing", "error"])
def test_lookup_never_implies_permission_to_relaunch(launch_env, result):
    from orchestune.dispatch.targets import LaunchCapabilities

    forge, config, plan, launch = launch_env
    launch.side_effect = OSError("response lost")
    _apply_task_launches(
        [plan], RunState(), 100.0, config, claim_fn=real_claim_fn(config)
    )
    config.dispatch_target.launch_capabilities = LaunchCapabilities(
        durable_attempt=True, lookup_by_attempt=True
    )
    with patch.object(config.dispatch_target, "lookup_launch_attempt") as lookup:
        lookup.return_value = (
            DispatchHandle(external_id="task_matched") if result == "matched" else None
        )
        if result == "error":
            lookup.side_effect = OSError("lookup unavailable")
        fresh = RunState()
        _apply_task_launches(
            [plan], fresh, 110.0, config, claim_fn=real_claim_fn(config)
        )
    lookup.assert_called_once()
    assert launch.call_count == 1
    if result == "matched":
        assert fresh.active_worktrees["1"].launch.external_id == "task_matched"
    else:
        assert "status:blocked-human-review" in forge.get_issue_labels(1)


def test_dry_run_recovery_has_no_writes_or_launches(launch_env):
    from orchestune.dispatch.cycle.run import _run_recovery_bookkeeping_boundary

    forge, config, plan, launch = launch_env
    _apply_task_launches(
        [plan], RunState(), 100.0, config, claim_fn=real_claim_fn(config)
    )
    config.apply = False
    with (
        patch.object(forge, "update_issue_body") as write,
        patch.object(forge, "add_label") as label,
    ):
        fresh = RunState()
        _run_recovery_bookkeeping_boundary(fresh, config, now=110.0)
    write.assert_not_called()
    label.assert_not_called()
    assert fresh.active_worktrees == {}
    assert launch.call_count == 1


def test_hard_stop_before_provider_resumes_same_prepared_attempt(launch_env):
    from orchestune.dispatch.attempt_record import read_attempt

    forge, config, plan, launch = launch_env
    with patch(
        "orchestune.worktree_ops.preparation.create_worktree",
        side_effect=SystemExit("stop"),
    ):
        with pytest.raises(SystemExit):
            _apply_task_launches(
                [plan], RunState(), 100.0, config, claim_fn=real_claim_fn(config)
            )
    prepared = read_attempt(forge, 1)
    assert prepared.phase == "prepared"
    launch.assert_not_called()
    _reap_stuck_claim_reservations(config)
    fresh = RunState()
    _apply_task_launches([plan], fresh, 110.0, config, claim_fn=real_claim_fn(config))
    assert fresh.active_worktrees["1"].launch.launch_attempt_id == prepared.attempt_id
    assert launch.call_count == 1


def test_ambiguous_provider_result_is_reported_only_once(launch_env):
    forge, config, plan, launch = launch_env
    launch.return_value = DispatchHandle()
    _apply_task_launches(
        [plan], RunState(), 100.0, config, claim_fn=real_claim_fn(config)
    )
    for _ in range(3):
        _apply_task_launches(
            [plan], RunState(), 110.0, config, claim_fn=real_claim_fn(config)
        )
    assert len(forge.comments[1]) == 1
    assert launch.call_count == 1


def test_recovery_does_not_take_over_another_parents_attempt(launch_env):
    from orchestune.dispatch.cycle.run import _run_recovery_bookkeeping_boundary

    forge, config, plan, launch = launch_env
    _apply_task_launches(
        [plan], RunState(), 100.0, config, claim_fn=real_claim_fn(config)
    )
    config.parent_issue_number = 200
    forge.issues[200] = make_issue(200, body="Other parent")
    fresh = RunState()
    _run_recovery_bookkeeping_boundary(fresh, config, now=110.0)
    assert fresh.active_worktrees == {}


def test_journal_does_not_override_recovery_counter_bookkeeping(launch_env):
    from orchestune.dispatch.cycle.run import _run_recovery_bookkeeping_boundary

    forge, config, plan, launch = launch_env
    state = RunState()
    _apply_task_launches([plan], state, 100.0, config, claim_fn=real_claim_fn(config))
    body = forge.issues[1].body.replace(
        "subtask_id: task-1",
        "subtask_id: task-1\nrecompute_count: 3\nforced_serial: true",
    )
    forge.update_issue_body(1, body)
    _run_recovery_bookkeeping_boundary(state, config, now=110.0)
    assert state.active_worktrees["1"].launch.recompute_count == 3
    assert state.active_worktrees["1"].launch.forced_serial


@pytest.mark.parametrize(
    "status",
    [
        "status:done",
        "status:not-needed",
        "status:manual-merge-required",
        "status:blocked-human-review",
    ],
)
def test_stale_launch_plan_does_not_override_terminal_status(launch_env, status):
    forge, config, plan, launch = launch_env
    _apply_task_launches(
        [plan], RunState(), 100.0, config, claim_fn=real_claim_fn(config)
    )
    forge.remove_label(1, "status:in-progress")
    forge.add_label(1, status)
    fresh = RunState()
    _apply_task_launches([plan], fresh, 110.0, config, claim_fn=real_claim_fn(config))
    assert fresh.active_worktrees == {}
    assert forge.get_issue_labels(1) == (status,)
    assert launch.call_count == 1


def test_unknown_launch_does_not_abort_other_selected_tasks(launch_env):
    from orchestune.dispatch.attempt_record import read_attempt

    forge, config, plan, launch = launch_env
    # #943: `make_issue`/`make_task`は既定で同じダミーfootprint("src/foo.py")を
    # 使うため、claim_taskの実際のfootprint重複判定の下では issue #1 と #2 が
    # 同じ範囲を予約しているとみなされ、issue #1側の（起動結果unknownで残った）
    # 予約がissue #2の起動をも巻き込んでブロックしてしまう。本来この2つは無関係な
    # タスクなので、重複しない別のfootprintを明示して登録する。
    forge.issues[2] = make_issue(2, footprint=("src/bar.py",))
    second = TaskLaunchPlan(
        make_task(2, footprint=("src/bar.py",)),
        "claude/issue-2-task-2",
        None,
        "origin/main",
    )
    launch.side_effect = [
        OSError("response lost"),
        DispatchHandle(external_id="task_second"),
    ]
    state = RunState()
    selected = _apply_task_launches(
        [plan, second], state, 100.0, config, claim_fn=real_claim_fn(config)
    )
    assert selected == [second.task]
    assert read_attempt(forge, 1).phase == "unknown"
    assert state.active_worktrees["2"].launch.external_id == "task_second"
    assert state.launch_history == [100.0, 100.0]
    assert launch.call_count == 2


def test_other_parent_counters_remain_monotonic(launch_env):
    from orchestune.dispatch.cycle.run import _run_recovery_bookkeeping_boundary

    forge, config, plan, launch = launch_env
    state = RunState()
    _apply_task_launches([plan], state, 100.0, config, claim_fn=real_claim_fn(config))
    config.parent_issue_number = 200
    forge.issues[200] = make_issue(200, body="Other parent")
    forge.update_issue_body(
        1,
        forge.issues[1].body.replace(
            "subtask_id: task-1",
            "subtask_id: task-1\nrecompute_count: 3\nforced_serial: true",
        ),
    )
    _run_recovery_bookkeeping_boundary(state, config, now=110.0)
    assert state.active_worktrees["1"].launch.recompute_count == 3
    assert state.active_worktrees["1"].launch.forced_serial


def test_launch_phase_launching_persisted_before_provider_and_failure_holds_launch(
    launch_env,
):
    # TDD 5: provider呼出直前にlaunchingが保存され、保存失敗時はproviderが呼ばれない
    from orchestune.models import PrRecord

    forge, config, plan, launch = launch_env
    state = RunState()

    original_save = save_run_state
    save_calls = []
    save_open_prs = []
    save_nows = []

    def mock_save(rs, path, **kwargs):
        active = rs.active_worktrees.get("1")
        if active is not None:
            save_calls.append(active.launch.launch_phase)
            save_open_prs.append(kwargs.get("open_prs"))
            save_nows.append(kwargs.get("now"))
            if active.launch.launch_phase == "launching":
                raise OSError("disk full during launching save")
        return original_save(rs, path, **kwargs)

    test_pr = PrRecord(
        number=999,
        title="Protected",
        body="",
        state="OPEN",
        head_ref="head",
        base_ref="main",
        changed_files=(),
    )
    with patch(
        "orchestune.dispatch.launch.service.save_run_state", side_effect=mock_save
    ):
        selected = _apply_task_launches(
            [plan],
            state,
            100.0,
            config,
            claim_fn=real_claim_fn(config),
            open_prs=[test_pr],
        )

    assert selected == []
    assert launch.call_count == 0
    assert "launching" in save_calls
    # #1130: the failed save restores the previous record, not a mutated copy.
    restored = state.active_worktrees["1"]
    assert restored.launch.launch_phase is None
    assert restored.claim.claim_id is not None
    # Claude review findings: open_prs and now must be threaded into launching phase save_run_state
    assert any(prs == [test_pr] for prs in save_open_prs)
    assert any(n == 100.0 for n in save_nows)


def test_clear_launch_failure_persists_failed_phase(launch_env):
    # TDD 6: 明確な起動失敗ではfailedが保存される
    from orchestune.dispatch.worktree import LaunchResult

    forge, config, plan, launch = launch_env
    state = RunState()

    failed_result = LaunchResult(
        issue_number=1,
        branch=plan.branch_name,
        worktree_path=str(config.worktree_root / "claude-issue-1-task-1"),
        pid=None,
        launched=False,
        error_message="process spawn failed",
    )

    with patch(
        "orchestune.dispatch.launch.service._launch_on_prepared_worktree",
        return_value=failed_result,
    ):
        selected = _apply_task_launches(
            [plan], state, 100.0, config, claim_fn=real_claim_fn(config)
        )

    assert selected == []
    persisted = load_run_state(config.run_state_path)
    assert persisted.active_worktrees["1"].launch.launch_phase == "failed"


def test_launch_outcome_unknown_preserves_launching_phase_and_worktree(launch_env):
    # TDD 7: LaunchOutcomeUnknownではlaunchingが残り、worktreeとactive entryが保持される
    forge, config, plan, launch = launch_env
    launch.side_effect = OSError("response lost")
    state = RunState()

    selected = _apply_task_launches(
        [plan], state, 100.0, config, claim_fn=real_claim_fn(config)
    )

    assert selected == []
    persisted = load_run_state(config.run_state_path)
    assert "1" in persisted.active_worktrees
    assert persisted.active_worktrees["1"].launch.launch_phase == "launching"


def test_launched_record_keeps_the_reservation_claim_identity(launch_env):
    # #1130: launch owner API copies the claim record unchanged from the
    # reservation and only adds launch-owned fields.
    forge, config, plan, launch = launch_env
    state = RunState()
    original_save = save_run_state
    reservations = []

    def capture_save(rs, path, **kwargs):
        active = rs.active_worktrees.get("1")
        if active is not None and active.launch.launch_phase == "launching":
            reservations.append(active)
        return original_save(rs, path, **kwargs)

    with patch(
        "orchestune.dispatch.launch.service.save_run_state", side_effect=capture_save
    ):
        selected = _apply_task_launches(
            [plan], state, 100.0, config, claim_fn=real_claim_fn(config)
        )

    assert [task.issue_number for task in selected] == [1]
    persisted = load_run_state(config.run_state_path).active_worktrees["1"]
    assert reservations, "launching phase must be saved before the provider call"
    assert persisted.claim == reservations[0].claim
    assert persisted.claim.owner_token_digest is not None
    assert persisted.launch.launch_phase == "launched"
    assert persisted.launch.external_id == "task_remote"
    assert persisted.launch.token_estimate_recorded is True
    assert persisted.completion.completion_id is None
    assert persisted.completion.completion_policy_config is not None


def test_released_attempt_is_not_recovered_or_relaunched(launch_env):
    from orchestune.dispatch.attempt_record import LaunchAttempt
    from orchestune.dispatch.launch.attempts import reconcile_attempt

    _, config, plan, launch = launch_env
    attempt = LaunchAttempt(
        "released-attempt",
        "launched",
        config.dispatch_target.target_name,
        plan.branch_name,
        plan.base_branch_for_state,
        100.0,
        external_id="old-remote",
    )
    state = RunState()
    state.recovery_receipts["release"] = {
        "operation": "release",
        "issue_number": 1,
        "claim_id": "old-claim",
        "active": {"launch_attempt_id": attempt.attempt_id},
    }
    assert reconcile_attempt(attempt, plan.task, state, config)
    assert not state.active_worktrees
    launch.assert_not_called()


@pytest.mark.parametrize(
    ("body", "labels", "task_labels", "expected"),
    [
        ((0, False), (), (), (0, False)),
        ((1, False), (), (), (1, False)),
        ((2, True), (), (), (2, True)),
        ((0, False), ("status:force-serial",), (), (0, True)),
        ((1, False), (), ("status:force-serial",), (1, True)),
    ],
)
def test_attempt_recovery_uses_the_shared_counter_rule(
    launch_env, body, labels, task_labels, expected
):
    """#1280: the same max / OR rule as a normal launch and a run-state recovery."""
    from dataclasses import replace

    from orchestune.dispatch.attempt_record import LaunchAttempt
    from orchestune.dispatch.launch.attempts import active_from_attempt
    from orchestune.issue_parsing import backfill_recovery_counters

    forge, config, plan, _launch = launch_env
    issue = forge.issues[1]
    patched = backfill_recovery_counters(issue.body, *body) or issue.body
    forge.issues[1] = replace(issue, body=patched, labels=(*issue.labels, *labels))
    task = replace(plan.task, status_labels=(*plan.task.status_labels, *task_labels))
    attempt = LaunchAttempt(
        "attempt-counters",
        "launched",
        config.dispatch_target.target_name,
        plan.branch_name,
        plan.base_branch_for_state,
        100.0,
    )

    active = active_from_attempt(attempt, task, config)

    assert (active.launch.recompute_count, active.launch.forced_serial) == expected


def test_restored_active_record_and_launching_subject_parameter_objects(launch_env):
    """#1666: restored_active_record accepts ActiveWorktreeCore, LaunchInfo, RestoredClaimIdentity; _write_launching_phase accepts LaunchingSubject."""
    from orchestune.dispatch.launch.attempts import (
        RestoredClaimIdentity,
        restored_active_record,
    )
    from orchestune.dispatch.launch.service import (
        LaunchingSubject,
        LaunchResult,
        _write_launching_phase,
    )
    from orchestune.ledger.active_records import (
        ActiveWorktreeCore,
        LaunchInfo,
    )
    from orchestune.ledger.run_state import RunState

    _forge, config, plan, _launch = launch_env
    core = ActiveWorktreeCore(
        issue_number=1,
        branch=plan.branch_name,
        worktree_path="worktrees/w1",
        declared_footprint=plan.task.footprint,
        base_branch="origin/main",
    )
    launch_info = LaunchInfo(
        recompute_count=1,
        forced_serial=True,
        external_id="ext-1",
        launch_attempt_id="attempt-1",
        launch_phase="launching",
    )
    claim = RestoredClaimIdentity(
        owner_kind="dispatch",
        claim_id="claim-1",
        reservation_kind="footprint",
        repository_id="repo-1",
        owner_token_digest="digest-1",
    )
    active = restored_active_record(core=core, launch=launch_info, claim=claim)
    assert active.core == core
    assert active.launch == launch_info
    assert active.claim.claim_id == "claim-1"
    assert active.claim.claimed_at == 0.0
    assert active.claim.base_sha is None
    assert active.claim.base_ref == "origin/main"

    held = LaunchResult(
        issue_number=1,
        branch=plan.branch_name,
        worktree_path="worktrees/w1",
        pid=None,
        launched=False,
        held=True,
    )
    subject = LaunchingSubject(
        issue_number=1,
        key="1",
        active_entry=active,
        held=held,
        issue=_forge.issues[1],
        task_forced_serial=True,
    )
    state = RunState()
    res = _write_launching_phase(subject, state, config, now=100.0, open_prs=())
    assert res is None
    assert state.active_worktrees["1"].launch.launch_phase == "launching"

    legacy_active = restored_active_record(
        issue_number=1,
        branch=plan.branch_name,
        worktree_path="worktrees/w1",
        footprint=plan.task.footprint,
        recompute_count=1,
        forced_serial=True,
        external_id="ext-1",
        external_url=None,
        base_branch="origin/main",
        profile=None,
        model=None,
        reasoning_effort=None,
        selection_reason=None,
        owner_kind="dispatch",
        claim_id="claim-1",
        reservation_kind="footprint",
        repository_id="repo-1",
        owner_token_digest="digest-1",
    )
    assert legacy_active.core == core
    with pytest.raises(TypeError, match="unexpected keyword"):
        restored_active_record(core=core, launch=launch_info, claim=claim, extra=1)
