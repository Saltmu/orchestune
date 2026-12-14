"""Unit tests for GitHubIssueCommentMixin.list_issue_comments_batch."""

from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest

from orchestune.forge import GitHubForge


def _gql_comment(
    db_id: int | str,
    body: str,
    *,
    url: str = "https://github.com/o/r/issues/1#issuecomment-1",
    created_at: str = "2026-01-01T00:00:00Z",
    updated_at: str = "2026-01-01T00:00:00Z",
) -> dict[str, Any]:
    return {
        "fullDatabaseId": db_id,
        "url": url,
        "createdAt": created_at,
        "updatedAt": updated_at,
        "body": body,
    }


def _gql_issue(
    number: int,
    nodes: list[dict[str, Any]],
    *,
    has_next_page: bool = False,
) -> dict[str, Any]:
    return {
        "number": number,
        "comments": {
            "pageInfo": {"hasNextPage": has_next_page},
            "nodes": nodes,
        },
    }


def test_batch_empty_input_makes_no_gh_calls(forge: GitHubForge, gh_run) -> None:
    assert forge.list_issue_comments_batch([]) == {}
    gh_run.assert_not_called()


def test_batch_rejects_invalid_issue_number_before_gh(
    forge: GitHubForge, gh_run
) -> None:
    with pytest.raises(ValueError):
        forge.list_issue_comments_batch([1, 0])
    gh_run.assert_not_called()


def test_batch_converts_fields_dedups_and_handles_out_of_order_aliases(
    forge: GitHubForge, gh_run
) -> None:
    payload = {
        "data": {
            "repository": {
                "i1": _gql_issue(
                    20,
                    [
                        _gql_comment(
                            9_007_199_254_740_993,
                            "edited body",
                            url="https://github.com/o/r/issues/20#issuecomment-9007199254740993",
                            created_at="2026-01-01T00:00:00Z",
                            updated_at="2026-01-02T03:04:05Z",
                        )
                    ],
                ),
                "i0": _gql_issue(10, []),
            }
        }
    }
    gh_run.stdout(json.dumps(payload))

    result = forge.list_issue_comments_batch([10, 20, 10])

    assert result == {
        10: [],
        20: [
            {
                "id": 9_007_199_254_740_993,
                "html_url": "https://github.com/o/r/issues/20#issuecomment-9007199254740993",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-02T03:04:05Z",
                "body": "edited body",
            }
        ],
    }
    gh_run.assert_called_once()
    argv = gh_run.call_args.args[0]
    assert argv[:3] == ["gh", "api", "graphql"]
    assert "n0=10" in argv
    assert "n1=20" in argv
    assert "n2=10" not in argv


def test_batch_chunks_by_ten(forge: GitHubForge, gh_run) -> None:
    numbers = list(range(1, 22))
    gh_run.stdout_sequence(
        json.dumps(
            {
                "data": {
                    "repository": {
                        f"i{idx}": _gql_issue(num, [])
                        for idx, num in enumerate(numbers[:10])
                    }
                }
            }
        ),
        json.dumps(
            {
                "data": {
                    "repository": {
                        f"i{idx}": _gql_issue(num, [])
                        for idx, num in enumerate(numbers[10:20])
                    }
                }
            }
        ),
        json.dumps({"data": {"repository": {"i0": _gql_issue(21, [])}}}),
    )

    result = forge.list_issue_comments_batch(numbers)

    assert len(result) == 21
    assert gh_run.call_count == 3


def test_batch_excludes_has_next_page_mismatch_invalid_and_partial_errors(
    forge: GitHubForge, gh_run
) -> None:
    payload = {
        "data": {
            "repository": {
                "i0": _gql_issue(1, [_gql_comment(101, "ok")]),
                "i1": _gql_issue(2, [_gql_comment(102, "p1")], has_next_page=True),
                "i2": _gql_issue(999, [_gql_comment(103, "wrong number")]),
                "i3": _gql_issue(4, [_gql_comment("IC_opaque", "bad id")]),
                "i4": None,
                "i5": _gql_issue(6, [_gql_comment(106, "partial error")]),
            }
        },
        "errors": [{"message": "timed out", "path": ["repository", "i5", "comments"]}],
    }
    gh_run.stdout(json.dumps(payload))

    result = forge.list_issue_comments_batch([1, 2, 3, 4, 5, 6])

    assert list(result) == [1]
    assert result[1][0]["id"] == 101


def test_batch_drops_chunk_on_bad_json_or_unscoped_error(
    forge: GitHubForge, gh_run
) -> None:
    gh_run.stdout_sequence(
        "{not json",
        json.dumps(
            {
                "data": {"repository": {"i0": _gql_issue(1, [])}},
                "errors": [{"message": "boom"}],
            }
        ),
    )

    assert forge.list_issue_comments_batch([1, 2]) == {}
    assert forge.list_issue_comments_batch([1, 2]) == {}


def test_batch_marks_graphql_unavailable_and_skips_later_calls(
    forge: GitHubForge, gh_run
) -> None:
    gh_run.side_effect = subprocess.CalledProcessError(
        1,
        ["gh", "api", "graphql"],
        stderr="gh: HTTP 403 Forbidden (https://api.github.com/graphql)",
    )

    assert forge.list_issue_comments_batch([1, 2]) == {}
    assert forge._graphql_unavailable is True

    gh_run.reset_mock()
    assert forge.list_issue_comments_batch([3, 4]) == {}
    gh_run.assert_not_called()


@pytest.mark.parametrize(
    "stderr",
    [
        "HTTP 401: Bad credentials",
        "API rate limit exceeded for user",
        "gh: HTTP 403 Forbidden: API rate limit exceeded (https://api.github.com/graphql)",
    ],
)
def test_batch_reraises_auth_and_rate_limit_failures(
    forge: GitHubForge, gh_run, stderr: str
) -> None:
    gh_run.side_effect = subprocess.CalledProcessError(
        1, ["gh", "api", "graphql"], stderr=stderr
    )

    with pytest.raises(subprocess.CalledProcessError):
        forge.list_issue_comments_batch([1, 2])
    assert forge._graphql_unavailable is False


def test_batch_returns_empty_on_transient_cli_failure_without_locking_graphql_off(
    forge: GitHubForge, gh_run
) -> None:
    gh_run.side_effect = subprocess.CalledProcessError(
        1, ["gh", "api", "graphql"], stderr="HTTP 502 Bad Gateway"
    )

    assert forge.list_issue_comments_batch([1, 2]) == {}
    assert forge._graphql_unavailable is False


def test_batch_parses_partial_stdout_when_gh_exits_nonzero(
    forge: GitHubForge, gh_run
) -> None:
    partial_payload = {
        "data": {
            "repository": {
                "i0": _gql_issue(
                    1,
                    [
                        _gql_comment(
                            101, "Implement authentication support and rate limit docs"
                        )
                    ],
                ),
                "i1": None,
            }
        },
        "errors": [{"message": "timed out", "path": ["repository", "i1"]}],
    }
    gh_run.side_effect = subprocess.CalledProcessError(
        1,
        ["gh", "api", "graphql"],
        output=json.dumps(partial_payload),
        stderr="gh: timed out (exit status 1)",
    )

    result = forge.list_issue_comments_batch([1, 2])

    assert list(result) == [1]
    assert result[1][0]["id"] == 101
    assert forge._graphql_unavailable is False
