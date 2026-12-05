"""Tests for scripts/setup-vm-env.sh and VM setup documentation (#2035).

These tests drive the real shell script against an isolated temporary project
directory, stubbed CLI tools, and a ``file://`` Node.js distribution archive
so no network access is required.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import stat
import subprocess
import sys
import tarfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        sys.platform == "win32", reason="setup-vm-env.sh targets Linux VMs"
    ),
]

ROOT = Path(__file__).resolve().parent.parent
SCRIPT_SRC = ROOT / "scripts" / "setup-vm-env.sh"
VERSION = "v24.21.0"
QUINT_VERSION = "0.33.0"
ARCH = "arm64" if platform.machine().lower() in {"aarch64", "arm64"} else "x64"
ARCHIVE = f"node-{VERSION}-linux-{ARCH}.tar.gz"


def _write_exec(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@dataclass
class VmSetupEnv:
    root: Path
    calls: Path = field(init=False)
    project: Path = field(init=False)
    bin: Path = field(init=False)
    dist: Path = field(init=False)
    lib: Path = field(init=False)
    link: Path = field(init=False)
    script: Path = field(init=False)

    def __post_init__(self) -> None:
        self.calls = self.root / "calls.log"
        self.project = self.root / "project"
        self.bin = self.root / "bin"
        self.dist = self.root / "dist"
        self.lib = self.root / "lib"
        self.link = self.root / "link"
        self.calls.write_text("", encoding="utf-8")

        (self.project / "scripts").mkdir(parents=True)
        self.script = self.project / "scripts" / "setup-vm-env.sh"
        if SCRIPT_SRC.is_file():
            self.script.write_text(
                SCRIPT_SRC.read_text(encoding="utf-8"), encoding="utf-8"
            )
            self.script.chmod(self.script.stat().st_mode | stat.S_IXUSR)

        (self.project / "package.json").write_text(
            json.dumps(
                {
                    "engines": {"node": ">=24 <25"},
                    "devDependencies": {"@informalsystems/quint": QUINT_VERSION},
                }
            ),
            encoding="utf-8",
        )

        record = f'echo "$(basename "$0") $*" >> {self.calls}\n'
        _write_exec(self.project / "scripts" / "setup-git-hooks.sh", record)
        _write_exec(
            self.project / "scripts" / "quint-check.sh",
            f'echo "quint-check node=$(command -v node || echo none)" >> {self.calls}\n'
            'exit "${FAKE_QUINT_CHECK_EXIT:-0}"\n',
        )
        _write_exec(self.bin / "uv", record)
        _write_exec(self.bin / "gitleaks", 'echo "gitleaks v8.0.0"\n')
        _write_exec(
            self.bin / "gh",
            'if [ "${1:-}" = "--version" ]; then echo "gh version 2.0.0"; exit 0; fi\n'
            "exit 0\n",
        )

    def install_node_stub(self, version: str) -> None:
        for tool in ("node", "npm"):
            _write_exec(self.bin / tool, f'echo "{version}"\n')

    def install_quint_stub(self, version: str = QUINT_VERSION) -> None:
        _write_exec(
            self.project / "node_modules" / ".bin" / "quint",
            f'echo "{version}"\n',
        )

    def publish_node_archive(self, *, corrupt: bool = False) -> None:
        release = self.dist / VERSION
        release.mkdir(parents=True, exist_ok=True)
        top = self.root / "pack" / f"node-{VERSION}-linux-{ARCH}"
        for tool in ("node", "npm", "npx"):
            _write_exec(top / "bin" / tool, f'echo "{VERSION}"\n')
        archive = release / ARCHIVE
        with tarfile.open(archive, "w:gz") as pack:
            pack.add(top, arcname=top.name)
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        if corrupt:
            digest = "0" * 64
        (release / "SHASUMS256.txt").write_text(
            f"{digest}  {ARCHIVE}\n", encoding="utf-8"
        )

    def run(self, *args: str, **extra_env: str) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "HOME": str(self.root),
            "ORCHESTUNE_NODE_DIST_BASE": self.dist.as_uri(),
            "ORCHESTUNE_NODE_LIB_DIR": str(self.lib),
            "ORCHESTUNE_NODE_BIN_DIR": str(self.link),
            **extra_env,
        }
        return subprocess.run(
            ["/bin/bash", str(self.script), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    def logged(self) -> str:
        return self.calls.read_text(encoding="utf-8")


@pytest.fixture
def vm_env(tmp_path: Path) -> VmSetupEnv:
    return VmSetupEnv(tmp_path)


def test_check_only_succeeds_when_toolchain_matches(
    vm_env: VmSetupEnv, github_access_isolation: Any
) -> None:
    github_access_isolation.expect("cli", 2)
    assert SCRIPT_SRC.is_file(), "scripts/setup-vm-env.sh must exist"
    assert os.access(SCRIPT_SRC, os.X_OK), "scripts/setup-vm-env.sh must be executable"
    vm_env.install_node_stub("v24.21.0")
    vm_env.install_quint_stub(QUINT_VERSION)

    done = vm_env.run("--check-only")

    assert done.returncode == 0, done.stderr
    assert "uv --version" in vm_env.logged()
    assert "uv lock --check" in vm_env.logged()
    assert "uv sync --check" in vm_env.logged()
    assert "quint-check" not in vm_env.logged()
    assert "setup-git-hooks" not in vm_env.logged()
    assert not vm_env.link.exists()


def test_check_only_fails_on_node_major_mismatch(
    vm_env: VmSetupEnv, github_access_isolation: Any
) -> None:
    github_access_isolation.expect("cli", 2)
    vm_env.install_node_stub("v22.11.0")
    vm_env.install_quint_stub(QUINT_VERSION)

    done = vm_env.run("--check-only")

    assert done.returncode == 1
    assert "v22.11.0" in done.stderr or "22" in done.stderr
    assert ">=24 <25" in done.stderr or "Node.js" in done.stderr


def test_installs_verified_node24_when_v22_present(
    vm_env: VmSetupEnv, github_access_isolation: Any
) -> None:
    github_access_isolation.expect("cli", 2)
    vm_env.install_node_stub("v22.11.0")
    vm_env.publish_node_archive()

    done = vm_env.run()

    assert done.returncode == 0, done.stderr
    for tool in ("node", "npm", "npx"):
        assert (vm_env.link / tool).is_symlink()
    log = vm_env.logged()
    assert "uv sync" in log
    assert f"quint-check node={vm_env.link}/node" in log
    assert "setup-git-hooks.sh" in log


def test_checksum_mismatch_aborts_without_installing(vm_env: VmSetupEnv) -> None:
    vm_env.install_node_stub("v22.11.0")
    vm_env.publish_node_archive(corrupt=True)

    done = vm_env.run()

    assert done.returncode != 0
    assert "Checksum mismatch" in done.stderr
    assert not (vm_env.link / "node").exists()
    assert not (vm_env.link / "npm").exists()
    assert not (vm_env.link / "npx").exists()


def test_unknown_argument_exits_2(vm_env: VmSetupEnv) -> None:
    done = vm_env.run("--unknown")

    assert done.returncode == 2
    assert "Usage:" in done.stderr or "usage:" in done.stderr.lower()


def test_contributing_docs_and_example_document_vm_setup_and_ci_policy() -> None:
    en_doc = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    ja_doc = (ROOT / "CONTRIBUTING.ja.md").read_text(encoding="utf-8")
    example = (ROOT / "orchestune.toml.example").read_text(encoding="utf-8")

    for doc in (en_doc, ja_doc):
        assert "setup-vm-env.sh" in doc
        assert "local-fast-and-remote" in doc
        assert "ci-evidence-source" in doc

    assert "local-fast-and-remote" in example


def test_pinned_node_version_matches_package_json_engines() -> None:
    text = SCRIPT_SRC.read_text(encoding="utf-8")
    pinned = re.search(r"ORCHESTUNE_NODE_VERSION:-v(\d+)\.\d+\.\d+", text)
    assert pinned, "setup-vm-env.sh must pin a default Node.js version"
    engines = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))["engines"]
    match = re.fullmatch(r">=(\d+) <(\d+)", engines["node"])
    assert match is not None
    lower, upper = map(int, match.groups())
    assert lower <= int(pinned.group(1)) < upper


def test_check_only_fails_when_uv_env_out_of_sync(
    vm_env: VmSetupEnv, github_access_isolation: Any
) -> None:
    github_access_isolation.expect("cli", 2)
    vm_env.install_node_stub("v24.21.0")
    vm_env.install_quint_stub(QUINT_VERSION)
    _write_exec(
        vm_env.bin / "uv",
        f'echo "$(basename "$0") $*" >> {vm_env.calls}\n'
        'if [ "${1:-} ${2:-}" = "sync --check" ]; then exit 1; fi\n',
    )

    done = vm_env.run("--check-only")

    assert done.returncode == 1
    assert "uv sync" in done.stderr
