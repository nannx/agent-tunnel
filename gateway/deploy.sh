#!/usr/bin/env bash
set -Eeuo pipefail

# Standalone deployment script for the `gateway/` 24/7 Edge Staging Gateway component.
# Reads centralized `agent-tunnel.toml` (`[gateway]` with legacy `[hook]` fallback)
# and deploys `gateway/` (+ built `client/dist/` + config) over SSH or locally (`--local`).
#
# Usage:
#   ./gateway/deploy.sh [--config agent-tunnel.toml] [--ssh user@host] [--runtime rust|python] [--build-client]
#   ./gateway/deploy.sh --local [--config agent-tunnel.toml] [--runtime rust|python]

GATEWAY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -f "$GATEWAY_DIR/../agent-tunnel.example.toml" ]]; then
  REPO_ROOT="$(cd "$GATEWAY_DIR/.." && pwd)"
else
  REPO_ROOT="$GATEWAY_DIR"
fi

CONFIG_FILE="${AGENT_TUNNEL_CONFIG:-$REPO_ROOT/agent-tunnel.toml}"
SSH_TARGET=""
REMOTE_DIR="~/agent-tunnel-gateway"
LOCAL_MODE=0
BUILD_CLIENT=0
RUNTIME_OVERRIDE=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --config) CONFIG_FILE="$2"; shift 2 ;;
    --ssh) SSH_TARGET="$2"; shift 2 ;;
    --remote-dir) REMOTE_DIR="$2"; shift 2 ;;
    --runtime) RUNTIME_OVERRIDE="$2"; shift 2 ;;
    --local) LOCAL_MODE=1; shift ;;
    --build-client) BUILD_CLIENT=1; shift ;;
    -h|--help)
      sed -n '3,10p' "$0"
      exit 0
      ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

log() { printf '[agent-tunnel/gateway] %s\n' "$*"; }

LOADER="$REPO_ROOT/config/loader.py"
GATEWAY_RUNTIME="$RUNTIME_OVERRIDE"
if [[ -z "$GATEWAY_RUNTIME" && -f "$CONFIG_FILE" && -f "$LOADER" ]]; then
  GATEWAY_RUNTIME="$(python3 "$LOADER" --config "$CONFIG_FILE" --get gateway.runtime 2>/dev/null || true)"
fi
GATEWAY_RUNTIME="${GATEWAY_RUNTIME:-python}"
GATEWAY_RUNTIME="${GATEWAY_RUNTIME,,}"
if [[ "$GATEWAY_RUNTIME" != "rust" && "$GATEWAY_RUNTIME" != "python" ]]; then
  echo "ERROR: Invalid gateway runtime '$GATEWAY_RUNTIME' (expected 'rust' or 'python')" >&2
  exit 2
fi

if [[ "$LOCAL_MODE" -eq 0 && -z "$SSH_TARGET" && -f "$CONFIG_FILE" && -f "$LOADER" ]]; then
  SSH_TARGET="$(python3 "$LOADER" --config "$CONFIG_FILE" --get gateway.ssh_target 2>/dev/null || true)"
  if [[ -z "$SSH_TARGET" ]]; then
    SSH_TARGET="$(python3 "$LOADER" --config "$CONFIG_FILE" --get hook.ssh_target 2>/dev/null || true)"
  fi
fi

if [[ "$LOCAL_MODE" -eq 1 || -z "$SSH_TARGET" ]]; then
  log "Installing gateway/ locally (runtime=${GATEWAY_RUNTIME})..."
  if [[ -f "$CONFIG_FILE" ]]; then
    exec bash "$GATEWAY_DIR/install.sh" --config "$CONFIG_FILE" --runtime "$GATEWAY_RUNTIME"
  else
    exec bash "$GATEWAY_DIR/install.sh" --runtime "$GATEWAY_RUNTIME"
  fi
fi

if [[ "$BUILD_CLIENT" -eq 1 && -d "$REPO_ROOT/client" ]]; then
  log "Building client/dist ..."
  bash "$REPO_ROOT/client/deploy.sh" --skip-install --config "$CONFIG_FILE"
fi

RUST_BIN=""
if [[ "$GATEWAY_RUNTIME" == "rust" ]]; then
  REMOTE_ARCH="$(ssh -o BatchMode=yes "$SSH_TARGET" "uname -m" 2>/dev/null || echo "aarch64")"
  case "$REMOTE_ARCH" in
    aarch64|arm64)
      log "Building Rust gateway binary for ARM64 ($REMOTE_ARCH) ..."
      RUST_BIN="$(bash "$GATEWAY_DIR/rust/scripts/build-pi.sh" | tail -n 1)"
      ;;
    x86_64|amd64)
      if [[ "$(uname -m)" == "x86_64" ]]; then
        log "Building Rust gateway binary natively for x86_64 ..."
        [[ -f "$HOME/.cargo/env" ]] && source "$HOME/.cargo/env"
        cargo build --release --manifest-path "$GATEWAY_DIR/rust/Cargo.toml"
        RUST_BIN="$GATEWAY_DIR/rust/target/release/agent-tunnel-gateway"
      else
        echo "ERROR: Remote host is x86_64 but local host is $(uname -m); cross-build to x86_64 not configured." >&2
        exit 1
      fi
      ;;
    *)
      echo "ERROR: Unsupported remote architecture '$REMOTE_ARCH' for Rust gateway." >&2
      exit 1
      ;;
  esac
  if [[ ! -x "$RUST_BIN" ]]; then
    echo "ERROR: Rust gateway binary not found at $RUST_BIN" >&2
    exit 1
  fi
  log "Built Rust binary: $RUST_BIN ($(du -h "$RUST_BIN" | awk '{print $1}'))"
fi

log "Deploying self-contained gateway/ (runtime=${GATEWAY_RUNTIME}) to ${SSH_TARGET}:${REMOTE_DIR} ..."
ssh -o BatchMode=yes "$SSH_TARGET" "mkdir -p ${REMOTE_DIR}/gateway ${REMOTE_DIR}/config ${REMOTE_DIR}/client-dist ${REMOTE_DIR}/bin"
scp -o BatchMode=yes "$GATEWAY_DIR/install.sh" "${SSH_TARGET}:${REMOTE_DIR}/"
[[ -f "$LOADER" ]] && scp -o BatchMode=yes "$LOADER" "${SSH_TARGET}:${REMOTE_DIR}/config/loader.py" || true
if [[ -n "$RUST_BIN" ]]; then
  scp -o BatchMode=yes "$RUST_BIN" "${SSH_TARGET}:${REMOTE_DIR}/bin/agent-tunnel-gateway.new"
  ssh -o BatchMode=yes "$SSH_TARGET" "chmod 755 ${REMOTE_DIR}/bin/agent-tunnel-gateway.new && mv -f ${REMOTE_DIR}/bin/agent-tunnel-gateway.new ${REMOTE_DIR}/bin/agent-tunnel-gateway"
fi
if command -v rsync >/dev/null 2>&1; then
  rsync -a --delete --delete-excluded --exclude __pycache__ --exclude tests --exclude rust "$GATEWAY_DIR/" "${SSH_TARGET}:${REMOTE_DIR}/gateway/"
else
  tar --exclude='__pycache__' --exclude='tests' --exclude='rust' -cf - -C "$GATEWAY_DIR" . \
    | ssh -o BatchMode=yes "$SSH_TARGET" "rm -rf ${REMOTE_DIR}/gateway && mkdir -p ${REMOTE_DIR}/gateway && tar -xf - -C ${REMOTE_DIR}/gateway"
fi
[[ -f "$GATEWAY_DIR/pyproject.toml" ]] && scp -o BatchMode=yes "$GATEWAY_DIR/pyproject.toml" "${SSH_TARGET}:${REMOTE_DIR}/" || true
if [[ -d "$REPO_ROOT/client/dist" ]]; then
  if command -v rsync >/dev/null 2>&1; then
    rsync -a --delete "$REPO_ROOT/client/dist/" "${SSH_TARGET}:${REMOTE_DIR}/client-dist/"
  else
    scp -o BatchMode=yes -r "$REPO_ROOT/client/dist/." "${SSH_TARGET}:${REMOTE_DIR}/client-dist/"
  fi
fi
if [[ -f "$CONFIG_FILE" ]]; then
  # Pre-create with 0600 so plaintext tokens are never world-readable, then remove after install.sh writes gateway.env (0600).
  ssh -o BatchMode=yes "$SSH_TARGET" "install -m 600 /dev/null ${REMOTE_DIR}/agent-tunnel.toml"
  scp -o BatchMode=yes "$CONFIG_FILE" "${SSH_TARGET}:${REMOTE_DIR}/agent-tunnel.toml"
  ssh -o BatchMode=yes "$SSH_TARGET" "chmod 600 ${REMOTE_DIR}/agent-tunnel.toml && trap 'rm -f ${REMOTE_DIR}/agent-tunnel.toml' EXIT && chmod +x ${REMOTE_DIR}/install.sh && bash ${REMOTE_DIR}/install.sh --config ${REMOTE_DIR}/agent-tunnel.toml --runtime ${GATEWAY_RUNTIME}"
else
  ssh -o BatchMode=yes "$SSH_TARGET" "chmod +x ${REMOTE_DIR}/install.sh && bash ${REMOTE_DIR}/install.sh --runtime ${GATEWAY_RUNTIME}"
fi
