"""Integration tests for adopted-subtask provisioning flow and CLI (#2078)."""

from __future__ import annotations

from pathlib import Path

import pytest

import orchestune.provisioning.adoption_preview as adoption_preview_mod
import orchestune.provisioning.cli as cli_mod
from orchestune.dag.models import ISSUE_SOURCE_ADOPTED, ISSUE_SOURCE_DERIVED
from orchestune.dag.parsing import parse_decomposition_plan
from orchestune.issue_parsing import PARENT_MARKER, decomposition_plan_from_parent_body
from orchestune.labels import EPIC_LABEL, StatusLabel
from orchestune.models import IssueRecord
from orchestune.provisioning.adoption import (
    ADOPTED_SUBTASK_MARKER_PREFIX,
    extract_adopted_subtask_marker,
    is_already_adopted,
)
from orchestune.provisioning.adoption_preview import ADOPTION_PREVIEW_TOKEN_PREFIX
from orchestune.provisioning.flow import init_plan_from_issues, provision_issues
from orchestune.provisioning.plan_loading import load_plan
from tests.test_provisioning_support import _TEMPLATE, FakeForge


class _AdoptionFakeForge(FakeForge):
    """FakeForge extended with state/update_title tracking and pre-populated issues."""

    def __init__(self) -> None:
        super().__init__()
        self.issue_states: dict[int, str] = {}
        self.update_title_calls: list[tuple[int, str]] = []
        self.update_body_calls: list[tuple[int, str]] = []
        self.add_label_calls: list[tuple[int, str]] = []

    def seed_issue(
        self,
        number: int,
        *,
        title: str = "Existing issue",
        body: str = "Original body.",
        labels: tuple[str, ...] = (),
        state: str = "OPEN",
    ) -> None:
        self.issues[number] = {
            "title": title,
            "body": body,
            "labels": list(labels),
        }
        self.issue_states[number] = state
        if number >= self._next_number:
            self._next_number = number + 1

    def get_issue(self, issue_number: int | str) -> IssueRecord | None:
        record = super().get_issue(issue_number)
        if record is None:
            return None
        num = int(issue_number)
        return IssueRecord(
            number=record.number,
            title=record.title,
            body=record.body,
            labels=record.labels,
            created_at=record.created_at,
            state=self.issue_states.get(num, "OPEN"),
            parent=record.parent,
            blocked_by=tuple(self.blocked_by.get(num, ())),
        )

    def update_issue_title(self, issue_number: int | str, title: str) -> None:
        self.update_title_calls.append((int(issue_number), title))
        super().update_issue_title(issue_number, title)

    def update_issue_body(self, issue_number: int | str, body: str) -> None:
        self.update_body_calls.append((int(issue_number), body))
        super().update_issue_body(issue_number, body)

    def add_label(self, issue_number: int | str, label: str) -> None:
        num = int(issue_number)
        self.add_label_calls.append((num, str(label)))
        labels = self.issues[num]["labels"]
        if str(label) not in labels:
            labels.append(str(label))


def _write_template(tmp_path: Path) -> Path:
    tpl = tmp_path / "issue_template.md"
    tpl.write_text(_TEMPLATE, encoding="utf-8")
    return tpl


def _write_mixed_plan(
    tmp_path: Path,
    *,
    parent_number: int | None = None,
    parent_source: str | None = None,
    adopted_number: int = 10,
) -> Path:
    parent_num_yaml = "null" if parent_number is None else str(parent_number)
    parent_src_line = f"parent_issue_source: {parent_source}\n" if parent_source else ""
    content = (
        "---\n"
        'title: "Mixed Adoption EPIC"\n'
        f"parent_issue_number: {parent_num_yaml}\n"
        f"{parent_src_line}"
        "subtasks:\n"
        "  - id: adopt-existing\n"
        "    issue_source: adopted\n"
        f"    issue_number: {adopted_number}\n"
        '    description: "Adopt existing issue"\n'
        "    footprint:\n"
        "      - orchestune/alpha.py\n"
        "    symbols: []\n"
        "    depends_on: []\n"
        "    priority: high\n"
        "    risk: true\n"
        "  - id: derived-followup\n"
        "    issue_source: derived\n"
        '    description: "New derived task"\n'
        '    overview: "Follow up on adopted issue."\n'
        "    proposed_changes:\n"
        '      - "Add followup"\n'
        "    acceptance_criteria:\n"
        '      - "Works"\n'
        "    verification_plan:\n"
        '      - "pytest"\n'
        "    footprint:\n"
        "      - orchestune/beta.py\n"
        "    symbols: []\n"
        "    depends_on:\n"
        "      - adopt-existing\n"
        "    priority: medium\n"
        "    risk: false\n"
        "---\n\n"
        "# Decomposition Plan\n"
    )
    plan = tmp_path / "decomposition_plan.md"
    plan.write_text(content, encoding="utf-8")
    return plan


class TestInitPlanFromIssues:
    def test_generates_parseable_draft_with_zero_forge_writes(
        self, tmp_path: Path
    ) -> None:
        forge = _AdoptionFakeForge()
        forge.seed_issue(10, title="Fix parser bug", body="Bug details")
        forge.seed_issue(11, title="Add CLI flag", body="CLI details")
        plan_path = tmp_path / "draft_plan.md"

        written = init_plan_from_issues(forge, [10, 11], plan_path, parent_issue=500)

        assert written == plan_path
        assert plan_path.exists()
        assert forge.create_issue_calls == []
        assert forge.update_body_calls == []
        assert forge.update_title_calls == []
        assert forge.add_label_calls == []

        subtasks = parse_decomposition_plan(plan_path)
        assert [s.id for s in subtasks] == ["issue-10", "issue-11"]
        assert all(s.issue_source == ISSUE_SOURCE_ADOPTED for s in subtasks)
        loaded_subtasks, meta = load_plan(plan_path)
        assert [s.issue_number for s in loaded_subtasks] == [10, 11]
        assert meta.parent_issue_number == 500
        assert meta.parent_issue_source == "adopted"

    def test_generates_derived_parent_when_parent_omitted(self, tmp_path: Path) -> None:
        forge = _AdoptionFakeForge()
        forge.seed_issue(10, title="Fix parser bug")
        plan_path = tmp_path / "draft_plan.md"

        init_plan_from_issues(forge, [10], plan_path)

        _, meta = load_plan(plan_path)
        assert meta.parent_issue_number is None
        assert meta.parent_issue_source == "derived"

    def test_refuses_to_overwrite_existing_file(self, tmp_path: Path) -> None:
        forge = _AdoptionFakeForge()
        forge.seed_issue(10, title="Fix parser bug")
        plan_path = tmp_path / "existing.md"
        plan_path.write_text("do not overwrite", encoding="utf-8")

        with pytest.raises(FileExistsError):
            init_plan_from_issues(forge, [10], plan_path)

        assert plan_path.read_text(encoding="utf-8") == "do not overwrite"

    def test_rejects_closed_or_missing_issue(self, tmp_path: Path) -> None:
        forge = _AdoptionFakeForge()
        forge.seed_issue(10, title="Closed issue", state="CLOSED")
        plan_path = tmp_path / "draft.md"

        with pytest.raises(ValueError, match="OPEN"):
            init_plan_from_issues(forge, [10], plan_path)
        assert not plan_path.exists()

        with pytest.raises(ValueError, match="not found"):
            init_plan_from_issues(forge, [999], plan_path)
        assert not plan_path.exists()

    def test_cli_init_from_issues_rejects_incompatible_flags_and_bad_input(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        plan_path = tmp_path / "draft.md"

        with pytest.raises(SystemExit) as exc:
            cli_mod.main(
                ["--init-from-issues", "10,11", "--apply", "--plan", str(plan_path)]
            )
        assert exc.value.code == 2

        with pytest.raises(SystemExit) as exc2:
            cli_mod.main(
                [
                    "--init-from-issues",
                    "10,11",
                    "--restore-plan",
                    "500",
                    "--plan",
                    str(plan_path),
                ]
            )
        assert exc2.value.code == 2

        with pytest.raises(SystemExit) as exc3:
            cli_mod.main(["--init-from-issues", "10,abc", "--plan", str(plan_path)])
        assert exc3.value.code == 2
        assert "Error:" in capsys.readouterr().err

        forge = _AdoptionFakeForge()
        forge.seed_issue(10, title="Open issue")
        monkeypatch.setattr(cli_mod, "GitHubForge", lambda: forge)
        with pytest.raises(SystemExit) as exc4:
            cli_mod.main(["--init-from-issues", "10", "--plan", str(plan_path)])
        assert exc4.value.code == 0
        assert plan_path.exists()


class TestAdoptionPreviewAndApply:
    @pytest.fixture(autouse=True)
    def _no_remote_leases(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            adoption_preview_mod, "list_remote_leases", lambda *a, **kw: []
        )

    def test_preview_issues_token_with_zero_forge_writes(self, tmp_path: Path) -> None:
        tpl = _write_template(tmp_path)
        plan = _write_mixed_plan(tmp_path, adopted_number=10)
        forge = _AdoptionFakeForge()
        forge.seed_issue(10, title="Original Title", body="Existing details.")

        result = provision_issues(
            plan, forge=forge, apply=False, template_path=tpl, repo_root=tmp_path
        )

        assert result.applied is False
        assert result.adoption_preview is not None
        assert result.adoption_preview.ok is True
        assert result.adoption_preview.token is not None
        assert result.adoption_preview.token.startswith(ADOPTION_PREVIEW_TOKEN_PREFIX)
        assert forge.create_issue_calls == []
        assert forge.update_body_calls == []
        assert forge.update_title_calls == []
        assert forge.add_label_calls == []

    def test_apply_fails_closed_without_token_or_with_mismatch_or_blocker(
        self, tmp_path: Path
    ) -> None:
        tpl = _write_template(tmp_path)
        plan = _write_mixed_plan(tmp_path, adopted_number=10)
        forge = _AdoptionFakeForge()
        forge.seed_issue(10, title="Original Title", body="Existing details.")

        with pytest.raises(ValueError, match="confirm-preview"):
            provision_issues(
                plan, forge=forge, apply=True, template_path=tpl, repo_root=tmp_path
            )
        assert forge.create_issue_calls == []
        assert forge.update_body_calls == []

        with pytest.raises(ValueError, match="mismatch"):
            provision_issues(
                plan,
                forge=forge,
                apply=True,
                template_path=tpl,
                repo_root=tmp_path,
                confirm_preview="provision-adopt-preview-v1:sha256:wrong",
            )
        assert forge.create_issue_calls == []
        assert forge.update_body_calls == []

        forge.issue_states[10] = "CLOSED"
        with pytest.raises(ValueError, match="OPEN"):
            provision_issues(
                plan,
                forge=forge,
                apply=True,
                template_path=tpl,
                repo_root=tmp_path,
                confirm_preview="provision-adopt-preview-v1:sha256:wrong",
            )
        assert forge.create_issue_calls == []
        assert forge.update_body_calls == []

    def test_apply_mixed_plan_adopts_non_destructively_and_syncs_manifest(
        self, tmp_path: Path
    ) -> None:
        tpl = _write_template(tmp_path)
        forge = _AdoptionFakeForge()
        forge.seed_issue(
            500,
            title="[EPIC] Existing Parent",
            body=f"Parent overview\n\n{PARENT_MARKER}",
        )
        forge.seed_issue(
            10,
            title="Keep This Title Unchanged",
            body="Original issue description.\n\n- Detail A",
            labels=("bug", "area:cli"),
        )
        plan = _write_mixed_plan(
            tmp_path, parent_number=500, parent_source="adopted", adopted_number=10
        )

        preview_res = provision_issues(
            plan, forge=forge, apply=False, template_path=tpl, repo_root=tmp_path
        )
        assert preview_res.adoption_preview is not None
        token = preview_res.adoption_preview.token
        assert token is not None

        apply_res = provision_issues(
            plan,
            forge=forge,
            apply=True,
            template_path=tpl,
            repo_root=tmp_path,
            confirm_preview=token,
        )

        assert apply_res.applied is True
        assert apply_res.parent_issue_number == 500
        assert apply_res.created["adopt-existing"] == 10
        derived_num = apply_res.created["derived-followup"]
        assert apply_res.plan_synced is True

        # Adopted issue title and original body preserved
        assert forge.update_title_calls == []
        assert forge.issues[10]["title"] == "Keep This Title Unchanged"
        adopted_body = forge.issues[10]["body"]
        assert adopted_body.startswith("Original issue description.\n\n- Detail A")
        assert "## Footprint" in adopted_body
        assert ADOPTED_SUBTASK_MARKER_PREFIX in adopted_body
        marker = extract_adopted_subtask_marker(adopted_body)
        assert marker is not None
        assert marker.subtask_id == "adopt-existing"
        assert marker.parent_issue_number == 500

        # Existing labels preserved and required labels added
        assert set(forge.issues[10]["labels"]) == {
            "bug",
            "area:cli",
            StatusLabel.QUEUED,
            "priority:high",
            "risk:flagged",
        }

        # Relationships linked
        assert set(forge.sub_issues[500]) == {10, derived_num}
        assert forge.blocked_by[derived_num] == [10]

        # Parent manifest preserves issue_source: adopted
        parent_manifest = decomposition_plan_from_parent_body(forge.issues[500]["body"])
        assert parent_manifest is not None
        by_id = {entry["id"]: entry for entry in parent_manifest["subtasks"]}
        assert by_id["adopt-existing"]["issue_source"] == "adopted"
        assert by_id["adopt-existing"]["issue_number"] == 10
        assert by_id["derived-followup"].get("issue_source") in (None, "derived")

    def test_idempotent_resume_does_not_reappend_adopted_body(
        self, tmp_path: Path
    ) -> None:
        tpl = _write_template(tmp_path)
        forge = _AdoptionFakeForge()
        forge.seed_issue(
            500,
            title="[EPIC] Existing Parent",
            body=f"Parent overview\n\n{PARENT_MARKER}",
        )
        forge.seed_issue(10, title="Keep Title", body="Original body.")
        plan = _write_mixed_plan(
            tmp_path, parent_number=500, parent_source="adopted", adopted_number=10
        )

        p1 = provision_issues(
            plan, forge=forge, apply=False, template_path=tpl, repo_root=tmp_path
        )
        assert p1.adoption_preview and p1.adoption_preview.token
        provision_issues(
            plan,
            forge=forge,
            apply=True,
            template_path=tpl,
            repo_root=tmp_path,
            confirm_preview=p1.adoption_preview.token,
        )
        body_after_first = forge.issues[10]["body"]
        body_updates_after_first = len(forge.update_body_calls)

        # Second preview + apply (e.g., resume) should mark already_adopted and not re-append
        p2 = provision_issues(
            plan, forge=forge, apply=False, template_path=tpl, repo_root=tmp_path
        )
        assert p2.adoption_preview is not None
        assert p2.adoption_preview.ok is True
        assert p2.adoption_preview.targets[0].already_adopted is True
        assert p2.adoption_preview.token is not None

        res2 = provision_issues(
            plan,
            forge=forge,
            apply=True,
            template_path=tpl,
            repo_root=tmp_path,
            confirm_preview=p2.adoption_preview.token,
        )
        assert res2.reused["adopt-existing"] == 10
        assert forge.issues[10]["body"] == body_after_first
        # Child body was not updated again (only parent body sync)
        child_updates = [
            n for n, _ in forge.update_body_calls[body_updates_after_first:] if n == 10
        ]
        assert child_updates == []

    def test_cli_preview_prints_token_or_exits_nonzero_on_problems(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        tpl = _write_template(tmp_path)
        plan = _write_mixed_plan(tmp_path, adopted_number=10)
        forge = _AdoptionFakeForge()
        forge.seed_issue(10, title="Open Issue", body="Body.")
        monkeypatch.setattr(cli_mod, "GitHubForge", lambda: forge)

        with pytest.raises(SystemExit) as exc:
            cli_mod.main(["--plan", str(plan), "--template", str(tpl)])
        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert "Confirm token:" in out
        assert ADOPTION_PREVIEW_TOKEN_PREFIX in out
        assert "would adopt" in out

        # Blocking problem -> exits 1 and omits token
        forge.issue_states[10] = "CLOSED"
        with pytest.raises(SystemExit) as exc_bad:
            cli_mod.main(["--plan", str(plan), "--template", str(tpl)])
        assert exc_bad.value.code == 1
        out_bad = capsys.readouterr().out
        assert "Confirm token:" not in out_bad
        assert "Blocking problems:" in out_bad

    def test_derived_only_plan_remains_offline_and_tokenless(
        self, tmp_path: Path
    ) -> None:
        tpl = _write_template(tmp_path)
        plan = tmp_path / "derived.md"
        plan.write_text(
            "---\n"
            'title: "Derived Only"\n'
            "parent_issue_number: null\n"
            "subtasks:\n"
            "  - id: only-derived\n"
            '    description: "Task"\n'
            '    overview: "Overview"\n'
            '    proposed_changes: ["Change"]\n'
            '    acceptance_criteria: ["Done"]\n'
            '    verification_plan: ["Test"]\n'
            "    footprint: [orchestune/x.py]\n"
            "    symbols: []\n"
            "    depends_on: []\n"
            "    priority: medium\n"
            "    risk: false\n"
            "---\n\n# Plan\n",
            encoding="utf-8",
        )

        preview = provision_issues(
            plan, forge=None, apply=False, template_path=tpl, repo_root=tmp_path
        )
        assert preview.applied is False
        assert preview.adoption_preview is None
        assert len(preview.previews) == 1

        forge = _AdoptionFakeForge()
        applied = provision_issues(
            plan, forge=forge, apply=True, template_path=tpl, repo_root=tmp_path
        )
        assert applied.applied is True
        assert applied.created["only-derived"] == 101
        assert all(s.issue_source == ISSUE_SOURCE_DERIVED for s in load_plan(plan)[0])

    def test_rejects_conflicting_lifecycle_label_before_mutating_issue(
        self, tmp_path: Path
    ) -> None:
        tpl = _write_template(tmp_path)
        forge = _AdoptionFakeForge()
        forge.seed_issue(
            500,
            title="[EPIC] Existing Parent",
            body=f"Parent overview\n\n{PARENT_MARKER}",
            labels=(EPIC_LABEL,),
        )
        forge.seed_issue(
            10,
            title="Already blocked",
            body="Original body.",
            labels=(StatusLabel.BLOCKED,),
        )
        plan = _write_mixed_plan(
            tmp_path, parent_number=500, parent_source="adopted", adopted_number=10
        )
        preview = provision_issues(
            plan, forge=forge, apply=False, template_path=tpl, repo_root=tmp_path
        )
        assert preview.adoption_preview and preview.adoption_preview.token

        with pytest.raises(ValueError, match="conflicting lifecycle label"):
            provision_issues(
                plan,
                forge=forge,
                apply=True,
                template_path=tpl,
                repo_root=tmp_path,
                confirm_preview=preview.adoption_preview.token,
            )

        assert forge.update_body_calls == []
        assert forge.add_label_calls == []
        assert forge.issues[10]["labels"] == [StatusLabel.BLOCKED]

    def test_derived_parent_title_change_invalidates_confirm_token(
        self, tmp_path: Path
    ) -> None:
        tpl = _write_template(tmp_path)
        forge = _AdoptionFakeForge()
        forge.seed_issue(10, title="Open issue", body="Body.")
        plan = _write_mixed_plan(tmp_path, adopted_number=10)

        preview = provision_issues(
            plan, forge=forge, apply=False, template_path=tpl, repo_root=tmp_path
        )
        assert preview.adoption_preview and preview.adoption_preview.token
        token = preview.adoption_preview.token

        plan.write_text(
            plan.read_text(encoding="utf-8").replace(
                'title: "Mixed Adoption EPIC"', 'title: "Changed EPIC Title"'
            ),
            encoding="utf-8",
        )

        with pytest.raises(ValueError, match="mismatch"):
            provision_issues(
                plan,
                forge=forge,
                apply=True,
                template_path=tpl,
                repo_root=tmp_path,
                confirm_preview=token,
            )
        assert forge.create_issue_calls == []
        assert forge.update_body_calls == []


class TestStandaloneFootprintInitAndFlow:
    @pytest.fixture(autouse=True)
    def _no_remote_leases(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            adoption_preview_mod, "list_remote_leases", lambda *a, **kw: []
        )

    def test_init_plan_from_issues_imports_standalone_footprint_and_fallbacks(
        self, tmp_path: Path
    ) -> None:
        forge = _AdoptionFakeForge()
        forge.seed_issue(
            10,
            title="Core module",
            body=(
                "Overview\n\n## Footprint\n```yaml\n"
                "subtask_id: core-mod\n"
                "footprint:\n  - orchestune/core.py\n"
                "symbols:\n  - build_core\n"
                "depends_on:\n  - '#9999'\n  - external-task\n"
                "shared_contract: orchestune/contracts.py\n"
                "writes_shared_contract: true\n"
                "execution_profile: fast-code\n"
                "```\n"
            ),
        )
        forge.seed_issue(
            11,
            title="Dependent module",
            body=(
                "Overview\n\n## Footprint\n```yaml\n"
                "subtask_id: dep-mod\n"
                "footprint: [orchestune/dep.py]\n"
                "symbols: [run_dep]\n"
                "depends_on: ['#10', 'core-mod', '#8888']\n"
                "```\n"
            ),
        )
        forge.seed_issue(
            12,
            title="Duplicate ID A",
            body="## Footprint\n```yaml\nsubtask_id: dup\nfootprint: [a.py]\n```",
        )
        forge.seed_issue(
            13,
            title="Duplicate ID B",
            body="## Footprint\n```yaml\nsubtask_id: dup\nfootprint: [b.py]\n```",
        )
        forge.seed_issue(
            14,
            title="Broken YAML",
            body="## Footprint\n```yaml\nfootprint: [broken\n```",
        )
        plan_path = tmp_path / "imported_plan.md"

        init_plan_from_issues(forge, [10, 11, 12, 13, 14], plan_path, parent_issue=500)

        subtasks = parse_decomposition_plan(plan_path)
        by_num = {s.issue_number: s for s in subtasks}
        assert by_num[10].id == "core-mod"
        assert by_num[10].footprint == ("orchestune/core.py",)
        assert by_num[10].symbols == ("build_core",)
        assert by_num[10].depends_on == ()
        assert by_num[10].shared_contract == "orchestune/contracts.py"
        assert by_num[10].writes_shared_contract is True
        assert by_num[10].execution_profile == "fast-code"

        assert by_num[11].id == "dep-mod"
        assert by_num[11].footprint == ("orchestune/dep.py",)
        assert by_num[11].symbols == ("run_dep",)
        assert by_num[11].depends_on == ("core-mod",)

        # Duplicate subtask_id falls back to issue-<N> while preserving footprint
        assert by_num[12].id == "issue-12"
        assert by_num[12].footprint == ("a.py",)
        assert by_num[13].id == "issue-13"
        assert by_num[13].footprint == ("b.py",)

        # Malformed YAML falls back to issue-<N> with empty arrays
        assert by_num[14].id == "issue-14"
        assert by_num[14].footprint == ()
        assert by_num[14].symbols == ()
        assert by_num[14].depends_on == ()

    def test_preview_apply_and_idempotent_rerun_with_standalone_footprint(
        self, tmp_path: Path
    ) -> None:
        tpl = _write_template(tmp_path)
        forge = _AdoptionFakeForge()
        forge.seed_issue(
            500,
            title="[EPIC] Standalone Adoption",
            body=f"Parent overview\n\n{PARENT_MARKER}",
        )
        forge.seed_issue(
            10,
            title="Standalone task",
            body=(
                "## Overview\n"
                "Original prose.\n\n"
                "## Footprint\n"
                "```yaml\n"
                "subtask_id: standalone-alpha\n"
                "footprint:\n"
                "  - orchestune/alpha.py\n"
                "symbols:\n"
                "  - alpha_fn\n"
                "depends_on: []\n"
                "```\n\n"
                "## Notes\n"
                "Trailing notes preserved.\n"
            ),
        )
        plan_path = tmp_path / "standalone_plan.md"
        init_plan_from_issues(forge, [10], plan_path, parent_issue=500)

        p1 = provision_issues(
            plan_path, forge=forge, apply=False, template_path=tpl, repo_root=tmp_path
        )
        assert p1.adoption_preview is not None
        assert p1.adoption_preview.ok is True
        assert p1.adoption_preview.token is not None

        res1 = provision_issues(
            plan_path,
            forge=forge,
            apply=True,
            template_path=tpl,
            repo_root=tmp_path,
            confirm_preview=p1.adoption_preview.token,
        )
        assert res1.applied is True
        assert res1.created["standalone-alpha"] == 10

        body_after_first = forge.issues[10]["body"]
        assert body_after_first.count("## Footprint") == 1
        assert "## Overview\nOriginal prose." in body_after_first
        assert "## Notes\nTrailing notes preserved." in body_after_first
        loaded_subtasks, _ = load_plan(plan_path)
        assert is_already_adopted(body_after_first, loaded_subtasks[0], 500) is True

        updates_after_first = len(forge.update_body_calls)
        p2 = provision_issues(
            plan_path, forge=forge, apply=False, template_path=tpl, repo_root=tmp_path
        )
        assert p2.adoption_preview is not None
        assert p2.adoption_preview.ok is True
        assert p2.adoption_preview.targets[0].already_adopted is True
        assert p2.adoption_preview.token is not None

        res2 = provision_issues(
            plan_path,
            forge=forge,
            apply=True,
            template_path=tpl,
            repo_root=tmp_path,
            confirm_preview=p2.adoption_preview.token,
        )
        assert res2.reused["standalone-alpha"] == 10
        assert forge.issues[10]["body"] == body_after_first
        child_updates = [
            n for n, _ in forge.update_body_calls[updates_after_first:] if n == 10
        ]
        assert child_updates == []

    def test_init_plan_from_issues_resolves_cascading_fallback_id_collisions(
        self, tmp_path: Path
    ) -> None:
        forge = _AdoptionFakeForge()
        forge.seed_issue(10, title="No footprint", body="Plain issue")
        forge.seed_issue(
            11,
            title="Collides with #10 fallback",
            body=(
                "## Footprint (ディスパッチャー読み取り用)\n"
                "<!-- template comment -->\n\n"
                "```yaml\n"
                "subtask_id: issue-10\n"
                "footprint: [orchestune/b.py]\n"
                "```\n"
            ),
        )
        forge.seed_issue(
            12,
            title="Collides with #11 cascading fallback",
            body=(
                "## Footprint\n```yaml\n"
                "subtask_id: issue-11\n"
                "footprint: [orchestune/c.py]\n"
                "```\n"
            ),
        )
        plan_path = tmp_path / "cascading_plan.md"

        init_plan_from_issues(forge, [10, 11, 12], plan_path, parent_issue=500)

        subtasks = parse_decomposition_plan(plan_path)
        assert [s.id for s in subtasks] == ["issue-10", "issue-11", "issue-12"]
        assert subtasks[1].footprint == ("orchestune/b.py",)
        assert subtasks[2].footprint == ("orchestune/c.py",)

    def test_init_plan_from_issues_does_not_redirect_ambiguous_renamed_depends_on(
        self, tmp_path: Path
    ) -> None:
        forge = _AdoptionFakeForge()
        forge.seed_issue(
            10,
            title="Declares colliding id issue-11",
            body="## Footprint\n```yaml\nsubtask_id: issue-11\nfootprint: [a.py]\n```",
        )
        forge.seed_issue(11, title="No footprint", body="Plain issue")
        forge.seed_issue(
            12,
            title="Depends on ambiguous issue-11 and explicit #10",
            body=(
                "## Footprint\n```yaml\n"
                "subtask_id: consumer\n"
                "footprint: [c.py]\n"
                "depends_on: ['issue-11']\n"
                "```"
            ),
        )
        plan_path = tmp_path / "ambiguous_dep_plan.md"

        init_plan_from_issues(forge, [10, 11, 12], plan_path, parent_issue=500)

        subtasks = parse_decomposition_plan(plan_path)
        by_num = {s.issue_number: s for s in subtasks}
        assert by_num[10].id == "issue-10"
        assert by_num[11].id == "issue-11"
        assert by_num[12].id == "consumer"
        # Must NOT silently redirect 'issue-11' to #11 when #10 originally declared it
        assert by_num[12].depends_on == ()
