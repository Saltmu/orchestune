"""Bidirectional read checks before review shortcuts and parent publication.

Reports use immutable child sources, original checkpoints and closed parent
children. Rebase never rewrites reads. Unknown inputs fail closed when required.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from orchestune.integrator.read_context import ReadContextResult
    from orchestune.outcome_record import OutcomeRecord
    from orchestune.review.semantic_gate import SemanticReviewStateV1

from orchestune.claim.read_checkpoint import restore_read_checkpoint
from orchestune.infra.git_cli import run_git
from orchestune.integrator.finalization import (
    ReceiptLookupStatus,
    get_cycle_comment_cache,
    lookup_integration_receipt,
)
from orchestune.integrator.proofs import TaskIntegrationProof
from orchestune.integrator.read_context import (
    ReadContextRequest,
    ReaderHistory,
    ReaderSourceProof,
    build_read_context,
    load_cross_epic_conflict_inputs,
)
from orchestune.integrator.read_reports import restore_read_report, save_read_report
from orchestune.issue_parsing import effective_parent_number, parse_task_from_issue
from orchestune.labels import StatusLabel
from orchestune.outcome_record import parse_from_comments
from orchestune.read_dependencies.contracts import (
    ChangedResource,
    ReadCoverage,
    ReaderSnapshotEntry,
    ReadEvidenceV1,
    ReadGateDecision,
    ReadGateInputs,
    ReadValidationV1,
    StaleReadGate,
    StaleReadReportV1,
    StaleVerdict,
    WriterChanges,
    decide_read_gate,
)
from orchestune.read_dependencies.cross_epic_contracts import CrossEpicTarget
from orchestune.read_dependencies.detection import (
    ConflictGraphV1,
    SharedContractScope,
    build_cross_epic_conflict_graph,
    detect_stale_reads,
)
from orchestune.read_dependencies.git import (
    collect_write_set,
    observe_changed_resources,
)
from orchestune.read_dependencies.report_codec import normalize_report
from orchestune.read_dependencies.validation import (
    classify_cross_epic_staleness,
    parse_read_validation,
    validate_read_validation,
)
from orchestune.review.semantic_gate import (
    TERMINAL_PASSED_PHASES,
    SemanticFixResultV1,
    SemanticReviewPhase,
    parse_semantic_fix_result_marker,
    restore_latest_fix_result,
)


def collect_full_write_set(
    base_sha: str,
    head_sha: str,
    *,
    diff_kind: Any,
    cwd: str | Path,
) -> Any:
    """Collect the unfiltered full-tree write set (C2).

    Separate from ``observe_changed_resources``, which filters by concrete
    reader paths for stale-read detection.
    """
    return collect_write_set(base_sha, head_sha, diff_kind=diff_kind, cwd=cwd)


def evaluate_report_gate(
    report: StaleReadReportV1 | None,
    mode: StaleReadGate | str,
    *,
    head_sha: str,
    validation: ReadValidationV1 | None = None,
) -> ReadGateDecision:
    """Apply the shared mode contract only to an intact report for this H."""
    if report is not None:
        try:
            report = normalize_report(report)
            if report.candidate_head_sha != head_sha:
                report = None
        except (TypeError, ValueError):
            report = None
    return decide_read_gate(
        ReadGateInputs(
            mode=StaleReadGate(mode),
            verdict=StaleVerdict.UNKNOWN if report is None else report.verdict,
            coverage=ReadCoverage.UNAVAILABLE if report is None else report.coverage,
            candidate_head_sha=head_sha,
            report_digest=None if report is None else report.digest,
            candidate_ids=()
            if report is None
            else tuple(c.candidate_id for c in report.candidates),
            validation=validation,
        )
    )


_ReadKey = tuple[str, int, str, str, tuple[tuple[int, str, str], ...]]


@dataclass
class _CachedReadBuild:
    context_result: ReadContextResult
    report: StaleReadReportV1
    outcomes_by_reader: dict[tuple[int, str], OutcomeRecord]
    historical_pr_numbers: frozenset[int]


@dataclass
class _ReadGateCycleCache:
    builds: dict[_ReadKey, _CachedReadBuild] = field(default_factory=dict)
    saved_reports: dict[tuple[int | None, str, str], StaleReadReportV1] = field(
        default_factory=dict
    )
    verified_durable: set[tuple[int, str, str]] = field(default_factory=set)
    validations: dict[tuple[int, str, str, int, str], ReadValidationV1] = field(
        default_factory=dict
    )


_READ_GATE_CACHE_ATTR = "_read_gate_cycle_cache"


def _get_read_gate_cache(ctx: Any) -> _ReadGateCycleCache:
    existing = getattr(ctx, _READ_GATE_CACHE_ATTR, None)
    if isinstance(existing, _ReadGateCycleCache):
        return existing
    cache = _ReadGateCycleCache()
    setattr(ctx, _READ_GATE_CACHE_ATTR, cache)
    return cache


def _read_cache_key(ctx: Any, repository: str, head_sha: str) -> _ReadKey:
    identity = ctx.attempt_identity
    return (
        repository,
        identity.parent_issue_number,
        identity.base_sha,
        head_sha,
        tuple(
            (c.issue_number, c.subtask_id, c.source_sha) for c in identity.child_sources
        ),
    )


def lookup_cached_read_build(ctx: Any, head_sha: str) -> _CachedReadBuild | None:
    """Return a cycle-cached read build if one exists for the current identity/HEAD."""
    if getattr(ctx, "attempt_identity", None) is None:
        return None
    existing = getattr(ctx, _READ_GATE_CACHE_ATTR, None)
    if not isinstance(existing, _ReadGateCycleCache):
        return None
    repository = ctx.forge.get_repository_slug()
    return existing.builds.get(_read_cache_key(ctx, repository, head_sha))


@dataclass(frozen=True)
class _HistorySource:
    history: ReaderHistory

    def list_integrated_readers(self, **_kwargs: Any) -> ReaderHistory:
        return self.history

    def load_snapshot_evidence(
        self, _entry: ReaderSnapshotEntry
    ) -> ReadEvidenceV1 | None:
        return None  # Bootstrap uses immutable receipt/Outcome history.


def _trusted_comments(ctx: Any, number: int) -> list[dict[str, Any]]:
    author = ctx.forge.get_authenticated_user()
    if not isinstance(author, str) or not author:
        raise ValueError("read evidence author is unavailable")
    comments = get_cycle_comment_cache(ctx).get_all_issue_comments(ctx.forge, number)
    return [
        c
        for c in comments
        if (c.get("user") or c.get("author") or {}).get("login", "").casefold()
        == author.casefold()
    ]


def _source_proof(
    ctx: Any, proof: TaskIntegrationProof, repository: str
) -> ReaderSourceProof:
    comments = _trusted_comments(ctx, proof.issue_number)
    records = [parse_from_comments([c]) for c in comments]
    matches = [
        r
        for r in records
        if r is not None and r.result == "done" and r.head_sha == proof.source_sha
    ]
    if len({(r.claim_id, r.completion_id) for r in matches}) != 1:
        raise ValueError("read completion generation is missing or ambiguous")
    outcome = matches[-1]
    if not outcome.claim_id or not outcome.completion_id:
        raise ValueError("read completion identity is missing")
    if any(r != outcome for r in matches):
        raise ValueError("read completion payloads conflict")
    return ReaderSourceProof(
        proof=proof,
        claim_id=outcome.claim_id,
        completion_id=outcome.completion_id,
        outcome=outcome,
        checkpoint=restore_read_checkpoint(
            comments, repository, proof.issue_number, outcome.claim_id
        ),
    )


def _historical_sources(ctx: Any) -> list[TaskIntegrationProof]:
    parent = ctx.attempt_identity.parent_issue_number
    candidates = ctx.forge.find_issues_by_parent_metadata(parent)
    if len(candidates) >= 1000:
        raise ValueError("historical reader search may be truncated")
    issues = {i.number: i for i in candidates if effective_parent_number(i) == parent}
    issues.update({i.number: i for i in ctx.forge.list_sub_issues(parent)})
    incoming = {c.issue_number for c in ctx.attempt_identity.child_sources}
    proofs = []
    historical_prs: set[int] = set()
    for issue in issues.values():
        if issue.number in incoming:
            continue
        task = parse_task_from_issue(issue)
        if not task.subtask_id:
            raise ValueError("parent reader identity is unavailable")
        lookup = lookup_integration_receipt(
            ctx.forge,
            issue.number,
            task.subtask_id,
            f"parent/issue-{parent}",
            comment_cache=get_cycle_comment_cache(ctx),
        )
        if lookup.status is ReceiptLookupStatus.UNAVAILABLE:
            raise ValueError("historical reader receipt is unavailable")
        if lookup.receipt is None:
            if _missing_receipt_is_unknown(ctx, issue):
                raise ValueError("included reader lacks a receipt")
            continue
        proof = lookup.receipt.proof
        pr_num = getattr(lookup.receipt, "integration_pr_number", None)
        if isinstance(pr_num, int) and not isinstance(pr_num, bool):
            historical_prs.add(pr_num)
        ancestor = run_git(
            [
                "merge-base",
                "--is-ancestor",
                proof.source_sha,
                ctx.attempt_identity.base_sha,
            ],
            cwd=ctx.repository_root,
            check=False,
        )
        if ancestor.returncode:
            raise ValueError("historical reader is not integrated at P")
        proofs.append(proof)
    ctx.historical_pr_numbers = historical_prs
    return proofs


def _missing_receipt_is_unknown(ctx: Any, issue: Any) -> bool:
    if "integration:included" in issue.labels:
        return True
    record = parse_from_comments(_trusted_comments(ctx, issue.number))
    if record is not None and record.result == "not-needed":
        return False
    if issue.state.upper() == "CLOSED":
        return True
    if record is None or record.result != "done":
        return StatusLabel.DONE in issue.labels
    if record.head_sha is None:
        return True
    ancestry = run_git(
        ["merge-base", "--is-ancestor", record.head_sha, ctx.attempt_identity.base_sha],
        cwd=ctx.repository_root,
        check=False,
    )
    # Parent push may have succeeded before receipt/label/close delivery. An
    # open Issue must not erase that reader after such a crash window.
    return ancestry.returncode != 1


def _read_paths(sources: list[ReaderSourceProof]) -> tuple[str, ...]:
    paths: set[str] = set()
    for source in sources:
        evidence = None if source.outcome is None else source.outcome.read_evidence
        if evidence is None:
            raise ValueError("reader evidence is unavailable")
        paths.update(evidence.declared_reads or ())
        paths.update(o.path for o in evidence.observations)
    return tuple(sorted(paths))


def _is_semantic_fix_head(
    ctx: Any, head: str, state: Any, identity: Any, attempt_id: str
) -> bool:
    if state is not None and getattr(state, "fix_output_sha", None) == head:
        return True
    pr = (
        getattr(identity, "pr_number", None)
        or getattr(state, "pr_number", None)
        or getattr(ctx, "integration_pr_number", None)
    )
    if not pr:
        return False
    try:
        for c in reversed(_trusted_comments(ctx, pr)):
            res = parse_semantic_fix_result_marker(c.get("body", ""))
            if (
                res is not None
                and res.attempt_id == attempt_id
                and res.status == "completed"
                and res.output_sha
            ):
                if res.output_sha == head:
                    return True
                anc = run_git(
                    ["merge-base", "--is-ancestor", res.output_sha, head],
                    cwd=ctx.repository_root,
                    check=False,
                )
                if anc.returncode == 0:
                    return True
    except Exception:  # noqa: BLE001 - ignore comment extraction failures
        return False
    return False


def _semantic_fix_writer(
    ctx: Any, change: ChangedResource, head: str
) -> WriterChanges | None:
    identity = getattr(ctx, "attempt_identity", None)
    if identity is None:
        return None
    parent = getattr(identity, "parent_issue_number", None)
    attempt_id = getattr(identity, "attempt_id", None)
    if not parent or not attempt_id:
        return None
    state = getattr(ctx, "semantic_review_state", None)
    if _is_semantic_fix_head(ctx, head, state, identity, attempt_id):
        return WriterChanges(
            issue_number=parent,
            claim_id=attempt_id,
            changes=(change,),
        )
    return None


def _trusted_fix_results(
    ctx: Any, candidate_numbers: set[int]
) -> list[SemanticFixResultV1]:
    results = []
    for num in candidate_numbers:
        try:
            for c in _trusted_comments(ctx, num):
                res = parse_semantic_fix_result_marker(c.get("body", ""))
                if res is not None and res.status == "completed" and res.output_sha:
                    results.append(res)
        except Exception:  # noqa: BLE001 - ignore comment extraction failures
            continue
    return results


def _semantic_fix_writers(
    ctx: Any, head: str, paths: tuple[str, ...]
) -> list[WriterChanges]:
    identity = getattr(ctx, "attempt_identity", None)
    if identity is None:
        return []
    parent = getattr(identity, "parent_issue_number", None)
    if not isinstance(parent, int) or isinstance(parent, bool):
        return []
    state = getattr(ctx, "semantic_review_state", None)
    candidate_numbers: set[int] = set(getattr(ctx, "historical_pr_numbers", ()))
    for num in (
        getattr(identity, "pr_number", None),
        getattr(state, "pr_number", None),
        getattr(ctx, "integration_pr_number", None),
        parent,
    ):
        if isinstance(num, int) and not isinstance(num, bool):
            candidate_numbers.add(num)
    writers: list[WriterChanges] = []
    seen: set[str] = set()
    for res in _trusted_fix_results(ctx, candidate_numbers):
        if not res.output_sha or res.output_sha in seen:
            continue
        out_sha = res.output_sha
        seen.add(out_sha)
        is_anc = out_sha == head
        if not is_anc:
            anc = run_git(
                ["merge-base", "--is-ancestor", out_sha, head],
                cwd=ctx.repository_root,
                check=False,
            )
            is_anc = anc.returncode == 0
        if is_anc:
            changes = observe_changed_resources(
                res.input_sha, out_sha, paths, cwd=ctx.repository_root
            )
            if changes:
                writers.append(
                    WriterChanges(
                        issue_number=parent,
                        claim_id=res.attempt_id,
                        changes=changes,
                    )
                )
    return writers


def _writers(
    ctx: Any, sources: list[ReaderSourceProof], head: str
) -> tuple[WriterChanges, ...]:
    paths = _read_paths(sources)
    known = _known_writers(ctx, sources, paths) + _semantic_fix_writers(
        ctx, head, paths
    )
    writers: list[WriterChanges] = []
    bases = {ctx.attempt_identity.base_sha}
    for s in sources:
        if s.outcome and s.outcome.read_evidence:
            if s.outcome.read_evidence.input_base_sha:
                bases.add(s.outcome.read_evidence.input_base_sha)
            bases.update(
                o.snapshot_commit
                for o in s.outcome.read_evidence.observations
                if getattr(o, "snapshot_commit", None)
            )
    for base in sorted(bases):
        for change in observe_changed_resources(
            base, head, paths, cwd=ctx.repository_root
        ):
            matches = [
                w for w in known if any(_same_target(change, c) for c in w.changes)
            ]
            if not matches:
                fix_writer = _semantic_fix_writer(ctx, change, head)
                if fix_writer is not None:
                    writers.append(fix_writer)
                else:
                    writers.append(
                        WriterChanges(
                            issue_number=None, claim_id=None, changes=(change,)
                        )
                    )
            for writer in matches:
                writers.append(
                    WriterChanges(
                        issue_number=writer.issue_number,
                        claim_id=writer.claim_id,
                        changes=(change,),
                    )
                )
    return tuple(writers)


def _same_target(left: ChangedResource, right: ChangedResource) -> bool:
    return (left.path, left.new_blob_oid, left.new_file_mode, left.availability) == (
        right.path,
        right.new_blob_oid,
        right.new_file_mode,
        right.availability,
    )


def _known_writers(
    ctx: Any, sources: list[ReaderSourceProof], paths: tuple[str, ...]
) -> list[WriterChanges]:
    incoming = {c.issue_number for c in ctx.attempt_identity.child_sources}
    writers = []
    for source in sources:
        assert source.proof and source.outcome and source.outcome.read_evidence
        evidence = source.outcome.read_evidence
        # Current sources are compared to P so a rebase cannot claim upstream
        # writes as the reader's own. Historical receipts retain original bases.
        base = (
            ctx.attempt_identity.base_sha
            if source.proof.issue_number in incoming
            else evidence.input_base_sha
        )
        changes = observe_changed_resources(
            base, source.proof.source_sha, paths, cwd=ctx.repository_root
        )
        if changes:
            writers.append(
                WriterChanges(
                    issue_number=source.proof.issue_number,
                    claim_id=source.claim_id,
                    changes=changes,
                )
            )
    return writers


def _build_context_with_sources(
    ctx: Any, head_sha: str
) -> tuple[ReadContextResult, list[ReaderSourceProof]]:
    identity = ctx.attempt_identity
    if identity is None:
        raise ValueError("read attempt identity is missing")
    repository = ctx.forge.get_repository_slug()
    current = [
        TaskIntegrationProof(c.issue_number, c.subtask_id, "", c.source_sha)
        for c in identity.child_sources
    ]
    historical = _historical_sources(ctx)
    sources = [_source_proof(ctx, p, repository) for p in historical + current]
    history = ReaderHistory(
        readers=tuple(sources[: len(historical)]),
        complete=True,
        empty_verified=not historical,
    )
    built = build_read_context(
        ReadContextRequest(
            repository=repository,
            parent_issue_number=identity.parent_issue_number,
            parent_sha=identity.base_sha,
            candidate_head_sha=head_sha,
            current_sources=tuple(sources[len(historical) :]),
            writers=_writers(ctx, sources, head_sha),
        ),
        _HistorySource(history),
    )
    return built, sources


def _build_context_result(ctx: Any, head_sha: str) -> ReadContextResult:
    built, _sources = _build_context_with_sources(ctx, head_sha)
    return built


def get_or_build_read_context(ctx: Any, head_sha: str) -> _CachedReadBuild:
    """Return a cycle-cached read build or compute and cache a complete one."""
    if ctx.attempt_identity is None:
        raise ValueError("read attempt identity is missing")
    repository = ctx.forge.get_repository_slug()
    cache = _get_read_gate_cache(ctx)
    key = _read_cache_key(ctx, repository, head_sha)
    cached = cache.builds.get(key)
    if cached is not None:
        ctx.historical_pr_numbers = set(cached.historical_pr_numbers)
        return cached
    built, sources = _build_context_with_sources(ctx, head_sha)
    if built.inputs is None or built.unknowns:
        raise ValueError("read context is incomplete")
    report = normalize_report(detect_stale_reads(built.inputs))
    outcomes_by_reader = {
        (s.proof.issue_number, s.claim_id): s.outcome
        for s in sources
        if s.proof is not None and s.claim_id is not None and s.outcome is not None
    }
    entry = _CachedReadBuild(
        context_result=built,
        report=report,
        outcomes_by_reader=outcomes_by_reader,
        historical_pr_numbers=frozenset(getattr(ctx, "historical_pr_numbers", ())),
    )
    cache.builds[key] = entry
    return entry


def build_integration_read_report(ctx: Any, head_sha: str) -> StaleReadReportV1:
    """Recompute both directions from frozen sources, including closed readers."""
    return get_or_build_read_context(ctx, head_sha).report


def make_default_read_context_builder(
    forge: Any, repository_root: Path
) -> Callable[[SemanticReviewStateV1, str], ReadContextResult]:
    """Supply frozen-input read context builder for the production review runner."""

    def _builder(state: SemanticReviewStateV1, head_sha: str) -> ReadContextResult:
        identity = SimpleNamespace(
            parent_issue_number=state.parent_issue_number,
            base_sha=state.base_sha,
            child_sources=state.child_sources,
            attempt_id=getattr(state, "attempt_id", None),
            pr_number=getattr(state, "pr_number", None),
            operation_id=getattr(state, "operation_id", None),
        )
        pseudo_ctx = SimpleNamespace(
            forge=forge,
            repository_root=repository_root,
            attempt_identity=identity,
            semantic_review_state=state,
        )
        return _build_context_result(pseudo_ctx, head_sha)

    return _builder


def _persist_read_report(ctx: Any, report: StaleReadReportV1, head_sha: str) -> None:
    cache = _get_read_gate_cache(ctx)
    save_key = (ctx.integration_pr_number, head_sha, report.digest or "")
    if save_key in cache.saved_reports:
        return
    saved = save_read_report(
        ctx.forge, ctx.integration_pr_number, report, target_head_sha=head_sha
    )
    if saved.report is None:
        raise ValueError(saved.reason)
    if saved.status != "already_saved" and ctx.integration_pr_number is not None:
        get_cycle_comment_cache(ctx).invalidate(ctx.integration_pr_number)
    cache.saved_reports[save_key] = saved.report


def _invalidate_read_gate_cache(ctx: Any, head_sha: str) -> None:
    existing = getattr(ctx, _READ_GATE_CACHE_ATTR, None)
    if isinstance(existing, _ReadGateCycleCache):
        if getattr(ctx, "attempt_identity", None) is not None:
            try:
                repo = ctx.forge.get_repository_slug()
                existing.builds.pop(_read_cache_key(ctx, repo, head_sha), None)
            except Exception:  # noqa: BLE001 - best-effort cache invalidation
                existing.builds.clear()
        else:
            existing.builds.clear()
    comment_cache = getattr(ctx, "_issue_comment_cache", None)
    if comment_cache is not None and hasattr(comment_cache, "clear"):
        comment_cache.clear()


def prepare_read_gate(
    ctx: Any, head_sha: str, *, use_cache: bool = False
) -> ReadGateDecision:
    """Recompute and durably save the report before state/Runner handoff."""
    mode = StaleReadGate(getattr(ctx.config, "stale_read_gate", "advisory"))
    ctx.read_report, ctx.read_gate_error = None, None
    if mode is not StaleReadGate.OFF:
        if not use_cache:
            _invalidate_read_gate_cache(ctx, head_sha)
        try:
            report = normalize_report(build_integration_read_report(ctx, head_sha))
            identity = ctx.attempt_identity
            if (
                report.repository != ctx.forge.get_repository_slug()
                or identity is None
                or report.parent_issue_number != identity.parent_issue_number
                or report.parent_sha != identity.base_sha
                or report.candidate_head_sha != head_sha
            ):
                raise ValueError("read report repository/P/H mismatch")
            _persist_read_report(ctx, report, head_sha)
            ctx.read_report = report
        except Exception as error:  # noqa: BLE001 - acquisition failures are unknown, never fresh.
            _invalidate_read_gate_cache(ctx, head_sha)
            ctx.read_gate_error = str(error)
    target = head_sha if re.fullmatch(r"[0-9a-f]{40}", head_sha) else "0" * 40
    ctx.read_gate_decision = evaluate_report_gate(
        ctx.read_report, mode, head_sha=target
    )
    return cast(ReadGateDecision, ctx.read_gate_decision)


def _validation(ctx: Any, report: StaleReadReportV1) -> ReadValidationV1:
    state = ctx.semantic_review_state
    cache = _get_read_gate_cache(ctx)
    key = (
        state.pr_number,
        state.head_sha,
        report.digest or "",
        state.round,
        str(state.operation_id),
    )
    cached = cache.validations.get(key)
    if cached is not None:
        return cached
    comments = _trusted_comments(ctx, state.pr_number)
    result = restore_latest_fix_result(
        [c["body"] for c in comments],
        attempt_id=state.attempt_id,
        operation_id=str(state.operation_id),
    )
    if (
        result is None
        or result.status != "completed"
        or result.judgment_comment_id is None
        or result.input_sha != (state.fix_input_sha or state.head_sha)
    ):
        raise ValueError("read candidate judgment result is unavailable")
    matches = [c for c in comments if c.get("id") == result.judgment_comment_id]
    if len(matches) != 1:
        raise ValueError("read candidate judgment comment is unavailable")
    validation = parse_read_validation(matches[0]["body"])
    validate_read_validation(
        validation,
        round_number=state.round,
        head_sha=state.head_sha,
        report_digest=report.digest or "",
        candidate_ids=tuple(c.candidate_id for c in report.candidates),
    )
    cache.validations[key] = validation
    return validation


def _require_durable_report(ctx: Any, report: StaleReadReportV1, head: str) -> None:
    state = ctx.semantic_review_state
    cache = _get_read_gate_cache(ctx)
    key = (state.pr_number, head, report.digest or "")
    if key in cache.verified_durable:
        return
    durable = restore_read_report(
        ctx.forge,
        state.pr_number,
        report_digest=state.read_report_digest,
        target_head_sha=head,
        expected_author=ctx.forge.get_authenticated_user(),
    )
    if durable.report != report:
        raise ValueError("read report could not be restored")
    cache.verified_durable.add(key)


def validate_read_finalization(ctx: Any) -> str | None:
    """Recheck P/H/report/CI and candidate judgments, also for restored passes."""
    state = ctx.semantic_review_state
    if getattr(ctx.config, "stale_read_gate", "advisory") != "required":
        prepare_read_gate(ctx, getattr(state, "head_sha", "0" * 40))
        return None
    try:
        head = run_git(["rev-parse", "HEAD"], cwd=ctx.repository_root).stdout.strip()
    except Exception as error:  # noqa: BLE001 - an unreadable checkout cannot authorize publication.
        ctx.read_gate_error = str(error)
        return str(error)
    decision = prepare_read_gate(ctx, head, use_cache=True)
    try:
        report = ctx.read_report
        if state is None or report is None:
            raise ValueError(
                ctx.read_gate_error or "required read report/state is missing"
            )
        if state.phase not in TERMINAL_PASSED_PHASES:
            raise ValueError("read review phase is not passed")
        if (
            state.head_sha != head
            or state.base_sha != report.parent_sha
            or state.ci_verified_sha != head
            or state.read_report_digest != report.digest
            or state.reviewed_read_report_digest != report.digest
        ):
            raise ValueError("read report/P/H/CI differs from the passed review")
        _require_durable_report(ctx, report, head)
        validation = (
            None
            if state.phase is SemanticReviewPhase.FAST_PATH_PASSED
            else _validation(ctx, report)
        )
        decision = evaluate_report_gate(
            report, decision.mode, head_sha=head, validation=validation
        )
        ctx.read_gate_decision = decision
        if not decision.allow_parent_update:
            raise ValueError(f"read gate: {decision.reason.value}")
    except Exception as error:  # noqa: BLE001 - final publication must fail closed.
        ctx.read_gate_error = str(error)
        return str(error)
    return None


def read_gate_diagnostics(ctx: Any) -> dict[str, Any]:
    """Expose all three modes, including an explicit disabled diagnostic."""
    decision = getattr(ctx, "read_gate_decision", None)
    return (
        {}
        if decision is None
        else {
            "mode": decision.mode.value,
            "reason": decision.reason.value,
            "verdict": decision.verdict.value,
            "report_digest": decision.report_digest,
            "error": ctx.read_gate_error,
        }
    )


def evaluate_cross_epic_conflict_graph(
    target: CrossEpicTarget,
    *,
    cwd: str | Path,
    expected_main_sha: str,
    known_min_generation: int | None = None,
    expected_parent_shas: dict[int, str] | None = None,
    plan_dag_edges: tuple[tuple[str, str], ...] = (),
    closed_issue_numbers: frozenset[int] = frozenset(),
    contract_writers: Mapping[str, bool] | None = None,
    shared_contract_scopes: Mapping[str, SharedContractScope] | None = None,
) -> ConflictGraphV1:
    """Load verified C1 evidence and build the cross-EPIC dynamic conflict graph."""
    completeness, nodes = load_cross_epic_conflict_inputs(
        target,
        cwd=cwd,
        expected_main_sha=expected_main_sha,
        known_min_generation=known_min_generation,
        expected_parent_shas=expected_parent_shas,
        closed_issue_numbers=closed_issue_numbers,
        contract_writers=contract_writers,
        shared_contract_scopes=shared_contract_scopes,
    )
    return build_cross_epic_conflict_graph(
        target=target,
        comparison_main_sha=expected_main_sha,
        nodes=nodes,
        completeness=completeness,
        plan_dag_edges=plan_dag_edges,
    )


def _state_cache_fingerprint(state: Any) -> tuple[Any, ...] | None:
    if state is None:
        return None
    verifs = getattr(state, "verifications", ())
    return (
        getattr(state, "candidate_determined", None),
        getattr(state, "has_direct_impact", None),
        getattr(state, "has_indirect_impact", None),
        getattr(state, "integration_fix_required", None),
        getattr(state, "prior_outcome_lost", None),
        getattr(state, "prior_outcome_check_unavailable", None),
        getattr(state, "acceptance_failed", None),
        getattr(state, "fix_target", None),
        getattr(state, "fix_target_confirmed", None),
        getattr(state, "review_rejected_unknown_scope", None),
        getattr(state, "validation_generation", None),
        getattr(state, "expected_set_digest", None),
        getattr(state, "actual_expected_set_digest", None),
        getattr(state, "comparison_input_digest", None),
        getattr(state, "evidence_generation", None),
        getattr(state, "identity_verified", None),
        getattr(state, "processing_scope_known", None),
        tuple(getattr(state, "missing_inputs", ())),
        tuple(
            (
                v.requirement_id,
                v.kind,
                v.status,
                v.target_head_sha,
                v.candidate_id,
                v.base_sha,
                v.validation_generation,
                v.evidence_digest,
                v.expected_set_digest,
                v.identity_verified,
                v.fix_target_confirmed,
            )
            for v in verifs
        ),
    )


class CrossEpicStaleCache:
    """In-memory C5a classification cache invalidated on key or state change."""

    def __init__(self) -> None:
        self._entries: dict[str, tuple[tuple[Any, ...] | None, Any]] = {}

    def get(self, key: Any, *, state: Any = None) -> Any | None:
        entry = self._entries.get(key.digest())
        if entry is None:
            return None
        stored_fp, decision = entry
        if state is not None and stored_fp != _state_cache_fingerprint(state):
            return None
        return decision

    def put(self, key: Any, decision: Any, *, state: Any = None) -> None:
        self._entries[key.digest()] = (_state_cache_fingerprint(state), decision)


def evaluate_cross_epic_stale_classification(
    state: Any,
    *,
    cache: CrossEpicStaleCache | None = None,
    cache_key: Any | None = None,
) -> Any:
    """Run C5a stale classification with optional strict key-and-state caching.

    Never starts workers, re-claims tasks, or mutates worktrees.
    """
    if cache is not None and cache_key is not None:
        cached = cache.get(cache_key, state=state)
        if cached is not None:
            return cached
    decision = classify_cross_epic_staleness(state)
    if cache is not None and cache_key is not None:
        cache.put(cache_key, decision, state=state)
    return decision
