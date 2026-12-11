# Impact Scope Determination (Step 2.6)

Run in the task worktree before edits to refine [initial footprint](../SKILL.md#initial-footprint-before-issue-creation-or-claim).

## Plan marker (schema v1)

Put one locator in `<session-dir>/implementation-plan.md` ([contract](../../../docs/plans/local-ci-workflow-enforcement.md#persisted-workflow-context-and-plan-marker)):

````markdown
```orchestune-workflow
schema_version: 1
state: workflow-state.json
```
````

Keep `state` relative inside `<session-dir>`. Digest initial table (UTF-8, LF, trailing newline) into `impact_initial`; append reconciliation separately.

## 1. Enumerate & supplement

List changed symbols, config keys, CLI options. Collect references via [Serena](../../../CONTRIBUTING.ja.md#%E3%82%B3%E3%83%BC%E3%83%89%E8%A7%A3%E6%9E%90%E3%83%84%E3%83%BC%E3%83%ABserena-mcp) (`find_symbol`, `find_referencing_symbols`) or fall back to `rg`/`grep` (log fallback; clear `.serena/cache/` if stale; never commit `.serena/`).

Text-search what indexes miss: dynamic access (`getattr`/`setattr`/`**kwargs`), string mocks (`patch("...")`), serialized keys/markers/labels, docs/skills. Log supplementary searches.

## 2. Classify & reconcile

Record in `<session-dir>/implementation-plan.md` (and PR Walkthrough):

| Reference | Decision | Rationale |
| :--- | :--- | :--- |
| `orchestune/x/y.py:_fn` | in scope | reads renamed field |
| `orchestune/a/b.py:_g` | out of scope | uses derived value |

Every `out of scope` row needs a reason (else `in scope`). Before review, mark **done**, **still out of scope**, or **unverified**.
