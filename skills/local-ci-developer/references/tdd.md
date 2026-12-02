# TDD & Local CI (Steps 3–9; implement stage)

Perform edits, tests, commits, and pushes in the claimed task worktree.

## 3–4. Reproducer and Baseline
- Bug fixes: add a minimal reproducer under `tests/` and confirm failure (Red) before fixing.
- Prerequisites: `uv lock --check` and `uv sync` succeed.
- Record baseline: `uv run python scripts/ci_baseline.py record` (Windows: `--ci-command "powershell -ExecutionPolicy Bypass -File .\\scripts\\local-ci.ps1"`).

## 5–8. Test first, implement, and boundaries
Add tests under `tests/` and verify Red (`uv run pytest <target> --no-cov`), implement the minimal fix until Green,
then add boundary/error cases (check branch coverage via `--cov=orchestune --cov-branch --cov-report=term-missing`).
If the same failure persists twice, record cause and alternative; `ci_baseline.py` tracks failures and escalates after
three unsuccessful analysis attempts.

## 9. Mandatory local CI
Before committing or pushing, run local CI and confirm zero errors:
- Default / offline / no remote gate: `./scripts/local-ci.sh` (`--mode full`, Windows `.\\scripts\\local-ci.ps1`).
- Remote CI gate enabled (`ci-evidence-source = "local-fast-and-remote"`): run `./scripts/local-ci.sh --mode fast`
  (Windows `.\\scripts\\local-ci.ps1 -Mode fast`) on the clean final committed HEAD before pushing/completing, then
  wait for GitHub Actions `full` Required Checks before `orchestune complete`. Offline, `full` mode remains mandatory.
- Baseline-aware check: `uv run python scripts/ci_baseline.py check` (append `--ci-command ...` on Windows).
- Quality gates: `uv run ruff format`, `uv run ruff check --fix`, `uv run mypy orchestune tests`, and
  `uv run python scripts/detect_bloat.py --warn-only` (autonomously split modules/prompts on bloat warnings: code 1000
  lines, skill Markdown total 500, function 50; re-run checks, escalate after three unsuccessful refactoring attempts).

## Evidence recovery
Any fix, commit/amend, or rebase after CI makes prior CI bindings stale; refresh local CI on the resulting clean HEAD.
