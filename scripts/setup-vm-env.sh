#!/usr/bin/env bash
# Idempotent setup and diagnostic script for remote Linux VMs (e.g. Ubuntu 24.04).
# Aligns the environment with Orchestune's local CI requirements:
#   - Python dependencies via uv (`uv sync`)
#   - Node.js major version matching package.json "engines.node" (SHA-256 verified)
#   - Pinned Quint toolchain (`./scripts/quint-check.sh`)
#   - Git pre-commit hook and gitleaks (`./scripts/setup-git-hooks.sh`)
#   - GitHub CLI (`gh`) availability and auth status (advisory warning only)
#
# Usage:
#   ./scripts/setup-vm-env.sh              # Verify and install missing components
#   ./scripts/setup-vm-env.sh --check-only # Read-only check (exit 0 if ready, 1 if missing)
#
# Environment overrides:
#   ORCHESTUNE_NODE_VERSION    Pinned Node.js release (default: v24.21.0)
#   ORCHESTUNE_NODE_DIST_BASE  Distribution base URL (default: https://nodejs.org/dist)
#   ORCHESTUNE_NODE_LIB_DIR    Unpack directory for Node.js archive
#   ORCHESTUNE_NODE_BIN_DIR    Symlink directory for node / npm / npx
set -euo pipefail

CHECK_ONLY=0

usage() {
  cat << 'EOF'
Usage: ./scripts/setup-vm-env.sh [--check-only] [-h|--help]

Options:
  --check-only  Verify required tools without modifying the environment (exit 0 if ready, 1 if missing).
  -h, --help    Show this help message and exit.
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --check-only)
      CHECK_ONLY=1
      shift
      ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: Unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "$REPO_ROOT"

ORIGINAL_PATH="$PATH"
NODE_VERSION="${ORCHESTUNE_NODE_VERSION:-v24.21.0}"
NODE_DIST_BASE="${ORCHESTUNE_NODE_DIST_BASE:-https://nodejs.org/dist}"
INSTALLED_BIN_DIR=""
CHECK_FAILED=0

record_missing() {
  echo "MISSING: $1" >&2
  CHECK_FAILED=1
}

# --- 1. Python / uv ---
if ! command -v uv >/dev/null 2>&1; then
  if [ "$CHECK_ONLY" -eq 1 ]; then
    record_missing "uv is not installed. Run: curl -LsSf https://astral.sh/uv/install.sh | sh"
  else
    echo "ERROR: uv is required. Install it via: curl -LsSf https://astral.sh/uv/install.sh | sh" >&2
    exit 1
  fi
else
  if [ "$CHECK_ONLY" -eq 1 ]; then
    uv --version >/dev/null
    if ! uv lock --check >/dev/null 2>&1; then
      record_missing "uv lockfile check failed. Run: uv sync"
    elif ! uv sync --check >/dev/null 2>&1; then
      record_missing "Python environment is not synchronized with uv.lock. Run: uv sync"
    fi
  else
    echo "Syncing Python dependencies (uv sync)..."
    uv sync
  fi
fi

# --- 2. Node.js (matching package.json engines.node) ---
read_node_engine_bounds() {
  sed -n 's/.*"node": *">=\([0-9][0-9]*\) <\([0-9][0-9]*\)".*/\1 \2/p' package.json
}

node_major_ok() {
  local lower upper major bounds
  bounds="$(read_node_engine_bounds)"
  read -r lower upper <<< "$bounds" || true
  [ -n "${lower:-}" ] || {
    echo 'ERROR: package.json engines.node must look like ">=24 <25".' >&2
    return 2
  }
  command -v node >/dev/null 2>&1 && command -v npm >/dev/null 2>&1 || return 1
  major="$(node --version | sed -n 's/^v\([0-9][0-9]*\)\..*/\1/p')"
  [ -n "$major" ] && [ "$major" -ge "$lower" ] && [ "$major" -lt "$upper" ]
}

fetch_node() {
  local tmp_dir="$1" archive="$2"
  local expected actual
  echo "Installing Node.js ${NODE_VERSION} (${archive})..."
  curl -fsSL --retry 3 --retry-delay 2 "${NODE_DIST_BASE}/${NODE_VERSION}/${archive}" -o "${tmp_dir}/${archive}" \
    || { echo "ERROR: could not download ${archive} from ${NODE_DIST_BASE}." >&2; return 1; }
  curl -fsSL --retry 3 --retry-delay 2 "${NODE_DIST_BASE}/${NODE_VERSION}/SHASUMS256.txt" -o "${tmp_dir}/SHASUMS256.txt" \
    || { echo "ERROR: could not download SHASUMS256.txt from ${NODE_DIST_BASE}." >&2; return 1; }
  expected="$(grep " ${archive}\$" "${tmp_dir}/SHASUMS256.txt" | awk '{print $1}')"
  [ -n "$expected" ] || { echo "ERROR: no checksum for ${archive} in SHASUMS256.txt." >&2; return 1; }
  if command -v sha256sum >/dev/null 2>&1; then
    actual="$(sha256sum "${tmp_dir}/${archive}" | awk '{print $1}')"
  else
    actual="$(shasum -a 256 "${tmp_dir}/${archive}" | awk '{print $1}')"
  fi
  if [ "$expected" != "$actual" ]; then
    echo "ERROR: Checksum mismatch for ${archive} (expected ${expected}, got ${actual})." >&2
    return 1
  fi
}

link_node() {
  local tmp_dir="$1" archive="$2" arch="$3"
  local lib_dir bin_dir
  if [ "$(id -u)" = "0" ]; then
    lib_dir="${ORCHESTUNE_NODE_LIB_DIR:-/usr/local/lib/nodejs}"
    bin_dir="${ORCHESTUNE_NODE_BIN_DIR:-/usr/local/bin}"
  else
    lib_dir="${ORCHESTUNE_NODE_LIB_DIR:-$HOME/.local/lib/nodejs}"
    bin_dir="${ORCHESTUNE_NODE_BIN_DIR:-$HOME/.local/bin}"
  fi
  mkdir -p "$lib_dir" "$bin_dir"
  tar -xzf "${tmp_dir}/${archive}" --no-same-owner -C "$lib_dir"
  for tool in node npm npx; do
    ln -sf "${lib_dir}/node-${NODE_VERSION}-linux-${arch}/bin/${tool}" "${bin_dir}/${tool}"
  done
  export PATH="${bin_dir}:${PATH}"
  INSTALLED_BIN_DIR="$bin_dir"
}

install_node() {
  local arch archive tmp_dir status=0
  case "$(uname -m)" in
    x86_64 | amd64) arch="x64" ;;
    arm64 | aarch64) arch="arm64" ;;
    *) echo "ERROR: Node.js cannot be installed automatically on $(uname -m)." >&2; return 1 ;;
  esac
  archive="node-${NODE_VERSION}-linux-${arch}.tar.gz"
  tmp_dir="$(mktemp -d)"
  { fetch_node "$tmp_dir" "$archive" && link_node "$tmp_dir" "$archive" "$arch"; } || status=$?
  rm -rf "$tmp_dir"
  return "$status"
}

node_status=0
node_major_ok || node_status=$?
if [ "$node_status" -eq 2 ]; then
  exit 2
fi

if [ "$CHECK_ONLY" -eq 1 ]; then
  if [ "$node_status" -ne 0 ]; then
    bounds="$(read_node_engine_bounds)"
    read -r lower upper <<< "$bounds" || true
    current_node="not installed"
    if command -v node >/dev/null 2>&1; then
      current_node="$(node --version 2>/dev/null || echo unknown)"
    fi
    record_missing "Node.js version mismatch (found: ${current_node}, required: >=${lower} <${upper}). Run: ./scripts/setup-vm-env.sh"
  fi
else
  if [ "$node_status" -ne 0 ]; then
    install_node || exit 1
    node_major_ok || {
      echo "ERROR: the installed Node.js does not satisfy package.json engines." >&2
      exit 1
    }
  fi
fi

# --- 3. Quint toolchain ---
if [ "$CHECK_ONLY" -eq 1 ]; then
  pinned_quint="$(sed -n 's/.*"@informalsystems\/quint": *"\([^"]*\)".*/\1/p' package.json)"
  if [ ! -x "node_modules/.bin/quint" ]; then
    record_missing "Pinned Quint is not installed at node_modules/.bin/quint. Run: ./scripts/quint-check.sh"
  elif [ -n "$pinned_quint" ]; then
    installed_quint="$(node_modules/.bin/quint --version 2>/dev/null || true)"
    if [ "$installed_quint" != "$pinned_quint" ]; then
      record_missing "Quint version mismatch (found: ${installed_quint:-unknown}, expected: ${pinned_quint}). Run: ./scripts/quint-check.sh"
    fi
  fi
else
  ./scripts/quint-check.sh
fi

# --- 4. Git hooks + gitleaks ---
if [ "$CHECK_ONLY" -eq 1 ]; then
  if ! command -v gitleaks >/dev/null 2>&1; then
    record_missing "gitleaks is not on PATH. Run: ./scripts/setup-git-hooks.sh"
  fi
else
  if [ -x ./scripts/setup-git-hooks.sh ]; then
    ./scripts/setup-git-hooks.sh
  fi
fi

# --- 5. GitHub CLI (advisory check only) ---
if ! command -v gh >/dev/null 2>&1; then
  echo "WARNING: gh CLI is not installed. Remote GitHub operations and local-fast-and-remote CI evidence checks require gh." >&2
else
  gh --version >/dev/null 2>&1 || true
  if ! gh auth status >/dev/null 2>&1; then
    echo "WARNING: gh CLI is not authenticated. Run 'gh auth login' or configure GH_TOKEN if GitHub access is needed." >&2
  fi
fi

if [ "$CHECK_ONLY" -eq 1 ]; then
  if [ "$CHECK_FAILED" -ne 0 ]; then
    exit 1
  fi
  echo "All VM environment prerequisites are satisfied."
  exit 0
fi

if [ -n "$INSTALLED_BIN_DIR" ]; then
  case ":${ORIGINAL_PATH}:" in
    *":${INSTALLED_BIN_DIR}:"*) ;;
    *)
      echo ""
      echo "NOTE: ${INSTALLED_BIN_DIR} is not in your current PATH."
      echo "Add the following line to ~/.bashrc or ~/.profile for future shells:"
      echo "  export PATH=\"\$HOME/.local/bin:\$PATH\""
      ;;
  esac
fi

echo "VM environment setup complete."
