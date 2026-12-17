# Orchestune Decomposition Workflow (Stages 1–4)

Load this reference **only** when `orchestune agent route` returns `decompose_plan`
(un-decomposed large task or bundling existing Issues under an EPIC).

If the task yields fewer than roughly three genuinely independent subtasks,
implementing it directly is faster and cheaper — say so and delegate to the
repository's standard implementation workflow instead of decomposing.

For a parent Issue that already has a provisioned generation, do not use this
initial-creation flow merely to synchronize edited Issue text. Re-evaluate the
unstarted decomposition, then use `orchestune replan --plan <path> --parent-issue <N>`
to preview a replacement generation and apply only its fresh `--confirm-preview` token.

## Prerequisites

- The `uv run orchestune-dag` or `orchestune-dag` command must be installed.

## Decomposition Scratch Path

Create the draft in the repository-local, Git-ignored directory
`.orchestune/tmp/decomposition-<issue-or-task>-<UTC timestamp>-<random>/`
via `orchestune agent scratch create decomposition <issue-or-task>`, using
UTC `YYYYMMDDTHHMMSSZ` and a UUID or equivalent unpredictable `<random>` value.
Before creating that directory or draft, ensure `.orchestune/tmp/` is ignored in
`.gitignore` (or verified via `git check-ignore -q .orchestune/tmp/orchestune-probe`);
`orchestune agent scratch create` verifies this read-only check automatically and
guides the user if missing.

Use `decomposition-plan.md` inside that session directory and reuse its explicit
path (`<plan-path>`) for every DAG, provision, restore, and replan command.
Never use a fixed repository-root `decomposition_plan.md` or OS-global `/tmp`.

## Stage 1: Analyze Task and Create Decomposition Plan

1. **Pre-check repository readiness**: Before surveying footprint or drafting the plan,
   invoke the `orchestune-readiness` skill once. If `skip-readiness-check = true` is
   configured in `orchestune.toml`, the check is bypassed immediately.
2. Survey the target repository codebase and directory structure to understand the task.
3. Identify which modules and files need to be modified (`footprint`), and what classes
   or functions need to be created or modified (`symbols`).
4. Decompose the task into subtasks that can run in parallel independently, or that are
   logically sequenced.
5. **Shared-contract gate (greenfield decomposition)**: When the task targets a
   greenfield area (new package, plugin/adapter system, etc.), look for shared extension
   points that multiple subtasks will touch even if the file does not exist yet (e.g.,
   a registry, CLI wiring module, or dependency manifest):
   - Create a dedicated `shared-contract` / `integration-scaffold` subtask that owns
     those files and defines the contract.
   - Tag every participating subtask (including the owner) with the same
     `shared_contract: <id>` slug.
   - Prefer designing dependents as pure consumers whose `footprint` stays limited to
     their own adapter and tests; set `writes_shared_contract: true` only when a
     subtask writes to the shared file under a name not auto-detected by `orchestune-dag`'s
     category patterns.
   - If two or more subtasks must both write to the shared file, add an explicit
     `depends_on` edge between them so they do not race (sharing a parent alone still
     allows parallel races).
6. Create `<plan-path>` in the session scratch directory using YAML frontmatter:

   ```markdown
   ---
   title: "One-line summary of the 'big rock' itself"
   parent_issue_number: null  # or <number> if decomposing an existing issue
   parent_issue_source: derived  # "adopted" for existing issue, "derived" for new EPIC
   subtasks:
     - id: task-a
       description: "Implement feature XX"
       overview: "Detailed overview of what feature XX should do."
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
       shared_contract: null
       writes_shared_contract: false
       issue_number: null  # filled in by orchestune-provision
   ---

   # Decomposition Plan
   (Free text explaining the design approach or background)
   ```

   When decomposing an existing Issue, set `parent_issue_number: <number>` and
   `parent_issue_source: adopted` from the start, and pass `--parent-issue <number>` on
   the first `orchestune provision` run (user approval of the plan serves as confirmation).
   For greenfield tasks, leave `parent_issue_number: null` and `parent_issue_source: derived`.

### Stage 1 Alternate Path: Start from Existing Issues

1. Run readiness check and create `<plan-path>` via
   `orchestune agent scratch create decomposition <issue-or-task>`.
2. Generate the draft from existing open Issues (reads GitHub, writes a new local file):

   ```bash
   orchestune provision --init-from-issues <N1,N2,...> --plan <plan-path>
   # To adopt an existing Issue as parent:
   # orchestune provision --init-from-issues <N1,N2,...> --parent-issue <P> --plan <plan-path>
   ```

3. Read each Issue and inspect the codebase. Fill in `footprint`, `symbols`,
   `depends_on`, and `shared_contract` while keeping `issue_source: adopted` and
   the positive `issue_number` for each existing Issue.
4. Continue to Stage 2 for DAG validation.

## Stage 2: Validate DAG

Delegate consistency validation of `<plan-path>` to `orchestune-dag`:

```bash
uv run orchestune-dag --plan <plan-path>
```

- Fix any validation errors (such as `DagCycleError`) and re-run until clean.
- Triage every warning in `Warnings:` by type:
  - **Shared-contract warning**: Unordered writers to the same shared extension point.
    Add a `depends_on` edge, turn a writer into a pure consumer, add a missing
    `shared_contract` tag, or confirm paths are unrelated.
  - **Existence-verification warning**: Missing `footprint` paths or `symbols`.
    Distinguish newly created paths/symbols from typos or missing footprint declarations.
    Brand-new `footprint` paths always warn, whereas `symbols` verification runs only
    when the footprint includes at least one existing, parseable supported source file
    (`.py`, `.ts`/`.tsx`/`.js`, `.rs`, `.go`) and zero unparseable existing files;
    silence when skipped does not confirm symbol existence.
  - **Cycle-resolution warning**: Informational notice that a similarity cycle was
    automatically resolved; does not block Stage 3.

## Stage 3: Present Plan and Iterate with the User

1. Present the validated plan (topological order, parallel leaves, conflict risks,
   adopted Issues if any) to the user.
2. When using the GitHub connector backend (no `gh` CLI), follow the v2 envelope
   workflow in [orchestune-provision](../../orchestune-provision/SKILL.md):
   offline `--connector-preview-json` emits `draft_preview` (no digest, not
   approvable). Pass a complete `preview`-bound `--observation-json` to emit
   `kind: "preview"`, retain `approval_digest` independently from the plan
   file, and present the **approval scope** explicitly:
   - Target repository (`repo`)
   - Parent Issue (`scope.parent.issue_number` / `scope.parent.source` / `scope.parent.title`)
   - Plan digest (`approval_digest`)
   - Subtasks, dependency edges, capability contract, and observed capabilities
3. Wait for explicit user approval before any provisioning or dispatch. No GitHub writes
   are permitted before approval. Freeze into `approved_plan` with `--approved
   --expected-digest <digest>` and complete observation. If the user gives
   feedback, revise `<plan-path>` and return to Stage 2.
4. **Re-approval conditions (fail-closed)**: Any change to the following invalidates
   prior approval (`approval_digest_mismatch`) and requires returning to Stage 3 for
   fresh approval before writing:
   - Target repository (`repo` vs observation `repo`)
   - Parent Issue target or provenance (`parent_issue_number`, `parent_issue_source`, title)
   - Plan contents (subtask IDs, descriptions, bodies, labels, footprints, `depends_on`, array order, or template hash)
   - External modification of the parent Issue body/title/labels/manifest detected before writing
   - Missing required capabilities, incomplete/failed observation, or `parent_only_subtask:*`

## Stage 4: Provision Issues (Default) & Optional Dispatch

1. **Default — Provision**: Once approved, load and follow the `orchestune-provision` skill
   with `<plan-path>` to create/adopt the parent and child Issues, apply Footprint metadata
   and labels, and sync the parent manifest.
2. **Conclude by default**: Report the provisioned parent and child Issues to the user
   and finish the task (also honored when `--provision-only` / "stop after filing issues"
   is specified).
3. **Optional — Dispatch (explicit request only)**: Only if the user explicitly asks to
   dispatch/execute the provisioned tasks now (e.g., `--parallel`), hand off to the
   `orchestune-dispatch` skill with `--parent-issue <N>` (`orchestune-dispatch` reconstructs
   its graph from child Footprint YAML). If integration stops at the child review-evidence
   gate (`status:blocked-human-review`), report per-child reasons and resume steps from
   `docs/en/usage/dispatch-and-integration.md` §2.5; never pass `--child-review-gate off`
   without explicit user approval.
