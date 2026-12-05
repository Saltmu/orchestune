from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from scripts.wait_for_review import (
    EXIT_ACQUIRED,
    _find_existing_trigger_comment,
    _get_latest_review_round,
    _mark_review_trigger,
    wait_for_review,
)
from tests.wait_for_review_contract_support import (
    _jev_offline_context,
    _jev_state,
    stub_no_network_sha_lookups,
)


@pytest.fixture(autouse=True)
def _no_network_sha_lookups(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_no_network_sha_lookups(monkeypatch)


def test_context_is_lazy_cached_and_disabled_without_key(monkeypatch):
    from scripts.jev_context import JevReviewContext
    from scripts.wait_for_review import _extract_review_result

    state = {
        "reviews": [{"body": "bug", "user": {"login": "claude"}}],
        "inline_comments": [
            {"body": "bug", "path": "a.py", "line": 1, "user": {"login": "claude"}}
        ],
    }
    cache = {}
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    with patch("scripts.wait_for_review.collect_review_context") as collect:
        _extract_review_result(state, "claude", pr_number=3, context_cache=cache)
        collect.assert_not_called()
    monkeypatch.setenv("JEV_API_KEY", "test-key")
    with (
        patch(
            "scripts.wait_for_review.collect_review_context",
            return_value=JevReviewContext(),
        ) as collect,
        patch(
            "scripts.wait_for_review.evaluate_review_findings",
            side_effect=lambda items, **kwargs: {"kept": items, "jev_evaluations": []},
        ) as filtering,
    ):
        _extract_review_result(state, "claude", pr_number=3, context_cache=cache)
        _extract_review_result(state, "claude", pr_number=3, context_cache=cache)
        collect.assert_called_once_with(3)
        assert filtering.call_args.kwargs["context"] is cache[3]


@pytest.mark.parametrize("route", ["immediate", "polling", "offline"])
def test_three_routes_use_same_context_policy_and_never_drop_the_finding(
    route, monkeypatch, tmp_path
):
    """All three acquisition routes must run the same Jev context policy AND
    must never remove the finding from the contract just because Jev marked
    it speculative -- only `jev_evaluations` records that decision."""
    from scripts.jev_context import JevReviewContext
    from scripts.jev_filter import JevFindingEvaluation
    from scripts.wait_for_review import _check_immediate_review_result, main

    monkeypatch.setenv("JEV_API_KEY", "test-key")
    monkeypatch.setenv("JEV_LOG_PATH", str(tmp_path / "jev.jsonl"))
    state = _jev_state()
    review = JevReviewContext(pr={"head_sha": "a" * 40, "base_sha": "b" * 40})
    evaluation = JevFindingEvaluation(
        0.99, "HIGH", applicability="SPECULATIVE", applicability_confidence=0.95
    )
    with (
        patch(
            "scripts.jev_filter.evaluate_finding_with_jev", return_value=evaluation
        ) as evaluate,
        patch(
            "scripts.jev_context._read_blob",
            return_value='"""Only documented trusted local config inputs are used."""\npass',
        ),
        patch(
            "scripts.wait_for_review.collect_review_context", return_value=review
        ) as collect,
    ):
        if route == "immediate":
            result = _check_immediate_review_result(
                state, "claude", "2026-09-27T00:00:00Z", 1, pr_number=5
            )
            assert result is not None
            assert result["acquisition_status"] == "acquired"
            assert len(result["inline_comments"]) == 1
            assert result["jev_evaluations"][0]["decision"] == "filtered"
            assert result["jev_evaluations"][0]["decision_reason"] == "speculative"
        elif route == "polling":
            with (
                patch(
                    "scripts.wait_for_review._get_initial_pr_data",
                    return_value={
                        "issue_comments": [],
                        "reviews": [],
                        "inline_comments": [],
                    },
                ),
                patch("scripts.wait_for_review._get_pr_data", return_value=state),
            ):
                result = wait_for_review(5, post_trigger=False)
            assert result["acquisition_status"] == "acquired"
            assert len(result["inline_comments"]) == 1
            assert result["jev_evaluations"][0]["decision"] == "filtered"
        else:
            state["context"] = _jev_offline_context()
            path = tmp_path / "state.json"
            path.write_text(json.dumps(state))
            with (
                patch(
                    "sys.argv",
                    ["wait", "--bot-name", "claude", "--review-state-file", str(path)],
                ),
                pytest.raises(SystemExit) as exc,
            ):
                main()
            # Findings are never dropped, so acquisition is still Exit 0 even
            # though Jev marked the sole finding filtered.
            assert exc.value.code == EXIT_ACQUIRED
            collect.assert_not_called()
        assert evaluate.call_args.kwargs["context"]["code"]["commit_sha"] == "a" * 40
        record = json.loads((tmp_path / "jev.jsonl").read_text())
        assert record["decision_reason"] == "speculative"


def test_offline_with_key_never_fetches_missing_context(monkeypatch, tmp_path):
    from scripts.jev_filter import JevFindingEvaluation
    from scripts.wait_for_review import main

    monkeypatch.setenv("JEV_API_KEY", "test-key")
    monkeypatch.setenv("JEV_LOG_PATH", str(tmp_path / "jev.jsonl"))
    output_path = tmp_path / "review-result.json"
    path = tmp_path / "state.json"
    path.write_text(json.dumps(_jev_state()))
    evaluation = JevFindingEvaluation(
        0.99, "HIGH", applicability="SPECULATIVE", applicability_confidence=0.95
    )
    with (
        patch("scripts.jev_filter.evaluate_finding_with_jev", return_value=evaluation),
        patch("scripts.jev_context.subprocess.run") as run,
        patch(
            "sys.argv",
            [
                "wait",
                "--bot-name",
                "claude",
                "--review-state-file",
                str(path),
                "--output-file",
                str(output_path),
            ],
        ),
        pytest.raises(SystemExit) as exc,
    ):
        main()
    # No context was supplied for this finding, so SPECULATIVE exclusion's
    # provenance requirements are unmet and Jev falls back to validity/impact
    # (HIGH, validity 0.99 >= threshold) -> kept. Acquisition is Exit 0 either
    # way; what must hold is that offline never shells out to git for context.
    assert exc.value.code == EXIT_ACQUIRED
    run.assert_not_called()
    saved = json.loads(output_path.read_text(encoding="utf-8"))
    assert saved["jev_evaluations"][0]["decision"] == "kept"
    assert saved["jev_evaluations"][0]["decision_reason"] == "accepted"


def test_offline_explicit_incomplete_section_is_not_exit_0(tmp_path):
    """A partial MCP/App snapshot that explicitly declares a section
    missing/error/truncated must not report a trustworthy acquired result,
    even though some content was found (Codex PR #1114 round 1 finding)."""
    from scripts.wait_for_review import EXIT_NO_RESULT, main

    state = _jev_state()
    state["completeness"] = {
        "issue_comments": "complete",
        "reviews": "complete",
        "inline_comments": "truncated",
    }
    path = tmp_path / "state.json"
    path.write_text(json.dumps(state), encoding="utf-8")

    with (
        patch(
            "sys.argv",
            ["wait", "--bot-name", "claude", "--review-state-file", str(path)],
        ),
        pytest.raises(SystemExit) as exc,
    ):
        main()

    assert exc.value.code == EXIT_NO_RESULT


def test_offline_unenumerated_incomplete_status_is_also_not_exit_0(tmp_path):
    """Any explicitly-supplied non-"complete" status (not just the enumerated
    missing/error/truncated spellings, e.g. "partial") downgrades the result
    (Codex PR #1114 round 2 finding)."""
    from scripts.wait_for_review import EXIT_NO_RESULT, main

    state = _jev_state()
    state["completeness"] = {
        "issue_comments": "complete",
        "reviews": "complete",
        "inline_comments": "partial",
    }
    path = tmp_path / "state.json"
    path.write_text(json.dumps(state), encoding="utf-8")

    with (
        patch(
            "sys.argv",
            ["wait", "--bot-name", "claude", "--review-state-file", str(path)],
        ),
        pytest.raises(SystemExit) as exc,
    ):
        main()

    assert exc.value.code == EXIT_NO_RESULT


def test_offline_sparse_completeness_treats_omitted_sections_as_incomplete(tmp_path):
    """A caller-supplied completeness dict that omits a required section must
    not be read as an implicit "complete" for that section -- an omitted
    section is indistinguishable from one fetched empty (Codex PR #1114
    round 3 finding)."""
    from scripts.wait_for_review import EXIT_NO_RESULT, main

    state = _jev_state()
    # Only declares `reviews`; `issue_comments`/`inline_comments` are omitted.
    state["completeness"] = {"reviews": "complete"}
    path = tmp_path / "state.json"
    path.write_text(json.dumps(state), encoding="utf-8")

    with (
        patch(
            "sys.argv",
            ["wait", "--bot-name", "claude", "--review-state-file", str(path)],
        ),
        pytest.raises(SystemExit) as exc,
    ):
        main()

    assert exc.value.code == EXIT_NO_RESULT


def test_offline_malformed_completeness_value_is_also_not_exit_0(tmp_path):
    """An explicitly-supplied but non-object `completeness` value (null, a
    list, a string) is a positive-but-malformed declaration and must not be
    read as the legacy "key absent" case, which alone preserves Exit 0
    (Codex PR #1114 round 4 finding)."""
    from scripts.wait_for_review import EXIT_NO_RESULT, main

    state = _jev_state()
    state["completeness"] = None
    path = tmp_path / "state.json"
    path.write_text(json.dumps(state), encoding="utf-8")

    with (
        patch(
            "sys.argv",
            ["wait", "--bot-name", "claude", "--review-state-file", str(path)],
        ),
        pytest.raises(SystemExit) as exc,
    ):
        main()

    assert exc.value.code == EXIT_NO_RESULT


def test_offline_unknown_completeness_still_exits_acquired(tmp_path):
    """The default "unknown" completeness (no metadata supplied) must keep
    working for legacy callers -- only an *explicit* incomplete declaration
    downgrades the result, per issue #1099's "旧入力形式の読み込みは維持する"."""
    from scripts.wait_for_review import main

    state = _jev_state()
    path = tmp_path / "state.json"
    path.write_text(json.dumps(state), encoding="utf-8")

    with (
        patch(
            "sys.argv",
            ["wait", "--bot-name", "claude", "--review-state-file", str(path)],
        ),
        pytest.raises(SystemExit) as exc,
    ):
        main()

    assert exc.value.code == EXIT_ACQUIRED


# --- #1207: a reused reply body keeps trigger round/head detection intact ------


def test_reply_marker_coexists_with_trigger_markers_in_reused_body():
    from orchestune.review.markers import is_review_reply, review_reply_marker
    from scripts.wait_for_review import (
        _is_trigger_comment,
        extract_review_result,
    )

    reused = f"{review_reply_marker()}\n@claude review\nRound 1 judgments"
    body = _mark_review_trigger(reused, "claude", round_num=2)
    assert body.startswith(review_reply_marker())
    assert is_review_reply(body)  # even so, the trigger is excluded as a trigger

    trigger = {
        "id": 7,
        "body": body,
        "user": {"login": "claude[bot]"},
        "created_at": "2026-10-03T00:00:00Z",
    }
    data = {"issue_comments": [trigger], "reviews": [], "inline_comments": []}
    assert _is_trigger_comment(trigger, "claude", round_num=2)
    assert _get_latest_review_round(data, "claude") == 2
    assert _find_existing_trigger_comment(data, "claude", 2) is trigger
    assert extract_review_result(data, "claude", exclude_ids={7}) is None
    assert extract_review_result(data, "claude") is None


_RESULT_KEYS = (
    "schema_version acquisition_status reason repository pr_number reviewer "
    "round trigger_id triggered_at requested_head_sha reviewed_head_sha "
    "current_head_sha review_target_sha review_target_sha_source review_items "
    "review_body inline_comments jev_evaluations completeness timestamp"
).split()


def test_review_result_record_keeps_key_order_and_defaults():
    from orchestune.review.acquisition import (
        ACQUISITION_UNAVAILABLE,
        SCHEMA_VERSION,
        review_result_record,
        reviewed_head_sha,
    )

    record = review_result_record(completeness={"issue_comments": "unknown"})
    assert tuple(record) == tuple(_RESULT_KEYS)
    assert record["schema_version"] == SCHEMA_VERSION
    assert record["acquisition_status"] == ACQUISITION_UNAVAILABLE
    assert record["review_target_sha_source"] == "unknown"
    assert record["review_body"] == "" and record["reason"] == ""
    fresh = review_result_record(completeness={"issue_comments": "complete"})
    record["review_items"].append({"id": 1})
    assert (
        fresh["review_items"] == []
        and fresh["inline_comments"] is not record["inline_comments"]
    )
    with pytest.raises(ValueError, match="unknown"):
        review_result_record(completeness={}, not_a_field=True)
    with pytest.raises(ValueError, match="completeness"):
        review_result_record()
    diagnostic = review_result_record(
        completeness={"issue_comments": "complete"},
        reason_code="review_timeout",
        exit_code=20,
        wait_diagnostics={"elapsed_seconds": 1},
    )
    assert tuple(diagnostic) == (
        *_RESULT_KEYS[:3],
        "reason_code",
        "exit_code",
        *_RESULT_KEYS[3:],
        "wait_diagnostics",
    )
    current = {"kind": "review", "provenance": "current", "commit_id": "a" * 40}
    assert (
        reviewed_head_sha(
            [
                current,
                {"kind": "comment", "provenance": "current", "commit_id": "b" * 40},
            ]
        )
        == "a" * 40
    )
    assert reviewed_head_sha([current, {**current, "commit_id": "b" * 40}]) is None


@pytest.mark.integration
def test_wait_for_review_help_text_is_unchanged():
    """\
    usage: wait_for_review.py [-h] [--pr PR]
                              [--review-state-file REVIEW_STATE_FILE]
                              [--validate-request]
                              [--max-snapshot-age MAX_SNAPSHOT_AGE]
                              [--timeout TIMEOUT] [--stall-grace STALL_GRACE]
                              [--interval INTERVAL] --bot-name {claude,codex,skip}
                              [--body BODY] [--body-file BODY_FILE] [--no-post]
                              [--max-rounds MAX_ROUNDS]
                              [--max-retries MAX_RETRIES] [--round ROUND]
                              [--jev-threshold JEV_THRESHOLD]
                              [--output-file OUTPUT_FILE] [--switch-reviewer]
                              [--repair-trigger-markers]

    Trigger and detect AI review activity on a GitHub PR in a single blocking
    process.

    options:
      -h, --help            show this help message and exit
      --pr PR               Pull Request number to watch (required unless
                            --review-state-file is used)
      --review-state-file REVIEW_STATE_FILE
                            Path to a snapshot_version 1 review snapshot fetched
                            through GitHub MCP (or a legacy raw snapshot); one
                            non-posting, non-polling evaluation that never invokes
                            gh
      --validate-request    With --review-state-file: validate the previous
                            round's judgments in --body-file before the MCP client
                            posts one combined comment; writes a receipt and never
                            posts
      --max-snapshot-age MAX_SNAPSHOT_AGE
                            Offline only: maximum snapshot age in seconds
                            (positive; default 300)
      --timeout TIMEOUT     Online only: maximum time to wait in seconds (default:
                            1800)
      --stall-grace STALL_GRACE
                            Online only: seconds an in-progress tracker comment
                            may stay unchanged before it is treated as stalled
                            rather than slow (default: 600)
      --interval INTERVAL   Online only: polling interval in seconds (default: 5)
      --bot-name {claude,codex,skip}
                            Explicit reviewer selection (skip records a blocked
                            human-review choice)
      --body BODY           Online only: custom comment body to post when
                            triggering review
      --body-file BODY_FILE
                            Path to the review-reply file with the previous
                            round's judgments (online: also the trigger body to
                            post)
      --no-post             Skip posting a review trigger comment and only wait
                            for activity
      --max-rounds MAX_ROUNDS
                            Maximum number of review rounds allowed (default: 5;
                            offline accepts 1-5, counted PR-wide)
      --max-retries MAX_RETRIES
                            Online only: maximum retry attempts on transient
                            failures (default: 1)
      --round ROUND         Explicit review round number (default: auto-detected
                            from PR comments; offline: a posted round to evaluate,
                            or the next round for --validate-request)
      --jev-threshold JEV_THRESHOLD
                            Validity threshold for Jev finding filter (default:
                            0.7 or JEV_THRESHOLD env)
      --output-file OUTPUT_FILE
                            Write the complete machine-readable acquisition result
                            (or the --validate-request receipt) as JSON to this
                            path. A write failure exits non-zero, even if
                            acquisition itself succeeded.
      --switch-reviewer     With --validate-request only: allow a reviewer change
                            on explicit user instruction
      --repair-trigger-markers
                            Online only: retry retiring verified replacement
                            ancestors; never re-post the replacement
    """
    import inspect
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, "scripts/wait_for_review.py", "--help"],
        check=True,
        capture_output=True,
        text=True,
    )
    expected = inspect.cleandoc(test_wait_for_review_help_text_is_unchanged.__doc__)
    assert result.stdout == expected + "\n"
