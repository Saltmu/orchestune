---
name: "orchestune"
description: "Single entry-point skill for a 'big rock' (large task): decompose it into subtasks, validate the dependency DAG, iterate with the user until approved, then hand off to orchestune-provision for Issue creation (and optionally orchestune-dispatch when explicitly requested)."
version: "1.0.0"
category: "Development"
input_schema:
  type: "object"
  properties: {}
output_schema:
  type: "object"
  properties: {}
---

# Orchestune Core Skill

Single user-facing entry point for large development tasks ("big rocks"): decompose
the work into subtasks, validate the dependency DAG via `orchestune-dag`, iterate
with the user until approved, and hand off to [orchestune-provision](../orchestune-provision/SKILL.md)
to file GitHub Issues. Provisioning is the default endpoint; hand off to
[orchestune-dispatch](../orchestune-dispatch/SKILL.md) only when the user explicitly
requests parallel dispatch.

For an already-provisioned parent Issue, do not use this initial-creation flow to
sync edited Issue text. Re-evaluate the unstarted decomposition, preview a
replacement generation with `orchestune replan --plan <path> --parent-issue <N>`,
and apply only its fresh `--confirm-preview` token.

> [!NOTE]
> **User-Facing Response Language**: Instructions are in English; write all
> user-facing plans, questions, and replies in the user's preferred language.

## Trigger Conditions

- Load when the user presents a large task for decomposition, roadmap planning,
  or EPIC Issue provisioning, or asks to bundle existing Issues under an EPIC.
- Drive `orchestune-dag` and `orchestune-provision` internally — never ask the
  user to invoke them separately.
- **Skip for small tasks**: decomposition and provisioning add overhead. If the
  task yields fewer than ~3 genuinely independent subtasks, say so and implement
  it directly instead.

## Prerequisites

- `uv run orchestune-dag` (or `orchestune-dag`) is installed.

## Decomposition Scratch Path

Create the draft in the Git-ignored directory
`.orchestune/tmp/decomposition-<issue-or-task>-<UTC timestamp>-<random>/` via:

```bash
orchestune agent scratch create decomposition <issue-or-task>
```

Before writing, ensure `.orchestune/tmp/` is ignored in the target repo's
`.gitignore` (`git check-ignore -q .orchestune/tmp/orchestune-probe`; the scratch
command checks this automatically). Use `decomposition-plan.md` inside that
session directory as `<plan-path>` across all DAG, provision, restore, and replan
commands. Never use a fixed repo-root `decomposition_plan.md` or `/tmp`.

## Workflow

### Stage 1: Analyze Task and Create Decomposition Plan

1. **Readiness pre-check**: Invoke [orchestune-readiness](../orchestune-readiness/SKILL.md)
   once before surveying or drafting (bypassed when `skip-readiness-check = true`
   in `orchestune.toml`; also run during replan if not yet run this session).
2. **Survey & decompose**: Inspect the codebase, identify target files
   (`footprint`) and classes/functions (`symbols`), and split the work into
   independent parallel subtasks or logically ordered steps.
3. **Shared-contract gate (greenfield)**: When multiple subtasks will touch a
   not-yet-existing shared extension point (registry, CLI wiring, public API
   index, dependency manifest):
   - Create a dedicated `shared-contract` / `integration-scaffold` subtask that
     owns and defines the shared interface/files.
   - Tag the owner and every participating subtask with the same
     `shared_contract: <slug>` (e.g., `format-registry`).
   - Prefer pure consumers: keep dependent footprints to their own adapter/tests
     so they only import the contract and never race on the shared file.
   - If multiple subtasks must *write* to the shared file, add direct
     `depends_on` edges between those writers (a shared parent alone still allows
     parallel races). Set `writes_shared_contract: true` only when the shared
     file name would not match `orchestune-dag`'s built-in category patterns.
4. **Write `<plan-path>`** using this YAML frontmatter schema:

   ```markdown
   ---
   title: "One-line summary of the 'big rock'"
   parent_issue_number: null  # or <number> when decomposing an existing Issue
   parent_issue_source: derived  # "adopted" for existing Issue, "derived" for new EPIC
   subtasks:
     - id: task-a
       description: "Implement feature XX"
       overview: "Detailed overview of feature XX."
       proposed_changes:
         - "Modify src/foo.py to add feature XX"
       acceptance_criteria:
         - "Must handle edge case YY"
         - "Must be tested"
       verification_plan:
         - "Run pytest tests/test_foo.py"
       footprint:
         - src/foo.py
       symbols:
         - foo.Foo
       depends_on: []
       priority: medium    # high, medium, low (default: medium)
       risk: false         # true if touching credentials or risky subprocesses
       execution_profile: null  # profile name; configure models in [execution_profiles.<profile>.<target>]
       shared_contract: null  # e.g. "format-registry" for shared greenfield extension points
       writes_shared_contract: false  # true only if footprint filename is not auto-detected
       issue_number: null  # populated by orchestune-provision
   ---

   # Decomposition Plan
   (Optional design background and rationale)
   ```

   `title` is required. When adopting an existing non-EPIC Issue as parent, set
   `parent_issue_number: <N>` and `parent_issue_source: adopted`, and pass
   `--parent-issue <N>` on the first `orchestune provision` run (preview and
   apply). Leave `parent_issue_number: null` and `parent_issue_source: derived`
   for a new EPIC. Parent normalization and `manifest-v1` syncing are handled by
   [orchestune-provision](../orchestune-provision/SKILL.md).

### Stage 1 Alternate Path: Bundle Existing Issues

1. Run readiness check and create the scratch directory (`<plan-path>`).
2. Generate the draft into an unused `<plan-path>`:

   ```bash
   orchestune provision --init-from-issues <N1,N2,...> --plan <plan-path>
   # With an existing Issue as parent:
   # orchestune provision --init-from-issues <N1,N2,...> --parent-issue <P> --plan <plan-path>
   ```

3. Read each Issue and inspect the codebase. Fill in `footprint`, `symbols`,
   `depends_on`, and `shared_contract` as needed while keeping
   `issue_source: adopted` and positive `issue_number` for existing Issues (use
   `issue_source: derived` for any newly added subtasks).
4. Proceed to Stage 2. In Stage 3, clearly show adopted Issue numbers, Footprint
   metadata to append, and dependencies before handing off to Stage 4.

### Stage 2: Validate DAG

Run `orchestune-dag` (never re-implement DAG validation manually):

```bash
uv run orchestune-dag --plan <plan-path>
```

- **Errors** (e.g., `DagCycleError`): revise `<plan-path>` and re-run until clean.
- **Warnings**: a single `Warnings:` block may mix types; triage each entry:
  - **Shared-contract warning**: unordered writers to the same `shared_contract`
    or same extension-point category/directory (registry, CLI wiring, public API
    index, manifest). Pure consumers are exempt; identical `docs/**/*.md` paths
    create an automatic `shared-document` conflict edge without adding
    `depends_on`. Fix by adding `depends_on` between writers, converting to a
    pure consumer, adding a missing `shared_contract` tag, or confirming the
    files are genuinely unrelated.
  - **Existence-verification warning** (missing `footprint` path or `symbols`):
    - *Creating for the first time*: no change needed. Note that brand-new
      `footprint` paths always warn, whereas `symbols` verification runs only
      when the footprint has at least one existing, parseable supported source
      file (`.py`, `.ts`/`.tsx`/`.js`, `.rs`, `.go`) and zero unparseable
      existing files; silence when skipped does not confirm symbol existence.
    - *Should already exist*: fix the typo or wrong path/name and re-run.
    - *Intended a different existing file*: likely a missed `footprint` entry
      (which hides collisions); add the real path and re-check
      `shared_contract`/`depends_on`.
  - **Cycle-resolution warning**: informational notice that a similarity cycle
    was auto-resolved; no plan change needed.
- Proceed to Stage 3 once all shared-contract and existence-verification warnings
  are triaged.

### Stage 3: Present Plan and Iterate with the User

1. Present the `orchestune-dag` summary (topological order, parallel leaf
   subtasks, conflict risks) to the user.
2. Ask for explicit approval. On feedback, update `<plan-path>` and return to
   **Stage 2** until approved.

### Stage 4: Provision Issues (Default) & Optional Dispatch

1. **Default — Provision**: Once approved, load and follow
   [orchestune-provision](../orchestune-provision/SKILL.md) with `<plan-path>` to
   create/adopt the parent and child Issues, apply Footprint metadata and labels,
   and sync the parent manifest.
2. **Conclude by default**: Report the provisioned parent and child Issues to the
   user and finish the task.
3. **Optional — Dispatch (explicit request only)**: Only if the user explicitly
   asks to dispatch/execute the provisioned tasks now, hand off to
   [orchestune-dispatch](../orchestune-dispatch/SKILL.md) with
   `--parent-issue <N>` (`orchestune-dispatch` reconstructs its graph from child
   Footprint YAML). If integration stops at the child review-evidence gate
   (`status:blocked-human-review`), report the per-child reasons and resume steps
   from `docs/en/usage/dispatch-and-integration.md` §2.5; never pass
   `--child-review-gate off` without explicit user approval.
