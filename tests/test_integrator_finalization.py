"""Receipt parsing, compatibility and deterministic selection for #685."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from orchestune.integrator import finalization as receipts
from orchestune.integrator.proofs import TaskIntegrationProof
from orchestune.integrator.steps import RetryChildIssueCloseStep
from orchestune.integrator.types import IntegrationContext, IntegratorConfig
from tests.conftest import make_task
from tests.forge_event_support import install_receipt_lookup_adapter

BASE = "parent/issue-100"


def proof(number=1, sha="a" * 40):
    return TaskIntegrationProof(
        number, f"task-{number}", f"claude/issue-{number}-task", sha
    )


def payload(**overrides: Any) -> dict[str, Any]:
    body = receipts.render_integration_receipt(proof(), BASE, integration_pr_number=100)
    result: dict[str, Any] = json.loads(body.split("```json\n")[1].split("\n```")[0])
    result.update(overrides)
    return result


def comment(data=None, *, id: Any = 1, at: Any = "2026-10-18T00:00:00Z", **overrides):
    data = payload() if data is None else data
    result = {
        "body": f"{receipts.RECEIPT_MARKER}\n```json\n{json.dumps(data, sort_keys=True)}\n```",
        "user": {"login": "bot"},
        "id": id,
        "created_at": at,
    }
    result.update(overrides)
    return result


def lookup(forge, comments):
    forge.list_all_issue_comments.side_effect = None
    forge.list_all_issue_comments.return_value = comments
    return receipts.lookup_integration_receipt(forge, 1, "task-1", f"origin/{BASE}")


@pytest.mark.parametrize(
    "key,value",
    [
        ("integration_pr_number", True),
        ("integration_pr_number", 0),
        ("integration_pr_number", -1),
        ("integration_pr_number", "100"),
        ("notice_base_branch", ""),
        ("notice_base_branch", None),
        ("notice_base_branch", "parent/issue-OTHER"),
        ("notice_base_branch", 100),
        ("source_sha", "invalid"),
        ("branch_name", ""),
        ("branch_name", []),
        ("source", "invalid"),
        ("source", []),
    ],
)
@pytest.mark.parametrize("invalid_first", [False, True])
def test_invalid_matching_receipt_holds_even_with_valid_history(
    fake_forge, key, value, invalid_first
):
    comments = [comment(), comment(payload(**{key: value}), id=2)]
    result = lookup(fake_forge, comments if invalid_first else comments[::-1])
    assert result.status.value == "UNAVAILABLE"
    assert result.reason == "receipt_invalid"
    assert result.receipt is None


@pytest.mark.parametrize(
    "mutation",
    [
        {"user": {"login": "other"}},
        {"user": None},
        {"body": "not a receipt"},
        {"body": receipts.RECEIPT_MARKER + "\n```json\nbroken\n```"},
        {"body": "quoted\n" + comment()["body"]},
    ],
)
def test_untrusted_or_noncanonical_comments_are_absent(fake_forge, mutation):
    assert lookup(fake_forge, [comment(**mutation)]).status.value == "ABSENT"


@pytest.mark.parametrize(
    "changed",
    [
        {"issue_number": 2},
        {"issue_number": True},
        {"subtask_id": "task-10"},
        {"base_branch": "parent/issue-1000"},
    ],
)
def test_other_target_is_absent(fake_forge, changed):
    assert lookup(fake_forge, [comment(payload(**changed))]).status.value == "ABSENT"


def test_crlf_and_missing_notice_base_are_compatible(fake_forge):
    data = payload()
    del data["notice_base_branch"]
    original = comment(data)
    original["body"] = original["body"].replace("\n", "\r\n")
    result = lookup(fake_forge, [original])
    assert result.status.value == "FOUND"
    assert result.receipt.integration_pr_number == 100
    assert result.receipt.notice_base_branch is None


@pytest.mark.parametrize("reverse", [False, True])
def test_same_instant_uses_numeric_id_and_one_complete_receipt(fake_forge, reverse):
    first = comment(id=9, at="2026-10-18T09:00:00+09:00")
    second = comment(
        payload(integration_pr_number=200, source_sha="b" * 40),
        id=10,
        at="2026-10-18T00:00:00Z",
    )
    result = lookup(fake_forge, [second, first] if reverse else [first, second])
    assert result.receipt.integration_pr_number == 200
    assert result.receipt.proof.source_sha == "b" * 40


def test_time_precedes_id(fake_forge):
    result = lookup(
        fake_forge,
        [
            comment(id=100),
            comment(
                payload(integration_pr_number=200), id=1, at="2026-10-18T00:00:01Z"
            ),
        ],
    )
    assert result.receipt.integration_pr_number == 200


@pytest.mark.parametrize(
    "key,value",
    [
        ("created_at", None),
        ("created_at", "2026-10-18T00:00:00"),
        ("created_at", "2026-02-30T00:00:00Z"),
        ("created_at", "20261018T000000Z"),
        ("id", None),
        ("id", True),
        ("id", "10"),
        ("id", 0),
    ],
)
def test_order_metadata_must_be_valid_for_distinct_payloads(fake_forge, key, value):
    bad = comment(payload(integration_pr_number=200), id=2)
    bad[key] = value
    result = lookup(fake_forge, [comment(), bad])
    assert result.status.value == "UNAVAILABLE"
    assert result.reason == "receipt_order_unavailable"


def test_equal_payloads_do_not_need_order_metadata(fake_forge):
    result = lookup(fake_forge, [comment(id=None, at=None), comment(id=None, at=None)])
    assert result.status.value == "FOUND"


@pytest.mark.parametrize(
    "different",
    [
        {"data": payload(integration_pr_number=200)},
        {"at": "2026-10-18T00:00:01Z"},
    ],
)
def test_same_id_cannot_describe_conflicting_comments(fake_forge, different):
    result = lookup(fake_forge, [comment(), comment(**different)])
    assert result.reason == "receipt_order_unavailable"


def test_same_id_and_equivalent_utc_time_can_be_repeated(fake_forge):
    result = lookup(fake_forge, [comment(), comment(at="2026-10-18T09:00:00+09:00")])
    assert result.status.value == "FOUND"


def test_new_format_precedes_newer_legacy_and_latest_null_is_explicit(fake_forge):
    legacy = payload()
    del legacy["integration_pr_number"]
    del legacy["notice_base_branch"]
    result = lookup(
        fake_forge,
        [
            comment(legacy, id=30, at="2026-10-19T00:00:00Z"),
            comment(
                payload(integration_pr_number=None), id=20, at="2026-10-18T01:00:00Z"
            ),
            comment(id=10),
        ],
    )
    assert result.receipt.has_integration_pr_key
    assert result.receipt.integration_pr_number is None


def test_legacy_receipts_select_latest_proof(fake_forge):
    first, second = payload(), payload(source_sha="b" * 40)
    for data in (first, second):
        del data["integration_pr_number"]
        del data["notice_base_branch"]
    result = lookup(fake_forge, [comment(second, id=2), comment(first)])
    assert not result.receipt.has_integration_pr_key
    assert result.receipt.proof.source_sha == "b" * 40


def test_legacy_proof_api_keeps_first_match_and_ignores_notice_fields(fake_forge):
    first = comment(payload(integration_pr_number="invalid"))
    second = comment(payload(source_sha="b" * 40))
    fake_forge.list_comments.return_value = [
        {"author": "bot", "body": c["body"]} for c in (first, second)
    ]
    assert receipts.find_integration_receipt(fake_forge, 1, "task-1", BASE) == proof()
    fake_forge.list_all_issue_comments.assert_not_called()


@pytest.mark.parametrize("api", ["get_authenticated_user", "list_all_issue_comments"])
def test_lookup_failure_is_logged_unavailable_and_wrapper_returns_none(
    fake_forge, api, capsys
):
    getattr(fake_forge, api).side_effect = RuntimeError("outage")
    result = receipts.lookup_integration_receipt(fake_forge, 1, "task-1", BASE)
    assert result.status.value == "UNAVAILABLE"
    assert result.reason == "receipt_lookup_failed"
    assert (
        receipts.find_latest_integration_receipt(fake_forge, 1, "task-1", BASE) is None
    )
    assert "Warning: could not read integration receipt" in capsys.readouterr().err


def test_latest_wrapper_returns_existing_type(fake_forge):
    fake_forge.list_all_issue_comments.side_effect = None
    fake_forge.list_all_issue_comments.return_value = [comment()]
    result = receipts.find_latest_integration_receipt(fake_forge, 1, "task-1", BASE)
    assert isinstance(result, receipts.IntegrationNoticeTarget)


def test_save_distinguishes_omitted_null_and_number_without_duplicates(fake_forge):
    comments = []
    fake_forge.list_comments.side_effect = lambda _: list(comments)
    fake_forge.add_comment.side_effect = lambda _, body: comments.append(
        {"author": "bot", "body": body}
    )
    assert receipts.ensure_integration_receipt(fake_forge, proof(), BASE)
    for value in (None, 123, 123):
        assert receipts.ensure_integration_receipt(
            fake_forge, proof(), BASE, integration_pr_number=value
        )
    assert len(comments) == 3
    assert '"integration_pr_number"' not in comments[0]["body"]
    assert '"integration_pr_number": null' in comments[1]["body"]


def test_legacy_proof_api_keeps_none_and_logs_read_failure(fake_forge, capsys):
    fake_forge.list_comments.side_effect = RuntimeError("outage")
    assert receipts.find_integration_receipt(fake_forge, 1, "task-1", BASE) is None
    assert "Warning: could not read integration receipt" in capsys.readouterr().err


def test_receipt_save_failures_are_logged_and_deferred(fake_forge, capsys):
    from orchestune.integrator.finalization import ensure_integration_receipt

    fake_forge.get_authenticated_user.side_effect = RuntimeError("read outage")
    assert not ensure_integration_receipt(fake_forge, proof(), BASE)
    assert "could not verify integration receipt" in capsys.readouterr().err

    fake_forge.get_authenticated_user.side_effect = None
    fake_forge.get_authenticated_user.return_value = "orchestune[bot]"
    fake_forge.list_comments.return_value = []
    fake_forge.add_comment.side_effect = RuntimeError("write outage")
    assert not ensure_integration_receipt(fake_forge, proof(), BASE)
    assert "could not persist integration receipt" in capsys.readouterr().err


def _setup_receipt_comments(fake_forge):
    comments_by_issue: dict[int, list[dict[str, Any]]] = {}

    def add_comment(issue_number, body):
        comments_by_issue.setdefault(int(issue_number), []).append(
            {"body": body, "author": fake_forge.get_authenticated_user()}
        )

    def list_comments(issue_number):
        return list(comments_by_issue.get(int(issue_number), []))

    fake_forge.add_comment.side_effect = add_comment
    fake_forge.list_comments.side_effect = list_comments
    install_receipt_lookup_adapter(fake_forge)


def test_ensure_integration_receipt_persists_pr_number_and_does_not_duplicate(
    fake_forge,
):
    from orchestune.integrator.finalization import (
        ensure_integration_receipt,
        find_latest_integration_receipt,
    )

    _setup_receipt_comments(fake_forge)

    proof = TaskIntegrationProof(
        issue_number=10,
        subtask_id="task-10",
        branch_name="claude/issue-10-task-10",
        source_sha="c" * 40,
    )

    # 初回保存
    assert ensure_integration_receipt(
        fake_forge, proof, "origin/parent/issue-1", integration_pr_number=123
    )
    # 同一PR番号での再保存は重複せず True
    assert ensure_integration_receipt(
        fake_forge, proof, "origin/parent/issue-1", integration_pr_number=123
    )

    comments = fake_forge.list_comments(10)
    assert len(comments) == 1

    target = find_latest_integration_receipt(
        fake_forge, 10, "task-10", "origin/parent/issue-1"
    )
    assert target is not None
    assert target.has_integration_pr_key is True
    assert target.integration_pr_number == 123
    assert target.notice_base_branch == "parent/issue-1"


def test_find_latest_integration_receipt_prefers_new_form_over_old_form(
    fake_forge,
):
    from orchestune.integrator.finalization import (
        ensure_integration_receipt,
        find_latest_integration_receipt,
        render_integration_receipt,
    )

    _setup_receipt_comments(fake_forge)

    proof = TaskIntegrationProof(
        issue_number=10,
        subtask_id="task-10",
        branch_name="claude/issue-10-task-10",
        source_sha="d" * 40,
    )
    # 旧形式 receipt を先に追加
    fake_forge.add_comment(
        10, render_integration_receipt(proof, "origin/parent/issue-1")
    )
    # 新形式 receipt（PR番号付き）を追加
    ensure_integration_receipt(
        fake_forge, proof, "origin/parent/issue-1", integration_pr_number=456
    )

    target = find_latest_integration_receipt(
        fake_forge, 10, "task-10", "origin/parent/issue-1"
    )
    assert target is not None
    assert target.has_integration_pr_key is True
    assert target.integration_pr_number == 456


def test_find_latest_integration_receipt_with_null_pr_number(fake_forge):
    from orchestune.integrator.finalization import (
        ensure_integration_receipt,
        find_latest_integration_receipt,
    )

    _setup_receipt_comments(fake_forge)

    proof = TaskIntegrationProof(
        issue_number=10,
        subtask_id="task-10",
        branch_name="claude/issue-10-task-10",
        source_sha="e" * 40,
    )
    # integration_pr_number が None（null）
    ensure_integration_receipt(
        fake_forge, proof, "origin/parent/issue-1", integration_pr_number=None
    )

    target = find_latest_integration_receipt(
        fake_forge, 10, "task-10", "origin/parent/issue-1"
    )
    assert target is not None
    assert target.has_integration_pr_key is True
    assert target.integration_pr_number is None


def test_retry_close_defers_and_does_not_close_when_notice_is_unknown(
    fake_forge, tmp_path: Path
):
    from orchestune.integrator.finalization import ensure_integration_receipt
    from orchestune.pr_link_notice import render_merged_notice

    _setup_receipt_comments(fake_forge)

    task = make_task(
        10,
        subtask_id="task-10",
        status_labels=("status:done", "integration:included"),
    )
    proof = TaskIntegrationProof(
        issue_number=10,
        subtask_id="task-10",
        branch_name="claude/issue-10-task-10",
        source_sha="f" * 40,
    )
    ensure_integration_receipt(
        fake_forge, proof, "origin/parent/issue-1", integration_pr_number=789
    )
    # 他者によるマーカーがあり、collaborators API が失敗することにより UNKNOWN
    fake_forge.create_issue_comment(
        10, render_merged_notice(789, "parent/issue-1"), author="untrusted_author"
    )
    fake_forge.list_notice_trusted_authors.side_effect = RuntimeError(
        "No collaborators API"
    )

    ctx = IntegrationContext(
        config=IntegratorConfig(
            parent_issue_number=1,
            base_branch="parent/issue-1",
            apply=True,
            forge=fake_forge,
        ),
        repository_root=tmp_path,
        original_root=tmp_path,
        base_branch="origin/parent/issue-1",
        temp_branch="integration/temp-parent-issue-1-test",
        active_done_tasks=[task],
    )

    report = RetryChildIssueCloseStep().execute(ctx)

    assert 10 not in report.get("retried_closed_issues", [])
    assert 10 in report.get("finalization_deferred", [])
    fake_forge.close_issue.assert_not_called()


def test_retry_close_closes_with_generic_comment_when_pr_number_is_null(
    fake_forge, tmp_path: Path
):
    from orchestune.integrator.finalization import ensure_integration_receipt

    _setup_receipt_comments(fake_forge)

    task = make_task(
        10,
        subtask_id="task-10",
        status_labels=("status:done", "integration:included"),
    )
    proof = TaskIntegrationProof(
        issue_number=10,
        subtask_id="task-10",
        branch_name="claude/issue-10-task-10",
        source_sha="1" * 40,
    )
    ensure_integration_receipt(
        fake_forge, proof, "origin/parent/issue-1", integration_pr_number=None
    )

    ctx = IntegrationContext(
        config=IntegratorConfig(
            parent_issue_number=1,
            base_branch="parent/issue-1",
            apply=True,
            forge=fake_forge,
        ),
        repository_root=tmp_path,
        original_root=tmp_path,
        base_branch="origin/parent/issue-1",
        temp_branch="integration/temp-parent-issue-1-test",
        active_done_tasks=[task],
    )

    report = RetryChildIssueCloseStep().execute(ctx)

    assert report.get("retried_closed_issues") == [10]
    fake_forge.close_issue.assert_called_once()
    assert "完了済み" in (fake_forge.close_issue.call_args.kwargs.get("comment") or "")


def test_lookup_uses_real_forge_all_pages_and_native_metadata(
    forge, gh_run, monkeypatch
):
    monkeypatch.setattr(forge, "get_authenticated_user", lambda: "bot")
    unrelated = comment(payload(issue_number=999), id=99)
    gh_run.stdout(json.dumps([[unrelated], [comment()]]))
    result = receipts.lookup_integration_receipt(forge, 1, "task-1", BASE)
    assert result.status.value == "FOUND"
    assert result.receipt.integration_pr_number == 100
    args = gh_run.call_args.args[0]
    assert "--paginate" in args
    assert "--slurp" in args
    assert "repos/{owner}/{repo}/issues/1/comments?per_page=100" in args


def _make_read_gate_repo_and_ctx(tmp_path: Path):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from orchestune.claim.read_checkpoint import checkpoint_marker
    from orchestune.infra.git_cli import run_git
    from orchestune.integrator import read_gate as rg
    from orchestune.outcome_record import OutcomeRecord, ReviewSummary
    from orchestune.read_dependencies.contracts import (
        CheckpointAvailability,
        ReadCheckpointV1,
        ReadCoverage,
        ReadEvidenceV1,
        ReadSource,
        seal_evidence,
    )
    from orchestune.review.semantic_gate import (
        ChildSourceRef,
        IntegrationAttemptIdentity,
        SemanticReviewPhase,
        SemanticReviewStateV1,
    )

    remote, local = tmp_path / "origin.git", tmp_path / "local"
    run_git(["init", "--bare", str(remote)], cwd=tmp_path)
    run_git(["init", "-b", "main", str(local)], cwd=tmp_path)
    run_git(["remote", "add", "origin", str(remote)], cwd=local)
    (local / "a.txt").write_text("base\n", encoding="utf-8")
    run_git(["add", "a.txt"], cwd=local)
    run_git(["commit", "-m", "base"], cwd=local)
    base_sha = run_git(["rev-parse", "HEAD"], cwd=local).stdout.strip()
    run_git(["push", "origin", "HEAD:refs/heads/parent/issue-1230"], cwd=local)

    (local / "b.txt").write_text("child\n", encoding="utf-8")
    run_git(["add", "b.txt"], cwd=local)
    run_git(["commit", "-m", "child"], cwd=local)
    head_sha = run_git(["rev-parse", "HEAD"], cwd=local).stdout.strip()

    evidence = seal_evidence(
        ReadEvidenceV1(
            repository="owner/repo",
            issue_number=10,
            claim_id="claim-10",
            input_base_sha=base_sha,
            head_sha=head_sha,
            declared_reads=(),
            source=ReadSource.ADAPTER_OBSERVED,
            coverage=ReadCoverage.COMPLETE,
        )
    )
    outcome = OutcomeRecord(
        issue=10,
        result="done",
        claim_id="claim-10",
        completion_id="comp-10",
        head_sha=head_sha,
        review=ReviewSummary(reviewed_head_sha=head_sha),
        read_evidence=evidence,
    )
    ckpt = ReadCheckpointV1(
        repository="owner/repo",
        issue_number=10,
        claim_id="claim-10",
        input_base_sha=base_sha,
        availability=CheckpointAvailability.RECORDED,
    )
    comments_by_issue: dict[int, list[dict[str, Any]]] = {
        10: [
            {"id": 1, "user": {"login": "bot"}, "body": outcome.render()},
            {"id": 2, "user": {"login": "bot"}, "body": checkpoint_marker(ckpt)},
        ],
        42: [],
    }
    forge = MagicMock()
    forge.get_authenticated_user.return_value = "bot"
    forge.get_repository_slug.return_value = "owner/repo"
    forge.find_issues_by_parent_metadata.return_value = []
    forge.list_sub_issues.return_value = []
    forge.list_all_issue_comments.side_effect = lambda n: list(
        comments_by_issue.get(n, [])
    )

    def _create_comment(n: int, body: str) -> dict[str, Any]:
        row = {
            "id": len(comments_by_issue.setdefault(n, [])) + 10,
            "user": {"login": "bot"},
            "body": body,
        }
        comments_by_issue[n].append(row)
        return row

    forge.create_issue_comment.side_effect = _create_comment

    child = ChildSourceRef(10, "task-10", head_sha)
    identity = IntegrationAttemptIdentity.create(1230, base_sha, (child,))
    ctx = SimpleNamespace(
        config=SimpleNamespace(stale_read_gate="required"),
        forge=forge,
        repository_root=local,
        attempt_identity=identity,
        integration_pr_number=42,
        semantic_review_state=None,
        read_report=None,
        read_gate_error=None,
        read_gate_decision=None,
    )
    decision = rg.prepare_read_gate(ctx, head_sha)
    assert decision.report_digest is not None
    ctx.semantic_review_state = SemanticReviewStateV1(
        identity.attempt_id,
        1230,
        42,
        SemanticReviewPhase.FAST_PATH_PASSED,
        0,
        head_sha,
        base_sha,
        (child,),
        ci_verified_sha=head_sha,
        read_report_digest=decision.report_digest,
        reviewed_read_report_digest=decision.report_digest,
    )
    return ctx, local, base_sha, head_sha, comments_by_issue


@pytest.mark.integration
def test_validate_read_finalization_reuses_cached_build_across_repeated_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from orchestune.integrator import read_gate as rg

    ctx, _local, _base, _head, _comments = _make_read_gate_repo_and_ctx(tmp_path)
    orig_observe = rg.observe_changed_resources
    observe_calls = 0

    def _counting_observe(*args: Any, **kwargs: Any):
        nonlocal observe_calls
        observe_calls += 1
        return orig_observe(*args, **kwargs)

    monkeypatch.setattr(rg, "observe_changed_resources", _counting_observe)
    ctx.forge.find_issues_by_parent_metadata.reset_mock()
    ctx.forge.list_sub_issues.reset_mock()
    if hasattr(ctx, "_read_gate_cycle_cache"):
        delattr(ctx, "_read_gate_cycle_cache")

    assert rg.validate_read_finalization(ctx) is None
    first_observe = observe_calls
    assert ctx.forge.find_issues_by_parent_metadata.call_count == 1
    assert ctx.forge.list_sub_issues.call_count == 1

    assert rg.validate_read_finalization(ctx) is None
    assert rg.validate_read_finalization(ctx) is None
    assert ctx.forge.find_issues_by_parent_metadata.call_count == 1
    assert ctx.forge.list_sub_issues.call_count == 1
    assert observe_calls == first_observe


@pytest.mark.integration
def test_validate_read_finalization_recomputes_when_head_or_sources_change(
    tmp_path: Path,
):
    from orchestune.infra.git_cli import run_git
    from orchestune.integrator import read_gate as rg
    from orchestune.review.semantic_gate import (
        ChildSourceRef,
        IntegrationAttemptIdentity,
    )

    ctx, local, base_sha, _head_sha, _comments = _make_read_gate_repo_and_ctx(tmp_path)
    ctx.forge.find_issues_by_parent_metadata.reset_mock()
    if hasattr(ctx, "_read_gate_cycle_cache"):
        delattr(ctx, "_read_gate_cycle_cache")

    assert rg.validate_read_finalization(ctx) is None
    assert ctx.forge.find_issues_by_parent_metadata.call_count == 1

    # Advance HEAD -> cache miss -> recompute
    (local / "c.txt").write_text("new\n", encoding="utf-8")
    run_git(["add", "c.txt"], cwd=local)
    run_git(["commit", "-m", "advance"], cwd=local)
    assert rg.validate_read_finalization(ctx) is not None
    assert ctx.forge.find_issues_by_parent_metadata.call_count == 2

    # Change child_sources -> cache miss -> recompute
    new_child = ChildSourceRef(10, "task-10", "f" * 40)
    ctx.attempt_identity = IntegrationAttemptIdentity.create(
        1230, base_sha, (new_child,)
    )
    assert rg.validate_read_finalization(ctx) is not None
    assert ctx.forge.find_issues_by_parent_metadata.call_count == 3


@pytest.mark.integration
def test_validate_read_finalization_does_not_cache_errors(tmp_path: Path):
    from orchestune.integrator import read_gate as rg

    ctx, _local, _base, _head, _comments = _make_read_gate_repo_and_ctx(tmp_path)
    if hasattr(ctx, "_read_gate_cycle_cache"):
        delattr(ctx, "_read_gate_cycle_cache")
    ctx.forge.find_issues_by_parent_metadata.reset_mock()
    ctx.forge.find_issues_by_parent_metadata.side_effect = RuntimeError("transient")

    err1 = rg.validate_read_finalization(ctx)
    err2 = rg.validate_read_finalization(ctx)

    assert err1 is not None
    assert err2 is not None
    assert ctx.forge.find_issues_by_parent_metadata.call_count == 2


@pytest.mark.integration
def test_prepare_parent_read_publication_reuses_cached_read_context_and_keeps_live_cas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from orchestune.integrator import read_gate as rg
    from orchestune.integrator import read_publish as rp

    ctx, _local, _base, _head, _comments = _make_read_gate_repo_and_ctx(tmp_path)
    assert rg.validate_read_finalization(ctx) is None

    remote_pair_calls = 0
    orig_remote_pair = rp._remote_pair

    def _counting_remote_pair(*args: Any, **kwargs: Any):
        nonlocal remote_pair_calls
        remote_pair_calls += 1
        return orig_remote_pair(*args, **kwargs)

    monkeypatch.setattr(rp, "_remote_pair", _counting_remote_pair)
    monkeypatch.setattr(
        rp,
        "make_default_read_context_builder",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must reuse cache")),
    )
    ctx.forge.list_all_issue_comments.reset_mock()

    pub = rp.prepare_parent_read_publication(ctx)

    assert pub.write is not None
    assert remote_pair_calls == 2
    ctx.forge.list_all_issue_comments.assert_not_called()


def test_human_override_bodies_skips_permission_check_for_normal_comments(fake_forge):
    from orchestune.integrator.attempt import _human_override_bodies
    from orchestune.pr_link_notice_trust import TrustContext

    fake_forge.get_actor_permission.return_value = "write"
    trust = TrustContext(fake_forge)
    comments = [
        {"user": {"login": "alice"}, "body": "looks good to me"},
        {
            "user": {"login": "bob[bot]"},
            "body": "orchestune:semantic-review-override:v1",
        },
        {
            "user": {"login": "maintainer"},
            "body": "<!-- orchestune:semantic-review-override:v1 {} -->",
        },
    ]

    result = _human_override_bodies(fake_forge, comments, trust)

    assert len(result) == 1
    assert result[0][1] == "maintainer"
    fake_forge.get_actor_permission.assert_called_once_with("maintainer")


def test_cycle_comment_cache_invalidates_on_write(fake_forge):
    from orchestune.integrator.finalization import (
        IssueCommentCache,
        ensure_integration_receipt,
    )

    stored: list[dict[str, Any]] = []
    fake_forge.get_authenticated_user.return_value = "bot"
    fake_forge.list_comments.side_effect = lambda _n: list(stored)
    fake_forge.add_comment.side_effect = lambda _n, body: stored.append(
        {"author": "bot", "body": body}
    )

    cache = IssueCommentCache()
    assert cache.get_comments(fake_forge, 1) == []
    assert cache.get_comments(fake_forge, 1) == []
    assert fake_forge.list_comments.call_count == 1

    assert ensure_integration_receipt(fake_forge, proof(), BASE, comment_cache=cache)
    # Write must invalidate cache so next read fetches fresh comments
    assert len(cache.get_comments(fake_forge, 1)) == 1
    assert fake_forge.list_comments.call_count == 2


def test_receipt_render_prepends_human_summary_and_parses_both_new_and_legacy(
    fake_forge,
):
    rendered = receipts.render_integration_receipt(
        proof(), BASE, integration_pr_number=100
    )
    lines = rendered.splitlines()
    assert lines[0].startswith("🧾 Orchestune integration receipt:")
    assert "subtask=task-1" in lines[0]
    assert f"base={BASE}" in lines[0]
    assert f"sha={'a' * 12}" in lines[0]
    assert lines[1] == receipts.RECEIPT_MARKER

    new_comment = {
        "body": rendered,
        "user": {"login": "bot"},
        "id": 10,
        "created_at": "2026-12-06T00:00:00Z",
    }
    res_new = lookup(fake_forge, [new_comment])
    assert res_new.status.value == "FOUND"
    assert res_new.receipt.integration_pr_number == 100

    # Legacy format (marker on line 1) remains compatible
    res_legacy = lookup(fake_forge, [comment()])
    assert res_legacy.status.value == "FOUND"
    assert res_legacy.receipt.integration_pr_number == 100

    # Quoted / prefixed new receipt must still be rejected
    quoted_new = dict(new_comment, body="quoted\n" + rendered)
    assert lookup(fake_forge, [quoted_new]).status.value == "ABSENT"


def test_receipt_summary_sanitizes_html_markers_and_newlines(fake_forge):
    weird_proof = TaskIntegrationProof(
        1, "task\n<!-- x -->\r1", "claude/issue-1-task", "a" * 40
    )
    rendered = receipts.render_integration_receipt(
        weird_proof, "parent/<!-- y -->", integration_pr_number=100
    )
    first_line = rendered.splitlines()[0]
    assert "<!--" not in first_line
    assert "-->" not in first_line
    assert "\n" not in first_line
    assert "\r" not in first_line
    rec = {
        "body": rendered,
        "user": {"login": "bot"},
        "id": 11,
        "created_at": "2026-12-06T00:00:00Z",
    }
    res = receipts.lookup_integration_receipt(
        fake_forge, 1, "task\n<!-- x -->\r1", "parent/<!-- y -->"
    )
    fake_forge.list_all_issue_comments.side_effect = None
    fake_forge.list_all_issue_comments.return_value = [rec]
    res = receipts.lookup_integration_receipt(
        fake_forge, 1, "task\n<!-- x -->\r1", "parent/<!-- y -->"
    )
    assert res.status.value == "FOUND"


def test_integration_receipt_renders_table_with_folded_json_and_parses_legacy():
    rendered = receipts.render_integration_receipt(
        proof(), "parent/issue-100", integration_pr_number=555
    )
    assert (
        "| subtask_id | issue_number | base_branch | source_sha | integration_pr_number |"
        in rendered
    )
    assert "<details><summary>Machine-readable payload (JSON)</summary>" in rendered
    parsed_new = receipts._parse_receipt({"body": rendered, "author": "bot"}, "bot")
    assert parsed_new is not None
    assert parsed_new["integration_pr_number"] == 555

    summary_json = receipts._render_summary_json_receipt(parsed_new)
    assert (
        receipts._parse_receipt({"body": summary_json, "author": "bot"}, "bot")
        == parsed_new
    )

    legacy = receipts._render_legacy_receipt(parsed_new)
    assert (
        receipts._parse_receipt({"body": legacy, "author": "bot"}, "bot") == parsed_new
    )


def test_ensure_integration_receipt_checks_auth_and_matches_on_cache_hit(fake_forge):
    store: dict[int, list[dict[str, Any]]] = {
        1: [
            {
                "author": "bot",
                "body": receipts.render_integration_receipt(proof(1), BASE),
            }
        ],
        2: [
            {
                "author": "bot",
                "body": receipts.render_integration_receipt(proof(2), BASE),
            }
        ],
    }
    list_calls: list[int] = []
    post_calls: list[int] = []

    def list_comments(issue_number: int):
        list_calls.append(issue_number)
        return list(store.get(issue_number, []))

    def add_comment(issue_number: int, body: str):
        post_calls.append(issue_number)
        store.setdefault(issue_number, []).append(
            {"author": fake_forge.get_authenticated_user(), "body": body}
        )

    fake_forge.get_authenticated_user.return_value = "bot"
    fake_forge.list_comments.side_effect = list_comments
    fake_forge.add_comment.side_effect = add_comment

    cache = receipts.IssueCommentCache()
    cache.get_comments(fake_forge, 1)
    cache.get_comments(fake_forge, 2)
    list_calls.clear()
    fake_forge.get_authenticated_user.reset_mock()

    # Cache hit with matching author/body: 0 list, 0 post, auth checked once.
    assert receipts.ensure_integration_receipt(
        fake_forge, proof(1), BASE, comment_cache=cache
    )
    assert list_calls == []
    assert post_calls == []
    assert fake_forge.get_authenticated_user.call_count == 1

    # Different authenticated user invalidates author match despite cache hit.
    fake_forge.get_authenticated_user.return_value = "other-bot"
    assert receipts.ensure_integration_receipt(
        fake_forge, proof(1), BASE, comment_cache=cache
    )
    assert list_calls == []
    assert post_calls == [1]

    # Issue 2 stays cached; only issue 1 is refetched.
    cache.get_comments(fake_forge, 2)
    assert list_calls == []
    cache.get_comments(fake_forge, 1)
    assert list_calls == [1]


def test_ensure_integration_receipt_invalidates_only_target_on_post_failure(fake_forge):
    store: dict[int, list[dict[str, Any]]] = {
        1: [{"author": "bot", "body": "mismatched"}],
        2: [
            {
                "author": "bot",
                "body": receipts.render_integration_receipt(proof(2), BASE),
            }
        ],
    }
    list_calls: list[int] = []
    fake_forge.get_authenticated_user.return_value = "bot"
    fake_forge.list_comments.side_effect = lambda n: (
        list_calls.append(n) or list(store.get(n, []))
    )
    fake_forge.add_comment.side_effect = RuntimeError("write outage")

    cache = receipts.IssueCommentCache()
    cache.get_comments(fake_forge, 1)
    cache.get_comments(fake_forge, 2)
    list_calls.clear()

    assert not receipts.ensure_integration_receipt(
        fake_forge, proof(1), BASE, comment_cache=cache
    )
    assert list_calls == []
    assert fake_forge.add_comment.call_count == 1

    cache.get_comments(fake_forge, 2)
    assert list_calls == []
    cache.get_comments(fake_forge, 1)
    assert list_calls == [1]


def test_get_cycle_comment_cache_reads_fresh_comments_in_new_cycle(fake_forge):
    from types import SimpleNamespace

    store: dict[int, list[dict[str, Any]]] = {1: [{"author": "bot", "body": "v1"}]}
    list_calls: list[int] = []
    fake_forge.list_comments.side_effect = lambda n: (
        list_calls.append(n) or list(store.get(n, []))
    )

    ctx1 = SimpleNamespace()
    cache1 = receipts.get_cycle_comment_cache(ctx1)
    assert cache1.get_comments(fake_forge, 1) == [{"author": "bot", "body": "v1"}]
    assert cache1.get_comments(fake_forge, 1) == [{"author": "bot", "body": "v1"}]
    assert list_calls == [1]

    store[1].append({"author": "bot", "body": "v2"})
    ctx2 = SimpleNamespace()
    cache2 = receipts.get_cycle_comment_cache(ctx2)
    assert cache2 is not cache1
    assert len(cache2.get_comments(fake_forge, 1)) == 2
    assert list_calls == [1, 1]
