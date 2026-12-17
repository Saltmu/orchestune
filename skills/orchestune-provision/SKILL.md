---
name: "orchestune-provision"
description: "Internal follow-up skill invoked by orchestune once a decomposition plan is approved: creates GitHub Issues for each subtask using the orchestune provision CLI (or connector-driven preview/reconcile/verify)."
version: "2.0.0"
category: "Development"
input_schema:
  type: "object"
  properties: {}
output_schema:
  type: "object"
  properties: {}
---

# Orchestune Provision Skill

Files an approved `<plan-path>` from the [orchestune skill](../orchestune/SKILL.md)
as parent and child GitHub Issues with Footprint metadata and dependency links
via `orchestune provision`.

This is the **initial-generation** workflow. Do not use it to replace an
already-provisioned unstarted generation or sync edited Issue text — use
`orchestune replan` (preview + `--confirm-preview`) instead.

> [!NOTE]
> **User-Facing Response Language**: Instructions are in English; write all
> user-facing explanations, previews, and replies in the user's preferred language.

## Trigger Conditions

- Normally loaded internally by [orchestune](../orchestune/SKILL.md) after plan
  approval.
- May be invoked directly only to provision an unfiled `<plan-path>` under
  `.orchestune/tmp/decomposition-<issue-or-task>-<UTC timestamp>-<random>/decomposition-plan.md`.

## Prerequisites

- `orchestune` CLI (`orchestune provision`, `orchestune doctor`) is installed.

## Workflow: Issue Provisioning (`gh` backend)

1. **Pre-flight**: Run `orchestune doctor --fix` to verify `gh` auth and create
   missing required labels (`status:*`, `priority:*`, `risk:flagged`,
   `progress:partial`, `not-needed-review:*`). On exit 1, stop and resolve auth
   first.
2. **Preview**:
   - If the plan has any `issue_source: adopted` subtasks, follow
     [Adopted child Issues](#live-preview-and-apply-for-adopted-child-issues)
     for steps 2–3.
   - For `derived`-only plans, run an offline preview:

   ```bash
   orchestune provision --plan <plan-path>
   # First time adopting an existing non-EPIC Issue as parent:
   # orchestune provision --plan <plan-path> --parent-issue <N>
   ```

3. **Apply**:

   ```bash
   orchestune provision --apply --plan <plan-path>
   # External repo without .github/issue_template.md:
   # orchestune provision --apply --plan <plan-path> --template <path-to-skill>/resources/issue_template.md
   ```

   - Creates/reuses the parent `[EPIC] <title>` and child Issues in topological
     order, writes Issue numbers back into `<plan-path>`, and syncs the
     `manifest-v1` index into the parent body. Re-runs are idempotent and
     resumable (see `docs/en/usage/planning-and-provision.md` for derivation
     and degraded-environment details).
   - **Adopting an existing parent Issue**: if the target is already an EPIC,
     `parent_issue_number: <N>` + `parent_issue_source: adopted` in frontmatter
     suffices. Otherwise pass `--parent-issue <N>` on the first preview and
     apply; the CLI normalizes it in place and writes `parent_issue_source:
     adopted` so later runs reuse it automatically.
   - **Restoring a lost `<plan-path>`**: create a fresh scratch directory and
     run:

     ```bash
     orchestune provision --apply --restore-plan <parent_number> --plan <plan-path>
     # Optional custom template: --template <template-path>
     ```

     Fails closed on structural mismatches or concurrent edits.
4. **Return provisioned Issues** to [orchestune](../orchestune/SKILL.md) to
   report to the user (default) or hand off to
   [orchestune-dispatch](../orchestune-dispatch/SKILL.md) when explicitly
   requested.

### Live Preview and Apply for Adopted Child Issues

1. Run `orchestune provision --plan <plan-path>` (adding `--parent-issue <P>`
   if adopting a non-EPIC parent for the first time).
2. Present the target Issue numbers, proposed Footprint YAML and
   `<!-- orchestune:adopted-subtask-v1 {...} -->` marker, labels, dependencies,
   and `Confirm token` (`provision-adopt-preview-v1:sha256:<hash>`) for user
   approval.
3. Apply with the same parent flag:

   ```bash
   orchestune provision --apply --plan <plan-path> --confirm-preview <token>
   ```

   If live state changed and the token is rejected, re-run preview and re-confirm.
   Adoption preserves each child's title, original body, comments, and existing
   labels.

## Connector-Driven Provisioning Without `gh` (Derived Subtasks, Envelope v2)

When `gh` is unavailable or unauthenticated, **never** fall back to ad-hoc manual
filing or store tokens/credentials. Use the `schema_version: 2` envelope CLI
commands (`--connector-preview-json`, `--connector-reconcile-json`,
`--connector-verify-json`, mutually exclusive). Adopted **child** plans are not
supported by connector provisioning; stop before approval and use the `gh` CLI.
Existing-parent (`--parent-issue <N>` / `parent_issue_source: adopted`) plans
are supported via a complete v2 `ObservationEnvelope` (`--observation-json`).

> **Removed flags**: `--observed-repo`, `--capability`, and
> `--observation-incomplete` are removed. Never override observed fields via CLI
> flags. Legacy plan v1 and unversioned observation JSON are rejected at runtime.

### Host Responsibilities (Complete Observation & Independent Digest)

- Emit `status: "complete"` in `ObservationEnvelope` **only** when all pages
  have been fetched, every known Issue number has been checked individually,
  required candidate searches succeeded, and every candidate is uniquely
  identified. Never encode search failures, partial pages, or unidentified
  candidates as absent (`null` / `[]`).
- Re-observe the live GitHub state before and after **every** single write
  action (1 action per reconcile cycle). Never unconditionally retry a write
  whose outcome is unknown.
- Keep the `approval_digest` presented at explicit approval **independently**
  from `<plan-json>`, and pass it as `--expected-digest` to freeze, reconcile,
  and verify. Never treat reading `approval_digest` back from `<plan-json>` as
  an approval record.
- Guarantee scope: envelope validation enforces structural/internal consistency
  and detects external edits visible in the received observation against a
  trusted approval record. It does **not** guarantee against forged complete
  observations, truncated/deleted outcome histories, tampered approval records,
  post-observation races, or strict exactly-once writes.

### 1. Generate Preview (`draft_preview` vs. Approvable `preview`)

Offline draft preview (no `--observation-json`; emits `kind: "draft_preview"`
without `approval_digest` or executable actions — do **not** proceed to
approval from a draft):

```bash
orchestune provision --connector-preview-json --plan <plan-path> --repo <owner/repo> \
  [--template <template-path>]
```

Approvable preview with a complete `preview`-bound `ObservationEnvelope`
(emits `kind: "preview"` with `approval_digest` and `scope`):

```bash
orchestune provision --connector-preview-json --plan <plan-path> --repo <owner/repo> \
  --observation-json <obs-json> [--template <template-path>]
```

Present `repo`, `scope.parent`, `approval_digest`, `scope.subtasks`,
`scope.capabilities`, and `scope.capability_observation` to the user and wait
for explicit approval before any GitHub write. Invalid or incomplete
observations fail closed (`kind: "blocked"`, exit `1`) and **never** fall back
to `draft_preview`.

### 2. Freeze Approved Plan Envelope (`approved_plan`)

After explicit approval, pass `--approved` with the **independently retained**
`--expected-digest` and complete `--observation-json` to emit the frozen
`kind: "approved_plan"` envelope (`<plan-json>` under the session scratch dir):

```bash
orchestune provision --connector-preview-json --plan <plan-path> --repo <owner/repo> \
  --observation-json <obs-json> --approved --expected-digest <approval_digest> \
  [--template <template-path>]
```

- Fails closed (exit `1`) on missing/mismatched `--expected-digest`,
  `repo_mismatch`, incomplete/invalid observation, missing required
  capabilities (`issue:read`, `issue:write`, `label:write`), `parent_closed`,
  `parent_only_subtask:*`, or `parent_body_exceeds_limit`.
- Never combine `--connector-preview-json` with `--apply`, `--restore-plan`, or
  `--init-from-issues`.

### 3. Reconcile & Execute One Action at a Time

Save the host connector's live v2 `ObservationEnvelope` (`schema_version: 2`,
`kind: "observation"`, `binding: {"mode": "approved", "approval_digest": "<digest>"}`,
`observation`) into `<obs-json>` under the session scratch directory, then run:

```bash
orchestune provision --connector-reconcile-json \
  --plan-json <plan-json> --observation-json <obs-json> \
  --expected-digest <approval_digest>
```

Inspect `status` (`ready` | `complete` | `stopped`) and `next_action`:
- `ready`: execute **only** `next_action.kind` (`create_parent`,
  `normalize_parent`, `add_parent_label`, `create_subtask`, `link_sub_issue`,
  `link_blocked_by`, or `sync_parent_plan`), re-observe live state into
  `<obs-json>`, and repeat.
- `complete`: proceed to final verification.
- `stopped` (`next_action: null`, exit `1`): stop immediately, report
  `stop_reasons`, and do not write further.

### Recovery & Migration Procedures

- **Lost `approval_digest`**: do not invent or re-read a digest from an
  untrusted file; re-observe live state completely, re-run preview, obtain fresh
  approval, and match existing Issues for reuse. Never recreate Issues whose
  creation outcome is unknown.
- **New parent creation & response loss**: record a confirmed parent Issue
  number in `observation.parent_creation` (`status: "created"`) and verify it
  against live state on resume. If the creation response is lost
  (`status: "unknown"`), stop immediately, do not auto-adopt or recreate,
  re-observe, and return to preview/approval.
- **Unknown keys in an existing manifest**: re-approval alone does not clear
  unknown-key stops. Migrate the manifest to the supported `manifest-v1`
  allowlist (`plan_format`, `title`, `parent_issue_number`,
  `parent_issue_source`, `subtasks`) first, then re-observe and re-approve.
- **Outcome history mismatch**: if a `linked` entry in `relationship_outcomes`
  contradicts live observation, re-observe; if still inconsistent, stop. A prior
  `failed` entry resolved by live observation is cleared automatically.
- **Observation failure**: stop and report the diagnostic variant
  (`incomplete` / `unsupported` / `failed`); do not downgrade to degraded or
  proceed with writes.

### 4. Final Verification

```bash
orchestune provision --connector-verify-json \
  --plan-json <plan-json> --observation-json <obs-json> \
  --expected-digest <approval_digest>
```

Read `classification` (`complete` | `degraded` | `incomplete`) and report it
with `parent_issue_number`, `registered_subtask_numbers`, `issues`, and
`resume_point`:
- `complete` (exit `0`): parent body preserved, manifest synced, and all native
  relationships verified.
- `degraded` (exit `0`): all Issues and manifest synced, while optional native
  relationships (`sub_issue:write` / `blocked_by:write`) are **unsupported** by
  the connector (`gaps.unsupported_sub_issues`, `gaps.unsupported_blocked_by`).
- `incomplete` (exit `1`): provisioning is unfinished or validation failed
  (including `relationship_write_failed` / `gaps.failed_relationships`). Report
  `issues`, `gaps`, and `resume_point`; do not claim provisioning succeeded.
