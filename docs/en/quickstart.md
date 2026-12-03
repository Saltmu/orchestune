# Quickstart Guide (Try in 5 Minutes)

[English](quickstart.md) | [日本語](../ja/quickstart.md)

> **Documentation Layers**: **Quickstart** (you are here) | [Operator Guide](operator-guide.md) (daily operations & troubleshooting) | Reference ([Setup Guide](setup.md) / [Usage & Command Reference](usage.md))

This guide is a concise entry point to get Orchestune running as quickly as possible. For full CLI options, configuration keys, and internal contracts, see the Reference layer ([`setup.md`](setup.md) and [`usage.md`](usage.md)).

## Choose Your Starting Route

| Route | Best for | GitHub setup |
| :--- | :--- | :--- |
| **Route A: `orchestune trial`** | Experiencing plan approval -> implementation -> CI -> separate-session review in 5 minutes | Not required |
| **Route B: Run your first task in an existing repo** | Starting Issue-driven worktree development in your own GitHub repository | Required (`gh` auth) |

---

## Route A: Try in 5 Minutes Without GitHub (`orchestune trial`)

Run a single task end to end locally — planning, approval, implementation, CI, separate-session review, and adoption decision — without GitHub authentication or a remote repository.

### 1. Prerequisites

- Python 3.12+ (available as `python`), `uv`, and Git
- Authenticated Codex CLI (`codex`) or Claude Code (`claude`) on `PATH`
  - Note: model calls run online (offline model execution is not supported).
- A clean Git working tree (`git status --porcelain` is empty) with a passing baseline CI

### 2. Minimal Commands

```bash
# 1. Install the Orchestune CLI (or run `uv sync` inside the repository)
uv tool install "git+https://github.com/Saltmu/orchestune.git"

# 2. Start a trial (creates a plan and prompts for approval in interactive mode)
orchestune trial start --request "Add negative-number tests for add(a, b)"

# 3. Inspect trial status and the plan approval digest
orchestune trial status

# 4. Approve the plan non-interactively to run implementation, CI, and review
orchestune trial resume <TRIAL_ID> --approve-plan <DIGEST>

# 5. Inspect the diff and review result, then record your decision to close
orchestune trial result <TRIAL_ID>
# To adopt: fast-forward merge the trial branch into your starting branch first
git merge --ff-only "trial/<TRIAL_ID>"
orchestune trial result <TRIAL_ID> --decision adopted
# Or close without merging while keeping artifacts:
# orchestune trial result <TRIAL_ID> --decision keep
```

For sample repository creation steps, see [Setup Guide: Local Trial Setup](setup.md#local-trial-setup). For exit codes and interruption recovery, see [Usage Reference §10 Local autonomous trial](usage.md#10-local-autonomous-trial-orchestune-trial).

---

## Route B: Run Your First Task in an Existing Repository

Follow this minimal path to claim, implement, verify, and report completion for a single GitHub Issue in an isolated worktree.

### 1. Minimal Setup

1. **Verify GitHub CLI authentication and required labels**

```bash
gh auth status
orchestune bootstrap
```

2. **Install Orchestune skills for your AI assistants** (recommended: project scope for team sharing)

```bash
orchestune skills install --target all --scope project
```

> See [Setup Guide §2 Installing and Managing Skills for AI Assistants](setup.md#2-installing-and-managing-skills-for-ai-assistants) for details (the legacy `orchestune setup` command is deprecated).

3. **Create a minimal `orchestune.toml`** (or run the interactive wizard: `orchestune config init`)

```toml
# Project-root orchestune.toml (Git-ignored)
dispatch-target = "auto"
reviewer-bot = "auto"
# Set the target repository's own CI command (e.g., "make ci", "npm run ci", or "./scripts/local-ci.sh" when developing Orchestune itself)
ci-command = "<YOUR_CI_COMMAND>"
ci-evidence-source = "remote"
# Substitute your repository's required GitHub check names (mandatory when branch protection does not define required checks)
required-ci-checks = ["<YOUR_REQUIRED_CHECK_NAME>"]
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
orchestune claim <ISSUE_NUMBER> --apply

# Pull the next eligible child Issue from a parent EPIC (orchestune-worker flow)
orchestune claim --next -p <EPIC_NUMBER> --apply --json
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
orchestune complete --apply --issue <ISSUE_NUMBER> --pr <PR_NUMBER> --result done \
  --reviewer <claude|codex|skip> --review-reply <SESSION_DIR>/review-reply.md
```

For full command options and completion preconditions, see [Usage Reference: Daily development flow](usage.md#daily-development-flow), [§7 `orchestune claim`](usage.md#7-claiming-a-task-and-preparing-a-worktree-orchestune-claim), and [§8 `orchestune complete`](usage.md#8-local-ci-evidence-storage-and-task-completion-orchestune-complete).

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
