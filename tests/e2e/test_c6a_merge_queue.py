"""Contract and isolated-scenario E2E tests for C6a-3 (#2654).

NOTE: These tests verify the minimal server-side enforcement model and existing
forge adapters locally. They do NOT substitute for live GitHub ruleset/probe
verification on the target repository (`Saltmu/orchestune`).
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from orchestune.forge.pr_merge_state import (
    GitHubPullRequestMergeStateMixin,
    MergeProtectionCapabilities,
)
from orchestune.forge.prs import GitHubPullRequestMixin


@dataclass(frozen=True)
class MergePermit:
    """Permit issued after validating (main_tip_sha, pr_head_sha, evidence_generation)."""

    pr_number: int
    expected_base_sha: str
    expected_head_sha: str
    evidence_generation: str
    evidence_gate_check: str


@dataclass(frozen=True)
class MergeRejection(Exception):
    """Server-side rejection reason."""

    code: str
    detail: str


class _MinimalServerModel:
    """Minimal server model enforcing PR required checks, strict base, HEAD match,
    bypass absence, and synchronous CAP-05 external evidence generation binding.
    """

    def __init__(
        self,
        *,
        main_sha: str,
        pr_head_sha: str,
        evidence_generation: str,
        required_checks: dict[str, str],
        protection: MergeProtectionCapabilities,
    ) -> None:
        self.main_sha = main_sha
        self.pr_head_sha = pr_head_sha
        self.evidence_generation = evidence_generation
        self.required_checks = dict(required_checks)
        self.protection = protection
        self.merged_at: str | None = None
        self.merge_commit_sha: str | None = None

    def _check_protection_gate(self) -> None:
        if self.protection.source != "ruleset":
            raise MergeRejection("protection_lost", f"source={self.protection.source}")
        if not self.protection.strict_required_status_checks:
            raise MergeRejection("strict_disabled", "strict policy is false")
        if not self.protection.requires_pull_request:
            raise MergeRejection("pr_not_required", "pull_request rule missing")
        if not self.protection.is_unbypassable:
            raise MergeRejection(
                "bypass_possible", "bypass_actors or bypass permission active"
            )
        if not self.protection.required_status_checks:
            raise MergeRejection(
                "required_checks_missing", "no required checks configured"
            )

    def attempt_merge(
        self,
        permit: MergePermit,
        *,
        match_head_commit: str | None,
        new_merge_commit_sha: str,
        lose_response: bool = False,
    ) -> str:
        self._check_protection_gate()
        if match_head_commit is None:
            raise MergeRejection(
                "legacy_path_missing_match_head", "match_head_commit is required"
            )
        if (
            match_head_commit != self.pr_head_sha
            or permit.expected_head_sha != self.pr_head_sha
        ):
            raise MergeRejection(
                "head_mismatch",
                f"expected={permit.expected_head_sha}, actual={self.pr_head_sha}",
            )
        if permit.expected_base_sha != self.main_sha:
            raise MergeRejection(
                "base_stale",
                f"expected={permit.expected_base_sha}, actual={self.main_sha}",
            )
        for ctx in self.protection.required_status_checks:
            if self.required_checks.get(ctx) != "success":
                raise MergeRejection(
                    "required_check_not_success",
                    f"{ctx}={self.required_checks.get(ctx)!r}",
                )
        if permit.evidence_generation != self.evidence_generation:
            raise MergeRejection(
                "evidence_generation_stale",
                f"permit={permit.evidence_generation}, current={self.evidence_generation}",
            )
        if self.merged_at is not None:
            raise MergeRejection("already_merged", "PR already merged")

        self.merged_at = "2026-12-27T09:00:00Z"
        self.merge_commit_sha = new_merge_commit_sha
        self.main_sha = new_merge_commit_sha
        if lose_response:
            raise TimeoutError("simulated response loss after server merge")
        return new_merge_commit_sha


def _unbypassable_protection() -> MergeProtectionCapabilities:
    payload = json.dumps(
        [
            [
                {"type": "deletion", "ruleset_id": 18755948},
                {"type": "non_fast_forward", "ruleset_id": 18755948},
                {"type": "pull_request", "ruleset_id": 18755948, "parameters": {}},
                {
                    "type": "required_status_checks",
                    "ruleset_id": 18755948,
                    "parameters": {
                        "strict_required_status_checks_policy": True,
                        "required_status_checks": [
                            {"context": "ci (ubuntu-latest)"},
                            {"context": "ci (windows-latest)"},
                            {"context": "orchestune/evidence-gate"},
                        ],
                    },
                },
            ]
        ]
    )
    meta = json.dumps(
        {"id": 18755948, "bypass_actors": [], "current_user_can_bypass": "never"}
    )

    class _Stub(GitHubPullRequestMergeStateMixin):
        def __init__(self) -> None:
            self._run = lambda args, input_text=None: (
                payload if args[-1].endswith("/rules/branches/main") else meta
            )

    return _Stub().inspect_merge_protection_capabilities("main")


def _build_server(
    *, main_sha: str, pr_head_sha: str, evidence_generation: str = "G1"
) -> _MinimalServerModel:
    return _MinimalServerModel(
        main_sha=main_sha,
        pr_head_sha=pr_head_sha,
        evidence_generation=evidence_generation,
        required_checks={
            "ci (ubuntu-latest)": "success",
            "ci (windows-latest)": "success",
            "orchestune/evidence-gate": "success",
        },
        protection=_unbypassable_protection(),
    )


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


@pytest.mark.integration
class TestC6aMinimalServerContract:
    def test_cap05_external_evidence_generation_update_rejects_old_permit_before_async_check_refresh(
        self,
    ) -> None:
        base_sha = "1" * 40
        head_sha = "2" * 40
        merge_sha = "3" * 40
        server = _build_server(
            main_sha=base_sha, pr_head_sha=head_sha, evidence_generation="G1"
        )
        permit_g1 = MergePermit(
            pr_number=2654,
            expected_base_sha=base_sha,
            expected_head_sha=head_sha,
            evidence_generation="G1",
            evidence_gate_check="orchestune/evidence-gate",
        )

        # External evidence advances G1 -> G2 while base, HEAD, and async check stay green.
        server.evidence_generation = "G2"

        with pytest.raises(MergeRejection) as exc_info:
            server.attempt_merge(
                permit_g1, match_head_commit=head_sha, new_merge_commit_sha=merge_sha
            )
        assert exc_info.value.code == "evidence_generation_stale"
        assert server.main_sha == base_sha
        assert server.merged_at is None

        # After re-validating at G2, the merge succeeds.
        permit_g2 = MergePermit(
            pr_number=2654,
            expected_base_sha=base_sha,
            expected_head_sha=head_sha,
            evidence_generation="G2",
            evidence_gate_check="orchestune/evidence-gate",
        )
        assert (
            server.attempt_merge(
                permit_g2, match_head_commit=head_sha, new_merge_commit_sha=merge_sha
            )
            == merge_sha
        )
        assert server.main_sha == merge_sha

    def test_cap05_delayed_check_refresh_rejects_old_permit_and_manual_bypass(
        self,
    ) -> None:
        base_sha = "1" * 40
        head_sha = "2" * 40
        merge_sha = "3" * 40
        server = _build_server(
            main_sha=base_sha, pr_head_sha=head_sha, evidence_generation="G1"
        )
        permit_g1 = MergePermit(
            pr_number=2709,
            expected_base_sha=base_sha,
            expected_head_sha=head_sha,
            evidence_generation="G1",
            evidence_gate_check="orchestune/evidence-gate",
        )

        # Switch external evidence G1 -> G2 while delaying required status check refresh.
        server.evidence_generation = "G2"
        assert server.required_checks["orchestune/evidence-gate"] == "success"

        # 1) Old G1 permit is rejected even though checks still show success.
        with pytest.raises(MergeRejection) as stale_exc:
            server.attempt_merge(
                permit_g1, match_head_commit=head_sha, new_merge_commit_sha=merge_sha
            )
        assert stale_exc.value.code == "evidence_generation_stale"
        assert server.main_sha == base_sha

        # 2) Manual / old client bypass without match_head_commit is also rejected.
        with pytest.raises(MergeRejection) as bypass_exc:
            server.attempt_merge(
                permit_g1, match_head_commit=None, new_merge_commit_sha=merge_sha
            )
        assert bypass_exc.value.code == "legacy_path_missing_match_head"
        assert server.main_sha == base_sha

        # 3) Latest G2 permit succeeds once bound to G2.
        permit_g2 = MergePermit(
            pr_number=2709,
            expected_base_sha=base_sha,
            expected_head_sha=head_sha,
            evidence_generation="G2",
            evidence_gate_check="orchestune/evidence-gate",
        )
        assert (
            server.attempt_merge(
                permit_g2, match_head_commit=head_sha, new_merge_commit_sha=merge_sha
            )
            == merge_sha
        )
        assert server.main_sha == merge_sha

    def test_cap03_base_update_rejects_stale_permit_and_keeps_main(self) -> None:
        old_base = "a" * 40
        new_base = "b" * 40
        head_sha = "c" * 40
        server = _build_server(main_sha=old_base, pr_head_sha=head_sha)
        permit = MergePermit(10, old_base, head_sha, "G1", "orchestune/evidence-gate")

        server.main_sha = new_base
        with pytest.raises(MergeRejection) as exc_info:
            server.attempt_merge(
                permit, match_head_commit=head_sha, new_merge_commit_sha="d" * 40
            )
        assert exc_info.value.code == "base_stale"
        assert server.main_sha == new_base

    def test_cap04_head_update_with_match_head_commit_rejects_old_permit(self) -> None:
        base_sha = "1" * 40
        old_head = "2" * 40
        new_head = "3" * 40
        server = _build_server(main_sha=base_sha, pr_head_sha=old_head)
        permit = MergePermit(10, base_sha, old_head, "G1", "orchestune/evidence-gate")

        captured_calls: list[list[str]] = []

        class _PrStub(GitHubPullRequestMixin):
            def __init__(self) -> None:
                def _run_impl(args: list[str], input_text: str | None = None) -> str:
                    captured_calls.append(args)
                    server.pr_head_sha = new_head
                    server.attempt_merge(
                        permit,
                        match_head_commit=args[args.index("--match-head-commit") + 1],
                        new_merge_commit_sha="4" * 40,
                    )
                    return ""

                self._run = _run_impl

        with pytest.raises(MergeRejection) as exc_info:
            _PrStub().merge_pull_request(10, match_head_commit=old_head)
        assert exc_info.value.code == "head_mismatch"
        assert captured_calls == [
            ["gh", "pr", "merge", "10", "--merge", "--match-head-commit", old_head]
        ]
        assert server.main_sha == base_sha

    def test_cap06_cap09_cap11_reject_pending_legacy_and_protection_loss(self) -> None:
        base_sha = "1" * 40
        head_sha = "2" * 40
        permit = MergePermit(10, base_sha, head_sha, "G1", "orchestune/evidence-gate")

        # CAP-06: required check pending
        pending_server = _build_server(main_sha=base_sha, pr_head_sha=head_sha)
        pending_server.required_checks["ci (windows-latest)"] = "pending"
        with pytest.raises(MergeRejection, match="required_check_not_success"):
            pending_server.attempt_merge(
                permit, match_head_commit=head_sha, new_merge_commit_sha="3" * 40
            )

        # CAP-09: legacy path without match_head_commit
        legacy_server = _build_server(main_sha=base_sha, pr_head_sha=head_sha)
        with pytest.raises(MergeRejection, match="legacy_path_missing_match_head"):
            legacy_server.attempt_merge(
                permit, match_head_commit=None, new_merge_commit_sha="3" * 40
            )

        # CAP-11: protection lost / unknown
        lost_server = _build_server(main_sha=base_sha, pr_head_sha=head_sha)
        lost_server.protection = MergeProtectionCapabilities(
            branch="main", source="unknown", errors=("timeout",)
        )
        with pytest.raises(MergeRejection, match="protection_lost"):
            lost_server.attempt_merge(
                permit, match_head_commit=head_sha, new_merge_commit_sha="3" * 40
            )

    def test_cap07_concurrent_requests_serialize_and_reject_second_stale_base(
        self,
    ) -> None:
        base_sha = "1" * 40
        server_a = _build_server(main_sha=base_sha, pr_head_sha="a" * 40)
        permit_a = MergePermit(1, base_sha, "a" * 40, "G1", "orchestune/evidence-gate")
        permit_b = MergePermit(2, base_sha, "b" * 40, "G1", "orchestune/evidence-gate")

        merged_sha = server_a.attempt_merge(
            permit_a, match_head_commit="a" * 40, new_merge_commit_sha="9" * 40
        )
        server_a.pr_head_sha = "b" * 40
        with pytest.raises(MergeRejection) as exc_info:
            server_a.attempt_merge(
                permit_b, match_head_commit="b" * 40, new_merge_commit_sha="8" * 40
            )
        assert exc_info.value.code == "base_stale"
        assert server_a.main_sha == merged_sha

    def test_cap10_lost_response_reconciles_against_git_history_without_resend(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.name", "Test")
        _git(repo, "config", "user.email", "test@example.com")
        (repo / "README.md").write_text("base\n", encoding="utf-8")
        _git(repo, "add", "README.md")
        _git(repo, "commit", "-m", "base")
        base_sha = _git(repo, "rev-parse", "HEAD")

        _git(repo, "checkout", "-b", "parent/issue-2542")
        (repo / "feature.txt").write_text("ok\n", encoding="utf-8")
        _git(repo, "add", "feature.txt")
        _git(repo, "commit", "-m", "feature")
        head_sha = _git(repo, "rev-parse", "HEAD")

        _git(repo, "checkout", "main")
        _git(repo, "merge", "--no-ff", "parent/issue-2542", "-m", "merge parent")
        merge_sha = _git(repo, "rev-parse", "HEAD")

        server = _build_server(main_sha=base_sha, pr_head_sha=head_sha)
        permit = MergePermit(42, base_sha, head_sha, "G1", "orchestune/evidence-gate")
        with pytest.raises(TimeoutError):
            server.attempt_merge(
                permit,
                match_head_commit=head_sha,
                new_merge_commit_sha=merge_sha,
                lose_response=True,
            )

        # Reconcile first instead of blindly resending: confirm PR merged and commit reachable from main.
        is_merged = (
            server.merged_at is not None and server.merge_commit_sha == merge_sha
        )
        ancestor = subprocess.run(
            ["git", "merge-base", "--is-ancestor", merge_sha, "main"],
            cwd=repo,
            check=False,
        )
        assert is_merged is True
        assert ancestor.returncode == 0


def run_read_only_probe(
    repo: str,
    *,
    runner: Callable[[list[str]], str],
) -> MergeProtectionCapabilities:
    """Inspect a probe repository through an explicit runner.

    Live GitHub probes must run in a separately approved shell command outside
    pytest's ``github_access_isolation`` fixture.
    """
    target = repo.strip()
    if not target or "/" not in target:
        raise ValueError("probe repository must be specified as 'owner/repo'")

    class _ProbeForge(GitHubPullRequestMergeStateMixin):
        def __init__(self) -> None:
            def _run_impl(args: list[str], input_text: str | None = None) -> str:
                resolved = [a.replace("{owner}/{repo}", target) for a in args]
                return runner(resolved)

            self._run = _run_impl

    return _ProbeForge().inspect_merge_protection_capabilities("main")


def test_read_only_probe_requires_repo_and_uses_injected_runner() -> None:
    with pytest.raises(ValueError, match="owner/repo"):
        run_read_only_probe("", runner=lambda args: "")

    recorded: list[list[str]] = []
    rules = json.dumps([[{"type": "pull_request", "ruleset_id": 10}]])
    meta = json.dumps(
        {"id": 10, "bypass_actors": [], "current_user_can_bypass": "never"}
    )

    def _stub_runner(args: list[str]) -> str:
        recorded.append(args)
        return rules if args[-1].endswith("/rules/branches/main") else meta

    caps = run_read_only_probe("Saltmu/approved-probe", runner=_stub_runner)
    assert caps.source == "ruleset"
    assert caps.is_unbypassable is True
    assert recorded[0][-1] == "repos/Saltmu/approved-probe/rules/branches/main"
    assert recorded[1][-1] == "repos/Saltmu/approved-probe/rulesets/10"


def _cap05_generation(
    *, evidence_digest: str = "a" * 64, publication_generation: int = 1
):
    from orchestune.integrator.parent_completion import FinalPrValidationGeneration

    return FinalPrValidationGeneration(
        repo="Saltmu/orchestune",
        target_ref="refs/heads/main",
        main_sha="1" * 40,
        pr_head_sha="2" * 40,
        candidate_id="cand-11111111-22222222",
        evidence_digest=evidence_digest,
        expected_set_digest="b" * 64,
        publication_generation=publication_generation,
        mechanism="ruleset-strict+match-head+evidence-gate",
    )


def _cap05_supported_forge():
    from unittest.mock import MagicMock

    from orchestune.forge.pr_merge_state import RulesetObservation

    forge = MagicMock()
    forge.inspect_merge_protection_capabilities = MagicMock(
        return_value=MergeProtectionCapabilities(
            branch="main",
            source="ruleset",
            required_status_checks=("ci (ubuntu-latest)", "orchestune/evidence-gate"),
            strict_required_status_checks=True,
            requires_pull_request=True,
            non_fast_forward_blocked=True,
            deletion_blocked=True,
            bypass_actors_count=0,
            current_user_can_bypass="never",
            ruleset_ids=(18755948,),
            ruleset_observations=(
                RulesetObservation(
                    ruleset_id=18755948,
                    bypass_actors_count=0,
                    current_user_can_bypass="never",
                ),
            ),
        )
    )
    forge.list_sub_issues.return_value = []
    return forge


@pytest.mark.parametrize(
    "binding_mode",
    [None, "pre_send_reread_only", "unbound", "unknown_mode"],
)
def test_cap05_non_commit_bound_evidence_holds_without_merge(
    tmp_path: Path, binding_mode: str | None
) -> None:
    import orchestune.integrator.parent_completion as pc

    forge = _cap05_supported_forge()
    gen = _cap05_generation()
    path = pc.final_pr_merge_state_path(tmp_path, 100)
    record = pc.FinalPrMergeRecord(
        pr_number=55,
        base_branch="main",
        state=pc.FinalPrMergeState.VALIDATED,
        generation=gen,
    )
    ctx = pc.GuardedMergeContext(
        target_supported=True,
        current_generation=gen,
        expected_generation_fingerprint=gen.fingerprint(),
        operation_id="op-55-cap05-hold",
        capabilities_ok=True,
        required_checks_passed=True,
        queue_lock_held=True,
        evidence_generation_binding=binding_mode,
    )

    res = pc.process_parent_completion(
        100,
        apply=True,
        forge=forge,
        merge_request=pc.GuardedMergeRequest(record=record, context=ctx),
        merge_record_path=path,
    )

    forge.merge_pull_request.assert_not_called()
    assert res["status"] == "merge_held"
    assert res["hold_reason"] == "evidence_generation_not_commit_bound"
    persisted = pc.load_final_pr_merge_record(path)
    assert persisted is not None
    assert persisted.state == pc.FinalPrMergeState.HELD
    assert persisted.hold_reason == "evidence_generation_not_commit_bound"


def test_cap05_delayed_check_refresh_rejects_g1_and_allows_commit_bound_g2(
    tmp_path: Path,
) -> None:
    import orchestune.integrator.parent_completion as pc
    from orchestune.models import PrRecord

    forge = _cap05_supported_forge()
    gen_g1 = _cap05_generation(evidence_digest="a" * 64, publication_generation=1)
    gen_g2 = _cap05_generation(evidence_digest="d" * 64, publication_generation=2)
    assert gen_g1.main_sha == gen_g2.main_sha
    assert gen_g1.pr_head_sha == gen_g2.pr_head_sha
    path = pc.final_pr_merge_state_path(tmp_path, 100)

    stale_g1_ctx = pc.GuardedMergeContext(
        target_supported=True,
        current_generation=gen_g2,
        expected_generation_fingerprint=gen_g1.fingerprint(),
        operation_id="op-55-g1-stale",
        capabilities_ok=True,
        required_checks_passed=True,
        queue_lock_held=True,
        evidence_generation_binding="commit_bound",
    )
    res_g1 = pc.process_parent_completion(
        100,
        apply=True,
        forge=forge,
        merge_request=pc.GuardedMergeRequest(
            record=pc.FinalPrMergeRecord(
                pr_number=55,
                base_branch="main",
                state=pc.FinalPrMergeState.VALIDATED,
                generation=gen_g1,
            ),
            context=stale_g1_ctx,
        ),
        merge_record_path=path,
    )
    forge.merge_pull_request.assert_not_called()
    assert res_g1["status"] == "merge_invalidated"

    forge.merge_pull_request.side_effect = TimeoutError("lost response")
    g2_ctx = pc.GuardedMergeContext(
        target_supported=True,
        current_generation=gen_g2,
        expected_generation_fingerprint=gen_g2.fingerprint(),
        operation_id="op-55-g2-ok",
        capabilities_ok=True,
        required_checks_passed=True,
        queue_lock_held=True,
        evidence_generation_binding="commit_bound",
    )
    res_g2 = pc.process_parent_completion(
        100,
        apply=True,
        forge=forge,
        merge_request=pc.GuardedMergeRequest(
            record=pc.FinalPrMergeRecord(
                pr_number=55,
                base_branch="main",
                state=pc.FinalPrMergeState.VALIDATED,
                generation=gen_g2,
            ),
            context=g2_ctx,
        ),
        merge_record_path=path,
    )
    forge.merge_pull_request.assert_called_once_with(
        55, match_head_commit=gen_g2.pr_head_sha
    )
    assert res_g2["status"] == "merge_in_flight_stopped"
    assert res_g2["merge_state"] == "MERGE_UNKNOWN"

    forge.get_pull_request.return_value = PrRecord(
        number=55,
        head_ref="parent/issue-100",
        base_ref="main",
        head_sha=gen_g2.pr_head_sha,
        state="MERGED",
        merged_at="2026-12-30T12:00:00Z",
        merge_commit_oid="3" * 40,
        changed_files=(),
        created_at="2026-12-30T11:00:00Z",
        closed_at="2026-12-30T12:00:00Z",
        closes_issue_numbers=(),
        review_decision="APPROVED",
        is_ci_passing=True,
    )
    forge.is_merge_commit_reachable_from.return_value = True
    reconcile = pc.process_parent_completion(
        100,
        apply=True,
        forge=forge,
        merge_request=pc.GuardedMergeRequest(
            record=pc.FinalPrMergeRecord(
                pr_number=55,
                base_branch="main",
                state=pc.FinalPrMergeState.VALIDATED,
                generation=gen_g2,
            ),
            context=g2_ctx,
        ),
        merge_record_path=path,
    )
    assert forge.merge_pull_request.call_count == 1
    assert reconcile["status"] == "merge_evidence_pending"
    persisted = pc.load_final_pr_merge_record(path)
    assert persisted is not None
    assert persisted.generation == gen_g2
    assert persisted.invalidation_budget is not None
    assert persisted.invalidation_budget.count == 1
