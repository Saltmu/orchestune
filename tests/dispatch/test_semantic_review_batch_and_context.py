"""Tests for SemanticReadContext reuse, _current_identity batching, and cleanup early return (#2229)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from orchestune.branch_naming import (
    CLOUD_ROUTINE_TASK_BRANCH_PREFIX,
    build_task_branch_name,
)
from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.dispatch.semantic_review import cleanup as cleanup_mod
from orchestune.dispatch.semantic_review import postcycle as postcycle_mod
from orchestune.dispatch.semantic_review import read_context as read_context_mod
from orchestune.dispatch.semantic_review.cleanup import run_attempt_cleanup
from orchestune.dispatch.semantic_review.effects import SemanticReviewOperations
from orchestune.dispatch.semantic_review.evidence import _Stop
from orchestune.dispatch.semantic_review.postcycle import (
    SemanticReviewCycleRunner,
    SemanticReviewPorts,
)
from orchestune.dispatch.semantic_review.read_context import SemanticReadContext
from orchestune.forge import (
    ForgeGraphQLUnavailableError,
    RelationshipUnavailableError,
)
from orchestune.integrator.attempt import OpenAttempt
from orchestune.integrator.attempt_cleanup import RemoteRefPorts
from orchestune.read_dependencies.contracts import (
    ReadCoverage,
    StaleReadGate,
    StaleReadReportV1,
    StaleUnknown,
    UnknownReason,
    aggregate_stale_verdict,
    seal_report,
)
from orchestune.review.semantic_gate import (
    SemanticReviewPhase,
    SemanticReviewStateV1,
)
from orchestune.review.semantic_records import ChildSourceRef


def _make_read_report_for_test(
    head: str,
    *,
    base_sha: str = "base" * 10,
    repository: str = "owner/repo",
    parent_issue_number: int = 1230,
    coverage: ReadCoverage = ReadCoverage.COMPLETE,
    unknowns=(),
):
    return seal_report(
        StaleReadReportV1(
            repository=repository,
            parent_issue_number=parent_issue_number,
            parent_sha=base_sha,
            candidate_head_sha=head,
            readers=(),
            candidates=(),
            verdict=aggregate_stale_verdict(
                candidate_count=0,
                unknown_count=len(unknowns),
                coverage=coverage,
            ),
            coverage=coverage,
            unknowns=unknowns,
        )
    )


def _make_semantic_state(
    *,
    phase: str = "review_pending",
    head_sha: str = "head" * 10,
    base_sha: str = "base" * 10,
    digest: str = "sha256:dummy",
    child_sources=(),
):
    return SemanticReviewStateV1(
        attempt_id="attempt-1230-1",
        parent_issue_number=1230,
        pr_number=1813,
        phase=SemanticReviewPhase(phase),
        round=1,
        head_sha=head_sha,
        base_sha=base_sha,
        child_sources=child_sources,
        read_report_digest=digest,
    )


def test_semantic_read_context_trust_restored_reuses_and_validates(monkeypatch):
    head = "a" * 40
    base = "b" * 40
    saved_report = _make_read_report_for_test(head, base_sha=base)
    recomputed_report = _make_read_report_for_test(
        head,
        base_sha=base,
        unknowns=(
            StaleUnknown(
                reason=UnknownReason.COVERAGE_PARTIAL,
                path="a.py",
                reader_issue_number=10,
                detail="changed",
            ),
        ),
    )
    state = _make_semantic_state(
        head_sha=head, base_sha=base, digest=saved_report.digest
    )

    forge = MagicMock()
    forge.get_repository_slug.return_value = "owner/repo"
    forge.get_authenticated_user.return_value = "bot"

    monkeypatch.setattr(
        read_context_mod,
        "restore_read_report",
        lambda *a, **kw: SimpleNamespace(report=saved_report, reason=""),
    )
    monkeypatch.setattr(
        read_context_mod,
        "detect_stale_reads",
        lambda _inputs: recomputed_report,
    )

    calls = 0

    def builder(_state, _head):
        nonlocal calls
        calls += 1
        return SimpleNamespace(inputs=SimpleNamespace(), unknowns=())

    reader = SemanticReadContext(forge, StaleReadGate.REQUIRED, builder=builder)

    # 1. trust_restored=True skips builder and returns restored report
    ctx = reader.restore(state, head, trust_restored=True)
    assert calls == 0
    assert not ctx.error
    assert ctx.report == saved_report
    assert ctx.digest == saved_report.digest

    # 2. trust_restored=False (default) still calls builder and detects drift
    ctx_default = reader.restore(state, head)
    assert calls == 1
    assert ctx_default.report == recomputed_report
    assert ctx_default.error == "read report coverage is unknown"

    # 3. head != state.head_sha ignores trust_restored=True and recomputes
    other_head = "c" * 40
    monkeypatch.setattr(
        read_context_mod,
        "detect_stale_reads",
        lambda _inputs: _make_read_report_for_test(other_head, base_sha=base),
    )
    ctx_head_changed = reader.restore(state, other_head, trust_restored=True)
    assert calls == 2
    assert not ctx_head_changed.error
    assert ctx_head_changed.report is not None
    assert ctx_head_changed.report.candidate_head_sha == other_head

    # 4. Invalid restored report fails closed even when trust_restored=True
    for bad_report in (
        _make_read_report_for_test(head, base_sha=base, repository="other/repo"),
        _make_read_report_for_test(head, base_sha="d" * 40),
        _make_read_report_for_test(head, base_sha=base, coverage=ReadCoverage.PARTIAL),
        _make_read_report_for_test(
            head,
            base_sha=base,
            unknowns=(
                StaleUnknown(
                    reason=UnknownReason.COVERAGE_PARTIAL,
                    path="a.py",
                    reader_issue_number=10,
                    detail="gap",
                ),
            ),
        ),
    ):
        monkeypatch.setattr(
            read_context_mod,
            "restore_read_report",
            lambda *a, r=bad_report, **kw: SimpleNamespace(report=r, reason=""),
        )
        bad_ctx = reader.restore(state, head, trust_restored=True)
        assert bad_ctx.error
        assert calls == 2


def test_observe_reuses_restored_read_report_only_when_unchanged(
    tmp_path: Path, monkeypatch
):
    head = "a" * 40
    base = "b" * 40
    child_sha = "c" * 40
    child = ChildSourceRef(10, "task-10", child_sha)
    saved_report = _make_read_report_for_test(head, base_sha=base)

    forge = MagicMock()
    forge.get_repository_slug.return_value = "owner/repo"
    forge.get_authenticated_user.return_value = "bot"
    forge.list_sub_issues.return_value = [
        SimpleNamespace(number=10, labels=["status:done"])
    ]
    forge.list_all_pr_comments.return_value = []
    forge.list_pr_reviews.return_value = []
    forge.list_pr_review_comments.return_value = []

    monkeypatch.setattr(
        read_context_mod,
        "restore_read_report",
        lambda *a, **kw: SimpleNamespace(report=saved_report, reason=""),
    )
    monkeypatch.setattr(
        read_context_mod,
        "detect_stale_reads",
        lambda _inputs: saved_report,
    )

    builder_calls = 0

    def builder(_state, _head):
        nonlocal builder_calls
        builder_calls += 1
        return SimpleNamespace(inputs=SimpleNamespace(), unknowns=())

    config = DispatcherConfig(
        parent_issue_number=1230,
        forge=forge,
        stale_read_gate="required",
        events_log_path=tmp_path / "events.jsonl",
    )
    current_base = base

    def remote_head(branch: str) -> str | None:
        if branch == "parent/issue-1230":
            return current_base
        return child_sha

    runner = SemanticReviewCycleRunner(
        config,
        ports=SemanticReviewPorts(
            forge=forge,
            verify_ci_fn=lambda *_: None,
            operations=SemanticReviewOperations(read_context_builder=builder),
            remote_head_fn=remote_head,
        ),
        repository_root=tmp_path,
        now=datetime(2026, 1, 1, tzinfo=UTC),
        worker_id="w1",
    )

    def make_attempt(phase: str, pr_head: str = head):
        st = _make_semantic_state(
            phase=phase,
            head_sha=head,
            base_sha=base,
            digest=saved_report.digest,
            child_sources=(child,),
        )
        pr = OpenAttempt(
            pr_number=1813,
            temp_branch="integrator/parent-1230/attempt-1",
            base_branch="parent/issue-1230",
            head_sha=pr_head,
            state=st,
        )
        return SimpleNamespace(
            pr=pr,
            state=st,
            comments=(),
            override=None,
            review=SimpleNamespace(requests=(), acknowledged=(), complete=False),
            read_context=None,
        )

    # REVIEW_PENDING & FIX_IN_PROGRESS unchanged -> builder not called
    runner._observe(make_attempt("review_pending"))
    runner._observe(make_attempt("fix_in_progress"))
    assert builder_calls == 0

    # NOT_STARTED & CI_VERIFICATION -> builder IS called
    runner._observe(make_attempt("not_started"))
    runner._observe(make_attempt("ci_verification"))
    assert builder_calls == 2

    # Head changed -> builder IS called
    runner._observe(make_attempt("review_pending", pr_head="d" * 40))
    assert builder_calls == 3

    # Base SHA changed -> builder IS called
    current_base = "e" * 40
    runner._observe(make_attempt("review_pending"))
    assert builder_calls == 4


def test_current_identity_batch_ls_remote_and_sub_issues(tmp_path: Path, monkeypatch):
    base_sha = "1" * 40
    sha1 = "2" * 40
    sha2 = "3" * 40
    sha3 = "4" * 40
    b1 = build_task_branch_name(10, "t-10")
    b2 = build_task_branch_name(20, "t-20")
    b3_legacy = build_task_branch_name(
        30, "t-30", prefix=CLOUD_ROUTINE_TASK_BRANCH_PREFIX
    )

    state = _make_semantic_state(
        base_sha=base_sha,
        child_sources=(
            ChildSourceRef(10, "t-10", sha1),
            ChildSourceRef(20, "t-20", sha2),
            ChildSourceRef(30, "t-30", sha3),
        ),
    )

    git_calls: list[list[str]] = []

    def fake_run_git(args, **_kwargs):
        git_calls.append(list(args))
        stdout = "\n".join(
            [
                f"{base_sha}\trefs/heads/parent/issue-1230",
                f"{sha1}\trefs/heads/{b1}",
                f"{sha2}\trefs/heads/{b2}",
                f"{sha3}\trefs/heads/{b3_legacy}",
            ]
        )
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(postcycle_mod, "run_git", fake_run_git)

    forge = MagicMock()
    forge.list_sub_issues.return_value = [
        SimpleNamespace(number=10, labels=["status:done"]),
        SimpleNamespace(number=20, labels=["status:done"]),
        SimpleNamespace(number=30, labels=["status:done"]),
    ]

    runner = SemanticReviewCycleRunner(
        DispatcherConfig(
            parent_issue_number=1230,
            forge=forge,
            events_log_path=tmp_path / "events.jsonl",
        ),
        ports=SemanticReviewPorts(forge=forge, verify_ci_fn=lambda *_: None),
        repository_root=tmp_path,
        now=datetime(2026, 1, 1, tzinfo=UTC),
        worker_id="w1",
    )
    ident = runner._current_identity(state)
    assert len(git_calls) == 1
    assert git_calls[0][:2] == ["ls-remote", "origin"]
    assert forge.get_issue_labels.call_count == 0
    assert ident.base_sha == base_sha
    assert [c.source_sha for c in ident.child_sources] == [sha1, sha2, sha3]

    # Fallback when list_sub_issues raises RelationshipUnavailableError or ForgeGraphQLUnavailableError
    for exc in (
        RelationshipUnavailableError("unavailable"),
        ForgeGraphQLUnavailableError("graphql unavailable"),
    ):
        forge2 = MagicMock()
        forge2.list_sub_issues.side_effect = exc
        forge2.get_issue_labels.return_value = ["status:done"]
        runner2 = SemanticReviewCycleRunner(
            DispatcherConfig(
                parent_issue_number=1230,
                forge=forge2,
                events_log_path=tmp_path / "events.jsonl",
            ),
            ports=SemanticReviewPorts(forge=forge2, verify_ci_fn=lambda *_: None),
            repository_root=tmp_path,
            now=datetime(2026, 1, 1, tzinfo=UTC),
            worker_id="w1",
        )
        runner2._current_identity(state)
        assert forge2.get_issue_labels.call_count == 3

    # Non-zero git ls-remote fails closed with _Stop("inputs_unknown")
    monkeypatch.setattr(
        postcycle_mod,
        "run_git",
        lambda *_a, **_kw: SimpleNamespace(returncode=128, stdout="", stderr="fatal"),
    )
    try:
        runner._current_identity(state)
        raise AssertionError("expected _Stop")
    except _Stop as stop:
        assert stop.status == "inputs_unknown"

    # Custom remote_head_fn preserves per-branch calls
    seen_branches: list[str] = []

    def custom_remote_head(branch: str) -> str | None:
        seen_branches.append(branch)
        return {
            "parent/issue-1230": base_sha,
            b1: sha1,
            b2: sha2,
            b3_legacy: sha3,
        }.get(branch)

    runner_custom = SemanticReviewCycleRunner(
        DispatcherConfig(
            parent_issue_number=1230,
            forge=forge,
            events_log_path=tmp_path / "events.jsonl",
        ),
        ports=SemanticReviewPorts(
            forge=forge,
            verify_ci_fn=lambda *_: None,
            remote_head_fn=custom_remote_head,
        ),
        repository_root=tmp_path,
        now=datetime(2026, 1, 1, tzinfo=UTC),
        worker_id="w1",
    )
    ident_custom = runner_custom._current_identity(state)
    assert len(seen_branches) >= 4
    assert ident_custom.base_sha == base_sha


def test_run_attempt_cleanup_early_return_and_fail_closed(tmp_path: Path, monkeypatch):
    cleaner_calls = 0

    class FakeCleaner:
        def __init__(self, *args, **kwargs):
            pass

        def run(self):
            nonlocal cleaner_calls
            cleaner_calls += 1
            return []

    monkeypatch.setattr(cleanup_mod, "AttemptCleaner", FakeCleaner)

    forge = MagicMock()
    cfg = DispatcherConfig(
        parent_issue_number=1230,
        forge=forge,
        events_log_path=tmp_path / "events.jsonl",
    )

    # 1. open_attempts=[] and refs={} -> early return
    res = run_attempt_cleanup(
        cfg,
        forge=forge,
        repository_root=tmp_path,
        worker_id="w1",
        refs=RemoteRefPorts(list_refs=lambda _r, _p: {}),
        open_attempts=[],
    )
    assert res == []
    assert cleaner_calls == 0
    assert forge.list_notice_trusted_authors.call_count == 0

    # 2. Single healthy REVIEW_PENDING attempt runs AttemptCleaner (successor announcement safety)
    healthy = OpenAttempt(
        pr_number=1813,
        temp_branch="integrator/parent-1230/attempt-1",
        base_branch="parent/issue-1230",
        head_sha="a" * 40,
        state=_make_semantic_state(phase="review_pending"),
    )
    res2 = run_attempt_cleanup(
        cfg,
        forge=forge,
        repository_root=tmp_path,
        worker_id="w1",
        refs=RemoteRefPorts(list_refs=lambda _r, _p: {healthy.temp_branch: "a" * 40}),
        open_attempts=[healthy],
    )
    assert res2 == []
    assert cleaner_calls == 1

    # 3. Fail-closed cases: INVALIDATED, >1 attempts, orphaned ref, list_refs=None, open_attempts=None
    invalidated = OpenAttempt(
        pr_number=1814,
        temp_branch="integrator/parent-1230/attempt-2",
        base_branch="parent/issue-1230",
        head_sha="b" * 40,
        state=_make_semantic_state(phase="invalidated"),
    )
    for kwargs in (
        {
            "refs": RemoteRefPorts(
                list_refs=lambda _r, _p: {invalidated.temp_branch: "b" * 40}
            ),
            "open_attempts": [invalidated],
        },
        {
            "refs": RemoteRefPorts(list_refs=lambda _r, _p: {}),
            "open_attempts": [healthy, healthy],
        },
        {
            "refs": RemoteRefPorts(
                list_refs=lambda _r, _p: {"integrator/parent-1230/orphan": "c" * 40}
            ),
            "open_attempts": [],
        },
        {
            "refs": RemoteRefPorts(list_refs=lambda _r, _p: None),
            "open_attempts": [],
        },
        {
            "refs": RemoteRefPorts(list_refs=lambda _r, _p: {}),
            "open_attempts": None,
        },
    ):
        before = cleaner_calls
        run_attempt_cleanup(
            cfg,
            forge=forge,
            repository_root=tmp_path,
            worker_id="w1",
            **kwargs,
        )
        assert cleaner_calls == before + 1
