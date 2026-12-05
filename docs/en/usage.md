# Usage & Command Reference

[English](usage.md) | [日本語](../ja/usage.md)

> **Documentation Layers**: [Quickstart](quickstart.md) (try in 5 minutes) | [Operator Guide](operator-guide.md) (daily operations & troubleshooting) | **Reference** ([Setup Guide](setup.md) / **Usage & Command Reference (you are here)**)

## Command Group Guides

Detailed CLI options, schemas, and operational procedures are organized by command group:

| Guide | Commands & Topics |
| :--- | :--- |
| [Planning, Provisioning & DAG Validation](usage/planning-and-provision.md) | Decomposition Plan schema, `orchestune provision`, `orchestune-dag`, `orchestune replan`, `orchestune remediate` |
| [Dispatch, Integration & Monitoring](usage/dispatch-and-integration.md) | `orchestune-dispatch`, integration & review gates, launch control defaults, `orchestune status` |
| [Claim, Workflow Gates, Completion & GC](usage/claim-and-complete.md) | `orchestune agent claim`, `orchestune agent complete`, `orchestune agent workflow next`, `orchestune agent workflow check`, `orchestune gc` |
| [Recovery & Runtime Maintenance](usage/recovery-and-maintenance.md) | `orchestune recover`, `orchestune maintenance` (`compact` / `prune`) |
| [Local Trial & Launch Context](usage/trial-and-context.md) | `orchestune trial`, `orchestune agent context`, `orchestune config`, `orchestune agent scratch` |

## Preview and apply quick reference

The behavior of a command run with no extra option, and the option that switches between preview and apply, differ by command. Check this table before running one.

| Command | With no option | Switching option |
| :--- | :--- | :--- |
| `orchestune agent claim` | Preview | `--apply` to apply |
| `orchestune agent complete` | Preview | `--apply` to apply |
| `orchestune gc` | Preview | `--apply` to apply |
| `orchestune provision` | Preview | `--apply` to apply |
| `orchestune dispatch` | Preview | `--apply` to apply |
| `orchestune skills install` | Applies | `--dry-run` to preview |
| `orchestune skills update` | Applies | `--dry-run` to preview |
| `orchestune skills uninstall` | Applies | `--dry-run` to preview |
| `orchestune replan` | Preview | `--apply` to apply (`--confirm-preview <token>` is also required) |
| `orchestune remediate` | Preview | `--apply` to apply (`--confirm-preview <token>` is also required) |
| `orchestune recover` | Preview | `--apply` to apply |
| `orchestune maintenance compact` | Preview | `--apply` to apply |
| `orchestune maintenance prune` | Preview | `--apply` to apply |
| `orchestune review retry` | Preview | `--apply` to apply |
| `orchestune review override` | Preview | `--apply` to apply |

- A preview shows the result without changing Git refs, GitHub, or the ledger. Dispatch preview also saves local results and creates a report directory and lock ([Dispatch & Integration §1](usage/dispatch-and-integration.md#1-running-the-dispatcher-orchestune-dispatch)).
- The `orchestune-dispatch` command takes the same options as `orchestune dispatch`.
- Only `skills` uses `--dry-run`. The commands that preview by default use `--apply` to make changes.
- A command not in this table has no option that switches between preview and apply.

Add `--apply` to mutating calls in existing Actions workflows and scripts. Remove the former `--no-apply` flag from preview calls. You can remove the legacy TOML `apply` key. The CLI flag determines whether to apply.

## Daily development flow

The flow for one Issue. For command details see [Claim, Workflow Gates, Completion & GC](usage/claim-and-complete.md) (`claim`, `complete`, `gc`).

```bash
orchestune agent claim <N>   # validate before starting (optional)
orchestune agent claim --apply <N>              # start and create the worktree
# implement, run local CI, open the PR and handle review in the worktree
orchestune agent complete --apply --issue <N> --pr <PR> --result done --reviewer <claude|codex|skip> --review-reply <session-dir>/review-reply.md
gh pr merge <PR> --merge --delete-branch   # merge from the primary checkout
orchestune gc          # inspect which reservations are released
orchestune gc --apply                     # release the reservations
```
