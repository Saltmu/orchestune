# Quickstart Guide (Try in 5 Minutes)

[English](quickstart.md) | [日本語](../ja/quickstart.md)

> **Documentation Layers**: **Quickstart** (you are here) | [Operator Guide](operator-guide.md) (daily operations & troubleshooting) | Reference ([Setup Guide](setup.md) / [Usage & Command Reference](usage.md))

This guide is a concise entry point to get Orchestune running as quickly as possible. For full CLI options, configuration keys, and internal contracts, see the Reference layer ([`setup.md`](setup.md) and [`usage.md`](usage.md)).

## Choose Your Starting Route

| Route | Best for | GitHub setup |
| :--- | :--- | :--- |
| **Route A: `orchestune local`** | Experiencing plan approval -> implementation -> verification -> separate-session review in 5 minutes | Not required |
| **Route B: Run your first task in an existing repo** | Starting Issue-driven worktree development in your own GitHub repository | Required (`gh` auth) |

---

## Route A: Try in 5 Minutes Without GitHub (`orchestune local`)

Run a single task end to end locally — planning, approval, implementation, verification, separate-session review, and adoption decision — without GitHub authentication or a remote repository.

### 1. Prerequisites

- Python 3.12+ (available as `python`), `uv`, and Git
- A Git repository with at least one initial commit, a clean working tree (`git status --porcelain` is empty), and a runnable verification command (e.g., `pytest`, `python -m unittest`, `make ci`)
- Authenticated Codex CLI (`codex`) or Claude Code (`claude`) on `PATH`
  - Note: model calls run online (offline model execution is not supported).

### 2. Minimal Interactive Flow

In interactive mode, you do not need to enter a job ID, plan digest, or DAG file manually:

```bash
# 1. Install the Orchestune CLI (or run `uv sync` inside the repository)
uv tool install "git+https://github.com/Saltmu/orchestune.git"

# 2. Start a local job in your repository (creates a plan and prompts for approval)
orchestune local start --request "Add a small change and unit test"
```

1. **Read the generated plan**: Review `goal`, `write_paths`, and `ci_argv` printed in the terminal.
2. **Approve or defer**: At `この計画で実装しますか？ [y/N]: `, enter `y` to start implementation, verification, and review. Press `N` (or Enter) to defer approval without modifying code — you can check pending jobs anytime with `orchestune local status`.
3. **Inspect the diff and review result**:
   ```bash
   orchestune local result
   ```
   Changes are committed on an isolated branch (`orchestune/local/<ID>`) and are **not yet reflected in your base branch**.
4. **Keep or adopt**:
   ```bash
   # Adopt into your base branch:
   git merge --ff-only "orchestune/local/<ID>"
   orchestune local result --decision adopted

   # Or keep the isolated branch and artifacts without merging into your base branch:
   # orchestune local result --decision keep
   ```

For sample repository creation steps, see [Setup Guide: Local Execution Setup](setup.md#local-execution-setup). For multi-job selection, `status --verbose`, non-interactive `resume --approve-plan`, verification failure recovery, and exit codes, see [Local Execution & Launch Context §1 Local autonomous execution](usage/local-and-context.md#1-local-autonomous-execution-orchestune-local).

---

## Route B: Run Your First Task in an Existing Repository

Follow this minimal path to claim, implement, verify, and report completion for a single GitHub Issue in an isolated worktree.

### 1. Minimal Setup

1. **Verify GitHub CLI authentication and required labels**

```bash
gh auth status
orchestune doctor --fix
```

2. **Install Orchestune skills for your AI assistants** (recommended: project scope for team sharing)

```bash
orchestune skills install --target all --scope project
```

> See [Setup Guide §2 Installing and Managing Skills for AI Assistants](setup.md#2-installing-and-managing-skills-for-ai-assistants) for details.

3. **Create a minimal `orchestune.toml`** (or run the interactive wizard: `orchestune config init`)

```toml
# Project-root orchestune.toml (Git-ignored)
dispatch-target = "auto"
reviewer-bot = "auto"
# Set the target repository's own CI command (e.g., "make ci", "npm run ci", or "./scripts/local-ci.sh" when developing Orchestune itself)
ci-command = "<YOUR_CI_COMMAND>"
ci-evidence-source = "remote"
```

4. **Preparing local CI prerequisites on a 2 CPU Linux VM (e.g., Ubuntu 24.04)**

In the Orchestune repository or a similar Linux VM, use the setup script to verify or install Python deps, Node.js, pinned Quint, and `gitleaks`:

```bash
./scripts/setup-vm-env.sh --check-only  # Read-only prerequisite check
./scripts/setup-vm-env.sh               # Install missing components
```

For adoption prerequisites, Cloud Routine, or GitHub Actions setup, see [Setup Guide §0 Prerequisites](setup.md#0-prerequisites) and [`setup.md`](setup.md).

### 2. Minimal Workflow (Claim -> Implement & CI -> PR & Review -> Complete)

1. **Claim a task and prepare an isolated worktree**

```bash
# Claim a standalone Issue directly
orchestune agent claim <ISSUE_NUMBER> --apply

# Pull the next eligible child Issue from a parent EPIC (orchestune-worker flow)
orchestune agent claim --next -p <EPIC_NUMBER> --apply --json
```

2. **Implement and run the target repository's CI inside the claimed worktree**

```bash
cd <WORKTREE_PATH>
# Sync project dependencies, implement changes and tests, then run the target repo's CI command (e.g., make ci / npm run ci)
<YOUR_CI_COMMAND>
# Example when developing Orchestune itself:
#   uv sync
#   ./scripts/local-ci.sh --mode pre-push  # when ci-evidence-source = "remote"
#   ./scripts/local-ci.sh                  # when full local CI evidence is required
```

3. **Open a PR, complete review, and report completion**

```bash
git push -u origin HEAD
gh pr create --base <BASE_BRANCH> --title "<PR_TITLE>" --body-file <SESSION_DIR>/pr-body.md

# After recording and posting review judgments in <SESSION_DIR>/review-reply.md, report completion
orchestune agent complete --apply --issue <ISSUE_NUMBER> --pr <PR_NUMBER> --result done \
  --reviewer <claude|codex|skip> --review-reply <SESSION_DIR>/review-reply.md
```

For full command options and completion preconditions, see [Usage Reference: Daily development flow](usage.md#daily-development-flow), [`orchestune agent claim`](usage/claim-and-complete.md#1-claiming-a-task-and-preparing-a-worktree-orchestune-agent-claim), and [`orchestune agent complete`](usage/claim-and-complete.md#2-local-ci-evidence-storage-and-task-completion-orchestune-agent-complete).

---

## Where to Go Next

| Goal | Document |
| :--- | :--- |
| Daily command cheatsheet, `blocked-human-review` triage, recovery decision matrix | [Operator Guide](operator-guide.md) |
| Prerequisites, skill management, Cloud & GitHub Actions configuration | [Setup Guide (`setup.md`)](setup.md) |
| Full CLI options, decomposition schema, integration & recovery reference | [Usage & Command Reference (`usage.md`)](usage.md) |
| `status:*` label meanings and lifecycle transitions | [`status-labels.md`](status-labels.md) |
| Verification gates and CI evidence contracts | [`verification-contracts.md`](verification-contracts.md) |
| Architecture, DAG design, and integration model | [`architecture.md`](architecture.md) |
