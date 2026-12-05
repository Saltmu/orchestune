# Contributing to Orchestune

[English](CONTRIBUTING.md) | [日本語](CONTRIBUTING.ja.md)

This document covers how to set up a local development environment for Orchestune itself. If you just want to *use* Orchestune in another project, see the [README](README.md) instead.

## Setup

Ensure you have Python 3.12+, uv, Node.js (see [Node.js and Quint](#nodejs-and-quint)), and the GitHub CLI (`gh auth status`) installed, then install dependencies:

```bash
uv sync
```

Then install the local Git pre-commit hook to prevent force-added `.gitignore` files from being committed accidentally (this also cleans up any legacy `pre-push` hook):

* **POSIX (Linux / macOS)**:
  ```bash
  ./scripts/setup-git-hooks.sh
  ```
* **Windows (PowerShell)**:
  ```powershell
  .\scripts\setup-git-hooks.ps1
  ```

`setup-git-hooks` also installs [gitleaks](https://github.com/gitleaks/gitleaks#installing) to `~/.local/bin` if it isn't already on your `PATH` (see `scripts/install-gitleaks.sh` / `.ps1`). `local-ci.sh` / `.ps1` retry this automatically too, so a missing `gitleaks` binary shouldn't block local CI execution in a fresh environment. If automatic installation fails (e.g. no network access, unsupported OS/architecture), install it manually from the link above.

### Remote Linux VM (Ubuntu 24.04 / AI Agent Environments)

On remote Linux VMs such as Ubuntu 24.04 (including Antigravity VMs), the default Node.js is often v22 and caches are cold, while this repository requires Node.js 24 (`engines.node` in [`package.json`](package.json)). Run the idempotent setup script below to provision Python dependencies, SHA-256 verified Node.js 24, the pinned Quint toolchain, Git hooks, and `gitleaks`:

```bash
./scripts/setup-vm-env.sh
```

- **Read-only diagnostic check**: `./scripts/setup-vm-env.sh --check-only`
- **Updating `PATH` in new shells**: When Node.js 24 or `gitleaks` is installed under `~/.local/bin` as a non-root user, ensure `export PATH="$HOME/.local/bin:$PATH"` is active in your shell.
- **Alternative when `nvm` is already installed**:
  ```bash
  nvm install 24 && nvm use 24 && uv sync && ./scripts/quint-check.sh && ./scripts/setup-git-hooks.sh
  ```

#### Recommended `ci-evidence-source` Policy and Avoiding 600s Timeouts

Running `./scripts/local-ci.sh` (`--mode full`) with cold caches takes ~10 minutes and can hit 600s VM command timeouts. Choose the mode suited to your environment:

| Environment | Recommended `ci-evidence-source` | Local CI command | Notes |
| :--- | :--- | :--- | :--- |
| **Remote VM (GitHub Actions enabled, recommended)** | `"local-fast-and-remote"` | `./scripts/local-ci.sh --mode fast` | Set `ci-evidence-source = "local-fast-and-remote"` and `required-ci-checks = ["ci (ubuntu-latest)", "ci (windows-latest)"]` in your local `orchestune.toml` (git-ignored). Keeps local verification under 2 minutes while `orchestune agent complete` still fail-closed verifies remote `full` Required Checks. |
| **Offline / Actions-disabled VM (default)** | `"local"` (default) | `./scripts/local-ci.sh --mode full` | Warm up `uv sync` and `quint-check.sh` via `./scripts/setup-vm-env.sh` beforehand, and run with `ORCHESTUNE_TEST_WORKERS=2` and shared `MYPY_CACHE_DIR` (enabled by default). Allow >600s command timeout on the initial cold run. |

For details on the 2-CPU VM environment variable profile, see [`docs/en/usage/claim-and-complete.md` (Local CI Modes and 2-CPU VM Profile)](docs/en/usage/claim-and-complete.md#local-ci-modes-fast--full-and-2-cpu-vm-profile).

## Node.js and Quint

Node.js is a **required dependency of the local CI**: it runs the Quint check of dependency resolution (a sampled exploration of the model, whose traces are replayed on the production harness; see [verification-contracts.md](docs/en/verification-contracts.md#quint-model)). Without Node.js, `./scripts/local-ci.sh` / `.\scripts\local-ci.ps1` stop with exit 2 and these steps; the check is never skipped.

Install the Node.js **major version listed under `engines` in [`package.json`](package.json)** (currently 24, an LTS line), together with npm:

* **Linux**: use your package manager or an official build, verifying the SHA-256 listed in `SHASUMS256.txt` of the release (https://nodejs.org/dist/). For example, unpack the archive under `~/.local` and link `node`, `npm` and `npx` into a directory on your `PATH`. On remote Linux VMs, you can run `./scripts/setup-vm-env.sh` to perform SHA-256 verified installation and Quint pre-warming in one step.
* **macOS**: `brew install node@24`, or the installer from https://nodejs.org/.
* **Windows**: `winget install OpenJS.NodeJS.LTS`, or the installer from https://nodejs.org/. Open a new PowerShell afterwards.
* **WSL**: install it inside WSL. A Windows Node.js reached through `/mnt/c/...` is not a Linux Node.js and must not be relied on.
* **Claude Code on the web**: nothing to do. [`.claude/hooks/session-start.sh`](.claude/hooks/session-start.sh) installs the pinned release from the official distribution (the SHA-256 is checked against its `SHASUMS256.txt`) when Node.js is missing or has another major version, then runs the check below. The hook needs to reach nodejs.org and the npm registry; whether the web environment's network setting allows both has not been verified here. If it does not, the hook fails visibly (non-zero exit) and the local CI stops with the message above until the hosts are allowed.

Then install and verify the locked tools:

```bash
./scripts/quint-check.sh        # Windows: .\scripts\quint-check.ps1
```

It runs `npm ci` (Quint is pinned to an exact version in `package.json` and `package-lock.json`; a global Quint is never used) and checks that the installed version is the pinned one. The transitive `adm-zip` is pinned through `overrides` in `package.json`, because Quint's own `^0.5.16` range cannot reach the patched 0.6.x line (Dependabot alerts); drop the override once Quint requires a patched release. `local-ci` runs it for you. Exit 2 means Node.js is missing or has the wrong major version; exit 1 means the install or the version check failed.

## Code Analysis Tool (Serena MCP)

We use [Serena](https://github.com/oraios/serena) as an MCP server for pre-implementation impact analysis ([#822](https://github.com/Saltmu/orchestune/issues/822)). It provides type-aware symbol and reference search through a Python language server, so a field such as `depends_on` — which exists on several distinct types in this repository — can be tracked per type rather than as one undifferentiated text match.

The connection settings are checked in and pinned to `serena-agent==1.7.0`. Clients that use JSON MCP configuration read [`.mcp.json`](.mcp.json); Codex reads [`.codex/config.toml`](.codex/config.toml). Keep the two command definitions identical. Adoption is **optional**; every other development task works without it.

### Prerequisite

[uv](https://docs.astral.sh/uv/getting-started/installation/) is required, since both `.mcp.json` and `.codex/config.toml` launch Serena through `uvx`.

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Afterwards, restart your agent session inside the repository (or inside a worktree under it) and the project-scoped MCP server is picked up. MCP servers are loaded only at session start, so a configuration change requires a session restart. In Codex, confirm the server is visible with `codex mcp list` (or `/mcp` in the TUI); `.mcp.json` alone does not configure Codex.

### Worktrees and the index

Because `--project-from-cwd` is set, Serena walks up from the current directory and resolves the project root to the nearest ancestor holding either `.serena/project.yml` or `.git` (**including a git worktree pointer file**). A session started in `worktree/<BRANCH_SLUG>/` therefore roots at that worktree itself, and indexes are never shared between worktrees.

The symbol cache is stored under `<project root>/.serena/cache/<language>/` and keyed as `relative file path → (content hash, symbols)`. Entries whose hash no longer matches are discarded and re-requested from the language server, so switching branches cannot serve symbols from an older commit. No manual re-index step is needed; only if results look plainly wrong, delete that worktree's `.serena/cache/`.

`.serena/` (index, cache, memories) is git-ignored. Do not commit it.

### Fallback and opt-out

If the MCP server fails to start or the language server stops responding, fall back to the existing text search (`rg` / ripgrep, `grep`), record that in the session-specific implementation plan, and keep working. Text search cannot separate identically named symbols by type, so widen your review accordingly. Never stall a task on tooling trouble.

Agent scratch artifacts belong under the Git-ignored `.orchestune/tmp/` directory. Create one directory per session as `<artifact>-<issue-or-task>-<UTC timestamp>-<random>` (UTC `YYYYMMDDTHHMMSSZ`, plus a UUID or equivalent random value), and keep plans, PR bodies, and review replies inside it. Do not use fixed names in the repository root or the OS-global `/tmp`.

To opt out permanently, disable the MCP server on the client side (in Claude Code, via `claude mcp` configuration or by disconnecting from `/mcp`).

For how to enumerate, classify, and reconcile the impacted sites, see [`skills/local-ci-developer/references/impact-scope.md`](skills/local-ci-developer/references/impact-scope.md).

## Running Tests

Execute the full test suite using `pytest`:
```bash
uv run pytest
```

Tests do not read your global git configuration: an autouse fixture points
`GIT_CONFIG_GLOBAL` at a test-only file (commit signing off). The system
configuration of the installed git still applies. The fixture also forces
`core.filemode = false` at command scope so tests get the same mode-staging
behavior on every OS. To stage an executable mode in a test repository, use
`git update-index --chmod=+x` / `--chmod=-x` or `git add --chmod=+x` /
`--chmod=-x`; changing filesystem permissions with `os.chmod()` alone is not
enough. When a test builds a child process environment, start from
`get_clean_git_env()` instead of dropping every `GIT_*` variable, which would
also drop this isolation.

The six real symlink tests for config loading and installer payload/migration
skip only when Windows reports missing creation privilege (`WinError 1314`).
Other filesystem errors still fail; a Windows OS check alone never skips them.
To run these security and migration assertions, use a Windows terminal with
symlink creation privilege (an elevated terminal, or an approved Developer Mode
configuration; see [Microsoft's symlink guidance](https://blogs.windows.com/windowsdeveloper/2016/12/02/symlinks-windows-10/)),
then run `uv run pytest tests/test_config_document.py tests/test_installer_migration.py tests/test_installer_payload.py -n 0 -rs`.
Confirm all six execute without the privilege-related skip reason. On an
unprivileged terminal, `-rs` reports that reason. The helper's privilege/error
classification tests still execute on both environments; product security checks
are unchanged. Tests do not modify Windows privileges or security settings.

### Test suite markers

Every collected test belongs to exactly one suite:

- `unit`: an isolated module, class, or function tested with fakes/mocks and no real infrastructure boundary.
- `integration`: coordination across components or a real boundary such as git, subprocesses, or file locks.
- `e2e`: a public CLI or major workflow exercised from its entry point through the resulting outcome.

Tests without a more specific marker default to `unit`. The collection guard rejects conflicting suite markers, while `uses_real_file_lock` and `uses_real_parent_branch` remain orthogonal execution-characteristic markers.

Run a selected suite with strict marker validation:
```bash
uv run pytest --strict-markers -m unit
uv run pytest --strict-markers -m integration
uv run pytest --strict-markers -m e2e
```

For fast local TDD cycles, run pure unit tests without launching external git binaries or subprocesses:
```bash
uv run pytest -m "not integration" -q
```
To run integration tests that exercise real Git repositories, subprocesses, or process control:
```bash
uv run pytest -m "integration" -q
```
Before commit or push, run full verification via `./scripts/local-ci.sh` (or `.\scripts\local-ci.ps1` on Windows).

Coverage instrumentation is intentionally left out of the default `pytest` run to keep the local dev loop fast. To check coverage, pass the flags explicitly (this is also what `local-ci.sh` runs):
```bash
uv run pytest --cov=orchestune --cov-branch --cov-report=term-missing
```

While a change is in progress, check that file before the full script. For the local CI isolation test:

```bash
uv run ruff format --check tests/test_local_ci_env_isolation.py
uv run ruff check tests/test_local_ci_env_isolation.py
uv run pytest -n 0 tests/test_local_ci_env_isolation.py
```

Before commit or push, run the full entry point: `./scripts/local-ci.sh` on POSIX, or `.\scripts\local-ci.ps1` on Windows. Set `ORCHESTUNE_LOCAL_CI_TIMING=1` to print one stderr line per phase. `elapsed_seconds` is a non-negative whole number and may be `0`. Leave the variable unset for a normal run; timing lines are printed only when it is `1`.

```bash
ORCHESTUNE_LOCAL_CI_TIMING=1 ./scripts/local-ci.sh
```

```powershell
$env:ORCHESTUNE_LOCAL_CI_TIMING = "1"
.\scripts\local-ci.ps1
```

### Mocking Internal Symbols

When `unittest.mock.patch(...)` / `patch.object(...)` targets an `orchestune.` or `scripts.` symbol (as opposed to a process/OS boundary such as `subprocess`, `time.time`, or `os.kill`, or a test double such as `FakeForge`), pass `autospec=True` ([#829](https://github.com/Saltmu/orchestune/issues/829)). Without it, `patch(...)` still catches a *renamed or removed* symbol (`AttributeError`), but not a *changed signature*: a mock silently accepts whatever arguments the caller passes, so a positional argument added to, removed from, or reordered on the real function does not fail the test.

```python
# Catches a rename, but not a changed argument count/order:
with patch("orchestune.dispatch.worktree._branch_exists") as mock_exists:
    ...

# Also catches a changed signature, since the mock is built from the real
# function's signature and rejects calls the real function would reject:
with patch("orchestune.dispatch.worktree._branch_exists", autospec=True) as mock_exists:
    ...
```

`autospec=True` does not apply, and should be omitted, when:
- the target is a process/OS/library boundary already covered by a different exclusion (`subprocess`, `os.kill`/`environ`/`getpid`, `time.time`/`sleep`/`monotonic`, `shutil`, `urllib`, `fcntl`, `msvcrt`, `pathlib.Path.cwd`/`home`) or a test double (`FakeForge`, `fake_forge_proxy.*`, a `MagicMock`-backed fixture) — these are boundaries or fakes by design, not internal contracts to verify;
- the call supplies its own replacement via `new=`/`new_callable=` (there is no real signature for autospec to derive, since the caller controls the substitute object directly);
- the target is a non-callable attribute (e.g. `__file__`) — autospec is for callables;
- `create=True` is required because the target is a builtin or a platform-conditional attribute not always present on the module (e.g. `open`, a Windows-only `ctypes` handle) — autospec would need the attribute to exist to introspect it.

## Local CI Script

### Default text encoding warnings

Local CI sets `PYTHONWARNDEFAULTENCODING=1` for pytest on Linux and Windows. Python's
`EncodingWarning` is collected and printed in pytest's warning summary, so it does not
make the initial rollout fail the suite. The summary points to each warning site. Treat
warnings from this repository as cleanup work; report dependency warnings separately
with the package and warning location, and do not hide either group with a blanket
ignore filter.

For UTF-8 files, pass `encoding="utf-8"` to `open`, `Path.read_text`, and
`Path.write_text`. If a file intentionally uses the operating system locale, make that
choice explicit and test it under the supported locale rather than relying on the
machine's default. Once existing repository warnings have been reviewed and cleaned up,
the project can promote its own `EncodingWarning` instances to errors while continuing
to assess dependency warnings separately.

Before committing or pushing your changes, run the local CI script to verify formatting, types, and tests:
* **POSIX (Linux / macOS)**:
  ```bash
  ./scripts/local-ci.sh
  ```
* **Windows (PowerShell)**:
  ```powershell
  .\scripts\local-ci.ps1
  ```
  On Windows, tests run with 2 parallel workers by default (`-n 2`). You can configure concurrency via the `ORCHESTUNE_TEST_WORKERS` environment variable (e.g. `$env:ORCHESTUNE_TEST_WORKERS = "4"` or `"0"`) or via `PYTEST_ADDOPTS`. The GitHub Actions Windows job uses 4 workers and reports the 30 slowest test durations; the local default remains 2 workers. To shorten its runtime, the Windows job also skips coverage measurement (`--no-cov`; the Linux job enforces the 90% coverage gate) and points `TEMP`/`TMP` at `runner.temp` on the faster D: drive. Local runs of `local-ci.ps1` still measure coverage.

  For a change around the local CI isolation test, the file-scoped commands are `uv run ruff format --check tests/test_local_ci_env_isolation.py`, `uv run ruff check tests/test_local_ci_env_isolation.py`, and `uv run pytest -n 0 tests/test_local_ci_env_isolation.py`. The full scripts above remain the check that runs every gate. To time those gates, set `ORCHESTUNE_LOCAL_CI_TIMING=1` (`elapsed_seconds` is a non-negative whole number and may be `0`). Unset it for a normal run.

  ```bash
  ORCHESTUNE_LOCAL_CI_TIMING=1 ./scripts/local-ci.sh
  ```

  ```powershell
  $env:ORCHESTUNE_LOCAL_CI_TIMING = "1"
  .\scripts\local-ci.ps1
  ```

This runs:
1. **Ruff Format & Lint Check**: `ruff format` and `ruff check`
2. **Mypy Type Check**: Type hint validation
3. **Quint Toolchain**: `scripts/quint-check.sh` / `.ps1` run `npm ci` and verify the pinned Quint (see [Node.js and Quint](#nodejs-and-quint))
4. **Pytest Coverage Check**: Ensures coverage does not drop below 90%; this includes the bounded Quint exploration and the replay of its traces on the production harness, whose seed, bounds, tool versions and counts the script prints
5. **Secret & Local Path Scan** (`gitleaks`): Blocks commits/pushes that leak secrets or absolute local paths (e.g. `file:///home/<user>/...`). Config lives in [`.gitleaks.toml`](.gitleaks.toml). `local-ci.sh` / `.ps1` auto-install gitleaks if it's missing (see `scripts/install-gitleaks.sh` / `.ps1`); if that installation fails, the script fails (rather than skipping) so this check is always enforced before you can push. It's also re-checked in CI as a backstop.
