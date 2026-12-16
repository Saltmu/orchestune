# Orchestune

**Detect conflicts between parallel AI coding agents before they write code, and keep every task and result traceable in GitHub Issues.**

[English](README.md) | [日本語](README.ja.md)

Orchestune turns an approved decomposition plan into dependency-aware GitHub Issues, coordinates agents in isolated worktrees, and links branches, PRs, and CI results back to the original task. It runs as a skill for Claude Code, Codex CLI, Antigravity, and Grok CLI.

## Documentation

| Layer | Purpose | Documents |
| :--- | :--- | :--- |
| **1. Quickstart** | Try Orchestune in 5 minutes (`orchestune local` or your first Issue task) | [Quickstart Guide](docs/en/quickstart.md) |
| **2. Operator Guide** | Daily command cheatsheet, `blocked-human-review` triage, recovery guide | [Operator Guide](docs/en/operator-guide.md) |
| **3. Reference** | Canonical specifications, CLI options, and contracts | [Setup Guide](docs/en/setup.md), [Usage & Command Reference](docs/en/usage.md), [status:* Label Lifecycle](docs/en/status-labels.md), [Verification Contracts](docs/en/verification-contracts.md), [Architecture & Design](docs/en/architecture.md) |

## Is it for you?

Use Orchestune for multi-module features, changes with shared interfaces or dependencies, or agent skill development when you want substantial work to continue unattended. For a small task that fits in one prompt, asking an agent directly is faster and uses less quota.

## One real development run

In Orchestune itself, [parent Issue #1368](https://github.com/Saltmu/orchestune/issues/1368) split the Rich CLI rollout into **8 child tasks** (shared primitives, status/doctor, dispatch progress, provision, lifecycle, setup, DAG/recovery/scratch, and root help/README). From the [first implementation PR #1419](https://github.com/Saltmu/orchestune/pull/1419) to the [final integration PR #1439](https://github.com/Saltmu/orchestune/pull/1439), elapsed time including waits was **about 12 hours 41 minutes** (2026-10-25 11:21–2026-10-26 00:02 UTC). The normal workflow has two human decision points (approve the plan and merge the final PR); this run also required [operator recovery during integration](https://github.com/Saltmu/orchestune/issues/1368#issuecomment-6398337132).

## Try your first plan

With Python 3.12+, uv, and an authenticated GitHub CLI, install Orchestune and initialize your repository (see [Setup Guide](docs/en/setup.md) for prerequisites and [Installation](#installation) for options):

```bash
uv tool install "git+https://github.com/Saltmu/orchestune.git"
orchestune skills install --target all --scope project
orchestune config init
```

Ask your coding assistant: "Use orchestune to decompose this feature and tell me the saved plan path." Then validate the DAG before approving Issue creation:

```bash
orchestune dag --plan "<saved-plan-path>"
```

### Local Execution (No GitHub Setup Required)

To try Orchestune locally without GitHub auth, `gh`, a remote, or labels, run `orchestune local start --request "Add a small change"` (requires an initial Git commit, a runnable verification command, and an authenticated online `codex` or `claude` CLI on `PATH`). You review and approve the plan, inspect the diff on the isolated `orchestune/local/<ID>` branch after verification and review pass, and choose `keep` or `adopted`. See [Quickstart Guide](docs/en/quickstart.md), [Setup Guide](docs/en/setup.md#local-execution-setup), and [Usage Reference](docs/en/usage/local-and-context.md#1-local-autonomous-execution-orchestune-local).

⚠️ **Beta**: The core workflow is operational, but APIs, CLI commands, and workflows may change before the stable release.

## Key Features

1. **Decompose large tasks into traceable work units**: Produces a reviewable plan with scope, acceptance criteria, verification steps, dependencies, and file/symbol footprints.
2. **Validate dependencies and conflicts before implementation**: Builds a DAG to detect cycles, overlapping files/symbols, shared-contract risks, and unsafe parallelism before edits begin.
3. **Provision an auditable execution plan on GitHub**: Converts the approved plan into dependency-linked parent and child Issues with status labels and context.
4. **Coordinate autonomous implementation and integration**: Dispatches ready Issues to local or cloud agents, reconstructs state from GitHub Issues/PRs, and coordinates downstream rebases and merges.

👉 See [Architecture & Design](docs/en/architecture.md), [status:* Label Lifecycle](docs/en/status-labels.md), and [Operator Completion & GC Lifecycle](docs/en/operator-completion-lifecycle.md).

## Design Philosophy: Quota Efficiency

For individual developers and small teams, the scarce resource is **AI usage quota and human desk time**. DAG validation, GitHub-backed state recovery, and the two-gate human approval model keep unattended runs intact, while deterministic Python advances shared state so LLM quota is spent only where judgment is required (see [2.2 Determinism](docs/en/architecture.md#determinism)).

## Installation

👉 Check repository prerequisites (agent discipline, CI thickness, `ci-command`) in [Setup Guide § 0. Prerequisites](docs/en/setup.md#0-prerequisites).

With Python 3.12+, uv, and `gh` installed:

```bash
# Install CLI globally (or from git: git+https://github.com/Saltmu/orchestune.git)
uv tool install "orchestune==<RELEASE_VERSION>"

# Install skills to your project (recommended for teams) or globally (--scope user)
orchestune skills install --target all --scope project
```

👉 For `orchestune skills doctor`, updates, Cloud Routine, or Codex Cloud setup, see the [Setup Guide](docs/en/setup.md).

## Usage

Normally you describe a task in natural language (e.g., "decompose this feature with orchestune"): the `orchestune` skill decomposes the task, validates the DAG, and hands off to `orchestune-provision` by default after your approval (or continues to `orchestune-dispatch` when you explicitly request dispatch). The commands below show the underlying stages and can also be run manually when recovering state:

1. **Decompose & validate**: Draft `decomposition_plan.md`, validate its DAG, and approve the plan.
2. **Provision**: Create dependency-linked parent and child GitHub Issues.
3. **Dispatch**: Launch eligible subtasks in isolated worktrees on local or cloud agents.
4. **Trace & integrate**: Track Issues, PRs, and CI while Orchestune coordinates integration.

```bash
orchestune config init                                 # Create config (or config edit)
orchestune dag --plan decomposition_plan.md            # Validate DAG
orchestune provision --plan decomposition_plan.md      # Dry-run Issue creation
orchestune provision --plan decomposition_plan.md --apply
orchestune dispatch                                    # Dry-run dispatcher
orchestune dispatch --apply
```

👉 For all CLI options and `decomposition_plan.md` syntax, see [Usage & Command Reference](docs/en/usage.md).

## CLI output

Interactive terminals use Rich formatting; piped/redirected output, CI, `TERM=dumb`, or `ORCHESTUNE_CLI_PLAIN=1` select plain text. Set `NO_COLOR` (non-empty) to disable color while keeping TTY tables and progress. Machine-readable JSON output and `orchestune agent scratch create` paths remain undecorated, and `orchestune status --watch` updates in place on a TTY (or appends snapshots in plain/non-TTY mode).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) to run tests and local CI.
