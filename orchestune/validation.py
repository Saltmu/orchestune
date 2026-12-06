"""Input validation helpers shared by Forge and GitHub adapters."""

from __future__ import annotations

import re
from pathlib import PureWindowsPath

_LABEL_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_:.-]*$")
_REF_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]*$")
_USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\[\]-]*$")


def validate_issue_number(value: int | str) -> int:
    text = str(value)
    if not re.fullmatch(r"[0-9]+", text) or int(text) <= 0:
        raise ValueError(f"issue番号が不正です: {value!r}")
    return int(text)


def validate_label(label: str) -> str:
    if not label or not _LABEL_PATTERN.match(label):
        raise ValueError(f"ラベル名が不正です: {label!r}")
    return label


def validate_ref_name(ref: str) -> str:
    if (
        not ref
        or not _REF_NAME_PATTERN.match(ref)
        or ref.startswith("-")
        or ".." in ref
    ):
        raise ValueError(f"ブランチ名が不正です: {ref!r}")
    return ref


def validate_username(username: str) -> str:
    if not username or not _USERNAME_PATTERN.match(username):
        raise ValueError(f"ユーザー名が不正です: {username!r}")
    return username


def normalize_repository_identity(value: str | None) -> str | None:
    """Normalize Windows path spelling and trailing separators."""
    if value is None:
        return None
    if re.match(r"^[A-Za-z]:[\\/]", value) or value.startswith(r"\\"):
        posix = PureWindowsPath(value).as_posix()
        if len(posix) >= 2 and posix[1] == ":" and posix[0].islower():
            posix = posix[0].upper() + posix[1:]
        if re.fullmatch(r"[A-Z]:/", posix):
            return posix
        value = posix
    return value.rstrip("/") or value[:1]


def repository_identities_equal(expected: str, recorded: str | None) -> bool:
    """Compare repository identities, including legacy absolute checkout paths."""
    expected_path = normalize_repository_identity(expected)
    recorded_path = normalize_repository_identity(recorded)
    if expected_path is None or recorded_path is None:
        return False
    if expected_path == recorded_path:
        return True
    return any(
        re.match(r"^(?:[A-Z]:)?/", root) and git_dir == f"{root.rstrip('/')}/.git"
        for root, git_dir in (
            (expected_path, recorded_path),
            (recorded_path, expected_path),
        )
    )
