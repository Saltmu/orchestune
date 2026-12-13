# Setup Guide

[English](setup.md) | [日本語](../ja/setup.md)

> **Documentation Layers**: [Quickstart](quickstart.md) (try in 5 minutes) | [Operator Guide](operator-guide.md) (daily operations & troubleshooting) | **Reference** (**Setup Guide (you are here)** / [Usage & Command Reference](usage.md))

This guide describes how to install Orchestune, register its skills with various AI assistants (Claude Code, Codex CLI, Antigravity, Grok CLI), and configure the cloud execution environment (Claude Code Cloud Routine).

---

## 0. Prerequisites

Orchestune is designed around the assumption that an agent implements according to a standard development workflow, and that child tasks passing CI and the child review-evidence gate (enabled by default) are integrated automatically. If the target repository does not meet the following prerequisites, you will not get the traceability and quality guarantees Orchestune is built for. Confirm these before adopting Orchestune.

1. **(a) A file or workflow skill defining the agent's development discipline must exist**
   Provide a file such as `AGENTS.md` / `CLAUDE.md` or a custom development skill that documents the development workflow you want agents to follow in this repository (TDD, Issue filing, `orchestune agent claim`, `orchestune agent complete`, PR conventions, etc.). The instruction the Orchestune dispatcher sends to an agent is a single line — "implement this following the standard development workflow" — and the actual definition of that workflow is the target repository's responsibility. If neither a discipline file nor a custom development skill exists yet, `orchestune skills install --target all --scope project` (see Section 2 below) automatically installs the generic `workflow-template` alongside the standard skills. When existing discipline files or development skills are present without `orchestune agent complete`, Orchestune preserves them and proposes merging the missing steps.
2. **(b) A quality gate (CI) thorough enough to be trusted with automatic merging**
   Orchestune has no human review gate at the child-task level. Alongside CI, the child review-evidence gate acts as an automated gate in the default `required` mode, verifying each child's passing review evidence (`verdict=pass`, matching the SHA to be merged) before updating the parent branch (see [Dispatch & Integration §2.5](usage/dispatch-and-integration.md#25-child-review-evidence-gate-and-layer-2-semantic-review-gate) and [Architecture & Design](architecture.md) for details). However, explicitly setting `child-review-gate = "off"` skips evidence verification, and even with the gate enabled, review judgments come from an LLM. Mechanically checking correctness therefore depends on CI; smoke-test-level CI alone cannot sufficiently guarantee the quality of code integrated automatically.
3. **(c) `ci_command` must be set to your repository's own CI entrypoint**
   Set `ci-command = "make ci"` (or `"npm run ci"`, for example) at the top level of `orchestune.toml`, or under `[tool.orchestune]` in `pyproject.toml`. There is no `--ci-command` CLI option. When unset, the platform default is used only if `scripts/local-ci.sh` (POSIX) or `scripts/local-ci.ps1` (Windows) exists. Otherwise apply dispatch exits with code 2 before reserving reports or changing task state; preview remains available. `orchestune agent complete` reads the primary checkout's setting, executes it in the task worktree, and records successful, unchanged, clean-worktree CI evidence. `config init` suggests commands from local scripts, Makefile, package.json and pytest configuration without running them. When specifying paths for Windows environments, use forward slashes (e.g. `"./scripts/local-ci.ps1"`) or an array format (e.g. `["powershell", "-File", ".\\scripts\\local-ci.ps1"]`); backslash path separators in string commands are rejected early to prevent silent POSIX escape corruption.

Pre-adoption readiness ((a)–(c), execution target, reviewer, gitignore, and auth) can be checked in one go with `orchestune doctor --execution-mode local` (add `--online` to include GitHub authentication). If any item is missing, remediation guidance and examples are shown as warnings.

To skip the pre-flight readiness check in the `orchestune-readiness` skill before task decomposition, set `skip-readiness-check = true` (default: `false`) in the configuration file (also configurable via the advanced wizard menu). This setting only skips the pre-flight check in `orchestune-readiness`; standalone `orchestune doctor` and dispatch preflight checks remain active.

### Creating and Editing the Configuration File

You can create or update your project-specific `orchestune.toml` using either the interactive wizard or manual file copying. Keep the real file out of Git because it may contain local targets or credentials, and publish shared changes through the example instead (also add it to `.gitignore` when adopting Orchestune in another repository).

#### Option A: Interactive Configuration Wizard (Recommended)

```bash
# Create a new configuration file
orchestune config init

# Edit existing configuration interactively
orchestune config edit

# Specify target project directory explicitly
orchestune config init --project-dir /path/to/project
```

- **Inheritance & Precedence**:
  - If `orchestune.toml` does not exist, `config init` migrates settings, comments, and table structure from `[tool.orchestune]` in `pyproject.toml`.
  - Once saved, `orchestune.toml` takes full precedence over any settings in `pyproject.toml`.
- **Safe Persistence & Conflict Prevention**:
  - The wizard acquires a cooperative lock (`.orchestune/config-write.lock`) and validates against the original file snapshot right before writing. If modified concurrently by another process, saving is aborted with exit code 3 to avoid silent overwrites.
  - When updating an existing file, a backup is created at `orchestune.toml.bak.<UTC timestamp>.<uuid>` before atomically replacing the file.
- **Cancellation**:
  - Choosing "cancel" in the preview menu, pressing `Ctrl+C` (exit code 130), or sending EOF cleanly aborts without creating or modifying configuration or backup files.

#### Option B: Manual Copy

```bash
cp orchestune.toml.example orchestune.toml
```

```toml
# Example orchestune.toml (see also orchestune.toml.example in the repository root)
ci-command = "make ci"
```

### Stale-Read Gate

`stale-read-gate` compares Git-tracked file reads recorded at task completion with changes made during integration. The default, `advisory`, reports candidates, coverage gaps, and degraded conditions without changing integration requirements. `off` skips detection. `required` is valid only when `semantic-review-mode = "required"` and Layer-2 review is enabled; an unknown input, incomplete coverage, or unresolved candidate prevents the parent branch from updating.

```toml
stale-read-gate = "advisory" # advisory / required / off
```

New parents record claim checkpoints and reader snapshots. Before switching an existing parent to `required`, verify that its snapshot can be rebuilt from integration receipts and Outcomes for previously integrated children. Missing history remains `unknown`; it is never treated as an empty read set. See [Dispatch & Integration §2.5](usage/dispatch-and-integration.md#25-child-review-evidence-gate-and-layer-2-semantic-review-gate) for the operating procedure and `complete --read-evidence` JSON format. Read evidence does not replace CI, child-PR review, or Layer-2 review.

---

## 1. Installation

Adding GitHub integration to an existing project requires Python 3.12+, uv, and the GitHub CLI (`gh auth status` must be authenticated). A local trial with `orchestune trial` does not use the GitHub CLI or that authentication. The trial prerequisites and steps are in [Local Trial Setup](#local-trial-setup).

### GitHub Authentication and Token Requirements
GitHub Issue, pull request, and label operations on an existing project require authentication via the GitHub CLI (`gh auth login`) or a Personal Access Token (PAT).

- **Recommended Setup (PAT / User Authentication)**:
  To verify that PR link notices (on PR creation and merge) originate from trusted actors, Orchestune checks the runner's self identity using the GitHub API (`GET /user`) and repository collaborators ([Issue #686](https://github.com/Saltmu/orchestune/issues/686)). We strongly recommend authenticating as a user via `gh auth login` or a PAT.
  *Note: When using `GITHUB_TOKEN` or a GitHub App token where `GET /user` is not supported, self-identity resolution fails (`identity_unresolved`), and notice confirmation and issue closure are safely deferred (degraded mode).*
- **Required Token Scopes**:
  - `repo` (Read/write access to issues, PRs, branch push, and merge)
  - `read:org` (Required when running against organization repositories to list and verify collaborators)

### Using Orchestune in a Separate Project
To run `orchestune-dag` / `orchestune-dispatch` via an agent inside a separate project (e.g., a project named `manuscriptune`), follow these setup steps:

#### Step A: Install the CLI

```bash
# Install globally using uv tool (recommended)
uv tool install "orchestune==<RELEASE_VERSION>"

# Or using pipx
pipx install "orchestune==<RELEASE_VERSION>"

# Or add as a development dependency of the target project (uv)
uv add --dev orchestune
```

This makes the core `orchestune` command, as well as `orchestune-dag` and `orchestune-dispatch`, executable directly from that project's directory.

#### Windows Environment Support
Orchestune natively supports Windows NT/10/11 environments:
- **File Locking**: Cross-platform lock (`file_lock`) uses `msvcrt` on Windows and `fcntl` on POSIX.
- **Development & Local CI**: When developing Orchestune itself inside a cloned repository, PowerShell scripts `.\scripts\setup-git-hooks.ps1` and `.\scripts\local-ci.ps1` are available for local CI and Git hook setup (see [CONTRIBUTING.md](../../CONTRIBUTING.md)).

### Automated Setup for 2-CPU Linux VMs (`scripts/setup-vm-env.sh`)

To align a remote Linux VM (such as an Ubuntu 24.04 2-CPU VM or Antigravity VM) with Orchestune's local CI requirements in one idempotent step, use `scripts/setup-vm-env.sh`:

```bash
# Verify and install any missing components (idempotent)
./scripts/setup-vm-env.sh

# Read-only check without modifying the environment (exit 0 if ready, 1 if missing)
./scripts/setup-vm-env.sh --check-only
```

The script verifies or installs Python dependencies via `uv sync`, a SHA-256-verified Node.js release matching `package.json` `engines.node`, the pinned Quint toolchain (`./scripts/quint-check.sh`), the Git pre-commit hook and `gitleaks` (`./scripts/setup-git-hooks.sh`), and checks `gh` authentication status (advisory warning only). The following environment variables can override defaults when needed:

- `ORCHESTUNE_NODE_VERSION`: Pinned Node.js release (default: `v24.21.0`)
- `ORCHESTUNE_NODE_DIST_BASE`: Node.js distribution base URL (default: `https://nodejs.org/dist`)
- `ORCHESTUNE_NODE_LIB_DIR`: Unpack directory for the Node.js archive
- `ORCHESTUNE_NODE_BIN_DIR`: Symlink directory for `node` / `npm` / `npx`

---

## 2. Installing and Managing Skills for AI Assistants

The AI agent needs to know that the `orchestune`, `orchestune-provision`, `orchestune-dispatch`, `orchestune-worker`, and `orchestune-readiness` skills exist (when adopting Orchestune in another repository, run `orchestune skills install --target all --scope project` from that repository's root directory). Orchestune provides a dedicated installer (`orchestune skills`) to distribute and manage skills for supported coding agents:
- **Codex CLI**: `.agents/skills/` (project) or `~/.agents/skills/` (user)
- **Antigravity IDE**: `.agents/skills/` (project) or `~/.gemini/config/skills/` (user)
- **Antigravity CLI**: `.agents/skills/` (project) or `~/.gemini/antigravity-cli/skills/` (user)
- **Claude Code**: `.claude/skills/` (project) or `~/.claude/skills/` (user)
- **Grok CLI**: `.grok/skills/` (project) or `~/.grok/skills/` (user)

> [!NOTE]
> Codex, Antigravity IDE, and Antigravity CLI share the canonical `.agents/skills/` directory at project scope. Orchestune automatically deduplicates targets to prevent redundant copies.
>
> Grok CLI also reads `~/.agents/skills/` (the Codex user location) and Claude Code skills, so skills installed for Codex or Claude can appear to Grok as well; the official documentation does not state which copy wins when names collide, and Orchestune does not skip any placement automatically. To place skills for Grok only, pass `--target grok`. `--target all` includes Grok. Use `orchestune skills install --target grok` to install skills for Grok.

### Installing Skills (`orchestune skills install`)

```bash
# Preview changes without modifying disk
orchestune skills install --target all --scope project --dry-run

# Install to project directory (recommended for team sharing via Git)
orchestune skills install --target all --scope project

# Install to user configuration globally
orchestune skills install --target all --scope user

# Install for a specific assistant only
orchestune skills install --target codex --scope project
```

Project-scoped skills (`.agents/skills/`, `.claude/skills/` and `.grok/skills/`) can be committed to Git so all team members have access to the same skills. Local transaction state and lock files are maintained under `.orchestune-installer/` and should remain gitignored.

#### Automatic `workflow-template` Onboarding and Merge Proposals

When running `orchestune skills install --target all --scope project`, Orchestune inspects project discipline documents (`AGENTS.md`, `CLAUDE.md`, `.agents/AGENTS.md`) and non-Orchestune custom skills (`.agents/skills/*`, `.claude/skills/*`, `.grok/skills/*`):

- **When no development skill or discipline document exists**: `workflow-template` is automatically installed alongside the standard skills (replace placeholders such as `<CI_ENTRYPOINT>` with your project's commands).
- **When an existing development skill or discipline document lacks `orchestune agent complete`**: Existing files are preserved untouched, and Orchestune outputs a merge proposal listing the missing `orchestune agent claim` / `orchestune agent complete` steps (and suggests running `orchestune-readiness` to generate a concrete merge diff).
- **Explicit flag control**:
  ```bash
  # Install both standard skills and workflow-template even if existing docs/skills are present
  orchestune skills install --target all --scope project --with-workflow-skill

  # Skip automatic workflow-template installation when absent
  orchestune skills install --target all --scope project --no-workflow-skill
  ```

Note that `--with-workflow-skill` and `--no-workflow-skill` cannot be used with `--scope user` since workflow rules are inherently project-specific.

### Managing and Inspecting Skills

```bash
# Check status of installed skills across all targets
orchestune skills status --target all --scope project

# Update skills when upgrading Orchestune package version
orchestune skills update --target all --scope project

# Uninstall skills
orchestune skills uninstall --target all --scope project

# Run system and configuration diagnostics
orchestune skills doctor --target all --scope project --offline
```

> [!TIP]
> **Migrating legacy symlinks/copies**: If skills were previously linked or copied using manual symlinks or an earlier Orchestune version, run `orchestune skills install --target all --scope user --migrate-legacy` to safely upgrade them into manifest-managed skill directories.

### Unified Natural-Language Entrypoint (`orchestune` skill / `orchestune agent route`)

Once skills are installed, the `orchestune` skill acts as the unified natural-language entrypoint to existing Skills and CLIs. The agent first runs read-only `orchestune agent route --json` to deterministically resolve the target repository, Issue state, and confirmation requirements with zero side effects.

- **Example requests**:
  - Status check (read-only): `Check status of #123` (`--intent status` — never claims, edits, or opens PRs)
  - Design refinement: `Refine design of #123` / `Keep #123 design-only` (`--intent refine` or `--design-only` — never claims or implements)
  - Implement / Resume: `Implement #123` / `impl #123` / `Resume stopped #123` (parent EPICs never claim the parent directly; active other-worker claims and `ready + handed_off` tasks stop without re-implementing)
  - Decompose & parallelize: `Decompose and parallelize this feature` / `Plan and stop after filing issues` (`--intent plan` — never provisions or dispatches before approval)
  - Local trial without GitHub: `Try locally without GitHub` (`--intent trial` — guides to `orchestune trial start`)
- **Explicit confirmation boundaries**:
  - Before provisioning Issues or starting parallel dispatch from a decomposition plan
  - Before applying recovery to a stopped task (always previews first)
  - When multiple targets match, instructions conflict, or repository/remote resolution is ambiguous
  - When the host repository's workflow skill is missing, has unfilled placeholders, or needs merging (never overwrites existing files)


### Creating Scratch Directories (`orchestune agent scratch create`)

When subagents or skills create temporary planning, decomposition, or review artifacts, use the `orchestune agent scratch` command:

```bash
# Creates .orchestune/tmp/<artifact>-<issue-or-task>-<timestamp>-<uuid>/ and prints the path
orchestune agent scratch create plan 1191
```

This command verifies that `.orchestune/tmp/` is present in `.gitignore`, preventing accidental commits of temporary agent drafts.

---

## 3. Setting Up a Claude Code Cloud Routine

> [!NOTE]
> When `--dispatch-target` is not explicitly specified, `cloud-routine` from this section is automatically selected in a GitHub Actions environment (`GITHUB_ACTIONS=true`). If you run the dispatcher on GitHub Actions, set up the environment variables (Actions Secrets) below beforehand.

> [!IMPORTANT]
> Before firing a routine, the dispatcher now pushes the task branch (including any stacked/parent base content) to `origin` and verifies it landed, so that the cloud session starts from the correct base instead of the repository's default branch. This means the git credential the dispatcher process runs with (e.g. the checkout token in your workflow) needs **push access** (`contents: write`) to the repository — the default `permissions: contents: read` used by many CI workflows (including this repository's own `ci.yml`) is not sufficient on its own. If the push fails due to insufficient permission, the affected task is left as `status:blocked` with the underlying git error attached as a comment on its issue.

`--dispatch-target cloud-routine` is the target for **Claude Code Cloud Routine**.

1. **Create a New Routine**:
   Open [claude.ai/code/routines](https://claude.ai/code/routines) and click "New routine". You can use a minimal prompt body (the dispatcher sends the actual task instructions as `text` on every run).
2. **Add Repository**:
   Under "Repositories", add the GitHub repository you want to dispatch tasks against (the routine clones it from the default branch on every run).
3. **Add API Trigger**:
   Under "Select a trigger" -> "Add another trigger", choose **API**, then save the routine.
4. **Get Credentials**:
   After saving, copy the `routine_id` from the URL (`https://api.anthropic.com/v1/claude_code/routines/<routine_id>/fire`) and click "Generate token" to issue an API token.
5. **Set Environment Variables**:
   Set the routine ID and token as environment variables. If running in a CI environment like GitHub Actions, register them in your Actions Secrets:
   ```bash
   export ORCHESTUNE_ROUTINE_ID="<routine_id>"
   export ORCHESTUNE_ROUTINE_TOKEN="<token>"
   ```

> [!NOTE]
> The dispatcher normally generates branch names in the `task/issue-<issue_number>-<subtask_id>` format, but for this `cloud-routine` target it automatically falls back to `claude/issue-<issue_number>-<subtask_id>` to match the routine's default branch-push restriction (only `claude/`-prefixed branches are allowed). You do not need to lift the branch restriction.

---

## 4. Setting Up Codex Cloud

`--dispatch-target codex-cloud` submits subtasks to a configured Codex Cloud environment through the Codex CLI.

1. Connect the target repository and create an environment in [Codex Cloud](https://chatgpt.com/codex).
2. Authenticate the local `codex` CLI with the same ChatGPT account.
3. Provide the environment ID through an environment variable or CLI option.

   ```bash
   export ORCHESTUNE_CODEX_CLOUD_ENV="<environment_id>"
   orchestune dispatch --apply --dispatch-target codex-cloud
   # or
   orchestune dispatch --apply --dispatch-target codex-cloud --codex-cloud-env "<environment_id>"
   ```

Before submission, Orchestune pushes the task branch to `origin`, then runs `codex cloud exec --env <environment_id> --branch <branch>` non-interactively. After submission, it tracks the actual Cloud task ID and URL, combining Cloud task status checks (early detection of failed / cancelled tasks) with branch PR / outcome record status to determine completion. If the environment ID is missing, Orchestune warns and safely falls back to the no-op target.

---

## 5. Setting Up Local `claude` / `agy` / `codex` / `grok` CLI Dispatch

> [!NOTE]
> When `--dispatch-target` is not explicitly specified, outside of GitHub Actions (local/interactive runs) the dispatcher automatically selects `auto`, which detects and dispatches to whichever of `claude`/`agy`/`codex`/`grok` is installed on `PATH` (preferring `claude`, then `agy`, `codex`, `grok`). If none are installed, it warns and falls back to the no-op dummy. To pin a specific CLI instead, pass `claude-cli`/`agy-cli`/`codex-cli`/`grok-cli` from this section explicitly.

### Prerequisite: Installing the `claude` CLI (Claude Code)

The presets in this section assume the `claude` command (Claude Code CLI) is already installed and on your PATH. If it isn't installed yet, install it with one of the following methods (see the [official documentation](https://docs.claude.com/) for details):

```bash
# Install globally via npm
npm install -g @anthropic-ai/claude-code
```

After installing, confirm the CLI is recognized with `claude --version`.

To dispatch subtasks to a local `claude`, `agy` (Antigravity), `codex` (Codex CLI), or `grok` (Grok Build) session without hand-writing a `--local-cmd` template, use the built-in presets:

```bash
orchestune dispatch --apply --dispatch-target claude-cli
# or
orchestune dispatch --apply --dispatch-target agy-cli
# or
orchestune dispatch --apply --dispatch-target codex-cli
# or
orchestune dispatch --apply --dispatch-target grok-cli
# to auto-detect whichever CLI is installed, omit --dispatch-target or pass auto
orchestune dispatch --apply --dispatch-target auto
```

These run `claude -p "..." --permission-mode bypassPermissions` / `agy -p "..." --add-dir . --dangerously-skip-permissions` / `codex exec "..." --dangerously-bypass-approvals-and-sandbox` / `grok -p "..." --always-approve --no-plan --no-auto-update --output-format streaming-json` (non-interactive print/exec mode) in each subtask's own worktree. All presets always pass a permission-bypass flag so an unattended run never blocks on an interactive prompt.

When exactly one of `claude` and `codex` is on PATH, unoverridden `auto` uses that reviewer for both child tasks and semantic review, and reports the change. With both or neither installed, cross-vendor defaults remain. Explicit providers and target overrides win independently; `local` without an override stays unresolved. The required child and semantic gates do not change. Local CLI detection does not prove the GitHub review workflow exists. `config init` suggests the sole vendor only when reviewer-bot is unset; existing values remain the defaults.

When both or neither review CLI is on PATH, the resolved execution target determines a cross-vendor PR reviewer: `claude-cli` and `cloud-routine` request Codex, while `codex-cli`, `codex-cloud`, `agy-cli`, and `grok-cli` request Claude. This selection happens after `--dispatch-target auto` resolves to a concrete target. Use `reviewer-bot = "claude"` or `reviewer-bot = "codex"` in your configuration file (`orchestune.toml`) to fix the reviewer for every target. To vary it per target, keep `reviewer-bot = "auto"` and add entries such as `grok-cli = "codex"` under `[reviewer_by_target]`; only the listed targets change and the rest keep the defaults. `local` can be listed too. Keys are execution target names (except `auto`); values are `"claude"` or `"codex"`. A custom `local-cmd` may use the `{reviewer_bot}` placeholder; arbitrary custom commands are otherwise left unchanged.

#### Review Backend (`review-backend`)

You can configure how child PR reviews are executed using `review-backend` in `orchestune.toml` (or `[tool.orchestune]` in `pyproject.toml`):

- `"github-app"`: Use the GitHub App (`@claude review` / `@codex review`) via `scripts/wait_for_review.py`.
- `"local-cli"`: Run a local CLI review via `orchestune review local` without requiring a GitHub App.
- `"subagent"`: Record an independent subagent review via `orchestune review record-subagent`.
- `"auto"`: Try `"github-app"` first; if `wait_for_review.py` fails with Exit 20 (timeout) or Exit 21 (stalled tracker), fall back to `"local-cli"` (`orchestune review local`) while preserving the cumulative round count and reviewer. Fallback is prohibited on Exit 2, 11, 12, or 30.

> [!IMPORTANT]
> **Trust Model and Security Risks**
> 
> These local CLI targets run with full permissions, bypassing interactive approvals and sandboxes. To prevent accidental unrestricted execution, launching with `--apply` requires the `--allow-unsafe-agent-execution` CLI flag (setting this in configuration files is prohibited for safety). Preview succeeds without the flag and does not launch an agent. A preview without the flag warns that apply needs it, and that success does not authorize a later apply. `--apply` without the flag fails closed before launch.
> 
> Note that a dedicated `git worktree` is only a boundary for isolating source code changes; it is **not** an OS-level security boundary (sandbox). An agent process running with bypassed permissions can access anything the host user has access to, including your home directory, credentials, other repositories, and network resources. For untrusted codebases/issues, or when running in shared/production environments, we strongly recommend wrapping Orchestune in a secure container or VM isolation layer.

### Using `grok-cli` (Grok Build)

- **Authentication**: Orchestune never handles credentials. Sign in beforehand with `grok login` (add `--device-auth` on headless machines) or set `XAI_API_KEY` in the environment that runs the dispatcher.
- **Permissions**: `--always-approve` bypasses approvals, so `--apply` requires `--allow-unsafe-agent-execution` like the other local CLIs. Preview can show the launch plan without the flag and does not start a process. Deny rules and `PreToolUse` hooks in your `~/.grok/config.toml` or the project's `.grok/config.toml` still apply; Orchestune does not override them. A task that stops waiting for an approval is reclaimed by the existing `task_timeout_seconds` zombie GC.
- **Plan review**: `--always-approve` does not skip plan review, so the preset adds `--no-plan` to avoid unattended stalls.
- **Profiles**: `[execution_profiles.<name>.grok-cli]` accepts `model` and `reasoning_effort`, passed as `--model` / `--effort`. The accepted `--effort` values are not published, so Orchestune does not validate them; an invalid value makes Grok exit with an error, which is handled by the existing early-death path. Without a `grok-cli` table, Grok runs with its default model, but an explicit `--profile X` still fails validation if `X` has no `grok-cli` entry.
- **Logs and usage**: Output is written as NDJSON (`--output-format streaming-json`) to `logs/<branch-slug>.log`. The JSON schema is not published, so only the generic usage parser applies. If it finds no `usage.input_tokens` / `output_tokens`, usage is unavailable and a configured `max_tokens_per_task` evaluates to `unknown` (never `allowed`). Model names and costs are never guessed.
- **Not supported**: session-limit detection (#1270) is `claude-cli` only, so a Grok limit is handled as a normal early-death / reclaim.

There is no separate permission-file setup step required; `orchestune doctor --fix` initializes an empty repository if needed and ensures the required GitHub labels exist.

### Bridging to an agent without a CLI (Muse bridge, experimental)

Some agents have no CLI entry point: Muse, for example, runs through its app/chat runtime and offers no local binary that takes a prompt and exits when the work is done. The bridge supervisor in `scripts/muse_bridge.py` connects such an agent to dispatch through the `local` target's custom `local-cmd`:

```toml
# orchestune.toml
dispatch-target = "local"
local-cmd = "python3 scripts/muse_bridge.py --issue {issue_number} --branch {branch_name} --worktree {worktree_path} --context {context_json}"
task-timeout-seconds = 0
```

How it works:

1. The dispatcher claims the task, creates the worktree and launches the supervisor as a detached process, exactly like a local CLI.
2. The supervisor atomically writes `request-<issue>.json` (issue, branch, worktree, context path, its PID) into the inbox directory — `~/.orchestune-muse/inbox` by default, or `--inbox-dir` / the `ORCHESTUNE_MUSE_INBOX_DIR` environment variable — and refreshes `heartbeat-<issue>.txt` while it waits.
3. The external agent watches the inbox, does the work in the given worktree, opens the pull request and runs `orchestune agent complete` from that worktree. Only then does it write the marker `done-<issue>.json` containing `{"status": "done"}` (or `{"status": "blocked", "reason": "..."}` when it cannot continue).
4. The supervisor exits 0 on `done`, 1 on `blocked`, and 2 on timeout (`--timeout-seconds`, default `0` = wait indefinitely).

Two contracts make this work. First, task completion is captured by `orchestune agent complete` (the Outcome Record and the `status:done` label), never by the supervisor exiting — the marker is only the supervisor's cue to exit. Second, the supervisor stays alive while the agent works: a local process that exits with no commits inside `early-death-window-seconds` is treated as a startup failure and requeued, so a "write a file and exit immediately" bridge does not work. Set `task-timeout-seconds = 0` (or a value longer than the agent's expected work) for the same reason. The dispatcher and the agent must share the inbox directory, so in practice both run on the same host — the same arrangement as a local CLI dispatch, with your own VM as the worker.

---

## 6. Scheduled Runs on GitHub Actions and Cross-Runner Serialization

As documented in [Integration Pipeline (architecture/integration.md)](architecture/integration.md#3-concurrency-control--design-assumptions), local file locks do not protect against concurrent runs across multiple CI runners/machines. If you run `orchestune dispatch` on a schedule, you must therefore satisfy the following single-executor contract operationally.

### 6.1 Single-Executor Contract (Supported Scope)

The standard supported configuration is **one control executor at a time per target repository**. Regardless of which parent Issue is targeted, every dispatch entrypoint that handles the same repository must share one serialization scope. Per-parent concurrency control and cross-repository (account-wide) quota protection are out of scope.

| Resource / processing | Required operational condition | Guarantee of existing mechanisms |
| --- | --- | --- |
| Candidate fetch, dependency/footprint checks, launch reservations, label/body updates, launch, recovery, GC | Serialize control processing for the same repository | The run-state lock covers the same local resource only. It does not protect a different path, clone, or machine |
| Not-needed review, Integrator, Semantic Review launch/recovery, parent branch updates, child/parent Issue completion | Keep serialization from dispatch start through the end of post-processing | Each local lock / ref-conflict detection is a local defense only |
| run-state, intent journals, review state, worktrees, running PIDs | One operational owner manages them continuously and hands the state over on transfer | Stopping concurrent runs alone cannot restore lost local state or PIDs on another machine |

- "Single executor" is a contract for the **control and integration plane (`dispatch` / `gc` / Integrator)**. Concurrent `dispatch` from multiple machines remains unsupported. In contrast, **execution workers** officially support **Pull participation from multiple machines or separate clones (`orchestune agent claim --next`)**, protected by Git ref CAS leases (`refs/orchestune/leases/issue-<N>`) and 3-layer distributed Footprint checks (local `active_worktrees`, remote leases, and open PR / `status:in-progress` fallback). Ordinary `claim`/`complete` also follow their existing ownership and state-lock contracts.
- A periodically run `orchestune gc --apply` must be placed in the same serialization scope as dispatch (the same group on Actions). One-off operations such as `orchestune recover --apply` must be performed only after confirming that the control executor has stopped.
- In configurations outside the contract (concurrent runs with independent state), launch reservations may be overwritten and the same task may be selected twice.
- **Lock responsibility boundaries (3 layers)**:

  | Lock layer | Target / scope | When used and role |
  | --- | --- | --- |
  | **Git ref remote exclusive lock** (`refs/orchestune/dispatch-locks/parent-issue-{N}`) | Across hosts (Cloud Run Jobs / GitHub Actions / local PCs) and between single-run `dispatch --apply` and `--loop` | Primary source of truth for preventing duplicate Dispatcher launches when `origin` is configured (`dispatch-remote-lock = "auto"` or `"required"`). Held via Git ref CAS with TTL renewal and released on exit (dry-run does not acquire it). |
  | **`.dispatch-loop.lock`** (derived from `run_state_path`, resolved to the primary checkout even from linked worktrees) | Duplicate `orchestune dispatch --apply --loop` within the same local clone | Consolidated into the remote lock when `origin` is configured. Used **only as a local fallback** when `dispatch-remote-lock = "off"`, or when `dispatch-remote-lock = "auto"` in an offline / local-only repository without `origin` (rejects duplicate `--loop` with exit code `2`; cannot prevent concurrent runs with another clone, machine, or CI runner). |
  | **`run_state.lock`** | Local `run_state.json` mutations on the same host | Local mutex preventing concurrent writes to `run_state.json` by `dispatch` / `claim` / `complete` / `gc` on the same host. Cannot be replaced by the remote lock and is therefore always retained. Because it is not held while `--loop` sleeps between cycles, it does not block `orchestune agent claim` / `orchestune agent complete` / `orchestune status`. |

### 6.2 Ownership Unit and Transfer

- The ownership unit is where run-state resolves to. A launch from a linked worktree or subdirectory of the same clone resolves to the primary checkout's `run_state.json`/`run_state.lock` via `claim/workspace.py:resolve_claim_workspace`, so it counts as the same owner. dispatch has no `--run-state` argument; the location is determined by the `run_state_path` setting (relative paths are based on the primary checkout).
- A different clone, a setup that points `run_state_path` at a different absolute path, and a different machine are independent owners. Locks on shared filesystems are not guaranteed.
- For local operation, start the whole CLI (including post-processing) serially from a single resident owner/scheduler. Do not treat concurrent launches of multiple CLIs as a supported setup just because a cycle lock exists.
- Transfer procedure: (1) stop new ticks → (2) confirm that the old control process and its post-processing have stopped → (3) check running tasks, reservations, and worktrees and carry the state over → (4) start the new owner. If the stop cannot be confirmed, do not start the new owner automatically.
- Combining Actions with a local CLI / Cloud Routine / external cron, or updating the same target from a workflow in another repository such as a fork, cannot be protected by an Actions group (unprotected).

### 6.3 Requirements for GitHub Actions

The standard concurrency is as follows (mapping form; do not use the string shorthand).

```yaml
concurrency:
  group: orchestune-control-${{ github.repository }}
  cancel-in-progress: false
```

- Do not put a parent Issue number, `github.workflow`, branch/ref, run ID, or runner name in the group. `schedule` and `workflow_dispatch` use the same group. If several workflows control the same target, they use the same group. Per-job independent groups and per-parent groups are not the standard configuration. The string shorthand (`concurrency: <group>`) cannot state `cancel-in-progress` explicitly, so do not use it.
- At the top level of the workflow, keep everything from the diagnostics through dispatch and post-processing inside a single run. Do not background it, hand it off asynchronously to a child workflow, or replicate it with a matrix.
- A pending run can be replaced by a newer run (GitHub's default queue behavior; FIFO and execution of every tick are not guaranteed). A running run is not interrupted thanks to `cancel-in-progress: false`, but manual cancellation, timeouts, and runner loss cannot be prevented. After an abnormal termination, check the state with the existing recovery procedure.
- To make replacement of pending runs harmless, a single run processes all target parents sequentially in the same step (splitting runs per parent would let parent A's pending run be replaced by parent B's run, starving parent A). The target parents are only the one given by the optional `workflow_dispatch` input `parent_issue`, or otherwise (including `schedule`) all parents in the repository variable `ORCHESTUNE_PARENT_ISSUES` (whitespace-separated positive integers). A parent given only manually is not re-run if the run is replaced; register parents under continuous operation in the variable and remove them when they are done.
- State `timeout-minutes` explicitly on the control job. One run handles all parents and the Integrator CI also runs for each parent, so leave headroom for "number of parents × Integrator timeout". A timeout can stop in the middle of post-processing, so check with the recovery procedure when it is exceeded.
- Control execution on Actions must use only external targets (`cloud-routine`/`codex-cloud`). Do not use local-process targets (`local`/`claude-cli`/`agy-cli`/`codex-cli`/`grok-cli`/`auto`), because the process and worktree are lost when the job ends. An external target only warns and falls back to a local launch when credentials cannot be resolved, so pass them from secrets to the control step's `env:` (`cloud-routine`: `ORCHESTUNE_ROUTINE_ID`/`ORCHESTUNE_ROUTINE_TOKEN`; `codex-cloud`: `ORCHESTUNE_CODEX_CLOUD_ENV`. The ID and Codex environment may instead be set via `routine_id`/`codex_cloud_env` in the config, but the token only via env).
- Receive `inputs`/`vars` through the step's `env:` and do not expand them directly into the `run:` body with `${{ }}` (script injection protection).

**Local state lost on the runner**: do not persist the following through caches or artifacts (`actions/cache` keys are immutable and last-writer-wins writes are not possible, so continuity of ownership cannot be proven). If the impact is not acceptable, use a persistent self-hosted runner or a local single-owner setup.

| Local state (default path) | Impact when lost |
| --- | --- |
| `task_reclaim_counts` in `run_state.json` (`run_state_path`) | Reclaim counts (`count` / `pending`), early-death requeue counts (`early_death_retry_*`) AI review-timeout requeue counts (`review_timeout_retry_*`) and claude-cli session-limit requeue counts (`usage_limit_retry_*`) reset to 0 on every run, so `--max-task-reclaims` and the early-death / review-timeout / session-limit requeue limits stop working across runs. The per-target session-limit cooldowns (`usage_limit_cooldowns`) are lost too, so a claude-cli launch can be retried before the limit lifts. The next backoff launch time and unconfirmed reservations are lost too (tasks already moved to `status:blocked-human-review` by exceeding a limit keep the label and are not re-queued; recompute and base-branch-red counts live on the Issue) |
| `active_worktrees`/`completed_worktrees`/`launch_history` in the same file | Rebuilt every time from GitHub labels, PRs, branches, and the parent Issue body. The launch-slot reservation history is also stored in the parent Issue body |
| `pending_lock_release_notices` in the same file | Re-sending of unsent external lock-release notices is lost |
| `completion_journal`/`completion_reservations`/`completion_replay_receipts`/`recovery_receipts` in the same file | The journal for resuming an in-flight complete and the reservation/replay/recovery receipts that GC cross-checks are lost. The canonical Outcome Record remains in Issue comments, but idempotent resumption or re-issuance from the journal/receipts is not guaranteed, so after an abnormal termination check with `orchestune recover` and [State Recovery](architecture/state-recovery.md) (whether each can be restored has not been confirmed) |
| `run_state.status-intents.json` (next to `run_state_path`) | The intent journal of an in-flight status repair is lost, so PLANNED/APPLIED intents cannot be reconciled in the next cycle. GitHub is the source of truth for actual labels, so re-observation re-plans them, but the reconciliation record of the intermediate state has not been confirmed |
| `not_needed_review_state.json` (`not_needed_review_state_path`) | The pending list of requested not-needed reviews is lost, so closing by polling the `not-needed-review:passed`/`failed` labels no longer happens. Tracking of requested reviews is cut off, so check the affected Issues manually |
| `run_state.promotion-reports.json` (next to `run_state_path`) | The unreported status-repair promotions (verified, not yet in `events.jsonl`) are lost, so a promotion that a later cycle verified is never reported. The labels are unaffected. A damaged file is never read as empty: the reports are withheld and the file is kept until it is repaired |
| `events.jsonl` (`events_log_path`) | The history of the dispatch cycles. It is also the confirmed record of the reported promotions (`intent_id` of a `promotion_events` entry): do not truncate, rotate or migrate it without keeping those lines, or a promotion that is still unreported may be reported twice. A line that is not valid JSON withholds every unreported promotion until it is fixed |
| `logs/` (`log_dir`), `.orchestune/reports/dispatch` (`report_dir`) | Only the history of logs and reports is lost |
| `worktrees/` (`worktree_root`) and `worktrees/.holds/` | Local-target worktrees and hold records are lost (the reason for restricting to external targets) |

#### 6.3.1 Example Workflow

[`examples/dispatch-single-executor.yml`](../examples/dispatch-single-executor.yml) is a workflow example that satisfies the requirements above (schedule plus manual entry, the shared top-level group, a single synchronous job, sequential processing of parents in the same step as the parent supply, and a self-diagnosis gate).

- Recommended copy destination: `.github/workflows/orchestune-dispatch.yml`. Another file name directly under `.github/workflows/` also works, because the gate derives its own path from `GITHUB_WORKFLOW_REF`. It runs `orchestune doctor --execution-mode actions --workflow <own path>` once before dispatch, and a diagnosis error or an empty credential (reported by name only, never by value) stops the job before any dispatch starts.
- Replace before enabling: `ORCHESTUNE_VERSION`, the cron expression, `timeout-minutes`, the secret names, and the dispatch target (to use `codex-cloud`, change the target, the credential env names and the gate check, and install and authenticate the separate Codex CLI on the runner).
- Register the target parents in the repository variable `ORCHESTUNE_PARENT_ISSUES` (whitespace-separated positive integers) and remove parents that are done. A parent given only through the manual `parent_issue` input is not re-run if its pending run is replaced. An invalid or duplicate value fails the run without starting any dispatch; an empty value ends successfully; a failure of one parent does not stop the remaining ones, and the run exits non-zero at the end.
- Runs outside Actions (local CLI, Cloud Routine, external cron) cannot be stopped by this setup. Do not combine them, or transfer ownership first (see 6.2).
- This repository does not enable the example itself.

#### 6.3.2 Remote Exclusive Lock Operations (Cloud Run Jobs / GitHub Actions)

When operating `orchestune dispatch --apply` (single-run or `--loop`) on Cloud Run Jobs, GitHub Actions, or across multiple hosts, configure the Git ref CAS remote exclusive lock (`refs/orchestune/dispatch-locks/parent-issue-{N}`) explicitly in `orchestune.toml`:

```toml
dispatch-remote-lock = "required"   # default: "auto"
dispatch-lock-ttl-seconds = 900     # minimum: 60 (seconds)
```

- **Recommended setting**: Use `dispatch-remote-lock = "required"` on Cloud Run Jobs and GitHub Actions so missing `origin` or remote errors never fall back to a local lock. Keep `dispatch-lock-ttl-seconds = 900` (or adjust >= `60`) to match your phase duration; active runs automatically renew the lock at phase boundaries, cycle starts, and via background heartbeat whenever remaining TTL drops below `ttl_seconds / 2`.
- **Automatic recovery after OOM / forced termination**: If a container or runner is killed abruptly without releasing the ref, the lock expires at `expires_at` and the next cycle automatically reclaims it via Git ref CAS takeover.
- **Fail-Closed behavior**: On contention (`CONFLICT`), network/transport failure (`FAILED`), permission error (`DENIED`), corrupt payload (`CORRUPT`), or takeover detection during renew (`OWNER_MISMATCH` / `ALREADY_ABSENT`), Orchestune **never silently falls back to `.dispatch-loop.lock`** and exits immediately with code `2`.
- **`holder_id` resolution order**: Recorded in the lock payload for diagnostics without secrets, resolved in order:
  1. `CLOUD_RUN_EXECUTION`
  2. `GITHUB_RUN_ID` + `GITHUB_RUN_ATTEMPT` (`gha-<GITHUB_RUN_ID>-<GITHUB_RUN_ATTEMPT>`, or `gha-<GITHUB_RUN_ID>` if attempt is unset)
  3. `<hostname>-<PID>`

### 6.4 Migrating Existing Installations

The legacy per-parent group (`orchestune-integrate-…-${{ inputs.parent_issue }}`) fails this contract. The group-name prefix also changes, so the old and new workflows never share a group during migration. Switch over in this order:

1. Disable the old workflow (e.g. `gh workflow disable`) and stop new ticks.
2. Confirm that the old workflow has no running or pending runs. Wait for running ones to finish (do not cancel).
3. Delete the old workflow file from `.github/workflows/`. Enabled/disabled state cannot be determined by the offline diagnostics, so if a file containing a direct dispatch with a non-standard group remains, the new workflow's self-diagnostics stop with an error on `dispatch.repository.other_entrypoints`.
4. Add the new workflow and enable it only after confirming that `orchestune doctor` reports no errors.

### 6.5 Diagnostics with `orchestune doctor`

```bash
orchestune doctor
orchestune doctor --online
orchestune doctor --execution-mode actions --workflow .github/workflows/orchestune-dispatch.yml
orchestune doctor --execution-mode actions --workflow .github/workflows/orchestune-dispatch.yml --json
orchestune doctor --execution-mode local
orchestune doctor --execution-mode local --online
```

`--execution-mode` may be omitted. When it is omitted, actions is selected only when `GITHUB_ACTIONS` is exactly `true`; an unset value, `false`, `TRUE`, or any other value selects local. An explicit `local` or `actions` wins over the environment. actions requires `--workflow PATH`. Passing `--workflow` in local mode exits 2. The mode is not inferred from `--workflow`, and the workflow path is not taken from the environment.

`--workflow` may be given multiple times. Diagnostics are offline by default: they make no GitHub API calls and change no state. When `--online` is passed, GitHub authentication (`dispatch.readiness.auth`) is also verified.

- Exit codes: `0` = no errors in the static configuration, `1` = configuration errors found, `2` = invalid arguments. Warnings/not_checked alone give `0`.
- **A configuration diagnosis is not a guarantee of operational ownership.** Even with exit code 0, the absence of conflicts with other machines, other clones, or entrypoints outside Actions has not been verified.
- Statuses are `ok`/`warning`/`error`/`not_checked` (cannot be determined statically; operational confirmation is required).

| code | Meaning (summary of when it is error / warning / not_checked) |
| --- | --- |
| `dispatch.config.readable` | error if loading/validating `orchestune.toml`/`pyproject.toml` fails (target and credentials cannot be determined either) |
| `dispatch.workflow.readable` | error for a missing or unreadable specified file, invalid YAML, or duplicate keys |
| `dispatch.actions.group` | ok if the top-level group matches the standard expression `orchestune-control-${{ github.repository }}`. error for the string shorthand, a missing or empty group, splitting by parent/workflow/ref/run, or mismatch between workflows |
| `dispatch.actions.cancel` | Only an explicit `cancel-in-progress: false` is ok. Missing, true, a string, or a dynamic expression is error |
| `dispatch.actions.parallelism` | error for a matrix on the job running direct dispatch, job-level concurrency, multiple control jobs, or background launches |
| `dispatch.actions.entrypoint` | ok if a synchronous dispatch entrypoint can be identified; not_checked if it cannot be detected |
| `dispatch.actions.target` | External targets (`cloud-routine`/`codex-cloud`) are ok, local-process targets are error, not_checked if it cannot be determined statically |
| `dispatch.actions.credentials` | ok if the credentials required by the external target are passed via `env:` visible to the control step; missing is error |
| `dispatch.readiness.discipline` | ok if `AGENTS.md`, `CLAUDE.md`, or `.agents/AGENTS.md` exists as a file; warning otherwise |
| `dispatch.readiness.ci_definition` | ok if `.github/workflows/*.yml|yaml` exists, CI candidates detected, or explicit `ci-command` file exists; warning otherwise |
| `dispatch.readiness.ci_command` | ok if configured `ci-command` (or fallback `platform_ci_script_relative()`) executable exists; warning otherwise |
| `dispatch.readiness.executor` | ok if execution target (local, CLI, or cloud settings) is available and configured; warning otherwise |
| `dispatch.readiness.reviewer` | ok if reviewer bot CLI is available; warning if unresolved or CLI missing |
| `dispatch.readiness.ignore` | ok if `.gitignore` contains `orchestune.toml` and `.orchestune/` patterns; warning otherwise (note: the current `_check_ignore()` does not inspect individual runtime paths outside `.orchestune/`, so verify root-level runtime entries in `.gitignore` manually when keeping the legacy layout) |
| `dispatch.readiness.auth` | Evaluated only when `--online`; ok if GitHub authentication is verified; warning otherwise |
| `dispatch.local.serialization` | Always not_checked in local mode (confirm single ownership and serial execution of the whole CLI operationally) |
| `dispatch.repository.other_entrypoints` | Direct dispatch in unspecified workflows. warning for the standard group; error for a missing or non-standard group (including leftover old workflows). In local mode, warning if any workflow contains a direct dispatch |
| `dispatch.repository.other_control_entrypoints` | Detects `orchestune gc --apply`/`orchestune recover --apply` in apply mode. ok for the standard group, warning otherwise |
| `dispatch.external_ownership` | Other machines, other clones, and entrypoints outside Actions are always not_checked |
| `dispatch.state.continuity` | Continuity of persistent state and worktrees/PIDs is always not_checked (see the table in 6.3) |

### From a diagnostic code to a procedure

On the repository you are adopting, check the following. When the only statuses are warning or not_checked, `orchestune doctor` exits 0. Read each row's status. The output does not include credential values.

| What to check | Command and output | What to do |
| --- | --- | --- |
| Config load and readiness | `dispatch.config.readable` and `dispatch.readiness.*` from `orchestune doctor --execution-mode local` | Follow that row's evidence and remediation for the config file, CI, execution target, and reviewer |
| GitHub authentication | `dispatch.readiness.auth` from `orchestune doctor --execution-mode local --online` | Check that `gh` is installed, authenticated, and shows the expected user. If it is missing, use the installation and GitHub authentication sections above |
| Target repository | `git remote -v` and `gh repo view --json nameWithOwner` | Confirm the remote and the resolved `owner/repo` are the repository you mean to adopt. If they differ, fix the clone or the remote. Confirm write permission on that repository separately |
| Actions static configuration | `dispatch.workflow.readable`, `dispatch.actions.*`, and `dispatch.repository.*` from `orchestune doctor --execution-mode actions --workflow .github/workflows/orchestune-dispatch.yml` | Compare the workflow path, single-executor layout, direct `orchestune dispatch --apply`, external target, and `env:` with §6.3 and the [workflow example](../examples/dispatch-single-executor.yml) |

An Actions target is resolved from the argument, then the config, then the Actions default. When credentials are missing, the evidence lists each name after `missing:`. Compare those names with the `env:` visible from workflow, then job, then step. `cloud-routine` needs `ORCHESTUNE_ROUTINE_TOKEN`, and also `ORCHESTUNE_ROUTINE_ID` when `routine_id` is unset. `codex-cloud` needs `ORCHESTUNE_CODEX_CLOUD_ENV` when `codex_cloud_env` is unset. This static check does not resolve secret values, actual permissions, or conflicts with other runners. The remediation for `dispatch.actions.target` and `dispatch.actions.credentials` points at this §6.3, "Requirements for GitHub Actions".

The direct dispatch entrypoints detected are `orchestune dispatch`, `orchestune-dispatch`, and `python -m orchestune.dispatch.dispatcher` (only applied entrypoints count as control executors). Variable expansion of the command name, lines that cannot be split, the inside of `uses:` actions or reusable workflows, and called scripts cannot be detected and therefore yield `not_checked`. In that case, manually confirm the execution entrypoint and the protected section through post-processing.

Note that this repository does not currently run its own `orchestune dispatch` on a GitHub Actions schedule (dispatch here goes through the Cloud Routine or a local CLI), so the above is a configuration for adopting repositories. If you enable a real scheduled run here, add a workflow file under `.github/workflows/` that includes the concurrency settings above.

New not-needed completions and backfilled journal generations preserve dependency holds through `not-needed-review:pending` and the fixed Outcome after ledger loss. Ownership recovery and automatic review relaunch are excluded. Legacy histories lost before recording distinguishing evidence require an audit. See [migration and recovery](status-labels.md).

---

### 6.6 Choosing Between Local Continuous Loop (`--loop`) and Scheduled GitHub Actions

| Aspect | Local Continuous Loop (`orchestune dispatch --apply -p <N> --loop`) | Scheduled GitHub Actions (§6.3) |
| --- | --- | --- |
| Best suited for | Individual development, unattended batch runs, using local CLIs (`claude-cli` / `codex-cli` / `agy-cli` / `grok-cli`) | Team-shared continuous operation, using Cloud targets (`cloud-routine` / `codex-cloud`) |
| Serialization / lock scope | Prevents duplicate `--loop` within the same local clone via `.dispatch-loop.lock` (per-cycle `run_state.lock` inside cycles) | Serializes runs within Actions via `concurrency.group` (`orchestune-control-${{ github.repository }}`) |
| Concurrent use | **Prohibited** (do not run concurrently with scheduled Actions) | **Prohibited** (do not run concurrently with local `--loop`) |
| Handoff check (§6.2) | Disable the Actions workflow and confirm any running run has finished before starting `--loop` | Safely stop `--loop` with `Ctrl+C` and confirm completion before enabling Actions |

### 6.7 Consolidating Runtime State Files under `.orchestune/runtime/` and Manual Migration

To keep repository roots clean and minimize `.gitignore` entries, placing Orchestune runtime state files under `.orchestune/runtime/` is the recommended layout for newly adopted repositories (it is the default recommendation in `orchestune.toml.example` and is automatically populated by `orchestune config init` when neither `orchestune.toml` nor a root-level `run_state.json` exists):

```toml
run-state-path = ".orchestune/runtime/run_state.json"
events-log-path = ".orchestune/runtime/events.jsonl"
not-needed-review-state-path = ".orchestune/runtime/not_needed_review_state.json"
log-dir = ".orchestune/runtime/logs"
worktree-root = ".orchestune/runtime/worktrees"
report-dir = ".orchestune/reports/dispatch"
```

- Sidecar files derived from `run-state-path` (`.lock`, `.status-intents.json`, `.promotion-reports.json`, `.dispatch-loop.lock`) are automatically placed alongside it under `.orchestune/runtime/`.
- **Minimal `.gitignore` setup**: When all 6 runtime paths live under `.orchestune/`, only two entries in `.gitignore` are needed to exclude all runtime files from Git tracking:

```gitignore
orchestune.toml
.orchestune/
```

- **Unified path resolution and avoiding split-brain**: Alongside `orchestune dispatch` and `orchestune maintenance`, standalone `orchestune agent claim`, `complete`, `gc`, and `recover` call `resolve_claim_workspace()`, which resolves effective paths in the order explicit CLI flag (`--state`, etc.) -> `orchestune.toml` / `pyproject.toml` (`[tool.orchestune]`) -> legacy defaults (`run_state.json` / `worktrees`). This prevents split-brain state between `dispatch` and standalone commands when `.orchestune/runtime/` is configured (note that `orchestune status` still defaults to `run_state.json`, so pass `--run-state-path .orchestune/runtime/run_state.json` when using the `.orchestune/runtime/` layout).
- **`orchestune doctor` `.gitignore` verification**: When the configuration is valid, `dispatch.readiness.ignore` (`_check_ignore()`) checks `.gitignore` for `orchestune.toml`, `.orchestune/`, and all 6 resolved effective runtime paths (`run-state-path`, `events-log-path`, `not-needed-review-state-path`, `log-dir`, `worktree-root`, `report-dir`). If any path outside `.orchestune/` lacks an ignore rule, it reports a `warning` listing the missing patterns or recommending migration under `.orchestune/runtime/`.

#### Manual Migration from Root-Level Layout

Backward compatibility is preserved for existing repositories that keep `run_state.json`, `events.jsonl`, `logs/`, and `worktrees/` at the repository root. Orchestune never performs implicit migration of existing runtime files (when `orchestune.toml` or a root-level `run_state.json` already exists, `orchestune config init` / `edit` preserves the existing paths and displays the manual migration steps). To move to `.orchestune/runtime/`, follow these 4 manual steps:

1. **Stop the control executor and drain active claims**: Stop any running `orchestune dispatch --loop` or scheduled workflow (such as GitHub Actions), then finish/GC (`orchestune gc --apply`) or release all active claims so `active_worktrees` is empty (moving `worktrees/` while any active claim remains leaves its persisted `worktree_path` pointing to the old location).
2. **Move runtime files**: Create `.orchestune/runtime/` and move root-level `run_state.json` (with sidecars `.lock`, `.status-intents.json`, `.promotion-reports.json`), `events.jsonl`, `not_needed_review_state.json`, `logs/`, and `worktrees/` into `.orchestune/runtime/` (if any linked worktrees were moved, run `git worktree repair .orchestune/runtime/worktrees/<name>` from the primary checkout **after** moving so Git updates its metadata).
3. **Update `orchestune.toml`**: Add the 6 paths above to `orchestune.toml` (or `[tool.orchestune]` in `pyproject.toml`) and verify `orchestune.toml` and `.orchestune/` are listed in `.gitignore`.
4. **Verify with `orchestune doctor`**: Run `orchestune doctor --execution-mode local` to confirm `dispatch.config.readable` and `dispatch.readiness.ignore` report `ok`.

## Local Trial Setup

Prepare a new disposable directory, approve the sample plan, read the verified diff, and decide whether to keep or adopt it. The sample does not inherit an existing project's rules. GitHub authentication, `gh`, a remote, labels, and dispatch settings are not used.

### Prerequisites

- Orchestune, Git, and a supported Python that runs as `python`
- An authenticated Codex CLI (`codex`) or Claude Code (`claude`) on `PATH`. `codex --version` or `claude --version` succeeds
- Model calls stay online. Offline model calls are not supported
- The trial checkout is clean and on a branch. Before start, `git status --porcelain` and `git remote -v` print nothing, and the initial CI passes

Review runs in another session and another worktree of the same product. Command details are in [Local Trial & Launch Context §1](usage/trial-and-context.md#1-local-autonomous-trial-orchestune-trial).

### Create the sample

The first commit contains `add(a, b)` in `calc.py`, a standard-library `unittest` addition test in `test_calc.py`, an `AGENTS.md` that names the verification command, and a `.gitignore`. The ignore file lists `__pycache__/`, `*.pyc`, and `/.serena/`. An agent with Serena enabled creates `.serena/`, and an untracked copy stops the trial with `worktree_dirty`. The trial adds `/.orchestune/` to Git `info/exclude` when it starts. That path is not part of the sample commit.

POSIX shell:

```bash
mkdir trial-sample
cd trial-sample
git init -b main
git config user.name "Trial User"
git config user.email "trial@example.com"
cat > calc.py <<'EOF'
def add(a, b):
    return a + b
EOF
cat > test_calc.py <<'EOF'
import unittest

from calc import add


class CalcTest(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(1, 2), 3)


if __name__ == "__main__":
    unittest.main()
EOF
cat > AGENTS.md <<'EOF'
# Agents

Verification command: `python -m unittest test_calc.py`
EOF
cat > .gitignore <<'EOF'
__pycache__/
*.pyc
/.serena/
EOF
git add calc.py test_calc.py AGENTS.md .gitignore
git commit -m "Add the trial sample"
test -z "$(git status --porcelain)"
test -z "$(git remote -v)"
python -m unittest test_calc.py
printf '%s\n' 'calc.py に subtract(a: int, b: int) -> int を追加して a - b を返し、test_calc.py に減算のテストを追加する。' > ../trial-request.txt
```

The request text asks to add `subtract(a: int, b: int) -> int` to `calc.py`, returning `a - b`, and to add a subtraction test to `test_calc.py`.

PowerShell:

```powershell
New-Item -ItemType Directory -Name trial-sample | Out-Null
Set-Location trial-sample
git init -b main
git config user.name "Trial User"
git config user.email "trial@example.com"
function Write-Sample([string]$Name, [string]$Body) {
    [System.IO.File]::WriteAllText((Join-Path (Get-Location) $Name), $Body)
}
Write-Sample calc.py @"
def add(a, b):
    return a + b

"@
Write-Sample test_calc.py @"
import unittest

from calc import add


class CalcTest(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(1, 2), 3)


if __name__ == "__main__":
    unittest.main()

"@
Write-Sample AGENTS.md @"
# Agents

Verification command: ``python -m unittest test_calc.py``

"@
Write-Sample .gitignore @"
__pycache__/
*.pyc
/.serena/

"@
git add calc.py test_calc.py AGENTS.md .gitignore
git commit -m "Add the trial sample"
if (git status --porcelain) { throw "checkout is not clean" }
if (git remote -v) { throw "a remote is configured" }
python -m unittest test_calc.py
[System.IO.File]::WriteAllText((Join-Path (Split-Path (Get-Location) -Parent) "trial-request.txt"), "calc.py に subtract(a: int, b: int) -> int を追加して a - b を返し、test_calc.py に減算のテストを追加する。`n")
```

Keep the request file outside the repository. The intended change is limited to `calc.py` and `test_calc.py`. `user.name` and `user.email` are set for this repository only.

### Approve the plan

Run from the sample root. For Codex CLI:

```bash
orchestune trial start --repo . --request "calc.py に subtract(a: int, b: int) -> int を追加して a - b を返し、test_calc.py に減算のテストを追加する。" --agent codex --ci-command "python -m unittest test_calc.py"
```

For Claude Code, pass `--agent claude`. The request text can be given inline with `--request TEXT`, from a file with `--request-file FILE`, or — when both are omitted — typed as one line at an interactive prompt. The two options cannot be combined. A file must be strict UTF-8, non-empty, and up to 1 MiB; keep it outside the repository (for example `../trial-request.txt`) so the working directory stays clean. Blank, non-UTF-8, or over-limit input is rejected before any agent is launched. Without a TTY, omitting both options fails with exit code 2 instead of reading standard input.

When both standard input and standard output are TTYs, the plan is followed by `この計画で開始しますか? (yes/no) [no]:`. Check the displayed `trial_id`, `goal`, `write_paths`, `ci_argv`, and `plan_digest`, then type `yes` when you agree. If the plan is updated, approve the latest displayed digest.

Without a TTY, redirect that same start command's standard output outside the repository.

```bash
orchestune trial start --repo . --request "calc.py に subtract(a: int, b: int) -> int を追加して a - b を返し、test_calc.py に減算のテストを追加する。" --agent codex --ci-command "python -m unittest test_calc.py" > ../trial-start.txt
```

Confirm `effective_phase: planned` and `reason: approval_required`, then resume with the displayed id and digest.

```bash
orchestune trial resume "$trial_id" --repo . --approve-plan "$digest"
```

`resume`, `status`, and `result` accept the trial id as optional: omit it to use the active trial for `--repo`. Keep the explicit id for a fixed target — for example when a script must address one trial, or when re-displaying a closed trial (recording a decision clears the active pointer).

### Read the result and decide

```bash
orchestune trial status "$trial_id" --repo .
orchestune trial result "$trial_id" --repo .
```

Confirm `effective_phase: ready`, `approved_plan_digest`, CI and the separate-session review passing on the same `head_sha`, and the `diff:` from `result`. When the candidate is current, the text phase line is `effective_phase: ready (ローカルの採用候補)`. `orchestune trial result "$trial_id" --repo . --json` reports `ready_is_current`. You can also compare with `git diff "$base_sha" "$head_sha"` using the printed SHAs. Exit code 0 from `status` and `result` means the view was printed. Exit code 0 from `start` and `resume` means the trial is waiting for approval (`planned`) or is currently `ready`. Use the phase and the evidence, not the exit code, to decide adoption. The examples keep the explicit id because they address a fixed trial; when only one trial is active, `status` and `result` can omit it and use the active trial for `--repo`.

When the trial stops, follow the displayed reason. Separate a checkout that was dirty before start from untracked files created by the plan or CI. Read unexpected files before you act on them.

To keep the result:

```bash
orchestune trial result "$trial_id" --repo . --decision keep
```

`--decision` also accepts an omitted id while the trial is active. To adopt it, confirm the source checkout is clean and still on the starting branch at the starting base SHA. Fast-forward `trial/<ID>` for the real id, then record the decision.

```bash
git merge --ff-only "trial/$trial_id"
orchestune trial result "$trial_id" --repo . --decision adopted
```

Confirm `effective_phase: closed` and the decision you chose. The adoption record checks that the original branch contains the trial head. Recording a decision clears the active pointer, so re-display a closed trial with its explicit id (`orchestune trial result "$trial_id" --repo .`).

