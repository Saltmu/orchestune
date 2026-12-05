"""`orchestune status` CLI配線（引数解析・`--watch`ループ）のテスト。

`tests/test_monitor.py`から、ステータス集計ドメインロジック本体のテストを
`status_snapshot`モジュールの新設（アーキテクチャ層L2への切り出し）に合わせて
`test_status_snapshot.py`へ分離した残り、`main()`のCLIレベルの挙動のみを
本ファイルに残している。
"""

import io
import json
import os
import re
import time
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

import orchestune.monitor as monitor
import orchestune.parent_status as parent_status
from orchestune.infra.cli_output import CliOutput, make_output
from orchestune.infra.cli_progress import progress
from orchestune.issue_parsing import ChildDiscoveryResult
from orchestune.labels import StatusLabel
from orchestune.ledger.run_state import RunState
from orchestune.models import IssueRecord
from orchestune.monitor import main
from tests.dispatch_test_support import make_test_active_worktree
from tests.dispatch_test_support import save_locked_run_state as save_run_state


@pytest.fixture(autouse=True)
def _stub_get_issue_labels(fake_forge):
    """既定ではstatus:in-progressを返し、PID/external_idベースの分類テストが
    従来通り動作するようにする。"""
    fake_forge.get_issue_labels.return_value = ("status:in-progress",)
    yield fake_forge


def _active(**overrides):
    defaults = dict(
        issue_number=133,
        branch="claude/issue-133-monitor-cli",
        worktree_path="worktrees/w1",
        pid=os.getpid(),
        started_at=1_700_000_000.0,
        declared_footprint=("orchestune/monitor.py",),
    )
    defaults.update(overrides)
    return make_test_active_worktree(**defaults)


class TestMain:
    def test_one_shot_mode_prints_report_and_returns_zero(
        self, tmp_path, capsys, fake_forge
    ):
        run_state_path = tmp_path / "run_state.json"
        state = RunState(active_worktrees={"133": _active()})
        save_run_state(state, run_state_path)

        exit_code = main(
            [
                "--run-state-path",
                str(run_state_path),
                "--log-dir",
                str(tmp_path / "logs"),
            ],
            forge=fake_forge,
        )

        captured = capsys.readouterr()
        assert exit_code == 0
        assert "#133" in captured.out

    def test_one_shot_mode_no_active_worktrees(self, tmp_path, capsys):
        exit_code = main(
            [
                "--run-state-path",
                str(tmp_path / "run_state.json"),
                "--log-dir",
                str(tmp_path / "logs"),
            ]
        )

        captured = capsys.readouterr()
        assert exit_code == 0
        assert "現在アクティブなディスパッチはありません" in captured.out

    def test_watch_mode_loops_until_keyboard_interrupt(
        self, tmp_path, capsys, monkeypatch, _stub_get_issue_labels
    ):
        run_state_path = tmp_path / "run_state.json"
        state = RunState(active_worktrees={"133": _active()})
        save_run_state(state, run_state_path)

        sleep_mock = Mock(side_effect=[None, KeyboardInterrupt])
        monkeypatch.setattr(time, "sleep", sleep_mock)

        exit_code = main(
            [
                "--run-state-path",
                str(run_state_path),
                "--log-dir",
                str(tmp_path / "logs"),
                "--watch",
                "--interval",
                "1",
            ],
            forge=_stub_get_issue_labels,
        )

        captured = capsys.readouterr()
        assert exit_code == 0
        assert captured.out.count("[RUNNING] Issue #133") == 2
        assert sleep_mock.call_count == 2

    def test_watch_mode_reuses_label_cache_across_iterations(
        self, tmp_path, monkeypatch, _stub_get_issue_labels
    ):
        run_state_path = tmp_path / "run_state.json"
        state = RunState(active_worktrees={"133": _active()})
        save_run_state(state, run_state_path)

        sleep_mock = Mock(side_effect=[None, KeyboardInterrupt])
        monkeypatch.setattr(time, "sleep", sleep_mock)

        main(
            [
                "--run-state-path",
                str(run_state_path),
                "--log-dir",
                str(tmp_path / "logs"),
                "--watch",
                "--interval",
                "1",
            ],
            forge=_stub_get_issue_labels,
        )

        # #137: watchループ間でラベルキャッシュを共有し、interval(1秒)ごとに
        # activeなIssue数だけgh呼び出しが増え続けないことを保証する。
        assert _stub_get_issue_labels.get_issue_labels.call_count == 1

    def test_interval_zero_is_rejected(self, tmp_path, capsys):
        with pytest.raises(SystemExit) as exc_info:
            main(
                [
                    "--run-state-path",
                    str(tmp_path / "run_state.json"),
                    "--log-dir",
                    str(tmp_path / "logs"),
                    "--watch",
                    "--interval",
                    "0",
                ]
            )
        assert exc_info.value.code == 2

    def test_interval_negative_is_rejected(self, tmp_path):
        with pytest.raises(SystemExit) as exc_info:
            main(
                [
                    "--run-state-path",
                    str(tmp_path / "run_state.json"),
                    "--log-dir",
                    str(tmp_path / "logs"),
                    "--watch",
                    "--interval",
                    "-1",
                ]
            )
        assert exc_info.value.code == 2

    def test_tail_lines_negative_is_rejected(self, tmp_path):
        with pytest.raises(SystemExit) as exc_info:
            main(
                [
                    "--run-state-path",
                    str(tmp_path / "run_state.json"),
                    "--log-dir",
                    str(tmp_path / "logs"),
                    "--tail-lines",
                    "-1",
                ]
            )
        assert exc_info.value.code == 2

    def test_interval_non_integer_is_rejected(self, tmp_path):
        with pytest.raises(SystemExit) as exc_info:
            main(
                [
                    "--run-state-path",
                    str(tmp_path / "run_state.json"),
                    "--log-dir",
                    str(tmp_path / "logs"),
                    "--watch",
                    "--interval",
                    "abc",
                ]
            )
        assert exc_info.value.code == 2

    def test_tail_lines_non_integer_is_rejected(self, tmp_path):
        with pytest.raises(SystemExit) as exc_info:
            main(
                [
                    "--run-state-path",
                    str(tmp_path / "run_state.json"),
                    "--log-dir",
                    str(tmp_path / "logs"),
                    "--tail-lines",
                    "abc",
                ]
            )
        assert exc_info.value.code == 2

    def test_tail_lines_zero_shows_no_log_tail(
        self, tmp_path, capsys, _stub_get_issue_labels
    ):
        run_state_path = tmp_path / "run_state.json"
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        (log_dir / "claude-issue-133-monitor-cli.log").write_text("hello\nworld\n")
        save_run_state(RunState(active_worktrees={"133": _active()}), run_state_path)

        exit_code = main(
            [
                "--run-state-path",
                str(run_state_path),
                "--log-dir",
                str(log_dir),
                "--tail-lines",
                "0",
            ],
            forge=_stub_get_issue_labels,
        )

        captured = capsys.readouterr()
        assert exit_code == 0
        assert "hello" not in captured.out


ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
HIDE_CURSOR = "\x1b[?25l"
SHOW_CURSOR = "\x1b[?25h"
NOW = 1_700_000_100.0
STOPPED = "監視を終了しました。"


class FakeStream(io.StringIO):
    def __init__(self, *, tty: bool) -> None:
        super().__init__()
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty

    @property
    def encoding(self) -> str:  # type: ignore[override]
        return "utf-8"


def _output(*, tty: bool, env: dict[str, str] | None = None, width: int = 140):
    stream = FakeStream(tty=tty)
    out: CliOutput = make_output(stream, env=env or {}, width=width)
    return out, stream


def _watch_args(tmp_path, *, interval: int = 2, tail_lines: int | None = None):
    run_state_path = tmp_path / "run_state.json"
    log_dir = tmp_path / "logs"
    log_dir.mkdir(exist_ok=True)
    (log_dir / "claude-issue-133-monitor-cli.log").write_text("log-one\nlog-two\n")
    save_run_state(RunState(active_worktrees={"133": _active()}), run_state_path)
    args = ["--run-state-path", str(run_state_path), "--log-dir", str(log_dir)]
    if tail_lines is not None:
        args += ["--tail-lines", str(tail_lines)]
    return [*args, "--watch", "--interval", str(interval)]


def _fake_sleep(*effects):
    return Mock(side_effect=list(effects))


class TestWatchPlain:
    def test_non_tty_appends_static_snapshots_without_control_characters(
        self, tmp_path, _stub_get_issue_labels
    ):
        out, stream = _output(tty=False)
        sleep = _fake_sleep(None, None, KeyboardInterrupt)

        exit_code = main(
            _watch_args(tmp_path, interval=2),
            forge=_stub_get_issue_labels,
            output=out,
            clock=lambda: NOW,
            sleep=sleep,
        )

        text = stream.getvalue()
        assert exit_code == 0
        assert text.count("Issue #133") == 3
        assert text.count("2秒ごとに自動更新します。Ctrl+Cで終了してください。") == 3
        assert "\x1b" not in text and "\r" not in text
        assert text.rstrip().endswith(STOPPED)
        assert [c.args for c in sleep.call_args_list] == [(2,), (2,), (2,)]

    def test_plain_snapshot_matches_the_existing_report(
        self, tmp_path, _stub_get_issue_labels
    ):
        from orchestune.status_snapshot import (
            build_status_snapshot,
            format_status_report,
        )

        out, stream = _output(tty=False)
        args = _watch_args(tmp_path)
        main(
            args,
            forge=_stub_get_issue_labels,
            output=out,
            clock=lambda: NOW,
            sleep=_fake_sleep(KeyboardInterrupt),
        )
        snapshot = build_status_snapshot(
            tmp_path / "run_state.json",
            tmp_path / "logs",
            NOW,
            3,
            {},
            forge=_stub_get_issue_labels,
        )
        assert format_status_report(snapshot, NOW) in stream.getvalue()

    def test_plain_env_on_a_tty_is_static(self, tmp_path, _stub_get_issue_labels):
        out, stream = _output(tty=True, env={"ORCHESTUNE_CLI_PLAIN": "1"})
        main(
            _watch_args(tmp_path),
            forge=_stub_get_issue_labels,
            output=out,
            clock=lambda: NOW,
            sleep=_fake_sleep(None, KeyboardInterrupt),
        )
        text = stream.getvalue()
        assert text.count("Issue #133") == 2
        assert "\x1b" not in text

    def test_snapshot_and_label_calls_are_not_multiplied_by_rendering(
        self, tmp_path, monkeypatch, _stub_get_issue_labels
    ):
        calls = []
        real = monitor.build_status_snapshot

        def counting(*args, **kwargs):
            calls.append(args[2])
            return real(*args, **kwargs)

        monkeypatch.setattr(monitor, "build_status_snapshot", counting)
        out, _ = _output(tty=False)
        times = iter([NOW, NOW + 3, NOW + 6])

        main(
            _watch_args(tmp_path),
            forge=_stub_get_issue_labels,
            output=out,
            clock=lambda: next(times),
            sleep=_fake_sleep(None, None, KeyboardInterrupt),
        )

        assert calls == [NOW, NOW + 3, NOW + 6]
        # label cache TTL (15s) still covers all three snapshots: one API call.
        assert _stub_get_issue_labels.get_issue_labels.call_count == 1


class TestWatchLive:
    def test_tty_updates_in_place_and_restores_the_cursor(
        self, tmp_path, _stub_get_issue_labels
    ):
        out, stream = _output(tty=True)
        sleep = _fake_sleep(None, KeyboardInterrupt)

        exit_code = main(
            _watch_args(tmp_path, interval=4),
            forge=_stub_get_issue_labels,
            output=out,
            clock=lambda: NOW,
            sleep=sleep,
        )

        raw = stream.getvalue()
        text = ANSI.sub("", raw)
        assert exit_code == 0
        assert HIDE_CURSOR in raw
        assert raw.rindex(SHOW_CURSOR) > raw.rindex(HIDE_CURSOR)
        assert "\x1b[2J" not in raw
        assert "#133" in text and "RUNNING" in text
        assert "4秒ごとに自動更新します。Ctrl+Cで終了してください。" in text
        assert text.rstrip().endswith(STOPPED)
        assert sleep.call_count == 2

    def test_exception_closes_the_live_display(
        self, tmp_path, monkeypatch, _stub_get_issue_labels
    ):
        real = monitor.build_status_snapshot
        count = {"n": 0}

        def flaky(*args, **kwargs):
            count["n"] += 1
            if count["n"] == 2:
                raise RuntimeError("snapshot failed")
            return real(*args, **kwargs)

        monkeypatch.setattr(monitor, "build_status_snapshot", flaky)
        out, stream = _output(tty=True)

        with pytest.raises(RuntimeError, match="snapshot failed"):
            main(
                _watch_args(tmp_path),
                forge=_stub_get_issue_labels,
                output=out,
                clock=lambda: NOW,
                sleep=_fake_sleep(None, None),
            )

        raw = stream.getvalue()
        assert raw.rindex(SHOW_CURSOR) > raw.rindex(HIDE_CURSOR)

    def test_interrupt_while_building_a_snapshot_still_exits_zero(
        self, tmp_path, monkeypatch, _stub_get_issue_labels
    ):
        def interrupted(*args, **kwargs):
            raise KeyboardInterrupt

        monkeypatch.setattr(monitor, "build_status_snapshot", interrupted)
        out, stream = _output(tty=True)

        exit_code = main(
            _watch_args(tmp_path),
            forge=_stub_get_issue_labels,
            output=out,
            clock=lambda: NOW,
            sleep=_fake_sleep(),
        )

        assert exit_code == 0
        assert STOPPED in ANSI.sub("", stream.getvalue())


def _many_tasks_args(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir(exist_ok=True)
    active = {}
    for number in (134, 135, 136):
        branch = f"claude/issue-{number}-task"
        (log_dir / f"claude-issue-{number}-task.log").write_text(
            f"log-{number}-a\nlog-{number}-b\nlog-{number}-c\n"
        )
        active[str(number)] = _active(issue_number=number, branch=branch)
    run_state_path = tmp_path / "run_state.json"
    save_run_state(RunState(active_worktrees=active), run_state_path)
    return [
        "--run-state-path",
        str(run_state_path),
        "--log-dir",
        str(log_dir),
        "--watch",
    ]


def _watch_frame(tmp_path, forge, lines: str) -> str:
    """Render one watch frame (footer given) exactly as the Live display shows it.

    Live crops on screen while running, so the frame is rendered through ``emit``
    to see what the display is given.
    """
    args = _many_tasks_args(tmp_path)
    snapshot = monitor.build_status_snapshot(args[1], args[3], NOW, 3, {}, forge=forge)
    out, stream = _output(tty=True, env={"LINES": lines})
    out.emit(monitor.status_block(out, snapshot, NOW, "3秒ごとに自動更新します。"))
    return ANSI.sub("", stream.getvalue())


def _assert_live_frame_fits(tmp_path, forge) -> None:
    """The Live region itself must keep the attention line and the watch footer."""
    args = _many_tasks_args(tmp_path)
    snapshot = monitor.build_status_snapshot(args[1], args[3], NOW, 3, {}, forge=forge)
    footer = "3秒ごとに自動更新します。"
    out, stream = _output(tty=True, env={"LINES": "14"})
    block = monitor.status_block(out, snapshot, NOW, footer)
    console = out.console
    assert console is not None
    rendered = console.render_lines(block.rich, console.options, pad=False)
    assert len(rendered) < console.height
    with progress(out) as handle:
        handle.update(block)
        shown = ANSI.sub("", stream.getvalue())
    assert "要対応:" in shown
    assert "orchestune status" in shown
    assert footer in shown
    assert "..." not in shown


class TestWatchLiveOverflow:
    def test_frame_taller_than_the_screen_degrades_to_the_table(
        self, tmp_path, _stub_get_issue_labels
    ):
        text = _watch_frame(tmp_path, _stub_get_issue_labels, "14")

        assert "#134" in text and "#135" in text and "#136" in text
        assert "表示領域に収まらない" in text
        assert "要対応:" in text
        assert "orchestune status" in text
        assert "3秒ごとに自動更新します。" in text
        assert "log-136-a" not in text
        _assert_live_frame_fits(tmp_path, _stub_get_issue_labels)

    def test_frame_that_fits_keeps_every_detail(self, tmp_path, _stub_get_issue_labels):
        text = _watch_frame(tmp_path, _stub_get_issue_labels, "100")

        assert "表示領域に収まらない" not in text
        assert "log-136-c" in text

    def test_one_shot_is_never_degraded(self, tmp_path, _stub_get_issue_labels):
        out, stream = _output(tty=True, env={"LINES": "14"})

        main(
            _many_tasks_args(tmp_path)[:-1],
            forge=_stub_get_issue_labels,
            output=out,
            clock=lambda: NOW,
        )

        text = ANSI.sub("", stream.getvalue())
        assert "表示領域に収まらない" not in text
        assert "log-136-c" in text


class TestOneShotDisplay:
    def test_tty_shows_table_and_details(self, tmp_path, _stub_get_issue_labels):
        out, stream = _output(tty=True)
        args = _watch_args(tmp_path)[:-3]  # drop --watch --interval N

        exit_code = main(
            args,
            forge=_stub_get_issue_labels,
            output=out,
            clock=lambda: NOW,
        )

        text = ANSI.sub("", stream.getvalue())
        assert exit_code == 0
        for expected in (
            "State",
            "Issue",
            "Subtask",
            "Elapsed",
            "Branch",
            "monitor-cli",
            "claude/issue-133-monitor-cli",
            "workerは実行中",
            "worktrees/w1",
            "ログ末尾",
            "log-one",
            "log-two",
        ):
            assert expected in text, expected

    def test_tty_table_elapsed_matches_the_plain_report(
        self, tmp_path, _stub_get_issue_labels
    ):
        from orchestune.status_snapshot import (
            build_status_snapshot,
            format_status_report,
        )

        started = [NOW - 5, NOW - 754, NOW - 3661]
        snapshot = build_status_snapshot(
            tmp_path / "none.json", tmp_path, NOW, 0, {}, forge=_stub_get_issue_labels
        )
        for start in started:
            status = _worktree_status(start)
            snapshot.worktrees[:] = [status]
            elapsed = monitor.present_status(snapshot, NOW).rows[0][3]
            assert f"経過時間: {elapsed}" in format_status_report(snapshot, NOW)

    def test_tty_with_no_dispatch_says_so(self, tmp_path):
        out, stream = _output(tty=True)
        main(
            ["--run-state-path", str(tmp_path / "rs.json")],
            output=out,
            clock=lambda: NOW,
        )
        assert "現在アクティブなディスパッチはありません" in ANSI.sub(
            "", stream.getvalue()
        )

    def test_external_session_and_label_failure_are_shown(
        self, tmp_path, _stub_get_issue_labels
    ):
        _stub_get_issue_labels.get_issue_labels.side_effect = RuntimeError("gh")
        run_state_path = tmp_path / "run_state.json"
        active = _active(
            pid=None,
            external_id="ext-1",
            external_url="https://example.invalid/s/1",
            started_at=None,
        )
        save_run_state(RunState(active_worktrees={"133": active}), run_state_path)
        out, stream = _output(tty=True)

        main(
            ["--run-state-path", str(run_state_path), "--log-dir", str(tmp_path)],
            forge=_stub_get_issue_labels,
            output=out,
            clock=lambda: NOW,
        )

        text = ANSI.sub("", stream.getvalue())
        assert "ext-1" in text and "https://example.invalid/s/1" in text
        assert "ラベル取得失敗" in text
        assert "不明（自己修復により開始時刻を復元できません）" in text

    def test_control_characters_in_log_tail_are_not_emitted(
        self, tmp_path, _stub_get_issue_labels
    ):
        run_state_path = tmp_path / "run_state.json"
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        (log_dir / "claude-issue-133-monitor-cli.log").write_text(
            "evil\x1b[2Jtext\x1b]0;title\x07\n"
        )
        save_run_state(RunState(active_worktrees={"133": _active()}), run_state_path)
        out, stream = _output(tty=True)

        main(
            ["--run-state-path", str(run_state_path), "--log-dir", str(log_dir)],
            forge=_stub_get_issue_labels,
            output=out,
            clock=lambda: NOW,
        )

        raw = stream.getvalue()
        assert "\x1b[2J" not in raw and "\x1b]0;" not in raw
        assert "eviltext" in ANSI.sub("", raw)


def _worktree_status(started_at: float):
    from orchestune.status_snapshot import MonitorState, WorktreeStatus

    return WorktreeStatus(
        issue_number=7,
        subtask_id="s",
        branch="claude/issue-7-s",
        pid=4_200_001,
        alive=True,
        started_at=started_at,
        elapsed_seconds=NOW - started_at,
        worktree_path="w",
        external_id=None,
        external_url=None,
        log_tail=[],
        state=MonitorState.RUNNING,
    )


def _saved_parent_report(path, repository_id):
    path.write_text(
        json.dumps(
            {
                "selected": [],
                "parent_integration": {
                    "version": 1,
                    "repository_id": repository_id,
                    "parent_issue": 100,
                    "observed_at": "2020-01-01T00:00:00Z",
                    "mode": "apply",
                    "executed": True,
                    "status": "review_gate_blocked",
                    "failures": [
                        {
                            "kind": "child_review_gate",
                            "reason": "absent",
                            "issue_number": 10,
                            "expected_sha": "abc",
                        }
                    ],
                },
            }
        ),
        encoding="utf-8",
    )


class TestParentIntegrationCli:
    def test_flags_must_be_paired_and_cannot_watch(self, tmp_path):
        path = tmp_path / "result.json"
        path.write_text("{}", encoding="utf-8")
        with pytest.raises(SystemExit) as report_only:
            main(["--dispatch-report", str(path)])
        assert report_only.value.code == 2
        with pytest.raises(SystemExit) as watched_report:
            main(["--dispatch-report", str(path), "--watch"])
        assert watched_report.value.code == 2
        with pytest.raises(SystemExit) as watched:
            main(
                [
                    "--parent-issue",
                    "100",
                    "--dispatch-report",
                    str(path),
                    "--watch",
                ]
            )
        assert watched.value.code == 2
        with pytest.raises(SystemExit) as short:
            main(["-p", "100", "--dispatch-report", str(path), "--watch"])
        assert short.value.code == 2
        with pytest.raises(SystemExit) as zero:
            main(["-p", "0"])
        assert zero.value.code == 2

    def test_tty_and_plain_print_the_same_observation(
        self, tmp_path, _stub_get_issue_labels
    ):
        from orchestune.status_snapshot import observe_repository_id

        path = tmp_path / "result.json"
        before = None
        _saved_parent_report(path, observe_repository_id())
        before = path.read_bytes()
        args = ["--parent-issue", "100", "--dispatch-report", str(path)]
        plain, plain_stream = _output(tty=False)
        rich, rich_stream = _output(tty=True)
        assert main(args, forge=_stub_get_issue_labels, output=plain) == 0
        assert main(args, forge=_stub_get_issue_labels, output=rich) == 0
        plain_text = plain_stream.getvalue()
        rich_text = ANSI.sub("", rich_stream.getvalue())
        assert "確認済みの子 Issue: #10" in plain_text
        assert plain_text.strip() == rich_text.strip()
        assert path.read_bytes() == before
        _stub_get_issue_labels.add_comment.assert_not_called()
        _stub_get_issue_labels.add_label.assert_not_called()
        _stub_get_issue_labels.get_issue_labels.assert_not_called()

    def test_corrupt_report_is_unknown_and_does_not_write(self, tmp_path, capsys):
        path = tmp_path / "result.json"
        path.write_text("{", encoding="utf-8")
        assert main(["--parent-issue", "100", "--dispatch-report", str(path)]) == 0
        assert "現在の状態は不明" in capsys.readouterr().out
        assert path.read_text(encoding="utf-8") == "{"

    def test_saved_dispatch_report_reaches_the_root_cli(self, tmp_path, capsys):
        from datetime import UTC, datetime

        from orchestune.cli import main as root_main
        from orchestune.dispatch import dispatcher as dispatcher_module
        from orchestune.dispatch.dispatcher import (
            _DispatcherRunResult,
            _execute_and_save,
        )
        from orchestune.dispatch.reporting.report_output import reserve_report
        from orchestune.status_snapshot import observe_repository_id
        from tests.test_dispatch_report_output import _report, config

        cfg = config(tmp_path, tmp_path / "result.json")
        cfg.apply = True
        result = _DispatcherRunResult(
            report=_report(),
            post_cycle_results=[],
            integrator_run_report={
                "status": "review_gate_blocked",
                "child_review_gate_failures": [
                    {
                        "reason": "sha_mismatch",
                        "issue_number": 10,
                        "expected_sha": "abc",
                    }
                ],
            },
        )
        with (
            patch.object(dispatcher_module, "_run_dispatcher", return_value=result),
            patch.object(dispatcher_module, "_emit_dispatcher_report"),
            patch.object(
                dispatcher_module,
                "_utc_now",
                return_value=datetime(2026, 11, 14, 7, 0, tzinfo=UTC),
            ),
            reserve_report(cfg, "run") as output,
        ):
            assert _execute_and_save(cfg, output) == 0
        saved = json.loads(output.path.read_text(encoding="utf-8"))
        assert "selected" in saved
        assert saved["parent_integration"]["repository_id"] == observe_repository_id()
        import sys

        sys.argv = [
            "orchestune",
            "status",
            "--parent-issue",
            "1070",
            "--dispatch-report",
            str(output.path),
        ]
        root_main()
        text = capsys.readouterr().out
        assert "確認済みの子 Issue: #10" in text
        assert "対象 SHA: abc" in text
        assert json.loads(output.path.read_text(encoding="utf-8")) == saved


def _parent_child(number: int) -> IssueRecord:
    return IssueRecord(
        number,
        f"child {number}",
        "",
        (StatusLabel.IN_PROGRESS.value,),
        "2020-01-01T00:00:00Z",
    )


def _install_parent_readers(monkeypatch, numbers: tuple[int, ...]) -> dict[str, int]:
    calls = {"children": 0, "attempts": 0}
    issues = [_parent_child(number) for number in numbers]

    def children_reader(forge: object, parent: int) -> ChildDiscoveryResult:
        calls["children"] += 1
        return ChildDiscoveryResult(issues=issues, metadata_search_supported=True)

    def attempts_reader(forge: object, parent: int) -> list[object]:
        calls["attempts"] += 1
        return []

    monkeypatch.setattr(parent_status, "find_children_by_parent", children_reader)
    monkeypatch.setattr(parent_status, "find_open_attempts", attempts_reader)
    return calls


def _parent_dashboard_args(
    tmp_path, numbers: tuple[int, ...], logs: dict[int, str]
) -> tuple[list[str], object, object]:
    from orchestune.status_snapshot import observe_repository_id

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    active = {}
    for number in numbers:
        branch = f"claude/issue-{number}-monitor-cli"
        slug = branch.replace("/", "-")
        (log_dir / f"{slug}.log").write_text(
            logs.get(number, "log-line\n"), encoding="utf-8"
        )
        active[str(number)] = _active(issue_number=number, branch=branch)
    run_state = tmp_path / "run_state.json"
    save_run_state(RunState(active_worktrees=active), run_state)
    report_dir = tmp_path / "reports"
    report = report_dir / "parent-100" / "run-1" / "result.json"
    report.parent.mkdir(parents=True)
    _saved_parent_report(report, observe_repository_id())
    args = [
        "-p",
        "100",
        "--run-state-path",
        str(run_state),
        "--log-dir",
        str(log_dir),
        "--report-dir",
        str(report_dir),
    ]
    return args, report, run_state


class TestParentDashboard:
    def test_one_shot_shows_sections_and_sanitizes_control_characters(
        self, tmp_path, monkeypatch, _stub_get_issue_labels
    ):
        _install_parent_readers(monkeypatch, (133,))
        args, report, _run_state = _parent_dashboard_args(
            tmp_path,
            (133,),
            {133: "evil\x1b[2Jtext\x1b]0;title\x07\n"},
        )
        before = report.read_bytes()
        plain, plain_stream = _output(tty=False)
        rich, rich_stream = _output(tty=True)
        forced_plain, forced_stream = _output(
            tty=True, env={"ORCHESTUNE_CLI_PLAIN": "1"}
        )

        assert (
            main(args, forge=_stub_get_issue_labels, output=plain, clock=lambda: NOW)
            == 0
        )
        assert (
            main(args, forge=_stub_get_issue_labels, output=rich, clock=lambda: NOW)
            == 0
        )
        assert (
            main(
                args,
                forge=_stub_get_issue_labels,
                output=forced_plain,
                clock=lambda: NOW,
            )
            == 0
        )

        plain_text = plain_stream.getvalue()
        rich_text = ANSI.sub("", rich_stream.getvalue())
        forced_text = forced_stream.getvalue()
        for text in (plain_text, rich_text, forced_text):
            assert "Orchestune parent status (#100," in text
            assert "親 Issue サマリー" in text
            assert "OPEN: 1" in text
            assert "[RUNNING] Issue #133" in text
            assert "統合・レビュー状態" in text
            assert "確認済みの子 Issue: #10" in text
            assert "次の操作案内" in text
            assert "案内:" in text
            assert "eviltext" in text
        assert "\x1b" not in plain_text and "\x1b" not in forced_text
        assert "\x1b[2J" not in rich_stream.getvalue()
        assert "\x1b]0;" not in rich_stream.getvalue()
        assert "項目" in rich_text and "State" in rich_text
        assert report.read_bytes() == before
        _stub_get_issue_labels.add_comment.assert_not_called()
        _stub_get_issue_labels.add_label.assert_not_called()

    def test_watch_reuses_observation_and_label_caches(
        self, tmp_path, monkeypatch, _stub_get_issue_labels
    ):
        calls = _install_parent_readers(monkeypatch, (133,))
        args, report, run_state = _parent_dashboard_args(
            tmp_path, (133, 999), {133: "kept-log\n", 999: "outside-log\n"}
        )
        before_state = run_state.read_bytes()
        flips = {"n": 0}

        def sleep(_interval: float) -> None:
            flips["n"] += 1
            if flips["n"] == 1:
                report.write_text("{", encoding="utf-8")
                return None
            if flips["n"] == 2:
                return None
            raise KeyboardInterrupt

        out, stream = _output(tty=False)
        exit_code = main(
            [*args, "--watch", "--interval", "2"],
            forge=_stub_get_issue_labels,
            output=out,
            clock=lambda: NOW,
            sleep=sleep,
        )

        text = stream.getvalue()
        assert exit_code == 0
        assert calls == {"children": 1, "attempts": 1}
        assert _stub_get_issue_labels.get_issue_labels.call_count == 1
        assert "確認済みの子 Issue: #10" in text
        assert "現在の状態は不明" in text
        assert text.count("2秒ごとに自動更新します。Ctrl+Cで終了してください。") == 3
        assert "\x1b" not in text
        assert text.rstrip().endswith(STOPPED)
        assert run_state.read_bytes() == before_state

    def test_short_watch_keeps_summary_and_one_shot_stays_full(
        self, tmp_path, monkeypatch, _stub_get_issue_labels
    ):
        _install_parent_readers(monkeypatch, (134, 135, 136))
        logs = {
            number: "".join(f"log-{number}-{name}\n" for name in ("a", "b", "c"))
            for number in (134, 135, 136)
        }
        args, _report, _run_state = _parent_dashboard_args(
            tmp_path, (134, 135, 136), logs
        )
        footer = "3秒ごとに自動更新します。Ctrl+Cで終了してください。"
        out, stream = _output(tty=True, env={"LINES": "14"})
        exit_code = main(
            [*args, "--watch", "--interval", "3"],
            forge=_stub_get_issue_labels,
            output=out,
            clock=lambda: NOW,
            sleep=_fake_sleep(KeyboardInterrupt),
        )
        watched = ANSI.sub("", stream.getvalue())
        assert exit_code == 0
        assert "表示領域に収まらない" in watched
        assert "要対応" in watched
        assert "orchestune status -p 100" in watched
        assert footer in watched
        assert "log-136-c" not in watched
        assert watched.rstrip().endswith(STOPPED)

        one_shot, one_stream = _output(tty=True, env={"LINES": "14"})
        assert (
            main(args, forge=_stub_get_issue_labels, output=one_shot, clock=lambda: NOW)
            == 0
        )
        full = ANSI.sub("", one_stream.getvalue())
        assert "表示領域に収まらない" not in full
        assert "log-136-c" in full

    def test_short_overflow_keeps_footer_and_parent_command(self):
        from orchestune.operator_guidance import (
            EvidenceState,
            NextOwner,
            OperatorGuidance,
            ProgressOutlook,
        )
        from orchestune.parent_status import (
            AttemptRollup,
            ChildRollup,
            IntegrationRollup,
            ParentStatusSnapshot,
            SessionRollup,
        )

        def snapshot(statuses: tuple[str, ...], codes: tuple[str, ...]):
            guidance = OperatorGuidance(
                target="parent",
                stage="review",
                reason_codes=codes,
                explanation="observed",
                next_owner=NextOwner.USER,
                progress=ProgressOutlook.MANUAL,
                progress_condition=None,
                actions=(),
                references=(),
                evidence_state=EvidenceState.CURRENT,
                evidence_note="",
            )
            return ParentStatusSnapshot(
                parent_issue=100,
                now=NOW,
                children=ChildRollup(
                    tuple((name, 1) for name in statuses),
                    0,
                    len(statuses),
                    0,
                    EvidenceState.CURRENT,
                    None,
                ),
                sessions=SessionRollup((), None, True, EvidenceState.CURRENT, None),
                integration=IntegrationRollup("確認済み", None, (), False),
                attempts=AttemptRollup((), EvidenceState.CURRENT, None),
                next_actions=guidance,
                report_dir=Path("."),
                report_dir_note=None,
            )

        footer = "3秒ごとに自動更新します。Ctrl+Cで終了してください。"

        def shown(out, statuses, codes):
            block = monitor.parent_status_block(
                out, snapshot(statuses, codes), NOW, footer
            )
            assert out.console is not None
            rendered = out.console.render_lines(
                block.rich, out.console.options, pad=False
            )
            text = "\n".join("".join(seg.text for seg in line) for line in rendered)
            return rendered, text

        wide, _wide_stream = _output(tty=True, env={"LINES": "14"})
        wide_lines, wide_text = shown(
            wide,
            (
                "status:queued",
                "status:in-progress",
                "status:done",
                "status:blocked-human-review",
            ),
            (),
        )
        assert len(wide_lines) < wide.console.height
        assert "OPEN" in wide_text
        assert "orchestune status -p 100" in wide_text
        assert footer in wide_text

        narrow, _narrow_stream = _output(tty=True, env={"LINES": "14"}, width=80)
        codes = tuple(f"review-status:{number}" for number in range(1, 7))
        narrow_lines, narrow_text = shown(narrow, ("status:in-progress",), codes)
        assert len(narrow_lines) < narrow.console.height
        assert "orchestune status -p 100" in narrow_text
        assert footer in narrow_text


def test_parent_status_detail_shows_blocked_triage_and_done_coexistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import MagicMock

    from orchestune.issue_parsing import ChildDiscoveryResult
    from orchestune.models import IssueRecord

    issues = ChildDiscoveryResult(
        issues=[
            IssueRecord(
                number=2076,
                title="external held done",
                body="",
                labels=("status:done", "status:blocked-human-review"),
                state="OPEN",
                created_at="",
            ),
            IssueRecord(
                number=2077,
                title="review gate blocked",
                body="",
                labels=("status:blocked-human-review",),
                state="OPEN",
                created_at="",
            ),
        ],
        metadata_search_supported=True,
    )
    forge = MagicMock()
    forge.list_all_issue_comments.side_effect = lambda num: (
        [{"body": "<!-- orchestune:notice:external-execution-held -->"}]
        if num == 2076
        else [{"body": "<!-- orchestune:child-review-gate digest=abc -->"}]
    )
    monkeypatch.setattr(
        "orchestune.parent_status.find_children_by_parent", lambda _f, _p: issues
    )
    monkeypatch.setattr(
        "orchestune.parent_status.find_open_attempts", lambda _f, _p: []
    )
    monkeypatch.chdir(tmp_path)
    out, stream = _output(tty=False)

    code = main(
        ["-p", "1899", "--detail"], forge=forge, output=out, clock=lambda: 100.0
    )

    assert code == 0
    text = stream.getvalue()
    assert "blocked-human-review 詳細トリアージ" in text
    assert (
        "#2076 external held done [status:done 併存, external-execution-held 1]" in text
    )
    assert "gh issue edit 2076 --remove-label status:blocked-human-review" in text
    assert "#2077 review gate blocked [child-review-gate 1]" in text
    assert "gh issue view 2077 --comments" in text


def test_parent_status_json_outputs_triage_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from unittest.mock import MagicMock

    from orchestune.issue_parsing import ChildDiscoveryResult
    from orchestune.models import IssueRecord

    issues = ChildDiscoveryResult(
        issues=[
            IssueRecord(
                number=55,
                title="held task",
                body="",
                labels=("status:blocked-human-review",),
                state="OPEN",
                created_at="",
            ),
        ],
        metadata_search_supported=True,
    )
    forge = MagicMock()
    forge.list_all_issue_comments.return_value = [
        {"body": "<!-- orchestune:notice:external-execution-held -->"}
    ]
    monkeypatch.setattr(
        "orchestune.parent_status.find_children_by_parent", lambda _f, _p: issues
    )
    monkeypatch.setattr(
        "orchestune.parent_status.find_open_attempts", lambda _f, _p: []
    )
    monkeypatch.chdir(tmp_path)
    out, stream = _output(tty=False)

    code = main(["-p", "1899", "--json"], forge=forge, output=out, clock=lambda: 100.0)

    assert code == 0
    payload = json.loads(stream.getvalue())
    assert payload["totals"]["external-execution-held"] == 1
    assert payload["issues"][0]["issue_number"] == 55
    assert (
        payload["issues"][0]["recommended_command"] == "orchestune recover --issue 55"
    )


def test_cross_repo_status_detail_and_json(tmp_path: Path) -> None:
    import json
    from unittest.mock import MagicMock

    from orchestune.models import IssueRecord

    forge = MagicMock()
    forge.list_issues_by_label.return_value = [
        IssueRecord(
            number=12,
            title="token limit hit",
            body="",
            labels=("status:blocked-human-review",),
            state="OPEN",
            created_at="",
        )
    ]
    forge.list_all_issue_comments.return_value = [
        {"body": "<!-- orchestune:completion-token-limit c1 -->"}
    ]
    run_state = tmp_path / "run_state.json"
    out_detail, stream_detail = _output(tty=False)
    code_detail = main(
        ["--run-state-path", str(run_state), "-d"],
        forge=forge,
        output=out_detail,
        clock=lambda: 100.0,
    )
    assert code_detail == 0
    assert "#12 token limit hit [token-limit 1]" in stream_detail.getvalue()
    assert "orchestune recover --issue 12" in stream_detail.getvalue()

    out_json, stream_json = _output(tty=False)
    code_json = main(
        ["--run-state-path", str(run_state), "--json"],
        forge=forge,
        output=out_json,
        clock=lambda: 100.0,
    )
    assert code_json == 0
    payload = json.loads(stream_json.getvalue())
    assert payload["totals"]["token-limit"] == 1
    assert payload["issues"][0]["issue_number"] == 12


def test_status_detail_rejects_watch_and_reports_forge_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from unittest.mock import MagicMock

    from orchestune.issue_parsing import ChildDiscoveryResult
    from orchestune.models import IssueRecord

    with pytest.raises(SystemExit) as exc:
        main(["--detail", "--watch"])
    assert exc.value.code == 2

    forge = MagicMock()
    forge.list_issues_by_label.side_effect = RuntimeError("gh down")
    out, _ = _output(tty=False)
    code = main(["--json"], forge=forge, output=out)
    assert code == 1
    assert "failed to list blocked issues" in capsys.readouterr().err

    issues = ChildDiscoveryResult(
        issues=[
            IssueRecord(
                number=99,
                title="blocked",
                body="",
                labels=("status:blocked-human-review",),
                state="OPEN",
                created_at="",
            )
        ],
        metadata_search_supported=True,
    )
    parent_forge = MagicMock()
    parent_forge.list_all_issue_comments.side_effect = RuntimeError("comments down")
    monkeypatch.setattr(
        "orchestune.parent_status.find_children_by_parent", lambda _f, _p: issues
    )
    monkeypatch.setattr(
        "orchestune.parent_status.find_open_attempts", lambda _f, _p: []
    )
    monkeypatch.chdir(tmp_path)
    out_parent, _ = _output(tty=False)
    parent_code = main(
        ["-p", "1899", "--detail"],
        forge=parent_forge,
        output=out_parent,
        clock=lambda: 100.0,
    )
    assert parent_code == 1
    assert "failed to read comments for issue 99" in capsys.readouterr().err
