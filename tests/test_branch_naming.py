"""Tests for orchestune.branch_naming — the single source of truth for
building/parsing Orchestune task branch names (Issue #777)."""

from __future__ import annotations

import pytest

from orchestune.branch_naming import (
    CLOUD_ROUTINE_TASK_BRANCH_PREFIX,
    DEFAULT_TASK_BRANCH_PREFIX,
    ParsedTaskBranch,
    branch_matches_task,
    build_task_branch_name,
    default_task_branch_prefix,
    parse_task_branch_name,
)


class TestBuildTaskBranchName:
    def test_default_prefix_is_task(self) -> None:
        """既定値は`task`（#2065）。マルチエージェント対応に合わせ、親ブランチ
        `parent/issue-<N>` と対になる一般名詞へ変更した。既存の
        `claude/issue-*` ブランチは prefix 非依存のパーサで読み取り互換を維持し、
        `claude/` へのフォールバックは `cloud-routine` ターゲット専用。"""
        assert DEFAULT_TASK_BRANCH_PREFIX == "task"
        assert build_task_branch_name(123, "abc") == "task/issue-123-abc"

    def test_custom_prefix(self) -> None:
        assert (
            build_task_branch_name(123, "abc", prefix="codex") == "codex/issue-123-abc"
        )

    def test_none_subtask_id_falls_back_to_task(self) -> None:
        assert build_task_branch_name(5, None) == "task/issue-5-task"

    def test_empty_subtask_id_falls_back_to_task(self) -> None:
        assert build_task_branch_name(5, "") == "task/issue-5-task"


class TestDefaultTaskBranchPrefix:
    def test_cloud_routine_prefix_constant_is_claude(self) -> None:
        assert CLOUD_ROUTINE_TASK_BRANCH_PREFIX == "claude"

    @pytest.mark.parametrize(
        "target_name",
        [
            None,
            "claude-cli",
            "codex-cli",
            "agy-cli",
            "grok-cli",
            "codex-cloud",
            "local",
            "",
        ],
    )
    def test_non_cloud_routine_targets_use_task(self, target_name: str | None) -> None:
        assert default_task_branch_prefix(target_name) == "task"

    def test_cloud_routine_target_falls_back_to_claude(self) -> None:
        """Claude Code Cloud Routine のデフォルト push 制限（`claude/` のみ許可）
        に合わせ、`cloud-routine` ターゲット時のみ `claude` を返す。"""
        assert default_task_branch_prefix("cloud-routine") == "claude"

    def test_rejects_hierarchical_prefix(self) -> None:
        """`parse_task_branch_name`はprefixを単一セグメントとして解釈するため、
        `team/codex`のような階層prefixを許すと自身の出力を読み戻せなくなる。
        生成側で弾いてround-trip不変条件を保つ。"""
        with pytest.raises(ValueError, match="single non-empty path segment"):
            build_task_branch_name(42, "x", prefix="team/codex")

    def test_rejects_empty_prefix(self) -> None:
        with pytest.raises(ValueError, match="single non-empty path segment"):
            build_task_branch_name(42, "x", prefix="")

    @pytest.mark.parametrize("prefix", ["claude", "codex", "agy", "feat", "fix"])
    @pytest.mark.parametrize("subtask_id", ["a", "multi-part-subtask", "a/b", None])
    def test_every_built_name_round_trips(
        self, prefix: str, subtask_id: str | None
    ) -> None:
        built = build_task_branch_name(42, subtask_id, prefix=prefix)
        parsed = parse_task_branch_name(built)
        assert parsed is not None
        assert parsed.prefix == prefix
        assert parsed.issue_number == 42
        assert parsed.subtask_id == (subtask_id or "task")


class TestParseTaskBranchName:
    def test_parses_claude_prefixed_branch(self) -> None:
        assert parse_task_branch_name("claude/issue-123-abc") == ParsedTaskBranch(
            prefix="claude", issue_number=123, subtask_id="abc"
        )

    def test_parses_arbitrary_prefixes(self) -> None:
        for prefix in ("codex", "agy", "feat", "fix", "task", "docs"):
            branch = f"{prefix}/issue-42-mysubtask"
            assert parse_task_branch_name(branch) == ParsedTaskBranch(
                prefix=prefix, issue_number=42, subtask_id="mysubtask"
            )

    def test_subtask_id_may_contain_hyphens(self) -> None:
        assert parse_task_branch_name(
            "claude/issue-7-generation-contract"
        ) == ParsedTaskBranch(
            prefix="claude", issue_number=7, subtask_id="generation-contract"
        )

    def test_rejects_parent_base_branch_without_subtask(self) -> None:
        # `parent/issue-{N}` (no subtask suffix) is a stacked-task *base*
        # branch, not a task branch — must not be misparsed as one.
        assert parse_task_branch_name("parent/issue-700") is None

    def test_rejects_non_matching_shapes(self) -> None:
        assert parse_task_branch_name("main") is None
        assert parse_task_branch_name("issue-123-abc") is None
        assert parse_task_branch_name("claude/feature-123") is None
        assert parse_task_branch_name("") is None

    def test_round_trips_with_build(self) -> None:
        built = build_task_branch_name(9, "subtask-x", prefix="feat")
        assert parse_task_branch_name(built) == ParsedTaskBranch(
            prefix="feat", issue_number=9, subtask_id="subtask-x"
        )


class TestBranchMatchesTask:
    def test_matches_issue_only_across_any_prefix(self) -> None:
        assert branch_matches_task("codex/issue-42-a", 42)
        assert branch_matches_task("feat/issue-42-anything", 42)

    def test_rejects_different_issue_number(self) -> None:
        assert not branch_matches_task("claude/issue-42-a", 43)

    def test_matches_subtask_id_when_given(self) -> None:
        assert branch_matches_task("claude/issue-42-a", 42, "a")
        assert not branch_matches_task("claude/issue-42-a", 42, "b")

    def test_subtask_id_none_or_empty_normalizes_to_task(self) -> None:
        assert branch_matches_task("claude/issue-42-task", 42, None)
        assert branch_matches_task("claude/issue-42-task", 42, "")

    def test_rejects_unparsable_branch(self) -> None:
        """`Closes #N`だけを持つ無関係なブランチ名は形状不一致で弾く
        （`_is_orchestune_issue_branch`の安全弁が緩まないことの根拠）。"""
        assert not branch_matches_task("main", 42)
        assert not branch_matches_task("some-unrelated-branch", 42)
        assert not branch_matches_task("", 42)
