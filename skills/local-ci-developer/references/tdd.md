# TDD & Local CI (Steps 3–9; implement stage)

Perform edits, tests, commits and pushes in the claimed task worktree.
Start: the current claim/worktree and preserved initial impact table are verified.
Actions: follow the code path below; docs/typos without logic changes may skip Steps 3–8, but never Step 9.
Finish: implementation and applicable tests pass, mandatory local CI passes before commit/push, and clean current-HEAD CI evidence is refreshed before PR/completion.
Failure: apply the bounded analysis and autonomous refactoring below; escalate after three unsuccessful analysis/refactoring attempts.

## 3. Reproducer
For a bug fix, add a minimal reproducer under `tests/` and verify failure (Red) before fixing. New features proceed to Step 4.

## 4. Baseline
Prerequisites: `uv lock --check` and `uv sync` succeed so dependencies and environment scripts exist.
Record unmodified-code CI to distinguish pre-existing failures from regressions:
- Linux/macOS: `uv run python scripts/ci_baseline.py record`.
- Windows: `uv run python scripts/ci_baseline.py record --ci-command "powershell -ExecutionPolicy Bypass -File .\\scripts\\local-ci.ps1"`.

## 5–6. Test first, then implement
Add happy-path and major-scenario tests under `tests/`; verify the new tests fail with targeted `uv run pytest <target> --no-cov` (Red).
Implement the minimal change, then iterate with targeted `uv run pytest <target> --no-cov` until tests pass (Green).

## 7–8. Failure analysis and boundaries
After the same failure persists twice, stop uninformed edits: record its direct cause, why the prior hypothesis failed, and a concrete alternative. `ci_baseline.py` tracks consecutive failures; after three unsuccessful analysis attempts escalate.
Add boundary/error scenarios (run targeted `--no-cov` during iteration, then inspect `uv run pytest <target> --cov=orchestune --cov-branch --cov-report=term-missing` when checking branch coverage).

## 9. Mandatory local CI
Determine the execution OS. Before committing or pushing, run local CI and confirm zero errors:
- Default / offline or without remote CI gate: run `full` mode (`./scripts/local-ci.sh` or `./scripts/local-ci.sh --mode full`; Windows `.\\scripts\\local-ci.ps1` or `.\\scripts\\local-ci.ps1 -Mode full`).
- With remote CI gate enabled (`ci-evidence-source = "local-fast-and-remote"`): run `./scripts/local-ci.sh --mode fast` (Windows `.\\scripts\\local-ci.ps1 -Mode fast`) on the clean final committed HEAD before pushing/completing so `ci_evidence.json` binds to that HEAD, then wait for GitHub Actions `full` Required Checks to pass on the PR before running `orchestune complete`. Offline or when remote CI is disabled, `full` mode remains mandatory.
Baseline-aware equivalent: `uv run python scripts/ci_baseline.py check`; on Windows append `--ci-command "powershell -ExecutionPolicy Bypass -File .\\scripts\\local-ci.ps1"`.
Resolve regressions and record baseline failures; baseline classification never waives required quality gates.
- Format/lint: `uv run ruff format`, `uv run ruff check --fix`.
- Types: `uv run mypy orchestune tests`.
- Tests: inspect baseline-aware failure classification and repair new failures.
- Bloat: `uv run python scripts/detect_bloat.py --warn-only`. On edits or CI warnings, autonomously split modules/prompts to remove new/worsened warnings (code file 1000 lines, skill Markdown total 500, function 50); re-run format, lint, types and tests. After three unsuccessful refactoring attempts escalate.

## Evidence recovery
CI followed by a fix, commit/amend or rebase: prior CI bindings are stale. Run the required checks before committing, then refresh local CI for the resulting clean HEAD; never reuse an older SHA's evidence for PR/completion.
