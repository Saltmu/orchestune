"""Unit tests for L0 local review evidence contract and review-backend config schema."""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

import pytest
import yaml

from orchestune.config_contracts import ConfigError
from orchestune.config_schema import VALID_REVIEW_BACKENDS, validate_toml_config
from orchestune.review.judgment import parse_judgments, validate_coverage
from orchestune.review.local_evidence import (
    LOCAL_REVIEW_EVIDENCE_SCHEMA_VERSION,
    VALID_LOCAL_REVIEW_BACKENDS,
    LocalReviewEvidence,
    LocalReviewEvidenceInput,
    LocalReviewFinding,
    build_local_review_evidence,
    compute_diff_digest,
    parse_local_review_evidence,
    to_review_acquisition_result,
)

BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40
SAMPLE_DIFF = "diff --git a/app.py b/app.py\n+print('hello')\n"
STARTED_AT = "2026-11-29T10:00:00Z"
COMPLETED_AT = "2026-11-29T10:01:30Z"


def _make_evidence(**overrides: Any) -> LocalReviewEvidence:
    if "round_num" in overrides:
        overrides["round"] = overrides.pop("round_num")
    defaults: dict[str, Any] = {
        "backend": "local-cli",
        "reviewer": "codex",
        "reviewer_meta": {"command": ["codex", "exec"], "model": "gpt-5.4"},
        "repository": "Saltmu/orchestune",
        "pr_number": 1947,
        "round": 1,
        "base_sha": BASE_SHA,
        "reviewed_head_sha": HEAD_SHA,
        "diff_digest": compute_diff_digest(SAMPLE_DIFF),
        "findings": [
            LocalReviewFinding(
                source="local_finding:1",
                location="orchestune/review/local_evidence.py:42",
                body="Validate digest before trusting payload.",
                severity="high",
            )
        ],
        "started_at": STARTED_AT,
        "completed_at": COMPLETED_AT,
    }
    defaults.update(overrides)
    return build_local_review_evidence(defaults)


def _judgment_doc(rows: list[dict[str, str]], round_num: int = 1) -> str:
    return (
        "```orchestune-review-judgments\n"
        + yaml.safe_dump({"round": round_num, "findings": rows}, sort_keys=False)
        + "```\n"
    )


class TestComputeDiffDigest:
    def test_matches_sha256_for_str_and_bytes(self) -> None:
        expected = hashlib.sha256(SAMPLE_DIFF.encode("utf-8")).hexdigest()
        assert compute_diff_digest(SAMPLE_DIFF) == expected
        assert compute_diff_digest(SAMPLE_DIFF.encode("utf-8")) == expected

    def test_empty_diff_is_deterministic(self) -> None:
        assert compute_diff_digest("") == hashlib.sha256(b"").hexdigest()

    @pytest.mark.parametrize("bad_input", [None, 123, ["diff"], {"diff": "x"}])
    def test_rejects_non_str_or_bytes(self, bad_input: Any) -> None:
        with pytest.raises(ValueError, match="diff"):
            compute_diff_digest(bad_input)


class TestBuildAndParseLocalReviewEvidence:
    def test_roundtrip_local_cli_dict_and_json(self) -> None:
        evidence = _make_evidence(backend="local-cli")
        assert evidence.schema_version == LOCAL_REVIEW_EVIDENCE_SCHEMA_VERSION
        assert evidence.backend == "local-cli"
        assert evidence.review_target_sha_source == "local_cli_diff"
        assert VALID_LOCAL_REVIEW_BACKENDS == frozenset({"local-cli", "subagent"})

        payload = evidence.to_dict()
        parsed_from_dict = parse_local_review_evidence(payload)
        parsed_from_json = parse_local_review_evidence(evidence.to_json())
        assert parsed_from_dict == evidence
        assert parsed_from_json == evidence
        assert json.loads(evidence.to_json()) == payload

    def test_roundtrip_subagent_with_zero_findings(self) -> None:
        evidence = _make_evidence(
            backend="subagent",
            reviewer="claude-subagent",
            reviewer_meta={
                "subagent_type": "readonly-reviewer",
                "model": "claude-opus-4",
                "session_id": "sub-123",
            },
            findings=[],
        )
        assert evidence.backend == "subagent"
        assert evidence.review_target_sha_source == "subagent_diff"
        assert evidence.findings == ()
        assert parse_local_review_evidence(evidence.to_dict()) == evidence

    def test_build_from_typed_input_and_rejects_bad_build_inputs(self) -> None:
        typed_input = LocalReviewEvidenceInput(
            backend="subagent",
            reviewer="claude-subagent",
            reviewer_meta={"subagent_type": "readonly-reviewer"},
            repository="Saltmu/orchestune",
            pr_number=1947,
            round=1,
            base_sha=BASE_SHA,
            reviewed_head_sha=HEAD_SHA,
            diff_digest=compute_diff_digest(SAMPLE_DIFF),
            findings=[],
            started_at=STARTED_AT,
            completed_at=COMPLETED_AT,
        )
        evidence = build_local_review_evidence(typed_input)
        assert parse_local_review_evidence(evidence.to_dict()) == evidence

        with pytest.raises(ValueError, match="mapping or LocalReviewEvidenceInput"):
            build_local_review_evidence("not-a-mapping")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="unknown"):
            build_local_review_evidence({**typed_input.to_mapping(), "extra": 1})
        incomplete = typed_input.to_mapping()
        del incomplete["reviewer"]
        with pytest.raises(ValueError, match="missing"):
            build_local_review_evidence(incomplete)

    def test_build_accepts_mapping_findings_without_severity(self) -> None:
        evidence = _make_evidence(
            findings=[
                {
                    "source": "local_finding:1",
                    "location": "app.py:10",
                    "body": "Missing null guard.",
                }
            ]
        )
        assert evidence.findings == (
            LocalReviewFinding(
                source="local_finding:1",
                location="app.py:10",
                body="Missing null guard.",
                severity=None,
            ),
        )
        assert "severity" not in evidence.to_dict()["findings"][0]

    @pytest.mark.parametrize("bad_payload", [None, 42, [], "not-json", "[]", '"str"'])
    def test_parse_rejects_non_object_payload(self, bad_payload: Any) -> None:
        with pytest.raises(ValueError):
            parse_local_review_evidence(bad_payload)

    @pytest.mark.parametrize(
        "missing_field",
        [
            "schema_version",
            "backend",
            "reviewer",
            "reviewer_meta",
            "repository",
            "pr_number",
            "round",
            "base_sha",
            "reviewed_head_sha",
            "diff_digest",
            "findings",
            "started_at",
            "completed_at",
            "evidence_digest",
        ],
    )
    def test_parse_rejects_missing_required_field(self, missing_field: str) -> None:
        payload = _make_evidence().to_dict()
        del payload[missing_field]
        with pytest.raises(ValueError):
            parse_local_review_evidence(payload)

    def test_parse_rejects_unknown_top_level_field(self) -> None:
        payload = _make_evidence().to_dict()
        payload["unexpected"] = "value"
        with pytest.raises(ValueError, match="unknown"):
            parse_local_review_evidence(payload)

    @pytest.mark.parametrize("bad_version", [0, 2, "1", True, None])
    def test_parse_rejects_invalid_schema_version(self, bad_version: Any) -> None:
        payload = _make_evidence().to_dict()
        payload["schema_version"] = bad_version
        with pytest.raises(ValueError, match="schema_version"):
            parse_local_review_evidence(payload)

    @pytest.mark.parametrize("bad_backend", ["github-app", "auto", "", "local", 123])
    def test_rejects_invalid_backend(self, bad_backend: Any) -> None:
        with pytest.raises(ValueError, match="backend"):
            _make_evidence(backend=bad_backend)

    @pytest.mark.parametrize("bad_sha", ["abc123", "A" * 40, "g" * 40, "a" * 39, 123])
    def test_rejects_invalid_shas(self, bad_sha: Any) -> None:
        with pytest.raises(ValueError, match="base_sha"):
            _make_evidence(base_sha=bad_sha)
        with pytest.raises(ValueError, match="reviewed_head_sha"):
            _make_evidence(reviewed_head_sha=bad_sha)

    @pytest.mark.parametrize(
        "bad_digest", ["abc", "A" * 64, "z" * 64, "0" * 63, "0" * 65, 123]
    )
    def test_rejects_invalid_diff_digest(self, bad_digest: Any) -> None:
        with pytest.raises(ValueError, match="diff_digest"):
            _make_evidence(diff_digest=bad_digest)

    @pytest.mark.parametrize("bad_round", [0, -1, 6, True, "1"])
    def test_rejects_invalid_round(self, bad_round: Any) -> None:
        with pytest.raises(ValueError, match="round"):
            _make_evidence(round_num=bad_round)

    @pytest.mark.parametrize("bad_pr", [0, -5, True, "1947"])
    def test_rejects_invalid_pr_number(self, bad_pr: Any) -> None:
        with pytest.raises(ValueError, match="pr_number"):
            _make_evidence(pr_number=bad_pr)

    @pytest.mark.parametrize(
        "bad_repo",
        ["", "noslash", "a/b/c", "/repo", "owner/", "owner/repo?x=1", "owner/repo#1"],
    )
    def test_rejects_invalid_repository(self, bad_repo: Any) -> None:
        with pytest.raises(ValueError, match="repository"):
            _make_evidence(repository=bad_repo)

    @pytest.mark.parametrize(
        ("started", "completed"),
        [
            ("not-a-timestamp", COMPLETED_AT),
            (STARTED_AT, "not-a-timestamp"),
            ("2026-11-29T10:00:00", COMPLETED_AT),
            (STARTED_AT, "2026-11-29T10:01:00"),
            (COMPLETED_AT, STARTED_AT),
        ],
    )
    def test_rejects_invalid_timestamps(self, started: str, completed: str) -> None:
        with pytest.raises(ValueError):
            _make_evidence(started_at=started, completed_at=completed)

    def test_rejects_duplicate_finding_source_ids(self) -> None:
        with pytest.raises(ValueError, match="duplicate"):
            _make_evidence(
                findings=[
                    LocalReviewFinding("local_finding:1", "a.py:1", "first"),
                    LocalReviewFinding(" local_finding:1 ", "a.py:2", "second"),
                ]
            )

    @pytest.mark.parametrize(
        "bad_finding",
        [
            "not-a-dict",
            {"location": "a.py:1", "body": "missing source"},
            {"source": " ", "location": "a.py:1", "body": "empty source"},
            {"source": "local_finding:1", "location": "", "body": "empty loc"},
            {"source": "local_finding:1", "location": "a.py:1", "body": "  "},
            {
                "source": "local_finding:1",
                "location": "a.py:1",
                "body": "ok",
                "severity": "",
            },
            {
                "source": "local_finding:1",
                "location": "a.py:1",
                "body": "ok",
                "extra": "nope",
            },
        ],
    )
    def test_rejects_invalid_finding_entries(self, bad_finding: Any) -> None:
        with pytest.raises(ValueError):
            _make_evidence(findings=[bad_finding])

    @pytest.mark.parametrize(
        "bad_meta",
        [
            "not-a-dict",
            [],
            {1: "non-str-key"},
            {"nested": [{1: "bad"}]},
            {"nested": ({1: "bad"},)},
            {"x": object()},
        ],
    )
    def test_rejects_invalid_reviewer_meta(self, bad_meta: Any) -> None:
        with pytest.raises(ValueError, match="reviewer_meta"):
            _make_evidence(reviewer_meta=bad_meta)

    @pytest.mark.parametrize("bad_findings", ["not-a-list", b"bytes", 123, {"a": 1}])
    def test_rejects_non_sequence_findings(self, bad_findings: Any) -> None:
        with pytest.raises(ValueError, match="findings"):
            _make_evidence(findings=bad_findings)

    def test_rejects_empty_reviewer(self) -> None:
        with pytest.raises(ValueError, match="reviewer"):
            _make_evidence(reviewer="   ")

    @pytest.mark.parametrize(
        ("field", "mutated_value"),
        [
            ("reviewed_head_sha", "c" * 40),
            ("diff_digest", "d" * 64),
            ("backend", "subagent"),
            ("round", 2),
            ("reviewer", "claude"),
            ("reviewer_meta", {"command": ["tampered"]}),
            ("evidence_digest", "0" * 64),
        ],
    )
    def test_parse_detects_tampering_via_evidence_digest(
        self, field: str, mutated_value: Any
    ) -> None:
        payload = copy.deepcopy(_make_evidence().to_dict())
        payload[field] = mutated_value
        with pytest.raises(ValueError, match="evidence_digest"):
            parse_local_review_evidence(payload)

    def test_parse_detects_finding_body_tampering(self) -> None:
        payload = copy.deepcopy(_make_evidence().to_dict())
        payload["findings"][0]["body"] = "Tampered finding text."
        with pytest.raises(ValueError, match="evidence_digest"):
            parse_local_review_evidence(payload)


class TestToReviewAcquisitionResult:
    def test_integrates_with_validate_coverage_for_findings(self) -> None:
        evidence = _make_evidence(
            backend="local-cli",
            round_num=2,
            findings=[
                LocalReviewFinding(
                    "local_finding:1", "a.py:10", "First bug", severity="high"
                ),
                LocalReviewFinding("subagent-plain-id", "b.py:20", "Second bug"),
                LocalReviewFinding(":leading-colon", "c.py:30", "Third bug"),
            ],
        )
        result = to_review_acquisition_result(evidence)
        assert result["acquisition_status"] == "acquired"
        assert result["round"] == 2
        assert result["reviewed_head_sha"] == HEAD_SHA
        assert result["review_target_sha"] == HEAD_SHA
        assert result["review_target_sha_source"] == "local_cli_diff"
        assert result["review_items"][0]["severity"] == "high"
        assert result["completeness"] == {
            "review_items": "complete",
            "inline_comments": "complete",
        }

        full_judgments = parse_judgments(
            _judgment_doc(
                [
                    {
                        "source": "local_finding:1",
                        "location": "a.py:10",
                        "judgment": "adopt",
                        "status": "resolved",
                        "basis": "valid defect",
                        "evidence": "fixed in commit",
                    },
                    {
                        "source": "subagent-plain-id",
                        "location": "b.py:20",
                        "judgment": "decline",
                        "status": "declined",
                        "basis": "out of scope",
                        "evidence": "per AC",
                    },
                    {
                        "source": ":leading-colon",
                        "location": "c.py:30",
                        "judgment": "already_addressed",
                        "status": "resolved",
                        "basis": "already handled",
                        "evidence": "existing test",
                    },
                ],
                round_num=2,
            )
        )
        validate_coverage(full_judgments, result)

        partial_judgments = parse_judgments(
            _judgment_doc(
                [
                    {
                        "source": "local_finding:1",
                        "location": "a.py:10",
                        "judgment": "adopt",
                        "status": "resolved",
                        "basis": "valid defect",
                        "evidence": "fixed in commit",
                    }
                ],
                round_num=2,
            )
        )
        with pytest.raises(ValueError, match="subagent-plain-id"):
            validate_coverage(partial_judgments, result)

        wrong_round = parse_judgments(
            _judgment_doc(full_judgments["findings"], round_num=1)
        )
        with pytest.raises(ValueError, match="round"):
            validate_coverage(wrong_round, result)

    def test_integrates_with_validate_coverage_for_zero_findings(self) -> None:
        evidence = _make_evidence(backend="subagent", findings=[])
        result = to_review_acquisition_result(evidence)
        assert result["review_target_sha_source"] == "subagent_diff"
        assert result["review_items"] == []
        assert result["inline_comments"] == []
        validate_coverage(parse_judgments(_judgment_doc([], round_num=1)), result)


class TestReviewBackendConfigSchema:
    def test_valid_review_backends_constant(self) -> None:
        assert VALID_REVIEW_BACKENDS == frozenset(
            {"github-app", "local-cli", "subagent", "auto"}
        )

    @pytest.mark.parametrize("backend", sorted(VALID_REVIEW_BACKENDS))
    def test_accepts_hyphen_and_underscore_keys(self, backend: str) -> None:
        validated_hyphen = validate_toml_config({"review-backend": backend})
        assert validated_hyphen["review_backend"] == backend
        assert validated_hyphen["review-backend"] == backend

        validated_underscore = validate_toml_config({"review_backend": backend})
        assert validated_underscore["review_backend"] == backend

    @pytest.mark.parametrize("bad_value", ["invalid", "", "local", 123, True, None])
    def test_rejects_invalid_review_backend(self, bad_value: Any) -> None:
        with pytest.raises(ConfigError, match="review-backend"):
            validate_toml_config({"review-backend": bad_value})
        with pytest.raises(ConfigError, match="review_backend"):
            validate_toml_config({"review_backend": bad_value})
