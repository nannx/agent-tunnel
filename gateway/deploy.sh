#!/usr/bin/env bash
set -Eeuo pipefail

# Standalone deployment script for the `gateway/` 24/7 Edge Staging Gateway component.
# Reads centralized `agent-tunnel.toml` (`[gateway]` with legacy `[hook]` fallback)
# and deploys `gateway/` (+ built `client/dist/` + config) over SSH or locally (`--local`).
#
# Usage:
#   ./gateway/deploy.sh [--config agent-tunnel.toml] [--ssh user@host] [--build-client]
#   ./gateway/deploy.sh --local [--config agent-tunnel.toml]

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

while [[ $# -gt 0 ]]; do
  case "$1" in
    --config) CONFIG_FILE="$2"; shift 2 ;;
    --ssh) SSH_TARGET="$2"; shift 2 ;;
    --remote-dir) REMOTE_DIR="$2"; shift 2 ;;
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
if [[ "$LOCAL_MODE" -eq 0 && -z "$SSH_TARGET" && -f "$CONFIG_FILE" && -f "$LOADER" ]]; then
  SSH_TARGET="$(python3 "$LOADER" --config "$CONFIG_FILE" --get gateway.ssh_target 2>/dev/null || true)"
  if [[ -z "$SSH_TARGET" ]]; then
    SSH_TARGET="$(python3 "$LOADER" --config "$CONFIG_FILE" --get hook.ssh_target 2>/dev/null || true)"
  fi
fi

if [[ "$LOCAL_MODE" -eq 1 || -z "$SSH_TARGET" ]]; then
  log "Installing gateway/ locally..."
  if [[ -f "$CONFIG_FILE" ]]; then
    exec bash "$GATEWAY_DIR/install.sh" --config "$CONFIG_FILE"
  else
    exec bash "$GATEWAY_DIR/install.sh"
  fi
fi

if [[ "$BUILD_CLIENT" -eq 1 && -d "$REPO_ROOT/client" ]]; then
  log "Building client/dist ..."
  bash "$REPO_ROOT/client/deploy.sh" --skip-install --config "$CONFIG_FILE"
fi

log "Deploying self-contained gateway/ to ${SSH_TARGET}:${REMOTE_DIR} ..."
ssh -o BatchMode=yes "$SSH_TARGET" "mkdir -p ${REMOTE_DIR}/gateway ${REMOTE_DIR}/config ${REMOTE_DIR}/client-dist"
scp -o BatchMode=yes "$GATEWAY_DIR/install.sh" "${SSH_TARGET}:${REMOTE_DIR}/"
[[ -f "$LOADER" ]] && scp -o BatchMode=yes "$LOADER" "${SSH_TARGET}:${REMOTE_DIR}/config/loader.py" || true
if command -v rsync >/dev/null 2>&1; then
  rsync -a --delete --delete-excluded --exclude __pycache__ --exclude tests "$GATEWAY_DIR/" "${SSH_TARGET}:${REMOTE_DIR}/gateway/"
else
  scp -o BatchMode=yes -r "$GATEWAY_DIR" "${SSH_TARGET}:${REMOTE_DIR}/"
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
  ssh -o BatchMode=yes "$SSH_TARGET" "chmod 600 ${REMOTE_DIR}/agent-tunnel.toml && trap 'rm -f ${REMOTE_DIR}/agent-tunnel.toml' EXIT && chmod +x ${REMOTE_DIR}/install.sh && bash ${REMOTE_DIR}/install.sh --config ${REMOTE_DIR}/agent-tunnel.toml"
else
  ssh -o BatchMode=yes "$SSH_TARGET" "chmod +x ${REMOTE_DIR}/install.sh && bash ${REMOTE_DIR}/install.sh"
fi
