"""CLI facade for decomposition-plan Issue provisioning."""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence
from contextlib import ExitStack, suppress
from pathlib import Path

from rich.text import Text

from orchestune.config_contracts import ConfigError
from orchestune.forge import GitHubForge
from orchestune.infra.apply_mode import add_apply_switch
from orchestune.infra.cli_output import Block, CliOutput, Level, make_output
from orchestune.infra.cli_progress import ProgressHandle, progress
from orchestune.infra.repository_config import resolve_repo_root
from orchestune.provisioning.adoption_preview import AdoptionPreviewResult
from orchestune.provisioning.connector_envelope import (
    ApprovedPlanEnvelope,
    EnvelopeDecodeError,
    ObservationEnvelope,
    decode_approved_plan_envelope,
    decode_observation_envelope,
    serialize_envelope,
)
from orchestune.provisioning.connector_plan import (
    ConnectorApprovalOptions,
    ConnectorBlockedResult,
    ConnectorDraftPreview,
    ConnectorPreviewEnvelope,
)
from orchestune.provisioning.connector_reconcile import (
    make_stopped_reconcile_result,
    reconcile_connector_provision,
)
from orchestune.provisioning.connector_verify import (
    make_incomplete_verify_result,
    verify_connector_provision,
)
from orchestune.provisioning.flow import (
    IssuePreview,
    ProvisionProgress,
    ProvisionProgressHook,
    ProvisionResult,
    _build_provisioning_dag,
    build_connector_provision_preview,
    init_plan_from_issues,
)
from orchestune.provisioning.flow import provision_issues as _provision_issues
from orchestune.provisioning.parent import _resolve_parent_issue
from orchestune.provisioning.plan import (
    PlanMetadata,
    _load_plan,
    _parent_body,
    restore_plan_file_from_parent,
)
from orchestune.provisioning.plan_restoration import restore_plan_from_parent
from orchestune.provisioning.rendering import (
    _build_subtask_issue_body,
    _derive_labels,
    _render_issue_body,
    _subtask_id_from_body,
    validate_template_identity_marker,
)
from orchestune.provisioning.subtasks import (
    _link_subtask_relationships,
    _provision_subtask,
)

__all__ = (
    "IssuePreview",
    "PlanMetadata",
    "ProvisionResult",
    "_build_provisioning_dag",
    "_build_subtask_issue_body",
    "_derive_labels",
    "_link_subtask_relationships",
    "_load_plan",
    "_parent_body",
    "_print_result",
    "_provision_subtask",
    "_render_issue_body",
    "_resolve_parent_issue",
    "_subtask_id_from_body",
    "validate_template_identity_marker",
    "main",
    "provision_issues",
)


logger = logging.getLogger(__name__)


def provision_issues(*args: object, **kwargs: object) -> ProvisionResult:
    """Compatibility entry point for callers of ``orchestune.provisioning``."""
    return _provision_issues(*args, **kwargs)  # type: ignore[arg-type]


def _say(output: CliOutput, text: str = "", *, multiline: bool = False) -> None:
    """Write one plain line (or block) through the shared sanitizing layer."""
    output.emit(output.text_block(text, multiline=multiline))


def _print_resume_hint(plan_path: str) -> None:
    try:
        subtasks, metadata = _load_plan(plan_path)
    except Exception as error:  # noqa: BLE001 - boundary: an optional resume hint must not mask the primary provisioning error
        logger.warning("swallowed broad exception: %s", error)
        return
    known = {task.id: task.issue_number for task in subtasks if task.issue_number}
    _say(
        make_output(sys.stderr),
        f"Saved Issue numbers: parent={metadata.parent_issue_number}, "
        f"subtasks={known}; unfinished={len(subtasks) - len(known)}. "
        "Rerun the same provision command after resolving the error.",
    )


def _print_error(error: Exception) -> None:
    _say(make_output(sys.stderr), f"Error: {error}", multiline=True)


_PROGRESS_TEXT = "Provisioning Issues..."


class ProvisionProgressDisplay:
    """Own one best-effort Live; display failures never retry provisioning."""

    def __init__(self, output: CliOutput) -> None:
        self._output = output
        self._stack = ExitStack()
        self._handle: ProgressHandle | None = None
        self._description = _PROGRESS_TEXT
        self._closed = False
        self._disabled = False

    def __enter__(self) -> ProvisionProgressHook | None:
        if not self._output.policy.rich:
            return None
        try:
            self._handle = self._stack.enter_context(progress(self._output))
            self._update(self._description)
        except Exception:  # noqa: BLE001 - boundary: terminal rendering failure disables progress without interrupting provisioning
            self._disable()
        except BaseException:  # cleanup: must run on BaseException; close progress resources before re-raising cancellation
            self.close()
            raise
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def __call__(self, event: ProvisionProgress) -> None:
        if self._closed:
            return
        try:
            if event.step == "stopped":
                self.close()
                return
            if event.step == "retry-wait":
                description = (
                    f"{self._description} (retrying in {event.wait_seconds:g}s)"
                )
            else:
                phase = (
                    f"[{event.index}/{event.total}] {event.subtask_id}"
                    if event.step == "subtask"
                    else "syncing plan"
                    if event.step == "sync"
                    else event.step
                )
                self._description = f"{_PROGRESS_TEXT} {phase}"
                description = self._description
            self._update(description)
        except Exception:  # noqa: BLE001 - boundary: terminal rendering failure disables progress without interrupting provisioning
            self._disable()

    def _update(self, description: str) -> None:
        block = self._output.text_block(description, multiline=False)
        text = Text(block.plain, no_wrap=True, overflow="ellipsis")
        if self._handle is not None:
            self._handle.update(Block(block.plain, text))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._stack.close()
        except Exception:  # noqa: BLE001 - cleanup: progress renderer shutdown must not replace the provisioning result
            self._disable()

    def _disable(self) -> None:
        if self._disabled:
            return
        self._disabled = self._closed = True
        # cleanup: a broken progress renderer must not prevent the main task's
        # result from being reported.
        with suppress(Exception):
            self._stack.close()
        # cleanup: failure to clear a broken terminal renderer is best-effort.
        with suppress(Exception):
            _say(
                make_output(sys.stderr),
                "Warning: progress unavailable; continuing provision",
            )


def _print_result(result: ProvisionResult, output: CliOutput | None = None) -> None:
    """Print the outcome; decorated only on a TTY, otherwise the legacy plain text."""
    output = make_output() if output is None else output
    if output.policy.rich:
        _print_result_rich(result, output)
    else:
        _print_result_plain(result, output)


def _print_adoption_preview_plain(
    adoption: AdoptionPreviewResult, output: CliOutput
) -> None:
    for target in adoption.targets:
        status = "already_adopted" if target.already_adopted else "would adopt"
        _say(output)
        _say(output, f"=== {target.subtask_id} (#{target.issue_number}: {status}) ===")
        _say(output, f"Title: {target.title}")
        _say(output, f"Labels to add: {', '.join(target.labels_to_add)}")
        if target.appended_preview:
            _say(output, target.appended_preview, multiline=True)
        for problem in target.problems:
            _say(output, f"Problem [{problem.code}]: {problem.message}")
    if not adoption.ok:
        _say(output)
        _say(output, "Blocking problems:")
        for problem in adoption.problems:
            _say(output, f"  - {problem.message}")
    elif adoption.token is not None:
        _say(output)
        _say(output, f"Confirm token: {adoption.token}")
        _say(
            output,
            f"Apply with: orchestune provision --apply --confirm-preview {adoption.token}",
        )


def _print_preview_plain(result: ProvisionResult, output: CliOutput) -> None:
    _say(output, "Dry run: no Issues were created.")
    if result.parent_issue_number is not None:
        _say(output, f"Target parent issue: #{result.parent_issue_number}")
    if result.adoption_preview is not None:
        _print_adoption_preview_plain(result.adoption_preview, output)
    adopted_ids = (
        {t.subtask_id for t in result.adoption_preview.targets}
        if result.adoption_preview is not None
        else set()
    )
    for preview in result.previews:
        if preview.subtask_id in adopted_ids:
            continue
        status = "reuse expected" if preview.already_has_issue else "would create"
        _say(output)
        _say(output, f"=== {preview.subtask_id} ({status}) ===")
        _say(output, f"Title: {preview.title}")
        _say(output, f"Labels: {', '.join(preview.labels)}")
        _say(output, preview.body, multiline=True)


def _print_provision_ids(result: ProvisionResult, output: CliOutput) -> None:
    _say(output, f"Created: {len(result.created)}")
    for subtask_id, number in result.created.items():
        _say(output, f"  + {subtask_id} -> #{number}")
    _say(output, f"Reused: {len(result.reused)}")
    for subtask_id, number in result.reused.items():
        _say(output, f"  = {subtask_id} -> #{number}")
    _say(output)


def _print_degraded_subtasks(result: ProvisionResult, output: CliOutput) -> None:
    if result.degraded_subtask_ids:
        _say(
            output,
            "Operating mode: degraded/parent-metadata for "
            f"{len(result.degraded_subtask_ids)} subtask(s)",
        )
        for subtask_id in result.degraded_subtask_ids:
            _say(output, f"  ! {subtask_id}")
    else:
        _say(
            output,
            "Operating mode: full (native sub-issue/blocked_by relationships linked)",
        )


def _print_result_plain(result: ProvisionResult, output: CliOutput) -> None:
    if not result.applied:
        _print_preview_plain(result, output)
        return
    _say(output, f"Parent issue: #{result.parent_issue_number}")
    _print_provision_ids(result, output)
    _print_degraded_subtasks(result, output)
    if result.parent_only_subtask_ids:
        _say(output)
        _say(
            output,
            f"Error: the plan of #{result.parent_issue_number} has registered "
            f"subtasks missing from the local plan: "
            f"{', '.join(result.parent_only_subtask_ids)}",
        )
        _say(
            output,
            "No Issues were created. Restore the plan with "
            f"`orchestune provision --restore-plan {result.parent_issue_number} --apply` "
            "and rerun provision.",
        )
        return
    if not result.plan_synced:
        _say(output)
        _say(
            output,
            f"Warning: could not sync decomposition plan into #{result.parent_issue_number}'s body.",
        )
        _say(
            output,
            "The local plan file was updated, but the parent Issue body does not reflect the latest state.",
        )


def _print_adoption_preview_rich(
    adoption: AdoptionPreviewResult, output: CliOutput
) -> None:
    for target in adoption.targets:
        status = "already_adopted" if target.already_adopted else "would adopt"
        output.summary(
            Level.DRY_RUN,
            f"{target.subtask_id} (#{target.issue_number}: {status})",
            [
                ("Title", target.title),
                ("Labels to add", ", ".join(target.labels_to_add)),
            ],
        )
        if target.appended_preview:
            output.emit(output.text_block(target.appended_preview))
    if not adoption.ok:
        detail = "\n".join(problem.message for problem in adoption.problems)
        output.message(Level.FAILURE, "Blocking adoption problems", detail=detail)
    elif adoption.token is not None:
        output.summary(
            Level.DRY_RUN,
            "Adoption confirmation",
            [
                ("Confirm token", adoption.token),
                (
                    "Apply command",
                    f"orchestune provision --apply --confirm-preview {adoption.token}",
                ),
            ],
        )


def _print_preview_rich(result: ProvisionResult, output: CliOutput) -> None:
    items = []
    if result.parent_issue_number is not None:
        items.append(("Target parent issue", f"#{result.parent_issue_number}"))
    output.summary(Level.DRY_RUN, "Dry run: no Issues were created", items)
    if result.adoption_preview is not None:
        _print_adoption_preview_rich(result.adoption_preview, output)
    adopted_ids = (
        {t.subtask_id for t in result.adoption_preview.targets}
        if result.adoption_preview is not None
        else set()
    )
    for preview in result.previews:
        if preview.subtask_id in adopted_ids:
            continue
        status = "reuse expected" if preview.already_has_issue else "would create"
        output.summary(
            Level.DRY_RUN,
            f"{preview.subtask_id} ({status})",
            [("Title", preview.title), ("Labels", ", ".join(preview.labels))],
        )
        output.emit(output.text_block(preview.body))


def _print_outcome_rich(result: ProvisionResult, output: CliOutput) -> None:
    number = result.parent_issue_number
    if result.parent_only_subtask_ids:
        level = Level.FAILURE
    elif result.plan_synced:
        level = Level.SUCCESS
    else:
        level = Level.WARNING
    output.summary(
        level,
        f"Parent issue: #{number}",
        [("Created", str(len(result.created))), ("Reused", str(len(result.reused)))],
    )
    rows = [("created", sid, f"#{n}") for sid, n in result.created.items()]
    rows += [("reused", sid, f"#{n}") for sid, n in result.reused.items()]
    if rows:
        output.table(("Result", "Subtask", "Issue"), rows, title="Issues")


def _print_result_rich(result: ProvisionResult, output: CliOutput) -> None:
    if not result.applied:
        _print_preview_rich(result, output)
        return
    _print_outcome_rich(result, output)
    if result.degraded_subtask_ids:
        output.message(
            Level.WARNING,
            "Operating mode: degraded/parent-metadata for "
            f"{len(result.degraded_subtask_ids)} subtask(s)",
            detail="\n".join(result.degraded_subtask_ids),
        )
    else:
        output.message(
            Level.SUCCESS,
            "Operating mode: full (native sub-issue/blocked_by relationships linked)",
        )
    number = result.parent_issue_number
    if result.parent_only_subtask_ids:
        output.message(
            Level.FAILURE,
            f"the plan of #{number} has registered subtasks missing from the local plan: "
            f"{', '.join(result.parent_only_subtask_ids)}",
            detail="No Issues were created. Restore the plan with "
            f"`orchestune provision --restore-plan {number} --apply` and rerun provision.",
        )
        return
    if not result.plan_synced:
        output.message(
            Level.WARNING,
            f"could not sync decomposition plan into #{number}'s body.",
            detail="The local plan file was updated, but the parent Issue body "
            "does not reflect the latest state.",
        )


def _add_connector_preview_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--connector-preview-json",
        action="store_true",
        help="emit machine-readable v2 connector preview or frozen envelope JSON",
    )
    parser.add_argument(
        "--repo",
        type=str,
        default=None,
        metavar="OWNER/REPO",
        help="target repository slug for --connector-preview-json",
    )
    parser.add_argument(
        "--approved",
        action="store_true",
        help="freeze a complete-observation preview into an approved_plan envelope",
    )
    parser.add_argument(
        "--expected-digest",
        type=str,
        default=None,
        help="independently retained approval digest for freeze/reconcile/verify",
    )


def _add_connector_reconcile_verify_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--connector-reconcile-json",
        action="store_true",
        help="reconcile a connector plan JSON against an observation JSON and emit the next action",
    )
    parser.add_argument(
        "--connector-verify-json",
        action="store_true",
        help="verify a connector plan JSON against an observation JSON and emit classification JSON",
    )
    parser.add_argument(
        "--plan-json",
        type=str,
        default=None,
        help="path to connector preview plan JSON for reconcile/verify",
    )
    parser.add_argument(
        "--observation-json",
        type=str,
        default=None,
        help="path to connector observation JSON for preview/reconcile/verify",
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="orchestune provision",
        description="Create GitHub Issues from decomposition_plan.md.",
    )
    parser.add_argument("--plan", default="decomposition_plan.md")
    parser.add_argument("--template", default=".github/issue_template.md")
    add_apply_switch(parser, help="create Issues or write the restored plan file")
    parser.add_argument("--parent-issue", type=int, default=None)
    parser.add_argument(
        "--restore-plan", type=int, metavar="PARENT_ISSUE", default=None
    )
    parser.add_argument(
        "--confirm-preview",
        type=str,
        default=None,
        help="confirmation token required when applying plans containing issue_source: adopted subtasks",
    )
    parser.add_argument(
        "--init-from-issues",
        type=str,
        default=None,
        metavar="N1,N2,...",
        help="generate a read-only draft plan from existing open Issue numbers",
    )
    _add_connector_preview_args(parser)
    _add_connector_reconcile_verify_args(parser)
    return parser


def _parse_init_issue_numbers(raw: str) -> list[int]:
    tokens = [part.strip() for part in raw.split(",")]
    if not raw.strip() or any(not tok for tok in tokens):
        raise ConfigError(
            f"--init-from-issues must be a comma-separated list of positive integers: {raw!r}"
        )
    numbers: list[int] = []
    for tok in tokens:
        try:
            num = int(tok)
        except ValueError as exc:
            raise ConfigError(
                f"invalid issue number in --init-from-issues: {tok!r}"
            ) from exc
        if num <= 0:
            raise ConfigError(
                f"--init-from-issues requires positive issue numbers, got {num}"
            )
        numbers.append(num)
    return numbers


def _init_from_issues(args: argparse.Namespace, output: CliOutput) -> None:
    if args.restore_plan is not None or args.apply:
        raise ConfigError(
            "--init-from-issues cannot be combined with --restore-plan or --apply"
        )
    numbers = _parse_init_issue_numbers(args.init_from_issues)
    out = init_plan_from_issues(
        GitHubForge(), numbers, args.plan, parent_issue=args.parent_issue
    )
    _say(
        output,
        f"Initialized draft decomposition plan at {out} from {len(numbers)} issue(s)",
    )


def _restore_plan(args: argparse.Namespace, output: CliOutput) -> None:
    forge = GitHubForge()
    number = args.restore_plan
    if args.apply:
        out = restore_plan_file_from_parent(
            forge, number, args.plan, template_path=args.template
        )
        _say(
            output, f"Successfully restored decomposition plan from #{number} to {out}"
        )
    else:
        restore_plan_from_parent(forge, number, template_path=args.template)
        _say(
            output,
            f"Dry run: would restore decomposition plan from #{number} to {args.plan}",
        )


def _check_connector_mode_exclusivity(args: argparse.Namespace) -> None:
    modes = sum(
        bool(flag)
        for flag in (
            args.connector_preview_json,
            args.connector_reconcile_json,
            args.connector_verify_json,
        )
    )
    if modes > 1:
        raise ConfigError(
            "--connector-preview-json, --connector-reconcile-json, and "
            "--connector-verify-json are mutually exclusive"
        )


def _read_raw_observation(path: str) -> ObservationEnvelope:
    return decode_observation_envelope(Path(path).read_text(encoding="utf-8"))


def _read_raw_approved_plan(path: str) -> ApprovedPlanEnvelope:
    return decode_approved_plan_envelope(Path(path).read_text(encoding="utf-8"))


def _emit_connector_preview(args: argparse.Namespace, output: CliOutput) -> int:
    if args.apply or args.restore_plan is not None or args.init_from_issues is not None:
        raise ConfigError(
            "--connector-preview-json cannot be combined with --apply, --restore-plan, or --init-from-issues"
        )
    if not args.repo:
        raise ConfigError("--connector-preview-json requires --repo OWNER/REPO")
    observation: ObservationEnvelope | None = None
    if args.observation_json:
        try:
            observation = _read_raw_observation(args.observation_json)
        except EnvelopeDecodeError as exc:
            blocked = ConnectorBlockedResult(
                repo=args.repo, blocking_reasons=(f"invalid_observation:{exc.code}",)
            )
            output.payload(blocked.to_json())
            return 1
        except OSError as exc:
            blocked = ConnectorBlockedResult(
                repo=args.repo, blocking_reasons=(f"observation_read_error:{exc}",)
            )
            output.payload(blocked.to_json())
            return 1
    result = build_connector_provision_preview(
        args.plan,
        repo=args.repo,
        template_path=args.template,
        repo_root=resolve_repo_root(args.plan),
        parent_issue=args.parent_issue,
        observation=observation,
        approval=ConnectorApprovalOptions(
            approved=args.approved,
            expected_digest=args.expected_digest,
        ),
    )
    if isinstance(result, ApprovedPlanEnvelope):
        output.payload(serialize_envelope(result))
        return 0
    if isinstance(result, ConnectorPreviewEnvelope):
        output.payload(result.to_json())
        return 0
    if isinstance(result, ConnectorDraftPreview):
        output.payload(result.to_json())
        non_obs = tuple(
            r for r in result.blocking_reasons if r != "observation_required"
        )
        return 1 if non_obs else 0
    output.payload(result.to_json())
    return 1


def _load_connector_inputs(
    args: argparse.Namespace,
) -> tuple[ApprovedPlanEnvelope, ObservationEnvelope]:
    if not args.plan_json or not args.observation_json:
        raise ConfigError(
            "connector reconcile/verify requires both --plan-json and --observation-json"
        )
    if not args.expected_digest:
        raise ConfigError("connector reconcile/verify requires --expected-digest")
    if args.apply or args.restore_plan is not None or args.init_from_issues is not None:
        raise ConfigError(
            "connector reconcile/verify cannot be combined with --apply, --restore-plan, or --init-from-issues"
        )
    return (
        _read_raw_approved_plan(args.plan_json),
        _read_raw_observation(args.observation_json),
    )


def _emit_connector_reconcile(args: argparse.Namespace, output: CliOutput) -> int:
    try:
        plan, observation = _load_connector_inputs(args)
    except ConfigError as exc:
        output.payload(
            make_stopped_reconcile_result((f"invalid_cli_input:{exc}",)).to_json()
        )
        return 1
    except EnvelopeDecodeError as exc:
        output.payload(
            make_stopped_reconcile_result((f"invalid_envelope:{exc.code}",)).to_json()
        )
        return 1
    except OSError as exc:
        output.payload(
            make_stopped_reconcile_result((f"input_read_error:{exc}",)).to_json()
        )
        return 1
    result = reconcile_connector_provision(
        plan, observation, expected_digest=args.expected_digest
    )
    output.payload(result.to_json())
    return 0 if result.status in ("ready", "complete") else 1


def _emit_connector_verify(args: argparse.Namespace, output: CliOutput) -> int:
    try:
        plan, observation = _load_connector_inputs(args)
    except ConfigError as exc:
        output.payload(
            make_incomplete_verify_result((f"invalid_cli_input:{exc}",)).to_json()
        )
        return 1
    except EnvelopeDecodeError as exc:
        output.payload(
            make_incomplete_verify_result((f"invalid_envelope:{exc.code}",)).to_json()
        )
        return 1
    except OSError as exc:
        output.payload(
            make_incomplete_verify_result((f"input_read_error:{exc}",)).to_json()
        )
        return 1
    result = verify_connector_provision(
        plan, observation, expected_digest=args.expected_digest
    )
    output.payload(result.to_json())
    return 0 if result.classification in ("complete", "degraded") else 1


def main(argv: Sequence[str] | None = None) -> None:
    args = _build_arg_parser().parse_args(argv)
    output = make_output()
    connector_mode = bool(
        args.connector_preview_json
        or args.connector_reconcile_json
        or args.connector_verify_json
    )
    try:
        _check_connector_mode_exclusivity(args)
        if args.connector_preview_json:
            raise SystemExit(_emit_connector_preview(args, output))
        if args.connector_reconcile_json:
            raise SystemExit(_emit_connector_reconcile(args, output))
        if args.connector_verify_json:
            raise SystemExit(_emit_connector_verify(args, output))
        if args.init_from_issues is not None:
            _init_from_issues(args, output)
            raise SystemExit(0)
        if args.restore_plan is not None:
            _restore_plan(args, output)
            raise SystemExit(0)
        with ProvisionProgressDisplay(output) as hook:
            result = _provision_issues(
                args.plan,
                forge=GitHubForge(),
                apply=args.apply,
                template_path=args.template,
                repo_root=resolve_repo_root(args.plan),
                parent_issue=args.parent_issue,
                confirm_preview=args.confirm_preview,
                on_progress=hook,
            )
    except ConfigError as error:
        _print_error(error)
        raise SystemExit(2) from error
    except Exception as error:  # noqa: BLE001 - boundary: report unexpected provisioning failures and preserve the resume hint
        _print_error(error)
        if args.init_from_issues is None and not connector_mode:
            _print_resume_hint(args.plan)
        raise SystemExit(1) from error
    _print_result(result, output)
    if (
        not result.applied
        and result.adoption_preview is not None
        and not result.adoption_preview.ok
    ):
        raise SystemExit(1)
    # #664: 同期に失敗した実行を成功終了させると、「provisionは通ったのに親Issue
    # だけ古い」状態が検知されないまま残る（本文サイズ超過や書き込み拒否など）。
    raise SystemExit(3 if result.applied and not result.plan_synced else 0)
