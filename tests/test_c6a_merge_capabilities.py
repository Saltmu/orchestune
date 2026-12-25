"""Tests for C6a (#2620) merge protection inspection and conditional PR merge."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from typing import Any

import pytest

from orchestune.forge.pr_merge_state import (
    GitHubPullRequestMergeStateMixin,
    MergeProtectionCapabilities,
)
from orchestune.forge.prs import GitHubPullRequestMixin

_HEAD_SHA = "a" * 40


class _StubMergeState(GitHubPullRequestMergeStateMixin):
    def __init__(self, handler: Callable[[list[str]], str]) -> None:
        self.calls: list[list[str]] = []

        def _run_impl(args: list[str], input_text: str | None = None) -> str:
            self.calls.append(args)
            return handler(args)

        self._run = _run_impl


class _StubPrs(GitHubPullRequestMixin):
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

        def _run_impl(args: list[str], input_text: str | None = None) -> str:
            self.calls.append(args)
            return ""

        self._run = _run_impl


class TestInspectMergeProtectionCapabilities:
    def test_reads_active_ruleset_with_strict_checks_and_no_bypass(self) -> None:
        rules_payload = json.dumps(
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
                                {"context": "ci (ubuntu-latest)"},
                            ],
                        },
                    },
                ]
            ]
        )
        ruleset_payload = json.dumps(
            {
                "id": 18755948,
                "bypass_actors": [],
                "current_user_can_bypass": "never",
            }
        )

        def _handler(args: list[str]) -> str:
            endpoint = args[-1]
            if endpoint.endswith("/rules/branches/main"):
                return rules_payload
            if endpoint.endswith("/rulesets/18755948"):
                return ruleset_payload
            raise AssertionError(f"Unexpected call: {args}")

        forge = _StubMergeState(_handler)
        caps = forge.inspect_merge_protection_capabilities("main")
        assert forge.calls[0] == [
            "gh",
            "api",
            "--paginate",
            "--slurp",
            "repos/{owner}/{repo}/rules/branches/main",
        ]
        assert caps == MergeProtectionCapabilities(
            branch="main",
            source="ruleset",
            required_status_checks=("ci (ubuntu-latest)", "ci (windows-latest)"),
            strict_required_status_checks=True,
            requires_pull_request=True,
            merge_queue_enabled=False,
            non_fast_forward_blocked=True,
            deletion_blocked=True,
            bypass_actors_count=0,
            current_user_can_bypass="never",
            ruleset_ids=(18755948,),
            errors=(),
        )

    def test_flattens_multiple_paginated_rule_pages_and_inspects_all_rulesets(
        self,
    ) -> None:
        page_1 = [
            {"type": "deletion", "ruleset_id": 10},
            *({"type": "pull_request", "ruleset_id": 10} for _ in range(29)),
        ]
        page_2 = [
            {"type": "merge_queue", "ruleset_id": 20},
            {
                "type": "required_status_checks",
                "ruleset_id": 20,
                "parameters": {
                    "strict_required_status_checks_policy": True,
                    "required_status_checks": [{"context": "ci (ubuntu-latest)"}],
                },
            },
        ]
        rules_payload = json.dumps([page_1, page_2])
        ruleset_payloads: dict[str, dict[str, Any]] = {
            "/rulesets/10": {
                "id": 10,
                "bypass_actors": [],
                "current_user_can_bypass": "never",
            },
            "/rulesets/20": {
                "id": 20,
                "bypass_actors": [{"actor_id": 99}],
                "current_user_can_bypass": "always",
            },
        }

        def _handler(args: list[str]) -> str:
            endpoint = args[-1]
            if endpoint.endswith("/rules/branches/main"):
                return rules_payload
            for suffix, payload in ruleset_payloads.items():
                if endpoint.endswith(suffix):
                    return json.dumps(payload)
            raise AssertionError(f"Unexpected call: {args}")

        forge = _StubMergeState(_handler)
        caps = forge.inspect_merge_protection_capabilities("main")
        assert caps.source == "ruleset"
        assert caps.deletion_blocked is True
        assert caps.requires_pull_request is True
        assert caps.merge_queue_enabled is True
        assert caps.required_status_checks == ("ci (ubuntu-latest)",)
        assert caps.strict_required_status_checks is True
        assert caps.bypass_actors_count == 1
        assert caps.current_user_can_bypass == "always"
        assert caps.ruleset_ids == (10, 20)
        assert caps.errors == ()

    @pytest.mark.parametrize(
        "bad_payload",
        [
            '{"not": "a list"}',
            '[{"type": "pull_request", "ruleset_id": 1}]',
            '[[{"type": "pull_request", "ruleset_id": 1}], {"error": "partial"}]',
        ],
    )
    def test_invalid_or_incomplete_rules_pages_return_unknown_fail_closed(
        self, bad_payload: str
    ) -> None:
        forge = _StubMergeState(lambda args: bad_payload)
        caps = forge.inspect_merge_protection_capabilities("main")
        assert caps.source == "unknown"
        assert caps.errors

    def test_detects_merge_queue_and_bypass_precedence(self) -> None:
        rules_payload = json.dumps(
            [
                [
                    {"type": "merge_queue", "ruleset_id": 10},
                    {"type": "pull_request", "ruleset_id": 20},
                ]
            ]
        )
        ruleset_payloads: dict[str, dict[str, Any]] = {
            "/rulesets/10": {
                "id": 10,
                "bypass_actors": [{"actor_id": 1}],
                "current_user_can_bypass": "pull_requests_only",
            },
            "/rulesets/20": {
                "id": 20,
                "bypass_actors": [{"actor_id": 2}, {"actor_id": 3}],
                "current_user_can_bypass": "always",
            },
        }

        def _handler(args: list[str]) -> str:
            endpoint = args[-1]
            if endpoint.endswith("/rules/branches/main"):
                return rules_payload
            for suffix, payload in ruleset_payloads.items():
                if endpoint.endswith(suffix):
                    return json.dumps(payload)
            raise AssertionError(f"Unexpected call: {args}")

        forge = _StubMergeState(_handler)
        caps = forge.inspect_merge_protection_capabilities("main")
        assert caps.source == "ruleset"
        assert caps.merge_queue_enabled is True
        assert caps.requires_pull_request is True
        assert caps.bypass_actors_count == 3
        assert caps.current_user_can_bypass == "always"
        assert caps.ruleset_ids == (10, 20)
        assert caps.errors == ()

    def test_ruleset_metadata_error_marks_bypass_unknown_and_records_error(
        self,
    ) -> None:
        rules_payload = json.dumps(
            [
                [
                    {"type": "pull_request", "ruleset_id": 18755948},
                ]
            ]
        )

        def _handler(args: list[str]) -> str:
            endpoint = args[-1]
            if endpoint.endswith("/rules/branches/main"):
                return rules_payload
            raise subprocess.CalledProcessError(1, args, stderr="HTTP 403: Forbidden")

        forge = _StubMergeState(_handler)
        caps = forge.inspect_merge_protection_capabilities("main")
        assert caps.source == "ruleset"
        assert caps.requires_pull_request is True
        assert caps.bypass_actors_count is None
        assert caps.current_user_can_bypass is None
        assert len(caps.errors) == 1
        assert "18755948" in caps.errors[0]

    def test_rules_endpoint_error_returns_unknown_fail_closed(self) -> None:
        def _handler(args: list[str]) -> str:
            raise subprocess.CalledProcessError(
                1, args, stderr="HTTP 500: Server Error"
            )

        forge = _StubMergeState(_handler)
        caps = forge.inspect_merge_protection_capabilities("main")
        assert caps.source == "unknown"
        assert caps.required_status_checks == ()
        assert caps.strict_required_status_checks is False
        assert caps.bypass_actors_count is None
        assert caps.errors

    def test_empty_rulesets_falls_back_to_classic_protection(self) -> None:
        classic_payload = json.dumps(
            {
                "required_status_checks": {
                    "strict": True,
                    "contexts": ["ci (ubuntu-latest)"],
                    "checks": [{"context": "ci (windows-latest)"}],
                },
                "required_pull_request_reviews": {"required_approving_review_count": 1},
                "allow_force_pushes": {"enabled": False},
                "allow_deletions": {"enabled": False},
            }
        )

        def _handler(args: list[str]) -> str:
            endpoint = args[-1]
            if endpoint.endswith("/rules/branches/main"):
                return "[[]]"
            if endpoint.endswith("/branches/main/protection"):
                return classic_payload
            raise AssertionError(f"Unexpected call: {args}")

        forge = _StubMergeState(_handler)
        caps = forge.inspect_merge_protection_capabilities("main")
        assert caps.source == "classic_protection"
        assert caps.required_status_checks == (
            "ci (ubuntu-latest)",
            "ci (windows-latest)",
        )
        assert caps.strict_required_status_checks is True
        assert caps.requires_pull_request is True
        assert caps.non_fast_forward_blocked is True
        assert caps.deletion_blocked is True
        assert caps.errors == ()

    def test_empty_rulesets_and_classic_404_returns_none(self) -> None:
        def _handler(args: list[str]) -> str:
            endpoint = args[-1]
            if endpoint.endswith("/rules/branches/main"):
                return "[[]]"
            raise subprocess.CalledProcessError(1, args, stderr="HTTP 404: Not Found")

        forge = _StubMergeState(_handler)
        caps = forge.inspect_merge_protection_capabilities("main")
        assert caps.source == "none"
        assert caps.required_status_checks == ()
        assert caps.strict_required_status_checks is False
        assert caps.errors == ()


class TestConditionalMergePullRequest:
    def test_default_merge_command_is_unchanged(self) -> None:
        forge = _StubPrs()
        forge.merge_pull_request(2620)
        assert forge.calls == [["gh", "pr", "merge", "2620", "--merge"]]

    def test_match_head_commit_appends_flag(self) -> None:
        forge = _StubPrs()
        forge.merge_pull_request(2620, match_head_commit=_HEAD_SHA)
        assert forge.calls == [
            ["gh", "pr", "merge", "2620", "--merge", "--match-head-commit", _HEAD_SHA]
        ]

    @pytest.mark.parametrize("bad_sha", ["", "abc123", "z" * 40, f"{_HEAD_SHA}0"])
    def test_invalid_match_head_commit_raises_without_calling_gh(
        self, bad_sha: str
    ) -> None:
        forge = _StubPrs()
        with pytest.raises(ValueError, match="head commit SHA"):
            forge.merge_pull_request(2620, match_head_commit=bad_sha)
        assert forge.calls == []
