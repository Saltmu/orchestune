"""Rebuild collects one snapshot and keeps the previous index on failure."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from orchestune.context.fetch import FetchRequest, fetch_context
from orchestune.context.storage import open_context_index, rebuild_context_index
from orchestune.forge import GitHubForge
from orchestune.models import IssueRecord
from orchestune.outcome_record import OutcomeRecord
from tests.fake_forge_support import FakeForge


def _issue(number: int, title: str, *, parent: int | None = None) -> IssueRecord:
    footprint = (
        "```yaml\n"
        f"subtask_id: task-{number}\n"
        "footprint:\n"
        "  - orchestune/context/search.py\n"
        "symbols:\n"
        "  - search_artifacts\n"
        "task_kind: feat\n"
        "depends_on: []\n"
        "```\n"
    )
    return IssueRecord(
        number=number,
        title=title,
        body=f"{title}\n{footprint}",
        labels=(),
        created_at=f"2026-01-0{number}T00:00:00Z",
        parent=None if parent is None else {"number": parent},
    )


def _forge(*issues: IssueRecord) -> FakeForge:
    forge = FakeForge()
    for issue in issues:
        forge.issues[issue.number] = issue
        forge.create_issue_comment(
            issue.number,
            OutcomeRecord(
                result="done",
                issue=issue.number,
                completion_id=f"completion-{issue.number}",
                ci="pass",
            ).render(),
        )
    return forge


def _publish(tmp_path: Path, forge: FakeForge, **kwargs: object) -> Path:
    path = tmp_path / "context-index.sqlite3"
    fetched = fetch_context(
        forge,
        FetchRequest(repository="Saltmu/orchestune", **kwargs),  # type: ignore[arg-type]
    )
    rebuild_context_index(path, fetched, indexed_at="2026-01-05T00:00:00Z")
    return path


def _keys(path: Path) -> list[tuple[int, str]]:
    view = open_context_index(path)
    return [
        (record.artifact.issue_number, record.artifact.completion_id or "")
        for record in view.artifacts
    ]


def test_the_same_fetch_snapshot_rebuilds_identical_records(tmp_path: Path) -> None:
    forge = _forge(_issue(1, "索引検索"), _issue(2, "予算"))
    request = FetchRequest(repository="Saltmu/orchestune", issue_numbers=(2, 1))

    first = fetch_context(forge, request)
    second = fetch_context(forge, request)
    left = tmp_path / "left.sqlite3"
    right = tmp_path / "right.sqlite3"
    rebuild_context_index(left, first, indexed_at="2026-01-05T00:00:00Z")
    rebuild_context_index(right, second, indexed_at="2026-01-05T00:00:00Z")

    assert open_context_index(left).coverage_status == "complete"
    assert _keys(left) == _keys(right) == [(1, "completion-1"), (2, "completion-2")]
    record = open_context_index(left).artifacts[0]
    assert record.title == "索引検索"
    assert record.artifact.footprint == ("orchestune/context/search.py",)
    assert record.artifact.symbols == ("search_artifacts",)
    assert record.artifact.task_kind == "feat"
    assert record.artifact.verification_summary.ci == "pass"


def test_parent_and_explicit_issues_are_both_collected(tmp_path: Path) -> None:
    forge = _forge(
        _issue(10, "親"),
        _issue(11, "子", parent=10),
        _issue(12, "明示"),
    )

    path = _publish(tmp_path, forge, parent_issue=10, issue_numbers=(12,))

    assert _keys(path) == [
        (10, "completion-10"),
        (11, "completion-11"),
        (12, "completion-12"),
    ]


def test_max_pages_publishes_a_partial_snapshot(tmp_path: Path) -> None:
    forge = _forge(_issue(1, "一"), _issue(2, "二"))

    path = _publish(tmp_path, forge, since="2026-01-01T00:00:00Z", max_pages=1)
    view = open_context_index(path)

    assert view.coverage_status == "partial"
    assert view.manifest is not None
    assert view.manifest["reason"] == "stopped at max_pages"
    assert _keys(path) == [(1, "completion-1")]


def test_comment_page_failure_keeps_the_previous_records(tmp_path: Path) -> None:
    forge = _forge(_issue(1, "索引検索"))
    path = _publish(tmp_path, forge, issue_numbers=(1,))
    before = _keys(path)

    class Flaky(FakeForge):
        def list_all_issue_comments(self, issue_number: int | str) -> list[dict]:
            if int(issue_number) == 2:
                raise RuntimeError("page 2 failed")
            return super().list_all_issue_comments(issue_number)

    flaky = Flaky()
    flaky.issues = dict(forge.issues)
    flaky.issues[2] = _issue(2, "途中失敗")
    flaky.event_comments.extend(forge.event_comments)
    fetched = fetch_context(
        flaky, FetchRequest(repository="Saltmu/orchestune", issue_numbers=(1, 2))
    )
    result = rebuild_context_index(path, fetched, indexed_at="2026-01-06T00:00:00Z")
    view = open_context_index(path)

    assert fetched.publish is False
    assert fetched.coverage_status == "partial"
    assert result.published is False
    assert result.preserved_existing is True
    assert "page 2 failed" in (view.manifest or {})["reason"]
    assert view.coverage_status == "partial"
    assert _keys(path) == before


def test_subprocess_failure_stays_inside_the_snapshot(tmp_path: Path) -> None:
    forge = _forge(_issue(1, "索引検索"))
    path = _publish(tmp_path, forge, issue_numbers=(1,))
    before = _keys(path)

    class Broken(FakeForge):
        def list_all_issue_comments(self, issue_number: int | str) -> list[dict]:
            if int(issue_number) == 2:
                raise subprocess.CalledProcessError(1, ["gh", "api"])
            return super().list_all_issue_comments(issue_number)

    broken = Broken()
    broken.issues = dict(forge.issues)
    broken.issues[2] = _issue(2, "途中失敗")
    broken.event_comments.extend(forge.event_comments)
    fetched = fetch_context(
        broken, FetchRequest(repository="Saltmu/orchestune", issue_numbers=(1, 2))
    )
    result = rebuild_context_index(path, fetched, indexed_at="2026-01-06T00:00:00Z")

    assert fetched.publish is False
    assert fetched.coverage_status == "partial"
    assert "non-zero" in (fetched.reason or "")
    assert result.preserved_existing is True
    assert _keys(path) == before


def test_range_listing_keeps_a_parent_already_loaded(tmp_path: Path) -> None:
    child = _issue(11, "子", parent=10)
    forge = _forge(_issue(10, "親"), child)
    ranged = IssueRecord(
        number=11,
        title=child.title,
        body=child.body,
        labels=(),
        created_at=child.created_at,
        parent=None,
        blocked_by=(),
    )

    class RangeWithoutParent(FakeForge):
        def list_issues_in_range(
            self, **kwargs: object
        ) -> tuple[list[IssueRecord], bool]:
            return [ranged], True

    listed = RangeWithoutParent()
    listed.issues = dict(forge.issues)
    listed.event_comments.extend(forge.event_comments)
    fetched = fetch_context(
        listed,
        FetchRequest(
            repository="Saltmu/orchestune",
            parent_issue=10,
            since="2026-01-01T00:00:00Z",
        ),
    )
    path = tmp_path / "context-index.sqlite3"
    rebuild_context_index(path, fetched, indexed_at="2026-01-05T00:00:00Z")
    stored = {
        record.artifact.issue_number: record.artifact.parent_issue
        for record in open_context_index(path).artifacts
    }

    assert stored[11] == 10


def test_listing_failure_with_no_prior_index_stays_unavailable(tmp_path: Path) -> None:
    class Broken(FakeForge):
        def list_issues_in_range(
            self, **kwargs: object
        ) -> tuple[list[IssueRecord], bool]:
            raise RuntimeError("range failed")

    path = tmp_path / "context-index.sqlite3"
    fetched = fetch_context(
        Broken(),
        FetchRequest(repository="Saltmu/orchestune", since="2026-01-01T00:00:00Z"),
    )
    result = rebuild_context_index(path, fetched, indexed_at="2026-01-06T00:00:00Z")

    assert fetched.coverage_status == "unavailable"
    assert result.published is False
    assert result.preserved_existing is False
    assert not path.exists()


def _raw_issue(number: int, *, pull_request: bool = False) -> dict[str, object]:
    payload: dict[str, object] = {
        "number": number,
        "title": f"t{number}",
        "body": "b",
        "state": "open",
        "created_at": "2026-01-01T00:00:00Z",
        "labels": [{"name": "status:done"}],
    }
    if pull_request:
        payload["pull_request"] = {"url": "https://example.test/pr"}
    return payload


def test_range_listing_pages_issues_and_skips_pull_requests(
    forge: GitHubForge, gh_run
) -> None:
    full = json.dumps([_raw_issue(number) for number in range(1, 101)])
    short = json.dumps([_raw_issue(101), _raw_issue(102, pull_request=True)])
    gh_run.stdout_sequence(full, short)

    issues, exhausted = forge.list_issues_in_range(
        since="2026-01-01T00:00:00Z", state="all", max_pages=2
    )

    assert exhausted is True
    assert [issue.number for issue in issues] == [*range(1, 101), 101]
    assert issues[0].labels == ("status:done",)
    calls = [call.args[0] for call in gh_run.call_args_list]
    assert calls[0][:2] == ["gh", "api"]
    assert "per_page=100" in calls[0][-1]
    assert "since=2026-01-01T00%3A00%3A00Z" in calls[0][-1]
    assert "page=2" in calls[1][-1]


def test_range_listing_reports_truncation(forge: GitHubForge, gh_run) -> None:
    gh_run.stdout(json.dumps([_raw_issue(number) for number in range(1, 101)]))

    _issues, exhausted = forge.list_issues_in_range(max_pages=1)

    assert exhausted is False
    gh_run.assert_called_once()


def test_range_listing_rejects_bad_arguments_before_gh(
    forge: GitHubForge, gh_run
) -> None:
    with pytest.raises(ValueError):
        forge.list_issues_in_range(state="bogus")
    with pytest.raises(ValueError):
        forge.list_issues_in_range(max_pages=0)
    gh_run.assert_not_called()


def _gql_outcome_comment(
    number: int,
    comment_id: int,
    *,
    body: str | None = None,
    updated_at: str = "2026-01-02T00:00:00Z",
) -> dict[str, object]:
    text = (
        body
        if body is not None
        else OutcomeRecord(
            result="done",
            issue=number,
            completion_id=f"completion-{number}",
            ci="pass",
        ).render()
    )
    return {
        "fullDatabaseId": comment_id,
        "url": f"https://github.com/Saltmu/orchestune/issues/{number}#issuecomment-{comment_id}",
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": updated_at,
        "body": text,
    }


def _rest_outcome_comment(
    number: int,
    comment_id: int,
    *,
    body: str | None = None,
    updated_at: str = "2026-01-02T00:00:00Z",
) -> dict[str, object]:
    text = (
        body
        if body is not None
        else OutcomeRecord(
            result="done",
            issue=number,
            completion_id=f"completion-{number}",
            ci="pass",
        ).render()
    )
    return {
        "id": comment_id,
        "html_url": f"https://github.com/Saltmu/orchestune/issues/{number}#issuecomment-{comment_id}",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": updated_at,
        "body": text,
    }


class _BatchTestForge(GitHubForge):
    def __init__(self, issues: dict[int, IssueRecord]) -> None:
        super().__init__()
        self._issues = issues

    def get_repository_slug(self) -> str:
        return "Saltmu/orchestune"

    def get_issue(self, issue_number: int | str) -> IssueRecord | None:
        return self._issues.get(int(issue_number))

    def list_issues_in_range(
        self,
        *,
        since: str | None = None,
        state: str = "open",
        max_pages: int | None = None,
    ) -> tuple[list[IssueRecord], bool]:
        ordered = [self._issues[n] for n in sorted(self._issues)]
        if max_pages == 1 and len(ordered) > 1:
            return ordered[:1], False
        return ordered, True


@pytest.mark.parametrize(
    ("count", "expected_comment_calls"),
    [(0, 0), (1, 1), (10, 1), (11, 2), (21, 3)],
)
def test_fetch_context_comment_gh_invocation_counts(
    gh_run, count: int, expected_comment_calls: int
) -> None:
    issues = {n: _issue(n, f"issue-{n}") for n in range(1, count + 1)}
    batch_forge = _BatchTestForge(issues)
    responses: list[str] = []
    for start in range(1, count + 1, 10):
        chunk = list(range(start, min(start + 10, count + 1)))
        if len(chunk) == 1:
            n = chunk[0]
            responses.append(json.dumps([[_rest_outcome_comment(n, 1000 + n)]]))
        else:
            responses.append(
                json.dumps(
                    {
                        "data": {
                            "repository": {
                                f"i{idx}": {
                                    "number": n,
                                    "comments": {
                                        "pageInfo": {"hasNextPage": False},
                                        "nodes": [_gql_outcome_comment(n, 1000 + n)],
                                    },
                                }
                                for idx, n in enumerate(chunk)
                            }
                        }
                    }
                )
            )
    if responses:
        gh_run.stdout_sequence(*responses)

    snapshot = fetch_context(
        batch_forge,
        FetchRequest(repository="Saltmu/orchestune", issue_numbers=tuple(issues)),
    )

    assert snapshot.publish is True
    assert snapshot.coverage_status == "complete"
    assert len(snapshot.records) == count
    assert gh_run.call_count == expected_comment_calls


def test_fetch_context_batch_matches_sequential_snapshot_for_101_comments(
    gh_run,
) -> None:
    issues = {
        1: _issue(1, "zero"),
        2: _issue(2, "hundred"),
        3: _issue(3, "hundred-one"),
    }
    big_id = 9_007_199_254_740_995
    c2 = [
        _gql_outcome_comment(
            2,
            big_id + i,
            body=f"note {i}"
            if i < 99
            else OutcomeRecord(
                result="done",
                issue=2,
                completion_id="completion-2-edited",
                ci="pass",
            ).render(),
            updated_at="2026-01-03T00:00:00Z",
        )
        for i in range(100)
    ]
    c3_rest = [
        _rest_outcome_comment(
            3,
            2000 + i,
            body=f"note {i}"
            if i < 100
            else OutcomeRecord(
                result="done",
                issue=3,
                completion_id="completion-3",
                ci="pass",
            ).render(),
        )
        for i in range(101)
    ]

    gql_payload = {
        "data": {
            "repository": {
                "i2": {
                    "number": 3,
                    "comments": {
                        "pageInfo": {"hasNextPage": True},
                        "nodes": [_gql_outcome_comment(3, 2000)],
                    },
                },
                "i0": {
                    "number": 1,
                    "comments": {
                        "pageInfo": {"hasNextPage": False},
                        "nodes": [],
                    },
                },
                "i1": {
                    "number": 2,
                    "comments": {
                        "pageInfo": {"hasNextPage": False},
                        "nodes": c2,
                    },
                },
            }
        }
    }
    gh_run.stdout_sequence(
        json.dumps(gql_payload),
        json.dumps([c3_rest[:100], c3_rest[100:]]),
    )

    batch_forge = _BatchTestForge(issues)
    batched = fetch_context(
        batch_forge,
        FetchRequest(repository="Saltmu/orchestune", issue_numbers=(3, 1, 2, 2)),
    )

    seq_forge = FakeForge()
    seq_forge.issues = dict(issues)
    for item in c2:
        seq_forge.event_comments.append(
            {
                "issue_number": 2,
                "id": item["fullDatabaseId"],
                "html_url": item["url"],
                "created_at": item["createdAt"],
                "updated_at": item["updatedAt"],
                "body": item["body"],
            }
        )
    for item in c3_rest:
        seq_forge.event_comments.append({"issue_number": 3, **item})

    sequential = fetch_context(
        seq_forge,
        FetchRequest(repository="Saltmu/orchestune", issue_numbers=(1, 2, 3)),
    )

    assert batched == sequential
    assert gh_run.call_count == 2


def test_fetch_context_discards_prefetched_tail_on_rest_failure(
    tmp_path: Path, gh_run
) -> None:
    issues = {1: _issue(1, "one"), 2: _issue(2, "two"), 3: _issue(3, "three")}
    prior_forge = _forge(issues[1])
    db_path = _publish(tmp_path, prior_forge, issue_numbers=(1,))
    before = _keys(db_path)

    gql_payload = {
        "data": {
            "repository": {
                "i0": {
                    "number": 1,
                    "comments": {
                        "pageInfo": {"hasNextPage": False},
                        "nodes": [_gql_outcome_comment(1, 101)],
                    },
                },
                "i1": {
                    "number": 2,
                    "comments": {
                        "pageInfo": {"hasNextPage": True},
                        "nodes": [_gql_outcome_comment(2, 102)],
                    },
                },
                "i2": {
                    "number": 3,
                    "comments": {
                        "pageInfo": {"hasNextPage": False},
                        "nodes": [_gql_outcome_comment(3, 103)],
                    },
                },
            }
        }
    }
    gh_run.side_effect = [
        subprocess.CompletedProcess(["gh"], 0, stdout=json.dumps(gql_payload)),
        subprocess.CalledProcessError(1, ["gh", "api"], stderr="HTTP 500"),
    ]

    snapshot = fetch_context(
        _BatchTestForge(issues),
        FetchRequest(repository="Saltmu/orchestune", issue_numbers=(1, 2, 3)),
    )
    result = rebuild_context_index(db_path, snapshot, indexed_at="2026-01-06T00:00:00Z")

    assert snapshot.publish is False
    assert snapshot.coverage_status == "partial"
    assert snapshot.manifest["issue_numbers"] == []
    assert [r.artifact.issue_number for r in snapshot.records] == [1]
    assert result.preserved_existing is True
    assert _keys(db_path) == before


def test_fetch_context_switches_to_rest_after_graphql_unavailable(gh_run) -> None:
    issues = {n: _issue(n, f"issue-{n}") for n in range(1, 13)}
    gh_run.side_effect = [
        subprocess.CalledProcessError(
            1,
            ["gh", "api", "graphql"],
            stderr="gh: HTTP 403 Forbidden (https://api.github.com/graphql)",
        ),
        *[
            subprocess.CompletedProcess(
                ["gh"],
                0,
                stdout=json.dumps([[_rest_outcome_comment(n, 1000 + n)]]),
            )
            for n in range(1, 13)
        ],
    ]

    batch_forge = _BatchTestForge(issues)
    snapshot = fetch_context(
        batch_forge,
        FetchRequest(repository="Saltmu/orchestune", issue_numbers=tuple(issues)),
    )

    assert snapshot.publish is True
    assert snapshot.coverage_status == "complete"
    assert len(snapshot.records) == 12
    assert batch_forge._graphql_unavailable is True
    assert gh_run.call_count == 13
    assert gh_run.call_args_list[0].args[0][:3] == ["gh", "api", "graphql"]
    for call in gh_run.call_args_list[1:]:
        assert call.args[0][2] != "graphql"


def test_fetch_context_does_not_retry_on_rate_limit(gh_run) -> None:
    issues = {n: _issue(n, f"issue-{n}") for n in range(1, 4)}
    gh_run.side_effect = subprocess.CalledProcessError(
        1, ["gh", "api", "graphql"], stderr="API rate limit exceeded"
    )

    snapshot = fetch_context(
        _BatchTestForge(issues),
        FetchRequest(repository="Saltmu/orchestune", issue_numbers=(1, 2, 3)),
    )

    assert snapshot.publish is False
    assert snapshot.coverage_status == "unavailable"
    assert snapshot.manifest["issue_numbers"] == []
    gh_run.assert_called_once()


def test_fetch_context_max_pages_truncation_still_publishes_with_batch(gh_run) -> None:
    issues = {1: _issue(1, "one"), 2: _issue(2, "two")}
    gh_run.stdout(json.dumps([[_rest_outcome_comment(1, 101)]]))

    snapshot = fetch_context(
        _BatchTestForge(issues),
        FetchRequest(
            repository="Saltmu/orchestune",
            since="2026-01-01T00:00:00Z",
            max_pages=1,
        ),
    )

    assert snapshot.publish is True
    assert snapshot.coverage_status == "partial"
    assert snapshot.reason == "stopped at max_pages"
    assert snapshot.manifest["issue_numbers"] == [1]
