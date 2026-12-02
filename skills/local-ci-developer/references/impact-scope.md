# Impact Scope Determination (Step 2.6)

Run inside the task worktree before production edits to refine the
[initial footprint](../SKILL.md#initial-footprint-before-issue-creation-or-claim) and reconcile with the held reservation.

## Plan marker (schema v1)
Write exactly one locator in `implementation-plan.md`:
````markdown
```orchestune-workflow
schema_version: 1
state: workflow-state.json
```
````
Keep `state` relative inside the explicit session dir (no escaping paths); parse as safe YAML with only these scalar keys.
Zero/multiple/conflicting markers mean unmet, never approval; see the
[state contract](../../../docs/plans/local-ci-workflow-enforcement.md#persisted-workflow-context-and-plan-marker).
Digest the exact initial table (UTF-8, LF, trailing newline) into `impact_initial`; append reconciliation separately.

## 1. Enumerate

List functions, classes, fields, constants, config keys, and CLI options to change (plus parser tests like
`tests/test_dispatcher_cli_options.py`). Collect references with
[Serena](../../../CONTRIBUTING.ja.md#%E3%82%B3%E3%83%BC%E3%83%89%E8%A7%A3%E6%9E%90%E3%83%84%E3%83%BC%E3%83%ABserena-mcp)
(`find_symbol`, `find_referencing_symbols`, `get_symbols_overview`), or fall back to `rg` / `grep` and record it.

## 2. Cover what an index cannot see

Also search as text for:
- dynamic access: `getattr` / `setattr` / `**kwargs` / dict-keyed dispatch
- string-addressed test doubles (`patch("pkg.mod.symbol")`), fixture/helper names
- serialized names: JSON/YAML/TOML keys, Issue/PR markers, label strings
- prose docs and skill instructions stating the same contract

An empty search is not proof of no impact; record which supplementary searches ran.

## 3. Classify

Record one row per reference in `<session-dir>/implementation-plan.md` (and carry into the PR Walkthrough):

| Reference | Decision | Rationale |
| :--- | :--- | :--- |
| `orchestune/x/y.py:_fn` | in scope | reads the renamed field directly |
| `orchestune/a/b.py:_g` | out of scope | consumes the derived value, not the field |

Every `out of scope` row needs a one-sentence reason (otherwise treat as `in scope`).

## 4. Reconcile after implementation

Mark each row **done**, **still out of scope**, or **unverified** before review, noting any enumeration or
classification misses in the PR body.

## Failure handling

| Symptom | Action |
| :--- | :--- |
| MCP server fails to start | Fall back to `rg` / `grep` and record it in `<session-dir>/implementation-plan.md` |
| Slow first call / stale cache | Wait (content-hashed cache), or delete `.serena/cache/` in the worktree if still stale |
| Unrecoverable tool failure | Disable MCP client-side and proceed with text search; never commit `.serena/` |
