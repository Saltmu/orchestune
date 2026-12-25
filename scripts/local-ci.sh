#!/usr/bin/env bash
set -euo pipefail

# Move to the project root
cd "$(dirname "$0")/.."

# Unset Git internal environment variables that may leak from git hooks
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_COMMON_DIR GIT_PREFIX GIT_GRAFT_FILE GIT_SUPER_PREFIX

CLI_CI_MODE=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --mode)
      if [ "$#" -lt 2 ] || [ -z "$2" ]; then
        echo "ERROR: --mode requires a value (full, fast, or pre-push)." >&2
        exit 2
      fi
      CLI_CI_MODE="$2"
      shift 2
      ;;
    --mode=*)
      CLI_CI_MODE="${1#--mode=}"
      shift
      ;;
    *)
      echo "ERROR: Unknown argument '$1'. Supported: --mode full|fast|pre-push." >&2
      exit 2
      ;;
  esac
done

if [ -n "${CLI_CI_MODE}" ]; then
  REQUESTED_CI_MODE="${CLI_CI_MODE}"
elif [ -n "${ORCHESTUNE_LOCAL_CI_MODE:-}" ]; then
  REQUESTED_CI_MODE="${ORCHESTUNE_LOCAL_CI_MODE}"
else
  REQUESTED_CI_MODE="full"
fi

case "${REQUESTED_CI_MODE}" in
  full|fast|pre-push) ;;
  *)
    echo "ERROR: Invalid CI mode '${REQUESTED_CI_MODE}'. Expected 'full', 'fast', or 'pre-push'." >&2
    exit 2
    ;;
esac
EFFECTIVE_CI_MODE="${REQUESTED_CI_MODE}"

ci_phase=""
ci_phase_mark=$SECONDS

ci_phase_begin() {
  ci_phase="$1"
  ci_phase_mark=$SECONDS
}

ci_phase_end() {
  local code="$1"
  if [ -z "${ci_phase}" ]; then
    return 0
  fi
  local elapsed=$((SECONDS - ci_phase_mark))
  local phase="${ci_phase}"
  ci_phase=""
  if [ "${ORCHESTUNE_LOCAL_CI_TIMING:-}" = "1" ]; then
    echo "[local-ci-timing] phase=${phase} elapsed_seconds=${elapsed} exit_code=${code}" >&2 || true
  fi
}

PYTEST_SHM_TMPDIR=""
SELECTION_SESSION_DIR=""
SELECTION_JSON_FILE=""
SELECTION_BASIS_FILE=""
cleanup_temp_artifacts() {
  if [ -n "${PYTEST_SHM_TMPDIR:-}" ] && [ -d "${PYTEST_SHM_TMPDIR}" ]; then
    rm -rf "${PYTEST_SHM_TMPDIR}" 2>/dev/null || true
  fi
  if [ -n "${SELECTION_SESSION_DIR:-}" ] && [ -d "${SELECTION_SESSION_DIR}" ]; then
    rm -rf "${SELECTION_SESSION_DIR}" 2>/dev/null || true
  fi
}

require_node_toolchain() {
  if ! command -v node >/dev/null 2>&1 || ! command -v npm >/dev/null 2>&1; then
    echo "ERROR: Node.js and npm are required for local CI (the Quint dependency-liveness check)." >&2
    echo "Install the Node.js major version listed under \"engines\" in package.json; see CONTRIBUTING.md (Node.js and Quint)." >&2
    exit 2
  fi
}

# Save $? before any timing write, then keep that code if the write fails.
trap 'ci_exit_code=$?; cleanup_temp_artifacts; ci_phase_end "${ci_exit_code}" || true; exit "${ci_exit_code}"' EXIT

echo "========================================="
echo "Running Orchestune Local CI Check (mode=${REQUESTED_CI_MODE})..."
echo "========================================="

ci_phase_begin preflight
# Invalidate prior evidence before any prerequisite checks or setup (preserved in pre-push mode)
if [ "${REQUESTED_CI_MODE}" != "pre-push" ]; then
  if [ -n "${ORCHESTUNE_CI_EVIDENCE_PATH:-}" ]; then
    EVIDENCE_FILE="${ORCHESTUNE_CI_EVIDENCE_PATH}"
  else
    EVIDENCE_FILE=".orchestune/ci/ci_evidence.json"
  fi
  if [ -e "${EVIDENCE_FILE}" ]; then
    rm -f "${EVIDENCE_FILE}" 2>/dev/null || true
    if [ -e "${EVIDENCE_FILE}" ]; then
      echo "ERROR: Failed to remove prior CI evidence at ${EVIDENCE_FILE}." >&2
      exit 1
    fi
  fi
  EVIDENCE_DIR="$(dirname "${EVIDENCE_FILE}")"
  if [ -d "${EVIDENCE_DIR}" ]; then
    rm -f "${EVIDENCE_DIR}/ci_evidence.json.tmp."* 2>/dev/null || true
  fi
fi

if ! command -v uv >/dev/null 2>&1; then
  echo "ERROR: uv is required for local CI. Install it from https://docs.astral.sh/uv/." >&2
  exit 2
fi

if [ "${REQUESTED_CI_MODE}" = "full" ]; then
  require_node_toolchain
fi

CI_START_TIME=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
if ! CI_START_HEAD=$(git rev-parse HEAD 2>/dev/null) || [ -z "${CI_START_HEAD}" ]; then
  echo "ERROR: Failed to resolve initial HEAD before starting CI." >&2
  exit 1
fi
if ! CI_START_TREE=$(git rev-parse 'HEAD^{tree}' 2>/dev/null) || [ -z "${CI_START_TREE}" ]; then
  echo "ERROR: Failed to resolve initial tree SHA before starting CI." >&2
  exit 1
fi
if [ -n "${ORCHESTUNE_BASE_SHA:-}" ]; then
  CI_START_BASE="${ORCHESTUNE_BASE_SHA}"
else
  BASE_RESOLVE_ARGS=()
  if [ -n "${ORCHESTUNE_BASE_REF:-}" ]; then
    BASE_RESOLVE_ARGS+=("--base-ref" "${ORCHESTUNE_BASE_REF}")
  fi
  if [ -n "${ORCHESTUNE_STATE_PATH:-}" ]; then
    BASE_RESOLVE_ARGS+=("--state-path" "${ORCHESTUNE_STATE_PATH}")
  fi
  if [ -n "${ORCHESTUNE_ISSUE_NUMBER:-}" ]; then
    BASE_RESOLVE_ARGS+=("--issue" "${ORCHESTUNE_ISSUE_NUMBER}")
  fi
  if ! CI_START_BASE=$(uv run --no-sync python -m orchestune.complete.ci_evidence resolve-base ${BASE_RESOLVE_ARGS[@]+"${BASE_RESOLVE_ARGS[@]}"} 2>/dev/null) || [ -z "${CI_START_BASE}" ]; then
    echo "ERROR: Failed to resolve initial base SHA before starting CI." >&2
    exit 1
  fi
fi
if [ "${REQUESTED_CI_MODE}" != "pre-push" ]; then
  uv run --no-sync python -m orchestune.complete.ci_evidence invalidate 2>/dev/null || true
fi
ci_phase_end 0

ci_phase_begin python_dependencies
# Ensure virtual environment and dependencies are installed
if ! uv run python -c "import pytest, ruff, mypy, yaml, xdist, pytest_cov" >/dev/null 2>&1; then
  echo "Virtual environment or dependencies not found; running uv sync..."
  uv sync
fi
ci_phase_end 0

ci_phase_begin ruff_format
echo "[1/7] Checking code format (ruff format)..."
uv run ruff format --check
ci_phase_end 0

ci_phase_begin ruff_lint
echo "[2/7] Running lint (ruff check)..."
uv run ruff check
ci_phase_end 0

ci_phase_begin mypy
echo "[3/7] Checking types (mypy)..."
if [ -z "${MYPY_CACHE_DIR:-}" ] && [ "${ORCHESTUNE_SHARED_MYPY_CACHE:-}" != "0" ]; then
  if GIT_COMMON_DIR=$(git rev-parse --git-common-dir 2>/dev/null) && [ -n "${GIT_COMMON_DIR}" ]; then
    if GIT_COMMON_ABS=$(cd "${GIT_COMMON_DIR}" 2>/dev/null && pwd); then
      export MYPY_CACHE_DIR="${GIT_COMMON_ABS}/mypy_cache"
    fi
  fi
fi
uv run mypy orchestune tests
ci_phase_end 0

QUINT_REQUIRED="true"
QUINT_SUMMARY_REQUIRED="true"
SELECTED_TEST_ARRAY=()
if [ "${REQUESTED_CI_MODE}" = "fast" ] || [ "${REQUESTED_CI_MODE}" = "pre-push" ]; then
  ci_phase_begin select_tests
  SELECTION_SESSION_DIR="$(./scripts/create-session-dir.sh local-ci-select "${ORCHESTUNE_ISSUE_NUMBER:-local}")"
  SELECTION_JSON_FILE="${SELECTION_SESSION_DIR}/selection.json"
  SELECTION_BASIS_FILE="${SELECTION_SESSION_DIR}/selection_basis.json"
  uv run python scripts/select_impacted_tests.py --base-sha "${CI_START_BASE}" --json > "${SELECTION_JSON_FILE}"
  FALLBACK_TO_FULL="false"
  FALLBACK_REASONS=""
  SELECTOR_EVAL="$(uv run --no-sync python -c '
import json, shlex, sys
from pathlib import Path
data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
basis = {
    "base_sha": data["base_sha"],
    "changed_files_digest": data["changed_files_digest"],
    "fallback_to_full": data["fallback_to_full"],
    "selected_test_count": len(data["selected_tests"]),
    "contract_suite_count": len(data["contract_tests"]),
}
Path(sys.argv[2]).write_text(json.dumps(basis), encoding="utf-8")
fb = str(bool(data["fallback_to_full"])).lower()
has_quint_test = any(Path(t).name.startswith("test_quint") for t in data["all_tests"])
has_replay_test = any(Path(t).name == "test_quint_dependency_replay.py" for t in data["all_tests"])
qr = str(bool(data["quint_required"]) or has_quint_test).lower()
qsr = str(has_replay_test).lower()
print(f"FALLBACK_TO_FULL={fb}")
print(f"QUINT_REQUIRED={qr}")
print(f"QUINT_SUMMARY_REQUIRED={qsr}")
print("FALLBACK_REASONS=" + shlex.quote("; ".join(data.get("fallback_reasons", []))))
items = " ".join(shlex.quote(t) for t in data["all_tests"])
print(f"SELECTED_TEST_ARRAY=({items})")
' "${SELECTION_JSON_FILE}" "${SELECTION_BASIS_FILE}")"
  eval "${SELECTOR_EVAL}"
  if [ "${FALLBACK_TO_FULL}" = "true" ]; then
    if [ "${REQUESTED_CI_MODE}" = "pre-push" ]; then
      echo "Pre-push mode skipping promotion to full mode: ${FALLBACK_REASONS}"
    else
      echo "Fast mode promoting to full mode: ${FALLBACK_REASONS}"
      EFFECTIVE_CI_MODE="full"
      QUINT_REQUIRED="true"
      QUINT_SUMMARY_REQUIRED="true"
      require_node_toolchain
    fi
  fi
  if [ "${EFFECTIVE_CI_MODE}" = "pre-push" ] && [ "${QUINT_REQUIRED}" = "true" ]; then
    if ! command -v node >/dev/null 2>&1 || ! command -v npm >/dev/null 2>&1; then
      echo "Pre-push mode: Node.js/npm not found; skipping Quint tests (enforced by remote CI)."
      QUINT_REQUIRED="false"
      QUINT_SUMMARY_REQUIRED="false"
      FILTERED_TESTS=()
      for test_path in ${SELECTED_TEST_ARRAY[@]+"${SELECTED_TEST_ARRAY[@]}"}; do
        case "$(basename "${test_path}")" in
          test_quint*) ;;
          *) FILTERED_TESTS+=("${test_path}") ;;
        esac
      done
      SELECTED_TEST_ARRAY=(${FILTERED_TESTS[@]+"${FILTERED_TESTS[@]}"})
    fi
  fi
  ci_phase_end 0
fi

QUINT_EXECUTED="false"
QUINT_REPLAY_DIR=""
if [ "${EFFECTIVE_CI_MODE}" = "full" ] || [ "${QUINT_REQUIRED}" = "true" ]; then
  require_node_toolchain
  ci_phase_begin quint_toolchain
  echo "[4/7] Installing and verifying the pinned Quint toolchain (Node.js)..."
  ./scripts/quint-check.sh
  QUINT_EXECUTED="true"
  ci_phase_end 0
else
  echo "[4/7] Skipping Quint toolchain check (fast mode; no Quint-triggering changes)."
fi

ci_phase_begin pytest
if [ "${QUINT_EXECUTED}" = "true" ]; then
  # One session directory per run: the bounded exploration writes its traces and
  # summary here and the replay reads them back (see tests/quint_replay.py).
  QUINT_REPLAY_DIR="$(./scripts/create-session-dir.sh quint-replay 1276)"
  export ORCHESTUNE_QUINT_REPLAY_DIR="${QUINT_REPLAY_DIR}"
fi

if [ -z "${TMPDIR:-}" ] && [ -d "/dev/shm" ] && [ -w "/dev/shm" ]; then
  if PYTEST_SHM_TMPDIR=$(mktemp -d "/dev/shm/pytest_tmp.XXXXXX" 2>/dev/null); then
    printf '#!/bin/sh\nexit 0\n' > "${PYTEST_SHM_TMPDIR}/.exec_probe.sh"
    chmod +x "${PYTEST_SHM_TMPDIR}/.exec_probe.sh"
    if "${PYTEST_SHM_TMPDIR}/.exec_probe.sh" 2>/dev/null; then
      rm -f "${PYTEST_SHM_TMPDIR}/.exec_probe.sh"
    else
      rm -rf "${PYTEST_SHM_TMPDIR}" 2>/dev/null || true
      PYTEST_SHM_TMPDIR=""
    fi
  else
    PYTEST_SHM_TMPDIR=""
  fi
fi

COVERAGE_ENFORCED="false"
echo "[5/7] Running tests (mode=${EFFECTIVE_CI_MODE})..."
(
  # Tests create independent Git repositories; completion's CI context belongs only
  # to this worktree and must not become those repositories' evidence defaults.
  # Drop the phase trap so this subshell does not emit a second timing line.
  trap - EXIT
  unset ORCHESTUNE_EXPECTED_HEAD ORCHESTUNE_EXPECTED_TREE
  unset ORCHESTUNE_BASE_SHA ORCHESTUNE_BASE_REF ORCHESTUNE_STATE_PATH
  unset ORCHESTUNE_ISSUE_NUMBER ORCHESTUNE_CI_EVIDENCE_PATH
  unset ORCHESTUNE_LOCAL_CI_MODE
  if [ -n "${PYTEST_SHM_TMPDIR:-}" ]; then
    export TMPDIR="${PYTEST_SHM_TMPDIR}"
  fi
  PYTEST_WORKER_ARGS=()
  if [ -n "${ORCHESTUNE_TEST_WORKERS:-}" ]; then
    PYTEST_WORKER_ARGS+=("-n" "${ORCHESTUNE_TEST_WORKERS}")
  fi
  if [ "${EFFECTIVE_CI_MODE}" = "full" ]; then
    PYTHONWARNDEFAULTENCODING=1 uv run pytest ${PYTEST_WORKER_ARGS[@]+"${PYTEST_WORKER_ARGS[@]}"} -m "not fault_matrix" --ignore=tests/e2e --ignore=tests/test_quint_dependency_replay.py --ignore=tests/test_quint_dispatch_loop_replay.py --ignore=tests/test_quint_integrator_attempt_replay.py --ignore=tests/test_quint_workflow_liveness_replay.py --ignore=tests/test_quint_dispatch_gc_replay.py --ignore=tests/test_quint_cross_epic_model.py --ignore=tests/test_quint_cross_epic_mutants.py --ignore=tests/test_quint_cross_epic_replay.py --ignore=tests/test_dependency_liveness_stateful.py --ignore=tests/test_status_reconciliation_stateful.py --ignore=tests/test_status_events_stateful.py --ignore=tests/test_status_machine_stateful.py --cov=orchestune --cov-branch --cov-fail-under=90 --cov-report=term-missing
    PYTHONWARNDEFAULTENCODING=1 uv run pytest ${PYTEST_WORKER_ARGS[@]+"${PYTEST_WORKER_ARGS[@]}"} -m "not fault_matrix" --no-cov tests/test_quint_dependency_replay.py tests/test_quint_dispatch_loop_replay.py tests/test_quint_integrator_attempt_replay.py tests/test_quint_workflow_liveness_replay.py tests/test_quint_dispatch_gc_replay.py tests/test_quint_cross_epic_model.py tests/test_quint_cross_epic_mutants.py tests/test_quint_cross_epic_replay.py tests/test_dependency_liveness_stateful.py tests/test_status_reconciliation_stateful.py tests/test_status_events_stateful.py tests/test_status_machine_stateful.py tests/e2e
  else
    PYTHONWARNDEFAULTENCODING=1 uv run pytest ${PYTEST_WORKER_ARGS[@]+"${PYTEST_WORKER_ARGS[@]}"} -m "not fault_matrix" --no-cov ${SELECTED_TEST_ARRAY[@]+"${SELECTED_TEST_ARRAY[@]}"}
  fi
)
if [ "${EFFECTIVE_CI_MODE}" = "full" ]; then
  COVERAGE_ENFORCED="true"
fi

if [ "${QUINT_EXECUTED}" = "true" ] && [ "${QUINT_SUMMARY_REQUIRED}" = "true" ]; then
  QUINT_SUMMARY="${QUINT_REPLAY_DIR}/test_bounded_exploration_replays_on_production/exploration-summary.json"
  if [ ! -s "${QUINT_SUMMARY}" ]; then
    echo "ERROR: the Quint exploration did not run (no ${QUINT_SUMMARY})." >&2
    exit 1
  fi
  echo "Quint exploration (seed, bounds, tool versions, replayed counts):"
  cat "${QUINT_SUMMARY}"
fi
ci_phase_end 0

ci_phase_begin bloat
echo "[6/7] Detecting new or worsened code and skill bloat..."
uv run python scripts/detect_bloat.py --baseline .orchestune/bloat-baseline.json
ci_phase_end 0

ci_phase_begin gitleaks
echo "[7/7] Scanning for secrets and local paths (gitleaks)..."
GITLEAKS_INSTALL_DIR="${GITLEAKS_INSTALL_DIR:-$HOME/.local/bin}"
export PATH="${GITLEAKS_INSTALL_DIR}:${PATH}"

if ! command -v gitleaks >/dev/null 2>&1; then
  echo "gitleaks not found; attempting automatic installation..."
  ./scripts/install-gitleaks.sh || true
fi

if command -v gitleaks >/dev/null 2>&1; then
  gitleaks detect --source . --redact -v
else
  echo "ERROR: gitleaks is not installed locally and automatic installation failed." >&2
  echo "Install it before pushing: https://github.com/gitleaks/gitleaks#installing" >&2
  exit 1
fi
ci_phase_end 0

echo "========================================="
echo "✨ Local CI passed successfully (mode=${EFFECTIVE_CI_MODE})!"
echo "========================================="

if [ "${EFFECTIVE_CI_MODE}" = "pre-push" ]; then
  echo "Skipping ci_evidence.json write (mode=pre-push; remote CI enforces full gate)."
  exit 0
fi

ci_phase_begin evidence_record
RECORD_ARGS=("--started-at" "${CI_START_TIME}")
if [ -n "${CI_START_HEAD}" ]; then
  RECORD_ARGS+=("--expected-head" "${CI_START_HEAD}")
fi
if [ -n "${CI_START_TREE}" ]; then
  RECORD_ARGS+=("--expected-tree" "${CI_START_TREE}")
fi
if [ -n "${CI_START_BASE}" ] && [ -z "${ORCHESTUNE_BASE_SHA:-}" ]; then
  RECORD_ARGS+=("--base-sha" "${CI_START_BASE}")
fi
if [ -n "${ORCHESTUNE_BASE_SHA:-}" ]; then
  RECORD_ARGS+=("--base-sha" "${ORCHESTUNE_BASE_SHA}")
fi
if [ -n "${ORCHESTUNE_BASE_REF:-}" ]; then
  RECORD_ARGS+=("--base-ref" "${ORCHESTUNE_BASE_REF}")
fi
if [ -n "${ORCHESTUNE_STATE_PATH:-}" ]; then
  RECORD_ARGS+=("--state-path" "${ORCHESTUNE_STATE_PATH}")
fi
if [ -n "${ORCHESTUNE_ISSUE_NUMBER:-}" ]; then
  RECORD_ARGS+=("--issue" "${ORCHESTUNE_ISSUE_NUMBER}")
fi
RECORD_ARGS+=("--ci-mode" "${EFFECTIVE_CI_MODE}")
if [ "${COVERAGE_ENFORCED}" = "true" ]; then
  RECORD_ARGS+=("--coverage-enforced")
else
  RECORD_ARGS+=("--no-coverage-enforced")
fi
if [ "${QUINT_EXECUTED}" = "true" ]; then
  RECORD_ARGS+=("--quint-executed")
else
  RECORD_ARGS+=("--no-quint-executed")
fi
if [ "${EFFECTIVE_CI_MODE}" = "fast" ] && [ -n "${SELECTION_BASIS_FILE:-}" ] && [ -f "${SELECTION_BASIS_FILE}" ]; then
  RECORD_ARGS+=("--selection-basis-json" "@${SELECTION_BASIS_FILE}")
fi

uv run python -m orchestune.complete.ci_evidence record ${RECORD_ARGS[@]+"${RECORD_ARGS[@]}"}
ci_phase_end 0
