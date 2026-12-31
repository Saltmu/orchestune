"""Git-backed read and change observations for the stale-read contract."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from orchestune.infra.git_cli import GitResult
from orchestune.read_dependencies import git as git_adapter
from orchestune.read_dependencies.contracts import (
    ChangeKind,
    ObservationAvailability,
    ResourcePresence,
    UnknownReason,
)
from orchestune.read_dependencies.git import (
    lookup_resource,
    observe_changed_resources,
)

pytestmark = pytest.mark.integration


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(
    repo: Path,
    message: str,
    *,
    chmod: tuple[str, str] | None = None,
) -> str:
    _git(repo, "add", "--all")
    if chmod is not None:
        flag, path = chmod
        _git(repo, "update-index", f"--chmod={flag}", path)
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repository(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "--quiet")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "core.filemode", "false")

    (repo / "rename source.txt").write_text("stable rename content\n")
    (repo / "changed.txt").write_text("before\n")
    (repo / "deleted.txt").write_text("remove me\n")
    (repo / "mode.sh").write_text("#!/bin/sh\nexit 0\n")
    (repo / "same.txt").write_text("unchanged\n")
    old_sha = _commit(repo, "base", chmod=("-x", "mode.sh"))

    _git(repo, "mv", "rename source.txt", "renamed target.txt")
    (repo / "changed.txt").write_text("after\n")
    (repo / "deleted.txt").unlink()
    (repo / "added.txt").write_text("new file\n")
    (repo / "line break.txt").write_text("NUL-delimited path\n")
    (repo / "link").symlink_to("added.txt")
    new_sha = _commit(repo, "changes", chmod=("+x", "mode.sh"))
    return repo, old_sha, new_sha


def test_observes_add_delete_rename_content_mode_symlink_and_unmodified(
    repository: tuple[Path, str, str],
) -> None:
    repo, old_sha, new_sha = repository
    changes = observe_changed_resources(
        old_sha,
        new_sha,
        [
            "added.txt",
            "changed.txt",
            "deleted.txt",
            "line break.txt",
            "link",
            "mode.sh",
            "renamed target.txt",
            "rename source.txt",
            "same.txt",
        ],
        cwd=repo,
    )

    by_path = {change.path: change for change in changes}
    assert set(by_path) == {
        "added.txt",
        "changed.txt",
        "deleted.txt",
        "line break.txt",
        "link",
        "mode.sh",
        "renamed target.txt",
    }
    assert by_path["added.txt"].kind is ChangeKind.ADD
    assert by_path["deleted.txt"].kind is ChangeKind.DELETE
    assert by_path["changed.txt"].kind is ChangeKind.MODIFY
    assert by_path["renamed target.txt"].kind is ChangeKind.RENAME
    assert by_path["renamed target.txt"].old_path == "rename source.txt"
    assert by_path["mode.sh"].kind is ChangeKind.MODE
    assert by_path["mode.sh"].old_blob_oid == by_path["mode.sh"].new_blob_oid
    assert by_path["mode.sh"].old_file_mode == "100644"
    assert by_path["mode.sh"].new_file_mode == "100755"
    assert by_path["link"].new_file_mode == "120000"
    assert by_path["line break.txt"].kind is ChangeKind.ADD
    assert all(
        change.availability is ObservationAvailability.RESOLVED for change in changes
    )
    expected_evidence = tuple(sorted((old_sha, new_sha)))
    assert all(change.evidence_commits == expected_evidence for change in changes)


def test_lookup_uses_explicit_snapshot_and_distinguishes_absent_from_unknown(
    repository: tuple[Path, str, str],
) -> None:
    repo, old_sha, new_sha = repository

    before = lookup_resource(old_sha, "changed.txt", cwd=repo)
    added_before = lookup_resource(old_sha, "added.txt", cwd=repo)
    after = lookup_resource(new_sha, "changed.txt", cwd=repo)
    missing_snapshot = lookup_resource("f" * 40, "changed.txt", cwd=repo)

    assert before.presence is ResourcePresence.PRESENT
    assert after.presence is ResourcePresence.PRESENT
    assert before.blob_oid != after.blob_oid
    assert before.snapshot_commit == old_sha
    assert added_before.presence is ResourcePresence.ABSENT
    assert added_before.snapshot_commit == old_sha
    assert missing_snapshot.presence is ResourcePresence.UNKNOWN


def test_lookup_returns_unknown_for_ambiguous_git_records(
    repository: tuple[Path, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, old_sha, _ = repository
    oid = "1" * 40

    def ambiguous_tree(args: list[str], **_kwargs: object) -> GitResult:
        if args[:2] == ["rev-parse", "--verify"]:
            return GitResult(0, f"{old_sha}\n", "")
        entry = f"100644 blob {oid}\tfile.txt\0"
        return GitResult(0, entry + entry, "")

    monkeypatch.setattr(git_adapter, "run_git", ambiguous_tree)

    result = lookup_resource(old_sha, "file.txt", cwd=repo)

    assert result.presence is ResourcePresence.UNKNOWN


def test_lookup_returns_unknown_for_unterminated_tree_records(
    repository: tuple[Path, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, old_sha, _ = repository

    def truncated_tree(args: list[str], **_kwargs: object) -> GitResult:
        if args[:2] == ["rev-parse", "--verify"]:
            return GitResult(0, f"{old_sha}\n", "")
        return GitResult(0, f"100644 blob {'1' * 40}\tfile.txt", "")

    monkeypatch.setattr(git_adapter, "run_git", truncated_tree)

    result = lookup_resource(old_sha, "file.txt", cwd=repo)

    assert result.presence is ResourcePresence.UNKNOWN


def test_lookup_adapter_error_stays_unknown(
    repository: tuple[Path, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, old_sha, _ = repository

    def fail(*_args: object, **_kwargs: object) -> GitResult:
        raise OSError("git is unavailable")

    monkeypatch.setattr(git_adapter, "run_git", fail)

    assert lookup_resource(old_sha, "same.txt", cwd=repo).presence is (
        ResourcePresence.UNKNOWN
    )


def test_unknown_objects_produce_unknown_changes_for_each_requested_path(
    repository: tuple[Path, str, str],
) -> None:
    repo, old_sha, _ = repository
    missing_sha = "f" * 40

    changes = observe_changed_resources(
        old_sha, missing_sha, ["changed.txt", "added.txt"], cwd=repo
    )

    assert {change.path for change in changes} == {"changed.txt", "added.txt"}
    assert all(
        change.availability is ObservationAvailability.UNKNOWN
        and change.unknown_reason is UnknownReason.OBJECT_MISSING
        for change in changes
    )


def test_ambiguous_and_directory_paths_are_unknown(
    repository: tuple[Path, str, str],
) -> None:
    repo, old_sha, _ = repository
    (repo / "folder").mkdir()
    (repo / "folder" / "child.txt").write_text("child\n")
    snapshot = _commit(repo, "folder")

    directory = lookup_resource(snapshot, "folder", cwd=repo)
    assert directory.presence is ResourcePresence.UNKNOWN
    with pytest.raises(ValueError):
        lookup_resource(snapshot, "../outside", cwd=repo)
    assert old_sha != snapshot


def test_shallow_clone_does_not_report_an_incomplete_diff_as_empty(
    repository: tuple[Path, str, str], tmp_path: Path
) -> None:
    repo, old_sha, new_sha = repository
    clone = tmp_path / "shallow"
    _git(tmp_path, "clone", "--quiet", "--depth=1", f"file://{repo}", str(clone))

    changes = observe_changed_resources(old_sha, new_sha, ["changed.txt"], cwd=clone)

    assert len(changes) == 1
    assert changes[0].availability is ObservationAvailability.UNKNOWN
    assert changes[0].unknown_reason is UnknownReason.SHALLOW_HISTORY


def test_shallow_clone_with_both_snapshot_objects_can_compare_them(
    repository: tuple[Path, str, str], tmp_path: Path
) -> None:
    repo, old_sha, new_sha = repository
    clone = tmp_path / "two-commit-shallow"
    _git(tmp_path, "clone", "--quiet", "--depth=2", f"file://{repo}", str(clone))

    changes = observe_changed_resources(old_sha, new_sha, ["changed.txt"], cwd=clone)

    assert len(changes) == 1
    assert changes[0].kind is ChangeKind.MODIFY
    assert changes[0].availability is ObservationAvailability.RESOLVED


def test_adapter_failure_is_unknown_not_an_empty_change(
    repository: tuple[Path, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, old_sha, new_sha = repository

    def fail(*_args: object, **_kwargs: object) -> object:
        raise OSError("git is unavailable")

    monkeypatch.setattr(git_adapter, "run_git", fail)

    changes = observe_changed_resources(old_sha, new_sha, ["changed.txt"], cwd=repo)

    assert len(changes) == 1
    assert changes[0].availability is ObservationAvailability.UNKNOWN
    assert changes[0].unknown_reason is UnknownReason.FETCH_FAILED


def test_empty_or_ambiguous_paths_do_not_become_false_clean_results(
    repository: tuple[Path, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, old_sha, new_sha = repository
    calls = 0

    def track(*_args: object, **_kwargs: object) -> GitResult:
        nonlocal calls
        calls += 1
        return GitResult(0, "", "")

    monkeypatch.setattr(git_adapter, "run_git", track)
    assert observe_changed_resources(old_sha, new_sha, [], cwd=repo) == ()
    assert calls == 0

    unknown = observe_changed_resources(
        old_sha, new_sha, ["ambiguous\ufffdpath"], cwd=repo
    )
    assert len(unknown) == 1
    assert unknown[0].availability is ObservationAvailability.UNKNOWN
    assert unknown[0].unknown_reason is UnknownReason.EVIDENCE_MISMATCH
    assert calls == 0


def test_malformed_diff_output_is_unknown(
    repository: tuple[Path, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, old_sha, new_sha = repository

    def malformed_diff(args: list[str], **_kwargs: object) -> GitResult:
        if args[0] == "rev-parse":
            return GitResult(0, "false\n", "")
        return GitResult(
            0,
            f":100644 100644 {'1' * 40} {'2' * 40} M\0changed.txt",
            "",
        )

    monkeypatch.setattr(git_adapter, "run_git", malformed_diff)
    monkeypatch.setattr(git_adapter, "run_git_raw", malformed_diff)

    changes = observe_changed_resources(old_sha, new_sha, ["changed.txt"], cwd=repo)

    assert len(changes) == 1
    assert changes[0].availability is ObservationAvailability.UNKNOWN
    assert changes[0].unknown_reason is UnknownReason.EVIDENCE_MISMATCH


def test_unresolvable_paths_are_not_passed_as_git_pathspecs(
    repository: tuple[Path, str, str],
) -> None:
    repo, old_sha, new_sha = repository

    with pytest.raises(ValueError):
        observe_changed_resources(old_sha, new_sha, ["**/*.txt"], cwd=repo)


def _init_plain_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "--quiet")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@example.invalid")
    _git(path, "config", "core.filemode", "false")
    return path


def _make_gitlink_repo(root: Path, name: str, content: str) -> tuple[Path, str]:
    sub = _init_plain_repo(root / name)
    (sub / "sub.txt").write_text(content)
    sha = _commit(sub, f"sub {content}")
    return sub, sha


def test_collect_write_set_records_all_kinds_without_filtering(
    tmp_path: Path,
) -> None:
    from orchestune.read_dependencies.git import (
        WriteCollectionStatus,
        WriteDiffKind,
        collect_write_set,
    )

    repo = _init_plain_repo(tmp_path / "repo")
    sub_repo, sub_sha_1 = _make_gitlink_repo(tmp_path, "submod", "v1\n")
    (sub_repo / "sub.txt").write_text("v2\n")
    sub_sha_2 = _commit(sub_repo, "sub v2")

    (repo / "one_line.txt").write_text("a\n")
    (repo / "deleted.txt").write_text("bye\n")
    (repo / "rename_old.txt").write_text("rename payload\n" * 5)
    (repo / "binary.bin").write_bytes(b"\x00\x01\x02\xff")
    (repo / "mode.sh").write_text("#!/bin/sh\necho hi\n")
    (repo / "type_change").write_text("regular file\n")
    (repo / "sym_mod").symlink_to("target_a")
    (repo / "sym_del").symlink_to("target_del")
    _git(repo, "add", "--all")
    _git(repo, "update-index", "--chmod=-x", "mode.sh")
    _git(
        repo,
        "update-index",
        "--add",
        "--cacheinfo",
        f"160000,{sub_sha_1},vendor/sub",
    )
    _git(repo, "commit", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")

    # 1-line undeclared change, binary change, mode change, rename, delete, add,
    # symlink add/modify/delete, regular<->symlink type change, gitlink OID bump.
    (repo / "one_line.txt").write_text("b\n")
    (repo / "deleted.txt").unlink()
    _git(repo, "mv", "rename_old.txt", "rename_new.txt")
    (repo / "added.txt").write_text("hello\n")
    (repo / "binary.bin").write_bytes(b"\x00\x01\x03\xfe")
    (repo / "type_change").unlink()
    (repo / "type_change").symlink_to("added.txt")
    (repo / "sym_add").symlink_to("one_line.txt")
    (repo / "sym_mod").unlink()
    (repo / "sym_mod").symlink_to("target_b")
    (repo / "sym_del").unlink()
    _git(repo, "add", "--all")
    _git(repo, "update-index", "--chmod=+x", "mode.sh")
    _git(
        repo,
        "update-index",
        "--add",
        "--cacheinfo",
        f"160000,{sub_sha_2},vendor/sub",
    )
    _git(repo, "commit", "-m", "changes")
    head_sha = _git(repo, "rev-parse", "HEAD")

    result = collect_write_set(
        base_sha,
        head_sha,
        diff_kind=WriteDiffKind.IMPLEMENTATION,
        cwd=repo,
    )

    assert result.status is WriteCollectionStatus.COMPLETE
    assert result.is_complete is True
    assert result.is_confirmed_empty is False
    assert result.failure_reason is None
    assert result.entries is not None

    by_new = {e.new_path: e for e in result.entries if e.new_path is not None}
    by_old = {e.old_path: e for e in result.entries if e.old_path is not None}

    assert by_new["one_line.txt"].status == "M"
    assert by_new["added.txt"].status == "A"
    assert by_old["deleted.txt"].status == "D"
    assert by_old["deleted.txt"].new_path is None
    assert by_new["rename_new.txt"].status.startswith("R")
    assert by_new["rename_new.txt"].old_path == "rename_old.txt"
    assert by_new["binary.bin"].status == "M"
    assert by_new["mode.sh"].change_kind == "mode"
    assert by_new["mode.sh"].old_mode == "100644"
    assert by_new["mode.sh"].new_mode == "100755"
    assert by_new["mode.sh"].old_oid == by_new["mode.sh"].new_oid
    assert by_new["type_change"].status == "T"
    assert by_new["type_change"].old_mode == "100644"
    assert by_new["type_change"].new_mode == "120000"
    assert by_new["sym_add"].new_mode == "120000"
    assert by_new["sym_mod"].old_mode == "120000"
    assert by_new["sym_mod"].new_mode == "120000"
    assert by_old["sym_del"].old_mode == "120000"
    assert by_old["sym_del"].status == "D"
    assert by_new["vendor/sub"].old_mode == "160000"
    assert by_new["vendor/sub"].new_mode == "160000"
    assert by_new["vendor/sub"].old_oid == sub_sha_1
    assert by_new["vendor/sub"].new_oid == sub_sha_2


@pytest.mark.skipif(
    __import__("sys").platform == "win32",
    reason="Windows filesystem forbids tab/newline characters in real filenames; "
    "see test_collect_write_set_preserves_cr_lf_crlf_backslash_tab_space_distinction",
)
def test_collect_write_set_preserves_spaces_tabs_and_newlines_in_paths(
    tmp_path: Path,
) -> None:
    from orchestune.read_dependencies.git import (
        WriteCollectionStatus,
        WriteDiffKind,
        collect_write_set,
    )

    repo = _init_plain_repo(tmp_path / "special")
    (repo / "init.txt").write_text("init\n")
    base_sha = _commit(repo, "base")

    p_space = "dir name/file with space.txt"
    p_tab = "dir\tname/file\twith\ttab.txt"
    p_nl = "dir\nname/file\nwith\nnewline.txt"
    for rel in (p_space, p_tab, p_nl):
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(rel)
    head_sha = _commit(repo, "special paths")

    result = collect_write_set(
        base_sha,
        head_sha,
        diff_kind=WriteDiffKind.IMPLEMENTATION,
        cwd=repo,
    )
    assert result.status is WriteCollectionStatus.COMPLETE
    assert result.entries is not None
    paths = {e.new_path for e in result.entries}
    assert paths == {p_space, p_tab, p_nl}

    # Control-character paths cannot silently collapse inside WriteSet conversion.
    with pytest.raises(ValueError):
        result.to_write_set()


def test_collect_write_set_keeps_delete_and_add_when_rename_not_detected(
    tmp_path: Path,
) -> None:
    from orchestune.read_dependencies.git import (
        WriteCollectionStatus,
        WriteDiffKind,
        collect_write_set,
    )

    repo = _init_plain_repo(tmp_path / "no-rename")
    (repo / "old.txt").write_text("completely original alpha content\n")
    base_sha = _commit(repo, "base")

    (repo / "old.txt").unlink()
    (repo / "new.txt").write_text("totally unrelated beta payload 123456\n")
    head_sha = _commit(repo, "replace")

    result = collect_write_set(
        base_sha,
        head_sha,
        diff_kind=WriteDiffKind.IMPLEMENTATION,
        cwd=repo,
    )
    assert result.status is WriteCollectionStatus.COMPLETE
    assert result.entries is not None
    statuses = {(e.old_path, e.new_path, e.status) for e in result.entries}
    assert ("old.txt", None, "D") in statuses
    assert (None, "new.txt", "A") in statuses


def test_collect_write_set_ignores_hostile_git_diff_config(
    tmp_path: Path,
) -> None:
    from orchestune.read_dependencies.git import (
        WriteCollectionStatus,
        WriteDiffKind,
        collect_write_set,
    )

    repo = _init_plain_repo(tmp_path / "hostile-cfg")
    _, sub_sha_1 = _make_gitlink_repo(tmp_path, "sub1", "one\n")
    _, sub_sha_2 = _make_gitlink_repo(tmp_path, "sub2", "two\n")
    (repo / "secret.txt").write_text("before\n")
    _git(repo, "add", "secret.txt")
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{sub_sha_1},sub")
    _git(repo, "commit", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")

    (repo / "secret.txt").write_text("after\n")
    _git(repo, "add", "secret.txt")
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{sub_sha_2},sub")
    _git(repo, "commit", "-m", "head")
    head_sha = _git(repo, "rev-parse", "HEAD")

    # Configure hostile settings that would otherwise hide submodule/text/external diffs.
    _git(repo, "config", "diff.ignoreSubmodules", "all")
    _git(repo, "config", "diff.external", "/bin/false")
    _git(repo, "config", "diff.custom.textconv", "/bin/false")
    (repo / ".gitattributes").write_text("*.txt diff=custom\n")

    result = collect_write_set(
        base_sha,
        head_sha,
        diff_kind=WriteDiffKind.PARENT_INTEGRATION,
        cwd=repo,
    )
    assert result.status is WriteCollectionStatus.COMPLETE
    assert result.entries is not None
    seen = {e.new_path for e in result.entries}
    assert "secret.txt" in seen
    assert "sub" in seen
    sub_entry = next(e for e in result.entries if e.new_path == "sub")
    assert sub_entry.old_oid == sub_sha_1
    assert sub_entry.new_oid == sub_sha_2


def test_collect_write_set_confirmed_empty_and_original_base_isolation(
    tmp_path: Path,
) -> None:
    from orchestune.read_dependencies.git import (
        WriteCollectionStatus,
        WriteDiffKind,
        collect_write_set,
    )

    repo = _init_plain_repo(tmp_path / "empty-and-base")
    (repo / "app.py").write_text("v1\n")
    base_sha = _commit(repo, "base")

    # Temporary change reverted in a subsequent commit -> confirmed empty W.
    (repo / "app.py").write_text("temp\n")
    _commit(repo, "temp")
    (repo / "app.py").write_text("v1\n")
    reverted_head = _commit(repo, "revert")

    empty_result = collect_write_set(
        base_sha,
        reverted_head,
        diff_kind=WriteDiffKind.IMPLEMENTATION,
        cwd=repo,
    )
    assert empty_result.status is WriteCollectionStatus.COMPLETE
    assert empty_result.entries == ()
    assert empty_result.is_confirmed_empty is True

    # Parent advances on a sibling branch; comparing pinned base -> child HEAD
    # must NOT pull in parent-side edits.
    _git(repo, "checkout", "-b", "parent-branch", base_sha)
    (repo / "parent_only.py").write_text("parent\n")
    parent_advanced = _commit(repo, "parent advance")
    _git(repo, "checkout", "-b", "child-branch", base_sha)
    (repo / "child_only.py").write_text("child\n")
    child_head = _commit(repo, "child edit")

    child_w = collect_write_set(
        base_sha,
        child_head,
        diff_kind=WriteDiffKind.IMPLEMENTATION,
        cwd=repo,
    )
    assert child_w.status is WriteCollectionStatus.COMPLETE
    assert child_w.entries is not None
    assert {e.new_path for e in child_w.entries} == {"child_only.py"}

    parent_w = collect_write_set(
        base_sha,
        parent_advanced,
        diff_kind=WriteDiffKind.PARENT_INTEGRATION,
        cwd=repo,
    )
    assert parent_w.entries is not None
    assert {e.new_path for e in parent_w.entries} == {"parent_only.py"}


def test_collect_write_set_fails_closed_on_missing_shallow_and_bad_output(
    repository: tuple[Path, str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from orchestune.read_dependencies.git import (
        WriteCollectionStatus,
        WriteDiffKind,
        collect_write_set,
    )

    repo, old_sha, new_sha = repository

    missing = collect_write_set(
        old_sha, "f" * 40, diff_kind=WriteDiffKind.IMPLEMENTATION, cwd=repo
    )
    assert missing.status is WriteCollectionStatus.UNKNOWN
    assert missing.entries is None
    assert missing.is_confirmed_empty is False
    assert missing.failure_reason is UnknownReason.OBJECT_MISSING

    clone = tmp_path / "shallow-w"
    _git(tmp_path, "clone", "--quiet", "--depth=1", f"file://{repo}", str(clone))
    shallow = collect_write_set(
        old_sha, new_sha, diff_kind=WriteDiffKind.IMPLEMENTATION, cwd=clone
    )
    assert shallow.status is WriteCollectionStatus.UNKNOWN
    assert shallow.entries is None
    assert shallow.failure_reason is UnknownReason.SHALLOW_HISTORY
    assert shallow.recovery_hint is not None

    def truncated_diff(args: list[str], **_kwargs: object) -> GitResult:
        if args[0] == "rev-parse":
            if args[-1].endswith("^{commit}"):
                return GitResult(0, f"{args[-1].removesuffix('^{commit}')}\n", "")
            if args[-1].endswith("^{tree}"):
                return GitResult(0, f"{'a' * 40}\n", "")
            return GitResult(0, "false\n", "")
        return GitResult(0, f":100644 100644 {'1' * 40} {'2' * 40} M\0changed.txt", "")

    monkeypatch.setattr(git_adapter, "run_git", truncated_diff)
    monkeypatch.setattr(git_adapter, "run_git_raw", truncated_diff)
    bad = collect_write_set(
        old_sha, new_sha, diff_kind=WriteDiffKind.INTEGRATION_FIX, cwd=repo
    )
    assert bad.status is WriteCollectionStatus.UNKNOWN
    assert bad.entries is None
    assert bad.failure_reason is UnknownReason.EVIDENCE_MISMATCH
    assert bad.to_write_set().entries is None

    def git_error(*_args: object, **_kwargs: object) -> GitResult:
        raise OSError("boom")

    monkeypatch.setattr(git_adapter, "run_git", git_error)
    monkeypatch.setattr(git_adapter, "run_git_raw", git_error)
    errored = collect_write_set(
        old_sha, new_sha, diff_kind=WriteDiffKind.MAIN_PROMOTION, cwd=repo
    )
    assert errored.status is WriteCollectionStatus.UNKNOWN
    assert errored.entries is None
    assert errored.failure_reason is UnknownReason.FETCH_FAILED


def test_collect_write_set_large_diff_scale(tmp_path: Path) -> None:
    import time

    from orchestune.read_dependencies.git import (
        WriteCollectionStatus,
        WriteDiffKind,
        collect_write_set,
    )

    repo = _init_plain_repo(tmp_path / "large")
    (repo / "anchor.txt").write_text("0\n")
    base_sha = _commit(repo, "base")

    for i in range(250):
        (repo / f"f_{i:03d}.txt").write_text(f"payload {i}\n")
    head_sha = _commit(repo, "250 files")

    start = time.monotonic()
    result = collect_write_set(
        base_sha, head_sha, diff_kind=WriteDiffKind.IMPLEMENTATION, cwd=repo
    )
    elapsed = time.monotonic() - start

    assert result.status is WriteCollectionStatus.COMPLETE
    assert result.entries is not None
    assert len(result.entries) == 250
    assert elapsed < 10.0


def test_deviation_helper_and_stage_wrappers_stay_fail_closed(
    repository: tuple[Path, str, str],
) -> None:
    from orchestune.complete.publication import validate_publication_write_set
    from orchestune.complete.service import collect_completion_write_set
    from orchestune.dispatch.locks import compute_footprint_deviations_from_write_set
    from orchestune.dispatch.rebase import collect_task_write_set
    from orchestune.integrator.git_ops import IntegrationMerger
    from orchestune.integrator.read_gate import collect_full_write_set
    from orchestune.integrator.steps import (
        collect_integration_fix_write_set,
        collect_main_promotion_write_set,
    )
    from orchestune.read_dependencies.git import (
        WriteCollectionResult,
        WriteCollectionStatus,
        WriteDiffKind,
    )

    repo, old_sha, new_sha = repository

    w_complete = collect_completion_write_set(old_sha, new_sha, cwd=repo)
    w_task = collect_task_write_set(repo, old_sha, new_sha)
    w_fix = collect_integration_fix_write_set(old_sha, new_sha, cwd=repo)
    w_main = collect_main_promotion_write_set(old_sha, new_sha, cwd=repo)
    w_gate = collect_full_write_set(
        old_sha, new_sha, diff_kind=WriteDiffKind.PARENT_INTEGRATION, cwd=repo
    )
    merger = IntegrationMerger(repo, repo, [])
    w_cand = merger.collect_candidate_write_set(
        old_sha, new_sha, diff_kind=WriteDiffKind.PARENT_INTEGRATION
    )

    for item in (w_complete, w_task, w_fix, w_main, w_gate, w_cand):
        assert item.status is WriteCollectionStatus.COMPLETE
        assert item.entries is not None

    deviated = compute_footprint_deviations_from_write_set(
        w_complete, ("added.txt", "changed.txt")
    )
    assert deviated is not None
    # Rename includes BOTH old_path and new_path when undeclared.
    assert "rename source.txt" in deviated
    assert "renamed target.txt" in deviated
    assert "added.txt" not in deviated

    ok, reason = validate_publication_write_set(w_complete)
    assert ok is True
    assert reason is None

    w_unknown = WriteCollectionResult(
        base_sha=old_sha,
        head_sha="f" * 40,
        diff_kind=WriteDiffKind.IMPLEMENTATION,
        status=WriteCollectionStatus.UNKNOWN,
        entries=None,
        failure_reason=UnknownReason.OBJECT_MISSING,
        detail="missing",
    )
    assert compute_footprint_deviations_from_write_set(w_unknown, ()) is None
    bad_ok, bad_reason = validate_publication_write_set(w_unknown)
    assert bad_ok is False
    assert bad_reason == UnknownReason.OBJECT_MISSING.value


def _git_bytes(repo: Path, *args: str, input_bytes: bytes | None = None) -> bytes:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        input=input_bytes,
    ).stdout


def _commit_raw_tree(
    repo: Path, entries: dict[str, bytes], *, parent: str | None = None
) -> str:
    """Create a commit directly from raw Git tree entries (OS-independent)."""
    subtrees: dict[str, list[tuple[str, bytes]]] = {}
    root_items: list[tuple[str, bytes]] = []
    for rel_path, content in entries.items():
        blob = _git_bytes(
            repo, "hash-object", "-w", "--stdin", input_bytes=content
        ).strip()
        if "/" in rel_path:
            folder, name = rel_path.split("/", 1)
            subtrees.setdefault(folder, []).append((name, blob))
        else:
            root_items.append((rel_path, blob))

    tree_records: list[bytes] = []
    for name, blob in root_items:
        tree_records.append(b"100644 blob " + blob + b"\t" + name.encode("utf-8"))
    for folder, children in sorted(subtrees.items()):
        sub_records = b"\0".join(
            b"100644 blob " + blob + b"\t" + name.encode("utf-8")
            for name, blob in sorted(children)
        )
        if sub_records:
            sub_records += b"\0"
        sub_tree = _git_bytes(repo, "mktree", "-z", input_bytes=sub_records).strip()
        tree_records.append(b"040000 tree " + sub_tree + b"\t" + folder.encode("utf-8"))

    payload = b"\0".join(sorted(tree_records))
    if payload:
        payload += b"\0"
    tree_sha = _git_bytes(repo, "mktree", "-z", input_bytes=payload).strip()
    cmd = ["commit-tree", tree_sha.decode("ascii"), "-m", "raw tree commit"]
    if parent is not None:
        cmd.extend(["-p", parent])
    return _git_bytes(repo, *cmd).decode("ascii").strip()


def test_collect_write_set_preserves_cr_lf_crlf_backslash_tab_space_distinction(
    tmp_path: Path,
) -> None:
    from orchestune.read_dependencies.git import (
        WriteCollectionStatus,
        WriteDiffKind,
        collect_write_set,
    )

    repo = _init_plain_repo(tmp_path / "special-raw")
    base_sha = _commit_raw_tree(repo, {"anchor.txt": b"base\n"})

    special_paths = {
        "dir\rname.txt": b"cr\n",
        "dir\nname.txt": b"lf\n",
        "dir\r\nname.txt": b"crlf\n",
        "dir\tname.txt": b"tab\n",
        "dir name.txt": b"space\n",
        "dir\\name.txt": b"backslash\n",
        "dir/name.txt": b"slash\n",
    }
    head_sha = _commit_raw_tree(
        repo, {"anchor.txt": b"base\n", **special_paths}, parent=base_sha
    )

    result = collect_write_set(
        base_sha,
        head_sha,
        diff_kind=WriteDiffKind.IMPLEMENTATION,
        cwd=repo,
    )
    assert result.status is WriteCollectionStatus.COMPLETE
    assert result.entries is not None
    assert len(result.entries) == len(special_paths)
    collected_paths = {e.new_path for e in result.entries}
    assert collected_paths == set(special_paths)

    with pytest.raises(ValueError):
        result.to_write_set()


def test_to_write_set_rejects_lossy_backslash_conversion() -> None:
    from orchestune.read_dependencies.git import (
        CollectedWriteEntry,
        WriteCollectionResult,
        WriteCollectionStatus,
        WriteDiffKind,
    )

    sha = "1" * 40
    oid = "2" * 40
    backslash_only = WriteCollectionResult(
        base_sha=sha,
        head_sha=sha,
        diff_kind=WriteDiffKind.IMPLEMENTATION,
        status=WriteCollectionStatus.COMPLETE,
        entries=(
            CollectedWriteEntry(
                old_path=None,
                new_path="dir\\name.txt",
                status="A",
                change_kind="add",
                old_mode=None,
                new_mode="100644",
                old_oid=None,
                new_oid=oid,
            ),
        ),
    )
    with pytest.raises(ValueError, match="lossy|non-reversible|mismatch"):
        backslash_only.to_write_set()

    colliding = WriteCollectionResult(
        base_sha=sha,
        head_sha=sha,
        diff_kind=WriteDiffKind.IMPLEMENTATION,
        status=WriteCollectionStatus.COMPLETE,
        entries=(
            CollectedWriteEntry(
                old_path=None,
                new_path="dir\\name.txt",
                status="A",
                change_kind="add",
                old_mode=None,
                new_mode="100644",
                old_oid=None,
                new_oid=oid,
            ),
            CollectedWriteEntry(
                old_path=None,
                new_path="dir/name.txt",
                status="A",
                change_kind="add",
                old_mode=None,
                new_mode="100644",
                old_oid=None,
                new_oid=oid,
            ),
        ),
    )
    with pytest.raises(ValueError, match="lossy|non-reversible|mismatch"):
        colliding.to_write_set()


def test_collect_write_set_from_subdir_ignores_diff_relative_and_hostile_config(
    tmp_path: Path,
) -> None:
    from orchestune.read_dependencies.git import (
        WriteCollectionStatus,
        WriteDiffKind,
        collect_write_set,
    )

    repo = _init_plain_repo(tmp_path / "subdir-hostile")
    _, sub_sha_1 = _make_gitlink_repo(tmp_path, "s1", "one\n")
    _, sub_sha_2 = _make_gitlink_repo(tmp_path, "s2", "two\n")
    (repo / "root_file.txt").write_text("before\n")
    (repo / "sub").mkdir()
    (repo / "sub" / "sub_file.txt").write_text("before\n")
    _git(repo, "add", "root_file.txt", "sub/sub_file.txt")
    _git(
        repo,
        "update-index",
        "--add",
        "--cacheinfo",
        f"160000,{sub_sha_1},gitlink_sub",
    )
    _git(repo, "commit", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")

    (repo / "root_file.txt").write_text("after\n")
    (repo / "sub" / "sub_file.txt").write_text("after\n")
    _git(repo, "add", "root_file.txt", "sub/sub_file.txt")
    _git(
        repo,
        "update-index",
        "--add",
        "--cacheinfo",
        f"160000,{sub_sha_2},gitlink_sub",
    )
    _git(repo, "commit", "-m", "head")
    head_sha = _git(repo, "rev-parse", "HEAD")

    # Enable every hostile diff/core setting simultaneously and run from sub/.
    _git(repo, "config", "diff.relative", "true")
    _git(repo, "config", "diff.ignoreSubmodules", "all")
    _git(repo, "config", "diff.external", "/bin/false")
    _git(repo, "config", "diff.custom.textconv", "/bin/false")
    _git(repo, "config", "diff.noprefix", "true")
    _git(repo, "config", "diff.mnemonicPrefix", "true")
    _git(repo, "config", "diff.renames", "false")
    _git(repo, "config", "diff.orderFile", "/nonexistent/orderfile")
    _git(repo, "config", "diff.submodule", "log")
    _git(repo, "config", "core.quotepath", "true")
    _git(repo, "config", "core.pager", "/bin/false")
    (repo / ".gitattributes").write_text("*.txt diff=custom\n")

    result = collect_write_set(
        base_sha,
        head_sha,
        diff_kind=WriteDiffKind.IMPLEMENTATION,
        cwd=repo / "sub",
    )
    assert result.status is WriteCollectionStatus.COMPLETE
    assert result.entries is not None
    paths = {e.new_path for e in result.entries}
    assert paths == {"root_file.txt", "sub/sub_file.txt", "gitlink_sub"}
    gitlink = next(e for e in result.entries if e.new_path == "gitlink_sub")
    assert gitlink.old_oid == sub_sha_1
    assert gitlink.new_oid == sub_sha_2
