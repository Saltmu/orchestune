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

## 9. Mandatory CI verification
Before committing or pushing, verify according to the configured `ci-evidence-source`:
- `ci-evidence-source = "remote"`: run `./scripts/local-ci.sh --mode pre-push` (Windows `.\scripts\local-ci.ps1 -Mode pre-push`) locally before pushing (runs `ruff`, `mypy`, impacted + contract `pytest`, `detect_bloat.py`, `gitleaks` without full promotion or `ci_evidence.json`),
  then push the clean committed HEAD and wait for GitHub Actions Required Checks on the PR before `orchestune agent complete`.
- `ci-evidence-source = "local-fast-and-remote"`: run `./scripts/local-ci.sh --mode fast` (Windows `.\\scripts\\local-ci.ps1 -Mode fast`) on the clean final committed HEAD, then wait for remote Required Checks before `orchestune agent complete`.
- `ci-evidence-source = "local"` (default / offline): run `./scripts/local-ci.sh` (`--mode full`, Windows `.\\scripts\\local-ci.ps1`) and confirm zero errors.
- Baseline-aware check: `uv run python scripts/ci_baseline.py check` (append `--ci-command ...` on Windows).
- Quality gates: `uv run ruff format`, `uv run ruff check --fix`, `uv run mypy orchestune tests`, and
  `uv run python scripts/detect_bloat.py --warn-only` (autonomously split modules/prompts on bloat warnings: code 1000
  lines, skill Markdown total 500, function 50; re-run checks, escalate after three unsuccessful refactoring attempts).

## Evidence recovery
Any fix, commit/amend, or rebase invalidates prior CI bindings: refresh local CI on the clean HEAD, or for `remote` push the new HEAD and wait for green remote Required Checks.
