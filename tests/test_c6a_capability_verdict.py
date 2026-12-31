"""Verdict evaluation tests for C6a-3 (#2654) CAP-01..CAP-12 records."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import pytest

CapabilityStatus = Literal["SUPPORTED", "CONDITIONAL", "UNSUPPORTED", "SKIPPED"]
EnvironmentKind = Literal["target", "isolated"]
Verdict = Literal["SUPPORTED", "CONDITIONAL", "UNSUPPORTED"]

EXPECTED_CAP_IDS: tuple[str, ...] = tuple(f"CAP-{i:02d}" for i in range(1, 13))
_CAP_ROW_RE = re.compile(r"^\|\s*(CAP-\d{2})\s*\|")
_BACKTICK_VERDICT_RE = re.compile(r"`(SUPPORTED|CONDITIONAL|UNSUPPORTED|SKIPPED)`")
_C6A3_TARGET_HEADING = "### 7.2 対象環境 CAP-01〜CAP-12 再判定結果表"
_C6A3_PROBE_V2_HEADING = (
    "#### 7.3.1 `Saltmu/orchestune-c6a-probe-v2`（ruleset `30659167`）"
    "実測結果（Issue #2675）"
)
_REPO_ROOT = Path(__file__).resolve().parents[1]
_FEASIBILITY_DOC = _REPO_ROOT / "docs" / "plans" / "c6a-merge-queue-feasibility-2620.md"


@dataclass(frozen=True)
class CapabilityRecord:
    """Single CAP verification record tied to one explicit environment."""

    cap_id: str
    environment_kind: EnvironmentKind
    environment_id: str
    executed_at: str
    actor_role: str
    candidate_ref: str
    evidence_generation: str
    expected: str
    actual: str
    reference: str
    status: CapabilityStatus


def _parse_cap_table_from_heading(
    markdown: str, heading: str
) -> list[CapabilityRecord]:
    """Parse CAP-01..CAP-12 rows from a specific subsection until the next heading."""
    if heading not in markdown:
        raise ValueError(f"missing section heading: {heading}")
    section = markdown.split(heading, maxsplit=1)[1]
    records: list[CapabilityRecord] = []
    for raw_line in section.splitlines():
        line = raw_line.strip()
        if line.startswith("#"):
            break
        if not _CAP_ROW_RE.match(line):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) != 10:
            raise ValueError(
                f"expected 10 columns in CAP row, got {len(cells)}: {line}"
            )
        (
            cap_id,
            env_cell,
            executed_at,
            actor_role,
            candidate_ref,
            gen,
            expected,
            actual,
            reference,
            status_cell,
        ) = cells
        env_match = re.match(r"^(target|isolated)\s*:\s*(.+)$", env_cell)
        if not env_match:
            raise ValueError(
                f"environment cell must start with 'target:' or 'isolated:': {env_cell!r}"
            )
        env_kind_raw, env_id = env_match.groups()
        status_match = _BACKTICK_VERDICT_RE.search(status_cell)
        if not status_match:
            raise ValueError(f"status cell missing backtick verdict: {status_cell!r}")
        env_kind: EnvironmentKind = "target" if env_kind_raw == "target" else "isolated"
        status_raw = status_match.group(1)
        status: CapabilityStatus
        if status_raw == "SUPPORTED":
            status = "SUPPORTED"
        elif status_raw == "CONDITIONAL":
            status = "CONDITIONAL"
        elif status_raw == "UNSUPPORTED":
            status = "UNSUPPORTED"
        else:
            status = "SKIPPED"
        records.append(
            CapabilityRecord(
                cap_id=cap_id,
                environment_kind=env_kind,
                environment_id=env_id.strip(),
                executed_at=executed_at,
                actor_role=actor_role,
                candidate_ref=candidate_ref,
                evidence_generation=gen,
                expected=expected,
                actual=actual,
                reference=reference,
                status=status,
            )
        )
    return records


def parse_c6a3_reverification_table(markdown: str) -> list[CapabilityRecord]:
    """Parse CAP-01..CAP-12 rows from the C6a-3 §7.2 target table."""
    return _parse_cap_table_from_heading(markdown, _C6A3_TARGET_HEADING)


def parse_c6a3_probe_v2_table(markdown: str) -> list[CapabilityRecord]:
    """Parse CAP-01..CAP-12 rows from the isolated probe-v2 §7.3.1 table."""
    return _parse_cap_table_from_heading(markdown, _C6A3_PROBE_V2_HEADING)


def evaluate_c6a_verdict(
    records: list[CapabilityRecord],
    *,
    expected_environment_kind: EnvironmentKind = "target",
    expected_environment_id: str | None = None,
) -> Verdict:
    """Evaluate overall C6a verdict from CAP-01..CAP-12 records.

    Rejects missing IDs, duplicates, skipped entries, and cross-environment mixing.
    Returns:
    - ``UNSUPPORTED`` if any capability is ``UNSUPPORTED``
    - ``CONDITIONAL`` if any capability is ``CONDITIONAL`` or not proven on target
    - ``SUPPORTED`` only when every CAP-01..CAP-12 is ``SUPPORTED`` on the target
    """
    if not records:
        raise ValueError("capability records must not be empty")

    seen: set[str] = set()
    duplicates: list[str] = []
    for rec in records:
        if rec.cap_id in seen:
            duplicates.append(rec.cap_id)
        seen.add(rec.cap_id)
    if duplicates:
        raise ValueError(f"duplicate CAP IDs: {sorted(set(duplicates))}")

    expected_set = set(EXPECTED_CAP_IDS)
    missing = sorted(expected_set - seen)
    unexpected = sorted(seen - expected_set)
    if missing:
        raise ValueError(f"missing CAP IDs: {missing}")
    if unexpected:
        raise ValueError(f"unexpected CAP IDs: {unexpected}")

    skipped = sorted(rec.cap_id for rec in records if rec.status == "SKIPPED")
    if skipped:
        raise ValueError(f"skipped CAP records are rejected: {skipped}")

    env_kinds = {rec.environment_kind for rec in records}
    if len(env_kinds) > 1 or env_kinds != {expected_environment_kind}:
        raise ValueError(
            f"mixed or unexpected environment kinds: {sorted(env_kinds)} "
            f"(expected only {expected_environment_kind!r})"
        )

    if expected_environment_id is not None:
        mismatched = sorted(
            rec.cap_id
            for rec in records
            if rec.environment_id != expected_environment_id
        )
        if mismatched:
            raise ValueError(
                f"mixed environment IDs for {mismatched} "
                f"(expected {expected_environment_id!r})"
            )
    env_ids = {rec.environment_id for rec in records}
    if len(env_ids) > 1:
        raise ValueError(f"mixed environment IDs: {sorted(env_ids)}")

    if any(rec.status == "UNSUPPORTED" for rec in records):
        return "UNSUPPORTED"
    if any(rec.status == "CONDITIONAL" for rec in records):
        return "CONDITIONAL"
    return "SUPPORTED"


def _make_records(
    *,
    env_kind: EnvironmentKind = "target",
    env_id: str = "Saltmu/orchestune#ruleset-18755948",
    overrides: dict[str, tuple[CapabilityStatus, EnvironmentKind | None, str | None]]
    | None = None,
) -> list[CapabilityRecord]:
    overrides = overrides or {}
    records: list[CapabilityRecord] = []
    for cap_id in EXPECTED_CAP_IDS:
        status, ov_kind, ov_id = overrides.get(cap_id, ("SUPPORTED", None, None))
        records.append(
            CapabilityRecord(
                cap_id=cap_id,
                environment_kind=ov_kind or env_kind,
                environment_id=ov_id or env_id,
                executed_at="2026-12-27T09:00:00Z",
                actor_role="repo-owner",
                candidate_ref="base=aaa/head=bbb",
                evidence_generation="G1",
                expected="pass",
                actual="pass" if status == "SUPPORTED" else status.lower(),
                reference="probe-log",
                status=status,
            )
        )
    return records


class TestC6aCapabilityVerdict:
    def test_cap05_only_unverified_keeps_overall_conditional(self) -> None:
        records = _make_records(overrides={"CAP-05": ("CONDITIONAL", None, None)})
        assert (
            evaluate_c6a_verdict(records, expected_environment_kind="target")
            == "CONDITIONAL"
        )

    def test_all_target_supported_returns_supported(self) -> None:
        records = _make_records()
        assert (
            evaluate_c6a_verdict(
                records,
                expected_environment_kind="target",
                expected_environment_id="Saltmu/orchestune#ruleset-18755948",
            )
            == "SUPPORTED"
        )

    def test_any_unsupported_overrides_conditional(self) -> None:
        records = _make_records(
            overrides={
                "CAP-05": ("CONDITIONAL", None, None),
                "CAP-09": ("UNSUPPORTED", None, None),
            }
        )
        assert (
            evaluate_c6a_verdict(records, expected_environment_kind="target")
            == "UNSUPPORTED"
        )

    def test_rejects_missing_capability(self) -> None:
        records = [r for r in _make_records() if r.cap_id != "CAP-05"]
        with pytest.raises(ValueError, match="missing CAP IDs.*CAP-05"):
            evaluate_c6a_verdict(records)

    def test_rejects_duplicate_capability(self) -> None:
        records = _make_records()
        records.append(records[0])
        with pytest.raises(ValueError, match="duplicate CAP IDs.*CAP-01"):
            evaluate_c6a_verdict(records)

    def test_rejects_unexpected_capability(self) -> None:
        records = _make_records()
        records.append(
            CapabilityRecord(
                cap_id="CAP-99",
                environment_kind="target",
                environment_id="Saltmu/orchestune#ruleset-18755948",
                executed_at="2026-12-27T09:00:00Z",
                actor_role="repo-owner",
                candidate_ref="base=aaa/head=bbb",
                evidence_generation="G1",
                expected="pass",
                actual="pass",
                reference="probe-log",
                status="SUPPORTED",
            )
        )
        with pytest.raises(ValueError, match="unexpected CAP IDs.*CAP-99"):
            evaluate_c6a_verdict(records)

    def test_rejects_skipped_capability(self) -> None:
        records = _make_records(overrides={"CAP-05": ("SKIPPED", None, None)})
        with pytest.raises(ValueError, match="skipped CAP records.*CAP-05"):
            evaluate_c6a_verdict(records)

    def test_rejects_mixing_isolated_and_target_environments(self) -> None:
        records = _make_records(
            overrides={
                "CAP-03": (
                    "SUPPORTED",
                    "isolated",
                    "Saltmu/orchestune-c6a-probe#30191841",
                ),
            }
        )
        with pytest.raises(ValueError, match="mixed or unexpected environment kinds"):
            evaluate_c6a_verdict(records, expected_environment_kind="target")

    def test_rejects_isolated_only_results_for_target_verdict(self) -> None:
        records = _make_records(
            env_kind="isolated",
            env_id="Saltmu/orchestune-c6a-probe#30191841",
        )
        with pytest.raises(ValueError, match="mixed or unexpected environment kinds"):
            evaluate_c6a_verdict(records, expected_environment_kind="target")

    def test_rejects_mixed_environment_ids_without_expected_id(self) -> None:
        records = _make_records(
            overrides={
                "CAP-06": (
                    "SUPPORTED",
                    "target",
                    "Saltmu/orchestune#ruleset-99999999",
                ),
            }
        )
        with pytest.raises(ValueError, match="mixed environment IDs"):
            evaluate_c6a_verdict(records, expected_environment_kind="target")

    def test_rejects_mixed_environment_ids_within_same_kind(self) -> None:
        records = _make_records(
            overrides={
                "CAP-06": ("SUPPORTED", "target", "Saltmu/orchestune#ruleset-99999999"),
            }
        )
        with pytest.raises(ValueError, match="mixed environment IDs.*CAP-06"):
            evaluate_c6a_verdict(
                records,
                expected_environment_kind="target",
                expected_environment_id="Saltmu/orchestune#ruleset-18755948",
            )


class TestFeasibilityDocumentVerdict:
    def test_feasibility_doc_has_complete_c6a3_table_and_stays_conditional(
        self,
    ) -> None:
        markdown = _FEASIBILITY_DOC.read_text(encoding="utf-8")
        records = parse_c6a3_reverification_table(markdown)
        assert [r.cap_id for r in records] == list(EXPECTED_CAP_IDS)
        assert all(r.environment_kind == "target" for r in records)
        # Re-verification table separates report completion from C6b launch approval.
        assert "判定報告の完成" in markdown
        assert "C6b 着手許可" in markdown
        assert "未許可" in markdown
        # Live target environment is missing required_status_checks and CAP-05 proof,
        # so the checked-in document MUST evaluate to CONDITIONAL (never SUPPORTED).
        verdict = evaluate_c6a_verdict(
            records,
            expected_environment_kind="target",
            expected_environment_id="Saltmu/orchestune#ruleset-18755948",
        )
        assert verdict == "CONDITIONAL"
        cap05 = next(r for r in records if r.cap_id == "CAP-05")
        assert cap05.status == "CONDITIONAL"

    def test_feasibility_doc_records_probe_v2_separately_from_target(self) -> None:
        markdown = _FEASIBILITY_DOC.read_text(encoding="utf-8")
        probe_records = parse_c6a3_probe_v2_table(markdown)
        assert [r.cap_id for r in probe_records] == list(EXPECTED_CAP_IDS)
        assert all(r.environment_kind == "isolated" for r in probe_records)
        verdict = evaluate_c6a_verdict(
            probe_records,
            expected_environment_kind="isolated",
            expected_environment_id="Saltmu/orchestune-c6a-probe-v2#30659167",
        )
        # CAP-05 remains CONDITIONAL because GitHub rulesets cannot detect an
        # external G1->G2 change before the status check is updated.
        assert verdict == "CONDITIONAL"
        cap05 = next(r for r in probe_records if r.cap_id == "CAP-05")
        assert cap05.status == "CONDITIONAL"

    def test_feasibility_doc_records_cap05_race_hold_and_resumption_conditions(
        self,
    ) -> None:
        markdown = _FEASIBILITY_DOC.read_text(encoding="utf-8")
        assert (
            "### 7.6 CAP-05 競合窓の検証結果と保留・再開条件（Issue #2709）" in markdown
        )
        assert "pre_send_reread_only" in markdown
        assert "evidence_generation_not_commit_bound" in markdown
        assert "再開条件" in markdown
        assert "CONDITIONAL" in markdown
