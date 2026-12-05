from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

from orchestune.installer.contracts import (
    DiagnosticItem,
    ManifestError,
    PhysicalRoot,
    ScopeType,
)
from orchestune.installer.state import (
    TRANSACTIONS_DIR,
    get_installer_dir,
    load_manifest,
)
from orchestune.installer.workflow_detection import (
    detect_project_workflow,
    format_merge_guidance_lines,
)
from orchestune.version import get_version

_TOKEN_PATTERN = re.compile(r"gh[opur]_[A-Za-z0-9_]+")


def _sanitize_output(text: str) -> str:
    return _TOKEN_PATTERN.sub("<REDACTED_TOKEN>", text)


def _check_python_version() -> DiagnosticItem:
    vi = sys.version_info
    if (3, 12) <= (vi.major, vi.minor) < (4, 0):
        return DiagnosticItem(
            check_name="python_version",
            status="ok",
            message=f"Python version {vi.major}.{vi.minor}.{vi.micro} satisfies requirement (>=3.12, <4.0)",
        )
    return DiagnosticItem(
        check_name="python_version",
        status="error",
        message=f"Python version {vi.major}.{vi.minor}.{vi.micro} does not satisfy requirement (>=3.12, <4.0)",
    )


def _check_binaries() -> tuple[DiagnosticItem, DiagnosticItem, str | None]:
    git_path = shutil.which("git")
    git_item = (
        DiagnosticItem(
            check_name="git_binary", status="ok", message=f"Git found at {git_path}"
        )
        if git_path
        else DiagnosticItem(
            check_name="git_binary", status="error", message="Git not found in PATH"
        )
    )

    gh_path = shutil.which("gh")
    gh_item = (
        DiagnosticItem(
            check_name="gh_binary",
            status="ok",
            message=f"GitHub CLI found at {gh_path}",
        )
        if gh_path
        else DiagnosticItem(
            check_name="gh_binary",
            status="warning",
            message="GitHub CLI (gh) not found in PATH (required for PR and review workflows)",
        )
    )
    return git_item, gh_item, gh_path


def _check_github_auth(gh_path: str | None, offline: bool) -> DiagnosticItem:
    if offline:
        return DiagnosticItem(
            check_name="github_auth",
            status="not_checked",
            message="GitHub authentication check skipped (--offline mode)",
        )
    if not gh_path:
        return DiagnosticItem(
            check_name="github_auth",
            status="warning",
            message="GitHub CLI (gh) is not available to verify authentication",
        )
    try:
        res = subprocess.run(
            [gh_path, "auth", "status"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
            check=False,
        )
        sanitized_out = _sanitize_output((res.stdout + "\n" + res.stderr).strip())
        if res.returncode == 0:
            return DiagnosticItem(
                check_name="github_auth",
                status="ok",
                message="GitHub CLI authenticated successfully",
                details={"output": sanitized_out},
            )
        return DiagnosticItem(
            check_name="github_auth",
            status="warning",
            message="GitHub CLI authentication check reported non-zero status",
            details={"output": sanitized_out},
        )
    except subprocess.TimeoutExpired:
        return DiagnosticItem(
            check_name="github_auth",
            status="warning",
            message="GitHub CLI authentication check timed out after 5.0 seconds",
        )
    except OSError as e:
        return DiagnosticItem(
            check_name="github_auth",
            status="warning",
            message=f"GitHub CLI authentication check failed: {e}",
        )


def _check_cli_version() -> DiagnosticItem:
    cli_path = shutil.which("orchestune")
    current_ver = get_version()
    if cli_path:
        return DiagnosticItem(
            check_name="orchestune_cli",
            status="ok",
            message=f"orchestune CLI found at {cli_path} (current package: {current_ver})",
        )
    return DiagnosticItem(
        check_name="orchestune_cli",
        status="warning",
        message="orchestune executable not found in PATH",
    )


def _check_physical_root(root: PhysicalRoot) -> list[DiagnosticItem]:
    items: list[DiagnosticItem] = []
    installer_dir = get_installer_dir(root.path)
    tx_dir = installer_dir / TRANSACTIONS_DIR
    if tx_dir.is_dir() and any(sub.is_dir() for sub in tx_dir.iterdir()):
        items.append(
            DiagnosticItem(
                check_name=f"root_transactions_{root.path.name}",
                status="warning",
                message=f"Root {root.path} has pending transaction journals",
            )
        )

    try:
        manifest = load_manifest(root.path)
        if manifest:
            items.append(
                DiagnosticItem(
                    check_name=f"root_manifest_{root.path.name}",
                    status="ok",
                    message=f"Valid manifest found at {root.path} (generation {manifest.generation})",
                )
            )
    except ManifestError as e:
        items.append(
            DiagnosticItem(
                check_name=f"root_manifest_{root.path.name}",
                status="error",
                message=f"Corrupted manifest at {root.path}: {e}",
            )
        )
    return items


def _check_project_workflow(
    roots: list[PhysicalRoot],
    project_dir: Path | None,
) -> DiagnosticItem | None:
    project_roots = [r.path for r in roots if r.scope == ScopeType.PROJECT]
    if project_dir is None and not project_roots:
        return None
    detection = detect_project_workflow(project_dir, extra_skills_roots=project_roots)
    details: dict[str, object] = {
        "status": detection.status,
        "discipline_files": list(detection.discipline_files),
        "custom_skills": list(detection.custom_skills),
        "workflow_templates": list(detection.workflow_templates),
        "missing_procedures": list(detection.missing_procedures),
    }
    if detection.status == "custom_complete":
        status, msg = (
            "ok",
            "Project workflow discipline/skills cover orchestune agent complete",
        )
    elif detection.status == "workflow_template":
        status = "ok"
        msg = "Project workflow-template skill is installed"
        if detection.template_has_placeholders:
            msg += " (contains unreplaced <...> command placeholders)"
    elif detection.status == "merge_recommended":
        status = "warning"
        msg = (
            "Existing discipline/skill files found without 'orchestune agent complete'; "
            "merge Orchestune completion procedures to avoid claim-only workflows"
        )
        details["merge_guidance"] = list(format_merge_guidance_lines(detection))
    else:
        status = "warning"
        msg = (
            "No project workflow skill or discipline document found; "
            "run 'orchestune skills install --target all --scope project --with-workflow-skill'"
        )
    return DiagnosticItem(
        check_name="project_workflow_skill", status=status, message=msg, details=details
    )


def run_doctor_checks(
    roots: list[PhysicalRoot],
    offline: bool = False,
    *,
    project_dir: Path | None = None,
) -> list[DiagnosticItem]:
    diagnostics: list[DiagnosticItem] = [_check_python_version()]

    git_item, gh_item, gh_path = _check_binaries()
    diagnostics.extend([git_item, gh_item])
    diagnostics.append(_check_github_auth(gh_path, offline=offline))
    diagnostics.append(_check_cli_version())

    for root in roots:
        diagnostics.extend(_check_physical_root(root))

    workflow_item = _check_project_workflow(roots, project_dir)
    if workflow_item is not None:
        diagnostics.append(workflow_item)

    return diagnostics
