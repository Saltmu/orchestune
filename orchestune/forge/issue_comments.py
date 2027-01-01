"""GitHub Issue comment operations used by the composed Forge facade."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Iterable, Sequence
from typing import Any

from orchestune.models import normalize_newlines
from orchestune.validation import (
    validate_issue_number,
    validate_label,
    validate_username,
)

from .graphql_fallback import GhRunner
from .issues_rest import is_graphql_unavailable

_COMMENT_BATCH_CHUNK = 10
_AUTH_OR_RATE_LIMIT_MARKERS = (
    "http 401",
    "unauthorized",
    "bad credentials",
    "authentication",
    "not logged into any github hosts",
    "gh auth login",
    "token expired",
    "rate limit",
    "http 429",
    "too many requests",
    "abuse detection",
)


def _is_auth_or_rate_limit(detail: str) -> bool:
    return any(marker in detail for marker in _AUTH_OR_RATE_LIMIT_MARKERS)


def _comment_batch_query(count: int) -> str:
    variables = ", ".join(f"$n{index}: Int!" for index in range(count))
    fields = "\n".join(
        f"    i{index}: issue(number: $n{index}) {{\n"
        "      number\n"
        "      comments(first: 100) {\n"
        "        pageInfo { hasNextPage }\n"
        "        nodes { fullDatabaseId url createdAt updatedAt body }\n"
        "      }\n"
        "    }"
        for index in range(count)
    )
    return (
        f"query($owner: String!, $name: String!, {variables}) {{\n"
        "  repository(owner: $owner, name: $name) {\n"
        f"{fields}\n"
        "  }\n"
        "}"
    )


def issue_batch_args(numbers: Sequence[int], query: str) -> list[str]:
    args = [
        "gh",
        "api",
        "graphql",
        "-F",
        "owner={owner}",
        "-F",
        "name={repo}",
        "-f",
        f"query={query}",
    ]
    for index, number in enumerate(numbers):
        args.extend(["-F", f"n{index}={number}"])
    return args


def _parse_database_id(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.isdigit():
        parsed = int(value)
        return parsed if parsed > 0 else None
    return None


def _nonempty_str(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value
    return None


def _convert_graphql_comment(node: object) -> dict[str, Any] | None:
    if not isinstance(node, dict):
        return None
    comment_id = _parse_database_id(node.get("fullDatabaseId"))
    html_url = _nonempty_str(node.get("url"))
    created_at = _nonempty_str(node.get("createdAt"))
    updated_at = _nonempty_str(node.get("updatedAt"))
    body = node.get("body")
    if (
        comment_id is None
        or html_url is None
        or created_at is None
        or updated_at is None
        or not isinstance(body, str)
    ):
        return None
    return {
        "id": comment_id,
        "html_url": html_url,
        "created_at": created_at,
        "updated_at": updated_at,
        "body": body,
    }


def errored_issue_aliases(errors: object, valid_aliases: set[str]) -> set[str] | None:
    if errors is None:
        return set()
    if not isinstance(errors, list):
        return None
    errored: set[str] = set()
    for err in errors:
        if not isinstance(err, dict):
            return None
        path = err.get("path")
        if (
            not isinstance(path, list)
            or len(path) < 2
            or path[0] != "repository"
            or not isinstance(path[1], str)
            or path[1] not in valid_aliases
        ):
            return None
        errored.add(path[1])
    return errored


def _parse_issue_comments_node(
    issue_obj: object, expected_number: int
) -> list[dict[str, Any]] | None:
    if not isinstance(issue_obj, dict):
        return None
    actual_number = issue_obj.get("number")
    if isinstance(actual_number, bool) or actual_number != expected_number:
        return None
    comments_conn = issue_obj.get("comments")
    if not isinstance(comments_conn, dict):
        return None
    page_info = comments_conn.get("pageInfo")
    nodes = comments_conn.get("nodes")
    if not isinstance(page_info, dict) or not isinstance(nodes, list):
        return None
    has_next_page = page_info.get("hasNextPage")
    if not isinstance(has_next_page, bool) or has_next_page:
        return None
    converted: list[dict[str, Any]] = []
    for node in nodes:
        item = _convert_graphql_comment(node)
        if item is None:
            return None
        converted.append(item)
    return converted


def _parse_comment_batch_response(
    payload: str, numbers: Sequence[int]
) -> dict[int, list[dict[str, Any]]]:
    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    valid_aliases = {f"i{index}" for index in range(len(numbers))}
    errored = errored_issue_aliases(parsed.get("errors"), valid_aliases)
    if errored is None:
        return {}
    data = parsed.get("data")
    repository = data.get("repository") if isinstance(data, dict) else None
    if not isinstance(repository, dict):
        return {}
    result: dict[int, list[dict[str, Any]]] = {}
    for index, expected_number in enumerate(numbers):
        alias = f"i{index}"
        if alias in errored or alias not in repository:
            continue
        comments = _parse_issue_comments_node(repository[alias], expected_number)
        if comments is not None:
            result[expected_number] = comments
    return result


def _actor_permission_cache(instance: object) -> dict[str, str]:
    cache = getattr(instance, "_actor_permission_cache", None)
    if not isinstance(cache, dict):
        cache = {}
        setattr(instance, "_actor_permission_cache", cache)  # noqa: B010
    return cache


def _extract_trusted_collaborator(item: Any) -> str | None:
    if not isinstance(item, dict):
        raise ValueError("invalid collaborator schema: item is not a dict")
    login = item.get("login")
    if not isinstance(login, str) or not login:
        raise ValueError("invalid collaborator schema: missing or invalid login")
    permissions = item.get("permissions")
    if not isinstance(permissions, dict):
        raise ValueError("invalid collaborator schema: missing or invalid permissions")
    for req_key in ("pull", "push", "admin"):
        if req_key not in permissions or not isinstance(permissions[req_key], bool):
            raise ValueError(
                f"invalid collaborator schema: missing or non-boolean {req_key}"
            )
    for opt_key in ("triage", "maintain"):
        if opt_key in permissions and not isinstance(permissions[opt_key], bool):
            raise ValueError(f"invalid collaborator schema: non-boolean {opt_key}")
    if (
        permissions.get("triage") is True
        or permissions["push"] is True
        or permissions.get("maintain") is True
        or permissions["admin"] is True
    ):
        return login
    return None


def _exc_stdout(exc: subprocess.CalledProcessError) -> str:
    raw = exc.stdout if exc.stdout is not None else exc.output
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return raw if isinstance(raw, str) else ""


def _failure_classification_text(exc: subprocess.CalledProcessError) -> str:
    stderr = (
        exc.stderr.decode("utf-8", errors="replace")
        if isinstance(exc.stderr, bytes)
        else str(exc.stderr or "")
    )
    parts = [stderr]
    stdout = _exc_stdout(exc)
    if stdout:
        try:
            parsed = json.loads(stdout)
        except json.JSONDecodeError:
            parts.append(stdout)
        else:
            if isinstance(parsed, dict) and "data" in parsed:
                if isinstance(parsed.get("message"), str):
                    parts.append(parsed["message"])
                errors = parsed.get("errors")
                if isinstance(errors, list):
                    parts.extend(
                        err["message"]
                        for err in errors
                        if isinstance(err, dict) and isinstance(err.get("message"), str)
                    )
            else:
                parts.append(stdout)
    return " ".join(parts).lower()


def _fetch_comment_batch_chunk(
    run: GhRunner, chunk: Sequence[int]
) -> tuple[dict[int, list[dict[str, Any]]], bool]:
    try:
        stdout = run(issue_batch_args(chunk, _comment_batch_query(len(chunk))))
    except subprocess.CalledProcessError as exc:
        detail = _failure_classification_text(exc)
        if _is_auth_or_rate_limit(detail):
            raise
        if is_graphql_unavailable(detail):
            return {}, True
        partial = _exc_stdout(exc)
        if partial:
            return _parse_comment_batch_response(partial, chunk), False
        return {}, False
    return _parse_comment_batch_response(stdout, chunk), False


def _parse_view_comments(stdout: str) -> list[dict[str, Any]]:
    raw = json.loads(stdout)
    comments = raw.get("comments", [])
    return [
        {
            # #664: 本文と同様、コメントもGitHubからCRLFで返る。読み出しの
            # 時点でLFへ揃え、マーカー検索を改行コードに依存させない。
            "body": normalize_newlines(c.get("body", "")),
            "created_at": c.get("createdAt") or c.get("created_at") or "",
            "author": c.get("author", {}).get("login", "")
            if isinstance(c.get("author"), dict)
            else (c.get("author") or ""),
        }
        for c in comments
        if isinstance(c, dict)
    ]


class GitHubIssueCommentMixin:
    """Issue comment and actor permission operations mixed into :class:`GitHubForge`."""

    _run: GhRunner

    def add_comment(self, issue_number: int | str, body: str) -> None:
        number = validate_issue_number(issue_number)
        self._run(
            ["gh", "issue", "comment", str(number), "--body-file", "-"],
            input_text=body,
        )

    def list_comments(self, issue_number: int | str) -> list[dict[str, Any]]:
        """#552: Issue/PRのコメント一覧を取得する。"""
        number = validate_issue_number(issue_number)
        try:
            stdout = self._run(
                ["gh", "issue", "view", str(number), "--json", "comments"]
            )
        except subprocess.CalledProcessError:
            return self.list_pr_comments(number)
        return _parse_view_comments(stdout)

    def list_pr_comments(self, pr_number: int | str) -> list[dict[str, Any]]:
        """Fetch comments directly when the target is known to be a PR."""
        number = validate_issue_number(pr_number)
        stdout = self._run(["gh", "pr", "view", str(number), "--json", "comments"])
        return _parse_view_comments(stdout)

    def list_all_issue_comments(self, issue_number: int | str) -> list[dict[str, Any]]:
        """Return every native Issue comment, including durable API evidence."""
        number = validate_issue_number(issue_number)
        stdout = self._run(
            [
                "gh",
                "api",
                "--paginate",
                "--slurp",
                f"repos/{{owner}}/{{repo}}/issues/{number}/comments?per_page=100",
            ]
        )
        pages = json.loads(stdout)
        if not isinstance(pages, list) or not all(
            isinstance(page, list) for page in pages
        ):
            raise ValueError("GitHub comments response has an invalid page")
        return [
            comment for page in pages for comment in page if isinstance(comment, dict)
        ]

    def list_issue_comments_batch(
        self, issue_numbers: Iterable[int | str]
    ) -> dict[int, list[dict[str, Any]]]:
        """Batch-fetch first-page Issue comments via GraphQL aliases.

        Returns only issues whose comments were completely and validly read.
        """
        validated = list(
            dict.fromkeys(validate_issue_number(number) for number in issue_numbers)
        )
        if not validated or getattr(self, "_graphql_unavailable", False):
            return {}
        collected: dict[int, list[dict[str, Any]]] = {}
        for start in range(0, len(validated), _COMMENT_BATCH_CHUNK):
            if getattr(self, "_graphql_unavailable", False):
                break
            chunk = validated[start : start + _COMMENT_BATCH_CHUNK]
            chunk_result, graphql_down = _fetch_comment_batch_chunk(self._run, chunk)
            if graphql_down:
                self._graphql_unavailable = True
                break
            collected.update(chunk_result)
        return collected

    def create_issue_comment(
        self, issue_number: int | str, body: str
    ) -> dict[str, Any]:
        """Create an Issue comment and return GitHub's durable response object."""
        number = validate_issue_number(issue_number)
        stdout = self._run(
            [
                "gh",
                "api",
                "--method",
                "POST",
                f"repos/{{owner}}/{{repo}}/issues/{number}/comments",
                "--input",
                "-",
            ],
            input_text=json.dumps({"body": body}),
        )
        response = json.loads(stdout)
        if not isinstance(response, dict):
            raise ValueError("GitHub did not return an Issue comment object")
        return response

    def list_notice_trusted_authors(self) -> frozenset[str]:
        """Return the logins of collaborators trusted to post PR link notices.

        Fetches all collaborators with permissions.triage, push, maintain, or admin.
        Requires pull/push/admin as boolean values in the GitHub API schema; triage and
        maintain are optional (default to False).
        """
        stdout = self._run(
            [
                "gh",
                "api",
                "--paginate",
                "--slurp",
                "repos/{owner}/{repo}/collaborators?affiliation=all&per_page=100",
            ]
        )
        pages = json.loads(stdout)
        if not isinstance(pages, list) or not all(
            isinstance(page, list) for page in pages
        ):
            raise ValueError("GitHub collaborators response has an invalid page")

        trusted: set[str] = set()
        for page in pages:
            for item in page:
                login = _extract_trusted_collaborator(item)
                if login is not None:
                    trusted.add(login)

        return frozenset(trusted)

    def get_authenticated_user(self) -> str:
        """Return the GitHub identity that will author Forge writes."""
        cached = getattr(self, "_authenticated_user_cache", None)
        if isinstance(cached, str) and cached:
            return cached
        login = self._run(["gh", "api", "user", "--jq", ".login"]).strip()
        if not login:
            raise ValueError("GitHub returned an empty authenticated user")
        setattr(self, "_authenticated_user_cache", login)  # noqa: B010
        return login

    def get_label_actor(self, issue_number: int | str, label: str) -> str:
        number = validate_issue_number(issue_number)
        validate_label(label)
        stdout = self._run(
            [
                "gh",
                "api",
                f"repos/{{owner}}/{{repo}}/issues/{number}/events",
                "--paginate",
                "--slurp",
            ]
        )
        pages = json.loads(stdout)
        events = [event for page in pages for event in page]
        labeled_actors = [
            event["actor"]["login"]
            for event in events
            if event.get("event") == "labeled"
            and event.get("label", {}).get("name") == label
        ]
        if labeled_actors:
            return str(labeled_actors[-1])
        stdout = self._run(["gh", "issue", "view", str(number), "--json", "author"])
        author = json.loads(stdout).get("author") or {}
        return str(author.get("login", ""))

    def get_actor_permission(self, username: str) -> str:
        if not username:
            return "none"
        login = validate_username(username)
        cache = _actor_permission_cache(self)
        if login in cache:
            return cache[login]
        try:
            stdout = self._run(
                [
                    "gh",
                    "api",
                    f"repos/{{owner}}/{{repo}}/collaborators/{login}/permission",
                ]
            )
        except subprocess.CalledProcessError:
            return "none"
        permission = str(json.loads(stdout).get("permission", "none"))
        cache[login] = permission
        return permission

    def get_issue_last_reopened_at(self, issue_number: int | str) -> str | None:
        number = validate_issue_number(issue_number)
        stdout = self._run(
            [
                "gh",
                "api",
                f"repos/{{owner}}/{{repo}}/issues/{number}/events",
                "--paginate",
                "--slurp",
            ]
        )
        pages = json.loads(stdout)
        events = [event for page in pages for event in page]
        reopened_at = [
            event.get("created_at")
            for event in events
            if event.get("event") == "reopened"
        ]
        return str(reopened_at[-1]) if reopened_at else None
