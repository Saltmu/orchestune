# Planning, Provisioning & DAG Validation

[English](planning-and-provision.md) | [日本語](../../ja/usage/planning-and-provision.md)

Detailed reference for decomposition plans, `orchestune provision`, `orchestune-dag`, `orchestune replan`, and `orchestune remediate`. Back to [Usage & Command Reference](../usage.md).

---

## 1. Task Decomposition Plan Specification

To split a main development task (a "big rock") into parallelizable subtasks, create a unique Git-ignored path such as `.orchestune/tmp/decomposition-my-task-20260922T120000Z-550e8400/decomposition-plan.md`. The session directory format is `<artifact>-<issue-or-task>-<UTC timestamp>-<random>`; use a UUID or equivalent random value and pass the resulting path explicitly with `--plan`. The CLI's legacy `decomposition_plan.md` default remains available for backward compatibility, but agents must not create fixed-name drafts in the repository root or OS-global `/tmp`.
This file consists of a YAML frontmatter section at the top for metadata and a markdown body below for descriptions.

### Example Format

```markdown
---
title: "One-line summary of the 'big rock' itself"
parent_issue_number: null  # filled in by `orchestune provision` once the parent issue exists (or pre-set if decomposing an existing issue)
parent_issue_source: derived  # "adopted" when adopting an existing issue, "derived" when creating a new EPIC
subtasks:
  - id: setup-database
    description: "Initialize DB schemas and connection pool"
    priority: high
    footprint:
      - src/db/connection.py
    symbols:
      - db.get_connection
    depends_on: []
    overview: "Provide the DB connection layer used across the app."
    acceptance_criteria:
      - "Connection pool initialization test passes"
    proposed_changes:
      - "Add get_connection to src/db/connection.py"
    verification_plan:
      - "uv run pytest tests/test_connection.py"
    shared_contract: db-connection
    writes_shared_contract: true
    issue_number: null  # filled in by `orchestune provision` once this subtask's issue exists

  - id: user-auth
    description: "Implement user authentication endpoints"
    footprint:
      - src/auth/routes.py
    symbols:
      - auth.login_user
    depends_on: [setup-database]
    shared_contract: db-connection
    issue_number: null
---
# Decomposition Plan Description
This plan outlines the steps required to build...
```

### Frontmatter Schema

The top level supports the following fields:

- **`title`** (string, required): A one-line summary of the "big rock" as a whole. `orchestune provision` (see below) uses it to create the parent issue (`[EPIC] <title>`).
- **`parent_issue_number`** (integer or `null`, optional, defaults to `null`): The parent issue's number. When decomposing an existing issue, set this to that issue's number. Otherwise, `orchestune provision` writes it back after creating (or reusing) the parent issue.
- **`parent_issue_source`** (string, optional, defaults to `derived`): Provenance of the parent issue: either `adopted` (adopted a pre-existing issue as parent) or `derived` (created/resolved from the plan's `title`). When `adopted`, title matching is bypassed and the issue is verified and reused based on the issue number and parent marker. Note that frontmatter adoption alone only reuses issues that are already in Orchestune EPIC format; adopting a plain issue for the first time requires `--parent-issue <number>`.
- **`subtasks`** (list of subtasks, required): Each item supports the following fields.

Each subtask item supports the following fields:

* **`id`** (string, required): A unique identifier for the subtask. Used for branch names and issue titles. It must be a string: YAML numbers, booleans, dates, nulls, and lists (e.g. `id: 123`, `id:`, `id: []`) are rejected with an error. Quote the value (`id: "123"`) if you need a numeric-looking ID.
* **`description`** (string, optional, defaults to `""`): A short description of what the task does. Used as input for risk detection.
* **`footprint`** (list of paths, optional, defaults to `[]`): Relative file paths (from the repository root) that this subtask is expected to create, modify, or delete.
* **`symbols`** (list of strings, optional, defaults to `[]`): Function or class names that this subtask will define or modify.
* **`depends_on`** (list of strings, optional, defaults to `[]`): Subtask IDs that must be completed before this subtask can begin. Pass an empty array `[]` if there are no dependencies (omitting the field means the same).
* **`priority`** (string, optional, defaults to `medium`): Subtask priority, one of `high` / `medium` / `low`. Any other value is not an error and is treated as `medium`. Affects the dispatch selection score.
* **`overview`** (string, optional, defaults to `""`): A longer description than `description`, copied into the "Overview" section of the created issue.
* **`acceptance_criteria`** (list of strings, optional, defaults to `[]`): Checklist items copied into the "Acceptance Criteria" section of the created issue.
* **`proposed_changes`** (list of strings, optional, defaults to `[]`): Items copied into the "Proposed Changes" section of the created issue.
* **`verification_plan`** (list of strings, optional, defaults to `[]`): Steps copied into the "Verification Plan" section of the created issue.
* **`risk`** (boolean, optional, defaults to `false`): Setting `true` explicitly flags the subtask as risky regardless of automatic detection (adding `explicit` to its risk reasons). Setting `false` does not disable automatic path/keyword based detection.
* **`shared_contract`** (string, optional, no default): A tag identifying a shared extension point such as a registry or CLI wiring. `orchestune-dag` only compares subtasks judged to actually **write** to the shared file; pure consumers (subtasks that merely `depends_on` the contract and only read/import it) are excluded. Writer pairs become exclusions in the Conflict Graph. Pairs that are also not ordered in the Precedence DAG (neither is reachable from the other) and are not already protected by a `shared-contract` exclusion for the same contract produce a warning that the precedence is unspecified and that the owner / ordering need to be confirmed. Exclusion and ordering are separate facts, and an exclusion edge never generates `depends_on`.
* **`writes_shared_contract`** (boolean, optional, defaults to `false`): Declares that this subtask writes to the `shared_contract` file. Writer status is first auto-detected by matching `footprint` paths against these filename categories:
    * `registry`: filenames containing `registry` / `registration` / `registrar` (e.g. `src/format_registry.py`)
    * `cli-wiring`: `cli.*` / `__main__.*` / `main.*`
    * `public-api`: `__init__.py` / `index.ts` / `index.js` / `index.tsx` / `index.jsx`
    * Shared documents: declaring a `.md` file under the repository-root `docs/` in `footprint` also makes the subtask a writer. A consumer that only reads the document and does not list it in `footprint` is not a writer. `dag_ignore_patterns` does not undo this classification.
    * `dependency-manifest`: `pyproject.toml` / `package.json` / `poetry.lock` / `uv.lock` / `package-lock.json` / `yarn.lock` / `pnpm-lock.yaml` / `Cargo.toml` / `go.mod`

    Auto-detection does not apply to custom filenames outside those categories (e.g. `src/db/connection.py`, `src/custom_hook.py`), so for those you **must set `writes_shared_contract: true`**. Omitting it makes both subtasks count as consumers even when they share the same `shared_contract` tag, and no warning is emitted at all.
* **`execution_profile`** (string or `null`, optional, defaults to `null`): An abstract execution profile name for the agent executing this subtask (e.g. `fast-code`, `complex-code`, `deep-reasoning`). Must be up to 32 characters consisting of lowercase alphanumeric characters, hyphens, and underscores.
* **`issue_number`** (integer or `null`, optional, defaults to `null`): This subtask's issue number. **Do not set this by hand** — `orchestune provision` writes it back after creating (or reusing) this subtask's issue. If it is already set, `orchestune provision` reuses that issue instead of creating a new one.

`model_tier` is retired and is not a supported plan field. Remove it from existing plans and migrate its model choices to target-specific execution profiles; see [Migrating retired model tiers](dispatch-and-integration.md#migrating-retired-model-tiers).

### Plan Lifecycle and Parent Issue Persistence (Option b)

`decomposition_plan.md` acts as a local draft/working file during the drafting, DAG validation, and user review stages (Stages 1–3).
When `orchestune provision` (Stage 4) runs, the parent (EPIC) issue is created or adopted. After all subtasks have been created or reused, the plan is projected to manifest format (`plan_format: manifest-v1`) and synchronized in a single step into the parent issue body within an `<!-- orchestune:decomposition-plan -->` block. Prose and footprints are omitted from provisioned subtasks in the manifest to ensure the parent stays well within GitHub's 65,536-character limit. Preflight verification ensures the projected body fits before any issues are created or mutated. Older parent issues containing full plans are automatically migrated to this manifest format on subsequent `provision`, `replan`, or `remediation` writes.

- **Parent Issue Persistence and Child Issue Source of Truth**:
  Even if an AI agent's disposable worktree is removed and the local `decomposition_plan.md` is lost, the plan structure is retained in the parent issue body on GitHub. For provisioned subtasks, however, the child issue body is the canonical source of truth for prose (`overview`, `proposed_changes`, `acceptance_criteria`, `verification_plan`) and Footprint metadata (`footprint`, `symbols`).
- **Safe Recovery from Lost Plan Files**: Omit `--apply` to validate the parent and child Issues and show the destination without writing the plan.
  1. Run `orchestune provision --restore-plan <parent_number> --apply` (and optionally `--plan <output_path>` or `--template <template_path>`) to reconstruct `decomposition_plan.md`. For provisioned entries, prose and footprints are restored directly from child issue bodies (never falling back to stale prose in the parent), while unprovisioned entries retain parent plan values. Because the restored local plan contains all subtasks inline, any `plan_format: manifest-v1` from a manifest parent is dropped.
  2. The parent plan structure and child bodies/metadata (`id`, `description`, `depends_on`, shared metadata, etc.) are strictly reconciled; any mismatch or missing child issue results in a fail-closed rejection.
  3. Before writing the output file, the parent and fetched child issues are re-read; if any concurrent modification is detected, restoration aborts without modifying the output file (no distributed transaction is formed; full concurrent point-in-time snapshot consistency is not guaranteed). Existing output files are atomically replaced via a temporary file and are never corrupted on failure.
  4. If a child issue body does not conform to the template structure (for example, an existing issue adopted as a repair task), manually format the child issue body to match the template structure and retry. Note that during `orchestune provision`, preflight validation (`validate_reversible_subtask`) rejects empty items, trailing whitespace, embedded newlines, and reserved placeholder items like '特になし', ensuring that non-reversible plans cannot be provisioned.
  5. If re-running `orchestune provision` after restoring the plan file, specify `--parent-issue <parent_number>` and first run without `--apply` to preview and confirm that existing child issues will be reused.
- **A Stale Local Plan Never Overwrites the Parent Plan**: when the parent plan has a subtask with an `issue_number` whose `id` is missing from the local plan (for example, a task added to the parent plan directly), `orchestune provision` stops with exit code 3 before creating any child issue and leaves the parent issue body untouched. Restore the plan with `orchestune provision --restore-plan <parent_number> --apply` and rerun. Parent plan entries without an `issue_number` do not trigger this stop.
- **Concurrent Big Rocks**:
  To manage multiple big rocks in parallel, specify separate plan paths (e.g. `orchestune provision --plan plans/rock-a.md`) or manage them in isolated worktrees. Since each big rock's plan is persisted directly in its corresponding parent issue body, they remain cleanly separated and never conflict.
- **`orchestune-dispatch` Does Not Read Plan Files**:
  `orchestune-dispatch` reconstructs the Precedence DAG and Conflict Graph exclusively from the Footprint YAML blocks embedded within the child GitHub Issue bodies (`subtask_id`, `depends_on`, `footprint`, `symbols`, `shared_contract`, `writes_shared_contract`, etc.). It never reads `decomposition_plan.md`. Therefore, dispatching, parallel execution, self-healing, and merge integration remain completely intact even if the local plan file is absent.

> [!NOTE]
> `id` is the only required field. Parsing fails with an error if `id` is missing or blank.
> Every other field may be omitted and falls back to the default above. However, omitting `description` or `footprint`
> makes the parser emit a warning log, because risk detection and footprint conflict detection lose accuracy — specifying both is recommended in practice.

> [!NOTE]
> `orchestune provision`'s issue-number write-back (`parent_issue_number` and each subtask's `issue_number`) assumes **standard block-style YAML** for the `subtasks:` list, as shown in the format example above — each subtask spelled out across multiple `- key: value` lines with unquoted, bare-identifier keys. Single-line flow-style mappings (`- {id: task-a, ...}`) are also supported, but non-standard forms — a flow mapping split across multiple physical lines, or quoted keys (`"id": task-a`) — are not guaranteed to work. Write approved plans using the standard forms shown above.

---

## 2. Provisioning Issues (orchestune provision)

Files GitHub Issues from an approved `decomposition_plan.md`: `title` becomes the parent issue, and each subtask becomes a child issue (sub-issue). Issue bodies are rendered from `.github/issue_template.md`'s placeholder rules, subtasks are filed in `depends_on` topological order, and the native parent/blocked-by relationships are set via `--parent`/`--blocked-by`-equivalent operations. Every resolved issue number is written back into `decomposition_plan.md`'s frontmatter (`parent_issue_number`, each subtask's `issue_number`) as soon as it is known, and after all subtask numbers are confirmed, the plan is projected to a lightweight manifest (`plan_format: manifest-v1`) and synchronized into the parent issue's `<!-- orchestune:decomposition-plan -->` body block in a single final step. This makes the command **idempotent** (a subtask that already has an issue is never recreated) and **resumable after a partial failure** (if subtask N fails, re-running does not duplicate subtasks 1..N-1).

```bash
# Preview only (nothing is written to GitHub; prints the generated body/labels)
orchestune provision --plan decomposition_plan.md

# Actually file the issues
orchestune provision --apply --plan decomposition_plan.md
```

### Major Options

| Option | Default | Description |
| :--- | :--- | :--- |
| `--plan <path>` | `decomposition_plan.md` | Path to the decomposition plan to provision from. |
| `--template <path>` | `.github/issue_template.md` | Path to the issue body template. |
| `--apply` | `False` | Choose whether to actually create issues on GitHub and write back numbers, or just preview them (dry-run). |
| `--parent-issue <number>` | none | Attach subtasks to this existing issue as their EPIC parent, instead of creating/reusing one derived from `title`. See "Attaching to a pre-existing EPIC issue" below. |

### Attaching to a pre-existing EPIC issue (`--parent-issue`)

If the parent issue already has the Orchestune EPIC format (title starting with `[EPIC] ` and the parent marker embedded in the body), specifying `parent_issue_number: <number>` and `parent_issue_source: adopted` in the plan frontmatter is sufficient. If the existing issue is not yet an Orchestune EPIC, the first provision run requires `--parent-issue <number>` on the command line (including in preview):

```bash
orchestune provision --apply --plan decomposition_plan.md --parent-issue 123
```

When `--parent-issue` is passed, the target issue is normalized in place if it doesn't already look like an Orchestune EPIC — its existing content is preserved, and the `[EPIC] ` prefix / parent marker are added as needed. No title match against the `title` frontmatter field is required.

Running with `--parent-issue` automatically persists `parent_issue_source: adopted` into `decomposition_plan.md`'s frontmatter. **Subsequent `orchestune provision` runs therefore no longer require `--parent-issue` to be passed again**; they will automatically reuse the adopted parent and existing child issues. If an adopted parent issue does not exist, provisioning halts with an error instead of silently creating a duplicate parent.

> [!NOTE]
> When running `orchestune-dispatch`, pass `-p <number>` (or `--parent-issue <number>`) to target a specific parent, `--parents <n1,n2,...>` for an explicit queue, or omit both outside `parent/issue-<N>` branches to use automatic EPIC queue mode.

### Provisioning Rules

* **Labels**: `orchestune provision` adds the `orchestune:epic` label to newly created or adopted parent EPIC issues so `orchestune dispatch`'s automatic EPIC queue can discover open EPICs with a single label query. For child subtasks, it sets `status:queued` if `depends_on` is empty or every dependency is already `status:done` (otherwise `status:blocked`), `priority:high`/`medium`/`low` from `priority`, and `risk:flagged` when `risk: true`.
* **Automatic EPIC queue ordering (`blocked_by` & `priority:*`)**: When running `orchestune dispatch` in automatic EPIC queue mode, open EPICs are sorted by `priority:high` > `priority:medium` > `priority:low` (defaulting to `medium` when omitted) and then ascending issue number, while any EPIC with an open `blocked_by` dependency or a hold label (`status:blocked-human-review`, `status:external-lock`, `status:manual-merge-required`) is skipped until resolved.
* **Idempotency check order**: (1) reuse the subtask's `issue_number` if already set; (2) otherwise search the parent's existing child issues for one whose body embeds a matching `subtask_id` in its Footprint YAML block, and reuse it if found; (3) only create a new issue if neither matches.
* Requires the `gh` CLI to be installed and authenticated (`orchestune doctor --fix` verifies this and creates missing labels beforehand). When `gh` is unavailable, use the connector-driven workflow below (see also the [orchestune-provision skill](../../../skills/orchestune-provision/SKILL.md)).

### Connector-Driven Provisioning Without `gh` (Envelope v2 / Derived Parent & Subtasks Only)

When running from a host environment that provides a GitHub connector without `gh` CLI authentication, **do not** store tokens/credentials or fall back to ad-hoc manual filing. Use the three mutually exclusive `schema_version: 2` read-only JSON commands (none can be combined with `--apply`, `--restore-plan`, or `--init-from-issues`). For existing-parent (`--parent-issue <N>` / `parent_issue_source: adopted`) plans, pass a complete v2 `ObservationEnvelope` via `--observation-json`. Adopted child plans remain `gh` CLI only. Removed flags (`--observed-repo`, `--capability`, `--observation-incomplete`), legacy plan v1, and unversioned observation JSON are rejected at runtime.

1. **Routing observation (`orchestune agent route`)**: Pass `--backend connector` (or `--backend auto`) and `--connector-observation <path>` pointing to a `schema_version: 1` JSON file. Unknown or decision/credential keys are rejected, and incomplete observations or repo/issue mismatches stop fail-closed.
2. **Preview & approval (`--connector-preview-json`)**:
   - **Offline draft preview** (no `--observation-json`): emits `kind: "draft_preview"` with no `approval_digest` and no executable actions. Do not proceed to approval from a draft.
   - **Approvable preview** (`--observation-json <obs-json>`, `binding.mode: "preview"`): emits `kind: "preview"` with `approval_digest` and `scope`. Invalid or incomplete observations return `kind: "blocked"` (exit `1`) and never fall back to `draft_preview`.

```bash
orchestune provision --connector-preview-json --plan <plan-path> --repo <owner/repo> \
  --observation-json <obs-json> [--template <template-path>]
```

   Retain the `approval_digest` shown at explicit approval **independently** from the plan file, then freeze into `kind: "approved_plan"` (`<plan-json>`) with `--approved --expected-digest <approval_digest>` and the complete observation:

```bash
orchestune provision --connector-preview-json --plan <plan-path> --repo <owner/repo> \
  --observation-json <obs-json> --approved --expected-digest <approval_digest> \
  [--template <template-path>]
```

3. **Reconcile & execute one action at a time (`--connector-reconcile-json`)**: Emit `status: "complete"` in `ObservationEnvelope` (`binding: {"mode": "approved", "approval_digest": "<digest>"}`) only after all pages are fetched, known Issue numbers are checked individually, and candidate searches/identifications finish. Re-observe live state before and after every write.

```bash
orchestune provision --connector-reconcile-json \
  --plan-json <plan-json> --observation-json <obs-json> \
  --expected-digest <approval_digest>
```

   - `status: "ready"`: execute only `next_action.kind`, re-observe live state, and repeat.
   - `status: "complete"`: proceed to final verification.
   - `status: "stopped"` (`next_action: null`, exit `1`): stop immediately and report `stop_reasons`. If `approval_digest` is lost, re-observe, re-preview, and re-approve; never recreate Issues with unknown creation outcomes. If a new parent creation response is lost, stop without auto-adopting or recreating, re-observe, and re-approve. Existing manifests with unknown keys must be migrated to the supported format before re-observation and re-approval.
4. **Final verification (`--connector-verify-json`)**:

```bash
orchestune provision --connector-verify-json \
  --plan-json <plan-json> --observation-json <obs-json> \
  --expected-digest <approval_digest>
```

   - `complete` (exit `0`): parent body preserved, manifest synced, and all native links verified.
   - `degraded` (exit `0`): all Issues and manifest synced, while optional native links (`sub_issue:write` / `blocked_by:write`) are **unsupported** by the connector (`gaps.unsupported_sub_issues`, `gaps.unsupported_blocked_by`).
   - `incomplete` (exit `1`): unfinished or failed validation (including `relationship_write_failed` / `gaps.failed_relationships`); inspect `issues`, `gaps`, and `resume_point`.

> **Guarantee scope**: Envelope validation guarantees structural/internal consistency and detection of external edits visible in the received observation against a trusted independent approval record. It does not guarantee against forged complete observations, truncated/deleted histories, altered approval records, post-observation races, or strict exactly-once writes.

---

## 3. DAG Validation (`orchestune dag`)

Builds a Precedence DAG from explicit `depends_on` declarations, validates that it is acyclic, and separately displays the symmetric Conflict Graph inferred from `footprint`, `symbols`, and shared-contract metadata.
While AI agents normally run this check automatically, you can also run it manually:

```bash
# Using the core CLI command
orchestune-dag --plan decomposition_plan.md

# Or using the wrapper command
orchestune dag --plan decomposition_plan.md
```

### Major Options

| Option | Default | Description |
| :--- | :--- | :--- |
| `--threshold <float>` | - | Similarity-conflict threshold in `[0, 1]`. When omitted, falls back to the `dag_similarity_threshold` config-file setting (see below) if set, otherwise to `0.2` (`orchestune.dag.similarity.DEFAULT_SIMILARITY_THRESHOLD`). Values outside `[0, 1]` (including `nan`/`inf`) are rejected with an error. |

### Configuration File Options

Like `orchestune-dispatch` (§4), `orchestune-dag` also reads `orchestune.toml` / `pyproject.toml`'s `[tool.orchestune]` table (same discovery order: `orchestune.toml` first, then `pyproject.toml`).

| Setting | Default | Description |
| :--- | :--- | :--- |
| `dag_ignore_patterns` (or `dag-ignore-patterns`) | `[]` | List of regex strings matched only against `footprint` paths; `symbols` always remain in the similarity-scoring input. A matching path is excluded, in addition to the built-in ignore list (`pyproject.toml`, `poetry.lock`, `uv.lock`, `logging.py`, `logger.py`, `config.py`, `settings.py`), from similarity Conflict Edge scoring, heuristic shared-contract-hotspot conflicts, and automatic `shared-document` conflict detection. A pair can still conflict through another unignored path or a shared `symbols` entry. Explicit `shared_contract` writer conflicts and the independent writer warning are unaffected. The Precedence DAG contains only explicit `depends_on` edges, so this setting cannot affect `DagCycleError`. Empty strings are rejected because they match every path. |
| `dag_hotspot_patterns` (or `dag-hotspot-patterns`) | `[]` | List of regex strings defining additional repository-specific shared-contract hotspot paths (for example, `'(^|/)mod\.rs$'` or `'(^|/)routes\.rb$'`). Matching paths are classified under the `custom` hotspot category in addition to the built-in categories (`registry`, `cli-wiring`, `public-api`, `dependency-manifest`). Invalid regexes, non-lists, or empty strings are rejected with `ConfigError`. |
| `dag_hotspot_ignore_patterns` (or `dag-hotspot-ignore-patterns`) | `[]` | List of regex strings excluding matching paths from built-in/custom hotspot categorization and the shared-document writer heuristic. Unlike `dag_ignore_patterns`, this only affects shared-contract hotspot detection and leaves similarity scoring unchanged. Invalid regexes, non-lists, or empty strings are rejected with `ConfigError`. |
| `dag_similarity_threshold` (or `dag-similarity-threshold`) | `0.2` | Persisted fallback for `--threshold` (see above), a float in `[0, 1]`. Also read by `orchestune provision`'s own Conflict Graph computation from the same config file, so a threshold tuned here isn't silently ignored there. Note: both `orchestune-dag` and `orchestune provision` resolve the repository root via the shared `resolve_repo_root()` helper, which walks up to the enclosing Git repository — so even when `--plan` points to a file nested below the repository root, both tools locate the same repository-root config consistently. |

#### Example Config (`orchestune.toml`)

```toml
dag_ignore_patterns = ['(^|/)package\.json$', '(^|/)generated/']
dag_similarity_threshold = 0.35
```

> [!WARNING]
> `dag_ignore_patterns` entries are regular expressions read from TOML, not literal path fragments. Prefer TOML **literal strings** (single quotes, `'...'`) as shown above: backslashes are taken verbatim, so `\.` is written exactly as the regex intends.
> If you use a TOML **basic string** (double quotes, `"..."`) instead, the backslash is *also* a TOML escape character, so every regex backslash needs its own escape — a regex `\.` must be written `"\\."`. `"(^|/)package\\.json$"` (basic string) and `'(^|/)package\.json$'` (literal string) compile to the exact same regular expression. A bare `"\."` inside a basic string is rejected by the TOML parser as an invalid escape sequence, not merely as "the wrong regex".

### Key Checks & Warnings
One run can show the shared-contract heading and the missing footprint / symbols heading at once. A heading is omitted when that group is empty. Warnings outside those two groups are printed under 「その他」. `--json` keeps a single `warnings` array, contract warnings followed by existence warnings, and does not add heading fields.
* **`DagCycleError`**: Raised if there is a circular dependency within `depends_on`.
* **Conflict edges**: Similarity across `footprint` / `symbols`, shared-contract writer detection, and exact normalized-path matches of `.md` documents under the repository-root `docs/` (`reason=shared-document`, `resources` = the shared document paths) produce symmetric exclusions independent of priority or ID. Different documents (another file in the same directory, or the other language's file) are not exclusive from document detection alone: to keep a contract from being edited concurrently, declare the same `shared_contract` as an explicit writer, and add `depends_on` if ordering is also required. Document conflicts never generate `depends_on` and do not change the similarity threshold. Text output lists dependency and conflict edges in one `Edges` table, told apart by its `Kind` column (`dependency` or `conflict`; a conflict's `From`/`To` pair is unordered); `--json` separates `precedence_edges` from `conflict_edges` (the compatibility `edges` key contains precedence only).
* **Shared-contract writer warning**: A non-blocking warning accompanies the Conflict Edge when writers are not ordered in the Precedence DAG.
* **Existence Verification (`footprint`/`symbols`)**: Warns when a declared `footprint` path or `symbols` entry cannot be confirmed to exist in the current codebase (e.g. `<subtask-id>: footprintに実在しないパスがあります` / `<subtask-id>: symbolsが実コードベースに見つかりません`). This is not necessarily an error — a `footprint` path about to be created for the first time is always reported this way, but a not-yet-existing `symbols` entry is only reported when verification actually ran, which requires an existing, successfully-parsed supported source file (Python `.py`, TypeScript/JavaScript `.ts`/`.tsx`/`.js`, Rust `.rs`, or Go `.go`) in the footprint *and* no unparseable existing file anywhere in it (even one file with a syntax/encoding error means verification is silently skipped for the whole subtask). When verification didn't run, no `symbols` warning appears at all — that silence does not mean the symbol was confirmed. See the [`orchestune` skill](../../../skills/orchestune/SKILL.md)'s Stage 2 for the full triage guidance (typo/wrong path vs. a missed `footprint` declaration).
* **Risk Flags**: Flags are set if potential security risks (credentials, subprocesses) are detected.

---

## 4. Replacing an unstarted decomposition generation (`orchestune replan`)

`orchestune provision` is for the initial creation of a plan's Issues. When a
parent Issue's requirements remain valid but its unstarted decomposition is
stale, use `orchestune replan` to replace that generation while retaining the
old Issues as history. Preview is always read-only:

```bash
orchestune replan --plan decomposition_plan.md --parent-issue 123
```

The preview lists `create`/`reuse` targets for the new generation and
`retire`, `manual-review`, `conflict`, or `no-op` targets for the old one, and
prints a snapshot-bound token. Apply only the exact fresh token:

```bash
orchestune replan --plan decomposition_plan.md --parent-issue 123 \
  --apply --confirm-preview replan-preview-v1:sha256:<token>
```

An in-progress, done, closed, conflicting, or merged-result Issue is never
automatically replaced. Apply verifies before its first write that the parent
Issue body carrying the new plan stays within GitHub's 65,536 character body
limit, and stops with exit code `3` without creating Issues, changing
relationships, or retiring the old generation when it would not. A partial
failure requires a new preview and token;
re-running a completed replacement makes no GitHub mutations. Exit codes are
`0` (safe preview/success), `2` (configuration), `3` (missing or invalid
approval), `4` (partial application), `5` (already-active no-op), and `6`
(preview contains conflicts or manual-review targets).

---

## 5. Add parent-scope repair tasks with remediate

`remediate` adds review follow-ups and integration bugs needed to complete an existing EPIC.
It preserves completed and active children. Use `replan` to replace an unstarted decomposition generation;
handle new requirements by editing the parent or opening a separate EPIC.

Create a Markdown spec with YAML frontmatter. Omit `issue_number` to create an Issue, or set it to register an existing follow-up or bug.
Use `review-followup` or `integration-bug` for `kind`. Each `parent_acceptance` must match a parent checklist item or an existing subtask's acceptance criterion.
Origins must resolve to this parent's children, parent-branch PRs, or their comments.

```yaml
---
parent_issue_number: 693
subtasks:
  - id: repair-validation
    description: Repair validation found in integration review
    kind: review-followup
    # issue_number: 806  # Register an existing follow-up or integration bug
    footprint: [src/validation.py]
    depends_on: [existing-subtask-id]
    parent_acceptance: [Exact parent acceptance text]
    origins: ['#805']
    reason: Required to complete the parent validation requirement
---
```

```bash
orchestune remediate --spec remediation.md
orchestune remediate --spec remediation.md --apply --confirm-preview <displayed-token>
```

Inspect the evidence, Footprint changes, and dependencies in preview. Existing titles and text outside the Footprint are preserved, with repair evidence appended.
Follow-ups from #1277, including a depends_on-only Footprint or a `blocked-by #N` body reference, can be registered by supplying complete metadata and resolvable dependencies in the spec.
Created numbers are written back to the spec. Apply appends parent plan entries, marks an open final PR pending, and posts one parent audit per revision.
It does not start Dispatcher; the next `orchestune dispatch -p 693 --apply` cycle evaluates dependencies and conflicts.

Exit 3 means a stale confirmation token, with no writes. Exit 4 means partial registration or concurrent changes.
Keep the children, preview the same spec again, inspect `resume` and its remaining stages, then apply with the new token.
If a registered child's Footprint or other task metadata has changed, registration stops for manual review and preserves the running claim and edited metadata.
If number writeback failed immediately after creation, parent metadata and subtask_id identify the existing child.
A Forge without parent-metadata search may not rediscover a child interrupted before native linking. Check created Issues and put the existing number in the spec to avoid duplicates.
Exit 5 means all tasks are registered; 6 rejects parent/existing Issue state; 7 requires scope review; 2 means invalid input.
A closed parent or an already merged current parent branch is never implicitly reopened.

Apply re-fetches the parent immediately before writing, checks the plan block fingerprint, preserves text outside that block including Human Notes, and verifies readback.
GitHub's Issue body API has no compare-and-swap: a race between the final check and write cannot be fully prevented.
Serialize registration, provision, replan, and manual body edits for the same parent. Issue text passes through the existing Forge model's newline normalization.

### Cloud launch recovery

Ordinary `cloud-routine` and `codex-cloud` worker launches persist an
`orchestune:launch-attempt` JSON block in the task Issue before dispatch.
The journal is independent of the parent Issue's quota timestamps:

| Phase at interruption | Recovery |
|---|---|
| No journal | No provider call was authorized; start a new attempt. |
| `prepared` | The provider has not been called; resume the same attempt ID. |
| `unknown` | The call may have succeeded. Look up the exact attempt if supported; otherwise hold for human review. Never replay it as a queued task. |
| `launched` | The handle is durable. Restore the same ID, phase, start time, branch and handle even without a PR or local state. |

The built-in cloud providers do not currently offer attempt-ID lookup or
idempotent launch through these adapters. Normal Routine worker POSTs therefore
run once, without transport retries. A failure after the provider boundary keeps
the worktree and quota reservation. Local workers and Semantic Review's
`fire_text` retry contract are unchanged.

An unresolved attempt transitions to `status:blocked-human-review` with its ID
and reason. Changing the label to queued, losing local state, or waiting for the
quota window to expire does not authorize a replacement execution. Stop the
dispatcher and verify the old execution in the provider before intervening:
restore a verified handle with phase `launched` to resume it, or, only after
confirming no execution is running, archive/remove that journal block to permit
a new attempt. Never change `unknown` back to `prepared` by assumption.
This also applies when a reclaimed cloud task is intentionally retried.

The journal uses the existing single-dispatcher lock and Issue body API, not a
cross-runner compare-and-swap. Do not run independent dispatchers against the
same task concurrently. Pre-existing executions without journals retain the
legacy PR-based recovery behavior; missing historical handles cannot be inferred.

This document describes how to use the Orchestune CLI commands (`orchestune dag`, `orchestune provision`, `orchestune dispatch`) and the specification for the task decomposition plan (`decomposition_plan.md`).
