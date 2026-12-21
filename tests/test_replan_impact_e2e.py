"""End-to-end evaluation tests for replan impact scenarios (#2539, #2588)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml

from orchestune.dag.models import SubTask
from orchestune.issue_parsing import embed_decomposition_plan_in_parent_body
from orchestune.models import PrRecord
from orchestune.provisioning.rendering import (
    build_subtask_issue_body,
    subtask_issue_title,
)
from orchestune.replan.apply import apply_replan, observe_replan_preview
from orchestune.replan.audit import replan_audit_marker
from orchestune.replan.impact_models import ClaimObservation, ImpactReport
from orchestune.replan.preview import ReplanPreview
from tests.test_replan_apply import PARENT, TEMPLATE, FakeReplanForge

pytestmark = pytest.mark.e2e

IMPACT_TEMPLATE = TEMPLATE.replace("\n```yaml\n", "\n## Footprint\n```yaml\n")
_BEFORE_REQS = "## 受入条件\n- Excel import works\n"
_AFTER_ADD_REQS = "## 受入条件\n- Excel import works\n- CSV import works\n"
_AFTER_MOD_REQS = "## 受入条件\n- Shared schema v2 required\n"


class ScenarioForge(FakeReplanForge):
    """Fake Forge with distinct open/merged PR responses and write tracking."""

    def __init__(self) -> None:
        super().__init__()
        self.prs: list[PrRecord] = []

    def list_prs(self, state: str = "open", **_: object) -> list[PrRecord]:
        return [pr for pr in self.prs if pr.state.lower() == state.lower()]


class StaticClaimReader:
    """In-memory ClaimReader returning configured active claims."""

    def __init__(self, claims: Sequence[ClaimObservation] = ()) -> None:
        self.claims = tuple(claims)

    def read_claims(
        self, issue_numbers: tuple[int, ...]
    ) -> tuple[ClaimObservation, ...]:
        targets = set(issue_numbers)
        return tuple(c for c in self.claims if c.issue_number in targets)


@dataclass(frozen=True)
class ScenarioEnv:
    forge: ScenarioForge
    plan_path: Path
    template_path: Path
    before_path: Path
    claim_reader: StaticClaimReader


@dataclass(frozen=True)
class ExpectedOutcome:
    classifications: dict[str, str]
    revalidate_ids: frozenset[str]
    hold_ids: frozenset[str]
    create_ids: frozenset[str]
    retire_numbers: frozenset[int]


def _task(
    sid: str,
    desc: str,
    *,
    deps: tuple[str, ...] = (),
    ac: str = "works",
    num: int | None = None,
    shared_contract: str | None = None,
    writes_shared_contract: bool = False,
) -> SubTask:
    return SubTask(
        id=sid,
        description=desc,
        footprint=(f"orchestune/{sid}.py",),
        symbols=(f"{sid}.run",),
        depends_on=deps,
        risk=False,
        risk_reasons=(),
        priority="medium",
        overview=f"Overview {sid}",
        acceptance_criteria=(ac,),
        proposed_changes=(f"Impl {sid}",),
        verification_plan=(f"pytest {sid}",),
        issue_number=num,
        shared_contract=shared_contract,
        writes_shared_contract=writes_shared_contract,
    )


def _manifest_for(subtasks: Sequence[SubTask], title: str) -> dict[str, Any]:
    return {
        "plan_format": "manifest-v1",
        "title": title,
        "parent_issue_number": PARENT,
        "parent_issue_source": "adopted",
        "subtasks": [
            {
                "id": s.id,
                "description": s.description,
                "depends_on": list(s.depends_on),
                "priority": s.priority,
                "risk": False,
                "execution_profile": None,
                "shared_contract": s.shared_contract,
                "writes_shared_contract": s.writes_shared_contract,
                "issue_number": s.issue_number,
            }
            for s in subtasks
        ],
    }


def _plan_markdown(subtasks: Sequence[SubTask], title: str) -> str:
    entries = [
        {
            "id": s.id,
            "description": s.description,
            "priority": s.priority,
            "overview": s.overview,
            "proposed_changes": list(s.proposed_changes),
            "acceptance_criteria": list(s.acceptance_criteria),
            "verification_plan": list(s.verification_plan),
            "footprint": list(s.footprint),
            "symbols": list(s.symbols),
            "depends_on": list(s.depends_on),
            "shared_contract": s.shared_contract,
            "writes_shared_contract": s.writes_shared_contract,
            "issue_number": None,
        }
        for s in subtasks
    ]
    fm = {
        "title": title,
        "parent_issue_number": PARENT,
        "parent_issue_source": "adopted",
        "subtasks": entries,
    }
    return f"---\n{yaml.safe_dump(fm, sort_keys=False)}---\n\n# {title}\n"


def _pr(
    number: int,
    issue_number: int,
    state: str,
    changed_file: str,
    *,
    head_sha: str = "",
    merge_commit_oid: str = "",
) -> PrRecord:
    return PrRecord(
        number=number,
        title=f"PR #{number} for #{issue_number}",
        body=f"Closes #{issue_number}",
        state=state,
        head_ref=f"task/issue-{issue_number}",
        base_ref="main",
        merge_commit_oid=merge_commit_oid,
        head_sha=head_sha,
        changed_files=(changed_file,),
    )


def _claim(issue_number: int, claim_id: str) -> ClaimObservation:
    return ClaimObservation(
        issue_number=issue_number,
        source="run_state",
        claim_id=claim_id,
        owner_id=f"interactive:{claim_id}",
        stage="active",
        lease_generation=1,
    )


def _build_env(
    tmp_path: Path,
    *,
    old_tasks: Sequence[SubTask],
    new_tasks: Sequence[SubTask],
    issue_states: dict[int, tuple[str, list[str]]],
    before_reqs: str,
    after_reqs: str,
    prs: Sequence[PrRecord] = (),
    claims: Sequence[ClaimObservation] = (),
    new_title: str = "Updated plan",
) -> ScenarioEnv:
    tmp_path.mkdir(parents=True, exist_ok=True)
    template_path = tmp_path / "issue_template.md"
    template_path.write_text(IMPACT_TEMPLATE, encoding="utf-8")
    old_manifest = _manifest_for(old_tasks, "Initial plan")
    before_path = tmp_path / "parent-before.md"
    before_path.write_text(
        embed_decomposition_plan_in_parent_body(before_reqs, old_manifest),
        encoding="utf-8",
    )
    forge = ScenarioForge()
    forge.prs = list(prs)
    forge.issues = {
        PARENT: {
            "title": "[EPIC] Parent",
            "body": embed_decomposition_plan_in_parent_body(after_reqs, old_manifest),
            "labels": [],
            "state": "OPEN",
        }
    }
    forge.parents = {s.issue_number: PARENT for s in old_tasks if s.issue_number}
    for task in old_tasks:
        assert task.issue_number is not None
        state, labels = issue_states[task.issue_number]
        forge.issues[task.issue_number] = {
            "title": subtask_issue_title(task),
            "body": build_subtask_issue_body(task, IMPACT_TEMPLATE, tmp_path, PARENT),
            "labels": list(labels),
            "state": state,
        }
    plan_path = tmp_path / "decomposition_plan.md"
    plan_path.write_text(_plan_markdown(new_tasks, new_title), encoding="utf-8")
    return ScenarioEnv(
        forge, plan_path, template_path, before_path, StaticClaimReader(claims)
    )


def _observe(env: ScenarioEnv) -> tuple[ImpactReport, ReplanPreview]:
    _, _, _, preview = observe_replan_preview(
        env.forge,
        env.plan_path,
        parent_issue_number=PARENT,
        template_path=env.template_path,
        repo_root=env.plan_path.parent,
        before_parent_path=env.before_path,
        claim_reader=env.claim_reader,
    )
    assert preview.impact_report is not None
    return preview.impact_report, preview


def _assert_evaluation(
    report: ImpactReport, preview: ReplanPreview, expected: ExpectedOutcome
) -> None:
    actual_cls = {
        str(item.new_id or item.old_id): item.classification.value
        for item in report.items
    }
    actual_reval = frozenset(
        str(item.new_id or item.old_id)
        for item in report.items
        if item.revalidate_targets
    )
    actual_holds = frozenset(
        d.subject for d in preview.decisions if d.action == "manual-review"
    )
    actual_creates = frozenset(
        d.subject for d in preview.decisions if d.action == "create"
    )
    actual_retires = frozenset(
        d.issue_number
        for d in preview.decisions
        if d.action == "retire" and d.issue_number is not None
    )
    missed = {
        sid: (exp, actual_cls.get(sid))
        for sid, exp in expected.classifications.items()
        if exp in {"modify", "retire_candidate", "needs_review"}
        and actual_cls.get(sid) != exp
    }
    for sid in expected.revalidate_ids - actual_reval:
        missed[sid] = ("revalidate", "missing_revalidate")
    unnecessary = {
        sid: (exp, actual_cls.get(sid))
        for sid, exp in expected.classifications.items()
        if exp == "keep"
        and (actual_cls.get(sid) in {"add", "modify"} or sid in actual_creates)
    }
    assert len(missed) == 0, f"missed impact items: {missed}"
    assert len(unnecessary) == 0, f"unnecessary reimplementation: {unnecessary}"
    assert actual_cls == expected.classifications
    assert actual_reval == expected.revalidate_ids
    assert actual_holds == expected.hold_ids
    assert actual_creates == expected.create_ids
    assert actual_retires == expected.retire_numbers


def _addition_env(
    tmp_path: Path,
    *,
    excel_depends_on_common: bool = False,
    extra_prs: Sequence[PrRecord] = (),
    extra_claims: Sequence[ClaimObservation] = (),
) -> ScenarioEnv:
    excel_deps = ("common-if",) if excel_depends_on_common else ()
    old_tasks = [
        _task(
            "excel-parser",
            "Excel parser",
            deps=excel_deps,
            ac="Excel parsed",
            num=10,
            shared_contract="import-api",
        ),
        _task(
            "common-if",
            "Common import interface",
            ac="Single format IF",
            num=11,
            shared_contract="import-api",
            writes_shared_contract=True,
        ),
        _task(
            "integration-test",
            "Import integration test",
            deps=("excel-parser", "common-if"),
            ac="Excel integration passes",
            num=12,
        ),
        _task("export-report", "Export report", ac="Export works", num=13),
    ]
    new_tasks = [
        _task(
            "excel-parser",
            "Excel parser",
            deps=excel_deps,
            ac="Excel parsed",
            shared_contract="import-api",
        ),
        _task(
            "common-if",
            "Common import interface",
            ac="Multi format IF (Excel+CSV)",
            shared_contract="import-api",
            writes_shared_contract=True,
        ),
        _task(
            "csv-parser",
            "CSV parser",
            ac="CSV parsed",
            shared_contract="import-api",
        ),
        _task(
            "integration-test",
            "Import integration test",
            deps=("excel-parser", "common-if", "csv-parser"),
            ac="Excel and CSV integration pass",
        ),
        _task("export-report", "Export report", ac="Export works"),
    ]
    prs = [
        _pr(
            501,
            10,
            "merged",
            "orchestune/excel-parser.py",
            merge_commit_oid="abc501",
        ),
        _pr(
            502,
            13,
            "merged",
            "orchestune/export-report.py",
            merge_commit_oid="abc502",
        ),
        *extra_prs,
    ]
    states = {
        10: ("CLOSED", ["status:done"]),
        11: ("OPEN", ["status:queued"]),
        12: ("OPEN", ["status:queued"]),
        13: ("CLOSED", ["status:done"]),
    }
    return _build_env(
        tmp_path,
        old_tasks=old_tasks,
        new_tasks=new_tasks,
        issue_states=states,
        before_reqs=_BEFORE_REQS,
        after_reqs=_AFTER_ADD_REQS,
        prs=prs,
        claims=extra_claims,
    )


def _modification_env(
    tmp_path: Path, *, with_claim: bool, with_open_pr: bool
) -> ScenarioEnv:
    old_tasks = [
        _task(
            "contract-writer",
            "Contract writer",
            ac="Schema v1",
            num=10,
            shared_contract="schema-v2",
            writes_shared_contract=True,
        ),
        _task(
            "direct-consumer",
            "Direct consumer",
            deps=("contract-writer",),
            ac="Uses v1",
            num=11,
            shared_contract="schema-v2",
        ),
        _task(
            "transitive-consumer",
            "Transitive consumer",
            deps=("direct-consumer",),
            ac="Uses direct",
            num=12,
        ),
        _task("unrelated-done", "Unrelated done", ac="Done", num=13),
    ]
    new_tasks = [
        _task(
            "contract-writer",
            "Contract writer",
            ac="Schema v2",
            shared_contract="schema-v2",
            writes_shared_contract=True,
        ),
        _task(
            "direct-consumer",
            "Direct consumer",
            deps=("contract-writer",),
            ac="Uses v2",
            shared_contract="schema-v2",
        ),
        _task(
            "transitive-consumer",
            "Transitive consumer",
            deps=("direct-consumer",),
            ac="Uses direct",
        ),
        _task("unrelated-done", "Unrelated done", ac="Done"),
    ]
    prs = [
        _pr(
            601,
            13,
            "merged",
            "orchestune/unrelated-done.py",
            merge_commit_oid="abc601",
        )
    ]
    if with_open_pr:
        prs.append(
            _pr(602, 11, "open", "orchestune/direct-consumer.py", head_sha="deadbeef")
        )
    claims = [_claim(11, "claim-direct-11")] if with_claim else []
    states = {
        10: ("OPEN", ["status:queued"]),
        11: ("OPEN", ["status:in-progress" if with_claim else "status:queued"]),
        12: ("OPEN", ["status:queued"]),
        13: ("CLOSED", ["status:done"]),
    }
    return _build_env(
        tmp_path,
        old_tasks=old_tasks,
        new_tasks=new_tasks,
        issue_states=states,
        before_reqs=_BEFORE_REQS,
        after_reqs=_AFTER_MOD_REQS,
        prs=prs,
        claims=claims,
    )


def _withdrawal_env(tmp_path: Path, *, keep_protected: bool) -> ScenarioEnv:
    old_tasks = [
        _task("unstarted-drop", "Unstarted drop", ac="Drop A", num=10),
        _task("in-progress-drop", "In-progress drop", ac="Drop B", num=11),
        _task("merged-drop", "Merged drop", ac="Drop C", num=12),
        _task("keep-core", "Keep core", ac="Core stays", num=13),
    ]
    new_tasks = (
        [
            _task("in-progress-drop", "In-progress drop", ac="Drop B"),
            _task("merged-drop", "Merged drop", ac="Drop C"),
            _task("keep-core", "Keep core", ac="Core stays"),
        ]
        if keep_protected
        else [_task("keep-core", "Keep core", ac="Core stays")]
    )
    prs = [
        _pr(701, 12, "merged", "orchestune/merged-drop.py", merge_commit_oid="abc701")
    ]
    states = {
        10: ("OPEN", ["status:queued"]),
        11: ("OPEN", ["status:in-progress"]),
        12: ("CLOSED", ["status:done"]),
        13: ("OPEN", ["status:queued"]),
    }
    return _build_env(
        tmp_path,
        old_tasks=old_tasks,
        new_tasks=new_tasks,
        issue_states=states,
        before_reqs=_BEFORE_REQS,
        after_reqs="## 受入条件\n- Reduced scope\n",
        prs=prs,
        claims=[_claim(11, "claim-11")],
    )


def _apply_env(env: ScenarioEnv, token: str) -> Any:
    return apply_replan(
        env.plan_path,
        token,
        forge=env.forge,
        template_path=env.template_path,
        repo_root=env.plan_path.parent,
        before_parent_path=env.before_path,
        claim_reader=env.claim_reader,
    )


def test_addition_scenario_preserves_excel_and_revalidates_compatibility(
    tmp_path: Path,
) -> None:
    env = _addition_env(tmp_path)
    plan_bytes_before = env.plan_path.read_bytes()
    before_bytes = env.before_path.read_bytes()

    report, preview = _observe(env)
    assert env.forge.mutations == []
    assert env.plan_path.read_bytes() == plan_bytes_before
    assert env.before_path.read_bytes() == before_bytes

    _assert_evaluation(
        report,
        preview,
        ExpectedOutcome(
            classifications={
                "excel-parser": "keep",
                "common-if": "modify",
                "csv-parser": "add",
                "integration-test": "modify",
                "export-report": "keep",
            },
            revalidate_ids=frozenset(
                {"excel-parser", "common-if", "csv-parser", "integration-test"}
            ),
            hold_ids=frozenset(),
            create_ids=frozenset({"common-if", "csv-parser", "integration-test"}),
            retire_numbers=frozenset({11, 12}),
        ),
    )

    result = _apply_env(env, preview.preview_token)
    assert len(result.created_issue_numbers) == 3
    assert set(result.retired_issue_numbers) == {11, 12}
    assert set(result.reused_issue_numbers) == {10, 13}
    assert env.forge.issues[10]["state"] == "CLOSED"
    assert env.forge.issues[13]["state"] == "CLOSED"
    new_numbers = {
        sid: int(num)
        for sid, num in zip(
            ("common-if", "csv-parser", "integration-test"),
            result.created_issue_numbers,
            strict=True,
        )
    }
    assert env.forge.blockers[new_numbers["integration-test"]] == {
        10,
        new_numbers["common-if"],
        new_numbers["csv-parser"],
    }
    audit_body = env.forge.comments[PARENT][0]
    assert replan_audit_marker(result.plan_revision) in audit_body
    assert "#501" in audit_body
    assert "#10" in audit_body


def test_addition_holds_when_preserved_task_depends_on_modified_target(
    tmp_path: Path,
) -> None:
    env = _addition_env(tmp_path, excel_depends_on_common=True)
    plan_bytes_before = env.plan_path.read_bytes()
    _, preview = _observe(env)
    assert any(
        d.action == "manual-review" and d.subject == "excel-parser"
        for d in preview.decisions
    )
    with pytest.raises(ValueError, match="cannot be applied automatically"):
        _apply_env(env, preview.preview_token)
    assert env.forge.mutations == []
    assert env.plan_path.read_bytes() == plan_bytes_before


@pytest.mark.parametrize(
    ("case_name", "with_claim", "with_open_pr"),
    [
        ("claim_and_pr", True, True),
        ("claim_only", True, False),
        ("pr_only", False, True),
    ],
)
def test_modification_scenario_holds_protected_consumer_and_tracks_propagation(
    tmp_path: Path, case_name: str, with_claim: bool, with_open_pr: bool
) -> None:
    env = _modification_env(
        tmp_path / case_name, with_claim=with_claim, with_open_pr=with_open_pr
    )
    plan_bytes_before = env.plan_path.read_bytes()
    report, preview = _observe(env)
    assert env.forge.mutations == []

    _assert_evaluation(
        report,
        preview,
        ExpectedOutcome(
            classifications={
                "contract-writer": "modify",
                "direct-consumer": "needs_review",
                "transitive-consumer": "keep",
                "unrelated-done": "keep",
            },
            revalidate_ids=frozenset(
                {"contract-writer", "direct-consumer", "transitive-consumer"}
            ),
            # transitive-consumer is kept, but its dependency direct-consumer is
            # needs_review so preview also holds transitive-consumer for link review.
            hold_ids=frozenset({"direct-consumer", "transitive-consumer"}),
            create_ids=frozenset({"contract-writer"}),
            retire_numbers=frozenset({10}),
        ),
    )

    by_id = {str(i.new_id or i.old_id): i for i in report.items}
    assert by_id["transitive-consumer"].propagated_from_ids == ("contract-writer",)
    assert by_id["unrelated-done"].revalidate_targets == ()

    with pytest.raises(ValueError, match="cannot be applied automatically"):
        _apply_env(env, preview.preview_token)
    assert env.forge.mutations == []
    assert env.plan_path.read_bytes() == plan_bytes_before


def test_withdrawal_mixed_holds_all_writes_including_unstarted(tmp_path: Path) -> None:
    env = _withdrawal_env(tmp_path, keep_protected=False)
    plan_bytes_before = env.plan_path.read_bytes()
    report, preview = _observe(env)
    assert env.forge.mutations == []

    _assert_evaluation(
        report,
        preview,
        ExpectedOutcome(
            classifications={
                "unstarted-drop": "retire_candidate",
                "in-progress-drop": "needs_review",
                "merged-drop": "needs_review",
                "keep-core": "keep",
            },
            revalidate_ids=frozenset(),
            hold_ids=frozenset({"in-progress-drop", "merged-drop"}),
            create_ids=frozenset(),
            retire_numbers=frozenset({10}),
        ),
    )
    with pytest.raises(ValueError, match="cannot be applied automatically"):
        _apply_env(env, preview.preview_token)
    assert env.forge.mutations == []
    assert env.plan_path.read_bytes() == plan_bytes_before


def test_withdrawal_retires_only_unstarted_when_protected_tasks_are_kept(
    tmp_path: Path,
) -> None:
    env = _withdrawal_env(tmp_path, keep_protected=True)
    report, preview = _observe(env)
    _assert_evaluation(
        report,
        preview,
        ExpectedOutcome(
            classifications={
                "unstarted-drop": "retire_candidate",
                "in-progress-drop": "keep",
                "merged-drop": "keep",
                "keep-core": "keep",
            },
            revalidate_ids=frozenset(),
            hold_ids=frozenset(),
            create_ids=frozenset(),
            retire_numbers=frozenset({10}),
        ),
    )
    result = _apply_env(env, preview.preview_token)
    assert result.created_issue_numbers == ()
    assert result.retired_issue_numbers == (10,)
    assert set(result.reused_issue_numbers) == {11, 12, 13}
    assert env.forge.issues[10]["state"] == "CLOSED"
    assert env.forge.issues[11]["state"] == "OPEN"
    assert env.forge.issues[12]["state"] == "CLOSED"
    assert env.forge.issues[13]["state"] == "OPEN"


@pytest.mark.parametrize("drift_kind", ["parent_req", "generation", "claim", "pr_head"])
def test_stale_approval_token_is_rejected_on_single_dimension_drift(
    tmp_path: Path, drift_kind: str
) -> None:
    open_pr = _pr(
        599,
        12,
        "open",
        "orchestune/integration-test.py",
        head_sha="1111111",
    )
    env = _addition_env(
        tmp_path / drift_kind,
        extra_prs=[open_pr] if drift_kind == "pr_head" else (),
    )
    _, initial_preview = _observe(env)
    old_token = initial_preview.preview_token
    plan_bytes_before = env.plan_path.read_bytes()

    if drift_kind == "parent_req":
        env.forge.issues[PARENT]["body"] += "\n- Extra late requirement\n"
    elif drift_kind == "generation":
        env.plan_path.write_text(
            env.plan_path.read_text(encoding="utf-8").replace(
                "CSV parsed", "CSV parsed with BOM"
            ),
            encoding="utf-8",
        )
    elif drift_kind == "claim":
        env = ScenarioEnv(
            env.forge,
            env.plan_path,
            env.template_path,
            env.before_path,
            StaticClaimReader([_claim(11, "late-claim-11")]),
        )
    elif drift_kind == "pr_head":
        env.forge.prs = [
            _pr(599, 12, "open", "orchestune/integration-test.py", head_sha="2222222")
            if pr.number == 599
            else pr
            for pr in env.forge.prs
        ]

    expected_bytes = env.plan_path.read_bytes()
    if drift_kind != "generation":
        assert expected_bytes == plan_bytes_before
    with pytest.raises(ValueError, match="preview token"):
        _apply_env(env, old_token)
    assert env.forge.mutations == []
    assert env.plan_path.read_bytes() == expected_bytes


@pytest.mark.parametrize("fail_after", ["create:100", "close:11", "parent-body"])
def test_failure_injection_recovers_without_duplicates_and_idempotent_rerun(
    tmp_path: Path, fail_after: str
) -> None:
    env = _addition_env(tmp_path / fail_after.replace(":", "_"))
    _, initial_preview = _observe(env)
    old_token = initial_preview.preview_token
    env.forge.fail_after = fail_after

    with pytest.raises(RuntimeError, match="simulated crash"):
        _apply_env(env, old_token)

    _, fresh_preview = _observe(env)
    assert fresh_preview.preview_token != old_token
    mutations_before_reject = list(env.forge.mutations)
    with pytest.raises(ValueError, match="preview token"):
        _apply_env(env, old_token)
    assert env.forge.mutations == mutations_before_reject

    result = _apply_env(env, fresh_preview.preview_token)
    created = [num for num in env.forge.issues if 100 <= num < PARENT]
    assert len(created) == 3
    assert len(env.forge.comments[PARENT]) == 1
    audit = env.forge.comments[PARENT][0]
    assert replan_audit_marker(result.plan_revision) in audit
    assert "#501" in audit
    assert "#10" in audit
    assert "#11" in audit
    assert "#12" in audit

    mutations_after_success = list(env.forge.mutations)
    _, rerun_preview = _observe(env)
    _apply_env(env, rerun_preview.preview_token)
    assert env.forge.mutations == mutations_after_success
