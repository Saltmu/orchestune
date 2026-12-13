"""Replay fair workflow turns through claim, complete, integration and final PR."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path
from subprocess import run as real_run
from typing import Any
from unittest.mock import MagicMock, patch

from orchestune.claim import service as claim_service
from orchestune.claim.contracts import ClaimRequest
from orchestune.claim.service import claim_task
from orchestune.complete import service as complete_service
from orchestune.complete.ci_evidence import CiEvidenceError
from orchestune.complete.service import complete_task
from orchestune.dependencies.assessment import assess_dependencies
from orchestune.dependencies.policy import dependencies_completed
from orchestune.dependencies.resolution import TaskDependencies
from orchestune.infra.git_cli import MergeProbeResult, MergeProbeStatus
from orchestune.integrator import parent_completion
from orchestune.worktree_ops.preparation import WorktreePreparation
from tests import test_child_review_gate_e2e as gate
from tests.claim_helpers import MockForge, _make_issue
from tests.quint_replay import _run_bounded, decode, quint_executable
from tests.test_parent_completion import _final_pr, _issue

CASES = ("single", "chain", "delay", "conflict", "stale", "absent", "failed", "restart")
TERMINALS = {"ready", "blocked", "ciRejected"}


def trace(root: Path, case: str) -> list[dict[str, Any]]:
    exe = str(quint_executable())
    path = root / f"{case}.itf.json"
    cmd = [
        exe,
        "run",
        "specs/quint/workflow_liveness.qnt",
        "--backend=typescript",
        "--seed=0x2445",
        "--max-steps=9",
        "--invariant=contract",
        "--init=" + ("init" if case == "sample" else case),
        "--max-samples=" + ("16" if case == "sample" else "1"),
        f"--out-itf={path}",
    ]
    proc = _run_bounded(cmd, 120)
    assert proc.returncode == 0, (cmd, proc.stdout, proc.stderr)
    states = [
        decode({k: v for k, v in s.items() if k != "#meta"})
        for s in json.loads(path.read_text(encoding="utf-8"))["states"]
    ]
    assert (
        len(states) == 10
        and states[0]["phase"] == "claim"
        and states[-1]["phase"] in TERMINALS
    ), (cmd, path)
    assert case == "sample" or states[0]["scenario"] == case
    validate(states)
    return states


def _claim(ws: dict[str, Path], number: int) -> Any:
    issue = _make_issue(number)
    body = issue.body.replace(
        "subtask_id: test-task", f"subtask_id: task-{number}\nparent_issue_number: 100"
    )
    forge = MockForge({number: replace(issue, body=body)})

    def prepare(branch, worktree_root, *args, **kwargs):
        path = Path(worktree_root) / branch.replace("/", "-")
        path.mkdir(parents=True)
        return WorktreePreparation(
            worktree_path=path,
            branch=branch,
            accepted=True,
            created=True,
            base_sha="c" * 40,
        )

    with (
        patch.object(
            claim_service,
            "run_git",
            return_value=MagicMock(returncode=0, stdout="c" * 40),
        ),
        patch.object(claim_service, "prepare_task_worktree", side_effect=prepare),
    ):
        result = claim_task(
            ClaimRequest(issue_number=number, state_path=ws["state_path"]),
            forge=forge,
            cwd=ws["repo_root"],
        )
    assert result.success, result.failure
    return result


def _publish(ws, claim, number, mp, head, ci, *, wrong_base=False):
    path = Path(claim.worktree_path)
    pr = gate.ChildPr(path, head)
    pr.judge_clean(round_number=1, source=pr.bot_reply(at="2026-10-03T00:01:00Z"))
    check = complete_service._check
    request, forge = gate._publish(path, mp, pr, local_head=head)
    mp.setattr(complete_service, "_check", check)
    assert claim.base_ref == "parent/issue-100"
    workspace = MagicMock(
        repository_root=path,
        run_state_path=ws["state_path"],
        repository_identity=str(ws["repo_root"] / ".git"),
    )
    mp.setattr(complete_service, "resolve_claim_workspace", lambda **kw: workspace)
    forge.pr = replace(
        forge.pr,
        head_ref=claim.branch,
        base_ref="main" if wrong_base else claim.base_ref,
    )
    request = replace(
        request,
        issue_number=number,
        state_path=ws["state_path"],
        claim_id=claim.claim_id,
        owner_token=claim.owner_token,
    )
    if ci != "ok":
        missing = MagicMock(side_effect=CiEvidenceError(ci))
        mp.setattr(complete_service, "validate_ci_evidence", missing)
        mp.setattr(complete_service, "run_local_ci_if_needed", missing)
    result = complete_task(request, forge=forge)
    if ci != "ok":
        assert not result.success and ci in str(result.failure), result
        assert not forge.comments
    else:
        assert result.success, result.failure
    return [c["body"] for c in forge.comments]


def _final(forge, mp, closed, conflict):
    forge.list_sub_issues.return_value = [_issue(i, "CLOSED") for i in closed]
    forge.get_merged_pr_timestamp.return_value = None
    forge.list_comments.side_effect = None
    forge.list_comments.return_value = []
    forge.list_open_prs.return_value = (
        [_final_pr()] if forge.create_pull_request.called else []
    )
    forge.create_pull_request.return_value = 321
    status = MergeProbeStatus.conflict if conflict else MergeProbeStatus.clean
    mp.setattr(
        parent_completion,
        "probe_merge_conflicts",
        lambda *a, **k: MergeProbeResult(status, ("a.py",) if conflict else (), ""),
    )
    res = parent_completion.process_parent_completion(100, True, forge)
    if conflict:
        assert res["status"] == "final_pr_conflict", res
        forge.create_pull_request.assert_not_called()
    else:
        assert res["status"] == "final_pr_ready", res
        forge.create_pull_request.assert_called_once()
        args = forge.create_pull_request.call_args.kwargs
        assert (args["head"], args["base"]) == ("parent/issue-100", "main")


def replay(states, ws, mp, env, forge, fault=""):
    validate(states)
    observed = "pending"
    case = states[0]["scenario"]
    closed = []
    for state in states:
        phase = state["phase"]
        number = 1110 + state["child"]
        head = gate.HEAD if number == 1110 else gate.LATER
        mp.setattr(gate, "CHILD", number)
        if phase == "claim":
            if state["child"]:
                assert closed == [1110]
                view = MagicMock()
                view.is_effectively_done.side_effect = closed.__contains__
                assert dependencies_completed(
                    assess_dependencies(TaskDependencies(resolved=(1110,)), view)
                )
            with patch.object(subprocess, "run", real_run):
                claim = _claim(ws, number)
        elif phase in ("ci", "wait"):
            ci = (
                "pending" if phase == "wait" else "failed" if case == "failed" else "ok"
            )
            posted = _publish(
                ws, claim, number, mp, head, ci, wrong_base=fault == "base"
            )
            if ci == "failed":
                observed = "ciRejected"
        elif phase == "handoff":
            assert posted
            (ws["repo_root"] / "comments.json").write_text(
                json.dumps(posted), encoding="utf-8"
            )
        elif phase == "reload":
            posted = json.loads(
                (ws["repo_root"] / "comments.json").read_text(encoding="utf-8")
            )
        elif phase == "merge":
            if fault == "spin":
                continue
            if case == "absent" or fault == "reject":
                posted = []
            actual = gate.LATER if case == "stale" and fault != "accept" else head
            env.run.reset_mock()
            res = gate.integrate(env, forge, posted, merge_sha=actual)
            assert gate.parent_updated(env) == (case not in ("absent", "stale")), (
                "gate",
                case,
                res,
            )
            if case in ("absent", "stale"):
                observed = "blocked"
                gate.assert_escalated(
                    env, res, "absent" if case == "absent" else "sha_mismatch"
                )
            else:
                assert res["closed_issues"] == [number]
                closed.extend(res["closed_issues"])
                assert (
                    forge.create_pull_request.call_args.kwargs["base"]
                    == "parent/issue-100"
                )
                forge.create_pull_request.reset_mock()
        elif phase in ("resolve", "final", "repeat"):
            assert closed == ([1110, 1111] if case == "chain" else [1110]), "progress"
            _final(forge, mp, closed, phase == "resolve")
            if phase != "resolve":
                observed = "ready"
        elif phase in TERMINALS:
            assert observed == phase, ("progress", case, observed, phase)
            assert len(closed) == len(set(closed))
            return
        else:
            raise AssertionError(state)
    raise AssertionError("truncated workflow")


def validate(states: list[dict[str, Any]]) -> None:
    assert len(states) == 10, "truncated workflow"
    case = states[0]["scenario"]
    assert case in CASES
    expected = {"stale": "blocked", "absent": "blocked", "failed": "ciRejected"}.get(
        case, "ready"
    )
    deadline = {"chain": 9, "restart": 7, "delay": 6, "conflict": 6}.get(case, 5)
    assert states[deadline]["phase"] == expected, "progress deadline"
    for i, state in enumerate(states):
        assert state["scenario"] == case and state["child"] in (0, 1)
        if i and states[i - 1]["phase"] in TERMINALS:
            assert state == states[i - 1]
        else:
            assert state["turns"] == i
