import ast
import json
import subprocess
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import patch

import pytest

from orchestune.dispatch.config.model import DispatcherConfig
from orchestune.forge import (
    REQUIRED_LABELS,
    BootstrapResult,
    Forge,
    ForgeAuthError,
    ForgeError,
    GitHubForge,
    IssueForge,
    LabelSpec,
    PullRequestForge,
    RepoAdminForge,
)
from orchestune.forge.admin import GitHubRepoAdminMixin
from orchestune.forge.graphql_fallback import GraphQLFallbackMixin
from orchestune.forge.issue_comments import GitHubIssueCommentMixin
from orchestune.forge.issue_relationships import GitHubIssueRelationshipMixin
from orchestune.forge.issues import GitHubIssueMixin
from orchestune.forge.pr_merge_state import GitHubPullRequestMergeStateMixin
from orchestune.forge.pr_reviews import GitHubPullRequestReviewMixin
from orchestune.forge.prs import GitHubPullRequestMixin
from orchestune.integrator.types import IntegratorConfig
from orchestune.models import IssueRecord
from orchestune.validation import validate_label as _validate_label


class TestGitHubForgeCheckAuth:
    def test_raises_when_gh_binary_missing(self):
        with (
            patch("orchestune.forge.shutil.which", return_value=None),
            patch("orchestune.forge.subprocess.run") as mock_run,
        ):
            with pytest.raises(ForgeAuthError, match="gh"):
                GitHubForge().check_auth()
            mock_run.assert_not_called()

    def test_passes_when_gh_auth_status_succeeds(self):
        with (
            patch("orchestune.forge.shutil.which", return_value="/usr/bin/gh"),
            patch("orchestune.forge.subprocess.run") as mock_run,
        ):
            mock_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout="", stderr=""
            )
            GitHubForge().check_auth()

        called_args = mock_run.call_args.args[0]
        assert called_args == ["gh", "auth", "status"]

    def test_raises_when_gh_auth_status_fails(self):
        with (
            patch("orchestune.forge.shutil.which", return_value="/usr/bin/gh"),
            patch("orchestune.forge.subprocess.run") as mock_run,
        ):
            mock_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=1, stdout="", stderr="not logged in"
            )
            with pytest.raises(ForgeAuthError, match="not logged in"):
                GitHubForge().check_auth()

    def test_check_auth_does_not_use_check_true(self):
        with (
            patch("orchestune.forge.shutil.which", return_value="/usr/bin/gh"),
            patch("orchestune.forge.subprocess.run") as mock_run,
        ):
            mock_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout="", stderr=""
            )
            GitHubForge().check_auth()

        assert mock_run.call_args.kwargs.get("check") is not True

    def test_check_auth_specifies_utf8_encoding_and_replace_errors(self):
        with (
            patch("orchestune.forge.shutil.which", return_value="/usr/bin/gh"),
            patch("orchestune.forge.subprocess.run") as mock_run,
        ):
            mock_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout="", stderr=""
            )
            GitHubForge().check_auth()

        assert mock_run.call_args.kwargs.get("encoding") == "utf-8"
        assert mock_run.call_args.kwargs.get("errors") == "replace"


class TestGitHubForgeEnsureLabels:
    def _labels(self):
        return (
            LabelSpec("status:queued", "0E8A16", "queued"),
            LabelSpec("status:blocked", "B60205", "blocked"),
            LabelSpec("priority:high", "D93F0B", "high priority"),
        )

    def test_lists_existing_labels_once(self):
        with patch("orchestune.forge.subprocess.run") as mock_run:
            mock_run.side_effect = [
                subprocess.CompletedProcess(
                    args=[],
                    returncode=0,
                    stdout='[{"name": "status:queued"}]',
                    stderr="",
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout="", stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout="", stderr=""
                ),
            ]
            GitHubForge().ensure_labels(self._labels())

        list_calls = [
            call for call in mock_run.call_args_list if "list" in call.args[0]
        ]
        assert len(list_calls) == 1

    def test_creates_only_missing_labels(self):
        with patch("orchestune.forge.subprocess.run") as mock_run:
            mock_run.side_effect = [
                subprocess.CompletedProcess(
                    args=[],
                    returncode=0,
                    stdout='[{"name": "status:queued"}]',
                    stderr="",
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout="", stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout="", stderr=""
                ),
            ]
            result = GitHubForge().ensure_labels(self._labels())

        create_calls = [
            call for call in mock_run.call_args_list if "create" in call.args[0]
        ]
        assert len(create_calls) == 2
        assert set(result.created_labels) == {"status:blocked", "priority:high"}
        assert set(result.existing_labels) == {"status:queued"}

    def test_ensure_labels_validates_label_names_before_subprocess(self):
        bad_labels = (LabelSpec("bad label; rm -rf", "000000", "bad"),)
        with patch("orchestune.forge.subprocess.run") as mock_run:
            with pytest.raises(ValueError, match="ラベル"):
                GitHubForge().ensure_labels(bad_labels)
            mock_run.assert_not_called()

    def test_create_label_command_shape(self):
        with patch("orchestune.forge.subprocess.run") as mock_run:
            mock_run.side_effect = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout="[]", stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout="", stderr=""
                ),
            ]
            GitHubForge().ensure_labels((LabelSpec("risk:flagged", "E11D21", "risky"),))

        create_call = [
            call for call in mock_run.call_args_list if "create" in call.args[0]
        ][0]
        argv = create_call.args[0]
        assert argv == [
            "gh",
            "label",
            "create",
            "risk:flagged",
            "--color",
            "E11D21",
            "--description",
            "risky",
        ]
        assert "--force" not in argv
        assert create_call.kwargs.get("encoding") == "utf-8"
        assert create_call.kwargs.get("errors") == "replace"

    def test_list_labels_specifies_utf8_encoding_and_replace_errors(self):
        with patch("orchestune.forge.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout="[]", stderr=""
            )
            GitHubForge()._list_existing_label_names()

        assert mock_run.call_args.kwargs.get("encoding") == "utf-8"
        assert mock_run.call_args.kwargs.get("errors") == "replace"

    def test_ensure_labels_is_idempotent_when_all_labels_exist(self):
        labels = self._labels()
        with patch("orchestune.forge.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=str([{"name": label.name} for label in labels]).replace(
                    "'", '"'
                ),
                stderr="",
            )
            result = GitHubForge().ensure_labels(labels)

        create_calls = [
            call for call in mock_run.call_args_list if "create" in call.args[0]
        ]
        assert create_calls == []
        assert result.created_labels == ()
        assert set(result.existing_labels) == {label.name for label in labels}

    def test_detects_required_label_beyond_first_100(self):
        # 100件を超えるlabelsが存在し、必須labelが101件目(一覧の末尾)にある
        # ケースでも既存として検出され、誤って再作成されないことを確認する。
        existing = [{"name": f"other-label-{i}"} for i in range(99)]
        existing.append({"name": "status:queued"})
        existing.append({"name": "status:blocked"})
        with patch("orchestune.forge.subprocess.run") as mock_run:
            mock_run.side_effect = [
                subprocess.CompletedProcess(
                    args=[],
                    returncode=0,
                    stdout=json.dumps(existing),
                    stderr="",
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout="", stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout="", stderr=""
                ),
            ]
            result = GitHubForge().ensure_labels(self._labels())

        list_call = [
            call for call in mock_run.call_args_list if "list" in call.args[0]
        ][0]
        argv = list_call.args[0]
        limit_index = argv.index("--limit") + 1
        assert int(argv[limit_index]) > 100

        create_calls = [
            call for call in mock_run.call_args_list if "create" in call.args[0]
        ]
        assert {call.args[0][3] for call in create_calls} == {"priority:high"}
        assert "status:queued" in result.existing_labels

    def test_raises_forge_error_when_label_list_may_be_truncated(self):
        from orchestune.forge import _LABEL_LIST_LIMIT

        existing = [{"name": f"label-{i}"} for i in range(_LABEL_LIST_LIMIT)]
        with (
            patch("orchestune.forge.subprocess.run") as mock_run,
        ):
            mock_run.return_value = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=json.dumps(existing),
                stderr="",
            )
            with pytest.raises(ForgeError, match="打ち切"):
                GitHubForge().ensure_labels(self._labels())

        create_calls = [
            call for call in mock_run.call_args_list if "create" in call.args[0]
        ]
        assert create_calls == []


class TestRequiredLabels:
    _EXPECTED_NAMES = {
        "status:queued",
        "status:blocked",
        "status:blocked-recompute",
        "status:blocked-human-review",
        "status:done",
        "status:external-lock",
        "status:force-serial",
        "status:in-progress",
        "status:manual-merge-required",
        "status:not-needed",
        "priority:high",
        "priority:medium",
        "priority:low",
        "risk:flagged",
        "progress:partial",
        "not-needed-review:passed",
        "not-needed-review:pending",
        "not-needed-review:failed",
        "integration:included",
        "integration:finalization-blocked",
        "integration:parent-branch-stale",
        "ci:base-branch-red",
    }

    def test_required_labels_contains_all_canonical_labels(self):
        assert {label.name for label in REQUIRED_LABELS} == self._EXPECTED_NAMES

    def test_required_labels_all_pass_validate_label(self):
        for label in REQUIRED_LABELS:
            assert _validate_label(label.name) == label.name

    def test_required_labels_have_non_empty_descriptions_and_valid_colors(self):
        for label in REQUIRED_LABELS:
            assert label.description
            assert len(label.color) == 6
            int(label.color, 16)


class TestBootstrapResult:
    def test_is_frozen_dataclass_with_expected_fields(self):
        result = BootstrapResult(created_labels=("a",), existing_labels=("b",))
        assert result.created_labels == ("a",)
        assert result.existing_labels == ("b",)
        with pytest.raises(FrozenInstanceError):
            result.created_labels = ("c",)


class TestForgeProtocols:
    def test_github_forge_composes_focused_implementation_mixins(self):
        assert issubclass(GitHubForge, GitHubIssueMixin)
        assert issubclass(GitHubForge, GitHubPullRequestMixin)
        assert issubclass(GitHubForge, GitHubRepoAdminMixin)
        assert issubclass(GitHubForge, GitHubIssueCommentMixin)
        assert issubclass(GitHubForge, GitHubIssueRelationshipMixin)
        assert issubclass(GitHubForge, GitHubPullRequestMergeStateMixin)
        assert issubclass(GitHubForge, GitHubPullRequestReviewMixin)

    def test_composite_mixins_inherit_focused_operation_mixins(self):
        assert issubclass(GitHubIssueMixin, GitHubIssueCommentMixin)
        assert issubclass(GitHubIssueMixin, GitHubIssueRelationshipMixin)
        assert issubclass(GitHubIssueMixin, GraphQLFallbackMixin)

        assert issubclass(GitHubPullRequestMixin, GitHubPullRequestMergeStateMixin)
        assert issubclass(GitHubPullRequestMixin, GitHubPullRequestReviewMixin)
        assert issubclass(GitHubPullRequestMixin, GraphQLFallbackMixin)

        for mixin in (
            GitHubIssueCommentMixin,
            GitHubIssueRelationshipMixin,
            GitHubPullRequestMergeStateMixin,
            GitHubPullRequestReviewMixin,
        ):
            assert not issubclass(mixin, GraphQLFallbackMixin)

    def test_focused_operation_mixins_method_ownership(self):
        def _methods(cls: type) -> set[str]:
            return {
                name
                for name, val in cls.__dict__.items()
                if not name.startswith("__") and callable(val)
            }

        expected_issue_methods = {
            "add_label",
            "remove_label",
            "_remove_label_rest",
            "get_issue",
            "_get_issue_graphql",
            "_get_issue_rest",
            "get_issue_state",
            "get_issue_states",
            "get_issue_labels",
            "get_issue_state_and_labels",
            "create_issue",
            "update_issue_body",
            "update_issue_title",
            "close_issue",
            "list_issues_by_label",
            "list_issues_in_range",
            "find_open_issues_by_exact_title",
            "find_issues_by_parent_metadata",
            "find_open_epic_issues",
            "get_issue_reference",
            "get_repository_slug",
        }
        expected_comment_methods = {
            "add_comment",
            "list_comments",
            "list_pr_comments",
            "list_all_issue_comments",
            "list_issue_comments_batch",
            "create_issue_comment",
            "list_notice_trusted_authors",
            "get_authenticated_user",
            "get_label_actor",
            "get_actor_permission",
            "get_issue_last_reopened_at",
        }
        expected_relationship_methods = {
            "list_sub_issues",
            "add_sub_issue",
            "remove_sub_issue",
            "set_blocked_by",
            "remove_blocked_by",
            "_get_issue_for_relationship",
            "_run_relationship_command",
        }
        expected_pr_methods = {
            "delete_branch",
            "merge_pull_request",
            "create_pull_request",
            "update_pull_request",
            "close_pull_request",
            "get_pull_request",
            "_get_pull_request_graphql",
            "list_prs",
            "list_cleanup_prs",
            "list_merged_prs_for_base",
            "list_open_prs",
            "_fetch_all_pr_files",
            "_parse_pr_record",
            "_is_check_passing",
            "_status_check_contexts",
        }
        expected_merge_state_methods = {
            "is_branch_merged_into",
            "get_merged_pr_timestamp",
            "branch_exists",
            "branches_present",
            "_query_branch_chunk",
            "_record_branch_chunk",
            "is_current_branch_tip_merged_into",
            "get_current_branch_tip_sha_if_merged_into",
            "is_merge_commit_reachable_from",
            "list_required_status_checks",
            "inspect_merge_protection_capabilities",
        }
        expected_review_methods = {
            "list_commit_checks",
            "_list_pr_review_items",
            "list_pull_request_reviews",
            "list_pull_request_review_comments",
        }

        assert _methods(GitHubIssueMixin) == expected_issue_methods
        assert _methods(GitHubIssueCommentMixin) == expected_comment_methods
        assert _methods(GitHubIssueRelationshipMixin) == expected_relationship_methods
        assert _methods(GitHubPullRequestMixin) == expected_pr_methods
        assert (
            _methods(GitHubPullRequestMergeStateMixin) == expected_merge_state_methods
        )
        assert _methods(GitHubPullRequestReviewMixin) == expected_review_methods

    def test_legacy_facade_resolves_to_extracted_implementations(self):
        assert GitHubForge.list_issues_by_label is GitHubIssueMixin.list_issues_by_label
        assert GitHubForge.list_prs is GitHubPullRequestMixin.list_prs
        assert GitHubForge.ensure_labels is GitHubRepoAdminMixin.ensure_labels

    def test_github_forge_implements_each_focused_protocol(self):
        forge = GitHubForge()

        assert isinstance(forge, IssueForge)
        assert isinstance(forge, PullRequestForge)
        assert isinstance(forge, RepoAdminForge)
        assert isinstance(forge, Forge)

    @pytest.mark.uses_real_forge
    def test_dispatcher_config_creates_default_github_forge(self, tmp_path):
        assert isinstance(
            DispatcherConfig(
                parent_issue_number=100,
                events_log_path=tmp_path / "events.jsonl",
            ).forge,
            GitHubForge,
        )

    @pytest.mark.uses_real_forge
    def test_integrator_config_creates_default_github_forge(self):
        assert isinstance(
            IntegratorConfig(
                parent_issue_number=100,
            ).forge,
            GitHubForge,
        )

    def test_dispatcher_config_accepts_fake_forge_without_mock_patch(self, tmp_path):
        class FakeForge(GitHubForge):
            def list_issues_by_label(
                self, label: str, state: str = "open", limit: int = 1000
            ) -> list[IssueRecord]:
                return [
                    IssueRecord(
                        number=290,
                        title=label,
                        body=state,
                        labels=(),
                        created_at=str(limit),
                    )
                ]

        fake_forge = FakeForge()
        config = DispatcherConfig(
            parent_issue_number=100,
            events_log_path=tmp_path / "events.jsonl",
            forge=fake_forge,
        )

        assert config.forge is fake_forge
        assert config.forge.list_issues_by_label("status:queued") == [
            IssueRecord(
                number=290,
                title="status:queued",
                body="open",
                labels=(),
                created_at="1000",
            )
        ]

    def test_gh_command_literals_exist_only_in_focused_forge_modules(self):
        forge_root = Path(__file__).parents[1] / "orchestune" / "forge"
        modules_with_gh_commands: set[str] = set()

        for path in forge_root.glob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.List | ast.Tuple) or not node.elts:
                    continue
                command = node.elts[0]
                if isinstance(command, ast.Constant) and command.value == "gh":
                    modules_with_gh_commands.add(path.name)

        assert modules_with_gh_commands == {
            "admin.py",
            "issue_comments.py",
            "issue_relationships.py",
            "issues.py",
            # #1334: REST fallbacks for issue operations when GraphQL is unavailable.
            "issues_rest.py",
            "pr_merge_state.py",
            "pr_reviews.py",
            "prs.py",
            # #1336: REST fallback for pull request evidence.
            "prs_rest.py",
        }


class TestGitHubForgeRun:
    def test_run_specifies_utf8_encoding_and_replace_errors(self):
        with patch("orchestune.forge.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout="output", stderr=""
            )
            res = GitHubForge()._run(["gh", "issue", "view", "1"])

        assert res == "output"
        assert mock_run.call_args.kwargs.get("encoding") == "utf-8"
        assert mock_run.call_args.kwargs.get("errors") == "replace"
        assert mock_run.call_args.kwargs.get("text") is True
        assert mock_run.call_args.kwargs.get("check") is True

    def test_run_passes_input_text_with_utf8(self):
        with patch("orchestune.forge.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=b"created", stderr=b""
            )
            res = GitHubForge()._run(
                ["gh", "issue", "create", "--body-file", "-"],
                input_text="日本語本文とタイトル\n🌟",
            )

        assert res == "created"
        # #664: stdinを渡す経路はUTF-8バイト列で書き込み、出力は自前で復号する
        # （OSによる改行変換を避けるため）。
        assert (
            mock_run.call_args.kwargs.get("input")
            == "日本語本文とタイトル\n🌟".encode()
        )
        assert mock_run.call_args.kwargs.get("text") is not True

    def test_run_normalizes_crlf_in_input_text_to_prevent_cr_accumulation(self):
        # Issue #558: Windows上ではtext=Trueでのsubprocess stdin書き込み時に
        # \nが\r\nへ変換される。既にCRLFを含む本文(GitHubから再取得した既存
        # Issue本文など)をそのまま渡すと、書き込みのたびに\rが積み上がる。
        # _run()側で事前にCRLF/CRをLFへ正規化することで、この蓄積を防ぐ。
        # #664: さらにバイト列で書き込むことで、OS側の再変換も断つ。
        with patch("orchestune.forge.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=b"ok", stderr=b""
            )
            GitHubForge()._run(
                ["gh", "issue", "edit", "1", "--body-file", "-"],
                input_text="line1\r\nline2\rline3\n",
            )

        sent_input = mock_run.call_args.kwargs.get("input")
        assert sent_input == b"line1\nline2\nline3\n"
        assert b"\r" not in sent_input

    @pytest.mark.integration
    def test_run_handles_invalid_utf8_bytes_via_replace_errors(self, monkeypatch):
        # 実際にsubprocess.runを実行した際に、不正バイト列が含まれていても
        # errors="replace"により\ufffdに置換されて正常にstrが返ること
        import sys

        # UTF-8として不正なバイト列 b"hello \xff\xfe world" を標準出力に吐くコマンド
        cmd = [
            sys.executable,
            "-c",
            "import sys; sys.stdout.buffer.write(b'hello \\xff\\xfe world\\n')",
        ]
        out = GitHubForge()._run(cmd)
        assert "hello " in out
        assert "\ufffd" in out
        assert "world" in out

    @pytest.mark.integration
    def test_run_decodes_japanese_utf8_output_without_crash(self):
        # UTF-8の日本語文字列を標準出力に吐くコマンド
        import sys

        cmd = [
            sys.executable,
            "-c",
            "import sys; sys.stdout.buffer.write('日本語テスト出力'.encode('utf-8'))",
        ]
        out = GitHubForge()._run(cmd)
        assert out == "日本語テスト出力"


class TestGitHubForgeExecutionScope:
    """#820: the Integrator's scope bounds `gh` calls; the Forge declares it does."""

    def _scope(self, **kwargs):
        from orchestune.infra.execution_deadline import ExecutionScope

        values = {"cycle_seconds": 100, "cleanup_seconds": 30, "command_seconds": 9}
        values.update(kwargs)
        return ExecutionScope(**values)

    def test_github_forge_declares_bounded_execution(self):
        from orchestune.forge import forge_supports_bounded_execution

        assert forge_supports_bounded_execution(GitHubForge()) is True

    def test_a_forge_that_does_not_declare_it_is_not_bounded(self):
        from unittest.mock import MagicMock

        from orchestune.forge import forge_supports_bounded_execution

        # A MagicMock auto-creates truthy attributes; only an explicit True counts.
        assert forge_supports_bounded_execution(MagicMock()) is False
        assert forge_supports_bounded_execution(object()) is False

    def test_no_timeout_is_added_outside_a_scope(self, gh_run):
        GitHubForge()._run(["gh", "issue", "list"])
        assert "timeout" not in gh_run.call_args.kwargs

    def test_the_scope_bounds_a_call_that_had_no_timeout_of_its_own(self, gh_run):
        from orchestune.infra.execution_deadline import activate_scope

        with activate_scope(self._scope()):
            GitHubForge()._run(["gh", "issue", "list"])
        assert gh_run.call_args.kwargs["timeout"] == 9

    def test_the_smaller_of_the_forge_and_scope_limits_applies(self, gh_run):
        from orchestune.infra.execution_deadline import activate_scope

        with activate_scope(self._scope()):
            GitHubForge(timeout_seconds=4)._run(["gh", "issue", "list"])
        assert gh_run.call_args.kwargs["timeout"] == 4

    def test_stdin_calls_are_bounded_too(self, gh_run):
        from orchestune.infra.execution_deadline import activate_scope

        with activate_scope(self._scope()):
            GitHubForge()._run(["gh", "api", "x"], input_text="{}")
        assert gh_run.call_args.kwargs["timeout"] == 9

    def test_an_expired_scope_refuses_to_call_gh(self, gh_run):
        from orchestune.infra.execution_deadline import (
            ExecutionDeadlineExceeded,
            activate_scope,
        )

        scope = self._scope()
        scope.started_at -= 1000
        with activate_scope(scope), pytest.raises(ExecutionDeadlineExceeded):
            GitHubForge()._run(["gh", "issue", "list"])
        gh_run.assert_not_called()

    def test_a_scope_bound_timeout_is_not_swallowed_by_best_effort_code(self, gh_run):
        from orchestune.infra.execution_deadline import (
            ExecutionCommandTimeout,
            activate_scope,
        )

        gh_run.side_effect = subprocess.TimeoutExpired(["gh"], 9)
        with activate_scope(self._scope()), pytest.raises(ExecutionCommandTimeout):
            try:
                GitHubForge()._run(["gh", "issue", "list"])
            except Exception:  # noqa: BLE001 - boundary: prove the scoped timeout is not swallowed
                pytest.fail("the scoped timeout was swallowed by `except Exception`")

    def test_a_forge_timeout_inside_a_scope_is_promoted_even_when_it_is_smaller(
        self, gh_run
    ):
        from orchestune.infra.execution_deadline import (
            ExecutionCommandTimeout,
            activate_scope,
        )

        gh_run.side_effect = subprocess.TimeoutExpired(["gh"], 4)
        with activate_scope(self._scope()), pytest.raises(ExecutionCommandTimeout):
            try:
                GitHubForge(timeout_seconds=4)._run(["gh", "issue", "list"])
            except Exception:  # noqa: BLE001 - boundary: prove the scoped timeout is not swallowed
                pytest.fail("the timed-out write was swallowed by `except Exception`")

    def test_the_forges_own_timeout_keeps_its_exception_outside_a_scope(self, gh_run):
        gh_run.side_effect = subprocess.TimeoutExpired(["gh"], 4)
        with pytest.raises(subprocess.TimeoutExpired):
            GitHubForge(timeout_seconds=4)._run(["gh", "issue", "list"])


class TestAdminMethodsAreBoundedToo:
    """#820: `ensure_labels` is reachable from the Integrator, so it must honour the scope."""

    def _scope(self):
        from orchestune.infra.execution_deadline import ExecutionScope

        return ExecutionScope(cycle_seconds=100, cleanup_seconds=30, command_seconds=9)

    def _label(self):
        from orchestune.forge import LabelSpec

        return LabelSpec("status:done", "0e8a16", "done")

    def test_label_list_and_create_get_the_scope_timeout(self):
        from orchestune.infra.execution_deadline import activate_scope

        with (
            activate_scope(self._scope()),
            patch("orchestune.forge.admin.subprocess.run") as run,
        ):
            run.return_value = subprocess.CompletedProcess(
                [], 0, stdout="[]", stderr=""
            )
            GitHubForge().ensure_labels((self._label(),))

        assert [call.kwargs["timeout"] for call in run.call_args_list] == [9, 9]

    def test_no_timeout_is_added_outside_a_scope(self):
        with patch("orchestune.forge.admin.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess(
                [], 0, stdout="[]", stderr=""
            )
            GitHubForge().ensure_labels((self._label(),))

        assert all("timeout" not in call.kwargs for call in run.call_args_list)

    def test_an_expired_scope_refuses_to_start_gh(self):
        from orchestune.infra.execution_deadline import (
            ExecutionDeadlineExceeded,
            activate_scope,
        )

        scope = self._scope()
        scope.started_at -= 1000
        with (
            activate_scope(scope),
            patch("orchestune.forge.admin.subprocess.run") as run,
            pytest.raises(ExecutionDeadlineExceeded),
        ):
            GitHubForge().ensure_labels((self._label(),))
        run.assert_not_called()

    def test_a_scoped_timeout_is_not_swallowed_by_best_effort_code(self):
        from orchestune.infra.execution_deadline import (
            ExecutionCommandTimeout,
            activate_scope,
        )

        with (
            activate_scope(self._scope()),
            patch(
                "orchestune.forge.admin.subprocess.run",
                side_effect=subprocess.TimeoutExpired(["gh"], 9),
            ),
            pytest.raises(ExecutionCommandTimeout),
        ):
            try:
                GitHubForge().ensure_labels((self._label(),))
            except Exception:  # noqa: BLE001 - boundary: prove the scoped timeout is not swallowed
                pytest.fail("the scoped timeout was swallowed by `except Exception`")


def _graphql_fields(args: list[str]) -> dict[str, str]:
    fields: dict[str, str] = {}
    for flag, value in zip(args, args[1:], strict=False):
        if flag in {"-f", "-F"} and "=" in value:
            key, _, raw = value.partition("=")
            fields[key] = raw
    return fields


def _present_payload(args: list[str], absent: set[str] | None = None) -> str:
    fields = _graphql_fields(args)
    repository = {}
    index = 0
    while f"q{index}" in fields:
        name = fields[f"q{index}"].removeprefix("refs/heads/")
        repository[f"b{index}"] = (
            None
            if absent and name in absent
            else {"name": name, "prefix": "refs/heads/"}
        )
        index += 1
    return json.dumps({"data": {"repository": repository}})


class TestBranchesPresent:
    def _forge(self, run):
        forge = GitHubForge()
        forge._run = run
        return forge

    def test_empty_and_invalid_names_do_not_call_graphql(self):
        def run(_args, input_text=None):
            raise AssertionError("graphql should not run")

        forge = self._forge(run)
        assert forge.branches_present([]) == {}
        assert forge.branches_present(["bad name", "bad name"]) == {"bad name": None}

    def test_two_names_use_one_query_and_null_is_absent(self):
        calls: list[list[str]] = []

        def run(args, input_text=None):
            calls.append(args)
            return _present_payload(args, absent={"missing"})

        result = self._forge(run).branches_present(["present", "missing", "present"])

        assert len(calls) == 1
        assert calls[0][:3] == ["gh", "api", "graphql"]
        assert result == {"present": True, "missing": False}

    def test_fifty_one_names_use_two_queries(self):
        calls: list[list[str]] = []

        def run(args, input_text=None):
            calls.append(args)
            return _present_payload(args)

        names = [f"branch-{index}" for index in range(51)]
        result = self._forge(run).branches_present(names)
        counts = [
            len(
                [
                    key
                    for key in _graphql_fields(args)
                    if key.startswith("q") and key[1:].isdigit()
                ]
            )
            for args in calls
        ]

        assert counts == [50, 1]
        assert result == {name: True for name in names}

    def test_failed_chunk_keeps_a_later_success(self):
        calls = {"n": 0}

        def run(args, input_text=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise subprocess.CalledProcessError(1, args, stderr="HTTP 500")
            return _present_payload(args)

        names = [f"branch-{index}" for index in range(51)]
        result = self._forge(run).branches_present(names)

        assert all(result[name] is None for name in names[:50])
        assert result[names[50]] is True

    def test_own_timeout_keeps_earlier_chunks(self, monkeypatch):
        calls = {"n": 0}

        def fake_run(args, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return subprocess.CompletedProcess(
                    args, 0, stdout=_present_payload(args), stderr=""
                )
            raise subprocess.TimeoutExpired(args, 1)

        monkeypatch.setattr(subprocess, "run", fake_run)
        names = [f"branch-{index}" for index in range(51)]
        result = GitHubForge(timeout_seconds=1).branches_present(names)

        assert calls["n"] == 2
        assert all(result[name] is True for name in names[:50])
        assert result[names[50]] is None

    def test_bad_ref_invalid_json_and_errors_are_not_absence(self):
        payloads = [
            json.dumps(
                {
                    "data": {
                        "repository": {"b0": {"name": "other", "prefix": "refs/heads/"}}
                    }
                }
            ),
            "{",
            json.dumps(
                {
                    "errors": [{"message": "nope"}],
                    "data": {"repository": {"b0": None}},
                }
            ),
        ]

        def run(_args, input_text=None):
            return payloads.pop(0)

        forge = self._forge(run)
        assert forge.branches_present(["one"]) == {"one": None}
        assert forge.branches_present(["two"]) == {"two": None}
        assert forge.branches_present(["three"]) == {"three": None}

    def test_graphql_unavailable_falls_back_per_name(self):
        calls = {"graphql": 0}

        def run(args, input_text=None):
            calls["graphql"] += 1
            raise subprocess.CalledProcessError(
                1, args, stderr="HTTP 403 https://api.github.com/graphql"
            )

        forge = self._forge(run)

        def exists(name: str) -> bool:
            if name == "boom":
                raise subprocess.CalledProcessError(1, ["gh"], stderr="HTTP 500")
            return name != "absent"

        forge.branch_exists = exists
        names = [f"branch-{index}" for index in range(50)] + ["absent", "boom"]
        result = forge.branches_present(names)

        assert calls["graphql"] == 1
        assert result["absent"] is False
        assert result["boom"] is None
        assert result["branch-0"] is True

    def test_interrupt_propagates(self):
        from orchestune.infra.execution_deadline import ExecutionInterrupt

        def run(_args, input_text=None):
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            self._forge(run).branches_present(["present"])

        def interrupt(_args, input_text=None):
            raise ExecutionInterrupt

        with pytest.raises(ExecutionInterrupt):
            self._forge(interrupt).branches_present(["present"])


class TestGetAuthenticatedUserCache:
    """#2226: instance-lifetime memoization for get_authenticated_user()."""

    def test_caches_within_same_instance(self, forge: GitHubForge, gh_run):
        gh_run.stdout("alice\n")

        assert forge.get_authenticated_user() == "alice"
        assert forge.get_authenticated_user() == "alice"
        gh_run.assert_called_once()
        assert gh_run.call_args.args[0] == ["gh", "api", "user", "--jq", ".login"]

    def test_does_not_share_cache_across_instances(self, gh_run):
        gh_run.stdout("alice\n")
        first = GitHubForge()
        second = GitHubForge()

        assert first.get_authenticated_user() == "alice"
        assert second.get_authenticated_user() == "alice"
        assert gh_run.call_count == 2

    def test_does_not_cache_called_process_error(self, forge: GitHubForge, gh_run):
        gh_run.side_effect = [
            subprocess.CalledProcessError(1, ["gh"], stderr="HTTP 500"),
            subprocess.CompletedProcess(["gh"], 0, stdout="alice\n", stderr=""),
        ]

        with pytest.raises(subprocess.CalledProcessError):
            forge.get_authenticated_user()
        assert forge.get_authenticated_user() == "alice"
        assert gh_run.call_count == 2

    def test_does_not_cache_empty_login(self, forge: GitHubForge, gh_run):
        gh_run.side_effect = [
            subprocess.CompletedProcess(["gh"], 0, stdout="   \n", stderr=""),
            subprocess.CompletedProcess(["gh"], 0, stdout="alice\n", stderr=""),
        ]

        with pytest.raises(ValueError, match="empty authenticated user"):
            forge.get_authenticated_user()
        assert forge.get_authenticated_user() == "alice"
        assert gh_run.call_count == 2


class TestGetActorPermissionCache:
    """#2226: instance-lifetime memoization for get_actor_permission()."""

    def test_caches_per_username_within_instance(self, forge: GitHubForge, gh_run):
        gh_run.side_effect = [
            subprocess.CompletedProcess(
                ["gh"], 0, stdout='{"permission": "write"}', stderr=""
            ),
            subprocess.CompletedProcess(
                ["gh"], 0, stdout='{"permission": "read"}', stderr=""
            ),
        ]

        assert forge.get_actor_permission("alice") == "write"
        assert forge.get_actor_permission("alice") == "write"
        assert forge.get_actor_permission("bob") == "read"
        assert forge.get_actor_permission("bob") == "read"
        assert gh_run.call_count == 2

    def test_does_not_cache_called_process_error(self, forge: GitHubForge, gh_run):
        gh_run.side_effect = [
            subprocess.CalledProcessError(1, ["gh"], stderr="HTTP 500"),
            subprocess.CompletedProcess(
                ["gh"], 0, stdout='{"permission": "write"}', stderr=""
            ),
        ]

        assert forge.get_actor_permission("alice") == "none"
        assert forge.get_actor_permission("alice") == "write"
        assert gh_run.call_count == 2

    def test_empty_and_invalid_username_do_not_call_gh_or_cache(
        self, forge: GitHubForge, gh_run
    ):
        assert forge.get_actor_permission("") == "none"
        with pytest.raises(ValueError):
            forge.get_actor_permission("alice; rm -rf /")
        gh_run.assert_not_called()


class TestTempBranchesIncludeFilesFalse:
    """#2226: _list_remote_temp_refs passes include_files=False to list_open_prs."""

    def test_prune_calls_list_open_prs_with_include_files_false(
        self, fake_forge, monkeypatch
    ):
        from pathlib import Path

        from orchestune.models import PrRecord
        from orchestune.worktree_ops import temp_branches

        monkeypatch.setattr(
            temp_branches,
            "run_git",
            lambda *_args, **_kwargs: subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout="origin/integration/temp-parent-issue-1-open 100\n",
                stderr="",
            ),
        )
        fake_forge.list_open_prs.return_value = [
            PrRecord(
                number=1,
                head_ref="integration/temp-parent-issue-1-open",
                changed_files=(),
            )
        ]

        temp_branches.prune_stale_integration_temp_branches(
            Path("/repo"), forge=fake_forge, now=1_000, max_age_seconds=100
        )

        fake_forge.list_open_prs.assert_called_once_with(include_files=False)
