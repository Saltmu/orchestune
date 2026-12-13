"""Unit tests for scripts/select_impacted_tests.py."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

import scripts.select_impacted_tests as select_impacted_tests_mod
from scripts.select_impacted_tests import (
    SelectionResult,
    _normalize_rel_path,
    collect_changed_files,
    compute_changed_files_digest,
    main,
    select_impacted_tests,
)


def _write_py(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _make_sample_repo(root: Path) -> None:
    _write_py(root / "orchestune" / "__init__.py", "")
    _write_py(root / "orchestune" / "mod_a.py", "def fn_a() -> int:\n    return 1\n")
    _write_py(
        root / "orchestune" / "mod_b.py",
        "from orchestune.mod_a import fn_a\n\ndef fn_b() -> int:\n    return fn_a() + 1\n",
    )
    _write_py(root / "orchestune" / "mod_c.py", "def fn_c() -> int:\n    return 3\n")
    _write_py(
        root / "tests" / "test_a.py",
        "from orchestune.mod_a import fn_a\n\ndef test_a() -> None:\n    assert fn_a() == 1\n",
    )
    _write_py(
        root / "tests" / "test_b.py",
        "from orchestune.mod_b import fn_b\n\ndef test_b() -> None:\n    assert fn_b() == 2\n",
    )
    _write_py(
        root / "tests" / "test_c.py",
        "from orchestune.mod_c import fn_c\n\ndef test_c() -> None:\n    assert fn_c() == 3\n",
    )


def _stub_changed_files(
    monkeypatch: pytest.MonkeyPatch,
    files: tuple[str, ...],
    error: str | None = None,
) -> None:
    def _fake_collect(
        worktree_root: Path, base_sha: str
    ) -> tuple[tuple[str, ...], str | None]:
        return files, error

    monkeypatch.setattr(
        select_impacted_tests_mod,
        "collect_changed_files",
        _fake_collect,
    )


def test_impacted_tests_include_direct_and_one_hop_reverse_deps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_sample_repo(tmp_path)
    _stub_changed_files(monkeypatch, ("orchestune/mod_a.py",))

    result = select_impacted_tests(tmp_path, "HEAD")

    assert isinstance(result, SelectionResult)
    assert result.fallback_to_full is False
    assert result.quint_required is False
    assert result.selected_tests == ("tests/test_a.py", "tests/test_b.py")
    assert "tests/test_c.py" not in result.selected_tests


def test_docs_only_change_runs_only_contract_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_sample_repo(tmp_path)
    _write_py(
        tmp_path / "tests" / "test_ci_workflow.py",
        "def test_ci() -> None:\n    pass\n",
    )
    _stub_changed_files(monkeypatch, ("docs/ja/usage.md",))

    result = select_impacted_tests(tmp_path, "HEAD")

    assert result.selected_tests == ()
    assert result.fallback_to_full is False
    assert result.quint_required is False
    assert result.contract_tests == ("tests/test_ci_workflow.py",)
    assert result.all_tests == result.contract_tests


@pytest.mark.parametrize(
    "fallback_file",
    [
        "pyproject.toml",
        "tests/conftest.py",
        "scripts/local-ci.sh",
        ".github/workflows/ci.yml",
    ],
)
def test_fallback_files_trigger_full_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fallback_file: str
) -> None:
    _make_sample_repo(tmp_path)
    _stub_changed_files(monkeypatch, (fallback_file,))

    result = select_impacted_tests(tmp_path, "HEAD")

    assert result.fallback_to_full is True
    assert len(result.fallback_reasons) >= 1
    assert any(fallback_file in reason for reason in result.fallback_reasons)


def test_normalize_rel_path_preserves_leading_dot() -> None:
    assert (
        _normalize_rel_path("./.github/workflows/ci.yml") == ".github/workflows/ci.yml"
    )
    assert _normalize_rel_path("orchestune\\mod_a.py") == "orchestune/mod_a.py"


def test_changed_test_support_module_selects_importing_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_sample_repo(tmp_path)
    _write_py(tmp_path / "tests" / "helper_support.py", "VALUE = 42\n")
    _write_py(
        tmp_path / "tests" / "test_helper_consumer.py",
        "from helper_support import VALUE\n\ndef test_val() -> None:\n    assert VALUE == 42\n",
    )
    _stub_changed_files(monkeypatch, ("tests/helper_support.py",))

    result = select_impacted_tests(tmp_path, "HEAD")

    assert result.selected_tests == ("tests/test_helper_consumer.py",)


def test_changed_test_prefixed_helper_selects_importing_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_sample_repo(tmp_path)
    _write_py(tmp_path / "tests" / "test_shared_helper.py", "SHARED = 99\n")
    _write_py(
        tmp_path / "tests" / "test_shared_consumer.py",
        "from test_shared_helper import SHARED\n\ndef test_shared() -> None:\n    assert SHARED == 99\n",
    )
    _stub_changed_files(monkeypatch, ("tests/test_shared_helper.py",))

    result = select_impacted_tests(tmp_path, "HEAD")

    assert result.selected_tests == (
        "tests/test_shared_consumer.py",
        "tests/test_shared_helper.py",
    )


def test_stages_toml_change_selects_workflow_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_sample_repo(tmp_path)
    _write_py(
        tmp_path / "tests" / "test_workflow_stages.py",
        "def test_stages() -> None:\n    pass\n",
    )
    _stub_changed_files(monkeypatch, ("orchestune/workflow/stages.toml",))

    result = select_impacted_tests(tmp_path, "HEAD")

    assert result.selected_tests == ("tests/test_workflow_stages.py",)


def test_script_stem_mapping_selects_matching_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_sample_repo(tmp_path)
    _write_py(
        tmp_path / "tests" / "test_muse_bridge.py",
        "def test_muse() -> None:\n    pass\n",
    )
    _stub_changed_files(monkeypatch, ("scripts/muse_bridge.py",))

    result = select_impacted_tests(tmp_path, "HEAD")

    assert result.selected_tests == ("tests/test_muse_bridge.py",)


def test_cli_path_only_outputs_full_suite_on_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _make_sample_repo(tmp_path)
    _stub_changed_files(monkeypatch, ("pyproject.toml",))

    exit_code = main(["--base-sha", "HEAD", "--worktree", str(tmp_path)])
    assert exit_code == 0

    lines = capsys.readouterr().out.strip().splitlines()
    assert lines == ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"]


def test_git_failure_fails_closed_to_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_sample_repo(tmp_path)

    def _failing_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=args[0], returncode=128, stdout="", stderr="fatal: bad revision"
        )

    monkeypatch.setattr(subprocess, "run", _failing_run)
    files, err = collect_changed_files(tmp_path, "bad-sha")
    assert files == ()
    assert err is not None

    result = select_impacted_tests(tmp_path, "bad-sha")
    assert result.fallback_to_full is True
    assert result.fallback_reasons


@pytest.mark.parametrize(
    ("changed_path", "expected"),
    [
        ("specs/x.qnt", True),
        ("orchestune/dag/foo.py", True),
        ("tests/test_status_machine_stateful.py", True),
        ("orchestune/mod_c.py", False),
    ],
)
def test_quint_trigger_detection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changed_path: str,
    expected: bool,
) -> None:
    _make_sample_repo(tmp_path)
    _stub_changed_files(monkeypatch, (changed_path,))

    result = select_impacted_tests(tmp_path, "HEAD")

    assert result.quint_required is expected


def test_changed_files_digest_is_deterministic_and_sensitive() -> None:
    d1 = compute_changed_files_digest(["b.py", "a.py", "a.py"])
    d2 = compute_changed_files_digest(["a.py", "b.py"])
    d3 = compute_changed_files_digest(["a.py", "b.py", "c.py"])

    assert d1 == d2
    assert len(d1) == 64
    assert d1 != d3


def test_cli_json_output_contains_all_expected_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _make_sample_repo(tmp_path)
    _stub_changed_files(monkeypatch, ("orchestune/mod_a.py",))

    exit_code = main(["--base-sha", "HEAD", "--worktree", str(tmp_path), "--json"])
    assert exit_code == 0

    payload = json.loads(capsys.readouterr().out)
    expected_keys = {
        "base_sha",
        "changed_files",
        "changed_files_digest",
        "fallback_to_full",
        "fallback_reasons",
        "quint_required",
        "contract_tests",
        "selected_tests",
        "all_tests",
    }
    assert set(payload.keys()) == expected_keys
    assert payload["base_sha"] == "HEAD"
    assert payload["selected_tests"] == ["tests/test_a.py", "tests/test_b.py"]


def test_orchestune_change_selects_consumers_importing_test_support_without_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_sample_repo(tmp_path)
    _write_py(
        tmp_path / "tests" / "helper_without_prefix.py",
        "from orchestune.mod_c import val\nHELPER = val\n",
    )
    _write_py(
        tmp_path / "tests" / "test_uses_helper.py",
        "from helper_without_prefix import HELPER\n\ndef test_helper() -> None:\n    assert HELPER\n",
    )
    _stub_changed_files(monkeypatch, ("orchestune/mod_c.py",))

    result = select_impacted_tests(tmp_path, "HEAD")

    assert "tests/test_uses_helper.py" in result.selected_tests
    assert "tests/test_c.py" in result.selected_tests


def test_conftest_pytest_plugin_change_triggers_full_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_sample_repo(tmp_path)
    _write_py(
        tmp_path / "tests" / "conftest.py",
        'pytest_plugins = ["tests.global_plugin_support"]\n',
    )
    _write_py(
        tmp_path / "tests" / "global_plugin_support.py",
        "VALUE = 1\n",
    )
    _stub_changed_files(monkeypatch, ("tests/global_plugin_support.py",))

    result = select_impacted_tests(tmp_path, "HEAD")

    assert result.fallback_to_full is True
    assert result.fallback_reasons == (
        "fallback file modified: tests/global_plugin_support.py",
    )


def test_literal_dynamic_import_selects_consuming_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_sample_repo(tmp_path)
    _write_py(
        tmp_path / "tests" / "test_dynamic.py",
        'from importlib import import_module\n\ndef test_dyn() -> None:\n    import_module("orchestune.mod_c")\n',
    )
    _stub_changed_files(monkeypatch, ("orchestune/mod_c.py",))

    result = select_impacted_tests(tmp_path, "HEAD")

    assert "tests/test_dynamic.py" in result.selected_tests


def test_fixture_change_selects_mapped_test_or_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_sample_repo(tmp_path)
    _write_py(
        tmp_path / "tests" / "test_ledger_state_compatibility.py",
        "def test_compat() -> None:\n    pass\n",
    )
    fixture = tmp_path / "tests" / "fixtures" / "ledger_state" / "minimal.json"
    fixture.parent.mkdir(parents=True, exist_ok=True)
    fixture.write_text("{}\n", encoding="utf-8")
    _stub_changed_files(monkeypatch, ("tests/fixtures/ledger_state/minimal.json",))

    mapped = select_impacted_tests(tmp_path, "HEAD")
    assert mapped.fallback_to_full is False
    assert mapped.selected_tests == ("tests/test_ledger_state_compatibility.py",)

    unmapped_fixture = tmp_path / "tests" / "fixtures" / "other.json"
    unmapped_fixture.write_text("{}\n", encoding="utf-8")
    _stub_changed_files(monkeypatch, ("tests/fixtures/other.json",))

    unmapped = select_impacted_tests(tmp_path, "HEAD")
    assert unmapped.fallback_to_full is True
    assert unmapped.fallback_reasons == (
        "unmapped test fixture modified: tests/fixtures/other.json",
    )


def test_select_impacted_tests_maps_ci_and_shard_scripts_for_pre_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CI/workflow/shard fallback files still select their contract tests for pre-push."""
    for rel in (
        "tests/test_ci_workflow.py",
        "tests/test_select_test_shard.py",
        "tests/test_select_impacted_tests.py",
        "tests/test_local_ci_env_isolation.py",
        "tests/test_suite_markers.py",
    ):
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")

    monkeypatch.setattr(
        select_impacted_tests_mod,
        "collect_changed_files",
        lambda _root, _base: (
            (
                ".github/workflows/ci.yml",
                "scripts/local-ci.sh",
                "scripts/select_test_shard.py",
                "tests/suite_collection_support.py",
            ),
            None,
        ),
    )
    result = select_impacted_tests(tmp_path, "deadbeef")
    assert result.fallback_to_full is True
    for expected in (
        "tests/test_ci_workflow.py",
        "tests/test_select_test_shard.py",
        "tests/test_local_ci_env_isolation.py",
        "tests/test_suite_markers.py",
    ):
        assert expected in result.selected_tests


def _seed_quint_tests(root: Path) -> None:
    for rel in select_impacted_tests_mod.QUINT_REQUIRED_TESTS:
        _write_py(root / rel, "def test_placeholder() -> None:\n    pass\n")


def test_quint_domain_mapping_isolates_dependency_domain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_sample_repo(tmp_path)
    _seed_quint_tests(tmp_path)
    _stub_changed_files(monkeypatch, ("orchestune/dag/graph.py",))

    result = select_impacted_tests(tmp_path, "HEAD")

    assert result.quint_required is True
    assert "tests/test_quint_dependency_replay.py" in result.selected_tests
    assert "tests/test_dependency_liveness_stateful.py" in result.selected_tests
    assert "tests/test_quint_dispatch_loop_replay.py" not in result.selected_tests


@pytest.mark.parametrize(
    "changed_path",
    [
        "orchestune/dispatch/loop.py",
        "specs/quint/dispatch_loop.qnt",
        "tests/test_quint_dispatch_loop_replay.py",
    ],
)
def test_quint_domain_mapping_isolates_dispatch_loop_domain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed_path: str
) -> None:
    _make_sample_repo(tmp_path)
    _seed_quint_tests(tmp_path)
    _stub_changed_files(monkeypatch, (changed_path,))

    result = select_impacted_tests(tmp_path, "HEAD")

    assert result.quint_required is True
    assert "tests/test_quint_dispatch_loop_replay.py" in result.selected_tests
    assert "tests/test_quint_dependency_replay.py" not in result.selected_tests
    assert "tests/test_dependency_liveness_stateful.py" not in result.selected_tests


@pytest.mark.parametrize(
    "toolchain_file",
    [
        "scripts/quint-check.sh",
        "scripts/quint-check.ps1",
        "package.json",
        "package-lock.json",
    ],
)
def test_quint_toolchain_files_select_all_registered_quint_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, toolchain_file: str
) -> None:
    _make_sample_repo(tmp_path)
    _seed_quint_tests(tmp_path)
    _stub_changed_files(monkeypatch, (toolchain_file,))

    result = select_impacted_tests(tmp_path, "HEAD")

    assert result.quint_required is True
    for expected in select_impacted_tests_mod.QUINT_REQUIRED_TESTS:
        assert expected in result.selected_tests


def test_non_quint_change_selects_no_quint_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_sample_repo(tmp_path)
    _seed_quint_tests(tmp_path)
    _stub_changed_files(monkeypatch, ("orchestune/mod_c.py",))

    result = select_impacted_tests(tmp_path, "HEAD")

    assert result.quint_required is False
    for q_test in select_impacted_tests_mod.QUINT_REQUIRED_TESTS:
        assert q_test not in result.selected_tests


def test_quint_domain_mapping_combines_multiple_changed_domains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_sample_repo(tmp_path)
    _seed_quint_tests(tmp_path)
    _stub_changed_files(
        monkeypatch, ("orchestune/dag/graph.py", "orchestune/dispatch/loop.py")
    )

    result = select_impacted_tests(tmp_path, "HEAD")

    assert result.quint_required is True
    assert "tests/test_quint_dependency_replay.py" in result.selected_tests
    assert "tests/test_quint_dispatch_loop_replay.py" in result.selected_tests


def test_quint_domain_mapping_distinguishes_spec_file_and_broad_dispatch_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_sample_repo(tmp_path)
    _seed_quint_tests(tmp_path)

    _stub_changed_files(monkeypatch, ("specs/quint/dependency_liveness.qnt",))
    dep_spec = select_impacted_tests(tmp_path, "HEAD")
    assert dep_spec.quint_required is True
    assert "tests/test_quint_dependency_replay.py" in dep_spec.selected_tests
    assert "tests/test_quint_dispatch_loop_replay.py" not in dep_spec.selected_tests

    _stub_changed_files(monkeypatch, ("orchestune/dispatch/other.py",))
    broad_dispatch = select_impacted_tests(tmp_path, "HEAD")
    assert broad_dispatch.quint_required is True
    for expected in select_impacted_tests_mod.QUINT_REQUIRED_TESTS:
        assert expected in broad_dispatch.selected_tests


@pytest.mark.parametrize(
    "path",
    [
        "orchestune/claim/service.py",
        "orchestune/complete/service.py",
        "orchestune/integrator/review_gate.py",
        "specs/quint/workflow_liveness.qnt",
    ],
)
def test_workflow_replay_selected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    _make_sample_repo(tmp_path)
    _seed_quint_tests(tmp_path)
    _stub_changed_files(monkeypatch, (path,))
    result = select_impacted_tests(tmp_path, "HEAD")
    assert result.quint_required
    assert "tests/test_quint_workflow_liveness_replay.py" in result.selected_tests
