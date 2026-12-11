# TDD & Local CI (Steps 3–9)

Run in the task worktree. (Windows: `.\scripts\local-ci.ps1 -Mode ...`; pass `--ci-command "powershell -ExecutionPolicy Bypass -File .\scripts\local-ci.ps1"` to `ci_baseline.py`.)

## 3–8. Baseline & TDD

1. Verify `uv lock --check` and `uv sync`; run `uv run python scripts/ci_baseline.py record`.
2. Add tests under `tests/`, confirm Red (`uv run pytest <target> --no-cov`), implement to Green, add boundary/error cases (`--cov=orchestune --cov-branch --cov-report=term-missing`).
3. After 2 identical failures, log cause/alternative; `ci_baseline.py` escalates after 3 failed attempts.

## 9. Mandatory CI

Match `ci-evidence-source` before push/complete:
- `remote`: `./scripts/local-ci.sh --mode pre-push`, push clean HEAD, wait for PR Required Checks.
- `local-fast-and-remote`: `./scripts/local-ci.sh --mode fast` on clean HEAD, wait for PR Required Checks.
- `local` (default/offline): `./scripts/local-ci.sh` (`--mode full`), zero errors.
- Gates: `ci_baseline.py check`, `uv run ruff format`, `uv run ruff check --fix`, `uv run mypy orchestune tests`, `uv run python scripts/detect_bloat.py --warn-only` (code 1000L, skill MD 500L, func 50L; escalate after 3 failed refactors).
- Any fix/amend/rebase invalidates CI; re-verify on the new clean HEAD.
