"""Unit tests for remote CI verification in semantic review (#2423)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.semantic_review import postcycle_support
from orchestune.dispatch.semantic_review.ci import verify_remote_semantic_ci
from orchestune.dispatch.semantic_review.postcycle_support import semantic_ci_verifier
from orchestune.models import CommitCheck
from orchestune.review.semantic_gate import SemanticCiConclusion, SemanticCiObservation

HEAD = "1" * 40
OTHER = "2" * 40
TEMP_BRANCH = "integration/temp-x"


def _config(
    tmp_path: Path,
    *,
    ci_evidence_source: str = "remote",
    required_ci_checks: tuple[str, ...] = ("ci (ubuntu-latest)", "ci (windows-latest)"),
    forge: Any = None,
) -> DispatcherConfig:
    return DispatcherConfig(
        parent_issue_number=2088,
        forge=forge or MagicMock(),
        events_log_path=tmp_path / "events.jsonl",
        run_state_path=tmp_path / "run_state.json",
        dispatch_target=cast(Any, SimpleNamespace(target_name="codex-cli")),
        apply=True,
        ci_evidence_source=ci_evidence_source,
        required_ci_checks=required_ci_checks,
    )


def _check(
    name: str, *, completed: bool = True, conclusion: str = "success"
) -> CommitCheck:
    return CommitCheck(
        name=name,
        kind="check_run",
        completed=completed,
        conclusion=conclusion,
        url="",
    )


@pytest.mark.parametrize(
    ("checks", "expected"),
    [
        pytest.param(
            [_check("ci (ubuntu-latest)"), _check("ci (windows-latest)")],
            SemanticCiConclusion.SUCCESS,
            id="passed",
        ),
        pytest.param(
            [
                _check("ci (ubuntu-latest)", conclusion="failure"),
                _check("ci (windows-latest)"),
            ],
            SemanticCiConclusion.FAILURE,
            id="failed",
        ),
        pytest.param(
            [
                _check("ci (ubuntu-latest)", completed=False, conclusion=""),
                _check("ci (windows-latest)"),
            ],
            SemanticCiConclusion.PENDING,
            id="pending",
        ),
        pytest.param(
            [_check("ci (ubuntu-latest)")],
            SemanticCiConclusion.PENDING,
            id="missing",
        ),
    ],
)
def test_verify_remote_semantic_ci_maps_check_status(
    tmp_path: Path,
    checks: list[CommitCheck],
    expected: SemanticCiConclusion,
) -> None:
    forge = MagicMock()
    forge.list_commit_checks.return_value = checks
    cfg = _config(tmp_path, forge=forge)

    observed = verify_remote_semantic_ci(
        TEMP_BRANCH,
        HEAD,
        config=cfg,
        repository_root=tmp_path,
        remote_head_fn=lambda _branch: HEAD,
    )
    assert observed == SemanticCiObservation(HEAD, expected)
    forge.list_commit_checks.assert_called_once_with(HEAD)


def test_verify_remote_semantic_ci_fails_closed_when_required_checks_empty(
    tmp_path: Path,
) -> None:
    forge = MagicMock()
    cfg = _config(tmp_path, required_ci_checks=(), forge=forge)

    observed = verify_remote_semantic_ci(
        TEMP_BRANCH,
        HEAD,
        config=cfg,
        repository_root=tmp_path,
        remote_head_fn=lambda _branch: HEAD,
    )
    assert observed == SemanticCiObservation(HEAD, SemanticCiConclusion.FAILURE)
    forge.list_commit_checks.assert_not_called()


def test_verify_remote_semantic_ci_discards_when_remote_head_differs(
    tmp_path: Path,
) -> None:
    forge = MagicMock()
    cfg = _config(tmp_path, forge=forge)

    observed = verify_remote_semantic_ci(
        TEMP_BRANCH,
        HEAD,
        config=cfg,
        repository_root=tmp_path,
        remote_head_fn=lambda _branch: OTHER,
    )
    assert observed is None
    forge.list_commit_checks.assert_not_called()


def test_semantic_ci_verifier_dispatches_by_ci_evidence_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    forge = MagicMock()
    forge.list_commit_checks.return_value = [
        _check("ci (ubuntu-latest)"),
        _check("ci (windows-latest)"),
    ]
    remote_cfg = _config(tmp_path, ci_evidence_source="remote", forge=forge)
    local_called: list[tuple[str, str]] = []

    def fake_local(*args: Any, **kwargs: Any) -> SemanticCiObservation:
        local_called.append((args[0], args[1]))
        return SemanticCiObservation(HEAD, SemanticCiConclusion.SUCCESS)

    monkeypatch.setattr(
        postcycle_support,
        "verify_semantic_ci",
        fake_local,
    )

    remote_verifier = semantic_ci_verifier(
        remote_cfg, tmp_path, remote_head_fn=lambda _b: HEAD
    )
    assert remote_verifier(TEMP_BRANCH, HEAD) == SemanticCiObservation(
        HEAD, SemanticCiConclusion.SUCCESS
    )
    assert local_called == []

    local_cfg = _config(tmp_path, ci_evidence_source="local", forge=forge)
    local_verifier = semantic_ci_verifier(
        local_cfg, tmp_path, remote_head_fn=lambda _b: HEAD
    )
    assert local_verifier(TEMP_BRANCH, HEAD) == SemanticCiObservation(
        HEAD, SemanticCiConclusion.SUCCESS
    )
    assert local_called == [(TEMP_BRANCH, HEAD)]


@pytest.mark.parametrize("conclusion", ["cancelled", "timed_out", "stale"])
@pytest.mark.parametrize(
    ("branch", "expected"),
    [
        (
            "integration/temp-parent-issue-2088-012345abcdef",
            SemanticCiConclusion.PENDING,
        ),
        (
            "integration/temp-parent-issue-2542-012345abcdef",
            SemanticCiConclusion.FAILURE,
        ),
        ("parent/issue-2088", SemanticCiConclusion.FAILURE),
        ("main", SemanticCiConclusion.FAILURE),
        ("integration/temp-parent-issue-2088-invalid", SemanticCiConclusion.FAILURE),
    ],
)
def test_interrupted_jobs_only_wait_on_intermediate_attempts(
    tmp_path: Path, conclusion: str, branch: str, expected: SemanticCiConclusion
) -> None:
    forge = MagicMock()
    cfg = _config(tmp_path, forge=forge)
    checks = [
        _check("ci (ubuntu-latest)", conclusion=conclusion),
        _check("ci (windows-latest)"),
    ]
    forge.list_commit_checks.return_value = checks

    def verify() -> SemanticCiObservation | None:
        return verify_remote_semantic_ci(
            branch,
            HEAD,
            config=cfg,
            repository_root=tmp_path,
            remote_head_fn=lambda _branch: HEAD,
        )

    assert verify() == SemanticCiObservation(HEAD, expected)
    checks.append(_check("ci (ubuntu-latest)", conclusion="failure"))
    assert verify() == SemanticCiObservation(HEAD, SemanticCiConclusion.FAILURE)
    forge.list_commit_checks.return_value = [
        _check("ci (ubuntu-latest)"),
        _check("ci (windows-latest)"),
    ]
    assert verify() == SemanticCiObservation(HEAD, SemanticCiConclusion.SUCCESS)
