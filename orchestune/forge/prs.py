"""GitHub pull-request operations used by the composed Forge facade."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from typing import Any
from urllib.parse import quote

import orchestune.forge.prs_rest as prs_rest
from orchestune.models import PrRecord
from orchestune.validation import validate_issue_number, validate_ref_name

from .graphql_fallback import GhRunner, GraphQLFallbackMixin
from .pr_merge_state import GitHubPullRequestMergeStateMixin
from .pr_reviews import GitHubPullRequestReviewMixin

_PR_JSON_FIELDS = (
    "number,headRefName,headRefOid,baseRefName,isCrossRepository,state,createdAt,closedAt,"
    "mergedAt,mergeCommit,reviewDecision,statusCheckRollup,files,"
    "closingIssuesReferences,title,body"
)

_PR_LIGHT_JSON_FIELDS = (
    "number,headRefName,headRefOid,baseRefName,isCrossRepository,state,createdAt,closedAt,"
    "mergedAt,mergeCommit,reviewDecision,statusCheckRollup,"
    "closingIssuesReferences,title,body"
)

_PR_CLEANUP_JSON_FIELDS = "number,headRefName,headRefOid,isCrossRepository,state"


def _load_cleanup_pr_rows(
    run: GhRunner, state: str, limit: int
) -> list[dict[str, Any]]:
    stdout = run(
        [
            "gh",
            "pr",
            "list",
            "--state",
            state,
            "--limit",
            str(limit),
            "--json",
            _PR_CLEANUP_JSON_FIELDS,
        ]
    )
    raw = json.loads(stdout)
    if not isinstance(raw, list):
        raise ValueError("GitHub cleanup PR response must be a list")
    required = {"number", "headRefName", "headRefOid", "isCrossRepository", "state"}
    for item in raw:
        if not isinstance(item, dict) or not required.issubset(item):
            raise ValueError("GitHub cleanup PR response is incomplete")
        if (
            not isinstance(item["number"], int)
            or isinstance(item["number"], bool)
            or not isinstance(item["headRefName"], str)
            or not item["headRefName"]
            or not isinstance(item["headRefOid"], str)
            or not isinstance(item["isCrossRepository"], bool)
            or item["state"] not in {"OPEN", "CLOSED", "MERGED"}
        ):
            raise ValueError("GitHub cleanup PR response has invalid fields")
        if state == "open" and item["state"] != "OPEN":
            raise ValueError("GitHub open PR response contains a non-open PR")
    return raw


_PR_FILES_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      files(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes { path }
      }
    }
  }
}
"""


class GitHubPullRequestMixin(
    GitHubPullRequestMergeStateMixin, GitHubPullRequestReviewMixin, GraphQLFallbackMixin
):
    """Pull-request-specific implementation mixed into :class:`GitHubForge`."""

    _run: GhRunner

    def list_cleanup_prs(self) -> list[PrRecord]:
        """Read the minimal PR evidence needed by local cleanup, failing closed."""
        all_prs = _load_cleanup_pr_rows(self._run, "all", 1000)
        open_prs = (
            _load_cleanup_pr_rows(self._run, "open", 1001)
            if len(all_prs) == 1000
            else []
        )
        if len(open_prs) >= 1001:
            raise ValueError("GitHub open PR list exceeds cleanup safety limit")
        by_number: dict[int, dict[str, Any]] = {
            item["number"]: item for item in all_prs
        }
        for item in open_prs:
            by_number[item["number"]] = item
        return [
            self._parse_pr_record(item, str(item["state"]).lower(), False)
            for item in by_number.values()
        ]

    def delete_branch(self, branch: str) -> None:
        validate_ref_name(branch)
        encoded_branch = quote(branch, safe="")
        try:
            self._run(
                [
                    "gh",
                    "api",
                    "--method",
                    "DELETE",
                    f"repos/{{owner}}/{{repo}}/git/refs/heads/{encoded_branch}",
                ]
            )
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or "").lower()
            if "404" in detail or "not found" in detail:
                return
            raise

    def merge_pull_request(
        self,
        pr_number: int | str,
        *,
        match_head_commit: str | None = None,
    ) -> None:
        number = validate_issue_number(pr_number)
        cmd = ["gh", "pr", "merge", str(number), "--merge"]
        if match_head_commit is not None:
            if not re.fullmatch(r"[0-9a-fA-F]{40}", match_head_commit):
                raise ValueError(
                    f"invalid expected head commit SHA: {match_head_commit!r}"
                )
            cmd.extend(["--match-head-commit", match_head_commit])
        self._run(cmd)

    def create_pull_request(self, head: str, base: str, title: str, body: str) -> int:
        validate_ref_name(head)
        validate_ref_name(base)
        stdout = self._run(
            [
                "gh",
                "pr",
                "create",
                "--head",
                head,
                "--base",
                base,
                "--title",
                title,
                "--body-file",
                "-",
            ],
            input_text=body,
        )
        url = stdout.strip().splitlines()[-1]
        return int(url.rstrip("/").rsplit("/", 1)[-1])

    def update_pull_request(self, pr_number: int | str, title: str, body: str) -> None:
        number = validate_issue_number(pr_number)
        self._run(
            [
                "gh",
                "pr",
                "edit",
                str(number),
                "--title",
                title,
                "--body-file",
                "-",
            ],
            input_text=body,
        )

    def close_pull_request(self, pr_number: int | str) -> None:
        prs_rest.close_pull_request(self._run, validate_issue_number(pr_number))

    def _fetch_all_pr_files(self, pr_number: int) -> tuple[tuple[str, ...], bool]:
        paths: list[str] = []
        after: str | None = None
        try:
            while True:
                args = [
                    "gh",
                    "api",
                    "graphql",
                    "-F",
                    "owner={owner}",
                    "-F",
                    "name={repo}",
                    "-F",
                    f"number={pr_number}",
                    "-f",
                    f"query={_PR_FILES_QUERY}",
                ]
                if after is not None:
                    args.extend(["-F", f"after={after}"])
                stdout = self._run(args)
                data = json.loads(stdout)["data"]["repository"]["pullRequest"]["files"]
                for node in data.get("nodes", []):
                    paths.append(node["path"])
                page_info = data.get("pageInfo", {})
                if not page_info.get("hasNextPage"):
                    break
                after = page_info.get("endCursor")
        except Exception as exc:  # noqa: BLE001 - boundary: incomplete GraphQL pagination returns partial file evidence with a warning
            print(
                f"Warning: failed to paginate changed files for PR #{pr_number}: {exc}",
                file=sys.stderr,
            )
            return tuple(paths), True
        return tuple(paths), False

    def _parse_pr_record(
        self, raw: dict[str, Any], state: str, paginate_files: bool
    ) -> PrRecord:
        number = raw["number"]
        files = raw.get("files", [])
        closing_refs = raw.get("closingIssuesReferences", [])
        is_truncated = False
        if paginate_files and state == "open" and len(files) >= 100:
            all_files, is_truncated = self._fetch_all_pr_files(number)
            changed_files = (
                all_files
                if not is_truncated or all_files
                else tuple(file["path"] for file in files)
            )
        else:
            changed_files = tuple(file["path"] for file in files)
        rollup = self._status_check_contexts(raw.get("statusCheckRollup"))
        is_ci_passing = bool(rollup) and all(
            self._is_check_passing(check) for check in rollup
        )
        raw_is_cross = raw.get("isCrossRepository")
        raw_merge_commit = raw.get("mergeCommit")
        merge_commit_oid = (
            str(raw_merge_commit.get("oid") or "")
            if isinstance(raw_merge_commit, dict)
            else ""
        )
        return PrRecord(
            number=number,
            head_ref=raw["headRefName"],
            changed_files=changed_files,
            created_at=raw.get("createdAt") or "",
            closed_at=raw.get("closedAt") or "",
            closes_issue_numbers=tuple(sorted(ref["number"] for ref in closing_refs)),
            review_decision=raw.get("reviewDecision") or "",
            is_ci_passing=is_ci_passing,
            state=(raw.get("state") or "OPEN").upper(),
            base_ref=raw.get("baseRefName") or "",
            merged_at=raw.get("mergedAt") or "",
            merge_commit_oid=merge_commit_oid,
            is_cross_repository=(
                raw_is_cross if isinstance(raw_is_cross, bool) else None
            ),
            is_files_truncated=is_truncated,
            title=raw.get("title") or "",
            body=raw.get("body") or "",
            head_sha=raw.get("headRefOid") or "",
        )

    def get_pull_request(self, pr_number: int | str) -> PrRecord:
        """Fetch one pull request directly instead of listing repository history."""
        number = validate_issue_number(pr_number)
        return self._graphql_or_rest(
            lambda: self._get_pull_request_graphql(number),
            lambda: prs_rest.pull_request_record(
                self._run, number, self._is_check_passing
            ),
        )

    def _get_pull_request_graphql(self, number: int) -> PrRecord:
        stdout = self._run(["gh", "pr", "view", str(number), "--json", _PR_JSON_FIELDS])
        raw = json.loads(stdout)
        if not isinstance(raw, dict):
            raise ValueError("GitHub did not return a pull request object")
        return self._parse_pr_record(raw, state="all", paginate_files=False)

    def list_prs(
        self,
        state: str = "open",
        limit: int = 1000,
        paginate_files: bool = False,
        head: str | None = None,
        include_files: bool = False,
    ) -> list[PrRecord]:
        if state not in {"open", "closed", "merged", "all"}:
            raise ValueError(f"Unsupported PR state: {state}")
        cmd = [
            "gh",
            "pr",
            "list",
            "--state",
            state,
            "--limit",
            str(limit),
            "--json",
            _PR_JSON_FIELDS if include_files else _PR_LIGHT_JSON_FIELDS,
        ]
        if head is not None:
            validate_ref_name(head)
            cmd.extend(["--head", head])
        stdout = self._run(cmd)
        return [
            self._parse_pr_record(raw, state, paginate_files)
            for raw in json.loads(stdout)
        ]

    def list_merged_prs_for_base(self, base: str) -> list[PrRecord]:
        """Retrieve complete merged PR history for one parent branch.

        This is deliberately a base-scoped query with a high CLI pagination
        limit instead of reinterpreting the normal 1000-item `list_prs` view as
        repository history.  `gh pr list` paginates internally to this limit.
        """
        validate_ref_name(base)
        stdout = self._run(
            [
                "gh",
                "pr",
                "list",
                "--state",
                "merged",
                "--base",
                base,
                "--limit",
                "100000",
                "--json",
                _PR_LIGHT_JSON_FIELDS,
            ]
        )
        return [
            self._parse_pr_record(raw, "merged", paginate_files=False)
            for raw in json.loads(stdout)
        ]

    def list_open_prs(
        self,
        limit: int = 1000,
        paginate_files: bool = False,
        include_files: bool = True,
    ) -> list[PrRecord]:
        return self.list_prs(
            state="open",
            limit=limit,
            paginate_files=paginate_files,
            include_files=include_files,
        )

    @staticmethod
    def _is_check_passing(check: dict[str, object]) -> bool:
        typename = check.get("__typename")
        is_status_context = typename == "StatusContext" or (
            typename is None
            and "state" in check
            and "status" not in check
            and "conclusion" not in check
        )
        if is_status_context:
            return check.get("state") == "SUCCESS"
        return check.get("status") == "COMPLETED" and check.get("conclusion") in (
            "SUCCESS",
            "NEUTRAL",
            "SKIPPED",
        )

    @staticmethod
    def _status_check_contexts(rollup: object) -> list[dict[str, object]]:
        if isinstance(rollup, list):
            return [check for check in rollup if isinstance(check, dict)]
        if not isinstance(rollup, dict):
            return []
        contexts = rollup.get("contexts")
        if isinstance(contexts, list):
            return [check for check in contexts if isinstance(check, dict)]
        return []
