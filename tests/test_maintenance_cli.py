"""Tests for ``orchestune maintenance`` CLI and runtime artifact pruning (#1997)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from orchestune.infra.process_utils import FileLock
from orchestune.ledger.active_records import (
    ActiveWorktreeCore,
    ClaimInfo,
    LaunchInfo,
)
from orchestune.ledger.completion_records import (
    CompletionReservation,
    InvalidLedgerRecord,
)
from orchestune.ledger.run_state import (
    ActiveWorktree,
    CompletedWorktree,
    RunState,
    save_run_state,
)
from orchestune.maintenance.prune import (
    MaintenanceLockError,
    prune_runtime_artifacts,
)

pytestmark = pytest.mark.integration


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    return repo


def _set_mtime(path: Path, epoch: float) -> None:
    os.utime(path, (epoch, epoch))


def _write_events(path: Path, *, now: datetime) -> None:
    old_ts = (now - timedelta(days=30)).isoformat().replace("+00:00", "Z")
    new_ts = (now - timedelta(days=1)).isoformat().replace("+00:00", "Z")
    lines = [
        json.dumps(
            {
                "timestamp": old_ts,
                "event_type": "cycle",
                "promotion_events": [{"intent_id": "intent-old-1"}],
            }
        ),
        json.dumps(
            {
                "timestamp": new_ts,
                "event_type": "cycle",
                "promotion_events": [{"intent_id": "intent-new-1"}],
            }
        ),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_run_state_with_old_history(path: Path, *, now_epoch: float) -> None:
    old_epoch = now_epoch - 20 * 86400
    state = RunState(
        completed_worktrees=[
            CompletedWorktree(
                issue_number=1,
                subtask_id="sub-1",
                branch="claude/issue-1",
                started_at=old_epoch - 60,
                completed_at=old_epoch,
            )
        ]
    )
    with FileLock(path.with_suffix(".lock"), timeout=0.0):
        save_run_state(state, path)


def test_maintenance_compact_preview_apply_and_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from orchestune.maintenance.cli import main

    repo = _init_repo(tmp_path)
    monkeypatch.chdir(repo)
    now = datetime.now(UTC)
    now_epoch = now.timestamp()

    events_path = repo / "events.jsonl"
    run_state_path = repo / "run_state.json"
    _write_events(events_path, now=now)
    _write_run_state_with_old_history(run_state_path, now_epoch=now_epoch)
    events_before = events_path.read_text(encoding="utf-8")
    state_before = run_state_path.read_text(encoding="utf-8")

    # Preview (default) leaves files untouched and exits 0.
    rc = main(
        [
            "compact",
            "--target",
            "all",
            "--keep-days",
            "14",
            "--keep-lines",
            "1",
            "--json",
        ]
    )
    assert rc == 0
    preview_payload = json.loads(capsys.readouterr().out)
    assert preview_payload["applied"] is False
    assert preview_payload["events"]["compacted_lines"] == 1
    assert preview_payload["run_state"]["removed_counts"]["completed_worktrees"] == 1
    assert events_path.read_text(encoding="utf-8") == events_before
    assert run_state_path.read_text(encoding="utf-8") == state_before
    assert not (repo / ".orchestune" / "archives").exists()

    # Apply archives and compacts both targets.
    rc = main(
        [
            "compact",
            "--target",
            "all",
            "--keep-days",
            "14",
            "--keep-lines",
            "1",
            "--json",
            "--apply",
        ]
    )
    assert rc == 0
    apply_payload = json.loads(capsys.readouterr().out)
    assert apply_payload["applied"] is True
    assert apply_payload["events"]["applied"] is True
    assert apply_payload["run_state"]["applied"] is True
    assert Path(apply_payload["events"]["archive_path"]).exists()
    assert Path(apply_payload["run_state"]["archive_path"]).exists()

    # Single-target flags (--target events / --target run-state)
    rc_events = main(["compact", "--target", "events", "--json"])
    assert rc_events == 0
    events_only = json.loads(capsys.readouterr().out)
    assert "events" in events_only
    assert "run_state" not in events_only

    rc_state = main(["compact", "--target", "run-state", "--json"])
    assert rc_state == 0
    state_only = json.loads(capsys.readouterr().out)
    assert "run_state" in state_only
    assert "events" not in state_only


def test_maintenance_prune_preview_apply_and_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from orchestune.maintenance.cli import main

    repo = _init_repo(tmp_path)
    monkeypatch.chdir(repo)
    now_epoch = datetime.now(UTC).timestamp()
    old_epoch = now_epoch - 30 * 86400
    recent_epoch = now_epoch - 60

    report_parent = repo / ".orchestune" / "reports" / "dispatch" / "parent-100"
    old_report_dir = report_parent / "20260101T000000Z-old"
    old_report_dir.mkdir(parents=True)
    old_report_file = old_report_dir / "result.json"
    old_report_file.write_text('{"ok": true}\n', encoding="utf-8")
    _set_mtime(old_report_file, old_epoch)
    _set_mtime(old_report_dir, old_epoch)

    new_report_dir = report_parent / "20261130T000000Z-new"
    new_report_dir.mkdir(parents=True)
    new_report_file = new_report_dir / "result.json"
    new_report_file.write_text('{"ok": true}\n', encoding="utf-8")
    _set_mtime(new_report_file, recent_epoch)
    _set_mtime(new_report_dir, recent_epoch)

    old_tmp = repo / ".orchestune" / "tmp" / "planning-old"
    old_tmp.mkdir(parents=True)
    (old_tmp / "plan.md").write_text("old\n", encoding="utf-8")
    _set_mtime(old_tmp, old_epoch)

    old_log = repo / "logs" / "old.log"
    old_log.parent.mkdir(parents=True)
    old_log.write_text("old log\n", encoding="utf-8")
    _set_mtime(old_log, old_epoch)

    # Preview: nothing deleted
    rc = main(
        [
            "prune",
            "--target",
            "all",
            "--keep-days",
            "14",
            "--keep-latest",
            "1",
            "--json",
        ]
    )
    assert rc == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["applied"] is False
    candidate_paths = {Path(item["path"]) for item in preview["candidates"]}
    assert old_report_dir in candidate_paths
    assert old_tmp in candidate_paths
    assert old_log in candidate_paths
    assert new_report_dir not in candidate_paths
    assert old_report_dir.exists()
    assert old_tmp.exists()
    assert old_log.exists()

    # Apply: old candidates deleted, new report preserved
    rc = main(
        [
            "prune",
            "--target",
            "all",
            "--keep-days",
            "14",
            "--keep-latest",
            "1",
            "--json",
            "--apply",
        ]
    )
    assert rc == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["applied"] is True
    assert applied["freed_bytes"] > 0
    assert not old_report_dir.exists()
    assert not old_tmp.exists()
    assert not old_log.exists()
    assert new_report_dir.exists()

    # Target filtering
    for target in ("reports", "tmp", "logs"):
        rc_t = main(["prune", "--target", target, "--json"])
        assert rc_t == 0
        payload_t = json.loads(capsys.readouterr().out)
        assert payload_t["target"] == target


def test_prune_protects_active_incomplete_locks_latest_symlinks_and_outside_paths(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_secret = outside / "secret.txt"
    outside_secret.write_text("do not delete\n", encoding="utf-8")

    now_epoch = 1_800_000_000.0
    old_epoch = now_epoch - 60 * 86400

    report_dir = repo / ".orchestune" / "reports" / "dispatch"
    log_dir = repo / "logs"
    tmp_dir = repo / ".orchestune" / "tmp"
    run_state_path = repo / "run_state.json"
    log_dir.mkdir(parents=True)
    tmp_dir.mkdir(parents=True)

    active_log = log_dir / "active-launch.log"
    active_log.write_text("running\n", encoding="utf-8")
    _set_mtime(active_log, old_epoch)

    incomplete_tmp = tmp_dir / "task-200-20260101T000000Z-abcd"
    incomplete_tmp.mkdir()
    (incomplete_tmp / "plan.md").write_text("incomplete\n", encoding="utf-8")
    _set_mtime(incomplete_tmp, old_epoch)

    lock_dir = tmp_dir / "locked-dir"
    lock_dir.mkdir()
    (lock_dir / "state.lock").write_text("lock\n", encoding="utf-8")
    _set_mtime(lock_dir, old_epoch)

    parent1_newest = report_dir / "parent-1" / "run-newest"
    parent1_newest.mkdir(parents=True)
    (parent1_newest / "result.json").write_text("{}", encoding="utf-8")
    _set_mtime(parent1_newest, now_epoch - 60)

    released_report_dir = report_dir / "parent-1" / "run-released"
    released_report_dir.mkdir(parents=True)
    (released_report_dir / "result.json").write_text("{}", encoding="utf-8")
    (released_report_dir / "result.json.report.lock").write_text("", encoding="utf-8")
    _set_mtime(released_report_dir, old_epoch - 10)

    report_lock_file = (
        report_dir / "parent-1" / "run-locked" / "result.json.report.lock"
    )
    report_lock_file.parent.mkdir(parents=True)
    report_lock_file.write_text("", encoding="utf-8")
    _set_mtime(report_lock_file.parent, old_epoch)

    # Latest report per parent is protected even when older than keep_days
    latest_old_report = report_dir / "parent-2" / "run-latest"
    latest_old_report.mkdir(parents=True)
    (latest_old_report / "result.json").write_text("{}", encoding="utf-8")
    _set_mtime(latest_old_report, old_epoch)

    symlink_in_tmp = tmp_dir / "outside-link"
    symlink_in_tmp.symlink_to(outside)

    state = RunState(
        active_worktrees={
            "claim-active-1": ActiveWorktree(
                core=ActiveWorktreeCore(
                    issue_number=101,
                    branch="claude/issue-101",
                    worktree_path=str(repo / "worktrees" / "issue-101"),
                    declared_footprint=("orchestune/maintenance/prune.py",),
                ),
                claim=ClaimInfo(
                    owner_kind="interactive",
                    claim_id="claim-active-1",
                ),
                launch=LaunchInfo(
                    launch_log_path=str(active_log),
                ),
            )
        },
        completion_journal={
            "comp-200": InvalidLedgerRecord(
                "completion_journal",
                "corrupt",
                {"schema_version": 1, "issue_number": 200, "completion_id": "comp-200"},
            )
        },
        completion_reservations={
            "comp-201": CompletionReservation(
                repository_id="Saltmu/orchestune",
                issue_number=201,
                generation_id="gen-201",
                completion_id="comp-201",
                owner_token_digest="a" * 64,
                request_fingerprint="b" * 64,
                result="done",
                target_label="status:done",
                outcome_payload={"issue_number": 201, "result": "done"},
            )
        },
    )
    with FileLock(run_state_path.with_suffix(".lock"), timeout=0.0):
        save_run_state(state, run_state_path)

    incomplete_res_log = log_dir / "issue-201-comp-201.log"
    incomplete_res_log.write_text("pending handoff\n", encoding="utf-8")
    _set_mtime(incomplete_res_log, old_epoch)

    with FileLock(report_lock_file, timeout=0.0):
        result = prune_runtime_artifacts(
            repo_root=repo,
            run_state_path=run_state_path,
            report_dir=report_dir,
            log_dir=log_dir,
            tmp_dir=tmp_dir,
            target="all",
            keep_days=14,
            keep_latest=1,
            apply=True,
            now=now_epoch,
        )

    assert result.applied is True
    assert [c.path for c in result.candidates] == [released_report_dir]
    assert not released_report_dir.exists()
    assert parent1_newest.exists()
    assert result.skipped_protected >= 5
    assert active_log.exists()
    assert incomplete_tmp.exists()
    assert incomplete_res_log.exists()
    assert lock_dir.exists()
    assert report_lock_file.parent.exists()
    assert latest_old_report.exists()
    assert symlink_in_tmp.is_symlink()
    assert outside_secret.exists()


def test_maintenance_cli_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from orchestune.maintenance.cli import main

    repo = _init_repo(tmp_path)
    monkeypatch.chdir(repo)

    # Exit 2 on invalid arguments
    assert main(["prune", "--keep-days", "-1"]) == 2
    assert main(["prune", "--keep-latest", "0"]) == 2
    assert main(["compact", "--keep-days", "-1"]) == 2

    # Exit 2 on .dispatch-loop.lock contention
    run_state_path = repo / "run_state.json"
    dispatch_lock = run_state_path.with_suffix(".dispatch-loop.lock")
    with FileLock(dispatch_lock, timeout=0.0):
        assert main(["prune"]) == 2
        with pytest.raises(MaintenanceLockError):
            prune_runtime_artifacts(
                repo_root=repo,
                run_state_path=run_state_path,
                report_dir=repo / ".orchestune" / "reports" / "dispatch",
                log_dir=repo / "logs",
            )

    # Exit 1 on corrupted events.jsonl
    (repo / "events.jsonl").write_text("{not-valid-json\n", encoding="utf-8")
    assert main(["compact", "--target", "events"]) == 1


def test_orchestune_cli_dispatches_maintenance_help(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from orchestune.cli import main

    monkeypatch.setattr(sys, "argv", ["orchestune", "maintenance", "--help"])
    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0
    out = capsys.readouterr().out
    assert "compact" in out
    assert "prune" in out
    assert "stats" in out


def test_maintenance_boundaries_and_plain_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from orchestune.maintenance.cli import main
    from orchestune.maintenance.prune import MaintenancePruneError

    repo = _init_repo(tmp_path)
    monkeypatch.chdir(repo)

    # Plain (non-JSON) output for compact and prune
    assert main(["compact"]) == 0
    assert "maintenance compact (preview, target=all)" in capsys.readouterr().out
    assert main(["prune"]) == 0
    assert "maintenance prune (preview, target=all)" in capsys.readouterr().out

    # ConfigError on invalid orchestune.toml value -> exit 2
    (repo / "orchestune.toml").write_text("log_dir = 123\n", encoding="utf-8")
    assert main(["prune"]) == 2
    (repo / "orchestune.toml").unlink()

    # Corrupted run_state.json -> MaintenancePruneError and CLI exit 1 without quarantine
    run_state_path = repo / "run_state.json"
    run_state_path.write_text("{corrupt", encoding="utf-8")
    assert main(["prune"]) == 1
    assert run_state_path.exists()
    assert run_state_path.read_text(encoding="utf-8") == "{corrupt"
    assert not list(repo.glob("run_state.json.corrupt.*"))
    with pytest.raises(MaintenancePruneError):
        prune_runtime_artifacts(
            repo_root=repo,
            run_state_path=run_state_path,
            report_dir=repo / ".orchestune" / "reports" / "dispatch",
            log_dir=repo / "logs",
        )
    run_state_path.unlink(missing_ok=True)

    # Direct argument validation in prune_runtime_artifacts
    with pytest.raises(ValueError):
        prune_runtime_artifacts(
            repo_root=repo,
            run_state_path=run_state_path,
            report_dir=repo / "reports",
            log_dir=repo / "logs",
            keep_days=-1,
        )
    with pytest.raises(ValueError):
        prune_runtime_artifacts(
            repo_root=repo,
            run_state_path=run_state_path,
            report_dir=repo / "reports",
            log_dir=repo / "logs",
            keep_latest=0,
        )
    with pytest.raises(ValueError):
        prune_runtime_artifacts(
            repo_root=repo,
            run_state_path=run_state_path,
            report_dir=repo / "reports",
            log_dir=repo / "logs",
            target="invalid",  # type: ignore[arg-type]
        )


def test_maintenance_cli_resolves_shared_paths_against_primary_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from orchestune.maintenance.cli import main

    repo = _init_repo(tmp_path)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "README.md"], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True
    )

    linked = tmp_path / "linked-wt"
    subprocess.run(
        ["git", "worktree", "add", str(linked), "-b", "wt-branch"],
        cwd=repo,
        check=True,
        capture_output=True,
    )

    old_epoch = datetime.now(UTC).timestamp() - 30 * 86400
    (linked / "orchestune.toml").write_text(
        'log-dir = "custom-logs"\nrun-state-path = ".orchestune/runtime/run_state.json"\n',
        encoding="utf-8",
    )
    primary_log = repo / "custom-logs" / "old.log"
    primary_log.parent.mkdir(parents=True)
    primary_log.write_text("old\n", encoding="utf-8")
    _set_mtime(primary_log, old_epoch)

    monkeypatch.chdir(linked)
    rc = main(["prune", "--target", "logs", "--keep-days", "14", "--json", "--apply"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["applied"] is True
    assert [Path(c["path"]).resolve() for c in payload["candidates"]] == [
        primary_log.resolve()
    ]
    assert not primary_log.exists()


def test_maintenance_stats_cli_json_markdown_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from orchestune.maintenance.cli import main

    repo = _init_repo(tmp_path)
    monkeypatch.chdir(repo)
    now_epoch = datetime.now(UTC).timestamp()
    (repo / "events.jsonl").write_text(
        json.dumps(
            {
                "timestamp": now_epoch - 60,
                "parent_issue": 2268,
                "blocked_escalations": [
                    {
                        "issue_number": 10,
                        "action": "completed_no_commits",
                        "reason_code": "empty_commits",
                    }
                ],
                "timings": {
                    "collection_status": "complete",
                    "elapsed_seconds": 5.0,
                    "lock_hold_seconds": 1.0,
                    "phases": {"scheduling": {"seconds": 0.5, "count": 1}},
                    "gh": {"calls": 3, "seconds": 0.2},
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    assert main(["stats", "--days", "-1"]) == 2

    assert main(["stats", "--format", "json", "-p", "2268"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["window"]["parent_issue"] == 2268
    assert payload["blocked_human_review_top5"][0]["category"] == "empty_commits"
    assert payload["cycle_latency"]["elapsed_seconds"]["p50"] == 5.0

    assert main(["stats", "--format", "markdown"]) == 0
    md = capsys.readouterr().out
    assert "# Orchestune Maintenance Stats" in md
    assert "empty_commits" in md
