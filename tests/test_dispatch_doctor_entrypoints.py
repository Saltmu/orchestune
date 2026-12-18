from __future__ import annotations

import builtins
import subprocess

import pytest

from orchestune.dispatch.doctor.entrypoints import scan_workflow


def _scan(run: str):
    doc = {"jobs": {"j": {"steps": [{"run": run}]}}}
    return scan_workflow("wf.yml", doc)


@pytest.mark.parametrize(
    "run",
    [
        "orchestune dispatch --apply -p 1",
        "uv run orchestune dispatch --apply -p 1",
        "uvx orchestune dispatch --apply",
        "poetry run orchestune dispatch --apply",
        "pipx run orchestune dispatch --apply",
        "cd repo && orchestune dispatch --apply -p 1",
        "FOO=1 orchestune dispatch --apply",
    ],
)
def test_detects_orchestune_dispatch(run):
    scan = _scan(run)
    assert len(scan.dispatch) == 1
    entry = scan.dispatch[0]
    assert entry.via == "orchestune"
    assert entry.apply is True
    assert entry.dispatch_target is None
    assert entry.args_error is None


def test_orchestune_dispatch_binary_and_no_apply():
    entry = _scan("orchestune-dispatch").dispatch[0]
    assert entry.via == "orchestune-dispatch"
    assert entry.apply is False


@pytest.mark.parametrize(
    "run",
    [
        "python -m orchestune.dispatch.dispatcher",
        "python3 -m orchestune.dispatch.dispatcher",
        "uv run python -morchestune.dispatch.dispatcher",
    ],
)
def test_detects_python_module(run):
    assert [e.via for e in _scan(run).dispatch] == ["python-m"]


def test_line_continuation_is_joined():
    scan = _scan("echo hi\norchestune dispatch \\\n  --dispatch-target=local")
    (entry,) = scan.dispatch
    assert entry.dispatch_target == "local"
    assert entry.location.line_no == 2
    assert entry.location.step_index == 0


def test_dispatch_apply_abbreviation_and_legacy_flag():
    assert _scan("orchestune dispatch --ap").dispatch[0].apply is True
    legacy = _scan("orchestune dispatch --no-apply").dispatch[0]
    assert legacy.apply is True
    assert legacy.args_error and "--no-apply" in legacy.args_error
    entry = _scan("orchestune dispatch --dispatch-t codex-cloud").dispatch[0]
    assert entry.dispatch_target == "codex-cloud"
    assert entry.args_error is None


@pytest.mark.parametrize(
    "run",
    [
        'orchestune dispatch --dispatch-target "$T"',
        "orchestune dispatch --dispatch-target ${{ inputs.t }}",
    ],
)
def test_dynamic_target(run):
    entry = _scan(run).dispatch[0]
    assert entry.target_is_dynamic is True
    assert entry.args_error is None


def test_dynamic_parent_value_is_not_an_error():
    assert _scan('orchestune dispatch -p "$PARENT"').dispatch[0].args_error is None


@pytest.mark.parametrize(
    "args",
    ["--dispatch-target bogus", "--max-concurrent", "--unknown"],
)
def test_args_errors_keep_apply_true(args):
    entry = _scan(f"orchestune dispatch {args}").dispatch[0]
    assert entry.args_error
    assert entry.apply is True


@pytest.mark.parametrize(
    "run",
    [
        "orchestune dispatch -p 1 &",
        "nohup orchestune dispatch",
        "(orchestune dispatch -p 1) &",
        "setsid orchestune dispatch",
        "orchestune dispatch & disown",
    ],
)
def test_background(run):
    assert _scan(run).dispatch[0].background is True


@pytest.mark.parametrize(
    "run",
    [
        "orchestune dispatch -p 1 >result.log 2>&1",
        "orchestune dispatch -p 1 > out.log 2>&1 | tee x",
        "orchestune dispatch -p 1 &>out.log",
    ],
)
def test_redirections_are_ignored(run):
    entry = _scan(run).dispatch[0]
    assert entry.args_error is None
    assert entry.background is False


def test_redirection_chars_inside_quotes_are_kept():
    assert (
        _scan('orchestune dispatch --dispatch-target "a>b"').dispatch[0].dispatch_target
        == "a>b"
    )


def test_foreground_is_not_background():
    assert _scan("orchestune dispatch -p 1").dispatch[0].background is False


@pytest.mark.parametrize(
    "run",
    ['echo "orchestune dispatch"', "orchestune skills doctor", "orchestune dispatchx"],
)
def test_not_detected(run):
    scan = _scan(run)
    assert not scan.dispatch and not scan.control and not scan.undetectable


@pytest.mark.parametrize(
    "run", ["$CMD dispatch", '"$TOOL" -p 1', "${{ inputs.cmd }} -p 1"]
)
def test_command_expansion(run):
    assert [u.kind for u in _scan(run).undetectable] == ["command_expansion"]


@pytest.mark.parametrize(
    "run", ['case "$x" in *" $y "*) echo hi ;; esac', "index=$((index + 1))"]
)
def test_shell_noise_is_not_undetectable(run):
    scan = _scan(run)
    assert not scan.undetectable and not scan.dispatch


@pytest.mark.parametrize("run", ['bash -c "orchestune dispatch"', 'eval "$X"'])
def test_nested_shell(run):
    assert [u.kind for u in _scan(run).undetectable] == ["nested_shell"]


@pytest.mark.parametrize(
    "run", ["./scripts/run.sh", "bash deploy.sh", "python tools/x.py"]
)
def test_script(run):
    assert [u.kind for u in _scan(run).undetectable] == ["script"]


def test_python_dash_m_other_module_is_not_script():
    assert not _scan("python -m pytest").undetectable


def test_unparsable_line():
    assert [u.kind for u in _scan('echo "unterminated').undetectable] == [
        "unparsable_line"
    ]


def test_uses_classification():
    doc = {
        "jobs": {
            "a": {
                "steps": [
                    {"uses": "./.github/actions/x"},
                    {"uses": "docker://alpine"},
                    {"uses": "actions/checkout@v4"},
                ]
            },
            "b": {"uses": "org/repo/.github/workflows/x.yml@main"},
        }
    }
    scan = scan_workflow("wf.yml", doc)
    assert [(u.kind, u.location.step_index) for u in scan.undetectable] == [
        ("local_action", 0),
        ("docker_action", 1),
        ("reusable_workflow", -1),
    ]


@pytest.mark.parametrize("flag", ["--apply", "--ap", "--a"])
def test_gc_control(flag):
    assert [c.kind for c in _scan(f"orchestune gc {flag}").control] == ["gc"]


@pytest.mark.parametrize("args", ["", "-- --apply", "--apply=false", "--no-apply"])
def test_gc_preview_or_invalid_args_are_not_control(args):
    assert not _scan(f"orchestune gc {args}").control


@pytest.mark.parametrize(
    "run",
    [
        "orchestune recover 12 --apply",
        "orchestune recover 12 --ap",
        "orchestune recover --a",
    ],
)
def test_recover_apply(run):
    assert [c.kind for c in _scan(run).control] == ["recover"]


def test_recover_preview_is_not_control():
    assert not _scan("orchestune recover 12").control


def test_malformed_documents_are_tolerated():
    assert scan_workflow("w", {}).jobs == ()
    assert (
        scan_workflow("w", {"jobs": {"a": 1, "b": {"steps": [3, {"run": 1}]}}}).dispatch
        == ()
    )


def test_scan_is_pure(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("impure")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(builtins, "open", boom)
    assert len(_scan("orchestune dispatch").dispatch) == 1


@pytest.fixture
def with_dispatch_profile_parser(monkeypatch):
    import orchestune.dispatch.doctor.entrypoints as entrypoints

    parser, _ = entrypoints._build_dispatch_parser()
    if not any(a.dest == "dispatch_profile" for a in parser._actions):
        parser.add_argument("--dispatch-profile", default=None)
    monkeypatch.setattr(entrypoints, "_PARSER", parser)


@pytest.mark.parametrize(
    ("run", "expected_profile"),
    [
        (
            "orchestune dispatch --apply --dispatch-profile integrate-loop",
            "integrate-loop",
        ),
        (
            "orchestune dispatch --apply --dispatch-profile=integrate-loop",
            "integrate-loop",
        ),
        (
            "orchestune dispatch --apply --profile high --dispatch-profile worker-loop",
            "worker-loop",
        ),
    ],
)
def test_dispatch_profile_parsing_and_profile_coexistence(
    with_dispatch_profile_parser, run: str, expected_profile: str
) -> None:
    entry = _scan(run).dispatch[0]
    assert entry.dispatch_profile == expected_profile
    assert entry.profile_is_dynamic is False
    assert entry.args_error is None


@pytest.mark.parametrize(
    "run",
    [
        'orchestune dispatch --apply --dispatch-profile "$PROF"',
        "orchestune dispatch --apply --dispatch-profile=${{ inputs.profile }}",
    ],
)
def test_dynamic_dispatch_profile(with_dispatch_profile_parser, run: str) -> None:
    entry = _scan(run).dispatch[0]
    assert entry.profile_is_dynamic is True
    assert entry.args_error is None


def _actions_checks(
    command: str,
    *,
    config: dict | None = None,
    config_valid: bool = True,
    step_env: dict | None = None,
):
    from orchestune.dispatch.doctor.actions import run_actions_checks
    from orchestune.dispatch.doctor.models import DoctorContext, WorkflowFile

    step: dict = {"run": command}
    if step_env is not None:
        step["env"] = step_env
    doc = {
        "concurrency": {
            "group": "orchestune-control-${{ github.repository }}",
            "cancel-in-progress": False,
        },
        "jobs": {"ctl": {"runs-on": "ubuntu-latest", "steps": [step]}},
    }
    ctx = DoctorContext(
        "actions",
        (WorkflowFile(".github/workflows/ctl.yml", doc, None),),
        (),
        config or {},
        config_valid,
    )
    return {d.code.rsplit(".", 1)[1]: d for d in run_actions_checks(ctx)}


def test_dispatch_profile_local_target_is_error_in_actions(
    with_dispatch_profile_parser,
) -> None:
    res = _actions_checks(
        "orchestune dispatch --apply --dispatch-profile local-prof",
        config={
            "dispatch_target": "cloud-routine",
            "dispatch_profiles": {"local-prof": {"dispatch_target": "local"}},
        },
    )
    assert res["target"].status == "error"
    assert res["credentials"].status == "not_checked"


def test_dispatch_profile_external_target_drives_credentials(
    with_dispatch_profile_parser,
) -> None:
    cfg = {"dispatch_profiles": {"codex-prof": {"dispatch_target": "codex-cloud"}}}
    missing = _actions_checks(
        "orchestune dispatch --apply --dispatch-profile codex-prof",
        config=cfg,
    )
    assert missing["target"].status == "ok"
    assert missing["credentials"].status == "error"
    assert any(
        "ORCHESTUNE_CODEX_CLOUD_ENV" in line for line in missing["credentials"].evidence
    )

    present = _actions_checks(
        "orchestune dispatch --apply --dispatch-profile codex-prof",
        config=cfg,
        step_env={"ORCHESTUNE_CODEX_CLOUD_ENV": "env-1"},
    )
    assert present["target"].status == "ok"
    assert present["credentials"].status == "ok"


def test_dispatch_profile_without_target_falls_back_to_config_and_default(
    with_dispatch_profile_parser,
) -> None:
    from_cfg = _actions_checks(
        "orchestune dispatch --apply --dispatch-profile integrate-loop",
        config={"dispatch_target": "local"},
    )
    assert from_cfg["target"].status == "error"

    from_default = _actions_checks(
        "orchestune dispatch --apply --dispatch-profile integrate-loop",
        config={},
    )
    assert from_default["target"].status == "ok"


def test_explicit_target_wins_over_static_and_dynamic_dispatch_profile(
    with_dispatch_profile_parser,
) -> None:
    over_static = _actions_checks(
        "orchestune dispatch --apply --dispatch-target cloud-routine --dispatch-profile local-prof",
        config={"dispatch_profiles": {"local-prof": {"dispatch_target": "local"}}},
    )
    assert over_static["target"].status == "ok"

    over_dynamic = _actions_checks(
        'orchestune dispatch --apply --dispatch-target cloud-routine --dispatch-profile "$PROF"',
    )
    assert over_dynamic["target"].status == "ok"


@pytest.mark.parametrize(
    ("command", "config", "config_valid"),
    [
        ('orchestune dispatch --apply --dispatch-profile "$PROF"', {}, True),
        ("orchestune dispatch --apply --dispatch-profile missing-prof", {}, True),
        ("orchestune dispatch --apply --dispatch-profile integrate-loop", {}, False),
    ],
)
def test_unresolved_dispatch_profile_is_not_checked(
    with_dispatch_profile_parser, command: str, config: dict, config_valid: bool
) -> None:
    res = _actions_checks(command, config=config, config_valid=config_valid)
    assert res["target"].status == "not_checked"
