"""Real Git merge orders for cross-EPIC golden cases G04–07, G27 and G37."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from orchestune.integrator.attempt_state import (
    PartialRecoveryAction,
)
from orchestune.integrator.merge_policy import (
    ConflictOrderAction,
    plan_cross_epic_integration_order,
)
from orchestune.integrator.steps import (
    PartialRecoveryTaskSpec,
    plan_partial_recovery_task,
)
from orchestune.read_dependencies.contracts import (
    ReadDirection,
    StaleVerdict,
)
from orchestune.read_dependencies.cross_epic_contracts import (
    EvidenceRecordId,
    EvidenceRecordKind,
    ValidationRecordRef,
    WWResolutionEvidence,
    compute_conflict_resources_digest,
)
from orchestune.read_dependencies.detection import (
    ConflictGraphV1,
    ConflictRelationKind,
    build_cross_epic_conflict_graph,
)
from orchestune.read_dependencies.git import WriteDiffKind, collect_write_set
from orchestune.read_dependencies.validation import (
    CandidateEvaluationState,
    VerificationEvidenceItem,
    VerificationKind,
    VerificationStatus,
)
from tests.e2e.test_cross_epic_integration import (
    EXPECTED_DIGEST,
    TARGET,
    _complete_check,
    _facts,
    _node,
)
from tests.stale_read_e2e_support import (
    PARENT_REF,
    StaleReadScenario,
    git,
)

pytestmark = pytest.mark.integration


def _run_py(cwd: Path, code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def _init_git_repo(root: Path) -> tuple[Path, Path]:
    remote = root / "origin.git"
    main_clone = root / "main"
    git(root, "init", "--bare", "-b", "main", str(remote))
    git(root, "init", "-b", "main", str(main_clone))
    git(main_clone, "config", "user.name", "C10 E2E")
    git(main_clone, "config", "user.email", "c10@example.invalid")
    git(main_clone, "remote", "add", "origin", str(remote))
    return remote, main_clone


def _clone(remote: Path, dest: Path) -> Path:
    git(remote.parent, "clone", str(remote), str(dest))
    git(dest, "config", "user.name", "C10 E2E")
    git(dest, "config", "user.email", "c10@example.invalid")
    return dest


def _git_graph(
    repo: Path, base: str, heads: dict[int, str], reads: dict[int, tuple[str, ...]]
) -> ConflictGraphV1:
    nodes = []
    for parent, head in heads.items():
        writes = collect_write_set(
            base, head, diff_kind=WriteDiffKind.IMPLEMENTATION, cwd=repo
        )
        nodes.append(
            replace(
                _node(parent, parent + 1, reads=reads.get(parent, ())),
                input_base_sha=base,
                head_sha=head,
                write_set=writes.to_write_set(),
            )
        )
    return build_cross_epic_conflict_graph(
        target=TARGET,
        comparison_main_sha=base,
        nodes=tuple(nodes),
        completeness=_complete_check(),
    )


def _verify_child(repo: Path, sha: str) -> None:
    assert git(repo, "rev-parse", "origin/epic-c") == sha
    git(repo, "merge-base", "--is-ancestor", sha, "HEAD")
    assert (
        _run_py(repo, "import unrelated; assert unrelated.ping() == 'pong'").returncode
        == 0
    )


def _check_recovery(
    base_sha: str, cand_sha: str, heads: dict[int, str], failed: int | None
) -> None:
    def _eval(
        task: str, status: VerificationStatus, req: str, *, impacted: bool
    ) -> CandidateEvaluationState:
        return CandidateEvaluationState(
            candidate_determined=True,
            candidate_id="cand-ab",
            candidate_head_sha=cand_sha,
            base_sha=base_sha,
            has_direct_impact=impacted,
            integration_fix_required=False,
            fix_target_confirmed=impacted,
            fix_target=task if impacted else None,
            verifications=(
                VerificationEvidenceItem(
                    kind=VerificationKind.ACCEPTANCE_TEST,
                    status=status,
                    requirement_id=req,
                    target_head_sha=cand_sha,
                    candidate_id="cand-ab",
                    base_sha=base_sha,
                    validation_generation=1,
                ),
            ),
            validation_generation=1,
            expected_set_digest=EXPECTED_DIGEST,
            actual_expected_set_digest=EXPECTED_DIGEST,
            comparison_input_digest="c" * 64,
            evidence_generation=1,
            identity_verified=True,
            processing_scope_known=True,
        )

    for parent, head in heads.items():
        task = f"task-{parent+1}"
        repair = parent == failed
        status = VerificationStatus.FAILED if repair else VerificationStatus.PASSED
        state = plan_partial_recovery_task(
            PartialRecoveryTaskSpec(
                subtask_id=task,
                issue_number=parent + 1,
                origin_artifact_id=f"art-{task}",
                origin_head_sha=head,
                claim_history=(f"claim-{task}",),
                implementation_attempts=1,
                evaluation=_eval(task, status, f"req-{task}", impacted=repair),
                approval_ref=f"approval-{task}",
                footprint_approved=True,
                reservation_id=f"res-{task}",
                ownership_generation=1,
                lineage_id=f"lin-{task}",
                base_sha=base_sha,
            )
        )
        if repair:
            assert state.action is PartialRecoveryAction.REIMPLEMENT_TASK
            assert state.repair_attempt is not None
        else:
            assert state.action is PartialRecoveryAction.PRESERVE_ORIGIN
            assert state.revalidation_request is None and state.repair_attempt is None
            assert state.origin_head_sha == head
            assert state.claim_history == (f"claim-{task}",)
            assert state.implementation_attempts == 1


@pytest.mark.parametrize("order", ["writer_first", "reader_first"])
def test_provider_consumer_both_orders_preserve_unrelated_child(
    tmp_path: Path, in_memory_forge, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    """G06/G07/G27: real Git provider A, consumer B, unrelated C in both merge orders."""
    remote, base_repo = _init_git_repo(tmp_path)
    (base_repo / "contract.py").write_text(
        "def get_value():\n    return 1\n", encoding="utf-8"
    )
    (base_repo / "consumer.py").write_text(
        "from contract import get_value\n\ndef compute():\n    return get_value() + 10\n",
        encoding="utf-8",
    )
    (base_repo / "unrelated.py").write_text(
        "def ping():\n    return 'ok'\n", encoding="utf-8"
    )
    git(base_repo, "add", ".")
    git(base_repo, "commit", "-m", "base")
    git(base_repo, "push", "origin", "main")
    base_sha = git(base_repo, "rev-parse", "HEAD")

    clone_a = _clone(remote, tmp_path / "clone_a")
    clone_b = _clone(remote, tmp_path / "clone_b")
    clone_c = _clone(remote, tmp_path / "clone_c")

    # Task A changes provider contract return type from int to dict (no file overlap with B).
    git(clone_a, "checkout", "-b", "epic-a")
    (clone_a / "contract.py").write_text(
        "def get_value():\n    return {'value': 2}\n", encoding="utf-8"
    )
    git(clone_a, "add", "contract.py")
    git(clone_a, "commit", "-m", "A: change contract return type")
    sha_a = git(clone_a, "rev-parse", "HEAD")

    # Task B reads old contract and updates consumer only.
    git(clone_b, "checkout", "-b", "epic-b")
    (clone_b / "consumer.py").write_text(
        "from contract import get_value\n\ndef compute():\n    return get_value() * 2\n",
        encoding="utf-8",
    )
    git(clone_b, "add", "consumer.py")
    git(clone_b, "commit", "-m", "B: update consumer against old contract")
    sha_b = git(clone_b, "rev-parse", "HEAD")

    # Unrelated child C touches unrelated.py only.
    git(clone_c, "checkout", "-b", "epic-c")
    (clone_c / "unrelated.py").write_text(
        "def ping():\n    return 'pong'\n", encoding="utf-8"
    )
    git(clone_c, "add", "unrelated.py")
    git(clone_c, "commit", "-m", "C: unrelated change")
    c_head_before = git(clone_c, "rev-parse", "HEAD")

    # Both solo acceptance checks succeed on their respective branches.
    assert (
        _run_py(
            clone_a, "import contract; assert contract.get_value() == {'value': 2}"
        ).returncode
        == 0
    )
    assert (
        _run_py(clone_b, "import consumer; assert consumer.compute() == 2").returncode
        == 0
    )

    # Push in the parametrized order and merge into integration checkout.
    git(clone_a, "push", "origin", "epic-a")
    git(clone_b, "push", "origin", "epic-b")
    git(clone_c, "push", "origin", "epic-c")

    integ = _clone(remote, tmp_path / "integ")
    first, second = (
        ("origin/epic-a", "origin/epic-b")
        if order == "writer_first"
        else ("origin/epic-b", "origin/epic-a")
    )
    git(integ, "merge", "--no-edit", first)
    git(integ, "merge", "--no-edit", "origin/epic-c")
    git(integ, "merge", "--no-edit", second)
    cand_sha = git(integ, "rev-parse", "HEAD")
    # Pre-fix combined candidate fails consumer acceptance because dict * 2 raises TypeError.
    assert _run_py(integ, "import consumer; consumer.compute()").returncode != 0

    heads = {100: sha_a, 200: sha_b, 300: c_head_before}
    graph = _git_graph(integ, base_sha, heads, {200: ("contract.py",)})
    assert {
        e.resource
        for e in graph.edges
        if e.edge_kind in (ConflictRelationKind.WR, ConflictRelationKind.RW)
    } == {"contract.py"}
    _check_recovery(base_sha, cand_sha, heads, 200)
    # Fix ONLY affected consumer B (not A, not C).
    (clone_b / "consumer.py").write_text(
        "from contract import get_value\n\ndef compute():\n    return get_value()['value'] * 2\n",
        encoding="utf-8",
    )
    git(clone_b, "add", "consumer.py")
    git(clone_b, "commit", "-m", "fix(B): adapt consumer to new dict contract")
    git(clone_b, "push", "origin", "epic-b")
    git(integ, "fetch", "origin")
    git(integ, "switch", "-c", "repaired", base_sha)
    for branch in (first, "origin/epic-c", second):
        git(integ, "merge", "--no-edit", branch)
    assert (
        _run_py(integ, "import consumer; assert consumer.compute()==4").returncode == 0
    )
    git(integ, "push", "origin", "HEAD:refs/heads/main")

    # Checkout final main in a fresh clone and verify both A and B acceptances pass.
    final_clone = _clone(remote, tmp_path / "final")
    assert (
        _run_py(
            final_clone, "import contract; assert contract.get_value() == {'value': 2}"
        ).returncode
        == 0
    )
    assert (
        _run_py(
            final_clone, "import consumer; assert consumer.compute() == 4"
        ).returncode
        == 0
    )
    for branch in ("origin/epic-a", "origin/epic-b"):
        git(final_clone, "merge-base", "--is-ancestor", branch, "HEAD")
    assert git(clone_c, "rev-parse", "HEAD") == c_head_before
    _verify_child(final_clone, c_head_before)

    # Also verify real StaleReadScenario detects W/R staleness in the matching direction.
    gate_dir = tmp_path / "gate"
    gate_dir.mkdir()
    s = StaleReadScenario(gate_dir, in_memory_forge, monkeypatch)
    if order == "reader_first":
        reader_head = s.commit("consumer.py", "uses old contract\n")
        s.record(1101, s.base, reader_head, ("registry.py",), integrated=True)
        git(s.root, "push", "origin", f"HEAD:{PARENT_REF}")
        writer_head = s.commit("registry.py", "new contract\n")
        writer = s.record(1102, reader_head, writer_head)
        assert s.attempt(reader_head, writer) == "semantic_review_pending"
        expected_dir = ReadDirection.REVERSE
    else:
        writer_head = s.commit("registry.py", "new contract\n")
        s.record(1102, s.base, writer_head, integrated=True)
        git(s.root, "push", "origin", f"HEAD:{PARENT_REF}")
        reader_head = s.commit("consumer.py", "uses old contract\n")
        reader = s.record(1101, s.base, reader_head, ("registry.py",))
        assert s.attempt(writer_head, reader) == "semantic_review_pending"
        expected_dir = ReadDirection.FORWARD
    report = s.report()
    assert report.verdict is StaleVerdict.CANDIDATE_STALE
    assert expected_dir in {c.identity.direction for c in report.candidates}
    assert sha_a != base_sha and sha_b != base_sha


def _check_ww_plan(
    graph: ConflictGraphV1,
    heads: dict[int, str],
    first: int,
    combined_sha: str,
    passed: bool,
) -> None:
    second = 200 if first == 100 else 100

    def _vref(parent: int, attempt: str, ch: str) -> ValidationRecordRef:
        rid = EvidenceRecordId(
            target=TARGET,
            parent_issue_number=parent,
            issue_number=parent + 1,
            subtask_id=f"val-{attempt}",
            claim_id=f"cl-{attempt}",
            attempt_id=attempt,
            kind=EvidenceRecordKind.VALIDATION,
            generation=1,
        )
        return ValidationRecordRef(record_id=rid, record_digest=ch * 64)

    ww_evidence = (
        ()
        if not passed
        else (
            WWResolutionEvidence(
                target=TARGET,
                predecessor_parent_issue_number=first,
                successor_parent_issue_number=second,
                predecessor_head_sha=heads[first],
                successor_head_sha=heads[second],
                comparison_main_sha=graph.comparison_main_sha,
                publication_generation=1,
                expected_set_digest=EXPECTED_DIGEST,
                conflict_resources_digest=compute_conflict_resources_digest(
                    ("shared.py",)
                ),
                combined_candidate_sha=combined_sha,
                rebased_on_sha=heads[first],
                predecessor_acceptance_ref=_vref(first, "pa", "1"),
                successor_acceptance_ref=_vref(second, "sa", "2"),
                shared_contracts_ref=_vref(second, "sc", "3"),
                review_ref=_vref(second, "rv", "4"),
                ci_ref=_vref(second, "ci", "5"),
            ),
        )
    )
    plan = plan_cross_epic_integration_order(
        graph=graph,
        candidates={
            p: replace(
                _facts(p, head_sha=head, ww_dual_acceptance_verified=passed),
                target_main_sha=graph.comparison_main_sha,
                priority=1 if p == first else 2,
            )
            for p, head in heads.items()
        },
        ww_resolutions=ww_evidence,
    )

    group = next(g for g in plan.groups if g.ww_pairs)
    assert group.ordered_parents == (first, second)
    assert group.ww_unresolved is not passed
    assert {d.parent_issue_number: d.action for d in group.decisions} == {
        first: ConflictOrderAction.PROCEED_FIRST,
        second: ConflictOrderAction.WAIT_FOR_PREDECESSOR,
    }


@pytest.mark.parametrize("first", [100, 200], ids=["a_first", "b_first"])
@pytest.mark.parametrize("case", ["behavior_loss", "dual_pass", "empty_reads"])
def test_ww_automerge_behavior_loss_rejected_and_dual_pass_allowed(
    tmp_path: Path, case: str, first: int
) -> None:
    """G04/G05/G37: only the second writer can shadow the earlier result."""
    remote, repo = _init_git_repo(tmp_path)
    source = (
        "def alpha():\n    return 1\n\ndef beta():\n    return 1\n\n# End of defaults\n"
    )
    (repo / "shared.py").write_text(source, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "base")
    git(repo, "push", "origin", "main")
    base = git(repo, "rev-parse", "HEAD")
    second = 200 if first == 100 else 100
    names = {100: "alpha", 200: "beta"}
    values = {100: 2, 200: 3}
    branches = {100: "epic-a", 200: "epic-b", 300: "epic-c"}
    checks = {
        100: "import shared; assert shared.alpha() == 2",
        200: "import shared; assert shared.beta() == 3",
        300: "import unrelated; assert unrelated.ping() == 'pong'",
    }
    heads = {}
    for p, branch in branches.items():
        child = _clone(remote, tmp_path / branch)
        git(child, "checkout", "-b", branch)
        if p == 300:
            (child / "unrelated.py").write_text(
                "def ping(): return 'pong'\n", encoding="utf-8"
            )
        else:
            content = source.replace(
                f"{names[p]}():\n    return 1", f"{names[p]}():\n    return {values[p]}"
            )
            if p == second and case == "behavior_loss":
                content += f"\n{names[first]} = lambda: 1\n"
            (child / "shared.py").write_text(content, encoding="utf-8")
        git(child, "add", ".")
        git(child, "commit", "-m", branch)
        assert _run_py(child, checks[p]).returncode == 0
        git(child, "push", "origin", branch)
        heads[p] = git(child, "rev-parse", "HEAD")

    integ = _clone(remote, tmp_path / "integ")
    reads: dict[int, tuple[str, ...]] = (
        {} if case == "empty_reads" else {p: ("shared.py",) for p in names}
    )
    graph = _git_graph(integ, base, heads, reads)
    assert {
        e.resource for e in graph.edges if e.edge_kind is ConflictRelationKind.WW
    } == {"shared.py"}
    for p in (first, 300, second):
        git(integ, "merge", "--no-edit", heads[p])
    candidate = git(integ, "rev-parse", "HEAD")
    failures = [p for p, check in checks.items() if _run_py(integ, check).returncode]
    assert failures == ([first] if case == "behavior_loss" else [])
    _check_ww_plan(graph, heads, first, candidate, not failures)
    _check_recovery(base, candidate, heads, second if failures else None)
    if failures:
        assert git(integ, "ls-remote", "origin", "refs/heads/main").split()[0] == base
        repair = tmp_path / branches[second]
        path = repair / "shared.py"
        path.write_text(
            path.read_text(encoding="utf-8").split("\n\n" + names[first] + " =")[0]
            + "\n",
            encoding="utf-8",
        )
        git(repair, "commit", "-am", "Remove shadowing override")
        git(repair, "push", "origin", branches[second])
        git(integ, "fetch", "origin")
        heads[second] = git(integ, "rev-parse", "origin/" + branches[second])
        git(integ, "switch", "-c", "repaired", candidate + "^1")
        git(integ, "merge", "--no-edit", heads[second])
        assert all(_run_py(integ, check).returncode == 0 for check in checks.values())
        graph = _git_graph(integ, base, heads, reads)
        _check_ww_plan(graph, heads, first, git(integ, "rev-parse", "HEAD"), True)
    git(integ, "push", "origin", "HEAD:main")
    final = _clone(remote, tmp_path / "final")
    _verify_child(final, heads[300])
    for p in names:
        git(final, "merge-base", "--is-ancestor", heads[p], "HEAD")
        assert _run_py(final, checks[p]).returncode == 0
