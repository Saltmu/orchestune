---
name: "orchestune-readiness"
description: "Pre-flight diagnosis skill verifying discipline documents and CI configuration before task decomposition or parallel execution."
version: "1.0.0"
category: "Development"
input_schema:
  type: "object"
  properties: {}
output_schema:
  type: "object"
  properties: {}
---

# Orchestune Readiness Skill

Diagnoses repository readiness (discipline documents, workflow skills, and CI
entrypoints) before task decomposition (`skills/orchestune/SKILL.md` Stage 1)
or during replan if not yet run this session. Combines mechanical checks
(`orchestune doctor`) with semantic inspection.

> [!NOTE]
> **User-Facing Response Language**: Instructions are in English; write all
> user-facing findings, recommendations, and replies in the user's preferred
> language.

## Step 1: Mechanical Pre-Check

Run the helper script in the Python environment where Orchestune is installed:

```bash
python <path-to-skill>/scripts/check_readiness.py --repo-root <repo-root> --execution-mode <local|actions> [--workflow <workflow-path>...]
```

Handle the JSON result:
- **`skipped: true`**: `skip-readiness-check = true` is set — bypass immediately
  and proceed to decomposition (does not affect standalone `orchestune doctor`
  or dispatch preflight).
- **Exit code `2`**: config/TOML/argument error — report and stop (never treat
  as skipped or passed).
- **`skipped: false`**: inspect `warning`/`error` entries in `doctor` (e.g.,
  `dispatch.readiness.discipline`, `dispatch.readiness.ci_definition`,
  `dispatch.readiness.ci_command`).

## Step 2: Semantic Review of Discipline Docs & Workflow Skills

Inspect discipline files (`AGENTS.md`, `CLAUDE.md`, `.agents/AGENTS.md`,
`CONTRIBUTING.md`) and custom project skills (`.agents/skills/*`,
`.claude/skills/*`, `.grok/skills/*` excluding Orchestune-bundled skills):

| Finding | Remediation (apply only after user approval) |
| :--- | :--- |
| **No discipline doc or workflow skill** | Propose `orchestune skills install --target all --scope project --with-workflow-skill`, replace `<CI_ENTRYPOINT>`, `<TEST_COMMAND>`, `<PREFLIGHT_CHECK_COMMAND>`, `<INSTALL_COMMAND>`, and link from `AGENTS.md`/`CLAUDE.md`. |
| **Existing doc/skill missing Orchestune lifecycle** | Do not overwrite. Propose a merge diff adding pre-claim footprint, `orchestune agent claim <issue> --apply`, no direct label mutation, review loop/`review-reply.md`, and `orchestune agent complete --apply --issue <N> ...` (warn that `claim` without `complete` stalls integration). |
| **Unreplaced `workflow-template` placeholders** | Inspect `pyproject.toml`, `package.json`, `Makefile`, workflows, or `scripts/` and propose concrete command replacements. |
| **Delegated / referenced discipline doc** | Follow the link, verify target existence, and confirm substantive rules (including `orchestune agent complete`). |
| **Circular reference** | Flag the loop and recommend consolidating into one canonical file. |
| **Root-escaping reference** (e.g. `../external/rules.md`) | Prohibit external paths; copy required rules into repo-local files. |

## Step 3: Semantic Review of CI Configuration

Inspect `.github/workflows/*.yml` and local CI scripts:

- **Dispatch-only workflow**: triggers only on dispatch/labels without running
  tests, linters, or builds — flag missing validation commands.
- **Indirect script delegation** (`./scripts/local-ci.sh`, `pytest`, `make ci`):
  verify the script exists, is executable, and runs actual test/lint commands.
- **Untraceable external entrypoint** (dynamic/remote composite actions): note
  as unverified without overriding `doctor` warnings.

## Step 4: Present Diagnosis

Report in the user's preferred language with:
- Clear status (`Pass`, `Warning`, or `Insufficient`) and concrete evidence
  (distinguishing file existence from content quality).
- Actionable remediation steps before proceeding.
